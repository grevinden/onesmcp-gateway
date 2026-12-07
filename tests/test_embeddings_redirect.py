"""Проверки разбора и валидации HTTP-роутера без обращений к моделям.

Живые вызовы tower, RouterAI и локальной службы — в tests/test_live.py.
Здесь провайдер-сторож падает, если валидация пропустила запрос дальше:
это проверка отсутствия вызова, а не подмена ответа.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from onesmcp_gateway import embeddings_redirect
from onesmcp_gateway.embeddings_redirect import (
    DEFAULT_TARGET,
    PASS_HEADER,
    EmbeddingsRedirect,
    _EmbeddingHTTPServer,
    parse_target,
    read_embeddings_port,
)
from onesmcp_gateway.providers import ChainProvider, build_provider
from onesmcp_gateway.routerai import ProviderError
from onesmcp_gateway.routerai_mcp import RouterAIMCPConfig, RouterAIMCPProxy

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _NativeStubHandler(BaseHTTPRequestHandler):
    """Заменитель родной службы: эхом отдаёт метод, путь и тело запроса."""

    def _echo(self, body: dict) -> None:
        payload = json.dumps(
            {"method": self.command, "path": self.path, "body": body,
             "pass_header": self.headers.get("X-Gateway-Passthrough")}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        self._echo(json.loads(raw.decode("utf-8")) if raw else {})

    def do_GET(self) -> None:
        self._echo({})

    def log_message(self, fmt: str, *args: object) -> None:
        return


def _raw_request(
    port: int, path: str, payload: dict | None, headers: dict[str, str] | None = None
) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=headers or {},
        method="POST" if data is not None else "GET",
    )
    try:
        with OPENER.open(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class NoCallProvider:
    """Сторож: любой вызов модели — ошибка теста."""

    name = "no-call"

    class Config:
        timeout = 5.0

    def __init__(self) -> None:
        self.config = self.Config()

    def embeddings(self, texts: list[str]) -> list[list[float]]:
        raise AssertionError("embeddings не должен вызываться")

    def hybrid(
        self, texts: list[str], batch_size: int, bulk: bool
    ) -> list[dict[str, Any]]:
        raise AssertionError("hybrid не должен вызываться")

    def rerank(
        self, groups: list[tuple[str, list[tuple[Any, str]]]]
    ) -> list[dict[str, float]]:
        raise AssertionError("rerank не должен вызываться")

    def stats(self) -> dict[str, Any]:
        return {"provider": self.name}

    def status(self) -> dict[str, Any]:
        return {"provider": self.name}


def _post(
    port: int, path: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    data = json.dumps(payload or {}).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with OPENER.open(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def test_parse_target():
    assert parse_target(DEFAULT_TARGET) == ("onesmcp-embeddings", 60174)
    assert parse_target("http://tower.local:1234") == ("tower.local", 1234)
    assert parse_target("192.168.1.90:60174") == ("192.168.1.90", 60174)
    assert parse_target("http://localhost") == ("localhost", 80)


def test_read_embeddings_port(tmp_path):
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO settings(key, value) VALUES ('port_embeddings', '58683')"
        )
    assert read_embeddings_port(db) == 58683
    assert read_embeddings_port(tmp_path / "нет.db") is None


def test_non_bool_bulk_rejected_before_provider_call():
    provider = NoCallProvider()
    server = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        with pytest.raises(urllib.error.HTTPError) as info:
            _post(port, "/encode", {"texts": ["abc"], "bulk": "false"})
        assert info.value.code == 400
        body = json.loads(info.value.read().decode("utf-8"))
        assert body["code"] == "bad_request"
        assert server.provider_calls == 0
        assert server.errors == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_bad_request_is_reported():
    provider = NoCallProvider()
    server = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        with pytest.raises(urllib.error.HTTPError) as info:
            _post(port, "/encode", {"texts": "не список"})
        assert info.value.code == 400
        body = json.loads(info.value.read().decode("utf-8"))
        assert body["code"] == "bad_request"
        assert server.provider_calls == 0
        assert server.errors == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_rerank_candidate_key_must_be_string():
    """Числовой ключ кандидата — отказ на приёме, провайдер не вызывается.

    Служба требует tuple[str, str] и на числовом ключе отвечает 400, из-за чего
    цепочка молча уходила за платный RouterAI. Дырка закрыта на приёме роутера.
    """
    provider = NoCallProvider()
    server = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        for payload in (
            {"query": "проверка", "candidates": [[0, "текст"], ["b", "другое"]]},
            {"groups": [{"query": "проверка", "candidates": [["a", "текст"], [1, 2]]}]},
        ):
            with pytest.raises(urllib.error.HTTPError) as info:
                _post(port, "/rerank", payload)
            assert info.value.code == 400
            body = json.loads(info.value.read().decode("utf-8"))
            assert body["code"] == "bad_request"
        assert server.provider_calls == 0
        assert server.errors == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_redirect_status_reads_counters_from_router(tmp_path):
    provider = NoCallProvider()
    router = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    router.note_batch(bulk=True, texts=3)
    redirect = EmbeddingsRedirect(
        tmp_path / "state.db", provider, selection_reason="тест"
    )
    redirect._router = router
    report = redirect.status()
    assert report["busy_with"] == "indexing"
    assert report["bulk_requests"] == 1
    assert report["last_batch_texts"] == 3
    router.finish_batch(bulk=True)
    assert redirect.status()["busy_with"] is None


def _serve(server: _EmbeddingHTTPServer) -> int:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server.server_address[1]


def _stop(server: _EmbeddingHTTPServer) -> None:
    server.shutdown()
    server.server_close()


def test_passthrough_header_bypasses_chain_to_native_service():
    provider = NoCallProvider()  # цепочка не должна дёргаться вовсе
    stub = ThreadingHTTPServer(("127.0.0.1", 0), _NativeStubHandler)
    stub_thread = threading.Thread(target=stub.serve_forever, daemon=True)
    stub_thread.start()
    stub_port = stub.server_address[1]

    server = _EmbeddingHTTPServer(  # type: ignore[arg-type]
        ("127.0.0.1", 0), provider, lambda: stub_port
    )
    port = _serve(server)
    try:
        status, body = _raw_request(
            port, "/encode", {"texts": ["проброс"]}, {PASS_HEADER: "1"}
        )
        assert status == 200
        assert body["method"] == "POST" and body["path"] == "/encode"
        assert body["body"] == {"texts": ["проброс"]}
        # маркер проброса — внутреннее дело гейтвея, родной службе он не нужен
        assert body["pass_header"] is None
        assert server.passthrough_requests == 1
        assert server.provider_calls == 0

        status, body = _raw_request(port, "/stats", None, {PASS_HEADER: "1"})
        assert status == 200
        assert body["method"] == "GET" and body["path"] == "/stats"
        assert server.passthrough_requests == 2
    finally:
        _stop(server)
        stub.shutdown()
        stub.server_close()


def test_passthrough_retries_once_to_wake_native_service(monkeypatch):
    monkeypatch.setattr(embeddings_redirect, "PASSTHROUGH_WAKE_RETRY", 0.3)
    provider = NoCallProvider()
    late = ThreadingHTTPServer(("127.0.0.1", 0), _NativeStubHandler)
    # порт известен заранее, слушатель появится только после первой попытки —
    # так супервизор десктопа поднимает родную службу по обращению
    port_to_try = late.server_address[1]
    server = _EmbeddingHTTPServer(  # type: ignore[arg-type]
        ("127.0.0.1", 0), provider, lambda: port_to_try
    )
    port = _serve(server)
    timer = threading.Timer(0.15, late.serve_forever)
    timer.daemon = True
    timer.start()
    try:
        status, body = _raw_request(
            port, "/encode", {"texts": ["разбудить"]}, {PASS_HEADER: "1"}
        )
        assert status == 200
        assert body["body"] == {"texts": ["разбудить"]}
        assert server.passthrough_requests == 1
    finally:
        _stop(server)
        late.shutdown()
        late.server_close()


def test_passthrough_without_listener_reports_502(monkeypatch):
    monkeypatch.setattr(embeddings_redirect, "PASSTHROUGH_WAKE_RETRY", 0.05)
    provider = NoCallProvider()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]
    server = _EmbeddingHTTPServer(  # type: ignore[arg-type]
        ("127.0.0.1", 0), provider, lambda: dead_port
    )
    port = _serve(server)
    try:
        status, body = _raw_request(
            port, "/encode", {"texts": ["в никуда"]}, {PASS_HEADER: "1"}
        )
        assert status == 502
        assert body["code"] == "upstream_unreachable"
        assert server.passthrough_requests == 0
    finally:
        _stop(server)


def test_passthrough_without_known_port_reports_503():
    provider = NoCallProvider()
    server = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    port = _serve(server)
    try:
        status, body = _raw_request(
            port, "/encode", {"texts": ["нет порта"]}, {PASS_HEADER: "1"}
        )
        assert status == 503
        assert body["code"] == "upstream_unknown"
    finally:
        _stop(server)


def test_build_provider_builds_tower_router_local_chain(monkeypatch):
    monkeypatch.setenv("ONESMCP_EMBEDDINGS_TARGET", "http://tower.local:60174")
    monkeypatch.setenv("ROUTERAI_API_KEY", "dummy")
    provider, reason = build_provider(state_db=None)
    assert isinstance(provider, ChainProvider)
    assert provider.tower.config.base_url == "http://tower.local:60174"
    assert provider.router.config.configured
    assert provider.local.port_provider is None
    assert reason.startswith("tower → RouterAI → локальная служба")


def test_build_provider_without_router_key_skips_router(monkeypatch):
    monkeypatch.delenv("ONESMCP_EMBEDDINGS_TARGET", raising=False)
    monkeypatch.delenv("ROUTERAI_API_KEY", raising=False)
    provider, reason = build_provider(state_db=None)
    assert isinstance(provider, ChainProvider)
    assert not provider.router.config.configured
    assert "без ключа" in reason


def test_routerai_mcp_rejects_paid_tools_without_calling():
    proxy = RouterAIMCPProxy(
        RouterAIMCPConfig(url="https://example.invalid/mcp", token="тестовый")
    )

    async def scenario() -> None:
        for name in ("send_message", "generate_image"):
            with pytest.raises(ProviderError) as info:
                await proxy.call(name, {})
            assert info.value.code == "tool_not_allowed"

    asyncio.run(scenario())
    assert proxy.calls == 0
