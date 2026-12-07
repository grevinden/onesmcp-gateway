"""MCP-гейтвей: один MCP-сервер в сети, за ним — все локальные службы one-s-mcp.

При запуске читает из state.db десктопа порты служб и все базы, опрашивает живые
MCP-входы /<slug>/<служба>/mcp и публикует:

  * list_bases — все базы каждой службы (slug, имя, активность, доступность);
  * <служба>__<инструмент> — прокси вызова с необязательным параметром base
    (slug базы; без него используется активная база десктопа).

Перечень баз не «запекается»: list_bases и неизвестный base в вызове перечитывают
state.db, поэтому добавленная в десктопе конфигурация работает без перезапуска.

Разделение `__` выбрано, чтобы имена инструментов разных служб не пересекались.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, Tool
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__
from .backends import (
    ServiceState,
    call_tool,
    check_base,
    refresh_all,
)
from .config import BaseInfo, default_state_db, read_desktop
from .embeddings_redirect import DEFAULT_TARGET, EmbeddingsRedirect
from .providers import build_provider
from .routerai import ProviderError
from .routerai_mcp import RouterAIMCPProxy

logger = logging.getLogger(__name__)

SEPARATOR = "__"
ROUTERAI_PREFIX = "routerai" + SEPARATOR
LIST_BASES = "list_bases"
BASE_PARAM = "base"
BASE_DESCRIPTION = (
    "Slug базы, против которой выполнить инструмент (см. list_bases). "
    "Если не указан — активная база десктопа."
)

INSTRUCTIONS = (
    "Это шлюз к службам one-s-mcp. Инструмент list_bases показывает ВСЕ базы, "
    "которые отдаёт каждая служба, и всегда перечитывает настройки десктопа, "
    "поэтому свежие конфигурации появляются без перезапуска. Остальные "
    "инструменты названы <служба>__<инструмент> и принимают необязательный "
    "параметр base — slug базы из list_bases; без него используется активная "
    "база. Ошибки про неизвестную базу содержат перечень допустимых slug. "
    "Инструменты routerai__* дают только каталог моделей, баланс и историю: "
    "вызовы платных моделей через гейтвей запрещены."
)


def _git_executable(candidates: Iterable[Path] | None = None) -> str | None:
    """Путь к git: у Windows-службы собственный PATH, поэтому ищем и вне его."""
    found = shutil.which("git")
    if found:
        return found
    if candidates is None:
        candidates = (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "Git"
            / "cmd"
            / "git.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
            / "Git"
            / "cmd"
            / "git.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Programs"
            / "Git"
            / "cmd"
            / "git.exe",
        )
    return next((str(path) for path in candidates if path.is_file()), None)


def build_info() -> dict[str, object]:
    """Что именно сейчас запущено: версия пакета и состояние git-дерева.

    Служба работает из рабочего дерева (editable-установка): «выпущено» и
    «работает» — разные состояния, поэтому расходятся они явно, а не молча.
    """
    root = Path(__file__).resolve().parents[2]
    info: dict[str, object] = {
        "version": __version__,
        "git_sha": None,
        "dirty": None,
    }
    git = _git_executable()
    if git is None:
        # git не установлен — SHA честно нет; версия всё равно видна.
        return info
    try:
        sha = subprocess.run(
            [git, "rev-parse", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if sha.returncode == 0:
            info["git_sha"] = sha.stdout.strip() or None
        status = subprocess.run(
            [git, "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if status.returncode == 0:
            info["dirty"] = bool(status.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return info


def _error(message: str) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=message)], isError=True
    )


class GatewayServer(MCPServer):
    """MCPServer с динамическим перечнем инструментов и маршрутизацией по базам."""

    def __init__(
        self,
        state_db: Path,
        routerai_mcp: RouterAIMCPProxy | None = None,
    ) -> None:
        # Атрибуты должны существовать до super(): lifespan вызывается фреймворком
        # при старте приложения и может обратиться к ним сразу.
        self.state_db = state_db
        self.bases: list[BaseInfo] = []
        self.active_slug: str | None = None
        self.services: dict[str, ServiceState] = {}
        self.embeddings_redirect: EmbeddingsRedirect | None = None
        self.routerai = routerai_mcp or RouterAIMCPProxy.from_env()
        super().__init__(
            name="one-s-mcp-gateway",
            version=__version__,
            instructions=INSTRUCTIONS,
            lifespan=self._lifespan,
        )

    @asynccontextmanager
    async def _lifespan(self, server: Any) -> AsyncIterator[None]:
        """Подготовить состояние и держать MCP-сессию RouterAI открытой."""
        await self.initialize_state()
        async with self.routerai.connect():
            yield None

    def _reload_state(self) -> None:
        """Перечитать state.db: порты, базы, активная база."""
        ports, self.bases = read_desktop(self.state_db)
        self.active_slug = next(
            (base.slug for base in self.bases if base.is_active), None
        )
        for name, port in ports.items():
            existing = self.services.get(name)
            if existing is None:
                self.services[name] = ServiceState(name=name, port=port)
            else:
                existing.port = port
        for gone in set(self.services) - set(ports):
            del self.services[gone]

    async def refresh_state(self) -> None:
        """Перечитать настройки и заново опросить все живые службы."""
        self._reload_state()
        await refresh_all(self.services, [base.slug for base in self.bases])

    async def initialize_state(self) -> None:
        """Прочитать настройки десктопа и опросить все службы."""
        await self.refresh_state()
        online = [name for name, svc in self.services.items() if svc.online]
        logger.info(
            "настройки прочитаны: %d баз, %d служб, доступны: %s",
            len(self.bases),
            len(self.services),
            ", ".join(online) or "нет",
        )

    def _bases_report(self) -> str:
        # компактный отчёт для агента: какие базы и кто их отдаёт; порты и
        # детали транспорта — в /health для оператора, не в контексте модели
        report: dict[str, Any] = {
            "active_base": self.active_slug,
            "bases": [],
            "services": {},
        }
        for base in self.bases:
            providers = [
                name
                for name, svc in self.services.items()
                if base.slug in svc.bases
            ]
            report["bases"].append(
                {
                    "slug": base.slug,
                    "name": base.name,
                    "active": base.is_active,
                    "services": providers,
                }
            )
        for name, svc in self.services.items():
            report["services"][name] = {
                "online": svc.online,
                "tools": len(svc.tools),
                "bases": len(svc.bases),
            }
        return json.dumps(report, ensure_ascii=False, indent=2)

    async def list_tools(self) -> list[Tool]:
        """Перечень инструментов: list_bases + все инструменты живых служб."""
        tools = [
            Tool(
                name=LIST_BASES,
                title="Все базы всех MCP-служб",
                description=(
                    "Вернуть все базы, которые предоставляет каждая локальная "
                    "MCP-служба one-s-mcp: slug, имя, признак активной и службы, "
                    "отдающие базу; для служб — доступность и число инструментов "
                    "и баз. Всегда перечитывает настройки десктопа: свежие "
                    "конфигурации видны без перезапуска гейтвея."
                ),
                input_schema={"type": "object", "properties": {}},
            )
        ]
        for name, service in self.services.items():
            if not service.online:
                continue
            for source in service.tools:
                schema = dict(source.input_schema or {"type": "object"})
                properties = dict(schema.get("properties") or {})
                # enum со slugs намеренно не публикуем: он «запекается» на момент
                # list_tools, отвергает свежие базы строгой валидацией клиента и
                # раздувает схему; неизвестную базу разбирает call_tool.
                properties[BASE_PARAM] = {
                    "type": "string",
                    "description": BASE_DESCRIPTION,
                }
                schema["properties"] = properties
                tools.append(
                    Tool(
                        name=f"{name}{SEPARATOR}{source.name}",
                        title=source.title,
                        # служба уже в префиксе имени, порт — в list_bases:
                        # не дублируем их в описании каждого инструмента
                        description=(
                            source.description or source.title or source.name
                        ),
                        input_schema=schema,
                        output_schema=source.output_schema,
                        annotations=source.annotations,
                        icons=source.icons,
                    )
                )
        for source in self.routerai.tools:
            description = source.description or ""
            tools.append(
                Tool(
                    name=f"{ROUTERAI_PREFIX}{source.name}",
                    title=source.title or f"RouterAI: {source.name}",
                    description=(
                        f"{description}\n\n"
                        "Только чтение: вызовы платных моделей через gateway запрещены."
                    ).strip(),
                    input_schema=source.input_schema or {"type": "object"},
                    output_schema=source.output_schema,
                    annotations=source.annotations,
                    icons=source.icons,
                )
            )
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Any = None
    ) -> CallToolResult:
        """Выполнить инструмент: либо отчёт о базах, либо прокси на службу."""
        arguments = dict(arguments or {})
        if name.startswith(ROUTERAI_PREFIX):
            tool_name = name[len(ROUTERAI_PREFIX) :]
            try:
                return await self.routerai.call(tool_name, arguments)
            except ProviderError as exc:
                return _error(str(exc))
            except Exception as exc:
                logger.exception("ошибка вызова RouterAI %s", tool_name)
                return _error(f"Ошибка RouterAI {tool_name}: {exc!r}")
        if name == LIST_BASES:
            await self.refresh_state()
            return CallToolResult(
                content=[TextContent(type="text", text=self._bases_report())]
            )

        service_name, separator, tool_name = name.partition(SEPARATOR)
        service = self.services.get(service_name)
        if not separator or service is None:
            return _error(f"Неизвестный инструмент гейтвея: {name}")

        known = {tool.name for tool in service.tools}
        if tool_name not in known:
            return _error(
                f"У службы {service_name} нет инструмента {tool_name}. "
                f"Доступные: {', '.join(sorted(known)) or 'нет'}."
            )

        slug = arguments.pop(BASE_PARAM, None) or self.active_slug
        if slug:
            known = {base.slug for base in self.bases}
            if slug not in known:
                # конфигурацию могли добавить в десктопе после запуска гейтвея —
                # перечитываем state.db (дёшево) и проверяем ещё раз
                self._reload_state()
                known = {base.slug for base in self.bases}
            if slug not in known:
                return _error(
                    f"Базы {slug} нет в настройках десктопа. "
                    f"Известные базы: {', '.join(sorted(known)) or 'нет'}. "
                    "Вызовите list_bases."
                )
            # initialize сама по себе проверяет только имя службы в пути, поэтому
            # дополнительно считаем базу доступной лишь после успешного опроса.
            if slug not in service.bases and await check_base(service, slug):
                service.bases.append(slug)
            if slug not in service.bases:
                return _error(
                    f"Служба {service_name} не отдаёт базу {slug}. "
                    f"Доступные базы: {', '.join(service.bases) or 'нет'}. "
                    "Вызовите list_bases."
                )

        try:
            result = await call_tool(
                service.url(slug), tool_name, arguments
            )
            return result  # type: ignore[return-value]
        except Exception as exc:
            logger.exception("ошибка проксирования %s", name)
            return _error(f"Ошибка вызова {name} у службы {service_name}: {exc}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Сетевой MCP-гейтвей к локальным службам one-s-mcp"
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("ONESMCP_GW_HOST", "0.0.0.0"),
        help="адрес прослушивания (по умолчанию 0.0.0.0 — весь network)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("ONESMCP_GW_PORT", "60180")),
        help="порт гейтвея (по умолчанию 60180)",
    )
    parser.add_argument(
        "--state-db",
        type=Path,
        default=default_state_db(),
        help="путь к state.db десктопа (по умолчанию из %APPDATA%)",
    )
    parser.add_argument("--log-level", default=os.environ.get("ONESMCP_GW_LOG", "INFO"))
    parser.add_argument(
        "--event-log",
        action="store_true",
        help="писать лог в журнал событий Windows вместо stderr",
    )
    parser.add_argument(
        "--embeddings-target",
        default=os.environ.get("ONESMCP_EMBEDDINGS_TARGET", ""),
        help=(
            "адрес машины-помощника (tower) — первого звена цепочки: http или "
            "https, допускаются путь-префикс и userinfo для Basic-авторизации "
            f"(по умолчанию {DEFAULT_TARGET})"
        ),
    )
    parser.add_argument(
        "--redirect-poll",
        type=float,
        default=float(os.environ.get("ONESMCP_GW_REDIRECT_POLL", "1")),
        help="период проверки port_embeddings в секундах (по умолчанию 1)",
    )
    parser.add_argument(
        "--no-embeddings-redirect",
        action="store_true",
        help="не перехватывать порт эмбеддингов (только диагностика)",
    )
    args = parser.parse_args(argv)

    if args.event_log:
        from .eventlog import configure as configure_event_log

        configure_event_log(args.log_level)
    else:
        logging.basicConfig(
            level=getattr(logging, args.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    # Клиент логирует каждый POST к службам на INFO — при опросе баз это шум.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)

    provider, selection_reason = build_provider(
        args.embeddings_target, state_db=args.state_db
    )
    routerai_mcp = RouterAIMCPProxy.from_env()
    logger.info("провайдер эмбеддингов: %s (%s)", provider.name, selection_reason)

    # Перехватываем текущий port_embeddings и следим за его сменой.
    redirect = EmbeddingsRedirect(
        args.state_db,
        provider=provider,
        poll_interval=args.redirect_poll,
        selection_reason=selection_reason,
    )
    if not args.no_embeddings_redirect:
        try:
            redirect.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("проброс эмбеддингов не запущен: %s", exc)
            redirect.error = repr(exc)

    gateway = GatewayServer(args.state_db, routerai_mcp=routerai_mcp)
    gateway.embeddings_redirect = redirect

    build = build_info()
    logger.info(
        "запущено: версия %s, git %s, дерево %s",
        build["version"],
        build["git_sha"] or "нет",
        "с незакоммиченными правками" if build["dirty"] else "чистое",
    )
    if build["dirty"]:
        logger.warning(
            "рабочее дерево отличается от последнего коммита: запущенный код "
            "не равен тегу — выпущенный wheel может отличаться от службы"
        )

    @gateway.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "build": build,
                "bases": len(gateway.bases),
                "services": {
                    name: {"online": svc.online, "bases": len(svc.bases)}
                    for name, svc in gateway.services.items()
                },
                "embeddings_redirect": redirect.status(),
                "routerai_mcp": routerai_mcp.status(),
            }
        )

    # Свой гейтвей — единственная точка входа в сети; сторожи локальных служб
    # здесь не нужны, поэтому Host/O-origin разрешаются любые.
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
        allowed_hosts=["*"],
        allowed_origins=["*"],
    )
    logger.info("гейтвей слушает http://%s:%d/mcp", args.host, args.port)
    gateway.run(
        transport="streamable-http",
        host=args.host,
        port=args.port,
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=security,
    )


if __name__ == "__main__":
    main()
