"""Личный кабинет сотрудника: история часов по месяцам и модульный плацдарм.

Модуль строит персональную сводку для экрана «Личный кабинет» (`#profile-view`):

1. **История часов (`hours_history`)** — личные смены сотрудника за все месяцы
   с разбивкой по точкам, факту/остатку и сверкой с личными нормо-часами
   (`workload_service.get_user_workload`). Расчёт длительности и границ ночных
   смен переиспользует `calendar_service.shift_bounds`, чтобы цифры 1-в-1
   совпадали с виджетом `#calendar-summary` на «Обзоре».

2. **Плацдарм модульных виджетов** — реестр слотов (`_WIDGETS`) с ленивым
   подключением провайдеров. Будущий модуль подключается в одну строку без
   правки ядра кабинета:

   ```python
   from bot.web import cabinet

   def my_provider(engine, user, year: int, month: int) -> dict:
       return {"metrics": [...], "items": [...], "note": "..."}

   cabinet.attach_provider("quality", my_provider)
   # либо новый слот:
   cabinet.register_widget({...}, provider=my_provider)
   ```

   Опциональные/выключенные модули (`module.<code>.enabled = "0"`) в `modules`
   проверяются до вызова провайдера: при выключенном `iiko_sync` слот `iiko`
   отдаётся со статусом `module_disabled` и делает **ноль** сетевых запросов.
"""

from __future__ import annotations

import calendar as _calendar
import logging
from datetime import date, datetime
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.engine import Engine

from bot.database.models import engine
from bot.web import access_roles, deps, modules, workload_service, work_points
from bot.web.calendar_service import app_timezone, shift_bounds
from bot.web.deps import require_user

logger = logging.getLogger("bot.web.cabinet")

router = APIRouter(prefix="/api/cabinet", tags=["cabinet"])

MONTH_NAMES = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
MONTH_SHORT_NAMES = (
    "Янв", "Фев", "Мар", "Апр", "Май", "Июн",
    "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек",
)

DEFAULT_TIMELINE_MONTHS = 6

WidgetProvider = Callable[[Engine, dict[str, Any], int, int], dict[str, Any]]

_WIDGETS: dict[str, dict[str, Any]] = {}


# --------------------------------------------------------------------------- #
# Реестр модульных виджетов (плацдарм)
# --------------------------------------------------------------------------- #


def register_widget(spec: dict[str, Any], provider: WidgetProvider | None = None) -> None:
    """Регистрирует слот виджета в личном кабинете."""
    code = str(spec.get("code") or "").strip()
    if not code:
        raise ValueError("Код виджета обязателен")
    entry = {
        "code": code,
        "title": str(spec.get("title") or code),
        "eyebrow": str(spec.get("eyebrow") or ""),
        "description": str(spec.get("description") or ""),
        "icon": str(spec.get("icon") or "i-spark"),
        "source_module": spec.get("source_module") or None,
        "permission": str(spec.get("permission") or ""),
        "view": str(spec.get("view") or ""),
        "slot": str(spec.get("slot") or "modules"),
        "supports_period": bool(spec.get("supports_period", True)),
        "show_when_disabled": bool(spec.get("show_when_disabled", False)),
        "allow_limited": bool(spec.get("allow_limited", False)),
        "order": int(spec.get("order", 100)),
        "provider": provider,
    }
    _WIDGETS[code] = entry


def attach_provider(code: str, provider: WidgetProvider) -> None:
    """Подключает провайдер данных к уже зарегистрированному слоту."""
    if code not in _WIDGETS:
        raise KeyError(f"Неизвестный виджет кабинета: {code}")
    _WIDGETS[code]["provider"] = provider


def detach_provider(code: str) -> None:
    """Отключает провайдер слота (возвращает слот в состояние `planned`)."""
    if code not in _WIDGETS:
        raise KeyError(f"Неизвестный виджет кабинета: {code}")
    _WIDGETS[code]["provider"] = None


def get_widget_spec(code: str) -> dict[str, Any] | None:
    entry = _WIDGETS.get(code)
    return dict(entry) if entry else None


def list_widget_specs() -> list[dict[str, Any]]:
    """Список зарегистрированных виджетов без callback-ссылок, в порядке отображения."""
    ordered = sorted(_WIDGETS.values(), key=lambda item: (item["order"], item["code"]))
    return [{k: v for k, v in item.items() if k != "provider"} for item in ordered]


