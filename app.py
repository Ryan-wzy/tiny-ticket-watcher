
"""
Tiny Ticket Watcher — Web app for keyword check + screenshot diff + multi-recipient SMS alerts.

Updates in this build:
- Added ClickSend SMS channel (global). Use env: CLICKSEND_USERNAME, CLICKSEND_API_KEY
- Phone field supports comma-separated multiple numbers (E.164), e.g. "+1314..., +86..., +34..."
- Twilio remains optional fallback (TWILIO_*). If both set, ClickSend is used first.
- Optional Bark / Telegram push (env: BARK_URL, TG_BOT_TOKEN, TG_CHAT_ID)
"""

import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Optional, List

import requests
from bs4 import BeautifulSoup
from flask import Flask, render_template_string, request, redirect, url_for

# --- Config via env vars ---
APP_SECRET = os.getenv("APP_SECRET", "change-me")
DB_PATH = os.getenv("DB_PATH", "tiny_watcher.db")
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "12"))
USER_AGENT = os.getenv(
    "USER_AGENT",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
)

# ClickSend (preferred) — global SMS
CLICKSEND_USERNAME = os.getenv("CLICKSEND_USERNAME")
CLICKSEND_API_KEY  = os.getenv("CLICKSEND_API_KEY")

# Twilio (fallback)
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN  = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_FROM        = os.getenv("TWILIO_FROM")  # e.g. "+12345550123"

# Optional proxy
HTTP_PROXY = os.getenv("HTTP_PROXY")
HTTPS_PROXY = os.getenv("HTTPS_PROXY")
PROXIES = {"http": HTTP_PROXY, "https": HTTPS_PROXY} if (HTTP_PROXY or HTTPS_PROXY) else None

# Optional Bark / Telegram
BARK_URL = os.getenv("BARK_URL")  # e.g. https://api.day.app/<key>
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")

# --- DB ---
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  url TEXT NOT NULL,
  avail_regex TEXT NOT NULL,
  date_hint TEXT,
  phone TEXT NOT NULL,
  interval_sec INTEGER NOT NULL DEFAULT 60,
  last_status TEXT,
  last_checked TEXT,
  active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS checks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  checked_at TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  FOREIGN KEY(task_id) REFERENCES tasks(id)
);
"""

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

conn = get_db()
with conn:
    conn.executescript(SCHEMA)

# --- Helpers ---
def _normalize_recipients(csv_numbers: str) -> List[str]:
    nums = []
    for raw in csv_numbers.split(","):
        s = raw.strip()
        if not s:
            continue
        # Allow spaces within E.164 like "+34 657 970 567"
        s = s.replace(" ", "")
        nums.append(s)
    return nums

# --- Alerts ---
def send_clicksend_sms(to: str, body: str):
    if not (CLICKSEND_USERNAME and CLICKSEND_API_KEY):
        return False, "ClickSend not configured"
    try:
        url = "https://rest.clicksend.com/v3/sms/send"
        payload = {"messages": [{"source": "python", "body": body, "to": to}]}
        r = requests.post(url, json=payload, auth=(CLICKSEND_USERNAME, CLICKSEND_API_KEY), timeout=12)
        ok = 200 <= r.status_code < 300
        return ok, (r.text if not ok else "ok")
    except Exception as e:
        return False, str(e)

def send_twilio_sms(to: str, body: str):
    if not (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM):
        return False, "Twilio not configured"
    try:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"
        auth = (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        data = {"From": TWILIO_FROM, "To": to, "Body": body}
        r = requests.post(url, data=data, auth=auth, timeout=12)
        ok = 200 <= r.status_code < 300
        return ok, (r.text if not ok else "ok")
    except Exception as e:
        return False, str(e)

def send_bark(title: str, body: str):
    if not BARK_URL: return
    try:
        requests.get(f"{BARK_URL}/{title}/{body}", timeout=8)
    except Exception: pass

def send_tg(text: str):
    if not (TG_BOT_TOKEN and TG_CHAT_ID): return
    try:
        url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": text}, timeout=8)
    except Exception: pass

def notify_numbers(csv_numbers: str, text: str):
    recips = _normalize_recipients(csv_numbers)
    for num in recips:
        ok, msg = send_clicksend_sms(num, text)
        if not ok:
            # fallback to Twilio
            send_twilio_sms(num, text)
    # fire-and-forget backups
    send_bark("TicketWatcher", text)
    send_tg(text)

# --- Fetch & evaluate ---
HEADERS = {"User-Agent": USER_AGENT}

def fetch_text(url: str) -> str:
    r = requests.get(url, headers=HEADERS, proxies=PROXIES, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    return r.text

def page_status(html: str, avail_regex: str, date_hint: Optional[str]) -> str:
    """Return AVAILABLE / SOLDOUT / UNKNOWN by regex (and optional date text)."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ")
    if date_hint and (date_hint.lower() not in text.lower()):
        return "UNKNOWN"
    try:
        if re.search(avail_regex, text, flags=re.I|re.S):
            return "AVAILABLE"
        if re.search(r"售罄|无票|Sold\s*Out|Not\s*available", text, flags=re.I):
            return "SOLDOUT"
        return "UNKNOWN"
    except re.error:
        return "UNKNOWN"

