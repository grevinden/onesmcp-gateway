# -*- coding: utf-8 -*-
"""Только для чтения прокси MCP-сервера RouterAI внутри gateway.

Проект ``opencode.json`` подключает RouterAI напрямую — это было нужно лишь
для разведки интерфейса. Сам gateway открыт в локальной сети, поэтому через
него публикуются **только** аналитические инструменты: каталог моделей,
баланс, выписка, история запросов. Вызовы платных моделей
(``send_message``, ``generate_image``) и любые неизвестные инструменты
отвергаются до обращения к RouterAI — удалённый агент не может списать
средства через gateway.

Токен читается из ``ROUTERAI_MCP_TOKEN`` и не попадает в логи, статус
или сообщения об ошибках.
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import CallToolResult, Tool

from .routerai import ProviderError

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://routerai.ru/api/v1/mcp"
CONNECT_TIMEOUT = 20.0

# Разрешено только то, что не инициирует платную генерацию.
ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "list_models",
        "get_model",
        "list_model_endpoints",
        "search_docs",
        "get_doc",
        "get_balance",
        "get_top_up_link",
        "get_statement",
        "get_generation",
    }
)


@dataclass(frozen=True)
class RouterAIMCPConfig:
    url: str = DEFAULT_URL
    token: str = field(repr=False, default="")
    timeout: float = 300.0

    @classmethod
    def from_env(cls) -> "RouterAIMCPConfig":
        return cls(
            url=os.environ.get("ROUTERAI_MCP_URL", DEFAULT_URL).rstrip("/"),
            token=os.environ.get("ROUTERAI_MCP_TOKEN", "").strip(),
            timeout=float(os.environ.get("ROUTERAI_MCP_TIMEOUT", "300")),
        )

    @property
    def configured(self) -> bool:
        return bool(self.token)


class RouterAIMCPProxy:
    """Живое соединение с MCP-сервером RouterAI, открытое на время работы gateway."""

    def __init__(self, config: RouterAIMCPConfig) -> None:
        self.config = config
        self.tools: list[Tool] = []
        self.blocked: list[str] = []
        self.server_name: str | None = None
        self.server_version: str | None = None
        self.error: str | None = None
        self.calls = 0
        self._session: ClientSession | None = None

    @classmethod
    def from_env(cls) -> "RouterAIMCPProxy":
        return cls(RouterAIMCPConfig.from_env())

    def _safe(self, text: str) -> str:
        token = self.config.token
        return text.replace(token, "***") if token else text

    @asynccontextmanager
    async def connect(self) -> AsyncIterator["RouterAIMCPProxy"]:
        """Открыть сессию, один раз прочитать каталог инструментов и держать её."""
        if not self.config.configured:
            self.error = "не задан ROUTERAI_MCP_TOKEN — инструменты RouterAI не публикуются"
            logger.info(self.error)
            yield self
            return

        headers = {"Authorization": "Bearer " + self.config.token}
        try:
            async with create_mcp_http_client(headers=headers) as client:
                async with streamable_http_client(
                    self.config.url, http_client=client
                ) as (reader, writer):
                    async with ClientSession(
                        reader,
                        writer,
                        read_timeout_seconds=self.config.timeout,
                    ) as session:
                        init = await asyncio.wait_for(
                            session.initialize(), CONNECT_TIMEOUT
                        )
                        listing = await asyncio.wait_for(
                            session.list_tools(), CONNECT_TIMEOUT
                        )
                        self._session = session
                        self.server_name = init.server_info.name
                        self.server_version = init.server_info.version
                        self.tools = [
                            tool for tool in listing.tools if tool.name in ALLOWED_TOOLS
                        ]
                        self.blocked = sorted(
                            tool.name
                            for tool in listing.tools
                            if tool.name not in ALLOWED_TOOLS
                        )
                        self.error = None
                        logger.info(
                            "RouterAI MCP: %s %s, доступно %d аналитических инструментов, "
                            "заблокировано %d",
                            self.server_name,
                            self.server_version,
                            len(self.tools),
                            len(self.blocked),
                        )
                        yield self
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.error = self._safe(repr(exc))
            self.tools = []
            logger.warning("RouterAI MCP недоступен: %s", self.error)
            yield self
        finally:
            self._session = None

    async def call(
        self, name: str, arguments: dict[str, Any]
    ) -> CallToolResult:
        """Вызвать разрешённый аналитический инструмент."""
        if name not in ALLOWED_TOOLS:
            raise ProviderError(
                f"Инструмент RouterAI {name} не разрешён через gateway: "
                "доступны только аналитические инструменты.",
                code="tool_not_allowed",
            )
        if self._session is None:
            raise ProviderError(
                "MCP-сервер RouterAI недоступен: " + (self.error or "нет соединения"),
                code="upstream_unavailable",
            )
        if not any(tool.name == name for tool in self.tools):
            raise ProviderError(
                f"У RouterAI нет аналитического инструмента {name}.",
                code="tool_not_found",
            )
        self.calls += 1
        try:
            return await asyncio.wait_for(
                self._session.call_tool(name, arguments), self.config.timeout
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = self._safe(repr(exc))
            logger.warning("ошибка вызова RouterAI %s: %s", name, message)
            raise ProviderError(message) from None

    def status(self) -> dict[str, Any]:
        return {
            "configured": self.config.configured,
            "url": self.config.url,
            "connected": self._session is not None,
            "server": self.server_name,
            "version": self.server_version,
            "allowed_tools": sorted(tool.name for tool in self.tools),
            "blocked_tools": self.blocked,
            "calls": self.calls,
            "error": self.error,
        }
