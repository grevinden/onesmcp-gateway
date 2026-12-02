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
import random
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
STATS_PROBE_TIMEOUT = 1.0
TOWER_RECHECK_SECONDS = 5.0
STATS_RECHECK_SECONDS = 5.0
# Временная занятость звена — не отказ: запрос ждёт освобождения замка,
# а по исчерпании бюджета уходит следующему звену. Прогрев модели занимает
# минуты, поэтому бюджет короткий: служба сама не отдаёт расчёт до готовности.
BUSY_RETRY_SECONDS = 20.0
BUSY_MAX_DELAY = 15.0
RETRYABLE_CODES = frozenset({"warming_up", "indexing", "search", "busy"})


def _service_error(path: str, exc: urllib.error.HTTPError) -> ProviderError:
    """Разобрать отказ службы: код и Retry-After нужны цепочке."""
    code = "http_error"
    detail = ""
    try:
        payload = json.loads(exc.read(64 * 1024).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        payload = None
    if isinstance(payload, dict):
        code = str(payload.get("code") or code)
        detail = str(payload.get("error") or "")
    raw_retry = exc.headers.get("Retry-After") if exc.headers else None
    retry_after: float | None = None
    if raw_retry:
        try:
            retry_after = float(raw_retry)
        except ValueError:
            retry_after = None
    message = f"служба эмбеддингов {path}: HTTP {exc.code}"
    if code != "http_error":
        message += f" [{code}]"
    if detail:
        message += f": {detail}"
    return ProviderError(
        message, code=code, status=exc.code, retry_after=retry_after
    )


def _as_sparse(vector: dict[str, Any]) -> tuple[list[int], list[float]]:
    """Sparse-веса обязательны: без них BM25 молча превратился бы в dense."""
    indices = vector.get("sparse_indices")
    values = vector.get("sparse_values")
    if not isinstance(indices, list) or not isinstance(values, list):
        raise ProviderError(
            "служба не отдала sparse-веса bge-m3", code="sparse_unavailable"
        )
    if len(indices) != len(values):
        raise ProviderError(
            "служба отдала разное число sparse-индексов и весов",
            code="sparse_unavailable",
        )
    return indices, values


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
        except urllib.error.HTTPError as exc:
            self.errors += 1
            error = _service_error(path, exc)
            self.last_error = str(error)
            raise error from None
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
        except urllib.error.HTTPError as exc:
            self.errors += 1
            error = _service_error(path, exc)
            self.last_error = str(error)
            raise error from None
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            self.last_error = repr(exc)
            raise ProviderError(f"служба эмбеддингов {path}: {exc!r}") from None

    def probe(self, timeout: float | None = None) -> dict[str, Any]:
        """Снимок /stats; отказ — ProviderError."""
        result = self._get("/stats", timeout or self.config.probe_timeout)
        if not isinstance(result, dict):
            raise ProviderError("служба вернула /stats не объектом JSON")
        return result

    def reachable(self) -> tuple[bool, str | None]:
        """Короткая проверка: служба жива и её модель действительно готова.

        Отвечающий порт ещё не значит готовую модель: во время прогрева
        служба поднимает веса минутами и не отдаёт расчёт.
        """
        try:
            stats = self.probe()
        except ProviderError as exc:
            return False, str(exc)
        if not stats.get("model_loaded"):
            busy = stats.get("busy_with")
            return False, f"модель ещё не загружена (busy_with={busy})"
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
        for vector in vectors:
            if not isinstance(vector, dict):
                raise ProviderError("служба вернула не объект гибридного вектора")
            if not isinstance(vector.get("dense"), list) or not vector["dense"]:
                raise ProviderError("служба не отдала плотный вектор")
            _as_sparse(vector)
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
            sparse.append(_as_sparse(vector))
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

    def stats(self, timeout: float | None = None) -> dict[str, Any]:
        try:
            result = dict(self.probe(timeout or STATS_PROBE_TIMEOUT))
        except ProviderError as exc:
            return {
                "provider": self.name,
                "model_loaded": False,
                "reranker_loaded": False,
                "device": "cpu",
                "model_name": "local",
                "base_url": self.config.base_url,
                "busy_with": None,
                "model_error": str(exc),
            }
        result.setdefault("provider", self.name)
        return result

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
        *,
        retry_deadline: float | None = None,
    ) -> None:
        self.tower = tower
        self.router = router
        self.local = local
        self.config = ChainConfig()
        raw_retry = os.environ.get("ONESMCP_BUSY_RETRY_SECONDS", "").strip()
        if retry_deadline is not None:
            self.retry_deadline = retry_deadline
        elif raw_retry:
            try:
                self.retry_deadline = max(0.0, float(raw_retry))
            except ValueError:
                logger.warning(
                    "ONESMCP_BUSY_RETRY_SECONDS=%r не число — беру %.0f с",
                    raw_retry,
                    BUSY_RETRY_SECONDS,
                )
                self.retry_deadline = BUSY_RETRY_SECONDS
        else:
            self.retry_deadline = BUSY_RETRY_SECONDS
        self.fallbacks = 0
        self.busy_retries = 0
        self.last_fallback: str | None = None
        self.by_tier: dict[str, int] = {"tower": 0, "routerai": 0, "local": 0}
        self._tower_ok = False
        self._tower_checked = 0.0
        self._tower_snapshot: dict[str, Any] | None = None
        self._stats_checked = 0.0
        self._stats_value: dict[str, Any] | None = None

    def _tower_ready(self) -> bool:
        now = time.monotonic()
        if now - self._tower_checked < TOWER_RECHECK_SECONDS:
            return self._tower_ok
        self._tower_checked = now
        try:
            stats = self.tower.probe()
        except Exception as exc:  # noqa: BLE001
            self._tower_ok = False
            self._tower_snapshot = None
            self.last_fallback = f"tower: {exc}"
            logger.debug("машина-помощник недоступна: %s", exc)
            return False
        self._tower_snapshot = stats
        # Отвечающий порт — ещё не готовность: во время прогрева служба
        # поднимает веса и model_loaded остаётся false. Такой tower пропускаем,
        # иначе платный RouterAI простаивал бы, пока башня греется.
        self._tower_ok = bool(stats.get("model_loaded"))
        if not self._tower_ok:
            busy = stats.get("busy_with")
            self.last_fallback = f"tower: модель не готова (busy_with={busy})"
            logger.debug("машина-помощник не готова: busy_with=%s", busy)
        return self._tower_ok

    def _note(self, tier: str, exc: ProviderError) -> None:
        self.fallbacks += 1
        self.last_fallback = f"{tier}: {exc}"
        logger.warning("звено %s не ответило: %s — пробую следующее", tier, exc)

    def _retry_later(
        self, tier: str, error: ProviderError, deadline: float
    ) -> bool:
        """Подождать освобождения занятого звена, пока не вышел бюджет."""
        if error.code not in RETRYABLE_CODES:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        base = error.retry_after or 1.0
        base = max(0.05, min(float(base), BUSY_MAX_DELAY))
        delay = min(base + random.uniform(0.0, base * 0.2), remaining)
        self.busy_retries += 1
        logger.info(
            "звено %s занято (%s): жду %.1f с и повторяю", tier, error.code, delay
        )
        time.sleep(delay)
        return True

    def _call(self, tier: str, fn: Callable[..., Any], *args: Any) -> Any:
        deadline = time.monotonic() + self.retry_deadline
        while True:
            try:
                result = fn(*args)
            except Exception as exc:
                error = (
                    exc
                    if isinstance(exc, ProviderError)
                    else ProviderError(f"{tier}: {exc!r}")
                )
                if self._retry_later(tier, error, deadline):
                    continue
                self._note(tier, error)
                if error is exc:
                    raise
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

    def _tower_stats(self) -> dict[str, Any] | None:
        """Снимок башни для /stats: короткая проба, не трогающая боевой кеш.

        Ответ /stats должен укладываться в терпение клиента one-s-mcp, поэтому
        здесь отдельный короткий таймаут. Неудача короткой пробы не выключает
        башню для запросов: боевая готовность проверяется в _tower_ready.
        """
        now = time.monotonic()
        if (
            self._tower_ok
            and self._tower_snapshot is not None
            and now - self._tower_checked < STATS_RECHECK_SECONDS
        ):
            return self._tower_snapshot
        try:
            stats = self.tower.probe(STATS_PROBE_TIMEOUT)
        except Exception:  # noqa: BLE001
            return None
        return stats if stats.get("model_loaded") else None

    def stats(self) -> dict[str, Any]:
        """Честный снимок звена, которое возьмёт следующий запрос.

        Клиент one-s-mcp опрашивает /stats раз в 4 секунды с терпением 2 с,
        поэтому сетевые пробы короткие и кешируются: ответ не должен зависеть
        от того, отвечает ли сейчас дальнее звено. Поле device клиент
        использует как срок ожидания пачки, поэтому там остаётся худший
        случай — локальный процессор: цепочка может уйти на него в любом
        запросе. Настоящее устройство активного звена — в active_device.
        """
        now = time.monotonic()
        if (
            self._stats_value is not None
            and now - self._stats_checked < STATS_RECHECK_SECONDS
        ):
            return dict(self._stats_value)
        tower_stats = self._tower_stats()
        if tower_stats is not None:
            tier = "tower"
            source: dict[str, Any] = tower_stats
        elif self.router.config.configured:
            tier = "routerai"
            source = self.router.stats()
        else:
            tier = "local"
            source = self.local.stats(STATS_PROBE_TIMEOUT)
        result = dict(source)
        result["provider"] = self.name
        result["tier"] = tier
        # RouterAI — не устройство, а удалённый расчёт: «cuda» в его снимке
        # означала бы физическую видеокарту, которой у звена нет.
        active_device = (
            "remote" if tier == "routerai" else str(result.get("device") or "cpu")
        )
        result["active_device"] = active_device
        if result.get("model_loaded"):
            result["device"] = "cpu"
        self._stats_value = result
        self._stats_checked = now
        return dict(result)

    def status(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "order": ["tower", "routerai", "local"],
            "tower": self.tower.status(),
            "routerai": self.router.status(),
            "local": self.local.status(),
            "by_tier": dict(self.by_tier),
            "fallbacks": self.fallbacks,
            "busy_retries": self.busy_retries,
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
