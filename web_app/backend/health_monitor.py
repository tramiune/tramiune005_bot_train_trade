import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
import httpx
from dotenv import load_dotenv

VN_TZ = timezone(timedelta(hours=7))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
load_dotenv(ENV_PATH)

_KNOWN_HTML_TAGS = re.compile(r"</?(?:b|i|code|u|s|pre)>", re.IGNORECASE)

BOTS_META = [
    ("bot-xrp", "XRP 5m", 8000, "/api/status"),
    ("bot-sol", "SOL 4H", 8001, "/api/status"),
    ("bot-link", "LINK 30m", 8002, "/api/status"),
    ("bot-squeeze", "Squeeze 12H", 8003, "/api/status"),
]


def _trim_tg(text: str, limit: int = 4090) -> str:
    s = str(text or "")
    return s if len(s) <= limit else s[: limit - 20] + "\n...[truncated]"


async def send_tg(msg: str) -> bool:
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        print("Telegram credentials missing in .env; skipping send.")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    trimmed = _trim_tg(msg)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, json={"chat_id": chat_id, "text": trimmed, "parse_mode": "HTML"})
            if resp.status_code == 400:
                plain = _trim_tg(_KNOWN_HTML_TAGS.sub("", trimmed))
                resp2 = await client.post(url, json={"chat_id": chat_id, "text": plain})
                resp2.raise_for_status()
                return True
            resp.raise_for_status()
            return True
    except Exception as e:
        print(f"Error sending TG: {e}")
        return False


def get_system_stats():
    try:
        load1, load5, _ = os.getloadavg()
        load_str = f"{load1:.2f}, {load5:.2f}"
    except Exception:
        load_str = "N/A"

    mem_str = "N/A"
    try:
        import psutil
        mem = psutil.virtual_memory()
        mem_str = f"{mem.used / (1024**3):.1f}GB / {mem.total / (1024**3):.1f}GB ({mem.percent:.0f}%)"
    except Exception:
        try:
            out = subprocess.check_output(["free", "-m"], text=True, timeout=5)
            parts = out.strip().splitlines()[1].split()
            mem_str = f"{int(parts[2])}MB / {int(parts[1])}MB"
        except Exception:
            pass

    try:
        total, used, _ = shutil.disk_usage("/")
        disk_str = f"{used // (2**30)}GB / {total // (2**30)}GB ({used * 100 // total}%)"
    except Exception:
        disk_str = "N/A"

    try:
        uptime_str = subprocess.check_output(["uptime", "-p"], text=True, timeout=5).strip()
    except Exception:
        uptime_str = "N/A"

    sec_str = "N/A"
    try:
        if os.path.exists("/usr/local/sbin/vps_security_guard.py"):
            out_sec = subprocess.check_output(
                ["python3", "/usr/local/sbin/vps_security_guard.py"], text=True, timeout=15
            ).strip()
            sec_str = "✅ Sạch (UFW + Tailscale + 25 file)" if "[OK]" in out_sec else f"🚨 {out_sec[:80]}"
    except Exception as e:
        sec_str = f"⚠️ Lỗi kiểm tra ({str(e)[:40]})"

    return {"load": load_str, "mem": mem_str, "disk": disk_str, "uptime": uptime_str, "security": sec_str}


def get_pm2_stats():
    res = {}
    try:
        pm2_bin = "/usr/bin/pm2" if os.path.exists("/usr/bin/pm2") else "pm2"
        out = subprocess.check_output([pm2_bin, "jlist"], text=True, timeout=10)
        idx = out.find("[")
        data = json.loads(out[idx:] if idx != -1 else out)
        now_ms = time.time() * 1000.0
        for p in data:
            name = p.get("name")
            if name in {"bot-xrp", "bot-sol", "bot-link", "bot-squeeze"}:
                env = p.get("pm2_env") or {}
                mon = p.get("monit") or {}
                up_h = max(0.0, (now_ms - float(env.get("pm_uptime") or now_ms)) / 3_600_000.0)
                up_txt = f"{up_h / 24.0:.1f}d" if up_h >= 48.0 else f"{up_h:.1f}h"
                res[name] = {
                    "status": str(env.get("status") or "unknown"),
                    "restarts": int(env.get("restart_time") or 0),
                    "mem": f"{float(mon.get('memory') or 0) / (1024 * 1024):.0f}MB",
                    "uptime": up_txt,
                }
    except Exception as e:
        res["_error"] = str(e)
    return res


