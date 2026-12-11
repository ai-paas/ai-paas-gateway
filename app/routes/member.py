from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.auth import (
    get_current_user,
    get_current_admin_user,
    check_member_access
)
from app.common.sort import parse_sort, resolve_sort_columns
from app.config import settings
from app.cruds import member_crud
from app.database import get_db
from app.models.member import Member
from app.schemas.member import (
    MemberCreate, MemberUpdate, MemberResponse, MemberListResponse
)
from app.services.audit_service import Action, ResourceType, emit_from_request

router = APIRouter(prefix="/members", tags=["members"])

_MEMBER_SORT_FIELDS = {
    "member_id": Member.member_id,
    "name": Member.name,
    "email": Member.email,
    "role": Member.role,
    "is_active": Member.is_active,
    "created_at": Member.created_at,
    "updated_at": Member.updated_at,
}
_MEMBER_SORT_DEFAULT = [(Member.created_at, True)]
_MEMBER_SORT_TIE_BREAKER = Member.member_id
_ADMIN_ONLY_MEMBER_UPDATE_FIELDS = {"member_id", "role", "is_active"}


def _reject_admin_only_member_update_fields(member_update: MemberUpdate, current_user: Member) -> None:
    if getattr(current_user, "role", None) == "admin":
        return

    requested_fields = set(getattr(member_update, "model_fields_set", set()))
    forbidden_fields = sorted(_ADMIN_ONLY_MEMBER_UPDATE_FIELDS & requested_fields)
    if forbidden_fields:
        raise HTTPException(
            status_code=403,
            detail=f"Admin-only member fields cannot be updated: {', '.join(forbidden_fields)}",
        )


# 감사 기록에 값까지 남기는 필드. 나머지(이메일, 연락처, 비밀번호 등)는 이름만 남긴다.
_AUDITED_VALUE_FIELDS = ("member_id", "role", "is_active")


def _emit_member_update(db: Session, request: Request, actor_member_id: str, member: Member,
                        member_update: MemberUpdate, before: dict) -> None:
    changes = {
        field: {"from": before[field], "to": getattr(member, field)}
        for field in _AUDITED_VALUE_FIELDS
        if before[field] != getattr(member, field)
    }
    emit_from_request(
        db, request,
        action=Action.PERMISSION_CHANGE if "role" in changes else Action.UPDATE,
        resource_type=ResourceType.MEMBER,
        actor_member_id=actor_member_id,
        target_member_id=member.member_id,
        resource_id=member.member_id,
        metadata={"fields": sorted(member_update.model_fields_set), "changes": changes},
    )


@router.post("/", response_model=MemberResponse)
def create_member(
        member: MemberCreate,
        request: Request,
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_admin_user)
):
    """멤버 생성 (관리자 전용)"""
    # 중복 체크 (member_id - 아이디)
    existing_member = member_crud.get_member(db=db, member_id=member.member_id)
    if existing_member:
        raise HTTPException(status_code=400, detail="Member ID already exists")

    # 중복 체크 (email)
    existing_email = member_crud.get_member_by_email(db=db, email=member.email)
    if existing_email:
        raise HTTPException(status_code=400, detail="Email already exists")

    created = member_crud.create_member(db=db, member=member)
    emit_from_request(
        db, request,
        action=Action.CREATE,
        resource_type=ResourceType.MEMBER,
        actor_member_id=current_user.member_id,
        target_member_id=created.member_id,
        resource_id=created.member_id,
        metadata={"role": created.role, "is_active": created.is_active},
    )
    return created


@router.get("/", response_model=MemberListResponse)
def get_members(
        page: int = Query(1, ge=1, description="페이지 번호 (1부터 시작)"),
        size: int = Query(20, ge=1, le=100, description="페이지 크기"),
        search: Optional[str] = Query(None, description="검색어 (아이디, 이름, 이메일)"),
        role: Optional[str] = Query(None, description="역할 필터 (admin/user)"),
        sort: Optional[str] = Query(
            None,
            description=(
                "정렬 기준. `,` 로 다중 키, `-` 접두사는 내림차순(DESC). "
                "미지정 시 `-created_at`. 허용 필드: "
                "`member_id`, `name`, `email`, `role`, `is_active`, `created_at`, `updated_at`."
            ),
            openapi_examples={
                "default": {"summary": "최신순 (기본)", "value": "-created_at"},
                "name_asc": {"summary": "이름 오름차순", "value": "name"},
                "name_desc": {"summary": "이름 내림차순", "value": "-name"},
                "role_then_name": {"summary": "역할 ASC + 이름 ASC", "value": "role,name"},
                "multi": {"summary": "활성 상태 DESC + 생성일 DESC", "value": "-is_active,-created_at"},
            },
        ),
        db: Session = Depends(get_db),
        _: None = Depends(get_current_admin_user)
):
    """멤버 목록 조회 (검색 및 필터링 포함)"""
    skip = (page - 1) * size
    order_by = resolve_sort_columns(
        parsed=parse_sort(sort),
        allowed=_MEMBER_SORT_FIELDS,
        default=_MEMBER_SORT_DEFAULT,
        tie_breaker=_MEMBER_SORT_TIE_BREAKER,
    )
    members, total = member_crud.get_members(
        db=db,
        skip=skip,
        limit=size,
        search=search,
        role=role,
        order_by=order_by,
    )

    return MemberListResponse(
        data=members,
        total=total,
        page=page,
        size=size
    )


