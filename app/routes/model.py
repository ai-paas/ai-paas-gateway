import logging
from typing import List, Optional, Dict, Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, status, Query, Path, File, UploadFile, Form, Request
from sqlalchemy.orm import Session

from app.auth import get_current_admin_user, get_current_user
from app.common.sort import parse_sort, sort_in_memory
from app.config import settings
from app.cruds import model_crud
from app.database import get_db
from app.models import Member
from app.schemas.model import (
    ModelResponse, ModelCreateRequest,
    ModelCreateResponse,
    ModelFileDownloadUrlResponse,
    ModelFileListWrapper,
    InnoUserInfo,
    ModelBaseDeploymentStatusRequest,
    ModelFormatListWrapper,
    ModelListWrapper,
    ModelProviderListWrapper,
    ModelTypeListWrapper,
    PredefinedModelKey,
)
from app.services import temp_kaggle_demo
from app.services.audit_service import Action, ResourceType, emit_from_request
from app.services.model_service import (
    apply_relation_visibility,
    collect_relation_model_ids,
    model_service,
    normalize_visibility,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/models", tags=["Models"])

# 외부 ModelResponse 객체 기준 getter (id 와 surro_model_id 는 동일 축)
_MODEL_SORT_GETTERS = {
    "id": lambda m: m.id,
    "surro_model_id": lambda m: m.id,
    "name": lambda m: m.name,
    "created_at": lambda m: m.created_at,
    "updated_at": lambda m: m.updated_at,
}
_MODEL_SORT_DEFAULT = [("created_at", True)]
_MODEL_SORT_TIE_BREAKER = lambda m: m.id

_MODEL_FILE_SORT_GETTERS = {
    "name": lambda file: file.name,
    "size_bytes": lambda file: file.size_bytes,
    "last_modified": lambda file: file.last_modified,
}
_MODEL_FILE_SORT_DEFAULT = [("name", False)]
_MODEL_FILE_SORT_TIE_BREAKER = lambda file: file.name


def _create_inno_user_info(user: Member) -> InnoUserInfo:
    """Member 객체에서 InnoUserInfo 생성"""
    return InnoUserInfo(
        member_id=user.member_id,
        role=user.role,
        name=user.name
    )


def _create_pagination_response(data: List[Any], total: int, page: int, size: int) -> Dict[str, Any]:
    return {
        "data": data,
        "total": total,
        "page": page,
        "size": size
    }


def _derive_is_catalog(visibility: Optional[str]) -> bool:
    """생성 모델의 분류 캐시. 누락/미지원 값은 호출자 역할과 무관하게 CUSTOM."""
    normalized = normalize_visibility(visibility)
    return normalized == "CATALOG"


def _ensure_model_file_access(db: Session, model_id: int, member_id: str) -> None:
    """현재 사용자의 활성 모델 매핑 또는 활성 카탈로그 매핑을 확인."""
    visibility_by_id = model_crud.get_accessible_visibility_map(
        db=db,
        surro_model_ids=[model_id],
        member_id=member_id,
    )
    if model_id not in visibility_by_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Model {model_id} not found or access denied",
        )


def _prepare_model_classifier(db: Session, models: List[ModelResponse], member_id: str):
    """목록 분류기 생성 + is_catalog 캐시 read-through 동기화.

    분류(CATALOG/CUSTOM)의 소스는 MLOps `visibility` 필드, 노출 권한과 soft-delete는
    gateway DB 매핑이 소스:
    - CATALOG: 활성(미삭제) 매핑이 하나라도 있으면 모두에게 노출
    - CUSTOM: 현재 사용자(created_by)의 활성 매핑이 있어야 노출
    - visibility가 없는 구형 upstream 응답은 is_catalog 캐시로 분류 (fallback)

    반환: classify(model) -> 'catalog' | 'custom' | None(비노출)
    """
    ids = [m.id for m in models]

    # read-through: upstream visibility ≠ 캐시면 정정 (조회 실패가 목록을 막으면 안 됨)
    vis_map = {
        m.id: v == "CATALOG"
        for m in models
        if (v := normalize_visibility(m.visibility)) is not None
    }
    try:
        synced = model_crud.sync_visibility_cache(db, vis_map)
        if synced:
            logger.info(f"visibility cache synced: {synced} row(s)")
    except Exception as sync_error:
        logger.warning(f"visibility cache sync failed (목록 응답은 계속): {sync_error}")
        db.rollback()

    rows = model_crud.get_active_mappings_brief(db, ids)
    active_ids = {r[0] for r in rows}
    my_ids = {r[0] for r in rows if r[2] == member_id}
    cached_catalog_ids = {r[0] for r in rows if r[1]}

    def classify(model: ModelResponse) -> Optional[str]:
        vis = normalize_visibility(model.visibility)
        if vis is None:
            if model.visibility is not None and str(model.visibility).strip():
                logger.warning(
                    "unsupported model visibility: model_id=%s",
                    model.id,
                )
                return None
            vis = "CATALOG" if model.id in cached_catalog_ids else "CUSTOM"
        if vis == "CATALOG":
            return "catalog" if model.id in active_ids else None
        return "custom" if model.id in my_ids else None

    return classify


