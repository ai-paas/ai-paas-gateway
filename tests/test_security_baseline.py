"""보안 기준선 회귀 테스트 (2026-12-10 점검 F-01, F-11, 배포 차단 조건 4~6).

- 서명키가 비었거나 짧거나 예시값이면 기동하지 않는다.
- 운영(APP_ENV 미지정)에서는 API 문서와 스키마 경로를 열지 않는다.
- 승인 목록 밖의 모든 라우트는 토큰 없이 401 이나 403 이다.
- 일반 사용자는 자기 역할이나 다른 회원의 권한을 바꿀 수 없다.
"""
import os
import re
import secrets
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import jwt
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from jwt.utils import base64url_encode

from app.auth import AuthService, get_current_user
from app.config import Settings, settings, validate_signing_key
from app.database import get_db
from app.main import api_docs_urls, app

API = "/api/v1"

# 토큰 없이 열려 있어야 하는 라우트. 늘릴 때는 이유를 함께 적는다.
PUBLIC_ROUTES = {
    ("GET", "/"),  # 서비스 이름과 버전
    ("GET", "/health"),  # 상태 확인
    ("POST", f"{API}/auth/login"),
    ("POST", f"{API}/auth/token"),  # Swagger OAuth2 password flow 로그인
    ("POST", f"{API}/auth/refresh"),  # refresh 쿠키로 인증
    ("POST", f"{API}/auth/logout"),
    ("GET", f"{API}/models/{{model_id}}/files/temp-kaggle-download"),  # 시연용 HMAC 서명 링크(임시 코드)
}


# ── 서명키 기동 검사 ────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "<jwt-secret>",
        "${JWT_SECRET_KEY}",
        "secret",
        "dev-secret-change-me",
        "change-me-minimum-32-characters",  # 예전 .env.example 값
        "a" * 48,
        "ab" * 24,
        secrets.token_urlsafe(48)[:31],  # 31바이트
    ],
    ids=["none", "empty", "angle", "dollar", "word", "change-me", "old-example", "repeat", "two-chars", "31-bytes"],
)
def test_signing_key_rejects_weak_values(value):
    with pytest.raises(ValueError, match="JWT_SECRET_KEY") as exc:
        validate_signing_key("JWT_SECRET_KEY", value)
    if value and len(value) >= 8:  # 짧은 단어는 안내 문구에 우연히 들어 있을 수 있다
        assert value not in str(exc.value)  # 오류에 값이 실리지 않는다


def test_signing_key_accepts_random_value():
    validate_signing_key("JWT_SECRET_KEY", secrets.token_urlsafe(48))


def test_settings_refuse_weak_key_outside_dev(monkeypatch):
    monkeypatch.setattr(Settings, "APP_ENV", "")
    monkeypatch.setattr(Settings, "JWT_SECRET_KEY", "change-me-minimum-32-characters")
    with pytest.raises(ValueError, match="JWT_SECRET_KEY"):
        Settings()


def test_settings_require_key_when_app_env_is_missing(monkeypatch):
    """APP_ENV 가 없거나 dev 가 아니면 운영으로 보고, 키가 없으면 기동하지 않는다."""
    monkeypatch.setattr(Settings, "JWT_SECRET_KEY", None)
    for app_env in ("", "prod", "development"):
        monkeypatch.setattr(Settings, "APP_ENV", app_env)
        with pytest.raises(ValueError, match="JWT_SECRET_KEY"):
            Settings()


def test_settings_dev_uses_temporary_random_key(monkeypatch):
    monkeypatch.setattr(Settings, "APP_ENV", "dev")
    monkeypatch.setattr(Settings, "JWT_SECRET_KEY", None)
    first, second = Settings(), Settings()
    validate_signing_key("JWT_SECRET_KEY", first.JWT_SECRET_KEY)
    assert first.JWT_SECRET_KEY != second.JWT_SECRET_KEY  # 재시작마다 바뀐다


