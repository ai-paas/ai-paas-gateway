import math
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

import bcrypt
import jwt
from fastapi import Depends, HTTPException, WebSocket, WebSocketException, status
from fastapi.security import HTTPBearer, OAuth2PasswordBearer
from sqlalchemy.orm import Session

from app.config import settings
from app.cruds import member_crud
from app.database import get_db

security = HTTPBearer()
optional_security = HTTPBearer(auto_error=False)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_STR}/auth/token")

# 이 서비스가 발급한 토큰만 받는다. 같은 키를 쓰는 다른 발급자의 토큰을 섞어 쓰지 못하게 한다.
JWT_ISSUER = "ai-paas-gateway"
JWT_AUDIENCE = "ai-paas-gateway"

# 폐기한 토큰 -> 만료 시각(epoch 초). 프로세스 메모리라 재시작하면 비워진다(워커 1개 전제).
TOKEN_BLACKLIST: dict[str, float] = {}
_BLACKLIST_LOCK = threading.Lock()


class TokenBlacklistManager:
    @staticmethod
    def add_token(token: str, expires_at: float):
        now = time.time()
        with _BLACKLIST_LOCK:
            # 만료된 토큰은 어차피 거부되므로 목록에서 빼 목록이 끝없이 커지지 않게 한다.
            for expired in [t for t, exp in TOKEN_BLACKLIST.items() if exp <= now]:
                del TOKEN_BLACKLIST[expired]
            TOKEN_BLACKLIST[token] = expires_at
        return False

    @staticmethod
    def is_token_blacklisted(token: str) -> bool:
        return token in TOKEN_BLACKLIST

    @staticmethod
    def remove_token(token: str):
        with _BLACKLIST_LOCK:
            TOKEN_BLACKLIST.pop(token, None)
        return False


class LoginThrottle:
    """로그인 실패를 아이디별, 접속 IP별로 세어 기준을 넘으면 잠근다(무차별 대입, 비밀번호 뿌리기 방어).

    잠긴 동안은 비밀번호를 확인하지 않고 429 와 Retry-After 를 돌려준다. bcrypt 계산도 하지 않는다.
    서버에서 sleep 으로 늦추지 않는 것은 요청마다 워커 스레드를 붙잡아 그 자체가 서비스 거부가 되기 때문이다.
    아이디가 없어도 같은 방식으로 세므로 응답으로 아이디 존재 여부가 드러나지 않는다.
    기록은 프로세스 메모리에 둔다. 이미지 CMD 는 워커 1개이고, 재시작하면 초기화된다.
    워커나 인스턴스를 늘리면 Redis 같은 공유 저장소로 옮겨야 기준이 지켜진다.
    """

    _PRUNE_AT = 10_000

    def __init__(self):
        self._lock = threading.Lock()
        # (종류, 값) -> [창 안 실패 수, 창 시작, 잠금 해제 시각]. 시각은 time.monotonic().
        self._entries: dict[tuple[str, str], list] = {}

    @staticmethod
    def _keys(member_id: Optional[str], ip: Optional[str]) -> list[tuple[str, str]]:
        keys = [("member", (member_id or "").strip().lower()[:100])]
        if ip:
            keys.append(("ip", ip))
        return keys

    @staticmethod
    def _limit(kind: str) -> int:
        return settings.LOGIN_MAX_FAILURES if kind == "member" else settings.LOGIN_IP_MAX_FAILURES

    def retry_after(self, member_id: Optional[str], ip: Optional[str]) -> int:
        """잠겨 있으면 남은 초, 아니면 0."""
        now = time.monotonic()
        with self._lock:
            waits = [
                entry[2] - now
                for key in self._keys(member_id, ip)
                if (entry := self._entries.get(key)) and entry[2] > now
            ]
        return math.ceil(max(waits)) if waits else 0

    def record_failure(self, member_id: Optional[str], ip: Optional[str]) -> bool:
        """실패 한 번을 센다. 이번 실패로 잠겼으면 True."""
        now = time.monotonic()
        window = settings.LOGIN_FAILURE_WINDOW_SECONDS
        locked = False
        with self._lock:
            if len(self._entries) >= self._PRUNE_AT:
                for key in [k for k, e in self._entries.items() if e[2] <= now and now - e[1] > window]:
                    del self._entries[key]
            for key in self._keys(member_id, ip):
                entry = self._entries.get(key)
                if entry is None or now - entry[1] > window:
                    entry = self._entries[key] = [0, now, entry[2] if entry else 0.0]
                entry[0] += 1
                if entry[0] >= self._limit(key[0]):
                    entry[0], entry[1], entry[2] = 0, now, now + settings.LOGIN_LOCKOUT_SECONDS
                    locked = True
        return locked

    def record_success(self, member_id: Optional[str]) -> None:
        """성공하면 그 아이디의 실패 수만 지운다. IP 기록은 남긴다(자기 계정 로그인으로 IP 기록을 지우지 못하게)."""
        with self._lock:
            self._entries.pop(self._keys(member_id, None)[0], None)

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()


login_throttle = LoginThrottle()


