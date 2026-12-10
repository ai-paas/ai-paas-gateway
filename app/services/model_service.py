import asyncio
import logging
from datetime import datetime, timedelta
from typing import AbstractSet, Dict, Any, Optional, List

import httpx
from fastapi import HTTPException, UploadFile, status

from app.config import settings
from app.schemas.model import (
    ModelCreateRequest, ModelUpdate, ModelResponse,
    ModelCreateResponse, ModelFileDownloadUrlResponse,
    ModelFileListResponse,
)

logger = logging.getLogger(__name__)

_MODEL_FILE_MAX_CURSOR_PAGES = 100


def _model_upstream_error_detail(response: httpx.Response) -> Any:
    try:
        error_body = response.json()
    except ValueError:
        error_body = None
    detail = error_body.get("detail") if isinstance(error_body, dict) else None
    return detail if isinstance(detail, (str, list, dict)) else "upstream request rejected"


def _raise_model_file_upstream_error(
        response: httpx.Response,
        model_id: int,
        operation: str,
) -> None:
    """모델 파일 API의 upstream 오류를 Gateway 표준 상태로 변환."""
    if (
            response.status_code < 400
            or response.status_code == status.HTTP_401_UNAUTHORIZED
            or response.status_code >= 500
    ):
        logger.error(
            "upstream error %s model files: model_id=%s, status=%s",
            operation,
            model_id,
            response.status_code,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="upstream service error",
        )
    raise HTTPException(
        status_code=response.status_code,
        detail=_model_upstream_error_detail(response),
    )


def normalize_visibility(value: Any) -> Optional[str]:
    """MLOps visibility 값을 'CATALOG'/'CUSTOM'으로 정규화. 빈값/미지원 값은 None."""
    if not isinstance(value, str):
        return None
    upper = value.strip().upper()
    return upper if upper in ("CATALOG", "CUSTOM") else None


def collect_relation_model_ids(model: ModelResponse) -> set:
    """parent_model 체인 + child_models 트리의 모든 모델 id 수집."""
    ids: set = set()

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        nid = node.get("id")
        if isinstance(nid, int):
            ids.add(nid)
        for child in (node.get("child_models") or []):
            walk(child)
        walk(node.get("parent_model"))

    walk(model.parent_model)
    for child in (model.child_models or []):
        walk(child)
    return ids


def _inject_relation_visibility(
        node: Any,
        vis_map: Dict[int, Optional[str]],
        hidden_ids: AbstractSet[int],
) -> None:
    """node 및 하위 트리의 각 dict에 visibility 키 주입 (조회 실패분은 None)."""
    if not isinstance(node, dict):
        return
    node["visibility"] = vis_map.get(node.get("id"))
    if node.get("id") in hidden_ids:
        # 남의 커스텀 모델은 내용만 지우고 노드는 남겨 트리 모양과 그 아래 노드를 유지한다.
        node["name"] = None
        node["description"] = None
    for child in (node.get("child_models") or []):
        _inject_relation_visibility(child, vis_map, hidden_ids)
    _inject_relation_visibility(node.get("parent_model"), vis_map, hidden_ids)


def apply_relation_visibility(
        model: ModelResponse,
        visibility_by_id: Dict[int, Optional[str]],
        hidden_ids: AbstractSet[int] = frozenset(),
) -> ModelResponse:
    """gateway DB 매핑에서 계산한 visibility를 관계 노드에 주입하고 hidden_ids 노드의 이름과 설명을 비운다."""
    _inject_relation_visibility(model.parent_model, visibility_by_id, hidden_ids)
    for child in (model.child_models or []):
        _inject_relation_visibility(child, visibility_by_id, hidden_ids)
    return model


