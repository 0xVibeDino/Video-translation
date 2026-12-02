#!/bin/zsh
# Двойной клик: озвучивает самое свежее видео в этой папке
# самыми свежими субтитрами (.vtt). Готовое видео: <имя>_UA.mp4
DIR="${0:A:h}"
cd "$DIR" || exit 1

video=$(ls -t -- *.mp4(N) 2>/dev/null | grep -v '_UA\.mp4$' | head -1)
vtt=$(ls -t -- *.vtt(N) 2>/dev/null | head -1)

if [[ -z "$video" || -z "$vtt" ]]; then
  echo "Положите в папку видео (.mp4) и субтитры (.vtt) с Coursera."
  read -k1 "?Нажмите любую клавишу…"; exit 1
fi

if [[ ! -x "$DIR/.venv/bin/python" ]]; then
  "$DIR/setup.sh" || { read -k1 "?Нажмите любую клавишу…"; exit 1; }
fi

"$DIR/.venv/bin/python" "$DIR/dub.py" "$video" "$vtt" "$@"
status=$?
[[ $status -eq 0 ]] && open -R "${video:r}_UA.mp4"
read -k1 "?Нажмите любую клавишу, чтобы закрыть окно…"
