"""일반 사용자 토큰으로 관리자 전용 API를 부를 수 없는지 보는 회귀 테스트.

- ADMIN_ROUTES 는 지금 `get_current_admin_user` 를 거치는 라우트 목록이다. 라우트를 추가하거나
  권한을 바꾸면 이 목록과 실제가 달라져 첫 테스트가 실패한다. 의도한 변경이면 목록을 같이 고친다
  (관리자 전용이던 라우트가 조용히 일반 사용자에게 열리는 것을 막는다).
- 두 번째 테스트는 의존성 덮어쓰기 없이 실제 access 토큰(일반 사용자)으로 모든 관리자 라우트를 불러 403 만 나오는지 본다.
"""
import re

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.auth import AuthService, get_current_admin_user
from app.config import settings
from app.database import get_db
from app.main import app

ADMIN_ROUTES = frozenset({
    ("DELETE", "/api/v1/any-cloud/admin/clusters/{cluster_name}/force"),
    ("DELETE", "/api/v1/any-cloud/admin/clusters/{stack_name}/orphan-state"),
    ("DELETE", "/api/v1/any-cloud/clusters/{cluster_name}/addons/{addon_id}"),
    ("DELETE", "/api/v1/any-cloud/clusters/{cluster_name}/observability/alert-rules/{rule_set_id}"),
    ("DELETE", "/api/v1/any-cloud/clusters/{cluster_name}/observability/alert-silences/{silence_id}"),
    ("DELETE", "/api/v1/any-cloud/credentials/{credential_id}"),
    ("DELETE", "/api/v1/any-cloud/helm-repos/{helm_repo_name}"),
    ("DELETE", "/api/v1/any-cloud/kubernetes/{resource_type}/{resource_name}"),
    ("DELETE", "/api/v1/any-cloud/system/cluster/{cluster_id}"),
    ("DELETE", "/api/v1/any-cloud/vms/{vm_name}"),
    ("DELETE", "/api/v1/knowledge-bases/admin/orphans/{surro_knowledge_id}"),
    ("DELETE", "/api/v1/members/{member_id}"),
    ("GET", "/api/v1/admin/dashboard/api-metrics"),
    ("GET", "/api/v1/admin/dashboard/events"),
    ("GET", "/api/v1/admin/dashboard/infra/nodes"),
    ("GET", "/api/v1/admin/dashboard/infra/resources"),
    ("GET", "/api/v1/admin/dashboard/infra/status"),
    ("GET", "/api/v1/admin/dashboard/providers/health"),
    ("GET", "/api/v1/admin/dashboard/summary"),
    ("GET", "/api/v1/admin/dashboard/trends"),
    ("GET", "/api/v1/admin/dashboard/users/top"),
    ("GET", "/api/v1/any-cloud/admin/agent/heartbeat-staleness"),
    ("GET", "/api/v1/any-cloud/admin/agent/policy/audit"),
    ("GET", "/api/v1/any-cloud/admin/agent/policy/preview"),
    ("GET", "/api/v1/any-cloud/admin/agents"),
    ("GET", "/api/v1/any-cloud/admin/clusters/{cluster_name}/drift"),
    ("GET", "/api/v1/any-cloud/audit-logs"),
    ("GET", "/api/v1/any-cloud/catalog/releases/{releaseName}/values"),
    ("GET", "/api/v1/any-cloud/credentials"),
    ("GET", "/api/v1/any-cloud/credentials/{credential_id}"),
    ("GET", "/api/v1/any-cloud/credentials/{credential_id}/reveal"),
    ("GET", "/api/v1/any-cloud/fleet/upgrade/preview"),
    ("GET", "/api/v1/any-cloud/fleet/upgrade/runs"),
    ("GET", "/api/v1/any-cloud/kubernetes/pods/{pod_name}/logs"),
    ("GET", "/api/v1/any-cloud/monit/{cluster_name}/query"),
    ("GET", "/api/v1/any-cloud/monit/{cluster_name}/query_range"),
    ("GET", "/api/v1/any-cloud/system/agents/health"),
    ("GET", "/api/v1/any-cloud/system/cluster/{cluster_name}/agent-bootstrap"),
    ("GET", "/api/v1/any-cloud/system/cluster/{cluster_name}/agent-manifest"),
    ("GET", "/api/v1/any-cloud/system/cluster/{cluster_name}/kubeconfig"),
    ("GET", "/api/v1/any-cloud/vms/{vm_name}/kubeconfig"),
    ("GET", "/api/v1/any-cloud/workflow/dead-letter-messages"),
    ("GET", "/api/v1/any-cloud/workflow/queues"),
    ("GET", "/api/v1/knowledge-bases/admin/orphans"),
    ("GET", "/api/v1/members/"),
    ("PATCH", "/api/v1/any-cloud/admin/clusters/{cluster_name}/agent-policy"),
    ("PATCH", "/api/v1/any-cloud/credentials/{credential_id}"),
    ("PATCH", "/api/v1/any-cloud/vms/{vm_name}"),
    ("PATCH", "/api/v1/learning/{experiment_id}/internal-access"),
    ("PATCH", "/api/v1/members/{member_id}/status"),
    ("POST", "/api/v1/admin/dashboard/api-metrics/flush"),
    ("POST", "/api/v1/admin/dashboard/providers/health/probe"),
    ("POST", "/api/v1/admin/dashboard/trends/refresh"),
    ("POST", "/api/v1/any-cloud/admin/agent/heartbeat-staleness"),
    ("POST", "/api/v1/any-cloud/admin/clusters/{cluster_name}/agent/reinstall"),
    ("POST", "/api/v1/any-cloud/admin/clusters/{cluster_name}/refresh-state"),
    ("POST", "/api/v1/any-cloud/catalog/{repoName}/{chartName}/deploy"),
    ("POST", "/api/v1/any-cloud/clusters/{cluster_name}/addons"),
    ("POST", "/api/v1/any-cloud/clusters/{cluster_name}/addons/{addon_id}/retry"),
    ("POST", "/api/v1/any-cloud/clusters/{cluster_name}/helm-releases"),
    ("POST", "/api/v1/any-cloud/clusters/{cluster_name}/helm-releases/{release_name}/operations"),
    ("POST", "/api/v1/any-cloud/clusters/{cluster_name}/nodes/{node_name}/debug-pod"),
    ("POST", "/api/v1/any-cloud/clusters/{cluster_name}/observability/alert-rules/install-all"),
    ("POST", "/api/v1/any-cloud/clusters/{cluster_name}/observability/alert-rules/{rule_set_id}"),
    ("POST", "/api/v1/any-cloud/clusters/{cluster_name}/observability/alert-silences"),
    ("POST", "/api/v1/any-cloud/clusters/{cluster_name}/upgrade"),
    ("POST", "/api/v1/any-cloud/credentials"),
    ("POST", "/api/v1/any-cloud/credentials/{credential_id}/health"),
    ("POST", "/api/v1/any-cloud/credentials/{credential_id}/health/refresh"),
    ("POST", "/api/v1/any-cloud/helm-repos"),
    ("POST", "/api/v1/any-cloud/kubernetes/{resource_type}"),
    ("POST", "/api/v1/any-cloud/kubernetes/{resource_type}/{resource_name}/restart"),
    ("POST", "/api/v1/any-cloud/kubernetes/{resource_type}/{resource_name}/scale"),
    ("POST", "/api/v1/any-cloud/monit/{cluster_name}/multi-query"),
    ("POST", "/api/v1/any-cloud/operations/{operation_id}/cancel"),
    ("POST", "/api/v1/any-cloud/system/cluster"),
    ("POST", "/api/v1/any-cloud/system/cluster-validations"),
    ("POST", "/api/v1/any-cloud/system/cluster-validations/preview"),
    ("POST", "/api/v1/any-cloud/system/cluster/{cluster_id}/refresh"),
    ("POST", "/api/v1/any-cloud/system/cluster/{cluster_name}/ssh-key"),
    ("POST", "/api/v1/any-cloud/vms"),
    ("POST", "/api/v1/any-cloud/vms/preflight"),
    ("POST", "/api/v1/any-cloud/vms/{vm_name}/operations"),
    ("POST", "/api/v1/any-cloud/vms/{vm_name}/ssh-key"),
    ("POST", "/api/v1/any-cloud/workflow/dead-letter-messages/{message_id}/operations"),
    ("POST", "/api/v1/members/"),
    ("POST", "/api/v1/workflows/{surro_workflow_id}/components/{component_id}/deployment-status"),
    ("PUT", "/api/v1/any-cloud/admin/clusters/{cluster_name}/agent-policy"),
    ("PUT", "/api/v1/any-cloud/clusters/{cluster_name}/helm-releases/{release_name}"),
    ("PUT", "/api/v1/any-cloud/clusters/{cluster_name}/upgrade-wave"),
    ("PUT", "/api/v1/any-cloud/system/cluster/{cluster_id}"),
    ("PUT", "/api/v1/models/base-deployments/{model_id}/status"),
})