def _module_flags(db_engine: Engine) -> dict[str, bool]:
    """Читает глобальные флаги `module.<code>.enabled` независимо от роли пользователя.

    `modules.load_modules` отфильтровывает админские модули вроде `iiko_sync`,
    поэтому для слота `iiko` состояние флага читаем напрямую из `web_app_settings`
    с учётом `default_enabled` из `modules.MODULES`.
    """
    with db_engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT key, value FROM web_app_settings WHERE key LIKE 'module.%.enabled'"
        )).mappings().all()
    stored = {str(row["key"]): str(row["value"]) for row in rows}
    flags: dict[str, bool] = {}
    for mod in modules.MODULES:
        code = mod["code"]
        default = "1" if mod.get("default_enabled", True) else "0"
        flags[code] = stored.get(f"module.{code}.enabled", default) == "1"
    return flags


def _widget_base(spec: dict[str, Any], *, module_enabled: bool, status: str,
                 data: dict[str, Any] | None = None, error: str = "") -> dict[str, Any]:
    payload: dict[str, Any] = {
        "code": spec["code"],
        "title": spec["title"],
        "eyebrow": spec["eyebrow"],
        "description": spec["description"],
        "icon": spec["icon"],
        "source_module": spec["source_module"],
        "view": spec["view"],
        "slot": spec["slot"],
        "supports_period": spec["supports_period"],
        "order": spec["order"],
        "module_enabled": module_enabled,
        "status": status,
        "data": data,
    }
    if error:
        payload["error"] = error
    return payload


def _resolve_widget(
    db_engine: Engine,
    user: dict[str, Any],
    spec: dict[str, Any],
    year: int,
    month: int,
    module_flags: dict[str, bool],
    *,
    viewer: dict[str, Any] | None = None,
    limited: bool = False,
) -> dict[str, Any] | None:
    permission = spec.get("permission") or ""
    if permission and not access_roles.allows(viewer or user, permission):
        return None

    if limited and not spec.get("allow_limited", False):
        return None

    source_module = spec.get("source_module")
    module_enabled = True if not source_module else module_flags.get(source_module, True)
    if not module_enabled:
        if not spec.get("show_when_disabled", False):
            return None
        return _widget_base(spec, module_enabled=False, status="module_disabled")

    provider: WidgetProvider | None = spec.get("provider")
    if provider is None:
        return _widget_base(spec, module_enabled=True, status="planned")

    try:
        if spec["code"] == "hours" and limited:
            data = hours_history(db_engine, user, year, month, limited=True)
        else:
            data = provider(db_engine, user, year, month)
    except Exception:
        logger.exception("Ошибка провайдера виджета кабинета '%s'", spec["code"])
        return _widget_base(
            spec,
            module_enabled=True,
            status="error",
            error="Не удалось загрузить данные модуля",
        )
    return _widget_base(spec, module_enabled=True, status="ready", data=data)


# --------------------------------------------------------------------------- #
# История часов по месяцам
# --------------------------------------------------------------------------- #


def _month_label(year: int, month: int) -> str:
    return f"{MONTH_NAMES[month - 1]} {year}"


def _month_short_label(year: int, month: int) -> str:
    return f"{MONTH_SHORT_NAMES[month - 1]} {str(year)[-2:]}"


def _month_status(year: int, month: int, now_year: int, now_month: int) -> str:
    if (year, month) < (now_year, now_month):
        return "past"
    if (year, month) > (now_year, now_month):
        return "future"
    return "current"


def _norm_state(total_hours: float, workload: dict[str, int]) -> str:
    if total_hours <= 0:
        return "empty"
    if total_hours < workload["min_hours"]:
        return "deficit"
    if total_hours > workload["max_hours"]:
        return "overload"
    return "ok"


def _recent_months(now_year: int, now_month: int, count: int = DEFAULT_TIMELINE_MONTHS) -> list[tuple[int, int]]:
    items: list[tuple[int, int]] = []
    y, m = now_year, now_month
    for _ in range(max(1, count)):
        items.append((y, m))
        m -= 1
        if m == 0:
            y -= 1
            m = 12
    return items