@router.get("/{member_id}", response_model=MemberResponse)
def get_member(
        member_id: str,
        db: Session = Depends(get_db),
        current_user = Depends(get_current_user)
):
    """멤버 기본 정보 조회 (관리자는 비활성 회원도 조회 가능)"""
    check_member_access(current_user, member_id)

    include_inactive = getattr(current_user, "role", None) == "admin"

    member = member_crud.get_member(db=db, member_id=member_id, include_inactive=include_inactive)
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    return member

@router.put("/{member_id}", response_model=MemberResponse)
def update_member(
        member_id: str,
        member_update: MemberUpdate,
        request: Request,
        db: Session = Depends(get_db),
        current_user = Depends(get_current_user)
):
    """member_id로 멤버 정보 수정 (본인 또는 관리자만 가능)

    `password` 는 관리자만 보낼 수 있다(비밀번호 재설정). 일반 사용자가 보내면 400 이며,
    본인 비밀번호는 현재 비밀번호를 확인하는 `POST /api/v1/auth/change-password` 로 바꾼다.
    """
    # 권한 검증
    check_member_access(current_user, member_id)
    _reject_admin_only_member_update_fields(member_update, current_user)

    # 토큰만 훔친 사람이 현재 비밀번호 없이 비밀번호를 바꿔 계정을 가로채지 못하게 한다.
    if "password" in member_update.model_fields_set and getattr(current_user, "role", None) != "admin":
        raise HTTPException(
            status_code=400,
            detail=f"Use POST {settings.API_V1_STR}/auth/change-password to change your password",
        )

    # 기존 멤버 존재 여부 확인
    existing_member = member_crud.get_member(db=db, member_id=member_id, include_inactive=True)
    if not existing_member:
        raise HTTPException(status_code=404, detail="Member not found")

    # member_id 중복 체크 (기존 값과 다르게 변경하는 경우만)
    if (member_update.member_id and
        member_update.member_id != existing_member.member_id):
        member_id_exists = member_crud.get_member(db=db, member_id=member_update.member_id)
        if member_id_exists:
            raise HTTPException(status_code=400, detail="Member ID already exists")

    # email 중복 체크 (기존 값과 다르게 변경하는 경우만)
    if (member_update.email and
        member_update.email != existing_member.email):
        email_exists = member_crud.get_member_by_email(db=db, email=str(member_update.email))
        if email_exists:
            raise HTTPException(status_code=400, detail="Email already exists")

    # current_user 와 existing_member 가 같은 객체일 수 있어 수정 전에 값을 잡아 둔다.
    actor_member_id = current_user.member_id
    before = {field: getattr(existing_member, field) for field in _AUDITED_VALUE_FIELDS}
    member = member_crud.update_member(db=db, member_id=existing_member.member_id, member_update=member_update)
    _emit_member_update(db, request, actor_member_id, member, member_update, before)
    return member

@router.delete("/{member_id}")
def delete_member(
        member_id: str,
        request: Request,
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_admin_user)
):
    """member_id로 멤버 삭제 (관리자 전용, 하드 삭제)

    회원 생성이 관리자 전용이라 탈퇴도 관리자가 처리한다. 일반 사용자는 본인 계정이어도 403.
    """
    member = member_crud.get_member(db=db, member_id=member_id, include_inactive=True)
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # 관리자가 자기 계정을 지우면 current_user 도 지워진 객체가 되므로 삭제 전에 값을 잡아 둔다.
    actor_member_id = current_user.member_id
    deleted_member_id, deleted_role = member.member_id, member.role
    success = member_crud.delete_member(db=db, member_id=deleted_member_id)
    if not success:
        raise HTTPException(status_code=404, detail="Member not found")

    emit_from_request(
        db, request,
        action=Action.DELETE,
        resource_type=ResourceType.MEMBER,
        actor_member_id=actor_member_id,
        target_member_id=deleted_member_id,
        resource_id=deleted_member_id,
        metadata={"role": deleted_role},
    )

    return {"message": "Member deleted successfully"}

@router.patch("/{member_id}/status", response_model=MemberResponse)
def toggle_member_status(
        member_id: str,
        is_active: bool,
        request: Request,
        db: Session = Depends(get_db),
        current_user: Member = Depends(get_current_admin_user)
):
    """멤버 활성/비활성 상태 변경"""
    member = member_crud.get_member(db=db, member_id=member_id, include_inactive=True)
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    previous = member.is_active
    member.is_active = is_active
    member.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(member)

    emit_from_request(
        db, request,
        action=Action.STATUS_CHANGE,
        resource_type=ResourceType.MEMBER,
        actor_member_id=current_user.member_id,
        target_member_id=member.member_id,
        resource_id=member.member_id,
        metadata={"from": previous, "to": is_active},
    )
    return member


# @router.get("/{member_id}/services")
# def get_member_services(
#         member_id: str,
#         skip: int = Query(0, ge=0, description="건너뛸 항목 수"),
#         limit: int = Query(100, ge=1, le=1000, description="조회할 항목 수"),
#         db: Session = Depends(get_db),
#         current_user = Depends(get_current_user)
# ):
#     """특정 멤버가 생성한 서비스 목록 조회"""
#     # 권한 검증
#     check_member_access(current_user, member_id)
#     # 멤버 존재 여부 확인
#     member = member_crud.get_member(db=db, member_id=member_id)
#     if not member:
#         raise HTTPException(status_code=404, detail="Member not found")
#
#     # 해당 멤버가 생성한 서비스 조회
#     services, total = service_crud.get_services(
#         db=db,
#         skip=skip,
#         limit=limit,
#         creator_id=member_id
#     )
#
#     return {
#         "services": services,
#         "total": total,
#         "page": (skip // limit) + 1,
#         "size": limit,
#         "member": member
#     }
