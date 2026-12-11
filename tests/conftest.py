"""
테스트 공통 fixture

DB 전략:
- 기본: SQLite in-memory (빠른 CRUD 단위 테스트)
- 선택: TEST_DATABASE_URL 환경변수로 PostgreSQL 전환 가능
"""
import os
import secrets
from contextlib import contextmanager

# 테스트가 로컬 .env 의 개발 DB와 상류 서버로 실제 연결하지 않게 app 을 import 하기 전에 덮는다.
# app.config 의 load_dotenv 는 이미 있는 환경 변수를 덮지 않는다. 127.0.0.1:9 는 닫힌 포트라 바로 거부된다.
# app.database 의 엔진(SessionLocal)은 빈 메모리 SQLite 가 되고, 테스트 DB는 아래 _engine 이 따로 만든다.
os.environ["DATABASE_URL"] = "sqlite://"
for _name in ("PROXY_TARGET_BASE_URL", "HUB_CONNECT_TARGET_BASE_URL", "ANY_CLOUD_TARGET_BASE_URL"):
    os.environ[_name] = "http://127.0.0.1:9"
# 서명키도 .env 의 실제 값 대신 실행마다 새로 만든 값을 쓴다. .env 가 없는 깨끗한 checkout 에서도 app 을 불러올 수 있다.
os.environ["JWT_SECRET_KEY"] = secrets.token_urlsafe(48)
# Any Cloud 라우트는 플래그가 꺼져 있으면 503 이다. 상류는 위에서 닫힌 포트로 돌렸으니 켜도 밖으로 나가지 않는다.
os.environ["ANY_CLOUD_ENABLED"] = "true"
# 운영 판정(APP_ENV 없음)에서 CORS "*" 와 credentials 를 함께 쓰면 기동을 막는다. .env 값과 상관없이 시험용 주소 하나로 둔다.
os.environ["CORS_ALLOW_ORIGINS"] = "http://testserver"

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

# 모든 모델을 import해야 Base.metadata에 등록됨
from app.models import (
    Member
)
from app.models.base import Base


def get_test_engine():
    """테스트 DB 엔진 생성 (환경변수 기반 백엔드 전환)"""
    test_db_url = os.environ.get("TEST_DATABASE_URL")

    if test_db_url:
        # PostgreSQL 테스트 DB
        engine = create_engine(test_db_url)
    else:
        # SQLite in-memory (기본)
        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False}
        )
        # SQLite에서 FK 제약 활성화
        @event.listens_for(engine, "connect")
        def set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


# 모듈 레벨 엔진 (세션 전체에서 재사용)
_engine = get_test_engine()

DUMMY_PASSWORD_HASH = "$2b$12$dummyhashvalue1234567890abcdefghijklmnopqrstuv"


def make_member(member_id: str, *, role: str = "user", name: str = None) -> Member:
    """테스트용 활성 회원."""
    return Member(
        name=name or member_id,
        member_id=member_id,
        email=f"{member_id}@example.com",
        password_hash=DUMMY_PASSWORD_HASH,
        role=role,
        is_active=True,
    )


@contextmanager
def committed_session(purge, *, autoflush: bool = True):
    """준비 데이터를 실제로 commit 하는 세션. 라우트의 rollback 경로를 검증할 때 쓴다.

    공용 `db` fixture 는 외부 트랜잭션에 rollback_only 로 참여해, 라우트가 rollback 하면
    준비 데이터까지 되돌아간다. 이 세션은 실제로 commit 하므로 purge(session) 가 시작과 끝에
    남은 행을 지운다(commit 은 여기서 한다).
    커넥션에 고정해야 TestClient 스레드도 같은 SQLite in-memory DB 를 본다.
    """
    connection = _engine.connect()
    session = Session(bind=connection, autoflush=autoflush)
    purge(session)
    session.commit()
    try:
        yield session
    finally:
        session.rollback()
        purge(session)
        session.commit()
        session.close()
        connection.close()


@pytest.fixture(scope="session", autouse=True)
def setup_database():
    """세션 시작 시 테이블 생성, 종료 시 정리"""
    # postgresql_where 등 PostgreSQL 전용 인덱스는 SQLite에서 무시됨
    # SQLAlchemy가 자동으로 처리하므로 별도 조치 불필요
    Base.metadata.create_all(bind=_engine)
    yield
    Base.metadata.drop_all(bind=_engine)


@pytest.fixture(autouse=True)
def _reset_auth_memory():
    """로그인 실패 잠금과 토큰 폐기 목록은 프로세스 메모리라, 시험끼리 섞이지 않게 매번 비운다."""
    from app.auth import TOKEN_BLACKLIST, login_throttle

    login_throttle.reset()
    TOKEN_BLACKLIST.clear()
    yield
    login_throttle.reset()
    TOKEN_BLACKLIST.clear()


@pytest.fixture
def db():
    """
    각 테스트마다 독립된 DB 세션 제공 (트랜잭션 롤백으로 격리)

    흐름:
    1. connection 생성
    2. transaction 시작
    3. session 바인딩
    4. yield → 테스트 실행
    5. session.close()
    6. transaction.rollback() → 테스트 데이터 롤백
    7. connection.close()

    주의: 이 세션은 외부 트랜잭션에 rollback_only 로 참여한다. 라우트가
    session.rollback() 을 호출하는 경로를 검증할 때는 `committed_session` 을 쓴다.
    """
    connection = _engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)

    yield session

    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture
def sample_member(db):
    """FK 의존성 해결용 기본 Member 레코드"""
    member = Member(
        name="테스트유저",
        member_id="testuser",
        email="test@example.com",
        password_hash="$2b$12$dummyhashvalue1234567890abcdefghijklmnopqrstuv",
        role="user",
        is_active=True
    )
    db.add(member)
    db.flush()
    return member


@pytest.fixture
def admin_member(db):
    """관리자 Member 레코드"""
    member = Member(
        name="관리자",
        member_id="admin",
        email="admin@example.com",
        password_hash="$2b$12$dummyhashvalue1234567890abcdefghijklmnopqrstuv",
        role="admin",
        is_active=True
    )
    db.add(member)
    db.flush()
    return member
