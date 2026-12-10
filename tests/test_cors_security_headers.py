"""CORS 기동 검사(F-12)와 보안 응답 헤더(F-11) 회귀 테스트.

- 운영에서 credentials 를 켠 채 모든 Origin('*', .* 같은 정규식)을 받으면 기동하지 않는다.
- 주소를 명시하면 목록 밖 Origin 에는 Access-Control-Allow-Origin 을 돌려주지 않는다.
- 모든 HTTP 응답에 nosniff, DENY, no-referrer 를 붙이고, HSTS 는 설정했을 때만 붙인다.
"""
import pytest
from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import SecurityHeadersMiddleware, app

FRONTEND = "https://console.example.com"
OTHER_SITE = "https://other-site.example.org"

BASE_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
}


def _prod(monkeypatch, origins, regex="", credentials=True):
    monkeypatch.setattr(Settings, "APP_ENV", "")
    monkeypatch.setattr(Settings, "ANY_CLOUD_ENABLED", False)  # .env 의 Any Cloud 주소 검사와 섞이지 않게
    monkeypatch.setattr(Settings, "CORS_ALLOW_ORIGINS", origins)
    monkeypatch.setattr(Settings, "CORS_ALLOW_ORIGIN_REGEX", regex)
    monkeypatch.setattr(Settings, "CORS_ALLOW_CREDENTIALS", credentials)


# ── CORS 기동 검사 ────────────────────────────────────────────────────────

def test_prod_refuses_wildcard_origin_with_credentials(monkeypatch):
    _prod(monkeypatch, ["*"])
    with pytest.raises(ValueError, match="CORS_ALLOW_ORIGINS"):
        Settings()


@pytest.mark.parametrize("regex", [".*", ".+", "^.*$", "https?://.*"])
def test_prod_refuses_match_all_regex_with_credentials(monkeypatch, regex):
    _prod(monkeypatch, [FRONTEND], regex=regex)
    with pytest.raises(ValueError, match="CORS_ALLOW_ORIGINS"):
        Settings()


@pytest.mark.parametrize(
    "origins, regex, credentials",
    [
        ([FRONTEND], "", True),  # 주소 명시
        ([FRONTEND], r"^https?://10\.0\.0\.\d{1,3}(:\d+)?$", True),  # 좁은 정규식
        (["*"], "", False),  # credentials 를 끄면 '*' 그대로 응답해 쿠키가 실리지 않는다
    ],
    ids=["explicit", "narrow-regex", "no-credentials"],
)
def test_prod_accepts_safe_cors(monkeypatch, origins, regex, credentials):
    _prod(monkeypatch, origins, regex=regex, credentials=credentials)
    Settings()


def test_dev_keeps_wildcard_with_credentials(monkeypatch):
    _prod(monkeypatch, ["*"])
    monkeypatch.setattr(Settings, "APP_ENV", "dev")
    Settings()


def test_explicit_origins_do_not_echo_unlisted_origin(monkeypatch):
    """main.py 와 같은 인자로 CORSMiddleware 를 만들어 실제 요청으로 확인한다."""
    _prod(monkeypatch, [FRONTEND])
    s = Settings()
    probe = FastAPI()
    probe.add_middleware(
        CORSMiddleware,
        allow_origins=s.CORS_ALLOW_ORIGINS,
        allow_origin_regex=s.CORS_ALLOW_ORIGIN_REGEX or None,
        allow_credentials=s.CORS_ALLOW_CREDENTIALS,
        allow_methods=s.CORS_ALLOW_METHODS,
        allow_headers=s.CORS_ALLOW_HEADERS,
    )
    probe.get("/ping")(lambda: {"ok": True})
    client = TestClient(probe)

    other = client.get("/ping", headers={"Origin": OTHER_SITE})
    assert "access-control-allow-origin" not in other.headers

    preflight = client.options(
        "/ping", headers={"Origin": OTHER_SITE, "Access-Control-Request-Method": "GET"}
    )
    assert preflight.status_code == 400
    assert "access-control-allow-origin" not in preflight.headers

    listed = client.get("/ping", headers={"Origin": FRONTEND})
    assert listed.headers["access-control-allow-origin"] == FRONTEND
    assert listed.headers["access-control-allow-credentials"] == "true"


# ── 보안 응답 헤더 ────────────────────────────────────────────────────────

def _assert_base_headers(response):
    for name, value in BASE_HEADERS.items():
        assert response.headers.get(name) == value, name


def test_app_adds_headers_to_normal_and_error_responses():
    client = TestClient(app)
    ok = client.get("/health")
    assert ok.status_code == 200
    _assert_base_headers(ok)
    assert "strict-transport-security" not in ok.headers  # 기본값 0 은 HSTS 를 보내지 않는다

    for response in (client.get("/api/v1/members/"), client.get("/no-such-path")):  # 401, 404
        assert response.status_code in (401, 404)
        _assert_base_headers(response)


def _probe_app(hsts_max_age=0):
    probe = FastAPI()
    probe.add_middleware(SecurityHeadersMiddleware, hsts_max_age=hsts_max_age)

    @probe.get("/framed")
    def framed():
        return JSONResponse({"ok": True}, headers={"X-Frame-Options": "SAMEORIGIN"})

    @probe.get("/boom")
    def boom():
        raise HTTPException(status_code=403, detail="nope")

    @probe.get("/stream")
    def stream():
        def events():
            yield "data: one\n\n"
            yield "data: two\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    @probe.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    return probe


def test_route_header_is_not_overridden():
    response = TestClient(_probe_app()).get("/framed")
    assert response.headers["x-frame-options"] == "SAMEORIGIN"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_hsts_only_when_configured():
    assert "strict-transport-security" not in TestClient(_probe_app()).get("/boom").headers
    response = TestClient(_probe_app(hsts_max_age=31536000)).get("/boom")
    assert response.status_code == 403
    assert response.headers["strict-transport-security"] == "max-age=31536000"
    _assert_base_headers(response)


def test_streaming_and_websocket_pass_through():
    client = TestClient(_probe_app())
    response = client.get("/stream")
    assert response.text == "data: one\n\ndata: two\n\n"
    assert response.headers["content-type"].startswith("text/event-stream")
    _assert_base_headers(response)

    with client.websocket_connect("/ws") as websocket:
        assert websocket.receive_text() == "hello"
