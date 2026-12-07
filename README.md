# Saby tasks, read-only MCP server

A small MCP server that lets an assistant read the signed-in employee's tasks on [online.saby.ru](https://online.saby.ru) (Saby, formerly SBIS, by Tensor). The default transport is stdio. Streamable HTTP is optional and listens on `127.0.0.1:8765/mcp`. The SDK is the official Python package `mcp` 2.x (`MCPServer`, the class that used to be called FastMCP). The server is one Python file. `uv` is the only install step. There is no system Python requirement.

The server never creates, edits, closes, or reassigns a task. The HTTP client only sends methods from the allowlist: `СБИС.Аутентифицировать`, the two SMS methods below, `СБИС.СписокЗадач`, `СБИС.ПрочитатьДокумент`, and `СБИС.СписокИзменений`.

## Auth method

Session by login and password: `СБИС.Аутентифицировать` on `{base}/auth/service/`, body `{"Параметр": {"Логин", "Пароль"}}`, optional `НомерАккаунта`.

That is the practical method for a regular employee. The login and password are the ones that open the cabinet. A normal result is a session id string. Later calls send it in the header `X-SBISSessionID` on `{base}/service/?srv=1`. The process keeps that id in memory and in a file, and calls the auth method again only after HTTP 401, or after a JSON-RPC error whose text contains `Not authorized`, `Unauthorized`, or `Необходима авторизация`. A second rejection on the same call is returned as an error. Auth is not repeated before every request: the help page allows 300 auth calls a minute and then blocks the IP for 20 minutes, and a user may have only 5 active sessions.

If the cabinet requires an SMS code, `СБИС.Аутентифицировать` returns a JSON-RPC error instead of a session. A live PowerShell client checked this shape: code `-32000`, message `Требуется подтверждение действия`, and `error.data.addinfo` with `Сообщение`, masked `Телефон`, `Идентификатор` (for example `vldn_type(auth)_...`), `МетодОтправкиКодаПодтверждения` = `СБИС.ОтправитьКодАутентификации`, `МетодПроверкиКодаИсключения` = `СБИС.ПодтвердитьВход`, and `ИдентификаторСессии`. The help page also names classid `{00000000-0000-0000-0000-1FA000001002}`.

The server then calls `СБИС.ОтправитьКодАутентификации` on `{base}/auth/service/`. The parameters are top-level, `{"Идентификатор": "<id>"}`. Wrapping them in `Параметр` returns `В объекте нет поля Идентификатор`. The header is `X-SBISSessionID: <ИдентификаторСессии>`. The result is a new `Идентификатор` string, and that string replaces the old one. `send_auth_code` calls the same method again.

`confirm_auth_code` calls `СБИС.ПодтвердитьВход` on the same URL with `{"Идентификатор": "<id>", "Код": "<digits>"}` and the same temporary `X-SBISSessionID`. The help page says the result is the session id string. The live check showed that after a successful confirm, `ИдентификаторСессии` from the challenge is accepted by `СБИС.СписокЗадач`. This server stores a non-empty string result, and stores `ИдентификаторСессии` when the result is not a string. A wrong code leaves the confirmation waiting.

When a task tool needs a session and Saby asks for a code, the tool returns a text that tells the assistant to ask the user for the SMS digits and then call `confirm_auth_code`. It does not hide that step inside a generic failure. The password, the session id, and the confirmation id are not in that text.

The confirmed session id is written to a file so the next process start does not send another SMS while the session is still valid. The path is `SABY_SESSION_FILE`, or otherwise:

- Windows: `%LOCALAPPDATA%\saby-tasks-mcp\session` (fallback `%APPDATA%`)
- macOS: `~/Library/Application Support/saby-tasks-mcp/session`
- other systems: `$XDG_DATA_HOME/saby-tasks-mcp/session` or `~/.local/share/saby-tasks-mcp/session`

On Windows the file is the current user's DPAPI blob (`CryptProtectData` via ctypes, flag `CRYPTPROTECT_UI_FORBIDDEN`, no `CRYPTPROTECT_LOCAL_MACHINE`). Another Windows user cannot decrypt it. A program running as the same user can. On other systems the file is the session id in UTF-8 with mode `0600`. The directory `saby-tasks-mcp` is created as `0700` when that is the parent. A pending SMS challenge is not written. HTTP 401 deletes the file before the next login. The server does not call `СБИС.Выход`, so a saved session stays one of the five active sessions until Saby drops it.

Service OAuth (application id, protected key, service key, header `X-SBISAccessToken`) is a real documented alternative and this server does not use it. Creating the application is under **Настройки → Система → Безопасность → Подключения к Saby**, which is an administrator action, and the token belongs to the application. `СБИС.СписокЗадач` without an employee filter returns the inbox of the authenticated user, so the employee's own login is the one that means "my tasks".

Certificate login is documented and not implemented. If Saby names an SMS method other than the two above, the server refuses to call it.

## Credentials

| Variable | Required | Meaning |
| --- | --- | --- |
| `SABY_LOGIN` | yes | Cabinet login (phone, email, or the name the company issued). |
| `SABY_PASSWORD` | yes | Cabinet password. Never put it in source code or on the command line. |
| `SABY_ACCOUNT` | no | `НомерАккаунта`. Set it when one login opens several cabinets. If it is omitted, Saby enters the cabinet used last time. |
| `SABY_BASE_URL` | no | Origin only, no path. Default `https://online.saby.ru`. |
| `SABY_TASK_DOC_TYPE` | no | Document type for `list_completed_today`. Default `СлужЗап`. |
| `SABY_SESSION_FILE` | no | File for the session id. Default is the user data path in "Auth method". |
| `SABY_ENV_FILE` | no | A `.env` file to read at startup. See below. |
| `SABY_MCP_TRANSPORT` | no | `stdio` (default) or `http`. `streamable-http` is accepted as `http`. |
| `SABY_MCP_HOST` | http | Bind address. Default `127.0.0.1`. |
| `SABY_MCP_PORT` | http | Bind port. Default `8765`. |
| `SABY_MCP_TOKEN` | http | Bearer token, at least 32 characters, no spaces. HTTP mode refuses to start without it. Ignored for stdio. |
| `SABY_MCP_ALLOWED_HOSTS` | no | Comma-separated `Host` names for the tunnel. Unset: the Host check is off, so a quick tunnel works. Set: only localhost and these names are accepted. |

