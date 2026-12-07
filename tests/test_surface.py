"""Удобство MCP-поверхности гейтвея для агента: компактные описания, живой base."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import ClassVar

from mcp.types import CallToolResult, TextContent, Tool

from onesmcp_gateway import backends
from onesmcp_gateway import server as server_module
from onesmcp_gateway.server import BASE_DESCRIPTION, GatewayServer


class _StubRouterAI:
    """RouterAI-прокси без инструментов: поверхность служб смотрим отдельно."""

    tools: ClassVar[list[Tool]] = []

    async def call(self, name: str, arguments: dict) -> CallToolResult:
        raise AssertionError("в этих тестах RouterAI не вызывается")


def make_db(path) -> None:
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
            [("port_codemetadata", "64379"), ("active_base", "ssl-3-2-1-412")],
        )
        conn.executemany(
            "INSERT INTO configurations(id, slug, name, is_active) VALUES (?, ?, ?, ?)",
            [
                (1, "ssl-3-2-1-412", "БСП 3.2.1.412", 1),
                (2, "ut-11-6-1-59", "UT 11", 0),
            ],
        )


def make_server(db_path) -> GatewayServer:
    server = GatewayServer(db_path, routerai_mcp=_StubRouterAI())
    server._reload_state()
    service = server.services["codemetadata"]
    service.online = True
    service.tools = [
        Tool(
            name="find_objects",
            description="Ищет объекты метаданных по подстроке.",
            input_schema={"type": "object", "properties": {"pattern": {"type": "string"}}},
        )
    ]
    service.bases = ["ssl-3-2-1-412"]
    return server


def test_catalog_compact_and_base_free_of_enum(tmp_path):
    async def scenario() -> dict[str, Tool]:
        return {t.name: t for t in await make_server(tmp_path / "state.db").list_tools()}

    db = tmp_path / "state.db"
    make_db(db)
    by_name = asyncio.run(scenario())

    assert "list_bases" in by_name
    tool = by_name["codemetadata__find_objects"]
    # описание — только исходное, без «Служба: ... (порт ...)» и дубля про base
    assert tool.description == "Ищет объекты метаданных по подстроке."
    prop = tool.input_schema["properties"]["base"]
    assert prop["description"] == BASE_DESCRIPTION
    # enum со slugs не публикуем: свежие базы не должен отвергать клиент
    assert "enum" not in prop
    # исходные параметры службы сохраняются
    assert "pattern" in tool.input_schema["properties"]


def test_bases_report_is_compact_for_agent(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    make_db(db)
    server = make_server(db)
    monkeypatch.setattr(server, "refresh_state", lambda: asyncio.sleep(0))

    async def scenario() -> dict:
        result = await server.call_tool("list_bases", {})
        return json.loads(result.content[0].text)

    report = asyncio.run(scenario())

    text = json.dumps(report, ensure_ascii=False)
    assert "port" not in text and "state_db" not in text
    assert report["active_base"] == "ssl-3-2-1-412"
    base = next(b for b in report["bases"] if b["slug"] == "ssl-3-2-1-412")
    assert base["name"] == "БСП 3.2.1.412" and base["active"] is True
    assert base["services"] == ["codemetadata"]
    assert report["services"]["codemetadata"] == {
        "online": True,
        "tools": 1,
        "bases": 1,
    }


def test_unknown_base_message_lists_known_slugs(tmp_path):
    db = tmp_path / "state.db"
    make_db(db)

    async def scenario() -> CallToolResult:
        return await make_server(db).call_tool(
            "codemetadata__find_objects", {"pattern": "х", "base": "nope"}
        )

    result = asyncio.run(scenario())
    text = result.content[0].text
    assert result.is_error
    assert "nope" in text
    assert "ssl-3-2-1-412, ut-11-6-1-59" in text
    assert "list_bases" in text


def test_base_added_to_desktop_after_start_works_without_restart(
    tmp_path, monkeypatch
):
    db = tmp_path / "state.db"
    make_db(db)
    server = make_server(db)

    async def fake_check_base(service, slug):
        return True

    async def fake_call_tool(url, name, arguments):
        return CallToolResult(
            content=[TextContent(type="text", text=f"вызван {name} на {url}")]
        )

    monkeypatch.setattr(server_module, "check_base", fake_check_base)
    monkeypatch.setattr(server_module, "call_tool", fake_call_tool)

    # конфигурацию добавили в десктоп уже после запуска гейтвея
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO configurations(id, slug, name, is_active) "
            "VALUES (3, 'fresh-base', 'Свежая база', 0)"
        )

    async def scenario() -> CallToolResult:
        return await server.call_tool(
            "codemetadata__find_objects", {"pattern": "х", "base": "fresh-base"}
        )

    result = asyncio.run(scenario())
    assert not result.is_error
    assert "fresh-base" in result.content[0].text
    assert "fresh-base" in server.services["codemetadata"].bases


def test_embeddings_bases_are_never_probed(monkeypatch):
    """Базовые MCP-входы службы эмбеддингов закрыты служебным пропуском:
    опросывать их — только рисовать 403 в журнале десктопа."""
    opened: list[str] = []

    class FakeClient:
        def __init__(self, url: str) -> None:
            opened.append(url)

        async def __aenter__(self):
            raise RuntimeError("транспорт не должен открываться вовсе")

        async def __aexit__(self, *exc) -> bool:
            return False

    monkeypatch.setattr(backends, "streamable_http_client", FakeClient)
    embeddings = backends.ServiceState(name="embeddings", port=1)
    analyst = backends.ServiceState(name="helpsearch", port=1)

    assert asyncio.run(backends.check_base(embeddings, "база")) is False
    assert asyncio.run(backends.check_base(embeddings, None)) is False
    assert asyncio.run(backends.check_base(analyst, "база")) is False

    # эмбеддинги проверены только без базы, аналитическая служба — как раньше
    assert opened == [
        "http://127.0.0.1:1/mcp",
        "http://127.0.0.1:1/база/helpsearch/mcp",
    ]
