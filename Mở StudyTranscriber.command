#!/bin/zsh
# Double-click to start StudyTranscriber (if it isn't running yet) and open it in the browser.
cd "${0:a:h}"
mkdir -p logs
if ! lsof -iTCP:8780 -sTCP:LISTEN >/dev/null 2>&1; then
  nohup ./venv/bin/python app/server.py >> logs/server.log 2>&1 &
  for i in {1..20}; do
    lsof -iTCP:8780 -sTCP:LISTEN >/dev/null 2>&1 && break
    sleep 0.5
  done
fi
open "http://127.0.0.1:8780"
echo "StudyTranscriber đang chạy. Có thể đóng cửa sổ Terminal này."
