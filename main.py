"""
Турнир: регистрация команд с оплатой через Kaspi (ручное подтверждение).

Запуск локально:
    pip install -r requirements.txt
    ADMIN_PASSWORD=секрет uvicorn main:app --reload

Переменные окружения:
    ADMIN_PASSWORD      пароль для /admin (обязательно)
    DATA_DIR            папка для базы и чеков (на Railway: путь к Volume, например /data)
    TELEGRAM_BOT_TOKEN  токен бота от @BotFather (заявки с чеками приходят в Telegram)
    TELEGRAM_CHAT_ID    ваш chat id (бот сам пришлёт его в ответ на /start)
    PUBLIC_URL          адрес сайта; на Railway подставляется сам из RAILWAY_PUBLIC_DOMAIN
    WHATSAPP_PHONE      ваш номер WhatsApp для уведомлений (через CallMeBot), например +77771234567
    WHATSAPP_APIKEY     ключ от CallMeBot
"""
import csv
import hashlib
import hmac
import html
import io
import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from starlette.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
CHECKS_DIR = DATA_DIR / "checks"
DB_PATH = DATA_DIR / "turnir.db"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
PUBLIC_URL = (os.environ.get("PUBLIC_URL", "").strip() or (f"https://{_domain}" if _domain else "")).rstrip("/")
WA_PHONE = os.environ.get("WHATSAPP_PHONE", "").strip()
WA_APIKEY = os.environ.get("WHATSAPP_APIKEY", "").strip()
TG_SECRET = hmac.new(TG_TOKEN.encode(), b"turnir-webhook", hashlib.sha256).hexdigest()[:48]

MAX_CHECK_BYTES = 8 * 1024 * 1024
ALLOWED_EXT = {
    "application/pdf": ".pdf",
}
ACTIVE = ("pending", "confirmed")
TZ_OFFSET = 5 * 3600  # время Казахстана (UTC+5) в выгрузке

DEFAULT_SETTINGS = {
    "title": "Турнир",
    "clan": "QARA QYRAN",
    "game": "PUBG MOBILE",
    "date": "",
    "prize": "",
    "prize_1": "35000",
    "prize_2": "20000",
    "prize_3": "15000",
    "prize_mvp": "12000",
    "support_phone": "",
    "support_telegram": "",
    "whatsapp_checks": "",
    "host_name": "",
    "start_at": "2026-12-19T21:00",
    "reserved_slots": "1,2",
    "tg_channels": "https://t.me/pubgmkaz",
    "tg_admins": "https://t.me/kulimdewi",
    "maps": "Эрангель\nМирамар\nЭрангель\nРондо",
    "host_tiktok": "",
    "price": "2000",
    "slots": "20",
    "team_size": "4",
    "kaspi_phone": "",
    "kaspi_name": "",
    "organizer_contact": "",
    "rules": "",
    "open": "1",
}

DATA_DIR.mkdir(parents=True, exist_ok=True)
CHECKS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Турнир")


# ---------- база ----------

def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


# Команды, которые нужно восстановить после потери данных 12.12.
# Каждая добавляется только один раз (отметка restored_<код> в настройках).
RESTORE_TEAMS = [
    {"code": "FA20A73F", "team_name": "TRX TEAM", "contact": "@vveenneerraa0720",
     "players": ["TRX T W I Z", "TRXMOOKKI44", "TRXNURZHAN7", "TRXWINX"]},
    {"code": "72AFA9AF", "team_name": "SF TEAM", "contact": "@vveenneerraa0720",
     "players": ["SF ÇHÂRLIĘ", "SF XANTARES", "SF M1xdyn", "SFēAsumaW"]},
    {"code": "54873B6A", "team_name": "DESTRUCTION", "contact": "@inosya",
     "players": ["destYUMI", "destPLAYECHKA", "destSARYKYZ", "destDIŁEMMA"]},
    {"code": "DAD095DC", "team_name": "DEST PRIME", "contact": "@inosya",
     "players": ["dmsINOSYA", "dmsBU1RA", "dmsNEEX", "destABASHēXAN"]},
]


def restore_teams(c):
    for t in RESTORE_TEAMS:
        flag = "restored_" + t["code"]
        if c.execute("SELECT 1 FROM settings WHERE key=?", (flag,)).fetchone():
            continue
        exists = c.execute("SELECT 1 FROM teams WHERE code=?", (t["code"],)).fetchone() or any(
            " ".join(r["team_name"].split()).lower() == t["team_name"].lower()
            for r in c.execute("SELECT team_name FROM teams WHERE status IN ('pending','confirmed')"))
        if not exists:
            players = json.dumps([{"nick": n, "game_id": ""} for n in t["players"]], ensure_ascii=False)
            c.execute(
                "INSERT INTO teams(code, team_name, contact, players, status, note, created_at, slot_no)"
                " VALUES(?,?,?,?, 'confirmed', 'восстановлена после сбоя', ?, ?)",
                (t["code"], t["team_name"], t["contact"], players, int(time.time()),
                 t.get("slot") or free_slot_no(c)),
            )
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, '1')", (flag,))


