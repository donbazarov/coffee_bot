"""Самопроверка переработанной авторизации: саморегистрация, личный PIN, права 3+ и WebAuthn.

Запуск:
    .\\venv\\Scripts\\python.exe -m pytest tests/test_auth_flow.py -q
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import bot.config  # noqa: E402

_TMP_DIR = Path(tempfile.mkdtemp(prefix="coffee-auth-test-"))
_DB_PATH = _TMP_DIR / "test.db"

if "sqlite" not in bot.config.BotConfig.database_url or bot.config.BotConfig.database_url == "sqlite:///coffee_quality.db":
    bot.config.BotConfig.database_url = "sqlite:///" + str(_DB_PATH).replace("\\", "/")
bot.config.BotConfig.telegram_outbound_enabled = False
os.environ["WEB_SESSION_SECRET"] = "selftest-auth-secret"
os.environ["WEB_COOKIE_SECURE"] = "0"
os.environ["ENCRYPTION_KEY"] = "St0wfNZ6vgoX8WjYyK9PXRRq4Gk6xZazmG85Z4EbyUw="
os.environ["ISDAYOFF_ENABLED"] = "0"

import pytest  # noqa: E402
from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from bot.database.models import engine  # noqa: E402
from bot.web import access_code, access_roles, auth, webauthn  # noqa: E402
from bot.web.app import app  # noqa: E402


def _cleanup() -> None:
    engine.dispose()
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup)


# --- Минимальный CBOR-энкодер для честных WebAuthn-тестов ----------------- #


def _cbor_uint(major: int, value: int) -> bytes:
    prefix = major << 5
    if value < 24:
        return bytes([prefix | value])
    if value < 256:
        return bytes([prefix | 24, value])
    if value < 65536:
        return bytes([prefix | 25]) + value.to_bytes(2, "big")
    return bytes([prefix | 26]) + value.to_bytes(4, "big")


def _cbor_encode(obj: Any) -> bytes:
    if isinstance(obj, bool):
        return b"\xf5" if obj else b"\xf4"
    if obj is None:
        return b"\xf6"
    if isinstance(obj, int):
        if obj >= 0:
            return _cbor_uint(0, obj)
        return _cbor_uint(1, -1 - obj)
    if isinstance(obj, (bytes, bytearray)):
        raw = bytes(obj)
        return _cbor_uint(2, len(raw)) + raw
    if isinstance(obj, str):
        raw = obj.encode("utf-8")
        return _cbor_uint(3, len(raw)) + raw
    if isinstance(obj, list):
        return _cbor_uint(4, len(obj)) + b"".join(_cbor_encode(item) for item in obj)
    if isinstance(obj, dict):
        return _cbor_uint(5, len(obj)) + b"".join(
            _cbor_encode(k) + _cbor_encode(v) for k, v in obj.items()
        )
    raise TypeError(f"Unsupported CBOR type: {type(obj)}")


def _auth_as(client: TestClient, user_id: int) -> str:
    with engine.connect() as conn:
        epoch = int(conn.execute(text("SELECT session_epoch FROM users WHERE id = :id"), {"id": user_id}).scalar_one())
    cookie, csrf = auth.create_session(user_id, epoch=epoch)
    client.cookies.set(auth.COOKIE_NAME, cookie)
    return csrf


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as tc:
        yield tc


@pytest.fixture(scope="module")
def seeded(client: TestClient) -> dict[str, int]:
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT OR REPLACE INTO role_access_config
                (role_key, title, access_level, description, is_active, sort_order)
            VALUES
                ('barista', 'Бариста', 0, '', 1, 10),
                ('senior', 'Старший бариста', 2, '', 1, 15),
                ('mentor', 'Наставник', 3, '', 1, 20),
                ('admin', 'Управляющий', 4, '', 1, 30)
        """))

        def _upsert_user(name: str, iiko_id: int, phone: str, tg: str, role: str) -> int:
            existing = conn.execute(
                text("SELECT id FROM users WHERE iiko_id = :iiko"), {"iiko": iiko_id}
            ).scalar_one_or_none()
            if existing:
                uid = int(existing)
                conn.execute(text("""
                    UPDATE users
                    SET name = :name, phone = :phone, telegram_username = :tg,
                        role = :role, is_active = 1, access_code = NULL, access_code_hash = NULL,
                        failed_logins = 0, locked_until = NULL, session_epoch = 0
                    WHERE id = :id
                """), {"id": uid, "name": name, "phone": phone, "tg": tg, "role": role})
            else:
                res = conn.execute(text("""
                    INSERT INTO users (name, display_name, iiko_id, phone, telegram_username, avatar_rev, role, is_active, session_epoch)
                    VALUES (:name, :name, :iiko, :phone, :tg, 0, :role, 1, 0)
                """), {"name": name, "iiko": iiko_id, "phone": phone, "tg": tg, "role": role})
                uid = int(res.lastrowid)
            conn.execute(text("DELETE FROM user_roles WHERE user_id = :id"), {"id": uid})
            conn.execute(text("INSERT INTO user_roles (user_id, role_key) VALUES (:id, :role)"), {"id": uid, "role": role})
            return uid

        uid_barista = _upsert_user("Тест Бариста", 9101, "+79991119101", "auth_barista", "barista")
        uid_senior = _upsert_user("Тест Старший", 9102, "+79991119102", "auth_senior", "senior")
        uid_mentor = _upsert_user("Тест Наставник", 9103, "+79991119103", "auth_mentor", "mentor")
        uid_admin = _upsert_user("Тест Админ", 9104, "+79991119104", "auth_admin", "admin")

    access_roles.refresh(engine)
    return {
        "barista": uid_barista,
        "senior": uid_senior,
        "mentor": uid_mentor,
        "admin": uid_admin,
    }


