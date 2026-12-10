"""Перехват порта эмбеддингов one-s-mcp и маршрутизация на RouterAI.

Супервизор one-s-mcp выставляет службам
``ONESMCP_EMBEDDINGS_URL=http://127.0.0.1:<port_embeddings>`` и перезаписывает
внешние переменные окружения. Патчить бинарники нельзя: desktop проверяет
целостность ``.pyd``. Поэтому здесь используется готовый сетевой код
mitmproxy как библиотека (WinDivert/PyDivert, ``Redirect``, ``ClientServerMap``),
без запуска самого mitmproxy.

Перехваченный HTTP-трафик разбирается и превращается в вызовы OpenAI-совместимого
API RouterAI:

* ``/encode`` → ``POST /v1/embeddings``;
* ``/encode_hybrid`` → тот же dense-вектор, sparse-части по умолчанию пусты;
* ``/rerank`` → ``POST /v1/rerank``;
* ``/stats`` → синтетический снимок с признаком ускоренного расчёта.

Порт берётся из ``state.db`` и перечитывается автоматически: если desktop
перегенерирует порты, фильтр WinDivert пересоздаётся без перезапуска гейтвея.

Запрос с заголовком ``X-Gateway-Passthrough`` перехват не обслуживает сам:
гейтвей пробрасывает его как есть на ``127.0.0.1:<port_embeddings>`` своими
пакетами (фильтр пропускает трафик собственного PID) — прямый путь к родной
службе one-s-mcp, пока она запущена. Супервизор десктопа поднимает службу по
своим потребностям и трафика порта для этого не видит: если слушателя нет,
первая неудачная попытка повторяется один раз, затем честный 502.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from . import __version__
from .client_meta import ClientMeta, reset_client, set_client
from .routerai import ProviderError, RouterAIProvider

if TYPE_CHECKING:
    # Только для аннотаций: providers импортирует этот модуль, обратный
    # рантайм-импорт замкнул бы цикл.
    from .providers import LocalEmbeddingsProvider

logger = logging.getLogger(__name__)

# Адрес первого звена по умолчанию; переопределяется ONESMCP_EMBEDDINGS_TARGET
# (допустимы https, путь-префикс и Basic-авторизация).
DEFAULT_TARGET = "http://onesmcp-embeddings:60174"

# Разрешающий заголовок проброса: запрос с ним уходит как есть родной службе
# one-s-mcp на port_embeddings. Пакеты самого гейтвея проходят фильтр WinDivert
# без подмены, поэтому обращение доходит до её слушателя; остальные клиенты
# порта по-прежнему обслуживает цепочка. Разбудить спящую службу снаружи
# нельзя — супервизор поднимает её сам и трафика порта не видит.
PASS_HEADER = "X-Gateway-Passthrough"
PASSTHROUGH_TIMEOUT = 30.0
# Слушатель мог ещё не подняться (службу только что запустил супервизор):
# даём ему немного времени и повторяем попытку один раз.
PASSTHROUGH_WAKE_RETRY = 3.0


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


# Сторож родной службы: перехват отвечает на порту всегда, поэтому без пробы
# смерть локальной ноги (sparse-веса bge-m3) видна только по упавшему запросу.
NATIVE_PROBE_INTERVAL = 60.0
NATIVE_PROBE_TIMEOUT = 2.0


def probe_native(port: int, timeout: float = NATIVE_PROBE_TIMEOUT) -> bool:
    """Ответить, слушает ли сейчас родная служба эмбеддингов (GET /stats).

    Собственные пакеты гейтвея проходят фильтр перехвата без подмены, поэтому
    проба честно доходит до службы; недоступная служба даёт OSError.
    """
    try:
        with urlopen(f"http://127.0.0.1:{port}/stats", timeout=timeout) as response:
            return 200 <= response.status < 500
    except HTTPError:
        # Маршрута нет или он ответил ошибкой — служба всё равно жива.
        return True
    except OSError:
        return False


def parse_target(url: str) -> tuple[str, int]:
    """Преобразовать http://host:port в (host, port)."""
    parts = urlsplit(url if "://" in url else "http://" + url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return host, port


class _EmbeddingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        provider: RouterAIProvider | LocalEmbeddingsProvider,
        local_port: Callable[[], int | None],
    ) -> None:
        super().__init__(address, _EmbeddingHandler)
        self.provider = provider
        self.local_port = local_port
        self.lock = threading.Lock()
        self.requests = 0
        self.provider_calls = 0
        self.errors = 0
        self.passthrough_requests = 0
        self.last_error: str | None = None
        # Признаки живой индексации. В настоящей службе эмбеддингов держателя
        # замка называет сам вызвавший: bulk=True → indexing, иначе search
        # (mcp_embeddings/engine.py, _who_takes). Здесь те же метки берутся из
        # поля bulk запроса /encode и /encode_hybrid.
        self.bulk_requests = 0
        self.search_requests = 0
        self.in_flight_bulk = 0
        self.in_flight_search = 0
        self.last_request_at: str | None = None
        self.last_batch_texts = 0

    def note_arrival(self) -> None:
        with self.lock:
            self.requests += 1

    def note_batch(self, *, bulk: bool, texts: int) -> None:
        with self.lock:
            if bulk:
                self.bulk_requests += 1
                self.in_flight_bulk += 1
            else:
                self.search_requests += 1
                self.in_flight_search += 1
            self.last_request_at = datetime.now(UTC).isoformat()
            self.last_batch_texts = texts

    def finish_batch(self, *, bulk: bool) -> None:
        with self.lock:
            if bulk:
                self.in_flight_bulk = max(0, self.in_flight_bulk - 1)
            else:
                self.in_flight_search = max(0, self.in_flight_search - 1)

    def busy_with(self) -> str | None:
        """Метка держателя замка для /stats и /health."""
        with self.lock:
            if self.in_flight_bulk:
                return "indexing"
            if self.in_flight_search:
                return "search"
            return None


