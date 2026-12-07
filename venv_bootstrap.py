"""Self-heal the project virtualenv before scrape_daily.py imports third-party deps.

Why: the box's workspace persistence excludes `.venv/` and `venv/` (platform default
ignore list), so the venv vanishes whenever the box is restored/rehydrated. If
`.venv` is missing or its requirements stamp is stale, recreate it from
requirements.txt, then re-exec the script under `.venv/bin/python`.
Stdlib only.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path


def ensure_venv(root: Path, argv: list[str]) -> None:
    venv = root / ".venv"
    py = venv / "bin" / "python"
    req = root / "requirements.txt"
    stamp = venv / ".requirements.sha256"
    want = hashlib.sha256(req.read_bytes()).hexdigest() if req.exists() else ""

    if not py.exists():
        print(f"[venv_bootstrap] {venv} missing; creating it", file=sys.stderr)
        subprocess.check_call(["python3", "-m", "venv", str(venv)])
    if req.exists() and (not stamp.exists() or stamp.read_text().strip() != want):
        print("[venv_bootstrap] installing requirements.txt", file=sys.stderr)
        subprocess.check_call([str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", str(req)])
        stamp.write_text(want + "\n")

    in_venv = Path(sys.prefix).resolve() == venv.resolve()
    if not in_venv and os.environ.get("VENV_BOOTSTRAP_REEXEC") != "1":
        os.environ["VENV_BOOTSTRAP_REEXEC"] = "1"
        os.execv(str(py), [str(py), *argv])
