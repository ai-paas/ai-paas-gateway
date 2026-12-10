"""워크플로우 정의의 참조 ID 소유권 (2026-12-10 점검 F-07).

남의 지식베이스, 남의 개인 프롬프트, 남의 커스텀 모델을 워크플로우나 템플릿 정의에 넣거나,
그런 정의를 실행(배포)할 수 없다. MLOps 는 참조 소유권을 보지 않으므로 게이트웨이가 막는다.
"""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.cruds.model import model_crud
from app.cruds.prompt import prompt_crud
from app.cruds.workflow import workflow_crud
from app.database import get_db
from app.main import app
from app.models.knowledge_base import KnowledgeBase
from app.routes.workflow import _ensure_component_refs_accessible
from tests.conftest import make_member

API = "/api/v1/workflows"
MY_KB, OTHER_KB, UNMAPPED_KB = 11, 12, 13
MY_PROMPT, OTHER_PROMPT, SHARED_PROMPT, UNMAPPED_PROMPT = 21, 22, 23, 24
MY_MODEL, OTHER_MODEL, CATALOG_MODEL, UNMAPPED_MODEL = 31, 32, 33, 34


@pytest.fixture
def refs(db, sample_member, admin_member):
    other = make_member("other-user")
    db.add(other)
    db.flush()
    for kb_id, owner in ((MY_KB, sample_member), (OTHER_KB, other)):
        db.add(KnowledgeBase(name=f"kb{kb_id}", collection_name=f"c{kb_id}",
                             created_by=owner.member_id, surro_knowledge_id=kb_id))
    for pid, owner in ((MY_PROMPT, sample_member), (OTHER_PROMPT, other), (SHARED_PROMPT, admin_member)):
        prompt_crud.create_mapping_from_external(db=db, surro_prompt_id=pid, member_id=owner.member_id,
                                                 name=f"p{pid}", description=None, content="c")
    model_crud.create_model_mapping(db, MY_MODEL, sample_member.member_id)
    model_crud.create_model_mapping(db, OTHER_MODEL, other.member_id)
    model_crud.create_model_mapping(db, CATALOG_MODEL, other.member_id, is_catalog=True)
    db.flush()
    return other


def _comp(**ids):
    return {"ref_id": "c1", "name": "c", "type": "MODEL", **ids}


@pytest.mark.parametrize("comp", [
    _comp(knowledge_base_id=MY_KB),
    _comp(prompt_id=MY_PROMPT),
    _comp(prompt_id=SHARED_PROMPT),
    _comp(prompt_id=UNMAPPED_PROMPT),
    _comp(model_id=MY_MODEL),
    _comp(model_id=CATALOG_MODEL),
    _comp(model_id=UNMAPPED_MODEL),
], ids=["own-kb", "own-prompt", "shared-prompt", "unmapped-prompt", "own-model", "catalog-model", "unmapped-model"])
def test_user_may_reference_accessible_resources(db, sample_member, refs, comp):
    _ensure_component_refs_accessible(db, sample_member, [comp])


@pytest.mark.parametrize("comp", [
    _comp(knowledge_base_id=OTHER_KB),
    _comp(knowledge_base_id=UNMAPPED_KB),
    _comp(prompt_id=OTHER_PROMPT),
    _comp(model_id=OTHER_MODEL),
], ids=["other-kb", "unmapped-kb", "other-prompt", "other-custom-model"])
def test_user_cannot_reference_other_users_resources(db, sample_member, refs, comp):
    with pytest.raises(HTTPException) as exc:
        _ensure_component_refs_accessible(db, sample_member, [comp])
    assert exc.value.status_code == 404


def test_admin_is_not_restricted(db, admin_member, refs):
    _ensure_component_refs_accessible(db, admin_member, [
        _comp(knowledge_base_id=OTHER_KB), _comp(prompt_id=OTHER_PROMPT), _comp(model_id=OTHER_MODEL),
    ])


# ── 라우트에서 상류 호출 전에 막는지 ────────────────────────────────────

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
def upstream(monkeypatch):
    calls = []

    async def record(name, *args, **kwargs):
        calls.append(name)
        raise AssertionError(f"upstream {name} must not be called")

    async def fake_create_workflow(**kwargs):
        return await record("create_workflow")

    async def fake_create_template(**kwargs):
        return await record("create_template")

    async def fake_execute_workflow(*args, **kwargs):
        return await record("execute_workflow")

    async def fake_get_workflow(workflow_id, user_info=None):
        return SimpleNamespace(components=[SimpleNamespace(knowledge_base_id=OTHER_KB, prompt_id=None, model_id=None)])

    monkeypatch.setattr("app.routes.workflow.workflow_service.create_workflow", fake_create_workflow)
    monkeypatch.setattr("app.routes.workflow.workflow_service.create_template", fake_create_template)
    monkeypatch.setattr("app.routes.workflow.workflow_service.execute_workflow", fake_execute_workflow)
    monkeypatch.setattr("app.routes.workflow.workflow_service.get_workflow", fake_get_workflow)
    return calls


def _definition(kb_id):
    return {"components": [{"ref_id": "kb", "name": "kb", "type": "KNOWLEDGE_BASE", "knowledge_base_id": kb_id}],
            "connections": []}


@pytest.mark.parametrize("path", ["", "/templates"])
def test_create_with_other_users_kb_is_rejected_before_upstream(db, sample_member, refs, upstream, path):
    with _client_as(db, sample_member) as client:
        response = client.post(f"{API}{path}", json={"name": "steal", "workflow_definition": _definition(OTHER_KB)})
    assert response.status_code == 404
    assert upstream == []


def test_execute_rechecks_references_from_clone(db, sample_member, refs, upstream):
    """템플릿 복제로 남의 KB 참조가 들어온 워크플로우는 배포하지 않는다."""
    workflow_crud.create_workflow(db=db, name="cloned", description=None,
                                  created_by=sample_member.member_id, surro_workflow_id="wf-cloned")
    with _client_as(db, sample_member) as client:
        response = client.post(f"{API}/wf-cloned/execute")
    assert response.status_code == 404
    assert upstream == []
