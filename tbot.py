import os

os.environ.setdefault("ADMIN_BOT_MODE", "telegram")
os.environ.setdefault("WA_MASTER", "1")

from panel import run

if __name__ == "__main__":
    run()
