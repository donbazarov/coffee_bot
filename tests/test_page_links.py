"""Самопроверка ссылок `@`, индекса поиска и rich-редактора анонсов.

Запускается без pytest — как обычный скрипт на временной базе SQLite:

    python tests/test_page_links.py

Проверяется:
1. `page_links.plain_text` на JSON-блоках Editor.js (header, paragraph с HTML,
   вложенный list, checklist, quote, table, image-only → «Фото»), Markdown и `@[...]`;
2. `page_links.truncate_safe` для `kb:` и `ann:`;
3. `page_links.repair_links` для живых и удалённых страниц БЗ и анонсов (включая
   валидность результирующего JSON Editor.js);
4. `announcements.create/update/get_for_user/search_link_targets` (кириллица без
   учёта регистра, ранжирование заголовок/категория/текст, проверка MAX_BODY);
5. `page_links.search_users` (коллизия имён → склеенный handle, исключение
   неактивных и сотрудников без активной должности);
6. HTTP-роуты через `TestClient(app)`: `GET /api/link-targets`,
   `POST/PATCH/GET /api/announcements`, `POST /api/kb/photos` (права уровня 2
   с `announcements` vs уровень 0).
"""

from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Изолируемся ДО импорта `bot.database.models` и `bot.web.app`: `bot.config`
# при импорте читает `.env` с override=True, поэтому подменяем настройки после него.
import bot.config  # noqa: E402

_TMP_DIR = Path(tempfile.mkdtemp(prefix="coffee-links-test-"))
_DB_PATH = _TMP_DIR / "test.db"
_PHOTOS_DIR = _TMP_DIR / "kb_photos"
_PHOTOS_DIR.mkdir(parents=True, exist_ok=True)

bot.config.BotConfig.database_url = "sqlite:///" + str(_DB_PATH).replace("\\", "/")
bot.config.BotConfig.telegram_outbound_enabled = False
os.environ["WEB_SESSION_SECRET"] = "selftest-secret-key"
os.environ["NEFT_KB_PHOTOS_DIR"] = str(_PHOTOS_DIR)
os.environ["ENCRYPTION_KEY"] = "St0wfNZ6vgoX8WjYyK9PXRRq4Gk6xZazmG85Z4EbyUw="

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402
from sqlalchemy import text  # noqa: E402

from bot.database.models import engine  # noqa: E402
from bot.web import access_roles, announcements, auth, knowledge_base, modules, page_links  # noqa: E402
from bot.web.app import app  # noqa: E402


def _cleanup() -> None:
    engine.dispose()
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup)


