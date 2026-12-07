"""Релизная дисциплина: версии и идентичность запущенного кода.

«Выпущено» и «работает» — разные состояния: служба идёт из рабочего дерева,
а wheel собирается из тега. Эти проверки не дают им разойтись молча.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from onesmcp_gateway import __version__
from onesmcp_gateway import server as server_module
from onesmcp_gateway.server import _git_executable, build_info

ROOT = Path(__file__).resolve().parents[1]


def _pyproject_version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["version"]


def _lock_version() -> str | None:
    data = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    return next(
        (
            package["version"]
            for package in data["package"]
            if package["name"] == "onesmcp-gateway"
        ),
        None,
    )


def test_versions_agree_across_pyproject_package_and_lock():
    """Версии pyproject, пакета и uv.lock обязаны совпадать."""
    assert _pyproject_version() == __version__
    assert _lock_version() == __version__


def test_build_info_reports_version_and_survives_missing_git(monkeypatch):
    info = build_info()
    assert info["version"] == __version__
    assert set(info) == {"version", "git_sha", "dirty"}

    def broken(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr("subprocess.run", broken)
    assert build_info() == {"version": __version__, "git_sha": None, "dirty": None}


def test_git_found_even_when_service_path_lacks_it(tmp_path, monkeypatch):
    """Windows-служба живёт без git в PATH: берём из каталогов установки.

    Живая приёмка 0.6.0 показала git_sha=null у службы — так индикатор
    происхождения постройки терял смысл, хотя гита в системе нет только в PATH.
    """
    monkeypatch.setattr(server_module.shutil, "which", lambda name: None)
    fake = tmp_path / "Git" / "cmd" / "git.exe"
    fake.parent.mkdir(parents=True)
    fake.write_bytes(b"")
    missing = tmp_path / "нет" / "git.exe"
    assert _git_executable([missing, fake]) == str(fake)
    assert _git_executable([missing]) is None
