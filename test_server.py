# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "mcp>=2.3,<3",
# ]
# ///
"""Offline tests for Saby request bodies and response parsing.

No network. A scripted transport returns canned JSON-RPC envelopes.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import server
from mcp.server.mcpserver.exceptions import ToolError
from server import (
    PAGE_SIZE,
    READ_ONLY_METHODS,
    SABY_TZ,
    SabyApiError,
    SabyAuthError,
    SabyClient,
    SabyCodeRequired,
    SabyConfig,
    clip,
    iso_moment,
    rich_text_plain,
)


def config(**env: str) -> SabyConfig:
    base = {
        "SABY_LOGIN": "ivan",
        "SABY_PASSWORD": "secret-pass",
        "SABY_BASE_URL": "https://online.saby.ru",
    }
    base.update(env)
    return SabyConfig.from_env(base)


class ScriptedTransport:
    def __init__(self, script: list[tuple[int, Any]]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[int, Any]:
        self.calls.append({"url": url, "body": body, "headers": dict(headers)})
        if not self.script:
            raise AssertionError(f"unexpected call to {body.get('method')}")
        return self.script.pop(0)


def envelope(result: Any, status: int = 200) -> tuple[int, Any]:
    return status, {"jsonrpc": "2.0", "result": result, "id": 1}


def document(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "Идентификатор": "doc-1",
        "Название": "Починить отчёт",
        "Номер": "42",
        "Тип": "СлужЗап",
        "Удален": "Нет",
        "Срок": "10.12.2026",
        "ДатаВремяСоздания": "01.12.2026 09.00.00",
        "Примечание": "падает выгрузка",
        "Состояние": {"Код": "10", "Название": "В обработке"},
        "Автор": {"Фамилия": "Петров", "Имя": "Пётр", "Отчество": "Петрович"},
        "Ответственный": {"Фамилия": "Сидоров", "Имя": "Сидор"},
        "Регламент": {"Название": "Задача"},
        "СсылкаДляНашаОрганизация": "https://online.saby.ru/opendoc.html?guid=doc-1",
        "Расширение": {"Важность": "Высокая"},
        "Событие": [
            {
                "ДатаВремя": "06.12.2026 11.05.00",
                "Название": "Комментарий",
                "Идентификатор": "evt-1",
                "Комментарий": "смотрю логи",
                "Исполнитель": {"Фамилия": "Иванов", "Имя": "Иван", "Отчество": "Иванович"},
            }
        ],
        "Вложение": [
            {
                "Идентификатор": "file-1",
                "Название": "Задача.xml",
                "Служебный": "Нет",
                "Файл": {"Имя": "Задача.xml", "Ссылка": "https://online.saby.ru/file/1"},
            }
        ],
    }
    base.update(overrides)
    return base


def client_with(script: list[tuple[int, Any]], **env: str) -> tuple[SabyClient, ScriptedTransport]:
    transport = ScriptedTransport(script)
    client = SabyClient(config(**env), transport)
    client.session_id = "sid-existing"
    return client, transport


class ConfigTests(unittest.TestCase):
    def test_missing_credentials_name_both_variables(self) -> None:
        with self.assertRaises(SabyAuthError) as caught:
            SabyConfig.from_env({})
        text = str(caught.exception)
        self.assertIn("SABY_LOGIN", text)
        self.assertIn("SABY_PASSWORD", text)

    def test_urls_and_optional_account(self) -> None:
        cfg = SabyConfig.from_env(
            {
                "SABY_LOGIN": "ivan",
                "SABY_PASSWORD": "secret-pass",
                "SABY_BASE_URL": "https://online.sbis.ru/",
                "SABY_ACCOUNT": " 900 ",
                "SABY_TASK_DOC_TYPE": "СлужЗап",
            }
        )
        self.assertEqual(cfg.base_url, "https://online.sbis.ru")
        self.assertEqual(cfg.auth_url, "https://online.sbis.ru/auth/service/")
        self.assertEqual(cfg.service_url, "https://online.sbis.ru/service/?srv=1")
        self.assertEqual(cfg.account, "900")

    def test_bad_base_url(self) -> None:
        with self.assertRaises(SabyApiError):
            SabyConfig.from_env(
                {"SABY_LOGIN": "ivan", "SABY_PASSWORD": "x", "SABY_BASE_URL": "online.saby.ru"}
            )


class AuthTests(unittest.TestCase):
    def test_auth_request_shape_and_session_header(self) -> None:
        transport = ScriptedTransport(
            [
                envelope("sid-1"),
                envelope({"Документ": [document()], "Навигация": {"ЕстьЕще": "Нет"}}),
            ]
        )
        client = SabyClient(config(SABY_ACCOUNT="42"), transport)
        result = client.list_my_tasks_legacy(limit=5)
        self.assertEqual(result["count"], 1)
        auth, service = transport.calls
        self.assertEqual(auth["url"], "https://online.saby.ru/auth/service/")
        self.assertNotIn("X-SBISSessionID", auth["headers"])
        self.assertEqual(auth["body"]["jsonrpc"], "2.0")
        self.assertEqual(auth["body"]["method"], "СБИС.Аутентифицировать")
        self.assertEqual(
            auth["body"]["params"],
            {"Параметр": {"Логин": "ivan", "Пароль": "secret-pass", "НомерАккаунта": "42"}},
        )
        self.assertEqual(auth["headers"]["Content-Type"], "application/json-rpc;charset=utf-8")
        self.assertEqual(service["headers"]["X-SBISSessionID"], "sid-1")
        self.assertEqual(service["url"], "https://online.saby.ru/service/?srv=1")
        self.assertNotIn("secret-pass", str(service["body"]))

    def test_auth_error_hides_password(self) -> None:
        transport = ScriptedTransport(
            [
                (
                    200,
                    {
                        "jsonrpc": "2.0",
                        "error": {
                            "code": -32000,
                            "message": "Неверный логин или пароль secret-pass",
                            "details": "проверьте secret-pass",
                        },
                        "id": 1,
                    },
                )
            ]
        )
        client = SabyClient(config(), transport)
        with self.assertRaises(SabyAuthError) as caught:
            client.list_my_tasks_legacy(limit=1)
        text = str(caught.exception)
        self.assertIn("Saby authentication failed", text)
        self.assertIn("-32000", text)
        self.assertNotIn("secret-pass", text)
        self.assertIn("***", text)
        self.assertEqual(len(transport.calls), 1)

    def test_non_string_session_is_an_auth_error(self) -> None:
        transport = ScriptedTransport([envelope({"ИдентификаторСессии": "sid"})])
        client = SabyClient(config(), transport)
        with self.assertRaises(SabyAuthError) as caught:
            client.list_my_tasks_legacy(limit=1)
        self.assertIn("session id string", str(caught.exception))


class SessionTests(unittest.TestCase):
    def test_http_401_reauthenticates_once(self) -> None:
        transport = ScriptedTransport(
            [
                (401, "Not authorized"),
                envelope("sid-new"),
                envelope({"Документ": [document()], "Навигация": {"ЕстьЕще": "Нет"}}),
            ]
        )
        client = SabyClient(config(), transport)
        client.session_id = "sid-old"
        result = client.list_my_tasks_legacy(limit=5)
        self.assertEqual(result["tasks"][0]["id"], "doc-1")
        self.assertEqual(transport.calls[0]["headers"]["X-SBISSessionID"], "sid-old")
        self.assertEqual(transport.calls[1]["body"]["method"], "СБИС.Аутентифицировать")
        self.assertNotIn("X-SBISSessionID", transport.calls[1]["headers"])
        self.assertEqual(transport.calls[2]["headers"]["X-SBISSessionID"], "sid-new")
        self.assertEqual(len(transport.calls), 3)

    def test_second_401_stops(self) -> None:
        transport = ScriptedTransport(
            [
                (401, "Not authorized"),
                envelope("sid-new"),
                (401, "Not authorized"),
            ]
        )
        client = SabyClient(config(), transport)
        client.session_id = "sid-old"
        with self.assertRaises(SabyAuthError) as caught:
            client.list_my_tasks_legacy(limit=5)
        self.assertIn("did not help", str(caught.exception))
        self.assertEqual(len(transport.calls), 3)

    def test_authorization_wording_in_jsonrpc_error_renews_session(self) -> None:
        transport = ScriptedTransport(
            [
                (
                    200,
                    {
                        "jsonrpc": "2.0",
                        "error": {"code": 401, "message": "Необходима авторизация"},
                        "id": 1,
                    },
                ),
                envelope("sid-new"),
                envelope({"Документ": [], "Навигация": {"ЕстьЕще": "Нет"}}),
            ]
        )
        client = SabyClient(config(), transport)
        client.session_id = "sid-old"
        result = client.list_my_tasks_legacy(limit=5)
        self.assertEqual(result["tasks"], [])
        self.assertEqual(transport.calls[2]["headers"]["X-SBISSessionID"], "sid-new")


class ListTests(unittest.TestCase):
    def test_request_and_parsed_fields(self) -> None:
        client, transport = client_with(
            [envelope({"Документ": [document()], "Навигация": {"ЕстьЕще": "Да", "РазмерСтраницы": "50"}})]
        )
        result = client.list_my_tasks_legacy(limit=5)
        body = transport.calls[0]["body"]
        self.assertEqual(body["method"], "СБИС.СписокЗадач")
        filt = body["params"]["Фильтр"]
        self.assertEqual(filt["ТипСписка"], "НаМне")
        self.assertEqual(filt["ДопПоля"], "ДополнительныеПоля")
        self.assertEqual(filt["Навигация"]["РазмерСтраницы"], str(PAGE_SIZE))
        task = result["tasks"][0]
        self.assertEqual(task["id"], "doc-1")
        self.assertEqual(task["title"], "Починить отчёт")
        self.assertEqual(task["status"], {"code": "10", "name": "В обработке"})
        self.assertEqual(task["priority"], "Высокая")
        self.assertEqual(task["deadline"], "10.12.2026")
        self.assertEqual(task["author"]["name"], "Петров Пётр Петрович")
        self.assertEqual(task["link"], "https://online.saby.ru/opendoc.html?guid=doc-1")
        self.assertTrue(result["has_more"])
        self.assertIn("НаМне", result["caveat"])

    def test_deadline_falls_back_to_regulation_and_single_object(self) -> None:
        row = document(Срок=None, Регламент={"Название": "Задача", "Срок": "11.12.2026"})
        row.pop("Срок")
        client, _transport = client_with(
            [envelope({"Документ": row, "Навигация": {"ЕстьЕще": "Нет"}})]
        )
        result = client.list_my_tasks_legacy(limit=5)
        self.assertEqual(result["tasks"][0]["deadline"], "11.12.2026")

    def test_status_filter_pages_with_cursor_and_drops_deleted(self) -> None:
        first = document(Идентификатор="open-1", Состояние={"Код": "10", "Название": "В обработке"})
        deleted = document(Идентификатор="gone", Удален="Да")
        second = document(
            Идентификатор="wait-1",
            Название="Подписать",
            Состояние={"Код": "23", "Название": "Ожидает подписания"},
        )
        client, transport = client_with(
            [
                envelope(
                    {
                        "Документ": [first, deleted],
                        "Навигация": {
                            "ЕстьЕще": "Да",
                            "СледующаяПозиция": {"ДатаВремя": "02.12.2026 10.00.00"},
                        },
                    }
                ),
                envelope({"Документ": [second], "Навигация": {"ЕстьЕще": "Нет"}}),
            ]
        )
        result = client.list_my_tasks_legacy(status="подписан", limit=5)
        self.assertEqual([task["id"] for task in result["tasks"]], ["wait-1"])
        self.assertFalse(result["has_more"])
        second_filter = transport.calls[1]["body"]["params"]["Фильтр"]
        self.assertEqual(
            second_filter["Навигация"]["Позиция"],
            {"ДатаВремя": "02.12.2026 10.00.00"},
        )

    def test_code_filter_is_exact(self) -> None:
        client, _transport = client_with(
            [
                envelope(
                    {
                        "Документ": [
                            document(),
                            document(
                                Идентификатор="done",
                                Состояние={"Код": "7", "Название": "Выполнение завершено успешно"},
                            ),
                        ],
                        "Навигация": {"ЕстьЕще": "Нет"},
                    }
                )
            ]
        )
        result = client.list_my_tasks_legacy(status="7", limit=10)
        self.assertEqual([task["id"] for task in result["tasks"]], ["done"])

    def test_limit_validation(self) -> None:
        client, transport = client_with([])
        with self.assertRaises(ValueError):
            client.list_my_tasks_legacy(limit=0)
        with self.assertRaises(ValueError):
            client.list_my_tasks_legacy(limit=51)
        self.assertEqual(transport.calls, [])


TASK_COLUMNS = [
    "@Документ", "Начало", "ПорНомер", "Дата", "Номер", "Удален", "ДокументРасширение.Срок",
    "ДокументРасширение.Название", "ЧислоПодзадач", "КоличествоВложений", "Лицо.Название",
    "РП.Документ", "РП.ПоляДляРендера", "ПапкаДокументов.Название",
]
DOC_COLUMNS = [{"n": "ИдО", "t": "Строка"}, {"n": "Состояние", "t": "Запись"}, {"n": "Пометки", "t": "Запись"}]
STATE_FORMAT = [{"n": "Обработка", "t": "Запись"}]
PROCESSING_FORMAT = [
    {"n": "СостояниеКраткое", "t": "Число целое"},
    {"n": "Ответственный", "t": "Запись"},
    {"n": "АктивныйЭтап", "t": "Запись"},
]
PERSON_FORMAT = [{"n": "Лицо", "t": "Число целое"}, {"n": "ФИО", "t": "Строка"}]
STAGE_FORMAT = [{"n": "Название", "t": "Строка"}, {"n": "Начало", "t": "Строка"}]
MARKS_FORMAT = [{"n": "Важный", "t": "Логическое"}]


def task_row(doc_id: int, started: str, *, milestone: dict[str, Any] | None = None,
             stage: str = "Выполнение", first_use: bool = True, folder: str | None = None,
             comment: dict[str, Any] | None = None) -> list[Any]:
    """One row shaped like «Задача.Список». Later rows reuse record formats by `f` only."""

    def record(fid: int, values: list[Any], schema: list[dict[str, str]]) -> dict[str, Any]:
        out: dict[str, Any] = {"f": fid, "d": values, "_type": "record"}
        if first_use:
            out["s"] = schema
        return out

    state = record(
        4,
        [record(5, [10, record(6, [1, "Иванов Иван"], PERSON_FORMAT), record(7, [stage, started], STAGE_FORMAT)],
                PROCESSING_FORMAT)],
        STATE_FORMAT,
    )
    document = record(2, [str(doc_id), state, record(8, [doc_id % 2 == 0], MARKS_FORMAT)], DOC_COLUMNS)
    fields = {
        "Description": f"Задача {doc_id}\nвторая строка",
        "ВехаДокумента": milestone or {},
        "НазваниеРегламента": "Задача в разработку",
        "Срок": {"Дата": "2026-12-08T23:59:00", "Просрочено": False},
        "ПредыдущееСостояние": comment,
    }
    return [doc_id, started, 1000 + doc_id, "2026-12-01", str(doc_id), False, "2026-12-08 23:59:00+03", None, 2, 1,
            "Петров Пётр", document, fields, folder]


def task_result(rows: list[list[Any]], more: bool) -> dict[str, Any]:
    return {
        "s": [{"n": name, "t": "Строка"} for name in TASK_COLUMNS],
        "d": rows,
        "n": more,
        "_type": "recordset",
    }


MILESTONE = {"count": 1, "name": "26.6204 online/inside (26.6200 Platforma)", "term": "08.12.26"}


class InternalTaskListTests(unittest.TestCase):
    def test_request_shape_and_parsed_task(self) -> None:
        rows = [task_row(11, "2026-12-03 18:00:00.100000+03", milestone=MILESTONE)]
        client, transport = client_with([envelope(task_result(rows, False))])
        result = client.list_my_tasks()
        call = transport.calls[0]
        self.assertEqual(call["url"], "https://online.saby.ru/service/")
        self.assertEqual(call["body"]["method"], "Задача.Список")
        self.assertEqual(call["body"]["protocol"], 7)
        self.assertEqual(call["headers"]["Content-Type"], "application/json; charset=UTF-8")
        self.assertEqual(call["headers"]["X-SBISSessionID"], "sid-existing")
        flt = call["body"]["params"]["Фильтр"]
        values = {col["n"]: value for col, value in zip(flt["s"], flt["d"])}
        self.assertEqual(values["ТипСписка"], "НаМне")
        self.assertIs(values["ПлоскийСписок"], True)
        self.assertEqual(values["ПапкаДокументов"], "-1,ПапкаДокументов")
        nav = call["body"]["params"]["Навигация"]
        self.assertEqual(nav["d"], ["forward", True, 100, None])
        task = result["tasks"][0]
        self.assertEqual(task["id"], "11")
        self.assertEqual(task["title"], "Задача 11")
        self.assertEqual(task["deadline"], "2026-12-08")
        self.assertEqual(task["person"], "Петров Пётр")
        self.assertEqual(task["stage"], "Выполнение")
        self.assertEqual(task["responsible"], "Иванов Иван")
        self.assertEqual(task["milestone"], {"name": MILESTONE["name"], "date": "2026-12-08", "count": 1})
        self.assertIs(task["important"], False)
        self.assertTrue(result["complete"])
        self.assertEqual(result["total_in_saby"], 1)
        self.assertEqual(result["with_milestone"], 1)
        self.assertEqual(result["milestones"], [{"name": MILESTONE["name"], "date": "2026-12-08", "tasks": 1}])
        self.assertTrue(result["milestones_available"])

    def test_pages_with_a_position_record_until_nothing_is_left(self) -> None:
        page1 = [task_row(21, "2026-12-03 18:00:00.300000+03", milestone=MILESTONE),
                 task_row(22, "2026-12-03 17:00:00.200000+03")]
        page2 = [task_row(23, "2026-12-02 12:00:00.100000+03", first_use=False)]
        client, transport = client_with(
            [envelope(task_result(page1, True)), envelope(task_result(page2, False))]
        )
        result = client.list_my_tasks()
        self.assertEqual([task["id"] for task in result["tasks"]], ["21", "22", "23"])
        self.assertEqual(result["pages_read"], 2)
        self.assertTrue(result["complete"])
        nav = transport.calls[1]["body"]["params"]["Навигация"]
        self.assertEqual(nav["d"][0], "forward")
        position = nav["d"][3]
        self.assertEqual(position["d"], ["2026-12-03 18:00:00.300000+03"])
        self.assertEqual(position["s"], [{"t": "Дата и время", "n": "Начало"}])
        self.assertEqual(position["_type"], "record")
        self.assertEqual(position["f"], 1)
        self.assertEqual(nav["s"][3], {"t": "Запись", "n": "Position"})
        self.assertIsNone(transport.calls[0]["body"]["params"]["Навигация"]["d"][3])

    def test_formats_defined_on_an_earlier_page_are_reused(self) -> None:
        page1 = [task_row(31, "2026-12-03 18:00:00.300000+03")]
        page2 = [task_row(32, "2026-12-02 12:00:00.100000+03", stage="Проверка", first_use=False)]
        client, _transport = client_with(
            [envelope(task_result(page1, True)), envelope(task_result(page2, False))]
        )
        # Page two has no schemas at all, so its stage cannot be named. The task is still listed.
        result = client.list_my_tasks()
        self.assertEqual(len(result["tasks"]), 2)
        self.assertIsNone(result["tasks"][1]["stage"])

    def test_a_tied_start_time_at_the_page_end_is_read_again_and_deduplicated(self) -> None:
        tie = "2026-12-03 10:00:00.500000+03"
        page1 = [task_row(41, "2026-12-03 18:00:00.000000+03"), task_row(42, tie)]
        page2 = [task_row(42, tie), task_row(43, tie), task_row(44, "2026-12-01 09:00:00.000000+03")]
        client, transport = client_with(
            [envelope(task_result(page1, True)), envelope(task_result(page2, False))]
        )
        result = client.list_my_tasks()
        self.assertEqual([task["id"] for task in result["tasks"]], ["41", "42", "43", "44"])
        position = transport.calls[1]["body"]["params"]["Навигация"]["d"][3]
        self.assertEqual(position["d"], ["2026-12-03 18:00:00.000000+03"])

    def test_stops_when_a_page_adds_nothing_new(self) -> None:
        page = [task_row(51, "2026-12-03 18:00:00.000000+03")]
        client, transport = client_with(
            [envelope(task_result(page, True)), envelope(task_result(page, True))]
        )
        result = client.list_my_tasks()
        self.assertEqual(result["count"], 1)
        self.assertFalse(result["complete"])
        self.assertTrue(result["has_more"])
        self.assertEqual(len(transport.calls), 2)

    def test_filters_and_limit_when_not_include_all(self) -> None:
        rows = [
            task_row(61, "2026-12-03 18:00:00.000000+03", milestone=MILESTONE, stage="На приёмке"),
            task_row(62, "2026-12-03 17:00:00.000000+03", stage="Разработка"),
            task_row(63, "2026-12-03 16:00:00.000000+03", milestone=MILESTONE, stage="Разработка"),
        ]
        client, _t = client_with([envelope(task_result(rows, False))])
        by_milestone = client.list_my_tasks(milestone="26.6204")
        self.assertEqual([task["id"] for task in by_milestone["tasks"]], ["61", "63"])
        self.assertEqual(by_milestone["total_in_saby"], 3)
        client, _t = client_with([envelope(task_result(rows, False))])
        by_stage = client.list_my_tasks(status="приёмк")
        self.assertEqual([task["id"] for task in by_stage["tasks"]], ["61"])
        client, _t = client_with([envelope(task_result(rows, False))])
        limited = client.list_my_tasks(limit=2, include_all=False)
        self.assertEqual(limited["count"], 2)
        self.assertTrue(limited["has_more"])
        with self.assertRaises(ValueError):
            client.list_my_tasks(limit=0, include_all=False)

    def test_folder_rows_and_deleted_rows_are_skipped(self) -> None:
        rows = [task_row(71, "2026-12-03 18:00:00.000000+03"), task_row(-5, "2026-12-03 17:00:00.000000+03")]
        deleted = task_row(72, "2026-12-03 16:00:00.000000+03")
        deleted[TASK_COLUMNS.index("Удален")] = True
        client, _t = client_with([envelope(task_result(rows + [deleted], False))])
        self.assertEqual([task["id"] for task in client.list_my_tasks()["tasks"]], ["71"])

    def test_falls_back_to_the_public_list_when_the_internal_call_fails(self) -> None:
        client, transport = client_with(
            [
                (200, {"jsonrpc": "2.0", "error": {"code": -32603, "message": "Внутренняя ошибка сервера."}, "id": 1}),
                envelope({"Документ": [document()], "Навигация": {"ЕстьЕще": "Нет"}}),
            ]
        )
        result = client.list_my_tasks()
        self.assertEqual([call["body"]["method"] for call in transport.calls], ["Задача.Список", "СБИС.СписокЗадач"])
        self.assertFalse(result["milestones_available"])
        self.assertEqual(result["api"]["method"], "СБИС.СписокЗадач")
        self.assertIn("Внутренняя ошибка", result["api"]["fallback_reason"])
        self.assertEqual(result["tasks"][0]["id"], "doc-1")

    def test_a_login_problem_is_not_hidden_by_the_fallback(self) -> None:
        client, _transport = client_with([twofa_error(), envelope("vldn_type(auth)_new")])
        with self.assertRaises(SabyCodeRequired):
            client.list_my_tasks()


def milestone_result(rows: list[list[Any]], more: Any = None) -> dict[str, Any]:
    cols = ["@Документ", "ИдентификаторДокумента", "ДокументРасширение.Название", "Веха.Дата",
            "Веха.Состояние", "Вх.КоличествоЗадач", "Сотрудник.Название"]
    return {"s": [{"n": name, "t": "Строка"} for name in cols], "d": rows,
            "n": more if more is not None else {"before": False, "after": False}, "_type": "recordset"}


class MilestoneTests(unittest.TestCase):
    def test_request_shape_and_filtering(self) -> None:
        rows = [
            [101, "guid-1", "26.6204 online/inside (26.6200 Platforma)", "2026-12-08", 1, 12, "Петров Пётр"],
            [102, "guid-2", "26.6204 1c vo2", "2026-12-08", 1, 3, None],
            [-1, None, "folder", None, None, None, None],
            [103, "guid-3", "26.5100 online/inside", "2026-11-30", 1, 1, None],
        ]
        client, transport = client_with([envelope(milestone_result(rows))])
        result = client.list_milestones("2026-12-01", "2026-12-31")
        call = transport.calls[0]
        self.assertEqual(call["body"]["method"], "Веха.СписокВех")
        self.assertEqual(call["body"]["protocol"], 7)
        self.assertEqual(call["url"], "https://online.saby.ru/service/")
        params = call["body"]["params"]
        flt = {col["n"]: value for col, value in zip(params["Фильтр"]["s"], params["Фильтр"]["d"])}
        self.assertEqual(flt["ФильтрДатаНач"], "2026-12-01")
        self.assertEqual(flt["ФильтрДатаКнц"], "2026-12-31")
        self.assertEqual(flt["Раздел"], -1)
        self.assertIs(flt["position_on_today"], False)
        nav = params["Навигация"]["d"]
        self.assertEqual(nav[:3], ["bothways", True, 2000])
        self.assertEqual(nav[3]["d"], ["2026-12-01 00:00:00+03"])
        self.assertEqual(nav[3]["f"], 1)
        self.assertEqual([item["id"] for item in result["milestones"]], ["101"])
        self.assertEqual(result["milestones"][0]["task_count"], 12)
        self.assertEqual(result["by_month"], {"2026-12": 1})
        self.assertTrue(result["complete"])

    def test_splits_a_range_that_has_more_rows_and_reads_month_by_month(self) -> None:
        first = [[201, "g", "26.6 online/inside", "2026-12-02", 1, 1, None]]
        second = [[202, "g2", "26.7 online/inside", "2026-12-20", 1, 1, None]]
        client, transport = client_with(
            [
                envelope(milestone_result([], {"before": False, "after": True})),
                envelope(milestone_result(first)),
                envelope(milestone_result(second)),
                envelope(milestone_result([[203, "g3", "27.1 online/inside", "2027-01-05", 1, 1, None]])),
            ]
        )
        result = client.list_milestones("2026-12-01", "2027-01-31", name_contains="online/inside")
        self.assertEqual([item["id"] for item in result["milestones"]], ["201", "202", "203"])
        self.assertEqual(result["by_month"], {"2026-12": 2, "2027-01": 1})
        self.assertEqual(result["requests"], 4)
        halves = [
            (call["body"]["params"]["Фильтр"]["d"][7], call["body"]["params"]["Фильтр"]["d"][6])
            for call in transport.calls[:3]
        ]
        self.assertEqual(halves, [("2026-12-01", "2026-12-31"), ("2026-12-01", "2026-12-16"), ("2026-12-17", "2026-12-31")])

    def test_bad_arguments(self) -> None:
        client, transport = client_with([])
        for args in (("2026-13-01", "2026-12-31"), ("2026-12-31", "2026-12-01"), ("2024-01-01", "2027-12-31")):
            with self.assertRaises(ValueError):
                client.list_milestones(*args)
        self.assertEqual(transport.calls, [])


class ReadTests(unittest.TestCase):
    def test_read_request_and_wrapped_document(self) -> None:
        client, transport = client_with([envelope({"Документ": document()})])
        detail = client.get_task("  doc-1 ")
        body = transport.calls[0]["body"]
        self.assertEqual(body["method"], "СБИС.ПрочитатьДокумент")
        self.assertEqual(body["params"], {"Документ": {"Идентификатор": "doc-1"}})
        self.assertEqual(detail["description"], "падает выгрузка")
        self.assertEqual(detail["comments"][0]["text"], "смотрю логи")
        self.assertEqual(detail["comments"][0]["author"], "Иванов Иван Иванович")
        self.assertEqual(detail["responsible"]["name"], "Сидоров Сидор")
        self.assertEqual(detail["executors"][0]["name"], "Иванов Иван Иванович")
        self.assertEqual(detail["attachments"][0]["file_name"], "Задача.xml")
        self.assertIn("XML", detail["caveat"])

    def test_read_accepts_a_flat_document(self) -> None:
        client, _transport = client_with([envelope(document(Идентификатор="flat"))])
        self.assertEqual(client.get_task("flat")["id"], "flat")

    def test_empty_id(self) -> None:
        client, transport = client_with([])
        with self.assertRaises(ValueError):
            client.get_task("  ")
        self.assertEqual(transport.calls, [])


class CompletedTests(unittest.TestCase):
    def _now(self) -> datetime:
        return datetime(2026, 12, 6, 15, 0, tzinfo=SABY_TZ)

    def _change(self, ident: str, when: str, code: str, name: str, **extra: Any) -> dict[str, Any]:
        event = {
            "ДатаВремя": when,
            "Название": name,
            "Идентификатор": f"evt-{ident}",
            "Комментарий": extra.pop("comment", None),
            "Состояние": {"Код": code, "Название": name},
            "Исполнитель": {"Фамилия": "Иванов", "Имя": "Иван"},
        }
        return document(
            Идентификатор=ident,
            Событие=[event],
            Состояние={"Код": code, "Название": name},
            **extra,
        )

    def test_keeps_success_events_inside_today_and_builds_the_request(self) -> None:
        rows = [
            self._change("today", "06.12.2026 11.05.00", "7", "Выполнение завершено успешно", comment="готово"),
            self._change("yesterday", "05.12.2026 23.00.00", "7", "Выполнение завершено успешно"),
            self._change("busy", "06.12.2026 12.00.00", "10", "В обработке"),
            self._change("removed", "06.12.2026 12.30.00", "7", "Выполнение завершено успешно", Удален="Да"),
        ]
        client, transport = client_with(
            [envelope({"Документ": rows, "Навигация": {"ЕстьЕще": "Нет"}})]
        )
        result = client.list_completed_since(limit=10, now=self._now())
        filt = transport.calls[0]["body"]["params"]["Фильтр"]
        self.assertEqual(transport.calls[0]["body"]["method"], "СБИС.СписокИзменений")
        self.assertEqual(filt["Тип"], "СлужЗап")
        self.assertEqual(filt["ДатаВремяС"], "06.12.2026 00.00.00")
        self.assertEqual(filt["ДатаВремяПо"], "06.12.2026 15.00.00")
        self.assertEqual([task["id"] for task in result["tasks"]], ["today"])
        self.assertEqual(result["tasks"][0]["closed_at"], "06.12.2026 11.05.00")
        self.assertEqual(result["tasks"][0]["closed_by"]["name"], "Иванов Иван")
        self.assertEqual(result["tasks"][0]["close_comment"], "готово")
        self.assertEqual(result["tasks"][0]["matched_on"], "event_state_code")
        self.assertIn("код состояния 7", result["caveat"])
        self.assertFalse(result["has_more"])

    def test_since_includes_the_earlier_day(self) -> None:
        rows = [
            self._change("today", "06.12.2026 11.05.00", "7", "Выполнение завершено успешно"),
            self._change("yesterday", "05.12.2026 09.00.00", "7", "Выполнение завершено успешно"),
        ]
        client, _transport = client_with(
            [envelope({"Документ": rows, "Навигация": {"ЕстьЕще": "Нет"}})]
        )
        result = client.list_completed_since(since="2026-12-05", limit=10, now=self._now())
        self.assertEqual([task["id"] for task in result["tasks"]], ["today", "yesterday"])

    def test_dotted_since_and_custom_document_type(self) -> None:
        client, transport = client_with(
            [envelope({"Документ": [], "Навигация": {"ЕстьЕще": "Нет"}})],
            SABY_TASK_DOC_TYPE="Задача",
        )
        result = client.list_completed_since(since="05.12.2026", limit=1, now=self._now())
        self.assertEqual(result["tasks"], [])
        self.assertEqual(transport.calls[0]["body"]["params"]["Фильтр"]["Тип"], "Задача")
        self.assertEqual(transport.calls[0]["body"]["params"]["Фильтр"]["ДатаВремяС"], "05.12.2026 00.00.00")

    def test_later_event_on_the_same_task_wins(self) -> None:
        row = document(
            Идентификатор="doc-1",
            Событие=[
                {
                    "ДатаВремя": "06.12.2026 09.00.00",
                    "Название": "Выполнение завершено успешно",
                    "Идентификатор": "evt-a",
                    "Состояние": {"Код": "7", "Название": "Выполнение завершено успешно"},
                },
                {
                    "ДатаВремя": "06.12.2026 14.00.00",
                    "Название": "ещё",
                    "Идентификатор": "evt-b",
                    "Состояние": {"Код": "7", "Название": "Выполнение завершено успешно"},
                },
            ],
        )
        client, _transport = client_with(
            [envelope({"Документ": [row], "Навигация": {"ЕстьЕще": "Нет"}})]
        )
        result = client.list_completed_since(limit=5, now=self._now())
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["tasks"][0]["closed_at"], "06.12.2026 14.00.00")

    def test_future_since_is_rejected(self) -> None:
        client, transport = client_with([])
        with self.assertRaises(ValueError):
            client.list_completed_since(since="2026-12-07", now=self._now())
        self.assertEqual(transport.calls, [])



class TextHelperTests(unittest.TestCase):
    def test_rich_text_is_flattened(self) -> None:
        raw = json.dumps(
            [["p", {"version": "2"}, "Привет, "], ["p", {}, "как дела?"], ["a", {"href": "h"}, ["span", "https://x.test"]]],
            ensure_ascii=False,
        )
        self.assertEqual(rich_text_plain(raw), "Привет, как дела? https://x.test")
        self.assertEqual(rich_text_plain("просто  текст\nв две строки"), "просто текст в две строки")
        self.assertIsNone(rich_text_plain('[["p", {"version": "2"}]]'))
        self.assertIsNone(rich_text_plain(None))
        self.assertEqual(rich_text_plain("[[сломано"), "[[сломано")

    def test_moments_get_an_offset(self) -> None:
        self.assertEqual(iso_moment("2026-12-07 11:54:57.734+03"), "2026-12-07T11:54:57+03:00")
        self.assertEqual(iso_moment("2026-12-07T09:51:43"), "2026-12-07T09:51:43+03:00")
        self.assertEqual(iso_moment("2026-12-07 11:54:57+05:30"), "2026-12-07T11:54:57+05:30")
        self.assertIsNone(iso_moment("07.12.2026"))
        self.assertIsNone(iso_moment(None))

    def test_clip(self) -> None:
        self.assertEqual(clip("abc", 5), "abc")
        self.assertEqual(clip("abcdefgh", 5), "abcd…")
        self.assertIsNone(clip(None, 5))


class TaskFolderAndCommentTests(unittest.TestCase):
    def rows(self) -> list[list[Any]]:
        comment = {"Дата": "2026-12-07 09:51:43", "Текст": '[["p", {"version": "2"}, "уже на бою"]]', "Состояние": 2}
        old = {"Дата": "2026-11-01 10:00:00", "Текст": "старое", "Состояние": 0}
        return [
            task_row(31, "2026-12-03 18:00:00.300000+03", folder="Мержи", comment=comment),
            task_row(32, "2026-12-03 17:00:00.200000+03", folder="Ревью кода", comment=old),
            task_row(33, "2026-12-03 16:00:00.100000+03"),
        ]

    def test_folder_is_always_there_and_counted(self) -> None:
        client, _ = client_with([envelope(task_result(self.rows(), False))])
        result = client.list_my_tasks()
        self.assertEqual([task["folder"] for task in result["tasks"]], ["Мержи", "Ревью кода", None])
        self.assertEqual(result["folders"], {"Мержи": 1, "Ревью кода": 1, "(без папки)": 1})
        self.assertNotIn("last_comment", result["tasks"][0])

    def test_folder_filter(self) -> None:
        client, _ = client_with([envelope(task_result(self.rows(), False))])
        result = client.list_my_tasks(folder=" мерж ")
        self.assertEqual([task["id"] for task in result["tasks"]], ["31"])
        self.assertEqual(result["total_in_saby"], 3)

    def test_last_comment_is_opt_in_and_flattened(self) -> None:
        client, _ = client_with([envelope(task_result(self.rows(), False))])
        result = client.list_my_tasks(with_last_comment=True)
        self.assertEqual(
            result["tasks"][0]["last_comment"],
            {"at": "2026-12-07T09:51:43+03:00", "author": "Петров Пётр", "text": "уже на бою", "state_code": 2},
        )
        self.assertIsNone(result["tasks"][2]["last_comment"])

    def test_commented_since_filters_and_turns_the_comment_on(self) -> None:
        client, _ = client_with([envelope(task_result(self.rows(), False))])
        result = client.list_my_tasks(commented_since="2026-12-01")
        self.assertEqual([task["id"] for task in result["tasks"]], ["31"])
        self.assertIn("last_comment", result["tasks"][0])
        with self.assertRaises(ValueError):
            client_with([])[0].list_my_tasks(commented_since="вчера")

    def test_long_comment_is_clipped(self) -> None:
        comment = {"Дата": "2026-12-07 09:51:43", "Текст": "я" * 500, "Состояние": 0}
        client, _ = client_with([envelope(task_result([task_row(41, "2026-12-03 18:00:00.1+03", comment=comment)], False))])
        text = client.list_my_tasks(with_last_comment=True)["tasks"][0]["last_comment"]["text"]
        self.assertEqual(len(text), server.COMMENT_SNIPPET_CHARS)
        self.assertTrue(text.endswith("…"))


DIALOG_COLUMNS = [
    "theme", "themeType", "themeTitle", "themeUnreadCount", "themeDatetime", "themeParticipantsCount",
    "themeParticipantsNames", "messageText", "messageDatetime", "messagePersonName", "messageIsOutgoing",
    "messageFiles", "isImportant", "documentId", "documentName", "documentLink", "cursor",
]


def dialog_row(n: int, *, unread: int = 1, text: str | None = None, doc: bool = True) -> list[Any]:
    body = text if text is not None else f"Сообщение номер {n}"
    return [
        f"theme-{n}", "dialog", None, unread, f"2026-12-07 11:{60 - n:02d}:57.734+03", 2, ["Иванов Иван"],
        json.dumps([["p", {"version": "2"}, body]], ensure_ascii=False), f"2026-12-07 11:{60 - n:02d}:57.734+03",
        "Петров Пётр", False, {"d": [["f"]] if n % 2 else [], "s": [], "_type": "recordset"}, False,
        600000 + n if doc else None, f"Пункт плана {n}" if doc else None,
        f"/opendoc.html?guid=guid-{n}" if doc else None, {"t": n},
    ]


def dialog_result(rows: list[list[Any]], more: bool, *, total_unread: int = 7, next_cursor: Any = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "s": [{"n": name, "t": "Строка"} for name in DIALOG_COLUMNS],
        "d": rows,
        "n": more,
        "r": {"s": [{"n": "total_unread", "t": "Число целое"}], "d": [total_unread], "_type": "record"},
        "_type": "recordset",
    }
    if next_cursor is not None:
        result["m"] = {"s": [{"n": "nextPosition", "t": "JSON-объект"}], "d": [[next_cursor]], "_type": "record"}
    return result


class DialogTests(unittest.TestCase):
    def test_request_shape_and_parsed_dialog(self) -> None:
        client, transport = client_with([envelope(dialog_result([dialog_row(1, text="Привет " * 50)], False))])
        result = client.list_unread_dialogs(snippet_chars=40)
        call = transport.calls[0]
        self.assertEqual(call["url"], "https://online.saby.ru/msg/service/")
        self.assertEqual(call["body"]["method"], "MessageDialogs.List")
        self.assertEqual(call["body"]["protocol"], 7)
        self.assertEqual(call["headers"]["X-SBISSessionID"], "sid-existing")
        flt = call["body"]["params"]["Фильтр"]
        values = {col["n"]: value for col, value in zip(flt["s"], flt["d"])}
        self.assertEqual(values["reestr"], 2)
        self.assertIs(values["fromDialogs"], True)
        self.assertEqual(call["body"]["params"]["Навигация"]["d"], ["forward", True, 20, None])
        dialog = result["dialogs"][0]
        self.assertEqual(dialog["id"], "theme-1")
        self.assertEqual(dialog["unread"], 1)
        self.assertEqual(dialog["updated"], "2026-12-07T11:59:57+03:00")
        self.assertEqual(dialog["participants"], {"count": 2, "names": ["Иванов Иван"]})
        self.assertEqual(dialog["last_message"]["author"], "Петров Пётр")
        self.assertIs(dialog["last_message"]["outgoing"], False)
        self.assertEqual(len(dialog["last_message"]["text"]), 40)
        self.assertTrue(dialog["last_message"]["text"].endswith("…"))
        self.assertEqual(dialog["last_message"]["files"], 1)
        self.assertEqual(
            dialog["document"],
            {"id": "600001", "name": "Пункт плана 1", "url": "https://online.saby.ru/opendoc.html?guid=guid-1"},
        )
        self.assertEqual(result["unread_dialogs_total"], 7)
        self.assertTrue(result["complete"])
        self.assertFalse(result["has_more"])
        self.assertEqual(result["count"], 1)

    def test_dialog_without_a_document(self) -> None:
        client, _ = client_with([envelope(dialog_result([dialog_row(2, doc=False)], False))])
        self.assertIsNone(client.list_unread_dialogs()["dialogs"][0]["document"])

    def test_default_snippet_is_200_characters(self) -> None:
        client, _ = client_with([envelope(dialog_result([dialog_row(3, text="а" * 500)], False))])
        self.assertEqual(len(client.list_unread_dialogs()["dialogs"][0]["last_message"]["text"]), 200)

    def test_pages_continue_from_the_cursor(self) -> None:
        page1 = [dialog_row(n) for n in range(1, 21)]
        page2 = [dialog_row(n) for n in range(21, 26)]
        cursor = {"k": "page-2"}
        client, transport = client_with(
            [envelope(dialog_result(page1, True, next_cursor=cursor)), envelope(dialog_result(page2, False))]
        )
        result = client.list_unread_dialogs(limit=100)
        self.assertEqual(result["count"], 25)
        self.assertEqual(result["pages_read"], 2)
        self.assertTrue(result["complete"])
        position = transport.calls[1]["body"]["params"]["Навигация"]["d"][3]
        self.assertEqual(position["d"], [cursor])
        self.assertEqual(position["f"], 1)

    def test_cursor_falls_back_to_the_last_row(self) -> None:
        page1 = [dialog_row(n) for n in range(1, 21)]
        client, transport = client_with([envelope(dialog_result(page1, True)), envelope(dialog_result([], False))])
        client.list_unread_dialogs()
        position = transport.calls[1]["body"]["params"]["Навигация"]["d"][3]
        self.assertEqual(position["d"], [{"t": 20}])

    def test_limit_cuts_the_list(self) -> None:
        page1 = [dialog_row(n) for n in range(1, 21)]
        client, transport = client_with([envelope(dialog_result(page1, True, next_cursor={"k": 1}))])
        result = client.list_unread_dialogs(limit=5)
        self.assertEqual(result["count"], 5)
        self.assertTrue(result["has_more"])
        self.assertFalse(result["complete"])
        self.assertEqual(len(transport.calls), 1)

    def test_missing_cursor_stops_paging_and_says_not_complete(self) -> None:
        row = dialog_row(1)
        row[-1] = None
        client, transport = client_with([envelope(dialog_result([row], True))])
        result = client.list_unread_dialogs()
        self.assertEqual(len(transport.calls), 1)
        self.assertFalse(result["complete"])
        self.assertTrue(result["has_more"])

    def test_unread_only_drops_read_rows_and_all_uses_reestr_0(self) -> None:
        rows = [dialog_row(1, unread=0), dialog_row(2, unread=3)]
        client, transport = client_with([envelope(dialog_result(rows, False))])
        self.assertEqual([d["id"] for d in client.list_unread_dialogs()["dialogs"]], ["theme-2"])
        client, transport = client_with([envelope(dialog_result(rows, False))])
        result = client.list_unread_dialogs(unread_only=False)
        self.assertEqual(result["count"], 2)
        flt = transport.calls[0]["body"]["params"]["Фильтр"]
        self.assertEqual(dict(zip([c["n"] for c in flt["s"]], flt["d"]))["reestr"], 0)

    def test_validation(self) -> None:
        client, transport = client_with([])
        for bad in ({"limit": 0}, {"limit": 101}, {"limit": True}, {"snippet_chars": 5}, {"snippet_chars": 5000}):
            with self.assertRaises(ValueError):
                client.list_unread_dialogs(**bad)
        self.assertEqual(transport.calls, [])


EVENT_COLUMNS = [
    "event_uuid", "ДатаНачала", "ДатаОкончания", "ТекстБезРегламента", "НазваниеКалендаря", "ТипДокумента.Название",
    "Автор.Название", "IsAuthor", "is_full_day", "Документ.ИдентификаторДокумента", "DataObject", "AddInfo",
]


def event(uid: str, start: str, end: str, title: str, *, mine: bool = True, guid: str | None = None,
          people: int = 0, full_day: bool = False) -> list[Any]:
    info = [{"FullName": f"Участник {i}"} for i in range(people)]
    return [
        uid, start, end, title + "\nвторая строка", "Рабочий календарь" if mine else "Дежурства", "Совещание" if guid else None,
        "Родионов Е.А.", mine, full_day, guid,
        {"ParticipantCount": people, "ParticipantsInfo": info}, {"auth_person_is_calendar_owner": mine},
    ]


def recordset(fid: int, schema: list[str], rows: list[list[Any]], *, first: bool) -> dict[str, Any]:
    out: dict[str, Any] = {"f": fid, "d": rows, "_type": "recordset"}
    if first:
        out["s"] = [{"n": name, "t": "Строка"} for name in schema]
    return out


DAY_COLUMNS = ["key", "hourEvents", "dayEvents"]


def calendar_result(days: list[tuple[int, list[list[Any]], list[list[Any]]]]) -> dict[str, Any]:
    day_rows = []
    for index, (key, hours, whole) in enumerate(days):
        day_rows.append([key, recordset(3, EVENT_COLUMNS, hours, first=index == 0), recordset(3, EVENT_COLUMNS, whole, first=False)])
    grid = recordset(2, DAY_COLUMNS, day_rows, first=True)
    return {
        "s": [{"n": "key", "t": "Строка"}, {"n": "dynamicColumnsData", "t": "Выборка"}],
        "d": [[1, grid]],
        "_type": "recordset",
        "f": 1,
    }


class CalendarTests(unittest.TestCase):
    def test_request_shape_and_parsed_events(self) -> None:
        hours = [
            event("e2", "2026-12-07 13:30:00+03", "2026-12-07 14:00:00+03", "Мувер", guid="g-2", people=3),
            event("e1", "2026-12-07 08:00:00+03", "2026-12-07 09:00:00+03", "Дежурный", mine=False),
        ]
        client, transport = client_with([envelope(calendar_result([(20261207, hours, [])]))])
        result = client.list_calendar_events("2026-12-07")
        call = transport.calls[0]
        self.assertEqual(call["url"], "https://online.saby.ru/service/")
        self.assertEqual(call["body"]["method"], "EventAggregator.EventListDayDynamic")
        self.assertEqual(call["body"]["protocol"], 7)
        flt = call["body"]["params"]["Фильтр"]
        values = {col["n"]: value for col, value in zip(flt["s"], flt["d"])}
        self.assertEqual(values["ShiftMinutes"], 180)
        self.assertEqual(values["dynamicColumnsData"]["d"], [1, 20261207, "forward"])
        self.assertEqual([e["id"] for e in result["events"]], ["e1", "e2"])
        mover = result["events"][1]
        self.assertEqual(mover["title"], "Мувер")
        self.assertEqual(mover["start"], "2026-12-07T13:30:00+03:00")
        self.assertEqual(mover["end"], "2026-12-07T14:00:00+03:00")
        self.assertEqual(mover["type"], "Совещание")
        self.assertTrue(mover["mine"])
        self.assertEqual(mover["organizer"], "Родионов Е.А.")
        self.assertEqual(mover["participants"], {"count": 3, "names": ["Участник 0", "Участник 1", "Участник 2"]})
        self.assertEqual(mover["url"], "https://online.saby.ru/opendoc.html?guid=g-2&client=3")
        self.assertFalse(result["events"][0]["mine"])
        self.assertIsNone(result["events"][0]["url"])
        self.assertEqual(result["by_day"], {"2026-12-07": 2})
        self.assertTrue(result["complete"])

    def test_default_is_today_and_one_day(self) -> None:
        client, transport = client_with([envelope(calendar_result([]))])
        result = client.list_calendar_events()
        today = datetime.now(SABY_TZ).date()
        self.assertEqual(result["from"], today.isoformat())
        self.assertEqual(result["to"], today.isoformat())
        flt = transport.calls[0]["body"]["params"]["Фильтр"]
        self.assertEqual(flt["d"][2]["d"], [1, today.year * 10000 + today.month * 100 + today.day, "forward"])

    def test_later_days_reuse_the_event_format_and_all_day_is_marked(self) -> None:
        day1 = [event("a", "2026-12-07 10:00:00+03", "2026-12-07 11:00:00+03", "Первый")]
        day2 = [event("b", "2026-12-08 09:00:00+03", "2026-12-08 10:00:00+03", "Второй")]
        whole = [event("c", "2026-12-08 00:00:00+03", "2026-12-09 00:00:00+03", "Отпуск", full_day=True)]
        client, _ = client_with([envelope(calendar_result([(20261207, day1, []), (20261208, day2, whole)]))])
        result = client.list_calendar_events("2026-12-07", "2026-12-08")
        self.assertEqual([(e["day"], e["title"], e["all_day"]) for e in result["events"]],
                         [("2026-12-07", "Первый", False), ("2026-12-08", "Отпуск", True), ("2026-12-08", "Второй", False)])
        self.assertEqual(result["by_day"], {"2026-12-07": 1, "2026-12-08": 2})

    def test_long_range_is_read_in_chunks(self) -> None:
        client, transport = client_with([envelope(calendar_result([])), envelope(calendar_result([]))])
        result = client.list_calendar_events("2026-12-01", "2026-12-20")
        positions = [call["body"]["params"]["Фильтр"]["d"][2]["d"] for call in transport.calls]
        self.assertEqual(positions, [[14, 20261201, "forward"], [6, 20261215, "forward"]])
        self.assertFalse(result["complete"])
        self.assertEqual(result["api"]["requests"], 2)

    def test_only_mine(self) -> None:
        hours = [
            event("x", "2026-12-07 08:00:00+03", "2026-12-07 09:00:00+03", "Дежурный", mine=False),
            event("y", "2026-12-07 10:00:00+03", "2026-12-07 11:00:00+03", "Свой"),
        ]
        client, _ = client_with([envelope(calendar_result([(20261207, hours, [])]))])
        result = client.list_calendar_events("2026-12-07", only_mine=True)
        self.assertEqual([e["id"] for e in result["events"]], ["y"])

    def test_validation(self) -> None:
        client, transport = client_with([])
        for args in (("2026-12-08", "2026-12-07"), ("2026-12-01", "2027-02-01"), ("07.12.2026",)):
            with self.assertRaises(ValueError):
                client.list_calendar_events(*args)
        self.assertEqual(transport.calls, [])

    def test_unexpected_answer_is_an_api_error(self) -> None:
        client, _ = client_with([envelope({"nothing": True})])
        with self.assertRaises(SabyApiError):
            client.list_calendar_events("2026-12-07")


class GuardTests(unittest.TestCase):
    def test_write_method_never_hits_the_transport(self) -> None:
        client, transport = client_with([])
        with self.assertRaises(SabyApiError) as caught:
            client.call("СБИС.ЗаписатьДокумент", {"Документ": {}})
        self.assertIn("Refused method", str(caught.exception))
        self.assertEqual(transport.calls, [])

    def test_allowlist_is_read_only(self) -> None:
        self.assertEqual(
            READ_ONLY_METHODS,
            {
                "СБИС.Аутентифицировать",
                "СБИС.ОтправитьКодАутентификации",
                "СБИС.ПодтвердитьВход",
                "СБИС.СписокЗадач",
                "СБИС.ПрочитатьДокумент",
                "СБИС.СписокИзменений",
                "Задача.Список",
                "Веха.СписокВех",
                "MessageDialogs.List",
                "EventAggregator.EventListDayDynamic",
            },
        )
        for name in READ_ONLY_METHODS:
            self.assertNotIn("Записать", name)
            self.assertNotIn("Удалить", name)
            self.assertNotIn("Выполнить", name)

    def test_registered_tools_are_read_only(self) -> None:
        tools = {tool.name: tool for tool in server.mcp._tool_manager.list_tools()}
        self.assertEqual(
            set(tools),
            {
                "list_my_tasks",
                "list_milestones",
                "list_unread_dialogs",
                "list_calendar_events",
                "get_task",
                "list_completed_today",
                "auth_status",
                "send_auth_code",
                "confirm_auth_code",
            },
        )
        self.assertIn("status", tools["list_my_tasks"].parameters["properties"])
        self.assertIn("limit", tools["list_my_tasks"].parameters["properties"])
        self.assertIn("milestone", tools["list_my_tasks"].parameters["properties"])
        self.assertIn("include_all", tools["list_my_tasks"].parameters["properties"])
        for name in ("folder", "with_last_comment", "commented_since"):
            self.assertIn(name, tools["list_my_tasks"].parameters["properties"])
        self.assertIn("snippet_chars", tools["list_unread_dialogs"].parameters["properties"])
        self.assertIn("date_from", tools["list_calendar_events"].parameters["properties"])
        self.assertIn("date_from", tools["list_milestones"].parameters["properties"])
        self.assertTrue(tools["list_milestones"].annotations.read_only_hint)
        self.assertIn("task_id", tools["get_task"].parameters["properties"])
        self.assertIn("since", tools["list_completed_today"].parameters["properties"])
        self.assertIn("code", tools["confirm_auth_code"].parameters["properties"])
        for name in ("list_my_tasks", "list_milestones", "list_unread_dialogs", "list_calendar_events", "get_task", "list_completed_today", "auth_status"):
            self.assertTrue(tools[name].annotations.read_only_hint)
            self.assertFalse(tools[name].annotations.destructive_hint)
        for name in ("send_auth_code", "confirm_auth_code"):
            self.assertFalse(tools[name].annotations.read_only_hint)
            self.assertFalse(tools[name].annotations.destructive_hint)

    def test_tool_error_includes_the_auth_message(self) -> None:
        server.set_client(None)
        env = {key: value for key, value in os.environ.items() if not key.startswith("SABY_")}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ToolError) as caught:
                asyncio.run(server.mcp.call_tool("list_my_tasks", {}))
        text = str(caught.exception)
        self.assertIn("SABY_LOGIN", text)
        self.assertIn("SABY_PASSWORD", text)
        server.set_client(None)

    def test_tool_call_returns_parsed_json_text(self) -> None:
        transport = ScriptedTransport(
            [envelope({"Документ": [document()], "Навигация": {"ЕстьЕще": "Нет"}})]
        )
        client = SabyClient(config(), transport)
        client.session_id = "sid"
        server.set_client(client)
        try:
            result = asyncio.run(server.mcp.call_tool("get_task", {"task_id": "doc-1"}))
        finally:
            server.set_client(None)
        self.assertFalse(result.is_error)
        self.assertIn("Починить отчёт", result.content[0].text)
        self.assertIn("смотрю логи", result.content[0].text)


PENDING_SESSION = "pending-session-secret"
PENDING_IDENTIFIER = "vldn_type(auth)_old"
MASKED_PHONE = "+7 *** ** 12"


def twofa_error(
    *,
    identifier: str = PENDING_IDENTIFIER,
    session: str = PENDING_SESSION,
    phone: str = MASKED_PHONE,
    message: str = "Код будет отправлен",
    status: int = 200,
    send_method: str = "СБИС.ОтправитьКодАутентификации",
    check_method: str = "СБИС.ПодтвердитьВход",
) -> tuple[int, Any]:
    return (
        status,
        {
            "jsonrpc": "2.0",
            "error": {
                "code": -32000,
                "message": "Требуется подтверждение действия",
                "data": {
                    "classid": "{00000000-0000-0000-0000-1FA000001002}",
                    "addinfo": {
                        "Сообщение": message,
                        "Телефон": phone,
                        "Идентификатор": identifier,
                        "МетодОтправкиКодаПодтверждения": send_method,
                        "МетодПроверкиКодаИсключения": check_method,
                        "ИдентификаторСессии": session,
                    },
                },
            },
            "id": 1,
        },
    )


class SmsAuthTests(unittest.TestCase):
    def test_task_tool_sends_one_code_and_names_the_next_step(self) -> None:
        transport = ScriptedTransport(
            [twofa_error(status=500), envelope("vldn_type(auth)_new")]
        )
        client = SabyClient(config(), transport)
        with self.assertRaises(SabyCodeRequired) as caught:
            client.list_my_tasks_legacy(limit=1)
        text = str(caught.exception)
        self.assertIn("confirm_auth_code", text)
        self.assertIn(MASKED_PHONE, text)
        self.assertIn("send_auth_code", text)
        self.assertNotIn(PENDING_SESSION, text)
        self.assertNotIn(PENDING_IDENTIFIER, text)
        self.assertNotIn("vldn_type(auth)_new", text)
        self.assertNotIn("secret-pass", text)
        self.assertEqual(len(transport.calls), 2)
        auth, send = transport.calls
        self.assertEqual(auth["body"]["method"], "СБИС.Аутентифицировать")
        self.assertNotIn("X-SBISSessionID", auth["headers"])
        self.assertEqual(send["url"], "https://online.saby.ru/auth/service/")
        self.assertEqual(send["body"]["method"], "СБИС.ОтправитьКодАутентификации")
        self.assertEqual(send["body"]["params"], {"Идентификатор": PENDING_IDENTIFIER})
        self.assertNotIn("Параметр", send["body"]["params"])
        self.assertEqual(send["headers"]["X-SBISSessionID"], PENDING_SESSION)
        self.assertNotIn("secret-pass", json.dumps(send["body"]))
        status = client.auth_status()
        self.assertFalse(status["logged_in"])
        self.assertTrue(status["code_required"])
        self.assertEqual(status["phone"], MASKED_PHONE)
        self.assertTrue(status["code_sent"])
        self.assertNotIn(PENDING_SESSION, json.dumps(status))
        with self.assertRaises(SabyCodeRequired):
            client.get_task("doc-1")
        self.assertEqual(len(transport.calls), 2)

    def test_resend_replaces_the_identifier_and_confirm_uses_it(self) -> None:
        transport = ScriptedTransport(
            [
                twofa_error(),
                envelope("vldn_type(auth)_new"),
                envelope("vldn_type(auth)_newer"),
                envelope("sid-after-confirm"),
                envelope({"Документ": [document()], "Навигация": {"ЕстьЕще": "Нет"}}),
            ]
        )
        client = SabyClient(config(), transport)
        with self.assertRaises(SabyCodeRequired):
            client.list_my_tasks_legacy(limit=1)
        resent = client.send_auth_code()
        self.assertTrue(resent["sent"])
        self.assertEqual(resent["phone"], MASKED_PHONE)
        self.assertNotIn(PENDING_SESSION, json.dumps(resent))
        resend = transport.calls[2]
        self.assertEqual(resend["body"]["params"], {"Идентификатор": "vldn_type(auth)_new"})
        self.assertEqual(resend["headers"]["X-SBISSessionID"], PENDING_SESSION)
        self.assertNotIn("Параметр", resend["body"]["params"])
        confirmed = client.confirm_auth_code("12 34-56")
        self.assertEqual(confirmed, {"ok": True, "logged_in": True, "code_required": False})
        confirm = transport.calls[3]
        self.assertEqual(confirm["url"], "https://online.saby.ru/auth/service/")
        self.assertEqual(confirm["body"]["method"], "СБИС.ПодтвердитьВход")
        self.assertEqual(
            confirm["body"]["params"],
            {"Идентификатор": "vldn_type(auth)_newer", "Код": "123456"},
        )
        self.assertEqual(confirm["headers"]["X-SBISSessionID"], PENDING_SESSION)
        result = client.list_my_tasks_legacy(limit=1)
        self.assertEqual(result["count"], 1)
        self.assertEqual(transport.calls[4]["headers"]["X-SBISSessionID"], "sid-after-confirm")
        self.assertEqual(transport.calls[4]["body"]["method"], "СБИС.СписокЗадач")
        self.assertNotIn("sid-after-confirm", json.dumps(result))
        self.assertTrue(client.auth_status()["logged_in"])

    def test_confirm_without_a_string_result_keeps_the_challenge_session(self) -> None:
        transport = ScriptedTransport(
            [
                twofa_error(),
                envelope("vldn_type(auth)_new"),
                envelope(None),
                envelope({"Документ": [], "Навигация": {"ЕстьЕще": "Нет"}}),
            ]
        )
        client = SabyClient(config(), transport)
        with self.assertRaises(SabyCodeRequired):
            client.list_my_tasks_legacy(limit=1)
        client.confirm_auth_code("1234")
        client.list_my_tasks_legacy(limit=1)
        self.assertEqual(transport.calls[3]["headers"]["X-SBISSessionID"], PENDING_SESSION)

    def test_wrong_code_keeps_the_challenge_and_hides_secrets(self) -> None:
        transport = ScriptedTransport(
            [
                twofa_error(),
                envelope("vldn_type(auth)_new"),
                (
                    200,
                    {
                        "jsonrpc": "2.0",
                        "error": {
                            "code": -32000,
                            "message": "неверный код 123456 " + PENDING_SESSION,
                            "data": {"addinfo": {"ИдентификаторСессии": PENDING_SESSION}},
                        },
                        "id": 1,
                    },
                ),
            ]
        )
        client = SabyClient(config(), transport)
        with self.assertRaises(SabyCodeRequired):
            client.list_my_tasks_legacy(limit=1)
        with self.assertRaises(SabyAuthError) as caught:
            client.confirm_auth_code("123456")
        text = str(caught.exception)
        self.assertIn("rejected the confirmation code", text)
        self.assertIn("send_auth_code", text)
        self.assertNotIn("123456", text)
        self.assertNotIn(PENDING_SESSION, text)
        self.assertNotIn("vldn_type(auth)_new", text)
        self.assertNotIn("secret-pass", text)
        self.assertTrue(client.auth_status()["code_required"])
        self.assertIsNone(client.session_id)

    def test_unknown_sms_method_is_not_called(self) -> None:
        transport = ScriptedTransport(
            [twofa_error(send_method="СБИС.ЗаписатьДокумент")]
        )
        client = SabyClient(config(), transport)
        with self.assertRaises(SabyAuthError) as caught:
            client.list_my_tasks_legacy(limit=1)
        self.assertIn("does not call", str(caught.exception))
        self.assertEqual(len(transport.calls), 1)
        self.assertNotIn(PENDING_SESSION, str(caught.exception))

    def test_send_without_a_challenge_starts_login(self) -> None:
        transport = ScriptedTransport([twofa_error(), envelope("vldn_type(auth)_new")])
        client = SabyClient(config(), transport)
        result = client.send_auth_code()
        self.assertTrue(result["code_required"])
        self.assertTrue(result["sent"])
        self.assertEqual(result["phone"], MASKED_PHONE)
        self.assertEqual(len(transport.calls), 2)

    def test_send_stores_a_session_when_sms_is_not_required(self) -> None:
        transport = ScriptedTransport([envelope("sid-direct")])
        client = SabyClient(config(), transport)
        result = client.send_auth_code()
        self.assertTrue(result["logged_in"])
        self.assertFalse(result["sent"])
        self.assertNotIn("sid-direct", json.dumps(result))
        self.assertEqual(client.session_id, "sid-direct")

    def test_confirm_before_login_explains_the_order(self) -> None:
        client = SabyClient(config(), ScriptedTransport([]))
        with self.assertRaises(SabyAuthError) as caught:
            client.confirm_auth_code("1234")
        self.assertIn("send_auth_code", str(caught.exception))

    def test_code_must_be_digits(self) -> None:
        client = SabyClient(config(), ScriptedTransport([]))
        with self.assertRaises(ValueError):
            client.confirm_auth_code("12ab")
        with self.assertRaises(ValueError):
            client.confirm_auth_code("   ")

    def test_tool_error_tells_the_client_to_ask_for_the_code(self) -> None:
        transport = ScriptedTransport([twofa_error(), envelope("vldn_type(auth)_new")])
        client = SabyClient(config(), transport)
        server.set_client(client)
        try:
            with self.assertRaises(ToolError) as caught:
                asyncio.run(server.mcp.call_tool("list_my_tasks", {"limit": 1}))
        finally:
            server.set_client(None)
        text = str(caught.exception)
        self.assertIn("Ask the user", text)
        self.assertIn("confirm_auth_code", text)
        self.assertIn(MASKED_PHONE, text)
        self.assertNotIn(PENDING_SESSION, text)
        self.assertNotIn("secret-pass", text)


class SessionFileTests(unittest.TestCase):
    def test_roundtrip_permissions_and_reload_skips_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session"
            store = server.SessionStore(path)
            store.save("sid-stored")
            self.assertEqual(store.load(), "sid-stored")
            if os.name == "posix":
                self.assertTrue(path.read_bytes().startswith(server.PLAIN_SESSION_PREFIX))
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            transport = ScriptedTransport(
                [envelope({"Документ": [document()], "Навигация": {"ЕстьЕще": "Нет"}})]
            )
            client = SabyClient(config(), transport, session_store=store)
            result = client.list_my_tasks_legacy(limit=1)
            self.assertEqual(result["tasks"][0]["id"], "doc-1")
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(transport.calls[0]["headers"]["X-SBISSessionID"], "sid-stored")
            self.assertNotIn("sid-stored", json.dumps(client.auth_status()))
            store.clear()
            self.assertFalse(path.exists())
            self.assertIsNone(store.load())

    def test_sms_challenge_is_not_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session"
            store = server.SessionStore(path)
            transport = ScriptedTransport([twofa_error(), envelope("vldn_type(auth)_new")])
            client = SabyClient(config(), transport, session_store=store)
            with self.assertRaises(SabyCodeRequired):
                client.list_my_tasks_legacy(limit=1)
            self.assertFalse(path.exists())
            self.assertIsNone(client.session_id)

    def test_confirm_persists_the_session_for_the_next_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session"
            store = server.SessionStore(path)
            transport = ScriptedTransport(
                [twofa_error(), envelope("vldn_type(auth)_new"), envelope("sid-confirmed")]
            )
            client = SabyClient(config(), transport, session_store=store)
            with self.assertRaises(SabyCodeRequired):
                client.list_my_tasks_legacy(limit=1)
            client.confirm_auth_code("9999")
            self.assertEqual(store.load(), "sid-confirmed")
            self.assertNotIn("sid-confirmed", json.dumps(client.auth_status()))
            follow = ScriptedTransport(
                [envelope({"Документ": [], "Навигация": {"ЕстьЕще": "Нет"}})]
            )
            revived = SabyClient(config(), follow, session_store=server.SessionStore(path))
            revived.list_my_tasks_legacy(limit=1)
            self.assertEqual(follow.calls[0]["headers"]["X-SBISSessionID"], "sid-confirmed")
            self.assertEqual(follow.calls[0]["body"]["method"], "СБИС.СписокЗадач")

    def test_null_confirm_result_persists_the_challenge_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session"
            store = server.SessionStore(path)
            transport = ScriptedTransport(
                [twofa_error(), envelope("vldn_type(auth)_new"), envelope(None)]
            )
            client = SabyClient(config(), transport, session_store=store)
            with self.assertRaises(SabyCodeRequired):
                client.list_my_tasks_legacy(limit=1)
            client.confirm_auth_code("9999")
            self.assertEqual(store.load(), PENDING_SESSION)

    def test_expired_session_is_replaced_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session"
            store = server.SessionStore(path)
            store.save("sid-old")
            transport = ScriptedTransport(
                [
                    (401, "Not authorized"),
                    envelope("sid-new"),
                    envelope({"Документ": [], "Навигация": {"ЕстьЕще": "Нет"}}),
                ]
            )
            client = SabyClient(config(), transport, session_store=store)
            self.assertEqual(client.session_id, "sid-old")
            client.list_my_tasks_legacy(limit=1)
            self.assertEqual(store.load(), "sid-new")
            self.assertEqual(transport.calls[2]["headers"]["X-SBISSessionID"], "sid-new")

    def test_expired_session_then_sms_clears_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session"
            store = server.SessionStore(path)
            store.save("sid-old")
            transport = ScriptedTransport(
                [(401, "Not authorized"), twofa_error(), envelope("vldn_type(auth)_new")]
            )
            client = SabyClient(config(), transport, session_store=store)
            with self.assertRaises(SabyCodeRequired) as caught:
                client.list_my_tasks_legacy(limit=1)
            self.assertIn("confirm_auth_code", str(caught.exception))
            self.assertFalse(path.exists())
            self.assertIsNone(store.load())
            self.assertTrue(client.auth_status()["code_required"])

    def test_custom_protector_hides_the_id_and_roundtrips(self) -> None:
        def protect(data: bytes) -> bytes:
            return bytes(byte ^ 0xA5 for byte in data)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session"
            store = server.SessionStore(path, protect=protect, unprotect=protect)
            store.save("sid-hidden-value")
            raw = path.read_bytes()
            self.assertTrue(raw.startswith(server.DPAPI_SESSION_PREFIX))
            self.assertNotIn(b"sid-hidden-value", raw)
            self.assertEqual(store.load(), "sid-hidden-value")

    def test_dpapi_file_is_refused_on_this_platform(self) -> None:
        if os.name == "nt":
            self.skipTest("Windows can decrypt a DPAPI session file.")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session"
            path.write_bytes(server.DPAPI_SESSION_PREFIX + b"not-the-session")
            store = server.SessionStore(path)
            with self.assertRaises(SabyAuthError) as caught:
                store.load()
            self.assertIn("DPAPI", str(caught.exception))
            self.assertNotIn("not-the-session", str(caught.exception))

    def test_session_path_from_env_and_defaults(self) -> None:
        custom = server.session_file_from_env({"SABY_SESSION_FILE": "~/saby-session"})
        self.assertEqual(custom, Path.home() / "saby-session")
        windows = server.default_session_path(
            {"LOCALAPPDATA": r"C:\Users\ivan\AppData\Local"},
            platform="win32",
            home=Path("/home/ivan"),
        )
        self.assertEqual(
            windows,
            Path(r"C:\Users\ivan\AppData\Local") / "saby-tasks-mcp" / "session",
        )
        linux = server.default_session_path(
            {"XDG_DATA_HOME": "/data"},
            platform="linux",
            home=Path("/home/ivan"),
        )
        self.assertEqual(linux, Path("/data/saby-tasks-mcp/session"))

    def test_dotenv_fills_gaps_and_does_not_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                "\n".join(
                    [
                        "# comment",
                        "SABY_LOGIN=from-file",
                        "export SABY_PASSWORD='from-file'",
                        'SABY_ACCOUNT="900"',
                        "SABY_MCP_TOKEN=already-set-should-stay",
                        "NOT A LINE",
                    ]
                ),
                encoding="utf-8",
            )
            env = {"SABY_LOGIN": "already", "SABY_MCP_TOKEN": ""}
            server.load_dotenv(path, env)
            self.assertEqual(env["SABY_LOGIN"], "already")
            self.assertEqual(env["SABY_PASSWORD"], "from-file")
            self.assertEqual(env["SABY_ACCOUNT"], "900")
            self.assertEqual(env["SABY_MCP_TOKEN"], "already-set-should-stay")


class HttpAuthTests(unittest.TestCase):
    def test_http_mode_refuses_a_missing_or_short_token(self) -> None:
        secret = "short-token-value"
        with self.assertRaises(SystemExit) as caught:
            server.activate([], {"SABY_MCP_TRANSPORT": "http", "SABY_MCP_TOKEN": secret})
        self.assertIn("SABY_MCP_TOKEN", str(caught.exception))
        self.assertNotIn(secret, str(caught.exception))
        with self.assertRaises(SystemExit):
            server.activate([], {"SABY_MCP_TRANSPORT": "http"})
        with self.assertRaises(SystemExit):
            server.activate([], {"SABY_MCP_TRANSPORT": "http", "SABY_MCP_TOKEN": "x" * 31})
        with self.assertRaises(SystemExit):
            server.activate([], {"SABY_MCP_TRANSPORT": "http", "SABY_MCP_TOKEN": ("y" * 32) + " z"})

    def test_defaults_and_flag_override(self) -> None:
        defaults = server.resolve_serve_settings([], {})
        self.assertEqual(defaults.transport, "stdio")
        self.assertEqual(defaults.host, "127.0.0.1")
        self.assertEqual(defaults.port, 8765)
        token = "a" * 32
        http = server.activate([], {"SABY_MCP_TRANSPORT": "streamable-http", "SABY_MCP_TOKEN": token})
        self.assertEqual(http.transport, "http")
        self.assertEqual(http.token, token)
        self.assertEqual(http.host, "127.0.0.1")
        self.assertEqual(http.port, 8765)
        overridden = server.activate(
            ["--transport", "stdio", "--host", "127.0.0.1", "--port", "9000"],
            {
                "SABY_MCP_TRANSPORT": "http",
                "SABY_MCP_HOST": "0.0.0.0",
                "SABY_MCP_PORT": "1",
                "SABY_MCP_TOKEN": token,
            },
        )
        self.assertEqual(overridden.transport, "stdio")
        self.assertEqual(overridden.host, "127.0.0.1")
        self.assertEqual(overridden.port, 9000)
        self.assertNotIn(token, repr(overridden))

    def test_token_compare(self) -> None:
        good = "b" * 40
        self.assertTrue(server.token_matches(good, good))
        self.assertFalse(server.token_matches(good, "c" * 40))
        self.assertFalse(server.token_matches(good, good + "x"))
        self.assertFalse(server.token_matches("", good))
        self.assertFalse(server.token_matches("Bearer " + good, good))

    def test_bearer_middleware_rejects_and_accepts(self) -> None:
        token = "d" * 32
        seen: list[str] = []

        async def ok_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            del receive
            seen.append(scope["path"])
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        app = server.BearerTokenMiddleware(ok_app, token)

        async def statuses() -> list[tuple[int, str]]:
            found = []
            for headers in (
                {},
                {"authorization": "Basic " + token},
                {"authorization": "Bearer " + ("e" * 32)},
                {"authorization": "Bearer " + token},
            ):
                found.append(await _asgi_status(app, headers))
            return found

        results = asyncio.run(statuses())
        self.assertEqual([item[0] for item in results], [401, 401, 401, 204])
        self.assertIn("Bearer", results[0][1])
        self.assertNotIn("resource_metadata", results[0][1])
        self.assertEqual(seen, ["/mcp"])
        self.assertNotIn(token, repr(app))

    def test_streamable_app_requires_the_bearer_on_the_mcp_path(self) -> None:
        from starlette.testclient import TestClient

        token = "f" * 48
        app = server.build_http_app(token, host="127.0.0.1", allowed_hosts=[])
        paths = [getattr(route, "path", None) for route in app.routes]
        self.assertIn("/mcp", paths)
        with TestClient(app) as client:
            denied = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            self.assertEqual(denied.status_code, 401)
            self.assertIn("Bearer", denied.headers.get("www-authenticate", ""))
            self.assertNotIn("resource_metadata", denied.headers.get("www-authenticate", ""))
            wrong = client.get(
                "/not-a-route",
                headers={"Authorization": "Bearer " + ("g" * 48)},
            )
            self.assertEqual(wrong.status_code, 401)
            opened = client.get("/not-a-route", headers={"Authorization": "Bearer " + token})
            self.assertEqual(opened.status_code, 404)

    def test_tunnel_host_is_allowed_until_an_allowlist_is_set(self) -> None:
        from mcp.server.transport_security import TransportSecurityMiddleware
        from starlette.requests import Request

        def request_for(host: str) -> Request:
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/mcp",
                "raw_path": b"/mcp",
                "query_string": b"",
                "headers": [
                    (b"host", host.encode("ascii")),
                    (b"content-type", b"application/json"),
                ],
                "client": ("127.0.0.1", 1),
                "server": ("127.0.0.1", 8765),
            }
            return Request(scope)

        async def check() -> tuple[Any, Any, Any]:
            open_gate = TransportSecurityMiddleware(server.transport_security_for([]))
            closed = TransportSecurityMiddleware(
                server.transport_security_for(["xyz.trycloudflare.com"])
            )
            tunnel = await open_gate.validate_request(
                request_for("xyz.trycloudflare.com"), is_post=True
            )
            allowed = await closed.validate_request(
                request_for("xyz.trycloudflare.com"), is_post=True
            )
            rejected = await closed.validate_request(request_for("evil.example"), is_post=True)
            return tunnel, allowed, rejected

        tunnel, allowed, rejected = asyncio.run(check())
        self.assertIsNone(tunnel)
        self.assertIsNone(allowed)
        self.assertIsNotNone(rejected)
        self.assertEqual(rejected.status_code, 421)


async def _asgi_status(app: Any, headers: dict[str, str]) -> tuple[int, str]:
    status: dict[str, Any] = {}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status["code"] = message["status"]
            pairs = []
            for key, value in message.get("headers", []):
                pairs.append(key.decode("latin-1") + ": " + value.decode("latin-1"))
            status["headers"] = "\n".join(pairs)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": [(key.encode("latin-1"), value.encode("latin-1")) for key, value in headers.items()],
        "client": ("127.0.0.1", 9),
        "server": ("127.0.0.1", 8765),
    }
    await app(scope, receive, send)
    return int(status["code"]), str(status.get("headers", ""))


if __name__ == "__main__":
    unittest.main()
