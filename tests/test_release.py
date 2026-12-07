"""Релизная дисциплина: версии и идентичность запущенного кода.

«Выпущено» и «работает» — разные состояния: служба идёт из рабочего дерева,
а wheel собирается из тега. Эти проверки не дают им разойтись молча.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from onesmcp_gateway import __version__
from onesmcp_gateway.server import build_info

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
