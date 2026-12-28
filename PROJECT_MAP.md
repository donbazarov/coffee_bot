# КАРТА ПРОЕКТА — coffee_bot

> Актуально на: 2026-12. Источник истины по навигации для агента.
> **При масштабных изменениях карту обязательно обновлять** (см. правило в `.clinerules`).

Шифт-менеджер кофейни: расписание, анонсы, чат, база знаний, описания напитков,
контроль качества и геймификация. Один процесс отдаёт и API, и SPA.

## Стек и архитектура

- **Backend:** Python 3.11+, FastAPI, SQLAlchemy (`text()` — сырой SQL), SQLite.
- **Frontend:** Jinja2 + один SPA-шаблон, Vanilla JS **без сборки** (никакого npm/бандлера).
- **Паттерн:** модуль = домен (роуты лежат в `app.py`, логика — в своём файле `bot/web/*.py`).
- **XP только append-only:** правки и удаления пишут компенсирующие транзакции в
  `xp_transactions` и синхронно правят свёрнутый баланс `user_skills`.

## Точки входа и инфраструктура

| Файл | Назначение |
| --- | --- |
| `run.py` | прод-запуск (uvicorn) |
| `neft_run_local.py` | локальный запуск на `0.0.0.0:8000` (проверка с телефона в LAN) |
| `stop_local.ps1` + `.vscode/tasks.json` | остановка локального сервера по порту (кнопки «Локальный сервер» / «Остановить локальный сервер») |
| `bot/config.py` | единая точка чтения настроек и `.env` |
| `bot/database/models.py` | `engine`, ORM-модели `users`/`shift_types`/`schedule`, `init_db()`, DDL `drink_reviews` |
| `deploy/` | боевой режим — Docker (`docker-compose.yml`: контейнер `coffee-bot`, база в томе `./data`); здесь `nginx.conf`, альтернативный systemd-юнит (без Docker), `deploy.sh`, `backup.sh` |
| `.github/workflows/deploy.yml` | CI/CD |
| `bundle_code.py` | генерирует `project_context.txt` (полный дамп для внешних LLM) |

## Backend — `bot/web/`

