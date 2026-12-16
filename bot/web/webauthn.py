"""WebAuthn / Passkey (Face ID, Touch ID, Windows Hello) без внешних библиотек.

Использует только стандартную библиотеку Python и уже установленную
библиотеку `cryptography` (ES256 P-256 и RS256).

Поток работы:
1. Регистрация (вход на устройство или настройки профиля):
   `begin_registration` → `navigator.credentials.create(...)` → `finish_registration`.
2. Вход (быстрый по discoverable passkey или с привязкой к пользователю):
   `begin_authentication` → `navigator.credentials.get(...)` → `finish_authentication`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from fastapi import Request
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

CHALLENGE_TTL_MINUTES = 5
MAX_CREDENTIAL_ID_LEN = 1024
STAMP = "%Y-%m-%d %H:%M:%S"

ALG_ES256 = -7
ALG_RS256 = -257


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _stamp(moment: datetime) -> str:
    return moment.strftime(STAMP)


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(raw: Any) -> bytes:
    text_val = str(raw or "").strip()
    if not text_val:
        raise ValueError("Пустое base64url-значение")
    padded = text_val + "=" * (-len(text_val) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


# --- Схема БД --------------------------------------------------------------- #


def initialize_schema(engine: Engine) -> None:
    """Создаёт таблицы ключей биометрии и одноразовых challenge."""
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS user_webauthn_credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                credential_id TEXT NOT NULL UNIQUE,
                public_key_pem TEXT NOT NULL,
                alg INTEGER NOT NULL,
                sign_count INTEGER NOT NULL DEFAULT 0,
                device_name TEXT NOT NULL DEFAULT '',
                transports TEXT NOT NULL DEFAULT '',
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_used_at DATETIME
            )
        """))
        connection.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_webauthn_user
            ON user_webauthn_credentials (user_id)
        """))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS webauthn_challenges (
                challenge TEXT PRIMARY KEY,
                purpose TEXT NOT NULL,
                user_id INTEGER,
                rp_id TEXT NOT NULL,
                origin TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """))


# --- Минимальный CBOR-декодер (RFC 8949) ------------------------------------ #


def _read_cbor_uint(ai: int, data: bytes, pos: int) -> tuple[int, int]:
    if ai < 24:
        return ai, pos
    if ai == 24:
        if pos + 1 > len(data):
            raise ValueError("Некорректный CBOR (1 байт)")
        return data[pos], pos + 1
    if ai == 25:
        if pos + 2 > len(data):
            raise ValueError("Некорректный CBOR (2 байта)")
        return int.from_bytes(data[pos:pos + 2], "big"), pos + 2
    if ai == 26:
        if pos + 4 > len(data):
            raise ValueError("Некорректный CBOR (4 байта)")
        return int.from_bytes(data[pos:pos + 4], "big"), pos + 4
    if ai == 27:
        if pos + 8 > len(data):
            raise ValueError("Некорректный CBOR (8 байт)")
        return int.from_bytes(data[pos:pos + 8], "big"), pos + 8
    raise ValueError("Неподдерживаемая длина CBOR")


