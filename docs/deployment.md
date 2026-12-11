# 설치 · 실행 · 배포

## 로컬 개발

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # DATABASE_URL, JWT_SECRET_KEY는 필수
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

`./run.sh`는 의존성 설치 → `alembic upgrade head` → uvicorn 실행을 한 번에 수행한다.

`DATABASE_URL` 또는 `JWT_SECRET_KEY`가 없거나, `JWT_SECRET_KEY`가 32바이트 미만이거나 예시값이면 `app/config.py`가 기동 시점에 `ValueError`로 실패한다. provider를 켜는 경우(`PROXY_ENABLED` 등) 해당 base URL·계정도 함께 검증한다. 로컬 개발에서 Swagger(`/docs`)를 쓰려면 `.env`에 `APP_ENV=dev`를 둔다. 운영 `secrets.ENV_FILE`에는 `APP_ENV`를 넣지 않는다.

## Docker

```bash
docker compose up --build
```

```bash
docker build -t ai-paas-gateway .
docker run --env-file .env -d --name ai-paas-gateway-api -p 8000:8000 ai-paas-gateway
```

`docker compose`는 `.env`를 읽어 환경변수를 주입하고 소스를 볼륨 마운트한다(개발용, `--reload`).

이미지는 uid 10001(비root)로 `--reload` 없이 실행한다. 코드는 읽기 전용이고 파일 로그 폴더(`var/log`)만 쓸 수 있다. `LOG_DIR`을 바꾸거나 볼륨을 붙여 그 폴더에 쓸 수 없으면 기동은 하되 경고를 남기고 콘솔 로그만 쓴다. 두 compose 파일은 소스를 마운트하므로 `command`로 `--reload`를 붙인다.

운영(`APP_ENV`가 `dev`가 아님)에서는 `CORS_ALLOW_ORIGINS`에 프론트 주소를 명시해야 기동한다. 비우거나 `*`이면 `CORS_ALLOW_CREDENTIALS=true`(기본값)와 함께 쓸 수 없다. 배포 `.env`(`secrets.ENV_FILE`)와 `docker compose`로 운영 설정을 띄울 때 모두 해당한다. 로컬에서 compose를 쓸 때는 `APP_ENV=dev`를 둔다.

접근 로그와 감사 로그의 클라이언트 IP는 `X-Forwarded-For`를 직접 읽지 않고, uvicorn이 신뢰하는 프록시에서 온 경우에만 반영한 주소를 쓴다(`FORWARDED_ALLOW_IPS`, 기본 `127.0.0.1`). 리버스 프록시가 다른 주소(다른 호스트, Docker 브리지, ingress)에서 붙으면 그 프록시 주소를 `FORWARDED_ALLOW_IPS`에 넣는다. 8000 포트가 외부에 바로 열려 있으면 `*`를 쓰지 않는다. 로그인 실패 잠금도 이 주소로 IP별 횟수를 센다. 프록시 주소를 `FORWARDED_ALLOW_IPS`에 넣지 않으면 모든 사용자가 프록시 IP 하나로 보여, 여럿의 실패가 합쳐져 전원이 `LOGIN_LOCKOUT_SECONDS` 동안 로그인하지 못할 수 있다. 클라이언트가 보낸 `X-Request-ID`는 영문, 숫자, `.`, `_`, `-`로 된 64자 이하일 때만 그대로 쓰고, 그 밖에는 새 ID로 바꿔 응답 헤더로 돌려준다.

`docker-compose.test.yml`은 Postgres를 함께 띄우는 로컬 테스트용이다. 시크릿을 파일에 두지 않으므로
`.env.test`(gitignored)를 만들고 `--env-file`로 넘겨야 한다 — compose의 `${...}` 보간은 `env_file:` 값을 읽지 않는다.

```bash
cp .env.example .env.test        # POSTGRES_PASSWORD, JWT_SECRET_KEY 채우고 APP_ENV=dev
docker compose --env-file .env.test -f docker-compose.test.yml up -d --build
```

`develop` 브랜치 push 시 `.github/workflows/deploy.yml`이 self-hosted runner에서 이미지를 빌드하고 컨테이너를 재기동한다(`.env`는 `secrets.ENV_FILE`에서 생성).

## 테스트

```bash
python -m pytest tests/ -q -m "not postgres"
```

```bash
python -m pytest tests/ -q
```

- 현재 809건 통과 (`-m "not postgres"`).
- `postgres` 마커는 PostgreSQL 전용 테스트에 사용한다(`pytest.ini`). 실행에는 `TEST_DATABASE_URL`이 필요하다.
- 픽스처 표준은 `tests/conftest.py` (`sample_member`, `admin_member`, monkeypatch 기반 provider fake).
- 외부 provider 호출은 실제 네트워크를 타지 않도록 service 함수를 monkeypatch한다.
- `tests/conftest.py`가 app을 불러오기 전에 `DATABASE_URL`을 메모리 SQLite로, 상류 주소(`PROXY_TARGET_BASE_URL`, `HUB_CONNECT_TARGET_BASE_URL`, `ANY_CLOUD_TARGET_BASE_URL`)를 닫힌 로컬 포트로 덮는다. mock을 빠뜨려도 `.env`의 개발 DB와 상류 서버로 연결하지 않는다.
