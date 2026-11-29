"""Конфигурация гейтвея: порты служб и перечень баз читаются из state.db десктопа.

Никаких захардкоженных портов и ручной настройки при запуске: десктоп — источник
истины. База данных открывается только для чтения.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path


def default_state_db() -> Path:
    """Путь к state.db десктопа one-s-mcp (переопределяется ONESMCP_DESKTOP_DB)."""
    override = os.environ.get("ONESMCP_DESKTOP_DB")
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA")
    root = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return root / "ru.onesmcp.desktop" / "state.db"


@dataclass(frozen=True)
class BaseInfo:
    """Одна база конфигурации, известная десктопу."""

    slug: str
    name: str
    is_active: bool


def read_desktop(db_path: Path) -> tuple[dict[str, int], list[BaseInfo]]:
    """Вернуть (имя службы -> порт, все базы) из state.db десктопа."""
    if not db_path.is_file():
        raise FileNotFoundError(f"БД настроек десктопа не найдена: {db_path}")
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        ports_raw = list(
            connection.execute(
                "SELECT key, value FROM settings WHERE key LIKE 'port_%'"
            )
        )
        ports: dict[str, int] = {}
        for key, value in ports_raw:
            if not str(key).startswith("port_"):
                continue
            try:
                ports[str(key)[5:]] = int(value)
            except (TypeError, ValueError):
                continue
        bases = [
            BaseInfo(str(slug), str(name), bool(active))
            for slug, name, active in connection.execute(
                "SELECT slug, name, is_active FROM configurations ORDER BY id"
            )
        ]
        return ports, bases
    finally:
        connection.close()
