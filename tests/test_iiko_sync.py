"""Самопроверка модуля синхронизации с iiko (`bot/web/iiko_sync.py`).

Запускается без pytest — как обычный скрипт на временной базе SQLite:

    python tests/test_iiko_sync.py

Проверяется то, что легко сломать правкой и больно ловить в проде:
1. шифрование/дешифрование пароля iiko (Fernet) и отсутствие пароля в настройках;
2. выбор режима дня `pair`/`solo` и fallback `solo → any → pair`;
3. расчёт `dateFrom`/`dateTo` из типа смены iiko, а не из часов Crew Desk;
4. защита смен iiko с незнакомым типом от удаления и удаление «наших» смен;
5. полная автономность: при выключенном модуле/автосинке нет ни одного вызова;
6. идемпотентность схемы, сохранение матрицы и импорт истории в режиме `dry_run`;
7. изоляция спец-должностей в авто-подборе: стажёрские и `ШЕФ`-типы смен не
   достаются обычным бариста, `ВЫХ`/`СОБР`/`УТР/ПЕР` подбираются по маркерам;
8. `role_id` типа смены из истории (`iiko_schedule_types_cache.role_id`) имеет
   приоритет в авто-подборе: типы с одинаковыми полями, но разными `role_id`,
   расходятся строго по своим должностям;
9. точечное обновление должностей (`sync_employees_roles`) меняет только
   `users.iiko_*` и `iiko_roles_cache`, не задевая типы смен и матрицу.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, text

# Скрипт запускают и как `python tests/test_iiko_sync.py`, и через pytest —
# в обоих случаях корень репозитория должен быть в sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Консоль Windows по умолчанию не в UTF-8: без этого print с «→» падает.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from bot.web import iiko_client, iiko_sync, work_points  # noqa: E402

# Ключ шифрования — только для теста: в проде он берётся из ENCRYPTION_KEY или
# из файла в томе data/ (см. docs/iiko-sync.md).
os.environ.setdefault("ENCRYPTION_KEY", "St0wfNZ6vgoX8WjYyK9PXRRq4Gk6xZazmG85Z4EbyUw=")
os.environ.setdefault("WEB_TIMEZONE", "Europe/Moscow")

DAY = date(2026, 10, 23)
POINT = "uya"

_BOOTSTRAP = (
    """CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, iiko_id INTEGER,
        display_name TEXT, role TEXT NOT NULL DEFAULT 'barista',
        is_active INTEGER DEFAULT 1)""",
    """CREATE TABLE IF NOT EXISTS shift_types (
        id INTEGER PRIMARY KEY AUTOINCREMENT, start_time TIME NOT NULL,
        end_time TIME NOT NULL, point TEXT NOT NULL, name TEXT NOT NULL,
        shift_type TEXT NOT NULL, created_at DATETIME)""",
    """CREATE TABLE IF NOT EXISTS schedule (
        shift_id INTEGER PRIMARY KEY AUTOINCREMENT, shift_date DATE NOT NULL,
        iiko_id TEXT NOT NULL, shift_type_id INTEGER NOT NULL, created_at DATETIME,
        updated_at DATETIME, source TEXT, version INTEGER, is_active INTEGER)""",
    """CREATE TABLE IF NOT EXISTS web_shift_templates (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT,
        start_time TEXT, end_time TEXT, point TEXT, order_index INTEGER DEFAULT 0,
        is_morning INTEGER DEFAULT 0, is_evening INTEGER DEFAULT 0,
        is_overlap INTEGER DEFAULT 0, is_weekend INTEGER DEFAULT 0,
        created_at DATETIME, updated_at DATETIME)""",
    "CREATE TABLE IF NOT EXISTS web_app_settings (key TEXT PRIMARY KEY, "
    "value TEXT NOT NULL, updated_at DATETIME)",
)


@contextlib.contextmanager
def database():
    """Временная база со схемой графика и модуля (на каждый тест — своя)."""
    handle, path = tempfile.mkstemp(prefix="iiko-selftest-", suffix=".db")
    os.close(handle)
    engine = create_engine("sqlite:///" + path.replace("\\", "/"),
                           connect_args={"check_same_thread": False})
    try:
        with engine.begin() as connection:
            for ddl in _BOOTSTRAP:
                connection.execute(text(ddl))
        work_points.initialize_schema(engine)
        iiko_sync.initialize_schema(engine)
        yield engine
    finally:
        engine.dispose()
        with contextlib.suppress(OSError):
            os.unlink(path)


class FakeIikoClient:
    """Мок iikoServer: отдаёт заданное расписание и считает вызовы записи."""

    remote: list[dict] = []
    # Справочники для точечной синхронизации должностей (`sync_employees_roles`).
    roles: list[dict] = []
    employees: list[dict] = []

    def __init__(self, settings):
        self.settings = settings
        self.created: list[dict] = []
        self.updated: list[dict] = []
        self.deleted: list[str] = []
        self.calls = 0
        # Параметры каждого вызова get_schedule — чтобы тест ловил откат к
        # `(day, day)`, на котором iikoServer отдаёт пустой список.
        self.schedule_calls: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *info):
        return False

    def get_roles(self):
        self.calls += 1
        return list(self.roles)

    def get_employees(self):
        self.calls += 1
        return list(self.employees)

    def get_schedule(self, date_from, date_to):
        """Как iikoServer: период — полуинтервал `[date_from, date_to)`.

        Смена попадает в ответ, только если её локальная дата `dateFrom` лежит
        в полуинтервале; при `date_from == date_to` список всегда пуст. Именно
        поэтому `sync_day` обязан запрашивать `(day, day + 1 день)`.
        """
        self.calls += 1
        self.schedule_calls.append((date_from, date_to))
        zone = iiko_sync.app_timezone()
        result = []
        for row in self.remote:
            start_dt = iiko_sync._parse_iso(row.get("dateFrom"))
            if start_dt is None:
                continue
            day = start_dt.astimezone(zone).date()
            if date_from <= day < date_to:
                result.append(row)
        return result

    def create_shift(self, employee_id, role_id, department_id, schedule_type_id,
                     schedule_type_code, date_from_iso, date_to_iso, non_paid_minutes=0):
        self.created.append({"employee": employee_id, "type": schedule_type_id,
                             "from": date_from_iso, "to": date_to_iso})
        return "iiko-created"

    def update_shift(self, shift_id, *args, **kwargs):
        self.updated.append({"id": shift_id})

    def delete_shift(self, shift_id):
        self.deleted.append(shift_id)


def factory(fake: FakeIikoClient):
    """Фабрика клиента в том виде, в каком её принимают функции модуля."""
    return lambda settings: fake


def test_password_encryption(engine):
    seed(engine)
    stored = iiko_sync.read_settings(engine)[iiko_sync.KEY_PASSWORD]
    assert stored, "пароль должен сохраняться"
    assert "top-secret" not in stored, "пароль обязан храниться зашифрованным"
    assert iiko_sync.decrypt_password(stored) == "top-secret"
    assert iiko_sync.require_credentials(engine)[iiko_sync.KEY_DEPARTMENT] == "dep-1"
    print("  ok: пароль шифруется, расшифровывается и не отдаётся наружу")


def test_day_mode_and_fallback():
    morning = {"is_morning": True}
    evening = {"is_evening": True}
    assert iiko_sync.day_mode(morning, False, 2, 2) == "pair"
    assert iiko_sync.day_mode(morning, True, 2, 2) == "solo", "пересмен → одиночный тариф"
    assert iiko_sync.day_mode(morning, False, 1, 2) == "solo", "один утренний → одиночный"
    assert iiko_sync.day_mode(evening, False, 2, 1) == "solo", "один вечерний → одиночный"
    assert iiko_sync.day_mode(evening, False, 2, 2) == "pair"
    assert iiko_sync.day_mode({}, False, 2, 2) == "any"
    mapping = {(1, "pair", "role-1"): "type-pair",
               (1, "any", "role-2"): "type-any",
               (1, "solo", "role-3"): "type-solo"}
    assert iiko_sync.resolve_schedule_type(mapping, 1, "role-1", "solo") == "type-pair"
    assert iiko_sync.resolve_schedule_type(mapping, 1, "role-2", "solo") == "type-any"
    assert iiko_sync.resolve_schedule_type(mapping, 1, "role-3", "solo") == "type-solo"
    assert iiko_sync.resolve_schedule_type(mapping, 1, "role-1", "pair") == "type-pair"
    assert iiko_sync.resolve_schedule_type(mapping, 9, "role-1", "pair") is None
    print("  ok: pair/solo/any и fallback solo → any → pair")


def test_shift_window():
    zone = ZoneInfo("Europe/Moscow")
    start, end = iiko_sync.shift_window(
        DAY, {"start_time": "07:00", "length_minutes": 540}, zone)
    assert start == "2026-10-23T07:00:00+03:00", start
    assert end == "2026-10-23T16:00:00+03:00", end
    print("  ok: dateFrom/dateTo считаются из типа смены iiko")


def test_accept_header_matches_text_plain():
    """`/api/auth` отдаёт text/plain: `Accept: application/xml` приводит к 406."""
    seen: list[str] = []

    class DummyResponse:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> "DummyResponse":
            return self

        def __exit__(self, *info) -> bool:
            return False

    def fake_urlopen(request, timeout=None):
        seen.append(request.get_header("Accept") or request.headers.get("Accept") or "")
        if request.full_url.endswith("/api/auth?login=crewdesk&pass="
                                     + hashlib.sha1(b"pw").hexdigest()):
            return DummyResponse(b"token-123")
        return DummyResponse(b"<roles/>")

    original = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        with iiko_client.IikoServerClient("https://iiko.example/resto",
                                          "crewdesk", "pw") as client:
            assert client.token == "token-123"
            client._get_xml("/api/employees/roles")
    finally:
        urllib.request.urlopen = original
    assert seen and all(value == "*/*" for value in seen), seen
    # auth → роли → logout: все три запроса с одним и тем же Accept.
    assert len(seen) == 3, seen
    print("  ok: Accept = '*/*' — text/plain от /api/auth не даёт 406")


def test_departments_xml_shape():
    """Подразделения приходят как <corporateItemDto>, корпорации/юрлица отсекаются."""
    xml = """<corporateItemDtoes>
        <corporateItemDto><id>root</id><name>Корпорация</name><type>CORPORATION</type></corporateItemDto>
        <corporateItemDto><id>dep-1</id><name>Нефть</name><code>NEFT</code><type>DEPARTMENT</type></corporateItemDto>
        <corporateItemDto><id>dep-2</id><name>Декабристов</name><type>DEPARTMENT</type></corporateItemDto>
        <corporateItemDto><id>dep-3</id><name></name><type>DEPARTMENT</type></corporateItemDto>
    </corporateItemDtoes>"""
    client = iiko_client.IikoServerClient("https://iiko.example/resto", "login", "pw")
    client._get_xml = lambda *args, **kwargs: ET.fromstring(xml)
    departments = client.get_departments()
    assert [item["id"] for item in departments] == ["dep-1", "dep-2"], departments
    assert departments[0]["code"] == "NEFT"
    assert departments[0]["type"] == "DEPARTMENT"
    # Старый формат <department> и ответ без type: отдаём всё с id и name.
    legacy = ("<departments><department><id>d1</id><name>Точка</name></department>"
              "<department><id></id><name>Без id</name></department></departments>")
    client._get_xml = lambda *args, **kwargs: ET.fromstring(legacy)
    assert [item["id"] for item in client.get_departments()] == ["d1"]
    print("  ok: подразделения парсятся из corporateItemDto и фильтруются по type")


def test_normalize_days_keeps_point_case():
    """Кириллические коды точек (`УЯ`, `ДЕ`) не приводятся к нижнему регистру."""
    assert iiko_sync.normalize_days([("2026-10-23", "УЯ")]) == [("2026-10-23", "УЯ")]
    assert iiko_sync.normalize_days([{"date": "2026-10-23", "point": "ДЕ"}]) == [
        ("2026-10-23", "ДЕ")]
    assert iiko_sync.normalize_days([("2026-10-23", "uya")]) == [("2026-10-23", "uya")]
    # Лимит считается по уникальным датам: две точки у дня не «съедают» период.
    start = date(2026, 1, 1)
    days = []
    for offset in range(iiko_sync.MAX_PUSH_DAYS + 5):
        day = (start + timedelta(days=offset)).isoformat()
        days.extend([(day, "УЯ"), (day, "ДЕ")])
    pairs = iiko_sync.normalize_days(days)
    unique_dates = sorted({pair[0] for pair in pairs})
    assert len(unique_dates) == iiko_sync.MAX_PUSH_DAYS, len(unique_dates)
    assert len(pairs) == iiko_sync.MAX_PUSH_DAYS * 2, len(pairs)
    assert {pair[1] for pair in pairs if pair[0] == unique_dates[0]} == {"УЯ", "ДЕ"}
    print("  ok: регистр точки сохраняется, лимит — по датам, а не по парам")


def test_push_protects_foreign_shifts(engine):
    seed(engine)
    fake = FakeIikoClient({})
    fake.remote = [
        {"id": "iiko-1", "employeeId": "emp-1", "scheduleTypeId": "type-pair",
         "dateFrom": "2026-10-23T07:00:00+03:00", "dateTo": "2026-10-23T16:00:00+03:00"},
        {"id": "iiko-emp1-extra", "employeeId": "emp-1", "scheduleTypeId": "type-pair",
         "dateFrom": "2026-10-23T12:00:00+03:00", "dateTo": "2026-10-23T21:00:00+03:00"},
        {"id": "iiko-genka", "employeeId": "emp-1", "scheduleTypeId": "type-genka",
         "dateFrom": "2026-10-23T18:00:00+03:00", "dateTo": "2026-10-23T21:00:00+03:00"},
        {"id": "iiko-emp2", "employeeId": "emp-2", "scheduleTypeId": "type-pair",
         "dateFrom": "2026-10-23T07:00:00+03:00", "dateTo": "2026-10-23T16:00:00+03:00"},
        {"id": "iiko-emp3", "employeeId": "emp-3", "scheduleTypeId": "type-genka",
         "dateFrom": "2026-10-23T09:00:00+03:00", "dateTo": "2026-10-23T12:00:00+03:00"},
    ]
    result = iiko_sync.push_days(engine, [(DAY.isoformat(), POINT)],
                                 client_factory=factory(fake))
    # За день запрашиваем день+1: iikoServer трактует `to` как полуинтервал,
    # при `(day, day)` ответ был бы пуст и смены создались бы заново.
    assert fake.schedule_calls == [(DAY, DAY + timedelta(days=1))], fake.schedule_calls
    assert not fake.created, "смена уже есть в iiko того же типа — создавать дубль нельзя"
    assert fake.deleted == ["iiko-emp2"], fake.deleted
    assert "iiko-genka" not in fake.deleted
    assert "iiko-emp3" not in fake.deleted
    assert result["totals"]["unchanged"] == 1, result["totals"]
    assert result["totals"]["deleted"] == 1
    assert result["totals"]["protected"] == 1, result["totals"]
    with engine.connect() as connection:
        link = connection.execute(text("""
            SELECT iiko_shift_id, sync_status FROM iiko_shift_links WHERE schedule_id = 1
        """)).mappings().first()
    assert link and link["iiko_shift_id"] == "iiko-1" and link["sync_status"] == "synced"
    print("  ok: чужие смены iiko (генуборка) не удаляются, «наши» — удаляются")


def test_push_create_uses_type_window(engine):
    seed(engine)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM schedule"))
        connection.execute(text("""
            INSERT INTO schedule (shift_id, shift_date, iiko_id, shift_type_id,
                                  source, version, is_active)
            VALUES (2, :day, '102', 1, 'manual', 1, 1)
        """), {"day": DAY.isoformat()})
    fake = FakeIikoClient({})
    fake.remote = []
    iiko_sync.push_days(engine, [(DAY.isoformat(), POINT)], client_factory=factory(fake))
    assert fake.created, "смена должна быть создана в iiko"
    created = fake.created[0]
    assert created["from"] == "2026-10-23T07:00:00+03:00", created
    assert created["to"] == "2026-10-23T16:00:00+03:00", "длительность берётся из типа смены"
    assert created["type"] == "type-pair", created
    with engine.connect() as connection:
        link = connection.execute(text("""
            SELECT iiko_shift_id, sync_status FROM iiko_shift_links WHERE schedule_id = 2
        """)).mappings().first()
    assert link and link["iiko_shift_id"] == "iiko-created"
    assert link["sync_status"] == "synced"
    print("  ok: создание смены идёт по времени типа смены, связь записана")


def test_orphan_links_purged_before_adoption(engine):
    seed(engine)
    first = FakeIikoClient({})
    first.remote = []
    iiko_sync.push_days(engine, [(DAY.isoformat(), POINT)], client_factory=factory(first))
    assert first.created, "первая отправка должна создать смену"
    # Смену переставили (удалили и создали заново): связь осталась «сиротой»,
    # потому что PRAGMA foreign_keys в проекте не включён.
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM schedule WHERE shift_id = 1"))
        connection.execute(text("""
            INSERT INTO schedule (shift_id, shift_date, iiko_id, shift_type_id,
                                  source, version, is_active)
            VALUES (5, :day, '101', 1, 'manual', 1, 1)
        """), {"day": DAY.isoformat()})
    second = FakeIikoClient({})
    second.remote = [{
        "id": "iiko-created", "employeeId": "emp-1", "scheduleTypeId": "type-pair",
        "dateFrom": "2026-10-23T07:00:00+03:00", "dateTo": "2026-10-23T16:00:00+03:00",
    }]
    result = iiko_sync.push_days(engine, [(DAY.isoformat(), POINT)],
                                 client_factory=factory(second))
    assert not second.created, "существующая смена iiko должна переиспользоваться"
    assert not second.deleted, "смену нельзя удалять, её просто перепривязали"
    assert result["totals"]["unchanged"] == 1
    with engine.connect() as connection:
        link = connection.execute(text(
            "SELECT schedule_id, iiko_shift_id FROM iiko_shift_links")).mappings().all()
    assert len(link) == 1 and link[0]["schedule_id"] == 5, link
    assert link[0]["iiko_shift_id"] == "iiko-created"
    print("  ok: «сиротские» связи чистятся, смена iiko переиспользуется")


def test_push_days_counts_unique_dates(engine):
    """`days` — число уникальных дат, а не пар `(дата, точка)`."""
    seed(engine)
    fake = FakeIikoClient({})
    fake.remote = []
    result = iiko_sync.push_days(
        engine, [(DAY.isoformat(), "uya"), (DAY.isoformat(), "de")],
        dry_run=True, client_factory=factory(fake))
    assert result["days"] == 1, result["days"]
    assert result["pairs"] == 2, result
    print("  ok: days считается по уникальным датам, пары — отдельным полем")


def seed(engine):
    """Сотрудники, шаблон, смена, тип смены iiko, пара сопоставления и настройки."""
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO users (id, name, iiko_id, iiko_uuid, iiko_role_id, iiko_role_name)
            VALUES (1, 'Бариста', 101, 'emp-1', 'role-1', 'Бариста'),
                   (2, 'Стажёр', 102, 'emp-2', 'role-1', 'Бариста'),
                   (3, 'Менеджер', 103, 'emp-3', 'role-1', 'Бариста')
        """))
        connection.execute(text("""
            INSERT INTO web_shift_templates (id, user_id, name, start_time, end_time,
                                             point, is_morning)
            VALUES (1, 1, 'УЯ утро', '07:00', '15:30', 'uya', 1)
        """))
        connection.execute(text("""
            INSERT INTO shift_types (id, start_time, end_time, point, name, shift_type)
            VALUES (1, '07:00', '15:30', 'uya', 'Утро uya', 'morning')
        """))
        connection.execute(text("""
            INSERT INTO schedule (shift_id, shift_date, iiko_id, shift_type_id,
                                  source, version, is_active)
            VALUES (1, :day, '101', 1, 'manual', 1, 1)
        """), {"day": DAY.isoformat()})
        connection.execute(text("""
            INSERT INTO iiko_schedule_types_cache (id, code, name, start_time,
                                                   length_minutes, tariff, comment)
            VALUES ('type-pair', 'УТРО 2/2', 'Утро 2/2', '07:00', 540, 1.0, ''),
                   ('type-solo', 'УТРО', 'Утро один', '07:00', 480, 1.0, ''),
                   ('type-genka', 'ГЕН', 'Генеральная уборка', '09:00', 180, 1.0, '')
        """))
        connection.execute(text("""
            INSERT INTO iiko_shift_mapping (template_id, day_mode, iiko_role_id,
                                            iiko_schedule_type_id)
            VALUES (1, 'pair', 'role-1', 'type-pair')
        """))
        connection.execute(text("""
            INSERT INTO iiko_roles_cache (id, code, name) VALUES ('role-1', 'BAR', 'Бариста')
        """))
        connection.execute(text("""
            INSERT INTO web_app_settings (key, value) VALUES (:key, '1')
            ON CONFLICT(key) DO UPDATE SET value = '1'
        """), {"key": iiko_sync.MODULE_FLAG_KEY})
    iiko_sync.save_settings(engine, {
        iiko_sync.KEY_SERVER_URL: "https://iiko.example/resto",
        iiko_sync.KEY_LOGIN: "crewdesk",
        iiko_sync.KEY_DEPARTMENT: "dep-1",
        iiko_sync.KEY_PASSWORD: iiko_sync.encrypt_password("top-secret"),
        iiko_sync.KEY_AUTO_SYNC: "1",
    })


