"""Send a concise summary of a local main-branch commit to the bound Telegram channel."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys

from dotenv import load_dotenv
from telegram import Bot


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)
load_dotenv(REPO_ROOT / ".env")

from config import TELEGRAM_TOKEN  # noqa: E402
from core.database import get_bot_setting  # noqa: E402


def git(*args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=REPO_ROOT, text=True, stderr=subprocess.DEVNULL
    ).strip()


def _truncate(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def build_summary(commit: str) -> str:
    subject = git("show", "-s", "--format=%s", commit)
    body = git("show", "-s", "--format=%b", commit)
    changed_files = git(
        "show", "--format=", "--name-only", "--no-renames", "--root", "-m", commit
    )
    stat = git("show", "--format=", "--shortstat", "--root", "-m", commit)

    sections = ["📌 main 新提交", "", f"{subject}"]
    if body:
        sections.extend(["", _truncate(body, 1800)])
    if stat:
        sections.extend(["", f"改动统计：{stat}"])
    files = list(dict.fromkeys(line.strip() for line in changed_files.splitlines() if line.strip()))
    if files:
        file_list = "\n".join(f"• {path}" for path in files[:24])
        if len(files) > 24:
            file_list += f"\n• 另有 {len(files) - 24} 个文件"
        sections.extend(["", "涉及文件：", file_list])
    sections.extend(["", f"提交：{commit[:10]}"])
    return _truncate("\n".join(sections), 3900)


async def send(commit: str) -> None:
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN is not configured")
    commit = git("rev-parse", commit)
    target = get_bot_setting("official_feed_target_chat_id", "")
    if not target:
        raise RuntimeError("The notification channel is not bound")
    async with Bot(TELEGRAM_TOKEN) as bot:
        await bot.send_message(chat_id=int(target), text=build_summary(commit))


def main() -> int:
    commit = sys.argv[1] if len(sys.argv) > 1 else "HEAD"
    try:
        asyncio.run(send(commit))
    except Exception as exc:
        print(f"Could not send commit summary: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Sent commit summary for {commit}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
