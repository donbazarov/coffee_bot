"""Синхронизация графика смен с iikoServer (iikoOffice) — опциональный модуль.

Модуль полностью изолирован: если в панели управления он выключен (по умолчанию
так), график, шаблоны и остальные разделы Crew Desk не делают ни одного запроса
к iiko — флаг проверяется до любой сетевой операции, а схема БД просто лежит
пустой.

Состав:
* справочники iiko (`iiko_roles_cache`, `iiko_schedule_types_cache`);
* матрица сопоставления «шаблон Crew Desk + режим дня + должность iiko →
  тип смены iiko» (`iiko_shift_mapping`);
* связь смен графика с UUID смен iiko и статус синхронизации
  (`iiko_shift_links`);
* журнал операций (`iiko_sync_log`, храним последние ~200 записей).

Ключевые правила (подробно — `docs/iiko-sync.md`):

1. Время смены в iiko берётся **не** из часов Crew Desk, а из типа смены iiko
   (`startTime` + `lengthMinutes`): полчаса на закрытие зашиты в тариф, иначе
   касса штрафует за ранний уход.
2. Режим дня (`pair`/`solo`/`any`) вычисляется по фактическому составу смен
   точки в этот день, поэтому одиночные смены и пересмены получают свой тариф
   без хардкода названий точек.
3. Смены, не попавшие в матрицу сопоставления (генуборка, праздники, ручные
   разовые смены), не отправляются в iiko и никогда не удаляются из него.
4. Каждая сессия iikoServer закрывается `/api/logout` (см. `iiko_client.py`) —
   иначе «подвисают» слоты лицензии.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, time as dt_time, timedelta, tzinfo
from pathlib import Path
from typing import Any, Callable

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.engine import Engine

from bot.database.models import engine
from bot.web import work_points
from bot.web.calendar_service import app_timezone
from bot.web.deps import require_permission, require_permission_csrf
from bot.web.iiko_client import IikoApiError, IikoServerClient

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]

MODULE_CODE = "iiko_sync"
# Ключи настроек в web_app_settings (значения по умолчанию досеиваются на старте).
KEY_SERVER_URL = "iiko.server_url"
KEY_LOGIN = "iiko.login"
KEY_PASSWORD = "iiko.password_enc"
KEY_DEPARTMENT = "iiko.department_id"
KEY_AUTO_SYNC = "iiko.auto_sync"
KEY_DEPARTMENTS = "iiko.departments_json"
# Какие должности iiko показывать в матрице сопоставления (JSON-список UUID).
KEY_MAPPED_ROLES = "iiko.mapped_role_ids"
SETTING_KEYS = (KEY_SERVER_URL, KEY_LOGIN, KEY_PASSWORD, KEY_DEPARTMENT,
                KEY_AUTO_SYNC, KEY_DEPARTMENTS, KEY_MAPPED_ROLES)
# Ключ флага модуля тот же, что у реестра модулей (`modules._SETTING_PREFIX`).
MODULE_FLAG_KEY = f"module.{MODULE_CODE}.enabled"

DAY_MODES = ("any", "pair", "solo")
LOG_KEEP = 200
# iikoServer отвечает таймаутом на большие периоды — читаем историю кусками.
IMPORT_CHUNK_DAYS = 31
MAX_IMPORT_DAYS = 1095
MAX_PUSH_DAYS = 62
# История для определения должности типа смены: окно чтения и порог доминирования.
ROLE_HISTORY_DAYS = 90
ROLE_DOMINANT_SHARE = 0.8

_DDL_ROLES = """
CREATE TABLE IF NOT EXISTS iiko_roles_cache (
    id TEXT PRIMARY KEY,
    code TEXT,
    name TEXT,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

_DDL_SCHEDULE_TYPES = """
CREATE TABLE IF NOT EXISTS iiko_schedule_types_cache (
    id TEXT PRIMARY KEY,
    code TEXT,
    name TEXT,
    start_time TEXT,
    length_minutes INTEGER,
    tariff REAL,
    comment TEXT,
    role_id TEXT,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

_DDL_MAPPING = """
CREATE TABLE IF NOT EXISTS iiko_shift_mapping (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id INTEGER NOT NULL REFERENCES web_shift_templates(id) ON DELETE CASCADE,
    day_mode TEXT NOT NULL DEFAULT 'any',
    iiko_role_id TEXT NOT NULL,
    iiko_schedule_type_id TEXT NOT NULL,
    UNIQUE(template_id, day_mode, iiko_role_id)
)
"""

_DDL_LINKS = """
CREATE TABLE IF NOT EXISTS iiko_shift_links (
    schedule_id INTEGER PRIMARY KEY REFERENCES schedule(shift_id) ON DELETE CASCADE,
    iiko_shift_id TEXT UNIQUE,
    iiko_schedule_type_id TEXT,
    sync_status TEXT NOT NULL DEFAULT 'pending',
    last_error TEXT,
    synced_at DATETIME,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

_DDL_LOG = """
CREATE TABLE IF NOT EXISTS iiko_sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    direction TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    details TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


def _ensure_columns(connection: Any, table: str, columns: dict[str, str]) -> None:
    """Добавляет недостающие колонки в существующую таблицу (SQLite).

    Тот же приём, что в `calendar_service`: база живёт между релизами, а
    `CREATE TABLE IF NOT EXISTS` уже созданную таблицу не меняет.
    """
    existing = {row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")}
    for name, ddl in columns.items():
        if name not in existing:
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def initialize_schema(engine: Engine) -> None:
    """Идемпотентная схема модуля: поля `users`, таблицы `iiko_*`, ключи настроек."""
    with engine.begin() as connection:
        # Колонки сотрудника: uuid в iiko, основная должность и её название.
        if engine.dialect.name == "sqlite":
            _ensure_columns(connection, "users", {
                "iiko_uuid": "TEXT",
                "iiko_role_id": "TEXT",
                "iiko_role_name": "TEXT",
            })
        for ddl in (_DDL_ROLES, _DDL_SCHEDULE_TYPES, _DDL_MAPPING, _DDL_LINKS, _DDL_LOG):
            connection.execute(text(ddl))
        if engine.dialect.name == "sqlite":
            # Справочник типов смен: должность из истории расписания (sync_dictionaries).
            # Колонку досеиваем после CREATE TABLE — база живёт между релизами.
            _ensure_columns(connection, "iiko_schedule_types_cache", {"role_id": "TEXT"})
        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_iiko_mapping_template "
            "ON iiko_shift_mapping (template_id, day_mode)"
        ))
        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_iiko_links_status "
            "ON iiko_shift_links (sync_status)"
        ))
        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_iiko_log_created ON iiko_sync_log (created_at)"
        ))
        for key, value in ((KEY_SERVER_URL, ""), (KEY_LOGIN, ""), (KEY_PASSWORD, ""),
                           (KEY_DEPARTMENT, ""), (KEY_AUTO_SYNC, "0"),
                           (KEY_DEPARTMENTS, "[]"), (KEY_MAPPED_ROLES, "[]")):
            connection.execute(text(
                "INSERT OR IGNORE INTO web_app_settings (key, value) VALUES (:key, :value)"
            ), {"key": key, "value": value})
        _trim_log(connection)


def _trim_log(connection: Any) -> None:
    """Журнал — диагностика, а не история: держим последние `LOG_KEEP` записей."""
    connection.execute(text("""
        DELETE FROM iiko_sync_log WHERE id NOT IN (
            SELECT id FROM iiko_sync_log ORDER BY id DESC LIMIT :keep
        )
    """), {"keep": LOG_KEEP})


# --- шифрование пароля ------------------------------------------------------ #

# Ключ Fernet ищется так же, как в `chat.py`: переменная окружения
# ENCRYPTION_KEY → файл ключа (data/iiko/encryption_key, переопределяется
# NEFT_IIKO_KEY_FILE) → генерируется и сохраняется в файл. Файл лежит в томе
# data/ (вне git) и попадает в резервные копии.
_fernet_cipher: Fernet | None = None
_fernet_checked = False


def _key_file() -> Path:
    """Путь к файлу ключа шифрования пароля iiko."""
    return Path(os.getenv("NEFT_IIKO_KEY_FILE")
                or (_REPO_ROOT / "data" / "iiko" / "encryption_key"))


def _read_key_file(path: Path) -> str | None:
    try:
        raw = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    except OSError as error:  # noqa: BLE001 — нечитаемый файл не должен ломать модуль
        logger.warning("iiko: файл ключа не прочитан (%s): %s", path, error)
        return None
    return raw or None


def _write_key_file(path: Path, raw: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw + "\n", encoding="ascii")
        try:
            path.chmod(0o600)  # на Windows частично no-op — не критично
        except OSError:
            pass
        return True
    except OSError as error:  # noqa: BLE001 — отсутствие записи не должно ронять старт
        logger.error("iiko: ключ не сохранён (%s): %s", path, error)
        return False


def _fernet() -> Fernet | None:
    """Fernet-шифр для пароля iiko; None — ключ недоступен/некорректен."""
    global _fernet_cipher, _fernet_checked
    if _fernet_checked:
        return _fernet_cipher
    _fernet_checked = True

    raw = (os.getenv("ENCRYPTION_KEY") or "").strip()
    source = "ENCRYPTION_KEY"
    path = _key_file()
    if not raw:
        raw = _read_key_file(path)
        if raw:
            source = "файл"
    if not raw:
        raw = Fernet.generate_key().decode("ascii")
        if not _write_key_file(path, raw):
            return None
        source = "сгенерирован и сохранён в файл"

    try:
        _fernet_cipher = Fernet(raw.encode("ascii"))
    except (ValueError, TypeError):
        logger.error("iiko: ключ шифрования некорректен — пароль сохранить нельзя")
        _fernet_cipher = None
        return None
    logger.info("iiko: ключ шифрования пароля активен (источник: %s)", source)
    return _fernet_cipher


def encrypt_password(value: str | None) -> str:
    """Шифрует пароль перед записью в web_app_settings."""
    if not value:
        return ""
    cipher = _fernet()
    if cipher is None:
        raise ValueError("Ключ шифрования недоступен: пароль iiko сохранить нельзя")
    return cipher.encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_password(value: str | None) -> str:
    """Расшифровывает пароль. Нечитаемый токен — пустая строка (запись битая)."""
    if not value:
        return ""
    cipher = _fernet()
    if cipher is None:
        return ""
    try:
        return cipher.decrypt(value.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        return ""


# --- настройки модуля ------------------------------------------------------- #

def read_settings(engine: Engine) -> dict[str, str]:
    """Сырые значения ключей `iiko.*` из web_app_settings."""
    placeholders = ", ".join(f":key{index}" for index in range(len(SETTING_KEYS)))
    params = {f"key{index}": key for index, key in enumerate(SETTING_KEYS)}
    with engine.connect() as connection:
        rows = connection.execute(text(
            f"SELECT key, value FROM web_app_settings WHERE key IN ({placeholders})"
        ), params).mappings().all()
    stored = {row["key"]: row["value"] for row in rows}
    return {key: str(stored.get(key) or "") for key in SETTING_KEYS}


def save_settings(engine: Engine, values: dict[str, str]) -> dict[str, str]:
    """Пишет только известные ключи. Пароль приходит уже зашифрованным."""
    unknown = set(values) - set(SETTING_KEYS)
    if unknown:
        raise ValueError("Неизвестные настройки iiko")
    with engine.begin() as connection:
        for key, value in values.items():
            connection.execute(text("""
                INSERT INTO web_app_settings (key, value, updated_at)
                VALUES (:key, :value, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                               updated_at = CURRENT_TIMESTAMP
            """), {"key": key, "value": str(value)})
    return read_settings(engine)


def is_enabled(engine: Engine) -> bool:
    """Включён ли модуль в панели управления (по умолчанию — выключен)."""
    with engine.connect() as connection:
        value = connection.execute(text(
            "SELECT value FROM web_app_settings WHERE key = :key"
        ), {"key": MODULE_FLAG_KEY}).scalar_one_or_none()
    return str(value or "0") == "1"


def auto_sync_enabled(engine: Engine) -> bool:
    """Точечная отправка при правках календаря: модуль включён и включён автосинк."""
    if not is_enabled(engine):
        return False
    return read_settings(engine).get(KEY_AUTO_SYNC) == "1"


def require_credentials(engine: Engine) -> dict[str, str]:
    """Настройки подключения или понятная ошибка для UI/лога."""
    settings = read_settings(engine)
    missing = [label for key, label in (
        (KEY_SERVER_URL, "адрес сервера"), (KEY_LOGIN, "логин"),
        (KEY_DEPARTMENT, "подразделение"),
    ) if not settings.get(key)]
    if not decrypt_password(settings.get(KEY_PASSWORD)):
        missing.append("пароль")
    if missing:
        raise ValueError("Не настроено подключение к iiko: " + ", ".join(missing))
    return settings


def client_for(settings: dict[str, str]) -> IikoServerClient:
    """Клиент по сохранённым настройкам (пароль расшифровывается здесь же)."""
    return IikoServerClient(settings.get(KEY_SERVER_URL, ""), settings.get(KEY_LOGIN, ""),
                            decrypt_password(settings.get(KEY_PASSWORD)))


def departments_cache(engine: Engine) -> list[dict[str, Any]]:
    """Последний полученный список подразделений (для селекта в панели)."""
    raw = read_settings(engine).get(KEY_DEPARTMENTS) or "[]"
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    return [item for item in data if isinstance(item, dict) and item.get("id")]


def save_departments_cache(engine: Engine, departments: list[dict[str, Any]]) -> None:
    payload = [{"id": str(item.get("id") or ""), "name": str(item.get("name") or ""),
                "code": str(item.get("code") or "")}
               for item in departments if item.get("id")]
    save_settings(engine, {KEY_DEPARTMENTS: json.dumps(payload, ensure_ascii=False)})


def mapped_role_ids(engine: Engine) -> list[str]:
    """Должности iiko, выбранные для матрицы сопоставления (порядок сохраняется)."""
    raw = read_settings(engine).get(KEY_MAPPED_ROLES) or "[]"
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    result: list[str] = []
    for item in data:
        value = str(item or "").strip()
        if value and value not in result:
            result.append(value)
    return result


def save_mapped_role_ids(engine: Engine, values: Any) -> list[str]:
    """Валидирует и сохраняет список выбранных должностей iiko (JSON)."""
    if not isinstance(values, list):
        raise ValueError("Ожидался список должностей iiko")
    cleaned: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise ValueError("Должности iiko должны быть списком UUID")
        value = item.strip()
        if value and value not in cleaned:
            cleaned.append(value)
    save_settings(engine, {KEY_MAPPED_ROLES: json.dumps(cleaned, ensure_ascii=False)})
    return cleaned


def team_role_ids(engine: Engine) -> list[str]:
    """Должности iiko, которые реально используются у активных сотрудников."""
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT DISTINCT iiko_role_id FROM users
            WHERE is_active = 1 AND iiko_role_id IS NOT NULL AND iiko_role_id <> ''
            ORDER BY iiko_role_id
        """)).scalars().all()
    return [str(value) for value in rows if value]


# --- журнал синхронизации --------------------------------------------------- #

def log_entry(engine: Engine, direction: str, action: str, status: str,
              details: Any = None) -> None:
    """Пишет запись в журнал (ok/error/partial) и подрезает его до лимита."""
    if isinstance(details, (dict, list)):
        details_text = json.dumps(details, ensure_ascii=False)
    else:
        details_text = None if details is None else str(details)
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO iiko_sync_log (direction, action, status, details)
            VALUES (:direction, :action, :status, :details)
        """), {"direction": direction, "action": action, "status": status,
               "details": details_text})
        _trim_log(connection)


def recent_log(engine: Engine, limit: int = 20) -> list[dict[str, Any]]:
    """Последние операции — для блока «Журнал синхронизации»."""
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT id, direction, action, status, details, created_at
            FROM iiko_sync_log ORDER BY id DESC LIMIT :limit
        """), {"limit": int(limit)}).mappings().all()
    return [dict(row) for row in rows]


