"""Проверки HTTP-роутера эмбеддингов, не требующие WinDivert и прав администратора."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from onesmcp_gateway.embeddings_redirect import (
    DEFAULT_TARGET,
    EmbeddingsRedirect,
    _EmbeddingHTTPServer,
    parse_target,
    read_embeddings_port,
)
from onesmcp_gateway.providers import LocalEmbeddingsProvider, build_provider
from onesmcp_gateway.routerai import (
    ProviderError,
    RouterAIConfig,
    RouterAIProvider,
)
from onesmcp_gateway.routerai_mcp import RouterAIMCPConfig, RouterAIMCPProxy

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class FakeConfig:
    def __init__(self, sparse_mode: str = "off") -> None:
        self.sparse_mode = sparse_mode
        self.timeout = 5.0


class FakeProvider:
    name = "routerai"

    def __init__(self, sparse_mode: str = "off") -> None:
        self.config = FakeConfig(sparse_mode)
        self.dense_calls: list[list[str]] = []
        self.rerank_calls: list[list[tuple[str, list[tuple[Any, str]]]]] = []

    def embeddings(self, texts: list[str]) -> list[list[float]]:
        self.dense_calls.append(texts)
        return [[float(len(text)), 1.0] for text in texts]

    def rerank(
        self, groups: list[tuple[str, list[tuple[Any, str]]]]
    ) -> list[dict[str, float]]:
        self.rerank_calls.append(groups)
        return [{str(candidate[0]): 0.5 for candidate in group[1]} for group in groups]

    def stats(self) -> dict[str, Any]:
        return {"provider": self.name, "model_loaded": True, "device": "cuda"}

    def status(self) -> dict[str, Any]:
        return {"provider": self.name}


def _post(port: int, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(payload or {}).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with OPENER.open(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def _get(port: int, path: str) -> dict[str, Any]:
    with OPENER.open(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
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


def test_router_encode_hybrid_rerank_and_stats():
    provider = FakeProvider()
    server = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]

        assert _post(port, "/encode", {"texts": ["abc", "de"]}) == {
            "vectors": [[3.0, 1.0], [2.0, 1.0]]
        }
        assert provider.dense_calls == [["abc", "de"]]

        hybrid = _post(port, "/encode_hybrid", {"texts": ["abc"], "bulk": False})
        assert hybrid["vectors"] == [
            {
                "dense": [3.0, 1.0],
                "sparse_indices": [],
                "sparse_values": [],
            }
        ]

        groups = [
            {
                "query": "поиск",
                "candidates": [["id-1", "текст один"], [2, "текст два"]],
            }
        ]
        assert _post(port, "/rerank", {"groups": groups}) == {
            "scores": [{"id-1": 0.5, "2": 0.5}],
            "available": True,
        }
        single = _post(
            port, "/rerank", {"query": "q", "candidates": [["a", "doc"]]}
        )
        assert single == {"scores": {"a": 0.5}, "available": True}

        stats = _get(port, "/stats")
        assert stats["device"] == "cuda"
        assert stats["busy_with"] is None
        assert _get(port, "/health")["model_loaded"] is True
        assert server.requests == 4  # POST учитываются; GET /stats и /health — нет
        assert server.bulk_requests == 1  # /encode без bulk считается пачкой
        assert server.search_requests == 3  # гибридный запрос + две переоценки
        assert server.last_request_at is not None
        assert server.errors == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_encode_bulk_flag_selects_search_counter():
    provider = FakeProvider()
    server = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        _post(port, "/encode", {"texts": ["abc"], "bulk": False})
        assert server.bulk_requests == 0
        assert server.search_requests == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_non_bool_bulk_rejected_like_original_service():
    provider = FakeProvider()
    server = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        try:
            _post(port, "/encode", {"texts": ["abc"], "bulk": "false"})
        except urllib.error.HTTPError as exc:
            body = json.loads(exc.read().decode("utf-8"))
            assert exc.code == 400
            assert body["code"] == "bad_request"
        else:
            raise AssertionError("не-булев bulk обязан отвергаться, как в parse_encode")
        assert server.bulk_requests == 0
        assert server.search_requests == 0
        assert server.errors == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_busy_with_shows_active_indexing_batch():
    class SlowProvider(FakeProvider):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def embeddings(self, texts: list[str]) -> list[list[float]]:
            self.entered.set()
            assert self.release.wait(5)
            return super().embeddings(texts)

    provider = SlowProvider()
    server = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        worker = threading.Thread(
            target=lambda: _post(port, "/encode_hybrid", {"texts": ["abc"], "bulk": True}),
            daemon=True,
        )
        worker.start()
        assert provider.entered.wait(5)

        assert _get(port, "/stats")["busy_with"] == "indexing"
        assert server.busy_with() == "indexing"
        assert server.bulk_requests == 1
        assert server.last_batch_texts == 1

        provider.release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert _get(port, "/stats")["busy_with"] is None
        assert server.busy_with() is None
    finally:
        provider.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_redirect_status_reads_counters_from_router(tmp_path):
    provider = FakeProvider()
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


def test_bad_request_is_reported():
    provider = FakeProvider()
    server = _EmbeddingHTTPServer(("127.0.0.1", 0), provider, lambda: None)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        try:
            _post(port, "/encode", {"texts": "не список"})
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            assert json.loads(exc.read().decode("utf-8"))["code"] == "bad_request"
        else:
            raise AssertionError("ожидался HTTP 400")
        assert server.errors == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_local_sparse_mode():
    class SparseHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps(
                {
                    "vectors": [
                        {"sparse_indices": [7, 9], "sparse_values": [0.25, 0.75]}
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    sparse_server = ThreadingHTTPServer(("127.0.0.1", 0), SparseHandler)
    thread = threading.Thread(target=sparse_server.serve_forever, daemon=True)
    thread.start()

    provider = FakeProvider(sparse_mode="local")
    server = _EmbeddingHTTPServer(  # type: ignore[arg-type]
        ("127.0.0.1", 0),
        provider,
        lambda: sparse_server.server_address[1],
    )
    router_thread = threading.Thread(target=server.serve_forever, daemon=True)
    router_thread.start()
    try:
        result = _post(
            server.server_address[1],
            "/encode_hybrid",
            {"texts": ["abc"], "batch_size": 8, "bulk": False},
        )
        assert result["vectors"][0]["sparse_indices"] == [7, 9]
        assert result["vectors"][0]["sparse_values"] == [0.25, 0.75]
    finally:
        server.shutdown()
        server.server_close()
        sparse_server.shutdown()
        sparse_server.server_close()
        router_thread.join(timeout=5)
        thread.join(timeout=5)


class FakeSession:
    def __init__(self) -> None:
        self.called: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        self.called.append((name, arguments))
        return f"ok:{name}"


def test_routerai_mcp_allows_only_readonly_tools():
    proxy = RouterAIMCPProxy(
        RouterAIMCPConfig(url="https://example.invalid/mcp", token="секретный-токен")
    )
    session = FakeSession()
    proxy._session = session  # type: ignore[assignment]
    proxy.tools = [
        type("T", (), {"name": "get_balance"})(),
        type("T", (), {"name": "list_models"})(),
    ]  # type: ignore[list-item]
    proxy.blocked = ["send_message", "generate_image"]

    async def scenario() -> None:
        assert await proxy.call("get_balance", {}) == "ok:get_balance"
        try:
            await proxy.call("send_message", {"model": "gpt", "messages": []})
        except ProviderError as exc:
            assert exc.code == "tool_not_allowed"
        else:
            raise AssertionError("платный вызов должен отвергаться")
        try:
            await proxy.call("generate_image", {"prompt": "x"})
        except ProviderError as exc:
            assert exc.code == "tool_not_allowed"
        else:
            raise AssertionError("платный вызов должен отвергаться")
        try:
            await proxy.call("get_statement", {})
        except ProviderError as exc:
            assert exc.code == "tool_not_found"
        else:
            raise AssertionError("неизвестный инструмент должен отвергаться")

    asyncio.run(scenario())
    assert session.called == [("get_balance", {})]
    status = proxy.status()
    assert "секретный-токен" not in json.dumps(status, ensure_ascii=False)
    assert status["blocked_tools"] == ["send_message", "generate_image"]


def test_default_sparse_mode_is_local(monkeypatch):
    monkeypatch.delenv("ONESMCP_SPARSE_MODE", raising=False)
    assert RouterAIConfig.from_env().sparse_mode == "local"
    monkeypatch.setenv("ONESMCP_SPARSE_MODE", "off")
    assert RouterAIConfig.from_env().sparse_mode == "off"


class _LocalProviderHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        body = json.dumps({"model_loaded": True, "device": "cuda"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        if self.path == "/encode_hybrid":
            result = {
                "vectors": [
                    {
                        "dense": [1.0, 2.0],
                        "sparse_indices": [4],
                        "sparse_values": [0.9],
                    }
                    for _ in payload.get("texts", [])
                ]
            }
        elif self.path == "/rerank":
            result = {"scores": [{"a": 0.8}], "available": True}
        else:
            result = {"vectors": [[1.0, 2.0]]}
        body = json.dumps(result).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _local_provider_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalProviderHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_local_provider_hybrid_and_rerank():
    server, thread = _local_provider_server()
    try:
        provider = LocalEmbeddingsProvider(
            type("C", (), {
                "base_url": f"http://127.0.0.1:{server.server_address[1]}",
                "timeout": 5.0,
                "probe_timeout": 5.0,
                "configured": True,
            })()  # type: ignore[arg-type]
        )
        ok, error = provider.reachable()
        assert ok and error is None
        vectors = provider.hybrid(["текст"], 8, False)
        assert vectors[0]["sparse_indices"] == [4]
        groups = [("запрос", [("a", "документ")])]
        assert provider.rerank(groups) == [{"a": 0.8}]
        assert provider.name == "local"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_build_provider_prefers_explicit_local_target(monkeypatch):
    server, thread = _local_provider_server()
    try:
        target = f"http://127.0.0.1:{server.server_address[1]}"
        monkeypatch.setenv("ONESMCP_EMBEDDINGS_TARGET", target)
        monkeypatch.setenv("ONESMCP_EMBEDDINGS_PROVIDER", "auto")
        monkeypatch.setenv("ROUTERAI_API_KEY", "dummy")
        provider, reason = build_provider()
        assert isinstance(provider, LocalEmbeddingsProvider)
        assert "локальный сервер доступен" in reason
        assert provider.config.base_url == target
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_build_provider_uses_routerai_without_local_server(monkeypatch):
    monkeypatch.delenv("ONESMCP_EMBEDDINGS_TARGET", raising=False)
    monkeypatch.setenv("ONESMCP_EMBEDDINGS_PROVIDER", "auto")
    monkeypatch.setenv("ROUTERAI_API_KEY", "dummy")
    monkeypatch.setattr(
        LocalEmbeddingsProvider, "reachable", lambda self: (False, "offline")
    )
    provider, reason = build_provider()
    assert isinstance(provider, RouterAIProvider)
    assert "ROUTERAI_API_KEY" in reason
