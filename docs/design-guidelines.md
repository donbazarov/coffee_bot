# Дизайн-гайдлайны Crew Desk

Единый источник истины по визуальному дизайну и UI-компонентам основного приложения Crew Desk (`bot/web/templates/index.html`, `login-wait.html`, `bot/web/static/app.css`).  
Эталон компоновки, типографики и работы с токенами — модуль **«Личная страница»** (`#profile-view`, `#employee-view`, `cabinet.js`).

> **Область действия:** основной SPA Crew Desk и экраны входа. Гостевая витрина `/stories` (`templates/stories.html`, `static/stories/*`) развивается как отдельная страница.

---

## 1. Эстетика и правило «анти-нейрослопа»

**Формула стиля:** *Liquid Glass поверх тёплого редакционного утилитаризма.*  
Поверхности полупрозрачные с размытием (`backdrop-filter`) и мягкой геометрией, но иерархия информации держится на строгой типографике, `tabular-nums`, ясных 1px-границах и сдержанных цветовых акцентах — без декоративного шума.

### Запрещено (анти-паттерны)

| Что нельзя | Почему | Как правильно |
| --- | --- | --- |
| Подбрасывать статичные `.panel` на `:hover` (`translateY`, яркая тень) | Создаёт дёрганый шум на формах, таблицах и графиках | Hover меняет цвет/бордер только у реально кликабельных строк и карточек (`.cabinet-history-row`, `.task-card`, `.chat-item`) |
| Сдвигать текст меню вбок (`padding-left` на `:hover`) | Ломает вертикальную ось сайдбара | Менять только фон (`rgba(var(--hl), .06)`) и цвет текста |
| Неоновые свечения (`box-shadow: 0 0 10px ...`), вечные пульсации (`ping` / `pulse`) | Визуальный спам и ощущение «шаблонного ИИ-макета» | Статичные точки-индикаторы, спокойная смена состояния по взаимодействию; пульсация — только у реального индикатора ожидания (`wait-dot`) |
| Англицизмы/техно-сленг в копирайте (`To Do`, `// DROP ZONE //`) | Разрушает цельность русского рабочего интерфейса | Живые русские формулировки (`К выполнению`, `Удаление задачи`) |
| Эмодзи как UI-иконки (`☕`, `🔒`, `✓`, `⚙`) | На разных ОС/iOS заменяются пёстрыми системными картинками | Инлайновый SVG-спрайт `<svg class="icon" aria-hidden="true"><use href="#i-...">` |
| Захардкоженные HEX/RGB в компонентах и локальные шкалы `--task-r-*` / `--lg-r-*` | Ломают светлую/тёмную тему и личный акцент `--accent` | Только токены из `:root` / `[data-theme="light"]` |

---

## 2. Токены, темы и 4 слоя Liquid Glass

### Цветовые режимы и акцент
- Пользователь переключает тему (`system` / `light` / `dark` → `data-theme="light|dark"` на `<html>`) и личный `--accent` (дефолт `#f47369`).
- **Критическое правило каскада:** переменные, вычисленные через `color-mix()` от `--mint`, `--caution`, `--info`, `--accent` (`--mint-soft`, `--mint-line`, `--caution-soft`, `--caution-line`, `--info-soft`, `--info-line`), **обязательно** дублируются в `[data-theme="light"]`, иначе браузер унаследует вычисленные тёмные значения.
- Семантика статусов:
  - успех / норма / активно: `--mint`, `--mint-soft`, `--mint-line`
  - предупреждение / в работе / скоро: `--caution`, `--caution-soft`, `--caution-line`
  - нейтрально-информационный (не обслуживалось): `--info`, `--info-soft`, `--info-line`
  - ошибка / просрочено / удаление: `--danger-text`, `--danger-soft`, `--danger-line`, `--warn`
- Цвета кофеен (`--point-color`, `--point-uy`, `--point-de`) применяются **только** через левую полосу карточки `border-left: 3px solid ...`, точку `.point-swatch` или приглушённый бейдж точки — не заливать ими целые панели.