def _read_user_workload(db_engine: Engine, user_id: int) -> dict[str, int]:
    try:
        return workload_service.get_user_workload(db_engine, user_id)
    except LookupError:
        return {
            "min_hours": int(modules.setting("team", "DEFAULT_MIN_HOURS") or workload_service.DEFAULT_MIN_HOURS),
            "opt_hours": int(modules.setting("team", "DEFAULT_OPT_HOURS") or workload_service.DEFAULT_OPT_HOURS),
            "max_hours": int(modules.setting("team", "DEFAULT_MAX_HOURS") or workload_service.DEFAULT_MAX_HOURS),
        }


def _point_order_index(active_codes: tuple[str, ...]) -> dict[str, int]:
    return {code: idx for idx, code in enumerate(active_codes)}


def hours_history(
    db_engine: Engine,
    user: dict[str, Any],
    year: int,
    month: int,
    *,
    limited: bool = False,
) -> dict[str, Any]:
    """Собирает историю часов по месяцам, точки и смены за выбранный месяц.

    При `limited=True` (базовый просмотр коллеги уровнями 0–2) загружается только
    выбранный (текущий) месяц без личной нормы, списка смен, истории и общих итогов.
    """
    zone = app_timezone()
    now = datetime.now(zone)
    user_id = int(user["id"])

    with db_engine.connect() as connection:
        emp_row = connection.execute(
            text("SELECT iiko_id FROM users WHERE id = :id"),
            {"id": user_id},
        ).mappings().first()
        own_iiko_id = str(emp_row["iiko_id"]) if emp_row and emp_row["iiko_id"] is not None else None
        rows = []
        if own_iiko_id is not None:
            if limited:
                first_day = date(year, month, 1)
                last_day = date(year, month, _calendar.monthrange(year, month)[1])
                rows = connection.execute(text("""
                    SELECT s.shift_id, s.shift_date, st.start_time, st.end_time, st.point, st.shift_type
                    FROM schedule AS s
                    JOIN shift_types AS st ON st.id = s.shift_type_id
                    WHERE s.iiko_id = :iiko_id
                      AND s.shift_date >= :first_day
                      AND s.shift_date <= :last_day
                      AND COALESCE(s.is_active, 1) = 1
                    ORDER BY s.shift_date ASC, st.start_time ASC, s.shift_id ASC
                """), {
                    "iiko_id": own_iiko_id,
                    "first_day": first_day.isoformat(),
                    "last_day": last_day.isoformat(),
                }).mappings().all()
            else:
                rows = connection.execute(text("""
                    SELECT s.shift_id, s.shift_date, st.start_time, st.end_time, st.point, st.shift_type
                    FROM schedule AS s
                    JOIN shift_types AS st ON st.id = s.shift_type_id
                    WHERE s.iiko_id = :iiko_id
                      AND COALESCE(s.is_active, 1) = 1
                    ORDER BY s.shift_date ASC, st.start_time ASC, s.shift_id ASC
                """), {"iiko_id": own_iiko_id}).mappings().all()

    workload = None if limited else _read_user_workload(db_engine, user_id)
    active_codes = work_points.active_codes(db_engine)
    point_rank = _point_order_index(active_codes)

    buckets: dict[tuple[int, int], dict[str, Any]] = {}
    selected_shifts: list[dict[str, Any]] = []

    for row in rows:
        raw_date = row["shift_date"]
        shift_day = raw_date if isinstance(raw_date, date) else date.fromisoformat(str(raw_date)[:10])
        key = (shift_day.year, shift_day.month)
        bucket = buckets.setdefault(key, {
            "total_min": 0,
            "worked_min": 0,
            "shift_count": 0,
            "completed_shifts": 0,
            "active_shifts": 0,
            "upcoming_shifts": 0,
            "by_point": {},
        })

        start, end = shift_bounds(shift_day, row["start_time"], row["end_time"], zone)
        duration_min = max(0, int((end - start).total_seconds() // 60))
        if end <= now:
            worked_min = duration_min
            shift_status = "completed"
            bucket["completed_shifts"] += 1
        elif start < now:
            worked_min = max(0, int((now - start).total_seconds() // 60))
            shift_status = "active"
            bucket["active_shifts"] += 1
        else:
            worked_min = 0
            shift_status = "upcoming"
            bucket["upcoming_shifts"] += 1

        bucket["total_min"] += duration_min
        bucket["worked_min"] += worked_min
        bucket["shift_count"] += 1

        point_code = str(row["point"] or "")
        point_entry = bucket["by_point"].setdefault(point_code, {
            "total_min": 0,
            "worked_min": 0,
            "shifts": 0,
        })
        point_entry["total_min"] += duration_min
        point_entry["worked_min"] += worked_min
        point_entry["shifts"] += 1

        if not limited and key == (year, month):
            selected_shifts.append({
                "id": int(row["shift_id"]),
                "date": shift_day.isoformat(),
                "start": str(row["start_time"] or "")[:5],
                "end": str(row["end_time"] or "")[:5],
                "point": point_code,
                "shift_type": str(row["shift_type"] or ""),
                "hours": round(duration_min / 60, 1),
                "worked_hours": round(worked_min / 60, 1),
                "status": shift_status,
            })

    def _sort_points(by_point_map: dict[str, dict[str, int]]) -> list[tuple[str, dict[str, int]]]:
        return sorted(
            by_point_map.items(),
            key=lambda item: (point_rank.get(item[0], len(point_rank)), item[0]),
        )

    sel_bucket = buckets.get((year, month), {
        "total_min": 0,
        "worked_min": 0,
        "shift_count": 0,
        "completed_shifts": 0,
        "active_shifts": 0,
        "upcoming_shifts": 0,
        "by_point": {},
    })
    sel_total_min = int(sel_bucket["total_min"])
    sel_worked_min = int(sel_bucket["worked_min"])
    sel_total_hours = round(sel_total_min / 60, 1)
    sel_worked_hours = round(sel_worked_min / 60, 1)
    sel_remaining_hours = round(max(0, sel_total_min - sel_worked_min) / 60, 1)
    sel_shifts_count = int(sel_bucket["shift_count"])

    selected_by_point: list[dict[str, Any]] = []
    for p_code, p_stats in _sort_points(sel_bucket["by_point"]):
        p_hours = round(p_stats["total_min"] / 60, 1)
        share = round((p_stats["total_min"] / sel_total_min) * 100, 1) if sel_total_min > 0 else 0.0
        selected_by_point.append({
            "point": p_code,
            "hours": p_hours,
            "worked_hours": round(p_stats["worked_min"] / 60, 1),
            "shifts": int(p_stats["shifts"]),
            "share": share,
        })

    selected: dict[str, Any] = {
        "year": year,
        "month": month,
        "label": _month_label(year, month),
        "short_label": _month_short_label(year, month),
        "status": _month_status(year, month, now.year, now.month),
        "total_hours": sel_total_hours,
        "worked_hours": sel_worked_hours,
        "remaining_hours": sel_remaining_hours,
        "shift_count": sel_shifts_count,
        "completed_shifts": int(sel_bucket["completed_shifts"]),
        "active_shifts": int(sel_bucket["active_shifts"]),
        "upcoming_shifts": int(sel_bucket["upcoming_shifts"]),
        "by_point": selected_by_point,
    }

    if limited:
        return {
            "scope": "limited",
            "has_iiko_id": own_iiko_id is not None,
            "current_year": now.year,
            "current_month": now.month,
            "selected": selected,
        }

    assert workload is not None
    opt_hours = workload["opt_hours"]
    selected.update({
        "avg_shift_hours": round((sel_total_min / 60) / sel_shifts_count, 1) if sel_shifts_count else 0.0,
        "pct_of_opt": round((sel_total_hours / opt_hours) * 100, 1) if opt_hours > 0 else 0.0,
        "delta_opt": round(sel_total_hours - opt_hours, 1),
        "norm_state": _norm_state(sel_total_hours, workload),
        "shifts": selected_shifts,
    })

    timeline_keys = set(buckets.keys())
    timeline_keys.update(_recent_months(now.year, now.month, DEFAULT_TIMELINE_MONTHS))
    timeline_keys.add((year, month))

    history: list[dict[str, Any]] = []
    for item_year, item_month in sorted(timeline_keys, reverse=True):
        entry = buckets.get((item_year, item_month))
        total_min = int(entry["total_min"]) if entry else 0
        worked_min = int(entry["worked_min"]) if entry else 0
        total_h = round(total_min / 60, 1)
        by_point = [
            {
                "point": p_code,
                "hours": round(p_stats["total_min"] / 60, 1),
                "shifts": int(p_stats["shifts"]),
            }
            for p_code, p_stats in (_sort_points(entry["by_point"]) if entry else ())
        ]
        history.append({
            "year": item_year,
            "month": item_month,
            "label": _month_label(item_year, item_month),
            "short_label": _month_short_label(item_year, item_month),
            "status": _month_status(item_year, item_month, now.year, now.month),
            "total_hours": total_h,
            "worked_hours": round(worked_min / 60, 1),
            "remaining_hours": round(max(0, total_min - worked_min) / 60, 1),
            "shift_count": int(entry["shift_count"]) if entry else 0,
            "norm_state": _norm_state(total_h, workload),
            "by_point": by_point,
        })

    available_years = sorted({y for y, _ in buckets.keys()} | {now.year, year}, reverse=True)

    year_total_min = sum(int(v["total_min"]) for (y, _), v in buckets.items() if y == year)
    year_worked_min = sum(int(v["worked_min"]) for (y, _), v in buckets.items() if y == year)
    year_shifts = sum(int(v["shift_count"]) for (y, _), v in buckets.items() if y == year)
    year_active_months = sum(1 for (y, _), v in buckets.items() if y == year and v["shift_count"] > 0)
    year_totals = {
        "year": year,
        "total_hours": round(year_total_min / 60, 1),
        "worked_hours": round(year_worked_min / 60, 1),
        "shift_count": year_shifts,
        "active_months": year_active_months,
        "avg_monthly_hours": round((year_total_min / 60) / year_active_months, 1) if year_active_months else 0.0,
    }

    all_total_min = sum(int(v["total_min"]) for v in buckets.values())
    all_worked_min = sum(int(v["worked_min"]) for v in buckets.values())
    all_shifts = sum(int(v["shift_count"]) for v in buckets.values())
    all_active_months = sum(1 for v in buckets.values() if v["shift_count"] > 0)
    all_time = {
        "total_hours": round(all_total_min / 60, 1),
        "worked_hours": round(all_worked_min / 60, 1),
        "shift_count": all_shifts,
        "active_months": all_active_months,
    }

    return {
        "scope": "full",
        "has_iiko_id": own_iiko_id is not None,
        "current_year": now.year,
        "current_month": now.month,
        "workload": workload,
        "selected": selected,
        "history": history,
        "available_years": available_years,
        "year_totals": year_totals,
        "all_time": all_time,
    }


# --------------------------------------------------------------------------- #
# Встроенная регистрация слотов кабинета
# --------------------------------------------------------------------------- #


def _register_builtin_widgets() -> None:
    register_widget(
        {
            "code": "hours",
            "title": "История часов",
            "eyebrow": "МОЙ ГРАФИК",
            "description": "Выработка часов, сверка с нормой и смены по месяцам и точкам",
            "icon": "i-timer",
            "source_module": "calendar",
            "permission": "",
            "view": "calendar",
            "slot": "primary",
            "supports_period": True,
            "show_when_disabled": True,
            "allow_limited": True,
            "order": 10,
        },
        provider=hours_history,
    )
    register_widget(
        {
            "code": "quality",
            "title": "История оценок",
            "eyebrow": "КОНТРОЛЬ КАЧЕСТВА",
            "description": "Оценки напитков, чистоты и средний балл за выбранный месяц",
            "icon": "i-poll",
            "source_module": "quality",
            "permission": "",
            "view": "quality",
            "slot": "modules",
            "supports_period": True,
            "show_when_disabled": False,
            "order": 20,
        },
        provider=None,
    )
    register_widget(
        {
            "code": "development",
            "title": "Прогресс и опыт",
            "eyebrow": "РАЗВИТИЕ",
            "description": "Уровень аккаунта, баланс веток навыков, начисления XP и ачивки",
            "icon": "i-spark",
            "source_module": "development",
            "permission": "",
            "view": "development",
            "slot": "modules",
            "supports_period": True,
            "show_when_disabled": False,
            "order": 30,
        },
        provider=None,
    )
    register_widget(
        {
            "code": "drinks",
            "title": "Активность в описаниях",
            "eyebrow": "ОПИСАНИЕ НАПИТКОВ",
            "description": "Опубликованные описания смен, рецепты и результаты викторин за месяц",
            "icon": "i-latte",
            "source_module": "drinks",
            "permission": "",
            "view": "drinks",
            "slot": "modules",
            "supports_period": True,
            "show_when_disabled": False,
            "order": 40,
        },
        provider=None,
    )
    register_widget(
        {
            "code": "iiko",
            "title": "Данные iiko",
            "eyebrow": "ИНТЕГРАЦИЯ IIKO",
            "description": "Сверка фактических явок, часов и смен с сервером iikoServer",
            "icon": "i-refresh",
            "source_module": "iiko_sync",
            "permission": "",
            "view": "",
            "slot": "modules",
            "supports_period": True,
            "show_when_disabled": True,
            "order": 50,
        },
        provider=None,
    )


_register_builtin_widgets()


# --------------------------------------------------------------------------- #
# HTTP-роуты
# --------------------------------------------------------------------------- #


def _parse_period(year: int | None, month: int | None) -> tuple[int, int]:
    today = datetime.now(app_timezone()).date()
    resolved_year = today.year if year is None else year
    resolved_month = today.month if month is None else month
    if resolved_year < 2000 or resolved_year > 2100 or resolved_month < 1 or resolved_month > 12:
        raise HTTPException(status_code=422, detail="Некорректный месяц")
    return resolved_year, resolved_month


def _user_summary(
    db_engine: Engine,
    user: dict[str, Any],
    hours_data: dict[str, Any] | None,
    *,
    include_workload: bool = True,
) -> dict[str, Any]:
    user_id = int(user["id"])
    raw_roles = user.get("roles")
    if raw_roles is None:
        role_keys = [user["role"]] if user.get("role") else []
    else:
        role_keys = list(raw_roles)
    roles = [
        {"key": key, "title": access_roles.title_of(key)}
        for key in role_keys
        if key and key != access_roles.PENDING_ROLE
    ]

    if hours_data is not None:
        has_iiko_id = bool(hours_data.get("has_iiko_id"))
        workload = hours_data.get("workload") if include_workload else None
    elif "iiko_id" in user:
        has_iiko_id = user.get("iiko_id") is not None
        workload = None
    else:
        with db_engine.connect() as connection:
            iiko_val = connection.execute(
                text("SELECT iiko_id FROM users WHERE id = :id"),
                {"id": user_id},
            ).scalar_one_or_none()
        has_iiko_id = iiko_val is not None
        workload = None

    if include_workload and workload is None:
        workload = _read_user_workload(db_engine, user_id)

    raw_role = user.get("role") or ""
    default_role_title = "Ожидает доступа" if raw_role == access_roles.PENDING_ROLE else access_roles.title_of(raw_role)
    summary: dict[str, Any] = {
        "id": user_id,
        "name": str(user.get("display_name") or user.get("name") or ""),
        "role": raw_role,
        "role_title": user.get("role_title") or default_role_title,
        "roles": roles,
        "avatar_rev": int(user.get("avatar_rev") or 0),
        "has_iiko_id": has_iiko_id,
        "is_active": bool(user.get("is_active", True)),
        "access_pending": bool(user.get("access_pending", False)),
    }
    if include_workload:
        summary["workload"] = workload
    return summary


def _load_target_user(db_engine: Engine, user_id: int, *, include_inactive: bool) -> dict[str, Any] | None:
    """Читает карточку целевого сотрудника для страницы профиля."""
    with db_engine.connect() as connection:
        row = connection.execute(text("""
            SELECT u.id, u.name, u.display_name, u.role, u.avatar_rev, u.iiko_id, u.is_active,
                   COALESCE(r.title, u.role) AS role_title
            FROM users u
            LEFT JOIN role_access_config r ON r.role_key = u.role
            WHERE u.id = :id
        """), {"id": int(user_id)}).mappings().first()
        if not row:
            return None
        roles = access_roles.roles_of(connection, int(row["id"]))

    raw_role = str(row["role"] or "")
    access_pending = raw_role == access_roles.PENDING_ROLE
    if not roles and raw_role and not access_pending:
        roles = [raw_role]

    is_active = bool(int(row["is_active"] or 0))
    active_role_keys = set(access_roles.role_keys(active_only=True))
    has_active_role = any(key in active_role_keys for key in roles)
    if not include_inactive and (not is_active or access_pending or not has_active_role):
        return None

    role_title = "Ожидает доступа" if access_pending else str(row["role_title"] or access_roles.title_of(raw_role))
    return {
        "id": int(row["id"]),
        "name": str(row["name"] or ""),
        "display_name": row["display_name"],
        "role": raw_role,
        "role_title": role_title,
        "roles": roles,
        "avatar_rev": int(row["avatar_rev"] or 0),
        "iiko_id": row["iiko_id"],
        "is_active": is_active,
        "access_pending": access_pending,
        "access_level": access_roles.user_level(roles),
    }


def _effective_viewer(request: Request, viewer: dict[str, Any]) -> dict[str, Any]:
    if access_roles.allows(viewer, "admin") and request.cookies.get(deps.PREVIEW_COOKIE) == str(deps.PREVIEW_LEVEL):
        return {**viewer, "access_level": deps.PREVIEW_LEVEL}
    return viewer


def _employee_context(
    request: Request,
    viewer: dict[str, Any],
    user_id: int,
    year: int | None,
    month: int | None,
) -> tuple[dict[str, Any], bool, bool, int, int, datetime]:
    is_self = int(viewer["id"]) == int(user_id)
    is_full = is_self or deps.effective_allows(request, viewer, "employee_profile_full")
    target = _load_target_user(engine, user_id, include_inactive=is_full)
    if target is None:
        raise HTTPException(status_code=404, detail="Сотрудник не найден")

    now = datetime.now(app_timezone())
    if not is_full:
        if (year is not None and year != now.year) or (month is not None and month != now.month):
            raise HTTPException(
                status_code=403,
                detail="Просмотр статистики за другие месяцы доступен с уровня доступа 3",
            )
        resolved_year, resolved_month = now.year, now.month
    else:
        resolved_year, resolved_month = _parse_period(year, month)

    return target, is_self, is_full, resolved_year, resolved_month, now


@router.get("/overview")
def cabinet_overview(
    year: int | None = None,
    month: int | None = None,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Единая сводка личного кабинета: профиль, период и доступные виджеты."""
    resolved_year, resolved_month = _parse_period(year, month)
    now = datetime.now(app_timezone())
    module_flags = _module_flags(engine)

    widgets: list[dict[str, Any]] = []
    hours_data: dict[str, Any] | None = None
    ordered_specs = sorted(_WIDGETS.values(), key=lambda item: (item["order"], item["code"]))
    for spec in ordered_specs:
        resolved = _resolve_widget(engine, user, spec, resolved_year, resolved_month, module_flags)
        if resolved is None:
            continue
        if resolved["code"] == "hours" and resolved["status"] == "ready":
            hours_data = resolved["data"]
        widgets.append(resolved)

    return {
        "access_scope": "full",
        "is_self": True,
        "user": _user_summary(engine, user, hours_data),
        "period": {
            "year": resolved_year,
            "month": resolved_month,
            "label": _month_label(resolved_year, resolved_month),
            "short_label": _month_short_label(resolved_year, resolved_month),
            "current_year": now.year,
            "current_month": now.month,
            "status": _month_status(resolved_year, resolved_month, now.year, now.month),
        },
        "widgets": widgets,
    }


@router.get("/hours")
def cabinet_hours(
    year: int | None = None,
    month: int | None = None,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Личная история часов за выбранный месяц и полная лента месяцев."""
    resolved_year, resolved_month = _parse_period(year, month)
    module_flags = _module_flags(engine)
    data = hours_history(engine, user, resolved_year, resolved_month)
    return {
        **data,
        "module_enabled": module_flags.get("calendar", True),
    }


@router.get("/widgets/{code}")
def cabinet_widget(
    code: str,
    year: int | None = None,
    month: int | None = None,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Запрос одного виджета кабинета (удобно для ленивой догрузки модулей)."""
    spec = _WIDGETS.get(code)
    if spec is None:
        raise HTTPException(status_code=404, detail="Виджет не найден")
    permission = spec.get("permission") or ""
    if permission and not access_roles.allows(user, permission):
        raise HTTPException(status_code=403, detail="Недостаточно прав")

    resolved_year, resolved_month = _parse_period(year, month)
    module_flags = _module_flags(engine)
    source_module = spec.get("source_module")
    module_enabled = True if not source_module else module_flags.get(source_module, True)
    if not module_enabled:
        return _widget_base(spec, module_enabled=False, status="module_disabled")

    resolved = _resolve_widget(engine, user, spec, resolved_year, resolved_month, module_flags)
    if resolved is None:
        return _widget_base(spec, module_enabled=module_enabled, status="module_disabled")
    return resolved


@router.get("/employees/{user_id}/overview")
def employee_overview(
    user_id: int,
    request: Request,
    year: int | None = None,
    month: int | None = None,
    viewer: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Сводка страницы сотрудника: ограниченная для уровней 0–2 и полная от уровня 3."""
    target, is_self, is_full, resolved_year, resolved_month, now = _employee_context(
        request, viewer, user_id, year, month,
    )
    module_flags = _module_flags(engine)
    preview_viewer = _effective_viewer(request, viewer)

    widgets: list[dict[str, Any]] = []
    hours_data: dict[str, Any] | None = None
    ordered_specs = sorted(_WIDGETS.values(), key=lambda item: (item["order"], item["code"]))
    for spec in ordered_specs:
        resolved = _resolve_widget(
            engine,
            target,
            spec,
            resolved_year,
            resolved_month,
            module_flags,
            viewer=preview_viewer,
            limited=not is_full,
        )
        if resolved is None:
            continue
        if resolved["code"] == "hours" and resolved["status"] == "ready":
            hours_data = resolved["data"]
        widgets.append(resolved)

    return {
        "access_scope": "full" if is_full else "limited",
        "is_self": is_self,
        "user": _user_summary(engine, target, hours_data, include_workload=is_full),
        "period": {
            "year": resolved_year,
            "month": resolved_month,
            "label": _month_label(resolved_year, resolved_month),
            "short_label": _month_short_label(resolved_year, resolved_month),
            "current_year": now.year,
            "current_month": now.month,
            "status": _month_status(resolved_year, resolved_month, now.year, now.month),
        },
        "widgets": widgets,
    }


@router.get("/employees/{user_id}/hours")
def employee_hours(
    user_id: int,
    request: Request,
    year: int | None = None,
    month: int | None = None,
    viewer: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """История часов сотрудника (полная от уровня 3 или ограниченная за текущий месяц)."""
    target, _is_self, is_full, resolved_year, resolved_month, _now = _employee_context(
        request, viewer, user_id, year, month,
    )
    module_flags = _module_flags(engine)
    data = hours_history(engine, target, resolved_year, resolved_month, limited=not is_full)
    return {
        **data,
        "access_scope": "full" if is_full else "limited",
        "module_enabled": module_flags.get("calendar", True),
    }


@router.get("/employees/{user_id}/widgets/{code}")
def employee_widget(
    user_id: int,
    code: str,
    request: Request,
    year: int | None = None,
    month: int | None = None,
    viewer: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Запрос одного виджета страницы сотрудника с учётом прав доступа."""
    spec = _WIDGETS.get(code)
    if spec is None:
        raise HTTPException(status_code=404, detail="Виджет не найден")
    target, _is_self, is_full, resolved_year, resolved_month, _now = _employee_context(
        request, viewer, user_id, year, month,
    )
    if not is_full and not spec.get("allow_limited", False):
        raise HTTPException(
            status_code=403,
            detail="Полная статистика сотрудника доступна с уровня доступа 3",
        )
    permission = spec.get("permission") or ""
    if permission and not deps.effective_allows(request, viewer, permission):
        raise HTTPException(status_code=403, detail="Недостаточно прав")

    module_flags = _module_flags(engine)
    source_module = spec.get("source_module")
    module_enabled = True if not source_module else module_flags.get(source_module, True)
    if not module_enabled:
        return _widget_base(spec, module_enabled=False, status="module_disabled")

    preview_viewer = _effective_viewer(request, viewer)
    resolved = _resolve_widget(
        engine,
        target,
        spec,
        resolved_year,
        resolved_month,
        module_flags,
        viewer=preview_viewer,
        limited=not is_full,
    )
    if resolved is None:
        return _widget_base(spec, module_enabled=module_enabled, status="module_disabled")
    return resolved
