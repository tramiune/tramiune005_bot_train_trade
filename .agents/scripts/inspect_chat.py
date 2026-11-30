#!/usr/bin/env python3
"""
Deep Cross-Chat Inspector & Search Tool for project `tramiune005_bot_train_trade`.

Examples:
  python3 .agents/scripts/inspect_chat.py --list
  python3 .agents/scripts/inspect_chat.py --search "scalping"
  python3 .agents/scripts/inspect_chat.py --tail 921139ef -n 15
  python3 .agents/scripts/inspect_chat.py --artifacts 921139ef
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone

VN_TZ = timezone(timedelta(hours=7))
PROJECT_ID = "de7857e6-14b3-4f13-85d2-1ec8d22fe5a1"


def _app_data_dir() -> pathlib.Path:
    for candidate in ("antigravity", "antigravity-ide", "antigravity-cli"):
        d = pathlib.Path.home() / ".gemini" / candidate
        if (d / "conversation_summaries.db").exists():
            return d
    return pathlib.Path.home() / ".gemini" / "antigravity"


def _fmt_vn(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(VN_TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return (iso_str or "")[:16]


def _clean_user(raw: str) -> str:
    matches = re.findall(r"<USER_REQUEST>(.*?)</USER_REQUEST>", raw or "", re.S)
    txt = matches[-1] if matches else (raw or "")
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _project_conversations(base: pathlib.Path) -> list[dict]:
    db = base / "conversation_summaries.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT conversation_id, title, step_count, last_modified_time, status
            FROM conversation_summaries
            WHERE nesting_depth = 0
              AND (project_id = ? OR workspace_uris LIKE '%/tramiune005_bot_train_trade%')
            ORDER BY last_modified_time DESC
            """,
            (PROJECT_ID,),
        ).fetchall()
    ]
    conn.close()
    return rows


def _resolve_conv_id(convs: list[dict], prefix: str) -> str | None:
    for c in convs:
        if c["conversation_id"].startswith(prefix):
            return c["conversation_id"]
    return prefix if len(prefix) >= 32 else None


def cmd_list(base: pathlib.Path) -> None:
    convs = _project_conversations(base)
    if not convs:
        print("Không tìm thấy cuộc trò chuyện nào của project tramiune005_bot_train_trade.")
        return
    print(f"Tổng cộng {len(convs)} phiên chat chính trong project `tramiune005_bot_train_trade`:\n")
    for c in convs:
        cid = c["conversation_id"]
        status = "ĐANG CHẠY" if "RUNNING" in (c.get("status") or "") else "Đang nghỉ"
        print(
            f"- {cid} | [{status}] | {c['step_count']} bước | "
            f"{_fmt_vn(c['last_modified_time'])} | {c['title'] or '(Không tiêu đề)'}"
        )


def cmd_tail(base: pathlib.Path, prefix: str, limit: int) -> None:
    convs = _project_conversations(base)
    cid = _resolve_conv_id(convs, prefix)
    if not cid:
        print(f"Không tìm thấy chat khớp với `{prefix}`.")
        return
    tpath = base / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not tpath.exists():
        print(f"Không tìm thấy transcript tại {tpath}")
        return

    with tpath.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 2_000_000))
        if f.tell() > 0:
            f.readline()
        lines = f.read().decode("utf-8", errors="replace").splitlines()

    items = []
    for line in lines:
        try:
            d = json.loads(line)
        except Exception:
            continue
        t = d.get("type") or ""
        c = (d.get("content") or "").strip()
        ts = _fmt_vn(d.get("created_at") or "")
        step = d.get("step_index")
        if t == "USER_INPUT":
            u = _clean_user(c)
            if u:
                items.append(f"[{step}] USER ({ts}): {u[:350]}")
        elif t == "PLANNER_RESPONSE":
            if c:
                one = re.sub(r"\s+", " ", c)
                items.append(f"[{step}] AGENT ({ts}): {one[:450]}")
            elif d.get("tool_calls"):
                summaries = []
                for tc in d.get("tool_calls") or []:
                    nm = tc.get("name") or ""
                    args = tc.get("args") or {}
                    tsum = args.get("toolSummary") or args.get("Path") or nm
                    summaries.append(f"{nm}({tsum})")
                if summaries:
                    items.append(f"[{step}] AGENT_TOOL ({ts}): {', '.join(summaries[:3])}")

    print(f"=== {min(limit, len(items))} bước gần nhất của chat {cid} ===\n")
    for it in items[-limit:]:
        print(it)