def sync_summary(engine: Engine) -> dict[str, Any]:
    """Счётчики статусов — для плашки «есть ошибки» и кнопки «Повторить»."""
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT sync_status, COUNT(*) AS total FROM iiko_shift_links GROUP BY sync_status
        """)).mappings().all()
        unmatched = connection.execute(text("""
            SELECT COUNT(*) FROM users
            WHERE is_active = 1 AND iiko_id IS NOT NULL
              AND (iiko_uuid IS NULL OR iiko_uuid = '')
        """)).scalar_one()
        matched = connection.execute(text("""
            SELECT COUNT(*) FROM users
            WHERE is_active = 1 AND iiko_uuid IS NOT NULL AND iiko_uuid <> ''
        """)).scalar_one()
    counters = {row["sync_status"]: int(row["total"]) for row in rows}
    return {
        "links": counters,
        "pending": counters.get("pending", 0),
        "errors": counters.get("error", 0),
        "skipped": counters.get("skipped", 0),
        "synced": counters.get("synced", 0),
        "employees_matched": int(matched),
        "employees_unmatched": int(unmatched),
    }


def unmatched_employees(engine: Engine) -> list[dict[str, Any]]:
    """Активные сотрудники без uuid в iiko — подсказка администратору."""
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT u.id, COALESCE(u.display_name, u.name) AS name, u.iiko_id
            FROM users u
            WHERE u.is_active = 1 AND u.iiko_id IS NOT NULL
              AND (u.iiko_uuid IS NULL OR u.iiko_uuid = '')
            ORDER BY u.name COLLATE NOCASE
        """)).mappings().all()
    return [dict(row) for row in rows]


# --- время и режим дня ------------------------------------------------------ #

def _hhmm(value: Any) -> str:
    """`07:00:00` / `time(7,0)` → `07:00` (единый формат для сравнения)."""
    if isinstance(value, dt_time):
        return value.strftime("%H:%M")
    text_value = str(value or "").strip()
    return text_value[:5] if len(text_value) >= 5 else text_value


def _as_time(value: Any) -> dt_time:
    return value if isinstance(value, dt_time) else dt_time.fromisoformat(_hhmm(value))


def _as_date(value: Any) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def _parse_iso(value: Any) -> datetime | None:
    """ISO-время iiko (`2026-10-23T07:00:00+03:00`) → datetime; иначе None."""
    text_value = str(value or "").strip()
    if not text_value:
        return None
    try:
        parsed = datetime.fromisoformat(text_value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=app_timezone())


def shift_window(day: Any, schedule_type: dict[str, Any], zone: tzinfo) -> tuple[str, str]:
    """`dateFrom`/`dateTo` из типа смены iiko — НЕ из часов Crew Desk.

    В Crew Desk время смены включает полчаса на закрытие («до 22:00»), а в iiko
    эти полчаса зашиты в `lengthMinutes` тарифа: касса не должна штрафовать
    сотрудника за ранний уход. Поэтому берём `startTime` типа смены и его
    длительность.
    """
    start = datetime.combine(_as_date(day), _as_time(schedule_type.get("start_time")),
                             tzinfo=zone)
    minutes = int(schedule_type.get("length_minutes") or 0)
    end = start + timedelta(minutes=minutes)
    return start.isoformat(), end.isoformat()


def day_mode(template: dict[str, Any], has_overlap: bool,
             morning_count: int, evening_count: int) -> str:
    """Режим дня смены: `pair` (2/2), `solo` (одиночный тариф) или `any`.

    Правила:
      * утро: `solo`, если на точке в этот день есть пересмен ИЛИ утренняя смена
        одна; иначе `pair`;
      * вечер: `solo`, если вечерняя смена одна; иначе `pair`;
      * пересмен/УТР/ПЕР/СОБР и прочие типы — `any` (тариф от состава дня не
        зависит).
    """
    if template.get("is_morning"):
        return "solo" if (has_overlap or morning_count == 1) else "pair"
    if template.get("is_evening"):
        return "solo" if evening_count == 1 else "pair"
    return "any"


def _template_index(engine: Engine) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Шаблоны по `(точка, начало, конец)`. При дублях выигрывает замапленный."""
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT t.id, t.name, t.point, t.start_time, t.end_time,
                   t.is_morning, t.is_evening, t.is_overlap,
                   (SELECT COUNT(*) FROM iiko_shift_mapping m WHERE m.template_id = t.id)
                       AS mapping_count
            FROM web_shift_templates t
            ORDER BY mapping_count DESC, t.order_index, t.id
        """)).mappings().all()
    index: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row["point"]), _hhmm(row["start_time"]), _hhmm(row["end_time"]))
        index.setdefault(key, {
            "id": int(row["id"]),
            "name": row["name"],
            "point": row["point"],
            "start_time": _hhmm(row["start_time"]),
            "end_time": _hhmm(row["end_time"]),
            "is_morning": bool(row["is_morning"]),
            "is_evening": bool(row["is_evening"]),
            "is_overlap": bool(row["is_overlap"]),
        })
    return index


def _mapping_map(connection: Any) -> dict[tuple[int, str, str], str]:
    """Матрица сопоставления: `(шаблон, режим, должность) → тип смены iiko`."""
    rows = connection.execute(text("""
        SELECT template_id, day_mode, iiko_role_id, iiko_schedule_type_id
        FROM iiko_shift_mapping
    """)).mappings().all()
    return {(int(row["template_id"]), str(row["day_mode"]), str(row["iiko_role_id"])):
            str(row["iiko_schedule_type_id"]) for row in rows}


def _schedule_types(connection: Any) -> dict[str, dict[str, Any]]:
    rows = connection.execute(text("""
        SELECT t.id, t.code, t.name, t.start_time, t.length_minutes, t.tariff,
               t.comment, t.role_id, r.name AS role_name
        FROM iiko_schedule_types_cache AS t
        LEFT JOIN iiko_roles_cache AS r ON r.id = t.role_id
    """)).mappings().all()
    return {str(row["id"]): {
        "id": str(row["id"]), "code": row["code"] or "", "name": row["name"] or "",
        "start_time": _hhmm(row["start_time"]),
        "length_minutes": int(row["length_minutes"] or 0),
        "tariff": float(row["tariff"] or 0), "comment": row["comment"] or "",
        "role_id": str(row["role_id"] or ""), "role_name": row["role_name"] or "",
    } for row in rows}


