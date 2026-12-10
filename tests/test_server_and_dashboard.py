"""Интеграционные тесты HTTP-демона, защиты localhost API, генерации HTML без XSS и структуры MV3."""

from __future__ import annotations

import json
import struct
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

# Прямой opener без системного HTTP_PROXY для честных запросов к loopback 127.0.0.1
DIRECT_OPENER = build_opener(ProxyHandler({}))

from radar.config import EXAMPLE_CONFIG_PATH, PROJECT_ROOT, load_config, load_resumes
from radar.dashboard import render_dashboard_html
from radar.server import RadarDaemonContext, create_request_handler
from radar.storage import RadarStorage
from scripts.generate_icons import generate_all_icons


@pytest.fixture()
def live_daemon(tmp_path: Path):
    # Фикстура не зависит от личного config.json пользователя — берём публичный шаблон
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    cfg["server"]["port"] = 0
    test_cfg_path = tmp_path / "config.json"
    test_cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    (tmp_path / "profile").mkdir(parents=True, exist_ok=True)
    (tmp_path / "profile" / "resume_ru.md").write_text("# Тест RU", encoding="utf-8")
    (tmp_path / "profile" / "resume_en.md").write_text("# Test EN", encoding="utf-8")

    storage = RadarStorage(tmp_path / "test.db")
    token = "test-secret-token-12345"
    ctx = RadarDaemonContext(
        cfg=cfg,
        storage=storage,
        auth_token=token,
        resumes={"ru": "# Тест RU", "en": "# Test EN"},
        config_path=test_cfg_path,
        project_root=tmp_path,
        digest_path=tmp_path / "digest.html",
        enable_notifications=False,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), create_request_handler(ctx))
    port = httpd.server_address[1]
    ctx.cfg["server"]["port"] = port
    # Пересоздаём обработчик с фактическим портом для проверки Origin
    httpd.RequestHandlerClass = create_request_handler(ctx)

    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", token, ctx
    httpd.shutdown()
    httpd.server_close()


def test_unauthorized_cross_site_requests_are_blocked(live_daemon) -> None:
    base_url, _token, _ctx = live_daemon

    # Запрос к приватному списку лидов без токена и без HttpOnly cookie должен получать 403
    req = Request(f"{base_url}/api/leads", headers={"Origin": "https://evil.example"})
    with pytest.raises(HTTPError) as exc_info:
        DIRECT_OPENER.open(req)
    assert exc_info.value.code == 403

    # Запрос на инжект постов без токена должен получать 403
    post_req = Request(
        f"{base_url}/api/ingest",
        data=b'{"items":[]}',
        headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
        method="POST",
    )
    with pytest.raises(HTTPError) as post_exc:
        DIRECT_OPENER.open(post_req)
    assert post_exc.value.code == 403


def test_extension_token_and_ui_cookie_flows_work(live_daemon) -> None:
    base_url, token, ctx = live_daemon

    # Расширение с валидным X-Radar-Token получает план обхода (включая недельный срез в первый запуск)
    plan_req = Request(
        f"{base_url}/api/sweep-plan",
        headers={
            "X-Radar-Token": token,
            "Origin": "chrome-extension://abcdefghijklmnopabcdefghijklmnop",
        },
    )
    with DIRECT_OPENER.open(plan_req) as resp:
        assert resp.status == 200
        assert resp.headers.get("Access-Control-Allow-Origin") == "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
        plan_data = json.loads(resp.read().decode("utf-8"))
        assert plan_data["weeklyBackfill"] is True
        assert plan_data["calibrationMode"] is False
        assert plan_data["expectedExtensionVersion"] == "1.6.0"
        assert plan_data["plan"][0]["url"] == "https://www.linkedin.com/feed/network/"
        assert len(plan_data["plan"]) >= 2 + len(ctx.cfg["sweep"]["search_queries"])

    # Открытие главной страницы выдаёт HttpOnly cookie и строгий CSP с nonce без утечки токена в HTML
    with DIRECT_OPENER.open(f"{base_url}/") as dash_resp:
        html_body = dash_resp.read().decode("utf-8")
        set_cookie = dash_resp.headers.get("Set-Cookie") or ""
        csp = dash_resp.headers.get("Content-Security-Policy") or ""

        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "script-src 'nonce-" in csp
        assert token not in html_body

        cookie_pair = set_cookie.split(";", 1)[0]

    # С этой же HttpOnly cookie UI спокойно читает /api/leads без передачи секретов в JS
    ui_leads_req = Request(
        f"{base_url}/api/leads",
        headers={
            "Cookie": cookie_pair,
            "Origin": base_url,
            "Sec-Fetch-Site": "same-origin",
        },
    )
    with DIRECT_OPENER.open(ui_leads_req) as leads_resp:
        assert leads_resp.status == 200
        data = json.loads(leads_resp.read().decode("utf-8"))
        assert "matches" in data
        assert "runtime" in data["stats"]

    # Обновление универсальных настроек профиля через UI (/api/settings) пересобирает поисковые запросы
    settings_post = Request(
        f"{base_url}/api/settings",
        data=json.dumps(
            {
                "title": "Custom Design Radar",
                "tier_1_titles": ["Staff Product Designer", "Дизайнер продукта"],
                "tier_2_titles": ["Design Lead"],
                "excluded_keywords": ["Intern"],
                "prefer_cis_authors": True,
                "regenerate_queries_now": True,
                "resume_ru": "# Новое RU резюме",
                "resume_en": "# New EN Resume",
            }
        ).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Cookie": cookie_pair,
            "Origin": base_url,
            "Sec-Fetch-Site": "same-origin",
        },
        method="POST",
    )
    with DIRECT_OPENER.open(settings_post) as s_resp:
        assert s_resp.status == 200
        saved = json.loads(s_resp.read().decode("utf-8"))
        assert saved["title"] == "Custom Design Radar"
        assert any("Staff Product Designer" in q["query"] for q in saved["search_queries"])

    # Обучение кнопкой «Не моя роль» (/api/leads/feedback) добавляет роль в learned_negative_roles
    fb_post = Request(
        f"{base_url}/api/leads/feedback",
        data=json.dumps({"original_urn": "", "role_title": "Chief Marketing Officer"}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Cookie": cookie_pair,
            "Origin": base_url,
            "Sec-Fetch-Site": "same-origin",
        },
        method="POST",
    )
    with DIRECT_OPENER.open(fb_post) as fb_resp:
        assert fb_resp.status == 200
        assert "Chief Marketing Officer" in ctx.cfg["scoring"]["learned_negative_roles"]


