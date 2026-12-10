#!/bin/zsh
# Остановка и удаление фонового сервиса LinkedIn Job Radar из macOS launchd
set -euo pipefail

UID_NUM="$(id -u)"
LABEL="com.linkedin-radar.daemon"
launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/${LABEL}.plist"

echo "Фоновый сервис LinkedIn Job Radar остановлен и удалён из автозагрузки."
