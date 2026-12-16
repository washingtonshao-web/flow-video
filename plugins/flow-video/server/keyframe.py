"""Keyframes via ChatGPT image generation (Codex desktop CLI, ChatGPT subscription — no API spend).

No model is pinned: Codex uses its own configured default (the newest it ships with).
Set VIDEO_MCP_GPT_MODEL to force one.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

from common import codex_exe


def codex_router() -> str:
    """marathon's codex_worker.py (Claude's or Codex's synced skills), or "" when this PC has neither."""
    for home in (".claude", ".codex"):
        p = Path.home() / home / "skills" / "marathon" / "scripts" / "codex_worker.py"
        if p.is_file():
            return str(p)
    return ""


def generate(job: Path, shot_id: str, prompt: str, aspect: str = "16:9", ref_image: str | None = None) -> dict:
    exe = codex_exe()
    if not exe:
        return {"ok": False, "error": "Codex CLI not found"}
    kdir = job / "keyframes"
    kdir.mkdir(exist_ok=True)
    # job-unique name: Flow lists uploads by file name, so "s1.png" from two jobs would be ambiguous in its picker
    stem = f"{job.name}_{shot_id}"
    target = kdir / f"{stem}.png"
    n = 2
    while target.exists():                       # never overwrite
        target = kdir / f"{stem}_v{n}.png"
        n += 1
    orient = "16:9 landscape" if aspect == "16:9" else "9:16 portrait"
    ask = (f"Use built-in image_gen at the largest size and highest quality available: {prompt} "
           f"Aspect ratio {orient}. A frame from a moving shot, caught with the action already under way rather than posed, "
           f"no text, no watermark. "
           f"Copy the PNG to {target.as_posix()}; reply only with the path and pixel size.")
    # The keyframes folder is the working folder, so a call that runs on another PC copies only that folder.
    flags = ["--skip-git-repo-check", "--ephemeral", "-s", "workspace-write", "-C", str(kdir)]
    router = codex_router()
    # marathon's codex_worker moves through the ChatGPT subscriptions: this PC's, then the other PCs' (each keeps a 5%
    # reserve; the call runs there on a copy of the folder, the PNG comes back and nothing stays there)
    cmd = ([sys.executable, router, "exec", "--plain", "--subscriptions-only", "--minutes", "15", "--", *flags]
           if router else [exe, "exec", "-c", "service_tier=default", *flags])
    if os.environ.get("VIDEO_MCP_GPT_MODEL"):
        cmd += ["-m", os.environ["VIDEO_MCP_GPT_MODEL"]]
    if ref_image:
        cmd += ["-i", ref_image]
    cmd.append(ask)
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, timeout=2700 if router else 900)
    tokens = re.search(r"tokens used\s*\n?\s*([\d,]+)", p.stdout + p.stderr)
    if not target.exists():
        return {"ok": False, "error": (p.stdout + p.stderr)[-800:]}
    return {"ok": True, "file": str(target), "gpt_tokens": int(tokens.group(1).replace(",", "")) if tokens else None}
