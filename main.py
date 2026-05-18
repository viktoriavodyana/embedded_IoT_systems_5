import asyncio
import json
import logging
import random
import time
from contextlib import asynccontextmanager
from datetime import datetime, date, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import aiohttp
import aiosmtplib
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.requests import Request

from config import (
    CSV_ACC_FILE, CSV_GPS_FILE,
    DEFAULT_SUBSCRIBERS,
    SMTP_HOST, SMTP_PORT, SMTP_PASSWORD, SMTP_USER,
    STORE_API_URL, STORE_WS_URL,
)
from file_datasource import FileDatasource

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")
log = logging.getLogger(__name__)

markers: list = []
browser_clients: set = set()
activity_log: list = []

subscribers: set = set()
pending_codes: dict = {}

for _email in DEFAULT_SUBSCRIBERS.split(","):
    _e = _email.strip().lower()
    if _e:
        subscribers.add(_e)

LABELS = {
    "good":       "Хороший стан",
    "bump":       "Горб",
    "pothole":    "Яма",
    "small pits": "Невеликі ями",
}


def compute_analytics(data: list) -> dict:
    total = len(data)
    counts: dict = {"good": 0, "bump": 0, "pothole": 0, "small pits": 0}
    for m in data:
        state = m.get("road_state", "good").lower()
        counts[state] = counts.get(state, 0) + 1

    def pct(n: int) -> float:
        return round(n / total * 100, 1) if total else 0.0

    bad = counts["bump"] + counts["pothole"] + counts["small pits"]
    if total == 0:
        severity = "good"
    elif counts["pothole"] / total > 0.2:
        severity = "critical"
    elif bad / total > 0.5:
        severity = "poor"
    elif bad / total > 0.2:
        severity = "fair"
    else:
        severity = "good"

    return {
        "total": total,
        "counts": counts,
        "percentages": {k: pct(v) for k, v in counts.items()},
        "bad_total": bad,
        "bad_percentage": pct(bad),
        "severity": severity,
    }


def _log_activity(action: str, road_state: str, lat: float, lon: float, marker_id=None):
    activity_log.append({
        "action":     action,
        "road_state": road_state,
        "lat":        lat,
        "lon":        lon,
        "ts":         datetime.now().isoformat(),
        "marker_id":  marker_id,
    })


def _daily_counts(target_date: date) -> dict:
    added = 0
    deleted = 0
    by_state: dict = {"good": 0, "bump": 0, "pothole": 0, "small pits": 0}
    for entry in activity_log:
        try:
            entry_date = datetime.fromisoformat(entry["ts"]).date()
        except Exception:
            continue
        if entry_date != target_date:
            continue
        if entry["action"] == "add":
            added += 1
            state = entry.get("road_state", "good")
            by_state[state] = by_state.get(state, 0) + 1
        elif entry["action"] == "delete":
            deleted += 1
    return {
        "date":     target_date.isoformat(),
        "added":    added,
        "deleted":  deleted,
        "by_state": by_state,
    }


async def send_email(to_addresses: list, subject: str, html_body: str) -> bool:
    if not (SMTP_USER and SMTP_PASSWORD):
        log.warning("SMTP not configured — email skipped")
        return False
    if not to_addresses:
        return False
    try:
        for addr in to_addresses:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = f"Road Monitor <{SMTP_USER}>"
            msg["To"] = addr
            msg.attach(MIMEText(html_body, "html", "utf-8"))
            await aiosmtplib.send(
                msg,
                hostname=SMTP_HOST,
                port=SMTP_PORT,
                username=SMTP_USER,
                password=SMTP_PASSWORD,
                start_tls=True,
            )
            log.info("Email sent to %s", addr)
        return True
    except Exception as exc:
        log.error("Email send failed: %s", exc)
        return False


