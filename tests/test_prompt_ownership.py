"""프롬프트 객체 단위 인가 (2026-12-10 점검 F-05, 배포 차단 조건 7).

정책: 공유 읽기, 본인만 쓰기. 일반 사용자는 본인 것과 admin 소유 공유 프롬프트를 읽고,
본인 것만 고치고 지운다. 다른 일반 사용자의 프롬프트는 404 로 숨긴다. admin 은 전체.
"""
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.cruds.prompt import prompt_crud
from app.database import get_db
from app.main import app
from app.schemas.prompt import ExternalPromptResponse
from tests.conftest import make_member

API = "/api/v1/prompts"
MINE, OTHERS, SHARED = 101, 102, 103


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


@pytest.fixture
def prompts(db, sample_member, admin_member, monkeypatch):
    """본인(testuser), 다른 사용자, admin 소유 프롬프트를 하나씩 둔다. 상류 수정과 삭제는 기록만 한다."""
    other = make_member("other-user")
    db.add(other)
    db.flush()
    owners = {MINE: sample_member, OTHERS: other, SHARED: admin_member}
    for pid, owner in owners.items():
        prompt_crud.create_mapping_from_external(
            db=db, surro_prompt_id=pid, member_id=owner.member_id,
            name=f"p{pid}", description=None, content=f"content-{pid}",
        )
    external = {pid: ExternalPromptResponse(id=pid, name=f"p{pid}", content=f"content-{pid}") for pid in owners}
    mutated = []

    async def fake_get_prompts(page=None, page_size=None, user_info=None):
        return list(external.values())

    async def fake_get_prompt(prompt_id, user_info=None):
        return external.get(prompt_id)

    async def fake_update_prompt(prompt_id, **kwargs):
        mutated.append(("update", prompt_id))
        return external[prompt_id]

    async def fake_delete_prompt(prompt_id, user_info=None):
        mutated.append(("delete", prompt_id))
        return True

    monkeypatch.setattr("app.routes.prompt.prompt_service.get_prompts", fake_get_prompts)
    monkeypatch.setattr("app.routes.prompt.prompt_service.get_prompt", fake_get_prompt)
    monkeypatch.setattr("app.routes.prompt.prompt_service.update_prompt", fake_update_prompt)
    monkeypatch.setattr("app.routes.prompt.prompt_service.delete_prompt", fake_delete_prompt)
    return mutated


def test_user_list_shows_own_and_shared_only(db, sample_member, prompts):
    with _client_as(db, sample_member) as client:
        body = client.get(API).json()
    assert {item["surro_prompt_id"] for item in body["data"]} == {MINE, SHARED}
    assert body["total"] == 2


def test_admin_list_shows_all(db, admin_member, prompts):
    with _client_as(db, admin_member) as client:
        body = client.get(API).json()
    assert {item["surro_prompt_id"] for item in body["data"]} == {MINE, OTHERS, SHARED}


@pytest.mark.parametrize("method", ["get", "put", "delete"])
def test_user_cannot_touch_other_users_prompt(db, sample_member, prompts, method):
    kwargs = {"json": {"name": "x", "content": "x"}} if method == "put" else {}
    with _client_as(db, sample_member) as client:
        response = getattr(client, method)(f"{API}/{OTHERS}", **kwargs)
    assert response.status_code == 404
    assert prompts == []  # 상류를 부르기 전에 막는다
    assert prompt_crud.get_prompt_by_surro_id(db, OTHERS).name == f"p{OTHERS}"


def test_user_reads_shared_but_cannot_change_it(db, sample_member, prompts):
    with _client_as(db, sample_member) as client:
        assert client.get(f"{API}/{SHARED}").status_code == 200
        assert client.put(f"{API}/{SHARED}", json={"name": "x", "content": "x"}).status_code == 403
        assert client.delete(f"{API}/{SHARED}").status_code == 403
    assert prompts == []


def test_user_changes_own_prompt(db, sample_member, prompts):
    with _client_as(db, sample_member) as client:
        assert client.put(f"{API}/{MINE}", json={"name": f"p{MINE}", "content": "x"}).status_code == 200
        assert client.delete(f"{API}/{MINE}").status_code == 204
    assert prompts == [("update", MINE), ("delete", MINE)]


def test_admin_changes_other_users_prompt(db, admin_member, prompts):
    with _client_as(db, admin_member) as client:
        assert client.get(f"{API}/{OTHERS}").status_code == 200
        assert client.delete(f"{API}/{OTHERS}").status_code == 204
    assert prompts == [("delete", OTHERS)]
