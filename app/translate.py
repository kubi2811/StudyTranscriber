#!/usr/bin/env python3
"""Dịch bản chép lời tiếng Pháp sang tiếng Việt bằng API Gemini (hoặc endpoint tương thích OpenAI).

Mọi thứ chạy trên máy này; chỉ nội dung bài giảng được gửi tới đúng URL người dùng nhập.
Khoá API nằm trong config.json trên máy, không bao giờ trả ngược về trình duyệt.
"""
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import hashlib
import http.client
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import gemini_transcribe

CTX = {}                 # do init() điền: app, cfg, save_config, to_docx, rel_to_docs
JOBS = {}
LOCK = threading.RLock()
WAKE = threading.Event()

BLOCK_RE = re.compile(r"^`\[(\d{1,3}:\d{2})\]`[ \t]*(.*)$")
STAMP_RE = re.compile(r"`?\[((?:\d{1,3}:\d{2})|¶\d+)\]`?")
CODE_RE = re.compile(r"\bMIF\d{2}\b")

DEFAULTS = {
    "base_url": "https://generativelanguage.googleapis.com/v1beta",
    "api_key": "",
    "use_gemini_keys": True, # dùng chung dàn key Gemini ở trên khi chạy API Google
    "model": "gemini-3.8-flash",
    "flavor": "google",      # "google" | "openai" | "" = tự dò
    "chunk_words": 1100,     # ~7-8 phút bài giảng mỗi lần gọi
    "bilingual": True,       # kèm câu tiếng Pháp để đối chiếu
    "parallel": 3,           # số lượt gọi API chạy cùng lúc
    "rpm": 5,                # trần số lượt gọi mỗi phút trên 1 key (0 = không giới hạn)
    "retry_seconds": 5,      # API bận / mất mạng: chờ bấy nhiêu giây rồi gọi lại, không bỏ cuộc
    "models_seen": ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-pro-preview"],
}

SYSTEM_PROMPT = """Bạn là người dịch bài giảng đại học từ tiếng Pháp sang tiếng Việt cho một sinh viên Việt Nam đang học Master Informatique tại Université Lyon 1.

QUY TẮC BẮT BUỘC:
1. Dịch ĐẦY ĐỦ. Không tóm tắt, không rút gọn, không bỏ câu, không thêm lời bình của bạn.
2. Giữ nguyên nhãn thời gian dạng `[mm:ss]` ở ĐẦU MỖI ĐOẠN, đúng số lượng và đúng thứ tự như bản gốc. Mỗi đoạn nguồn cho đúng một đoạn dịch, cách nhau một dòng trống.
3. Đây là văn nói của thầy giáo: giữ đúng ý và mạch giảng, có thể bỏ những tiếng ê a lặp vô nghĩa, nhưng không được gộp hay cắt nội dung.
4. Bản gốc do máy nhận dạng giọng nói nên có chỗ sai chính tả hoặc lộn xộn. Hãy dịch theo nghĩa hợp lý nhất trong ngữ cảnh môn học. Nếu một chỗ thật sự vô nghĩa, giữ nguyên tiếng Pháp và đặt trong ngoặc vuông [?].
5. Thuật ngữ chuyên ngành: dùng đúng bảng thuật ngữ được cung cấp. Lần đầu một thuật ngữ xuất hiện trong đoạn, ghi kèm tiếng Pháp trong ngoặc — ví dụ: cây quyết định (arbre de décision). Tên riêng, tên hàm, tên file, công thức giữ nguyên.
6. Xưng hô: thầy nói với sinh viên, dùng "các bạn" cho "vous".
7. Chỉ trả về phần dịch. Không thêm tiêu đề, không giải thích, không ghi chú."""


def init(app, cfg, save_config, to_docx, rel_to_docs):
    CTX.update(app=app, cfg=cfg, save_config=save_config, to_docx=to_docx, rel_to_docs=rel_to_docs)
    for name in ("glossary", "logs"):
        (app / name).mkdir(exist_ok=True)
    settings()               # đảm bảo config có đủ khoá mặc định
    load_state()
    threading.Thread(target=worker, daemon=True).start()


def settings():
    cfg = CTX["cfg"]
    s = cfg.setdefault("translate", {})
    changed = False
    for k, v in DEFAULTS.items():
        if k not in s:
            s[k] = v
            changed = True
    if changed:
        CTX["save_config"](cfg)
    return s


def state_path():
    return CTX["app"] / "translate_state.json"


