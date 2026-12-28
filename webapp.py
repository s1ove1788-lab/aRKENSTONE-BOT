"""Приложение для сотрудников (телефон, браузер, APK) + навык Алисы на одном веб-сервере.

Как входят в приложение:
  1. Человек открывает приложение. Телефон сам создаёт секретный ключ и хранит его у себя.
  2. Из ключа сервер считает короткий КОД вида «K7QM-2XPA» и показывает его на экране.
  3. Человек присылает код менеджеру. Менеджер добавляет его во вкладке «Менеджер» приложения
     или командой в MAX: /app K7QM-2XPA курьер Иван
  4. Всё: телефон пускает в нужную роль. Уволился — менеджер удаляет код, и доступ пропадает.
Сам ключ никуда не пересылается: по коду войти нельзя, код только «узнаёт» телефон.
Список телефонов хранится на листе «Приложение» в той же Google Таблице.
"""
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import config
import logic
import sheets

log = logging.getLogger("orders-bot")

APP_TAB = "Приложение"
APP_HEADERS = ["Код", "Имя", "Роль", "Добавлен", "Кто добавил"]
# Роли приложения: те же, что в MAX, плюс директора (их в MAX нет, поэтому список свой)
ROLE_LABELS = {**config.ROLE_LABELS, "techdir": "Тех. директор", "gendir": "Ген. директор", "admin": "Администратор"}
ROLE_WORDS = {"администратор": "admin", "админ": "admin","техдиректор": "techdir", "тех.директор": "techdir", "технический": "techdir",
              "гендиректор": "gendir", "ген.директор": "gendir", "генеральный": "gendir", "директор": "gendir",
              "менеджер": "manager", "курьер": "courier", "производство": "prod", "цех": "prod",
              "кладовщик": "keeper", "склад": "keeper"}
HERE = Path(__file__).resolve().parent
STATIC = {  # что отдаём браузеру как есть
    "/": ("app.html", "text/html; charset=utf-8"),
    "/app": ("app.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("app/manifest.webmanifest", "application/manifest+json"),
    "/icon-192.png": ("app/icon-192.png", "image/png"),
    "/icon-512.png": ("app/icon-512.png", "image/png"),
}

# Нужен, чтобы телефон предлагал «Установить приложение». Хранится здесь, а не файлом .js:
# увидев .js в проекте, Bothost решает, что бот на Node.js, и запускает не то.
SW_JS = """// Работа без интернета: страница приложения запоминается на телефоне. Есть связь — берём свежую с сервера,
// нет связи (или сервер молчит дольше 4 сек) — открываем запомненную. Запросы данных (/api/...) сюда не попадают.
const CACHE = "ark-shell-1", PAGE = "/app";
self.addEventListener("install", e => {
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then(c => c.addAll([PAGE, "/icon-192.png", "/manifest.webmanifest"])).catch(() => {}));
});
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", e => {
  const r = e.request, u = new URL(r.url);
  if (r.method !== "GET" || u.origin !== location.origin) return;
  if (/^\\/(icon-\\d+\\.png|manifest\\.webmanifest)$/.test(u.pathname)) {
    e.respondWith(caches.match(u.pathname).then(hit => hit || fetch(r).then(res => {
      if (res.ok) { const copy = res.clone(); caches.open(CACHE).then(c => c.put(u.pathname, copy)); }
      return res;
    })));
    return;
  }
  if (!(r.mode === "navigate" && (u.pathname === "/" || u.pathname === "/app"))) return;
  e.respondWith((async () => {
    const cache = await caches.open(CACHE), saved = await cache.match(PAGE);
    const fresh = fetch(r).then(res => { if (res.ok) cache.put(PAGE, res.clone()); return res; });
    if (!saved) return fresh;
    fresh.catch(() => {});
    const late = new Promise(ok => setTimeout(() => ok(null), 4000));
    try { const res = await Promise.race([fresh, late]); return res && res.ok ? res : saved; } catch (err) { return saved; }
  })());
});
""".encode()

_deps: dict = {}  # функции бота: deliver, move, notify, shipped, stock, frames, inv_apply, inv_create, returns, pdf
# Кто видит «Расчёт доставок» в приложении: коды телефонов через запятую в переменной PAY_CODES на Bothost.
# Пусто — не видит никто. Переменную меняет только владелец хостинга, из приложения её не изменить.
def pay_codes() -> set:
    import os
    return {c for c in (norm_code(x) for x in os.getenv("PAY_CODES", "").split(",")) if c}


# Администратор видит всё и один может менять роли сотрудников. Первого администратора задаёт владелец хостинга:
# переменная ADMIN_CODES на Bothost (коды телефонов через запятую). Дальше администратор может назначать
# других администраторов в приложении. Менеджер и команда /app в MAX администратора назначить не могут.
def admin_codes() -> set:
    import os
    return {c for c in (norm_code(x) for x in os.getenv("ADMIN_CODES", "").split(",")) if c}


# Роль «Администратор» из одной лишь Google Таблицы прав не даёт: лист «Приложение» может поправить любой,
# у кого есть доступ к таблице, и так он выдал бы себе полные права (табель, деньги, смена ролей).
# Администратор — это код из ADMIN_CODES на Bothost или тот, кого администратор назначил в самом приложении:
# такие назначения сервер помнит у себя (в базе рядом с личными сообщениями), а не в таблице.
_admins = {"loaded": False, "codes": set()}


def admin_grants() -> set:
    """Коды, которым администратор выдал роль администратора в приложении."""
    if not _admins["loaded"]:
        try:
            with _dm_lock:
                db = _dm_db()
                base = db.execute("SELECT 1 FROM meta WHERE k='admins_base'").fetchone()
                codes = {r[0] for r in db.execute("SELECT code FROM app_admins").fetchall()}
            if not base:  # первый запуск после обновления: тех, кто уже администратор по таблице, запоминаем один раз
                now = {c for c, d in devices().items() if d["role"] == "admin"}
                with _dm_lock:
                    db = _dm_db()
                    db.executemany("INSERT OR IGNORE INTO app_admins VALUES(?,?,?)", [(c, "перенос", _stamp()) for c in now])
                    db.execute("INSERT OR REPLACE INTO meta VALUES('admins_base', ?)", (_stamp(),))
                    db.commit()
                codes |= now
                if now:
                    log.info("Администраторы: запомнил назначенных ранее — %s", ", ".join(sorted(now)))
            _admins.update(loaded=True, codes=codes)
        except Exception:
            log.exception("Администраторы: не смог прочитать список назначенных")
            return set()
    return _admins["codes"]


def admin_grant(code: str, on: bool, who: str = "") -> None:
    grants = admin_grants()
    if (code in grants) == on:
        return
    with _dm_lock:
        db = _dm_db()
        if on:
            db.execute("INSERT OR IGNORE INTO app_admins VALUES(?,?,?)", (code, who, _stamp()))
        else:
            db.execute("DELETE FROM app_admins WHERE code=?", (code,))
        db.commit()
    (grants.add if on else grants.discard)(code)


def role_of(code: str, dev: dict) -> str:
    if code in admin_codes():
        return "admin"
    if dev["role"] == "admin" and code not in admin_grants():
        return "manager"  # «Администратор» вписан в таблицу руками, сервер такого назначения не делал — работает как менеджер
    return dev["role"]


RETURN_KINDS = {"ya": "Яндекс", "oz": "Озон", "wb": "Вайлдберриз"}
MAX_PDF = 20 * 1024 * 1024
_lock = threading.Lock()  # записи в таблицу из приложения — по одной, чтобы не мешали друг другу
_devices = {"t": 0.0, "data": {}}
_secret = {"key": b""}


def now_date() -> date:
    return datetime.now(ZoneInfo(config.TIMEZONE)).date()


# ------------------------------------------------------------ коды телефонов
def _server_key() -> bytes:
    """Секрет сервера для кодов. Свой в переменной APP_SECRET или созданный один раз и сохранённый в «Настройках»."""
    if not _secret["key"]:
        import os
        key = os.getenv("APP_SECRET", "").strip()
        if not key:
            key = sheets.get_setting("app_secret", max_age=0)
            if not key:
                key = secrets.token_hex(24)
                sheets.set_setting("app_secret", key)
        _secret["key"] = key.encode()
    return _secret["key"]


def code_for(token: str) -> str:
    digest = hmac.new(_server_key(), token.encode(), hashlib.sha256).digest()
    raw = base64.b32encode(digest).decode()[:8]
    return f"{raw[:4]}-{raw[4:]}"


def norm_code(text: str) -> str:
    raw = re.sub(r"[^A-Z2-7]", "", (text or "").upper().replace("О", "O").replace("К", "K").replace("М", "M")
                 .replace("А", "A").replace("Р", "P").replace("Е", "E").replace("С", "C").replace("Т", "T")
                 .replace("Х", "X").replace("В", "B").replace("Н", "H")
                 .replace("0", "O").replace("1", "I").replace("8", "B"))  # путают ноль с буквой О и т.п.
    return f"{raw[:4]}-{raw[4:8]}" if len(raw) == 8 else ""


def _app_ws():
    return sheets._tab(APP_TAB, APP_HEADERS)


def devices(force: bool = False) -> dict:
    """{КОД: {"name", "role", "row"}} — кого пустили в приложение.
    Приоритет: кэш (30с) -> PostgreSQL (основной) -> Google Таблица (резерв)."""
    if force or time.time() - _devices["t"] > 30:
        labels = {v.lower(): k for k, v in ROLE_LABELS.items()}
        if _pg_chat_on():
            try:
                import db
                with db.conn() as c:
                    with c.cursor() as cur:
                        cur.execute("SELECT code, name, role FROM app_devices ORDER BY code ASC")
                        rows = cur.fetchall()
                data = {}
                for i, (raw_code, name, role_label) in enumerate(rows, start=2):
                    code = norm_code(raw_code or "")
                    rl = (role_label or "").strip().lower()
                    role = labels.get(rl) or ROLE_WORDS.get(rl) or (rl if rl in ROLE_LABELS else None)
                    if code and role:
                        data[code] = {"name": (name or "").strip(), "role": role, "row": i}
                if data:
                    _devices.update(t=time.time(), data=data)
                    return _devices["data"]
            except Exception as e:
                log.warning("PostgreSQL недоступен для app_devices (%s) — читаю резерв Google Таблиц", e)
        data = {}
        for i, v in enumerate(_app_ws().get_all_values()[1:], start=2):
            code = norm_code(v[0] if v else "")
            role = labels.get((v[2] if len(v) > 2 else "").strip().lower()) or ROLE_WORDS.get(
                (v[2] if len(v) > 2 else "").strip().lower())
            if code and role:
                data[code] = {"name": (v[1] if len(v) > 1 else "").strip(), "role": role, "row": i}
        _devices.update(t=time.time(), data=data)
    return _devices["data"]


def add_device(code: str, role: str, name: str, who: str) -> None:
    added_at = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m.%Y %H:%M")
    role_label = ROLE_LABELS[role]
    row = [code, name, role_label, added_at, who]

    def _sheet_write():
        ws = _app_ws()
        vals = ws.get_all_values()
        for i, v in enumerate(vals[1:], start=2):
            if norm_code(v[0] if v else "") == code:
                ws.update(values=[row], range_name=f"A{i}:E{i}", value_input_option="RAW")
                return
        ws.append_row(row, value_input_option="RAW")

    if _pg_chat_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "INSERT INTO app_devices (code, name, role, added_at, added_by) VALUES (%s,%s,%s,%s,%s) "
                    "ON CONFLICT (code) DO UPDATE SET name=EXCLUDED.name, role=EXCLUDED.role",
                    (code, name, role_label, added_at, who),
                )
            c.commit()
        sheets._mirror_async(_sheet_write, f"add_device:{code}")
    else:
        _sheet_write()
    admin_grant(code, role == "admin", who)  # назначение администратора сервер помнит у себя, таблице в этом не верит
    devices(force=True)


def remove_device(code: str) -> bool:
    have = devices(force=True)
    if code not in have:
        return False

    def _sheet_write():
        ws = _app_ws()
        for i, v in enumerate(ws.get_all_values()[1:], start=2):
            if norm_code(v[0] if v else "") == code:
                ws.delete_rows(i)
                return

    if _pg_chat_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("DELETE FROM app_devices WHERE code = %s", (code,))
            c.commit()
        sheets._mirror_async(_sheet_write, f"remove_device:{code}")
    else:
        _sheet_write()
    admin_grant(code, False)
    devices(force=True)
    return True


# ------------------------------------------------------------ чат сотрудников
# Сообщения лежат на листе «Чат». Сервер читает лист один раз при запуске и дальше держит их в памяти:
# телефоны спрашивают «есть новое?» каждые несколько секунд, и если бы каждый раз читать таблицу,
# Google быстро упёрся бы в лимит. В таблицу только дописываем новые сообщения.
CHAT_TAB = "Чат"
CHAT_HEADERS = ["Время", "Код", "Имя", "Роль", "Сообщение", "Изменено", "Ответ на", "Фото", "Удалено"]
CHAT_KEEP = 500        # сколько последних сообщений держим в памяти и отдаём телефону
CHAT_MAX_LEN = 1000    # длина одного сообщения
# rev — номер последнего изменения в чате. Телефон присылает свой rev и получает только то,
# что появилось или поменялось после него (новые и отредактированные сообщения).
_chat = {"loaded": False, "msgs": [], "rev": 0, "epoch": str(int(time.time()))}
_chat_lock = threading.Lock()
MAX_PHOTO = 8 * 1024 * 1024


def photo_dir() -> Path:
    """Куда класть фото из чата: в постоянную папку (см. data_dir) — она переживает «Обновить из Git»."""
    import os
    p = Path(os.getenv("CHAT_PHOTO_DIR") or (data_dir() / "chat_photos"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def _chat_ws():
    if CHAT_TAB not in sheets._tabs:  # у листа, созданного раньше, всего 5 столбцов — добавим место под «Изменено»
        try:
            ws = sheets.get_book().worksheet(CHAT_TAB)
            if ws.col_count < len(CHAT_HEADERS):
                ws.add_cols(len(CHAT_HEADERS) - ws.col_count)
        except Exception:
            pass
    return sheets._tab(CHAT_TAB, CHAT_HEADERS)


def _chat_bump(m: dict) -> None:
    _chat["rev"] += 1
    m["rev"] = _chat["rev"]
    wake()


# Телефон с открытым чатом спрашивает «что нового?» и сервер держит вопрос до 25 сек, пока что-нибудь не случится
# (новое сообщение, правка, личное). Так сообщение приходит сразу, а не через 3 сек опроса.
_wake = threading.Condition()
_wake_n = [0]
LONG_POLL_SEC = 25


def wake() -> None:
    with _wake:
        _wake_n[0] += 1
        _wake.notify_all()


def wait_change(check, timeout: float = LONG_POLL_SEC):
    """Ждёт, пока check() не вернёт правду, но не дольше timeout. Проверяет после каждого события."""
    end = time.time() + timeout
    while True:
        with _wake:
            seen = _wake_n[0]
        if check():
            return True
        left = end - time.time()
        if left <= 0:
            return False
        with _wake:
            if _wake_n[0] == seen:
                _wake.wait(min(left, 5))


# «В сети»: у человека открыто приложение. Открытое приложение всегда держит «долгий запрос» или шлёт запросы;
# свёрнутое — молчит (уведомления APK сюда не считаются). Нет запросов 40 сек — «не в сети».
ONLINE_SEC = 35
_presence_lock = threading.Lock()
_seen: dict = {}      # код телефона -> время последнего запроса
_holding: dict = {}   # код телефона -> сколько «долгих запросов» сейчас ждёт
_away: dict = {}      # код телефона -> когда приложение свернули (телефон сам сообщает)


def touch(code: str) -> None:
    with _presence_lock:
        was = _is_online_locked(code)
        _seen[code] = time.time()
    if not was:
        wake()  # человек появился в сети — у собеседников статус обновится сразу


def _is_online_locked(code: str) -> bool:
    if _away.get(code, 0) >= _seen.get(code, 0):  # свернули после последнего запроса — сразу «не в сети»
        return False
    return _holding.get(code, 0) > 0 or time.time() - _seen.get(code, 0) < ONLINE_SEC


def is_online(code: str) -> bool:
    with _presence_lock:
        return _is_online_locked(code)


def away(code: str) -> None:
    with _presence_lock:
        was = _is_online_locked(code)
        _away[code] = time.time()
    if was:
        wake()


def presence(code: str) -> dict:
    with _presence_lock:
        t = _seen.get(code)
        online = _is_online_locked(code)
    if online:
        return {"online": True, "seen": ""}
    if not t:
        return {"online": False, "seen": ""}
    d = datetime.fromtimestamp(t, ZoneInfo(config.TIMEZONE))
    today = now_date()
    when = (d.strftime("%H:%M") if d.date() == today else
            "вчера в " + d.strftime("%H:%M") if (today - d.date()).days == 1 else d.strftime("%d.%m в %H:%M"))
    return {"online": False, "seen": when}


def hold_wait(code: str, check) -> None:
    """Долгий запрос: пока ждём — человек в сети."""
    with _presence_lock:
        _holding[code] = _holding.get(code, 0) + 1
    start = time.time()
    try:
        wait_change(check)
    finally:
        with _presence_lock:
            _holding[code] = max(0, _holding.get(code, 1) - 1)
            if _away.get(code, 0) < start:  # пока ждали, приложение не сворачивали
                _seen[code] = time.time()


# Запись чата в Google Таблицу — в фоне, по очереди: телефону отвечаем сразу, не дожидаясь Google (1–3 сек).
import queue

_sheet_q: "queue.Queue" = queue.Queue()
_sheet_lock = threading.Lock()
_sheet_worker_on = [False]


def _sheet_later(job, what: str) -> None:
    with _sheet_lock:
        if not _sheet_worker_on[0]:
            _sheet_worker_on[0] = True
            threading.Thread(target=_sheet_worker, daemon=True).start()
    _sheet_q.put((job, what))


def _sheet_worker() -> None:
    while True:
        job, what = _sheet_q.get()
        for attempt in range(6):
            try:
                job()
                break
            except Exception as e:
                if attempt < 5:
                    time.sleep(5 * (attempt + 1) if "429" in str(e) else 2)
                    continue
                log.exception("Чат: не смог записать в таблицу (%s)", what)


def _pg_chat_on() -> bool:
    try:
        import db
        return db.enabled()
    except Exception:
        return False


def _chat_load() -> None:
    if _chat["loaded"]:
        return
    labels = {v.lower(): k for k, v in ROLE_LABELS.items()}
    msgs = []
    if _pg_chat_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "SELECT id, ts, code, name, role, message, edited, reply_to, photo, deleted "
                    "FROM chat_messages ORDER BY id ASC"
                )
                rows = cur.fetchall()
        max_id = max((r[0] for r in rows), default=0)
        for r in rows:
            mid, ts, code, name, role_label, text, edited, reply_to, photo, deleted = r
            text, photo = (text or "").strip(), (photo or "").strip()
            if (not text and not photo) or (deleted or "").strip():
                continue
            msgs.append({
                "id": int(mid), "row": int(mid), "t": (ts or "").strip(), "code": norm_code(code or ""),
                "name": (name or "").strip() or "сотрудник",
                "role": labels.get((role_label or "").strip().lower(), ""),
                "text": text, "edited": (edited or "").strip(),
                "reply": _int(reply_to, 0), "photo": photo,
            })
        msgs = msgs[-CHAT_KEEP:]
        for m in msgs:
            _chat_bump(m)
        _chat.update(loaded=True, msgs=msgs, next=max_id + 1)
        log.info("Чат: загружено из PostgreSQL (%d сообщений, next=%d)", len(msgs), max_id + 1)
        return
    values = _chat_ws().get_all_values()
    for i, v in enumerate(values[1:], start=2):
        v = list(v) + [""] * 9
        text, photo = v[4].strip(), v[7].strip()
        if (not text and not photo) or v[8].strip():  # пустое или удалённое
            continue
        msgs.append({"id": i, "row": i, "t": v[0].strip(), "code": norm_code(v[1]), "name": v[2].strip() or "сотрудник",
                     "role": labels.get(v[3].strip().lower(), ""), "text": text, "edited": v[5].strip(),
                     "reply": _int(v[6], 0), "photo": photo})
    msgs = msgs[-CHAT_KEEP:]
    for m in msgs:
        _chat_bump(m)
    # номер нового сообщения — следующий за последней строкой листа; строку в таблице узнаём, когда запишем
    _chat.update(loaded=True, msgs=msgs, next=max([m["id"] for m in msgs] + [len(values)]) + 1)


# Кто до какого сообщения дочитал общий чат: по этому у своих сообщений рисуются галочки «прочитано».
# Хранится в базе на сервере (рядом с личными сообщениями), чтобы галочки не сбрасывались при обновлении бота.
_reads_lock = threading.Lock()
_reads = {"loaded": False, "by": {}}


def _reads_load() -> None:
    with _reads_lock:
        if _reads["loaded"]:
            return
    try:
        with _dm_lock:
            loaded = {r[0]: int(r[1] or 0) for r in _dm_db().execute("SELECT code, last FROM chat_read").fetchall()}
    except Exception:
        log.exception("Чат: не смог прочитать отметки «прочитано»")
        loaded = {}
    with _reads_lock:
        if not _reads["loaded"]:
            _reads["by"] = loaded
            _reads["loaded"] = True


def chat_mark(code: str, last: int) -> None:
    """Телефон сообщает, до какого сообщения человек дочитал общий чат."""
    _reads_load()
    with _chat_lock:
        _chat_load()
        last = min(last, max((m["id"] for m in _chat["msgs"]), default=0))
    with _reads_lock:
        if last <= _reads["by"].get(code, 0):
            return
        _reads["by"][code] = last
    push_clear(code, "chat")
    try:
        with _dm_lock:
            db = _dm_db()
            db.execute("INSERT INTO chat_read VALUES(?,?) ON CONFLICT(code) DO UPDATE SET last=MAX(last, excluded.last)", (code, last))
            db.commit()
    except Exception:
        log.exception("Чат: не смог записать отметку «прочитано»")
    wake()  # у авторов сообщений галочки обновятся сразу


def chat_read_by_others(code: str) -> int:
    """До какого сообщения дочитал хоть кто-то, кроме самого человека."""
    _reads_load()
    with _reads_lock:
        return max((v for c, v in _reads["by"].items() if c != code), default=0)


def online_count() -> tuple:
    devs = devices()
    return sum(1 for c in devs if is_online(c)), len(devs)


def chat_unread(code: str, seen: int) -> dict:
    """Общий чат для списка чатов: последнее сообщение и сколько чужих сообщений новее, чем seen."""
    with _chat_lock:
        _chat_load()
        live = [m for m in _chat["msgs"] if not m.get("deleted")]
    m = live[-1] if live else None
    on, total = online_count()
    return {"unread": sum(1 for x in live if x["id"] > seen and x["code"] != code), "online": on, "total": total,
            "last": ({"t": m["t"], "id": m["id"], "mine": m["code"] == code, "name": m["name"],
                      "text": ("📷 " if m.get("photo") else "") + (m["text"] or ("Фото" if m.get("photo") else ""))[:80]}
                     if m else None)}


def chat_list(since: int, code: str, wait: bool = False, du: int = -1, ep: str = "", seen: int = 0, rd: int = -1,
              on: int = -1, fu: int = -1) -> dict:
    with _chat_lock:
        _chat_load()
    if seen > 0:
        chat_mark(code, seen)
    if wait and since > 0 and ep == _chat["epoch"]:  # ждём нового в общем чате или нового личного
        # (после перезапуска сервера номера другие — тогда отвечаем сразу, телефон загрузит чат заново)
        def changed():
            if _chat["rev"] > since:
                return True
            try:
                return (du >= 0 and dm_unread(code) != du) or (rd >= 0 and chat_read_by_others(code) != rd) \
                    or (on >= 0 and online_count()[0] != on) or (fu >= 0 and feed_unread(code) != fu)
            except Exception:
                return False
        hold_wait(code, changed)
    with _chat_lock:
        msgs = [m for m in _chat["msgs"] if m["rev"] > since]
        if since <= 0:  # телефон загружает чат с нуля — удалённые ему не нужны
            msgs = [m for m in msgs if not m.get("deleted")]
        rev = _chat["rev"]
        by_id = {m["id"]: m for m in _chat["msgs"]}

    def quote(rid):
        if not rid:
            return None
        q = by_id.get(rid)
        if not q or q.get("deleted"):
            return {"id": rid, "name": "", "text": "Сообщение удалено", "photo": False}
        return {"id": rid, "name": q["name"], "text": q["text"][:140], "photo": bool(q.get("photo"))}

    out = []
    for m in msgs:
        if m.get("deleted"):  # телефоны, у которых это сообщение уже есть, уберут его
            out.append({"id": m["id"], "deleted": True})
            continue
        out.append({"id": m["id"], "t": m["t"], "name": m["name"], "role": m["role"],
                    "label": ROLE_LABELS.get(m["role"], ""), "text": m["text"],
                    "edited": bool(m.get("edited")), "mine": m["code"] == code,
                    "reply": quote(m.get("reply")), "photo": m.get("photo") or ""})
    n_on, n_all = online_count()
    return {"epoch": _chat["epoch"], "rev": rev, "msgs": out, "read": chat_read_by_others(code), "online": n_on, "total": n_all}


def _clean(text: str, empty_ok: bool = False) -> str:
    text = re.sub(r"\n{3,}", "\n\n", (text or "").replace("\r", "")).strip()[:CHAT_MAX_LEN]
    if not text and not empty_ok:
        raise ValueError("Пустое сообщение")
    return text


def chat_send(text: str, me: dict, code: str, reply: int = 0, photo: str = "") -> dict:
    text = _clean(text, empty_ok=bool(photo))
    now = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m.%Y %H:%M")
    name = me["name"] or "сотрудник"
    if _pg_chat_on():
        import db
        with _chat_lock:
            _chat_load()
            rm = next((m for m in _chat["msgs"] if reply and m["id"] == reply and not m.get("deleted")), None)
            replied = rm["code"] if rm else None
            reply_id = rm["id"] if rm else 0
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "INSERT INTO chat_messages (ts, code, name, role, message, edited, reply_to, photo, deleted) "
                    "VALUES (%s, %s, %s, %s, %s, '', %s, %s, '') RETURNING id",
                    (now, code, name, ROLE_LABELS[me["role"]], text, str(reply_id) if reply_id else "", photo),
                )
                new_id = int(cur.fetchone()[0])
            c.commit()
        with _chat_lock:
            m = {"id": new_id, "row": new_id, "t": now, "code": code, "name": name, "role": me["role"], "text": text,
                 "edited": "", "reply": reply_id, "photo": photo}
            _chat["msgs"].append(m)
            del _chat["msgs"][:-CHAT_KEEP]
            _chat["next"] = max(_chat["next"], new_id + 1)
            _chat_bump(m)
        threading.Thread(target=_chat_push, args=(name, text, photo, code, replied), daemon=True).start()
        return {"ok": True, "id": new_id}

    with _chat_lock:
        _chat_load()
        # RAW: таблица сохраняет текст как есть, «=2+2» или «+7…» не превратятся в формулу
        rm = next((m for m in _chat["msgs"] if reply and m["id"] == reply and not m.get("deleted")), None)
        new_id = _chat["next"]
        _chat["next"] += 1
        m = {"id": new_id, "row": None, "t": now, "code": code, "name": name, "role": me["role"], "text": text,
             "edited": "", "reply": reply if rm else 0, "photo": photo}
        _chat["msgs"].append(m)
        del _chat["msgs"][:-CHAT_KEEP]
        _chat_bump(m)  # с этого момента сообщение уже видят все — таблица запишется следом
        replied = rm["code"] if rm else None
        values = [now, code, name, ROLE_LABELS[me["role"]], text, "", (rm.get("row") or "") if rm else "", photo]

    def write():
        # RAW: таблица сохраняет текст как есть, «=2+2» или «+7…» не превратятся в формулу
        res = _chat_ws().append_row(values, value_input_option="RAW")
        hit = re.search(r"!A(\d+)", str(((res or {}).get("updates") or {}).get("updatedRange") or ""))
        if hit:
            m["row"] = int(hit.group(1))  # по строке потом правим и удаляем сообщение в таблице
    _sheet_later(write, f"новое сообщение {name}")
    threading.Thread(target=_chat_push, args=(name, text, photo, code, replied), daemon=True).start()
    return {"ok": True, "id": new_id}