def test_disabled_module_makes_no_calls(engine):
    seed(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE web_app_settings SET value = '0' WHERE key = :key"),
                           {"key": iiko_sync.MODULE_FLAG_KEY})
    assert iiko_sync.is_enabled(engine) is False
    assert iiko_sync.auto_sync_enabled(engine) is False

    original = iiko_sync.push_days
    calls: list[int] = []

    def forbidden(*args, **kwargs):
        calls.append(1)
        raise AssertionError("при выключенном модуле сетевых вызовов быть не должно")

    iiko_sync.push_days = forbidden
    try:
        iiko_sync.sync_after_calendar_change(
            engine, [{"date": DAY.isoformat(), "point": POINT}])
        # Модуль включили, но автосинк в настройках выключен — тоже тишина.
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE web_app_settings SET value = '1' WHERE key = :key"),
                {"key": iiko_sync.MODULE_FLAG_KEY})
        iiko_sync.save_settings(engine, {iiko_sync.KEY_AUTO_SYNC: "0"})
        iiko_sync.sync_after_calendar_change(
            engine, [{"date": DAY.isoformat(), "point": POINT}])
    finally:
        iiko_sync.push_days = original
    assert not calls, "календарь и график не должны обращаться к iiko"
    print("  ok: выключенный модуль/автосинк не делает ни одного вызова")


