"""Тесты SQLite-репозитория: дедупликация батчей, подсчёт seen-streak, статусы лидов и cooldown."""

from __future__ import annotations

from pathlib import Path

from radar.storage import RadarStorage


def _urn(epoch_sec: float, seq: int) -> str:
    ms = int(epoch_sec * 1000)
    return f"urn:li:activity:{(ms << 22) | seq}"


def test_ingest_batch_deduplicates_and_tracks_consecutive_seen_streak(tmp_path: Path) -> None:
    store = RadarStorage(tmp_path / "radar.db")
    now = 1_760_000_000.0

    u1 = _urn(now - 3600, 1)
    u2 = _urn(now - 7200, 2)
    u3 = _urn(now - 10800, 3)

    batch_1 = [
        {"urn": u1, "source": "feed_recent", "text": "We're hiring a Head of AI for our US remote team, DM me!"},
        {"urn": u2, "source": "feed_recent", "text": "Обычный пост без найма про утренний кофе и пробежку в парке."},
    ]
    res1 = store.ingest_batch(batch_1, max_age_hours=240.0, source_key="feed_recent", now_sec=now)
    assert res1["newlyInserted"] == 2
    assert res1["candidateSignals"] == 1
    assert res1["tailConsecutiveSeen"] == 0

    # Второй батч: один новый пост в начале и два уже виденных в хвосте -> streak должен стать 2
    batch_2 = [
        {"urn": u3, "source": "feed_recent", "text": "Ищем Руководителя R&D / Head of RnD в AI-продукт, пишите в личку."},
        {"urn": u1, "source": "feed_recent", "text": "We're hiring a Head of AI for our US remote team, DM me!"},
        {"urn": u2, "source": "feed_recent", "text": "Обычный пост без найма про утренний кофе и пробежку в парке."},
    ]
    res2 = store.ingest_batch(batch_2, max_age_hours=240.0, source_key="feed_recent", now_sec=now)
    assert res2["newlyInserted"] == 1
    assert res2["alreadySeen"] == 2
    assert res2["tailConsecutiveSeen"] == 2

    # В очередь LLM должны попасть только 2 поста с маркерами найма (u1 и u3), а не про кофе (u2)
    pending = store.fetch_pending_posts()
    assert {p["original_urn"] for p in pending} == {u1, u3}


def test_save_match_and_status_transitions(tmp_path: Path) -> None:
    store = RadarStorage(tmp_path / "radar.db")
    now = 1_760_000_000.0
    u1 = _urn(now - 1800, 10)

    store.ingest_batch(
        [{"urn": u1, "source": "content_search", "text": "Hiring Chief AI Officer (CAIO) — global remote, DM directly."}],
        now_sec=now,
    )

    store.save_match(
        {
            "original_urn": u1,
            "role_tier": "tier_1",
            "fit_score": 93,
            "priority_score": 96.5,
            "company": "Acme AI",
            "role_title": "Chief AI Officer",
            "location_mode": "remote",
            "author_type": "founder",
            "language": "en",
            "match_reason": "Прямое попадание в опыт построения AI R&D.",
            "connect_note_200": "Hi! Built 2 AI R&D orgs (22+ AI products, 80M+ users). Let's connect!",
            "full_dm": "Full tailored pitch...",
        },
        now_sec=now,
    )

    assert len(store.list_matches("new")) == 1
    assert store.update_lead_status(u1, "contacted") is True
    assert len(store.list_matches("new")) == 0
    assert len(store.list_matches("contacted")) == 1


def test_rate_limit_cooldown_aborts_ingest(tmp_path: Path) -> None:
    store = RadarStorage(tmp_path / "radar.db")
    now = 1_760_000_000.0
    store.trigger_cooldown(hours=6.0, now_sec=now)

    in_cd, rem = store.is_in_cooldown(now_sec=now + 60)
    assert in_cd is True
    assert rem > 20_000

    res = store.ingest_batch(
        [{"urn": _urn(now, 99), "text": "Hiring Head of AI immediately in our startup"}],
        now_sec=now + 60,
    )
    assert res["abortSweep"] is True
    assert res["newlyInserted"] == 0


def test_sdui_synthetic_urn_preserves_fallback_created_at(tmp_path: Path) -> None:
    store = RadarStorage(tmp_path / "radar.db")
    now = 1_760_000_000.0
    four_days_ago = now - 4 * 86400

    res = store.ingest_batch(
        [
            {
                "urn": "urn:li:sdui:0123456789abcdef",
                "fallback_created_at": four_days_ago,
                "source": "feed_top",
                "text": "Ищем сильного Head of AI / CAIO в продуктовую команду, пишите в личку!",
            }
        ],
        now_sec=now,
    )
    assert res["newlyInserted"] == 1
    pending = store.fetch_pending_posts()
    assert len(pending) == 1
    assert abs(float(pending[0]["created_at"]) - four_days_ago) < 1.0


