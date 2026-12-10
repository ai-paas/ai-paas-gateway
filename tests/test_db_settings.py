"""DB 접속 설정 (2026-12-10 점검 F-38).

- 앱 PostgreSQL 세션에는 statement_timeout 을 건다.
- 마이그레이션은 MIGRATION_DATABASE_URL 이 있으면 그 계정으로 돈다(DDL 권한을 앱 계정과 나누기 위해).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.database import connect_args_for

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("url", ["postgresql://db/app", "postgresql+psycopg2://db/app"])
def test_postgres_sessions_get_statement_timeout(url):
    assert connect_args_for(url, 30000) == {"options": "-c statement_timeout=30000"}


@pytest.mark.parametrize("url, timeout_ms", [("sqlite://", 30000), ("postgresql://db/app", 0)])
def test_no_timeout_for_sqlite_or_when_disabled(url, timeout_ms):
    assert connect_args_for(url, timeout_ms) == {}


def _offline_sql(env_overrides: dict) -> str:
    """접속 없이(offline) 마지막 마이그레이션의 SQL 만 만든다. 어느 URL 의 dialect 로 만들었는지 본다."""
    env = {k: v for k, v in os.environ.items() if k != "MIGRATION_DATABASE_URL"}
    env.update(env_overrides)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "5d8e0f2a3b4c:6e9f1a3b4c5d", "--sql"],
        cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stderr[-500:]
    return result.stdout


def test_alembic_prefers_migration_database_url():
    with_migration_url = _offline_sql({"DATABASE_URL": "sqlite://", "MIGRATION_DATABASE_URL": "postgresql://localhost/offline"})
    app_url_only = _offline_sql({"DATABASE_URL": "sqlite://"})
    assert "SERIAL" in with_migration_url  # PostgreSQL dialect
    assert "SERIAL" not in app_url_only  # SQLite dialect
