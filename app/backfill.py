#!/usr/bin/env python3
"""Backfill worker for StudyTranscriber: re-transcribe the existing Whisper library with Gemini Transcribe 1."""
import concurrent.futures
import json
import os
import queue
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
    "workers": [],
    "chunks": [],
    "active_lectures": [],
}
_THREAD = None
_KEY_STATUS = {}
_ACTIVE_POOL = None
_ADD_LIVE_KEYS_FN = None
MAX_WORKERS = 24


def notify_live_keys(raw):
    with LOCK:
        fn = _ADD_LIVE_KEYS_FN
    if fn is not None:
        fn(raw)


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
        return {}, {}
    arch = root / "_Archive_Whisper"
    wh_idx = {
        p.name: p
        for p in root.rglob("*.md")
        if arch not in p.parents and not p.name.endswith("_VI.md") and not p.name.endswith("_gemini.md")
    }
    gem_idx = {
        p.name: p
        for p in root.rglob("*_gemini.md")
        if arch not in p.parents
    }
    return wh_idx, gem_idx


def _scan_jobs():
    if not _STATE_PATH or not _STATE_PATH.is_file():
        return []
    try:
        raw = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    docs, gem_idx = _doc_index()
    rank = {c: i for i, c in enumerate(PRIORITY_ORDER)}

    items = []
    for j in raw.get("jobs", []):
        if j.get("status") != "done" or not j.get("sources"):
            continue
        orig = Path(j["out_md"])
        whisper_md = orig if orig.is_file() else docs.get(orig.name)
        cand_name = f"{orig.stem}_gemini.md"
        gemini_md = gem_idx.get(cand_name)
        if not gemini_md and orig.stem.startswith("MIF02_CM_2026-11-23"):
            gemini_md = gem_idx.get("MIF02_CM05_2026-11-23_gemini.md")
        if not gemini_md:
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
                kst = _KEY_STATUS.get(k) or {"status": "standby", "error": "", "done": 0}
                key_list.append({
                    "index": i,
                    "mask": gemini_transcribe.mask_api_key(k),
                    "tail": k[-4:],
                    "status": kst.get("status", "standby"),
                    "error": kst.get("error", ""),
                    "done": int(kst.get("done") or 0),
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
            "workers": [
                {**w, "last_done": dict(w["last_done"]) if w.get("last_done") else None}
                for w in _STATE["workers"]
            ],
            "chunks": [dict(c) for c in _STATE["chunks"]],
            "active_lectures": [
                {
                    "id": lec["id"],
                    "name": lec["name"],
                    "code": lec["code"],
                    "done": lec["done"],
                    "total": lec["total"],
                    "chunks": [dict(c) for c in lec["chunks"]],
                }
                for lec in _STATE["active_lectures"]
            ],
            "server_now": time.time(),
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
    hot_keys = []
    for field in ("add_keys", "api_key"):
        if field in data and data[field] is not None:
            raw = data[field]
            if (isinstance(raw, str) and raw.strip()) or (isinstance(raw, (list, tuple)) and raw):
                added, _ = gemini_transcribe.add_api_keys(g, raw)
                if added:
                    changed = True
                    hot_keys.append(raw)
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
    for hk in hot_keys:
        notify_live_keys(hk)
    return public_state()


def test_all_keys(add_keys=None):
    g = _CFG.setdefault("gemini", {})
    added = 0
    if add_keys is not None and ((isinstance(add_keys, str) and add_keys.strip()) or (isinstance(add_keys, (list, tuple)) and add_keys)):
        added, _ = gemini_transcribe.add_api_keys(g, add_keys)
        _SAVE_CFG(_CFG)
    if added:
        notify_live_keys(add_keys)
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
        _STATE["workers"] = []
        _STATE["chunks"] = []
        _STATE["active_lectures"] = []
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


def _update_worker(slot_id, **fields):
    with LOCK:
        workers = _STATE["workers"]
        if 0 <= slot_id < len(workers):
            workers[slot_id].update(fields)
            workers[slot_id]["updated_at"] = time.time()


def _update_chunk(k, **fields):
    with LOCK:
        chunks = _STATE["chunks"]
        if 0 <= k < len(chunks):
            chunks[k].update(fields)


def _worker():
    global _ACTIVE_POOL, _ADD_LIVE_KEYS_FN
    caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    cache_root = _APP / "work" / "backfill-cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = _FFMPEG_TOOL("ffmpeg")
    ffprobe_bin = _FFMPEG_TOOL("ffprobe")
    key_pool = None
    active_lecs = {}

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
        parallel_per_key = max(1, min(6, int(g.get("backfill_parallel", 3))))
        effective_parallel = max(1, min(MAX_WORKERS, parallel_per_key * max(1, len(keys))))

        if limit_hours > 0:
            batch = []
            planned_sec = 0.0
            for it in pending:
                if batch and planned_sec / 3600.0 >= limit_hours:
                    break
                batch.append(it)
                planned_sec += float(it.get("audio_sec") or 0)
        else:
            batch = list(pending)

        _log(
            f"Bắt đầu đợt chạy xuyên buổi · {len(batch)}/{len(pending)} buổi chờ · "
            f"{effective_parallel} luồng ({parallel_per_key}/key × {len(keys)} key) · "
            f"giới hạn {limit_hours or 'hết 96,8'} giờ"
        )
        if not batch:
            _log("Không còn buổi nào cần chạy.")
            return

        chunk_minutes = int(g.get("chunk_minutes", 10))
        use_glossary = bool(g.get("use_glossary", True))
        mode_type = g.get("mode", "verbatim")
        model_name = g.get("model", gemini_transcribe.DEFAULT_MODEL)
        pace_window = float(g.get("tpm_pace_seconds", 62))

        with LOCK:
            _STATE["workers"] = []
            _STATE["chunks"] = []
            _STATE["active_lectures"] = []

        chunk_queue = queue.Queue(maxsize=max(MAX_WORKERS * 2, 48))
        inflight_cap = [max(2, min(6, (effective_parallel // 4) + 1))]
        lecture_sem = threading.Semaphore(inflight_cap[0])
        producer_done = threading.Event()
        fatal_err = [None]
        fatal_tb = [None]
        err_lock = threading.Lock()
        threads_lock = threading.Lock()
        worker_threads = []

        def _sync_active_state():
            lecs = list(active_lecs.values())
            _STATE["active_lectures"] = [
                {
                    "id": l["id"],
                    "name": l["name"],
                    "code": l["code"],
                    "done": l["done_count"],
                    "total": l["total_chunks"],
                    "chunks": l["chunks"],
                }
                for l in lecs
            ]
            _STATE["chunks"] = lecs[0]["chunks"] if lecs else []
            if lecs:
                first = lecs[0]
                extra = f" (+{len(lecs) - 1} buổi song song)" if len(lecs) > 1 else ""
                _STATE["current"] = {
                    "name": f"{first['name']}{extra}",
                    "code": first["code"],
                    "chunk": first["done_count"],
                    "chunks_total": first["total_chunks"],
                    "stage": f"Đang chạy {len(_STATE['workers'])} luồng xuyên buổi · {key_pool.healthy_count()}/{len(key_pool.keys)} key sống",
                }
            else:
                _STATE["current"] = None

        def _update_lec_chunk(lec, k, **fields):
            with LOCK:
                if 0 <= k < len(lec["chunks"]):
                    lec["chunks"][k].update(fields)

        def _finish_lecture(lec):
            try:
                segments = [seg for part in lec["results"] if part for seg in part]
                job = lec["job"]
                gem_job = {"id": f"gem_{job['id']}", "engine": "gemini", "meta": job["meta"], "sources": job["sources"]}
                md_text = _RENDER_MD(gem_job, segments, final=True)
                gemini_md = lec["gemini_md"]
                gemini_md.parent.mkdir(parents=True, exist_ok=True)
                tmp_md = gemini_md.with_suffix(".md.tmp")
                tmp_md.write_text(md_text, encoding="utf-8")
                tmp_md.replace(gemini_md)
                _TO_DOCX(md_text, gemini_md.with_suffix(".docx"))
                with LOCK:
                    _STATE["session_hours"] += lec["offset"] / 3600.0
                _log(f"XONG {lec['name']} ({lec['offset']/60:.1f} phút)")
            finally:
                shutil.rmtree(lec["work"], ignore_errors=True)
                with LOCK:
                    active_lecs.pop(lec["id"], None)
                    _sync_active_state()
                lecture_sem.release()

        def _lane_worker(slot_id):
            while not STOP_EVENT.is_set() and fatal_err[0] is None:
                try:
                    lec, k, item = chunk_queue.get(timeout=0.25)
                except queue.Empty:
                    if producer_done.is_set():
                        break
                    with LOCK:
                        if 0 <= slot_id < len(_STATE["workers"]):
                            st = _STATE["workers"][slot_id].get("state")
                            if st not in ("done", "cached", "idle"):
                                _STATE["workers"][slot_id]["state"] = "idle"
                                _STATE["workers"][slot_id]["label"] = "Đang chờ việc"
                                _STATE["workers"][slot_id]["started_at"] = None
                                _STATE["workers"][slot_id]["updated_at"] = time.time()
                    continue

                try:
                    if STOP_EVENT.is_set() or fatal_err[0] is not None:
                        break
                    cfile = lec["cache_dir"] / f"chunk_{k:03d}.json"
                    total_chunks = lec["total_chunks"]
                    if cfile.is_file():
                        cached = json.loads(cfile.read_text(encoding="utf-8"))
                        segs = cached["segments"]
                        _update_lec_chunk(lec, k, state="cached", worker=slot_id + 1)
                        _update_worker(
                            slot_id,
                            state="cached",
                            chunk=k + 1,
                            chunks_total=total_chunks,
                            file=lec["name"],
                            code=lec["code"],
                            started_at=None,
                            label=f"Lấy từ cache ({len(segs)} đoạn)",
                            last_done={
                                "chunk": k + 1,
                                "file": lec["name"],
                                "code": lec["code"],
                                "segments": len(segs),
                                "tokens": 0,
                                "elapsed": 0.0,
                                "key_index": None,
                                "key_mask": "",
                                "cached": True,
                                "at": time.time(),
                            },
                        )
                        finished_lec = False
                        with lec["lock"]:
                            lec["results"][k] = segs
                            lec["done_count"] += 1
                            finished_lec = (lec["done_count"] == total_chunks)
                        with LOCK:
                            _sync_active_state()
                        if finished_lec:
                            _finish_lecture(lec)
                        continue

                    t_chunk = time.time()
                    _update_worker(
                        slot_id,
                        state="tpm",
                        chunk=k + 1,
                        chunks_total=total_chunks,
                        file=lec["name"],
                        code=lec["code"],
                        retries=0,
                        started_at=t_chunk,
                        label="Chuẩn bị gửi…",
                    )

                    def on_status(st, lec_ref=lec, idx=k, sid=slot_id):
                        st_str = str(st)
                        if st_str.startswith("key:"):
                            parts = st_str.split(":", 2)
                            kidx = int(parts[1])
                            kmask = parts[2] if len(parts) > 2 else ""
                            _update_worker(sid, key_index=kidx, key_mask=kmask)
                            _update_lec_chunk(lec_ref, idx, key_index=kidx)
                        elif st_str == "uploading":
                            _update_worker(sid, state="uploading", label="Đang tải audio lên Gemini…")
                            _update_lec_chunk(lec_ref, idx, state="uploading", worker=sid + 1)
                        elif st_str == "transcribing":
                            _update_worker(sid, state="transcribing", label="Gemini đang chép lời…")
                            _update_lec_chunk(lec_ref, idx, state="transcribing", worker=sid + 1)
                        elif st_str.startswith("retry:"):
                            parts = st_str.split(":")
                            delay = parts[1] if len(parts) > 1 else "?"
                            code_str = parts[2] if len(parts) > 2 else "err"
                            with LOCK:
                                if 0 <= sid < len(_STATE["workers"]):
                                    _STATE["workers"][sid]["retries"] = _STATE["workers"][sid].get("retries", 0) + 1
                            _update_worker(sid, state="retrying", label=f"Đang thử lại (đợi {delay} vì {code_str})…")
                            _update_lec_chunk(lec_ref, idx, state="retrying", worker=sid + 1)
                        elif st_str.startswith("switch_key:"):
                            old_mask = st_str.split(":", 1)[1] if ":" in st_str else ""
                            _update_worker(sid, state="switching_key", label=f"Key {old_mask} lỗi → đổi sang key dự phòng…")
                            _update_lec_chunk(lec_ref, idx, state="switching_key", worker=sid + 1)

                    def on_wait(wait_s, w_kidx, w_kmask, lec_ref=lec, idx=k, sid=slot_id):
                        _update_worker(
                            sid,
                            state="tpm",
                            label=f"Đợi nhịp TPM ({wait_s:.0f}s)…",
                            key_index=w_kidx,
                            key_mask=w_kmask,
                        )
                        _update_lec_chunk(lec_ref, idx, state="tpm", worker=sid + 1, key_index=w_kidx)

                    est_tokens = int(item["duration"] * 25)
                    key_idx, active_key, slot = key_pool.reserve_key(
                        est_tokens,
                        pace_window=pace_window,
                        cancel_check=STOP_EVENT.is_set,
                        on_wait=on_wait,
                    )
                    _update_worker(
                        slot_id,
                        key_index=key_idx,
                        key_mask=gemini_transcribe.mask_api_key(active_key),
                    )
                    _update_lec_chunk(lec, k, worker=slot_id + 1, key_index=key_idx)

                    new, u = gemini_transcribe.transcribe_chunk_gemini(
                        item["path"], item["offset"], item["src"], None,
                        custom_vocab=lec["vocab"], mode_type=mode_type, model=model_name,
                        cancel_check=STOP_EVENT.is_set, status_cb=on_status, max_retries=None,
                        key_pool=key_pool, preferred_key=(key_idx, active_key),
                    )
                    key_pool.update_slot(active_key, slot, u.get("input_tokens") or est_tokens)
                    tmp = cfile.with_suffix(".tmp")
                    tmp.write_text(json.dumps({"segments": new, "usage": u}, ensure_ascii=False), encoding="utf-8")
                    tmp.replace(cfile)

                    elapsed = round(time.time() - t_chunk, 1)
                    tok = int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)
                    kidx_done = u.get("key_index")
                    kmask_done = u.get("key_mask") or ""
                    _update_lec_chunk(lec, k, state="done", worker=slot_id + 1, key_index=kidx_done)
                    _update_worker(
                        slot_id,
                        state="done",
                        started_at=None,
                        label=f"Vừa nhận kết quả · {len(new)} đoạn · {elapsed}s",
                        key_index=kidx_done,
                        key_mask=kmask_done,
                        last_done={
                            "chunk": k + 1,
                            "file": lec["name"],
                            "code": lec["code"],
                            "segments": len(new),
                            "tokens": tok,
                            "elapsed": elapsed,
                            "key_index": kidx_done,
                            "key_mask": kmask_done,
                            "cached": False,
                            "at": time.time(),
                        },
                    )
                    with LOCK:
                        _STATE["session_requests"] += 1
                    _log(f"  {lec['name']} · khúc {k + 1}/{total_chunks} xong (Key #{(kidx_done + 1) if kidx_done is not None else '?'}, retry={u.get('retries', 0)})")

                    finished_lec = False
                    with lec["lock"]:
                        lec["results"][k] = new
                        lec["done_count"] += 1
                        finished_lec = (lec["done_count"] == total_chunks)
                    with LOCK:
                        _sync_active_state()
                    if finished_lec:
                        _finish_lecture(lec)
                except gemini_transcribe.CancelledError:
                    break
                except Exception as exc:
                    with err_lock:
                        if fatal_err[0] is None:
                            fatal_err[0] = exc
                            fatal_tb[0] = traceback.format_exc()
                    STOP_EVENT.set()
                    _update_worker(slot_id, state="error", started_at=None, label=f"Lỗi: {str(exc)[:100]}")
                    break
                finally:
                    chunk_queue.task_done()

        def _spawn_workers(n):
            if n <= 0 or STOP_EVENT.is_set() or fatal_err[0] is not None:
                return 0
            new_threads = []
            with threads_lock:
                with LOCK:
                    cur_len = len(_STATE["workers"])
                    can_add = max(0, min(n, MAX_WORKERS - cur_len))
                    now_s = time.time()
                    for j in range(can_add):
                        slot_id = cur_len + j
                        _STATE["workers"].append({
                            "id": slot_id + 1,
                            "state": "idle",
                            "label": "Đang chờ việc",
                            "chunk": None,
                            "chunks_total": 0,
                            "file": "",
                            "code": "",
                            "key_index": None,
                            "key_mask": "",
                            "retries": 0,
                            "started_at": None,
                            "updated_at": now_s,
                            "last_done": None,
                        })
                        t = threading.Thread(target=_lane_worker, args=(slot_id,), daemon=True)
                        worker_threads.append(t)
                        new_threads.append(t)
            for t in new_threads:
                t.start()
            return len(new_threads)

        def _on_live_keys(raw):
            if STOP_EVENT.is_set() or fatal_err[0] is not None:
                return
            added = key_pool.add_keys(raw)
            if not added:
                return
            target = max(1, min(MAX_WORKERS, parallel_per_key * max(1, key_pool.healthy_count())))
            with LOCK:
                cur_w = len(_STATE["workers"])
            spawned = _spawn_workers(max(0, target - cur_w))
            total_w = cur_w + spawned
            want_inflight = max(2, min(6, (total_w // 4) + 1))
            with threads_lock:
                while inflight_cap[0] < want_inflight:
                    inflight_cap[0] += 1
                    lecture_sem.release()
            with LOCK:
                _sync_active_state()
            _log(
                f"Nạp nóng +{len(added)} key mới → {key_pool.healthy_count()}/{len(key_pool.keys)} key sống · "
                f"+{spawned} luồng (tổng {total_w} luồng)"
            )

        _spawn_workers(effective_parallel)
        with LOCK:
            _ADD_LIVE_KEYS_FN = _on_live_keys

        try:
            for it in batch:
                acquired = False
                while not STOP_EVENT.is_set() and fatal_err[0] is None:
                    if lecture_sem.acquire(timeout=0.25):
                        acquired = True
                        break
                if not acquired:
                    break

                job = it["job"]
                code = it["code"]
                gemini_md = Path(it["gemini_md"])
                work = _APP / "work" / f"bf-{job['id']}"
                shutil.rmtree(work, ignore_errors=True)
                work.mkdir(parents=True, exist_ok=True)
                cache_dir = cache_root / job["id"]
                cache_dir.mkdir(parents=True, exist_ok=True)

                try:
                    with LOCK:
                        if not active_lecs:
                            _STATE["current"] = {
                                "name": it["name"],
                                "code": code,
                                "chunk": 0,
                                "chunks_total": 0,
                                "stage": "Đang tách audio…",
                            }
                    vocab = gemini_transcribe.build_custom_vocabulary(_APP, _CFG, code, use_glossary=use_glossary)
                    plan, offset = [], 0.0
                    for si, s in enumerate(job["sources"]):
                        if STOP_EVENT.is_set() or fatal_err[0] is not None:
                            raise gemini_transcribe.CancelledError()
                        chunks = gemini_transcribe.split_audio_for_gemini(
                            s["path"], work, chunk_minutes,
                            ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin,
                            start=s.get("start"), end=s.get("end"), prefix=f"src{si}",
                        )
                        for c in chunks:
                            plan.append({"src": si, "path": c["path"], "offset": offset + c["offset"], "duration": c["duration"]})
                        offset += sum(c["duration"] for c in chunks)
                except gemini_transcribe.CancelledError:
                    shutil.rmtree(work, ignore_errors=True)
                    lecture_sem.release()
                    break
                except Exception as exc:
                    shutil.rmtree(work, ignore_errors=True)
                    lecture_sem.release()
                    with err_lock:
                        if fatal_err[0] is None:
                            fatal_err[0] = exc
                            fatal_tb[0] = traceback.format_exc()
                    STOP_EVENT.set()
                    break

                total_chunks = len(plan)
                if total_chunks == 0:
                    shutil.rmtree(work, ignore_errors=True)
                    lecture_sem.release()
                    continue

                lec = {
                    "id": job["id"],
                    "job": job,
                    "name": it["name"],
                    "code": code,
                    "gemini_md": gemini_md,
                    "work": work,
                    "cache_dir": cache_dir,
                    "vocab": vocab,
                    "offset": offset,
                    "total_chunks": total_chunks,
                    "done_count": 0,
                    "results": [None] * total_chunks,
                    "chunks": [
                        {
                            "index": k + 1,
                            "state": "cached" if (cache_dir / f"chunk_{k:03d}.json").is_file() else "queued",
                            "worker": None,
                            "key_index": None,
                        }
                        for k in range(total_chunks)
                    ],
                    "lock": threading.Lock(),
                }
                with LOCK:
                    active_lecs[job["id"]] = lec
                    _sync_active_state()
                _log(f"Nạp vào hàng chờ: {it['name']} ({offset/60:.1f} phút · {total_chunks} khúc · {len(vocab)} từ khoá)")

                aborted = False
                for k, item in enumerate(plan):
                    enqueued = False
                    while not STOP_EVENT.is_set() and fatal_err[0] is None:
                        try:
                            chunk_queue.put((lec, k, item), timeout=0.25)
                            enqueued = True
                            break
                        except queue.Full:
                            continue
                    if not enqueued:
                        aborted = True
                        break
                if aborted:
                    break
        finally:
            producer_done.set()
            joined = set()
            while True:
                with threads_lock:
                    pending_threads = [t for t in worker_threads if id(t) not in joined]
                if not pending_threads:
                    break
                for t in pending_threads:
                    t.join()
                    joined.add(id(t))

        if fatal_err[0] is not None:
            with LOCK:
                _STATE["error"] = str(fatal_err[0])
            _log(f"LỖI DỪNG: {fatal_err[0]}")
            (_APP / "logs").mkdir(exist_ok=True)
            with open(_APP / "logs" / "errors.log", "a", encoding="utf-8") as f:
                f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] backfill\n{fatal_tb[0] or fatal_err[0]}")
        elif STOP_EVENT.is_set():
            _log("Đã dừng theo yêu cầu.")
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
            _ADD_LIVE_KEYS_FN = None
            for lec in list(active_lecs.values()):
                shutil.rmtree(lec["work"], ignore_errors=True)
            active_lecs.clear()
            if key_pool is not None:
                for snap in key_pool.snapshot():
                    k = key_pool.keys[snap["index"]]
                    st = snap["status"]
                    _KEY_STATUS[k] = {
                        "status": "ok" if st == "active" else st,
                        "error": snap["error"],
                        "done": int(snap.get("done") or 0),
                    }
            end_state = "error" if _STATE["error"] else "idle"
            for w in _STATE["workers"]:
                if w.get("state") in ("tpm", "uploading", "transcribing", "retrying", "switching_key"):
                    w["state"] = end_state
                    w["started_at"] = None
                    if end_state == "error":
                        w["label"] = "Dừng do lỗi"
                    else:
                        w["label"] = "Đã dừng"
                    w["updated_at"] = time.time()
            _ACTIVE_POOL = None
            _STATE["running"] = False
            _STATE["stopping"] = False
            _STATE["current"] = None
