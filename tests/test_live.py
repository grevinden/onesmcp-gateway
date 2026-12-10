"""Живые проверки: настоящие tower, RouterAI и локальная служба.

Никаких подменённых ответов: каждый тест делает реальный вызов или
пропускается, если служба или ключ физически недоступны.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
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
from onesmcp_gateway.routerai import (
    ProviderError,
    RouterAIConfig,
    RouterAIProvider,
)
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


def _embeddings_service_online() -> bool:
    """Жива ли настоящая локальная служба (по сведениям супервизора).

    Порт `port_embeddings` перехвачен gateway, поэтому подключение к нему
    отвечает и тогда, когда самой службы нет: перехват уводит запрос в цепочку.
    Судить о локальном звене можно только по статусу службы, а не по порту.
    """
    services = _health().get("services") or {}
    embeddings = services.get("embeddings") or {}
    return bool(embeddings.get("online"))


def _local_provider() -> LocalEmbeddingsProvider:
    port = _local_port()
    if not _embeddings_service_online():
        pytest.skip("локальная служба эмбеддингов не запущена (services.embeddings.online=false)")
    provider = LocalEmbeddingsProvider(
        LocalConfig(base_url="", timeout=120),
        port_provider=lambda: port,
        name="local",
    )
    ok, error = provider.reachable()
    if not ok:
        pytest.skip(f"локальная служба не готова: {error}")
    return provider


def _redirect_or_skip() -> dict:
    redirect = _health().get("embeddings_redirect") or {}
    if not redirect.get("active"):
        pytest.skip("перехват не активен")
    try:
        with socket.create_connection(("127.0.0.1", redirect["port"]), timeout=2):
            pass
    except OSError as exc:
        pytest.skip(f"перехваченный порт не слушается: {exc}")
    return redirect


def _fallback_local_or_none() -> LocalEmbeddingsProvider | None:
    """Живая локальная служба, если она готова; иначе None."""
    if read_embeddings_port(STATE_DB) is None:
        return None
    if not _embeddings_service_online():
        return None
    candidate = LocalEmbeddingsProvider(
        LocalConfig(base_url="", timeout=120),
        port_provider=_local_port,
        name="local",
    )
    ok, _ = candidate.reachable()
    return candidate if ok else None


def _down_local() -> LocalEmbeddingsProvider:
    return LocalEmbeddingsProvider(
        LocalConfig(base_url="http://127.0.0.1:1", timeout=2.0), name="local"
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
    if _fallback_local_or_none() is None:
        pytest.skip("локальная служба не готова")
    # RouterAI намеренно выключен: тест про переход tower → local, а не про
    # состояние чужого баланса. Иначе отказ RouterAI перезаписывает
    # last_fallback и проверка причины «tower:» перестаёт быть честной.
    chain, _ = build_provider(
        target="http://127.0.0.1:1", api_key="", state_db=STATE_DB
    )

    dense = chain.embeddings(["проверка фолбэка tower"])
    assert len(dense[0]) == 1024
    assert chain.by_tier["tower"] == 0
    assert chain.by_tier["routerai"] + chain.by_tier["local"] == 1
    assert chain.last_fallback is not None
    assert chain.last_fallback.startswith("tower:")


def test_live_chain_falls_back_to_local_when_routerai_rejects_key():
    if _fallback_local_or_none() is None:
        pytest.skip("локальная служба не готова")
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
    redirect = _redirect_or_skip()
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


def test_live_gateway_rerank_stays_on_tower():
    """Rerank через перехват считает башня — без молчаливого захода на RouterAI.

    Регрессия на числовые ключи кандидатов: башня отвечала 400, цепочка уходила
    на RouterAI и списывала ключ. На приёме такой запрос теперь 400, а корректный
    не должен давать ни одного отказа и ни одного фолбэка.
    """
    redirect = _redirect_or_skip()
    before = dict(redirect["provider"]["by_tier"])
    before_fallbacks = redirect["provider"]["fallbacks"]
    before_errors = redirect["errors"]

    body = _post(
        redirect["port"],
        "/rerank",
        {
            "query": "проверка звена",
            "candidates": [["a", "проверка звена"], ["b", "другое"]],
        },
    )
    assert body["available"] is True
    assert set(body["scores"]) == {"a", "b"}

    health = _health()["embeddings_redirect"]
    after = dict(health["provider"]["by_tier"])
    assert after["tower"] - before["tower"] >= 1
    assert after["routerai"] == before["routerai"]
    assert health["provider"]["fallbacks"] == before_fallbacks
    assert health["errors"] == before_errors

    with pytest.raises(urllib.error.HTTPError) as info:
        _post(
            redirect["port"],
            "/rerank",
            {"query": "проверка звена", "candidates": [[0, "текст"]]},
        )
    assert info.value.code == 400
    assert json.loads(info.value.read().decode("utf-8"))["code"] == "bad_request"
    after = _health()["embeddings_redirect"]["provider"]["by_tier"]
    assert after["routerai"] == before["routerai"]


def test_live_gateway_rejects_non_bool_bulk():
    redirect = _redirect_or_skip()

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


def test_live_gateway_surface_readable_for_agent():
    """Живая MCP-поверхность гейтвея: инструкции есть, каталог без шума."""
    _health()
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def scenario():
        async with (
            streamable_http_client(f"{GATEWAY}/mcp") as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            init = await session.initialize()
            return init.instructions or "", (await session.list_tools()).tools

    try:
        instructions, tools = asyncio.run(scenario())
    except (ConnectionError, OSError) as exc:
        pytest.skip(f"гейтвей не отвечает: {exc}")

    assert len(instructions) > 100
    assert "list_bases" in instructions
    proxies = [t for t in tools if "__" in t.name and not t.name.startswith("routerai__")]
    assert len(proxies) >= 50, f"каталог служб пуст: {len(tools)}"
    for tool in proxies:
        assert "(порт" not in (tool.description or ""), tool.name
        prop = (tool.input_schema or {}).get("properties", {}).get("base")
        assert prop is not None, tool.name
        assert "enum" not in prop, tool.name


def test_live_list_bases_compact():
    """Ответ list_bases живого гейтвея: без портов и путей, единицы КБ."""
    _health()
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def scenario():
        async with (
            streamable_http_client(f"{GATEWAY}/mcp") as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            return await session.call_tool("list_bases", {})

    try:
        result = asyncio.run(scenario())
    except (ConnectionError, OSError) as exc:
        pytest.skip(f"гейтвей не отвечает: {exc}")

    assert not result.is_error
    text = result.content[0].text
    report = json.loads(text)
    assert report["active_base"]
    assert "port" not in text and "state_db" not in text
    assert len(text) < 4000, f"отчёт разросся: {len(text)} символов"
    assert any(b["services"] for b in report["bases"])


class _TowerWarmingHandler(BaseHTTPRequestHandler):
    """Настоящий HTTP-сервер: порт жив, но модель ещё поднимается."""

    def do_GET(self) -> None:
        self._send(200, {"model_loaded": False, "busy_with": "warming_up"})

    def do_POST(self) -> None:
        self.server.posts += 1  # type: ignore[attr-defined]
        self._send(500, {"error": "расчёт не должен вызываться"})

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


class _TowerBusyHandler(BaseHTTPRequestHandler):
    """Настоящий HTTP-сервер: расчёт отклоняется 503 с кодом занятости."""

    def do_GET(self) -> None:
        self._send(200, {"model_loaded": True, "busy_with": None})

    def do_POST(self) -> None:
        self.server.posts += 1  # type: ignore[attr-defined]
        self._send(
            503,
            {"error": "идёт индексация", "code": "indexing"},
            {"Retry-After": "1"},
        )

    def _send(
        self, status: int, payload: dict, headers: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def test_live_service_busy_error_carries_code_and_retry_after():
    """Отказ занятости доносит код и Retry-After до цепочки, а не только текст."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TowerBusyHandler)
    server.posts = 0  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        provider = LocalEmbeddingsProvider(
            LocalConfig(
                base_url=f"http://127.0.0.1:{server.server_port}",
                timeout=5.0,
            ),
            name="tower",
        )
        with pytest.raises(ProviderError) as info:
            provider.embeddings(["проверка занятости"])
        assert info.value.code == "indexing"
        assert info.value.status == 503
        assert info.value.retry_after == 1.0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_live_chain_skips_tower_until_model_loaded():
    """Отвечающий /stats без model_loaded — не готовое звено: tower не зовут."""
    local = _fallback_local_or_none()
    if local is None:
        pytest.skip("локальная служба не готова")
    # Как и в тесте выше: RouterAI выключен, чтобы last_fallback описывал
    # именно пропуск башни, а не посторонний отказ платного звена.
    router = RouterAIProvider(RouterAIConfig(api_key=""))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TowerWarmingHandler)
    server.posts = 0  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        warming = LocalEmbeddingsProvider(
            LocalConfig(
                base_url=f"http://127.0.0.1:{server.server_port}",
                timeout=5.0,
            ),
            name="tower",
        )
        chain = ChainProvider(
            tower=warming,
            router=router,
            local=local or _down_local(),
        )

        dense = chain.embeddings(["проверка прогрева tower"])
        assert len(dense[0]) == 1024
        assert server.posts == 0  # type: ignore[attr-defined]
        assert chain.by_tier["tower"] == 0
        assert chain.by_tier["routerai"] + chain.by_tier["local"] == 1
        assert chain.last_fallback is not None
        assert "не готова" in chain.last_fallback
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_live_chain_waits_out_busy_tier_then_falls_through():
    """503 занятости — не отказ: цепочка ждёт и повторяет, затем идёт дальше."""
    local = _fallback_local_or_none()
    if local is None:
        pytest.skip("локальная служба не готова")
    # RouterAI выключен: busy_retries и счётчик постов башни доказывают
    # переждание сами по себе, без зависимости от чужого баланса.
    router = RouterAIProvider(RouterAIConfig(api_key=""))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TowerBusyHandler)
    server.posts = 0  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        busy = LocalEmbeddingsProvider(
            LocalConfig(
                base_url=f"http://127.0.0.1:{server.server_port}",
                timeout=5.0,
            ),
            name="tower",
        )
        chain = ChainProvider(
            tower=busy,
            router=router,
            local=local or _down_local(),
            retry_deadline=0.4,
        )

        started = time.monotonic()
        dense = chain.embeddings(["проверка занятости tower"])
        elapsed = time.monotonic() - started

        assert len(dense[0]) == 1024
        assert chain.by_tier["tower"] == 0
        assert chain.by_tier["routerai"] + chain.by_tier["local"] == 1
        assert chain.busy_retries >= 1
        assert server.posts >= 2  # type: ignore[attr-defined]
        assert elapsed >= 0.35
        assert chain.last_fallback is not None
        assert chain.last_fallback.startswith("tower:")
        assert "indexing" in chain.last_fallback
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_live_chain_stats_report_real_state():
    """`/stats` цепочки повторяет состояние звена, а не выдумывает готовность."""
    down_tower = LocalEmbeddingsProvider(
        LocalConfig(base_url="http://127.0.0.1:1", timeout=2.0), name="tower"
    )
    down_local = LocalEmbeddingsProvider(
        LocalConfig(base_url="http://127.0.0.1:1", timeout=2.0), name="local"
    )
    dead = ChainProvider(
        tower=down_tower,
        router=RouterAIProvider(RouterAIConfig(api_key="")),
        local=down_local,
    )
    stats = dead.stats()
    assert stats["tier"] == "local"
    assert stats["model_loaded"] is False
    assert stats["device"] == "cpu"
    assert stats["active_device"] == "cpu"

    # Активное звено RouterAI — удалённый расчёт, а не выдуманная видеокарта.
    routed = ChainProvider(
        tower=down_tower,
        router=RouterAIProvider(RouterAIConfig(api_key="routerai-key")),
        local=down_local,
    )
    stats = routed.stats()
    assert stats["tier"] == "routerai"
    assert stats["active_device"] == "remote"
    # Срок пачки — по худшему звену: локальная служба может быть на CPU.
    assert stats["device"] == "cpu"

    if read_embeddings_port(STATE_DB) is None:
        return
    local = _fallback_local_or_none()
    if local is None:
        return
    truth = local.stats()
    chain = ChainProvider(
        tower=down_tower,
        router=RouterAIProvider(RouterAIConfig(api_key="")),
        local=local,
    )
    stats = chain.stats()
    assert stats["tier"] == "local"
    assert stats["model_loaded"] == truth["model_loaded"]
    assert stats["active_device"] == truth["device"]
    # device — худший случай для срока пачки: локальный CPU остаётся звеном.
    assert stats["device"] == "cpu"
    assert stats["busy_with"] == truth["busy_with"]

