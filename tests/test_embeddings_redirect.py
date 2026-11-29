"""Проверки проброса эмбеддингов, не требующие WinDivert и прав администратора."""

from __future__ import annotations

import socket
import sqlite3
import threading

from onesmcp_gateway.embeddings_redirect import (
    DEFAULT_TARGET,
    _Forwarder,
    parse_target,
    read_embeddings_port,
)


def test_parse_target():
    assert parse_target(DEFAULT_TARGET) == ("onesmcp-embeddings", 60174)
    assert parse_target("http://tower.local:1234") == ("tower.local", 1234)
    assert parse_target("192.168.1.90:60174") == ("192.168.1.90", 60174)
    assert parse_target("http://localhost") == ("localhost", 80)


def test_read_embeddings_port(tmp_path):
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO settings(key, value) VALUES ('port_embeddings', '58683')"
        )
    assert read_embeddings_port(db) == 58683
    assert read_embeddings_port(tmp_path / "нет.db") is None


def test_forwarder_echo():
    """Форвардер не занимает целевой порт и честно передаёт байты в обе стороны."""
    upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    upstream.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    upstream.bind(("127.0.0.1", 0))
    upstream.listen(1)
    target = upstream.getsockname()

    def echo() -> None:
        conn, _ = upstream.accept()
        with conn:
            while data := conn.recv(65536):
                conn.sendall(data)
        upstream.close()

    thread = threading.Thread(target=echo, daemon=True)
    thread.start()

    forwarder = _Forwarder(target)
    forwarder.start()
    try:
        assert forwarder.port != target[1]
        with socket.create_connection(("127.0.0.1", forwarder.port), timeout=5) as conn:
            conn.sendall(b"encode me")
            assert conn.recv(65536) == b"encode me"
    finally:
        forwarder.close()
        thread.join(timeout=5)