class _EmbeddingHandler(BaseHTTPRequestHandler):
    """HTTP-часть подменённого адреса: говорит протоколом службы эмбеддингов."""

    protocol_version = "HTTP/1.1"
    server_version = f"onesmcp-gateway/{__version__}"

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("embeddings http: " + fmt, *args)

    def _read_raw(self) -> bytes:
        encoding = self.headers.get("Content-Encoding", "").strip().lower()
        transfer = self.headers.get("Transfer-Encoding", "").strip().lower()
        if "chunked" in transfer:
            chunks: list[bytes] = []
            while True:
                line = self.rfile.readline().strip()
                try:
                    size = int(line.split(b";", 1)[0], 16)
                except ValueError:
                    raise ProviderError(
                        "неверная chunked-раскладка тела", code="bad_request"
                    ) from None
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            raw = b"".join(chunks)
        else:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise ProviderError("неверный Content-Length", code="bad_request") from None
            raw = self.rfile.read(length) if length else b""
        if encoding == "gzip":
            try:
                raw = gzip.decompress(raw)
            except (OSError, EOFError) as exc:
                # обрезанный поток gzip.decompress отвергает EOFError'ом, а он
                # не наследник OSError: без пары здесь прилетал 500 gateway_error
                raise ProviderError(
                    f"сжатое тело не разжалось: {exc}", code="bad_request"
                ) from None
        return raw

    def _read_body(self) -> dict[str, Any]:
        raw = self._read_raw()
        try:
            obj = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProviderError(f"плохой JSON-запрос: {exc}", code="bad_request") from None
        if not isinstance(obj, dict):
            raise ProviderError("плохой JSON-запрос", code="bad_request")
        return obj

    @staticmethod
    def _texts(obj: dict[str, Any]) -> list[str]:
        texts = obj.get("texts")
        if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
            raise ProviderError("плохой JSON-запрос: texts", code="bad_request")
        return texts

    @staticmethod
    def _bulk(obj: dict[str, Any]) -> bool:
        """Поле bulk обязано быть булевым, как в оригинале (protocol.parse_encode).

        Молчаливое ``bool(...)`` опасно: строка "false" стала бы True, и
        поисковый запрос был бы засчитан как индексация.
        """
        bulk = obj.get("bulk", True)
        if not isinstance(bulk, bool):
            raise ProviderError("плохой JSON-запрос: bulk", code="bad_request")
        return bulk

    def _send(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _passthrough(self, body: bytes | None) -> None:
        """Отправить запрос как есть родной службе эмбеддингов (PASS_HEADER).

        Идёт от PID гейтвея — фильтр WinDivert пропускает такие пакеты без
        подмены, обращение доходит до port_embeddings и супервизор десктопа
        поднимает службу на-demand. Ответ отдаётся клиенту без изменений.
        """
        server = self.server
        port = server.local_port()
        if not port:
            self._send(
                {"error": "port_embeddings неизвестен — проброс невозможен",
                 "code": "upstream_unknown"},
                503,
            )
            return
        target = f"http://127.0.0.1:{port}{urlsplit(self.path).path}"
        query = urlsplit(self.path).query
        if query:
            target += f"?{query}"
        headers: dict[str, str] = {}
        content_type = self.headers.get("Content-Type")
        if content_type:
            headers["Content-Type"] = content_type
        for attempt in (1, 2):
            request = Request(target, data=body, headers=headers, method=self.command)
            try:
                with urlopen(request, timeout=PASSTHROUGH_TIMEOUT) as response:
                    status = response.status
                    payload = response.read()
                    reply_type = response.headers.get(
                        "Content-Type", "application/json; charset=utf-8"
                    )
            except HTTPError as exc:
                status = exc.code
                payload = exc.read()
                reply_type = exc.headers.get(
                    "Content-Type", "application/json; charset=utf-8"
                )
            except OSError as exc:
                if attempt == 1:
                    time.sleep(PASSTHROUGH_WAKE_RETRY)
                    continue
                self._send(
                    {"error": f"родная служба не отвечает: {exc}",
                     "code": "upstream_unreachable"},
                    502,
                )
                return
            break
        with server.lock:
            server.passthrough_requests += 1
        logger.debug("проброс к родной службе: %s %s -> %d", self.command, target, status)
        self.send_response(status)
        self.send_header("Content-Type", reply_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.headers.get(PASS_HEADER):
            self._passthrough(None)
            return
        path = urlsplit(self.path).path
        if path in {"/stats", "/health"}:
            stats = dict(self.server.provider.stats())
            # Десктоп читает /stats и показывает причину отказа смыслового поиска.
            # Метка держателя обязана быть честной: настоящая служба называет
            # bulk «indexing», а запрос поиска — «search».
            busy = self.server.busy_with()
            # Собственная работа важнее чужой, но если этот гейтвей сейчас
            # ничего не считает, честно показываем занятость звена: башня
            # может индексировать базу другого клиента, и поиск подождёт.
            if busy is None:
                busy = stats.get("busy_with")
            stats["busy_with"] = busy
            stats["embeddings_busy"] = busy
            self._send(stats)
        else:
            self._send({"error": "не найдено"}, 404)

    @staticmethod
    def _rerank_group(obj: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
        query = obj.get("query")
        candidates = obj.get("candidates")
        if not isinstance(query, str) or not isinstance(candidates, list):
            raise ProviderError("плохой JSON-запрос: rerank", code="bad_request")
        pairs: list[tuple[str, str]] = []
        for item in candidates:
            if (
                not isinstance(item, (list, tuple))
                or len(item) != 2
                or not isinstance(item[0], str)
                or not isinstance(item[1], str)
            ):
                # Ключ кандидата — строка во всех звеньях цепочки: служба требует
                # tuple[str, str] (pydantic число не приводит), RouterAI и локальная
                # служба возвращают оценки, keyed строкой. Числовой ключ здесь молча
                # ломал только башню (400), и цепочка уходила за платный RouterAI.
                raise ProviderError(
                    "плохой JSON-запрос: rerank, ключ кандидата должен быть строкой",
                    code="bad_request",
                )
            pairs.append((item[0], item[1]))
        return query, pairs

    def do_POST(self) -> None:
        """Перехваченный расчёт: запомнить клиента для телеметрии звена."""
        token = set_client(
            ClientMeta(
                ip=self.client_address[0],
                user_agent=self.headers.get("User-Agent", ""),
            )
        )
        try:
            self._handle_post()
        finally:
            reset_client(token)

    def _handle_post(self) -> None:
        if self.headers.get(PASS_HEADER):
            # тело читаем до разбора веток, поэтому отказ чтения обязан получить
            # тот же 400, что и штатный путь, а не оборвать соединение трейсбеком
            try:
                raw = self._read_raw()
            except ProviderError as exc:
                self.server.errors += 1
                self.server.last_error = str(exc)
                status = 400 if exc.code == "bad_request" else 503
                self._send({"error": str(exc), "code": exc.code}, status)
                return
            self._passthrough(raw)
            return
        path = urlsplit(self.path).path
        server = self.server
        server.note_arrival()
        noted = False
        bulk = True
        try:
            obj = self._read_body()
            if path == "/encode":
                texts = self._texts(obj)
                # В original-схеме EncodeRequest.bulk по умолчанию true, но его
                # можно явно выключить — тогда это поисковый вызов.
                bulk = self._bulk(obj)
                server.note_batch(bulk=bulk, texts=len(texts))
                noted = True
                vectors = server.provider.embeddings(texts)
                server.provider_calls += 1
                self._send({"vectors": vectors})
                return

            if path == "/encode_hybrid":
                texts = self._texts(obj)
                batch_size = obj.get("batch_size", 64)
                if not isinstance(batch_size, int) or isinstance(batch_size, bool):
                    batch_size = 64
                bulk = self._bulk(obj)
                server.note_batch(bulk=bulk, texts=len(texts))
                noted = True

                vectors = server.provider.hybrid(texts, batch_size, bulk)
                server.provider_calls += 1
                self._send({"vectors": vectors})
                return

            if path == "/rerank":
                bulk = False
                server.note_batch(bulk=bulk, texts=0)
                noted = True
                if "groups" in obj:
                    raw_groups = obj.get("groups")
                    if not isinstance(raw_groups, list):
                        raise ProviderError("плохой JSON-запрос: groups", code="bad_request")
                    groups = [self._rerank_group(group) for group in raw_groups]
                    scores = server.provider.rerank(groups)
                    server.provider_calls += len(groups)
                    self._send({"scores": scores, "available": True})
                else:
                    groups = [self._rerank_group(obj)]
                    scores = server.provider.rerank(groups)
                    server.provider_calls += 1
                    self._send(
                        {
                            "scores": scores[0] if scores else {},
                            "available": True,
                        }
                    )
                return

            self._send({"error": "не найдено"}, 404)
        except ProviderError as exc:
            server.errors += 1
            server.last_error = str(exc)
            status = 400 if exc.code == "bad_request" else 503
            self._send({"error": str(exc), "code": exc.code}, status)
        except Exception as exc:
            server.errors += 1
            server.last_error = repr(exc)
            logger.exception("ошибка обработки запроса эмбеддингов")
            self._send({"error": repr(exc), "code": "gateway_error"}, 500)
        finally:
            if noted:
                server.finish_batch(bulk=bulk)


if sys.platform == "win32":
    from mitmproxy.platform.windows import (
        Redirect,
        TcpConnectionTable,
        TransparentProxy,
    )
    from pydivert.consts import Direction

    class _LoopbackProxy(TransparentProxy):  # type: ignore[misc,valid-type]
        """Тот же механизм mitmproxy, но для петлевого 127.0.0.1-трафика.

        Оригинальный ``redirect_request`` инъецирует пакет как INBOUND и
        подменяет только dst — для loopback это не работает. Здесь дополнительно
        подменяется src на реальный локальный IP и пакет уходит в OUTBOUND;
        ответ возвращается к 127.0.0.1:<порт эмбеддингов>.

        Пакеты самого gateway (локальный запрос sparse-весов) проходят без
        подмены: иначе он попал бы в собственный перехват.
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
            self.own_packets = 0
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
            original = (packet.src_addr, packet.src_port)
            if original not in self.connections_table:
                self.connections_table.refresh()
            pid = self.connections_table.get(original, None)
            if pid:
                self.pids.add(pid)
                self.last_pid = pid
            if pid == os.getpid():
                # Наш собственный запрос к локальной службе sparse-весов.
                self.own_packets += 1
                self.response.windivert.send(packet, recalculate_checksum=False)
                return
            self.packets_in += 1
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
    """Следит за port_embeddings и отдаёт его запросы выбранному провайдеру."""

    def __init__(
        self,
        state_db: Path,
        provider: Any,
        poll_interval: float = 1.0,
        selection_reason: str = "",
    ) -> None:
        self.state_db = Path(state_db)
        self.provider = provider
        self.selection_reason = selection_reason
        self.poll_interval = poll_interval
        self._router: _EmbeddingHTTPServer | None = None
        self._proxy: object | None = None
        self._port: int | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._watch, name="embeddings-redirect-watch", daemon=True
        )
        self.native_probe_interval = NATIVE_PROBE_INTERVAL
        self.native_online: bool | None = None
        self.native_checked_at: str | None = None
        self._probe_thread = threading.Thread(
            target=self._probe_loop, name="embeddings-native-probe", daemon=True
        )
        self.error: str | None = None

    def start(self) -> EmbeddingsRedirect:
        if sys.platform != "win32":
            self.error = "перехват доступен только на Windows"
            logger.warning(self.error)
            return self
        if not self.provider.config.configured:
            self.error = "провайдер эмбеддингов не настроен — перехват не включён"
            logger.warning(self.error)
            return self
        self._router = _EmbeddingHTTPServer(
            ("0.0.0.0", 0),
            self.provider,
            local_port=lambda: self._port,
        )
        threading.Thread(
            target=self._router.serve_forever,
            name="embeddings-router-http",
            daemon=True,
        ).start()
        self._thread.start()
        self._probe_thread.start()
        logger.info(
            "перехват эмбеддингов запущен: state.db=%s, провайдер=%s (%s), HTTP=%d",
            self.state_db,
            self.provider.name,
            self.selection_reason,
            self._router.server_address[1],
        )
        return self

    def _watch(self) -> None:
        while not self._stop.is_set():
            port = read_embeddings_port(self.state_db)
            if port and port != self._port:
                self._apply(port)
            self._stop.wait(self.poll_interval)

    def _probe_loop(self) -> None:
        """Сторож родной службы: её смерть не должна остаться незамеченной.

        Перехват отвечает на порту всегда, и по трафику не видно, что локальная
        нога (sparse-веса bge-m3 и локальный rerank) мертва. Проба идёт от PID
        гейтвея и при живом слушателе доходит до него; переходы пишутся в журнал.
        """
        while not self._stop.is_set():
            port = read_embeddings_port(self.state_db)
            if port:
                online = probe_native(port)
                previous = self.native_online
                self.native_online = online
                self.native_checked_at = datetime.now(UTC).isoformat(
                    timespec="seconds"
                )
                if previous is None or previous != online:
                    if online:
                        logger.info(
                            "родная служба эмбеддингов на %d доступна", port
                        )
                    else:
                        logger.warning(
                            "родная служба эмбеддингов на %d недоступна: "
                            "sparse-веса гибридного поиска и локальный rerank "
                            "не работают, цепочка обходится звеньями выше",
                            port,
                        )
            self._stop.wait(self.native_probe_interval)

    def _apply(self, port: int) -> None:
        with self._lock:
            assert self._router is not None
            if self._proxy is not None:
                self._proxy.shutdown()  # type: ignore[attr-defined]
                self._proxy = None
            self._port = None
            try:
                proxy = _LoopbackProxy(port, self._router.server_address[1])
                proxy.start()
            except Exception as exc:  # noqa: BLE001
                self.error = repr(exc)
                logger.warning("не удалось перехватывать порт %d: %s", port, exc)
            else:
                self._proxy = proxy
                self._port = port
                self.error = None
                logger.info(
                    "эмбеддинги: 127.0.0.1:%d -> %s", port, self.provider.name
                )

    def status(self) -> dict[str, object]:
        proxy = self._proxy
        router = self._router
        report: dict[str, object] = {
            "supported": sys.platform == "win32",
            "active": proxy is not None,
            "port": self._port,
            "provider": self.provider.status(),
            "selection_reason": self.selection_reason,
            "native": {
                "online": self.native_online,
                "checked_at": self.native_checked_at,
            },
            "busy_with": None,
            "bulk_requests": 0,
            "search_requests": 0,
            "last_request_at": None,
            "last_batch_texts": 0,
            "error": self.error,
        }
        if router is not None:
            report.update(
                {
                    "http_port": router.server_address[1],
                    "requests": router.requests,
                    "provider_calls": router.provider_calls,
                    "errors": router.errors,
                    "passthrough_requests": router.passthrough_requests,
                    "last_error": router.last_error,
                    # Счётчики живут в HTTP-роутере: именно он видит поле bulk.
                    "busy_with": router.busy_with(),
                    "bulk_requests": router.bulk_requests,
                    "search_requests": router.search_requests,
                    "last_request_at": router.last_request_at,
                    "last_batch_texts": router.last_batch_texts,
                }
            )
        if proxy is not None:
            report.update(
                {
                    "packets_in": proxy.packets_in,  # type: ignore[attr-defined]
                    "packets_out": proxy.packets_out,  # type: ignore[attr-defined]
                    "own_packets": proxy.own_packets,  # type: ignore[attr-defined]
                    "last_pid": proxy.last_pid,  # type: ignore[attr-defined]
                    "pids": sorted(proxy.pids),  # type: ignore[attr-defined]
                }
            )
        return report

    def close(self) -> None:
        self._stop.set()
        if self._proxy is not None:
            self._proxy.shutdown()  # type: ignore[attr-defined]
        if self._router is not None:
            self._router.shutdown()
            self._router.server_close()
