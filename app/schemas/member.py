import re
from datetime import datetime
from typing import List, Literal, Optional, TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

# 타입 체킹할 때만 import (순환 참조 방지)
if TYPE_CHECKING:
    from .service import ServiceResponse

ACCESS_TOKEN_EXPIRE_MINUTES = 30
_MEMBER_ID_PATTERN = re.compile(r"^[a-z0-9-]{5,45}$")
_PASSWORD_PATTERN = re.compile(r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[\W_]).{8,16}$")
_PHONE_PATTERN = re.compile(r"^\d+$")

# 권한 판단은 role == "admin" 하나뿐이다. 오타("Admin")나 임의 값이 저장돼 조용히 일반 사용자가 되지 않게 입력을 두 값으로 묶는다.
MemberRole = Literal["user", "admin"]


def _validate_member_id_value(v: str) -> str:
    if not _MEMBER_ID_PATTERN.match(v):
        raise ValueError("아이디는 알파벳 소문자, 숫자, '-' 조합으로 5~45자여야 합니다.")
    return v


def _validate_password_value(v: str) -> str:
    if not _PASSWORD_PATTERN.match(v):
        raise ValueError("비밀번호는 8~16자 영문 대소문자, 숫자, 특수문자를 포함해야 합니다.")
    if len(v.encode("utf-8")) > 72:
        raise ValueError("비밀번호가 너무 깁니다. 더 짧은 비밀번호를 사용해주세요.")
    return v


def _validate_phone_value(v: Optional[str]) -> Optional[str]:
    if v and not _PHONE_PATTERN.match(v):
        raise ValueError("연락처는 숫자만 입력해야 합니다.")
    return v

# Member 스키마
class MemberBase(BaseModel):
    name: str  # 이름 (필수)
    member_id: str  # 아이디 (필수)
    email: EmailStr  # 이메일 (필수)
    phone: Optional[str] = None  # 연락처
    role: MemberRole = "user"  # 역할 (사용자/관리자)
    is_active: bool = True
    description: Optional[str] = None  # 설명 (선택사항)


class MemberCreate(MemberBase):
    password: str  # 비밀번호 (생성시에만 필요)
    password_confirm: str  # 비밀번호 확인 추가

    @field_validator("member_id")
    @classmethod
    def validate_member_id(cls, v):
        return _validate_member_id_value(v)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v):
        return _validate_password_value(v)

    @field_validator("password_confirm")
    @classmethod
    def passwords_match(cls, v, info):
        if "password" in info.data and v != info.data["password"]:
            raise ValueError("비밀번호와 비밀번호 확인이 일치하지 않습니다.")
        return v

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v):
        return _validate_phone_value(v)


class MemberUpdate(BaseModel):
    name: Optional[str] = None
    member_id: Optional[str] = None
    email: Optional[EmailStr] = None
    password: Optional[str] = None  # 비밀번호 변경
    phone: Optional[str] = None
    role: Optional[MemberRole] = None
    is_active: Optional[bool] = None
    description: Optional[str] = None

    @field_validator("member_id")
    @classmethod
    def validate_member_id(cls, v):
        if v is None:
            return v
        return _validate_member_id_value(v)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v):
        if v is None:
            return v
        return _validate_password_value(v)


class MemberResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    member_id: str
    email: str
    phone: Optional[str] = None
    role: str
    is_active: bool
    created_at: datetime
    updated_at: datetime
    last_login: Optional[datetime] = None
    description: Optional[str] = None


class MemberDetailResponse(MemberResponse):
    created_services: List['ServiceResponse'] = []  # 문자열로 forward reference 사용


class MemberListResponse(BaseModel):
    data: List[MemberResponse]
    total: int
    page: int
    size: int


# 인증 관련 스키마
class LoginRequest(BaseModel):
    # 길이 상한은 형식 검사가 아니라 입력 크기 제한이다. 예전 규칙으로 만든 비밀번호도 로그인할 수 있게 규칙은 걸지 않는다.
    member_id: str = Field(max_length=100)
    password: str = Field(max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = ACCESS_TOKEN_EXPIRE_MINUTES * 60  # 초 단위


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v):
        # 회원 생성과 같은 규칙을 쓴다.
        return _validate_password_value(v)