def test_repair_legacy_search_url_prefers_direct_urn_or_unique_quote() -> None:
    # Если есть share/ugcPost URN — формируется рабочая прямая ссылка /feed/update/urn:li:share:...
    direct = RadarStorage._repair_legacy_post_url(
        original_urn="urn:li:sdui:abc",
        latest_urn="urn:li:share:7534380829523943425",
        current_url="https://www.linkedin.com/search/results/content/?keywords=broad",
        post_text="Feed post\nAuthor\nRole\nWe are hiring a Founding Head of AI in Dubai!",
    )
    assert direct == "https://www.linkedin.com/feed/update/urn:li:share:7534380829523943425/"

    # Синтетический urn:li:activity (даёт «Пост не найден») переписывается на рабочий urn:li:share с тем же ID
    activity_fixed = RadarStorage._repair_legacy_post_url(
        original_urn="urn:li:activity:7535957336188674048",
        latest_urn="urn:li:activity:7535957336188674048",
        current_url="https://www.linkedin.com/feed/update/urn:li:activity:7535957336188674048/",
        post_text="Продуктовая компания в поисках Head of AI",
    )
    assert activity_fixed == "https://www.linkedin.com/feed/update/urn:li:share:7535957336188674048/"

    # Уже полученный shortlink lnkd.in/p/... никогда не перезаписывается
    assert (
        RadarStorage._repair_legacy_post_url(
            original_urn="urn:li:sdui:x",
            latest_urn="urn:li:sdui:x",
            current_url="https://lnkd.in/p/exampleShort",
            post_text="Ищем Head of AI",
        )
        == "https://lnkd.in/p/exampleShort"
    )

    # Архивный SDUI-пост без URN и без shortlink ведёт на живую ленту постов автора, а не на пустой поиск
    author_feed = RadarStorage._repair_legacy_post_url(
        original_urn="urn:li:sdui:def",
        latest_urn="urn:li:sdui:def",
        current_url="https://www.linkedin.com/search/results/content/?keywords=broad",
        post_text="Feed post\nSam Carter\nAI Recruiter\n1h •\nFollow\nDirector of Applied AI",
        author_url="https://www.linkedin.com/in/sam-carter",
    )
    assert author_feed == "https://www.linkedin.com/in/sam-carter/recent-activity/all/"


def test_backfill_v11_rescues_2week_ru_matches_and_hides_6week_old_matches(tmp_path: Path) -> None:
    import sqlite3
    import time

    scoring_cfg = {
        "tier_1_titles": ["Head of AI", "AI Lead"],
        "tier_2_titles": ["CPO", "Chief Product Officer"],
        "excluded_keywords": ["Junior"],
        "learned_negative_roles": ["Chief Technology Officer", "Data Team Lead"],
        "require_ai_domain_for_tier_2": False,
    }
    db_file = tmp_path / "radar_v9.db"
    store = RadarStorage(db_file, scoring_cfg=scoring_cfg)
    now = time.time()

    fresh_urn = "urn:li:sdui:fresh111"
    two_week_ru_urn = "urn:li:sdui:ru2week"
    skipped_ru_urn = "urn:li:sdui:ruskipped"
    stale_urn = "urn:li:sdui:stale30d"

    store.ingest_batch(
        [
            {
                "urn": fresh_urn,
                "source": "cis_search",
                "post_url": "https://lnkd.in/p/freshAgencyPost",
                "text": "Feed post\nNatalia Lebedeva\nCEO Agency\n2d •\nFollow\nНаш клиент ищет Head of AI Hub в международный продукт!",
            },
            {
                "urn": two_week_ru_urn,
                "fallback_created_at": now - 15 * 86400,
                "source": "cis_search",
                "post_url": "https://lnkd.in/p/daurenAiLead",
                "text": "Feed post\nArman Nurlanov\n2w •\nFollow\nИщем AI Lead / AI-инженер (глава AI-инициативы) в продукт!",
            },
            {
                "urn": skipped_ru_urn,
                "fallback_created_at": now - 16 * 86400,
                "source": "cis_search",
                "author_url": "https://www.linkedin.com/in/ivan-sokolov",
                "text": "Feed post\nIvan Sokolov\n2w •\nFollow\nИщем CTO / Head of AI Research в команду NeuroLab, пишите в ЛС!",
            },
            {
                "urn": stale_urn,
                "fallback_created_at": now - 45 * 86400,
                "source": "cis_search",
                "post_url": "https://lnkd.in/p/staleBank",
                "text": "Feed post\nJOBS.DIGEST\n1mo •\nFollow\nВакансия: Директор по продукту / CPO в цифровой банк.",
            },
        ],
        max_age_hours=168.0,
        max_age_hours_ru=240.0,  # Имитируем старое узкое окно, из-за которого skipped_ru_urn попал в skipped
        now_sec=now,
    )

    for urn, title in (
        (fresh_urn, "Head of AI Hub"),
        (two_week_ru_urn, "AI Lead / AI-инженер (глава AI-инициативы)"),
        (stale_urn, "CPO"),
    ):
        store.save_match(
            {
                "original_urn": urn,
                "role_tier": "tier_1",
                "fit_score": 82,
                "priority_score": 85.0,
                "company": "Test Co",
                "role_title": title,
                "location_mode": "remote",
                "author_type": "agency_recruiter",
                "language": "ru",
                "match_reason": "Релевантно",
                "connect_note_200": "Привет!",
                "full_dm": "Добрый день!",
            },
            now_sec=now,
        )

    # Имитируем старый автофильтр (lead_status='hidden' без ручного клика пользователя, т.е. updated_at == analyzed_at)
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("UPDATE matches SET lead_status = 'hidden' WHERE original_urn = ?", (two_week_ru_urn,))
        conn.execute("DELETE FROM meta_state WHERE key = 'geo_cis_backfill_v11'")

    reopened = RadarStorage(db_file, scoring_cfg=scoring_cfg)
    active_new = {m["original_urn"] for m in reopened.list_matches("new")}
    archived_hidden = {m["original_urn"] for m in reopened.list_matches("hidden")}
    assert active_new == {fresh_urn, two_week_ru_urn}
    assert archived_hidden == {stale_urn}

    # Пропущенный 16-дневный RU-пост с сигналом найма должен вернуться в очередь pending
    pending_urns = {p["original_urn"] for p in reopened.fetch_pending_posts()}
    assert skipped_ru_urn in pending_urns


