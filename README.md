# onesmcp-gateway

Сетевой MCP-гейтвей к локальным службам [one-s-mcp](https://github.com/).
Публикует один MCP-сервер на все интерфейсы Windows-машины и проксирует вызовы
к службам, которые слушают только `127.0.0.1`.

В версии 0.4.0 гейтвей:

- направляет тяжёлый расчёт эмбеддингов и реранка через OpenAI-совместимый API
  [RouterAI](https://routerai.ru) — без патча бинарников one-s-mcp и без занятия
  локального порта;
- сохраняет первый вариант: локальную службу на Linux/tower, если она прописана
  в настройках;
- публикует аналитические инструменты RouterAI (`routerai__*`) с жёстким
  запретом платных вызовов моделей;
- работает как Windows-служба с автозапуском, перезапуском дочернего процесса и
  логами в журнале событий `Application`;
- показывает в `/health`, идёт ли сейчас индексация или поиск, и счётчики
  запросов эмбеддингов.

## Зачем это нужно

Супервизор one-s-mcp поднимает MCP-службы на петлевых адресах и жёстко
выставляет им `ONESMCP_EMBEDDINGS_URL=http://127.0.0.1:<port_embeddings>`.
Переменные окружения и `.env` служб перезаписываются, а правка `.pyd`
приводит к проверке целостности приложения.

Гейтвей решает задачи:

1. даёт сети один стабильный MCP-адрес вместо набора локальных портов;
2. перехватывает локальный порт эмбеддингов и разбирает HTTP-запросы служб,
   вызывая выбранного провайдера — локальную службу или RouterAI;
3. даёт агентам только чтение каталога, баланса и истории RouterAI —
   платные генерации через гейтвей недоступны.

### Про встроенный compute-канал one-s-mcp

В сборке one-s-mcp есть переменные `ONESMCP_COMPUTE_PASS` и
`ONESMCP_COMPUTE_SESSION` — «дверь расчёта» для серверной установки. На
одиночной Windows-машине их нет: двери расчёта нет, `embedding_device=cpu`,
сеанс не адресуется. Gateway их не использует и не перезаписывает. Подробный
разбор — в отчёте `вынос-расчётов-эмбеддингов.md`, раздел 1.1.

```text
MCP-агент ──▶ onesmcp-gateway:60180 ──▶ локальные службы one-s-mcp

onesmcp-services ──▶ 127.0.0.1:<port_embeddings>
                       │ WinDivert / mitmproxy
                       ▼
                  HTTP-роутер gateway
                       │ /encode, /encode_hybrid, /rerank
                       ├──▶ RouterAI API (baai/bge-m3, cohere/rerank-v3.5)
                       └──▶ локальная служба (onesmcp-embeddings:60174)
                            по настройкам ONESMCP_EMBEDDINGS_PROVIDER
```

## Возможности

- читает из `state.db` десктопа все порты служб (`port_*`) и все базы
  конфигураций — ручная настройка не нужна;
- публикует инструмент `list_bases`: база, имя, активность, служба, порт,
  доступность, число инструментов;
- публикует инструменты всех живых служб как `<служба>__<инструмент>`;
  у каждого есть параметр `base` (slug базы из `list_bases`);
- публикует аналитические инструменты RouterAI как `routerai__<инструмент>`;
  платные `send_message`/`generate_image` не публикуются и отвергаются;
- автоматически подхватывает смену портов после перезапуска/перегенерации
  десктопа — фильтр перехвата пересоздаётся без перезапуска гейтвея;
- показывает состояние перехвата, провайдера и MCP-прокси в `/health`;
- честно отмечает держателя замка: `indexing` для пачечных запросов
  (`bulk=true`) и `search` для поисковых, как в исходной службе эмбеддингов;
- не меняет файлы установки one-s-mcp и не перезапускает службы.

## Установка и запуск

Нужны Windows и [uv](https://docs.astral.sh/uv/). Перехват эмбеддингов
требует прав администратора (WinDivert).

```powershell
git clone https://github.com/grevinden/onesmcp-gateway.git
cd onesmcp-gateway
uv sync
.\.venv\Scripts\onesmcp-gateway.exe --host 0.0.0.0 --port 60180
```

Или через `uvx` после публикации релиза:

```powershell
uvx --from git+https://github.com/grevinden/onesmcp-gateway@v0.4.0 `
    onesmcp-gateway --host 0.0.0.0 --port 60180
```

По умолчанию слушает `0.0.0.0:60180`, MCP-путь `/mcp`, health-check `/health`.

### Токены RouterAI

В настройки добавляются только два значения — API-ключ для расчётов и токен
для MCP-каталога. Оба читаются из окружения, в репозиторий и логи не пишутся:

```powershell
setx ROUTERAI_API_KEY "sk-..."        # /v1/embeddings и /v1/rerank
setx ROUTERAI_MCP_TOKEN "rmcp_..."    # только каталог/баланс/история через MCP
```

После `setx` перезапустите гейтвей и терминал. Отсутствующий токен не ломает
гейтвей: соответствующий блок просто отключается и виден в `/health`.

### Перехват эмбеддингов

Гейтвей сам читает текущий `port_embeddings` из
`%APPDATA%\ru.onesmcp.desktop\state.db` и раз в секунду проверяет, не изменился
ли он. Сам порт не занимается — desktop свободно выбирает порты при старте.

Перехваченные запросы превращаются в вызовы выбранного провайдера:

| Вызов службы one-s-mcp | Провайдер `routerai` | Провайдер `local` |
|---|---|---|
| `POST /encode` | `POST /v1/embeddings` (`baai/bge-m3`) | `POST /encode` локальной службы |
| `POST /encode_hybrid` | dense RouterAI + лёгкие sparse локально | один `POST /encode_hybrid` локальной службы |
| `POST /rerank` | `POST /v1/rerank` (`cohere/rerank-v3.5`) | `POST /rerank` локальной службы |
| `GET /stats`, `/health` | синтетический снимок с `device=cuda` | ответ реальной службы |

RouterAI не возвращает разреженные веса bge-m3: в OpenAPI-схеме и реальном
ответе есть только `embedding`. Поэтому по умолчанию включён
`ONESMCP_SPARSE_MODE=local`: RouterAI считает тяжёлый dense-вектор и rerank, а
лёгкие lexical sparse-веса запрашиваются у локальной службы. Это дешёвая часть
расчёта; PID-фильтр не даёт собственному запросу гейтвея попасть в перехват.
Явное значение `off` оставляет `sparse_indices`/`sparse_values` пустыми — поиск
деградирует в плотный вектор + rerank.

### Выбор источника расчёта

Всё управляется настройками. Переменная `ONESMCP_EMBEDDINGS_PROVIDER` принимает
`auto` (по умолчанию), `local` или `routerai`.

В режиме `auto` приоритет такой:

1. явно заданный `ONESMCP_EMBEDDINGS_TARGET` (или `--embeddings-target`), если
   служба отвечает на `/stats`;
2. RouterAI, если задан `ROUTERAI_API_KEY`;
3. локальный адрес по умолчанию `http://onesmcp-embeddings:60174`, если он
   доступен;
4. RouterAI без ключа — чтобы `/health` честно показал, чего не хватает.

При `ONESMCP_EMBEDDINGS_PROVIDER=local` используется локальная служба со всеми
точными sparse-весами одним вызовом `/encode_hybrid`. При `routerai` — только
OpenAI-совместимый API. MCP-прокси работает отдельно: он просто публикует
аналитические инструменты, если есть `ROUTERAI_MCP_TOKEN`. Расчётных
инструментов у MCP-сервера RouterAI нет, поэтому он не является бэкендом для
эмбеддингов — через него идут только `routerai__*` (каталог, баланс, история).

Отключить перехват можно флагом `--no-embeddings-redirect`.

### Инструменты RouterAI

Через gateway доступны только аналитические инструменты:

`list_models`, `get_model`, `list_model_endpoints`, `search_docs`, `get_doc`,
`get_balance`, `get_top_up_link`, `get_statement`, `get_generation`.

Платные `send_message` и `generate_image`, а также любые новые неизвестные
инструменты RouterAI **не публикуются** и отвергаются вызовом. Это сделано,
чтобы удалённый агент не мог списать баланс через открытый gateway.

## Настройки

Все переменные необязательны, кроме токенов — без них соответствующий
функционал отключается.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `ROUTERAI_API_KEY` | — | ключ OpenAI-совместимого API (`sk-...`) |
| `ROUTERAI_MCP_TOKEN` | — | токен MCP-сервера (`rmcp-...`) |
| `ROUTERAI_BASE_URL` | `https://routerai.ru/api/v1` | база API |
| `ROUTERAI_MODEL` | `baai/bge-m3` | модель эмбеддингов |
| `ROUTERAI_RERANK_MODEL` | `cohere/rerank-v3.5` | модель реранка |
| `ROUTERAI_TIMEOUT` | `120` | таймаут API, с |
| `ROUTERAI_MCP_URL` | `https://routerai.ru/api/v1/mcp` | MCP-endpoint |
| `ROUTERAI_MCP_TIMEOUT` | `300` | таймаут вызова MCP, с |
| `ONESMCP_EMBEDDINGS_PROVIDER` | `auto` | `auto`, `local` или `routerai` |
| `ONESMCP_EMBEDDINGS_TARGET` | `http://onesmcp-embeddings:60174` | адрес локальной службы; в `auto` имеет приоритет |
| `ONESMCP_EMBEDDINGS_TIMEOUT` | `3600` | таймаут локального гибридного расчёта, с |
| `ONESMCP_SPARSE_MODE` | `local` | `local` (лёгкие sparse локально) или `off` |
| `ONESMCP_GW_HOST` | `0.0.0.0` | адрес прослушивания |
| `ONESMCP_GW_PORT` | `60180` | порт гейтвея |
| `ONESMCP_DESKTOP_DB` | `%APPDATA%\ru.onesmcp.desktop\state.db` | БД настроек десктопа |
| `ONESMCP_GW_LOG` | `INFO` | уровень логирования |
| `ONESMCP_GW_REDIRECT_POLL` | `1` | период проверки `port_embeddings`, с |

Флаги командной строки: `--host`, `--port`, `--state-db`, `--log-level`,
`--embeddings-provider`, `--embeddings-target`, `--redirect-poll`,
`--no-embeddings-redirect`, `--event-log` (писать в журнал событий Windows
вместо stderr; используется службой).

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
Инструменты `routerai__*` параметр `base` не принимают.

## Проверка

```powershell
Invoke-RestMethod http://127.0.0.1:60180/health
```

Ключевые поля:

```json
{
  "status": "ok",
  "bases": 6,
  "embeddings_redirect": {
    "supported": true,
    "active": true,
    "port": 58682,
    "selection_reason": "задан ROUTERAI_API_KEY",
    "busy_with": null,
    "bulk_requests": 0,
    "search_requests": 0,
    "last_request_at": null,
    "last_batch_texts": 0,
    "provider": {
      "provider": "routerai",
      "model": "baai/bge-m3",
      "sparse_mode": "local",
      "api_key_configured": true,
      "requests": 12,
      "errors": 0
    },
    "packets_in": 86,
    "last_pid": 12160
  },
  "routerai_mcp": {
    "connected": true,
    "server": "routerai",
    "allowed_tools": ["get_balance", "list_models"],
    "blocked_tools": ["generate_image", "send_message"],
    "error": null
  }
}
```

Вызов платного инструмента через gateway должен вернуть ошибку:

```text
Инструмент RouterAI send_message не разрешён через gateway:
доступны только аналитические инструменты.
```

Совместимость эмбеддингов проверена: `baai/bge-m3` через RouterAI даёт 1024
измерения, косинусная близость с эталоном `1.000000`, максимальная разница
`~0.0002`. Данные токены и секреты в примерах не приводятся.

## Служба Windows

Рекомендуемый способ автозапуска — служба `onesmcp-gateway` (`LocalSystem`,
автостарт). Она не держит uvicorn в своём процессе, а запускает гейтвей
дочерним процессом и перезапускает его при аварийном завершении.

```powershell
# Токены нужны в системном окружении: LocalSystem не видит пользовательские setx.
[Environment]::SetEnvironmentVariable('ROUTERAI_API_KEY', 'sk-...', 'Machine')
[Environment]::SetEnvironmentVariable('ROUTERAI_MCP_TOKEN', 'rmcp-...', 'Machine')

.\.venv\Scripts\onesmcp-gateway-service.exe install `
  --state-db "$env:APPDATA\ru.onesmcp.desktop\state.db"
.\.venv\Scripts\onesmcp-gateway-service.exe start
.\.venv\Scripts\onesmcp-gateway-service.exe status
```

Доступны команды `install`, `remove`, `start`, `stop`, `restart`, `status`.
В `%PROGRAMDATA%\onesmcp-gateway\service.json` лежит только явный путь к
`state.db`: `%APPDATA%` у `LocalSystem` указывает в другой профиль. Хост, порт,
провайдер эмбеддингов и уровень лога читаются из окружения службы
(`ONESMCP_GW_HOST`, `ONESMCP_GW_PORT`, `ONESMCP_EMBEDDINGS_PROVIDER`,
`ONESMCP_EMBEDDINGS_TARGET`, `ONESMCP_GW_LOG`, `ONESMCP_GW_REDIRECT_POLL`).
Смена этих переменных не требует переустановки службы — достаточно её
перезапустить.

Дочерний процесс запускается с `--event-log`: логи гейтвея, startup и
перезапуски пишутся в журнал `Application` с источником `onesmcp-gateway`.
Источник регистрируется при установке. Старую задачу планировщика
`one-s-mcp-gateway` после установки службы нужно отключить, чтобы не было
двух копий гейтвея.

## Безопасность

Гейтвей открыт в локальной сети и **не требует авторизации** — это осознанный
выбор для доверенной сети. Закройте порт 60180 брандмауэром для чужих IP
или поставьте гейтвей за reverse proxy с TLS.

Токены читаются только из окружения. Провайдер и MCP-прокси вырезают их из
текстов ошибок; `/health` показывает лишь признак `api_key_configured` и
список инструментов. Платные вызовы моделей через gateway запрещены.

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
- `src/onesmcp_gateway/routerai.py` — OpenAI-совместимый провайдер RouterAI;
- `src/onesmcp_gateway/providers.py` — локальный провайдер и выбор по настройкам;
- `src/onesmcp_gateway/routerai_mcp.py` — аналитический MCP-прокси с allowlist;
- `src/onesmcp_gateway/embeddings_redirect.py` — перехват `port_embeddings`,
  HTTP-роутер `/encode`, `/encode_hybrid`, `/rerank`, `/stats`, счётчики пачек;
- `src/onesmcp_gateway/eventlog.py` — обработчик логирования в журнал `Application`;
- `src/onesmcp_gateway/winservice.py` — Windows-служба и её CLI;
- `src/onesmcp_gateway/bootstrap.py` — диагностика целостности бинарников one-s-mcp;
- `tests/` — тесты конфигурации, HTTP-роутера и запрета платных инструментов;
- `verify.py` — приёмка через LAN-адрес.

## Лицензия

MIT. См. [LICENSE](LICENSE).