def _dependency_calls(dependant):
    calls, stack = set(), [dependant]
    while stack:
        current = stack.pop()
        if current.call is not None:
            calls.add(current.call)
        stack.extend(current.dependencies)
    return calls


def _admin_routes_in_code():
    return {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and get_current_admin_user in _dependency_calls(route.dependant)
        for method in route.methods
    }


def test_admin_route_list_matches_code():
    in_code = _admin_routes_in_code()
    assert sorted(ADMIN_ROUTES - in_code) == [], "관리자 전용이던 라우트가 관리자 검사를 잃었다"
    assert sorted(in_code - ADMIN_ROUTES) == [], "새 관리자 전용 라우트는 ADMIN_ROUTES 에 추가한다"


def test_user_token_gets_403_on_every_admin_route(db, sample_member, monkeypatch):
    monkeypatch.setattr(settings, "ANY_CLOUD_ENABLED", True)  # 꺼져 있으면 권한 검사 전에 503 이 난다
    token = AuthService.create_access_token({"sub": sample_member.member_id, "role": "admin"})  # role 주장은 무시돼야 한다

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        failures = []
        for method, path in sorted(ADMIN_ROUTES):
            url = re.sub(r"\{[^}]+\}", "1", path)
            status = client.request(method, url, headers={"Authorization": f"Bearer {token}"}).status_code
            if status != 403:
                failures.append(f"{method} {path} -> {status}")
    finally:
        app.dependency_overrides.clear()
    assert failures == []