def test_schema_idempotent(engine):
    iiko_sync.initialize_schema(engine)
    iiko_sync.initialize_schema(engine)
    with engine.connect() as connection:
        tables = {row[0] for row in
                  connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")}
        columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(users)")}
        type_columns = {row[1] for row in
                        connection.exec_driver_sql("PRAGMA table_info(iiko_schedule_types_cache)")}
        keys = connection.execute(text(
            "SELECT COUNT(*) FROM web_app_settings WHERE key LIKE 'iiko.%'")).scalar_one()
    for table in ("iiko_roles_cache", "iiko_schedule_types_cache", "iiko_shift_mapping",
                  "iiko_shift_links", "iiko_sync_log"):
        assert table in tables, table
    assert {"iiko_uuid", "iiko_role_id", "iiko_role_name"} <= columns
    assert "role_id" in type_columns
    assert int(keys) == len(iiko_sync.SETTING_KEYS), keys
    print("  ok: схема идемпотентна, ключи настроек не дублируются")


def test_mapping_and_auto_suggest(engine):
    seed(engine)
    view = iiko_sync.save_mapping(engine, [{
        "template_id": 1, "day_mode": "solo", "iiko_role_id": "role-1",
        "iiko_schedule_type_id": "type-solo",
    }])
    assert any(row["day_mode"] == "solo" and row["iiko_schedule_type_id"] == "type-solo"
               for row in view["mapping"])
    view = iiko_sync.save_mapping(engine, [{
        "template_id": 1, "day_mode": "solo", "iiko_role_id": "role-1",
        "iiko_schedule_type_id": "",
    }])
    assert not any(row["day_mode"] == "solo" for row in view["mapping"])
    suggestions = iiko_sync.auto_suggest_mapping(engine)["suggestions"]
    assert suggestions, "авто-подбор должен предложить хотя бы одну пару"
    assert all(item["score"] >= 3 for item in suggestions)
    # Фильтр должностей: подбор только по выбранным, вью отдаёт оба списка.
    assert iiko_sync.team_role_ids(engine) == ["role-1"]
    assert iiko_sync.save_mapped_role_ids(engine, ["role-1"]) == ["role-1"]
    view = iiko_sync.mapping_view(engine)
    assert view["mapped_role_ids"] == ["role-1"]
    assert view["team_role_ids"] == ["role-1"]
    filtered = iiko_sync.auto_suggest_mapping(engine)["suggestions"]
    assert filtered and all(item["iiko_role_id"] == "role-1" for item in filtered)
    # Выбранной должности нет в справочнике — понятная ошибка, а не пустой список.
    iiko_sync.save_mapped_role_ids(engine, ["role-404"])
    try:
        iiko_sync.auto_suggest_mapping(engine)
    except ValueError:
        pass
    else:
        raise AssertionError("ожидалась ошибка про отсутствующую должность")
    print("  ok: матрица сохраняется/удаляется, авто-подбор работает")


def test_sync_employees_roles(engine):
    """Смена `mainRoleId` в iiko обновляет должность и не трогает смены/матрицу."""
    seed(engine)
    fake = FakeIikoClient({})
    fake.roles = [
        {"id": "role-1", "code": "BAR", "name": "Бариста"},
        {"id": "role-2", "code": "MGR", "name": "Менеджер"},
    ]
    fake.employees = [
        {"id": "emp-1", "cardNumber": "101", "mainRoleId": "role-1", "deleted": False},
        {"id": "emp-2", "cardNumber": "102", "mainRoleId": "role-1", "deleted": False},
        {"id": "emp-3", "cardNumber": "103", "mainRoleId": "role-1", "deleted": False},
    ]
    first = iiko_sync.sync_employees_roles(engine, client_factory=factory(fake))
    assert first["ok"] is True
    assert first["matched"] == 3, first
    assert first["updated"] == 0, "должности не менялись — переписывать нечего"
    assert not first["unmatched"], first["unmatched"]
    # Снимок таблиц, которые точечная синхронизация трогать не должна.
    with engine.connect() as connection:
        mapping_before = [tuple(row) for row in connection.execute(text("""
            SELECT template_id, day_mode, iiko_role_id, iiko_schedule_type_id
            FROM iiko_shift_mapping ORDER BY template_id, day_mode
        """)).all()]
        types_before = [tuple(row) for row in connection.execute(text("""
            SELECT id, code, name, start_time, length_minutes, tariff, comment, role_id
            FROM iiko_schedule_types_cache ORDER BY id
        """)).all()]
    # Одному сотруднику в iiko сменили основную должность (ставку).
    fake.employees[0]["mainRoleId"] = "role-2"
    second = iiko_sync.sync_employees_roles(engine, client_factory=factory(fake))
    assert second["matched"] == 3, second
    assert second["updated"] == 1, second
    with engine.connect() as connection:
        user = connection.execute(text("""
            SELECT iiko_uuid, iiko_role_id, iiko_role_name FROM users WHERE id = 1
        """)).mappings().first()
        mapping_after = [tuple(row) for row in connection.execute(text("""
            SELECT template_id, day_mode, iiko_role_id, iiko_schedule_type_id
            FROM iiko_shift_mapping ORDER BY template_id, day_mode
        """)).all()]
        types_after = [tuple(row) for row in connection.execute(text("""
            SELECT id, code, name, start_time, length_minutes, tariff, comment, role_id
            FROM iiko_schedule_types_cache ORDER BY id
        """)).all()]
        role_name = connection.execute(text(
            "SELECT name FROM iiko_roles_cache WHERE id = 'role-2'"
        )).scalar_one_or_none()
        logged = connection.execute(text("""
            SELECT COUNT(*) FROM iiko_sync_log
            WHERE direction = 'dict' AND action = 'sync-employees'
        """)).scalar_one()
    assert user["iiko_uuid"] == "emp-1", user
    assert user["iiko_role_id"] == "role-2", user
    assert user["iiko_role_name"] == "Менеджер", user
    assert mapping_after == mapping_before, "матрицу сопоставления трогать нельзя"
    assert types_after == types_before, "кэш типов смен трогать нельзя"
    assert role_name == "Менеджер", "новая должность должна попасть в кэш ролей"
    assert int(logged) >= 2, logged
    # Карточки сотрудника в iiko больше нет — связь не рвём, он просто в unmatched.
    fake.employees.pop()
    third = iiko_sync.sync_employees_roles(engine, client_factory=factory(fake))
    assert [item["iiko_id"] for item in third["unmatched"]] == [103], third["unmatched"]
    assert third["matched"] == 2, third
    with engine.connect() as connection:
        uuid = connection.execute(text("SELECT iiko_uuid FROM users WHERE id = 3")).scalar_one()
    assert uuid == "emp-3", "несовпадение по cardNumber не должно обнулять связь"
    print("  ok: точечная синхронизация должностей не задевает смены и матрицу")


# Шаблон утренней смены в том виде, в каком его отдаёт `mapping_view`.
MORNING_TEMPLATE = {
    "id": 1, "name": "УЯ Утро", "point": "uya", "start_time": "07:00",
    "end_time": "15:30", "is_morning": True, "is_evening": False,
    "is_overlap": False, "is_weekend": False, "modes": ["pair", "solo"],
}
TRAINEE_ROLE = {"id": "role-tr", "code": "TR", "name": "_Стажер"}
CHEF_ROLE = {"id": "role-ch", "code": "CH", "name": "_ШЕФ-бариста"}
BARISTA_ROLE = {"id": "role-br", "code": "BR", "name": "_Бариста < 2"}


def shift_type(type_id, code, name, start="07:00", minutes=540):
    """Запись `iiko_schedule_types_cache` в виде словаря для эвристики."""
    return {"id": type_id, "code": code, "name": name, "start_time": start,
            "length_minutes": minutes, "comment": ""}


def test_auto_suggest_role_isolation():
    """Категории должностей, выходные, собрания и пересмены — без базы и сети."""
    score = iiko_sync._schedule_type_score
    trainee_type = shift_type("t-tr", "СТ 1", "Стажер 2/2")
    chef_type = shift_type("t-ch", "ШЕФ", "ШЕФ-бариста 2/2")
    barista_pair = shift_type("t-bp", "БАР", "Бариста < 2 2/2")
    barista_solo = shift_type("t-bs", "БАР", "Бариста < 2")
    mode = "pair"
    # Стажёрский тип — только стажёрской должности, шефский — только шефу.
    assert score(trainee_type, MORNING_TEMPLATE, [], TRAINEE_ROLE, mode) > 0
    assert score(trainee_type, MORNING_TEMPLATE, [], BARISTA_ROLE, mode) == 0
    assert score(trainee_type, MORNING_TEMPLATE, [], CHEF_ROLE, mode) == 0
    assert score(chef_type, MORNING_TEMPLATE, [], CHEF_ROLE, mode) > 0
    assert score(chef_type, MORNING_TEMPLATE, [], BARISTA_ROLE, mode) == 0
    assert score(chef_type, MORNING_TEMPLATE, [], TRAINEE_ROLE, mode) == 0
    # Парный/одиночный тариф: 2/2 — только режиму pair.
    assert (score(barista_pair, MORNING_TEMPLATE, [], BARISTA_ROLE, "pair") >
            score(barista_solo, MORNING_TEMPLATE, [], BARISTA_ROLE, "pair"))
    assert (score(barista_pair, MORNING_TEMPLATE, [], BARISTA_ROLE, "solo") <
            score(barista_solo, MORNING_TEMPLATE, [], BARISTA_ROLE, "solo"))
    # Выходные: бонус ВЫХ-типу и штраф обычному шаблону.
    weekend = dict(MORNING_TEMPLATE, is_weekend=True)
    weekend_type = shift_type("t-w", "БАР ВЫХ", "Бариста < 2 (ВЫХ)")
    assert (score(weekend_type, weekend, [], BARISTA_ROLE, "solo") >
            score(barista_solo, weekend, [], BARISTA_ROLE, "solo"))
    # Обычному шаблону ВЫХ-тип не годится: штраф съедает бонусы (ниже порога 3).
    assert score(weekend_type, MORNING_TEMPLATE, [], BARISTA_ROLE, "solo") < 3
    # Собрание: СОБР-шаблону нужен СОБР-тип, и наоборот.
    meeting = dict(MORNING_TEMPLATE, name="УЯ СОБР", start_time="10:00")
    meeting_type = shift_type("t-mt", "СОБР", "Собрание", start="10:00")
    assert score(meeting_type, meeting, [], BARISTA_ROLE, "any") > 0
    assert score(barista_solo, meeting, [], BARISTA_ROLE, "any") == 0
    assert score(meeting_type, MORNING_TEMPLATE, [], BARISTA_ROLE, "pair") == 0
    # Пересмен (УТР/ПЕР) не достаётся обычной смене.
    overlap = dict(MORNING_TEMPLATE, name="ДЕ Утро-пересмен", is_overlap=True,
                   start_time="08:00")
    overlap_type = shift_type("t-ov", "УТР/ПЕР", "Утро-пересмен", start="08:00")
    assert score(overlap_type, MORNING_TEMPLATE, [], BARISTA_ROLE, "any") == 0
    assert score(overlap_type, overlap, [], BARISTA_ROLE, "any") > 0
    print("  ok: стажёрские/шефские типы изолированы, ВЫХ/СОБР/УТР-ПЕР учтены")


def test_auto_suggest_isolates_special_roles(engine):
    """Сквозная проверка: бариста не получает стажёрскую или шефскую смену."""
    seed(engine)
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO iiko_roles_cache (id, code, name)
            VALUES ('role-tr', 'TR', '_Стажер'), ('role-ch', 'CH', '_ШЕФ-бариста')
        """))
        connection.execute(text("""
            INSERT INTO iiko_schedule_types_cache (id, code, name, start_time,
                                                   length_minutes, tariff, comment)
            VALUES ('type-tr', 'СТ 1', 'Стажер 2/2', '07:00', 540, 1.0, ''),
                   ('type-ch', 'ШЕФ', 'ШЕФ-бариста 2/2', '07:00', 540, 1.0, ''),
                   ('type-br', 'БАР', 'Бариста < 2 2/2', '07:00', 540, 1.0, '')
        """))
    used: dict[str, set[str]] = {}
    for item in iiko_sync.auto_suggest_mapping(engine)["suggestions"]:
        used.setdefault(item["iiko_role_id"], set()).add(item["iiko_schedule_type_id"])
    assert "type-tr" not in used.get("role-1", set()), used.get("role-1")
    assert "type-ch" not in used.get("role-1", set()), used.get("role-1")
    assert "type-ch" not in used.get("role-tr", set()), used.get("role-tr")
    assert "type-tr" not in used.get("role-ch", set()), used.get("role-ch")
    assert "type-tr" in used.get("role-tr", set()), used.get("role-tr")
    assert "type-ch" in used.get("role-ch", set()), used.get("role-ch")
    print("  ok: авто-подбор изолирует стажёрские и шефские должности")


def test_auto_suggest_uses_type_role_id(engine):
    """Одинаковые типы смен с разными `role_id` расходятся по своим должностям."""
    seed(engine)
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO iiko_roles_cache (id, code, name)
            VALUES ('role-a', 'A', '_Бариста < 2'), ('role-b', 'B', '_Бариста 2+')
        """))
        connection.execute(text("""
            INSERT INTO iiko_schedule_types_cache (
                id, code, name, start_time, length_minutes, tariff, comment, role_id
            ) VALUES
                ('type-a', 'БАР', 'Бариста 2/2', '07:00', 540, 1.0, '', 'role-a'),
                ('type-b', 'БАР', 'Бариста 2/2', '07:00', 540, 1.0, '', 'role-b')
        """))
    used: dict[str, set[str]] = {}
    for item in iiko_sync.auto_suggest_mapping(engine)["suggestions"]:
        used.setdefault(item["iiko_role_id"], set()).add(item["iiko_schedule_type_id"])
    # Поля типов совпадают дословно — разводит их только role_id из истории.
    assert "type-a" in used.get("role-a", set()), used.get("role-a")
    assert "type-b" not in used.get("role-a", set()), used.get("role-a")
    assert "type-b" in used.get("role-b", set()), used.get("role-b")
    assert "type-a" not in used.get("role-b", set()), used.get("role-b")
    print("  ok: role_id из истории разносит одинаковые типы смен по должностям")


