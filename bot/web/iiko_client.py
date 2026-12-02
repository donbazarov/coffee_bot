"""Клиент iikoServer API (iikoOffice) — тонкая обёртка над HTTP/XML.

Модуль намеренно не зависит ни от FastAPI, ни от SQLAlchemy: только стандартная
библиотека. Это точка расширения для другой POS/HRM-системы — достаточно
повторить интерфейс `IikoServerClient` (см. `docs/iiko-sync.md`, раздел для
разработчиков), не трогая доменную логику `bot/web/iiko_sync.py`.

Важное правило лицензий iiko: каждая сессия — это занятый слот лицензии, поэтому
`logout` вызывается всегда, в `finally`-семантике контекстного менеджера:

    with IikoServerClient(url, login, password) as client:
        client.get_employees()
    # здесь токен уже погашен, даже если внутри было исключение

Формат ответов — XML (`xml.etree.ElementTree`), авторизация — sha1-хеш пароля
(сам пароль по сети не ходит).
"""

from __future__ import annotations

import hashlib
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any

# Таймаут одного запроса: расписание за месяц на медленном сервере iiko
# укладывается в 20 с, но «зависшее» соединение не должно держать поток.
DEFAULT_TIMEOUT = 20
# Ограничение текста ошибки: ответ iiko иногда содержит целую HTML-страницу.
MAX_ERROR_TEXT = 500
# Согласование формата. iikoServer строго проверяет `Accept` не на всех путях:
# `/api/auth` и `/api/logout` отдают text/plain и на `Accept: application/xml`
# отвечают 406 Not Acceptable. `*/*` принимает любой ответ, а XML-эндпоинты
# всё равно возвращают XML — разбор ниже на заголовок не завязан.
_ACCEPT = "*/*"


class IikoApiError(RuntimeError):
    """Ошибка iikoServer API: сети, HTTP-статуса или разбора XML.

    Текст исключения показывается администратору в журнале синхронизации
    (`iiko_sync_log.details` / `iiko_shift_links.last_error`), поэтому он
    человекочитаемый и обрезан по длине.
    """


