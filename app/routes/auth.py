from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from app.auth import AuthService, get_current_user, login_throttle, optional_security
from app.config import settings
from app.cruds import member_crud
from app.database import get_db
from app.schemas.member import (
    ChangePasswordRequest,
    LoginRequest,
    MemberResponse,
    TokenResponse,
)
from app.services.audit_service import Action, ResourceType, emit_from_request

router = APIRouter(prefix="/auth", tags=["authentication"])


def _set_refresh_token_cookie(response: Response, refresh_token: str) -> None:
    cookie_kwargs = {
        "key": settings.AUTH_REFRESH_COOKIE_NAME,
        "value": refresh_token,
        "httponly": settings.AUTH_REFRESH_COOKIE_HTTPONLY,
        "secure": settings.AUTH_REFRESH_COOKIE_SECURE,
        "samesite": settings.AUTH_REFRESH_COOKIE_SAMESITE,
        "path": settings.AUTH_REFRESH_COOKIE_PATH,
        "max_age": settings.AUTH_REFRESH_COOKIE_MAX_AGE,
    }

    if settings.AUTH_REFRESH_COOKIE_DOMAIN:
        cookie_kwargs["domain"] = settings.AUTH_REFRESH_COOKIE_DOMAIN

    response.set_cookie(**cookie_kwargs)


def _client_ip(request: Request):
    # uvicorn 이 신뢰하는 프록시(FORWARDED_ALLOW_IPS) 뒤라면 X-Forwarded-For 를 반영한 값이다.
    return request.client.host if request.client else None


def _raise_if_locked(member_id: str, ip) -> None:
    retry_after = login_throttle.retry_after(member_id, ip)
    if retry_after:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )


def _authenticate_or_raise(db: Session, request: Request, member_id: str, password: str, flow: str):
    """잠금 확인 → 비밀번호 확인 → 실패면 세고 감사 기록 후 401, 성공이면 그 아이디의 실패 수를 지운다."""
    ip = _client_ip(request)
    _raise_if_locked(member_id, ip)

    member = AuthService.authenticate_member(db, member_id, password)
    if not member:
        locked = login_throttle.record_failure(member_id, ip)
        # 수행자는 알 수 없어 anonymous, 시도한 아이디는 대상으로 남긴다. 비밀번호는 남기지 않는다.
        emit_from_request(
            db, request,
            action=Action.LOGIN_FAILED,
            resource_type=ResourceType.MEMBER,
            actor_member_id="anonymous",
            target_member_id=member_id[:100],
            resource_id=member_id[:100],
            metadata={"flow": flow, "locked": locked},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect member_id or password"
        )

    login_throttle.record_success(member_id)
    return member


def _clear_refresh_token_cookie(response: Response) -> None:
    delete_kwargs = {
        "key": settings.AUTH_REFRESH_COOKIE_NAME,
        "path": settings.AUTH_REFRESH_COOKIE_PATH,
    }

    if settings.AUTH_REFRESH_COOKIE_DOMAIN:
        delete_kwargs["domain"] = settings.AUTH_REFRESH_COOKIE_DOMAIN

    response.delete_cookie(**delete_kwargs)


@router.post("/login", response_model=TokenResponse)
def login(
        login_data: LoginRequest,
        response: Response,
        request: Request,
        db: Session = Depends(get_db)
):
    """로그인

    같은 아이디로 LOGIN_MAX_FAILURES 번(기본 5), 같은 IP에서 LOGIN_IP_MAX_FAILURES 번(기본 20) 틀리면
    LOGIN_LOCKOUT_SECONDS(기본 900초) 동안 429 와 Retry-After 를 돌려준다. 잠긴 동안은 비밀번호가 맞아도 429.
    """
    member = _authenticate_or_raise(db, request, login_data.member_id, login_data.password, "login")

    if not member.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is deactivated"
        )

    access_token = AuthService.create_access_token(
        data={"sub": member.member_id, "role": member.role}
    )
    refresh_token = AuthService.create_refresh_token(
        data={"sub": member.member_id}
    )

    _set_refresh_token_cookie(response, refresh_token)
    member_crud.update_last_login(db=db, member_id=member.member_id)

    emit_from_request(
        db, request,
        action=Action.LOGIN,
        resource_type=ResourceType.MEMBER,
        actor_member_id=member.member_id,
        resource_id=member.member_id,
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60
    }