### Иерархия поверхностей (4 слоя)
1. **Слой 1 — крупные стеклянные поверхности** (`--r-panel: 20px`, `--lg-fill`, `--lg-border`, `--lg-edge`, `--lg-drop`): `.panel`, `.schedule-summary`, `.level-panel`, `.achievements-panel`, `.branch-card`, `.drink-card`, `.task-board`, `dialog:not(.media-viewer)`, `.toast`, `.dock`. Используют `blur(12px) saturate(1.5)` + прогрессивный `url(#lg-refraction)` на десктопе (на мобильном — плоский `blur(10px)`).
2. **Слой 2 — плотное стекло для навигации и оверлеев** (`--lg-drawer`, `blur(18px) saturate(1.25)`): `.drawer`, `.notif-panel`, `.page-link-popup`, `.chat-attach-menu`, `.chat-mentions`, `.chat-msg-menu`, `.kb-tree-fab`, `.control-tree-fab`.
3. **Слой 3 — внутренние плитки и строки** (`--r-tile: 14px`, `--lg-tile`, `1px solid var(--lg-border)`, `blur(10px)` без преломления): `.theme-switch`, `.cabinet-norm`, `.cabinet-point-card`, `.analytics-metric`, `.workload-metric`, `.maintenance-card`, `.task-card`, `.announcement`, `.role-row`, `.iiko-log-row`.
4. **Слой 4 — непрозрачные контролы** (`--r-control: 12px`): `.button`, `.icon-button` (`--lg-btn` или заливка `--accent`), поля ввода (`--field-bg`).
- Поддержка сквиркла (`@supports (corner-shape: squircle)`) включена для слоёв 1–4, кроме `.chip`, `999px`-пилюль и `6px`-бейджей.
- Анимированный фон `#glass-bg` и `.glass-vignette` активны только на авторизованных экранах (`body[data-authenticated="true"]`), не затрагивая экран входа.

### Шкалы радиусов, отступов, типографики и слоёв
- **Радиусы:** `--r-panel: 20px`, `--r-tile: 14px`, `--r-control: 12px`, `--r-badge: 6px`, `--r-pill: 999px`, `--r-dock: 22px`.
- **Отступы (сетка 4px):** `--space-1: 4px`, `--space-2: 8px`, `--space-3: 12px`, `--space-4: 16px`, `--space-5: 24px`, `--space-6: 32px`. Ритм между блоками задаёт `gap` контейнера (`.view` через `--view-gap`, `.panel` через `--panel-gap`), а не внешние `margin` детей.
- **Типографика:** `--sans` (`Montserrat`) для заголовков и текста, `--mono` (`DM Mono`) для eyebrow, бейджей, дат и чисел. На всех числах и метриках включать `font-variant-numeric: tabular-nums`.
  - Шкала кеглей: `--fs-1: 10px` (минимальный пол для подписей/eyebrow/бейджей), `--fs-2: 12px`, `--fs-3: 13px`, `--fs-4: 15px`, `--fs-5: 18px`, `--fs-6: 22px`, `--fs-7: 28px`. Дробные размеры (`9.5px`, `12.5px`, `13.5px`) не использовать.
  - Единственное исключение ниже `10px`: плотные ячейки сетки календаря (`.calendar-event-*`) и 31-дневной матрицы смен (`.matrix-*`), а также логотип `.brand-name small`.
- **Слои (`z-index`):** только через `--z-bg (-1)`, `--z-sticky (10)`, `--z-dropdown (20)`, `--z-dock (30)`, `--z-drawer (40)`, `--z-toast (50)`, `--z-modal (60)` (и `calc(var(--z-*) + N)` для локальных пар).

---

## 3. Канонические компоненты

### Экран и панель
```html
<section class="view" id="my-view" hidden>
  <div class="section-heading">
    <div><p class="eyebrow">РАЗДЕЛ</p><h2>Заголовок</h2></div>
    <button class="button button-primary" type="button">Действие</button>
  </div>
  <section class="panel">
    <div class="panel-heading">
      <div><p class="eyebrow">ПОДРАЗДЕЛ</p><h3>Блок</h3></div>
      <span class="panel-index">0</span>
    </div>
    <!-- содержимое без собственных верхних/нижних margin -->
  </section>
</section>
```
Витринные панели (Обзор, Герой кабинета, Прогресс) могут добавлять мягкий градиент `linear-gradient(140deg, var(--accent-faint), transparent 45%), var(--lg-fill)`.

