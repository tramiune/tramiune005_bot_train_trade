#!/usr/bin/env python3
"""
Helper to prepend a structured worklog entry into `.agents/memory/WORKLOG.md`
so all current and future chats in `tramiune005_bot_train_trade` immediately know what was done.

Usage:
  python3 .agents/scripts/log_work.py "Tiêu đề ngắn gọn" "Chi tiết thay đổi, kết quả nghiên cứu, file, deploy..."
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone

VN_TZ = timezone(timedelta(hours=7))
PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKLOG_PATH = PROJECT_ROOT / ".agents" / "memory" / "WORKLOG.md"
MARKER = "## Nhật ký công việc gần đây (Mới nhất ở trên)"


def _git_head_short() -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(PROJECT_ROOT), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            text=True,
        ).strip()
    except Exception:
        return ""


def main() -> None:
    if len(sys.argv) < 2 or not sys.argv[1].strip():
        print("Usage: python3 .agents/scripts/log_work.py \"<Tiêu đề>\" [\"<Chi tiết>\"]")
        sys.exit(1)

    title = sys.argv[1].strip()
    details = " ".join(sys.argv[2:]).strip() if len(sys.argv) > 2 else ""
    now_str = datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M")
    commit = _git_head_short()
    commit_tag = f" (`{commit}`)" if commit else ""

    entry_lines = [f"### [{now_str}] {title}{commit_tag}"]
    if details:
        for line in details.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("- "):
                entry_lines.append(line)
            else:
                entry_lines.append(f"- {line}")
    entry_block = "\n".join(entry_lines) + "\n"

    WORKLOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if WORKLOG_PATH.exists():
        content = WORKLOG_PATH.read_text(encoding="utf-8")
    else:
        content = f"# Nhật ký Công việc Chung — Project `tramiune005_bot_train_trade`\n\n{MARKER}\n"

    if MARKER in content:
        head, tail = content.split(MARKER, 1)
        if not tail.lstrip("\n"):
            new_content = f"{head}{MARKER}\n\n{entry_block}"
        else:
            new_content = f"{head}{MARKER}\n\n{entry_block}\n{tail.lstrip(chr(10))}"
    else:
        new_content = content.rstrip() + f"\n\n{MARKER}\n\n{entry_block}"

    WORKLOG_PATH.write_text(new_content, encoding="utf-8")
    print(f"Đã ghi vào {WORKLOG_PATH.relative_to(PROJECT_ROOT)}: [{now_str}] {title}")


if __name__ == "__main__":
    main()
