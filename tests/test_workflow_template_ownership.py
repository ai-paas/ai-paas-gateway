"""워크플로우 목록 범위와 템플릿 소유권 (2026-12-10 점검 F-06, F-20).

- 일반 사용자의 워크플로우 목록은 본인 것만이다. creator_id 로 남의 것을 볼 수 없다.
- 템플릿 수정과 삭제는 작성자나 admin 만 한다. 작성자 기록이 없는 기존 템플릿은 admin 만.
- 템플릿 경로로 일반 워크플로우를 읽거나 바꿀 수 없다.
"""
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.cruds.workflow import workflow_crud
from app.database import get_db
from app.main import app
from app.schemas.workflow import ExternalWorkflowBriefResponse
from tests.conftest import make_member

API = "/api/v1/workflows"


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
def other_member(db):
    member = make_member("other-user")
    db.add(member)
    db.flush()
    return member


# ── 목록 범위 ─────────────────────────────────────────────────────────────

@pytest.fixture
def two_workflows(db, sample_member, other_member, monkeypatch):
    for surro_id, owner in (("wf-mine", sample_member), ("wf-other", other_member)):
        workflow_crud.create_workflow(db=db, name=surro_id, description=None,
                                      created_by=owner.member_id, surro_workflow_id=surro_id)

    async def fake_get_workflows(**kwargs):
        return [ExternalWorkflowBriefResponse(id=i, name=i, status="DRAFT", creator_id=1, is_template=False)
                for i in ("wf-mine", "wf-other")]

    monkeypatch.setattr("app.routes.workflow.workflow_service.get_workflows", fake_get_workflows)


@pytest.mark.parametrize("params", [{}, {"creator_id": "other-user"}])
def test_user_lists_only_own_workflows(db, sample_member, two_workflows, params):
    with _client_as(db, sample_member) as client:
        body = client.get(API, params=params).json()
    assert [w["surro_workflow_id"] for w in body["data"]] == ["wf-mine"]


def test_admin_lists_all_and_can_filter(db, admin_member, two_workflows):
    with _client_as(db, admin_member) as client:
        everyone = client.get(API).json()
        filtered = client.get(API, params={"creator_id": "other-user"}).json()
    assert {w["surro_workflow_id"] for w in everyone["data"]} == {"wf-mine", "wf-other"}
    assert [w["surro_workflow_id"] for w in filtered["data"]] == ["wf-other"]


# ── 템플릿 소유권 ─────────────────────────────────────────────────────────

@pytest.fixture
def upstream(monkeypatch):
    """템플릿 상류 호출을 기록한다. 막혀야 하는 요청은 여기에 남지 않아야 한다."""
    calls = []

    async def fake_create_template(**kwargs):
        calls.append(("create", None))
        return {"id": "tpl-new", "name": kwargs["name"], "is_template": True}

    async def fake_get_template(template_id, user_info=None):
        calls.append(("get", template_id))
        return {"id": template_id, "name": "t", "is_template": template_id.startswith("tpl-")}

    async def fake_update_template(template_id, **kwargs):
        calls.append(("update", template_id))
        return {"id": template_id, "name": kwargs.get("name") or "t", "is_template": True}

    async def fake_delete_template(template_id, user_info=None):
        calls.append(("delete", template_id))
        return True

    async def fake_clone_template(template_id, *args, **kwargs):
        calls.append(("clone", template_id))
        raise AssertionError("clone must be blocked before upstream in this test")

    for name, fake in {
        "create_template": fake_create_template, "get_template": fake_get_template,
        "update_template": fake_update_template, "delete_template": fake_delete_template,
        "clone_template": fake_clone_template,
    }.items():
        monkeypatch.setattr(f"app.routes.workflow.workflow_service.{name}", fake)
    return calls


def test_create_records_author_who_can_then_change_it(db, sample_member, upstream):
    with _client_as(db, sample_member) as client:
        assert client.post(f"{API}/templates", json={"name": "mine"}).status_code == 201
        assert workflow_crud.get_template_owner(db, "tpl-new") == sample_member.member_id
        assert client.put(f"{API}/templates/tpl-new", json={"name": "renamed"}).status_code == 200
        assert client.delete(f"{API}/templates/tpl-new").status_code == 204
    assert workflow_crud.get_template_owner(db, "tpl-new") is None
    assert [c[0] for c in upstream] == ["create", "update", "delete"]


@pytest.mark.parametrize("owner", ["other", None], ids=["other-author", "no-author-record"])
def test_user_cannot_change_template_of_others_or_unknown_author(db, sample_member, other_member, upstream, owner):
    if owner == "other":
        workflow_crud.record_template_owner(db, "tpl-x", other_member.member_id)
    with _client_as(db, sample_member) as client:
        assert client.put(f"{API}/templates/tpl-x", json={"name": "hijack"}).status_code == 403
        assert client.delete(f"{API}/templates/tpl-x").status_code == 403
        assert client.get(f"{API}/templates/tpl-x").status_code == 200  # 읽기와 복사는 공개
    assert ("update", "tpl-x") not in upstream and ("delete", "tpl-x") not in upstream


def test_admin_changes_template_without_author_record(db, admin_member, upstream):
    with _client_as(db, admin_member) as client:
        assert client.put(f"{API}/templates/tpl-legacy", json={"name": "fixed"}).status_code == 200
        assert client.delete(f"{API}/templates/tpl-legacy").status_code == 204


def test_template_routes_reject_regular_workflow_ids(db, sample_member, other_member, upstream):
    """남의 일반 워크플로우 ID를 템플릿 경로에 넣어 읽거나 지우거나 복사할 수 없다."""
    workflow_crud.create_workflow(db=db, name="private", description=None,
                                  created_by=other_member.member_id, surro_workflow_id="wf-private")
    with _client_as(db, sample_member) as client:
        assert client.get(f"{API}/templates/wf-private").status_code == 404
        assert client.put(f"{API}/templates/wf-private", json={"name": "x"}).status_code == 404
        assert client.delete(f"{API}/templates/wf-private").status_code == 404
        assert client.post(f"{API}/templates/wf-private/clone", params={"workflow_name": "copy"}).status_code == 404
    assert upstream == []


def test_get_rejects_upstream_object_that_is_not_a_template(db, sample_member, upstream):
    """게이트웨이 매핑이 없는 MLOps 워크플로우라도 is_template 이 false 면 템플릿으로 내주지 않는다."""
    with _client_as(db, sample_member) as client:
        assert client.get(f"{API}/templates/wf-unmapped").status_code == 404


def test_template_id_dot_segment_is_rejected(db, sample_member, upstream):
    """`..` 는 httpx 가 정리해 MLOps 의 /workflows/ 목록이 된다(F-18). 상류로 보내지 않는다."""
    from app.routes.workflow import _reject_workflow_id_as_template
    from fastapi import HTTPException

    for bad in ("..", ".", "%2e%2e", "a\\b"):
        with pytest.raises(HTTPException) as exc:
            _reject_workflow_id_as_template(db, bad)
        assert exc.value.status_code == 400
    assert upstream == []