def _cbor_decode(data: bytes, offset: int = 0) -> tuple[Any, int]:
    if offset >= len(data):
        raise ValueError("Неожиданный конец CBOR")
    ib = data[offset]
    major = ib >> 5
    ai = ib & 0x1F
    pos = offset + 1

    if major == 0:  # unsigned int
        val, pos = _read_cbor_uint(ai, data, pos)
        return val, pos
    if major == 1:  # negative int
        val, pos = _read_cbor_uint(ai, data, pos)
        return -1 - val, pos
    if major == 2:  # byte string
        if ai == 31:
            chunks: list[bytes] = []
            while pos < len(data) and data[pos] != 0xFF:
                part, pos = _cbor_decode(data, pos)
                chunks.append(bytes(part))
            return b"".join(chunks), pos + 1
        length, pos = _read_cbor_uint(ai, data, pos)
        if pos + length > len(data):
            raise ValueError("Неполная строка байт CBOR")
        return data[pos:pos + length], pos + length
    if major == 3:  # text string
        if ai == 31:
            parts: list[str] = []
            while pos < len(data) and data[pos] != 0xFF:
                part, pos = _cbor_decode(data, pos)
                parts.append(str(part))
            return "".join(parts), pos + 1
        length, pos = _read_cbor_uint(ai, data, pos)
        if pos + length > len(data):
            raise ValueError("Неполная текстовая строка CBOR")
        return data[pos:pos + length].decode("utf-8"), pos + length
    if major == 4:  # array
        arr: list[Any] = []
        if ai == 31:
            while pos < len(data) and data[pos] != 0xFF:
                item, pos = _cbor_decode(data, pos)
                arr.append(item)
            return arr, pos + 1
        length, pos = _read_cbor_uint(ai, data, pos)
        for _ in range(length):
            item, pos = _cbor_decode(data, pos)
            arr.append(item)
        return arr, pos
    if major == 5:  # map
        mapping: dict[Any, Any] = {}
        if ai == 31:
            while pos < len(data) and data[pos] != 0xFF:
                key, pos = _cbor_decode(data, pos)
                value, pos = _cbor_decode(data, pos)
                mapping[key] = value
            return mapping, pos + 1
        length, pos = _read_cbor_uint(ai, data, pos)
        for _ in range(length):
            key, pos = _cbor_decode(data, pos)
            value, pos = _cbor_decode(data, pos)
            mapping[key] = value
        return mapping, pos
    if major == 6:  # semantic tag
        _, pos = _read_cbor_uint(ai, data, pos)
        return _cbor_decode(data, pos)
    if major == 7:  # simple / float
        if ai == 20:
            return False, pos
        if ai == 21:
            return True, pos
        if ai in (22, 23):
            return None, pos
        if ai == 24:
            return data[pos], pos + 1
        if ai == 25:
            return None, pos + 2
        if ai == 26:
            return struct.unpack(">f", data[pos:pos + 4])[0], pos + 4
        if ai == 27:
            return struct.unpack(">d", data[pos:pos + 8])[0], pos + 8
    raise ValueError(f"Неподдерживаемый тип CBOR: major={major}, ai={ai}")


def _cose_to_pem(cose: dict[Any, Any]) -> tuple[str, int]:
    """Преобразует COSE-ключ (ES256 или RS256) в SPKI PEM."""
    if not isinstance(cose, dict):
        raise ValueError("Некорректный формат COSE-ключа")
    kty = cose.get(1)
    alg = cose.get(3)
    if kty == 2 and alg == ALG_ES256:
        crv = cose.get(-1)
        x = cose.get(-2)
        y = cose.get(-3)
        if crv != 1 or not isinstance(x, (bytes, bytearray)) or not isinstance(y, (bytes, bytearray)):
            raise ValueError("Некорректные параметры кривой P-256")
        pub = ec.EllipticCurvePublicNumbers(
            int.from_bytes(x, "big"),
            int.from_bytes(y, "big"),
            ec.SECP256R1(),
        ).public_key()
        pem = pub.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        return pem, ALG_ES256
    if kty == 3 and alg == ALG_RS256:
        n = cose.get(-1)
        e = cose.get(-2)
        if not isinstance(n, (bytes, bytearray)) or not isinstance(e, (bytes, bytearray)):
            raise ValueError("Некорректные параметры ключа RSA")
        pub_rsa = rsa.RSAPublicNumbers(
            int.from_bytes(e, "big"),
            int.from_bytes(n, "big"),
        ).public_key()
        pem = pub_rsa.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        return pem, ALG_RS256
    raise ValueError("Поддерживаются только ключи ES256 (P-256) и RS256")


# --- RP / Origin и названия устройств -------------------------------------- #