class ModelService:
    """모델 관련 외부 API 서비스 (인증 포함) - 사용자별 필터링 지원"""

    def __init__(self):
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                timeout=settings.PROXY_TIMEOUT,
                connect=settings.PROXY_CONNECT_TIMEOUT
            ),
            limits=httpx.Limits(
                max_keepalive_connections=settings.PROXY_MAX_KEEPALIVE_CONNECTIONS,
                max_connections=settings.PROXY_MAX_CONNECTIONS
            ),
            follow_redirects=True
        )
        self.base_url = f"{settings.PROXY_TARGET_BASE_URL}{settings.PROXY_TARGET_PATH_PREFIX}"

        # 인증 관련 설정
        self.auth_username = settings.EXTERNAL_API_USERNAME
        self.auth_password = settings.EXTERNAL_API_PASSWORD
        self.access_token = None
        self.token_expires_at = None
        self._auth_lock = asyncio.Lock()

    async def close(self):
        """HTTP 클라이언트 종료"""
        await self.client.aclose()

    async def _authenticate(self) -> str:
        """외부 API 인증 토큰 획득"""
        try:
            auth_url = f"{settings.PROXY_TARGET_BASE_URL}/api/v1/authentications/token"

            # OAuth2 password flow를 위한 form data
            auth_data = {
                "username": self.auth_username,
                "password": self.auth_password
            }

            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json"
            }

            logger.info(f"Authenticating with external API at: {auth_url}")

            response = await self.client.post(
                auth_url,
                data=auth_data,
                headers=headers
            )

            if response.status_code == 200:
                token_data = response.json()
                access_token = token_data.get("access_token")
                expires_in = token_data.get("expires_in", 1800)  # 기본 30분

                if access_token:
                    # 토큰 만료 시간 설정 (여유 시간 5분 차감)
                    self.token_expires_at = datetime.now() + timedelta(seconds=expires_in - 300)
                    logger.info("Successfully authenticated with external API")
                    return access_token
                else:
                    raise ValueError("No access_token in response")
            else:
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Authentication failed: {response.text}"
                )

        except httpx.TimeoutException as e:
            logger.error(f"Timeout during authentication: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="Authentication service timeout"
            )
        except Exception as e:
            logger.error(f"Authentication error: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Authentication failed: {str(e)}"
            )

    async def _get_valid_token(self) -> str:
        """유효한 인증 토큰 반환 (필요시 갱신)"""
        async with self._auth_lock:
            # 토큰이 없거나 만료된 경우 새로 발급
            if (not self.access_token or
                    not self.token_expires_at or
                    datetime.now() >= self.token_expires_at):
                logger.info("Token expired or missing, refreshing...")
                self.access_token = await self._authenticate()

            return self.access_token

    def _get_headers(self, user_info: Optional[Dict[str, str]] = None, include_auth: bool = True) -> Dict[str, str]:
        """요청 헤더 생성"""
        headers = {
            'Accept': 'application/json',
            'User-Agent': 'AIPaaS-Gateway/1.0'
        }

        # 사용자 정보 추가
        if user_info:
            if user_info.get('member_id'):
                headers['X-User-ID'] = str(user_info['member_id'])
            if user_info.get('role'):
                headers['X-User-Role'] = str(user_info['role'])
            if user_info.get('name'):
                import base64
                name_b64 = base64.b64encode(str(user_info['name']).encode('utf-8')).decode('ascii')
                headers['X-User-Name-B64'] = name_b64

        return headers

    async def _make_authenticated_request(
            self,
            method: str,
            url: str,
            user_info: Optional[Dict[str, str]] = None,
            **kwargs
    ) -> httpx.Response:
        """인증된 요청 실행"""
        # 유효한 토큰 획득
        token = await self._get_valid_token()

        # 헤더 설정
        headers = self._get_headers(user_info)
        headers['Authorization'] = f"Bearer {token}"

        # 기존 헤더와 병합
        if 'headers' in kwargs:
            kwargs['headers'].update(headers)
        else:
            kwargs['headers'] = headers

        # 요청 실행
        response = await getattr(self.client, method.lower())(url, **kwargs)

        # 토큰이 만료된 경우 재시도
        if response.status_code == 401:
            logger.warning("Token expired during request, retrying with new token")
            # 토큰 강제 갱신
            self.access_token = None
            token = await self._get_valid_token()
            kwargs['headers']['Authorization'] = f"Bearer {token}"
            response = await getattr(self.client, method.lower())(url, **kwargs)

        return response

    @staticmethod
    def _normalize_list_response(payload) -> list:
        """MLOps API 응답을 리스트로 정규화 (신형: [...], 구형: {data:[...]}, {items:[...]})"""
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            if "items" in payload and isinstance(payload["items"], list):
                return payload["items"]
            if "data" in payload and isinstance(payload["data"], list):
                return payload["data"]
        logger.warning(f"Unexpected model list response format: {type(payload)}")
        return payload if isinstance(payload, list) else []

    async def get_models(
            self,
            skip: int = 0,
            limit: int = 100,
            search: Optional[str] = None,
            provider_id: Optional[int] = None,
            type_id: Optional[int] = None,
            format_id: Optional[int] = None,
            filter_type: Optional[str] = None,
            user_info: Optional[Dict[str, str]] = None
    ) -> List[ModelResponse]:
        """모든 모델 목록 조회 (필터링용) - 프론트 파라미터를 MLOps 파라미터로 변환"""
        try:
            url = f"{self.base_url}/models"

            # 프론트 파라미터 → MLOps 파라미터 변환
            # skip/limit → page/page_size
            page = (skip // limit) + 1 if limit > 0 else 1
            params = {
                "page": page,
                "page_size": limit
            }

            # 필터 파라미터 변환 (0도 유효한 값이므로 is not None)
            if provider_id is not None:
                params["model_provider_id"] = provider_id
            if type_id is not None:
                params["model_type_id"] = type_id
            if format_id is not None:
                params["model_format_id"] = format_id
            # filter_type → visibility 변환
            if filter_type:
                params["visibility"] = filter_type
            # search 파라미터
            if search:
                params["search"] = search

            logger.info(f"Getting models from: {url}")
            logger.info(f"Parameters (converted): {params}")

            response = await self._make_authenticated_request(
                "GET", url, user_info=user_info, params=params
            )

            if response.status_code == 200:
                models_data = self._normalize_list_response(response.json())

                # backend가 search를 지원하지 않는 경우 대비 후처리 필터
                if search and models_data:
                    q = search.lower()
                    models_data = [
                        m for m in models_data
                        if q in (m.get("name") or "").lower()
                        or q in (m.get("description") or "").lower()
                    ]

                # ModelResponse 객체 리스트로 변환
                models = []
                for model_dict in models_data:
                    try:
                        model = ModelResponse(**model_dict)
                        models.append(model)
                    except Exception as e:
                        logger.warning(f"Failed to parse model: {e}")
                        # 파싱 실패한 모델은 건너뛰고 계속
                        continue

                return models
            else:
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Failed to get models: {response.text}"
                )

        except httpx.TimeoutException as e:
            logger.error(f"Timeout getting models: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except httpx.ConnectError as e:
            logger.error(f"Connection error getting models: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="External service unavailable"
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error getting models: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def get_models_by_ids(
            self,
            model_ids: List[int],
            user_info: Optional[Dict[str, str]] = None
    ) -> List[ModelResponse]:
        """특정 ID 목록으로 모델들 조회 (배치 조회 최적화)"""
        try:
            if not model_ids:
                return []

            # 개별 모델을 병렬로 조회
            tasks = []
            for model_id in model_ids:
                task = self.get_model(model_id, user_info)
                tasks.append(task)

            # 병렬 실행
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # 성공한 결과만 필터링
            models = []
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    logger.warning(f"Failed to get model {model_ids[i]}: {result}")
                    continue
                if result is not None:
                    models.append(result)

            return models

        except Exception as e:
            logger.error(f"Error getting models by IDs {model_ids}: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def get_model(
            self,
            model_id: int,
            user_info: Optional[Dict[str, str]] = None
    ) -> Optional[ModelResponse]:
        """특정 모델 조회"""
        try:
            url = f"{self.base_url}/models/{model_id}"

            logger.info(f"Getting model from: {url}")

            response = await self._make_authenticated_request(
                "GET", url, user_info=user_info
            )

            if response.status_code == 200:
                model_data = response.json()
                return ModelResponse(**model_data)
            elif response.status_code == 404:
                return None
            elif (
                response.status_code < 400
                or response.status_code == 401
                or response.status_code >= 500
            ):
                logger.error(
                    f"upstream error getting model {model_id}: status={response.status_code}"
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="upstream service error",
                )
            raise HTTPException(
                status_code=response.status_code,
                detail=_model_upstream_error_detail(response),
            )

        except httpx.TimeoutException as e:
            logger.error(f"Timeout getting model {model_id}: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except HTTPException:
            raise
        except httpx.RequestError as e:
            logger.error(f"upstream request failed getting model {model_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="upstream connection error",
            )
        except Exception:
            logger.exception(f"Error getting model {model_id}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="internal server error",
            )

    async def _request_model_file_api(
            self,
            model_id: int,
            path_suffix: str,
            params: Dict[str, str],
            response_schema,
            operation: str,
            user_info: Optional[Dict[str, str]] = None,
    ) -> Any:
        """모델 파일 API 공통 요청·응답 검증."""
        try:
            url = f"{self.base_url}/models/{model_id}/{path_suffix}"
            response = await self._make_authenticated_request(
                "GET",
                url,
                user_info=user_info,
                params=params,
            )

            if response.status_code != status.HTTP_200_OK:
                _raise_model_file_upstream_error(response, model_id, operation)

            try:
                return response_schema.model_validate(response.json())
            except ValueError:
                logger.error(
                    "invalid upstream model file %s response: model_id=%s",
                    operation,
                    model_id,
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="invalid upstream response",
                )

        except httpx.TimeoutException as e:
            logger.error("Timeout during model file %s %s: %r", operation, model_id, e)
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="upstream service timeout",
            )
        except HTTPException:
            raise
        except httpx.RequestError as e:
            logger.error(
                "upstream request failed during model file %s %s: %s",
                operation,
                model_id,
                e,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="upstream connection error",
            )
        except Exception:
            logger.exception("unexpected model file %s error %s", operation, model_id)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="internal server error",
            )

    async def get_model_files(
            self,
            model_id: int,
            cursor: Optional[str] = None,
            user_info: Optional[Dict[str, str]] = None,
    ) -> ModelFileListResponse:
        """모델 저장 파일 목록 조회. cursor는 해석하지 않고 그대로 전달한다."""
        params = {"cursor": cursor} if cursor is not None else {}
        result = await self._request_model_file_api(
            model_id=model_id,
            path_suffix="files",
            params=params,
            response_schema=ModelFileListResponse,
            operation="listing",
            user_info=user_info,
        )
        if result.model_id != model_id:
            logger.error(
                "upstream model file list id mismatch: requested=%s, returned=%s",
                model_id,
                result.model_id,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="invalid upstream response",
            )
        return result

    async def get_all_model_files(
            self,
            model_id: int,
            user_info: Optional[Dict[str, str]] = None,
    ) -> ModelFileListResponse:
        """MLOps cursor를 모두 수집해 Gateway 페이지네이션용 목록으로 변환."""
        first_page: Optional[ModelFileListResponse] = None
        files = []
        file_names = set()
        seen_cursors = set()
        cursor = None

        # ponytail: 전체 건수 계산 중 비정상 upstream cursor의 무한 순회를 100페이지에서 차단한다.
        # Upgrade: 정상 모델이 100,000개 초과 파일을 가지면 MLOps total/page API로 교체한다.
        for _ in range(_MODEL_FILE_MAX_CURSOR_PAGES):
            page = await self.get_model_files(
                model_id=model_id,
                cursor=cursor,
                user_info=user_info,
            )
            if first_page is None:
                first_page = page
            elif (
                    page.model_name != first_page.model_name
                    or page.storage_type != first_page.storage_type
                    or page.location != first_page.location
            ):
                logger.error(
                    "inconsistent upstream model file page metadata: model_id=%s",
                    model_id,
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="invalid upstream response",
                )

            for file in page.files:
                if file.name in file_names:
                    logger.error(
                        "duplicate upstream model file name: model_id=%s, name=%s",
                        model_id,
                        file.name,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail="invalid upstream response",
                    )
                file_names.add(file.name)
                files.append(file)

            next_cursor = page.next_cursor
            if next_cursor is None:
                return ModelFileListResponse(
                    model_id=page.model_id,
                    model_name=first_page.model_name,
                    storage_type=first_page.storage_type,
                    location=first_page.location,
                    files=files,
                    next_cursor=None,
                    message=first_page.message if not files else None,
                )
            if not next_cursor or next_cursor in seen_cursors:
                logger.error(
                    "invalid or repeated upstream model file cursor: model_id=%s",
                    model_id,
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="invalid upstream response",
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        logger.error("upstream model file cursor page limit exceeded: model_id=%s", model_id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="invalid upstream response",
        )

    async def get_model_file_download_url(
            self,
            model_id: int,
            name: str,
            user_info: Optional[Dict[str, str]] = None,
    ) -> ModelFileDownloadUrlResponse:
        """모델 파일의 5분짜리 스토리지 서명 URL 발급."""
        result = await self._request_model_file_api(
            model_id=model_id,
            path_suffix="files/download-url",
            params={"name": name},
            response_schema=ModelFileDownloadUrlResponse,
            operation="signing",
            user_info=user_info,
        )
        if result.model_id != model_id or result.name != name:
            logger.error(
                "upstream model file download identity mismatch: model_id=%s",
                model_id,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="invalid upstream response",
            )
        return result

    async def create_model(
            self,
            model_data: ModelCreateRequest,
            file: Optional[UploadFile] = None,
            user_info: Optional[Dict[str, str]] = None
    ) -> ModelCreateResponse:
        """모델 생성"""
        try:
            url = f"{self.base_url}/models"

            # multipart/form-data로 전송할 데이터 준비
            data = {
                "name": model_data.name,
                "provider_id": str(model_data.provider_id),
                "type_id": str(model_data.type_id),
                "format_id": str(model_data.format_id)
            }

            # Optional 필드 추가
            if model_data.repo_id:
                data["repo_id"] = model_data.repo_id
            if model_data.description:
                data["description"] = model_data.description
            if model_data.parent_model_id:
                data["parent_model_id"] = str(model_data.parent_model_id)
            if model_data.task:
                data["task"] = model_data.task
            if model_data.parameter:
                data["parameter"] = model_data.parameter
            if model_data.sample_code:
                data["sample_code"] = model_data.sample_code
            if model_data.model_registry_schema:
                data["model_registry_schema"] = model_data.model_registry_schema

            logger.info(f"Creating model at: {url}")
            logger.info(f"Model data: {data}")

            if file:
                # 대용량 모델 파일 업로드는 기본 PROXY_TIMEOUT(30s)보다 오래 걸릴 수 있어
                # 업로드 전용 타임아웃을 쓰고, file.file을 직접 스트리밍한다(메모리에 통째로 안 올림).
                # _make_authenticated_request의 401 재시도는 이미 소비된 스트림을 다시 보내
                # 빈 파일이 전송될 수 있어, dataset_service와 동일하게 재시도 전 seek(0)으로 되감는다.
                upload_timeout = httpx.Timeout(
                    timeout=settings.PROXY_UPLOAD_TIMEOUT,
                    connect=settings.PROXY_CONNECT_TIMEOUT,
                )
                token = await self._get_valid_token()
                headers = self._get_headers(user_info)
                headers['Authorization'] = f"Bearer {token}"
                files = {"file": (file.filename, file.file, file.content_type or "application/octet-stream")}

                response = await self.client.post(
                    url, data=data, files=files, headers=headers, timeout=upload_timeout
                )

                if response.status_code == 401:
                    self.access_token = None
                    token = await self._get_valid_token()
                    headers['Authorization'] = f"Bearer {token}"
                    await file.seek(0)
                    files = {"file": (file.filename, file.file, file.content_type or "application/octet-stream")}
                    response = await self.client.post(
                        url, data=data, files=files, headers=headers, timeout=upload_timeout
                    )
            else:
                response = await self._make_authenticated_request(
                    "POST", url, user_info=user_info, data=data
                )

            if response.status_code in [200, 201]:
                model_data = response.json()
                return ModelCreateResponse(**model_data)
            else:
                error_detail = response.text
                logger.error(f"Model creation failed: {error_detail}")
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Failed to create model: {error_detail}"
                )

        except httpx.TimeoutException as e:
            logger.error(f"Timeout creating model: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error creating model: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def update_model(
            self,
            model_id: int,
            model_data: ModelUpdate,
            user_info: Optional[Dict[str, str]] = None
    ) -> Optional[ModelResponse]:
        """모델 수정"""
        try:
            url = f"{self.base_url}/models/{model_id}"

            # None이 아닌 필드만 전송
            update_data = model_data.model_dump(exclude_unset=True, exclude_none=True)

            logger.info(f"Updating model at: {url}")
            logger.info(f"Update data: {update_data}")

            response = await self._make_authenticated_request(
                "PUT", url, user_info=user_info, json=update_data,
                headers={'Content-Type': 'application/json'}
            )

            if response.status_code == 200:
                model_data = response.json()
                return ModelResponse(**model_data)
            elif response.status_code == 404:
                return None
            else:
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Failed to update model: {response.text}"
                )

        except httpx.TimeoutException as e:
            logger.error(f"Timeout updating model {model_id}: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error updating model {model_id}: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def delete_model(
            self,
            model_id: int,
            user_info: Optional[Dict[str, str]] = None
    ) -> bool:
        """모델 삭제"""
        try:
            url = f"{self.base_url}/models/{model_id}"

            logger.info(f"Deleting model at: {url}")

            response = await self._make_authenticated_request(
                "DELETE", url, user_info=user_info
            )

            if response.status_code in [200, 204]:
                return True
            elif response.status_code == 404:
                return False
            else:
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Failed to delete model: {response.text}"
                )

        except httpx.TimeoutException as e:
            logger.error(f"Timeout deleting model {model_id}: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error deleting model {model_id}: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def test_model(
            self,
            model_id: int,
            input_data: Dict[str, Any],
            parameters: Optional[Dict[str, Any]] = None,
            user_info: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """모델 테스트 실행"""
        try:
            url = f"{self.base_url}/models/{model_id}/test"

            test_data = {
                "model_id": model_id,
                "input_data": input_data
            }
            if parameters:
                test_data["parameters"] = parameters

            logger.info(f"Testing model at: {url}")
            logger.info(f"Test data: {test_data}")

            response = await self._make_authenticated_request(
                "POST", url, user_info=user_info, json=test_data,
                headers={'Content-Type': 'application/json'}
            )

            if response.status_code == 200:
                return response.json()
            else:
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Failed to test model: {response.text}"
                )

        except httpx.TimeoutException as e:
            logger.error(f"Timeout testing model {model_id}: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error testing model {model_id}: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def get_model_types(
            self,
            user_info: Optional[Dict[str, str]] = None,
            type_name: Optional[str] = None
    ):
        """모델 타입 목록 조회"""
        try:
            url = f"{self.base_url}/models/types"
            params = {}

            if type_name:
                params["type_name"] = type_name

            logger.info(f"Getting model types from: {url}")
            logger.info(f"Parameters: {params}")

            response = await self._make_authenticated_request(
                "GET", url, user_info=user_info, params=params
            )

            if response.status_code == 200:
                return response.json()
            elif response.status_code == 404 and type_name:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Model type '{type_name}' not found"
                )
            else:
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Failed to get model types: {response.text}"
                )

        except HTTPException:
            raise
        except httpx.TimeoutException as e:
            logger.error(f"Timeout getting model types: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except Exception as e:
            logger.error(f"Error getting model types: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def get_model_providers(
            self,
            user_info: Optional[Dict[str, str]] = None,
            provider_name: Optional[str] = None
    ):
        """모델 제공자 목록 조회"""
        try:
            url = f"{self.base_url}/models/providers"
            params = {}

            if provider_name:
                params["provider_name"] = provider_name

            logger.info(f"Getting model providers from: {url}")
            logger.info(f"Parameters: {params}")

            response = await self._make_authenticated_request(
                "GET", url, user_info=user_info, params=params
            )

            if response.status_code == 200:
                return response.json()
            elif response.status_code == 404 and provider_name:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Model provider '{provider_name}' not found"
                )
            else:
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Failed to get model providers: {response.text}"
                )

        except HTTPException:
            raise
        except httpx.TimeoutException as e:
            logger.error(f"Timeout getting model providers: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except Exception as e:
            logger.error(f"Error getting model providers: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def auto_generate_model(
            self,
            model_key: str,
            user_info: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """사전 정의 모델 자동 등록

        MLOps의 POST /models/auto-generate 을 호출합니다.
        provider/type/format 등의 메타 정보가 MLOps 내부에서 자동으로 설정됩니다.
        """
        try:
            url = f"{self.base_url}/models/auto-generate"
            params = {"model_key": model_key}

            logger.info(f"Auto-generating model at: {url} (model_key={model_key})")

            response = await self._make_authenticated_request(
                "POST", url, user_info=user_info, params=params
            )

            if response.status_code in [200, 201]:
                return response.json()
            raise HTTPException(
                status_code=response.status_code,
                detail=f"Failed to auto-generate model: {response.text}"
            )

        except httpx.TimeoutException as e:
            logger.error(f"Timeout auto-generating model: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error auto-generating model: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def update_base_deployment_status(
            self,
            model_id: int,
            service_name: str,
            service_hostname: str,
            deployment_status: str,
            internal_url: Optional[str] = None,
            error_message: Optional[str] = None,
            user_info: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """모델 기본 배포 상태 업데이트 (내부 API 프록시)

        Kubeflow 파이프라인 컴포넌트에서만 호출되는 내부 API로,
        게이트웨이는 호환성을 위해 그대로 프록시합니다.
        """
        try:
            url = f"{self.base_url}/models/base-deployments/{model_id}/status"
            payload = {
                "service_name": service_name,
                "service_hostname": service_hostname,
                "status": deployment_status,
            }
            if internal_url is not None:
                payload["internal_url"] = internal_url
            if error_message is not None:
                payload["error_message"] = error_message

            response = await self._make_authenticated_request(
                "PUT", url, user_info=user_info, json=payload,
                headers={'Content-Type': 'application/json'}
            )

            if response.status_code == 200:
                return response.json()
            raise HTTPException(
                status_code=response.status_code,
                detail=f"Failed to update base deployment status: {response.text}"
            )

        except httpx.TimeoutException as e:
            logger.error(f"Timeout updating base deployment status: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error updating base deployment status: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

    async def get_model_formats(
            self,
            user_info: Optional[Dict[str, str]] = None,
            format_name: Optional[str] = None
    ):
        """모델 포맷 목록 조회"""
        try:
            url = f"{self.base_url}/models/formats"
            params = {}

            if format_name:
                params["format_name"] = format_name

            logger.info(f"Getting model formats from: {url}")
            logger.info(f"Parameters: {params}")

            response = await self._make_authenticated_request(
                "GET", url, user_info=user_info, params=params
            )

            if response.status_code == 200:
                return response.json()
            elif response.status_code == 404 and format_name:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Model format '{format_name}' not found"
                )
            else:
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Failed to get model formats: {response.text}"
                )

        except HTTPException:
            raise
        except httpx.TimeoutException as e:
            logger.error(f"Timeout getting model formats: {e!r}")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="External service timeout"
            )
        except Exception as e:
            logger.error(f"Error getting model formats: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Internal error: {str(e)}"
            )

# 싱글톤 인스턴스
model_service = ModelService()
