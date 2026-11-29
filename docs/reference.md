# Справочник

Полные таблицы настроек, полей состояния и команд. Для первого запуска они не нужны — начните с [README](../README.md).

## Ключи и каналы

Ключи независимы и открывают разные каналы; один не заменяет другой.

| Ключ | Канал | Что даёт | Чего не даёт |
|---|---|---|---|
| `ROUTERAI_API_KEY` | HTTP API | `/v1/embeddings` (`baai/bge-m3`, 1024), `/v1/rerank` (`cohere/rerank-v3.5`), чат | аналитику `routerai__*` |
| `ROUTERAI_MCP_TOKEN` | MCP | `routerai__*`: модели, цены, баланс, выписка, история | эмбеддинги и реранк: в MCP нет инструмента, возвращающего вектор |

Поведение при разных наборах ключей:

| Набор | Расчёт эмбеддингов | Аналитика `routerai__*` |
|---|---|---|
| только `ROUTERAI_API_KEY` | RouterAI (в режиме `auto`) | нет |
| только `ROUTERAI_MCP_TOKEN` | локальная служба (провайдер `local`); без неё перехват не включается | да |
| оба | RouterAI | да |
| ни одного | локальная служба (провайдер `local`); без неё перехват не включается | нет |

Без `ROUTERAI_API_KEY` и без доступной локальной службы `auto` выбирает RouterAI без ключа, `EmbeddingsRedirect.start()` видит, что провайдер не настроен, и **не включает перехват**: `/health` показывает `active=false`, причину в `selection_reason` и текст в `error`, а службы one-s-mcp продолжают считать локально.

Платные инструменты MCP (`send_message`, `generate_image`) не публикуются и отвергаются вызовом.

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
| `ONESMCP_EMBEDDINGS_PROVIDER` | `auto` | `auto`, `local` или `routerai` |
| `ONESMCP_EMBEDDINGS_TARGET` | `http://onesmcp-embeddings:60174` | адрес локальной службы; в `auto` имеет приоритет |
| `ONESMCP_EMBEDDINGS_TIMEOUT` | `3600` | таймаут локального гибридного расчёта, с |
| `ONESMCP_SPARSE_MODE` | `local` | `local` (лёгкие sparse локально) или `off` |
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
| `--embeddings-provider` | `auto`, `local` или `routerai` |
| `--embeddings-target` | адрес локальной службы |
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
| `embeddings_redirect.selection_reason` | почему выбран этот провайдер |
| `embeddings_redirect.busy_with` | `indexing`, `search` или `null` |
| `embeddings_redirect.bulk_requests` | сколько пакетных запросов (`bulk=true`) прошло |
| `embeddings_redirect.search_requests` | сколько поисковых запросов прошло |
| `embeddings_redirect.last_request_at` | время последнего запроса |
| `embeddings_redirect.last_batch_texts` | размер последней пачки текстов |
| `embeddings_redirect.requests` | всего запросов через роутер |
| `embeddings_redirect.provider_calls` | вызовов провайдера |
| `embeddings_redirect.errors`, `last_error` | ошибки роутера |
| `embeddings_redirect.provider` | провайдер, модель, счётчики, `api_key_configured` |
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