def test_import_dry_run_and_commit(engine):
    seed(engine)
    fake = FakeIikoClient({})
    fake.remote = [
        {"id": "iiko-hist", "employeeId": "emp-2", "scheduleTypeId": "type-pair",
         "dateFrom": "2026-10-20T07:00:00+03:00", "dateTo": "2026-10-20T16:00:00+03:00"},
        {"id": "iiko-unknown", "employeeId": "emp-404", "scheduleTypeId": "type-pair",
         "dateFrom": "2026-10-20T07:00:00+03:00", "dateTo": "2026-10-20T16:00:00+03:00"},
        {"id": "iiko-genka", "employeeId": "emp-2", "scheduleTypeId": "type-genka",
         "dateFrom": "2026-10-21T09:00:00+03:00", "dateTo": "2026-10-21T12:00:00+03:00"},
    ]
    preview = iiko_sync.import_history_from_iiko(
        engine, date(2026, 10, 20), date(2026, 10, 21), dry_run=True,
        client_factory=factory(fake))
    stats = preview["stats"]
    assert stats["found"] == 3, stats
    assert stats["planned"] == 1, stats
    assert stats["skipped_unknown_employee"] == 1, stats
    assert stats["skipped_unknown_point"] == 1, stats
    assert stats["created"] == 0
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT COUNT(*) FROM schedule WHERE shift_date = '2026-10-20'")).scalar_one()
    assert int(rows) == 0, "dry_run не должен писать в базу"
    committed = iiko_sync.import_history_from_iiko(
        engine, date(2026, 10, 20), date(2026, 10, 20), dry_run=False,
        client_factory=factory(fake))
    assert committed["stats"]["created"] == 1, committed["stats"]
    with engine.connect() as connection:
        link = connection.execute(text("""
            SELECT l.iiko_shift_id, s.source FROM iiko_shift_links l
            JOIN schedule s ON s.shift_id = l.schedule_id
            WHERE l.iiko_shift_id = 'iiko-hist'
        """)).mappings().first()
    assert link and link["source"] == "iiko"
    print("  ok: импорт считает статистику в dry_run и пишет смены со связью")


