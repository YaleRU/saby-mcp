# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "mcp>=2.3,<3",
# ]
# ///
"""Read-only MCP server for the current user's Saby (online.saby.ru) tasks.

Auth is a login/password session: СБИС.Аутентифицировать on /auth/service/.
If the cabinet asks for an SMS code, the next calls are
СБИС.ОтправитьКодАутентификации and СБИС.ПодтвердитьВход, still on
/auth/service/, with X-SBISSessionID set to the temporary session from that
error. After confirmation the session id is sent on /service/?srv=1.
The id is kept in memory and in a file under the user data directory, and a
new login starts only after HTTP 401 (or the same authorization wording).

Only the methods in READ_ONLY_METHODS are ever sent. Nothing here creates,
edits, closes, or reassigns a task. The default transport is stdio. HTTP is
optional and requires a bearer token.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations

# Saby documents its servers as Moscow time, UTC+3, all year.
SABY_TZ = timezone(timedelta(hours=3), name="UTC+3")
USER_AGENT = "saby-tasks-mcp/0.2 (read-only)"
DEFAULT_BASE_URL = "https://online.saby.ru"
DEFAULT_TASK_DOC_TYPE = "СлужЗап"
MAX_PAGES = 10
PAGE_SIZE = 50
# General document-state table, not a task-specific "Done" button.
SUCCESS_STATE_CODE = "7"
SUCCESS_STATE_NAME = "Выполнение завершено успешно"

SEND_CODE_METHOD = "СБИС.ОтправитьКодАутентификации"
CONFIRM_CODE_METHOD = "СБИС.ПодтвердитьВход"
CONFIRM_MESSAGE = "Требуется подтверждение действия"
# Help page classid {00000000-0000-0000-0000-1FA000001002}, compared case-folded.
SMS_CLASS_MARK = "1fa000001002"
MIN_HTTP_TOKEN_LEN = 32
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
MCP_HTTP_PATH = "/mcp"
PLAIN_SESSION_PREFIX = b"saby-session-v1\n"
DPAPI_SESSION_PREFIX = b"saby-session-dpapi-v1\n"
# Current-user DPAPI. CRYPTPROTECT_LOCAL_MACHINE is intentionally not set.
CRYPTPROTECT_UI_FORBIDDEN = 0x01

TASK_LIST_METHOD = "Задача.Список"
MILESTONE_LIST_METHOD = "Веха.СписокВех"
DIALOG_LIST_METHOD = "MessageDialogs.List"
CALENDAR_LIST_METHOD = "EventAggregator.EventListDayDynamic"
# Internal methods of the Saby web UI. They are read-only list calls with protocol 7.
# Tasks, milestones and the calendar are on /service/, dialogs are on /msg/service/.
INTERNAL_METHODS = frozenset(
    {TASK_LIST_METHOD, MILESTONE_LIST_METHOD, DIALOG_LIST_METHOD, CALENDAR_LIST_METHOD}
)
INTERNAL_PROTOCOL = 7
# The web UI fills «ВехаДокумента» only for pages up to a few hundred rows, so pages stay at 100.
TASK_PAGE_SIZE = 100
MAX_TASK_PAGES = 50
MILESTONE_LIMIT = 2000
MAX_MILESTONE_REQUESTS = 120
DEFAULT_MILESTONE_NAME = "online/inside"
# The web page asks for 20 dialogs at a time. «reestr» is the list filter of the page:
# 0 is all dialogs, 2 is «Непрочитанные».
DIALOG_PAGE_SIZE = 20
MAX_DIALOG_PAGES = 8
MAX_DIALOGS = 100
DIALOG_REESTR_ALL = 0
DIALOG_REESTR_UNREAD = 2
DEFAULT_SNIPPET_CHARS = 200
NO_FOLDER = "(без папки)"
MAX_SNIPPET_CHARS = 1000
CALENDAR_CHUNK_DAYS = 14
MAX_CALENDAR_DAYS = 31
COMMENT_SNIPPET_CHARS = 200
# Saby clock in minutes from UTC; the calendar returns local times for this shift.
CALENDAR_SHIFT_MINUTES = 180

READ_ONLY_METHODS = frozenset(
    {
        "СБИС.Аутентифицировать",
        SEND_CODE_METHOD,
        CONFIRM_CODE_METHOD,
        "СБИС.СписокЗадач",
        "СБИС.ПрочитатьДокумент",
        "СБИС.СписокИзменений",
        TASK_LIST_METHOD,
        MILESTONE_LIST_METHOD,
        DIALOG_LIST_METHOD,
        CALENDAR_LIST_METHOD,
    }
)
AUTH_METHODS = frozenset(
    {
        "СБИС.Аутентифицировать",
        SEND_CODE_METHOD,
        CONFIRM_CODE_METHOD,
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

INTERNAL_CAVEAT = (
    "Список взят внутренним методом веб-интерфейса «Задача.Список» (ТипСписка «НаМне», плоский список, "
    "страницы по 100 строк с курсором по полю Начало). Метод не входит в публичное API Saby и может "
    "измениться. Веха (ВехаДокумента) приходит только для страниц до нескольких сотен строк. "
    "person — второе лицо строки списка (обычно тот, кто поставил или передал задачу), это не "
    "подтверждённый автор. stage — активный этап регламента."
)

DIALOGS_CAVEAT = (
    "Список взят внутренним методом веб-интерфейса «MessageDialogs.List» на /msg/service/ (раздел «Контакты/Диалоги»). "
    "Метод не входит в публичное API Saby и может измениться. Список только читается: диалоги не помечаются "
    "прочитанными, ничего не отправляется. Текст — начало последнего сообщения без оформления. "
    "document.id — это id документа в Saby; для задач «На мне» он равен id из list_my_tasks."
)
CALENDAR_CAVEAT = (
    "События взяты внутренним методом веб-интерфейса «EventAggregator.EventListDayDynamic» (страница «Календарь», "
    "вид «Дни»). Метод не входит в публичное API Saby и может измениться. Время — по часам Saby (Москва, UTC+3). "
    "Календарь включает подписки, например дежурства; mine показывает, что календарь принадлежит вам. "
    "Ссылка собрана как opendoc.html?guid=<документ>, как у задач; у событий без документа её нет."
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


class SabyCodeRequired(SabyAuthError):
    """Saby asked for an SMS code. The message tells the client to ask the user."""

    def __init__(self, phone: str | None, *, sent: bool, detail: str | None = None) -> None:
        where = phone.strip() if isinstance(phone, str) and phone.strip() else "the phone on the Saby account"
        if sent:
            lead = (
                "Saby requires an SMS confirmation code before this call can run. "
                f"A code was requested for {where}. Ask the user for those digits, then call "
                "confirm_auth_code. Do not invent a code. To send the SMS again, call send_auth_code."
            )
        else:
            lead = (
                "Saby requires an SMS confirmation code before this call can run. "
                f"The code goes to {where}, and the last attempt to send it did not succeed. "
                "Call send_auth_code, ask the user for the digits, then call confirm_auth_code."
            )
        extra = f" {detail.strip()}" if isinstance(detail, str) and detail.strip() else ""
        super().__init__(lead + extra)
        self.phone = phone
        self.sent = sent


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


def mask_phone(value: str) -> str:
    """Keep Saby's own mask. Digits with no star get all but the last two hidden."""

    text = value.strip()
    if "*" in text or "•" in text:
        return text
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) < 4:
        return text
    hidden = "*" * (len(digits) - 2) + digits[-2:]
    return hidden


def normalize_sms_code(code: str) -> str:
    if not isinstance(code, str):
        raise ValueError("code must be the digits from the SMS.")
    digits = "".join(ch for ch in code if ch.isdigit())
    leftover = [ch for ch in code if not ch.isdigit() and not ch.isspace() and ch not in "-"]
    if leftover or not digits or len(digits) > 12:
        raise ValueError("code must be the digits from the SMS.")
    return digits


def _as_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _plain_bytes(data: bytes) -> bytes:
    return data


def dpapi_protect(data: bytes) -> bytes:
    """CryptProtectData for the current Windows user. No machine scope, no prompt."""

    return _dpapi(data, encrypt=True)


def dpapi_unprotect(data: bytes) -> bytes:
    return _dpapi(data, encrypt=False)


