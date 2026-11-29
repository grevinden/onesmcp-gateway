"""Выбор провайдера расчёта эмбеддингов по настройкам.

Приоритет в режиме ``auto``:

1. явно прописанный локальный сервер (``ONESMCP_EMBEDDINGS_TARGET`` или
   ``--embeddings-target``), если он отвечает на ``/stats``;
2. RouterAI OpenAI-совместимый API, если задан ``ROUTERAI_API_KEY``;
3. локальный сервер по адресу по умолчанию, если он отвечает;
4. RouterAI без ключа — чтобы статус честно показал, чего не хватает.

Явные значения ``ONESMCP_EMBEDDINGS_PROVIDER=local|routerai`` отключают
автовыбор. MCP-прокси RouterAI работает отдельно и не мешает этому выбору:
он просто публикует аналитические инструменты, если есть ``ROUTERAI_MCP_TOKEN``.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .embeddings_redirect import DEFAULT_TARGET
from .routerai import ProviderError, RouterAIConfig, RouterAIProvider

LOCAL_TIMEOUT = 3600.0  # гибридный расчёт на CPU может идти долго
PROBE_TIMEOUT = 3.0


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
            timeout=float(os.environ.get("ONESMCP_EMBEDDINGS_TIMEOUT", str(LOCAL_TIMEOUT))),
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url)


class LocalEmbeddingsProvider:
    """Первый вариант: оригинальная служба эмбеддингов на Linux/Windows."""

    name = "local"
    native_hybrid = True

    def __init__(self, config: LocalConfig) -> None:
        self.config = config
        self.requests = 0
        self.errors = 0
        self.last_error: str | None = None

    def _url(self, path: str) -> str:
        return self.config.base_url + path

    def _post(self, path: str, payload: dict[str, Any], timeout: float | None = None) -> Any:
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
            raise ProviderError(f"локальная служба {path}: {exc!r}") from None

    def _get(self, path: str, timeout: float | None = None) -> Any:
        request = urllib.request.Request(self._url(path), method="GET")
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.config.timeout
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"локальная служба {path}: {exc!r}") from None

    def reachable(self) -> tuple[bool, str | None]:
        """Короткая проверка: жива ли локальная служба."""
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
            raise ProviderError("локальная служба вернула неверное число векторов")
        return vectors  # type: ignore[no-any-return]

    def hybrid(
        self, texts: list[str], batch_size: int, bulk: bool
    ) -> list[dict[str, Any]]:
        """Точные dense+sparse от локальной службы, без дополнительных запросов."""
        result = self._post(
            "/encode_hybrid",
            {"texts": texts, "batch_size": batch_size, "bulk": bulk},
        )
        vectors = result.get("vectors") if isinstance(result, dict) else None
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise ProviderError("локальная служба вернула неверное число гибридных векторов")
        return vectors  # type: ignore[no-any-return]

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
            raise ProviderError("локальная служба вернула неверное число оценок rerank")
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
            "native_hybrid": True,
            "requests": self.requests,
            "errors": self.errors,
            "last_error": self.last_error,
        }


def build_provider(
    mode: str | None = None,
    target: str | None = None,
    api_key: str | None = None,
) -> tuple[RouterAIProvider | LocalEmbeddingsProvider, str]:
    """Выбрать провайдера и вернуть причину выбора для ``/health``."""
    mode = (mode or os.environ.get("ONESMCP_EMBEDDINGS_PROVIDER", "auto")).strip().lower()
    if mode not in {"auto", "local", "routerai"}:
        raise ValueError(
            "ONESMCP_EMBEDDINGS_PROVIDER должен быть auto, local или routerai, "
            f"получено {mode!r}"
        )

    explicit_target = bool((target or os.environ.get("ONESMCP_EMBEDDINGS_TARGET", "")).strip())
    local_explicit = LocalEmbeddingsProvider(LocalConfig.from_env(target))
    routerai = RouterAIProvider(RouterAIConfig.from_env(api_key=api_key))

    if mode == "local":
        return local_explicit, "ONESMCP_EMBEDDINGS_PROVIDER=local"
    if mode == "routerai":
        return routerai, "ONESMCP_EMBEDDINGS_PROVIDER=routerai"

    if explicit_target:
        ok, error = local_explicit.reachable()
        if ok:
            return local_explicit, "явно заданный локальный сервер доступен"
        return routerai, f"локальный сервер недоступен ({error}); выбран RouterAI"

    if routerai.config.configured:
        return routerai, "задан ROUTERAI_API_KEY"

    ok, error = local_explicit.reachable()
    if ok:
        return local_explicit, "локальный сервер по адресу по умолчанию доступен"
    return routerai, (
        "ни один локальный сервер не доступен; RouterAI требует ROUTERAI_API_KEY"
    )
