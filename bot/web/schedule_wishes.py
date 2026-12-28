"""Пожелания сотрудников по графику смен (системные и локальные).

Поддерживается множественный выбор времени смены (`shift_kinds`) и точек
(`point_codes`):

1. `user_schedule_rules` — личные ограничения сотрудника:
   - можно ли ставить утро после вечера;
   - можно ли ставить утро после пересмена;
   - максимум смен подряд (`1..7`, `NULL` — без ограничений / бесконечность).
2. `user_weekday_wishes` — системные пожелания по дням недели (`0` = Пн .. `6` = Вс):
   JSON-массивы `shift_kinds` (`morning`, `overlap`, `evening`, `dayoff`) и
   `point_codes` (коды из `work_points`). Пустые массивы — «без разницы».
3. `user_date_wishes` — локальные переопределения на конкретные даты месяца.
   Явная запись с `([], [])` означает «без разницы» поверх системного
   пожелания на этот день недели.

Legacy-колонки `shift_kind` и `point_code` сохранены для обратной совместимости:
при 1 значении туда дублируется единственное значение, при 0 или ≥2 — `NULL`.
"""

from __future__ import annotations

import calendar as _calendar
import json
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.engine import Engine

from bot.database.models import engine
from bot.web import workload_service, work_points
from bot.web.calendar_service import _ensure_columns, _time_text
from bot.web.deps import require_csrf, require_permission, require_user

router = APIRouter(prefix="/api/schedule-wishes", tags=["schedule-wishes"])

WORK_SHIFT_KINDS = ("morning", "overlap", "evening")
VALID_SHIFT_KINDS = (*WORK_SHIFT_KINDS, "dayoff")
MAX_LOCAL_UPDATES = 100
DEFAULT_RULES: dict[str, Any] = {
    "allow_morning_after_evening": True,
    "allow_morning_after_overlap": True,
    "max_consecutive_shifts": None,
}


