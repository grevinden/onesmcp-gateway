# -*- coding: utf-8 -*-
"""Кто прислал перехваченный запрос — для телеметрии GPU-службы.

Перехватчик порта видит настоящего клиента (адрес TCP и User-Agent), но
дальше расчёт идёт через провайдера в этом же потоке. Контекстная переменная
доносит эти данные до ``LocalEmbeddingsProvider._headers`` без изменения
сигнатур провайдеров и цепочки.
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass


@dataclass(frozen=True)
class ClientMeta:
    ip: str = ""
    user_agent: str = ""


_current: ContextVar[ClientMeta | None] = ContextVar("onesmcp_client", default=None)


def set_client(meta: ClientMeta) -> Token[ClientMeta | None]:
    return _current.set(meta)


def reset_client(token: Token[ClientMeta | None]) -> None:
    _current.reset(token)


def current_client() -> ClientMeta | None:
    return _current.get()
