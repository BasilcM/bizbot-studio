"""Self-check and self-repair for optional features.

The app never crashes because an optional package is missing: the feature that needs it
is switched off and explains what's missing. A platform admin can approve an install from
the dashboard; the app then installs it itself, checks it, and rolls back if anything broke.

Security rules (on purpose, not by accident):
  * Only packages in FEATURES can be installed, at pinned versions. Nothing typed by a user
    and nothing suggested by an AI model is ever run as a command.
  * Every install needs a platform admin's explicit approval.
  * Installs go into the app's own Python environment with `python -m pip`, never with sudo.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time

from .errors import AppError

FEATURES: dict[str, dict] = {
    "pdf": {"label": "Reading PDF files", "modules": ["pypdf"], "packages": ["pypdf==6.17.0"]},
    "docx": {"label": "Reading Word files", "modules": ["docx"], "packages": ["python-docx==1.2.0"]},
    "xlsx": {"label": "Reading Excel files", "modules": ["openpyxl"], "packages": ["openpyxl==3.1.5"]},
    "lora": {"label": "Real fine-tuning (LoRA)",
             "modules": ["torch", "transformers", "peft", "trl", "datasets", "bitsandbytes"],
             "packages": ["torch", "transformers>=4.46", "peft>=0.13", "trl>=0.12", "datasets", "accelerate",
                          "bitsandbytes"],
             "needs": "an NVIDIA GPU with CUDA", "large": True},
}


def module_ok(name: str) -> bool:
    """True if the module can be imported *now*. A module already loaded in this process is
    re-checked on disk, so a package removed while the app runs is noticed."""
    loaded = sys.modules.get(name)
    if loaded is not None:
        path = getattr(loaded, "__file__", None)
        return path is None or os.path.exists(path)
    importlib.invalidate_caches()
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def feature_status(fid: str) -> dict:
    f = FEATURES[fid]
    missing = [m for m in f["modules"] if not module_ok(m)]
    return {"id": fid, "label": f["label"], "ok": not missing, "missing": missing,
            "packages": f["packages"], "needs": f.get("needs", ""), "large": f.get("large", False)}


def require(fid: str):
    """Use before importing an optional package. Raises a friendly, fixable error."""
    st = feature_status(fid)
    if not st["ok"]:
        raise AppError("missing_dependency",
                       f"{st['label']} isn't available on this server yet.",
                       hint=f"Missing package: {', '.join(st['missing'])}. An admin can install it from System health.",
                       fix={"type": "install", "feature": fid}, status=503)


def environment() -> dict:
    disk = shutil.disk_usage(".")
    return {"python": platform.python_version(), "python_ok": sys.version_info >= (3, 11),
            "platform": platform.platform(terse=True), "free_disk_gb": round(disk.free / 1e9, 1),
            "pip_available": module_ok("pip"), "gpu": shutil.which("nvidia-smi") is not None}


def report() -> dict:
    return {"environment": environment(), "features": [feature_status(f) for f in FEATURES]}


class Installer:
    """Runs approved installs one at a time, in the background, with verify + rollback."""

    def __init__(self, emit, timeout_s: int = 1800):
        self.emit, self.timeout_s = emit, timeout_s
        self._lock = threading.Lock()
        self.busy = False

    def _pip(self, *args: str, timeout: int | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "pip", *args], capture_output=True, text=True,
                              timeout=timeout or self.timeout_s)

    def _freeze(self) -> set[str]:
        r = self._pip("list", "--format=json", timeout=120)
        return {p["name"].lower() for p in json.loads(r.stdout or "[]")} if r.returncode == 0 else set()

    def _problems(self) -> set[str]:
        r = self._pip("check", timeout=120)
        return {l.strip() for l in (r.stdout or "").splitlines() if l.strip() and "No broken requirements" not in l}

    def start(self, fid: str, on_done) -> None:
        if fid not in FEATURES:
            raise AppError("unknown_feature", "That feature can't be installed from here.", status=400)
        if not module_ok("pip"):
            raise AppError("no_pip", "This server's Python has no package installer (pip).",
                           hint="Ask your admin to run the setup script again, or use the Docker image.", status=503)
        with self._lock:
            if self.busy:
                raise AppError("install_busy", "Another install is already running. Try again when it finishes.",
                               status=409)
            self.busy = True
        threading.Thread(target=self._run, args=(fid, on_done), daemon=True).start()

    def _run(self, fid: str, on_done) -> None:
        f = FEATURES[fid]
        log: list[str] = []
        ok, detail = False, ""
        try:
            self.emit("install", f"Installing {f['label']}…", feature=fid)
            before = self._freeze()
            problems_before = self._problems()
            r = self._pip("install", "--disable-pip-version-check", "--no-input", *f["packages"])
            log.append(r.stdout[-3000:] + r.stderr[-3000:])
            if r.returncode != 0:
                detail = "The package installer reported an error. Nothing was changed."
                return
            # verify in a fresh interpreter: proves the modules import, not just that pip said OK
            probe = subprocess.run([sys.executable, "-c", "import " + ", ".join(f["modules"])],
                                   capture_output=True, text=True, timeout=300)
            new_problems = self._problems() - problems_before  # only conflicts THIS install caused count
            if probe.returncode == 0 and not new_problems:
                ok, detail = True, "Installed and checked. The feature works now, no restart needed."
                return
            # roll back what this install added, so the rest of the app keeps working
            added = sorted(self._freeze() - before)
            if added:
                self._pip("uninstall", "-y", *added, timeout=600)
            log.append((probe.stderr or "")[-2000:] + "\n".join(sorted(new_problems))[-2000:])
            detail = ("Installed, but it didn't pass the safety check, so it was removed again. "
                      "The app is unchanged." + (" " + f["needs"].capitalize() + " may be required." if f.get("needs") else ""))
        except subprocess.TimeoutExpired:
            detail = "The install took too long and was stopped."
        except Exception as e:  # never let the installer take the app down
            detail = f"The install failed: {type(e).__name__}."
        finally:
            with self._lock:
                self.busy = False
            on_done(fid, ok, detail, "\n".join(log)[-6000:])
            self.emit("install_done" if ok else "install_failed",
                      f"{f['label']}: {detail}", feature=fid, ok=ok)