def _chat_push(name: str, text: str, photo: str, author: str, replied) -> None:
    try:
        body = (("📷 " if photo else "") + (text or ("Фото" if photo else ""))).strip()
        everyone = _codes(skip=author)
        if replied and replied != author and replied in everyone:
            push_safe("chat", f"↩️ {name} ответил(а) вам", body, {replied}, "chat", group="chat")
            everyone.discard(replied)
        with _push_lock:
            _push_load()
            muted = {c for c, d in _push["devs"].items() if not d["chat"]}
        push_safe("chat", f"💬 {name}", body, everyone - muted, "chat", group="chat")
    except Exception:
        log.exception("Уведомления: чат")


def chat_edit(msg_id: int, text: str, code: str) -> dict:
    """Правка своего сообщения (у фото — подписи). Чужие сообщения менять нельзя."""
    with _chat_lock:
        _chat_load()
        m = next((x for x in _chat["msgs"] if x["id"] == msg_id and not x.get("deleted")), None)
        if not m:
            raise ValueError("Сообщение слишком старое или удалено")
        text = _clean(text, empty_ok=bool(m.get("photo")))
        if m["code"] != code:
            raise PermissionError("Можно менять только свои сообщения")
        if m["text"] == text:
            return {"ok": True}
        now = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m.%Y %H:%M")
        m.update(text=text, edited=now)
        _chat_bump(m)

    if _pg_chat_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "UPDATE chat_messages SET message=%s, edited=%s WHERE id=%s",
                    (text, now, msg_id),
                )
            c.commit()
        return {"ok": True}

    def write():
        r = m.get("row")
        if not r:
            return log.warning("Чат: правка не записана в таблицу — у сообщения нет строки")
        ws = _chat_ws()
        row = ws.row_values(r) + [""] * 6
        if norm_code(row[1]) != m["code"] or row[0].strip() != m["t"]:  # строки в таблице сдвинули вручную
            return log.warning("Чат: строки в таблице поменялись, правка сообщения %s записана только в приложении", r)
        ws.update(values=[[text, now]], range_name=f"E{r}:F{r}", value_input_option="RAW")
    _sheet_later(write, "правка сообщения")
    return {"ok": True}


def _parse_role(text: str):
    t = (text or "").strip().lower()
    for word, key in ROLE_WORDS.items():
        if t.startswith(word[:4]) or t.replace(" ", "") == word:
            return key
    return t if t in ROLE_LABELS else None


def app_command(raw: str, who: str) -> str:
    """Команда менеджера в MAX: /app КОД роль Имя · /app — список · /app удалить КОД."""
    parts = raw.split()[1:]
    usage = ("📱 Приложение для сотрудников\n\nДобавить телефон:\n/app КОД роль Имя\n"
             "например: /app K7QM-2XPA курьер Иван\n\nРоли: менеджер, курьер, производство, кладовщик\n"
             "Тех. директора и ген. директора добавляет администратор в самом приложении.\n"
             "Убрать: /app удалить КОД")
    try:
        if not parts:
            have = devices(force=True)
            if not have:
                return usage + "\n\nПока никого не добавлено."
            lines = [f"• {c} — {d['name'] or 'без имени'}, {ROLE_LABELS[d['role']]}" for c, d in have.items()]
            return usage + "\n\nСейчас в приложении:\n" + "\n".join(lines)
        if parts[0].lower().startswith("удал") and len(parts) > 1:
            code = norm_code(parts[1])
            cur = devices(force=True).get(code)
            if cur and role_of(code, cur) == "admin":
                return "Администратора убирает только администратор в приложении."
            if cur and role_of(code, cur) not in BASIC_ROLES:
                return f"Сотрудника с ролью «{ROLE_LABELS[role_of(code, cur)]}» убирает администратор или ген. директор в приложении."
            return f"🗑 {code} удалён из приложения." if code and remove_device(code) else "Такого кода нет в списке."
        if len(parts) > 1 and not norm_code(parts[0]) and norm_code(parts[0] + parts[1]):
            parts = [parts[0] + parts[1]] + parts[2:]  # код написали через пробел: «K7QM 2XPA»
        code = norm_code(parts[0])
        role = _parse_role(parts[1]) if len(parts) > 1 else None
        if not code or not role:
            return "Не понял. " + usage
        name = " ".join(parts[2:])[:40]
        cur = devices(force=True).get(code)
        if role == "admin" or (cur and role_of(code, cur) == "admin"):
            return "Администратора назначает и меняет только администратор в приложении."
        if role not in BASIC_ROLES:
            return f"Роль «{ROLE_LABELS[role]}» выдаёт администратор или ген. директор в самом приложении."
        if cur:
            return (f"Телефон {code} уже добавлен: {cur['name'] or 'без имени'}, {ROLE_LABELS[role_of(code, cur)]}.\n"
                    "Роль меняет только администратор в приложении.")
        add_device(code, role, name, who)
        return f"✅ {code} добавлен: {name or 'без имени'}, {ROLE_LABELS[role]}.\nПусть нажмёт «Проверить» в приложении."
    except Exception:
        log.exception("Приложение: команда /app")
        return "⚠️ Не получилось записать в таблицу, попробуйте ещё раз."


# ------------------------------------------------------------ данные экранов
def _qty_text(o: dict) -> str:
    return f" ×{logic.qty(o)}" if logic.qty(o) > 1 else ""


def _rows(items: list) -> list:
    """Строки таблицы доставок: одна отгрузка по России или один городской адрес — одна строка."""
    rows = []
    for g in logic.russia_groups(items):
        cnt = logic.count_items(g["orders"])
        rows.append({
            "kind": "ru", "key": g["key"], "late": g["late"], "channel": g["channel"],
            "place": "Отгрузка" + (f" №{g['shipment']}" if g["shipment"] else ""),
            "beds": [f"{name}" + (f" ×{n}" if n > 1 else "") for name, n in sorted(cnt.items())],
            "qty": sum(cnt.values()), "orders": [o["order_no"] for o in g["orders"]],
        })
    for o, late in logic.city_items(items):
        rows.append({
            "kind": "city", "key": o["order_no"], "late": late, "channel": o["channel"],
            "place": o["address"] or "адрес не указан", "address": o["address"],
            "beds": [logic.item_line(o)], "qty": logic.qty(o), "orders": [o["order_no"]],
            "phone": logic.fmt_phone(o["phone"]),
            "tel": re.sub(r"[^\d+]", "", (o["phone"] or "").split("доб")[0]),
            "client": o.get("client", ""),
            "comment": o.get("comment", ""),
        })
    return rows


def courier_data(today: date, pay: bool = False) -> dict:
    orders = sheets.read_orders()
    days = []
    wd_full = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
    for n in range(6):  # Сегодня + 5 дней вперёд
        day = today + timedelta(days=n)
        label = "Сегодня" if n == 0 else "Завтра" if n == 1 else "Послезавтра" if n == 2 else wd_full[day.weekday()]
        items = logic.courier_items(orders, today) if n == 0 else logic.day_items(orders, day, today)
        rows = _rows(items)
        days.append({"label": label, "date": f"{day:%d.%m} ({logic.WEEKDAYS[day.weekday()]})", "today": n == 0,
                     "rows": rows, "qty": sum(r["qty"] for r in rows)})
    # Просроченные отгрузки по России: день отгрузки прошёл, а «Доставлен» не стоит. В «Сегодня» они не попадают,
    # поэтому раньше курьер без вкладки «Менеджер» их не видел вовсе и отметить не мог.
    late, since = [], {}
    for o in orders:
        if o["status"] or logic.is_city(o):
            continue
        r = logic.key_range(o, today)
        if r is not None and r[1] < today:
            late.append((o, True))
            ch = (o["channel"] or "").strip()
            is_oz_pek = "пэк" in ch.lower() and "оз" in ch.lower()
            k = f"{ch}|__ALL__" if is_oz_pek else f"{ch}|{o['phone']}"
            since[k] = min(since.get(k, r[1]), r[1])
    late_rows = _rows(late)
    for row in late_rows:
        d_s = since.get(row["key"])
        row["since"] = f"{d_s:%d.%m}" if d_s else ""
    late_rows.sort(key=lambda x: since.get(x["key"], date.min), reverse=True)
    return {"days": days, "pay": pay, "late_ru": {"rows": late_rows[:60], "qty": sum(x["qty"] for x in late_rows)},
            "returns": {"kinds": RETURN_KINDS, "codes": [{"code": c, "name": logic.code_name(c)} for c in config.STOCK_CODES]}}


def courier_pay(today: date) -> dict:
    try:
        import costs
    except ImportError:
        return {"text": "Расчёт доставок не подключён.", "url": ""}
    if not costs.enabled():
        return {"text": "Расчёт доставок пока не настроен. Попросите менеджера создать таблицу.", "url": ""}
    return {"text": costs.summary(today), "url": costs.sheet_url()}


def _find(today: date, kind: str, key: str, early: bool = False) -> list:
    """Заказы для «Доставлен» / «Перенести». По России — только отгрузки на сегодня (день в день).
    Город при early=True — любой недоставленный городской заказ: его можно отметить раньше срока доставки."""
    orders = sheets.read_orders(force=True)
    items = logic.courier_items(orders, today)
    if kind == "ru":
        g = next((g for g in logic.russia_groups(items) if g["key"] == key), None)
        return g["orders"] if g else []
    found = [o for o, _ in items if o["order_no"] == key and logic.is_city(o)][:1]
    if not found and early and kind == "city":
        found = [o for o in orders if not o["status"] and o["order_no"] == key and logic.is_city(o)][:1]
    return found


def _shipped_today(today: date) -> int:
    """Сколько кроватей производство уже отметило отгруженными сегодня."""
    try:
        return _deps["shipped_done"](today)
    except Exception:
        return 0


PODSTOLYA_MODELS = [
    {"article": "p_shaped", "name": "П-образное"},
    {"article": "square",   "name": "⬜ Квадрат"},
]
PODSTOLYA_SHOPS = ("weld", "paint", "pack")


def podstolie_type_for_order(o: dict):
    """Определяет тип подстолья для активного заказа: 'p_shaped' (П-образное) или 'square' (Квадрат)."""
    txt = f"{o.get('article') or ''} {o.get('size') or ''}".lower()
    if "подстоль" not in txt and not txt.strip().startswith("пу"):
        return None
    if any(k in txt for k in ("п-образ", "п образ", "трапец", "140х80х75t", "140х80х75т", "140x80x75t")):
        return "p_shaped"
    return "square"


def podstolya_data(orders: list = None) -> dict:
    """Остатки и потребность по подстольям (2 типа: П-образное и Квадрат) из PostgreSQL."""
    by_shop = {sh: {m["article"]: 0 for m in PODSTOLYA_MODELS} for sh in PODSTOLYA_SHOPS}
    if _pg_chat_on():
        try:
            import db
            with db.conn() as c:
                with c.cursor() as cur:
                    cur.execute("SELECT shop, article, qty FROM podstolya_stock")
                    for shop, art, qty in cur.fetchall():
                        if shop in by_shop and art in by_shop[shop]:
                            by_shop[shop][art] = int(qty or 0)
        except Exception:
            log.exception("Приложение: подстолья (чтение PostgreSQL)")
    need_map = {m["article"]: 0 for m in PODSTOLYA_MODELS}
    for o in orders or []:
        if o.get("status"):
            continue
        t = podstolie_type_for_order(o)
        if t in need_map:
            need_map[t] += logic.qty(o)
    rows = []
    for m in PODSTOLYA_MODELS:
        art = m["article"]
        welded = by_shop["weld"][art]
        painted = by_shop["paint"][art]
        packed = by_shop["pack"][art]
        need = need_map[art]
        rows.append({
            "article": art,
            "name": m["name"],
            "weld": welded,
            "paint": painted,
            "pack": packed,
            "need": need,
            "todo_weld": max(0, need - painted - welded),
            "lack_paint": max(0, need - painted),
        })
    return {"models": PODSTOLYA_MODELS, "rows": rows, **by_shop}


def _log_prod(shop: str, item_kind: str, item_name: str, delta: int, who: str = "") -> None:
    if not _pg_chat_on() or not delta:
        return
    try:
        import db
        db.log_prod(shop, item_kind, item_name, delta, who)
    except Exception:
        log.exception("Не удалось записать событие в prod_log (%s/%s)", shop, item_name)


def podstolya_change(shop: str, article: str, delta: int, who: str = "") -> dict:
    if shop not in PODSTOLYA_SHOPS:
        raise ValueError("Неизвестный цех")
    if article not in {m["article"] for m in PODSTOLYA_MODELS}:
        raise ValueError("Неизвестная модель подстолья")
    if not _pg_chat_on():
        raise ValueError("База PostgreSQL не подключена")
    import db
    with db.conn() as c:
        with c.cursor() as cur:
            cur.execute("SELECT qty FROM podstolya_stock WHERE shop=%s AND article=%s", (shop, article))
            r = cur.fetchone()
            before = int(r[0]) if r else 0
            after = max(0, before + delta)
            cur.execute(
                "INSERT INTO podstolya_stock (shop, article, qty, updated_at) VALUES (%s,%s,%s,NOW()) "
                "ON CONFLICT (shop, article) DO UPDATE SET qty=EXCLUDED.qty, updated_at=NOW()",
                (shop, article, after),
            )
            # При добавлении в малярный цех автоматически списываем со сваренных (если там есть)
            if shop == "paint" and delta > 0:
                cur.execute("SELECT qty FROM podstolya_stock WHERE shop='weld' AND article=%s", (article,))
                wr = cur.fetchone()
                w_before = int(wr[0]) if wr else 0
                w_after = max(0, w_before - delta)
                cur.execute(
                    "INSERT INTO podstolya_stock (shop, article, qty, updated_at) VALUES ('weld',%s,%s,NOW()) "
                    "ON CONFLICT (shop, article) DO UPDATE SET qty=EXCLUDED.qty, updated_at=NOW()",
                    (article, w_after),
                )
        c.commit()
    name = next(m["name"] for m in PODSTOLYA_MODELS if m["article"] == article)
    _log_prod(shop, "podstolie", f"Подстолье {name}", delta, who)
    return {"ok": True, "message": f"🪑 {name}: {before} → {after} шт."}


def week_sales(today: date) -> dict:
    """Счётчик новых заказов за текущую неделю (ПН 00:00 — ВС 23:59 МСК).
    Сбрасывается автоматически каждый понедельник в 00:00/00:01."""
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    new_orders = 0
    delivered = 0
    for o in sheets.read_orders():
        st = (o.get("status") or "").strip()
        if "отмен" in st.lower():
            continue
        q = logic.qty(o)
        # 1) Новые заказы, созданные/пришедшие на текущей неделе (поле added: «DD.MM.YYYY HH:MM»)
        added = (o.get("added") or "").strip()
        if added:
            m_add = re.search(r"(\d{2})\.(\d{2})(?:\.(\d{2,4}))?", added)
            if m_add:
                try:
                    dd, mm = int(m_add.group(1)), int(m_add.group(2))
                    if m_add.group(3):
                        yy = int(m_add.group(3))
                        yr = 2000 + yy if yy < 100 else yy
                    else:
                        yr = today.year
                        if mm == 12 and today.month == 1:
                            yr -= 1
                        elif mm == 1 and today.month == 12:
                            yr += 1
                    d = date(yr, mm, dd)
                    if monday <= d <= sunday:
                        new_orders += q
                except ValueError:
                    pass
        # 2) Доставленные на этой неделе: «Доставлен ДД.ММ ЧЧ:ММ»
        if st.lower().startswith("доставлен"):
            m = re.search(r"(\d{2})\.(\d{2})", st)
            if m:
                try:
                    dd, mm = int(m.group(1)), int(m.group(2))
                    yr = today.year
                    if mm == 12 and today.month == 1:
                        yr -= 1
                    elif mm == 1 and today.month == 12:
                        yr += 1
                    d = date(yr, mm, dd)
                    if monday <= d <= sunday:
                        delivered += q
                except ValueError:
                    pass
    return {
        "count": new_orders,
        "new_orders": new_orders,
        "ordered": new_orders,
        "delivered": delivered,
        "week_start": monday.strftime("%d.%m"),
        "week_end": sunday.strftime("%d.%m"),
    }


def prod_data(today: date) -> dict:
    orders = sheets.read_orders()
    stock = sheets.latest_stock()
    need = logic.need_counts(orders)
    rows = []
    for code in config.STOCK_CODES:
        have = stock[code][0] if code in stock else None
        rows.append({"code": code, "name": logic.code_name(code), "have": have, "need": need.get(code, 0)})
    try:
        frames = [{"width": w, "n": n} for w, n in sorted(sheets.frames_get().items())]
    except Exception:
        log.exception("Приложение: каркасы")
        frames = []
    total = logic.today_total(orders, today)
    done = _shipped_today(today)
    # сколько каркасов сварить: нужно по заказам − уже покрашено − уже сварено (по ширине, оба цвета)
    fr = {f["width"]: f["n"] for f in frames}
    weld = []
    for w in sheets.frame_widths():
        need_w = sum(x["need"] for x in rows if x["code"].startswith(f"{w}."))
        have_w = sum(x["have"] or 0 for x in rows if x["code"].startswith(f"{w}."))
        weld.append({"width": w, "need": need_w, "painted": have_w, "frames": fr.get(w, 0),
                     "todo": max(0, need_w - have_w - fr.get(w, 0))})
    return {"plan": logic.production_plan(orders, today), "stock": rows, "frames": frames, "weld": weld,
            "today": max(0, total - done), "shipped": done, "blanks": blanks_data(), "legs": legs_data(), "legs_painted": legs_data("painted"),
            "pack": pack_data(orders, today, done), "podstolya": podstolya_data(orders)}


def pack_data(orders: list, today: date, done: int) -> dict:
    """Упаковочная: что на складе в упаковке, что сегодня на отгрузку, хватает ли, и таблица отгрузки за две недели."""
    try:
        stock = sheets.pack_get()
    except Exception:
        log.exception("Приложение: лист «%s»", config.PACK_TAB)
        return {"ok": False}
    try:
        logged = sheets.packship_rows(today)
        history = sheets.packship_log(today)
    except Exception:
        log.exception("Приложение: лист «%s»", config.PACKSHIP_TAB)
        logged, history = {}, []
    plan = logic.ship_lines(orders, today)
    # то, что ещё не отгружено; если «Кровати отгружены» уже нажимали (счётчик на листе «Настройки»), а в таблице строк нет — всё отгружено
    left = [] if done >= sum(x["qty"] for x in plan) else logic.minus_logged(plan, logged)
    lack = logic.pack_check(left, stock)
    upcoming = []
    for offset, label in ((1, "Завтра"), (2, "Послезавтра")):
        day = today + timedelta(days=offset)
        u_lines = logic.ship_lines(orders, day)
        u_lack = logic.pack_check(u_lines, stock)
        upcoming.append({
            "label": label,
            "date": f"{day:%d.%m} ({logic.WEEKDAYS[day.weekday()]})",
            "lines": u_lines,
            "qty": sum(x["qty"] for x in u_lines),
            "lack": u_lack,
        })
    return {
        "ok": True, "date": f"{today:%d.%m.%y}",
        "stock": [{"key": k, "name": logic.pack_name(k), "qty": n, "black": k.endswith(".04")}
                  for k, n in sorted(stock.items(), key=lambda kv: (int(kv[0].split(".")[0]), kv[0]))],
        "black": sum(n for k, n in stock.items() if k.endswith(".04")),
        "white": sum(n for k, n in stock.items() if k.endswith(".06")),
        "lines": left, "qty": sum(x["qty"] for x in left), "lack": lack,
        "upcoming": upcoming,
        "shipped": done, "history": history,
        "keys": [{"key": k, "name": logic.pack_name(k)} for k in logic.pack_keys()],
        "widths": sheets.frame_widths(), "legs": list(logic.LEGS),
    }


def legs_data(kind: str = "welded") -> list:
    try:
        return [{"height": h, **({"n": n} if isinstance(n, int) else {"black": n.get("04", 0), "white": n.get("06", 0)})}
                for h, n in sheets.legs_get(kind).items()]
    except Exception:
        log.exception("Приложение: ножки (%s)", kind)
        return []


def blanks_data() -> dict:
    try:
        b = sheets.blanks_get()
    except Exception:
        log.exception("Приложение: лист «%s»", config.BLANKS_TAB)
        return {"ok": False}
    long_n, long_short = logic.long_enough(b["long"])
    enough = {w: logic.blanks_enough(parts) for w, parts in b["sizes"].items()}  # поперечные по размерам
    return {"ok": True, "per": b["per"], "common": b["common"], "bom": logic.BLANKS_BOM,
            "sizes": {str(w): v for w, v in b["sizes"].items()}, "common_qty": b["common_qty"],
            # длинные: одни на все размеры; «total» — на сколько каркасов размера хватает всех заготовок вместе
            "long": {"names": list(logic.LONG_BOM), "qty": b["long"], "n": long_n, "short": long_short},
            "enough": [{"width": w, "n": n, "short": t, "total": min(n, long_n)} for w, (n, t) in enough.items()]}


def keeper_data() -> dict:
    res = {}
    for kind in ("raw", "tmc"):
        try:
            res[kind] = [{"row": i["row"], "name": i["name"], "qty": logic.fmt_qty(i["qty"]), "unit": i["unit"],
                          "min": logic.fmt_qty(i["min"]) if i["min"] else "",
                          "low": bool(i["min"] and i["qty"] < i["min"])} for i in sheets.inv_get(kind)]
        except Exception:
            log.exception("Приложение: склад %s", kind)
            res[kind] = []
    return res


REVISION_AREAS = {"raw": "Сырьё", "tmc": "ТМЦ", "weld": "Сварочный цех", "paint": "Малярный цех",
                   "blanks": "Заготовочный цех", "pack": "Упаковочная"}


def revision_items(today: date) -> list:
    """Плоский список всех позиций склада и производства для ревизии: площадка, ключ, название, единица, остаток по системе."""
    items = []
    for kind in ("raw", "tmc"):
        try:
            for i in sheets.inv_get(kind):
                items.append({"area": kind, "area_label": REVISION_AREAS[kind], "key": i["name"], "name": i["name"],
                              "unit": i["unit"] or "шт", "qty": i["qty"]})
        except Exception:
            log.exception("Ревизия: склад %s", kind)
    pd = prod_data(today)
    for w in pd["weld"]:
        items.append({"area": "weld", "area_label": REVISION_AREAS["weld"], "key": str(w["width"]),
                      "name": f"Каркас {w['width']}", "unit": "шт", "qty": w["frames"]})
    for l in pd["legs"]:
        items.append({"area": "weld", "area_label": REVISION_AREAS["weld"], "key": f"legs:{l['height']}",
                      "name": f"Ножки {l['height']} (сварены)", "unit": "шт", "qty": l.get("n", 0)})
    for x in pd["stock"]:
        items.append({"area": "paint", "area_label": REVISION_AREAS["paint"], "key": x["code"], "name": x["name"],
                      "unit": "шт", "qty": x["have"] or 0})
    for l in pd["legs_painted"]:
        items.append({"area": "paint", "area_label": REVISION_AREAS["paint"], "key": f"legs:{l['height']}:black",
                      "name": f"Ножки {l['height']} чёрные (окрашены)", "unit": "шт", "qty": l.get("black", 0)})
        items.append({"area": "paint", "area_label": REVISION_AREAS["paint"], "key": f"legs:{l['height']}:white",
                      "name": f"Ножки {l['height']} белые (окрашены)", "unit": "шт", "qty": l.get("white", 0)})
    b = pd["blanks"]
    if b.get("ok"):
        for n in b["long"]["names"]:
            items.append({"area": "blanks", "area_label": REVISION_AREAS["blanks"], "key": f"long:{n}", "name": n,
                          "unit": "шт", "qty": b["long"]["qty"].get(n, 0)})
        for w, parts in b["sizes"].items():
            for n, q in parts.items():
                items.append({"area": "blanks", "area_label": REVISION_AREAS["blanks"], "key": f"{w}:{n}",
                              "name": f"{n} {w}", "unit": "шт", "qty": q})
        for n in b["common"]:
            items.append({"area": "blanks", "area_label": REVISION_AREAS["blanks"], "key": f"common:{n}", "name": n,
                          "unit": "шт", "qty": b["common_qty"].get(n, 0)})
    p = pd["pack"]
    if p.get("ok"):
        for x in p["stock"]:
            items.append({"area": "pack", "area_label": REVISION_AREAS["pack"], "key": x["key"], "name": x["name"],
                          "unit": "шт", "qty": x["qty"]})
    return items