@router.post("/token", response_model=TokenResponse)
def login_for_swagger(
        response: Response,
        request: Request,
        form_data: OAuth2PasswordRequestForm = Depends(),
        db: Session = Depends(get_db)
):
    """Swagger OAuth2 password flow login. `username` 필드에 member_id를 입력. 실패 잠금은 `/login` 과 같다."""
    member = _authenticate_or_raise(db, request, form_data.username, form_data.password, "swagger_oauth2")

    if not member.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is deactivated"
        )

    access_token = AuthService.create_access_token(
        data={"sub": member.member_id, "role": member.role}
    )
    refresh_token = AuthService.create_refresh_token(
        data={"sub": member.member_id}
    )

    _set_refresh_token_cookie(response, refresh_token)
    member_crud.update_last_login(db=db, member_id=member.member_id)

    emit_from_request(
        db, request,
        action=Action.LOGIN,
        resource_type=ResourceType.MEMBER,
        actor_member_id=member.member_id,
        resource_id=member.member_id,
        metadata={"flow": "swagger_oauth2"},
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60
    }


@router.post("/refresh", response_model=TokenResponse)
def refresh_token(
        request: Request,
        response: Response,
        db: Session = Depends(get_db)
):
    """토큰 갱신"""
    refresh_token_value = request.cookies.get(settings.AUTH_REFRESH_COOKIE_NAME)
    if not refresh_token_value:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token cookie is missing"
        )

    token_data = AuthService.verify_token(refresh_token_value)

    if token_data["type"] != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type"
        )

    member = member_crud.get_member(db, token_data["member_id"])
    if not member or not member.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive"
        )

    new_access_token = AuthService.create_access_token(
        data={"sub": member.member_id, "role": member.role}
    )
    new_refresh_token = AuthService.create_refresh_token(
        data={"sub": member.member_id}
    )

    _set_refresh_token_cookie(response, new_refresh_token)

    return {
        "access_token": new_access_token,
        "token_type": "bearer",
        "expires_in": settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60
    }


@router.post("/logout")
def logout(
        response: Response,
        request: Request,
        db: Session = Depends(get_db),
        credentials: HTTPAuthorizationCredentials | None = Depends(optional_security)
):
    """로그아웃"""
    actor_member_id = None
    if credentials:
        try:
            token_data = AuthService.verify_token(credentials.credentials)
            actor_member_id = token_data.get("member_id")
        except HTTPException:
            actor_member_id = None
        AuthService.revoke_token(credentials.credentials)

    # refresh 토큰도 폐기해야 쿠키를 빼돌린 쪽이 로그아웃 뒤에 새 access 토큰을 받지 못한다.
    refresh_token_value = request.cookies.get(settings.AUTH_REFRESH_COOKIE_NAME)
    if refresh_token_value:
        AuthService.revoke_token(refresh_token_value)

    _clear_refresh_token_cookie(response)

    if actor_member_id:
        emit_from_request(
            db, request,
            action=Action.LOGOUT,
            resource_type=ResourceType.MEMBER,
            actor_member_id=actor_member_id,
            resource_id=actor_member_id,
        )

    return {"message": "Successfully logged out"}


@router.get("/me", response_model=MemberResponse)
def get_current_user_info(
        current_user=Depends(get_current_user)
):
    """현재 로그인한 사용자 정보 조회"""
    return current_user


@router.post("/change-password")
def change_password(
        password_data: ChangePasswordRequest,
        request: Request,
        current_user=Depends(get_current_user),
        db: Session = Depends(get_db)
):
    """비밀번호 변경 (현재 로그인 사용자 본인)

    현재 비밀번호가 틀리면 400. 새 비밀번호는 회원 생성과 같은 규칙(8~16자, 영문 대소문자, 숫자, 특수문자 포함)이며 어기면 422.
    현재 비밀번호 실패도 로그인 실패와 같이 세어, 토큰만 가진 사람이 현재 비밀번호를 대입하지 못하게 429 로 막는다.
    """
    ip = _client_ip(request)
    _raise_if_locked(current_user.member_id, ip)
    if not AuthService.verify_password(password_data.current_password, current_user.password_hash):
        login_throttle.record_failure(current_user.member_id, ip)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect"
        )
    login_throttle.record_success(current_user.member_id)

    new_password_hash = AuthService.get_password_hash(password_data.new_password)
    current_user.password_hash = new_password_hash
    db.commit()

    # 값은 남기지 않고 바뀐 필드 이름만 남긴다.
    emit_from_request(
        db, request,
        action=Action.UPDATE,
        resource_type=ResourceType.MEMBER,
        actor_member_id=current_user.member_id,
        target_member_id=current_user.member_id,
        resource_id=current_user.member_id,
        metadata={"fields": ["password"], "via": "change-password"},
    )
    return {"message": "Password changed successfully"}


@router.post("/validate-token")
def validate_token(
        current_user=Depends(get_current_user)
):
    """토큰 유효성 검증"""
    return {
        "valid": True,
        "member_id": current_user.member_id,
        "role": current_user.role
    }
