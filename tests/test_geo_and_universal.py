"""Тесты определения страны ремоута, русскоязычных авторов, очистки шапки LinkedIn и генерации запросов."""

from __future__ import annotations

import json

from radar.config import EXAMPLE_CONFIG_PATH, build_content_search_url, load_config
from radar.geo import (
    count_boolean_operators,
    detect_cis_author,
    extract_real_author_from_card_text,
    generate_search_queries_from_roles,
    infer_geo_and_format,
)
from radar.snowflake import compute_text_fingerprint, has_hiring_signal


def test_aging_timestamp_in_header_produces_identical_fingerprint() -> None:
    card_39m = (
        "Feed post\n\nRohan Mehta\n\n• 2nd\n\nEVP @ GNC\n\n39m •\n\nFollow\n\n"
        "We are hiring a Senior Director, Head of AI in the United States (Remote)."
    )
    card_2h = (
        "Feed post\n\nRohan Mehta\n\n• 2nd\n\nEVP @ GNC\n\n2h • Edited •\n\nFollow\n\n"
        "We are hiring a Senior Director, Head of AI in the United States (Remote)."
    )
    assert compute_text_fingerprint(card_39m) == compute_text_fingerprint(card_2h)


def test_extract_real_author_skips_social_liker_and_degree_badge() -> None:
    raw_card = (
        "Feed post\n\n"
        "Olga Belova likes this\n\n"
        "Pavel Orlov\n\n"
        "• 2nd\n\n"
        "12+ years at T-Bank & Sber | Product Director\n\n"
        "1d •\n\nFollow\n\n"
        "Hiring Head of AI Product for our team!"
    )
    author, headline = extract_real_author_from_card_text(raw_card, "Olga Belova", "• 2nd")
    assert author == "Pavel Orlov"
    assert headline == "12+ years at T-Bank & Sber | Product Director"


def test_detect_cis_author_on_english_and_russian_posts() -> None:
    # Русскоязычная основательница с постом на английском языке
    assert detect_cis_author(
        author_name="Yana Morozova",
        author_headline="Talent Partner @ AI Startup",
        post_text="Urgent Hiring: Chief Product Officer (Remote, US)",
        post_language="en",
    ) is True

    # Английский пост с маркером опыта в СНГ / Telegram
    assert detect_cis_author(
        author_name="Alex M.",
        author_headline="Ex-Yandex ML Lead | tg: @alex_ai",
        post_text="Looking for a Founding Head of R&D.",
        post_language="en",
    ) is True

    # Зарубежный автор без маркеров СНГ (включая спам-рекрутеров из Камбоджи с Telegram)
    assert detect_cis_author(
        author_name="Oliver Bennett",
        author_headline="Founder @ TalentHub | UK & US",
        post_text="I am hiring a Head of AI for a London digital health company.",
        post_language="en",
    ) is False
    assert detect_cis_author(
        author_name="Sok Dara",
        author_headline="HR Recruiter at Kohsi (Cambodia)",
        post_text="We urgently seek candidates, contact Telegram: @kohsi_hr",
        post_language="en",
    ) is False


def test_infer_geo_and_format_identifies_remote_countries() -> None:
    fmt_us, reg_us, lbl_us = infer_geo_and_format(
        "We're hiring a VP of AI Engineering in United States (Remote). EST/PST hours."
    )
    assert fmt_us == "remote"
    assert reg_us == "us_ca"
    assert "США" in lbl_us

    fmt_mena, reg_mena, lbl_mena = infer_geo_and_format(
        "Ищем Head of AI, Дубай / ОАЭ, возможна удалёнка."
    )
    assert fmt_mena == "remote"
    assert reg_mena == "mena"
    assert "MENA" in lbl_mena or "ОАЭ" in lbl_mena

    fmt_glob, reg_glob, lbl_glob = infer_geo_and_format(
        "Hiring Chief AI Officer — Global Remote, work from anywhere in the world!"
    )
    assert fmt_glob == "remote"
    assert reg_glob == "global"
    assert "Global" in lbl_glob