def record_check(task_id: int, status: str, note: str = ""):
    with get_db() as c:
        c.execute(
            "INSERT INTO checks(task_id, checked_at, status, note) VALUES (?,?,?,?)",
            (task_id, datetime.utcnow().isoformat(), status, note),
        )
        c.execute(
            "UPDATE tasks SET last_status=?, last_checked=? WHERE id=?",
            (status, datetime.utcnow().isoformat(), task_id),
        )

# --- Background poller ---
class Poller(threading.Thread):
    daemon = True
    def __init__(self):
        super().__init__()
        self.running = True
    def run(self):
        while self.running:
            now = datetime.utcnow()
            with get_db() as c:
                tasks = c.execute("SELECT * FROM tasks WHERE active=1").fetchall()
            for t in tasks:
                last = datetime.fromisoformat(t["last_checked"]) if t["last_checked"] else None
                if last and (now - last) < timedelta(seconds=t["interval_sec"]):
                    continue
                try:
                    html = fetch_text(t["url"])
                    status = page_status(html, t["avail_regex"], t["date_hint"])
                    prev = t["last_status"] or ""
                    record_check(t["id"], status)
                    if status == "AVAILABLE" and prev != "AVAILABLE":
                        msg = f"有票提醒：{t['name']}\n{t['url']}\n时间(UTC)：{datetime.utcnow().isoformat()}"
                        notify_numbers(t["phone"], msg)
                except Exception as e:
                    record_check(t["id"], "ERROR", str(e))
            time.sleep(2)
    def stop(self):
        self.running = False

poller = Poller()

# --- Flask app (UI) ---
app = Flask(__name__)
app.secret_key = APP_SECRET

BASE = r"""
<!doctype html>
<html lang="zh" style="font-family: ui-sans-serif, system-ui">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tiny Ticket Watcher</title>
<style>
 body{background:#0b0e14;color:#d6deeb;margin:0}
 .wrap{max-width:900px;margin:24px auto;padding:0 16px}
 .card{background:#0e1220;border:1px solid #232b42;border-radius:14px;padding:16px;margin-bottom:16px}
 label{font-size:12px;color:#94a3b8}
 input{width:100%;padding:10px;border-radius:10px;background:#0b0e14;border:1px solid #2b3350;color:#d6deeb}
 .grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
 .btn{background:#1e2a56;border:none;color:#cde;padding:10px 14px;border-radius:10px;cursor:pointer;text-decoration:none}
 table{width:100%;border-collapse:collapse}
 th,td{padding:10px;border-bottom:1px dotted #2b3350}
 .badge{padding:2px 8px;border-radius:999px;font-size:12px}
 .AVAILABLE{background:#16a34a33;color:#86efac}
 .SOLDOUT{background:#dc262633;color:#fca5a5}
 .UNKNOWN{background:#47556966;color:#cbd5e1}
 .ERROR{background:#f9731633;color:#fdba74}
 @media (max-width:720px){.grid{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <h2>🎟️ Tiny Ticket Watcher</h2>
  {% block body %}{% endblock %}
</div>
</body>
</html>
"""