def resolve_schedule_type(mapping: dict[tuple[int, str, str], str], template_id: int,
                          role_id: str, desired: str) -> str | None:
    """Поиск типа смены с универсальным fallback.

    1) `desired`; 2) `any`; 3) для `solo` — `pair` (точки, где вечер всегда идёт
    по тарифу 2/2, работают без хардкода названий точек).
    """
    fallbacks = (desired, "any", "pair") if desired == "solo" else (desired, "any")
    for mode in fallbacks:
        found = mapping.get((int(template_id), mode, str(role_id)))
        if found:
            return found
    return None


# --- план отправки ---------------------------------------------------------- #

# Причины, по которым смена не уходит в iiko (показываются админу в журнале).
SKIP_REASONS = {
    "no_template": "смена не совпадает ни с одним шаблоном (разовая/праздничная)",
    "no_employee_uuid": "сотрудник не связан с iiko — обновите справочники",
    "no_role": "не определена должность сотрудника в iiko",
    "no_mapping": "нет пары в матрице сопоставления смен",
    "no_schedule_type": "тип смены iiko не найден в справочнике — обновите справочники",
    "no_length": "у типа смены iiko не задана длительность",
    "unknown_employee": "сотрудник с таким iiko_id не найден в Crew Desk",
}


def day_plan(engine: Engine, day: date, point: str) -> dict[str, Any]:
    """План отправки одной точки за один день: что отправить и что пропустить."""
    template_index = _template_index(engine)
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT s.shift_id, s.iiko_id, st.start_time, st.end_time, st.point,
                   u.id AS user_id, u.iiko_uuid, u.iiko_role_id, u.iiko_role_name,
                   COALESCE(u.display_name, u.name) AS employee_name
            FROM schedule AS s
            JOIN shift_types AS st ON st.id = s.shift_type_id
            LEFT JOIN users AS u ON CAST(u.iiko_id AS TEXT) = s.iiko_id
            WHERE s.shift_date = :day AND st.point = :point
              AND COALESCE(s.is_active, 1) = 1
            ORDER BY st.start_time, s.shift_id
        """), {"day": day.isoformat(), "point": point}).mappings().all()
        mapping = _mapping_map(connection)
        schedule_types = _schedule_types(connection)

    enriched: list[dict[str, Any]] = []
    for row in rows:
        template = template_index.get(
            (str(row["point"]), _hhmm(row["start_time"]), _hhmm(row["end_time"]))
        )
        enriched.append({**dict(row), "template": template})

    matched = [item for item in enriched if item["template"]]
    has_overlap = any(item["template"]["is_overlap"] for item in matched)
    morning_count = sum(1 for item in matched if item["template"]["is_morning"])
    evening_count = sum(1 for item in matched if item["template"]["is_evening"])

    zone = app_timezone()
    entries: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for item in enriched:
        employee = item["employee_name"] or f"iiko {item['iiko_id']}"
        template = item["template"]
        reason = None
        if template is None:
            reason = "no_template"
        elif not item["iiko_uuid"]:
            reason = "no_employee_uuid"
        elif not item["iiko_role_id"]:
            reason = "no_role"
        if reason:
            skipped.append({"shift_id": int(item["shift_id"]), "employee": employee,
                            "reason": reason, "date": day.isoformat(), "point": point})
            continue
        desired = day_mode(template, has_overlap, morning_count, evening_count)
        schedule_type_id = resolve_schedule_type(mapping, template["id"],
                                                 str(item["iiko_role_id"]), desired)
        if not schedule_type_id:
            skipped.append({"shift_id": int(item["shift_id"]), "employee": employee,
                            "reason": "no_mapping", "date": day.isoformat(), "point": point})
            continue
        schedule_type = schedule_types.get(str(schedule_type_id))
        if not schedule_type:
            skipped.append({"shift_id": int(item["shift_id"]), "employee": employee,
                            "reason": "no_schedule_type", "date": day.isoformat(),
                            "point": point})
            continue
        if int(schedule_type.get("length_minutes") or 0) <= 0:
            skipped.append({"shift_id": int(item["shift_id"]), "employee": employee,
                            "reason": "no_length", "date": day.isoformat(),
                            "point": point})
            continue
        date_from, date_to = shift_window(day, schedule_type, zone)
        entries.append({
            "shift_id": int(item["shift_id"]),
            "schedule_id": int(item["shift_id"]),
            "employee": employee,
            "employee_uuid": str(item["iiko_uuid"]),
            "role_id": str(item["iiko_role_id"]),
            "role_name": item["iiko_role_name"] or "",
            "template_id": template["id"],
            "template_name": template["name"],
            "day_mode": desired,
            "schedule_type_id": str(schedule_type_id),
            "schedule_type_code": schedule_type.get("code") or "",
            "date_from": date_from,
            "date_to": date_to,
        })
    return {"date": day.isoformat(), "point": point, "entries": entries,
            "skipped": skipped,
            # Все связанные с iiko сотрудники, у которых есть смена в этот день:
            # по ним решается, можно ли удалять «наши» смены из iiko.
            "employee_uuids": sorted({str(item["iiko_uuid"]) for item in enriched
                                      if item["iiko_uuid"]})}



# --- отправка в iiko -------------------------------------------------------- #

def purge_orphan_links(engine: Engine) -> int:
    """Удаляет связи смен, которых больше нет в графике.

    В SQLite `ON DELETE CASCADE` работает только при включённом
    `PRAGMA foreign_keys`, а проект его не включает. Без этой чистки удалённая
    смена оставляла бы «вечную» связь, и модуль создавал бы в iiko дубль вместо
    того, чтобы переиспользовать существующую смену.
    """
    with engine.begin() as connection:
        result = connection.execute(text("""
            DELETE FROM iiko_shift_links
            WHERE schedule_id NOT IN (SELECT shift_id FROM schedule)
        """))
    return int(result.rowcount or 0)


def normalize_days(days: list[dict[str, Any]] | list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Пары `(дата, точка)` без дублей и мусора, в стабильном порядке.

    Регистр точки сохраняется как есть: в БД коды точек кириллические и в
    верхнем регистре (`УЯ`, `ДЕ`), а `=` в SQLite для кириллицы
    регистрозависимо — приведение к нижнему регистру давало бы 0 смен в день.

    Ограничение `MAX_PUSH_DAYS` считается по **уникальным датам**, а не по
    парам: при двух точках период не должен укорачиваться вдвое.
    """
    seen: dict[tuple[str, str], None] = {}
    for item in days or []:
        if isinstance(item, dict):
            raw_date, raw_point = item.get("date"), item.get("point")
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            raw_date, raw_point = item[0], item[1]
        else:
            continue
        try:
            day = _as_date(raw_date).isoformat()
        except (TypeError, ValueError):
            continue
        point = str(raw_point or "").strip()
        if day and point:
            seen[(day, point)] = None
    pairs = sorted(seen)
    dates = sorted({day for day, _ in pairs})
    if len(dates) > MAX_PUSH_DAYS:
        allowed = set(dates[:MAX_PUSH_DAYS])
        pairs = [pair for pair in pairs if pair[0] in allowed]
    return pairs


def _links_for(connection: Any, shift_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Связи смен Crew Desk с iiko по списку `schedule_id`."""
    ids = [int(value) for value in shift_ids]
    if not ids:
        return {}
    placeholders = ", ".join(f":id{index}" for index in range(len(ids)))
    params = {f"id{index}": value for index, value in enumerate(ids)}
    rows = connection.execute(text(
        "SELECT schedule_id, iiko_shift_id, iiko_schedule_type_id, sync_status, last_error "
        f"FROM iiko_shift_links WHERE schedule_id IN ({placeholders})"
    ), params).mappings().all()
    return {int(row["schedule_id"]): dict(row) for row in rows}


def _linked_shift_ids(connection: Any, remote_ids: list[str]) -> set[str]:
    """UUID смен iiko, которые уже связаны хотя бы с одной сменой Crew Desk."""
    ids = [str(value) for value in remote_ids if value]
    if not ids:
        return set()
    placeholders = ", ".join(f":id{index}" for index in range(len(ids)))
    params = {f"id{index}": value for index, value in enumerate(ids)}
    rows = connection.execute(text(
        "SELECT iiko_shift_id FROM iiko_shift_links "
        f"WHERE iiko_shift_id IN ({placeholders})"
    ), params).scalars().all()
    return {str(value) for value in rows if value}


def _same_shift(remote: dict[str, Any], entry: dict[str, Any]) -> bool:
    """Совпадает ли смена в iiko с тем, что мы хотим отправить."""
    if str(remote.get("scheduleTypeId") or "") != str(entry["schedule_type_id"]):
        return False
    for field, wanted in (("dateFrom", entry["date_from"]), ("dateTo", entry["date_to"])):
        left, right = _parse_iso(remote.get(field)), _parse_iso(wanted)
        if left is None or right is None:
            return False
        if abs((left - right).total_seconds()) >= 60:
            return False
    return True




def _busy_uuids(engine: Engine, day: date) -> set[str]:
    """Сотрудники, у которых есть смена в Crew Desk в этот день (любая точка)."""
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT DISTINCT CAST(u.iiko_uuid AS TEXT) AS uuid
            FROM schedule s JOIN users u ON CAST(u.iiko_id AS TEXT) = s.iiko_id
            WHERE s.shift_date = :day AND COALESCE(s.is_active, 1) = 1
              AND u.iiko_uuid IS NOT NULL AND u.iiko_uuid <> ''
        """), {"day": day.isoformat()}).scalars().all()
    return {str(value) for value in rows if value}


def _known_uuids(engine: Engine) -> set[str]:
    """Сотрудники, связанные с iiko. Чужие смены не трогаем никогда."""
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT iiko_uuid FROM users
            WHERE iiko_uuid IS NOT NULL AND iiko_uuid <> ''
        """)).scalars().all()
    return {str(value) for value in rows if value}


def _point_type_ids(engine: Engine, point: str) -> set[str]:
    """Типы смен iiko, замапленные на шаблоны этой точки («наши» для неё)."""
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT DISTINCT m.iiko_schedule_type_id
            FROM iiko_shift_mapping m
            JOIN web_shift_templates t ON t.id = m.template_id
            WHERE t.point = :point
        """), {"point": point}).scalars().all()
    return {str(value) for value in rows if value}


