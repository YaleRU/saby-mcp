# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "mcp>=2.3,<3",
# ]
# ///
"""Read-only MCP server for the current user's Saby (online.saby.ru) tasks.

Auth is a login/password session: СБИС.Аутентифицировать on /auth/service/,
then X-SBISSessionID on /service/?srv=1. The process caches that session and
starts a new one only after HTTP 401 (or the same authorization wording).

Only the methods in READ_ONLY_METHODS are ever sent. Nothing here creates,
edits, closes, or reassigns a task.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any, Protocol

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

# Saby documents its servers as Moscow time, UTC+3, all year.
SABY_TZ = timezone(timedelta(hours=3), name="UTC+3")
USER_AGENT = "saby-tasks-mcp/0.1 (read-only)"
DEFAULT_BASE_URL = "https://online.saby.ru"
DEFAULT_TASK_DOC_TYPE = "СлужЗап"
MAX_PAGES = 10
PAGE_SIZE = 50
# General document-state table, not a task-specific "Done" button.
SUCCESS_STATE_CODE = "7"
SUCCESS_STATE_NAME = "Выполнение завершено успешно"

READ_ONLY_METHODS = frozenset(
    {
        "СБИС.Аутентифицировать",
        "СБИС.СписокЗадач",
        "СБИС.ПрочитатьДокумент",
        "СБИС.СписокИзменений",
    }
)

LIST_CAVEAT = (
    "Список взят методом СБИС.СписокЗадач, ТипСписка «НаМне» (раздел «Задачи/На мне»). "
    "Страница метода не пишет, что в разделе только незакрытые задачи. "
    "Важность в описанной схеме ответа отсутствует: priority заполняется только если "
    "в объекте или в Расширение есть ключ со словами «важност» или «приоритет». "
    "Автор и ссылка описаны у СБИС.ПрочитатьДокумент; здесь они есть только когда "
    "пришли в этом ответе."
)
READ_CAVEAT = (
    "Карточка — это СБИС.ПрочитатьДокумент. Описание берётся из Примечание. "
    "Текст задачи типа СлужЗап справка кладёт в XML-вложение; файл вложения этот "
    "сервер не скачивает. Комментарии — это Событие.Комментарий, отдельного метода "
    "комментариев в просмотренных страницах справки нет."
)
COMPLETED_CAVEAT = (
    "Метод СБИС.СписокИзменений с Тип=СлужЗап (или SABY_TASK_DOC_TYPE). "
    "Так страница задач описывает контроль выполнения. В выборку попадает документ, "
    "у которого событие внутри окна имеет код состояния 7 или название "
    "«Выполнение завершено успешно». Это общий код успешного завершения документа, "
    "а не подтверждённая отметка «Выполнено» в интерфейсе задач. Кто закрыл задачу, "
    "метод не фильтрует. Реестр ExtSDK «Выполненные» (API.TaskList / API3.TaskList) "
    "не вызывается: он описан для плагина Saby, не для HTTP JSON-RPC."
)

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


class SabyError(Exception):
    """Base error for a Saby call that the user can act on."""


class SabyAuthError(SabyError):
    """Login failed, or a dead session could not be replaced."""


class SabyApiError(SabyError):
    """The service answered, and the answer is not a usable result."""


class Transport(Protocol):
    def post(
        self, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, Any]:
        """Return the HTTP status and a parsed JSON value, or a response string."""


class UrllibTransport:
    def __init__(self, timeout: float = 45.0) -> None:
        self.timeout = timeout

    def post(
        self, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, Any]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        except urllib.error.URLError as exc:
            raise SabyApiError(f"Could not reach Saby: {exc.reason}") from exc
        text = raw.decode("utf-8", errors="replace")
        try:
            return status, json.loads(text)
        except json.JSONDecodeError:
            return status, text


class SabyConfig:
    def __init__(
        self,
        login: str,
        password: str,
        account: str | None,
        base_url: str,
        task_doc_type: str,
    ) -> None:
        self.login = login
        self.password = password
        self.account = account
        self.base_url = base_url
        self.task_doc_type = task_doc_type

    @property
    def auth_url(self) -> str:
        return f"{self.base_url}/auth/service/"

    @property
    def service_url(self) -> str:
        return f"{self.base_url}/service/?srv=1"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> SabyConfig:
        import os

        env = os.environ if environ is None else environ
        login = (env.get("SABY_LOGIN") or "").strip()
        password = env.get("SABY_PASSWORD") or ""
        if not login or not password:
            raise SabyAuthError(
                "SABY_LOGIN and SABY_PASSWORD are required. "
                "They are the login and password of the online.saby.ru cabinet."
            )
        base = (env.get("SABY_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
        if not base.startswith(("https://", "http://")) or " " in base:
            raise SabyApiError(
                "SABY_BASE_URL must be an http(s) origin, for example https://online.saby.ru."
            )
        account = (env.get("SABY_ACCOUNT") or "").strip() or None
        doc_type = (env.get("SABY_TASK_DOC_TYPE") or DEFAULT_TASK_DOC_TYPE).strip()
        if not doc_type or len(doc_type) > 64:
            raise SabyApiError("SABY_TASK_DOC_TYPE must be a short document type name.")
        return cls(login, password, account, base, doc_type)


def check_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > PAGE_SIZE:
        raise ValueError(f"limit must be an integer from 1 to {PAGE_SIZE}.")
    return limit


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return []


def is_yes(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().casefold() in {"да", "yes", "true", "1"}
    return False


def person_view(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    parts = [
        part.strip()
        for part in (value.get("Фамилия"), value.get("Имя"), value.get("Отчество"))
        if isinstance(part, str) and part.strip()
    ]
    name = " ".join(parts)
    if not name and isinstance(value.get("Название"), str):
        name = value["Название"].strip()
    ident = value.get("Идентификатор")
    department = None
    dept = value.get("Подразделение")
    if isinstance(dept, dict) and isinstance(dept.get("Название"), str):
        department = dept["Название"].strip() or None
    if not name and not ident:
        return None
    return {
        "id": ident if isinstance(ident, str) and ident else None,
        "name": name or None,
        "department": department,
    }


def status_view(value: Any) -> dict[str, str | None]:
    if not isinstance(value, dict):
        return {"code": None, "name": None}
    code = value.get("Код")
    name = value.get("Название") or value.get("Описание")
    return {
        "code": None if code is None else str(code).strip(),
        "name": name.strip() if isinstance(name, str) and name.strip() else None,
    }


def status_matches(status: Mapping[str, Any], query: str) -> bool:
    needle = query.strip().casefold()
    code = str(status.get("code") or "").casefold()
    name = str(status.get("name") or "").casefold()
    return needle == code or needle in name


def find_priority(document: Mapping[str, Any]) -> Any:
    """Copy a priority-like value if the payload happens to carry one.

    The published schemas of СБИС.СписокЗадач and СБИС.ПрочитатьДокумент do not
    list importance. This only looks at the document and at Расширение.
    """

    def scan(obj: Mapping[str, Any]) -> Any:
        for key, item in obj.items():
            if not isinstance(key, str):
                continue
            folded = key.casefold()
            if "важност" in folded or "приоритет" in folded:
                if item not in (None, ""):
                    return item
        return None

    found = scan(document)
    if found is not None:
        return found
    extra = document.get("Расширение")
    if isinstance(extra, dict):
        return scan(extra)
    return None


def find_deadline(document: Mapping[str, Any]) -> str | None:
    term = document.get("Срок")
    if isinstance(term, str) and term.strip():
        return term.strip()
    regulation = document.get("Регламент")
    if isinstance(regulation, dict):
        nested = regulation.get("Срок")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return None


def find_link(document: Mapping[str, Any]) -> str | None:
    link = document.get("СсылкаДляНашаОрганизация")
    if isinstance(link, str) and link.strip():
        return link.strip()
    return None


def regulation_name(document: Mapping[str, Any]) -> str | None:
    regulation = document.get("Регламент")
    if isinstance(regulation, dict) and isinstance(regulation.get("Название"), str):
        name = regulation["Название"].strip()
        return name or None
    return None


def text_or_none(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def comments_of(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    comments = []
    for event in as_list(document.get("Событие")):
        if not isinstance(event, dict):
            continue
        text = text_or_none(event.get("Комментарий"))
        if not text:
            continue
        author = person_view(event.get("Исполнитель"))
        comments.append(
            {
                "at": text_or_none(event.get("ДатаВремя")),
                "event": text_or_none(event.get("Название")),
                "text": text,
                "author": None if author is None else author.get("name"),
            }
        )
    return comments


def attachments_of(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for item in as_list(document.get("Вложение")):
        if not isinstance(item, dict):
            continue
        file_info = item.get("Файл") if isinstance(item.get("Файл"), dict) else {}
        rows.append(
            {
                "id": text_or_none(item.get("Идентификатор")),
                "name": text_or_none(item.get("Название")),
                "file_name": text_or_none(file_info.get("Имя")),
                "file_link": text_or_none(file_info.get("Ссылка")),
                "service": text_or_none(item.get("Служебный")),
            }
        )
    return rows


def executors_of(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any]] = set()
    for event in as_list(document.get("Событие")):
        if not isinstance(event, dict):
            continue
        person = person_view(event.get("Исполнитель"))
        if person is None:
            continue
        key = (person.get("id"), person.get("name"))
        if key in seen:
            continue
        seen.add(key)
        found.append(person)
    return found


def stages_of(document: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    nodes = as_list(document.get("Этап"))
    for event in as_list(document.get("Событие")):
        if isinstance(event, dict):
            nodes.extend(as_list(event.get("Этап")))
    for node in nodes:
        if isinstance(node, dict):
            name = text_or_none(node.get("Название"))
            if name and name not in names:
                names.append(name)
    return names


def is_deleted(document: Mapping[str, Any]) -> bool:
    return str(document.get("Удален", "")).strip().casefold() == "да"


def task_summary(document: Mapping[str, Any]) -> dict[str, Any] | None:
    if is_deleted(document):
        return None
    ident = text_or_none(document.get("Идентификатор"))
    if not ident:
        return None
    return {
        "id": ident,
        "title": text_or_none(document.get("Название")),
        "status": status_view(document.get("Состояние")),
        "priority": find_priority(document),
        "deadline": find_deadline(document),
        "author": person_view(document.get("Автор")),
        "link": find_link(document),
        "number": text_or_none(document.get("Номер")),
        "document_type": text_or_none(document.get("Тип")),
        "regulation": regulation_name(document),
        "created_at": text_or_none(document.get("ДатаВремяСоздания")),
    }


def task_detail(document: Mapping[str, Any]) -> dict[str, Any]:
    summary = task_summary(document) or {
        "id": text_or_none(document.get("Идентификатор")),
        "title": text_or_none(document.get("Название")),
        "status": status_view(document.get("Состояние")),
        "priority": find_priority(document),
        "deadline": find_deadline(document),
        "author": person_view(document.get("Автор")),
        "link": find_link(document),
        "number": text_or_none(document.get("Номер")),
        "document_type": text_or_none(document.get("Тип")),
        "regulation": regulation_name(document),
        "created_at": text_or_none(document.get("ДатаВремяСоздания")),
    }
    note = text_or_none(document.get("Примечание"))
    summary.update(
        {
            "deleted": is_deleted(document),
            "description": note,
            "note": note,
            "responsible": person_view(document.get("Ответственный")),
            "executors": executors_of(document),
            "comments": comments_of(document),
            "attachments": attachments_of(document),
            "stages": stages_of(document),
            "caveat": READ_CAVEAT,
        }
    )
    return summary


def documents_from_list(result: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if isinstance(result, list):
        return [item for item in result if isinstance(item, dict)], {}
    if not isinstance(result, dict):
        raise SabyApiError("Saby list result is not an object.")
    rows = [item for item in as_list(result.get("Документ")) if isinstance(item, dict)]
    navigation = result.get("Навигация")
    return rows, navigation if isinstance(navigation, dict) else {}


def one_document(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise SabyApiError("СБИС.ПрочитатьДокумент returned a non-object result.")
    looks_like_doc = isinstance(result.get("Идентификатор"), str) and any(
        key in result for key in ("Название", "Состояние", "Событие", "Автор", "Примечание")
    )
    if looks_like_doc:
        return result
    inner = result.get("Документ")
    if isinstance(inner, dict):
        return inner
    if isinstance(inner, list) and len(inner) == 1 and isinstance(inner[0], dict):
        return inner[0]
    keys = list(result)[:20]
    raise SabyApiError(
        "СБИС.ПрочитатьДокумент returned no document. Top-level keys: " + ", ".join(map(str, keys))
    )


def parse_saby_datetime(value: str) -> datetime | None:
    text = value.strip()
    for fmt in ("%d.%m.%Y %H.%M.%S", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed.replace(tzinfo=SABY_TZ)
    return None


def format_saby_datetime(moment: datetime) -> str:
    return moment.astimezone(SABY_TZ).strftime("%d.%m.%Y %H.%M.%S")


def parse_since(value: str) -> date:
    text = value.strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError("since must be a date as YYYY-MM-DD or DD.MM.YYYY.")


def completed_window(since: str | None, now: datetime) -> tuple[datetime, datetime]:
    current = now.astimezone(SABY_TZ)
    start_day = current.date() if since is None or not since.strip() else parse_since(since)
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=SABY_TZ)
    if start > current:
        raise ValueError(
            "since is later than the current Saby clock (Moscow, UTC+3)."
        )
    return start, current


def event_state(event: Mapping[str, Any]) -> tuple[str | None, str | None]:
    state = status_view(event.get("Состояние"))
    return state["code"], state["name"]


def event_success_reason(event: Mapping[str, Any]) -> str | None:
    code, name = event_state(event)
    if code == SUCCESS_STATE_CODE:
        return "event_state_code"
    if name and name.casefold() == SUCCESS_STATE_NAME.casefold():
        return "event_state_name"
    title = text_or_none(event.get("Название"))
    if title and title.casefold() == SUCCESS_STATE_NAME.casefold():
        return "event_name"
    return None


def event_moment(event: Mapping[str, Any]) -> datetime | None:
    raw = event.get("ДатаВремя")
    if not isinstance(raw, str):
        return None
    return parse_saby_datetime(raw)


class SabyClient:
    def __init__(self, config: SabyConfig, transport: Transport | None = None) -> None:
        self.config = config
        self.transport = transport or UrllibTransport()
        self.session_id: str | None = None
        self._ids = 0
        self._lock = threading.Lock()

    def call(self, method: str, params: dict[str, Any]) -> Any:
        with self._lock:
            return self._call_locked(method, params, auth=False, retried=False)

    def list_my_tasks(self, status: str | None = None, limit: int = 20) -> dict[str, Any]:
        kept_limit = check_limit(limit)
        query = status.strip() if isinstance(status, str) and status.strip() else None
        cursor: str | None = None
        tasks: list[dict[str, Any]] = []
        has_more = False
        pages = 0
        for pages in range(1, MAX_PAGES + 1):
            filt: dict[str, Any] = {
                "ТипСписка": "НаМне",
                "ДопПоля": "ДополнительныеПоля",
                "Навигация": {"РазмерСтраницы": str(PAGE_SIZE)},
            }
            if cursor:
                filt["Навигация"]["Позиция"] = {"ДатаВремя": cursor}
            result = self.call("СБИС.СписокЗадач", {"Фильтр": filt})
            documents, navigation = documents_from_list(result)
            stopped = False
            for index, document in enumerate(documents):
                summary = task_summary(document)
                if summary is None:
                    continue
                if query and not status_matches(summary["status"], query):
                    continue
                tasks.append(summary)
                if len(tasks) >= kept_limit:
                    rest = documents[index + 1 :]
                    more_here = any(
                        (item := task_summary(row)) is not None
                        and (query is None or status_matches(item["status"], query))
                        for row in rest
                    )
                    has_more = more_here or is_yes(navigation.get("ЕстьЕще"))
                    stopped = True
                    break
            if stopped:
                break
            if not is_yes(navigation.get("ЕстьЕще")):
                break
            position = navigation.get("СледующаяПозиция")
            next_cursor = position.get("ДатаВремя") if isinstance(position, dict) else None
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                has_more = True
                break
            cursor = next_cursor
        else:
            has_more = True
        return {
            "tasks": tasks,
            "count": len(tasks),
            "has_more": has_more,
            "pages_read": pages,
            "api": {"method": "СБИС.СписокЗадач", "list_type": "НаМне"},
            "caveat": LIST_CAVEAT,
        }

    def get_task(self, task_id: str) -> dict[str, Any]:
        ident = task_id.strip()
        if not ident:
            raise ValueError("task_id is required.")
        result = self.call("СБИС.ПрочитатьДокумент", {"Документ": {"Идентификатор": ident}})
        return task_detail(one_document(result))

    def list_completed_since(
        self,
        since: str | None = None,
        limit: int = 20,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        kept_limit = check_limit(limit)
        start, end = completed_window(since, now or datetime.now(SABY_TZ))
        cursor_time = format_saby_datetime(start)
        end_time = format_saby_datetime(end)
        cursor_event: str | None = None
        found: dict[str, dict[str, Any]] = {}
        truncated = False
        pages = 0
        for pages in range(1, MAX_PAGES + 1):
            filt = {
                "Тип": self.config.task_doc_type,
                "ДатаВремяС": cursor_time,
                "ДатаВремяПо": end_time,
                "Навигация": {"РазмерСтраницы": str(PAGE_SIZE)},
            }
            if cursor_event:
                filt["ИдентификаторСобытия"] = cursor_event
            result = self.call("СБИС.СписокИзменений", {"Фильтр": filt})
            documents, navigation = documents_from_list(result)
            if not documents:
                break
            last_event_id: str | None = None
            last_event_time: str | None = None
            for document in documents:
                for event in as_list(document.get("Событие")):
                    if not isinstance(event, dict):
                        continue
                    event_id = text_or_none(event.get("Идентификатор"))
                    event_time = text_or_none(event.get("ДатаВремя"))
                    if event_id:
                        last_event_id = event_id
                        if event_time:
                            last_event_time = event_time
                    if is_deleted(document):
                        continue
                    moment = event_moment(event)
                    reason = event_success_reason(event)
                    if moment is None or reason is None:
                        continue
                    if moment < start or moment > end:
                        continue
                    summary = task_summary(document)
                    if summary is None:
                        continue
                    author = person_view(event.get("Исполнитель"))
                    row = {
                        **summary,
                        "closed_at": format_saby_datetime(moment),
                        "closed_by": author,
                        "close_event": text_or_none(event.get("Название")),
                        "close_comment": text_or_none(event.get("Комментарий")),
                        "matched_on": reason,
                        "_moment": moment,
                    }
                    previous = found.get(summary["id"])
                    if previous is None or moment >= previous["_moment"]:
                        found[summary["id"]] = row
            if "ЕстьЕще" in navigation and not is_yes(navigation.get("ЕстьЕще")):
                break
            if len(documents) < PAGE_SIZE and not is_yes(navigation.get("ЕстьЕще")):
                break
            if not last_event_id or last_event_id == cursor_event:
                truncated = True
                break
            cursor_event = last_event_id
            if last_event_time:
                cursor_time = last_event_time
        else:
            truncated = True
        ordered = sorted(found.values(), key=lambda item: item["_moment"], reverse=True)
        has_more = truncated or len(ordered) > kept_limit
        tasks = []
        for item in ordered[:kept_limit]:
            item = dict(item)
            item.pop("_moment", None)
            tasks.append(item)
        return {
            "tasks": tasks,
            "count": len(tasks),
            "has_more": has_more,
            "truncated": truncated,
            "pages_read": pages,
            "window": {"from": format_saby_datetime(start), "to": end_time, "clock": "UTC+3"},
            "document_type": self.config.task_doc_type,
            "api": {"method": "СБИС.СписокИзменений", "document_type": self.config.task_doc_type},
            "caveat": COMPLETED_CAVEAT,
        }

    def _call_locked(self, method: str, params: dict[str, Any], *, auth: bool, retried: bool) -> Any:
        if method not in READ_ONLY_METHODS:
            allowed = ", ".join(sorted(READ_ONLY_METHODS))
            raise SabyApiError(f"Refused method {method}. This server only calls: {allowed}.")
        if not auth and not self.session_id:
            self._authenticate()
        status, payload = self._post(method, params, auth=auth)
        expired = self._session_expired(status, payload)
        if not auth and expired and not retried:
            self.session_id = None
            self._authenticate()
            return self._call_locked(method, params, auth=False, retried=True)
        if not auth and expired and retried:
            raise SabyAuthError(
                "Saby rejected the session and a new login did not help. "
                + self._error_text(payload)
            )
        return self._unwrap(status, payload, auth=auth)

    def _authenticate(self) -> None:
        login = self.config.login
        password = self.config.password
        if not login or not password:
            raise SabyAuthError(
                "SABY_LOGIN and SABY_PASSWORD are required. "
                "They are the login and password of the online.saby.ru cabinet."
            )
        parameter: dict[str, str] = {"Логин": login, "Пароль": password}
        if self.config.account:
            parameter["НомерАккаунта"] = self.config.account
        status, payload = self._post(
            "СБИС.Аутентифицировать", {"Параметр": parameter}, auth=True
        )
        result = self._unwrap(status, payload, auth=True)
        if not isinstance(result, str) or not result.strip():
            raise SabyAuthError(
                "Saby authentication did not return a session id string. "
                f"Result type: {type(result).__name__}."
            )
        self.session_id = result.strip()

    def _post(self, method: str, params: dict[str, Any], *, auth: bool) -> tuple[int, Any]:
        self._ids += 1
        body = {"jsonrpc": "2.0", "method": method, "params": params, "id": self._ids}
        headers = {
            "Content-Type": "application/json-rpc;charset=utf-8",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if not auth and self.session_id:
            headers["X-SBISSessionID"] = self.session_id
        url = self.config.auth_url if auth or method == "СБИС.Аутентифицировать" else self.config.service_url
        try:
            return self.transport.post(url, body, headers)
        except SabyError:
            raise
        except Exception as exc:
            raise SabyApiError(f"Could not reach Saby: {exc}") from exc

    def _unwrap(self, status: int, payload: Any, *, auth: bool) -> Any:
        error = payload.get("error") if isinstance(payload, dict) else None
        if error:
            text = self._error_text(payload)
            if auth:
                raise SabyAuthError("Saby authentication failed. " + text)
            raise SabyApiError(text)
        if status >= 400:
            snippet = payload if isinstance(payload, str) else "no JSON body"
            text = self._scrub(f"HTTP {status}: {str(snippet)[:300]}")
            if auth or status == 401:
                raise SabyAuthError("Saby rejected the session. " + text)
            raise SabyApiError("Saby request failed. " + text)
        if not isinstance(payload, dict) or "result" not in payload:
            raise SabyApiError(f"Saby returned HTTP {status} without a JSON-RPC result.")
        return payload["result"]

    def _session_expired(self, status: int, payload: Any) -> bool:
        if status == 401:
            return True
        text = self._error_text(payload).casefold()
        return any(
            marker in text
            for marker in ("not authorized", "unauthorized", "необходима авторизация")
        )

    def _error_text(self, payload: Any) -> str:
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            error = payload["error"]
            message = error.get("message") or "unknown error"
            details = error.get("details") or ""
            data = error.get("data") or ""
            text = f"Saby error {error.get('code')}: {message}"
            if details:
                text += f". {details}"
            if data and data != details:
                text += f" ({data})"
            return self._scrub(text)[:800]
        if isinstance(payload, str):
            return self._scrub(payload)[:800]
        return self._scrub("Saby returned an unrecognized error.")

    def _scrub(self, text: str) -> str:
        password = self.config.password
        if password:
            text = text.replace(password, "***")
        return text


_client: SabyClient | None = None


def get_client() -> SabyClient:
    global _client
    if _client is None:
        _client = SabyClient(SabyConfig.from_env())
    return _client


def set_client(client: SabyClient | None) -> None:
    global _client
    _client = client


def _guard(fn: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except (SabyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    wrapper.__annotations__ = getattr(fn, "__annotations__", {})
    wrapper.__wrapped__ = fn  # type: ignore[attr-defined]
    return wrapper


mcp = MCPServer(
    "saby-tasks",
    instructions=(
        "Read-only view of the signed-in employee's tasks on online.saby.ru (Saby, formerly SBIS). "
        "No tool creates, edits, closes, or reassigns a task."
    ),
    version="0.1.0",
)


@mcp.tool(
    annotations=_READ_ONLY,
    structured_output=False,
    title="List my open Saby tasks",
)
@_guard
def list_my_tasks(status: str | None = None, limit: int = 20) -> dict[str, Any]:
    """Tasks from the signed-in user's Saby inbox «Задачи/На мне».

    Returns id, title, status (code and name), priority (usually null), deadline,
    author, and link when the payload has them. `status` filters by state code
    (exact) or state name (substring), case-insensitive. `limit` is 1..50.

    This calls СБИС.СписокЗадач with ТипСписка «НаМне». The help page does not
    define that folder as strictly open work. Priority is not a documented field.
    Author and the cabinet link are documented on СБИС.ПрочитатьДокумент; here
    they are filled only if this response already contains them. Deleted rows
    (Удален = Да) are dropped.
    """

    return get_client().list_my_tasks(status=status, limit=limit)


@mcp.tool(
    annotations=_READ_ONLY,
    structured_output=False,
    title="Read one Saby task",
)
@_guard
def get_task(task_id: str) -> dict[str, Any]:
    """Full read of one task by its Saby document id (Документ.Идентификатор).

    Uses СБИС.ПрочитатьДокумент. Description is Примечание. Comments are the
    Комментарий fields of Событие. Also returns deadline, author, responsible,
    executors found on events, stage names, and attachment names with file links.
    The task body of a СлужЗап lives in an XML attachment; this tool does not
    download that file. The cabinet link is СсылкаДляНашаОрганизация.
    """

    return get_client().get_task(task_id)


@mcp.tool(
    annotations=_READ_ONLY,
    structured_output=False,
    title="List Saby tasks completed since a date",
)
@_guard
def list_completed_today(since: str | None = None, limit: int = 20) -> dict[str, Any]:
    """Tasks whose workflow event in the window looks like successful completion.

    With no `since`, the window is today from 00:00 on the Saby clock (Moscow, UTC+3)
    until now. `since` accepts YYYY-MM-DD or DD.MM.YYYY and means "from that date
    through now" on the same clock. `limit` is 1..50.

    Calls СБИС.СписокИзменений with Тип = SABY_TASK_DOC_TYPE (default СлужЗап),
    the type named on the Saby task API pages. A row is kept only when an event
    inside the window has state code 7 or the name «Выполнение завершено успешно».
    That code is the general document success code. The task help page does not
    say it is written when an employee presses Done, and the method does not
    filter by who closed the task. `closed_by` is the event's Исполнитель when
    present. An empty list does not prove that nothing was closed.
    """

    return get_client().list_completed_since(since=since, limit=limit)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
