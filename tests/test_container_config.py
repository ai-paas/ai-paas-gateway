"""컨테이너 실행 설정: 비root 실행, 운영 이미지의 --reload 제거, 로그 폴더를 못 쓸 때의 동작."""
import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from app import logging_config
from app.config import settings

ROOT = Path(__file__).resolve().parent.parent


def _instructions(dockerfile: str) -> list[tuple[str, str]]:
    text = re.sub(r"\\\r?\n", " ", dockerfile)
    result = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keyword, _, rest = line.partition(" ")
            result.append((keyword.upper(), rest.strip()))
    return result


def test_dockerfile_runs_as_non_root_without_reload():
    instructions = _instructions((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    users = [rest for keyword, rest in instructions if keyword == "USER"]
    assert users, "USER 지시어가 없으면 root 로 돈다"
    user = users[-1].split(":")[0]
    assert user not in ("root", "0")
    cmd = [rest for keyword, rest in instructions if keyword == "CMD"][-1]
    assert "--reload" not in cmd


@pytest.mark.parametrize("compose_file", ["docker-compose.yml", "docker-compose.test.yml"])
def test_dev_compose_keeps_reload(compose_file):
    text = (ROOT / compose_file).read_text(encoding="utf-8")
    assert re.search(r"^\s+command: .*--reload", text, re.MULTILINE)


def test_cluster_credential_files_are_ignored():
    assert "kubeconfig" in (ROOT / ".gitignore").read_text(encoding="utf-8").split()
    assert "**/kubeconfig" in (ROOT / ".dockerignore").read_text(encoding="utf-8").split()


@pytest.fixture
def restore_logging():
    names = ("", "app.access", "uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {name: (logging.getLogger(name).handlers[:], logging.getLogger(name).level, logging.getLogger(name).propagate) for name in names}
    yield
    for name, (handlers, level, propagate) in saved.items():
        logger = logging.getLogger(name)
        for handler in logger.handlers:
            if handler not in handlers:
                handler.close()
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate


def _file_handlers(logger_name: str) -> list:
    return [h for h in logging.getLogger(logger_name).handlers if isinstance(h, RotatingFileHandler)]


def test_unwritable_log_dir_falls_back_to_console(monkeypatch, tmp_path, restore_logging):
    monkeypatch.setattr(settings, "LOG_FILE_ENABLED", True)
    monkeypatch.setattr(settings, "LOG_ACCESS_ENABLED", True)
    monkeypatch.setattr(settings, "LOG_DIR", str(tmp_path / "log"))

    def deny(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(logging_config, "_create_file_handler", deny)
    logging_config.configure_logging()

    assert _file_handlers("") == []
    assert _file_handlers("app.access") == []
    assert logging.getLogger("app.access").handlers, "access 로그는 콘솔로 남는다"


def test_writable_log_dir_keeps_file_logging(monkeypatch, tmp_path, restore_logging):
    monkeypatch.setattr(settings, "LOG_FILE_ENABLED", True)
    monkeypatch.setattr(settings, "LOG_ACCESS_ENABLED", True)
    monkeypatch.setattr(settings, "LOG_DIR", str(tmp_path / "log"))
    logging_config.configure_logging()

    assert {Path(h.baseFilename).name for h in _file_handlers("")} == {"app.log", "error.log"}
    assert [Path(h.baseFilename).name for h in _file_handlers("app.access")] == ["access.log"]
