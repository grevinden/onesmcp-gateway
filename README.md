# onesmcp-gateway

Сетевой MCP-гейтвей к локальным службам [one-s-mcp](https://github.com/).
Публикует один MCP-сервер на все интерфейсы Windows-машины и проксирует вызовы
к службам, которые слушают только `127.0.0.1`.

Дополнительно гейтвей прозрачно направляет расчёт эмбеддингов на отдельную
машину с GPU — без патча бинарников one-s-mcp и без занятия локального порта.

## Зачем это нужно

Супервизор one-s-mcp поднимает MCP-службы на петлевых адресах и жёстко
выставляет им `ONESMCP_EMBEDDINGS_URL=http://127.0.0.1:<port_embeddings>`.
Переменные окружения и `.env` служб перезаписываются, а правка `.pyd`
приводит к проверке целостности приложения.

Гейтвей решает обе задачи:

1. даёт сети один стабильный MCP-адрес вместо набора локальных портов;
2. перехватывает локальный порт эмбеддингов и отправляет трафик на GPU-хост
   через готовый сетевой код [mitmproxy](https://github.com/mitmproxy/mitmproxy)
   как библиотеку — сам mitmproxy не запускается.

### Про встроенный compute-канал one-s-mcp

В сборке one-s-mcp есть переменные `ONESMCP_COMPUTE_PASS` и
`ONESMCP_COMPUTE_SESSION` — «дверь расчёта» для серверной установки. Первая
заголовком `x-onesmcp-compute-pass` передаёт секретный пропуск, который дверь
выпускает при старте и держит только в памяти; вторая заголовком
`x-onesmcp-compute-session` передаёт публичный номер сеанса, адресующий работу
к чужой видеокарте и лицензионному месту. Заголовок
`x-onesmcp-compute-processor` разрешает счёт процессором только для служебной
подготовки общей базы.

На одиночной Windows-машине обе переменные в окружении служб отсутствуют:
двери расчёта нет, `embedding_device=cpu`, сеанс не адресуется. Gateway их не
использует и не перезаписывает — он работает с тем же `ONESMCP_EMBEDDINGS_URL`,
что выставляет супервизор. Подробный разбор — в отчёте
`вынос-расчётов-эмбеддингов.md`, раздел 1.1.

```text
MCP-агент ──▶ onesmcp-gateway:60180 ──▶ локальные службы one-s-mcp

onesmcp-services ──▶ 127.0.0.1:<port_embeddings>
                       │ WinDivert / mitmproxy
                       ▼
                  эфемерный порт гейтвея
                       │ TCP
                       ▼
             onesmcp-embeddings:60174 (GPU)
```

## Возможности

- читает из `state.db` десктопа все порты служб (`port_*`) и все базы
  конфигураций — ручная настройка не нужна;
- публикует инструмент `list_bases`: база, имя, активность, служба, порт,
  доступность, число инструментов;
- публикует инструменты всех живых служб как `<служба>__<инструмент>`;
  у каждого есть параметр `base` (slug базы из `list_bases`);
- автоматически подхватывает смену портов после перезапуска/перегенерации
  десктопа one-s-mcp — фильтр перехвата пересоздаётся без перезапуска гейтвея;
- показывает состояние проброса в `/health`: порт, цель, счётчики пакетов
  и PID перехваченных процессов;
- не меняет файлы установки one-s-mcp и не перезапускает службы.

## Установка и запуск

Нужны Windows и [uv](https://docs.astral.sh/uv/). Перехват эмбеддингов
требует прав администратора (WinDivert).

Разовый запуск из репозитория:

```powershell
git clone https://github.com/grevinden/onesmcp-gateway.git
cd onesmcp-gateway
uv sync
.\.venv\Scripts\onesmcp-gateway.exe --host 0.0.0.0 --port 60180
```

Или через `uvx` после публикации релиза:

```powershell
uvx --from git+https://github.com/grevinden/onesmcp-gateway@v0.1.0 `
    onesmcp-gateway --host 0.0.0.0 --port 60180
```

По умолчанию слушает `0.0.0.0:60180`, MCP-путь `/mcp`, health-check `/health`.

### Перехват эмбеддингов

По умолчанию целью является `http://onesmcp-embeddings:60174`. Имя должно
резолвиться в IP машины с GPU; например, в `C:\Windows\System32\drivers\etc\hosts`:

```text
192.168.1.90 onesmcp-embeddings
```

После изменения hosts выполните `ipconfig /flushdns`.

Гейтвей сам читает текущий `port_embeddings` из `%APPDATA%\ru.onesmcp.desktop\state.db`
и раз в секунду проверяет, не изменился ли он. Сам порт не занимается —
desktop свободно выбирает порты при старте.

Отключить перехват можно флагом `--no-embeddings-redirect`.

## Настройки

Все переменные необязательны.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `ONESMCP_GW_HOST` | `0.0.0.0` | адрес прослушивания |
| `ONESMCP_GW_PORT` | `60180` | порт гейтвея |
| `ONESMCP_DESKTOP_DB` | `%APPDATA%\ru.onesmcp.desktop\state.db` | БД настроек десктопа |
| `ONESMCP_GW_LOG` | `INFO` | уровень логирования |
| `ONESMCP_EMBEDDINGS_TARGET` | `http://onesmcp-embeddings:60174` | GPU-служба эмбеддингов |
| `ONESMCP_GW_REDIRECT_POLL` | `1` | период проверки `port_embeddings`, с |

Те же значения можно передать флагами `--host`, `--port`, `--state-db`,
`--log-level`, `--embeddings-target`, `--redirect-poll`.

## Подключение агента

Один адрес вместо настройки девяти локальных портов:

```text
http://<IP-машины>:60180/mcp
```

Пример для OpenCode:

```json
"mcp": {
  "onesmcp-gateway": {
    "type": "remote",
    "url": "http://10.1.30.34:60180/mcp"
  }
}
```

Сначала вызовите `list_bases`, затем нужный инструмент с `"base": "<slug>"`.

## Проверка

```powershell
Invoke-RestMethod http://127.0.0.1:60180/health
```

Поле `embeddings_redirect` показывает:

```json
{
  "supported": true,
  "active": true,
  "port": 58682,
  "target": "onesmcp-embeddings:60174",
  "forwarder_port": 56441,
  "connections": 12,
  "packets_in": 86,
  "packets_out": 74,
  "pids": [8908, 12160, 13612],
  "error": null
}
```

Наличие PID `codemetadata` в `pids` и рост `packets_in` после семантического
вызова подтверждают, что расчёт идёт на GPU. Проверить хост можно напрямую:

```powershell
Invoke-RestMethod http://onesmcp-embeddings:60174/stats
# device: cuda, model_name: BAAI/bge-m3
```

## Автозапуск

Пример задачи планировщика при входе пользователя:

```powershell
schtasks /create /tn onesmcp-gateway /tr `
  '"C:\Path\To\onesmcp-gateway\.venv\Scripts\onesmcp-gateway.exe" --host 0.0.0.0 --port 60180' `
  /sc onlogon /rl highest /f
```

## Безопасность

Гейтвей открыт в локальной сети и **не требует авторизации** — это осознанный
выбор для доверенной сети. Закройте порт 60180 брандмауэром для чужих IP
или поставьте гейтвей за reverse proxy с TLS.

## Разработка

```powershell
uv sync --extra dev
uv run --extra dev pytest
uv build
```

## Устройство файлов

- `src/onesmcp_gateway/config.py` — чтение портов и баз из `state.db` (только чтение);
- `src/onesmcp_gateway/backends.py` — MCP-клиент к локальным службам, опрос и вызовы;
- `src/onesmcp_gateway/server.py` — `MCPServer` с динамическими `tools/list` и `call_tool`;
- `src/onesmcp_gateway/embeddings_redirect.py` — перехват `port_embeddings` через mitmproxy
  и TCP-форвардер на GPU-хост;
- `src/onesmcp_gateway/bootstrap.py` — диагностика целостности бинарников one-s-mcp;
- `tests/` — тесты конфигурации и проброса;
- `verify.py` — приёмка через LAN-адрес.

## Лицензия

MIT. См. [LICENSE](LICENSE).
