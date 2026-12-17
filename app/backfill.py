#!/usr/bin/env python3
"""Backfill worker for StudyTranscriber: re-transcribe the existing Whisper library with Gemini Transcribe 1."""
import concurrent.futures
import json
import os
import shutil
import subprocess
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

import gemini_transcribe

PRIORITY_ORDER = ("MIF03", "MIF06", "MIF05", "MIF07", "MIF04", "MIF02", "MIF01", "MIF23", "MIF10", "MIF11", "MIF31")
LOCK = threading.RLock()
STOP_EVENT = threading.Event()

_APP = None
_CFG = None
_SAVE_CFG = None
_RENDER_MD = None
_TO_DOCX = None
_FFMPEG_TOOL = None
_REL_DOCS = None
_STATE_PATH = None

_STATE = {
    "running": False,
    "stopping": False,
    "session_hours": 0.0,
    "session_requests": 0,
    "current": None,
    "error": None,
    "log": [],
}
_THREAD = None
_KEY_STATUS = {}
_ACTIVE_POOL = None


def init(app_dir, cfg, save_config, render_markdown, markdown_to_docx, ffmpeg_tool, rel_to_docs, state_path):
    global _APP, _CFG, _SAVE_CFG, _RENDER_MD, _TO_DOCX, _FFMPEG_TOOL, _REL_DOCS, _STATE_PATH
    _APP = Path(app_dir)
    _CFG = cfg
    _SAVE_CFG = save_config
    _RENDER_MD = render_markdown
    _TO_DOCX = markdown_to_docx
    _FFMPEG_TOOL = ffmpeg_tool
    _REL_DOCS = rel_to_docs
    _STATE_PATH = Path(state_path)
    g = _CFG.setdefault("gemini", {})
    changed = False
    if "backfill_limit_hours" not in g:
        g["backfill_limit_hours"] = 30.0
        changed = True
    if "backfill_parallel" not in g:
        g["backfill_parallel"] = 3
        changed = True
    if changed:
        _SAVE_CFG(_CFG)


def _log(msg):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    with LOCK:
        _STATE["log"].append(line)
        if len(_STATE["log"]) > 40:
            _STATE["log"] = _STATE["log"][-40:]


def _doc_index():
    root = Path(_CFG["docs_root"])
    if not root.is_dir():
        return {}
    return {
        p.name: p
        for p in root.rglob("*.md")
        if not p.name.endswith("_VI.md") and not p.name.endswith("_gemini.md")
    }


def _scan_jobs():
    if not _STATE_PATH or not _STATE_PATH.is_file():
        return []
    try:
        raw = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    docs = _doc_index()
    rank = {c: i for i, c in enumerate(PRIORITY_ORDER)}

    items = []
    for j in raw.get("jobs", []):
        if j.get("status") != "done" or not j.get("sources"):
            continue
        orig = Path(j["out_md"])
        whisper_md = orig if orig.is_file() else docs.get(orig.name)
        gemini_md = (whisper_md or orig).with_name(f"{(whisper_md or orig).stem}_gemini.md")
        audio_sec = sum(float(s.get("duration") or 0) for s in j["sources"])
        code = (j.get("meta") or {}).get("code") or "?"
        done = gemini_md.is_file() and gemini_md.stat().st_size > 200
        items.append({
            "job": j,
            "id": j["id"],
            "code": code,
            "name": gemini_md.name,
            "date": (j.get("meta") or {}).get("date") or "",
            "audio_sec": audio_sec,
            "audio_min": round(audio_sec / 60.0, 1),
            "done": done,
            "gemini_md": str(gemini_md),
            "gemini_md_rel": _REL_DOCS(str(gemini_md)),
        })

    items.sort(key=lambda it: it["date"], reverse=True)
    items.sort(key=lambda it: (rank.get(it["code"], 999), it["code"]))
    return items


