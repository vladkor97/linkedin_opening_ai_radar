"""Итеративный агент калибровки поиска: анализирует воронку запросов и разметку пользователя, мутирует конфиг."""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from radar.agy_client import DEFAULT_ROLE_GUIDANCE, AgyRunner
from radar.geo import count_boolean_operators
from radar.storage import RadarStorage

QUERY_ID_CLEAN_RE = re.compile(r"[^a-z0-9_]+")
ALLOWED_PERIODS = {"none", "past-24h", "past-week", "past-month"}
ALLOWED_SORTS = {"date_posted", "relevance"}

CALIBRATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "diagnosis_summary": {"type": "string"},
        "converged": {"type": "boolean"},
        "updated_tier_1_titles": {"type": "array", "items": {"type": "string"}},
        "updated_tier_2_titles": {"type": "array", "items": {"type": "string"}},
        "updated_excluded_keywords": {"type": "array", "items": {"type": "string"}},
        "updated_role_guidance": {
            "type": "object",
            "properties": {
                "level_rule": {"type": "string"},
                "accept_examples": {"type": "array", "items": {"type": "string"}},
                "reject_examples": {"type": "array", "items": {"type": "string"}},
                "tier_2_condition": {"type": "string"},
                "focus_primary": {"type": "string"},
                "focus_hybrid": {"type": "string"},
                "focus_off_profile": {"type": "string"},
            },
            "required": [
                "level_rule",
                "accept_examples",
                "reject_examples",
                "tier_2_condition",
                "focus_primary",
                "focus_hybrid",
                "focus_off_profile",
            ],
        },
        "updated_search_queries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "tier": {"type": "string", "enum": ["tier_1", "tier_2"]},
                    "default_period": {"type": "string", "enum": ["none", "past-24h", "past-week", "past-month"]},
                    "sort_by": {"type": "string", "enum": ["date_posted", "relevance"]},
                    "posted_by": {"type": "array", "items": {"type": "string"}},
                    "query": {"type": "string"},
                },
                "required": ["id", "tier", "default_period", "sort_by", "query"],
            },
        },
        "recommended_max_age_hours_ru": {"type": "number"},
        "recommended_min_fit_score_ru": {"type": "integer"},
        "recommended_min_fit_score_en": {"type": "integer"},
    },
    "required": [
        "diagnosis_summary",
        "converged",
        "updated_tier_1_titles",
        "updated_tier_2_titles",
        "updated_excluded_keywords",
        "updated_role_guidance",
        "updated_search_queries",
        "recommended_max_age_hours_ru",
        "recommended_min_fit_score_ru",
        "recommended_min_fit_score_en",
    ],
}