Where they come from:

1. Open `https://online.saby.ru` and sign in the usual way. `SABY_LOGIN` and `SABY_PASSWORD` are that login and that password.
2. `НомерАккаунта` is described on the auth method page, which also links "Как посмотреть номер аккаунта". That nested article was not retrieved, so the click path is not copied here. Set `SABY_ACCOUNT` only if a login without it lands in the wrong cabinet.
3. Put the password in a gitignored `.env` file or in the process environment. Do not put it on the command line: process listings show arguments. `mcp.json` stores an `env` block in plaintext. Do not commit that file. `.env` and `.env.*` are already in `.gitignore`.
4. At startup the server reads `SABY_ENV_FILE` if it is set, then `./.env`, then `.env` next to `server.py`. A variable that is already set in the process is left as it is. Empty values are filled from the file. Lines may use `export `, quotes, and `#` comments. The token is read from the environment only, not from a `--token` flag, for the same process-list reason.

## Run

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/). From any directory:

```bash
uv run /absolute/path/to/server.py
```

`uv` reads the PEP 723 block at the top of `server.py` and installs `mcp`. The process then speaks MCP on stdin/stdout. It does not ask for credentials until a tool is called.

Flags override the environment: `--transport stdio|http`, `--host`, `--port`.

Offline tests, no Saby account needed:

```bash
uv run /absolute/path/to/test_server.py
```

## Windows, HTTP, and a quick tunnel

The machine that can reach Saby is the Windows 11 PC (PowerShell 7, `uv` installed, no system Python, Saby through the corporate VPN). The assistant connects to that PC through a tunnel. The server stays bound to localhost. The tunnel is the only public side.

In PowerShell 7, from the directory that contains `server.py`:

```powershell
cd C:\path\to\saby-tasks-mcp

@'
SABY_LOGIN=your-login
SABY_PASSWORD=your-password
SABY_MCP_TRANSPORT=http
SABY_MCP_HOST=127.0.0.1
SABY_MCP_PORT=8765
'@ | Set-Content -Encoding utf8 .env

uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Paste the printed token into `.env` as `SABY_MCP_TOKEN=...`. The token needs 32 characters or more. `uv run python` is uv's own Python; a system Python is not required.

Start the server:

```powershell
pwsh -File .\run-server.ps1
```

`run-server.ps1` loads `.env` next to the script without overriding variables that are already set, checks the login and the token length, and runs `uv run .\server.py`. The same process without the script:

```powershell
uv run .\server.py --transport http
```

The process listens on `http://127.0.0.1:8765/mcp`. That path is the streamable HTTP endpoint. Leave `SABY_MCP_HOST` at `127.0.0.1`. A firewall rule for the public interface is not required.

In a second PowerShell window, after [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) is installed (`winget install --id Cloudflare.cloudflared`):

```powershell
cloudflared tunnel --url http://127.0.0.1:8765
```

Cloudflared prints an `https://<random>.trycloudflare.com` URL. The assistant's MCP client uses `https://<random>.trycloudflare.com/mcp` and sends `Authorization: Bearer <SABY_MCP_TOKEN>`. The comparison hashes both tokens and then uses `hmac.compare_digest`, so a different length does not take a shorter path through the compare. A missing or wrong token is HTTP 401 with `WWW-Authenticate: Bearer` and no OAuth discovery document. HTTP mode exits before it binds if the token is missing, shorter than 32 characters, or contains whitespace.

The SDK's default Host allowlist is localhost only. A quick tunnel sends `Host: <random>.trycloudflare.com`, and that default answers 421. This server turns that check off unless `SABY_MCP_ALLOWED_HOSTS` is set (comma-separated names, plus localhost). The bearer token is what rejects a caller who can open the port. After cloudflared prints a stable name, set `SABY_MCP_ALLOWED_HOSTS` to that host and restart if you want the Host check back on. The bind address stays `127.0.0.1` either way.

Stdio does not look at `SABY_MCP_TOKEN`. On stdio the boundary is the process that launched the server.

Example client entry for the tunnel:

```json
{
  "mcpServers": {
    "saby-tasks": {
      "url": "https://<random>.trycloudflare.com/mcp",
      "headers": {
        "Authorization": "Bearer <SABY_MCP_TOKEN>"
      }
    }
  }
}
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

Optional keys in the same `env` object: `SABY_ACCOUNT`, `SABY_BASE_URL`, `SABY_TASK_DOC_TYPE`, `SABY_SESSION_FILE`. For the HTTP client, use the URL example above instead of `command`.

## Tools

The task, dialog and calendar tools are read-only (`readOnlyHint`, and the client refuses any method outside the allowlist). `auth_status` only reads process state. `send_auth_code` and `confirm_auth_code` finish the SMS login. They do not change a task.

1. `auth_status()` — `logged_in` when a session id is stored, `code_required` when an SMS step is waiting, plus the masked phone. It does not call Saby and does not send an SMS.
2. `send_auth_code()` — send the SMS. With no challenge waiting, it logs in first. If Saby asks for a code, it calls `СБИС.ОтправитьКодАутентификации` and keeps the new confirmation id. Calling it again sends another SMS.
3. `confirm_auth_code(code)` — digits from the user. Spaces and dashes are ignored. Stores the session on success. A wrong code leaves the challenge in place.
4. `list_my_tasks(status=None, limit=20, milestone=None, include_all=True, with_description=False, folder=None, with_last_comment=False, commented_since=None)` — inbox «Задачи/На мне», every task by default (`limit` applies only with `include_all=false`), each with its milestone (веха) `{name, date, count}`. It calls the internal web-UI method `Задача.Список` (flat list, pages of 100, cursor `Навигация.Position` = record `{Начало: <Начало of the last row>}` with format id `f=1`). Each task has `id`, `number`, `title`, `created`, `deadline`, `overdue`, `person`, `workflow`, `stage`, `stage_since`, `responsible`, `state_code`, `important`, `milestone`, `folder`, `subtasks`, `attachments`; the result also lists milestones with task counts and `folders` (task count per Saby folder, «(без папки)» is the root of «Входящие»). `status` matches the stage or workflow name, `milestone` matches the milestone name, `folder` matches the folder name, all as case-insensitive substrings. `with_last_comment` adds `last_comment` `{at, author, text, state_code}`: the newest comment line the web list shows (`РП.ПоляДляРендера.ПредыдущееСостояние`, text flattened and cut to 200 characters; `author` is the row person, Saby sends no separate author). `commented_since` (`YYYY-MM-DD` or `DD.MM.YYYY`) keeps tasks whose last comment is on or after that day and turns `last_comment` on. If the internal call fails (not for login), the public `СБИС.СписокЗадач` list is used and `milestones_available` is false. If a code is required, the result tells the assistant to ask the user and call `confirm_auth_code`.
   - `list_milestones(date_from, date_to, name_contains="online/inside", folder=-1)` — milestones with a date in the range, read month by month from the internal `Веха.СписокВех`. Returns `id`, `guid`, `name`, `date`, `state`, `task_count`, `responsible`, and counts by month. The range is limited to about two years.
5. `get_task(task_id)` — one document. `description` is `Примечание`. `comments` are `Событие.Комментарий`. Also deadline, author, responsible, executors found on events, stage names, attachment names and file links. Same SMS message as the list tool when a code is required.
6. `list_completed_today(since=None, limit=20)` — changes since a moment. No `since`: today 00:00 through now. `since` is `YYYY-MM-DD` or `DD.MM.YYYY`, meaning from that date through now. The clock is the one Saby documents: Moscow, UTC+3.
7. `list_unread_dialogs(limit=30, unread_only=True, snippet_chars=200)` — dialogs and chats of «Контакты/Диалоги», newest first. It calls the internal `MessageDialogs.List` on `/msg/service/` with the filter of the web page (`reestr=2` is «Непрочитанные», `0` is all), 20 rows a page, next page from the cursor `nextPosition` in the meta record. Each dialog has `id`, `type`, `title`, `unread`, `updated`, `participants {count, names}`, `last_message {at, author, outgoing, text, files}`, `important`, and `document {id, name, url}` when the dialog belongs to a task or another document (`id` equals the task id of `list_my_tasks` for tasks assigned to the user). `text` is the rich-text JSON flattened to plain text and cut to `snippet_chars`. `unread_dialogs_total` is the counter of the page. Only lists: nothing is marked as read or sent. `limit` is 1..100.
8. `list_calendar_events(date_from=None, date_to=None, only_mine=False)` — events for a day or a range of up to 31 days (default: today, Moscow time). It calls the internal `EventAggregator.EventListDayDynamic` (the «Календарь» page, days view) 14 days per request with `ShiftMinutes=180`. Each event has `id`, `day`, `title`, `start`, `end` (ISO with `+03:00`), `all_day`, `type`, `calendar`, `mine`, `organizer`, `is_organizer`, `participants {count, names}` and `url`. `mine` is false for subscribed calendars (for example duty rosters); `only_mine=true` drops them. `url` is `opendoc.html?guid=<document>&client=3`; events without a document have none.

Times in Saby answers use `ДД.ММ.ГГГГ` and `ДД.ММ.ГГГГ ЧЧ.ММ.СС` (dots in the clock, not colons).

## What was checked in the public help

Task-method names and shapes were read from the current Saby help pages. This workspace does not call a live cabinet. The SMS error, the resend parameter shape, the replacement confirmation id, and the use of `ИдентификаторСессии` on `/service/?srv=1` after `СБИС.ПодтвердитьВход` were checked with a PowerShell client against a cabinet that asks for a code.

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
| `СБИС.ОтправитьКодАутентификации` on `/auth/service/`. Parameter `Идентификатор` (a string, not inside `Параметр`). Result is a new confirmation id. Header `X-SBISSessionID` is the temporary session. The help comment on this page says the field `SessionID`; the live payload and the confirm page say `ИдентификаторСессии`. This server reads `ИдентификаторСессии`, then `SessionID`. | https://saby.ru/help/integration/api/all_methods/send_code_auth |
| `СБИС.ПодтвердитьВход` on `/auth/service/`. Parameters `Идентификатор` and `Код`. The help page says the result is the session id string. Same temporary `X-SBISSessionID`. | https://saby.ru/help/integration/api/all_methods/accept_enter |
| SMS confirmation fields inside `data.addinfo`: masked phone, confirmation id, send method, check method, temporary session. Classid `{00000000-0000-0000-0000-1FA000001002}`. The certificate-login page is the one that lists those fields; the live login-by-password error used the same object, with JSON-RPC code `-32000` and message `Требуется подтверждение действия`. | https://saby.ru/help/integration/api/all_methods/authinput_ep and https://saby.ru/help/integration/api/error_code |

The example request widgets on several help pages are collapsed and did not come through as text. Parameter names above are from the field lists; the one explicit JSON sample for `СБИС.СписокЗадач` is the news article.

## What was not verified

- A live call of the task methods from this workspace. Parsing is covered by `test_server.py` against canned envelopes. Whether a given cabinet returns every field the schema lists was not checked. The SMS flow was checked separately, with the PowerShell client named above.
- That «Задачи/На мне» contains only open tasks. The method page says the command returns that section. It does not define "open".
- That state code `7` on a `СлужЗап` event is what the Tasks UI writes when an employee presses Done. `list_completed_today` keeps a row only when an event inside the window has code `7` or the name «Выполнение завершено успешно». The change feed is not "tasks this user closed": it does not filter by the actor. `closed_by` is the event's `Исполнитель` when that object is present (it is documented on `СБИС.СписокЗадач` events; the changes-list page's event fields were truncated in the fetch, so the executor on that method is read if present and otherwise null). An empty result does not prove that nothing was closed.
- `API.TaskList` / `API3.TaskList` with `Тип` = `Выполненные` (also `Мои`, `ОтМеня`, `Нераспределенные`). Two official ExtSDK pages disagree on the name (`API.TaskList` in the registry table, `API3.TaskList` in the tasks article). Both describe the Saby Plugin (OLE / `CallSabyApi`), not a documented HTTP call to `/service/?srv=1`. This server does not call it. That registry is the one that matches the on-screen folder «Выполненные», including a date filter. If code `7` turns out to be the wrong signal for internal tasks, this is the method that would have to be confirmed on HTTP.
- Priority. No importance field is in the published list or read schema. `priority` stays null unless the document or `Расширение` contains a key whose name includes «важност» or «приоритет». Those key names are a guess, not a documented field.
- Author and link on the list. `СписокЗадач`'s published field list has no `Автор` and no `СсылкаДляНашаОрганизация`. Both exist on `СБИС.ПрочитатьДокумент`. The list tool copies them only when the payload already has them. The task tools do not invent `opendoc.html?guid=`; only `list_calendar_events` builds such a link, and it was opened in a signed-in browser to confirm it resolves. The document object page says the operator can change links.
- The task text. The create-task page says the body is an XML file in `Вложение`. `get_task` returns `Примечание` as `description` and the attachment name plus `Файл.Ссылка`. It does not download the file. There is no separate comments method in the pages that were read; comments are event comments.
- `РазмерСтраницы` as a JSON string. The method page says the type is a string; one news sample used a number. If a cabinet rejects the string, that is the first thing to change.
- The account-number click path (the nested help link was not opened).
- Certificate login.
- Whether `СБИС.ПодтвердитьВход` ever returns a session id string that is different from `ИдентификаторСессии`. Both are handled: a string result is stored, and a non-string result keeps `ИдентификаторСессии`, which the live check accepted on `СБИС.СписокЗадач`.
- The exact JSON Saby returns for a wrong SMS code. The server leaves the challenge in place and scrubs the code, the confirmation id, and the session id out of the text it returns.
- DPAPI itself. The Linux tests cover the mode-`0600` file and a stand-in encrypt/decrypt pair. `CryptProtectData` runs only on Windows.
- `sabyTask.ReassignTasks` has an action named «Прочитать», and the method reassigns tasks. It is not called.
- The new tools (`list_unread_dialogs`, `list_calendar_events`, task `folder` and `last_comment`) call internal web-UI methods that are not in the public API. Their names and parameters were read from the Network tab of a signed-in browser session, and a response was parsed with this code on a real cabinet through that browser. The server's own login (`X-SBISSessionID` header) was not used for `/msg/service/` and the calendar in that check, so whether the session id of the API login is accepted there is not confirmed. `dayEvents` (all-day events) were not present in the checked days; that branch is covered only by a canned answer. `last_comment.author` is the row person, taken from how the web page shows the line.

## Other limits

- Page size on these methods stops at 50. The server reads at most 10 pages per call.
- `СБИС.ПрочитатьДокумент` is a heavy call. The list tool does not call it once per row.
- Attachment links returned by the read method are valid for about a month, then HTTP 403.
- Five sessions per user. Several copies of this server, plus the browser, can hit that cap. This process does not call `СБИС.Выход`.
- Do not log the auth request. The password is in the body. Error text returned to the client replaces the password, the session id, and the confirmation id with `***`. Tools do not return those values. The HTTP bearer token is not written to the startup line or to `ServeSettings`'s repr.
- A saved session is reused on the next start, so a new SMS is not sent while that id still works. It still counts as one of the five sessions.

---

# Задачи Saby, MCP-сервер только на чтение

Небольшой MCP-сервер: ассистент читает задачи сотрудника, который вошёл в [online.saby.ru](https://online.saby.ru) (Saby, раньше СБИС, компания Тензор). По умолчанию транспорт stdio. По желанию — streamable HTTP на `127.0.0.1:8765/mcp`. SDK — официальный Python-пакет `mcp` 2.x (класс `MCPServer`, раньше он назывался FastMCP). Сервер — один Python-файл. Ставится только `uv`, системный Python не нужен.

Сервер не создаёт, не меняет, не закрывает и не переназначает задачи. HTTP-клиент шлёт только методы из списка: `СБИС.Аутентифицировать`, два метода СМС ниже, `СБИС.СписокЗадач`, `СБИС.ПрочитатьДокумент` и `СБИС.СписокИзменений`.

## Как входим

Сессия по логину и паролю: `СБИС.Аутентифицировать` на `{base}/auth/service/`, тело `{"Параметр": {"Логин", "Пароль"}}`, необязательный `НомерАккаунта`.

Для обычного сотрудника это рабочий путь. Логин и пароль те же, что открывают кабинет. Обычный результат — строка, идентификатор сессии. Дальше он уходит в заголовке `X-SBISSessionID` на `{base}/service/?srv=1`. Процесс держит идентификатор в памяти и в файле и запрашивает новый только после HTTP 401 или после JSON-RPC-ошибки, в тексте которой есть `Not authorized`, `Unauthorized` или `Необходима авторизация`. Если повтор на том же вызове снова отклонён, инструмент возвращает ошибку. Перед каждым запросом заново не входим: в справке лимит 300 вызовов аутентификации в минуту, затем блок IP на 20 минут, и у пользователя не больше 5 активных сессий.

Если кабинет просит код из СМС, `СБИС.Аутентифицировать` возвращает ошибку JSON-RPC, а не сессию. Живой клиент на PowerShell сверил такую форму: код `-32000`, сообщение `Требуется подтверждение действия`, а в `error.data.addinfo` лежат `Сообщение`, замаскированный `Телефон`, `Идентификатор` (например `vldn_type(auth)_...`), `МетодОтправкиКодаПодтверждения` = `СБИС.ОтправитьКодАутентификации`, `МетодПроверкиКодаИсключения` = `СБИС.ПодтвердитьВход` и `ИдентификаторСессии`. В справке ещё назван classid `{00000000-0000-0000-0000-1FA000001002}`.

Дальше сервер вызывает `СБИС.ОтправитьКодАутентификации` на `{base}/auth/service/`. Параметры на верхнем уровне: `{"Идентификатор": "<id>"}`. Обёртка в `Параметр` даёт ответ `В объекте нет поля Идентификатор`. Заголовок: `X-SBISSessionID: <ИдентификаторСессии>`. В результате новая строка `Идентификатор`, она заменяет старую. `send_auth_code` вызывает тот же метод ещё раз.

`confirm_auth_code` вызывает `СБИС.ПодтвердитьВход` на том же адресе с `{"Идентификатор": "<id>", "Код": "<цифры>"}` и тем же временным `X-SBISSessionID`. Справка пишет, что результат — строка с идентификатором сессии. Живая проверка показала, что после успешного подтверждения `ИдентификаторСессии` из этого ответа принимает `СБИС.СписокЗадач`. Сервер сохраняет непустую строку-результат, а если результат не строка — сохраняет `ИдентификаторСессии`. Неверный код оставляет ожидание на месте.

Если инструмент задачи требует сессию, а Saby просит код, ответ прямо говорит ассистенту спросить у пользователя цифры из СМС и вызвать `confirm_auth_code`. Это не прячется в общую фразу про ошибку входа. Пароля, идентификатора сессии и идентификатора подтверждения в этом тексте нет.

Подтверждённый идентификатор пишется в файл, чтобы следующий запуск процесса не слал новую СМС, пока сессия жива. Путь — `SABY_SESSION_FILE`, иначе:

- Windows: `%LOCALAPPDATA%\saby-tasks-mcp\session` (если переменной нет, `%APPDATA%`)
- macOS: `~/Library/Application Support/saby-tasks-mcp/session`
- остальные системы: `$XDG_DATA_HOME/saby-tasks-mcp/session` или `~/.local/share/saby-tasks-mcp/session`

На Windows файл — blob DPAPI текущего пользователя (`CryptProtectData` через ctypes, флаг `CRYPTPROTECT_UI_FORBIDDEN`, без `CRYPTPROTECT_LOCAL_MACHINE`). Другой пользователь Windows его не расшифрует. Программа от того же пользователя — может. На остальных системах в файле идентификатор сессии в UTF-8, права `0600`. Каталог `saby-tasks-mcp` создаётся с правами `0700`, когда он родитель файла. Незавершённое СМС-подтверждение в файл не пишется. HTTP 401 удаляет файл до следующего входа. `СБИС.Выход` сервер не вызывает, поэтому сохранённая сессия остаётся одной из пяти, пока Saby сам её не снимет.

Сервисный OAuth (id приложения, защищённый ключ, сервисный ключ, заголовок `X-SBISAccessToken`) в справке есть, здесь он не используется. Приложение заводят в **Настройки → Система → Безопасность → Подключения к Saby**. Это действие администратора, а токен принадлежит приложению, не сотруднику. `СБИС.СписокЗадач` без фильтра по сотруднику возвращает входящие того, кто аутентифицирован. «Мои задачи» даёт именно логин сотрудника.

Вход по сертификату в справке описан и здесь не сделан. Если Saby называет метод СМС, отличный от двух выше, сервер его не вызывает.

## Какие переменные нужны

| Переменная | Нужна | Смысл |
| --- | --- | --- |
| `SABY_LOGIN` | да | Логин кабинета: телефон, почта или имя, которое выдала компания. |
| `SABY_PASSWORD` | да | Пароль кабинета. В код и в аргументы команды его не класть. |
| `SABY_ACCOUNT` | нет | `НомерАккаунта`. Нужен, когда один логин открывает несколько кабинетов. Если пусто, Saby входит в кабинет, где пользователь был в последний раз. |
| `SABY_BASE_URL` | нет | Только origin, без пути. По умолчанию `https://online.saby.ru`. |
| `SABY_TASK_DOC_TYPE` | нет | Тип документа для `list_completed_today`. По умолчанию `СлужЗап`. |
| `SABY_SESSION_FILE` | нет | Файл с идентификатором сессии. По умолчанию путь из раздела «Как входим». |
| `SABY_ENV_FILE` | нет | Какой `.env` прочитать при старте. См. ниже. |
| `SABY_MCP_TRANSPORT` | нет | `stdio` (по умолчанию) или `http`. `streamable-http` тоже принимается как `http`. |
| `SABY_MCP_HOST` | для http | Адрес прослушивания. По умолчанию `127.0.0.1`. |
| `SABY_MCP_PORT` | для http | Порт. По умолчанию `8765`. |
| `SABY_MCP_TOKEN` | для http | Bearer-токен, не короче 32 символов, без пробелов. Без него HTTP-режим не стартует. Для stdio не используется. |
| `SABY_MCP_ALLOWED_HOSTS` | нет | Имена `Host` туннеля через запятую. Если пусто, проверка Host выключена и быстрый туннель проходит. Если задано — принимаются только localhost и эти имена. |