def _dpapi(data: bytes, *, encrypt: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    func = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    # Unprotect's second argument is an optional out-description pointer, not a string.
    second = wintypes.LPCWSTR if encrypt else ctypes.c_void_p
    func.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        second,
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    func.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buffer = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    ok = func(
        ctypes.byref(blob_in),
        "saby-tasks-mcp session" if encrypt else None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        err = ctypes.get_last_error()
        action = "protect" if encrypt else "unprotect"
        raise OSError(err, f"DPAPI {action} failed (winerror {err})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


@dataclass
class PendingAuth:
    identifier: str
    session_id: str
    phone: str | None
    message: str | None
    code_sent: bool = False


class SessionStore:
    """Session id on disk. Windows uses DPAPI; other systems use mode 0600."""

    def __init__(
        self,
        path: Path,
        *,
        protect: Callable[[bytes], bytes] | None = None,
        unprotect: Callable[[bytes], bytes] | None = None,
    ) -> None:
        self.path = Path(path)
        if (protect is None) != (unprotect is None):
            raise ValueError("protect and unprotect are set together.")
        if protect is not None and unprotect is not None:
            self._protect = protect
            self._unprotect = unprotect
            self._prefix = DPAPI_SESSION_PREFIX
        elif sys.platform == "win32":
            self._protect = dpapi_protect
            self._unprotect = dpapi_unprotect
            self._prefix = DPAPI_SESSION_PREFIX
        else:
            self._protect = _plain_bytes
            self._unprotect = _plain_bytes
            self._prefix = PLAIN_SESSION_PREFIX

    def load(self) -> str | None:
        if not self.path.is_file():
            return None
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            raise SabyAuthError(f"Could not read the session file {self.path}.") from exc
        if raw.startswith(DPAPI_SESSION_PREFIX):
            blob = raw[len(DPAPI_SESSION_PREFIX) :]
            if sys.platform != "win32" and self._prefix != DPAPI_SESSION_PREFIX:
                raise SabyAuthError(
                    f"The session file {self.path} is protected with Windows DPAPI. "
                    "This process cannot read it."
                )
            try:
                data = self._unprotect(blob)
            except OSError as exc:
                raise SabyAuthError(f"Could not decrypt the session file {self.path}.") from exc
        elif raw.startswith(PLAIN_SESSION_PREFIX):
            data = raw[len(PLAIN_SESSION_PREFIX) :]
        else:
            return None
        try:
            text = data.decode("utf-8").strip()
        except UnicodeDecodeError:
            return None
        if not text or any(ch in text for ch in "\r\n\x00") or len(text) > 4096:
            return None
        return text

    def save(self, session_id: str) -> None:
        text = session_id.strip()
        if not text or any(ch in text for ch in "\r\n\x00") or len(text) > 4096:
            raise SabyApiError("Refused to store a session id with this shape.")
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix" and parent.name == "saby-tasks-mcp":
            os.chmod(parent, 0o700)
        payload = self._prefix + self._protect(text.encode("utf-8"))
        fd, tmp_name = tempfile.mkstemp(prefix=".session-", dir=parent)
        try:
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("session file write returned no bytes")
                view = view[written:]
            os.fsync(fd)
        except Exception:
            os.close(fd)
            os.unlink(tmp_name)
            raise
        os.close(fd)
        os.chmod(tmp_name, 0o600)
        try:
            os.replace(tmp_name, self.path)
        except Exception:
            os.unlink(tmp_name)
            raise
        os.chmod(self.path, 0o600)
        if os.name == "posix" and self.path.stat().st_mode & 0o077:
            self.path.unlink()
            raise SabyApiError(
                f"Refused to keep {self.path} because permissions were wider than the owner."
            )

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return


def default_session_path(
    env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
    home: Path | None = None,
) -> Path:
    current = os.environ if env is None else env
    system = sys.platform if platform is None else platform
    root = Path.home() if home is None else home
    if system == "win32":
        base = (current.get("LOCALAPPDATA") or current.get("APPDATA") or "").strip()
        directory = Path(base) if base else root / "AppData" / "Local"
        return directory / "saby-tasks-mcp" / "session"
    if system == "darwin":
        return root / "Library" / "Application Support" / "saby-tasks-mcp" / "session"
    xdg = (current.get("XDG_DATA_HOME") or "").strip()
    directory = Path(xdg).expanduser() if xdg else root / ".local" / "share"
    return directory / "saby-tasks-mcp" / "session"


def session_file_from_env(env: Mapping[str, str] | None = None) -> Path:
    current = os.environ if env is None else env
    raw = (current.get("SABY_SESSION_FILE") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return default_session_path(current)


def load_dotenv(path: Path, env: MutableMapping[str, str]) -> None:
    """Fill empty keys from a .env file. Existing non-empty values stay."""

    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not all(ch.isalnum() or ch == "_" for ch in key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if env.get(key):
            continue
        env[key] = value


def dotenv_candidates(
    env: Mapping[str, str] | None = None,
    *,
    cwd: Path | None = None,
) -> list[Path]:
    current = os.environ if env is None else env
    here = Path.cwd() if cwd is None else cwd
    found: list[Path] = []
    explicit = (current.get("SABY_ENV_FILE") or "").strip()
    if explicit:
        found.append(Path(explicit).expanduser())
    found.append(here / ".env")
    found.append(Path(__file__).resolve().parent / ".env")
    unique: list[Path] = []
    seen: set[str] = set()
    for path in found:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def apply_dotenv(paths: list[Path], env: MutableMapping[str, str]) -> None:
    for path in paths:
        load_dotenv(path, env)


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

    @property
    def internal_url(self) -> str:
        return f"{self.base_url}/service/"

    @property
    def message_url(self) -> str:
        return f"{self.base_url}/msg/service/"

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


def collect_formats(node: Any, formats: dict[Any, Any] | None = None) -> dict[Any, Any]:
    """Saby sends a record schema once and later records point to it by `f`. Gather them in order."""

    if formats is None:
        formats = {}
    if isinstance(node, dict):
        schema = node.get("s")
        if "d" in node and "f" in node and isinstance(schema, list) and node["f"] not in formats:
            formats[node["f"]] = schema
        for value in node.values():
            collect_formats(value, formats)
    elif isinstance(node, list):
        for value in node:
            collect_formats(value, formats)
    return formats


def decode_record(value: Any, formats: Mapping[Any, Any]) -> Any:
    """Turn a Saby record ({"d": [...], "s": [...]}) into a dict. Anything else is returned as it is."""

    if not isinstance(value, dict) or not isinstance(value.get("d"), list):
        return value
    schema = value.get("s")
    if not isinstance(schema, list):
        schema = formats.get(value.get("f"))
    if not isinstance(schema, list):
        return value
    out: dict[str, Any] = {}
    for spec, item in zip(schema, value["d"]):
        if isinstance(spec, dict) and isinstance(spec.get("n"), str):
            out[spec["n"]] = decode_record(item, formats)
    return out


def recordset_rows(result: Any) -> tuple[list[str], list[list[Any]], Any]:
    """Return (column names, rows, n) of an internal list result."""

    if not isinstance(result, dict) or not isinstance(result.get("s"), list) or not isinstance(result.get("d"), list):
        raise SabyApiError("Saby internal list result has no rows and columns.")
    columns = [str(col.get("n")) for col in result["s"] if isinstance(col, dict)]
    rows = [row for row in result["d"] if isinstance(row, list)]
    return columns, rows, result.get("n")


def has_more_rows(flag: Any) -> bool:
    if isinstance(flag, dict):
        return bool(flag.get("after"))
    return flag is True


def parse_short_date(value: Any) -> str | None:
    """dd.MM.yy or dd.MM.yyyy to YYYY-MM-DD. Anything else gives None."""

    if not isinstance(value, str):
        return None
    for pattern in ("%d.%m.%y", "%d.%m.%Y"):
        try:
            return datetime.strptime(value.strip(), pattern).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def milestone_of(fields: Any) -> dict[str, Any] | None:
    if not isinstance(fields, dict):
        return None
    raw = fields.get("ВехаДокумента")
    if not isinstance(raw, dict):
        return None
    name = text_or_none(raw.get("name"))
    if not name:
        return None
    term = text_or_none(raw.get("term"))
    return {"name": name, "date": parse_short_date(term) or term, "count": raw.get("count")}


def first_line(value: Any, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    for line in value.splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return None


def person_name(value: Any) -> str | None:
    if isinstance(value, dict):
        return text_or_none(value.get("ФИО"))
    return None


def task_row_view(
    row: Mapping[str, Any],
    formats: Mapping[Any, Any],
    *,
    with_description: bool = False,
    with_last_comment: bool = False,
) -> dict[str, Any] | None:
    """One row of «Задача.Список» as a compact task."""

    doc_id = row.get("@Документ")
    if isinstance(doc_id, bool) or not isinstance(doc_id, int) or doc_id <= 0 or row.get("Удален") is True:
        return None
    fields = row.get("РП.ПоляДляРендера")
    if not isinstance(fields, dict):
        fields = {}
    record = decode_record(row.get("РП.Документ"), formats)
    state = record.get("Состояние") if isinstance(record, dict) else None
    processing = state.get("Обработка") if isinstance(state, dict) else None
    stage = processing.get("АктивныйЭтап") if isinstance(processing, dict) else None
    marks = record.get("Пометки") if isinstance(record, dict) else None
    term = fields.get("Срок") if isinstance(fields.get("Срок"), dict) else {}
    deadline_raw = text_or_none(row.get("ДокументРасширение.Срок")) or text_or_none(term.get("Дата"))
    description = fields.get("Description")
    view: dict[str, Any] = {
        "id": str(doc_id),
        "number": text_or_none(row.get("Номер")),
        "title": first_line(description) or text_or_none(row.get("ДокументРасширение.Название")),
        "created": text_or_none(row.get("Дата")),
        "deadline": deadline_raw[:10] if deadline_raw else None,
        "overdue": term.get("Просрочено") if isinstance(term.get("Просрочено"), bool) else None,
        "person": text_or_none(row.get("Лицо.Название")),
        "workflow": text_or_none(fields.get("НазваниеРегламента")),
        "stage": text_or_none(stage.get("Название")) if isinstance(stage, dict) else None,
        "stage_since": text_or_none(stage.get("Начало")) if isinstance(stage, dict) else None,
        "responsible": person_name(processing.get("Ответственный")) if isinstance(processing, dict) else None,
        "state_code": processing.get("СостояниеКраткое") if isinstance(processing, dict) else None,
        "important": marks.get("Важный") if isinstance(marks, dict) and isinstance(marks.get("Важный"), bool) else None,
        "milestone": milestone_of(fields),
        "folder": text_or_none(row.get("ПапкаДокументов.Название")),
        "subtasks": row.get("ЧислоПодзадач") if isinstance(row.get("ЧислоПодзадач"), int) else 0,
        "attachments": row.get("КоличествоВложений") if isinstance(row.get("КоличествоВложений"), int) else 0,
    }
    if with_description:
        view["description"] = text_or_none(description[:600] if isinstance(description, str) else None)
    if with_last_comment:
        view["last_comment"] = last_comment_of(fields, text_or_none(row.get("Лицо.Название")))
    return view


def _field(type_name: Any, name: str) -> dict[str, Any]:
    return {"t": type_name, "n": name}


_STR_ARRAY = {"n": "Массив", "t": "Строка"}


def task_list_params(limit: int, cursor: str | None) -> dict[str, Any]:
    """Parameters of «Задача.Список» as the web page «Задачи/На мне» sends them, flat list.

    Paging: Навигация.Position is a record {Начало: "<Начало of the last row>"} (type «Дата и время»)
    with its own format id f=1. Reusing f=0 makes Saby read it as the navigation schema and fail.
    Direction stays "forward"; the list is sorted by Начало, newest first.
    """

    flt_fields: list[tuple[Any, str, Any]] = [
        ("Логическое", "adaptive_list", False),
        ("Логическое", "iterative_list", True),
        ("Логическое", "new_navigation", True),
        ("Логическое", "position_on_today", True),
        ("Логическое", "translit_search", False),
        ("Логическое", "ВключитьСписокИсполнителей", True),
        (_STR_ARRAY, "ИдРегламента", []),
        ("Строка", "ОтветственныйИлиОтправитель", None),
        ("Строка", "ПапкаДокументов", "-1,ПапкаДокументов"),
        ("Логическое", "ПлоскийСписок", True),
        (_STR_ARRAY, "Проект", []),
        ("Логическое", "ПростыеВД", True),
        ("Логическое", "РассчитатьФото", True),
        ("Строка", "ТипСписка", "НаМне"),
        ("Строка", "ФильтрАвторИлиОтветственный", None),
        (_STR_ARRAY, "ФильтрЗонаОтветственности", []),
        ("Строка", "ФильтрИдЭтапа", None),
        ("Строка", "ФильтрЛицо1", None),
        ("Логическое", "ФильтрНепрочитанные", False),
        ("Строка", "ФильтрОтправитель", None),
        (_STR_ARRAY, "ФильтрПериод", []),
        (_STR_ARRAY, "ФильтрПоВехе", []),
        (_STR_ARRAY, "ФильтрПометкиВкл", []),
        (_STR_ARRAY, "ФильтрПометкиИскл", []),
        (_STR_ARRAY, "ФильтрПриоритет", []),
        ("Строка", "ФильтрПросроченные", None),
        ("Строка", "ФильтрПросроченныеПериод", None),
        ("Строка", "ФильтрСрокДата", None),
    ]
    position: Any = None
    if cursor:
        position = {
            "d": [cursor],
            "s": [_field("Дата и время", "Начало")],
            "_type": "record",
            "f": 1,
        }
    return {
        "Фильтр": {
            "d": [value for _t, _n, value in flt_fields],
            "s": [_field(t, n) for t, n, _v in flt_fields],
            "_type": "record",
            "f": 0,
        },
        "Сортировка": None,
        "Навигация": {
            "d": ["forward", True, limit, position],
            "s": [
                _field("Строка", "Direction"),
                _field("Логическое", "HasMore"),
                _field("Число целое", "Limit"),
                _field("Запись" if position else "Строка", "Position"),
            ],
            "_type": "record",
            "f": 0,
        },
        "ДопПоля": [],
    }


def next_task_cursor(rows: list[Mapping[str, Any]]) -> str | None:
    """Cursor for the next page: the Начало of the last row.

    Rows are newest first and the position is exclusive. If the last rows share one Начало,
    step back to the row before that run, so the whole run is read again (duplicates are dropped by id).
    """

    stamps = [row.get("Начало") for row in rows if isinstance(row.get("Начало"), str)]
    if not stamps:
        return None
    last = stamps[-1]
    for stamp in reversed(stamps):
        if stamp != last:
            return stamp
    return last


def milestone_list_params(date_from: str, date_to: str, folder: int) -> dict[str, Any]:
    flt_fields: list[tuple[Any, str, Any]] = [
        ("Логическое", "iterative_list", True),
        ("Логическое", "new_navigation", True),
        ("Логическое", "position_on_today", False),
        ("Логическое", "translit_search", True),
        ("Строка", "ВидДерева", "Только листья"),
        ("Число целое", "Раздел", folder),
        ("Строка", "ФильтрДатаКнц", date_to),
        ("Строка", "ФильтрДатаНач", date_from),
        (_STR_ARRAY, "ФильтрОтветственный", []),
        ("Строка", "ФильтрСостояниеВехи", "0,1,2,3,4,5"),
    ]
    return {
        "Фильтр": {
            "d": [value for _t, _n, value in flt_fields],
            "s": [_field(t, n) for t, n, _v in flt_fields],
            "_type": "record",
            "f": 0,
        },
        "Сортировка": {
            "d": [[False, "Дата", True]],
            "s": [_field("Логическое", "l"), _field("Строка", "n"), _field("Логическое", "o")],
            "_type": "recordset",
            "f": 0,
        },
        "Навигация": {
            "d": [
                "bothways",
                True,
                MILESTONE_LIMIT,
                {
                    "d": [f"{date_from} 00:00:00+03"],
                    "s": [_field("Дата и время", "Веха.Дата")],
                    "_type": "record",
                    "f": 1,
                },
            ],
            "s": [
                _field("Строка", "Direction"),
                _field("Логическое", "HasMore"),
                _field("Число целое", "Limit"),
                _field("Запись", "Position"),
            ],
            "_type": "record",
            "f": 0,
        },
        "ДопПоля": [],
    }


def parse_iso_day(value: str, label: str) -> date:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        raise ValueError(f"{label} must be a date as YYYY-MM-DD.") from None


_MOMENT = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:([+-]\d{2})(?::?(\d{2}))?)?$"
)


def iso_moment(value: Any) -> str | None:
    """«2026-12-07 11:54:57.734+03» or «2026-12-07T09:51:43» to «2026-12-07T11:54:57+03:00».

    A value without an offset is on the Saby clock (Moscow, UTC+3).
    """

    if not isinstance(value, str):
        return None
    match = _MOMENT.match(value.strip())
    if not match:
        return None
    day, clock, hours, minutes = match.groups()
    return f"{day}T{clock}{hours or '+03'}:{minutes or '00'}"


def clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 1)].rstrip() + "…"


def _collect_rich_text(node: Any, parts: list[str]) -> None:
    if isinstance(node, str):
        parts.append(node)
        return
    if not isinstance(node, list):
        return
    tag = node[0] if node and isinstance(node[0], str) else None
    for child in node[1:] if tag is not None else node:
        if isinstance(child, dict):
            continue
        _collect_rich_text(child, parts)
    if tag == "p":
        parts.append(" ")


def rich_text_plain(value: Any) -> str | None:
    """Plain text of a Saby rich-text value, JSON like [["p", {...}, "text"]], or of a plain string."""

    if isinstance(value, str):
        text = value.strip()
        if not text.startswith("[["):
            return " ".join(text.split()) or None
        try:
            value = json.loads(text)
        except ValueError:
            return " ".join(text.split()) or None
    parts: list[str] = []
    _collect_rich_text(value, parts)
    return " ".join("".join(parts).split()) or None


def last_comment_of(fields: Mapping[str, Any], author: str | None) -> dict[str, Any] | None:
    """The newest comment line of a task row (ПредыдущееСостояние) as the web list shows it.

    The row carries only the time, a state code and the text. `author` is the row person, the name
    the web page shows next to this text; Saby does not return the author of the text separately.
    """

    state = fields.get("ПредыдущееСостояние")
    if not isinstance(state, dict):
        return None
    text = clip(rich_text_plain(state.get("Текст")), COMMENT_SNIPPET_CHARS)
    at = iso_moment(state.get("Дата"))
    if text is None and at is None:
        return None
    code = state.get("Состояние")
    return {
        "at": at,
        "author": author,
        "text": text,
        "state_code": code if isinstance(code, int) and not isinstance(code, bool) else None,
    }


def check_range(value: int, low: int, high: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low or value > high:
        raise ValueError(f"{label} must be an integer from {low} to {high}.")
    return value


_NONE_ID = "00000000-0000-0000-0000-000000000000"


def dialog_list_params(reestr: int, limit: int, cursor: Any) -> dict[str, Any]:
    """Parameters of «MessageDialogs.List» as the web page «Контакты/Диалоги» sends them.

    Paging: Навигация.Position is a record {cursor: <cursor of the last row>} with its own format
    id f=1, the same shape as the task list. The list is sorted by the time of the last message,
    newest first.
    """

    flt_fields: list[tuple[Any, str, Any]] = [
        ({"n": "Массив", "t": "Число целое"}, "BindingChannels", [0]),
        ("Логическое", "GetDefaultResponse", True),
        ("Число целое", "beforeLimit", 0),
        ("Логическое", "excludeThemeByMarkTags", False),
        ("Логическое", "excludeThemeExternal", True),
        ("Строка", "fromChanel", None),
        ("Строка", "fromContact", None),
        ("Строка", "fromDate", None),
        ("Логическое", "fromDialogs", True),
        ("Строка", "fromFolder", _NONE_ID),
        ("Строка", "fromTags", None),
        ("Строка", "fromTagsWithFolders", None),
        ("Логическое", "getNextPosition", True),
        ("Логическое", "groupExtMessages", True),
        ("Логическое", "isSubFolders", True),
        ("Логическое", "objectToViewModel", True),
        ("Число целое", "period", 1),
        ("Число целое", "reestr", reestr),
        ("Строка", "search", None),
        ("Строка", "searchChannels", None),
        ("Логическое", "searchParamsAllMessages", False),
        ("Логическое", "searchParamsAnyWord", False),
        ("Логическое", "searchParamsExact", False),
        ("Логическое", "searchParamsInBody", True),
        ("Логическое", "searchParamsInHead", True),
        ("Логическое", "searchParamsWithDeleted", False),
        ("Строка", "searchPersons", None),
        ("Логическое", "textToViewModel", True),
        ("Логическое", "themeExternalOnly", False),
        ("Логическое", "themesWithThread", False),
        ("Логическое", "themesWithTopic", False),
        ("Строка", "toDate", None),
        ("Логическое", "unescapeDocumentName", True),
    ]
    position: Any = None
    if cursor:
        position = {
            "d": [cursor],
            "s": [_field("JSON-объект", "cursor")],
            "_type": "record",
            "f": 1,
        }
    return {
        "Фильтр": {
            "d": [value for _t, _n, value in flt_fields],
            "s": [_field(t, n) for t, n, _v in flt_fields],
            "_type": "record",
            "f": 0,
        },
        "Сортировка": None,
        "Навигация": {
            "d": ["forward", True, limit, position],
            "s": [
                _field("Строка", "Direction"),
                _field("Логическое", "HasMore"),
                _field("Число целое", "Limit"),
                _field("Запись" if position else "Строка", "Position"),
            ],
            "_type": "record",
            "f": 0,
        },
        "ДопПоля": [],
    }


def next_dialog_cursor(result: Mapping[str, Any], rows: list[Mapping[str, Any]]) -> Any:
    """The `nextPosition` Saby returns in the meta record, or else the cursor of the last row."""

    meta = result.get("m")
    if isinstance(meta, dict) and isinstance(meta.get("d"), list) and meta["d"]:
        first = meta["d"][0]
        if isinstance(first, list) and first and isinstance(first[0], dict):
            return first[0]
    for row in reversed(rows):
        cursor = row.get("cursor")
        if isinstance(cursor, dict) and cursor:
            return cursor
    return None


def dialog_total_unread(result: Mapping[str, Any]) -> int | None:
    meta = result.get("r")
    if not isinstance(meta, dict) or not isinstance(meta.get("s"), list) or not isinstance(meta.get("d"), list):
        return None
    names = [str(col.get("n")) for col in meta["s"] if isinstance(col, dict)]
    if "total_unread" not in names or len(meta["d"]) <= names.index("total_unread"):
        return None
    value = meta["d"][names.index("total_unread")]
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def dialog_view(row: Mapping[str, Any], *, base_url: str, snippet_chars: int) -> dict[str, Any] | None:
    """One row of «MessageDialogs.List» as a compact dialog."""

    theme = text_or_none(row.get("theme"))
    if theme is None:
        return None
    names = [name.strip() for name in as_list(row.get("themeParticipantsNames")) if isinstance(name, str) and name.strip()]
    count = row.get("themeParticipantsCount")
    unread = row.get("themeUnreadCount")
    files = row.get("messageFiles")
    file_count = len(files["d"]) if isinstance(files, dict) and isinstance(files.get("d"), list) else 0
    document: dict[str, Any] | None = None
    doc_name = text_or_none(row.get("documentName"))
    link = text_or_none(row.get("documentLink"))
    if doc_name or link:
        doc_id = row.get("documentId")
        document = {
            "id": str(doc_id) if isinstance(doc_id, int) and not isinstance(doc_id, bool) else None,
            "name": clip(doc_name, 200),
            "url": (base_url + link) if link and link.startswith("/") else link,
        }
    text = clip(rich_text_plain(row.get("messageText")), snippet_chars)
    return {
        "id": theme,
        "type": text_or_none(row.get("themeType")),
        "title": clip(text_or_none(row.get("themeTitle")), 200),
        "unread": unread if isinstance(unread, int) and not isinstance(unread, bool) else 0,
        "updated": iso_moment(row.get("themeDatetime")),
        "participants": {
            "count": count if isinstance(count, int) and not isinstance(count, bool) else len(names),
            "names": names[:6],
        },
        "last_message": {
            "at": iso_moment(row.get("messageDatetime")),
            "author": text_or_none(row.get("messagePersonName")),
            "outgoing": row.get("messageIsOutgoing") is True,
            "text": text,
            "files": file_count,
        },
        "important": row.get("isImportant") is True,
        "document": document,
    }


def saby_day_key(day: date) -> int:
    return day.year * 10000 + day.month * 100 + day.day


def calendar_list_params(first_day: date, days: int) -> dict[str, Any]:
    """Parameters of «EventAggregator.EventListDayDynamic» as the web page «Календарь» sends them.

    The page window is a record {limit, position, direction}: `limit` days from `position`
    (a day as the number YYYYMMDD) going `forward`. ShiftMinutes is the clock of the answer.
    """

    return {
        "Фильтр": {
            "d": [
                CALENDAR_SHIFT_MINUTES,
                False,
                {
                    "d": [days, saby_day_key(first_day), "forward"],
                    "s": [_field("Число целое", "limit"), _field("Число целое", "position"), _field("Строка", "direction")],
                    "_type": "record",
                    "f": 1,
                },
                False,
                None,
            ],
            "s": [
                _field("Число целое", "ShiftMinutes"),
                _field("Логическое", "calendar_new_load"),
                _field("Запись", "dynamicColumnsData"),
                _field("Логическое", "excludeHolidays"),
                _field("Строка", "person"),
            ],
            "_type": "record",
            "f": 0,
        },
        "Сортировка": None,
        "Навигация": {
            "d": [False, 1, -1],
            "s": [_field("Логическое", "ЕстьЕще"), _field("Число целое", "РазмерСтраницы"), _field("Число целое", "Страница")],
            "_type": "record",
            "f": 0,
        },
        "ДопПоля": [],
    }


def decode_rows(value: Any, formats: Mapping[Any, Any]) -> list[dict[str, Any]]:
    """Rows of a nested Saby recordset as dicts. A later recordset may name its schema only by `f`."""

    if not isinstance(value, dict) or not isinstance(value.get("d"), list):
        return []
    schema = value.get("s")
    if not isinstance(schema, list):
        schema = formats.get(value.get("f"))
    if not isinstance(schema, list):
        return []
    names = [str(col.get("n")) for col in schema if isinstance(col, dict)]
    return [dict(zip(names, row)) for row in value["d"] if isinstance(row, list)]


def calendar_events(result: Any) -> tuple[list[str], list[tuple[str, bool, dict[str, Any]]]]:
    """Days and (day, all_day, event fields) of an «EventListDayDynamic» answer."""

    if not isinstance(result, dict) or not isinstance(result.get("d"), list) or not isinstance(result.get("s"), list):
        raise SabyApiError("Saby calendar result has no rows and columns.")
    formats = collect_formats(result)
    days: list[str] = []
    events: list[tuple[str, bool, dict[str, Any]]] = []
    for grid_row in decode_rows(result, formats):
        for day_row in decode_rows(grid_row.get("dynamicColumnsData"), formats):
            key = day_row.get("key")
            if isinstance(key, bool) or not isinstance(key, int):
                continue
            day_text = f"{key // 10000:04d}-{key // 100 % 100:02d}-{key % 100:02d}"
            days.append(day_text)
            for name, all_day in (("hourEvents", False), ("dayEvents", True)):
                for event in decode_rows(day_row.get(name), formats):
                    events.append((day_text, all_day, event))
    return days, events


def event_view(fields: Mapping[str, Any], day: str, all_day: bool, *, base_url: str) -> dict[str, Any]:
    """One calendar event as a compact record."""

    title = first_line(fields.get("ТекстБезРегламента"))
    for key in ("description_line_1", "description_line_2", "description_line_3", "description_line_4"):
        title = title or first_line(fields.get(key))
    title = title or text_or_none(fields.get("НазваниеКалендаря"))
    data = fields.get("DataObject") if isinstance(fields.get("DataObject"), dict) else {}
    info = [item for item in as_list(data.get("ParticipantsInfo")) if isinstance(item, dict)]
    names = [name for name in (text_or_none(item.get("FullName")) for item in info) if name]
    count = data.get("ParticipantCount")
    add_info = fields.get("AddInfo") if isinstance(fields.get("AddInfo"), dict) else {}
    guid = text_or_none(fields.get("Документ.ИдентификаторДокумента")) or text_or_none(fields.get("ИдентификаторДокумента"))
    return {
        "id": text_or_none(fields.get("event_uuid")) or text_or_none(fields.get("ExtId")),
        "day": day,
        "title": clip(title, 200),
        "start": iso_moment(fields.get("ДатаНачала")),
        "end": iso_moment(fields.get("ДатаОкончания")),
        "all_day": all_day or fields.get("is_full_day") is True,
        "type": text_or_none(fields.get("ТипДокумента.Название")) or text_or_none(fields.get("ТипСобытия")),
        "calendar": text_or_none(fields.get("НазваниеКалендаря")),
        "mine": add_info.get("auth_person_is_calendar_owner") is True,
        "organizer": text_or_none(fields.get("Автор.Название")),
        "is_organizer": fields.get("IsAuthor") is True,
        "participants": {
            "count": count if isinstance(count, int) and not isinstance(count, bool) else len(names),
            "names": names[:10],
        },
        "url": f"{base_url}/opendoc.html?guid={guid}&client=3" if guid else None,
    }


class SabyClient:
    def __init__(
        self,
        config: SabyConfig,
        transport: Transport | None = None,
        session_store: SessionStore | None = None,
    ) -> None:
        self.config = config
        self.transport = transport or UrllibTransport()
        self.session_id: str | None = None
        self.pending: PendingAuth | None = None
        self._store = session_store
        self._ids = 0
        self._lock = threading.Lock()
        if session_store is not None:
            loaded = session_store.load()
            if loaded:
                self.session_id = loaded

    def auth_status(self) -> dict[str, Any]:
        """Local view only. This does not call Saby and does not send an SMS."""

        with self._lock:
            if self.session_id:
                return {"logged_in": True, "code_required": False, "phone": None, "code_sent": False}
            if self.pending is not None:
                return {
                    "logged_in": False,
                    "code_required": True,
                    "phone": self.pending.phone,
                    "message": self.pending.message,
                    "code_sent": self.pending.code_sent,
                }
            return {"logged_in": False, "code_required": False, "phone": None, "code_sent": False}

    def send_auth_code(self) -> dict[str, Any]:
        with self._lock:
            if self.pending is None:
                try:
                    self._login(send_code=True)
                except SabyCodeRequired:
                    if self.pending is not None and self.pending.code_sent:
                        return self._pending_view()
                    raise
                return {
                    "ok": True,
                    "logged_in": True,
                    "code_required": False,
                    "phone": None,
                    "sent": False,
                }
            self._resend()
            return self._pending_view()

    def confirm_auth_code(self, code: str) -> dict[str, Any]:
        digits = normalize_sms_code(code)
        with self._lock:
            if self.pending is None:
                if self.session_id:
                    return {"ok": True, "logged_in": True, "code_required": False}
                raise SabyAuthError(
                    "No SMS confirmation is waiting. Call send_auth_code, ask the user for the code, "
                    "then call confirm_auth_code."
                )
            status, payload = self._post(
                CONFIRM_CODE_METHOD,
                {"Идентификатор": self.pending.identifier, "Код": digits},
                session_id=self.pending.session_id,
            )
            try:
                result = self._result_or_raise(status, payload)
            except SabyError as exc:
                text = self._scrub(str(exc), extra=(digits,))
                raise SabyAuthError(
                    "Saby rejected the confirmation code. Ask the user for the digits from the latest SMS, "
                    "or call send_auth_code to send a new one. " + text
                ) from exc
            if isinstance(result, str) and result.strip():
                chosen = result.strip()
            else:
                chosen = self.pending.session_id
            self._adopt_session(chosen)
            return {"ok": True, "logged_in": True, "code_required": False}

    def call(self, method: str, params: dict[str, Any]) -> Any:
        with self._lock:
            return self._call_locked(method, params, retried=False)

    def list_my_tasks(
        self,
        status: str | None = None,
        limit: int = 20,
        milestone: str | None = None,
        include_all: bool = True,
        with_description: bool = False,
        folder: str | None = None,
        with_last_comment: bool = False,
        commented_since: str | None = None,
    ) -> dict[str, Any]:
        """All tasks «На мне» with their milestone, from the internal «Задача.Список».

        With include_all (default) every page is read and `limit` is ignored. With include_all
        False the first `limit` matching tasks (1..50) are returned. If the internal call fails
        for a reason other than login, the public СБИС.СписокЗадач list is used instead; that
        list has no milestone, and the result says so.
        """

        if not include_all:
            check_limit(limit)
        wanted_status = status.strip().casefold() if isinstance(status, str) and status.strip() else None
        wanted_milestone = milestone.strip().casefold() if isinstance(milestone, str) and milestone.strip() else None
        wanted_folder = folder.strip().casefold() if isinstance(folder, str) and folder.strip() else None
        since_day = parse_since(commented_since).isoformat() if isinstance(commented_since, str) and commented_since.strip() else None
        show_comment = with_last_comment or since_day is not None
        try:
            fetched, pages, complete = self._fetch_task_rows(
                with_description=with_description, with_last_comment=show_comment
            )
        except SabyAuthError:
            raise
        except SabyApiError as exc:
            fallback = self.list_my_tasks_legacy(
                status=status, limit=None if include_all else limit
            )
            fallback["api"] = dict(fallback["api"], fallback_reason=self._scrub(str(exc))[:300])
            fallback["milestones_available"] = False
            return fallback
        tasks: list[dict[str, Any]] = []
        for task in fetched:
            if wanted_status and wanted_status not in " ".join(
                str(task.get(key) or "") for key in ("stage", "workflow")
            ).casefold():
                continue
            mile = task.get("milestone")
            if wanted_milestone and not (mile and wanted_milestone in str(mile["name"]).casefold()):
                continue
            if wanted_folder and wanted_folder not in str(task.get("folder") or "").casefold():
                continue
            if since_day is not None:
                comment = task.get("last_comment")
                stamp = comment.get("at") if isinstance(comment, dict) else None
                if not stamp or stamp[:10] < since_day:
                    continue
            tasks.append(task)
        has_more = False
        if not include_all and len(tasks) > limit:
            tasks = tasks[:limit]
            has_more = True
        by_milestone: dict[str, dict[str, Any]] = {}
        for task in tasks:
            mile = task.get("milestone")
            if mile:
                entry = by_milestone.setdefault(
                    mile["name"], {"name": mile["name"], "date": mile["date"], "tasks": 0}
                )
                entry["tasks"] += 1
        with_milestone = sum(1 for task in tasks if task.get("milestone"))
        folders: dict[str, int] = {}
        for task in tasks:
            name = task.get("folder") or NO_FOLDER
            folders[name] = folders.get(name, 0) + 1
        return {
            "tasks": tasks,
            "count": len(tasks),
            "total_in_saby": len(fetched),
            "with_milestone": with_milestone,
            "without_milestone": len(tasks) - with_milestone,
            "milestones": sorted(by_milestone.values(), key=lambda item: (str(item["date"]), item["name"])),
            "folders": folders,
            "complete": complete,
            "has_more": has_more or not complete,
            "pages_read": pages,
            "milestones_available": True,
            "api": {"method": TASK_LIST_METHOD, "list_type": "НаМне", "page_size": TASK_PAGE_SIZE},
            "caveat": INTERNAL_CAVEAT,
        }

    def _fetch_task_rows(
        self, *, with_description: bool, with_last_comment: bool = False
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Read «Задача.Список» page by page until Saby says there is nothing more."""

        tasks: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor: str | None = None
        pages = 0
        for pages in range(1, MAX_TASK_PAGES + 1):
            result = self.call(TASK_LIST_METHOD, task_list_params(TASK_PAGE_SIZE, cursor))
            columns, raw_rows, more = recordset_rows(result)
            formats = collect_formats(result)
            rows = [dict(zip(columns, row)) for row in raw_rows]
            added = 0
            for row in rows:
                view = task_row_view(
                    row, formats, with_description=with_description, with_last_comment=with_last_comment
                )
                if view is None or view["id"] in seen:
                    continue
                seen.add(view["id"])
                tasks.append(view)
                added += 1
            if not has_more_rows(more):
                return tasks, pages, True
            next_cursor = next_task_cursor(rows)
            if not rows or not next_cursor or (next_cursor == cursor) or added == 0:
                return tasks, pages, False
            cursor = next_cursor
        return tasks, pages, False

    def list_milestones(
        self,
        date_from: str,
        date_to: str,
        name_contains: str | None = DEFAULT_MILESTONE_NAME,
        folder: int = -1,
    ) -> dict[str, Any]:
        """Milestones (вехи) with a date in [date_from, date_to], read by month from «Веха.СписокВех»."""

        start = parse_iso_day(date_from, "date_from")
        end = parse_iso_day(date_to, "date_to")
        if end < start:
            raise ValueError("date_to must not be before date_from.")
        if (end - start).days > 800:
            raise ValueError("The range is limited to about two years. Ask for a shorter period.")
        if isinstance(folder, bool) or not isinstance(folder, int):
            raise ValueError("folder must be an integer folder id, or -1 for all folders.")
        wanted = name_contains.strip().casefold() if isinstance(name_contains, str) and name_contains.strip() else None
        requests_made = 0
        truncated_days: list[str] = []

        def fetch(day_from: date, day_to: date) -> list[dict[str, Any]]:
            nonlocal requests_made
            requests_made += 1
            if requests_made > MAX_MILESTONE_REQUESTS:
                raise SabyApiError("Too many milestone requests for this range. Ask for a shorter period.")
            params = milestone_list_params(day_from.isoformat(), day_to.isoformat(), folder)
            result = self.call(MILESTONE_LIST_METHOD, params)
            columns, raw_rows, more = recordset_rows(result)
            if has_more_rows(more):
                if day_to > day_from:
                    middle = day_from + timedelta(days=(day_to - day_from).days // 2)
                    return fetch(day_from, middle) + fetch(middle + timedelta(days=1), day_to)
                truncated_days.append(day_from.isoformat())
            out: list[dict[str, Any]] = []
            for raw in raw_rows:
                row = dict(zip(columns, raw))
                doc_id = row.get("@Документ")
                if isinstance(doc_id, bool) or not isinstance(doc_id, int) or doc_id <= 0:
                    continue
                when = text_or_none(row.get("Веха.Дата"))
                out.append(
                    {
                        "id": str(doc_id),
                        "guid": text_or_none(row.get("ИдентификаторДокумента")),
                        "name": text_or_none(row.get("ДокументРасширение.Название")),
                        "date": when[:10] if when else None,
                        "state": row.get("Веха.Состояние"),
                        "task_count": row.get("Вх.КоличествоЗадач"),
                        "responsible": text_or_none(row.get("Сотрудник.Название")),
                    }
                )
            return out

        found: dict[str, dict[str, Any]] = {}
        day = start
        while day <= end:
            next_month = (day.replace(day=1) + timedelta(days=32)).replace(day=1)
            chunk_end = min(next_month - timedelta(days=1), end)
            for item in fetch(day, chunk_end):
                if item["id"] in found:
                    continue
                if not item["date"] or not (start.isoformat() <= item["date"] <= end.isoformat()):
                    continue
                if wanted and wanted not in str(item["name"] or "").casefold():
                    continue
                found[item["id"]] = item
            day = chunk_end + timedelta(days=1)
        milestones = sorted(found.values(), key=lambda item: (item["date"], item["name"] or ""))
        by_month: dict[str, int] = {}
        for item in milestones:
            by_month[item["date"][:7]] = by_month.get(item["date"][:7], 0) + 1
        return {
            "milestones": milestones,
            "count": len(milestones),
            "by_month": by_month,
            "complete": not truncated_days,
            "truncated_days": truncated_days,
            "requests": requests_made,
            "api": {"method": MILESTONE_LIST_METHOD, "folder": folder, "name_contains": name_contains},
        }

    def list_unread_dialogs(
        self,
        limit: int = 30,
        unread_only: bool = True,
        snippet_chars: int = DEFAULT_SNIPPET_CHARS,
    ) -> dict[str, Any]:
        """Dialogs and chats from «Контакты/Диалоги», newest first, unread ones by default.

        Read-only: «MessageDialogs.List» only lists. It does not mark anything as read. The page
        asks for 20 rows; further pages continue from the cursor Saby returns, up to `limit` rows.
        """

        limit = check_range(limit, 1, MAX_DIALOGS, "limit")
        snippet_chars = check_range(snippet_chars, 20, MAX_SNIPPET_CHARS, "snippet_chars")
        reestr = DIALOG_REESTR_UNREAD if unread_only else DIALOG_REESTR_ALL
        dialogs: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor: Any = None
        total_unread: int | None = None
        pages = 0
        complete = False
        has_more = False
        for pages in range(1, MAX_DIALOG_PAGES + 1):
            result = self.call(DIALOG_LIST_METHOD, dialog_list_params(reestr, DIALOG_PAGE_SIZE, cursor))
            columns, raw_rows, more = recordset_rows(result)
            rows = [dict(zip(columns, row)) for row in raw_rows]
            if total_unread is None:
                total_unread = dialog_total_unread(result)
            added = 0
            for row in rows:
                view = dialog_view(row, base_url=self.config.base_url, snippet_chars=snippet_chars)
                if view is None or view["id"] in seen:
                    continue
                if unread_only and view["unread"] < 1:
                    continue
                seen.add(view["id"])
                if len(dialogs) >= limit:
                    has_more = True
                    break
                dialogs.append(view)
                added += 1
            if has_more:
                break
            if not has_more_rows(more):
                complete = True
                break
            next_cursor = next_dialog_cursor(result, rows)
            if not rows or not next_cursor or next_cursor == cursor or added == 0:
                break
            cursor = next_cursor
        if not complete and not has_more:
            has_more = True
        return {
            "dialogs": dialogs,
            "count": len(dialogs),
            "unread_dialogs_total": total_unread,
            "unread_only": unread_only,
            "complete": complete,
            "has_more": has_more,
            "pages_read": pages,
            "api": {"method": DIALOG_LIST_METHOD, "service": "/msg/service/", "page_size": DIALOG_PAGE_SIZE},
            "caveat": DIALOGS_CAVEAT,
        }

    def list_calendar_events(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
        only_mine: bool = False,
    ) -> dict[str, Any]:
        """Calendar events of the signed-in user for one day or a range (up to 31 days), default today."""

        today = datetime.now(SABY_TZ).date()
        start = parse_iso_day(date_from, "date_from") if isinstance(date_from, str) and date_from.strip() else today
        end = parse_iso_day(date_to, "date_to") if isinstance(date_to, str) and date_to.strip() else start
        if end < start:
            raise ValueError("date_to must not be earlier than date_from.")
        total_days = (end - start).days + 1
        if total_days > MAX_CALENDAR_DAYS:
            raise ValueError(f"The range is at most {MAX_CALENDAR_DAYS} days.")
        events: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        returned_days: set[str] = set()
        calls = 0
        day = start
        while day <= end:
            span = min(CALENDAR_CHUNK_DAYS, (end - day).days + 1)
            result = self.call(CALENDAR_LIST_METHOD, calendar_list_params(day, span))
            calls += 1
            chunk_days, chunk_events = calendar_events(result)
            returned_days.update(chunk_days)
            for event_day, all_day, fields in chunk_events:
                view = event_view(fields, event_day, all_day, base_url=self.config.base_url)
                if only_mine and not view["mine"]:
                    continue
                key = (view["id"], view["day"], view["start"], view["title"])
                if key in seen:
                    continue
                seen.add(key)
                events.append(view)
            day += timedelta(days=span)
        events.sort(key=lambda item: (item["day"], not item["all_day"], item["start"] or "", item["title"] or ""))
        by_day: dict[str, int] = {}
        for item in events:
            by_day[item["day"]] = by_day.get(item["day"], 0) + 1
        return {
            "from": start.isoformat(),
            "to": end.isoformat(),
            "events": events,
            "count": len(events),
            "by_day": by_day,
            "only_mine": only_mine,
            "complete": len(returned_days) >= total_days,
            "api": {"method": CALENDAR_LIST_METHOD, "requests": calls, "days_per_request": CALENDAR_CHUNK_DAYS},
            "caveat": CALENDAR_CAVEAT,
        }

    def list_my_tasks_legacy(self, status: str | None = None, limit: int | None = 20) -> dict[str, Any]:
        """The public СБИС.СписокЗадач list. It has no milestone. `limit=None` reads every page we may."""

        kept_limit = check_limit(limit) if limit is not None else MAX_PAGES * PAGE_SIZE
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

    def _call_locked(self, method: str, params: dict[str, Any], *, retried: bool) -> Any:
        self._ensure_allowed(method)
        if method in AUTH_METHODS:
            raise SabyApiError(
                f"Refused method {method} on the task call path. "
                "SMS login goes through auth_status, send_auth_code, and confirm_auth_code."
            )
        if not self.session_id and self.pending is not None:
            raise self._code_required_error()
        if not self.session_id:
            self._login(send_code=True)
        status, payload = self._post(method, params, session_id=self.session_id)
        if self._take_challenge(status, payload):
            raise self._code_required_error()
        expired = self._session_expired(status, payload)
        if expired and not retried:
            self._drop_session()
            self._login(send_code=True)
            return self._call_locked(method, params, retried=True)
        if expired and retried:
            raise SabyAuthError(
                "Saby rejected the session and a new login did not help. "
                + self._error_text(payload)
            )
        return self._unwrap(status, payload, auth=False)

    def _login(self, *, send_code: bool) -> None:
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
        _status, payload = self._post(
            "СБИС.Аутентифицировать",
            {"Параметр": parameter},
            session_id=None,
        )
        challenge = self._challenge_from(payload)
        if challenge is not None:
            self.session_id = None
            self.pending = challenge
            if send_code:
                try:
                    self._resend()
                except SabyError as exc:
                    raise self._code_required_error(sent=False, detail=str(exc)) from exc
            raise self._code_required_error(sent=bool(self.pending and self.pending.code_sent))
        result = self._unwrap(_status, payload, auth=True)
        if not isinstance(result, str) or not result.strip():
            raise SabyAuthError(
                "Saby authentication did not return a session id string. "
                f"Result type: {type(result).__name__}."
            )
        self._adopt_session(result.strip())

    def _resend(self) -> None:
        pending = self.pending
        if pending is None:
            raise SabyAuthError("No SMS confirmation is waiting.")
        status, payload = self._post(
            SEND_CODE_METHOD,
            {"Идентификатор": pending.identifier},
            session_id=pending.session_id,
        )
        result = self._result_or_raise(status, payload)
        if not isinstance(result, str) or not result.strip():
            raise SabyApiError("Saby did not return a new confirmation id after sending the SMS code.")
        pending.identifier = result.strip()
        pending.code_sent = True

    def _post(
        self, method: str, params: dict[str, Any], *, session_id: str | None
    ) -> tuple[int, Any]:
        self._ensure_allowed(method)
        self._ids += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params, "id": self._ids}
        headers = {
            "Content-Type": "application/json-rpc;charset=utf-8",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if method in INTERNAL_METHODS:
            body = {"jsonrpc": "2.0", "protocol": INTERNAL_PROTOCOL, **{k: v for k, v in body.items() if k != "jsonrpc"}}
            headers["Content-Type"] = "application/json; charset=UTF-8"
        if session_id:
            headers["X-SBISSessionID"] = session_id
        if method in AUTH_METHODS:
            url = self.config.auth_url
        elif method == DIALOG_LIST_METHOD:
            url = self.config.message_url
        elif method in INTERNAL_METHODS:
            url = self.config.internal_url
        else:
            url = self.config.service_url
        try:
            return self.transport.post(url, body, headers)
        except SabyError:
            raise
        except Exception as exc:
            raise SabyApiError(f"Could not reach Saby: {exc}") from exc

    def _ensure_allowed(self, method: str) -> None:
        if method not in READ_ONLY_METHODS:
            allowed = ", ".join(sorted(READ_ONLY_METHODS))
            raise SabyApiError(f"Refused method {method}. This server only calls: {allowed}.")

    def _take_challenge(self, status: int, payload: Any) -> bool:
        """If a task response is actually an SMS challenge, remember it and send the code."""

        del status
        challenge = self._challenge_from(payload)
        if challenge is None:
            return False
        self._drop_session()
        self.pending = challenge
        try:
            self._resend()
        except SabyError as exc:
            raise self._code_required_error(sent=False, detail=str(exc)) from exc
        return True

    def _challenge_from(self, payload: Any) -> PendingAuth | None:
        if not isinstance(payload, dict) or not isinstance(payload.get("error"), dict):
            return None
        error = payload["error"]
        data = _as_dict(error.get("data")) or {}
        info = _as_dict(data.get("addinfo"))
        message = str(error.get("message") or "").strip()
        classid = str(data.get("classid") or data.get("classId") or "").casefold()
        looks = message == CONFIRM_MESSAGE or SMS_CLASS_MARK in classid
        identifier = info.get("Идентификатор") if info else None
        session_id = None
        if info:
            session_id = info.get("ИдентификаторСессии")
            if not isinstance(session_id, str) or not session_id.strip():
                session_id = info.get("SessionID")
        usable = (
            isinstance(identifier, str)
            and bool(identifier.strip())
            and isinstance(session_id, str)
            and bool(session_id.strip())
        )
        if not looks and not (error.get("code") == -32000 and usable):
            return None
        if info is None or not usable:
            raise SabyAuthError(
                "Saby asked for an SMS confirmation, but the response had no confirmation id and session id."
            )
        assert info is not None
        assert isinstance(identifier, str)
        assert isinstance(session_id, str)
        send_method = info.get("МетодОтправкиКодаПодтверждения")
        check_method = info.get("МетодПроверкиКодаИсключения")
        if isinstance(send_method, str) and send_method.strip() and send_method.strip() != SEND_CODE_METHOD:
            raise SabyAuthError(
                "Saby asked to send the SMS with a method this server does not call: " + send_method.strip()
            )
        if isinstance(check_method, str) and check_method.strip() and check_method.strip() != CONFIRM_CODE_METHOD:
            raise SabyAuthError(
                "Saby asked to check the SMS with a method this server does not call: " + check_method.strip()
            )
        phone = info.get("Телефон")
        if not isinstance(phone, str) or not phone.strip():
            phone = info.get("телефон")
        note = info.get("Сообщение")
        phone_text = mask_phone(phone) if isinstance(phone, str) and phone.strip() else None
        note_text = note.strip() if isinstance(note, str) and note.strip() else None
        if note_text:
            for secret in (identifier, session_id, self.config.password, self.session_id):
                if isinstance(secret, str) and secret:
                    note_text = note_text.replace(secret, "***")
        return PendingAuth(
            identifier=identifier.strip(),
            session_id=session_id.strip(),
            phone=phone_text,
            message=note_text,
        )

    def _adopt_session(self, session_id: str) -> None:
        cleaned = session_id.strip()
        if not cleaned or any(ch in cleaned for ch in "\r\n\x00") or len(cleaned) > 4096:
            raise SabyAuthError("Saby returned a session id this server will not store.")
        self.session_id = cleaned
        self.pending = None
        if self._store is None:
            return
        try:
            self._store.save(cleaned)
        except SabyError:
            raise
        except OSError as exc:
            raise SabyApiError(
                "Saby accepted the login, but the session id could not be written to "
                f"{self._store.path}."
            ) from exc

    def _drop_session(self) -> None:
        self.session_id = None
        self.pending = None
        if self._store is not None:
            self._store.clear()

    def _code_required_error(self, *, sent: bool | None = None, detail: str | None = None) -> SabyCodeRequired:
        pending = self.pending
        phone = pending.phone if pending is not None else None
        was_sent = pending.code_sent if sent is None and pending is not None else bool(sent)
        return SabyCodeRequired(phone, sent=was_sent, detail=self._scrub(detail) if detail else None)

    def _pending_view(self) -> dict[str, Any]:
        pending = self.pending
        return {
            "ok": True,
            "logged_in": False,
            "code_required": True,
            "phone": None if pending is None else pending.phone,
            "message": None if pending is None else pending.message,
            "sent": bool(pending and pending.code_sent),
        }

    def _result_or_raise(self, status: int, payload: Any) -> Any:
        error = payload.get("error") if isinstance(payload, dict) else None
        if error:
            raise SabyApiError(self._error_text(payload))
        if not isinstance(payload, dict) or "result" not in payload:
            if status >= 400:
                snippet = payload if isinstance(payload, str) else "no JSON body"
                raise SabyApiError(self._scrub(f"HTTP {status}: {str(snippet)[:300]}"))
            raise SabyApiError(f"Saby returned HTTP {status} without a JSON-RPC result.")
        return payload["result"]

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
            if isinstance(data, dict):
                # addinfo carries the temporary session id and the confirmation id.
                data = {key: value for key, value in data.items() if key != "addinfo"}
            text = f"Saby error {error.get('code')}: {message}"
            if details:
                text += f". {details}"
            if data and data != details:
                text += f" ({data})"
            return self._scrub(text)[:800]
        if isinstance(payload, str):
            return self._scrub(payload)[:800]
        return self._scrub("Saby returned an unrecognized error.")

    def _scrub(self, text: str, extra: tuple[str, ...] = ()) -> str:
        secrets: list[str] = []
        if self.config.password:
            secrets.append(self.config.password)
        if self.session_id:
            secrets.append(self.session_id)
        if self.pending is not None:
            secrets.append(self.pending.session_id)
            secrets.append(self.pending.identifier)
        for item in extra:
            if item and len(item) >= 4:
                secrets.append(item)
        for secret in secrets:
            if secret:
                text = text.replace(secret, "***")
        return text


_client: SabyClient | None = None


def get_client() -> SabyClient:
    global _client
    if _client is None:
        _client = SabyClient(
            SabyConfig.from_env(),
            session_store=SessionStore(session_file_from_env()),
        )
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
        "No tool creates, edits, closes, or reassigns a task, and none sends or marks a message as read. "
        "Besides tasks, list_unread_dialogs shows unread dialogs and list_calendar_events shows calendar events. "
        "If a task tool says an SMS code is required, ask the user for the digits and call "
        "confirm_auth_code. Do not invent a code. send_auth_code sends the SMS again. "
        "auth_status does not call Saby. Never print or ask for the password or the session id."
    ),
    version="0.3.0",
)


_AUTH_ACTION = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)


@mcp.tool(
    annotations=_READ_ONLY,
    structured_output=False,
    title="Saby login status",
)
@_guard
def auth_status() -> dict[str, Any]:
    """Whether a Saby session is stored, or an SMS code is already waiting.

    Does not call Saby and does not send an SMS. `logged_in` means a session id
    is stored from an earlier login. It is not a live check: the next task tool
    renews the login if Saby rejects that id. `code_required` means Saby has
    asked for an SMS code in this process. `phone` is the masked number from
    that response. This tool never returns the password or the session id.

    To start a login, call send_auth_code or any task tool.
    """

    return get_client().auth_status()


@mcp.tool(
    annotations=_AUTH_ACTION,
    structured_output=False,
    title="Send the Saby SMS code",
)
@_guard
def send_auth_code() -> dict[str, Any]:
    """Send the SMS confirmation code.

    If no confirmation is waiting, this first calls СБИС.Аутентифицировать.
    A normal login stores the session and sends nothing. If Saby asks for an
    SMS code, this calls СБИС.ОтправитьКодАутентификации and keeps the new
    confirmation id from that response. Calling it again sends a new SMS and
    replaces the id. The parameters are top-level, not wrapped in Параметр.
    """

    return get_client().send_auth_code()


@mcp.tool(
    annotations=_AUTH_ACTION,
    structured_output=False,
    title="Confirm the Saby SMS code",
)
@_guard
def confirm_auth_code(code: str) -> dict[str, Any]:
    """Confirm the SMS code the user received and store the Saby session.

    `code` is the digits from the SMS. Spaces and dashes are ignored. After a
    successful call, task tools can run. A wrong code leaves the confirmation
    waiting. This tool never returns the session id.
    """

    return get_client().confirm_auth_code(code)


@mcp.tool(
    annotations=_READ_ONLY,
    structured_output=False,
    title="List my Saby tasks with milestones",
)
@_guard
def list_my_tasks(
    status: str | None = None,
    limit: int = 20,
    milestone: str | None = None,
    include_all: bool = True,
    with_description: bool = False,
    folder: str | None = None,
    with_last_comment: bool = False,
    commented_since: str | None = None,
) -> dict[str, Any]:
    """All tasks from the signed-in user's Saby inbox «Задачи/На мне», each with its milestone (веха).

    By default (include_all=true) every task is returned and `limit` is ignored; the answer says
    `complete: true` when the last page was read. With include_all=false the first `limit` (1..50)
    matching tasks are returned. Each task has id, number, title (first line of the text),
    created, deadline, overdue, person, workflow, stage, stage_since, responsible, state_code,
    important, milestone {name, date, count} or null, folder, subtasks, attachments. The result also lists
    the milestones found with a task count, how many tasks have none, and `folders`, the task count per
    folder («Мержи», «Ревью кода», «На приемке» ...; «(без папки)» is the root of «Входящие»).

    `status` keeps tasks whose stage or workflow name contains the text (case-insensitive), for
    example «приёмк». `milestone` keeps tasks whose milestone name contains the text, for example
    «26.6204». `with_description` adds the first 600 characters of the task text. `folder` keeps tasks
    whose Saby folder name contains the text, for example «Мержи». `with_last_comment` adds
    `last_comment` {at, author, text (first 200 characters), state_code}, the newest line of the task as the
    web list shows it; `author` is the row person. `commented_since` (YYYY-MM-DD or DD.MM.YYYY) keeps tasks
    whose last comment is on or after that day and turns `last_comment` on.

    The list comes from the internal method «Задача.Список» that the Saby web page uses. If it
    fails, the public СБИС.СписокЗадач is used and there are no milestones
    (`milestones_available: false`).

    If Saby asks for an SMS code, the error tells you to ask the user for the
    digits and call confirm_auth_code. Do not invent a code.
    """

    return get_client().list_my_tasks(
        status=status,
        limit=limit,
        milestone=milestone,
        include_all=include_all,
        with_description=with_description,
        folder=folder,
        with_last_comment=with_last_comment,
        commented_since=commented_since,
    )


@mcp.tool(
    annotations=_READ_ONLY,
    structured_output=False,
    title="List unread Saby dialogs",
)
@_guard
def list_unread_dialogs(
    limit: int = 30,
    unread_only: bool = True,
    snippet_chars: int = DEFAULT_SNIPPET_CHARS,
) -> dict[str, Any]:
    """Unread dialogs and chats of the signed-in user from Saby «Контакты/Диалоги», newest first.

    Each dialog has id, type, title, unread (count of unread messages), updated, participants {count, names},
    last_message {at, author, outgoing, text (first `snippet_chars` characters, default 200), files},
    important and document {id, name, url} or null for a dialog linked to a task or another document
    (for a task assigned to the user, document.id equals the task id of list_my_tasks). `unread_dialogs_total` is the number Saby shows
    on the page. `limit` is 1..100 (default 30). With unread_only=false the newest dialogs are listed
    whether read or not.

    Read-only: this does not mark anything as read and sends nothing. The list comes from the internal
    method «MessageDialogs.List» of the web page. If Saby asks for an SMS code, ask the user for the
    digits and call confirm_auth_code. Do not invent a code.
    """

    return get_client().list_unread_dialogs(limit=limit, unread_only=unread_only, snippet_chars=snippet_chars)


@mcp.tool(
    annotations=_READ_ONLY,
    structured_output=False,
    title="List Saby calendar events",
)
@_guard
def list_calendar_events(
    date_from: str | None = None,
    date_to: str | None = None,
    only_mine: bool = False,
) -> dict[str, Any]:
    """Calendar events of the signed-in user for a day or a range of up to 31 days. Default is today.

    `date_from` and `date_to` are YYYY-MM-DD; with only `date_from` the answer is that one day. Each event has
    id, day, title, start and end (ISO, Moscow time), all_day, type (for example «Совещание»), calendar,
    mine (the calendar is the user's own, not a subscription), organizer, is_organizer,
    participants {count, names (up to 10)} and url. only_mine=true drops events of subscribed calendars.

    Read-only. The list comes from the internal method «EventAggregator.EventListDayDynamic» of the web page.
    If Saby asks for an SMS code, ask the user for the digits and call confirm_auth_code.
    """

    return get_client().list_calendar_events(date_from=date_from, date_to=date_to, only_mine=only_mine)


@mcp.tool(
    annotations=_READ_ONLY,
    structured_output=False,
    title="List Saby milestones",
)
@_guard
def list_milestones(
    date_from: str,
    date_to: str,
    name_contains: str | None = DEFAULT_MILESTONE_NAME,
    folder: int = -1,
) -> dict[str, Any]:
    """Milestones (вехи) whose date is in [date_from, date_to], dates as YYYY-MM-DD.

    `name_contains` keeps milestones whose name contains the text, case-insensitive; the default
    is «online/inside», pass an empty string for all. `folder` is a milestone folder id, -1 for
    all folders (folder 121023303 is «Основные выпуски, миноры, аварии»). The range is read by
    month through the internal «Веха.СписокВех» and is limited to about two years. Returns id,
    guid, name, date, state, task_count, responsible, plus counts by month.

    If Saby asks for an SMS code, the error tells you to ask the user for the
    digits and call confirm_auth_code. Do not invent a code.
    """

    return get_client().list_milestones(
        date_from=date_from, date_to=date_to, name_contains=name_contains, folder=folder
    )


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

    If Saby asks for an SMS code, the error tells you to ask the user for the
    digits and call confirm_auth_code. Do not invent a code.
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

    If Saby asks for an SMS code, the error tells you to ask the user for the
    digits and call confirm_auth_code. Do not invent a code.
    """

    return get_client().list_completed_since(since=since, limit=limit)


@dataclass(frozen=True, repr=False)
class ServeSettings:
    transport: str
    host: str
    port: int
    token: str | None
    allowed_hosts: tuple[str, ...]

    def __repr__(self) -> str:
        token = "set" if self.token else "missing"
        return (
            f"ServeSettings(transport={self.transport!r}, host={self.host!r}, "
            f"port={self.port}, token={token}, allowed_hosts={self.allowed_hosts!r})"
        )


_TOKEN_ERROR = (
    "HTTP mode needs SABY_MCP_TOKEN set to at least 32 characters and no whitespace. "
    'Generate one with: uv run python -c "import secrets; print(secrets.token_urlsafe(32))"'
)


def resolve_serve_settings(argv: list[str], env: Mapping[str, str]) -> ServeSettings:
    parser = argparse.ArgumentParser(prog="server.py")
    parser.add_argument("--transport", choices=("stdio", "http"))
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args(argv)
    raw_transport = args.transport if args.transport is not None else (env.get("SABY_MCP_TRANSPORT") or "stdio")
    transport = raw_transport.strip().lower().replace("_", "-")
    if transport == "streamable-http":
        transport = "http"
    if transport not in {"stdio", "http"}:
        raise SystemExit("SABY_MCP_TRANSPORT must be stdio or http.")
    host = _first_text(args.host, env.get("SABY_MCP_HOST"), DEFAULT_HTTP_HOST)
    if args.port is not None:
        port = args.port
    else:
        raw_port = (env.get("SABY_MCP_PORT") or "").strip()
        if not raw_port:
            port = DEFAULT_HTTP_PORT
        else:
            try:
                port = int(raw_port)
            except ValueError:
                raise SystemExit("SABY_MCP_PORT must be an integer from 1 to 65535.") from None
    if port < 1 or port > 65535:
        raise SystemExit("SABY_MCP_PORT must be an integer from 1 to 65535.")
    raw_hosts = (env.get("SABY_MCP_ALLOWED_HOSTS") or "").strip()
    allowed = tuple(part.strip() for part in raw_hosts.split(",") if part.strip())
    token = env.get("SABY_MCP_TOKEN")
    return ServeSettings(transport, host, port, token, allowed)


def _first_text(flag: str | None, env_value: str | None, default: str) -> str:
    if flag is not None and flag.strip():
        return flag.strip()
    if env_value is not None and env_value.strip():
        return env_value.strip()
    return default


def require_http_token(token: str | None) -> str:
    if token is None:
        raise SystemExit(_TOKEN_ERROR)
    cleaned = token.strip()
    if len(cleaned) < MIN_HTTP_TOKEN_LEN or any(ch.isspace() for ch in cleaned):
        raise SystemExit(_TOKEN_ERROR)
    return cleaned


def activate(argv: list[str], env: Mapping[str, str]) -> ServeSettings:
    settings = resolve_serve_settings(argv, env)
    if settings.transport != "http":
        return settings
    return replace(settings, token=require_http_token(settings.token))


def token_matches(presented: str, expected: str) -> bool:
    """Compare bearer tokens without leaking the length through the compare itself."""

    if not isinstance(presented, str) or not isinstance(expected, str):
        return False
    left = hashlib.sha256(presented.encode("utf-8")).digest()
    right = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(left, right)


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, separator, rest = authorization.partition(" ")
    if separator != " " or scheme.lower() != "bearer":
        return None
    token = rest.strip()
    if not token or any(ch.isspace() for ch in token):
        return None
    return token


class BearerTokenMiddleware:
    """Reject every HTTP request whose bearer token does not match."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._token = token

    def __repr__(self) -> str:
        return "BearerTokenMiddleware(token=***)"

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        presented = bearer_token(_header(scope, "authorization"))
        if presented is None or not token_matches(presented, self._token):
            body = b"Unauthorized"
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"text/plain; charset=utf-8"),
                        (b"www-authenticate", b"Bearer"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def _header(scope: Mapping[str, Any], name: str) -> str | None:
    target = name.lower().encode("latin-1")
    for key, value in scope.get("headers") or []:
        if key.lower() == target:
            return value.decode("latin-1")
    return None


def _host_patterns(item: str) -> list[str]:
    if item.endswith(":*"):
        return [item]
    return [item, f"{item}:*"]


def transport_security_for(allowed_hosts: list[str]) -> TransportSecuritySettings:
    """Loopback is the bind address. A quick tunnel's Host is not known yet.

    With no SABY_MCP_ALLOWED_HOSTS, DNS-rebinding checks are off: cloudflared
    sends a random trycloudflare.com Host, and the SDK's localhost allowlist
    would answer 421. The bearer token is what rejects a caller who can open
    the port. When the variable is set, those names plus localhost are allowed.
    """

    if not allowed_hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    for item in allowed_hosts:
        hosts.extend(_host_patterns(item))
        bare = item[:-2] if item.endswith(":*") else item
        origins.append(f"https://{bare}")
        origins.append(f"http://{bare}")
        origins.append(f"https://{bare}:*")
        origins.append(f"http://{bare}:*")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def build_http_app(
    token: str,
    *,
    host: str = DEFAULT_HTTP_HOST,
    allowed_hosts: list[str] | None = None,
) -> Any:
    app = mcp.streamable_http_app(
        streamable_http_path=MCP_HTTP_PATH,
        transport_security=transport_security_for(list(allowed_hosts or [])),
        host=host,
    )
    app.add_middleware(BearerTokenMiddleware, token=token)
    return app


def main(argv: list[str] | None = None) -> None:
    apply_dotenv(dotenv_candidates(), os.environ)
    settings = activate(sys.argv[1:] if argv is None else argv, os.environ)
    if settings.transport == "http":
        if not settings.token:
            raise SystemExit(_TOKEN_ERROR)
        app = build_http_app(
            settings.token,
            host=settings.host,
            allowed_hosts=list(settings.allowed_hosts),
        )
        if settings.host not in {"127.0.0.1", "localhost", "::1"}:
            print(
                f"saby-tasks-mcp: HTTP is bound to {settings.host}, not only localhost.",
                file=sys.stderr,
            )
        print(
            f"saby-tasks-mcp: streamable HTTP on http://{settings.host}:{settings.port}{MCP_HTTP_PATH}",
            file=sys.stderr,
        )
        import uvicorn

        uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
