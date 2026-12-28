"""Всё, что связано с Google Таблицей: заказы, пользователи, группы, остатки."""
import base64
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
import gspread.utils

import config
import logic
from pdf_parser import Order

log = logging.getLogger("orders-bot")

HEADERS = [
    "Добавлен", "Канал", "Тип", "Дата отгрузки", "Дата доставки", "Размер", "Количество",
    "Цвет", "Номер заказа", "Артикул", "Отгрузка / телефон", "Адрес", "Статус", "Обработано", "Внутренний номер",
    "Имя клиента", "Комментарий",
]
# Поле заказа -> название столбца в шапке. Столбцы ищутся ПО НАЗВАНИЮ, поэтому добавлять/двигать их в таблице можно.
FIELDS = [("added", "Добавлен"), ("channel", "Канал"), ("kind", "Тип"), ("ship", "Дата отгрузки"),
          ("delivery", "Дата доставки"), ("size", "Размер"), ("qty", "Количество"), ("color", "Цвет"),
          ("order_no", "Номер заказа"), ("article", "Артикул"), ("phone", "Отгрузка / телефон"),
          ("address", "Адрес"), ("status", "Статус"), ("processed", "Обработано"),
          ("int_no", "Внутренний номер"), ("client", "Имя клиента"), ("comment", "Комментарий")]
# Столбцы, которых в старой таблице может не быть: их заводим сами и не гадаем, где они стоят
OPTIONAL_COLS = {"int_no": "внутренний номер", "client": "имя клиента", "comment": "комментарий"}
_layout_cache: dict = {}


def _set_layout(header_row: list) -> dict:
    """{поле: номер столбца с 0}. Не нашли название — берём место из стандартной шапки (для «Количества» — нет столбца)."""
    names = [(h or "").strip().lower() for h in header_row]
    default = [k for k, _ in FIELDS if (k != "qty" or "количество" in names)
               and (k not in OPTIONAL_COLS or OPTIONAL_COLS[k] in names)]
    lay = {}
    for key, title in FIELDS:
        if title.lower() in names:
            lay[key] = names.index(title.lower())
        elif key in default:  # название в шапке не нашли — берём стандартное место
            lay[key] = default.index(key)
    _layout_cache.clear()
    _layout_cache.update(lay)
    return lay


def layout() -> dict:
    if not _layout_cache:
        _set_layout(orders_ws().row_values(1))
    return _layout_cache


def _col_letter(i: int) -> str:
    return gspread.utils.rowcol_to_a1(1, i + 1)[:-1]
USERS_HEADERS = ["ID", "Имя", "Роль"]
GROUPS_HEADERS = ["Тип", "ID"]
STOCK_HEADERS = ["Дата и время", "Размер", "Остаток, шт.", "Кто внёс"]
MARKET_HEADERS = ["ID заказа", "Впервые замечен", "Кампания", "Как замечен"]
SHIP_HEADERS = ["Дата и время", "Дата отгрузки", "Код", "Размер", "Цвет", "Кол-во",
                "Остаток до", "Остаток после", "Кто внёс", "Номер заказа", "Ножки", "Канал"]

CACHE_TTL = 15  # секунд: чтобы не дёргать Google при каждом нажатии кнопки
READ_TTL = 20  # секунд: сколько помним прочитанный лист (Google разрешает ~60 чтений в минуту на всех)
MAX_STALE = 180  # секунд: до какого «возраста» лист можно отдать сразу, а свежий подтянуть в фоне
WARM_EVERY = 15  # секунд: как часто фоновый поток перечитывает все листы одним запросом
WARM_IDLE = 30 * 60  # лист, который никто не открывал полчаса, в фоне не перечитываем (ночью Google не дёргаем)
_book = None

# Методы листа, которые только читают и не сбрасывают запомненное содержимое
_READS = {"get_all_values", "get_all_records", "row_values", "col_values", "find", "findall", "get", "get_values",
          "acell", "cell", "range"}


class _CachedSheet:
    """Обёртка над листом Google: get_all_values() помнит результат READ_TTL секунд, любая запись его сбрасывает.
    Приложение и бот читают одни и те же листы — так вместо десятков чтений в минуту выходит несколько.
    Если Google ответил «лимит исчерпан» (429), отдаём последнее прочитанное, чтобы экран не падал."""

    def __init__(self, ws, ttl: float = READ_TTL):
        self._ws = ws
        self._ttl = ttl
        self._vals = None
        self._t = 0.0
        self._gen = 0  # номер записи: фоновое чтение, начатое до записи, не должно затереть её результат
        self._used = time.time()
        self._lock = threading.Lock()
        self._bg = False

    def _fetch(self) -> None:
        """Читает лист из Google. Если другой поток уже читает — ждёт его и берёт его результат."""
        start = time.time()
        with self._lock:
            if self._vals is not None and self._t >= start:
                return
            gen = self._gen
            vals = self._ws.get_all_values()
            if gen == self._gen:
                self._vals, self._t = vals, time.time()

    def _refresh_bg(self) -> None:
        if self._bg:
            return
        self._bg = True

        def run():
            try:
                self._fetch()
            except Exception as e:
                log.warning("Google: фоновое чтение листа «%s» не вышло: %s", self._ws.title, e)
            finally:
                self._bg = False
        threading.Thread(target=run, daemon=True).start()

    def set_values(self, vals: list, gen: int) -> None:
        """Результат пакетного фонового чтения. Не принимаем, если после начала чтения в лист писали."""
        if gen == self._gen:
            self._vals, self._t = vals, time.time()

    def get_all_values(self, *a, fresh: bool = False, **kw):
        """fresh=True — прочитать из Google прямо сейчас. Так читают перед записью «было + изменение»,
        чтобы не затереть то, что человек только что поправил руками в таблице.
        Без fresh лист отдаётся из памяти сразу, даже чуть устаревший (до MAX_STALE), а свежий подтягивается в фоне."""
        if a or kw:
            return self._ws.get_all_values(*a, **kw)
        self._used = time.time()
        if not fresh and self._vals is not None:
            age = time.time() - self._t
            if age < self._ttl:
                return [list(r) for r in self._vals]
            if self._ttl > 0 and age < MAX_STALE:
                self._refresh_bg()
                return [list(r) for r in self._vals]
        # При обычном холодном чтении сначала пробуем PostgreSQL (sheet_snapshots); Google — резерв при сбое или пустом снимке.
        if not fresh and _pg_on():
            try:
                import db
                pg_vals = db.snapshot_get(self._ws.title)
                if pg_vals:
                    with self._lock:
                        self._vals, self._t = pg_vals, time.time()
                    return [list(r) for r in pg_vals]
            except Exception as e:
                log.warning("PostgreSQL snapshot «%s» недоступен (%s) — читаю резерв Google Таблиц", self._ws.title, e)
        try:
            if fresh:
                with self._lock:
                    gen = self._gen
                    vals = self._ws.get_all_values()
                    if gen == self._gen:
                        self._vals, self._t = vals, time.time()
                if _pg_on():
                    import db
                    title = self._ws.title
                    _mirror_async(lambda: db.snapshot_set(title, vals), f"snapshot:{title}")
                return [list(r) for r in vals]
            self._fetch()
        except gspread.exceptions.APIError as e:
            if self._vals is not None and "429" in str(e) and not fresh:
                log.warning("Google: лимит чтений, беру лист «%s» из памяти", self._ws.title)
                return [list(r) for r in self._vals]
            raise
        return [list(r) for r in self._vals]

    def forget(self):
        self._gen += 1
        self._vals = None

    def __getattr__(self, name):
        attr = getattr(self._ws, name)
        if not callable(attr) or name in _READS:
            return attr

        def write(*a, **kw):  # запись: сначала делаем, потом забываем старое и сразу перечитываем в фоне
            try:
                return attr(*a, **kw)
            finally:
                self._gen += 1
                self._vals = None
                if self._ttl > 0:
                    self._refresh_bg()
        return write


class _Tabs(dict):
    """Запомненные листы; каждый сразу оборачивается в _CachedSheet."""

    def __setitem__(self, key, ws):
        # заказы не держим в памяти: их правит менеджер, а бот пишет в строки по номерам — нужна свежая таблица
        if not isinstance(ws, _CachedSheet):
            ws = _CachedSheet(ws, 0 if key == "orders" else READ_TTL)
        super().__setitem__(key, ws)


_tabs: dict = _Tabs()

# Один замок на всё, что читает таблицу заказов и следом пишет в неё по номерам строк (отметка «Доставлен»,
# сортировка, отмены, перенос дат, добавление заказов). Бот в MAX и приложение работают в разных потоках:
# без замка сортировка могла переставить строки между «прочитал» и «записал», и статус попадал в чужую строку
# или затирался. RLock — потому что добавление заказов само вызывает сортировку и раскраску.
write_lock = threading.RLock()


def _locked(f):
    import functools

    @functools.wraps(f)
    def run(*a, **kw):
        with write_lock:
            return f(*a, **kw)
    return run
_cache = {"t": 0.0, "rows": None}


def _now_str() -> str:
    return datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m.%Y %H:%M")


# ---------------------------------------------------------------- доступ
_gc = None


def get_client():
    """Один клиент Google на весь бот (нужен и для основной таблицы, и для таблицы стоимости доставок)."""
    global _gc
    if _gc is None:
        if config.CREDS_JSON:
            raw = config.CREDS_JSON
            if not raw.startswith("{"):
                raw = base64.b64decode(raw).decode("utf-8")
            _gc = gspread.service_account_from_dict(json.loads(raw))
        else:
            _gc = gspread.service_account(filename=config.CREDS_FILE)
    return _gc


def get_book():
    global _book
    if _book is None:
        _book = get_client().open_by_key(config.SHEET_ID)
    return _book


def _ensure_header(ws, headers: list) -> None:
    row1 = ws.row_values(1)
    if not row1:
        ws.append_row(headers, value_input_option="RAW")
    elif len(row1) < len(headers) and headers[: len(row1)] == row1:
        # старая таблица без новых столбцов (например, «Статус») — дописываем шапку
        ws.update(values=[headers], range_name="A1", value_input_option="RAW")


def orders_ws():
    ws = _tabs.get("orders")
    if ws is None:
        book = get_book()
        ws = book.worksheet(config.SHEET_TAB) if config.SHEET_TAB else book.sheet1
        _ensure_header(ws, HEADERS)
        _tabs["orders"] = ws
        ws = _tabs["orders"]
    return ws


# Список листов книги одним запросом. Раньше каждый лист искали отдельным запросом к Google, и при запуске
# (прогрев всех экранов) набегало больше 60 чтений в минуту — Google отвечал «лимит исчерпан» (429).
_ws_map = {"t": 0.0, "map": {}}
_ws_lock = threading.Lock()


def _find_ws(book, title: str):
    with _ws_lock:
        age = time.time() - _ws_map["t"]
        if title not in _ws_map["map"] and age > 5 or age > 300:  # нет в списке — перечитать (не чаще раза в 5 сек)
            _ws_map["map"] = {w.title: w for w in book.worksheets()}
            _ws_map["t"] = time.time()
        ws = _ws_map["map"].get(title)
    if ws is None:
        raise gspread.WorksheetNotFound(title)
    return ws


def _tab(title: str, headers: list):
    ws = _tabs.get(title)
    if ws is None:
        book = get_book()
        try:
            ws = _find_ws(book, title)
        except gspread.WorksheetNotFound:
            ws = book.add_worksheet(title=title, rows=200, cols=max(len(headers), 4))
            with _ws_lock:
                _ws_map["map"][title] = ws
        _ensure_header(ws, headers)
        _tabs[title] = ws
        ws = _tabs[title]
    return ws


def _pg_on() -> bool:
    try:
        import db
        return db.enabled()
    except Exception:
        return False


def _nightly_sheets_on() -> bool:
    return os.getenv("PG_NIGHTLY_SHEETS", "1").strip().lower() not in ("0", "false", "no", "нет")


def _mirror_async(fn, label: str) -> None:
    """Дублирует запись в Google Таблицу в фоне как зеркало (не блокирует бота).
    При PG_NIGHTLY_SHEETS=1 (по умолчанию) дневные записи в Google Таблицу отключены —
    вся выгрузка идёт один раз в сутки в 00:00 МСК через pg_sync.export_pg_to_sheets()."""
    if _nightly_sheets_on():
        return
    def _run():
        try:
            fn()
        except Exception:
            log.exception("Зеркало Google Таблиц (%s): ошибка", label)
    threading.Thread(target=_run, daemon=True, name="gs-mirror").start()


