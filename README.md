# Saby tasks, read-only MCP server

A small MCP server that lets an assistant read the signed-in employee's tasks on [online.saby.ru](https://online.saby.ru) (Saby, formerly SBIS, by Tensor). It speaks stdio and the official Python SDK `mcp` 2.x (`MCPServer`, the class that used to be called FastMCP). One file, no install step beyond `uv`.

The server never creates, edits, closes, or reassigns a task. The HTTP client will only send the four methods listed under "What was checked".

## Auth method

Session by login and password: `СБИС.Аутентифицировать`.

That is the practical method for a regular employee. The login and password are the ones that open the cabinet. The call returns a session id. Later calls send it in the header `X-SBISSessionID`. The process keeps that id in memory and calls the auth method again only after HTTP 401, or after a JSON-RPC error whose text contains `Not authorized`, `Unauthorized`, or `Необходима авторизация`. A second rejection on the same call is returned as an error. Auth is not repeated before every request: the help page allows 300 auth calls a minute and then blocks the IP for 20 minutes, and a user may have only 5 active sessions.

Service OAuth (application id, protected key, service key, header `X-SBISAccessToken`) is a real documented alternative and this server does not use it. Creating the application is under **Настройки → Система → Безопасность → Подключения к Saby**, which is an administrator action, and the token belongs to the application. `СБИС.СписокЗадач` without an employee filter returns the inbox of the authenticated user, so the employee's own login is the one that means "my tasks".

Certificate login and SMS confirmation are documented. This server does not implement them. If the cabinet requires either, the tool returns the text Saby sent.

## Credentials

| Variable | Required | Meaning |
| --- | --- | --- |
| `SABY_LOGIN` | yes | Cabinet login (phone, email, or the name the company issued). |
| `SABY_PASSWORD` | yes | Cabinet password. Never put it in source code or on the command line. |
| `SABY_ACCOUNT` | no | `НомерАккаунта`. Set it when one login opens several cabinets. If it is omitted, Saby enters the cabinet used last time. |
| `SABY_BASE_URL` | no | Origin only, no path. Default `https://online.saby.ru`. |
| `SABY_TASK_DOC_TYPE` | no | Document type for `list_completed_today`. Default `СлужЗап`. |

Where they come from:

1. Open `https://online.saby.ru` and sign in the usual way. `SABY_LOGIN` and `SABY_PASSWORD` are that login and that password.
2. `НомерАккаунта` is described on the auth method page, which also links "Как посмотреть номер аккаунта". That nested article was not retrieved, so the click path is not copied here. Set `SABY_ACCOUNT` only if a login without it lands in the wrong cabinet.
3. The password belongs in the MCP client's `env` block (or the process environment). `mcp.json` stores it in plaintext. Do not commit that file.

## Run

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/). From any directory:

```bash
uv run /absolute/path/to/server.py
```

`uv` reads the PEP 723 block at the top of `server.py` and installs `mcp`. The process then speaks MCP on stdin/stdout. It does not ask for credentials until a tool is called.

Offline tests, no Saby account needed:

```bash
uv run /absolute/path/to/test_server.py
```

## MCP client config

```json
{
  "mcpServers": {
    "saby-tasks": {
      "command": "uv",
      "args": ["run", "/absolute/path/to/server.py"],
      "env": {
        "SABY_LOGIN": "your-login",
        "SABY_PASSWORD": "your-password"
      }
    }
  }
}
```

Optional keys in the same `env` object: `SABY_ACCOUNT`, `SABY_BASE_URL`, `SABY_TASK_DOC_TYPE`.

## Tools

All three are read-only (`readOnlyHint`, and the client refuses any method outside the allowlist).

1. `list_my_tasks(status=None, limit=20)` — inbox «Задачи/На мне». Each row has `id`, `title`, `status` (`code`, `name`), `priority`, `deadline`, `author`, `link`, plus number, document type, regulation, and created time. `status` matches a state code exactly or a state name as a case-insensitive substring. `limit` is 1..50. Rows with `Удален = Да` are dropped.
2. `get_task(task_id)` — one document. `description` is `Примечание`. `comments` are `Событие.Комментарий`. Also deadline, author, responsible, executors found on events, stage names, attachment names and file links.
3. `list_completed_today(since=None, limit=20)` — changes since a moment. No `since`: today 00:00 through now. `since` is `YYYY-MM-DD` or `DD.MM.YYYY`, meaning from that date through now. The clock is the one Saby documents: Moscow, UTC+3.

