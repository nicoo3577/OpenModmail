"""Bootstrap launcher for managed Python bot hosts.

Installs ``requirements.txt`` only when a required dependency is missing, then
replaces the current process with ``bot.py``.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

REQUIRED_MODULES = (
    "aiohttp",
    "attr",
    "boto3",
    "colorama",
    "dateutil",
    "discord",
    "dotenv",
    "emoji",
    "isodate",
    "lottie",
    "motor",
    "natural",
    "packaging",
    "parsedatetime",
    "requests",
    "strenum",
)


def _missing_modules() -> list[str]:
    return [name for name in REQUIRED_MODULES if importlib.util.find_spec(name) is None]


def main() -> None:
    root = Path(__file__).resolve().parent
    os.chdir(root)

    missing = _missing_modules()
    req_file = root / "requirements.txt"
    if missing and req_file.exists():
        print(f"[bootstrap] Missing packages ({', '.join(missing)}); installing requirements.txt...", flush=True)
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", str(req_file)]
        )

    bot_py = str(root / "bot.py")
    os.execv(sys.executable, [sys.executable, bot_py])


if __name__ == "__main__":
    main()
