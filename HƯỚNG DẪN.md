# StudyTranscriber — hướng dẫn nhanh

App chép lời bài giảng tiếng Pháp bằng Whisper large-v3, chạy hoàn toàn trên Mac (không gửi file đi đâu).

## Mở / tắt
- **Mở:** nhấp đúp `Mở StudyTranscriber.command` → trình duyệt tự mở `http://127.0.0.1:8780`.
  Lần đầu macOS có thể hỏi "có muốn mở không" → chọn Mở (hoặc chuột phải → Open).
- **Tắt:** nhấp đúp `Tắt StudyTranscriber.command`. File đang chép dở sẽ tự chạy lại lần mở sau.

## Dùng hằng ngày
1. Ghi âm trên iPhone, đặt tên theo mẫu **`MÃ MÔN  LOẠI+SỐ  NGÀY`**, ví dụ `MIF04 CM03 15-09`.
   Buổi chia 2 file: `MIF05 CM02 A 07-09` và `MIF05 CM02 B 07-09` → app tự gộp thành 1 bản.
2. Mở app → **bước 1** tick các file trong Voice Memos (hoặc kéo thả file vào) → *Thêm file đã chọn*.
3. **Bước 2** kiểm tra môn / loại / số buổi / ngày; dòng "Sẽ lưu vào" cho biết chính xác thư mục và tên file.
4. Bấm **▶ Bắt đầu chép lời**. **Bước 3** hiện thanh %, đoạn đang chép, thời gian còn lại và chữ đang ra.

## Kết quả nằm ở đâu
`OneDrive / M1 Doc / <Môn> / CM (hoặc TD) / MIF04_CM03_2026-09-15.md` và `.docx`
- Trùng tên thì thêm `_v2`, `_v3`… — không bao giờ ghi đè file cũ.
- File ghi âm gốc trong Voice Memos giữ nguyên.
- Bản tự động **chưa được sửa kỹ**: mở file trong project Claude "Study Master" và nhờ Claude sửa thuật ngữ.

## Dịch sang tiếng Việt (bước 4 trong app)
1. **URL API**: mặc định `https://generativelanguage.googleapis.com/v1beta`. Nếu dùng link riêng thì dán vào — app nhận cả kiểu Google (`.../v1beta`) lẫn kiểu OpenAI (`.../v1`).
2. **Khoá API**: dán vào rồi bấm **Nạp danh sách model** → chọn model (ví dụ `gemini-3.1-pro-preview`).
   Khoá lưu trong `config.json` trên máy này, app không bao giờ gửi khoá ngược về trình duyệt.
3. **Dịch thử 1 đoạn** để chắc URL/khoá/model chạy được trước khi dịch cả buổi.
4. Tick các bản chép lời cần dịch → **Bắt đầu dịch**. Kết quả nằm **cạnh file gốc**, thêm đuôi `_VI`:
   `MIF04_CM04_2026-09-17_VI.md` và `.docx`. Trùng tên thì thêm `_v2`.

**Cách app chia nhỏ để không sai:** mỗi lần chỉ gửi ~1100 từ (khoảng 7–8 đoạn một phút), kèm đoạn trước làm ngữ cảnh.
Mỗi đoạn có nhãn `[mm:ss]`; nhận kết quả về app **đếm lại nhãn** — thiếu hoặc lệch thì tự nhắc model làm lại,
vẫn sai thì cắt đôi phần đó dịch tiếp, nên không bao giờ mất đoạn giữa chừng. Nếu một đoạn thật sự không dịch được,
app giữ nguyên tiếng Pháp và ghi `[chưa dịch được]` để dễ tìm.

**Chạy song song:** hai ô cạnh nhau trong app —
- *Chạy song song*: bao nhiêu lượt gọi API cùng lúc (các phần của cùng một file cũng chạy song song được,
  vì ngữ cảnh mỗi phần lấy từ bản gốc chứ không chờ phần trước dịch xong).
- *Trần gọi API*: tối đa bao nhiêu lượt mỗi phút, tính chung cho tất cả các luồng. Đặt đúng giới hạn của
  nhà cung cấp để không bị lỗi 429. Đặt "không giới hạn" nếu API chỉ giới hạn số lượt chạy cùng lúc.

Dòng chữ dưới danh sách file cho biết ước tính thời gian và báo khi nào bị trần lượt/phút chặn.

**Khi API lỗi:** bận / 429 / 5xx / mất mạng → app tự gọi lại sau 5 giây, **không bao giờ bỏ cuộc**
(bấm Huỷ mới dừng). Bị 429 thì app tự hãm nhịp xuống 1 nấc, chạy êm 5 phút thì tự tăng lại, không vượt trần.
Chỉ dừng ngay khi lỗi không thể tự hết: sai khoá (401/403), sai model/URL (404), yêu cầu sai (400).
**Không mất phần đã dịch:** mỗi phần dịch xong được cất vào `work/dich-cache/`; lỗi, huỷ hay tắt app
thì bấm *Dịch tiếp từ chỗ dừng* là chạy tiếp, phần cũ không tốn thêm lượt gọi.

**Bảng thuật ngữ:** `~/StudyTranscriber/glossary/<MÃ MÔN>.txt`, mỗi dòng `tiếng Pháp = tiếng Việt`,
cộng với `_chung.txt` dùng cho mọi môn. App chỉ gửi kèm những thuật ngữ thật sự có trong đoạn đang dịch.
Muốn thầy nói "arbre de décision" luôn ra "cây quyết định" thì thêm một dòng vào đây.

## Tuỳ chọn (⚙︎ Cài đặt trong app)
- **Tự động chép file mới trong Voice Memos:** khi app đang mở, file mới đặt tên đủ môn + số buổi + ngày sẽ tự vào hàng chờ.
- **Từ khoá theo môn:** thêm thuật ngữ hay dùng của từng môn để Whisper nghe đúng hơn (lưu trong thư mục `vocab/`).
- **Sửa lỗi nghe sai:** danh sách thay thế tự động nằm trong `config.json` (`term_fixes`, `subject_term_fixes`).

## Thư mục
| Đường dẫn | Nội dung |
|---|---|
| `~/StudyTranscriber/app/` | mã nguồn app |
| `~/StudyTranscriber/venv/` | môi trường Python (mlx-whisper) |
| `~/Models/whisper-large-v3-mlx/` | model Whisper (2,9 GB) |
| `~/StudyTranscriber/vocab/` | từ khoá gợi ý cho Whisper, theo môn |
| `~/StudyTranscriber/glossary/` | bảng thuật ngữ Pháp → Việt, theo môn |
| `~/StudyTranscriber/config.json` | cài đặt (thư mục lưu, Voice Memos, sửa lỗi, khoá API dịch…) |
| `~/StudyTranscriber/state.json` | lịch sử các lượt chép |
| `~/StudyTranscriber/logs/` | nhật ký, `errors.log` nếu có lỗi |