def _build_svg_bar_chart(counts: dict) -> str:
    colors = {
        "good":       "#2ecc71",
        "small pits": "#f1c40f",
        "bump":       "#e67e22",
        "pothole":    "#e74c3c",
    }
    labels_uk = {
        "good":       "Хороший",
        "small pits": "Невел. ями",
        "bump":       "Горб",
        "pothole":    "Яма",
    }
    max_val = max(counts.values()) if any(counts.values()) else 1
    bar_w   = 200
    row_h   = 30
    label_w = 85
    order   = ["good", "small pits", "bump", "pothole"]
    svg_rows = []
    for i, key in enumerate(order):
        v     = counts.get(key, 0)
        bw    = int(bar_w * v / max_val) if max_val else 0
        y     = i * row_h + 5
        color = colors.get(key, "#888")
        lbl   = labels_uk.get(key, key)
        svg_rows.append(
            f'<text x="0" y="{y+16}" font-size="11" fill="#ccc" font-family="Arial">{lbl}</text>'
            f'<rect x="{label_w}" y="{y+4}" width="{max(bw,2)}" height="14" rx="3" fill="{color}"/>'
            f'<text x="{label_w+bw+6}" y="{y+16}" font-size="11" fill="#ccc" font-family="Arial">{v}</text>'
        )
    total_h = len(order) * row_h + 10
    total_w = label_w + bar_w + 40
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_w}" height="{total_h}">'
        + "\n".join(svg_rows)
        + "</svg>"
    )


def _build_svg_week_chart(daily_stats: list) -> str:
    if not daily_stats:
        return ""
    max_val = max((max(d["added"], d["deleted"]) for d in daily_stats), default=1) or 1

    W, H       = 500, 150
    pad_l      = 32
    pad_b      = 26
    pad_t      = 20
    pad_r      = 10
    inner_w    = W - pad_l - pad_r
    inner_h    = H - pad_b - pad_t
    n          = len(daily_stats)
    group_w    = inner_w / n
    bar_w      = group_w * 0.33
    gap        = group_w * 0.06

    parts: list = []

    for frac in (0, 0.25, 0.5, 0.75, 1.0):
        gy  = pad_t + inner_h * (1 - frac)
        val = int(max_val * frac)
        parts.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{W - pad_r}" y2="{gy:.1f}" '
            f'stroke="rgba(255,255,255,0.1)" stroke-width="1"/>'
            f'<text x="{pad_l - 3}" y="{gy + 3:.1f}" text-anchor="end" '
            f'font-size="9" fill="#7f8c8d" font-family="Arial">{val}</text>'
        )

    for i, d in enumerate(daily_stats):
        gx   = pad_l + i * group_w + group_w * 0.08
        h_a  = max(int(inner_h * d["added"]  / max_val), 1 if d["added"]  else 0)
        y_a  = pad_t + inner_h - h_a
        parts.append(
            f'<rect x="{gx:.1f}" y="{y_a}" width="{bar_w:.1f}" height="{h_a}" rx="2" fill="#2ecc71" opacity="0.85"/>'
        )
        if d["added"]:
            parts.append(
                f'<text x="{gx + bar_w/2:.1f}" y="{y_a - 2}" text-anchor="middle" '
                f'font-size="9" fill="#2ecc71" font-family="Arial">{d["added"]}</text>'
            )
        x_d  = gx + bar_w + gap
        h_d  = max(int(inner_h * d["deleted"] / max_val), 1 if d["deleted"] else 0)
        y_d  = pad_t + inner_h - h_d
        parts.append(
            f'<rect x="{x_d:.1f}" y="{y_d}" width="{bar_w:.1f}" height="{h_d}" rx="2" fill="#e74c3c" opacity="0.85"/>'
        )
        if d["deleted"]:
            parts.append(
                f'<text x="{x_d + bar_w/2:.1f}" y="{y_d - 2}" text-anchor="middle" '
                f'font-size="9" fill="#e74c3c" font-family="Arial">{d["deleted"]}</text>'
            )
        x_lbl = pad_l + (i + 0.5) * group_w
        date_short = d["date"][5:]
        parts.append(
            f'<text x="{x_lbl:.1f}" y="{H - 5}" text-anchor="middle" '
            f'font-size="9" fill="#7f8c8d" font-family="Arial">{date_short}</text>'
        )

    lx = W - 160
    parts.append(
        f'<rect x="{lx}" y="4" width="10" height="10" rx="2" fill="#2ecc71"/>'
        f'<text x="{lx + 13}" y="13" font-size="10" fill="#ccc" font-family="Arial">Додано</text>'
        f'<rect x="{lx + 65}" y="4" width="10" height="10" rx="2" fill="#e74c3c"/>'
        f'<text x="{lx + 78}" y="13" font-size="10" fill="#ccc" font-family="Arial">Видалено</text>'
    )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}">'
        + "".join(parts)
        + "</svg>"
    )