class AuthService:
    @staticmethod
    def verify_password(plain_password: str, hashed_password: str) -> bool:
        pwd_bytes = plain_password.encode("utf-8")
        return bcrypt.checkpw(pwd_bytes, hashed_password.encode("utf-8"))

    @staticmethod
    def get_password_hash(password: str) -> str:
        pwd_bytes = password.encode("utf-8")
        return bcrypt.hashpw(pwd_bytes, bcrypt.gensalt(rounds=12)).decode("utf-8")

    @staticmethod
    def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
        to_encode = data.copy()
        if expires_delta:
            expire = datetime.utcnow() + expires_delta
        else:
            expire = datetime.utcnow() + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)

        to_encode.update({"exp": expire, "type": "access", "iss": JWT_ISSUER, "aud": JWT_AUDIENCE})
        return jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

    @staticmethod
    def create_refresh_token(data: dict):
        to_encode = data.copy()
        expire = datetime.utcnow() + timedelta(days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS)
        to_encode.update({"exp": expire, "type": "refresh", "iss": JWT_ISSUER, "aud": JWT_AUDIENCE})
        return jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

    @staticmethod
    def _decode(token: str) -> dict:
        # 만료(exp)가 없는 토큰은 영원히 유효하므로 받지 않는다.
        return jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
            issuer=JWT_ISSUER,
            audience=JWT_AUDIENCE,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )

    @staticmethod
    def verify_token(token: str):
        try:
            if TokenBlacklistManager.is_token_blacklisted(token):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has been revoked",
                )

            payload = AuthService._decode(token)
            member_id: str = payload.get("sub")
            token_type: str = payload.get("type")

            if member_id is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid token",
                )

            return {"member_id": member_id, "type": token_type}
        except jwt.InvalidTokenError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
            )

    @staticmethod
    def authenticate_member(db: Session, member_id: str, password: str):
        member = member_crud.get_member(db, member_id)
        if not member:
            AuthService.verify_password(password, _DUMMY_PASSWORD_HASH)
            return False
        if not AuthService.verify_password(password, member.password_hash):
            return False
        return member

    @staticmethod
    def revoke_token(token: str):
        """이 서비스가 서명한 토큰만 만료 시각까지 폐기 목록에 둔다.

        아무 문자열이나 넣으면 로그아웃을 반복 호출해 메모리를 채울 수 있다.
        """
        try:
            payload = AuthService._decode(token)
        except jwt.InvalidTokenError:
            return
        TokenBlacklistManager.add_token(token, float(payload["exp"]))


# 없는 아이디로 로그인해도 bcrypt 검증을 한 번 거쳐, 응답 시간으로 아이디 존재 여부가 드러나지 않게 한다.
# 실제 해시와 같은 방식(rounds=12)으로 기동 때 한 번 만든다. 원문은 버리므로 이 해시로는 아무도 로그인할 수 없다.
_DUMMY_PASSWORD_HASH = AuthService.get_password_hash(secrets.token_urlsafe(32))


def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
):
    token_data = AuthService.verify_token(token)

    if token_data["type"] != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type",
        )

    member = member_crud.get_member(db, token_data["member_id"])
    if member is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )

    return member


def get_current_admin_user(current_user=Depends(get_current_user)):
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return current_user


WS_BEARER_SUBPROTOCOL = "bearer"


def ws_bearer_subprotocol(websocket: WebSocket) -> Optional[str]:
    """클라이언트가 bearer 서브프로토콜을 제안했으면 accept 시 echo 할 값을 돌려준다.

    브라우저는 offer 한 서브프로토콜 중 하나를 서버가 돌려주지 않으면 연결을 끊는다.
    """
    offered = websocket.headers.get("sec-websocket-protocol", "")
    parts = [p.strip() for p in offered.split(",") if p.strip()]
    if parts and parts[0].lower() == WS_BEARER_SUBPROTOCOL:
        return WS_BEARER_SUBPROTOCOL
    return None


def _ws_extract_token(websocket: WebSocket) -> str:
    """WebSocket 핸드셰이크에서 access token 추출.

    - 서버-서버 클라이언트: `Authorization: Bearer <token>` 헤더
    - 브라우저: 헤더를 붙일 수 없으므로 `new WebSocket(url, ["bearer", "<token>"])`
      (토큰을 query string 에 싣지 않는다 — 액세스 로그·리버스 프록시에 남는다)
    """
    header = websocket.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        if token:
            return token

    parts = [p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    if len(parts) >= 2 and parts[0].lower() == WS_BEARER_SUBPROTOCOL:
        return parts[1]

    raise WebSocketException(
        code=status.WS_1008_POLICY_VIOLATION,
        reason="Missing credentials",
    )


def get_ws_current_user(
    websocket: WebSocket,
    db: Session = Depends(get_db),
):
    """WebSocket 용 `get_current_user`. 실패 시 핸드셰이크 단계에서 거부한다."""
    token = _ws_extract_token(websocket)
    try:
        token_data = AuthService.verify_token(token)
        if token_data["type"] != "access":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token type")
        member = member_crud.get_member(db, token_data["member_id"])
        if member is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    except HTTPException as exc:
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason=exc.detail)
    return member


def get_ws_admin_user(current_user=Depends(get_ws_current_user)):
    """WebSocket 용 `get_current_admin_user`."""
    if current_user.role != "admin":
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Admin access required",
        )
    return current_user


def verify_member_access(current_user, target_member_id: str):
    if current_user.member_id != target_member_id and current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied",
        )


def verify_admin_access(current_user):
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )


class MemberAccessChecker:
    def __init__(self, member_id_param: str = "member_id"):
        self.member_id_param = member_id_param

    def __call__(self, current_user=Depends(get_current_user)):
        def check_access(target_member_id: str):
            verify_member_access(current_user, target_member_id)
            return current_user

        return check_access


def check_member_access(current_user, member_id: str):
    verify_member_access(current_user, member_id)
    return current_user
