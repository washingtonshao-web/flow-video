"""Local media work: collect downloads, automatic QC metrics, review strips, assembly. ffmpeg, plus media-pipeline's
RIFE 4.7 for the 24 -> 30 fps conversion when that package is installed."""
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from common import browser_prefs, ffmpeg, ffprobe, font, mp_import, mp_root



def _run(args, check=True):
    if args and args[0] in ("ffmpeg", "ffprobe"):
        args = [ffmpeg() if args[0] == "ffmpeg" else ffprobe(), *args[1:]]
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", check=check)


def probe(path: Path) -> dict:
    out = _run(["ffprobe", "-v", "error", "-show_entries",
                "stream=codec_type,width,height,r_frame_rate:format=duration", "-of", "json", str(path)]).stdout
    j = json.loads(out)
    v = next((s for s in j["streams"] if s["codec_type"] == "video"), {})
    num, _, den = (v.get("r_frame_rate") or "0/1").partition("/")
    fps = round(float(num) / float(den or 1), 3) if float(den or 1) else 0
    return {"duration": round(float(j["format"]["duration"]), 2), "width": v.get("width"), "height": v.get("height"),
            "fps": fps, "audio": any(s["codec_type"] == "audio" for s in j["streams"])}


# ---------- downloads ----------

def download_dir() -> Path:
    """The browser's configured download folder (falls back to ~/Downloads)."""
    for prefs in browser_prefs():
        try:
            d = json.loads(prefs.read_text(encoding="utf-8")).get("download", {}).get("default_directory")
            if d and Path(d).exists():
                return Path(d)
        except Exception:
            pass
    return Path.home() / "Downloads"


def _slug(label: str) -> str:
    return re.sub(r"[\s]+", "_", label.replace("…", "").strip())


def collect(job: Path, items: list[dict], wait_s: int = 30) -> list[dict]:
    """items: [{shot_id, label}] -> move newest matching mp4 from the download folder to job/clips/<shot_id>.mp4."""
    src, out = download_dir(), []
    (job / "clips").mkdir(exist_ok=True)
    for it in items:
        key, dest, found = _slug(it["label"]).lower(), job / "clips" / f"{it['shot_id']}.mp4", None
        deadline = time.time() + wait_s
        while time.time() < deadline and not found:
            cands = sorted((p for p in src.glob("*.mp4") if p.name.lower().startswith(key[:40])),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            if cands and not list(src.glob("*.crdownload")):
                found = cands[0]
            else:
                time.sleep(1)
        if found:
            shutil.move(str(found), dest)
            out.append({"shot_id": it["shot_id"], "file": str(dest), **probe(dest)})
        else:
            out.append({"shot_id": it["shot_id"], "error": f"no download matching '{it['label']}' in {src}"})
    return out


# ---------- QC ----------

def metrics(clip: Path) -> dict:
    """Automatic checks, no model tokens: black frames, freezes, in-shot cuts, silence, peak level."""
    info = probe(clip)
    # scdet 10: Omni's in-clip jump cuts score ~13-27; smooth camera moves stay well below 10
    vf = "blackdetect=d=0.3:pix_th=0.10,freezedetect=n=0.003:d=1.2,scdet=threshold=10:sc_pass=0"
    log = _run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(clip), "-vf", vf,
                "-af", "silencedetect=n=-50dB:d=2,volumedetect", "-f", "null", "-"], check=False).stderr
    black = [float(x) for x in re.findall(r"black_duration:([\d.]+)", log)]
    freezes = [float(x) for x in re.findall(r"freeze_duration: ([\d.]+)", log)]
    cuts = [round(float(x), 2) for x in re.findall(r"lavfi\.scd\.time: ([\d.]+)", log)]
    silences = [float(x) for x in re.findall(r"silence_duration: ([\d.]+)", log)]
    peak = re.search(r"max_volume: (-?[\d.]+) dB", log)
    flags = []
    if info["height"] and info["height"] < 700: flags.append("low_res")
    if not info["audio"]: flags.append("no_audio")
    if sum(black) > 0.5: flags.append("black_frames")
    if sum(freezes) > 1.5: flags.append("frozen")
    if cuts: flags.append("in_shot_cuts")
    if sum(silences) > info["duration"] * 0.6: flags.append("mostly_silent")
    if peak and float(peak.group(1)) > -0.1: flags.append("audio_clipped")
    # longest uncut segment, minus 0.15 s at each edge: a ready-made trim if the shot contains jump cuts
    bounds = [0.0, *[c for c in cuts if 0.3 < c < info["duration"] - 0.3], info["duration"]]
    a, b = max(zip(bounds, bounds[1:]), key=lambda s: s[1] - s[0])
    trim = [round(a + (0.15 if a > 0 else 0), 2), round(b - (0.15 if b < info["duration"] else 0), 2)]
    return {**info, "black_s": round(sum(black), 2), "freeze_s": round(sum(freezes), 2), "cuts_at": cuts,
            "silence_s": round(sum(silences), 2), "peak_db": float(peak.group(1)) if peak else None,
            "suggest_trim": trim if cuts else None, "flags": flags}