def test_telemetry_and_empty_sweep_do_not_burn_weekly_backfill(live_daemon) -> None:
    base_url, token, ctx = live_daemon

    tel_req = Request(
        f"{base_url}/api/telemetry",
        data=json.dumps(
            {
                "sweepRunning": True,
                "stepIndex": 3,
                "totalSteps": 14,
                "stepId": "en_head_of_ai_caio_24h",
                "unseenCollected": 42,
                "signalsCollected": 9,
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Radar-Token": token},
        method="POST",
    )
    with DIRECT_OPENER.open(tel_req) as resp:
        assert resp.status == 200

    assert ctx.get_combined_stats()["runtime"]["sweep_running"] is True
    assert ctx.get_combined_stats()["runtime"]["sweep_unseen_collected"] == 42

    # Пустой обход (unseenCollected=0) НЕ должен помечать недельный бэкфилл выполненным
    done_req = Request(
        f"{base_url}/api/sweep-complete",
        data=json.dumps({"weeklyBackfill": True, "unseenCollected": 0, "reason": "completed"}).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Radar-Token": token},
        method="POST",
    )
    with DIRECT_OPENER.open(done_req) as resp:
        assert resp.status == 200

    assert ctx.storage.should_run_weekly_backfill() is True


def test_dashboard_escapes_script_breakout_payloads() -> None:
    malicious_match = {
        "original_urn": "urn:li:activity:999",
        "role_tier": "tier_1",
        "fit_score": 90,
        "priority_score": 92.0,
        "company": "</script><script>alert(1)</script>",
        "role_title": "Head of AI",
        "location_mode": "remote",
        "author_type": "founder",
        "language": "en",
        "match_reason": "Тест XSS",
        "connect_note_200": "Note",
        "full_dm": "DM",
        "lead_status": "new",
        "author_name": "<b>Mallory</b>",
        "author_headline": "CEO",
        "author_url": "https://www.linkedin.com/in/mallory",
        "post_url": "https://www.linkedin.com/feed/update/urn:li:activity:999/",
        "post_text": "</script><img src=x onerror=alert(1)>",
        "created_at": 1_760_000_000.0,
    }
    html, _ = render_dashboard_html([malicious_match], stats={}, live_server=False, now_sec=1_760_003_600.0)
    assert "</script><script>alert(1)" not in html
    assert "<img src=x" not in html
    assert 'id="age-select"' in html
    assert 'value="balanced_50_50"' in html
    assert '"age_hours": 1.0' in html


def test_manifest_v3_and_generated_icon_dimensions(tmp_path: Path) -> None:
    manifest_path = PROJECT_ROOT / "extension" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert manifest["version"] == "1.6.0"
    assert "action" in manifest

    icons_dir = tmp_path / "icons"
    generate_all_icons(icons_dir)

    for expected_size in (16, 48, 128):
        png_bytes = (icons_dir / f"icon-{expected_size}.png").read_bytes()
        assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = struct.unpack("!II", png_bytes[16:24])
        assert (width, height) == (expected_size, expected_size)