def _extract_host(netloc: str) -> str:
    host = netloc.strip()
    if host.startswith("["):
        end = host.find("]")
        if end != -1:
            return host[1:end].lower()
    return host.split(":", 1)[0].lower()


def resolve_rp(request: Request, rp_name: str = "Crew Desk") -> tuple[str, str, str]:
    """Определяет `(rp_id, origin, rp_name)` с учётом reverse-proxy и ENV-оверрайдов."""
    env_rp_id = os.getenv("WEBAUTHN_RP_ID", "").strip()
    env_origin = os.getenv("WEBAUTHN_ORIGIN", "").strip().rstrip("/")

    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip().lower()
    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
        or "localhost"
    ).split(",")[0].strip()

    origin = env_origin or f"{proto}://{host}"
    req_origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if not env_origin and req_origin:
        parsed = urlparse(req_origin)
        if parsed.scheme in {"https", "http"} and _extract_host(parsed.netloc) == _extract_host(host):
            origin = req_origin

    rp_id = env_rp_id or _extract_host(urlparse(origin).netloc or host)
    return rp_id, origin, (rp_name or "Crew Desk").strip()


def infer_device_name(user_agent: str) -> str:
    ua = str(user_agent or "").lower()
    if "iphone" in ua:
        return "iPhone · Face ID / Touch ID"
    if "ipad" in ua:
        return "iPad · Face ID / Touch ID"
    if "macintosh" in ua or "mac os" in ua:
        return "Mac · Touch ID"
    if "android" in ua:
        return "Android · биометрия"
    if "windows" in ua:
        return "Windows Hello"
    return "Устройство"


# --- Одноразовые challenge -------------------------------------------------- #


def _create_challenge(
    engine: Engine,
    purpose: str,
    rp_id: str,
    origin: str,
    user_id: int | None = None,
) -> str:
    challenge = b64url_encode(secrets.token_bytes(32))
    now_stamp = _stamp(_now())
    expires_at = _stamp(_now() + timedelta(minutes=CHALLENGE_TTL_MINUTES))
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM webauthn_challenges WHERE expires_at <= :now"),
            {"now": now_stamp},
        )
        connection.execute(text("""
            INSERT INTO webauthn_challenges (challenge, purpose, user_id, rp_id, origin, expires_at)
            VALUES (:challenge, :purpose, :user_id, :rp_id, :origin, :expires_at)
        """), {
            "challenge": challenge,
            "purpose": purpose,
            "user_id": int(user_id) if user_id is not None else None,
            "rp_id": rp_id,
            "origin": origin,
            "expires_at": expires_at,
        })
    return challenge


def _consume_challenge(engine: Engine, challenge: str, purpose: str) -> dict[str, Any]:
    with engine.begin() as connection:
        row = connection.execute(text("""
            SELECT challenge, purpose, user_id, rp_id, origin, expires_at
            FROM webauthn_challenges
            WHERE challenge = :challenge AND purpose = :purpose
        """), {"challenge": challenge, "purpose": purpose}).mappings().first()
        if not row:
            raise ValueError("Сессия подтверждения истекла — попробуйте снова")
        connection.execute(
            text("DELETE FROM webauthn_challenges WHERE challenge = :challenge"),
            {"challenge": challenge},
        )
    if str(row["expires_at"]) <= _stamp(_now()):
        raise ValueError("Время подтверждения истекло — попробуйте снова")
    return dict(row)


# --- Регистрация биометрии -------------------------------------------------- #


