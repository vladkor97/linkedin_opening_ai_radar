"""Тесты итеративной калибровки: метрики запросов, разметка 👍/🚫, мутация конфига, HTTP API и CLI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from radar import cli
from radar.calibration import (
    apply_calibration_patch,
    build_calibration_prompt,
    build_calibration_report,
    sanitize_calibrated_queries,
    save_calibrated_config,
)
from radar.config import EXAMPLE_CONFIG_PATH, build_sweep_plan, load_config
from radar.geo import count_boolean_operators
from radar.storage import RadarStorage

DIRECT_OPENER = build_opener(ProxyHandler({}))


def _urn(epoch_sec: float, seq: int) -> str:
    ms = int(epoch_sec * 1000)
    return f"urn:li:share:{(ms << 22) | seq}"


def test_calibration_sweep_plan_boosts_query_depth_and_skips_noisy_foryou_feed() -> None:
    cfg = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    regular_plan = build_sweep_plan(cfg, calibration_mode=False)
    cal_plan = build_sweep_plan(cfg, calibration_mode=True)

    assert any(s["id"] == "feed_top" for s in regular_plan)
    assert not any(s["id"] == "feed_top" for s in cal_plan)

    ru_cal = next(s for s in cal_plan if s["id"].startswith("ru_"))
    assert ru_cal["target_unseen"] == 35
    assert ru_cal["hard_cap_clean"] == 46


def test_query_yield_tracking_user_feedback_and_report_builder(tmp_path: Path) -> None:
    cfg = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    store = RadarStorage(tmp_path / "cal.db", scoring_cfg=cfg["scoring"])
    now = 1_760_000_000.0

    qid = cfg["sweep"]["search_queries"][1]["id"]
    u_good = _urn(now - 3600, 1)
    u_bad = _urn(now - 7200, 2)
    u_unlabeled = _urn(now - 10800, 3)

    store.record_step_telemetry(
        {
            "sourceId": f"{qid}_regular",
            "cleanCaptured": 22,
            "unseenTotal": 18,
            "signalHits": 5,
            "stopReason": "age_cutoff_reached",
        },
        now_sec=now,
    )
    store.ingest_batch(
        [
            {"urn": u_good, "source": "cis_search", "text": "Feed post\nAnna\nHR\n2h •\nFollow\nИщем Head of Product в AI-стартап!"},
            {"urn": u_bad, "source": "cis_search", "text": "Feed post\nBoris\nHR\n3h •\nFollow\nИщем Junior Project Manager в офис."},
            {"urn": u_unlabeled, "source": "cis_search", "text": "Feed post\nVera\nCEO\n4h •\nFollow\nВакансия: AI Product Manager (Remote)."},
        ],
        source_key=f"{qid}_regular",
        now_sec=now,
    )

    base_match = {
        "role_tier": "tier_1",
        "fit_score": 80,
        "priority_score": 82.0,
        "company": "ExampleAI",
        "location_mode": "remote",
        "author_type": "founder",
        "language": "ru",
        "is_cis_author": True,
        "match_reason": "Подходит",
        "connect_note_200": "Привет!",
        "full_dm": "Добрый день!",
    }
    store.save_match({**base_match, "original_urn": u_good, "role_title": "Head of Product"}, now_sec=now)
    store.save_match({**base_match, "original_urn": u_bad, "role_title": "Project Manager"}, now_sec=now)
    store.save_match({**base_match, "original_urn": u_unlabeled, "role_title": "AI Product Manager"}, now_sec=now)

    assert store.record_user_feedback(u_good, "fit") is True
    assert store.record_user_feedback(u_bad, "not_fit") is True
    # Отклонённая карточка сразу уходит в hidden
    assert {m["original_urn"] for m in store.list_matches("new")} == {u_good, u_unlabeled}

    rep = build_calibration_report(store, cfg)
    assert rep["approved_count"] == 1
    assert rep["rejected_count"] == 1
    assert [x["original_urn"] for x in rep["review_queue"]] == [u_unlabeled]

    q_row = next(r for r in rep["queries"] if r["id"] == qid)
    assert q_row["cards_scanned"] == 22
    assert q_row["posts_ingested"] == 3
    assert q_row["matches_total"] == 3
    assert q_row["approved_fit"] == 1
    assert q_row["rejected_not_fit"] == 1
    assert q_row["precision_pct"] == 50

    prompt = build_calibration_prompt(cfg, "Резюме кандидата", rep, user_notes="Без аутстаффа")
    assert "Без аутстаффа" in prompt
    assert "Head of Product" in prompt
    assert "Project Manager" in prompt


def test_sanitize_and_apply_calibration_patch_enforces_5_operator_limit_and_cleans_db(tmp_path: Path) -> None:
    base_cfg = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")

    store = RadarStorage(tmp_path / "clean.db", scoring_cfg=base_cfg["scoring"])
    now = 1_760_000_000.0
    u_keep = _urn(now - 1800, 10)
    u_drop = _urn(now - 1800, 11)
    store.ingest_batch(
        [
            {"urn": u_keep, "source": "cis_search", "text": "Feed post\nOlga\nCEO\n1h •\nFollow\nИщем Head of Product в B2B SaaS."},
            {"urn": u_drop, "source": "cis_search", "text": "Feed post\nPetr\nHR\n1h •\nFollow\nИщем Scrum Master в команду."},
        ],
        now_sec=now,
    )
    common = {
        "role_tier": "tier_1",
        "fit_score": 78,
        "priority_score": 80.0,
        "company": "SaaSCo",
        "location_mode": "remote",
        "author_type": "founder",
        "language": "ru",
        "is_cis_author": True,
        "match_reason": "Мэтч",
        "connect_note_200": "Привет!",
        "full_dm": "Добрый день!",
    }
    store.save_match({**common, "original_urn": u_keep, "role_title": "Head of Product"}, now_sec=now)
    store.save_match({**common, "original_urn": u_drop, "role_title": "Scrum Master"}, now_sec=now)

    raw_patch = {
        "diagnosis_summary": "Убрал шумный запрос и добавил Scrum Master в стоп-слова.",
        "converged": False,
        "updated_tier_1_titles": ["Head of Product", "Director of Product"],
        "updated_tier_2_titles": ["VP of Product"],
        "updated_excluded_keywords": ["Junior", "Scrum Master"],
        "updated_role_guidance": {
            "level_rule": "Только руководители продукта.",
            "accept_examples": ["Head of Product"],
            "reject_examples": ["Scrum Master", "Project Manager"],
            "tier_2_condition": "в продуктовых компаниях",
            "focus_primary": "управление продуктом",
            "focus_hybrid": "смежный фокус",
            "focus_off_profile": "проектное управление",
        },
        "updated_search_queries": [
            {
                "id": "ru_good_1",
                "tier": "tier_1",
                "default_period": "none",
                "sort_by": "date_posted",
                "query": '("ищем" OR "вакансия") AND ("Head of Product" OR "Director of Product")',
            },
            {
                "id": "ru_broken_too_many_ops",
                "tier": "tier_1",
                "default_period": "none",
                "sort_by": "date_posted",
                "query": '"A" OR "B" OR "C" OR "D" OR "E" OR "F" OR "G"',
            },
        ],
        "recommended_max_age_hours_ru": 720.0,
        "recommended_min_fit_score_ru": 58,
        "recommended_min_fit_score_en": 70,
    }

    sanitized = sanitize_calibrated_queries(raw_patch["updated_search_queries"], [])
    assert len(sanitized) == 1
    assert count_boolean_operators(sanitized[0]["query"]) <= 5

    new_cfg, summary = apply_calibration_patch(base_cfg, raw_patch)
    assert summary["iteration"] == 1
    assert summary["queries_total"] == 1
    assert "Scrum Master" in new_cfg["scoring"]["excluded_keywords"]

    saved = save_calibrated_config(new_cfg, tmp_path, storage=store, config_path=cfg_file)
    assert saved["hidden_stale_or_rejected"] == 1
    assert Path(saved["backup_path"]).exists()
    assert [m["original_urn"] for m in store.list_matches("new")] == [u_keep]


def test_http_calibration_endpoints_and_cli_calibrate_from_json(tmp_path: Path, monkeypatch) -> None:
    from tests.test_server_and_dashboard import live_daemon  # noqa: F401

    # Проверяем CLI calibrate --from-json в изолированной временной папке
    (tmp_path / "config.example.json").write_text(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "config.json").write_text(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    patch_file = tmp_path / "cal_patch.json"
    patch_file.write_text(
        json.dumps(
            {
                "diagnosis_summary": "Итерация браузерного агента применена.",
                "converged": True,
                "updated_tier_1_titles": ["Staff Backend Engineer"],
                "updated_tier_2_titles": [],
                "updated_excluded_keywords": ["Intern"],
                "updated_role_guidance": {
                    "level_rule": "Staff+ инженеры.",
                    "accept_examples": ["Staff Backend Engineer"],
                    "reject_examples": ["Junior Developer"],
                    "tier_2_condition": "нет",
                    "focus_primary": "бэкенд",
                    "focus_hybrid": "фуллстек",
                    "focus_off_profile": "фронтенд",
                },
                "updated_search_queries": [
                    {
                        "id": "en_staff_backend",
                        "tier": "tier_1",
                        "default_period": "past-week",
                        "sort_by": "date_posted",
                        "query": '"Staff Backend Engineer" AND "hiring"',
                    }
                ],
                "recommended_max_age_hours_ru": 840.0,
                "recommended_min_fit_score_ru": 55,
                "recommended_min_fit_score_en": 68,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(cli, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(cli, "DATA_DIR", data_dir)
    monkeypatch.setattr(cli, "load_config", lambda: load_config(tmp_path / "config.json"))
    monkeypatch.setattr(cli, "_restart_daemon_if_installed", lambda: None)

    args = argparse.Namespace(
        arm_sweep=False,
        report=False,
        record_step=['{"query_id":"en_staff_backend","cards_scanned":18,"signals_found":3,"stop_reason":"browser_use"}'],
        feedback=None,
        notes=None,
        from_json=str(patch_file),
        skip_review=True,
        yes=True,
    )
    assert cli.run_calibrate(args) == 0

    updated = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert updated["profile"]["calibration_iteration"] == 1
    assert updated["sweep"]["search_queries"][0]["id"] == "en_staff_backend"


def test_live_http_calibration_arm_feedback_and_run_flow(tmp_path: Path) -> None:
    from radar.server import RadarDaemonContext, create_request_handler
    from http.server import ThreadingHTTPServer
    import threading

    cfg = load_config(EXAMPLE_CONFIG_PATH)
    cfg["server"]["port"] = 0
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "profile").mkdir(parents=True, exist_ok=True)
    store = RadarStorage(tmp_path / "http_cal.db", scoring_cfg=cfg["scoring"])
    token = "test-cal-token-123"

    u1 = _urn(1_760_000_000.0, 42)
    store.ingest_batch(
        [{"urn": u1, "source": "cis_search", "text": "Feed post\nElena\nCEO\n1h •\nFollow\nИщем Head of Product в продукт."}],
        source_key="ru_ischem_vac_tier_1_1_regular",
        now_sec=1_760_000_100.0,
    )
    store.save_match(
        {
            "original_urn": u1,
            "role_tier": "tier_1",
            "fit_score": 85,
            "priority_score": 88.0,
            "company": "ProdCo",
            "role_title": "Head of Product",
            "location_mode": "remote",
            "author_type": "founder",
            "language": "ru",
            "is_cis_author": True,
            "match_reason": "Мэтч",
            "connect_note_200": "Привет!",
            "full_dm": "Добрый день!",
        },
        now_sec=1_760_000_100.0,
    )

    ctx = RadarDaemonContext(
        cfg=cfg,
        storage=store,
        auth_token=token,
        resumes={"ru": "# RU", "en": "# EN"},
        config_path=cfg_path,
        project_root=tmp_path,
        enable_notifications=False,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), create_request_handler(ctx))
    port = httpd.server_address[1]
    ctx.cfg["server"]["port"] = port
    base_url = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    try:
        headers = {"X-Radar-Token": token, "Content-Type": "application/json"}
        # 1. Включаем калибровочный обход и проверяем, что /api/sweep-plan отдаёт calibrationMode=True один раз
        arm_req = Request(f"{base_url}/api/calibration/arm", data=b'{"armed":true}', headers=headers, method="POST")
        with DIRECT_OPENER.open(arm_req) as r1:
            assert json.loads(r1.read().decode())["calibrationArmed"] is True

        with DIRECT_OPENER.open(Request(f"{base_url}/api/sweep-plan", headers=headers)) as r2:
            assert json.loads(r2.read().decode())["calibrationMode"] is True
        with DIRECT_OPENER.open(Request(f"{base_url}/api/sweep-plan", headers=headers)) as r3:
            assert json.loads(r3.read().decode())["calibrationMode"] is False

        # 2. Отмечаем карточку как 👍 Подходит (verdict='fit') и применяем патч калибровки
        fb_req = Request(
            f"{base_url}/api/leads/feedback",
            data=json.dumps({"original_urn": u1, "verdict": "fit"}).encode(),
            headers=headers,
            method="POST",
        )
        with DIRECT_OPENER.open(fb_req) as r4:
            assert json.loads(r4.read().decode())["verdict"] == "fit"

        run_req = Request(
            f"{base_url}/api/calibration/run",
            data=json.dumps(
                {
                    "patch": {
                        "diagnosis_summary": "Калибровка через HTTP прошла.",
                        "converged": False,
                        "updated_tier_1_titles": ["Head of Product"],
                        "updated_tier_2_titles": [],
                        "updated_excluded_keywords": ["Junior"],
                        "updated_role_guidance": {
                            "level_rule": "Head+",
                            "accept_examples": ["Head of Product"],
                            "reject_examples": ["Junior PM"],
                            "tier_2_condition": "нет",
                            "focus_primary": "продукт",
                            "focus_hybrid": "смежное",
                            "focus_off_profile": "не то",
                        },
                        "updated_search_queries": [
                            {
                                "id": "ru_hop",
                                "tier": "tier_1",
                                "default_period": "none",
                                "sort_by": "date_posted",
                                "query": '("ищем" OR "вакансия") AND "Head of Product"',
                            }
                        ],
                        "recommended_max_age_hours_ru": 840.0,
                        "recommended_min_fit_score_ru": 55,
                        "recommended_min_fit_score_en": 68,
                    }
                }
            ).encode(),
            headers=headers,
            method="POST",
        )
        with DIRECT_OPENER.open(run_req) as r5:
            res = json.loads(r5.read().decode())
            assert res["summary"]["iteration"] == 1
            assert res["report"]["approved_count"] == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