SETTINGS_HEADERS = ["Ключ", "Значение"]
_settings: dict = {"t": 0.0, "data": {}}


def get_setting(key: str, max_age: float = 60.0) -> str:
    """Значение из «Настройки» (PostgreSQL при DATABASE_URL, иначе Google Таблица)."""
    if time.time() - _settings["t"] > max_age:
        if _pg_on():
            import db
            with db.conn() as c:
                with c.cursor() as cur:
                    cur.execute("SELECT key, value FROM app_settings")
                    _settings["data"] = {k: v for k, v in cur.fetchall()}
            _settings["t"] = time.time()
        else:
            rows = _tab(config.SETTINGS_TAB, SETTINGS_HEADERS).get_all_values()[1:]
            _settings["data"] = {r[0].strip(): (r[1].strip() if len(r) > 1 else "") for r in rows if r and r[0].strip()}
            _settings["t"] = time.time()
    return _settings["data"].get(key, "")


def set_setting(key: str, value: str) -> None:
    def _sheet_write():
        ws = _tab(config.SETTINGS_TAB, SETTINGS_HEADERS)
        cell = ws.find(key, in_column=1)
        if cell:
            ws.update(values=[[value]], range_name=f"B{cell.row}", value_input_option="RAW")
        else:
            ws.append_row([key, value], value_input_option="RAW")
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "INSERT INTO app_settings (key, value, updated_at) VALUES (%s, %s, NOW()) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=NOW()",
                    (key, value),
                )
            c.commit()
        _settings["data"][key] = value
        _mirror_async(_sheet_write, f"setting:{key}")
        return
    _sheet_write()
    _settings["data"][key] = value


def sheet_url(kind: str) -> str:
    ws = orders_ws() if kind == "orders" else _stock_ws()
    return f"https://docs.google.com/spreadsheets/d/{config.SHEET_ID}/edit#gid={ws.id}"


# ---------------------------------------------------------------- заказы
_orders_bg = {"on": False, "gen": 0, "used": 0.0}
_orders_lock = threading.Lock()


def _orders_refresh_bg() -> None:
    if _orders_bg["on"]:
        return
    _orders_bg["on"] = True

    def run():
        try:
            read_orders(force=True)
        except Exception as e:
            log.warning("Google: фоновое чтение заказов не вышло: %s", e)
        finally:
            _orders_bg["on"] = False
    threading.Thread(target=run, daemon=True).start()


def _mirror_orders_to_pg(rows: list) -> None:
    if not _pg_on() or not rows:
        return
    import db
    data = [
        (
            r.get("order_no", ""), r.get("int_no", ""), r.get("kind", ""), r.get("channel", ""),
            r.get("ship", ""), r.get("delivery", ""), r.get("size", ""), r.get("color", ""),
            r.get("article", ""), int(r.get("qty") or 1), r.get("phone", ""), r.get("address", ""),
            r.get("status", ""), r.get("client", ""), r.get("comment", ""),
            json.dumps(r, ensure_ascii=False),
        )
        for r in rows
    ]

    def _run():
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("DELETE FROM orders")
                cur.executemany(
                    "INSERT INTO orders (order_no, int_no, kind, channel, ship_date, delivery_date, "
                    "size, color, article, qty, phone, address, status, client_name, comment, raw_json) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                    data,
                )
            c.commit()
    _mirror_async(_run, "orders_sync")


def _load_orders_from_pg() -> list:
    if not _pg_on():
        return []
    import db
    with db.conn() as c:
        with c.cursor() as cur:
            cur.execute("SELECT status, raw_json FROM orders ORDER BY id ASC")
            fetched = cur.fetchall()
    rows = []
    for col_status, raw in fetched:
        r = dict(raw if isinstance(raw, dict) else json.loads(raw))
        # Колонка orders.status — главный источник статуса (защита от рассинхрона с raw_json)
        if col_status is not None and str(col_status).strip():
            r["status"] = str(col_status).strip()
        st = (r.get("status") or "").strip()
        if st.lower().startswith("доставляется"):
            r["status"] = ""  # как в _parse_orders(): «Доставляется» = заказ ещё в работе
        rows.append(r)
    return rows


def read_orders(force: bool = False) -> list:
    """Заказы. Приоритет: память -> PostgreSQL (основной источник) -> Google Таблица (резервный).
    С force=True читает свежую Google Таблицу (перед записью) и обновляет зеркало в PostgreSQL."""
    now = time.time()
    _orders_bg["used"] = now
    if not force and _cache["rows"] is not None:
        if now - _cache["t"] < CACHE_TTL:
            return _cache["rows"]
        if now - _cache["t"] < MAX_STALE:
            _orders_refresh_bg()
            return _cache["rows"]
    gen = _orders_bg["gen"]
    # При включённом PG_NIGHTLY_SHEETS=1 PostgreSQL — единственный источник правды:
    # даже force=True перечитывает свежий PostgreSQL, а не устаревшую Google Таблицу!
    if _pg_on() and (not force or _nightly_sheets_on()):
        try:
            pg_rows = _load_orders_from_pg()
            if pg_rows:
                if gen == _orders_bg["gen"]:
                    _cache.update(t=time.time(), rows=pg_rows)
                return pg_rows
        except Exception as e:
            log.warning("PostgreSQL недоступен для чтения заказов (%s) — переключаюсь на резерв Google Таблиц", e)
    try:
        values = orders_ws().get_all_values()
    except gspread.exceptions.APIError as e:
        code = getattr(getattr(e, "response", None), "status_code", None)
        if code == 429 or "429" in str(e):
            if not force:
                try:
                    pg_rows = _load_orders_from_pg()
                    if pg_rows:
                        log.warning("Google 429: заказы прочитаны из PostgreSQL (%d шт.)", len(pg_rows))
                        return pg_rows
                except Exception:
                    pass
            raise
        # лист переименовали или переставили, пока бот работал — забываем запомненные листы и находим заново
        _tabs.clear()
        _ws_map["t"] = 0.0
        values = orders_ws().get_all_values()
    rows = _parse_orders(values)
    if gen == _orders_bg["gen"]:
        _cache.update(t=time.time(), rows=rows)
        # Зеркалируем из Google Таблицы в PostgreSQL только если выключен PG_NIGHTLY_SHEETS И таблица orders в PG пуста
        if _pg_on() and not _nightly_sheets_on():
            try:
                if not _load_orders_from_pg():
                    _mirror_orders_to_pg(rows)
            except Exception:
                pass
    return rows


def _parse_orders(values: list) -> list:
    lay = _set_layout(values[0] if values else [])
    width = max(lay.values(), default=0) + 1

    def cell(v, key):
        i = lay.get(key)
        return v[i].strip() if i is not None and i < len(v) else ""

    rows = []
    seen: dict = {}
    for i, v in enumerate(values[1:], start=2):
        v = list(v) + [""] * (width - len(v))
        if not cell(v, "order_no"):
            continue
        dkey = tuple(" ".join(cell(v, k).lower().split()) for k in
                     ("order_no", "address", "phone", "size", "color", "article"))
        dup_of = seen.get(dkey)  # строка, на которую похожа эта (тот же заказ, адрес, размер, цвет); только для /dups
        seen.setdefault(dkey, i)
        try:
            qty = max(1, int(float(cell(v, "qty").replace(",", ".")))) if cell(v, "qty") else 1
        except ValueError:
            qty = 1
        raw_status = cell(v, "status")
        if raw_status.lower().startswith("доставляется"):
            raw_status = ""  # «Доставляется» — заказ ещё в работе, для логики бота это то же, что пустой статус
        rows.append({
            "row": i, "added": cell(v, "added"), "channel": cell(v, "channel"), "kind": cell(v, "kind"),
            "ship": cell(v, "ship"), "delivery": cell(v, "delivery"), "size": cell(v, "size"), "qty": qty,
            "color": cell(v, "color"), "order_no": cell(v, "order_no"), "article": cell(v, "article"),
            "phone": cell(v, "phone"), "address": cell(v, "address"), "status": raw_status,
            "has_status": bool(cell(v, "status")), "processed": cell(v, "processed"), "int_no": cell(v, "int_no"),
            "client": cell(v, "client"), "comment": cell(v, "comment"),
            "dup_of": dup_of,
        })
    return rows


# ------------------------------------------------------------- цвета строк
GREEN = {"red": 0.0, "green": 1.0, "blue": 0.0}      # доставлен
YELLOW = {"red": 1.0, "green": 1.0, "blue": 0.0}     # ещё не доставлен
BLUE = {"red": 0.6, "green": 0.8, "blue": 1.0}       # городской заказ, ещё не доставлен
RED = {"red": 1.0, "green": 0.3, "blue": 0.3}        # отмена или возврат
WHITE = {"red": 1.0, "green": 1.0, "blue": 1.0}
STATUS_OPEN = "Доставляется"
STATUS_CHOICES = [STATUS_OPEN, "Доставлен", "Отмена", "Возврат"]
_colored: dict = {}
_dropdown_done = {"ok": False}  # номер строки -> (номер заказа, цвет), чтобы не перекрашивать лишний раз


def color_for(status: str, city: bool = False):
    """Цвет строки по столбцу «Статус»: пусто — жёлтый (город — голубой), «Доставлен…» — зелёный,
    «Отмена/Возврат» — красный."""
    st = (status or "").strip().lower().replace("ё", "е")
    if not st:
        return ("blue", BLUE) if city else ("yellow", YELLOW)
    if "отмен" in st or "возврат" in st:
        return "red", RED
    if st.startswith("доставлен"):
        return "green", GREEN
    return None


@_locked
def sync_colors() -> int:
    """Закрашивает строки заказов по статусу (зелёный / жёлтый / красный). Возвращает, сколько строк перекрашено.
    Работает и для ручных пометок менеджера («Отмена», «Возврат»): вызывается после изменений и раз в 5 минут."""
    ws = orders_ws()
    try:
        ensure_status_dropdown(ws)
    except Exception:
        log.exception("Не смог настроить список в колонке «Статус»")  # цвета всё равно красим
    todo: list = []  # (строка, имя цвета, цвет)
    seen_rows = set()
    for r in read_orders(force=True):
        if (r.get("row") or 0) <= 1:
            continue
        seen_rows.add(r["row"])
        c = color_for(r["status"], logic.is_city(r))
        name, rgb = c if c else ("none", WHITE)
        if c is None and r["row"] not in _colored:
            continue  # незнакомый статус и мы эту строку не красили — не трогаем
        if _colored.get(r["row"]) != (r["order_no"], name):
            todo.append((r["row"], r["order_no"], name, rgb))
    if not todo:
        return 0
    requests = []
    for row, _, _, rgb in todo:
        requests.append({"repeatCell": {
            "range": {"sheetId": ws.id, "startRowIndex": row - 1, "endRowIndex": row,
                      "startColumnIndex": 0, "endColumnIndex": max(layout().values(), default=len(HEADERS) - 1) + 1},
            "cell": {"userEnteredFormat": {"backgroundColor": rgb}},
            "fields": "userEnteredFormat.backgroundColor"}})
    for i in range(0, len(requests), 200):
        get_book().batch_update({"requests": requests[i:i + 200]})
    for row, order_no, name, _ in todo:
        _colored[row] = (order_no, name)
    return len(todo)


def ensure_status_dropdown(ws) -> None:
    """Делает ячейки колонки «Статус» выпадающим списком (Доставляется / Доставлен / Отмена / Возврат)
    и пишет «Доставляется» в строках, где статус пуст. Другие значения (например «Доставлен 31.10 14:05») разрешены."""
    col = layout().get("status")
    if col is None:
        return
    if not _dropdown_done["ok"]:
        get_book().batch_update({"requests": [{"setDataValidation": {
            "range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": max(ws.row_count, 2),
                      "startColumnIndex": col, "endColumnIndex": col + 1},
            "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in STATUS_CHOICES]},
                     "showCustomUi": True, "strict": False}}}]})
        _dropdown_done["ok"] = True
    empty = [r["row"] for r in read_orders() if not r.get("has_status") and (r.get("row") or 0) > 1]
    if empty:
        letter = _col_letter(col)
        ws.batch_update([{"range": f"{letter}{n}", "values": [[STATUS_OPEN]]} for n in empty],
                        value_input_option="RAW")
        _invalidate()


