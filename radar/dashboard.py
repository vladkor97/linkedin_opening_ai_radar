"""Рендеринг HTML-шаблона дашборда с фильтрами локаций, RU-комьюнити и окном настроек профиля."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from typing import Any

from radar.dashboard_assets import DASHBOARD_CLIENT_JS, DASHBOARD_CSS
from radar.snowflake import format_relative_age_ru


def enrich_matches_for_view(matches: list[dict[str, Any]], now_sec: float | None = None) -> list[dict[str, Any]]:
    """Добавляет вычисляемые поля возраста и свежести для отображения и фильтрации карточек."""
    now = now_sec if now_sec is not None else time.time()
    enriched = []
    for item in matches:
        created_ts = float(item["created_at"])
        age_label, freshness_band = format_relative_age_ru(created_ts, now_sec=now)
        age_hours = round(max(0.0, (now - created_ts) / 3600.0), 1)
        enriched.append(
            {
                **item,
                "age_hours": age_hours,
                "age_label": age_label,
                "freshness_band": freshness_band,
            }
        )
    return enriched


def _safe_json_for_script_tag(data: Any) -> str:
    """Сериализует данные в JSON с экранированием закрывающих тегов и спецсимволов HTML."""
    raw = json.dumps(data, ensure_ascii=False)
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _escape_html_text(val: str) -> str:
    return (
        val.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_dashboard_html(
    matches: list[dict[str, Any]],
    stats: dict[str, Any],
    profile_title: str = "LinkedIn Job Radar",
    live_server: bool = True,
    csp_nonce: str | None = None,
    now_sec: float | None = None,
) -> tuple[str, str]:
    """Генерирует полный HTML дашборда и возвращает кортеж (html, sha256_script_hash)."""
    enriched = enrich_matches_for_view(matches, now_sec=now_sec)
    bootstrap_json = _safe_json_for_script_tag(
        {
            "matches": enriched,
            "stats": stats,
            "profileTitle": profile_title,
            "liveServer": live_server,
        }
    )

    script_hash = base64.b64encode(hashlib.sha256(DASHBOARD_CLIENT_JS.encode("utf-8")).digest()).decode("ascii")
    nonce_attr = f' nonce="{csp_nonce}"' if csp_nonce else ""
    safe_title = _escape_html_text(profile_title)

    meta_csp = ""
    if not live_server:
        meta_csp = (
            f'<meta http-equiv="Content-Security-Policy" '
            f'content="default-src \'none\'; style-src \'unsafe-inline\'; '
            f'script-src \'sha256-{script_hash}\'; base-uri \'none\'; object-src \'none\';">'
        )

    html = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  {meta_csp}
  <title>{safe_title}</title>
  <style>{DASHBOARD_CSS}</style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div class="topbar-left">
        <h1 id="radar-title">{safe_title}</h1>
        <button id="open-calibrate-btn" type="button" class="action-btn">🎯 Калибровка поиска</button>
        <button id="open-settings-btn" type="button" class="action-btn">⚙️ Настроить под себя</button>
      </div>
      <div id="stats-bar" class="stats-bar"></div>
    </div>

    <div id="activity-banner" class="activity-banner" role="status" aria-live="polite"></div>

    <div class="controls">
      <div class="controls-row">
        <button type="button" class="tab-btn" data-status="new" aria-pressed="true">Новые</button>
        <button type="button" class="tab-btn" data-status="contacted" aria-pressed="false">Отписал</button>
        <button type="button" class="tab-btn" data-status="hidden" aria-pressed="false">Скрытые</button>
        <button type="button" class="tab-btn" data-status="all" aria-pressed="false">Все</button>

        <input id="search-input" class="search-input" type="search" placeholder="Поиск по компании, стране, автору или тексту…">
        <button id="refresh-btn" type="button" class="action-btn">Обновить</button>
      </div>

      <div class="controls-row">
        <select id="origin-select" class="filter-select" aria-label="Язык и происхождение автора">
          <option value="balanced_50_50">⚖️ Авторы: Баланс 50/50 (RU/СНГ + EN)</option>
          <option value="all">Авторы: Все подряд (по скору)</option>
          <option value="cis_any">🇷🇺 Русскоязычные авторы (RU + EN посты)</option>
          <option value="ru_post">Только посты на русском</option>
          <option value="cis_en_post">EN посты от RU/СНГ ребят</option>
          <option value="en_post">Все посты на английском</option>
          <option value="intl_only">Только зарубежные авторы (не СНГ)</option>
        </select>

        <select id="age-select" class="filter-select" aria-label="Свежесть постов">
          <option value="up_to_35d">Свежесть: Актуальные (до 5 нед)</option>
          <option value="24h">🔥 За 24 часа</option>
          <option value="3d">⚡ За 3 дня</option>
          <option value="7d">📅 За неделю (7 дн)</option>
          <option value="14d">За 2 недели (14 дн)</option>
          <option value="all">Все по возрасту</option>
        </select>

        <select id="geo-select" class="filter-select" aria-label="Регион и страна ремоута">
          <option value="all">Локация: Все страны</option>
          <option value="global">🌍 Global / Worldwide</option>
          <option value="us_ca">🇺🇸 США и Канада</option>
          <option value="eu_uk">🇪🇺 Европа и UK</option>
          <option value="mena">🇦🇪 MENA / ОАЭ</option>
          <option value="cis">🌐 СНГ / Кипр / Армения</option>
          <option value="apac_latam">🌏 APAC / LATAM</option>
          <option value="unknown">Страна не уточнена</option>
        </select>

        <select id="format-select" class="filter-select" aria-label="Формат работы">
          <option value="all">Формат: Любой</option>
          <option value="remote">📍 Только Remote</option>
          <option value="onsite_hybrid">🏢 Hybrid / Onsite</option>
        </select>

        <select id="tier-select" class="filter-select" aria-label="Приоритет роли">
          <option value="all">Роли: Все приоритеты</option>
          <option value="tier_1">Tier 1 (Главный приоритет)</option>
          <option value="tier_2">Tier 2 (Второй приоритет)</option>
        </select>

        <select id="focus-select" class="filter-select" aria-label="Профиль роли">
          <option value="all">Профиль: все совпадения</option>
          <option value="no_pure_ml">Без узкой специализации</option>
          <option value="product_only">Только точное попадание в профиль</option>
        </select>
      </div>
    </div>

    <main id="cards-container" class="cards-list"></main>
  </div>

  <dialog id="settings-dialog" class="settings-modal">
    <h2 style="margin:0;font-size:1.2rem;">Настройка профиля и ролей</h2>
    <div class="form-grid">
      <div class="form-field">
        <label for="cfg-title">Название дашборда</label>
        <input id="cfg-title" type="text" placeholder="Например: Senior Product / AI Radar">
      </div>
      <div class="form-field">
        <label for="cfg-tier1">Целевые роли — Приоритет 1 (через запятую)</label>
        <input id="cfg-tier1" type="text" placeholder="Head of AI, Head of R&D, CAIO, Руководитель R&D">
      </div>
      <div class="form-field">
        <label for="cfg-tier2">Смежные роли — Приоритет 2 (через запятую)</label>
        <input id="cfg-tier2" type="text" placeholder="CPO, Head of AI Product">
      </div>
      <div class="form-field">
        <label for="cfg-excluded">Стоп-слова (через запятую)</label>
        <input id="cfg-excluded" type="text" placeholder="Intern, Junior, Стажер">
      </div>
      <label class="check-row">
        <input id="cfg-prefer-cis" type="checkbox">
        <span>Повышать приоритет постам от русскоязычных авторов (+бонус к скору)</span>
      </label>
      <label class="check-row">
        <input id="cfg-regen-queries" type="checkbox">
        <span>Пересобрать поисковые запросы LinkedIn (RU + EN) автоматически из ролей выше</span>
      </label>
      <div class="form-field">
        <label for="cfg-resume-ru">Резюме на русском (для RU-вакансий)</label>
        <textarea id="cfg-resume-ru"></textarea>
      </div>
      <div class="form-field">
        <label for="cfg-resume-en">Резюме на английском (для EN-вакансий)</label>
        <textarea id="cfg-resume-en"></textarea>
      </div>
    </div>
    <div class="modal-footer">
      <button id="close-settings-btn" type="button" class="action-btn">Отмена</button>
      <button id="save-settings-btn" type="button" class="action-btn primary">Сохранить профиль</button>
    </div>
  </dialog>

  <dialog id="calibrate-dialog" class="settings-modal">
    <h2 style="margin:0;font-size:1.2rem;">🎯 Итеративная калибровка поиска</h2>
    <p id="cal-meta" style="margin:6px 0 0;font-size:0.85rem;opacity:0.85;"></p>

    <div class="cal-section">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
        <strong style="font-size:0.88rem;">Шаг 1. Сбор выборки по всем запросам</strong>
        <button id="arm-cal-sweep-btn" type="button" class="action-btn">📡 Включить глубокий обход для Chrome</button>
      </div>
    </div>

    <div class="cal-section">
      <strong style="font-size:0.88rem;">Шаг 2. Разметь 10–15 вакансий (👍 подходит / 🚫 не моя роль)</strong>
      <div id="cal-review-box"></div>
    </div>

    <div class="cal-section">
      <strong style="font-size:0.88rem;">Конверсия текущих запросов LinkedIn</strong>
      <div id="cal-queries-box" style="overflow-x:auto;"></div>
    </div>

    <div class="form-field" style="margin-top:14px;">
      <label for="cal-notes">Шаг 3. Что скорректировать на этой итерации (необязательно)</label>
      <input id="cal-notes" type="text" placeholder="Например: больше стартапов, не показывать банки и консалтинг">
    </div>

    <div id="cal-diagnosis" class="cal-diagnosis" style="display:none;margin-top:12px;"></div>

    <div class="modal-footer">
      <button id="close-calibrate-btn" type="button" class="action-btn">Закрыть</button>
      <button id="run-calibrate-btn" type="button" class="action-btn primary">🧠 Оптимизировать запросы и фильтры (agy)</button>
    </div>
  </dialog>

  <script id="radar-bootstrap" type="application/json">{bootstrap_json}</script>
  <script{nonce_attr}>{DASHBOARD_CLIENT_JS}</script>
</body>
</html>
"""
    return html, script_hash


def write_static_digest(
    output_path: Path,
    matches: list[dict[str, Any]],
    stats: dict[str, Any],
    profile_title: str = "LinkedIn Job Radar",
    now_sec: float | None = None,
) -> Path:
    """Сохраняет автономную HTML-копию дайджеста на диск для открытия напрямую без сервера."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    html, _ = render_dashboard_html(
        matches=matches,
        stats=stats,
        profile_title=profile_title,
        live_server=False,
        now_sec=now_sec,
    )
    output_path.write_text(html, encoding="utf-8")
    return output_path