Откуда взять:

1. Открыть `https://online.saby.ru` и войти как обычно. `SABY_LOGIN` и `SABY_PASSWORD` — этот логин и этот пароль.
2. `НомерАккаунта` описан на странице метода аутентификации, там же ссылка «Как посмотреть номер аккаунта». Вложенную статью я не открывал, поэтому путь кликов здесь не переписан. `SABY_ACCOUNT` нужен только если вход без номера попадает не в тот кабинет.
3. Пароль кладётся в `.env`, который не коммитится, или в окружение процесса. В аргументы команды его не класть: список процессов их показывает. В `mcp.json` блок `env` лежит открытым текстом. Этот файл не коммитить. `.env` и `.env.*` уже в `.gitignore`.
4. При старте сервер читает `SABY_ENV_FILE`, если он задан, затем `./.env`, затем `.env` рядом с `server.py`. Переменная, которая уже есть в процессе и не пустая, не перезаписывается. Пустые значения файл заполняет. Строка может начинаться с `export `, значение может быть в кавычках, строка с `#` — комментарий. Токен читается только из окружения, флага `--token` нет: по той же причине со списком процессов.

## Запуск

Нужны Python 3.11+ и [uv](https://docs.astral.sh/uv/). Из любого каталога:

```bash
uv run /абсолютный/путь/server.py
```

`uv` читает блок PEP 723 в начале `server.py` и ставит `mcp`. Дальше процесс говорит по MCP через stdin/stdout. Логин он спросит только когда вызовут инструмент.

Флаги перекрывают окружение: `--transport stdio|http`, `--host`, `--port`.

Офлайн-тесты, кабинет Saby не нужен:

```bash
uv run /абсолютный/путь/test_server.py
```

## Windows, HTTP и быстрый туннель

До Saby достучивается ПК на Windows 11: PowerShell 7, установлен `uv`, системного Python нет, Saby открыт через корпоративный VPN. Ассистент подключается к этому ПК через туннель. Сервер слушает только localhost. Наружу смотрит туннель.

В PowerShell 7, из каталога с `server.py`:

```powershell
cd C:\path\to\saby-tasks-mcp

@'
SABY_LOGIN=ваш-логин
SABY_PASSWORD=ваш-пароль
SABY_MCP_TRANSPORT=http
SABY_MCP_HOST=127.0.0.1
SABY_MCP_PORT=8765
'@ | Set-Content -Encoding utf8 .env

uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Вставить напечатанный токен в `.env` строкой `SABY_MCP_TOKEN=...`. Нужно не меньше 32 символов. `uv run python` — это Python от uv, системный интерпретатор не требуется.

Запуск:

```powershell
pwsh -File .\run-server.ps1
```

`run-server.ps1` читает `.env` рядом со скриптом, не затирая уже заданные переменные, проверяет логин и длину токена и запускает `uv run .\server.py`. Без скрипта то же самое:

```powershell
uv run .\server.py --transport http
```

Процесс слушает `http://127.0.0.1:8765/mcp`. Это путь streamable HTTP. `SABY_MCP_HOST` оставить `127.0.0.1`. Правило брандмауэра на внешний интерфейс не нужно.

Во втором окне PowerShell, после установки [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) (`winget install --id Cloudflare.cloudflared`):

```powershell
cloudflared tunnel --url http://127.0.0.1:8765
```

Cloudflared печатает адрес `https://<случайный>.trycloudflare.com`. Клиент MCP ассистента ходит на `https://<случайный>.trycloudflare.com/mcp` и шлёт заголовок `Authorization: Bearer <SABY_MCP_TOKEN>`. Сравнение считает SHA-256 от обеих строк и затем вызывает `hmac.compare_digest`, поэтому разная длина не идёт более коротким путём. Нет токена или токен не тот — HTTP 401 и `WWW-Authenticate: Bearer`, без документа OAuth discovery. Если токена нет, он короче 32 символов или в нём есть пробел, HTTP-режим завершается до bind.

У SDK список разрешённых Host по умолчанию — только localhost. Быстрый туннель присылает `Host: <случайный>.trycloudflare.com`, и с этим списком ответ будет 421. Здесь проверка Host выключена, пока не задан `SABY_MCP_ALLOWED_HOSTS` (имена через запятую, плюс localhost). Отсекает вызывающего, который достучался до порта, именно bearer-токен. Когда cloudflared покажет устойчивое имя, можно записать его в `SABY_MCP_ALLOWED_HOSTS` и перезапустить сервер: проверка Host снова включится. Адрес bind в обоих случаях остаётся `127.0.0.1`.

Stdio на `SABY_MCP_TOKEN` не смотрит. Для stdio граница — процесс, который запустил сервер.

Пример записи клиента для туннеля:

```json
{
  "mcpServers": {
    "saby-tasks": {
      "url": "https://<случайный>.trycloudflare.com/mcp",
      "headers": {
        "Authorization": "Bearer <SABY_MCP_TOKEN>"
      }
    }
  }
}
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

В том же объекте `env` можно добавить `SABY_ACCOUNT`, `SABY_BASE_URL`, `SABY_TASK_DOC_TYPE`, `SABY_SESSION_FILE`. Для HTTP-клиента нужна запись с `url` из примера выше, а не `command`.

## Инструменты

Инструменты задач, диалогов и календаря только на чтение: у них `readOnlyHint`, а клиент отказывается слать метод вне списка. `auth_status` читает только состояние процесса. `send_auth_code` и `confirm_auth_code` заканчивают вход по СМС. Задачу они не меняют.

1. `auth_status()` — `logged_in`, если идентификатор сессии уже сохранён; `code_required`, если ждём СМС; плюс замаскированный телефон. Saby не вызывает и СМС не шлёт.
2. `send_auth_code()` — отправить СМС. Если подтверждения ещё нет, сначала входит. Если Saby просит код, вызывает `СБИС.ОтправитьКодАутентификации` и запоминает новый идентификатор подтверждения. Повторный вызов шлёт новую СМС.
3. `confirm_auth_code(code)` — цифры от пользователя. Пробелы и дефисы отбрасываются. При успехе сессия сохраняется. Неверный код оставляет ожидание.
4. `list_my_tasks(status=None, limit=20, milestone=None, include_all=True, with_description=False, folder=None, with_last_comment=False, commented_since=None)` — раздел «Задачи/На мне», по умолчанию все задачи (`limit` работает только при `include_all=false`), у каждой своя веха `{name, date, count}`. Вызывается внутренний метод веб-интерфейса `Задача.Список` (плоский список, страницы по 100, курсор `Навигация.Position` — запись `{Начало: <Начало последней строки>}` с номером формата `f=1`). В задаче есть `id`, `number`, `title`, `created`, `deadline`, `overdue`, `person`, `workflow`, `stage`, `stage_since`, `responsible`, `state_code`, `important`, `milestone`, `folder`, `subtasks`, `attachments`; в ответе также список вех с числом задач и `folders` (число задач по папкам Saby, «(без папки)» — корень «Входящих»). `status` ищет подстроку в названии этапа или регламента, `milestone` — в названии вехи, `folder` — в названии папки, без учёта регистра. `with_last_comment` добавляет `last_comment` `{at, author, text, state_code}` — последнюю строку комментариев, которую показывает веб-список (`РП.ПоляДляРендера.ПредыдущееСостояние`, текст без оформления, до 200 символов; `author` — лицо строки, отдельного автора Saby не присылает). `commented_since` (`YYYY-MM-DD` или `DD.MM.YYYY`) оставляет задачи, у которых последний комментарий не раньше этого дня, и включает `last_comment`. Если внутренний вызов упал (не из-за входа), берётся публичный `СБИС.СписокЗадач`, а `milestones_available` равен false. Если нужен код, ответ просит ассистента спросить пользователя и вызвать `confirm_auth_code`.
   - `list_milestones(date_from, date_to, name_contains="online/inside", folder=-1)` — вехи с датой в диапазоне, читаются по месяцам из внутреннего `Веха.СписокВех`. Возвращает `id`, `guid`, `name`, `date`, `state`, `task_count`, `responsible` и счётчики по месяцам. Диапазон не длиннее примерно двух лет.
5. `get_task(task_id)` — один документ. `description` — это `Примечание`. `comments` — это `Событие.Комментарий`. Ещё срок, автор, ответственный, исполнители с событий, названия этапов, имена вложений и ссылки на файлы. Если нужен код, текст тот же, что у списка.
6. `list_completed_today(since=None, limit=20)` — изменения за окно. Без `since`: сегодня с 00:00 до текущего момента. `since` — `YYYY-MM-DD` или `DD.MM.YYYY`, то есть с этой даты до сейчас. Часы те, которые пишет справка Saby: Москва, UTC+3.
7. `list_unread_dialogs(limit=30, unread_only=True, snippet_chars=200)` — диалоги и чаты раздела «Контакты/Диалоги», сначала новые. Вызывается внутренний `MessageDialogs.List` на `/msg/service/` с фильтром веб-страницы (`reestr=2` — «Непрочитанные», `0` — все), по 20 строк, следующая страница — от курсора `nextPosition` из мета-записи. В диалоге есть `id`, `type`, `title`, `unread`, `updated`, `participants {count, names}`, `last_message {at, author, outgoing, text, files}`, `important` и `document {id, name, url}`, если диалог привязан к задаче или другому документу (для задач «На мне» `id` равен id из `list_my_tasks`). `text` — JSON с форматированием, превращённый в простой текст и обрезанный до `snippet_chars`. `unread_dialogs_total` — счётчик страницы. Только список: ничего не помечается прочитанным и не отправляется. `limit` от 1 до 100.
8. `list_calendar_events(date_from=None, date_to=None, only_mine=False)` — события за день или диапазон до 31 дня (по умолчанию сегодня, московское время). Вызывается внутренний `EventAggregator.EventListDayDynamic` (страница «Календарь», вид по дням), по 14 дней за запрос, `ShiftMinutes=180`. В событии есть `id`, `day`, `title`, `start`, `end` (ISO с `+03:00`), `all_day`, `type`, `calendar`, `mine`, `organizer`, `is_organizer`, `participants {count, names}` и `url`. `mine` равно false у календарей-подписок (например, дежурств); `only_mine=true` их убирает. `url` — `opendoc.html?guid=<документ>&client=3`; у событий без документа его нет.

В ответах Saby дата выглядит как `ДД.ММ.ГГГГ`, дата со временем — `ДД.ММ.ГГГГ ЧЧ.ММ.СС` (в часах точки, не двоеточия).

## Что сверено со справкой

Имена и форма методов задач прочитаны на текущих страницах помощи Saby. Эта среда живой кабинет не вызывает. Ошибку СМС, форму повторной отправки, замену идентификатора подтверждения и то, что после `СБИС.ПодтвердитьВход` заголовок `ИдентификаторСессии` принимает `/service/?srv=1`, сверил клиент PowerShell на кабинете, который просит код.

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
| `СБИС.ОтправитьКодАутентификации` на `/auth/service/`. Параметр `Идентификатор` — строка, не внутри `Параметр`. Результат — новый идентификатор подтверждения. `X-SBISSessionID` — временная сессия. В комментарии этой страницы справки поле названо `SessionID`; в живом ответе и на странице подтверждения — `ИдентификаторСессии`. Сервер читает `ИдентификаторСессии`, затем `SessionID`. | https://saby.ru/help/integration/api/all_methods/send_code_auth |
| `СБИС.ПодтвердитьВход` на `/auth/service/`. Параметры `Идентификатор` и `Код`. Справка говорит, что результат — строка с идентификатором сессии. Тот же временный `X-SBISSessionID`. | https://saby.ru/help/integration/api/all_methods/accept_enter |
| Поля СМС в `data.addinfo`: замаскированный телефон, идентификатор подтверждения, метод отправки, метод проверки, временная сессия. Classid `{00000000-0000-0000-0000-1FA000001002}`. Список полей лежит на странице входа по сертификату; живая ошибка входа по паролю принесла тот же объект, с кодом JSON-RPC `-32000` и сообщением `Требуется подтверждение действия`. | https://saby.ru/help/integration/api/all_methods/authinput_ep и https://saby.ru/help/integration/api/error_code |

Примеры запросов на части страниц спрятаны в раскрывающихся блоках и текстом не приехали. Имена параметров взяты из списков полей. Единственный явный JSON-пример для `СБИС.СписокЗадач` — новость, ссылка в таблице.

## Что не проверено

- Живой вызов методов задач из этой среды. Разбор запросов и ответов покрывает `test_server.py` на заготовленных конвертах. Отдаёт ли конкретный кабинет каждое поле из схемы, не смотрел. Поток СМС сверен отдельно, тем клиентом PowerShell, который назван выше.
- Что в «Задачи/На мне» лежат только открытые задачи. Страница метода говорит, что команда возвращает этот раздел. Слова «только открытые» там нет.
- Что код `7` на событии `СлужЗап` — это нажатие «Выполнено» в интерфейсе задач. `list_completed_today` оставляет строку, только если у события внутри окна код `7` или название «Выполнение завершено успешно». Лента изменений — это не «задачи, которые закрыл я»: отбора по тому, кто нажал, нет. `closed_by` — это `Исполнитель` события, если объект пришёл. На событиях `СБИС.СписокЗадач` исполнитель описан; у `СБИС.СписокИзменений` список полей события в выгрузке страницы оборвался, поэтому исполнителя читаем, если он есть, иначе null. Пустой список не доказывает, что ничего не закрыли.
- `API.TaskList` / `API3.TaskList` с `Тип` = `Выполненные` (ещё `Мои`, `ОтМеня`, `Нераспределенные`). Две официальные страницы ExtSDK расходятся в имени: в таблице реестров `API.TaskList`, в статье про задачи `API3.TaskList`. Обе описывают плагин Saby (OLE / `CallSabyApi`), а не задокументированный HTTP-вызов на `/service/?srv=1`. Этот сервер его не вызывает. Именно этот реестр совпадает с папкой «Выполненные» на экране, и у него есть фильтр по датам. Если код `7` окажется неверным сигналом для внутренних задач, проверять на HTTP нужно этот метод.
- Важность. В опубликованной схеме списка и карточки такого поля нет. `priority` остаётся null, пока в документе или в `Расширение` не встретится ключ, в имени которого есть «важност» или «приоритет». Эти имена — догадка, не поле из справки.
- Автор и ссылка в списке. В опубликованных полях `СписокЗадач` нет `Автор` и нет `СсылкаДляНашаОрганизация`. Оба есть у `СБИС.ПрочитатьДокумент`. Список копирует их, только если они уже пришли в ответе. Ссылку вида `opendoc.html?guid=` инструменты задач не собирают; её собирает только `list_calendar_events`, переход по такой ссылке проверен в браузере с входом. На странице объекта «Документ» написано, что оператор может менять ссылки.
- Текст задачи. Страница создания говорит, что тело — XML-файл во `Вложение`. `get_task` отдаёт `Примечание` как `description`, плюс имя вложения и `Файл.Ссылка`. Файл не скачивается. Отдельного метода комментариев на просмотренных страницах нет: комментарии — это комментарии событий.
- `РазмерСтраницы` как JSON-строка. Страница метода пишет тип «строка», в новости ушло число. Если кабинет отвергнет строку, менять в первую очередь это.
- Путь кликов до номера аккаунта: вложенную статью не открывал.
- Вход по сертификату.
- Отличается ли строка-результат `СБИС.ПодтвердитьВход` от `ИдентификаторСессии`. Обработаны оба случая: строка-результат сохраняется, а нестроковый результат оставляет `ИдентификаторСессии`. Именно его живая проверка отдала в `СБИС.СписокЗадач`.
- Точный JSON, которым Saby отвечает на неверный код из СМС. Сервер оставляет ожидание и вычищает из текста ответа код, идентификатор подтверждения и идентификатор сессии.
- Сам DPAPI. Тесты на Linux покрывают файл с правами `0600` и подставную пару шифрования. `CryptProtectData` выполняется только на Windows.
- У `sabyTask.ReassignTasks` есть действие «Прочитать», при этом метод переназначает задачи. Он не вызывается.
- Новые инструменты (`list_unread_dialogs`, `list_calendar_events`, `folder` и `last_comment` у задач) вызывают внутренние методы веб-интерфейса, их нет в публичном API. Имена и параметры сняты со вкладки Network вошедшей браузерной сессии, ответ разобран этим кодом на живом кабинете через тот же браузер. Собственный вход сервера (заголовок `X-SBISSessionID`) для `/msg/service/` и календаря при этой проверке не использовался, поэтому принимает ли их id сессии из API-входа, не подтверждено. Событий `dayEvents` (на весь день) в проверенных днях не было; эта ветка проверена только заготовленным ответом. `last_comment.author` — лицо строки, по тому как веб-страница показывает эту строку.

## Прочие пределы

- Размер страницы у этих методов не больше 50. За один вызов сервер читает не больше 10 страниц.
- `СБИС.ПрочитатьДокумент` тяжёлый. Список не вызывает его на каждую строку.
- Ссылки на вложения из чтения документа живут около месяца, потом HTTP 403.
- Пять сессий на пользователя. Несколько копий этого сервера плюс браузер упираются в потолок. `СБИС.Выход` процесс не вызывает.
- Тело запроса аутентификации не логировать: в нём пароль. В тексте ошибки, который уходит клиенту, пароль, идентификатор сессии и идентификатор подтверждения заменены на `***`. Инструменты эти значения не возвращают. Bearer-токен HTTP не попадает ни в строку старта, ни в `repr` настроек.
- Сохранённая сессия подхватывается на следующем запуске, поэтому новая СМС не уходит, пока этот идентификатор ещё принимается. В лимите пяти сессий она всё равно считается.
