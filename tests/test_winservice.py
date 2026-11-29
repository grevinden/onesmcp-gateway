"""Проверки конфигурации службы Windows без установки самой службы."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from onesmcp_gateway import winservice


def test_service_config_roundtrip(tmp_path, monkeypatch):
    path = tmp_path / "service.json"
    monkeypatch.setattr(winservice, "CONFIG_PATH", path)
    config = {
        "state_db": r"C:\Users\user\AppData\Roaming\ru.onesmcp.desktop\state.db",
        "host": "0.0.0.0",
        "port": 60180,
        "log_level": "INFO",
        "embeddings_provider": "routerai",
        "embeddings_target": "",
        "redirect_poll": 1.0,
    }
    winservice.save_config(config)
    assert winservice.load_config() == config
    assert "ROUTERAI" not in path.read_text(encoding="utf-8")
    assert "ROUTERAI" not in json.dumps(winservice.build_command(config))


def test_service_environment_contains_pywin32_and_project_paths():
    if sys.platform != "win32":
        return
    env = dict(
        line.split("=", 1) for line in winservice.service_environment() if "=" in line
    )
    python_path = env["PYTHONPATH"].split(";")
    assert str(Path(__file__).resolve().parents[1] / "src") in python_path
    assert any(path.endswith("win32\\lib") for path in python_path)
    assert any(path.endswith("win32") for path in python_path)
    assert "system32" in env["PATH"].lower()
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_child_command_has_event_log_and_explicit_state_db():
    command = winservice.build_command(
        {
            "state_db": r"C:\Temp\state.db",
            "host": "127.0.0.1",
            "port": 60181,
            "embeddings_provider": "local",
            "embeddings_target": "http://127.0.0.1:60174",
            "redirect_poll": 2.5,
        }
    )
    if sys.platform == "win32":
        assert command[0].lower().endswith("scripts\\python.exe")
    assert command[1:3] == ["-m", "onesmcp_gateway.server"]
    assert "--event-log" in command
    assert command[command.index("--state-db") + 1] == r"C:\Temp\state.db"
    assert command[command.index("--port") + 1] == "60181"
    assert command[command.index("--embeddings-provider") + 1] == "local"
    assert command[command.index("--redirect-poll") + 1] == "2.5"
