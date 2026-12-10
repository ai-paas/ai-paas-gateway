"""[임시] Kaggle 시연 다운로드 링크 서명 테스트 — app/services/temp_kaggle_demo.py 와 함께 제거한다.

- 서명키는 JWT 서명키에서 용도별로 파생한 키다. JWT 키로 직접 서명한 링크는 받지 않는다.
- ASCII 가 아닌 sig 는 500 이 아니라 잘못된 서명과 같은 403 이다.
"""
import hashlib
import hmac
import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.model import Model
from app.services import temp_kaggle_demo

ARCHIVE = b"demo-archive-bytes"
FILE_NAME = "model.tar.gz"


@contextmanager
def _as(db, user):
    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def demo_model_id(db, sample_member, monkeypatch):
    model_id = temp_kaggle_demo.DEMO_ID_BASE + 7
    meta = {
        "repo_id": "owner/model/pyTorch/1",
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
        "files": [{"name": FILE_NAME, "size_bytes": len(ARCHIVE), "hub_filename": "model.pt"}],
    }
    db.add(Model(
        surro_model_id=model_id,
        name="demo",
        is_catalog=False,
        created_by=sample_member.member_id,
        metadatas=json.dumps({temp_kaggle_demo.DEMO_KEY: meta}),
    ))
    db.flush()

    async def valid_token():
        return "hub-token"

    def hub(request: httpx.Request):
        return httpx.Response(200, content=ARCHIVE)

    monkeypatch.setattr(temp_kaggle_demo.hub_connect_service, "_get_valid_token", valid_token)
    monkeypatch.setattr(
        temp_kaggle_demo.hub_connect_service, "client", httpx.AsyncClient(transport=httpx.MockTransport(hub))
    )
    return model_id


def _download_path(model_id):
    return f"/api/v1/models/{model_id}/files/temp-kaggle-download"


def test_freshly_issued_link_verifies(db, sample_member, demo_model_id):
    with _as(db, sample_member) as client:
        issued = client.get(f"/api/v1/models/{demo_model_id}/files/download-url", params={"name": FILE_NAME})
        assert issued.status_code == 200, issued.text
        query = parse_qs(urlsplit(issued.json()["download_url"]).query)
        response = client.get(
            _download_path(demo_model_id),
            params={"expires": query["expires"][0], "sig": query["sig"][0]},
        )

    assert response.status_code == 200, response.text
    assert response.content == ARCHIVE


def test_link_signed_with_raw_jwt_key_is_rejected(db, sample_member, demo_model_id):
    expires = int(time.time()) + 60
    message = f"{temp_kaggle_demo.DEMO_KEY}:{demo_model_id}:{expires}".encode()
    raw_sig = hmac.new(settings.JWT_SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()

    with _as(db, sample_member) as client:
        response = client.get(_download_path(demo_model_id), params={"expires": expires, "sig": raw_sig})

    assert response.status_code == 403


@pytest.mark.parametrize("sig", ["가" * 64, "é", "0" * 63 + "ß"])
def test_non_ascii_sig_is_403(db, sample_member, demo_model_id, sig):
    with _as(db, sample_member) as client:
        response = client.get(
            _download_path(demo_model_id), params={"expires": int(time.time()) + 60, "sig": sig}
        )

    assert response.status_code == 403
    assert response.json()["detail"] == "Invalid or expired download link"
