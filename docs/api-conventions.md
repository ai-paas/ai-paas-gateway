# API 규약

## 인증 / 인가

- **토큰**: HS256 JWT. Access Token(기본 30분) + Refresh Token(기본 7일).
- **Refresh Token 전달**: 응답 본문 + httpOnly 쿠키(`AUTH_REFRESH_COOKIE_*`로 name/secure/samesite/path 제어).
- **Swagger 로그인**: `POST /api/v1/auth/token` (OAuth2 password flow, `username` 필드에 `member_id` 입력).
- **로그아웃**: 프로세스 로컬 blacklist(`app/auth.py`의 `TOKEN_BLACKLIST`)에 토큰 등록 + refresh 쿠키 삭제.
- **역할**: `members.role` = `admin` | `user` (기본 `user`).

| 권한 유형 | 판정 방식 |
|---|---|
| 공개 | `/`, `/health`, `/api/v1/auth/login`, `/auth/token`, `/auth/refresh`, `/auth/logout`, 시연용 서명 링크 `/models/{model_id}/files/temp-kaggle-download`. 목록은 `tests/test_security_baseline.py`의 `PUBLIC_ROUTES`가 고정한다. `/docs`, `/redoc`, `/api/v1/openapi.json`은 `APP_ENV=dev`일 때만 열린다 |
| 인증 | `Depends(get_current_user)` — 유효한 access token 필요 |
| 관리자 | `Depends(get_current_admin_user)` — `role == "admin"`. Any Cloud는 변경 라우트 전부와 함께 파드 로그, 원문 PromQL(`query`, `query_range`, `multi-query`), configmap 조회, `credentialId`를 지정한 provider 조회도 관리자 전용이다. 일반 사용자 모니터링은 표준 지표 라우트를 쓴다 |
| 소유자 (403) | 라우트 내부에서 `current_user.role != "admin" and 리소스.created_by != current_user.member_id` → 403. 관리자는 우회. services, workflows, knowledge_bases. 워크플로우 목록은 일반 사용자에게 본인 것만 준다(`creator_id`는 admin 전용) |
| 소유자 (404) | CRUD 소유권 조회(`check_*_ownership`)가 실패하면 존재 여부를 숨기고 404 `"not found or access denied"`. 관리자 우회 없음. datasets, models, learning |
| 공유 읽기, 본인 쓰기 | prompts: 일반 사용자는 본인 것과 admin 소유 공유 프롬프트를 읽고, 수정과 삭제는 본인 것만(공유 403, 남의 개인 것 404). workflow 템플릿: 읽기와 복사는 모두, 수정과 삭제는 작성자(`workflow_templates`)나 admin(작성자 기록이 없는 템플릿은 admin만). 템플릿 경로에 일반 워크플로우 ID를 넣으면 404 |
| 참조 검사 | 워크플로우와 템플릿 정의의 `knowledge_base_id`(본인 것만), `prompt_id`(본인 것과 공유), `model_id`(본인 커스텀과 카탈로그, 게이트웨이 매핑이 없는 모델은 허용)를 생성, 수정, 실행 때 검사. 지식베이스 생성의 `embedding_model_id`도 같은 모델 규칙(`model_crud.get_hidden_model_ids`)으로 MLOps 호출 전에 검사. 남의 것은 404. 관리자 제외 |
| 카탈로그 모델 | 카탈로그 모델은 모든 사용자에게 보이므로 일반 사용자는 본인이 `auto-generate`로 등록했어도 삭제할 수 없다(403, MLOps 삭제 호출 안 함). 판정은 활성 매핑의 `is_catalog` 캐시. 관리자는 기존대로 본인 매핑이 있으면 삭제. 모델 상세의 `parent_model`, `child_models` 노드 중 남의 커스텀 모델은 `id`와 트리 구조만 두고 `name`, `description`을 null로 비운다(관리자 제외) |
| 본인 또는 관리자 | `check_member_access(current_user, member_id)` — members 도메인 |
| WebSocket | `Depends(get_ws_admin_user)` — 핸드셰이크 단계에서 검증. 브라우저는 헤더를 못 붙이므로 `new WebSocket(url, ["bearer", accessToken])` 서브프로토콜, 서버-서버는 `Authorization: Bearer`. 토큰을 query string에 싣지 않는다 |

> `learning`은 관리자 요청 시 상세/삭제 전에 `_sync_external_experiments_for_admin()`으로 미매핑 upstream 실험을 admin 소유로 동기화한 뒤 소유권을 검사한다. 모델도 미매핑 upstream 모델을 admin 소유로 동기화하는 경로(`scripts/sync_models.py`)를 별도로 갖는다.

## 페이지네이션

