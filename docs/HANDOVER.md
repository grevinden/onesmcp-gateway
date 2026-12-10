# Перенос разработки на другую систему

Документ-передача. Состояние на **2026-12-04**. Он консолидирует всё, что нужно, чтобы
поднять тот же комплект на другой машине: два публичных репозитория, версии,
переменные окружения, порядок установки, проверки и список того, что **не** нужно
тащить из старой рабочей папки.

Единственный источник истины — GitHub. Локальные папки
`Documents\one-s-mcp` и `Documents\one-s-mcp-gateway` — лишь рабочие копии;
если между ними расходятся данные, верен код и теги в GitHub.

## 1. Что брать с собой

| Что | Где | Версия | Релиз |
|---|---|---|---|
| Gateway: MCP-прокси, цепочка tower → RouterAI → локальная служба, перехват порта, Windows-служба | `https://github.com/grevinden/onesmcp-gateway` | `0.6.6` | `https://github.com/grevinden/onesmcp-gateway/releases/tag/v0.6.6` |
| GPU-служба эмбеддингов (контейнер на `192.168.1.99`, локальный запасной путь) | `https://github.com/grevinden/onesmcp-embeddings` | `0.1.14` | `https://github.com/grevinden/onesmcp-embeddings/releases/tag/v0.1.14` |
| История и полный разбор задачи | [EMBEDDINGS_REPORT.md](EMBEDDINGS_REPORT.md) (копия отчёта из рабочей папки, обновлена) | — | лежит в репозитории gateway |
| Настоящая справка по настройкам | [reference.md](reference.md), `README.md` обоих репозиториев | — | — |

**Не в репозиториях и не переносится «как есть»:** установка one-s-mcp Desktop
(проприетарная), `state.db` с настройками и базами конкретного пользователя,
токены RouterAI. Их надо получить заново на новой машине. Секреты в репозиторий,
отчёты и логи не попадают; в документации только имена переменных.

## 2. Архитектура, которую переносим

Службы one-s-mcp по-прежнему ходят на `ONESMCP_EMBEDDINGS_URL=http://127.0.0.1:<port_embeddings>`.
Gateway перехватывает этот порт на сетевом уровне (WinDivert + код mitmproxy как
библиотека), **не занимая сам порт** и не меняя файлы one-s-mcp. Внутри поднят
HTTP-роутер, который понимает `/encode`, `/encode_hybrid`, `/rerank`, `/stats`.

```text
 codemetadata, other services ── 127.0.0.1:<port_embeddings>
        │ WinDivert (только этот порт, PID-фильтр своих запросов)
        ▼
 gateway :60180 → HTTP-роутер → цепочка провайдеров
        ├─ 1. tower        onesmcp-embeddings:60174   (GPU, бесплатно)
        ├─ 2. RouterAI     /v1/embeddings, /v1/rerank (платно, только dense+rerank)
        └─ 3. локальная служба на этой машине        (медленно, но всегда; источник BM25)
```

`tower` в схемах, поле `tier` и замысел `ONESMCP_EMBEDDINGS_TARGET` — логические
имена первого звена. Физически это контейнер на `192.168.1.99`; адрес задан
записью `hosts` `onesmcp-embeddings`, код менять не нужно.

Правила, которые нельзя терять при переносе:

- Цепочка **фиксирована**, режимов выбора нет. Проверка звеньев идёт в каждом
  запросе. **Любая** ошибка — отказ соединения, таймаут, HTTP 4xx/5xx, битый
  ответ, исключение — передаёт запрос следующему звену. Молчаливых провалов нет.
- BM25 (sparse) обязан работать всегда. Если доступен только RouterAI dense,
  sparse берётся у локальной службы; если и она не ответила — явная ошибка
  `sparse_unavailable`, а не тихая деградация до плотного вектора.
- HTTP 503 с `code` `warming_up`/`indexing`/`search`/`busy` — временная занятость:
  gateway ждёт `Retry-After` с джиттером в течение бюджета
  `ONESMCP_BUSY_RETRY_SECONDS` (по умолчанию 20 с), затем уходит дальше.
- `/stats` цепочки честно отдаёт `tier`, `model_loaded`, `busy_with`,
  `active_device`; `device` намеренно `cpu` (худший срок ожидания пачки клиента),
  реальное устройство — в `active_device`.
- Gateway — Windows-служба `LocalSystem` с автозапуском, запускает uvicorn
  дочерним процессом и логирует в журнал `Application` с источником
  `onesmcp-gateway`.

## 3. Порядок установки на новой машине

### 3.1 Windows: gateway