def _build_svg_pct_chart(daily_stats: list) -> str:
    if not daily_stats:
        return ""

    def good_pct(d: dict):
        bs    = d.get("by_state", {})
        total = sum(bs.values())
        if not total:
            return None
        return round(bs.get("good", 0) / total * 100)

    def bad_pct(d: dict):
        bs    = d.get("by_state", {})
        total = sum(bs.values())
        if not total:
            return None
        bad = bs.get("bump", 0) + bs.get("pothole", 0) + bs.get("small pits", 0)
        return round(bad / total * 100)

    goods = [good_pct(d) for d in daily_stats]
    bads  = [bad_pct(d)  for d in daily_stats]

    if all(v is None for v in goods):
        return ""

    W, H  = 500, 150
    pad_l = 34
    pad_b = 26
    pad_t = 20
    pad_r = 10
    iw    = W - pad_l - pad_r
    ih    = H - pad_b - pad_t
    n     = len(daily_stats)

    def to_xy(i: int, v: int) -> tuple:
        x = pad_l + (i / max(n - 1, 1)) * iw
        y = pad_t + ih * (1 - v / 100)
        return x, y

    parts: list = []

    for pct in (0, 25, 50, 75, 100):
        gy = pad_t + ih * (1 - pct / 100)
        lw = "1.2" if pct == 50 else "1"
        col = "rgba(255,255,255,0.20)" if pct == 50 else "rgba(255,255,255,0.07)"
        parts.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{W - pad_r}" y2="{gy:.1f}" '
            f'stroke="{col}" stroke-width="{lw}"/>'
            f'<text x="{pad_l - 3}" y="{gy + 3:.1f}" text-anchor="end" '
            f'font-size="9" fill="#7f8c8d" font-family="Arial">{pct}%</text>'
        )

    def draw_line(pcts, color):
        pts = [(to_xy(i, v)) for i, v in enumerate(pcts) if v is not None]
        if len(pts) < 1:
            return
        if len(pts) > 1:
            d_pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
            parts.append(
                f'<polyline points="{d_pts}" fill="none" stroke="{color}" stroke-width="2.5" '
                f'stroke-linejoin="round" stroke-linecap="round"/>'
            )
        for x, y in pts:
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="{color}"/>')
            v_idx = next(j for j, pv in enumerate(pcts) if pv is not None and to_xy(j, pv)[0] == x)
            v_val = pcts[v_idx]
            label_y = y - 6 if color == "#2ecc71" else y + 14
            parts.append(
                f'<text x="{x:.1f}" y="{label_y:.1f}" text-anchor="middle" '
                f'font-size="9" fill="{color}" font-weight="bold" font-family="Arial">{v_val}%</text>'
            )

    draw_line(goods, "#2ecc71")
    draw_line(bads,  "#e74c3c")

    for i, d in enumerate(daily_stats):
        x_lbl = pad_l + (i / max(n - 1, 1)) * iw
        parts.append(
            f'<text x="{x_lbl:.1f}" y="{H - 5}" text-anchor="middle" '
            f'font-size="9" fill="#7f8c8d" font-family="Arial">{d["date"][5:]}</text>'
        )

    lx = W - 195
    parts.append(
        f'<rect x="{lx}" y="4" width="10" height="10" rx="2" fill="#2ecc71"/>'
        f'<text x="{lx + 13}" y="13" font-size="10" fill="#ccc" font-family="Arial">% хороших доріг</text>'
        f'<rect x="{lx + 105}" y="4" width="10" height="10" rx="2" fill="#e74c3c"/>'
        f'<text x="{lx + 118}" y="13" font-size="10" fill="#ccc" font-family="Arial">% проблемних</text>'
    )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}">'
        + "".join(parts)
        + "</svg>"
    )