def save_state():
    with LOCK:
        tmp = state_path().with_suffix(".tmp")
        tmp.write_text(json.dumps({"jobs": list(JOBS.values())}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(state_path())


def load_state():
    if not state_path().exists():
        return
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return
    for job in data.get("jobs", []):
        if job["status"] == "running":
            job.update(status="queued", stage="Đang chờ (app vừa khởi động lại)", progress=0.0)
        job.pop("cancel", None)
        JOBS[job["id"]] = job


def update(job, **fields):
    with LOCK:
        job.update(fields)
    save_state()


# ---------------------------------------------------------------- gọi API

class ApiError(Exception):
    """kind: "retry" = lỗi tạm (bận, 429, 5xx, mất mạng) → gọi lại mãi;
             "fatal" = sai khoá / sai model / sai URL → dừng ngay, gọi lại cũng vô ích;
             "content" = model từ chối hoặc trả rỗng cho đoạn này → cắt nhỏ đoạn rồi thử;
             "truncated" = trả lời bị cắt vì quá dài → cắt nhỏ đoạn."""

    def __init__(self, msg, kind="retry", code=None):
        super().__init__(msg)
        self.kind, self.code = kind, code


FATAL_CODES = {400, 401, 402, 403, 404, 405, 422}


class RateLimiter:
    """Giữ đúng trần "bao nhiêu lượt gọi mỗi phút" cho tất cả các luồng cộng lại."""

    WINDOW = 63      # 60 giây + 3 giây dự phòng: request đến server trễ hơn lúc app gửi

    RAISE_AFTER = 300    # chạy êm 5 phút liền thì thử tăng thêm 1 lượt/phút
    DROP_GAP = 30        # nhiều luồng cùng dính 429 một lúc thì chỉ tính là 1 lần giảm

    def __init__(self):
        self.times = deque()
        self.lock = threading.Lock()
        self.pause_until = 0.0
        self.cur = None          # nhịp đang chạy thật, luôn ≤ trần người dùng đặt
        self.ceiling = None
        self.last_429 = self.last_drop = self.last_raise = 0.0

    def effective(self, ceiling):
        if not ceiling:
            self.cur = self.ceiling = None
            return 0
        if self.ceiling != ceiling:              # người dùng vừa đổi trần: chạy ngay theo trần mới
            self.cur, self.ceiling = ceiling, ceiling
        return self.cur

    def on_429(self):
        with self.lock:
            now = time.time()
            self.last_429 = now
            if self.cur and self.cur > 1 and now - self.last_drop > self.DROP_GAP:
                self.cur -= 1
                self.last_drop = now

    def on_success(self):
        with self.lock:
            now = time.time()
            if self.cur and self.ceiling and self.cur < self.ceiling \
                    and now - max(self.last_429, self.last_raise, self.last_drop) > self.RAISE_AFTER:
                self.cur += 1
                self.last_raise = now

    def cooldown(self, seconds):
        """Server vừa báo quá tải: mọi luồng cùng nghỉ, không luồng nào gọi chen vào."""
        with self.lock:
            self.pause_until = max(self.pause_until, time.time() + seconds)

    def acquire(self, rpm, stop=None):
        rpm = self.effective(rpm)
        while True:
            if stop and stop():
                raise Cancelled()
            with self.lock:
                now = time.time()
                wait = self.pause_until - now
                if wait <= 0:
                    while self.times and now - self.times[0] >= self.WINDOW:
                        self.times.popleft()
                    if not rpm or len(self.times) < rpm:
                        self.times.append(now)
                        return
                    wait = self.WINDOW - (now - self.times[0])
            time.sleep(min(max(wait, 0.05), 1))


LIMITER = RateLimiter()


class TranslateKeyPool:
    """Thread-safe pool xoay vòng nhiều API key dịch với RateLimiter riêng cho từng key."""

    def __init__(self):
        self.keys = []
        self._limiters = {}
        self._states = {}
        self._rr = 0
        self._lock = threading.RLock()

    def sync_keys(self, keys):
        cleaned = gemini_transcribe.parse_api_keys(keys)
        with self._lock:
            self.keys = cleaned
            key_set = set(cleaned)
            for k in list(self._states.keys()):
                if k not in key_set:
                    self._states.pop(k, None)
                    self._limiters.pop(k, None)
            for k in cleaned:
                if k not in self._states:
                    self._states[k] = {"status": "standby", "error": "", "done": 0, "cooldown_until": 0.0}
                    self._limiters[k] = RateLimiter()
            if self.keys and self._rr >= len(self.keys):
                self._rr = 0

    def reset_errors(self):
        with self._lock:
            for k in self.keys:
                st = self._states[k]
                if st["status"] == "error":
                    st["status"] = "standby"
                    st["error"] = ""
                    st["cooldown_until"] = 0.0

    def healthy_count(self):
        with self._lock:
            return sum(1 for k in self.keys if self._states[k]["status"] != "error")

    def acquire_key(self, rpm_per_key, stop=None):
        while True:
            if stop and stop():
                raise Cancelled()
            wait_s = None
            with self._lock:
                healthy = [(i, k) for i, k in enumerate(self.keys) if self._states[k]["status"] != "error"]
                if not healthy:
                    raise ApiError(f"Tất cả {len(self.keys)} API key đều lỗi / hết hạn mức.", "fatal")
                now = time.time()
                rotated = [item for item in healthy if item[0] >= self._rr] + [item for item in healthy if item[0] < self._rr]
                ready = []
                min_wait = None
                for idx, k in rotated:
                    lim = self._limiters[k]
                    st = self._states[k]
                    eff_rpm = lim.effective(rpm_per_key)
                    while lim.times and now - lim.times[0] >= lim.WINDOW:
                        lim.times.popleft()
                    pause_wait = lim.pause_until - now
                    rpm_wait = (lim.WINDOW - (now - lim.times[0])) if (eff_rpm and len(lim.times) >= eff_rpm) else 0.0
                    w = max(pause_wait, rpm_wait, 0.0)
                    if w <= 0.0:
                        if st["status"] == "cooldown" and now >= st.get("cooldown_until", 0.0):
                            st["status"] = "standby"
                        ready.append((len(lim.times), idx, k))
                    else:
                        if min_wait is None or w < min_wait:
                            min_wait = w
                if ready:
                    _, best_idx, best_key = min(ready, key=lambda x: x[0])
                    self._limiters[best_key].times.append(now)
                    self._rr = (best_idx + 1) % len(self.keys)
                    self._states[best_key]["status"] = "active"
                    return best_idx, best_key
                wait_s = min_wait if min_wait is not None else 0.25
            time.sleep(min(max(wait_s, 0.05), 0.5))

    def on_success(self, key):
        with self._lock:
            st = self._states.get(key)
            if not st:
                return
            st["done"] = st.get("done", 0) + 1
            if st["status"] != "error":
                st["status"] = "active"
                st["error"] = ""
                st["cooldown_until"] = 0.0
            lim = self._limiters.get(key)
            if lim:
                lim.on_success()

    def on_cooldown(self, key, seconds):
        with self._lock:
            lim = self._limiters.get(key)
            if lim:
                lim.cooldown(seconds)
                lim.on_429()
            st = self._states.get(key)
            if st and st["status"] != "error":
                st["status"] = "cooldown"
                st["cooldown_until"] = time.time() + seconds

    def on_fatal_key(self, key, reason):
        with self._lock:
            st = self._states.get(key)
            if st is not None:
                st["status"] = "error"
                st["error"] = str(reason)[:240]
            return any(self._states[k]["status"] != "error" for k in self.keys)

    def current_rpm(self):
        with self._lock:
            vals = [self._limiters[k].cur for k in self.keys if self._states[k]["status"] != "error" and self._limiters[k].cur]
            return sum(vals) if vals else None

    def snapshot(self):
        now = time.time()
        with self._lock:
            out = []
            for i, k in enumerate(self.keys):
                st = self._states[k]
                status = st["status"]
                if status == "cooldown" and now >= st.get("cooldown_until", 0.0):
                    status = "active"
                out.append({
                    "index": i,
                    "mask": gemini_transcribe.mask_api_key(k),
                    "tail": k[-4:],
                    "status": status,
                    "done": st.get("done", 0),
                    "error": st.get("error", ""),
                })
            return out


KEY_POOL = TranslateKeyPool()


def get_keys():
    s = settings()
    flavor = s.get("flavor") or guess_flavor(s.get("base_url")) or "google"
    if s.get("use_gemini_keys", True) and flavor == "google":
        return gemini_transcribe.get_api_keys((CTX.get("cfg") or {}).get("gemini"))
    return gemini_transcribe.parse_api_keys(s.get("api_key"))

# câu báo 429 thường ghi luôn hạn mức: "速率限制: 5 次/分钟", "5 requests per minute", "rpm: 5"…
LIMIT_PATTERNS = [re.compile(r"(\d+)\s*次\s*/\s*分钟"),
                  re.compile(r"(\d+)\s*(?:requests?|reqs?|calls?|lượt)\s*(?:per|/|mỗi)\s*(?:min|phút)", re.I),
                  re.compile(r"\brpm\b\D{0,3}(\d+)", re.I)]


def learn_limit(msg):
    """Gặp 429 khi trần đang tắt hoặc đặt cao hơn hạn mức thật: tự hạ trần cho khớp.
    Không có trần thì các lượt gọi lại sẽ giữ cửa sổ của server luôn đầy và 429 mãi không dứt."""
    s = settings()
    limit = next((int(m.group(1)) for rx in LIMIT_PATTERNS if (m := rx.search(msg))), None)
    cur = int(s.get("rpm") or 0)
    if limit and 0 < limit and (not cur or cur > limit):
        s["rpm"] = limit
    elif not limit and not cur:
        s["rpm"] = max(1, min(len(LIMITER.times) // 2, 30))   # không đọc được số: lấy nửa số lượt vừa gửi
    else:
        return None
    CTX["save_config"](CTX["cfg"])
    return f"API báo quá hạn mức → app tự đặt trần {s['rpm']} lượt/phút"


def _request(url, payload=None, headers=None, timeout=300):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (UnicodeEncodeError, ValueError) as exc:
        raise ApiError("API key chứa ký tự không hợp lệ", "key_fatal", 400) from None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:400]
        daily_429 = exc.code == 429 and bool(
            re.search(r"per day|daily|retry in \d+h|limit:\s*0|quota.*exhausted", body, re.IGNORECASE)
        )
        auth_err = exc.code in (401, 403)
        bad_key_400 = exc.code == 400 and bool(
            re.search(r"api[_\s-]*key|invalid.*key|not valid|unauthenticated|permission|billing|suspended|expired", body, re.IGNORECASE)
        )
        if daily_429 or auth_err or bad_key_400:
            kind = "key_fatal"
        elif exc.code in FATAL_CODES:
            kind = "fatal"
        else:
            kind = "retry"
        raise ApiError(f"HTTP {exc.code} – {body}", kind, exc.code) from None
    except urllib.error.URLError as exc:
        raise ApiError(f"Không gọi được API: {exc.reason}") from None
    except (TimeoutError, ConnectionError, OSError, http.client.HTTPException) as exc:
        raise ApiError(f"API không trả lời / mất kết nối ({type(exc).__name__})") from None
    except json.JSONDecodeError:
        raise ApiError("API trả về nội dung không phải JSON") from None


def clean_base(base):
    return (base or "").strip().rstrip("/")


def guess_flavor(base):
    b = clean_base(base).lower()
    if "openai" in b or b.endswith("/v1"):
        return "openai"
    if "generativelanguage" in b or "v1beta" in b or "googleapis" in b:
        return "google"
    return ""


def list_models(base, key, flavor=""):
    """Trả về (flavor, [tên model]). Thử cả kiểu Google lẫn kiểu OpenAI."""
    base = clean_base(base)
    order = [flavor] if flavor else ([guess_flavor(base)] if guess_flavor(base) else [])
    order += [f for f in ("google", "openai") if f not in order]
    errors = []
    for fl in order:
        try:
            if fl == "google":
                data = _request(f"{base}/models?key={urllib.parse.quote(key)}&pageSize=200",
                                headers={"x-goog-api-key": key}, timeout=60)
                names = [m["name"].split("/")[-1] for m in data.get("models", [])
                         if "generateContent" in (m.get("supportedGenerationMethods") or ["generateContent"])]
            else:
                data = _request(f"{base}/models", headers={"Authorization": f"Bearer {key}"}, timeout=60)
                names = [m.get("id") or m.get("name") for m in data.get("data", data.get("models", []))]
            names = sorted({n for n in names if n})
            if names:
                return fl, names
            errors.append(f"{fl}: danh sách rỗng")
        except ApiError as exc:
            errors.append(f"{fl}: {exc}")
    raise ApiError(" · ".join(errors) or "Không đọc được danh sách model")


def generate(system, user, timeout=300, stop=None, on_retry=None, max_attempts=None):
    """Gọi model với xoay vòng nhiều API key, trả về (text, tokens_in, tokens_out)."""
    s = settings()
    KEY_POOL.sync_keys(get_keys())
    base, model = clean_base(s["base_url"]), s["model"]
    flavor = s.get("flavor") or guess_flavor(base) or "google"
    if not base or not KEY_POOL.keys or not model:
        raise ApiError("Chưa điền đủ URL, khoá API và model", "fatal")
    attempt = 0
    while True:
        attempt += 1
        key_idx, key = KEY_POOL.acquire_key(s.get("rpm", 5), stop)
        try:
            if flavor == "google":
                url = f"{base}/models/{model}:generateContent?key={urllib.parse.quote(key)}"
                payload = {"systemInstruction": {"parts": [{"text": system}]},
                           "contents": [{"role": "user", "parts": [{"text": user}]}],
                           "generationConfig": {"temperature": 0.2, "maxOutputTokens": 32768}}
                data = _request(url, payload, headers={"x-goog-api-key": key}, timeout=timeout)
                cands = data.get("candidates") or []
                if not cands:
                    raise ApiError(f"API không trả nội dung: {json.dumps(data, ensure_ascii=False)[:300]}",
                                   "content")
                reason = cands[0].get("finishReason")
                parts = (cands[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts)
                usage = data.get("usageMetadata") or {}
                tin, tout = usage.get("promptTokenCount", 0), usage.get("candidatesTokenCount", 0)
                if reason and reason not in ("STOP", "MAX_TOKENS"):
                    raise ApiError(f"Model dừng bất thường ({reason})", "content")
                if reason == "MAX_TOKENS":
                    raise ApiError("TRUNCATED", "truncated")
            else:
                url = f"{base}/chat/completions"
                payload = {"model": model, "temperature": 0.2,
                           "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": user}]}
                data = _request(url, payload, headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
                choice = (data.get("choices") or [{}])[0]
                text = (choice.get("message") or {}).get("content") or ""
                usage = data.get("usage") or {}
                tin, tout = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
                if choice.get("finish_reason") == "length":
                    raise ApiError("TRUNCATED", "truncated")
                if choice.get("finish_reason") == "content_filter":
                    raise ApiError("Model từ chối đoạn này (content_filter)", "content")
            if not text.strip():
                raise ApiError("API trả về nội dung rỗng")
            KEY_POOL.on_success(key)
            return text.strip(), tin, tout
        except ApiError as exc:
            if exc.kind == "key_fatal":
                has_more = KEY_POOL.on_fatal_key(key, str(exc))
                if has_more:
                    if on_retry:
                        on_retry(attempt, ApiError(f"Key #{key_idx + 1} lỗi → tự đổi key khác ({str(exc)[:80]})"), 1)
                    if max_attempts and attempt >= max_attempts:
                        raise
                    continue
                raise ApiError(f"Tất cả {len(KEY_POOL.keys)} API key đều lỗi / hết hạn mức. Lỗi cuối: {exc}",
                               "fatal", exc.code) from None
            if exc.kind != "retry" or (max_attempts and attempt >= max_attempts):
                raise
            wait = max(1, int(s.get("retry_seconds", 5) or 5))
            if exc.code == 429:
                KEY_POOL.on_cooldown(key, wait)
                exc.note = learn_limit(str(exc))
                if KEY_POOL.healthy_count() > 1:
                    if on_retry:
                        on_retry(attempt, exc, 1)
                    continue
            if on_retry:
                on_retry(attempt, exc, wait)
            end = time.time() + wait
            while time.time() < end:
                if stop and stop():
                    raise Cancelled()
                time.sleep(0.25)


# ---------------------------------------------------------------- transcript & từ điển

def parse_transcript(md_text):
    """Tách phần đầu trang và các đoạn `[mm:ss]`."""
    head, _, body = md_text.partition("\n---\n")
    blocks = []
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if not para:
            continue
        m = BLOCK_RE.match(para.replace("\n", " "))
        if m:
            blocks.append((m.group(1), m.group(2).strip()))
        elif blocks:
            blocks[-1] = (blocks[-1][0], f"{blocks[-1][1]} {para}".strip())
    if not blocks:      # file không có nhãn thời gian (ví dụ bản tóm tắt viết tay): đánh số đoạn
        paras = [x.strip() for x in re.split(r"\n\s*\n", body) if x.strip()]
        blocks = [(f"¶{i}", " ".join(x.split())) for i, x in enumerate(paras, 1)]
    return head, blocks


def subject_code(path):
    m = CODE_RE.search(Path(path).name) or CODE_RE.search(str(path))
    return m.group(0) if m else ""


def glossary_pairs(code):
    pairs, seen = [], set()
    for name in ("_chung", code):
        f = CTX["app"] / "glossary" / f"{name}.txt"
        if not name or not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            fr, vi = (x.strip() for x in line.split("=", 1))
            if fr and vi and fr.lower() not in seen:
                seen.add(fr.lower())
                pairs.append((fr, vi))
    return pairs


def glossary_for(text, pairs, limit=70):
    low = text.lower()
    hits = [f"- {fr} = {vi}" for fr, vi in pairs if fr.lower() in low]
    return "\n".join(hits[:limit])


def make_chunks(blocks, max_words):
    chunks, cur, words = [], [], 0
    for ts, text in blocks:
        n = len(text.split())
        if cur and words + n > max_words:
            chunks.append(cur)
            cur, words = [], 0
        cur.append((ts, text))
        words += n
    if cur:
        chunks.append(cur)
    return chunks


def blocks_to_text(blocks):
    return "\n\n".join(f"`[{ts}]` {t}" for ts, t in blocks)


def parse_translation(text):
    """Đọc kết quả model trả về thành [(mm:ss, bản dịch)]."""
    out = []
    for para in re.split(r"\n\s*\n", text):
        para = " ".join(para.split())
        if not para:
            continue
        m = STAMP_RE.match(para)
        if m:
            out.append((m.group(1), para[m.end():].strip(" –—-:")))
        elif out:
            out[-1] = (out[-1][0], f"{out[-1][1]} {para}".strip())
    return out


# ---------------------------------------------------------------- dịch

def translate_blocks(job, blocks, subject, pairs, prev_text, depth=0):
    """Dịch một nhóm đoạn; tự kiểm tra đủ nhãn thời gian, thiếu thì thử lại rồi chia nhỏ."""
    src = blocks_to_text(blocks)
    want = [ts for ts, _ in blocks]
    gloss = glossary_for(src, pairs)
    base_user = (f"MÔN: {subject}\n\n"
                 + (f"BẢNG THUẬT NGỮ (bắt buộc dùng):\n{gloss}\n\n" if gloss else "")
                 + (f"NGỮ CẢNH — đoạn ngay trước, CHỈ để hiểu mạch, KHÔNG dịch lại:\n{prev_text[-1200:]}\n\n"
                    if prev_text else "")
                 + f"PHẦN CẦN DỊCH — {len(blocks)} đoạn, nhãn thời gian: {', '.join(want)}\n\n{src}")
    for attempt in range(2):
        if job.get("cancel"):
            raise Cancelled()
        user = base_user if attempt == 0 else (
            base_user + "\n\nLƯU Ý: lần trước bạn trả thiếu hoặc sai nhãn thời gian. "
            f"Hãy trả lại ĐÚNG {len(blocks)} đoạn, mỗi đoạn bắt đầu bằng đúng một nhãn trong danh sách: "
            + ", ".join(f"`[{t}]`" for t in want))
        def on_retry(n, exc, wait):
            with LOCK:
                if getattr(exc, "note", None):
                    job.setdefault("notes", []).append(exc.note)
                job["retries"] = job.get("retries", 0) + 1
                job["retry_note"] = (f"{str(exc)[:120]} — tự gọi lại sau {wait} giây "
                                     f"(đã gọi lại {job['retries']} lần)")
        try:
            text, tin, tout = generate(SYSTEM_PROMPT, user, stop=lambda: bool(job.get("cancel")),
                                       on_retry=on_retry)
        except ApiError as exc:
            if exc.kind == "fatal":
                raise                      # sai khoá / sai model: dừng cả lượt dịch
            job.setdefault("notes", []).append(f"đoạn {want[0]}–{want[-1]}: {str(exc)[:80]}")
            break                          # quá dài hoặc model từ chối: cắt nhỏ bên dưới
        update(job, retry_note="", tokens_in=job.get("tokens_in", 0) + tin,
               tokens_out=job.get("tokens_out", 0) + tout)
        got = parse_translation(text)
        if [ts for ts, _ in got] == want and all(t for _, t in got):
            return got
        job.setdefault("notes", []).append(
            f"đoạn {want[0]}–{want[-1]}: model trả {len(got)}/{len(blocks)} đoạn, đang thử lại")
    if len(blocks) > 1:                     # chia đôi rồi dịch lại từng nửa
        mid = len(blocks) // 2
        left = translate_blocks(job, blocks[:mid], subject, pairs, prev_text, depth + 1)
        right = translate_blocks(job, blocks[mid:], subject, pairs, blocks_to_text(blocks[:mid]), depth + 1)
        return left + right
    job.setdefault("notes", []).append(f"đoạn {want[0]}: không dịch được, giữ nguyên tiếng Pháp")
    return [(want[0], f"[chưa dịch được] {blocks[0][1]}")]


class Cancelled(Exception):
    pass


def cache_dir():
    d = CTX["app"] / "work" / "dich-cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_file(model, chunk, pairs):
    """Khoá theo model + thuật ngữ dùng + nội dung phần đó: đổi từ điển thì chỉ dịch lại phần bị ảnh hưởng."""
    src = blocks_to_text(chunk)
    key = hashlib.sha1(f"{model}\n{glossary_for(src, pairs)}\n{src}".encode("utf-8")).hexdigest()
    return cache_dir() / f"{key}.json"


def load_cached(model, chunk, pairs):
    f = cache_file(model, chunk, pairs)
    if not f.exists():
        return None
    try:
        got = [tuple(x) for x in json.loads(f.read_text(encoding="utf-8"))]
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return got if [ts for ts, _ in got] == [ts for ts, _ in chunk] else None


def save_cached(model, chunk, pairs, result):
    if any(vi.startswith("[chưa dịch được]") for _, vi in result):
        return                             # lần sau còn cơ hội dịch lại đoạn hỏng
    cache_file(model, chunk, pairs).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


def render_markdown(job, pairs_out, blocks, final=True):
    s = settings()
    src = Path(job["src"])
    title = job.get("title") or src.stem
    lines = [f"# {title} — bản dịch tiếng Việt", "",
             f"- Dịch tự động từ `{src.name}` bằng {s['model']}, lúc {datetime.now():%d/%m/%Y %H:%M}",
             "- **Chưa được đọc lại** : bản gốc do máy chép lời nên có chỗ sai, bản dịch có thể sai theo."]
    if job.get("bilingual"):
        lines.append("- Mỗi đoạn có bản tiếng Việt trước, câu tiếng Pháp gốc ngay dưới để đối chiếu.")
    if not final:
        lines.append("- *Bản tạm: đang dịch tiếp.*")
    lines += ["", "---", ""]
    fr = dict(blocks)
    for ts, vi in pairs_out:
        lines.append(f"`[{ts}]` {vi}" if not ts.startswith("¶") else vi)
        if job.get("bilingual") and fr.get(ts):
            lines.append("")
            lines.append(f"*FR — {fr[ts]}*")
        lines.append("")
    return "\n".join(lines)


def reserve_output(src):
    src = Path(src)
    base = src.with_name(f"{src.stem}_VI")
    out = base.with_suffix(".md")
    n = 2
    while out.exists() or out.with_suffix(".docx").exists():
        out = base.with_name(f"{base.name}_v{n}").with_suffix(".md")
        n += 1
    return out


def run_job(job):
    update(job, status="running", started=time.time(), stage="Đang đọc bản chép lời", progress=0.0, error=None)
    awake = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])   # máy không ngủ khi đang dịch
    try:
        KEY_POOL.sync_keys(get_keys())
        if KEY_POOL.healthy_count() == 0:
            KEY_POOL.reset_errors()
        src = Path(job["src"])
        head, blocks = parse_transcript(src.read_text(encoding="utf-8"))
        if not blocks:
            raise ApiError("File này không có đoạn nào để dịch")
        code = subject_code(src)
        subject = job.get("subject") or code or "Master Informatique"
        pairs = glossary_pairs(code)
        chunks = make_chunks(blocks, settings()["chunk_words"])
        update(job, chunks_total=len(chunks), chunks_done=0, blocks_total=len(blocks),
               glossary_terms=len(pairs), stage=f"Đang dịch (0/{len(chunks)} phần)")
        # ngữ cảnh của mỗi phần là bản gốc của phần liền trước — biết trước nên các phần
        # dịch song song được, không phần nào phải chờ phần khác dịch xong
        model = settings()["model"]
        results = [load_cached(model, chunk, pairs) for chunk in chunks]
        reused = sum(r is not None for r in results)
        todo = [i for i, r in enumerate(results) if r is None]
        workers = max(1, min(24, int(settings().get("parallel", 8)), max(1, len(todo))))
        started = time.time()
        (CTX["app"] / "work").mkdir(exist_ok=True)
        update(job, workers=workers, reused=reused, retry_note="", chunks_done=reused,
               progress=reused / len(chunks),
               stage=f"Đang dịch ({reused}/{len(chunks)} phần · {workers} luồng)")

        def one(i):
            res = translate_blocks(job, chunks[i], subject, pairs, blocks_to_text(chunks[i - 1]) if i else "")
            save_cached(model, chunks[i], pairs, res)
            return res

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(one, i): i for i in todo}
            finished = reused
            try:
                for fut in as_completed(futures):
                    results[futures[fut]] = fut.result()
                    finished += 1
                    ready = []
                    for part in results:            # phần đã xong liền mạch từ đầu
                        if part is None:
                            break
                        ready += part
                    spent = time.time() - started
                    update(job, chunks_done=finished, progress=finished / len(chunks),
                           stage=f"Đang dịch ({finished}/{len(chunks)} phần · {workers} luồng)",
                           eta_sec=spent / max(1, finished - reused) * (len(chunks) - finished),
                           preview=[f"`[{ts}]` {vi}" for ts, vi in ready[-3:]])
                    if ready:
                        (CTX["app"] / "work" / f"dich-{job['id']}.md").write_text(
                            render_markdown(job, ready, blocks, final=False), encoding="utf-8")
            except BaseException:
                job["cancel"] = True             # bảo các luồng còn lại dừng ngay
                pool.shutdown(wait=True, cancel_futures=True)
                job.pop("cancel", None)
                raise
        done = [pair for part in results for pair in part]
        cached_files = [cache_file(model, chunk, pairs) for chunk in chunks]
        out_md = Path(job["out_md"])
        if out_md.exists():
            out_md = reserve_output(src)
        md_text = render_markdown(job, done, blocks, final=True)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_text, encoding="utf-8")
        CTX["to_docx"](md_text, out_md.with_suffix(".docx"))
        (CTX["app"] / "work" / f"dich-{job['id']}.md").unlink(missing_ok=True)
        for f in cached_files:
            f.unlink(missing_ok=True)
        update(job, retry_note="", status="done", progress=1.0, stage="Xong", finished=time.time(), eta_sec=0,
               out_md=str(out_md), out_docx=str(out_md.with_suffix(".docx")),
               words=len(re.findall(r"\w+", md_text.split("\n---\n", 1)[-1])))
    except Cancelled:
        update(job, status="cancelled", stage="Đã huỷ", finished=time.time())
    except Exception as exc:
        with open(CTX["app"] / "logs" / "errors.log", "a", encoding="utf-8") as f:
            import traceback
            f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] dịch {job['id']}\n{traceback.format_exc()}")
        update(job, status="error", stage="Lỗi", error=str(exc), finished=time.time())
    finally:
        awake.terminate()
        job.pop("cancel", None)
        save_state()


