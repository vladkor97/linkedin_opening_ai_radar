"""Парсинг Snowflake ID постов LinkedIn, дедупликация текста, предфильтр и расчёт приоритета."""

from __future__ import annotations

import hashlib
import math
import re
import time
from typing import Any

from radar.geo import strip_linkedin_card_header

# Регулярка для вытаскивания 64-битных Snowflake URN активностей, ugcPost и share постов LinkedIn
URN_RE = re.compile(r"(urn:li:(?:activity|ugcPost|share):(\d{18,20}))")

# Нижняя разумная граница эпохи для валидации Snowflake ID (2018-01-01 UTC в мс)
MIN_VALID_EPOCH_MS = 1_514_764_800_000

# Универсальные маркеры найма на русском и английском (включая «клиент ищет», «нужен», «пишите в тг»)
GENERIC_HIRING_RE = re.compile(
    r"(\bwe['’]?re\s+hiring\b|\bhiring\b|\blooking\s+for\b|\bopen\s+role\b|\bopen\s+position\b|"
    r"\bjoin\s+(?:our|my)\s+team\b|\bdm\s+me\b|\bsend\s+(?:your\s+)?(?:cv|resume)\b|\bjob\s+opening\b|"
    r"#hiring\b|#headofai\b|ищем|ищет|ищут|ищу\s+в\s+команду|нужен\s+|ваканси[яиюй]|нанимаем|нанимает|"
    r"в\s+поиске|в\s+команду|присылайте\s+резюме|пишите\s+(?:мне\s+)?в\s+(?:лс|тг|личку))",
    re.IGNORECASE,
)

URL_STRIP_RE = re.compile(r"https?://\S+")
UI_NOISE_RE = re.compile(
    r"(\bsee\s+more\b|\bещё\b|\bfollow\b|\bотслеживать\b|\breposted\s+this\b|\bподелился\s+этим\b)",
    re.IGNORECASE,
)
NON_WORD_RE = re.compile(r"[^\w\s]+", re.UNICODE)
WHITESPACE_RE = re.compile(r"\s+")

CYRILLIC_RE = re.compile(r"[а-яёА-ЯЁ]")
LATIN_RE = re.compile(r"[a-zA-Z]")

# Маркер относительного возраста в шапке карточки LinkedIn («3d •», «6h • Edited», «3w •», «5 дн •»)
HEADER_REL_AGE_RE = re.compile(
    r"(?:^|\n|•)\s*(\d{1,2})\s*(m|min|мин|h|hr|hrs|ч|час|d|д|дн|w|wk|нед|mo|мес)\.?(?=\s*(?:•|\n|$))",
    re.IGNORECASE,
)


def parse_relative_age_offset_sec(raw_text: str) -> float | None:
    """Извлекает смещение возраста поста в секундах из шапки карточки LinkedIn (если URN скрыт SDUI)."""
    if not raw_text:
        return None
    header_slice = raw_text[:360]
    match = HEADER_REL_AGE_RE.search(header_slice)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    if unit in {"m", "min", "мин"}:
        return float(amount * 60)
    if unit in {"h", "hr", "hrs", "ч", "час"}:
        return float(amount * 3600)
    if unit in {"d", "д", "дн"}:
        return float(amount * 86400)
    if unit in {"w", "wk", "нед"}:
        return float(amount * 7 * 86400)
    if unit in {"mo", "мес"}:
        return float(amount * 30 * 86400)
    return None


def extract_snowflake_timestamp(
    primary_urn: str,
    nested_urns: list[str] | None = None,
    raw_text: str = "",
    now_sec: float | None = None,
) -> tuple[str, float]:
    """
    Извлекает исходный URN и точный Unix-таймстемп создания поста из 64-битного Snowflake ID.
    На репостах выбирает самый старый валидный URN внутри карточки, а для SDUI-карточек без URN парсит шапку («3d •»).
    """
    now = now_sec if now_sec is not None else time.time()
    max_valid_ms = int((now + 86400) * 1000)

    candidates: list[tuple[int, str]] = []
    sources = [primary_urn, *(nested_urns or []), raw_text]

    for chunk in sources:
        if not chunk:
            continue
        for full_urn, numeric_part in URN_RE.findall(chunk):
            uid = int(numeric_part)
            created_ms = uid >> 22
            if MIN_VALID_EPOCH_MS <= created_ms <= max_valid_ms:
                candidates.append((created_ms, full_urn))

    if not candidates:
        rel_offset = parse_relative_age_offset_sec(raw_text)
        if rel_offset is not None:
            return primary_urn, max(0.0, now - rel_offset)
        return primary_urn, now

    oldest_ms, original_urn = min(candidates, key=lambda item: item[0])
    return original_urn, oldest_ms / 1000.0