def public_state():
    items = _scan_jobs()
    g = _CFG.get("gemini") or {}
    keys = gemini_transcribe.get_api_keys(g)
    total_sec = sum(it["audio_sec"] for it in items)
    done_items = [it for it in items if it["done"]]
    done_sec = sum(it["audio_sec"] for it in done_items)
    with LOCK:
        if _ACTIVE_POOL is not None:
            key_list = _ACTIVE_POOL.snapshot()
        else:
            key_list = []
            for i, k in enumerate(keys):
                kst = _KEY_STATUS.get(k) or {"status": "standby", "error": ""}
                key_list.append({
                    "index": i,
                    "mask": gemini_transcribe.mask_api_key(k),
                    "tail": k[-4:],
                    "status": kst.get("status", "standby"),
                    "error": kst.get("error", ""),
                })
        st = {
            "running": _STATE["running"],
            "stopping": _STATE["stopping"],
            "limit_hours": float(g.get("backfill_limit_hours", 30.0)),
            "chunk_minutes": int(g.get("chunk_minutes", 10)),
            "parallel": int(g.get("backfill_parallel", 3)),
            "has_key": bool(keys),
            "key_tail": keys[0][-4:] if keys else "",
            "key_count": len(keys),
            "keys": key_list,
            "total_jobs": len(items),
            "total_hours": round(total_sec / 3600.0, 1),
            "done_jobs": len(done_items),
            "done_hours": round(done_sec / 3600.0, 1),
            "session_hours": round(_STATE["session_hours"], 2),
            "session_requests": _STATE["session_requests"],
            "current": dict(_STATE["current"]) if _STATE["current"] else None,
            "error": _STATE["error"],
            "log": list(_STATE["log"][-30:]),
            "items": [
                {
                    "id": it["id"],
                    "code": it["code"],
                    "name": it["name"],
                    "audio_min": it["audio_min"],
                    "done": it["done"],
                    "gemini_md": it["gemini_md"],
                    "gemini_md_rel": it["gemini_md_rel"],
                }
                for it in items
            ],
        }
    return st


def save_settings(data):
    g = _CFG.setdefault("gemini", {})
    changed = False
    for field in ("add_keys", "api_key"):
        if field in data and data[field] is not None:
            raw = data[field]
            if (isinstance(raw, str) and raw.strip()) or (isinstance(raw, (list, tuple)) and raw):
                added, _ = gemini_transcribe.add_api_keys(g, raw)
                if added:
                    changed = True
                elif "api_keys" not in g:
                    gemini_transcribe.sync_api_keys(g, gemini_transcribe.get_api_keys(g))
                    changed = True
    if "remove_key_index" in data and data["remove_key_index"] is not None:
        gemini_transcribe.remove_api_key(g, int(data["remove_key_index"]))
        changed = True
    if data.get("clear_key_errors"):
        with LOCK:
            _KEY_STATUS.clear()
    if "limit_hours" in data:
        lh = float(data["limit_hours"])
        if lh < 0 or lh > 200:
            raise ValueError("Giới hạn giờ chạy phải từ 0 đến 200 giờ")
        g["backfill_limit_hours"] = round(lh, 2)
        changed = True
    if "chunk_minutes" in data:
        cm = int(data["chunk_minutes"])
        if cm < 0 or cm > 480:
            raise ValueError("Độ dài mỗi khúc phải từ 0 đến 480 phút")
        g["chunk_minutes"] = cm
        changed = True
    if "parallel" in data:
        par = int(data["parallel"])
        if par < 1 or par > 6:
            raise ValueError("Số luồng song song phải từ 1 đến 6")
        g["backfill_parallel"] = par
        changed = True
    if changed:
        _SAVE_CFG(_CFG)
    return public_state()


def test_all_keys(add_keys=None):
    g = _CFG.setdefault("gemini", {})
    if add_keys is not None and ((isinstance(add_keys, str) and add_keys.strip()) or (isinstance(add_keys, (list, tuple)) and add_keys)):
        gemini_transcribe.add_api_keys(g, add_keys)
        _SAVE_CFG(_CFG)
    keys = gemini_transcribe.get_api_keys(g)
    if not keys:
        raise ValueError("Chưa có API key Gemini nào")
    model = g.get("model", gemini_transcribe.DEFAULT_MODEL)

    def _check(k):
        try:
            gemini_transcribe.test_api_key(k, model=model)
            return k, {"status": "ok", "error": ""}
        except Exception as exc:
            return k, {"status": "error", "error": str(exc)[:200]}

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(keys))) as pool:
        for res in pool.map(_check, keys):
            results.append(res)

    ok_count = 0
    with LOCK:
        for k, st in results:
            _KEY_STATUS[k] = st
            if st["status"] == "ok":
                ok_count += 1
    return {"ok_count": ok_count, "total": len(keys), "state": public_state()}


def start(data=None):
    global _THREAD
    if data:
        save_settings(data)
    g = _CFG.get("gemini") or {}
    if not gemini_transcribe.get_api_keys(g):
        raise ValueError("Chưa nhập API key Gemini")
    with LOCK:
        if _STATE["running"]:
            return public_state()
        STOP_EVENT.clear()
        _STATE["running"] = True
        _STATE["stopping"] = False
        _STATE["session_hours"] = 0.0
        _STATE["session_requests"] = 0
        _STATE["current"] = None
        _STATE["error"] = None
        _THREAD = threading.Thread(target=_worker, daemon=True)
        _THREAD.start()
    return public_state()


def stop():
    with LOCK:
        if _STATE["running"]:
            _STATE["stopping"] = True
            STOP_EVENT.set()
            _log("Đã bấm Dừng — đang huỷ an toàn (giữ nguyên cache các khúc đã xong)…")
    return public_state()