| Модуль | Ответственность |
| --- | --- |
| `app.py` | FastAPI-приложение и все роуты ядра (панель, график, анонсы, задачи, профиль, команда, аналитика) + подключение роутеров модулей + рендер `index.html` |
| `deps.py` | зависимости доступа: `require_user`, `require_csrf`, `require_permission(право)`/`require_permission_csrf(право)` (пороги — из `access_roles.PERMISSIONS`) |
| `access_roles.py` | единственный источник истины по правам: шкала `ACCESS_LEVELS` (0–4) и таблица `PERMISSIONS` (право → минимальный уровень), справочник должностей `role_access_config` (создание/правка/удаление), `GET/POST/PATCH/DELETE /api/roles`, аварийный bootstrap справочника по фактическим ролям команды |
| `auth.py` | сессии, cookie, Telegram-логин, токены настройки PIN и ожидания заявки (`create_setup_token`/`create_pending_cookie`), токены календаря/анонсов и единого ICS-фида (`create_user_feed_token`) |
| `access_code.py` | личные PIN-коды (4–6 цифр, PBKDF2-HMAC-SHA256 хэш), нормализация телефона и поиск по Iiko ID / телефону / `@telegram`, сброс доступа (`reset_user_credentials`), защита от подбора и спама регистраций |
| `webauthn.py` | WebAuthn / Passkey (Face ID, Touch ID, Windows Hello) на базе `cryptography` без сторонних библиотек: таблицы `user_webauthn_credentials` и `webauthn_challenges`, регистрация и вход |
| `auth_flow.py` | API-роутер саморегистрации, пошагового входа, первичной настройки PIN, смены PIN (`/api/profile/code`) и управления биометрией (`/api/auth/webauthn/*`) |
| `modules.py` | реестр модулей: навигация, глобальные вкл/выкл, схемы настроек модулей |
| `migrations.py` | легаси-миграции (например, `telegram_id`) |
| `calendar_service.py` | график смен, шаблоны смен, активные бариста, настройки приложения |
| `schedule_wishes.py` | системные (правила, дни недели) и локальные (по датам) пожелания по графику; роуты `/api/schedule-wishes/me\|local\|team` |
| `calendar_feed.py` | единый личный ICS-фид (смены + анонсы + задачи, напоминания); роуты `/api/calendar/feed-link\|reset`, `/calendar/feed/{token}.ics`, `/api/announcements/feed-link`, `/announcements/feed/{token}.ics`, `/api/calendar/reminders` |
| `cabinet.py` | личный кабинет и страницы сотрудников: история часов по месяцам (`hours_history`), реестр модульных виджетов-слотов (`register_widget`/`attach_provider`), роуты `/api/cabinet/overview\|hours\|widgets/{code}` и `/api/cabinet/employees/{user_id}/overview\|hours\|widgets/{code}` (уровень <3: текущий месяц без нормы/истории; уровень 3+ / `employee_profile_full`: полная) |
| `workload_service.py` | нормо-часы и кадровая насыщенность («Расчёт часов») |
| `schedule_snapshot.py` | снимок графика для правок типа «Расписание» |
| `telegram_publish.py` | публикации в Telegram-каналы |
| `telegram_login_bot.py` | бот, подтверждающий вход на сайт |
| `gamification.py` | ветки навыков, XP, уровни, ачивки, **оценки качества** (`evaluations`) |
| `analytics.py` | аналитика команды и качества для наставника; вкладка «Расчёт недостачи» (доли смен по точкам за месяц, `GET /api/analytics/shortage-distribution`) |
| `announcements.py` | анонсы, категории, уведомления |
| `notification_registry.py` | реестр событий Единого центра уведомлений: модули, метки, роли, дефолты каналов `in_app`/`push` |
| `notifications.py` | Единый центр уведомлений: схема `notifications`/`user_notification_settings`, `notify()`/`notify_async()`/`notify_audience_async()`, лента, `unread_summary`, mark-read, настройки; роуты `/api/notifications*` в `app.py` |
| `tasks.py` | задачи: канбан-доска (этапы, порядок, дедлайн `due_date`/`due_time`), архив (в т.ч. мягко удалённые), авто-архив через N дней, категории только из панели управления |
| `maintenance.py` | тех. обслуживание: оборудование точек (`equipment_units` + расходники `equipment_unit_parts`), категории ТО, каталог запчастей (`equipment_parts`, карточкой владеет БЗ), остатки (`location_stock`), журнал замен (`maintenance_logs`: оборудование + запчасть + количество), ответственные точки (`maintenance_responsibles`: «Заявка»/«Замена» → адресат авто-задач); точки — только `work_points`; роуты `/api/maintenance/*` |
| `work_points.py` | точки присутствия (`work_points`) и настройки бренда (`app.project_name`/`app.default_accent` в `web_app_settings`); резолвер кодов/alias, миграция legacy, каскад смены кода точки (`_POINT_COLUMNS`: график, оценки, описания, ТО), роуты `/api/points`, `/api/settings/main` |
| `chat.py` | общий чат и личные сообщения; текст шифруется Fernet (ключ в `data/chat/encryption_key` или `ENCRYPTION_KEY`) |
| `knowledge_base.py` | Notion-lite: страницы БЗ + справочники зерна/напитков |
| `page_links.py` | внутренние ссылки `@[...](kb:|ann:)`, поиск сотрудников и единый индекс `/api/link-targets` для БЗ, анонсов, задач и чата |
| `drink_descriptions.py` | описания смен, рецепты, викторины «где чей латте-арт / мем» |
| `stories_service.py` | «Истории гостей»: хранилище и доменная логика |
| `push.py` | Web Push |
| `avatars.py` | аватары сотрудников |
| `iiko_client.py` | транспорт iikoServer: HTTP+XML, сессии/`/api/logout`, `IikoApiError` (точка расширения под другую POS) |
| `iiko_sync.py` | опциональная синхронизация графика с iiko (по умолчанию выключена): справочники, матрица сопоставления, план дня, отправка/импорт, журнал; роуты `/api/iiko/*` |

## Frontend — `bot/web/templates/` и `bot/web/static/`

