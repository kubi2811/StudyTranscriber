#!/usr/bin/env python3
"""StudyTranscriber: local web app that turns lecture recordings into French transcripts
saved in M1 Doc/<subject>/<CM|TD>/.

Start with "Mở StudyTranscriber.command" (or: venv/bin/python app/server.py), then open
http://127.0.0.1:8765. Everything runs on this Mac; nothing is uploaded anywhere.
"""
import concurrent.futures
import html
import json
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import unicodedata
import uuid
import wave
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import backfill
import gemini_transcribe
import translate

APP = Path(__file__).resolve().parent.parent
HOME = Path.home()
CONFIG_PATH = APP / "config.json"
STATE_PATH = APP / "state.json"
STATIC = APP / "app" / "static"
SR = 16000

DEFAULT_CONFIG = {
    "port": 8765,
    "docs_root": str(HOME / "Documents/StudyTranscriber_Output"),
    "voice_memos": str(HOME / "Library/Mobile Documents/com~apple~CloudDocs/Voice Memos"),
    "videos": str(HOME / "Movies"),   # nơi OBS lưu video
    "model": str(HOME / "Models/whisper-large-v3-mlx"),
    "engine": "gemini",
    "gemini": {
        "api_key": "",
        "api_keys": [],
        "model": "gemini-transcribe-1",
        "chunk_minutes": 10,
        "use_glossary": True,
        "mode": "verbatim",
        "tpm_pace_seconds": 62,
        "backfill_parallel": 3,
    },
    "translate": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "api_key": "",
        "use_gemini_keys": True,
        "model": "gemini-3.8-flash",
        "flavor": "google",
        "chunk_words": 1100,
        "bilingual": True,
        "parallel": 3,
        "rpm": 5,
        "retry_seconds": 5,
        "models_seen": ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-pro-preview"],
    },
    "chunk_seconds": 150,
    "auto_queue_new_memos": False,
    "term_fixes": {},
    "subject_term_fixes": {},
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            gem = loaded.pop("gemini", None)
            cfg.update(loaded)
            if isinstance(gem, dict):
                cfg["gemini"].update(gem)
        except json.JSONDecodeError:
            pass
    gemini_transcribe.sync_api_keys(cfg["gemini"], gemini_transcribe.get_api_keys(cfg["gemini"]))
    save_config(cfg)
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


CFG = load_config()
JOBS = {}
MEMO_SEEN = set()          # "name|size" of memos the auto-watcher must not queue again
LOCK = threading.RLock()
WAKE = threading.Event()


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- subjects & naming

SUBJECT_RE = re.compile(r"^([A-Z]{2,}[0-9]*)\s*-\s*(.+)$")


def list_subjects():
    root = Path(CFG["docs_root"])
    out = []
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if not d.is_dir():
                continue
            m = SUBJECT_RE.match(unicodedata.normalize("NFC", d.name))
            if m:
                out.append({"code": m.group(1), "name": m.group(2), "dir": d.name})
    return out


def subject_by_code(code):
    return next((s for s in list_subjects() if s["code"] == code), None)


def is_under(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def guess_meta(filename, file_dt, subjects):
    """Read subject code, CM/TD + number, part A/B and date out of a recording's file name."""
    stem = unicodedata.normalize("NFC", Path(filename).stem)
    rest = stem.upper()
    g = {"code": None, "type": "CM", "num": None, "part": None, "date": None, "date_guessed": True}
    for s in subjects:
        pat = rf"(?<![A-Z0-9]){re.escape(s['code'])}(?![0-9])"
        if re.search(pat, rest):
            g["code"] = s["code"]
            rest = re.sub(pat, " ", rest)
            break
    # the date goes first so "CM MIF01 01-09" doesn't read the day as the session number
    iso = re.search(r"(?<!\d)(20\d{2})-(\d{2})-(\d{2})(?:\s+\d{2}-\d{2}-\d{2})?(?!\d)", rest)   # tên file OBS
    dm = None if iso else re.search(r"(?<!\d)(\d{1,2})[-./_](\d{1,2})(?:[-./_](\d{2,4}))?(?!\d)", rest)
    if iso:
        try:
            g["date"], g["date_guessed"] = date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3))).isoformat(), False
        except ValueError:
            pass
        rest = rest[:iso.start()] + " " + rest[iso.end():]
    if dm:
        day, month, yr = int(dm.group(1)), int(dm.group(2)), dm.group(3)
        year = (2000 + int(yr) if len(yr) == 2 else int(yr)) if yr else file_dt.year
        try:
            d = date(year, month, day)
            if not yr and d > file_dt.date() + timedelta(days=31):
                d = date(year - 1, month, day)
            g["date"], g["date_guessed"] = d.isoformat(), False
        except ValueError:
            pass
        rest = rest[:dm.start()] + " " + rest[dm.end():]
    m = re.search(r"(?<![A-Z])(CM|TD|TP)(?:\s*-?\s*0*(\d{1,2}))?(?![\d.\-/_])", rest)
    if m:
        g["type"] = m.group(1)
        g["num"] = int(m.group(2)) if m.group(2) else None
        rest = rest[:m.start()] + " " + rest[m.end():]
    pm = re.search(r"(?<![A-Z0-9])([AB])(?![A-Z0-9])", rest)
    if pm:
        g["part"] = pm.group(1)
    if not g["date"]:
        g["date"] = file_dt.date().isoformat()
    return g


def sanitize_stem(name):
    s = re.sub(r'[\\/:*?"<>|]+', "_", str(name or "")).strip(" .")
    s = re.sub(r"\s+", " ", s)
    return s or f"transcript_{date.today().isoformat()}"


