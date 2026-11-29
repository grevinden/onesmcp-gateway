# onesmcp-gateway

Один MCP-адрес для всех локальных служб one-s-mcp и расчёт эмбеддингов через RouterAI или собственную GPU-службу. Работает на Windows как служба с автозапуском.

## Что это

one-s-mcp поднимает на машине десяток служб, и каждая слушает только `127.0.0.1`. Агенту из локальной сети к ним не подключиться. Вдобавок супервизор one-s-mcp жёстко прописывает службам `ONESMCP_EMBEDDINGS_URL=http://127.0.0.1:<port_embeddings>`: переменные окружения и `.env` перезаписываются, а правка `.pyd` ломает проверку целостности приложения.

Гейтвей закрывает обе задачи: публикует один MCP-сервер на все интерфейсы машины и перехватывает локальный порт эмбеддингов, отдавая расчёт выбранному провайдеру. Файлы one-s-mcp не меняются, локальный порт не занимается.

```mermaid
flowchart LR
    A["Агент в локальной сети"] -->|"MCP /mcp"| G["Гейтвей :60180"]
    G --> S1["helpsearch"]
    G --> S2["codemetadata"]
    G --> S3["остальные службы"]
    S2 -->|"127.0.0.1:port_embeddings"| W["Перехват WinDivert"]
    W --> H["HTTP-роутер гейтвея"]
    H -->|"dense и rerank"| RA["RouterAI"]
    H -->|"sparse"| LS["Локальная служба"]
    G -->|"routerai__*"| M["RouterAI MCP"]
```

### Что происходит с запросом эмбеддингов

```mermaid
sequenceDiagram
    participant S as Служба one-s-mcp
    participant W as WinDivert
    participant G as HTTP-роутер
    participant R as RouterAI
    participant L as Локальная служба
    S->>W: POST /encode_hybrid
    W->>G: пакет на порт роутера
    G->>R: /v1/embeddings — dense
    G->>L: /encode_hybrid — sparse
    R-->>G: 1024-мерный вектор
    L-->>G: sparse-веса
    G-->>W: ответ в формате службы
    W-->>S: vectors
```

Перехваченные запросы превращаются в вызовы выбранного провайдера:

| Вызов службы one-s-mcp | Провайдер `routerai` | Провайдер `local` |
|---|---|---|
| `POST /encode` | `POST /v1/embeddings` (`baai/bge-m3`) | `POST /encode` локальной службы |
| `POST /encode_hybrid` | dense RouterAI + лёгкие sparse локально | один `POST /encode_hybrid` локальной службы |
| `POST /rerank` | `POST /v1/rerank` (`cohere/rerank-v3.5`) | `POST /rerank` локальной службы |
| `GET /stats`, `/health` | подставной ответ с `device=cuda` | ответ реальной службы |

RouterAI не возвращает разреженные веса bge-m3: в OpenAPI-схеме и реальном ответе есть только `embedding`. Поэтому по умолчанию включён `ONESMCP_SPARSE_MODE=local`: RouterAI считает тяжёлый dense-вектор и rerank, а лёгкие lexical sparse-веса запрашиваются у локальной службы. Это дешёвая часть расчёта; PID-фильтр не даёт собственному запросу гейтвея попасть в перехват. Явное значение `off` оставляет `sparse_indices`/`sparse_values` пустыми — поиск деградирует в плотный вектор + rerank.

### Про пропуск расчёта one-s-mcp

В сборке one-s-mcp есть переменные `ONESMCP_COMPUTE_PASS` и `ONESMCP_COMPUTE_SESSION` — пропуск для расчёта в серверной установке. На одиночной Windows-машине их нет: пропуска расчёта нет, `embedding_device=cpu`, сеанс ни к какой машине не привязан. Gateway их не использует и не перезаписывает. Подробный разбор — в отчёте `вынос-расчётов-эмбеддингов.md`, раздел 1.1.

## Быстрый старт

