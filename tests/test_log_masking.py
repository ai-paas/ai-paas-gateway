"""F-29 — 로그에 민감한 값이 남지 않는지.

- access log 의 query 는 경로와 상관없이 민감한 키(sig, signature, token, access_token,
  refresh_token, password, code)의 값을 *** 로 가린다. 다른 키는 그대로 남긴다.
- prompt/service 의 사용자 입력과 상류 응답 본문은 INFO 이상에 남기지 않고 DEBUG 로만 남긴다.
"""
import asyncio
import logging

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.middleware import RequestLoggingMiddleware, _mask_query
from app.services.prompt_service import prompt_service
from app.services.service_service import service_service

PROMPT_TEXT = "PROMPT-SECRET-TEXT"


# ---------- access log query 마스킹 ----------

def test_mask_query_hides_sensitive_values_only():
    query = (
        "sig=s1&signature=s2&Token=s3&access_token=s4&refresh_token=s5"
        "&PASSWORD=s6&code=s7&page=2&q=hello"
    )

    masked = _mask_query(query)

    assert masked == (
        "sig=***&signature=***&Token=***&access_token=***&refresh_token=***"
        "&PASSWORD=***&code=***&page=2&q=hello"
    )


def test_mask_query_decodes_key_before_matching():
    """%74oken 도 서버에서는 token 으로 읽히므로 가린다."""
    assert _mask_query("%74oken=abc&page=1") == "%74oken=***&page=1"


@pytest.mark.parametrize("query, expected", [("", "-"), ("token", "token"), ("tokens=1", "tokens=1")])
def test_mask_query_edge_cases(query, expected):
    assert _mask_query(query) == expected


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_access_log_masks_query_on_any_path():
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    @app.get("/api/v1/anything")
    def anything():
        return {"ok": True}

    access_logger = logging.getLogger("app.access")
    handler = _ListHandler()
    old_level = access_logger.level
    access_logger.setLevel(logging.INFO)
    access_logger.addHandler(handler)
    try:
        TestClient(app).get("/api/v1/anything?sig=SIGVALUE&page=3&access_token=TOKVALUE")
    finally:
        access_logger.removeHandler(handler)
        access_logger.setLevel(old_level)

    event = handler.records[-1].event_data
    assert event["query"] == "sig=***&page=3&access_token=***"
    assert "SIGVALUE" not in str(event)
    assert "TOKVALUE" not in str(event)


# ---------- prompt/service 본문 로그 레벨 ----------

def _prompt_body(content=PROMPT_TEXT, name="p-name"):
    return {"id": 7, "name": name, "description": None, "content": content}


def _info_messages(caplog, logger_name):
    return [
        r.getMessage() for r in caplog.records
        if r.name == logger_name and r.levelno >= logging.INFO
    ]


def test_create_prompt_does_not_log_content_at_info(monkeypatch, caplog):
    async def fake_request(method, url, user_info=None, **kwargs):
        return httpx.Response(201, json=_prompt_body())

    monkeypatch.setattr(prompt_service, "_make_authenticated_request", fake_request)

    with caplog.at_level(logging.DEBUG, logger="app.services.prompt_service"):
        asyncio.run(prompt_service.create_prompt(name="p-name", content=PROMPT_TEXT))

    assert not [m for m in _info_messages(caplog, "app.services.prompt_service") if PROMPT_TEXT in m]
    assert any(PROMPT_TEXT in r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG), (
        "payload 는 DEBUG 에서는 볼 수 있어야 한다"
    )


def test_get_and_update_prompt_do_not_log_content_at_info(monkeypatch, caplog):
    async def fake_request(method, url, user_info=None, **kwargs):
        if method == "PUT":
            return httpx.Response(200, json=_prompt_body(content=PROMPT_TEXT + "-new", name="new-name"))
        return httpx.Response(200, json=_prompt_body())

    monkeypatch.setattr(prompt_service, "_make_authenticated_request", fake_request)

    with caplog.at_level(logging.INFO, logger="app.services.prompt_service"):
        asyncio.run(prompt_service.get_prompt(7))
        asyncio.run(prompt_service.update_prompt(7, name="new-name", content=PROMPT_TEXT + "-new"))

    messages = _info_messages(caplog, "app.services.prompt_service")
    assert messages, "상태 코드 같은 운영용 INFO 줄은 남아야 한다"
    assert not [m for m in messages if PROMPT_TEXT in m or "new-name" in m]


def test_prompt_upstream_error_body_not_logged_at_error(monkeypatch, caplog):
    async def fake_request(method, url, user_info=None, **kwargs):
        return httpx.Response(500, text=f"upstream echoed {PROMPT_TEXT}")

    monkeypatch.setattr(prompt_service, "_make_authenticated_request", fake_request)

    with caplog.at_level(logging.INFO, logger="app.services.prompt_service"):
        with pytest.raises(Exception):
            asyncio.run(prompt_service.create_prompt(name="p-name", content=PROMPT_TEXT))

    messages = _info_messages(caplog, "app.services.prompt_service")
    assert any("status=500" in m for m in messages)
    assert not [m for m in messages if PROMPT_TEXT in m]


def test_get_service_does_not_log_body_at_info(monkeypatch, caplog):
    async def fake_request(method, url, user_info=None, **kwargs):
        return httpx.Response(502, text=f"upstream echoed {PROMPT_TEXT}")

    monkeypatch.setattr(service_service, "_make_authenticated_request", fake_request)

    with caplog.at_level(logging.INFO, logger="app.services.service_service"):
        with pytest.raises(Exception):
            asyncio.run(service_service.get_service("svc-1"))

    messages = _info_messages(caplog, "app.services.service_service")
    assert any("502" in m for m in messages)
    assert not [m for m in messages if PROMPT_TEXT in m]