def target_folder(meta):
    if meta.get("folder"):
        return Path(meta["folder"])
    code = meta.get("code")
    subj = subject_by_code(code) if code else None
    if subj:
        base = Path(CFG["docs_root"]) / subj["dir"] / ("TD" if meta.get("type") in ("TD", "TP") else "CM")
        if meta.get("num"):
            for name in (f"{meta['type']}{int(meta['num']):02d}", f"{meta['type']}{int(meta['num'])}"):
                if (base / name).is_dir():
                    return base / name
        return base
    return Path(CFG["docs_root"])


def list_folders(code):
    """The subject folder and its sub-folders (3 levels), for the "Lưu vào" picker."""
    subj = subject_by_code(code) if code else None
    if not subj:
        return []
    root = Path(CFG["docs_root"]) / subj["dir"]
    found = {root}
    for pattern in ("*", "*/*", "*/*/*"):
        found |= {p for p in root.glob(pattern)
                  if p.is_dir() and not any(part.startswith(".") for part in p.relative_to(root).parts)}
    return [{"path": str(p), "rel": "" if p == root else str(p.relative_to(root))} for p in sorted(found)]


def clean_folder(value):
    """Accept any existing folder, or one under HOME / docs_root (created on demand)."""
    if not value:
        return None
    path = Path(value).expanduser().resolve()
    if path.is_dir() or is_under(path, CFG["docs_root"]) or is_under(path, HOME):
        return str(path)
    raise ValueError(f"Thư mục không tồn tại: {value}")


def target_stem(meta):
    if str(meta.get("custom_name") or "").strip():
        return sanitize_stem(meta["custom_name"])
    if meta.get("code"):
        stem = f"{meta['code']}_{meta.get('type') or 'CM'}"
        if meta.get("num"):
            stem += f"{int(meta['num']):02d}"
        if meta.get("date"):
            stem += f"_{meta['date']}"
        return sanitize_stem(stem)
    return sanitize_stem(meta.get("fallback_stem") or "")


def reserve_output(meta, taken=None, exclude_job=None):
    """First free <stem>.md in the target folder, skipping names already used by files or queued jobs."""
    folder, base = target_folder(meta), target_stem(meta)
    busy = set(taken or ())
    with LOCK:
        busy |= {j["out_md"] for j in JOBS.values()
                 if j["status"] in ("queued", "running") and j["id"] != exclude_job}
    k = 1
    while True:
        stem = base if k == 1 else f"{base}_v{k}"
        md = folder / f"{stem}.md"
        if not md.exists() and not md.with_suffix(".docx").exists() and str(md) not in busy:
            return md, k > 1
        k += 1


def rel_to_docs(path):
    root = Path(CFG["docs_root"])
    try:
        return str(Path(path).relative_to(root.parent))
    except ValueError:
        return str(path)


# ---------------------------------------------------------------- audio helpers

_duration_cache = {}


VIDEO_EXTS = (".mov", ".mp4", ".m4v", ".mkv", ".webm")


def ffmpeg_tool(name):
    """Double-clicking the app gives a short PATH, so also look in Homebrew's folder."""
    return shutil.which(name) or f"/opt/homebrew/bin/{name}"


def audio_duration(path):
    p = Path(path)
    st = p.stat()
    key = (str(p), st.st_size, st.st_mtime)
    if key not in _duration_cache:
        try:
            out = subprocess.run(["afinfo", str(p)], capture_output=True, text=True, timeout=30).stdout
            m = re.search(r"estimated duration:\s*([\d.]+)", out)
            _duration_cache[key] = float(m.group(1)) if m else None
        except (subprocess.SubprocessError, OSError):
            _duration_cache[key] = None
        if _duration_cache[key] is None and p.suffix.lower() in VIDEO_EXTS:   # afinfo không đọc được .mkv/.webm
            try:
                out = subprocess.run([ffmpeg_tool("ffprobe"), "-v", "error", "-show_entries", "format=duration",
                                      "-of", "csv=p=0", str(p)], capture_output=True, text=True, timeout=30).stdout
                _duration_cache[key] = float(out.strip())
            except (subprocess.SubprocessError, OSError, ValueError):
                pass
    return _duration_cache[key]


