import os
import hashlib
import json
import logging
import mimetypes
import re
import tempfile
import threading
import time
from datetime import date, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from bot.config import BotConfig
from bot.database.models import engine, init_db
from bot.web import access_code, access_roles, analytics, announcements, auth_flow, avatars, cabinet, calendar_feed, chat, drink_descriptions, gamification, iiko_sync, knowledge_base, maintenance, modules, notification_registry, notifications, page_links, push, schedule_snapshot, schedule_wishes, stories_service, tasks, telegram_login, telegram_publish, webauthn, workload_service, work_points
from bot.web.auth import COOKIE_NAME, SESSION_MAX_AGE, SESSION_RENEW_AFTER, create_session, read_session, register_or_find_telegram_user, verify_telegram_login
from bot.web.deps import PREVIEW_COOKIE, PREVIEW_LEVEL, check_csrf as _check_csrf, require_csrf, require_permission, require_permission_csrf, require_user, session_user as _session_user
from bot.web.calendar_service import (
    active_staff,
    app_timezone,
    apply_schedule_changes,
    CHAT_NOTIFY_VALUES,
    create_shift_template,
    delete_shift_template,
    get_app_settings,
    get_month_calendar,
    get_shift_history,
    get_user_preferences,
    initialize_calendar_schema,
    list_shift_templates,
    reorder_shift_templates,
    save_app_settings,
    save_user_preferences,
    THEME_VALUES,
    update_shift_template,
)
from bot.web.migrations import migrate_legacy_telegram_ids
from bot.web.workload_service import (
    get_user_workload,
    get_workload_stats,
    update_user_workload,
)

BASE_DIR = Path(__file__).resolve().parent
# Права сайта живут в `bot/web/access_roles.py`: здесь нет ни перечисления
# должностей, ни порогов — роуты объявляют право (`require_permission`), а
# уровень сотрудника приходит из справочника `role_access_config`.
# Предпросмотр «глазами сотрудника»: супер-пользователь рендерит страницу с
# пониженным уровнем доступа. `PREVIEW_COOKIE` / `PREVIEW_LEVEL` импортируются
# из `bot.web.deps`, чтобы ими пользовались и модульные роутеры (например, cabinet).

# Тексты ошибок входа. Формулировки для «нет такого сотрудника» и «неверный код»
# намеренно разные только в одном: без кода нельзя понять, существует ли запись,
# но подсказка «уточните у наставника» нужна в любом случае.
LOGIN_ERRORS = {
    "empty": "Введите логин и код доступа.",
    "unknown": "Не нашли такой аккаунт — проверьте данные или подайте заявку.",
    "code": "Неверный код доступа.",
    "locked": "Слишком много попыток. Попробуйте позже или попросите сбросить код.",
    "inactive": "Доступ к аккаунту отключён. Обратитесь к руководителю.",
    "pending": "Ваша заявка ещё на рассмотрении.",
    "nocode": "Задайте личный код доступа через форму входа.",
}
ACCENT_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
MAX_AVATAR_BYTES = 4 * 1024 * 1024
# Категория анонса → тип события Единого центра уведомлений: публикация графика и
# замены относятся к модулю «График смен», остальные категории — к «Анонсам».
ANNOUNCEMENT_EVENT_TYPES = {"schedule": "shift_published", "swap": "shift_swapped"}

# Логи домена "bot.web" uvicorn по умолчанию не показывает: он настраивает только
# свои логгеры, а корневой остаётся на WARNING. Заводим собственный обработчик,
# чтобы информационные события (запуск из ярлыка PWA, миграции) были видны в логах.
logger = logging.getLogger("bot.web")
# Логи пишем вне рабочей папки: %TEMP%\coffee_bot\server.log. Файл внутри
# репозитория держит дескриптор открытым (его нельзя ни удалить, ни забэкапить),
# а рабочая папка проекта постоянно обходится git-скриптами. Каталог создаём сами.
LOG_DIR = Path(os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()) / "coffee_bot"
LOG_FILE = LOG_DIR / "server.log"
if not logger.handlers:
    _log_handler = logging.StreamHandler()
    _log_handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
    logger.addHandler(_log_handler)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _file_handler = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        _file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s: %(message)s"))
        logger.addHandler(_file_handler)
    except OSError as error:  # нет TEMP/нет прав — остаётся консольный обработчик
        logger.warning("Не удалось открыть файл логов %s: %s", LOG_FILE, error)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.info("Файл логов: %s", LOG_FILE)

app = FastAPI(title="Coffee Quality", docs_url=None, redoc_url=None)
# Windows-реестр не знает .glb, и Starlette отдавал модель как text/plain.
# Регистрируем MIME заранее: .glb — модель 3D-витрины наград в «Развитии».
mimetypes.add_type("model/gltf-binary", ".glb")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
# Чат вынесен в отдельный роутер (bot/web/chat.py): общий канал, личные сообщения,
# загрузка изображений и WebSocket реального времени.
app.include_router(chat.chat_router)
# База знаний (bot/web/knowledge_base.py): страницы и справочники зерна/напитков.
app.include_router(knowledge_base.kb_router)
# Единый индекс ссылок `@` (БЗ, анонсы, сотрудники).
app.include_router(page_links.router)
# Описание напитков (bot/web/drink_descriptions.py): лента смен, рецепты и викторины.
app.include_router(drink_descriptions.router)
# Тех. обслуживание (bot/web/maintenance.py): оборудование, остатки и журнал замен.
app.include_router(maintenance.maintenance_router)
# Точки присутствия и общие настройки бренда (bot/web/work_points.py).
app.include_router(work_points.points_router)
app.include_router(work_points.settings_router)
# Единый личный календарь (bot/web/calendar_feed.py): ссылки на фид и .ics.
app.include_router(calendar_feed.feed_router)
# Синхронизация графика с iikoServer (bot/web/iiko_sync.py): изолированный
# опциональный модуль — по умолчанию выключен, пока его не включат в панели.
app.include_router(iiko_sync.router)
# Личный кабинет (bot/web/cabinet.py): история часов по месяцам и реестр
# модульных виджетов.
app.include_router(cabinet.router)
# Пожелания сотрудников по графику (bot/web/schedule_wishes.py).
app.include_router(schedule_wishes.router)
# Саморегистрация, личные PIN-коды и биометрия (bot/web/auth_flow.py).
app.include_router(auth_flow.router)
templates = Jinja2Templates(directory=BASE_DIR / "templates")
ICONS_DIR = BASE_DIR / "static" / "icons"


def _static_version() -> str:
    """Отпечаток статики: меняется при правке css/js и сбрасывает кеш браузера.

    Без этого статика без Cache-Control кешируется браузером эвристически,
    и после деплоя новый HTML работает со старыми app.css/app.js.
    """
    digest = hashlib.sha1()
    for name in (
        "fonts.css", "theme-boot.js", "app.css", "auth.js", "drafts.js", "rich-editor.js", "kb-nav.js", "app.js", "pwa-install.js",
        "chat.js", "touch.js", "chip-fade.js", "sw.js", "login-wait.js", "iiko.js", "analytics.js", "cabinet.js", "maintenance.js", "calendar-day-view.js", "schedule-wishes.js", "glass-bg.js",
        "stories/app.js", "stories/styles.css",
        # 3D-модель медали и вендорный бандл model-viewer: имена файлов не
        # меняются при обновлении, а /static/**?v= кешируется на год — версия
        # должна расти, иначе браузер останется со старой моделью.
        "vendor/model-viewer.min.js", "models/medal_base.glb",
        # Блок-редактор базы знаний (Editor.js + плагины), вендоренный локально:
        # имена файлов неизменны, поэтому без учёта в отпечатке правка редактора
        # не сбросит кеш браузера.
        "vendor/editorjs/editorjs.umd.js", "vendor/editorjs/header.umd.js",
        "vendor/editorjs/editorjs-list.umd.js", "vendor/editorjs/checklist.umd.js",
        "vendor/editorjs/table.umd.js", "vendor/editorjs/quote.umd.js",
        "vendor/editorjs/delimiter.umd.js",
    ):
        try:
            stat = (BASE_DIR / "static" / name).stat()
        except OSError:
            continue
        digest.update(f"{name}:{stat.st_mtime_ns}:{stat.st_size}".encode())
    return digest.hexdigest()[:12]


# Пересчитывается при рестарте сервиса — деплой меняет mtime файлов.
STATIC_VERSION = _static_version()
templates.env.globals["static_version"] = STATIC_VERSION


@app.exception_handler(stories_service.StoriesError)
async def stories_error_handler(_request: Request, error: stories_service.StoriesError) -> JSONResponse:
    """Истории отвечают форматом {"error": ...} — именно его ждёт клиент гостевой страницы."""
    return JSONResponse({"error": error.message}, status_code=error.status)


@app.api_route("/healthz", methods=["GET", "HEAD"])
def healthz():
    """Проверка живости для Docker, systemd и мониторинга.

    Отвечает и на GET, и на HEAD; без авторизации и без обращения к базе —
    подтверждает только то, что жив HTTP-стек.
    """
    return {"ok": True}


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' https://telegram.org; "
        "style-src 'self' 'unsafe-inline'; font-src 'self'; "
        "img-src 'self' data: https://t.me https://*.telegram.org; connect-src 'self'; "
        "frame-src https://oauth.telegram.org; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    content_type = response.headers.get("content-type", "")
    if request.url.path.startswith("/static/"):
        # Версионированные ссылки (?v=<hash>) кешируем надолго: при рестарте
        # контейнера (деплой) страница не остаётся без стилей — браузер берёт
        # CSS/JS из кеша. Без версии — сутки (это logo.svg и шрифты из CSS).
        if request.query_params.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=86400"
    elif content_type.startswith("text/html"):
        # HTML перепроверяем всегда — иначе после деплоя браузер держит старую разметку.
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.on_event("startup")
def migrate_database():
    # Сначала создаём недостающие таблицы. Приложение обязано подниматься на
    # пустой базе: без этого шага старт падал с "no such table: users", потому
    # что миграции читают users раньше, чем схема вообще создана.
    init_db()
    migrate_legacy_telegram_ids()
    initialize_calendar_schema(engine)
    # Пожелания сотрудников по графику: системные правила/дни недели и локальные оверрайды.
    schedule_wishes.initialize_schema(engine)
    # Единый календарь: поля пользователя (эпоха сброса ссылок, напоминания).
    calendar_feed.initialize_feed_schema(engine)
    # Синхронизация с iiko: колонки сотрудника и таблицы iiko_* создаются
    # всегда (это дёшево и идемпотентно), но модуль при этом остаётся выключен —
    # никаких запросов к iiko до включения в панели управления.
    iiko_sync.initialize_schema(engine)
    # Флаги модулей (вкл/выкл в панели управления) живут в web_app_settings —
    # таблица уже создана initialize_calendar_schema строкой выше.
    modules.initialize_schema(engine)
    # Редактируемые настройки модулей (бывшие константы) — в кэш из web_app_settings.
    modules.initialize_settings(engine)
    # Должности и уровни допуска: справочник нужен раньше остальных сервисов —
    # по нему строится состав сотрудников, списки адресатов уведомлений и задачи ТО.
    access_roles.initialize_schema(engine)
    workload_service.initialize_schema(engine)
    access_code.initialize_access_schema(engine)
    webauthn.initialize_schema(engine)
    announcements.initialize_schema(engine)
    # Канбан-доска задач: таблицы категорий и задач, авто-архив выполненных
    # и уборка мягко удалённых, которые дольше срока лежат в архиве.
    tasks.initialize_schema(engine)
    tasks.auto_archive(engine)
    tasks.prune_deleted(engine)
    push.initialize_schema(engine)
    # Единый центр уведомлений: лента, персональные настройки каналов и push.
    notifications.initialize_schema(engine)
    chat.initialize_schema(engine)
    # Справочники базы знаний (menu_drinks/coffee_beans) создаём до таблиц
    # геймификации: `evaluations` ссылается на них через drink_id/bean_id, и на
    # чистой базе FK-цели должны существовать раньше.
    knowledge_base.initialize_schema(engine)
    # Тех. обслуживание: оборудование, категории, каталог запчастей, остатки и
    # журнал замен. Схема КБ создана строкой выше — `equipment_parts` ссылается
    # на `kb_pages`. Точки ТО берёт из `work_points` (см. ниже).
    maintenance.initialize_schema(engine)
    gamification.initialize_schema(engine)
    # Описание напитков: лента смен, напитки постов и викторины «где чей латте-арт».
    drink_descriptions.initialize_schema(engine)
    # Точки присутствия и настройки бренда. Схему создаём после таблиц графика,
    # оценок, описаний и ТО: миграция legacy alias должна видеть все их колонки.
    work_points.initialize_schema(engine)
    # Авто-задачи ТО (заявка/замена) — идемпотентно, после того как есть и таблицы
    # ТО, и доска задач, и справочник точек (`work_points`).
    maintenance.run_automation(engine)
    # Базовый опыт уже работающей команде выдаётся один раз: у должностей выше
    # настроенного порога уровень должен появиться сразу после раскатки, а не
    # после первой оценки. Повторные запуски ничего не добавляют (идемпотентно).
    backfilled_xp = _backfill_base_xp()
    if backfilled_xp:
        logger.info("Геймификация: базовый опыт выдан (%s XP)", backfilled_xp)
    telegram_login.initialize_login_schema(engine)
    # Раз в месяц (т.е. при ближайшем рестарте после рубежа) чистим старые снимки.
    schedule_snapshot.prune_snapshots(engine)
    stories_migration = stories_service.migrate_from_prototype()
    if stories_migration["photos"] or stories_migration["removed_key"]:
        logger.info(
            "Истории гостей: перенесено фото %s, ключ модерации удалён: %s",
            stories_migration["photos"],
            bool(stories_migration["removed_key"]),
        )