def test_plaintext_migration_and_pin_validation(seeded: dict[str, int]) -> None:
    with engine.begin() as conn:
        res = conn.execute(text("""
            INSERT INTO users (name, iiko_id, avatar_rev, role, is_active, access_code)
            VALUES ('Легаси Юзер', 9199, 0, 'barista', 1, '4821')
        """))
        legacy_id = int(res.lastrowid)
        conn.execute(text("INSERT INTO user_roles (user_id, role_key) VALUES (:id, 'barista')"), {"id": legacy_id})

    migrated = access_code.migrate_plaintext_codes(engine)
    assert migrated >= 1

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT access_code, access_code_hash FROM users WHERE id = :id"),
            {"id": legacy_id},
        ).mappings().first()
    assert row["access_code"] is None
    assert str(row["access_code_hash"]).startswith("pbkdf2_sha256$")
    assert access_code.verify_code_hash(row["access_code_hash"], "4821")
    assert not access_code.verify_code_hash(row["access_code_hash"], "0000")

    assert access_code.normalize_phone("8 (999) 123-45-67") == "+79991234567"
    assert access_code.normalize_phone("9991234567") == "+79991234567"
    assert access_code.normalize_phone("+7 999 123-45-67") == "+79991234567"
    assert access_code.validate_pin("1234") == "1234"
    assert access_code.validate_pin("123456") == "123456"
    for bad in ("123", "1234567", "abcd", ""):
        with pytest.raises(ValueError):
            access_code.validate_pin(bad)


