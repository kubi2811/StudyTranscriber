#!/bin/zsh
# Cài ffmpeg (nếu thiếu) rồi mở StudyTranscriber (Gemini Edition).
cd "${0:a:h}"
echo "=== Kiểm tra môi trường cho StudyTranscriber ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "Thiếu python3. Hãy cài Xcode Command Line Tools: xcode-select --install"
  exit 1
fi
echo "OK: $(python3 --version)"

if ! command -v ffmpeg >/dev/null 2>&1 && [ ! -x "/opt/homebrew/bin/ffmpeg" ]; then
  if command -v brew >/dev/null 2>&1; then
    echo "Đang cài ffmpeg qua Homebrew..."
    brew install ffmpeg
  else
    echo "Thiếu ffmpeg và chưa có Homebrew."
    echo "Hãy cài Homebrew rồi chạy: brew install ffmpeg"
    exit 1
  fi
fi
echo "OK: ffmpeg đã sẵn sàng"

chmod +x "Mở StudyTranscriber.command" "Tắt StudyTranscriber.command"
exec ./"Mở StudyTranscriber.command"