| Файл | Назначение |
| --- | --- |
| `templates/index.html` | единственный SPA-шаблон: все экраны (`section.view`), диалоги, спрайт иконок `#i-*` |
| `static/drafts.js` | движок черновиков форм в `localStorage` (`window.NeftDrafts`): анонсы, база знаний, описания напитков |
| `static/rich-editor.js` | общий rich-редактор (`window.NeftRichEditor`: Editor.js + Markdown-тулбар), рендер блоков и единые `@`-упоминания (люди, БЗ, анонсы) |
| `static/kb-nav.js` | навигация БЗ (`window.NeftKbNav`): автогруппировка системных разделов, архив неактивных, теги раздела, «Свернуть всё» |
| `static/app.js` | вся логика SPA (~8.5k строк): роутинг экранов, `api()`, фичи |
| `static/auth.js` | экран входа и саморегистрации (`window.NeftAuth.setupLogin`), пошаговый ввод PIN и привязка/управление биометрией в профиле (`window.NeftAuth.setupProfileSecurity`) |
| `static/app.css` | единая дизайн-система Liquid Glass (`docs/design-guidelines.md`), светлая/тёмная темы, акценты |
| `static/chat.js` | логика чата |
| `static/glass-bg.js`, `theme-boot.js`, `touch.js`, `chip-fade.js`, `pwa-install.js`, `sw.js` | фон, тема, тач, адаптивный фейд чипов, PWA |
| `static/iiko.js` | интерфейс раздела «Синхронизация iiko» в панели управления (`window.NeftIiko`); грузится только при открытии раздела |
| `static/analytics.js` | раздел «Аналитика» (дашборд наставника): вкладки «Команда и качество» и «Расчёт недостачи» (`window.NeftAnalytics`); логика вынесена из `app.js` |
| `static/cabinet.js` | «Личный кабинет» (`window.NeftCabinet`: вкладки «Сводка» и «Настройки профиля», реестр `registerWidget`) и «Страница сотрудника» (`window.NeftEmployee`: ограниченный/полный просмотр коллег) |
| `static/maintenance.js` | модуль «Тех. обслуживание» (`window.NeftMaintenance`): карточки и фильтры обслуживания/остатков, журнал замен и блок оборудования/ответственных/категорий в панели управления; вынесен из `app.js` |
| `static/calendar-day-view.js` | альтернативное календарное представление графика (`window.NeftCalendarView`): зум Месяц / Неделя / День, группировка смен по точкам и времени начала, анонсы (кроме `swap`/`schedule`) и общие фильтры по точкам |
| `static/schedule-wishes.js` | пожелания по графику (`window.NeftWishes`): системные пожелания в профиле, режим локальных пожеланий с drag-and-drop/кистью, отображение и предупреждения в «Расписании» |
| `static/stories/` | отдельная микро-SPA «Истории гостей» |
| `static/vendor/` | Editor.js и model-viewer — **вендорные, не редактировать** |

### Экраны (`section.view` в `index.html`)

`overview` · `calendar` · `announcements` · `tasks` · `maintenance` · `chat` · `development` · `quality` · `kb` ·
`drinks` · `profile` (Личный кабинет: вкладка «Сводка» с историей часов и модульными слотами + вкладка «Настройки профиля») · `employee` (Страница сотрудника: переход из «Команды», «Календаря» и «Чата», право `employee_profile_full` для полной статистики) · `control` (admin: «Основное» — бренд и точки, «Тех. обслуживание» — оборудование и ответственные, «Должности и допуски» — уровни доступа; «Синхронизация iiko» — опциональный модуль, по умолчанию выключен) · `team` (admin) · `analytics` (admin) ·
`stories` (отдельная страница `/stories`).

`quality` («Контроль качества») вынесен из `development` в отдельный экран: право «полный
контроль качества» (уровень 3) ведёт оценки напитков и правит их, уровень 2 — только «порядок
и чистота», остальные видят свои сессии read-only (диалог `#session-detail-dialog`). В drawer
четыре группы через `drawer-divider`.

Права считаются по уровню доступа (0–4) из `role_access_config`, а порог каждого права — из
`access_roles.PERMISSIONS`: Jinja получает набор доступных прав `allowed` (`{% if 'admin' in allowed %}`),
клиент — `data-access-level` и `data-permissions` (JSON «право → порог») для `can('право')`.

## Ключевые сущности БД

`users`, `shift_types`, `schedule`, `user_schedule_rules`, `user_weekday_wishes`, `user_date_wishes`, `web_app_settings`, `menu_drinks`, `coffee_beans`,
`kb_pages`, `skill_branches`, `user_skills`, `xp_transactions`, `evaluations`,
`achievements`, `announcements`, `task_categories`, `tasks`,
`work_points`, `equipment_units`, `equipment_unit_parts`, `equipment_categories`,
`equipment_parts`, `location_stock`, `maintenance_logs`, `maintenance_responsibles`,
`notifications`, `user_notification_settings`, `role_access_config`, `user_roles`,
`user_webauthn_credentials`, `webauthn_challenges`,
`iiko_roles_cache`, `iiko_schedule_types_cache`, `iiko_shift_mapping`, `iiko_shift_links`, `iiko_sync_log`.

Схема iiko (`iiko_sync.initialize_schema`) и поля единого календаря (`calendar_feed.initialize_feed_schema`) создаются так же идемпотентно, но iiko-модуль остаётся выключен и не делает запросов к сети. Схема геймификации и оценок создаётся идемпотентно в `gamification.initialize_schema()`
(колонки ретрофитятся через `_add_column_if_missing`).

