#!/bin/zsh
# Nhấp đúp để mở StudyTranscriber (Gemini Edition) trên trình duyệt.
cd "${0:a:h}"
mkdir -p logs

PY=""
if [ -x "./venv/bin/python" ]; then
  PY="./venv/bin/python"
elif [ -x "/opt/homebrew/bin/python3" ]; then
  PY="/opt/homebrew/bin/python3"
else
  PY="$(command -v python3)"
fi

if [ -z "$PY" ]; then
  echo "Không tìm thấy python3. Hãy cài Python 3 (ví dụ: brew install python)."
  exit 1
fi

PORT=$( "$PY" -c "import json,pathlib; p=pathlib.Path('config.json'); print(json.loads(p.read_text()).get('port', 8765) if p.exists() else 8765)" 2>/dev/null || echo 8765 )

if ! lsof -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  nohup "$PY" app/server.py >> logs/server.log 2>&1 &
  for i in {1..20}; do
    lsof -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1 && break
    sleep 0.5
  done
fi

open "http://127.0.0.1:$PORT"
echo "StudyTranscriber đang chạy tại http://127.0.0.1:$PORT (có thể đóng cửa sổ này)."
