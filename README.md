# onesmcp-gateway

Один MCP-адрес для всех локальных служб one-s-mcp и расчёт эмбеддингов на своей GPU-службе (tower), через RouterAI или локально. Работает на Windows как служба с автозапуском.

## Перенос на другую систему

Полная инструкция — [`docs/HANDOVER.md`](docs/HANDOVER.md): версии и релизы
обоих репозиториев, переменные окружения, порядок установки служб, приёмка и
список устаревших файлов, которые не нужно копировать. История разбора — в
[`docs/EMBEDDINGS_REPORT.md`](docs/EMBEDDINGS_REPORT.md).

## Что это

one-s-mcp поднимает на машине десяток служб, и каждая слушает только `127.0.0.1`. Агенту из локальной сети к ним не подключиться. Вдобавок супервизор one-s-mcp жёстко прописывает службам `ONESMCP_EMBEDDINGS_URL=http://127.0.0.1:<port_embeddings>`: переменные окружения и `.env` перезаписываются, а правка `.pyd` ломает проверку целостности приложения.

Гейтвей закрывает обе задачи: публикует один MCP-сервер на все интерфейсы машины и перехватывает локальный порт эмбеддингов, отдавая расчёт цепочке tower → RouterAI → локальная служба. Файлы one-s-mcp не меняются, локальный порт не занимается.

```mermaid
flowchart LR
    A["Агент в локальной сети"] -->|"MCP /mcp"| G["Гейтвей :60180"]
    G --> S1["helpsearch"]
    G --> S2["codemetadata"]
    G --> S3["остальные службы"]
    S2 -->|"127.0.0.1:port_embeddings"| W["Перехват WinDivert"]
    W --> H["HTTP-роутер гейтвея"]
    H -->|"первым, если доступен"| T["tower (GPU)"]
    H -->|"dense и rerank, если tower недоступен"| RA["RouterAI"]
    H -->|"sparse, если tower недоступен"| LS["Локальная служба"]
    G -->|"routerai__*"| M["RouterAI MCP"]
```

### Что происходит с запросом эмбеддингов

```mermaid
sequenceDiagram
    participant S as Служба one-s-mcp
    participant W as WinDivert
    participant G as HTTP-роутер
    participant T as tower (GPU)
    S->>W: POST /encode_hybrid
    W->>G: пакет на порт роутера
    G->>T: /encode_hybrid — dense + sparse
    T-->>G: dense + sparse
    Note over G: если tower недоступен —<br/>RouterAI считает dense, локальная служба — sparse
    G-->>W: ответ в формате службы
    W-->>S: vectors
```

Перехваченные запросы обслуживает цепочка из трёх звеньев. Порядок — по цене:
сначала бесплатная машина-помощник (tower), затем платный RouterAI, последней —
локальная служба на этой машине. **Любая ошибка звена — отказ соединения,
таймаут, HTTP 4xx/5xx, битый или неполный ответ, любое исключение — переводит
запрос на следующее звено.** Цепочка не останавливается на первом отказе и не
подменяет ошибку пустым ответом.

| Вызов службы one-s-mcp | tower | RouterAI | локальная служба |
|---|---|---|---|
| `POST /encode` | `POST /encode` | `POST /v1/embeddings` | `POST /encode` |
| `POST /encode_hybrid` | `POST /encode_hybrid` (dense+sparse) | dense от RouterAI, sparse у локальной службы | `POST /encode_hybrid` |
| `POST /rerank` | `POST /rerank` | `POST /v1/rerank` | `POST /rerank` |
| `GET /stats`, `/health` | — | — | синтетический ответ цепочки |

RouterAI не возвращает разреженные веса bge-m3: в OpenAPI-схеме и реальном ответе есть только `embedding`. Поэтому при расчёте на RouterAI плотный вектор приходит от него, а sparse-веса (BM25) — всегда от службы с bge-m3, то есть от локальной. Если локальная служба не ответила, гибридный запрос завершается ошибкой `sparse_unavailable`: молчаливой деградации до плотного вектора нет. PID-фильтр не даёт собственному запросу гейтвея попасть в перехват.

### Ошибки звеньев

Правило одно: ошибка звена — это повод идти дальше, а не повод вернуть ошибку
клиенту. Ошибкой считается отказ соединения, таймаут, HTTP 4xx/5xx, битый или
неполный ответ и любое исключение внутри звена.

- `POST /encode` и `POST /rerank`: tower → RouterAI → локальная служба. Первое
  звено, вернувшее корректный ответ, обрабатывает запрос.
- `POST /encode_hybrid`: tower (dense + sparse) → RouterAI (dense) + локальная
  служба (sparse) → локальная служба (dense + sparse). Если не удался и
  локальный полный гибрид, возвращается `503 sparse_unavailable`: плотный
  вектор без BM25 не отдаётся.
