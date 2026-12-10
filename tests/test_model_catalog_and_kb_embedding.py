"""모델 권한 보강 테스트 (2026-12-10 후속 점검 F-20, F-21).

- 일반 사용자는 본인이 등록한 카탈로그 모델도 삭제할 수 없다(403, MLOps 삭제 미호출).
- 지식베이스 생성의 embedding_model_id 는 워크플로우 참조 검사와 같은 모델 규칙으로 본다.
- 모델 상세 관계 노드 중 남의 커스텀 모델은 이름과 설명을 비운다.
"""
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.database import get_db
from app.main import app
from app.models.model import Model
from app.schemas.knowledge_base import ExternalKnowledgeBaseDetailResponse
from app.schemas.model import ModelResponse
from app.services.knowledge_base_service import knowledge_base_service
from app.services.model_service import model_service
from tests.conftest import make_member
from tests.test_knowledge_base_recovery import _NoCloseSession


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
def other_member(db):
    member = make_member("other-user")
    db.add(member)
    db.flush()
    return member


def _seed(db, owner, surro_model_id, is_catalog):
    row = Model(
        name=f"model-{surro_model_id}",
        created_by=owner.member_id,
        surro_model_id=surro_model_id,
        is_catalog=is_catalog,
    )
    db.add(row)
    db.flush()
    return row


# ---------- 카탈로그 모델 삭제 ----------

@pytest.fixture
def upstream_deletes(monkeypatch):
    calls = []

    async def fake_delete_model(model_id, user_info=None):
        calls.append(model_id)
        return True

    monkeypatch.setattr(model_service, "delete_model", fake_delete_model)
    return calls


def test_user_cannot_delete_own_catalog_model(db, sample_member, upstream_deletes):
    row = _seed(db, sample_member, 501, is_catalog=True)

    with _as(db, sample_member) as client:
        response = client.delete("/api/v1/models/501")

    assert response.status_code == 403, response.text
    assert upstream_deletes == []
    db.refresh(row)
    assert row.deleted_at is None and row.is_active


def test_user_can_delete_own_custom_model(db, sample_member, upstream_deletes):
    row = _seed(db, sample_member, 502, is_catalog=False)

    with _as(db, sample_member) as client:
        response = client.delete("/api/v1/models/502")

    assert response.status_code == 200, response.text
    assert upstream_deletes == [502]
    db.refresh(row)
    assert row.deleted_at is not None


def test_admin_can_delete_catalog_model(db, admin_member, upstream_deletes):
    _seed(db, admin_member, 503, is_catalog=True)

    with _as(db, admin_member) as client:
        response = client.delete("/api/v1/models/503")

    assert response.status_code == 200, response.text
    assert upstream_deletes == [503]


# ---------- 지식베이스 임베딩 모델 ----------

@pytest.fixture
def kb_upstream(db, monkeypatch):
    import app.cruds.knowledge_base as crud_module

    # 시도 레코드 CRUD 는 SessionLocal 을 따로 연다. 테스트 세션을 넘겨 격리를 유지한다.
    monkeypatch.setattr(crud_module, "SessionLocal", lambda: _NoCloseSession(db))
    calls = []

    async def fake_create(*, name, embedding_model_id, description=None, **kwargs):
        calls.append(embedding_model_id)
        return ExternalKnowledgeBaseDetailResponse(
            id=700 + len(calls), name=name, description=description,
            collection_name=f"col_{len(calls)}", embedding_model_id=embedding_model_id,
            language_id=1, chunk_size=500, chunk_overlap=50, chunk_type_id=1,
            search_method_id=1, top_k=3, threshold=0.4, created_at=datetime.now(timezone.utc),
        )

    monkeypatch.setattr(knowledge_base_service, "create_knowledge_base", fake_create)
    return calls