def reserved_slots(c):
    """Слоты, которые остаются свободными и занимаются в последнюю очередь (настройка «1,2,3»)."""
    row = c.execute("SELECT value FROM settings WHERE key='reserved_slots'").fetchone()
    out = set()
    for part in str(row[0] if row else "").replace(" ", "").split(","):
        if part.isdigit():
            out.add(int(part))
    return out


def free_slot_no(c):
    """Свободный номер слота: сначала обычные по порядку, зарезервированные (1–3) — в последнюю очередь."""
    used = {r[0] for r in c.execute(
        "SELECT slot_no FROM teams WHERE status='confirmed' AND slot_no IS NOT NULL")}
    row = c.execute("SELECT value FROM settings WHERE key='slots'").fetchone()
    try:
        total = int(row[0]) if row else 20
    except ValueError:
        total = 20
    reserved = reserved_slots(c)
    for n in range(1, total + 1):
        if n not in used and n not in reserved:
            return n
    for n in sorted(reserved):
        if 1 <= n <= total and n not in used:
            return n
    n = total + 1
    while n in used:
        n += 1
    return n


def shift_off_reserved(c):
    """Один раз: переставить подтверждённые команды из слотов 1–3 вниз (4, 5, 6…), порядок сохраняется."""
    if c.execute("SELECT 1 FROM settings WHERE key='shift_reserved_done'").fetchone():
        return
    rows = c.execute("SELECT id FROM teams WHERE status='confirmed' ORDER BY slot_no IS NULL, slot_no, created_at").fetchall()
    c.execute("UPDATE teams SET slot_no=NULL WHERE status='confirmed'")
    for r in rows:
        c.execute("UPDATE teams SET slot_no=? WHERE id=?", (free_slot_no(c), r["id"]))
    c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('shift_reserved_done', '1')")


def shift_to_reserve_two(c):
    """Один раз (18.12): резерв только слоты 1 и 2, команды поднимаются вверх и начинаются с №3.
    Команды, которые ты сам поставил в слоты 1–2, остаются на месте. Порядок остальных сохраняется."""
    if c.execute("SELECT 1 FROM settings WHERE key='shift_reserve2_done'").fetchone():
        return
    c.execute("UPDATE settings SET value='1,2' WHERE key='reserved_slots'")
    keep = reserved_slots(c)
    rows = c.execute("SELECT id, slot_no FROM teams WHERE status='confirmed'"
                     " ORDER BY slot_no IS NULL, slot_no, created_at").fetchall()
    movable = [r for r in rows if r["slot_no"] not in keep]
    for r in movable:
        c.execute("UPDATE teams SET slot_no=NULL WHERE id=?", (r["id"],))
    for r in movable:
        c.execute("UPDATE teams SET slot_no=? WHERE id=?", (free_slot_no(c), r["id"]))
    c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('shift_reserve2_done', '1')")


