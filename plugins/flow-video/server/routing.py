"""Which shots Flow makes and which go to the GPU pool, decided on the live Flow balance.

Rule (the owner's, 2026-12-13): Flow first while it has credits. A shot whose reserve does not fit in what is left goes
to the GPU pool (media-pipeline's H3 route: own RTX 5070s, then the cloud cards), without asking anyone and without
stopping. Reserve = Flow cost x takes x 1.2 (takes: 1 a shot, 2 for a shot marked `key`). The paid API is never chosen
here; it stays behind api_quote / api_generate and the user's approval.

Constants come from media-pipeline's mp/standard.py when it is installed (so the plugin and the owner's other tools
cannot drift apart); the fallbacks below are the same numbers for machines without it.
"""
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

from common import IS_WIN, mp_import, mp_root

DEFAULT_S, MAX_S, END_FRAME_MAX_S = 10, 15, 10
RESERVE = 1.2
TAKES = {"ordinary": 1, "key": 2}
H3_SECONDS = 8            # the cloud cards' verified H3 take; mp.standard.TAKE['h3_cloud']['verified'] wins


def _std():
    return mp_import("standard")


def flow_credits(seconds: float) -> int:
    """One Omni 1.2 Flash 720p take plus Flow's 1080p download: 3 a second to 10 s, 6 a second from 11 s, and the
    upscale 1 a second over 10 s (10 s = 30, 15 s = 65)."""
    std = _std()
    if std and hasattr(std, "flow_credits"):
        return int(std.flow_credits(seconds))
    s = math.ceil(float(seconds))
    return (3 * s if s <= 10 else 30 + 6 * (s - 10)) + max(0, s - 10)


def shot_id(shot: dict) -> str:
    return str(shot.get("id") or shot.get("shot_id"))


def shot_seconds(shot: dict) -> int:
    """Clip length asked of Flow: 10 s unless the shot names one; 3-15 s; an end-frame (first+last) shot <= 10 s."""
    s = int(math.ceil(float(shot.get("seconds") or shot.get("duration") or DEFAULT_S)))
    s = max(3, min(MAX_S, s))
    if shot.get("end_frame") or shot.get("last_image") or shot.get("last_frame"):
        s = min(s, END_FRAME_MAX_S)
    return s


def takes(shot: dict) -> int:
    if shot.get("takes"):
        return int(shot["takes"])
    return TAKES["key"] if shot.get("key") else TAKES["ordinary"]


def keyframe_of(job: Path, shot: dict) -> Path | None:
    """The shot's keyframe: its `keyframe` field, else the newest job/keyframes/<job>_<id>[ _vN].png."""
    if shot.get("keyframe") and Path(shot["keyframe"]).is_file():
        return Path(shot["keyframe"]).resolve()
    sid, kdir = shot_id(shot), job / "keyframes"
    cands = [*kdir.glob(f"{job.name}_{sid}.png"), *kdir.glob(f"{job.name}_{sid}_v*.png")]
    return max(cands, key=lambda p: p.stat().st_mtime).resolve() if cands else None


def plan(job: Path, balance: int, keep: int = 0) -> list[dict]:
    """One row per shot in storyboard order. The batch goes to Flow as a whole when the balance (less `keep`) covers
    every Flow shot's reserve (cost x takes x 1.2); otherwise the whole batch goes to the GPU pool, so a film is not
    half one look and half the other (media-standard). Shots assigned to the GPU go there either way."""
    shots = json.loads((job / "job.json").read_text(encoding="utf-8"))["shots"]
    reserve_x = getattr(_std(), "FLOW_RESERVE", RESERVE)
    left, rows = int(balance) - int(keep), []
    for sh in shots:
        secs, n = shot_seconds(sh), takes(sh)
        cost = flow_credits(secs)
        need = math.ceil(cost * n * reserve_x)
        row = {"id": shot_id(sh), "seconds": secs, "takes": n, "credits_each": cost, "reserve": need}
        if sh.get("route") == "gpu":
            row.update(route="gpu", why="assigned to the GPU (refused, private or LoRA shot)")
        else:
            row.update(route="flow", why="")
        rows.append(row)
    total = sum(r["reserve"] for r in rows if r["route"] == "flow")
    if total > left:
        for r in rows:
            if r["route"] == "flow":
                r.update(route="gpu", why=f"Flow credits short for the batch: needs {total} (cost x takes x "
                                          f"{reserve_x:g}), {left} left; the whole batch goes to the GPU pool")
    return rows