def build_calibration_report(
    storage: RadarStorage,
    cfg: dict[str, Any],
    review_limit: int = 15,
) -> dict[str, Any]:
    """Собирает воронку каждого запроса, примеры 'Подходит / Не моя роль' и 10–15 карточек на разметку человеку."""
    yield_map = storage.get_query_yield_stats()
    configured_queries = cfg.get("sweep", {}).get("search_queries") or []
    all_matches = storage.list_matches("all")

    query_rows: list[dict[str, Any]] = []
    seen_qids: set[str] = set()
    for q in configured_queries:
        qid = str(q.get("id") or "").strip()
        seen_qids.add(qid)
        st = yield_map.get(qid, {})
        scanned = int(st.get("cards_scanned", 0))
        matches_n = int(st.get("matches_total", 0))
        fit_n = int(st.get("approved_fit", 0))
        not_fit_n = int(st.get("rejected_not_fit", 0))
        judged = fit_n + not_fit_n
        precision = round((fit_n / judged) * 100) if judged > 0 else None
        query_rows.append(
            {
                "id": qid,
                "query": q.get("query", ""),
                "tier": q.get("tier", "tier_1"),
                "default_period": q.get("default_period", "none"),
                "sort_by": q.get("sort_by", "date_posted"),
                "posted_by": q.get("posted_by") or [],
                "runs_count": int(st.get("runs_count", 0)),
                "cards_scanned": scanned,
                "posts_ingested": int(st.get("posts_ingested", 0)),
                "matches_total": matches_n,
                "approved_fit": fit_n,
                "rejected_not_fit": not_fit_n,
                "precision_pct": precision,
                "last_stop_reason": st.get("last_stop_reason", ""),
            }
        )

    approved_samples: list[dict[str, Any]] = []
    rejected_samples: list[dict[str, Any]] = []
    unlabeled_for_review: list[dict[str, Any]] = []

    for m in all_matches:
        fb = m.get("user_feedback") or ""
        is_approved = fb == "fit" or m.get("lead_status") == "contacted"
        is_rejected = fb == "not_fit"
        snippet = " ".join(str(m.get("post_text") or "").split())[:260]
        compact = {
            "original_urn": m["original_urn"],
            "role_title": m["role_title"],
            "company": m["company"],
            "role_tier": m["role_tier"],
            "role_focus": m.get("role_focus") or "product_strategy",
            "fit_score": m["fit_score"],
            "priority_score": m["priority_score"],
            "language": m["language"],
            "is_cis_author": bool(m.get("is_cis_author")),
            "location_label": m.get("location_label") or "",
            "author_name": m.get("author_name") or "",
            "post_url": m.get("post_url") or "",
            "source_id": m.get("source_id") or "",
            "snippet": snippet,
        }
        if is_approved and len(approved_samples) < 14:
            approved_samples.append(compact)
        elif is_rejected and len(rejected_samples) < 16:
            rejected_samples.append(compact)
        elif not is_approved and not is_rejected and m.get("lead_status") == "new":
            unlabeled_for_review.append(compact)

    # Для ручной разметки берём сбалансированную выборку: часть топ-мэтчей (RU + EN) и часть пограничных карточек
    ru_unlabeled = [x for x in unlabeled_for_review if x["is_cis_author"] or x["language"] == "ru"]
    en_unlabeled = [x for x in unlabeled_for_review if not (x["is_cis_author"] or x["language"] == "ru")]
    review_queue: list[dict[str, Any]] = []
    for i in range(max(len(ru_unlabeled), len(en_unlabeled))):
        if i < len(ru_unlabeled) and len(review_queue) < review_limit:
            review_queue.append(ru_unlabeled[i])
        if i < len(en_unlabeled) and len(review_queue) < review_limit:
            review_queue.append(en_unlabeled[i])

    iteration = int(cfg.get("profile", {}).get("calibration_iteration", 0))
    return {
        "iteration": iteration,
        "approved_count": sum(1 for m in all_matches if (m.get("user_feedback") == "fit" or m.get("lead_status") == "contacted")),
        "rejected_count": sum(1 for m in all_matches if m.get("user_feedback") == "not_fit"),
        "queries": query_rows,
        "approved_samples": approved_samples,
        "rejected_samples": rejected_samples,
        "review_queue": review_queue,
    }