def begin_registration(
    engine: Engine,
    request: Request,
    user: Mapping[str, Any],
    rp_name: str = "Crew Desk",
) -> dict[str, Any]:
    rp_id, origin, resolved_name = resolve_rp(request, rp_name)
    user_id = int(user["id"])
    challenge = _create_challenge(engine, "register", rp_id, origin, user_id=user_id)

    with engine.connect() as connection:
        existing_ids = connection.execute(
            text("SELECT credential_id FROM user_webauthn_credentials WHERE user_id = :id"),
            {"id": user_id},
        ).scalars().all()

    account_label = str(
        user.get("phone")
        or user.get("iiko_id")
        or user.get("telegram_username")
        or f"staff-{user_id}"
    )
    display_name = str(user.get("display_name") or user.get("name") or "Сотрудник")

    return {
        "challenge": challenge,
        "rp": {"name": resolved_name, "id": rp_id},
        "user": {
            "id": b64url_encode(user_id.to_bytes(8, "big")),
            "name": account_label,
            "displayName": display_name,
        },
        "pubKeyCredParams": [
            {"type": "public-key", "alg": ALG_ES256},
            {"type": "public-key", "alg": ALG_RS256},
        ],
        "timeout": 60000,
        "attestation": "none",
        "authenticatorSelection": {
            "authenticatorAttachment": "platform",
            "residentKey": "preferred",
            "userVerification": "required",
        },
        "excludeCredentials": [
            {"type": "public-key", "id": str(cid)} for cid in existing_ids
        ],
    }


def _parse_client_data(client_data_b64: Any, expected_type: str) -> tuple[dict[str, Any], bytes]:
    raw_bytes = b64url_decode(client_data_b64)
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Некорректные clientDataJSON") from error
    if not isinstance(parsed, dict) or parsed.get("type") != expected_type:
        raise ValueError("Неверный тип WebAuthn-операции")
    return parsed, raw_bytes


def finish_registration(
    engine: Engine,
    user: Mapping[str, Any],
    payload: Mapping[str, Any],
    user_agent: str = "",
) -> dict[str, Any]:
    response = payload.get("response") if isinstance(payload, Mapping) else None
    if not isinstance(response, Mapping):
        raise ValueError("Отсутствует ответ аутентификатора")

    client_data, _ = _parse_client_data(response.get("clientDataJSON"), "webauthn.create")
    challenge = str(client_data.get("challenge") or "")
    ch_row = _consume_challenge(engine, challenge, "register")

    user_id = int(user["id"])
    if ch_row.get("user_id") != user_id:
        raise ValueError("Сессия биометрии принадлежит другому аккаунту")
    if str(client_data.get("origin") or "").rstrip("/") != str(ch_row["origin"]).rstrip("/"):
        raise ValueError("Несоответствие origin при регистрации биометрии")

    att_bytes = b64url_decode(response.get("attestationObject"))
    att_obj, _ = _cbor_decode(att_bytes)
    if not isinstance(att_obj, dict) or not isinstance(att_obj.get("authData"), (bytes, bytearray)):
        raise ValueError("Некорректный attestationObject")
    auth_data = bytes(att_obj["authData"])
    if len(auth_data) < 55:
        raise ValueError("Слишком короткие authData")

    rp_hash = auth_data[:32]
    expected_rp_hash = hashlib.sha256(str(ch_row["rp_id"]).encode("utf-8")).digest()
    if not hmac.compare_digest(rp_hash, expected_rp_hash):
        raise ValueError("Несоответствие RP ID при регистрации биометрии")

    flags = auth_data[32]
    if not (flags & 0x01):  # UP
        raise ValueError("Не подтверждено присутствие пользователя")
    if not (flags & 0x04):  # UV
        raise ValueError("Требуется проверка биометрией или PIN устройства")
    if not (flags & 0x40):  # AT
        raise ValueError("Отсутствуют данные ключа аутентификатора")

    sign_count = int.from_bytes(auth_data[33:37], "big")
    cred_id_len = int.from_bytes(auth_data[53:55], "big")
    if cred_id_len <= 0 or cred_id_len > MAX_CREDENTIAL_ID_LEN or 55 + cred_id_len >= len(auth_data):
        raise ValueError("Некорректная длина credentialId")
    cred_id_bytes = auth_data[55:55 + cred_id_len]
    cred_id_b64 = b64url_encode(cred_id_bytes)

    cose_map, _ = _cbor_decode(auth_data[55 + cred_id_len:])
    public_key_pem, alg = _cose_to_pem(cose_map)

    device_name = str(payload.get("device_name") or "").strip()[:80] or infer_device_name(user_agent)
    transports_raw = response.get("transports") or payload.get("transports") or []
    transports = ",".join(str(item).strip() for item in transports_raw if str(item).strip())[:120]

    with engine.begin() as connection:
        try:
            res = connection.execute(text("""
                INSERT INTO user_webauthn_credentials
                    (user_id, credential_id, public_key_pem, alg, sign_count, device_name, transports)
                VALUES (:user_id, :credential_id, :public_key_pem, :alg, :sign_count, :device_name, :transports)
            """), {
                "user_id": user_id,
                "credential_id": cred_id_b64,
                "public_key_pem": public_key_pem,
                "alg": alg,
                "sign_count": sign_count,
                "device_name": device_name,
                "transports": transports,
            })
        except IntegrityError as error:
            raise ValueError("Это устройство уже привязано") from error
        cred_row_id = int(res.lastrowid)

    return {
        "id": cred_row_id,
        "device_name": device_name,
        "alg": alg,
    }


