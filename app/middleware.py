import logging
import re
import time
import uuid
from urllib.parse import unquote_plus

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from app.auth import AuthService
from app.config import settings
from app.logging_config import get_access_logger

_fallback_logger = logging.getLogger(__name__)

# 클라이언트가 보낸 X-Request-ID 는 이 형식일 때만 그대로 쓴다. audit_logs.request_id 가 String(64) 라
# 길거나 형식이 다른 값을 받으면 감사 기록 INSERT 가 실패하고 best-effort emit 이 기록을 버린다.
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")

# 경로와 상관없이 access log 에서 값을 가리는 쿼리 키 (대소문자 무시)
_SENSITIVE_QUERY_KEYS = frozenset(
    {"sig", "signature", "token", "access_token", "refresh_token", "password", "code"}
)


def _resolve_request_id(incoming: str | None) -> str:
    if incoming and _REQUEST_ID_RE.fullmatch(incoming):
        return incoming
    return str(uuid.uuid4())


def _mask_query(query: str) -> str:
    """민감한 쿼리 키의 값만 *** 로 바꾼다. 다른 키는 그대로 둔다."""
    if not query:
        return "-"
    pairs = []
    for pair in query.split("&"):
        key, sep, _ = pair.partition("=")
        if sep and unquote_plus(key).lower() in _SENSITIVE_QUERY_KEYS:
            pair = f"{key}=***"
        pairs.append(pair)
    return "&".join(pairs)


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        start_time = time.perf_counter()
        request_id = _resolve_request_id(request.headers.get("X-Request-ID"))
        request.state.request_id = request_id

        response: Response | None = None
        status_code = 500

        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
            try:
                log_data = self._build_log_data(request, request_id, status_code, start_time, duration_ms)
                get_access_logger().info("access", extra={"event_data": log_data})
            except Exception:
                _fallback_logger.exception("Failed to write access log")
            try:
                from app.services import api_metrics_service
                api_metrics_service.record(request.url.path, status_code, duration_ms)
            except Exception:
                _fallback_logger.exception("Failed to record api metric")

    def _build_log_data(
        self,
        request: Request,
        request_id: str,
        status_code: int,
        start_time: float,
        duration_ms: float | None = None,
    ) -> dict:
        if duration_ms is None:
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
        path = request.url.path
        is_masked_path = path in settings.LOG_ACCESS_MASK_PATHS

        member_id = "masked" if is_masked_path else self._extract_member_id(request)
        query_string = "-" if is_masked_path else _mask_query(request.url.query)

        data = {
            "request_id": request_id,
            "method": request.method,
            "path": path,
            "query": query_string,
            "status": status_code,
            "duration_ms": duration_ms,
            "client_ip": self._extract_client_ip(request),
            "member_id": member_id,
            "user_agent": request.headers.get("user-agent", "-"),
        }
        if is_masked_path:
            data["masked"] = True
        return data

    @staticmethod
    def _extract_client_ip(request: Request) -> str:
        # X-Forwarded-For 는 클라이언트가 마음대로 넣을 수 있어 직접 읽지 않는다.
        # 신뢰하는 프록시(uvicorn FORWARDED_ALLOW_IPS) 뒤라면 uvicorn 이 request.client 를 바꿔 준다.
        if request.client:
            return request.client.host

        return "-"

    @staticmethod
    def _extract_member_id(request: Request) -> str:
        state_member_id = getattr(request.state, "member_id", None)
        if state_member_id:
            return state_member_id

        authorization = request.headers.get("authorization")
        if not authorization or not authorization.lower().startswith("bearer "):
            return "anonymous"

        token = authorization.split(" ", 1)[1].strip()
        if not token:
            return "anonymous"

        try:
            token_data = AuthService.verify_token(token)
            return token_data.get("member_id", "anonymous")
        except Exception:
            return "anonymous"