@pytest.mark.parametrize("alg", ["RS256", "ES256", "none", ""])
def test_settings_refuse_non_hmac_jwt_algorithm(monkeypatch, alg):
    monkeypatch.setattr(Settings, "JWT_ALGORITHM", alg)
    with pytest.raises(ValueError, match="JWT_ALGORITHM"):
        Settings()


def _swap_payload(token: str, payload: bytes) -> str:
    header, _, signature = token.split(".")
    return f"{header}.{base64url_encode(payload).decode()}.{signature}"


def test_token_round_trip_and_forged_tokens_rejected():
    """발급한 토큰은 통과하고, 다른 키, alg=none, 만료, 서명은 두고 내용만 바꾼 토큰은 401 이다."""
    token = AuthService.create_access_token({"sub": "member-1", "role": "user"})
    assert AuthService.verify_token(token) == {"member_id": "member-1", "type": "access"}

    claims = {"sub": "member-1", "type": "access"}
    forged = [
        jwt.encode(claims, secrets.token_urlsafe(48), algorithm="HS256"),
        jwt.encode(claims, None, algorithm="none"),
        AuthService.create_access_token({"sub": "member-1"}, expires_delta=timedelta(seconds=-1)),
        _swap_payload(token, b'{"sub":"admin","type":"access"}'),  # 서명은 그대로 두고 내용만 바꿈
    ]
    for bad in forged:
        with pytest.raises(HTTPException) as exc:
            AuthService.verify_token(bad)
        assert exc.value.status_code == 401


def test_settings_refuse_placeholder_db_password(monkeypatch):
    monkeypatch.setattr(Settings, "DATABASE_URL", "postgresql://gateway:change-me@db:5432/gateway")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        Settings()


@pytest.mark.parametrize(
    "field, url",
    [
        ("ANY_CLOUD_TARGET_BASE_URL", "http://10.0.0.5:8888"),
        ("ANY_CLOUD_TARGET_BASE_URL", "http://any-cloud.internal:8888"),
        ("ANY_CLOUD_TARGET_WS_URL", "ws://10.0.0.5:8888"),
    ],
)
def test_any_cloud_plaintext_backend_refused_outside_dev(monkeypatch, field, url):
    monkeypatch.setattr(Settings, "APP_ENV", "")
    monkeypatch.setattr(Settings, "ANY_CLOUD_ENABLED", True)
    monkeypatch.setattr(Settings, "ANY_CLOUD_ALLOW_PLAINTEXT_BACKEND", False)
    monkeypatch.setattr(Settings, field, url)
    with pytest.raises(ValueError, match=field) as exc:
        Settings()
    assert url not in str(exc.value)  # 오류에 주소를 싣지 않는다


@pytest.mark.parametrize(
    "app_env, allow, url",
    [
        ("", False, "http://127.0.0.1:8888"),  # 루프백 평문
        ("", False, "http://localhost:8888"),
        ("", False, "http://[::1]:8888"),
        ("", False, "https://any-cloud.internal"),  # TLS
        ("", True, "http://10.0.0.5:8888"),  # 명시적으로 허용
        ("dev", False, "http://10.0.0.5:8888"),  # 개발 모드
    ],
)
def test_any_cloud_backend_allowed_cases(monkeypatch, app_env, allow, url):
    monkeypatch.setattr(Settings, "APP_ENV", app_env)
    monkeypatch.setattr(Settings, "ANY_CLOUD_ENABLED", True)
    monkeypatch.setattr(Settings, "ANY_CLOUD_ALLOW_PLAINTEXT_BACKEND", allow)
    monkeypatch.setattr(Settings, "ANY_CLOUD_TARGET_BASE_URL", url)
    monkeypatch.setattr(Settings, "ANY_CLOUD_TARGET_WS_URL", "")
    Settings()


def test_env_example_leaves_secrets_empty():
    """예시 파일의 비밀값이 그대로 운영에 들어가지 않게 값을 비워 둔다."""
    example = Path(__file__).resolve().parent.parent / ".env.example"
    filled = []
    for line in example.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
        is_secret = re.search(r"(PASSWORD|SECRET_KEY|API_KEY|_TOKEN|DATABASE_URL)$", m.group(1)) if m else None
        if is_secret and m.group(2).strip():
            filled.append(m.group(1))
    assert filled == []