def _seed_roles_and_users() -> dict[str, int]:
    """Создаёт роли уровней 0/2/3 и набор пользователей, включая тёзок."""
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT OR REPLACE INTO role_access_config
                (role_key, title, access_level, description, is_active, sort_order)
            VALUES
                ('barista', 'Бариста', 0, '', 1, 10),
                ('senior', 'Старший смены', 2, '', 1, 20),
                ('mentor', 'Наставник', 3, '', 1, 30),
                ('disabled_role', 'Отключённая', 2, '', 0, 40)
        """))
        users = [
            ("Анна Смирнова", "Анна Смирнова", "anna_sm", "senior", 1),
            ("Анна Петрова", "Анна Петрова", "anna_pt", "barista", 1),
            ("Борис Волков", "Борис", "boris_v", "mentor", 1),
            ("Уволенный Иван", "Иван", "ivan_off", "barista", 0),
            ("Без Роли", "Без Роли", "norole", "disabled_role", 1),
        ]
        ids: dict[str, int] = {}
        for name, display_name, tg, role, is_active in users:
            res = connection.execute(text("""
                INSERT INTO users (name, display_name, telegram_username, role, avatar_rev, is_active, session_epoch)
                VALUES (:name, :display_name, :tg, :role, 0, :active, 0)
            """), {"name": name, "display_name": display_name, "tg": tg, "role": role, "active": is_active})
            uid = int(res.lastrowid)
            connection.execute(text("""
                INSERT OR IGNORE INTO user_roles (user_id, role_key) VALUES (:uid, :role)
            """), {"uid": uid, "role": role})
            ids[tg] = uid
    access_roles.refresh(engine)
    return ids


def test_plain_text_and_truncate() -> None:
    doc = {
        "time": 1,
        "blocks": [
            {"type": "header", "data": {"level": 2, "text": "Новое зерно &amp; <b>меню</b>"}},
            {"type": "paragraph", "data": {"text": "Читаем @[Бразилия](kb:12) и @[Собрание](ann:5)<br>Обязательно"}},
            {"type": "list", "data": {"style": "unordered", "items": [
                {"content": "Первый пункт", "items": [{"content": "Подпункт"}]},
            ]}},
            {"type": "checklist", "data": {"items": [{"text": "Проверить помол", "checked": True}]}},
            {"type": "quote", "data": {"text": "Без паники", "caption": "Наставник"}},
            {"type": "table", "data": {"content": [["Сорт", "Выход"], ["Эфиопия", "36 г"]]}},
        ],
    }
    plain = page_links.plain_text(json.dumps(doc, ensure_ascii=False))
    assert "Новое зерно & меню" in plain, plain
    assert "Читаем Бразилия и Собрание" in plain, plain
    assert "Первый пункт" in plain and "Подпункт" in plain, plain
    assert "Проверить помол" in plain, plain
    assert "Без паники" in plain and "Наставник" in plain, plain
    assert "Сорт · Выход" in plain and "Эфиопия · 36 г" in plain, plain
    assert "<" not in plain and "(kb:" not in plain and "(ann:" not in plain, plain

    image_only = json.dumps({"blocks": [{"type": "image", "data": {"url": "/api/kb/photos/abc.webp", "caption": ""}}]})
    assert page_links.plain_text(image_only) == "Фото"

    md = "[color:#ff0000]**Важно**[/color] `код` [center]@[Пост](ann:9)[/center]"
    assert page_links.plain_text(md) == "Важно код Пост"

    prefix = "Смотри "
    ann_marker = "@[Длинный анонс](ann:42)"
    kb_marker = "@[Статья](kb:7)"
    assert page_links.truncate_safe(prefix + ann_marker, len(prefix) + 10) == prefix
    assert page_links.truncate_safe(prefix + kb_marker, len(prefix) + 5) == prefix
    assert page_links.truncate_safe(prefix + ann_marker, len(prefix + ann_marker)) == prefix + ann_marker


def test_repair_links_and_announcements(users: dict[str, int]) -> None:
    page_id = knowledge_base.create_page(engine, users["boris_v"], {
        "title": "Настройка помола",
        "category": "wiki",
        "content_json": json.dumps({"blocks": [{"type": "paragraph", "data": {"text": "База"}}]}, ensure_ascii=False),
    })
    ann_live = announcements.create(
        engine, "event", "Собрание бариста",
        json.dumps({"blocks": [{"type": "paragraph", "data": {"text": "Обсудим @[Рецепт](kb:%d) и старое @[Удалено](ann:9999)" % page_id}}]}, ensure_ascii=False),
        actor_id=users["boris_v"], actor_name="Борис",
    )
    loaded = announcements.get_for_user(engine, users["anna_sm"], ann_live)
    assert loaded is not None
    parsed = json.loads(loaded["body"])
    text_block = parsed["blocks"][0]["data"]["text"]
    assert f"@[Рецепт](kb:{page_id})" in text_block, text_block
    assert "@[Удалено](ann:9999)" not in text_block and "старое Удалено" in text_block, text_block

    # Ссылка на живой анонс сохраняется, на удалённую страницу БЗ — снимается.
    ann_two = announcements.create(
        engine, "general", "График уборки",
        f"Детали: @[Встреча](ann:{ann_live}) и @[Битая](kb:99999)",
        actor_id=users["boris_v"], actor_name="Борис",
    )
    loaded_two = announcements.get_for_user(engine, users["anna_sm"], ann_two)
    assert loaded_two is not None
    assert f"@[Встреча](ann:{ann_live})" in loaded_two["body"]
    assert "и Битая" in loaded_two["body"] and "99999" not in loaded_two["body"]

    # Превышение MAX_BODY для Editor.js JSON не режется, а отклоняется.
    limit = int(modules.setting("announcements", "MAX_BODY", announcements.MAX_BODY))
    oversized = json.dumps({"blocks": [{"type": "paragraph", "data": {"text": "Я" * (limit + 50)}}]}, ensure_ascii=False)
    raised = False
    try:
        announcements.create(engine, "general", "Большой", oversized, actor_id=users["boris_v"])
    except ValueError:
        raised = True
    assert raised, "Oversized Editor.js JSON must raise ValueError"

    # Поиск анонсов: кириллица без учёта регистра + ранжирование заголовок/категория/текст.
    announcements.create(
        engine, "general", "Уборка бара",
        json.dumps({"blocks": [{"type": "paragraph", "data": {"text": "Провести КАЛИБРОВКУ весов"}}]}, ensure_ascii=False),
        actor_id=users["boris_v"],
    )
    ann_head = announcements.create(engine, "general", "Калибровка эспрессо", "Текст", actor_id=users["boris_v"])
    found = announcements.search_link_targets(engine, "калибр", limit=10)
    assert len(found) >= 2, found
    assert found[0]["id"] == ann_head, found


def test_search_users() -> None:
    # Оба активных пользователя с именем «Анна» получают склеенный handle без пробелов,
    # неактивный и пользователь с отключённой должностью в выдачу не попадают.
    all_users = page_links.search_users(engine, None, limit=20)
    handles = {item["name"]: item["handle"] for item in all_users}
    assert handles.get("Анна Смирнова") == "АннаСмирнова", handles
    assert handles.get("Анна Петрова") == "АннаПетрова", handles
    assert handles.get("Борис Волков") == "Борис", handles
    assert "Уволенный Иван" not in handles, handles
    assert "Без Роли" not in handles, handles

    filtered = page_links.search_users(engine, "смирн", limit=10)
    assert len(filtered) == 1 and filtered[0]["name"] == "Анна Смирнова", filtered


def _auth_headers(client: TestClient, user_id: int) -> str:
    cookie, csrf = auth.create_session(user_id, epoch=0)
    client.cookies.set(auth.COOKIE_NAME, cookie)
    return csrf


def test_http_routes(client: TestClient, users: dict[str, int]) -> None:
    csrf_senior = _auth_headers(client, users["anna_sm"])

    # Единый индекс поиска @ возвращает БЗ, анонсы и сотрудников.
    resp = client.get("/api/link-targets?q=калибр&limit=5")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert len(data["announcements"]) >= 1, data
    assert data["kb"] == [] and data["users"] == [], data

    resp_all = client.get("/api/link-targets?q=&limit=5")
    assert resp_all.status_code == 200
    all_data = resp_all.json()
    assert all_data["kb"] and all_data["announcements"] and all_data["users"], all_data

    resp_chat = client.get("/api/link-targets?q=&limit=5&types=kb,ann")
    assert resp_chat.status_code == 200
    assert resp_chat.json()["users"] == [], resp_chat.json()

    # Создание, правка и получение анонса с Editor.js JSON.
    body_doc = json.dumps({
        "blocks": [{"type": "paragraph", "data": {"text": "Для @Борис — @[Настройка помола](kb:1)"}}],
    }, ensure_ascii=False)
    created = client.post(
        "/api/announcements",
        headers={"X-CSRF-Token": csrf_senior},
        json={"category": "event", "title": "Тест редактора", "body": body_doc, "pinned": False},
    )
    assert created.status_code == 200, created.text
    ann_id = int(created.json()["id"])

    fetched = client.get(f"/api/announcements/{ann_id}")
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["item"]["title"] == "Тест редактора"

    patched = client.patch(
        f"/api/announcements/{ann_id}",
        headers={"X-CSRF-Token": csrf_senior},
        json={"body": {"blocks": [{"type": "header", "data": {"level": 2, "text": "Обновлено"}}]}},
    )
    assert patched.status_code == 200, patched.text

    # Загрузка фото в редакторе: уровень 2 с правом `announcements` (без `kb_edit`) — 200.
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (240, 120, 90)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    upload_ok = client.post(
        "/api/kb/photos",
        headers={"X-CSRF-Token": csrf_senior, "Content-Type": "image/png"},
        content=png_bytes,
    )
    assert upload_ok.status_code == 200, upload_ok.text
    photo_url = upload_ok.json()["url"]
    assert photo_url.startswith("/api/kb/photos/") and photo_url.endswith(".webp"), photo_url

    # Пользователь уровня 0 (без kb_edit и announcements) — 403.
    csrf_barista = _auth_headers(client, users["anna_pt"])
    upload_denied = client.post(
        "/api/kb/photos",
        headers={"X-CSRF-Token": csrf_barista, "Content-Type": "image/png"},
        content=png_bytes,
    )
    assert upload_denied.status_code == 403, upload_denied.text


def main() -> None:
    with TestClient(app) as client:
        users = _seed_roles_and_users()
        test_plain_text_and_truncate()
        test_repair_links_and_announcements(users)
        test_search_users()
        test_http_routes(client, users)
    print("test_page_links.py: ALL OK")


if __name__ == "__main__":
    main()