### Переключатель вкладок (единый сегмент-контрол)
Используй `.theme-switch` (или класс с идентичной геометрией трека `--lg-tile`, `--r-tile`, `padding: 3px`, `min-height: 36px` на кнопках, `44px` на мобильном; активная кнопка — `background: var(--surface-raised)`, `color: var(--text)`, `font-weight: 600`):
```html
<div class="theme-switch" role="tablist" aria-label="Вкладки">
  <button type="button" role="tab" aria-selected="true" class="is-selected">Сводка</button>
  <button type="button" role="tab" aria-selected="false">Настройки</button>
</div>
```

### Бейджи vs фильтры-чипы
- **Статус-бейджи, уровни, метки точек, теги категорий** — строгие прямоугольники со скруглением `--r-badge` (`6px`), `padding: 3px 8px`, `font: 500 var(--fs-1)/1.25 var(--mono)`, `letter-spacing: .05em`, `text-transform: uppercase`.
- **Интерактивные фильтры** (`.chip` внутри `.chip-row`) — компактные пилюли `--r-pill` (`999px`), `padding: 6px 13px`, `font-size: var(--fs-2)`.

### Кнопки и поля ввода
- Кнопки: `.button` + `.button-primary` (акцентная) / `.button-quiet` (вторичная), иконочные — `.icon-button`. Высота `40px` (`34px` внутри `.panel-heading`).
- Поля `<input>`, `<select>`, `<textarea>` автоматически наследуют базовый вид из `:where(...)` (`min-height: 40px`, `--r-control`, `--field-bg`, `--line-strong`). Для пар «подпись ↔ поле» в настройках используй `.setting-row` или `.module-setting` (тумблер).

### KPI-плитки и карточки точек
- Метрика: плитка `--lg-tile` с рамкой `var(--lg-border)` и `--r-tile`; сверху подпись `10px var(--mono)` uppercase (`--muted`), крупное значение `20–22px` с `tabular-nums`, внизу пояснение `10px` (`--dim`).
- Карточка точки продаж: та же плитка + `border-left: 3px solid var(--point-color, var(--accent))` (единый приём для кабинета, аналитики, ТО и расчёта часов).

### Пустые состояния и иконки
- Пустое состояние: `<p class="empty-state">Пока ничего нет</p>`.
- Иконки: только `<svg class="icon" aria-hidden="true"><use href="#i-..."></use></svg>` из спрайта в `index.html`. Новые символы добавлять с `viewBox="0 0 24 24"`, `fill="none"`, `stroke="currentColor"`, `stroke-width="1.9"`, `stroke-linecap="round"`, `stroke-linejoin="round"`.

---

## 4. Адаптив, PWA и доступность

- **Брейкпоинты:** `1024px` (фиксированный сайдбар `.drawer` справа от которого идёт `.main-area`), `760px` (мобильная вёрстка + плавающий нижний док `.dock`).
- **Тач-таргеты на `@media (max-width: 760px)`:**
  - Основные кнопки, вкладки, инпуты и селекты — минимум `44px` по высоте (`40px` допускается для плотных вторичных действий в строках).
  - На инпутах на мобильном обязательно `font-size: 16px`, чтобы iOS Safari не приближал страницу при фокусе.
  - **Исключения (не раздувать):** `.chip` (компактная таблетка фильтра) и ячейки сетки календаря/матрицы.
- **Производительность стекла:** на `@media (pointer: coarse), (max-width: 760px)` отключать SVG-фильтр `url(#lg-refraction)`, оставляя обычный `backdrop-filter: blur(10px)`.
- **Доступность:** видимый `:focus-visible`, `aria-label` на иконочных кнопках, `prefers-reduced-motion: reduce`, контраст текста ≥ `4.5:1` в обеих темах.

---

## 5. Чеклист перед коммитом UI-правки

1. Нет захардкоженных HEX-цветов вне `:root` / `[data-theme="light"]` (кроме фото-оверлеев и белого фона QR).
2. Проверены **обе** темы (`light` и `dark`) и нестандартный `--accent`.
3. Нет новых эмодзи в разметке/JS вместо `#i-*`.
4. Нет новых «прыгающих» `:hover` на статичных блоках, нет сдвигов меню, нет дробных или `<10px` шрифтов вне календаря.
5. Новые табы используют сегмент-контрол, новые бейджи — `--r-badge`, карточки точек — `border-left: 3px`.
6. Прогнан `node --check` для изменённых `.js`, проверен баланс `{}` в `app.css` и уникальность составных якорей при правках `index.html`.
