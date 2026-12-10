"""Проброс настоящего клиента в службу эмбеддингов: заголовки и их безопасность.

Перехват порта — единственное звено, которое видит приложение-клиента. Здесь
проверяется, что эти данные доходят до службы заголовками и что вредное или
некорректное значение из сети не ломает местное звено: отказ локальной службы
дорогой — цепочка уходит на платный RouterAI.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from onesmcp_gateway.client_meta import (
    IP_LIMIT,
    USER_AGENT_LIMIT,
    ClientMeta,
    current_client,
    header_safe,
    reset_client,
    set_client,
)
from onesmcp_gateway.providers import LocalConfig, LocalEmbeddingsProvider


class _HeaderRecorder(BaseHTTPRequestHandler):
    """Заменитель службы эмбеддингов: запоминает заголовки и отвечает векторы."""

    received: ClassVar[dict[str, str]] = {}

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        payload_body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).received = {
            key.lower(): value for key, value in self.headers.items()
        }
        payload = json.dumps(
            {"vectors": [[0.0] for _ in payload_body.get("texts", [])]}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args: object) -> None:
        return


@pytest.fixture
def service(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    _HeaderRecorder.received = {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HeaderRecorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _provider(port: int) -> LocalEmbeddingsProvider:
    return LocalEmbeddingsProvider(LocalConfig(base_url=f"http://127.0.0.1:{port}"))


def test_client_meta_is_cleaned_for_http_headers():
    meta = ClientMeta(
        ip="203.0.113.9\r\nX-Injected: 1", user_agent="1.2.3\r\nX-Injected: 1"
    )
    assert "\r" not in meta.ip and "\n" not in meta.ip
    assert "\r" not in meta.user_agent and "\n" not in meta.user_agent

    # Не-ASCII в заголовке HTTP/1.1 не перевозится: убирается, а не рвёт запрос.
    assert ClientMeta(user_agent="кириллица/1.0").user_agent == "/1.0"

    assert len(ClientMeta(ip="1" * 500).ip) == IP_LIMIT
    assert len(ClientMeta(user_agent="u" * 999).user_agent) == USER_AGENT_LIMIT
    assert header_safe("  app/1  ", 64) == "app/1"


def test_client_context_is_set_and_reset():
    assert current_client() is None
    token = set_client(ClientMeta(ip="192.0.2.7", user_agent="app"))
    assert current_client() == ClientMeta(ip="192.0.2.7", user_agent="app")
    reset_client(token)
    assert current_client() is None


def test_request_without_client_context(service):
    """Без перехвата служба видит стандартного клиента, а не выдуманный IP."""
    assert current_client() is None
    assert _provider(service).embeddings(["текст"]) == [[0.0]]
    assert "x-forwarded-for" not in _HeaderRecorder.received
    assert "python-urllib" in _HeaderRecorder.received["user-agent"].lower()


def test_request_carries_the_real_client(service):
    token = set_client(ClientMeta(ip="203.0.113.9", user_agent="one-s-mcp/1.2.5"))
    try:
        assert _provider(service).embeddings(["текст"]) == [[0.0]]
    finally:
        reset_client(token)

    assert _HeaderRecorder.received["x-forwarded-for"] == "203.0.113.9"
    assert _HeaderRecorder.received["user-agent"] == "one-s-mcp/1.2.5"


def test_hostile_user_agent_does_not_break_the_local_leg(service):
    """CRLF в User-Agent не должен ронять местное звено и уводить на RouterAI."""
    token = set_client(ClientMeta(ip="203.0.113.9", user_agent="app/1\r\nX-Injected: 1"))
    try:
        vectors = _provider(service).embeddings(["текст"])
    finally:
        reset_client(token)

    assert vectors == [[0.0]]
    # Заголовок-сочинение не приехал: значение стало одной строкой.
    assert "x-injected" not in _HeaderRecorder.received
    assert _HeaderRecorder.received["user-agent"] == "app/1X-Injected: 1"
