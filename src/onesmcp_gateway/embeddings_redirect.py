# -*- coding: utf-8 -*-
"""Прозрачный проброс локального порта эмбеддингов на GPU-хост.

Супервизор one-s-mcp выставляет службам
``ONESMCP_EMBEDDINGS_URL=http://127.0.0.1:<port_embeddings>`` и перезаписывает
внешние переменные окружения. Патчить бинарники нельзя: desktop проверяет
целостность ``.pyd``. Поэтому здесь используется готовый сетевой код
mitmproxy как библиотека (WinDivert/PyDivert, ``Redirect``, ``ClientServerMap``),
без запуска самого mitmproxy.

Порт берётся из ``state.db`` и перечитывается автоматически: если desktop
перегенерирует порты, фильтр WinDivert пересоздаётся без перезапуска гейтвея.
"""
from __future__ import annotations

import logging
import os
import select
import socket
import sqlite3
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

DEFAULT_TARGET = "http://onesmcp-embeddings:60174"


def read_embeddings_port(state_db: Path) -> int | None:
    """Текущий port_embeddings из state.db десктопа."""
    try:
        with sqlite3.connect(str(state_db), timeout=1) as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'port_embeddings'"
            ).fetchone()
        if row and row[0]:
            return int(row[0])
    except Exception as exc:  # noqa: BLE001
        logger.debug("не удалось прочитать port_embeddings: %s", exc)
    return None