Нужны Windows и [uv](https://docs.astral.sh/uv/). Для перехвата эмбеддингов запускайте PowerShell от имени администратора: WinDivert требует прав.

1. Запустите гейтвей — разово через `uvx`:

   ```powershell
   uvx --from git+https://github.com/grevinden/onesmcp-gateway@v0.4.0 `
       onesmcp-gateway --host 0.0.0.0 --port 60180
   ```

   или из клонированного репозитория:

   ```powershell
   git clone https://github.com/grevinden/onesmcp-gateway.git
   cd onesmcp-gateway
   uv sync
   .\.venv\Scripts\onesmcp-gateway.exe --host 0.0.0.0 --port 60180
   ```

2. Задайте токены RouterAI (оба необязательны, без них соответствующий блок просто отключается):

   ```powershell
   setx ROUTERAI_API_KEY "sk-..."        # /v1/embeddings и /v1/rerank
   setx ROUTERAI_MCP_TOKEN "rmcp_..."    # каталог, баланс и история через MCP
   ```

   После `setx` перезапустите гейтвей и терминал.

3. Для автозапуска установите службу (подробности — ниже):

   ```powershell
   .\.venv\Scripts\onesmcp-gateway-service.exe install `
     --state-db "$env:APPDATA\ru.onesmcp.desktop\state.db"
   .\.venv\Scripts\onesmcp-gateway-service.exe start
   ```

4. Проверьте, что гейтвей отвечает:

   ```powershell
   Invoke-RestMethod http://127.0.0.1:60180/health
   ```

   В ответе должно быть `"status": "ok"`. Если перехват включён, в `embeddings_redirect` будет `"active": true`.

5. Подключите агента к `http://<IP-машины>:60180/mcp`, например в OpenCode:

   ```json
   "mcp": {
     "onesmcp-gateway": {
       "type": "remote",
       "url": "http://10.1.30.34:60180/mcp"
     }
   }
   ```

   Сначала вызовите `list_bases`, затем нужный инструмент с `"base": "<slug>"`. Инструменты `routerai__*` параметр `base` не принимают.

По умолчанию гейтвей слушает `0.0.0.0:60180`, MCP-путь — `/mcp`, health-check — `/health`.

### Ключи RouterAI: два независимых канала

У RouterAI два разных доступа, и один не заменяет другой.

| Ключ | Что открывает | Чего не делает |
|---|---|---|
| `ROUTERAI_API_KEY` (`sk-...`) | расчёт эмбеддингов и реранка: `POST /v1/embeddings`, `POST /v1/rerank`; при желании — чат | не даёт аналитику RouterAI |
| `ROUTERAI_MCP_TOKEN` (`rmcp-...`) | аналитику `routerai__*`: модели, цены, баланс, выписка, история | **не считает эмбеддинги**: в MCP нет инструмента, возвращающего вектор |

```mermaid
flowchart TD
    A["Что нужно приложению?"] --> B{"Расчёт эмбеддингов?"}
    B -->|"да"| C{"Есть ROUTERAI_API_KEY?"}
    C -->|"да"| D["RouterAI: /v1/embeddings"]
    C -->|"нет"| E["Локальная служба one-s-mcp"]
    B -->|"нет"| F{"Аналитика RouterAI?"}
    F -->|"да"| G{"Есть ROUTERAI_MCP_TOKEN?"}
    G -->|"да"| H["routerai__*: баланс, модели, выписка"]
    G -->|"нет"| I["Инструменты routerai__* не публикуются"]
    F -->|"нет"| J["Ключи не нужны"]
```

Ключи независимы: можно задать оба, только APK или только MCPK.

- **Только APK** — работает расчёт; аналитики `routerai__*` нет.
- **Только MCPK** — работает аналитика; эмбеддинги считает локальная служба (напрямую или через провайдер `local`). Если локальной службы нет, перехват не включается.
- **Оба** — полная схема: расчёт через RouterAI, аналитика через MCP.
- **Ни одного** — гейтвей публикует инструменты служб, перехват выключен, всё считается локально.

Платные инструменты MCP — `send_message` (вызов модели) и `generate_image` — закрыты: через открытый гейтвей любой в локальной сети мог бы списывать баланс. Для аналитики они не нужны.

### Служба Windows

Рекомендуемый способ автозапуска — служба `onesmcp-gateway` (`LocalSystem`, автостарт). Она не держит uvicorn в своём процессе, а запускает гейтвей дочерним процессом и перезапускает его при аварийном завершении.

```powershell
# Токены нужны в системном окружении: LocalSystem не видит пользовательские setx.
[Environment]::SetEnvironmentVariable('ROUTERAI_API_KEY', 'sk-...', 'Machine')
[Environment]::SetEnvironmentVariable('ROUTERAI_MCP_TOKEN', 'rmcp-...', 'Machine')

.\.venv\Scripts\onesmcp-gateway-service.exe install `
  --state-db "$env:APPDATA\ru.onesmcp.desktop\state.db"
.\.venv\Scripts\onesmcp-gateway-service.exe start
.\.venv\Scripts\onesmcp-gateway-service.exe status
```

Доступны команды `install`, `remove`, `start`, `stop`, `restart`, `status`. В `%PROGRAMDATA%\onesmcp-gateway\service.json` лежит только явный путь к `state.db`: `%APPDATA%` у `LocalSystem` указывает в другой профиль. Хост, порт, провайдер эмбеддингов и уровень лога читаются из окружения службы (`ONESMCP_GW_HOST`, `ONESMCP_GW_PORT`, `ONESMCP_EMBEDDINGS_PROVIDER`, `ONESMCP_EMBEDDINGS_TARGET`, `ONESMCP_GW_LOG`, `ONESMCP_GW_REDIRECT_POLL`). Смена этих переменных не требует переустановки службы — достаточно её перезапустить.

Дочерний процесс запускается с `--event-log`: логи гейтвея, старт и перезапуски пишутся в журнал `Application` с источником `onesmcp-gateway`. Источник регистрируется при установке. Старую задачу планировщика `one-s-mcp-gateway` после установки службы нужно отключить, чтобы не было двух копий гейтвея.

## Что вы получите

- **Один стабильный адрес** вместо настройки девяти локальных портов: `http://<IP-машины>:60180/mcp`.
- **Все инструменты служб** как `<служба>__<инструмент>` и общий `list_bases`: база, имя, активность, служба, порт, доступность, число инструментов.
- **Аналитику RouterAI** как `routerai__*`: каталог моделей, документация, баланс, выписка и история. Платные `send_message` и `generate_image`, а также любые новые неизвестные инструменты **не публикуются** и отвергаются вызовом — удалённый агент не сможет списать баланс через открытый гейтвей.
- **Расчёт эмбеддингов вне машины** — через RouterAI или собственную GPU-службу, без правки бинарников one-s-mcp и без занятия локального порта.
- **Автозапуск и перезапуск** как Windows-служба; логи — в журнале событий `Application`.
- **Автоматический подхват смены портов**: гейтвей читает `port_embeddings` из `state.db` и раз в секунду проверяет, не изменился ли он. Фильтр перехвата пересоздаётся без перезапуска гейтвея.
- **Наблюдаемость**: `/health` показывает провайдера, состояние перехвата, счётчики запросов и что происходит сейчас — `indexing` или `search`.

### Выбор источника расчёта

Всё управляется настройками. Переменная `ONESMCP_EMBEDDINGS_PROVIDER` принимает `auto` (по умолчанию), `local` или `routerai`.

```mermaid
flowchart TD
    A["ONESMCP_EMBEDDINGS_PROVIDER"] -->|"local"| L["Локальная служба"]
    A -->|"routerai"| R["RouterAI"]
    A -->|"auto"| B{"Задан ONESMCP_EMBEDDINGS_TARGET?"}
    B -->|"да, служба отвечает"| L
    B -->|"нет"| C{"Задан ROUTERAI_API_KEY?"}
    C -->|"да"| R
    C -->|"нет"| D{"Адрес по умолчанию отвечает?"}
    D -->|"да"| L
    D -->|"нет"| R
```

При `ONESMCP_EMBEDDINGS_PROVIDER=local` используется локальная служба со всеми точными sparse-весами одним вызовом `/encode_hybrid`. При `routerai` — только OpenAI-совместимый API. MCP-прокси работает отдельно: он просто публикует аналитические инструменты, если есть `ROUTERAI_MCP_TOKEN`. Расчётных инструментов у MCP-сервера RouterAI нет, поэтому он не является бэкендом для эмбеддингов — через него идут только `routerai__*` (каталог, баланс, история).

Отключить перехват можно флагом `--no-embeddings-redirect`.

### Инструменты RouterAI

Через гейтвей доступны только аналитические инструменты:

`list_models`, `get_model`, `list_model_endpoints`, `search_docs`, `get_doc`, `get_balance`, `get_top_up_link`, `get_statement`, `get_generation`.

Платные `send_message` и `generate_image`, а также любые неизвестные инструменты RouterAI не публикуются и отвергаются вызовом. Вызов платного инструмента возвращает ошибку:

```text
Инструмент RouterAI send_message не разрешён через gateway:
доступны только аналитические инструменты.
```

## Как это контролировать

### `/health`

Главный экран состояния — `GET /health`. Ключевые поля:

```json
{
  "status": "ok",
  "bases": 6,
  "embeddings_redirect": {
    "active": true,
    "port": 58682,
    "selection_reason": "задан ROUTERAI_API_KEY",
    "busy_with": null,
    "bulk_requests": 0,
    "search_requests": 0,
    "provider": {
      "provider": "routerai",
      "model": "baai/bge-m3",
      "sparse_mode": "local",
      "api_key_configured": true,
      "requests": 12,
      "errors": 0
    }
  },
  "routerai_mcp": {
    "connected": true,
    "allowed_tools": ["get_balance", "list_models"],
    "blocked_tools": ["generate_image", "send_message"],
    "error": null
  }
}
```

| Поле | Что показывает |
|---|---|
| `status`, `bases` | состояние гейтвея и число доступных баз |
| `services` | каждая служба: онлайн или нет, сколько баз |
| `embeddings_redirect.active` | работает ли перехват |
| `embeddings_redirect.port` | текущий `port_embeddings` |
| `embeddings_redirect.selection_reason` | почему выбран этот провайдер |
| `embeddings_redirect.busy_with` | `indexing`, `search` или `null` |
| `embeddings_redirect.bulk_requests`, `search_requests` | сколько запросов каждого типа |
| `embeddings_redirect.provider` | провайдер, модель, счётчики, признак ключа |
| `embeddings_redirect.errors`, `last_error` | ошибки перехвата |
| `routerai_mcp.connected`, `allowed_tools`, `blocked_tools` | состояние MCP-прокси |

### Что происходит сейчас

Поле `busy_with` отвечает на вопрос «чем занят расчёт прямо сейчас». Метки те же, что у исходной службы эмбеддингов:

```mermaid
stateDiagram-v2
    state "Свободно" as idle
    state "Индексация" as indexing
    state "Поиск" as search
    [*] --> idle
    idle --> indexing: bulk=true
    idle --> search: bulk=false
    indexing --> idle: ответ отправлен
    search --> idle: ответ отправлен
```

`indexing` — идёт пакетная индексация (`bulk=true`), `search` — поисковый запрос. Если оба счётчика нулевые, расчёт сейчас не идёт.

### Журнал и служба

```powershell
Get-Service onesmcp-gateway
.\.venv\Scripts\onesmcp-gateway-service.exe status
.\.venv\Scripts\onesmcp-gateway-service.exe restart
```

События гейтвея и службы — в журнале `Application`, источник `onesmcp-gateway`:

```powershell
Get-WinEvent -LogName Application -MaxEvents 20 |
  Where-Object ProviderName -eq "onesmcp-gateway"
```

### Доступ

Гейтвей открыт в локальной сети и **не требует авторизации** — это осознанный выбор для доверенной сети. Закройте порт 60180 брандмауэром для чужих IP или поставьте гейтвей за reverse proxy с TLS.

Токены читаются только из окружения. Провайдер и MCP-прокси вырезают их из текстов ошибок; `/health` показывает лишь признак `api_key_configured` и список инструментов. Платные вызовы моделей через гейтвей запрещены.

## Настройки

Ключевые переменные (все необязательны, кроме токенов):

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `ROUTERAI_API_KEY` | — | ключ OpenAI-совместимого API (`sk-...`) |
| `ROUTERAI_MCP_TOKEN` | — | токен MCP-сервера (`rmcp-...`) |
| `ONESMCP_EMBEDDINGS_PROVIDER` | `auto` | `auto`, `local` или `routerai` |
| `ONESMCP_EMBEDDINGS_TARGET` | `http://onesmcp-embeddings:60174` | адрес локальной службы; в `auto` имеет приоритет |
| `ONESMCP_SPARSE_MODE` | `local` | `local` (лёгкие sparse локально) или `off` |
| `ONESMCP_GW_HOST` / `ONESMCP_GW_PORT` | `0.0.0.0` / `60180` | адрес и порт гейтвея |

Полный список переменных, флаги командной строки, поля `/health` и команды службы — в [docs/reference.md](docs/reference.md).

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
  HTTP-роутер `/encode`, `/encode_hybrid`, `/rerank`, `/stats`, счётчики запросов;
- `src/onesmcp_gateway/eventlog.py` — обработчик логирования в журнал `Application`;
- `src/onesmcp_gateway/winservice.py` — Windows-служба и её CLI;
- `src/onesmcp_gateway/bootstrap.py` — диагностика целостности бинарников one-s-mcp;
- `tests/` — тесты конфигурации, HTTP-роутера и запрета платных инструментов;
- `verify.py` — приёмка через LAN-адрес.

## Лицензия

MIT. См. [LICENSE](LICENSE).
