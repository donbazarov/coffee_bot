"""Самопроверка модуля пожеланий по графику (`bot/web/schedule_wishes.py`).

Запуск:
    .\\venv\\Scripts\\python.exe tests/test_schedule_wishes.py
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import bot.config  # noqa: E402

_TMP_DIR = Path(tempfile.mkdtemp(prefix="coffee-wishes-test-"))
_DB_PATH = _TMP_DIR / "test.db"

bot.config.BotConfig.database_url = "sqlite:///" + str(_DB_PATH).replace("\\", "/")
bot.config.BotConfig.telegram_outbound_enabled = False
os.environ["WEB_SESSION_SECRET"] = "selftest-wishes-secret"
os.environ["ENCRYPTION_KEY"] = "St0wfNZ6vgoX8WjYyK9PXRRq4Gk6xZazmG85Z4EbyUw="
os.environ["ISDAYOFF_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from bot.database.models import engine  # noqa: E402
from bot.web import access_roles, auth, schedule_wishes, work_points  # noqa: E402
from bot.web.app import app  # noqa: E402


def _cleanup() -> None:
    engine.dispose()
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup)


def _auth_headers(client: TestClient, user_id: int) -> dict[str, str]:
    cookie, csrf = auth.create_session(user_id, epoch=0)
    client.cookies.set(auth.COOKIE_NAME, cookie)
    return {"X-CSRF-Token": csrf}


def _seed_data() -> dict[str, int]:
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT OR REPLACE INTO role_access_config
                (role_key, title, access_level, description, is_active, sort_order)
            VALUES
                ('barista', 'Бариста', 1, '', 1, 10),
                ('mentor', 'Наставник', 3, '', 1, 20),
                ('admin', 'Управляющий', 4, '', 1, 30)
        """))
        conn.execute(text("""
            INSERT OR REPLACE INTO work_points (code, title, title_alias, color, sort_order, is_active)
            VALUES
                ('uya', 'Университетская', 'УЯ', '#2a9d8f', 10, 1),
                ('de', 'Декабристов', 'ДЕ', '#e76f51', 20, 1)
        """))
        uid_barista = int(conn.execute(text("""
            INSERT INTO users (name, display_name, iiko_id, role, avatar_rev, is_active, session_epoch, min_hours, opt_hours, max_hours)
            VALUES ('Аня Бариста', 'Аня', 2001, 'barista', 0, 1, 0, 90, 120, 150)
        """)).lastrowid)
        conn.execute(text("INSERT OR IGNORE INTO user_roles (user_id, role_key) VALUES (:u, 'barista')"), {"u": uid_barista})

        uid_mentor = int(conn.execute(text("""
            INSERT INTO users (name, display_name, iiko_id, role, avatar_rev, is_active, session_epoch)
            VALUES ('Олег Наставник', 'Олег', 2002, 'mentor', 0, 1, 0)
        """)).lastrowid)
        conn.execute(text("INSERT OR IGNORE INTO user_roles (user_id, role_key) VALUES (:u, 'mentor')"), {"u": uid_mentor})

        uid_admin = int(conn.execute(text("""
            INSERT INTO users (name, display_name, iiko_id, role, avatar_rev, is_active, session_epoch)
            VALUES ('Лида Управляющий', 'Лида', 2003, 'admin', 0, 1, 0)
        """)).lastrowid)
        conn.execute(text("INSERT OR IGNORE INTO user_roles (user_id, role_key) VALUES (:u, 'admin')"), {"u": uid_admin})

        st_id = int(conn.execute(text("""
            INSERT INTO shift_types (start_time, end_time, point, name, shift_type)
            VALUES ('15:00', '23:00', 'uya', 'Вечер УЯ', 'evening')
        """)).lastrowid)
        conn.execute(text("""
            INSERT INTO schedule (shift_date, iiko_id, shift_type_id, is_active)
            VALUES
                ('2026-11-30', '2001', :st, 1),
                ('2026-11-20', '2001', :st, 1)
        """), {"st": st_id})

    access_roles.refresh(engine)
    return {"barista": uid_barista, "mentor": uid_mentor, "admin": uid_admin}