def test_import_overwrite_replaces_existing(engine):
    """`overwrite=True` действительно перезаписывает уже существующую смену."""
    seed(engine)
    fake = FakeIikoClient({})
    fake.remote = [{
        "id": "iiko-over", "employeeId": "emp-1", "scheduleTypeId": "type-pair",
        "dateFrom": "2026-10-23T07:00:00+03:00", "dateTo": "2026-10-23T16:00:00+03:00",
    }]
    kept = iiko_sync.import_history_from_iiko(
        engine, DAY, DAY, dry_run=False, overwrite=False, client_factory=factory(fake))
    assert kept["stats"]["created"] == 0, kept["stats"]
    assert kept["stats"]["skipped_existing"] == 1, kept["stats"]
    with engine.connect() as connection:
        source = connection.execute(text("""
            SELECT source FROM schedule WHERE shift_date = :day AND iiko_id = '101'
        """), {"day": DAY.isoformat()}).scalar_one()
    assert source == "manual", "без overwrite существующая смена не меняется"

    replaced = iiko_sync.import_history_from_iiko(
        engine, DAY, DAY, dry_run=False, overwrite=True, client_factory=factory(fake))
    assert replaced["stats"]["created"] == 1, replaced["stats"]
    assert replaced["stats"]["skipped_existing"] == 0, replaced["stats"]
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT shift_id, source FROM schedule WHERE shift_date = :day AND iiko_id = '101'
        """), {"day": DAY.isoformat()}).mappings().all()
        link = connection.execute(text("""
            SELECT iiko_shift_id FROM iiko_shift_links WHERE schedule_id = :id
        """), {"id": rows[0]["shift_id"]}).mappings().first()
    assert len(rows) == 1, rows
    assert rows[0]["source"] == "iiko", rows
    assert link and link["iiko_shift_id"] == "iiko-over"
    print("  ok: overwrite=True перезаписывает существующую смену в графике")


def main() -> int:
    print("iiko_sync self-test")
    with database() as engine:
        test_password_encryption(engine)
    test_day_mode_and_fallback()
    test_shift_window()
    test_accept_header_matches_text_plain()
    test_departments_xml_shape()
    test_normalize_days_keeps_point_case()
    with database() as engine:
        test_push_protects_foreign_shifts(engine)
    with database() as engine:
        test_push_create_uses_type_window(engine)
    with database() as engine:
        test_orphan_links_purged_before_adoption(engine)
    with database() as engine:
        test_push_days_counts_unique_dates(engine)
    with database() as engine:
        test_disabled_module_makes_no_calls(engine)
    with database() as engine:
        test_schema_idempotent(engine)
    with database() as engine:
        test_sync_employees_roles(engine)
    test_auto_suggest_role_isolation()
    with database() as engine:
        test_mapping_and_auto_suggest(engine)
    with database() as engine:
        test_auto_suggest_isolates_special_roles(engine)
    with database() as engine:
        test_auto_suggest_uses_type_role_id(engine)
    with database() as engine:
        test_import_dry_run_and_commit(engine)
    with database() as engine:
        test_import_overwrite_replaces_existing(engine)
    print("Все проверки пройдены.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