1. Установить [uv](https://docs.astral.sh/uv/), клонировать репозиторий gateway,
   `uv sync --extra dev`. Все команды ниже — из корня клона.
2. Задать окружение **Machine**, иначе `LocalSystem` его не увидит (`setx`
   пишет пользовательское окружение и для службы не годится):

   ```powershell
   [Environment]::SetEnvironmentVariable('ROUTERAI_API_KEY', '<выдать заново>', 'Machine')
   [Environment]::SetEnvironmentVariable('ROUTERAI_MCP_TOKEN', '<выдать заново>', 'Machine')
   ```

   Оба токена необязательны и независимы: `ROUTERAI_API_KEY` открывает расчёт,
   `ROUTERAI_MCP_TOKEN` — только аналитику `routerai__*`. Значения никуда не
   записываем.

3. Проверить hosts-алиас машины-помощника (права администратора): в
   `%WINDIR%\System32\drivers\etc\hosts` должна быть строка
   `192.168.1.99 onesmcp-embeddings nas nas.local`, затем `ipconfig /flushdns`.
   Имя `onesmcp-embeddings` важно: оно совпадает с адресом по умолчанию
   `http://onesmcp-embeddings:60174`. Старый адрес `192.168.1.90` больше не
   используется — служба теперь контейнер на `192.168.1.99`.
4. Установить и запустить службу:

   ```powershell
   .\.venv\Scripts\onesmcp-gateway-service.exe install `
     --state-db "$env:APPDATA\ru.onesmcp.desktop\state.db"
   .\.venv\Scripts\onesmcp-gateway-service.exe start
   .\.venv\Scripts\onesmcp-gateway-service.exe status
   ```

   `%PROGRAMDATA%\onesmcp-gateway\service.json` хранит только явный путь к
   `state.db`. Хост, порт, цель и уровень лога читаются из окружения службы;
   смена не требует переустановки — достаточно `restart`.
5. Старая задача планировщика `one-s-mcp-gateway` должна быть отключена, иначе
   поднимутся две копии гейтвея.

### 3.2 Сервер с GPU: контейнер на `192.168.1.99`

Первое звено цепочки — не башня со старым адресом `192.168.1.90`, а сервер
`192.168.1.99` (в `hosts`: `onesmcp-embeddings`, `nas`, `nas.local`). Служба
`onesmcp-embeddings` работает там **контейнером**; пользователь обновляет его
вручную из собранного образа последней версии (`v0.1.14`), доступа по SSH с
рабочей Windows-машины нет. Gateway не участвует в обновлении: он каждый запрос
проверяет адрес из `ONESMCP_EMBEDDINGS_TARGET` и видит новую версию без
перезапуска.

Образ публикуется в GHCR как `ghcr.io/grevinden/onesmcp-embeddings:0.1.14`
(исходник — `https://github.com/grevinden/onesmcp-embeddings@v0.1.14`). После
ручной замены образа проверьте, что контейнер слушает `0.0.0.0:60174` и что
порт открыт только для доверенных адресов: у службы нет авторизации. Веса
`BAAI/bge-m3` и `BAAI/bge-reranker-v2-m3` скачиваются при первом старте в
`HF_HOME`, прогресс виден в `/stats` и на дашборде.

Если сервер разворачивается заново не из образа, а из репозитория, допустим
обычный запуск из исходников:

```bash
export HF_HOME=/var/lib/onesmcp-embeddings/hf-cache
uv tool install --force --from \
  git+https://github.com/grevinden/onesmcp-embeddings@v0.1.14 \
  onesmcp-embeddings-linux
```

Юнит `onesmcp-embeddings.service` лежит в репозитории службы; для работы без
входа в сессию включите `loginctl enable-linger "$USER"`.

### 3.3 Доступ снаружи: реверс-прокси, TLS и Basic-авторизация

Внутри сети служба по-прежнему говорит по незашифрованному HTTP. Наружу её
публикует реверс-прокси (nginx, Caddy, Traefik и т. п.): он принимает TLS,
проверяет Basic-авторизацию и проксирует запрос на внутренний
`http://192.168.1.99:60174` без шифрования. Гейтвей в этом случае — TLS-клиент,
которому не нужны ни SSH-туннели, ни локальная служба.

На рабочей Windows-машине достаточно задать адрес и учётные данные. Пароль
держите в отдельной переменной, а не в URL: URL виден в списке процессов.

```powershell
setx ONESMCP_EMBEDDINGS_TARGET   "https://edge.example.com/embeddings"
setx ONESMCP_EMBEDDINGS_USERNAME "user"
setx ONESMCP_EMBEDDINGS_PASSWORD "password"
setx ONESMCP_EMBEDDINGS_CA_BUNDLE "C:\certs\edge-ca.pem"   # если CA не публичный
```

После `setx` перезапустите службу гейтвея
(`onesmcp-gateway-service.exe restart`). Путь `/embeddings` — префикс, под
которым прокси опубликовал службу; он сохраняется для всех вызовов
(`/stats`, `/encode`, `/encode_hybrid`, `/rerank`). Сертификат проверяется по
системным CA или по `ONESMCP_EMBEDDINGS_CA_BUNDLE`; отключение проверки —
только явное `ONESMCP_EMBEDDINGS_TLS_VERIFY=0`. Секреты не попадают в `/health`,
логи и ошибки, а при редиректе на чужой хост `Authorization` не передаётся.

Пример nginx (замените имя, сертификат и файл с паролем):

```nginx
server {
    listen 443 ssl;
    server_name edge.example.com;
    ssl_certificate     /etc/nginx/certs/edge.pem;
    ssl_certificate_key /etc/nginx/certs/edge.key;

    location /embeddings/ {
        auth_basic           "embeddings";
        auth_basic_user_file /etc/nginx/embeddings.htpasswd;
        proxy_pass           http://192.168.1.99:60174/;
        proxy_read_timeout   3600s;
    }
}
```

Basic-авторизация без TLS не защищает пароль: схема `http://user:pass@host`
допустима только в доверенной сети, и гейтвей предупреждает о ней в логе.

## 4. Переменные окружения

### Gateway

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `ROUTERAI_API_KEY` | — | расчёт через `/v1/embeddings`, `/v1/rerank` |
| `ROUTERAI_MCP_TOKEN` | — | аналитика `routerai__*` |
| `ROUTERAI_BASE_URL` | `https://routerai.ru/api/v1` | база HTTP API |
| `ROUTERAI_MODEL` | `baai/bge-m3` | модель эмбеддингов |
| `ROUTERAI_RERANK_MODEL` | `cohere/rerank-v3.5` | модель реранка |
| `ROUTERAI_TIMEOUT` | `120` | таймаут API, с |
| `ROUTERAI_MCP_URL` | `https://routerai.ru/api/v1/mcp` | MCP-endpoint |
| `ROUTERAI_MCP_TIMEOUT` | `300` | таймаут MCP-вызова, с |
| `ONESMCP_EMBEDDINGS_TARGET` | `http://onesmcp-embeddings:60174` | адрес первого звена; допустимы `https://`, путь-префикс и userinfo |
| `ONESMCP_EMBEDDINGS_USERNAME` / `ONESMCP_EMBEDDINGS_PASSWORD` | — | Basic-авторизация на реверс-прокси; сильнее userinfo из URL |
| `ONESMCP_EMBEDDINGS_CA_BUNDLE` | — | PEM-файл CA для проверки TLS-сертификата прокси |
| `ONESMCP_EMBEDDINGS_TLS_VERIFY` | `1` | `0` — отключить проверку сертификата (не рекомендуется) |
| `ONESMCP_EMBEDDINGS_TIMEOUT` | `3600` | timeout локального гибридного расчёта, с |
| `ONESMCP_BUSY_RETRY_SECONDS` | `20` | бюджет ожидания занятого звена; нечисловое значение → умолчание |
| `ONESMCP_GW_HOST` / `ONESMCP_GW_PORT` | `0.0.0.0` / `60180` | адрес и порт гейтвея |
| `ONESMCP_DESKTOP_DB` | `%APPDATA%\ru.onesmcp.desktop\state.db` | БД настроек десктопа |
| `ONESMCP_GW_LOG` | `INFO` | уровень логирования |
| `ONESMCP_GW_REDIRECT_POLL` | `1` | период чтения `port_embeddings`, с |

### Служба эмбеддингов

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `MCP_EMBEDDINGS_MODEL` | `BAAI/bge-m3` | dense-модель |
| `MCP_EMBEDDINGS_DEVICE` | `auto` | `auto`/`cuda`/`cpu` |
| `MCP_EMBEDDINGS_MAX_TOKENS` | `8192` | контекст; максимум токенизатора bge-m3 |
| `MCP_EMBEDDINGS_FP16` | `1` | FP16 эффективен только на CUDA |
| `MCP_EMBEDDINGS_RERANK_MODEL` | `BAAI/bge-reranker-v2-m3` | реранкер |
| `MCP_EMBEDDINGS_RERANK_MODE` | `auto` | `off` выключает реранкер |
| `MCP_EMBEDDINGS_RERANK_MAX_LENGTH` | `1024` | длина пары реранкера |
| `MCP_EMBEDDINGS_RERANK_BATCH` | `32` | батч реранкера |
| `ONESMCP_EMBEDDINGS_HOST` / `ONESMCP_EMBEDDINGS_PORT` | `127.0.0.1` / `60174` | слушатель службы |
| `ONESMCP_GPU_REQUIRED` | `0` | `1` — запрет CPU (503 `gpu_required`) |
| `ONESMCP_EMBEDDINGS_AUTO_DOWNLOAD` | `1` | скачивать веса при старте |
| `ONESMCP_EMBEDDINGS_WARMUP_RETRY_SECONDS` | `30` | пауза повторного прогрева, `0` — без повторов |
| `HF_HOME` | `~/.cache/huggingface` | кэш моделей |

`ONESMCP_COMPUTE_PASS` в службе объявлен для совместимости конфигурации, но не
проверяется; секретных значений в документации нет.

## 5. Приёмка после переноса

Команды и ожидаемый результат:

```powershell
# Gateway живой и видит базы
Invoke-RestMethod http://127.0.0.1:60180/health
#   status=ok, embeddings_redirect.active=true,
#   provider.order=["tower","routerai","local"], routerai_mcp.configured=<bool>

# Происхождение постройки: что именно запущено
(Invoke-RestMethod http://127.0.0.1:60180/health).build
#   version=0.6.6, git_sha=<sha>, dirty=false; dirty=true — запущен код,
#   отличающийся от последнего коммита, и wheel с тега не равен службе

# Сторож родной службы: жива ли локальная нога (sparse bge-m3, локальный rerank)
(Invoke-RestMethod http://127.0.0.1:60180/health).embeddings_redirect.native
#   online=true, checked_at=<время>; online=false — гибридный поиск вернёт
#   503 sparse_unavailable, а в журнале будет WARNING с последствиями

# Сквозная проверка MCP + список баз + запрет платных инструментов
python verify.py 127.0.0.1 60180 <slug-базы>

# Сквозная проверка GPU-трафика (только при запущенном Desktop; смотрите tools/verify_gpu.py)
python tools\verify_gpu.py --state-db "$env:APPDATA\ru.onesmcp.desktop\state.db"

# Тесты (живые тесты gateway требуют доступных tower и токенов)
uv run --extra dev pytest
```

На tower:

```bash
curl -s http://127.0.0.1:60174/stats
#   version=0.1.14, model_loaded=true, device=cuda,
#   model_parameters.context_length=8192, embedding_dimensions=1024
curl -s http://127.0.0.1:60174/v1/models
#   role=embedding/reranker, context_length=8192/1024, dimensions=1024, parameters={...}
```

Живая проверка на `192.168.1.99` (выполнена на `0.1.9`): `/stats` вернул
`version=0.1.9`, `device=cuda`, `model_loaded=true`, `context_length=8192`;
`/v1/models` — `context_length=8192`, `dimensions=1024`, `device=cuda`,
`fp16=true`, `role=embedding` у эмбеддера и `role=reranker` у переоценщика.
После обновления до `0.1.14` форма ответа та же — меняется только `version`.

Открыть дашборд `http://<tower>:60174/` — панель «Параметры модели» показывает
те же значения, что `/stats`. Тесты службы:
`uv run --extra dev pytest` в клоне `onesmcp-embeddings` (67 тестов).

Критерий готовности: семантический поиск через `codemetadata__search_code_by_meaning`
возвращает результаты, `by_tier` растёт, `fallbacks` объяснимы, `errors=0`;
при отказе tower запрос уходит дальше, а не зависает.

## 6. Чего НЕ переносить

Старые рабочие файлы в `Documents\one-s-mcp` — это следы разведки, а не часть
продукта. В новую систему их копировать не нужно:

| Файл/папка | Почему не нужна |
|---|---|
| `run_desktop_with_embeddings_url.cmd`, `run_desktop_with_proxy.cmd`, `embedding_proxy.py`, `gateway_tools_probe.py` | провальные попытки подменить окружение/HTTP_PROXY; супервизор one-s-mcp перезаписывает переменные, `NO_PROXY` исключает localhost |
| `enable_embeddings_portproxy.ps1`, `disable_embeddings_portproxy.ps1`, `start_embeddings_socks.ps1` | `netsh portproxy` создаёт настоящего слушателя, провоцирует смену портов десктопом; рабочий путь — WinDivert внутри gateway |
| `patch_desktop_env_name.py`, `patched/`, `*.bak` | патч бинарников провалился проверкой целостности и был полностью откачен; `bootstrap.py` теперь только диагностирует |
| `decompiled/`, `decompiled_fixed/`, `sources/`, `recovered/`, `out/`, `bundle_site/`, `flagembedding_src/`, `wheels/`, `scripts/` | результаты вскрытия one-s-mcp (Nuitka/PyLingual); для работы gateway и службы не нужны |
| `windows_services_env.json`, `proc_env.py`, `capture_services_env.py`, `live_stack_*.txt` | снимки окружения и стеков конкретной машины; содержат имена/пути хоста, пользы для переноса нет |
| `embed_reference.json`, `hybrid_reference.json`, `mode_probe_*`, `launch_probe_*` | одноразовые эталоны и логи разведки; совместимость уже зафиксирована тестами в репозиториях |

Полная история всех этих попыток сохранена в [EMBEDDINGS_REPORT.md](EMBEDDINGS_REPORT.md).
Файлы one-s-mcp **не патчуются**: это принципиальное решение, которое надо
сохранить при переносе.

## 7. Известное состояние и ограничения

- **Служба живёт на `192.168.1.99` в контейнере.** Старый адрес `192.168.1.90`
  и «башня» как место установки больше не актуальны; gateway обращается по
  алиасу `onesmcp-embeddings` из `hosts`. Обновление контейнера выполняет
  пользователь вручную из собранного образа последней версии, SSH с рабочей
  машины отсутствует. Проверено вживую (на 0.1.9): `/stats` — `version=0.1.9`,
  `device=cuda`, `model_loaded=true`, `model_parameters.context_length=8192`;
  `/v1/models` отдаёт параметры в карточках.
- **Desktop не запущен.** Все службы в `/health` могут быть `online:false`,
  локальное последнее звено эмбеддингов недоступно; 2 живых теста gateway в
  таком состоянии пропускаются. Это не ломает расчёт через tower/RouterAI.
- Перехват порта реализован только для Windows (WinDivert). Для Linux/macOS
  нужен другой бэкенд mitmproxy; MCP-прокси и RouterAI-провайдер
  кроссплатформенны.
- Gateway открыт в локальной сети и не требует авторизации — держите его за
  фаерволом или reverse proxy с TLS.
- Контекст bge-m3 поднят до 8192 токенов (максимум токенизатора), но модель
  обучена на парах до 512; на очень длинных текстах качество может быть ниже.
  При больших длинах уменьшайте `batch_size` — служба не дробит батч сама.
- Служба на GPU не имеет авторизации; `ONESMCP_EMBEDDINGS_HOST=0.0.0.0`
  допустим только с ограничением порта фаерволом.

## 8. Версии, обновление, откат

Служба работает из рабочего дерева (editable-установка): перезапуск
`Restart-Service onesmcp-gateway` подхватывает `src` сразу. Это удобно для
доработки и опасно для эксплуатации — «выпущено» и «работает» могут разойтись
молча. Поэтому источник правды о запущенном коде — `/health.build`: версия,
короткий SHA последнего коммита и признак грязного дерева. При старте служба
пишет «запущено: версия …, git …, дерево …», а на грязном дереве добавляет
WARNING. Если `dirty=true` или `git_sha` не совпадает с тегом — работающий код
не равен выпущенному пакету, и это надо чинить, а не объяснять.

Выпуск: версия в `pyproject.toml` и `__init__.py` (согласованность с `uv.lock`
проверяет `tests/test_release.py`), `uv lock`, запись в CHANGELOG, коммит в
`main`, аннотированный тег, `uv build`, `gh release create` с wheel/sdist.

Откат из рабочего дерева (текущая схема службы):

```powershell
git -C C:\Users\user\Documents\one-s-mcp-gateway checkout v0.5.14
uv sync --directory C:\Users\user\Documents\one-s-mcp-gateway
Restart-Service onesmcp-gateway
(Invoke-RestMethod http://127.0.0.1:60180/health).build
#   version=0.5.14, git_sha тега, dirty=false
```

Откат пакетной установки — тем же способом, которым ставили:
`uv tool install --force --from ...@<тег>`, затем перезапуск службы.

Текущие релизы: gateway
`https://github.com/grevinden/onesmcp-gateway/releases/tag/v0.6.6`,
служба эмбеддингов
`https://github.com/grevinden/onesmcp-embeddings/releases/tag/v0.1.14`.

CI есть только в репозитории эмбеддингов: workflow `Tests` гоняет pytest на
`main` и тегах, `Build and publish Docker image` публикует образ в GHCR;
результаты проверяются через `gh run list --repo grevinden/onesmcp-embeddings`.
У gateway workflow нет — тесты запускаются локально:
`uv run --extra dev pytest` (живые проверки требуют доступных tower и токенов;
без запущенного Desktop два теста пропускаются).
