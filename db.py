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

CREATE TABLE IF NOT EXISTS prod_log (
    id          BIGSERIAL PRIMARY KEY,
    shop        TEXT NOT NULL,
    item_kind   TEXT NOT NULL,
    item_name   TEXT NOT NULL,
    delta       INTEGER NOT NULL,
    who         TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_prod_log_shop_date ON prod_log(shop, created_at DESC);

-- Таблицы из локального messages.sqlite3 (личные сообщения, лента уведомлений, права админов)
CREATE TABLE IF NOT EXISTS dm (
    id          BIGINT PRIMARY KEY,
    t           TEXT NOT NULL DEFAULT '',
    a           TEXT NOT NULL DEFAULT '',
    b           TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    photo       TEXT NOT NULL DEFAULT '',
    reply       INTEGER NOT NULL DEFAULT 0,
    edited      TEXT NOT NULL DEFAULT '',
    deleted     INTEGER NOT NULL DEFAULT 0,
    rev         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_dm_ab ON dm(a, b);
CREATE INDEX IF NOT EXISTS idx_dm_rev ON dm(rev);

CREATE TABLE IF NOT EXISTS dm_read (
    code        TEXT NOT NULL,
    peer        TEXT NOT NULL,
    last_id     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (code, peer)
);

CREATE TABLE IF NOT EXISTS dm_meta (
    k           TEXT PRIMARY KEY,
    v           TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS chat_read (
    code        TEXT PRIMARY KEY,
    last_id     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS feed (
    id          BIGINT PRIMARY KEY,
    t           TEXT NOT NULL DEFAULT '',
    ts          DOUBLE PRECISION NOT NULL DEFAULT 0,
    kind        TEXT NOT NULL DEFAULT '',
    no          TEXT NOT NULL DEFAULT '',
    channel     TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    body        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS feed_seen (
    no          TEXT PRIMARY KEY,
    state       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS feed_read (
    code        TEXT PRIMARY KEY,
    last_id     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS app_admins (
    code        TEXT PRIMARY KEY,
    by_who      TEXT NOT NULL DEFAULT '',
    t           TEXT NOT NULL DEFAULT ''
);

-- Заготовка под будущие нормы расхода деталей на подстолья (пока пустая)
CREATE TABLE IF NOT EXISTS podstolya_bom (
    article     TEXT NOT NULL,
    part_name   TEXT NOT NULL,
    qty         DOUBLE PRECISION NOT NULL DEFAULT 0,
    unit        TEXT NOT NULL DEFAULT 'шт.',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (article, part_name)
);

-- Остатки подстольев по цехам: weld (сварочный), paint (малярный), pack (упаковочный)
CREATE TABLE IF NOT EXISTS podstolya_stock (
    shop        TEXT NOT NULL,
    article     TEXT NOT NULL,
    qty         INTEGER NOT NULL DEFAULT 0,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (shop, article)
);
"""


def init_schema() -> None:
    """Создаёт все таблицы и индексы (идемпотентно)."""
    with conn() as c:
        with c.cursor() as cur:
            cur.execute(SCHEMA_SQL)
        c.commit()
    log.info("PostgreSQL: схема инициализирована")


def snapshot_get(tab_name: str) -> list:
    """Возвращает строки листа из PostgreSQL (sheet_snapshots), отсортированные по row_num."""
    import json
    with conn() as c:
        with c.cursor() as cur:
            cur.execute(
                "SELECT row_data FROM sheet_snapshots WHERE tab_name = %s ORDER BY row_num ASC",
                (tab_name,),
            )
            return [r[0] if isinstance(r[0], list) else json.loads(r[0]) for r in cur.fetchall()]


def snapshot_set(tab_name: str, values: list) -> None:
    """Сохраняет снимок листа в PostgreSQL (sheet_snapshots)."""
    import json
    data = [(tab_name, i, json.dumps(r, ensure_ascii=False)) for i, r in enumerate(values, start=1)]
    with conn() as c:
        with c.cursor() as cur:
            cur.execute("DELETE FROM sheet_snapshots WHERE tab_name = %s", (tab_name,))
            if data:
                cur.executemany(
                    "INSERT INTO sheet_snapshots (tab_name, row_num, row_data) VALUES (%s, %s, %s::jsonb)",
                    data,
                )
        c.commit()


def log_prod(shop: str, item_kind: str, item_name: str, delta: int, who: str = "") -> None:
    """Записывает действие цеха в журнал prod_log."""
    if not delta:
        return
    with conn() as c:
        with c.cursor() as cur:
            cur.execute(
                "INSERT INTO prod_log (shop, item_kind, item_name, delta, who) VALUES (%s, %s, %s, %s, %s)",
                (shop, item_kind, item_name, int(delta), (who or "").strip()[:80]),
            )
        c.commit()


def get_prod_log(shop: str, date_from: str = "", date_to: str = "", tz_name: str = "Europe/Moscow", limit: int = 1000) -> list:
    """Возвращает записи журнала цеха за указанный период (включительно, в часовом поясе tz_name)."""
    conds = ["shop = %s"]
    params = [shop]
    if date_from:
        conds.append("(created_at AT TIME ZONE %s)::date >= %s::date")
        params.extend([tz_name, date_from])
    if date_to:
        conds.append("(created_at AT TIME ZONE %s)::date <= %s::date")
        params.extend([tz_name, date_to])
    params.append(int(limit))
    with conn() as c:
        with c.cursor() as cur:
            cur.execute(
                f"SELECT id, shop, item_kind, item_name, delta, who, "
                f"to_char(created_at AT TIME ZONE %s, 'YYYY-MM-DD') AS d, "
                f"to_char(created_at AT TIME ZONE %s, 'HH24:MI') AS t "
                f"FROM prod_log WHERE {' AND '.join(conds)} "
                f"ORDER BY created_at DESC LIMIT %s",
                [tz_name, tz_name, *params],
            )
            return [
                {
                    "id": r[0], "shop": r[1], "kind": r[2], "name": r[3],
                    "delta": int(r[4]), "who": r[5] or "", "date": r[6], "time": r[7],
                }
                for r in cur.fetchall()
            ]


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