Times in Saby answers use `ДД.ММ.ГГГГ` and `ДД.ММ.ГГГГ ЧЧ.ММ.СС` (dots in the clock, not colons).

## What was checked in the public help

These names and shapes were read from the current Saby help pages. The server was not run against a live cabinet: this workspace has no Saby account.

| Piece | Page |
| --- | --- |
| `СБИС.Аутентифицировать`, parameter object `Параметр` with `Логин`, `Пароль`, optional `НомерАккаунта`. Result is a session id string. Address `/auth/service/`. At most 300 calls a minute, default session life 21 days, re-auth on HTTP 401. | https://saby.ru/help/integration/api/all_methods/auth_one and https://saby.ru/help/integration/api/sequence/auth |
| Header `X-SBISSessionID`. Auth address and command address. JSON-RPC 2.0. `Content-Type: application/json-rpc;charset=utf-8`. User-Agent. Errors have `code`, `message`, `details`, `data`. Dates are Moscow, UTC+3. | https://saby.ru/help/integration/api/all_methods/format |
| The same two paths on `online.saby.ru` (the 401 article names `https://online.saby.ru/auth/service/` and `https://online.saby.ru/service/?srv=1`). Older pages still say `online.sbis.ru`. | https://saby.ru/help/integration/api/error_solution/401 |
| `СБИС.СписокЗадач`. `params.Фильтр` with `ТипСписка` `НаМне` or `ОтМеня`, optional `Тип`, `ДопПоля` = `ДополнительныеПоля`, `Навигация.РазмерСтраницы` from 1 to 50, next page via `Навигация.Позиция.ДатаВремя` taken from `СледующаяПозиция`. Result `Документ[]` with id, title, state, `Срок`, events. A news example shows `params.Фильтр` as a JSON object; the method page types `РазмерСтраницы` as a string, that news example sent a number. This server sends a string. | https://saby.ru/help/integration/api/all_methods/task_list and https://saby.ru/news/staff/3da2b5fc-deff-4feb-97b5-f89f194bce31 |
| `СБИС.ПрочитатьДокумент` at `/service/?srv=1`. The parameter is named `Документ` (stated on the ExtSDK `CallSabyApi` page). Fields used here: `Срок`, `Примечание`, `Автор`, `Ответственный`, `СсылкаДляНашаОрганизация`, `Состояние`, `Событие.Комментарий`, `Вложение.Файл.Ссылка`. | https://saby.ru/help/integration/api/all_methods/read_doc and https://saby.ru/help/integration/extsdk2/all_methods/ExtSDK2/ability/CallSabyApi |
| A task in the task API is a document of type `СлужЗап`. Creating one is `СБИС.ЗаписатьДокумент` (not called). Watching completion is `СБИС.СписокИзменений` with `ДатаВремяС`, `ДатаВремяПо`, and `Тип` = `СлужЗап`. | https://saby.ru/help/work_in/task/api/create_task and https://saby.ru/help/work_in/task/api/control |
| `СБИС.СписокИзменений`: filter object `Фильтр`, time format `ДД.ММ.ГГГГ ЧЧ.ММ.СС`, next page by the last event id plus `ДатаВремяС`, page size 1..50, document and event objects. | https://saby.ru/help/integration/api/all_methods/changeslist |
| State code `7` is named «Выполнение завершено успешно». The table describes incoming and outgoing document packages (signed by the counterparty), not the Tasks screen. | https://saby.ru/help/integration/api/sequence/cod |
| OAuth application parameters and `X-SBISAccessToken`. Not used. | https://saby.ru/help/integration/api/auth/service and https://saby.ru/help/integration/api/auth/settings |

The example request widgets on several help pages are collapsed and did not come through as text. Parameter names above are from the field lists; the one explicit JSON sample for `СБИС.СписокЗадач` is the news article.

