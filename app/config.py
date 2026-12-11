import ipaddress
import json
import logging
import os
import re
import secrets
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# .env.example 이나 문서의 예시값. 값 일부(change-me, example 등)나 값 전체(secret, admin 등)로 판단한다.
_PLACEHOLDER_RE = re.compile(
    r"change.?me|example|placeholder|^<.*>$|^\$\{.*\}$|^(secret|password|admin|test|dev)$",
    re.IGNORECASE,
)
_SIGNING_KEY_HINT = 'generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
# 어느 허용 목록에도 없을 주소(.invalid 는 예약 TLD). CORS 정규식이 이것까지 받으면 모든 Origin 을 받는 것으로 본다.
_CORS_PROBE_ORIGIN = "https://cors-probe.invalid"


def validate_signing_key(name: str, value: str | None) -> None:
    """서명키는 32바이트 이상 무작위 값만 받는다(HS256, RFC 7518 3.2). 오류에 값은 넣지 않는다."""
    if not value:
        raise ValueError(f"{name} environment variable is required; {_SIGNING_KEY_HINT}")
    if len(value.encode()) < 32:
        raise ValueError(f"{name} must be at least 32 bytes of random data; {_SIGNING_KEY_HINT}")
    if _PLACEHOLDER_RE.search(value) or len(set(value)) < 8:
        raise ValueError(f"{name} looks like a placeholder or repeated characters; {_SIGNING_KEY_HINT}")


def reject_placeholder(name: str, value: str | None) -> None:
    """상류 계정 비밀번호처럼 길이를 정할 수 없는 값은 예시값만 거부한다."""
    if value and _PLACEHOLDER_RE.search(value):
        raise ValueError(f"{name} looks like a placeholder value")


def require_tls_unless_loopback(name: str, url: str | None) -> None:
    """평문(http, ws) 주소는 같은 서버 안(루프백)일 때만 받는다. 오류에 주소는 넣지 않는다."""
    if not url:
        return
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "ws"):
        return
    host = parts.hostname or ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        raise ValueError(
            f"{name} sends plaintext {parts.scheme} to a non-loopback host; use https/wss, "
            "or set ANY_CLOUD_ALLOW_PLAINTEXT_BACKEND=true to accept it"
        )


def _get_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).lower() == "true"


def _get_list(name: str, default: list[str] | None = None) -> list[str]:
    raw = os.getenv(name, "")
    if not raw:
        return default[:] if default else []

    raw = raw.strip()
    if raw == "*":
        return ["*"]

    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            pass

    return [item.strip() for item in raw.split(",") if item.strip()]