# --- Аутентификация --------------------------------------------------------- #


def begin_authentication(
    engine: Engine,
    request: Request,
    user_id: int | None = None,
) -> dict[str, Any]:
    rp_id, origin, _ = resolve_rp(request)
    allow_credentials: list[dict[str, Any]] = []
    if user_id is not None:
        with engine.connect() as connection:
            rows = connection.execute(text("""
                SELECT credential_id, transports
                FROM user_webauthn_credentials
                WHERE user_id = :user_id
            """), {"user_id": int(user_id)}).mappings().all()
        if not rows:
            raise LookupError("Для этого аккаунта биометрия не подключена")
        for row in rows:
            entry: dict[str, Any] = {"type": "public-key", "id": str(row["credential_id"])}
            transports = [t for t in str(row["transports"] or "").split(",") if t]
            if transports:
                entry["transports"] = transports
            allow_credentials.append(entry)

    challenge = _create_challenge(engine, "login", rp_id, origin, user_id=user_id)
    options: dict[str, Any] = {
        "challenge": challenge,
        "rpId": rp_id,
        "timeout": 60000,
        "userVerification": "required",
    }
    if allow_credentials:
        options["allowCredentials"] = allow_credentials
    return options


def _verify_signature(public_key_pem: str, alg: int, signature: bytes, data: bytes) -> None:
    pub = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
    if alg == ALG_ES256 and isinstance(pub, ec.EllipticCurvePublicKey):
        pub.verify(signature, data, ec.ECDSA(hashes.SHA256()))
        return
    if alg == ALG_RS256 and isinstance(pub, rsa.RSAPublicKey):
        pub.verify(signature, data, padding.PKCS1v15(), hashes.SHA256())
        return
    raise ValueError("Несовместимый алгоритм ключа биометрии")