def parse_target(url: str) -> tuple[str, int]:
    """Преобразовать http://host:port в (host, port)."""
    parts = urlsplit(url if "://" in url else "http://" + url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return host, port


class _Forwarder:
    """Минимальный TCP-форвардер с слушателем на эфемерном порту.

    Слушатель НЕ занимает port_embeddings: WinDivert меняет адрес назначения
    только уже идущих пакетов, поэтому desktop свободно выбирает свои порты.
    """

    def __init__(self, target: tuple[str, int]) -> None:
        self.target = target
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("0.0.0.0", 0))
        self.listener.listen(64)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=self._accept_loop, name="embeddings-forwarder", daemon=True
        )
        self.connections = 0
        self.last_error: str | None = None

    def start(self) -> None:
        self.thread.start()

    def _accept_loop(self) -> None:
        self.listener.settimeout(1)
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            threading.Thread(
                target=self._pump, args=(conn,), daemon=True
            ).start()

    def _pump(self, conn: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            upstream = socket.create_connection(self.target, timeout=10)
            socks = [conn, upstream]
            while not self.stop.is_set():
                readable, _, errored = select.select(socks, [], socks, 1)
                if errored or not readable:
                    break
                for sock in readable:
                    chunk = sock.recv(65536)
                    if not chunk:
                        return
                    (upstream if sock is conn else conn).sendall(chunk)
        except Exception as exc:  # noqa: BLE001
            self.last_error = repr(exc)
            logger.warning("проброс эмбеддингов -> %s:%d: %s", *self.target, exc)
        finally:
            conn.close()
            if upstream is not None:
                upstream.close()

    def close(self) -> None:
        self.stop.set()
        self.listener.close()


if sys.platform == "win32":
    from mitmproxy.platform.windows import Redirect, TcpConnectionTable, TransparentProxy
    from pydivert.consts import Direction

    class _LoopbackProxy(TransparentProxy):  # type: ignore[misc,valid-type]
        """Тот же механизм mitmproxy, но для петлевого 127.0.0.1-трафика.

        Оригинальный ``redirect_request`` инъецирует пакет как INBOUND и
        подменяет только dst — для loopback это не работает. Здесь дополнительно
        подменяется src на реальный локальный IP и пакет уходит в OUTBOUND;
        ответ возвращается к 127.0.0.1:<порт эмбеддингов>.
        """

        def __init__(self, embeddings_port: int, proxy_port: int) -> None:
            super().__init__(
                local=False,
                forward=False,
                proxy_port=proxy_port,
                filter=f"tcp.DstPort == {embeddings_port}",
            )
            # Узкий фильтр не требует проверки PID и API original-destination.
            self.local = Redirect(self.redirect_request, self.filter)
            self.api.server_close()  # API mitmproxy нам не нужен, порт 8085 свободен
            self.connections_table = TcpConnectionTable()
            self.packets_in = 0
            self.packets_out = 0
            self.pids: set[int] = set()
            self.last_pid: int | None = None

        def start(self) -> None:
            self.response.start()
            self.local.start()

        def shutdown(self) -> None:
            if self.local:
                self.local.shutdown()
            self.response.shutdown()

        def redirect_request(self, packet) -> None:  # type: ignore[no-untyped-def]
            self.packets_in += 1
            original = (packet.src_addr, packet.src_port)
            if original not in self.connections_table:
                self.connections_table.refresh()
            pid = self.connections_table.get(original, None)
            if pid:
                self.pids.add(pid)
                self.last_pid = pid
            client = (self.ipv4_address, packet.src_port)
            self.client_server_map[client] = (packet.dst_addr, packet.dst_port)
            packet.src_addr = self.ipv4_address
            packet.dst_addr = self.ipv4_address
            packet.dst_port = self.proxy_port
            packet.direction = Direction.OUTBOUND
            packet.recalculate_checksums()
            self.response.windivert.send(packet, recalculate_checksum=False)

        def redirect_response(self, packet) -> None:  # type: ignore[no-untyped-def]
            self.packets_out += 1
            client = (packet.dst_addr, packet.dst_port)
            try:
                src_addr, src_port = self.client_server_map[client]
            except KeyError:
                logger.debug("неизвестный ответ от прокси на %s:%d", *client)
            else:
                packet.src_addr = src_addr
                packet.src_port = src_port
                packet.dst_addr = "127.0.0.1"
                packet.recalculate_checksums()
            self.response.windivert.send(packet, recalculate_checksum=False)


class EmbeddingsRedirect:
    """Следит за port_embeddings и направляет его на GPU-хост."""

    def __init__(
        self,
        state_db: Path,
        target: str = DEFAULT_TARGET,
        poll_interval: float = 1.0,
    ) -> None:
        self.state_db = Path(state_db)
        self.target_url = target
        self.target = parse_target(target)
        self.poll_interval = poll_interval
        self._forwarder: _Forwarder | None = None
        self._proxy: object | None = None
        self._port: int | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._watch, name="embeddings-redirect-watch", daemon=True
        )
        self.error: str | None = None

    def start(self) -> "EmbeddingsRedirect":
        if sys.platform != "win32":
            logger.warning(
                "проброс эмбеддингов доступен только на Windows; "
                "на другой ОС задайте адрес GPU-службы в конфигурации приложения"
            )
            return self
        self._forwarder = _Forwarder(self.target)
        self._forwarder.start()
        self._thread.start()
        logger.info(
            "проброс эмбеддингов запущен: state.db=%s, цель=%s:%d, forwarder=%d",
            self.state_db,
            *self.target,
            self._forwarder.port,
        )
        return self

    def _watch(self) -> None:
        while not self._stop.is_set():
            port = read_embeddings_port(self.state_db)
            if port and port != self._port:
                self._apply(port)
            self._stop.wait(self.poll_interval)

    def _apply(self, port: int) -> None:
        with self._lock:
            assert self._forwarder is not None
            if self._proxy is not None:
                self._proxy.shutdown()  # type: ignore[attr-defined]
                self._proxy = None
            self._port = None
            try:
                proxy = _LoopbackProxy(port, self._forwarder.port)
                proxy.start()
            except Exception as exc:  # noqa: BLE001
                self.error = repr(exc)
                logger.warning("не удалось перехватывать порт %d: %s", port, exc)
            else:
                self._proxy = proxy
                self._port = port
                self.error = None
                logger.info(
                    "эмбеддинги: 127.0.0.1:%d -> %s:%d",
                    port,
                    *self.target,
                )

    def status(self) -> dict[str, object]:
        proxy = self._proxy
        forwarder = self._forwarder
        return {
            "supported": sys.platform == "win32",
            "active": proxy is not None,
            "port": self._port,
            "target": f"{self.target[0]}:{self.target[1]}",
            "forwarder_port": forwarder.port if forwarder else None,
            "connections": forwarder.connections if forwarder else 0,
            "packets_in": getattr(proxy, "packets_in", 0) if proxy else 0,
            "packets_out": getattr(proxy, "packets_out", 0) if proxy else 0,
            "last_pid": getattr(proxy, "last_pid", None) if proxy else None,
            "pids": sorted(getattr(proxy, "pids", ())) if proxy else [],
            "error": self.error,
        }

    def close(self) -> None:
        self._stop.set()
        if self._proxy is not None:
            self._proxy.shutdown()  # type: ignore[attr-defined]
        if self._forwarder is not None:
            self._forwarder.close()