def _persist_day(engine: Engine, plan: dict[str, Any],
                 results: list[dict[str, Any]]) -> None:
    """Сохраняет статусы синхронизации и связи смен (одна транзакция на день)."""
    with engine.begin() as connection:
        for item in plan["skipped"]:
            reason = SKIP_REASONS.get(item["reason"], item["reason"])
            connection.execute(text("""
                INSERT INTO iiko_shift_links (schedule_id, sync_status, last_error, updated_at)
                VALUES (:schedule_id, 'skipped', :reason, CURRENT_TIMESTAMP)
                ON CONFLICT(schedule_id) DO UPDATE SET
                    sync_status = 'skipped', last_error = :reason,
                    updated_at = CURRENT_TIMESTAMP
            """), {"schedule_id": int(item["shift_id"]), "reason": reason})
        for item in results:
            status = item.get("status")
            entry = item.get("entry")
            if not entry:
                if status == "delete_error":
                    connection.execute(text("""
                        UPDATE iiko_shift_links SET sync_status = 'error',
                                                    last_error = :error,
                                                    updated_at = CURRENT_TIMESTAMP
                        WHERE iiko_shift_id = :iiko_shift_id
                    """), {"iiko_shift_id": item["iiko_shift_id"],
                           "error": item.get("error")})
                elif status == "delete":
                    connection.execute(text(
                        "DELETE FROM iiko_shift_links WHERE iiko_shift_id = :iiko_shift_id"
                    ), {"iiko_shift_id": item["iiko_shift_id"]})
                continue
            schedule_id = int(entry["schedule_id"])
            if status == "error":
                connection.execute(text("""
                    INSERT INTO iiko_shift_links (
                        schedule_id, iiko_shift_id, iiko_schedule_type_id, sync_status,
                        last_error, updated_at
                    ) VALUES (:schedule_id, :iiko_shift_id, :type_id, 'error', :error,
                              CURRENT_TIMESTAMP)
                    ON CONFLICT(schedule_id) DO UPDATE SET
                        sync_status = 'error', last_error = :error,
                        updated_at = CURRENT_TIMESTAMP
                """), {"schedule_id": schedule_id,
                       "iiko_shift_id": item.get("iiko_shift_id") or None,
                       "type_id": entry["schedule_type_id"], "error": item.get("error")})
                continue
            # Смена синхронизирована: связь уникальна по iiko_shift_id.
            connection.execute(text("""
                DELETE FROM iiko_shift_links
                WHERE iiko_shift_id = :iiko_shift_id AND schedule_id <> :schedule_id
            """), {"iiko_shift_id": item["iiko_shift_id"], "schedule_id": schedule_id})
            connection.execute(text("""
                INSERT INTO iiko_shift_links (
                    schedule_id, iiko_shift_id, iiko_schedule_type_id, sync_status,
                    last_error, synced_at, updated_at
                ) VALUES (:schedule_id, :iiko_shift_id, :type_id, 'synced', NULL,
                          CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(schedule_id) DO UPDATE SET
                    iiko_shift_id = excluded.iiko_shift_id,
                    iiko_schedule_type_id = excluded.iiko_schedule_type_id,
                    sync_status = 'synced', last_error = NULL,
                    synced_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            """), {"schedule_id": schedule_id, "iiko_shift_id": item["iiko_shift_id"],
                   "type_id": entry["schedule_type_id"]})


def sync_day(engine: Engine, client: Any, plan: dict[str, Any], department_id: str,
             dry_run: bool = False) -> dict[str, Any]:
    """Синхронизирует одну точку за один день (create/update/delete в iiko).

    Удаляются только «наши» смены — связанные через `iiko_shift_links` или
    имеющие тип из матрицы сопоставления, — и только у сотрудников, у которых в
    этот день вообще нет смен в Crew Desk. Разовые смены iiko (генуборка,
    праздники, именные) с незнакомым типом не трогаются никогда.
    """
    day = date.fromisoformat(plan["date"])
    zone = app_timezone()
    counters = {"created": 0, "updated": 0, "unchanged": 0, "deleted": 0,
                "protected": 0, "errors": 0}
    # iikoServer трактует `to` как полуинтервал [from, to) — до 00:00 даты `to`,
    # поэтому запрос за один день `(day, day)` всегда пуст. Читаем день+1 и
    # оставляем только смены, чья локальная дата `dateFrom` строго равна дню,
    # чтобы смены следующего дня не попали в `remote`, даже если сервер отдаст
    # `to` включительно.
    remote: dict[str, dict[str, Any]] = {}
    for row in client.get_schedule(day, day + timedelta(days=1)):
        if department_id and row.get("departmentId") \
                and str(row["departmentId"]) != department_id:
            continue
        start_dt = _parse_iso(row.get("dateFrom"))
        if start_dt is None or start_dt.astimezone(zone).date() != day:
            continue
        if row.get("id"):
            remote[str(row["id"])] = row

    entry_ids = [int(entry["schedule_id"]) for entry in plan["entries"]]
    with engine.connect() as connection:
        links = _links_for(connection, entry_ids)
        linked_ids = _linked_shift_ids(connection, list(remote))
    mapped_types = _point_type_ids(engine, plan["point"])
    owned = {shift_id for shift_id, row in remote.items()
             if shift_id in linked_ids
             or str(row.get("scheduleTypeId") or "") in mapped_types}

    used: set[str] = set()
    results: list[dict[str, Any]] = []
    for entry in plan["entries"]:
        link = links.get(int(entry["schedule_id"])) or {}
        target = str(link.get("iiko_shift_id") or "")
        if target not in remote:
            target = ""
        if not target:
            # Смена, созданная вручную в iiko тем же типом для того же человека,
            # «усыновляется» вместо создания дубля.
            for shift_id, row in remote.items():
                if shift_id in used or shift_id in linked_ids or shift_id not in owned:
                    continue
                if str(row.get("employeeId") or "") != entry["employee_uuid"]:
                    continue
                if str(row.get("scheduleTypeId") or "") != entry["schedule_type_id"]:
                    continue
                target = shift_id
                break
        if target:
            used.add(target)
            if _same_shift(remote[target], entry):
                counters["unchanged"] += 1
                results.append({"entry": entry, "status": "ok", "iiko_shift_id": target})
                continue
        if dry_run:
            counters["updated" if target else "created"] += 1
            results.append({"entry": entry, "status": "update" if target else "create",
                            "iiko_shift_id": target})
            continue
        try:
            if target:
                client.update_shift(target, entry["employee_uuid"], entry["role_id"],
                                    department_id, entry["schedule_type_id"],
                                    entry["schedule_type_code"], entry["date_from"],
                                    entry["date_to"])
                counters["updated"] += 1
                results.append({"entry": entry, "status": "update", "iiko_shift_id": target})
            else:
                new_id = client.create_shift(entry["employee_uuid"], entry["role_id"],
                                             department_id, entry["schedule_type_id"],
                                             entry["schedule_type_code"], entry["date_from"],
                                             entry["date_to"])
                counters["created"] += 1
                results.append({"entry": entry, "status": "create", "iiko_shift_id": new_id})
        except IikoApiError as error:
            counters["errors"] += 1
            results.append({"entry": entry, "status": "error",
                            "iiko_shift_id": target or None,
                            "error": str(error)[:400]})

    busy = _busy_uuids(engine, day)
    known = _known_uuids(engine)
    for shift_id in sorted(owned - used):
        row = remote[shift_id]
        employee = str(row.get("employeeId") or "")
        # Сотрудник ещё работает в этот день (на любой точке) или его нет в
        # Crew Desk — смену не трогаем: это не «наша» правка.
        if employee in busy or employee not in known:
            counters["protected"] += 1
            continue
        if dry_run:
            counters["deleted"] += 1
            results.append({"status": "delete", "iiko_shift_id": shift_id, "entry": None})
            continue
        try:
            client.delete_shift(shift_id)
            counters["deleted"] += 1
            results.append({"status": "delete", "iiko_shift_id": shift_id, "entry": None})
        except IikoApiError as error:
            counters["errors"] += 1
            results.append({"status": "delete_error", "iiko_shift_id": shift_id,
                            "entry": None, "error": str(error)[:400]})

    if not dry_run:
        _persist_day(engine, plan, results)

    return {
        **counters,
        "date": plan["date"],
        "point": plan["point"],
        "skipped": len(plan["skipped"]),
        "skip_reasons": {item["reason"]: SKIP_REASONS.get(item["reason"], item["reason"])
                         for item in plan["skipped"]},
        "messages": [{"status": item["status"], "employee":
                      (item.get("entry") or {}).get("employee", ""),
                      "error": item.get("error")} for item in results
                     if item["status"] in {"error", "delete_error"}],
    }

def push_days(engine: Engine, days: list[dict[str, Any]] | list[tuple[str, str]],
              dry_run: bool = False,
              client_factory: Callable[[dict[str, str]], Any] = client_for) -> dict[str, Any]:
    """Отправляет график Crew Desk → iiko за список пар `(дата, точка)`.

    `dry_run` — предпросмотр: читаем расписание iiko и считаем операции, но
    ничего не меняем и не пишем в БД. Одна сессия iikoServer на весь вызов:
    лицензия iiko не бесконечна.
    """
    pairs = normalize_days(days)
    if not pairs:
        raise ValueError("Не выбран ни один день для синхронизации")
    if not dry_run:
        purge_orphan_links(engine)
    settings = require_credentials(engine)
    department_id = settings.get(KEY_DEPARTMENT, "")
    totals = {"created": 0, "updated": 0, "unchanged": 0, "deleted": 0,
              "protected": 0, "errors": 0, "skipped": 0}
    days_result: list[dict[str, Any]] = []
    with client_factory(settings) as client:
        for day_text, point in pairs:
            plan = day_plan(engine, _as_date(day_text), point)
            result = sync_day(engine, client, plan, department_id, dry_run)
            for key in totals:
                totals[key] += int(result.get(key) or 0)
            days_result.append(result)
    status = "ok"
    if totals["errors"]:
        status = "partial" if (totals["created"] or totals["updated"]
                               or totals["unchanged"] or totals["deleted"]) else "error"
    # `days` — число уникальных дат (30 дней × 2 точки = 30, а не 60); пары —
    # отдельным полем, чтобы не пугать при проверке предпросмотра.
    day_count = len({day for day, _ in pairs})
    log_entry(engine, "push",
              ("preview" if dry_run else "sync") + f" · дней: {day_count}",
              status, {**totals, "days": day_count, "pairs": len(pairs),
                       "dry_run": dry_run})
    return {"dry_run": dry_run, "days": day_count, "pairs": len(pairs),
            "totals": totals, "results": days_result}