def test_tests_never_target_real_servers():
    """conftest 가 .env 의 개발 DB와 상류 주소를 로컬 값으로 덮는다. 테스트가 실제 서버로 나가지 않게."""
    assert settings.DATABASE_URL == "sqlite://"
    for url in (settings.PROXY_TARGET_BASE_URL, settings.HUB_CONNECT_TARGET_BASE_URL, settings.ANY_CLOUD_TARGET_BASE_URL):
        assert url == "http://127.0.0.1:9"
    assert settings.JWT_SECRET_KEY == os.environ["JWT_SECRET_KEY"]  # .env 의 실제 서명키가 아니다
    assert settings.ANY_CLOUD_ENABLED  # .env 값과 상관없이 Any Cloud 라우트를 시험한다


# ── API 문서 노출 ─────────────────────────────────────────────────────────

def test_docs_closed_outside_dev():
    client = TestClient(FastAPI(**api_docs_urls(False)))
    for path in ("/docs", "/redoc", f"{API}/openapi.json"):
        assert client.get(path).status_code == 404, path


def test_docs_open_in_dev():
    client = TestClient(FastAPI(**api_docs_urls(True)))
    for path in ("/docs", "/redoc", f"{API}/openapi.json"):
        assert client.get(path).status_code == 200, path


def test_app_docs_follow_app_env():
    assert (app.docs_url is not None) == settings.IS_DEV
    assert (app.openapi_url is not None) == settings.IS_DEV


# ── 인증 기본 거부 ────────────────────────────────────────────────────────

def _registered_routes():
    for route in app.routes:
        if isinstance(route, APIRoute):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                yield method, route.path


def test_public_allowlist_has_no_stale_entries():
    assert PUBLIC_ROUTES <= set(_registered_routes())


def test_every_route_rejects_anonymous_requests(db, monkeypatch):
    """새 라우트에 인증 의존성을 빠뜨리면 여기서 걸린다."""
    monkeypatch.setattr(settings, "ANY_CLOUD_ENABLED", True)  # 꺼져 있으면 인증 전에 503 이 난다

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        failures = []
        for method, path in _registered_routes():
            if (method, path) in PUBLIC_ROUTES:
                continue
            url = re.sub(r"\{[^}]+\}", "1", path)
            status = client.request(method, url).status_code
            if status not in (401, 403):
                failures.append(f"{method} {path} -> {status}")
    finally:
        app.dependency_overrides.clear()
    assert failures == []


# ── 기능 단위 인가: 권한 변경 ─────────────────────────────────────────────

@contextmanager
def _client_as(db, member):
    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: member
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("field, value", [("role", "admin"), ("is_active", True), ("member_id", "someone-else")])
def test_user_cannot_change_own_privileged_fields(db, sample_member, field, value):
    with _client_as(db, sample_member) as client:
        response = client.put(f"{API}/members/{sample_member.member_id}", json={field: value})
    assert response.status_code == 403
    db.refresh(sample_member)
    assert sample_member.role == "user"
    assert sample_member.member_id == "testuser"


def test_user_cannot_create_members(db, sample_member):
    body = {
        "name": "new admin",
        "member_id": "new-admin",
        "email": "new-admin@example.com",
        "role": "admin",
        "password": "Aa1!aaaa",
        "password_confirm": "Aa1!aaaa",
    }
    with _client_as(db, sample_member) as client:
        response = client.post(f"{API}/members/", json=body)
    assert response.status_code == 403


def test_user_cannot_change_other_member_status(db, sample_member, admin_member):
    with _client_as(db, sample_member) as client:
        response = client.patch(f"{API}/members/{admin_member.member_id}/status", params={"is_active": False})
    assert response.status_code == 403
    db.refresh(admin_member)
    assert admin_member.is_active is True