async def send_daily_summary() -> None:
    if not subscribers:
        return
    today     = date.today()
    stats     = _daily_counts(today)
    analytics = compute_analytics(markers)

    week_stats = [_daily_counts(today - timedelta(days=i)) for i in range(6, -1, -1)]

    chart_today_svg = _build_svg_bar_chart(stats["by_state"])
    chart_week_svg  = _build_svg_week_chart(week_stats)
    chart_pct_svg   = _build_svg_pct_chart(week_stats)

    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:560px">
      <div style="background:#1a1a2e;padding:20px;text-align:center">
        <h1 style="color:#e94560;margin:0;font-size:22px">&#x1F6E3;&#xFE0F; Щоденний звіт</h1>
        <p style="color:#7f8c8d;margin:6px 0 0;font-size:13px">{today.strftime("%d.%m.%Y")}</p>
      </div>

      <div style="padding:20px;background:#fff">

        <h2 style="color:#2c3e50;font-size:15px;border-bottom:2px solid #eee;padding-bottom:6px;margin-bottom:12px">
          Активність сьогодні
        </h2>
        <table style="width:100%;border-collapse:collapse;margin-bottom:18px">
          <tr>
            <td style="padding:12px;background:#f0fff4;border-radius:6px;text-align:center;width:48%">
              <div style="font-size:36px;font-weight:700;color:#2ecc71">{stats["added"]}</div>
              <div style="font-size:12px;color:#666">Додано точок</div>
            </td>
            <td style="width:4%"></td>
            <td style="padding:12px;background:#fff5f5;border-radius:6px;text-align:center;width:48%">
              <div style="font-size:36px;font-weight:700;color:#e74c3c">{stats["deleted"]}</div>
              <div style="font-size:12px;color:#666">Видалено точок</div>
            </td>
          </tr>
        </table>

        <h2 style="color:#2c3e50;font-size:15px;border-bottom:2px solid #eee;padding-bottom:6px;margin-bottom:12px">
          Розподіл за станом (сьогодні)
        </h2>
        <div style="background:#1a1a2e;padding:12px;border-radius:6px;margin-bottom:18px;line-height:0">
          {chart_today_svg}
        </div>

        <h2 style="color:#2c3e50;font-size:15px;border-bottom:2px solid #eee;padding-bottom:6px;margin-bottom:12px">
          Активність за 7 днів
        </h2>
        <div style="background:#1a1a2e;padding:12px;border-radius:6px;margin-bottom:18px;line-height:0">
          {chart_week_svg}
        </div>

        <h2 style="color:#2c3e50;font-size:15px;border-bottom:2px solid #eee;padding-bottom:6px;margin-bottom:12px">
          Відсоткова динаміка (день до дня)
        </h2>
        <div style="background:#1a1a2e;padding:12px;border-radius:6px;margin-bottom:18px;line-height:0">
          {chart_pct_svg if chart_pct_svg else '<p style="color:#7f8c8d;font-size:12px;padding:10px">Недостатньо даних для побудови графіку</p>'}
        </div>

        <h2 style="color:#2c3e50;font-size:15px;border-bottom:2px solid #eee;padding-bottom:6px;margin-bottom:12px">
          Загальна статистика карти
        </h2>
        <table style="width:100%;border-collapse:collapse">
          <tr>
            <td style="padding:7px 10px;background:#f8f8f8;font-size:13px">Всього точок на карті</td>
            <td style="padding:7px 10px;background:#f8f8f8;font-size:13px;font-weight:700;text-align:right">{analytics["total"]}</td>
          </tr>
          <tr>
            <td style="padding:7px 10px;font-size:13px">Проблемних ділянок</td>
            <td style="padding:7px 10px;font-size:13px;font-weight:700;text-align:right;color:#e74c3c">{analytics["bad_total"]}</td>
          </tr>
          <tr>
            <td style="padding:7px 10px;background:#f8f8f8;font-size:13px">Загальний стан доріг</td>
            <td style="padding:7px 10px;background:#f8f8f8;font-size:13px;font-weight:700;text-align:right">{analytics["severity"].upper()}</td>
          </tr>
        </table>
      </div>

      <div style="background:#f8f8f8;padding:14px;text-align:center;border-top:1px solid #eee">
        <a href="http://localhost:8050/stats" style="color:#3498db;font-size:13px;font-weight:600">
          Переглянути детальну статистику &rarr;
        </a>
        <p style="color:#aaa;font-size:11px;margin-top:8px">Road Condition Monitoring System</p>
      </div>
    </div>
    """
    subject = f"Щоденний звіт дорожнього моніторингу — {today.strftime('%d.%m.%Y')}"
    await send_email(list(subscribers), subject, html)
    log.info("Daily summary sent to %d subscribers", len(subscribers))


async def daily_notification_task() -> None:
    while True:
        now            = datetime.now()
        next_midnight  = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=5, microsecond=0
        )
        sleep_sec = (next_midnight - now).total_seconds()
        log.info("Daily summary scheduled in %.0f s (at midnight)", sleep_sec)
        await asyncio.sleep(sleep_sec)
        try:
            await send_daily_summary()
        except Exception as exc:
            log.error("Daily summary failed: %s", exc)


async def notify_bad_road(new_markers: list) -> None:
    bad = [m for m in new_markers if m.get("road_state") in ("pothole", "small pits")]
    if not bad or not subscribers:
        return

    rows_html = "".join(
        f"<tr>"
        f"<td style='padding:8px;border:1px solid #ddd'>"
        f"<b style='color:#e74c3c'>{LABELS.get(m['road_state'], m['road_state'])}</b></td>"
        f"<td style='padding:8px;border:1px solid #ddd'>{m['lat']:.5f}, {m['lon']:.5f}</td>"
        f"<td style='padding:8px;border:1px solid #ddd'>{str(m.get('timestamp',''))[:19]}</td>"
        f"</tr>"
        for m in bad
    )
    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:600px">
      <h2 style="color:#e74c3c;border-bottom:2px solid #e74c3c;padding-bottom:8px">
        &#x26A0;&#xFE0F; Виявлено {len(bad)} нових дефект{"ів" if len(bad) > 1 else ""} дороги
      </h2>
      <table style="width:100%;border-collapse:collapse;margin-top:12px">
        <tr style="background:#f8f8f8">
          <th style="padding:8px;border:1px solid #ddd;text-align:left">Стан</th>
          <th style="padding:8px;border:1px solid #ddd;text-align:left">Координати</th>
          <th style="padding:8px;border:1px solid #ddd;text-align:left">Час</th>
        </tr>
        {rows_html}
      </table>
      <p style="color:#666;margin-top:16px">
        Відкрийте карту моніторингу для детального перегляду.<br>
        <a href="http://localhost:8050" style="color:#3498db">http://localhost:8050</a>
      </p>
      <hr style="border:none;border-top:1px solid #eee;margin-top:20px"/>
      <p style="color:#aaa;font-size:12px">Road Condition Monitoring System</p>
    </div>
    """
    subject = f"Нові ями на дорозі ({len(bad)} точок)"
    asyncio.create_task(send_email(list(subscribers), subject, html))


