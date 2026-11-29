"""Конфигурация читается из state.db десктопа и только для чтения."""

from __future__ import annotations

import sqlite3

import pytest

from onesmcp_gateway.config import BaseInfo, read_desktop


def make_db(path, *, with_bases: bool = True) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE configurations "
            "(id INTEGER PRIMARY KEY, slug TEXT, name TEXT, is_active INTEGER)"
        )
        conn.executemany(
            "INSERT INTO settings(key, value) VALUES (?, ?)",
            [
                ("port_embeddings", "58682"),
                ("port_codemetadata", "64379"),
                ("port_broken", "не число"),
                ("active_base", "ssl-3-2-1-412"),
            ],
        )
        if with_bases:
            conn.executemany(
                "INSERT INTO configurations(id, slug, name, is_active) "
                "VALUES (?, ?, ?, ?)",
                [
                    (1, "ssl-3-2-1-412", "БСП 3.2.1.412", 1),
                    (2, "ut-11-6-1-59", "UT 11", 0),
                ],
            )


def test_read_desktop_ports_and_bases(tmp_path):
    db = tmp_path / "state.db"
    make_db(db)
    ports, bases = read_desktop(db)
    assert ports == {"embeddings": 58682, "codemetadata": 64379}
    assert bases == [
        BaseInfo("ssl-3-2-1-412", "БСП 3.2.1.412", True),
        BaseInfo("ut-11-6-1-59", "UT 11", False),
    ]


def test_read_desktop_empty_configurations(tmp_path):
    db = tmp_path / "state.db"
    make_db(db, with_bases=False)
    ports, bases = read_desktop(db)
    assert ports["codemetadata"] == 64379
    assert bases == []


def test_missing_db(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_desktop(tmp_path / "нет.db")