def revision_areas_for(role: str, shop: str) -> set:
    """Какие площадки ревизии видит и может вносить эта роль (и выбранный цех производства)."""
    if role in ("techdir", "gendir", "admin"):
        return set(REVISION_AREAS)
    if role == "keeper":
        return {"raw", "tmc"}
    if role == "prod" and shop in ("weld", "paint", "blanks", "pack"):
        return {shop}
    return set()


def revision_view(revision_id: str, areas: set) -> dict:
    rows = sheets.revision_get(revision_id)
    if areas is not None:
        rows = [r for r in rows if r["area"] in areas]
    grouped = {}
    for r in rows:
        g = grouped.setdefault(r["area"], {"area": r["area"], "label": r["area_label"], "items": []})
        g["items"].append({"key": r["key"], "name": r["name"], "unit": r["unit"], "qty": r["system_qty"],
                           "counted": r["counted"], "counted_by": r["counted_by"], "counted_at": r["counted_at"]})
    return {"areas": list(grouped.values())}


BOARD_CLOSED_MAX = 150  # сколько доставленных и отменённых отдаём в каждую вкладку (самые свежие)


def _board_tab(o: dict, r, today: date) -> str:
    st = (o["status"] or "").strip().lower().replace("ё", "е")
    if "отмен" in st or "возврат" in st:
        return "cancel"
    if st:
        return "done"
    if r is None:
        return "today" if logic.is_city(o) else "ahead"  # дату не поняли: городской лучше показать сразу
    if r[1] < today:
        return "late"
    return "today" if r[0] <= today else "ahead"


def board_item(o: dict, today: date) -> dict:
    """Заказ из таблицы в том виде, в каком его показывает экран «Заказы»."""
    r = logic.key_range(o, today)
    city = logic.is_city(o)
    a = logic.parse_article(o["article"])
    width = int(a["width"]) if a else int((re.match(r"\d+", o["size"]) or [0])[0] or 0)
    color = (a["color_code"] if a else {"чёрный": "04", "черный": "04", "белый": "06"}.get(o["color"].lower(), ""))
    return {
        "id": o["row"], "tab": _board_tab(o, r, today), "city": city, "channel": o["channel"], "order_no": o["order_no"],
        "int_no": o.get("int_no", ""), "client": o.get("client", ""), "comment": o.get("comment", ""),
        "title": logic.article_name(o["article"], logic.item_line(o)), "qty": logic.qty(o),
        "width": width, "color": {"04": "black", "06": "white"}.get(color, ""), "article": o["article"],
        "added": o["added"], "ship": o["ship"], "delivery": o["delivery"],
        "sort": str(r[0]) if r else "", "end": str(r[1]) if r else "",
        "status": o["status"] or "", "address": o["address"] if city else "",
        "shipment": "" if city else o["phone"], "phone": logic.fmt_phone(o["phone"]) if city else "",
        "tel": re.sub(r"[^\d+]", "", (o["phone"] or "").split("доб")[0].split(",")[0]) if city else "",
    }


def open_orders(today: date) -> dict:
    """Все заказы для экрана «Заказы» (как в кабинете Маркета): Город / По России и вкладки
    Сегодня · Впереди · Просрочены · Доставлены · Отмены. Отгрузки по России склеивает телефон."""
    rows, closed = [], {}
    for o in sheets.read_orders():
        item = board_item(o, today)
        tab = item["tab"]
        if tab in ("done", "cancel"):
            closed.setdefault((tab, item["city"]), []).append(item)
        else:
            rows.append(item)
    for items in closed.values():  # из закрытых — только самые свежие, иначе за год экран станет неподъёмным
        items.sort(key=lambda x: (x["end"] or "", x["id"]), reverse=True)
        rows += items[:BOARD_CLOSED_MAX]
    rows.sort(key=lambda x: (x["sort"] or "9999", x["channel"], x["shipment"], x["address"], x["id"]))
    return {"rows": rows, "today": str(today), "url": sheets.sheet_url("orders")}


# Кто какие роли может выдавать и чьи телефоны убирать. Роли с доступом к табелю, премиям и суммам
# (тех. директор, ген. директор) выдаёт только администратор или ген. директор — иначе менеджер мог бы добавить
# свой второй телефон «директором» и увидеть закрытое.
BASIC_ROLES = ("courier", "prod", "keeper", "manager")


def can_assign(my_role: str, role: str) -> bool:
    if my_role == "admin":
        return True
    if my_role == "gendir":
        return role != "admin"
    return role in BASIC_ROLES


def manager_data(today: date, pay: bool = False, my_role: str = "manager") -> dict:
    orders = sheets.read_orders()
    open_ = [o for o in orders if not o["status"]]
    site_new = sum(1 for o in orders if o["channel"] == "САЙТ" and not o.get("processed"))
    links = []
    try:
        links.append({"title": "📦 Таблица остатков в Google", "url": sheets.sheet_url("stock"), "hidden": True})
    except Exception:
        log.exception("Приложение: ссылки на таблицы")
    try:
        import costs
        if pay and costs.enabled():
            links.append({"title": "💰 Расчёт доставок", "url": costs.sheet_url()})
    except ImportError:
        pass
    return {
        "links": links,
        "today": max(0, logic.today_total(orders, today) - _shipped_today(today)),
        "open": sum(logic.qty(o) for o in open_),
        "city": sum(logic.qty(o) for o in open_ if logic.is_city(o)),
        "site_new": site_new,
        "devices": [{"code": c, "name": d["name"], "role": role_of(c, d), "label": ROLE_LABELS[role_of(c, d)],
                     "fixed": c in admin_codes(), "can_remove": can_assign(my_role, role_of(c, d))}
                    for c, d in devices(force=True).items()],
        "roles": [r for r in ROLE_LABELS if can_assign(my_role, r)],
    }


def chat_delete(msg_id: int, code: str, is_admin: bool, who: str) -> dict:
    """Удаляет сообщение у всех. Своё — любой сотрудник, чужое — только администратор.
    В таблице строка остаётся (номера строк не сдвигаются), но текст и фото стираются, а в «Удалено» — кто и когда."""
    with _chat_lock:
        _chat_load()
        m = next((x for x in _chat["msgs"] if x["id"] == msg_id and not x.get("deleted")), None)
        if not m:
            raise ValueError("Сообщение уже удалено или слишком старое")
        if m["code"] != code and not is_admin:
            raise PermissionError("Удалять чужие сообщения может только администратор")
        mark = f"{_stamp()} · {who}" + (" (админ)" if m["code"] != code else "")
        photo = m.get("photo")
        m.update(deleted=True, text="", photo="")
        _chat_bump(m)

    if _pg_chat_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "UPDATE chat_messages SET message='', photo='', deleted=%s WHERE id=%s",
                    (mark, msg_id),
                )
            c.commit()
        if photo and re.fullmatch(r"[A-Za-z0-9_-]{20,40}\.(jpg|png|webp)", photo):
            try:
                (photo_dir() / photo).unlink()
            except OSError:
                pass
        return {"ok": True}

    def write():
        r = m.get("row")
        if not r:
            return log.warning("Чат: удаление не записано в таблицу — у сообщения нет строки")
        ws = _chat_ws()
        row = ws.row_values(r) + [""] * 9
        if norm_code(row[1]) != m["code"] or row[0].strip() != m["t"]:
            return log.warning("Чат: строки в таблице поменялись, удаление сообщения %s — только в приложении", r)
        ws.update(values=[[""]], range_name=f"E{r}", value_input_option="RAW")
        ws.update(values=[["", mark]], range_name=f"H{r}:I{r}", value_input_option="RAW")
    _sheet_later(write, "удаление сообщения")
    if photo and re.fullmatch(r"[A-Za-z0-9_-]{20,40}\.(jpg|png|webp)", photo):
        try:
            (photo_dir() / photo).unlink()
        except OSError:
            pass
    return {"ok": True}


PHOTO_KINDS = {b"\xff\xd8\xff": ".jpg", b"\x89PNG": ".png", b"RIFF": ".webp"}


# ------------------------------------------------------------ личные сообщения (на сервере бота, не в Google)
# Хранятся в базе SQLite на сервере. /app/shared — постоянное хранилище Bothost: переживает обновления бота.
# Без него база лежит в папке бота и пропадает при каждом «Обновить из Git».
# Переписку видят только двое в диалоге — ни администратор, ни кто-то ещё в приложении её не откроет.
import sqlite3

_dm_lock = threading.Lock()
_dm = {"db": None, "epoch": ""}


def data_dir() -> Path:
    """Постоянная папка бота. На Bothost сохраняется при «Обновить из Git» папка /app/data (так ответила поддержка),
    а /app/shared — только если включено «Общее хранилище» (Bothost сбрасывает эту галочку при обновлении).
    Остальное в папке бота (/app) при обновлении стирается."""
    import os
    d = os.getenv("DATA_DIR") or ("/app/shared/arkenstone" if Path("/app/shared").is_dir() else str(HERE / "data"))
    p = Path(d)
    p.mkdir(parents=True, exist_ok=True)
    return p


def dm_persistent() -> bool:
    d = str(data_dir())
    return d.startswith("/app/shared") or d.startswith("/app/data")


