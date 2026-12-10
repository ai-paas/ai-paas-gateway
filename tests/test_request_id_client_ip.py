"""F-16 — X-Request-ID 검증과 클라이언트 IP 출처.

- 클라이언트가 보낸 X-Request-ID 는 `[A-Za-z0-9._-]{1,64}` 일 때만 쓰고, 아니면 새로 만든다.
  audit_logs.request_id 가 String(64) 라 긴 값이 들어가면 감사 기록 INSERT 가 실패해 기록이 빠진다.
- 클라이언트 IP 는 X-Forwarded-For 를 직접 읽지 않고 request.client.host 를 쓴다.
  신뢰 프록시 뒤에서는 uvicorn ProxyHeadersMiddleware(FORWARDED_ALLOW_IPS) 가 client 를 바꿔 준다.

라우트 변경 영향을 받지 않도록 RequestLoggingMiddleware 와 emit_from_request 만 붙인 작은 앱으로 검증한다.
"""
import logging
import re

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.middleware import RequestLoggingMiddleware
from app.models.audit_log import AuditLog
from app.services.audit_service import Action, ResourceType, emit, emit_from_request

REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
CLIENT_IP = "198.51.100.20"
SPOOFED_IP = "203.0.113.7"


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def access_log():
    """app.access 로거에 붙은 레코드의 event_data 목록."""
    access_logger = logging.getLogger("app.access")
    handler = _ListHandler()
    old_level = access_logger.level
    access_logger.setLevel(logging.INFO)
    access_logger.addHandler(handler)
    yield handler.records
    access_logger.removeHandler(handler)
    access_logger.setLevel(old_level)


def _make_app(db, actor_member_id):
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    @app.post("/audited")
    def audited(request: Request):
        emit_from_request(
            db,
            request,
            action=Action.CREATE,
            resource_type=ResourceType.MODEL,
            actor_member_id=actor_member_id,
            resource_id="1",
        )
        return {"ok": True}

    return app


def _audit_rows(db, actor_member_id):
    return db.query(AuditLog).filter(AuditLog.actor_member_id == actor_member_id).all()


@pytest.mark.parametrize("incoming", ["a" * 65, "bad id", "x;y", "id/../x"])
def test_invalid_request_id_is_replaced(db, sample_member, incoming):
    client = TestClient(_make_app(db, sample_member.member_id))

    resp = client.post("/audited", headers={"X-Request-ID": incoming})

    assert resp.status_code == 200
    issued = resp.headers["X-Request-ID"]
    assert issued != incoming
    assert REQUEST_ID_RE.fullmatch(issued)
    rows = _audit_rows(db, sample_member.member_id)
    assert len(rows) == 1, "긴 X-Request-ID 때문에 감사 기록이 빠지면 안 된다"
    assert rows[0].request_id == issued


def test_valid_request_id_is_kept(db, sample_member):
    client = TestClient(_make_app(db, sample_member.member_id))
    incoming = "req-123_abc.DEF"

    resp = client.post("/audited", headers={"X-Request-ID": incoming})

    assert resp.headers["X-Request-ID"] == incoming
    assert _audit_rows(db, sample_member.member_id)[0].request_id == incoming


def test_spoofed_forwarded_for_is_ignored(db, sample_member, access_log):
    client = TestClient(_make_app(db, sample_member.member_id), client=(CLIENT_IP, 50000))

    client.post("/audited", headers={"X-Forwarded-For": SPOOFED_IP})

    assert _audit_rows(db, sample_member.member_id)[0].ip == CLIENT_IP
    assert access_log[-1].event_data["client_ip"] == CLIENT_IP


def test_untrusted_client_behind_uvicorn_proxy_headers_is_ignored(db, sample_member):
    """uvicorn 기본 FORWARDED_ALLOW_IPS(127.0.0.1) 가 아닌 곳에서 온 X-Forwarded-For 는 무시된다."""
    app = ProxyHeadersMiddleware(_make_app(db, sample_member.member_id), trusted_hosts="127.0.0.1")
    client = TestClient(app, client=(CLIENT_IP, 50000))

    client.post("/audited", headers={"X-Forwarded-For": SPOOFED_IP})

    assert _audit_rows(db, sample_member.member_id)[0].ip == CLIENT_IP


def test_trusted_proxy_forwarded_for_is_used(db, sample_member):
    """신뢰 프록시(127.0.0.1)가 붙인 X-Forwarded-For 는 uvicorn 이 client 로 바꿔 감사 IP 에 남는다."""
    app = ProxyHeadersMiddleware(_make_app(db, sample_member.member_id), trusted_hosts="127.0.0.1")
    client = TestClient(app, client=("127.0.0.1", 50000))

    client.post("/audited", headers={"X-Forwarded-For": SPOOFED_IP})

    assert _audit_rows(db, sample_member.member_id)[0].ip == SPOOFED_IP


def test_overlong_request_id_and_ip_are_truncated(db, sample_member):
    """route 를 거치지 않고 emit 에 긴 값이 와도 컬럼 길이 안으로 잘라 저장한다.

    SQLite 는 VARCHAR 길이를 강제하지 않으므로 저장된 길이로 확인한다.
    """
    emit(
        db,
        action=Action.CREATE,
        resource_type=ResourceType.MODEL,
        actor_member_id=sample_member.member_id,
        request_id="r" * 200,
        ip="1" * 200,
    )

    row = _audit_rows(db, sample_member.member_id)[0]
    assert row.request_id == "r" * AuditLog.__table__.c.request_id.type.length
    assert row.ip == "1" * AuditLog.__table__.c.ip.type.length
