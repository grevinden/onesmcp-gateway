"""Живые проверки транспорта до службы эмбеддингов.

Здесь нет подменённых ответов провайдера: каждый тест поднимает настоящий
HTTP/HTTPS-сервер на `127.0.0.1` и делает реальный сетевой вызов. Проверяются
ровно те свойства, которые нужны для работы через реверс-прокси в интернете:
Basic-авторизация, TLS с проверкой сертификата, путь за прокси и отсутствие
секрета в статусе и ошибках.
"""

from __future__ import annotations

import base64
import datetime
import ipaddress
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from onesmcp_gateway.providers import (
    LocalConfig,
    LocalEmbeddingsProvider,
    split_target,
)
from onesmcp_gateway.routerai import ProviderError

PASSWORD = "s3cret-пароль"
AUTH = "Basic " + base64.b64encode(f"user:{PASSWORD}".encode()).decode()
STATS = {"model_loaded": True, "device": "cuda", "model_parameters": {"context_length": 8192}}


def _server(
    *,
    expected_path: str = "/stats",
    authorization: str | None = None,
    echo_auth: bool = False,
    redirect_to: str | None = None,
) -> tuple[ThreadingHTTPServer, dict[str, Any]]:
    """Настоящий HTTP-сервер; возвращает его и записанный запрос."""
    record: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            record["path"] = self.path
            record["authorization"] = self.headers.get("Authorization")
            if authorization is not None and record["authorization"] != authorization:
                # Намеренно возвращаем заголовок в теле ошибки: провайдер
                # обязан вычистить секрет, даже если его эхом вернул сервер.
                if echo_auth and record.get("authorization"):
                    self._write(401, record["authorization"].encode("utf-8"))
                else:
                    self._send(401, {"code": "unauthorized", "error": "нет доступа"})
                return
            if self.path != expected_path:
                self._send(404, {"error": "not found"})
                return
            if redirect_to is not None:
                self.send_response(302)
                self.send_header("Location", redirect_to)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(200, STATS)

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            self._write(
                status, json.dumps(payload, ensure_ascii=False).encode("utf-8")
            )

        def _write(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, record


def _self_signed(directory: Path) -> tuple[Path, Path]:
    """Самоподписанный сертификат CA для localhost, минуя внешние утилиты."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _tls_server(
    cert_path: Path, key_path: Path, **kwargs: Any
) -> tuple[ThreadingHTTPServer, dict[str, Any]]:
    server, record = _server(**kwargs)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_path), str(key_path))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    return server, record


def _provider(base_url: str, **kwargs: Any) -> LocalEmbeddingsProvider:
    return LocalEmbeddingsProvider(
        LocalConfig(base_url=base_url, timeout=5.0, probe_timeout=5.0, **kwargs),
        name="tower",
    )


def test_split_target_strips_userinfo_and_trailing_slash() -> None:
    base, username, password = split_target(
        "https://us%40er:p%40ss@proxy.example:8443/embeddings/"
    )
    assert base == "https://proxy.example:8443/embeddings"
    assert username == "us@er"
    assert password == "p@ss"
    assert split_target("http://host:60174") == ("http://host:60174", "", "")


def test_split_target_accepts_host_port_without_scheme() -> None:
    assert split_target("onesmcp-embeddings:60174")[0] == (
        "http://onesmcp-embeddings:60174"
    )


def test_split_target_rejects_unknown_scheme() -> None:
    try:
        split_target("ftp://host/base")
    except ValueError as exc:
        assert "http" in str(exc)
    else:  # pragma: no cover - защита от регрессии
        raise AssertionError("ftp должен быть отвергнут")


def test_env_credentials_override_url_and_stay_out_of_repr(monkeypatch) -> None:
    monkeypatch.setenv("ONESMCP_EMBEDDINGS_USERNAME", "env-user")
    monkeypatch.setenv("ONESMCP_EMBEDDINGS_PASSWORD", "env-secret")
    monkeypatch.setenv("ONESMCP_EMBEDDINGS_CA_BUNDLE", "C:/certs/edge.pem")
    monkeypatch.setenv("ONESMCP_EMBEDDINGS_TLS_VERIFY", "0")
    config = LocalConfig.from_env("https://url-user:url-secret@edge.example/emb")
    assert config.base_url == "https://edge.example/emb"
    assert (config.username, config.password) == ("env-user", "env-secret")
    assert config.ca_bundle == "C:/certs/edge.pem"
    assert config.verify_tls is False
    assert "url-secret" not in repr(config)
    assert "env-secret" not in repr(config)


def test_live_http_basic_auth_and_path_prefix() -> None:
    server, record = _server(
        expected_path="/edge/embeddings/stats", authorization=AUTH
    )
    port = server.server_address[1]
    try:
        provider = _provider(
            f"http://127.0.0.1:{port}/edge/embeddings",
            username="user",
            password=PASSWORD,
        )
        assert provider.probe()["model_loaded"] is True
        assert record["path"] == "/edge/embeddings/stats"
        assert record["authorization"] == AUTH
        status = provider.status()
        assert status["auth_configured"] is True
        assert status["base_url"] == f"http://127.0.0.1:{port}/edge/embeddings"
        assert PASSWORD not in json.dumps(status, ensure_ascii=False)
    finally:
        server.shutdown()
        server.server_close()


def test_live_http_basic_auth_rejected_without_secret_in_error() -> None:
    # Сервер ждёт другие учётные данные и возвращает присланный заголовок
    # в теле ошибки — так проверяется вычистка секрета из сообщения.
    server, _ = _server(authorization="Basic bm9wZQ==", echo_auth=True)
    port = server.server_address[1]
    try:
        provider = _provider(
            f"http://127.0.0.1:{port}", username="user", password=PASSWORD
        )
        try:
            provider.probe()
        except ProviderError as exc:
            assert exc.status == 401
            assert PASSWORD not in str(exc)
            assert "Basic " not in str(exc)
            assert PASSWORD not in (provider.last_error or "")
        else:  # pragma: no cover - защита от регрессии
            raise AssertionError("401 должен приводить к ProviderError")
    finally:
        server.shutdown()
        server.server_close()


def test_live_redirect_to_another_host_drops_authorization() -> None:
    target, target_record = _server()
    target_port = target.server_address[1]
    source, _ = _server(
        redirect_to=f"http://127.0.0.1:{target_port}/stats", authorization=AUTH
    )
    source_port = source.server_address[1]
    try:
        provider = _provider(
            f"http://127.0.0.1:{source_port}", username="user", password=PASSWORD
        )
        assert provider.probe()["model_loaded"] is True
        assert target_record["authorization"] is None
    finally:
        source.shutdown()
        source.server_close()
        target.shutdown()
        target.server_close()


def test_direct_config_does_not_keep_userinfo_in_base_url() -> None:
    config = LocalConfig(base_url="https://user:secret@edge.example:8443/emb")
    assert config.base_url == "https://edge.example:8443/emb"
    assert (config.username, config.password) == ("user", "secret")
    assert "secret" not in repr(config)


def test_live_https_with_custom_ca(tmp_path: Path) -> None:
    cert_path, key_path = _self_signed(tmp_path)
    server, record = _tls_server(
        cert_path, key_path, expected_path="/stats", authorization=AUTH
    )
    port = server.server_address[1]
    try:
        provider = _provider(
            f"https://127.0.0.1:{port}",
            username="user",
            password=PASSWORD,
            ca_bundle=str(cert_path),
        )
        assert provider.probe()["model_loaded"] is True
        assert record["authorization"] == AUTH
        status = provider.status()
        assert status["https"] is True
        assert status["tls_verify"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_live_https_without_trusted_ca_fails(tmp_path: Path) -> None:
    cert_path, key_path = _self_signed(tmp_path)
    server, _ = _tls_server(cert_path, key_path)
    port = server.server_address[1]
    try:
        provider = _provider(f"https://127.0.0.1:{port}")
        try:
            provider.probe()
        except ProviderError as exc:
            assert "CERTIFICATE_VERIFY_FAILED" in str(exc) or "certificate" in str(
                exc
            ).lower()
        else:  # pragma: no cover - защита от регрессии
            raise AssertionError("недоверенный сертификат должен быть отвергнут")
    finally:
        server.shutdown()
        server.server_close()


def test_live_https_can_explicitly_disable_verification(tmp_path: Path) -> None:
    cert_path, key_path = _self_signed(tmp_path)
    server, _ = _tls_server(cert_path, key_path)
    port = server.server_address[1]
    try:
        provider = _provider(f"https://127.0.0.1:{port}", verify_tls=False)
        assert provider.probe()["model_loaded"] is True
        assert provider.status()["tls_verify"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_broken_ca_file_is_reported_not_ignored() -> None:
    provider = _provider(
        "https://127.0.0.1:1", ca_bundle="C:/definitely/missing-ca.pem"
    )
    try:
        provider.probe()
    except ProviderError as exc:
        assert exc.code == "tls_config_error"
        assert "CA" in str(exc)
    else:  # pragma: no cover - защита от регрессии
        raise AssertionError("битый CA-файл должен давать явную ошибку")