@_locked
def stamp_manual_delivered() -> list:
    """Менеджер выбрал в списке просто «Доставлен» — дописываем дату и время, как при нажатии у курьера
    (по дате потом считаются доставки и недельный итог). Возвращает отмеченные строки."""
    rows = [r for r in read_orders(force=True) if r["status"].strip().lower().rstrip(".") == "доставлен"]
    if not rows:
        return []
    stamp = "Доставлен " + datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m %H:%M")
    col = _col_letter(layout()["status"])
    orders_ws().batch_update([{"range": f"{col}{r['row']}", "values": [[stamp]]} for r in rows],
                             value_input_option="RAW")
    _invalidate()
    return rows


@_locked
def cancel_rows(reasons: dict) -> list:
    """Площадка сообщила, что заказ отменён: у открытых строк (без статуса) пишем «Отмена ДД.ММ».
    reasons: {номер заказа без «#N»: причина}. Возвращает [(строка, причина)] — только то, что отмечено сейчас."""
    if not reasons:
        return []
    stamp = "Отмена " + datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m")
    if _pg_on():
        import db
        hit = []
        base_nos = list(reasons.keys())
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "SELECT id, order_no, status, raw_json FROM orders WHERE split_part(order_no, '#', 1) = ANY(%s)",
                    (base_nos,),
                )
                for oid, ono, col_status, raw in cur.fetchall():
                    base = (ono or "").split("#")[0]
                    if base not in reasons:
                        continue
                    r = dict(raw if isinstance(raw, dict) else json.loads(raw))
                    st_col = (col_status or "").strip().lower()
                    st_raw = (r.get("status") or "").strip().lower()
                    is_open = (not st_col or st_col.startswith("доставляется")) and (not st_raw or st_raw.startswith("доставляется"))
                    if not is_open:
                        continue
                    r["status"] = stamp
                    cur.execute(
                        "UPDATE orders SET status = %s, raw_json = %s::jsonb, updated_at = NOW() WHERE id = %s",
                        (stamp, json.dumps(r, ensure_ascii=False), oid),
                    )
                    hit.append((r, reasons[base]))
            c.commit()
        if hit:
            _invalidate()
            hit_nos = {r["order_no"] for r, _ in hit}

            def _sheet_write():
                with write_lock:
                    lay = layout()
                    no_col, st_col = lay["order_no"], lay["status"]
                    vals = orders_ws().get_all_values()
                    rows = []
                    for idx, v in enumerate(vals[1:], start=2):
                        ono = (v[no_col] if no_col < len(v) else "").strip()
                        if ono in hit_nos:
                            rows.append(idx)
                    if rows:
                        col = _col_letter(st_col)
                        orders_ws().batch_update([{"range": f"{col}{idx}", "values": [[stamp]]} for idx in rows],
                                                 value_input_option="RAW")
                        safe_sync_colors()

            _mirror_async(_sheet_write, f"cancel_rows:{len(hit)}")
            _order_event("cancel", hit)
            log.info("cancel_rows: PG отменил %d строк (%s)", len(hit), sorted(hit_nos))
        return hit

    hit = [(r, reasons[r["order_no"].split("#")[0]]) for r in read_orders(force=True)
           if not r["status"] and r["order_no"].split("#")[0] in reasons]
    if not hit:
        return []
    rows_upd = [r["row"] for r, _ in hit if (r.get("row") or 0) > 1]
    if rows_upd:
        col = _col_letter(layout()["status"])
        orders_ws().batch_update([{"range": f"{col}{idx}", "values": [[stamp]]} for idx in rows_upd],
                                 value_input_option="RAW")
    _invalidate()
    safe_sync_colors()
    _order_event("cancel", hit)
    return hit


_need_last: dict = {"grid": None}


def _block_rows(values: list, col: int, title_row: int) -> tuple:
    """Таблица-блок на листе «Остатки»: {ширина: строка (с 0)}, строка «Итого» (или None). title_row — строка заголовка блока,
    ниже неё шапка (Ширина / Чёрные / Белые), затем строки с шириной в столбце col."""
    rows, r = {}, title_row + 2
    while r < len(values) and col < len(values[r]) and values[r][col].strip().isdigit():
        rows[int(values[r][col].strip())] = r
        r += 1
    total = r if r < len(values) and col < len(values[r]) and values[r][col].strip().lower().startswith("итог") else None
    return rows, total


def need_sync() -> bool:
    """На листе «Остатки», рядом с таблицей остатков, бот ведёт два блока:
    «Нужно …» — сколько кроватей нужно по всем недоставленным и неотменённым заказам (по ширине: чёрные / белые),
    «Не хватает» — нужно минус то, что уже есть в остатках (не меньше нуля). Блоки находит по заголовкам в первых строках
    листа; если их нет — создаёт справа от остатков. Пишет в таблицу только если цифры изменились."""
    ws = _stock_ws()
    values = ws.get_all_values()
    need_col = lack_col = title_row = None
    for r, row in enumerate(values[:3]):
        for c, cell in enumerate(row):
            low = cell.lower()
            if "хватает" in low and lack_col is None:
                lack_col, title_row = c, r
            elif "нужно" in low and need_col is None:
                need_col, title_row = c, r
    widths = frame_widths()
    created = []
    if need_col is None or lack_col is None:
        # блоков нет — рисуем их в том же виде, как у менеджера: заголовок, шапка, ширины, «Итого»
        title_row = 0
        for name, col in (("Нужно на сегодня", 4), ("Не хватает", 8)):
            if (need_col if name.startswith("Нужно") else lack_col) is None:
                block = [[name, "", ""], ["Ширина", "Чёрные", "Белые"]] + [[w, "", ""] for w in widths] + [["Итого", "", ""]]
                ws.update(range_name=f"{_col_letter(col)}1", values=block, value_input_option="USER_ENTERED")
                created.append(name)
                if name.startswith("Нужно"):
                    need_col = col
                else:
                    lack_col = col
        values = ws.get_all_values()
    counts = logic.need_counts(read_orders())
    stock = latest_stock()
    updates, grid = [], []
    for col, kind in ((need_col, "need"), (lack_col, "lack")):
        rows, total = _block_rows(values, col, title_row)
        sums = [0, 0]
        for w, r in sorted(rows.items()):
            for i, color in enumerate(("04", "06")):
                need = counts.get(f"{w}.{color}", 0)
                val = need if kind == "need" else max(0, need - stock.get(f"{w}.{color}", (0, ""))[0])
                sums[i] += val
                grid.append(val)
                updates.append({"range": f"{_col_letter(col + 1 + i)}{r + 1}", "values": [[val]]})
        if total is not None:
            for i in range(2):
                updates.append({"range": f"{_col_letter(col + 1 + i)}{total + 1}", "values": [[sums[i]]]})
                grid.append(sums[i])
    if not updates or (_need_last["grid"] == grid and not created):
        return False
    ws.batch_update(updates, value_input_option="USER_ENTERED")
    _need_last["grid"] = grid
    return True


def safe_need_sync() -> None:
    try:
        need_sync()
    except Exception:
        log.exception("Не смог обновить блоки «Нужно / Не хватает» на листе «Остатки»")


def safe_sync_colors() -> None:
    if _pg_on() and _nightly_sheets_on():
        return
    try:
        sync_colors()
    except Exception:
        log.exception("Не смог закрасить строки таблицы заказов")
    safe_need_sync()


def _invalidate() -> None:
    _orders_bg["gen"] += 1
    _cache["rows"] = None


# Кто хочет знать, что в таблице появились заказы или отмены (лента уведомлений приложения).
# Функция получает (вид, данные): ("new", [Order]) или ("cancel", [(строка, причина)]).
order_hooks: list = []


def _order_event(kind: str, data) -> None:
    for f in list(order_hooks):
        try:
            f(kind, data)
        except Exception:
            log.exception("Уведомления о заказах: обработчик упал")


def _int_num(s) -> "int | None":
    m = re.fullmatch(r"AR-(\d+)", (s or "").strip().upper())
    return int(m.group(1)) if m else None


def _ensure_int_col() -> dict:
    """Столбец «Внутренний номер» в таблице заказов: если его нет в шапке — дописываем справа от последнего."""
    ws = orders_ws()
    row1 = ws.row_values(1)
    lay = _set_layout(row1)  # шапку читаем заново: столбцы могли уже появиться
    missing = [k for k in OPTIONAL_COLS if k not in lay]
    if not missing:
        return lay
    titles = dict(FIELDS)
    ws.update(range_name=f"{_col_letter(len(row1))}1:{_col_letter(len(row1) + len(missing) - 1)}1",
              values=[[titles[k] for k in missing]], value_input_option="RAW")
    return _set_layout(ws.row_values(1))


@_locked
def number_orders() -> int:
    """Проставляет внутренние номера AR-0001, AR-0002… всем заказам, у которых их ещё нет — по порядку даты
    добавления (старые заказы получают номера задним числом, один раз). Возвращает, сколько номеров проставила."""
    lay = _ensure_int_col()
    ws = orders_ws()
    values = ws.get_all_values(fresh=True)
    ic, oc, ac = lay["int_no"], lay["order_no"], lay.get("added")
    width = max(lay.values()) + 1
    body = [list(v) + [""] * (width - len(v)) for v in values[1:]]
    nxt = max((n for v in body if (n := _int_num(v[ic])) is not None), default=0) + 1
    todo = [i for i, v in enumerate(body) if v[oc].strip() and not v[ic].strip()]
    if not todo:
        return 0

    def when(i):
        try:
            return datetime.strptime(body[i][ac].strip(), "%d.%m.%Y %H:%M") if ac is not None else datetime.min
        except ValueError:
            return datetime.min
    for i in sorted(todo, key=lambda i: (when(i), i)):
        body[i][ic] = f"AR-{nxt:04d}"
        nxt += 1
    if ws.get_all_values(fresh=True) != values:
        log.info("Внутренние номера: таблицу только что поменяли, проставлю в следующий раз")
        return 0
    col = _col_letter(ic)
    ws.update(range_name=f"{col}2:{col}{len(body) + 1}", values=[[v[ic]] for v in body], value_input_option="RAW")
    _invalidate()
    log.info("Внутренние номера: проставлено %d", len(todo))
    return len(todo)


def safe_number_orders() -> int:
    try:
        return number_orders()
    except Exception:
        log.exception("Внутренние номера: не смог проставить")
        return 0


@_locked
def add_orders(orders: list) -> list:
    """Добавляет только новые заказы (по номеру) и даёт каждому внутренний номер AR-0001… Возвращает добавленные."""
    existing = {r["order_no"] for r in read_orders()}
    new = [o for o in orders if o.order_no not in existing]
    if new:
        number_orders()  # заодно заводит столбец «Внутренний номер» и нумерует старые заказы
        nxt = max((n for r in read_orders() if (n := _int_num(r.get("int_no"))) is not None), default=0) + 1
        for o in new:
            if not getattr(o, "int_no", ""):
                o.int_no = f"AR-{nxt:04d}"
                nxt += 1
            if not o.order_no:
                o.order_no = o.int_no  # заказ записан вручную без номера площадки — его номером служит внутренний
        now = _now_str()
        lay = layout()
        width = max(lay.values(), default=0) + 1
        rows = []
        pg_inserts = []
        for o in new:
            vals = {"added": now, "channel": o.channel, "kind": o.kind, "ship": o.ship_date,
                    "delivery": o.delivery_date, "size": o.size, "qty": getattr(o, "qty", 1) or 1,
                    "color": o.color, "order_no": o.order_no, "article": o.article,
                    "phone": o.shipment_or_phone, "address": o.address, "status": STATUS_OPEN,
                    "int_no": o.int_no, "client": getattr(o, "client", ""), "comment": getattr(o, "comment", "")}
            row = [""] * width
            for key, val in vals.items():
                if key in lay:
                    row[lay[key]] = val
            rows.append(row)
            pg_inserts.append({
                "row": 0, "added": now, "channel": o.channel, "kind": o.kind,
                "ship": o.ship_date, "delivery": o.delivery_date, "size": o.size,
                "qty": getattr(o, "qty", 1) or 1, "color": o.color, "order_no": o.order_no,
                "article": o.article, "phone": o.shipment_or_phone, "address": o.address,
                "status": "", "has_status": True, "processed": "",
                "int_no": o.int_no, "client": getattr(o, "client", ""),
                "comment": getattr(o, "comment", ""), "dup_of": None,
            })
        # Сразу записываем новые заказы в PostgreSQL (основной источник)
        if _pg_on() and pg_inserts:
            try:
                import db
                with db.conn() as c:
                    with c.cursor() as cur:
                        cur.executemany(
                            "INSERT INTO orders (order_no, int_no, kind, channel, ship_date, delivery_date, "
                            "size, color, article, qty, phone, address, status, client_name, comment, raw_json) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                            [
                                (
                                    r["order_no"], r["int_no"], r["kind"], r["channel"],
                                    r["ship"], r["delivery"], r["size"], r["color"],
                                    r["article"], int(r["qty"] or 1), r["phone"], r["address"],
                                    r["status"], r["client"], r["comment"],
                                    json.dumps(r, ensure_ascii=False),
                                )
                                for r in pg_inserts
                            ],
                        )
                    c.commit()
            except Exception:
                log.exception("Не удалось записать новые заказы в PostgreSQL")
        # Дублируем в Google Таблицу только если НЕ включён режим «только ночная выгрузка»
        if not (_pg_on() and _nightly_sheets_on()):
            try:
                orders_ws().append_rows(rows, value_input_option="RAW")
            except Exception:
                log.exception("Не удалось продублировать новые заказы в Google Таблицу (в PostgreSQL они сохранены)")
        _invalidate()
        if not (_pg_on() and _nightly_sheets_on()):
            if not safe_sort_orders():
                safe_sync_colors()
        _order_event("new", new)
    return new


