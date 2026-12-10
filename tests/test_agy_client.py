"""Тесты двухэтапного конвейера agy_client: проверка флагов CLI, разделения RU/EN и отсева шума."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

from radar.agy_client import AgyRunner, process_pending_batch


class FakeAgyRunner(AgyRunner):
    """Тестовый двойник AgyRunner для проверки маршрутизации промптов без сетевого вызова."""

    def __init__(self) -> None:
        super().__init__(
            {
                "binary_path": "agy",
                "triage_model": "gemini-4-hydrogen-low",
                "pitch_model": "gemini-4-carbon-low",
                "disable_overage_credits": True,
                "timeout_seconds": 60,
                "pitch_batch_size": 4,
            }
        )
        self.calls: list[dict[str, Any]] = []

    def invoke_structured(self, prompt: str, schema: dict[str, Any], model: str) -> dict[str, Any]:
        self.calls.append({"prompt": prompt, "model": model})
        if "decisions" in schema["properties"]:
            return {
                "decisions": [
                    {
                        "original_urn": "urn:li:activity:1",
                        "is_real_opportunity": True,
                        "role_tier": "tier_1",
                        "role_focus": "product_strategy",
                        "requires_tech_degree": False,
                        "caveat_note": "",
                        "fit_score": 92,
                        "company": "Nebula Health AI",
                        "role_title": "Head of AI & R&D",
                        "location_mode": "remote",
                        "geo_region": "us_ca",
                        "location_label": "Remote • США",
                        "is_cis_author": False,
                        "author_type": "founder",
                    },
                    {
                        "original_urn": "urn:li:activity:2",
                        "is_real_opportunity": True,
                        "role_tier": "tier_2",
                        "role_focus": "hybrid_tech",
                        "requires_tech_degree": True,
                        "caveat_note": "Просят диплом CS/математики",
                        "fit_score": 74,
                        "company": "FinAgent",
                        "role_title": "CPO AI-продукта",
                        "location_mode": "remote",
                        "geo_region": "global",
                        "location_label": "Remote • Global",
                        "is_cis_author": True,
                        "author_type": "hiring_manager",
                    },
                    {
                        "original_urn": "urn:li:activity:3",
                        "is_real_opportunity": False,
                        "role_tier": "other",
                        "role_focus": "product_strategy",
                        "requires_tech_degree": False,
                        "caveat_note": "",
                        "fit_score": 25,
                        "company": "Blog",
                        "role_title": "None",
                        "location_mode": "unknown",
                        "geo_region": "unknown",
                        "location_label": "Unknown",
                        "is_cis_author": False,
                        "author_type": "executive_peer",
                    },
                ]
            }

        # Второй этап: генерация питчей для конкретного языка
        if "АНГЛИЙСКОМ" in prompt:
            return {
                "pitches": [
                    {
                        "original_urn": "urn:li:activity:1",
                        "match_reason": "Идеальный мэтч по MedTech CV и построению AI R&D команд.",
                        "connect_note_200": "Hi! Built 2 AI R&D teams (22+ shipped AI products, -68% QA cost, MedTech CV 90%+ acc). Open to chatting about Head of AI?",
                        "full_dm": "Saw your post earlier this week...",
                    }
                ]
            }
        return {
            "pitches": [
                {
                    "original_urn": "urn:li:activity:2",
                    "match_reason": "Подходит как Tier 2 роль CPO в агентском AI-продукте.",
                    "connect_note_200": "Привет! Запустил 22+ AI-продукта (80M+ юзеров) и агентские LLM-пайплайны с ростом до 14K MPU. Буду рад обсудить роль CPO!",
                    "full_dm": "Привет! Увидел пост про поиск CPO...",
                }
            ]
        }


def test_agy_runner_passes_no_overage_credits_flag() -> None:
    runner = AgyRunner(
        {
            "binary_path": "agy",
            "triage_model": "gemini-4-hydrogen-low",
            "pitch_model": "gemini-4-carbon-high",
            "disable_overage_credits": True,
            "timeout_seconds": 30,
        }
    )

    fake_stdout = json.dumps(
        {
            "status": "SUCCESS",
            "structured_output": {"decisions": []},
        }
    )

    with patch("subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = fake_stdout
        mock_run.return_value.stderr = ""

        out = runner.invoke_structured("test prompt", {"type": "object", "properties": {"decisions": {}}}, "gemini-4-hydrogen-low")
        assert out == {"decisions": []}

        called_cmd = mock_run.call_args[0][0]
        assert "--settings" in called_cmd
        idx = called_cmd.index("--settings")
        assert json.loads(called_cmd[idx + 1]) == {"useG1Credits": False}
        assert "--disable-slash-commands" in called_cmd


def test_two_stage_pipeline_splits_languages_and_ranks_tiers() -> None:
    now = 1_760_000_000.0
    posts = [
        {
            "original_urn": "urn:li:activity:1",
            "author_name": "Alex Founder",
            "author_headline": "CEO @ Nebula Health AI",
            "text": "Hiring a Head of AI & R&D to scale our clinical AI org.",
            "language": "en",
            "created_at": now - 90 * 3600,  # Посту почти 4 дня — должен сработать учёт возраста в промпте
        },
        {
            "original_urn": "urn:li:activity:2",
            "author_name": "Иван Петров",
            "author_headline": "Founder @ FinAgent",
            "text": "Ищем CPO AI-продукта на глобальный рынок, пишите в ЛС.",
            "language": "ru",
            "created_at": now - 4 * 3600,
        },
        {
            "original_urn": "urn:li:activity:3",
            "author_name": "Blogger",
            "author_headline": "Influencer",
            "text": "Why every company needs a CAIO in 2027...",
            "language": "en",
            "created_at": now - 1 * 3600,
        },
    ]

    runner = FakeAgyRunner()
    scoring_cfg = {
        "min_fit_score": 65,
        "max_age_hours": 240.0,
        "freshness_half_life_hours": 72.0,
        "tier_1_bonus": 8.0,
        "tier_2_bonus": 0.0,
    }
    matches, rejected = process_pending_batch(
        posts=posts,
        resumes={"ru": "РУССКОЕ РЕЗЮМЕ КАНДИДАТА", "en": "ENGLISH RESUME OF CANDIDATE"},
        scoring_cfg=scoring_cfg,
        runner=runner,
        now_sec=now,
    )

    assert rejected == ["urn:li:activity:3"]
    assert len(matches) == 2

    # 1 вызов на триаж (hydrogen-low) + 2 вызова на питчи (RU и EN на carbon-low)
    assert [c["model"] for c in runner.calls] == [
        "gemini-4-hydrogen-low",
        "gemini-4-carbon-low",
        "gemini-4-carbon-low",
    ]
    assert any("РУССКОЕ РЕЗЮМЕ КАНДИДАТА" in c["prompt"] for c in runner.calls)
    assert any("ENGLISH RESUME OF CANDIDATE" in c["prompt"] for c in runner.calls)

    for m in matches:
        assert len(m["connect_note_200"]) <= 200


def test_stage2_timeout_falls_back_without_losing_found_vacancies() -> None:
    class FailingPitchRunner(FakeAgyRunner):
        def invoke_structured(self, prompt: str, schema: dict[str, Any], model: str) -> dict[str, Any]:
            if "pitches" in schema["properties"]:
                raise RuntimeError("Simulated pitch timeout")
            return super().invoke_structured(prompt, schema, model)

    now = 1_760_000_000.0
    posts = [
        {
            "original_urn": "urn:li:activity:1",
            "author_name": "Alex Founder",
            "author_headline": "CEO",
            "text": "Hiring Head of AI & R&D",
            "language": "en",
            "created_at": now - 3600,
        }
    ]
    matches, _rejected = process_pending_batch(
        posts=posts,
        resumes={"ru": "RU", "en": "EN"},
        scoring_cfg={"min_fit_score": 62, "max_age_hours": 240.0, "freshness_half_life_hours": 72.0},
        runner=FailingPitchRunner(),
        now_sec=now,
    )
    assert len(matches) == 1
    assert matches[0]["role_title"] == "Head of AI & R&D"
    assert len(matches[0]["connect_note_200"]) <= 200


def test_user_feedback_examples_reject_cto_and_non_ai_product_while_keeping_ai_execs() -> None:
    from radar.agy_client import is_disqualified_match

    exec_cfg = {
        "tier_1_titles": ["Head of AI", "Head of R&D", "CAIO", "AI Lead", "Director of AI"],
        "tier_2_titles": ["CPO", "Chief Product Officer", "Head of AI Product"],
        "excluded_keywords": ["Junior", "Intern"],
        "learned_negative_roles": ["Chief Technology Officer", "Data Team Lead"],
        "require_ai_domain_for_tier_2": True,
    }

    # 1. Пример 1 — чистый CTO без Head of AI -> должен отсекаться
    assert is_disqualified_match(
        "Chief Technology Officer",
        "tier_1",
        "We are looking for a Chief Technology Officer to drive our technology vision in financial services.",
        exec_cfg,
    ) is True

    # 2. Пример 2 (ShopCo) — Product Lead / Data Team Lead в обычном e-com без AI -> отсекается
    assert is_disqualified_match(
        "Product Lead / Data Team Lead",
        "tier_2",
        "Ищу в ShopCo двух лидеров: Data Team Lead и Product Lead возглавить направление маркетплейсов.",
        exec_cfg,
    ) is True

    # 3. Пример 3 — Head of Product в CPA/подписках (упомянут только SQL/цифры с помощью ИИ) -> отсекается
    assert is_disqualified_match(
        "Head of Product",
        "tier_2",
        "Ищу Head of Product в подписочные web-сервисы: CPA, эквайринг, сами достаёте цифры из базы с помощью ИИ.",
        exec_cfg,
    ) is True

    # 4. Пример 4 — сторонний зарплатный дайджест -> отсекается
    assert is_disqualified_match(
        "Head of AI",
        "tier_1",
        "A supplement chain is paying $250K for AI. A 109-year-old engineering firm is paying $270K.",
        exec_cfg,
    ) is True

    # 5. Пример 5 — CPO / Head of Product в US-Based AI Startup (AI SaaS platform) -> ОСТАЁТСЯ!
    assert is_disqualified_match(
        "Chief Product Officer (CPO) / Head of Product",
        "tier_2",
        "US-Based AI Startup | Remote. Building an AI SaaS platform for digital process automation. #AI #CPO",
        exec_cfg,
    ) is False

    # 6. Пример 6 — реальные Head of AI -> ОСТАЮТСЯ!
    assert is_disqualified_match(
        "Head of AI",
        "tier_1",
        "Продуктовая компания в поисках Head of AI. Запуск LLM и AI-агентов в продакшн, прямое подчинение CEO.",
        exec_cfg,
        is_ru_or_cis=True,
    ) is False

    # 7. High-Recall RU: гибридные русскоязычные тайтлы (CTO / Head of AI Research, AI Lead / AI-инженер, Руководитель ML-платформы) НЕ режутся автофильтром
    assert is_disqualified_match(
        "CTO / Head of AI Research",
        "tier_1",
        "Ищем CTO / Head of AI Research в команду NeuroLab для развития исследовательского и продуктового ИИ-направления.",
        exec_cfg,
        is_ru_or_cis=True,
    ) is False
    assert is_disqualified_match(
        "AI Lead / AI-инженер (глава AI-инициативы)",
        "tier_1",
        "Ищем лидера AI-направления: запуск продуктов с LLM и сбор команды.",
        exec_cfg,
        is_ru_or_cis=True,
    ) is False
    assert is_disqualified_match(
        "Руководитель ML-платформы",
        "tier_1",
        "В ProptechCo открыта позиция Руководителя ML-платформы и AI-сервисов.",
        exec_cfg,
        is_ru_or_cis=True,
    ) is False


def test_line_and_ic_ai_roles_are_cut_for_exec_profile_regardless_of_language() -> None:
    from radar.agy_client import is_disqualified_match

    exec_cfg = {
        "tier_1_titles": ["Head of AI", "Head of R&D", "CAIO", "AI Lead", "Руководитель направления ИИ"],
        "tier_2_titles": ["CPO", "Chief Product Officer"],
        "excluded_keywords": ["Junior"],
        "learned_negative_roles": ["Chief Technology Officer", "Data Team Lead"],
        "require_ai_domain_for_tier_2": True,
    }
    ai_text = "Компания внедряет LLM и AI-агентов в продукт, ищем человека в команду."
    # Реальные жалобы: в «Новых» висели линейные роли вместо руководящих
    for junk_title in (
        "AI Tech Lead",
        "AI-аудитор / Team Lead",
        "AI-аудитор / Team Lead (Data & AI)",
        "AI Workflow Engineer",
        "AI automation Lead",
        "Руководитель проекта: ERP + ИИ-агенты",
        "MLOps Lead",
    ):
        assert is_disqualified_match(junk_title, "tier_1", ai_text, exec_cfg, is_ru_or_cis=True) is True, junk_title
        assert is_disqualified_match(junk_title, "tier_1", ai_text, exec_cfg, is_ru_or_cis=False) is True, junk_title

    # Руководящие роли (в т.ч. найденные вручную в LinkedIn) остаются
    for good_title in (
        "AI Lead / Руководитель направления ИИ",
        "Head of AI Hub",
        "Руководитель платформы ИИ",
        "Директор по ИИ-трансформации бизнеса",
        "AI Implementation Lead / Chief Product Officer (CPO)",
        "AI Lead",
    ):
        assert is_disqualified_match(good_title, "tier_1", ai_text, exec_cfg, is_ru_or_cis=True) is False, good_title


def test_llm_other_tier_never_becomes_a_match_even_with_high_fit() -> None:
    class OtherTierRunner(FakeAgyRunner):
        def invoke_structured(self, prompt: str, schema: dict[str, Any], model: str) -> dict[str, Any]:
            if "decisions" in schema["properties"]:
                return {
                    "decisions": [
                        {
                            "original_urn": "urn:li:activity:9",
                            "is_real_opportunity": True,
                            "role_tier": "other",
                            "role_focus": "product_strategy",
                            "requires_tech_degree": False,
                            "caveat_note": "",
                            "fit_score": 90,
                            "company": "Retail",
                            "role_title": "Директор по росту",
                            "location_mode": "onsite",
                            "geo_region": "cis",
                            "location_label": "Москва",
                            "is_cis_author": True,
                            "author_type": "agency_recruiter",
                        }
                    ]
                }
            return {"pitches": []}

    now = 1_760_000_000.0
    matches, rejected = process_pending_batch(
        posts=[{"original_urn": "urn:li:activity:9", "author_name": "JOBS.DIGEST", "author_headline": "",
                "text": "Вакансия: Директор по росту в ритейл", "language": "ru", "created_at": now - 3600}],
        resumes={"ru": "RU", "en": "EN"},
        scoring_cfg={"min_fit_score_ru": 55, "max_age_hours_ru": 840.0, "freshness_half_life_hours": 60.0},
        runner=OtherTierRunner(),
        now_sec=now,
    )
    assert matches == []
    assert rejected == ["urn:li:activity:9"]


def test_agy_runner_falls_back_to_fast_model_on_timeout() -> None:
    import subprocess

    runner = AgyRunner(
        {
            "binary_path": "agy",
            "triage_model": "gemini-4-carbon-low",
            "pitch_model": "gemini-4-carbon-low",
            "fallback_model": "gemini-4-hydrogen-low",
            "disable_overage_credits": True,
            "timeout_seconds": 30,
        }
    )
    fake_stdout = json.dumps({"status": "SUCCESS", "structured_output": {"decisions": []}})

    with patch("subprocess.run") as mock_run:
        ok_proc = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout=fake_stdout, stderr="")
        mock_run.side_effect = [subprocess.TimeoutExpired(cmd="agy", timeout=30), ok_proc]

        out = runner.invoke_structured(
            "test prompt",
            {"type": "object", "properties": {"decisions": {}}},
            "gemini-4-carbon-low",
        )
        assert out == {"decisions": []}
        assert mock_run.call_count == 2
        first_cmd = mock_run.call_args_list[0][0][0]
        second_cmd = mock_run.call_args_list[1][0][0]
        assert first_cmd[first_cmd.index("--model") + 1] == "gemini-4-carbon-low"
        assert second_cmd[second_cmd.index("--model") + 1] == "gemini-4-hydrogen-low"