def initialize_schema(db_engine: Engine) -> None:
    """Создаёт таблицы системных и локальных пожеланий и докатывает колонки."""
    with db_engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS user_schedule_rules (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                allow_morning_after_evening INTEGER NOT NULL DEFAULT 1,
                allow_morning_after_overlap INTEGER NOT NULL DEFAULT 1,
                max_consecutive_shifts INTEGER,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS user_weekday_wishes (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
                shift_kind TEXT CHECK (shift_kind IS NULL OR shift_kind IN ('morning', 'overlap', 'evening', 'dayoff')),
                point_code TEXT,
                shift_kinds TEXT,
                point_codes TEXT,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, weekday)
            )
        """))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS user_date_wishes (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                wish_date TEXT NOT NULL,
                shift_kind TEXT CHECK (shift_kind IS NULL OR shift_kind IN ('morning', 'overlap', 'evening', 'dayoff')),
                point_code TEXT,
                shift_kinds TEXT,
                point_codes TEXT,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, wish_date)
            )
        """))
        if db_engine.dialect.name == "sqlite":
            _ensure_columns(connection, "user_weekday_wishes", {
                "shift_kinds": "TEXT",
                "point_codes": "TEXT",
            })
            _ensure_columns(connection, "user_date_wishes", {
                "shift_kinds": "TEXT",
                "point_codes": "TEXT",
            })
        connection.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_user_date_wishes_date
            ON user_date_wishes (wish_date, user_id)
        """))


def _empty_wish() -> dict[str, list[str]]:
    return {"shift_kinds": [], "point_codes": []}


def _empty_weekdays() -> dict[str, dict[str, list[str]]]:
    return {str(day): _empty_wish() for day in range(7)}


def _default_workload() -> dict[str, int]:
    return {
        "min_hours": int(workload_service.DEFAULT_MIN_HOURS),
        "opt_hours": int(workload_service.DEFAULT_OPT_HOURS),
        "max_hours": int(workload_service.DEFAULT_MAX_HOURS),
    }


def _rules_from_row(row: Any | None) -> dict[str, Any]:
    if row is None:
        return dict(DEFAULT_RULES)
    max_val = row["max_consecutive_shifts"]
    return {
        "allow_morning_after_evening": bool(row["allow_morning_after_evening"]),
        "allow_morning_after_overlap": bool(row["allow_morning_after_overlap"]),
        "max_consecutive_shifts": int(max_val) if max_val is not None else None,
    }


def _parse_json_list(raw: Any, fallback: Any) -> list[str]:
    if raw is not None and str(raw).strip() != "":
        try:
            parsed = json.loads(str(raw))
            if isinstance(parsed, list):
                return [str(v).strip() for v in parsed if v is not None and str(v).strip()]
        except ValueError:
            pass
    if fallback is not None and str(fallback).strip() != "":
        return [str(fallback).strip()]
    return []


def _parse_wish_row(row: Any) -> dict[str, list[str]]:
    raw_kinds = _parse_json_list(row.get("shift_kinds"), row.get("shift_kind"))
    if "dayoff" in raw_kinds:
        return {"shift_kinds": ["dayoff"], "point_codes": []}
    kinds = [k for k in WORK_SHIFT_KINDS if k in raw_kinds]
    raw_points = _parse_json_list(row.get("point_codes"), row.get("point_code"))
    points: list[str] = []
    seen: set[str] = set()
    for code in raw_points:
        if code not in seen:
            seen.add(code)
            points.append(code)
    return {"shift_kinds": kinds, "point_codes": points}


def _normalize_wish_lists(db_engine: Engine, item: dict[str, Any]) -> tuple[list[str], list[str]]:
    # Поддерживаем и новые списки shift_kinds/point_codes, и legacy-поля shift_kind/point_code.
    if "shift_kinds" in item and item["shift_kinds"] is not None:
        raw_kinds_val = item["shift_kinds"]
        if not isinstance(raw_kinds_val, list):
            raise ValueError("Поле shift_kinds должно быть списком")
        raw_kinds = raw_kinds_val
    elif "shift_kind" in item and item["shift_kind"] not in (None, ""):
        raw_kinds = [item["shift_kind"]]
    else:
        raw_kinds = []

    cleaned_kinds: set[str] = set()
    for raw in raw_kinds:
        kind = str(raw or "").strip().lower()
        if not kind:
            continue
        if kind not in VALID_SHIFT_KINDS:
            raise ValueError("Неизвестный тип времени смены")
        cleaned_kinds.add(kind)

    if "dayoff" in cleaned_kinds:
        return ["dayoff"], []

    shift_kinds = [k for k in WORK_SHIFT_KINDS if k in cleaned_kinds]

    if "point_codes" in item and item["point_codes"] is not None:
        raw_points_val = item["point_codes"]
        if not isinstance(raw_points_val, list):
            raise ValueError("Поле point_codes должно быть списком")
        raw_points = raw_points_val
    elif "point_code" in item and item["point_code"] not in (None, ""):
        raw_points = [item["point_code"]]
    else:
        raw_points = []

    point_codes: list[str] = []
    seen_points: set[str] = set()
    for raw in raw_points:
        if raw is None or str(raw).strip() == "":
            continue
        code = work_points.normalize_point(db_engine, raw, allow_none=False)
        if code and code not in seen_points:
            seen_points.add(code)
            point_codes.append(code)

    return shift_kinds, point_codes


def _legacy_single(values: list[str]) -> str | None:
    return values[0] if len(values) == 1 else None


def _validate_year_month(year: int, month: int) -> tuple[date, date]:
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        raise ValueError("Некорректный месяц")
    first_day = date(year, month, 1)
    last_day = date(year, month, _calendar.monthrange(year, month)[1])
    return first_day, last_day


def _validate_rules_payload(payload: Any, current: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Поле rules должно быть объектом")
    allowed = {"allow_morning_after_evening", "allow_morning_after_overlap", "max_consecutive_shifts"}
    if set(payload) - allowed:
        raise ValueError("Переданы неизвестные поля правил")
    merged = dict(current)
    for key in ("allow_morning_after_evening", "allow_morning_after_overlap"):
        if key in payload:
            value = payload[key]
            if not isinstance(value, bool):
                raise ValueError("Флаги правил должны быть boolean")
            merged[key] = value
    if "max_consecutive_shifts" in payload:
        value = payload["max_consecutive_shifts"]
        if value is None or value == "":
            merged["max_consecutive_shifts"] = None
        else:
            if isinstance(value, bool):
                raise ValueError("Максимум смен подряд должен быть целым числом от 1 до 7 или null")
            try:
                parsed = int(value)
            except (TypeError, ValueError) as error:
                raise ValueError("Максимум смен подряд должен быть целым числом от 1 до 7 или null") from error
            if parsed < 1 or parsed > 7:
                raise ValueError("Максимум смен подряд должен быть от 1 до 7 или без ограничений")
            merged["max_consecutive_shifts"] = parsed
    return merged


def get_system_wishes(db_engine: Engine, user_id: int) -> dict[str, Any]:
    with db_engine.connect() as connection:
        rule_row = connection.execute(text("""
            SELECT allow_morning_after_evening, allow_morning_after_overlap, max_consecutive_shifts
            FROM user_schedule_rules
            WHERE user_id = :user_id
        """), {"user_id": user_id}).mappings().first()
        day_rows = connection.execute(text("""
            SELECT weekday, shift_kind, point_code, shift_kinds, point_codes
            FROM user_weekday_wishes
            WHERE user_id = :user_id
        """), {"user_id": user_id}).mappings().all()
    weekdays = _empty_weekdays()
    for row in day_rows:
        wd = int(row["weekday"])
        if 0 <= wd <= 6:
            weekdays[str(wd)] = _parse_wish_row(row)
    return {
        "rules": _rules_from_row(rule_row),
        "weekdays": weekdays,
    }


def save_system_wishes(db_engine: Engine, user_id: int, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Ожидался объект пожеланий")
    if set(payload) - {"rules", "weekdays"}:
        raise ValueError("Переданы неизвестные поля пожеланий")

    current = get_system_wishes(db_engine, user_id)
    next_rules: dict[str, Any] | None = None
    if "rules" in payload and payload["rules"] is not None:
        next_rules = _validate_rules_payload(payload["rules"], current["rules"])

    weekday_updates: list[tuple[int, list[str], list[str]]] = []
    if "weekdays" in payload and payload["weekdays"] is not None:
        raw_weekdays = payload["weekdays"]
        if not isinstance(raw_weekdays, dict):
            raise ValueError("Поле weekdays должно быть объектом")
        for key, item in raw_weekdays.items():
            try:
                wd = int(key)
            except (TypeError, ValueError) as error:
                raise ValueError("День недели должен быть числом от 0 до 6") from error
            if wd < 0 or wd > 6:
                raise ValueError("День недели должен быть числом от 0 до 6")
            if item is None:
                weekday_updates.append((wd, [], []))
                continue
            if not isinstance(item, dict):
                raise ValueError("Пожелание дня недели должно быть объектом")
            shift_kinds, point_codes = _normalize_wish_lists(db_engine, item)
            weekday_updates.append((wd, shift_kinds, point_codes))

    with db_engine.begin() as connection:
        if next_rules is not None:
            connection.execute(text("""
                INSERT INTO user_schedule_rules (
                    user_id, allow_morning_after_evening, allow_morning_after_overlap,
                    max_consecutive_shifts, updated_at
                )
                VALUES (
                    :user_id, :after_evening, :after_overlap,
                    :max_consecutive, CURRENT_TIMESTAMP
                )
                ON CONFLICT(user_id) DO UPDATE SET
                    allow_morning_after_evening = excluded.allow_morning_after_evening,
                    allow_morning_after_overlap = excluded.allow_morning_after_overlap,
                    max_consecutive_shifts = excluded.max_consecutive_shifts,
                    updated_at = CURRENT_TIMESTAMP
            """), {
                "user_id": user_id,
                "after_evening": int(next_rules["allow_morning_after_evening"]),
                "after_overlap": int(next_rules["allow_morning_after_overlap"]),
                "max_consecutive": next_rules["max_consecutive_shifts"],
            })
        for wd, shift_kinds, point_codes in weekday_updates:
            if not shift_kinds and not point_codes:
                connection.execute(text("""
                    DELETE FROM user_weekday_wishes
                    WHERE user_id = :user_id AND weekday = :weekday
                """), {"user_id": user_id, "weekday": wd})
            else:
                connection.execute(text("""
                    INSERT INTO user_weekday_wishes (
                        user_id, weekday, shift_kind, point_code,
                        shift_kinds, point_codes, updated_at
                    )
                    VALUES (
                        :user_id, :weekday, :shift_kind, :point_code,
                        :shift_kinds, :point_codes, CURRENT_TIMESTAMP
                    )
                    ON CONFLICT(user_id, weekday) DO UPDATE SET
                        shift_kind = excluded.shift_kind,
                        point_code = excluded.point_code,
                        shift_kinds = excluded.shift_kinds,
                        point_codes = excluded.point_codes,
                        updated_at = CURRENT_TIMESTAMP
                """), {
                    "user_id": user_id,
                    "weekday": wd,
                    "shift_kind": _legacy_single(shift_kinds),
                    "point_code": _legacy_single(point_codes),
                    "shift_kinds": json.dumps(shift_kinds, ensure_ascii=False),
                    "point_codes": json.dumps(point_codes, ensure_ascii=False),
                })

    return get_system_wishes(db_engine, user_id)


def get_local_wishes(db_engine: Engine, user_id: int, year: int, month: int) -> dict[str, Any]:
    first_day, last_day = _validate_year_month(year, month)
    system = get_system_wishes(db_engine, user_id)
    with db_engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT wish_date, shift_kind, point_code, shift_kinds, point_codes
            FROM user_date_wishes
            WHERE user_id = :user_id
              AND wish_date >= :first_day
              AND wish_date <= :last_day
            ORDER BY wish_date
        """), {
            "user_id": user_id,
            "first_day": first_day.isoformat(),
            "last_day": last_day.isoformat(),
        }).mappings().all()
    local = {
        str(row["wish_date"])[:10]: _parse_wish_row(row)
        for row in rows
    }
    return {
        "year": year,
        "month": month,
        "rules": system["rules"],
        "weekdays": system["weekdays"],
        "local": local,
    }