def test_self_registration_notifications_and_level3_activation(client: TestClient, seeded: dict[str, int]) -> None:
    client.cookies.clear()

    # Некорректный телефон отклоняется
    bad = client.post("/api/auth/register", json={"name": "Новый Сотрудник", "phone": "abc"})
    assert bad.status_code == 422

    # Успешная заявка (iiko и tg опциональны, здесь переданы только обязательные + tg)
    reg = client.post("/api/auth/register", json={
        "name": "Алина Новичок",
        "phone": "8 (916) 555-12-34",
        "telegram_username": "@Alina_New",
    })
    assert reg.status_code == 200, reg.text
    assert reg.json()["status"] == "pending"
    assert auth.PENDING_REG_COOKIE in reg.cookies

    # Статус по cookie показывает pending
    st = client.get("/api/auth/pending-status")
    assert st.status_code == 200
    assert st.json()["status"] == "pending"

    # Повторная заявка с тем же телефоном не плодит дубль
    dup = client.post("/api/auth/register", json={"name": "Алина Новичок", "phone": "+79165551234"})
    assert dup.status_code == 200
    assert dup.json()["already_exists"] is True

    # Поиск по телефону в identify возвращает pending
    ident = client.post("/api/auth/identify", json={"login": "+7 916 555-12-34"})
    assert ident.status_code == 200
    assert ident.json()["status"] == "pending"

    # Проверяем, кто получил уведомление: уровни 3 и 4 — да, уровни 0 и 2 — нет
    # (notify_async работает в фоновом потоке, подождём немного при необходимости)
    import time
    for _ in range(20):
        with engine.connect() as conn:
            notified = set(conn.execute(text("""
                SELECT user_id FROM notifications WHERE event_type = 'registration_request'
            """)).scalars().all())
        if seeded["mentor"] in notified and seeded["admin"] in notified:
            break
        time.sleep(0.05)

    assert seeded["mentor"] in notified
    assert seeded["admin"] in notified
    assert seeded["barista"] not in notified
    assert seeded["senior"] not in notified

    # Уровень 2 не имеет доступа к /api/users
    _auth_as(client, seeded["senior"])
    assert client.get("/api/users").status_code == 403

    # Уровень 3 (mentor) видит заявки и сотрудников, но НЕ видит открытых кодов и НЕ управляет уровнем 4
    mentor_csrf = _auth_as(client, seeded["mentor"])
    users_resp = client.get("/api/users")
    assert users_resp.status_code == 200
    users = users_resp.json()
    for item in users:
        assert "access_code" not in item
    pending_item = next(u for u in users if u["phone"] == "+79165551234")
    assert pending_item["access_pending"] is True
    assert pending_item["can_manage"] is True
    admin_item = next(u for u in users if u["id"] == seeded["admin"])
    assert admin_item["can_manage"] is False

    # Уровень 3 не видит «Расчёт часов» и не может менять роли уровня 4
    assert client.get("/api/team/workload-stats?year=2026&month=12").status_code == 403
    assert client.get(f"/api/users/{seeded['barista']}/workload").status_code == 403

    # Уровень 3 НЕ может активировать заявку на уровень 4
    forbidden_role = client.patch(
        f"/api/users/{pending_item['id']}",
        headers={"X-CSRF-Token": mentor_csrf},
        json={"roles": ["admin"], "is_active": True},
    )
    assert forbidden_role.status_code == 403

    # Уровень 3 НЕ может трогать пользователя уровня 4
    forbidden_target = client.patch(
        f"/api/users/{seeded['admin']}",
        headers={"X-CSRF-Token": mentor_csrf},
        json={"reset_code": True},
    )
    assert forbidden_target.status_code == 403

    # Уровень 3 активирует заявку на уровень 0 (barista) и дописывает iiko_id
    approve = client.patch(
        f"/api/users/{pending_item['id']}",
        headers={"X-CSRF-Token": mentor_csrf},
        json={"roles": ["barista"], "iiko_id": 9150, "is_active": True},
    )
    assert approve.status_code == 200, approve.text

    # Уведомление по заявке автоматически помечено прочитанным у всех получателей
    with engine.connect() as conn:
        unread = conn.execute(text("""
            SELECT COUNT(*) FROM notifications
            WHERE entity_type = 'registration_request' AND entity_id = :eid AND is_read = 0
        """), {"eid": pending_item["id"]}).scalar_one()
    assert int(unread) == 0


def test_pending_rejection_delete(client: TestClient, seeded: dict[str, int]) -> None:
    client.cookies.clear()
    reg = client.post("/api/auth/register", json={"name": "Спам Заявка", "phone": "+79165550000"})
    assert reg.status_code == 200
    pending_cookie = reg.cookies.get(auth.PENDING_REG_COOKIE)

    mentor_csrf = _auth_as(client, seeded["mentor"])
    users = client.get("/api/users").json()
    spam = next(u for u in users if u["phone"] == "+79165550000")

    # Активного сотрудника удалять нельзя
    assert client.delete(
        f"/api/users/{seeded['barista']}",
        headers={"X-CSRF-Token": mentor_csrf},
    ).status_code == 409

    # Заявку уровень 3 может отклонить
    del_resp = client.delete(
        f"/api/users/{spam['id']}",
        headers={"X-CSRF-Token": mentor_csrf},
    )
    assert del_resp.status_code == 200

    # Проверка cookie отклонённого пользователя даёт rejected
    client.cookies.clear()
    client.cookies.set(auth.PENDING_REG_COOKIE, pending_cookie)
    st = client.get("/api/auth/pending-status")
    assert st.status_code == 200
    assert st.json()["status"] == "rejected"


