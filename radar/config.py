"""Загрузка универсальной конфигурации, автопоиск agy, сохранение настроек UI и сборка плана обхода."""

from __future__ import annotations

import json
import os
import secrets
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import quote

from radar.geo import generate_search_queries_from_roles

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config.example.json"
DATA_DIR = PROJECT_ROOT / "data"
TOKEN_FILE = DATA_DIR / ".auth_token"
EXTENSION_GENERATED_CONFIG = PROJECT_ROOT / "extension" / "config.generated.js"


def resolve_agy_binary(configured_path: str | None = None) -> str:
    """Автоматически находит бинарник agy на компьютере любого пользователя."""
    if configured_path and configured_path != "auto":
        expanded = Path(configured_path).expanduser()
        if expanded.exists():
            return str(expanded)

    found_in_path = shutil.which("agy")
    if found_in_path:
        return found_in_path

    candidates = [
        Path.home() / ".gemini" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/opt/homebrew/bin/agy"),
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)

    return "agy"


def ensure_initial_files(project_root: Path | None = None) -> None:
    """При первом запуске копирует шаблоны config.example.json и resume_*.example.md, если рабочих файлов ещё нет."""
    root = project_root or PROJECT_ROOT
    cfg_file = root / "config.json"
    cfg_example = root / "config.example.json"
    if not cfg_file.exists() and cfg_example.exists():
        shutil.copyfile(cfg_example, cfg_file)

    profile_dir = root / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    for lang in ("ru", "en"):
        target = profile_dir / f"resume_{lang}.md"
        example = profile_dir / f"resume_{lang}.example.md"
        if not target.exists():
            if example.exists():
                shutil.copyfile(example, target)
            else:
                target.write_text(f"# Resume ({lang.upper()})\n\nВставьте сюда текст вашего резюме.\n", encoding="utf-8")


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    """Читает JSON-конфигурацию радара и нормализует путь к бинарнику agy."""
    ensure_initial_files()
    path = config_path or DEFAULT_CONFIG_PATH
    with path.open("r", encoding="utf-8") as fh:
        cfg = json.load(fh)

    cfg.setdefault("profile", {})
    cfg["profile"].setdefault("title", "LinkedIn Job Radar")
    cfg["profile"].setdefault("prefer_cis_authors", True)
    cfg["profile"].setdefault("include_russian_search", True)
    cfg["profile"].setdefault("include_english_search", True)
    cfg["profile"].setdefault("auto_generate_queries", False)

    cfg["agy"]["binary_path"] = resolve_agy_binary(cfg["agy"].get("binary_path"))
    return cfg