## What was not verified

- A live call. Parsing is covered by `test_server.py` against canned envelopes. Whether a given cabinet returns every field the schema lists was not checked.
- That «Задачи/На мне» contains only open tasks. The method page says the command returns that section. It does not define "open".
- That state code `7` on a `СлужЗап` event is what the Tasks UI writes when an employee presses Done. `list_completed_today` keeps a row only when an event inside the window has code `7` or the name «Выполнение завершено успешно». The change feed is not "tasks this user closed": it does not filter by the actor. `closed_by` is the event's `Исполнитель` when that object is present (it is documented on `СБИС.СписокЗадач` events; the changes-list page's event fields were truncated in the fetch, so the executor on that method is read if present and otherwise null). An empty result does not prove that nothing was closed.
- `API.TaskList` / `API3.TaskList` with `Тип` = `Выполненные` (also `Мои`, `ОтМеня`, `Нераспределенные`). Two official ExtSDK pages disagree on the name (`API.TaskList` in the registry table, `API3.TaskList` in the tasks article). Both describe the Saby Plugin (OLE / `CallSabyApi`), not a documented HTTP call to `/service/?srv=1`. This server does not call it. That registry is the one that matches the on-screen folder «Выполненные», including a date filter. If code `7` turns out to be the wrong signal for internal tasks, this is the method that would have to be confirmed on HTTP.
- Priority. No importance field is in the published list or read schema. `priority` stays null unless the document or `Расширение` contains a key whose name includes «важност» or «приоритет». Those key names are a guess, not a documented field.
- Author and link on the list. `СписокЗадач`'s published field list has no `Автор` and no `СсылкаДляНашаОрганизация`. Both exist on `СБИС.ПрочитатьДокумент`. The list tool copies them only when the payload already has them. The server does not invent `opendoc.html?guid=`. The document object page says the operator can change links.
- The task text. The create-task page says the body is an XML file in `Вложение`. `get_task` returns `Примечание` as `description` and the attachment name plus `Файл.Ссылка`. It does not download the file. There is no separate comments method in the pages that were read; comments are event comments.
- `РазмерСтраницы` as a JSON string. The method page says the type is a string; one news sample used a number. If a cabinet rejects the string, that is the first thing to change.
- The account-number click path (the nested help link was not opened).
- SMS and certificate auth, beyond the fact that the auth page mentions an SMS-confirmation error.
- `sabyTask.ReassignTasks` has an action named «Прочитать», and the method reassigns tasks. It is not called.

## Other limits

- Page size on these methods stops at 50. The server reads at most 10 pages per call.
- `СБИС.ПрочитатьДокумент` is a heavy call. The list tool does not call it once per row.
- Attachment links returned by the read method are valid for about a month, then HTTP 403.
- Five sessions per user. Several copies of this server, plus the browser, can hit that cap. This process does not call `СБИС.Выход`.
- Do not log the auth request. The password is in the body. Error text returned to the client has the password replaced with `***`.

---

# Задачи Saby, MCP-сервер только на чтение

