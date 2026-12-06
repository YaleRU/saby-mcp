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
import os
import unittest
from datetime import datetime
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
    SabyConfig,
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
        result = client.list_my_tasks(limit=5)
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
            client.list_my_tasks(limit=1)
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
            client.list_my_tasks(limit=1)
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
        result = client.list_my_tasks(limit=5)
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
            client.list_my_tasks(limit=5)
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
        result = client.list_my_tasks(limit=5)
        self.assertEqual(result["tasks"], [])
        self.assertEqual(transport.calls[2]["headers"]["X-SBISSessionID"], "sid-new")


class ListTests(unittest.TestCase):
    def test_request_and_parsed_fields(self) -> None:
        client, transport = client_with(
            [envelope({"Документ": [document()], "Навигация": {"ЕстьЕще": "Да", "РазмерСтраницы": "50"}})]
        )
        result = client.list_my_tasks(limit=5)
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
        result = client.list_my_tasks(limit=5)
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
        result = client.list_my_tasks(status="подписан", limit=5)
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
        result = client.list_my_tasks(status="7", limit=10)
        self.assertEqual([task["id"] for task in result["tasks"]], ["done"])

    def test_limit_validation(self) -> None:
        client, transport = client_with([])
        with self.assertRaises(ValueError):
            client.list_my_tasks(limit=0)
        with self.assertRaises(ValueError):
            client.list_my_tasks(limit=51)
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
                "СБИС.СписокЗадач",
                "СБИС.ПрочитатьДокумент",
                "СБИС.СписокИзменений",
            },
        )
        for name in READ_ONLY_METHODS:
            self.assertNotIn("Записать", name)
            self.assertNotIn("Удалить", name)
            self.assertNotIn("Выполнить", name)

    def test_registered_tools_are_read_only(self) -> None:
        tools = {tool.name: tool for tool in server.mcp._tool_manager.list_tools()}
        self.assertEqual(set(tools), {"list_my_tasks", "get_task", "list_completed_today"})
        self.assertIn("status", tools["list_my_tasks"].parameters["properties"])
        self.assertIn("limit", tools["list_my_tasks"].parameters["properties"])
        self.assertIn("task_id", tools["get_task"].parameters["properties"])
        self.assertIn("since", tools["list_completed_today"].parameters["properties"])
        for tool in tools.values():
            self.assertTrue(tool.annotations.read_only_hint)
            self.assertFalse(tool.annotations.destructive_hint)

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


if __name__ == "__main__":
    unittest.main()