async def load_from_store() -> None:
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{STORE_API_URL}/processed_agent_data/") as resp:
                if resp.status == 200:
                    data = await resp.json()
                    for item in data:
                        markers.append({
                            "id":         item.get("id"),
                            "lat":        item["latitude"],
                            "lon":        item["longitude"],
                            "road_state": item["road_state"],
                            "timestamp":  str(item["timestamp"]),
                            "x": item.get("x", 0),
                            "y": item.get("y", 0),
                            "z": item.get("z", 0),
                        })
                    log.info("Loaded %d records from Store REST", len(markers))
    except Exception as exc:
        log.warning("Could not load from Store REST: %s", exc)


def load_from_csv() -> None:
    if not (CSV_ACC_FILE and CSV_GPS_FILE):
        log.info("No CSV paths configured — skipping CSV load")
        return
    try:
        ds = FileDatasource(CSV_ACC_FILE, CSV_GPS_FILE)
        ds.startReading()
        rows = ds.read_all()
        ds.stopReading()
        markers.extend(rows)
        log.info("Loaded %d records from CSV", len(rows))
    except Exception as exc:
        log.warning("Could not load from CSV: %s", exc)


async def broadcast_to_browsers(payload: dict) -> None:
    dead: set = set()
    for ws in browser_clients:
        try:
            await ws.send_json(payload)
        except Exception:
            dead.add(ws)
    browser_clients.difference_update(dead)