def _create_kb(client, embedding_model_id):
    return client.post(
        "/api/v1/knowledge-bases",
        data={
            "name": "kb", "language_id": "1", "embedding_model_id": str(embedding_model_id),
            "chunk_size": "500", "chunk_overlap": "50", "chunk_type_id": "1",
            "search_method_id": "1", "top_k": "3", "threshold": "0.4",
        },
        files={"file": ("doc.pdf", b"doc", "application/pdf")},
    )


def test_kb_rejects_other_users_custom_embedding_model(db, sample_member, other_member, kb_upstream):
    _seed(db, other_member, 31, is_catalog=False)

    with _as(db, sample_member) as client:
        response = _create_kb(client, 31)

    assert response.status_code == 404, response.text
    assert kb_upstream == []


@pytest.mark.parametrize(
    "owner, is_catalog, caller",
    [
        ("other", True, "user"),    # 카탈로그
        ("me", False, "user"),      # 본인 커스텀
        (None, None, "user"),       # 게이트웨이 매핑 없음
        ("other", False, "admin"),  # admin 은 검사하지 않음
    ],
)
def test_kb_allows_accessible_embedding_model(
        db, sample_member, admin_member, other_member, kb_upstream, owner, is_catalog, caller):
    user = admin_member if caller == "admin" else sample_member
    if owner is not None:
        _seed(db, user if owner == "me" else other_member, 32, is_catalog=is_catalog)

    with _as(db, user) as client:
        response = _create_kb(client, 32)

    assert response.status_code == 201, response.text
    assert kb_upstream == [32]


# ---------- 모델 상세 관계 노드 ----------

def _detail_with_relations():
    return ModelResponse(
        id=40,
        name="root",
        visibility="CATALOG",
        parent_model={"id": 41, "name": "secret-parent", "description": "p", "parent_model": None},
        child_models=[
            {
                "id": 42, "name": "secret-child", "description": "private",
                "child_models": [
                    {"id": 43, "name": "catalog-grandchild", "description": "g", "child_models": []},
                ],
            },
            {"id": 44, "name": "my-child", "description": "mine", "child_models": []},
            {"id": 45, "name": "unmapped-child", "description": "u", "child_models": []},
        ],
        created_at=datetime(2026, 12, 1),
        updated_at=datetime(2026, 12, 1),
    )


@pytest.fixture
def relation_tree(db, sample_member, other_member, monkeypatch):
    _seed(db, other_member, 40, is_catalog=True)
    _seed(db, other_member, 41, is_catalog=False)
    _seed(db, other_member, 42, is_catalog=False)
    _seed(db, other_member, 43, is_catalog=True)
    _seed(db, sample_member, 44, is_catalog=False)

    async def fake_get_model(model_id, user_info=None):
        assert model_id == 40
        return _detail_with_relations()

    monkeypatch.setattr(model_service, "get_model", fake_get_model)


def test_relation_nodes_hide_other_users_custom_models(db, sample_member, relation_tree):
    with _as(db, sample_member) as client:
        response = client.get("/api/v1/models/40")

    assert response.status_code == 200, response.text
    data = response.json()
    parent = data["parent_model"]
    hidden_child, my_child, unmapped_child = data["child_models"]
    assert (parent["id"], parent["name"], parent["description"]) == (41, None, None)
    assert (hidden_child["id"], hidden_child["name"], hidden_child["description"]) == (42, None, None)
    # 숨긴 노드 아래의 카탈로그 모델, 본인 모델, 매핑 없는 모델은 그대로 둔다
    assert hidden_child["child_models"][0]["name"] == "catalog-grandchild"
    assert my_child["name"] == "my-child"
    assert unmapped_child["name"] == "unmapped-child"


def test_relation_nodes_unchanged_for_admin(db, admin_member, relation_tree):
    with _as(db, admin_member) as client:
        response = client.get("/api/v1/models/40")

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["parent_model"]["name"] == "secret-parent"
    assert data["child_models"][0]["name"] == "secret-child"
