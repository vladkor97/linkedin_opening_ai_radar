"""Точка входа CLI: демон, ручной анализ, синхронизация токена и агент первичной настройки профиля."""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from pathlib import Path

from radar.agy_client import AgyRunner
from radar.calibration import (
    CALIBRATION_SCHEMA,
    apply_calibration_patch,
    build_calibration_report,
    run_calibration_agent,
    save_calibrated_config,
)
from radar.config import DATA_DIR, PROJECT_ROOT, ensure_auth_token, load_config, load_resumes, save_user_settings
from radar.onboarding import (
    ONBOARDING_SCHEMA,
    apply_profile_to_config,
    extract_resume_text,
    is_onboarded,
    normalize_cli_path,
    normalize_profile,
    run_onboarding_agent,
    summarize_profile,
    write_onboarding,
)

DAEMON_LABEL = "com.linkedin-radar.daemon"


def _ask(prompt: str, default: str = "") -> str:
    try:
        val = input(prompt).strip()
    except EOFError:
        return default
    return val or default


def _restart_daemon_if_installed() -> None:
    """Перезапускает launchd-демон, чтобы он подхватил новый профиль (если сервис установлен)."""
    plist = Path.home() / "Library" / "LaunchAgents" / f"{DAEMON_LABEL}.plist"
    if not plist.exists():
        return
    uid = subprocess.run(["id", "-u"], capture_output=True, text=True, check=False).stdout.strip()
    subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{DAEMON_LABEL}"], check=False)
    print("Демон перезапущен с новым профилем: http://127.0.0.1:18765")


def run_init(args: argparse.Namespace) -> int:
    """Интерактивный (или неинтерактивный) онбординг: резюме + пожелания -> профиль поиска."""
    interactive = sys.stdin.isatty() and not args.yes
    cfg = load_config()

    if is_onboarded(cfg) and not args.force:
        if not interactive:
            print("Профиль уже настроен. Для перенастройки добавь --force (текущий конфиг уйдёт в бэкап).")
            return 0
        if _ask("Профиль уже настроен. Перенастроить с нуля? [y/N] ").lower() not in {"y", "yes", "д", "да"}:
            print("Оставляю текущие настройки без изменений.")
            return 0
        args.force = True

    if args.from_json:
        # Путь для внешних кодинговых агентов: профиль собран ими самими по схеме `profile-schema`
        raw = json.loads(Path(args.from_json).expanduser().read_text(encoding="utf-8"))
    else:
        resume_paths = [normalize_cli_path(p) for p in (args.resume or [])]
        if not resume_paths and interactive:
            print("👋 Настроим радар под тебя. Агент прочитает резюме и соберёт роли, фильтры и запросы LinkedIn.")
            raw_paths = _ask("Перетащи сюда файл(ы) резюме (.pdf / .docx / .md), несколько — через запятую: ")
            resume_paths = [normalize_cli_path(p) for p in raw_paths.split(",") if p.strip()]
        if not resume_paths:
            print("Нужно резюме: --resume path/to/cv.pdf (можно несколько раз)", file=sys.stderr)
            return 2

        resume_text = "\n\n---\n\n".join(extract_resume_text(p) for p in resume_paths)
        wishes = args.wishes or ""
        if not wishes and interactive:
            wishes = _ask(
                "Кого ищешь? Роли, грейд, домен, ремоут/страны, RU или EN рынок, что точно не показывать "
                "(Enter — агент решит по резюме):\n> "
            )

        runner = AgyRunner({**cfg["agy"], "timeout_seconds": max(240, int(cfg["agy"].get("timeout_seconds", 105)))})
        print("🧠 Агент анализирует резюме через Antigravity (до 3–4 минут)…")
        try:
            raw = run_onboarding_agent(resume_text, wishes, runner)
            questions = [q for q in raw.get("clarifying_questions") or [] if str(q).strip()]
            if questions and interactive:
                print("\nАгенту нужно уточнить пару моментов:")
                answers = []
                for q in questions[:3]:
                    reply = _ask(f"• {q}\n> ", "(без ответа)")
                    answers.append(f"Вопрос: {q}\nОтвет: {reply}")
                print("🧠 Пересобираю профиль с учётом ответов…")
                raw = run_onboarding_agent(resume_text, wishes, runner, answers="\n".join(answers))
        except FileNotFoundError:
            print(
                "Не найден CLI Google Antigravity (agy): он нужен и для настройки, и для работы радара. "
                "Установи Antigravity и залогинься (см. README). Профиль можно собрать и без agy через "
                "`init --from-json` по инструкции из AGENTS.md.",
                file=sys.stderr,
            )
            return 3

    profile = normalize_profile(raw)
    preview_cfg = apply_profile_to_config(profile, cfg)
    print("\n" + summarize_profile(profile, preview_cfg) + "\n")
    if interactive and _ask("Сохранить этот профиль? [Y/n] ").lower() in {"n", "no", "н", "нет"}:
        print("Ничего не сохранено. Запусти init ещё раз с более точными пожеланиями.")
        return 1

    written = write_onboarding(profile, PROJECT_ROOT, force=args.force)
    for kind, path in written.items():
        print(f"✓ {kind}: {path}")
    ensure_auth_token(sync_extension=True)
    _restart_daemon_if_installed()
    return 0


