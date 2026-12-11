"""로그인 실패 잠금(무차별 대입 방어), 실패 감사 기록, 토큰 검증과 폐기 회귀 테스트.

- 같은 아이디 5번, 같은 IP 20번 틀리면 잠기고, 잠긴 동안은 비밀번호가 맞아도 429 와 Retry-After.
- 없는 아이디도 같게 잠겨 응답으로 아이디 존재가 드러나지 않는다.
- /token, /change-password 도 같은 기록을 쓴다.
- 실패는 login_failed 로 남고 비밀번호는 남지 않는다.
- iss, aud, exp 가 없는 토큰은 거부, 로그아웃은 refresh 토큰도 폐기한다.
"""
import json
from contextlib import contextmanager
from datetime import datetime, timedelta

import jwt
import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app.auth import TOKEN_BLACKLIST, AuthService, get_current_user, login_throttle
from app.config import Settings, settings
from app.database import get_db
from app.main import app
from app.models.audit_log import AuditLog

API = "/api/v1"
PASSWORD = "Right-pass1!"
WRONG = "Wrong-pass9?"


@contextmanager
def _client(db, member=None):
    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    if member is not None:
        app.dependency_overrides[get_current_user] = lambda: member
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def member(db, sample_member):
    sample_member.password_hash = AuthService.get_password_hash(PASSWORD)
    db.flush()
    return sample_member


def _login(client, member_id, password):
    return client.post(f"{API}/auth/login", json={"member_id": member_id, "password": password})


def test_account_locks_after_five_failures_even_for_right_password(db, member):
    with _client(db) as client:
        statuses = [_login(client, "testuser", WRONG).status_code for _ in range(5)]
        locked = _login(client, "testuser", PASSWORD)
    assert statuses == [401] * 5
    assert locked.status_code == 429
    assert 0 < int(locked.headers["Retry-After"]) <= settings.LOGIN_LOCKOUT_SECONDS


def test_unknown_member_id_locks_the_same_way(db, member):
    with _client(db) as client:
        statuses = [_login(client, "no-such-user", WRONG).status_code for _ in range(6)]
    assert statuses == [401] * 5 + [429]


def test_success_clears_member_failures(db, member):
    with _client(db) as client:
        first = [_login(client, "testuser", WRONG).status_code for _ in range(4)]
        ok = _login(client, "testuser", PASSWORD)
        second = [_login(client, "testuser", WRONG).status_code for _ in range(4)]
    assert first == second == [401] * 4
    assert ok.status_code == 200


def test_ip_locks_after_failures_across_many_ids(db, member):
    # 아이디를 바꿔 가며 뿌려도 같은 IP 에서 20번 틀리면 다른 아이디 로그인도 막힌다.
    with _client(db) as client:
        statuses = [_login(client, f"spray-{i:02d}", WRONG).status_code for i in range(20)]
        blocked = _login(client, "testuser", PASSWORD)
    assert statuses == [401] * 20
    assert blocked.status_code == 429


def test_swagger_token_flow_shares_the_lock(db, member):
    with _client(db) as client:
        for _ in range(5):
            _login(client, "testuser", WRONG)
        response = client.post(f"{API}/auth/token", data={"username": "testuser", "password": PASSWORD})
    assert response.status_code == 429


def test_failed_login_is_audited_without_password(db, member):
    with _client(db) as client:
        for _ in range(5):
            _login(client, "testuser", WRONG)
    records = db.query(AuditLog).filter(AuditLog.action == "login_failed").order_by(AuditLog.id).all()
    assert len(records) == 5
    assert {(r.actor_member_id, r.target_member_id) for r in records} == {("anonymous", "testuser")}
    assert [r.metadata_json["locked"] for r in records] == [False] * 4 + [True]
    assert all(WRONG not in json.dumps(r.metadata_json) for r in records)


def test_locked_attempts_do_not_add_audit_rows(db, member):
    with _client(db) as client:
        for _ in range(8):
            _login(client, "testuser", WRONG)
    assert db.query(AuditLog).filter(AuditLog.action == "login_failed").count() == 5


def test_change_password_current_password_guessing_is_locked(db, member):
    with _client(db, member) as client:
        statuses = [
            client.post(
                f"{API}/auth/change-password",
                json={"current_password": WRONG, "new_password": "Brand-new2@"},
            ).status_code
            for _ in range(6)
        ]
    assert statuses == [400] * 5 + [429]


def test_login_rejects_oversized_input(db, member):
    with _client(db) as client:
        response = _login(client, "a" * 101, WRONG)
    assert response.status_code == 422


def test_lock_expires_after_lockout_seconds(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now[0])
    for _ in range(settings.LOGIN_MAX_FAILURES):
        login_throttle.record_failure("someone", None)
    assert login_throttle.retry_after("someone", None) == settings.LOGIN_LOCKOUT_SECONDS
    now[0] += settings.LOGIN_LOCKOUT_SECONDS + 1
    assert login_throttle.retry_after("someone", None) == 0


@pytest.mark.parametrize("name", ["LOGIN_MAX_FAILURES", "LOGIN_IP_MAX_FAILURES", "LOGIN_LOCKOUT_SECONDS"])
def test_settings_refuse_zero_limits(monkeypatch, name):
    monkeypatch.setattr(Settings, name, 0)
    with pytest.raises(ValueError, match=name):
        Settings()


# ── 토큰 ──────────────────────────────────────────────────────────────────

def test_tokens_without_issuer_audience_or_expiry_are_rejected():
    future = datetime.utcnow() + timedelta(minutes=5)
    base = {"sub": "testuser", "type": "access"}
    key, alg = settings.JWT_SECRET_KEY, settings.JWT_ALGORITHM
    bad_tokens = [
        jwt.encode({**base, "exp": future}, key, algorithm=alg),  # iss, aud 없음
        jwt.encode({**base, "iss": "ai-paas-gateway", "aud": "ai-paas-gateway"}, key, algorithm=alg),  # exp 없음
        jwt.encode({**base, "exp": future, "iss": "other", "aud": "ai-paas-gateway"}, key, algorithm=alg),
        jwt.encode({**base, "exp": future, "iss": "ai-paas-gateway", "aud": "other"}, key, algorithm=alg),
    ]
    for token in bad_tokens:
        with pytest.raises(Exception) as exc:
            AuthService.verify_token(token)
        assert getattr(exc.value, "status_code", None) == 401


def test_logout_revokes_refresh_cookie(db, member):
    with _client(db) as client:
        login = _login(client, "testuser", PASSWORD)
        assert login.status_code == 200
        access = login.json()["access_token"]
        assert client.post(f"{API}/auth/refresh").status_code == 200  # 쿠키로 갱신 가능
        refresh_cookie = client.cookies.get(settings.AUTH_REFRESH_COOKIE_NAME)
        client.post(f"{API}/auth/logout", headers={"Authorization": f"Bearer {access}"})
        client.cookies.set(settings.AUTH_REFRESH_COOKIE_NAME, refresh_cookie, path=settings.AUTH_REFRESH_COOKIE_PATH)
        after = client.post(f"{API}/auth/refresh")
    assert after.status_code == 401
    assert after.json()["detail"] == "Token has been revoked"


def test_revoke_ignores_strings_that_are_not_our_tokens():
    AuthService.revoke_token("not-a-token" * 100)
    assert TOKEN_BLACKLIST == {}
