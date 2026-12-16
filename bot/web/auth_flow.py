"""API-маршруты саморегистрации, пошагового входа, личных PIN-кодов и биометрии (WebAuthn)."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from bot.database.models import engine
from bot.web import access_code, access_roles, auth, notifications, webauthn, work_points
from bot.web.deps import require_csrf, require_user

router = APIRouter(tags=["auth"])


def _cookie_secure() -> bool:
    return os.getenv("WEB_COOKIE_SECURE", "0") == "1"


def _set_session_cookie(response: Response, cookie_value: str) -> None:
    response.set_cookie(
        auth.COOKIE_NAME,
        cookie_value,
        max_age=auth.SESSION_MAX_AGE,
        httponly=True,
        secure=_cookie_secure(),
        samesite="strict",
        path="/",
    )


def _set_pending_cookie(response: Response, user_id: int) -> None:
    response.set_cookie(
        auth.PENDING_REG_COOKIE,
        auth.create_pending_cookie(user_id),
        max_age=auth.PENDING_COOKIE_MAX_AGE,
        httponly=True,
        secure=_cookie_secure(),
        samesite="lax",
        path="/",
    )


def _clear_pending_cookie(response: Response) -> None:
    response.delete_cookie(auth.PENDING_REG_COOKIE, path="/")


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for") or ""
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


async def _read_json_object(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Некорректный JSON") from error
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Ожидался JSON-объект")
    return payload


def _has_biometrics(user_id: int) -> bool:
    with engine.connect() as connection:
        count = connection.execute(
            text("SELECT COUNT(*) FROM user_webauthn_credentials WHERE user_id = :id"),
            {"id": int(user_id)},
        ).scalar_one()
    return int(count or 0) > 0


def _load_user_by_id(user_id: int) -> dict[str, Any] | None:
    with engine.connect() as connection:
        row = connection.execute(text("""
            SELECT id, name, display_name, role, is_active, iiko_id, phone,
                   telegram_username, access_code_hash, failed_logins,
                   locked_until, session_epoch
            FROM users
            WHERE id = :id
        """), {"id": int(user_id)}).mappings().first()
    return dict(row) if row else None


# --- Публичные роуты входа и регистрации ------------------------------------ #


@router.post("/api/auth/identify")
async def auth_identify(request: Request) -> dict[str, Any]:
    """Шаг 1 входа: определяет состояние аккаунта по Iiko ID, телефону или @telegram."""
    payload = await _read_json_object(request)
    raw_login = str(payload.get("login") or "").strip()
    if not raw_login:
        raise HTTPException(status_code=422, detail="Введите Iiko ID, телефон или @telegram")

    client_ip = _client_ip(request)
    if access_code.throttle_reason(engine, None, client_ip):
        raise HTTPException(status_code=429, detail="Слишком много попыток. Попробуйте позже.")

    user = access_code.find_user_by_login(engine, raw_login)
    if user is None:
        return {"status": "not_found"}

    if user["role"] == access_roles.PENDING_ROLE:
        return {
            "status": "pending",
            "display_name": user.get("display_name") or user.get("name") or "",
        }

    if not user["is_active"]:
        return {"status": "disabled"}

    if access_code.throttle_reason(engine, user, client_ip):
        return {"status": "locked"}

    display_name = str(user.get("display_name") or user.get("name") or "")
    if not access_code.has_access_code(user):
        setup_token = auth.create_setup_token(int(user["id"]), int(user.get("session_epoch") or 0))
        return {
            "status": "setup_code",
            "setup_token": setup_token,
            "display_name": display_name,
        }

    return {
        "status": "enter_code",
        "display_name": display_name,
        "has_biometrics": _has_biometrics(int(user["id"])),
    }


@router.post("/api/auth/register")
async def auth_register(request: Request) -> JSONResponse:
    """Самостоятельная регистрация сотрудника — создаёт заявку на рассмотрение."""
    payload = await _read_json_object(request)
    client_ip = _client_ip(request)
    if access_code.is_register_throttled(engine, client_ip):
        raise HTTPException(status_code=429, detail="Слишком много заявок. Попробуйте позже.")

    name = str(payload.get("name") or "").strip()
    if len(name) < 2 or len(name) > 100:
        raise HTTPException(status_code=422, detail="Укажите имя и фамилию (от 2 до 100 символов)")

    try:
        phone = access_code.normalize_phone(payload.get("phone"))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if not phone:
        raise HTTPException(status_code=422, detail="Укажите контактный телефон")

    raw_iiko = payload.get("iiko_id")
    iiko_id: int | None = None
    if raw_iiko not in (None, ""):
        try:
            iiko_id = int(str(raw_iiko).strip())
            if iiko_id <= 0:
                raise ValueError("Iiko ID должен быть положительным")
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail="Iiko ID должен быть положительным числом") from error

    try:
        telegram_username = access_code.normalize_telegram(payload.get("telegram_username"))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    with engine.begin() as connection:
        existing_phone = connection.execute(
            text("SELECT id, name, role, is_active FROM users WHERE phone = :phone"),
            {"phone": phone},
        ).mappings().first()
        if existing_phone:
            if existing_phone["role"] == access_roles.PENDING_ROLE:
                resp = JSONResponse({
                    "ok": True,
                    "status": "pending",
                    "already_exists": True,
                    "name": str(existing_phone["name"] or name),
                })
                _set_pending_cookie(resp, int(existing_phone["id"]))
                return resp
            raise HTTPException(status_code=409, detail="Сотрудник с таким телефоном уже зарегистрирован — войдите по нему")

        if iiko_id is not None:
            existing_iiko = connection.execute(
                text("SELECT id FROM users WHERE iiko_id = :iiko_id"),
                {"iiko_id": iiko_id},
            ).first()
            if existing_iiko:
                raise HTTPException(status_code=409, detail="Указанный номер iiko уже занят")

        if telegram_username is not None:
            existing_tg = connection.execute(
                text("SELECT id FROM users WHERE lower(replace(telegram_username, '@', '')) = :tg"),
                {"tg": telegram_username},
            ).first()
            if existing_tg:
                raise HTTPException(status_code=409, detail="Указанный Telegram аккаунт уже используется")

        try:
            res = connection.execute(text("""
                INSERT INTO users (name, phone, iiko_id, telegram_username, avatar_rev, role, is_active, registered_at)
                VALUES (:name, :phone, :iiko_id, :telegram_username, 0, :pending_role, 0, CURRENT_TIMESTAMP)
            """), {
                "name": name,
                "phone": phone,
                "iiko_id": iiko_id,
                "telegram_username": telegram_username,
                "pending_role": access_roles.PENDING_ROLE,
            })
        except IntegrityError as error:
            raise HTTPException(status_code=409, detail="Аккаунт с такими данными уже существует") from error

        new_user_id = int(res.lastrowid)

    access_code.record_attempt(engine, new_user_id, phone, client_ip, True, "register")

    recipients = access_roles.user_ids_with_permission(engine, "team_access")
    if recipients:
        details = [phone]
        if iiko_id is not None:
            details.append(f"iiko {iiko_id}")
        if telegram_username:
            details.append(f"@{telegram_username}")
        notifications.notify_async(
            engine,
            recipients,
            "registration_request",
            title=f"Новая заявка: {name}",
            body=" · ".join(details),
            target_url="/?view=team",
            entity_type="registration_request",
            entity_id=new_user_id,
        )

    response = JSONResponse({
        "ok": True,
        "status": "pending",
        "name": name,
    })
    _set_pending_cookie(response, new_user_id)
    return response


@router.get("/api/auth/pending-status")
def auth_pending_status(request: Request) -> JSONResponse:
    """Проверяет статус заявки по signed cookie, чтобы показать одобрение без ввода логина."""
    user_id = auth.read_pending_cookie(request.cookies.get(auth.PENDING_REG_COOKIE))
    if not user_id:
        return JSONResponse({"status": "none"})

    user = _load_user_by_id(user_id)
    if user is None:
        resp = JSONResponse({"status": "rejected"})
        _clear_pending_cookie(resp)
        return resp

    if user["role"] == access_roles.PENDING_ROLE:
        return JSONResponse({
            "status": "pending",
            "name": str(user.get("display_name") or user.get("name") or ""),
        })

    if not user["is_active"]:
        resp = JSONResponse({"status": "disabled"})
        _clear_pending_cookie(resp)
        return resp

    if not access_code.has_access_code(user):
        setup_token = auth.create_setup_token(int(user["id"]), int(user.get("session_epoch") or 0))
        return JSONResponse({
            "status": "setup_code",
            "setup_token": setup_token,
            "display_name": str(user.get("display_name") or user.get("name") or ""),
        })

    resp = JSONResponse({"status": "ready"})
    _clear_pending_cookie(resp)
    return resp


@router.post("/api/auth/pending-clear")
def auth_pending_clear() -> JSONResponse:
    resp = JSONResponse({"ok": True})
    _clear_pending_cookie(resp)
    return resp


@router.post("/api/auth/setup-code")
async def auth_setup_code(request: Request) -> JSONResponse:
    """Первичная установка личного PIN-кода после одобрения заявки или сброса."""
    payload = await _read_json_object(request)
    client_ip = _client_ip(request)
    if access_code.throttle_reason(engine, None, client_ip):
        raise HTTPException(status_code=429, detail="Слишком много попыток. Попробуйте позже.")

    parsed = auth.read_setup_token(str(payload.get("setup_token") or ""))
    if not parsed:
        raise HTTPException(status_code=401, detail="Сессия настройки кода истекла — введите логин заново")
    user_id, token_epoch = parsed

    user = _load_user_by_id(user_id)
    if not user or not access_code.is_staff(user):
        raise HTTPException(status_code=403, detail="Учётная запись не активна")
    if int(user.get("session_epoch") or 0) != token_epoch:
        raise HTTPException(status_code=401, detail="Токен устарел — войдите заново")
    if access_code.has_access_code(user):
        raise HTTPException(status_code=409, detail="Код доступа уже установлен — войдите по нему")

    try:
        new_code = access_code.validate_pin(payload.get("code"))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    confirm = str(payload.get("code_confirm") or "").strip()
    if new_code != confirm:
        raise HTTPException(status_code=422, detail="Коды доступа не совпадают")

    access_code.set_user_pin(engine, user_id, new_code)
    access_code.record_attempt(engine, user_id, str(user.get("phone") or user.get("iiko_id") or ""), client_ip, True, "setup_pin")

    cookie_value, csrf_token = auth.create_session(user_id, int(user.get("session_epoch") or 0))
    response = JSONResponse({
        "ok": True,
        "csrf_token": csrf_token,
        "display_name": str(user.get("display_name") or user.get("name") or ""),
    })
    _set_session_cookie(response, cookie_value)
    _clear_pending_cookie(response)
    return response


@router.post("/api/auth/login")
async def auth_login_api(request: Request) -> JSONResponse:
    """Вход по логину (Iiko ID / телефон / @telegram) и личному PIN-коду."""
    payload = await _read_json_object(request)
    raw_login = str(payload.get("login") or "").strip()
    raw_code = str(payload.get("code") or "").strip()
    client_ip = _client_ip(request)
    known_login = access_code.normalize_login(raw_login)

    if not raw_login or not raw_code:
        raise HTTPException(status_code=422, detail="Введите логин и код доступа")

    user = access_code.find_user_by_login(engine, raw_login)
    if user is None:
        if access_code.throttle_reason(engine, None, client_ip):
            raise HTTPException(status_code=429, detail="Слишком много попыток. Попробуйте позже.")
        access_code.record_attempt(engine, None, known_login, client_ip, False, "unknown")
        raise HTTPException(status_code=401, detail="Неверный логин или код доступа")

    if access_code.throttle_reason(engine, user, client_ip):
        access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, False, "locked")
        raise HTTPException(status_code=429, detail="Слишком много неверных попыток. Попробуйте позже или попросите сбросить код.")

    if user["role"] == access_roles.PENDING_ROLE:
        access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, False, "pending")
        raise HTTPException(status_code=403, detail="Ваша заявка ещё на рассмотрении")

    if not user["is_active"]:
        access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, False, "inactive")
        raise HTTPException(status_code=403, detail="Доступ к аккаунту отключён")

    if not access_code.has_access_code(user):
        setup_token = auth.create_setup_token(int(user["id"]), int(user.get("session_epoch") or 0))
        return JSONResponse(
            {
                "detail": "Задайте личный код доступа",
                "status": "setup_code",
                "setup_token": setup_token,
                "display_name": str(user.get("display_name") or user.get("name") or ""),
            },
            status_code=409,
        )

    if not access_code.code_matches(user, raw_code):
        access_code.register_failure(engine, user)
        access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, False, "code")
        raise HTTPException(status_code=401, detail="Неверный код доступа")

    user_id = int(user["id"])
    access_code.register_success(engine, user_id)
    access_code.record_attempt(engine, user_id, known_login, client_ip, True, None)
    cookie_value, csrf_token = auth.create_session(user_id, int(user.get("session_epoch") or 0))
    response = JSONResponse({
        "ok": True,
        "csrf_token": csrf_token,
        "has_biometrics": _has_biometrics(user_id),
    })
    _set_session_cookie(response, cookie_value)
    _clear_pending_cookie(response)
    return response


# --- WebAuthn / Face ID вход (публичный) ------------------------------------ #


@router.post("/api/auth/webauthn/login/options")
async def webauthn_login_options(request: Request) -> dict[str, Any]:
    client_ip = _client_ip(request)
    if access_code.throttle_reason(engine, None, client_ip):
        raise HTTPException(status_code=429, detail="Слишком много попыток. Попробуйте позже.")

    try:
        raw_body = await request.body()
        payload = await request.json() if raw_body else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    raw_login = str(payload.get("login") or "").strip()
    user_id: int | None = None
    if raw_login:
        user = access_code.find_user_by_login(engine, raw_login)
        if not user or not access_code.is_staff(user):
            raise HTTPException(status_code=404, detail="Активный сотрудник не найден")
        if access_code.throttle_reason(engine, user, client_ip):
            raise HTTPException(status_code=429, detail="Аккаунт временно заблокирован")
        user_id = int(user["id"])

    try:
        options = webauthn.begin_authentication(engine, request, user_id=user_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return {"ok": True, "options": options}


@router.post("/api/auth/webauthn/login/verify")
async def webauthn_login_verify(request: Request) -> JSONResponse:
    client_ip = _client_ip(request)
    if access_code.throttle_reason(engine, None, client_ip):
        raise HTTPException(status_code=429, detail="Слишком много попыток. Попробуйте позже.")

    payload = await _read_json_object(request)
    try:
        user_id = webauthn.finish_authentication(engine, payload)
    except ValueError as error:
        access_code.record_attempt(engine, None, "webauthn", client_ip, False, "webauthn")
        raise HTTPException(status_code=401, detail=str(error)) from error

    user = _load_user_by_id(user_id)
    if not user or not access_code.is_staff(user):
        raise HTTPException(status_code=403, detail="Учётная запись не активна")
    if access_code.throttle_reason(engine, user, client_ip):
        raise HTTPException(status_code=429, detail="Учётная запись временно заблокирована")

    access_code.register_success(engine, user_id)
    access_code.record_attempt(engine, user_id, str(user.get("phone") or user.get("iiko_id") or "webauthn"), client_ip, True, "webauthn")
    cookie_value, csrf_token = auth.create_session(user_id, int(user.get("session_epoch") or 0))
    response = JSONResponse({"ok": True, "csrf_token": csrf_token})
    _set_session_cookie(response, cookie_value)
    _clear_pending_cookie(response)
    return response


# --- Настройки PIN и биометрии в личном кабинете ---------------------------- #


@router.post("/api/profile/code")
async def change_own_code(request: Request, user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    """Сотрудник сам придумывает и меняет свой личный PIN (4–6 цифр)."""
    payload = await _read_json_object(request)
    user_id = int(user["id"])
    db_user = _load_user_by_id(user_id)
    if not db_user:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    client_ip = _client_ip(request)
    if access_code.has_access_code(db_user):
        if access_code.throttle_reason(engine, db_user, client_ip):
            raise HTTPException(status_code=429, detail="Слишком много неверных попыток. Попробуйте позже.")
        current_code = str(payload.get("current_code") or "").strip()
        if not current_code:
            raise HTTPException(status_code=422, detail="Введите текущий код доступа")
        if not access_code.code_matches(db_user, current_code):
            access_code.register_failure(engine, db_user)
            raise HTTPException(status_code=403, detail="Неверный текущий код доступа")

    try:
        new_code = access_code.validate_pin(payload.get("new_code"))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    confirm = str(payload.get("new_code_confirm") or "").strip()
    if new_code != confirm:
        raise HTTPException(status_code=422, detail="Новые коды доступа не совпадают")

    access_code.set_user_pin(engine, user_id, new_code)
    return {"ok": True}


@router.get("/api/auth/webauthn/credentials")
def list_own_credentials(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    return {"credentials": webauthn.list_credentials(engine, int(user["id"]))}


@router.post("/api/auth/webauthn/register/options")
def webauthn_register_options(request: Request, user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    rp_name = work_points.project_name(engine)
    options = webauthn.begin_registration(engine, request, user, rp_name=rp_name)
    return {"ok": True, "options": options}


@router.post("/api/auth/webauthn/register/verify")
async def webauthn_register_verify(request: Request, user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    payload = await _read_json_object(request)
    user_agent = request.headers.get("user-agent") or ""
    try:
        cred = webauthn.finish_registration(engine, user, payload, user_agent=user_agent)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "credential": cred}


@router.delete("/api/auth/webauthn/credentials/{credential_id}")
def delete_own_credential(credential_id: int, user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    deleted = webauthn.delete_credential(engine, int(user["id"]), credential_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Устройство не найдено")
    return {"ok": True}