def test_first_pin_setup_login_and_profile_change(client: TestClient, seeded: dict[str, int]) -> None:
    client.cookies.clear()

    # Активированная Алина (iiko 9150, phone +79165551234, tg alina_new) ещё не задала PIN
    for login_variant in ("9150", "+7 916 555-12-34", "89165551234", "@alina_new"):
        ident = client.post("/api/auth/identify", json={"login": login_variant})
        assert ident.status_code == 200, login_variant
        assert ident.json()["status"] == "setup_code", login_variant
        setup_token = ident.json()["setup_token"]

    # Несовпадающий повтор кода отклоняется
    mismatch = client.post("/api/auth/setup-code", json={
        "setup_token": setup_token,
        "code": "14785",
        "code_confirm": "14786",
    })
    assert mismatch.status_code == 422

    # Успешная установка 5-значного PIN → сразу выдаётся сессия и CSRF
    setup_ok = client.post("/api/auth/setup-code", json={
        "setup_token": setup_token,
        "code": "14785",
        "code_confirm": "14785",
    })
    assert setup_ok.status_code == 200, setup_ok.text
    assert auth.COOKIE_NAME in setup_ok.cookies
    csrf = setup_ok.json()["csrf_token"]

    # Повторный вызов setup-code тем же токеном запрещён
    again = client.post("/api/auth/setup-code", json={
        "setup_token": setup_token,
        "code": "9999",
        "code_confirm": "9999",
    })
    assert again.status_code == 409

    # Самостоятельная смена PIN в профиле: неверный текущий код → 403
    bad_change = client.post(
        "/api/profile/code",
        headers={"X-CSRF-Token": csrf},
        json={"current_code": "0000", "new_code": "654321", "new_code_confirm": "654321"},
    )
    assert bad_change.status_code == 403

    # Верный текущий код → 200, и код в ответе не возвращается
    good_change = client.post(
        "/api/profile/code",
        headers={"X-CSRF-Token": csrf},
        json={"current_code": "14785", "new_code": "654321", "new_code_confirm": "654321"},
    )
    assert good_change.status_code == 200
    assert "code" not in good_change.json()

    # Выход и вход по новому 6-значному PIN через телефон
    client.cookies.clear()
    ident2 = client.post("/api/auth/identify", json={"login": "+79165551234"})
    assert ident2.status_code == 200
    assert ident2.json()["status"] == "enter_code"

    bad_login = client.post("/api/auth/login", json={"login": "+79165551234", "code": "14785"})
    assert bad_login.status_code == 401

    good_login = client.post("/api/auth/login", json={"login": "89165551234", "code": "654321"})
    assert good_login.status_code == 200, good_login.text
    assert auth.COOKIE_NAME in good_login.cookies


