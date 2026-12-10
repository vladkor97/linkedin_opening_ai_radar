"""Отправка безопасных нативных уведомлений macOS при появлении высокоприоритетных вакансий."""

from __future__ import annotations

import subprocess


def send_macos_notification(title: str, subtitle: str, message: str) -> bool:
    """
    Показывает системное уведомление macOS через osascript с передачей параметров через argv
    (исключает инъекции кавычек из текста вакансий).
    """
    applescript = (
        "on run argv\n"
        "  set notifTitle to item 1 of argv\n"
        "  set notifSubtitle to item 2 of argv\n"
        "  set notifBody to item 3 of argv\n"
        "  display notification notifBody with title notifTitle subtitle notifSubtitle sound name \"Glass\"\n"
        "end run"
    )
    try:
        proc = subprocess.run(
            ["osascript", "-e", applescript, title, subtitle, message],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False
