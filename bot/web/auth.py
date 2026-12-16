import base64
import hashlib
import hmac
import os
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from bot.config import BotConfig
from bot.database.models import engine
from bot.web import access_roles

COOKIE_NAME = "coffee_session"
# Устройства «помнят» вход: полгода со скользящим продлением (см. `home()`).
# Телефон баристы не должен просить вход каждую неделю.
SESSION_MAX_AGE = 60 * 60 * 24 * 180
# Продлеваем, когда прошла половина срока — активное устройство не выходит никогда.
SESSION_RENEW_AFTER = SESSION_MAX_AGE // 2
LOGIN_MAX_AGE = 60 * 5
CALENDAR_TOKEN_MAX_AGE = 60 * 60 * 24 * 365 * 5
PENDING_REG_COOKIE = "coffee_reg_pending"
SETUP_TOKEN_MAX_AGE = 60 * 15
PENDING_COOKIE_MAX_AGE = 60 * 60 * 24 * 14


def _bot_token() -> str | None:
    return os.getenv("TELEGRAM_BOT_TOKEN") or BotConfig.token


def _session_key() -> bytes | None:
    secret = os.getenv("WEB_SESSION_SECRET") or _bot_token()
    return hashlib.sha256(secret.encode("utf-8")).digest() if secret else None


def verify_telegram_login(data: dict[str, Any]) -> bool:
    token = _bot_token()
    if not token or not isinstance(data.get("hash"), str):
        return False

    auth_date = data.get("auth_date")
    telegram_id = data.get("id")
    try:
        timestamp = int(auth_date)
        int(telegram_id)
    except (TypeError, ValueError):
        return False

    now = int(time.time())
    if timestamp > now + 30 or now - timestamp > LOGIN_MAX_AGE:
        return False

    fields = {
        str(key): str(value)
        for key, value in data.items()
        if key != "hash" and isinstance(value, (str, int, float))
    }
    check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret_key = hashlib.sha256(token.encode("utf-8")).digest()
    expected_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_hash, data["hash"])