def save_local_wishes(db_engine: Engine, user_id: int, updates: Any) -> dict[str, Any]:
    if not isinstance(updates, list):
        raise ValueError("Ожидался список изменений пожеланий")
    if len(updates) > MAX_LOCAL_UPDATES:
        raise ValueError(f"Превышен лимит в {MAX_LOCAL_UPDATES} дат за один запрос")

    prepared: list[tuple[str, str, list[str], list[str]]] = []
    for item in updates:
        if not isinstance(item, dict):
            raise ValueError("Каждое изменение должно быть объектом")
        raw_date = str(item.get("date") or "").strip()
        try:
            wish_date = date.fromisoformat(raw_date).isoformat()
        except ValueError as error:
            raise ValueError("Некорректная дата пожелания (нужен формат ГГГГ-ММ-ДД)") from error
        mode = str(item.get("mode") or "set").strip().lower()
        if mode not in {"set", "reset"}:
            raise ValueError("Режим изменения должен быть 'set' или 'reset'")
        if mode == "reset":
            prepared.append((wish_date, "reset", [], []))
            continue
        shift_kinds, point_codes = _normalize_wish_lists(db_engine, item)
        prepared.append((wish_date, "set", shift_kinds, point_codes))

    with db_engine.begin() as connection:
        for wish_date, mode, shift_kinds, point_codes in prepared:
            if mode == "reset":
                connection.execute(text("""
                    DELETE FROM user_date_wishes
                    WHERE user_id = :user_id AND wish_date = :wish_date
                """), {"user_id": user_id, "wish_date": wish_date})
            else:
                connection.execute(text("""
                    INSERT INTO user_date_wishes (
                        user_id, wish_date, shift_kind, point_code,
                        shift_kinds, point_codes, updated_at
                    )
                    VALUES (
                        :user_id, :wish_date, :shift_kind, :point_code,
                        :shift_kinds, :point_codes, CURRENT_TIMESTAMP
                    )
                    ON CONFLICT(user_id, wish_date) DO UPDATE SET
                        shift_kind = excluded.shift_kind,
                        point_code = excluded.point_code,
                        shift_kinds = excluded.shift_kinds,
                        point_codes = excluded.point_codes,
                        updated_at = CURRENT_TIMESTAMP
                """), {
                    "user_id": user_id,
                    "wish_date": wish_date,
                    "shift_kind": _legacy_single(shift_kinds),
                    "point_code": _legacy_single(point_codes),
                    "shift_kinds": json.dumps(shift_kinds, ensure_ascii=False),
                    "point_codes": json.dumps(point_codes, ensure_ascii=False),
                })

    return {"ok": True, "updated": len(prepared)}


