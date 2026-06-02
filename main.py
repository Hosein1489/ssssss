"""اجرای همزمان پنل تلگرام و بله."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _load_config() -> dict:
    with open(ROOT / "config.json", encoding="utf-8") as f:
        return json.load(f)


def _stop(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def main() -> int:
    config = _load_config()
    bale_token = config.get("bale_bot_token", "")

    print("در حال راه‌اندازی...")
    print("  tbot.py  → پنل تلگرام")
    if bale_token:
        print("  bbot.py  → پنل بله")
    else:
        print("  bbot.py  → غیرفعال (توکن بله نیست)")
    print("\nCtrl+C برای توقف\n")

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    tbot = subprocess.Popen([sys.executable, "tbot.py"], cwd=ROOT, env=env)
    bbot = subprocess.Popen([sys.executable, "bbot.py"], cwd=ROOT, env=env) if bale_token else None

    running = {"تلگرام": tbot}
    if bbot:
        running["بله"] = bbot
    code = 0

    try:
        while running:
            for name in list(running):
                if running[name].poll() is not None:
                    code = running[name].returncode or code
                    print(f"ربات {name} متوقف شد (کد {code})")
                    del running[name]
            if not running:
                break
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nدر حال توقف...")
    finally:
        _stop(tbot)
        _stop(bbot)

    return code


if __name__ == "__main__":
    raise SystemExit(main())