def register_or_find_telegram_user(telegram_data: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    telegram_id = int(telegram_data["id"])
    username = str(telegram_data.get("username") or "").strip().lstrip("@").lower()
    profile_name = " ".join(
        part.strip()
        for part in (str(telegram_data.get("first_name") or ""), str(telegram_data.get("last_name") or ""))
        if part.strip()
    ) or f"Telegram user {telegram_id}"

    try:
        with engine.begin() as connection:
            telegram_user = connection.execute(
                text("SELECT id, name, role, telegram_username, telegram_id, is_active FROM users WHERE telegram_id = :telegram_id"),
                {"telegram_id": telegram_id},
            ).mappings().first()

            username_user = None
            if username:
                username_user = connection.execute(
                    text("""
                        SELECT id, name, role, telegram_username, telegram_id, is_active
                        FROM users
                        WHERE lower(replace(telegram_username, '@', '')) = :username
                    """),
                    {"username": username},
                ).mappings().first()

            if username_user is not None:
                if username_user["telegram_id"] is not None and int(username_user["telegram_id"]) != telegram_id:
                    return None, "conflict"
                if telegram_user is not None and telegram_user["id"] != username_user["id"]:
                    return None, "conflict"
                user = username_user
                if user["telegram_id"] is None:
                    connection.execute(
                        text("UPDATE users SET telegram_id = :telegram_id WHERE id = :user_id AND telegram_id IS NULL"),
                        {"telegram_id": telegram_id, "user_id": user["id"]},
                    )
            elif telegram_user is not None:
                user = telegram_user
                if username and (user["telegram_username"] or "").strip().lstrip("@").lower() != username:
                    connection.execute(
                        text("UPDATE users SET telegram_username = :username WHERE id = :user_id"),
                        {"username": username, "user_id": user["id"]},
                    )
            else:
                connection.execute(
                    text("""
                        INSERT INTO users (name, telegram_username, telegram_id, role, is_active)
                        VALUES (:name, :username, :telegram_id, :pending_role, 0)
                    """),
                    {"name": profile_name, "username": username or None, "telegram_id": telegram_id,
                     "pending_role": access_roles.PENDING_ROLE},
                )
                return None, "pending"

            if user["role"] == access_roles.PENDING_ROLE:
                return None, "pending"
            # Вход зависит только от активности записи: должность вне справочника
            # даёт уровень 0 (права fail-closed), но не отбирает доступ к сайту —
            # иначе нерабочий справочник превращается в «уволить всех».
            if not user["is_active"]:
                return None, "disabled"
            return {"id": user["id"], "name": user["name"], "role": user["role"]}, "approved"
    except IntegrityError:
        return None, "conflict"


def create_session(user_id: int, epoch: int = 0, csrf_token: str | None = None) -> tuple[str, str]:
    """Подписанная сессия. `epoch` сверяется с `users.session_epoch`.

    `csrf_token` можно передать готовым: при скользящем продлении страница уже
    отрисована со старым токеном, и подмена сломала бы все POST-запросы с неё.
    """
    key = _session_key()
    if key is None:
        raise RuntimeError("Не задан WEB_SESSION_SECRET — нечем подписывать сессии")

    token = csrf_token or base64.urlsafe_b64encode(os.urandom(24)).decode("ascii").rstrip("=")
    payload = f"{user_id}.{int(time.time()) + SESSION_MAX_AGE}.{int(epoch)}.{token}"
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    signature = hmac.new(key, encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}", token


def read_session(cookie_value: str | None) -> dict[str, Any] | None:
    key = _session_key()
    if not cookie_value or key is None:
        return None

    try:
        encoded, supplied_signature = cookie_value.rsplit(".", 1)
        expected_signature = hmac.new(key, encoded.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_signature, supplied_signature):
            return None
        padded = encoded + "=" * (-len(encoded) % 4)
        parts = base64.urlsafe_b64decode(padded).decode("utf-8").split(".")
        # 4 части — формат с session_epoch; 3 части — куки, выданные до его
        # появления. Старые не выбрасываем: устройства должны остаться в системе.
        if len(parts) == 4:
            user_id, expires_at, epoch, csrf_token = parts
        elif len(parts) == 3:
            user_id, expires_at, csrf_token = parts
            epoch = "0"
        else:
            return None
        expires = int(expires_at)
        if expires < int(time.time()):
            return None
        return {
            "user_id": int(user_id),
            "csrf_token": csrf_token,
            "epoch": int(epoch),
            "expires_at": expires,
        }
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def _scoped_token(user_id: int, scope: str) -> str:
    """Подписанная ссылка на фид. `scope` разделяет пространства токенов
    (смены и анонсы), чтобы ссылка одного фида не открывала другой."""
    key = _session_key()
    if key is None:
        raise RuntimeError("Не задан WEB_SESSION_SECRET — нечем подписывать ссылки")
    payload = f"{user_id}.{int(time.time()) + CALENDAR_TOKEN_MAX_AGE}.{os.urandom(16).hex()}"
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    signature = hmac.new(key, f"{scope}:{encoded}".encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def _read_scoped_token(token: str, scope: str) -> int | None:
    key = _session_key()
    if key is None:
        return None
    try:
        encoded, supplied_signature = token.rsplit(".", 1)
        expected_signature = hmac.new(key, f"{scope}:{encoded}".encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_signature, supplied_signature):
            return None
        padded = encoded + "=" * (-len(encoded) % 4)
        user_id, expires_at, _ = base64.urlsafe_b64decode(padded).decode("utf-8").split(".", 2)
        if int(expires_at) < int(time.time()):
            return None
        return int(user_id)
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def create_calendar_token(user_id: int) -> str:
    return _scoped_token(user_id, "calendar")


def read_calendar_token(token: str) -> int | None:
    return _read_scoped_token(token, "calendar")


def create_announcements_token(user_id: int) -> str:
    """Ссылка на фид анонсов — отдельная от фида смен."""
    return _scoped_token(user_id, "announcements")


def read_announcements_token(token: str) -> int | None:
    return _read_scoped_token(token, "announcements")


# --- Единый фид (смены + анонсы + задачи) --------------------------------- #
# Токен содержит «эпоху сброса» (reset_ts): ссылку можно отозвать из личного
# кабинета, подняв `users.calendar_reset_at` — старые ссылки перестают работать.

def create_user_feed_token(user_id: int, reset_ts: int = 0) -> str:
    """Подписанная ссылка на единый календарь пользователя."""
    key = _session_key()
    if key is None:
        raise RuntimeError("Не задан WEB_SESSION_SECRET — нечем подписывать ссылки")
    payload = (
        f"{user_id}.{int(time.time()) + CALENDAR_TOKEN_MAX_AGE}.{reset_ts}.{os.urandom(16).hex()}"
    )
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    signature = hmac.new(key, f"feed:{encoded}".encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def read_user_feed_token(token: str) -> int | None:
    """Разбирает ссылку единого фида с учётом эпохи сброса.

    `reset_ts` зашит в токен при выдаче; после нажатия «Сбросить ссылку» база
    получает новый timestamp, и все ссылки, выданные раньше, перестают читаться.
    """
    key = _session_key()
    if key is None:
        return None
    try:
        encoded, supplied_signature = token.rsplit(".", 1)
        expected_signature = hmac.new(key, f"feed:{encoded}".encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_signature, supplied_signature):
            return None
        padded = encoded + "=" * (-len(encoded) % 4)
        user_id, expires_at, reset_ts, _ = base64.urlsafe_b64decode(padded).decode("utf-8").split(".", 3)
        if int(expires_at) < int(time.time()):
            return None
        return int(user_id) if _feed_reset_ok(int(user_id), int(reset_ts)) else None
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def _feed_reset_ok(user_id: int, reset_ts: int) -> bool:
    """Токен жив, пока его эпоха не устарела относительно `calendar_reset_at`."""
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT calendar_reset_at FROM users WHERE id = :user_id"),
            {"user_id": user_id},
        ).mappings().first()
    if row is None:
        return True  # удалённый пользователь — просто пустой календарь
    if not row["calendar_reset_at"]:
        return True
    try:
        db_reset = int(float(row["calendar_reset_at"]))
    except (TypeError, ValueError):
        return True
    return reset_ts >= db_reset


# --- Токены первичной настройки PIN и cookie ожидания заявки --------------- #


def create_setup_token(user_id: int, epoch: int = 0) -> str:
    """Короткоживущий HMAC-токен (15 мин) для первичной установки PIN после активации."""
    key = _session_key()
    if key is None:
        raise RuntimeError("Не задан WEB_SESSION_SECRET — нечем подписывать токен")
    payload = f"{int(user_id)}.{int(time.time()) + SETUP_TOKEN_MAX_AGE}.{int(epoch)}.{os.urandom(12).hex()}"
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    signature = hmac.new(key, f"pin_setup:{encoded}".encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def read_setup_token(token: str | None) -> tuple[int, int] | None:
    """Разбирает токен установки PIN и возвращает `(user_id, epoch)` или None."""
    key = _session_key()
    if not token or key is None:
        return None
    try:
        encoded, supplied_signature = str(token).rsplit(".", 1)
        expected_signature = hmac.new(key, f"pin_setup:{encoded}".encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_signature, supplied_signature):
            return None
        padded = encoded + "=" * (-len(encoded) % 4)
        user_id, expires_at, epoch, _ = base64.urlsafe_b64decode(padded).decode("utf-8").split(".", 3)
        if int(expires_at) < int(time.time()):
            return None
        return int(user_id), int(epoch)
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def create_pending_cookie(user_id: int) -> str:
    """Подписанная cookie ожидания рассмотрения заявки (14 дней)."""
    key = _session_key()
    if key is None:
        raise RuntimeError("Не задан WEB_SESSION_SECRET — нечем подписывать cookie")
    payload = f"{int(user_id)}.{int(time.time()) + PENDING_COOKIE_MAX_AGE}.{os.urandom(12).hex()}"
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    signature = hmac.new(key, f"pending_reg:{encoded}".encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def read_pending_cookie(cookie_value: str | None) -> int | None:
    """Читает cookie ожидания заявки и возвращает `user_id` или None."""
    key = _session_key()
    if not cookie_value or key is None:
        return None
    try:
        encoded, supplied_signature = str(cookie_value).rsplit(".", 1)
        expected_signature = hmac.new(key, f"pending_reg:{encoded}".encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_signature, supplied_signature):
            return None
        padded = encoded + "=" * (-len(encoded) % 4)
        user_id, expires_at, _ = base64.urlsafe_b64decode(padded).decode("utf-8").split(".", 2)
        if int(expires_at) < int(time.time()):
            return None
        return int(user_id)
    except (ValueError, TypeError, UnicodeDecodeError):
        return None