@_locked
def fix_shifted_rows() -> int:
    """Чинит строки, которые старая версия бота записала в таблицу ДО добавления столбца «Количество»:
    все столбцы после «Размера» съехали на одну ячейку влево. Возвращает, сколько строк исправлено."""
    ws = orders_ws()
    values = ws.get_all_values()
    lay = _set_layout(values[0] if values else [])
    if "qty" not in lay:
        return 0
    q, last = lay["qty"], lay["address"]
    colors = ("чёрный", "черный", "белый")
    data = []
    for i, v in enumerate(values[1:], start=2):
        v = list(v) + [""] * (last + 2 - len(v))
        if v[q].strip().lower() in colors and v[lay["color"]].strip() and not v[lay["address"]].strip():
            old = [x.strip() for x in v[q:last + 1]]          # цвет, номер, артикул, телефон, адрес
            new = ["1"] + old[:-1]                               # количество = 1, остальное сдвигаем вправо
            for off, val in enumerate(new):
                data.append({"range": f"{_col_letter(q + off)}{i}", "values": [[val]]})
    if data:
        ws.batch_update(data, value_input_option="RAW")
        _invalidate()
        safe_sync_colors()
    return len(data) // max(1, last - q + 1)


def mark_delivered(order_nos: list) -> list:
    """Пишет в столбец «Статус» отметку о доставке.
    При PostgreSQL: мгновенно обновляет базу и кэш (~30 мс), а Google Таблицу и цвета обновляет в фоне."""
    wanted = set(order_nos)
    if not wanted:
        return []
    stamp = "Доставлен " + datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m %H:%M")

    def _sheet_write():
        with write_lock:
            lay = layout()
            no_col = lay["order_no"]
            st_col = lay["status"]
            vals = orders_ws().get_all_values()
            rows = []
            for idx, v in enumerate(vals[1:], start=2):
                ono = (v[no_col] if no_col < len(v) else "").strip()
                st = (v[st_col] if st_col < len(v) else "").strip()
                if ono in wanted and not st:
                    rows.append(idx)
            if rows:
                col = _col_letter(st_col)
                orders_ws().batch_update(
                    [{"range": f"{col}{r}", "values": [[stamp]]} for r in rows],
                    value_input_option="RAW",
                )
                safe_sync_colors()

    if _pg_on():
        import db
        marked = []
        updated_ids = []
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "SELECT id, order_no, status, raw_json FROM orders WHERE order_no = ANY(%s)",
                    (list(wanted),),
                )
                found = cur.fetchall()
                for oid, ono, col_status, raw in found:
                    r = dict(raw if isinstance(raw, dict) else json.loads(raw))
                    st_col = (col_status or "").strip().lower()
                    st_raw = (r.get("status") or "").strip().lower()
                    is_open = (not st_col or st_col.startswith("доставляется")) and (not st_raw or st_raw.startswith("доставляется"))
                    if not is_open:
                        log.info("mark_delivered: пропуск %s (col=%r, raw=%r)", ono, col_status, r.get("status"))
                        continue
                    r["status"] = stamp
                    cur.execute(
                        "UPDATE orders SET status = %s, raw_json = %s::jsonb, updated_at = NOW() WHERE id = %s",
                        (stamp, json.dumps(r, ensure_ascii=False), oid),
                    )
                    updated_ids.append(oid)
                    marked.append(r)
            c.commit()
            if updated_ids:
                with c.cursor() as cur:
                    cur.execute("SELECT order_no, status FROM orders WHERE id = ANY(%s)", (updated_ids,))
                    verified = cur.fetchall()
                log.info("mark_delivered: PG commit OK %d/%d -> %s", len(verified), len(wanted), verified)
            else:
                log.warning("mark_delivered: PG 0 обновлений для %s (найдено строк: %d)", sorted(wanted), len(found))
        if marked:
            _orders_bg["gen"] += 1
            if _cache["rows"] is not None:
                for cr in _cache["rows"]:
                    cst = (cr.get("status") or "").strip().lower()
                    if cr.get("order_no") in wanted and (not cst or cst.startswith("доставляется")):
                        cr["status"] = stamp
                _cache["t"] = time.time()
            else:
                _invalidate()
            _mirror_async(_sheet_write, f"mark_delivered:{len(marked)}")
        return marked

    # Резервный путь (если PostgreSQL не подключён)
    with write_lock:
        marked = [r for r in read_orders(force=True) if r["order_no"] in wanted and not r["status"]]
        rows = [r["row"] for r in marked]
        if rows:
            col = _col_letter(layout()["status"])
            orders_ws().batch_update(
                [{"range": f"{col}{r}", "values": [[stamp]]} for r in rows],
                value_input_option="RAW",
            )
            _invalidate()
            safe_sync_colors()
        return marked  # только те, что отмечены сейчас (повторное нажатие ничего не вернёт)


@_locked
def mark_site_processed(order_nos: list, who: str) -> list:
    """Пишет в столбец «Обработано» отметку, что менеджер связался с клиентом по заявке с сайта.
    Строка остаётся в общем списке заказов, но пропадает из экрана «Заявки с сайта»."""
    wanted = {str(x).strip() for x in (order_nos or []) if str(x).strip()}
    if not wanted:
        return []
    stamp = f"{who} · " + datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m %H:%M")

    def _sheet_write():
        with write_lock:
            col = layout().get("processed")
            if col is None:
                return
            lay = layout()
            no_col, ch_col = lay["order_no"], lay["channel"]
            vals = orders_ws().get_all_values()
            rows = []
            for idx, v in enumerate(vals[1:], start=2):
                ono = (v[no_col] if no_col < len(v) else "").strip()
                ch = (v[ch_col] if ch_col < len(v) else "").strip()
                pr = (v[col] if col < len(v) else "").strip()
                if ono in wanted and ch == "САЙТ" and not pr:
                    rows.append(idx)
            if rows:
                letter = _col_letter(col)
                orders_ws().batch_update(
                    [{"range": f"{letter}{r}", "values": [[stamp]]} for r in rows],
                    value_input_option="RAW",
                )

    if _pg_on():
        import db
        marked = []
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "SELECT id, raw_json FROM orders WHERE order_no = ANY(%s) AND channel = 'САЙТ'",
                    (list(wanted),),
                )
                for oid, raw in cur.fetchall():
                    r = dict(raw if isinstance(raw, dict) else json.loads(raw))
                    if r.get("processed"):
                        continue
                    r["processed"] = stamp
                    cur.execute(
                        "UPDATE orders SET raw_json = %s::jsonb, updated_at = NOW() WHERE id = %s",
                        (json.dumps(r, ensure_ascii=False), oid),
                    )
                    marked.append(r)
            c.commit()
        if marked:
            _orders_bg["gen"] += 1
            if _cache["rows"] is not None:
                for cr in _cache["rows"]:
                    if cr.get("order_no") in wanted and cr.get("channel") == "САЙТ" and not cr.get("processed"):
                        cr["processed"] = stamp
                _cache["t"] = time.time()
            else:
                _invalidate()
            _mirror_async(_sheet_write, f"mark_site_processed:{len(marked)}")
        return marked

    col = layout().get("processed")
    if col is None:
        return []
    marked = [r for r in read_orders(force=True)
              if r["order_no"] in wanted and r["channel"] == "САЙТ" and not r.get("processed")]
    rows = [r["row"] for r in marked if (r.get("row") or 0) > 1]
    if rows:
        letter = _col_letter(col)
        orders_ws().batch_update([{"range": f"{letter}{r}", "values": [[stamp]]} for r in rows],
                                  value_input_option="RAW")
        _invalidate()
    return marked


@_locked
def delete_site_request(order_no: str) -> bool:
    """Полностью удаляет строку заявки с сайта (длинное нажатие → крестик в приложении менеджера)."""
    order_no = str(order_no or "").strip()
    if not order_no:
        return False

    def _sheet_write():
        with write_lock:
            lay = layout()
            no_col, ch_col = lay["order_no"], lay["channel"]
            vals = orders_ws().get_all_values()
            for idx, v in enumerate(vals[1:], start=2):
                ono = (v[no_col] if no_col < len(v) else "").strip()
                ch = (v[ch_col] if ch_col < len(v) else "").strip()
                if ono == order_no and ch == "САЙТ":
                    orders_ws().delete_rows(idx)
                    break

    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("DELETE FROM orders WHERE order_no = %s AND channel = 'САЙТ'", (order_no,))
                deleted = cur.rowcount > 0
            c.commit()
        if deleted:
            _invalidate()
            _mirror_async(_sheet_write, f"delete_site_request:{order_no}")
        return deleted

    rows = [r["row"] for r in read_orders(force=True)
            if r["order_no"] == order_no and r["channel"] == "САЙТ" and (r.get("row") or 0) > 1]
    if not rows:
        return False
    orders_ws().delete_rows(rows[0])
    _invalidate()
    return True


_EDITABLE_FIELDS = {"size", "color", "qty", "ship", "delivery", "phone", "address", "client", "comment", "channel", "status"}
_PG_ORDER_COL = {
    "size": "size", "color": "color", "qty": "qty", "ship": "ship_date",
    "delivery": "delivery_date", "phone": "phone", "address": "address",
    "client": "client_name", "comment": "comment", "channel": "channel", "status": "status",
}


def update_order(order_no: str, fields: dict) -> bool:
    """Обновляет заказ: сначала в PostgreSQL (основной), затем фоном дублирует в Google Таблицу."""
    clean = {}
    for k, v in (fields or {}).items():
        if k not in _EDITABLE_FIELDS:
            continue
        if k == "qty":
            try:
                clean[k] = max(1, int(float(str(v).replace(",", "."))))
            except ValueError:
                continue
        else:
            clean[k] = str(v if v is not None else "").strip()
    if not clean:
        return False

    def _sheet_write():
        with write_lock:
            rows = read_orders(force=True)
            target = next((r for r in rows if r["order_no"] == order_no), None)
            if not target:
                return
            lay = layout()
            upd = [{"range": f"{_col_letter(lay[k])}{target['row']}", "values": [[val]]}
                   for k, val in clean.items() if k in lay]
            if upd:
                orders_ws().batch_update(upd, value_input_option="RAW")
                _colored.pop(target["row"], None)
                safe_sync_colors()

    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("SELECT id, raw_json FROM orders WHERE order_no = %s LIMIT 1", (order_no,))
                row = cur.fetchone()
                if not row:
                    return False
                oid, raw = row[0], (row[1] if isinstance(row[1], dict) else json.loads(row[1]))
                raw.update(clean)
                sets = [f"{_PG_ORDER_COL[k]} = %s" for k in clean if k in _PG_ORDER_COL]
                params = [clean[k] for k in clean if k in _PG_ORDER_COL]
                sets.append("raw_json = %s::jsonb")
                params.append(json.dumps(raw, ensure_ascii=False))
                sets.append("updated_at = NOW()")
                params.append(oid)
                cur.execute(f"UPDATE orders SET {', '.join(sets)} WHERE id = %s", params)
            c.commit()
        _invalidate()
        _mirror_async(_sheet_write, f"update_order:{order_no}")
        return True

    _sheet_write()
    _invalidate()
    return True


def delete_order(order_no: str) -> bool:
    """Удаляет заказ: сначала из PostgreSQL (основной), затем фоном дублирует удаление в Google Таблицу."""
    def _sheet_write():
        with write_lock:
            rows = read_orders(force=True)
            target = next((r for r in rows if r["order_no"] == order_no), None)
            if not target:
                return
            orders_ws().delete_rows(target["row"])
            _colored.clear()

    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("DELETE FROM orders WHERE order_no = %s", (order_no,))
                deleted = cur.rowcount > 0
            c.commit()
        if not deleted:
            return False
        _invalidate()
        _mirror_async(_sheet_write, f"delete_order:{order_no}")
        return True

    _sheet_write()
    _invalidate()
    return True