def strip(clip: Path, out: Path, frames: int = 4, width: int = 384) -> Path:
    d = probe(clip)["duration"]
    _run(["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-vf",
          f"fps={frames}/{d},scale={width}:-2,tile={frames}x1", "-frames:v", "1", str(out)])
    return out


def review(job: Path, shot_ids: list[str] | None = None, frames: int = 4) -> dict:
    """Per-shot metrics + one stacked review sheet (one 4-frame strip per shot) for the agent to look at."""
    clips = sorted((job / "clips").glob("*.mp4"))
    if shot_ids:
        clips = [c for c in clips if c.stem in shot_ids]
    rdir = job / "review"
    rdir.mkdir(exist_ok=True)
    res, strips = {}, []
    for c in clips:
        res[c.stem] = metrics(c)
        strips.append(strip(c, rdir / f"{c.stem}.jpg", frames))
    sheet = rdir / "sheet.jpg"
    if strips:
        args = ["ffmpeg", "-v", "error", "-y"]
        for s in strips:
            args += ["-i", str(s)]
        args += ["-filter_complex", f"vstack=inputs={len(strips)}" if len(strips) > 1 else "null", str(sheet)]
        _run(args)
    (rdir / "metrics.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    return {"sheet": str(sheet), "rows_top_to_bottom": [c.stem for c in clips], "metrics": res}


def seams(job: Path, order: list[str]) -> str:
    """Last frame of shot N beside first frame of shot N+1, one row per cut — continuity check."""
    rdir = job / "review"
    rows = []
    for a, b in zip(order, order[1:]):
        ca, cb = job / "clips" / f"{a}.mp4", job / "clips" / f"{b}.mp4"
        row = rdir / f"seam_{a}_{b}.jpg"
        _run(["ffmpeg", "-v", "error", "-y", "-sseof", "-0.1", "-i", str(ca), "-i", str(cb), "-filter_complex",
              "[0:v]scale=384:-2,trim=end_frame=1[a];[1:v]scale=384:-2,trim=end_frame=1[b];[a][b]hstack",
              "-frames:v", "1", str(row)])
        rows.append(row)
    out = rdir / "seams.jpg"
    if rows:
        args = ["ffmpeg", "-v", "error", "-y"]
        for r in rows:
            args += ["-i", str(r)]
        args += ["-filter_complex", f"vstack=inputs={len(rows)}" if len(rows) > 1 else "null", str(out)]
        _run(args)
    return str(out)


# ---------- assembly ----------

MASTER_FPS = 30   # masters are 30 fps: even on 60 Hz and 120 Hz screens (24 fps judders on 60 Hz); Flow clips are 24 fps
TRANSITIONS = ("cut", "fade", "fadewhite", "fadeblack", "dissolve")
LUFS, TRUE_PEAK = -16, -1.5   # delivered ceiling; loudnorm aims 0.3 dB lower so the AAC encode stays under it


def _card(lines, dur, fps):
    draws = ",".join(f"drawtext=" + (f"fontfile='{f}':" if f else "") + f"text='{t}':fontsize={s}:fontcolor={c}:x=(w-text_w)/2:y={y}"
                     for t, f, s, y, c in lines)
    return (f"color=c=black:s=1920x1080:r={fps}:d={dur},{draws},fade=t=in:st=0:d=0.5,"
            f"fade=t=out:st={dur - 0.5}:d=0.5,format=yuv420p,setsar=1")


@contextlib.contextmanager
def _stdout_to_stderr():
    """The MCP channel is this process's stdout: keep anything a helper (or its child processes) prints off it."""
    sys.stdout.flush()
    saved = os.dup(1)
    os.dup2(2, 1)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield
    finally:
        sys.stderr.flush()
        os.dup2(saved, 1)
        os.close(saved)


def _same_rate(a: float, b: float) -> bool:
    return abs(a - b) < 0.01


def _conform_rife(job: Path, clips: dict, info: dict, fps: int) -> tuple[dict, str]:
    """{shot_id: video file at `fps`} made with RIFE 4.7 (media-pipeline's mp.rife on the CUDA pool), cached in
    job/clips30 next to their sources. A shot missing from the result has no interpolated version; the note says why."""
    rife = mp_import("rife")
    if rife is None:
        return {}, ("media-pipeline is not installed on this machine" if not mp_root()
                    else "media-pipeline's mp.rife could not be imported (numpy missing?)")
    cdir = job / f"clips{fps}"
    cdir.mkdir(exist_ok=True)
    ready, todo = {}, []
    for sid, clip in clips.items():
        if _same_rate(info[sid]["fps"], fps):
            ready[sid] = clip
            continue
        dst = cdir / f"{sid}.mp4"
        if dst.exists() and dst.stat().st_mtime >= clip.stat().st_mtime and _same_rate(probe(dst)["fps"], fps):
            ready[sid] = dst
            continue
        # conform: every output frame at i/fps of the source, in-betweens synthesised by RIFE; `frames` is only a cap
        todo.append((sid, clip, dst, {"mode": "conform", "fps": fps, "speed": 1.0, "frames": 10 ** 7}))
    note = ""
    if todo:
        # mp.rife's worker calls ffmpeg/ffprobe by name: make sure the plugin's own copy is found
        os.environ["PATH"] = str(Path(ffmpeg()).parent) + os.pathsep + os.environ.get("PATH", "")
        try:
            with _stdout_to_stderr():
                made = rife.interpolate([(c, d, s) for _, c, d, s in todo], cdir)
        except Exception as e:
            made, note = set(), f"RIFE failed: {type(e).__name__}: {e}"
        for sid, _, dst, _ in todo:
            if Path(dst) in made and _same_rate(probe(dst)["fps"], fps):
                ready[sid] = dst
        missing = [sid for sid, *_ in todo if sid not in ready]
        if missing and not note:
            note = "RIFE made no clip for " + ", ".join(missing) + " (no free CUDA card with RIFE installed?)"
    return ready, note


def _master_audio(out: Path) -> dict:
    """Set the audio of `out` to -16 LUFS with true peaks under -1.5 dBTP, video copied.

    Measured, not guessed: one linear gain to the target loudness, then a limiter run at 4x the sample rate (so it
    catches inter-sample peaks) with its ceiling 1 dB under the target. ffmpeg's loudnorm was tried first and left
    0.0 dBTP on Flow audio after a silent title (its dynamic mode ramps up the gain during silence). If the AAC
    encode still overshoots, the ceiling drops by the overshoot and the pass runs once more from the same source."""
    loud = loudness(out)
    if loud.get("lufs") is None:                      # silent film (all GPU clips): nothing to level
        return loud
    src = out.with_name(out.stem + ".premaster" + out.suffix)
    out.replace(src)
    gain, ceil = LUFS - loud["lufs"], TRUE_PEAK - 1.0
    for _ in range(3):
        af = (f"volume={gain:.2f}dB,aresample=192000,alimiter=limit={10 ** (ceil / 20):.4f}:attack=2:release=60:"
              f"level=false,aresample=48000")
        _run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-af", af,
              "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)])
        loud = loudness(out)
        tp, i = loud.get("true_peak_dbtp") or -99, loud.get("lufs") or LUFS
        if tp <= TRUE_PEAK and abs(i - LUFS) <= 0.5:
            break
        if tp > TRUE_PEAK:
            ceil -= tp - TRUE_PEAK + 0.2
        if abs(i - LUFS) > 0.5:
            gain += LUFS - i
    src.unlink(missing_ok=True)
    return loud


def loudness(path: Path) -> dict:
    """Integrated loudness (LUFS) and true peak (dBTP) of the file's audio, measured with ffmpeg's ebur128."""
    log = _run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-vn", "-af", "ebur128=peak=true",
                "-f", "null", "-"], check=False).stderr
    s = log[log.rfind("Summary:"):]
    i = re.search(r"I:\s+(-?[\d.]+|-inf) LUFS", s)
    tp = re.search(r"True peak:\s+Peak:\s+(-?[\d.]+|-inf) dBFS", s)
    num = lambda m: float(m.group(1)) if m and m.group(1) != "-inf" else None
    return {"lufs": num(i), "true_peak_dbtp": num(tp)}


