"""Логирование onesmcp-gateway в журнал событий Windows.

Источник ``onesmcp-gateway`` регистрируется в ``Application`` при установке
службы и при первом запуске с ``--event-log``. Секретов в сообщениях нет:
 сюда пишутся только сообщения Python-логирования гейтвея.
"""
from __future__ import annotations

import logging
import sys

EVENT_SOURCE = "onesmcp-gateway"

_WINDOWS = sys.platform == "win32"

if _WINDOWS:
    import win32api
    import win32con
    import win32evtlog
    import win32evtlogutil

    _TYPES = {
        logging.DEBUG: win32evtlog.EVENTLOG_INFORMATION_TYPE,
        logging.INFO: win32evtlog.EVENTLOG_INFORMATION_TYPE,
        logging.WARNING: win32evtlog.EVENTLOG_WARNING_TYPE,
        logging.ERROR: win32evtlog.EVENTLOG_ERROR_TYPE,
        logging.CRITICAL: win32evtlog.EVENTLOG_ERROR_TYPE,
    }
else:  # pragma: no cover - модуль используется только на Windows
    _TYPES = {}


def register_source(source: str = EVENT_SOURCE) -> None:
    """Зарегистрировать источник в ``Application``, если его ещё нет."""
    if not _WINDOWS:
        return
    key = (
        "SYSTEM\\CurrentControlSet\\Services\\EventLog\\Application\\" + source
    )
    try:
        handle = win32api.RegOpenKeyEx(
            win32con.HKEY_LOCAL_MACHINE, key, 0, win32con.KEY_READ
        )
    except win32api.error:
        win32evtlogutil.AddSourceToRegistry(source, eventLogType="Application")
    else:
        win32api.RegCloseKey(handle)


def report(message: str, level: int = logging.INFO) -> None:
    """Одно сообщение от имени службы (для событий старта/остановки)."""
    if not _WINDOWS:
        return
    register_source()
    win32evtlogutil.ReportEvent(
        EVENT_SOURCE,
        1,
        eventType=_TYPES.get(level, win32evtlog.EVENTLOG_INFORMATION_TYPE),
        strings=(message,),
    )


class WindowsEventLogHandler(logging.Handler):
    """Handler, пишущий записи Python-логирования в ``Application``."""

    def __init__(self, source: str = EVENT_SOURCE) -> None:
        super().__init__()
        register_source(source)
        self.source = source

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            win32evtlogutil.ReportEvent(
                self.source,
                1,
                eventType=_TYPES.get(
                    record.levelno, win32evtlog.EVENTLOG_INFORMATION_TYPE
                ),
                strings=(message,),
            )
        except Exception:  # noqa: BLE001
            self.handleError(record)


def configure(level: str = "INFO") -> None:
    """Перенаправить весь лог гейтвея в журнал событий Windows."""
    handler = WindowsEventLogHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # Опрос /stats и access-логи uvicorn не должны забивать журнал.
    for noisy in ("uvicorn.access", "httpx", "httpx2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