def test_webauthn_register_login_and_admin_reset(client: TestClient, seeded: dict[str, int]) -> None:
    # Авторизуем Алину по API
    client.cookies.clear()
    login_resp = client.post("/api/auth/login", json={"login": "9150", "code": "654321"})
    assert login_resp.status_code == 200
    csrf = login_resp.json()["csrf_token"]
    saved_session_cookie = login_resp.cookies.get(auth.COOKIE_NAME)

    # 1. Получаем опции регистрации WebAuthn
    reg_opts_resp = client.post("/api/auth/webauthn/register/options", headers={"X-CSRF-Token": csrf})
    assert reg_opts_resp.status_code == 200
    opts = reg_opts_resp.json()["options"]
    rp_id = opts["rp"]["id"]
    assert rp_id == "testserver"

    # 2. Генерируем реальный ключ EC P-256 и собираем attestationObject
    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    cose_key = _cbor_encode({
        1: 2,
        3: -7,
        -1: 1,
        -2: nums.x.to_bytes(32, "big"),
        -3: nums.y.to_bytes(32, "big"),
    })
    cred_id_raw = secrets.token_bytes(24)
    cred_id_b64 = webauthn.b64url_encode(cred_id_raw)
    rp_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    reg_auth_data = (
        rp_hash
        + bytes([0x45])  # UP | UV | AT
        + (1).to_bytes(4, "big")
        + (b"\x00" * 16)
        + len(cred_id_raw).to_bytes(2, "big")
        + cred_id_raw
        + cose_key
    )
    att_obj = _cbor_encode({"fmt": "none", "attStmt": {}, "authData": reg_auth_data})
    client_data_reg = json.dumps({
        "type": "webauthn.create",
        "challenge": opts["challenge"],
        "origin": f"http://{rp_id}",
    }).encode("utf-8")

    reg_verify = client.post(
        "/api/auth/webauthn/register/verify",
        headers={"X-CSRF-Token": csrf, "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)"},
        json={
            "id": cred_id_b64,
            "rawId": cred_id_b64,
            "type": "public-key",
            "response": {
                "clientDataJSON": webauthn.b64url_encode(client_data_reg),
                "attestationObject": webauthn.b64url_encode(att_obj),
                "transports": ["internal"],
            },
        },
    )
    assert reg_verify.status_code == 200, reg_verify.text
    assert "iPhone" in reg_verify.json()["credential"]["device_name"]

    creds = client.get("/api/auth/webauthn/credentials").json()["credentials"]
    assert len(creds) == 1

    # 3. Выходим и заходим по биометрии (discoverable passkey без ввода логина)
    client.cookies.clear()
    login_opts_resp = client.post("/api/auth/webauthn/login/options", json={})
    assert login_opts_resp.status_code == 200
    l_opts = login_opts_resp.json()["options"]
    client_data_login = json.dumps({
        "type": "webauthn.get",
        "challenge": l_opts["challenge"],
        "origin": f"http://{rp_id}",
    }).encode("utf-8")
    login_auth_data = rp_hash + bytes([0x05]) + (2).to_bytes(4, "big")
    sig = priv.sign(login_auth_data + hashlib.sha256(client_data_login).digest(), ec.ECDSA(hashes.SHA256()))

    login_verify = client.post("/api/auth/webauthn/login/verify", json={
        "id": cred_id_b64,
        "rawId": cred_id_b64,
        "type": "public-key",
        "response": {
            "clientDataJSON": webauthn.b64url_encode(client_data_login),
            "authenticatorData": webauthn.b64url_encode(login_auth_data),
            "signature": webauthn.b64url_encode(sig),
        },
    })
    assert login_verify.status_code == 200, login_verify.text
    assert auth.COOKIE_NAME in login_verify.cookies

    # 4. Проверяем защиту от replay (устаревший sign_count = 2)
    client.cookies.clear()
    login_opts2 = client.post("/api/auth/webauthn/login/options", json={"login": "9150"})
    assert login_opts2.status_code == 200
    assert login_opts2.json()["options"]["allowCredentials"][0]["id"] == cred_id_b64
    client_data_replay = json.dumps({
        "type": "webauthn.get",
        "challenge": login_opts2.json()["options"]["challenge"],
        "origin": f"http://{rp_id}",
    }).encode("utf-8")
    replay_sig = priv.sign(login_auth_data + hashlib.sha256(client_data_replay).digest(), ec.ECDSA(hashes.SHA256()))
    replay_resp = client.post("/api/auth/webauthn/login/verify", json={
        "id": cred_id_b64,
        "rawId": cred_id_b64,
        "type": "public-key",
        "response": {
            "clientDataJSON": webauthn.b64url_encode(client_data_replay),
            "authenticatorData": webauthn.b64url_encode(login_auth_data),
            "signature": webauthn.b64url_encode(replay_sig),
        },
    })
    assert replay_resp.status_code == 401

    # 5. Наставник (уровень 3) сбрасывает код Алины:
    #    очищается хэш, растущий session_epoch выкидывает старую сессию, удаляется биометрия
    mentor_csrf = _auth_as(client, seeded["mentor"])
    alina = next(u for u in client.get("/api/users").json() if u["iiko_id"] == 9150)
    assert alina["biometrics_count"] == 1
    assert alina["has_access_code"] is True

    reset_resp = client.patch(
        f"/api/users/{alina['id']}",
        headers={"X-CSRF-Token": mentor_csrf},
        json={"reset_code": True},
    )
    assert reset_resp.status_code == 200
    assert reset_resp.json() == {"ok": True, "code_reset": True}

    # Старая cookie Алины больше не пускает
    client.cookies.clear()
    client.cookies.set(auth.COOKIE_NAME, saved_session_cookie)
    assert client.get("/api/preferences").status_code == 401

    # Биометрия удалена, и identify снова предлагает задать новый PIN
    client.cookies.clear()
    assert client.post("/api/auth/webauthn/login/options", json={"login": "9150"}).status_code == 404
    ident_after = client.post("/api/auth/identify", json={"login": "9150"})
    assert ident_after.status_code == 200
    assert ident_after.json()["status"] == "setup_code"


