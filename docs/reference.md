# Справочник

Полные таблицы настроек, полей состояния и команд. Для первого запуска они не нужны — начните с [README](../README.md). Для переноса на другую машину — [HANDOVER.md](HANDOVER.md), история разбора — [EMBEDDINGS_REPORT.md](EMBEDDINGS_REPORT.md).

## Ключи и каналы

Ключи независимы и открывают разные каналы; один не заменяет другой.

| Ключ | Канал | Что даёт | Чего не даёт |
|---|---|---|---|
| `ROUTERAI_API_KEY` | HTTP API | `/v1/embeddings` (`baai/bge-m3`, 1024), `/v1/rerank` (`cohere/rerank-v3.5`), чат | аналитику `routerai__*` |
| `ROUTERAI_MCP_TOKEN` | MCP | `routerai__*`: модели, цены, баланс, выписка, история | эмбеддинги и реранк: в MCP нет инструмента, возвращающего вектор |

Порядок расчёта фиксирован: tower (бесплатно) → RouterAI (платно) → локальная
служба на этой машине (медленно, но всегда). Доступность проверяется в каждом
запросе.

**Любая ошибка звена** — отказ соединения, таймаут, HTTP 4xx/5xx, битый ответ
или исключение — переводит запрос на следующее звено. Цепочка не
останавливается на первом отказе.

| Набор | Расчёт эмбеддингов | Аналитика `routerai__*` |
|---|---|---|
| только `ROUTERAI_API_KEY` | tower → RouterAI → локальная служба | нет |
| только `ROUTERAI_MCP_TOKEN` | tower → локальная служба (RouterAI без ключа пропускается) | да |
| оба | tower → RouterAI → локальная служба | да |
| ни одного | tower → локальная служба | нет |

Локальная служба — последнее звено и источник sparse-весов (BM25). Если она не
ответила, гибридный запрос завершается ошибкой `sparse_unavailable`, а не
отдаёт плотный вектор без BM25. Перехват включается независимо от доступности
звеньев: цепочка проверяет их на каждом запросе, поэтому tower или RouterAI
могут появиться позже без перезапуска гейтвея.

### Ошибки звеньев

Для `/encode` и `/rerank`: tower → RouterAI → локальная служба; первое звено с
корректным ответом обслуживает запрос. Для `/encode_hybrid`: tower → RouterAI
(dense) + локальная служба (sparse) → локальная служба (dense + sparse). Если
не удался и локальный гибрид — `503 sparse_unavailable`. Если отказали все три
звена — `503` с ошибкой последнего; запрос не зависает. Проверка `/stats` у
tower — только подсказка: ошибка самого запроса всё равно уводит его дальше.
`by_tier` — успехи, `fallbacks` — отказы, `last_fallback` — последняя причина.

Платные инструменты MCP (`send_message`, `generate_image`) не публикуются и отвергаются вызовом.

## Машина-помощник (tower)

tower — логическое имя первого звена. Сейчас это сервер `192.168.1.99`
(алиасы в `hosts`: `onesmcp-embeddings`, `nas`, `nas.local`), где служба
`onesmcp-embeddings` работает контейнером; пользователь обновляет его вручную
из собранного образа последней версии. Репозиторий —
`grevinden/onesmcp-embeddings`, актуальная версия 0.1.14. Это клон расчётной
части `mcp_embeddings`, а не установка one-s-mcp: она отдаёт `/stats`,
`/encode`, `/encode_hybrid` и `/rerank`, считает dense, sparse (BM25) и rerank
моделями `BAAI/bge-m3` и `BAAI/bge-reranker-v2-m3`; MCP, баз и поиска в ней нет.
В 0.1.3–0.1.5 добавлены OpenAI-совместимые `/v1/embeddings` и `/v1/models`,
Docker-образ (CUDA 13, GHCR), дашборд с `/metrics`, автозагрузка моделей с
прогрессом и экономная загрузка файлов моделей (без лишних ~2.27 ГБ). В 0.1.6–0.1.8
добавлены коды отказов, повтор прогрева и текущие параметры модели: `/stats` и
`/metrics` отдают `model_parameters`, `/v1/models` — `context_length` (8192),
`dimensions` (1024), `device`, `fp16`, `role` и `parameters`, дашборд показывает
их карточками. В 0.1.9 пустой список текстов возвращает пустой
результат, а не `500`; границы протокола проверены живой нагрузкой через
внешний HTTPS-прокси. В 0.1.10 транспорт переписан на FastAPI + uvicorn,
дашборд стал страницей NiceGUI `/dashboard`, а занятость GPU ждёт в очереди:
`503` остался только для `warming_up` с `Retry-After: 15`. В 0.1.11 панель
обновляется событиями и группирует статистику по клиентам: IP и User-Agent,
активные запросы, схема потока, доли маршрутов и полосы «клиент × маршрут»;
в 0.1.12 строки таблиц получили уникальные ключи, а адрес из `X-Forwarded-For`
описан как непроверяемые данные клиента; в 0.1.14 появился маршрут
`/encode_colbert` — dense, sparse и ColBERT за один проход (до 512 текстов),
и `/stats` с `/v1/models` сообщают `capabilities`.

