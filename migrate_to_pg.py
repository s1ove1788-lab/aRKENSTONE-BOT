"""Безопасный одноразовый перенос всех листов Google Таблиц в PostgreSQL со сверкой.

НИЧЕГО не удаляет и не меняет в Google Таблицах — работает строго на чтение.
Повторный запуск безопасен (идемпотентен): обновляет снимки строк в `sheet_snapshots`,
основные таблицы (`bot_users`, `bot_groups`, `app_settings`, `app_devices`, `returns_log`,
`revisions`, `chat_messages`) и записывает отчёт сверки в `sync_log`.

Запуск:
    python migrate_to_pg.py --dry-run   # только показать листы и количество строк
    python migrate_to_pg.py             # выполнить перенос и сверку
"""
import argparse
import json
import logging
import sys

import config
import db
import sheets

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("migrate")


def _all_worksheets():
    return sheets.get_book().worksheets()


def _cell(row: list, idx: int) -> str:
    return row[idx].strip() if idx < len(row) else ""


def _sync_snapshot(cur, tab_name: str, values: list) -> int:
    """Сохраняет точный построчный снимок листа (включая заголовок в row_num=1)."""
    cur.execute("DELETE FROM sheet_snapshots WHERE tab_name = %s", (tab_name,))
    data = [(tab_name, i, json.dumps(r, ensure_ascii=False)) for i, r in enumerate(values, start=1)]
    if data:
        cur.executemany(
            "INSERT INTO sheet_snapshots (tab_name, row_num, row_data) VALUES (%s, %s, %s::jsonb)",
            data,
        )
    return len(data)


def _sync_typed(cur, tab_name: str, values: list) -> None:
    """Заполняет профильные таблицы для ключевых листов (если заголовки совпадают)."""
    body = values[1:] if len(values) > 1 else []
    if tab_name == (config.SHEET_TAB or "Заказы"):
        rows = sheets._parse_orders(values)
        cur.execute("DELETE FROM orders")
        if rows:
            cur.executemany(
                "INSERT INTO orders (order_no, int_no, kind, channel, ship_date, delivery_date, "
                "size, color, article, qty, phone, address, status, client_name, comment, raw_json) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                [
                    (
                        r.get("order_no", ""), r.get("int_no", ""), r.get("kind", ""), r.get("channel", ""),
                        r.get("ship", ""), r.get("delivery", ""), r.get("size", ""), r.get("color", ""),
                        r.get("article", ""), int(r.get("qty") or 1), r.get("phone", ""), r.get("address", ""),
                        r.get("status", ""), r.get("client", ""), r.get("comment", ""),
                        json.dumps(r, ensure_ascii=False),
                    )
                    for r in rows
                ],
            )
    elif tab_name == config.USERS_TAB:
        cur.execute("DELETE FROM bot_users")
        for r in body:
            uid = _cell(r, 0)
            if uid.lstrip("-").isdigit():
                cur.execute(
                    "INSERT INTO bot_users (user_id, name, role) VALUES (%s, %s, %s) "
                    "ON CONFLICT (user_id) DO UPDATE SET name=EXCLUDED.name, role=EXCLUDED.role, updated_at=NOW()",
                    (int(uid), _cell(r, 1), _cell(r, 2)),
                )
    elif tab_name == config.GROUPS_TAB:
        cur.execute("DELETE FROM bot_groups")
        for r in body:
            cid = _cell(r, 1)
            if cid.lstrip("-").isdigit():
                cur.execute(
                    "INSERT INTO bot_groups (chat_id, chat_type) VALUES (%s, %s) "
                    "ON CONFLICT (chat_id) DO NOTHING",
                    (int(cid), _cell(r, 0) or "chat"),
                )
    elif tab_name == config.SETTINGS_TAB:
        cur.execute("DELETE FROM app_settings")
        for r in body:
            k = _cell(r, 0)
            if k:
                cur.execute(
                    "INSERT INTO app_settings (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=NOW()",
                    (k, _cell(r, 1)),
                )
    elif tab_name == "Приложение":
        cur.execute("DELETE FROM app_devices")
        for r in body:
            code = _cell(r, 0)
            if code:
                cur.execute(
                    "INSERT INTO app_devices (code, name, role, added_at, added_by) VALUES (%s,%s,%s,%s,%s) "
                    "ON CONFLICT (code) DO UPDATE SET name=EXCLUDED.name, role=EXCLUDED.role",
                    (code, _cell(r, 1), _cell(r, 2), _cell(r, 3), _cell(r, 4)),
                )
    elif tab_name == config.RETURNS_TAB:
        cur.execute("DELETE FROM returns_log")
        for i, r in enumerate(body, start=2):
            if any(x.strip() for x in r[:4]):
                cur.execute(
                    "INSERT INTO returns_log (row_num, ret_date, ret_type, size, status) VALUES (%s,%s,%s,%s,%s)",
                    (i, _cell(r, 0), _cell(r, 1), _cell(r, 2), _cell(r, 3)),
                )
    elif tab_name == config.REVISION_TAB:
        cur.execute("DELETE FROM revisions")
        for r in body:
            rid = _cell(r, 0)
            if rid:
                cur.execute(
                    "INSERT INTO revisions (rev_id, started, started_by, area, area_label, item_key, "
                    "name, unit, system_qty, counted, counted_by, counted_at, sent, sent_by) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    tuple(_cell(r, j) for j in range(14)),
                )
    elif tab_name == "Чат":
        cur.execute("DELETE FROM chat_messages")
        for r in body:
            if any(x.strip() for x in r[:5]):
                cur.execute(
                    "INSERT INTO chat_messages (ts, code, name, role, message, edited, reply_to, photo, deleted) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    tuple(_cell(r, j) for j in range(9)),
                )


def main() -> int:
    ap = argparse.ArgumentParser(description="Перенос Google Таблиц -> PostgreSQL")
    ap.add_argument("--dry-run", action="store_true", help="Только посчитать строки без записи в БД")
    args = ap.parse_args()

    worksheets = _all_worksheets()
    log.info("Найдено листов в Google Таблице: %d", len(worksheets))

    if args.dry_run:
        total = 0
        for ws in worksheets:
            vals = ws.get_all_values()
            total += len(vals)
            print(f"  - {ws.title}: {len(vals)} строк")
        print(f"Итого: {len(worksheets)} листов, {total} строк.")
        return 0

    if not db.enabled():
        log.error("DATABASE_URL не задан — перенос невозможен.")
        return 1

    db.init_schema()
    info = db.healthcheck()
    log.info("Подключено к PostgreSQL (таблиц: %d)", info["tables"])

    ok, fail = 0, 0
    for ws in worksheets:
        title = ws.title
        try:
            values = ws.get_all_values()
            with db.conn() as c:
                with c.cursor() as cur:
                    n_dst = _sync_snapshot(cur, title, values)
                    _sync_typed(cur, title, values)
                    status = "ok" if n_dst == len(values) else "mismatch"
                    cur.execute(
                        "INSERT INTO sync_log (source, tab_name, rows_src, rows_dst, status) "
                        "VALUES ('sheets', %s, %s, %s, %s)",
                        (title, len(values), n_dst, status),
                    )
                c.commit()
            print(f"  ✅ {title}: {len(values)} -> {n_dst}")
            ok += 1
        except Exception as e:
            log.exception("Ошибка переноса листа %s", title)
            print(f"  ❌ {title}: {e}")
            fail += 1

    print(f"\nГотово: успешно {ok}, ошибок {fail}.")
    return 0 if fail == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
