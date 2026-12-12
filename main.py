"""
Турнир: регистрация команд с оплатой через Kaspi (ручное подтверждение).

Запуск локально:
    pip install -r requirements.txt
    ADMIN_PASSWORD=секрет uvicorn main:app --reload

Переменные окружения:
    ADMIN_PASSWORD  пароль для /admin (обязательно)
    DATA_DIR        папка для базы и чеков (на Railway: путь к Volume, например /data)
"""
import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
CHECKS_DIR = DATA_DIR / "checks"
DB_PATH = DATA_DIR / "turnir.db"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

MAX_CHECK_BYTES = 8 * 1024 * 1024
ALLOWED_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "application/pdf": ".pdf",
}
ACTIVE = ("pending", "confirmed")
TZ_OFFSET = 5 * 3600  # время Казахстана (UTC+5) в выгрузке

DEFAULT_SETTINGS = {
    "title": "Турнир",
    "game": "",
    "date": "",
    "prize": "",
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


def init_db():
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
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


# ---------- страницы ----------

@app.get("/")
def page_index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/admin")
def page_admin():
    return FileResponse(STATIC_DIR / "admin.html")


# ---------- публичное API ----------

@app.get("/api/info")
def api_info():
    with db() as c:
        s = get_settings(c)
        rows = c.execute(
            "SELECT * FROM teams WHERE status='confirmed' ORDER BY created_at"
        ).fetchall()
        pending = c.execute("SELECT COUNT(*) FROM teams WHERE status='pending'").fetchone()[0]
    slots = int_setting(s, "slots")
    taken = len(rows) + pending
    return {
        "settings": {k: s.get(k, "") for k in DEFAULT_SETTINGS},
        "slots": slots,
        "confirmed": len(rows),
        "pending": pending,
        "free": max(0, slots - taken),
        "teams": [team_row(r) for r in rows],
    }


@app.post("/api/register")
async def api_register(
    team_name: str = Form(...),
    contact: str = Form(...),
    players: str = Form(...),
    check: UploadFile = File(...),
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
    ctype = (check.content_type or "").lower()
    ext = ALLOWED_EXT.get(ctype)
    if not ext:
        raise HTTPException(400, "Чек должен быть фото (JPG, PNG, WEBP, HEIC) или PDF")
    data = await check.read(MAX_CHECK_BYTES + 1)
    if len(data) > MAX_CHECK_BYTES:
        raise HTTPException(400, "Файл чека больше 8 МБ")
    if len(data) < 200:
        raise HTTPException(400, "Файл чека пустой")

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
        fname = code + ext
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
    return {"teams": [team_row(r, admin=True) for r in rows], "slots": int_setting(s, "slots")}


@app.post("/api/admin/teams/{tid}/status")
async def admin_set_status(tid: int, request: Request):
    require_admin(request)
    body = await request.json()
    status = body.get("status")
    if status not in ("pending", "confirmed", "rejected"):
        raise HTTPException(400, "Неверный статус")
    note = str(body.get("note", ""))[:200]
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT status FROM teams WHERE id=?", (tid,)).fetchone()
        if not r:
            raise HTTPException(404, "Нет такой заявки")
        if status in ACTIVE and r["status"] not in ACTIVE:
            slots = int_setting(get_settings(conn), "slots")
            taken = conn.execute(
                "SELECT COUNT(*) FROM teams WHERE status IN ('pending','confirmed')"
            ).fetchone()[0]
            if taken >= slots:
                raise HTTPException(409, "Свободных слотов нет. Сначала освободите слот или увеличьте их число")
        conn.execute("UPDATE teams SET status=?, note=? WHERE id=?", (status, note, tid))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return {"ok": True}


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
    with db() as c:
        cur = c.execute(
            "UPDATE teams SET team_name=?, contact=?, players=? WHERE id=?",
            (team_name, contact, json.dumps(clean, ensure_ascii=False), tid),
        )
    if cur.rowcount == 0:
        raise HTTPException(404, "Нет такой заявки")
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
        rows = c.execute("SELECT * FROM teams ORDER BY created_at").fetchall()
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf, delimiter=";")
    w.writerow(["№", "Код", "Команда", "Контакт", "Статус", "Игроки", "Дата"])
    labels = {"pending": "На проверке", "confirmed": "Подтверждена", "rejected": "Отклонена"}
    for i, r in enumerate(rows, 1):
        pl = ", ".join(
            p["nick"] + (f" ({p['game_id']})" if p.get("game_id") else "")
            for p in json.loads(r["players"])
        )
        w.writerow([
            i, r["code"], r["team_name"], r["contact"], labels.get(r["status"], r["status"]),
            pl, time.strftime("%d.%m.%Y %H:%M", time.gmtime(r["created_at"] + TZ_OFFSET)),
        ])
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=komandy.csv"},
    )