def finish_authentication(engine: Engine, payload: Mapping[str, Any]) -> int:
    response = payload.get("response") if isinstance(payload, Mapping) else None
    if not isinstance(response, Mapping):
        raise ValueError("Отсутствует ответ аутентификатора")

    cred_id = str(payload.get("id") or payload.get("rawId") or "").strip()
    if not cred_id:
        raise ValueError("Не передан идентификатор ключа")

    client_data, client_data_bytes = _parse_client_data(response.get("clientDataJSON"), "webauthn.get")
    challenge = str(client_data.get("challenge") or "")
    ch_row = _consume_challenge(engine, challenge, "login")

    if str(client_data.get("origin") or "").rstrip("/") != str(ch_row["origin"]).rstrip("/"):
        raise ValueError("Несоответствие origin при входе")

    with engine.connect() as connection:
        cred = connection.execute(text("""
            SELECT id, user_id, public_key_pem, alg, sign_count
            FROM user_webauthn_credentials
            WHERE credential_id = :cid
        """), {"cid": cred_id}).mappings().first()
    if not cred:
        raise ValueError("Ключ биометрии не найден — возможно, доступ был сброшен")

    if ch_row.get("user_id") is not None and int(ch_row["user_id"]) != int(cred["user_id"]):
        raise ValueError("Ключ не принадлежит выбранному аккаунту")

    auth_data = b64url_decode(response.get("authenticatorData"))
    if len(auth_data) < 37:
        raise ValueError("Некорректные данные аутентификатора")

    rp_hash = auth_data[:32]
    expected_rp_hash = hashlib.sha256(str(ch_row["rp_id"]).encode("utf-8")).digest()
    if not hmac.compare_digest(rp_hash, expected_rp_hash):
        raise ValueError("Несоответствие RP ID при входе")

    flags = auth_data[32]
    if not (flags & 0x01):
        raise ValueError("Не подтверждено присутствие пользователя")
    if not (flags & 0x04):
        raise ValueError("Не подтверждена проверка биометрией")

    new_count = int.from_bytes(auth_data[33:37], "big")
    stored_count = int(cred["sign_count"] or 0)
    if stored_count > 0 and new_count > 0 and new_count <= stored_count:
        raise ValueError("Обнаружен повтор или клон ключа биометрии")

    signature = b64url_decode(response.get("signature"))
    signed_data = auth_data + hashlib.sha256(client_data_bytes).digest()
    try:
        _verify_signature(str(cred["public_key_pem"]), int(cred["alg"]), signature, signed_data)
    except InvalidSignature as error:
        raise ValueError("Неверная подпись биометрии") from error

    with engine.begin() as connection:
        connection.execute(text("""
            UPDATE user_webauthn_credentials
            SET sign_count = :count, last_used_at = CURRENT_TIMESTAMP
            WHERE id = :id
        """), {"count": max(stored_count, new_count), "id": int(cred["id"])})

    return int(cred["user_id"])


# --- Управление ключами пользователя --------------------------------------- #


def list_credentials(engine: Engine, user_id: int) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT id, device_name, alg, created_at, last_used_at
            FROM user_webauthn_credentials
            WHERE user_id = :user_id
            ORDER BY id DESC
        """), {"user_id": int(user_id)}).mappings().all()
    return [
        {
            "id": int(row["id"]),
            "device_name": row["device_name"] or "Устройство",
            "alg": int(row["alg"]),
            "created_at": str(row["created_at"] or ""),
            "last_used_at": str(row["last_used_at"] or ""),
        }
        for row in rows
    ]


def delete_credential(engine: Engine, user_id: int, cred_id: int) -> bool:
    with engine.begin() as connection:
        res = connection.execute(text("""
            DELETE FROM user_webauthn_credentials
            WHERE id = :id AND user_id = :user_id
        """), {"id": int(cred_id), "user_id": int(user_id)})
    return int(res.rowcount or 0) > 0


def delete_all_credentials(engine: Engine, user_id: int) -> int:
    with engine.begin() as connection:
        res = connection.execute(
            text("DELETE FROM user_webauthn_credentials WHERE user_id = :user_id"),
            {"user_id": int(user_id)},
        )
    return int(res.rowcount or 0)


def credentials_count_map(connection: Any) -> dict[int, int]:
    """Словарь `user_id -> число привязанных биометрий` для списка «Команда»."""
    rows = connection.execute(text("""
        SELECT user_id, COUNT(*) AS cnt
        FROM user_webauthn_credentials
        GROUP BY user_id
    """)).mappings().all()
    return {int(row["user_id"]): int(row["cnt"] or 0) for row in rows}