def init_db():
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS support (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                contact TEXT NOT NULL,
                message TEXT NOT NULL,
                team_code TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS teams (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                team_name TEXT NOT NULL,
                contact TEXT NOT NULL,
                players TEXT NOT NULL,
                check_file TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            );
            """
        )
        for k, v in DEFAULT_SETTINGS.items():
            c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (k, v))
        # дата турнира: старое значение без времени заменяем на дату со временем
        c.execute("UPDATE settings SET value='19 декабря, 21:00' WHERE key='date' AND value IN ('', '19.12.2026')")
        # @kulimdewi — админ, а не канал: убираем его из списка каналов (старое значение по умолчанию)
        c.execute("UPDATE settings SET value='https://t.me/pubgmkaz' WHERE key='tg_channels'"
                  " AND value='https://t.me/pubgmkaz\nhttps://t.me/kulimdewi'")
        # новый порядок карт (18.12): Эрангель, Мирамар, Эрангель, Рондо — если стоял прежний порядок
        c.execute("UPDATE settings SET value=? WHERE key='maps' AND value=?",
                  ("Эрангель\nМирамар\nЭрангель\nРондо", "Эрангель\nРондо\nМирамар\nЭрангель"))
        cols = {r["name"] for r in c.execute("PRAGMA table_info(teams)")}
        if "tg_msg_id" not in cols:
            c.execute("ALTER TABLE teams ADD COLUMN tg_msg_id INTEGER")
        if "slot_no" not in cols:
            c.execute("ALTER TABLE teams ADD COLUMN slot_no INTEGER")
        # номер слота есть только у подтверждённых команд
        c.execute("UPDATE teams SET slot_no=NULL WHERE status!='confirmed'")
        for r in c.execute("SELECT id FROM teams WHERE status='confirmed' AND slot_no IS NULL"
                           " ORDER BY created_at").fetchall():
            c.execute("UPDATE teams SET slot_no=? WHERE id=?", (free_slot_no(c), r["id"]))
        restore_teams(c)
        shift_off_reserved(c)
        shift_to_reserve_two(c)


init_db()


def get_settings(c):
    return {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM settings")}


def int_setting(s, key):
    try:
        return int(s.get(key) or DEFAULT_SETTINGS[key])
    except ValueError:
        return int(DEFAULT_SETTINGS[key])


def team_row(r, admin=False):
    d = {
        "team_name": r["team_name"],
        "players": json.loads(r["players"]),
        "status": r["status"],
        "slot": r["slot_no"],
        "created_at": r["created_at"],
    }
    if admin:
        d.update(
            id=r["id"],
            code=r["code"],
            contact=r["contact"],
            note=r["note"] or "",
            has_check=bool(r["check_file"]),
        )
    return d


def norm(s):
    return " ".join((s or "").split()).lower()


# ---------- админ-доступ ----------

def admin_token():
    return hmac.new(ADMIN_PASSWORD.encode(), b"turnir-admin", hashlib.sha256).hexdigest()


def require_admin(request: Request):
    if not ADMIN_PASSWORD:
        raise HTTPException(503, "Не задан ADMIN_PASSWORD на сервере")
    tok = request.cookies.get("adm", "")
    if not hmac.compare_digest(tok, admin_token()):
        raise HTTPException(401, "Нужен вход в админку")


# ---------- Telegram-бот ----------

STATUS_TG = {
    "pending": "⏳ На проверке",
    "confirmed": "✅ Подтверждена",
    "rejected": "❌ Фейк / отклонена",
}


def tg_call(method, fields, file=None):
    """Запрос к Telegram API. file = (поле, имя файла, байты, тип). Ошибки не роняют сайт."""
    if not TG_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    try:
        if file:
            boundary = uuid.uuid4().hex
            body = io.BytesIO()
            for k, v in fields.items():
                body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'.encode())
                body.write(str(v).encode() + b"\r\n")
            name, fname, data, ctype = file
            body.write(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{fname}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n".encode()
            )
            body.write(data + f"\r\n--{boundary}--\r\n".encode())
            req = urllib.request.Request(url, data=body.getvalue(),
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            req = urllib.request.Request(url, data=json.dumps(fields).encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        print("Telegram error:", method, e)
        return None


def wa_send(text):
    """Уведомление в WhatsApp через CallMeBot (только на свой номер). Ошибки не роняют сайт."""
    if not (WA_PHONE and WA_APIKEY):
        return
    q = urllib.parse.urlencode({"phone": WA_PHONE, "text": text[:1500], "apikey": WA_APIKEY})
    try:
        with urllib.request.urlopen("https://api.callmebot.com/whatsapp.php?" + q, timeout=25) as r:
            r.read()
    except Exception as e:  # noqa: BLE001
        print("WhatsApp error:", e)


def wa_notify_new(code):
    with db() as c:
        r = c.execute("SELECT * FROM teams WHERE code=?", (code,)).fetchone()
        s = get_settings(c)
        taken = c.execute("SELECT COUNT(*) FROM teams WHERE status IN ('pending','confirmed')").fetchone()[0]
    if not r:
        return
    players = "\n".join(f"{i}. {p['nick']}" for i, p in enumerate(json.loads(r["players"]), 1))
    link = f"\nПроверить: {PUBLIC_URL}/admin" if PUBLIC_URL else ""
    wa_send(
        f"🆕 Новая заявка на турнир\n"
        f"Команда: {r['team_name']}\nКонтакт: {r['contact']}\n{players}\n"
        f"Код заявки: {r['code']}\nСумма: {s.get('price', '')} тг. Чек капитан пришлёт в WhatsApp.\n"
        f"Занято слотов: {taken} из {int_setting(s, 'slots')}{link}"
    )


def notify_new(code):
    tg_notify_new(code)
    wa_notify_new(code)


def tg_caption(r, s):
    players = json.loads(r["players"])
    lines = [
        f"🆕 <b>Заявка {html.escape(r['code'])}</b>" + (f" · слот №{r['slot_no']}" if r["slot_no"] else ""),
        f"Команда: <b>{html.escape(r['team_name'])}</b>",
        f"Контакт: {html.escape(r['contact'])}",
        "Игроки:",
    ]
    for i, p in enumerate(players, 1):
        gid = f" (ID {html.escape(p['game_id'])})" if p.get("game_id") else ""
        lines.append(f"{i}. {html.escape(p['nick'])}{gid}")
    lines.append(f"Сумма: {html.escape(s.get('price', ''))} ₸ на Kaspi")
    lines.append("")
    lines.append(f"Статус: <b>{STATUS_TG.get(r['status'], r['status'])}</b>")
    if r["note"]:
        lines.append(f"Комментарий: {html.escape(r['note'])}")
    return "\n".join(lines)[:1024]


def tg_keyboard(r):
    tid = r["id"]
    if r["status"] == "pending":
        rows = [[{"text": "✅ Подтвердить", "callback_data": f"ok:{tid}"},
                 {"text": "❌ Фейк", "callback_data": f"fake:{tid}"}]]
    else:
        rows = [[{"text": "↩️ Вернуть на проверку", "callback_data": f"back:{tid}"}]]
    return {"inline_keyboard": rows}


def tg_notify_new(code):
    """Отправить новую заявку с чеком в Telegram."""
    if not (TG_TOKEN and TG_CHAT_ID):
        return
    with db() as c:
        r = c.execute("SELECT * FROM teams WHERE code=?", (code,)).fetchone()
        s = get_settings(c)
    if not r:
        return
    fields = {
        "chat_id": TG_CHAT_ID,
        "caption": tg_caption(r, s),
        "parse_mode": "HTML",
        "reply_markup": json.dumps(tg_keyboard(r)),
    }
    path = CHECKS_DIR / (r["check_file"] or "")
    res = None
    if r["check_file"] and path.exists():
        data = path.read_bytes()
        ext = path.suffix.lower()
        if ext in (".jpg", ".png", ".webp"):
            ctype = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}[ext]
            res = tg_call("sendPhoto", fields, ("photo", path.name, data, ctype))
        if not (res and res.get("ok")):
            res = tg_call("sendDocument", fields, ("document", path.name, data, "application/octet-stream"))
    if not (res and res.get("ok")):
        fields.pop("caption")
        note = ("📲 Чек капитан отправит тебе в WhatsApp (сверь по коду заявки)" if not r["check_file"]
                else "(чек не удалось приложить, смотрите в админке)")
        res = tg_call("sendMessage", {**fields, "text": tg_caption(r, s) + "\n\n" + note,
                                       "reply_markup": tg_keyboard(r)})
    if res and res.get("ok"):
        with db() as c:
            c.execute("UPDATE teams SET tg_msg_id=? WHERE id=?", (res["result"]["message_id"], r["id"]))


def tg_refresh(tid):
    """Обновить сообщение в Telegram после смены статуса (в т.ч. из админки)."""
    if not (TG_TOKEN and TG_CHAT_ID):
        return
    with db() as c:
        r = c.execute("SELECT * FROM teams WHERE id=?", (tid,)).fetchone()
        s = get_settings(c)
    if not r or not r["tg_msg_id"]:
        return
    base = {"chat_id": TG_CHAT_ID, "message_id": r["tg_msg_id"], "parse_mode": "HTML",
            "reply_markup": tg_keyboard(r)}
    res = tg_call("editMessageCaption", {**base, "caption": tg_caption(r, s)})
    if not (res and res.get("ok")):
        tg_call("editMessageText", {**base, "text": tg_caption(r, s)})


def tg_setup_webhook():
    if not TG_TOKEN:
        return
    if not PUBLIC_URL:
        print("Telegram: не задан PUBLIC_URL, вебхук не установлен")
        return
    res = tg_call("setWebhook", {
        "url": PUBLIC_URL + "/tg/webhook",
        "secret_token": TG_SECRET,
        "allowed_updates": ["message", "callback_query"],
    })
    print("Telegram setWebhook:", res)


@app.on_event("startup")
def on_startup():
    threading.Thread(target=tg_setup_webhook, daemon=True).start()


def change_status(tid, status, note=None):
    """Сменить статус заявки. Проверяет лимит слотов. Ошибка = HTTPException."""
    if status not in ("pending", "confirmed", "rejected"):
        raise HTTPException(400, "Неверный статус")
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT status, note FROM teams WHERE id=?", (tid,)).fetchone()
        if not r:
            raise HTTPException(404, "Нет такой заявки")
        if status in ACTIVE and r["status"] not in ACTIVE:
            slots = int_setting(get_settings(conn), "slots")
            taken = conn.execute(
                "SELECT COUNT(*) FROM teams WHERE status IN ('pending','confirmed')"
            ).fetchone()[0]
            if taken >= slots:
                raise HTTPException(409, "Свободных слотов нет. Сначала освободите слот или увеличьте их число")
        new_note = r["note"] if note is None else str(note)[:200]
        conn.execute("UPDATE teams SET status=?, note=? WHERE id=?", (status, new_note, tid))
        if status == "confirmed" and r["status"] != "confirmed":
            conn.execute("UPDATE teams SET slot_no=? WHERE id=?", (free_slot_no(conn), tid))
        elif status != "confirmed":
            conn.execute("UPDATE teams SET slot_no=NULL WHERE id=?", (tid,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def handle_tg_update(upd):
    msg = upd.get("message")
    if msg:
        chat = str(msg.get("chat", {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        if chat != TG_CHAT_ID:
            tg_call("sendMessage", {
                "chat_id": chat, "parse_mode": "HTML",
                "text": f"Ваш chat id: <code>{html.escape(chat)}</code>\n\n"
                        "Если вы организатор, впишите это число в переменную "
                        "<b>TELEGRAM_CHAT_ID</b> на Railway. После перезапуска заявки будут приходить сюда.",
            })
        elif text.startswith("/stat") or text.startswith("/start"):
            with db() as c:
                s = get_settings(c)
                cnt = {k: c.execute("SELECT COUNT(*) FROM teams WHERE status=?", (k,)).fetchone()[0]
                       for k in ("pending", "confirmed", "rejected")}
            slots = int_setting(s, "slots")
            free = max(0, slots - cnt["pending"] - cnt["confirmed"])
            tg_call("sendMessage", {
                "chat_id": chat, "parse_mode": "HTML",
                "text": f"🏆 <b>{html.escape(s.get('title', 'Турнир'))}</b>\n"
                        f"Свободно: {free} / {slots}\n"
                        f"⏳ На проверке: {cnt['pending']}\n✅ Подтверждено: {cnt['confirmed']}\n"
                        f"❌ Отклонено: {cnt['rejected']}\n"
                        f"Собрано: {cnt['confirmed'] * int_setting(s, 'price')} ₸\n\n"
                        "Новые заявки с чеками будут приходить сюда. /stat — эта сводка.",
            })
        return

    cq = upd.get("callback_query")
    if not cq:
        return
    chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
    if chat != TG_CHAT_ID:
        tg_call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Нет доступа"})
        return
    try:
        action, tid = cq.get("data", "").split(":")
        tid = int(tid)
    except ValueError:
        return
    target = {"ok": ("confirmed", ""), "fake": ("rejected", "Чек не прошёл проверку"),
              "back": ("pending", "")}.get(action)
    if not target:
        return
    try:
        change_status(tid, target[0], target[1])
    except HTTPException as e:
        tg_call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": str(e.detail)[:190], "show_alert": True})
        return
    tg_call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": STATUS_TG[target[0]]})
    tg_refresh(tid)


@app.post("/tg/webhook")
async def tg_webhook(request: Request):
    if not TG_TOKEN or not hmac.compare_digest(
        request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), TG_SECRET
    ):
        raise HTTPException(403, "forbidden")
    upd = await request.json()
    await run_in_threadpool(handle_tg_update, upd)
    return {"ok": True}


# ---------- страницы ----------

def page_file(name):
    """Страница из корня репозитория, а если её там нет, из папки static."""
    for folder in (BASE_DIR, STATIC_DIR):
        if (folder / name).exists():
            return FileResponse(folder / name, headers={"Cache-Control": "no-cache"})
    raise HTTPException(404, f"Нет файла {name}")


@app.get("/")
def page_index():
    return page_file("index.html")


@app.get("/admin")
def page_admin():
    return page_file("admin.html")


PUBLIC_FILES = {"bg.jpg", "host.jpg", "favicon.ico", "icon-180.png", "icon-512.png", "manifest.json"}


@app.get("/{name}", include_in_schema=False)
def public_file(name: str):
    """Картинки и иконки сайта из корня репозитория."""
    if name not in PUBLIC_FILES:
        raise HTTPException(404, "Not Found")
    for folder in (BASE_DIR, STATIC_DIR):
        if (folder / name).exists():
            return FileResponse(folder / name, headers={"Cache-Control": "public, max-age=86400"})
    raise HTTPException(404, "Not Found")


# ---------- публичное API ----------

@app.get("/api/info")
def api_info():
    with db() as c:
        s = get_settings(c)
        rows = c.execute(
            "SELECT * FROM teams WHERE status='confirmed' ORDER BY slot_no, created_at"
        ).fetchall()
        taken = c.execute("SELECT COUNT(*) FROM teams WHERE status IN ('pending','confirmed')").fetchone()[0]
    slots = int_setting(s, "slots")
    # публично: только подтверждённые команды, без статусов и контактов
    return {
        "settings": {k: s.get(k, "") for k in DEFAULT_SETTINGS},
        "slots": slots,
        "free": max(0, slots - taken),
        "teams": [{"slot": r["slot_no"], "team_name": r["team_name"],
                   "players": [p["nick"] for p in json.loads(r["players"])]} for r in rows],
    }


@app.post("/api/register")
async def api_register(
    background_tasks: BackgroundTasks,
    team_name: str = Form(...),
    contact: str = Form(...),
    players: str = Form(...),
    check: UploadFile | None = File(None),
):
    team_name = " ".join(team_name.split())[:40]
    contact = " ".join(contact.split())[:80]
    if len(team_name) < 2:
        raise HTTPException(400, "Укажите название команды")
    if len(contact) < 5:
        raise HTTPException(400, "Укажите контакт капитана (WhatsApp или Telegram)")

    try:
        plist = json.loads(players)
        assert isinstance(plist, list)
    except Exception:
        raise HTTPException(400, "Неверный список игроков")

    clean = []
    for p in plist:
        nick = " ".join(str((p or {}).get("nick", "")).split())[:40]
        gid = " ".join(str((p or {}).get("game_id", "")).split())[:40]
        clean.append({"nick": nick, "game_id": gid})

    # чек
    data = None
    if check is not None and (check.filename or ""):
        ctype = (check.content_type or "").lower()
        fname_in = (check.filename or "").lower()
        if ctype not in ALLOWED_EXT and not fname_in.endswith(".pdf"):
            raise HTTPException(400, "Чек нужен только в формате PDF (из Kaspi: «Поделиться» → «PDF»)")
        ext = ".pdf"
        data = await check.read(MAX_CHECK_BYTES + 1)
        if len(data) > MAX_CHECK_BYTES:
            raise HTTPException(400, "Файл чека больше 8 МБ")
        if not data.startswith(b"%PDF"):
            raise HTTPException(400, "Это не PDF-файл. Загрузите чек в формате PDF из Kaspi")

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        s = get_settings(conn)
        if s.get("open") != "1":
            raise HTTPException(400, "Регистрация закрыта")
        size = int_setting(s, "team_size")
        slots = int_setting(s, "slots")

        if len(clean) != size or any(len(p["nick"]) < 2 for p in clean):
            raise HTTPException(400, f"Нужно указать ник или имя всех {size} игроков")
        nicks = [norm(p["nick"]) for p in clean]
        if len(set(nicks)) != len(nicks):
            raise HTTPException(400, "В команде повторяется один и тот же ник")

        taken = conn.execute(
            "SELECT COUNT(*) FROM teams WHERE status IN ('pending','confirmed')"
        ).fetchone()[0]
        if taken >= slots:
            raise HTTPException(409, "Все слоты уже заняты")

        existing = conn.execute(
            "SELECT team_name, players FROM teams WHERE status IN ('pending','confirmed')"
        ).fetchall()
        for r in existing:
            if norm(r["team_name"]) == norm(team_name):
                raise HTTPException(409, "Команда с таким названием уже зарегистрирована")
            used = {norm(p["nick"]) for p in json.loads(r["players"])}
            dup = [p["nick"] for p in clean if norm(p["nick"]) in used]
            if dup:
                raise HTTPException(409, f"Игрок «{dup[0]}» уже записан в другую команду")

        code = secrets.token_hex(4).upper()
        fname = None
        if data:
            fname = code + ".pdf"
            (CHECKS_DIR / fname).write_bytes(data)
        conn.execute(
            "INSERT INTO teams(code, team_name, contact, players, check_file, status, created_at)"
            " VALUES(?,?,?,?,?, 'pending', ?)",
            (code, team_name, contact, json.dumps(clean, ensure_ascii=False), fname, int(time.time())),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    background_tasks.add_task(notify_new, code)
    return {"code": code}


@app.get("/api/team/{code}")
def api_team(code: str):
    with db() as c:
        r = c.execute("SELECT * FROM teams WHERE code=?", (code.strip().upper(),)).fetchone()
    if not r:
        raise HTTPException(404, "Заявка не найдена")
    d = team_row(r)
    d["code"] = r["code"]
    d["note"] = r["note"] or ""
    return d


# ---------- поддержка ----------

_support_hits = {}


def tg_notify_support(sid):
    if not (TG_TOKEN and TG_CHAT_ID):
        return
    with db() as c:
        r = c.execute("SELECT * FROM support WHERE id=?", (sid,)).fetchone()
    if not r:
        return
    code = f"\nКод заявки: {html.escape(r['team_code'])}" if r["team_code"] else ""
    tg_call("sendMessage", {
        "chat_id": TG_CHAT_ID, "parse_mode": "HTML",
        "text": f"🆘 <b>Поддержка #{r['id']}</b>\n"
                f"От: {html.escape(r['name'])}\nКонтакт: {html.escape(r['contact'])}{code}\n\n"
                f"{html.escape(r['message'])}"[:4000],
    })


@app.post("/api/support")
async def api_support(request: Request, background_tasks: BackgroundTasks):
    body = await request.json()
    name = " ".join(str(body.get("name", "")).split())[:60]
    contact = " ".join(str(body.get("contact", "")).split())[:80]
    message = str(body.get("message", "")).strip()[:1500]
    team_code = str(body.get("team_code", "")).strip().upper()[:12]
    if len(name) < 2:
        raise HTTPException(400, "Укажите имя или ник")
    if len(contact) < 5:
        raise HTTPException(400, "Укажите WhatsApp или Telegram, чтобы мы могли ответить")
    if len(message) < 5:
        raise HTTPException(400, "Напишите сообщение")
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "").split(",")[0].strip()
    now = time.time()
    hits = [t for t in _support_hits.get(ip, []) if now - t < 600]
    if len(hits) >= 5:
        raise HTTPException(429, "Слишком много сообщений. Попробуйте через 10 минут")
    _support_hits[ip] = hits + [now]
    with db() as c:
        cur = c.execute(
            "INSERT INTO support(name, contact, message, team_code, created_at) VALUES(?,?,?,?,?)",
            (name, contact, message, team_code, int(now)),
        )
        sid = cur.lastrowid
    background_tasks.add_task(tg_notify_support, sid)
    return {"ok": True, "id": sid}


@app.get("/api/admin/support")
def admin_support(request: Request):
    require_admin(request)
    with db() as c:
        rows = c.execute("SELECT * FROM support ORDER BY status='closed', created_at DESC").fetchall()
    return {"items": [dict(r) for r in rows]}


@app.post("/api/admin/support/{sid}/status")
async def admin_support_status(sid: int, request: Request):
    require_admin(request)
    body = await request.json()
    st = body.get("status")
    if st not in ("open", "closed"):
        raise HTTPException(400, "Неверный статус")
    with db() as c:
        c.execute("UPDATE support SET status=? WHERE id=?", (st, sid))
    return {"ok": True}


@app.delete("/api/admin/support/{sid}")
def admin_support_delete(sid: int, request: Request):
    require_admin(request)
    with db() as c:
        c.execute("DELETE FROM support WHERE id=?", (sid,))
    return {"ok": True}


# ---------- админ API ----------

@app.post("/api/admin/login")
async def admin_login(request: Request):
    if not ADMIN_PASSWORD:
        raise HTTPException(503, "Не задан ADMIN_PASSWORD на сервере")
    body = await request.json()
    if not hmac.compare_digest(str(body.get("password", "")), ADMIN_PASSWORD):
        time.sleep(1)
        raise HTTPException(401, "Неверный пароль")
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        "adm", admin_token(), httponly=True, samesite="lax",
        secure=request.url.scheme == "https", max_age=60 * 60 * 24 * 30,
    )
    return resp


@app.post("/api/admin/logout")
def admin_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("adm")
    return resp


@app.get("/api/admin/teams")
def admin_teams(request: Request):
    require_admin(request)
    with db() as c:
        rows = c.execute("SELECT * FROM teams ORDER BY created_at DESC").fetchall()
        s = get_settings(c)
    return {
        "teams": [team_row(r, admin=True) for r in rows],
        "slots": int_setting(s, "slots"),
        "tg": "ok" if (TG_TOKEN and TG_CHAT_ID) else ("no_chat" if TG_TOKEN else "off"),
        "storage": storage_status(),
    }


@app.post("/api/admin/teams/{tid}/status")
async def admin_set_status(tid: int, request: Request, background_tasks: BackgroundTasks):
    require_admin(request)
    body = await request.json()
    change_status(tid, body.get("status"), str(body.get("note", ""))[:200])
    background_tasks.add_task(tg_refresh, tid)
    return {"ok": True}


def storage_status():
    """ok — данные на постоянном диске (Volume); иначе пропадут при обновлении сайта."""
    if not os.environ.get("DATA_DIR"):
        return "no_env"
    try:
        if os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID"):
            if not os.path.ismount(DATA_DIR):
                return "no_volume"
    except OSError:
        pass
    return "ok"


@app.post("/api/admin/teams")
async def admin_add_team(request: Request):
    """Добавить команду вручную (например, восстановить после потери данных)."""
    require_admin(request)
    body = await request.json()
    team_name = " ".join(str(body.get("team_name", "")).split())[:40]
    contact = " ".join(str(body.get("contact", "")).split())[:80] or "—"
    plist = body.get("players")
    status = body.get("status", "confirmed")
    if status not in ("pending", "confirmed"):
        status = "confirmed"
    if len(team_name) < 2 or not isinstance(plist, list):
        raise HTTPException(400, "Укажите название команды и игроков")
    clean = []
    for p in plist:
        nick = " ".join(str((p or {}).get("nick", "")).split())[:40]
        if nick:
            clean.append({"nick": nick, "game_id": " ".join(str((p or {}).get("game_id", "")).split())[:40]})
    if not clean:
        raise HTTPException(400, "Укажите хотя бы одного игрока")
    want_slot = body.get("slot")
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        s = get_settings(conn)
        slots = int_setting(s, "slots")
        taken = conn.execute("SELECT COUNT(*) FROM teams WHERE status IN ('pending','confirmed')").fetchone()[0]
        if taken >= slots:
            raise HTTPException(409, "Свободных слотов нет")
        for r in conn.execute("SELECT team_name FROM teams WHERE status IN ('pending','confirmed')"):
            if norm(r["team_name"]) == norm(team_name):
                raise HTTPException(409, "Команда с таким названием уже есть")
        slot_no = None
        if status == "confirmed":
            used = {r[0] for r in conn.execute(
                "SELECT slot_no FROM teams WHERE status='confirmed' AND slot_no IS NOT NULL")}
            try:
                want = int(want_slot) if want_slot not in (None, "") else None
            except (TypeError, ValueError):
                want = None
            if want is not None:
                if not 1 <= want <= slots:
                    raise HTTPException(400, f"Номер слота должен быть от 1 до {slots}")
                if want in used:
                    raise HTTPException(409, f"Слот №{want} уже занят")
                slot_no = want
            else:
                slot_no = free_slot_no(conn)
        code = secrets.token_hex(4).upper()
        conn.execute(
            "INSERT INTO teams(code, team_name, contact, players, status, note, created_at, slot_no)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (code, team_name, contact, json.dumps(clean, ensure_ascii=False), status,
             "добавлена вручную", int(time.time()), slot_no),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return {"ok": True, "code": code, "slot": slot_no}


@app.put("/api/admin/teams/{tid}")
async def admin_edit_team(tid: int, request: Request):
    require_admin(request)
    body = await request.json()
    team_name = " ".join(str(body.get("team_name", "")).split())[:40]
    contact = " ".join(str(body.get("contact", "")).split())[:80]
    plist = body.get("players")
    if len(team_name) < 2 or not isinstance(plist, list):
        raise HTTPException(400, "Проверьте данные")
    clean = [
        {
            "nick": " ".join(str((p or {}).get("nick", "")).split())[:40],
            "game_id": " ".join(str((p or {}).get("game_id", "")).split())[:40],
        }
        for p in plist
    ]
    new_slot = body.get("slot")
    with db() as c:
        r = c.execute("SELECT status, slot_no FROM teams WHERE id=?", (tid,)).fetchone()
        if not r:
            raise HTTPException(404, "Нет такой заявки")
        if new_slot not in (None, "") and r["status"] == "confirmed":
            try:
                ns = int(new_slot)
            except (TypeError, ValueError):
                raise HTTPException(400, "Номер слота должен быть числом")
            total = int_setting(get_settings(c), "slots")
            if not 1 <= ns <= total:
                raise HTTPException(400, f"Номер слота должен быть от 1 до {total}")
            if ns != r["slot_no"]:
                other = c.execute("SELECT id FROM teams WHERE status='confirmed' AND slot_no=? AND id!=?",
                                  (ns, tid)).fetchone()
                if other:  # меняем команды местами
                    c.execute("UPDATE teams SET slot_no=? WHERE id=?", (r["slot_no"], other["id"]))
                c.execute("UPDATE teams SET slot_no=? WHERE id=?", (ns, tid))
        c.execute(
            "UPDATE teams SET team_name=?, contact=?, players=? WHERE id=?",
            (team_name, contact, json.dumps(clean, ensure_ascii=False), tid),
        )
    return {"ok": True}


@app.delete("/api/admin/teams/{tid}")
def admin_delete_team(tid: int, request: Request):
    require_admin(request)
    with db() as c:
        r = c.execute("SELECT check_file FROM teams WHERE id=?", (tid,)).fetchone()
        if not r:
            raise HTTPException(404, "Нет такой заявки")
        c.execute("DELETE FROM teams WHERE id=?", (tid,))
    if r["check_file"]:
        try:
            (CHECKS_DIR / r["check_file"]).unlink()
        except FileNotFoundError:
            pass
    return {"ok": True}


@app.get("/api/admin/check/{tid}")
def admin_check(tid: int, request: Request):
    require_admin(request)
    with db() as c:
        r = c.execute("SELECT check_file FROM teams WHERE id=?", (tid,)).fetchone()
    if not r or not r["check_file"]:
        raise HTTPException(404, "Чек не найден")
    path = CHECKS_DIR / r["check_file"]
    if not path.exists():
        raise HTTPException(404, "Файл чека потерян (проверьте Volume на хостинге)")
    return FileResponse(path)


@app.get("/api/admin/settings")
def admin_get_settings(request: Request):
    require_admin(request)
    with db() as c:
        return get_settings(c)


@app.put("/api/admin/settings")
async def admin_put_settings(request: Request):
    require_admin(request)
    body = await request.json()
    names = {"price": "Цена слота", "slots": "Количество слотов", "team_size": "Игроков в команде"}
    updates = {}
    for k in DEFAULT_SETTINGS:
        if k in body:
            v = str(body[k]).strip()[:3000]
            if k in names and (not v.isdigit() or int(v) < 1):
                raise HTTPException(400, f"«{names[k]}» должно быть числом больше 0")
            updates[k] = v
    with db() as c:
        for k, v in updates.items():
            c.execute("UPDATE settings SET value=? WHERE key=?", (v, k))
    return {"ok": True}


@app.get("/api/admin/export.csv")
def admin_export(request: Request):
    require_admin(request)
    with db() as c:
        rows = c.execute("SELECT * FROM teams ORDER BY slot_no IS NULL, slot_no, created_at").fetchall()
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Слот", "Код", "Команда", "Контакт", "Статус", "Игроки", "Дата"])
    labels = {"pending": "На проверке", "confirmed": "Подтверждена", "rejected": "Отклонена"}
    for i, r in enumerate(rows, 1):
        pl = ", ".join(
            p["nick"] + (f" ({p['game_id']})" if p.get("game_id") else "")
            for p in json.loads(r["players"])
        )
        w.writerow([
            r["slot_no"] or "—", r["code"], r["team_name"], r["contact"], labels.get(r["status"], r["status"]),
            pl, time.strftime("%d.%m.%Y %H:%M", time.gmtime(r["created_at"] + TZ_OFFSET)),
        ])
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=komandy.csv"},
    )