# ---------------------------------------------------------- ревизия склада и производства
REVISION_HEADERS = ["Ревизия", "Начата", "Начал", "Площадка", "Раздел", "Ключ", "Название", "Ед.",
                     "По системе", "Факт", "Внёс", "Когда", "Отправлена", "Отправил"]
_REV_COLS = {h: i for i, h in enumerate(REVISION_HEADERS)}  # 0-based


def _revision_ws():
    return _tab(config.REVISION_TAB, REVISION_HEADERS)


def _revision_rows(fresh: bool = False) -> list:
    """Все строки ревизий как список словарей (PostgreSQL при DATABASE_URL, иначе Google Таблица)."""
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "SELECT id, rev_id, started, started_by, area, area_label, item_key, "
                    "name, unit, system_qty, counted, counted_by, counted_at, sent, sent_by "
                    "FROM revisions ORDER BY id ASC"
                )
                rows = cur.fetchall()
        return [
            {"row": int(r[0]), "id": r[1], "started": r[2], "started_by": r[3],
             "area": r[4], "area_label": r[5], "key": r[6], "name": r[7],
             "unit": r[8], "system_qty": r[9], "counted": r[10],
             "counted_by": r[11], "counted_at": r[12], "sent": r[13], "sent_by": r[14]}
            for r in rows
        ]
    values = _revision_ws().get_all_values(fresh=fresh)
    out = []
    for i, v in enumerate(values[1:], start=2):
        if len(v) <= _REV_COLS["Ревизия"] or not v[_REV_COLS["Ревизия"]].strip():
            continue
        g = lambda k: (v[_REV_COLS[k]].strip() if _REV_COLS[k] < len(v) else "")
        out.append({"row": i, "id": g("Ревизия"), "started": g("Начата"), "started_by": g("Начал"),
                    "area": g("Площадка"), "area_label": g("Раздел"), "key": g("Ключ"), "name": g("Название"),
                    "unit": g("Ед."), "system_qty": g("По системе"), "counted": g("Факт"),
                    "counted_by": g("Внёс"), "counted_at": g("Когда"), "sent": g("Отправлена"), "sent_by": g("Отправил")})
    return out


def revision_active() -> dict:
    """Текущая незавершённая ревизия (последняя по ID, у которой строки ещё не отправлены), или None."""
    rows = _revision_rows()
    if not rows:
        return None
    last_id = rows[-1]["id"]
    group = [r for r in rows if r["id"] == last_id]
    if group[0]["sent"]:
        return None
    return {"id": last_id, "started": group[0]["started"], "started_by": group[0]["started_by"], "rows": group}


def revision_start(revision_id: str, who: str, items: list) -> None:
    """Начинает новую ревизию: по одной строке на каждую позицию с остатком по системе, факт пока пуст."""
    stamp = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m %H:%M")
    rows = [[revision_id, stamp, who, it["area"], it["area_label"], it["key"], it["name"], it["unit"],
            str(it["qty"]), "", "", "", "", ""] for it in items]
    if _pg_on():
        if rows:
            import db
            with db.conn() as c:
                with c.cursor() as cur:
                    cur.executemany(
                        "INSERT INTO revisions (rev_id, started, started_by, area, area_label, item_key, "
                        "name, unit, system_qty, counted, counted_by, counted_at, sent, sent_by) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        [tuple(r) for r in rows],
                    )
                c.commit()
            _mirror_async(lambda: _revision_ws().append_rows(rows, value_input_option="RAW"), f"rev_start:{revision_id}")
        return
    if rows:
        _revision_ws().append_rows(rows, value_input_option="RAW")
    _invalidate()


def revision_get(revision_id: str) -> list:
    return [r for r in _revision_rows(fresh=True) if r["id"] == revision_id]


def revision_save_counts(revision_id: str, area: str, entries: list, who: str) -> int:
    """entries: [{'key', 'counted'}] — вписывает факт по позициям площадки area этой ревизии. Возвращает, сколько записал."""
    stamp = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m %H:%M")
    if _pg_on():
        import db
        parsed = [(logic.fmt_qty(e["counted"]), who, stamp, revision_id, area, str(e.get("key"))) for e in entries if e.get("key") is not None]
        if not parsed:
            return 0
        with db.conn() as c:
            with c.cursor() as cur:
                n = 0
                for val, by, at, rid, ar, key in parsed:
                    cur.execute(
                        "UPDATE revisions SET counted=%s, counted_by=%s, counted_at=%s "
                        "WHERE rev_id=%s AND area=%s AND item_key=%s",
                        (val, by, at, rid, ar, key),
                    )
                    n += cur.rowcount
            c.commit()
        if n:
            def _mirror():
                ws = _revision_ws()
                vals = ws.get_all_values()
                rmap = {
                    (v[_REV_COLS["Ревизия"]].strip(), v[_REV_COLS["Площадка"]].strip(), v[_REV_COLS["Ключ"]].strip()): i
                    for i, v in enumerate(vals[1:], start=2)
                    if len(v) > _REV_COLS["Ключ"]
                }
                upd = []
                for val, by, at, rid, ar, key in parsed:
                    r = rmap.get((rid, ar, key))
                    if r:
                        upd.append({"range": f"{_col_letter(_REV_COLS['Факт'])}{r}:{_col_letter(_REV_COLS['Когда'])}{r}",
                                    "values": [[val, by, at]]})
                if upd:
                    ws.batch_update(upd, value_input_option="RAW")
            _mirror_async(_mirror, f"rev_counts:{revision_id}:{area}")
        return n
    rows = {r["key"]: r["row"] for r in _revision_rows(fresh=True) if r["id"] == revision_id and r["area"] == area}
    updates = []
    n = 0
    for e in entries:
        r = rows.get(str(e.get("key")))
        if r is None:
            continue
        updates.append({"range": f"{_col_letter(_REV_COLS['Факт'])}{r}:{_col_letter(_REV_COLS['Когда'])}{r}",
                        "values": [[logic.fmt_qty(e["counted"]), who, stamp]]})
        n += 1
    if updates:
        _revision_ws().batch_update(updates, value_input_option="RAW")
        _invalidate()
    return n


def revision_send(revision_id: str, who: str) -> int:
    """Отмечает ревизию отправленной ген. директору. Возвращает число строк."""
    stamp = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%d.%m %H:%M")
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("UPDATE revisions SET sent=%s, sent_by=%s WHERE rev_id=%s", (stamp, who, revision_id))
                n = cur.rowcount
            c.commit()
        if n:
            def _mirror():
                ws = _revision_ws()
                vals = ws.get_all_values()
                upd = [
                    {"range": f"{_col_letter(_REV_COLS['Отправлена'])}{i}:{_col_letter(_REV_COLS['Отправил'])}{i}",
                     "values": [[stamp, who]]}
                    for i, v in enumerate(vals[1:], start=2)
                    if len(v) > _REV_COLS["Ревизия"] and v[_REV_COLS["Ревизия"]].strip() == revision_id
                ]
                if upd:
                    ws.batch_update(upd, value_input_option="RAW")
            _mirror_async(_mirror, f"rev_send:{revision_id}")
        return n
    rows = [r["row"] for r in _revision_rows(fresh=True) if r["id"] == revision_id]
    if not rows:
        return 0
    updates = [{"range": f"{_col_letter(_REV_COLS['Отправлена'])}{r}:{_col_letter(_REV_COLS['Отправил'])}{r}",
               "values": [[stamp, who]]} for r in rows]
    _revision_ws().batch_update(updates, value_input_option="RAW")
    _invalidate()
    return len(rows)


def revision_history(limit: int = 20) -> list:
    """Сводка по отправленным ревизиям — самые свежие первыми."""
    rows = _revision_rows()
    groups = {}
    for r in rows:
        if not r["sent"]:
            continue
        g = groups.setdefault(r["id"], {"id": r["id"], "started": r["started"], "started_by": r["started_by"],
                                        "sent": r["sent"], "sent_by": r["sent_by"], "items": 0, "diffs": 0})
        g["items"] += 1
        try:
            if r["counted"] != "" and float(r["counted"].replace(",", ".")) != float((r["system_qty"] or "0").replace(",", ".")):
                g["diffs"] += 1
        except ValueError:
            pass
    return list(groups.values())[::-1][:limit]


# ---------------------------------------------------------- пользователи
_LABEL_TO_KEY = {v.lower(): k for k, v in config.ROLE_LABELS.items()}


def load_users() -> dict:
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("SELECT user_id, name, role FROM bot_users")
                rows = cur.fetchall()
        users = {}
        for uid, name, role_label in rows:
            role = _LABEL_TO_KEY.get((role_label or "").strip().lower()) or (role_label if role_label in config.ROLE_LABELS else None)
            if role:
                users[int(uid)] = {"name": name or "", "role": role}
        return users
    users = {}
    for v in _tab(config.USERS_TAB, USERS_HEADERS).get_all_values()[1:]:
        if len(v) >= 3 and v[0].strip().isdigit():
            role = _LABEL_TO_KEY.get(v[2].strip().lower())
            if role:
                users[int(v[0])] = {"name": v[1], "role": role}
    return users


def save_user(uid: int, name: str, role: str) -> None:
    role_label = config.ROLE_LABELS[role]
    def _sheet_write():
        ws = _tab(config.USERS_TAB, USERS_HEADERS)
        row = [str(uid), name, role_label]
        ids = ws.col_values(1)
        if str(uid) in ids:
            i = ids.index(str(uid)) + 1
            ws.update(values=[row], range_name=f"A{i}:C{i}", value_input_option="RAW")
        else:
            ws.append_row(row, value_input_option="RAW")
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "INSERT INTO bot_users (user_id, name, role, updated_at) VALUES (%s, %s, %s, NOW()) "
                    "ON CONFLICT (user_id) DO UPDATE SET name=EXCLUDED.name, role=EXCLUDED.role, updated_at=NOW()",
                    (int(uid), name, role_label),
                )
            c.commit()
        _mirror_async(_sheet_write, f"save_user:{uid}")
        return
    _sheet_write()


def delete_user(uid: int) -> None:
    def _sheet_write():
        ws = _tab(config.USERS_TAB, USERS_HEADERS)
        ids = ws.col_values(1)
        if str(uid) in ids:
            ws.delete_rows(ids.index(str(uid)) + 1)
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("DELETE FROM bot_users WHERE user_id = %s", (int(uid),))
            c.commit()
        _mirror_async(_sheet_write, f"delete_user:{uid}")
        return
    _sheet_write()


# ---------------------------------------------------------------- группы
def load_groups() -> list:
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("SELECT chat_id FROM bot_groups WHERE chat_type = 'chat' ORDER BY added_at ASC")
                return [int(r[0]) for r in cur.fetchall()]
    groups = []
    for v in _tab(config.GROUPS_TAB, GROUPS_HEADERS).get_all_values()[1:]:
        if len(v) >= 2 and v[0] == "chat" and v[1].strip().lstrip("-").isdigit():
            groups.append(int(v[1]))
    return groups


def add_group(chat_id: int) -> None:
    def _sheet_write():
        ws = _tab(config.GROUPS_TAB, GROUPS_HEADERS)
        vals = ws.get_all_values()
        if not any(len(v) >= 2 and v[0] == "chat" and v[1] == str(chat_id) for v in vals[1:]):
            ws.append_row(["chat", str(chat_id)], value_input_option="RAW")
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "INSERT INTO bot_groups (chat_id, chat_type) VALUES (%s, 'chat') ON CONFLICT (chat_id) DO NOTHING",
                    (int(chat_id),),
                )
            c.commit()
        _mirror_async(_sheet_write, f"add_group:{chat_id}")
        return
    _sheet_write()


def remove_group(chat_id: int) -> None:
    def _sheet_write():
        ws = _tab(config.GROUPS_TAB, GROUPS_HEADERS)
        for i, v in enumerate(ws.get_all_values(), start=1):
            if len(v) >= 2 and v[0] == "chat" and v[1] == str(chat_id):
                ws.delete_rows(i)
                return
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute("DELETE FROM bot_groups WHERE chat_id = %s", (int(chat_id),))
            c.commit()
        _mirror_async(_sheet_write, f"remove_group:{chat_id}")
        return
    _sheet_write()


# --------------------------------------------------------------- остатки
_COLOR_BY_HEADER = (("черн", "04"), ("бел", "06"))


