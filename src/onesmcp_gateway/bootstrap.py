# -*- coding: utf-8 -*-
"""Диагностика целостности файлов one-s-mcp.

Попытка переименовать ``ONESMCP_EMBEDDINGS_URL`` в бинарниках провалилась:
desktop проверяет целостность ``onesmcp-services/_internal/shared_py/search/*.pyd``
и показывает «Целостность приложения нарушена… Переустановите программу».
Патч полностью откачен. Перенаправление трафика теперь живёт отдельно в
:mod:`onesmcp_gateway.embeddings_redirect` и файлы приложения не трогает.
"""
from __future__ import annotations

from pathlib import Path

EXE = Path(r"C:\Program Files\one-s-mcp\one-s-mcp-desktop.exe")
SEARCH_DIR = Path(
    r"C:\Program Files\one-s-mcp\onesmcp-services\_internal\shared_py\search"
)
READERS = [
    SEARCH_DIR / "remote.cp312-win_amd64.pyd",
    SEARCH_DIR / "reranker.cp312-win_amd64.pyd",
]
OLD = b"ONESMCP_EMBEDDINGS_URL"
NEW = b"ONESMCP_EMBEDDINGS_URX"


def _counts(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    return data.count(OLD), data.count(NEW)


def status() -> str:
    """Краткий отчёт: ожидается OLD>0, NEW=0 во всех файлах."""
    parts = []
    for path in [EXE, *READERS]:
        if not path.exists():
            parts.append(f"{path.name}: отсутствует")
            continue
        old, new = _counts(path)
        parts.append(f"{path.name}: OLD={old}, NEW={new}")
    return "; ".join(parts)
