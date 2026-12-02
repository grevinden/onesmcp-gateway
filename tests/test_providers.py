"""Бюджет пережидания занятости: значение по умолчанию и переменная среды."""

from __future__ import annotations

from onesmcp_gateway.providers import (
    BUSY_RETRY_SECONDS,
    ChainProvider,
    LocalConfig,
    LocalEmbeddingsProvider,
    RouterAIProvider,
)
from onesmcp_gateway.routerai import RouterAIConfig


def _chain(retry_deadline: float | None = None) -> ChainProvider:
    return ChainProvider(
        tower=LocalEmbeddingsProvider(LocalConfig(base_url="http://127.0.0.1:1")),
        router=RouterAIProvider(RouterAIConfig(api_key="")),
        local=LocalEmbeddingsProvider(LocalConfig(base_url="http://127.0.0.1:1")),
        retry_deadline=retry_deadline,
    )


def test_busy_retry_budget_comes_from_env(monkeypatch) -> None:
    monkeypatch.delenv("ONESMCP_BUSY_RETRY_SECONDS", raising=False)
    assert _chain().retry_deadline == BUSY_RETRY_SECONDS

    monkeypatch.setenv("ONESMCP_BUSY_RETRY_SECONDS", "3.5")
    assert _chain().retry_deadline == 3.5

    # Явный аргумент (тесты) сильнее переменной среды.
    assert _chain(retry_deadline=0.4).retry_deadline == 0.4

    # Опечатка не должна превращать ожидание в ноль или бесконечность.
    monkeypatch.setenv("ONESMCP_BUSY_RETRY_SECONDS", "двадцать")
    assert _chain().retry_deadline == BUSY_RETRY_SECONDS
