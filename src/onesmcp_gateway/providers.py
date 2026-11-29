"""Цепочка расчёта эмбеддингов: tower → RouterAI → локальная служба.

Порядок продиктован ценой: сначала бесплатная машина-помощник (tower),
затем платный RouterAI, последней — медленная локальная служба на этой
машине. Доступность проверяется в каждом запросе: звено, которое не
ответило, пропускается, и запрос считает следующее. Локальная служба —
последнее звено и источник sparse-весов (BM25): без неё гибридный поиск
не отдаётся, молчаливой деградации до плотного вектора нет.

MCP-прокси RouterAI работает отдельно и на эту цепочку не влияет.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .embeddings_redirect import DEFAULT_TARGET, read_embeddings_port
from .routerai import ProviderError, RouterAIConfig, RouterAIProvider

logger = logging.getLogger(__name__)

LOCAL_TIMEOUT = 3600.0  # гибридный расчёт на CPU может идти долго
PROBE_TIMEOUT = 3.0
TOWER_RECHECK_SECONDS = 5.0


@dataclass(frozen=True)
class LocalConfig:
    base_url: str = DEFAULT_TARGET
    timeout: float = LOCAL_TIMEOUT
    probe_timeout: float = PROBE_TIMEOUT

    @classmethod
    def from_env(cls, target: str | None = None) -> LocalConfig:
        base = (target or os.environ.get("ONESMCP_EMBEDDINGS_TARGET", "")).strip()
        return cls(
            base_url=(base or DEFAULT_TARGET).rstrip("/"),
            timeout=float(
                os.environ.get("ONESMCP_EMBEDDINGS_TIMEOUT", str(LOCAL_TIMEOUT))
            ),
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url)


class LocalEmbeddingsProvider:
    """Служба эмбеддингов: машина-помощник (tower) или локальная служба."""

    name = "local"

    def __init__(
        self,
        config: LocalConfig,
        *,
        port_provider: Callable[[], int | None] | None = None,
        name: str = "local",
    ) -> None:
        self.config = config
        self.port_provider = port_provider
        self.name = name
        self.requests = 0
        self.errors = 0
        self.last_error: str | None = None

    def _url(self, path: str) -> str:
        if self.port_provider is not None:
            port = self.port_provider()
            if port is None:
                raise ProviderError(
                    "локальная служба эмбеддингов недоступна",
                    code="local_embeddings_unavailable",
                )
            return f"http://127.0.0.1:{port}{path}"
        return self.config.base_url + path

    def _post(
        self, path: str, payload: dict[str, Any], timeout: float | None = None
    ) -> Any:
        request = urllib.request.Request(
            self._url(path),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        self.requests += 1
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.config.timeout
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            self.last_error = repr(exc)
            raise ProviderError(f"служба эмбеддингов {path}: {exc!r}") from None

    def _get(self, path: str, timeout: float | None = None) -> Any:
        request = urllib.request.Request(self._url(path), method="GET")
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.config.timeout
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"служба эмбеддингов {path}: {exc!r}") from None

    def reachable(self) -> tuple[bool, str | None]:
        """Короткая проверка: жива ли служба."""
        try:
            self._get("/stats", self.config.probe_timeout)
        except ProviderError as exc:
            return False, str(exc)
        return True, None

    def embeddings(self, texts: Iterable[str]) -> list[list[float]]:
        items = list(texts)
        if not items:
            return []
        result = self._post("/encode", {"texts": items})
        vectors = result.get("vectors") if isinstance(result, dict) else None
        if not isinstance(vectors, list) or len(vectors) != len(items):
            raise ProviderError("служба вернула неверное число векторов")
        return vectors  # type: ignore[no-any-return]

    def hybrid(
        self, texts: list[str], batch_size: int, bulk: bool
    ) -> list[dict[str, Any]]:
        """Точные dense+sparse от службы, без дополнительных запросов."""
        result = self._post(
            "/encode_hybrid",
            {"texts": texts, "batch_size": batch_size, "bulk": bulk},
        )
        vectors = result.get("vectors") if isinstance(result, dict) else None
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise ProviderError("служба вернула неверное число гибридных векторов")
        return vectors  # type: ignore[no-any-return]

    def hybrid_sparse(
        self, texts: list[str], batch_size: int, bulk: bool
    ) -> list[tuple[list[int], list[float]]]:
        """Только sparse-веса: BM25 берётся у службы, умеющей bge-m3."""
        result = self._post(
            "/encode_hybrid",
            {"texts": texts, "batch_size": batch_size, "bulk": bulk},
        )
        vectors = result.get("vectors") if isinstance(result, dict) else None
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise ProviderError("служба вернула неверное число sparse-векторов")
        sparse: list[tuple[list[int], list[float]]] = []
        for vector in vectors:
            if not isinstance(vector, dict):
                raise ProviderError("служба вернула не объект вектора")
            sparse.append(
                (vector.get("sparse_indices") or [], vector.get("sparse_values") or [])
            )
        return sparse

    def rerank(
        self, groups: list[tuple[str, list[tuple[Any, str]]]]
    ) -> list[dict[str, float]]:
        if not groups:
            return []
        payload = {
            "groups": [
                {"query": query, "candidates": [[key, text] for key, text in candidates]}
                for query, candidates in groups
            ]
        }
        result = self._post("/rerank", payload)
        scores = result.get("scores") if isinstance(result, dict) else None
        if not isinstance(scores, list) or len(scores) != len(groups):
            raise ProviderError("служба вернула неверное число оценок rerank")
        return scores  # type: ignore[no-any-return]

    def stats(self) -> dict[str, Any]:
        try:
            return self._get("/stats")
        except ProviderError:
            return {
                "provider": self.name,
                "model_loaded": False,
                "device": "cpu",
                "model_name": "local",
                "base_url": self.config.base_url,
            }

    def status(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "base_url": self.config.base_url,
            "dynamic_port": self.port_provider is not None,
            "requests": self.requests,
            "errors": self.errors,
            "last_error": self.last_error,
        }


@dataclass(frozen=True)
class ChainConfig:
    timeout: float = LOCAL_TIMEOUT
    configured: bool = True


class ChainProvider:
    """tower → RouterAI → локальная служба, проверка в каждом запросе."""

    name = "chain"

    def __init__(
        self,
        tower: LocalEmbeddingsProvider,
        router: RouterAIProvider,
        local: LocalEmbeddingsProvider,
    ) -> None:
        self.tower = tower
        self.router = router
        self.local = local
        self.config = ChainConfig()
        self.fallbacks = 0
        self.last_fallback: str | None = None
        self.by_tier: dict[str, int] = {"tower": 0, "routerai": 0, "local": 0}
        self._tower_ok = False
        self._tower_checked = 0.0

    def _tower_ready(self) -> bool:
        now = time.monotonic()
        if now - self._tower_checked < TOWER_RECHECK_SECONDS:
            return self._tower_ok
        self._tower_checked = now
        try:
            self._tower_ok, error = self.tower.reachable()
        except Exception as exc:  # noqa: BLE001
            self._tower_ok, error = False, repr(exc)
        if not self._tower_ok:
            self.last_fallback = f"tower: {error}"
            logger.debug("машина-помощник недоступна: %s", error)
        return self._tower_ok

    def _note(self, tier: str, exc: ProviderError) -> None:
        self.fallbacks += 1
        self.last_fallback = f"{tier}: {exc}"
        logger.warning("звено %s не ответило: %s — пробую следующее", tier, exc)

    def _call(self, tier: str, fn: Callable[..., Any], *args: Any) -> Any:
        try:
            result = fn(*args)
        except Exception as exc:
            if isinstance(exc, ProviderError):
                self._note(tier, exc)
                raise
            error = ProviderError(f"{tier}: {exc!r}")
            self._note(tier, error)
            raise error from exc
        self.by_tier[tier] += 1
        return result

    def embeddings(self, texts: Iterable[str]) -> list[list[float]]:
        items = list(texts)
        if not items:
            return []
        if self._tower_ready():
            try:
                return self._call("tower", self.tower.embeddings, items)
            except ProviderError:
                pass
        if self.router.config.configured:
            try:
                return self._call("routerai", self.router.embeddings, items)
            except ProviderError:
                pass
        return self._call("local", self.local.embeddings, items)

    def hybrid(
        self, texts: list[str], batch_size: int, bulk: bool
    ) -> list[dict[str, Any]]:
        if not texts:
            return []
        if self._tower_ready():
            try:
                return self._call(
                    "tower", self.tower.hybrid, texts, batch_size, bulk
                )
            except ProviderError:
                pass
        if self.router.config.configured:
            try:
                dense = self._call("routerai", self.router.embeddings, texts)
            except ProviderError:
                pass
            else:
                try:
                    sparse = self._call(
                        "local", self.local.hybrid_sparse, texts, batch_size, bulk
                    )
                except ProviderError:
                    # sparse не получился — пробуем локальный полный гибрид.
                    pass
                else:
                    if len(dense) == len(sparse):
                        return [
                            {
                                "dense": vector,
                                "sparse_indices": ids,
                                "sparse_values": values,
                            }
                            for vector, (ids, values) in zip(dense, sparse)
                        ]
                    self._note(
                        "local",
                        ProviderError("разное число dense и sparse векторов"),
                    )
        try:
            return self._call("local", self.local.hybrid, texts, batch_size, bulk)
        except ProviderError as exc:
            # BM25 обязателен: плотный вектор без sparse не отдаём.
            raise ProviderError(
                f"BM25 недоступен: {exc}", code="sparse_unavailable"
            ) from None

    def rerank(
        self, groups: list[tuple[str, list[tuple[Any, str]]]]
    ) -> list[dict[str, float]]:
        if not groups:
            return []
        if self._tower_ready():
            try:
                return self._call("tower", self.tower.rerank, groups)
            except ProviderError:
                pass
        if self.router.config.configured:
            try:
                return self._call("routerai", self.router.rerank, groups)
            except ProviderError:
                pass
        return self._call("local", self.local.rerank, groups)

    def stats(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "model_loaded": True,
            "reranker_loaded": True,
            # Худший случай — локальный процессор: клиент возьмёт часовой
            # бюджет пачки, а не десятиминутный.
            "device": "cpu",
            "model_name": self.router.config.model,
            "busy_with": None,
            "model_error": None,
            "embeddings_busy": None,
        }

    def status(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "order": ["tower", "routerai", "local"],
            "tower": self.tower.status(),
            "routerai": self.router.status(),
            "local": self.local.status(),
            "by_tier": dict(self.by_tier),
            "fallbacks": self.fallbacks,
            "last_fallback": self.last_fallback,
        }


def build_provider(
    target: str | None = None,
    api_key: str | None = None,
    state_db: Path | str | None = None,
) -> tuple[ChainProvider, str]:
    """Собрать цепочку tower → RouterAI → локальная служба."""
    tower = LocalEmbeddingsProvider(LocalConfig.from_env(target), name="tower")
    router = RouterAIProvider(RouterAIConfig.from_env(api_key=api_key))
    port_provider: Callable[[], int | None] | None = None
    if state_db is not None:
        db = Path(state_db)
        port_provider = lambda: read_embeddings_port(db)
    local = LocalEmbeddingsProvider(
        LocalConfig(base_url="", timeout=LOCAL_TIMEOUT),
        port_provider=port_provider,
        name="local",
    )
    reason = "tower → RouterAI → локальная служба"
    if not router.config.configured:
        reason += " (RouterAI без ключа пропускается)"
    return ChainProvider(tower, router, local), reason