- 요청: `page` (≥1, 기본 1), `size` (1~100, 기본 20)
- 응답: `{ "data": [...], "total": int, "page": int, "size": int }`
- upstream의 `page_size`/`limit`/`offset`/`items`/`results`는 service adapter 내부에서 변환하며 public 스펙에 노출하지 않는다.
- 예외: `GET /api/v1/hub-connect/models`는 허브 원본 호환을 위해 `page` + `limit`을 그대로 노출한다.
- `GET /api/v1/datasets`는 `has_more`, `total_is_exact`를 추가로 반환한다(upstream total이 부정확할 수 있음).
- any-cloud 목록은 `{ data, total, page, size, total_pages, has_next, nextPageToken, degraded* }`를 반환한다.
  - **다음 페이지 판단은 `has_next` 하나만 보면 된다** — offset/cursor 두 모드 공통.
  - `GET /any-cloud/kubernetes/{resource_type}`만 cursor 모드다. K8s가 총계를 주지 않으므로 `total`은 현재 페이지 건수이고 `total_pages`는 의미가 없다. 다음 페이지는 응답의 `nextPageToken`을 요청의 `pageToken`으로 되돌려 보낸다(예외 표에 등록된 pass-through).
  - `degraded` / `degradedReason` / `degradedMessage`가 실리면 에이전트 장애로 인한 부분 가용이다. `data`가 비어도 "리소스 없음"이 아니다.
  - `GET /any-cloud/monit/{cluster_name}/query`·`query_range`의 `limit`은 페이지네이션이 아니라 Prometheus 쿼리 옵션이다.

## 정렬

- 공통 파서: `app/common/sort.py`
- 형식: `sort=-created_at,name` (`-` 접두사 = DESC)
- 허용 필드 화이트리스트 검증, 빈 토큰·중복 필드는 422, 페이지 경계 안정화를 위한 tie-breaker 자동 부가, NULL은 항상 마지막.
- 지원: members, services, workflows, datasets, models, prompts, knowledge-bases, learning, hub-connect

## 삭제 정책

- 매핑 테이블 8종(services, workflows, models, datasets, prompts, knowledge_bases, experiments, model_improvements)은 **soft delete** (`deleted_at`, `deleted_by`, `is_active`).
- `DELETE /api/v1/members/{member_id}`는 **관리자 전용 하드 삭제**. 회원 생성이 관리자 전용이라 일반 사용자는 본인 계정이어도 403.
- 워크플로우 삭제/정리는 upstream 리소스 회수를 위해 2단계(`DELETE` → `finalize-deletion`, `cleanup` → `finalize-cleanup`).

## 감사 로그 · 요청 로깅

- `app/services/audit_service.py`가 `audit_logs`에 생성/수정/삭제/복구/로그인/로그아웃/권한변경 이벤트를 기록한다. 감사 기록 실패가 본 요청을 깨지 않는다(best-effort).
- 회원 생성, 수정, 상태 변경, 삭제와 `POST /api/v1/auth/change-password`도 기록한다. 역할이 바뀌면 `permission_change`다. `member_id`, `role`, `is_active`는 이전 값과 새 값을, 이메일, 연락처, 비밀번호 같은 나머지 필드는 이름만 남긴다.
- 회원 `role`은 `user`, `admin`만 받는다. 그 밖의 값은 422.
- 로그인 실패(`/auth/login`, `/auth/token`)는 `login_failed`로 남긴다. 수행자는 `anonymous`, 시도한 아이디는 대상이다. 잠긴 동안의 요청은 남기지 않는다.

## 인증과 권한

- 역할은 토큰이 아니라 DB에서 읽는다. 토큰의 `role` 값을 바꿔도 권한이 바뀌지 않는다.
- 관리자 전용 라우트는 `get_current_admin_user`를 거친다. 목록은 `tests/test_admin_route_guard.py`의 `ADMIN_ROUTES`이고, 라우트 권한을 바꾸면 그 목록도 같이 고친다.
- 로그인 실패 잠금: 같은 아이디 5번, 같은 IP 20번(15분 안) 틀리면 15분 동안 `429`와 `Retry-After`. 없는 아이디도 같게 잠긴다. `/auth/change-password`의 현재 비밀번호 실패도 같이 센다. 서버에서 sleep으로 늦추지 않는다(요청마다 워커를 붙잡아 그 자체가 서비스 거부가 된다).
- 로그아웃은 access 토큰과 refresh 쿠키의 토큰을 함께 폐기한다.
- `RequestLoggingMiddleware`는 요청마다 `X-Request-ID`를 부여·응답 헤더에 반영하고, access 로그를 남기며 응답시간을 in-process 버퍼에 적재한다(`LOG_ACCESS_MASK_PATHS`에 등록된 경로는 member_id·query를 마스킹).
