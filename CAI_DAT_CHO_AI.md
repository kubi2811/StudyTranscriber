# Hướng dẫn cài đặt StudyTranscriber (bản Gemini đơn giản — cho MacBook)

> **Dành cho bạn cài bằng AI:** Hãy dán nguyên file này (hoặc gửi link file này) cho trợ lý AI (Antigravity / Claude / Cursor / ChatGPT) trên máy MacBook của bạn và nói: *"Làm theo đúng hướng dẫn trong file này để cài và mở StudyTranscriber cho tớ."*

## Tổng quan
- Branch `simple` này **chỉ dùng Google Gemini API** (`gemini-transcribe-1` để chép ghi âm → tiếng Pháp, rồi `gemini-3.8-flash` để dịch tiếng Pháp → tiếng Việt).
- **KHÔNG** cần tải model Whisper 2,9 GB, **KHÔNG** cần cài `pip`, **KHÔNG** cần `numpy` hay `venv` — chạy bằng **100% Python stdlib**.
- **Không bắt buộc đặt tên file theo mẫu**, cho phép tự đặt tên file xuất và chọn bất kỳ thư mục lưu nào trên máy.
- **Không có API key sẵn trong repo** — người dùng sẽ tự dán API key được gửi riêng vào giao diện web lần đầu.

## Các bước cài đặt (AI tự thực hiện lần lượt)

1. **Kiểm tra `python3` và `ffmpeg`:**
   ```bash
   python3 --version
   which ffmpeg || [ -x /opt/homebrew/bin/ffmpeg ] || brew install ffmpeg
   ```
   *(Nếu chưa có Homebrew mà thiếu `ffmpeg`, hướng dẫn người dùng cài Homebrew trước: `https://brew.sh` rồi chạy `brew install ffmpeg`.)*

2. **Clone đúng branch `simple` về thư mục home:**
   ```bash
   git clone -b simple https://github.com/kubi2811/StudyTranscriber.git ~/StudyTranscriber
   cd ~/StudyTranscriber
   chmod +x "Mở StudyTranscriber.command" "Tắt StudyTranscriber.command" "Cài đặt & Mở.command"
   ```

3. **Kiểm tra biên dịch & khởi chạy app:**
   ```bash
   python3 -m py_compile app/server.py app/translate.py app/gemini_transcribe.py app/backfill.py
   ./"Mở StudyTranscriber.command"
   ```
   App sẽ mở tự động tại **`http://127.0.0.1:8765`** (nếu `config.json` chưa có thì app tự tạo với mặc định lưu file tại `~/Documents/StudyTranscriber_Output`).

4. **Hướng dẫn người dùng thao tác trên giao diện web (mất 30 giây):**
   - **Ô trên cùng (`🔑 Cài đặt API Key Gemini`):** Dán API key Gemini (từ Google AI Studio hoặc được gửi riêng) → bấm **`+ Thêm key`** → bấm **`Kiểm tra`** thấy báo OK là xong. *(Key chỉ lưu local trong `~/StudyTranscriber/config.json` trên máy này).*
   - **Bước 1 (`Chọn file ghi âm`):** Kéo thả file `.m4a` / `.mp3` / `.wav` / `.mp4` / `.mov` vào ô (hoặc chọn từ Voice Memos).
   - **Bước 2 (`Đặt tên file xuất & Chọn thư mục lưu`):** Gõ tên file tuỳ ý, bấm **`Chọn thư mục…`** để chọn nơi lưu trên máy. Giữ nguyên ô tick **`Chép xong tự động dịch sang tiếng Việt (gemini-3.8-flash)`**.
   - Bấm **`▶ Bắt đầu chép & dịch`** → app sẽ tự chạy 1 mạch ra đủ 3 file:
     - `<tên>.md` và `<tên>.docx` (bản tiếng Pháp có mốc thời gian `[mm:ss]`)
     - `<tên>_VI.md` và `<tên>_VI.docx` (bản dịch tiếng Việt song ngữ)

## Mở / tắt về sau
- **Mở lại:** nhấp đúp `~/StudyTranscriber/Mở StudyTranscriber.command`.
- **Tắt hẳn:** nhấp đúp `~/StudyTranscriber/Tắt StudyTranscriber.command`.