## Как найти фичу (частые маршруты)

| Фича | Где искать |
| --- | --- |
| Контроль качества (оценки) | `gamification.py` (`evaluation_sessions` — scope по `employee_id`) + `@app.*("/api/evaluations*")` в `app.py` (sessions: уровень 2 и выше — вся команда, остальные — свои) + `app.js`: `renderQualitySessions` / `openSessionDetail` / `openQualityEditor` / `submitQualityEvaluation` / `deleteQualityEvaluation` + `quality-view` |
| График смен | `calendar_service.py` + `schedule_wishes.py` + `announcements.py` (`list_for_calendar_period`) + `/api/calendar*`, `/api/schedule-wishes/*`, `/api/shift-templates*` + `static/calendar-day-view.js` + `static/schedule-wishes.js` + `calendar-view` |
| Личный кабинет, история часов и страницы сотрудников | `cabinet.py` (`hours_history`, реестр слотов `register_widget`/`attach_provider`, право `employee_profile_full`) + `/api/cabinet/*` + `static/cabinet.js` + `profile-view` / `employee-view`; переходы из `team-view`, `calendar-view` и `chat-view` (`openEmployeeProfile`), с главной — `#overview-hours-history` |
| Геймификация/ачивки | `gamification.py` + `/api/dashboard/me`, `/api/achievements/*` + `development-view`; базовая выдача XP при назначении должности — настройки `BASE_XP_*` модуля `development` (политика — `app.py::_grant_base_xp`) |
| База знаний | `knowledge_base.py` + `/api/kb/*` + `kb-view`; системные разделы `beans`/`drinks`/`equipment` (последний — каталог запчастей для ТО) |
| Описание напитков | `drink_descriptions.py` + `/api/drink-descriptions*` + `drinks-view` (`app.js`: `openDrinks`/`loadDrinks`); публикация поста пишет `drink_published` в Единый центр, счётчик — бейдж `data-badge-module="drinks"` (гасится при открытии раздела) |
| Тех. обслуживание | `maintenance.py` + `/api/maintenance/points\|equipment\|responsibles\|overview\|stock\|logs` + `maintenance-view` (табы «Обслуживание по точкам / Остатки / Журнал»); точки — глобальный `work_points` (своей таблицы нет); оборудование (установка + расходники) и ответственные («Заявка»/«Замена» на точку) правятся в `control-view` (`static/maintenance.js`, `window.NeftMaintenance`: `loadAdmin`/`open`/`refreshPoints`); запись о замене — точка + оборудование + запчасть + количество, остаток уменьшается; название запчасти ведёт в её страницу БЗ (`page_id`, `maintenancePartNameMarkup`); авто-задачи — `tasks.create_task` **лично ответственному** при `(due - today) <= SOON_DAYS` (замена) или остатке `<= min_stock` (заявка), дедуп по маркеру в `meta_info`, в описании `page_links.mention` |
| Анонсы и push | `announcements.py`, `push.py` + `/api/announcements*` + `announcements-view` |
| Единый центр уведомлений | `notification_registry.py` (реестр событий: модули `qc/shifts/tasks/kb/announcements/drinks/chat/team`, события `drink_published`/`registration_request`) + `notifications.py` (лента, настройки, `notify()`, `mark_read(module=…)`, `mark_entity_read_all`) + `/api/notifications*` в `app.py` + колокольчик/шторка в шапке (`app.js`: `loadNotifications`/`renderNotificationBadges`/`setupNotifications`) + бейджи `.nav-badge[data-badge-module]` + единая секция «Центр уведомлений и Push» в `profile-view` (push устройства, режим чата `#chat-notify-switch`, категории анонсов — дубль `#announcements-bell-panel`, тумблеры событий); точки отправки: `tasks.py`, `chat.py`, `knowledge_base.py`, `drink_descriptions.py`, `auth_flow.py`, оценки КК и анонсы/график — в `app.py` |
| Саморегистрация, PIN и биометрия | `auth_flow.py` + `access_code.py` + `webauthn.py` + `static/auth.js` (`#auth-flow`, `#access-code-panel`) + модуль «Команда» (`team-view`, право `team_access` с уровня 3 для заявок/сотрудников/сброса кода уровней 0–3) |
| Задачи (канбан) | `tasks.py` + `/api/tasks*` (доска/архив/категории, `assignee=all\|mine\|shared`, `category=none`) + `app.js`: `loadTasks`/`renderTasks`/`setupTasks` (drag&drop, drop-zone, Undo) + `tasks-view`; виджет «Мои задачи» на «Обзоре» (`GET /api/tasks/overview` + `loadTasksWidget`); авто-архив и срок хранения удалённых — настройки модуля `tasks` |
| Модули и настройки сайта | `modules.py` (`permission` в записи модуля + `load_modules(engine, user)`) + `/api/modules*` + `control-view` |
| Должности и уровни доступа | `access_roles.py` (`ACCESS_LEVELS` + `PERMISSIONS` + `role_access_config` + `user_roles`) + `GET/POST /api/roles`, `PATCH/DELETE /api/roles/{role_key}` + `control-view` → блок «Должности и допуски» (`app.js`: `loadRoles`/`renderRoleLevels`/`renderRolesList`/`openRoleDialog`/`deleteRole`/`setupRolesAdmin`); должности заводят руками, права — только по уровню (`allows`/`can`); у сотрудника их может быть несколько (`user_roles`): права = максимум, «основная» (самая высокая по уровню) остаётся в `users.role` для графика, нормо-часов, чата и push |
| Бренд и точки присутствия | `work_points.py` + `/api/settings/main`, `/api/points*` + `control-view` (вкладка «Основное»); код точки — канон в `shift_types.point`/`web_shift_templates.point`/`evaluations.shift_point`/`drink_descriptions.point` и в таблицах ТО (`equipment_units`/`location_stock`/`maintenance_logs`/`maintenance_responsibles`), фронт резолвит код/alias через `pointsState` |
| Истории гостей | `stories_service.py` + `/stories/api/*` + `static/stories/` |
| Единый личный календарь (ICS) | `calendar_feed.py` + `/api/calendar/feed-link\|reset`, `/calendar/feed/{token}.ics`, `/api/announcements/feed-link`, `/announcements/feed/{token}.ics`, `/api/calendar/reminders`; токены и эпоха сброса — `auth.py` |
| Синхронизация с iiko | `iiko_sync.py` (домен) + `iiko_client.py` (транспорт) + `/api/iiko/*` + раздел панели «Синхронизация iiko» (`static/iiko.js`); опциональный модуль, по умолчанию выключен. Быстрое обновление должностей — кнопка «Обновить должности iiko» в «Команде» (`POST /api/iiko/sync-employees` → `sync_employees_roles`, только роли и карточки) |