def test_pending_queue_prioritizes_ru_and_network_posts_and_unwraps_shortlinks(tmp_path: Path) -> None:
    store = RadarStorage(tmp_path / "prio.db")
    now = 1_760_000_000.0

    # Инжектим более свежий EN-пост и чуть более старый RU-пост — RU должен пойти в agy первым
    store.ingest_batch(
        [
            {
                "urn": _urn(now - 300, 1),
                "source": "content_search",
                "post_url": "https://www.linkedin.com/safety/go/?url=https%3A%2F%2Flnkd.in%2Fp%2FgCQmfX9s",
                "text": "We are hiring a Founding Head of AI in San Francisco, DM me directly!",
            },
            {
                "urn": _urn(now - 7200, 2),
                "source": "cis_search",
                "post_url": "https://lnkd.in/p/ruPost123",
                "text": "Ищем сильного Head of AI / Руководителя R&D в продуктовый стартап, пишите в тг!",
            },
        ],
        now_sec=now,
    )

    pending = store.fetch_pending_posts(limit=10)
    assert len(pending) == 2
    assert pending[0]["language"] == "ru"
    assert pending[0]["post_url"] == "https://lnkd.in/p/ruPost123"
    assert pending[1]["post_url"] == "https://lnkd.in/p/gCQmfX9s"


def test_cross_post_of_contacted_vacancy_inherits_status_and_never_resurfaces(tmp_path: Path) -> None:
    store = RadarStorage(tmp_path / "xpost.db")
    now = 1_760_000_000.0
    first_urn = _urn(now - 5 * 86400, 1)
    repost_urn = _urn(now - 3600, 2)
    base = {
        "role_tier": "tier_1",
        "fit_score": 80,
        "priority_score": 80.0,
        "company": "ExampleBank",
        "role_title": "Head of AI",
        "location_mode": "onsite",
        "author_type": "inhouse_recruiter",
        "language": "ru",
        "match_reason": "Релевантно",
        "connect_note_200": "Привет!",
        "full_dm": "Добрый день!",
    }
    store.ingest_batch(
        [
            {"urn": first_urn, "source": "cis_search", "author_name": "Aigerim Saparova",
             "text": "Feed post\nAigerim Saparova\nTalent Acquisition Lead\n5d •\nFollow\nИщем Head of AI в ExampleBank, Бишкек. Пишите в личку!"},
            {"urn": repost_urn, "source": "cis_search", "author_name": "Aigerim Saparova",
             "text": "Feed post\nAigerim Saparova\nTalent Acquisition Lead\n1h •\nFollow\nНапоминаю: ExampleBank всё ещё в поисках Head of AI, онсайт Кыргызстан."},
        ],
        now_sec=now,
    )
    store.save_match({**base, "original_urn": first_urn}, now_sec=now)
    assert store.update_lead_status(first_urn, "contacted") is True

    # Повторный пост той же вакансии не должен снова появиться в «Новых»
    store.save_match({**base, "original_urn": repost_urn, "role_title": "Head of AI"}, now_sec=now + 10)
    assert [m["original_urn"] for m in store.list_matches("new")] == []
    assert {m["original_urn"] for m in store.list_matches("contacted")} == {first_urn, repost_urn}