def error_days(engine: Engine) -> list[tuple[str, str]]:
    """Пары `(дата, точка)` смен со статусом `error`/`pending` — для «Повторить»."""
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT DISTINCT s.shift_date AS day, st.point AS point
            FROM iiko_shift_links l
            JOIN schedule s ON s.shift_id = l.schedule_id
            JOIN shift_types st ON st.id = s.shift_type_id
            WHERE l.sync_status IN ('error', 'pending')
            ORDER BY s.shift_date
        """)).mappings().all()
    return [(str(row["day"])[:10], str(row["point"])) for row in rows]


def retry_errors(engine: Engine, dry_run: bool = False) -> dict[str, Any]:
    """Повторная отправка всех смен, упавших в `error`/`pending`."""
    pairs = error_days(engine)
    if not pairs:
        return {"days": 0, "totals": {}, "message": "Нет смен для повтора"}
    return push_days(engine, pairs, dry_run=dry_run)


def sync_after_calendar_change(engine: Engine, days: list[dict[str, Any]]) -> None:
    """Точечная отправка после правки календаря (вызывается из BackgroundTasks).

    Никогда не выбрасывает исключения: сеть iiko может быть недоступна, но
    сохранение графика в Crew Desk уже зафиксировано, и откатывать его нельзя.
    """
    try:
        if not auto_sync_enabled(engine):
            return
        pairs = normalize_days(days)
        if not pairs:
            return
        push_days(engine, pairs)
    except Exception as error:  # noqa: BLE001 — фоновая задача не должна падать в никуда
        logger.warning("iiko: автосинхронизация не выполнена: %s", error)
        try:
            log_entry(engine, "push", "auto-sync", "error", str(error)[:400])
        except Exception:  # noqa: BLE001 — журнал тоже может быть недоступен
            logger.exception("iiko: не удалось записать ошибку автосинхронизации")




# --- справочники ------------------------------------------------------------ #

def require_connection(engine: Engine) -> dict[str, str]:
    """Минимум для любого запроса к iiko: адрес, логин и пароль."""
    settings = read_settings(engine)
    if not settings.get(KEY_SERVER_URL) or not settings.get(KEY_LOGIN) \
            or not decrypt_password(settings.get(KEY_PASSWORD)):
        raise ValueError("Заполните адрес сервера, логин и пароль iiko")
    return settings


def _collect_schedule_roles(client: Any,
                            days: int = ROLE_HISTORY_DAYS) -> dict[str, dict[str, int]]:
    """Частотная карта `scheduleTypeId → {roleId: N}` за последние `days` дней.

    В справочнике `/api/employees/schedule/types` iiko не связывает тип смены с
    должностью, но у каждой смены расписания есть и `scheduleTypeId`, и `roleId`.
    Историю читаем чанками по `IMPORT_CHUNK_DAYS` — большие периоды iiko отдаёт
    с таймаутом.
    """
    today = date.today()
    start = today - timedelta(days=days)
    counts: dict[str, dict[str, int]] = {}
    chunk_start = start
    while chunk_start <= today:
        chunk_end = min(chunk_start + timedelta(days=IMPORT_CHUNK_DAYS - 1), today)
        for row in client.get_schedule(chunk_start, chunk_end):
            type_id = str(row.get("scheduleTypeId") or "")
            role_id = str(row.get("roleId") or "")
            if not type_id or not role_id:
                continue
            bucket = counts.setdefault(type_id, {})
            bucket[role_id] = bucket.get(role_id, 0) + 1
        chunk_start = chunk_end + timedelta(days=1)
    return counts


def _dominant_role(counts: dict[str, int]) -> str | None:
    """Основная должность типа смены: самый частый `roleId`, если доля ≥ порога."""
    total = sum(counts.values())
    if not total:
        return None
    role_id, hits = max(counts.items(), key=lambda item: item[1])
    return role_id if hits / total >= ROLE_DOMINANT_SHARE else None


def sync_dictionaries(engine: Engine,
                      client_factory: Callable[[dict[str, str]], Any] = client_for
                      ) -> dict[str, Any]:
    """Обновляет кэши справочников и связывает сотрудников по `cardNumber`.

    Соответствие: `users.iiko_id` (логин в Crew Desk) == `cardNumber` карточки
    сотрудника в iiko. По сотруднику запоминаем `id` (uuid), `mainRoleId` и
    название должности.
    """
    settings = require_connection(engine)
    with client_factory(settings) as client:
        departments = client.get_departments()
        roles = client.get_roles()
        schedule_types = client.get_schedule_types()
        employees = client.get_employees()
        # Должность типа смены справочник `/schedule/types` не отдаёт, но она есть
        # у каждой смены в истории: по ней и определяем основную должность.
        try:
            role_counts = _collect_schedule_roles(client)
            history_ok = True
        except Exception:  # noqa: BLE001 — сбой истории не должен ронять справочники
            logger.warning("iiko: история расписания не прочитана — role_id не обновляем",
                           exc_info=True)
            role_counts, history_ok = {}, False

    role_for_type = ({type_id: _dominant_role(counts)
                      for type_id, counts in role_counts.items()} if history_ok else {})
    save_departments_cache(engine, departments)
    roles_by_id = {str(role["id"]): role for role in roles}
    matched: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []

    with engine.begin() as connection:
        for role in roles:
            connection.execute(text("""
                INSERT INTO iiko_roles_cache (id, code, name, updated_at)
                VALUES (:id, :code, :name, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET code = excluded.code, name = excluded.name,
                                              updated_at = CURRENT_TIMESTAMP
            """), {"id": str(role["id"]), "code": role.get("code") or "",
                   "name": role.get("name") or ""})
        _drop_missing(connection, "iiko_roles_cache", [str(role["id"]) for role in roles])
        for schedule_type in schedule_types:
            connection.execute(text("""
                INSERT INTO iiko_schedule_types_cache (
                    id, code, name, start_time, length_minutes, tariff, comment, updated_at
                ) VALUES (:id, :code, :name, :start_time, :length, :tariff, :comment,
                          CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    code = excluded.code, name = excluded.name,
                    start_time = excluded.start_time, length_minutes = excluded.length_minutes,
                    tariff = excluded.tariff, comment = excluded.comment,
                    updated_at = CURRENT_TIMESTAMP
            """), {"id": str(schedule_type["id"]),
                   "code": schedule_type.get("code") or "",
                   "name": schedule_type.get("name") or "",
                   "start_time": schedule_type.get("startTime") or "",
                   "length": int(schedule_type.get("lengthMinutes") or 0),
                   "tariff": float(schedule_type.get("tariff") or 0),
                   "comment": schedule_type.get("comment") or ""})
        _drop_missing(connection, "iiko_schedule_types_cache",
                      [str(item["id"]) for item in schedule_types])
        # Должность типа пишем отдельным UPDATE: при сбое истории (history_ok=False)
        # существующие значения сохраняются — upsert выше колонку role_id не трогает.
        if history_ok:
            for schedule_type in schedule_types:
                type_id = str(schedule_type["id"])
                connection.execute(text(
                    "UPDATE iiko_schedule_types_cache SET role_id = :role_id WHERE id = :id"
                ), {"role_id": role_for_type.get(type_id), "id": type_id})

        by_card = {str(employee.get("cardNumber") or "").strip(): employee
                   for employee in employees
                   if employee.get("cardNumber") and not employee.get("deleted")}
        rows = connection.execute(text("""
            SELECT id, COALESCE(display_name, name) AS name, iiko_id
            FROM users WHERE is_active = 1 AND iiko_id IS NOT NULL
            ORDER BY name COLLATE NOCASE
        """)).mappings().all()
        for user in rows:
            card = str(user["iiko_id"]).strip()
            employee = by_card.get(card)
            if not employee:
                unmatched.append({"id": int(user["id"]), "name": user["name"],
                                  "iiko_id": user["iiko_id"]})
                continue
            role = roles_by_id.get(str(employee.get("mainRoleId") or ""), {})
            connection.execute(text("""
                UPDATE users SET iiko_uuid = :uuid, iiko_role_id = :role_id,
                                 iiko_role_name = :role_name
                WHERE id = :id
            """), {"uuid": str(employee["id"]),
                   "role_id": str(employee.get("mainRoleId") or ""),
                   "role_name": role.get("name") or "",
                   "id": int(user["id"])})
            matched.append({"id": int(user["id"]), "name": user["name"],
                            "uuid": str(employee["id"]),
                            "role_name": role.get("name") or ""})

    status = "ok" if not unmatched else "partial"
    log_entry(engine, "dict", "sync", status, {
        "departments": len(departments), "roles": len(roles),
        "schedule_types": len(schedule_types), "matched": len(matched),
        "unmatched": len(unmatched),
    })
    return {"matched": len(matched), "unmatched": unmatched,
            "departments": len(departments), "roles": len(roles),
            "schedule_types": len(schedule_types)}


def sync_employees_roles(engine: Engine,
                         client_factory: Callable[[dict[str, str]], Any] = client_for
                         ) -> dict[str, Any]:
    """Точечное обновление должностей сотрудников (кнопка в разделе «Команда»).

    Делает **два** запроса к iiko — `get_roles` и `get_employees`: подразделения,
    типы смен, 90-дневную историю должностей типов и матрицу сопоставления
    (`iiko_shift_mapping`) не трогает, поэтому дешевле и безопаснее полного
    `sync_dictionaries` и годится для правки «одному сотруднику сменили ставку».

    Соответствие — `users.iiko_id` == `cardNumber` карточки iiko; по сотруднику
    обновляются `iiko_uuid`, `iiko_role_id` и `iiko_role_name`. Сотрудник, чьей
    карточки больше нет среди активных в iiko, просто попадает в `unmatched`:
    его связь не обнуляется, чтобы не сломать отправку смен.
    """
    settings = require_connection(engine)
    with client_factory(settings) as client:
        roles = client.get_roles()
        employees = client.get_employees()

    roles_by_id = {str(role["id"]): role for role in roles}
    by_card = {str(employee.get("cardNumber") or "").strip(): employee
               for employee in employees
               if employee.get("cardNumber") and not employee.get("deleted")}
    matched = 0
    updated = 0
    unmatched: list[dict[str, Any]] = []

    with engine.begin() as connection:
        # Кэш ролей дополняем/освежаем, но не чистим: на его id ссылается матрица
        # сопоставления, и удаление строки ломало бы уже настроенные пары.
        for role in roles:
            connection.execute(text("""
                INSERT INTO iiko_roles_cache (id, code, name, updated_at)
                VALUES (:id, :code, :name, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET code = excluded.code, name = excluded.name,
                                              updated_at = CURRENT_TIMESTAMP
            """), {"id": str(role["id"]), "code": role.get("code") or "",
                   "name": role.get("name") or ""})
        rows = connection.execute(text("""
            SELECT id, COALESCE(display_name, name) AS name, iiko_id, iiko_uuid,
                   iiko_role_id, iiko_role_name
            FROM users WHERE is_active = 1 AND iiko_id IS NOT NULL
            ORDER BY name COLLATE NOCASE
        """)).mappings().all()
        for user in rows:
            employee = by_card.get(str(user["iiko_id"]).strip())
            if not employee:
                unmatched.append({"id": int(user["id"]), "name": user["name"],
                                  "iiko_id": user["iiko_id"]})
                continue
            matched += 1
            uuid = str(employee["id"])
            role_id = str(employee.get("mainRoleId") or "")
            role_name = (roles_by_id.get(role_id) or {}).get("name") or ""
            if uuid != str(user["iiko_uuid"] or "") \
                    or role_id != str(user["iiko_role_id"] or ""):
                updated += 1
            connection.execute(text("""
                UPDATE users SET iiko_uuid = :uuid, iiko_role_id = :role_id,
                                 iiko_role_name = :role_name
                WHERE id = :id
            """), {"uuid": uuid, "role_id": role_id, "role_name": role_name,
                   "id": int(user["id"])})

    status = "ok" if not unmatched else "partial"
    log_entry(engine, "dict", "sync-employees", status, {
        "roles": len(roles), "employees": len(employees),
        "matched": matched, "updated": updated, "unmatched": len(unmatched),
    })
    return {"ok": True, "matched": matched, "updated": updated,
            "unmatched": unmatched}


def _drop_missing(connection: Any, table: str, keep_ids: list[str]) -> None:
    """Убирает из кэша записи, которых больше нет в iiko."""
    if not keep_ids:
        return
    placeholders = ", ".join(f":id{index}" for index in range(len(keep_ids)))
    params = {f"id{index}": value for index, value in enumerate(keep_ids)}
    connection.execute(text(f"DELETE FROM {table} WHERE id NOT IN ({placeholders})"), params)


# --- матрица сопоставления -------------------------------------------------- #

def mapping_view(engine: Engine) -> dict[str, Any]:
    """Матрица + списки для формы: шаблоны, должности и типы смен iiko."""
    with engine.connect() as connection:
        templates = connection.execute(text("""
            SELECT id, name, point, start_time, end_time,
                   is_morning, is_evening, is_overlap, is_weekend
            FROM web_shift_templates ORDER BY order_index, id
        """)).mappings().all()
        mapping = connection.execute(text("""
            SELECT template_id, day_mode, iiko_role_id, iiko_schedule_type_id
            FROM iiko_shift_mapping ORDER BY template_id, day_mode
        """)).mappings().all()
        roles = connection.execute(text("""
            SELECT id, code, name FROM iiko_roles_cache ORDER BY name COLLATE NOCASE
        """)).mappings().all()
        schedule_types = connection.execute(text("""
            SELECT t.id, t.code, t.name, t.start_time, t.length_minutes, t.tariff,
                   t.comment, t.role_id, r.name AS role_name
            FROM iiko_schedule_types_cache AS t
            LEFT JOIN iiko_roles_cache AS r ON r.id = t.role_id
            ORDER BY t.name COLLATE NOCASE
        """)).mappings().all()
    view_templates = []
    for row in templates:
        flags = {"is_morning": bool(row["is_morning"]), "is_evening": bool(row["is_evening"]),
                 "is_overlap": bool(row["is_overlap"]), "is_weekend": bool(row["is_weekend"])}
        # Одиночный/парный тариф имеет смысл только для утренних и вечерних смен.
        modes = ["pair", "solo"] if (flags["is_morning"] or flags["is_evening"]) else ["any"]
        view_templates.append({
            "id": int(row["id"]), "name": row["name"], "point": row["point"],
            "start_time": _hhmm(row["start_time"]), "end_time": _hhmm(row["end_time"]),
            **flags, "modes": modes,
        })
    return {
        "templates": view_templates,
        "mapping": [{"template_id": int(row["template_id"]), "day_mode": row["day_mode"],
                     "iiko_role_id": row["iiko_role_id"],
                     "iiko_schedule_type_id": row["iiko_schedule_type_id"]}
                    for row in mapping],
        "roles": [{"id": str(row["id"]), "code": row["code"] or "",
                   "name": row["name"] or ""} for row in roles],
        "schedule_types": [{
            "id": str(row["id"]), "code": row["code"] or "", "name": row["name"] or "",
            "start_time": _hhmm(row["start_time"]),
            "length_minutes": int(row["length_minutes"] or 0),
            "tariff": float(row["tariff"] or 0), "comment": row["comment"] or "",
            "role_id": str(row["role_id"] or ""), "role_name": row["role_name"] or "",
        } for row in schedule_types],
        "day_modes": list(DAY_MODES),
        # Фильтр должностей: что выбрал админ и что реально используется командой.
        "mapped_role_ids": mapped_role_ids(engine),
        "team_role_ids": team_role_ids(engine),
    }


def save_mapping(engine: Engine, rows: Any) -> dict[str, Any]:
    """Сохраняет матрицу: пустой тип смены удаляет пару, остальные — upsert."""
    if not isinstance(rows, list):
        raise ValueError("Ожидался список пар сопоставления")
    view = mapping_view(engine)
    known_templates = {int(item["id"]) for item in view["templates"]}
    known_roles = {item["id"] for item in view["roles"]}
    known_types = {item["id"] for item in view["schedule_types"]}
    cleaned: list[tuple[int, str, str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Ожидался объект пары сопоставления")
        try:
            template_id = int(row.get("template_id"))
        except (TypeError, ValueError):
            raise ValueError("Не указан шаблон смены") from None
        if template_id not in known_templates:
            raise ValueError("Шаблон смены не найден")
        mode = str(row.get("day_mode") or "any").strip().lower()
        if mode not in DAY_MODES:
            raise ValueError("Неизвестный режим дня")
        role_id = str(row.get("iiko_role_id") or "").strip()
        if not role_id:
            continue
        if known_roles and role_id not in known_roles:
            raise ValueError("Должность iiko не найдена — обновите справочники")
        type_id = str(row.get("iiko_schedule_type_id") or "").strip()
        if type_id and known_types and type_id not in known_types:
            raise ValueError("Тип смены iiko не найден — обновите справочники")
        cleaned.append((template_id, mode, role_id, type_id))
    with engine.begin() as connection:
        for template_id, mode, role_id, type_id in cleaned:
            if not type_id:
                connection.execute(text("""
                    DELETE FROM iiko_shift_mapping
                    WHERE template_id = :template_id AND day_mode = :day_mode
                      AND iiko_role_id = :role_id
                """), {"template_id": template_id, "day_mode": mode, "role_id": role_id})
                continue
            connection.execute(text("""
                INSERT INTO iiko_shift_mapping (template_id, day_mode, iiko_role_id,
                                                iiko_schedule_type_id)
                VALUES (:template_id, :day_mode, :role_id, :type_id)
                ON CONFLICT(template_id, day_mode, iiko_role_id) DO UPDATE SET
                    iiko_schedule_type_id = excluded.iiko_schedule_type_id
            """), {"template_id": template_id, "day_mode": mode, "role_id": role_id,
                   "type_id": type_id})
    log_entry(engine, "dict", "mapping", "ok", {"rows": len(cleaned)})
    return mapping_view(engine)


# --- авто-подбор матрицы ---------------------------------------------------- #

def _point_hints(engine: Engine) -> dict[str, list[str]]:
    """Подсказки по точке для сопоставления: код, короткое и полное название."""
    hints: dict[str, list[str]] = {}
    for point in work_points.all_points(engine):
        values = [point.get("code"), point.get("title_alias"), point.get("title")]
        hints[str(point["code"])] = [str(value).strip().lower()
                                     for value in values if str(value or "").strip()]
    return hints


_LEADING_UNDERSCORES = re.compile(r"^[_\s]+")
# Тип смены, начинающийся с «СТ» (стажёр), но не «стойка»: «ст 1», «ст.», «ст-2».
_TRAINEE_TYPE_START = re.compile(r"^_?\s*ст\b")
# Маркеры пересменов: такие типы не должны доставаться обычной смене.
_OVERLAP_MARKERS = ("утр/пер", "пересмен")
# Тип смены исторически закреплён за должностью (`role_id`) — приоритет над словами.
_ROLE_ID_BONUS = 20


def _normalize_text(value: Any) -> str:
    """Регистр, `ё → е`, ведущие подчёркивания и лишние пробелы — не в счёт.

    В iiko должности и типы смен пишут как `_Стажер`, `_Бариста < 2`,
    `СТ 1` — без нормализации они никогда не совпадают дословно.
    """
    text = str(value or "").strip().lower().replace("ё", "е")
    return " ".join(_LEADING_UNDERSCORES.sub("", text).split())


def _role_category(role: dict[str, Any]) -> str:
    """Категория должности: `trainee` (стажёр), `chef` (шеф) или `barista`."""
    text = f"{_normalize_text(role.get('name'))} {_normalize_text(role.get('code'))}"
    if "стаж" in text:
        return "trainee"
    if "шеф" in text:
        return "chef"
    return "barista"


def _schedule_type_text(schedule_type: dict[str, Any]) -> str:
    """Код и название типа смены без комментария — по ним ищем маркеры."""
    return " ".join(part for part in (_normalize_text(schedule_type.get("code")),
                                      _normalize_text(schedule_type.get("name"))) if part)


def _is_trainee_type(text: str) -> bool:
    return "стаж" in text or bool(_TRAINEE_TYPE_START.match(text))


def _is_chef_type(text: str) -> bool:
    return "шеф" in text


def _is_overlap_type(text: str) -> bool:
    return any(marker in text for marker in _OVERLAP_MARKERS)


def _schedule_type_score(schedule_type: dict[str, Any], template: dict[str, Any],
                         hints: list[str], role: dict[str, Any], mode: str) -> int:
    """Эвристическая оценка «насколько тип смены подходит этой паре».

    Жёсткие правила (score = 0, пара даже не рассматривается):
    * стажёрские типы — только для стажёрских должностей, `шеф`-типы — только для
      шеф-должностей (иначе всем подставлялась смена стажёра);
    * `СОБР`-шаблону нужен `СОБР`-тип, и наоборот;
    * `УТР/ПЕР`- и пересменные типы не подходят обычной смене.
    """
    if int(schedule_type.get("length_minutes") or 0) <= 0:
        return 0
    type_text = _schedule_type_text(schedule_type)
    template_text = _normalize_text(template.get("name"))
    category = _role_category(role)
    trainee_type = _is_trainee_type(type_text)
    chef_type = _is_chef_type(type_text)
    # Должность типа смены из истории авторитетнее слов: чужой роли тип не
    # подходит вовсе, «своей» — получает приоритет (бонус в оценке ниже).
    type_role = str(schedule_type.get("role_id") or "")
    role_id_match = bool(type_role) and type_role == str(role.get("id"))
    if type_role and not role_id_match:
        return 0
    if not type_role and trainee_type and category != "trainee":
        return 0
    if not type_role and chef_type and category != "chef":
        return 0
    meeting_template = "собр" in template_text
    if meeting_template != ("собр" in type_text):
        return 0
    overlap_template = bool(template.get("is_overlap")) or any(
        marker in template_text for marker in _OVERLAP_MARKERS)
    if not overlap_template and _is_overlap_type(type_text):
        return 0
    haystack = " ".join(part for part in (
        type_text, _normalize_text(schedule_type.get("comment"))) if part)
    score = 0
    if _hhmm(schedule_type.get("start_time")) == template["start_time"]:
        score += 3
    if any(hint and hint in haystack for hint in hints):
        score += 2
    # Точное имя должности в типе смены: `_Бариста < 2` → `бариста < 2`.
    role_text = _normalize_text(role.get("name"))
    if role_text and role_text in haystack:
        score += 3
    elif category == "barista" and "бариста" in haystack:
        score += 1
    if category == "trainee" and trainee_type:
        score += 3
    if role_id_match:
        # Тип исторически закреплён за этой должностью — перебиваем эвристики.
        score += _ROLE_ID_BONUS
    if category == "chef" and chef_type:
        score += 3
    pair_marker = "2/2" in haystack or "2х2" in haystack
    if mode == "pair":
        if pair_marker:
            score += 2
    elif mode == "solo":
        score -= 2 if pair_marker else 1
    elif pair_marker:
        # Режим «Любой» — это пересмен и собрания, парный тариф им не нужен.
        score -= 1
    if template.get("is_weekend"):
        if "вых" in type_text:
            score += 4
        elif "праздн" in type_text:
            score += 2
    elif "вых" in type_text:
        # Обычной смене выходной тип не годится: штраф больше любого бонуса.
        score -= 6
    if meeting_template:
        score += 3
    if overlap_template and _is_overlap_type(type_text):
        score += 3
    return score


def auto_suggest_mapping(engine: Engine) -> dict[str, Any]:
    """Предлагает предзаполнение матрицы (админ проверяет и сохраняет сам).

    Признаки: совпадение `startTime` типа смены с началом шаблона, вхождение
    кода/названия точки в код/название типа, маркер `2/2` для парного режима,
    нормализованное совпадение названия должности, маркеры выходных/праздников,
    собраний и пересменов. Стажёрские и `шеф`-типы смен достаются только
    одноимённым должностям (см. `_schedule_type_score`).
    """
    view = mapping_view(engine)
    if not view["schedule_types"] or not view["roles"]:
        raise ValueError("Сначала обновите справочники iiko")
    hints_by_point = _point_hints(engine)
    # Фильтр должностей: если админ выбрал конкретные — подбираем только по ним.
    selected = set(view.get("mapped_role_ids") or [])
    roles = [role for role in view["roles"] if not selected or role["id"] in selected]
    if not roles:
        raise ValueError("Выбранные должности не найдены в справочнике — обновите справочники")
    suggestions: list[dict[str, Any]] = []
    for template in view["templates"]:
        hints = hints_by_point.get(str(template["point"]), [])
        for mode in template["modes"]:
            for role in roles:
                best: dict[str, Any] | None = None
                best_score = 0
                for schedule_type in view["schedule_types"]:
                    score = _schedule_type_score(schedule_type, template, hints,
                                                 role, mode)
                    if score > best_score:
                        best, best_score = schedule_type, score
                if best is None or best_score < 3:
                    continue
                suggestions.append({
                    "template_id": template["id"],
                    "template_name": template["name"],
                    "point": template["point"],
                    "start_time": template["start_time"],
                    "day_mode": mode,
                    "iiko_role_id": role["id"],
                    "role_name": role["name"],
                    "iiko_schedule_type_id": best["id"],
                    "schedule_type_label": " · ".join(part for part in (
                        best["code"], best["start_time"], best["comment"]) if part),
                    "score": best_score,
                })
    return {"suggestions": suggestions}


# --- импорт истории --------------------------------------------------------- #

def _import_type_map(connection: Any) -> dict[str, dict[str, Any]]:
    """`scheduleTypeId` → шаблон Crew Desk (первая пара в матрице)."""
    rows = connection.execute(text("""
        SELECT m.iiko_schedule_type_id, t.id AS template_id, t.point,
               t.start_time, t.end_time, t.name
        FROM iiko_shift_mapping m
        JOIN web_shift_templates t ON t.id = m.template_id
        ORDER BY m.id
    """)).mappings().all()
    mapping: dict[str, dict[str, Any]] = {}
    for row in rows:
        mapping.setdefault(str(row["iiko_schedule_type_id"]), {
            "template_id": int(row["template_id"]), "point": row["point"],
            "start_time": _hhmm(row["start_time"]), "end_time": _hhmm(row["end_time"]),
            "name": row["name"],
        })
    return mapping


def _guess_point(schedule_type: dict[str, Any],
                 points: list[dict[str, Any]]) -> str | None:
    """Точка по коду/названию типа смены — для исторических разовых смен."""
    haystack = " ".join(str(schedule_type.get(key) or "")
                        for key in ("code", "name", "comment")).lower()
    if not haystack.strip():
        return None
    best: tuple[int, str] | None = None
    for point in points:
        for hint in (point.get("code"), point.get("title_alias"), point.get("title")):
            text = str(hint or "").strip().lower()
            if text and text in haystack and (best is None or len(text) > best[0]):
                best = (len(text), str(point["code"]))
    return best[1] if best else None


def _local_times(row: dict[str, Any], zone: tzinfo) -> tuple[str, str] | None:
    """Фактические `ЧЧ:ММ` из `dateFrom`/`dateTo` iiko (с учётом таймзоны)."""
    start, end = _parse_iso(row.get("dateFrom")), _parse_iso(row.get("dateTo"))
    if start is None or end is None:
        return None
    return start.astimezone(zone).strftime("%H:%M"), end.astimezone(zone).strftime("%H:%M")


def _ensure_shift_type(connection: Any, start_time: str, end_time: str, point: str) -> int:
    """Тип смены Crew Desk по `(начало, конец, точка)`, при отсутствии — создаём.

    Логика та же, что в `calendar_service._shift_type_id`: график опирается на
    `shift_types`, поэтому импорт обязан пользоваться тем же справочником.
    """
    found = connection.execute(text("""
        SELECT id FROM shift_types
        WHERE strftime('%H:%M', start_time) = :start_time
          AND strftime('%H:%M', end_time) = :end_time AND point = :point
        ORDER BY id LIMIT 1
    """), {"start_time": start_time, "end_time": end_time, "point": point}).scalar_one_or_none()
    if found is not None:
        return int(found)
    start_hour = int(str(start_time)[:2] or 0)
    kind = "morning" if start_hour < 10 else "evening" if start_hour >= 14 else "hybrid"
    label = {"morning": "Утро", "hybrid": "Пересмена", "evening": "Вечер"}[kind]
    return int(connection.execute(text("""
        INSERT INTO shift_types (start_time, end_time, point, name, shift_type, created_at)
        VALUES (:start_time, :end_time, :point, :name, :kind, CURRENT_TIMESTAMP)
        RETURNING id
    """), {"start_time": start_time, "end_time": end_time, "point": point,
           "name": f"{label} {point}", "kind": kind}).scalar_one())


def import_history_from_iiko(engine: Engine, date_from: Any, date_to: Any,
                             dry_run: bool = False, overwrite: bool = False,
                             client_factory: Callable[[dict[str, str]], Any] = client_for
                             ) -> dict[str, Any]:
    """Импорт истории iiko → Crew Desk за период (по умолчанию без перезаписи).

    iiko отдаёт большие периоды с таймаутом, поэтому читаем кусками по
    `IMPORT_CHUNK_DAYS` дней. Точка и «человеческое» время берутся из шаблона,
    если тип смены есть в матрице; для исторических/разовых смен точка
    угадывается по коду/названию типа, а время — фактическое из iiko.
    """
    start, end = _as_date(date_from), _as_date(date_to)
    if end < start:
        raise ValueError("Дата окончания раньше даты начала")
    if (end - start).days + 1 > MAX_IMPORT_DAYS:
        raise ValueError(f"Слишком длинный период: не более {MAX_IMPORT_DAYS} дней")
    settings = require_credentials(engine)
    zone = app_timezone()
    points = work_points.all_points(engine)

    with engine.connect() as connection:
        users_by_uuid = {str(row["iiko_uuid"]): dict(row) for row in connection.execute(text("""
            SELECT id, iiko_id, iiko_uuid, COALESCE(display_name, name) AS name
            FROM users WHERE iiko_uuid IS NOT NULL AND iiko_uuid <> ''
        """)).mappings().all()}
        type_map = _import_type_map(connection)
        schedule_types = _schedule_types(connection)
        existing = {(str(row["shift_date"])[:10], str(row["iiko_id"]))
                    for row in connection.execute(text("""
                        SELECT shift_date, iiko_id FROM schedule
                        WHERE shift_date BETWEEN :start AND :end
                          AND COALESCE(is_active, 1) = 1
                    """), {"start": start.isoformat(), "end": end.isoformat()}).mappings().all()}

    stats = {"found": 0, "created": 0, "skipped_existing": 0,
             "skipped_unknown_employee": 0, "skipped_unknown_point": 0, "errors": 0}
    planned: list[dict[str, Any]] = []
    planned_keys: set[tuple[str, str]] = set()

    with client_factory(settings) as client:
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(days=IMPORT_CHUNK_DAYS - 1), end)
            # `to` у iikoServer — полуинтервал [from, to): читаем ещё день, иначе
            # теряется последний день каждого чанка. Локальная дата `dateFrom`
            # обязательно проверяется — смены вне [start, end] в диапазон не попадут.
            for row in client.get_schedule(chunk_start, chunk_end + timedelta(days=1)):
                start_dt = _parse_iso(row.get("dateFrom"))
                if start_dt is None:
                    stats["errors"] += 1
                    continue
                day = start_dt.astimezone(zone).date()
                if day < start or day > end:
                    continue
                stats["found"] += 1
                employee = users_by_uuid.get(str(row.get("employeeId") or ""))
                if employee is None:
                    stats["skipped_unknown_employee"] += 1
                    continue
                key = (day.isoformat(), str(employee["iiko_id"]))
                # При overwrite=True существующая смена не блокирует импорт: она
                # будет удалена и записана заново в блоке сохранения ниже.
                if (not overwrite and key in existing) or key in planned_keys:
                    stats["skipped_existing"] += 1
                    continue
                type_id = str(row.get("scheduleTypeId") or "")
                template = type_map.get(type_id)
                schedule_type = schedule_types.get(type_id, {})
                if template:
                    point = template["point"]
                    start_time, end_time = template["start_time"], template["end_time"]
                else:
                    point = _guess_point(schedule_type, points)
                    times = _local_times(row, zone)
                    if not point or times is None:
                        stats["skipped_unknown_point"] += 1
                        continue
                    start_time, end_time = times
                planned.append({
                    "date": day.isoformat(), "iiko_id": str(employee["iiko_id"]),
                    "shift_date": day, "point": point,
                    "start_time": start_time, "end_time": end_time,
                    "employee": employee["name"],
                    "iiko_shift_id": str(row.get("id") or ""),
                    "schedule_type_id": type_id,
                    "mapped": bool(template),
                })
                planned_keys.add(key)
            chunk_start = chunk_end + timedelta(days=1)

    stats["planned"] = len(planned)

    if not dry_run and planned:
        with engine.begin() as connection:
            for item in planned:
                if overwrite:
                    connection.execute(text("""
                        DELETE FROM schedule WHERE shift_date = :day AND iiko_id = :iiko_id
                    """), {"day": item["date"], "iiko_id": item["iiko_id"]})
                shift_type_id = _ensure_shift_type(connection, item["start_time"],
                                                   item["end_time"], item["point"])
                shift_id = int(connection.execute(text("""
                    INSERT INTO schedule (shift_date, iiko_id, shift_type_id, created_at,
                                          updated_at, source, version, is_active)
                    VALUES (:day, :iiko_id, :shift_type_id, CURRENT_TIMESTAMP,
                            CURRENT_TIMESTAMP, 'iiko', 1, 1)
                    RETURNING shift_id
                """), {"day": item["date"], "iiko_id": item["iiko_id"],
                       "shift_type_id": shift_type_id}).scalar_one())
                connection.execute(text(
                    "DELETE FROM iiko_shift_links WHERE iiko_shift_id = :iiko_shift_id"
                ), {"iiko_shift_id": item["iiko_shift_id"]})
                connection.execute(text("""
                    INSERT INTO iiko_shift_links (
                        schedule_id, iiko_shift_id, iiko_schedule_type_id, sync_status,
                        synced_at, updated_at
                    ) VALUES (:schedule_id, :iiko_shift_id, :type_id, 'synced',
                              CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """), {"schedule_id": shift_id, "iiko_shift_id": item["iiko_shift_id"],
                       "type_id": item["schedule_type_id"]})
                stats["created"] += 1

    status = "ok"
    if stats["errors"] or stats["skipped_unknown_point"] or stats["skipped_unknown_employee"]:
        status = "partial"
    log_entry(engine, "pull", ("preview" if dry_run else "import")
              + f" · {start.isoformat()}–{end.isoformat()}", status,
              {**stats, "dry_run": dry_run, "overwrite": overwrite})
    preview = [{key: item[key] for key in ("date", "employee", "point", "start_time",
                                           "end_time", "mapped")}
               for item in planned[:20]]
    return {"dry_run": dry_run, "overwrite": overwrite,
            "date_from": start.isoformat(), "date_to": end.isoformat(),
            "stats": stats, "preview": preview}


# --- API (панель управления) ------------------------------------------------ #

router = APIRouter(prefix="/api/iiko", tags=["iiko"])


async def _json_body(request: Request) -> Any:
    try:
        return await request.json()
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Ожидался объект JSON") from None


def _read_json_object(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Ожидался объект JSON")
    return payload


def _ensure_enabled() -> None:
    """Операции с данными iiko доступны только при включённом модуле."""
    if not is_enabled(engine):
        raise HTTPException(status_code=409,
                            detail="Модуль «Синхронизация iiko» выключен в панели управления")


def config_payload() -> dict[str, Any]:
    """Всё для блока подключения: настройки (без пароля), кэши, журнал, сводка."""
    settings = read_settings(engine)
    with engine.connect() as connection:
        roles = [{"id": str(row["id"]), "code": row["code"] or "", "name": row["name"] or ""}
                 for row in connection.execute(text("""
                     SELECT id, code, name FROM iiko_roles_cache ORDER BY name COLLATE NOCASE
                 """)).mappings().all()]
        schedule_types = [{
            "id": str(row["id"]), "code": row["code"] or "", "name": row["name"] or "",
            "start_time": _hhmm(row["start_time"]),
            "length_minutes": int(row["length_minutes"] or 0),
            "comment": row["comment"] or "",
            "role_id": str(row["role_id"] or ""), "role_name": row["role_name"] or "",
        } for row in connection.execute(text("""
            SELECT t.id, t.code, t.name, t.start_time, t.length_minutes, t.comment,
                   t.role_id, r.name AS role_name
            FROM iiko_schedule_types_cache AS t
            LEFT JOIN iiko_roles_cache AS r ON r.id = t.role_id
            ORDER BY t.name COLLATE NOCASE
        """)).mappings().all()]
    return {
        "enabled": is_enabled(engine),
        "server_url": settings.get(KEY_SERVER_URL, ""),
        "login": settings.get(KEY_LOGIN, ""),
        # Пароль наружу не отдаётся никогда — только факт его наличия.
        "has_password": bool(decrypt_password(settings.get(KEY_PASSWORD))),
        "department_id": settings.get(KEY_DEPARTMENT, ""),
        "auto_sync": settings.get(KEY_AUTO_SYNC) == "1",
        "departments": departments_cache(engine),
        "roles": roles,
        "schedule_types": schedule_types,
        "summary": sync_summary(engine),
        "unmatched": unmatched_employees(engine),
        "mapped_role_ids": mapped_role_ids(engine),
        "team_role_ids": team_role_ids(engine),
        "log": recent_log(engine, 20),
    }


@router.get("/config")
def get_config(_: dict[str, Any] = Depends(require_permission("admin"))) -> dict[str, Any]:
    return config_payload()


@router.post("/config")
async def save_config(request: Request,
                      _: dict[str, Any] = Depends(require_permission_csrf("admin"))
                      ) -> dict[str, Any]:
    payload = _read_json_object(await _json_body(request))
    values: dict[str, str] = {}
    if "server_url" in payload:
        url = str(payload.get("server_url") or "").strip().rstrip("/")
        if url and not re.match(r"^https?://[^\s]+$", url):
            raise HTTPException(status_code=422,
                                detail="Адрес сервера должен начинаться с http:// или https://")
        values[KEY_SERVER_URL] = url
    if "login" in payload:
        values[KEY_LOGIN] = str(payload.get("login") or "").strip()
    if "department_id" in payload:
        values[KEY_DEPARTMENT] = str(payload.get("department_id") or "").strip()
    if "auto_sync" in payload:
        values[KEY_AUTO_SYNC] = "1" if payload.get("auto_sync") else "0"
    if "mapped_role_ids" in payload:
        # Фильтр должностей матрицы: список UUID из кэша `iiko_roles_cache`.
        try:
            save_mapped_role_ids(engine, payload.get("mapped_role_ids"))
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    password = payload.get("password")
    if isinstance(password, str) and password:
        # Пустое поле означает «оставить прежний пароль».
        try:
            values[KEY_PASSWORD] = encrypt_password(password)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        save_settings(engine, values)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return config_payload()



@router.post("/test-connection")
async def test_connection(request: Request,
                          _: dict[str, Any] = Depends(require_permission_csrf("admin"))
                          ) -> dict[str, Any]:
    """Проверяет авторизацию и возвращает список подразделений для выбора."""
    payload = _read_json_object(await _json_body(request))
    settings = read_settings(engine)
    url = str(payload.get("server_url") or settings.get(KEY_SERVER_URL) or "").strip()
    login = str(payload.get("login") or settings.get(KEY_LOGIN) or "").strip()
    password = str(payload.get("password") or "") or decrypt_password(
        settings.get(KEY_PASSWORD))
    try:
        with IikoServerClient(url, login, password) as client:
            departments = client.get_departments()
    except IikoApiError as error:
        log_entry(engine, "dict", "test-connection", "error", str(error))
        raise HTTPException(status_code=502, detail=str(error)) from error
    save_departments_cache(engine, departments)
    log_entry(engine, "dict", "test-connection", "ok", {"departments": len(departments)})
    return {"ok": True, "departments": departments, "config": config_payload()}


@router.post("/sync-dictionaries")
def sync_dictionaries_route(_: dict[str, Any] = Depends(require_permission_csrf("admin"))
                            ) -> dict[str, Any]:
    try:
        result = sync_dictionaries(engine)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except IikoApiError as error:
        log_entry(engine, "dict", "sync", "error", str(error))
        raise HTTPException(status_code=502, detail=str(error)) from error
    return {"ok": True, **result, "config": config_payload()}


# --- матрица сопоставления -------------------------------------------------- #

@router.post("/sync-employees")
def sync_employees_route(_: dict[str, Any] = Depends(require_permission_csrf("admin"))
                         ) -> dict[str, Any]:
    """Точечное обновление должностей сотрудников — кнопка в разделе «Команда».

    Права — как у правки сотрудника (`POST`/`PATCH /api/users`): должность в iiko
    видит и обновляет тот же круг, кто ведёт команду.
    """
    _ensure_enabled()
    try:
        return sync_employees_roles(engine)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except IikoApiError as error:
        log_entry(engine, "dict", "sync-employees", "error", str(error)[:400])
        raise HTTPException(status_code=502, detail=str(error)) from error


@router.get("/mapping")
def get_mapping(_: dict[str, Any] = Depends(require_permission("admin"))) -> dict[str, Any]:
    return mapping_view(engine)


@router.post("/mapping")
async def save_mapping_route(request: Request,
                             _: dict[str, Any] = Depends(require_permission_csrf("admin"))
                             ) -> dict[str, Any]:
    payload = _read_json_object(await _json_body(request))
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise HTTPException(status_code=422, detail="Ожидался список пар сопоставления")
    try:
        view = save_mapping(engine, rows)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, **view}


@router.post("/mapping/auto-suggest")
def auto_suggest_route(_: dict[str, Any] = Depends(require_permission_csrf("admin"))
                       ) -> dict[str, Any]:
    try:
        return auto_suggest_mapping(engine)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error



# --- синхронизация и импорт ------------------------------------------------- #

def _period(payload: dict[str, Any]) -> tuple[date, date]:
    try:
        start = _as_date(payload.get("date_from"))
        end = _as_date(payload.get("date_to"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Некорректные даты периода") from None
    if end < start:
        raise HTTPException(status_code=422, detail="Дата окончания раньше даты начала")
    return start, end


def _day_pairs(start: date, end: date) -> list[tuple[str, str]]:
    """Все пары `(день, точка)` периода: точка нужна для пересчёта соседей."""
    points = [str(point["code"]) for point in work_points.all_points(engine, active_only=True)]
    pairs: list[tuple[str, str]] = []
    day = start
    while day <= end:
        for point in points:
            pairs.append((day.isoformat(), point))
        day += timedelta(days=1)
    return pairs


@router.post("/sync-period")
async def sync_period(request: Request,
                      _: dict[str, Any] = Depends(require_permission_csrf("admin"))
                      ) -> dict[str, Any]:
    """Ручная отправка графика Crew Desk → iiko за период (с предпросмотром)."""
    _ensure_enabled()
    payload = _read_json_object(await _json_body(request))
    start, end = _period(payload)
    if (end - start).days + 1 > MAX_PUSH_DAYS:
        raise HTTPException(status_code=422,
                            detail=f"Слишком длинный период: не более {MAX_PUSH_DAYS} дней")
    dry_run = bool(payload.get("dry_run"))
    try:
        return push_days(engine, _day_pairs(start, end), dry_run=dry_run)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except IikoApiError as error:
        log_entry(engine, "push", "sync", "error", str(error))
        raise HTTPException(status_code=502, detail=str(error)) from error


@router.post("/retry-errors")
async def retry_errors_route(request: Request,
                             _: dict[str, Any] = Depends(require_permission_csrf("admin"))
                             ) -> dict[str, Any]:
    """Повторная отправка смен со статусом `error`/`pending`."""
    _ensure_enabled()
    try:
        payload = _read_json_object(await _json_body(request))
    except HTTPException:
        payload = {}
    try:
        return retry_errors(engine, dry_run=bool(payload.get("dry_run")))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except IikoApiError as error:
        log_entry(engine, "push", "retry", "error", str(error))
        raise HTTPException(status_code=502, detail=str(error)) from error


@router.post("/import-history")
async def import_history(request: Request,
                         _: dict[str, Any] = Depends(require_permission_csrf("admin"))
                         ) -> dict[str, Any]:
    """Импорт истории iiko → Crew Desk (по умолчанию без перезаписи)."""
    _ensure_enabled()
    payload = _read_json_object(await _json_body(request))
    start, end = _period(payload)
    try:
        return import_history_from_iiko(engine, start, end,
                                        dry_run=bool(payload.get("dry_run")),
                                        overwrite=bool(payload.get("overwrite")))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except IikoApiError as error:
        log_entry(engine, "pull", "import", "error", str(error))
        raise HTTPException(status_code=502, detail=str(error)) from error
