"""Самопроверка календарного представления графика (анонсы + разметка + модуль).

Запуск:
    .\\venv\\Scripts\\python.exe tests/test_calendar_day_view.py
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import bot.config  # noqa: E402

_TMP_DIR = Path(tempfile.mkdtemp(prefix="coffee-daycal-test-"))
_DB_PATH = _TMP_DIR / "test.db"

bot.config.BotConfig.database_url = "sqlite:///" + str(_DB_PATH).replace("\\", "/")
bot.config.BotConfig.telegram_outbound_enabled = False
os.environ["WEB_SESSION_SECRET"] = "selftest-daycal-secret"
os.environ["ENCRYPTION_KEY"] = "St0wfNZ6vgoX8WjYyK9PXRRq4Gk6xZazmG85Z4EbyUw="
os.environ["ISDAYOFF_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from bot.database.models import engine  # noqa: E402
from bot.web import announcements, auth, calendar_service, modules  # noqa: E402
from bot.web.app import app  # noqa: E402


def _cleanup() -> None:
    engine.dispose()
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup)


def _auth_cookie(client: TestClient, user_id: int) -> None:
    cookie, _ = auth.create_session(user_id, epoch=0)
    client.cookies.set(auth.COOKIE_NAME, cookie)


def _seed_data() -> dict[str, Any]:
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT OR REPLACE INTO role_access_config
                (role_key, title, access_level, description, is_active, sort_order)
            VALUES ('barista', 'Бариста', 1, '', 1, 10)
        """))
        user_id = int(conn.execute(text("""
            INSERT INTO users (telegram_id, name, display_name, role, iiko_id, avatar_rev, is_active, session_epoch)
            VALUES (990001, 'Тест Бариста', 'Тест Бариста', 'barista', 990001, 0, 1, 0)
            RETURNING id
        """)).scalar_one())
        conn.execute(text("""
            INSERT OR IGNORE INTO user_roles (user_id, role_key) VALUES (:uid, 'barista')
        """), {"uid": user_id})

        st_uy = int(conn.execute(text("""
            INSERT INTO shift_types (start_time, end_time, point, name, shift_type)
            VALUES ('08:00', '16:00', 'uya', 'Утро УЯ', 'morning')
            RETURNING id
        """)).scalar_one())
        conn.execute(text("""
            INSERT INTO schedule (shift_date, iiko_id, shift_type_id, is_active)
            VALUES ('2026-12-15', '990001', :st, 1)
        """), {"st": st_uy})

    custom_cat = announcements.create_category(engine, "Обучение", color="#123456", important=True)

    # Включаемые анонсы (в декабре 2026, с start_at, не swap и не schedule).
    ann_event = announcements.create(
        engine, "event", "Новогодний каппинг", "Дегустация", user_id, "Админ",
        start_at="2026-12-15T14:00", pinned=False,
    )
    ann_general = announcements.create(
        engine, "general", "Проверка воды", "Важно", user_id, "Админ",
        start_at="2026-12-15T09:30", pinned=True,
    )
    ann_custom = announcements.create(
        engine, custom_cat, "Мастер-класс латте", "Интенсив", user_id, "Админ",
        start_at="2026-12-20T18:00", pinned=False,
    )

    # Исключаемые анонсы: swap, schedule, без даты, другой месяц.
    announcements.create(
        engine, "swap", "Замены · Тест", "swap", user_id, "Админ",
        start_at="2026-12-15T10:00",
    )
    announcements.create(
        engine, "schedule", "График опубликован", "schedule", user_id, "Админ",
        start_at="2026-12-15T11:00",
    )
    announcements.create(
        engine, "event", "Анонс без даты", "no date", user_id, "Админ",
        start_at=None,
    )
    announcements.create(
        engine, "event", "Январское собрание", "other month", user_id, "Админ",
        start_at="2027-01-05T12:00",
    )

    return {
        "user_id": user_id,
        "custom_cat": custom_cat,
        "ann_ids": {"event": ann_event, "general": ann_general, "custom": ann_custom},
    }