def compute_text_fingerprint(text: str) -> str:
    """Строит устойчивый SHA-256 отпечаток смыслового текста поста без плавающих таймстемпов шапки."""
    body = strip_linkedin_card_header(text)
    cleaned = URL_STRIP_RE.sub(" ", body)
    cleaned = UI_NOISE_RE.sub(" ", cleaned)
    cleaned = NON_WORD_RE.sub(" ", cleaned.lower())
    cleaned = WHITESPACE_RE.sub(" ", cleaned).strip()
    canonical = cleaned[:700]
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def detect_language(text: str) -> str:
    """Определяет основной язык тела поста ('ru' или 'en') без учёта английского UI LinkedIn."""
    body = strip_linkedin_card_header(text)
    cyr_count = len(CYRILLIC_RE.findall(body))
    lat_count = len(LATIN_RE.findall(body))
    total = cyr_count + lat_count
    if total == 0:
        return "en"
    if cyr_count >= 10 and (cyr_count / total) >= 0.18:
        return "ru"
    return "en"


def has_hiring_signal(text: str, role_titles: list[str] | None = None) -> bool:
    """Проверяет наличие универсальных маркеров найма или кастомных целевых ролей пользователя."""
    if not text or len(text.strip()) < 35:
        return False
    if GENERIC_HIRING_RE.search(text):
        return True
    if role_titles:
        lowered = text.lower()
        for title in role_titles:
            clean_t = title.strip().lower()
            if len(clean_t) >= 3 and clean_t in lowered:
                return True
    return False


def build_post_url(urn: str) -> str:
    """Формирует прямую ссылку на пост в LinkedIn по его URN."""
    return f"https://www.linkedin.com/feed/update/{urn}/"


def compute_priority_score(
    fit_score: int,
    role_tier: str,
    created_at_sec: float,
    scoring_cfg: dict[str, Any],
    is_cis_author: bool = False,
    prefer_cis_authors: bool = False,
    role_focus: str = "product_strategy",
    requires_tech_degree: bool = False,
    now_sec: float | None = None,
) -> float:
    """
    Вычисляет итоговый приоритет вакансии:
    - Сохраняет широкий охват на входе (>= min_fit_score), но понижает позиции с уклоном в чистый ML Engineering
      или с жёстким требованием профильного диплома CS/Math, чтобы продуктовые роли шли выше.
    """
    min_fit = int(
        scoring_cfg.get("min_fit_score_ru", scoring_cfg.get("min_fit_score", 45))
        if is_cis_author
        else scoring_cfg.get("min_fit_score_en", scoring_cfg.get("min_fit_score", 52))
    )
    if fit_score < min_fit:
        return 0.0

    now = now_sec if now_sec is not None else time.time()
    age_hours = max(0.0, (now - created_at_sec) / 3600.0)
    max_age_hours = float(
        scoring_cfg.get("max_age_hours_ru", scoring_cfg.get("max_age_hours", 840.0))
        if is_cis_author
        else scoring_cfg.get("max_age_hours_en", scoring_cfg.get("max_age_hours", 264.0))
    )
    if age_hours > max_age_hours:
        return 0.0

    half_life = max(1.0, float(scoring_cfg.get("freshness_half_life_hours", 48.0)))
    freshness = 100.0 * math.exp(-math.log(2.0) * (age_hours / half_life))

    if role_tier == "tier_1":
        tier_bonus = float(scoring_cfg.get("tier_1_bonus", 8.0))
    elif role_tier == "tier_2":
        tier_bonus = float(scoring_cfg.get("tier_2_bonus", 0.0))
    else:
        tier_bonus = -6.0

    cis_bonus = float(scoring_cfg.get("cis_author_bonus", 9.0)) if (prefer_cis_authors and is_cis_author) else 0.0

    if role_focus == "pure_ml_eng":
        focus_adj = -18.0
    elif role_focus == "hybrid_tech":
        focus_adj = -7.0
    else:
        focus_adj = 2.0

    degree_adj = -5.0 if requires_tech_degree else 0.0

    raw_priority = 0.68 * float(fit_score) + 0.32 * freshness + tier_bonus + cis_bonus + focus_adj + degree_adj
    return round(min(100.0, max(1.0, raw_priority)), 2)


def format_relative_age_ru(created_at_sec: float, now_sec: float | None = None) -> tuple[str, str]:
    """Возвращает человекочитаемый возраст поста и категорию свежести для UI."""
    now = now_sec if now_sec is not None else time.time()
    age_hours = max(0.0, (now - created_at_sec) / 3600.0)

    if age_hours < 1.0:
        mins = max(1, int(age_hours * 60))
        return f"{mins} мин назад", "hot"
    if age_hours < 24.0:
        hrs = max(1, round(age_hours))
        badge = "hot" if age_hours <= 8.0 else "fresh"
        return f"{hrs} ч назад", badge
    days = age_hours / 24.0
    days_int = max(1, round(days))
    if days <= 3.5:
        return f"{days_int} дн назад", "warm"
    return f"{days_int} дн назад", "aging"


def smart_truncate_note(note: str, limit: int = 200) -> str:
    """Гарантирует укладку заметки для коннекта в жёсткий лимит LinkedIn (<= 200 символов)."""
    clean = WHITESPACE_RE.sub(" ", note).strip()
    if len(clean) <= limit:
        return clean
    cut = clean[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:-")
    return f"{cut}…"
