"""Таблица стоимости доставок (отдельная закрытая Google Таблица). Каждое «Доставлен» курьера = строка в таблице.
Цена: город — 2550 за каждый адрес и +550 за каждую следующую кровать на тот же адрес;
СГТ/ПЭК/ВБ КГТ — 2800 за первую кровать типа за день и +600 за каждую следующую.
Итог дня считает сама таблица формулой."""
import logging

import config
import logic
import sheets

log = logging.getLogger("orders-bot")
TAB = "Доставки"
HEADERS = ["Дата отгрузки", "Тип", "Адрес", "Цена", "Итог дня", "Номер заказа", "Размер", "Дата доставки", "Расчёт", "Период"]
OLD_FIRST = "Дата доставки"  # старый формат: в первом столбце день нажатия «Доставлен», в «Дате отгрузки» — текст из заказа
_state = {"ws": None, "sep": ","}


def sheet_id() -> str:
    """Код таблицы: из настройки COST_SHEET_ID, иначе тот, что бот сам создал (хранится на листе «Настройки»)."""
    if config.COST_SHEET_ID:
        return config.COST_SHEET_ID
    try:
        return sheets.get_setting("cost_sheet_id")
    except Exception:
        log.exception("Не смог прочитать настройки")
        return ""


def enabled() -> bool:
    return bool(sheet_id())


def sheet_url() -> str:
    sid = sheet_id()
    return f"https://docs.google.com/spreadsheets/d/{sid}/edit" if sid else ""


def create(email: str) -> str:
    """Создаёт новую закрытую таблицу «Стоимость доставок» и открывает её одному человеку (редактор).
    Возвращает ссылку. Таблица принадлежит сервисному аккаунту бота, больше ни у кого доступа нет."""
    book = sheets.get_client().create("Стоимость доставок")
    book.share(email, perm_type="user", role="writer", notify=True)
    try:
        book.sheet1.update_title(TAB)
    except Exception:
        pass
    sheets.set_setting("cost_sheet_id", book.id)
    _state["ws"] = None
    _state.pop("fmt", None)
    return f"https://docs.google.com/spreadsheets/d/{book.id}/edit"


def bot_email() -> str:
    """Почта сервисного аккаунта бота — её нужно добавить редактором в таблицу."""
    try:
        return sheets.get_client().http_client.auth.service_account_email
    except Exception:
        try:
            return sheets.get_client().auth.service_account_email
        except Exception:
            return ""


def connect(link: str) -> str:
    """Подключает уже существующую таблицу (ссылка или код). Её создаёт человек сам и даёт боту доступ редактора."""
    import re
    m = re.search(r"/d/([A-Za-z0-9_-]+)", link) or re.fullmatch(r"\s*([A-Za-z0-9_-]{20,})\s*", link)
    if not m:
        raise ValueError("не нашёл код таблицы в ссылке")
    sid = m.group(1)
    book = sheets.get_client().open_by_key(sid)  # упадёт, если у бота нет доступа
    sheets.set_setting("cost_sheet_id", sid)
    _state["ws"] = None
    _state.pop("fmt", None)
    _ws()  # создаст лист «Доставки» с шапкой
    return f"https://docs.google.com/spreadsheets/d/{book.id}/edit"


def delivery_type(o: dict) -> tuple:
    """(тип для таблицы, базовая цена)."""
    ch = (o.get("channel") or "").upper().replace("ЯС", "ЯМ")
    if logic.is_city(o):
        return "Город", config.COST_CITY
    if "WB" in ch or "ВБ" in ch:
        return "ВБ КГТ", config.COST_RUSSIA
    if "ПЭК" in ch:
        return "ПЭК", config.COST_RUSSIA
    if "СГТ" in ch:
        return "ЯМ СГТ", config.COST_RUSSIA
    return (o.get("channel") or "Другое"), config.COST_RUSSIA


