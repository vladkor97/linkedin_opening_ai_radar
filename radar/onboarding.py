"""Агент первичной настройки: читает резюме и пожелания пользователя и собирает под него профиль поиска."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from radar.agy_client import DEFAULT_ROLE_GUIDANCE, AgyRunner
from radar.geo import count_boolean_operators, generate_search_queries_from_roles

TEXT_SUFFIXES = {".md", ".txt", ".markdown"}
TEXTUTIL_SUFFIXES = {".docx", ".doc", ".rtf", ".odt", ".html", ".htm"}
MAX_RESUME_CHARS = 12000

# Извлечение текста из PDF через системный PDFKit (JXA) — без сторонних Python-зависимостей
PDF_JXA_SCRIPT = (
    "function run(argv){ObjC.import('PDFKit');"
    "var d=$.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(argv[0]));"
    "if(!d||d.isNil()){return '';}return d.string.js;}"
)

ONBOARDING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clarifying_questions": {"type": "array", "items": {"type": "string"}},
        "title": {"type": "string"},
        "tier_1_titles": {"type": "array", "items": {"type": "string"}},
        "tier_2_titles": {"type": "array", "items": {"type": "string"}},
        "excluded_keywords": {"type": "array", "items": {"type": "string"}},
        "include_russian_search": {"type": "boolean"},
        "include_english_search": {"type": "boolean"},
        "prefer_cis_authors": {"type": "boolean"},
        "require_domain_for_tier_2": {"type": "boolean"},
        "tier_2_domain_keywords": {"type": "array", "items": {"type": "string"}},
        "role_guidance": {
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
        "focus_labels": {
            "type": "object",
            "properties": {
                "primary": {"type": "string"},
                "hybrid": {"type": "string"},
                "off_profile": {"type": "string"},
            },
            "required": ["primary", "hybrid", "off_profile"],
        },
        "resume_ru": {"type": "string"},
        "resume_en": {"type": "string"},
    },
    "required": [
        "clarifying_questions",
        "title",
        "tier_1_titles",
        "tier_2_titles",
        "excluded_keywords",
        "include_russian_search",
        "include_english_search",
        "prefer_cis_authors",
        "require_domain_for_tier_2",
        "tier_2_domain_keywords",
        "role_guidance",
        "focus_labels",
        "resume_ru",
        "resume_en",
    ],
}


def extract_resume_text(path: Path) -> str:
    """Достаёт текст резюме из .md/.txt, .pdf (PDFKit) или .docx/.doc/.rtf (textutil macOS)."""
    path = path.expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Файл резюме не найден: {path}")
    suffix = path.suffix.lower()
    if suffix in TEXT_SUFFIXES:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    if suffix == ".pdf":
        proc = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", PDF_JXA_SCRIPT, str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        text = proc.stdout.strip()
        if proc.returncode != 0 or not text:
            raise RuntimeError(f"Не удалось извлечь текст из PDF (скан без текстового слоя?): {path}")
        return text
    if suffix in TEXTUTIL_SUFFIXES:
        proc = subprocess.run(
            ["textutil", "-convert", "txt", "-stdout", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise RuntimeError(f"Не удалось прочитать документ через textutil: {path}")
        return proc.stdout.strip()
    raise ValueError(f"Неподдерживаемый формат резюме {suffix}: используй .pdf, .docx, .md или .txt")


def normalize_cli_path(raw: str) -> Path:
    """Нормализует путь, перетащенный в терминал (кавычки и экранированные пробелы)."""
    clean = raw.strip().strip("'\"").replace("\\ ", " ")
    return Path(clean).expanduser()


def build_onboarding_prompt(resume_text: str, wishes: str, answers: str = "") -> str:
    """Промпт агента онбординга: из резюме и пожеланий собрать профиль поиска вакансий в LinkedIn."""
    answers_block = f"\n=== ОТВЕТЫ НА УТОЧНЯЮЩИЕ ВОПРОСЫ ===\n{answers.strip()}\n" if answers.strip() else ""
    return (
        "СИСТЕМНОЕ ПРАВИЛО: НЕ ВЫЗЫВАЙ НИКАКИЕ ИНСТРУМЕНТЫ. Ответь строго одним JSON-объектом по схеме.\n\n"
        "Ты — агент первичной настройки радара вакансий LinkedIn. Радар ищет посты рекрутеров и нанимающих менеджеров "
        "в LinkedIn (RU и EN), фильтрует их LLM-триажем и пишет отклики. Твоя задача — по резюме и пожеланиям "
        "пользователя собрать профиль поиска.\n"
        "Правила:\n"
        "1. tier_1_titles (4–10): главные целевые роли. Обязательно английские варианты тайтлов, как их пишут в LinkedIn "
        "(Head of Product, Senior Data Engineer), и, если пользователь рассматривает RU/СНГ-рынок, 2–4 русских варианта "
        "(Руководитель продукта, Ведущий инженер данных). Уровень — не ниже текущего грейда из резюме, если пользователь не просит иначе.\n"
        "2. tier_2_titles (0–6): смежные роли, которые тоже интересны, но во вторую очередь.\n"
        "3. excluded_keywords: слова в тайтле, которые точно не нужны (грейды ниже уровня: Junior, Intern, Стажёр; чужие функции).\n"
        "4. role_guidance — инструкция для LLM-триажа на русском:\n"
        "   - level_rule: одно-два предложения, какой уровень и какая функция подходят, а какие нет (с учётом грейда).\n"
        "   - accept_examples (6–12): конкретные тайтлы, которые подходят, включая нестандартные формулировки рекрутеров.\n"
        "   - reject_examples (6–14): похожие, но НЕ подходящие тайтлы (уровень ниже, соседняя функция, IC вместо менеджера и наоборот).\n"
        "   - tier_2_condition: когда смежные роли подходят (например, только в нужном домене).\n"
        "   - focus_primary / focus_hybrid / focus_off_profile: что считать точным попаданием, частичным и узкой специализацией.\n"
        "5. focus_labels: короткие (до 40 символов) подписи с эмодзи для этих трёх уровней совпадения.\n"
        "6. require_domain_for_tier_2=true и tier_2_domain_keywords (3–10 слов в нижнем регистре, RU+EN), "
        "если пользователь хочет только определённый домен/индустрию; иначе false и [].\n"
        "7. include_russian_search — ищет ли пользователь в RU/СНГ-сегменте; include_english_search — в международном. "
        "prefer_cis_authors — хочет ли приоритет русскоязычным авторам.\n"
        "8. resume_ru и resume_en: резюме в Markdown на русском и английском (переведи недостающий язык). "
        "СТРОГО без выдуманных фактов, цифр и мест работы — только то, что есть в исходнике. До 6000 символов каждое.\n"
        "9. title: короткое название дашборда (например, «Head of Product Radar»).\n"
        "10. clarifying_questions (0–3): задавай вопросы ТОЛЬКО если без ответа нельзя выбрать роли или уровень "
        "(например, пожелания пустые и резюме допускает две разные карьерные траектории). Если ответы уже даны — верни [].\n\n"
        f"=== ПОЖЕЛАНИЯ ПОЛЬЗОВАТЕЛЯ ===\n{wishes.strip() or '(не указаны — выведи из резюме)'}\n"
        f"{answers_block}\n"
        f"=== РЕЗЮМЕ ===\n{resume_text[:MAX_RESUME_CHARS]}"
    )


def run_onboarding_agent(
    resume_text: str,
    wishes: str,
    runner: AgyRunner,
    answers: str = "",
) -> dict[str, Any]:
    """Вызывает agy на модели питчей (она точнее) и возвращает сырой профиль по ONBOARDING_SCHEMA."""
    return runner.invoke_structured(
        prompt=build_onboarding_prompt(resume_text, wishes, answers),
        schema=ONBOARDING_SCHEMA,
        model=runner.pitch_model,
    )


def _clean_list(values: Any, limit: int, max_len: int = 80) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for v in values or []:
        s = " ".join(str(v).split())[:max_len]
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out[:limit]


def normalize_profile(raw: dict[str, Any]) -> dict[str, Any]:
    """Валидирует и подрезает профиль от агента (agy или внешнего кодингового агента)."""
    tier_1 = _clean_list(raw.get("tier_1_titles"), 10)
    if not tier_1:
        raise ValueError("Профиль без целевых ролей (tier_1_titles пуст) — нечего искать")

    guidance_raw = raw.get("role_guidance") or {}
    guidance: dict[str, Any] = {}
    for key, default in DEFAULT_ROLE_GUIDANCE.items():
        val = guidance_raw.get(key)
        if isinstance(default, list):
            guidance[key] = _clean_list(val, 16, 120)
        else:
            guidance[key] = " ".join(str(val).split())[:400] if isinstance(val, str) and val.strip() else default

    labels_raw = raw.get("focus_labels") or {}
    labels = {
        "primary": str(labels_raw.get("primary") or "🎯 Точно в профиль")[:48],
        "hybrid": str(labels_raw.get("hybrid") or "🔧 Частично в профиль")[:48],
        "off_profile": str(labels_raw.get("off_profile") or "⚙️ Узкая специализация")[:48],
    }

    domain_keywords = [k.lower() for k in _clean_list(raw.get("tier_2_domain_keywords"), 12, 40)]
    return {
        "title": " ".join(str(raw.get("title") or "LinkedIn Job Radar").split())[:80],
        "tier_1_titles": tier_1,
        "tier_2_titles": _clean_list(raw.get("tier_2_titles"), 6),
        "excluded_keywords": _clean_list(raw.get("excluded_keywords"), 20, 40),
        "include_russian_search": bool(raw.get("include_russian_search", True)),
        "include_english_search": bool(raw.get("include_english_search", True)),
        "prefer_cis_authors": bool(raw.get("prefer_cis_authors", False)),
        "require_domain_for_tier_2": bool(raw.get("require_domain_for_tier_2")) and bool(domain_keywords),
        "tier_2_domain_keywords": domain_keywords,
        "role_guidance": guidance,
        "focus_labels": labels,
        "resume_ru": str(raw.get("resume_ru") or "").strip(),
        "resume_en": str(raw.get("resume_en") or "").strip(),
    }


def apply_profile_to_config(profile: dict[str, Any], base_cfg: dict[str, Any]) -> dict[str, Any]:
    """Накладывает профиль на конфиг: роли, правила триажа, языки и заново сгенерированные запросы LinkedIn."""
    cfg = json.loads(json.dumps(base_cfg))
    prof = cfg.setdefault("profile", {})
    scoring = cfg.setdefault("scoring", {})
    sweep = cfg.setdefault("sweep", {})

    prof.update(
        {
            "title": profile["title"],
            "prefer_cis_authors": profile["prefer_cis_authors"],
            "include_russian_search": profile["include_russian_search"],
            "include_english_search": profile["include_english_search"],
            "auto_generate_queries": True,
            "focus_labels": profile["focus_labels"],
            "onboarded": True,
            "onboarded_at": time.strftime("%Y-%m-%d %H:%M"),
        }
    )
    scoring.update(
        {
            "tier_1_titles": profile["tier_1_titles"],
            "tier_2_titles": profile["tier_2_titles"],
            "excluded_keywords": profile["excluded_keywords"],
            "role_guidance": profile["role_guidance"],
            "require_ai_domain_for_tier_2": profile["require_domain_for_tier_2"],
            "tier_2_domain_keywords": profile["tier_2_domain_keywords"],
        }
    )
    scoring.setdefault("learned_negative_roles", [])

    queries = generate_search_queries_from_roles(
        tier_1_titles=profile["tier_1_titles"],
        tier_2_titles=profile["tier_2_titles"],
        include_russian=profile["include_russian_search"],
        include_english=profile["include_english_search"],
    )
    # Жёсткий инвариант LinkedIn: больше 5 булевых операторов обнуляют выдачу
    sweep["search_queries"] = [q for q in queries if count_boolean_operators(q["query"]) <= 5]
    sweep.setdefault("watch_sources", [])
    return cfg


def is_onboarded(cfg: dict[str, Any]) -> bool:
    """Проверяет, прошёл ли пользователь первичную настройку."""
    return bool(cfg.get("profile", {}).get("onboarded"))


def write_onboarding(
    profile: dict[str, Any],
    project_root: Path,
    force: bool = False,
) -> dict[str, Path]:
    """Сохраняет config.json и резюме; существующий настроенный профиль бэкапится и без force не трогается."""
    cfg_path = project_root / "config.json"
    example_path = project_root / "config.example.json"
    profile_dir = project_root / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    written: dict[str, Path] = {}
    if cfg_path.exists():
        base_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if is_onboarded(base_cfg) and not force:
            raise FileExistsError("Профиль уже настроен — для перенастройки запусти с --force (старый конфиг сохранится в бэкап)")
        if is_onboarded(base_cfg):
            backup = project_root / f"config.backup-{time.strftime('%Y%m%d-%H%M%S')}.json"
            shutil.copyfile(cfg_path, backup)
            written["backup"] = backup
    else:
        base_cfg = json.loads(example_path.read_text(encoding="utf-8"))

    new_cfg = apply_profile_to_config(profile, base_cfg)
    cfg_path.write_text(json.dumps(new_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    written["config"] = cfg_path

    for lang in ("ru", "en"):
        text = profile.get(f"resume_{lang}") or ""
        if text:
            target = profile_dir / f"resume_{lang}.md"
            if target.exists():
                shutil.copyfile(target, profile_dir / f"resume_{lang}.backup-{time.strftime('%Y%m%d-%H%M%S')}.md")
            target.write_text(text.strip() + "\n", encoding="utf-8")
            written[f"resume_{lang}"] = target
    return written


def summarize_profile(profile: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Человекочитаемая сводка профиля для подтверждения в терминале."""
    queries = cfg.get("sweep", {}).get("search_queries", [])
    langs = [name for flag, name in ((profile["include_russian_search"], "RU/СНГ"), (profile["include_english_search"], "EN")) if flag]
    lines = [
        f"Дашборд: {profile['title']}",
        f"Приоритет 1: {', '.join(profile['tier_1_titles'])}",
        f"Приоритет 2: {', '.join(profile['tier_2_titles']) or '—'}",
        f"Стоп-слова: {', '.join(profile['excluded_keywords']) or '—'}",
        f"Правило уровня: {profile['role_guidance']['level_rule']}",
        f"Не показывать: {', '.join(profile['role_guidance']['reject_examples']) or '—'}",
        f"Рынки: {', '.join(langs) or '—'}; приоритет русскоязычным авторам: {'да' if profile['prefer_cis_authors'] else 'нет'}",
        f"Поисковых запросов LinkedIn: {len(queries)}",
    ]
    lines.extend(f"   • {q['query']}" for q in queries)
    return "\n".join(lines)