def test_html_views_for_anon_level3_and_level4(client: TestClient, seeded: dict[str, int]) -> None:
    # 1. Экран входа (аноним)
    client.cookies.clear()
    anon_html = client.get("/").text
    for marker in (
        'src="/static/auth.js',
        'id="auth-flow"',
        'id="auth-step-identify"',
        'id="auth-step-code"',
        'id="auth-step-setup-code"',
        'id="auth-step-biometrics"',
        'id="auth-step-register"',
        'id="auth-step-pending"',
    ):
        assert marker in anon_html, f"Отсутствует маркер входа: {marker}"

    # 2. Уровень 3: видит модуль Команда, заявки и кабинет без открытого кода, без Расчёта часов
    _auth_as(client, seeded["mentor"])
    l3_html = client.get("/").text
    for marker in (
        'id="team-view"',
        'id="pending-users-section"',
        'id="user-dialog"',
        'id="profile-pin-form"',
        'id="biometrics-list"',
        'data-badge-module="team"',
    ):
        assert marker in l3_html, f"Отсутствует маркер уровня 3: {marker}"
    assert 'id="team-workload-panel"' not in l3_html
    assert 'id="role-dialog"' not in l3_html
    assert 'id="access-code-value"' not in l3_html

    # 3. Уровень 4: видит и Расчёт часов, и роли
    _auth_as(client, seeded["admin"])
    l4_html = client.get("/").text
    assert 'id="team-workload-panel"' in l4_html
    assert 'id="role-dialog"' in l4_html
    assert 'id="sync-iiko-employees-button"' in l4_html


def test_manual_create_user_bruteforce_lock_and_notification_settings(client: TestClient, seeded: dict[str, int]) -> None:
    # 1. Фильтрация настроек уведомлений по правам: уровень 0 не видит registration_request, уровень 3 видит
    _auth_as(client, seeded["barista"])
    barista_events = {
        ev["code"]
        for mod in client.get("/api/notifications/settings").json()["modules"]
        for ev in mod["events"]
    }
    assert "registration_request" not in barista_events

    mentor_csrf = _auth_as(client, seeded["mentor"])
    mentor_events = {
        ev["code"]
        for mod in client.get("/api/notifications/settings").json()["modules"]
        for ev in mod["events"]
    }
    assert "registration_request" in mentor_events

    # 2. Уровень 3 может создать сотрудника уровня 0, но не уровня 4
    forbidden_create = client.post(
        "/api/users",
        headers={"X-CSRF-Token": mentor_csrf},
        json={"name": "Запретный Админ", "phone": "+79990009999", "roles": ["admin"]},
    )
    assert forbidden_create.status_code == 403

    ok_create = client.post(
        "/api/users",
        headers={"X-CSRF-Token": mentor_csrf},
        json={"name": "Ручной Сотрудник", "phone": "+79990009988", "iiko_id": 9188, "roles": ["barista"]},
    )
    assert ok_create.status_code == 200, ok_create.text
    created_id = ok_create.json()["id"]
    created_row = next(u for u in client.get("/api/users").json() if u["id"] == created_id)
    assert created_row["has_access_code"] is False

    # Первый identify предлагает придумать PIN; задаём его
    client.cookies.clear()
    ident = client.post("/api/auth/identify", json={"login": "+79990009988"})
    assert ident.status_code == 200
    assert ident.json()["status"] == "setup_code"
    setup_ok = client.post("/api/auth/setup-code", json={
        "setup_token": ident.json()["setup_token"],
        "code": "2468",
        "code_confirm": "2468",
    })
    assert setup_ok.status_code == 200

    # 3. Блокировка после 5 неверных попыток PIN
    client.cookies.clear()
    for _ in range(access_code.MAX_ATTEMPTS):
        bad_try = client.post("/api/auth/login", json={"login": "9188", "code": "0000"})
        assert bad_try.status_code == 401

    locked_try = client.post("/api/auth/login", json={"login": "9188", "code": "2468"})
    assert locked_try.status_code == 429

    locked_ident = client.post("/api/auth/identify", json={"login": "9188"})
    assert locked_ident.status_code == 200
    assert locked_ident.json()["status"] == "locked"
