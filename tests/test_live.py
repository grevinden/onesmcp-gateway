"""Живые проверки: настоящие tower, RouterAI и локальная служба.

Никаких подменённых ответов: каждый тест делает реальный вызов или
пропускается, если служба или ключ физически недоступны.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from onesmcp_gateway.embeddings_redirect import read_embeddings_port
from onesmcp_gateway.providers import (
    ChainProvider,
    LocalConfig,
    LocalEmbeddingsProvider,
    build_provider,
)
from onesmcp_gateway.routerai import RouterAIConfig, RouterAIProvider
from onesmcp_gateway.routerai_mcp import RouterAIMCPProxy

pytestmark = pytest.mark.live

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
STATE_DB = Path.home() / "AppData/Roaming/ru.onesmcp.desktop/state.db"
GATEWAY = "http://127.0.0.1:60180"


def _post(port: int, path: str, payload: dict) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with OPENER.open(request, timeout=120) as response:
        return json.loads(response.read().decode("utf-8"))


def _health() -> dict:
    try:
        with OPENER.open(f"{GATEWAY}/health", timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"gateway недоступен: {exc!r}")


def _local_port() -> int:
    port = read_embeddings_port(STATE_DB)
    if port is None:
        pytest.skip("port_embeddings не найден в state.db")
    return port


def _local_provider() -> LocalEmbeddingsProvider:
    port = _local_port()
    return LocalEmbeddingsProvider(
        LocalConfig(base_url="", timeout=120),
        port_provider=lambda: port,
        name="local",
    )


def _tower_provider() -> LocalEmbeddingsProvider:
    provider = LocalEmbeddingsProvider(LocalConfig.from_env(), name="tower")
    ok, error = provider.reachable()
    if not ok:
        pytest.skip(f"tower недоступен: {error}")
    return provider


def _router_provider() -> RouterAIProvider:
    provider = RouterAIProvider(RouterAIConfig.from_env())
    if not provider.config.configured:
        pytest.skip("ROUTERAI_API_KEY не задан")
    return provider


def test_live_local_service_encode_hybrid_rerank():
    provider = _local_provider()

    dense = provider.embeddings(["проверка локальной службы"])
    assert len(dense) == 1
    assert len(dense[0]) == 1024

    hybrid = provider.hybrid(["проверка локальной службы"], 8, False)
    assert len(hybrid[0]["dense"]) == 1024
    assert hybrid[0]["sparse_indices"]
    assert len(hybrid[0]["sparse_indices"]) == len(hybrid[0]["sparse_values"])

    scores = provider.rerank(
        [("проверка", [("a", "проверка локальной службы"), ("b", "другое")])]
    )
    assert len(scores) == 1
    assert set(scores[0]) == {"a", "b"}


def test_live_tower_service_hybrid_rerank():
    provider = _tower_provider()

    hybrid = provider.hybrid(["проверка tower"], 8, False)
    assert len(hybrid[0]["dense"]) == 1024
    assert hybrid[0]["sparse_indices"]

    scores = provider.rerank(
        [("проверка", [("a", "проверка tower"), ("b", "другое")])]
    )
    assert len(scores) == 1
    assert set(scores[0]) == {"a", "b"}


def test_live_routerai_embeddings_and_rerank():
    provider = _router_provider()

    dense = provider.embeddings(["проверка RouterAI"])
    assert len(dense) == 1
    assert len(dense[0]) == 1024

    scores = provider.rerank(
        [("проверка", [("a", "проверка RouterAI"), ("b", "другое")])]
    )
    assert len(scores) == 1
    assert set(scores[0]) == {"a", "b"}


def test_live_chain_uses_real_tiers():
    if (
        not RouterAIConfig.from_env().configured
        and read_embeddings_port(STATE_DB) is None
    ):
        pytest.skip("нет ни RouterAI, ни локальной службы")
    chain, reason = build_provider(state_db=STATE_DB)
    assert isinstance(chain, ChainProvider)
    assert "tower" in reason and "RouterAI" in reason

    dense = chain.embeddings(["проверка цепочки"])
    assert len(dense[0]) == 1024

    hybrid = chain.hybrid(["проверка цепочки"], 8, False)
    assert len(hybrid[0]["dense"]) == 1024
    assert hybrid[0]["sparse_indices"]

    scores = chain.rerank(
        [("проверка", [("a", "проверка цепочки"), ("b", "другое")])]
    )
    assert len(scores) == 1

    # башня считает гибридный вызов одним звеном, связка RouterAI+локальная —
    # двумя; при отказе sparse возможен дополнительный заход локальным гибридом,
    # поэтому честный диапазон 3..6, а не точное число
    assert 3 <= sum(chain.by_tier.values()) <= 6
    assert any(chain.by_tier.values())


def test_live_chain_falls_back_when_tower_is_down():
    chain, _ = build_provider(target="http://127.0.0.1:1", state_db=STATE_DB)
    if (
        not chain.router.config.configured
        and read_embeddings_port(STATE_DB) is None
    ):
        pytest.skip("нет ни RouterAI, ни локальной службы")

    dense = chain.embeddings(["проверка фолбэка tower"])
    assert len(dense[0]) == 1024
    assert chain.by_tier["tower"] == 0
    assert chain.by_tier["routerai"] + chain.by_tier["local"] == 1
    assert chain.last_fallback is not None
    assert chain.last_fallback.startswith("tower:")


def test_live_chain_falls_back_to_local_when_routerai_rejects_key():
    if read_embeddings_port(STATE_DB) is None:
        pytest.skip("локальная служба недоступна")
    chain, _ = build_provider(
        target="http://127.0.0.1:1",
        api_key="invalid-key",
        state_db=STATE_DB,
    )

    dense = chain.embeddings(["проверка фолбэка RouterAI"])
    assert len(dense[0]) == 1024

    hybrid = chain.hybrid(["проверка фолбэка RouterAI"], 8, False)
    assert hybrid[0]["sparse_indices"]
    assert chain.by_tier["local"] == 2
    assert chain.fallbacks >= 2


class _TowerErrorHandler(BaseHTTPRequestHandler):
    """Настоящий HTTP-сервер: /stats отвечает, расчёт — ошибкой 500."""

    def do_GET(self) -> None:
        self._send(200, {"model_loaded": True, "reranker_loaded": True})

    def do_POST(self) -> None:
        self._send(500, {"error": "tower internal error"})

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def test_live_chain_falls_through_tower_http_error():
    """tower жив по /stats, но расчёт отдаёт 500 — запрос идёт дальше.

    Подменён только отказ: успешный ответ приходит от настоящей службы tower,
    которая здесь играет роль последнего звена.
    """
    real = _tower_provider()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TowerErrorHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        bad_tower = LocalEmbeddingsProvider(
            LocalConfig(
                base_url=f"http://127.0.0.1:{server.server_port}",
                timeout=5.0,
            ),
            name="tower",
        )
        chain = ChainProvider(
            tower=bad_tower,
            router=RouterAIProvider(RouterAIConfig(api_key="")),
            local=real,
        )

        dense = chain.embeddings(["проверка отказа tower"])
        assert len(dense[0]) == 1024

        hybrid = chain.hybrid(["проверка отказа tower"], 8, False)
        assert len(hybrid[0]["dense"]) == 1024
        assert hybrid[0]["sparse_indices"]

        scores = chain.rerank(
            [("проверка", [("a", "проверка отказа tower"), ("b", "другое")])]
        )
        assert len(scores) == 1
        assert scores[0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert chain.by_tier["tower"] == 0
    assert chain.by_tier["routerai"] == 0
    assert chain.by_tier["local"] == 3
    assert chain.fallbacks >= 3
    assert chain.last_fallback is not None
    assert chain.last_fallback.startswith("tower:")


def test_live_gateway_intercepts_hybrid_and_rerank():
    redirect = _health().get("embeddings_redirect") or {}
    if not redirect.get("active"):
        pytest.skip("перехват не активен")
    port = redirect["port"]
    before = dict(redirect["provider"]["by_tier"])

    hybrid = _post(
        port,
        "/encode_hybrid",
        {"texts": ["проверка перехвата"], "batch_size": 8, "bulk": False},
    )
    assert len(hybrid["vectors"][0]["dense"]) == 1024
    assert hybrid["vectors"][0]["sparse_indices"]

    scores = _post(
        port,
        "/rerank",
        {
            "query": "проверка",
            "candidates": [["a", "проверка перехвата"], ["b", "другое"]],
        },
    )
    assert "scores" in scores

    after = _health()["embeddings_redirect"]["provider"]["by_tier"]
    # hybrid + rerank: минимум 2 вызова (всё на башне), максимум 4 при
    # разбиении dense/sparse по звеньям и заходе локальным гибридом
    assert 2 <= sum(after.values()) - sum(before.values()) <= 4


def test_live_gateway_rejects_non_bool_bulk():
    redirect = _health().get("embeddings_redirect") or {}
    if not redirect.get("active"):
        pytest.skip("перехват не активен")

    with pytest.raises(urllib.error.HTTPError) as info:
        _post(
            redirect["port"],
            "/encode",
            {"texts": ["x"], "bulk": "false"},
        )
    assert info.value.code == 400
    body = json.loads(info.value.read().decode("utf-8"))
    assert body["code"] == "bad_request"


def test_live_routerai_mcp_readonly_call():
    if not os.environ.get("ROUTERAI_MCP_TOKEN", "").strip():
        pytest.skip("ROUTERAI_MCP_TOKEN не задан")
    proxy = RouterAIMCPProxy.from_env()

    async def scenario():
        async with proxy.connect() as session:
            if not session.status()["connected"]:
                pytest.fail(session.error or "MCP не подключён")
            return await session.call("get_balance", {})

    result = asyncio.run(scenario())
    assert result is not None