@router.post("", response_model=ModelCreateResponse)
async def create_model(
        request: Request,
        name: str = Form(..., description="모델 이름"),
        repo_id: Optional[str] = Form(None, description="모델 저장소 ID"),
        provider_id: int = Form(..., description="프로바이더 ID"),
        type_id: int = Form(..., description="모델 타입 ID"),
        format_id: int = Form(..., description="모델 포맷 ID"),
        description: Optional[str] = Form(None, description="모델 설명"),
        parent_model_id: Optional[int] = Form(None, description="부모 모델 ID (내부 시스템 전용)"),
        task: Optional[str] = Form(
            None,
            max_length=500,
            description=(
                "모델 태스크: embedding | text-generation | object-detection | fill-mask | "
                "protein-classification | protein-structure-prediction | vqa"
            ),
        ),
        parameter: Optional[str] = Form(None, max_length=100, description="모델 파라미터"),
        sample_code: Optional[str] = Form(None, description="샘플 코드"),
        model_registry_schema: Optional[str] = Form(None, description="모델 레지스트리 스키마 (내부 시스템 전용)"),
        file: Optional[UploadFile] = File(None, description="모델 파일 (binary)"),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    모델 등록

    Model Registry에 모델을 등록합니다.
    제공자(provider)에 따라 HuggingFace 모델 또는 커스텀 모델로 등록됩니다.
    게이트웨이는 MLOps에 등록한 뒤, 게이트웨이 DB에 사용자-모델 매핑을 저장합니다.
    모델 분류(`CATALOG`/`CUSTOM`)는 MLOps 응답의 `visibility` 값을 따릅니다.

    ## Request Body (multipart/form-data)
    - **name** (str, required): 모델 이름
        - 모델을 식별하기 위한 이름
        - YOLOX 모델인 경우 학습 가능 모델로 자동 설정됨
    - **description** (str, optional): 모델 설명
    - **repo_id** (str, optional): 모델 저장소 ID
        - HuggingFace 모델인 경우: repository ID (예: "google/owlv2-base-patch16")
        - 커스텀 모델인 경우: 모델 식별자
        - 생략 가능 (null 허용)
    - **provider_id** (int, required): 모델 제공자 ID
        - **중요**: `GET /api/v1/models/providers` 로 조회 후 `id` 값을 사용
        - 하드코딩된 숫자 값을 사용하지 마세요
    - **type_id** (int, required): 모델 타입 ID
        - **중요**: `GET /api/v1/models/types` 로 조회 후 `id` 값을 사용
    - **format_id** (int, required): 모델 포맷 ID
        - **중요**: `GET /api/v1/models/formats` 로 조회 후 `id` 값을 사용
    - **parent_model_id** (int, optional): 부모 모델 ID
        - 내부 시스템 전용 — 프론트엔드에서 전달 금지
    - **task** (str, optional): 모델 태스크
        - 지원 값: `embedding`, `text-generation`, `object-detection`, `fill-mask`,
          `protein-classification`, `protein-structure-prediction`, `vqa`
    - **parameter** (str, optional): 모델 파라미터 (최대 100자)
    - **sample_code** (str, optional): 샘플 코드
    - **file** (UploadFile, optional): 커스텀 모델 파일 (binary)
    - **model_registry_schema** (str, optional): 모델 레지스트리 스키마 (JSON 문자열)
        - 내부 시스템 전용 — 프론트엔드에서 전달 금지

    ## Response (ModelBriefReadSchema)
    - **id** (int): 모델 고유 ID
    - **name** (str): 모델 이름
    - **description** (str, optional): 모델 설명
    - **repo_id** (str, optional): 모델 저장소 ID
    - **provider_info** (ModelProviderReadSchema): 모델 제공자 정보
        - id (int): 제공자 ID
        - name (str): 제공자 이름
        - description (str): 제공자 설명
    - **type_info** (ModelTypeReadSchema): 모델 타입 정보
        - id / name / description
    - **format_info** (ModelFormatReadSchema): 모델 포맷 정보
        - id / name / description
    - **parent_model_id** (int, optional): 부모 모델 ID
    - **task** (str, optional): 모델 태스크 (지원 값 7종은 Request Body 설명 참고)
    - **parameter** (str, optional): 모델 파라미터
    - **sample_code** (str, optional): 샘플 코드
    - **registry** (ModelRegistryReadSchema): 모델 레지스트리 정보
        - id (int): 레지스트리 ID
        - artifact_path (str): 아티팩트 경로
        - uri (str): 모델 URI
        - run_id (str, optional): MLflow 실행 ID
        - reference_model_id (int): 참조 모델 ID
        - created_at / updated_at (datetime)
    - **created_at** (datetime): 모델 생성 시각
    - **updated_at** (datetime): 모델 수정 시각

    ## Notes
    - **ID 값 조회**: `provider_id`, `type_id`, `format_id`는 각각 해당 조회 API를 먼저 호출하여 확인 후 사용
    - HuggingFace 모델인 경우 `provider_id`가 huggingface의 ID와 일치해야 함
    - 커스텀 모델인 경우 `provider_id`가 custom의 ID와 일치해야 하며 `file` 필요
    - YOLOX 모델인 경우에만 자동으로 학습 가능 모델(learning_enable_yn=True)로 설정
    - `parent_model_id`와 `model_registry_schema`는 내부 시스템 전용 — 프론트엔드에서 전달 금지
    - MLOps에는 등록되었으나 게이트웨이 DB 매핑 저장이 실패하면 경고만 로그하고 응답은 그대로 반환

    ## Errors
    - **400**: 유효하지 않은 요청 또는 필수 파라미터 누락
    - **401**: 인증되지 않은 사용자
    - **500**: 모델 등록 중 서버 내부 오류
    """
    try:
        if parent_model_id is not None:
            accessible_parent = model_crud.get_accessible_visibility_map(
                db=db,
                surro_model_ids=[parent_model_id],
                member_id=current_user.member_id,
            )
            if parent_model_id not in accessible_parent:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Parent model not found or access denied",
                )

        if file:
            logger.info(f"File uploaded: {file.filename}")

        # [임시] Kaggle 공인시험 우회 — 시험 후 제거
        demo_user_info = _create_inno_user_info(current_user).model_dump()
        kaggle_provider = await temp_kaggle_demo.get_kaggle_provider(provider_id, demo_user_info)
        if kaggle_provider:
            demo_model = await temp_kaggle_demo.create_demo_model(
                db,
                provider_info=kaggle_provider,
                name=name,
                repo_id=repo_id,
                description=description,
                type_id=type_id,
                format_id=format_id,
                task=task,
                parameter=parameter,
                sample_code=sample_code,
                member_id=current_user.member_id,
                user_info=demo_user_info,
            )
            emit_from_request(
                db, request,
                action=Action.CREATE,
                resource_type=ResourceType.MODEL,
                actor_member_id=current_user.member_id,
                resource_id=str(demo_model.id),
                metadata={"name": demo_model.name, "is_catalog": False, "temp_kaggle_demo": True},
            )
            return demo_model

        # 모델 생성 요청 데이터 구성
        model_data = ModelCreateRequest(
            name=name,
            repo_id=repo_id,
            description=description,
            provider_id=provider_id,
            type_id=type_id,
            format_id=format_id,
            parent_model_id=parent_model_id,
            task=task,
            parameter=parameter,
            sample_code=sample_code,
            model_registry_schema=model_registry_schema
        )

        # 1. Surro API를 통해 모델 생성
        created_model = await model_service.create_model(
            model_data=model_data,
            file=file,
            user_info={
                'member_id': current_user.member_id,
                'role': current_user.role,
                'name': current_user.name
            }
        )

        # 2. Inno DB에 사용자-모델 매핑 저장
        try:
            # 분류는 MLOps visibility가 소스. 누락 시 호출자 역할과 무관하게 CUSTOM.
            is_catalog = _derive_is_catalog(
                getattr(created_model, "visibility", None)
            )

            model_crud.create_model_mapping(
                db=db,
                surro_model_id=created_model.id,
                member_id=current_user.member_id,
                model_name=created_model.name,
                is_catalog=is_catalog
            )
            logger.info(
                f"Created model mapping: surro_id={created_model.id}, "
                f"member_id={current_user.member_id}, is_catalog={is_catalog}"
            )
        except Exception as mapping_error:
            db.rollback()
            logger.error(f"Failed to create model mapping: {str(mapping_error)}")
            # 매핑 저장에 실패해도 Surro API에는 이미 생성되었으므로, 경고만 로그
            logger.warning(f"Model {created_model.id} created in Surro API but mapping failed")

        emit_from_request(
            db, request,
            action=Action.CREATE,
            resource_type=ResourceType.MODEL,
            actor_member_id=current_user.member_id,
            resource_id=str(created_model.id),
            metadata={"name": created_model.name, "is_catalog": is_catalog},
        )
        return created_model

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating model for user {current_user.member_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create model: {str(e)}"
        )


@router.get("", response_model=ModelListWrapper)
async def get_all_models(
        page: int = Query(1, ge=1, description="페이지 번호 (1부터 시작)"),
        size: int = Query(20, ge=1, le=100, description="페이지 크기"),
        search: Optional[str] = Query(None, description="검색어"),
        model_type_id: Optional[int] = Query(None, description="모델 타입 ID로 필터링"),
        model_provider_id: Optional[int] = Query(None, description="모델 제공자 ID로 필터링"),
        model_format_id: Optional[int] = Query(None, description="모델 포맷 ID로 필터링"),
        visibility: Optional[str] = Query(
            None,
            pattern=r"(?i)^(catalog|custom)$",
            description=(
                "모델 분류 필터 (MLOps 명세와 동일): 'catalog'(카탈로그만), "
                "'custom'(내 커스텀 모델만), 생략 시 전체(카탈로그 + 내 커스텀). 대소문자 무관"
            ),
        ),
        filter_type: Optional[Literal["custom", "catalog"]] = Query(
            None,
            deprecated=True,
            description="(deprecated) `visibility`의 이전 이름 — 호환 유지용. visibility가 있으면 무시됨",
        ),
        sort: Optional[str] = Query(
            None,
            description=(
                "정렬 기준. `,` 로 다중 키, `-` 접두사는 내림차순(DESC). "
                "미지정 시 `-created_at`. 허용 필드: "
                "`id`, `surro_model_id`, `name`, `created_at`, `updated_at`."
            ),
            openapi_examples={
                "default": {"summary": "최신순 (기본)", "value": "-created_at"},
                "name_asc": {"summary": "이름 오름차순", "value": "name"},
                "name_desc": {"summary": "이름 내림차순", "value": "-name"},
                "multi": {"summary": "수정시각 DESC + 이름 ASC", "value": "-updated_at,name"},
            },
        ),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    모델 목록 조회

    등록된 모델들의 목록을 페이지네이션하여 조회합니다.
    model_type_id, model_provider_id, model_format_id, visibility를 사용하여 필터링할 수 있습니다.

    모델 분류(`CATALOG`/`CUSTOM`)는 **MLOps의 `visibility` 값**을 그대로 따릅니다.
    게이트웨이 DB 매핑은 노출 권한에만 사용됩니다: 카탈로그 모델은 모든 사용자에게,
    커스텀 모델은 등록한 본인에게만 노출되며, 게이트웨이에서 삭제(soft-delete)된
    모델은 결과에서 제외됩니다.

    ## Query Parameters
    - **page** (int, optional): 페이지 번호 (1부터 시작, 기본값 1)
    - **size** (int, optional): 페이지당 항목 수 (1-100, 기본값 20)
        - MLOps 원본의 `page_size`에 대응 — 게이트웨이-프론트 계약에 따라 `size`로 노출
    - **search** (str, optional): 이름/설명 검색어 (게이트웨이 확장, MLOps 원본에는 없음)
    - **model_type_id** (int, optional): 모델 타입 ID로 필터링
        - `GET /api/v1/models/types` API로 타입 목록 조회 가능
    - **model_provider_id** (int, optional): 모델 제공자 ID로 필터링
        - `GET /api/v1/models/providers` API로 제공자 목록 조회 가능
    - **model_format_id** (int, optional): 모델 포맷 ID로 필터링
        - `GET /api/v1/models/formats` API로 포맷 목록 조회 가능
    - **visibility** (str, optional): 모델 분류 필터 (MLOps 명세와 동일한 이름/값)
        - `catalog`: 카탈로그 모델만 반환 (초기 등록 모델, 최적화 파생 모델 제외)
        - `custom`: 내 커스텀 모델만 반환 (내가 등록한 모델 + 내 최적화 파생 모델)
        - 생략 시: 카탈로그 전체 + 내 커스텀 모델 반환
        - 대소문자 무관 (`catalog` = `CATALOG`)
    - **filter_type** (str, optional, deprecated): `visibility`의 이전 이름
        - 기존 프론트 호환용으로 유지. `visibility`와 함께 주면 `visibility`가 우선

    ## Response (WrappedList)
    게이트웨이-프론트 계약에 따라 `{data, total, page, size}` 래퍼로 반환:
    - **data** (List[ModelBriefReadSchema]): 모델 목록
        - id (int): 모델 고유 ID
        - name (str): 모델 이름
        - description (str, optional): 모델 설명
        - repo_id (str, optional): 모델 저장소 ID
        - provider_info (ModelProviderReadSchema): 모델 제공자 정보 (id/name/description)
        - type_info (ModelTypeReadSchema): 모델 타입 정보 (id/name/description)
        - format_info (ModelFormatReadSchema): 모델 포맷 정보 (id/name/description)
        - parent_model_id (int, optional): 부모 모델 ID
        - task (str, optional): 모델 태스크
        - parameter (str, optional): 모델 파라미터
        - sample_code (str, optional): 샘플 코드
        - registry (ModelRegistryReadSchema): 모델 레지스트리 정보
            - id, artifact_path, uri, run_id, reference_model_id, created_at, updated_at
        - learning_enable_yn (bool): 학습 파이프라인 사용 가능 여부
        - opt_enable_yn (bool): 최적화/경량화 대상 여부
        - visibility (str): 모델 분류 (`CATALOG` 또는 `CUSTOM`)
        - created_at (datetime): 모델 생성 시각
        - updated_at (datetime): 모델 수정 시각
    - **total** (int): 필터 조건에 맞는 전체 모델 수
    - **page** (int): 요청한 페이지 번호
    - **size** (int): 요청한 페이지 크기

    ## Notes
    - page와 size 모두 지정되지 않으면 기본값(1, 20)으로 조회합니다
    - 필터링 파라미터(model_type_id, model_provider_id, model_format_id, visibility)는 함께 사용 가능
    - 분류는 MLOps `visibility` 값 기준이며, 게이트웨이 DB 매핑은 노출 권한
      (커스텀은 본인만)과 soft-delete 제외에만 사용됩니다
    - `search`는 게이트웨이에서 처리되므로, MLOps에는 전달되지 않을 수 있습니다

    ## Errors
    - **401**: 인증되지 않은 사용자
    - **422**: visibility 값이 유효하지 않음 ('catalog' 또는 'custom'만 허용, 대소문자 무관)
    - **500**: 서버 내부 오류
    """
    try:
        # visibility 우선, filter_type은 호환용 별칭
        effective_filter = (visibility or filter_type or None)
        if effective_filter:
            effective_filter = effective_filter.lower()

        # 1. Surro API에서 모델 조회 (MLOps 파라미터 변환은 서비스 내부에서 처리)
        all_surro_models = await model_service.get_models(
            skip=0,
            limit=1000,
            search=search,
            provider_id=model_provider_id,
            type_id=model_type_id,
            format_id=model_format_id,
            filter_type=effective_filter,
            user_info={
                'member_id': current_user.member_id,
                'role': current_user.role,
                'name': current_user.name
            }
        )

        # 2. 분류(MLOps visibility) + 노출 권한(gateway DB) 판정, is_catalog 캐시 동기화
        classify = _prepare_model_classifier(db, all_surro_models, current_user.member_id)
        if effective_filter:
            filtered_models = [m for m in all_surro_models if classify(m) == effective_filter]
        else:
            filtered_models = [m for m in all_surro_models if classify(m) is not None]

        # 4. 검색어 필터링
        if search:
            search_lower = search.lower()
            filtered_models = [
                m for m in filtered_models
                if search_lower in m.name.lower() or
                   (m.description and search_lower in m.description.lower())
            ]

        # 5. 모델 타입, 제공자, 포맷 필터링
        if model_type_id is not None:
            filtered_models = [
                m for m in filtered_models
                if hasattr(m, 'type_info') and m.type_info and
                   hasattr(m.type_info, 'id') and m.type_info.id == model_type_id
            ]

        if model_provider_id is not None:
            filtered_models = [
                m for m in filtered_models
                if hasattr(m, 'provider_info') and m.provider_info and
                   hasattr(m.provider_info, 'id') and m.provider_info.id == model_provider_id
            ]

        if model_format_id is not None:
            filtered_models = [
                m for m in filtered_models
                if hasattr(m, 'format_info') and m.format_info and
                   hasattr(m.format_info, 'id') and m.format_info.id == model_format_id
            ]

        # 6. 정렬 적용 (외부 응답 필드 기준 in-memory 정렬)
        filtered_models = sort_in_memory(
            items=filtered_models,
            parsed=parse_sort(sort),
            getters=_MODEL_SORT_GETTERS,
            default=_MODEL_SORT_DEFAULT,
            tie_breaker_getter=_MODEL_SORT_TIE_BREAKER,
        )

        # 7. 페이지네이션 적용
        total = len(filtered_models)
        skip = (page - 1) * size
        paginated_models = filtered_models[skip:skip + size]

        # 8. ModelResponse로 변환
        wrapped_models = [ModelResponse(**m.model_dump()) for m in paginated_models]

        return _create_pagination_response(wrapped_models, total, page, size)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting all models for {current_user.member_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get models: {str(e)}"
        )

@router.get("/custom-models", response_model=ModelListWrapper)
async def get_user_models(
        page: int = Query(1, ge=1, description="페이지 번호 (1부터 시작)"),
        size: int = Query(20, ge=1, le=100, description="페이지 크기"),
        search: Optional[str] = Query(None, description="검색어"),
        model_type_id: Optional[int] = Query(None, description="모델 타입 ID로 필터링"),
        model_provider_id: Optional[int] = Query(None, description="모델 제공자 ID로 필터링"),
        model_format_id: Optional[int] = Query(None, description="모델 포맷 ID로 필터링"),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    내 커스텀 모델 목록 조회 (게이트웨이 확장)

    MLOps 분류가 `CUSTOM`인 모델 중 현재 로그인한 사용자가 등록한 모델만 조회합니다.
    이 엔드포인트는 게이트웨이 전용이며, MLOps 원본 스펙에는 없습니다.
    `GET /api/v1/models?visibility=custom` 과 동등한 결과를 반환합니다.

    ## Query Parameters
    - **page** (int, optional): 페이지 번호 (1부터 시작, 기본값 1)
    - **size** (int, optional): 페이지당 항목 수 (1-100, 기본값 20)
    - **search** (str, optional): 이름/설명 검색어 (게이트웨이 자체 필터)
    - **model_type_id** (int, optional): 모델 타입 ID 필터
    - **model_provider_id** (int, optional): 모델 제공자 ID 필터
    - **model_format_id** (int, optional): 모델 포맷 ID 필터

    ## Response (WrappedList)
    `{data, total, page, size}` 형식으로 반환:
    - **data** (List[ModelBriefReadSchema]): 모델 목록 (필드는 `GET /models` 응답과 동일)
    - **total** (int): 필터 조건에 맞는 전체 커스텀 모델 수
    - **page** (int): 요청한 페이지 번호
    - **size** (int): 요청한 페이지 크기

    ## Notes
    - 분류는 MLOps `visibility == CUSTOM` 기준 (최적화 파생 모델 포함)
    - 노출 권한은 게이트웨이 DB 기준: `created_by == 현재 사용자`인 모델만 대상
    - 삭제된 모델(`deleted_at` 설정됨)은 제외
    - MLOps 원본에는 없는 게이트웨이 확장 엔드포인트

    ## Errors
    - **401**: 인증되지 않은 사용자
    - **500**: 서버 내부 오류
    """
    try:
        # 1. Surro API에서 커스텀 모델 조회 (visibility 필터는 upstream에도 전달)
        all_surro_models = await model_service.get_models(
            skip=0,
            limit=1000,
            search=None,
            filter_type='custom',
            user_info={
                'member_id': current_user.member_id,
                'role': current_user.role,
                'name': current_user.name
            }
        )

        # 2. 분류(MLOps visibility) + 노출 권한(gateway DB) 판정
        classify = _prepare_model_classifier(db, all_surro_models, current_user.member_id)
        filtered_models = [m for m in all_surro_models if classify(m) == 'custom']

        # [임시] Kaggle 공인시험 우회 — 시험 후 제거
        filtered_models = temp_kaggle_demo.list_demo_models(db, current_user.member_id) + filtered_models

        # 4. 로컬에서 검색어 필터링 적용
        if search:
            search_lower = search.lower()
            filtered_models = [
                m for m in filtered_models
                if search_lower in m.name.lower() or
                   (m.description and search_lower in m.description.lower())
            ]

        # 5. 모델 타입, 제공자, 포맷 필터링 (중첩 객체 구조)
        if model_type_id is not None:
            filtered_models = [
                m for m in filtered_models
                if hasattr(m, 'type_info') and m.type_info and
                   hasattr(m.type_info, 'id') and m.type_info.id == model_type_id
            ]

        if model_provider_id is not None:
            filtered_models = [
                m for m in filtered_models
                if hasattr(m, 'provider_info') and m.provider_info and
                   hasattr(m.provider_info, 'id') and m.provider_info.id == model_provider_id
            ]

        if model_format_id is not None:
            filtered_models = [
                m for m in filtered_models
                if hasattr(m, 'format_info') and m.format_info and
                   hasattr(m.format_info, 'id') and m.format_info.id == model_format_id
            ]

        # 6. 필터링된 결과에 페이지네이션 적용
        total = len(filtered_models)
        skip = (page - 1) * size
        paginated_models = filtered_models[skip:skip + size]

        # 7. ModelResponse로 변환
        wrapped_models = [ModelResponse(**m.model_dump()) for m in paginated_models]

        return _create_pagination_response(wrapped_models, total, page, size)

    except Exception as e:
        logger.error(f"Error getting user models for {current_user.member_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get user models: {str(e)}"
        )


@router.get("/model-catalog", response_model=ModelListWrapper)
async def get_catalog_models(
        page: int = Query(1, ge=1, description="페이지 번호 (1부터 시작)"),
        size: int = Query(20, ge=1, le=100, description="페이지 크기"),
        search: Optional[str] = Query(None, description="검색어"),
        model_type_id: Optional[int] = Query(None, description="모델 타입 ID로 필터링"),
        model_provider_id: Optional[int] = Query(None, description="모델 제공자 ID로 필터링"),
        model_format_id: Optional[int] = Query(None, description="모델 포맷 ID로 필터링"),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    카탈로그 모델 목록 조회 (게이트웨이 확장)

    MLOps 분류가 `CATALOG`인 모델만 조회합니다.
    모든 사용자가 열람 가능한 공용 모델 목록입니다.
    이 엔드포인트는 게이트웨이 전용이며, MLOps 원본 스펙에는 없습니다.
    `GET /api/v1/models?visibility=catalog` 과 동등한 결과를 반환합니다.

    ## Query Parameters
    - **page** (int, optional): 페이지 번호 (1부터 시작, 기본값 1)
    - **size** (int, optional): 페이지당 항목 수 (1-100, 기본값 20)
    - **search** (str, optional): 이름/설명 검색어 (게이트웨이 자체 필터)
    - **model_type_id** (int, optional): 모델 타입 ID 필터
    - **model_provider_id** (int, optional): 모델 제공자 ID 필터
    - **model_format_id** (int, optional): 모델 포맷 ID 필터

    ## Response (WrappedList)
    `{data, total, page, size}` 형식으로 반환:
    - **data** (List[ModelBriefReadSchema]): 모델 목록 (필드는 `GET /models` 응답과 동일)
    - **total** (int): 필터 조건에 맞는 전체 카탈로그 모델 수
    - **page** (int): 요청한 페이지 번호
    - **size** (int): 요청한 페이지 크기

    ## Notes
    - 분류는 MLOps `visibility == CATALOG` 기준
    - 게이트웨이에서 삭제(soft-delete)된 모델은 제외
    - MLOps 원본에는 없는 게이트웨이 확장 엔드포인트

    ## Errors
    - **401**: 인증되지 않은 사용자
    - **500**: 서버 내부 오류
    """
    try:
        # 1. Surro API에서 카탈로그 모델 조회 (visibility 필터는 upstream에도 전달)
        all_surro_models = await model_service.get_models(
            skip=0,
            limit=1000,
            search=None,
            filter_type='catalog',
            user_info={
                'member_id': current_user.member_id,
                'role': current_user.role,
                'name': current_user.name
            }
        )

        # 2. 분류(MLOps visibility) + 노출 판정 (soft-delete 제외)
        classify = _prepare_model_classifier(db, all_surro_models, current_user.member_id)
        filtered_models = [m for m in all_surro_models if classify(m) == 'catalog']

        # 4. 로컬에서 검색어 필터링 적용
        if search:
            search_lower = search.lower()
            filtered_models = [
                m for m in filtered_models
                if search_lower in m.name.lower() or
                   (m.description and search_lower in m.description.lower())
            ]

        # 5. 모델 타입, 제공자, 포맷 필터링 (중첩 객체 구조)
        if model_type_id is not None:
            filtered_models = [
                m for m in filtered_models
                if hasattr(m, 'type_info') and m.type_info and
                   hasattr(m.type_info, 'id') and m.type_info.id == model_type_id
            ]

        if model_provider_id is not None:
            filtered_models = [
                m for m in filtered_models
                if hasattr(m, 'provider_info') and m.provider_info and
                   hasattr(m.provider_info, 'id') and m.provider_info.id == model_provider_id
            ]

        if model_format_id is not None:
            filtered_models = [
                m for m in filtered_models
                if hasattr(m, 'format_info') and m.format_info and
                   hasattr(m.format_info, 'id') and m.format_info.id == model_format_id
            ]

        # 6. 필터링된 결과에 페이지네이션 적용
        total = len(filtered_models)
        skip = (page - 1) * size
        paginated_models = filtered_models[skip:skip + size]

        # 7. ModelResponse로 변환
        wrapped_models = [ModelResponse(**m.model_dump()) for m in paginated_models]

        return _create_pagination_response(wrapped_models, total, page, size)

    except Exception as e:
        logger.error(f"Error getting catalog models: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get catalog models: {str(e)}"
        )

@router.get("/providers", response_model=ModelProviderListWrapper)
async def get_providers(
        page: int = Query(1, ge=1, description="페이지 번호 (1부터 시작)"),
        size: int = Query(20, ge=1, le=100, description="페이지 크기"),
        provider_name: Optional[str] = Query(None, description="프로바이더 이름으로 필터링"),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    모델 제공자 조회

    등록 가능한 모델 제공자 목록을 조회하거나, 이름으로 특정 제공자를 조회합니다.

    ## Query Parameters
    - **page** (int, optional): 페이지 번호 (1부터 시작, 기본값 1)
    - **size** (int, optional): 페이지당 항목 수 (1-100, 기본값 20)
    - **provider_name** (str, optional): 조회할 모델 제공자 이름
        - 제공 시: 해당 이름이 포함된 제공자만 반환 (게이트웨이에서 부분 일치 필터)
        - 생략 시: 전체 모델 제공자 목록 반환
        - 예: "huggingface", "ollama", "custom" 등

    ## Response (WrappedList)
    MLOps 원본은 `ModelProviderReadSchema` 단일 객체 또는 목록을 반환하지만,
    게이트웨이는 프론트 계약에 따라 `{data, total, page, size}` 래퍼로 반환:
    - **data** (List[ModelProviderReadSchema]): 제공자 목록
        - id (int): 모델 제공자 ID
        - name (str): 모델 제공자 이름
        - description (str): 모델 제공자 설명
    - **total** (int): 필터 조건에 맞는 전체 제공자 수
    - **page** (int): 요청한 페이지 번호
    - **size** (int): 요청한 페이지 크기

    ## Notes
    - `provider_name` 필터는 게이트웨이에서 부분 일치(lowercase `in` 비교)로 처리
    - 조회된 `id` 값은 `POST /models` 의 `provider_id` 파라미터에 사용
    - 하드코딩된 숫자 값 대신 반드시 이 API로 조회한 `id`를 사용할 것

    ## Errors
    - **401**: 인증되지 않은 사용자
    - **500**: 서버 내부 오류
    """
    try:
        all_providers_data = await model_service.get_model_providers(
            user_info={
                'member_id': current_user.member_id,
                'role': current_user.role,
                'name': current_user.name
            },
            provider_name=None
        )

        # 데이터 추출
        if isinstance(all_providers_data, list):
            data = all_providers_data
        elif isinstance(all_providers_data, dict) and 'data' in all_providers_data:
            data = all_providers_data.get('data', [])
        else:
            data = []

        # 로컬에서 provider_name 필터링
        if provider_name and data:
            data = [
                fmt for fmt in data
                if provider_name.lower() in fmt.get('name', '').lower()
            ]

        # 페이지네이션 적용
        total = len(data)
        skip = (page - 1) * size
        paginated_data = data[skip:skip + size]

        return _create_pagination_response(paginated_data, total, page, size)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting model providers: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get model providers: {str(e)}"
        )


@router.get("/types", response_model=ModelTypeListWrapper)
async def get_model_types(
        page: int = Query(1, ge=1, description="페이지 번호 (1부터 시작)"),
        size: int = Query(20, ge=1, le=100, description="페이지 크기"),
        type_name: Optional[str] = Query(None, description="모델 타입 이름으로 필터링"),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    모델 타입 조회

    등록 가능한 모델 타입 목록을 조회하거나, 이름으로 특정 타입을 조회합니다.

    ## Query Parameters
    - **page** (int, optional): 페이지 번호 (1부터 시작, 기본값 1)
    - **size** (int, optional): 페이지당 항목 수 (1-100, 기본값 20)
    - **type_name** (str, optional): 조회할 모델 타입 이름
        - 제공 시: 해당 이름이 포함된 타입만 반환 (게이트웨이에서 부분 일치 필터)
        - 생략 시: 전체 모델 타입 목록 반환
        - 예: "Object Detection Model", "Fine-tuned Model" 등

    ## Response (WrappedList)
    MLOps 원본은 `ModelTypeReadSchema` 단일 객체 또는 목록을 반환하지만,
    게이트웨이는 프론트 계약에 따라 `{data, total, page, size}` 래퍼로 반환:
    - **data** (List[ModelTypeReadSchema]): 타입 목록
        - id (int): 모델 타입 ID
        - name (str): 모델 타입 이름
        - description (str): 모델 타입 설명
    - **total** (int): 필터 조건에 맞는 전체 타입 수
    - **page** (int): 요청한 페이지 번호
    - **size** (int): 요청한 페이지 크기

    ## Notes
    - `type_name` 필터는 게이트웨이에서 부분 일치(lowercase `in` 비교)로 처리
    - 조회된 `id` 값은 `POST /models` 의 `type_id` 파라미터에 사용
    - 하드코딩된 숫자 값 대신 반드시 이 API로 조회한 `id`를 사용할 것

    ## Errors
    - **401**: 인증되지 않은 사용자
    - **500**: 서버 내부 오류
    """
    try:
        all_types_data = await model_service.get_model_types(
            user_info={
                'member_id': current_user.member_id,
                'role': current_user.role,
                'name': current_user.name
            },
            type_name=None
        )

        # 데이터 추출
        if isinstance(all_types_data, list):
            data = all_types_data
        elif isinstance(all_types_data, dict) and 'data' in all_types_data:
            data = all_types_data.get('data', [])
        else:
            data = []

        # 로컬에서 type_name 필터링
        if type_name and data:
            data = [
                fmt for fmt in data
                if type_name.lower() in fmt.get('name', '').lower()
            ]

        # 페이지네이션 적용
        total = len(data)
        skip = (page - 1) * size
        paginated_data = data[skip:skip + size]

        return _create_pagination_response(paginated_data, total, page, size)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting model types: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get model types: {str(e)}"
        )


@router.get("/formats", response_model=ModelFormatListWrapper)
async def get_model_formats(
        page: int = Query(1, ge=1, description="페이지 번호 (1부터 시작)"),
        size: int = Query(20, ge=1, le=100, description="페이지 크기"),
        format_name: Optional[str] = Query(None, description="모델 포맷 이름으로 필터링"),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    모델 포맷 조회

    등록 가능한 모델 포맷 목록을 조회하거나, 이름으로 특정 포맷을 조회합니다.

    ## Query Parameters
    - **page** (int, optional): 페이지 번호 (1부터 시작, 기본값 1)
    - **size** (int, optional): 페이지당 항목 수 (1-100, 기본값 20)
    - **format_name** (str, optional): 조회할 모델 포맷 이름
        - 제공 시: 해당 이름이 포함된 포맷만 반환 (게이트웨이에서 부분 일치 필터)
        - 생략 시: 전체 모델 포맷 목록 반환
        - 예: "transformers", "sentence-transformers", "gguf", "bge-m3" 등

    ## Response (WrappedList)
    MLOps 원본은 `ModelFormatReadSchema` 단일 객체 또는 목록을 반환하지만,
    게이트웨이는 프론트 계약에 따라 `{data, total, page, size}` 래퍼로 반환:
    - **data** (List[ModelFormatReadSchema]): 포맷 목록
        - id (int): 모델 포맷 ID
        - name (str): 모델 포맷 이름
        - description (str): 모델 포맷 설명
    - **total** (int): 필터 조건에 맞는 전체 포맷 수
    - **page** (int): 요청한 페이지 번호
    - **size** (int): 요청한 페이지 크기

    ## Notes
    - `format_name` 필터는 게이트웨이에서 부분 일치(lowercase `in` 비교)로 처리
    - 조회된 `id` 값은 `POST /models` 의 `format_id` 파라미터에 사용
    - 하드코딩된 숫자 값 대신 반드시 이 API로 조회한 `id`를 사용할 것

    ## Errors
    - **401**: 인증되지 않은 사용자
    - **500**: 서버 내부 오류
    """
    try:
        # format_name 없이 전체 데이터 가져오기
        all_formats_data = await model_service.get_model_formats(
            user_info={
                'member_id': current_user.member_id,
                'role': current_user.role,
                'name': current_user.name
            },
            format_name=None  # API 파라미터로 전달하지 않음
        )

        # 데이터 추출
        if isinstance(all_formats_data, list):
            data = all_formats_data
        elif isinstance(all_formats_data, dict) and 'data' in all_formats_data:
            data = all_formats_data.get('data', [])
        else:
            data = []

        # 로컬에서 format_name 필터링
        if format_name and data:
            data = [
                fmt for fmt in data
                if format_name.lower() in fmt.get('name', '').lower()
            ]

        # 페이지네이션 적용
        total = len(data)
        skip = (page - 1) * size
        paginated_data = data[skip:skip + size]

        return _create_pagination_response(paginated_data, total, page, size)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting model formats: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get model formats: {str(e)}"
        )

@router.post("/auto-generate", response_model=ModelCreateResponse)
async def auto_generate_model(
        model_key: PredefinedModelKey = Query(..., description="등록할 사전 정의 모델 키"),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    사전 정의 모델 자동 등록

    사전 정의된 모델 목록에서 선택하여 자동으로 등록합니다.
    `POST /api/v1/models`와 동일한 등록 프로세스를 수행하되,
    모델의 provider, type, format 등의 메타 정보가 MLOps 내부에서 자동으로 설정됩니다.

    ## Query Parameters
    - **model_key** (str, required): 등록할 사전 정의 모델 키
        - `hustvl/yolos-tiny`: YOLOS Tiny (object-detection, HuggingFace, pytorch)
        - `hustvl/yolos-small`: YOLOS Small (object-detection, HuggingFace, pytorch)
        - `facebook/detr-resnet-50`: DETR ResNet-50 (object-detection, HuggingFace, pytorch)
        - `facebook/detr-resnet-101`: DETR ResNet-101 (object-detection, HuggingFace, pytorch)
        - `ahmgam/medllama3-v20:latest`: MedLlama3 (text-generation, Ollama, gguf)
        - `bge-m3`: BGE-M3 Embedding (embedding, Ollama, gguf)
        - `yolox_s`: YOLOX-S (object-detection, Custom, yolox) — 가중치 자동 다운로드
        - `yolox_m`: YOLOX-M (object-detection, Custom, yolox) — 가중치 자동 다운로드
        - `qwq:32b`: QwQ-32B (text-generation, Ollama, gguf)
        - `qwen3:32b`: Qwen3-32B (text-generation, Ollama, gguf)
        - `qwen3:30b`: Qwen3-30B (text-generation, Ollama, gguf)
        - `gpt-oss:20b`: GPT-OSS-20B (text-generation, Ollama, gguf)

    ## Response (ModelBriefReadSchema)
    `POST /api/v1/models`와 동일한 응답 형식
    - **id** (int): 모델 고유 ID
    - **name** (str): 모델 이름
    - **description** (str, optional): 모델 설명
    - **repo_id** (str, optional): 모델 저장소 ID
    - **provider_info** / **type_info** / **format_info**: 각 메타 정보 (id/name/description)
    - **parent_model_id** (int, optional): 부모 모델 ID
    - **task** / **parameter** / **sample_code** (optional)
    - **registry** (ModelRegistryReadSchema): 모델 레지스트리 정보
    - **created_at** / **updated_at** (datetime)

    게이트웨이는 MLOps 응답을 그대로 전달하며, 추가로 게이트웨이 DB에
    사용자-모델 매핑을 생성합니다. 모델 분류(`CATALOG`/`CUSTOM`)는
    MLOps 응답의 `visibility` 값을 따릅니다.

    ## Notes
    - 각 모델의 provider_id, type_id, format_id는 MLOps DB에서 이름으로 자동 조회됩니다
    - `bge-m3`는 Ollama Embedding 모델로, PVC 다운로드 및 자동 배포가 수행됩니다
    - `yolox_s`, `yolox_m`은 GitHub에서 가중치 파일(.pth)을 자동 다운로드하여 MLflow에 등록합니다
    - MLOps에는 등록되었으나 게이트웨이 DB 매핑 저장에 실패하는 경우 경고만 기록하고 MLOps 응답은 그대로 반환됩니다

    ## Errors
    - **400**: 모델 키에 해당하는 provider/type/format을 MLOps DB에서 찾을 수 없음
    - **401**: 인증되지 않은 사용자
    - **422**: 유효하지 않은 model_key
    - **500**: 모델 등록 중 서버 내부 오류 (가중치 다운로드 실패 포함)
    """
    try:
        user_info = {
            'member_id': current_user.member_id,
            'role': current_user.role,
            'name': current_user.name,
        }

        created = await model_service.auto_generate_model(
            model_key=model_key.value, user_info=user_info
        )

        # 게이트웨이 DB에 사용자-모델 매핑 저장
        try:
            # 분류는 MLOps visibility가 소스. 누락 시 호출자 역할과 무관하게 CUSTOM.
            is_catalog = _derive_is_catalog(created.get('visibility'))
            model_crud.create_model_mapping(
                db=db,
                surro_model_id=created.get('id'),
                member_id=current_user.member_id,
                model_name=created.get('name', model_key.value),
                is_catalog=is_catalog,
            )
            logger.info(
                f"Auto-generated model mapping saved: surro_id={created.get('id')}, "
                f"member_id={current_user.member_id}, is_catalog={is_catalog}"
            )
        except Exception as mapping_error:
            db.rollback()
            logger.warning(
                f"Model {created.get('id')} auto-generated in MLOps but mapping failed: {mapping_error}"
            )

        return created

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error auto-generating model ({model_key.value}) for {current_user.member_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to auto-generate model: {str(e)}"
        )


@router.put("/base-deployments/{model_id}/status")
async def update_model_base_deployment_status(
        model_id: int = Path(..., description="모델 ID"),
        payload: ModelBaseDeploymentStatusRequest = ...,
        current_user: Member = Depends(get_current_admin_user)
):
    """
    모델 기본 배포 상태 업데이트 (백엔드 서버 내부 전용 API)

    **⚠️ 경고: 이 API는 백엔드 서버 내부에서만 사용하는 내부 API입니다.**
    **프론트엔드나 외부 클라이언트에서 직접 호출해서는 안 됩니다.**

    Kubeflow 파이프라인 컴포넌트에서 배포 상태를 업데이트하기 위한 엔드포인트입니다.
    파이프라인 컴포넌트 내부에서 인증 토큰을 발급받아 사용합니다.
    게이트웨이는 호환성 유지를 위해 MLOps로 그대로 프록시합니다.

    ## 사용 목적
    - Kubeflow 파이프라인 컴포넌트에서 모델 배포 상태를 DB에 업데이트하기 위해 사용
    - 백엔드 서버 내부 시스템 간 통신용으로만 사용

    ## Path Parameters
    - **model_id** (int): 모델 ID

    ## Request Body (application/json)
    - **service_name** (str, required): 서비스 이름
    - **service_hostname** (str, required): 서비스 호스트명
    - **status** (str, required): 배포 상태 ("deployed", "deploying", "failed")
    - **internal_url** (str, optional): 내부 접근 URL
    - **error_message** (str, optional): 오류 메시지 (실패 시)

    ## Response
    - **success** (bool): 업데이트 성공 여부
    - **message** (str): 결과 메시지

    ## Notes
    - **내부 API**: 백엔드 서버 내부에서만 사용하는 API입니다
    - **호출 주체**: Kubeflow 파이프라인 컴포넌트에서만 호출됩니다
    - **인증**: 인증 토큰이 필요하며, 파이프라인 컴포넌트에서 자동으로 발급받아 사용합니다
    - **프론트엔드 사용 금지**: 프론트엔드나 외부 클라이언트에서 직접 호출하지 마세요

    ## Errors
    - **401**: 인증되지 않은 사용자
    - **404**: 배포 정보를 찾을 수 없음
    - **500**: 서버 내부 오류
    """
    try:
        user_info = {
            'member_id': current_user.member_id,
            'role': current_user.role,
            'name': current_user.name,
        }
        return await model_service.update_base_deployment_status(
            model_id=model_id,
            service_name=payload.service_name,
            service_hostname=payload.service_hostname,
            deployment_status=payload.status,
            internal_url=payload.internal_url,
            error_message=payload.error_message,
            user_info=user_info,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating base deployment status for model {model_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update base deployment status: {str(e)}"
        )


@router.get(
    "/{model_id}/files/download-url",
    response_model=ModelFileDownloadUrlResponse,
    summary="모델 파일 다운로드 URL 발급",
    responses={
        401: {"description": "Gateway 인증 실패"},
        404: {"description": "모델 또는 파일이 없거나 모델 접근 권한 없음"},
        409: {"description": "파일 다운로드를 제공하지 않는 저장 유형"},
        500: {"description": "Gateway 내부 오류"},
        502: {"description": "MLOps 또는 스토리지 연동 실패"},
        504: {"description": "MLOps 응답 시간 초과"},
    },
)
async def get_model_file_download_url(
        request: Request,
        model_id: int = Path(..., description="Gateway DB에 매핑된 MLOps 모델 ID"),
        name: str = Query(
            ...,
            description="파일 목록 응답의 data[].name 값. 상대 경로를 그대로 전달",
        ),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user),
):
    """
    모델 파일의 실제 스토리지 서명 URL을 다운로드 직전에 발급합니다.

    현재 로그인 사용자의 활성 Gateway DB 매핑 또는 활성 카탈로그 매핑을 먼저 확인한 뒤
    MLOps에 요청합니다. 응답의 `download_url`은 5분 동안 유효하며 인증 없이 접근할 수
    있으므로 저장하거나 로그에 남기지 않아야 합니다. 브라우저는 발급 직후 해당 URL로
    이동하고 파일 본문을 JavaScript 메모리에 적재하지 않는 방식을 권장합니다.

    MLOps가 반환한 `404`와 `409`는 그대로 전달합니다. MLOps의 스토리지 장애를 포함한
    5xx는 Gateway 표준에 따라 `502`, 시간 초과는 `504`로 변환합니다.
    """
    # [임시] Kaggle 공인시험 우회 — 시험 후 제거
    if temp_kaggle_demo.is_demo_id(model_id):
        return temp_kaggle_demo.issue_download_url(db, model_id, name, current_user.member_id, request)
    _ensure_model_file_access(db, model_id, current_user.member_id)
    return await model_service.get_model_file_download_url(
        model_id=model_id,
        name=name,
        user_info=_create_inno_user_info(current_user).model_dump(),
    )


# [임시] Kaggle 공인시험 우회 — 시험 후 제거. 브라우저가 인증 헤더 없이 이동하는 경로라 서명만으로 보호한다.
@router.get("/{model_id}/files/temp-kaggle-download", include_in_schema=False)
async def download_temp_kaggle_file(
        model_id: int = Path(...),
        expires: int = Query(...),
        sig: str = Query(...),
        db: Session = Depends(get_db),
):
    return await temp_kaggle_demo.stream_download(db, model_id, expires, sig)


@router.get(
    "/{model_id}/files",
    response_model=ModelFileListWrapper,
    summary="모델 저장 파일 목록 조회",
    responses={
        401: {"description": "Gateway 인증 실패"},
        404: {"description": "모델이 없거나 접근 권한 없음"},
        500: {"description": "Gateway 내부 오류"},
        502: {"description": "MLOps 또는 스토리지 연동 실패"},
        504: {"description": "MLOps 응답 시간 초과"},
    },
)
async def get_model_files(
        model_id: int = Path(..., description="Gateway DB에 매핑된 MLOps 모델 ID"),
        page: int = Query(1, ge=1, description="페이지 번호"),
        size: int = Query(20, ge=1, le=100, description="페이지당 항목 수"),
        sort: Optional[str] = Query(
            None,
            description=(
                "정렬 기준. name, size_bytes, last_modified를 지원하며 "
                "내림차순은 - 접두사를 사용"
            ),
        ),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user),
):
    """
    현재 로그인 사용자가 접근할 수 있는 모델의 저장 파일을 조회합니다.

    MLflow 아티팩트의 평면 파일 목록을 `{data,total,page,size}` 형식으로 반환합니다.
    MLOps cursor는 Gateway가 내부에서 모두 수집하며 공개 API에는 노출하지 않습니다.
    기본 정렬은 `name` 오름차순이고 `name`, `size_bytes`, `last_modified` 다중 정렬을
    지원합니다. `.cache` 경로는 MLOps에서 제외합니다. `OLLAMA`와 `NONE` 모델은 오류가
    아니라 HTTP 200과 빈 `data`를 반환합니다.

    `data[].download_url`은 파일 주소가 아니라 이 Gateway의 서명 URL 발급 API 경로입니다.
    현재 사용자의 활성 Gateway DB 매핑 또는 활성 카탈로그 매핑을 원격 호출 전에 확인합니다.
    MLOps의 스토리지 장애를 포함한 5xx는 `502`, 시간 초과는 `504`로 변환합니다.
    """
    # [임시] Kaggle 공인시험 우회 — 시험 후 제거
    if temp_kaggle_demo.is_demo_id(model_id):
        demo_files = sort_in_memory(
            temp_kaggle_demo.get_demo_model_files(db, model_id, current_user.member_id),
            parsed=parse_sort(sort),
            getters=_MODEL_FILE_SORT_GETTERS,
            default=_MODEL_FILE_SORT_DEFAULT,
            tie_breaker_getter=_MODEL_FILE_SORT_TIE_BREAKER,
        )
        start = (page - 1) * size
        return _create_pagination_response(
            data=demo_files[start:start + size], total=len(demo_files), page=page, size=size,
        )

    _ensure_model_file_access(db, model_id, current_user.member_id)
    parsed_sort = parse_sort(sort)
    # 허용 필드 검증을 upstream 전체 cursor 조회보다 먼저 수행한다.
    sort_in_memory(
        [],
        parsed=parsed_sort,
        getters=_MODEL_FILE_SORT_GETTERS,
        default=_MODEL_FILE_SORT_DEFAULT,
        tie_breaker_getter=_MODEL_FILE_SORT_TIE_BREAKER,
    )
    result = await model_service.get_all_model_files(
        model_id=model_id,
        user_info=_create_inno_user_info(current_user).model_dump(),
    )
    sorted_files = sort_in_memory(
        result.files,
        parsed=parsed_sort,
        getters=_MODEL_FILE_SORT_GETTERS,
        default=_MODEL_FILE_SORT_DEFAULT,
        tie_breaker_getter=_MODEL_FILE_SORT_TIE_BREAKER,
    )
    start = (page - 1) * size
    data = [
        file.model_copy(
            update={
                "download_url": (
                    f"{settings.API_V1_STR}/models/{model_id}/files/download-url?"
                    f"{urlencode({'name': file.name})}"
                )
            }
        )
        for file in sorted_files[start:start + size]
    ]
    return _create_pagination_response(
        data=data,
        total=len(sorted_files),
        page=page,
        size=size,
    )


@router.get("/{model_id}", response_model=ModelResponse)
async def get_model(
    model_id: int = Path(..., description="조회할 모델 ID"),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    모델 상세정보 조회

    특정 모델의 상세 정보를 조회합니다.
    제공자, 타입, 포맷 정보와 부모/자식 모델 관계를 포함하여 반환합니다.

    게이트웨이 권한 검사: 본인 소유 모델 또는 카탈로그 모델만 조회 가능.
    접근 권한이 없는 경우 404로 응답합니다.

    ## Path Parameters
    - **model_id** (int): 조회할 모델 ID

    ## Response (ModelReadSchema)
    - **id** (int): 모델 고유 ID
    - **name** (str): 모델 이름
    - **description** (str, optional): 모델 설명
    - **repo_id** (str, optional): 모델 저장소 ID
    - **provider_info** (ModelProviderReadSchema): 모델 제공자 정보
        - id (int): 제공자 ID
        - name (str): 제공자 이름
        - description (str): 제공자 설명
    - **type_info** (ModelTypeReadSchema): 모델 타입 정보
        - id / name / description
    - **format_info** (ModelFormatReadSchema): 모델 포맷 정보
        - id / name / description
    - **parent_model_id** (int, optional): 부모 모델 ID
        - 파인튜닝된 모델인 경우 원본 모델 ID
    - **task** (str, optional): 모델 태스크 (`embedding`, `text-generation`,
      `object-detection`, `fill-mask`, `protein-classification`,
      `protein-structure-prediction`, `vqa`)
    - **parameter** (str, optional): 모델 파라미터
    - **sample_code** (str, optional): 샘플 코드
    - **registry** (ModelRegistryReadSchema): 모델 레지스트리 정보
        - id (int): 레지스트리 ID
        - artifact_path (str): 아티팩트 경로
        - uri (str): 모델 URI
        - run_id (str, optional): MLflow 실행 ID
        - reference_model_id (int): 참조 모델 ID
        - created_at / updated_at (datetime)
    - **parent_model** (ModelReadParentSchema, optional): 부모 모델 정보
        - id / name / description
        - visibility (str, optional): 부모 모델 분류 (`CATALOG` 또는 `CUSTOM`) — 게이트웨이 보강
        - parent_model (ModelReadParentSchema, optional): 상위 부모 모델 (재귀적)
    - **child_models** (List[ModelReadChildSchema], optional): 자식 모델 목록
        - id / name / description
        - visibility (str, optional): 자식 모델 분류 (`CATALOG` 또는 `CUSTOM`) — 게이트웨이 보강
        - child_models (List[ModelReadChildSchema], optional): 하위 자식 모델 (재귀적)
    - **created_at** (datetime): 모델 생성 시각
    - **updated_at** (datetime): 모델 수정 시각

    ## Notes
    - 모델의 모든 관련 정보(제공자, 타입, 포맷, 레지스트리)를 포함하여 반환
    - 부모/자식 모델 관계는 재귀적으로 조회
    - 게이트웨이는 접근 권한 체크 후 MLOps 응답을 전달하되, parent_model/child_models의
      각 노드에 `visibility`를 보강한다. 현재 사용자가 접근 가능한 gateway DB 매핑만 사용하며,
      매핑이 없거나 다른 사용자 전용 모델이면 해당 노드는 `null`이다.
    - 다른 사용자 전용(커스텀) 모델 노드는 `id`와 트리 구조만 남기고 `name`, `description`을
      `null`로 비운다. admin은 그대로 받는다.

    ## Errors
    - **401**: 인증되지 않은 사용자
    - **404**: 모델을 찾을 수 없거나 접근 권한이 없음
        - 본인 소유 모델도 아니고 카탈로그 모델도 아닌 경우
    - **500**: 게이트웨이 내부 오류
    - **502 / 504**: upstream 오류 / upstream 타임아웃
    """
    try:
        # [임시] Kaggle 공인시험 우회 — 시험 후 제거
        if temp_kaggle_demo.is_demo_id(model_id):
            return temp_kaggle_demo.get_demo_model(db, model_id, current_user.member_id)

        # 1. 외부 ID만으로 upstream을 호출하지 않도록 활성 gateway 매핑을 먼저 확인
        if not model_crud.get_active_mappings_brief(db, [model_id]):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model {model_id} not found or access denied"
            )

        # 2. Surro API에서 모델 상세 정보 조회
        model = await model_service.get_model(
            model_id=model_id,
            user_info={
                'member_id': current_user.member_id,
                'role': current_user.role,
                'name': current_user.name
            }
        )

        if not model:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model {model_id} not found"
            )

        # 3. MLOps 최신 visibility로 최종 노출 권한 판정 + is_catalog 캐시 동기화
        classify = _prepare_model_classifier(db, [model], current_user.member_id)
        if classify(model) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model {model_id} not found or access denied"
            )

        # 4. 관계 노드는 gateway DB의 현재 사용자/카탈로그 매핑으로만 visibility 보강
        relation_ids = list(collect_relation_model_ids(model))
        visibility_by_id = model_crud.get_accessible_visibility_map(
            db=db,
            surro_model_ids=relation_ids,
            member_id=current_user.member_id,
        )
        # 남의 커스텀 모델 노드는 이름과 설명을 지운다. admin 은 전체를 본다.
        hidden_ids = set() if current_user.role == "admin" else model_crud.get_hidden_model_ids(
            db, relation_ids, current_user.member_id,
        )
        apply_relation_visibility(model, visibility_by_id, hidden_ids)

        return model

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting model {model_id} for user {current_user.member_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get model: {str(e)}"
        )

@router.delete("/{model_id}")
async def delete_model(
    request: Request,
    model_id: int = Path(..., description="삭제할 모델 ID"),
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_user)
):
    """
    모델 삭제

    모델을 삭제합니다. 참조 관계를 확인하여 안전하게 삭제합니다.
    다른 엔티티에서 참조되고 있는 경우 삭제할 수 없습니다.

    게이트웨이 권한 검사: 현재 로그인 사용자의 gateway DB 매핑 기준 본인 소유 모델만 삭제 가능.
    카탈로그 모델은 모든 사용자에게 노출되므로 일반 사용자는 본인이 등록했어도 삭제할 수 없고(403)
    admin만 삭제한다.

    ## Path Parameters
    - **model_id** (int): 삭제할 모델 ID

    ## Response
    - **message** (str): 삭제 결과 메시지 (예: "Model {model_id} deleted successfully")

    MLOps 원본은 `{success: bool, message: str}`을 반환하지만, 게이트웨이는
    MLOps 삭제 성공 후 게이트웨이 DB 매핑도 함께 삭제하고 `message`만 포함하여 응답합니다.

    ## Notes
    - 모델이 다음 엔티티에서 참조되고 있으면 삭제할 수 없습니다:
        - Experiment (실험)
        - WorkflowComponent (워크플로우 컴포넌트)
        - 다른 모델의 parent_model (자식 모델)
    - 참조 관계가 있는 경우 MLOps에서 400 에러를 반환
    - 삭제 성공 시 게이트웨이 DB의 사용자-모델 매핑도 제거됨

    ## Errors
    - **400**: 모델이 다른 엔티티에서 참조되고 있어 삭제할 수 없음 (MLOps 원본 에러 전달)
    - **401**: 인증되지 않은 사용자
    - **403**: 일반 사용자가 카탈로그 모델을 삭제하려 함 (MLOps 삭제를 호출하지 않음)
    - **404**: 모델을 찾을 수 없거나 접근 권한이 없음 (본인 소유가 아님)
    - **500**: 모델 삭제 중 서버 내부 오류
    """
    try:
        # [임시] Kaggle 공인시험 우회 — 시험 후 제거
        if temp_kaggle_demo.is_demo_id(model_id):
            temp_kaggle_demo.delete_demo_model(db, model_id, current_user.member_id)
            emit_from_request(
                db, request,
                action=Action.DELETE,
                resource_type=ResourceType.MODEL,
                actor_member_id=current_user.member_id,
                resource_id=str(model_id),
            )
            return {"message": f"Model {model_id} deleted successfully"}

        # 1. 사용자가 해당 모델을 소유하고 있는지 확인
        if not model_crud.check_model_ownership(db, model_id, current_user.member_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model {model_id} not found or access denied"
            )

        # 2. 카탈로그 모델은 모든 사용자에게 보여 지우면 전원에게서 사라진다.
        #    일반 사용자는 auto-generate 로 본인이 등록했어도 지울 수 없다. admin 은 그대로 삭제한다.
        if current_user.role != "admin" and any(
            row[1] for row in model_crud.get_active_mappings_brief(db, [model_id])
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Catalog model {model_id} can only be deleted by admin",
            )

        # 3. Surro API에서 모델 삭제
        success = await model_service.delete_model(
            model_id=model_id,
            user_info={
                'member_id': current_user.member_id,
                'role': current_user.role,
                'name': current_user.name
            }
        )

        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Model {model_id} not found in Surro API"
            )

        # 4. Inno DB에서 매핑 삭제
        model_crud.delete_model_mapping(db, model_id, current_user.member_id)

        logger.info(f"Deleted model {model_id} and mapping for user {current_user.member_id}")
        emit_from_request(
            db, request,
            action=Action.DELETE,
            resource_type=ResourceType.MODEL,
            actor_member_id=current_user.member_id,
            resource_id=str(model_id),
        )
        return {"message": f"Model {model_id} deleted successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting model {model_id} for user {current_user.member_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete model: {str(e)}"
        )
