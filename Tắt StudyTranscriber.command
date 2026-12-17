#!/bin/zsh
# Double-click to stop StudyTranscriber. Unfinished jobs resume the next time it starts.
PIDS=$(lsof -tiTCP:8780 -sTCP:LISTEN 2>/dev/null)
if [ -z "$PIDS" ]; then
  echo "StudyTranscriber không chạy."
  exit 0
fi
kill $PIDS
# releasing the Whisper model can take several seconds; wait so "Mở" right after doesn't find the port busy
for i in {1..60}; do
  lsof -iTCP:8780 -sTCP:LISTEN >/dev/null 2>&1 || break
  sleep 0.5
done
if lsof -iTCP:8780 -sTCP:LISTEN >/dev/null 2>&1; then
  kill -9 $PIDS 2>/dev/null
fi
echo "Đã tắt StudyTranscriber."