def worker():
    while True:
        with LOCK:
            queued = sorted((j for j in JOBS.values() if j["status"] == "queued"), key=lambda j: j["created"])
        if not queued:
            WAKE.wait(5)
            WAKE.clear()
            continue
        run_job(queued[0])


# ---------------------------------------------------------------- danh sách file & job

def list_transcripts(extra_dirs=None):
    """Các bản chép lời tiếng Pháp trong thư mục xuất (và các thư mục tuỳ chọn khác)."""
    roots = [Path(CTX["cfg"]["docs_root"])]
    for d in (extra_dirs or ()):
        if d:
            roots.append(Path(d))
    seen_files = set()
    out = []
    for root in roots:
        if not root.is_dir():
            continue
        for md in sorted(root.rglob("*.md")):
            rmd = md.resolve()
            if rmd in seen_files:
                continue
            if md.stem.endswith("_VI") or "_VI_v" in md.stem or md.name.upper() == "INDEX_M1.MD":
                continue
            rel_parts = md.relative_to(root).parts
            if any(p.startswith((".", "_Archive")) for p in rel_parts[:-1]):
                continue
            try:
                text = md.read_text(encoding="utf-8")
            except OSError:
                continue
            body = text.split("\n---\n", 1)[-1]
            words = len(re.findall(r"\w+", body))
            if words < 50:
                continue
            seen_files.add(rmd)
            vi = list(md.parent.glob(f"{md.stem}_VI*.md"))
            out.append({"path": str(md), "name": md.name, "rel": CTX["rel_to_docs"](md),
                        "folder": str(md.parent), "code": subject_code(md), "words": words,
                        "minutes": len([1 for line in body.splitlines() if BLOCK_RE.match(line)]),
                        "translated": [str(p) for p in vi],
                        "modified": md.stat().st_mtime})
    out.sort(key=lambda x: x["modified"], reverse=True)
    return out


