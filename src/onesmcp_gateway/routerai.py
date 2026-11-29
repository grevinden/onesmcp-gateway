"""Провайдер вычислений RouterAI для протокола службы эмбеддингов one-s-mcp.

RouterAI говорит на OpenAI-совместимом языке: ``POST /v1/embeddings`` отдаёт
плотные векторы bge-m3, ``POST /v1/rerank`` — оценки релевантности пар.
Разреженных весов bge-m3 в его ответе нет: в OpenAPI схеме и в реальном ответе
есть только ``embedding``. Поэтому по умолчанию включается
``ONESMCP_SPARSE_MODE=local``: тяжёлый dense-вектор и rerank считает RouterAI,
а лёгкие lexical sparse-веса запрашиваются у оригинальной локальной службы.
Режим ``off`` оставляет sparse-части пустыми — поиск деградирует в плотный
вектор + rerank.

Секрет читается из окружения и никуда не пишется: ни в логи, ни в статус,
ни в сообщения об ошибках.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any


class ProviderError(RuntimeError):
    """Отказ провайдера с кодом, понятным клиенту one-s-mcp."""

    def __init__(self, message: str, *, code: str = "provider_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RouterAIConfig:
    api_key: str = field(repr=False, default="")
    base_url: str = "https://routerai.ru/api/v1"
    model: str = "baai/bge-m3"
    rerank_model: str = "cohere/rerank-v3.5"
    timeout: float = 120.0
    sparse_mode: str = "local"

    @classmethod
    def from_env(cls, **overrides: Any) -> RouterAIConfig:
        values: dict[str, Any] = {
            "api_key": os.environ.get("ROUTERAI_API_KEY", "").strip(),
            "base_url": os.environ.get(
                "ROUTERAI_BASE_URL", "https://routerai.ru/api/v1"
            ).rstrip("/"),
            "model": os.environ.get("ROUTERAI_MODEL", "baai/bge-m3"),
            "rerank_model": os.environ.get(
                "ROUTERAI_RERANK_MODEL", "cohere/rerank-v3.5"
            ),
            "timeout": float(os.environ.get("ROUTERAI_TIMEOUT", "120")),
            "sparse_mode": os.environ.get("ONESMCP_SPARSE_MODE", "local").strip().lower(),
        }
        values.update({k: v for k, v in overrides.items() if v is not None})
        config = cls(**values)
        if config.sparse_mode not in {"off", "local"}:
            raise ValueError(
                "ONESMCP_SPARSE_MODE должен быть 'off' или 'local', "
                f"получено {config.sparse_mode!r}"
            )
        return config

    @property
    def configured(self) -> bool:
        return bool(self.api_key)


class RouterAIProvider:
    """Вызовы RouterAI в форме, которую ждёт RemoteEmbedder/RemoteReranker."""

    name = "routerai"

    def __init__(self, config: RouterAIConfig) -> None:
        self.config = config
        self.requests = 0
        self.embeddings_calls = 0
        self.rerank_calls = 0
        self.errors = 0
        self.last_error: str | None = None
        self.tokens = 0

    def _safe(self, text: str) -> str:
        key = self.config.api_key
        return text.replace(key, "***") if key else text

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.config.configured:
            raise ProviderError(
                "не задан ROUTERAI_API_KEY", code="provider_not_configured"
            )
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.config.base_url + path,
            data=body,
            headers={
                "Authorization": "Bearer " + self.config.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        self.requests += 1
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            details = exc.read().decode("utf-8", "replace")[:500]
            message = self._safe(f"RouterAI {path}: HTTP {exc.code}: {details}")
            self.errors += 1
            self.last_error = message
            raise ProviderError(message) from None
        except Exception as exc:  # noqa: BLE001
            message = self._safe(f"RouterAI {path}: {exc!r}")
            self.errors += 1
            self.last_error = message
            raise ProviderError(message) from None
        try:
            result = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            message = f"RouterAI {path}: не удалось разобрать ответ: {exc}"
            self.errors += 1
            self.last_error = message
            raise ProviderError(message) from None
        if not isinstance(result, dict):
            message = f"RouterAI {path}: ответ не объект JSON"
            self.errors += 1
            self.last_error = message
            raise ProviderError(message) from None
        usage = result.get("usage")
        if isinstance(usage, dict):
            try:
                self.tokens += int(usage.get("total_tokens") or 0)
            except (TypeError, ValueError):
                pass
        return result

    @staticmethod
    def _vector(item: Any) -> list[float]:
        if isinstance(item, dict):
            item = item.get("embedding")
        if not isinstance(item, list) or not item:
            raise ProviderError("RouterAI вернул пустой вектор")
        try:
            return [float(value) for value in item]
        except (TypeError, ValueError):
            raise ProviderError("RouterAI вернул нечисловой вектор") from None

    def embeddings(self, texts: Iterable[str]) -> list[list[float]]:
        items = list(texts)
        if not items:
            return []
        result = self._post(
            "/embeddings",
            {
                "model": self.config.model,
                "input": items,
                "encoding_format": "float",
            },
        )
        data = result.get("data")
        if not isinstance(data, list) or len(data) != len(items):
            raise ProviderError(
                f"RouterAI вернул {len(data) if isinstance(data, list) else 0} "
                f"векторов вместо {len(items)}"
            )
        vectors = [self._vector(item) for item in data]
        self.embeddings_calls += 1
        return vectors

    def rerank(self, groups: list[tuple[str, list[tuple[str, str]]]]) -> list[dict[str, float]]:
        """Оценить круги переоценки; ключиscores — id кандидатов из запроса."""
        scores: list[dict[str, float]] = []
        for query, candidates in groups:
            if not candidates:
                scores.append({})
                continue
            result = self._post(
                "/rerank",
                {
                    "model": self.config.rerank_model,
                    "query": query,
                    "documents": [text for _, text in candidates],
                    "top_n": len(candidates),
                    "return_documents": False,
                },
            )
            raw = result.get("results")
            if not isinstance(raw, list):
                raise ProviderError("RouterAI не вернул результаты переоценки")
            group_scores: dict[str, float] = {}
            for item in raw:
                if not isinstance(item, dict):
                    continue
                try:
                    index = int(item.get("index"))
                except (TypeError, ValueError):
                    continue
                if not 0 <= index < len(candidates):
                    continue
                value = item.get("relevance_score", item.get("score"))
                try:
                    group_scores[candidates[index][0]] = float(value)
                except (TypeError, ValueError):
                    continue
            scores.append(group_scores)
            self.rerank_calls += 1
        return scores

    def stats(self) -> dict[str, Any]:
        """Снимок для GET /stats: клиент решает по device и model_loaded."""
        return {
            "tools": {},
            "model_loaded": True,
            "reranker_loaded": True,
            # «cuda» здесь означает удалённый ускоренный расчёт: по этому
            # признаку клиент выбирает десятиминутный бюджет пачки, а не час.
            "device": "cuda",
            "model_name": self.config.model,
            "provider": self.name,
            "rerank_model": self.config.rerank_model,
            "sparse_mode": self.config.sparse_mode,
            "busy_with": None,
            "model_error": None,
            "embeddings_busy": None,
        }

    def status(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "base_url": self.config.base_url,
            "model": self.config.model,
            "rerank_model": self.config.rerank_model,
            "sparse_mode": self.config.sparse_mode,
            "api_key_configured": self.config.configured,
            "requests": self.requests,
            "embeddings_calls": self.embeddings_calls,
            "rerank_calls": self.rerank_calls,
            "errors": self.errors,
            "tokens": self.tokens,
            "last_error": self.last_error,
        }
