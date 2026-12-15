"""Самопроверка модуля личного кабинета (`bot/web/cabinet.py`) и интеграций.

Запуск без pytest:
    .\\venv\\Scripts\\python.exe tests/test_cabinet.py
"""

from __future__ import annotations

import atexit
import calendar as _calendar
import os
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import bot.config  # noqa: E402

_TMP_DIR = Path(tempfile.mkdtemp(prefix="coffee-cabinet-test-"))
_DB_PATH = _TMP_DIR / "test.db"

bot.config.BotConfig.database_url = "sqlite:///" + str(_DB_PATH).replace("\\", "/")
bot.config.BotConfig.telegram_outbound_enabled = False
os.environ["WEB_SESSION_SECRET"] = "selftest-cabinet-secret"
os.environ["ENCRYPTION_KEY"] = "St0wfNZ6vgoX8WjYyK9PXRRq4Gk6xZazmG85Z4EbyUw="
os.environ["ISDAYOFF_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from bot.database.models import engine  # noqa: E402
from bot.web import access_roles, auth, cabinet, calendar_service, modules  # noqa: E402
from bot.web.app import app  # noqa: E402


def _cleanup() -> None:
    engine.dispose()
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup)


def _auth_cookie(client: TestClient, user_id: int) -> None:
    cookie, _ = auth.create_session(user_id, epoch=0)
    client.cookies.set(auth.COOKIE_NAME, cookie)


def _seed_data() -> dict[str, Any]:
    now = datetime.now(calendar_service.app_timezone())
    today = now.date()
    prev_month_day = (today.replace(day=1) - timedelta(days=1)).replace(day=10)
    next_month_day = (today.replace(day=28) + timedelta(days=10)).replace(day=5)
    cur_last_day = date(today.year, today.month, _calendar.monthrange(today.year, today.month)[1])
    cur_first_day = date(today.year, today.month, 1)

    with engine.begin() as conn:
        conn.execute(text("""
            INSERT OR REPLACE INTO role_access_config
                (role_key, title, access_level, description, is_active, sort_order)
            VALUES
                ('barista', 'Бариста', 0, '', 1, 10),
                ('mentor', 'Наставник', 3, '', 1, 20)
        """))

        # Активная точка + архивная точка (is_active = 0)
        conn.execute(text("""
            INSERT OR REPLACE INTO work_points (code, title, title_alias, color, sort_order, is_active)
            VALUES
                ('uya', 'Точка УЯ', 'УЯ', '#3b82f6', 10, 1),
                ('arch', 'Архивная точка', 'АРХ', '#a855f7', 20, 0)
        """))

        res_main = conn.execute(text("""
            INSERT INTO users (name, display_name, iiko_id, role, avatar_rev, is_active, session_epoch, min_hours, opt_hours, max_hours)
            VALUES ('Иван Бариста', 'Ваня', 1001, 'barista', 0, 1, 0, 10, 20, 30)
        """))
        uid_main = int(res_main.lastrowid)
        conn.execute(text("INSERT OR IGNORE INTO user_roles (user_id, role_key) VALUES (:u, 'barista')"), {"u": uid_main})

        res_no_iiko = conn.execute(text("""
            INSERT INTO users (name, display_name, iiko_id, role, avatar_rev, is_active, session_epoch)
            VALUES ('Без Кода', 'Без Кода', NULL, 'barista', 0, 1, 0)
        """))
        uid_no_iiko = int(res_no_iiko.lastrowid)
        conn.execute(text("INSERT OR IGNORE INTO user_roles (user_id, role_key) VALUES (:u, 'barista')"), {"u": uid_no_iiko})

        res_other = conn.execute(text("""
            INSERT INTO users (name, display_name, iiko_id, role, avatar_rev, is_active, session_epoch)
            VALUES ('Коллега', 'Коллега', 2002, 'mentor', 0, 1, 0)
        """))
        uid_other = int(res_other.lastrowid)
        conn.execute(text("INSERT OR IGNORE INTO user_roles (user_id, role_key) VALUES (:u, 'mentor')"), {"u": uid_other})

        # Типы смен: 8ч на УЯ, ночная 8ч на УЯ (22:00-06:00), 12ч на архивной точке
        st_day = int(conn.execute(text("""
            INSERT INTO shift_types (start_time, end_time, point, name, shift_type)
            VALUES ('08:00', '16:00', 'uya', 'Утро УЯ', 'morning') RETURNING id
        """)).scalar_one())
        st_night = int(conn.execute(text("""
            INSERT INTO shift_types (start_time, end_time, point, name, shift_type)
            VALUES ('22:00', '06:00', 'uya', 'Ночь УЯ', 'evening') RETURNING id
        """)).scalar_one())
        st_arch = int(conn.execute(text("""
            INSERT INTO shift_types (start_time, end_time, point, name, shift_type)
            VALUES ('09:00', '21:00', 'arch', 'День АРХ', 'hybrid') RETURNING id
        """)).scalar_one())

        shifts = [
            # Прошлый месяц: 8ч (uya) + 12ч (arch) = 20ч
            (prev_month_day.isoformat(), "1001", st_day, 1),
            ((prev_month_day + timedelta(days=1)).isoformat(), "1001", st_arch, 1),
            # Неактивная смена — не должна учитываться
            ((prev_month_day + timedelta(days=2)).isoformat(), "1001", st_day, 0),
            # Текущий месяц: первая и последняя (ночная)
            (cur_first_day.isoformat(), "1001", st_day, 1),
            (cur_last_day.isoformat(), "1001", st_night, 1),
            # Будущий месяц: 8ч (uya)
            (next_month_day.isoformat(), "1001", st_day, 1),
            # Чужая смена в прошлом месяце: не должна попасть к Ивану
            (prev_month_day.isoformat(), "2002", st_day, 1),
        ]
        for s_date, iiko_id, st_id, active in shifts:
            conn.execute(text("""
                INSERT INTO schedule (shift_date, iiko_id, shift_type_id, is_active)
                VALUES (:d, :iiko, :st, :act)
            """), {"d": s_date, "iiko": iiko_id, "st": st_id, "act": active})

    access_roles.refresh(engine)
    return {
        "uid_main": uid_main,
        "uid_no_iiko": uid_no_iiko,
        "uid_other": uid_other,
        "today": today,
        "prev_month": (prev_month_day.year, prev_month_day.month),
        "next_month": (next_month_day.year, next_month_day.month),
    }