class IikoServerClient:
    """Клиент iikoServer API с гарантированным освобождением лицензии.

    Параметры:
        server_url — адрес до `/resto`, например `https://host:443/resto`;
        login      — логин учётной записи iikoOffice;
        password   — пароль в открытом виде (хешируется здесь же);
        timeout    — таймаут одного HTTP-запроса, секунды.
    """

    def __init__(self, server_url: str, login: str, password: str,
                 timeout: int = DEFAULT_TIMEOUT) -> None:
        self.server_url = str(server_url or "").strip().rstrip("/")
        self.login = str(login or "").strip()
        self.password = str(password or "")
        self.timeout = int(timeout)
        self.token: str | None = None

    # --- контекстный менеджер (лицензии) ----------------------------------- #

    def __enter__(self) -> "IikoServerClient":
        self.authorize()
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        # Выход из системы не должен подменять исходное исключение: сеть могла
        # упасть ровно так же, как и на основном запросе.
        self.logout()

    def authorize(self) -> str:
        """`GET /api/auth` → токен сессии. Пароль уходит только sha1-хешем."""
        if not (self.server_url and self.login and self.password):
            raise IikoApiError("Не заполнены адрес сервера, логин или пароль iiko")
        password_hash = hashlib.sha1(self.password.encode("utf-8")).hexdigest()
        body = self._request("/api/auth", {"login": self.login, "pass": password_hash})
        token = body.strip()
        if not token:
            raise IikoApiError("iikoServer не вернул токен авторизации")
        self.token = token
        return token

    def logout(self) -> None:
        """`GET /api/logout` — освобождает слот лицензии. Ошибки игнорируются."""
        token, self.token = self.token, None
        if not token:
            return
        try:
            self._request("/api/logout", {"key": token})
        except IikoApiError:
            pass

    # --- чтение справочников ----------------------------------------------- #

    def get_departments(self) -> list[dict[str, Any]]:
        """Подразделения корпорации.

        iikoServer отдаёт их как `<corporateItemDto>` внутри `<corporateItemDtoes>`
        (в старых сборках — тег `<department>`), причём в списке лежат ещё
        корневые корпорации и юрлица. Берём только записи
        `type == "DEPARTMENT"`, а если типа в ответе нет вовсе — все элементы с
        непустыми `id` и `name`.
        """
        root = self._get_xml("/api/corporation/departments")
        items = _items(root, "corporateItemDto") or _items(root, "department")
        departments: list[dict[str, Any]] = []
        for item in items:
            item_id = _text(item, "id")
            name = _text(item, "name")
            if not item_id or not name:
                continue
            departments.append({
                "id": item_id,
                "name": name,
                "code": _text(item, "code"),
                "type": _text(item, "type"),
                "deleted": _bool(_text(item, "deleted")),
            })
        typed = [item for item in departments
                 if str(item["type"]).strip().upper() == "DEPARTMENT"]
        return typed or departments

    def get_employees(self) -> list[dict[str, Any]]:
        root = self._get_xml("/api/employees")
        return [
            {
                "id": _text(item, "id"),
                "code": _text(item, "code"),
                "name": _text(item, "name"),
                "cardNumber": _text(item, "cardNumber", "card_number"),
                "mainRoleId": _text(item, "mainRoleId", "main_role_id"),
                "deleted": _bool(_text(item, "deleted")),
            }
            for item in _items(root, "employee")
            if _text(item, "id")
        ]

    def get_roles(self) -> list[dict[str, Any]]:
        root = self._get_xml("/api/employees/roles")
        roles = [
            {"id": _text(item, "id"), "code": _text(item, "code"),
             "name": _text(item, "name"), "deleted": _bool(_text(item, "deleted"))}
            for item in _items(root, "role")
            if _text(item, "id")
        ]
        return [role for role in roles if not role["deleted"]]

    def get_schedule_types(self) -> list[dict[str, Any]]:
        root = self._get_xml("/api/employees/schedule/types")
        return [
            {
                "id": _text(item, "id"),
                "code": _text(item, "code"),
                "name": _text(item, "name"),
                "startTime": _text(item, "startTime", "start_time"),
                "lengthMinutes": _int(_text(item, "lengthMinutes", "length_minutes")),
                "tariff": _float(_text(item, "tariff")),
                "comment": _text(item, "comment"),
                "deleted": _bool(_text(item, "deleted")),
            }
            for item in _items(root, "scheduleType")
            if _text(item, "id")
        ]

    def get_schedule(self, date_from: date, date_to: date) -> list[dict[str, Any]]:
        """Смены за период `[date_from, date_to)`: `to` — до 00:00 этой даты.

        За один день `(day, day)` iikoServer отдаёт пустой список, поэтому
        запрашивайте `(day, day + timedelta(days=1))` (см. `iiko_sync.sync_day`).
        """
        root = self._get_xml("/api/employees/schedule",
                             {"from": date_from.isoformat(), "to": date_to.isoformat()})
        return [
            {
                "id": _text(item, "id"),
                "employeeId": _text(item, "employeeId", "employee_id"),
                "roleId": _text(item, "roleId", "role_id"),
                "departmentId": _text(item, "departmentId", "department_id"),
                "scheduleTypeId": _text(item, "scheduleTypeId", "schedule_type_id"),
                "scheduleTypeCode": _text(item, "scheduleTypeCode", "schedule_type_code"),
                "dateFrom": _text(item, "dateFrom", "date_from"),
                "dateTo": _text(item, "dateTo", "date_to"),
                "nonPaidMinutes": _int(_text(item, "nonPaidMinutes", "non_paid_minutes")),
            }
            for item in _items(root, "schedule")
            if _text(item, "id")
        ]

    # --- запись расписания -------------------------------------------------- #

    def create_shift(self, employee_id: str, role_id: str, department_id: str,
                     schedule_type_id: str, schedule_type_code: str,
                     date_from_iso: str, date_to_iso: str,
                     non_paid_minutes: int = 0) -> str:
        """Создаёт смену и возвращает её `id` в iiko."""
        body = self._shift_xml(
            employee_id=employee_id, role_id=role_id, department_id=department_id,
            schedule_type_id=schedule_type_id, schedule_type_code=schedule_type_code,
            date_from_iso=date_from_iso, date_to_iso=date_to_iso,
            non_paid_minutes=non_paid_minutes,
        )
        answer = self._post_xml("/api/employees/schedule/create", body)
        shift_id = _response_id(answer)
        if not shift_id:
            raise IikoApiError(f"iikoServer не вернул id созданной смены: {_short(answer)}")
        return shift_id

    def update_shift(self, shift_id: str, employee_id: str, role_id: str,
                     department_id: str, schedule_type_id: str, schedule_type_code: str,
                     date_from_iso: str, date_to_iso: str,
                     non_paid_minutes: int = 0) -> None:
        """Перезаписывает существующую смену целиком (по её `id`)."""
        body = self._shift_xml(
            employee_id=employee_id, role_id=role_id, department_id=department_id,
            schedule_type_id=schedule_type_id, schedule_type_code=schedule_type_code,
            date_from_iso=date_from_iso, date_to_iso=date_to_iso,
            non_paid_minutes=non_paid_minutes, shift_id=shift_id,
        )
        self._post_xml("/api/employees/schedule/update", body)

    def delete_shift(self, shift_id: str) -> None:
        """Удаляет смену по `id`."""
        schedule = ET.Element("schedule")
        ET.SubElement(schedule, "id").text = str(shift_id)
        self._post_xml("/api/employees/schedule/delete", _xml_bytes(schedule))

    # --- внутреннее --------------------------------------------------------- #

    def _shift_xml(self, *, employee_id: str, role_id: str, department_id: str,
                   schedule_type_id: str, schedule_type_code: str,
                   date_from_iso: str, date_to_iso: str,
                   non_paid_minutes: int, shift_id: str | None = None) -> bytes:
        schedule = ET.Element("schedule")
        if shift_id:
            ET.SubElement(schedule, "id").text = str(shift_id)
        for tag, value in (
            ("employeeId", employee_id), ("roleId", role_id),
            ("departmentId", department_id), ("scheduleTypeId", schedule_type_id),
            ("scheduleTypeCode", schedule_type_code),
            ("dateFrom", date_from_iso), ("dateTo", date_to_iso),
            ("nonPaidMinutes", str(int(non_paid_minutes or 0))),
        ):
            ET.SubElement(schedule, tag).text = str(value or "")
        return _xml_bytes(schedule)

    def _get_xml(self, path: str, params: dict[str, Any] | None = None) -> ET.Element:
        body = self._request(path, self._with_key(params))
        try:
            return ET.fromstring(body)
        except ET.ParseError as error:
            raise IikoApiError(
                f"iikoServer вернул не XML по {path}: {_short(body)}"
            ) from error

    def _post_xml(self, path: str, payload: bytes) -> str:
        return self._request(path, self._with_key(None), data=payload)

    def _with_key(self, params: dict[str, Any] | None) -> dict[str, Any]:
        if self.token is None:
            raise IikoApiError("Нет активной сессии iiko: сначала authorize()")
        return {**(params or {}), "key": self.token}

    def _request(self, path: str, params: dict[str, Any],
                 data: bytes | None = None) -> str:
        url = f"{self.server_url}{path}"
        query = urllib.parse.urlencode({key: value for key, value in params.items()
                                        if value is not None})
        if query:
            url = f"{url}?{query}"
        headers = {"Accept": _ACCEPT}
        if data is not None:
            headers["Content-Type"] = "application/xml; charset=utf-8"
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                detail = error.read().decode("utf-8", "replace")
            except OSError:
                pass
            raise IikoApiError(
                f"iikoServer {error.code} на {path}: {_short(detail) or error.reason}"
            ) from error
        except urllib.error.URLError as error:
            raise IikoApiError(f"Нет связи с iikoServer ({path}): {error.reason}") from error
        except TimeoutError as error:
            raise IikoApiError(f"iikoServer не ответил за {self.timeout} с ({path})") from error