def load_audio(src, work, start=None, end=None):
    """start/end (seconds) keep only that part of the recording, e.g. one session out of a long video."""
    import numpy as np
    wav = work / "tmp.wav"
    if start or end or Path(src).suffix.lower() in (".mkv", ".webm"):
        cmd = [ffmpeg_tool("ffmpeg"), "-nostdin", "-v", "error", "-y"]
        if start:
            cmd += ["-ss", str(start)]
        if end:
            cmd += ["-to", str(end)]
        cmd += ["-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)]
        subprocess.run(cmd, check=True, capture_output=True)
    else:
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(src), str(wav)],
                       check=True, capture_output=True)
    with wave.open(str(wav), "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    wav.unlink()
    return audio


def cut_points(audio, target_sec):
    """Split points about every target_sec, moved to the quietest 0.4 s nearby so words aren't cut."""
    import numpy as np
    n, win, search = len(audio), int(0.4 * SR), int(15 * SR)
    cuts = [0]
    while n - cuts[-1] > target_sec * SR * 1.3:
        centre = cuts[-1] + target_sec * SR
        lo, hi = max(cuts[-1] + 10 * SR, centre - search), min(n - win, centre + search)
        starts = np.arange(lo, hi, win // 4)
        if len(starts) == 0:
            cuts.append(centre)
            continue
        energy = [float(np.mean(audio[s:s + win] ** 2)) for s in starts]
        cuts.append(int(starts[int(np.argmin(energy))] + win // 2))
    cuts.append(n)
    return cuts


# ---------------------------------------------------------------- transcription

# Whisper invents these on silence or noise (seen in the MIF04 recordings)
HALLUCINATION = re.compile(
    r"^\s*(merci( beaucoup| à tous)?( pour votre (soutien|attention))?|sous-titr\w*.*|abonnez-vous.*)?[\s.!…]*$",
    re.IGNORECASE)


def build_prompt(meta):
    subj = subject_by_code(meta["code"])
    prompt = f"Cours {meta['code']} – {subj['name']}, Master informatique, Université Lyon 1."
    vocab = APP / "vocab" / f"{meta['code']}.txt"
    if vocab.exists():
        prompt += " " + vocab.read_text(encoding="utf-8").strip()
    return prompt[:900]


def apply_fixes(text, code):
    fixes = dict(CFG.get("term_fixes", {}))
    fixes.update(CFG.get("subject_term_fixes", {}).get(code, {}))
    for wrong, right in fixes.items():
        text = re.sub(rf"(?<!\w){re.escape(wrong)}(?!\w)", right, text, flags=re.IGNORECASE)
    return text


def clean_segments(raw, offset, src_index, previous):
    kept = []
    last = previous[-1]["text"] if previous else None
    for seg in raw:
        text = seg["text"].strip()
        if not text or HALLUCINATION.match(text):
            continue
        if seg.get("no_speech_prob", 0) > 0.6 and seg.get("avg_logprob", 0) < -0.8:
            continue
        if seg.get("compression_ratio", 0) > 2.6 or text == last:   # repetition loops
            continue
        kept.append({"start": seg["start"] + offset, "text": text, "src": src_index})
        last = text
    return kept


def transcribe_chunk(audio, prompt):
    import mlx_whisper  # imported lazily so the web page starts instantly
    return mlx_whisper.transcribe(audio, path_or_hf_repo=CFG["model"], language="fr", task="transcribe",
                                  initial_prompt=prompt, condition_on_previous_text=False, verbose=None)


def fmt_clock(sec):
    return f"{int(sec // 60):02d}:{int(sec % 60):02d}"


def render_markdown(job, segments, final):
    meta = job["meta"]
    code = meta.get("code") or ""
    subj = subject_by_code(code) if code else None
    if code:
        title = f"{meta.get('type') or 'CM'}{int(meta['num']):02d}" if meta.get("num") else (meta.get("type") or "CM")
        heading = f"# {code} – {subj['name'] if subj else ''} · {title}"
    else:
        heading = f"# {meta.get('custom_name') or Path(job['out_md']).stem}"
    sources = ", ".join(f"`{s['name']}` ({round((s.get('duration') or 0) / 60)} min)" for s in job["sources"])
    engine_label = "Gemini Transcribe 1 (API Google)" if job.get("engine") == "gemini" else "Whisper large-v3 (sur ce Mac)"
    lines = [heading, "",
             f"- Date : {meta.get('date') or date.today().isoformat()}",
             f"- Enregistrement(s) : {sources}",
             f"- Retranscription automatique : {engine_label}, le {datetime.now():%d/%m/%Y à %H:%M}",
             "- **Non relue** : les termes techniques et les chiffres peuvent contenir des erreurs."]
    if not final:
        lines.append("- *Version provisoire : la retranscription est encore en cours.*")
    lines += ["", "---", ""]
    minute, para, src = None, [], None
    for seg in sorted(segments, key=lambda s: s["start"]):
        if seg["src"] != src and len(job["sources"]) > 1:
            if para:
                lines += [f"`[{minute:02d}:00]` " + " ".join(para), ""]
                para = []
            src = seg["src"]
            lines += [f"*— Fichier {src + 1}/{len(job['sources'])} : {job['sources'][src]['name']} —*", ""]
        m = int(seg["start"] // 60)
        if m != minute and para:
            lines += [f"`[{minute:02d}:00]` " + " ".join(para), ""]
            para = []
        minute = m
        para.append(seg["text"])
    if para:
        lines += [f"`[{minute:02d}:00]` " + " ".join(para), ""]
    return apply_fixes("\n".join(lines), meta["code"])


def markdown_to_docx(md_text, docx_path):
    def inline(t):
        t = html.escape(t, quote=False)
        t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
        t = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", t)
        return re.sub(r"\*([^*]+)\*", r"<i>\1</i>", t)

    out, in_list = [], False
    for line in md_text.splitlines():
        if line.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(line[2:])}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if line.startswith("# "):
            out.append(f"<h1>{inline(line[2:])}</h1>")
        elif line.strip() == "---":
            out.append("<hr/>")
        elif line.strip():
            out.append(f"<p>{inline(line)}</p>")
    if in_list:
        out.append("</ul>")
    tmp = docx_path.with_suffix(".tmp.html")
    tmp.write_text('<html><head><meta charset="utf-8"><style>body{font-family:Calibri,Arial;font-size:11pt}'
                   'code{font-family:Menlo;color:#555}</style></head><body>' + "\n".join(out) + "</body></html>",
                   encoding="utf-8")
    try:
        subprocess.run(["textutil", "-convert", "docx", "-output", str(docx_path), str(tmp)],
                       check=True, capture_output=True)
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------- jobs

def save_state():
    with LOCK:
        data = {"jobs": list(JOBS.values()), "memo_seen": sorted(MEMO_SEEN)}
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_PATH)


def load_state():
    if not STATE_PATH.exists():
        return
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return
    for job in data.get("jobs", []):
        if job["status"] == "running":
            job.update(status="queued", stage="Đang chờ (chạy lại sau khi app khởi động lại)", progress=0)
        job.pop("cancel", None)
        JOBS[job["id"]] = job
    MEMO_SEEN.update(data.get("memo_seen", []))


def update(job, **fields):
    with LOCK:
        job.update(fields)
    save_state()


def create_jobs(items):
    created, taken = [], set()
    with LOCK:
        for it in items:
            if not it.get("sources"):
                raise ValueError("Thiếu file ghi âm")
            sources = []
            for p in it["sources"]:
                path = Path(p).resolve()
                if not path.is_file() or not (is_under(path, CFG["voice_memos"]) or is_under(path, APP / "inbox")
                                              or is_under(path, HOME)
                                              or (is_under(path, CFG["videos"]) and path.suffix.lower() in VIDEO_EXTS)):
                    raise ValueError(f"Không đọc được file: {p}")
                source = {"path": str(path), "name": path.name, "size": path.stat().st_size,
                          "duration": audio_duration(path)}
                start, end = float(it.get("start") or 0), float(it.get("end") or 0)
                if start or end:   # chỉ chép một đoạn của file
                    source.update(start=start, end=end or None)
                    if source["duration"]:
                        source["duration"] = min(end or source["duration"], source["duration"]) - start
                sources.append(source)
            first_stem = Path(sources[0]["name"]).stem
            # Strip random 8-hex upload prefix if file came from inbox/
            if is_under(sources[0]["path"], APP / "inbox"):
                first_stem = re.sub(r"^[0-9a-f]{8}_", "", first_stem)
            custom_name = str(it.get("custom_name") or "").strip() or first_stem
            meta = {
                "code": str(it.get("code") or "").strip() or "",
                "type": it.get("type") or "",
                "num": int(it["num"]) if str(it.get("num") or "").strip() else None,
                "date": it.get("date") or date.today().isoformat(),
                "folder": clean_folder(it.get("folder")),
                "custom_name": custom_name,
                "fallback_stem": first_stem,
            }
            out_md, renamed = reserve_output(meta, taken)
            taken.add(str(out_md))
            job = {
                "id": uuid.uuid4().hex[:10], "created": time.time(), "sources": sources, "meta": meta,
                "engine": CFG.get("engine", "gemini"),
                "translate_after": bool(it.get("translate_after", True)),
                "out_md": str(out_md), "out_docx": str(out_md.with_suffix(".docx")), "renamed": renamed,
                "status": "queued", "stage": "Đang chờ", "progress": 0.0, "preview": [],
                "audio_sec": sum(s["duration"] or 0 for s in sources),
            }
            JOBS[job["id"]] = job
            created.append(job)
    save_state()
    WAKE.set()
    return created


def _run_job_whisper(job, work):
    audios = [load_audio(s["path"], work, s.get("start"), s.get("end")) for s in job["sources"]]
    total = sum(len(a) for a in audios) / SR
    plan, offset = [], 0.0
    for i, audio in enumerate(audios):
        cuts = cut_points(audio, CFG["chunk_seconds"])
        plan += [(i, offset, s, e) for s, e in zip(cuts, cuts[1:])]
        offset += len(audio) / SR
    prompt = build_prompt(job["meta"])
    segments, done_sec, t0 = [], 0.0, time.time()
    update(job, audio_sec=total, chunks_total=len(plan), chunks_done=0,
           stage=f"Đang nạp model và chép đoạn 1/{len(plan)}")
    for k, (i, base, s, e) in enumerate(plan):
        if job.get("cancel"):
            raise Cancelled()
        result = transcribe_chunk(audios[i][s:e], prompt)
        new = clean_segments(result["segments"], base + s / SR, i, segments)
        segments += new
        done_sec += (e - s) / SR
        elapsed = time.time() - t0
        preview = (job["preview"] + [f"[{fmt_clock(x['start'])}] {apply_fixes(x['text'], job['meta']['code'])}"
                                     for x in new])[-40:]
        (work / "partial.md").write_text(render_markdown(job, segments, final=False), encoding="utf-8")
        update(job, chunks_done=k + 1, processed_sec=done_sec, progress=min(0.98, done_sec / total),
               eta_sec=elapsed / done_sec * (total - done_sec), speed=done_sec / elapsed, preview=preview,
               stage=f"Đang chép lời · đoạn {min(k + 2, len(plan))}/{len(plan)}" if k + 1 < len(plan)
               else "Đang lưu file .md và .docx")
    return segments


def _run_job_gemini(job, work):
    gcfg = CFG.get("gemini") or {}
    keys = gemini_transcribe.get_api_keys(gcfg)
    if not keys:
        raise ValueError("Chưa cấu hình API key Gemini trong ⚙︎ Cài đặt")
    key_pool = gemini_transcribe.GeminiKeyPool(keys)
    chunk_minutes = int(gcfg.get("chunk_minutes", 10))
    use_glossary = bool(gcfg.get("use_glossary", True))
    mode_type = gcfg.get("mode", "verbatim")
    model_name = gcfg.get("model", gemini_transcribe.DEFAULT_MODEL)
    pace_window = float(gcfg.get("tpm_pace_seconds", 62))
    vocab = gemini_transcribe.build_custom_vocabulary(APP, CFG, job["meta"]["code"], use_glossary=use_glossary)

    ffmpeg_bin = ffmpeg_tool("ffmpeg")
    ffprobe_bin = ffmpeg_tool("ffprobe")
    plan, offset = [], 0.0
    for i, s in enumerate(job["sources"]):
        if job.get("cancel"):
            raise Cancelled()
        update(job, stage=f"Đang tách file {i + 1}/{len(job['sources'])} cho Gemini…")
        chunks = gemini_transcribe.split_audio_for_gemini(
            s["path"], work, chunk_minutes, ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin,
            start=s.get("start"), end=s.get("end"), prefix=f"src{i}",
        )
        for c in chunks:
            plan.append({"src": i, "path": c["path"], "offset": offset + c["offset"], "duration": c["duration"]})
        offset += sum(c["duration"] for c in chunks)

    total = sum(p["duration"] for p in plan) or 1.0
    parallel_per_key = max(1, min(6, int(gcfg.get("backfill_parallel", 3))))
    max_workers = max(1, min(12, len(plan), parallel_per_key * max(1, len(keys))))
    chunk_results = [None] * len(plan)
    done_sec = 0.0
    done_chunks = 0
    t0 = time.time()
    job_lock = threading.Lock()
    usage_total = {"input_tokens": 0, "output_tokens": 0, "retries": 0, "vocab_count": len(vocab)}
    update(job, audio_sec=total, chunks_total=len(plan), chunks_done=0, usage=usage_total,
           stage=f"Đang gửi {len(plan)} khúc lên Gemini ({max_workers} luồng · {len(keys)} key · {len(vocab)} từ khoá)")

    def _one(k, item):
        nonlocal done_sec, done_chunks
        if job.get("cancel"):
            raise Cancelled()
        cache_file = work / f"gem_chunk_{k:03d}.json"
        if cache_file.is_file():
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            new = cached["segments"]
            u = cached["usage"]
        else:
            est_tokens = int(item["duration"] * 25)
            key_idx, active_key, slot = key_pool.reserve_key(
                est_tokens,
                pace_window=pace_window,
                cancel_check=lambda: bool(job.get("cancel")),
            )

            def on_status(st, idx=k):
                st_str = str(st)
                label = None
                if st_str.startswith("retry:"):
                    label = f"Gemini tạm bận, thử lại sau {st_str.split(':')[1]} (khúc {idx + 1}/{len(plan)})…"
                elif st_str.startswith("switch_key:"):
                    label = f"API key lỗi/hết hạn mức, tự đổi sang key dự phòng (khúc {idx + 1}/{len(plan)})…"
                if label:
                    update(job, stage=label)

            try:
                new, u = gemini_transcribe.transcribe_chunk_gemini(
                    item["path"], item["offset"], item["src"], None,
                    custom_vocab=vocab, mode_type=mode_type, model=model_name,
                    cancel_check=lambda: bool(job.get("cancel")), status_cb=on_status,
                    max_retries=None, key_pool=key_pool, preferred_key=(key_idx, active_key),
                )
            except gemini_transcribe.CancelledError as exc:
                raise Cancelled() from exc

            key_pool.update_slot(active_key, slot, u.get("input_tokens") or est_tokens)
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"segments": new, "usage": u}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(cache_file)

        with job_lock:
            chunk_results[k] = new
            done_chunks += 1
            done_sec += item["duration"]
            usage_total["input_tokens"] += u.get("input_tokens", 0)
            usage_total["output_tokens"] += u.get("output_tokens", 0)
            usage_total["retries"] += u.get("retries", 0)
            ordered_segs = [seg for part in chunk_results if part for seg in part]
            elapsed = max(0.1, time.time() - t0)
            preview = [
                f"[{fmt_clock(x['start'])}] {apply_fixes(x['text'], job['meta']['code'])}"
                for x in ordered_segs[-40:]
            ]
            (work / "partial.md").write_text(render_markdown(job, ordered_segs, final=False), encoding="utf-8")
            update(
                job,
                chunks_done=done_chunks,
                processed_sec=done_sec,
                progress=min(0.98, done_sec / total),
                eta_sec=elapsed / done_sec * (total - done_sec) if done_sec > 0 else None,
                speed=done_sec / elapsed,
                preview=preview,
                usage=dict(usage_total),
                stage=(
                    f"Đang chạy {max_workers} luồng · xong {done_chunks}/{len(plan)} khúc"
                    if done_chunks < len(plan)
                    else "Đang lưu file .md và .docx"
                ),
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_one, k, item) for k, item in enumerate(plan)]
        try:
            for fut in concurrent.futures.as_completed(futures):
                fut.result()
        except Exception:
            for f in futures:
                f.cancel()
            if job.get("cancel"):
                raise Cancelled()
            raise

    return [seg for part in chunk_results if part for seg in part]


def run_job(job):
    work = APP / "work" / job["id"]
    work.mkdir(parents=True, exist_ok=True)
    # keep the Mac awake while transcribing; -w makes it exit with the app even if the app is killed
    caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    update(job, status="running", started=time.time(), stage="Đang đọc file âm thanh", progress=0.0, error=None)
    try:
        if job.get("engine") == "gemini":
            segments = _run_job_gemini(job, work)
        else:
            segments = _run_job_whisper(job, work)
        md_text = render_markdown(job, segments, final=True)
        out_md = Path(job["out_md"])
        if out_md.exists() or out_md.with_suffix(".docx").exists():   # something appeared meanwhile
            out_md, _ = reserve_output(job["meta"], exclude_job=job["id"])
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_text, encoding="utf-8")
        markdown_to_docx(md_text, out_md.with_suffix(".docx"))
        for s in job["sources"]:   # uploaded copies are no longer needed; Voice Memos originals are kept
            if is_under(s["path"], APP / "inbox"):
                Path(s["path"]).unlink(missing_ok=True)
        update(job, status="done", progress=1.0, finished=time.time(), stage="Xong", eta_sec=0,
               out_md=str(out_md), out_docx=str(out_md.with_suffix(".docx")),
               words=len(re.findall(r"\w+", md_text.split("\n---\n", 1)[-1])))
        if job.get("translate_after"):     # chép xong thì tự đưa bản chép sang hàng chờ dịch
            try:
                names = {s["code"]: s["name"] for s in list_subjects()}
                translate.create_jobs([str(out_md)], names)
                update(job, stage="Xong · đã đưa sang hàng chờ dịch")
            except Exception as exc:
                update(job, stage=f"Xong · chưa đưa sang dịch được: {exc}")
    except Cancelled:
        update(job, status="cancelled", stage="Đã huỷ", finished=time.time())
    except Exception as exc:  # show any failure on the page instead of killing the worker
        (APP / "logs").mkdir(exist_ok=True)
        with open(APP / "logs" / "errors.log", "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] job {job['id']}\n{traceback.format_exc()}")
        update(job, status="error", stage="Lỗi", error=str(exc), finished=time.time())
    finally:
        caffeinate.terminate()
        if job.get("status") == "done":
            shutil.rmtree(work, ignore_errors=True)


