"""Ссылки на страницы базы знаний и анонсы, а также поиск людей для `@`.

Единый формат для статей, анонсов, задач и чата:
* `@[Заголовок](kb:12)` — страница базы знаний;
* `@[Заголовок](ann:7)` — анонс ленты.

Маркер намеренно текстовый, а не HTML-ссылка: одно и то же значение живёт и в
Markdown-строке, и в JSON блоков Editor.js, и в `TEXT` из SQLite, поэтому схему
БД менять не нужно, а клиентский рендер (`NeftRichEditor.linkify`) превращает
его в кликабельную ссылку `/?view=kb&page=12` или `/?view=announcements&announcement=7`.

Подпись ссылки — свободный текст автора: `@[статье о чае](kb:3)` ведёт на
страницу 3, как бы она ни называлась. Поэтому при сохранении подпись НЕ
переписывается — иначе авторская формулировка терялась бы при публикации.

Серверу остаются задачи:

* `plain_text` — снять маркеры, HTML/Markdown-разметку и развернуть JSON-блоки
  Editor.js в читаемый плейн-текст (push, центр уведомлений, `.ics`, поиск);
* `mention` / `announcement_mention` — собрать маркер из данных БД;
* `repair_links` — ссылки на удалённые страницы и анонсы деградируют до простого
  текста; живые ссылки остаются как есть;
* `truncate_safe` — обрезка по лимиту без разрыва маркера пополам;
* `search_users` и `GET /api/link-targets` — единый индекс поиска `@` по БЗ,
  анонсам и активным сотрудникам.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from bot.web import access_roles
from bot.web.deps import require_user

# `@[Заголовок](kb:12)` и `@[Заголовок](ann:7)`. Заголовок без `]` и переводов
# строк — так регулярки надёжны, а клиент чистит недопустимые символы заранее.
PAGE_LINK_RE = re.compile(r"@\[([^\]\n]{1,200})\]\(kb:(\d{1,12})\)")
ANNOUNCEMENT_LINK_RE = re.compile(r"@\[([^\]\n]{1,200})\]\(ann:(\d{1,12})\)")
ANY_LINK_RE = re.compile(r"@\[([^\]\n]{1,200})\]\((kb|ann):(\d{1,12})\)")

_HTML_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HANDLE_STRIP_RE = re.compile(r"[^\w.-]+")

router = APIRouter(tags=["page-links"])


def page_ids(value: Any) -> set[int]:
    """id страниц БЗ, на которые ссылается текст (для проверки и подсчётов)."""
    return {int(match.group(2)) for match in PAGE_LINK_RE.finditer(str(value or ""))}


def announcement_ids(value: Any) -> set[int]:
    """id анонсов, на которые ссылается текст."""
    return {int(match.group(2)) for match in ANNOUNCEMENT_LINK_RE.finditer(str(value or ""))}


def _strip_inline_html(value: Any) -> str:
    raw = _HTML_BR_RE.sub("\n", str(value or ""))
    no_tags = _HTML_TAG_RE.sub("", raw)
    return html.unescape(no_tags).replace("\xa0", " ")


def _extract_list_lines(items: Any) -> list[str]:
    lines: list[str] = []
    if not isinstance(items, list):
        return lines
    for item in items:
        if isinstance(item, str):
            line = _strip_inline_html(item).strip()
            if line:
                lines.append(line)
        elif isinstance(item, dict):
            line = _strip_inline_html(item.get("content") or item.get("text") or "").strip()
            if line:
                lines.append(line)
            lines.extend(_extract_list_lines(item.get("items")))
    return lines


def _extract_editor_blocks(raw: str) -> str | None:
    trimmed = raw.strip()
    if not trimmed.startswith("{"):
        return None
    try:
        parsed = json.loads(trimmed)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("blocks"), list):
        return None
    lines: list[str] = []
    has_image = False
    for block in parsed["blocks"]:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        data = block.get("data") if isinstance(block.get("data"), dict) else {}
        if kind in {"header", "paragraph"}:
            part = _strip_inline_html(data.get("text")).strip()
            if part:
                lines.append(part)
        elif kind == "list":
            lines.extend(_extract_list_lines(data.get("items")))
        elif kind == "checklist":
            for item in data.get("items") or []:
                if isinstance(item, dict):
                    part = _strip_inline_html(item.get("text")).strip()
                    if part:
                        lines.append(part)
        elif kind == "quote":
            quote_text = _strip_inline_html(data.get("text")).strip()
            caption = _strip_inline_html(data.get("caption")).strip()
            if quote_text:
                lines.append(quote_text)
            if caption:
                lines.append(caption)
        elif kind == "table":
            for row in data.get("content") or []:
                if not isinstance(row, list):
                    continue
                cells = [_strip_inline_html(cell).strip() for cell in row]
                non_empty = [cell for cell in cells if cell]
                if non_empty:
                    lines.append(" · ".join(non_empty))
        elif kind == "image":
            if str(data.get("url") or "").strip():
                has_image = True
            caption = _strip_inline_html(data.get("caption")).strip()
            if caption:
                lines.append(caption)
    if not lines and has_image:
        return "Фото"
    return "\n".join(lines)


def _strip_markdown_tokens(raw: str) -> str:
    value = re.sub(r"\[color:#[0-9a-fA-F]{3,8}\]", "", raw, flags=re.IGNORECASE)
    value = re.sub(r"\[/color\]", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\[bg:#[0-9a-fA-F]{3,8}\]", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\[/bg\]", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\[/?(?:center|right|left)\]", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", value)
    value = re.sub(r"`([^`\n]+)`", r"\1", value)
    value = re.sub(r"(^|[^*])\*([^*\n]+)\*(?!\*)", r"\1\2", value)
    return value


def plain_text(value: Any) -> str:
    """Маркеры, Markdown и JSON-блоки Editor.js → читаемый плейн-текст."""
    raw = str(value or "")
    extracted = _extract_editor_blocks(raw)
    if extracted is None:
        extracted = _strip_markdown_tokens(raw)
    return ANY_LINK_RE.sub(lambda match: match.group(1), extracted)


def _format_mention(kind: str, target_id: Any, title: Any, fallback: str) -> str:
    number = int(target_id or 0)
    if not number:
        return str(title or "")
    label = " ".join(str(title or "").replace("]", " ").split())[:120]
    return f"@[{label or fallback}]({kind}:{number})"


def mention(page_id: Any, title: Any) -> str:
    """Маркер ссылки на страницу БЗ: `@[Заголовок](kb:12)`."""
    return _format_mention("kb", page_id, title, "Страница")


def announcement_mention(announcement_id: Any, title: Any) -> str:
    """Маркер ссылки на анонс: `@[Заголовок](ann:7)`."""
    return _format_mention("ann", announcement_id, title, "Анонс")


def truncate_safe(value: Any, limit: int) -> str:
    """Обрезка по лимиту без разрыва маркера (иначе на клиенте останется мусор)."""
    text_value = str(value or "")
    if len(text_value) <= limit:
        return text_value
    cut = text_value[:limit]
    start = cut.rfind("@[")
    if start != -1 and ANY_LINK_RE.match(cut, start) is None:
        cut = cut[:start]
    return cut


def repair_links(database_engine: Engine, value: Any) -> str:
    """Снимает переходы на удалённые страницы БЗ и анонсы, сохраняя подпись автора.

    Подписи существующих ссылок не трогаем: `@[статье о чае](kb:3)` — это
    формулировка автора, и после сохранения она должна остаться такой, какой её
    написали, даже если сама страница называется иначе. Переход всё равно по id.
    """
    text_value = str(value or "")
    kb_ids = page_ids(text_value)
    ann_ids = announcement_ids(text_value)
    if not kb_ids and not ann_ids:
        return text_value
    alive_kb: set[int] = set()
    alive_ann: set[int] = set()
    with database_engine.connect() as connection:
        if kb_ids:
            rows = connection.execute(
                text("SELECT id FROM kb_pages WHERE id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": sorted(kb_ids)},
            ).all()
            alive_kb = {int(row[0]) for row in rows}
        if ann_ids:
            rows = connection.execute(
                text("SELECT id FROM web_announcements WHERE id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": sorted(ann_ids)},
            ).all()
            alive_ann = {int(row[0]) for row in rows}

    def replace(match: re.Match[str]) -> str:
        kind = match.group(2)
        target_id = int(match.group(3))
        alive = alive_kb if kind == "kb" else alive_ann
        return match.group(0) if target_id in alive else match.group(1)

    return ANY_LINK_RE.sub(replace, text_value)


def search_users(database_engine: Engine, query: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
    """Активные сотрудники с активной должностью для автодополнения по `@`."""
    limit = max(1, min(int(limit or 8), 20))
    needle = (query or "").strip().lower()
    with database_engine.connect() as connection:
        rows = connection.execute(text(f"""
            SELECT u.id, u.name, u.display_name, u.avatar_rev, u.telegram_username,
                   COALESCE(r.title, u.role) AS role_title
            FROM users u
            LEFT JOIN role_access_config r ON r.role_key = u.role
            WHERE u.is_active = 1
              AND {access_roles.has_active_role_sql("u")}
        """)).mappings().all()

    # Подсчитываем совпадения первого слова имени, чтобы при тёзках собирать
    # однозначный handle без пробелов (как `mentionHandle` в chat.js).
    first_counts: dict[str, int] = {}
    parsed: list[dict[str, Any]] = []
    for row in rows:
        display = str(row["display_name"] or row["name"] or "").strip()
        first_raw = display.split()[0] if display else ""
        if first_raw:
            key = first_raw.lower()
            first_counts[key] = first_counts.get(key, 0) + 1
        parsed.append({
            "id": int(row["id"]),
            "name": str(row["name"] or ""),
            "display_name": row["display_name"],
            "avatar_rev": int(row["avatar_rev"] or 0),
            "telegram_username": str(row["telegram_username"] or "").strip(),
            "role_title": str(row["role_title"] or ""),
            "_display": display,
            "_first": first_raw,
        })

    results: list[tuple[int, str, dict[str, Any]]] = []
    for item in parsed:
        display = item["_display"]
        first_raw = item["_first"]
        clash = bool(first_raw) and first_counts.get(first_raw.lower(), 0) > 1
        base = re.sub(r"\s+", "", display) if clash else first_raw
        handle = _HANDLE_STRIP_RE.sub("", base)[:64]
        if not handle:
            handle = (_HANDLE_STRIP_RE.sub("", item["telegram_username"]) or str(item["id"]))[:64]
        display_lower = display.lower()
        name_lower = item["name"].lower()
        handle_lower = handle.lower()
        tg_lower = item["telegram_username"].lower()
        if needle and not (
            needle in display_lower
            or needle in name_lower
            or needle in handle_lower
            or (tg_lower and needle in tg_lower)
        ):
            continue
        rank = 0 if (
            not needle
            or handle_lower.startswith(needle)
            or display_lower.startswith(needle)
            or name_lower.startswith(needle)
        ) else 1
        results.append((rank, display_lower or name_lower, {
            "id": item["id"],
            "name": item["name"],
            "display_name": item["display_name"],
            "handle": handle,
            "avatar_rev": item["avatar_rev"],
            "role_title": item["role_title"],
        }))
    results.sort(key=lambda entry: (entry[0], entry[1]))
    return [entry[2] for entry in results[:limit]]


@router.get("/api/link-targets")
def api_link_targets(q: str | None = None, limit: int = 6, types: str | None = None,
                     user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Единый индекс поиска `@`: страницы базы знаний, анонсы и сотрудники."""
    from bot.database.models import engine
    from bot.web import announcements, knowledge_base, modules

    clamped = max(1, min(int(limit or 6), 20))
    requested = {part.strip().lower() for part in str(types).split(",") if part.strip()} if types else {"kb", "ann", "user"}
    enabled_modules = {item["code"] for item in modules.load_modules(engine, user) if item.get("enabled")}

    kb_items = knowledge_base.search_link_targets(engine, q, clamped) if ("kb" in requested and "kb" in enabled_modules) else []
    ann_items = announcements.search_link_targets(engine, q, clamped) if ("ann" in requested and "announcements" in enabled_modules) else []
    user_items = search_users(engine, q, clamped) if "user" in requested else []
    return {"kb": kb_items, "announcements": ann_items, "users": user_items}


__all__ = [
    "ANNOUNCEMENT_LINK_RE",
    "ANY_LINK_RE",
    "PAGE_LINK_RE",
    "announcement_ids",
    "announcement_mention",
    "mention",
    "page_ids",
    "plain_text",
    "repair_links",
    "router",
    "search_users",
    "truncate_safe",
]