- Если отказали все три звена, запрос всё равно получает однозначный ответ:
  `503` с ошибкой последнего звена. Он не зависает и не выдаётся за успешный.
- Проверка `/stats` у tower — только подсказка. Если она прошла, а сам
  `/encode*` или `/rerank` вернул ошибку, это всё равно отказ звена: запрос
  уходит на RouterAI.
- `by_tier` считает успешные ответы звеньев, `fallbacks` — неудачные попытки,
  `last_fallback` — последнюю причину отказа.

### Машина-помощник (tower)

tower — логическое имя первого звена цепочки. Сейчас это сервер `192.168.1.99`
(в `hosts`: `onesmcp-embeddings`, `nas`, `nas.local`), на котором служба
`onesmcp-embeddings` работает контейнером. Пользователь обновляет контейнер
вручную из собранного образа последней версии; SSH с рабочей машины нет.
Gateway обращается по алиасу `onesmcp-embeddings` и подхватывает новую версию
без перезапуска.

Служба — не вторая установка one-s-mcp и не второй гейтвей: только HTTP-служба
расчёта, которая говорит тем же протоколом, что встроенная `mcp_embeddings`.

| Роут | Что считает |
|---|---|
| `GET /stats`, `GET /health` | состояние модели и реранкера |
| `POST /encode` | плотные векторы `BAAI/bge-m3` |
| `POST /encode_hybrid` | плотные и разреженные (sparse/BM25) веса `BAAI/bge-m3` |
| `POST /rerank` | переранжирование `BAAI/bge-reranker-v2-m3` |

Актуальная версия — `v0.1.13`: живая панель `/dashboard` на NiceGUI
обновляется событиями и группирует статистику по клиентам — IP (гейтвей
передаёт `X-Forwarded-For`), User-Agent, активные запросы, маршруты, поток и
последние отказы. Транспорт — FastAPI + uvicorn, занятость GPU ждёт в очереди
(отказ — только `503 warming_up` с `Retry-After: 15`); контекст 8192 токена по
умолчанию, текущие параметры модели в `/stats`, `/v1/models` и на дашборде,
OpenAI-совместимые `/v1/embeddings` и `/v1/models`, пустой список текстов
возвращает пустой результат. Рабочий сервер обновляется из образа
`ghcr.io/grevinden/onesmcp-embeddings:0.1.13` (CUDA 13) вручную. Если сервер
поднимается заново из исходников, допустим запуск пакетом:

```bash
uv tool install --from git+https://github.com/grevinden/onesmcp-embeddings@v0.1.13 \
    onesmcp-embeddings-linux
```

Готовый юнит systemd — `onesmcp-embeddings.service` в том же репозитории. Для
автозапуска без входа в сессию: `loginctl enable-linger "$USER"`. По умолчанию
служба слушает `127.0.0.1:60174`; контейнер на `192.168.1.99` должен слушать
`0.0.0.0:60174`, а порт нужно ограничить доверенными адресами — авторизации у
службы нет. Модели скачиваются при первом старте в `HF_HOME` (по умолчанию
`~/.cache/huggingface`).

На Windows имя `onesmcp-embeddings` должно резолвиться в `192.168.1.99` (запись в
`hosts`: `192.168.1.99 onesmcp-embeddings nas nas.local`): по умолчанию гейтвей ходит на
`http://onesmcp-embeddings:60174`. Проверка:

```bash
curl -s http://onesmcp-embeddings:60174/stats
```

Ожидаемо: `"version":"0.1.13"`, `"model_loaded":true`, `"reranker_loaded":true`,
`"device":"cuda"`, `"model_name":"BAAI/bge-m3"` и блок `model_parameters`
(`context_length=8192`, `embedding_dimensions=1024`, `fp16`, реранкер). `GET
/v1/models` отдаёт те же параметры в карточках моделей, а дашборд
`http://tower:60174/dashboard` показывает клиентов и их активные запросы,
поток, доли маршрутов и полосы «клиент × маршрут», а также последние отказы. Пока tower отвечает, все три расчёта — dense,
sparse (BM25) и rerank — идут на него, и это бесплатно. Поиск, слияние выдачи и
базы остаются на Windows: tower считает только векторы и оценки.

### Доступ через интернет: TLS и Basic-авторизация

Служба может стоять за реверс-прокси, который снаружи принимает HTTPS с
Basic-авторизацией и передаёт запрос внутреннему `onesmcp-embeddings` уже без
шифрования. Гейтвей работает TLS-клиентом: достаточно указать адрес с `https://`,
логин и пароль. Учётные данные лучше держать в отдельных переменных, а не в URL:
URL виден в списке процессов и в аргументах службы.

