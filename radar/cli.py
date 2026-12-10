"""Точка входа CLI: демон, ручной анализ, синхронизация токена и агент первичной настройки профиля."""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from pathlib import Path

from radar.agy_client import AgyRunner
from radar.config import DATA_DIR, PROJECT_ROOT, ensure_auth_token, load_config, load_resumes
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LinkedIn Job Radar")
    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser("serve", help="Запустить локальный HTTP-демон и фоновый обработчик")
    sub.add_parser("analyze", help="Разобрать очередь необработанных постов через agy прямо сейчас")
    sub.add_parser("sync-token", help="Сгенерировать локальный токен и обновить конфиг расширения")
    sub.add_parser("profile-schema", help="Вывести JSON-схему профиля (для кодинговых агентов)")

    init_p = sub.add_parser("init", help="Агент первичной настройки: резюме + пожелания -> профиль поиска")
    init_p.add_argument("--resume", action="append", help="Путь к резюме (.pdf/.docx/.md/.txt), можно несколько раз")
    init_p.add_argument("--wishes", help="Пожелания к поиску свободным текстом")
    init_p.add_argument("--from-json", help="Готовый профиль по схеме profile-schema (без вызова agy)")
    init_p.add_argument("--yes", action="store_true", help="Без интерактивных вопросов и подтверждений")
    init_p.add_argument("--force", action="store_true", help="Перенастроить уже настроенный профиль (с бэкапом)")

    args = parser.parse_args(argv)
    cmd = args.command or "serve"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if cmd == "init":
        return run_init(args)

    if cmd == "profile-schema":
        print(json.dumps(ONBOARDING_SCHEMA, ensure_ascii=False, indent=2))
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
