"""Опрос и вызовы локальных служб one-s-mcp через их MCP-входы.

Службы слушают только 127.0.0.1 и пускают только петлевых клиентов, поэтому гейтвей
обращается к ним с той же машины. Адрес базы — /<slug>/<служба>/mcp; без базы — /mcp
(активная база десктопа). Пропуск x-onesmcp-service-pass для /mcp не нужен.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Tool

logger = logging.getLogger(__name__)

LOOPBACK = "127.0.0.1"
CONNECT_TIMEOUT = 15.0
CALL_TIMEOUT = 300.0  # семантический поиск может греть индекс десятки секунд

# Служба эмбеддингов — вычислительная, базы она не раздаёт. Её базовые MCP-входы
# loopback_guard закрывает служебным пропуском x-onesmcp-service-pass, которого у
# гейтвея нет: опрос таких путей лишь рисует 403 в журнале десктопа.
BASELESS_SERVICES = frozenset({"embeddings"})


@dataclass
class ServiceState:
    """Состояние одной службы: порт, инструменты и базы, которые она реально отдаёт."""

    name: str
    port: int
    tools: list[Tool] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)  # slugs, отвечающие на initialize
    online: bool = False

    def url(self, slug: str | None) -> str:
        if slug:
            return f"http://{LOOPBACK}:{self.port}/{slug}/{self.name}/mcp"
        return f"http://{LOOPBACK}:{self.port}/mcp"


async def check_base(service: ServiceState, slug: str | None) -> bool:
    """Ответить, жив ли MCP-вход службы для этой базы."""
    if slug and service.name in BASELESS_SERVICES:
        return False
    url = service.url(slug)
    try:
        async with (
            streamable_http_client(url) as (reader, writer),
            ClientSession(
                reader, writer, read_timeout_seconds=CONNECT_TIMEOUT
            ) as session,
        ):
            await asyncio.wait_for(session.initialize(), CONNECT_TIMEOUT)
        return True
    except Exception as exc:  # noqa: BLE001 — недоступен любой транспорт, детали в debug
        logger.debug("недоступен %s: %s", url, exc)
        return False


async def refresh_service(service: ServiceState, slugs: list[str]) -> None:
    """Обновить инструменты и список баз одной службы."""
    alive = await check_base(service, None)
    service.online = alive
    service.bases = []
    if not alive:
        service.tools = []
        return

    try:
        async with (
            streamable_http_client(service.url(None)) as (reader, writer),
            ClientSession(
                reader, writer, read_timeout_seconds=CONNECT_TIMEOUT
            ) as session,
        ):
            await asyncio.wait_for(session.initialize(), CONNECT_TIMEOUT)
            result = await asyncio.wait_for(session.list_tools(), CONNECT_TIMEOUT)
            service.tools = list(result.tools)
    except Exception as exc:  # noqa: BLE001 — служба жива, но каталог мог нечитаться
        logger.warning("не удалось прочитать инструменты %s: %s", service.name, exc)
        service.tools = []

    checks = await asyncio.gather(*(check_base(service, slug) for slug in slugs))
    service.bases = [slug for slug, ok in zip(slugs, checks) if ok]


async def refresh_all(
    services: dict[str, ServiceState], slugs: list[str]
) -> None:
    """Обновить все службы параллельно."""
    await asyncio.gather(
        *(refresh_service(service, slugs) for service in services.values())
    )


async def call_tool(
    url: str, name: str, arguments: dict[str, object]
) -> object:
    """Проксировать вызов инструмента на локальную службу."""
    async with (
        streamable_http_client(url) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=CALL_TIMEOUT) as session,
    ):
        await asyncio.wait_for(session.initialize(), CONNECT_TIMEOUT)
        return await asyncio.wait_for(
            session.call_tool(name, arguments), CALL_TIMEOUT
        )