def _stock_ws():
    ws = _tabs.get("stock")
    if ws is None:
        book = get_book()
        try:
            ws = book.worksheet(config.STOCK_TAB)
        except gspread.WorksheetNotFound:
            # листа нет — создаём таблицу остатков в том виде, как её ведёт менеджер: размеры в строках, цвета в столбцах
            ws = book.add_worksheet(title=config.STOCK_TAB, rows=20, cols=3)
            ws.update(values=[["Кровати", "Черный (шт.)", "Белый (Шт.)"]] +
                      [[w, 0, 0] for w in sorted({int(c.split(".")[0]) for c in config.STOCK_CODES})],
                      range_name="A1", value_input_option="USER_ENTERED")
        _tabs["stock"] = ws
        ws = _tabs["stock"]
    return ws


def _stock_layout(values: list) -> tuple:
    """(столбец по коду цвета {'04': 1, '06': 2}, строка по ширине {'120': 2, ...}) — номера с единицы."""
    cols = {"04": 2, "06": 3}  # по умолчанию B — чёрная, C — белая
    for i, h in enumerate(values[0] if values else [], start=1):
        for key, color in _COLOR_BY_HEADER:
            if key in h.lower():
                cols[color] = i
    rows = {}
    for r, v in enumerate(values[1:], start=2):
        if v and v[0].strip().isdigit():
            rows[v[0].strip()] = r
    return cols, rows


def add_stock(code: str, qty: int, who: str = "") -> None:
    """Меняет число в таблице остатков прямо в ячейке (новые строки не добавляются)."""
    width, color = code.split(".")
    ws = _stock_ws()
    values = ws.get_all_values(fresh=True)
    cols, rows = _stock_layout(values)
    row = rows.get(width)
    if row is None:  # такого размера в таблице ещё нет — добавляем строку
        row = len(values) + 1
        ws.update(values=[[int(width)]], range_name=f"A{row}", value_input_option="USER_ENTERED")
    ws.update_cell(row, cols.get(color, 2 if color == "04" else 3), int(qty))


def latest_stock(fresh: bool = False) -> dict:
    """{'120.04': (5, '')} — текущие числа из таблицы остатков. Пустая ячейка = нет данных.
    fresh=True — перед записью нового остатка (иначе можно затереть ручную правку)."""
    values = _stock_ws().get_all_values(fresh=fresh)
    cols, rows = _stock_layout(values)
    res = {}
    for width, r in rows.items():
        for color, c in cols.items():
            cell = values[r - 1][c - 1].strip() if len(values[r - 1]) >= c else ""
            if cell == "":
                continue
            try:
                res[f"{width}.{color}"] = (int(float(cell.replace(",", ".").replace(" ", ""))), "")
            except ValueError:
                continue
    return res


# --------------------------------------------------------------- каркасы
FRAMES_HEADERS = ["Размер", "Количество"]


def frame_widths() -> list:
    return sorted({int(c.split(".")[0]) for c in config.STOCK_CODES})


def _frames_ws():
    """Вкладка со сваренными каркасами. Подходит и «Свареные каркасы», и «Сваренные каркасы»; нет — создаём."""
    ws = _tabs.get("frames")
    if ws is None:
        book = get_book()
        names = [config.FRAMES_TAB, "Свареные каркасы", "Сваренные каркасы", "Каркасы"]
        for n in names:
            try:
                ws = book.worksheet(n)
                break
            except gspread.WorksheetNotFound:
                continue
        if ws is None:
            ws = book.add_worksheet(title=config.FRAMES_TAB, rows=50, cols=2)
            ws.append_row(FRAMES_HEADERS, value_input_option="RAW")
        _tabs["frames"] = ws
        ws = _tabs["frames"]
    values = ws.get_all_values()
    have = {v[0].strip() for v in values[1:] if v and v[0].strip()}
    missing = [w for w in frame_widths() if str(w) not in have]
    if missing:
        ws.append_rows([[w, 0] for w in missing], value_input_option="USER_ENTERED")
    return ws


def _frames_col(values: list) -> int:
    """Номер столбца (с 0) с количеством: по заголовку «Кол…» (в вашей таблице он с опечаткой), иначе второй."""
    for i, h in enumerate(values[0] if values else []):
        if (h or "").strip().lower().startswith("кол"):
            return i
    return 1


def _num(x) -> int:
    try:
        return int(float(str(x).replace(",", ".").replace(" ", "") or 0))
    except ValueError:
        return 0


def _legs_start(values: list) -> int:
    """Строка (с 0), где начинается блок «Размер ножки»; нет блока — конец листа."""
    for i, v in enumerate(values):
        if v and v[0].strip().lower().startswith("размер нож"):
            return i
    return len(values)


def frames_get() -> dict:
    """{ширина: сколько сваренных каркасов} — только верхний блок, без ножек."""
    ws = _frames_ws()
    values = ws.get_all_values()
    col = _frames_col(values)
    res = {w: 0 for w in frame_widths()}
    for v in values[1:_legs_start(values)]:
        if v and v[0].strip().isdigit():
            res[int(v[0])] = _num(v[col]) if col < len(v) else 0
    return res


def _legs_cells(values: list) -> dict:
    """Блок «Размер ножки» в любом месте листа -> {высота: (строка, {цвет: столбец})}, номера с единицы.
    Цвет '' — одно количество (сваренные); '04'/'06' — чёрные/белые, если под заголовком есть «Черные»/«Белые»
    (шапка может занимать две строки из-за объединённых ячеек)."""
    for r, row in enumerate(values):
        for c, cell in enumerate(row):
            if not cell.strip().lower().startswith("размер нож"):
                continue
            colors, res, rr = {}, {}, r + 1
            for hr in (r, r + 1, r + 2):  # шапка: ищем «черн»/«бел» в двух строках под заголовком
                if hr < len(values):
                    for cc, h in enumerate(values[hr]):
                        low = h.strip().lower()
                        if cc > c and low.startswith("черн"):
                            colors["04"] = cc + 1
                        elif cc > c and low.startswith("бел"):
                            colors["06"] = cc + 1
            while rr < len(values) and not (values[rr][c].strip().isdigit() if c < len(values[rr]) else False) and rr <= r + 2:
                rr += 1  # пропускаем вторую строку шапки
            while rr < len(values):
                v = values[rr][c].strip() if c < len(values[rr]) else ""
                if not v.isdigit():
                    break
                res[int(v)] = (rr + 1, colors or {"": c + 2})
                rr += 1
            return res
    return {}


def _legs_ws(kind: str):
    """Ножки: сваренные — на листе сваренных каркасов, окрашенные — на листе «Остатки»."""
    return _stock_ws() if kind == "painted" else _frames_ws()


def legs_get(kind: str = "welded") -> dict:
    """Сваренные: {высота: шт.}. Окрашенные по цветам: {высота: {'04': чёрных, '06': белых}}."""
    values = _legs_ws(kind).get_all_values()
    res = {}
    for h, (r, cols) in sorted(_legs_cells(values).items()):
        nums = {color: _num(_cell(values, r, c - 1)) for color, c in cols.items()}
        res[h] = nums[""] if "" in nums else nums
    return res


def legs_add(height: int, delta: int, kind: str = "welded", color: str = "") -> int:
    """Меняет число ножек высоты height (и цвета, если блок по цветам). Ниже нуля не уходит. Возвращает новое число."""
    ws = _legs_ws(kind)
    values = ws.get_all_values(fresh=True)
    cell = _legs_cells(values).get(int(height))
    if not cell:
        raise ValueError(f"нет строки для ножек {height}")
    r, cols = cell
    c = cols.get(color) or cols.get("")
    if not c:
        raise ValueError("выберите цвет ножек")
    new = max(0, _num(_cell(values, r, c - 1)) + delta)
    ws.update_cell(r, c, new)
    return new


def frames_add(width: int, delta: int, who: str = "") -> int:
    """Меняет число каркасов размера width прямо в ячейке (минус — убрать, ниже нуля не уходит). Возвращает новое число."""
    ws = _frames_ws()
    values = ws.get_all_values(fresh=True)
    col = _frames_col(values)
    for i, v in enumerate(values[1:], start=2):
        if v and v[0].strip() == str(width):
            new = max(0, (_num(v[col]) if col < len(v) else 0) + delta)
            ws.update_cell(i, col + 1, new)
            return new
    ws.append_row([width, max(0, delta)], value_input_option="RAW")
    return max(0, delta)


# ------------------------------------------------------------- заготовки
# Лист «Заготовки»: сверху строки размеров (120…200) с деталями, справа общие позиции (ноги 25/30/35, уголки) —
# у них одна объединённая ячейка, число хранится в строке 2. Ниже таблица «На сколько кроватей хватает».
COMMON_START = ("Ноги 25", "Ноги 30", "Ноги 35")


def _blanks_ws():
    ws = _tabs.get("blanks")
    if ws is None:
        ws = get_book().worksheet(config.BLANKS_TAB)  # лист создаёт человек; нет листа — ошибка, функция выключена
        _tabs["blanks"] = ws
        ws = _tabs["blanks"]
    return ws


def _blanks_layout(values: list) -> dict:
    header = values[0] if values else []
    per, common, is_common = {}, {}, False
    for i, h in enumerate(header[1:], start=1):
        name = h.replace("(шт.)", "").replace("(шт)", "").strip()
        if not name:
            continue
        if name.startswith(COMMON_START):
            is_common = True
        if is_common:
            common[name + (" (общие)" if name in per else "")] = i
        else:
            per[name] = i
    sizes, bottom, top = {}, {}, True
    for r, v in enumerate(values[1:], start=2):
        a = (v[0] if v else "").strip()
        if a.lower() == "размер":
            top = False
            continue
        if a.isdigit():
            (sizes if top else bottom)[int(a)] = r
    return {"per": per, "common": common, "sizes": sizes, "bottom": bottom}


def _cell(values: list, r: int, c: int) -> str:
    return values[r - 1][c].strip() if r - 1 < len(values) and c < len(values[r - 1]) else ""


LONG_HEADERS = ["Деталь", "Количество"]


def _long_seed() -> dict:
    """Сколько длинных деталей уже лежит на листе «Заготовки» по размерам (сумма) — чтобы не потерять остатки при переходе
    на общий счёт длинных заготовок."""
    try:
        values = _blanks_ws().get_all_values()
        lay = _blanks_layout(values)
        return {n: sum(_num(_cell(values, r, lay["per"][n])) for r in lay["sizes"].values())
                for n in logic.LONG_PARTS if n in lay["per"]}
    except Exception:
        log.exception("Длинные заготовки: не смог посчитать остатки по размерам")
        return {}


def _long_ws():
    """Лист «Длинные заготовки»: одна строка на деталь. Нет листа или детали — создаём, начальный остаток = сумма по размерам."""
    ws = _tab(config.LONG_TAB, LONG_HEADERS)
    have = {v[0].strip() for v in ws.get_all_values()[1:] if v and v[0].strip()}
    missing = [n for n in logic.LONG_PARTS if n not in have]
    if missing:
        seed = _long_seed()
        ws.append_rows([[n, seed.get(n, 0)] for n in missing], value_input_option="RAW")
    return ws


def long_get() -> dict:
    """{деталь: сколько есть} — длинные заготовки, одни на все размеры."""
    res = {n: 0 for n in logic.LONG_PARTS}
    for v in _long_ws().get_all_values()[1:]:
        if v and v[0].strip() in res and len(v) > 1:
            res[v[0].strip()] = _num(v[1])
    return res


def _long_apply(changes: list) -> dict:
    """changes: [(деталь, изменение)] -> {(деталь, номер по порядку): (было, стало)}; ниже нуля не уходит."""
    ws = _long_ws()
    values = ws.get_all_values(fresh=True)
    rows = {v[0].strip(): i for i, v in enumerate(values[1:], start=2) if v and v[0].strip()}
    cur = {n: (_num(values[r - 1][1]) if len(values[r - 1]) > 1 else 0) for n, r in rows.items()}
    res, updates = [], {}
    for name, d in changes:
        if name not in rows:
            raise ValueError(f"нет строки для «{name}»")
        before = cur[name]
        cur[name] = max(0, before + int(d))
        updates[name] = cur[name]
        res.append((before, cur[name]))
    if updates:
        ws.batch_update([{"range": f"B{rows[n]}", "values": [[v]]} for n, v in updates.items()], value_input_option="RAW")
    return res


