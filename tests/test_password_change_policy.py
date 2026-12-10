"""비밀번호 변경 경로(F-15)와 로그인 시간 차(F-13 일부) 회귀 테스트.

- 일반 사용자는 PUT /members/{id} 로 비밀번호를 바꿀 수 없다(400). 관리자 재설정은 된다.
- /auth/change-password 는 현재 비밀번호를 확인하고, 새 비밀번호에 회원 생성과 같은 규칙을 건다.
- 없는 아이디도 bcrypt 검증을 한 번 거친다.
"""
from contextlib import contextmanager

import bcrypt
import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app.auth import AuthService, get_current_user
from app.database import get_db
from app.main import app

API = "/api/v1"
OLD = "Old-pass1!"
NEW = "New-pass2@"


@contextmanager
def _client_as(db, member=None):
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
def user_with_password(db, sample_member):
    sample_member.password_hash = AuthService.get_password_hash(OLD)
    db.flush()
    return sample_member


def _password_is(member, plain):
    return bcrypt.checkpw(plain.encode(), member.password_hash.encode())


# ── PUT /members/{id} ────────────────────────────────────────────────────

def test_user_cannot_set_own_password_via_member_update(db, user_with_password):
    with _client_as(db, user_with_password) as client:
        response = client.put(f"{API}/members/{user_with_password.member_id}", json={"password": NEW})
    assert response.status_code == 400
    assert "/auth/change-password" in response.json()["detail"]
    db.refresh(user_with_password)
    assert _password_is(user_with_password, OLD)


def test_user_can_still_update_other_fields(db, user_with_password):
    with _client_as(db, user_with_password) as client:
        response = client.put(f"{API}/members/{user_with_password.member_id}", json={"name": "새 이름"})
    assert response.status_code == 200
    assert response.json()["name"] == "새 이름"


def test_admin_can_reset_password_via_member_update(db, admin_member, user_with_password):
    with _client_as(db, admin_member) as client:
        response = client.put(f"{API}/members/{user_with_password.member_id}", json={"password": NEW})
    assert response.status_code == 200
    db.refresh(user_with_password)
    assert _password_is(user_with_password, NEW)


# ── POST /auth/change-password ───────────────────────────────────────────

@pytest.mark.parametrize("weak", ["short1!", "alllowercase1!", "NoDigits!!", "NoSpecial123", "Toolong-pass1234!"])
def test_change_password_rejects_weak_new_password(db, user_with_password, weak):
    with _client_as(db, user_with_password) as client:
        response = client.post(
            f"{API}/auth/change-password", json={"current_password": OLD, "new_password": weak}
        )
    assert response.status_code == 422
    db.refresh(user_with_password)
    assert _password_is(user_with_password, OLD)


def test_change_password_requires_current_password(db, user_with_password):
    with _client_as(db, user_with_password) as client:
        response = client.post(
            f"{API}/auth/change-password", json={"current_password": "Wrong-pass3#", "new_password": NEW}
        )
    assert response.status_code == 400
    db.refresh(user_with_password)
    assert _password_is(user_with_password, OLD)


def test_change_password_with_valid_values(db, user_with_password):
    with _client_as(db, user_with_password) as client:
        response = client.post(
            f"{API}/auth/change-password", json={"current_password": OLD, "new_password": NEW}
        )
    assert response.status_code == 200
    db.refresh(user_with_password)
    assert _password_is(user_with_password, NEW)


# ── 로그인 시간 차 ────────────────────────────────────────────────────────

def test_unknown_user_still_runs_one_bcrypt_verify(db, monkeypatch):
    calls = []
    real_verify = AuthService.verify_password

    def spy(plain, hashed):
        calls.append(hashed)
        return real_verify(plain, hashed)

    monkeypatch.setattr(AuthService, "verify_password", staticmethod(spy))
    assert AuthService.authenticate_member(db, "no-such-user", OLD) is False
    assert calls == [auth_module._DUMMY_PASSWORD_HASH]


def test_dummy_hash_uses_same_cost_as_real_hashes():
    assert auth_module._DUMMY_PASSWORD_HASH.startswith("$2b$12$")


def test_login_failure_is_the_same_for_unknown_user_and_wrong_password(db, user_with_password):
    with _client_as(db) as client:
        unknown = client.post(f"{API}/auth/login", json={"member_id": "no-such-user", "password": OLD})
        wrong = client.post(
            f"{API}/auth/login", json={"member_id": user_with_password.member_id, "password": "Wrong-pass3#"}
        )
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json()