@app.get("/api/shift-history")
def shift_history(year: int, month: int, _: dict[str, Any] = Depends(require_user)):
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        raise HTTPException(status_code=422, detail="Некорректный месяц")
    return get_shift_history(engine, year, month)


@app.get("/api/preferences")
def preferences(user: dict[str, Any] = Depends(require_user)):
    return get_user_preferences(engine, user["id"])


@app.patch("/api/preferences")
async def update_preferences(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    payload = await _read_json_object(request)
    # Персональные настройки. Модули (вкл/выкл разделов) переехали в /api/modules
    # и стали глобальными — здесь их больше нет.
    allowed = {"theme", "accent", "chat_notify"}
    if not payload or set(payload) - allowed:
        raise HTTPException(status_code=422, detail="Неизвестные настройки")
    for key, value in payload.items():
        if key == "theme" and value not in THEME_VALUES:
            raise HTTPException(status_code=422, detail="Неизвестная тема оформления")
        if key == "accent" and not (isinstance(value, str) and ACCENT_RE.match(value)):
            raise HTTPException(status_code=422, detail="Акцент должен быть цветом вида #rrggbb")
        if key == "chat_notify" and value not in CHAT_NOTIFY_VALUES:
            raise HTTPException(status_code=422, detail="Неизвестный режим уведомлений чата")
    return save_user_preferences(engine, user["id"], payload)


@app.get("/api/modules")
def list_modules(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Состояние модулей для навигации и панели управления (глобальное, не персональное)."""
    return {"modules": modules.load_modules(engine, user)}


@app.patch("/api/modules/{code}")
async def update_module(code: str, request: Request,
                        _: dict[str, Any] = Depends(require_permission_csrf("admin"))) -> dict[str, Any]:
    """Включает/выключает модуль целиком для всей команды (право «панель» + CSRF)."""
    payload = await _read_json_object(request)
    if set(payload) - {"enabled"} or not isinstance(payload.get("enabled"), bool):
        raise HTTPException(status_code=422, detail="Ожидался флаг enabled (boolean)")
    try:
        module = modules.save_module_enabled(engine, code, payload["enabled"])
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return {"ok": True, "module": module}


@app.get("/api/modules/{code}/settings")
def module_settings(code: str, _: dict[str, Any] = Depends(require_permission("admin"))) -> dict[str, Any]:
    """Схема и текущие значения редактируемых настроек модуля (бывших констант)."""
    if modules.get_module(code) is None:
        raise HTTPException(status_code=404, detail="Модуль не найден")
    return {"ok": True, "code": code, "fields": modules.module_settings_view(code)}


@app.patch("/api/modules/{code}/settings")
async def update_module_settings(code: str, request: Request,
                                 _: dict[str, Any] = Depends(require_permission_csrf("admin"))) -> dict[str, Any]:
    """Сохраняет настройки модуля (супер-пользователь + CSRF) с валидацией по типам и границам."""
    payload = await _read_json_object(request)
    try:
        fields = modules.save_module_settings(engine, code, payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "code": code, "fields": fields}


# --- Должности и допуски (панель управления) -------------------------------- #
# Должности заводятся, правятся и удаляются руками; в коде хардкодится только
# шкала уровней и таблица прав (`bot/web/access_roles.py`).

@app.get("/api/roles")
def list_roles(_: dict[str, Any] = Depends(require_permission("team_access"))) -> dict[str, Any]:
    """Справочник должностей, шкала уровней и таблица прав для панели."""
    return access_roles.view(engine)


@app.post("/api/roles", status_code=201)
async def create_role(request: Request,
                      _: dict[str, Any] = Depends(require_permission_csrf("admin"))) -> dict[str, Any]:
    """Заводит новую должность с уровнем доступа (право «панель» + CSRF)."""
    payload = await _read_json_object(request)
    try:
        role = access_roles.create_role(engine, payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "role": role, "roles": access_roles.view(engine)["roles"]}


@app.patch("/api/roles/{role_key}")
async def update_role(role_key: str, request: Request,
                      _: dict[str, Any] = Depends(require_permission_csrf("admin"))) -> dict[str, Any]:
    """Правка должности: название, описание, уровень, порядок, активность.

    Ключ должности неизменен — на него ссылаются `users.role`, история оценок,
    задач и графика. Инвариант: правка не может оставить систему без
    супер-пользователя (проверяется в `access_roles.update_role`).
    """
    payload = await _read_json_object(request)
    try:
        role = access_roles.update_role(engine, role_key, payload)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "role": role, "roles": access_roles.view(engine)["roles"]}


@app.delete("/api/roles/{role_key}")
def delete_role(role_key: str,
                _: dict[str, Any] = Depends(require_permission_csrf("admin"))) -> dict[str, Any]:
    """Удаляет должность. Назначенную сотрудникам — нельзя, только отключить."""
    try:
        access_roles.delete_role(engine, role_key)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"ok": True, "roles": access_roles.view(engine)["roles"]}


@app.patch("/api/profile")
async def update_profile(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    """Отображаемое имя, опциональные пол и дата рождения."""
    payload = await _read_json_object(request)
    allowed_fields = {"display_name", "gender", "birth_date"}
    if set(payload) - allowed_fields:
        raise HTTPException(status_code=422, detail="Неизвестные поля профиля")
    updates: dict[str, Any] = {}
    if "display_name" in payload:
        display_name = str(payload.get("display_name") or "").strip()
        if len(display_name) > 100:
            raise HTTPException(status_code=422, detail="Имя должно быть не длиннее 100 символов")
        updates["display_name"] = display_name or None
    if "gender" in payload:
        raw_gender = payload.get("gender")
        gender = "" if raw_gender is None else str(raw_gender).strip().lower()
        if gender and gender not in {"male", "female"}:
            raise HTTPException(status_code=422, detail="Некорректное значение пола")
        updates["gender"] = gender or None
    if "birth_date" in payload:
        raw_birth = payload.get("birth_date")
        birth_str = "" if raw_birth is None else str(raw_birth).strip()
        if not birth_str:
            updates["birth_date"] = None
        else:
            try:
                parsed_birth = date.fromisoformat(birth_str)
            except ValueError as error:
                raise HTTPException(status_code=422, detail="Некорректная дата рождения") from error
            today = datetime.now(app_timezone()).date()
            if parsed_birth.year < 1920 or parsed_birth > today:
                raise HTTPException(status_code=422, detail="Дата рождения вне допустимого диапазона")
            updates["birth_date"] = parsed_birth.isoformat()
    if updates:
        assignments = ", ".join(f"{col} = :{col}" for col in updates)
        with engine.begin() as connection:
            connection.execute(
                text(f"UPDATE users SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = :id"),
                {**updates, "id": user["id"]},
            )
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT display_name, gender, birth_date FROM users WHERE id = :id"),
            {"id": user["id"]},
        ).mappings().first()
    return {
        "ok": True,
        "display_name": (row["display_name"] or "") if row else "",
        "gender": row["gender"] if row else None,
        "birth_date": row["birth_date"] if row else None,
    }


@app.get("/avatars/{user_id}.jpg")
def user_avatar(user_id: int, _: dict[str, Any] = Depends(require_user)):
    try:
        path = avatars.avatar_path(user_id)
    except OSError as error:
        raise HTTPException(status_code=404, detail="Аватара нет") from error
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Аватара нет")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.post("/api/profile/avatar")
async def upload_avatar(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    """Тело запроса — сам файл изображения (без multipart, чтобы не тянуть зависимость)."""
    data = await request.body()
    if not data or len(data) > MAX_AVATAR_BYTES:
        raise HTTPException(status_code=413, detail="Файл пустой или больше 4 МБ")
    if not avatars.store_avatar(user["id"], data):
        raise HTTPException(status_code=422, detail="Не удалось прочитать изображение")
    with engine.begin() as connection:
        connection.execute(text("UPDATE users SET avatar_rev = avatar_rev + 1 WHERE id = :id"), {"id": user["id"]})
    return {"ok": True}


@app.delete("/api/profile/avatar")
def reset_avatar(user: dict[str, Any] = Depends(require_csrf)):
    avatars.delete_avatar(user["id"])
    with engine.begin() as connection:
        connection.execute(text("UPDATE users SET avatar_rev = 0 WHERE id = :id"), {"id": user["id"]})
    return {"ok": True}


@app.post("/api/session/logout-all")
def logout_all(request: Request, user: dict[str, Any] = Depends(require_csrf)) -> JSONResponse:
    """«Выйти на всех устройствах»: поднимаем session_epoch, текущему выдаём новую куку."""
    _, csrf_token = _session_user(request)
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE users SET session_epoch = session_epoch + 1 WHERE id = :id"),
            {"id": user["id"]},
        )
        epoch = connection.execute(
            text("SELECT session_epoch FROM users WHERE id = :id"), {"id": user["id"]}
        ).scalar_one()
    cookie_value, _ = create_session(int(user["id"]), int(epoch), csrf_token=csrf_token)
    response = JSONResponse({"ok": True})
    _set_session_cookie(response, cookie_value)
    return response


async def _read_json_object(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Некорректный JSON") from error
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Ожидался JSON-объект")
    return payload


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    user, csrf_token = _session_user(request)
    tg_pending = False

    # Запуск из ярлыка PWA: манифест ставит start_url="/?utm_source=pwa".
    # Логируем такие заходы, чтобы видеть, сколько сессий приходит из
    # установленного приложения, а не из браузера.
    utm_source = request.query_params.get("utm_source")
    if utm_source == "pwa":
        logger.info("PWA-запуск (utm_source=pwa): user=%s", user["id"] if user else "anon")

    # Сотрудник вернулся на сайт после подтверждения в Telegram — входим сразу,
    # без повторного нажатия кнопки. При выключенном Telegram-входе заявки не
    # разбираем вообще: подтверждать их некому, бот не работает.
    if user is None and BotConfig.telegram_login_enabled:
        entry = telegram_login.get_login_request(engine, request.cookies.get(TG_LOGIN_COOKIE))
        if entry and entry["status"] == telegram_login.STATUS_APPROVED:
            done = _complete_telegram_login(entry)
            if done is not None:
                cookie_value, next_path = done
                response = RedirectResponse(next_path, status_code=303)
                _set_session_cookie(response, cookie_value)
                response.delete_cookie(TG_LOGIN_COOKIE, path="/")
                return response
        # Заявка ещё не подтверждена: страница входа сама опросит статус и
        # обновит себя, чтобы не приходилось жать «Обновить» вручную.
        tg_pending = bool(entry and entry["status"] == telegram_login.STATUS_PENDING)

    if user and BotConfig.telegram_outbound_enabled and user.get("telegram_id") and not user.get("avatar_rev"):
        # Фото из Telegram скачиваем в фоне — страница не ждёт сеть. Ошибки
        # внутри потока гасятся там же: запрос из-за этого падать не должен.
        try:
            threading.Thread(
                target=avatars.ensure_telegram_avatar,
                args=(engine, user["id"], user["telegram_id"]),
                daemon=True,
            ).start()
        except RuntimeError:
            pass

    # Предпросмотр «глазами сотрудника»: супер-пользователь рендерит страницу с
    # пониженным уровнем доступа, поэтому весь админский UI (Jinja + data-*)
    # отключается единым механизмом — сравнением уровня с порогами прав.
    real_role = user["role"] if user else ""
    real_admin = bool(user and access_roles.allows(user, "admin"))
    preview_active = bool(
        real_admin and request.cookies.get(PREVIEW_COOKIE) == str(PREVIEW_LEVEL)
    )
    render_user = {
        **user,
        "access_level": PREVIEW_LEVEL,
        "role_title": f"Предпросмотр · {access_roles.level_title(PREVIEW_LEVEL)}",
    } if preview_active else user

    bot_username = _bot_username()
    telegram_callback_url = os.getenv("TELEGRAM_AUTH_CALLBACK_URL") or str(request.url_for("telegram_callback"))
    # Модули загружаем одним запросом: из него и словарь для Jinja-гейтов
    # навигации/вьюх, и список для левого оглавления панели управления.
    module_list = modules.load_modules(engine, render_user)
    main_settings = work_points.get_main_settings(engine)
    # «Основное» — не модуль, а первая вкладка панели управления: бренд,
    # дефолтный акцент и справочник точек. Синтетическая запись нужна, чтобы
    # левое оглавление и переключение блоков работали как у обычных модулей.
    control_modules = [
        {"code": "main", "title": "Основное", "icon": "i-overview",
         "enabled": True, "settable": False},
        # «Должности и допуски» — вторая синтетическая вкладка: справочник ролей
        # не раздел сайта, поэтому он есть только в панели управления.
        {"code": "roles", "title": "Должности и допуски", "icon": "i-team",
         "enabled": True, "settable": False},
        *[item for item in module_list if item["settable"]],
    ]
    response = templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "user": render_user,
            "tg_pending": tg_pending,
            "utm_source": utm_source or "",
            "project_name": main_settings["project_name"],
            "default_accent": main_settings["default_accent"],
            "work_points": main_settings["points"],
            "login_error": LOGIN_ERRORS.get(request.query_params.get("login_error"), ""),
            "csrf_token": csrf_token or "",
            "bot_username": bot_username,
            "telegram_callback_url": telegram_callback_url,
            # Оба способа входа через Telegram гасит один флаг AUTH_TELEGRAM_ENABLED=0:
            # виджет грузится с telegram.org, а бот не может дотянуться до api.telegram.org.
            "telegram_login_enabled": (
                BotConfig.telegram_login_enabled
                and bool(bot_username and telegram_callback_url.startswith("https://"))
            ),
            "bot_login_enabled": BotConfig.telegram_login_enabled and bool(bot_username),
            "auth_error": {
                "verify": "Не удалось подтвердить вход через Telegram. Попробуйте ещё раз.",
                "account": "Ваш Telegram не привязан к активной учётной записи команды.",
                "pending": "Запрос на доступ сохранён. Ожидайте, пока администратор назначит вам роль.",
                "conflict": "Не удалось однозначно сопоставить аккаунт. Обратитесь к администратору.",
                "disabled": "Доступ к аккаунту отключён. Обратитесь к администратору.",
                "setup": "Не задан TELEGRAM_BOT_USERNAME — вход через Telegram недоступен.",
                "unknown": telegram_login.reason_message("unknown"),
                "expired": telegram_login.reason_message("expired"),
            }.get(request.query_params.get("auth_error"), ""),
            # Права: шаблон получает набор доступных прав (`allowed`), сам
            # уровень и таблицу «право → порог» для клиентского `can()`.
            "role_names": access_roles.labels(),
            "access_level": access_roles.level_of(render_user),
            "allowed": access_roles.allowed_keys(render_user),
            "permissions": access_roles.permission_levels(),
            "levels": access_roles.levels(),
            # Справочник для вкладки «Должности и допуски» и селекта должностей:
            # рендерим на сервере, чтобы форма работала и до загрузки JS.
            "roles": access_roles.view(engine),
            "real_role": real_role,
            "real_admin": real_admin,
            # Предпросмотр: уровень, которым рендерится страница, — в разметку,
            # чтобы клиент не держал число строкой.
            "preview_level": PREVIEW_LEVEL,
            "preview_active": preview_active,
            # Модули: глобальное вкл/выкл разделов. Навигация и вьюхи скрываются
            # на сервере (по `modules`), а панель управления строит из них список.
            "modules": {item["code"]: item for item in module_list},
            "control_modules": control_modules,
            # Редактируемые настройки (бывшие константы) — поля с текущими значениями.
            "module_settings": {
                item["code"]: modules.module_settings_view(item["code"])
                for item in module_list if item["settable"]
            },
        },
    )
    # Скользящее продление: устройство, которым пользуются, не выходит никогда.
    # CSRF берём прежний — отрисованная страница уже содержит его.
    if user and csrf_token:
        session = read_session(request.cookies.get(COOKIE_NAME))
        if session and session["expires_at"] - int(time.time()) < SESSION_MAX_AGE - SESSION_RENEW_AFTER:
            cookie_value, _ = create_session(
                int(user["id"]), int(user.get("session_epoch") or 0), csrf_token=csrf_token
            )
            _set_session_cookie(response, cookie_value)
    return response


@app.post("/auth/login")
async def login(request: Request):
    """Вход по «iiko_id (или @username) + код доступа». Обычная форма, без JS."""
    # Тело разбираем сами: `request.form()` требует python-multipart, а проект
    # держит зависимости минимальными (тот же приём, что в загрузке аватара).
    body = (await request.body()).decode("utf-8", "replace")
    fields = dict(parse_qsl(body, keep_blank_values=True))
    raw_login = str(fields.get("login") or "")
    raw_code = str(fields.get("code") or "")
    client_ip = request.client.host if request.client else ""
    known_login = access_code.normalize_login(raw_login)

    def deny(reason: str):
        return RedirectResponse(f"/?login_error={reason}", status_code=303)

    if not known_login or not raw_code.strip():
        return deny("empty")

    user = access_code.find_user_by_login(engine, raw_login)
    if user is None:
        access_code.record_attempt(engine, None, known_login, client_ip, False, "unknown")
        return deny("unknown")

    if access_code.throttle_reason(engine, user, client_ip):
        access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, False, "locked")
        return deny("locked")

    if user["role"] == access_roles.PENDING_ROLE:
        access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, False, "pending")
        return deny("pending")

    if not access_code.is_staff(user):
        access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, False, "inactive")
        return deny("inactive")

    if not access_code.has_access_code(user):
        access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, False, "nocode")
        return deny("nocode")

    if not access_code.code_matches(user, raw_code):
        access_code.register_failure(engine, user)
        access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, False, "code")
        return deny("code")

    access_code.register_success(engine, int(user["id"]))
    access_code.record_attempt(engine, int(user["id"]), known_login, client_ip, True, None)
    cookie_value, _ = create_session(int(user["id"]), int(user.get("session_epoch") or 0))
    response = RedirectResponse("/", status_code=303)
    _set_session_cookie(response, cookie_value)
    return response


@app.get("/auth/telegram/callback", name="telegram_callback")
def telegram_callback(request: Request):
    payload = dict(request.query_params)
    if not verify_telegram_login(payload):
        return RedirectResponse("/?auth_error=verify", status_code=303)
    user, status = register_or_find_telegram_user(payload)
    if status != "approved" or user is None:
        return RedirectResponse(f"/?auth_error={status}", status_code=303)

    cookie_value, _ = create_session(user["id"])
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        cookie_value,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        secure=os.getenv("WEB_COOKIE_SECURE", "0") == "1",
        samesite="strict",
        path="/",
    )
    return response


# --------------------------------------------------------------------------- #
# Вход через Telegram по ссылке на бота
#
# Нужен для телефона и для регионов, где telegram.org недоступен: виджет
# грузится именно с telegram.org и без него просто не появляется. Здесь
# браузер уходит на t.me/<бот>?start=<токен>, открывается ПРИЛОЖЕНИЕ Telegram,
# сотрудник жмёт «Start», и процесс bot/web/telegram_login_bot.py помечает
# вход подтверждённым. Приложение ходит своим протоколом, поэтому блокировка
# сайта Telegram этому не мешает.
# --------------------------------------------------------------------------- #

TG_LOGIN_COOKIE = "tg_login"


def _bot_username() -> str:
    return os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")


def _cookie_secure() -> bool:
    return os.getenv("WEB_COOKIE_SECURE", "0") == "1"


def _set_session_cookie(response: Response, cookie_value: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        cookie_value,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        secure=_cookie_secure(),
        samesite="strict",
        path="/",
    )


def _complete_telegram_login(entry: dict[str, Any]) -> tuple[str, str] | None:
    """Выдаёт сессию по подтверждённой заявке. Возвращает (cookie, куда вернуться)."""
    user_id = entry.get("user_id")
    if not user_id:
        return None
    cookie_value, _ = create_session(int(user_id))
    telegram_login.consume_login_request(engine, entry["token"])
    return cookie_value, entry.get("next_path") or "/"


@app.get("/auth/telegram/start")
def telegram_start(request: Request, next: str = "/", force: int = 0):
    """Создаёт заявку на вход и отправляет браузер в приложение Telegram."""
    if not BotConfig.telegram_login_enabled:
        return RedirectResponse("/", status_code=303)

    username = _bot_username()
    if not username:
        return RedirectResponse("/?auth_error=setup", status_code=303)

    # Если сотрудник вернулся кнопкой «назад», не отправляем его в Telegram
    # повторно — показываем экран ожидания с опросом статуса.
    existing = telegram_login.get_login_request(engine, request.cookies.get(TG_LOGIN_COOKIE))
    if not force and existing and existing["status"] == telegram_login.STATUS_PENDING:
        return templates.TemplateResponse(
            request=request,
            name="login-wait.html",
            context={"bot_username": username, "next_path": existing["next_path"],
                     "project_name": work_points.project_name(engine),
                     "default_accent": work_points.default_accent(engine)},
        )

    token = telegram_login.create_login_request(engine, next)
    response = RedirectResponse(f"https://t.me/{username}?start={token}", status_code=303)
    response.set_cookie(
        TG_LOGIN_COOKIE,
        token,
        max_age=int(telegram_login.LOGIN_REQUEST_TTL.total_seconds()),
        httponly=True,
        secure=_cookie_secure(),
        samesite="lax",
        path="/",
    )
    return response


@app.get("/auth/telegram/wait", response_class=HTMLResponse)
def telegram_wait(request: Request):
    """Экран ожидания: сотрудник подтверждает вход в приложении Telegram."""
    entry = telegram_login.get_login_request(engine, request.cookies.get(TG_LOGIN_COOKIE))

    if entry is None:
        return RedirectResponse("/?auth_error=unknown", status_code=303)

    if entry["status"] == telegram_login.STATUS_APPROVED:
        done = _complete_telegram_login(entry)
        if done is not None:
            cookie_value, next_path = done
            response = RedirectResponse(next_path, status_code=303)
            _set_session_cookie(response, cookie_value)
            response.delete_cookie(TG_LOGIN_COOKIE, path="/")
            return response

    if entry["status"] == telegram_login.STATUS_DENIED:
        response = RedirectResponse(f"/?auth_error={entry.get('reason') or 'unknown'}", status_code=303)
        response.delete_cookie(TG_LOGIN_COOKIE, path="/")
        return response

    return templates.TemplateResponse(
        request=request,
        name="login-wait.html",
        context={"bot_username": _bot_username(), "next_path": entry.get("next_path") or "/",
                 "project_name": work_points.project_name(engine),
                 "default_accent": work_points.default_accent(engine)},
    )


@app.get("/api/auth/telegram/status")
def telegram_status(request: Request):
    """Опрос статуса заявки со страницы ожидания. Ставит сессию при успехе."""
    entry = telegram_login.get_login_request(engine, request.cookies.get(TG_LOGIN_COOKIE))

    if entry is None:
        return JSONResponse({"status": "unknown", "message": telegram_login.reason_message("unknown")})

    if entry["status"] == telegram_login.STATUS_APPROVED:
        done = _complete_telegram_login(entry)
        if done is None:
            return JSONResponse({"status": "unknown", "message": telegram_login.reason_message("unknown")})
        cookie_value, next_path = done
        response = JSONResponse({"status": "approved", "next": next_path})
        _set_session_cookie(response, cookie_value)
        response.delete_cookie(TG_LOGIN_COOKIE, path="/")
        return response

    if entry["status"] == telegram_login.STATUS_DENIED:
        response = JSONResponse({
            "status": "denied",
            "message": telegram_login.reason_message(entry.get("reason")),
        })
        response.delete_cookie(TG_LOGIN_COOKIE, path="/")
        return response

    return JSONResponse({"status": "pending"})


@app.get("/api/calendar")
def calendar_month(year: int | None = None, month: int | None = None, user: dict[str, Any] = Depends(require_user)):
    today = datetime.now(app_timezone()).date()
    year = year or today.year
    month = month or today.month
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        raise HTTPException(status_code=422, detail="Некорректный месяц")
    return get_month_calendar(engine, user, year, month)


# --------------------------------------------------------------------------- #
# Снимки графика («Расписание») и личные шаблоны смен
# --------------------------------------------------------------------------- #

@app.get("/calendar/snapshots/{filename}")
def calendar_snapshot(filename: str, _: dict[str, Any] = Depends(require_user)):
    """Снимок графика доступен любому авторизованному сотруднику (для истории правок)."""
    found = schedule_snapshot.read_snapshot(filename)
    if found is None:
        raise HTTPException(status_code=404, detail="Снимок не найден")
    return FileResponse(found, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/shift-templates")
def shift_templates(_: dict[str, Any] = Depends(require_user)):
    return list_shift_templates(engine)


@app.post("/api/shift-templates")
async def create_shift_template_route(request: Request, user: dict[str, Any] = Depends(require_permission_csrf("admin"))):
    payload = await _read_json_object(request)
    try:
        return create_shift_template(engine, user["id"], payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.patch("/api/shift-templates/{template_id}")
async def update_shift_template_route(template_id: int, request: Request, _: dict[str, Any] = Depends(require_permission_csrf("admin"))):
    payload = await _read_json_object(request)
    try:
        return update_shift_template(engine, template_id, payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.delete("/api/shift-templates/{template_id}")
def delete_shift_template_route(template_id: int, _: dict[str, Any] = Depends(require_permission_csrf("admin"))):
    if not delete_shift_template(engine, template_id):
        raise HTTPException(status_code=404, detail="Шаблон не найден")
    return {"ok": True}


@app.post("/api/shift-templates/reorder")
async def reorder_shift_templates_route(request: Request, _: dict[str, Any] = Depends(require_permission_csrf("admin"))):
    payload = await _read_json_object(request)
    try:
        return reorder_shift_templates(engine, payload.get("order"))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.put("/api/shift-templates/{template_id}")
async def replace_shift_template_route(template_id: int, request: Request, _: dict[str, Any] = Depends(require_permission_csrf("admin"))):
    """Полное обновление шаблона. В ТЗ фигурирует POST/PUT, интерфейс шлёт PATCH —
    метод-алиас добавлен, чтобы API совпадал с описанием."""
    payload = await _read_json_object(request)
    try:
        return update_shift_template(engine, template_id, payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


# --------------------------------------------------------------------------- #
# «Расчет часов»: кадровая насыщенность, план по точкам и нормо-часам
# --------------------------------------------------------------------------- #

@app.get("/api/team/workload-stats")
async def team_workload_stats(
    year: int,
    month: int,
    refresh: bool = False,
    _: dict[str, Any] = Depends(require_permission("admin")),
):
    """Сводка для дашборда: производственный календарь, факт/план команды,
    средние длительности смен УЯ и ДЕ. Право «панель управления».

    Расчёт может сходить в isdayoff.ru, поэтому уводим его из event loop.
    """
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        raise HTTPException(status_code=422, detail="Некорректный месяц")
    return await run_in_threadpool(get_workload_stats, engine, year, month, refresh)


@app.get("/api/users/{user_id}/workload")
def user_workload(user_id: int, user: dict[str, Any] = Depends(require_user)):
    """Нормо-часы сотрудника: свои видит любой, чужие — право «панель управления»."""
    if user_id != user["id"] and not access_roles.allows(user, "admin"):
        raise HTTPException(status_code=403, detail="Доступны только свои нормо-часы")
    try:
        return get_user_workload(engine, user_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.patch("/api/users/{user_id}/workload")
async def update_user_workload_route(user_id: int, request: Request, user: dict[str, Any] = Depends(require_csrf)):
    """Правка нормо-часов (x ≤ y ≤ z): сам сотрудник в профиле или панель управления."""
    if user_id != user["id"] and not access_roles.allows(user, "admin"):
        raise HTTPException(status_code=403, detail="Можно менять только свои нормо-часы")
    payload = await _read_json_object(request)
    try:
        return update_user_workload(engine, user_id, payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/app-settings")
def app_settings(_: dict[str, Any] = Depends(require_permission("admin"))):
    """Каналы Telegram для публикаций — право «панель управления»."""
    return get_app_settings(engine)


@app.patch("/api/app-settings")
async def update_app_settings(request: Request, _: dict[str, Any] = Depends(require_permission_csrf("admin"))):
    payload = await _read_json_object(request)
    try:
        return save_app_settings(engine, payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/shifts/save")
async def save_calendar_changes(request: Request, background: BackgroundTasks,
                                user: dict[str, Any] = Depends(require_csrf)):
    payload = await _read_json_object(request)
    operations = payload.get("operations")
    if not isinstance(operations, list) or any(not isinstance(item, dict) for item in operations):
        raise HTTPException(status_code=422, detail="Ожидался список ячеек")
    change_type = payload.get("change_type", "swap")
    if change_type not in {"swap", "schedule"}:
        raise HTTPException(status_code=422, detail="Неизвестный тип правки")
    # Тип «Расписание» (правка и публикация) — право `schedule_publish`.
    # Проверка на сервере, не только в UI.
    if change_type == "schedule" and not access_roles.allows(user, "schedule_publish"):
        raise HTTPException(status_code=403, detail="Тип «Расписание» требует права на публикацию расписаний")
    # publish=False — тихое сохранение расписания: без лога, без снимка, без рассылки.
    publish = payload.get("publish", True)
    if not isinstance(publish, bool):
        raise HTTPException(status_code=422, detail="Флаг публикации должен быть булевым")
    # Диапазон скриншотов «Расписания»: без него снимки строятся по изменённым дням.
    publish_start = payload.get("publish_start")
    publish_end = payload.get("publish_end")
    for label, value in (("начала", publish_start), ("окончания", publish_end)):
        if value is not None and not isinstance(value, str):
            raise HTTPException(status_code=422, detail=f"Дата {label} диапазона должна быть строкой")
    try:
        # apply_schedule_changes синхронная и с генерацией картинки — уводим из event loop.
        result = await run_in_threadpool(apply_schedule_changes, engine, user["id"], operations,
                                         change_type, publish, publish_start, publish_end)
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except (KeyError, TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except FileExistsError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    # Уведомления — после успешного сохранения, отдельно от транзакции.
    # Telegram (выключен флагом и недоступен с этого сервера) плюс лента анонсов,
    # которая заменяет каналы: снимки графика и строки замен видны в приложении.
    if result.get("swap_lines") or result.get("published"):
        await run_in_threadpool(telegram_publish.publish_schedule_events, engine, result, user["name"])
        created = await run_in_threadpool(
            announcements.publish_schedule_events, engine, result, user["name"], user["id"]
        )
        if created:
            notify_announcement_push(created, user["id"])
    # Точечная отправка в iiko: только если модуль включён и включён автосинк.
    # Задача уходит в фон уже после ответа, поэтому недоступность iiko не может
    # откатить сохранение графика — проблемные смены получат `sync_status=error`.
    affected_days = result.get("affected_days") or []
    if affected_days and iiko_sync.auto_sync_enabled(engine):
        background.add_task(iiko_sync.sync_after_calendar_change, engine, affected_days)
    return result


@app.post("/api/logout")
def logout(response: Response, _: dict[str, Any] = Depends(require_csrf)):
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, samesite="strict")
    return {"ok": True}


@app.post("/api/preview")
async def set_preview(request: Request, user: dict[str, Any] = Depends(require_csrf)) -> JSONResponse:
    """Включает/выключает предпросмотр «глазами сотрудника» (право «панель»)."""
    if not access_roles.allows(user, "admin"):
        raise HTTPException(status_code=403, detail="Недостаточно прав")
    payload = await _read_json_object(request)
    level = payload.get("level")
    if level in (None, "", 0):
        response = JSONResponse({"ok": True, "preview": None})
        response.delete_cookie(PREVIEW_COOKIE, path="/")
        return response
    if level != PREVIEW_LEVEL:
        raise HTTPException(status_code=422, detail="Неизвестный уровень предпросмотра")
    response = JSONResponse({"ok": True, "preview": PREVIEW_LEVEL})
    response.set_cookie(PREVIEW_COOKIE, str(PREVIEW_LEVEL), max_age=SESSION_MAX_AGE,
                        httponly=True, samesite="strict", path="/")
    return response


# --------------------------------------------------------------------------- #
# Лента анонсов: расписание, замены, события и общая информация
# --------------------------------------------------------------------------- #

def notify_announcement_push(announcement: dict[str, Any], author_id: int | None) -> None:
    """Рассылает уведомление в фоне: push не должен тормозить ответ на публикацию."""
    try:
        threading.Thread(
            target=push.notify_category,
            args=(engine, str(announcement.get("category") or ""), announcement, author_id),
            daemon=True,
        ).start()
    except RuntimeError:
        pass
    # Единый центр: та же публикация попадает в ленту и в бейджи сайдбара, а тип
    # события зависит от категории (график/замены — события модуля «Смены»).
    try:
        payload = push.notification_payload(announcement, work_points.project_name(engine))
        category = str(announcement.get("category") or "")
        notifications.notify_audience_async(
            engine, ANNOUNCEMENT_EVENT_TYPES.get(category, "announcement_new"),
            payload["title"], payload["body"], payload["url"],
            entity_type="announcement", entity_id=announcement.get("id"), actor_id=author_id,
        )
    except Exception as error:  # noqa: BLE001 — лента не должна ломать публикацию
        logger.warning("Центр уведомлений: анонс не разослан: %s", error)


def _notify_quality_evaluation(evaluator: dict[str, Any], employee_ids: list[int],
                               result: dict[str, Any], kind: str) -> None:
    """Центр уведомлений: сообщаем бариста о свежей оценке наставника.

    Вызывается после коммита оценки: две одновременные транзакции на SQLite
    упрутся в блокировку, поэтому отправка идёт в фоном потоке уже после записи.
    """
    try:
        store = [int(value) for value in employee_ids if value]
        if not store:
            return
        raw_ids = result.get("ids")
        if not isinstance(raw_ids, list):
            raw_ids = [result.get("id")]
        entity_id = next((int(value) for value in raw_ids if isinstance(value, int)), None)
        author = evaluator.get("display_name") or evaluator.get("name") or "Наставник"
        title = "Новая оценка напитка" if kind == "drink" else "Новая оценка чистоты и порядка"
        body = f"{author} выставил вам оценку"
        overall = result.get("overall")
        if isinstance(overall, (int, float)):
            body += f" · итог {round(float(overall), 1)}"
        notifications.notify_async(
            engine, store, "qc_scored", title, body, "/?view=quality",
            entity_type="qc_eval", entity_id=entity_id, actor_id=int(evaluator["id"]),
        )
    except Exception as error:  # noqa: BLE001 — лента не должна ломать оценку
        logger.warning("Центр уведомлений: оценка не разослана: %s", error)


@app.get("/api/push/key")
def push_key(user: dict[str, Any] = Depends(require_user)):
    """Публичный VAPID-ключ и число устройств, подписанных этим сотрудником."""
    return {"key": push.public_key(engine), "devices": len(push.user_endpoints(engine, user["id"]))}


@app.post("/api/push/subscribe")
async def push_subscribe(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    payload = await _read_json_object(request)
    if not push.save_subscription(engine, user["id"], payload, request.headers.get("user-agent", "")):
        raise HTTPException(status_code=422, detail="Некорректная подписка устройства")
    return {"ok": True, "devices": len(push.user_endpoints(engine, user["id"]))}


@app.delete("/api/push/subscribe")
async def push_unsubscribe(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    payload = await _read_json_object(request)
    push.delete_subscription(engine, user["id"], str(payload.get("endpoint") or ""))
    return {"ok": True, "devices": len(push.user_endpoints(engine, user["id"]))}


@app.post("/api/push/test")
def push_test(user: dict[str, Any] = Depends(require_csrf)):
    """Проверка доставки: шлём уведомление самому себе.

    Это ещё и диагностика сети: если push-сервис с сервера недоступен, человек
    увидит это сразу, а не будет гадать, почему уведомлений нет.
    """
    if not push.user_endpoints(engine, user["id"]):
        raise HTTPException(status_code=409, detail="Это устройство ещё не подписано на уведомления")
    delivered = push.send_to_user(engine, user["id"], {
        "title": f"{work_points.project_name(engine)} · проверка уведомлений",
        "body": "Если вы это видите, уведомления работают.",
        "url": "/?view=announcements",
        "tag": "push-test",
    })
    if not delivered:
        raise HTTPException(status_code=502, detail="Push-сервис не принял уведомление — проверьте логи сервиса")
    return {"ok": True, "delivered": delivered}


@app.get("/api/notifications")
def list_notifications(limit: int = 20, offset: int = 0, module: str | None = None,
                       unread: int = 0, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Лента текущего сотрудника: страница + непрочитанное по модулям."""
    if module and not notification_registry.get_module(module):
        raise HTTPException(status_code=422, detail="Неизвестный модуль уведомлений")
    return notifications.list_for_user(
        engine, int(user["id"]), limit=limit, offset=offset, module=module,
        unread_only=bool(unread),
    )


@app.get("/api/notifications/unread-summary")
def notifications_unread_summary(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Непрочитанные суммарно и по модулям — для бейджей в сайдбаре."""
    return notifications.unread_summary(engine, int(user["id"]))


@app.post("/api/notifications/mark-read")
async def mark_notifications_read(request: Request,
                                  user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    """Пометка прочитанным: список id, сущность, модуль (авто при открытии) или всё сразу."""
    payload = await _read_json_object(request)
    if set(payload) - {"ids", "all", "entity_type", "entity_id", "module"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля")
    ids = payload.get("ids")
    if ids is not None and (not isinstance(ids, list)
                            or any(isinstance(value, bool) or not isinstance(value, int) for value in ids)):
        raise HTTPException(status_code=422, detail="ids должен быть списком чисел")
    entity_type = payload.get("entity_type")
    if entity_type is not None and not isinstance(entity_type, str):
        raise HTTPException(status_code=422, detail="Некорректный entity_type")
    entity_id = payload.get("entity_id")
    if entity_id is not None and (isinstance(entity_id, bool) or not isinstance(entity_id, int)):
        raise HTTPException(status_code=422, detail="Некорректный entity_id")
    module = payload.get("module")
    if module is not None and not isinstance(module, str):
        raise HTTPException(status_code=422, detail="Некорректный module")
    if module and not notification_registry.get_module(module):
        raise HTTPException(status_code=422, detail="Неизвестный модуль уведомлений")
    count = notifications.mark_read(
        engine, int(user["id"]), ids, everything=bool(payload.get("all")),
        entity_type=entity_type or None, entity_id=entity_id, module=module or None,
    )
    return {"ok": True, "count": count,
            "unread": notifications.unread_summary(engine, int(user["id"]))}


@app.get("/api/notifications/settings")
def notification_settings(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """События по модулям с текущими тумблерами — секция личного кабинета."""
    return {"modules": notifications.settings_view(engine, int(user["id"]), user=user)}


@app.patch("/api/notifications/settings")
async def update_notification_settings(request: Request,
                                       user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    """Частичное обновление тумблеров: `{events: {код: {in_app, push}}}`."""
    payload = await _read_json_object(request)
    if set(payload) - {"events", "event_type", "in_app", "push"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля")
    events = payload.get("events")
    if events is None:
        code = str(payload.get("event_type") or "").strip()
        if not code or not notification_registry.is_event(code):
            raise HTTPException(status_code=422, detail="Неизвестное событие")
        single = {key: payload[key] for key in ("in_app", "push")
                  if isinstance(payload.get(key), bool)}
        if not single:
            raise HTTPException(status_code=422, detail="Нужен in_app или push")
        events = {code: single}
    if not isinstance(events, dict):
        raise HTTPException(status_code=422, detail="events должен быть объектом")
    notifications.set_settings(engine, int(user["id"]), events)
    return {"ok": True, "modules": notifications.settings_view(engine, int(user["id"]), user=user)}


@app.post("/api/notifications/settings")
async def save_notification_settings(request: Request,
                                     user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    """Массовое сохранение (список событий) или сброс к дефолтам (`reset`)."""
    payload = await _read_json_object(request)
    if set(payload) - {"events", "reset"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля")
    if payload.get("reset"):
        notifications.reset_settings(engine, int(user["id"]))
    else:
        events = payload.get("events")
        if not isinstance(events, list):
            raise HTTPException(status_code=422, detail="events должен быть списком")
        notifications.set_settings(engine, int(user["id"]), events)
    return {"ok": True, "modules": notifications.settings_view(engine, int(user["id"]), user=user)}


@app.get("/api/announcements")
def list_announcements(category: str | None = None, limit: int = 30, user: dict[str, Any] = Depends(require_user)):
    if category not in (None, "all", "important") and category not in announcements.category_keys(engine):
        raise HTTPException(status_code=422, detail="Неизвестная категория")
    return {
        "items": announcements.list_for_user(
            engine, user["id"], None if category in (None, "all") else category, limit
        ),
        "unread": announcements.unread_counts(engine, user["id"]),
        "categories": announcements.all_categories(engine),
        "can_publish": access_roles.allows(user, "announcements"),
    }


def _announcement_body_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, dict):
        return json.dumps(raw, ensure_ascii=False)
    return str(raw).strip()


@app.post("/api/announcements")
async def create_announcement(request: Request, user: dict[str, Any] = Depends(require_permission_csrf("announcements"))):
    payload = await _read_json_object(request)
    if set(payload) - {"category", "title", "body", "start_at", "pinned"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля анонса")
    category = str(payload.get("category") or "")
    if category not in announcements.category_keys(engine):
        raise HTTPException(status_code=422, detail="Неизвестная категория")
    max_title = int(modules.setting("announcements", "MAX_TITLE", announcements.MAX_TITLE) or announcements.MAX_TITLE)
    max_body = int(modules.setting("announcements", "MAX_BODY", announcements.MAX_BODY) or announcements.MAX_BODY)
    title = str(payload.get("title") or "").strip()
    if not title or len(title) > max_title:
        raise HTTPException(status_code=422, detail=f"Заголовок должен быть от 1 до {max_title} символов")
    body = _announcement_body_text(payload.get("body"))
    if len(body) > max_body:
        raise HTTPException(status_code=422, detail="Текст слишком длинный")
    try:
        start_at = announcements.normalize_start_at(payload.get("start_at"))
        announcement_id = announcements.create(
            engine, category, title, body, user["id"], user["name"], None, start_at,
            bool(payload.get("pinned")),
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    notify_announcement_push(
        {"id": announcement_id, "category": category, "title": title, "body": body}, user["id"]
    )
    return {"ok": True, "id": announcement_id}


@app.post("/api/announcements/categories")
async def create_announcement_category(request: Request, user: dict[str, Any] = Depends(require_permission_csrf("announcements"))):
    payload = await _read_json_object(request)
    if set(payload) - {"label", "color", "important"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля категории")
    try:
        code = announcements.create_category(
            engine, str(payload.get("label") or ""), payload.get("color"),
            True if payload.get("important", True) else False,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "code": code, "categories": announcements.all_categories(engine)}


@app.patch("/api/announcements/categories/{code}")
async def update_announcement_category(code: str, request: Request, user: dict[str, Any] = Depends(require_permission_csrf("announcements"))):
    payload = await _read_json_object(request)
    if set(payload) - {"label", "color", "important"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля категории")
    try:
        category = announcements.update_category(
            engine, code, payload.get("label"), payload.get("color"), payload.get("important")
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    return {"ok": True, "category": category, "categories": announcements.all_categories(engine)}


@app.delete("/api/announcements/categories/{code}")
def delete_announcement_category(code: str, _: dict[str, Any] = Depends(require_permission_csrf("announcements"))):
    try:
        announcements.delete_category(engine, code)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"ok": True, "categories": announcements.all_categories(engine)}


@app.delete("/api/announcements/{announcement_id}")
def delete_announcement(announcement_id: int, _: dict[str, Any] = Depends(require_permission_csrf("announcements"))):
    if not announcements.delete(engine, announcement_id):
        raise HTTPException(status_code=404, detail="Анонс не найден")
    return {"ok": True}


@app.post("/api/announcements/read")
async def read_announcements(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    payload = await _read_json_object(request)
    if set(payload) - {"ids", "category"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля")
    ids = payload.get("ids")
    if ids is not None and (not isinstance(ids, list) or any(not isinstance(value, int) for value in ids)):
        raise HTTPException(status_code=422, detail="ids должен быть списком чисел")
    category = payload.get("category")
    if category is not None and category not in announcements.category_keys(engine):
        raise HTTPException(status_code=422, detail="Неизвестная категория")
    announcements.mark_read(engine, user["id"], ids, category)
    return {"ok": True, "unread": announcements.unread_counts(engine, user["id"])}


@app.get("/api/announcements/settings")
def announcement_settings(user: dict[str, Any] = Depends(require_user)):
    return {"enabled": announcements.get_prefs(engine, user["id"])}


@app.patch("/api/announcements/settings")
async def update_announcement_settings(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    payload = await _read_json_object(request)
    if set(payload) != {"enabled"} or not isinstance(payload.get("enabled"), list):
        raise HTTPException(status_code=422, detail="Ожидался список категорий")
    for value in payload["enabled"]:
        if value not in announcements.category_keys(engine):
            raise HTTPException(status_code=422, detail="Неизвестная категория")
    enabled = announcements.set_prefs(engine, user["id"], payload["enabled"])
    return {"ok": True, "enabled": enabled, "unread": announcements.unread_counts(engine, user["id"])}


@app.get("/api/announcements/{announcement_id}")
def get_announcement(announcement_id: int, user: dict[str, Any] = Depends(require_user)):
    item = announcements.get_for_user(engine, user["id"], announcement_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Анонс не найден")
    return {"item": item}


@app.patch("/api/announcements/{announcement_id}")
async def update_announcement(announcement_id: int, request: Request,
                             user: dict[str, Any] = Depends(require_permission_csrf("announcements"))):
    """Правка анонса: текст, категория, дата и флажок закрепления."""
    payload = await _read_json_object(request)
    if set(payload) - {"title", "body", "category", "start_at", "pinned"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля анонса")
    max_title = int(modules.setting("announcements", "MAX_TITLE", announcements.MAX_TITLE) or announcements.MAX_TITLE)
    max_body = int(modules.setting("announcements", "MAX_BODY", announcements.MAX_BODY) or announcements.MAX_BODY)
    title = payload.get("title")
    if title is not None and (not str(title).strip() or len(str(title).strip()) > max_title):
        raise HTTPException(status_code=422, detail=f"Заголовок должен быть от 1 до {max_title} символов")
    body = _announcement_body_text(payload["body"]) if "body" in payload else None
    if body is not None and len(body) > max_body:
        raise HTTPException(status_code=422, detail="Текст слишком длинный")
    category = payload.get("category")
    if category is not None and category not in announcements.category_keys(engine):
        raise HTTPException(status_code=422, detail="Неизвестная категория")
    try:
        updated = announcements.update(
            engine, announcement_id,
            title=title, body=body, category=category,
            start_at=payload.get("start_at"),
            pinned=bool(payload["pinned"]) if "pinned" in payload else None,
        )
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if not updated:
        raise HTTPException(status_code=404, detail="Анонс не найден")
    return {"ok": True}


@app.get("/api/tasks/categories")
def list_task_categories(_: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Категории задач — нужны и доске (чипы), и панели управления."""
    return {"categories": tasks.all_categories(engine)}


@app.post("/api/tasks/categories")
async def create_task_category(request: Request,
                               _: dict[str, Any] = Depends(require_permission_csrf("tasks"))) -> dict[str, Any]:
    payload = await _read_json_object(request)
    if set(payload) - {"label", "color"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля категории")
    try:
        code = tasks.create_category(engine, payload.get("label"), payload.get("color"))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "code": code, "categories": tasks.all_categories(engine)}


@app.patch("/api/tasks/categories/{code}")
async def update_task_category(code: str, request: Request,
                               _: dict[str, Any] = Depends(require_permission_csrf("tasks"))) -> dict[str, Any]:
    payload = await _read_json_object(request)
    if set(payload) - {"label", "color"}:
        raise HTTPException(status_code=422, detail="Неизвестные поля категории")
    try:
        category = tasks.update_category(engine, code, payload.get("label"), payload.get("color"))
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "category": category, "categories": tasks.all_categories(engine)}


@app.delete("/api/tasks/categories/{code}")
async def delete_task_category(code: str,
                               _: dict[str, Any] = Depends(require_permission_csrf("tasks"))) -> dict[str, Any]:
    try:
        tasks.delete_category(engine, code)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "categories": tasks.all_categories(engine)}


def _task_filter(assignee: str, category: str | None) -> str | None:
    """Проверяет режим «Все/Мои/Общие» и категорию, возвращает код категории или None."""
    if assignee not in tasks.FILTERS:
        raise HTTPException(status_code=422, detail="Неизвестный режим выборки")
    if category not in (None, "all") and category != tasks.NO_CATEGORY and category not in tasks.category_keys(engine):
        raise HTTPException(status_code=422, detail="Неизвестная категория")
    return None if category in (None, "all") else category


def _with_permissions(items: list[dict[str, Any]], user: dict[str, Any]) -> list[dict[str, Any]]:
    """Право правки считает сервер — интерфейс только показывает результат."""
    for item in items:
        item["can_edit"] = tasks.can_edit(item, user)
    return items


@app.get("/api/tasks")
def list_tasks(assignee: str = "all", category: str | None = None,
               user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Актуальные задачи: общие, моя должность, лично мне и созданные мной."""
    tasks.auto_archive(engine)  # выполненные сами уезжают в архив через N дней
    code = _task_filter(assignee, category)
    return {
        "items": _with_permissions(tasks.list_active(engine, user, assignee, code), user),
        "counts": tasks.counts(engine, user, assignee),
        "categories": tasks.all_categories(engine),
        "can_manage_categories": access_roles.allows(user, "tasks"),
        "auto_archive_days": tasks.archive_after_days(),
    }


@app.get("/api/tasks/overview")
def tasks_overview(limit: int = 5,
                   user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Виджет «Обзор»: свежие задачи, которые касаются меня или моей должности."""
    limit = max(1, min(int(limit), 10))
    return {"items": _with_permissions(tasks.list_overview(engine, user, limit), user)}


@app.get("/api/tasks/archive")
def list_tasks_archive(assignee: str = "all", category: str | None = None,
                       user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Архив: выполненные и отменённые задачи по тем же правилам видимости."""
    code = _task_filter(assignee, category)
    return {
        "items": _with_permissions(tasks.list_archive(engine, user, assignee, code), user),
        "counts": tasks.counts(engine, user, assignee),
        "categories": tasks.all_categories(engine),
        "can_manage_categories": access_roles.allows(user, "tasks"),
    }


@app.get("/api/tasks/assignees")
def task_assignees(_: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Справочник адресации: должности и активные сотрудники."""
    return tasks.assignees(engine)


@app.post("/api/tasks")
async def create_task(request: Request, user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    """Новая задача: категория, мета-бейджи и адресация (Все / Должность / Сотрудник)."""
    payload = await _read_json_object(request)
    allowed = {"title", "description", "category_code", "status", "priority", "meta_info",
               "due_date", "due_time",
               "assignee_type", "assignee_role", "assignee_user_id"}
    if set(payload) - allowed:
        raise HTTPException(status_code=422, detail="Неизвестные поля задачи")
    try:
        task_id = tasks.create_task(engine, user, payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "id": task_id,
            "task": _with_permissions([tasks.get_task(engine, task_id)], user)[0],
            "counts": tasks.counts(engine, user, "all")}


@app.patch("/api/tasks/{task_id}")
async def update_task(task_id: int, request: Request,
                      user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    """Правка задачи: поля, перенос/порядок, архив и возврат из Undo-удаления."""
    payload = await _read_json_object(request)
    allowed = {"title", "description", "category_code", "status", "priority", "meta_info",
               "due_date", "due_time",
               "assignee_type", "assignee_role", "assignee_user_id", "before_id", "is_deleted"}
    if set(payload) - allowed:
        raise HTTPException(status_code=422, detail="Неизвестные поля задачи")
    if "is_deleted" in payload and payload.get("is_deleted") is not False:
        raise HTTPException(status_code=422, detail="Удаление выполняется через DELETE")
    try:
        task = tasks.update_task(engine, task_id, user, payload)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "task": _with_permissions([task], user)[0],
            "counts": tasks.counts(engine, user, "all")}


@app.delete("/api/tasks/{task_id}")
async def delete_task(task_id: int, permanent: bool = False,
                      user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
    """Мягкое удаление (окно Undo) либо окончательное удаление архивной задачи."""
    try:
        task = tasks.delete_task(engine, task_id, user, permanent)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "task": _with_permissions([task], user)[0],
            "counts": tasks.counts(engine, user, "all")}


@app.get("/api/users")
def list_users(manager: dict[str, Any] = Depends(require_permission("team_access"))):
    """Сотрудники с должностями, заявками на регистрацию и статусом входа (без открытых кодов)."""
    with engine.connect() as connection:
        users = connection.execute(text("""
            SELECT u.id, u.name, u.display_name, u.avatar_rev, u.iiko_id, u.phone,
                   u.telegram_username, u.role, u.is_active, u.telegram_id,
                   u.registered_at,
                   (CASE WHEN u.access_code_hash IS NOT NULL AND u.access_code_hash != '' THEN 1 ELSE 0 END) AS has_access_code,
                   u.iiko_uuid, u.iiko_role_name,
                   COALESCE(r.title, u.role) AS role_title
            FROM users u
            LEFT JOIN role_access_config r ON r.role_key = u.role
            ORDER BY CASE WHEN u.role = :pending THEN 0 ELSE 1 END,
                     u.registered_at DESC,
                     u.is_active DESC,
                     COALESCE(u.display_name, u.name) COLLATE NOCASE
        """), {"pending": access_roles.PENDING_ROLE}).mappings().all()
        roles_map = access_roles.user_roles_map(connection)
        bio_map = webauthn.credentials_count_map(connection)
    role_names = {**access_roles.labels(), access_roles.PENDING_ROLE: "Ожидает доступа"}
    is_full_admin = access_roles.allows(manager, "admin")
    admin_min_level = access_roles.min_level("admin")
    result = []
    for user in users:
        uid = int(user["id"])
        roles = roles_map.get(uid) or []
        if not roles and user["role"] and user["role"] != access_roles.PENDING_ROLE:
            # Совсем старые аккаунты: назначения ещё нет, берём основную должность.
            key = str(user["role"])
            roles = [{"key": key, "title": role_names.get(key, key),
                      "level": access_roles.level_of(key),
                      "is_active": key in access_roles.role_keys()}]
        access_pending = user["role"] == access_roles.PENDING_ROLE
        access_level = max((item["level"] for item in roles), default=0)
        can_manage = is_full_admin or access_pending or access_level < admin_min_level
        result.append({
            "id": uid,
            "name": user["name"],
            "display_name": user["display_name"],
            "avatar_rev": int(user["avatar_rev"] or 0),
            "iiko_id": user["iiko_id"],
            "phone": user["phone"] or "",
            "telegram_username": user["telegram_username"],
            "role": user["role"],
            "is_active": int(user["is_active"] or 0),
            "telegram_id": user["telegram_id"],
            "registered_at": user["registered_at"] or "",
            "has_access_code": bool(user["has_access_code"]),
            "biometrics_count": int(bio_map.get(uid, 0)),
            "iiko_uuid": user["iiko_uuid"],
            # Должность в iiko (модуль `iiko_sync`): название — для карточки в
            # «Команде», `iiko_linked` — связан ли сотрудник с карточкой iiko.
            "iiko_role_name": user["iiko_role_name"] or "",
            "iiko_linked": bool(user["iiko_uuid"]),
            "roles": roles,
            "role_name": roles[0]["title"] if roles else role_names.get(user["role"], user["role"]),
            "role_title": user["role_title"],
            "access_level": access_level,
            "role_active": any(item["is_active"] for item in roles),
            "access_pending": access_pending,
            "can_manage": bool(can_manage),
        })
    return result


def _validate_user_payload(payload: Any, partial: bool = False) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Ожидался объект пользователя")
    allowed = {"name", "iiko_id", "phone", "telegram_username", "role", "roles", "is_active"}
    unknown = set(payload) - allowed
    if unknown:
        raise HTTPException(status_code=422, detail=f"Переданы неизвестные поля: {', '.join(sorted(unknown))}")
    values = dict(payload)
    if not partial or "name" in values:
        name = str(values.get("name", "")).strip()
        if not name or len(name) > 100:
            raise HTTPException(status_code=422, detail="Имя должно содержать от 1 до 100 символов")
        values["name"] = name
    # Должности: `roles` — список (их может быть несколько), `role` — прежний формат
    # с одной должностью. Проверяем по справочнику: он же источник списка в интерфейсе.
    roles: list[str] | None = None
    if "roles" in values:
        raw = values.pop("roles")
        if not isinstance(raw, list):
            raise HTTPException(status_code=422, detail="Должности должны быть списком")
        roles = [str(item or "").strip() for item in raw]
        roles = [item for item in roles if item]
        if len(set(roles)) != len(roles):
            raise HTTPException(status_code=422, detail="Должности не должны повторяться")
    if "role" in values:
        role = str(values.pop("role") or "").strip()
        if roles is None:
            roles = [role] if role else []
    if roles is not None:
        if not roles:
            raise HTTPException(status_code=422, detail="У сотрудника должна быть хотя бы одна должность")
        known = set(access_roles.role_keys(active_only=False))
        bad = [key for key in roles if key not in known]
        if bad:
            raise HTTPException(status_code=422, detail=f"Неизвестная должность: {', '.join(bad)}")
        values["roles"] = roles
    elif not partial:
        raise HTTPException(status_code=422, detail="Укажите должность сотрудника")
    if "iiko_id" in values:
        try:
            values["iiko_id"] = int(values["iiko_id"]) if values["iiko_id"] not in (None, "") else None
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail="Iiko ID должен быть числом") from error
    if "phone" in values:
        raw_phone = values["phone"]
        if raw_phone is None or not str(raw_phone).strip():
            values["phone"] = None
        else:
            try:
                values["phone"] = access_code.normalize_phone(raw_phone)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
    if "telegram_username" in values:
        try:
            values["telegram_username"] = access_code.normalize_telegram(values["telegram_username"])
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    if "is_active" in values:
        if not isinstance(values["is_active"], bool):
            raise HTTPException(status_code=422, detail="Статус активности должен быть булевым")
        values["is_active"] = int(values["is_active"])
    return values


def _assert_can_manage_roles(manager: dict[str, Any], roles: list[str]) -> None:
    """Уровень 3 не может назначать должности уровня 4 (супер-пользователя)."""
    if access_roles.allows(manager, "admin"):
        return
    admin_level = access_roles.min_level("admin")
    if any(access_roles.level_of(key) >= admin_level for key in roles):
        raise HTTPException(
            status_code=403,
            detail="Назначение должностей уровня 4 доступно только супер-пользователю",
        )


def _assert_can_manage_target(manager: dict[str, Any], connection: Any, user_id: int, current_role: str) -> None:
    """Уровень 3 не может изменять, блокировать или сбрасывать код сотрудникам уровня 4."""
    if access_roles.allows(manager, "admin"):
        return
    roles = access_roles.roles_of(connection, user_id)
    if not roles and current_role and current_role != access_roles.PENDING_ROLE:
        roles = [current_role]
    if access_roles.user_level(roles) >= access_roles.min_level("admin"):
        raise HTTPException(
            status_code=403,
            detail="Управлять учётной записью уровня 4 может только супер-пользователь",
        )


def _grant_base_xp(connection: Any, user_id: int, role: str) -> int:
    """Базовый опыт при назначении должности — политика связки двух доменов.

    Живёт в `app.py`, а не в `gamification`/`access_roles`: геймификация не знает
    про уровни доступа, справочник должностей — про опыт. Порог и сумму
    настраивают в панели управления (модуль «Развитие»).
    """
    amount = int(modules.setting("development", "BASE_XP_AMOUNT", 0) or 0)
    min_level = int(modules.setting("development", "BASE_XP_MIN_LEVEL", 0) or 0)
    if amount <= 0 or access_roles.level_of(role) < min_level:
        return 0
    return gamification.grant_base_xp(connection, user_id, amount)


def _backfill_base_xp() -> int:
    """Одноразовая (идемпотентная) выдача базового опыта активным должностям.

    Список сотрудников считаем здесь: справочник должностей знает уровни, а
    геймификация получает готовые id и сумму.
    """
    amount = int(modules.setting("development", "BASE_XP_AMOUNT", 0) or 0)
    min_level = int(modules.setting("development", "BASE_XP_MIN_LEVEL", 0) or 0)
    if amount <= 0:
        return 0
    roles = [key for key in access_roles.role_keys() if access_roles.level_of(key) >= min_level]
    if not roles:
        return 0
    placeholders = ", ".join(f":role_{index}" for index in range(len(roles)))
    params = {f"role_{index}": key for index, key in enumerate(roles)}
    with engine.connect() as connection:
        ids = connection.execute(text(f"""
            SELECT id FROM users WHERE is_active = 1 AND role IN ({placeholders})
        """), params).scalars().all()
    return gamification.backfill_base_xp(engine, ids, amount)


@app.post("/api/users")
async def create_user(request: Request, manager: dict[str, Any] = Depends(require_permission_csrf("team_access"))):
    values = _validate_user_payload(await request.json())
    roles = values.pop("roles")
    _assert_can_manage_roles(manager, roles)
    values.setdefault("iiko_id", None)
    values.setdefault("phone", None)
    values.setdefault("telegram_username", None)
    # Пользователь создаётся с основной должностью, затем список должностей
    # записывается целиком: `set_user_roles` сам выберет основную по справочнику.
    values["role"] = roles[0]
    with engine.begin() as connection:
        try:
            result = connection.execute(
                text("""
                    INSERT INTO users (name, iiko_id, phone, telegram_username, avatar_rev, role, is_active)
                    VALUES (:name, :iiko_id, :phone, :telegram_username, 0, :role, 1)
                """),
                values,
            )
        except IntegrityError as error:
            raise HTTPException(status_code=409, detail="Iiko ID, телефон или Telegram username уже используется") from error
        new_user_id = int(result.lastrowid)
        primary = access_roles.set_user_roles(connection, new_user_id, roles)
        # Должность выше настроенного порога сразу даёт базовый опыт: не нужно
        # помнить о дополнительном действии (политика — `_grant_base_xp`).
        _grant_base_xp(connection, new_user_id, primary[0])
    # id возвращаем, чтобы интерфейс сразу дописал нормо-часы новому сотруднику.
    return {"ok": True, "id": new_user_id}


@app.patch("/api/users/{user_id}")
async def update_user(user_id: int, request: Request, manager: dict[str, Any] = Depends(require_permission_csrf("team_access"))):
    payload = await request.json()
    reset_code = bool(isinstance(payload, dict) and payload.pop("reset_code", False))
    values = _validate_user_payload(payload, partial=True)
    roles = values.pop("roles", None)
    if roles is not None:
        _assert_can_manage_roles(manager, roles)
    if not values and roles is None and not reset_code:
        raise HTTPException(status_code=422, detail="Нет полей для обновления")

    became_active_staff = False
    with engine.begin() as connection:
        current_user = connection.execute(
            text("SELECT role, is_active FROM users WHERE id = :user_id"), {"user_id": user_id}
        ).mappings().first()
        if not current_user:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        _assert_can_manage_target(manager, connection, user_id, str(current_user["role"] or ""))

        was_pending = current_user["role"] == access_roles.PENDING_ROLE
        if was_pending and roles is not None and "is_active" not in values:
            values["is_active"] = 1

        assignments = ", ".join(f"{key} = :{key}" for key in values)
        has_fields = bool(assignments)
        params = {**values, "user_id": user_id}

        # Основная должность — первая в списке (порядок задаёт справочник).
        target_role = roles[0] if roles else current_user["role"]
        target_active = values.get("is_active", current_user["is_active"])
        if target_role == access_roles.PENDING_ROLE and target_active:
            raise HTTPException(status_code=400, detail="Назначьте должность до выдачи доступа")

        admins_before = access_roles.admin_user_count(connection)
        try:
            if has_fields:
                result = connection.execute(
                    text(f"UPDATE users SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = :user_id"),
                    params,
                )
                if result.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Пользователь не найден")
        except IntegrityError as error:
            raise HTTPException(status_code=409, detail="Iiko ID, телефон или Telegram username уже используется") from error
        if roles is not None:
            access_roles.set_user_roles(connection, user_id, roles)
        if admins_before and not access_roles.admin_user_count(connection):
            raise HTTPException(status_code=400, detail="Нельзя убрать последнего супер-пользователя")
        if roles and target_active:
            _grant_base_xp(connection, user_id, target_role)
        became_active_staff = was_pending and target_role != access_roles.PENDING_ROLE and bool(target_active)

    if became_active_staff:
        notifications.mark_entity_read_all(engine, "registration_request", user_id)
    if reset_code:
        access_code.reset_user_credentials(engine, user_id)
        return {"ok": True, "code_reset": True}
    return {"ok": True}


@app.delete("/api/users/{user_id}")
def delete_pending_user(user_id: int, manager: dict[str, Any] = Depends(require_permission_csrf("team_access"))):
    """Отклоняет и удаляет неактивную заявку на регистрацию."""
    with engine.begin() as connection:
        current_user = connection.execute(
            text("SELECT role, is_active FROM users WHERE id = :id"), {"id": user_id}
        ).mappings().first()
        if not current_user:
            raise HTTPException(status_code=404, detail="Заявка не найдена")
        if current_user["role"] != access_roles.PENDING_ROLE or int(current_user["is_active"] or 0):
            raise HTTPException(status_code=409, detail="Удалять можно только неактивные заявки на регистрацию")
        connection.execute(text("UPDATE web_login_attempts SET user_id = NULL WHERE user_id = :id"), {"id": user_id})
        connection.execute(text("DELETE FROM user_roles WHERE user_id = :id"), {"id": user_id})
        connection.execute(text("DELETE FROM user_webauthn_credentials WHERE user_id = :id"), {"id": user_id})
        connection.execute(text("DELETE FROM notifications WHERE user_id = :id"), {"id": user_id})
        connection.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
    notifications.mark_entity_read_all(engine, "registration_request", user_id)
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Развитие: уровень, ветки навыков и оценки
#
# Уровень считается по сумме хард-веток (сенсорика, молоко, стандарты); ветка
# «Команда» копится параллельно и на бейдж не влияет. Оценки ставит право
# `quality_cleanliness` (чистота) и `quality_full` (напитки, правка оценок);
# уровень 0 видит расписание и свой прогресс без права правок.
# --------------------------------------------------------------------------- #

# Наборы «кто оценивает» и «кого оценивают» задаёт таблица прав
# (`bot/web/access_roles.py`): в коде остаются только имена прав.


def _can_evaluate(user: dict[str, Any]) -> bool:
    """Право ставить оценки: «порядок и чистота» — уровень 2 и выше."""
    return access_roles.allows(user, "quality_cleanliness")


def _is_evaluated(user_or_role: Any) -> bool:
    """Кого оценивают в контроле качества: должности ниже полного контроля."""
    return access_roles.is_evaluated(user_or_role)


def _optional_reference_id(payload: dict[str, Any], key: str) -> int | None:
    """Необязательный id справочника: None, если не передан, иначе целое > 0."""
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise HTTPException(status_code=422, detail="Некорректная ссылка на справочник")
    return value


def _require_active_reference(connection, table: str, ref_id: int | None, label: str) -> None:
    """Проверяет, что запись справочника существует и активна (`is_active = 1`)."""
    if ref_id is None:
        return
    found = connection.execute(
        text(f"SELECT 1 FROM {table} WHERE id = :id AND is_active = 1"), {"id": ref_id}
    ).first()
    if not found:
        raise HTTPException(status_code=422, detail=f"{label} не найден или отключён")


# Торговые точки живут в БД (bot/web/work_points.py): проверка ниже идёт по
# активному справочнику, а в payload принимаются и код, и короткий alias.


def _optional_text(payload: dict[str, Any], key: str, limit: int = 2000) -> str | None:
    """Необязательное текстовое поле: None, если не передано/пусто, иначе строка."""
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail="Ожидалась строка")
    cleaned = value.strip()
    return cleaned[:limit] or None


def _validate_param_scores(scores: Any, allowed: set[str]) -> dict[str, float]:
    """Проверяет оценки по параметрам: известные коды, шаг 0.5, диапазон [0, 5]."""
    if not isinstance(scores, dict) or not scores:
        raise HTTPException(status_code=422, detail="Нужна хотя бы одна оценка")
    if set(scores) - allowed:
        raise HTTPException(status_code=422, detail="Неизвестный параметр оценки")
    parsed: dict[str, float] = {}
    for code, value in scores.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise HTTPException(status_code=422, detail="Оценка должна быть числом")
        # Округляем до шага 0.5: селектор в интерфейсе даёт ровно такие значения,
        # но API не должно зависеть от аккуратности клиента.
        number = round(float(value) * 2) / 2
        if number < 0 or number > 5:
            raise HTTPException(status_code=422, detail="Оценка должна быть от 0 до 5")
        parsed[code] = number
    return parsed


def _cleanliness_employee_ids(connection, payload: dict[str, Any], point: str | None) -> list[int]:
    """Кому начислить оценку чистоты: явный список или все на смене точки.

    Если `employee_ids` не передан — берём активных бариста выбранной точки по
    графику на текущий момент (это ровно тот список, что показывает шаг
    «авто-бариста»). Каждый id проверяем на активность и право быть оценённым.
    """
    raw = payload.get("employee_ids")
    if raw is None:
        if not point:
            raise HTTPException(status_code=422, detail="Укажите торговую точку")
        active = active_staff(engine, point, None)
        candidates = [int(person["id"]) for person in active if _is_evaluated(person["role"])]
    else:
        if not isinstance(raw, list):
            raise HTTPException(status_code=422, detail="Некорректный список сотрудников")
        candidates = []
        for value in raw:
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise HTTPException(status_code=422, detail="Некорректный список сотрудников")
            candidates.append(value)
    if not candidates:
        raise HTTPException(status_code=422, detail="Нет сотрудников для оценки")

    employee_ids: list[int] = []
    for candidate in candidates:
        row = connection.execute(
            text("SELECT role, is_active FROM users WHERE id = :id"), {"id": candidate}
        ).mappings().first()
        if not row or not row["is_active"] or not _is_evaluated(row["role"]):
            raise HTTPException(status_code=422, detail="Сотрудник недоступен для оценки")
        if candidate not in employee_ids:
            employee_ids.append(candidate)
    return employee_ids


@app.get("/api/dashboard/me")
def my_progress(user: dict[str, Any] = Depends(require_user)):
    """Свой прогресс: уровень аккаунта, ветки и последние оценки."""
    return gamification.dashboard_me(engine, user["id"])


@app.get("/api/evaluations/photos/{filename}")
def evaluation_photo(filename: str, _: dict[str, Any] = Depends(require_user)):
    # Имя приходит из URL, поэтому пропускаем только собственный формат:
    # FileResponse не должен получить путь за пределами каталога фото.
    if not gamification.PHOTO_FILENAME_RE.match(filename):
        raise HTTPException(status_code=404, detail="Фото не найдено")
    path = gamification.photo_path(filename)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Фото не найдено")
    return FileResponse(
        path,
        media_type="image/webp",
        headers={"Cache-Control": "private, max-age=31536000"},
    )


@app.post("/api/evaluations/photo")
async def upload_evaluation_photo(request: Request, user: dict[str, Any] = Depends(require_csrf)):
    """Тело запроса — сам файл изображения (без multipart). Шаг перед оценкой."""
    if not _can_evaluate(user):
        raise HTTPException(status_code=403, detail="Оценивать может право «порядок и чистота»")
    data = await request.body()
    if not data or len(data) > gamification.MAX_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="Файл пустой или больше 8 МБ")
    url = await run_in_threadpool(gamification.store_photo, data)
    if not url:
        raise HTTPException(status_code=422, detail="Не удалось прочитать изображение")
    return {"ok": True, "url": url}


@app.get("/api/shifts/active-staff")
def shifts_active_staff(point: str, timestamp: str | None = None,
                        _: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Бариста на смене в точке `point` в момент `timestamp` (ISO, по умолчанию — сейчас)."""
    try:
        # Принимаем и код (`uya`), и старый alias (`УЯ`) — кеш клиента мог
        # сохранить точки до миграции на коды.
        point = work_points.normalize_point(engine, point)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    when = None
    if timestamp:
        try:
            when = datetime.fromisoformat(timestamp)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="Некорректное время") from error
    staff = active_staff(engine, point, when)
    active = [person for person in staff if _is_evaluated(person["role"])]
    return {"point": point, "active": active, "found": len(active)}


@app.post("/api/evaluations")
async def create_evaluation(request: Request, evaluator: dict[str, Any] = Depends(require_csrf)):
    """Оценка напитка или заведения (порядок и чистота).

    Напиток оценивается по гранулярным параметрам категории; чистота — одной
    сессией, опыт за которую начисляется всем бариста на смене точки.

    Права: чистоту и порядок ведёт право «порядок и чистота» (уровень 2),
    напитки — право «полный контроль качества» (уровень 3).
    """
    if not _can_evaluate(evaluator):
        raise HTTPException(status_code=403, detail="Оценивать может право «порядок и чистота»")
    payload = await _read_json_object(request)
    evaluation_type = payload.get("evaluation_type") or "drink"
    if evaluation_type not in {"drink", "cleanliness"}:
        raise HTTPException(status_code=422, detail="Неизвестный тип оценки")
    if evaluation_type == "drink" and not access_roles.allows(evaluator, "quality_full"):
        raise HTTPException(status_code=403, detail="Напитки оценивает право «полный контроль качества»")
    point = payload.get("point")
    try:
        point = work_points.normalize_point(engine, point, allow_none=True)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    photo_url = payload.get("photo_url")
    if photo_url is not None and not (isinstance(photo_url, str) and gamification.PHOTO_URL_RE.match(photo_url)):
        raise HTTPException(status_code=422, detail="Некорректная ссылка на фото")
    comment = _optional_text(payload, "comment")
    mentor_comment = _optional_text(payload, "mentor_comment")

    if evaluation_type == "cleanliness":
        with engine.connect() as connection:
            employee_ids = _cleanliness_employee_ids(connection, payload, point)
        with engine.begin() as connection:
            allowed = {code for code, *_ in gamification.CLEANLINESS_PARAMS}
            scores = _validate_param_scores(payload.get("scores"), allowed)
            return_result = gamification.apply_cleanliness_evaluation(
                connection, int(evaluator["id"]), employee_ids, scores,
                shift_point=point, photo_url=photo_url, comment=comment,
                mentor_comment=mentor_comment,
            )
        _notify_quality_evaluation(evaluator, employee_ids, return_result, "cleanliness")
        return return_result

    employee_id = payload.get("employee_id")
    if isinstance(employee_id, bool) or not isinstance(employee_id, int):
        raise HTTPException(status_code=422, detail="Не указан сотрудник")
    # Необязательная привязка к справочникам базы знаний: конкретный напиток
    # и/или зерно. Категория берётся из карточки напитка (или из payload).
    drink_id = _optional_reference_id(payload, "drink_id")
    bean_id = _optional_reference_id(payload, "bean_id")
    category = payload.get("category")
    if category is not None and not isinstance(category, str):
        raise HTTPException(status_code=422, detail="Некорректная категория напитка")

    with engine.begin() as connection:
        employee = connection.execute(
            text("SELECT id, role, is_active FROM users WHERE id = :id"), {"id": employee_id}
        ).mappings().first()
        if not employee or not employee["is_active"]:
            raise HTTPException(status_code=404, detail="Сотрудник не найден или отключён")
        if employee["role"] not in access_roles.role_keys(active_only=False):
            raise HTTPException(status_code=400, detail="Оценивать можно только сотрудников")
        if int(employee["id"]) == int(evaluator["id"]):
            raise HTTPException(status_code=400, detail="Нельзя оценить самого себя")
        _require_active_reference(connection, "menu_drinks", drink_id, "Напиток")
        _require_active_reference(connection, "coffee_beans", bean_id, "Зерно")
        if drink_id is not None:
            row = connection.execute(
                text("SELECT category FROM menu_drinks WHERE id = :id"), {"id": drink_id}
            ).first()
            if row:
                category = row[0]
        spec = gamification.params_for_category(category)
        scores = _validate_param_scores(payload.get("scores"), {code for code, *_ in spec})
        return_result = gamification.apply_drink_evaluation(
            connection, int(evaluator["id"]), int(employee_id), category, scores,
            photo_url=photo_url, drink_id=drink_id, bean_id=bean_id,
            shift_point=point, comment=comment, mentor_comment=mentor_comment,
        )
    _notify_quality_evaluation(evaluator, [int(employee_id)], return_result, "drink")
    return return_result


@app.get("/api/evaluations/options")
def evaluation_options(_: dict[str, Any] = Depends(require_user)):
    """Активные напитки и зерно для судейского листа (из базы знаний)."""
    return gamification.evaluation_options(engine)


@app.get("/api/evaluations/drinks")
def evaluation_drinks(_: dict[str, Any] = Depends(require_user)):
    """Активные напитки по частоте оценок: `top` (чипы) и `all` (селект)."""
    return gamification.drinks_for_evaluation(engine)


@app.get("/api/evaluations/sessions")
def evaluation_sessions(request: Request, limit: int = 10, offset: int = 0,
                        user: dict[str, Any] = Depends(require_user)):
    """Страница сессий контроля качества (по 10).

    Право «порядок и чистота» (уровень 2 и выше) видит всю команду; остальные —
    только свои сессии, чтобы читать детальную оценку и пояснения. Область
    видимости вычисляется на сервере, поэтому запросить чужие оценки нельзя. В
    режиме предпросмотра управляющий видит только свои сессии.
    """
    can_review = access_roles.allows(user, "quality_cleanliness")
    preview_active = bool(
        access_roles.allows(user, "admin")
        and request.cookies.get(PREVIEW_COOKIE) == str(PREVIEW_LEVEL)
    )
    if preview_active:
        can_review = PREVIEW_LEVEL >= access_roles.min_level("quality_cleanliness")
    employee_id = None if can_review else int(user["id"])
    return gamification.evaluation_sessions(
        engine, limit=limit, offset=offset, employee_id=employee_id,
    )


@app.patch("/api/evaluations/{evaluation_id}")
async def update_evaluation_route(evaluation_id: int, request: Request,
                                  evaluator: dict[str, Any] = Depends(require_permission_csrf("quality_full"))):
    """Правка уже сохранённой оценки задним числом.

    Разрешены баллы, комментарии, фото, а для напитка — ещё напиток и зерно.
    Дополнительно можно сменить сотрудника (`employee_id`) и дату оценки
    (`created_at`); тип оценки фиксирован, XP и баланс веток пересчитываются.
    Изменять оценки может право «полный контроль качества» (`quality_full`).
    """
    if not access_roles.allows(evaluator, "quality_full"):
        raise HTTPException(status_code=403, detail="Изменять оценки может право «полный контроль качества»")
    payload = await _read_json_object(request)
    photo_url = payload.get("photo_url")
    if photo_url is not None and not (isinstance(photo_url, str) and gamification.PHOTO_URL_RE.match(photo_url)):
        raise HTTPException(status_code=422, detail="Некорректная ссылка на фото")
    comment = _optional_text(payload, "comment")
    mentor_comment = _optional_text(payload, "mentor_comment")

    new_employee_id = payload.get("employee_id")
    if new_employee_id is not None and (
        isinstance(new_employee_id, bool) or not isinstance(new_employee_id, int) or new_employee_id <= 0
    ):
        raise HTTPException(status_code=422, detail="Некорректный сотрудник")

    raw_created_at = payload.get("created_at")
    created_at = None
    if raw_created_at is not None:
        if not isinstance(raw_created_at, str):
            raise HTTPException(status_code=422, detail="Некорректная дата оценки")
        try:
            created_at = datetime.fromisoformat(raw_created_at).replace(microsecond=0)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="Некорректная дата оценки") from error

    with engine.begin() as connection:
        existing = connection.execute(
            text("SELECT evaluation_type FROM evaluations WHERE id = :id"),
            {"id": evaluation_id},
        ).mappings().first()
        if not existing:
            raise HTTPException(status_code=404, detail="Оценка не найдена")

        if new_employee_id is not None:
            employee = connection.execute(
                text("SELECT role, is_active FROM users WHERE id = :id"), {"id": new_employee_id}
            ).mappings().first()
            if not employee or not employee["is_active"]:
                raise HTTPException(status_code=404, detail="Сотрудник не найден или отключён")
            if not _is_evaluated(employee["role"]):
                raise HTTPException(status_code=400, detail="Оценивать можно только сотрудников")
            if int(new_employee_id) == int(evaluator["id"]):
                raise HTTPException(status_code=400, detail="Нельзя оценить самого себя")

        if existing["evaluation_type"] == "cleanliness":
            allowed = {code for code, *_ in gamification.CLEANLINESS_PARAMS}
            scores = _validate_param_scores(payload.get("scores"), allowed)
            try:
                return gamification.update_evaluation(
                    connection, evaluation_id, evaluator_id=int(evaluator["id"]),
                    category=None, scores=scores, photo_url=photo_url,
                    comment=comment, mentor_comment=mentor_comment,
                    employee_id=new_employee_id, created_at=created_at,
                )
            except ValueError as error:
                raise HTTPException(status_code=404, detail=str(error)) from error

        drink_id = _optional_reference_id(payload, "drink_id")
        bean_id = _optional_reference_id(payload, "bean_id")
        category = payload.get("category")
        if category is not None and not isinstance(category, str):
            raise HTTPException(status_code=422, detail="Некорректная категория напитка")
        _require_active_reference(connection, "menu_drinks", drink_id, "Напиток")
        _require_active_reference(connection, "coffee_beans", bean_id, "Зерно")
        if drink_id is not None:
            row = connection.execute(
                text("SELECT category FROM menu_drinks WHERE id = :id"), {"id": drink_id}
            ).first()
            if row:
                category = row[0]
        spec = gamification.params_for_category(category)
        scores = _validate_param_scores(payload.get("scores"), {code for code, *_ in spec})
        try:
            return gamification.update_evaluation(
                connection, evaluation_id, evaluator_id=int(evaluator["id"]),
                category=category, scores=scores, photo_url=photo_url,
                comment=comment, mentor_comment=mentor_comment,
                drink_id=drink_id, bean_id=bean_id,
                employee_id=new_employee_id, created_at=created_at,
            )
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error


@app.delete("/api/evaluations/{evaluation_id}")
async def delete_evaluation_route(evaluation_id: int,
                                  evaluator: dict[str, Any] = Depends(require_permission_csrf("quality_full"))):
    """Удаление оценки с откатом начисленного по ней опыта.

    Опыт не пропадает бесследно: в append-only логе `xp_transactions` пишутся
    компенсирующие транзакции, а баланс веток синхронно уменьшается. Удаление —
    право «полный контроль качества» (`quality_full`).
    """
    if not access_roles.allows(evaluator, "quality_full"):
        raise HTTPException(status_code=403, detail="Удалять оценки может право «полный контроль качества»")
    with engine.begin() as connection:
        try:
            return gamification.delete_evaluation(
                connection, evaluation_id, evaluator_id=int(evaluator["id"]),
            )
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/evaluations/analytics")
def evaluation_analytics(_: dict[str, Any] = Depends(require_permission("analytics"))):
    """Аналитика оценок для полного контроля: агрегаты команды без средних по бариста."""
    return gamification.evaluation_analytics(engine)


# --- Аналитика команды и качества (дашборд «Аналитика команды») --------------- #

@app.get("/api/reports/team-overview")
def analytics_team_overview(days: int = 30, _: dict[str, Any] = Depends(require_permission("analytics"))):
    """Тепловая карта навыков команды: средние по веткам, активность и охват."""
    return analytics.team_overview(engine, days)


@app.get("/api/reports/drinks-quality")
def analytics_drinks_quality(days: int = 30, _: dict[str, Any] = Depends(require_permission("analytics"))):
    """Зоны риска по напиткам, проблемные параметры и чистота по точкам."""
    return analytics.drinks_quality(engine, days)


@app.get("/api/reports/shifts-report")
async def analytics_shifts_report(
    year: int,
    month: int,
    _: dict[str, Any] = Depends(require_permission("analytics")),
):
    """Выработка часов по точкам УЯ/ДЕ и связка с качеством за месяц."""
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        raise HTTPException(status_code=422, detail="Некорректный месяц")
    return await run_in_threadpool(analytics.shifts_report, engine, year, month)


@app.get("/api/analytics/shortage-distribution")
async def analytics_shortage_distribution(
    year: int,
    month: int,
    _: dict[str, Any] = Depends(require_permission("analytics")),
):
    """Доли смен сотрудников по точкам за месяц — база для расчёта недостачи."""
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        raise HTTPException(status_code=422, detail="Некорректный месяц")
    return await run_in_threadpool(analytics.shortage_distribution, engine, year, month)


@app.get("/api/achievements/manage")
def manage_achievements(_: dict[str, Any] = Depends(require_permission("achievements"))):
    """Список ачивок для панели развития: активные и выключенные."""
    return gamification.manage_achievements(engine)


@app.post("/api/achievements/manage", status_code=201)
async def create_achievement(request: Request, _: dict[str, Any] = Depends(require_permission_csrf("achievements"))):
    """Создание ачивки с сырым JSON-правилом (`rule_payload`)."""
    payload = await _read_json_object(request)
    try:
        return gamification.create_achievement(engine, payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


# --------------------------------------------------------------------------- #
# Истории гостей
#
# Публичная страница живёт по прямой ссылке /stories. В интерфейсе сотрудников
# на неё нет ни одной ссылки: страница для гостей, а не для команды.
# Модерация перенесена из отдельного прототипа в панель управления наставника и
# работает по обычной сессии сайта — приватный ключ Neft_moderation_key больше
# не нужен.
# --------------------------------------------------------------------------- #

def _guest_token(request: Request) -> str:
    return request.cookies.get(stories_service.GUEST_COOKIE) or ""


@app.get("/stories", response_class=HTMLResponse)
def stories_page(request: Request):
    return templates.TemplateResponse(
        request=request, name="stories.html",
        context={"project_name": work_points.project_name(engine)},
    )


@app.get("/stories/api/stories")
def stories_public_list():
    """Только опубликованные истории — для карусели.

    Вместе со списком отдаём настройки страницы (скорость автопрокрутки и
    лимит символов): клиент кэширует их в localStorage и в офлайне берёт оттуда.
    """
    return {
        "stories": stories_service.list_published(),
        "settings": stories_service.get_settings(),
    }


@app.post("/stories/api/stories", status_code=201)
async def stories_create(request: Request):
    """Приём новой истории. Публикуется только после модерации."""
    body = await _read_json_object(request)
    story, token = stories_service.create_story(body, _guest_token(request))
    response = JSONResponse({"ok": True, "id": story["id"]}, status_code=201)
    if token != _guest_token(request):
        # Кука «памяти гостя»: одно устройство — одна история.
        response.set_cookie(
            stories_service.GUEST_COOKIE,
            token,
            max_age=stories_service.GUEST_COOKIE_MAX_AGE,
            path=stories_service.GUEST_COOKIE_PATH,
            httponly=True,
            secure=os.getenv("WEB_COOKIE_SECURE", "0") == "1",
            samesite="lax",
        )
    return response


@app.get("/stories/api/me")
def stories_me(request: Request):
    """История текущего устройства, чтобы предложить её изменить."""
    story = stories_service.find_guest_story(_guest_token(request))
    return {
        "hasStory": story is not None,
        "story": stories_service.author_story(story) if story else None,
    }


@app.patch("/stories/api/stories/mine")
async def stories_update_mine(request: Request):
    """Правка своей истории. После изменения она снова уходит на модерацию."""
    body = await _read_json_object(request)
    return {"ok": True, "story": stories_service.update_my_story(body, _guest_token(request))}


@app.get("/stories/uploads/{filename}")
def stories_upload(filename: str):
    found = stories_service.read_upload(filename)
    if found is None:
        raise HTTPException(status_code=404, detail="Файл не найден")
    path, media_type = found
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/stories/moderation")
def stories_moderation_list(_: dict[str, Any] = Depends(require_permission("stories"))):
    """Все истории для панели модерации в личном кабинете."""
    return {
        "stories": stories_service.list_all(),
        "stats": stories_service.stats(),
        "settings": stories_service.get_settings(),
    }


# Важно: маршруты /order и /settings объявлены до /{story_id}, иначе FastAPI
# примет "order" и "settings" за идентификатор истории.


@app.patch("/api/stories/moderation/order")
async def stories_moderation_order(request: Request, _: dict[str, Any] = Depends(require_permission_csrf("stories"))):
    """Ручной порядок историй из панели модерации (drag-and-drop)."""
    body = await _read_json_object(request)
    stories_service.update_order(body.get("order") or [])
    return {
        "ok": True,
        "stories": stories_service.list_all(),
        "stats": stories_service.stats(),
    }


@app.patch("/api/stories/moderation/settings")
async def stories_moderation_settings(request: Request, _: dict[str, Any] = Depends(require_permission_csrf("stories"))):
    """Скорость автопрокрутки, лимит символов и ширина карточки истории."""
    body = await _read_json_object(request)
    settings = stories_service.update_settings(
        body.get("autoplay_ms"),
        body.get("max_text_length"),
        body.get("carousel_width"),
        body.get("carousel_width_auto"),
    )
    return {"ok": True, "settings": settings}


@app.patch("/api/stories/moderation/{story_id}")
async def stories_moderation_update(story_id: str, request: Request, _: dict[str, Any] = Depends(require_permission_csrf("stories"))):
    body = await _read_json_object(request)
    return {
        "ok": True,
        "story": stories_service.update_moderation_story(story_id, body),
        "stats": stories_service.stats(),
    }


@app.delete("/api/stories/moderation/{story_id}")
def stories_moderation_delete(story_id: str, _: dict[str, Any] = Depends(require_permission_csrf("stories"))):
    if not stories_service.delete_story(story_id):
        raise HTTPException(status_code=404, detail="История не найдена")
    return {"ok": True, "stats": stories_service.stats()}


# --- иконки и манифест: браузеры запрашивают их из корня сайта --------------- #

@app.get("/sw.js")
def service_worker():
    """Service Worker отдаём именно из корня: от пути зависит его область.

    Из /static/sw.js область была бы только /static/ и страницы он бы не
    перехватывал. Кешировать его нельзя — браузер должен проверять новую
    версию при каждом запуске, иначе обновление приложения «залипнет».
    """
    return FileResponse(
        BASE_DIR / "static" / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/site.webmanifest")
def web_manifest():
    """Манифест PWA собирается из настроек проекта, а не из статичного файла.

    Имя приложения меняется в панели управления, поэтому отдаём JSON каждый
    раз заново (`no-cache`). Иконки по-прежнему берутся из статичного файла.
    """
    try:
        data = json.loads((ICONS_DIR / "site.webmanifest").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    name = work_points.project_name(engine)
    data.update({
        "name": f"{name} · Quality Desk",
        "short_name": name,
        "description": f"Рабочее пространство кофейной команды {name}",
    })
    return JSONResponse(data, media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico")
def favicon():
    return FileResponse(ICONS_DIR / "favicon.ico", media_type="image/x-icon")


@app.get("/apple-touch-icon.png")
def apple_touch_icon():
    return FileResponse(ICONS_DIR / "apple-touch-icon.png", media_type="image/png")


__all__ = ["app"]