async def fetch_bot_apis():
    out = {}
    async with httpx.AsyncClient(timeout=6.0) as client:
        for name, _, port, ep in BOTS_META:
            try:
                r = await client.get(f"http://127.0.0.1:{port}{ep}")
                if r.status_code == 200:
                    out[name] = {"ok": True, "data": r.json()}
                else:
                    out[name] = {"ok": False, "err": f"HTTP {r.status_code}"}
            except Exception as e:
                out[name] = {"ok": False, "err": str(e)[:45]}
    return out


def _bot_owner_label(symbol_raw: str) -> str:
    if symbol_raw == "XRPUSDT":
        return "bot-xrp"
    if symbol_raw == "SOLUSDT":
        return "bot-sol"
    if symbol_raw == "LINKUSDT":
        return "bot-link"
    return "bot-squeeze"


def _fmt_price(px: float) -> str:
    if px <= 0:
        return "0"
    if px >= 100:
        return f"{px:,.2f}"
    if px >= 1:
        return f"{px:.4f}".rstrip("0").rstrip(".")
    return f"{px:.5f}".rstrip("0").rstrip(".")


async def check_account_live(label: str, api_key: str, secret_key: str):
    if not api_key or not secret_key:
        return {"label": label, "ok": False, "err": "Chưa cấu hình API Key"}
    import ccxt.async_support as ccxt_async
    ex = ccxt_async.binance({
        "apiKey": api_key,
        "secret": secret_key,
        "enableRateLimit": True,
        "timeout": 12000,
        "options": {"defaultType": "future"},
    })
    try:
        t0 = time.time()
        await ex.fetch_time()
        latency_ms = int((time.time() - t0) * 1000)

        hedge_mode = None
        try:
            hm = await ex.fapiPrivateGetPositionSideDual()
            if isinstance(hm, dict) and "dualSidePosition" in hm:
                val = hm["dualSidePosition"]
                hedge_mode = (val.lower() == "true") if isinstance(val, str) else bool(val)
        except Exception:
            pass

        bal = await ex.fetch_balance()
        usdt = bal.get("USDT") or {}
        total_bal = float(usdt.get("total") or (bal.get("total") or {}).get("USDT") or 0.0)
        free_bal = float(usdt.get("free") or (bal.get("free") or {}).get("USDT") or 0.0)

        raw_pos = await ex.fapiPrivateV2GetPositionRisk()
        std_orders = await ex.fapiPrivateGetOpenOrders()
        try:
            algo_orders = await ex.fapiPrivateGetOpenAlgoOrders()
        except Exception:
            algo_orders = []

        positions = []
        for p in (raw_pos or []):
            amt = float(p.get("positionAmt") or 0.0)
            if abs(amt) <= 0:
                continue
            sym_raw = str(p.get("symbol") or "")
            pside = str(p.get("positionSide") or "BOTH").upper()
            side = pside if pside in ("LONG", "SHORT") else ("LONG" if amt > 0 else "SHORT")

            sl_list = []
            tp_list = []
            for a in (algo_orders or []):
                if a.get("symbol") != sym_raw:
                    continue
                if str(a.get("positionSide") or "BOTH").upper() not in (side, "BOTH"):
                    continue
                ot = str(a.get("orderType") or "").upper()
                trig = float(a.get("triggerPrice") or 0.0)
                if ot == "STOP_MARKET" and trig > 0:
                    sl_list.append(trig)
                elif ot in ("TAKE_PROFIT_MARKET", "TAKE_PROFIT") and trig > 0:
                    tp_list.append(trig)
            for o in (std_orders or []):
                if o.get("symbol") != sym_raw:
                    continue
                if str(o.get("positionSide") or "BOTH").upper() not in (side, "BOTH"):
                    continue
                ot = str(o.get("type") or "").upper()
                sp = float(o.get("stopPrice") or 0.0)
                if ot == "STOP_MARKET" and sp > 0:
                    sl_list.append(sp)
                elif ot in ("TAKE_PROFIT_MARKET", "TAKE_PROFIT") and sp > 0:
                    tp_list.append(sp)

            positions.append({
                "symbol": sym_raw,
                "bot": _bot_owner_label(sym_raw),
                "side": side,
                "size": abs(amt),
                "entry": float(p.get("entryPrice") or 0.0),
                "mark": float(p.get("markPrice") or 0.0),
                "upnl": float(p.get("unRealizedProfit") or 0.0),
                "sl": sorted(set(sl_list)),
                "tp": sorted(set(tp_list)),
            })

        resting_limits = [
            f"{o.get('symbol')} {o.get('side')} @ {_fmt_price(float(o.get('price') or 0))}"
            for o in (std_orders or [])
            if str(o.get("type") or "").upper() == "LIMIT"
        ]

        return {
            "label": label,
            "ok": True,
            "latency_ms": latency_ms,
            "hedge_mode": hedge_mode,
            "total": total_bal,
            "free": free_bal,
            "positions": positions,
            "resting_limits": resting_limits,
        }
    except Exception as e:
        return {"label": label, "ok": False, "err": str(e)[:80]}
    finally:
        await ex.close()