def worker():
    while True:
        with LOCK:
            queued = sorted((j for j in JOBS.values() if j["status"] == "queued"), key=lambda j: j["created"])
        if not queued:
            WAKE.wait(5)
            WAKE.clear()
            continue
        run_job(queued[0])


# ---------------------------------------------------------------- voice memos & auto mode

def processed_keys():
    with LOCK:
        return {f"{s['name']}|{s['size']}" for j in JOBS.values() if j["status"] == "done" for s in j["sources"]}


def list_memos():
    root = Path(CFG["voice_memos"])
    if not root.is_dir():
        return []
    subjects, done = list_subjects(), processed_keys()
    items = []
    for p in sorted(root.glob("*.m4a"), key=lambda p: p.stat().st_birthtime, reverse=True):
        st = p.stat()
        created = datetime.fromtimestamp(st.st_birthtime)
        items.append({"path": str(p), "name": p.name, "size": st.st_size,
                      "created": created.isoformat(timespec="minutes"), "duration": audio_duration(p),
                      "guess": guess_meta(p.name, created, subjects), "processed": f"{p.name}|{st.st_size}" in done})
    return items


def list_videos():
    """Video OBS: chỉ hiện để tick tay, không đưa vào chế độ tự động chép."""
    root = Path(CFG["videos"])
    if not root.is_dir():
        return []
    subjects, done = list_subjects(), processed_keys()
    files = [p for p in root.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
    items = []
    for p in sorted(files, key=lambda p: p.stat().st_birthtime, reverse=True):
        st = p.stat()
        created = datetime.fromtimestamp(st.st_birthtime)
        items.append({"path": str(p), "name": p.name, "size": st.st_size, "video": True,
                      "created": created.isoformat(timespec="minutes"), "duration": audio_duration(p),
                      "guess": guess_meta(p.name, created, subjects), "processed": f"{p.name}|{st.st_size}" in done})
    return items


def auto_watcher():
    pending = {}   # name -> size at previous pass; queue only once iCloud has finished syncing the file
    while True:
        time.sleep(60)
        if not CFG.get("auto_queue_new_memos"):
            pending.clear()
            continue
        try:
            for m in list_memos():
                key = f"{m['name']}|{m['size']}"
                if key in MEMO_SEEN or m["processed"]:
                    continue
                if pending.get(m["name"]) != m["size"]:
                    pending[m["name"]] = m["size"]
                    continue
                g = m["guess"]
                with LOCK:
                    MEMO_SEEN.add(key)
                if g["code"] and g["num"] and not g["date_guessed"]:
                    create_jobs([{"sources": [m["path"]], "code": g["code"], "type": g["type"],
                                  "num": g["num"], "date": g["date"]}])
            save_state()
        except Exception:
            traceback.print_exc()


def set_auto(enabled):
    CFG["auto_queue_new_memos"] = bool(enabled)
    save_config(CFG)
    if enabled:   # only files that arrive from now on are picked up automatically
        with LOCK:
            MEMO_SEEN.update(f"{m['name']}|{m['size']}" for m in list_memos())
        save_state()


# ---------------------------------------------------------------- HTTP

def public_state():
    with LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j["created"], reverse=True)
        jobs = [{**j, "out_md_rel": rel_to_docs(j["out_md"]), "out_docx_rel": rel_to_docs(j["out_docx"])} for j in jobs]
    g = CFG.get("gemini") or {}
    gkeys = gemini_transcribe.get_api_keys(g)
    gkey = gkeys[0] if gkeys else ""
    engine = CFG.get("engine", "whisper")
    model_ok = bool(gkeys) if engine == "gemini" else (Path(CFG["model"]) / "weights.npz").exists()
    return {"subjects": list_subjects(), "jobs": jobs,
            "settings": {
                "auto_queue_new_memos": CFG["auto_queue_new_memos"],
                "engine": engine,
                "gemini": {
                    "has_key": bool(gkeys),
                    "key_tail": gkey[-4:] if gkey else "",
                    "key_count": len(gkeys),
                    "model": g.get("model", gemini_transcribe.DEFAULT_MODEL),
                    "chunk_minutes": int(g.get("chunk_minutes", 10)),
                    "use_glossary": bool(g.get("use_glossary", True)),
                    "mode": g.get("mode", "verbatim"),
                },
            },
            "paths": {"docs_root": CFG["docs_root"], "voice_memos": CFG["voice_memos"], "model": CFG["model"]},
            "model_ok": model_ok}