def assemble(job: Path, order: list[str], trims: dict | None = None, transition: str = "cut",
             t_len: float = 0.25, title: str | None = None, subtitle: str | None = None,
             aspect: str = "16:9", out_name: str = "final.mp4", fps: int = MASTER_FPS) -> dict:
    """Trim, join (a straight cut by default), master at 30 fps, normalise loudness (-16 LUFS, -1.5 dBTP), final sheet.

    Frame rate: 24 fps clips become 30 fps with RIFE 4.7 when media-pipeline is installed (cached in job/clips30);
    otherwise the whole film keeps the clips' native rate (never 30 by repeating frames). Size: a clip already at the
    master size (Flow's 1080p download) is used as it is; other sizes are scaled (Lanczos) and cropped; no sharpening."""
    trims = trims or {}
    if transition not in TRANSITIONS:
        raise ValueError(f"transition must be one of {', '.join(TRANSITIONS)}")
    W, H = (1920, 1080) if aspect == "16:9" else (1080, 1920)
    clips = {sid: job / "clips" / f"{sid}.mp4" for sid in order}
    info = {sid: probe(c) for sid, c in clips.items()}
    vsrc, note = _conform_rife(job, clips, info, fps)
    if all(sid in vsrc for sid in order):
        rate, method = fps, "rife47"
    else:
        rates = [info[s]["fps"] for s in order]
        rate = max(set(rates), key=rates.count)            # Flow: 24
        rate = int(rate) if float(rate).is_integer() else rate
        vsrc, method = {}, "native"
        note = (note + "; " if note else "") + f"kept the clips' native {rate:g} fps for the whole film"
    inputs, f, durs, per_clip = [], [], [], {}

    def add(p: Path) -> int:
        inputs.extend(["-i", str(p)])
        return len(inputs) // 2 - 1

    k = 0
    if title:
        lines = [(title, font(True), 88, "(h/2)-90", "white")]
        if subtitle:
            lines.append((subtitle, font(), 36, "(h/2)+30", "0xCCCCCC"))
        f.append(_card(lines, 3.0, rate).replace("1920x1080", f"{W}x{H}") + f"[v{k}]")
        f.append(f"anullsrc=r=48000:cl=stereo,atrim=0:3[a{k}]")
        durs.append(3.0)
        k += 1
    for sid in order:
        clip, ci = clips[sid], info[sid]
        vfile = vsrc.get(sid, clip)
        vi = add(vfile)
        vdur = ci["duration"] if vfile == clip else probe(vfile)["duration"]
        a, b = trims.get(sid, [0, vdur])
        a = float(a)
        dur = min(float(b), vdur, ci["duration"]) - a
        steps = []
        if (ci["width"], ci["height"]) != (W, H):        # only clips of another size; Flow's 1080p is left untouched
            steps.append(f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H}")
        src_rate = rate if vfile != clip else ci["fps"]
        how = "rife47" if vfile != clip else ("native" if _same_rate(src_rate, rate) else
                                               f"resampled {src_rate:g}->{rate:g} fps (nearest frame)")
        per_clip[sid] = {"fps": how, "scaled": bool(steps)}
        # fps= below only fixes the time base for the joins: the input is already at `rate` unless `how` says otherwise
        f.append(f"[{vi}:v]trim={a}:{a + dur},setpts=PTS-STARTPTS," + "".join(s + "," for s in steps) +
                 f"fps={rate},format=yuv420p,setsar=1[v{k}]")
        if ci["audio"]:
            ai = vi if vfile == clip else add(clip)
            # level each clip first (Omni clips differ by >10 dB and often peak at 0 dBFS), then soft-limit
            chain = (f"[{ai}:a]atrim={a}:{a + dur},asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo,"
                     f"loudnorm=I=-16:TP=-2:LRA=11,aresample=48000,alimiter=limit=0.8:level=false,"
                     f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f}")
            if transition == "cut":                    # 10 ms ramps: no click where two clips' sound meets
                chain += f",afade=t=in:d=0.01,afade=t=out:st={max(dur - 0.01, 0):.3f}:d=0.01"
            f.append(chain + f"[a{k}]")
        else:                                          # GPU-route (H3) clips are silent
            f.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{dur:.3f}[a{k}]")
        durs.append(dur)
        k += 1
    if transition == "cut":
        f.append("".join(f"[v{j}][a{j}]" for j in range(k)) + f"concat=n={k}:v=1:a=1[vcat][acat]")
        pv, pa, acc = "vcat", "acat", sum(durs)
    else:
        pv, pa, acc = "v0", "a0", durs[0]
        for j in range(1, k):
            tr = "fade" if (title and j == 1) else transition
            f.append(f"[{pv}][v{j}]xfade=transition={tr}:duration={t_len}:offset={acc - t_len:.3f}[xv{j}]")
            f.append(f"[{pa}][a{j}]acrossfade=d={t_len}[xa{j}]")
            pv, pa, acc = f"xv{j}", f"xa{j}", acc + durs[j] - t_len
    f.append(f"[{pa}]aresample=48000[aout]")      # loudness is set afterwards by _master_audio
    script = job / "review" / "filter.txt"
    script.parent.mkdir(exist_ok=True)
    script.write_text(";\n".join(f), encoding="utf-8")
    out = job / out_name
    _run(["ffmpeg", "-v", "error", "-y", *inputs, "-/filter_complex", str(script), "-map", f"[{pv}]",
          "-map", "[aout]", "-c:v", "libx264", "-preset", "slow", "-crf", "18", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)])
    loud = _master_audio(out)
    sheet = job / "review" / "final_sheet.jpg"
    n = max(4, min(24, int(acc // 3)))
    cols = 6 if n > 6 else n
    rows = -(-n // cols)
    _run(["ffmpeg", "-v", "error", "-y", "-i", str(out), "-vf",
          f"fps={n}/{acc:.2f},scale=320:-2,tile={cols}x{rows}", "-frames:v", "1", str(sheet)])
    return {"file": str(out), "duration": round(acc, 1), "size_mb": round(out.stat().st_size / 1e6, 1),
            "fps": rate, "fps_method": method, **({"fps_note": note} if note else {}), "transition": transition,
            "clips": per_clip, "loudness": loud, "sheet": str(sheet), "metrics": metrics(out)}
