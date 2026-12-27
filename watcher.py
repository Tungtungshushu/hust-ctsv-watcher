"""
HUST CTSV Event Watcher -> Telegram Bot Notifier
Designed primarily for PHONE-ONLY alerts when your PC is OFF (GitHub Actions),
plus optional fast local loop mode when your PC is ON.

Modes:
  1) GitHub Actions / cloud alarm mode (default when PC is off):
       python watcher.py --cloud-alarm
     - When a new event is found: sends immediate alert + repeats every 20s for ~3 min
       inside the same run, waiting for /stop from Telegram.
     - Persists active_alarm in state.json so subsequent Actions runs keep reminding
       you on your phone until you send /stop (or reach max_cloud_reminders).

  2) Fast local loop mode (PC/VPS on):
       python watcher.py --loop --interval 20 --repeat-alert --repeat-every 15
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from playwright.sync_api import (
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

TARGET_URL = "https://ctsv.hust.edu.vn/dat-ve"
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
SEND_TEST_MESSAGE = os.getenv("SEND_TEST_MESSAGE", "false").lower() in ("1", "true", "yes")
REQUEST_TIMEOUT = 15
DEFAULT_INTERVAL = 20
DEFAULT_REPEAT_EVERY = 15
DEFAULT_MAX_REPEATS = 40
CLOUD_BURST_SECONDS = 180  # Repeat every 20s for ~3 min inside a GitHub Actions run
CLOUD_BURST_EVERY = 20
CLOUD_MAX_REMINDERS = 20

VN_TZ = timezone(timedelta(hours=7))

EMPTY_MARKERS = (
    "hiện chưa có sự kiện nào đang mở đăng ký",
    "chưa có sự kiện nào",
    "không có sự kiện",
)

STOP_COMMANDS = ("/stop", "stop", "/ok", "ok", "tat", "tắt", "done")

EXTRACT_JS = """() => {
    const results = [];
    const seen = new Set();

    const pushItem = (text, href = '') => {
        const cleaned = (text || '').replace(/\\s+/g, ' ').trim();
        if (!cleaned || cleaned.length < 12) return;
        if (seen.has(cleaned)) return;
        seen.add(cleaned);
        results.push({ text: cleaned, href: href || '' });
    };

    const tables = document.querySelectorAll('table');
    for (const table of tables) {
        const rows = table.querySelectorAll('tbody tr');
        for (const tr of rows) {
            const txt = tr.innerText || '';
            const link = tr.querySelector('a[href]');
            pushItem(txt, link ? link.href : '');
        }
    }

    if (results.length === 0) {
        const containers = document.querySelectorAll(
            'main [class*="event"], main [class*="card"], main [class*="ticket"], main [class*="item"], article'
        );
        for (const el of containers) {
            const txt = el.innerText || '';
            const link = el.querySelector('a[href]');
            if (txt.length >= 20 && txt.length <= 600) {
                pushItem(txt, link ? link.href : '');
            }
        }
    }

    return {
        items: results,
        bodyText: (document.body ? document.body.innerText : '').slice(0, 8000),
    };
}"""


def now_vn_str() -> str:
    return datetime.now(VN_TZ).strftime("%H:%M:%S %d/%m/%Y")


def default_state() -> dict[str, Any]:
    return {
        "seen_events": [],
        "last_checked": None,
        "active_alarm": None,
    }


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return default_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default_state()
        data.setdefault("seen_events", [])
        data.setdefault("last_checked", None)
        data.setdefault("active_alarm", None)
        return data
    except (json.JSONDecodeError, OSError):
        return default_state()


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def make_event_id(text: str, href: str = "") -> str:
    raw = f"{normalize_text(text).lower()}|{href.strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def ring_local_bell(repeat: int = 1) -> None:
    try:
        if os.name == "nt":
            import winsound
            for _ in range(repeat):
                winsound.Beep(1200, 220)
                time.sleep(0.1)
        else:
            for _ in range(repeat):
                sys.stdout.write("\a")
                sys.stdout.flush()
                time.sleep(0.25)
    except Exception:
        pass


def send_telegram(message_html: str, add_open_button: bool = False) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError(
            "Thiếu TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID trong biến môi trường / GitHub Secrets."
        )
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    if add_open_button:
        payload["reply_markup"] = {
            "inline_keyboard": [
                [{"text": "🎟 Mở trang Đặt vé ngay", "url": TARGET_URL}]
            ]
        }
    resp = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
    if not resp.ok:
        raise RuntimeError(f"Telegram API lỗi {resp.status_code}: {resp.text[:300]}")


def get_latest_update_id() -> int:
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
        resp = requests.get(url, params={"timeout": 0, "limit": 5}, timeout=10)
        if not resp.ok:
            return 0
        data = resp.json().get("result", [])
        if not data:
            return 0
        return max(int(item["update_id"]) for item in data)
    except Exception:
        return 0


def check_telegram_stop_command(offset: int) -> tuple[bool, int]:
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
        resp = requests.get(url, params={"offset": offset, "timeout": 0}, timeout=10)
        if not resp.ok:
            return False, offset
        updates = resp.json().get("result", [])
        next_offset = offset
        for upd in updates:
            upd_id = int(upd.get("update_id", 0))
            if upd_id >= next_offset:
                next_offset = upd_id + 1
            msg = upd.get("message") or upd.get("edited_message") or {}
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            text = (msg.get("text") or "").strip().lower()
            if chat_id == str(TELEGRAM_CHAT_ID) and text in STOP_COMMANDS:
                return True, next_offset
        return False, next_offset
    except Exception:
        return False, offset


def run_burst_alarm(
    count_start: int,
    offset: int,
    repeat_every: int,
    max_duration_sec: int,
    local_bell: bool,
) -> tuple[bool, int, int]:
    """
    Repeats Telegram reminders until /stop is received or max_duration_sec expires.
    Returns (stopped_by_user, new_count, next_offset).
    """
    start_ts = time.monotonic()
    count = count_start
    next_offset = offset

    while (time.monotonic() - start_ts) < max_duration_sec:
        elapsed = 0
        while elapsed < repeat_every and (time.monotonic() - start_ts) < max_duration_sec:
            time.sleep(2)
            elapsed += 2
            stopped, next_offset = check_telegram_stop_command(next_offset)
            if stopped:
                send_telegram("🔕 <b>Đã tắt báo động!</b> Chúc bạn đặt vé thành công nhé.")
                return True, count, next_offset
            if local_bell and elapsed % 6 == 0:
                ring_local_bell(repeat=1)

        if (time.monotonic() - start_ts) >= max_duration_sec:
            break

        count += 1
        reminder = (
            f"🚨 <b>NHẮC LẦN {count}: VẪN CÓ SỰ KIỆN MỚI!</b>\n"
            f"🕒 {html.escape(now_vn_str())}\n"
            "Gửi <code>/stop</code> để tắt báo động trên điện thoại."
        )
        try:
            send_telegram(reminder, add_open_button=True)
        except Exception as exc:
            print(f"[WARN] Không gửi được tin nhắc lần {count}: {exc}", file=sys.stderr)
        if local_bell:
            ring_local_bell(repeat=2)

    return False, count, next_offset


def parse_extracted(raw_items: dict[str, Any]) -> list[dict[str, str]]:
    body_lower = normalize_text(raw_items.get("bodyText", "")).lower()
    items = raw_items.get("items", []) or []

    filtered: list[dict[str, str]] = []
    for item in items:
        text = normalize_text(item.get("text", ""))
        lower = text.lower()
        if any(marker in lower for marker in EMPTY_MARKERS):
            continue
        if "cần đăng nhập office 365" in lower or "đăng nhập lại bằng office 365" in lower:
            continue
        if text in ("Đóng", "Làm mới", "Sự kiện sắp tới Vé của tôi Đã diễn ra"):
            continue
        filtered.append({"text": text, "href": item.get("href", "").strip()})

    if not filtered and not any(marker in body_lower for marker in EMPTY_MARKERS):
        print(
            "[INFO] Không tìm thấy dòng sự kiện rõ ràng và cũng không thấy câu thông báo trống. "
            "Có thể giao diện web đã thay đổi."
        )

    return filtered


def scrape_page(page: Page, is_first_load: bool) -> list[dict[str, str]]:
    if is_first_load:
        page.goto(TARGET_URL, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(1200)
    else:
        refreshed = False
        try:
            btn = page.get_by_role("button", name=re.compile(r"làm mới", re.I))
            if btn.count() > 0:
                btn.first.click(timeout=3000)
                page.wait_for_timeout(1200)
                refreshed = True
        except Exception:
            refreshed = False

        if not refreshed:
            page.reload(wait_until="networkidle", timeout=35000)
            page.wait_for_timeout(1000)

    raw_items = page.evaluate(EXTRACT_JS)
    return parse_extracted(raw_items)


def format_alert_message(
    new_events: list[dict[str, str]],
    repeat_hint: bool = False,
) -> str:
    lines = [
        "🚨🎟 <b>CÓ SỰ KIỆN MỚI TRÊN CTSV HUST!</b>",
        f"🕒 Phát hiện lúc: <code>{html.escape(now_vn_str())}</code>",
        "",
    ]
    for idx, ev in enumerate(new_events[:10], start=1):
        snippet = ev["text"]
        if len(snippet) > 280:
            snippet = snippet[:277] + "..."
        lines.append(f"<b>{idx}.</b> {html.escape(snippet)}")
        if ev.get("href") and ev["href"].startswith("http"):
            lines.append(f"   🔗 {html.escape(ev['href'])}")
        lines.append("")

    if len(new_events) > 10:
        lines.append(f"... và {len(new_events) - 10} mục khác.")
        lines.append("")

    if repeat_hint:
        lines.append("🔔 <i>Bot sẽ báo liên tục về điện thoại — nhắn <code>/stop</code> để tắt báo động.</i>")
    else:
        lines.append("Vào giữ chỗ ngay bằng tài khoản Office 365 (@sis.hust.edu.vn)!")
    return "\n".join(lines)


def handle_active_cloud_alarm(state: dict[str, Any]) -> bool:
    """
    If a cloud alarm is active from an earlier GitHub Actions run, check /stop first.
    If not stopped, send a reminder burst and return True (handled).
    If stopped or capped out, clear active_alarm and return False.
    """
    alarm = state.get("active_alarm")
    if not isinstance(alarm, dict) or not alarm.get("active"):
        return False

    offset = int(alarm.get("offset", 0))
    count = int(alarm.get("count", 1))

    stopped, next_offset = check_telegram_stop_command(offset)
    if stopped:
        send_telegram("🔕 <b>Đã tắt báo động!</b> Chúc bạn đặt vé thành công nhé.")
        print("[ALARM] Nhận lệnh /stop từ Telegram. Tắt active_alarm.")
        state["active_alarm"] = None
        save_state(state)
        return True

    if count >= CLOUD_MAX_REMINDERS:
        print(f"[ALARM] Đã đạt trần {CLOUD_MAX_REMINDERS} lần nhắc. Tự tắt active_alarm.")
        state["active_alarm"] = None
        save_state(state)
        return True

    count += 1
    reminder = (
        f"🚨 <b>NHẮC LẦN {count}: VẪN CÓ SỰ KIỆN MỚI CHƯA TẮT BÁO ĐỘNG!</b>\n"
        f"🕒 {html.escape(now_vn_str())}\n"
        "Nhắn <code>/stop</code> để tắt báo động trên điện thoại."
    )
    send_telegram(reminder, add_open_button=True)

    # Burst reminders inside this run as well
    stopped, count, next_offset = run_burst_alarm(
        count_start=count,
        offset=next_offset,
        repeat_every=CLOUD_BURST_EVERY,
        max_duration_sec=CLOUD_BURST_SECONDS,
        local_bell=False,
    )
    if stopped or count >= CLOUD_MAX_REMINDERS:
        state["active_alarm"] = None
    else:
        alarm["count"] = count
        alarm["offset"] = next_offset
        state["active_alarm"] = alarm
    save_state(state)
    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="HUST CTSV Event Watcher -> Telegram")
    parser.add_argument(
        "--cloud-alarm",
        action="store_true",
        help="Chế độ GitHub Actions: báo liên tục về điện thoại cho đến khi nhắn /stop.",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Chế độ chạy trên máy/VPS: giữ trình duyệt mở sẵn và quét liên tục.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL,
        help="Khoảng nghỉ giữa mỗi lần kiểm tra ở chế độ --loop (giây, mặc định 20s).",
    )
    parser.add_argument(
        "--repeat-alert",
        action="store_true",
        help="Báo liên tục khi chạy --loop cho đến khi nhắn /stop hoặc bấm Ctrl+C.",
    )
    parser.add_argument(
        "--repeat-every",
        type=int,
        default=DEFAULT_REPEAT_EVERY,
        help="Khoảng nghỉ giữa các lần nhắc ở chế độ --loop (giây, mặc định 15s).",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="Gửi tin nhắn test về Telegram khi khởi động.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    send_test = args.test or SEND_TEST_MESSAGE
    interval = max(10, args.interval)
    repeat_every = max(10, args.repeat_every)

    if send_test:
        msg = (
            "✅ <b>Test thành công!</b>\n"
            f"Bot theo dõi <code>{TARGET_URL}</code> đang hoạt động.\n"
            "Khi có sự kiện mới, bot sẽ báo liên tục về điện thoại — nhắn <code>/stop</code> để tắt.\n"
            f"🕒 Thời gian: <code>{html.escape(now_vn_str())}</code>"
        )
        send_telegram(msg, add_open_button=True)
        print("[OK] Đã gửi tin nhắn test Telegram.")

    state = load_state()
    seen_ids: set[str] = set(state.get("seen_events", []))

    # Cloud alarm mode: continue reminding if an alarm is already active
    if args.cloud_alarm and handle_active_cloud_alarm(state):
        return 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="vi-VN",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        try:
            first_load = True
            while True:
                try:
                    events = scrape_page(page, is_first_load=first_load)
                    first_load = False

                    new_events: list[dict[str, str]] = []
                    for ev in events:
                        ev_id = make_event_id(ev["text"], ev.get("href", ""))
                        if ev_id not in seen_ids:
                            ev["id"] = ev_id
                            new_events.append(ev)

                    if new_events:
                        print(f"[NEW] {now_vn_str()} — Phát hiện {len(new_events)} sự kiện mới!")
                        offset = get_latest_update_id() + 1
                        for ev in new_events:
                            seen_ids.add(ev["id"])
                        state["seen_events"] = sorted(seen_ids)
                        state["last_checked"] = now_vn_str()

                        if args.cloud_alarm:
                            send_telegram(format_alert_message(new_events, repeat_hint=True), add_open_button=True)
                            stopped, count, next_offset = run_burst_alarm(
                                count_start=1,
                                offset=offset,
                                repeat_every=CLOUD_BURST_EVERY,
                                max_duration_sec=CLOUD_BURST_SECONDS,
                                local_bell=False,
                            )
                            if stopped or count >= CLOUD_MAX_REMINDERS:
                                state["active_alarm"] = None
                            else:
                                state["active_alarm"] = {
                                    "active": True,
                                    "started_at": now_vn_str(),
                                    "count": count,
                                    "offset": next_offset,
                                }
                            save_state(state)
                            return 0

                        elif args.repeat_alert:
                            send_telegram(format_alert_message(new_events, repeat_hint=True), add_open_button=True)
                            ring_local_bell(repeat=3)
                            run_burst_alarm(
                                count_start=1,
                                offset=offset,
                                repeat_every=repeat_every,
                                max_duration_sec=600,
                                local_bell=True,
                            )
                        else:
                            send_telegram(format_alert_message(new_events), add_open_button=True)
                    else:
                        print(f"[{now_vn_str()}] Chưa có sự kiện mới (đọc được {len(events)} mục).")

                    state["seen_events"] = sorted(seen_ids)
                    state["last_checked"] = now_vn_str()
                    save_state(state)

                    if not args.loop:
                        return 0
                except PlaywrightTimeoutError as exc:
                    print(f"[WARN] {now_vn_str()} Timeout: {exc}", file=sys.stderr)
                    first_load = True
                    if not args.loop:
                        return 0
                except Exception as exc:
                    print(f"[ERROR] {now_vn_str()} Lỗi: {exc}", file=sys.stderr)
                    first_load = True
                    if not args.loop:
                        return 1

                sleep_sec = max(10, interval + random.uniform(-2, 3))
                time.sleep(sleep_sec)
        except KeyboardInterrupt:
            print("\n[INFO] Đã dừng watcher / tắt báo động.")
            return 0
        finally:
            browser.close()


if __name__ == "__main__":
    raise SystemExit(main())