def get_team_wishes(db_engine: Engine, year: int, month: int) -> dict[str, Any]:
    first_day, last_day = _validate_year_month(year, month)
    tail_start = first_day - timedelta(days=7)
    tail_end = first_day - timedelta(days=1)

    with db_engine.connect() as connection:
        active_users = connection.execute(text("""
            SELECT id, min_hours, opt_hours, max_hours
            FROM users
            WHERE is_active = 1
        """)).mappings().all()
        rule_rows = connection.execute(text("""
            SELECT r.user_id, r.allow_morning_after_evening,
                   r.allow_morning_after_overlap, r.max_consecutive_shifts
            FROM user_schedule_rules AS r
            JOIN users AS u ON u.id = r.user_id AND u.is_active = 1
        """)).mappings().all()
        weekday_rows = connection.execute(text("""
            SELECT w.user_id, w.weekday, w.shift_kind, w.point_code,
                   w.shift_kinds, w.point_codes
            FROM user_weekday_wishes AS w
            JOIN users AS u ON u.id = w.user_id AND u.is_active = 1
        """)).mappings().all()
        date_rows = connection.execute(text("""
            SELECT d.user_id, d.wish_date, d.shift_kind, d.point_code,
                   d.shift_kinds, d.point_codes
            FROM user_date_wishes AS d
            JOIN users AS u ON u.id = d.user_id AND u.is_active = 1
            WHERE d.wish_date >= :first_day AND d.wish_date <= :last_day
        """), {
            "first_day": first_day.isoformat(),
            "last_day": last_day.isoformat(),
        }).mappings().all()
        tail_rows = connection.execute(text("""
            SELECT u.id AS user_id, s.shift_date, st.start_time, st.end_time,
                   st.point, st.shift_type
            FROM schedule AS s
            JOIN shift_types AS st ON st.id = s.shift_type_id
            JOIN users AS u ON CAST(u.iiko_id AS TEXT) = s.iiko_id AND u.is_active = 1
            WHERE s.shift_date >= :tail_start
              AND s.shift_date <= :tail_end
              AND COALESCE(s.is_active, 1) = 1
            ORDER BY s.shift_date, st.start_time
        """), {
            "tail_start": tail_start.isoformat(),
            "tail_end": tail_end.isoformat(),
        }).mappings().all()

    defaults = _default_workload()
    users_map: dict[str, dict[str, Any]] = {}
    for row in active_users:
        users_map[str(int(row["id"]))] = {
            "rules": dict(DEFAULT_RULES),
            "weekdays": _empty_weekdays(),
            "local": {},
            "workload": {
                "min_hours": int(row["min_hours"]) if row["min_hours"] is not None else defaults["min_hours"],
                "opt_hours": int(row["opt_hours"]) if row["opt_hours"] is not None else defaults["opt_hours"],
                "max_hours": int(row["max_hours"]) if row["max_hours"] is not None else defaults["max_hours"],
            },
        }
    for row in rule_rows:
        entry = users_map.setdefault(str(int(row["user_id"])), {
            "rules": dict(DEFAULT_RULES), "weekdays": _empty_weekdays(), "local": {}, "workload": dict(defaults),
        })
        entry["rules"] = _rules_from_row(row)
    for row in weekday_rows:
        entry = users_map.setdefault(str(int(row["user_id"])), {
            "rules": dict(DEFAULT_RULES), "weekdays": _empty_weekdays(), "local": {}, "workload": dict(defaults),
        })
        wd = int(row["weekday"])
        if 0 <= wd <= 6:
            entry["weekdays"][str(wd)] = _parse_wish_row(row)
    for row in date_rows:
        entry = users_map.setdefault(str(int(row["user_id"])), {
            "rules": dict(DEFAULT_RULES), "weekdays": _empty_weekdays(), "local": {}, "workload": dict(defaults),
        })
        entry["local"][str(row["wish_date"])[:10]] = _parse_wish_row(row)

    prev_tail_shifts = [
        {
            "employee_id": int(row["user_id"]),
            "date": str(row["shift_date"])[:10],
            "start": _time_text(row["start_time"]),
            "end": _time_text(row["end_time"]),
            "point": row["point"],
            "shift_type": row["shift_type"],
        }
        for row in tail_rows
    ]
    return {
        "year": year,
        "month": month,
        "users": users_map,
        "prev_tail_shifts": prev_tail_shifts,
    }


# --------------------------------------------------------------------------- #
# API-роуты
# --------------------------------------------------------------------------- #


@router.get("/me")
def my_system_wishes(user: dict[str, Any] = Depends(require_user)):
    return get_system_wishes(engine, int(user["id"]))


@router.patch("/me")
async def update_my_system_wishes(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    try:
        payload = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Некорректный JSON") from error
    try:
        return save_system_wishes(engine, int(user["id"]), payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/local")
def my_local_wishes(year: int, month: int, user: dict[str, Any] = Depends(require_user)):
    try:
        return get_local_wishes(engine, int(user["id"]), year, month)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.patch("/local")
async def update_my_local_wishes(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    try:
        payload = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Некорректный JSON") from error
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Ожидался объект с полем updates")
    try:
        return save_local_wishes(engine, int(user["id"]), payload.get("updates"))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/team")
def team_wishes(
    year: int,
    month: int,
    _: dict[str, Any] = Depends(require_permission("schedule_publish")),
):
    try:
        return get_team_wishes(engine, year, month)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