Небольшой MCP-сервер: ассистент читает задачи сотрудника, который вошёл в [online.saby.ru](https://online.saby.ru) (Saby, раньше СБИС, компания Тензор). Транспорт stdio, официальный Python SDK `mcp` 2.x (класс `MCPServer`, раньше он назывался FastMCP). Один файл, отдельная установка не нужна: достаточно `uv`.

Сервер не создаёт, не меняет, не закрывает и не переназначает задачи. HTTP-клиент отправляет только четыре метода из раздела «Что сверено со справкой».

## Как входим

Сессия по логину и паролю: `СБИС.Аутентифицировать`.

Для обычного сотрудника это рабочий путь. Логин и пароль те же, что открывают кабинет. В ответе строка — идентификатор сессии. Дальше он уходит в заголовке `X-SBISSessionID`. Процесс держит идентификатор в памяти и запрашивает новый только после HTTP 401 или после JSON-RPC-ошибки, в тексте которой есть `Not authorized`, `Unauthorized` или `Необходима авторизация`. Если повтор на том же вызове снова отклонён, инструмент возвращает ошибку. Перед каждым запросом заново не входим: в справке лимит 300 вызовов аутентификации в минуту, затем блок IP на 20 минут, и у пользователя не больше 5 активных сессий.

Сервисный OAuth (id приложения, защищённый ключ, сервисный ключ, заголовок `X-SBISAccessToken`) в справке есть, здесь он не используется. Приложение заводят в **Настройки → Система → Безопасность → Подключения к Saby**. Это действие администратора, а токен принадлежит приложению, не сотруднику. `СБИС.СписокЗадач` без фильтра по сотруднику возвращает входящие того, кто аутентифицирован. «Мои задачи» даёт именно логин сотрудника.

Вход по сертификату и подтверждение по СМС в справке описаны. Этот сервер их не делает. Если кабинет требует одно из двух, инструмент отдаёт текст, который прислал Saby.

## Какие переменные нужны

| Переменная | Нужна | Смысл |
| --- | --- | --- |
| `SABY_LOGIN` | да | Логин кабинета: телефон, почта или имя, которое выдала компания. |
| `SABY_PASSWORD` | да | Пароль кабинета. В код и в аргументы команды его не класть. |
| `SABY_ACCOUNT` | нет | `НомерАккаунта`. Нужен, когда один логин открывает несколько кабинетов. Если пусто, Saby входит в кабинет, где пользователь был в последний раз. |
| `SABY_BASE_URL` | нет | Только origin, без пути. По умолчанию `https://online.saby.ru`. |
| `SABY_TASK_DOC_TYPE` | нет | Тип документа для `list_completed_today`. По умолчанию `СлужЗап`. |

Откуда взять:

1. Открыть `https://online.saby.ru` и войти как обычно. `SABY_LOGIN` и `SABY_PASSWORD` — этот логин и этот пароль.
2. `НомерАккаунта` описан на странице метода аутентификации, там же ссылка «Как посмотреть номер аккаунта». Вложенную статью я не открывал, поэтому путь кликов здесь не переписан. `SABY_ACCOUNT` нужен только если вход без номера попадает не в тот кабинет.
3. Пароль кладётся в блок `env` клиента MCP или в окружение процесса. В `mcp.json` он лежит открытым текстом. Этот файл не коммитить.

## Запуск

Нужны Python 3.11+ и [uv](https://docs.astral.sh/uv/). Из любого каталога:

```bash
uv run /абсолютный/путь/server.py
```

`uv` читает блок PEP 723 в начале `server.py` и ставит `mcp`. Дальше процесс говорит по MCP через stdin/stdout. Логин он спросит только когда вызовут инструмент.

Офлайн-тесты, кабинет Saby не нужен:

```bash
uv run /абсолютный/путь/test_server.py
```

## Пример конфига клиента

```json
{
  "mcpServers": {
    "saby-tasks": {
      "command": "uv",
      "args": ["run", "/абсолютный/путь/server.py"],
      "env": {
        "SABY_LOGIN": "логин",
        "SABY_PASSWORD": "пароль"
      }
    }
  }
}
```

В том же объекте `env` можно добавить `SABY_ACCOUNT`, `SABY_BASE_URL`, `SABY_TASK_DOC_TYPE`.

## Инструменты

Все три только на чтение: у них `readOnlyHint`, а клиент отказывается слать метод вне списка.

1. `list_my_tasks(status=None, limit=20)` — раздел «Задачи/На мне». В строке есть `id`, `title`, `status` (`code`, `name`), `priority`, `deadline`, `author`, `link`, плюс номер, тип документа, регламент и время создания. `status` сравнивается с кодом состояния точно или с названием как с подстрокой, без учёта регистра. `limit` от 1 до 50. Строки с `Удален = Да` выкидываются.
2. `get_task(task_id)` — один документ. `description` — это `Примечание`. `comments` — это `Событие.Комментарий`. Ещё срок, автор, ответственный, исполнители с событий, названия этапов, имена вложений и ссылки на файлы.
3. `list_completed_today(since=None, limit=20)` — изменения за окно. Без `since`: сегодня с 00:00 до текущего момента. `since` — `YYYY-MM-DD` или `DD.MM.YYYY`, то есть с этой даты до сейчас. Часы те, которые пишет справка Saby: Москва, UTC+3.

В ответах Saby дата выглядит как `ДД.ММ.ГГГГ`, дата со временем — `ДД.ММ.ГГГГ ЧЧ.ММ.СС` (в часах точки, не двоеточия).

## Что сверено со справкой

Имена и форма ниже прочитаны на текущих страницах помощи Saby. Против живого кабинета сервер не гонялся: в этой среде нет учётной записи Saby.

| Что | Страница |
| --- | --- |
| `СБИС.Аутентифицировать`, объект `Параметр` с полями `Логин`, `Пароль` и необязательным `НомерАккаунта`. Результат — строка с идентификатором сессии. Адрес `/auth/service/`. Не больше 300 вызовов в минуту, сессия по умолчанию 21 день, повторный вход при HTTP 401. | https://saby.ru/help/integration/api/all_methods/auth_one и https://saby.ru/help/integration/api/sequence/auth |
| Заголовок `X-SBISSessionID`. Адрес аутентификации и адрес остальных команд. JSON-RPC 2.0. `Content-Type: application/json-rpc;charset=utf-8`. User-Agent. У ошибки есть `code`, `message`, `details`, `data`. Даты — московское время, UTC+3. | https://saby.ru/help/integration/api/all_methods/format |
| Те же два пути на `online.saby.ru`: статья про 401 прямо пишет `https://online.saby.ru/auth/service/` и `https://online.saby.ru/service/?srv=1`. Старые страницы по-прежнему говорят `online.sbis.ru`. | https://saby.ru/help/integration/api/error_solution/401 |
| `СБИС.СписокЗадач`. `params.Фильтр`: `ТипСписка` `НаМне` или `ОтМеня`, необязательный `Тип`, `ДопПоля` = `ДополнительныеПоля`, `Навигация.РазмерСтраницы` от 1 до 50, следующая страница через `Навигация.Позиция.ДатаВремя` из `СледующаяПозиция`. В результате массив `Документ` с идентификатором, названием, состоянием, `Срок`, событиями. В новости Saby виден JSON с объектом `params.Фильтр`. Страница метода называет тип `РазмерСтраницы` строкой, в той новости число ушло как JSON-число. Этот сервер шлёт строку. | https://saby.ru/help/integration/api/all_methods/task_list и https://saby.ru/news/staff/3da2b5fc-deff-4feb-97b5-f89f194bce31 |
| `СБИС.ПрочитатьДокумент` на `/service/?srv=1`. Параметр называется `Документ` (это сказано на странице ExtSDK `CallSabyApi`). Отсюда берутся `Срок`, `Примечание`, `Автор`, `Ответственный`, `СсылкаДляНашаОрганизация`, `Состояние`, `Событие.Комментарий`, `Вложение.Файл.Ссылка`. | https://saby.ru/help/integration/api/all_methods/read_doc и https://saby.ru/help/integration/extsdk2/all_methods/ExtSDK2/ability/CallSabyApi |
| Задача в API задач — документ типа `СлужЗап`. Создание — `СБИС.ЗаписатьДокумент`, его не вызываем. Контроль выполнения — `СБИС.СписокИзменений` с `ДатаВремяС`, `ДатаВремяПо` и `Тип` = `СлужЗап`. | https://saby.ru/help/work_in/task/api/create_task и https://saby.ru/help/work_in/task/api/control |
| `СБИС.СписокИзменений`: фильтр в объекте `Фильтр`, время в формате `ДД.ММ.ГГГГ ЧЧ.ММ.СС`, следующая страница — идентификатор последнего события и `ДатаВремяС`, размер страницы 1..50, объекты документа и события. | https://saby.ru/help/integration/api/all_methods/changeslist |
| Код состояния `7` называется «Выполнение завершено успешно». Таблица описывает входящие и исходящие пакеты документов (подпись контрагента), не экран «Задачи». | https://saby.ru/help/integration/api/sequence/cod |
| Параметры OAuth-приложения и заголовок `X-SBISAccessToken`. Не используются. | https://saby.ru/help/integration/api/auth/service и https://saby.ru/help/integration/api/auth/settings |

Примеры запросов на части страниц спрятаны в раскрывающихся блоках и текстом не приехали. Имена параметров взяты из списков полей. Единственный явный JSON-пример для `СБИС.СписокЗадач` — новость, ссылка в таблице.

## Что не проверено

- Живой вызов. Разбор запросов и ответов покрывает `test_server.py` на заготовленных конвертах. Отдаёт ли конкретный кабинет каждое поле из схемы, не смотрел.
- Что в «Задачи/На мне» лежат только открытые задачи. Страница метода говорит, что команда возвращает этот раздел. Слова «только открытые» там нет.
- Что код `7` на событии `СлужЗап` — это нажатие «Выполнено» в интерфейсе задач. `list_completed_today` оставляет строку, только если у события внутри окна код `7` или название «Выполнение завершено успешно». Лента изменений — это не «задачи, которые закрыл я»: отбора по тому, кто нажал, нет. `closed_by` — это `Исполнитель` события, если объект пришёл. На событиях `СБИС.СписокЗадач` исполнитель описан; у `СБИС.СписокИзменений` список полей события в выгрузке страницы оборвался, поэтому исполнителя читаем, если он есть, иначе null. Пустой список не доказывает, что ничего не закрыли.
- `API.TaskList` / `API3.TaskList` с `Тип` = `Выполненные` (ещё `Мои`, `ОтМеня`, `Нераспределенные`). Две официальные страницы ExtSDK расходятся в имени: в таблице реестров `API.TaskList`, в статье про задачи `API3.TaskList`. Обе описывают плагин Saby (OLE / `CallSabyApi`), а не задокументированный HTTP-вызов на `/service/?srv=1`. Этот сервер его не вызывает. Именно этот реестр совпадает с папкой «Выполненные» на экране, и у него есть фильтр по датам. Если код `7` окажется неверным сигналом для внутренних задач, проверять на HTTP нужно этот метод.
- Важность. В опубликованной схеме списка и карточки такого поля нет. `priority` остаётся null, пока в документе или в `Расширение` не встретится ключ, в имени которого есть «важност» или «приоритет». Эти имена — догадка, не поле из справки.
- Автор и ссылка в списке. В опубликованных полях `СписокЗадач` нет `Автор` и нет `СсылкаДляНашаОрганизация`. Оба есть у `СБИС.ПрочитатьДокумент`. Список копирует их, только если они уже пришли в ответе. Ссылку вида `opendoc.html?guid=` сервер не собирает. На странице объекта «Документ» написано, что оператор может менять ссылки.
- Текст задачи. Страница создания говорит, что тело — XML-файл во `Вложение`. `get_task` отдаёт `Примечание` как `description`, плюс имя вложения и `Файл.Ссылка`. Файл не скачивается. Отдельного метода комментариев на просмотренных страницах нет: комментарии — это комментарии событий.
- `РазмерСтраницы` как JSON-строка. Страница метода пишет тип «строка», в новости ушло число. Если кабинет отвергнет строку, менять в первую очередь это.
- Путь кликов до номера аккаунта: вложенную статью не открывал.
- Вход по СМС и по сертификату, кроме того, что страница аутентификации упоминает ошибку подтверждения по СМС.
- У `sabyTask.ReassignTasks` есть действие «Прочитать», при этом метод переназначает задачи. Он не вызывается.

## Прочие пределы

- Размер страницы у этих методов не больше 50. За один вызов сервер читает не больше 10 страниц.
- `СБИС.ПрочитатьДокумент` тяжёлый. Список не вызывает его на каждую строку.
- Ссылки на вложения из чтения документа живут около месяца, потом HTTP 403.
- Пять сессий на пользователя. Несколько копий этого сервера плюс браузер упираются в потолок. `СБИС.Выход` процесс не вызывает.
- Тело запроса аутентификации не логировать: в нём пароль. В тексте ошибки, который уходит клиенту, пароль заменён на `***`.