def blanks_get() -> dict:
    """{'per': [поперечные детали], 'common': [общие], 'sizes': {ширина: {деталь: число}}, 'common_qty': {общая: число},
    'long': {длинная деталь: число}}. Длинные детали одни на все размеры и в 'per' / 'sizes' не входят."""
    values = _blanks_ws().get_all_values()
    lay = _blanks_layout(values)
    per = {n: c for n, c in lay["per"].items() if n not in logic.LONG_PARTS}
    return {
        "per": list(per), "common": list(lay["common"]),
        "sizes": {w: {n: _num(_cell(values, r, c)) for n, c in per.items()} for w, r in sorted(lay["sizes"].items())},
        "common_qty": {n: _num(_cell(values, 2, c)) for n, c in lay["common"].items()},
        "long": long_get(),
    }


def blanks_add(changes: list) -> list:
    """changes: [(ширина или None для общих, деталь, изменение)]. Ниже нуля не уходит.
    Длинные детали (logic.LONG_PARTS) лежат одной кучей для всех размеров — ширина у них не важна.
    Возвращает [(ширина, деталь, было, стало)] в том же порядке."""
    ws = _blanks_ws()
    values = ws.get_all_values(fresh=True)
    lay = _blanks_layout(values)
    cur, res, updates, long_idx = {}, [], [], []
    for w, name, d in changes:
        if name in logic.LONG_PARTS:
            long_idx.append(len(res))
            res.append((w, name, None, None))
            continue
        if w is None:
            r, c = 2, lay["common"].get(name)
        else:
            r, c = lay["sizes"].get(int(w)), lay["per"].get(name)
        if r is None or c is None:
            raise ValueError(f"нет ячейки для «{name}» {w or ''}")
        before = cur.get((r, c), _num(_cell(values, r, c)))
        after = max(0, before + int(d))
        cur[(r, c)] = after
        res.append((w, name, before, after))
    if long_idx:
        done = _long_apply([(changes[i][1], changes[i][2]) for i in long_idx])
        for i, (before, after) in zip(long_idx, done):
            res[i] = (res[i][0], res[i][1], before, after)
    for (r, c), v in cur.items():
        updates.append({"range": f"{_col_letter(c)}{r}", "values": [[v]]})
    if updates:
        ws.batch_update(updates, value_input_option="RAW")
    return res


BLANKS_MERGE = (("Изголовье", "Изголовье правое", "Изголовье левое"), ("Ноги", "Ноги правая", "Ноги левая"))


def blanks_merge() -> list:
    """Разовая переделка листа «Заготовки»: правое + левое -> одна колонка (изголовье, ноги).
    Остатки складываются, лишняя колонка удаляется только в верхней таблице (нижняя «На сколько хватает» не трогается).
    Если колонки уже объединены — ничего не делает. Возвращает, что объединено."""
    ws = _blanks_ws()
    done = []
    for new, a, b in BLANKS_MERGE:
        values = ws.get_all_values(fresh=True)
        lay = _blanks_layout(values)
        if a not in lay["per"] or b not in lay["per"] or not lay["sizes"]:
            continue
        ca, cb = lay["per"][a], lay["per"][b]
        keep, drop = min(ca, cb), max(ca, cb)
        updates = [{"range": f"{_col_letter(keep)}1", "values": [[f"{new} (шт.)"]]}]
        for w, r in lay["sizes"].items():
            updates.append({"range": f"{_col_letter(keep)}{r}",
                            "values": [[_num(_cell(values, r, ca)) + _num(_cell(values, r, cb))]]})
        ws.batch_update(updates, value_input_option="RAW")
        get_book().batch_update({"requests": [{"deleteRange": {
            "range": {"sheetId": ws.id, "startRowIndex": 0, "endRowIndex": max(lay["sizes"].values()),
                      "startColumnIndex": drop, "endColumnIndex": drop + 1},
            "shiftDimension": "COLUMNS"}}]})
        ws.forget()
        done.append(f"«{a}» + «{b}» → «{new}»")
    if done:
        blanks_refresh()
    return done


def blanks_refresh() -> dict:
    """Пересчитывает таблицу «На сколько кроватей хватает» на листе и возвращает {ширина: (хватает, не хватает)}."""
    ws = _blanks_ws()
    values = ws.get_all_values()
    lay = _blanks_layout(values)
    data = {w: {n: _num(_cell(values, r, c)) for n, c in lay["per"].items() if n not in logic.LONG_PARTS}
            for w, r in lay["sizes"].items()}
    res = {w: logic.blanks_enough(parts) for w, parts in sorted(data.items())}  # поперечные; длинные — на своём листе
    updates = []
    for w, r in lay["bottom"].items():
        if w in res:
            n, text = res[w]
            updates.append({"range": f"B{r}:C{r}", "values": [[n, text or "Всего хватает"]]})
    if updates:
        ws.batch_update(updates, value_input_option="RAW")
    return res


# ------------------------------------------------- склад: сырьё и ТМЦ
INV_HEADERS = ["Название", "Остаток", "Ед.", "Минимум"]


def _inv_ws(kind: str):
    return _tab(config.INV_TABS[kind], INV_HEADERS)


def _inv_cols(header: list) -> dict:
    """Столбцы ищем по названию в шапке (название, остаток/количество, ед., минимум), иначе 1–4 по порядку."""
    cols = {"name": 0, "qty": 1, "unit": 2, "min": 3}
    for i, h in enumerate(header):
        t = (h or "").strip().lower()
        if t.startswith("назв") or t.startswith("позиц") or t.startswith("материал"):
            cols["name"] = i
        elif t.startswith("остат") or t.startswith("кол"):
            cols["qty"] = i
        elif t.startswith("ед"):
            cols["unit"] = i
        elif t.startswith("мин"):
            cols["min"] = i
    return cols


def _fnum(x) -> float:
    try:
        return float(str(x).replace(",", ".").replace(" ", "") or 0)
    except ValueError:
        return 0.0


def inv_get(kind: str, fresh: bool = False) -> list:
    """[{'row', 'name', 'qty', 'unit', 'min'}] — позиции склада из таблицы."""
    values = _inv_ws(kind).get_all_values(fresh=fresh)
    cols = _inv_cols(values[0] if values else [])
    res = []
    for i, v in enumerate(values[1:], start=2):
        g = lambda k: (v[cols[k]].strip() if cols[k] < len(v) else "")
        if g("name"):
            res.append({"row": i, "name": g("name"), "qty": _fnum(g("qty")), "unit": g("unit"), "min": _fnum(g("min"))})
    return res


def inv_set(kind: str, row: int, qty: float) -> None:
    ws = _inv_ws(kind)
    cols = _inv_cols(ws.row_values(1))
    ws.update_cell(row, cols["qty"] + 1, int(qty) if float(qty).is_integer() else round(qty, 3))


def inv_new(kind: str, name: str, unit: str = "", minimum: float = 0) -> None:
    ws = _inv_ws(kind)
    cols = _inv_cols(ws.row_values(1))
    row = [""] * (max(cols.values()) + 1)
    row[cols["name"]], row[cols["qty"]], row[cols["unit"]] = name, 0, unit
    if minimum:
        row[cols["min"]] = int(minimum) if float(minimum).is_integer() else minimum
    ws.append_row(row, value_input_option="RAW")


# --------------------------------------------------------------- возвраты
RETURNS_HEADERS = ["Дата", "Тип возврата", "Размер", "Статус"]
RET_TAKEN = "Забрал курьер"
RET_DONE = "Принят на склад"


def _returns_ws():
    return _tab(config.RETURNS_TAB, RETURNS_HEADERS)


def add_returns(items: list, day) -> None:
    """items: [(тип возврата, размер текстом)]. Каждая кровать — строка со статусом «Забрал курьер»."""
    if not items:
        return
    d = day.strftime("%d.%m.%Y")
    rows = [[d, kind, size, RET_TAKEN] for kind, size in items]
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.executemany(
                    "INSERT INTO returns_log (ret_date, ret_type, size, status) VALUES (%s, %s, %s, %s)",
                    [(d, kind, size, RET_TAKEN) for kind, size in items],
                )
            c.commit()
        _mirror_async(lambda: _returns_ws().append_rows(rows, value_input_option="RAW"), "add_returns")
        return
    _returns_ws().append_rows(rows, value_input_option="RAW")


def pending_returns() -> list:
    """Возвраты, которые курьер забрал, но склад ещё не принял: [{'row', 'date', 'type', 'size'}]."""
    if _pg_on():
        import db
        with db.conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    "SELECT id, ret_date, ret_type, size FROM returns_log "
                    "WHERE btrim(size) <> '' AND status IN ('', %s) ORDER BY id ASC",
                    (RET_TAKEN,),
                )
                return [{"row": int(r[0]), "date": r[1], "type": r[2], "size": r[3]} for r in cur.fetchall()]
    res = []
    for i, v in enumerate(_returns_ws().get_all_values()[1:], start=2):
        v = list(v) + [""] * (4 - len(v))
        if v[2].strip() and v[3].strip() in ("", RET_TAKEN):
            res.append({"row": i, "date": v[0].strip(), "type": v[1].strip(), "size": v[2].strip()})
    return res


def mark_returns_received(rows: list) -> list:
    """Ставит «Принят на склад» тем из указанных строк, которые всё ещё ждут приёмки. Возвращает принятые."""
    wanted = {int(x) for x in rows}
    if _pg_on():
        import db
        ok = [r for r in pending_returns() if r["row"] in wanted]
        if ok:
            ids = [r["row"] for r in ok]
            with db.conn() as c:
                with c.cursor() as cur:
                    cur.execute("UPDATE returns_log SET status = %s WHERE id = ANY(%s)", (RET_DONE, ids))
                c.commit()

            def _mirror():
                ws = _returns_ws()
                vals = ws.get_all_values()
                upd = []
                for item in ok:
                    for idx, v in enumerate(vals[1:], start=2):
                        v = list(v) + [""] * (4 - len(v))
                        if v[0].strip() == item["date"] and v[1].strip() == item["type"] and v[2].strip() == item["size"] and v[3].strip() in ("", RET_TAKEN):
                            upd.append({"range": f"D{idx}", "values": [[RET_DONE]]})
                            vals[idx - 1] = [v[0], v[1], v[2], RET_DONE]
                            break
                if upd:
                    ws.batch_update(upd, value_input_option="RAW")
            _mirror_async(_mirror, "mark_returns_received")
        return ok
    ok = [r for r in pending_returns() if r["row"] in wanted]
    if ok:
        _returns_ws().batch_update([{"range": f"D{r['row']}", "values": [[RET_DONE]]} for r in ok],
                                   value_input_option="RAW")
    return ok


# -------------------------------------------------------------- отгрузки
def add_shipment(code: str, qty: int, who: str, before, after, day, order_no: str = "",
                 legs: str = "", channel: str = "") -> None:
    """Запись «кровать отгружена» (курьер отметил доставку); before/after — остаток до и после (None, если не списывали)."""
    width, color = code.split(".")
    _tab(config.SHIP_TAB, SHIP_HEADERS).append_row(
        [_now_str(), day.strftime("%d.%m.%Y"), code, f"{width}/{legs or 30}",
         {"04": "чёрная", "06": "белая"}.get(color, color), qty,
         "" if before is None else before, "" if after is None else after, who, order_no, legs, channel],
        value_input_option="RAW")


def shipped_on(day) -> dict:
    """{'160.04': 2} — сколько отгружено в указанный день."""
    want = day.strftime("%d.%m.%Y")
    res: dict = {}
    for v in _tab(config.SHIP_TAB, SHIP_HEADERS).get_all_values()[1:]:
        if len(v) >= 6 and v[1].strip() == want:
            try:
                res[v[2].strip()] = res.get(v[2].strip(), 0) + int(float(v[5]))
            except ValueError:
                continue
    return res


# ------------------------------------------ упаковочная: склад в упаковке и таблица отгрузки
PACK_HEADERS = ["Размер", "Ножки", "Цвет", "Количество"]
PACKSHIP_HEADERS = ["Дата", "Время", "Площадка", "Размер", "Ножки", "Цвет", "Кол-во", "Кто отметил"]
_COLOR_WORDS = {"04": "чёрная", "06": "белая"}


def _color_code(text: str):
    """«чёрная» / «Черный» / «ч» -> '04'; «белая» / «б» -> '06'; непонятное -> None."""
    t = (text or "").strip().lower().replace("ё", "е")
    return "04" if t.startswith("ч") else "06" if t.startswith("б") else None


def _pack_key_of(row: list):
    """Строка листа «Упаковка» -> ключ '140.30.04' или None."""
    if len(row) < 3 or not row[0].strip().isdigit():
        return None
    color, legs = _color_code(row[2]), row[1].strip()
    return logic.pack_key(int(row[0]), legs, color) if color and legs in logic.LEGS else None


