"""Кто прислал перехваченный запрос — для телеметрии GPU-службы.

Перехватчик порта видит настоящего клиента (адрес TCP и User-Agent), но
дальше расчёт идёт через провайдера в этом же потоке. Контекстная переменная
доносит эти данные до ``LocalEmbeddingsProvider._headers`` без изменения
сигнатур провайдеров и цепочки.

Значения приходят из сети, поэтому нормализуются сразу здесь: символ переноса
строки в заголовке заставил бы ``urllib`` отвергнуть весь запрос (местное звено
молча упало бы, а цепочка ушла бы на платный RouterAI), а не-ASCII — сорваться
на кодировании. Служба эмбеддингов режет те же поля своими лимитами.
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass

# Те же пределы, что у службы эмбеддингов (telemetry.IP_LIMIT / UA_LIMIT):
# длинное значение всё равно было бы отброшено на приёме.
IP_LIMIT = 64
USER_AGENT_LIMIT = 160


def header_safe(value: str, limit: int) -> str:
    """Значение, которое можно положить в HTTP-заголовок без отказа отправки."""
    # Не-ASCII выбрасывается: заголовки HTTP/1.1 — это латиница, и urllib
    # отказался бы кодировать остальное.
    ascii_only = value.encode("ascii", "ignore").decode("ascii")
    printable = "".join(ch for ch in ascii_only if " " <= ch != "\x7f")
    return printable.strip()[:limit]


@dataclass(frozen=True)
class ClientMeta:
    ip: str = ""
    user_agent: str = ""

    def __post_init__(self) -> None:
        # Значения подставляет только ``_headers``, так что достаточно очисток
        # здесь: дальше по цепочке едут безопасные строки.
        object.__setattr__(self, "ip", header_safe(self.ip, IP_LIMIT))
        object.__setattr__(
            self, "user_agent", header_safe(self.user_agent, USER_AGENT_LIMIT)
        )


_current: ContextVar[ClientMeta | None] = ContextVar("onesmcp_client", default=None)


def set_client(meta: ClientMeta) -> Token[ClientMeta | None]:
    return _current.set(meta)


def reset_client(token: Token[ClientMeta | None]) -> None:
    _current.reset(token)


def current_client() -> ClientMeta | None:
    return _current.get()