async def _handle_store_message(raw: str) -> None:
    try:
        payload = json.loads(raw)
        if isinstance(payload, str):
            payload = json.loads(payload)
        items = payload if isinstance(payload, list) else [payload]

        new_markers: list = []
        for item in items:
            if "agent_data" in item:
                m = {
                    "id":         item.get("id"),
                    "lat":        item["agent_data"]["gps"]["latitude"],
                    "lon":        item["agent_data"]["gps"]["longitude"],
                    "road_state": item["road_state"],
                    "timestamp":  item["agent_data"].get("timestamp", datetime.now().isoformat()),
                    "x": item["agent_data"]["accelerometer"].get("x", 0),
                    "y": item["agent_data"]["accelerometer"].get("y", 0),
                    "z": item["agent_data"]["accelerometer"].get("z", 0),
                }
            else:
                m = {
                    "id":         item.get("id"),
                    "lat":        item["latitude"],
                    "lon":        item["longitude"],
                    "road_state": item["road_state"],
                    "timestamp":  str(item.get("timestamp", datetime.now().isoformat())),
                    "x": item.get("x", 0),
                    "y": item.get("y", 0),
                    "z": item.get("z", 0),
                }
            markers.append(m)
            new_markers.append(m)

        await broadcast_to_browsers({"type": "new_data", "markers": new_markers})
        await notify_bad_road(new_markers)
    except Exception as exc:
        log.error("Error processing Store message: %s", exc)