def test_schema_and_system_wishes(client: TestClient, ids: dict[str, int]) -> None:
    schedule_wishes.initialize_schema(engine)
    schedule_wishes.initialize_schema(engine)

    headers = _auth_headers(client, ids["barista"])
    resp = client.get("/api/schedule-wishes/me")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["rules"] == {
        "allow_morning_after_evening": True,
        "allow_morning_after_overlap": True,
        "max_consecutive_shifts": None,
    }
    assert set(data["weekdays"].keys()) == {str(i) for i in range(7)}
    assert data["weekdays"]["0"] == {"shift_kinds": [], "point_codes": []}

    patch = client.patch(
        "/api/schedule-wishes/me",
        headers=headers,
        json={
            "rules": {
                "allow_morning_after_evening": False,
                "allow_morning_after_overlap": False,
                "max_consecutive_shifts": 4,
            },
            "weekdays": {
                "0": {"shift_kinds": ["overlap", "morning"], "point_codes": []},
                "1": {"shift_kinds": ["morning", "dayoff"], "point_codes": ["uya"]},
                "3": {"shift_kinds": ["overlap"], "point_codes": ["uya", "de"]},
                "4": {"shift_kinds": [], "point_codes": ["uya"]},
            },
        },
    )
    assert patch.status_code == 200, patch.text
    saved = patch.json()
    assert saved["rules"]["allow_morning_after_evening"] is False
    assert saved["rules"]["allow_morning_after_overlap"] is False
    assert saved["rules"]["max_consecutive_shifts"] == 4
    # Канонический порядок: morning, overlap, evening
    assert saved["weekdays"]["0"] == {"shift_kinds": ["morning", "overlap"], "point_codes": []}
    # dayoff сбрасывает все остальные времена и точки
    assert saved["weekdays"]["1"] == {"shift_kinds": ["dayoff"], "point_codes": []}
    assert saved["weekdays"]["3"] == {"shift_kinds": ["overlap"], "point_codes": ["uya", "de"]}
    assert saved["weekdays"]["4"] == {"shift_kinds": [], "point_codes": ["uya"]}

    bad_max = client.patch(
        "/api/schedule-wishes/me",
        headers=headers,
        json={"rules": {"max_consecutive_shifts": 8}},
    )
    assert bad_max.status_code == 422

    bad_kind = client.patch(
        "/api/schedule-wishes/me",
        headers=headers,
        json={"weekdays": {"2": {"shift_kinds": ["night"], "point_codes": []}}},
    )
    assert bad_kind.status_code == 422

    inf_patch = client.patch(
        "/api/schedule-wishes/me",
        headers=headers,
        json={"rules": {"max_consecutive_shifts": None}},
    )
    assert inf_patch.status_code == 200
    assert inf_patch.json()["rules"]["max_consecutive_shifts"] is None


def test_local_wishes_override_and_reset(client: TestClient, ids: dict[str, int]) -> None:
    headers = _auth_headers(client, ids["barista"])
    save = client.patch(
        "/api/schedule-wishes/local",
        headers=headers,
        json={
            "updates": [
                {"date": "2026-12-07", "mode": "set", "shift_kinds": [], "point_codes": []},
                {"date": "2026-12-08", "mode": "set", "shift_kinds": ["evening", "overlap"], "point_codes": ["de", "uya"]},
                {"date": "2026-12-09", "mode": "set", "shift_kinds": ["dayoff"], "point_codes": ["uya"]},
            ]
        },
    )
    assert save.status_code == 200, save.text
    assert save.json()["updated"] == 3

    fetched = client.get("/api/schedule-wishes/local?year=2026&month=12")
    assert fetched.status_code == 200, fetched.text
    local = fetched.json()["local"]
    assert local["2026-12-07"] == {"shift_kinds": [], "point_codes": []}
    assert local["2026-12-08"] == {"shift_kinds": ["overlap", "evening"], "point_codes": ["de", "uya"]}
    assert local["2026-12-09"] == {"shift_kinds": ["dayoff"], "point_codes": []}

    reset = client.patch(
        "/api/schedule-wishes/local",
        headers=headers,
        json={"updates": [{"date": "2026-12-07", "mode": "reset"}]},
    )
    assert reset.status_code == 200
    local_after = client.get("/api/schedule-wishes/local?year=2026&month=12").json()["local"]
    assert "2026-12-07" not in local_after


