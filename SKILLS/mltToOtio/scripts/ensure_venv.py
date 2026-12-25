#!/usr/bin/env python3
"""Create (first run) or reuse (later runs) the skill's local Python venv.

Stdlib only. Run with any Python 3.8+ interpreter:
    python scripts/ensure_venv.py
Prints the path to the venv's Python interpreter on stdout.
"""

from __future__ import annotations

import importlib.metadata
import os
import re
import subprocess
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
VENV_DIR = SKILL_DIR / "build" / "venv"
REQUIREMENTS = SKILL_DIR / "requirements.txt"


def venv_python_path() -> Path:
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def parse_requirements(path: Path) -> list[tuple[str, str | None]]:
    reqs: list[tuple[str, str | None]] = []
    if not path.is_file():
        return reqs
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+)(?:==([^\s;]+))?", line)
        if m:
            reqs.append((m.group(1), m.group(2)))
    return reqs


def env_is_ready(py: Path) -> bool:
    if not py.is_file():
        return False
    # Check import + pinned versions in the venv without touching system Python.
    script = (
        "import importlib.metadata, sys\n"
        "for name, ver in %r:\n"
        "    got = importlib.metadata.version(name)\n"
        "    if ver and got != ver:\n"
        "        raise SystemExit(3)\n"
        "import opentimelineio\n"
        "print(opentimelineio.__version__)\n"
    ) % (parse_requirements(REQUIREMENTS),)
    proc = subprocess.run(
        [str(py), "-c", script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def ensure_venv() -> Path:
    py = venv_python_path()
    if env_is_ready(py):
        log(f"Reusing existing venv: {VENV_DIR}")
        return py

    if not py.is_file():
        if VENV_DIR.exists():
            log(f"Venv folder exists but interpreter is missing; recreating: {VENV_DIR}")
            import shutil
            shutil.rmtree(VENV_DIR)
        VENV_DIR.parent.mkdir(parents=True, exist_ok=True)
        base_python = os.environ.get("PYTHON") or sys.executable
        log(f"Creating local venv at {VENV_DIR} using {base_python}")
        proc = subprocess.run([base_python, "-m", "venv", str(VENV_DIR)])
        if proc.returncode != 0 or not py.is_file():
            raise SystemExit(
                "Failed to create venv. Ensure the Python 'venv' module is installed "
                f"(base interpreter: {base_python})."
            )
    else:
        log(f"Venv exists but dependencies are missing/outdated; repairing: {VENV_DIR}")

    log("Installing pinned requirements inside the venv (no system installs)...")
    pip_base = [str(py), "-m", "pip", "install", "--disable-pip-version-check"]
    subprocess.run(pip_base + ["--upgrade", "pip"], stdout=subprocess.DEVNULL)
    if REQUIREMENTS.is_file():
        proc = subprocess.run(pip_base + ["-r", str(REQUIREMENTS)])
        if proc.returncode != 0:
            raise SystemExit("Failed to install requirements into the local venv.")
    else:
        proc = subprocess.run(pip_base + ["opentimelineio"])
        if proc.returncode != 0:
            raise SystemExit("Failed to install opentimelineio into the local venv.")

    if not env_is_ready(py):
        raise SystemExit("Venv was created but opentimelineio still cannot be imported.")
    return py


def main() -> int:
    try:
        py = ensure_venv()
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(str(py))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