Установка — `uv tool install --from git+https://github.com/grevinden/onesmcp-embeddings@v0.1.14 onesmcp-embeddings-linux`,
systemd-юнит `onesmcp-embeddings.service` из того же репозитория. Слушает
`127.0.0.1:60174`; для доступа по сети — `ONESMCP_EMBEDDINGS_HOST=0.0.0.0` и
ограничение порта фаерволом (авторизации нет). Проверка — `GET /stats`:
`model_loaded`, `reranker_loaded`, `device`. Пока tower доступен, гейтвей
считает на нём всё; поиск и слияние остаются на Windows. Подробнее — в
[README](../README.md#машина-помощник-tower).

### Транспорт до первого звена

Гейтвей умеет ходить к службе напрямую по `http://`, через TLS (`https://`) и
через реверс-прокси с Basic-авторизацией. Адрес задаётся
`ONESMCP_EMBEDDINGS_TARGET`; допускается путь-префикс
(`https://edge.example.com/embeddings`) — он сохраняется при вызове `/stats`,
`/encode`, `/encode_hybrid` и `/rerank`. Учётные данные берутся из userinfo URL
(`https://user:pass@host`) или из `ONESMCP_EMBEDDINGS_USERNAME` и
`ONESMCP_EMBEDDINGS_PASSWORD`; переменные сильнее URL. Пароль в URL виден в
списке процессов, поэтому предпочтительны отдельные переменные.

Сертификат проверяется по системным CA; собственный CA прокси задаётся
`ONESMCP_EMBEDDINGS_CA_BUNDLE` (PEM). Отключение проверки — только явное,
`ONESMCP_EMBEDDINGS_TLS_VERIFY=0`. Секреты вычищаются из `/health`, логов и
текстов ошибок; при редиректе на другой хост `Authorization` не передаётся.
Basic-авторизация по `http://` передаёт пароль открытым текстом — гейтвей
предупреждает об этом в логе.

## Переменные окружения

Все переменные необязательны, кроме токенов — без них соответствующий функционал отключается.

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
| `ONESMCP_EMBEDDINGS_TARGET` | `http://onesmcp-embeddings:60174` | адрес первого звена; допустимы `https://`, путь-префикс и userinfo |
| `ONESMCP_EMBEDDINGS_USERNAME` / `ONESMCP_EMBEDDINGS_PASSWORD` | — | Basic-авторизация на реверс-прокси; сильнее userinfo из URL |
| `ONESMCP_EMBEDDINGS_CA_BUNDLE` | — | PEM-файл CA для проверки TLS-сертификата прокси |
| `ONESMCP_EMBEDDINGS_TLS_VERIFY` | `1` | `0` — отключить проверку сертификата (не рекомендуется) |
| `ONESMCP_EMBEDDINGS_TIMEOUT` | `3600` | таймаут локального гибридного расчёта, с |
| `ONESMCP_BUSY_RETRY_SECONDS` | `20` | бюджет ожидания занятого звена, с; нечисловое значение → умолчание |
| `ONESMCP_GW_HOST` | `0.0.0.0` | адрес прослушивания |
| `ONESMCP_GW_PORT` | `60180` | порт гейтвея |
| `ONESMCP_DESKTOP_DB` | `%APPDATA%\ru.onesmcp.desktop\state.db` | БД настроек десктопа |
| `ONESMCP_GW_LOG` | `INFO` | уровень логирования |
| `ONESMCP_GW_REDIRECT_POLL` | `1` | период проверки `port_embeddings`, с |

## Флаги командной строки

| Флаг | Назначение |
|---|---|
| `--host` | адрес прослушивания (по умолчанию `0.0.0.0`) |
| `--port` | порт (по умолчанию `60180`) |
| `--state-db` | явный путь к `state.db` десктопа |
| `--log-level` | уровень логирования |
| `--embeddings-target` | адрес машины-помощника (tower) |
| `--redirect-poll` | период проверки `port_embeddings`, с |
| `--no-embeddings-redirect` | отключить перехват эмбеддингов |
| `--event-log` | писать в журнал событий Windows вместо stderr (используется службой) |

## Поля `/health`

| Поле | Что показывает |
|---|---|
| `status` | `ok`, если гейтвей отвечает |
| `bases` | число доступных баз |
| `services` | каждая служба: `online`, число баз |
| `embeddings_redirect.supported` | поддерживает ли платформа перехват |
| `embeddings_redirect.active` | работает ли перехват сейчас |
| `embeddings_redirect.port` | текущий `port_embeddings` из `state.db` |
| `embeddings_redirect.http_port` | порт HTTP-роутера гейтвея |
| `embeddings_redirect.selection_reason` | порядок цепочки и причина |
| `embeddings_redirect.busy_with` | `indexing`, `search` или `null` |
| `embeddings_redirect.bulk_requests` | сколько пакетных запросов (`bulk=true`) прошло |
| `embeddings_redirect.search_requests` | сколько поисковых запросов прошло |
| `embeddings_redirect.last_request_at` | время последнего запроса |
| `embeddings_redirect.last_batch_texts` | размер последней пачки текстов |
| `embeddings_redirect.requests` | всего запросов через роутер |
| `embeddings_redirect.provider_calls` | вызовов провайдера |
| `embeddings_redirect.errors`, `last_error` | ошибки роутера |
| `embeddings_redirect.provider` | звенья цепочки, счётчики, фолбэки |
| `embeddings_redirect.provider.by_tier` | сколько успешных вызовов на каждом звене |
| `embeddings_redirect.provider.fallbacks` | сколько раз звено отказало и запрос ушёл дальше |
| `embeddings_redirect.provider.busy_retries` | сколько раз запрос дождался занятого звена (`Retry-After`) |
| `embeddings_redirect.provider.last_fallback` | последний отказ и его причина |
| `embeddings_redirect.packets_in`, `packets_out`, `own_packets` | счётчики перехвата |
| `embeddings_redirect.pids`, `last_pid` | процессы, чьи запросы перехвачены |
| `routerai_mcp.configured` | задан ли `ROUTERAI_MCP_TOKEN` |
| `routerai_mcp.connected` | установлена ли MCP-сессия |
| `routerai_mcp.server`, `version` | имя и версия MCP-сервера RouterAI |
| `routerai_mcp.allowed_tools` | опубликованные аналитические инструменты |
| `routerai_mcp.blocked_tools` | запрещённые платные инструменты |
| `routerai_mcp.error` | текст последней ошибки MCP-прокси |

## Инструменты RouterAI

Разрешены только аналитические:

`list_models`, `get_model`, `list_model_endpoints`, `search_docs`, `get_doc`,
`get_balance`, `get_top_up_link`, `get_statement`, `get_generation`.

Запрещены и не публикуются: `send_message`, `generate_image`, а также любые
неизвестные инструменты. Вызов запрещённого инструмента возвращает:

```text
Инструмент RouterAI send_message не разрешён через gateway:
доступны только аналитические инструменты.
```

## Команды службы

```powershell
.\.venv\Scripts\onesmcp-gateway-service.exe install --state-db "<путь>"
.\.venv\Scripts\onesmcp-gateway-service.exe start
.\.venv\Scripts\onesmcp-gateway-service.exe stop
.\.venv\Scripts\onesmcp-gateway-service.exe restart
.\.venv\Scripts\onesmcp-gateway-service.exe status
.\.venv\Scripts\onesmcp-gateway-service.exe remove
```

Конфиг службы — `%PROGRAMDATA%\onesmcp-gateway\service.json` — содержит только
явный путь к `state.db`. Остальные настройки читаются из окружения службы.

## Совместимость эмбеддингов

`baai/bge-m3` через RouterAI даёт 1024 измерения. Косинусная близость с эталоном
живой службы — `1.000000`, максимальная разница — около `0.0002`.