def _dm_db():
    if _dm["db"] is None:
        db = sqlite3.connect(str(data_dir() / "messages.sqlite3"), check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS dm(id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT, a TEXT, b TEXT, text TEXT,
                photo TEXT DEFAULT '', reply INTEGER DEFAULT 0, edited TEXT DEFAULT '', deleted INTEGER DEFAULT 0,
                rev INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS dm_ab ON dm(a, b);
            CREATE INDEX IF NOT EXISTS dm_rev ON dm(rev);
            CREATE TABLE IF NOT EXISTS dm_read(code TEXT, peer TEXT, last INTEGER, PRIMARY KEY(code, peer));
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS chat_read(code TEXT PRIMARY KEY, last INTEGER);
            CREATE TABLE IF NOT EXISTS feed(id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT, ts REAL, kind TEXT, no TEXT,
                channel TEXT, title TEXT, body TEXT);
            CREATE TABLE IF NOT EXISTS feed_seen(no TEXT PRIMARY KEY, state TEXT);
            CREATE TABLE IF NOT EXISTS feed_read(code TEXT PRIMARY KEY, last INTEGER);
            CREATE TABLE IF NOT EXISTS app_admins(code TEXT PRIMARY KEY, by TEXT, t TEXT);
        """)
        row = db.execute("SELECT v FROM meta WHERE k='epoch'").fetchone()
        if not row:
            db.execute("INSERT INTO meta VALUES('epoch', ?)", (secrets.token_hex(4),))
            db.commit()
            row = db.execute("SELECT v FROM meta WHERE k='epoch'").fetchone()
        _dm.update(db=db, epoch=row[0])
        if not dm_persistent():
            log.warning("Личные сообщения: %s — папка не постоянная, переписка пропадёт при обновлении", data_dir())
    return _dm["db"]


def _dm_next_rev(db) -> int:
    return (db.execute("SELECT COALESCE(MAX(rev), 0) FROM dm").fetchone()[0] or 0) + 1


def _peer(code: str, peer: str) -> dict:
    peer = norm_code(peer)
    d = devices().get(peer)
    if not peer or not d:
        raise ValueError("Сотрудник не найден")
    if peer == code:
        raise ValueError("Нельзя написать самому себе")
    return d


def _dm_public(r, code: str, names: dict, quotes: dict) -> dict:
    if r["deleted"]:
        return {"id": r["id"], "deleted": True}
    who = names.get(r["a"]) or {}
    q = None
    if r["reply"]:
        x = quotes.get(r["reply"])
        q = ({"id": r["reply"], "name": "", "text": "Сообщение удалено", "photo": False} if not x or x["deleted"] else
             {"id": x["id"], "name": (names.get(x["a"]) or {}).get("name") or "сотрудник", "text": (x["text"] or "")[:140],
              "photo": bool(x["photo"])})
    role = role_of(r["a"], who) if who else ""
    return {"id": r["id"], "t": r["t"], "name": who.get("name") or "сотрудник", "role": role,
            "label": ROLE_LABELS.get(role, ""), "text": r["text"] or "", "edited": bool(r["edited"]),
            "mine": r["a"] == code, "reply": q, "photo": r["photo"] or ""}


def _dm_read_by(db, reader: str, author: str) -> int:
    """До какого сообщения от author дочитал reader."""
    r = db.execute("SELECT last FROM dm_read WHERE code=? AND peer=?", (reader, author)).fetchone()
    return int(r[0] or 0) if r else 0


def dm_thread(code: str, peer: str, since: int, wait: bool = False, on: int = -1, rd: int = -1, seen: int = 0) -> dict:
    """Переписка двоих. since — номер последнего изменения у телефона: отдаём новые, исправленные и удалённые.
    wait — подождать до 25 сек, пока в переписке что-то не появится (мгновенная доставка)."""
    _peer(code, peer)
    peer = norm_code(peer)
    if wait and since > 0:
        def changed():
            if on >= 0 and is_online(peer) != bool(on):  # собеседник вошёл или вышел — показать сразу
                return True
            with _dm_lock:
                if rd >= 0 and _dm_read_by(_dm_db(), peer, code) != rd:  # собеседник прочитал — показать галочки
                    return True
                return (_dm_db().execute("SELECT COALESCE(MAX(rev), 0) FROM dm WHERE (a=? AND b=?) OR (a=? AND b=?)",
                                         (code, peer, peer, code)).fetchone()[0] or 0) > since
        hold_wait(code, changed)
    woke = False
    with _dm_lock:
        db = _dm_db()
        where = "((a=? AND b=?) OR (a=? AND b=?))"
        args = (code, peer, peer, code)
        if since > 0:
            rows = db.execute(f"SELECT * FROM dm WHERE {where} AND rev>? ORDER BY id", args + (since,)).fetchall()
        else:
            rows = db.execute(f"SELECT * FROM (SELECT * FROM dm WHERE {where} AND deleted=0 ORDER BY id DESC LIMIT 500) "
                              "ORDER BY id", args).fetchall()
        ids = {r["reply"] for r in rows if r["reply"]}
        quotes = {x["id"]: x for x in db.execute(
            f"SELECT * FROM dm WHERE {where} AND id IN ({','.join('?' * len(ids)) or '0'})", args + tuple(ids)).fetchall()}
        rev = db.execute(f"SELECT COALESCE(MAX(rev), 0) FROM dm WHERE {where}", args).fetchone()[0]
        last = db.execute(f"SELECT COALESCE(MAX(id), 0) FROM dm WHERE a=? AND b=?", (peer, code)).fetchone()[0]
        if last and last > _dm_read_by(db, code, peer):  # открыл переписку — всё от собеседника прочитано
            db.execute("INSERT INTO dm_read VALUES(?,?,?) ON CONFLICT(code, peer) DO UPDATE SET last=MAX(last, excluded.last)",
                       (code, peer, last))
            db.commit()
            woke = True
        read = _dm_read_by(db, peer, code)
    if woke:
        wake()  # у собеседника сразу появятся галочки «прочитано», а у меня на других экранах обнулится счётчик
        push_clear(code, "dm-" + peer)
    names = devices()
    return {"epoch": _dm["epoch"] + peer, "rev": rev, "msgs": [_dm_public(r, code, names, quotes) for r in rows],
            "peer": presence(peer), "read": read, "dm_unread": dm_unread(code),
            "all_unread": chat_unread(code, seen)["unread"] if seen >= 0 else 0}


def dm_unread(code: str) -> int:
    with _dm_lock:
        db = _dm_db()
        return db.execute("SELECT COUNT(*) FROM dm m LEFT JOIN dm_read r ON r.code=m.b AND r.peer=m.a "
                          "WHERE m.b=? AND m.deleted=0 AND m.id>COALESCE(r.last, 0)", (code,)).fetchone()[0]


def dm_dialogs(code: str, seen: int = 0) -> dict:
    """Список людей: с кем уже переписывались — сверху (по последнему сообщению), остальные — по имени."""
    with _dm_lock:
        db = _dm_db()
        last = {}
        for r in db.execute("SELECT * FROM dm WHERE (a=? OR b=?) AND deleted=0 ORDER BY id", (code, code)).fetchall():
            last[r["b"] if r["a"] == code else r["a"]] = r
        unread = {r[0]: r[1] for r in db.execute(
            "SELECT m.a, COUNT(*) FROM dm m LEFT JOIN dm_read r ON r.code=m.b AND r.peer=m.a "
            "WHERE m.b=? AND m.deleted=0 AND m.id>COALESCE(r.last, 0) GROUP BY m.a", (code,)).fetchall()}
    people = []
    for c, d in devices().items():
        if c == code:
            continue
        m = last.get(c)
        role = role_of(c, d)
        people.append({"code": c, "name": d["name"] or "без имени", "label": ROLE_LABELS.get(role, ""), **presence(c),
                       "last": ({"t": m["t"], "id": m["id"], "mine": m["a"] == code,
                                 "text": ("📷 " if m["photo"] else "") + ((m["text"] or "") if m["text"] else ("Фото" if m["photo"] else ""))[:80]}
                                if m else None),
                       "unread": unread.get(c, 0)})
    people.sort(key=lambda p: (p["last"] is None, -(p["last"]["id"] if p["last"] else 0), not p["online"], p["name"].lower()))
    return {"people": people, "persistent": dm_persistent(), "general": chat_unread(code, seen)}


def dm_send(code: str, me: dict, peer: str, text: str, reply: int = 0, photo: str = "") -> dict:
    _peer(code, peer)
    peer = norm_code(peer)
    text = _clean(text, empty_ok=bool(photo))
    with _dm_lock:
        db = _dm_db()
        if reply and not db.execute("SELECT 1 FROM dm WHERE id=? AND ((a=? AND b=?) OR (a=? AND b=?))",
                                    (reply, code, peer, peer, code)).fetchone():
            reply = 0
        cur = db.execute("INSERT INTO dm(t, a, b, text, photo, reply, rev) VALUES(?,?,?,?,?,?,?)",
                         (_stamp(), code, peer, text, photo, reply or 0, _dm_next_rev(db)))
        db.commit()
        new_id = cur.lastrowid
    wake()
    body = (("📷 " if photo else "") + (text or ("Фото" if photo else ""))).strip()
    push_safe("dm", f"✉️ {me['name'] or 'Сотрудник'}", body, {peer}, "dm-" + code, group="dm-" + code)  # личное приходит всегда, даже если общий чат выключен
    return {"ok": True, "id": new_id}


def dm_edit(code: str, msg_id: int, text: str) -> dict:
    with _dm_lock:
        db = _dm_db()
        r = db.execute("SELECT * FROM dm WHERE id=? AND deleted=0", (msg_id,)).fetchone()
        if not r:
            raise ValueError("Сообщение удалено")
        if r["a"] != code:
            raise ValueError("Можно менять только свои сообщения")
        text = _clean(text, empty_ok=bool(r["photo"]))
        db.execute("UPDATE dm SET text=?, edited=?, rev=? WHERE id=?", (text, _stamp(), _dm_next_rev(db), msg_id))
        db.commit()
    wake()
    return {"ok": True}


def dm_delete(code: str, msg_id: int) -> dict:
    """Удалить своё сообщение у обоих. Чужое удалить нельзя никому, даже администратору."""
    with _dm_lock:
        db = _dm_db()
        r = db.execute("SELECT * FROM dm WHERE id=? AND deleted=0", (msg_id,)).fetchone()
        if not r:
            raise ValueError("Сообщение уже удалено")
        if r["a"] != code:
            raise ValueError("Удалять можно только свои сообщения")
        db.execute("UPDATE dm SET text='', photo='', deleted=1, rev=? WHERE id=?", (_dm_next_rev(db), msg_id))
        db.commit()
        photo = r["photo"]
    wake()
    if photo and re.fullmatch(r"[A-Za-z0-9_-]{20,40}\.(jpg|png|webp)", photo):
        try:
            (photo_dir() / photo).unlink()
        except OSError:
            pass
    return {"ok": True}


# ------------------------------------------------------------ колокольчик: новые заказы и отмены
# Сервер сам сверяет таблицу заказов: появился номер, которого раньше не было, — «новый заказ»;
# все строки заказа стали «Отмена…» или «Возврат…» — «отмена». Так в ленту попадает всё: Маркет, Озон, PDF
# и то, что менеджер вписал или отменил руками. Площадки и загрузка PDF дёргают сверку сразу (sheets.order_hooks),
# остальное ловится проверкой раз в FEED_EVERY секунд. Лента и «что уже было» хранятся в базе на сервере.
FEED_EVERY = 45
FEED_KEEP_DAYS = 30
_feed = {"why": {}, "kick": threading.Event()}
_feed_lock = threading.Lock()


def _feed_key(no: str) -> str:
    return (no or "").split("#")[0].strip()


def _feed_state(rows: list) -> str:
    st = [(o["status"] or "").strip().lower() for o in rows]
    if st and all(x.startswith(("отмен", "возврат")) for x in st):
        return "cancel"
    if st and all(st):
        return "done"
    return "open"


def _feed_items(rows: list) -> str:
    c: dict = {}
    for o in rows:
        line = logic.item_line(o)
        c[line] = c.get(line, 0) + logic.qty(o)
    return ", ".join(f"{k}{f' ×{n}' if n > 1 else ''}" for k, n in c.items())


def feed_scan(force: bool = False) -> int:
    """Сверка таблицы заказов с тем, что сервер видел в прошлый раз. Возвращает, сколько событий добавлено."""
    rows = sheets.read_orders(force=force)
    by: dict = {}
    for o in rows:
        k = _feed_key(o["order_no"])
        if k:
            by.setdefault(k, []).append(o)
    events = []
    with _feed_lock:
        with _dm_lock:
            db = _dm_db()
            seen = dict(db.execute("SELECT no, state FROM feed_seen").fetchall())
            first = not seen and not db.execute("SELECT 1 FROM meta WHERE k='feed_base'").fetchone()
            upd = []
            for k, group in by.items():
                st, prev = _feed_state(group), seen.get(k)
                if st == prev:
                    continue
                upd.append((k, st))
                if first:
                    continue  # самый первый запуск: запоминаем таблицу как есть, старые заказы «новыми» не считаем
                o = group[0]
                items = _feed_items(group)
                where = logic.short(o["address"], 40) if logic.is_city(o) else (o["phone"] and f"отгрузка {o['phone']}") or ""
                if prev is None and st != "cancel":
                    events.append(("new", k, o["channel"], f"Новый заказ · {o['channel'] or 'без площадки'}",
                                   " · ".join(x for x in (f"№ {k}", items, where) if x)))
                elif st == "cancel" and prev is not None:
                    ret = all((x["status"] or "").strip().lower().startswith("возврат") for x in group)
                    why = _feed["why"].pop(k, "")
                    events.append(("return" if ret else "cancel", k, o["channel"],
                                   f"{'Возврат' if ret else 'Отмена'} · {o['channel'] or 'без площадки'}",
                                   " · ".join(x for x in (f"№ {k}", items, why or where) if x)))
            if upd:
                db.executemany("INSERT INTO feed_seen VALUES(?,?) ON CONFLICT(no) DO UPDATE SET state=excluded.state", upd)
            if first:
                db.execute("INSERT OR REPLACE INTO meta VALUES('feed_base', ?)", (_stamp(),))
            now = time.time()
            for kind, k, ch, title, body in events:
                db.execute("INSERT INTO feed(t, ts, kind, no, channel, title, body) VALUES(?,?,?,?,?,?,?)",
                           (_stamp(), now, kind, k, ch or "", title[:120], body[:300]))
            db.execute("DELETE FROM feed WHERE ts < ?", (now - FEED_KEEP_DAYS * 86400,))
            db.commit()
    if events:
        log.info("Колокольчик: %s", "; ".join(f"{e[0]} {e[1]}" for e in events))
        wake()  # открытые приложения сразу увидят число на колокольчике
    return len(events)


def _feed_hook(kind: str, data) -> None:
    """Площадка сообщила об отмене или добавили заказы — сверяем сразу, не дожидаясь проверки по таймеру."""
    if kind == "cancel":
        for r, why in data:
            _feed["why"][_feed_key(r["order_no"])] = str(why or "")[:120]
    _feed["kick"].set()


def _feed_loop() -> None:
    time.sleep(20)  # сначала даём прогреться экранам
    while True:
        try:
            feed_scan()
        except Exception as e:
            if "429" in str(e):
                log.warning("Колокольчик: лимит Google, сверю позже")
            else:
                log.exception("Колокольчик: не смог сверить таблицу заказов")
        _feed["kick"].wait(FEED_EVERY)
        if _feed["kick"].is_set():
            _feed["kick"].clear()
            time.sleep(1)


def _feed_last_read(db, code: str) -> int:
    r = db.execute("SELECT last FROM feed_read WHERE code=?", (code,)).fetchone()
    if r:
        return int(r[0] or 0)
    # новый телефон: непрочитанными считаем только события последних суток, а не весь месяц
    last = db.execute("SELECT COALESCE(MAX(id), 0) FROM feed WHERE ts < ?", (time.time() - 86400,)).fetchone()[0] or 0
    db.execute("INSERT OR IGNORE INTO feed_read VALUES(?,?)", (code, last))
    db.commit()
    return last


def feed_unread(code: str) -> int:
    with _dm_lock:
        db = _dm_db()
        return db.execute("SELECT COUNT(*) FROM feed WHERE id > ?", (_feed_last_read(db, code),)).fetchone()[0]


def feed_list(code: str, tabs: list, today: date) -> dict:
    with _dm_lock:
        db = _dm_db()
        last = _feed_last_read(db, code)
        evs = [dict(r) for r in db.execute("SELECT id, t, kind, no, channel, title, body FROM feed ORDER BY id DESC LIMIT 150")]
    by: dict = {}
    for o in sheets.read_orders():
        by.setdefault(_feed_key(o["order_no"]), []).append(o)
    private = not ({"courier", "manager"} & set(tabs))  # адрес и телефон клиента — только курьеру и менеджерам
    for e in evs:
        group = by.get(e["no"])
        item = board_item(group[0], today) if group else None
        if item and private:
            item.update(address="", phone="", tel="")
        if item:
            item["qty"] = sum(logic.qty(o) for o in group)
        e["item"] = item
        e["new"] = e["id"] > last
    return {"events": evs, "last": last}


def feed_mark(code: str, upto: int) -> dict:
    with _dm_lock:
        db = _dm_db()
        top = db.execute("SELECT COALESCE(MAX(id), 0) FROM feed").fetchone()[0] or 0
        upto = max(0, min(upto, top))
        _feed_last_read(db, code)
        db.execute("UPDATE feed_read SET last=MAX(last, ?) WHERE code=?", (upto, code))
        db.commit()
    wake()  # на других экранах этого телефона число на колокольчике погаснет сразу
    push_clear(code, "orders")
    return {"ok": True}


def chat_photo(token: str, data: bytes, caption: str, reply: int, peer: str = "") -> tuple:
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token or ""):
        return 400, {"error": "Нет ключа телефона"}
    code = code_for(token)
    me = devices().get(code)
    if not me:
        return 403, {"error": "Телефон не добавлен"}
    ext = next((e for sig, e in PHOTO_KINDS.items() if data.startswith(sig)), None)
    if not ext or (ext == ".webp" and data[8:12] != b"WEBP"):
        return 400, {"error": "Это не фото (нужен JPG, PNG или WEBP)"}
    name = secrets.token_urlsafe(18) + ext  # длинное случайное имя: по ссылке фото не подобрать
    if peer:
        try:
            _peer(code, peer)
        except ValueError as e:
            return 400, {"error": str(e)}
    (photo_dir() / name).write_bytes(data)
    try:
        if peer:
            return 200, dm_send(code, me, peer, caption, reply, name)
        return 200, chat_send(caption, {**me, "role": role_of(code, me)}, code, reply, name)
    except ValueError as e:
        return 400, {"error": str(e)}


# ------------------------------------------------------------ уведомления на телефон (APK)
# Как это устроено:
#  • Событие (новый заказ, сообщение в чате, ответ, отчёт табеля) кладётся в очередь «входящих» нужных телефонов.
#  • Телефонам с Firebase сразу отправляется push — приходит за секунды, даже если приложение закрыто.
#  • Запасной путь для всех: APK раз в 15 минут сам забирает свои входящие (/api/push/inbox) — так уведомления
#    доходят и до телефонов без сервисов Google. Номер события растёт со временем, повтора не будет.
# Firebase включается переменной FIREBASE_CREDENTIALS_JSON на Bothost (ключ сервисного аккаунта Firebase).
PUSH_TAB = "Уведомления"
PUSH_HEADERS = ["Код", "Имя", "Firebase", "Чат", "Обновлено"]
PUSH_KEEP_SEC = 2 * 24 * 3600
_push = {"loaded": False, "devs": {}, "events": [], "seq": 0, "fcm": {"creds": None, "project": "", "off": False}}
_push_lock = threading.Lock()


def _push_ws():
    return sheets._tab(PUSH_TAB, PUSH_HEADERS)


def _push_load() -> None:
    if _push["loaded"]:
        return
    devs = {}
    for i, v in enumerate(_push_ws().get_all_values()[1:], start=2):
        v = list(v) + [""] * 5
        c = norm_code(v[0])
        if c:
            devs[c] = {"fcm": v[2].strip(), "chat": v[3].strip().lower() != "выкл", "row": i}
    _push.update(loaded=True, devs=devs)


def _push_save(code: str) -> None:
    d = _push["devs"][code]
    name = (devices().get(code) or {}).get("name", "")
    row = [code, name, d["fcm"], "вкл" if d["chat"] else "выкл", _stamp()]
    ws = _push_ws()
    if d.get("row"):
        ws.update(values=[row], range_name=f"A{d['row']}:E{d['row']}", value_input_option="RAW")
    else:
        res = ws.append_row(row, value_input_option="RAW")
        hit = re.search(r"!A(\d+)", str(((res or {}).get("updates") or {}).get("updatedRange") or ""))
        d["row"] = int(hit.group(1)) if hit else 0


def push_register(code: str, fcm: str = None, chat: bool = None) -> dict:
    with _push_lock:
        _push_load()
        d = _push["devs"].setdefault(code, {"fcm": "", "chat": True, "row": 0})
        changed = not d.get("row")
        if fcm is not None and fcm != d["fcm"]:
            d["fcm"], changed = fcm[:400], True
        if chat is not None and chat != d["chat"]:
            d["chat"], changed = bool(chat), True
        if changed:
            _push_save(code)
        return {"ok": True, "chat": d["chat"], "firebase": bool(d["fcm"]), "server_push": fcm_enabled()}


def push_inbox(code: str, after: int) -> dict:
    with _push_lock:
        evs = [e for e in _push["events"] if code in e["codes"] and e["id"] > after]
        last = _push["seq"]
    if after <= 0:  # первый запрос после установки: старое не показываем, только запоминаем, с какого места ждать
        evs = []
    return {"last": last, "events": [{k: e.get(k, "") for k in ("id", "kind", "title", "body", "tab", "group")} for e in evs[-20:]]}


def _codes(roles=None, skip=None) -> set:
    """Коды телефонов по ролям (с учётом администраторов). roles=None — все."""
    out = set()
    for c, d in devices().items():
        if c == skip:
            continue
        if roles is None or role_of(c, d) in roles:
            out.add(c)
    return out


def push_group(kind: str, tab: str = "") -> str:
    """Группа уведомления: в шторке телефона одна карточка на группу (личка с человеком, общий чат, заказы…),
    новые сообщения складываются в неё, а прочитанное приложение убирает всю группу сразу."""
    return kind + (":" + tab if tab else "")


def push_event(kind: str, title: str, body: str, codes: set, tab: str = "", group: str = "") -> None:
    if not codes:
        return
    with _push_lock:
        _push["seq"] = max(int(time.time() * 1000), _push["seq"] + 1)
        ev = {"id": _push["seq"], "kind": kind, "title": title[:120], "body": body[:400], "tab": tab,
              "group": group or push_group(kind, tab), "codes": set(codes), "t": time.time()}
        _push_pending.update((c, ev["group"]) for c in codes)
        _push["events"].append(ev)
        cut = time.time() - PUSH_KEEP_SEC
        _push["events"] = [e for e in _push["events"] if e["t"] > cut][-500:]
    if fcm_enabled():
        threading.Thread(target=_fcm_send_all, args=(ev,), daemon=True).start()


_push_pending: set = set()  # (телефон, группа), куда ушло уведомление и его ещё не убрали


def push_clear(code: str, group: str) -> None:
    """Человек прочитал переписку (или заказы) — просим его телефон убрать эти уведомления из шторки.
    Нужен, когда прочитали не в этом приложении (например, в браузере). Старые APK такое сообщение пропускают."""
    with _push_lock:
        if (code, group) not in _push_pending:  # уведомлений этой группы человеку не было — убирать нечего
            return
        _push_pending.discard((code, group))
        tok = (_push["devs"].get(code) or {}).get("fcm") if fcm_enabled() else None
    if not tok:
        return

    def send():
        import requests
        try:
            url = f"https://fcm.googleapis.com/v1/projects/{_push['fcm']['project']}/messages:send"
            requests.post(url, timeout=15, headers={"Authorization": "Bearer " + _fcm_token()},
                          json={"message": {"token": tok, "data": {"clear": group}, "android": {"priority": "NORMAL", "ttl": "3600s"}}})
        except Exception as e:
            log.warning("Уведомления: не смог попросить телефон убрать прочитанное: %s", e)
    threading.Thread(target=send, daemon=True).start()


def push_safe(*a, **k) -> None:
    """То же, что push_event, но никогда не роняет основное действие (отправку сообщения, запись заказа)."""
    try:
        push_event(*a, **k)
    except Exception:
        log.exception("Уведомления: не смог поставить событие")


def push_delivery(head: str, body: str) -> None:
    """Курьер отметил «Доставлен» — уведомление на телефоны менеджеров (только менеджеров)."""
    push_safe("delivery", head, body, _codes({"manager"}), "manager", group="delivery")


_DONE_RE = re.compile(r"достав\w*\s+(\d{1,2})\.(\d{1,2})(?:\s+(\d{1,2}:\d{2}))?", re.I)


def deliveries_today(today: date) -> dict:
    """Раздел «Доставки» у менеджера: только сегодняшний день — что уже доставлено и что ещё нет."""
    done, todo = [], []
    for o in sheets.read_orders():
        item = board_item(o, today)
        if item["tab"] == "done":
            m = _DONE_RE.search(o["status"] or "")
            if m and int(m.group(1)) == today.day and int(m.group(2)) == today.month:
                item["at"] = m.group(3) or ""
                done.append(item)
        elif item["tab"] == "today":
            todo.append(item)
    done.sort(key=lambda x: x["at"] or "", reverse=True)
    todo.sort(key=lambda x: (not x["city"], x["channel"], x["shipment"], x["address"], x["id"]))
    return {"done": done, "todo": todo, "today": str(today)}


def push_order_text(text: str) -> None:
    """Вызывается из рассылки бота: уведомления о новых заказах получают все роли."""
    t = (text or "").strip()
    if not t.startswith(("🛒", "🆕", "❌")):  # новые заказы и отмены с площадок
        return
    head, _, rest = t.partition("\n")
    push_safe("orders", head, rest.strip() or head, _codes(), "bell", group="orders")  # нажали — открывается колокольчик


# ---------- Firebase Cloud Messaging (HTTP v1)
def fcm_enabled() -> bool:
    if _push["fcm"]["off"]:
        return False
    if _push["fcm"]["creds"] is None:
        import os
        raw = os.getenv("FIREBASE_CREDENTIALS_JSON", "").strip()
        if not raw:
            _push["fcm"]["off"] = True
            return False
        try:
            if not raw.startswith("{"):
                raw = base64.b64decode(raw).decode("utf-8")
            info = json.loads(raw)
            from google.oauth2 import service_account
            _push["fcm"]["creds"] = service_account.Credentials.from_service_account_info(
                info, scopes=["https://www.googleapis.com/auth/firebase.messaging"])
            _push["fcm"]["project"] = info["project_id"]
            log.info("Уведомления: Firebase подключён (проект %s)", info["project_id"])
        except Exception:
            log.exception("Уведомления: не смог прочитать FIREBASE_CREDENTIALS_JSON — push выключен, работает запасная проверка")
            _push["fcm"]["off"] = True
            return False
    return True


def _fcm_token() -> str:
    creds = _push["fcm"]["creds"]
    if not creds.valid:
        from google.auth.transport.requests import Request
        creds.refresh(Request())
    return creds.token


def _fcm_send_all(ev: dict) -> None:
    import requests
    with _push_lock:
        targets = [(c, _push["devs"][c]["fcm"]) for c in ev["codes"]
                   if c in _push["devs"] and _push["devs"][c]["fcm"]]
    if not targets:
        return
    try:
        auth = {"Authorization": "Bearer " + _fcm_token()}
    except Exception:
        log.exception("Уведомления: Firebase не выдал ключ доступа")
        return
    url = f"https://fcm.googleapis.com/v1/projects/{_push['fcm']['project']}/messages:send"
    data = {"id": str(ev["id"]), "kind": ev["kind"], "title": ev["title"], "body": ev["body"], "tab": ev["tab"],
            "group": ev.get("group", "")}
    dead = []
    for code, tok in targets:
        # Только данные, без блока notification: показывает уведомление само приложение. Так оно помнит,
        # что уже показало, и запасная проверка раз в 15 минут не покажет то же самое второй раз.
        msg = {"message": {"token": tok, "data": data, "android": {"priority": "HIGH", "ttl": "86400s"}}}
        try:
            r = requests.post(url, json=msg, headers=auth, timeout=15)
            if r.status_code in (400, 404) and ("UNREGISTERED" in r.text or "INVALID_ARGUMENT" in r.text and "token" in r.text):
                dead.append(code)
            elif r.status_code >= 300:
                log.warning("Уведомления: Firebase ответил %s: %s", r.status_code, r.text[:200])
        except Exception as e:
            log.warning("Уведомления: Firebase недоступен: %s", e)
    for code in dead:  # приложение удалили или переустановили — старый адрес больше не нужен
        try:
            push_register(code, fcm="")
        except Exception:
            pass


# ------------------------------------------------------------ обновления APK
# Новая версия приложения — это новый выпуск (Release) на GitHub, его собирает сборщик из ветки android.
# Сервер узнаёт о нём сам: приложение спрашивает /app/version и предлагает «Обновить», а раз в 30 минут
# сервер проверяет GitHub и, если вышла новая версия, присылает всем уведомление.
APP_REPO = "s1ove1788-lab/aRKENSTONE-BOT"
_app_ver = {"t": 0.0, "data": None}


def app_version(force: bool = False):
    """{"code": 6, "version": "1.6", "url": "...apk", "notes": "..."} или None, если GitHub недоступен."""
    import os
    if not force and _app_ver["data"] and time.time() - _app_ver["t"] < 600:
        return _app_ver["data"]
    import requests
    repo = os.getenv("APP_REPO", APP_REPO)
    try:
        r = requests.get(f"https://api.github.com/repos/{repo}/releases/latest", timeout=15,
                         headers={"Accept": "application/vnd.github+json", "User-Agent": "arkenstone-bot"})
        r.raise_for_status()
        j = r.json()
        tag = j.get("tag_name") or ""
        body = (j.get("body") or "").strip()
        apk = next((a for a in j.get("assets") or [] if a.get("name", "").endswith(".apk")), None)
        # Новый формат: тег app-v1.0.5, внутренний номер сборки — строкой «Сборка: 13» в описании.
        # Старый формат: тег app-v1.8, номер сборки — последнее число в теге.
        new = re.fullmatch(r"app-v(\d+\.\d+\.\d+)", tag)
        old = re.fullmatch(r"app-v1\.(\d+)", tag)
        code_hit = re.search(r"Сборка:\s*(\d+)", body)
        if apk and (new and code_hit or old):
            notes = body.split("Что нового:", 1)[1] if "Что нового:" in body else ""  # пишет сборщик из описания изменения
            _app_ver["data"] = {"code": int(code_hit.group(1)) if new else int(old.group(1)),
                                "version": new.group(1) if new else f"1.{old.group(1)}",
                                "url": apk["browser_download_url"], "notes": notes.strip()[:600]}
            _app_ver["t"] = time.time()
    except Exception as e:
        log.warning("Обновления: не смог узнать версию на GitHub: %s", e)
        _app_ver["t"] = time.time() - 480  # повторим через пару минут
    return _app_ver["data"]


def _update_watch() -> None:
    """Раз в 30 минут: вышла новая версия — уведомление всем. Какую уже объявляли, помним в «Настройках»."""
    time.sleep(90)  # дать боту спокойно запуститься
    while True:
        try:
            v = app_version(force=True)
            if v:
                last = _int(sheets.get_setting("app_version_announced", max_age=0), 0)
                if v["code"] > last:
                    if last:  # при самом первом запуске только запоминаем, без уведомления
                        push_safe("update", f"⬆️ Новая версия Arkenstone {v['version']}",
                                  (v["notes"] or "Откройте приложение и нажмите «Обновить»")[:300], _codes(), "")
                        log.info("Обновления: разослал уведомление о версии %s", v["version"])
                    sheets.set_setting("app_version_announced", str(v["code"]))
        except Exception:
            log.exception("Обновления: проверка версии")
        time.sleep(1800)


# ------------------------------------------------------------ табель цеха (тех. директор)
# «Работники цеха» — люди, которым ведут учёт часов. Им не нужно приложение: тех. директор заводит их вручную.
# «Табель» — по строке на человека и день: сколько часов отработал.
# «Отчёты табеля» — итоги за период, которые тех. директор отправил ген. директору (снимок на момент отправки).
WORKERS_TAB = "Работники цеха"
WORKERS_HEADERS = ["ID", "Имя", "Участок", "Добавлен", "Кто добавил", "Статус", "Ставка ₽/ч", "За кровать ₽"]
TABEL_TAB = "Табель"
TABEL_HEADERS = ["Дата", "ID", "Имя", "Часы", "Кто внёс", "Изменено", "Кровати"]
BONUS_TAB = "Премии"
BONUS_HEADERS = ["Номер", "Предложено", "Кто предложил", "ID сотрудника", "Сотрудник", "Сумма ₽", "За что",
                 "Статус", "Решение", "Кто решил", "Комментарий", "Код телефона"]
BONUS_WAIT, BONUS_OK, BONUS_NO = "На согласовании", "Согласовано", "Отклонено"
PAINT_WORDS = ("покрас", "маляр", "окрас", "краск")
REPORTS_TAB = "Отчёты табеля"
REPORTS_HEADERS = ["Отправлено", "Кто отправил", "С", "По", "Всего часов", "Данные", "Ставка ₽/ч", "К выплате ₽"]
# «Подотчёт» — на что тех. директор потратил выданные под отчёт деньги: по строке на покупку.
# «Отчёты подотчёта» — траты за период, отправленные ген. директору (снимок на момент отправки).
ADV_TAB = "Подотчёт"
ADV_HEADERS = ["ID", "Дата", "Наименование", "Количество", "Сумма ₽", "Кто внёс", "Внесено", "Отправлено", "Чей подотчёт"]
ADV_REPORTS_TAB = "Отчёты подотчёта"
ADV_REPORTS_HEADERS = ["Отправлено", "Кто отправил", "С", "По", "Сумма ₽", "Данные", "Чей подотчёт"]
# «Выдано под отчёт» — сколько денег выдали тех. директору. Остаток на руках = всё выданное − все траты.
ADV_ISSUED_TAB = "Выдано под отчёт"
ADV_ISSUED_HEADERS = ["ID", "Дата", "Сумма ₽", "Комментарий", "Кто внёс", "Внесено", "Чей подотчёт"]
# Подотчёт ведётся отдельно на двоих: тех. директор и начальник производства. Пустое значение в старых строках = тех. директор.
HOLDERS = {"tech": "Тех. директор (Николай)", "prod": "Начальник производства (Валерий)"}
HOLDER_SHORT = {"tech": "Тех. директор", "prod": "Начальник производства"}
# «Промежуточные отчёты» — тех. директор считает табель с деньгами за любой период для себя: никуда не
# отправляется, видит только тот, кто сделал, и администратор. Ген. директору не показываются.
DRAFT_TAB = "Промежуточные отчёты"
DRAFT_HEADERS = ["Сохранён", "Кто", "С", "По", "Всего часов", "К выплате ₽", "Данные", "Код телефона"]
DEFAULT_RATE = 625      # ₽ за час, пока ген. директор не поставил другую ставку в приложении
DEFAULT_BED_RATE = 300  # ₽ маляру за покрашенную кровать


# ------------------------------------------------------------ отдельная таблица табеля
# Табель, работники, премии, отчёты с суммами и ставки — в своей Google Таблице, которую видят только
# администратор и тех. директор. Пока её не подключили — листы живут в общей таблице, как раньше.
# Код таблицы: переменная TABEL_SHEET_ID на Bothost или «tabel_sheet_id» на листе «Настройки» (ставит перенос).
RATES_TAB = "Ставки"
RATES_HEADERS = ["Ключ", "Значение"]
TABEL_BOOK_TABS = [(WORKERS_TAB, WORKERS_HEADERS), (TABEL_TAB, TABEL_HEADERS), (BONUS_TAB, BONUS_HEADERS),
                   (REPORTS_TAB, REPORTS_HEADERS), (ADV_TAB, ADV_HEADERS), (ADV_REPORTS_TAB, ADV_REPORTS_HEADERS),
                   (ADV_ISSUED_TAB, ADV_ISSUED_HEADERS), (DRAFT_TAB, DRAFT_HEADERS)]
_tb = {"id": "", "book": None, "tabs": {}}
_tb_lock = threading.Lock()


def tabel_book_id() -> str:
    import os
    return os.getenv("TABEL_SHEET_ID", "").strip() or sheets.get_setting("tabel_sheet_id")


def tabel_book_url() -> str:
    sid = tabel_book_id()
    return f"https://docs.google.com/spreadsheets/d/{sid}/edit" if sid else ""


def _tt(title: str, headers: list):
    """Лист табеля: из отдельной таблицы, если она подключена, иначе из общей."""
    sid = tabel_book_id()
    if not sid:
        return sheets._tab(title, headers)
    with _tb_lock:
        if _tb["id"] != sid:
            _tb.update(id=sid, book=None, tabs={})
        ws = _tb["tabs"].get(title)
        if ws is None:
            if _tb["book"] is None:
                _tb["book"] = sheets.get_client().open_by_key(sid)
                _tb["have"] = None
            if _tb.get("have") is None:  # список листов читаем один раз, а не по запросу на каждый лист — бережём лимит Google
                _tb["have"] = {w.title: w for w in _tb["book"].worksheets()}
            raw = _tb["have"].get(title)
            if raw is None:
                raw = _tb["have"][title] = _tb["book"].add_worksheet(title=title, rows=200, cols=max(len(headers), 4))
            sheets._ensure_header(raw, headers)
            # свой кэш, не общий: фоновое пакетное чтение общей таблицы ищет листы по названию в ней
            ws = _tb["tabs"][title] = sheets._CachedSheet(raw)
    return ws


def _get_rate_raw(key: str) -> str:
    if not tabel_book_id():
        return sheets.get_setting(key)
    for v in _tt(RATES_TAB, RATES_HEADERS).get_all_values()[1:]:
        if v and v[0].strip() == key:
            return v[1].strip() if len(v) > 1 else ""
    return ""


def _set_rate_raw(key: str, value: str) -> None:
    if not tabel_book_id():
        return sheets.set_setting(key, value)
    ws = _tt(RATES_TAB, RATES_HEADERS)
    rows = ws.get_all_values(fresh=True)
    for i, v in enumerate(rows[1:], start=2):
        if v and v[0].strip() == key:
            ws.update(values=[[value]], range_name=f"B{i}", value_input_option="RAW")
            return
    ws.append_row([key, value], value_input_option="RAW")


def bot_email() -> str:
    """Почта служебного аккаунта бота: её добавляют редактором в таблицу. Берём прямо из ключа Google."""
    try:
        raw = config.CREDS_JSON
        if raw:
            if not raw.startswith("{"):
                raw = base64.b64decode(raw).decode("utf-8")
            return json.loads(raw).get("client_email", "")
        return json.loads(Path(config.CREDS_FILE).read_text(encoding="utf-8")).get("client_email", "")
    except Exception:
        try:
            import costs
            return costs.bot_email()
        except Exception:
            return ""


def tabel_move(sid: str, who: str) -> dict:
    """Переносит листы табеля и ставки из общей таблицы в отдельную (sid).
    Порядок: копируем → перечитываем и сверяем → включаем новую таблицу → только потом убираем листы из общей.
    Если что-то пошло не так до включения, общая таблица остаётся нетронутой."""
    import gspread
    if tabel_book_id():
        raise ValueError("Табель уже в отдельной таблице")
    no_access = (f"У бота нет доступа к этой таблице. Откройте её, нажмите «Настройки доступа» и добавьте "
                 f"{bot_email() or 'почту бота'} с ролью «Редактор», затем нажмите «Подключить» ещё раз")
    try:
        new = sheets.get_client().open_by_key(sid)
    except (PermissionError, gspread.SpreadsheetNotFound):  # gspread так сообщает «нет доступа» / «не найдена»
        raise ValueError(no_access)
    except gspread.exceptions.APIError as e:
        if "403" in str(e) or "404" in str(e) or "PERMISSION" in str(e).upper():
            raise ValueError(no_access)
        raise
    have = {w.title: w for w in new.worksheets()}
    for title, _ in TABEL_BOOK_TABS + [(RATES_TAB, RATES_HEADERS)]:
        if title in have and len([r for r in have[title].get_all_values() if any(c.strip() for c in r)]) > 1:
            raise ValueError(f"В новой таблице уже есть лист «{title}» с данными. Нужна пустая таблица")
    book = sheets.get_book()
    moved, old_sheets = {}, []
    for title, headers in TABEL_BOOK_TABS:
        try:
            old = sheets._find_ws(book, title)
            vals = old.get_all_values()
            old_sheets.append(old)
        except gspread.WorksheetNotFound:
            vals = []
        vals = vals if vals and any(c.strip() for c in vals[0]) else [headers]
        width = max(len(r) for r in vals)
        vals = [list(r) + [""] * (width - len(r)) for r in vals]
        ws = have.get(title) or new.add_worksheet(title=title, rows=max(200, len(vals) + 50), cols=max(width, 4))
        if ws.row_count < len(vals):
            ws.add_rows(len(vals) - ws.row_count + 50)
        if ws.col_count < width:
            ws.add_cols(width - ws.col_count)
        ws.update(values=vals, range_name="A1", value_input_option="RAW")
        back = ws.get_all_values()
        strip = lambda rows: [[c for c in r] for r in rows if any(c.strip() for c in r)]
        if [r[:width] + [""] * (width - len(r[:width])) for r in strip(back)] != strip(vals):
            raise ValueError(f"Лист «{title}» скопировался не полностью, перенос остановлен. Общая таблица не тронута")
        moved[title] = len(vals) - 1
    rates = [[k, sheets.get_setting(k, max_age=0)] for k in ("hour_rate", "bed_rate")]
    rws = have.get(RATES_TAB) or new.add_worksheet(title=RATES_TAB, rows=20, cols=2)
    rws.update(values=[RATES_HEADERS] + [r for r in rates if r[1]], range_name="A1", value_input_option="RAW")
    # пустой «Лист1», который Google создаёт сам, убираем, если он пустой
    for w in new.worksheets():
        if w.title not in moved and w.title != RATES_TAB and not any(any(c.strip() for c in r) for r in w.get_all_values()):
            try:
                new.del_worksheet(w)
            except Exception:
                pass
    # включаем новую таблицу, затем убираем листы и ставки из общей
    sheets.set_setting("tabel_sheet_id", sid)
    with _tb_lock:
        _tb.update(id="", book=None, tabs={})
    for old in old_sheets:
        try:
            book.del_worksheet(old)
        except Exception:
            log.exception("Табель: не смог убрать лист «%s» из общей таблицы", old.title)
        sheets._tabs.pop(old.title, None)
        sheets._ws_map["t"] = 0.0
    for k, v in rates:
        if v:
            sheets.set_setting(k, "")
    log.info("Табель перенесён в отдельную таблицу (%s): %s", who, moved)
    return {"ok": True, "url": tabel_book_url(), "moved": moved}


def tabel_create(emails: list, who: str) -> dict:
    """Бот сам создаёт таблицу, открывает её указанным почтам (редакторы) и переносит туда табель."""
    emails = [e.strip() for e in emails if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e.strip())]
    if not emails:
        raise ValueError("Впишите почту Google, которой открыть таблицу")
    try:
        book = sheets.get_client().create("Табель цеха — Arkenstone")
    except Exception as e:
        log.warning("Табель: бот не смог создать таблицу: %s", e)
        raise ValueError("Google не дал боту создать таблицу. Создайте пустую таблицу сами и подключите её "
                         "вторым способом")
    for e in emails:
        book.share(e, perm_type="user", role="writer", notify=True)
    return tabel_move(book.id, who)


def _rate(key: str, default: float) -> float:
    try:
        r = float(str(_get_rate_raw(key) or "").replace(",", ".").strip() or default)
        return r if 0 <= r < 100000 else default
    except (TypeError, ValueError):
        return default


def hour_rate() -> float:
    """Ставка за час: из «Настроек» (hour_rate), иначе 625 ₽."""
    return _rate("hour_rate", DEFAULT_RATE)


def bed_rate() -> float:
    """Маляру за покрашенную кровать: из «Настроек» (bed_rate), иначе 300 ₽."""
    return _rate("bed_rate", DEFAULT_BED_RATE)


def is_painter(area: str) -> bool:
    a = (area or "").lower()
    return any(w in a for w in PAINT_WORDS)


def _money(hours, rate) -> int:
    """Рубли с округлением как в бухгалтерии: 14 062,5 → 14 063 (round в Python округлил бы к чётному)."""
    from decimal import ROUND_HALF_UP, Decimal
    return int((Decimal(str(hours or 0)) * Decimal(str(rate))).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def with_pay(summ: dict, rate: float, brate: float = None, personal: dict = None) -> dict:
    """Деньги за работу: часы × ставка + кровати × ставка за кровать (у маляров) + доплата/вычет из правки отчёта.
    Ставки — личные у сотрудника (personal: {ID: (за час, за кровать)}), иначе общие. Премии добавляются отдельно.
    Ставки человека запоминаются в отчёте (p["rate"]): потом их поменяют — старый отчёт не пересчитается."""
    brate = DEFAULT_BED_RATE if brate is None else brate
    for p in summ["people"]:
        if personal is not None:  # отправка отчёта: личная ставка сотрудника, а если её нет — общая
            own = personal.get(p.get("id")) or (None, None)
            p["rate"] = own[0] if own[0] is not None else rate
            p["bed_rate"] = own[1] if own[1] is not None else brate
        else:  # пересчёт сохранённого отчёта: ставка человека из отчёта, в старых отчётах её нет — ставка отчёта
            p.setdefault("rate", rate)
            p.setdefault("bed_rate", brate)
        p["pay_hours"] = _money(p["hours"], p["rate"])
        p["pay_beds"] = _money(p.get("beds", 0), p["bed_rate"])
        p["pay"] = p["pay_hours"] + p["pay_beds"] + int(p.get("adj") or 0)
    summ["rate"], summ["bed_rate"] = rate, brate
    summ["pay"] = sum(p["pay"] for p in summ["people"])
    return summ


def personal_rates() -> dict:
    return {w["id"]: (w["rate"], w["bed_rate"]) for w in workers(include_fired=True)}


def with_bonuses(summ: dict, bonuses: list) -> dict:
    """Согласованные премии за период отчёта — сверху к сумме (считаются при каждом просмотре:
    премию могут согласовать уже после того, как отчёт отправлен)."""
    d1, d2 = _d(summ["from"]), _d(summ["to"])
    by_id = {}
    for b in bonuses:
        if b["status"] == BONUS_OK and d1 <= b["day"] <= d2:
            by_id.setdefault(b["worker"], []).append(b)
    names = {p.get("id"): p for p in summ["people"]}
    for wid, bl in by_id.items():
        p = names.get(wid)
        if not p:  # премия человеку, у которого нет часов в этом периоде
            p = {"id": wid, "name": bl[0]["name"], "area": "", "hours": 0, "beds": 0, "days": 0, "by_day": {},
                 "pay_hours": 0, "pay_beds": 0, "pay": 0}
            summ["people"].append(p)
            names[wid] = p
        p["bonus"] = sum(b["amount"] for b in bl)
        p["bonus_list"] = [{"amount": b["amount"], "reason": b["reason"]} for b in bl]
    for p in summ["people"]:
        p.setdefault("bonus", 0)
        p["total_pay"] = p.get("pay", 0) + p["bonus"]
    summ["bonus"] = sum(p["bonus"] for p in summ["people"])
    summ["total_pay"] = summ.get("pay", 0) + summ["bonus"]
    return summ
FIRED = "Уволен"


def _stamp() -> str:
    return datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m.%Y %H:%M")


def _d(x) -> date:
    """«2026-11-07» или «07.11.2026» -> дата."""
    x = str(x or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(x, fmt).date()
        except ValueError:
            pass
    raise ValueError("Не понял дату")


def _hours(x):
    """Часы из ячейки или из поля ввода: «8», «7,5» -> 8 / 7.5; пусто или 0 -> None."""
    try:
        h = round(float(str(x).replace(",", ".").strip()), 2)
    except (TypeError, ValueError):
        return None
    if h <= 0:
        return None
    if h > 24:
        raise ValueError("В сутках не больше 24 часов")
    return int(h) if h == int(h) else h


def workers(include_fired: bool = False) -> list:
    out = []
    for i, v in enumerate(_tt(WORKERS_TAB, WORKERS_HEADERS).get_all_values()[1:], start=2):
        v = list(v) + [""] * 8
        if not v[0].strip() or not v[1].strip():
            continue
        fired = v[5].strip().lower() == FIRED.lower()
        if fired and not include_fired:
            continue
        out.append({"id": v[0].strip(), "name": v[1].strip(), "area": v[2].strip(), "row": i, "fired": fired,
                    "rate": _rate_cell(v[6]), "bed_rate": _rate_cell(v[7])})
    return sorted(out, key=lambda w: (w["area"].lower(), w["name"].lower()))


def _rate_cell(x):
    """Личная ставка из ячейки или поля: «450», «450,5» -> 450 / 450.5; пусто -> None (берётся общая)."""
    t = str(x if x is not None else "").replace(" ", "").replace("₽", "").replace(",", ".").strip()
    if not t:
        return None
    try:
        r = round(float(t), 2)
    except ValueError:
        return None
    return (int(r) if r == int(r) else r) if 0 < r < 100000 else None


def _rate_in(x, what: str):
    """Ставка, которую ввели в приложении: пусто — общая, иначе число больше нуля."""
    if x is None or not str(x).strip():
        return None
    r = _rate_cell(x)
    if r is None:
        raise ValueError(f"{what} — число больше нуля, например 450")
    return r


def worker_add(name: str, area: str, who: str, rate=None, brate=None) -> None:
    name, area = name.strip()[:40], area.strip()[:30]
    if not name:
        raise ValueError("Впишите имя")
    if any(w["name"].lower() == name.lower() for w in workers()):
        raise ValueError("Такой сотрудник уже есть")
    r, b = _rate_in(rate, "Ставка за час"), _rate_in(brate, "Ставка за кровать")
    _tt(WORKERS_TAB, WORKERS_HEADERS).append_row(
        [secrets.token_hex(3), name, area, _stamp(), who, "", "" if r is None else r, "" if b is None else b],
        value_input_option="RAW")


def worker_edit(wid: str, area, rate, brate) -> None:
    """Тех. директор меняет участок и личные ставки сотрудника (пусто — общая ставка)."""
    w = next((x for x in workers() if x["id"] == wid), None)
    if not w:
        raise ValueError("Сотрудник не найден, обновите список")
    r, b = _rate_in(rate, "Ставка за час"), _rate_in(brate, "Ставка за кровать")
    a = w["area"] if area is None else str(area).strip()[:30]
    ws = _tt(WORKERS_TAB, WORKERS_HEADERS)
    ws.update(values=[[a]], range_name=f"C{w['row']}", value_input_option="RAW")
    ws.update(values=[["" if r is None else r, "" if b is None else b]], range_name=f"G{w['row']}:H{w['row']}",
              value_input_option="RAW")


def worker_fire(wid: str) -> None:
    """Не удаляем строку: часы за прошлые дни должны остаться в отчётах. Просто прячем из списка."""
    w = next((x for x in workers() if x["id"] == wid), None)
    if not w:
        raise ValueError("Сотрудник не найден")
    _tt(WORKERS_TAB, WORKERS_HEADERS).update(values=[[FIRED]], range_name=f"F{w['row']}",
                                                     value_input_option="RAW")


def _beds(x):
    """Покрашенные кровати: целое 0…200; пусто или 0 — None."""
    t = str(x if x is not None else "").strip().replace(",", ".")
    if not t:
        return None
    try:
        n = float(t)
    except ValueError:
        raise ValueError("Кровати — целое число")
    if n != int(n) or n < 0 or n > 200:
        raise ValueError("Кровати — целое число от 0 до 200")
    return int(n) or None


def _tabel() -> list:
    out = []
    for i, v in enumerate(_tt(TABEL_TAB, TABEL_HEADERS).get_all_values()[1:], start=2):
        v = list(v) + [""] * 7
        try:
            day = _d(v[0])
        except ValueError:
            continue
        try:
            h = _hours(v[3])
        except ValueError:
            h = None
        try:
            b = _beds(v[6])
        except ValueError:
            b = None
        out.append({"row": i, "day": day, "id": v[1].strip(), "name": v[2].strip(), "hours": h, "beds": b})
    return out


def tech_data(day: date) -> dict:
    ws_list = workers()
    rows = _tabel()
    got = {r["id"]: r for r in rows if r["day"] == day}
    month = [r for r in rows if r["day"].year == day.year and r["day"].month == day.month]
    return {"day": day.isoformat(), "today": now_date().isoformat(),
            "workers": [{"id": w["id"], "name": w["name"], "area": w["area"], "painter": is_painter(w["area"]),
                         "hours": (got.get(w["id"]) or {}).get("hours"), "beds": (got.get(w["id"]) or {}).get("beds"),
                         "rate": w["rate"], "bed_rate": w["bed_rate"]}
                        for w in ws_list],
            "rate_common": hour_rate(), "bed_rate_common": bed_rate(),
            "filled": sum(1 for w in ws_list if (got.get(w["id"]) or {}).get("hours")),
            "month_hours": round(sum(r["hours"] or 0 for r in month), 2),
            "month_beds": sum(r["beds"] or 0 for r in month)}


def tech_day_save(day: date, hours: dict, who: str, beds: dict = None) -> int:
    """Записывает за день часы {ID: часы} и покрашенные кровати маляров {ID: штук}.
    Пусто или 0 — «не работал» / «не красил»."""
    if day > now_date():
        raise ValueError("Нельзя заполнить табель на будущее")
    if day < now_date() - timedelta(days=400):
        raise ValueError("Слишком старая дата")
    known = {w["id"]: w for w in workers(include_fired=True)}
    beds = beds or {}
    clean = {}
    for wid in set(hours or {}) | set(beds):
        if wid in known:
            clean[wid] = (_hours((hours or {}).get(wid)), _beds(beds.get(wid)) if is_painter(known[wid]["area"]) else None)
    ws = _tt(TABEL_TAB, TABEL_HEADERS)
    if ws.col_count < len(TABEL_HEADERS):  # старый лист без колонки «Кровати»
        ws.add_cols(len(TABEL_HEADERS) - ws.col_count)
    have = {r["id"]: r for r in _tabel() if r["day"] == day}
    now, ds, ups, new = _stamp(), day.strftime("%d.%m.%Y"), [], []
    for wid, (h, b) in clean.items():
        r = have.get(wid)
        if r:
            if r["hours"] != h or r["beds"] != b:
                ups.append({"range": f"C{r['row']}:G{r['row']}",
                            "values": [[known[wid]["name"], "" if h is None else h, who, now, "" if b is None else b]]})
        elif h is not None or b is not None:
            new.append([ds, wid, known[wid]["name"], "" if h is None else h, who, now, "" if b is None else b])
    if ups:
        ws.batch_update(ups, value_input_option="RAW")
    if new:
        ws.append_rows(new, value_input_option="RAW")
    return len(ups) + len(new)


def period_summary(d1: date, d2: date) -> dict:
    if d2 < d1:
        d1, d2 = d2, d1
    if (d2 - d1).days > 92:
        raise ValueError("Период не больше трёх месяцев")
    known = {w["id"]: w for w in workers(include_fired=True)}
    per = {}
    for r in _tabel():
        if (r["hours"] or r["beds"]) and d1 <= r["day"] <= d2:
            w = known.get(r["id"]) or {"name": r["name"] or "?", "area": ""}
            p = per.setdefault(r["id"], {"id": r["id"], "name": w["name"], "area": w["area"], "hours": 0, "beds": 0,
                                         "days": 0, "by_day": {}, "beds_by_day": {}})
            k = r["day"].strftime("%d.%m")
            if r["hours"]:
                p["hours"] = round(p["hours"] + r["hours"], 2)
                p["days"] += 1
                p["by_day"][k] = r["hours"]
            if r["beds"]:
                p["beds"] += r["beds"]
                p["beds_by_day"][k] = r["beds"]
    people = sorted(per.values(), key=lambda p: (p["area"].lower(), p["name"].lower()))
    order = lambda kv: kv[0][3:] + kv[0][:2]
    for p in people:
        p["by_day"] = dict(sorted(p["by_day"].items(), key=order))
        p["beds_by_day"] = dict(sorted(p["beds_by_day"].items(), key=order))
    return {"from": d1.isoformat(), "to": d2.isoformat(), "total": round(sum(p["hours"] for p in people), 2),
            "beds": sum(p["beds"] for p in people), "people": people}


def report_send(d1: date, d2: date, who: str) -> dict:
    summ = period_summary(d1, d2)
    if not summ["people"]:
        raise ValueError("За этот период в табеле нет часов")
    with_pay(summ, hour_rate(), bed_rate(), personal_rates())  # ставки запоминаются в отчёте: поменяют — старые не пересчитаются
    _tt(REPORTS_TAB, REPORTS_HEADERS).append_row(
        [_stamp(), who, _d(summ["from"]).strftime("%d.%m.%Y"), _d(summ["to"]).strftime("%d.%m.%Y"), summ["total"],
         json.dumps(summ, ensure_ascii=False), summ["rate"], summ["pay"]], value_input_option="RAW")
    a, b = _d(summ["from"]), _d(summ["to"])
    period = a.strftime("%d.%m") + ("" if a == b else "–" + b.strftime("%d.%m.%Y"))
    full = with_bonuses(json.loads(json.dumps(summ, default=str)), bonuses())
    money = f"{full['total_pay']:,}".replace(",", " ")
    parts = [f"{summ['total']:g} ч × {summ['rate']:g} ₽"]
    if summ.get("beds"):
        parts.append(f"{summ['beds']} кров. × {summ['bed_rate']:g} ₽")
    if full["bonus"]:
        parts.append(f"премии {full['bonus']:,} ₽".replace(",", " "))
    push_safe("reports", f"📑 Табель за {period}: {money} ₽",
              " + ".join(parts) + f" · {len(summ['people'])} чел. Отправил(а) {who}",
              _codes({"gendir", "admin"}), "reports")
    return summ


def report_overlaps(d1: date, d2: date) -> list:
    """Уже отправленные отчёты табеля, чей период пересекается с d1…d2 (чтобы одни и те же часы не оплатили дважды)."""
    out = []
    for v in _tt(REPORTS_TAB, REPORTS_HEADERS).get_all_values()[1:]:
        v = list(v) + [""] * 4
        try:
            a, b = _d(v[2]), _d(v[3])
        except ValueError:
            continue
        if a <= d2 and d1 <= b:
            out.append({"from": a.isoformat(), "to": b.isoformat(), "sent": v[0].strip(), "who": v[1].strip()})
    return out[-10:]


def reports() -> list:
    out = []
    for i, v in enumerate(_tt(REPORTS_TAB, REPORTS_HEADERS).get_all_values()[1:], start=2):
        v = list(v) + [""] * 6
        try:
            data = json.loads(v[5])
        except ValueError:
            continue
        data.update(id=i, sent=v[0].strip(), who=v[1].strip())
        if "rate" not in data:  # отчёты, отправленные до появления ставки, — по текущей ставке
            with_pay(data, hour_rate(), bed_rate())
            data["rate_now"] = True
        elif "bed_rate" not in data:
            with_pay(data, data["rate"], bed_rate())
        else:
            with_pay(data, data["rate"], data["bed_rate"])  # у людей ставки уже в отчёте; без них — ставка отчёта
        data["row_sent"] = v[0].strip()
        out.append(data)
    out = out[::-1][:60]
    bl = bonuses()
    for r in out:
        with_bonuses(r, bl)
    return out


def _report_row(rid: int, sent: str):
    ws = _tt(REPORTS_TAB, REPORTS_HEADERS)
    rows = ws.get_all_values(fresh=True)
    if not 2 <= rid <= len(rows) or rows[rid - 1][0].strip() != (sent or "").strip():
        raise ValueError("Отчёты в таблице поменялись, обновите экран и повторите")
    return ws, rows[rid - 1]


def report_edit(rid: int, sent: str, body: dict, who: str) -> dict:
    """Ген. директор правит отчёт: период, люди (часы, дни, кровати, ставки, доплата/вычет). Суммы считает сервер."""
    ws, row = _report_row(rid, sent)
    try:
        old = json.loads((list(row) + [""] * 6)[5])
    except ValueError:
        old = {}
    d1, d2 = _d(body.get("from")), _d(body.get("to"))
    if d2 < d1:
        d1, d2 = d2, d1
    prev = {p.get("id"): p for p in old.get("people", []) if p.get("id")}
    people = []
    for x in body.get("people") or []:
        name = str(x.get("name") or "").strip()[:40]
        if not name:
            raise ValueError("У сотрудника пустое имя")
        hours = _hours(x.get("hours")) or 0
        beds = _beds(x.get("beds")) or 0
        wid = str(x.get("id") or "").strip()[:12] or ("r" + secrets.token_hex(3))
        try:
            adj = int(round(float(str(x.get("adj") or 0).replace(" ", "").replace(",", "."))))
        except ValueError:
            raise ValueError(f"{name}: доплата или вычет — число, например 2000 или -500")
        o = prev.get(wid, {})
        p = {"id": wid, "name": name, "area": str(x.get("area") or o.get("area") or "").strip()[:30],
             "hours": hours, "beds": beds, "days": max(0, min(400, _int(x.get("days"), o.get("days", 0)))),
             "rate": _rate_in(x.get("rate"), f"{name}: ставка за час") or old.get("rate") or hour_rate(),
             "bed_rate": _rate_in(x.get("bed_rate"), f"{name}: ставка за кровать") or old.get("bed_rate") or bed_rate(),
             "adj": adj, "adj_note": str(x.get("adj_note") or "").strip()[:120],
             "by_day": o.get("by_day", {}), "beds_by_day": o.get("beds_by_day", {})}
        if o and (o.get("hours") != hours or o.get("beds", 0) != beds):
            p["edited"] = True  # по дням было другое — показываем, что итог поправлен руками
        people.append(p)
    if not people:
        raise ValueError("В отчёте должен остаться хотя бы один человек. Чтобы убрать отчёт, нажмите «Удалить отчёт»")
    summ = {"from": d1.isoformat(), "to": d2.isoformat(), "people": people,
            "total": round(sum(p["hours"] for p in people), 2), "beds": sum(p["beds"] for p in people),
            "edited": {"by": who, "at": _stamp()}}
    with_pay(summ, old.get("rate") or hour_rate(), old.get("bed_rate") or bed_rate())
    ws.update(values=[[d1.strftime("%d.%m.%Y"), d2.strftime("%d.%m.%Y"), summ["total"],
                       json.dumps(summ, ensure_ascii=False), summ["rate"], summ["pay"]]],
              range_name=f"C{rid}:H{rid}", value_input_option="RAW")
    log.info("Отчёт табеля %s изменён (%s): %s ч, %s ₽", rid, who, summ["total"], summ["pay"])
    return {"ok": True, "pay": summ["pay"]}


def report_delete(rid: int, sent: str, who: str) -> dict:
    ws, row = _report_row(rid, sent)
    ws.delete_rows(rid)
    log.info("Отчёт табеля удалён (%s): %s–%s, отправлен %s", who, row[2] if len(row) > 2 else "", row[3] if len(row) > 3 else "", sent)
    return {"ok": True}


# ------------------------------------------------------------ промежуточные отчёты (только для себя)
def draft_summary(d1: date, d2: date) -> dict:
    """Табель за период с деньгами по текущим ставкам и согласованным премиям — как увидел бы ген. директор."""
    summ = with_pay(period_summary(d1, d2), hour_rate(), bed_rate(), personal_rates())
    return with_bonuses(summ, bonuses())


def draft_save(d1: date, d2: date, who: str, code: str) -> dict:
    summ = draft_summary(d1, d2)
    if not summ["people"]:
        raise ValueError("За этот период в табеле нет часов")
    a, b = _d(summ["from"]), _d(summ["to"])
    _tt(DRAFT_TAB, DRAFT_HEADERS).append_row(
        [_stamp(), who, a.strftime("%d.%m.%Y"), b.strftime("%d.%m.%Y"), summ["total"], summ["total_pay"],
         json.dumps(summ, ensure_ascii=False, default=str), code], value_input_option="RAW")
    return {"ok": True, "total_pay": summ["total_pay"]}


def drafts(code: str, see_all: bool) -> list:
    """Сохранённые промежуточные отчёты: свои, а администратору — все."""
    out = []
    for i, v in enumerate(_tt(DRAFT_TAB, DRAFT_HEADERS).get_all_values()[1:], start=2):
        v = list(v) + [""] * 8
        if not see_all and norm_code(v[7]) != code:
            continue
        try:
            data = json.loads(v[6])
            data["people"], data["from"], data["to"]
        except (ValueError, KeyError, TypeError):
            continue
        data.update(id=i, sent=v[0].strip(), who=v[1].strip(), mine=norm_code(v[7]) == code)
        out.append(data)
    return out[::-1][:60]


def draft_delete(rid: int, sent: str, code: str, see_all: bool) -> dict:
    ws = _tt(DRAFT_TAB, DRAFT_HEADERS)
    rows = ws.get_all_values(fresh=True)
    if not 2 <= rid <= len(rows) or rows[rid - 1][0].strip() != (sent or "").strip():
        raise ValueError("Отчёты в таблице поменялись, обновите экран и повторите")
    if not see_all and norm_code((list(rows[rid - 1]) + [""] * 8)[7]) != code:
        raise ValueError("Это не ваш отчёт")
    ws.delete_rows(rid)
    return {"ok": True}


# ------------------------------------------------------------ премии (тех. директор → ген. директор)
def _bonus_ws():
    return _tt(BONUS_TAB, BONUS_HEADERS)


def bonuses() -> list:
    out = []
    for i, v in enumerate(_bonus_ws().get_all_values()[1:], start=2):
        v = list(v) + [""] * 12
        try:
            amount = int(float(str(v[5]).replace(" ", "").replace(",", ".")))
            day = _d(v[1].strip()[:10])
        except ValueError:
            continue
        out.append({"row": i, "no": v[0].strip(), "created": v[1].strip(), "day": day, "by": v[2].strip(),
                    "worker": v[3].strip(), "name": v[4].strip(), "amount": amount, "reason": v[6].strip(),
                    "status": v[7].strip() or BONUS_WAIT, "decided": v[8].strip(), "decided_by": v[9].strip(),
                    "comment": v[10].strip(), "code": norm_code(v[11])})
    return out


def _bonus_public(b: dict) -> dict:
    return {k: (b[k].isoformat() if k == "day" else b[k]) for k in
            ("row", "no", "created", "day", "by", "name", "amount", "reason", "status", "decided", "decided_by", "comment")}


def bonus_propose(worker: str, amount, reason: str, who: str, code: str) -> dict:
    w = next((x for x in workers() if x["id"] == worker), None)
    if not w:
        raise ValueError("Выберите сотрудника цеха")
    try:
        amount = int(round(float(str(amount).replace(" ", "").replace(",", "."))))
    except (TypeError, ValueError):
        raise ValueError("Сумма — число, например 3000")
    if not 0 < amount <= 1_000_000:
        raise ValueError("Сумма должна быть больше нуля")
    reason = (reason or "").strip()[:300]
    if not reason:
        raise ValueError("Напишите, за что премия")
    no = secrets.token_hex(3)
    _bonus_ws().append_row([no, _stamp(), who, w["id"], w["name"], amount, reason, BONUS_WAIT, "", "", "", code],
                           value_input_option="RAW")
    push_safe("reports", f"🎁 Премия на согласование: {amount:,} ₽".replace(",", " "),
              f"{w['name']} — {reason}. Предложил(а) {who}", _codes({"gendir", "admin"}, skip=code), "reports")
    return {"ok": True}


def bonus_decide(row: int, ok: bool, comment: str, who: str) -> dict:
    b = next((x for x in bonuses() if x["row"] == row), None)
    if not b:
        raise ValueError("Премия не найдена, обновите экран")
    if b["status"] != BONUS_WAIT:
        raise ValueError(f"Уже решено: {b['status'].lower()}")
    status = BONUS_OK if ok else BONUS_NO
    comment = (comment or "").strip()[:200]
    ws = _bonus_ws()
    cur = ws.row_values(row) + [""]
    if cur[0].strip() != b["no"]:  # строки в таблице сдвинули вручную
        raise ValueError("В таблице премий поменялись строки, обновите экран")
    ws.update(values=[[status, _stamp(), who, comment]], range_name=f"H{row}:K{row}", value_input_option="RAW")
    proposer = b["code"]
    if proposer:
        money = f"{b['amount']:,}".replace(",", " ")
        push_safe("reports", f"{'✅ Премия согласована' if ok else '❌ Премия отклонена'}: {money} ₽",
                  f"{b['name']} — {b['reason']}" + (f". {comment}" if comment else ""), {proposer}, "tech")
    return {"ok": True, "status": status}


# ------------------------------------------------------------ подотчётные финансы (тех. директор → ген. директор)
def _adv_num(x, what: str, top: float):
    try:
        n = round(float(str(x if x is not None else "").replace(" ", "").replace("\u00a0", "").replace(",", ".")), 2)
    except ValueError:
        raise ValueError(f"{what} — число, например 3 или 2,5")
    if not 0 < n <= top:
        raise ValueError(f"{what}: нужно число больше нуля")
    return int(n) if n == int(n) else n


def _holder(x) -> str:
    """Чей подотчёт: tech — тех. директор, prod — начальник производства. Пусто (старые записи) = тех. директор."""
    x = (x or "").strip()
    return x if x in HOLDERS else "tech"


def _holder_arg(x, default: str = "tech") -> str:
    x = (x or "").strip()
    if not x:
        return default
    if x not in HOLDERS:
        raise ValueError("Не понял, чей подотчёт")
    return x


def holder_allowed(role: str, holder: str) -> bool:
    """Кто какой подотчёт видит и ведёт: ген. директор и администратор — оба, тех. директор — только свой."""
    return role in ("gendir", "admin") or (role == "techdir" and holder == "tech")


def holder_of_request(body: dict, role: str) -> str:
    """Чей подотчёт просят в запросе (по умолчанию — тех. директора, как работали старые версии приложения) и можно ли его этой роли."""
    h = _holder_arg(body.get("holder"))
    if not holder_allowed(role, h):
        raise ValueError("Этот подотчёт вам недоступен")
    return h


def expenses(holder: str = "") -> list:
    out = []
    for i, v in enumerate(_tt(ADV_TAB, ADV_HEADERS).get_all_values()[1:], start=2):
        v = list(v) + [""] * 9
        try:
            day = _d(v[1])
            qty = _adv_num(v[3] or 1, "Количество", 1e9)
            amount = _adv_num(v[4], "Сумма", 1e12)
        except ValueError:
            continue  # строку поправили руками так, что её не разобрать, — пропускаем, а не роняем экран
        h = _holder(v[8])
        if holder and h != holder:
            continue
        out.append({"row": i, "id": v[0].strip(), "day": day, "name": v[2].strip(), "qty": qty, "amount": amount,
                    "by": v[5].strip(), "created": v[6].strip(), "sent": v[7].strip(), "holder": h})
    return out


def _adv_public(e: dict) -> dict:
    return {"id": e["id"], "day": e["day"].isoformat(), "name": e["name"], "qty": e["qty"], "amount": e["amount"],
            "by": e["by"], "sent": e["sent"], "created": e["created"], "holder": e.get("holder", "tech")}


def _rub_txt(x) -> str:
    return f"{x:,}".replace(",", " ").replace(".", ",") + " ₽"


def _same_person(a: str, b: str) -> bool:
    """«Николай · Тех. директор» и «Николай» — один человек (раньше роль к имени не дописывали)."""
    return (a or "").split(" · ")[0].strip() == (b or "").split(" · ")[0].strip() != ""


def expense_all(who: str, any_row: bool, holder: str = "tech") -> dict:
    """Все траты одного человека (и отправленные, и нет) с тем, кто их внёс, — для ген. директора и администратора."""
    rows = sorted(expenses(holder), key=lambda e: (e["day"], e["row"]), reverse=True)
    unsent = [e for e in rows if not e["sent"]]
    return {"holder": holder, "items": [_adv_public(e) for e in rows[:400]], "total": _adv_total(rows),
            "unsent": len(unsent), "unsent_total": _adv_total(unsent), "adv": advance_state(who, any_row, holder)}


def _adv_total(items: list) -> float:
    t = round(sum(e["amount"] for e in items), 2)
    return int(t) if t == int(t) else t


def advances(holder: str = "") -> list:
    """Выданные под отчёт деньги."""
    out = []
    for i, v in enumerate(_tt(ADV_ISSUED_TAB, ADV_ISSUED_HEADERS).get_all_values()[1:], start=2):
        v = list(v) + [""] * 7
        try:
            day, amount = _d(v[1]), _adv_num(v[2], "Сумма", 1e12)
        except ValueError:
            continue
        h = _holder(v[6])
        if holder and h != holder:
            continue
        out.append({"row": i, "id": v[0].strip(), "day": day, "amount": amount, "note": v[3].strip(), "by": v[4].strip(),
                    "created": v[5].strip(), "holder": h})
    return out


def advance_add(day: date, amount, note: str, who: str, code: str, from_boss: bool, holder: str = "tech",
                role: str = "") -> dict:
    if day > now_date():
        raise ValueError("Эта дата ещё не наступила")
    amount = _adv_num(amount, "Сумма", 100_000_000)
    note = " ".join((note or "").split())[:120]
    _tt(ADV_ISSUED_TAB, ADV_ISSUED_HEADERS).append_row(
        [secrets.token_hex(4), day.strftime("%d.%m.%Y"), amount, note, who, _stamp(), holder], value_input_option="RAW")
    money = f"{amount:,}".replace(",", " ").replace(".", ",")
    if holder == "prod":
        # деньги начальника производства: записал ген. директор — узнаёт администратор; записал администратор — узнаёт ген. директор
        to, tab = ({"admin"}, "tech") if role == "gendir" else ({"gendir"}, "reports")
        head = f"💵 Начальнику производства выдано под отчёт {money} ₽"
    else:
        # выдал директор — узнаёт тех. директор; записал тех. директор — узнаёт директор
        to, tab = ({"techdir", "admin"}, "tech") if from_boss else ({"gendir", "admin"}, "reports")
        head = f"💵 Под отчёт выдано {money} ₽"
    push_safe("reports", head, (note + ". " if note else "") + f"Записал(а) {who}", _codes(to, skip=code), tab)
    return {"ok": True}


def advance_remove(aid: str, who: str, any_row: bool, role: str = "") -> dict:
    """Убрать запись о выдаче. Тех. директор убирает только то, что внёс сам; ген. директор и администратор — любую."""
    ws = _tt(ADV_ISSUED_TAB, ADV_ISSUED_HEADERS)
    for i, v in enumerate(ws.get_all_values(fresh=True)[1:], start=2):
        if aid and v and v[0].strip() == aid:
            v = list(v) + [""] * 7
            if role and not holder_allowed(role, _holder(v[6])):
                raise ValueError("Эта запись из чужого подотчёта")
            if not any_row and not _same_person(v[4], who):
                raise ValueError("Эту выдачу записал другой человек — убрать её может он или ген. директор")
            ws.delete_rows(i)
            log.info("Подотчёт: выдача удалена (%s): %s", who, " | ".join(v[1:5]))
            return {"ok": True}
    raise ValueError("Запись не найдена, обновите экран")


def _adv_r(x: float):
    x = round(x, 2)
    return int(x) if x == int(x) else x


def advance_state(who: str = "", any_row: bool = False, holder: str = "tech") -> dict:
    """Сколько выдано, потрачено и сколько осталось на руках — за всё время, по одному человеку."""
    adv = advances(holder)
    issued, spent = sum(a["amount"] for a in adv), sum(e["amount"] for e in expenses(holder))
    last = sorted(adv, key=lambda a: (a["day"], a["row"]), reverse=True)[:30]
    return {"holder": holder, "issued": _adv_r(issued), "spent": _adv_r(spent), "balance": _adv_r(issued - spent),
            "issues": [{"id": a["id"], "day": a["day"].isoformat(), "amount": a["amount"], "note": a["note"], "by": a["by"],
                        "can_remove": any_row or _same_person(a["by"], who)} for a in last]}


def expense_add(day: date, name: str, qty, amount, who: str, holder: str = "tech") -> dict:
    if day > now_date():
        raise ValueError("Дата покупки ещё не наступила")
    name = " ".join((name or "").split())[:120]
    if not name:
        raise ValueError("Впишите наименование")
    qty = _adv_num(qty if str(qty or "").strip() else 1, "Количество", 1_000_000)
    amount = _adv_num(amount, "Сумма", 100_000_000)
    _tt(ADV_TAB, ADV_HEADERS).append_row([secrets.token_hex(4), day.strftime("%d.%m.%Y"), name, qty, amount, who,
                                          _stamp(), "", holder], value_input_option="RAW")
    return {"ok": True}


def expense_remove(eid: str, who: str, any_row: bool = False, role: str = "") -> dict:
    """Убрать трату. Тех. директор — только свою и только пока она не ушла в отчёт ген. директору;
    администратор — любую (иначе остаток «на руках» можно было бы поправить задним числом)."""
    ws = _tt(ADV_TAB, ADV_HEADERS)
    rows = ws.get_all_values(fresh=True)
    for i, v in enumerate(rows[1:], start=2):
        if v and v[0].strip() == eid and eid:
            v = list(v) + [""] * 9
            if role and not holder_allowed(role, _holder(v[8])):
                raise ValueError("Эта трата из чужого подотчёта")
            if not any_row and not _same_person(v[5], who):
                raise ValueError("Эту трату внёс другой человек — убрать её может он или администратор")
            if not any_row and v[7].strip():
                raise ValueError("Эта трата уже отправлена ген. директору в отчёте. Убрать её может только администратор")
            ws.delete_rows(i)
            log.info("Подотчёт: строка удалена (%s): %s", who, " | ".join(v[1:5]))
            return {"ok": True}
    raise ValueError("Строка не найдена, обновите экран")


def expense_data(who: str = "", any_row: bool = False, holder: str = "tech") -> dict:
    rows = expenses(holder)
    unsent = sorted((e for e in rows if not e["sent"]), key=lambda e: (e["day"], e["row"]), reverse=True)
    return {"holder": holder, "today": now_date().isoformat(), "adv": advance_state(who, any_row, holder),
            "unsent": [_adv_public(e) for e in unsent], "total": _adv_total(unsent),
            "first": min((e["day"] for e in unsent), default=now_date()).isoformat(),
            "reports": expense_reports(holder)[:20]}


def expense_summary(d1: date, d2: date, holder: str = "tech") -> dict:
    if d2 < d1:
        d1, d2 = d2, d1
    if (d2 - d1).days > 366:
        raise ValueError("Период не больше года")
    rows, adv = expenses(holder), advances(holder)
    items = sorted((e for e in rows if d1 <= e["day"] <= d2), key=lambda e: (e["day"], e["row"]))
    # остаток на начало периода = всё выданное до него − всё потраченное до него
    start = sum(a["amount"] for a in adv if a["day"] < d1) - sum(e["amount"] for e in rows if e["day"] < d1)
    got = sorted((a for a in adv if d1 <= a["day"] <= d2), key=lambda a: (a["day"], a["row"]))
    issued, total = sum(a["amount"] for a in got), _adv_total(items)
    return {"holder": holder, "from": d1.isoformat(), "to": d2.isoformat(), "items": [_adv_public(e) for e in items],
            "total": total, "start": _adv_r(start), "issued": _adv_r(issued), "end": _adv_r(start + issued - total),
            "issues": [{"day": a["day"].isoformat(), "amount": a["amount"], "note": a["note"]} for a in got]}


def expense_send(d1: date, d2: date, who: str, code: str, holder: str = "tech") -> dict:
    summ = expense_summary(d1, d2, holder)
    if not summ["items"]:
        raise ValueError("За этот период трат нет")
    stamp = _stamp()
    snap = {**summ, "items": [{k: e[k] for k in ("day", "name", "qty", "amount", "by")} for e in summ["items"]]}
    a, b = _d(summ["from"]), _d(summ["to"])
    _tt(ADV_REPORTS_TAB, ADV_REPORTS_HEADERS).append_row(
        [stamp, who, a.strftime("%d.%m.%Y"), b.strftime("%d.%m.%Y"), summ["total"], json.dumps(snap, ensure_ascii=False),
         holder], value_input_option="RAW")
    # помечаем строки отправленными — по ID и по свежему чтению: строки в таблице могли сдвинуть руками
    ids = {e["id"] for e in summ["items"]}
    ws = _tt(ADV_TAB, ADV_HEADERS)
    ups = [{"range": f"H{i}", "values": [[stamp]]} for i, v in enumerate(ws.get_all_values(fresh=True)[1:], start=2)
           if v and v[0].strip() in ids]
    if ups:
        ws.batch_update(ups, value_input_option="RAW")
    period = a.strftime("%d.%m") + ("" if a == b else "–" + b.strftime("%d.%m.%Y"))
    money = f"{summ['total']:,}".replace(",", " ").replace(".", ",")
    left = f"{abs(summ['end']):,}".replace(",", " ").replace(".", ",")
    # в заголовке уведомления — чей подотчёт, чтобы директор сразу видел, от кого отчёт
    push_safe("reports", f"💰 Подотчёт ({HOLDER_SHORT[holder]}) за {period}: {money} ₽",
              f"Отправил(а) {who}. {'Остаток' if summ['end'] >= 0 else 'Перерасход'} {left} ₽.\n"
              + "\n".join(f"• {e['name']} — {_rub_txt(e['amount'])}" for e in summ["items"][:6])
              + (f"\n…и ещё {len(summ['items']) - 6} поз." if len(summ["items"]) > 6 else ""), _codes({"gendir", "admin"}, skip=code), "reports")
    return {"ok": True, "total": summ["total"], "count": len(summ["items"])}


def expense_reports(holder: str = "") -> list:
    out = []
    for i, v in enumerate(_tt(ADV_REPORTS_TAB, ADV_REPORTS_HEADERS).get_all_values()[1:], start=2):
        v = list(v) + [""] * 7
        try:
            data = json.loads(v[5])
            data["items"], data["from"], data["to"]
        except (ValueError, KeyError, TypeError):
            continue
        h = _holder(v[6])
        if holder and h != holder:
            continue
        data.update(id=i, sent=v[0].strip(), who=v[1].strip(), holder=h)
        out.append(data)
    return out[::-1][:60]


def expense_report_delete(rid: int, sent: str, who: str) -> dict:
    ws = _tt(ADV_REPORTS_TAB, ADV_REPORTS_HEADERS)
    rows = ws.get_all_values(fresh=True)
    if not 2 <= rid <= len(rows) or rows[rid - 1][0].strip() != (sent or "").strip():
        raise ValueError("Отчёты в таблице поменялись, обновите экран и повторите")
    row = rows[rid - 1]
    ws.delete_rows(rid)
    log.info("Отчёт подотчёта удалён (%s): %s–%s, отправлен %s", who, row[2] if len(row) > 2 else "",
             row[3] if len(row) > 3 else "", sent)
    return {"ok": True}


# --------------------------------------------------------------- запросы
ROLE_TABS = {"manager": ["courier", "prod", "keeper", "manager", "chat"], "courier": ["courier", "chat"],
             "prod": ["prod", "chat"], "keeper": ["keeper", "chat"],
             "techdir": ["tech", "prod", "keeper", "manager", "chat"],
             "gendir": ["courier", "prod", "keeper", "manager", "reports", "chat"],
             "admin": ["courier", "prod", "keeper", "manager", "tech", "reports", "chat"]}


def _int(x, default: int) -> int:
    try:
        return int(float(str(x).replace(",", ".")))
    except (TypeError, ValueError):
        return default


def _num(x) -> float:
    try:
        return max(0.0, float(str(x or 0).replace(",", ".").replace(" ", "")))
    except ValueError:
        return 0.0


def blanks_post(body: dict, who: str) -> tuple:
    """Добавить (sign=in) или убрать заготовки: {width: 160, "common" или "long", sign, items: [{name, qty}]}."""
    b = sheets.blanks_get()
    kind = str(body.get("width"))
    common, long_ = kind == "common", kind == "long"
    width = None if common or long_ else _int(body.get("width"), 0)
    names = b["common"] if common else list(logic.LONG_BOM) if long_ else b["per"]
    if not common and not long_ and width not in b["sizes"]:
        return 400, {"error": "Выберите размер"}
    sign = 1 if body.get("sign") == "in" else -1
    changes = []
    for it in body.get("items") or []:
        n = _int(it.get("qty"), 0)
        if it.get("name") in names and n > 0:
            changes.append((width, it["name"], sign * n))
    if not changes:
        return 400, {"error": "Впишите количество хотя бы у одной детали"}
    res = sheets.blanks_add(changes)
    sheets.blanks_refresh()
    for w, name, dlt in changes:
        lbl = f"{name} ({w})" if w else f"{name} (длинные)" if long_ else f"{name} (общие)"
        _log_prod("blanks", "blank", lbl, dlt, who)
    where = "общие" if common else "длинные (для всех размеров)" if long_ else str(width)
    lines = [f"{name}: {before} → {after}" for _, name, before, after in res]
    log.info("Приложение: заготовки %s %s (%s): %s", "приход" if sign > 0 else "расход", where, who, "; ".join(lines))
    return 200, {"ok": True, "message": f"✅ Заготовки {where}, {'добавлено' if sign > 0 else 'убрано'}:\n" + "\n".join(lines)}


def pack_post(body: dict, who: str) -> tuple:
    """Кровати в упаковке: {width, legs, color: black|white, delta} — плюс добавить, минус убрать."""
    width, legs = _int(body.get("width"), 0), str(body.get("legs") or "")
    color = {"black": "04", "white": "06"}.get(body.get("color"), "")
    delta = _int(body.get("delta"), 0)
    if width not in sheets.frame_widths() or legs not in logic.LEGS or not color:
        return 400, {"error": "Выберите размер, ножки и цвет"}
    if not delta or abs(delta) > 999:
        return 400, {"error": "Укажите количество"}
    key = logic.pack_key(width, legs, color)
    try:
        (_, before, after), = sheets.pack_add([(key, delta)])
    except ValueError as e:
        return 400, {"error": str(e)}
    log.info("Приложение: упаковка %s %+d -> %d (%s)", logic.pack_name(key), delta, after, who)
    _log_prod("pack", "pack", logic.pack_name(key), delta, who)
    return 200, {"ok": True, "message": f"✅ В упаковке {logic.pack_name(key)}: {'+' if delta > 0 else ''}{delta} → теперь {after} шт."}


def token_ok(token: str) -> bool:
    """Дешёвая проверка ключа телефона (без чтения из Google): формат + есть в списке устройств.
    Нужна до чтения тела запроса — чтобы не держать в памяти до 8–20 МБ чужих данных без действительного ключа."""
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token or "")) and code_for(token) in devices()


MANUAL_CHANNELS = ["Вручную", "ЯМ ГОРОД", "ЯМ СГТ", "ОЗ", "WB ГОРОД", "WB СГТ", "ПЭК", "Авито"]


def add_manual_order(who: str, body: dict) -> tuple:
    """«Добавить заказ → Записать вручную»: менеджер вносит заказ в приложении, он сразу попадает в таблицу
    с внутренним номером AR-0001. Обязательны: адрес, телефон, размер, ножки, цвет, количество."""
    from pdf_parser import Order
    clean = lambda k, n: re.sub(r"\s+", " ", str(body.get(k) or "")).strip()[:n]
    city = str(body.get("kind") or "city") != "ru"
    try:
        width, legs, qty = int(body.get("width")), int(body.get("legs")), int(float(body.get("qty")))
    except (TypeError, ValueError):
        return 422, {"error": "Укажите размер, высоту ножек и количество"}
    color = {"white": "Белый", "black": "Чёрный"}.get(str(body.get("color")), "")
    address, phone = clean("address", 300), re.sub(r"[^\d+()\- ,]", "", str(body.get("phone") or "")).strip()[:40]
    if width not in (120, 140, 160, 180, 200) or legs not in (25, 30, 35):
        return 422, {"error": "Выберите размер и высоту ножек"}
    if not color:
        return 422, {"error": "Выберите цвет"}
    if not 1 <= qty <= 50:
        return 422, {"error": "Количество — от 1 до 50"}
    if len(address) < 5:
        return 422, {"error": "Впишите адрес"}
    if len(re.sub(r"\D", "", phone)) < 10:
        return 422, {"error": "Впишите телефон"}
    day = str(body.get("date") or "").strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", day)
    day = f"{m.group(3)}.{m.group(2)}.{m.group(1)}" if m else ""
    channel = str(body.get("channel") or "")
    channel = channel if channel in MANUAL_CHANNELS else "Вручную"
    name, comment, market_no = clean("name", 80), clean("comment", 200), clean("order_no", 40)
    code = {"Белый": "06", "Чёрный": "04"}[color]
    o = Order(kind="город" if city else "картон", ship_date="" if city else day, delivery_date=day if city else "",
              size=f"{width}×{legs}", color=color, order_no=market_no, article=f"DY.{legs}.{width}.{code}",
              shipment_or_phone=phone, channel=channel, address=address, qty=qty, client=name, comment=comment)
    added = sheets.add_orders([o])
    if not added:
        return 409, {"error": f"Заказ с номером {market_no} уже есть в таблице"}
    text = (f"🆕 Новый заказ {o.int_no} (добавил(а): {who})\n• {channel} · {width}×{legs} {color}"
            f"{f' ×{qty}' if qty > 1 else ''} · {address}" + (f" · {name}" if name else "") + (f" · {comment}" if comment else "") + "\n  " + (f"доставка {day} · " if day and city else "")
            + (f"отгрузка {day} · " if day and not city else "") + f"{phone}")
    try:
        _deps["notify"](text)  # менеджерам в MAX
    except Exception:
        log.exception("Ручной заказ: не смог уведомить менеджеров")
    return 200, {"ok": True, "int_no": o.int_no, "message": f"✅ Заказ {o.int_no} добавлен"}


def upload_pdf(token: str, filename: str, data: bytes) -> tuple:
    me = devices().get(code_for(token)) if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token or "") else None
    if not me or "manager" not in ROLE_TABS.get(role_of(code_for(token), me), []):
        return 403, {"error": "Загружать файлы можно только со вкладки «Менеджер»"}
    if not data.startswith(b"%PDF"):
        return 400, {"error": "Нужен именно PDF-файл"}
    said = []
    with _lock:
        ok = _deps["pdf"]("", filename or "file.pdf", lambda text, rows=None: said.append(text),
                          f"{me['name'] or 'менеджер'} (приложение)", None, data)
    msg = "\n".join(t for t in said if not t.startswith("Читаю файл"))
    return (200, {"ok": True, "message": msg}) if ok else (400, {"error": msg or "Не получилось прочитать файл"})


def api(method: str, path: str, token: str, body: dict) -> tuple:
    """(код ответа, данные)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token or ""):
        return 400, {"error": "Нет ключа телефона"}
    code = code_for(token)
    me = devices().get(code)
    if path == "/api/me":
        if not me:
            return 200, {"code": code, "ok": False}
        return 200, {"code": code, "ok": True, "name": me["name"], "role": role_of(code, me),
                     "label": ROLE_LABELS[role_of(code, me)], "tabs": ROLE_TABS[role_of(code, me)],
                     "admin": role_of(code, me) == "admin"}
    if not me:
        return 403, {"error": "Телефон не добавлен", "code": code}
    me = {**me, "role": role_of(code, me)}
    tabs = ROLE_TABS[me["role"]]
    is_admin = me["role"] == "admin"
    pay = code in pay_codes()
    who = me["name"] or "сотрудник"
    whor = f"{who} · {ROLE_LABELS[me['role']]}"  # кто и в какой роли: так подписываем траты, выдачи и отчёты подотчёта
    today = now_date()
    if path == "/api/away":
        away(code)
        return 200, {"ok": True}
    if not path.startswith("/api/push"):
        touch(code)

    if path == "/api/push/inbox":
        return 200, push_inbox(code, _int(body.get("after"), 0))
    if path == "/api/week-sales":
        return 200, {"ok": True, **week_sales(today)}
    if method == "POST" and path == "/api/push/register":
        fcm = body.get("fcm")
        return 200, push_register(code, fcm=str(fcm).strip() if isinstance(fcm, str) else None,
                                  chat=body["chat"] if isinstance(body.get("chat"), bool) else None)
    if path == "/api/push/settings":
        return 200, push_register(code)
    if path.startswith("/api/dm"):
        try:
            if path == "/api/dm/list":
                return 200, dm_dialogs(code, _int(body.get("seen"), 0))
            if path == "/api/dm":
                return 200, dm_thread(code, str(body.get("peer") or ""), _int(body.get("since"), 0), body.get("wait") == "1",
                                      _int(body.get("on"), -1), _int(body.get("rd"), -1), _int(body.get("seen"), 0))
            if method == "POST" and path == "/api/dm/send":
                return 200, dm_send(code, me, str(body.get("peer") or ""), str(body.get("text") or ""), _int(body.get("reply"), 0))
            if method == "POST" and path == "/api/dm/edit":
                return 200, dm_edit(code, _int(body.get("id"), 0), str(body.get("text") or ""))
            if method == "POST" and path == "/api/dm/delete":
                return 200, dm_delete(code, _int(body.get("id"), 0))
        except ValueError as e:
            return 400, {"error": str(e)}
    if path == "/api/chat":
        res = chat_list(_int(body.get("since"), 0), code, body.get("wait") == "1", _int(body.get("du"), -1),
                        str(body.get("ep") or ""), _int(body.get("seen"), 0), _int(body.get("rd"), -1), _int(body.get("on"), -1),
                        _int(body.get("fu"), -1))
        try:
            res["dm_unread"] = dm_unread(code)  # непрочитанные личные — для значка на вкладке «Чат»
            res["feed_unread"] = feed_unread(code)  # число на колокольчике
        except Exception:
            log.exception("Личные сообщения: счётчик непрочитанных")
        return 200, res
    if path == "/api/feed":
        return 200, feed_list(code, tabs, today)
    if method == "POST" and path == "/api/feed/read":
        return 200, feed_mark(code, _int(body.get("last"), 0))
    if method == "POST" and path == "/api/chat/edit":
        try:
            return 200, chat_edit(_int(body.get("id"), 0), str(body.get("text") or ""), code)
        except PermissionError as e:
            return 400, {"error": str(e)}
        except ValueError as e:
            return 400, {"error": str(e)}
    if method == "POST" and path == "/api/chat/delete":
        try:
            return 200, chat_delete(_int(body.get("id"), 0), code, is_admin, who)
        except (PermissionError, ValueError) as e:
            return 400, {"error": str(e)}
    if method == "POST" and path == "/api/chat/send":
        try:
            return 200, chat_send(str(body.get("text") or ""), me, code, _int(body.get("reply"), 0))
        except ValueError as e:
            return 400, {"error": str(e)}

    if "tech" in tabs and path.startswith("/api/tech"):
        try:
            if path == "/api/tech":
                data = tech_data(_d(body.get("day")) if body.get("day") else today)
                data["book"] = {"separate": bool(tabel_book_id()), "url": tabel_book_url(), "admin": is_admin,
                                "bot": bot_email() if is_admin and not tabel_book_id() else ""}
                return 200, data
            if method == "POST" and path in ("/api/tech/book/create", "/api/tech/book/connect"):
                if not is_admin:
                    return 403, {"error": "Перенести табель может только администратор"}
                with _lock:
                    if path.endswith("create"):
                        return 200, tabel_create(str(body.get("emails") or "").replace(";", ",").split(","), who)
                    m = re.search(r"/d/([A-Za-z0-9_-]{20,})", str(body.get("link") or "")) \
                        or re.fullmatch(r"\s*([A-Za-z0-9_-]{20,})\s*", str(body.get("link") or ""))
                    if not m:
                        return 400, {"error": "Не нашёл в ссылке код таблицы. Вставьте ссылку целиком"}
                    return 200, tabel_move(m.group(1), who)
            if path == "/api/tech/workers":
                return 200, {"workers": workers()}
            if path == "/api/tech/summary":
                summ = period_summary(_d(body.get("from")), _d(body.get("to")))
                summ["overlap"] = report_overlaps(_d(summ["from"]), _d(summ["to"]))
                return 200, summ
            if path == "/api/tech/sent":  # тех. директору — только часы, без денег
                return 200, {"reports": [{k: r[k] for k in ("from", "to", "total", "sent", "who")}
                                         for r in reports() if r.get("who") == who][:20]}
            if path == "/api/tech/draft/summary":
                return 200, draft_summary(_d(body.get("from")), _d(body.get("to")))
            if path == "/api/tech/drafts":
                return 200, {"drafts": drafts(code, is_admin), "admin": is_admin}
            if path == "/api/tech/money":
                return 200, expense_data(who, me["role"] in ("gendir", "admin"), holder_of_request(body, me["role"]))
            if path == "/api/tech/money/summary":
                return 200, expense_summary(_d(body.get("from")), _d(body.get("to")), holder_of_request(body, me["role"]))
            if path == "/api/tech/bonuses":  # свои предложенные премии и их статус
                return 200, {"bonuses": [_bonus_public(b) for b in bonuses()[::-1] if b["by"] == who][:40]}
            if method == "POST":
                with _lock:
                    if path == "/api/tech/day":
                        n = tech_day_save(_d(body.get("day")), body.get("hours") or {}, who, body.get("beds") or {})
                        return 200, {"ok": True, "changed": n}
                    if path == "/api/tech/draft/save":
                        return 200, draft_save(_d(body.get("from")), _d(body.get("to")), who, code)
                    if path == "/api/tech/draft/delete":
                        return 200, draft_delete(_int(body.get("id"), 0), str(body.get("sent") or ""), code, is_admin)
                    if path == "/api/tech/money/add":
                        return 200, expense_add(_d(body.get("day")) if body.get("day") else today,
                                                str(body.get("name") or ""), body.get("qty"), body.get("amount"), whor,
                                                holder_of_request(body, me["role"]))
                    if path == "/api/tech/money/remove":
                        return 200, expense_remove(str(body.get("id") or "").strip(), who, is_admin, me["role"])
                    if path == "/api/tech/money/send":
                        return 200, expense_send(_d(body.get("from")), _d(body.get("to")), whor, code,
                                                 holder_of_request(body, me["role"]))
                    if path == "/api/tech/bonus":
                        return 200, bonus_propose(str(body.get("worker") or ""), body.get("amount"),
                                                  str(body.get("reason") or ""), who, code)
                    if path == "/api/tech/worker":
                        worker_add(str(body.get("name") or ""), str(body.get("area") or ""), who,
                                   body.get("rate"), body.get("bed_rate"))
                        return 200, {"ok": True}
                    if path == "/api/tech/worker/edit":
                        worker_edit(str(body.get("id") or ""), body.get("area"), body.get("rate"), body.get("bed_rate"))
                        return 200, {"ok": True}
                    if path == "/api/tech/worker/remove":
                        worker_fire(str(body.get("id") or ""))
                        return 200, {"ok": True}
                    if path == "/api/tech/send":
                        summ = report_send(_d(body.get("from")), _d(body.get("to")), who)
                        return 200, {"ok": True, "total": summ["total"]}
        except ValueError as e:
            return 400, {"error": str(e)}
    if path == "/api/reports" and "reports" in tabs:
        bl = bonuses()
        return 200, {"reports": reports(), "rate": hour_rate(), "bed_rate": bed_rate(),
                     "can_rate": me["role"] in ("gendir", "admin"), "money": expense_reports(),
                     "holders": HOLDERS,  # два подотчёта: у каждого свой остаток и свои не отправленные траты
                     "advs": {h: advance_state(who, me["role"] in ("gendir", "admin"), h) for h in HOLDERS},
                     "unsents": {h: (lambda u: {"count": len(u), "total": _adv_total(u)})([e for e in expenses(h) if not e["sent"]])
                                 for h in HOLDERS},
                     "adv": advance_state(who, me["role"] in ("gendir", "admin")), "today": today.isoformat(),
                     "unsent": (lambda u: {"count": len(u), "total": _adv_total(u)})([e for e in expenses("tech") if not e["sent"]]),
                     "pending": [_bonus_public(b) for b in bl if b["status"] == BONUS_WAIT],
                     "decided": [_bonus_public(b) for b in bl[::-1] if b["status"] != BONUS_WAIT][:20]}
    if method == "POST" and path == "/api/reports/rate" and me["role"] in ("gendir", "admin"):
        key = "bed_rate" if body.get("kind") == "bed" else "hour_rate"
        try:
            r = round(float(str(body.get("rate")).replace(",", ".")), 2)
        except (TypeError, ValueError):
            return 400, {"error": "Ставка — число, например 625"}
        if not 0 < r < 100000:
            return 400, {"error": "Ставка должна быть больше нуля"}
        with _lock:
            _set_rate_raw(key, f"{r:g}")
        return 200, {"ok": True, "rate": r}
    if method == "POST" and path in ("/api/reports/edit", "/api/reports/delete") and me["role"] in ("gendir", "admin"):
        try:
            with _lock:
                if path.endswith("delete"):
                    return 200, report_delete(_int(body.get("id"), 0), str(body.get("sent") or ""), who)
                return 200, report_edit(_int(body.get("id"), 0), str(body.get("sent") or ""), body, who)
        except ValueError as e:
            return 400, {"error": str(e)}
    if method == "POST" and path in ("/api/money/issue", "/api/money/issue/remove") \
            and ("tech" in tabs or me["role"] in ("gendir", "admin")):
        boss = me["role"] in ("gendir", "admin")
        try:
            with _lock:
                if path.endswith("remove"):
                    return 200, advance_remove(str(body.get("id") or "").strip(), who, boss, me["role"])
                return 200, advance_add(_d(body.get("day")) if body.get("day") else today, body.get("amount"),
                                        str(body.get("note") or ""), whor, code, boss,
                                        holder_of_request(body, me["role"]), me["role"])
        except ValueError as e:
            return 400, {"error": str(e)}
    if path == "/api/money/all" and (me["role"] in ("gendir", "admin") or "tech" in tabs):
        try:
            return 200, expense_all(who, me["role"] in ("gendir", "admin"), holder_of_request(body, me["role"]))
        except ValueError as e:
            return 400, {"error": str(e)}
    if method == "POST" and path == "/api/reports/money/delete" and me["role"] in ("gendir", "admin"):
        try:
            with _lock:
                return 200, expense_report_delete(_int(body.get("id"), 0), str(body.get("sent") or ""), who)
        except ValueError as e:
            return 400, {"error": str(e)}
    if method == "POST" and path == "/api/reports/bonus" and me["role"] in ("gendir", "admin"):
        try:
            with _lock:
                return 200, bonus_decide(_int(body.get("row"), 0), bool(body.get("ok")), str(body.get("comment") or ""), who)
        except ValueError as e:
            return 400, {"error": str(e)}

    if path == "/api/courier" and "courier" in tabs:
        return 200, courier_data(today, pay)
    if path == "/api/prod" and "prod" in tabs:
        return 200, prod_data(today)
    if path == "/api/keeper" and "keeper" in tabs:
        return 200, keeper_data()
    if path == "/api/revision" and ({"prod", "keeper", "tech", "reports"} & set(tabs)):
        areas = revision_areas_for(me["role"], str(body.get("shop") or ""))
        can_manage = me["role"] in ("techdir", "gendir", "admin")
        if not areas:
            return 200, {"active": False, "no_area": True}
        rev = sheets.revision_active()
        if not rev:
            return 200, {"active": False, "can_start": can_manage}
        view = revision_view(rev["id"], areas)
        return 200, {"active": True, "id": rev["id"], "started": rev["started"], "started_by": rev["started_by"],
                     "can_send": me["role"] in ("techdir", "admin"), "can_view_all": can_manage, **view}
    if path == "/api/revision/history" and me["role"] in ("techdir", "gendir", "admin"):
        return 200, {"rows": sheets.revision_history()}
    if path == "/api/revision/view" and me["role"] in ("techdir", "gendir", "admin"):
        rid = str(body.get("id") or "")
        if not rid:
            return 400, {"error": "Не передан номер ревизии"}
        view = revision_view(rid, None)
        if not view["areas"]:
            return 404, {"error": "Ревизия не найдена"}
        return 200, {"id": rid, **view}
    if path == "/api/revision/export" and me["role"] in ("techdir", "gendir", "admin"):
        rid = str(body.get("id") or "")
        rows = sheets.revision_get(rid) if rid else (sheets.revision_active() or {}).get("rows", [])
        if not rows:
            return 404, {"error": "Ревизия не найдена"}
        import csv
        import io
        buf = io.StringIO()
        wr = csv.writer(buf, delimiter=";")
        wr.writerow(["Площадка", "Название", "Единица", "По системе", "Факт", "Разница", "Внёс", "Когда"])
        for r in rows:
            diff_s = ""
            if r["counted"] != "":
                try:
                    diff_s = logic.fmt_qty(float(r["counted"].replace(",", ".")) - float((r["system_qty"] or "0").replace(",", ".")))
                except ValueError:
                    pass
            def _csv_safe(v):
                s = str(v)
                return ("'" + s) if s and s[0] in ("=", "+", "-", "@", "\t", "\r") else s
            wr.writerow([_csv_safe(x) for x in (r["area_label"], r["name"], r["unit"], r["system_qty"], r["counted"], diff_s, r["counted_by"], r["counted_at"])])
        return 200, {"csv": buf.getvalue(), "filename": f"revision_{rid or 'all'}.csv"}
    if path == "/api/manager/orders" and ({"manager", "courier"} & set(tabs)):  # курьеру — тот же список заказов, что у менеджера
        return 200, open_orders(today)
    if path == "/api/manager/order/label" and ({"manager", "courier"} & set(tabs)):
        order_no = str(body.get("order") or "").strip()
        if not order_no:
            return 400, {"error": "Не передан номер заказа"}
        row = next((o for o in sheets.read_orders() if o["order_no"] == order_no), None)
        if not row:
            return 404, {"error": "Заказ не найден"}
        if row["channel"] != "ЯМ СГТ":
            return 400, {"error": "Ярлык через API доступен только для заказов «ЯМ СГТ»"}
        try:
            import ym_watch
            pdf = ym_watch.order_label_pdf(order_no)
        except Exception as e:
            log.warning("Ярлык Маркета: заказ %s — %s", order_no, e)
            return 502, {"error": f"Яндекс Маркет: {e}"}
        return 200, {"pdf": base64.b64encode(pdf).decode("ascii"), "filename": f"yarlyk_{order_no}.pdf"}
    if path == "/api/manager/deliveries" and "manager" in tabs:
        return 200, deliveries_today(today)
    if path == "/api/manager/site-requests" and "manager" in tabs:
        return 200, site_requests()
    if path == "/api/manager" and "manager" in tabs:
        return 200, manager_data(today, pay, me["role"])

    if method == "POST" and path in ("/api/courier/done", "/api/courier/move") and "courier" in tabs:
        kind, key = body.get("kind"), str(body.get("key") or "")
        with _lock:
            orders = _find(today, kind, key, early=path.endswith("done"))
            if not orders:
                return 409, {"error": "Уже обработано" if kind == "city" or path.endswith("move")
                             else "Заказы по России отмечаются только в день отгрузки"}
            if path.endswith("done"):
                marked = _deps["deliver"](orders, f"{who} (приложение)", today)
                return 200, {"ok": True, "message": f"✅ Доставлено: {sum(logic.qty(o) for o in marked)} шт." if marked else "Уже отмечено"}
            try:
                day = date.fromisoformat(str(body.get("date") or ""))
            except ValueError:
                return 400, {"error": "Не понял дату"}
            if day <= today:
                return 400, {"error": "Выберите дату позже сегодняшней"}
            new = _deps["move"](orders, day)
        note = f"📅 {who} (приложение) перенёс доставку на {new}: " + ", ".join(f"№ {o['order_no']}" for o in orders[:5])
        if (orders[0].get("address") or "").strip():
            note += "\n" + logic.short(orders[0]["address"], 70)
        try:
            _deps["notify"](note)
        except Exception:
            log.exception("Приложение: не смог уведомить менеджеров о переносе")
        return 200, {"ok": True, "message": f"📅 Перенесено на {new}"}

    if method == "POST" and path == "/api/manager/order/add" and "manager" in tabs:
        return add_manual_order(who, body)

    if method == "POST" and path == "/api/manager/order/edit" and "manager" in tabs:
        order_no = str(body.get("order_no") or "").strip()
        if not order_no:
            return 400, {"error": "Не передан номер заказа"}
        fields = body.get("fields") if isinstance(body.get("fields"), dict) else body
        ok = sheets.update_order(order_no, fields)
        if not ok:
            return 404, {"error": "Заказ не найден или нечего менять"}
        return 200, {"ok": True, "message": "Заказ обновлён"}

    if method == "POST" and path == "/api/manager/order/delete" and "manager" in tabs:
        order_no = str(body.get("order_no") or "").strip()
        if not order_no:
            return 400, {"error": "Не передан номер заказа"}
        ok = sheets.delete_order(order_no)
        if not ok:
            return 404, {"error": "Заказ не найден"}
        return 200, {"ok": True, "message": "Заказ удалён"}

    if method == "POST" and path == "/api/manager/orders/refresh" and "manager" in tabs:
        fn = _deps.get("refresh_orders")
        if not fn:
            rows = sheets.read_orders(force=True)
            return 200, {"ok": True, "message": f"Обновлено заказов: {len(rows)}"}
        res = fn()
        src = " и ".join(res.get("started") or [])
        msg = f"🔄 Проверка {src} запущена · заказов в базе: {res.get('total', 0)}" if src else f"🔄 Таблица обновлена · заказов: {res.get('total', 0)}"
        return 200, {"ok": True, "message": msg}

    if method == "POST" and path == "/api/manager/delivered" and "manager" in tabs:
        d_from = str(body.get("date_from") or "").strip()[:10]
        d_to = str(body.get("date_to") or "").strip()[:10]
        by_day: dict = {}
        orders_total = 0
        beds_total = 0
        for o in sheets.read_orders():
            st = (o.get("status") or "").strip()
            if not st.lower().startswith("доставлен"):
                continue
            m = re.search(r"(\d{2})\.(\d{2})(?:\.(\d{2,4}))?(?:\s+(\d{1,2}:\d{2}))?", st)
            d_iso, tm = "", ""
            if m:
                try:
                    dd, mm = int(m.group(1)), int(m.group(2))
                    if m.group(3):
                        yy = int(m.group(3))
                        yr = 2000 + yy if yy < 100 else yy
                    else:
                        yr = today.year
                        if mm == 12 and today.month == 1:
                            yr -= 1
                        elif mm == 1 and today.month == 12:
                            yr += 1
                    d_iso = date(yr, mm, dd).isoformat()
                    tm = m.group(4) or ""
                except ValueError:
                    d_iso = ""
            if not d_iso:
                rng = logic.key_range(o, today)
                d_iso = rng[1].isoformat() if rng else today.isoformat()
            if (d_from and d_iso < d_from) or (d_to and d_iso > d_to):
                continue
            ch = (o.get("channel") or "").strip() or "—"
            city = logic.is_city(o)
            is_oz_pek = (not city) and ("пэк" in ch.lower() and "оз" in ch.lower())
            if is_oz_pek:
                gkey = f"ru|{ch}|__ALL__"
                place = "Отгрузка ПЭК"
            elif not city:
                sh = (o.get("phone") or "").strip()
                gkey = f"ru|{ch}|{sh or '__NO_SHIP__'}"
                place = f"Отгрузка №{sh}" if sh else f"Отгрузка ({ch})"
            else:
                gkey = f"city|{o.get('order_no') or id(o)}"
                place = (o.get("address") or "").strip() or ch
            day_map = by_day.setdefault(d_iso, {})
            grp = day_map.setdefault(gkey, {
                "key": gkey,
                "city": city,
                "channel": ch,
                "place": place,
                "orders": [],
                "times": [],
                "qty": 0,
            })
            grp["orders"].append(o)
            grp["qty"] += logic.qty(o)
            if tm:
                grp["times"].append(tm)
            orders_total += 1
            beds_total += logic.qty(o)

        days_out = []
        groups_total = 0
        for d_iso in sorted(by_day.keys(), reverse=True):
            items_out = []
            for grp in by_day[d_iso].values():
                cnt = logic.count_items(grp["orders"])
                beds = [f"{name}" + (f" ×{n}" if n > 1 else "") for name, n in sorted(cnt.items())]
                ts = sorted(set(grp["times"]))
                time_str = ts[0] if len(ts) == 1 else (f"{ts[0]}–{ts[-1]}" if ts else "")
                items_out.append({
                    "city": grp["city"],
                    "channel": grp["channel"],
                    "place": grp["place"],
                    "beds": beds,
                    "qty": grp["qty"],
                    "orders_count": len(grp["orders"]),
                    "orders": [o.get("order_no") or "" for o in grp["orders"]],
                    "time": time_str,
                })
            # Сначала по России (ПЭК, ЯМ СГТ), затем городские (или по времени)
            items_out.sort(key=lambda x: (x["city"], x["time"] or "99:99", x["channel"], x["place"]))
            groups_total += len(items_out)
            days_out.append({
                "date": d_iso,
                "qty": sum(x["qty"] for x in items_out),
                "groups": len(items_out),
                "items": items_out,
            })
        return 200, {
            "ok": True,
            "days": days_out,
            "groups": groups_total,
            "orders": orders_total,
            "beds": beds_total,
        }

    if method == "POST" and path in ("/api/manager/ym-returns", "/api/manager/returns") and "manager" in tabs:
        all_rets, errors = [], []
        if config.YM_TOKEN:
            try:
                import ym_watch
                for r in ym_watch.fetch_returns(days=90):
                    all_rets.append({**r, "source": "ЯМ", "source_key": "ym"})
            except Exception as e:
                log.exception("Приложение: возвраты Яндекс Маркета")
                errors.append(f"ЯМ: {e}")
        if config.OZ_CLIENT_ID and config.OZ_API_KEY:
            try:
                import oz
                all_rets.extend(oz.fetch_returns(days=90))
            except Exception as e:
                log.exception("Приложение: возвраты Озона")
                errors.append(f"Озон: {e}")
        all_rets.sort(key=lambda x: (0 if x.get("ready") else 1, x.get("updated") or x.get("created") or ""))
        ready = sum(1 for r in all_rets if r.get("ready"))
        if not all_rets and errors:
            return 200, {"ok": False, "error": "; ".join(errors)}
        return 200, {"ok": True, "returns": all_rets, "ready": ready, "errors": errors}

    if method == "POST" and path == "/api/manager/site-requests/done" and "manager" in tabs:
        order_no = str(body.get("order_no") or "").strip()
        if not order_no:
            return 400, {"error": "Не передан номер заявки"}
        marked = sheets.mark_site_processed([order_no], who)
        return 200, {"ok": True, "marked": bool(marked)}

    if method == "POST" and path == "/api/manager/site-requests/delete" and "manager" in tabs:
        order_no = str(body.get("order_no") or "").strip()
        if not order_no:
            return 400, {"error": "Не передан номер заявки"}
        deleted = sheets.delete_site_request(order_no)
        return 200, {"ok": True, "deleted": deleted}

    # «Доставлен» для заказов по России с экрана «Заказы»: на сегодня и просроченные (отгрузили позже срока).
    # Будущие отгрузки отметить нельзя — как и раньше, только когда день отгрузки наступил.
    if method == "POST" and path == "/api/orders/done" and "courier" in tabs:
        nos = {str(x).strip() for x in (body.get("nos") or []) if str(x).strip()} if isinstance(body.get("nos"), list) else set()
        if not nos or len(nos) > 60:
            return 400, {"error": "Не выбраны заказы"}
        with _lock:
            found = [o for o in sheets.read_orders()
                     if o["order_no"] in nos and not o["status"] and not logic.is_city(o)
                     and _board_tab(o, logic.key_range(o, today), today) in ("today", "late")]
            if not found:
                return 409, {"error": "Уже отмечено, или день отгрузки ещё не наступил"}
            marked = _deps["deliver"](found, f"{who} (приложение)", today)
        late = [o for o in marked if _board_tab(o, logic.key_range(o, today), today) == "late"]
        log.info("Приложение: %s отметил(а) доставленными по России %d шт. (просроченных %d)", who, len(marked), len(late))
        return 200, {"ok": True, "message": f"✅ Доставлено: {sum(logic.qty(o) for o in marked)} шт." if marked else "Уже отмечено"}

    if path == "/api/courier/pay" and "courier" in tabs and pay:
        return 200, courier_pay(today)

    if method == "POST" and path == "/api/courier/return" and "courier" in tabs:
        kind = RETURN_KINDS.get(body.get("kind"))
        code = str(body.get("code") or "")
        legs = str(body.get("legs") or "30")
        qty = _int(body.get("qty"), 1)
        if not kind or code not in config.STOCK_CODES or legs not in ("25", "30", "35") or not 1 <= qty <= 99:
            return 400, {"error": "Выберите площадку, размер, ножки и количество"}
        w, c = code.split(".")
        with _lock:
            ok, lines = _deps["returns"](f"{w}/{legs} {'ч' if c == '04' else 'б'} {qty}", kind, f"{who} (приложение)")
        return (200 if ok else 400), ({"ok": True, "message": "\n".join(lines)} if ok else {"error": "\n".join(lines)})

    if method == "POST" and path.startswith("/api/prod/") and "prod" in tabs:
        with _lock:
            if path == "/api/prod/shipped":
                raw_extra = body.get("extra") or []
                valid_keys = set(logic.pack_keys())
                extra_rows = []
                for it in raw_extra:
                    if not isinstance(it, dict):
                        continue
                    k = str(it.get("key") or "").strip()
                    q = _int(it.get("qty"), 0)
                    if k in valid_keys and 0 < q <= 50:
                        extra_rows.append({"key": k, "name": logic.pack_name(k), "qty": q, "channel": str(it.get("channel") or "Попутно")[:32]})
                msgs = []
                if body.get("skip_plan") and extra_rows:
                    pass
                else:
                    plan_lines = logic.minus_logged(logic.ship_lines(sheets.read_orders(), today), sheets.packship_rows(today))
                    msgs.append(_deps["shipped"](f"{who} (приложение)"))
                    for pl in plan_lines:
                        _log_prod("pack", "ship", f"Отгрузка: {pl['name']}", int(pl.get("qty") or 1), who)
                if extra_rows:
                    sheets.packship_add(extra_rows, f"{who} (приложение)", today)
                    for el in extra_rows:
                        _log_prod("pack", "ship", f"Отгрузка (попутно): {el['name']}", int(el.get("qty") or 1), who)
                    need = {}
                    for l in extra_rows:
                        need[l["key"]] = need.get(l["key"], 0) + l["qty"]
                    lack = []
                    for key, before, after in sheets.pack_add([(k, -n) for k, n in need.items()]):
                        if before < need[key]:
                            lack.append(f"{logic.pack_name(key)} (нужно {need[key]}, было {before})")
                    total_ex = sum(l["qty"] for l in extra_rows)
                    ex_list = ", ".join(f"{l['name']} ×{l['qty']}" for l in extra_rows)
                    msgs.append(f"➕ Дополнительно (не из списка): {total_ex} шт. ({ex_list})")
                    if lack:
                        msgs.append("⚠️ В упаковке было меньше: " + ", ".join(lack))
                    if _deps.get("notify"):
                        try:
                            _deps["notify"](f"➕ Отгружено дополнительно (не из списка): {total_ex} шт.\n{ex_list}\nОтметил(а): {who}")
                        except Exception:
                            log.exception("Не смог уведомить менеджеров о попутной отгрузке")
                return 200, {"ok": True, "message": "\n".join(msgs)}
            if path == "/api/prod/journal":
                shop = str(body.get("shop") or "").strip()
                if shop not in ("weld", "paint", "blanks", "pack"):
                    return 400, {"error": "Неизвестный цех"}
                d_from = str(body.get("date_from") or "").strip()[:10]
                d_to = str(body.get("date_to") or "").strip()[:10]
                entries = []
                if _pg_chat_on():
                    try:
                        import db
                        entries = db.get_prod_log(shop, d_from, d_to, config.TIMEZONE)
                    except Exception:
                        log.exception("Приложение: не удалось прочитать prod_log (%s)", shop)
                # Для «Таблицы отгрузки» добавляем также прежние записи из листа Google Таблицы (если их ещё нет в prod_log)
                if shop == "pack":
                    try:
                        seen_days = {e["date"] for e in entries if e["kind"] == "ship"}
                        for h in sheets.packship_log(today, days=180):
                            raw_d = str(h.get("date") or "")  # формат DD.MM.YY или DD.MM.YYYY
                            iso_d = ""
                            parts = raw_d.split(".")
                            if len(parts) == 3:
                                yy = f"20{parts[2]}" if len(parts[2]) == 2 else parts[2]
                                iso_d = f"{yy}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"
                            if not iso_d or iso_d in seen_days:
                                continue
                            if (d_from and iso_d < d_from) or (d_to and iso_d > d_to):
                                continue
                            for line in h.get("lines") or []:
                                entries.append({
                                    "id": 0, "shop": "pack", "kind": "ship",
                                    "name": f"Отгрузка: {line.get('name') or ''}",
                                    "delta": int(line.get("qty") or 1),
                                    "who": h.get("who") or "",
                                    "date": iso_d, "time": h.get("time") or "",
                                })
                    except Exception:
                        log.exception("Приложение: не смог дочитать историю из листа отгрузок")
                entries.sort(key=lambda e: (e.get("date") or "", e.get("time") or "", e.get("id") or 0), reverse=True)
                by_day: dict = {}
                for e in entries:
                    by_day.setdefault(e["date"], []).append(e)
                days_out = [
                    {
                        "date": d,
                        "total_plus": sum(x["delta"] for x in items if x["delta"] > 0),
                        "total_minus": sum(abs(x["delta"]) for x in items if x["delta"] < 0),
                        "items": items,
                    }
                    for d, items in sorted(by_day.items(), reverse=True)
                ]
                return 200, {"ok": True, "shop": shop, "days": days_out, "count": len(entries)}
            if path == "/api/prod/blanks":
                return blanks_post(body, who)
            if path == "/api/prod/pack":
                return pack_post(body, who)
            delta = _int(body.get("delta"), 0)
            if not delta or abs(delta) > 999:
                return 400, {"error": "Укажите количество"}
            if path == "/api/prod/stock":
                code = str(body.get("code") or "")
                if code not in config.STOCK_CODES:
                    return 400, {"error": "Нет такого размера"}
                msg = _deps["stock"](code, delta, f"{who} (приложение)")
                _log_prod("paint", "bed", f"Кровать {logic.code_name(code)}", delta, who)
                return 200, {"ok": True, "message": msg}
            if path == "/api/prod/legs":
                height = _int(body.get("height"), 0)
                kind = "painted" if body.get("kind") == "painted" else "welded"
                if height not in sheets.legs_get(kind):
                    return 400, {"error": "Нет такой высоты ножек"}
                color = {"black": "04", "white": "06"}.get(body.get("color"), "")
                try:
                    new = sheets.legs_add(height, delta, kind, color)
                except ValueError as e:
                    return 400, {"error": str(e)}
                title = "Окрашенные ножки" if kind == "painted" else "Ножки"
                cname = {"04": " чёрные", "06": " белые"}.get(color, "")
                msg = f"✅ {title} {height}{cname}: {'+' if delta > 0 else ''}{delta} → теперь {new} шт."
                if kind == "painted" and delta > 0:  # покрасили — столько же уходит из сваренных
                    try:
                        left = sheets.legs_add(height, -delta, "welded")
                        msg += f"\n🔩 Сваренных ножек {height} списано {delta}, осталось {left} шт."
                    except Exception:
                        log.exception("Приложение: не смог списать сваренные ножки")
                log.info("Приложение: %s %s %+d -> %d (%s)", title, height, delta, new, who)
                _log_prod("paint" if kind == "painted" else "weld", "legs", f"{title} {height}{cname}", delta, who)
                return 200, {"ok": True, "message": msg}
            if path == "/api/prod/podstolya":
                shop = str(body.get("shop") or "").strip()
                article = str(body.get("article") or "").strip()
                try:
                    return 200, podstolya_change(shop, article, delta, who)
                except ValueError as e:
                    return 400, {"error": str(e)}
            if path == "/api/prod/frames":
                width = _int(body.get("width"), 0)
                if width not in sheets.frame_widths():
                    return 400, {"error": "Нет такого размера"}
                msg = "✅ " + "\n".join(_deps["frames"]([(width, delta)], f"{who} (приложение)"))
                _log_prod("weld", "frame", f"Каркас {width}", delta, who)
                return 200, {"ok": True, "message": msg}

    if method == "POST" and path.startswith("/api/keeper/") and "keeper" in tabs:
        kind = body.get("kind")
        if kind not in config.INV_TABS:
            return 400, {"error": "Выберите раздел склада"}
        with _lock:
            if path == "/api/keeper/new":
                err = _deps["inv_create"](kind, str(body.get("name") or "")[:60], str(body.get("unit") or "")[:15],
                                          _num(body.get("min")))
                return (400, {"error": err}) if err else (200, {"ok": True, "message": "✅ Позиция добавлена"})
            if path == "/api/keeper/import":
                raw = body.get("items") or []
                if not isinstance(raw, list) or not raw:
                    return 400, {"error": "Список пуст"}
                added, skipped = 0, 0
                for it in raw[:200]:
                    if not isinstance(it, dict):
                        continue
                    nm = str(it.get("name") or "").strip()[:60]
                    un = str(it.get("unit") or "").strip()[:15]
                    if not nm:
                        continue
                    err = _deps["inv_create"](kind, nm, un, _num(it.get("min")))
                    if err:
                        skipped += 1
                    else:
                        added += 1
                return 200, {"ok": True, "added": added, "skipped": skipped,
                             "message": f"✅ Добавлено: {added}" + (f", пропущено (уже были): {skipped}" if skipped else "")}
            if path == "/api/keeper/move":
                n = _num(body.get("qty"))
                if n <= 0:
                    return 400, {"error": "Укажите количество больше нуля"}
                item = next((i for i in sheets.inv_get(kind)
                             if i["row"] == _int(body.get("row"), 0) and i["name"] == body.get("name")), None)
                if not item:
                    return 409, {"error": "Список поменялся, обновите экран"}
                done, low = _deps["inv_apply"](kind, [(item, n)], 1 if body.get("sign") == "in" else -1)
                return 200, {"ok": True, "message": "✅ " + "\n".join(done + low)}

    if method == "POST" and path == "/api/revision/start" and me["role"] in ("techdir", "gendir", "admin"):
        with _lock:
            if sheets.revision_active():
                return 409, {"error": "Ревизия уже идёт"}
            items = revision_items(today)
            if not items:
                return 400, {"error": "Нечего ревизовать — остатки пусты"}
            rid = "R" + datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y%m%d%H%M%S")
            sheets.revision_start(rid, who, items)
        return 200, {"ok": True, "id": rid, "message": f"✅ Ревизия начата — {len(items)} позиций"}
    if method == "POST" and path == "/api/revision/count" and ({"prod", "keeper", "tech", "reports"} & set(tabs)):
        area = str(body.get("area") or "")
        shop = str(body.get("shop") or "")
        allowed = revision_areas_for(me["role"], shop)
        if area not in allowed:
            return 403, {"error": "Нет доступа к этой площадке"}
        rev = sheets.revision_active()
        if not rev:
            return 409, {"error": "Ревизия не идёт"}
        entries = [{"key": str(e.get("key")), "counted": _num(e.get("counted"))} for e in (body.get("items") or [])
                   if str(e.get("key") or "").strip()]
        if not entries:
            return 400, {"error": "Нет позиций для сохранения"}
        with _lock:
            n = sheets.revision_save_counts(rev["id"], area, entries, who)
        return 200, {"ok": True, "saved": n, "message": f"✅ Сохранено: {n}"}
    if method == "POST" and path == "/api/revision/send" and me["role"] in ("techdir", "admin"):
        with _lock:
            rev = sheets.revision_active()
            if not rev:
                return 409, {"error": "Активной ревизии нет"}
            n = sheets.revision_send(rev["id"], who)
        push_safe("revision", "📋 Ревизия отправлена", f"{who} отправил(а) ревизию склада на проверку",
                  _codes({"gendir"}), "keeper", group="revision")
        return 200, {"ok": True, "message": f"✅ Ревизия отправлена ген. директору — {n} позиций"}

    if method == "POST" and path == "/api/manager/device" and "manager" in tabs:
        new_code, role = norm_code(body.get("code")), body.get("role")
        if not new_code:
            return 400, {"error": "Код должен быть из 8 знаков, как на экране телефона: K7QM-2XPA"}
        if role not in ROLE_LABELS:
            return 400, {"error": "Выберите роль"}
        cur = devices(force=True).get(new_code)
        if not is_admin and (role == "admin" or (cur and role_of(new_code, cur) == "admin")):
            return 400, {"error": "Администратора назначает только администратор"}
        if not can_assign(me["role"], role):
            return 400, {"error": f"Роль «{ROLE_LABELS[role]}» выдаёт только администратор или ген. директор"}
        if cur and not is_admin:
            return 400, {"error": "Этот телефон уже добавлен. Сменить роль может только администратор"}
        with _lock:
            add_device(new_code, role, str(body.get("name") or "").strip()[:40], who)
        return 200, {"ok": True}
    if method == "POST" and path == "/api/admin/device" and is_admin:
        ed, role = norm_code(body.get("code")), body.get("role")
        cur = devices(force=True).get(ed)
        if not cur:
            return 400, {"error": "Сотрудник не найден, обновите список"}
        if role not in ROLE_LABELS:
            return 400, {"error": "Выберите роль"}
        if ed in admin_codes() and role != "admin":
            return 400, {"error": "Этот администратор задан на Bothost (ADMIN_CODES), его роль меняется только там"}
        if ed == code and role != "admin":
            return 400, {"error": "Свою роль администратора снять нельзя"}
        with _lock:
            add_device(ed, role, str(body.get("name") if body.get("name") is not None else cur["name"]).strip()[:40], who)
        return 200, {"ok": True}
    if method == "POST" and path == "/api/manager/device/remove" and "manager" in tabs:
        rm = norm_code(body.get("code"))
        if rm == code:
            return 400, {"error": "Себя удалить нельзя"}
        cur = devices(force=True).get(rm)
        if cur and role_of(rm, cur) == "admin" and (not is_admin or rm in admin_codes()):
            return 400, {"error": "Администратора убрать нельзя" if not is_admin else "Этот администратор задан на Bothost"}
        if cur and not can_assign(me["role"], role_of(rm, cur)):
            return 400, {"error": f"Сотрудника с ролью «{ROLE_LABELS[role_of(rm, cur)]}» убирает только администратор или ген. директор"}
        with _lock:
            remove_device(rm)
        return 200, {"ok": True}
    return 404, {"error": "Нет такого раздела"}


# ---------- Заявки с сайта (order.php на сайте шлёт сюда по секретному ключу SITE_ORDER_KEY)
def site_order(key: str, body: dict) -> tuple:
    """Заявка с сайта -> строка в таблице заказов (канал «САЙТ») + уведомление менеджерам в MAX."""
    import os
    secret = os.getenv("SITE_ORDER_KEY", "").strip()
    if not secret:
        return 503, {"error": "SITE_ORDER_KEY не задан"}
    if not hmac.compare_digest(secret.encode(), (key or "").encode()):
        return 403, {"error": "forbidden"}
    from pdf_parser import Order
    name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip()[:80]
    phone = re.sub(r"[^\d+()\- ]", "", str(body.get("phone") or "")).strip()[:30]
    if not name or len(re.sub(r"\D", "", phone)) < 10:
        return 422, {"error": "invalid"}
    cfg = body.get("config") if isinstance(body.get("config"), dict) else {}

    def num(k, default):
        try:
            return int(float(cfg.get(k)))
        except (TypeError, ValueError):
            return default
    width, legs = num("size", 160), num("leg", 30)
    color = {"white": "Белый", "black": "Чёрный", "graphite": "Графит"}.get(str(cfg.get("color")), "")
    code = {"Белый": "06", "Чёрный": "04"}.get(color, "")
    extra = []
    if cfg.get("headboard"):
        extra.append("изголовье X")
    if cfg.get("led"):
        extra.append("подсветка")
    if cfg.get("interior"):
        extra.append("хочет увидеть в интерьере")
    notes = "Заявка с сайта: " + name + (" · " + ", ".join(extra) if extra else "") + " · адрес уточнить"
    order_no = "S" + datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%y%m%d%H%M%S") + "-" + secrets.token_hex(2).upper()
    o = Order(kind="город", ship_date="", delivery_date="", size=f"{width}×{legs}", color=color,
              order_no=order_no, article=(f"DY.{legs}.{width}.{code}" if code else ""),
              shipment_or_phone=phone, channel="САЙТ", address=notes, qty=1)
    sheets.add_orders([o])
    text = (f"🆕 Новая заявка с сайта\n\n{name} · {phone}\n{width}×{legs} {color}".rstrip() +
            (("\n" + ", ".join(extra)) if extra else "") + f"\n№ {order_no}\nПерезвоните клиенту и уточните адрес.")
    try:
        _deps["notify"](text)  # сообщение менеджерам в MAX
    except Exception:
        log.exception("Заявка с сайта: не смог уведомить менеджеров")
    try:
        push_order_text(text)  # тот же колокольчик, что у новых заказов с площадок
    except Exception:
        log.exception("Заявка с сайта: не смог поставить уведомление в приложение")
    return 200, {"ok": True, "order_no": order_no}


def _site_lead_parts(address: str) -> tuple:
    """Имя клиента и доп. пожелания из заметки, которую сама же site_order() и записала
    («Заявка с сайта: Имя · изголовье X, хочет увидеть в интерьере · адрес уточнить»)."""
    a = address or ""
    if "Заявка с сайта:" not in a:
        return "", ""
    body = a.split("Заявка с сайта:", 1)[1].replace("· адрес уточнить", "").strip(" ·")
    parts = body.split(" · ", 1)
    return parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")


def site_requests() -> dict:
    """Экран «Заявки с сайта»: только необработанные — чтобы не терялись среди обычных заказов на «Заказах»."""
    rows = []
    for o in sheets.read_orders():
        if o["channel"] != "САЙТ" or o.get("processed"):
            continue
        name, extra = _site_lead_parts(o["address"])
        rows.append({
            "order_no": o["order_no"], "int_no": o.get("int_no", ""), "added": o["added"], "name": name,
            "phone": logic.fmt_phone(o["phone"]), "tel": re.sub(r"[^\d+]", "", (o["phone"] or "").split(",")[0]),
            "size": o["size"], "color": {"Чёрный": "black", "Белый": "white"}.get(o["color"], ""),
            "extra": extra,
        })
    rows.sort(key=lambda x: x["added"], reverse=True)
    return {"rows": rows}


# Каждое действие (кнопка «Приход», «Добавить трату», «Доставлен»…) телефон помечает своим номером. Связь оборвалась,
# телефон не получил ответ и повторил — сервер видит тот же номер и отдаёт прежний ответ, а не записывает второй раз.
ACT_KEEP_SEC = 15 * 60
_acts: dict = {}  # «код телефона:номер действия» -> {"ev": Event, "res": (код, данные) или None, "t": время}
_acts_lock = threading.Lock()


def once(key: str, run) -> tuple:
    now = time.time()
    with _acts_lock:
        for k in [k for k, v in _acts.items() if now - v["t"] > ACT_KEEP_SEC]:
            del _acts[k]
        slot = _acts.get(key)
        mine = slot is None
        if mine:
            slot = _acts[key] = {"ev": threading.Event(), "res": None, "t": now}
    if not mine:
        slot["ev"].wait(60)  # первый запрос ещё выполняется — ждём его, а не запускаем то же самое рядом
        if slot["res"] is not None:
            return slot["res"]
        return 503, {"error": "Действие ещё выполняется, обновите экран через минуту"}
    try:
        res = run()
    except Exception:
        with _acts_lock:
            _acts.pop(key, None)
        slot["ev"].set()
        raise
    if res[0] >= 500:  # не получилось (Google перегружен и т.п.) — повтор должен выполниться заново
        with _acts_lock:
            _acts.pop(key, None)
    else:
        slot["res"] = res
    slot["ev"].set()
    return res


class Handler(BaseHTTPRequestHandler):
    def _body(self) -> bytes:
        limit = 100_000
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = bytearray()
            while True:
                line = self.rfile.readline(limit + 1)
                try:
                    size = int((line or b"0").split(b";")[0].strip() or b"0", 16)
                except ValueError:
                    return b""
                if size <= 0:
                    self.rfile.readline(1024)
                    return bytes(out)
                if len(out) + size > limit:
                    return bytes(out[:limit])
                out.extend(self.rfile.read(size))
                self.rfile.readline(1024)
        return self.rfile.read(min(max(0, _int(self.headers.get("Content-Length"), 0)), limit))

    def _send(self, code: int, data: bytes, ctype: str, cache: str = "no-store", extra: dict = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # телефон не дождался ответа (свернули приложение, сменили диалог, пропала связь) — это нормально
            self.close_connection = True

    def _json(self, code: int, payload: dict) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8",
                   extra={"X-App-Build": app_build()})

    def _api(self, method: str, body: dict) -> None:
        path = self.path.split("?")[0].rstrip("/")
        act = self.headers.get("X-Action") or ""
        token = self.headers.get("X-Token") or ""
        if method == "POST" and re.fullmatch(r"[A-Za-z0-9_-]{8,64}", act) and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
            code, data = once(code_for(token) + ":" + act, lambda: self._run(method, path, body))
        else:
            code, data = self._run(method, path, body)
        self._json(code, data)

    def _run(self, method: str, path: str, body: dict) -> tuple:
        try:
            code, data = api(method, path, self.headers.get("X-Token") or "", body)
        except Exception as e:
            if "429" in str(e):  # Google: слишком много чтений за минуту — подождать и повторить
                log.warning("Приложение: лимит Google в %s", path)
                code, data = 503, {"error": "Таблица Google перегружена, повторите через минуту"}
            else:
                log.exception("Приложение: ошибка в %s", path)
                code, data = 500, {"error": "Не получилось открыть таблицу, попробуйте ещё раз"}
        return code, data

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            from urllib.parse import parse_qsl, urlsplit
            return self._api("GET", dict(parse_qsl(urlsplit(self.path).query)))
        if path == "/sw.js":
            return self._send(200, SW_JS, "text/javascript; charset=utf-8", "no-cache")
        if path == "/app/version":
            v = app_version()
            return self._json(200, v or {"code": 0})
        if path.startswith("/chat-photo/"):
            name = path.rsplit("/", 1)[-1]
            if not re.fullmatch(r"[A-Za-z0-9_-]{20,40}\.(jpg|png|webp)", name):
                return self._send(404, b"", "text/plain")
            try:
                data = (photo_dir() / name).read_bytes()
            except OSError:
                return self._send(404, b"", "text/plain")
            ctype = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[name.rsplit(".", 1)[1]]
            return self._send(200, data, ctype, "private, no-cache")
        if path in ("/health", "/ok"):
            return self._send(200, b"ok", "text/plain")
        name, ctype = STATIC.get(path, STATIC["/"])
        try:
            data = (HERE / name).read_bytes()
        except OSError:
            return self._send(200, b"ok", "text/plain")
        if name == "app.html":  # страница знает свою версию — по ней видно, что сервер уже новее
            data = data.replace(b"__APP_BUILD__", app_build().encode())
        self._send(200, data, ctype, "no-cache")

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/api/site-order":
            try:
                body = json.loads(self._body() or b"{}")
            except ValueError:
                body = {}
            try:
                code, res = site_order(self.headers.get("X-Site-Key") or "", body if isinstance(body, dict) else {})
            except Exception:
                log.exception("Заявка с сайта: ошибка")
                code, res = 500, {"error": "server"}
            return self._json(code, res)
        if path == "/api/chat/photo":
            if not token_ok(self.headers.get("X-Token") or ""):
                self.close_connection = True  # тело не читаем — закрываем соединение, а не ждём остаток чужих данных
                return self._json(403, {"error": "Телефон не добавлен"})
            size = max(0, _int(self.headers.get("Content-Length"), 0))
            if size > MAX_PHOTO:
                self.close_connection = True
                return self._json(400, {"error": "Фото больше 8 МБ"})
            data = self.rfile.read(size)
            from urllib.parse import unquote
            try:
                code, res = chat_photo(self.headers.get("X-Token") or "", data,
                                       unquote(self.headers.get("X-Caption") or ""), _int(self.headers.get("X-Reply"), 0),
                                       self.headers.get("X-Peer") or "")
            except Exception:
                log.exception("Приложение: фото в чат")
                code, res = 500, {"error": "Не получилось сохранить фото"}
            return self._json(code, res)
        if path == "/api/manager/pdf":
            if not token_ok(self.headers.get("X-Token") or ""):
                self.close_connection = True
                return self._json(403, {"error": "Телефон не добавлен"})
            size = max(0, _int(self.headers.get("Content-Length"), 0))
            if size > MAX_PDF:
                self.close_connection = True
                return self._json(400, {"error": "Файл больше 20 МБ"})
            data = self.rfile.read(size)
            from urllib.parse import unquote
            try:
                code, res = upload_pdf(self.headers.get("X-Token") or "", unquote(self.headers.get("X-Filename") or ""), data)
            except Exception:
                log.exception("Приложение: загрузка PDF")
                code, res = 500, {"error": "Не получилось обработать файл"}
            return self._json(code, res)
        if path.startswith("/api/"):
            try:
                body = json.loads(self._body() or b"{}")
            except ValueError:
                body = {}
            return self._api("POST", body if isinstance(body, dict) else {})
        self._json(404, {"error": "not found"})

    def log_message(self, *a):
        pass


_build = {"v": ""}


def app_build() -> str:
    """Версия экранов приложения — отпечаток app.html. Телефон видит её в каждом ответе сервера: поменялась после
    обновления бота — приложение само перезагружается в удобный момент (не посреди набора текста)."""
    if not _build["v"]:
        try:
            _build["v"] = hashlib.sha1((HERE / "app.html").read_bytes()).hexdigest()[:12]
        except OSError:
            _build["v"] = "0"
    return _build["v"]


def _prewarm() -> None:
    """Сразу после запуска читаем листы всех экранов, чтобы и самое первое открытие было быстрым.
    Упёрлись в минутный лимит Google (429) — ждём минуту и дочитываем то, что не успели."""
    time.sleep(5)
    t0, today = time.time(), now_date()
    todo = [("курьер", lambda: courier_data(today)), ("производство", lambda: prod_data(today)),
            ("склад", keeper_data), ("менеджер", lambda: manager_data(today)),
            ("табель", lambda: tech_data(today)), ("отчёты", reports), ("подотчёт", expense_data), ("чат", lambda: chat_list(0, ""))]
    for attempt in (1, 2):
        left = []
        for name, f in todo:
            try:
                f()
            except Exception as e:
                if "429" in str(e) and attempt == 1:
                    left.append((name, f))
                else:
                    log.warning("Прогрев: экран «%s» не прочитался: %s", name, e)
        if not left:
            break
        log.info("Прогрев: лимит Google на минуту, дочитаю через минуту: %s", ", ".join(n for n, _ in left))
        time.sleep(65)
        todo = left
    log.info("Прогрев таблицы: готово за %.1f сек", time.time() - t0)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return  # оборванное телефоном соединение — не ошибка, в лог не пишем
        log.exception("Приложение: ошибка соединения с %s", client_address[0] if client_address else "?")


def start(**hooks) -> None:
    """Запускает веб-сервер в отдельном потоке: приложение на /.
    hooks — функции бота, которые делают то же, что кнопки в MAX."""
    _deps.update(hooks)
    srv = _Server(("0.0.0.0", config.APP_PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("Приложение для сотрудников: слушаю порт %d", config.APP_PORT)
    log.info("Версия приложения (app.html): %s", app_build())
    threading.Thread(target=_update_watch, daemon=True).start()
    try:
        sheets.start_warmer()  # таблица в памяти сервера: кнопки не ждут Google
    except Exception:
        log.exception("Таблица: не смог запустить фоновое обновление")
    threading.Thread(target=sheets.safe_number_orders, daemon=True).start()  # внутренние номера AR-0001 старым заказам
    threading.Thread(target=_prewarm, daemon=True).start()
    if _feed_hook not in sheets.order_hooks:
        sheets.order_hooks.append(_feed_hook)
    threading.Thread(target=_feed_loop, daemon=True).start()
    try:
        d = photo_dir()
        old = HERE / "chat_photos"
        if old.is_dir() and old.resolve() != d.resolve():
            import shutil
            n = 0
            for f in old.iterdir():
                if f.is_file() and not (d / f.name).exists():
                    shutil.copy2(f, d / f.name)
                    n += 1
            if n:
                log.info("Фото чата: перенёс %d фото из %s в %s", n, old, d)
        try:
            with _dm_lock:
                db = _dm_db()
                made = db.execute("SELECT v FROM meta WHERE k='created'").fetchone()
                if not made:
                    db.execute("INSERT INTO meta VALUES('created', ?)", (_stamp(),))
                    db.commit()
                    made = (_stamp(),)
                n = db.execute("SELECT COUNT(*) FROM dm").fetchone()[0]
            log.info("Личные сообщения: база %s, создана %s, сообщений %d", data_dir() / "messages.sqlite3", made[0], n)
        except Exception:
            log.exception("Личные сообщения: не открыл базу")
        if dm_persistent():
            log.info("Фото чата: %s (постоянная папка)", d)
        else:
            log.warning("Фото чата: %s — папка не постоянная, фото могут пропасть при обновлении", d)
    except Exception:
        log.exception("Фото чата: не смог создать папку")