def build_calibration_prompt(
    cfg: dict[str, Any],
    resume_summary: str,
    report: dict[str, Any],
    user_notes: str = "",
) -> str:
    """Строит промпт итеративной оптимизации запросов и правил триажа по живой статистике и фидбеку человека."""
    scoring = cfg.get("scoring", {})
    prof = cfg.get("profile", {})
    current_state = {
        "iteration": report["iteration"] + 1,
        "include_russian_search": prof.get("include_russian_search", True),
        "include_english_search": prof.get("include_english_search", True),
        "tier_1_titles": scoring.get("tier_1_titles", []),
        "tier_2_titles": scoring.get("tier_2_titles", []),
        "excluded_keywords": scoring.get("excluded_keywords", []),
        "learned_negative_roles": scoring.get("learned_negative_roles", []),
        "role_guidance": scoring.get("role_guidance", {}),
        "max_age_hours_ru": scoring.get("max_age_hours_ru", 840.0),
        "min_fit_score_ru": scoring.get("min_fit_score_ru", 55),
        "min_fit_score_en": scoring.get("min_fit_score_en", 68),
    }

    return (
        "СИСТЕМНОЕ ПРАВИЛО: НЕ ВЫЗЫВАЙ НИКАКИЕ ИНСТРУМЕНТЫ (tools, чтение файлов, bash, браузер). "
        "Верни строго один JSON-объект по заданной схеме.\n\n"
        "Ты — агент итеративной калибровки поиска вакансий в LinkedIn. Пользователь уже прогнал поисковые запросы "
        "по живому LinkedIn и отметил часть найденных вакансий как ПОДХОДЯЩИЕ (approved) или НЕ ПОДХОДЯЩИЕ (rejected).\n"
        "Твоя задача — диагностировать узкие места и выпустить улучшенную ревизию запросов и правил фильтрации.\n\n"
        "ЖЁСТКИЕ ЗАКОНЫ ПОИСКА ПО ПОСТАМ LINKEDIN (нарушение обнуляет выдачу!):\n"
        "1. СТРОГО НЕ БОЛЕЕ 5 булевых операторов (сумма слов AND и OR) в одном запросе! При >= 6 операторов парсер LinkedIn молча возвращает 0 карточек.\n"
        "2. Для RU/СНГ запросов (`id` начинается с `ru_`): всегда `default_period='none'` и `sort_by='date_posted'`.\n"
        "   - Лучшие шаблоны для RU: `(\"ищем\" OR \"вакансия\" OR \"ищет\") AND (\"Роль 1\" OR \"Роль 2\" OR \"Роль 3\")` (4 оператора), "
        "`(\"Роль 1\" OR \"Роль 2\" OR \"Роль 3\") AND (\"тг\" OR \"tg\" OR \"личные\")` (4 оператора), "
        "`(\"Роль 1\" OR \"Роль 2\" OR \"Роль 3\") AND (\"в поисках\" OR \"открыта\" OR \"ищет\")` (4 оператора).\n"
        "   - НЕ используй хэштеги (`#вакансия`), НЕ используй длинные русские фразы без кавычек и без якоря найма (они возвращают новости/подкасты), "
        "НЕ ставь `sort_by='relevance'` (подмешивает английские эссе).\n"
        "3. Для первого круга и подписок (`id` начинается с `net_`): `posted_by=['first', 'following']`, `default_period='none'`, до 5 ролей через OR.\n"
        "4. Для международных EN-запросов (`id` начинается с `en_`): `default_period='past-week'`, `sort_by='date_posted'`, "
        "`(\"Role 1\" OR \"Role 2\" OR \"Role 3\") AND \"hiring\"`.\n\n"
        "ПРАВИЛА ЭВОЛЮЦИИ КОНФИГА НА ЭТОЙ ИТЕРАЦИИ:\n"
        "- Сохраняй запросы, которые уже принесли `approved_fit > 0` или высокую долю релевантных мэтчей.\n"
        "- Замени или переформулируй запросы, у которых `runs_count >= 1` и (`cards_scanned == 0` или `matches_total == 0` при >10 карточках, "
        "или `rejected_not_fit > approved_fit`). Добавь 2–4 свежих ортогональных варианта формулировок целевых ролей (синонимы на RU и EN).\n"
        "- Изучи `rejected_samples` и `learned_negative_roles`: обязательно внеси все классы отвергнутых пользователем ролей "
        "в `updated_role_guidance.reject_examples` и уточни `level_rule`, чтобы триаж больше никогда их не пропускал.\n"
        "- Изучи `approved_samples`: закрепи их паттерны в `updated_role_guidance.accept_examples` и `focus_primary`.\n"
        "- `converged=true` ставь только если уже есть >= 5 одобренных вакансий, доля `rejected_not_fit` минимальна и менять запросы почти не нужно.\n"
        "- `diagnosis_summary`: кратко и по делу на русском (3–5 предложений) объясни пользователю, какие запросы сработали, "
        "какие дали шум/пустоту, и что именно ты подкрутил.\n\n"
        f"=== КОММЕНТАРИЙ ПОЛЬЗОВАТЕЛЯ К ИТЕРАЦИИ ===\n{user_notes.strip() or '(нет дополнительного комментария)'}\n\n"
        f"=== ТЕКУЩИЕ НАСТРОЙКИ ПРОФИЛЯ ===\n{json.dumps(current_state, ensure_ascii=False, indent=2)}\n\n"
        f"=== СТАТИСТИКА ЗАПРОСОВ ===\n{json.dumps(report['queries'], ensure_ascii=False, indent=2)}\n\n"
        f"=== ОДОБРЕННЫЕ ПОЛЬЗОВАТЕЛЕМ ВАКАНСИИ (👍 ПОДХОДИТ) ===\n{json.dumps(report['approved_samples'], ensure_ascii=False, indent=2)}\n\n"
        f"=== ОТВЕРГНУТЫЕ ПОЛЬЗОВАТЕЛЕМ ВАКАНСИИ (🚫 НЕ МОЯ РОЛЬ) ===\n{json.dumps(report['rejected_samples'], ensure_ascii=False, indent=2)}\n\n"
        f"=== КРАТКОЕ РЕЗЮМЕ КАНДИДАТА ===\n{resume_summary[:2500]}"
    )


