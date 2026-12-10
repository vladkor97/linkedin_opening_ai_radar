"""Тесты парсинга Snowflake URN (включая репосты), дедупликации, определения языка и формулы приоритета."""

from __future__ import annotations

from radar.snowflake import (
    compute_priority_score,
    compute_text_fingerprint,
    detect_language,
    extract_snowflake_timestamp,
    format_relative_age_ru,
    has_hiring_signal,
    smart_truncate_note,
)


def _make_urn_for_epoch_sec(epoch_sec: float, kind: str = "activity") -> str:
    """Генерирует валидный 64-битный Snowflake URN LinkedIn для заданного времени."""
    ms = int(epoch_sec * 1000)
    snowflake_id = (ms << 22) | 12345
    return f"urn:li:{kind}:{snowflake_id}"


def test_snowflake_extracts_oldest_urn_on_repost() -> None:
    now = 1_760_000_000.0
    original_ts = now - 5 * 86400  # Оригинальный пост вышел 5 дней назад
    repost_ts = now - 600  # Репост сделан 10 минут назад

    repost_urn = _make_urn_for_epoch_sec(repost_ts, "activity")
    orig_urn = _make_urn_for_epoch_sec(original_ts, "share")

    resolved_urn, resolved_sec = extract_snowflake_timestamp(
        primary_urn=repost_urn,
        nested_urns=[repost_urn, orig_urn],
        now_sec=now,
    )

    assert resolved_urn == orig_urn
    assert abs(resolved_sec - original_ts) < 1.0


def test_text_fingerprint_collapses_formatting_and_urls() -> None:
    post_a = "We're hiring a Head of AI! Apply here: https://lnkd.in/abc123 …see more"
    post_b = "We're hiring a Head of AI!!   Apply here: https://lnkd.in/xyz999"
    assert compute_text_fingerprint(post_a) == compute_text_fingerprint(post_b)


def test_language_detection_ru_vs_en() -> None:
    ru_text = "Ищем сильного Head of R&D / Директора по ИИ в продуктовый AI-стартап, удалёнка."
    en_text = "Looking for a Founding Head of AI to lead our 15-person ML & applied AI org."
    assert detect_language(ru_text) == "ru"
    assert detect_language(en_text) == "en"


def test_hiring_signal_detector() -> None:
    assert has_hiring_signal("Коллеги, ищем Head of AI в нашу команду в Дубае, пишите в ЛС!")
    assert has_hiring_signal("We are hiring a Chief AI Officer (CAIO) for our Series B platform.")
    assert not has_hiring_signal("Сегодня отличная погода, проехал 100 км на шоссейном велосипеде.")


def test_priority_keeps_5day_tier1_gem_below_fresh_tier1_but_above_cutoff() -> None:
    now = 1_760_000_000.0
    cfg = {
        "min_fit_score": 65,
        "max_age_hours": 240.0,
        "freshness_half_life_hours": 72.0,
        "tier_1_bonus": 8.0,
        "tier_2_bonus": 0.0,
    }

    fresh_tier1 = compute_priority_score(88, "tier_1", now - 2 * 3600, cfg, now_sec=now)
    five_day_tier1 = compute_priority_score(92, "tier_1", now - 120 * 3600, cfg, now_sec=now)
    fresh_tier2_cpo = compute_priority_score(84, "tier_2", now - 3 * 3600, cfg, now_sec=now)
    low_fit_fresh = compute_priority_score(50, "tier_1", now - 300, cfg, now_sec=now)
    too_old = compute_priority_score(95, "tier_1", now - 300 * 3600, cfg, now_sec=now)

    assert fresh_tier1 > five_day_tier1
    assert five_day_tier1 > 75.0
    assert fresh_tier1 > fresh_tier2_cpo
    assert low_fit_fresh == 0.0
    assert too_old == 0.0


def test_smart_truncate_note_strictly_within_200_chars() -> None:
    long_note = "Привет! " + ("Построил 2 R&D команды и вывел 22 AI-продукта на 80M пользователей, " * 5)
    truncated = smart_truncate_note(long_note, limit=200)
    assert len(truncated) <= 200
    assert truncated.endswith("…")


def test_relative_age_badges() -> None:
    now = 1_760_000_000.0
    label_hot, band_hot = format_relative_age_ru(now - 3 * 3600, now_sec=now)
    label_aging, band_aging = format_relative_age_ru(now - 6 * 86400, now_sec=now)
    assert band_hot == "hot"
    assert "ч" in label_hot
    assert band_aging == "aging"
    assert "6 дн" in label_aging


def test_ml_engineering_and_tech_degree_lower_priority_without_dropping_vacancy() -> None:
    now = 1_760_000_000.0
    cfg = {"min_fit_score": 52, "max_age_hours": 720.0, "freshness_half_life_hours": 96.0}

    pure_product = compute_priority_score(
        85, "tier_1", now - 24 * 3600, cfg, role_focus="product_strategy", requires_tech_degree=False, now_sec=now
    )
    hybrid_degree = compute_priority_score(
        72, "tier_1", now - 24 * 3600, cfg, role_focus="hybrid_tech", requires_tech_degree=True, now_sec=now
    )
    pure_ml = compute_priority_score(
        58, "tier_1", now - 24 * 3600, cfg, role_focus="pure_ml_eng", requires_tech_degree=True, now_sec=now
    )

    assert pure_product > hybrid_degree > pure_ml > 0.0


def test_sdui_header_relative_age_fallback_when_no_snowflake_urn() -> None:
    now = 1_760_000_000.0
    card_3d = (
        "Feed post\n\nNatalia Lebedeva • 2nd\nCEO Agency | Executive search\n"
        "3d • \nFollow\nНаш клиент строит AI с нуля и ищет Head of AI Hub!"
    )
    urn, created_ts = extract_snowflake_timestamp(
        primary_urn="urn:li:sdui:deadbeef12345678",
        raw_text=card_3d,
        now_sec=now,
    )
    assert urn == "urn:li:sdui:deadbeef12345678"
    assert abs((now - created_ts) - 3 * 86400.0) < 1.0

    # Дефолтный порог 240ч (10 дней) должен отсекать 3-недельные посты
    stale_3w_score = compute_priority_score(90, "tier_1", now - 21 * 86400.0, {}, now_sec=now)
    fresh_6h_score = compute_priority_score(84, "tier_1", now - 6 * 3600.0, {}, now_sec=now)
    week_7d_score = compute_priority_score(84, "tier_1", now - 7 * 86400.0, {}, now_sec=now)
    assert stale_3w_score == 0.0
    assert fresh_6h_score > week_7d_score + 15.0
