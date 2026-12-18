"""Слой работы с PostgreSQL для Arkenstone (этап 1: схема, подключение, проверка).

Подключение включается только если задана переменная окружения DATABASE_URL.
Пока Google Таблицы остаются основным источником и далее будут работать как
одностороннее зеркало / запасной вариант.
"""
import logging
import os
import threading
from contextlib import contextmanager

log = logging.getLogger("orders-bot")

_pool = None
_pool_lock = threading.Lock()


def database_url() -> str:
    return (os.getenv("DATABASE_URL") or "").strip()


def enabled() -> bool:
    return bool(database_url())


def _get_pool():
    global _pool
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is not None:
            return _pool
        url = database_url()
        if not url:
            raise RuntimeError("DATABASE_URL не задан")
        from psycopg_pool import ConnectionPool
        _pool = ConnectionPool(url, min_size=1, max_size=8, open=True)
        return _pool


@contextmanager
def conn():
    """Контекстный менеджер для соединения PostgreSQL из пула."""
    pool = _get_pool()
    with pool.connection() as c:
        yield c


# Универсальная схема под все ~28 листов Google Таблиц + строгие таблицы для горячих сущностей.
# Исходные строки дополнительно сохраняются в JSONB для 100% lossless-переноса и сверки.
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sheet_snapshots (
    tab_name    TEXT NOT NULL,
    row_num     INTEGER NOT NULL,
    row_data    JSONB NOT NULL,
    synced_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tab_name, row_num)
);

CREATE TABLE IF NOT EXISTS orders (
    id              BIGSERIAL PRIMARY KEY,
    order_no        TEXT NOT NULL,
    int_no          TEXT NOT NULL DEFAULT '',
    kind            TEXT NOT NULL DEFAULT '',
    channel         TEXT NOT NULL DEFAULT '',
    ship_date       TEXT NOT NULL DEFAULT '',
    delivery_date   TEXT NOT NULL DEFAULT '',
    size            TEXT NOT NULL DEFAULT '',
    color           TEXT NOT NULL DEFAULT '',
    article         TEXT NOT NULL DEFAULT '',
    qty             INTEGER NOT NULL DEFAULT 1,
    phone           TEXT NOT NULL DEFAULT '',
    address         TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT '',
    client_name     TEXT NOT NULL DEFAULT '',
    comment         TEXT NOT NULL DEFAULT '',
    raw_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_orders_order_no ON orders(order_no);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);

CREATE TABLE IF NOT EXISTS bot_users (
    user_id     BIGINT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    role        TEXT NOT NULL DEFAULT '',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS bot_groups (
    chat_id     BIGINT PRIMARY KEY,
    chat_type   TEXT NOT NULL DEFAULT 'chat',
    added_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS app_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL DEFAULT '',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS app_devices (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    role        TEXT NOT NULL DEFAULT '',
    added_at    TEXT NOT NULL DEFAULT '',
    added_by    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS returns_log (
    id          BIGSERIAL PRIMARY KEY,
    row_num     INTEGER,
    ret_date    TEXT NOT NULL DEFAULT '',
    ret_type    TEXT NOT NULL DEFAULT '',
    size        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS revisions (
    id          BIGSERIAL PRIMARY KEY,
    rev_id      TEXT NOT NULL,
    started     TEXT NOT NULL DEFAULT '',
    started_by  TEXT NOT NULL DEFAULT '',
    area        TEXT NOT NULL DEFAULT '',
    area_label  TEXT NOT NULL DEFAULT '',
    item_key    TEXT NOT NULL DEFAULT '',
    name        TEXT NOT NULL DEFAULT '',
    unit        TEXT NOT NULL DEFAULT '',
    system_qty  TEXT NOT NULL DEFAULT '',
    counted     TEXT NOT NULL DEFAULT '',
    counted_by  TEXT NOT NULL DEFAULT '',
    counted_at  TEXT NOT NULL DEFAULT '',
    sent        TEXT NOT NULL DEFAULT '',
    sent_by     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_revisions_rev_id ON revisions(rev_id);

CREATE TABLE IF NOT EXISTS chat_messages (
    id          BIGSERIAL PRIMARY KEY,
    ts          TEXT NOT NULL DEFAULT '',
    code        TEXT NOT NULL DEFAULT '',
    name        TEXT NOT NULL DEFAULT '',
    role        TEXT NOT NULL DEFAULT '',
    message     TEXT NOT NULL DEFAULT '',
    edited      TEXT NOT NULL DEFAULT '',
    reply_to    TEXT NOT NULL DEFAULT '',
    photo       TEXT NOT NULL DEFAULT '',
    deleted     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sync_log (
    id          BIGSERIAL PRIMARY KEY,
    source      TEXT NOT NULL,
    tab_name    TEXT NOT NULL,
    rows_src    INTEGER NOT NULL,
    rows_dst    INTEGER NOT NULL,
    status      TEXT NOT NULL,
    details     TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def init_schema() -> None:
    """Создаёт все таблицы и индексы (идемпотентно)."""
    with conn() as c:
        with c.cursor() as cur:
            cur.execute(SCHEMA_SQL)
        c.commit()
    log.info("PostgreSQL: схема инициализирована")


def healthcheck() -> dict:
    """Проверяет соединение с PostgreSQL и возвращает версию и число таблиц."""
    with conn() as c:
        with c.cursor() as cur:
            cur.execute("SELECT version()")
            ver = cur.fetchone()[0]
            cur.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'"
            )
            tables = cur.fetchone()[0]
    return {"ok": True, "version": ver, "tables": tables}
