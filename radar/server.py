"""Локальный HTTP-демон (127.0.0.1:18765), API настроек профиля и фоновый анализатор вакансий."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import threading
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from radar.agy_client import AgyRunner, process_pending_batch
from radar.calibration import (
    apply_calibration_patch,
    build_calibration_report,
    run_calibration_agent,
    save_calibrated_config,
)
from radar.config import (
    DATA_DIR,
    build_sweep_plan,
    ensure_auth_token,
    load_config,
    load_resumes,
    save_user_settings,
)
from radar.dashboard import enrich_matches_for_view, render_dashboard_html, write_static_digest
from radar.notifier import send_macos_notification
from radar.storage import RadarStorage

logger = logging.getLogger("radar.server")

SESSION_COOKIE_NAME = "radar_ui_session"
EXPECTED_EXTENSION_VERSION = "1.6.0"


class RadarDaemonContext:
    """Общее состояние локального сервера, БД, настроек профиля и фонового анализатора agy."""

    def __init__(
        self,
        cfg: dict[str, Any],
        storage: RadarStorage,
        auth_token: str,
        resumes: dict[str, str],
        config_path: Path | None = None,
        project_root: Path | None = None,
        runner: AgyRunner | None = None,
        digest_path: Path | None = None,
        enable_notifications: bool = True,
    ) -> None:
        self.cfg = cfg
        self.config_path = config_path
        self.project_root = project_root
        self.storage = storage
        self.auth_token = auth_token
        self.ui_cookie_value = hmac.new(
            auth_token.encode("utf-8"),
            b"radar-ui-cookie-v1",
            hashlib.sha256,
        ).hexdigest()
        self.resumes = resumes
        self.runner = runner or AgyRunner(cfg["agy"])
        self.digest_path = digest_path or (DATA_DIR / "digest.html")
        self.enable_notifications = enable_notifications
        self._analysis_lock = threading.Lock()
        self._telemetry_lock = threading.Lock()
        self.runtime_status: dict[str, Any] = {
            "expected_extension_version": EXPECTED_EXTENSION_VERSION,
            "seen_extension_version": None,
            "sweep_running": False,
            "step_index": 0,
            "total_steps": 0,
            "step_id": None,
            "sweep_unseen_collected": 0,
            "sweep_signals_collected": 0,
            "last_sweep_reason": None,
            "analysis_running": False,
            "analysis_stage": None,
            "last_analysis_matches": 0,
            "last_analysis_rejected": 0,
            "last_analysis_error": None,
        }

    @property
    def profile_title(self) -> str:
        return str(self.cfg.get("profile", {}).get("title") or "LinkedIn Job Radar")

    @property
    def all_role_titles(self) -> list[str]:
        sc = self.cfg.get("scoring", {})
        return [*sc.get("tier_1_titles", []), *sc.get("tier_2_titles", [])]

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Обновляет конфигурацию и резюме на диске и в памяти без перезапуска демона."""
        self.cfg = save_user_settings(
            payload=payload,
            config_path=self.config_path,
            project_root=self.project_root,
        )
        self.resumes = load_resumes(self.project_root)
        self.export_digest_snapshot()
        return self.get_settings_payload()

    def get_settings_payload(self) -> dict[str, Any]:
        """Формирует текущие настройки профиля и тексты резюме для модального окна UI."""
        sc = self.cfg.get("scoring", {})
        prof = self.cfg.get("profile", {})
        return {
            "title": self.profile_title,
            "prefer_cis_authors": bool(prof.get("prefer_cis_authors", True)),
            "cis_author_bonus": float(sc.get("cis_author_bonus", 5.0)),
            "min_fit_score": int(sc.get("min_fit_score", 62)),
            "tier_1_titles": sc.get("tier_1_titles", []),
            "tier_2_titles": sc.get("tier_2_titles", []),
            "excluded_keywords": sc.get("excluded_keywords", []),
            "search_queries": self.cfg.get("sweep", {}).get("search_queries", []),
            "resume_ru": self.resumes.get("ru", ""),
            "resume_en": self.resumes.get("en", ""),
        }

    def update_telemetry(self, patch_data: dict[str, Any]) -> None:
        with self._telemetry_lock:
            self.runtime_status.update(patch_data)

    def get_combined_stats(self) -> dict[str, Any]:
        base = self.storage.get_stats()
        prof = self.cfg.get("profile", {})
        labels = prof.get("focus_labels") or {}
        # Подписи бейджей фокуса и флаг онбординга берутся из профиля пользователя, а не из кода
        profile_ui = {
            "onboarded": bool(prof.get("onboarded", False)),
            "calibration_iteration": int(prof.get("calibration_iteration", 0)),
            "focus_labels": {
                "primary": str(labels.get("primary") or "🎯 Точно в профиль"),
                "hybrid": str(labels.get("hybrid") or "🔧 Частично в профиль"),
                "off_profile": str(labels.get("off_profile") or "⚙️ Узкая специализация"),
            },
        }
        with self._telemetry_lock:
            return {**base, "runtime": dict(self.runtime_status), "profile_ui": profile_ui}

    def export_digest_snapshot(self) -> None:
        matches = self.storage.list_matches()
        stats = self.get_combined_stats()
        write_static_digest(
            self.digest_path,
            matches=matches,
            stats=stats,
            profile_title=self.profile_title,
        )

    def run_calibration_iteration(
        self,
        user_notes: str = "",
        raw_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Проводит одну итерацию калибровки запросов и фильтров (через agy или готовый патч) и применяет её."""
        report_before = build_calibration_report(self.storage, self.cfg)
        cal_runner = AgyRunner(
            {
                **self.cfg["agy"],
                "timeout_seconds": max(180, int(self.cfg["agy"].get("timeout_seconds", 105))),
            }
        )
        patch_obj = (
            raw_patch
            if isinstance(raw_patch, dict)
            else run_calibration_agent(
                cfg=self.cfg,
                resumes=self.resumes,
                report=report_before,
                runner=cal_runner,
                user_notes=user_notes,
            )
        )
        updated_cfg, summary = apply_calibration_patch(self.cfg, patch_obj)
        saved_meta = save_calibrated_config(
            new_cfg=updated_cfg,
            project_root=self.project_root,
            storage=self.storage,
            config_path=self.config_path,
        )
        self.cfg = load_config(self.config_path)
        self.export_digest_snapshot()
        return {
            "summary": summary,
            "saved": saved_meta,
            "report": build_calibration_report(self.storage, self.cfg),
        }

    def trigger_background_analysis(self) -> bool:
        if self._analysis_lock.locked():
            return False

        thread = threading.Thread(target=self.run_analysis_sync, daemon=True)
        thread.start()
        return True

    def run_analysis_sync(self) -> dict[str, int]:
        if not self._analysis_lock.acquire(blocking=False):
            return {"analyzed_matches": 0, "rejected": 0}

        total_matches = 0
        total_rejected = 0
        hot_titles: list[str] = []
        batch_size = int(self.cfg["agy"].get("triage_batch_size", 15))
        notify_threshold = float(self.cfg["scoring"].get("notify_priority_threshold", 78.0))
        prefer_cis = bool(self.cfg.get("profile", {}).get("prefer_cis_authors", True))

        try:
            self.update_telemetry(
                {
                    "analysis_running": True,
                    "analysis_stage": "Подготовка очереди кандидатов для Gemini 4…",
                    "last_analysis_error": None,
                }
            )
            batch_num = 0
            while True:
                pending = self.storage.fetch_pending_posts(limit=batch_size)
                if not pending:
                    break

                batch_num += 1
                self.update_telemetry(
                    {
                        "analysis_running": True,
                        "analysis_stage": f"Батч #{batch_num}: анализ {len(pending)} постов через Antigravity (Gemini 4)…",
                    }
                )

                try:
                    matches, rejected_urns = process_pending_batch(
                        posts=pending,
                        resumes=self.resumes,
                        scoring_cfg=self.cfg["scoring"],
                        runner=self.runner,
                        prefer_cis_authors=prefer_cis,
                    )
                except Exception as exc:
                    logger.exception("Ошибка вызова agy при обработке батча: %s", exc)
                    self.update_telemetry({"last_analysis_error": str(exc)[:280]})
                    self.storage.update_posts_analysis_status(
                        [p["original_urn"] for p in pending],
                        status="failed",
                    )
                    break

                if rejected_urns:
                    self.storage.update_posts_analysis_status(rejected_urns, status="rejected")
                    total_rejected += len(rejected_urns)

                for match in matches:
                    is_hot = float(match["priority_score"]) >= notify_threshold
                    match["notified"] = 1 if is_hot else 0
                    self.storage.save_match(match)
                    total_matches += 1
                    if is_hot:
                        hot_titles.append(f"{match['role_title']} ({match['company']})")

            self.update_telemetry(
                {
                    "analysis_running": False,
                    "analysis_stage": None,
                    "last_analysis_matches": total_matches,
                    "last_analysis_rejected": total_rejected,
                }
            )
            self.export_digest_snapshot()

            if self.enable_notifications and hot_titles:
                host = self.cfg["server"]["host"]
                port = self.cfg["server"]["port"]
                send_macos_notification(
                    title=f"LinkedIn Radar: +{len(hot_titles)} топ-вакансий",
                    subtitle=hot_titles[0][:60],
                    message=f"Открой http://{host}:{port} для готового отклика",
                )
        finally:
            self.update_telemetry({"analysis_running": False, "analysis_stage": None})
            self._analysis_lock.release()

        return {"analyzed_matches": total_matches, "rejected": total_rejected}


def create_request_handler(ctx: RadarDaemonContext) -> type[BaseHTTPRequestHandler]:
    """Фабрика HTTP-обработчика с защитой Origin / X-Radar-Token и CSP."""

    expected_host_origin = f"http://{ctx.cfg['server']['host']}:{ctx.cfg['server']['port']}"

    class RadarRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.info("%s - %s", self.address_string(), fmt % args)

        def _is_extension_origin(self) -> bool:
            origin = self.headers.get("Origin") or ""
            return origin.startswith("chrome-extension://")

        def _has_valid_token(self) -> bool:
            supplied = self.headers.get("X-Radar-Token") or ""
            return bool(supplied) and hmac.compare_digest(supplied, ctx.auth_token)

        def _has_valid_ui_session(self) -> bool:
            raw_cookie = self.headers.get("Cookie") or ""
            if not raw_cookie:
                return False
            jar = SimpleCookie()
            jar.load(raw_cookie)
            morsel = jar.get(SESSION_COOKIE_NAME)
            if not morsel:
                return False
            sec_site = self.headers.get("Sec-Fetch-Site") or ""
            if sec_site and sec_site not in {"same-origin", "none"}:
                return False
            origin = self.headers.get("Origin")
            if origin and origin != expected_host_origin:
                return False
            return hmac.compare_digest(morsel.value, ctx.ui_cookie_value)

        def _authorize_api(self) -> bool:
            return self._has_valid_token() or self._has_valid_ui_session()

        def _send_common_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Referrer-Policy", "no-referrer")
            if self._is_extension_origin() and self._has_valid_token():
                self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
                self.send_header("Vary", "Origin")

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_common_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 10 * 1024 * 1024:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_OPTIONS(self) -> None:
            origin = self.headers.get("Origin") or ""
            if origin.startswith("chrome-extension://"):
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Radar-Token")
                self.send_header("Vary", "Origin")
                self.end_headers()
                return
            self.send_response(HTTPStatus.FORBIDDEN)
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path

            if route == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "service": "linkedin-radar"})
                return

            if route == "/":
                sec_site = self.headers.get("Sec-Fetch-Site") or ""
                if sec_site == "cross-site" and self.headers.get("Sec-Fetch-Mode") != "navigate":
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Запрещён кросс-сайтовый запрос"})
                    return

                nonce = secrets.token_urlsafe(16)
                matches = ctx.storage.list_matches()
                stats = ctx.get_combined_stats()
                html, _ = render_dashboard_html(
                    matches=matches,
                    stats=stats,
                    profile_title=ctx.profile_title,
                    live_server=True,
                    csp_nonce=nonce,
                )
                encoded = html.encode("utf-8")

                csp = (
                    f"default-src 'self'; "
                    f"script-src 'nonce-{nonce}' 'strict-dynamic'; "
                    f"style-src 'unsafe-inline'; "
                    f"object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
                )
                self.send_response(HTTPStatus.OK)
                self._send_common_security_headers()
                self.send_header("Content-Security-Policy", csp)
                self.send_header(
                    "Set-Cookie",
                    f"{SESSION_COOKIE_NAME}={ctx.ui_cookie_value}; HttpOnly; SameSite=Strict; Path=/",
                )
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
                return

            if not self._authorize_api():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Доступ запрещён"})
                return

            if route == "/api/leads":
                matches = enrich_matches_for_view(ctx.storage.list_matches())
                stats = ctx.get_combined_stats()
                self._send_json(
                    HTTPStatus.OK,
                    {"matches": matches, "stats": stats, "profileTitle": ctx.profile_title},
                )
                return

            if route == "/api/settings":
                if not self._has_valid_ui_session():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Настройки доступны только из локального UI"})
                    return
                self._send_json(HTTPStatus.OK, ctx.get_settings_payload())
                return

            if route == "/api/calibration":
                self._send_json(HTTPStatus.OK, build_calibration_report(ctx.storage, ctx.cfg))
                return

            if route == "/api/sweep-plan":
                in_cooldown, remaining = ctx.storage.is_in_cooldown()
                if in_cooldown:
                    self._send_json(
                        HTTPStatus.OK,
                        {"inCooldown": True, "cooldownRemainingSec": round(remaining), "plan": []},
                    )
                    return

                query_params = parse_qs(parsed.query)
                explicit_cal = (query_params.get("mode") or [""])[0] == "calibration"
                armed_cal = ctx.storage.consume_calibration_sweep_armed()
                cal_mode = explicit_cal or armed_cal

                weekly = False if cal_mode else ctx.storage.should_run_weekly_backfill()
                plan = build_sweep_plan(ctx.cfg, include_weekly_backfill=weekly, calibration_mode=cal_mode)
                for step in plan:
                    ctx.storage.reset_source_streak(step["id"])
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "inCooldown": False,
                        "weeklyBackfill": weekly,
                        "calibrationMode": cal_mode,
                        "expectedExtensionVersion": EXPECTED_EXTENSION_VERSION,
                        "plan": plan,
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Маршрут не найден"})

        def do_POST(self) -> None:
            if not self._authorize_api():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Доступ запрещён"})
                return

            parsed = urlparse(self.path)
            route = parsed.path

            try:
                body = self._read_json_body()
            except Exception:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный JSON"})
                return

            if route == "/api/settings":
                if not self._has_valid_ui_session():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Изменение настроек разрешено только из UI"})
                    return
                updated = ctx.update_settings(body)
                self._send_json(HTTPStatus.OK, updated)
                return

            if route == "/api/ingest":
                items = body.get("items") or []
                source_key = str(body.get("sourceId") or "default")
                scoring_cfg = ctx.cfg["scoring"]
                max_age_en = float(scoring_cfg.get("max_age_hours_en", scoring_cfg.get("max_age_hours", 168.0)))
                max_age_ru = float(scoring_cfg.get("max_age_hours_ru", scoring_cfg.get("max_age_hours", 840.0)))
                stats = ctx.storage.ingest_batch(
                    items=items,
                    max_age_hours=max_age_en,
                    max_age_hours_ru=max_age_ru,
                    source_key=source_key,
                    role_titles=ctx.all_role_titles,
                )
                self._send_json(HTTPStatus.OK, stats)
                return

            if route == "/api/rate-limit":
                hours = float(ctx.cfg["schedule"].get("rate_limit_cooldown_hours", 6.0))
                until = ctx.storage.trigger_cooldown(hours=hours)
                logger.warning("Активирован защитный cooldown до %s из-за сигнала рейт-лимита", until)
                self._send_json(HTTPStatus.OK, {"cooldownUntil": until})
                return

            if route == "/api/telemetry":
                step_res = body.get("lastStepResult")
                if isinstance(step_res, dict):
                    logger.info("Диагностика шага обхода: %s", json.dumps(step_res, ensure_ascii=False))
                    ctx.storage.record_step_telemetry(step_res)
                ctx.update_telemetry(
                    {
                        "seen_extension_version": body.get("extensionVersion") or "legacy",
                        "sweep_running": bool(body.get("sweepRunning", True)),
                        "step_index": int(body.get("stepIndex") or 0),
                        "total_steps": int(body.get("totalSteps") or 0),
                        "step_id": body.get("stepId"),
                        "sweep_unseen_collected": int(body.get("unseenCollected") or 0),
                        "sweep_signals_collected": int(body.get("signalsCollected") or 0),
                    }
                )
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if route == "/api/sweep-complete":
                unseen_collected = int(body.get("unseenCollected") or 0)
                reason = str(body.get("reason") or "completed")
                if body.get("weeklyBackfill") and unseen_collected > 0:
                    ctx.storage.mark_weekly_backfill_done()
                ctx.storage.record_last_sweep()
                ctx.update_telemetry(
                    {
                        "seen_extension_version": body.get("extensionVersion") or "legacy",
                        "sweep_running": False,
                        "step_id": None,
                        "last_sweep_reason": reason,
                        "sweep_unseen_collected": unseen_collected,
                        "sweep_signals_collected": int(body.get("signalsCollected") or 0),
                    }
                )
                logger.info(
                    "Обход завершён (причина=%s, новых постов=%d) -> запуск agy",
                    reason,
                    unseen_collected,
                )
                started = ctx.trigger_background_analysis()
                self._send_json(HTTPStatus.OK, {"ok": True, "analysisStarted": started})
                return

            if route == "/api/analyze":
                started = ctx.trigger_background_analysis()
                self._send_json(HTTPStatus.OK, {"ok": True, "analysisStarted": started})
                return

            if route == "/api/leads/status":
                urn = str(body.get("original_urn") or "").strip()
                status = str(body.get("status") or "").strip()
                try:
                    updated = ctx.storage.update_lead_status(urn, status)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                ctx.export_digest_snapshot()
                self._send_json(HTTPStatus.OK, {"updated": updated})
                return

            if route == "/api/leads/feedback":
                if not self._authorize_api():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Обучение недоступно"})
                    return
                urn = str(body.get("original_urn") or "").strip()
                verdict = str(body.get("verdict") or "not_fit").strip()
                neg_role = str(body.get("role_title") or "").strip()
                learn_role = bool(body.get("learn_role", True))
                if urn:
                    try:
                        ctx.storage.record_user_feedback(urn, verdict)
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return
                if verdict == "not_fit" and neg_role and learn_role:
                    ctx.update_settings({"append_negative_role": neg_role})
                else:
                    ctx.export_digest_snapshot()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "verdict": verdict, "learnedRole": neg_role if verdict == "not_fit" else ""},
                )
                return

            if route == "/api/calibration/arm":
                armed = bool(body.get("armed", True))
                ctx.storage.set_calibration_sweep_armed(armed)
                self._send_json(HTTPStatus.OK, {"ok": True, "calibrationArmed": armed})
                return

            if route == "/api/calibration/run":
                notes = str(body.get("notes") or "")
                raw_patch = body.get("patch") if isinstance(body.get("patch"), dict) else None
                try:
                    result = ctx.run_calibration_iteration(user_notes=notes, raw_patch=raw_patch)
                except Exception as exc:
                    logger.exception("Ошибка итерации калибровки: %s", exc)
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)[:320]})
                    return
                self._send_json(HTTPStatus.OK, result)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Маршрут не найден"})

    return RadarRequestHandler


def create_http_server(
    config_path: Path | None = None,
    db_path: Path | None = None,
    runner: AgyRunner | None = None,
    enable_notifications: bool = True,
) -> tuple[ThreadingHTTPServer, RadarDaemonContext]:
    """Создаёт готовый экземпляр локального HTTP-сервера и контекста."""
    cfg = load_config(config_path)
    token = ensure_auth_token(sync_extension=True, config_path=config_path)
    storage = RadarStorage(db_path or (DATA_DIR / "radar.db"), scoring_cfg=cfg.get("scoring", {}))
    resumes = load_resumes()

    ctx = RadarDaemonContext(
        cfg=cfg,
        storage=storage,
        auth_token=token,
        resumes=resumes,
        config_path=config_path,
        runner=runner,
        enable_notifications=enable_notifications,
    )
    ctx.export_digest_snapshot()

    host = cfg["server"]["host"]
    port = int(cfg["server"]["port"])
    server = ThreadingHTTPServer((host, port), create_request_handler(ctx))
    return server, ctx