def create_jobs(paths, subjects_by_code=None):
    home = Path.home().resolve()
    created = []
    s = settings()
    keys = get_keys()
    if not keys or not s["model"]:
        raise ValueError("Chưa nạp model và khoá API ở phần Cài đặt dịch")
    with LOCK:
        for p in paths:
            src = Path(p).resolve()
            if not src.is_file() or home not in src.parents or src.suffix != ".md":
                raise ValueError(f"Không đọc được file: {p}")
            code = subject_code(src)
            name = (subjects_by_code or {}).get(code, "")
            job = {"id": uuid.uuid4().hex[:10], "created": time.time(), "src": str(src),
                   "title": src.stem, "subject": f"{code} – {name}" if name else (code or src.stem),
                   "out_md": str(reserve_output(src)), "bilingual": bool(s["bilingual"]),
                   "model": s["model"], "status": "queued", "stage": "Đang chờ", "progress": 0.0,
                   "preview": [], "notes": [], "tokens_in": 0, "tokens_out": 0}
            job["out_docx"] = str(Path(job["out_md"]).with_suffix(".docx"))
            JOBS[job["id"]] = job
            created.append(job)
    save_state()
    WAKE.set()
    return created


def public_state():
    s = settings()
    keys = get_keys()
    KEY_POOL.sync_keys(keys)
    with LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j["created"], reverse=True)
        jobs = [{**j, "out_md_rel": CTX["rel_to_docs"](j["out_md"]),
                 "src_rel": CTX["rel_to_docs"](j["src"])} for j in jobs]
    return {"jobs": jobs,
            "settings": {"base_url": s["base_url"], "model": s["model"], "flavor": s.get("flavor", ""),
                         "use_gemini_keys": bool(s.get("use_gemini_keys", True)),
                         "chunk_words": s["chunk_words"], "bilingual": s["bilingual"],
                         "parallel": s.get("parallel", 8), "rpm": s.get("rpm", 5),
                         "rpm_now": KEY_POOL.current_rpm(),
                         "models_seen": s.get("models_seen", []),
                         "has_key": bool(keys),
                         "key_tail": keys[0][-4:] if keys else "",
                         "key_count": len(keys),
                         "keys": KEY_POOL.snapshot()}}


