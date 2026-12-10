"""Универсальный двухступенчатый анализ вакансий и генерация питчей через CLI Google Antigravity."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from radar.geo import detect_cis_author, infer_geo_and_format
from radar.snowflake import compute_priority_score, smart_truncate_note

logger = logging.getLogger("radar.agy")

EMPTY_AGY_WORKDIR = Path(tempfile.gettempdir()) / "linkedin-radar-agy-workdir"

# Маркеры постов-анонсов о выходе на работу, резюме соискателей и сторонних зарплатных дайджестов
JOINED_ANNOUNCEMENT_RE = re.compile(
    r"\b(?:happy\s+to\s+share\s+that\s+i['’]?ve\s+joined|excited\s+to\s+announce\s+(?:that\s+)?i['’]?ve\s+joined|"
    r"thrilled\s+to\s+join|i['’]?m\s+starting\s+a\s+new\s+position\s+as|вышел\s+в\s+компанию|выхожу\s+на\s+новую\s+работу)\b",
    re.IGNORECASE,
)
JOB_SEEKER_POST_RE = re.compile(
    r"(#opentowork\b|\blooking\s+for\s+a\s+(?:new\s+)?(?:job|role)\b[\s\S]{0,80}\bi\s+have\b|"
    r"\bищу\s+работу\b|\bнахожусь\s+в\s+поиске\s+работы\b|\bрассматриваю\s+предложения\s+о\s+работе\b|"
    r"коллеги,\s*рекомендуем\s+кандидата)",
    re.IGNORECASE,
)
SALARY_DIGEST_SPAM_RE = re.compile(
    r"(?:is\s+paying\s+\$\d{2,3}k[\s\S]{0,160}is\s+paying\s+\$\d{2,3}k|qoosi\s*\(cambodia\)|it\s+junior\s+auditor)",
    re.IGNORECASE,
)
CTO_OR_PURE_ENG_TITLE_RE = re.compile(
    r"(?:^\s*(?:founding\s+|interim\s+|fractional\s+)?(?:chief\s+technology\s+officer|cto|технический\s+директор)\s*$|"
    r"\bcto\s*\/\s*head\s+of\s+engineering\b|"
    r"\b(?:head|vp|vice\s+president|director)\s+of\s+(?:software\s+|platform\s+)?engineering\b|"
    r"\bengineering\s+leaders?\b|\bhead\s+of\s+it\b|\brobotics\s*&\s*embedded\b)",
    re.IGNORECASE,
)
LINEAR_IC_OR_NON_EXEC_TITLE_RE = re.compile(
    r"(?:^\s*(?:senior\s+|middle\+?\s*\/?\s*senior\s+|staff\s+|principal\s+|agentic\s+ai\s+|clinical\s+ai\s+)?"
    r"(?:product\s+manager|project\s+manager|ai\s+engineer|ml\s+engineer|software\s+engineer|data\s+scientist|"
    r"technical\s+builder|ai[-\s]?инженер|ml[-\s]?инженер|seo\s+specialist|supervisor|auditor|vip\s+manager|"
    r"head\s+of\s+sales|коммерческий\s+директор)\s*$|\bdata\s+team\s+lead\b)",
    re.IGNORECASE,
)
NON_AI_CPA_ECOM_RE = re.compile(
    r"(\bcpa\b[\s\S]{0,120}доста[её]те\s+цифры|рекуррентн\w+\s+списани|возглавить\s+направление\s+маркетплейсов)",
    re.IGNORECASE,
)
ROLE_HAS_AI_OR_RND_RE = re.compile(
    r"(\bai\b|\bии\b|artificial\s+intelligence|genai|generative|llm|\bml\b|mlops|machine\s+learning|r&d|\brnd\b)",
    re.IGNORECASE,
)
# Сильные маркеры руководящего уровня (слово «lead» сюда специально не входит — AI Tech Lead / Team Lead это IC-уровень)
STRONG_EXEC_TITLE_RE = re.compile(
    r"(\bhead\b|\bchief\b|\bcaio\b|\bcpo\b|\bcto\b|\bvp\b|vice\s+president|\bdirector\b|директор|руководител|глава|лидер\s+направлен|начальник)",
    re.IGNORECASE,
)
# IC- и линейные лид-роли, которые не подходят executive-профилю без сильного маркера в тайтле
IC_OR_LINE_LEAD_TITLE_RE = re.compile(
    r"(\b(?:tech|team|automation|workflow|delivery|engineering|mlops|data|qa|implementation)\s+lead\b|тимлид|"
    r"аудитор|auditor|engineer\b|инженер|developer|разработчик|scientist|analyst|аналитик|"
    r"product\s+manager|project\s+manager|продакт[-\s]?менеджер|менеджер\s+проект|product\s+owner|architect|архитектор)",
    re.IGNORECASE,
)
PROJECT_MANAGER_RU_RE = re.compile(r"руководитель\s+проект", re.IGNORECASE)

# Нейтральные правила триажа на случай, если в конфиге нет scoring.role_guidance (заполняется агентом онбординга)
DEFAULT_ROLE_GUIDANCE: dict[str, Any] = {
    "level_rule": "роль должна совпадать с целевыми ролями кандидата по функции и уровню (грейду), а не быть на уровень ниже или из другой функции.",
    "accept_examples": [],
    "reject_examples": [],
    "tier_2_condition": "смежные роли, которые кандидат тоже рассматривает",
    "focus_primary": "роль точно совпадает с опытом и желаниями кандидата.",
    "focus_hybrid": "роль интересная, но частично расходится с профилем (больше hands-on работы, другой домен или стек).",
    "focus_off_profile": "целевой тайтл, но узкая специализация, далекая от опыта кандидата.",
}


def resolve_role_guidance(scoring_cfg: dict[str, Any]) -> dict[str, Any]:
    """Склеивает правила отбора ролей из конфига пользователя с нейтральными дефолтами."""
    raw = scoring_cfg.get("role_guidance") or {}
    merged: dict[str, Any] = {}
    for key, default in DEFAULT_ROLE_GUIDANCE.items():
        val = raw.get(key)
        if isinstance(default, list):
            merged[key] = [str(x).strip() for x in (val or []) if str(x).strip()][:30]
        else:
            merged[key] = str(val).strip() if isinstance(val, str) and val.strip() else default
    return merged


def matches_tier_2_domain(role_title: str, post_text: str, scoring_cfg: dict[str, Any]) -> bool:
    """Проверяет принадлежность вакансии целевому домену: по списку tier_2_domain_keywords или (по умолчанию) по AI-маркерам."""
    keywords = [str(k).strip().lower() for k in scoring_cfg.get("tier_2_domain_keywords") or [] if str(k).strip()]
    if keywords:
        hay = f"{role_title}\n{post_text}".lower()
        return any(k in hay for k in keywords)
    return bool(ROLE_HAS_AI_OR_RND_RE.search(role_title) or POST_HAS_AI_PRODUCT_CORE_RE.search(post_text))
POST_HAS_AI_PRODUCT_CORE_RE = re.compile(
    r"(\bai[-\s]+(?:startup|saas|platform|product|agent|agents|company|native|first|powered|hub|unit|transformation|lab|research|erp)\b|"
    r"\b(?:genai|generative\s+ai|llm|large\s+language\s+model|machine\s+learning|artificial\s+intelligence)\b|"
    r"#ai\b|#genai\b|искусственн\w+\s+интеллект|ии[-\s]?(?:продукт|платформ|агент|стартап|направлени|трансформац)|"
    r"ai[-\s]?(?:продукт|платформ|агент|стартап|направлени|хаб|юнит|инициатив)|нейросет)",
    re.IGNORECASE,
)


def is_disqualified_match(
    role_title: str,
    role_tier: str,
    post_text: str,
    scoring_cfg: dict[str, Any],
    is_ru_or_cis: bool = False,
) -> bool:
    """
    Детерминированный фильтр после LLM-триажа (одинаково строгий по уровню роли для RU и EN):
    - Всегда отсекает посты соискателей (#opentowork / «ищу работу»), «I've joined», дайджесты чужих зарплат,
      чистый не-AI CTO / Data Team Lead, CPA-арбитраж и роли, помеченные пользователем кнопкой «Не моя роль»;
    - Для executive-профиля отсекает IC и линейных лидов (AI Tech Lead, AI-аудитор, AI Workflow Engineer),
      но сохраняет гибриды с сильным маркером (CTO / Head of AI Research, AI Lead / Руководитель направления ИИ).
    """
    title_clean = (role_title or "").strip()
    text_clean = (post_text or "").strip()
    if not title_clean:
        return True

    if (
        JOINED_ANNOUNCEMENT_RE.search(text_clean)
        or SALARY_DIGEST_SPAM_RE.search(text_clean)
        or JOB_SEEKER_POST_RE.search(text_clean)
        or NON_AI_CPA_ECOM_RE.search(text_clean)
    ):
        return True

    configured_titles_blob = " ".join(
        [*scoring_cfg.get("tier_1_titles", []), *scoring_cfg.get("tier_2_titles", [])]
    ).lower()

    for kw in [*scoring_cfg.get("excluded_keywords", []), *scoring_cfg.get("learned_negative_roles", [])]:
        kw_clean = str(kw).strip().lower()
        if len(kw_clean) >= 3 and kw_clean in title_clean.lower() and kw_clean not in configured_titles_blob:
            return True

    user_wants_cto = bool(re.search(r"\b(?:cto|chief\s+technology\s+officer|технический\s+директор)\b", configured_titles_blob))
    user_wants_eng_head = "head of engineering" in configured_titles_blob or "vp of engineering" in configured_titles_blob
    if not user_wants_cto and not user_wants_eng_head and CTO_OR_PURE_ENG_TITLE_RE.search(title_clean):
        return True

    exec_markers = ("head", "chief", "caio", "cpo", "vp", "director", "lead", "руководител", "директор", "лидер", "глава")
    all_configured = [t.lower() for t in [*scoring_cfg.get("tier_1_titles", []), *scoring_cfg.get("tier_2_titles", [])] if t.strip()]
    is_exec_only_profile = bool(all_configured) and all(any(m in t for m in exec_markers) for t in all_configured)

    # Строгий фильтр для executive-профиля: IC и линейные лиды (AI Tech Lead, AI-аудитор, Workflow Engineer, руководитель проекта)
    # отсекаются независимо от языка, если в тайтле нет Head / Chief / Director / Руководитель / CPO / CTO
    if is_exec_only_profile:
        title_lower = title_clean.lower()
        is_configured_exact = title_lower in all_configured
        if PROJECT_MANAGER_RU_RE.search(title_clean) and not re.search(r"\b(?:head|chief|cpo|director)\b|директор", title_lower):
            return True
        if not is_configured_exact and not STRONG_EXEC_TITLE_RE.search(title_clean):
            if IC_OR_LINE_LEAD_TITLE_RE.search(title_clean) or LINEAR_IC_OR_NON_EXEC_TITLE_RE.search(title_clean):
                return True
        if "data team lead" in title_lower:
            return True

    require_domain = bool(scoring_cfg.get("require_ai_domain_for_tier_2", False))
    if require_domain and not matches_tier_2_domain(title_clean, text_clean, scoring_cfg):
        return True

    return False

# Схема первого этапа: триаж + страна ремоута + макрорегион + признак русскоязычного/СНГ автора
TRIAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "original_urn": {"type": "string"},
                    "is_real_opportunity": {"type": "boolean"},
                    "role_tier": {
                        "type": "string",
                        "enum": ["tier_1", "tier_2", "other"],
                    },
                    "role_focus": {
                        "type": "string",
                        "enum": ["product_strategy", "hybrid_tech", "pure_ml_eng"],
                    },
                    "requires_tech_degree": {"type": "boolean"},
                    "caveat_note": {"type": "string"},
                    "fit_score": {"type": "integer"},
                    "company": {"type": "string"},
                    "role_title": {"type": "string"},
                    "location_mode": {
                        "type": "string",
                        "enum": ["remote", "hybrid", "onsite", "unknown"],
                    },
                    "geo_region": {
                        "type": "string",
                        "enum": ["global", "us_ca", "eu_uk", "mena", "cis", "apac", "latam", "unknown"],
                    },
                    "location_label": {"type": "string"},
                    "is_cis_author": {"type": "boolean"},
                    "author_type": {
                        "type": "string",
                        "enum": [
                            "founder",
                            "hiring_manager",
                            "executive_peer",
                            "inhouse_recruiter",
                            "agency_recruiter",
                        ],
                    },
                },
                "required": [
                    "original_urn",
                    "is_real_opportunity",
                    "role_tier",
                    "role_focus",
                    "requires_tech_degree",
                    "caveat_note",
                    "fit_score",
                    "company",
                    "role_title",
                    "location_mode",
                    "geo_region",
                    "location_label",
                    "is_cis_author",
                    "author_type",
                ],
            },
        }
    },
    "required": ["decisions"],
}

PITCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "pitches": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "original_urn": {"type": "string"},
                    "match_reason": {"type": "string"},
                    "connect_note_200": {"type": "string"},
                    "full_dm": {"type": "string"},
                },
                "required": [
                    "original_urn",
                    "match_reason",
                    "connect_note_200",
                    "full_dm",
                ],
            },
        }
    },
    "required": ["pitches"],
}


class AgyRunner:
    """Обёртка над headless-вызовом `agy -p` на квоте подписки Antigravity."""

    def __init__(self, agy_cfg: dict[str, Any]) -> None:
        self.binary_path = agy_cfg["binary_path"]
        self.triage_model = agy_cfg.get("triage_model", "gemini-4-hydrogen-low")
        self.pitch_model = agy_cfg.get("pitch_model", "gemini-4-carbon-low")
        self.disable_overage_credits = bool(agy_cfg.get("disable_overage_credits", True))
        self.timeout_seconds = int(agy_cfg.get("timeout_seconds", 90))
        self.pitch_batch_size = int(agy_cfg.get("pitch_batch_size", 4))

    def _run_once(self, prompt: str, schema: dict[str, Any], model: str) -> dict[str, Any]:
        EMPTY_AGY_WORKDIR.mkdir(parents=True, exist_ok=True)
        cmd = [
            self.binary_path,
            "-p",
            prompt,
            "--model",
            model,
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(schema, ensure_ascii=False),
            "--disable-slash-commands",
            "--print-timeout",
            f"{self.timeout_seconds}s",
        ]
        if self.disable_overage_credits:
            cmd.extend(["--settings", json.dumps({"useG1Credits": False})])

        proc = subprocess.run(
            cmd,
            cwd=str(EMPTY_AGY_WORKDIR),
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds + 20,
            check=False,
        )

        if proc.returncode != 0:
            err_detail = proc.stderr.strip() or proc.stdout.strip()
            raise RuntimeError(f"Код возврата agy={proc.returncode}: {err_detail[:450]}")

        envelope = json.loads(proc.stdout)
        if envelope.get("status") != "SUCCESS":
            raise RuntimeError(f"Статус выполнения agy={envelope.get('status')}: {envelope.get('error')}")

        structured = envelope.get("structured_output")
        if isinstance(structured, dict):
            return structured
        return json.loads(envelope.get("response", "{}"))

    def invoke_structured(
        self,
        prompt: str,
        schema: dict[str, Any],
        model: str,
    ) -> dict[str, Any]:
        """Выполняет запрос к agy с автоматическим фолбэком на быструю модель gemini-4-hydrogen-low при таймауте."""
        try:
            return self._run_once(prompt, schema, model)
        except (subprocess.TimeoutExpired, RuntimeError) as exc:
            if model != "gemini-4-hydrogen-low":
                logger.warning("Повтор вызова agy на быстрой модели gemini-4-hydrogen-low после сбоя %s: %s", model, exc)
                return self._run_once(prompt, schema, "gemini-4-hydrogen-low")
            raise


def build_triage_prompt(
    posts: list[dict[str, Any]],
    resume_summary: str,
    scoring_cfg: dict[str, Any],
) -> str:
    """Формирует универсальный промпт батч-триажа на основе настроенных пользователем ролей и стоп-слов."""
    compact_items = [
        {
            "original_urn": p["original_urn"],
            "author_name": p.get("author_name") or "",
            "author_headline": p.get("author_headline") or "",
            "text": p["text"][:1500],
        }
        for p in posts
    ]

    tier_1_str = ", ".join(scoring_cfg.get("tier_1_titles") or ["Приоритетные роли из резюме"])
    tier_2_str = ", ".join(scoring_cfg.get("tier_2_titles") or ["Смежные роли из резюме"])
    excl_list = [*scoring_cfg.get("excluded_keywords", []), *scoring_cfg.get("learned_negative_roles", [])]
    excl_str = f"Стоп-роли и стоп-слова (СТРОГО is_real_opportunity=false): {', '.join(excl_list)}\n" if excl_list else ""
    g = resolve_role_guidance(scoring_cfg)
    accept_str = ", ".join(g["accept_examples"]) or tier_1_str
    reject_str = ", ".join(g["reject_examples"]) or "роли ниже целевого уровня и из несвязанных функций"

    return (
        "СИСТЕМНОЕ ПРАВИЛО: НЕ ВЫЗЫВАЙ НИКАКИЕ ИНСТРУМЕНТЫ (tools, чтение файлов, команды, поиск). "
        "Ответь мгновенно строго одним JSON-объектом по заданной схеме.\n\n"
        "Ты отбираешь вакансии из LinkedIn, где кандидат может написать НАПРЯМУЮ нанимающему лицу или рекрутеру.\n"
        f"ГЛАВНЫЙ КРИТЕРИЙ — УРОВЕНЬ И ФУНКЦИЯ РОЛИ: {g['level_rule']} Язык поста и страна на это не влияют.\n"
        f"Подходит (is_real_opportunity=true): {accept_str}.\n"
        f"НЕ подходит (role_tier='other', fit_score < 40, is_real_opportunity=false): {reject_str}.\n"
        "ПОСТЫ-ПОДБОРКИ: если в одном посте перечислено несколько вакансий (дайджест рекрутера или TG-канала), "
        "выбери из них ОДНУ самую подходящую кандидату и укажи именно её в role_title и company.\n"
        "1. ЧТО ЕЩЁ ОТСЕИВАТЬ (is_real_opportunity=false, fit_score < 35):\n"
        "   - Резюме соискателей («ищу работу», #opentowork), статьи, мемы, курсы, новости, конференции, анонсы «I've joined...», "
        "сторонние дайджесты чужих зарплат, несвязанные сферы.\n"
        f"{excl_str}"
        "2. Классификация role_tier и fit_score (0..100):\n"
        f"   - tier_1 (МАКСИМАЛЬНЫЙ ПРИОРИТЕТ): {tier_1_str}.\n"
        f"   - tier_2 (ВТОРОЙ ПРИОРИТЕТ — {g['tier_2_condition']}): {tier_2_str}.\n"
        "   - other (НЕ ЦЕЛЕВЫЕ РОЛИ, fit_score < 40): всё остальное.\n"
        "3. role_focus — насколько роль совпадает с профилем кандидата (для реальных целевых ролей):\n"
        f"   - role_focus='product_strategy' (fit_score 80..100): {g['focus_primary']}\n"
        f"   - role_focus='hybrid_tech' (fit_score 64..78): {g['focus_hybrid']}\n"
        f"   - role_focus='pure_ml_eng' (fit_score 52..62): {g['focus_off_profile']}\n"
        "   - requires_tech_degree=true, если явно требуют профильный диплом / PhD, которого нет в резюме.\n"
        "   - caveat_note: честная пометка на русском (до 90 симв.) про расхождение с профилем (либо '').\n"
        "4. География и страна ремоута:\n"
        "   - location_mode: 'remote' | 'hybrid' | 'onsite' | 'unknown'.\n"
        "   - geo_region: 'global' (весь мир / из любой точки мира) | 'us_ca' | 'eu_uk' | 'mena' | 'cis' | 'apac' | 'latam' | 'unknown'.\n"
        "   - location_label: понятная метка страны ремоута или офиса ('Remote • Global', 'Remote • США', 'Remote • СНГ', 'Москва').\n"
        "5. is_cis_author=true, если пост на русском ИЛИ у автора русское/славянское/СНГ имя или фамилия, либо опыт в СНГ.\n\n"
        f"=== ПРОФИЛЬ И РЕЗЮМЕ КАНДИДАТА ===\n{resume_summary[:1800]}\n\n"
        f"=== ПОСТЫ ДЛЯ ОЦЕНКИ ===\n{json.dumps(compact_items, ensure_ascii=False)}"
    )


def build_pitch_prompt(
    qualified_items: list[dict[str, Any]],
    resume_text: str,
    language: str,
    now_sec: float | None = None,
) -> str:
    """Формирует промпт для написания живых, метрико-ориентированных сообщений автору поста."""
    now = now_sec if now_sec is not None else time.time()
    lang_label = "РУССКОМ" if language == "ru" else "АНГЛИЙСКОМ (English)"

    payload = []
    for item in qualified_items:
        age_hours = round(max(0.0, (now - float(item["created_at"])) / 3600.0), 1)
        payload.append(
            {
                "original_urn": item["original_urn"],
                "age_hours": age_hours,
                "role_title": item["role_title"],
                "company": item["company"],
                "location_label": item.get("location_label") or "",
                "author_name": item.get("author_name") or "",
                "author_headline": item.get("author_headline") or "",
                "author_type": item["author_type"],
                "text": item["text"][:1600],
            }
        )

    return (
        "СИСТЕМНОЕ ПРАВИЛО: НЕ ВЫЗЫВАЙ НИКАКИЕ ИНСТРУМЕНТЫ (tools, bash, файлы, поиск). "
        "Верни ответ сразу в JSON по схеме.\n\n"
        f"Напиши персонализированные сообщения для прямого отклика в LinkedIn строго на {lang_label} языке.\n"
        "Жёсткие правила:\n"
        "1. Никакого AI-слопа, канцелярита и фраз «I hope this message finds you well» / «Доброго времени суток».\n"
        "2. connect_note_200 — заметка при добавлении в контакты СТРОГО НЕ ДЛИННЕЕ 195 СИМВОЛОВ (включая пробелы). "
        "Сразу суть: кто ты, 1 релевантный результат с цифрой из резюме ровно под задачу из поста, предложение списаться/созвониться.\n"
        "3. full_dm — сообщение в личку (450–700 символов): привязка к конкретике их поста + 2–3 релевантных кейса "
        "из резюме с реальными цифрами (строго без выдумывания фактов вне резюме).\n"
        "4. Если age_hours >= 72 (посту 3–7+ дней), аккуратно учти это в первой фразе "
        "(например: «Увидел ваш пост на этой неделе — если поиск ещё актуален...» / "
        "«Saw your post from earlier this week — if the search is still open...»).\n"
        "5. match_reason — краткая выжимка на русском языке (1–2 предложения), почему позиция подходит.\n\n"
        f"=== РЕЗЮМЕ КАНДИДАТА ===\n{resume_text}\n\n"
        f"=== ВАКАНСИИ ===\n{json.dumps(payload, ensure_ascii=False)}"
    )


def _fallback_pitch(item: dict[str, Any], resume_text: str, lang: str) -> dict[str, str]:
    """Универсальный резервный шаблон отклика без хардкода чужих метрик."""
    role = item["role_title"]
    company = item["company"]
    first_bullet = ""
    for line in resume_text.splitlines():
        clean = line.lstrip("-•*# ").strip()
        if len(clean) >= 35:
            first_bullet = clean[:110]
            break

    if lang == "ru":
        note = smart_truncate_note(
            f"Привет! Увидел пост про поиск {role} ({company}). Профильный опыт: {first_bullet}. Буду рад коротко пообщаться!",
            200,
        )
        dm = (
            f"Привет! Увидел ваш пост про роль {role} ({company}). "
            f"Мой профильный фокус: {first_bullet}. Буду рад поделиться релевантными кейсами и обсудить задачи команды!"
        )
    else:
        note = smart_truncate_note(
            f"Hi! Saw your post for {role} ({company}). Relevant background: {first_bullet}. Would love to connect!",
            200,
        )
        dm = (
            f"Hi! Saw your post regarding the {role} role ({company}). "
            f"Key background highlight: {first_bullet}. Happy to share relevant case studies and chat briefly!"
        )
    return {
        "match_reason": f"Совпадение по целевой роли {role} ({company}).",
        "connect_note_200": note,
        "full_dm": dm,
    }


def process_pending_batch(
    posts: list[dict[str, Any]],
    resumes: dict[str, str],
    scoring_cfg: dict[str, Any],
    runner: AgyRunner,
    prefer_cis_authors: bool = False,
    now_sec: float | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Прогоняет пачку кандидатов через универсальный двухэтапный конвейер:
    1) Триаж с определением страны ремоута и русскоязычности автора;
    2) Генерация питчей мини-батчами по 4 вакансии.
    """
    if not posts:
        return [], []

    now = now_sec if now_sec is not None else time.time()
    min_fit = int(scoring_cfg.get("min_fit_score", 62))
    posts_by_urn = {p["original_urn"]: p for p in posts}

    summary_source = resumes.get("en") or resumes.get("ru") or ""
    triage_out = runner.invoke_structured(
        prompt=build_triage_prompt(posts, summary_source, scoring_cfg=scoring_cfg),
        schema=TRIAGE_SCHEMA,
        model=runner.triage_model,
    )

    qualified_by_lang: dict[str, list[dict[str, Any]]] = {"ru": [], "en": []}
    rejected_urns: list[str] = []

    for dec in triage_out.get("decisions", []):
        urn = dec.get("original_urn")
        base_post = posts_by_urn.get(urn)
        if not base_post:
            continue

        fit = int(dec.get("fit_score", 0))
        role_tier = dec.get("role_tier", "other")
        lang = "ru" if base_post.get("language") == "ru" else "en"

        heuristic_cis = detect_cis_author(
            base_post.get("author_name"),
            base_post.get("author_headline"),
            base_post.get("text") or "",
            lang,
        )
        is_cis = bool(dec.get("is_cis_author")) or heuristic_cis

        work_fmt, geo_reg, loc_lbl = infer_geo_and_format(
            post_text=base_post.get("text") or "",
            author_headline=base_post.get("author_headline"),
            llm_format=dec.get("location_mode"),
            llm_region=dec.get("geo_region"),
            llm_location_label=dec.get("location_label"),
        )

        role_focus = dec.get("role_focus") or "product_strategy"
        req_degree = bool(dec.get("requires_tech_degree"))
        caveat_note = str(dec.get("caveat_note") or "").strip()[:140]

        priority = compute_priority_score(
            fit_score=fit,
            role_tier=role_tier,
            created_at_sec=float(base_post["created_at"]),
            scoring_cfg=scoring_cfg,
            is_cis_author=is_cis,
            prefer_cis_authors=prefer_cis_authors,
            role_focus=role_focus,
            requires_tech_degree=req_degree,
            now_sec=now,
        )

        role_title_val = str(dec.get("role_title") or "Target Role").strip()
        is_ru_or_cis = (lang == "ru") or is_cis
        effective_min_fit = int(
            scoring_cfg.get("min_fit_score_ru", scoring_cfg.get("min_fit_score", 45))
            if is_ru_or_cis
            else scoring_cfg.get("min_fit_score_en", scoring_cfg.get("min_fit_score", 62))
        )
        disqualified = is_disqualified_match(
            role_title=role_title_val,
            role_tier=role_tier,
            post_text=base_post.get("text") or "",
            scoring_cfg=scoring_cfg,
            is_ru_or_cis=is_ru_or_cis,
        )

        # Нецелевые роли (role_tier='other') никогда не попадают в «Новые», даже при высоком fit от LLM
        if (
            not dec.get("is_real_opportunity")
            or role_tier not in {"tier_1", "tier_2"}
            or disqualified
            or fit < effective_min_fit
            or priority <= 0.0
        ):
            rejected_urns.append(urn)
            continue

        merged = {
            **base_post,
            "role_tier": role_tier,
            "role_focus": role_focus,
            "requires_tech_degree": req_degree,
            "caveat_note": caveat_note,
            "fit_score": fit,
            "priority_score": priority,
            "company": dec.get("company") or "Не указана",
            "role_title": dec.get("role_title") or "Target Role",
            "location_mode": work_fmt,
            "geo_region": geo_reg,
            "location_label": loc_lbl,
            "is_cis_author": is_cis,
            "author_type": dec.get("author_type") or "hiring_manager",
        }
        qualified_by_lang[lang].append(merged)

    decided_urns = {d.get("original_urn") for d in triage_out.get("decisions", [])}
    for urn in posts_by_urn:
        if urn not in decided_urns:
            rejected_urns.append(urn)

    final_matches: list[dict[str, Any]] = []
    chunk_sz = max(1, runner.pitch_batch_size)

    for lang, items in qualified_by_lang.items():
        if not items:
            continue
        resume_for_lang = resumes.get(lang) or resumes.get("en") or resumes.get("ru") or ""

        for start_idx in range(0, len(items), chunk_sz):
            sub_items = items[start_idx : start_idx + chunk_sz]
            pitches_map: dict[str, dict[str, Any]] = {}
            try:
                pitch_out = runner.invoke_structured(
                    prompt=build_pitch_prompt(sub_items, resume_for_lang, language=lang, now_sec=now),
                    schema=PITCH_SCHEMA,
                    model=runner.pitch_model,
                )
                pitches_map = {p["original_urn"]: p for p in pitch_out.get("pitches", [])}
            except Exception as exc:
                logger.warning("Сбой генерации питча для под-батча (%s), применяем резервный шаблон: %s", lang, exc)

            for item in sub_items:
                urn = item["original_urn"]
                fb = _fallback_pitch(item, resume_for_lang, lang)
                pitch = pitches_map.get(urn, {})
                note_200 = smart_truncate_note(
                    pitch.get("connect_note_200") or fb["connect_note_200"],
                    limit=200,
                )
                final_matches.append(
                    {
                        "original_urn": urn,
                        "role_tier": item["role_tier"],
                        "role_focus": item["role_focus"],
                        "caveat_note": item["caveat_note"],
                        "fit_score": item["fit_score"],
                        "priority_score": item["priority_score"],
                        "company": item["company"],
                        "role_title": item["role_title"],
                        "location_mode": item["location_mode"],
                        "geo_region": item["geo_region"],
                        "location_label": item["location_label"],
                        "is_cis_author": item["is_cis_author"],
                        "author_type": item["author_type"],
                        "language": lang,
                        "match_reason": pitch.get("match_reason") or fb["match_reason"],
                        "connect_note_200": note_200,
                        "full_dm": (pitch.get("full_dm") or fb["full_dm"]).strip(),
                    }
                )

    return final_matches, rejected_urns