def save_user_settings(
    payload: dict[str, Any],
    config_path: Path | None = None,
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Сохраняет пользовательские роли, фильтры и резюме из веб-интерфейса настроек."""
    path = config_path or DEFAULT_CONFIG_PATH
    root = project_root or PROJECT_ROOT
    cfg = load_config(path)

    # Возвращаем переносимое значение auto, если путь не меняли вручную
    raw_cfg_on_disk = json.loads(path.read_text(encoding="utf-8"))
    cfg["agy"]["binary_path"] = raw_cfg_on_disk.get("agy", {}).get("binary_path", "auto")

    profile_cfg = cfg.setdefault("profile", {})
    scoring_cfg = cfg.setdefault("scoring", {})

    if "title" in payload:
        profile_cfg["title"] = str(payload["title"]).strip()[:80] or "LinkedIn Job Radar"
    if "prefer_cis_authors" in payload:
        profile_cfg["prefer_cis_authors"] = bool(payload["prefer_cis_authors"])
    if "cis_author_bonus" in payload:
        scoring_cfg["cis_author_bonus"] = float(payload["cis_author_bonus"])
    if "min_fit_score" in payload:
        scoring_cfg["min_fit_score"] = max(10, min(95, int(payload["min_fit_score"])))

    if "tier_1_titles" in payload and isinstance(payload["tier_1_titles"], list):
        scoring_cfg["tier_1_titles"] = [str(x).strip() for x in payload["tier_1_titles"] if str(x).strip()]
    if "tier_2_titles" in payload and isinstance(payload["tier_2_titles"], list):
        scoring_cfg["tier_2_titles"] = [str(x).strip() for x in payload["tier_2_titles"] if str(x).strip()]
    if "excluded_keywords" in payload and isinstance(payload["excluded_keywords"], list):
        scoring_cfg["excluded_keywords"] = [str(x).strip() for x in payload["excluded_keywords"] if str(x).strip()]
    if "append_negative_role" in payload:
        neg_role = str(payload["append_negative_role"]).strip()[:80]
        learned = list(scoring_cfg.get("learned_negative_roles") or [])
        if neg_role and neg_role.lower() not in {x.lower() for x in learned}:
            learned.append(neg_role)
            scoring_cfg["learned_negative_roles"] = learned[-35:]

    auto_gen = bool(payload.get("auto_generate_queries", profile_cfg.get("auto_generate_queries", False)))
    profile_cfg["auto_generate_queries"] = auto_gen

    if auto_gen or payload.get("regenerate_queries_now"):
        cfg["sweep"]["search_queries"] = generate_search_queries_from_roles(
            tier_1_titles=scoring_cfg.get("tier_1_titles", []),
            tier_2_titles=scoring_cfg.get("tier_2_titles", []),
            include_russian=bool(profile_cfg.get("include_russian_search", True)),
            include_english=bool(profile_cfg.get("include_english_search", True)),
        )
    elif "search_queries" in payload and isinstance(payload["search_queries"], list):
        cfg["sweep"]["search_queries"] = payload["search_queries"]

    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    profile_dir = root / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    if isinstance(payload.get("resume_ru"), str) and payload["resume_ru"].strip():
        (profile_dir / "resume_ru.md").write_text(payload["resume_ru"].strip() + "\n", encoding="utf-8")
    if isinstance(payload.get("resume_en"), str) and payload["resume_en"].strip():
        (profile_dir / "resume_en.md").write_text(payload["resume_en"].strip() + "\n", encoding="utf-8")

    return load_config(path)


def ensure_auth_token(sync_extension: bool = True, config_path: Path | None = None) -> str:
    """Создаёт или читает локальный секретный токен для защиты localhost API от сторонних сайтов."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    else:
        token = secrets.token_hex(32)
        TOKEN_FILE.write_text(token, encoding="utf-8")
        os.chmod(TOKEN_FILE, 0o600)

    if sync_extension:
        sync_extension_config(token, config_path=config_path)
    return token


def sync_extension_config(token: str, config_path: Path | None = None) -> None:
    """Записывает локальный адрес сервера, токен и расписание в конфиг Chrome-расширения."""
    cfg = load_config(config_path)
    host = cfg["server"]["host"]
    port = cfg["server"]["port"]
    sched = cfg["schedule"]

    ext_cfg = {
        "apiBase": f"http://{host}:{port}",
        "authToken": token,
        "activeStartHour": sched["active_start_hour"],
        "activeEndHour": sched["active_end_hour"],
        "minIntervalMinutes": sched["min_interval_minutes"],
        "maxIntervalMinutes": sched["max_interval_minutes"],
    }

    EXTENSION_GENERATED_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    js_payload = (
        "// Автоматически сгенерированный локальный конфиг связки расширения и демона\n"
        f"export const RADAR_CONFIG = {json.dumps(ext_cfg, indent=2)};\n"
    )
    EXTENSION_GENERATED_CONFIG.write_text(js_payload, encoding="utf-8")


def load_resumes(project_root: Path | None = None) -> dict[str, str]:
    """Загружает русское и английское резюме для точечной генерации откликов."""
    ensure_initial_files(project_root)
    root = project_root or PROJECT_ROOT
    ru_path = root / "profile" / "resume_ru.md"
    en_path = root / "profile" / "resume_en.md"
    return {
        "ru": ru_path.read_text(encoding="utf-8").strip(),
        "en": en_path.read_text(encoding="utf-8").strip(),
    }


def build_content_search_url(
    query: str,
    period: str | None = None,
    sort_by: str = "date_posted",
    posted_by: list[str] | None = None,
) -> str:
    """
    Формирует нативный FACETED_SEARCH URL поиска по постам LinkedIn 2026:
    для RU-запросов period=None («noDate» + Latest) не режет пласт живых вакансий с меткой «1w–3w».
    """
    sort_json = quote(json.dumps([sort_by]))
    url = (
        "https://www.linkedin.com/search/results/content/"
        f"?keywords={quote(query)}"
        "&origin=FACETED_SEARCH"
        f"&sortBy={sort_json}"
    )
    if period and period != "none":
        period_json = quote(json.dumps([period]))
        url += f"&datePosted={period_json}"
    if posted_by:
        posted_json = quote(json.dumps(posted_by))
        url += f"&postedBy={posted_json}"
    return url


def build_sweep_plan(
    cfg: dict[str, Any],
    include_weekly_backfill: bool = False,
    calibration_mode: bool = False,
) -> list[dict[str, Any]]:
    """
    Собирает очередь обхода на базе ручных замеров LinkedIn:
    - RU/СНГ запросы идут с sortBy=["date_posted"] БЕЗ фильтра datePosted (noDate) и с окном свежести max_age_hours_ru (35 дней),
      потому что executive-поиски в RU-сегменте живут 3–6 недель;
    - watch_sources: ленты русскоязычных агрегаторов вакансий и рекрутеров (дайджесты не всегда ловятся поиском);
    - EN-запросы идут с жёстким окном past-week (168ч) и малой квотой карточек, чтобы не топить русскую выдачу;
    - calibration_mode=True пропускает шумную алгоритмическую ленту и углубляет скролл каждого поискового запроса
      для замера реальной конверсии запросов перед итерацией агента-калибровщика.
    """
    sweep_cfg = cfg["sweep"]
    top_cfg = sweep_cfg["feed_top"]
    net_cfg = sweep_cfg.get("feed_network") or sweep_cfg.get("feed_recent") or {
        "target_unseen": 75,
        "target_signals": 20,
        "max_seen_streak": 20,
        "hard_cap_clean": 130,
    }
    search_defaults = sweep_cfg["search_defaults"]
    en_defaults = sweep_cfg.get("en_search_defaults") or {
        "target_unseen": 10,
        "max_seen_streak": 8,
        "hard_cap_clean": 15,
    }
    scoring_cfg = cfg.get("scoring", {})
    max_age_ru = float(scoring_cfg.get("max_age_hours_ru", scoring_cfg.get("max_age_hours", 840.0)))
    max_age_en = float(scoring_cfg.get("max_age_hours_en", 168.0))
    role_keywords = [
        *scoring_cfg.get("tier_1_titles", []),
        *scoring_cfg.get("tier_2_titles", []),
    ]

    plan: list[dict[str, Any]] = [
        {
            "id": "feed_network",
            "source": "feed_network",
            "url": "https://www.linkedin.com/feed/network/",
            "target_unseen": 40 if calibration_mode else net_cfg["target_unseen"],
            "target_signals": 15 if calibration_mode else net_cfg["target_signals"],
            "max_seen_streak": 25 if calibration_mode else net_cfg.get("max_seen_streak", 20),
            "hard_cap_clean": 75 if calibration_mode else net_cfg["hard_cap_clean"],
            "max_age_hours": max_age_ru,
            "chronological": True,
            "role_keywords": role_keywords,
        },
    ]
    if not calibration_mode:
        plan.append(
            {
                "id": "feed_top",
                "source": "feed_top",
                "url": "https://www.linkedin.com/feed/foryou/",
                "target_unseen": top_cfg["target_unseen"],
                "target_signals": top_cfg["target_signals"],
                "max_seen_streak": 999,
                "hard_cap_clean": top_cfg["hard_cap_clean"],
                "max_age_hours": max_age_ru,
                "chronological": False,
                "role_keywords": role_keywords,
            }
        )

    for item in sweep_cfg["search_queries"]:
        qid = str(item["id"])
        is_en_query = qid.startswith("en_")
        is_network_query = qid.startswith("net_") or bool(item.get("posted_by"))
        # Для RU/СНГ по умолчанию не передаём datePosted (noDate) + Latest, отсекая старьё хронологически по max_age_hours_ru
        raw_period = item.get("default_period")
        if raw_period is None:
            base_period = "past-week" if is_en_query else None
        elif raw_period == "none":
            base_period = None
        else:
            base_period = str(raw_period)

        base_sort = item.get("sort_by") or "date_posted"
        posted_by = item.get("posted_by")

        limits = en_defaults if is_en_query else search_defaults
        step_max_age = max_age_en if is_en_query else max_age_ru
        if calibration_mode:
            target_unseen = 20 if is_en_query else 35
            hard_cap = 26 if is_en_query else 46
            max_streak = 18 if is_en_query else 30
        else:
            target_unseen = int(item.get("target_unseen") or limits["target_unseen"])
            hard_cap = int(item.get("hard_cap_clean") or limits["hard_cap_clean"])
            max_streak = int(
                item.get("max_seen_streak")
                or (35 if base_sort == "relevance" else limits["max_seen_streak"])
            )

        source_tag = "network_search" if is_network_query else ("cis_search" if qid.startswith(("ru_", "cis_")) else "content_search")
        plan.append(
            {
                "id": f"{qid}_regular",
                "source": source_tag,
                "query_id": qid,
                "tier_hint": item.get("tier", "tier_1"),
                "url": build_content_search_url(
                    item["query"],
                    period=base_period,
                    sort_by=base_sort,
                    posted_by=posted_by,
                ),
                "target_unseen": target_unseen,
                "target_signals": target_unseen,
                "max_seen_streak": max_streak,
                "hard_cap_clean": hard_cap,
                "max_age_hours": step_max_age,
                "chronological": base_sort == "date_posted",
                "role_keywords": role_keywords,
            }
        )
        if include_weekly_backfill and is_en_query and base_period == "past-24h":
            plan.append(
                {
                    "id": f"{qid}_deep",
                    "source": "content_search_week",
                    "query_id": qid,
                    "tier_hint": item.get("tier", "tier_1"),
                    "url": build_content_search_url(item["query"], period="past-week", sort_by="date_posted"),
                    "target_unseen": target_unseen,
                    "target_signals": target_unseen,
                    "max_seen_streak": max_streak,
                    "hard_cap_clean": hard_cap,
                    "max_age_hours": max_age_en,
                    "chronological": True,
                    "role_keywords": role_keywords,
                }
            )

    # Ленты агрегаторов / рекрутеров: нехронологичный режим (закреплённые посты не обрывают шаг), старьё отсекает ingest
    for src in sweep_cfg.get("watch_sources") or []:
        src_url = str(src.get("url") or "").strip()
        if not src_url.startswith("https://www.linkedin.com/"):
            continue
        plan.append(
            {
                "id": f"{src.get('id') or 'watch'}_watch",
                "source": "cis_search",
                "url": src_url,
                "target_unseen": int(src.get("target_unseen") or 20),
                "target_signals": int(src.get("target_unseen") or 20),
                "max_seen_streak": int(src.get("max_seen_streak") or 12),
                "hard_cap_clean": int(src.get("hard_cap_clean") or 30),
                "max_age_hours": max_age_ru,
                "chronological": False,
                "role_keywords": role_keywords,
            }
        )

    return plan
