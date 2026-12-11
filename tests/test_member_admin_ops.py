"""회원 삭제 권한(F-34), 역할 값 검증, 회원 변경 감사 기록(F-16 일부) 회귀 테스트.

- 회원 삭제는 관리자 전용이다. 일반 사용자는 본인 계정이어도 403.
- 역할은 "user", "admin" 두 값만 받는다.
- 회원 생성, 수정, 삭제, 비밀번호 변경은 audit_logs 에 남고, 비밀번호와 이메일 값은 남기지 않는다.
"""
import json
from contextlib import contextmanager

from fastapi.testclient import TestClient

from app.auth import AuthService, get_current_user
from app.database import get_db
from app.main import app
from app.models.audit_log import AuditLog
from app.models.member import Member

API = "/api/v1"
NEW_PASSWORD = "Fresh-pass3#"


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


def _audits(db, action=None):
    query = db.query(AuditLog).filter(AuditLog.resource_type == "member")
    if action:
        query = query.filter(AuditLog.action == action)
    return query.order_by(AuditLog.id).all()


def _new_member_payload(**overrides):
    payload = {
        "name": "신규",
        "member_id": "new-user1",
        "email": "new-user1@example.com",
        "password": NEW_PASSWORD,
        "password_confirm": NEW_PASSWORD,
    }
    payload.update(overrides)
    return payload


# ── 삭제 권한 ─────────────────────────────────────────────────────────────

def test_user_cannot_delete_own_account(db, sample_member):
    with _client_as(db, sample_member) as client:
        response = client.delete(f"{API}/members/{sample_member.member_id}")
    assert response.status_code == 403
    assert db.query(Member).filter_by(member_id=sample_member.member_id).count() == 1
    assert _audits(db) == []


def test_admin_deletes_member_with_audit(db, sample_member, admin_member):
    with _client_as(db, admin_member) as client:
        response = client.delete(f"{API}/members/{sample_member.member_id}")
    assert response.status_code == 200
    assert db.query(Member).filter_by(member_id="testuser").count() == 0
    [record] = _audits(db, "delete")
    assert (record.actor_member_id, record.target_member_id) == ("admin", "testuser")
    assert record.metadata_json == {"role": "user"}


def test_admin_deleting_own_account_keeps_actor_in_audit(db, admin_member):
    with _client_as(db, admin_member) as client:
        response = client.delete(f"{API}/members/admin")
    assert response.status_code == 200
    [record] = _audits(db, "delete")
    assert record.actor_member_id == "admin"


# ── 역할 값 ───────────────────────────────────────────────────────────────

def test_create_member_rejects_unknown_role(db, admin_member):
    with _client_as(db, admin_member) as client:
        response = client.post(f"{API}/members/", json=_new_member_payload(role="Admin"))
    assert response.status_code == 422
    assert db.query(Member).filter_by(member_id="new-user1").count() == 0


def test_update_member_rejects_unknown_role(db, sample_member, admin_member):
    with _client_as(db, admin_member) as client:
        response = client.put(f"{API}/members/{sample_member.member_id}", json={"role": "superuser"})
    assert response.status_code == 422
    db.refresh(sample_member)
    assert sample_member.role == "user"


# ── 감사 기록 ─────────────────────────────────────────────────────────────

def test_admin_create_member_records_audit_without_password(db, admin_member):
    with _client_as(db, admin_member) as client:
        response = client.post(f"{API}/members/", json=_new_member_payload(role="admin"))
    assert response.status_code == 200
    [record] = _audits(db, "create")
    assert (record.actor_member_id, record.target_member_id) == ("admin", "new-user1")
    assert record.metadata_json == {"role": "admin", "is_active": True}
    assert NEW_PASSWORD not in json.dumps(record.metadata_json)


def test_role_change_is_recorded_as_permission_change(db, sample_member, admin_member):
    with _client_as(db, admin_member) as client:
        response = client.put(f"{API}/members/{sample_member.member_id}", json={"role": "admin"})
    assert response.status_code == 200
    [record] = _audits(db)
    assert record.action == "permission_change"
    assert record.metadata_json["changes"] == {"role": {"from": "user", "to": "admin"}}


def test_update_records_field_names_but_not_email_or_password(db, sample_member, admin_member):
    with _client_as(db, admin_member) as client:
        response = client.put(
            f"{API}/members/{sample_member.member_id}",
            json={"email": "changed@example.com", "password": NEW_PASSWORD},
        )
    assert response.status_code == 200
    [record] = _audits(db, "update")
    assert record.metadata_json == {"fields": ["email", "password"], "changes": {}}
    dumped = json.dumps(record.metadata_json)
    assert "changed@example.com" not in dumped and NEW_PASSWORD not in dumped


def test_self_update_records_actor_before_member_id_change(db, sample_member, admin_member):
    # 관리자가 자기 아이디를 바꿔도 감사 기록의 수행자는 바꾸기 전 아이디다.
    with _client_as(db, admin_member) as client:
        response = client.put(f"{API}/members/admin", json={"member_id": "admin-renamed"})
    assert response.status_code == 200
    [record] = _audits(db, "update")
    assert record.actor_member_id == "admin"
    assert record.target_member_id == "admin-renamed"
    assert record.metadata_json["changes"] == {"member_id": {"from": "admin", "to": "admin-renamed"}}


def test_change_password_records_audit_without_secret(db, sample_member):
    old_password = "Old-pass1!"
    sample_member.password_hash = AuthService.get_password_hash(old_password)
    db.flush()
    with _client_as(db, sample_member) as client:
        response = client.post(
            f"{API}/auth/change-password",
            json={"current_password": old_password, "new_password": NEW_PASSWORD},
        )
    assert response.status_code == 200
    [record] = _audits(db, "update")
    assert (record.actor_member_id, record.target_member_id) == ("testuser", "testuser")
    assert record.metadata_json == {"fields": ["password"], "via": "change-password"}
    dumped = json.dumps(record.metadata_json)
    assert old_password not in dumped and NEW_PASSWORD not in dumped