def test_unauthorized(client: TestClient) -> None:
    client.cookies.clear()
    for path in ("/api/cabinet/overview", "/api/cabinet/hours", "/api/cabinet/widgets/hours"):
        resp = client.get(path)
        assert resp.status_code == 401, (path, resp.status_code, resp.text)


def test_hours_calculations(client: TestClient, seed: dict[str, Any]) -> None:
    _auth_cookie(client, seed["uid_main"])
    today: date = seed["today"]
    prev_y, prev_m = seed["prev_month"]
    next_y, next_m = seed["next_month"]

    # 1. Текущий месяц: 1-в-1 совпадение с calendar_service.get_month_calendar
    user_dict = {"id": seed["uid_main"], "role": "barista", "roles": ["barista"]}
    cal = calendar_service.get_month_calendar(engine, user_dict, today.year, today.month)["month_stats"]
    resp_cur = client.get(f"/api/cabinet/hours?year={today.year}&month={today.month}")
    assert resp_cur.status_code == 200, resp_cur.text
    cur_data = resp_cur.json()
    sel_cur = cur_data["selected"]
    assert sel_cur["total_hours"] == cal["total_hours"] == 16.0, (sel_cur, cal)
    assert sel_cur["worked_hours"] == cal["worked_hours"], (sel_cur, cal)
    assert sel_cur["remaining_hours"] == cal["remaining_hours"], (sel_cur, cal)
    assert sel_cur["shift_count"] == 2, sel_cur
    assert sel_cur["status"] == "current", sel_cur
    assert sel_cur["norm_state"] == "ok", sel_cur  # 16 в пределах [10, 30]

    # 2. Прошлый месяц: 8ч (uya) + 12ч (arch) = 20ч (неактивная и чужая смены исключены)
    resp_prev = client.get(f"/api/cabinet/hours?year={prev_y}&month={prev_m}")
    assert resp_prev.status_code == 200, resp_prev.text
    prev_data = resp_prev.json()
    sel_prev = prev_data["selected"]
    assert sel_prev["status"] == "past", sel_prev
    assert sel_prev["total_hours"] == 20.0, sel_prev
    assert sel_prev["worked_hours"] == 20.0, sel_prev
    assert sel_prev["remaining_hours"] == 0.0, sel_prev
    assert sel_prev["shift_count"] == 2, sel_prev
    assert sel_prev["norm_state"] == "ok", sel_prev
    points_map = {p["point"]: p for p in sel_prev["by_point"]}
    assert points_map["uya"]["hours"] == 8.0 and points_map["uya"]["shifts"] == 1, points_map
    assert points_map["arch"]["hours"] == 12.0 and points_map["arch"]["shifts"] == 1, points_map

    # 3. Будущий месяц: 8ч (ниже минимума 10 → deficit, worked=0, remaining=8)
    resp_next = client.get(f"/api/cabinet/hours?year={next_y}&month={next_m}")
    assert resp_next.status_code == 200, resp_next.text
    sel_next = resp_next.json()["selected"]
    assert sel_next["status"] == "future", sel_next
    assert sel_next["total_hours"] == 8.0, sel_next
    assert sel_next["worked_hours"] == 0.0, sel_next
    assert sel_next["remaining_hours"] == 8.0, sel_next
    assert sel_next["norm_state"] == "deficit", sel_next

    # 4. all_time (20 + 16 + 8 = 44ч, 5 смен, 3 активных месяца)
    assert prev_data["all_time"]["total_hours"] == 44.0, prev_data["all_time"]
    assert prev_data["all_time"]["shift_count"] == 5, prev_data["all_time"]
    assert prev_data["all_time"]["active_months"] == 3, prev_data["all_time"]

    # 5. Валидация границ
    assert client.get("/api/cabinet/hours?year=2026&month=13").status_code == 422
    assert client.get("/api/cabinet/hours?year=1999&month=1").status_code == 422

    # 6. Сотрудник без iiko_id — без ошибок, has_iiko_id=False
    _auth_cookie(client, seed["uid_no_iiko"])
    resp_no_iiko = client.get("/api/cabinet/hours")
    assert resp_no_iiko.status_code == 200, resp_no_iiko.text
    no_iiko_data = resp_no_iiko.json()
    assert no_iiko_data["has_iiko_id"] is False
    assert no_iiko_data["selected"]["total_hours"] == 0.0
    assert no_iiko_data["selected"]["norm_state"] == "empty"


