"""Фоновая синхронизация Google Таблиц -> PostgreSQL (этап 3: постоянное зеркало).

Работает в отдельном daemon-потоке и включается только при заданном DATABASE_URL.
Google Таблицы не изменяет (только чтение). При любой ошибке PostgreSQL просто
логирует её и повторяет попытку на следующем цикле, не останавливая бота.
"""
import logging
import os
import threading
import time

import db
import migrate_to_pg
import sheets

log = logging.getLogger("orders-bot")

_started = False
_lock = threading.Lock()
_state = {"ok": False, "last_at": "", "tabs_ok": 0, "tabs_fail": 0, "last_error": ""}


def _interval_sec() -> int:
    try:
        mins = max(1, int(os.getenv("PG_SYNC_MINUTES", "15")))
    except ValueError:
        mins = 15
    return mins * 60


def status() -> dict:
    with _lock:
        return dict(_state)


def sync_once() -> dict:
    """Выполняет один проход синхронизации всех листов в PostgreSQL."""
    if not db.enabled():
        return {"ok": False, "error": "DATABASE_URL не задан"}
    import config
    # Модули, которые уже работают напрямую с PostgreSQL (не перезаписывать из Google Таблиц)
    SKIP_TABS = {
        "Чат", "Приложение",
        config.SHEET_TAB or "Заказы",
        config.SETTINGS_TAB, config.USERS_TAB, config.GROUPS_TAB,
        config.RETURNS_TAB, config.REVISION_TAB,
    }
    ok, fail = 0, 0
    worksheets = sheets.get_book().worksheets()
    for ws in worksheets:
        title = ws.title
        if title in SKIP_TABS:
            continue
        try:
            values = ws.get_all_values()
            with db.conn() as c:
                with c.cursor() as cur:
                    n_dst = migrate_to_pg._sync_snapshot(cur, title, values)
                    migrate_to_pg._sync_typed(cur, title, values)
                    st = "ok" if n_dst == len(values) else "mismatch"
                    cur.execute(
                        "INSERT INTO sync_log (source, tab_name, rows_src, rows_dst, status) "
                        "VALUES ('auto', %s, %s, %s, %s)",
                        (title, len(values), n_dst, st),
                    )
                c.commit()
            ok += 1
        except Exception:
            fail += 1
            log.exception("PostgreSQL sync: ошибка листа %s", title)
    ts = time.strftime("%d.%m.%Y %H:%M")
    with _lock:
        _state.update(ok=(fail == 0), last_at=ts, tabs_ok=ok, tabs_fail=fail, last_error="")
    log.info("PostgreSQL sync: готово (успешно %d, ошибок %d)", ok, fail)
    return {"ok": fail == 0, "tabs_ok": ok, "tabs_fail": fail, "last_at": ts}


def sync_sqlite_to_pg() -> dict:
    """Зеркалирует все таблицы из локального /app/data/messages.sqlite3 в PostgreSQL (идемпотентно)."""
    import sqlite3
    from pathlib import Path
    if not db.enabled():
        return {"ok": False, "error": "DATABASE_URL не задан"}
    sqlite_path = Path("data/messages.sqlite3")
    if not sqlite_path.exists():
        return {"ok": False, "error": f"{sqlite_path} не найден"}
    sconn = sqlite3.connect(str(sqlite_path))
    try:
        def rows_of(sql):
            try:
                return sconn.execute(sql).fetchall()
            except sqlite3.OperationalError:
                return []

        dm_rows = rows_of("SELECT id, t, a, b, text, photo, reply, edited, deleted, rev FROM dm")
        dm_read = rows_of("SELECT code, peer, last FROM dm_read")
        meta = rows_of("SELECT k, v FROM meta")
        chat_read = rows_of("SELECT code, last FROM chat_read")
        feed = rows_of("SELECT id, t, ts, kind, no, channel, title, body FROM feed")
        feed_seen = rows_of("SELECT no, state FROM feed_seen")
        feed_read = rows_of("SELECT code, last FROM feed_read")
        admins = rows_of("SELECT code, by, t FROM app_admins")
    finally:
        sconn.close()

    with db.conn() as c:
        with c.cursor() as cur:
            for tbl in ("dm", "dm_read", "dm_meta", "chat_read", "feed", "feed_seen", "feed_read", "app_admins"):
                cur.execute(f"DELETE FROM {tbl}")
            if dm_rows:
                cur.executemany(
                    "INSERT INTO dm (id, t, a, b, text, photo, reply, edited, deleted, rev) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    dm_rows,
                )
            if dm_read:
                cur.executemany("INSERT INTO dm_read (code, peer, last_id) VALUES (%s,%s,%s)", dm_read)
            if meta:
                cur.executemany("INSERT INTO dm_meta (k, v) VALUES (%s,%s)", meta)
            if chat_read:
                cur.executemany("INSERT INTO chat_read (code, last_id) VALUES (%s,%s)", chat_read)
            if feed:
                cur.executemany(
                    "INSERT INTO feed (id, t, ts, kind, no, channel, title, body) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    feed,
                )
            if feed_seen:
                cur.executemany("INSERT INTO feed_seen (no, state) VALUES (%s,%s)", feed_seen)
            if feed_read:
                cur.executemany("INSERT INTO feed_read (code, last_id) VALUES (%s,%s)", feed_read)
            if admins:
                cur.executemany("INSERT INTO app_admins (code, by_who, t) VALUES (%s,%s,%s)", admins)
        c.commit()
    log.info("PostgreSQL sqlite-sync: dm=%d, feed=%d, admins=%d", len(dm_rows), len(feed), len(admins))
    return {"ok": True, "dm": len(dm_rows), "feed": len(feed), "admins": len(admins)}


def _loop() -> None:
    try:
        db.init_schema()
        info = db.healthcheck()
        log.info("PostgreSQL: подключено (таблиц: %d)", info["tables"])
    except Exception as e:
        with _lock:
            _state.update(ok=False, last_error=str(e)[:200])
        log.exception("PostgreSQL: не удалось инициализировать схему")
    interval = _interval_sec()
    time.sleep(15)  # быстро делаем первую синхронизацию после старта
    while True:
        try:
            sync_sqlite_to_pg()
        except Exception:
            log.exception("PostgreSQL sqlite-sync: сбой")
        try:
            sync_once()
        except Exception as e:
            with _lock:
                _state.update(ok=False, last_error=str(e)[:200])
            log.exception("PostgreSQL sync: сбой цикла")
        time.sleep(interval)


def start() -> bool:
    """Запускает фоновую синхронизацию, если задан DATABASE_URL."""
    global _started
    if not db.enabled():
        log.info("PostgreSQL: DATABASE_URL не задан, фоновая синхронизация выключена")
        return False
    with _lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, daemon=True, name="pg-sync").start()
    log.info("PostgreSQL: фоновая синхронизация включена (раз в %d мин.)", _interval_sec() // 60)
    return True
