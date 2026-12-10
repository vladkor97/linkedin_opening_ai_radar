#!/bin/zsh
# Установка LinkedIn Job Radar: проверка зависимостей, агент первичной настройки профиля и запуск демона через launchd
set -euo pipefail

PROJECT_DIR="${0:A:h:h}"
PYTHON_BIN="$(command -v python3 || true)"
PLIST_LABEL="com.linkedin-radar.daemon"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"
LOG_DIR="${PROJECT_DIR}/data"

if [[ -z "$PYTHON_BIN" ]]; then
  echo "Нужен python3 (3.9+): установи Xcode Command Line Tools (xcode-select --install) или python через Homebrew." >&2
  exit 1
fi

# CLI Google Antigravity нужен для LLM-триажа вакансий и агента настройки профиля
if ! command -v agy >/dev/null 2>&1 && [[ ! -x "$HOME/.gemini/bin/agy" ]]; then
  echo "⚠️  Не найден CLI Google Antigravity (agy): без него радар не сможет разбирать посты и настраивать профиль." >&2
  echo "    Установи Antigravity, залогинься и запусти скрипт снова (подробности — в README и AGENTS.md)." >&2
fi

mkdir -p "$LOG_DIR" "$HOME/Library/LaunchAgents"

# Создаём рабочие файлы из шаблонов (если первый запуск), иконки расширения и локальный токен
PYTHONPATH="$PROJECT_DIR" "$PYTHON_BIN" "${PROJECT_DIR}/scripts/generate_icons.py"
PYTHONPATH="$PROJECT_DIR" "$PYTHON_BIN" -m radar.cli sync-token

# Первый запуск: агент читает резюме и настраивает роли, фильтры и поисковые запросы под пользователя.
# Уже настроенный профиль не трогается (init сам выходит, если profile.onboarded = true).
if [[ -t 0 ]]; then
  (cd "$PROJECT_DIR" && PYTHONPATH="$PROJECT_DIR" "$PYTHON_BIN" -m radar.cli init) || \
    echo "Настройку профиля можно пройти позже: python3 -m radar.cli init"
fi

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>-m</string>
    <string>radar.cli</string>
    <string>serve</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${PROJECT_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONPATH</key>
    <string>${PROJECT_DIR}</string>
    <key>PATH</key>
    <string>${HOME}/.gemini/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/daemon.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/daemon.err.log</string>
</dict>
</plist>
EOF

UID_NUM="$(id -u)"
launchctl bootout "gui/${UID_NUM}/${PLIST_LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "$PLIST_PATH"

sleep 1.5
curl --noproxy '*' -fsS "http://127.0.0.1:18765/api/health" >/dev/null
echo "✅ Демон ${PLIST_LABEL} активен: http://127.0.0.1:18765"
echo "Дальше: chrome://extensions → Developer mode → Load unpacked → папка ${PROJECT_DIR}/extension"