def _alive(pid: int) -> bool:
    if IS_WIN:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))      # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259           # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _launch(gdir: Path, args: list[str]) -> dict:
    """Start `python -m mp.flow_batch ARGS` in the background (no window), logging to gdir/flow_batch.log."""
    root = mp_root()
    env = {**os.environ, "PYTHONPATH": str(root) + os.pathsep + os.environ.get("PYTHONPATH", ""),
           "PYTHONIOENCODING": "utf-8"}
    cmd = [sys.executable, "-m", "mp.flow_batch", *args]
    log = open(gdir / "flow_batch.log", "a", encoding="utf-8")
    log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(cmd)}\n")
    log.flush()
    kw = dict(cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    if IS_WIN:
        base = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:   # outlive this server when the client closes it
            p = subprocess.Popen(cmd, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
        except OSError:
            p = subprocess.Popen(cmd, creationflags=base, **kw)
    else:
        p = subprocess.Popen(cmd, start_new_session=True, **kw)
    log.close()
    info = {"pid": p.pid, "cmd": cmd, "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    (gdir / "runner.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    return info


def send_gpu(job: Path, rows: list[dict]) -> dict | None:
    """Queue the GPU rows as one H3 batch with media-pipeline's flow_batch (`--only gpu`): it submits to the GPU queue,
    waits for the cards and pulls the clips into job/gpu/<id>.mp4 (silent; gpu_collect copies them into clips)."""
    ids = [r["id"] for r in rows if r["route"] == "gpu"]
    if not ids:
        return None
    if not mp_root():
        return {"ok": False, "ids": ids,
                "error": "media-pipeline is not installed on this machine (set MP_ROOT): the GPU shots were not "
                         "queued; carry on with the Flow shots"}
    meta = json.loads((job / "job.json").read_text(encoding="utf-8"))
    by_id = {shot_id(s): s for s in meta["shots"]}
    std = _std()
    h3_s = getattr(std, "TAKE", {}).get("h3_cloud", {}).get("verified", H3_SECONDS) if std else H3_SECONDS
    items, no_key = [], []
    for sid in ids:
        sh = by_id[sid]
        img = keyframe_of(job, sh)
        if not img:                      # H3 is image-to-video: a shot needs its keyframe first
            no_key.append(sid)
            continue
        it = {"id": sid, "image": str(img), "prompt": sh.get("prompt", ""),
              "seconds": min(shot_seconds(sh), int(h3_s)), "takes": takes(sh)}
        if sh.get("key"):
            it["key"] = True
        last = sh.get("last_image") or sh.get("last_frame")
        if last and Path(last).is_file():
            it["last_image"] = str(Path(last).resolve())
        items.append(it)
    res = {"ok": bool(items), "ids": [i["id"] for i in items]}
    if no_key:
        res["no_keyframe"] = no_key
        res["note"] = "make a keyframe for these with keyframe(), then call route again for them"
    if not items:
        return res
    gdir = job / "gpu"
    gdir.mkdir(exist_ok=True)
    spec = gdir / "spec.json"
    spec.write_text(json.dumps({"style": meta.get("style", ""), "items": items}, ensure_ascii=False, indent=1),
                    encoding="utf-8")
    res["runner"] = _launch(gdir, ["run", str(spec), "--out", str(gdir), "--only", "gpu", "--project", job.name])
    res["log"] = str(gdir / "flow_batch.log")
    return res


def route(job: Path, balance: int, keep: int = 0, start_gpu: bool = True) -> dict:
    rows = plan(job, balance, keep)
    flow = [r for r in rows if r["route"] == "flow"]
    out = {"balance": int(balance), "keep": int(keep), "flow_reserve": sum(r["reserve"] for r in flow),
           "flow": [r["id"] for r in flow], "gpu": [r["id"] for r in rows if r["route"] == "gpu"], "shots": rows}
    if start_gpu:
        g = send_gpu(job, rows)
        if g is not None:
            out["gpu_job"] = g
    out["next"] = ("generate the Flow shots now; the GPU shots run in the background - call gpu_collect(job) "
                   "before review/assemble" if out["gpu"] else "generate every shot in Flow")
    return out


def gpu_collect(job: Path) -> dict:
    """Copy finished GPU clips into job/clips; restart the background runner (flow_batch resume) if it died early."""
    gdir = job / "gpu"
    state_f = gdir / "flow_batch.json"
    if not state_f.is_file():
        return {"ok": False, "error": "no GPU batch in this job (route did not send one, or it has not started yet)",
                "log": str(gdir / "flow_batch.log")}
    state = json.loads(state_f.read_text(encoding="utf-8"))
    runner = json.loads((gdir / "runner.json").read_text(encoding="utf-8")) if (gdir / "runner.json").is_file() else {}
    alive = bool(runner.get("pid")) and _alive(runner["pid"])
    copied, shots = [], []
    for r in state.get("shots", []):
        src, dst = gdir / f"{r['id']}.mp4", job / "clips" / f"{r['id']}.mp4"
        if src.is_file() and (not dst.exists() or dst.stat().st_mtime < src.stat().st_mtime):
            dst.write_bytes(src.read_bytes())
            copied.append(r["id"])
        shots.append({k: r[k] for k in ("id", "state", "note", "gpu_job") if r.get(k)})
    pending = [s["id"] for s in shots if s.get("state") not in ("done", "failed")]
    queued = [g for g in state.get("gpu", []) if g.get("job") and g.get("state") not in ("done", "failed")]
    restarted = None
    if pending and queued and not alive and mp_root():
        restarted = _launch(gdir, ["resume", str(gdir)])
    errors = [g["error"] for g in state.get("gpu", []) if g.get("error")]
    return {"ok": not errors, "copied_to_clips": copied, "pending": pending, "runner_alive": alive,
            **({"restarted": restarted} if restarted else {}), **({"errors": errors} if errors else {}),
            "shots": shots, "log": str(gdir / "flow_batch.log")}