def test_generate_search_queries_for_arbitrary_user_profession() -> None:
    queries = generate_search_queries_from_roles(
        tier_1_titles=["Golang Developer", "Senior Go Engineer", "Lead Go", "Principal Go", "Разработчик Go"],
        tier_2_titles=["Backend Team Lead", "Engineering Manager"],
        include_russian=True,
        include_english=True,
    )
    assert len(queries) >= 6
    # Жёсткий эмпирический инвариант LinkedIn: ни один запрос не должен содержать > 5 операторов AND/OR
    for q in queries:
        assert count_boolean_operators(q["query"]) <= 5, f"Слишком много булевых операторов: {q}"

    net_q = next(q for q in queries if q["id"] == "net_first_following_roles")
    assert net_q["posted_by"] == ["first", "following"]
    url = build_content_search_url(net_q["query"], net_q["default_period"], net_q["sort_by"], net_q["posted_by"])
    assert "origin=FACETED_SEARCH" in url
    assert "postedBy=%5B%22first%22%2C%20%22following%22%5D" in url or "postedBy=%5B%22first%22%2C%22following%22%5D" in url

    ru_queries = [q for q in queries if q["id"].startswith("ru_")]
    assert len(ru_queries) >= 4
    assert all(q.get("default_period") == "none" for q in ru_queries)
    assert all(q.get("sort_by") == "date_posted" for q in ru_queries)
    ru_url = build_content_search_url(ru_queries[0]["query"], ru_queries[0]["default_period"], ru_queries[0]["sort_by"])
    assert "datePosted" not in ru_url
    assert "sortBy=%5B%22date_posted%22%5D" in ru_url
    # Ручной бенчмарк: некавычечные «X вакансия» / «ищем X» дают шум, вместо них «роль + тг|tg|личные»
    assert any(q["id"].startswith("ru_tg_") for q in ru_queries)
    assert not any(q["id"].startswith(("ru_unquoted_", "ru_semantic_")) for q in ru_queries)


def test_sweep_plan_includes_watch_sources_with_ru_window() -> None:
    from radar.config import build_sweep_plan

    cfg = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    cfg["sweep"]["watch_sources"] = [
        {"id": "agg_test", "url": "https://www.linkedin.com/company/my-vacancy/posts/"},
        {"id": "bad", "url": "https://evil.example.com/"},
    ]
    plan = build_sweep_plan(cfg)
    watch = [s for s in plan if s["id"].endswith("_watch")]
    assert [s["id"] for s in watch] == ["agg_test_watch"]
    assert watch[0]["source"] == "cis_search"
    assert watch[0]["max_age_hours"] == 840.0
    assert watch[0]["chronological"] is False


def test_configured_queries_strictly_obey_linkedin_5_boolean_operator_limit() -> None:
    live_cfg = load_config()
    example_cfg = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    for cfg_obj in (live_cfg, example_cfg):
        for item in cfg_obj["sweep"]["search_queries"]:
            ops = count_boolean_operators(item["query"])
            assert ops <= 5, f"Запрос {item['id']} имеет {ops} операторов (>5 обнуляет выдачу LinkedIn): {item['query']}"


def test_agency_ru_post_pattern_triggers_signal_and_slavic_author() -> None:
    post_text = (
        "Наш клиент, крупный международный B2C-продукт, строит AI с нуля и ищет Head of AI Hub! "
        "Бэкграунд: профильное техническое образование (Computer Science, математика, информатика). "
        "Пишите мне в тг @recruiter_example #AI #HeadOfAI #Hiring"
    )
    assert has_hiring_signal(post_text) is True
    assert detect_cis_author("Natalia Lebedeva", "CEO Agency | Executive search", post_text, "ru") is True
    assert detect_cis_author("Natali Lebedeva", "CEO Agency", "Hiring Head of AI Hub globally", "en") is True


def test_custom_role_titles_trigger_hiring_signal_without_hardcode() -> None:
    text = "Кто знает сильного Product Designer в финтех стартап? Порекомендуйте, пожалуйста."
    assert has_hiring_signal(text, role_titles=["Product Designer", "UX Lead"]) is True