def _ws():
    if _state["ws"] is None:
        import gspread
        book = sheets.get_client().open_by_key(sheet_id())
        try:
            ws = book.worksheet(TAB)
        except gspread.WorksheetNotFound:
            ws = book.add_worksheet(title=TAB, rows=500, cols=len(HEADERS))
        first = ws.row_values(1)
        if first and first != HEADERS and first[:6] == HEADERS[:6]:
            ws.update(range_name="A1:J1", values=[HEADERS], value_input_option="RAW")  # старая таблица: добавляем колонки
        if not first:
            ws.append_row(HEADERS, value_input_option="RAW")
            try:
                ws.format("A1:J1", {"textFormat": {"bold": True}})
                ws.freeze(rows=1)
            except Exception:
                pass
        _state["ws"] = ws
    return _state["ws"]


def new_format() -> bool:
    """True, если в таблице уже новый формат: первый столбец — дата отгрузки, строки упорядочены по ней."""
    ws = _ws()
    if "fmt" not in _state:
        _state["fmt"] = (ws.row_values(1) or [""])[0].strip() == HEADERS[0]
    return _state["fmt"]


def _ship_day(o: dict, delivered):
    """Дата отгрузки заказа (для диапазона — его последний день); если не поняли — день доставки."""
    r = logic.parse_range(o.get("ship") or "", delivered)
    if not r:
        return delivered
    d = r[1]
    if (d - delivered).days > 60:  # «30.дек», а сейчас январь
        try:
            d = d.replace(year=d.year - 1)
        except ValueError:
            pass
    return d


def _pdate(text: str):
    from datetime import datetime, date
    try:
        return datetime.strptime((text or "").strip(), "%d.%m.%Y").date()
    except ValueError:
        return date.max