def _set_current(cur):
    with LOCK:
        _STATE["current"] = cur


def _worker():
    global _ACTIVE_POOL
    caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    cache_root = _APP / "work" / "backfill-cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = _FFMPEG_TOOL("ffmpeg")
    ffprobe_bin = _FFMPEG_TOOL("ffprobe")
    sent_windows = {}
    tpm_lock = threading.Lock()
    key_pool = None

    try:
        items = _scan_jobs()
        pending = [it for it in items if not it["done"]]
        g = _CFG.get("gemini") or {}
        keys = gemini_transcribe.get_api_keys(g)
        if not keys:
            raise ValueError("Chưa nhập API key Gemini")

        def on_key_switch(old_idx, old_mask, reason, new_idx, new_mask):
            _log(f"Key #{old_idx + 1} ({old_mask}) lỗi ({reason[:120]}) → tự đổi sang Key #{new_idx + 1} ({new_mask})")

        key_pool = gemini_transcribe.GeminiKeyPool(keys, on_switch=on_key_switch)
        with LOCK:
            _ACTIVE_POOL = key_pool

        limit_hours = float(g.get("backfill_limit_hours", 30.0))
        parallel = max(1, min(6, int(g.get("backfill_parallel", 3))))
        _log(f"Bắt đầu đợt chạy · còn {len(pending)}/{len(items)} buổi · {parallel} luồng · {len(keys)} key · giới hạn {limit_hours or 'hết 96,8'} giờ")

        for it in pending:
            if STOP_EVENT.is_set():
                break
            g = _CFG.get("gemini") or {}
            limit_hours = float(g.get("backfill_limit_hours", 30.0))
            parallel = max(1, min(6, int(g.get("backfill_parallel", 3))))
            with LOCK:
                done_sess_h = _STATE["session_hours"]
            if limit_hours > 0 and done_sess_h >= limit_hours:
                _log(f"Đã đạt giới hạn {limit_hours} giờ cho đợt này ({done_sess_h:.2f}h) — tự động dừng.")
                break

            chunk_minutes = int(g.get("chunk_minutes", 10))
            use_glossary = bool(g.get("use_glossary", True))
            mode_type = g.get("mode", "verbatim")
            model_name = g.get("model", gemini_transcribe.DEFAULT_MODEL)
            pace_window = float(g.get("tpm_pace_seconds", 62))

            job = it["job"]
            code = it["code"]
            gemini_md = Path(it["gemini_md"])
            work = _APP / "work" / f"bf-{job['id']}"
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True, exist_ok=True)
            cache_dir = cache_root / job["id"]
            cache_dir.mkdir(parents=True, exist_ok=True)

            try:
                _set_current({"name": it["name"], "code": code, "chunk": 0, "chunks_total": 0, "stage": "Đang tách audio…"})
                vocab = gemini_transcribe.build_custom_vocabulary(_APP, _CFG, code, use_glossary=use_glossary)
                plan, offset = [], 0.0
                for si, s in enumerate(job["sources"]):
                    if STOP_EVENT.is_set():
                        raise gemini_transcribe.CancelledError()
                    chunks = gemini_transcribe.split_audio_for_gemini(
                        s["path"], work, chunk_minutes,
                        ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin,
                        start=s.get("start"), end=s.get("end"), prefix=f"src{si}",
                    )
                    for c in chunks:
                        plan.append({"src": si, "path": c["path"], "offset": offset + c["offset"], "duration": c["duration"]})
                    offset += sum(c["duration"] for c in chunks)

                total_chunks = len(plan)
                _log(f"Bắt đầu {it['name']} ({offset/60:.1f} phút · {total_chunks} khúc · {parallel} luồng · {len(vocab)} từ khoá)")
                chunk_results = [None] * total_chunks
                done_counter = {"n": 0}
                ctr_lock = threading.Lock()

                def _reserve_tpm(est_tokens):
                    while True:
                        if STOP_EVENT.is_set():
                            raise gemini_transcribe.CancelledError()
                        key_idx, _ = key_pool.get_active()
                        wait_s = 0.0
                        with tpm_lock:
                            win = sent_windows.setdefault(key_idx, [])
                            now_m = time.monotonic()
                            win[:] = [(ts, tok) for ts, tok in win if now_m - ts < pace_window]
                            if not win or sum(tok for _, tok in win) + est_tokens <= 90000:
                                slot = [now_m, est_tokens]
                                win.append(slot)
                                return slot
                            wait_s = max(0.5, pace_window - (now_m - win[0][0]) + 0.3)
                        gemini_transcribe._sleep_cancel(min(1.0, wait_s), STOP_EVENT.is_set)

                def _run_chunk(k, item):
                    if STOP_EVENT.is_set():
                        raise gemini_transcribe.CancelledError()
                    cfile = cache_dir / f"chunk_{k:03d}.json"
                    if cfile.is_file():
                        cached = json.loads(cfile.read_text(encoding="utf-8"))
                        with ctr_lock:
                            done_counter["n"] += 1
                            dc = done_counter["n"]
                        _set_current({"name": it["name"], "code": code, "chunk": dc, "chunks_total": total_chunks,
                                      "stage": f"Đang chạy {parallel} luồng · xong {dc}/{total_chunks} khúc"})
                        return k, cached["segments"]

                    def on_status(st, idx=k):
                        st_str = str(st)
                        if st_str.startswith("retry:"):
                            with ctr_lock:
                                dc = done_counter["n"]
                            _set_current({"name": it["name"], "code": code, "chunk": dc, "chunks_total": total_chunks,
                                          "stage": f"Đang chạy {parallel} luồng · xong {dc}/{total_chunks} khúc (khúc {idx + 1} đợi {st_str.split(':')[1]} vì {st_str.split(':')[2]})"})
                        elif st_str.startswith("switch_key:"):
                            with ctr_lock:
                                dc = done_counter["n"]
                            _set_current({"name": it["name"], "code": code, "chunk": dc, "chunks_total": total_chunks,
                                          "stage": f"Đang chạy {parallel} luồng · xong {dc}/{total_chunks} khúc (vừa đổi sang key dự phòng)"})

                    est_tokens = int(item["duration"] * 25)
                    slot = _reserve_tpm(est_tokens)
                    new, u = gemini_transcribe.transcribe_chunk_gemini(
                        item["path"], item["offset"], item["src"], None,
                        custom_vocab=vocab, mode_type=mode_type, model=model_name,
                        cancel_check=STOP_EVENT.is_set, status_cb=on_status, max_retries=None,
                        key_pool=key_pool,
                    )
                    with tpm_lock:
                        slot[0] = time.monotonic()
                        slot[1] = max(est_tokens, u.get("input_tokens") or est_tokens)
                    tmp = cfile.with_suffix(".tmp")
                    tmp.write_text(json.dumps({"segments": new, "usage": u}, ensure_ascii=False), encoding="utf-8")
                    tmp.replace(cfile)
                    with LOCK:
                        _STATE["session_requests"] += 1
                    with ctr_lock:
                        done_counter["n"] += 1
                        dc = done_counter["n"]
                    _set_current({"name": it["name"], "code": code, "chunk": dc, "chunks_total": total_chunks,
                                  "stage": f"Đang chạy {parallel} luồng · xong {dc}/{total_chunks} khúc"})
                    _log(f"  {it['name']} · khúc {k + 1}/{total_chunks} xong (retry={u.get('retries', 0)})")
                    return k, new

                _set_current({"name": it["name"], "code": code, "chunk": 0, "chunks_total": total_chunks,
                              "stage": f"Đang chạy {parallel} luồng · 0/{total_chunks} khúc"})
                with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as pool:
                    futures = [pool.submit(_run_chunk, k, item) for k, item in enumerate(plan)]
                    try:
                        for fut in concurrent.futures.as_completed(futures):
                            k, segs = fut.result()
                            chunk_results[k] = segs
                    except Exception:
                        STOP_EVENT.set()
                        for f in futures:
                            f.cancel()
                        raise

                segments = [seg for part in chunk_results if part for seg in part]

                gem_job = {"id": f"gem_{job['id']}", "engine": "gemini", "meta": job["meta"], "sources": job["sources"]}
                md_text = _RENDER_MD(gem_job, segments, final=True)
                gemini_md.parent.mkdir(parents=True, exist_ok=True)
                gemini_md.write_text(md_text, encoding="utf-8")
                _TO_DOCX(md_text, gemini_md.with_suffix(".docx"))
                with LOCK:
                    _STATE["session_hours"] += offset / 3600.0
                _log(f"XONG {it['name']} ({offset/60:.1f} phút)")
            finally:
                shutil.rmtree(work, ignore_errors=True)
    except gemini_transcribe.CancelledError:
        _log("Đã dừng theo yêu cầu.")
    except Exception as exc:
        with LOCK:
            _STATE["error"] = str(exc)
        _log(f"LỖI DỪNG: {exc}")
        (_APP / "logs").mkdir(exist_ok=True)
        with open(_APP / "logs" / "errors.log", "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] backfill\n{traceback.format_exc()}")
    finally:
        caffeinate.terminate()
        with LOCK:
            if key_pool is not None:
                for snap in key_pool.snapshot():
                    k = key_pool.keys[snap["index"]]
                    st = snap["status"]
                    _KEY_STATUS[k] = {
                        "status": "ok" if st == "active" else st,
                        "error": snap["error"],
                    }
            _ACTIVE_POOL = None
            _STATE["running"] = False
            _STATE["stopping"] = False
            _STATE["current"] = None