def run_calibration_agent(
    cfg: dict[str, Any],
    resumes: dict[str, str],
    report: dict[str, Any],
    runner: AgyRunner,
    user_notes: str = "",
) -> dict[str, Any]:
    """Вызывает agy для расчёта следующей итерации поисковых запросов и правил фильтрации."""
    resume_summary = resumes.get("ru") or resumes.get("en") or ""
    return runner.invoke_structured(
        prompt=build_calibration_prompt(cfg, resume_summary, report, user_notes=user_notes),
        schema=CALIBRATION_SCHEMA,
        model=runner.pitch_model,
    )


def _dedupe_strings(items: Any, limit: int, max_len: int = 90) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        val = " ".join(str(raw).split())[:max_len]
        if val and val.lower() not in seen:
            seen.add(val.lower())
            out.append(val)
    return out[:limit]


def sanitize_calibrated_queries(
    raw_queries: Any,
    fallback_queries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Проверяет сгенерированные агентом запросы: отбрасывает пустые и нарушающие лимит 5 булевых операторов."""
    valid: list[dict[str, Any]] = []
    seen_exprs: set[str] = set()

    for idx, item in enumerate(raw_queries or [], 1):
        if not isinstance(item, dict):
            continue
        q_str = " ".join(str(item.get("query") or "").split())
        if len(q_str) < 3 or count_boolean_operators(q_str) > 5:
            continue

        raw_id = QUERY_ID_CLEAN_RE.sub("_", str(item.get("id") or f"cal_q_{idx}").lower()).strip("_") or f"cal_q_{idx}"
        tier = "tier_2" if item.get("tier") == "tier_2" else "tier_1"
        period = str(item.get("default_period") or "none")
        if period not in ALLOWED_PERIODS:
            period = "past-week" if raw_id.startswith("en_") else "none"
        sort_by = str(item.get("sort_by") or "date_posted")
        if sort_by not in ALLOWED_SORTS:
            sort_by = "date_posted"

        posted_by = [x for x in (item.get("posted_by") or []) if x in {"first", "following"}]
        dedupe_key = f"{q_str.lower()}|{period}|{sort_by}|{','.join(posted_by)}"
        if dedupe_key in seen_exprs:
            continue
        seen_exprs.add(dedupe_key)

        clean_entry: dict[str, Any] = {
            "id": raw_id[:48],
            "tier": tier,
            "default_period": period,
            "sort_by": sort_by,
            "query": q_str,
        }
        if posted_by:
            clean_entry["posted_by"] = posted_by
        valid.append(clean_entry)

    return valid[:22] if valid else list(fallback_queries)


def apply_calibration_patch(
    base_cfg: dict[str, Any],
    raw_patch: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Накладывает патч калибровки на копию конфига и возвращает (новый_конфиг, сводка_изменений)."""
    cfg = json.loads(json.dumps(base_cfg))
    prof = cfg.setdefault("profile", {})
    scoring = cfg.setdefault("scoring", {})
    sweep = cfg.setdefault("sweep", {})

    old_queries = list(sweep.get("search_queries") or [])
    old_q_map = {q.get("query"): q.get("id") for q in old_queries}

    new_tier_1 = _dedupe_strings(raw_patch.get("updated_tier_1_titles"), 14)
    if new_tier_1:
        scoring["tier_1_titles"] = new_tier_1
    if "updated_tier_2_titles" in raw_patch and isinstance(raw_patch["updated_tier_2_titles"], list):
        scoring["tier_2_titles"] = _dedupe_strings(raw_patch["updated_tier_2_titles"], 8)
    if "updated_excluded_keywords" in raw_patch and isinstance(raw_patch["updated_excluded_keywords"], list):
        scoring["excluded_keywords"] = _dedupe_strings(raw_patch["updated_excluded_keywords"], 25, 48)

    raw_guidance = raw_patch.get("updated_role_guidance")
    if isinstance(raw_guidance, dict):
        merged_g: dict[str, Any] = dict(scoring.get("role_guidance") or {})
        for key, default in DEFAULT_ROLE_GUIDANCE.items():
            val = raw_guidance.get(key)
            if isinstance(default, list) and isinstance(val, list):
                merged_g[key] = _dedupe_strings(val, 20, 120)
            elif isinstance(default, str) and isinstance(val, str) and val.strip():
                merged_g[key] = " ".join(val.split())[:420]
            else:
                merged_g.setdefault(key, default)
        scoring["role_guidance"] = merged_g

    if isinstance(raw_patch.get("recommended_max_age_hours_ru"), (int, float)):
        hrs = float(raw_patch["recommended_max_age_hours_ru"])
        scoring["max_age_hours_ru"] = max(72.0, min(1080.0, round(hrs, 1)))
        scoring["max_age_hours"] = scoring["max_age_hours_ru"]
    if isinstance(raw_patch.get("recommended_min_fit_score_ru"), int):
        scoring["min_fit_score_ru"] = max(35, min(88, int(raw_patch["recommended_min_fit_score_ru"])))
    if isinstance(raw_patch.get("recommended_min_fit_score_en"), int):
        scoring["min_fit_score_en"] = max(45, min(90, int(raw_patch["recommended_min_fit_score_en"])))

    new_queries = sanitize_calibrated_queries(raw_patch.get("updated_search_queries"), old_queries)
    sweep["search_queries"] = new_queries

    next_iter = int(prof.get("calibration_iteration", 0)) + 1
    prof["calibration_iteration"] = next_iter
    prof["last_calibrated_at"] = time.strftime("%Y-%m-%d %H:%M")
    # Чтобы ручной UI не перезатёр откалиброванные запросы простым генератором без галочки
    prof["auto_generate_queries"] = False

    added_queries = [q["query"] for q in new_queries if q["query"] not in old_q_map]
    removed_queries = [q["query"] for q in old_queries if q.get("query") not in {nq["query"] for nq in new_queries}]

    summary = {
        "iteration": next_iter,
        "converged": bool(raw_patch.get("converged", False)),
        "diagnosis_summary": " ".join(str(raw_patch.get("diagnosis_summary") or "").split())[:900],
        "queries_total": len(new_queries),
        "added_queries": added_queries,
        "removed_queries": removed_queries,
    }
    return cfg, summary


def save_calibrated_config(
    new_cfg: dict[str, Any],
    project_root: Path,
    storage: RadarStorage | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Сохраняет бэкап текущего config.json, записывает откалиброванный конфиг и перефильтровывает открытые мэтчи."""
    cfg_path = config_path or (project_root / "config.json")
    backup_path: Path | None = None
    if cfg_path.exists():
        backup_path = cfg_path.parent / f"config.backup-cal-{time.strftime('%Y%m%d-%H%M%S')}.json"
        shutil.copyfile(cfg_path, backup_path)

    # Сохраняем переносимое 'auto' для agy.binary_path, если в исходнике стояло 'auto'
    if backup_path and backup_path.exists():
        raw_disk = json.loads(backup_path.read_text(encoding="utf-8"))
        if raw_disk.get("agy", {}).get("binary_path") == "auto":
            new_cfg = json.loads(json.dumps(new_cfg))
            new_cfg.setdefault("agy", {})["binary_path"] = "auto"

    cfg_path.write_text(json.dumps(new_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cleaned_matches = 0
    if storage is not None:
        storage.scoring_cfg = new_cfg.get("scoring", {})
        cleaned_matches = storage.reapply_disqualification_rules(storage.scoring_cfg)

    return {
        "config_path": str(cfg_path),
        "backup_path": str(backup_path) if backup_path else None,
        "hidden_stale_or_rejected": cleaned_matches,
    }