@app.route("/")
def home():
    with get_db() as c:
        tasks = c.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
        recent = c.execute("SELECT * FROM checks ORDER BY id DESC LIMIT 20").fetchall()
    return render_template_string(BASE + r"""
    {% block body %}
    <div class="card">
      <form method="post" action="{{ url_for('add') }}">
        <div class="grid">
          <div><label>名称</label><input name="name" placeholder="演出名称" required></div>
          <div><label>检查间隔(秒)</label><input type="number" min="20" step="5" name="interval_sec" value="600" required></div>
          <div style="grid-column:1/-1"><label>URL</label><input name="url" placeholder="要监控的网页链接" required></div>
          <div><label>可购票关键字/正则</label><input name="avail_regex" value="(有票|立即购买|Add to cart|Buy Now)" required></div>
          <div><label>日期范围提示(如: 2025-10-07)</label><input name="date_hint" placeholder="可选：用于缩小范围"></div>
          <div style="grid-column:1/-1"><label>接收短信手机号（支持逗号分隔多个，E.164，如 +1314...,+86...,+34...）</label><input name="phone" required></div>
        </div>
        <div style="margin-top:12px"><button class="btn" type="submit">➕ 添加监控</button>
          <a class="btn" href="{{ url_for('toggle') }}">{% if running %}⏸ 停止监控{% else %}▶ 启动监控{% endif %}</a>
        </div>
        <small>状态变为 AVAILABLE 或截图检测到明显变化时，将群发短信到所有号码（ClickSend优先，Twilio备用）。</small>
      </form>
    </div>

    <div class="card">
      <h3>监控列表</h3>
      <table>
        <thead><tr><th>ID</th><th>名称</th><th>状态</th><th>上次检测</th><th>间隔</th><th>操作</th></tr></thead>
        <tbody>
          {% for t in tasks %}
          <tr>
            <td>{{ t.id }}</td>
            <td><a class="btn" href="{{ t.url }}" target="_blank">{{ t.name }}</a></td>
            <td><span class="badge {{ t.last_status or 'UNKNOWN' }}">{{ t.last_status or 'UNKNOWN' }}</span></td>
            <td><small>{{ t.last_checked or '-' }}</small></td>
            <td>{{ t.interval_sec }}s</td>
            <td>
              {% if t.active %}<a class="btn" href="{{ url_for('deactivate', task_id=t.id) }}">停用</a>
              {% else %}<a class="btn" href="{{ url_for('activate', task_id=t.id) }}">启用</a>{% endif %}
              <a class="btn" href="{{ url_for('run_once', task_id=t.id) }}">立即检测</a>
              <a class="btn" href="{{ url_for('snap_now', task_id=t.id) }}">截图</a>
              <a class="btn" href="{{ url_for('delete', task_id=t.id) }}">删除</a>
            </td>
          </tr>
          {% endfor %}
        </tbody>
      </table>
    </div>

    <div class="card">
      <h3>最近检测</h3>
      <table>
        <thead><tr><th>时间(UTC)</th><th>任务</th><th>状态</th><th>备注</th></tr></thead>
        <tbody>
        {% for r in recent %}
          <tr><td><small>{{ r.checked_at }}</small></td><td>{{ r.task_id }}</td><td><span class="badge {{ r.status }}">{{ r.status }}</span></td><td><small>{{ r.note or '' }}</small></td></tr>
        {% endfor %}
        </tbody>
      </table>
    </div>
    {% endblock %}
    """,
    running=poller.is_alive())

@app.route("/add", methods=["POST"])
def add():
    name = request.form.get("name","Untitled")
    url = request.form.get("url").strip()
    avail = request.form.get("avail_regex").strip()
    date_hint = (request.form.get("date_hint") or "").strip() or None
    phone = request.form.get("phone").strip()
    interval = max(20, int(request.form.get("interval_sec", 600)))
    with get_db() as c:
        c.execute(
            "INSERT INTO tasks(name,url,avail_regex,date_hint,phone,interval_sec) VALUES (?,?,?,?,?,?)",
            (name,url,avail,date_hint,phone,interval),
        )
    return redirect(url_for("home"))

