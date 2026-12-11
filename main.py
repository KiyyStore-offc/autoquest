#!/usr/bin/env python3
"""
Kyrus Bot Pro - Discord Quest Auto-Completer
Bot thuộc bản quyền của đức hiếu
"""

import os
import sys
import io
import logging

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

from dotenv import load_dotenv

_base = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_base, ".env"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("kyrus")


import database

database.init_db()
log.info(f"✅ Database: {database.DB_PATH}")

from bot import run_bot, BOT_TOKEN

BANNER = r"""
  ██╗  ██╗██╗   ██╗██████╗ ██╗   ██╗███████╗
  ██║ ██╔╝╚██╗ ██╔╝██╔══██╗██║   ██║██╔════╝
  █████╔╝  ╚████╔╝ ██████╔╝██║   ██║███████╗
  ██╔═██╗   ╚██╔╝  ██╔══██╗██║   ██║╚════██║
  ██║  ██╗   ██║   ██║  ██║╚██████╔╝███████║
  ╚═╝  ╚═╝   ╚═╝   ╚═╝  ╚═╝ ╚═════╝ ╚══════╝
  Discord Quest Auto-Completer
  Bot thuộc bản quyền của đức hiếu
"""


def main():
    print(BANNER)
    if not BOT_TOKEN:
        log.error("❌ DISCORD_BOT_TOKEN chưa được set!")
        log.error("   Thêm token vào Secrets với key: DISCORD_BOT_TOKEN")
        sys.exit(1)

    log.info("🤖 Đang khởi động Kyrus Bot Pro...")
    log.info("🚀 Commands: /menuquest .mq /setlog .stl /resettoken .rstk /ping")
    run_bot()


if __name__ == "__main__":
    main()
