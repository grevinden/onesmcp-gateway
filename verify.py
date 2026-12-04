"""Приёмка гейтвея через LAN-адрес: initialize, tools/list, list_bases, вызов с base."""

from __future__ import annotations

import json
import sys
import urllib.request

HOST = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 60180
URL = f"http://{HOST}:{PORT}/mcp"
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def rpc(method: str, params: dict | None = None, call_id: int = 1):
    data = json.dumps(
        {"jsonrpc": "2.0", "id": call_id, "method": method, "params": params or {}}
    ).encode()
    request = urllib.request.Request(URL, data=data, headers=HEADERS, method="POST")
    with urllib.request.urlopen(request, timeout=120) as response:
        raw = response.read().decode("utf-8", "replace")
    for line in raw.splitlines():
        if line.startswith("data: "):
            raw = line[6:]
            break
    return json.loads(raw)


def text(result: dict) -> str:
    return "".join(
        part.get("text", "") for part in result.get("content", []) if part.get("type") == "text"
    )


print("health:", urllib.request.urlopen(f"http://{HOST}:{PORT}/health", timeout=10).read().decode())

init = rpc(
    "initialize",
    {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "verify", "version": "0"},
    },
)
print("initialize:", json.dumps(init.get("result", init), ensure_ascii=False)[:180])

tools = rpc("tools/list")["result"]["tools"]
print(f"tools/list: {len(tools)} инструментов")
print("  первые:", [t["name"] for t in tools[:5]])
routerai_tools = [t["name"] for t in tools if t["name"].startswith("routerai__")]
print("  routerai__:", routerai_tools)
print("  платные через gateway:", [
    n for n in routerai_tools if "send_message" in n or "generate_image" in n
])
bases_tool = next(t for t in tools if t["name"] == "list_bases")
print("  base-параметр у инструментов:", [
    t["name"] for t in tools[:8] if "base" in t.get("inputSchema", {}).get("properties", {})
])

report = json.loads(text(rpc("tools/call", {"name": "list_bases", "arguments": {}})["result"]))
print(f"list_bases: активная={report['active_base']}, баз={len(report['bases'])}")
for base in report["bases"]:
    providers = [p["service"] for p in base["services"] if p["available"]]
    print(f"  {base['slug']:<24} active={base['active']!s:<5} служб={len(providers)}")

# Явно заданный базовый slug или первая активная база — чтобы скрипт переносился.
base_slug = sys.argv[3] if len(sys.argv) > 3 else str(report["active_base"])
print(f"проверяем базу: {base_slug}")

# Вызов против НЕактивной базы: stands tool, который возвращает список групп.
answer = rpc(
    "tools/call",
    {
        "name": "standards__list_groups",
        "arguments": {"base": base_slug},
    },
)["result"]
print("standards__list_groups base=ut-11:", text(answer)[:300].replace("\n", " "))

# Несуществующая база — ожидается внятная ошибка.
bad = rpc(
    "tools/call",
    {"name": "standards__list_groups", "arguments": {"base": "net-akt"}},
)["result"]
print("неизвестная база:", text(bad)[:200])

# Платный вызов модели через gateway должен отвергаться, даже если его имя знает агент.
blocked = rpc(
    "tools/call",
    {"name": "routerai__send_message", "arguments": {"model": "test", "messages": []}},
)["result"]
print("платный вызов запрещён:", text(blocked)[:200])
