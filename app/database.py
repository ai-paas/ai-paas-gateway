from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings

def connect_args_for(database_url: str, statement_timeout_ms: int) -> dict:
    """PostgreSQL 세션에 statement_timeout 을 건다. 앱 쿼리가 DB를 오래 붙잡지 않게(F-38). 0 이면 끈다."""
    if database_url.startswith("postgresql") and statement_timeout_ms > 0:
        return {"options": f"-c statement_timeout={statement_timeout_ms}"}
    return {}


engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
    connect_args=connect_args_for(settings.DATABASE_URL, settings.DB_STATEMENT_TIMEOUT_MS),
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def commit_or_rollback(db):
    """commit 실패 시 rollback 후 예외를 다시 올린다.

    호출자가 예외를 삼키고 같은 세션을 계속 써도 PendingRollbackError 가 나지 않게 한다.
    """
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise


# DB 세션 의존성
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()