# --- разбор XML ------------------------------------------------------------ #

def _items(root: ET.Element, tag: str) -> list[ET.Element]:
    """Элементы списка: `<корень><tag>…` или `<корень><список><tag>…`."""
    direct = [child for child in root if child.tag == tag]
    if direct:
        return direct
    nested: list[ET.Element] = []
    for child in root:
        nested.extend(grand for grand in child if grand.tag == tag)
    return nested


def _text(element: ET.Element, *names: str) -> str:
    for name in names:
        found = element.find(name)
        if found is not None and found.text is not None:
            return found.text.strip()
    return ""


def _bool(value: str) -> bool:
    return str(value or "").strip().lower() in {"true", "1", "yes"}


def _int(value: Any) -> int:
    try:
        return int(float(str(value).replace(",", ".")))
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> float:
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def _xml_bytes(element: ET.Element) -> bytes:
    return ET.tostring(element, encoding="utf-8", xml_declaration=True)


def _response_id(answer: str) -> str:
    """`id` из ответа на создание смены: XML `<id>…</id>` или голый текст."""
    text = str(answer or "").strip()
    if not text:
        return ""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return text.splitlines()[0].strip()
    found = root.find(".//id")
    if found is not None and found.text:
        return found.text.strip()
    if root.tag == "id" and root.text:
        return root.text.strip()
    return ""


def _short(value: Any, limit: int = MAX_ERROR_TEXT) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else f"{text[:limit]}…"