def _print_calibration_table(report: dict) -> None:
    print(
        f"\n=== Калибровка (итерация #{report['iteration']}) | "
        f"👍 подходит: {report['approved_count']} | 🚫 не то: {report['rejected_count']} ==="
    )
    for q in report.get("queries") or []:
        print(
            f" • [{q['id']}] скролл={q['cards_scanned']} ({q['runs_count']} прог.) "
            f"| мэтчи={q['matches_total']} | 👍{q['approved_fit']}/🚫{q['rejected_not_fit']} | {q['query']}"
        )


def run_calibrate(args: argparse.Namespace) -> int:
    """Итеративный цикл калибровки: разметка 10–15 вакансий пользователем + оптимизация запросов и правил."""
    from radar.storage import RadarStorage

    cfg = load_config()
    storage = RadarStorage(DATA_DIR / "radar.db", scoring_cfg=cfg.get("scoring", {}))
    interactive = sys.stdin.isatty() and not args.yes

    if args.arm_sweep:
        storage.set_calibration_sweep_armed(True)
        print("📡 Калибровочный обход включён. Нажми «🎯 Калибровочный обход» (или обычный обход) в иконке Chrome.")
        return 0

    for step_raw in args.record_step or []:
        storage.record_step_telemetry(json.loads(step_raw))

    for fb_item in args.feedback or []:
        if ":" not in fb_item:
            raise ValueError(f"Формат --feedback должен быть URN:fit или URN:not_fit, получено: {fb_item}")
        urn, verdict = fb_item.rsplit(":", 1)
        storage.record_user_feedback(urn.strip(), verdict.strip())

    report = build_calibration_report(storage, cfg)
    if args.report:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    _print_calibration_table(report)

    if interactive and not args.skip_review and report["review_queue"]:
        print("\nОтметь 10–15 найденных вакансий ([y] 👍 подходит / [n] 🚫 не моя роль / [s] пропустить / [q] к оптимизации):")
        for idx, item in enumerate(report["review_queue"][:14], 1):
            print(
                f"\n[{idx}/{min(14, len(report['review_queue']))}] {item['role_title']} — {item['company']} "
                f"({item['location_label']}, fit={item['fit_score']})\n"
                f"   Автор: {item['author_name']} | {item['post_url']}\n"
                f"   {item['snippet'][:190]}"
            )
            ans = _ask("   Твоя оценка [y/n/s/q]: ", "s").lower()
            if ans in {"q", "quit", "выход"}:
                break
            if ans in {"y", "yes", "д", "да", "+"}:
                storage.record_user_feedback(item["original_urn"], "fit")
            elif ans in {"n", "no", "н", "нет", "-"}:
                storage.record_user_feedback(item["original_urn"], "not_fit")
                save_user_settings({"append_negative_role": item["role_title"]}, project_root=PROJECT_ROOT)
                cfg = load_config()
        report = build_calibration_report(storage, cfg)

    notes = args.notes or ""
    if interactive and not notes and not args.from_json:
        notes = _ask("\nПожелания к этой итерации (Enter — без комментариев):\n> ")

    if args.from_json:
        raw_patch = json.loads(Path(args.from_json).expanduser().read_text(encoding="utf-8"))
    else:
        resumes = load_resumes(PROJECT_ROOT)
        runner = AgyRunner({**cfg["agy"], "timeout_seconds": max(180, int(cfg["agy"].get("timeout_seconds", 105)))})
        print("\n🧠 Агент-калибровщик анализирует статистику запросов и твою разметку через Antigravity…")
        raw_patch = run_calibration_agent(cfg, resumes, report, runner, user_notes=notes)

    new_cfg, summary = apply_calibration_patch(cfg, raw_patch)
    print(f"\nДиагноз агента (итерация #{summary['iteration']}):\n{summary['diagnosis_summary']}")
    if summary["added_queries"]:
        print("\n+ Новые запросы:")
        for q in summary["added_queries"]:
            print(f"   + {q}")
    if summary["removed_queries"]:
        print("\n- Убраны слабые/шумные запросы:")
        for q in summary["removed_queries"]:
            print(f"   - {q}")

    if interactive and _ask("\nПрименить эти изменения к профилю? [Y/n] ").lower() in {"n", "no", "н", "нет"}:
        print("Изменения отменены, разметка вакансий в базе сохранена.")
        return 1

    saved = save_calibrated_config(new_cfg, PROJECT_ROOT, storage=storage)
    print(
        f"✓ Конфиг обновлён ({summary['queries_total']} запросов), "
        f"скрыто отсечённых старых карточек: {saved['hidden_stale_or_rejected']}"
    )
    _restart_daemon_if_installed()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LinkedIn Job Radar")
    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser("serve", help="Запустить локальный HTTP-демон и фоновый обработчик")
    sub.add_parser("analyze", help="Разобрать очередь необработанных постов через agy прямо сейчас")
    sub.add_parser("sync-token", help="Сгенерировать локальный токен и обновить конфиг расширения")
    sub.add_parser("profile-schema", help="Вывести JSON-схему профиля (для кодинговых агентов)")
    sub.add_parser("calibration-schema", help="Вывести JSON-схему патча калибровки (для агентов с browser-use)")

    init_p = sub.add_parser("init", help="Агент первичной настройки: резюме + пожелания -> профиль поиска")
    init_p.add_argument("--resume", action="append", help="Путь к резюме (.pdf/.docx/.md/.txt), можно несколько раз")
    init_p.add_argument("--wishes", help="Пожелания к поиску свободным текстом")
    init_p.add_argument("--from-json", help="Готовый профиль по схеме profile-schema (без вызова agy)")
    init_p.add_argument("--yes", action="store_true", help="Без интерактивных вопросов и подтверждений")
    init_p.add_argument("--force", action="store_true", help="Перенастроить уже настроенный профиль (с бэкапом)")

    cal_p = sub.add_parser("calibrate", help="Итеративная калибровка запросов и фильтров по разметке вакансий")
    cal_p.add_argument("--arm-sweep", action="store_true", help="Включить глубокий калибровочный обход для Chrome")
    cal_p.add_argument("--report", action="store_true", help="Вывести JSON-отчёт конверсии запросов и очередь разметки")
    cal_p.add_argument("--record-step", action="append", help="Записать замер запроса в JSON (для browser-use агента)")
    cal_p.add_argument("--feedback", action="append", help="Записать оценку URN:fit или URN:not_fit")
    cal_p.add_argument("--notes", help="Пожелания к итерации калибровки")
    cal_p.add_argument("--from-json", help="Применить готовый патч калибровки по схеме calibration-schema")
    cal_p.add_argument("--skip-review", action="store_true", help="Пропустить пошаговую разметку в терминале")
    cal_p.add_argument("--yes", action="store_true", help="Применить без интерактивных вопросов")

    args = parser.parse_args(argv)
    cmd = args.command or "serve"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if cmd == "init":
        return run_init(args)

    if cmd == "calibrate":
        return run_calibrate(args)

    if cmd == "profile-schema":
        print(json.dumps(ONBOARDING_SCHEMA, ensure_ascii=False, indent=2))
        return 0

    if cmd == "calibration-schema":
        print(json.dumps(CALIBRATION_SCHEMA, ensure_ascii=False, indent=2))
        return 0

    if cmd == "sync-token":
        ensure_auth_token(sync_extension=True)
        print("Локальный токен синхронизирован с расширением Chrome.")
        return 0

    from radar.server import RadarDaemonContext, create_http_server
    from radar.storage import RadarStorage

    if cmd == "analyze":
        cfg = load_config()
        token = ensure_auth_token(sync_extension=True)
        storage = RadarStorage(DATA_DIR / "radar.db")
        ctx = RadarDaemonContext(
            cfg=cfg,
            storage=storage,
            auth_token=token,
            resumes=load_resumes(),
        )
        res = ctx.run_analysis_sync()
        print(f"Готово: найдено мэтчей={res['analyzed_matches']}, отклонено={res['rejected']}")
        return 0

    server, ctx = create_http_server()
    host, port = server.server_address
    logging.info("Демон запущен на http://%s:%s (автономная копия: %s)", host, port, ctx.digest_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Остановка демона...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
