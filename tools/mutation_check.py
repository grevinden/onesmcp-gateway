"""Мутационная самопроверка тестов: «сломай фичу — тест обязан покраснеть».

Сегодняшняя ревизия показала тест, который был зелёным, не проверяя свою ветку.
Скрипт берёт копию ``src`` в temp, по одной ломает ключевые места, гоняет
адресный тест и ждёт падения. Выжившая мутация — дыра в тестах: тест зелёный
не потому, что фича работает.

Запуск (из корня репозитория)::

    uv run python tools/mutation_check.py

Код репозитория не меняется: мутации применяются только к временной копии.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REDIRECT = "src/onesmcp_gateway/embeddings_redirect.py"
BACKENDS = "src/onesmcp_gateway/backends.py"

# (имя мутации, файл, что заменить, на что, адресный тест)
MUTATIONS: list[tuple[str, str, str, str, str]] = [
    (
        "ретрай проброса убран",
        REDIRECT,
        (
            "            except OSError as exc:\n"
            "                if attempt == 1:\n"
            "                    time.sleep(PASSTHROUGH_WAKE_RETRY)\n"
            "                    continue\n"
        ),
        "            except OSError as exc:\n",
        (
            "tests/test_embeddings_redirect.py::"
            "test_passthrough_retries_once_to_wake_native_service"
        ),
    ),
    (
        "EOFError снова не ловится (обрезанный gzip)",
        REDIRECT,
        "            except (OSError, EOFError) as exc:",
        "            except OSError as exc:",
        (
            "tests/test_embeddings_redirect.py::"
            "test_truncated_gzip_body_is_400_bad_request"
        ),
    ),
    (
        "тело проброса снова читается мимо try/except",
        REDIRECT,
        (
            "            try:\n"
            "                raw = self._read_raw()\n"
            "            except ProviderError as exc:"
        ),
        "            raw = self._read_raw()\n            if False:",
        (
            "tests/test_embeddings_redirect.py::"
            "test_passthrough_bad_gzip_body_is_400_not_broken_connection"
        ),
    ),
    (
        "базовые входы эмбеддингов снова опрашиваются",
        BACKENDS,
        "    if slug and service.name in BASELESS_SERVICES:\n        return False\n",
        "    if False and slug:\n        return False\n",
        "tests/test_surface.py::test_embeddings_bases_are_never_probed",
    ),
]


def _pytest(env: dict[str, str], target: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", target, "-q", "-x", "-p", "no:cacheprovider"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def main() -> int:
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "src"
        shutil.copytree(ROOT / "src", copy)
        pristine: dict[str, str] = {
            rel: (ROOT / rel).read_text(encoding="utf-8")
            for _, rel, *_ in MUTATIONS
        }
        env = dict(os.environ)
        env["PYTHONPATH"] = str(copy) + os.pathsep + env.get("PYTHONPATH", "")

        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import onesmcp_gateway; print(onesmcp_gateway.__file__)",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        imported = probe.stdout.strip()
        if not imported.startswith(str(copy)):
            print(f"окружение не изолировано: импортирован {imported}")
            return 2

        baselines: dict[str, bool] = {}
        for name, rel, old, new, target in MUTATIONS:
            target_copy = copy / Path(rel).relative_to("src")
            if target not in baselines:
                target_copy.write_text(pristine[rel], encoding="utf-8")
                baselines[target] = _pytest(env, target).returncode == 0
                print(
                    f"фон  {target.rsplit('::', 1)[-1]}: "
                    f"{'зелёный' if baselines[target] else 'КРАСНЫЙ'}"
                )
            if not baselines[target]:
                failures.append(f"{name}: исходный тест уже красный")
                continue

            text = pristine[rel]
            if old not in text:
                failures.append(f"{name}: якорь мутации не найден в {rel}")
                continue
            target_copy.write_text(text.replace(old, new, 1), encoding="utf-8")
            result = _pytest(env, target)
            target_copy.write_text(pristine[rel], encoding="utf-8")
            caught = result.returncode != 0
            print(f"{'поймана' if caught else 'ПРОЖИЛА'}  {name}")
            if not caught:
                failures.append(name)

    if failures:
        print("\nдыры в проверках:")
        for line in failures:
            print(" -", line)
        return 1
    print("\nвсе мутации пойманы — тесты проверяют свои ветки")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