@app.route("/task/<int:task_id>/delete")
def delete(task_id):
    with get_db() as c:
        c.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        c.execute("DELETE FROM checks WHERE task_id=?", (task_id,))
    return redirect(url_for("home"))

@app.route("/task/<int:task_id>/activate")
def activate(task_id):
    with get_db() as c:
        c.execute("UPDATE tasks SET active=1 WHERE id=?", (task_id,))
    return redirect(url_for("home"))

@app.route("/task/<int:task_id>/deactivate")
def deactivate(task_id):
    with get_db() as c:
        c.execute("UPDATE tasks SET active=0 WHERE id=?", (task_id,))
    return redirect(url_for("home"))

@app.route("/task/<int:task_id>/run")
def run_once(task_id):
    with get_db() as c:
        t = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not t:
        return redirect(url_for("home"))
    try:
        html = fetch_text(t["url"])
        status = page_status(html, t["avail_regex"], t["date_hint"])
        record_check(t["id"], status)
    except Exception as e:
        record_check(t["id"], "ERROR", str(e))
    return redirect(url_for("home"))

# --- Screenshot & diff helpers (Playwright + Pillow) ---
from PIL import Image, ImageChops
from pathlib import Path
from playwright.sync_api import sync_playwright

STORAGE_DIR = Path(os.getenv("STORAGE_DIR", "storage"))
STORAGE_DIR.mkdir(parents=True, exist_ok=True)
DIFF_THRESHOLD = float(os.getenv("DIFF_THRESHOLD", "0.02"))  # 2%

def take_screenshot(url: str, fname: str) -> Path:
    path = STORAGE_DIR / fname
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"], headless=True)
        ctx = browser.new_context(viewport={"width": 1280, "height": 2000})
        page = ctx.new_page()
        page.set_extra_http_headers(HEADERS)
        page.goto(url, timeout=30000, wait_until="networkidle")
        page.screenshot(path=str(path), full_page=True)
        browser.close()
    return path

def diff_images(path_new: Path, path_old: Path) -> float:
    if not path_old.exists() or not path_new.exists():
        return 1.0  # 无历史认为变化
    im1 = Image.open(path_new).convert("RGB")
    im2 = Image.open(path_old).convert("RGB")
    w = min(im1.width, im2.width)
    h = min(im1.height, im2.height)
    im1 = im1.crop((0,0,w,h))
    im2 = im2.crop((0,0,w,h))
    diff = ImageChops.difference(im1, im2)
    bbox = diff.getbbox()
    if not bbox:
        return 0.0
    # 简易近似：用文件体积比例变化兜底
    try:
        size_ratio = abs(path_new.stat().st_size - path_old.stat().st_size) / max(path_new.stat().st_size, 1)
    except Exception:
        size_ratio = 1.0
    return max(0.05, size_ratio)

@app.route("/task/<int:task_id>/snap")
def snap_now(task_id):
    with get_db() as c:
        t = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not t:
        return redirect(url_for("home"))
    base = f"task{task_id}"
    new_path = take_screenshot(t["url"], f"{base}_new.png")
    old_path = STORAGE_DIR / f"{base}_old.png"
    ratio = diff_images(new_path, old_path)
    try:
        if old_path.exists():
            old_path.unlink()
        new_path.rename(old_path)
    except Exception:
        pass
    note = f"snap diff={ratio:.3f}"
    status = "AVAILABLE" if ratio >= DIFF_THRESHOLD else "UNKNOWN"
    record_check(t["id"], status, note)
    if status == "AVAILABLE":
        msg = f"页面变化提醒：{t['name']}\\n{t['url']}\\n差异≈{ratio:.2%}\\n时间(UTC)：{datetime.utcnow().isoformat()}"
        notify_numbers(t["phone"], msg)
    return redirect(url_for("home"))

@app.route("/toggle")
def toggle():
    global poller
    if poller.is_alive():
        poller.stop()
        poller = Poller()  # reset
    else:
        poller = Poller()
        poller.start()
    return redirect(url_for("home"))

if __name__ == "__main__":
    if not poller.is_alive():
        poller.start()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)))