class Handler(BaseHTTPRequestHandler):
    server_version = "StudyTranscriber/1.0"

    def log_message(self, *args):
        pass

    def send(self, body, ctype="application/json; charset=utf-8", code=HTTPStatus.OK):
        data = body if isinstance(body, bytes) else (
            json.dumps(body, ensure_ascii=False).encode() if not isinstance(body, str) else body.encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def fail(self, msg, code=HTTPStatus.BAD_REQUEST):
        self.send({"error": msg}, code=code)

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def trusted(self):
        # a custom header can't be sent cross-site without a preflight, which this server never grants
        if self.headers.get("X-ST") != "1":
            self.fail("forbidden", HTTPStatus.FORBIDDEN)
            return False
        return True

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            return self.send((STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            return self.send(public_state())
        if path == "/api/memos":
            return self.send(list_memos() + list_videos())
        m = re.fullmatch(r"/api/jobs/(\w+)/transcript", path)
        if m:
            job = JOBS.get(m.group(1))
            if not job:
                return self.fail("not found", HTTPStatus.NOT_FOUND)
            partial = APP / "work" / job["id"] / "partial.md"
            src = Path(job["out_md"]) if job["status"] == "done" else partial
            text = src.read_text(encoding="utf-8") if src.exists() else "(Chưa có nội dung — đoạn đầu tiên đang được chép.)"
            return self.send(text, "text/plain; charset=utf-8")
        m = re.fullmatch(r"/api/vocab/(\w+)", path)
        if m:
            f = APP / "vocab" / f"{m.group(1)}.txt"
            return self.send({"text": f.read_text(encoding="utf-8") if f.exists() else ""})
        if path == "/api/translate/state":
            return self.send(translate.public_state())
        if path == "/api/translate/files":
            with LOCK:
                extra_dirs = {str(Path(j["out_md"]).parent) for j in JOBS.values() if j.get("out_md")}
            return self.send(translate.list_transcripts(extra_dirs=extra_dirs))
        if path == "/api/backfill/state":
            return self.send(backfill.public_state())
        m = re.fullmatch(r"/api/translate/jobs/(\w+)/text", path)
        if m:
            job = translate.JOBS.get(m.group(1))
            if not job:
                return self.fail("not found", HTTPStatus.NOT_FOUND)
            partial = APP / "work" / f"dich-{job['id']}.md"
            src = Path(job["out_md"]) if job["status"] == "done" else partial
            text = src.read_text(encoding="utf-8") if src.exists() else "(Chưa có nội dung — phần đầu đang được dịch.)"
            return self.send(text, "text/plain; charset=utf-8")
        if path == "/api/folders":
            code = parse_qs(urlparse(self.path).query).get("code", [""])[0]
            return self.send(list_folders(code))
        self.fail("not found", HTTPStatus.NOT_FOUND)

    def do_PUT(self):
        if not self.trusted():
            return
        u = urlparse(self.path)
        if u.path != "/api/upload":
            return self.fail("not found", HTTPStatus.NOT_FOUND)
        name = Path(unquote(parse_qs(u.query).get("name", [""])[0])).name
        if not name.lower().endswith((".m4a", ".mp3", ".wav", ".aac", ".caf") + VIDEO_EXTS):
            return self.fail("Chỉ nhận file âm thanh hoặc video (.m4a, .mp3, .wav, .mov, .mp4…)")
        (APP / "inbox").mkdir(exist_ok=True)
        dest = APP / "inbox" / f"{uuid.uuid4().hex[:8]}_{name}"
        remaining = int(self.headers.get("Content-Length") or 0)
        with open(dest, "wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(1 << 20, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        now = datetime.now()
        self.send({"path": str(dest), "name": name, "size": dest.stat().st_size,
                   "duration": audio_duration(dest), "guess": guess_meta(name, now, list_subjects())})

    def do_POST(self):
        if not self.trusted():
            return
        path = urlparse(self.path).path
        try:
            data = self.body_json()
        except json.JSONDecodeError:
            return self.fail("JSON không hợp lệ")
        try:
            if path == "/api/preview":
                taken, out = set(), []
                for it in data.get("items", []):
                    try:
                        folder = clean_folder(it.get("folder"))
                    except ValueError as exc:
                        out.append({"error": str(exc)})
                        continue
                    custom_name = str(it.get("custom_name") or "").strip()
                    if not custom_name and not it.get("code"):
                        custom_name = f"transcript_{date.today().isoformat()}"
                    meta = {
                        "code": str(it.get("code") or "").strip(),
                        "type": it.get("type") or "",
                        "num": int(it["num"]) if str(it.get("num") or "").strip() else None,
                        "date": it.get("date") or date.today().isoformat(),
                        "folder": folder,
                        "custom_name": custom_name,
                        "fallback_stem": custom_name,
                    }
                    md, renamed = reserve_output(meta, taken)
                    taken.add(str(md))
                    out.append({"folder_rel": rel_to_docs(md.parent), "folder_path": str(md.parent),
                                "auto": not folder, "md_name": md.name,
                                "docx_name": md.with_suffix(".docx").name, "renamed": renamed,
                                "folder_exists": md.parent.is_dir()})
                return self.send(out)
            if path == "/api/jobs":
                return self.send([j["id"] for j in create_jobs(data.get("items", []))])
            m = re.fullmatch(r"/api/jobs/(\w+)/(cancel|remove|retry)", path)
            if m:
                job = JOBS.get(m.group(1))
                if not job:
                    return self.fail("not found", HTTPStatus.NOT_FOUND)
                action = m.group(2)
                if action == "cancel":
                    if job["status"] == "queued":
                        update(job, status="cancelled", stage="Đã huỷ")
                    elif job["status"] == "running":
                        update(job, cancel=True, stage="Đang huỷ sau đoạn hiện tại…")
                elif action == "retry" and job["status"] in ("error", "cancelled"):
                    out_md, renamed = reserve_output(job["meta"], exclude_job=job["id"])
                    update(job, status="queued", stage="Đang chờ", progress=0.0, preview=[], error=None,
                           cancel=False, out_md=str(out_md), out_docx=str(out_md.with_suffix(".docx")),
                           renamed=renamed, created=time.time())
                    WAKE.set()
                elif action == "remove" and job["status"] not in ("queued", "running"):
                    with LOCK:
                        JOBS.pop(job["id"], None)
                    save_state()
                return self.send({"ok": True})
            if path == "/api/translate/settings":
                return self.send(translate.save_settings(data))
            if path == "/api/translate/models":
                return self.send(translate.refresh_models(data))
            if path == "/api/translate/test":
                return self.send(translate.test_call(data))
            if path == "/api/translate/jobs":
                names = {s["code"]: s["name"] for s in list_subjects()}
                return self.send([j["id"] for j in translate.create_jobs(data.get("files", []), names)])
            m = re.fullmatch(r"/api/translate/jobs/(\w+)/(cancel|remove|retry)", path)
            if m:
                job = translate.JOBS.get(m.group(1))
                if not job:
                    return self.fail("not found", HTTPStatus.NOT_FOUND)
                action = m.group(2)
                if action == "cancel":
                    if job["status"] == "queued":
                        translate.update(job, status="cancelled", stage="Đã huỷ")
                    elif job["status"] == "running":
                        translate.update(job, cancel=True, stage="Đang huỷ sau phần hiện tại…")
                elif action == "retry" and job["status"] in ("error", "cancelled"):
                    translate.update(job, status="queued", stage="Đang chờ", progress=0.0, preview=[],
                                     notes=[], error=None, created=time.time())
                    translate.WAKE.set()
                elif action == "remove" and job["status"] not in ("queued", "running"):
                    with translate.LOCK:
                        translate.JOBS.pop(job["id"], None)
                    translate.save_state()
                return self.send({"ok": True})
            if path == "/api/pick-folder":
                start = data.get("start") or CFG["docs_root"]
                while start and not Path(start).is_dir():
                    start = str(Path(start).parent) if Path(start).parent != Path(start) else CFG["docs_root"]
                script = ('POSIX path of (choose folder with prompt "Chọn thư mục lưu bản chép lời" '
                          f"default location (POSIX file {json.dumps(start)}))")
                picked = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
                if picked.returncode != 0:   # the user closed the dialog
                    return self.send({"cancelled": True})
                return self.send({"path": picked.stdout.strip().rstrip("/")})
            if path == "/api/reveal":
                target = Path(data.get("path", ""))
                with LOCK:
                    job_outputs = {p for j in JOBS.values() for p in (j["out_md"], j["out_docx"])}
                with translate.LOCK:
                    tr_outputs = {p for j in translate.JOBS.values() for p in (j.get("out_md", ""), j.get("out_docx", ""), j.get("src", ""))}
                if not (is_under(target, CFG["docs_root"]) or is_under(target, APP)
                        or str(target) in job_outputs or str(target) in tr_outputs):
                    return self.fail("forbidden", HTTPStatus.FORBIDDEN)
                if target.exists():
                    subprocess.run(["open", "-R", str(target)])
                else:
                    folder = target.parent if target.suffix else target
                    subprocess.run(["open", str(folder if folder.exists() else Path(CFG["docs_root"]))])
                return self.send({"ok": True})
            if path == "/api/settings":
                if "auto_queue_new_memos" in data:
                    set_auto(data["auto_queue_new_memos"])
                changed = False
                if "engine" in data:
                    eng = str(data["engine"] or "").strip()
                    if eng not in ("whisper", "gemini"):
                        raise ValueError("Engine không hợp lệ (chỉ nhận whisper hoặc gemini)")
                    CFG["engine"] = eng
                    changed = True
                g = CFG.setdefault("gemini", {})
                hot_key_raw = None
                if "gemini_api_key" in data:
                    nk = str(data["gemini_api_key"] or "").strip()
                    if nk:
                        added, _ = gemini_transcribe.add_api_keys(g, nk)
                        if added:
                            changed = True
                            hot_key_raw = nk
                if "gemini_chunk_minutes" in data:
                    cm = int(data["gemini_chunk_minutes"])
                    if cm < 0 or cm > 480:
                        raise ValueError("Độ dài mỗi khúc phải từ 0 đến 480 phút")
                    g["chunk_minutes"] = cm
                    changed = True
                if "gemini_use_glossary" in data:
                    g["use_glossary"] = bool(data["gemini_use_glossary"])
                    changed = True
                if "gemini_mode" in data:
                    gm = str(data["gemini_mode"] or "").strip()
                    if gm not in ("verbatim", "smart"):
                        raise ValueError("Chế độ chép lời chỉ nhận verbatim hoặc smart")
                    g["mode"] = gm
                    changed = True
                if changed:
                    save_config(CFG)
                if hot_key_raw:
                    backfill.notify_live_keys(hot_key_raw)
                return self.send(public_state()["settings"])
            if path == "/api/gemini/test":
                keys = gemini_transcribe.get_api_keys(CFG.get("gemini") or {})
                key = str(data.get("api_key") or "").strip() or (keys[0] if keys else "")
                return self.send(gemini_transcribe.test_api_key(key))
            if path == "/api/backfill/settings":
                return self.send(backfill.save_settings(data))
            if path == "/api/backfill/test-keys":
                return self.send(backfill.test_all_keys(data.get("add_keys")))
            if path == "/api/backfill/start":
                return self.send(backfill.start(data))
            if path == "/api/backfill/stop":
                return self.send(backfill.stop())
            m = re.fullmatch(r"/api/vocab/(\w+)", path)
            if m:
                (APP / "vocab").mkdir(exist_ok=True)
                (APP / "vocab" / f"{m.group(1)}.txt").write_text(data.get("text", ""), encoding="utf-8")
                return self.send({"ok": True})
        except (ValueError, translate.ApiError) as exc:
            return self.fail(str(exc))
        self.fail("not found", HTTPStatus.NOT_FOUND)


def main():
    for d in ("inbox", "work", "logs", "vocab"):
        (APP / d).mkdir(exist_ok=True)
    Path(CFG["docs_root"]).mkdir(parents=True, exist_ok=True)
    load_state()
    translate.init(APP, CFG, save_config, markdown_to_docx, rel_to_docs)
    backfill.init(APP, CFG, save_config, render_markdown, markdown_to_docx, ffmpeg_tool, rel_to_docs, STATE_PATH)
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=auto_watcher, daemon=True).start()
    # a previous instance can still hold the port for a few seconds while it releases the Whisper model
    for attempt in range(60):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", CFG["port"]), Handler)
            break
        except OSError:
            if attempt == 0:
                print(f"Cổng {CFG['port']} đang bận, chờ bản cũ tắt hẳn…", flush=True)
            time.sleep(0.5)
    else:
        print(f"Không chiếm được cổng {CFG['port']} sau 30 giây. Hãy chạy 'Tắt StudyTranscriber.command' rồi mở lại.",
              flush=True)
        return
    print(f"StudyTranscriber: http://127.0.0.1:{CFG['port']}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