```powershell
setx ONESMCP_EMBEDDINGS_TARGET   "https://edge.example.com/embeddings"
setx ONESMCP_EMBEDDINGS_USERNAME "user"
setx ONESMCP_EMBEDDINGS_PASSWORD "password"

# если у прокси собственный CA, а не публичный
setx ONESMCP_EMBEDDINGS_CA_BUNDLE "C:\certs\edge-ca.pem"
```

Допустим и вариант `https://user:password@edge.example.com/embeddings`, но
отдельные переменные безопаснее: `ONESMCP_EMBEDDINGS_PASSWORD` сильнее пароля из
URL. Путь в конце адреса (`/embeddings`) — префикс, под которым прокси
опубликовал службу; гейтвей добавляет к нему `/stats`, `/encode`,
`/encode_hybrid` и `/rerank`. Сертификат проверяется по системным CA или по
файлу из `ONESMCP_EMBEDDINGS_CA_BUNDLE`; отключить проверку можно только явно —
`ONESMCP_EMBEDDINGS_TLS_VERIFY=0` (не рекомендуется). Секреты не попадают в
`/health`, логи и сообщения об ошибках, а при редиректе на другой хост заголовок
`Authorization` не передаётся.

### Про пропуск расчёта one-s-mcp

В сборке one-s-mcp есть переменные `ONESMCP_COMPUTE_PASS` и `ONESMCP_COMPUTE_SESSION` — пропуск для расчёта в серверной установке. На одиночной Windows-машине их нет: пропуска расчёта нет, `embedding_device=cpu`, сеанс ни к какой машине не привязан. Gateway их не использует и не перезаписывает. Подробный разбор — в отчёте `вынос-расчётов-эмбеддингов.md`, раздел 1.1.

## Быстрый старт