def _tail_grep(path: str, pattern: str) -> str:
    if not os.path.exists(path):
        return ""
    try:
        out = subprocess.check_output(["bash", "-c", f"grep -E '{pattern}' '{path}' | tail -n 1"], text=True, timeout=5)
        return out.strip()
    except Exception:
        return ""


async def generate_health_report():
    now_vn = datetime.now(VN_TZ).strftime("%H:%M - %d/%m/%Y")
    sys_stats = get_system_stats()
    pm2_stats = get_pm2_stats()
    api_stats = await fetch_bot_apis()

    k1 = (os.getenv("BINANCE_API_KEY") or "").strip()
    s1 = (os.getenv("BINANCE_SECRET_KEY") or "").strip()
    k2 = (os.getenv("BINANCE_API_KEY_2") or "").strip()
    s2 = (os.getenv("BINANCE_SECRET_KEY_2") or "").strip()
    lbl2 = (os.getenv("ACCOUNT_2_LABEL") or "NICK 2 — CHỊ").strip() or "NICK 2 — CHỊ"

    acc1, acc2 = await asyncio.gather(
        check_account_live("NICK 1", k1, s1),
        check_account_live(lbl2, k2, s2),
    )

    lines = [
        "🛡️ <b>[BÁO CÁO SỨC KHỎE HỆ THỐNG 4-BOT]</b>",
        f"⏰ <i>{now_vn} (GMT+7)</i>",
        "━━━━━━━━━━━━━━━━━━━",
        "",
        "🖥️ <b>1. HẠ TẦNG VPS & BẢO MẬT:</b>",
        f"• CPU: <code>{sys_stats['load']}</code> | RAM: <code>{sys_stats['mem']}</code>",
        f"• SSD: <code>{sys_stats['disk']}</code> | Uptime: <code>{sys_stats['uptime']}</code>",
        f"• Bảo mật: {sys_stats['security']}",
        "",
        "⚙️ <b>2. TIẾN TRÌNH 4 BOT LIVE (PM2 + API):</b>",
    ]

    for name, title, _, _ in BOTS_META:
        p = pm2_stats.get(name)
        a = api_stats.get(name, {})
        if not p:
            lines.append(f"• <b>{name}</b> ({title}): 🔴 <code>NOT_FOUND</code>")
            continue
        pm2_ok = p["status"] == "online"
        api_ok = bool(a.get("ok"))
        api_tag = "RUNNING"
        if api_ok:
            ad = a.get("data") or {}
            if name == "bot-squeeze":
                is_act = bool((ad.get("settings") or {}).get("is_active", False))
                api_tag = "ACTIVE" if is_act else "PAUSED"
            else:
                api_tag = str(ad.get("status") or ("RUNNING" if ad.get("running") else "STOPPED")).upper()
        else:
            api_tag = a.get("err", "ERR")
        icon = "🟢" if (pm2_ok and api_ok and api_tag in ("RUNNING", "ACTIVE")) else "🔴"
        lines.append(
            f"• <b>{name}</b> ({title}): {icon} <code>{api_tag}</code> | {p['mem']} | up {p['uptime']} | r:{p['restarts']}"
        )

    lines.append("")
    lines.append("💰 <b>3. TÀI KHOẢN BINANCE & VỊ THẾ THỰC TẾ:</b>")
    tot_combined = 0.0
    for acc in (acc1, acc2):
        if not acc.get("ok"):
            lines.append(f"• <b>{acc['label']}:</b> 🔴 <code>{acc.get('err')}</code>")
            continue
        tot_combined += acc["total"]
        hm_txt = "Hedge ✅" if acc.get("hedge_mode") is True else ("One-Way ⚠️" if acc.get("hedge_mode") is False else "Hedge ?")
        lines.append(
            f"👤 <b>{acc['label']}</b> ({acc['latency_ms']}ms | {hm_txt})\n"
            f"  • Tổng ví: <b>${acc['total']:,.2f}</b> | Trống: <b>${acc['free']:,.2f}</b>"
        )
        pos_list = acc.get("positions") or []
        if not pos_list:
            lines.append("  • Vị thế: 🟢 <i>Đang rình mồi (0 vị thế mở)</i>")
        else:
            for pos in pos_list:
                pnl_ic = "🟢" if pos["upnl"] >= 0 else "🔴"
                sl_txt = f"✅ {', '.join('$' + _fmt_price(x) for x in pos['sl'])}" if pos["sl"] else "🚨 CHƯA CÓ SL!"
                tp_txt = f" | TP: {', '.join('$' + _fmt_price(x) for x in pos['tp'])}" if pos["tp"] else ""
                lines.append(
                    f"  • 🎯 <b>[{pos['bot']}] {pos['side']} {pos['symbol']}</b> "
                    f"(<code>{pos['size']:g}</code> @ ${_fmt_price(pos['entry'])} → ${_fmt_price(pos['mark'])})\n"
                    f"    PnL: {pnl_ic} <b>{pos['upnl']:+,.2f} USDT</b> | SL: {sl_txt}{tp_txt}"
                )
        if acc.get("resting_limits"):
            lines.append(f"  • ⏳ Limit chờ: <code>{', '.join(acc['resting_limits'])}</code>")

    lines.append(f"💎 <b>Tổng tài sản 2 Nick: ${tot_combined:,.2f} USDT</b>")

    # 4. Live Radar Snapshot across 4 bots
    lines.append("")
    lines.append("📡 <b>4. RADAR THỊ TRƯỜNG 4 BOT:</b>")

    xrp_line = _tail_grep("/root/.pm2/logs/bot-xrp-out.log", r"\[XRP 5m\] Close:")
    if xrp_line and "[XRP 5m]" in xrp_line:
        s = xrp_line.split("[XRP 5m]", 1)[1].strip()
        m_c = re.search(r"Close:\s*([0-9.]+)", s)
        m_r = re.search(r"RSI:\s*([0-9.]+)", s)
        m_a = re.search(r"ATR14:\s*([0-9.]+%)", s)
        if m_c and m_r:
            atr_s = f" | ATR {m_a.group(1)}" if m_a else ""
            lines.append(f"• <b>XRP 5m:</b> <code>${m_c.group(1)}</code> | RSI <code>{m_r.group(1)}</code>{atr_s}")

    sol_line = _tail_grep("/root/.pm2/logs/bot-sol-out.log", r"\[SOL 4h\] Close:")
    if sol_line and "[SOL 4h]" in sol_line:
        s = sol_line.split("[SOL 4h]", 1)[1].strip()
        m_c = re.search(r"Close:\s*([0-9.]+)", s)
        m_t = re.search(r"Supertrend:\s*(\w+)\s*\(SL:\s*([0-9.]+)", s)
        if m_c and m_t:
            lines.append(f"• <b>SOL 4H:</b> <code>${m_c.group(1)}</code> | Trend <b>{m_t.group(1)}</b> (ST <code>${m_t.group(2)}</code>)")

    link_api = (api_stats.get("bot-link") or {}).get("data") or {}
    li = link_api.get("indicators") or {}
    if li.get("ready"):
        lines.append(
            f"• <b>LINK 30m:</b> <code>${li.get('close', 0):.3f}</code> | RSI <code>{li.get('rsi', 0):.1f}</code> "
            f"| FR <code>{li.get('funding_rate_pct', 0):+.4f}%</code>"
        )

    sq_api = (api_stats.get("bot-squeeze") or {}).get("data") or {}
    sq_sum = ((sq_api.get("radar") or {}).get("summary")) or {}
    if sq_sum:
        sq_cnt = sq_sum.get("squeezed_count", 0)
        sc_r = sq_sum.get("scanned_ready", 0)
        sc_t = sq_sum.get("scanned_total", 30)
        lines.append(
            f"• <b>Squeeze 12H:</b> Quét <code>{sc_r}/{sc_t}</code> | Đang nén BBW≤q15: <b>{sq_cnt} coin</b> "
            f"| Don30: L={sq_sum.get('raw_long_count', 0)} / S={sq_sum.get('raw_short_count', 0)}"
        )

    lines.append("━━━━━━━━━━━━━━━━━━━")
    lines.append("✨ <i>4-Bot Quant tự động trực 24/7 (Nick 1 + Mirror Nick 2).</i>")

    msg = "\n".join(lines)
    print(msg)
    await send_tg(msg)


if __name__ == "__main__":
    asyncio.run(generate_health_report())
