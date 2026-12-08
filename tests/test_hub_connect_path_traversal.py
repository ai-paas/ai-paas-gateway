"""hub-connect 프록시 경로 조작 방지.

사용자가 넣은 model_id, repo_id, filename, group 이 upstream URL 의 /models/, /datasets/, /tags/
밖으로 나가 서비스 계정 토큰으로 다른 hub-connect API 를 부르지 못하는지 확인한다.
httpx.AsyncClient.send 를 바꿔 실제로 나가려던 upstream URL 을 기록한다.
"""
import asyncio

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.main import app
from app.services import temp_kaggle_demo
from app.services.hub_connect_service import hub_connect_service
from app.schemas.hub_connect import ModelFileInfo, ModelFilesResponse
from tests.conftest import make_member

BASE = "http://hub.test/api/v1"
API = "/api/v1/hub-connect"


@pytest.fixture
def upstream(monkeypatch):
    sent = []

    async def fake_send(self, request, *args, **kwargs):
        sent.append(request.url)
        return httpx.Response(404, json={"detail": "not found"}, request=request)

    async def fake_token():
        return "test-token"

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    monkeypatch.setattr(hub_connect_service, "base_url", BASE)
    monkeypatch.setattr(hub_connect_service, "_get_valid_token", fake_token)
    return sent


@pytest.fixture
def client():
    app.dependency_overrides[get_current_user] = lambda: make_member("hub-user")
    try:
        # lifespan(스케줄러)을 띄우지 않으려고 with 없이 쓴다
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


# TestClient 는 경로를 httpx 와 Starlette 에서 두 번 디코드하므로, 라우트 테스트는 %2F 로 넣은 `..` 만 다룬다.
# uvicorn 이 그대로 넘기는 생 `..` 와 같은 값이 path 파라미터에 들어간다. `%` 입력은 서비스 테스트에서 본다.
@pytest.mark.parametrize("path", [
    "/models/a%2F..%2F..%2Fauth%2Fusers",
    "/models/a%2F..%2F..%2Fauth%2Fusers/files",
    "/models/a%2F..%2F..%2Fauth%2Fusers/download?filename=config.json",
    "/models/owner%2F.%2Fname",
    "/models/owner%2F%2Fname",
    "/datasets/a%2F..%2F..%2Fauth%2Fusers/info",
    "/datasets/a%2F..%2F..%2Fauth%2Fusers/files",
    "/datasets/a%2F..%2F..%2Fauth%2Fusers/download",
    "/datasets/owner/name/download/..%2F..%2F..%2F..%2Fauth%2Fusers",
    "/datasets/owner%5Cname/files",
    "/tags/%2E%2E",
    "/tags/%2E%2E/all",
])
def test_route_rejects_traversal_before_upstream(client, upstream, path):
    sep = "&" if "?" in path else "?"
    response = client.get(f"{API}{path}{sep}market=huggingface")

    assert response.status_code == 400, response.text
    assert upstream == []


@pytest.mark.parametrize("path, upstream_path", [
    ("/models/meta-llama/Llama-3-8B", "/api/v1/models/meta-llama/Llama-3-8B"),
    ("/models/meta-llama/Llama-3-8B/files", "/api/v1/models/meta-llama/Llama-3-8B/files"),
    ("/models/google/gemma/pyTorch/2b/files", "/api/v1/models/google/gemma/pyTorch/2b/files"),
    ("/models/meta-llama/Llama-3-8B/download?filename=config.json",
     "/api/v1/models/meta-llama/Llama-3-8B/download"),
    ("/datasets/stanfordnlp/imdb/info", "/api/v1/datasets/stanfordnlp/imdb/info"),
    ("/datasets/stanfordnlp/imdb/files", "/api/v1/datasets/stanfordnlp/imdb/files"),
    ("/datasets/stanfordnlp/imdb/download/plain_text/train.parquet",
     "/api/v1/datasets/stanfordnlp/imdb/download/plain_text/train.parquet"),
    ("/datasets/owner/name/download/.gitattributes", "/api/v1/datasets/owner/name/download/.gitattributes"),
    ("/tags/language", "/api/v1/tags/language"),
    ("/tags/task/all", "/api/v1/tags/pipeline_tag/all"),
])
def test_route_passes_normal_ids_to_upstream(client, upstream, path, upstream_path):
    sep = "&" if "?" in path else "?"
    client.get(f"{API}{path}{sep}market=huggingface")

    assert [url.path for url in upstream] == [upstream_path]
    assert str(upstream[0]).startswith(f"{BASE}/")


@pytest.mark.parametrize("call", [
    lambda s: s.get_model_detail("a/../../auth/users", "huggingface"),
    lambda s: s.get_model_detail("owner/%64ownload", "huggingface"),
    lambda s: s.get_model_detail("owner/%2e%2e", "huggingface"),
    lambda s: s.get_model_files("a/../../auth/users", "huggingface"),
    lambda s: s.download_model_file("a/../../auth/users", "config.json", "huggingface"),
    lambda s: s.get_dataset_info("owner\\name", "huggingface"),
    lambda s: s.get_dataset_files("owner/", "huggingface"),
    lambda s: s.download_dataset_snapshot("../auth", "huggingface"),
    lambda s: s.download_dataset_file("owner/name", "../../../../auth/users", "huggingface"),
    lambda s: s.download_dataset_file("owner/name", "%2e%2e/x", "huggingface"),
    lambda s: s.get_tags_by_group("..", "huggingface"),
    lambda s: s.get_all_tags_by_group(".", "huggingface"),
])
def test_service_rejects_unsafe_path_values(upstream, call):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call(hub_connect_service))

    assert exc.value.status_code == 400
    assert upstream == []


def test_service_quotes_reserved_characters_inside_segment(upstream):
    # upstream 404 면 get_model_detail 은 None 을 돌려준다
    assert asyncio.run(hub_connect_service.get_model_detail("owner/a b?#.x", "huggingface")) is None

    assert upstream[0].raw_path == b"/api/v1/models/owner/a%20b%3F%23.x?market=huggingface"


def test_kaggle_demo_download_rejects_traversal_repo_id(upstream, monkeypatch):
    async def files(model_id, market, user_info=None):
        return ModelFilesResponse(data=[ModelFileInfo(name="model.pt")])

    # 파일 목록 조회를 통과시켜, 다운로드 URL 을 직접 만드는 두 번째 호출도 막히는지 본다
    monkeypatch.setattr(temp_kaggle_demo.hub_connect_service, "get_model_files", files)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(temp_kaggle_demo._download_files("a/../../auth/users", "/tmp/x", {"member_id": "hub-user"}))

    assert exc.value.status_code == 400
    assert upstream == []
