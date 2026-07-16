"""One-click launcher for the Prediction Market Arb Bot.

Double-click this file (or `Start Bot.bat`) instead of typing commands. It:
  1. cd's to its own folder so paths are correct no matter where it's launched.
  2. Checks the required packages are installed and offers to install them.
  3. Shows a tiny menu, then runs the bot. The default is the live detection loop.
  4. Keeps the console window open at the end so you can read any output/errors.

Nothing here changes bot behavior — it just runs `live.py` (and friends) for you.
"""
from __future__ import annotations

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# (import name, pip name) for the handful of deps that must be present to run live.
REQUIRED = [
    ("httpx", "httpx"),
    ("websockets", "websockets"),
    ("cryptography", "cryptography"),
    ("dotenv", "python-dotenv"),
    ("ib_async", "ib_async"),
]


def _pause_and_exit(code: int = 0) -> None:
    print()
    try:
        input("Press Enter to close this window...")
    except (EOFError, KeyboardInterrupt):
        pass
    sys.exit(code)


def _prompt(text: str, default: str = "") -> str:
    """input() that degrades to `default` on a closed/redirected stdin (non-interactive
    launch from a wrapper/service) instead of raising EOFError and aborting the launcher."""
    try:
        return input(text)
    except EOFError:
        return default


def check_deps() -> None:
    """Warn (and offer to pip install) if any required package is missing."""
    import importlib.util

    missing = [pip for mod, pip in REQUIRED if importlib.util.find_spec(mod) is None]
    if not missing:
        return

    print("Some required packages are not installed:")
    print("   " + ", ".join(missing))
    ans = _prompt("Install them now with pip? [Y/n] ", "n").strip().lower()  # EOF -> skip install
    if ans in ("", "y", "yes"):
        cmd = [sys.executable, "-m", "pip", "install", "-r",
               os.path.join(HERE, "requirements.txt")]
        print("Running:", " ".join(cmd))
        result = subprocess.run(cmd)
        if result.returncode != 0:
            print("\npip install failed. Fix the error above, then try again.")
            _pause_and_exit(1)
        print("Install complete.\n")
    else:
        print("Skipping install — the bot may not start without these.\n")


MENU = """\
=====================================================
   Prediction Market Arb Bot
=====================================================
What do you want to do?

  1) Start the live bot      (loops forever, scans + alerts)   [default]
  2) Run a single test scan  (one pass, then exit)
  3) Verify pairs            (check discovered markets)
  q) Quit

"""


def run(cmd: list[str]) -> int:
    print("\n> " + " ".join(cmd) + "\n")
    return subprocess.run(cmd, cwd=HERE).returncode


def main() -> None:
    os.chdir(HERE)
    py = sys.executable  # the same Python that's running this launcher

    check_deps()

    print(MENU)
    choice = _prompt("Choose [1/2/3/q]: ").strip().lower() or "1"  # EOF -> default option 1

    if choice == "1":
        code = run([py, "live.py"])
    elif choice == "2":
        code = run([py, "live.py", "--once"])
    elif choice == "3":
        code = run([py, "verify_pairs.py"])
    elif choice in ("q", "quit", "exit"):
        return
    else:
        print(f"Unknown choice {choice!r} — nothing to do.")
        code = 1

    _pause_and_exit(code)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
        _pause_and_exit(0)
    except Exception as e:  # never let the window vanish on an unexpected error
        print(f"\nLauncher error: {e}")
        _pause_and_exit(1)
