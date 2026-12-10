"""Тесты агента первичной настройки: нормализация профиля, генерация конфига, запись файлов и CLI init."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from radar import cli
from radar.agy_client import build_triage_prompt
from radar.config import EXAMPLE_CONFIG_PATH
from radar.geo import count_boolean_operators
from radar.onboarding import (
    apply_profile_to_config,
    extract_resume_text,
    normalize_cli_path,
    normalize_profile,
    write_onboarding,
)

RAW_PROFILE = {
    "clarifying_questions": [],
    "title": "Data Engineering Radar",
    "tier_1_titles": ["Lead Data Engineer", "Head of Data Engineering", "Lead Data Engineer", "Руководитель data-инженерии"],
    "tier_2_titles": ["Data Platform Architect"],
    "excluded_keywords": ["Junior", "Intern"],
    "include_russian_search": True,
    "include_english_search": True,
    "prefer_cis_authors": True,
    "require_domain_for_tier_2": True,
    "tier_2_domain_keywords": ["FinTech", "банк"],
    "role_guidance": {
        "level_rule": "Нужен лид или руководитель data-инженерии, не рядовой инженер.",
        "accept_examples": ["Lead Data Engineer", "Head of Data Platform"],
        "reject_examples": ["Middle Data Engineer", "Data Analyst"],
        "tier_2_condition": "только в финтехе",
        "focus_primary": "строит data-платформу и руководит командой",
        "focus_hybrid": "лид, но 80% времени пишет код",
        "focus_off_profile": "чистый BI / аналитика",
    },
    "focus_labels": {"primary": "🎯 Data Platform Lead", "hybrid": "🔧 Hands-on", "off_profile": "⚙️ BI"},
    "resume_ru": "# Иван\nВедущий инженер данных, 8 лет.",
    "resume_en": "# Ivan\nLead Data Engineer, 8 years.",
}


def _make_project(tmp_path: Path) -> Path:
    (tmp_path / "config.example.json").write_text(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    return tmp_path


def test_normalize_profile_dedupes_lowercases_domain_and_rejects_empty_roles() -> None:
    prof = normalize_profile(RAW_PROFILE)
    assert prof["tier_1_titles"] == ["Lead Data Engineer", "Head of Data Engineering", "Руководитель data-инженерии"]
    assert prof["tier_2_domain_keywords"] == ["fintech", "банк"]
    assert prof["require_domain_for_tier_2"] is True
    assert prof["role_guidance"]["accept_examples"] == ["Lead Data Engineer", "Head of Data Platform"]

    with pytest.raises(ValueError):
        normalize_profile({**RAW_PROFILE, "tier_1_titles": []})

    # Домен без ключевых слов не включает жёсткий фильтр (иначе отсеклось бы всё)
    assert normalize_profile({**RAW_PROFILE, "tier_2_domain_keywords": []})["require_domain_for_tier_2"] is False


def test_apply_profile_generates_valid_queries_and_keeps_base_watch_sources() -> None:
    base = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    base["sweep"]["watch_sources"] = [{"id": "agg", "url": "https://www.linkedin.com/company/x/posts/"}]
    cfg = apply_profile_to_config(normalize_profile(RAW_PROFILE), base)

    assert cfg["profile"]["onboarded"] is True
    assert cfg["scoring"]["tier_1_titles"][0] == "Lead Data Engineer"
    assert cfg["scoring"]["role_guidance"]["level_rule"].startswith("Нужен лид")
    assert cfg["sweep"]["watch_sources"][0]["id"] == "agg"
    queries = cfg["sweep"]["search_queries"]
    assert len(queries) >= 4
    assert all(count_boolean_operators(q["query"]) <= 5 for q in queries)
    assert any(q["id"].startswith("ru_") for q in queries) and any(q["id"].startswith("en_") for q in queries)
    # Исходный конфиг не мутируется
    assert base["profile"].get("onboarded") is False


def test_write_onboarding_protects_existing_profile_and_backs_up_on_force(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    prof = normalize_profile(RAW_PROFILE)

    written = write_onboarding(prof, root)
    cfg = json.loads((root / "config.json").read_text(encoding="utf-8"))
    assert cfg["profile"]["title"] == "Data Engineering Radar"
    assert (root / "profile" / "resume_ru.md").read_text(encoding="utf-8").startswith("# Иван")
    assert "backup" not in written

    with pytest.raises(FileExistsError):
        write_onboarding(prof, root)

    written_force = write_onboarding({**prof, "title": "Second"}, root, force=True)
    assert written_force["backup"].exists()
    assert json.loads(written_force["backup"].read_text(encoding="utf-8"))["profile"]["title"] == "Data Engineering Radar"
    assert list((root / "profile").glob("resume_ru.backup-*.md"))


def test_triage_prompt_uses_profile_guidance_instead_of_hardcoded_ai_rules() -> None:
    cfg = apply_profile_to_config(normalize_profile(RAW_PROFILE), json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8")))
    prompt = build_triage_prompt([], "resume", cfg["scoring"])
    assert "Нужен лид или руководитель data-инженерии" in prompt
    assert "Middle Data Engineer" in prompt
    assert "Head of AI Hub" not in prompt

    # Без role_guidance используется нейтральное правило по целевым ролям
    neutral = build_triage_prompt([], "resume", {"tier_1_titles": ["Product Designer"]})
    assert "Product Designer" in neutral
    assert "AI/R&D" not in neutral


def test_extract_resume_text_and_dragged_paths(tmp_path: Path) -> None:
    md = tmp_path / "my cv.md"
    md.write_text("# CV\nHead of Product", encoding="utf-8")
    assert extract_resume_text(md) == "# CV\nHead of Product"
    assert normalize_cli_path(f"'{md}'") == md
    assert normalize_cli_path(str(md).replace(" ", "\\ ")) == md
    with pytest.raises(ValueError):
        bad = tmp_path / "cv.xyz"
        bad.write_text("x", encoding="utf-8")
        extract_resume_text(bad)


def test_cli_init_from_json_writes_profile_without_agy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_project(tmp_path)
    profile_json = tmp_path / "profile.json"
    profile_json.write_text(json.dumps(RAW_PROFILE, ensure_ascii=False), encoding="utf-8")
    example_cfg = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))

    monkeypatch.setattr(cli, "PROJECT_ROOT", root)
    monkeypatch.setattr(cli, "load_config", lambda: example_cfg)
    monkeypatch.setattr(cli, "ensure_auth_token", lambda sync_extension=True: "t")
    monkeypatch.setattr(cli, "_restart_daemon_if_installed", lambda: None)

    args = argparse.Namespace(resume=None, wishes=None, from_json=str(profile_json), yes=True, force=False)
    assert cli.run_init(args) == 0
    saved = json.loads((root / "config.json").read_text(encoding="utf-8"))
    assert saved["profile"]["onboarded"] is True
    assert saved["scoring"]["tier_2_domain_keywords"] == ["fintech", "банк"]

    # Повторный неинтерактивный init без --force ничего не ломает
    monkeypatch.setattr(cli, "load_config", lambda: saved)
    assert cli.run_init(args) == 0
    assert json.loads((root / "config.json").read_text(encoding="utf-8"))["profile"]["title"] == "Data Engineering Radar"