## Соглашения

- Backend: сырой SQL через `text()` внутри `engine.begin()` / `engine.connect()`.
- Новый модуль сайта = запись в `modules.MODULES` + `section#<view>-view` в `index.html`.
- Права: единственное место — `access_roles.py`: шкала `ACCESS_LEVELS` (0–4) и таблица
  `PERMISSIONS` (право → минимальный уровень). Новое право = строка в `PERMISSIONS` +
  `require_permission("право")` в роуте, `{% if "право" in allowed %}` в шаблоне и `can("право")`
  в `app.js`; должности (`role_access_config`) заводят руками и они лишь ссылаются на уровень,
  XP на права не влияет.
- Должностей у сотрудника может быть несколько (`user_roles`, миграция из `users.role` на старте):
  права = максимум по активным, задачи и уведомления — по всем должностям, а «основная»
  (самая высокая по уровню, при равенстве — выше в списке справочника) остаётся в `users.role`
  для графика смен, нормо-часов, общего чата и push. Список должностей сортируется по уровню
  от высоких к низким (`sort_order` уточняет порядок внутри одного уровня). Фильтры
  «сотрудник с активной должностью» в SQL берут `access_roles.has_active_role_sql(alias)` /
  `has_any_role_sql(alias, placeholders)`.
- Вход и сессии не зависят от справочника: пускает только `users.is_active`, а должность вне
  справочника или отключённая даёт уровень 0 (права fail-closed). Если активной должности нет
  ни у кого, `access_roles.initialize_schema` восстанавливает справочник по фактическим
  `users.role` и пишет CRITICAL в лог — иначе такая база не пускает никого и панель недостижима.
- Кириллица в коде и комментариях — норма проекта.
- JS/CSS правятся точечно; сборки нет, кэш сбрасывается версией в `sw.js`.
- Офлайн-кэш модулей — `localStorage` с версионным ключом `neft-cache:v2:<name>`
  (`app.js`: `cacheKeyFor`/`syncCache`/`dropCorruptCache`/`purgeLegacyCache`).
- Опциональные модули (`default_enabled: False`, напр. `iiko_sync`) создают схему идемпотентно, но до включения в панели не делают сетевых вызовов; их интерфейс живёт в панели управления, а не в отдельном экране.
- Документация проекта и модулей — в `docs/` (`design-guidelines.md`, `iiko-sync.md`, `editing-anchors.md`).
