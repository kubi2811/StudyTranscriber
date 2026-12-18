#!/usr/bin/env python3
"""Gemini Transcribe 1 client (Files API + Interactions API) for StudyTranscriber."""
import json
import random
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_MODEL = "gemini-transcribe-1"
RETRYABLE_HTTP = {429, 500, 502, 503, 504}
RETRY_DELAYS = (3, 4, 6, 8, 10, 10)


class GeminiError(RuntimeError):
    def __init__(self, message, status=None, retryable=False, key_error=False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.key_error = key_error


class CancelledError(Exception):
    pass


def _sleep_cancel(seconds, cancel_check=None):
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if cancel_check and cancel_check():
            raise CancelledError()
        time.sleep(min(0.5, max(0.05, end - time.monotonic())))


def _http_req(url, method="GET", headers=None, data=None, timeout=300):
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except (UnicodeEncodeError, ValueError) as e:
        raise GeminiError(
            "API key chứa ký tự không hợp lệ",
            status=400,
            retryable=False,
            key_error=True,
        ) from e
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        msg = raw
        try:
            err = json.loads(raw).get("error", {})
            if isinstance(err, dict) and err.get("message"):
                msg = err["message"]
        except Exception:
            pass
        daily_429 = e.code == 429 and bool(re.search(r"per day|daily|retry in \d+h|limit:\s*0|quota.*exhausted", msg, re.IGNORECASE))
        auth_err = e.code in (401, 403)
        bad_key_400 = e.code == 400 and bool(re.search(r"api[_\s-]*key|invalid.*key|not valid|unauthenticated|permission|billing|suspended|expired", msg, re.IGNORECASE))
        prefix = "HTTP 429 (Hết hạn mức ngày Free Tier)" if daily_429 else f"HTTP {e.code}"
        raise GeminiError(
            f"{prefix}: {msg[:400]}",
            status=e.code,
            retryable=(e.code in RETRYABLE_HTTP) and not daily_429,
            key_error=(daily_429 or auth_err or bad_key_400),
        ) from e
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
        raise GeminiError(f"Lỗi mạng / timeout: {e}", status=None, retryable=True) from e


def parse_api_keys(raw):
    """Parse a string or iterable of API keys into a deduplicated ordered list."""
    if raw is None:
        return []
    if isinstance(raw, str):
        items = re.split(r"[\s,;]+", raw.strip())
    elif isinstance(raw, (list, tuple, set)):
        items = []
        for x in raw:
            items.extend(re.split(r"[\s,;]+", str(x or "").strip()))
    else:
        items = re.split(r"[\s,;]+", str(raw).strip())
    out = []
    seen = set()
    for item in items:
        k = item.strip().strip("\"'")
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(k)
    return out


def mask_api_key(key):
    k = str(key or "").strip()
    if len(k) >= 10:
        return f"{k[:4]}…{k[-4:]}"
    if len(k) >= 4:
        return f"…{k[-4:]}"
    return "***" if k else ""


def get_api_keys(gcfg):
    if not isinstance(gcfg, dict):
        return []
    keys = parse_api_keys(gcfg.get("api_keys"))
    if not keys:
        keys = parse_api_keys(gcfg.get("api_key"))
    return keys


def sync_api_keys(gcfg, keys):
    cleaned = parse_api_keys(keys)
    gcfg["api_keys"] = cleaned
    gcfg["api_key"] = cleaned[0] if cleaned else ""
    return cleaned


def add_api_keys(gcfg, raw):
    existing = get_api_keys(gcfg)
    incoming = parse_api_keys(raw)
    seen = set(existing)
    added = 0
    for k in incoming:
        if k not in seen:
            existing.append(k)
            seen.add(k)
            added += 1
    total = sync_api_keys(gcfg, existing)
    return added, total


def remove_api_key(gcfg, index):
    existing = get_api_keys(gcfg)
    if index < 0 or index >= len(existing):
        raise ValueError("Vị trí API key không hợp lệ")
    existing.pop(index)
    return sync_api_keys(gcfg, existing)


class GeminiKeyPool:
    """Thread-safe pool of Gemini API keys supporting parallel execution and automatic failover."""

    def __init__(self, keys, on_switch=None):
        self.keys = parse_api_keys(keys)
        self._lock = threading.RLock()
        self._states = {k: {"status": "standby", "error": "", "done": 0} for k in self.keys}
        self._windows = {k: [] for k in self.keys}
        self._rr = 0
        self._active_idx = 0 if self.keys else None
        self._on_switch = on_switch

    def add_keys(self, raw):
        incoming = parse_api_keys(raw)
        if not incoming:
            return []
        with self._lock:
            added = []
            for k in incoming:
                if k not in self._states:
                    self.keys.append(k)
                    self._states[k] = {"status": "standby", "error": "", "done": 0}
                    self._windows[k] = []
                    added.append(k)
            if self._active_idx is None and self.keys:
                self._active_idx = 0
            return added

    def healthy_count(self):
        with self._lock:
            return sum(1 for k in self.keys if self._states[k]["status"] != "error")

    def is_healthy(self, key):
        with self._lock:
            st = self._states.get(key)
            return bool(st and st["status"] != "error")

    def get_active(self):
        with self._lock:
            if not self.keys:
                raise GeminiError("Chưa cấu hình API key Gemini", status=401, retryable=False, key_error=True)
            if self._active_idx is not None and self._states[self.keys[self._active_idx]]["status"] != "error":
                idx = self._active_idx
                k = self.keys[idx]
                if self._states[k]["status"] == "standby":
                    self._states[k]["status"] = "active"
                return idx, k
            for idx, k in enumerate(self.keys):
                if self._states[k]["status"] != "error":
                    self._active_idx = idx
                    if self._states[k]["status"] == "standby":
                        self._states[k]["status"] = "active"
                    return idx, k
            raise GeminiError(
                f"Tất cả {len(self.keys)} API key Gemini đều lỗi / hết hạn mức.",
                status=401,
                retryable=False,
                key_error=True,
            )

    def reserve_key(self, est_tokens=15000, pace_window=62.0, tpm_limit=90000, cancel_check=None, on_wait=None):
        """Pick the least-loaded healthy key (round-robin tie-break) with TPM headroom and reserve a slot."""
        while True:
            if cancel_check and cancel_check():
                raise CancelledError()
            wait_s = 0.0
            wait_idx = None
            wait_key = ""
            with self._lock:
                if not self.keys:
                    raise GeminiError("Chưa cấu hình API key Gemini", status=401, retryable=False, key_error=True)
                healthy = [(i, k) for i, k in enumerate(self.keys) if self._states[k]["status"] != "error"]
                if not healthy:
                    raise GeminiError(
                        f"Tất cả {len(self.keys)} API key Gemini đều lỗi / hết hạn mức.",
                        status=401,
                        retryable=False,
                        key_error=True,
                    )
                now_m = time.monotonic()
                for _, k in healthy:
                    win = self._windows[k]
                    win[:] = [(ts, tok) for ts, tok in win if now_m - ts < pace_window]

                rotated = [item for item in healthy if item[0] >= self._rr] + [item for item in healthy if item[0] < self._rr]
                best_idx, best_key = min(rotated, key=lambda item: sum(tok for _, tok in self._windows[item[1]]))
                best_win = self._windows[best_key]
                used = sum(tok for _, tok in best_win)
                if not best_win or used + est_tokens <= tpm_limit:
                    slot = [now_m, est_tokens]
                    best_win.append(slot)
                    self._rr = (best_idx + 1) % len(self.keys)
                    self._active_idx = best_idx
                    if self._states[best_key]["status"] == "standby":
                        self._states[best_key]["status"] = "active"
                    return best_idx, best_key, slot

                earliest = None
                for idx, k in rotated:
                    win = self._windows[k]
                    if not win:
                        continue
                    w = max(0.5, pace_window - (now_m - win[0][0]) + 0.3)
                    if earliest is None or w < earliest:
                        earliest = w
                        wait_idx = idx
                        wait_key = k
                wait_s = earliest if earliest is not None else 1.0

            if on_wait and wait_idx is not None:
                on_wait(wait_s, wait_idx, mask_api_key(wait_key))
            _sleep_cancel(min(1.0, wait_s), cancel_check)

    def update_slot(self, key, slot, actual_tokens):
        with self._lock:
            if slot is not None:
                slot[0] = time.monotonic()
                slot[1] = max(slot[1], int(actual_tokens or 0))

    def mark_ok(self, key):
        with self._lock:
            st = self._states.get(key)
            if not st or st["status"] == "error":
                return
            st["done"] = st.get("done", 0) + 1
            st["status"] = "active"
            st["error"] = ""

    def mark_failed(self, key, reason):
        cb_args = None
        has_more = False
        with self._lock:
            st = self._states.get(key)
            if st is None:
                return any(s["status"] != "error" for s in self._states.values())
            old_idx = self.keys.index(key) if key in self.keys else 0
            already_error = st["status"] == "error"
            st["status"] = "error"
            st["error"] = str(reason)[:240]
            self._windows[key] = []

            next_idx = None
            for idx, k in enumerate(self.keys):
                if self._states[k]["status"] != "error":
                    next_idx = idx
                    break
            has_more = next_idx is not None

            if not already_error and next_idx is not None:
                new_key = self.keys[next_idx]
                if self._states[new_key]["status"] == "standby":
                    self._states[new_key]["status"] = "active"
                if self._on_switch:
                    cb_args = (old_idx, mask_api_key(key), str(reason), next_idx, mask_api_key(new_key))

            if self._active_idx is None or self._states[self.keys[self._active_idx]]["status"] == "error":
                self._active_idx = next_idx

        if cb_args:
            try:
                self._on_switch(*cb_args)
            except Exception:
                pass
        return has_more

    def snapshot(self):
        with self._lock:
            out = []
            for i, k in enumerate(self.keys):
                st = self._states[k]
                out.append({
                    "index": i,
                    "mask": mask_api_key(k),
                    "tail": k[-4:],
                    "status": st["status"],
                    "error": st["error"],
                    "done": st.get("done", 0),
                })
            return out


def build_custom_vocabulary(app_dir, cfg, code, use_glossary=True):
    """Build up to 1,000 unique terms from vocab/, glossary/, and term_fixes."""
    app_dir = Path(app_dir)
    candidates = []

    vocab_file = app_dir / "vocab" / f"{code}.txt"
    if vocab_file.is_file():
        text = vocab_file.read_text(encoding="utf-8")
        # Split on comma, semicolon, newline, or sentence-ending period (preserving Node.js, C4.5)
        for part in re.split(r"[,;\n]+|\.(?=\s|$)", text):
            candidates.append(part)

    if use_glossary:
        for gpath in (app_dir / "glossary" / f"{code}.txt", app_dir / "glossary" / "_chung.txt"):
            if not gpath.is_file():
                continue
            for line in gpath.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                fr_side = s.split("=", 1)[0].strip()
                candidates.append(fr_side)

        for val in (cfg.get("term_fixes") or {}).values():
            candidates.append(str(val))
        for val in ((cfg.get("subject_term_fixes") or {}).get(code) or {}).values():
            candidates.append(str(val))

    seen = set()
    out = []
    for raw in candidates:
        term = re.sub(r"\s+", " ", str(raw or "")).strip(" \t\r\n.,;:")
        if len(term) < 2:
            continue
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
        if len(out) >= 1000:
            break
    return out


def probe_duration(path, ffprobe_bin="ffprobe"):
    try:
        out = subprocess.run(
            [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        return float(out)
    except Exception:
        pass
    try:
        out = subprocess.run(["afinfo", str(path)], capture_output=True, text=True, timeout=30).stdout
        m = re.search(r"estimated duration:\s*([\d.]+)", out)
        return float(m.group(1)) if m else None
    except Exception:
        return None


def split_audio_for_gemini(src_path, work_dir, chunk_minutes, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
                           start=None, end=None, prefix="src0"):
    """Transcode source audio to compact mono MP3 chunks <= chunk_minutes each."""
    src_path = Path(src_path)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    total_dur = probe_duration(src_path, ffprobe_bin)
    s0 = float(start or 0.0)
    e0 = float(end) if end else total_dur
    chunk_sec = int(chunk_minutes) * 60 if chunk_minutes and int(chunk_minutes) > 0 else None

    chunks = []
    if not chunk_sec or not e0 or (e0 - s0) <= chunk_sec:
        out_mp3 = work_dir / f"{prefix}_part000.mp3"
        cmd = [ffmpeg_bin, "-nostdin", "-v", "error", "-y"]
        if s0 > 0:
            cmd += ["-ss", f"{s0:.3f}"]
        if end:
            cmd += ["-to", f"{float(end):.3f}"]
        cmd += ["-i", str(src_path), "-vn", "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame", "-q:a", "4", str(out_mp3)]
        subprocess.run(cmd, check=True, capture_output=True)
        dur = probe_duration(out_mp3, ffprobe_bin) or max(1.0, (e0 or 0.0) - s0)
        chunks.append({"path": out_mp3, "offset": 0.0, "duration": dur})
        return chunks

    idx = 0
    t = s0
    rel_offset = 0.0
    while t < e0 - 0.5:
        t_end = min(e0, t + chunk_sec)
        span = t_end - t
        out_mp3 = work_dir / f"{prefix}_part{idx:03d}.mp3"
        cmd = [
            ffmpeg_bin, "-nostdin", "-v", "error", "-y",
            "-ss", f"{t:.3f}", "-t", f"{span:.3f}",
            "-i", str(src_path),
            "-vn", "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame", "-q:a", "4",
            str(out_mp3),
        ]
        subprocess.run(cmd, check=True, capture_output=True)
        dur = probe_duration(out_mp3, ffprobe_bin) or span
        chunks.append({"path": out_mp3, "offset": rel_offset, "duration": dur})
        rel_offset += dur
        t = t_end
        idx += 1
    return chunks


def upload_file(audio_path, api_key, cancel_check=None):
    audio_path = Path(audio_path)
    audio_bytes = audio_path.read_bytes()
    start_headers = {
        "x-goog-api-key": api_key,
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(len(audio_bytes)),
        "X-Goog-Upload-Header-Content-Type": "audio/mp3",
        "Content-Type": "application/json",
    }
    start_body = json.dumps({"file": {"display_name": audio_path.name}}).encode("utf-8")
    _, resp_headers, _ = _http_req(
        f"{BASE_URL}/upload/v1beta/files",
        method="POST",
        headers=start_headers,
        data=start_body,
        timeout=120,
    )
    upload_url = next((v for k, v in resp_headers.items() if k.lower() == "x-goog-upload-url"), None)
    if not upload_url:
        raise GeminiError("Files API không trả về x-goog-upload-url", retryable=True)

    up_headers = {
        "Content-Length": str(len(audio_bytes)),
        "X-Goog-Upload-Offset": "0",
        "X-Goog-Upload-Command": "upload, finalize",
    }
    _, _, raw = _http_req(upload_url, method="POST", headers=up_headers, data=audio_bytes, timeout=300)
    info = json.loads(raw.decode("utf-8"))
    fobj = info.get("file", info)
    file_uri = fobj["uri"]
    file_name = fobj["name"]
    state = fobj.get("state")

    t0 = time.monotonic()
    while state and state != "ACTIVE":
        if state == "FAILED":
            raise GeminiError(f"File processing failed: {info}", retryable=True)
        if time.monotonic() - t0 > 120:
            raise GeminiError(f"Timeout chờ file ACTIVE (state={state})", retryable=True)
        _sleep_cancel(1.5, cancel_check)
        _, _, raw_poll = _http_req(
            f"{BASE_URL}/v1beta/{file_name}",
            method="GET",
            headers={"x-goog-api-key": api_key},
            timeout=60,
        )
        fobj = json.loads(raw_poll.decode("utf-8"))
        state = fobj.get("state")
    return file_uri, file_name


def delete_file(file_name, api_key):
    if not file_name:
        return
    try:
        _http_req(
            f"{BASE_URL}/v1beta/{file_name}",
            method="DELETE",
            headers={"x-goog-api-key": api_key},
            timeout=30,
        )
    except Exception:
        pass


def _parse_offset(val):
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        m = re.match(r"^\s*([\d.]+)", val)
        if m:
            return float(m.group(1))
    return 0.0


def annotations_to_segments(resp_json, base_offset, src_index):
    """Convert Interactions API steps/annotations into minute-friendly StudyTranscriber segments."""
    segments = []
    for step in resp_json.get("steps") or []:
        for block in step.get("content") or []:
            text = block.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            anns = [
                a for a in (block.get("annotations") or [])
                if isinstance(a, dict) and isinstance(a.get("start_index"), int) and "start_offset" in a
            ]
            if not anns:
                segments.append({"start": float(base_offset), "text": text.strip(), "src": src_index})
                continue

            anns.sort(key=lambda a: a["start_index"])
            raw_bytes = text.encode("utf-8")
            seg_byte_start = 0
            seg_start_sec = float(base_offset) + _parse_offset(anns[0]["start_offset"])
            cur_min = int(seg_start_sec // 60)

            for i, ann in enumerate(anns):
                w_sec = float(base_offset) + _parse_offset(ann["start_offset"])
                w_min = int(w_sec // 60)
                w_start_idx = ann["start_index"]
                next_start_idx = anns[i + 1]["start_index"] if i + 1 < len(anns) else len(raw_bytes)

                if w_min != cur_min and w_start_idx > seg_byte_start:
                    piece = raw_bytes[seg_byte_start:w_start_idx].decode("utf-8", errors="replace").strip()
                    if piece:
                        segments.append({"start": seg_start_sec, "text": piece, "src": src_index})
                    seg_byte_start = w_start_idx
                    seg_start_sec = w_sec
                    cur_min = w_min

                tail = raw_bytes[ann.get("end_index", w_start_idx):next_start_idx]
                if i + 1 < len(anns) and any(ch in tail for ch in (b".", b"?", b"!")):
                    piece = raw_bytes[seg_byte_start:next_start_idx].decode("utf-8", errors="replace").strip()
                    if piece:
                        segments.append({"start": seg_start_sec, "text": piece, "src": src_index})
                    seg_byte_start = next_start_idx
                    seg_start_sec = float(base_offset) + _parse_offset(anns[i + 1]["start_offset"])
                    cur_min = int(seg_start_sec // 60)

            if seg_byte_start < len(raw_bytes):
                piece = raw_bytes[seg_byte_start:].decode("utf-8", errors="replace").strip()
                if piece:
                    segments.append({"start": seg_start_sec, "text": piece, "src": src_index})

    if not segments and isinstance(resp_json.get("output_text"), str) and resp_json["output_text"].strip():
        segments.append({"start": float(base_offset), "text": resp_json["output_text"].strip(), "src": src_index})
    return segments


def test_api_key(api_key, model=DEFAULT_MODEL):
    key = (api_key or "").strip()
    if not key:
        raise ValueError("Chưa nhập API key Gemini")
    try:
        _, _, raw = _http_req(
            f"{BASE_URL}/v1beta/models/{model}",
            method="GET",
            headers={"x-goog-api-key": key},
            timeout=30,
        )
        info = json.loads(raw.decode("utf-8"))
        return {"ok": True, "name": info.get("name", f"models/{model}"), "display_name": info.get("displayName", model)}
    except GeminiError as e:
        raise ValueError(str(e)) from e


def transcribe_chunk_gemini(chunk_path, base_offset, src_index, api_key=None, custom_vocab=None,
                            language_codes=("fr-FR",), mode_type="verbatim", model=DEFAULT_MODEL,
                            cancel_check=None, status_cb=None, max_retries=None, key_pool=None,
                            preferred_key=None):
    """Upload one MP3 chunk, call Gemini Transcribe 1 with persistent retry (when max_retries is None), and return (segments, usage_dict)."""
    if cancel_check and cancel_check():
        raise CancelledError()

    file_uri = None
    file_name = None
    uploaded_with_key = None
    active_key = (api_key or "").strip() if api_key else None
    active_key_idx = 0 if active_key else None
    retries_used = 0
    attempt = 0
    try:
        while max_retries is None or attempt <= max_retries:
            if cancel_check and cancel_check():
                raise CancelledError()
            if preferred_key is not None and (key_pool is None or key_pool.is_healthy(preferred_key[1])):
                active_key_idx, active_key = preferred_key
            elif key_pool is not None:
                active_key_idx, active_key, _ = key_pool.reserve_key(cancel_check=cancel_check)
            elif not active_key:
                raise GeminiError("Chưa cấu hình API key Gemini", status=401, retryable=False, key_error=True)

            if status_cb and active_key:
                status_cb(f"key:{active_key_idx if active_key_idx is not None else 0}:{mask_api_key(active_key)}")

            if file_uri and uploaded_with_key and uploaded_with_key != active_key:
                delete_file(file_name, uploaded_with_key)
                file_uri = None
                file_name = None
                uploaded_with_key = None

            try:
                if not file_uri:
                    if status_cb:
                        status_cb("uploading")
                    file_uri, file_name = upload_file(chunk_path, active_key, cancel_check=cancel_check)
                    uploaded_with_key = active_key

                mode_cfg = {"type": "smart"} if mode_type == "smart" else {
                    "type": "verbatim",
                    "timestamp_granularities": ["word"],
                }
                tx_cfg = {"mode": mode_cfg}
                if language_codes:
                    tx_cfg["language_codes"] = list(language_codes)
                if custom_vocab:
                    tx_cfg["custom_vocabulary"] = list(custom_vocab)[:1000]

                payload = {
                    "model": model or DEFAULT_MODEL,
                    "input": [{"type": "audio", "uri": file_uri, "mime_type": "audio/mp3"}],
                    "generation_config": {"transcription_config": tx_cfg},
                }
                if status_cb:
                    status_cb("transcribing")
                _, _, raw = _http_req(
                    f"{BASE_URL}/v1beta/interactions",
                    method="POST",
                    headers={"x-goog-api-key": active_key, "Content-Type": "application/json"},
                    data=json.dumps(payload).encode("utf-8"),
                    timeout=600,
                )
                resp_json = json.loads(raw.decode("utf-8"))
                segs = annotations_to_segments(resp_json, base_offset, src_index)
                usage = resp_json.get("usage") or {}
                usage_out = {
                    "input_tokens": int(usage.get("total_input_tokens") or 0),
                    "output_tokens": int(usage.get("total_output_tokens") or 0),
                    "retries": retries_used,
                    "key_index": active_key_idx,
                    "key_mask": mask_api_key(active_key),
                }
                if key_pool is not None:
                    key_pool.mark_ok(active_key)
                return segs, usage_out
            except CancelledError:
                raise
            except GeminiError as e:
                if e.key_error and key_pool is not None:
                    delete_file(file_name, uploaded_with_key or active_key)
                    file_uri = None
                    file_name = None
                    uploaded_with_key = None
                    preferred_key = None
                    has_more = key_pool.mark_failed(active_key, str(e))
                    if has_more:
                        if status_cb:
                            status_cb(f"switch_key:{mask_api_key(active_key)}")
                        continue
                    raise GeminiError(
                        f"Tất cả {len(key_pool.keys)} API key Gemini đều lỗi / hết hạn mức. Lỗi cuối: {e}",
                        status=e.status,
                        retryable=False,
                        key_error=True,
                    ) from e
                if not e.retryable or (max_retries is not None and attempt >= max_retries):
                    raise
                retries_used += 1
                delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)] + random.uniform(0.0, 1.5)
                attempt += 1
                if status_cb:
                    status_cb(f"retry:{delay:.0f}s:{e.status or 'net'}")
                _sleep_cancel(delay, cancel_check)
                # If upload itself failed or expired, reset file_uri for re-upload
                if e.status in (400, 404) or not file_uri:
                    delete_file(file_name, uploaded_with_key or active_key)
                    file_uri = None
                    file_name = None
                    uploaded_with_key = None
    finally:
        if file_name and (uploaded_with_key or active_key):
            delete_file(file_name, uploaded_with_key or active_key)