Нужны Windows и [uv](https://docs.astral.sh/uv/). Для перехвата эмбеддингов запускайте PowerShell от имени администратора: WinDivert требует прав.

1. Запустите гейтвей — разово через `uvx`:

   ```powershell
   uvx --from git+https://github.com/grevinden/onesmcp-gateway@v0.6.4 `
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

   Сначала вызовите `list_bases`, затем нужный инструмент с `"base": "<slug>"`. Инструменты `routerai__*` параметр `base` не принимают. `list_bases` перечитывает настройки десктопа, поэтому добавленную в десктопе конфигурацию видно без перезапуска гейтвея; ошибка про неизвестную базу содержит перечень допустимых slug.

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

Доступны команды `install`, `remove`, `start`, `stop`, `restart`, `status`. В `%PROGRAMDATA%\onesmcp-gateway\service.json` лежит только явный путь к `state.db`: `%APPDATA%` у `LocalSystem` указывает в другой профиль. Хост, порт, адрес машины-помощника и уровень лога читаются из окружения службы (`ONESMCP_GW_HOST`, `ONESMCP_GW_PORT`, `ONESMCP_EMBEDDINGS_TARGET`, `ONESMCP_GW_LOG`, `ONESMCP_GW_REDIRECT_POLL`). Смена этих переменных не требует переустановки службы — достаточно её перезапустить.

Дочерний процесс запускается с `--event-log`: логи гейтвея, старт и перезапуски пишутся в журнал `Application` с источником `onesmcp-gateway`. Источник регистрируется при установке. Старую задачу планировщика `one-s-mcp-gateway` после установки службы нужно отключить, чтобы не было двух копий гейтвея.

## Что вы получите

- **Один стабильный адрес** вместо настройки девяти локальных портов: `http://<IP-машины>:60180/mcp`.
- **Все инструменты служб** как `<служба>__<инструмент>` и общий `list_bases`: база, имя, активность, отдающие её службы; по каждой службе — доступность и число инструментов и баз. Описания инструментов — без портового шума, параметр `base` принимает любой slug из `list_bases` (перечень обновляется на лету), а `instructions` сервера объясняют агенту порядок работы ещё до первого вызова.
- **Аналитику RouterAI** как `routerai__*`: каталог моделей, документация, баланс, выписка и история. Платные `send_message` и `generate_image`, а также любые новые неизвестные инструменты **не публикуются** и отвергаются вызовом — удалённый агент не сможет списать баланс через открытый гейтвей.
- **Расчёт эмбеддингов вне машины** — через RouterAI или собственную GPU-службу, без правки бинарников one-s-mcp и без занятия локального порта.
- **Автозапуск и перезапуск** как Windows-служба; логи — в журнале событий `Application`.
- **Автоматический подхват смены портов**: гейтвей читает `port_embeddings` из `state.db` и раз в секунду проверяет, не изменился ли он. Фильтр перехвата пересоздаётся без перезапуска гейтвея.
- **Проброс к родной службе**: запрос с заголовком `X-Gateway-Passthrough` гейтвей передаёт напрямую на `port_embeddings` своими пакетами — путь к родной службе эмбеддингов, пока она запущена (супервизор десктопа поднимает её сам, трафика порта перехват не отдаёт ему). Счётчик — в `/health` (`passthrough_requests`).
- **Сторож родной службы**: раз в минуту гейтвей пробует `GET /stats` на `port_embeddings` своими пакетами. Пока перехват отвечает всегда, смерть локальной ноги была бы видна только по упавшему запросу; теперь в `/health` есть `native.online`/`checked_at`, переходы пишутся в журнал: WARNING «родная служба недоступна» с перечнем последствий (sparse-веса гибридного поиска и локальный rerank).
- **Наблюдаемость**: `/health` показывает, что именно запущено (`build`: версия, git SHA, грязное дерево), провайдера, состояние перехвата и сторожа, счётчики запросов и что происходит сейчас — `indexing` или `search`.

### Выбор источника расчёта

Порядок фиксирован и продиктован ценой: сначала бесплатная машина-помощник
(tower), затем платный RouterAI, последней — медленная локальная служба на этой
машине. Проверка идёт в каждом запросе, а не один раз при старте.

```mermaid
flowchart LR
    Q["Запрос /encode, /encode_hybrid, /rerank"] --> T{"tower вернул корректный ответ?"}
    T -->|"да"| TW["Считает tower"]
    T -->|"нет"| R{"RouterAI настроен и вернул корректный ответ?"}
    R -->|"да"| RW["Считает RouterAI"]
    R -->|"нет"| L["Считает локальная служба"]
```

Локальная служба — последнее звено и источник sparse-весов (BM25). Если
RouterAI считает dense, sparse всё равно запрашивается у неё; если не отвечает
и она, гибридный запрос возвращает ошибку `sparse_unavailable`, а не тихо
теряет BM25. MCP-прокси работает отдельно: он публикует только аналитические
`routerai__*` и не участвует в расчёте эмбеддингов.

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
  "build": {"version": "0.6.0", "git_sha": "fe70ae7", "dirty": false},
  "bases": 6,
  "embeddings_redirect": {
    "active": true,
    "port": 58682,
    "selection_reason": "tower → RouterAI → локальная служба",
    "native": {"online": true, "checked_at": "2026-12-07T22:10:04+00:00"},
    "busy_with": null,
    "bulk_requests": 0,
    "search_requests": 0,
    "provider": {
      "provider": "chain",
      "order": ["tower", "routerai", "local"],
      "by_tier": {"tower": 0, "routerai": 12, "local": 3},
      "fallbacks": 3,
      "last_fallback": "routerai: ...",
      "tower": {"base_url": "http://onesmcp-embeddings:60174", "requests": 0, "errors": 0},
      "routerai": {"api_key_configured": true, "requests": 12, "errors": 0},
      "local": {"dynamic_port": true, "requests": 3, "errors": 0}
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
| `embeddings_redirect.selection_reason` | порядок цепочки и причина |
| `embeddings_redirect.busy_with` | `indexing`, `search` или `null` |
| `embeddings_redirect.bulk_requests`, `search_requests` | сколько запросов каждого типа |
| `embeddings_redirect.provider` | звенья цепочки, счётчики, фолбэки |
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
| `ONESMCP_EMBEDDINGS_TARGET` | `http://onesmcp-embeddings:60174` | адрес первого звена; допустимы `https://`, путь-префикс и userinfo |
| `ONESMCP_EMBEDDINGS_USERNAME` / `ONESMCP_EMBEDDINGS_PASSWORD` | — | Basic-авторизация на реверс-прокси; сильнее userinfo из URL |
| `ONESMCP_EMBEDDINGS_CA_BUNDLE` | — | PEM-файл CA для проверки TLS-сертификата прокси |
| `ONESMCP_EMBEDDINGS_TLS_VERIFY` | `1` | `0` — отключить проверку сертификата (не рекомендуется) |
| `ONESMCP_BUSY_RETRY_SECONDS` | `20` | бюджет ожидания занятого звена (503 с `Retry-After`), с |
| `ONESMCP_GW_HOST` / `ONESMCP_GW_PORT` | `0.0.0.0` / `60180` | адрес и порт гейтвея |

Порядок звеньев фиксирован: tower → RouterAI → локальная служба. Отдельной
переменной выбора провайдера и режима sparse больше нет.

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
- `docs/HANDOVER.md` — перенос на другую систему; `docs/EMBEDDINGS_REPORT.md` — история разбора; `docs/reference.md` — справка;
- `tools/verify_gpu.py` — сквозная проверка GPU-трафика от PID `codemetadata`;
- `verify.py` — приёмка через MCP, включая запрет платного вызова;

## Лицензия

MIT. См. [LICENSE](LICENSE).
