#!/bin/zsh
# Собирает чистый обезличенный архив проекта для публикации в Telegram-канале или на GitHub
set -euo pipefail

PROJECT_DIR="${0:A:h:h}"
DIST_DIR="${PROJECT_DIR}/dist"
STAGE_DIR="${DIST_DIR}/linkedin-job-radar"
ARCHIVE_PATH="${DIST_DIR}/linkedin-job-radar-public.zip"

rm -rf "$STAGE_DIR" "$ARCHIVE_PATH"
mkdir -p "$STAGE_DIR"

rsync -a \
  --exclude '.git/' \
  --exclude 'data/' \
  --exclude 'dist/' \
  --exclude '__pycache__/' \
  --exclude '.pytest_cache/' \
  --exclude '*.pyc' \
  --exclude '.DS_Store' \
  --exclude 'config.json' \
  --exclude 'profile/resume_ru.md' \
  --exclude 'profile/resume_en.md' \
  --exclude 'extension/config.generated.js' \
  "${PROJECT_DIR}/" "${STAGE_DIR}/"

# Кладём нейтральную заглушку конфига расширения, которая перезапишется при запуске install_macos_service.zsh у пользователя
cat > "${STAGE_DIR}/extension/config.generated.js" <<'EOF'
// Файл перезаписывается автоматически при запуске scripts/install_macos_service.zsh
export const RADAR_CONFIG = {
  "apiBase": "http://127.0.0.1:18765",
  "authToken": "RUN_INSTALL_SCRIPT_FIRST",
  "activeStartHour": 9,
  "activeEndHour": 23,
  "minIntervalMinutes": 130,
  "maxIntervalMinutes": 180
};
EOF

(cd "$DIST_DIR" && zip -rq "$ARCHIVE_PATH" "linkedin-job-radar")

# Жёсткая проверка на отсутствие приватных файлов в собранном архиве
if unzip -l "$ARCHIVE_PATH" | grep -E "radar\.db|\.auth_token|profile/resume_ru\.md|profile/resume_en\.md|linkedin-job-radar/config\.json" >/dev/null; then
  echo "ОШИБКА: в архив попали приватные файлы!" >&2
  rm -f "$ARCHIVE_PATH"
  exit 1
fi

echo "Публичный обезличенный релиз собран: ${ARCHIVE_PATH}"
