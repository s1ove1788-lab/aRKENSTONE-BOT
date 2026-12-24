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


def export_pg_to_sheets() -> dict:
    """Односторонняя выгрузка PostgreSQL -> Google Таблицы (раз в сутки в 00:00 МСК).
    Google Таблицы НИЧЕГО не перезаписывают обратно в PostgreSQL."""
    if not db.enabled():
        return {"ok": False, "error": "DATABASE_URL не задан"}
    import json
    import config
    exported = {}
    # 1. Заказы (orders -> основной лист)
    try:
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("SELECT raw_json FROM orders ORDER BY id ASC")
                pg_orders = [r[0] if isinstance(r[0], dict) else json.loads(r[0]) for r in cur.fetchall()]
        ws = sheets.orders_ws()
        lay = sheets.layout()
        header = ws.row_values(1)
        width = max(len(header), max(lay.values(), default=0) + 1)
        rows = [header + [""] * (width - len(header))] if header else []
        for o in pg_orders:
            row = [""] * width
            for key, col in lay.items():
                if col < width:
                    val = o.get(key, "")
                    row[col] = "" if val is None else val
            rows.append(row)
        if rows:
            with sheets.write_lock:
                ws.clear()
                ws.update(values=rows, range_name="A1", value_input_option="RAW")
                sheets._colored.clear()
        exported["orders"] = len(pg_orders)
    except Exception:
        log.exception("Ночная выгрузка orders -> Google Таблицы: ошибка")
    # 2. Журнал цехов (prod_log -> лист «Журнал цехов»)
    try:
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "SELECT to_char(created_at AT TIME ZONE %s, 'DD.MM.YYYY HH24:MI'), shop, item_kind, item_name, delta, who "
                    "FROM prod_log ORDER BY created_at DESC LIMIT 5000",
                    (config.TIMEZONE,),
                )
                pl_rows = cur.fetchall()
        pws = sheets._tab("Журнал цехов", ["Дата и время", "Цех", "Тип", "Позиция", "Количество", "Кто"])
        data = [["Дата и время", "Цех", "Тип", "Позиция", "Количество", "Кто"]] + [list(r) for r in pl_rows]
        with sheets.write_lock:
            pws.clear()
            pws.update(values=data, range_name="A1", value_input_option="RAW")
        exported["prod_log"] = len(pl_rows)
    except Exception:
        log.exception("Ночная выгрузка prod_log -> Google Таблицы: ошибка")
    # 3. Остатки подстольев (podstolya_stock -> лист «Подстолья»)
    try:
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("SELECT shop, article, qty, to_char(updated_at AT TIME ZONE %s, 'DD.MM.YYYY HH24:MI') FROM podstolya_stock ORDER BY shop, article", (config.TIMEZONE,))
                ps_rows = cur.fetchall()
        sws = sheets._tab("Подстолья", ["Цех", "Тип", "Количество", "Обновлено"])
        data = [["Цех", "Тип", "Количество", "Обновлено"]] + [list(r) for r in ps_rows]
        with sheets.write_lock:
            sws.clear()
            sws.update(values=data, range_name="A1", value_input_option="RAW")
        exported["podstolya"] = len(ps_rows)
    except Exception:
        log.exception("Ночная выгрузка podstolya_stock -> Google Таблицы: ошибка")
    log.info(
        "PostgreSQL → Google Таблицы (ночная выгрузка): orders=%s, prod_log=%s, podstolya=%s",
        exported.get("orders", "err"), exported.get("prod_log", "err"), exported.get("podstolya", "err"),
    )
    return {"ok": True, **exported}


def _export_hour() -> int:
    try:
        return int(os.getenv("PG_EXPORT_HOUR", "0")) % 24
    except ValueError:
        return 0


def _loop() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import config
    try:
        db.init_schema()
        info = db.healthcheck()
        log.info("PostgreSQL: подключено (таблиц: %d)", info["tables"])
    except Exception as e:
        with _lock:
            _state.update(ok=False, last_error=str(e)[:200])
        log.exception("PostgreSQL: не удалось инициализировать схему")
    interval = _interval_sec()
    last_export_day = None
    time.sleep(15)
    while True:
        try:
            sync_sqlite_to_pg()
        except Exception:
            log.exception("PostgreSQL sqlite-sync: сбой")
        # Односторонняя выгрузка PostgreSQL -> Google Таблицы строго 1 раз в сутки в PG_EXPORT_HOUR (по умолчанию 00:00 МСК).
        # Чтение из Google Таблиц в PostgreSQL ОТКЛЮЧЕНО — база не перезаписывается таблицами!
        try:
            now_msk = datetime.now(ZoneInfo(config.TIMEZONE))
            if now_msk.hour == _export_hour() and now_msk.date() != last_export_day:
                last_export_day = now_msk.date()
                res = export_pg_to_sheets()
                ts = now_msk.strftime("%d.%m.%Y %H:%M")
                with _lock:
                    _state.update(ok=bool(res.get("ok")), last_at=ts, last_error="")
        except Exception as e:
            with _lock:
                _state.update(ok=False, last_error=str(e)[:200])
            log.exception("PostgreSQL ночная выгрузка в Google Таблицы: сбой")
        time.sleep(min(interval, 300))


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
    log.info("PostgreSQL: Google Таблицы отвязаны от чтения; ночная выгрузка в %02d:00 МСК", _export_hour())
    return True
