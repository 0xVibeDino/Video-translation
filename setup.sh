#!/bin/zsh
# Первичная установка: ffmpeg + Python-окружение с голосовым модулем
set -e
DIR="${0:A:h}"

if ! command -v ffmpeg >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    echo "Устанавливаю ffmpeg…"
    brew install ffmpeg
  else
    echo "Нужен ffmpeg. Установите Homebrew (https://brew.sh), затем выполните: brew install ffmpeg"
    exit 1
  fi
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Нужен Python 3. Выполните: xcode-select --install  (или brew install python)"
  exit 1
fi

echo "Создаю окружение Python…"
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q --disable-pip-version-check -r "$DIR/requirements.txt"
echo "✔ Установка завершена"
