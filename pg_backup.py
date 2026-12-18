"""Автоматический бэкап всех таблиц PostgreSQL в сжатые файлы JSON.GZ (без зависимости от pg_dump).

Сохраняет резервные копии в /app/data/backups/ (папка сохраняется при пересборках на BotHost).
Автоматически хранит последние PG_BACKUP_KEEP (по умолчанию 14) копий и удаляет старые.

Запуск вручную:
    python pg_backup.py --now                     # сделать бэкап прямо сейчас
    python pg_backup.py --list                    # список доступных копий
    python pg_backup.py --restore <путь.json.gz>  # восстановить таблицы из копии
"""
import argparse
import gzip
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import config
import db

log = logging.getLogger("orders-bot")

_started = False
_lock = threading.Lock()

# Порядок безопасного восстановления (все независимые таблицы, без FK)
BACKUP_TABLES = [
    "sheet_snapshots",
    "orders",
    "bot_users",
    "bot_groups",
    "app_settings",
    "app_devices",
    "returns_log",
    "revisions",
    "chat_messages",
    "dm",
    "dm_read",
    "dm_meta",
    "chat_read",
    "feed",
    "feed_seen",
    "feed_read",
    "app_admins",
    "sync_log",
]


def backup_dir() -> Path:
    d = Path(os.getenv("PG_BACKUP_DIR", "data/backups"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _keep_count() -> int:
    try:
        return max(1, int(os.getenv("PG_BACKUP_KEEP", "14")))
    except ValueError:
        return 14


def _backup_hour() -> int:
    try:
        return min(23, max(0, int(os.getenv("PG_BACKUP_HOUR", "3"))))
    except ValueError:
        return 3


def _json_default(obj):
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return str(obj)


def _prune() -> int:
    files = sorted(backup_dir().glob("pg_backup_*.json.gz"))
    keep = _keep_count()
    removed = 0
    for old in files[:-keep]:
        try:
            old.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def create_backup() -> dict:
    """Выгружает все таблицы PostgreSQL в сжатый JSON.GZ и возвращает отчёт."""
    if not db.enabled():
        return {"ok": False, "error": "DATABASE_URL не задан"}
    now = datetime.now(ZoneInfo(config.TIMEZONE))
    fname = f"pg_backup_{now.strftime('%Y%m%d_%H%M%S')}.json.gz"
    path = backup_dir() / fname
    tmp = path.with_suffix(".tmp")

    dump = {"created_at": now.isoformat(), "tables": {}}
    counts = {}
    with db.conn() as c:
        with c.cursor() as cur:
            for tbl in BACKUP_TABLES:
                try:
                    cur.execute(f"SELECT * FROM {tbl}")
                    cols = [desc[0] for desc in cur.description]
                    rows = cur.fetchall()
                    dump["tables"][tbl] = {"cols": cols, "rows": rows}
                    counts[tbl] = len(rows)
                except Exception as e:
                    c.rollback()
                    log.warning("PG backup: пропуск таблицы %s (%s)", tbl, e)

    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(dump, f, ensure_ascii=False, default=_json_default)
    tmp.replace(path)
    removed = _prune()
    size_kb = round(path.stat().st_size / 1024, 1)
    total_rows = sum(counts.values())
    total_files = len(list(backup_dir().glob("pg_backup_*.json.gz")))
    log.info(
        "PostgreSQL бэкап создан: %s (%.1f KB, таблиц: %d, строк: %d, копий: %d, удалено старых: %d)",
        fname, size_kb, len(counts), total_rows, total_files, removed,
    )
    return {
        "ok": True, "file": str(path), "name": fname,
        "size_kb": size_kb, "tables": len(counts),
        "rows": total_rows, "counts": counts, "kept": total_files,
    }


def list_backups() -> list:
    files = sorted(backup_dir().glob("pg_backup_*.json.gz"), reverse=True)
    return [{"name": f.name, "size_kb": round(f.stat().st_size / 1024, 1)} for f in files]


def restore_backup(path_str: str) -> dict:
    """Восстанавливает таблицы PostgreSQL из указанного файла .json.gz (идемпотентно)."""
    if not db.enabled():
        return {"ok": False, "error": "DATABASE_URL не задан"}
    path = Path(path_str)
    if not path.exists():
        return {"ok": False, "error": f"Файл не найден: {path}"}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        dump = json.load(f)
    tables = dump.get("tables") or {}
    db.init_schema()
    restored = {}
    with db.conn() as c:
        with c.cursor() as cur:
            for tbl, payload in tables.items():
                if tbl not in BACKUP_TABLES:
                    continue
                cols = payload.get("cols") or []
                rows = payload.get("rows") or []
                if not cols:
                    continue
                cur.execute(f"DELETE FROM {tbl}")
                if rows:
                    col_sql = ", ".join(cols)
                    ph = ", ".join(["%s"] * len(cols))
                    jsonb_idxs = {i for i, cn in enumerate(cols) if cn in ("row_data", "raw_json")}
                    norm_rows = []
                    for r in rows:
                        nr = list(r)
                        for idx in jsonb_idxs:
                            if idx < len(nr) and not isinstance(nr[idx], str):
                                nr[idx] = json.dumps(nr[idx], ensure_ascii=False)
                        norm_rows.append(tuple(nr))
                    cur.executemany(f"INSERT INTO {tbl} ({col_sql}) VALUES ({ph})", norm_rows)
                restored[tbl] = len(rows)
        c.commit()
    return {"ok": True, "created_at": dump.get("created_at"), "restored": restored}


def _has_today_backup() -> bool:
    prefix = "pg_backup_" + datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y%m%d")
    return any(backup_dir().glob(f"{prefix}*.json.gz"))


def _loop() -> None:
    time.sleep(60)  # даём первой синхронизации заполнить таблицы после старта
    if not _has_today_backup():
        try:
            create_backup()
        except Exception:
            log.exception("PostgreSQL автобэкап при старте: ошибка")
    while True:
        time.sleep(600)  # проверяем раз в 10 минут
        try:
            now = datetime.now(ZoneInfo(config.TIMEZONE))
            if now.hour >= _backup_hour() and not _has_today_backup():
                create_backup()
        except Exception:
            log.exception("PostgreSQL автобэкап: ошибка")


def start() -> bool:
    global _started
    if not db.enabled():
        return False
    with _lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, daemon=True, name="pg-backup").start()
    log.info("PostgreSQL: автобэкап включён (каждый день в %02d:00, хранение %d копий)", _backup_hour(), _keep_count())
    return True


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Бэкап и восстановление PostgreSQL")
    ap.add_argument("--now", action="store_true", help="Создать бэкап прямо сейчас")
    ap.add_argument("--list", action="store_true", help="Показать список бэкапов")
    ap.add_argument("--restore", type=str, help="Восстановить из .json.gz")
    args = ap.parse_args()
    if args.list:
        for f in list_backups():
            print(f"  - {f['name']} ({f['size_kb']} KB)")
        return 0
    if args.restore:
        res = restore_backup(args.restore)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    res = create_backup()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