def _check_calendar_announcements(client: TestClient, seed: dict[str, Any]) -> None:
    response = client.get("/api/calendar?year=2026&month=12")
    assert response.status_code == 200, response.text
    data = response.json()

    assert "announcements" in data, "Ответ /api/calendar должен содержать announcements"
    anns = data["announcements"]
    titles = [item["title"] for item in anns]
    assert titles == [
        "Проверка воды",
        "Новогодний каппинг",
        "Мастер-класс латте",
    ], f"Неожиданный список или порядок анонсов: {titles}"

    by_title = {item["title"]: item for item in anns}
    assert by_title["Проверка воды"]["date"] == "2026-12-15"
    assert by_title["Проверка воды"]["time"] == "09:30"
    assert by_title["Проверка воды"]["pinned"] is True
    assert by_title["Проверка воды"]["color"] == "#7b8794"

    assert by_title["Новогодний каппинг"]["date"] == "2026-12-15"
    assert by_title["Новогодний каппинг"]["time"] == "14:00"
    assert by_title["Новогодний каппинг"]["color"] == "#c9a227"

    assert by_title["Мастер-класс латте"]["date"] == "2026-12-20"
    assert by_title["Мастер-класс латте"]["time"] == "18:00"
    assert by_title["Мастер-класс латте"]["category"] == seed["custom_cat"]
    assert by_title["Мастер-класс латте"]["color"] == "#123456"

    # swap, schedule, без даты и другой месяц не должны попадать в ответ.
    forbidden = {"Замены · Тест", "График опубликован", "Анонс без даты", "Январское собрание"}
    assert not (forbidden & set(titles)), f"Попали лишние анонсы: {forbidden & set(titles)}"

    # Если модуль анонсов выключен — возвращается пустой список.
    modules.save_module_enabled(engine, "announcements", False)
    try:
        disabled_resp = client.get("/api/calendar?year=2026&month=12")
        assert disabled_resp.status_code == 200
        assert disabled_resp.json()["announcements"] == []
    finally:
        modules.save_module_enabled(engine, "announcements", True)


def _check_html_shell(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200, response.text
    html = response.text
    for marker in (
        "calendar-day-view.js",
        'id="calendar-point-filters"',
        'id="daycal-shell"',
        'id="cal-mode-fab"',
        'id="cal-fab-toggle"',
        'data-cal-fab-mode="matrix"',
        'data-cal-fab-mode="month"',
        'data-cal-fab-mode="week"',
        'data-cal-fab-mode="day"',
        'id="i-cal-matrix"',
        'id="i-cal-month"',
        'id="i-cal-week"',
        'id="i-cal-day"',
        'id="calendar-today-btn"',
    ):
        assert marker in html, f"Не найден маркер в HTML: {marker}"

    for removed in ('id="calendar-view-switch"', 'id="daycal-zoom"'):
        assert removed not in html, f"Старый переключатель не должен оставаться в HTML: {removed}"

    # calendar-day-view.js должен подключаться ДО app.js, иначе setupDashboard()
    # вызовет window.NeftCalendarView?.configure(...) до загрузки модуля.
    assert html.index("calendar-day-view.js") < html.index("/static/app.js"), (
        "calendar-day-view.js должен загружаться раньше /static/app.js"
    )

    # Проверяем прямой вызов сервиса с пустым периодом.
    with engine.connect():
        empty_list = announcements.list_for_calendar_period(
            engine,
            calendar_service.date(2025, 1, 1),
            calendar_service.date(2025, 1, 31),
        )
        assert empty_list == []


def main() -> None:
    with TestClient(app) as client:
        seed = _seed_data()
        _auth_cookie(client, seed["user_id"])
        _check_calendar_announcements(client, seed)
        _check_html_shell(client)
    print("OK: calendar day view tests passed")


if __name__ == "__main__":
    main()
