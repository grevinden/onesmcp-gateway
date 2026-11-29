"""Windows-служба onesmcp-gateway.

Служба не держит сам MCP-сервер в своём процессе: uvicorn запускается внутри
``MCPServer.run()`` и не отдаёт объект для корректной остановки. Поэтому служба
запускает гейтвей дочерним процессом, ведёт его журнал в журнал событий Windows
и перезапускает при аварийном завершении. Конфигурация (без секретов) лежит в
``%PROGRAMDATA%\\onesmcp-gateway\\service.json``; токены читаются из окружения.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import sysconfig
import threading
from pathlib import Path
from typing import Any

from .config import default_state_db
from .eventlog import register_source, report

SERVICE_NAME = "onesmcp-gateway"
SERVICE_DISPLAY = "one-s-mcp Gateway"
SERVICE_DESCRIPTION = (
    "MCP-гейтвей к локальным службам one-s-mcp с расчётом эмбеддингов "
    "через OpenAI-совместимый API RouterAI и аналитическим MCP RouterAI"
)
CONFIG_PATH = Path(
    os.environ.get("PROGRAMDATA", r"C:\ProgramData")
) / "onesmcp-gateway" / "service.json"
SERVICE_KEY = rf"SYSTEM\CurrentControlSet\Services\{SERVICE_NAME}"

if sys.platform == "win32":
    import win32api
    import win32con
    import win32service
    import win32serviceutil


def save_config(config: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def gateway_python() -> str:
    """Интерпретатор для дочернего процесса, а не сам ``pythonservice.exe``.

    Внутри службы ``sys.executable`` указывает на ``pythonservice.exe``, который
    умеет только ``-debug``/``-install`` и не запускает модули через ``-m``.
    """
    candidates = [
        Path(sys.prefix) / "Scripts" / "python.exe",
        Path(sys.prefix) / "python.exe",
        Path(sys.base_prefix) / "python.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def build_command(config: dict[str, Any]) -> list[str]:
    """Команда дочернего процесса; секретов в ней нет.

    В файле конфигурации лежит только путь к ``state.db``. Всё остальное
    гейтвей читает из окружения службы: смена настроек не требует переустановки.
    Явные поля конфига, если они есть, добавляются как аргументы.
    """
    command = [
        gateway_python(),
        "-m",
        "onesmcp_gateway.server",
        "--event-log",
        "--state-db",
        str(config["state_db"]),
    ]
    for flag, key in (
        ("--host", "host"),
        ("--port", "port"),
        ("--log-level", "log_level"),
        ("--embeddings-target", "embeddings_target"),
        ("--redirect-poll", "redirect_poll"),
    ):
        value = config.get(key)
        if value not in (None, ""):
            command.extend((flag, str(value)))
    return command


def _child_environment() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def service_environment() -> list[str]:
    """Переменные среды службы: без секретов, только пути импорта и PATH.

    ``pythonservice.exe`` — встроенный Python и не обрабатывает ``.pth``,
    поэтому ``pywin32.pth`` и editable-установку надо прописать явно.
    Иначе служба падает с 1053 и в журнале ``Python Service`` видно
    ``ModuleNotFoundError: No module named 'servicemanager'``.
    """
    site_packages = Path(sysconfig.get_paths()["purelib"])
    python_paths: list[Path] = [Path(__file__).resolve().parents[1]]
    for relative in ("", "win32", "win32/lib", "pythonwin"):
        candidate = site_packages / relative
        if candidate.is_dir():
            python_paths.append(candidate)
    seen: list[str] = []
    for path in python_paths:
        text = str(path)
        if text not in seen:
            seen.append(text)

    windir = os.environ.get("WINDIR", r"C:\Windows")
    search_paths = [
        str(Path(sys.executable).parent),
        str(Path(sys.prefix)),
        str(Path(sys.base_prefix)),
        str(Path(windir) / "system32"),
        windir,
    ]
    seen_paths: list[str] = []
    for path in search_paths:
        if path and path not in seen_paths:
            seen_paths.append(path)

    return [
        "PATH=" + ";".join(seen_paths),
        "PYTHONPATH=" + ";".join(seen),
        "PYTHONIOENCODING=utf-8",
    ]


def configure_service_environment() -> None:
    """Записать PYTHONPATH/PATH в реестр службы (только на Windows)."""
    if sys.platform != "win32":  # pragma: no cover
        return
    key = win32api.RegCreateKey(win32con.HKEY_LOCAL_MACHINE, SERVICE_KEY)
    try:
        win32api.RegSetValueEx(
            key,
            "Environment",
            0,
            win32con.REG_MULTI_SZ,
            service_environment(),
        )
    finally:
        win32api.RegCloseKey(key)


if sys.platform == "win32":

    class GatewayService(win32serviceutil.ServiceFramework):  # type: ignore[misc]
        _svc_name_ = SERVICE_NAME
        _svc_display_name_ = SERVICE_DISPLAY
        _svc_description_ = SERVICE_DESCRIPTION

        def __init__(self, args: Any) -> None:
            super().__init__(args)
            self.stop_event = threading.Event()
            self.child: subprocess.Popen[bytes] | None = None

        def SvcDoRun(self) -> None:
            register_source()
            self.ReportServiceStatus(win32service.SERVICE_START_PENDING)
            report("служба one-s-mcp-gateway запускается", logging.INFO)
            self.ReportServiceStatus(win32service.SERVICE_RUNNING)
            while not self.stop_event.is_set():
                try:
                    command = build_command(load_config())
                    report("запуск гейтвея: " + " ".join(command), logging.INFO)
                    self.child = subprocess.Popen(
                        command,
                        env=_child_environment(),
                        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                    )
                    code = self.child.wait()
                    if self.stop_event.is_set():
                        break
                    report(
                        f"гейтвей завершился с кодом {code}; повтор через 5 секунд",
                        logging.WARNING,
                    )
                except Exception as exc:  # noqa: BLE001
                    report(f"ошибка запуска гейтвея: {exc!r}", logging.ERROR)
                self.stop_event.wait(5)
            # STOPPED сообщает SCM сам ServiceFramework после возврата из SvcDoRun.

        def SvcStop(self) -> None:
            try:
                self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            except Exception as exc:  # noqa: BLE001
                # SCM уже отцепил сессию службы (ошибка 6 после сбоя запуска или
                # переустановки): остановить это не мешает, а traceback в журнале
                # только маскирует настоящие проблемы.
                report(f"STOPPED не сообщён в SCM: {exc!r}", logging.WARNING)
            report("остановка службы one-s-mcp-gateway", logging.INFO)
            self.stop_event.set()
            child = self.child
            if child is not None and child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            # STOPPED сообщает SCM сам ServiceFramework после возврата из SvcDoRun.


def _install_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m onesmcp_gateway.winservice",
        description="Установка и управление службой Windows onesmcp-gateway",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    install = sub.add_parser("install", help="установить службу с автозапуском")
    install.add_argument(
        "--state-db",
        default=str(default_state_db()),
        help="путь к state.db десктопа; остальные настройки читаются из окружения",
    )
    for command in ("remove", "start", "stop", "restart", "status"):
        sub.add_parser(command)
    return parser


def main(argv: list[str] | None = None) -> None:
    if sys.platform != "win32":  # pragma: no cover
        raise SystemExit("служба Windows поддерживается только на Windows")
    args = _install_parser().parse_args(argv)
    if args.command == "install":
        config = {"state_db": str(Path(args.state_db).resolve())}
        save_config(config)
        register_source()
        # При запуске через `-m` модуль называется __main__, и штатный
        # GetServiceClassString пишет в реестр путь к файлу вместо имени модуля.
        module_name = __package__ or "onesmcp_gateway"
        class_string = f"{module_name}.winservice.{GatewayService.__name__}"
        win32serviceutil.InstallService(
            class_string,
            SERVICE_NAME,
            SERVICE_DISPLAY,
            description=SERVICE_DESCRIPTION,
            startType=win32service.SERVICE_AUTO_START,
        )
        configure_service_environment()
        print(f"служба {SERVICE_NAME} установлена; конфиг: {CONFIG_PATH}")
    elif args.command == "remove":
        win32serviceutil.RemoveService(SERVICE_NAME)
        print(f"служба {SERVICE_NAME} удалена")
    elif args.command == "start":
        win32serviceutil.StartService(SERVICE_NAME)
    elif args.command == "stop":
        win32serviceutil.StopService(SERVICE_NAME)
    elif args.command == "restart":
        win32serviceutil.RestartService(SERVICE_NAME)
    elif args.command == "status":
        state = win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1]
        names = {
            win32service.SERVICE_STOPPED: "STOPPED",
            win32service.SERVICE_START_PENDING: "START_PENDING",
            win32service.SERVICE_STOP_PENDING: "STOP_PENDING",
            win32service.SERVICE_RUNNING: "RUNNING",
        }
        print(names.get(state, str(state)))


if __name__ == "__main__":
    main()