async def relay_store_websocket() -> None:
    delay = 2
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(STORE_WS_URL) as ws:
                    log.info("Connected to Store WebSocket")
                    delay = 2
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await _handle_store_message(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("Store WS error: %s. Retry in %ds", exc, delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await load_from_store()
    load_from_csv()
    relay_task = asyncio.create_task(relay_store_websocket())
    daily_task = asyncio.create_task(daily_notification_task())
    yield
    relay_task.cancel()
    daily_task.cancel()
    for t in (relay_task, daily_task):
        try:
            await t
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Road Condition MapView", lifespan=lifespan)
templates = Jinja2Templates(directory="templates")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


@app.get("/stats", response_class=HTMLResponse)
async def stats_page(request: Request):
    return templates.TemplateResponse("stats.html", {"request": request})


@app.get("/api/data")
async def api_data():
    return markers


@app.get("/api/analytics")
async def api_analytics():
    return compute_analytics(markers)


@app.get("/api/activity")
async def api_activity():
    return list(reversed(activity_log))


@app.get("/api/daily_stats")
async def api_daily_stats():
    today = date.today()
    result = []
    for i in range(6, -1, -1):
        result.append(_daily_counts(today - timedelta(days=i)))
    return result


class AddPointRequest(BaseModel):
    lat: float
    lon: float
    road_state: str


@app.post("/api/add_point")
async def api_add_point(data: AddPointRequest):
    valid_states = {"good", "bump", "pothole", "small pits"}
    if data.road_state not in valid_states:
        return {"ok": False, "error": "Невірний стан дороги"}

    ts = datetime.now().isoformat()
    payload = [{
        "road_state": data.road_state,
        "agent_data": {
            "accelerometer": {"x": 0.0, "y": 0.0, "z": 0.0},
            "gps": {"latitude": data.lat, "longitude": data.lon},
            "timestamp": ts,
        },
    }]
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{STORE_API_URL}/processed_agent_data/", json=payload
            ) as resp:
                if resp.status != 200:
                    return {"ok": False, "error": f"Store повернув {resp.status}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    manual_marker = {
        "lat": data.lat, "lon": data.lon,
        "road_state": data.road_state, "timestamp": ts,
        "x": 0.0, "y": 0.0, "z": 0.0,
    }
    _log_activity("add", data.road_state, data.lat, data.lon)
    log.info("Manual point added: %s at %.5f, %.5f", data.road_state, data.lat, data.lon)
    await notify_bad_road([manual_marker])
    return {"ok": True}


@app.delete("/api/point/{marker_id}")
async def api_delete_point(marker_id: int):
    target = next((m for m in markers if m.get("id") == marker_id), None)
    if not target:
        return {"ok": False, "error": "Точку не знайдено"}

    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.delete(
                f"{STORE_API_URL}/processed_agent_data/{marker_id}"
            ) as resp:
                if resp.status not in (200, 204):
                    return {"ok": False, "error": f"Store повернув {resp.status}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    markers[:] = [m for m in markers if m.get("id") != marker_id]
    _log_activity("delete", target.get("road_state", ""), target.get("lat", 0), target.get("lon", 0), marker_id)
    await broadcast_to_browsers({"type": "delete", "marker_id": marker_id})
    log.info("Point deleted: id=%d", marker_id)
    return {"ok": True}


@app.get("/api/test_email")
async def api_test_email():
    if not subscribers:
        return {"ok": False, "error": "Немає підписників"}
    html = """
    <div style="font-family:Arial;max-width:500px">
      <h2 style="color:#3498db">&#x2705; Тестовий лист &mdash; Road Monitor</h2>
      <p>SMTP налаштування працюють коректно.</p>
    </div>
    """
    ok = await send_email(list(subscribers), "Тест SMTP — Road Monitor", html)
    if ok:
        return {"ok": True, "sent_to": list(subscribers)}
    return {"ok": False, "error": "Перевірте SMTP налаштування та App Password"}


@app.get("/api/test_daily")
async def api_test_daily():
    await send_daily_summary()
    return {"ok": True}


class SubscribeRequest(BaseModel):
    email: str


class VerifyRequest(BaseModel):
    email: str
    code: str


@app.post("/api/subscribe")
async def api_subscribe(data: SubscribeRequest):
    email = data.email.strip().lower()
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        return {"ok": False, "error": "Невірний формат email"}
    if email in subscribers:
        return {"ok": False, "error": "Цей email вже підписаний"}

    code = str(random.randint(100000, 999999))
    pending_codes[email] = {"code": code, "expires": time.time() + 600}

    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:500px">
      <h2 style="color:#3498db">Підтвердження підписки</h2>
      <p>Ви підписуєтесь на сповіщення про стан дорожнього покриття.</p>
      <div style="background:#f0f8ff;border-left:4px solid #3498db;
                  padding:16px;margin:16px 0;border-radius:4px">
        <p style="margin:0;font-size:14px">Ваш код підтвердження:</p>
        <p style="margin:8px 0 0;font-size:36px;font-weight:bold;
                  letter-spacing:8px;color:#2c3e50">{code}</p>
      </div>
      <p style="color:#666;font-size:13px">Код дійсний 10 хвилин.</p>
      <hr style="border:none;border-top:1px solid #eee"/>
      <p style="color:#aaa;font-size:12px">Road Condition Monitoring System</p>
    </div>
    """
    ok = await send_email([email], "Код підтвердження підписки — Road Monitor", html)
    if ok:
        return {"ok": True, "message": f"Код надіслано на {email}"}
    if not (SMTP_USER and SMTP_PASSWORD):
        log.info("SMTP not configured — verification code for %s: %s", email, code)
        return {"ok": True, "message": f"[DEV] Код підтвердження: {code}"}
    return {"ok": False, "error": "Не вдалось надіслати email"}


@app.post("/api/verify")
async def api_verify(data: VerifyRequest):
    email = data.email.strip().lower()
    code  = data.code.strip()
    entry = pending_codes.get(email)
    if not entry:
        return {"ok": False, "error": "Код не знайдено або вже використано"}
    if time.time() > entry["expires"]:
        del pending_codes[email]
        return {"ok": False, "error": "Код прострочено. Підпишіться знову"}
    if entry["code"] != code:
        return {"ok": False, "error": "Невірний код"}
    del pending_codes[email]
    subscribers.add(email)
    log.info("New subscriber confirmed: %s (total: %d)", email, len(subscribers))
    return {"ok": True, "message": f"✅ {email} успішно підписаний!"}


@app.get("/api/subscribers/count")
async def api_subscribers_count():
    return {"count": len(subscribers)}


@app.websocket("/ws/")
async def browser_websocket(websocket: WebSocket):
    await websocket.accept()
    browser_clients.add(websocket)
    try:
        await websocket.send_json({"type": "snapshot", "markers": markers})
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        browser_clients.discard(websocket)