def save_settings(data):
    s = settings()
    cfg = CTX["cfg"]
    for k in ("base_url", "model", "flavor"):
        if k in data:
            s[k] = (data[k] or "").strip()
    if "use_gemini_keys" in data:
        s["use_gemini_keys"] = bool(data["use_gemini_keys"])
    if data.get("api_key"):                     # ô trống = giữ khoá cũ
        s["api_key"] = data["api_key"].strip()
    if data.get("forget_key"):
        s["api_key"] = ""
    if "bilingual" in data:
        s["bilingual"] = bool(data["bilingual"])
    if "chunk_words" in data:
        s["chunk_words"] = max(300, min(8000, int(data["chunk_words"] or 1100)))
    if "parallel" in data:
        s["parallel"] = max(1, min(24, int(data["parallel"] or 1)))
    if "rpm" in data:
        s["rpm"] = max(0, min(600, int(data["rpm"] or 0)))
    CTX["save_config"](cfg)
    return public_state()["settings"]


def refresh_models(data):
    s = settings()
    base = (data.get("base_url") or s["base_url"]).strip()
    explicit_key = (data.get("api_key") or "").strip()
    flavor_hint = (data.get("flavor") or guess_flavor(base) or s.get("flavor") or "").strip()
    if explicit_key:
        candidates = [explicit_key]
    elif s.get("use_gemini_keys", True) and (flavor_hint or "google") == "google":
        candidates = gemini_transcribe.get_api_keys((CTX.get("cfg") or {}).get("gemini"))
    else:
        candidates = get_keys()
    if not candidates:
        raise ValueError("Chưa có khoá API")

    flavor, names, used_key, last_err = None, None, None, None
    for k in candidates:
        try:
            flavor, names = list_models(base, k, (data.get("flavor") or s.get("flavor") or "").strip())
            used_key = k
            break
        except ApiError as exc:
            last_err = exc
    if not names:
        raise last_err or ApiError("Không đọc được danh sách model")

    if explicit_key:
        s["api_key"] = used_key
    s.update(base_url=base.rstrip("/"), flavor=flavor, models_seen=names)
    KEY_POOL.sync_keys(get_keys())
    KEY_POOL.reset_errors()
    if s["model"] not in names:
        pick = (
            [n for n in names if n == "gemini-3.8-flash"]
            or [n for n in names if "3.8" in n and "flash" in n.lower()]
            or [n for n in names if "pro" in n.lower() and "3" in n]
            or [n for n in names if "pro" in n.lower()]
        )
        s["model"] = pick[0] if pick else names[0]
    CTX["save_config"](CTX["cfg"])
    return {"flavor": flavor, "models": names, "model": s["model"]}


def test_call(data):
    """Dịch thử một đoạn ngắn để kiểm tra URL, khoá và model."""
    if data.get("model"):
        settings()["model"] = data["model"].strip()
        CTX["save_config"](CTX["cfg"])
    KEY_POOL.sync_keys(get_keys())
    if KEY_POOL.healthy_count() == 0:
        KEY_POOL.reset_errors()
    demo = ("`[00:00]` Bon, aujourd'hui on va parler des arbres de décision et de l'entropie. "
            "Vous verrez que c'est un algorithme assez simple.")
    t0 = time.time()
    text, tin, tout = generate(SYSTEM_PROMPT, f"MÔN: thử kết nối\n\nPHẦN CẦN DỊCH — 1 đoạn\n\n{demo}",
                               timeout=120, max_attempts=5)
    return {"ok": True, "seconds": round(time.time() - t0, 1), "text": text[:600],
            "tokens_in": tin, "tokens_out": tout, "model": settings()["model"]}