def resort() -> int:
    """Упорядочивает все строки по дате отгрузки (внутри даты — как были), заново пишет «Итог дня», цвета и недельные суммы.
    Возвращает число строк."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    ws = _ws()
    vals = [list(v) + [""] * (10 - len(v)) for v in ws.get_all_values()[1:]]
    vals = [v for v in vals if any(x.strip() for x in v[:8])]
    if not vals:
        return 0
    vals.sort(key=lambda v: _pdate(v[0]))  # сортировка устойчивая: порядок внутри даты сохраняется

    def num(x):
        try:
            return int(float(str(x).replace(" ", "").replace(",", ".")))
        except ValueError:
            return x

    prev_len = len(vals)
    n = len(vals)
    ws.update(range_name=f"A2:H{n + 1}", value_input_option="RAW",
              values=[[v[0], v[1], v[2], num(v[3]), "", v[5], v[6], v[7]] for v in vals])
    # Чистим возможный хвост ниже новых данных, только после успешной записи
    tail_end = max(prev_len + 1, n + 50)
    if tail_end > n + 1:
        ws.batch_clear([f"A{n + 2}:J{tail_end}"])
    _write_totals(ws, 2, n + 1)
    paint(ws, {i: v[1].strip() for i, v in enumerate(vals, start=2) if v[1].strip()})
    weekly(datetime.now(ZoneInfo(config.TIMEZONE)).date())
    return n


def migrate() -> str:
    """Переводит старую таблицу (первый столбец — день доставки) в новый формат: первый столбец — дата отгрузки,
    «Дата доставки» уходит в восьмой столбец, все строки упорядочиваются по отгрузке. Цены не меняются."""
    ws = _ws()
    first = ws.row_values(1)
    if first and first[0].strip() == HEADERS[0]:
        _state["fmt"] = True
        return f"Таблица уже в новом формате. Упорядочил строки по дате отгрузки: {resort()} шт."
    vals = [list(v) + [""] * (10 - len(v)) for v in ws.get_all_values()[1:]]
    out = []
    for i, v in enumerate(vals, start=2):
        if not any(x.strip() for x in v[:8]):
            continue
        delivered = _pdate(v[0])
        a, h = v[0], v[0]
        if delivered.year < 9999 and v[7].strip():
            r = logic.parse_range(v[7], delivered)
            if r:
                d = r[1]
                if (d - delivered).days > 60:
                    try:
                        d = d.replace(year=d.year - 1)
                    except ValueError:  # 29 февраля -> 28 февраля
                        d = d.replace(year=d.year - 1, day=28)
                a = d.strftime("%d.%m.%Y")
        out.append((i, a, h))
    ws.update(range_name="A1:J1", values=[HEADERS], value_input_option="RAW")
    ws.batch_update([{"range": f"A{i}", "values": [[a]]} for i, a, _ in out]
                    + [{"range": f"H{i}", "values": [[h]]} for i, _, h in out], value_input_option="RAW")
    _state["fmt"] = True
    return f"Перевёл {len(out)} строк в новый формат. Упорядочил по дате отгрузки: {resort()} шт."


def _formula(row: int, sep: str) -> str:
    return f'=IF(A{row}<>A{row + 1}{sep}SUMIF(A:A{sep}A{row}{sep}D:D){sep}"")'


def _write_totals(ws, first: int, last: int) -> None:
    for sep in (_state["sep"], ";" if _state["sep"] == "," else ","):
        ws.batch_update([{"range": f"E{r}", "values": [[_formula(r, sep)]]} for r in range(first, last + 1)],
                        value_input_option="USER_ENTERED")
        shown = str(ws.acell(f"E{last}").value or "")
        if not shown.startswith(("#", "Err", "Ошибка")):
            _state["sep"] = sep
            return
    log.warning("Не получилось записать формулу «Итог дня» в таблицу стоимости доставок")


def record(marked: list, day) -> int:
    """Записывает доставленные заказы (строки таблицы заказов) в таблицу стоимости. Возвращает число строк.
    Новый формат: дата строки — дата отгрузки заказа, таблица упорядочена по ней; день доставки — в столбце H."""
    if not enabled() or not marked:
        return 0
    ws = _ws()
    fmt_new = new_format()
    delivered = day.strftime("%d.%m.%Y")
    marked = [o for o in marked for _ in range(max(1, int(o.get("qty") or 1)))]  # заказ на 2 кровати = 2 строки расчёта
    counts: dict = {}  # (дата, тип, «ключ») -> сколько кроватей уже записано; для города ключ — адрес, для остальных — пусто

    def key(date: str, kind: str, address: str, order_no: str) -> tuple:
        if kind != "Город":
            return (date, kind, "")
        addr = " ".join((address or "").lower().split())
        return (date, kind, addr or f"№{order_no}")  # адреса нет — считаем отдельной доставкой

    for v in ws.get_all_values()[1:]:
        if len(v) >= 3 and v[0]:
            k = key(v[0], v[1], v[2], v[5] if len(v) > 5 else "")
            counts[k] = counts.get(k, 0) + 1
    rows = []
    for o in marked:
        kind, base = delivery_type(o)
        date = _ship_day(o, day).strftime("%d.%m.%Y") if fmt_new else delivered
        k = key(date, kind, o.get("address") or "", o.get("order_no", ""))
        extra = config.COST_CITY_EXTRA if kind == "Город" else config.COST_EXTRA
        price = base if counts.get(k, 0) == 0 else extra
        counts[k] = counts.get(k, 0) + 1
        size = " ".join(x for x in (o.get("size", ""), o.get("color", "")) if x)
        rows.append([date, kind, o.get("address") or "", price, "", o.get("order_no", ""), size,
                     delivered if fmt_new else o.get("ship", "")])
    resp = ws.append_rows(rows, value_input_option="RAW")
    if fmt_new:
        resort()  # новые строки встают на своё место по дате отгрузки
        return len(rows)
    rng = ((resp or {}).get("updates") or {}).get("updatedRange", "")  # «Доставки!A5:F7»
    try:
        first = int(rng.split("!")[-1].split(":")[0].lstrip("ABCDEFGHIJ"))
        _write_totals(ws, first, first + len(rows) - 1)
        paint(ws, {first + i: r[1] for i, r in enumerate(rows)})
    except ValueError:
        log.warning("Не понял, куда записались строки (%s), формулу итога не добавил", rng)
    return len(rows)


def record_returns(items: list, day) -> int:
    """items: [(описание кровати, количество)]. Каждая вернувшаяся кровать — строка «Возврат» по COST_RETURN."""
    if not enabled() or not items:
        return 0
    ws = _ws()
    date = day.strftime("%d.%m.%Y")
    rows = []
    for name, qty in items:
        rows += [[date, "Возврат", "", config.COST_RETURN, "", f"возврат: {name}", name, date if new_format() else ""]
                 for _ in range(qty)]
    resp = ws.append_rows(rows, value_input_option="RAW")
    if new_format():
        resort()
        return len(rows)
    rng = ((resp or {}).get("updates") or {}).get("updatedRange", "")
    try:
        first = int(rng.split("!")[-1].split(":")[0].lstrip("ABCDEFGHIJ"))
        _write_totals(ws, first, first + len(rows) - 1)
        paint(ws, {first + i: "Возврат" for i in range(len(rows))})
    except ValueError:
        pass
    return len(rows)


def _money(n: int) -> str:
    return f"{n:,}".replace(",", " ") + " ₽"


def summary(today) -> str:
    """Текст для курьера: сколько заработано сегодня, вчера, за неделю и за месяц."""
    from datetime import datetime, timedelta
    ws = _ws()
    per_day: dict = {}
    today_types: dict = {}
    for v in ws.get_all_values()[1:]:
        if len(v) < 4:
            continue
        try:
            d = datetime.strptime(v[0].strip(), "%d.%m.%Y").date()
            price = int(float(v[3].replace(" ", "").replace(",", ".")))
        except ValueError:
            continue
        per_day[d] = per_day.get(d, 0) + price
        if d == today:
            n, total = today_types.get(v[1], (0, 0))
            today_types[v[1]] = (n + 1, total + price)
    lines = ["💰 Расчёт доставок", "", f"Сегодня ({today:%d.%m}): {_money(per_day.get(today, 0))}"]
    for kind, (n, total) in sorted(today_types.items()):
        lines.append(f"• {kind}: {n} шт. — {_money(total)}")
    yest = today - timedelta(days=1)
    week = sum(v for d, v in per_day.items() if today - timedelta(days=6) <= d <= today)
    month = sum(v for d, v in per_day.items() if (d.year, d.month) == (today.year, today.month))
    lines += ["", f"Вчера: {_money(per_day.get(yest, 0))}", f"За 7 дней: {_money(week)}",
              f"За {today:%m.%Y}: {_money(month)}"]
    return "\n".join(lines)


def backfill(today) -> tuple:
    """Досчитывает стоимость по уже доставленным заказам из таблицы заказов (статус «Доставлен ДД.ММ ЧЧ:ММ»).
    Заказы, которые уже есть в таблице стоимости, пропускает. Возвращает (добавлено, пропущено, дней)."""
    import re
    from datetime import date
    ws = _ws()
    have = {v[5].strip() for v in ws.get_all_values()[1:] if len(v) > 5 and v[5].strip()}
    by_day: dict = {}
    skipped = 0
    for o in sheets.read_orders(force=True):
        m = re.match(r"доставлен\s+(\d{1,2})\.(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?", (o["status"] or "").lower())
        if not m:
            continue
        if o["order_no"] in have:
            skipped += 1
            continue
        d, mo = int(m.group(1)), int(m.group(2))
        try:
            day = date(today.year, mo, d)
        except ValueError:
            continue
        if day > today:  # декабрьская доставка, а сейчас январь
            try:
                day = date(today.year - 1, mo, d)
            except ValueError:
                continue
        t = (int(m.group(3) or 0), int(m.group(4) or 0))
        by_day.setdefault(day, []).append((t, o))
    added = 0
    for day in sorted(by_day):
        marked = [o for _, o in sorted(by_day[day], key=lambda x: (x[0], x[1]["row"]))]
        added += record(marked, day)
    return added, skipped, len(by_day)


# ------------------------------------------------------- цвета и недельный расчёт
TYPE_COLORS = {  # цвет строки по типу доставки
    "ПЭК": {"red": 0.80, "green": 0.89, "blue": 0.96},      # голубой
    "Город": {"red": 0.85, "green": 0.93, "blue": 0.82},    # зелёный
    "ЯМ СГТ": {"red": 0.98, "green": 0.80, "blue": 0.60},   # оранжевый
    "ВБ КГТ": {"red": 0.85, "green": 0.82, "blue": 0.93},   # сиреневый
    "Возврат": {"red": 0.96, "green": 0.78, "blue": 0.78},  # розово-красный
}
WHITE = {"red": 1.0, "green": 1.0, "blue": 1.0}


def paint(ws, kinds: dict) -> None:
    """kinds: {номер строки: тип}. Закрашивает столбцы A–H по типу доставки."""
    reqs = [{"repeatCell": {
        "range": {"sheetId": ws.id, "startRowIndex": row - 1, "endRowIndex": row,
                  "startColumnIndex": 0, "endColumnIndex": 8},
        "cell": {"userEnteredFormat": {"backgroundColor": TYPE_COLORS.get(kind, WHITE)}},
        "fields": "userEnteredFormat.backgroundColor"}} for row, kind in kinds.items()]
    for i in range(0, len(reqs), 200):
        ws.spreadsheet.batch_update({"requests": reqs[i:i + 200]})


def repaint() -> int:
    """Закрашивает все строки таблицы по типу (ПЭК — голубой, Город — зелёный, ЯМ СГТ — оранжевый и т.д.)."""
    ws = _ws()
    kinds = {i: v[1].strip() for i, v in enumerate(ws.get_all_values()[1:], start=2) if len(v) > 1 and v[1].strip()}
    paint(ws, kinds)
    return len(kinds)


def _week_start(d):
    from datetime import timedelta
    return d - timedelta(days=(d.weekday() - 3) % 7)  # неделя считается с четверга по среду включительно


def weekly(today) -> list:
    """Подбивает недели четверг–среда, которые уже закончились (включая сегодняшнюю среду). Сумма пишется
    в столбец «Расчёт» на последней строке недели, период — в «Период». Возвращает [(начало, конец, сумма, доставок)]."""
    from datetime import datetime, timedelta
    ws = _ws()
    weeks: dict = {}
    for i, v in enumerate(ws.get_all_values()[1:], start=2):
        try:
            d = datetime.strptime(v[0].strip(), "%d.%m.%Y").date()
            price = int(float(v[3].replace(" ", "").replace(",", ".")))
        except (ValueError, IndexError):
            continue
        w = weeks.setdefault(_week_start(d), {"rows": [], "sum": 0})
        w["rows"].append(i)
        w["sum"] += price
    res, data = [], []
    for start in sorted(weeks):
        end = start + timedelta(days=6)
        if end > today:
            continue  # неделя ещё идёт
        w = weeks[start]
        for r in w["rows"]:
            data.append({"range": f"I{r}:J{r}", "values": [["", ""]]})
        last = max(w["rows"])
        data.append({"range": f"I{last}:J{last}", "values": [[w["sum"], f"{start:%d.%m}–{end:%d.%m}"]]})
        res.append((start, end, w["sum"], len(w["rows"])))
    for i in range(0, len(data), 300):
        ws.batch_update(data[i:i + 300], value_input_option="RAW")
    return res


def weekly_text(res: list) -> str:
    if not res:
        return "Закончившихся недель с доставками пока нет."
    lines = ["💰 Расчёт по неделям (четверг–среда):"]
    for start, end, total, n in res[-6:]:
        lines.append(f"• {start:%d.%m}–{end:%d.%m}: {_money(total)} ({n} дост.)")
    return "\n".join(lines)