def test_team_wishes_permissions_workload_and_tail(client: TestClient, ids: dict[str, int]) -> None:
    _auth_headers(client, ids["barista"])
    forbidden = client.get("/api/schedule-wishes/team?year=2026&month=12")
    assert forbidden.status_code == 403

    _auth_headers(client, ids["mentor"])
    ok = client.get("/api/schedule-wishes/team?year=2026&month=12")
    assert ok.status_code == 200, ok.text
    payload = ok.json()
    b_entry = payload["users"][str(ids["barista"])]
    assert b_entry["rules"]["allow_morning_after_evening"] is False
    assert b_entry["weekdays"]["3"] == {"shift_kinds": ["overlap"], "point_codes": ["uya", "de"]}
    assert b_entry["workload"] == {"min_hours": 90, "opt_hours": 120, "max_hours": 150}
    assert "2026-12-08" in b_entry["local"]

    tail_dates = [row["date"] for row in payload["prev_tail_shifts"]]
    assert "2026-11-30" in tail_dates
    assert "2026-11-20" not in tail_dates


def test_work_point_rename_cascades_json_arrays(ids: dict[str, int]) -> None:
    with engine.connect() as conn:
        de_id = int(conn.execute(text("SELECT id FROM work_points WHERE code = 'de'")).scalar_one())
    work_points.update_point(engine, de_id, {"code": "dek"})
    with engine.connect() as conn:
        wd_json = conn.execute(text("""
            SELECT point_codes FROM user_weekday_wishes
            WHERE user_id = :u AND weekday = 3
        """), {"u": ids["barista"]}).scalar_one()
        dt_json = conn.execute(text("""
            SELECT point_codes FROM user_date_wishes
            WHERE user_id = :u AND wish_date = '2026-12-08'
        """), {"u": ids["barista"]}).scalar_one()
    assert json.loads(wd_json) == ["uya", "dek"]
    assert json.loads(dt_json) == ["dek", "uya"]


def test_profile_and_calendar_events(client: TestClient, ids: dict[str, int]) -> None:
    headers = _auth_headers(client, ids["barista"])
    bad_gender = client.patch("/api/profile", headers=headers, json={"gender": "other"})
    assert bad_gender.status_code == 422

    bad_date = client.patch("/api/profile", headers=headers, json={"birth_date": "2099-01-01"})
    assert bad_date.status_code == 422

    ok = client.patch(
        "/api/profile",
        headers=headers,
        json={"gender": "female", "birth_date": "1998-12-18"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["gender"] == "female"
    assert ok.json()["birth_date"] == "1998-12-18"

    cal = client.get("/api/calendar?year=2026&month=12")
    assert cal.status_code == 200, cal.text
    data = cal.json()
    assert "holidays" in data and "non_working_dates" in data and "birthdays" in data
    assert any(b["employee_id"] == ids["barista"] and b["date"] == "2026-12-18" for b in data["birthdays"])

    cal_jan = client.get("/api/calendar?year=2026&month=1")
    assert cal_jan.status_code == 200
    assert any(h["date"] == "2026-01-01" and h["is_holiday"] for h in cal_jan.json()["holidays"])


def test_html_shell() -> None:
    html = Path("bot/web/templates/index.html").read_text(encoding="utf-8")
    for marker in (
        "/static/schedule-wishes.js?v={{ static_version }}",
        'id="edit-wishes-toggle"',
        'id="matrix-wishes-tools"',
        'id="wishes-open-system"',
        'id="matrix-wishes-bar"',
        'id="wishes-month-cal"',
        'id="schedule-wishes-panel"',
        'id="schedule-wishes-form"',
        'id="wishes-consecutive-slider"',
        'id="wish-cell-dialog"',
        'id="wish-cell-kinds"',
        'id="wish-cell-points"',
        'id="wish-warning-dialog"',
        'id="profile-gender-input"',
        'id="profile-birthdate-input"',
        'class="calendar-today-dot"',
    ):
        assert marker in html, f"Не найден маркер {marker} в index.html"
    assert html.index('id="edit-wishes-toggle"') < html.index('id="edit-swaps-toggle"')
    assert html.index('id="month-previous"') < html.index('id="calendar-today-btn"') < html.index('id="month-next"')


def main() -> None:
    with TestClient(app) as client:
        ids = _seed_data()
        test_schema_and_system_wishes(client, ids)
        test_local_wishes_override_and_reset(client, ids)
        test_team_wishes_permissions_workload_and_tail(client, ids)
        test_work_point_rename_cascades_json_arrays(ids)
        test_profile_and_calendar_events(client, ids)
        test_html_shell()
    print("OK: all schedule_wishes tests passed")


if __name__ == "__main__":
    main()
