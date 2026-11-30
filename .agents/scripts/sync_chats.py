#!/usr/bin/env python3
"""
Automatic Cross-Chat Synchronization Hook for project `tramiune005_bot_train_trade`.
- `--mode pre-invocation`: Injects a compact `ephemeralMessage` summarizing live/recent
  sibling chats in this project, their latest user prompts, running tool tasks,
  artifacts/files touched, recent WORKLOG entries, and git status.
- `--mode on-stop`: Records this chat's latest activity into `.agents/memory/auto_sessions.json`
  and returns `{"decision": "allow"}` without blocking.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone

VN_TZ = timezone(timedelta(hours=7))
PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
MEMORY_DIR = PROJECT_ROOT / ".agents" / "memory"
WORKLOG_PATH = MEMORY_DIR / "WORKLOG.md"
AUTO_SESSIONS_PATH = MEMORY_DIR / "auto_sessions.json"
PROJECT_ID = "de7857e6-14b3-4f13-85d2-1ec8d22fe5a1"


def _unquote_arg(val) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                return json.loads(s)
            except Exception:
                return s[1:-1]
        return s
    return str(val)


def _clean_user_text(raw: str) -> str:
    if not raw:
        return ""
    # Extract the latest <USER_REQUEST> block if multiple exist
    matches = re.findall(r"<USER_REQUEST>(.*?)</USER_REQUEST>", raw, re.S)
    txt = matches[-1] if matches else raw
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _clean_one_line(raw: str, max_len: int = 200) -> str:
    if not raw:
        return ""
    txt = re.sub(r"\s+", " ", raw).strip()
    if len(txt) > max_len:
        return txt[: max_len - 1] + "…"
    return txt


def _fmt_vn_time(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        s = iso_str.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(VN_TZ).strftime("%d/%m %H:%M")
    except Exception:
        return iso_str[:16]


def _resolve_app_data_dir(payload: dict) -> pathlib.Path:
    tp = payload.get("transcriptPath") or ""
    if tp:
        p = pathlib.Path(tp)
        for parent in p.parents:
            if (parent / "conversation_summaries.db").exists():
                return parent
    for candidate in ("antigravity", "antigravity-ide", "antigravity-cli"):
        d = pathlib.Path.home() / ".gemini" / candidate
        if (d / "conversation_summaries.db").exists():
            return d
    return pathlib.Path.home() / ".gemini" / "antigravity"


def _tail_transcript(transcript_path: pathlib.Path, max_bytes: int = 320_000) -> dict:
    info = {
        "user_prompts": [],
        "last_response": "",
        "touched_files": [],
        "recent_commands": [],
        "last_step_at": "",
    }
    if not transcript_path.exists():
        return info

    try:
        with transcript_path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            if f.tell() > 0:
                f.readline()
            raw_lines = f.read().decode("utf-8", errors="replace").splitlines()
    except Exception:
        return info

    seen_files = []
    seen_cmds = []
    for line in raw_lines:
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        created = d.get("created_at") or ""
        if created:
            info["last_step_at"] = created
        stype = d.get("type") or ""
        content = d.get("content") or ""
        if stype == "USER_INPUT":
            cleaned = _clean_user_text(content)
            if cleaned:
                info["user_prompts"].append(cleaned)
        elif stype == "PLANNER_RESPONSE":
            if content.strip():
                info["last_response"] = content.strip()
            for tc in d.get("tool_calls") or []:
                tname = tc.get("name") or ""
                args = tc.get("args") or {}
                if tname in ("write_file", "edit_file"):
                    fpath = _unquote_arg(args.get("Path"))
                    if fpath:
                        if "/.gemini/" in fpath:
                            rel = "brain:" + pathlib.Path(fpath).name
                        else:
                            try:
                                rel = str(pathlib.Path(fpath).resolve().relative_to(PROJECT_ROOT))
                            except Exception:
                                rel = pathlib.Path(fpath).name
                        if rel not in seen_files:
                            seen_files.append(rel)
                elif tname == "run_command":
                    summary = _unquote_arg(args.get("toolSummary"))
                    if summary and summary not in seen_cmds:
                        seen_cmds.append(summary)

    info["user_prompts"] = info["user_prompts"][-2:]
    info["touched_files"] = seen_files[-6:]
    info["recent_commands"] = seen_cmds[-4:]
    return info


def _load_auto_sessions() -> dict:
    if not AUTO_SESSIONS_PATH.exists():
        return {}
    try:
        return json.loads(AUTO_SESSIONS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_auto_session(conv_id: str, entry: dict) -> None:
    if not conv_id:
        return
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    data = _load_auto_sessions()
    data[conv_id] = entry
    sorted_items = sorted(
        data.items(),
        key=lambda kv: kv[1].get("updatedAt", ""),
        reverse=True,
    )[:20]
    tmp_path = AUTO_SESSIONS_PATH.with_suffix(".tmp")
    tmp_path.write_text(
        json.dumps(dict(sorted_items), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp_path.replace(AUTO_SESSIONS_PATH)


def _query_sibling_chats(app_data_dir: pathlib.Path, current_conv_id: str, limit: int = 5) -> list[dict]:
    db_path = app_data_dir / "conversation_summaries.db"
    if not db_path.exists():
        return []
    uri = f"file:{db_path}?mode=ro"
    rows = []
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            """
            SELECT conversation_id, title, step_count, last_modified_time, status
            FROM conversation_summaries
            WHERE nesting_depth = 0
              AND (project_id = ? OR workspace_uris LIKE '%/tramiune005_bot_train_trade%')
              AND conversation_id != ?
            ORDER BY last_modified_time DESC
            LIMIT ?
            """,
            (PROJECT_ID, current_conv_id or "", limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
    except Exception:
        return []
    return rows


def _read_worklog_highlights(max_entries: int = 4) -> list[str]:
    if not WORKLOG_PATH.exists():
        return []
    try:
        text = WORKLOG_PATH.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    blocks = []
    current = []
    in_entries = False
    for line in text.splitlines():
        if line.startswith("### ["):
            if current:
                blocks.append("\n".join(current).strip())
                if len(blocks) >= max_entries:
                    break
            current = [line]
            in_entries = True
        elif in_entries:
            if line.startswith("---"):
                break
            if line.strip():
                current.append(line)
    if current and len(blocks) < max_entries:
        blocks.append("\n".join(current).strip())
    return blocks


def _get_git_snapshot() -> tuple[list[str], list[str]]:
    commits = []
    dirty = []
    try:
        out = subprocess.check_output(
            ["git", "-C", str(PROJECT_ROOT), "log", "-n", "4", "--oneline"],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            text=True,
        )
        commits = [ln.strip() for ln in out.splitlines() if ln.strip()]
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["git", "-C", str(PROJECT_ROOT), "diff", "--name-only", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            text=True,
        )
        dirty = [ln.strip() for ln in out.splitlines() if ln.strip()][:8]
    except Exception:
        pass
    return commits, dirty


def handle_pre_invocation(payload: dict) -> dict:
    # Only inject on the initial model call of each user turn to avoid repeating mid-loop
    if int(payload.get("invocationNum") or 0) > 1:
        return {}
    current_conv_id = payload.get("conversationId") or ""
    app_data_dir = _resolve_app_data_dir(payload)
    siblings = _query_sibling_chats(app_data_dir, current_conv_id, limit=5)
    auto_sessions = _load_auto_sessions()

    lines = [
        "[ĐỒNG BỘ LIÊN CHAT — PROJECT tramiune005_bot_train_trade]",
        f"Thời điểm đồng bộ: {datetime.now(VN_TZ).strftime('%Y-%m-%d %H:%M:%S')} (UTC+7) | Chat hiện tại: `{current_conv_id[:8] if current_conv_id else 'local'}`",
    ]

    if siblings:
        lines.append("\n1) CÁC PHIÊN CHAT KHÁC TRONG PROJECT NÀY:")
        for s in siblings:
            cid = s["conversation_id"]
            short_id = cid[:8]
            title = s.get("title") or "(Chưa đặt tiêu đề)"
            is_running = "RUNNING" in (s.get("status") or "")
            badge = "🟢 ĐANG CHẠY SONG SONG" if is_running else "⚪ Đã dừng / Chờ"
            when = _fmt_vn_time(s.get("last_modified_time") or "")
            steps = s.get("step_count") or 0

            tpath = app_data_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            tail = _tail_transcript(tpath)
            cached = auto_sessions.get(cid) or {}

            prompts = tail["user_prompts"] or ([cached["lastUserPrompt"]] if cached.get("lastUserPrompt") else [])
            last_resp = tail["last_response"] or cached.get("lastResponse") or ""
            files = tail["touched_files"] or cached.get("touchedFiles") or []
            cmds = tail["recent_commands"] or cached.get("recentCommands") or []

            lines.append(f"- [{badge}] `{short_id}` — **{title}** ({steps} bước, cập nhật {when})")
            if prompts:
                lines.append(f"  • Yêu cầu gần nhất của user: \"{_clean_one_line(prompts[-1], 190)}\"")
            if cmds:
                lines.append(f"  • Tác vụ vừa chạy: {' -> '.join(f'`{c}`' for c in cmds[-3:])}")
            if last_resp:
                lines.append(f"  • Phản hồi/tiến độ mới nhất: \"{_clean_one_line(last_resp, 220)}\"")
            if files:
                lines.append(f"  • File/Artifact vừa chạm tới: {', '.join(f'`{f}`' for f in files)}")
    else:
        lines.append("\n1) CÁC PHIÊN CHAT KHÁC: Hiện chưa có phiên chat nào khác trong project.")

    highlights = _read_worklog_highlights(max_entries=3)
    if highlights:
        lines.append("\n2) MỐC CÔNG VIỆC GẦN ĐÂY (`.agents/memory/WORKLOG.md`):")
        for b in highlights:
            b_lines = b.splitlines()
            header = b_lines[0]
            bullets = [ln for ln in b_lines[1:3]]
            lines.append(header)
            lines.extend(bullets)

    commits, dirty = _get_git_snapshot()
    if commits or dirty:
        lines.append("\n3) TRẠNG THÁI CODE HIỆN TẠI:")
        if dirty:
            lines.append(f"- File đang sửa chưa commit: {', '.join(f'`{d}`' for d in dirty)}")
        if commits:
            lines.append(f"- Commit mới nhất: {' | '.join(commits[:3])}")

    lines.append(
        "\n💡 Nhắc nhở: Nếu hoàn thành nghiên cứu/thay đổi quan trọng ở lượt này, hãy chạy "
        "`python3 .agents/scripts/log_work.py \"Tóm tắt\" \"Chi tiết\"` để các chat khác nắm bắt."
    )

    return {
        "injectSteps": [
            {
                "ephemeralMessage": "\n".join(lines),
            }
        ]
    }


def handle_on_stop(payload: dict) -> dict:
    conv_id = payload.get("conversationId") or ""
    app_data_dir = _resolve_app_data_dir(payload)
    tp_str = payload.get("transcriptPath") or ""
    tpath = (
        pathlib.Path(tp_str)
        if tp_str
        else app_data_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    )
    if conv_id and tpath.exists():
        tail = _tail_transcript(tpath)
        entry = {
            "conversationId": conv_id,
            "updatedAt": datetime.now(VN_TZ).isoformat(timespec="seconds"),
            "lastUserPrompt": _clean_one_line(tail["user_prompts"][-1], 240) if tail["user_prompts"] else "",
            "lastResponse": _clean_one_line(tail["last_response"], 300),
            "touchedFiles": tail["touched_files"],
            "recentCommands": tail["recent_commands"],
        }
        _save_auto_session(conv_id, entry)
    return {"decision": "allow"}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["pre-invocation", "on-stop"], required=True)
    args = parser.parse_args()

    raw_stdin = ""
    try:
        if not sys.stdin.isatty():
            raw_stdin = sys.stdin.read()
    except Exception:
        raw_stdin = ""

    payload = {}
    if raw_stdin.strip():
        try:
            payload = json.loads(raw_stdin)
        except Exception:
            payload = {}

    try:
        if args.mode == "pre-invocation":
            out = handle_pre_invocation(payload)
        else:
            out = handle_on_stop(payload)
    except Exception:
        out = {"decision": "allow"} if args.mode == "on-stop" else {}

    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