def _pack_ws():
    """Лист «Упаковка»: готовые кровати в упаковке. Нет листа или строки — создаём (все размеры × ножки × цвет, нули)."""
    ws = _tab(config.PACK_TAB, PACK_HEADERS)
    have = {_pack_key_of(v) for v in ws.get_all_values()[1:]}
    missing = [k for k in logic.pack_keys() if k not in have]
    if missing:
        rows = []
        for k in missing:
            w, l, c = k.split(".")
            rows.append([int(w), int(l), _COLOR_WORDS[c], 0])
        ws.append_rows(rows, value_input_option="RAW")
    return ws


def pack_get() -> dict:
    """{'140.30.04': сколько кроватей в упаковке} — только ненулевые."""
    res = {}
    for v in _pack_ws().get_all_values()[1:]:
        k = _pack_key_of(v)
        if k and len(v) > 3 and _num(v[3]) > 0:
            res[k] = res.get(k, 0) + _num(v[3])
    return res


@_locked
def pack_add(changes: list) -> list:
    """changes: [(ключ '140.30.04', изменение)] -> [(ключ, было, стало)]. Ниже нуля не уходит."""
    ws = _pack_ws()
    values = ws.get_all_values(fresh=True)
    rows = {}
    for i, v in enumerate(values[1:], start=2):
        k = _pack_key_of(v)
        if k and k not in rows:
            rows[k] = i
    cur = {k: (_num(values[r - 1][3]) if len(values[r - 1]) > 3 else 0) for k, r in rows.items()}
    res, updates = [], {}
    for k, d in changes:
        if k not in rows:
            raise ValueError(f"нет строки для {logic.pack_name(k)}")
        before = cur[k]
        cur[k] = max(0, before + int(d))
        updates[k] = cur[k]
        res.append((k, before, cur[k]))
    if updates:
        ws.batch_update([{"range": f"D{rows[k]}", "values": [[v]]} for k, v in updates.items()], value_input_option="RAW")
    return res


def packship_rows(day) -> dict:
    """Что за указанный день уже внесено в таблицу отгрузки: {(площадка, ключ): шт.}."""
    want = day.strftime("%d.%m.%Y")
    res: dict = {}
    for v in _tab(config.PACKSHIP_TAB, PACKSHIP_HEADERS).get_all_values()[1:]:
        if len(v) >= 7 and v[0].strip() == want and v[3].strip().isdigit():
            color = _color_code(v[5])
            if color and v[4].strip() in logic.LEGS:
                k = (v[2].strip(), logic.pack_key(v[3].strip(), v[4].strip(), color))
                res[k] = res.get(k, 0) + _num(v[6])
    return res


@_locked
def packship_add(lines: list, who: str, day) -> None:
    """Дописывает в «Таблицу отгрузки» то, что отгрузили: lines = [{'channel', 'key', 'qty'}].
    При PostgreSQL: сразу обновляет снимок sheet_snapshots (чтобы отгруженные кровати НЕ возвращались в список!)."""
    if not lines:
        return
    now = datetime.now(ZoneInfo(config.TIMEZONE))
    rows = []
    for l in lines:
        w, legs, c = l["key"].split(".")
        rows.append([day.strftime("%d.%m.%Y"), now.strftime("%H:%M"), l["channel"], int(w), int(legs),
                     _COLOR_WORDS.get(c, c), l["qty"], who])
    ws = _tab(config.PACKSHIP_TAB, PACKSHIP_HEADERS)
    if _pg_on():
        try:
            import db
            cur_vals = db.snapshot_get(config.PACKSHIP_TAB) or [list(PACKSHIP_HEADERS)]
            new_vals = list(cur_vals) + rows
            db.snapshot_set(config.PACKSHIP_TAB, new_vals)
            ws.forget()
        except Exception:
            log.exception("Не удалось записать отгрузку в PostgreSQL snapshot «%s»", config.PACKSHIP_TAB)
    try:
        ws.append_rows(rows, value_input_option="RAW")
    except Exception:
        log.exception("Не удалось продублировать отгрузку в Google Таблицу «%s»", config.PACKSHIP_TAB)


def packship_log(today, days: int = 14, limit: int = 300) -> list:
    """Последние отгрузки из таблицы, свежие сверху: [{'date','time','channel','name','qty','who'}]."""
    first = today - timedelta(days=days - 1)
    res = []
    for v in _tab(config.PACKSHIP_TAB, PACKSHIP_HEADERS).get_all_values()[1:]:
        if len(v) < 7 or not v[3].strip().isdigit():
            continue
        try:
            d = datetime.strptime(v[0].strip(), "%d.%m.%Y").date()
        except ValueError:
            continue
        if d < first:
            continue
        color = _color_code(v[5]) or ""
        name = logic.pack_name(logic.pack_key(v[3].strip(), v[4].strip(), color)) if color else f"{v[3]}/{v[4]} {v[5]}"
        res.append({"day": d, "date": v[0].strip()[:5], "time": v[1].strip(), "channel": v[2].strip(), "name": name,
                    "qty": _num(v[6]), "who": (v[7] if len(v) > 7 else "").strip()})
    res.sort(key=lambda x: (x["day"], x["time"]), reverse=True)
    for x in res:
        x["day"] = str(x["day"])
    return res[:limit]


# ---------------------------------------------------------------- Маркет
_OLD_NOTES = ("было до запуска", "первый запуск")


def _handled(tab: str) -> set:
    """ID, о которых бот уже сообщал. Записи «было до запуска» не считаются: такие заказы снова сверяются с таблицей."""
    return {v[0].strip() for v in _tab(tab, MARKET_HEADERS).get_all_values()[1:]
            if v and v[0].strip() and (len(v) < 4 or v[3].strip() not in _OLD_NOTES)}


def table_order_ids() -> set:
    """Номера заказов, которые уже есть в таблице (у Озона «123-1#2» считается как «123-1»)."""
    return {r["order_no"].split("#")[0] for r in read_orders()}


def market_seen() -> set:
    """ID заказов Маркета, о которых бот уже знает."""
    return _handled(config.MARKET_TAB)


def market_add(rows: list) -> None:
    if rows:
        _tab(config.MARKET_TAB, MARKET_HEADERS).append_rows(rows, value_input_option="RAW")


@_locked
def set_shipment_cell(row: int, value: str) -> None:
    """Вписывает номер отгрузки в столбец «Отгрузка / телефон» уже существующей строки."""
    orders_ws().update(values=[[value]], range_name=f"{_col_letter(layout()['phone'])}{row}", value_input_option="RAW")
    _invalidate()


def _status_group(status: str) -> int:
    """Порядок групп в таблице: 0 — отмена или возврат (в самом верху), 1 — доставлен, 2 — в работе (внизу)."""
    st = (status or "").strip().lower().replace("ё", "е")
    if "отмен" in st or "возврат" in st:
        return 0
    if st.startswith("доставлен"):
        return 1
    return 2


def _ship_sort_key(ship: str, delivery: str, today, status: str = ""):
    """Ключ сортировки: группа по статусу, затем дата отгрузки (для диапазона — первый день), затем дата доставки.
    Нет даты отгрузки — берём дату доставки; непонятное — в конец своей группы."""
    from datetime import date
    r = logic.parse_range(ship, today)
    d = logic.parse_range(delivery, today)
    first = r[0] if r else (d[0] if d else date.max)
    return (_status_group(status), first, d[1] if d else date.max)


@_locked
def sort_orders() -> int:
    """Упорядочивает таблицу заказов: сверху отмены и возвраты, потом доставленные, внизу в работе;
    внутри каждой группы — по дате отгрузки. Внутри одной даты порядок сохраняется.
    Пишет в таблицу только если порядок изменился. Возвращает число строк, если пересортировала, иначе 0."""
    ws = orders_ws()
    values = ws.get_all_values(fresh=True)
    if len(values) < 3:
        return 0
    lay = _set_layout(values[0])
    if "ship" not in lay:
        return 0
    width = max(max(lay.values()) + 1, max((len(v) for v in values[1:]), default=0))
    body = [list(v) + [""] * (width - len(v)) for v in values[1:]]
    filled = [v for v in body if any(x.strip() for x in v)]
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    st = lay.get("status")
    ordered = sorted(filled, key=lambda v: _ship_sort_key(v[lay["ship"]], v[lay["delivery"]] if "delivery" in lay else "", today,
                                                          v[st] if st is not None else ""))
    if ordered == filled:
        return 0
    qi = lay.get("qty")
    out = []
    for v in ordered:
        v = list(v)
        if qi is not None and v[qi].strip().isdigit():
            v[qi] = int(v[qi])  # «Количество» остаётся числом
        out.append(v)
    if ws.get_all_values(fresh=True) != values:
        log.info("Сортировка заказов отложена: таблицу только что поменяли, попробую в следующий раз")
        return 0
    last_col = _col_letter(width - 1)
    ws.update(range_name=f"A2:{last_col}{len(out) + 1}", values=out, value_input_option="RAW")
    if len(values) - 1 > len(out):
        ws.batch_clear([f"A{len(out) + 2}:{last_col}{len(values)}"])
    _colored.clear()
    _invalidate()
    safe_sync_colors()
    return len(out)


def safe_sort_orders() -> int:
    if _pg_on() and _nightly_sheets_on():
        return 0
    try:
        return sort_orders()
    except Exception:
        log.exception("Не смог упорядочить таблицу заказов по дате доставки")
        return 0


@_locked
def fill_cells(updates: list) -> None:
    """updates: [(номер строки, поле, текст)] — вписывает значения в ячейки (только вызывающий решает, что пусто)."""
    updates = [(r, f, t) for r, f, t in (updates or []) if (r or 0) > 1]
    if updates:
        lay = layout()
        orders_ws().batch_update([{"range": f"{_col_letter(lay[f])}{r}", "values": [[t]]} for r, f, t in updates],
                                 value_input_option="RAW")
        _invalidate()


@_locked
def set_order_dates(updates: list) -> None:
    """updates: [(номер строки, поле 'ship' или 'delivery', текст)] — меняет даты в таблице заказов (перенос доставки)."""
    if updates:
        lay = layout()
        orders_ws().batch_update([{"range": f"{_col_letter(lay[f])}{r}", "values": [[t]]} for r, f, t in updates],
                                 value_input_option="RAW")
        _invalidate()
        if not safe_sort_orders():
            safe_sync_colors()


# ------------------------------------------------------------------ Озон
def oz_seen() -> set:
    return _handled(config.OZON_TAB)


def oz_add(rows: list) -> None:
    if rows:
        _tab(config.OZON_TAB, MARKET_HEADERS).append_rows(rows, value_input_option="RAW")


# ------------------------------------------------------------ фоновое обновление
def _warm_once() -> None:
    """Одним запросом к Google перечитывает все листы, которые сейчас в работе, и заказы.
    При PG_NIGHTLY_SHEETS=1 Google Таблицы полностью отключены днём — НИКОГДА не перезаписываем кэш заказов из Google!"""
    if _pg_on() and _nightly_sheets_on():
        return
    now = time.time()
    items = [(k, ws) for k, ws in list(_tabs.items()) if isinstance(ws, _CachedSheet)
             and (now - ws._used < WARM_IDLE or (k == "orders" and now - _orders_bg["used"] < WARM_IDLE))]
    if not items:
        return
    gens = {k: ws._gen for k, ws in items}
    ogen = _orders_bg["gen"]
    titles = [ws._ws.title for _, ws in items]
    res = get_book().values_batch_get(["'" + t.replace("'", "''") + "'" for t in titles])
    for (k, ws), vr in zip(items, res.get("valueRanges", [])):
        vals = gspread.utils.fill_gaps(vr.get("values", [[]]) or [[]])
        if k == "orders":
            if not _pg_on() and ogen == _orders_bg["gen"] and gens[k] == ws._gen:
                _cache.update(t=time.time(), rows=_parse_orders(vals))
            continue
        ws.set_values(vals, gens[k])


def start_warmer() -> None:
    def loop():
        fails = 0
        while True:
            time.sleep(WARM_EVERY if fails < 3 else 60)
            try:
                _warm_once()
                fails = 0
            except Exception as e:
                fails += 1
                if fails in (1, 3):
                    log.warning("Google: фоновое обновление таблицы не вышло: %s", e)
    threading.Thread(target=loop, daemon=True).start()
    log.info("Таблица: фоновое обновление каждые %d сек", WARM_EVERY)