def test_modular_platform_and_overview(client: TestClient, seed: dict[str, Any]) -> None:
    _auth_cookie(client, seed["uid_main"])
    prev_y, prev_m = seed["prev_month"]

    # Дефолтное состояние слотов: hours=ready, quality/development/drinks=planned, iiko=module_disabled
    ov = client.get(f"/api/cabinet/overview?year={prev_y}&month={prev_m}")
    assert ov.status_code == 200, ov.text
    payload = ov.json()
    assert payload["user"]["name"] == "Ваня"
    assert payload["period"]["year"] == prev_y and payload["period"]["month"] == prev_m
    by_code = {w["code"]: w for w in payload["widgets"]}
    assert by_code["hours"]["status"] == "ready"
    assert by_code["hours"]["data"]["selected"]["total_hours"] == 20.0
    assert by_code["quality"]["status"] == "planned"
    assert by_code["development"]["status"] == "planned"
    assert by_code["drinks"]["status"] == "planned"
    assert by_code["iiko"]["status"] == "module_disabled"
    assert by_code["iiko"]["module_enabled"] is False

    # Выключение модуля `drinks` скрывает его в overview, но прямой запрос возвращает module_disabled
    modules.save_module_enabled(engine, "drinks", False)
    try:
        ov2 = client.get("/api/cabinet/overview")
        assert ov2.status_code == 200
        codes2 = {w["code"] for w in ov2.json()["widgets"]}
        assert "drinks" not in codes2, codes2
        direct_drinks = client.get("/api/cabinet/widgets/drinks")
        assert direct_drinks.status_code == 200
        assert direct_drinks.json()["status"] == "module_disabled"
    finally:
        modules.save_module_enabled(engine, "drinks", True)

    # Подключение кастомного провайдера и изоляция падающего провайдера
    try:
        def fake_quality(_eng: Any, _usr: dict[str, Any], y: int, m: int) -> dict[str, Any]:
            return {"metrics": [{"label": "Средний балл", "value": "4.85"}], "period": f"{y}-{m}"}

        def broken_dev(_eng: Any, _usr: dict[str, Any], _y: int, _m: int) -> dict[str, Any]:
            raise RuntimeError("boom")

        cabinet.attach_provider("quality", fake_quality)
        cabinet.attach_provider("development", broken_dev)

        ov3 = client.get(f"/api/cabinet/overview?year={prev_y}&month={prev_m}")
        assert ov3.status_code == 200
        by_code3 = {w["code"]: w for w in ov3.json()["widgets"]}
        assert by_code3["quality"]["status"] == "ready"
        assert by_code3["quality"]["data"]["period"] == f"{prev_y}-{prev_m}"
        assert by_code3["development"]["status"] == "error"
        assert by_code3["hours"]["status"] == "ready"

        single = client.get(f"/api/cabinet/widgets/quality?year={prev_y}&month={prev_m}")
        assert single.status_code == 200
        assert single.json()["status"] == "ready"
    finally:
        cabinet.detach_provider("quality")
        cabinet.detach_provider("development")

    assert client.get("/api/cabinet/widgets/nope").status_code == 404


def test_html_shell(client: TestClient, seed: dict[str, Any]) -> None:
    _auth_cookie(client, seed["uid_main"])
    resp = client.get("/")
    assert resp.status_code == 200, resp.status_code
    html = resp.text
    for marker in (
        'src="/static/cabinet.js',
        'id="overview-hours-history"',
        'id="profile-view"',
        'id="cabinet-tab-summary"',
        'id="cabinet-tab-settings"',
        'id="cabinet-primary-slot"',
        'id="cabinet-modules-grid"',
        'id="calendar-feed-panel"',
        'id="account-panel"',
        'id="workload-panel"',
        'id="access-code-panel"',
        'id="appearance-panel"',
        'id="notification-center-panel"',
    ):
        assert marker in html, f"Не найден маркер разметки: {marker}"


def main() -> None:
    with TestClient(app) as client:
        seed = _seed_data()
        test_unauthorized(client)
        test_hours_calculations(client, seed)
        test_modular_platform_and_overview(client, seed)
        test_html_shell(client, seed)
    print("test_cabinet.py: ALL OK")


if __name__ == "__main__":
    main()
