"""Сквозная проверка: семантический поиск one-s-mcp реально считается на GPU.

Проверяет весь путь:

    codemetadata -> 127.0.0.1:<port_embeddings>
                 -> WinDivert gateway -> tower (GPU)

Файлы one-s-mcp не патчатся. Скрипт только читает `state.db`, `/health` гейтвея
и `/stats` башни, затем вызывает настоящий MCP-инструмент через gateway.
Требует Windows и запущенного Desktop one-s-mcp; при отсутствии локальной
службы часть проверок будет пропущена с явным сообщением.

Пример:

    python tools\\verify_gpu.py --state-db "$env:APPDATA\\ru.onesmcp.desktop\\state.db"
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path


def default_state_db() -> Path:
    override = os.environ.get("ONESMCP_DESKTOP_DB", "").strip()
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA", "")
    root = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return root / "ru.onesmcp.desktop" / "state.db"


def service_pid(role: str = "codemetadata serve") -> int | None:
    command = (
        "(Get-CimInstance Win32_Process -Filter \"Name='onesmcp-services.exe'\" "
        f"| Where-Object {{ $_.CommandLine -like '*{role}*' }} "
        "| Select-Object -First 1).ProcessId"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    text = result.stdout.strip()
    return int(text) if text.isdigit() else None


def embeddings_port(db: Path) -> int | None:
    if not db.is_file():
        return None
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'port_embeddings'"
        ).fetchone()
    return int(row[0]) if row and str(row[0]).isdigit() else None


def get_json(url: str, timeout: int = 30) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def rpc(url: str, method: str, params: dict | None, session: str | None = None):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        payload["params"] = params
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session:
        headers["Mcp-Session-Id"] = session
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers
    )
    with urllib.request.urlopen(request, timeout=180) as response:
        sid = response.headers.get("Mcp-Session-Id")
        text = response.read().decode("utf-8")
    if text.startswith("event:"):
        text = "\n".join(
            line[5:] for line in text.splitlines() if line.startswith("data:")
        )
    return json.loads(text), sid


def mcp_search_ok(url: str, query: str) -> tuple[bool, str]:
    _, sid = rpc(
        url,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "gpu-verify", "version": "1"},
        },
    )
    rpc(url, "notifications/initialized", {}, sid)
    # Gateway кэширует порты; после перезапуска Desktop обновляем кэш.
    rpc(url, "tools/call", {"name": "list_bases", "arguments": {}}, sid)
    result, _ = rpc(
        url,
        "tools/call",
        {
            "name": "codemetadata__search_code_by_meaning",
            "arguments": {"query": query},
        },
        sid,
    )
    text = json.dumps(result, ensure_ascii=False)
    return "hits[" in text and "Ошибка вызова" not in text, text[:300]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-db", type=Path, default=default_state_db())
    parser.add_argument("--gateway", default="http://127.0.0.1:60180")
    parser.add_argument("--tower", default="http://onesmcp-embeddings:60174")
    parser.add_argument("--query", default="как записать данные в регистр")
    args = parser.parse_args()

    pid = service_pid()
    port = embeddings_port(args.state_db)
    if port is None:
        print(f"Нет port_embeddings в {args.state_db}; Desktop запущен?")
        return 2
    redirect = get_json(args.gateway.rstrip("/") + "/health").get(
        "embeddings_redirect", {}
    )
    before_packets = redirect.get("packets_in", 0)
    ok, snippet = mcp_search_ok(args.gateway.rstrip("/") + "/mcp", args.query)
    redirect = get_json(args.gateway.rstrip("/") + "/health").get(
        "embeddings_redirect", {}
    )
    stats = get_json(args.tower.rstrip("/") + "/stats")

    print(f"codemetadata pid={pid}, port_embeddings={port}")
    print(
        "redirect: active={active}, port={port}, packets={packets_in}/{packets_out}, "
        "pids={pids}".format(**redirect)
    )
    print(f"MCP codemetadata__search_code_by_meaning: {'OK' if ok else 'ОШИБКА'}")
    if not ok:
        print(snippet)
    print(
        f"tower /stats: version={stats.get('version')}, "
        f"device={stats.get('device')}, model={stats.get('model_name')}"
    )
    params = stats.get("model_parameters", {})
    print(
        f"tower параметры: context={params.get('context_length')}, "
        f"dimensions={params.get('embedding_dimensions')}, "
        f"fp16={params.get('fp16')}"
    )

    checks = {
        "redirect активен": redirect.get("active") is True,
        "порт совпадает": redirect.get("port") == port,
        "PID codemetadata перехвачен": pid is not None
        and pid in redirect.get("pids", []),
        "пакеты пошли после вызова": redirect.get("packets_in", 0) > before_packets,
        "GPU на tower": stats.get("device") == "cuda",
        "семантический поиск": ok,
    }
    for name, passed in checks.items():
        print(f"  [{'OK' if passed else 'НЕТ'}] {name}")
    if not all(checks.values()):
        raise SystemExit("проверка GPU-трафика не пройдена")
    print("Готово: семантический поиск codemetadata считается на GPU.")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