def cmd_search(base: pathlib.Path, query: str, limit: int) -> None:
    convs = _project_conversations(base)
    q_lower = query.lower()
    hits = []
    for conv in convs:
        cid = conv["conversation_id"]
        title = conv.get("title") or cid[:8]
        tpath = base / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if not tpath.exists():
            continue
        with tpath.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if q_lower not in line.lower():
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                t = d.get("type") or ""
                if t not in ("USER_INPUT", "PLANNER_RESPONSE"):
                    continue
                raw = d.get("content") or ""
                if not raw and d.get("tool_calls"):
                    raw = json.dumps(d.get("tool_calls"), ensure_ascii=False)
                text = _clean_user(raw) if t == "USER_INPUT" else re.sub(r"\s+", " ", raw).strip()
                idx = text.lower().find(q_lower)
                if idx == -1:
                    continue
                start = max(0, idx - 90)
                end = min(len(text), idx + len(query) + 150)
                snippet = ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")
                hits.append(
                    f"[{cid[:8]} | {title} | step {d.get('step_index')} | {_fmt_vn(d.get('created_at') or '')} | {t}]\n  {snippet}"
                )

    if not hits:
        print(f"Không tìm thấy kết quả nào cho từ khoá: {query!r}")
        return
    print(f"Tìm thấy {len(hits)} kết quả cho {query!r} (hiển thị {min(limit, len(hits))} kết quả mới nhất):\n")
    for h in hits[-limit:]:
        print(h)
        print()


def cmd_artifacts(base: pathlib.Path, prefix: str) -> None:
    convs = _project_conversations(base)
    cid = _resolve_conv_id(convs, prefix)
    if not cid:
        print(f"Không tìm thấy chat khớp với `{prefix}`.")
        return
    bdir = base / "brain" / cid
    if not bdir.exists():
        print(f"Không có thư mục brain cho {cid}")
        return
    candidates = [p for p in bdir.iterdir() if p.is_file() and not p.name.endswith(".metadata.json")]
    sdir = bdir / "scratch"
    if sdir.exists():
        candidates.extend([p for p in sdir.iterdir() if p.is_file()])
    files = sorted(
        candidates,
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    print(f"=== Các file/artifact & scratch trong chat {cid} ({bdir}) ===\n")
    for p in files[:40]:
        dt = datetime.fromtimestamp(p.stat().st_mtime, VN_TZ).strftime("%Y-%m-%d %H:%M")
        kb = p.stat().st_size // 1024
        rel = p.relative_to(bdir)
        print(f"- [{dt}] {rel} ({kb} KB) -> {p}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect and search sibling chats in project tramiune005_bot_train_trade")
    parser.add_argument("--list", action="store_true", help="List all conversations in tramiune005_bot_train_trade")
    parser.add_argument("--tail", metavar="CONV_ID", help="Read latest user/agent messages of a chat")
    parser.add_argument("--search", metavar="QUERY", help="Search keyword across all project chats")
    parser.add_argument("--artifacts", metavar="CONV_ID", help="List artifacts and scratch scripts created in a chat")
    parser.add_argument("-n", type=int, default=15, help="Max items to show (default: 15)")
    args = parser.parse_args()

    base = _app_data_dir()
    if args.list:
        cmd_list(base)
    elif args.tail:
        cmd_tail(base, args.tail, args.n)
    elif args.search:
        cmd_search(base, args.search, args.n)
    elif args.artifacts:
        cmd_artifacts(base, args.artifacts)
    else:
        cmd_list(base)


if __name__ == "__main__":
    main()
