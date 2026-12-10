"""Хранилище SQLite: миграции схемы, дедупликация, гео-метаданные, русскоязычные авторы и статусы."""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from urllib.parse import parse_qs, quote, urlparse

from radar.agy_client import is_disqualified_match
from radar.geo import (
    detect_cis_author,
    extract_real_author_from_card_text,
    infer_geo_and_format,
    strip_linkedin_card_header,
)
from radar.snowflake import (
    URN_RE,
    build_post_url,
    compute_text_fingerprint,
    detect_language,
    extract_snowflake_timestamp,
    has_hiring_signal,
    parse_relative_age_offset_sec,
)


def build_author_role_key(author_name: str | None, role_title: str | None) -> str:
    """Ключ «автор + роль» для склейки кросс-постов одной вакансии с разными URN и слегка разным текстом."""
    author = " ".join((author_name or "").lower().split())
    role = " ".join("".join(ch if ch.isalnum() else " " for ch in (role_title or "").lower()).split())
    if not author or not role:
        return ""
    return f"{author}|{role}"


def normalize_query_id(source_id: str | None) -> str:
    """Приводит идентификатор шага обхода (например 'ru_ischem_1_regular') к базовому ID запроса."""
    raw = str(source_id or "").strip()
    for suffix in ("_regular", "_deep", "_watch"):
        if raw.endswith(suffix) and len(raw) > len(suffix):
            return raw[: -len(suffix)]
    return raw

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS posts (
    original_urn TEXT PRIMARY KEY,
    latest_urn TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL DEFAULT '',
    author_name TEXT,
    author_headline TEXT,
    author_url TEXT,
    post_url TEXT NOT NULL,
    text TEXT NOT NULL,
    language TEXT NOT NULL,
    has_hiring_signal INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    ingested_at REAL NOT NULL,
    analysis_status TEXT NOT NULL DEFAULT 'pending'
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_text_hash ON posts(text_hash);
CREATE INDEX IF NOT EXISTS idx_posts_analysis_status ON posts(analysis_status);
CREATE INDEX IF NOT EXISTS idx_posts_created_at ON posts(created_at DESC);

CREATE TABLE IF NOT EXISTS seen_urns (
    urn TEXT PRIMARY KEY,
    first_seen_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS matches (
    original_urn TEXT PRIMARY KEY REFERENCES posts(original_urn) ON DELETE CASCADE,
    role_tier TEXT NOT NULL,
    role_focus TEXT NOT NULL DEFAULT 'product_strategy',
    caveat_note TEXT NOT NULL DEFAULT '',
    fit_score INTEGER NOT NULL,
    priority_score REAL NOT NULL,
    company TEXT NOT NULL,
    role_title TEXT NOT NULL,
    location_mode TEXT NOT NULL,
    geo_region TEXT NOT NULL DEFAULT 'unknown',
    location_label TEXT NOT NULL DEFAULT 'Локация не указана',
    is_cis_author INTEGER NOT NULL DEFAULT 0,
    author_type TEXT NOT NULL,
    language TEXT NOT NULL,
    match_reason TEXT NOT NULL,
    connect_note_200 TEXT NOT NULL,
    full_dm TEXT NOT NULL,
    lead_status TEXT NOT NULL DEFAULT 'new',
    user_feedback TEXT NOT NULL DEFAULT '',
    notified INTEGER NOT NULL DEFAULT 0,
    analyzed_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_matches_priority ON matches(lead_status, priority_score DESC);

CREATE TABLE IF NOT EXISTS meta_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS query_runs (
    query_id TEXT PRIMARY KEY,
    runs_count INTEGER NOT NULL DEFAULT 0,
    cards_scanned INTEGER NOT NULL DEFAULT 0,
    unseen_found INTEGER NOT NULL DEFAULT 0,
    signals_found INTEGER NOT NULL DEFAULT 0,
    last_stop_reason TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
"""




class RadarStorage:
    """Потокобезопасный репозиторий SQLite с автоматической миграцией и обогащением географии."""

    def __init__(self, db_path: Path, scoring_cfg: dict[str, Any] | None = None) -> None:
        self.db_path = db_path
        self.scoring_cfg = scoring_cfg or {}
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._source_streaks: dict[str, int] = {}
        self._init_and_migrate_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_and_migrate_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(matches)").fetchall()
            }
            post_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(posts)").fetchall()
            }
            if "source_id" not in post_cols:
                conn.execute("ALTER TABLE posts ADD COLUMN source_id TEXT NOT NULL DEFAULT ''")
            migrations = [
                ("geo_region", "ALTER TABLE matches ADD COLUMN geo_region TEXT NOT NULL DEFAULT 'unknown'"),
                ("location_label", "ALTER TABLE matches ADD COLUMN location_label TEXT NOT NULL DEFAULT 'Локация не указана'"),
                ("is_cis_author", "ALTER TABLE matches ADD COLUMN is_cis_author INTEGER NOT NULL DEFAULT 0"),
                ("role_focus", "ALTER TABLE matches ADD COLUMN role_focus TEXT NOT NULL DEFAULT 'product_strategy'"),
                ("caveat_note", "ALTER TABLE matches ADD COLUMN caveat_note TEXT NOT NULL DEFAULT ''"),
                ("user_feedback", "ALTER TABLE matches ADD COLUMN user_feedback TEXT NOT NULL DEFAULT ''"),
            ]
            migrated = False
            for col_name, ddl in migrations:
                if col_name not in existing_cols:
                    conn.execute(ddl)
                    migrated = True

            # Миграция v11: RU-окно из конфига (35д), строгий фильтр IC-ролей, склейка кросс-постов по автору+роли
            done_flag = conn.execute(
                "SELECT value FROM meta_state WHERE key = 'geo_cis_backfill_v11'"
            ).fetchone()
            if migrated or not done_flag:
                self._backfill_existing_records_unlocked(conn)
                conn.execute(
                    "INSERT INTO meta_state(key, value) VALUES('geo_cis_backfill_v11', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value = '1'"
                )

    @staticmethod
    def _repair_legacy_post_url(
        original_urn: str,
        latest_urn: str,
        current_url: str,
        post_text: str,
        author_url: str | None = None,
    ) -> str:
        """Заменяет битые поисковые и синтетические activity-ссылки рабочим shortlink, share/ugcPost URN или лентой автора."""
        if "/safety/go/" in current_url:
            parsed_q = parse_qs(urlparse(current_url).query)
            unwrapped = (parsed_q.get("url") or [""])[0]
            if unwrapped.startswith("https://"):
                current_url = unwrapped

        if current_url.startswith("https://lnkd.in/p/") or "/posts/" in current_url:
            return current_url

        if "urn:li:share:" in current_url or "urn:li:ugcPost:" in current_url:
            return current_url

        for candidate in (latest_urn, original_urn, post_text):
            m = URN_RE.search(candidate or "")
            if m:
                full_u, num_id = m.group(1), m.group(2)
                if full_u.startswith(("urn:li:share:", "urn:li:ugcPost:")):
                    return build_post_url(full_u)
                # Текстовые посты LinkedIn открываются по urn:li:share:<id>, тогда как синтетический activity:<id> даёт 404
                if full_u.startswith("urn:li:activity:") and "/search/results/" not in current_url:
                    return build_post_url(f"urn:li:share:{num_id}")

        if author_url:
            clean_a = author_url.rstrip("/")
            if "/company/" in clean_a:
                return f"{clean_a}/posts/"
            if "/in/" in clean_a:
                return f"{clean_a}/recent-activity/all/"

        if "/search/results/" not in current_url and current_url:
            return current_url
        return "https://www.linkedin.com/feed/"

    def _backfill_existing_records_unlocked(self, conn: sqlite3.Connection) -> None:
        """Обогащает вакансии в БД, разделяет окно свежести (max_age_hours_ru для RU/СНГ против 11.5д EN), склеивает кросс-посты и спасает отсечённые RU-посты."""
        now_ts = time.time()
        ru_hours = float(
            self.scoring_cfg.get("max_age_hours_ru", self.scoring_cfg.get("max_age_hours", 840.0))
            if self.scoring_cfg
            else 840.0
        )
        ru_cutoff_sec = (ru_hours + 12.0) * 3600.0
        en_cutoff_sec = 11.5 * 86400.0

        rows = conn.execute(
            """
            SELECT m.*, p.latest_urn, p.post_url, p.text AS post_text, p.author_name, p.author_headline, p.author_url,
                   p.created_at AS post_created_at, p.ingested_at AS post_ingested_at
            FROM matches m
            JOIN posts p ON p.original_urn = m.original_urn
            ORDER BY
                CASE WHEN m.lead_status != 'new' THEN 0 ELSE 1 END,
                CASE WHEN p.post_url LIKE 'https://lnkd.in/p/%' OR p.post_url LIKE '%/posts/%' THEN 0 ELSE 1 END,
                m.priority_score DESC
            """
        ).fetchall()

        seen_canonical_bodies: set[str] = set()
        seen_author_roles: set[str] = set()
        duplicate_urns: list[str] = []

        for r in rows:
            urn = r["original_urn"]
            post_text = r["post_text"] or ""
            canonical_hash = compute_text_fingerprint(post_text)
            # Кросс-пост той же вакансии от того же автора (другой URN, чуть другой текст) не должен всплывать снова после «Отписал»
            author_role_key = build_author_role_key(r["author_name"], r["role_title"])
            is_dup = canonical_hash in seen_canonical_bodies or (author_role_key and author_role_key in seen_author_roles)
            if is_dup and r["lead_status"] == "new":
                duplicate_urns.append(urn)
                continue
            seen_canonical_bodies.add(canonical_hash)
            if author_role_key:
                seen_author_roles.add(author_role_key)

            real_created_at = float(r["post_created_at"])
            ingested_at = float(r["post_ingested_at"])
            if urn.startswith("urn:li:sdui:") and abs(ingested_at - real_created_at) < 10.0:
                rel_off = parse_relative_age_offset_sec(post_text)
                if rel_off is not None:
                    real_created_at = max(0.0, ingested_at - rel_off)

            clean_author, clean_headline = extract_real_author_from_card_text(
                post_text,
                r["author_name"],
                r["author_headline"],
            )
            repaired_url = self._repair_legacy_post_url(
                original_urn=urn,
                latest_urn=r["latest_urn"] or "",
                current_url=r["post_url"] or "",
                post_text=post_text,
                author_url=r["author_url"],
            )
            conn.execute(
                "UPDATE posts SET author_name = ?, author_headline = ?, post_url = ?, created_at = ? WHERE original_urn = ?",
                (clean_author, clean_headline, repaired_url, real_created_at, urn),
            )

            lang = detect_language(post_text)
            is_cis = detect_cis_author(clean_author, clean_headline, post_text, lang)
            is_ru_or_cis = (lang == "ru") or is_cis
            stale_cutoff_sec = ru_cutoff_sec if is_ru_or_cis else en_cutoff_sec
            work_fmt, geo_reg, loc_lbl = infer_geo_and_format(
                post_text=post_text,
                author_headline=clean_headline,
                llm_format=r["location_mode"],
                llm_region=r["geo_region"] if "geo_region" in r.keys() else None,
                llm_location_label=r["location_label"] if "location_label" in r.keys() else None,
            )

            disq = bool(self.scoring_cfg) and is_disqualified_match(
                role_title=r["role_title"],
                role_tier=r["role_tier"],
                post_text=post_text,
                scoring_cfg=self.scoring_cfg,
                is_ru_or_cis=is_ru_or_cis,
            )
            broken_feed_link = repaired_url.rstrip("/") == "https://www.linkedin.com/feed"
            next_status = r["lead_status"]
            if next_status == "new":
                if (now_ts - real_created_at) > stale_cutoff_sec or disq or broken_feed_link:
                    next_status = "hidden"
            elif (
                next_status == "hidden"
                and self.scoring_cfg
                and is_ru_or_cis
                and not broken_feed_link
                and (now_ts - real_created_at) <= stale_cutoff_sec
                and not disq
                and abs(float(r["updated_at"]) - float(r["analyzed_at"])) < 1.0
            ):
                # Возвращаем в Новые живые RU/СНГ-вакансии (1w-3w), ранее скрытые жёстким 11-дневным автофильтром
                next_status = "new"

            conn.execute(
                """
                UPDATE matches
                SET location_mode = ?, geo_region = ?, location_label = ?, is_cis_author = ?, language = ?, lead_status = ?
                WHERE original_urn = ?
                """,
                (work_fmt, geo_reg, loc_lbl, 1 if is_cis else 0, lang, next_status, urn),
            )

        for dup_urn in duplicate_urns:
            conn.execute("DELETE FROM matches WHERE original_urn = ?", (dup_urn,))

        # Убираем из анализа случайно попавшие виджеты собственной карточки профиля из левого сайдбара LinkedIn
        conn.execute(
            """
            UPDATE posts
            SET analysis_status = 'skipped'
            WHERE text LIKE '%Profile viewers%'
              AND (text LIKE '%Post impressions%' OR text LIKE '%Analytics%')
            """
        )

        # Переводим в очередь анализа свежие (в пределах RU-окна) RU/сетевые посты с сигналом найма, ранее пропущенные из-за узкого окна или таймаута
        conn.execute(
            """
            UPDATE posts
            SET analysis_status = 'pending'
            WHERE analysis_status IN ('skipped', 'failed')
              AND (language = 'ru' OR source IN ('cis_search', 'network_search', 'feed_network'))
              AND has_hiring_signal = 1
              AND (? - created_at) <= ?
              AND NOT (text LIKE '%Profile viewers%' AND (text LIKE '%Post impressions%' OR text LIKE '%Analytics%'))
            """,
            (now_ts, ru_cutoff_sec),
        )

        # Чиним устаревшие ссылки urn:li:activity:<id> -> urn:li:share:<id> на всех ожидающих анализа постах
        pending_rows = conn.execute(
            "SELECT original_urn, latest_urn, post_url, text, author_url FROM posts WHERE analysis_status IN ('pending', 'failed')"
        ).fetchall()
        for pr in pending_rows:
            fixed_url = self._repair_legacy_post_url(
                original_urn=pr["original_urn"],
                latest_urn=pr["latest_urn"] or "",
                current_url=pr["post_url"] or "",
                post_text=pr["text"] or "",
                author_url=pr["author_url"],
            )
            if fixed_url != pr["post_url"]:
                conn.execute(
                    "UPDATE posts SET post_url = ? WHERE original_urn = ?",
                    (fixed_url, pr["original_urn"]),
                )

    def reset_source_streak(self, source_key: str) -> None:
        """Сбрасывает счётчик подряд виденных постов в начале обхода нового URL."""
        with self._lock:
            self._source_streaks[source_key] = 0

    def is_in_cooldown(self, now_sec: float | None = None) -> tuple[bool, float]:
        """Проверяет, активна ли защитная пауза после HTTP 429 / чекпоинта LinkedIn."""
        now = now_sec if now_sec is not None else time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM meta_state WHERE key = 'cooldown_until'"
            ).fetchone()
            if not row:
                return False, 0.0
            until = float(row["value"])
            return until > now, max(0.0, until - now)

    def trigger_cooldown(self, hours: float = 6.0, now_sec: float | None = None) -> float:
        """Активирует аварийную паузу сбора при признаках рейт-лимита."""
        now = now_sec if now_sec is not None else time.time()
        until = now + hours * 3600.0
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO meta_state(key, value) VALUES('cooldown_until', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(until),),
            )
        return until

    def should_run_weekly_backfill(self, today_iso: str | None = None) -> bool:
        """Проверяет, запускался ли сегодня глубокий обход поисковой выдачи за неделю."""
        day = today_iso or datetime.now().strftime("%Y-%m-%d")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM meta_state WHERE key = 'last_weekly_backfill_date'"
            ).fetchone()
            return row is None or row["value"] != day

    def mark_weekly_backfill_done(self, today_iso: str | None = None) -> None:
        """Фиксирует выполнение сегодняшнего недельного обхода."""
        day = today_iso or datetime.now().strftime("%Y-%m-%d")
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO meta_state(key, value) VALUES('last_weekly_backfill_date', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (day,),
            )

    def record_last_sweep(self, now_sec: float | None = None) -> None:
        """Сохраняет таймстемп последнего завершённого обхода."""
        now = now_sec if now_sec is not None else time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO meta_state(key, value) VALUES('last_sweep_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(now),),
            )

    def ingest_batch(
        self,
        items: list[dict[str, Any]],
        max_age_hours: float = 264.0,
        max_age_hours_ru: float | None = None,
        source_key: str = "default",
        role_titles: list[str] | None = None,
        now_sec: float | None = None,
    ) -> dict[str, Any]:
        """
        Принимает пачку карточек из Chrome-расширения, очищает имя автора от «X likes this»,
        дедуплицирует по каноническому хешу текста и возвращает статистику для скроллера.
        """
        in_cooldown, _ = self.is_in_cooldown(now_sec=now_sec)
        if in_cooldown:
            return {
                "newlyInserted": 0,
                "alreadySeen": len(items),
                "tailConsecutiveSeen": 999,
                "candidateSignals": 0,
                "abortSweep": True,
            }

        now = now_sec if now_sec is not None else time.time()
        newly_inserted = 0
        already_seen = 0
        candidate_signals = 0

        with self._lock, self._connect() as conn:
            streak = self._source_streaks.get(source_key, 0)
            norm_query_id = normalize_query_id(source_key if source_key != "default" else "")

            for raw in items:
                urn = str(raw.get("urn") or "").strip()
                text = str(raw.get("text") or "").strip()
                if not urn or len(text) < 25:
                    continue
                if "Profile viewers" in text and ("Post impressions" in text or "Analytics" in text):
                    continue

                nested_urns = raw.get("nested_urns") or []
                original_urn, created_at = extract_snowflake_timestamp(
                    primary_urn=urn,
                    nested_urns=nested_urns,
                    raw_text=text,
                    now_sec=now,
                )
                fallback_ts = raw.get("fallback_created_at")
                if original_urn.startswith("urn:li:sdui:") and isinstance(fallback_ts, (int, float)):
                    created_at = float(fallback_ts)
                text_hash = compute_text_fingerprint(text)

                seen_row = conn.execute(
                    "SELECT 1 FROM seen_urns WHERE urn IN (?, ?) "
                    "UNION SELECT 1 FROM posts WHERE original_urn = ? OR text_hash = ? LIMIT 1",
                    (urn, original_urn, original_urn, text_hash),
                ).fetchone()

                if seen_row:
                    already_seen += 1
                    streak += 1
                    conn.execute(
                        "INSERT OR IGNORE INTO seen_urns(urn, first_seen_at) VALUES(?, ?)",
                        (urn, now),
                    )
                    if norm_query_id:
                        conn.execute(
                            "UPDATE posts SET source_id = ? WHERE (original_urn = ? OR text_hash = ?) AND source_id = ''",
                            (norm_query_id, original_urn, text_hash),
                        )
                    continue

                streak = 0
                newly_inserted += 1

                age_hours = max(0.0, (now - created_at) / 3600.0)
                lang = detect_language(text)
                src_name = str(raw.get("source") or "feed_top")
                is_ru_stream = (lang == "ru") or (src_name in {"cis_search", "network_search", "feed_network"})
                effective_max_age = (
                    max_age_hours_ru if (is_ru_stream and max_age_hours_ru is not None) else max_age_hours
                )
                signal = bool(raw.get("has_hiring_signal")) or has_hiring_signal(text, role_titles=role_titles)
                is_search = "search" in src_name

                if age_hours <= effective_max_age and (signal or is_search):
                    status = "pending"
                    candidate_signals += 1
                else:
                    status = "skipped"

                raw_author = (raw.get("author_name") or raw.get("author_label") or "").strip() or None
                raw_headline = (raw.get("author_headline") or "").strip() or None
                clean_author, clean_headline = extract_real_author_from_card_text(text, raw_author, raw_headline)

                clean_author_url = (raw.get("author_url") or "").strip() or None
                raw_post_url = str(raw.get("post_url") or "").strip()
                # Жёстко блокируем сохранение URL поисковой подборки вместо ссылки на конкретный пост
                post_url = self._repair_legacy_post_url(
                    original_urn=original_urn,
                    latest_urn=urn,
                    current_url=raw_post_url or build_post_url(original_urn),
                    post_text=text,
                    author_url=clean_author_url,
                )

                conn.execute(
                    """
                    INSERT INTO posts (
                        original_urn, latest_urn, text_hash, source, source_id,
                        author_name, author_headline, author_url, post_url,
                        text, language, has_hiring_signal, created_at, ingested_at, analysis_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        original_urn,
                        urn,
                        text_hash,
                        str(raw.get("source") or "feed_top"),
                        normalize_query_id(str(raw.get("source_id") or "")) or norm_query_id,
                        clean_author,
                        clean_headline,
                        clean_author_url,
                        post_url,
                        text,
                        lang,
                        1 if signal else 0,
                        created_at,
                        now,
                        status,
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO seen_urns(urn, first_seen_at) VALUES(?, ?)",
                    (urn, now),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO seen_urns(urn, first_seen_at) VALUES(?, ?)",
                    (original_urn, now),
                )

            self._source_streaks[source_key] = streak

        return {
            "newlyInserted": newly_inserted,
            "alreadySeen": already_seen,
            "tailConsecutiveSeen": streak,
            "candidateSignals": candidate_signals,
            "abortSweep": False,
        }

    def fetch_pending_posts(self, limit: int = 25) -> list[dict[str, Any]]:
        """Возвращает пачку постов для agy (включая повтор упавших по таймауту), отдавая приоритет RU и сетевым источникам."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM posts
                WHERE analysis_status IN ('pending', 'failed')
                ORDER BY
                    CASE WHEN analysis_status = 'pending' THEN 0 ELSE 1 END,
                    CASE
                        WHEN language = 'ru' OR source IN ('feed_network', 'network_search', 'cis_search') THEN 0
                        ELSE 1
                    END,
                    created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_posts_analysis_status(self, urns: list[str], status: str) -> None:
        """Обновляет статус обработки постов ('analyzed', 'rejected', 'failed')."""
        if not urns:
            return
        placeholders = ",".join("?" for _ in urns)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE posts SET analysis_status = ? WHERE original_urn IN ({placeholders})",
                [status, *urns],
            )

    def save_match(self, match: dict[str, Any], now_sec: float | None = None) -> None:
        """Сохраняет релевантную вакансию с гео-регионом и флагом русскоязычного автора."""
        now = now_sec if now_sec is not None else time.time()
        with self._lock, self._connect() as conn:
            # Кросс-пост уже обработанной вакансии (тот же автор + та же роль) наследует ручной статус «Отписал» / «Скрыто»
            inherited_status = "new"
            author_row = conn.execute(
                "SELECT author_name FROM posts WHERE original_urn = ?", (match["original_urn"],)
            ).fetchone()
            new_key = build_author_role_key(author_row["author_name"] if author_row else None, match["role_title"])
            if new_key:
                for prev in conn.execute(
                    """
                    SELECT m.role_title, m.lead_status, p.author_name FROM matches m
                    JOIN posts p ON p.original_urn = m.original_urn
                    WHERE m.original_urn != ? AND m.lead_status IN ('contacted', 'hidden') AND p.author_name = ?
                    """,
                    (match["original_urn"], author_row["author_name"]),
                ):
                    if build_author_role_key(prev["author_name"], prev["role_title"]) == new_key:
                        inherited_status = prev["lead_status"]
                        break
            # Для унаследованного статуса updated_at сдвигаем, чтобы миграция не приняла его за автоскрытие
            updated_ts = now if inherited_status == "new" else now + 5.0
            conn.execute(
                """
                INSERT INTO matches (
                    original_urn, role_tier, role_focus, caveat_note, fit_score, priority_score,
                    company, role_title, location_mode, geo_region, location_label,
                    is_cis_author, author_type, language, match_reason,
                    connect_note_200, full_dm, lead_status, notified, analyzed_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(original_urn) DO UPDATE SET
                    role_tier = excluded.role_tier,
                    role_focus = excluded.role_focus,
                    caveat_note = excluded.caveat_note,
                    fit_score = excluded.fit_score,
                    priority_score = excluded.priority_score,
                    company = excluded.company,
                    role_title = excluded.role_title,
                    location_mode = excluded.location_mode,
                    geo_region = excluded.geo_region,
                    location_label = excluded.location_label,
                    is_cis_author = excluded.is_cis_author,
                    author_type = excluded.author_type,
                    language = excluded.language,
                    match_reason = excluded.match_reason,
                    connect_note_200 = excluded.connect_note_200,
                    full_dm = excluded.full_dm,
                    updated_at = excluded.updated_at
                """,
                (
                    match["original_urn"],
                    match["role_tier"],
                    match.get("role_focus") or "product_strategy",
                    match.get("caveat_note") or "",
                    int(match["fit_score"]),
                    float(match["priority_score"]),
                    match["company"],
                    match["role_title"],
                    match["location_mode"],
                    match.get("geo_region") or "unknown",
                    match.get("location_label") or "Локация не указана",
                    1 if match.get("is_cis_author") else 0,
                    match["author_type"],
                    match["language"],
                    match["match_reason"],
                    match["connect_note_200"],
                    match["full_dm"],
                    inherited_status,
                    int(match.get("notified", 0)),
                    now,
                    updated_ts,
                ),
            )
            conn.execute(
                "UPDATE posts SET analysis_status = 'analyzed' WHERE original_urn = ?",
                (match["original_urn"],),
            )

    def update_lead_status(self, original_urn: str, new_status: str) -> bool:
        """Меняет пользовательский статус карточки ('new', 'contacted', 'hidden')."""
        if new_status not in {"new", "contacted", "hidden"}:
            raise ValueError(f"Недопустимый статус карточки: {new_status}")
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE matches SET lead_status = ?, updated_at = ? WHERE original_urn = ?",
                (new_status, now, original_urn),
            )
            return cur.rowcount > 0

    def list_matches(self, status_filter: str | None = None) -> list[dict[str, Any]]:
        """Возвращает список найденных вакансий, отсортированных по итоговому приоритету."""
        query = """
            SELECT
                m.*,
                p.author_name,
                p.author_headline,
                p.author_url,
                p.post_url,
                p.source,
                p.source_id,
                p.text AS post_text,
                p.created_at
            FROM matches m
            JOIN posts p ON p.original_urn = m.original_urn
        """
        params: list[Any] = []
        if status_filter and status_filter != "all":
            query += " WHERE m.lead_status = ?"
            params.append(status_filter)
        query += " ORDER BY m.priority_score DESC, p.created_at DESC"

        with self._lock, self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def get_stats(self) -> dict[str, Any]:
        """Собирает сводную статистику базы для шапки дашборда и popup расширения."""
        with self._lock, self._connect() as conn:
            total_posts = conn.execute("SELECT COUNT(*) AS c FROM posts").fetchone()["c"]
            pending_posts = conn.execute(
                "SELECT COUNT(*) AS c FROM posts WHERE analysis_status IN ('pending', 'failed')"
            ).fetchone()["c"]
            counts_by_status = {"new": 0, "contacted": 0, "hidden": 0}
            for row in conn.execute(
                "SELECT lead_status, COUNT(*) AS c FROM matches GROUP BY lead_status"
            ):
                counts_by_status[row["lead_status"]] = row["c"]

            cis_new = conn.execute(
                "SELECT COUNT(*) AS c FROM matches WHERE lead_status = 'new' AND (is_cis_author = 1 OR language = 'ru')"
            ).fetchone()["c"]

            last_sweep_row = conn.execute(
                "SELECT value FROM meta_state WHERE key = 'last_sweep_at'"
            ).fetchone()
            last_sweep_at = float(last_sweep_row["value"]) if last_sweep_row else None

            cal_armed_row = conn.execute(
                "SELECT value FROM meta_state WHERE key = 'calibration_sweep_armed'"
            ).fetchone()
            calibration_armed = bool(cal_armed_row and cal_armed_row["value"] == "1")

            feedback_fit = conn.execute(
                "SELECT COUNT(*) AS c FROM matches WHERE user_feedback = 'fit' OR lead_status = 'contacted'"
            ).fetchone()["c"]
            feedback_not_fit = conn.execute(
                "SELECT COUNT(*) AS c FROM matches WHERE user_feedback = 'not_fit'"
            ).fetchone()["c"]

        in_cooldown, cooldown_remaining = self.is_in_cooldown()
        return {
            "total_posts_seen": total_posts,
            "pending_analysis": pending_posts,
            "leads_new": counts_by_status["new"],
            "leads_cis_new": cis_new,
            "leads_contacted": counts_by_status["contacted"],
            "leads_hidden": counts_by_status["hidden"],
            "feedback_fit": feedback_fit,
            "feedback_not_fit": feedback_not_fit,
            "calibration_armed": calibration_armed,
            "last_sweep_at": last_sweep_at,
            "in_cooldown": in_cooldown,
            "cooldown_remaining_sec": round(cooldown_remaining),
        }

    def set_calibration_sweep_armed(self, armed: bool) -> None:
        """Включает или выключает флаг глубокого калибровочного обхода для следующего запуска расширения."""
        val = "1" if armed else "0"
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO meta_state(key, value) VALUES('calibration_sweep_armed', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (val,),
            )

    def consume_calibration_sweep_armed(self) -> bool:
        """Атомарно читает и сбрасывает флаг калибровочного обхода при выдаче плана расширению."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM meta_state WHERE key = 'calibration_sweep_armed'"
            ).fetchone()
            armed = bool(row and row["value"] == "1")
            if armed:
                conn.execute("UPDATE meta_state SET value = '0' WHERE key = 'calibration_sweep_armed'")
            return armed

    def record_step_telemetry(self, step_result: dict[str, Any], now_sec: float | None = None) -> None:
        """Накапливает статистику скролла по каждому поисковому запросу для агента-калибровщика."""
        qid = normalize_query_id(step_result.get("sourceId") or step_result.get("query_id"))
        if not qid:
            return
        scanned = max(0, int(step_result.get("cleanCaptured") or step_result.get("cards_scanned") or 0))
        unseen = max(0, int(step_result.get("unseenTotal") or step_result.get("unseen_found") or 0))
        signals = max(0, int(step_result.get("signalHits") or step_result.get("signals_found") or 0))
        stop_reason = str(step_result.get("stopReason") or step_result.get("stop_reason") or "")[:64]
        now = now_sec if now_sec is not None else time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO query_runs (
                    query_id, runs_count, cards_scanned, unseen_found, signals_found, last_stop_reason, updated_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(query_id) DO UPDATE SET
                    runs_count = query_runs.runs_count + 1,
                    cards_scanned = query_runs.cards_scanned + excluded.cards_scanned,
                    unseen_found = query_runs.unseen_found + excluded.unseen_found,
                    signals_found = query_runs.signals_found + excluded.signals_found,
                    last_stop_reason = excluded.last_stop_reason,
                    updated_at = excluded.updated_at
                """,
                (qid, scanned, unseen, signals, stop_reason, now),
            )

    def record_user_feedback(self, original_urn: str, verdict: str) -> bool:
        """Сохраняет явную оценку вакансии пользователем ('fit', 'not_fit' или '') для обучения калибровщика."""
        if verdict not in {"fit", "not_fit", ""}:
            raise ValueError(f"Недопустимая оценка вакансии: {verdict}")
        now = time.time()
        with self._lock, self._connect() as conn:
            if verdict == "not_fit":
                cur = conn.execute(
                    "UPDATE matches SET user_feedback = 'not_fit', lead_status = 'hidden', updated_at = ? WHERE original_urn = ?",
                    (now, original_urn),
                )
            elif verdict == "fit":
                cur = conn.execute(
                    """
                    UPDATE matches
                    SET user_feedback = 'fit',
                        lead_status = CASE WHEN lead_status = 'hidden' THEN 'new' ELSE lead_status END,
                        updated_at = ?
                    WHERE original_urn = ?
                    """,
                    (now, original_urn),
                )
            else:
                cur = conn.execute(
                    "UPDATE matches SET user_feedback = '', updated_at = ? WHERE original_urn = ?",
                    (now, original_urn),
                )
            return cur.rowcount > 0

    def reapply_disqualification_rules(self, scoring_cfg: dict[str, Any]) -> int:
        """После итерации калибровки скрывает из 'Новых' карточки, отсечённые новыми правилами профиля."""
        now = time.time()
        min_ru = int(scoring_cfg.get("min_fit_score_ru", scoring_cfg.get("min_fit_score", 55)))
        min_en = int(scoring_cfg.get("min_fit_score_en", scoring_cfg.get("min_fit_score", 68)))
        hidden_count = 0
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.original_urn, m.role_title, m.role_tier, m.fit_score, m.is_cis_author,
                       m.language, m.user_feedback, p.text AS post_text
                FROM matches m
                JOIN posts p ON p.original_urn = m.original_urn
                WHERE m.lead_status = 'new'
                """
            ).fetchall()
            for r in rows:
                if r["user_feedback"] == "fit":
                    continue
                is_ru = bool(r["is_cis_author"]) or r["language"] == "ru"
                eff_min = min_ru if is_ru else min_en
                disq = is_disqualified_match(
                    role_title=r["role_title"],
                    role_tier=r["role_tier"],
                    post_text=r["post_text"] or "",
                    scoring_cfg=scoring_cfg,
                    is_ru_or_cis=is_ru,
                )
                if disq or int(r["fit_score"]) < eff_min or r["role_tier"] not in {"tier_1", "tier_2"}:
                    conn.execute(
                        "UPDATE matches SET lead_status = 'hidden', updated_at = ? WHERE original_urn = ?",
                        (now, r["original_urn"]),
                    )
                    hidden_count += 1
        return hidden_count

    def get_query_yield_stats(self) -> dict[str, dict[str, Any]]:
        """Агрегирует воронку по каждому source_id: прогоны, скролл, кандидаты, мэтчи и оценки пользователя."""
        out: dict[str, dict[str, Any]] = {}

        def _slot(qid: str) -> dict[str, Any]:
            if qid not in out:
                out[qid] = {
                    "query_id": qid,
                    "runs_count": 0,
                    "cards_scanned": 0,
                    "posts_ingested": 0,
                    "signals_ingested": 0,
                    "matches_total": 0,
                    "approved_fit": 0,
                    "rejected_not_fit": 0,
                    "last_stop_reason": "",
                }
            return out[qid]

        with self._lock, self._connect() as conn:
            for r in conn.execute("SELECT * FROM query_runs"):
                s = _slot(r["query_id"])
                s["runs_count"] = int(r["runs_count"])
                s["cards_scanned"] = int(r["cards_scanned"])
                s["last_stop_reason"] = r["last_stop_reason"]

            for r in conn.execute(
                """
                SELECT source_id, COUNT(*) AS posts_n, SUM(has_hiring_signal) AS sig_n
                FROM posts
                WHERE source_id != ''
                GROUP BY source_id
                """
            ):
                s = _slot(r["source_id"])
                s["posts_ingested"] = int(r["posts_n"] or 0)
                s["signals_ingested"] = int(r["sig_n"] or 0)

            for r in conn.execute(
                """
                SELECT p.source_id,
                       COUNT(*) AS matches_n,
                       SUM(CASE WHEN m.user_feedback = 'fit' OR m.lead_status = 'contacted' THEN 1 ELSE 0 END) AS fit_n,
                       SUM(CASE WHEN m.user_feedback = 'not_fit' THEN 1 ELSE 0 END) AS not_fit_n
                FROM matches m
                JOIN posts p ON p.original_urn = m.original_urn
                WHERE p.source_id != ''
                GROUP BY p.source_id
                """
            ):
                s = _slot(r["source_id"])
                s["matches_total"] = int(r["matches_n"] or 0)
                s["approved_fit"] = int(r["fit_n"] or 0)
                s["rejected_not_fit"] = int(r["not_fit_n"] or 0)

        return out
