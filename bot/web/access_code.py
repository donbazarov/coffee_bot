"""Вход по личному PIN-коду доступа: схема, хэширование, телефон, сброс и защита от подбора.

Штатный вход — идентификатор («Iiko ID / телефон / @telegram_username») +
личный PIN из 4–6 цифр, который сотрудник задаёт сам при первом входе после
активации заявки или после сброса.

**Хранение только в виде солёного хэша.** Код доступа хранится как
`pbkdf2_sha256$<iterations>$<salt_b64>$<digest_b64>` в колонке
`access_code_hash`. Открытый текст (`access_code`) не пишется и не отдаётся
даже администраторам; при старте существующие открытые коды автоматически
переносятся в хэш и затираются.

**Защита от перебора.** Короткий цифровой PIN ограничивается двумя барьерами:
счётчиком неудач в записи сотрудника (`failed_logins` / `locked_until`) и
журналом `web_login_attempts` с лимитом на IP (для входа и регистрации).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from bot.web import access_roles

logger = logging.getLogger("bot.web.access")

MIN_CODE_LENGTH = 4
MAX_CODE_LENGTH = 6
PBKDF2_ITERATIONS = 200_000
PBKDF2_SALT_BYTES = 16
PBKDF2_PREFIX = "pbkdf2_sha256"

MAX_ATTEMPTS = 5  # неудач подряд до блокировки записи сотрудника
LOCK_MINUTES = 15  # первая блокировка
LOCK_MINUTES_HARD = 60  # если неудачи продолжаются
ATTEMPT_WINDOW_MINUTES = 15  # окно для лимита по IP на вход
MAX_IP_ATTEMPTS = 20  # неудач с одного адреса за окно
MAX_REGISTER_IP_ATTEMPTS = 10  # заявок на регистрацию с одного IP за окно
REGISTER_WINDOW_MINUTES = 60

# Формат совпадает с SQLite CURRENT_TIMESTAMP, поэтому сравнение в SQL строковое.
STAMP = "%Y-%m-%d %H:%M:%S"

_PIN_RE = re.compile(rf"^\d{{{MIN_CODE_LENGTH},{MAX_CODE_LENGTH}}}$")
_TG_RE = re.compile(r"^[a-z0-9_]{3,32}$")
_PHONE_CHAR_RE = re.compile(r"^[\d\s()+\-.]+$")


def _stamp(moment: datetime) -> str:
    return moment.strftime(STAMP)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _add_missing_columns(connection: Any, table: str, columns: dict[str, str]) -> None:
    """Докидывает колонки в существующую таблицу (SQLite).

    Тот же приём, что и в `calendar_service._ensure_columns`: база живёт между
    релизами, а `CREATE TABLE IF NOT EXISTS` её уже созданную версию не меняет.
    """
    existing = {row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")}
    for name, ddl in columns.items():
        if name not in existing:
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def initialize_access_schema(engine: Engine) -> None:
    with engine.begin() as connection:
        if engine.dialect.name == "sqlite":
            _add_missing_columns(connection, "users", {
                "access_code": "TEXT",
                "access_code_hash": "TEXT",
                "code_updated_at": "TEXT",
                "phone": "TEXT",
                "registered_at": "TEXT",
                "session_epoch": "INTEGER NOT NULL DEFAULT 0",
                "failed_logins": "INTEGER NOT NULL DEFAULT 0",
                "locked_until": "TEXT",
            })
        connection.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone_unique
            ON users (phone)
            WHERE phone IS NOT NULL AND phone != ''
        """))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS web_login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                login TEXT,
                ip TEXT,
                ok INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """))
        connection.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_web_login_attempts_time
            ON web_login_attempts (created_at)
        """))
        connection.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_web_login_attempts_ip
            ON web_login_attempts (ip, created_at)
        """))
    migrate_plaintext_codes(engine)


def migrate_plaintext_codes(engine: Engine) -> int:
    """Переводит прежние открытые `users.access_code` в солёный PBKDF2-хэш и затирает открытое поле."""
    with engine.begin() as connection:
        rows = connection.execute(text("""
            SELECT id, access_code, access_code_hash
            FROM users
            WHERE access_code IS NOT NULL AND TRIM(access_code) != ''
        """)).mappings().all()
        migrated = 0
        cleared = 0
        for row in rows:
            raw_code = str(row["access_code"] or "").strip()
            existing_hash = str(row["access_code_hash"] or "").strip()
            if not existing_hash and raw_code:
                connection.execute(text("""
                    UPDATE users
                    SET access_code_hash = :hash, access_code = NULL
                    WHERE id = :id
                """), {"hash": hash_code(raw_code), "id": int(row["id"])})
                migrated += 1
            else:
                connection.execute(text("""
                    UPDATE users
                    SET access_code = NULL
                    WHERE id = :id
                """), {"id": int(row["id"])})
                cleared += 1
    if migrated or cleared:
        logger.info(
            "Безопасность входа: перенесено кодов в хэш — %s, очищено открытых полей — %s",
            migrated,
            cleared,
        )
    return migrated


# --- PIN и хэширование ------------------------------------------------------- #


def validate_pin(raw: Any) -> str:
    """Проверяет личный PIN (строго 4–6 цифр)."""
    value = str(raw or "").strip()
    if not _PIN_RE.fullmatch(value):
        raise ValueError(f"Код доступа должен состоять из {MIN_CODE_LENGTH}–{MAX_CODE_LENGTH} цифр")
    return value


def hash_code(code: str) -> str:
    """Возвращает солёный PBKDF2-HMAC-SHA256 хэш PIN-кода."""
    clean = str(code or "").strip()
    if not clean:
        raise ValueError("Код доступа не может быть пустым")
    salt = os.urandom(PBKDF2_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", clean.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii").rstrip("=")
    digest_b64 = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{PBKDF2_PREFIX}${PBKDF2_ITERATIONS}${salt_b64}${digest_b64}"


def _b64_decode(raw: str) -> bytes:
    padded = raw + "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def verify_code_hash(stored_hash: Any, supplied: Any) -> bool:
    """Сверяет введённый код с сохранённым PBKDF2-хэшем (constant-time)."""
    stored = str(stored_hash or "").strip()
    candidate = str(supplied or "").strip()
    if not stored or not candidate:
        return False
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != PBKDF2_PREFIX:
        return False
    try:
        iterations = int(parts[1])
        if iterations < 10_000 or iterations > 2_000_000:
            return False
        salt = _b64_decode(parts[2])
        expected = _b64_decode(parts[3])
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", candidate.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def has_access_code(user: Mapping[str, Any] | None) -> bool:
    if not user:
        return False
    return bool(str(user.get("access_code_hash") or "").strip())


def code_matches(user: Mapping[str, Any], code: Any) -> bool:
    return verify_code_hash(user.get("access_code_hash"), code)


# --- Идентификаторы и поиск -------------------------------------------------- #


def normalize_login(raw: Any) -> str:
    return str(raw or "").strip().lstrip("@")


def normalize_phone(raw: Any) -> str:
    """Нормализует номер телефона в канонический формат `+<цифры>` (РФ и международный)."""
    text_val = str(raw or "").strip()
    if not text_val:
        return ""
    if not _PHONE_CHAR_RE.fullmatch(text_val):
        raise ValueError("Укажите корректный номер телефона")
    digits = re.sub(r"\D", "", text_val)
    if not digits:
        raise ValueError("Укажите корректный номер телефона")
    if text_val.startswith("+"):
        if len(digits) == 11 and digits.startswith("8"):
            return "+7" + digits[1:]
        if 10 <= len(digits) <= 15:
            return "+" + digits
        raise ValueError("Укажите корректный номер телефона")
    if len(digits) == 11 and digits[0] in {"7", "8"}:
        return "+7" + digits[1:]
    if len(digits) == 10 and digits.startswith("9"):
        return "+7" + digits
    if 10 <= len(digits) <= 15:
        return "+" + digits
    raise ValueError("Укажите корректный номер телефона")


def normalize_telegram(raw: Any) -> str | None:
    """Нормализует Telegram username (без `@`, в нижнем регистре) или возвращает None."""
    cleaned = str(raw or "").strip().lstrip("@").lower()
    if not cleaned:
        return None
    if not _TG_RE.fullmatch(cleaned):
        raise ValueError("Telegram username: 3–32 символа (латиница, цифры, _)")
    return cleaned


def is_staff(user: Mapping[str, Any]) -> bool:
    """Активный сотрудник (заявка `guest` — не сотрудник).

    Должность вне справочника доступ не отбирает: права в этом случае нулевые
    (уровень 0), но войти человек может.
    """
    return bool(user.get("is_active")) and user.get("role") != access_roles.PENDING_ROLE


def find_user_by_login(engine: Engine, raw: Any) -> dict[str, Any] | None:
    """Ищет сотрудника по `iiko_id`, нормализованному `phone` или `@telegram_username`."""
    raw_str = str(raw or "").strip()
    if not raw_str:
        return None

    columns = """
        id, name, display_name, role, is_active, iiko_id, phone, telegram_username,
        registered_at, access_code_hash, failed_logins, locked_until, session_epoch
    """
    with engine.connect() as connection:
        # 1. Явный @username
        if raw_str.startswith("@"):
            handle = raw_str.lstrip("@").replace(" ", "").lower()
            if not handle:
                return None
            row = connection.execute(
                text(f"""
                    SELECT {columns} FROM users
                    WHERE lower(replace(replace(telegram_username, '@', ''), ' ', '')) = :value
                """),
                {"value": handle},
            ).mappings().first()
            return dict(row) if row else None

        # 2. Чисто цифры: сначала Iiko ID, затем пробуем как телефон (10–11 цифр)
        if raw_str.isdigit():
            row = connection.execute(
                text(f"SELECT {columns} FROM users WHERE iiko_id = :value"),
                {"value": int(raw_str)},
            ).mappings().first()
            if row:
                return dict(row)
            try:
                phone = normalize_phone(raw_str)
            except ValueError:
                phone = ""
            if phone:
                row = connection.execute(
                    text(f"SELECT {columns} FROM users WHERE phone = :phone"),
                    {"phone": phone},
                ).mappings().first()
                if row:
                    return dict(row)
            return None

        # 3. Строка похожа на телефон (+7..., 8 (999) ...)
        if _PHONE_CHAR_RE.fullmatch(raw_str) and any(ch.isdigit() for ch in raw_str):
            try:
                phone = normalize_phone(raw_str)
            except ValueError:
                phone = ""
            if phone:
                row = connection.execute(
                    text(f"SELECT {columns} FROM users WHERE phone = :phone"),
                    {"phone": phone},
                ).mappings().first()
                if row:
                    return dict(row)
            return None

        # 4. Всё остальное — Telegram username
        handle = raw_str.lstrip("@").replace(" ", "").lower()
        row = connection.execute(
            text(f"""
                SELECT {columns} FROM users
                WHERE lower(replace(replace(telegram_username, '@', ''), ' ', '')) = :value
            """),
            {"value": handle},
        ).mappings().first()
    return dict(row) if row else None


def set_user_pin(engine: Engine, user_id: int, code: str) -> None:
    """Устанавливает личный PIN-код сотрудника в виде PBKDF2-хэша."""
    pin = validate_pin(code)
    hashed = hash_code(pin)
    with engine.begin() as connection:
        connection.execute(
            text("""
                UPDATE users
                SET access_code_hash = :hash,
                    access_code = NULL,
                    code_updated_at = :stamp,
                    failed_logins = 0,
                    locked_until = NULL
                WHERE id = :id
            """),
            {"hash": hashed, "stamp": _stamp(_now()), "id": int(user_id)},
        )


def reset_user_credentials(engine: Engine, user_id: int) -> None:
    """Полный сброс входа сотрудника: очистка кода, завершение сессий и удаление биометрии."""
    uid = int(user_id)
    with engine.begin() as connection:
        connection.execute(
            text("""
                UPDATE users
                SET access_code_hash = NULL,
                    access_code = NULL,
                    code_updated_at = NULL,
                    failed_logins = 0,
                    locked_until = NULL,
                    session_epoch = session_epoch + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
            """),
            {"id": uid},
        )
        has_webauthn_table = connection.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_webauthn_credentials'")
        ).first()
        if has_webauthn_table:
            connection.execute(
                text("DELETE FROM user_webauthn_credentials WHERE user_id = :id"),
                {"id": uid},
            )


# --- Защита от подбора и спама ------------------------------------------------ #


def _recent_ip_failures(engine: Engine, ip: str) -> int:
    if not ip:
        return 0
    since = _stamp(_now() - timedelta(minutes=ATTEMPT_WINDOW_MINUTES))
    with engine.connect() as connection:
        return int(connection.execute(text("""
            SELECT COUNT(*) FROM web_login_attempts
            WHERE ip = :ip AND ok = 0 AND created_at >= :since
        """), {"ip": ip, "since": since}).scalar_one())


def is_register_throttled(engine: Engine, ip: str) -> bool:
    """Ограничивает спам заявками на регистрацию с одного IP."""
    if not ip:
        return False
    since = _stamp(_now() - timedelta(minutes=REGISTER_WINDOW_MINUTES))
    with engine.connect() as connection:
        count = int(connection.execute(text("""
            SELECT COUNT(*) FROM web_login_attempts
            WHERE ip = :ip AND reason = 'register' AND created_at >= :since
        """), {"ip": ip, "since": since}).scalar_one())
    return count >= MAX_REGISTER_IP_ATTEMPTS


def throttle_reason(engine: Engine, user: Mapping[str, Any] | None, ip: str) -> str | None:
    """Возвращает причину блокировки или None, если вход разрешён."""
    if user:
        locked_until = str(user.get("locked_until") or "").strip()
        if locked_until and locked_until > _stamp(_now()):
            return "locked"
    if _recent_ip_failures(engine, ip) >= MAX_IP_ATTEMPTS:
        return "locked"
    return None


def record_attempt(
    engine: Engine,
    user_id: int | None,
    login: str,
    ip: str,
    ok: bool,
    reason: str | None = None,
) -> None:
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO web_login_attempts (user_id, login, ip, ok, reason)
            VALUES (:user_id, :login, :ip, :ok, :reason)
        """), {
            "user_id": user_id,
            "login": login or None,
            "ip": ip or None,
            "ok": 1 if ok else 0,
            "reason": reason,
        })


def register_failure(engine: Engine, user: Mapping[str, Any]) -> None:
    """Считает неудачу и при перерасходе попыток блокирует запись."""
    failed = int(user.get("failed_logins") or 0) + 1
    locked_until = None
    if failed >= MAX_ATTEMPTS:
        minutes = LOCK_MINUTES_HARD if failed >= MAX_ATTEMPTS * 2 else LOCK_MINUTES
        locked_until = _stamp(_now() + timedelta(minutes=minutes))
    with engine.begin() as connection:
        connection.execute(text("""
            UPDATE users SET failed_logins = :failed, locked_until = :locked WHERE id = :id
        """), {"failed": failed, "locked": locked_until, "id": user["id"]})


def register_success(engine: Engine, user_id: int) -> None:
    with engine.begin() as connection:
        connection.execute(text("""
            UPDATE users SET failed_logins = 0, locked_until = NULL WHERE id = :id
        """), {"id": int(user_id)})