class Settings:
    # 운영 여부는 fail-closed 로 판정한다. APP_ENV=dev 를 명시한 경우만 개발 모드다.
    APP_ENV: str = os.getenv("APP_ENV", "").strip().lower()
    DATABASE_URL: str = os.getenv("DATABASE_URL")
    # 앱 DB 세션의 statement_timeout(밀리초). 0 이면 끈다. 마이그레이션(alembic)에는 걸리지 않는다.
    DB_STATEMENT_TIMEOUT_MS: int = int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "30000"))

    API_V1_STR: str = os.getenv("API_V1_STR", "/api/v1")
    PROJECT_NAME: str = os.getenv("PROJECT_NAME", "AIPaaS Gateway Management API")
    HOST: str = os.getenv("HOST", "0.0.0.0")
    PORT: int = int(os.getenv("PORT", "8000"))
    DEBUG: bool = _get_bool("DEBUG", False)
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "info")

    CORS_ALLOW_ORIGINS: list[str] = _get_list("CORS_ALLOW_ORIGINS", ["*"])
    CORS_ALLOW_ORIGIN_REGEX: str = os.getenv("CORS_ALLOW_ORIGIN_REGEX", "")
    CORS_ALLOW_CREDENTIALS: bool = _get_bool("CORS_ALLOW_CREDENTIALS", True)
    CORS_ALLOW_METHODS: list[str] = _get_list("CORS_ALLOW_METHODS", ["*"])
    CORS_ALLOW_HEADERS: list[str] = _get_list("CORS_ALLOW_HEADERS", ["*"])
    # HSTS 유지 기간(초). 0 이면 보내지 않는다. 모든 접속이 https 이고 같은 호스트에 http 서비스가 없을 때만 켠다.
    SECURITY_HSTS_MAX_AGE: int = int(os.getenv("SECURITY_HSTS_MAX_AGE", "0"))

    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY")
    JWT_ALGORITHM: str = os.getenv("JWT_ALGORITHM", "HS256")
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("JWT_ACCESS_TOKEN_EXPIRE_MINUTES", "30"))
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = int(os.getenv("JWT_REFRESH_TOKEN_EXPIRE_DAYS", "7"))

    # 로그인 실패 잠금(무차별 대입 방어). 창(WINDOW) 안에서 아이디별로 LOGIN_MAX_FAILURES 번,
    # 접속 IP별로 LOGIN_IP_MAX_FAILURES 번 틀리면 LOGIN_LOCKOUT_SECONDS 동안 429 로 막는다.
    LOGIN_MAX_FAILURES: int = int(os.getenv("LOGIN_MAX_FAILURES", "5"))
    LOGIN_IP_MAX_FAILURES: int = int(os.getenv("LOGIN_IP_MAX_FAILURES", "20"))
    LOGIN_FAILURE_WINDOW_SECONDS: int = int(os.getenv("LOGIN_FAILURE_WINDOW_SECONDS", "900"))
    LOGIN_LOCKOUT_SECONDS: int = int(os.getenv("LOGIN_LOCKOUT_SECONDS", "900"))

    AUTH_REFRESH_COOKIE_NAME: str = os.getenv("AUTH_REFRESH_COOKIE_NAME", "refresh_token")
    AUTH_REFRESH_COOKIE_HTTPONLY: bool = _get_bool("AUTH_REFRESH_COOKIE_HTTPONLY", True)
    AUTH_REFRESH_COOKIE_SECURE: bool = _get_bool("AUTH_REFRESH_COOKIE_SECURE", False)
    AUTH_REFRESH_COOKIE_SAMESITE: str = os.getenv("AUTH_REFRESH_COOKIE_SAMESITE", "lax").lower()
    AUTH_REFRESH_COOKIE_DOMAIN: str = os.getenv("AUTH_REFRESH_COOKIE_DOMAIN", "")
    AUTH_REFRESH_COOKIE_PATH: str = os.getenv("AUTH_REFRESH_COOKIE_PATH", "/api/v1/auth")
    AUTH_REFRESH_COOKIE_MAX_AGE: int = int(
        os.getenv("AUTH_REFRESH_COOKIE_MAX_AGE", str(7 * 24 * 60 * 60))
    )

    LOG_DIR: str = os.getenv("LOG_DIR", "var/log")
    LOG_FILE_ENABLED: bool = _get_bool("LOG_FILE_ENABLED", True)
    LOG_ACCESS_ENABLED: bool = _get_bool("LOG_ACCESS_ENABLED", True)
    LOG_UVICORN_ACCESS_ENABLED: bool = _get_bool("LOG_UVICORN_ACCESS_ENABLED", False)
    LOG_JSON_FORMAT: bool = _get_bool("LOG_JSON_FORMAT", False)
    LOG_ROTATION_MAX_BYTES: int = int(os.getenv("LOG_ROTATION_MAX_BYTES", str(10 * 1024 * 1024)))
    LOG_ROTATION_BACKUP_COUNT: int = int(os.getenv("LOG_ROTATION_BACKUP_COUNT", "10"))
    LOG_ACCESS_MASK_PATHS: list[str] = _get_list(
        "LOG_ACCESS_MASK_PATHS",
        ["/api/v1/auth/login", "/api/v1/auth/refresh", "/api/v1/auth/logout"],
    )

    PROXY_ENABLED: bool = _get_bool("PROXY_ENABLED", False)
    PROXY_TARGET_BASE_URL: str = os.getenv("PROXY_TARGET_BASE_URL", "")
    PROXY_TARGET_PATH_PREFIX: str = os.getenv("PROXY_TARGET_PATH_PREFIX", "/api/v1")
    PROXY_TIMEOUT: float = float(os.getenv("PROXY_TIMEOUT", "30.0"))
    PROXY_CONNECT_TIMEOUT: float = float(os.getenv("PROXY_CONNECT_TIMEOUT", "5.0"))
    PROXY_STRUCTURE_PREDICTION_TIMEOUT: float = float(
        os.getenv("PROXY_STRUCTURE_PREDICTION_TIMEOUT", "300.0")
    )
    # RAG/LLM 생성은 기본 PROXY_TIMEOUT(30s)보다 오래 걸릴 수 있음.
    # 150s는 실측된 Ollama 연결 실패 확정 시간(~137s)에 여유를 둔 값 — 정상 상황을 늘려 받쳐주는
    # 용도이며, 업스트림이 응답 자체를 안 주는 hang 상황의 근본 해결책은 아니다.
    PROXY_RAG_TIMEOUT: float = float(os.getenv("PROXY_RAG_TIMEOUT", "150.0"))
    PROXY_MAX_CONNECTIONS: int = int(os.getenv("PROXY_MAX_CONNECTIONS", "100"))
    PROXY_MAX_KEEPALIVE_CONNECTIONS: int = int(os.getenv("PROXY_MAX_KEEPALIVE_CONNECTIONS", "20"))
    EXTERNAL_API_USERNAME: str = os.getenv("EXTERNAL_API_USERNAME", "")
    EXTERNAL_API_PASSWORD: str = os.getenv("EXTERNAL_API_PASSWORD", "")

    # 대용량 업로드 설정 (Dataset 등)
    PROXY_UPLOAD_TIMEOUT: float = float(os.getenv("PROXY_UPLOAD_TIMEOUT", "300.0"))

    # KB 생성/파일추가는 MLOps 스펙상 동일한 동기 경로(청킹+임베딩 후 응답)라
    # embedding 모델이 콜드 상태(오랜만에 호출)면 업스트림 응답까지 수 분 걸릴 수
    # 있음 (실측: 콜드 30초 초과 확인, 신고자 케이스 ~5분 / 웜 상태는 5~10초로
    # 빠름). 600s는 그 실측 최댓값(~5분)에 여유를 둔 값 — 콜드스타트 상한이
    # 정확히 얼마인지는 미확인(MLOps 확인 필요), 단발성 관측치 기반이라 재조정
    # 필요할 수 있음.
    PROXY_KB_INGEST_TIMEOUT: float = float(os.getenv("PROXY_KB_INGEST_TIMEOUT", "600.0"))

    # 고아 KB 대응 — 타임아웃 등으로 매핑이 저장되지 못한 KB 의 복구·회수 파라미터
    # ATTEMPT_TTL: orphan_suspect 시도를 지켜보는 기간 — 사용자가 목록을 다시 열 때까지의 여유.
    # ORPHAN_TTL : 복구되지 않은 고아를 업스트림에서 회수하기까지의 유예.
    # MAX_INGEST : 생성 요청이 아직 진행 중일 수 있는 최대 시간. 이 시간이 지난 pending 시도는
    #              프로세스 강제 종료로 남은 것으로 보고 복구 대상에 넣는다.
    #              PROXY_KB_INGEST_TIMEOUT(600s)에 여유를 더한 값이며, 콜드스타트 실측치가 없어 잠정값이다.
    KB_ATTEMPT_TTL_MINUTES: int = int(os.getenv("KB_ATTEMPT_TTL_MINUTES", "1440"))
    PROXY_KB_ORPHAN_TTL_MINUTES: int = int(os.getenv("PROXY_KB_ORPHAN_TTL_MINUTES", "10080"))
    KB_MAX_INGEST_SECONDS: int = int(os.getenv("KB_MAX_INGEST_SECONDS", "3600"))
    # 고아 정리 잡 — 업스트림 삭제라 되돌릴 수 없다. 기본은 dry-run 으로 대상만 로그에 남긴다.
    SCHEDULER_INCLUDE_KB_ORPHAN_CLEANUP: bool = _get_bool("SCHEDULER_INCLUDE_KB_ORPHAN_CLEANUP", False)
    KB_ORPHAN_CLEANUP_DRY_RUN: bool = _get_bool("KB_ORPHAN_CLEANUP_DRY_RUN", True)
    SCHEDULER_KB_ORPHAN_CLEANUP_HOURS: int = int(os.getenv("SCHEDULER_KB_ORPHAN_CLEANUP_HOURS", "6"))
    MAX_DATASET_FILE_SIZE: int = int(os.getenv("MAX_DATASET_FILE_SIZE", "1073741824"))  # 1GB

    HUB_CONNECT_ENABLED: bool = _get_bool("HUB_CONNECT_ENABLED", False)
    HUB_CONNECT_TARGET_BASE_URL: str = os.getenv("HUB_CONNECT_TARGET_BASE_URL", "")
    HUB_CONNECT_TARGET_PATH_PREFIX: str = os.getenv("HUB_CONNECT_TARGET_PATH_PREFIX", "/api/v1")
    HUB_CONNECT_TIMEOUT: float = float(os.getenv("HUB_CONNECT_TIMEOUT", "30.0"))
    HUB_CONNECT_CONNECT_TIMEOUT: float = float(os.getenv("HUB_CONNECT_CONNECT_TIMEOUT", "5.0"))
    HUB_CONNECT_MAX_CONNECTIONS: int = int(os.getenv("HUB_CONNECT_MAX_CONNECTIONS", "100"))
    HUB_CONNECT_MAX_KEEPALIVE_CONNECTIONS: int = int(os.getenv("HUB_CONNECT_MAX_KEEPALIVE_CONNECTIONS", "20"))
    HUB_CONNECT_API_USERNAME: str = os.getenv("HUB_CONNECT_API_USERNAME", "")
    HUB_CONNECT_API_PASSWORD: str = os.getenv("HUB_CONNECT_API_PASSWORD", "")

    # 대시보드 배경 작업 스케줄러 (in-process)
    # 운영(멀티 워커)에서는 별도 worker 프로세스로 띄우고 ENABLE_SCHEDULER=false 권장.
    ENABLE_SCHEDULER: bool = _get_bool("ENABLE_SCHEDULER", False)
    SCHEDULER_TRENDS_HOUR: int = int(os.getenv("SCHEDULER_TRENDS_HOUR", "0"))  # 매일 0시 daily_stats 재계산
    SCHEDULER_MV_REFRESH_MINUTES: int = int(os.getenv("SCHEDULER_MV_REFRESH_MINUTES", "30"))  # mat view refresh
    SCHEDULER_API_METRICS_FLUSH_MINUTES: int = int(os.getenv("SCHEDULER_API_METRICS_FLUSH_MINUTES", "1"))
    SCHEDULER_PROVIDER_HEALTH_MINUTES: int = int(os.getenv("SCHEDULER_PROVIDER_HEALTH_MINUTES", "1"))
    # API metrics flush 잡은 middleware의 in-process buffer에 의존 →
    # 별도 worker 프로세스에서 띄울 때는 false로 두어야 한다 (API 프로세스에만 켤 것).
    SCHEDULER_INCLUDE_API_METRICS: bool = _get_bool("SCHEDULER_INCLUDE_API_METRICS", True)

    # 개인 대시보드 서비스 카드/모니터링 캐시
    # TTL(분): 캐시가 이보다 오래되면 다음 요청에서 본인 서비스만 즉시(live) 재집계. 0이면 무한 캐시(스케줄러만 갱신).
    DASHBOARD_CACHE_TTL_MINUTES: int = int(os.getenv("DASHBOARD_CACHE_TTL_MINUTES", "10"))
    # 사용 모델 distinct 수 집계 여부 — 워크플로우 detail fan-out이라 비용 큼. 부담되면 false.
    DASHBOARD_INCLUDE_MODEL_COUNT: bool = _get_bool("DASHBOARD_INCLUDE_MODEL_COUNT", True)
    # 스케줄러 전체 서비스 pre-warm 잡 — MLOps(PROXY) 비활성 환경에선 의미 없으므로 default도 PROXY_ENABLED 의존 권장.
    SCHEDULER_INCLUDE_DASHBOARD: bool = _get_bool("SCHEDULER_INCLUDE_DASHBOARD", False)
    SCHEDULER_DASHBOARD_REFRESH_MINUTES: int = int(os.getenv("SCHEDULER_DASHBOARD_REFRESH_MINUTES", "10"))

    # 모델 visibility reconcile 잡 — MLOps visibility → gateway is_catalog 캐시 정정.
    # 목록 조회가 read-through로도 동기화하므로 backstop 용도. MLOps(PROXY) 필요.
    SCHEDULER_INCLUDE_MODEL_VISIBILITY: bool = _get_bool("SCHEDULER_INCLUDE_MODEL_VISIBILITY", False)
    SCHEDULER_MODEL_VISIBILITY_MINUTES: int = int(os.getenv("SCHEDULER_MODEL_VISIBILITY_MINUTES", "30"))

    # 워크플로우 매핑 reconcile 잡 — MLOps에서 사라진 워크플로우의 stale 매핑 soft-delete.
    # 목록 조회는 원격 장애/필터로 멀쩡한 매핑을 지울 위험이 있어 이 잡에만 위임. MLOps(PROXY) 필요.
    SCHEDULER_INCLUDE_WORKFLOW_RECONCILE: bool = _get_bool("SCHEDULER_INCLUDE_WORKFLOW_RECONCILE", False)
    SCHEDULER_WORKFLOW_RECONCILE_MINUTES: int = int(os.getenv("SCHEDULER_WORKFLOW_RECONCILE_MINUTES", "30"))

    ANY_CLOUD_ENABLED: bool = _get_bool("ANY_CLOUD_ENABLED", False)
    ANY_CLOUD_TARGET_BASE_URL: str = os.getenv("ANY_CLOUD_TARGET_BASE_URL", "")
    # 비워두면 TARGET_BASE_URL 의 scheme 만 ws/wss 로 바꿔 사용. WS 만 다른 호스트일 때 지정.
    ANY_CLOUD_TARGET_WS_URL: str = os.getenv("ANY_CLOUD_TARGET_WS_URL", "")
    # 운영에서 루프백이 아닌 평문(http, ws) 주소를 쓰려면 true 로 명시한다. 관리자 셸 트래픽이 평문으로 나간다.
    ANY_CLOUD_ALLOW_PLAINTEXT_BACKEND: bool = _get_bool("ANY_CLOUD_ALLOW_PLAINTEXT_BACKEND", False)
    ANY_CLOUD_TIMEOUT: float = float(os.getenv("ANY_CLOUD_TIMEOUT", "30.0"))
    ANY_CLOUD_CONNECT_TIMEOUT: float = float(os.getenv("ANY_CLOUD_CONNECT_TIMEOUT", "5.0"))
    ANY_CLOUD_MAX_CONNECTIONS: int = int(os.getenv("ANY_CLOUD_MAX_CONNECTIONS", "100"))
    ANY_CLOUD_MAX_KEEPALIVE_CONNECTIONS: int = int(os.getenv("ANY_CLOUD_MAX_KEEPALIVE_CONNECTIONS", "20"))

    def __init__(self):
        self.IS_DEV = self.APP_ENV == "dev"

        if not self.DATABASE_URL:
            raise ValueError("DATABASE_URL environment variable is required")
        reject_placeholder("DATABASE_URL password", urlsplit(self.DATABASE_URL).password)

        if not self.JWT_SECRET_KEY and self.IS_DEV:
            # 개발 모드에서만 임시 키를 쓴다. 재시작하면 바뀌어 발급한 토큰이 모두 무효가 된다.
            self.JWT_SECRET_KEY = secrets.token_urlsafe(48)
            logger.warning("APP_ENV=dev and JWT_SECRET_KEY is not set: using a temporary random key")
        validate_signing_key("JWT_SECRET_KEY", self.JWT_SECRET_KEY)
        # 서명키는 대칭 키 하나뿐이다. 공개 키 알고리즘이나 none 을 받으면 알고리즘 혼동으로 토큰을 위조할 여지가 생긴다.
        if self.JWT_ALGORITHM not in {"HS256", "HS384", "HS512"}:
            raise ValueError("JWT_ALGORITHM must be one of: HS256, HS384, HS512")

        for name in ("LOGIN_MAX_FAILURES", "LOGIN_IP_MAX_FAILURES", "LOGIN_FAILURE_WINDOW_SECONDS", "LOGIN_LOCKOUT_SECONDS"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be 1 or more")

        if self.AUTH_REFRESH_COOKIE_SAMESITE not in {"lax", "strict", "none"}:
            raise ValueError(
                "AUTH_REFRESH_COOKIE_SAMESITE must be one of: lax, strict, none"
            )

        if not self.CORS_ALLOW_ORIGINS and not self.CORS_ALLOW_ORIGIN_REGEX:
            raise ValueError("Either CORS_ALLOW_ORIGINS or CORS_ALLOW_ORIGIN_REGEX must be set")

        # credentials 를 허용하면 Starlette 가 '*' 대신 요청 Origin 을 그대로 돌려준다.
        # 그러면 아무 사이트나 사용자 쿠키를 실어 API 를 부르고 응답을 읽을 수 있어 운영에서는 막는다.
        if self.CORS_ALLOW_CREDENTIALS and not self.IS_DEV:
            regex = self.CORS_ALLOW_ORIGIN_REGEX
            if "*" in self.CORS_ALLOW_ORIGINS or (regex and re.fullmatch(regex, _CORS_PROBE_ORIGIN)):
                raise ValueError(
                    "CORS_ALLOW_ORIGINS must list explicit origins when CORS_ALLOW_CREDENTIALS is true "
                    "('*' or a match-all CORS_ALLOW_ORIGIN_REGEX is refused outside APP_ENV=dev); "
                    "list the frontend origins, or set CORS_ALLOW_CREDENTIALS=false"
                )

        if self.PROXY_ENABLED and not self.PROXY_TARGET_BASE_URL:
            raise ValueError("PROXY_TARGET_BASE_URL is required when PROXY_ENABLED is true")

        if self.PROXY_ENABLED:
            if not self.EXTERNAL_API_USERNAME:
                raise ValueError("EXTERNAL_API_USERNAME is required when PROXY_ENABLED is true")
            if not self.EXTERNAL_API_PASSWORD:
                raise ValueError("EXTERNAL_API_PASSWORD is required when PROXY_ENABLED is true")
            reject_placeholder("EXTERNAL_API_PASSWORD", self.EXTERNAL_API_PASSWORD)

        # 시도가 abandoned 로 포기된 뒤에야 정리가 손대야 한다. 뒤집히면 복구 가능한 KB가
        # 복구 기회를 얻기 전에 삭제된다.
        if self.KB_ATTEMPT_TTL_MINUTES >= self.PROXY_KB_ORPHAN_TTL_MINUTES:
            raise ValueError(
                "KB_ATTEMPT_TTL_MINUTES must be less than PROXY_KB_ORPHAN_TTL_MINUTES"
            )

        # 창이 게이트웨이 타임아웃보다 짧으면, 아직 응답을 기다리는 생성 요청의 pending 시도가
        # 복구 대상이 되어 생성 경로와 같은 KB 의 매핑을 두고 경합한다.
        if self.KB_MAX_INGEST_SECONDS < self.PROXY_KB_INGEST_TIMEOUT:
            raise ValueError(
                "KB_MAX_INGEST_SECONDS must be >= PROXY_KB_INGEST_TIMEOUT"
            )

        if self.HUB_CONNECT_ENABLED and not self.HUB_CONNECT_TARGET_BASE_URL:
            raise ValueError("HUB_CONNECT_TARGET_BASE_URL is required when HUB_CONNECT_ENABLED is true")

        if self.HUB_CONNECT_ENABLED:
            if not self.HUB_CONNECT_API_USERNAME:
                raise ValueError("HUB_CONNECT_API_USERNAME is required when HUB_CONNECT_ENABLED is true")
            if not self.HUB_CONNECT_API_PASSWORD:
                raise ValueError("HUB_CONNECT_API_PASSWORD is required when HUB_CONNECT_ENABLED is true")
            reject_placeholder("HUB_CONNECT_API_PASSWORD", self.HUB_CONNECT_API_PASSWORD)

        # Any Cloud 관리자 셸 WebSocket 도 이 주소로 나간다. 운영에서 평문은 루프백만 허용한다.
        if self.ANY_CLOUD_ENABLED and not self.IS_DEV:
            if self.ANY_CLOUD_ALLOW_PLAINTEXT_BACKEND:
                logger.warning("ANY_CLOUD_ALLOW_PLAINTEXT_BACKEND=true: Any Cloud traffic may be sent in plaintext")
            else:
                require_tls_unless_loopback("ANY_CLOUD_TARGET_BASE_URL", self.ANY_CLOUD_TARGET_BASE_URL)
                require_tls_unless_loopback("ANY_CLOUD_TARGET_WS_URL", self.ANY_CLOUD_TARGET_WS_URL)


settings = Settings()
