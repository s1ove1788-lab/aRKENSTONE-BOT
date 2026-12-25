"""
Бот заказов для MAX.
Роли: менеджер (грузит PDF, видит таблицы), курьер (доставки на сегодня),
производство (план и остатки). Данные хранятся в Google Таблице.
"""
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import config
import logic
try:  # необязательные модули: если файла нет в репозитории, бот просто работает без этой функции
    import ai
except ImportError:
    ai = None
try:
    import costs
except ImportError:
    costs = None
import max_client as mx
import sheets
import ym
import ym_watch
import oz
from max_client import cb, link
from pdf_parser import parse_article, parse_pdf

if ai is None:
    class ai:  # заглушка: ИИ-помощник выключен
        reset = staticmethod(lambda uid: None)
    config.AI_KEY = ""
if costs is None:
    class costs:  # заглушка: таблица стоимости доставок выключена (нет файла costs.py)
        record = staticmethod(lambda marked, day: 0)
        record_returns = staticmethod(lambda items, day: 0)
        enabled = staticmethod(lambda: False)
        sheet_url = staticmethod(lambda: "")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("orders-bot")

users: dict = {}    # id -> {"name": ..., "role": "manager" | "courier" | "prod"}
groups: list = []   # id групповых чатов, куда слать уведомления
pending: dict = {}  # id -> ("stock", код): чего бот ждёт от человека текстом
screens: dict = {}  # id -> id сообщения-«экрана» с меню, которое бот правит на месте
RELOAD_EVERY = 300  # раз в 5 минут перечитываем список пользователей из таблицы


def now_date():
    return datetime.now(ZoneInfo(config.TIMEZONE)).date()


# -------------------------------------------------------------- контекст
class Ctx:
    """Куда и как отвечать человеку. Бот держит одно «экранное» сообщение и правит его на месте,
    чтобы чат не засорялся. fresh=True — прислать экран новым сообщением (внизу чата)."""

    def __init__(self, uid: int, callback_id=None):
        self.uid = uid
        self.cid = callback_id
        self.target = {"type": "user", "id": uid}
        self.fresh = False

    def show(self, text: str, rows=None, notification=None) -> None:
        old = screens.get(self.uid)
        if self.cid:
            if mx.answer(self.cid, text=text, rows=rows, notification=notification):
                return
        elif old and not self.fresh and config.CLEAN_CHAT and mx.edit(old, text, rows, self.target):
            return
        new = mx.send(self.target, text, rows)
        if new:
            screens[self.uid] = new
            if old and old != new and config.CLEAN_CHAT:
                mx.delete(old, self.target)  # старое меню убираем, чтобы не копились

    def toast(self, text: str) -> None:
        if self.cid:
            mx.answer(self.cid, notification=text)


# ----------------------------------------------------------------- экраны
CHANGE_ROLE = [cb("🔁 Сменить роль", "role:change")]
MENU_BTN = [cb("🏠 Меню", "menu")]


def allowed(uid: int, role: str) -> bool:
    """Роль доступна только тем, чей ID записан в настройках (MANAGER_IDS / COURIER_IDS / PROD_IDS)."""
    ids = {"manager": config.MANAGER_IDS, "courier": config.COURIER_IDS, "prod": config.PROD_IDS,
           "keeper": config.KEEPER_IDS}.get(role)
    return ids is not None and uid in ids


def known(uid) -> bool:
    """Есть ли человек хотя бы в одном списке доступа (менеджеры, курьеры, производство)."""
    return bool(uid) and (uid in config.MANAGER_IDS or uid in config.COURIER_IDS or uid in config.PROD_IDS
                          or uid in config.KEEPER_IDS)


def no_access_text(uid) -> str:
    return (f"⛔ Это закрытый бот компании. У вас нет доступа.\n"
            f"Ваш ID: {uid} — если вам нужен доступ, передайте его администратору.")


def deny(ctx: Ctx, key: str) -> None:
    ctx.show(f"Роль «{config.ROLE_LABELS.get(key, key)}» выдаёт администратор бота.\n"
             f"Ваш ID: {ctx.uid} — передайте его администратору.\n\nПока можно выбрать другую роль, "
             "если она вам доступна:", role_rows(ctx.uid), "Нет доступа")


def role_rows(uid=None) -> list:
    """Кнопки ролей; если известен человек — только те, что ему доступны."""
    rows = [(("manager", "👔 Менеджер")), ("courier", "🚚 Курьер"), ("prod", "🏭 Отдел производства"),
            ("keeper", "📦 Кладовщик")]
    return [[cb(label, f"role:{key}")] for key, label in rows if uid is None or allowed(uid, key)]


def shipped_done(today) -> int:
    """Сколько кроватей производство уже отметило отгруженными сегодня (хранится на листе «Настройки»)."""
    try:
        if sheets.get_setting("shipped_date") == str(today):
            return int(float(sheets.get_setting("shipped_n") or 0))
    except Exception:
        log.exception("Не смог прочитать отметку об отгрузке")
    return 0


# «Расчёт доставок» (суммы, ссылка на таблицу, недельный итог) — только тем, чей ID в PAY_IDS.
# Быть менеджером для этого недостаточно.
PAY_DENY = "Расчёт доставок закрыт. Команда доступна только тому, чей ID записан в PAY_IDS на хостинге."


def pay_ok(uid) -> bool:
    return bool(uid) and uid in config.PAY_IDS


def notify_pay(text: str) -> None:
    """Сообщение в MAX только тем, кто видит расчёт доставок."""
    for uid in config.PAY_IDS:
        try:
            mx.send({"type": "user", "id": uid}, text)
        except Exception:
            log.exception("Не смог отправить итог расчёта доставок")


def banner_text(uid) -> str:
    """«📦 Отгрузок на сегодня: N шт.» + пустая строка; пусто, если человеку не положено или таблица недоступна."""
    if not known(uid):
        return ""
    try:
        today = now_date()
        return logic.today_banner(sheets.read_orders(), today, shipped_done(today)) + "\n\n"
    except Exception:
        log.exception("Не смог посчитать отгрузки на сегодня")
        return ""


def role_choice(ctx: Ctx, intro: str = "", notification=None) -> None:
    text = banner_text(ctx.uid) + (intro + "\n\n" if intro else "") + "Кто вы? Выберите роль:"
    ctx.show(text, role_rows(ctx.uid), notification)


def home(ctx: Ctx, notification=None) -> None:
    user = users.get(ctx.uid)
    if user and not allowed(ctx.uid, user["role"]):
        users.pop(ctx.uid, None)  # доступ убрали из настроек — роль больше не действует
        return deny(ctx, user["role"])
    if not user:
        return role_choice(ctx, notification=notification)
    role = user["role"]
    if role == "manager":
        rows = []
        try:
            rows.append([link("📊 Таблица заказов", sheets.sheet_url("orders"))])
        except Exception:
            log.exception("Не смог получить ссылку на таблицу заказов")
        rows.append([cb("📦 Таблица остатков", "p:cur")])
        rows.append([cb("🔄 Сверка", "m:sync")])
        rows.append(CHANGE_ROLE)
        text = ("👔 Меню менеджера\n\nЧтобы добавить заказы, просто пришлите мне PDF-файл в этот чат.\n"
                "Таблицы открываются в Google Таблицах — там их можно редактировать.")
    elif role == "courier":
        rows = [[cb("🚚 Доставки", "c:home")]]
        if ctx.uid in config.PAY_IDS:  # расчёт видит только тот, чей ID в PAY_IDS
            rows.append([cb("💰 Расчёт доставок", "c:pay")])
        rows += [[cb("↩️ Возврат", "c:ret")], CHANGE_ROLE]
        text = "🚚 Меню курьера"
    elif role == "keeper":
        rows = [[cb(config.INV_TITLES["raw"], "p:inv:raw"), cb(config.INV_TITLES["tmc"], "p:inv:tmc")], CHANGE_ROLE]
        ctx.show("📦 Меню кладовщика\n\nСклад: сырьё и товарно-материальные ценности.", rows, notification)
        return
    else:
        rows = [[cb("📋 План производства", "p:plan")], [cb("🔩 Сваренные каркасы", "p:fr")],
                [cb("✅ Кровати отгружены", "p:shipped")],
                [cb("🎨 Покрашенные каркасы", "p:stock")], CHANGE_ROLE]
        text = "🏭 Меню производства"
    if config.AI_KEY and role in config.AI_ROLES:
        rows.insert(len(rows) - 1, [cb("💬 ИИ-помощник", "ai:start")])  # перед «Сменить роль»
    ctx.show(banner_text(ctx.uid) + text, rows, notification)


def daily_refresh() -> None:
    """Утром присылает всем свежее меню (с новым числом отгрузок на сегодня); старое меню убирается."""
    for uid, u in list(users.items()):
        if not allowed(uid, u["role"]) or uid in pending:
            continue
        try:
            ctx = Ctx(uid)
            ctx.fresh = True
            home(ctx)
        except Exception:
            log.exception("Не смог обновить утреннее меню")


# ----------------------------------------------------------------- ИИ-помощник
AI_STOP = [[cb("⬅️ Закончить разговор", "ai:end")]]


def ai_start(ctx: Ctx) -> None:
    ai.reset(ctx.uid)
    pending[ctx.uid] = ("ai", None)
    ctx.show("💬 ИИ-помощник\n\nПросто напишите вопрос обычным текстом, например:\n"
             "• что везём завтра по России?\n"
             "• сколько заказов 160 чёрных в работе?\n"
             "• каких остатков не хватает под заказы?\n\n"
             "Я только читаю таблицу и ничего не меняю.", AI_STOP)


def ai_end(ctx: Ctx) -> None:
    ai.reset(ctx.uid)
    pending.pop(ctx.uid, None)
    home(ctx)


def ai_answer(ctx: Ctx, question: str) -> None:
    ctx.show("⏳ Думаю…", AI_STOP)
    try:
        answer = ai.ask(ctx.uid, question, sheets.read_orders(force=True), sheets.latest_stock(), now_date())
    except RuntimeError as e:
        return ctx.show(f"⚠️ {e}", AI_STOP)
    except Exception:
        log.exception("Ошибка ИИ-помощника")
        return ctx.show("⚠️ Что-то пошло не так, попробуйте ещё раз.", AI_STOP)
    ctx.show(answer, AI_STOP)


def choose_role(ctx: Ctx, name: str, key: str) -> None:
    if key == "change":
        return role_choice(ctx)
    if key not in config.ROLE_LABELS:
        return
    if not allowed(ctx.uid, key):
        return deny(ctx, key)
    users[ctx.uid] = {"name": name, "role": key}
    pending.pop(ctx.uid, None)
    try:
        sheets.save_user(ctx.uid, name, key)
    except Exception:
        log.exception("Не смог записать пользователя в таблицу")
    home(ctx, notification=f"Роль: {config.ROLE_LABELS[key]}")


# ----------------------------------------------------------------- курьер
def _items(today):
    return logic.courier_items(sheets.read_orders(), today)


def courier_home(ctx: Ctx, today, notification=None) -> None:
    items = _items(today)
    orders = sheets.read_orders()
    ru = [it for it in items if not logic.is_city(it[0])]
    city = [it for it in items if logic.is_city(it[0])]
    rows = []
    if ru:
        rows.append([cb(f"По России: {len(ru)} шт.", "c:ru")])
    if city:
        rows.append([cb(f"Город: {len(city)} шт.", "c:city")])
    for n, label in ((1, "Завтра"), (2, "Послезавтра")):
        cnt = len(logic.day_items(orders, today + timedelta(days=n), today))
        rows.append([cb(f"📅 {label}" + (f": {cnt} шт." if cnt else ""), f"c:d:{n}")])
    rows += [[cb("🔄 Обновить", "c:home")], MENU_BTN]
    if not items:
        return ctx.show(f"На сегодня ({today:%d.%m}) доставок нет 🎉", rows, notification)
    ctx.show(f"🚚 Доставки на {today:%d.%m}", rows, notification)


def courier_pay(ctx: Ctx, today) -> None:
    pending.pop(ctx.uid, None)
    if ctx.uid not in config.PAY_IDS:
        return courier_home(ctx, today, "Расчёт доступен только владельцу")
    rows = []
    url = costs.sheet_url()
    if url:
        rows.append([link("📊 Открыть таблицу", url)])
    rows.append([cb("⬅️ Назад", "c:home")])
    if not costs.enabled():
        return ctx.show("💰 Расчёт доставок пока не настроен. Попросите менеджера создать таблицу.", rows)
    try:
        text = costs.summary(today)
    except Exception:
        log.exception("Не смог собрать расчёт доставок")
        text = "⚠️ Не получилось открыть расчёт, попробуйте ещё раз."
    ctx.show(text, rows)


RETURN_TYPES = {"ya": "Яндекс", "oz": "Озон", "wb": "Вайлдберриз"}


def courier_return_start(ctx: Ctx) -> None:
    pending.pop(ctx.uid, None)
    rows = [[cb(label, f"c:rt:{key}")] for key, label in RETURN_TYPES.items()]
    rows.append([cb("⬅️ Отмена", "c:home")])
    ctx.show("↩️ Возврат\n\nС какой площадки возврат?", rows)


def courier_return_type(ctx: Ctx, key: str) -> None:
    label = RETURN_TYPES.get(key)
    if not label:
        return courier_return_start(ctx)
    pending[ctx.uid] = ("return", label)
    ctx.show(f"↩️ Возврат · {label}\n\nНапишите, какую кровать забрали, например:\n"
             "• 160/30 ч — одна чёрная\n• 140/35 б 2 — две белых с ножками 35\n"
             "Несколько позиций — каждая с новой строки.\n\n"
             "Кровать сразу добавится в остатки склада.",
             [[cb("⬅️ Назад", "c:ret")]])


def return_apply(text: str, kind: str, who: str) -> tuple:
    """Возврат: «160/30 ч 2» по строкам. Возвращает (ок?, строки отчёта)."""
    today = now_date()
    items = logic.parse_shipments(text)
    lines, rows, for_costs = [], [], []
    for it in items:
        if "error" in it:
            lines.append(f"⚠️ «{it['line']}»: {it['error']}")
            continue
        title = logic.code_name(it["code"], it.get("legs") or "")
        lines.append(f"✅ {title} ×{it['qty']} — {kind}")
        rows += [(kind, title)] * it["qty"]
        for_costs.append((title, it["qty"]))
    if not rows:
        return False, lines or ["Не понял сообщение."]
    try:
        sheets.add_returns(rows, today)  # сразу со статусом «Принят на склад»
    except Exception:
        log.exception("Не смог записать возврат в таблицу возвратов")
        return False, ["⚠️ Не получилось записать возврат в таблицу, попробуйте ещё раз."]
    try:
        stock = sheets.latest_stock(fresh=True)
        for it in items:
            if "error" in it:
                continue
            new = (stock[it["code"]][0] if it["code"] in stock else 0) + it["qty"]
            sheets.add_stock(it["code"], new, who)
            stock[it["code"]] = (new, "")
        lines.append("📦 Добавлено в остатки склада")
    except Exception:
        log.exception("Не смог добавить возврат в остатки")
        lines.append("⚠️ В остатки добавить не удалось, сообщите менеджеру.")
    try:
        n = costs.record_returns(for_costs, today)
        if n:
            lines.append(f"💰 В расчёт добавлено возвратов: {n}")
    except Exception:
        log.exception("Не смог записать возврат в таблицу расчёта")
        lines.append("⚠️ В таблицу расчёта возврат записать не удалось, сообщите менеджеру.")
    return True, lines


def save_return(ctx: Ctx, name: str, text: str, kind: str = "") -> None:
    ok, lines = return_apply(text, kind, name)
    if not ok:
        return ctx.show("\n".join(lines) + "\n\nПример: 160/30 ч", [[cb("⬅️ Назад", "c:ret")]])
    pending.pop(ctx.uid, None)
    ctx.show("\n".join(lines), [[cb("↩️ Ещё возврат", "c:ret")], [cb("⬅️ В меню", "c:home")]])


def courier_day(ctx: Ctx, today, n: int) -> None:
    day = today + timedelta(days=n)
    label = "Завтра" if n == 1 else "Послезавтра"
    text = logic.day_preview(logic.day_items(sheets.read_orders(), day, today), day, label)
    other = (2, "Послезавтра") if n == 1 else (1, "Завтра")
    ctx.show(text, [[cb(f"📅 {other[1]}", f"c:d:{other[0]}")], [cb("⬅️ Назад", "c:home")]])


def courier_ru(ctx: Ctx, today, notification=None) -> None:
    groups_ = logic.russia_groups(_items(today))
    if not groups_:
        return courier_home(ctx, today, notification)
    rows = []
    for g in groups_[:28]:
        no = f" №{g['shipment']}" if g["shipment"] else ""
        rows.append([cb(f"{'⏰ ' if g['late'] else ''}{g['channel']}{no} · {sum(logic.qty(o) for o in g['orders'])} шт.",
                        f"c:g:{g['key']}")])
    rows.append([cb("⬅️ Назад", "c:home")])
    text = "🚚 По России — выберите отгрузку:"
    if any(g["late"] for g in groups_):
        text += "\n⏰ — не доставлено в прошлые дни"
    ctx.show(text, rows, notification)


def courier_city(ctx: Ctx, today, notification=None) -> None:
    items = logic.city_items(_items(today))
    if not items:
        return courier_home(ctx, today, notification)
    rows = [[cb(f"{'⏰ ' if late else ''}{logic.short(o['address'])}", f"c:o:{o['order_no']}")]
            for o, late in items[:28]]
    rows.append([cb("⬅️ Назад", "c:home")])
    text = "🏙 Город — выберите адрес:"
    if any(late for _, late in items):
        text += "\n⏰ — не доставлено в прошлые дни"
    ctx.show(text, rows, notification)


FAIL_REASONS = {
    "noans": "📞 Клиент не отвечает",
    "resch": "🔄 Перенос даты (согласовано)",
    "size": "🚪 Не проходит по габаритам",
    "refus": "❌ Отказ клиента",
    "other": "✏️ Другое",
}


def _fail_reason_rows(kind: str, ident: str) -> list:
    return [[cb(label, f"c:fr:{code}:{kind}:{ident}")] for code, label in FAIL_REASONS.items()] + [
        [cb("⬅️ Назад", f"c:{kind}:{ident}")]
    ]


def _notify_fail(orders: list, reason_text: str, comment: str, courier_name: str) -> None:
    lines = ["⚠️ Заказ не доставлен", f"👷 Курьер: {courier_name}", f"❌ Причина: {reason_text}"]
    if comment:
        lines.append(f"💬 Комментарий: {comment}")
    if orders:
        lines.append("")
        lines.extend(format_order(o) for o in orders)
    lines.append("\nЗаказ оставлен в списке — нужен звонок/решение менеджера.")
    broadcast_managers("\n".join(lines))


def save_fail_note(ctx: Ctx, name: str, raw: str, kind: str, ident: str, orders: list) -> None:
    comment = (raw or "").strip()
    if not comment:
        return ctx.show("💬 Напишите комментарий текстом", [[cb("⬅️ Отмена", f"c:{kind}:{ident}")]])
    pending.pop(ctx.uid, None)
    courier_name = name or (users.get(ctx.uid) or {}).get("name") or "курьер"
    _notify_fail(orders, FAIL_REASONS["other"], comment, courier_name)
    back = courier_ru if kind == "g" else courier_city
    return back(ctx, now_date(), "📨 Комментарий отправлен менеджеру")


def _decision_rows(kind: str, ident: str, back: str) -> list:
    return [[cb("✅ Доставлен сегодня", f"c:done:{kind}:{ident}")],
            [cb("❌ Не доставлен", f"c:fail:{kind}:{ident}")],
            [cb("📅 Перенос", f"c:mv:{kind}:{ident}")],
            [cb("⬅️ К списку", back)]]


def courier(ctx: Ctx, payload: str) -> None:
    today = now_date()
    parts = payload.split(":", 3)
    action = parts[1] if len(parts) > 1 else ""
    if action != "ret":
        pending.pop(ctx.uid, None)  # вышли из режима ввода возврата
    if action == "home":
        return courier_home(ctx, today)
    if action == "pay":
        return courier_pay(ctx, today)
    if action == "ret":
        return courier_return_start(ctx)
    if action == "rt" and len(parts) >= 3:
        return courier_return_type(ctx, parts[2])
    if action == "d" and len(parts) >= 3 and parts[2] in ("1", "2"):
        return courier_day(ctx, today, int(parts[2]))
    if action == "ru":
        return courier_ru(ctx, today)
    if action == "city":
        return courier_city(ctx, today)

    fr_code = ""
    if action in ("g", "o") and len(parts) >= 3:
        kind, ident = action, payload.split(":", 2)[2]
    elif action == "fr":
        fp = payload.split(":", 4)
        if len(fp) != 5 or fp[2] not in FAIL_REASONS or fp[3] not in ("g", "o"):
            return home(ctx)
        fr_code, kind, ident = fp[2], fp[3], fp[4]
    elif action in ("done", "fail", "mv") and len(parts) == 4:
        kind, ident = parts[2], parts[3]
    else:
        return home(ctx)

    items = _items(today)
    if kind == "g":
        found = next((g for g in logic.russia_groups(items) if g["key"] == ident), None)
        orders = found["orders"] if found else []
        back = courier_ru
    else:
        o = next((o for o, _ in items if o["order_no"] == ident and logic.is_city(o)), None)
        orders = [o] if o else []
        found = o
        back = courier_city
    if not found:
        return back(ctx, today, "Уже обработано")

    if action in ("g", "o"):
        text = logic.russia_card(found) if kind == "g" else logic.city_card(found)
        return ctx.show(text, _decision_rows(kind, ident, "c:ru" if kind == "g" else "c:city"))
    if action == "mv":
        pending[ctx.uid] = ("move", kind, ident)
        return ctx.show("📅 Перенос доставки\n\nНапишите дату, на которую переносим, например:\n1.11\n\n"
                        "Заказ сразу перейдёт на этот день.", [[cb("⬅️ Отмена", f"c:{kind}:{ident}")]])
    if action == "done":
        deliver_orders(orders, (users.get(ctx.uid) or {}).get("name") or "курьер", today)
        return back(ctx, today, "✅ Записано: доставлено")
    if action == "fail":
        return ctx.show("❌ Почему заказ не доставлен?\nВыберите причину — менеджер сразу получит уведомление:",
                        _fail_reason_rows(kind, ident))
    if action == "fr":
        courier_name = (users.get(ctx.uid) or {}).get("name") or "курьер"
        if fr_code == "other":
            pending[ctx.uid] = ("fail_note", kind, ident, orders)
            return ctx.show("✏️ Напишите причину/комментарий одним сообщением:",
                            [[cb("⬅️ Отмена", f"c:{kind}:{ident}")]])
        reason_text = FAIL_REASONS[fr_code]
        _notify_fail(orders, reason_text, "", courier_name)
        return back(ctx, today, f"📨 Отправлено менеджеру: {reason_text}")
    return back(ctx, today, "Оставлено в списке")


def move_orders(orders: list, day) -> str:
    """Переносит заказы на другой день (мгновенно в PostgreSQL через update_order; резерв — таблица)."""
    new = f"{day.day:02d}.{ym_watch.MONTHS[day.month - 1]}"
    wanted = {o["order_no"] for o in orders}
    with sheets.write_lock:
        updates = []
        for o in sheets.read_orders():
            st = (o.get("status") or "").strip().lower()
            if o["order_no"] not in wanted or (st and not st.startswith("доставляется")):
                continue
            key = logic.key_text(o)
            cols = {c for c, v in (("ship", o["ship"]), ("delivery", o["delivery"])) if v and v == key}
            if not cols:
                cols = {"delivery" if logic.is_city(o) else "ship"}
            if sheets._pg_on():
                sheets.update_order(o["order_no"], {c: new for c in cols})
            else:
                for c in cols:
                    updates.append((o["row"], c, new))
        if updates:
            sheets.set_order_dates(updates)
    return new


def deliver_orders(orders: list, who: str, today) -> list:
    """«Доставлен»: статус в таблице, запись в «Отгрузки» со списанием остатков, строка в расчёте доставок."""
    marked = sheets.mark_delivered([o["order_no"] for o in orders])
    try:
        record_shipments(marked, who, today)
    except Exception:
        log.exception("Не смог записать отгрузку в таблицу отгрузок")
    try:
        costs.record(marked, today)
    except Exception:
        log.exception("Не смог записать стоимость доставки")
    try:
        notify_delivered(marked, who)
    except Exception:
        log.exception("Не смог уведомить менеджеров о доставке")
    return marked


def notify_delivered(marked: list, who: str) -> None:
    """Курьер нажал «Доставлен» — менеджерам: «Доставлен заказ № …, курьер Валерий» (в MAX и пушем в приложение)."""
    if not marked:
        return
    name = (who or "курьер").replace(" (приложение)", "").strip() or "курьер"
    lines = []
    for o in marked[:8]:
        where = logic.short(o["address"], 45) if logic.is_city(o) else (f"отгрузка {o['phone']}" if o["phone"] else "")
        lines.append("• " + " · ".join(x for x in (f"№ {o['order_no']}", logic.item_line(o), where) if x))
    if len(marked) > 8:
        lines.append(f"…и ещё {len(marked) - 8}")
    head = (f"✅ Доставлен заказ № {marked[0]['order_no']}" if len(marked) == 1 else f"✅ Доставлено заказов: {len(marked)}")
    notify_managers(f"{head}, курьер {name}\n" + "\n".join(lines))
    try:
        import webapp
        webapp.push_delivery(head, f"Курьер {name}\n" + "\n".join(lines))
    except Exception:
        log.exception("Не смог отправить пуш о доставке")


_odd_told: set = set()


def odd_status_check() -> None:
    """Менеджер вписал в «Статус» свой текст («ждём клиента», «перезвонить») — бот считает такой заказ закрытым,
    и он молча пропадает у курьера и из плана. Сообщаем менеджерам один раз про каждую такую строку.
    Смотрим только заказы с датой от вчера и позже: старые строки с давними пометками не трогаем."""
    today = now_date()
    fresh = []
    for o in sheets.read_orders():
        if not logic.odd_status(o):
            continue
        r = logic.key_range(o, today)
        if r is not None and r[1] < today - timedelta(days=1):
            continue
        mark = (o["order_no"], o["status"])
        if mark not in _odd_told:
            _odd_told.add(mark)
            fresh.append(o)
    if fresh:
        lines = [f"• № {o['order_no']} · {logic.item_line(o)} — «{logic.short(o['status'], 30)}»" for o in fresh[:15]]
        if len(fresh) > 15:
            lines.append(f"…и ещё {len(fresh) - 15}")
        notify_managers("⚠️ В столбце «Статус» непонятная запись — такие заказы я считаю закрытыми, "
                        "у курьера и в плане их нет:\n" + "\n".join(lines) +
                        "\n\nЕсли заказ ещё в работе, выберите в списке «Доставляется», а пометку напишите в адресе.")


def notify_managers(text: str, skip_uid=None) -> None:
    """Сообщение в MAX всем менеджерам (кроме skip_uid)."""
    for uid, u in list(users.items()):
        if u["role"] == "manager" and uid != skip_uid and allowed(uid, "manager"):
            mx.send({"type": "user", "id": uid}, text)


def save_move(ctx: Ctx, name: str, text: str, kind: str, ident: str) -> None:
    """Курьер вписал дату переноса: меняем дату в таблице заказов и сообщаем менеджерам."""
    today = now_date()
    items = _items(today)
    if kind == "g":
        found = next((g for g in logic.russia_groups(items) if g["key"] == ident), None)
        orders = found["orders"] if found else []
        back = courier_ru
    else:
        o = next((o for o, _ in items if o["order_no"] == ident and logic.is_city(o)), None)
        orders = [o] if o else []
        back = courier_city
    if not orders:
        pending.pop(ctx.uid, None)
        return back(ctx, today, "Уже обработано")
    r = logic.parse_range(text, today)
    cancel = [[cb("⬅️ Отмена", f"c:{kind}:{ident}")]]
    if not r:
        return ctx.show("Не понял дату. Напишите, например: 1.11 или 3 ноября", cancel)
    day = r[0]
    if day <= today:
        return ctx.show(f"Дата {day:%d.%m} уже прошла или сегодняшняя. Напишите будущую дату, например: "
                        f"{(today + timedelta(days=1)):%d.%m}", cancel)
    new = move_orders(orders, day)
    pending.pop(ctx.uid, None)
    place = (orders[0].get("address") or "").strip()
    note = f"📅 Курьер {name} перенёс доставку на {new}: " + ", ".join(f"№ {o['order_no']}" for o in orders[:5])
    if place:
        note += f"\n{logic.short(place, 70)}"
    notify_managers(note, ctx.uid)
    return back(ctx, today, f"📅 Перенесено на {new}")


# ------------------------------------------------------------ производство
def mark_shipped(who: str, skip_uid=None) -> str:
    """«Кровати отгружены» (упаковочная): всё, что уходит сегодня, попадает в «Таблицу отгрузки», эти кровати списываются
    со склада в упаковке, счётчик «отгрузок на сегодня» обнуляется. Повторное нажатие дописывает только новое."""
    today = now_date()
    orders = sheets.read_orders(force=True)
    total = logic.today_total(orders, today)
    done = shipped_done(today)
    if total - done <= 0:
        return f"Сегодня уже отмечено: отгружено {done} шт. Новых отгрузок на сегодня нет."
    new = logic.minus_logged(logic.ship_lines(orders, today), sheets.packship_rows(today))
    sheets.packship_add(new, who, today)  # сначала таблица: не записалась — ничего не отмечаем, можно нажать ещё раз
    sheets.set_setting("shipped_date", str(today))
    sheets.set_setting("shipped_n", str(total))
    lack = []
    try:  # кровати уехали — убираем со склада в упаковке (ниже нуля не уходит)
        need: dict = {}
        for l in new:
            need[l["key"]] = need.get(l["key"], 0) + l["qty"]
        for key, before, after in sheets.pack_add([(k, -n) for k, n in need.items()]):
            if before < need[key]:
                lack.append(f"{logic.pack_name(key)} (нужно {need[key]}, в упаковке было {before})")
    except Exception:
        log.exception("Не смог списать отгруженные кровати со склада в упаковке")
    notify_managers(f"✅ Кроватей сегодня отгружено {total} шт." + (f" (отметил(а): {who})" if who else ""), skip_uid)
    text = f"✅ Кроватей сегодня отгружено {total} шт.\nЗаписано в таблицу отгрузки, отгрузки на сегодня обнулены."
    if lack:
        text += "\n⚠️ В упаковке было меньше, чем отгрузили: " + ", ".join(lack)
    return text


def production_shipped(ctx: Ctx) -> None:
    ctx.show(mark_shipped((users.get(ctx.uid) or {}).get("name") or "", ctx.uid), [MENU_BTN])


def production(ctx: Ctx, payload: str) -> None:
    parts = payload.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    if action in ("plan", "stock", "cur", "shipped", "fr", "inv"):
        pending.pop(ctx.uid, None)

    if action == "shipped":
        return production_shipped(ctx)

    if action == "fr":
        return frames_view(ctx)

    kind = parts[2] if len(parts) > 2 else ""
    if action in ("inv", "ia", "ie", "in") and kind in config.INV_TABS:
        if action == "inv":
            return inv_view(ctx, kind)
        pending[ctx.uid] = ("inv", kind, action)
        title = config.INV_TITLES[kind]
        texts = {"ia": f"{title}: приход\n\nНапишите, что пришло и сколько, например:\nтруба 50\n\nНесколько позиций — с новой строки.",
                 "ie": f"{title}: расход\n\nНапишите, что ушло и сколько, например:\nкраска 2\n\nНесколько позиций — с новой строки.",
                 "in": f"{title}: новая позиция\n\nНапишите название, единицу и (по желанию) минимум через запятую, например:\n"
                       "Труба 40×20, м, 50\n\nОстаток сначала будет 0 — потом внесите приход."}
        return ctx.show(texts[action], [[cb("⬅️ Назад", f"p:inv:{kind}")]])

    if action == "fradd":
        pending[ctx.uid] = ("frames",)
        return ctx.show("🔩 Добавить каркасы\n\nНапишите, какие каркасы сварены: ширина и сколько штук, например:\n"
                        "120 8\n\nНесколько размеров — каждый с новой строки:\n120 8\n160 4\n\n"
                        "Если ошиблись, минус уберёт лишнее: 120 -2",
                        [[cb("⬅️ Назад", "p:fr")]])

    if action == "plan":
        text = logic.production_plan(sheets.read_orders(), now_date())
        return ctx.show(text, [[cb("🎨 Покрашенные каркасы", "p:stock")], MENU_BTN])

    if action == "stock":
        codes = config.STOCK_CODES
        rows = [[cb(c, f"p:s:{c}") for c in codes[i:i + 2]] for i in range(0, len(codes), 2)]
        rows += [[cb("📊 Сколько сейчас", "p:cur")], MENU_BTN]
        return ctx.show("🎨 Покрашенные каркасы\nВыберите размер (число — ширина; 04 — чёрная, 06 — белая):", rows)

    if action == "s" and len(parts) == 3 and parts[2] in config.STOCK_CODES:
        pending[ctx.uid] = ("stock", parts[2])
        return ctx.show(f"Покрашенные {parts[2]}: напишите, сколько штук ДОБАВИТЬ к текущему (например, 2). Лишнее уберёт минус: -1.",
                        [[cb("↩️ Отмена", "p:stock")]])

    if action == "cur":
        stock = sheets.latest_stock()
        lines = ["📊 Покрашенные каркасы — сейчас", ""]
        for code in config.STOCK_CODES:
            if code in stock:
                qty, when = stock[code]
                lines.append(f"{code} — {qty} шт." + (f" ({when.split(' ')[0]})" if when else ""))
            else:
                lines.append(f"{code} — нет данных")
        return ctx.show("\n".join(lines), [[cb("✏️ Внести каркасы", "p:stock")], MENU_BTN])

    home(ctx)


def inv_view(ctx: Ctx, kind: str, note: str = "") -> None:
    items = sheets.inv_get(kind)
    title = config.INV_TITLES[kind]
    lines = ([note, ""] if note else []) + [title, ""]
    for i in items:
        low = i["min"] and i["qty"] < i["min"]
        lines.append(f"{'⚠️ ' if low else ''}{i['name']} — {logic.fmt_qty(i['qty'])} {i['unit']}".rstrip())
    if not items:
        lines.append("Пока пусто. Добавьте позицию кнопкой «🆕 Новая позиция» или впишите её в таблицу.")
    elif any(i["min"] and i["qty"] < i["min"] for i in items):
        lines += ["", "⚠️ — ниже минимума"]
    ctx.show("\n".join(lines), [[cb("➕ Приход", f"p:ia:{kind}"), cb("➖ Расход", f"p:ie:{kind}")],
                                [cb("🆕 Новая позиция", f"p:in:{kind}")], MENU_BTN])


def inv_create(kind: str, name: str, unit: str = "", minimum: float = 0.0) -> str:
    """Новая позиция склада. Возвращает текст ошибки или пустую строку."""
    name = " ".join((name or "").split())
    if not name:
        return "Напишите название"
    if any(i["name"].lower() == name.lower() for i in sheets.inv_get(kind)):
        return f"«{name}» уже есть в списке."
    sheets.inv_new(kind, name, (unit or "").strip(), minimum or 0.0)
    return ""


def inv_apply(kind: str, parsed: list, sign: int, skip_uid=None) -> tuple:
    """Приход (sign=1) или расход (sign=-1) по [(позиция, число)]. Возвращает (строки «записано», предупреждения)."""
    done, low = [], []
    now = {i["row"]: i["qty"] for i in sheets.inv_get(kind, fresh=True)}  # свежие числа: вдруг поправили руками
    for item, n in parsed:
        new = max(0.0, now.get(item["row"], item["qty"]) + sign * n)
        sheets.inv_set(kind, item["row"], new)
        item["qty"] = new
        done.append(f"{item['name']}: {'+' if sign > 0 else '−'}{logic.fmt_qty(n)} → {logic.fmt_qty(new)} {item['unit']}".rstrip())
        if sign < 0 and item["min"] and new < item["min"]:
            low.append(f"⚠️ {config.INV_TITLES[kind]}: {item['name']} — осталось {logic.fmt_qty(new)} {item['unit']}, "
                       f"минимум {logic.fmt_qty(item['min'])}")
    for text_low in low:
        notify_managers(text_low, skip_uid)
    return done, low


def save_inv(ctx: Ctx, name: str, text: str, kind: str, action: str) -> None:
    back = [[cb("⬅️ Назад", f"p:inv:{kind}")]]
    if action == "in":  # «Название, ед., минимум»
        bits = [b.strip() for b in text.split(",")]
        mn = 0.0
        if len(bits) > 2:
            try:
                mn = float(bits[2].replace(",", ".")) if bits[2] else 0.0
            except ValueError:
                return ctx.show("⚠️ Минимум должен быть числом, например: Труба 40×20, м, 50", back)
        err = inv_create(kind, bits[0], bits[1] if len(bits) > 1 else "", mn)
        if err:
            return ctx.show("⚠️ " + err + ", например: Труба 40×20, м, 50", back)
        pending.pop(ctx.uid, None)
        return inv_view(ctx, kind, f"✅ Добавлена позиция: {bits[0]}")
    items = sheets.inv_get(kind)
    parsed = logic.parse_inv(text, items)
    if parsed and isinstance(parsed[0], dict):
        return ctx.show("⚠️ " + parsed[0]["error"], back)
    done, low = inv_apply(kind, parsed, 1 if action == "ia" else -1, ctx.uid)
    pending.pop(ctx.uid, None)
    inv_view(ctx, kind, "✅ Записано:\n" + "\n".join(done) + ("\n\n" + "\n".join(low) if low else ""))


def frames_view(ctx: Ctx, note: str = "") -> None:
    fr = sheets.frames_get()
    lines = ([note, ""] if note else []) + ["🔩 Сваренные каркасы", ""]
    lines += [f"{w} - {n} шт." for w, n in sorted(fr.items())]
    lines += ["", f"Всего: {sum(fr.values())} шт."]
    ctx.show("\n".join(lines), [[cb("➕ Добавить каркас", "p:fradd")], MENU_BTN])


def frames_apply(items: list, who: str) -> list:
    """[(ширина, изменение)] -> строки «120: +8 → теперь 10 шт.».
    Сваренные каркасы списывают заготовки по составу кровати (logic.BLANKS_BOM), «убрать» — возвращает их."""
    done = []
    for w, d in items:
        new = sheets.frames_add(w, d, who)
        done.append(f"{w}: {'+' if d > 0 else ''}{d} → теперь {new} шт.")
        try:
            res = sheets.blanks_add([(w, name, -k * d) for name, k in logic.BLANKS_BOM.items()])
            short = [f"{name} (нужно {-k * d}, было {before})" for (_, name, before, _), k
                     in zip(res, logic.BLANKS_BOM.values()) if d > 0 and before < k * d]
            done.append(("🪚 Заготовки списаны" if d > 0 else "🪚 Заготовки возвращены") + f" на {abs(d)} каркас(а)")
            if short:
                done.append("⚠️ Не хватало заготовок: " + ", ".join(short))
            sheets.blanks_refresh()
        except Exception:
            log.exception("Не смог списать заготовки (есть ли лист «%s»?)", config.BLANKS_TAB)
    return done


def save_frames(ctx: Ctx, name: str, text: str) -> None:
    items = logic.parse_frames(text, sheets.frame_widths())
    if items and isinstance(items[0], dict):
        return ctx.show("⚠️ " + items[0]["error"], [[cb("⬅️ Назад", "p:fr")]])
    done = frames_apply(items, name)
    pending.pop(ctx.uid, None)
    frames_view(ctx, "✅ Записано:\n" + "\n".join(done))


def stock_change(code: str, delta: int, who: str) -> str:
    """Покрашенные каркасы: прибавить delta (минус — убрать). Прибавка списывает столько же сваренных каркасов."""
    before = (sheets.latest_stock(fresh=True).get(code) or (0, ""))[0]
    after = max(0, before + delta)
    sheets.add_stock(code, after, who)
    extra = ""
    if after > before:  # на склад прибавились готовые кровати: этот размер (любого цвета) списываем со сваренных каркасов
        try:
            width = int(code.split(".")[0])
            left = sheets.frames_add(width, -(after - before), who + " (в остатки)")
            extra = f"\n🔩 Каркасов {width} списано: {after - before}, осталось {left} шт."
        except Exception:
            log.exception("Не смог списать каркасы")
    sign = "+" if delta > 0 else ""
    return f"✅ {code}: {sign}{delta} → теперь покрашено {after} шт." + extra


def save_stock_from_text(ctx: Ctx, name: str, text: str) -> None:
    """Число прибавляется к текущему остатку (минус — убрать, например -1 при ошибке)."""
    m = re.fullmatch(r"\s*([+-]?)\s*(\d{1,4})\s*(шт\.?)?\s*", text, re.I)
    if not m:
        return ctx.show("Нужно просто число, например 2 (добавить) или -1 (убрать). Или нажмите «Отмена».",
                        [[cb("↩️ Отмена", "p:stock")]])
    code = pending.pop(ctx.uid)[1]
    delta = int(m.group(2)) * (-1 if m.group(1) == "-" else 1)
    ctx.show(stock_change(code, delta, name),
             [[cb("✏️ Внести ещё", "p:stock")], [cb("📊 Сколько сейчас", "p:cur")], MENU_BTN])


def record_shipments(marked: list, who: str, today) -> None:
    """Курьер отметил «доставлен» -> каждая кровать попадает в таблицу «Отгрузки», остаток списывается (если он внесён)."""
    if not marked:
        return
    stock = sheets.latest_stock(fresh=True)
    for o in marked:
        code = logic.order_code(o)
        if not code:
            log.warning("Отгрузка: не определил размер заказа %s, в «Отгрузки» не записан", o.get("order_no"))
            continue
        qty = max(1, int(o.get("qty") or 1))
        before = stock[code][0] if code in stock else None
        after = max(before - qty, 0) if before is not None and before >= 1 else None
        a = parse_article(o.get("article") or "")
        sheets.add_shipment(code, qty, f"{who} (курьер)", before, after, today,
                            o.get("order_no", ""), (a or {}).get("legs", ""), o.get("channel", ""))
        if after is not None:
            sheets.add_stock(code, after, f"{who} (доставка)")
            stock[code] = (after, "")


# ---------------------------------------------------------- нажатия кнопок
def run_sverka(ctx: Ctx) -> None:
    """Сверка заказов Яндекс Маркета и Озона с таблицей (кнопка «Сверка» и команда /sverka)."""
    def work():
        res = {}
        if config.YM_TOKEN:
            res["ym"] = market_check()
        if config.OZ_CLIENT_ID and config.OZ_API_KEY:
            res["oz"] = ozon_check()
        return res

    def show(ctx, res):
        lines = []
        if config.YM_TOKEN:
            r = (res or {}).get("ym")
            lines.append("Яндекс Маркет: " + ("не получилось проверить, смотрите логи" if r is None else
                         f"в обработке {r['total']}, не хватало в таблице — {r['new']}, добавлено — {r['added']}"))
        if config.OZ_CLIENT_ID and config.OZ_API_KEY:
            r = (res or {}).get("oz")
            lines.append("Озон: " + ("не получилось проверить, смотрите логи" if r is None else
                         f"в обработке {r['total']}, не хватало в таблице — {r['new']}"))
        lines.append("Вайлдберриз: пока не подключён.")
        lines.append("\nО найденных заказах бот присылает отдельные уведомления.")
        ctx.show("\n".join(lines), [MENU_BTN])
    bg_check(ctx, "Сверяю заказы площадок с таблицей…", work, show)


def on_payload(ctx: Ctx, name: str, payload: str) -> None:
    if payload.startswith("role:"):
        return choose_role(ctx, name, payload[5:])
    user = users.get(ctx.uid)
    if not user:
        return role_choice(ctx)
    if not allowed(ctx.uid, user["role"]):
        users.pop(ctx.uid, None)
        return deny(ctx, user["role"])
    if payload == "menu":
        pending.pop(ctx.uid, None)
        ai.reset(ctx.uid)
        return home(ctx)
    if payload in ("ai:start", "ai:end") and config.AI_KEY and user["role"] in config.AI_ROLES:
        return ai_start(ctx) if payload == "ai:start" else ai_end(ctx)
    if payload == "m:sync" and user["role"] == "manager":
        return run_sverka(ctx)
    if payload.startswith("c:") and user["role"] == "courier":
        return courier(ctx, payload)
    if payload.startswith("p:"):
        # производство — всё; менеджер — только остатки (просмотр и внесение)
        section = payload.split(":")[1]
        if (user["role"] == "prod" and section not in ("inv", "ia", "ie", "in")) \
                or (user["role"] == "manager" and section in ("stock", "s", "cur")) \
                or (user["role"] == "keeper" and section in ("inv", "ia", "ie", "in")):
            return production(ctx, payload)
    home(ctx, notification="Эта кнопка вам недоступна")


def handle_callback(u: dict) -> None:
    cbk = u.get("callback") or {}
    cid, uid = cbk.get("callback_id"), (cbk.get("user") or {}).get("user_id")
    if not cid or not uid:
        return
    user = cbk.get("user") or {}
    if not known(uid):
        return mx.answer(cid, notification="Нет доступа")
    name = user.get("name") or user.get("first_name") or ""
    msg = u.get("message") or cbk.get("message") or {}
    mid = (msg.get("body") or {}).get("mid")
    if mid:
        screens[uid] = mid  # сообщение с кнопкой, на которую нажали, — это и есть текущий экран
    try:
        on_payload(Ctx(uid, cid), name, cbk.get("payload") or "")
    except Exception:
        log.exception("Ошибка при обработке кнопки %r", cbk.get("payload"))
        mx.answer(cid, notification="⚠️ Ошибка, попробуйте ещё раз")


# ------------------------------------------------------ PDF и уведомления
def format_order(o, with_address: bool = True) -> str:
    what = " ".join(x for x in (o.size, o.color) if x)
    where = f" · {o.address}" if with_address and o.address else ""
    return (f"• {o.channel} · {what}{where}\n"
            f"  отгрузка {o.ship_date}, доставка {o.delivery_date} · "
            + (f"{o.int_no} · " if getattr(o, "int_no", "") and o.int_no != o.order_no else "") + f"№ {o.order_no}")


def clear_all() -> tuple:
    """Удаляет из чатов всё, что бот помнит (свои сообщения и сообщения людей), кроме текущих экранов-меню.
    Потом обновляет меню у всех. Возвращает (удалено, не удалось)."""
    removed = failed = 0
    for key, mids in list(mx.tracked.items()):
        kind, _, raw = key.partition(":")
        try:
            target = {"type": kind, "id": int(raw)}
        except ValueError:
            continue
        keep = screens.get(target["id"]) if kind == "user" else None
        for mid in list(mids):
            if mid == keep:
                continue
            if mx.delete(mid, target):
                removed += 1
            else:
                failed += 1
                mx.forget(target, [mid])  # безнадёжные (старые) больше не трогаем
    for uid in list(users):
        try:
            ctx = Ctx(uid)
            if uid not in pending:
                home(ctx)
        except Exception:
            log.exception("Не смог обновить меню после /clear")
    return removed, failed


def broadcast_managers(text: str) -> None:
    for uid, u in list(users.items()):
        if u["role"] == "manager" and allowed(uid, "manager"):
            mx.send({"type": "user", "id": uid}, text)


# Адрес и телефон клиента — только тем, кто развозит и ведёт заказы. Остальным ролям из NOTIFY_ROLES
# (например, производству) уходит версия без этих данных, если вызывающий её передал.
PRIVATE_ROLES = {"manager", "courier"}


def broadcast(text: str, skip_uid=None, safe_text: str = None) -> None:
    """Рассылает текст всем, кто зарегистрирован (роли из NOTIFY_ROLES), и в подписанные группы.
    safe_text, если дан, — версия без адреса/телефона клиента для ролей вне PRIVATE_ROLES."""
    for uid, u in list(users.items()):
        if u["role"] not in config.NOTIFY_ROLES or not allowed(uid, u["role"]):
            continue
        body = text if safe_text is None or u["role"] in PRIVATE_ROLES else safe_text
        mx.send({"type": "user", "id": uid}, body)
        if config.CLEAN_CHAT and uid != skip_uid and uid not in pending:
            ctx = Ctx(uid)
            ctx.fresh = True  # уведомление пришло ниже меню — поднимаем меню вниз
            home(ctx)
    group_body = safe_text if safe_text is not None else text
    for c in groups:
        mx.send({"type": "chat", "id": c}, group_body)
    try:  # то же уведомление о новом заказе — на телефоны с приложением
        import webapp
        webapp.push_order_text(text)
    except Exception:
        log.exception("Уведомления в приложение: не смог отправить")


def notify_all(new: list, who: str, skip_uid=None) -> None:
    head = f"🆕 Новых заказов: {len(new)}" + (f" (загрузил(а): {who})" if who else "")
    full = "\n".join([head] + [format_order(o) for o in new])
    safe = "\n".join([head] + [format_order(o, with_address=False) for o in new])
    broadcast(full, skip_uid, safe_text=safe)


# Проверка Маркета/Озона может занять минуты, если площадка не отвечает (retries с паузами внутри ym_watch._get).
# Запускаем её отдельным потоком, чтобы на это время не вставал приём сообщений в MAX. lock не даёт двум
# проверкам одной площадки наложиться друг на друга, если предыдущая ещё не закончилась к следующему тику.
_oz_busy = threading.Lock()
_ym_busy = threading.Lock()


def _run_async(lock: threading.Lock, fn) -> None:
    if not lock.acquire(blocking=False):
        return
    def run():
        try:
            fn()
        finally:
            lock.release()
    threading.Thread(target=run, daemon=True).start()


def bg_check(ctx: "Ctx", start_text: str, work, show_result) -> None:
    """Для команд вроде /ymnow, /oznow, /sverka: запрос к площадке может зависнуть на минуты, если она не отвечает
    (повторные попытки с паузами внутри ym_watch._get). Выполняем его в фоновом потоке, чтобы на это время
    не вставал приём сообщений у остальных — тот же бот обслуживает всех в одном потоке.
    show_result(ctx, res) рисует итог на том же экране, когда проверка закончится (res — None при ошибке)."""
    ctx.show(start_text, [MENU_BTN])

    def run():
        try:
            res = work()
        except Exception:
            log.exception("Фоновая проверка площадки (%s)", start_text)
            res = None
        try:
            show_result(ctx, res)
        except Exception:
            log.exception("Не смог показать итог фоновой проверки")
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------- Яндекс Маркет
ym_state = {"last": 0.0, "fails": 0}


oz_state = {"last": 0.0, "fails": 0}


def ozon_check():
    """Один проход слежения за Озоном. None — если не получилось."""
    try:
        res = oz.poll(broadcast)
        oz_state["fails"] = 0
        return res
    except Exception:
        log.exception("Ошибка проверки Озона")
        oz_state["fails"] += 1
        if oz_state["fails"] == 3:
            for uid, u in list(users.items()):
                if u["role"] == "manager" and allowed(uid, "manager"):
                    mx.send({"type": "user", "id": uid},
                            "⚠️ Не получается получить заказы с Озона (3 проверки подряд). "
                            "Возможно, ключ отозван или у Озона сбой. Подробности в логах бота.")
        return None


def market_check():
    """Один проход слежения за Маркетом. None — если не получилось."""
    try:
        res = ym_watch.poll(broadcast)
        if ym_state["fails"] >= 3:  # раньше сообщали о сбое — теперь сообщаем, что всё наладилось
            for uid, u in list(users.items()):
                if u["role"] == "manager" and allowed(uid, "manager"):
                    mx.send({"type": "user", "id": uid}, "✅ Яндекс Маркет снова отвечает, слежение работает.")
        ym_state["fails"] = 0
        return res
    except Exception as e:
        log.exception("Ошибка проверки Яндекс Маркета")
        ym_state["fails"] += 1
        if ym_state["fails"] == 3:  # три раза подряд — сообщаем менеджерам один раз
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (401, 403):
                why = "Маркет не принимает токен (код %s). Скорее всего, токен отозван или у него нет нужных прав." % code
            elif code and code >= 500:
                why = ("Сбой на стороне Маркета (код %s). Токен и бот в порядке, просто у Маркета временные проблемы. "
                       "Бот продолжит проверять сам и напишет, когда всё наладится." % code)
            else:
                why = "Нет связи с Маркетом. Подробности в логах бота."
            for uid, u in list(users.items()):
                if u["role"] == "manager" and allowed(uid, "manager"):
                    mx.send({"type": "user", "id": uid},
                            "⚠️ Не получается получить заказы с Яндекс Маркета (3 проверки подряд).\n" + why)
        return None


def process_pdf(url: str, filename: str, say, who: str, uid=None, data: bytes = None) -> bool:
    """Читает PDF и пишет заказы в таблицу. say(text, rows) — как отвечать. True — файл обработан.
    data — сам файл (из приложения); иначе скачиваем по url (из MAX)."""
    say(f"Читаю файл «{filename}»…")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "orders.pdf")
        try:
            if data is not None:
                Path(path).write_bytes(data)
            else:
                mx.download(url, path)
            orders = parse_pdf(path)
        except ValueError as e:
            say(f"⚠️ {e}", [MENU_BTN])
            return False
        except Exception:
            log.exception("Ошибка при чтении PDF")
            say("⚠️ Не получилось скачать или прочитать файл. Попробуйте отправить ещё раз.", [MENU_BTN])
            return False
    try:
        new = sheets.add_orders(orders)
    except Exception:
        log.exception("Ошибка при записи в Google Таблицу")
        say("⚠️ Заказы прочитал, но записать в таблицу не вышло. Сообщите администратору.", [MENU_BTN])
        return False
    if not new:
        say(f"Все {len(orders)} заказов из файла уже есть в таблице, ничего не добавлял.", [MENU_BTN])
        return True
    notify_all(new, who, skip_uid=uid)
    summary = f"✅ Добавлено в таблицу: {len(new)}"
    if len(orders) - len(new):
        summary += f"\nПропущено (уже были): {len(orders) - len(new)}"
    say(summary, [MENU_BTN])
    return True


# --------------------------------------------------------------- сообщения
def handle_message(u: dict) -> None:
    msg = u.get("message") or {}
    sender = msg.get("sender") or {}
    if sender.get("is_bot"):
        return
    sender_id = sender.get("user_id")
    name = sender.get("name") or sender.get("first_name") or ""
    recipient = msg.get("recipient") or {}
    in_group = recipient.get("chat_type") == "chat"
    reply_to = ({"type": "chat", "id": recipient.get("chat_id")} if in_group
                else {"type": "user", "id": sender_id})
    if not reply_to["id"]:
        return
    body = msg.get("body") or {}
    raw = (body.get("text") or "").strip()
    cmd = raw.lower().split("@")[0].split(" ")[0] if raw.startswith("/") else ""
    user_mid = body.get("mid")

    if cmd == "/id":
        return mx.send(reply_to, f"Ваш ID: {sender_id}")

    if not in_group and not known(sender_id):
        return mx.send(reply_to, no_access_text(sender_id))  # чужим — только отказ и их ID

    ctx = None if in_group else Ctx(sender_id)

    def say(text: str, rows=None) -> None:
        if ctx:
            ctx.show(text, rows)
            ctx.fresh = False
        else:
            mx.send(reply_to, text)

    # --- групповые чаты: только уведомления (управлять подпиской может только менеджер)
    if in_group:
        chat_id = reply_to["id"]
        if cmd in ("/start", "/subscribe"):
            if sender_id not in config.MANAGER_IDS:
                return
            if chat_id not in groups:
                groups.append(chat_id)
                try:
                    sheets.add_group(chat_id)
                except Exception:
                    log.exception("Не смог записать группу")
            mx.send(reply_to, "✅ Буду присылать сюда уведомления о новых заказах.")
        elif cmd == "/stop":
            if sender_id not in config.MANAGER_IDS:
                return
            if chat_id in groups:
                groups.remove(chat_id)
                try:
                    sheets.remove_group(chat_id)
                except Exception:
                    log.exception("Не смог удалить группу")
            mx.send(reply_to, "Отписал этот чат от уведомлений.")
        return

    # --- PDF от менеджера (только в личных сообщениях, не в группах)
    files = [a for a in body.get("attachments") or [] if a.get("type") == "file"]
    if files:
        if ctx:
            ctx.fresh = True  # статус покажем новым сообщением под файлом, потом файл уберём
        ok_any = False
        for att in files:
            filename = att.get("filename") or "file.pdf"
            url = (att.get("payload") or {}).get("url")
            if not filename.lower().endswith(".pdf"):
                if ctx:
                    say("Мне нужен именно PDF-файл.", [MENU_BTN])
            elif sender_id not in config.MANAGER_IDS:
                if ctx:
                    say(f"Загружать файлы может только менеджер. Ваш ID: {sender_id}", [MENU_BTN])
            elif not url:
                say("⚠️ MAX не передал ссылку на файл. Попробуйте отправить ещё раз.")
            else:
                ok_any = process_pdf(url, filename, say, name, sender_id) or ok_any
        if ctx and ok_any and config.CLEAN_CHAT and user_mid:
            mx.delete(user_mid, reply_to)  # PDF уже в таблице — убираем из чата
        return

    if user_mid:
        mx.track(reply_to, user_mid)  # запоминаем, чтобы /clear мог убрать и сообщения людей

    # --- личный диалог: сообщение пользователя убираем из чата, ответ — в экране-меню
    if config.CLEAN_CHAT and user_mid:
        ctx.fresh = not mx.delete(user_mid, reply_to)  # не удалилось -> меню пришлём заново внизу

    if cmd == "/costsheet":  # создать закрытую таблицу «Стоимость доставок» и открыть её одному человеку
        if not pay_ok(sender_id):
            return ctx.show(PAY_DENY, [MENU_BTN]) if sender_id in config.MANAGER_IDS else None
        parts = raw.split()
        if costs.enabled():
            return ctx.show("Таблица стоимости доставок уже создана:\n" + costs.sheet_url(), [MENU_BTN])
        if len(parts) < 2:
            me = costs.bot_email() or "(почта бота — поле client_email в ключе Google)"
            return ctx.show("Как подключить таблицу стоимости доставок:\n"
                            "1) Создайте у себя в Google Таблицах пустую таблицу (любое название).\n"
                            f"2) Нажмите «Настройки доступа» и добавьте как редактора почту бота:\n{me}\n"
                            "3) Скопируйте ссылку на таблицу и пришлите мне:\n/costsheet ссылка",
                            [MENU_BTN])
        try:
            url = costs.connect(parts[1])
        except Exception as e:
            log.exception("Не смог подключить таблицу стоимости доставок")
            me = costs.bot_email()
            return ctx.show("⚠️ Не получилось подключить таблицу: " + str(e)[:200] +
                            "\n\nПроверьте, что ссылка правильная и таблица открыта для редактирования почте бота" +
                            (f":\n{me}" if me else "."), [MENU_BTN])
        return ctx.show(f"✅ Таблица подключена, лист «Доставки» создан:\n{url}", [MENU_BTN])

    if cmd == "/costweek":  # раскрасить таблицу стоимости и подбить недели четверг–среда (только админ)
        if not pay_ok(sender_id):
            return ctx.show(PAY_DENY, [MENU_BTN]) if sender_id in config.MANAGER_IDS else None
        if not costs.enabled():
            return ctx.show("Сначала подключите таблицу стоимости: /costsheet ссылка", [MENU_BTN])
        try:
            n = costs.repaint()
            text = costs.weekly_text(costs.weekly(now_date()))
        except Exception as e:
            log.exception("Не смог подбить недели")
            return ctx.show("⚠️ Не получилось: " + str(e)[:300], [MENU_BTN])
        return ctx.show(f"🎨 Раскрашено строк: {n}\n\n{text}\n\n" + costs.sheet_url(), [MENU_BTN])

    if cmd == "/costback":  # досчитать стоимость по уже доставленным заказам из таблицы (только админ)
        if not pay_ok(sender_id):
            return ctx.show(PAY_DENY, [MENU_BTN]) if sender_id in config.MANAGER_IDS else None
        if not costs.enabled():
            return ctx.show("Сначала подключите таблицу стоимости: /costsheet ссылка", [MENU_BTN])
        ctx.show("Считаю доставленные заказы…", [MENU_BTN])
        try:
            added, skipped, days = costs.backfill(now_date())
        except Exception as e:
            log.exception("Не смог досчитать стоимость")
            return ctx.show("⚠️ Не получилось: " + str(e)[:300], [MENU_BTN])
        return ctx.show(f"✅ Добавлено в расчёт: {added} доставок за {days} дн.\n"
                        f"Уже были в расчёте (пропущены): {skipped}.\n\n" + costs.sheet_url(), [MENU_BTN])

    if cmd == "/clear":  # чистка чатов бота у всех (только админ = менеджер из MANAGER_IDS)
        if sender_id not in config.MANAGER_IDS:
            return
        ctx.show("🧹 Чищу чаты…", [MENU_BTN])
        removed, failed = clear_all()
        text = f"🧹 Готово: удалено сообщений — {removed}."
        if failed:
            text += f"\nНе удалилось: {failed} (MAX не разрешает удалять старые сообщения или чужие)."
        return ctx.show(text, [MENU_BTN])

    if cmd == "/ym":  # разведка Яндекс Маркета (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return ctx.show("Команда только для менеджера.", [MENU_BTN])
        if not config.YM_TOKEN:
            return ctx.show("Не задана переменная YANDEX_MARKET_TOKEN в настройках бота.", [MENU_BTN])
        ctx.show("Запрашиваю данные Маркета…", [MENU_BTN])
        try:
            parts = ym.discovery()
        except Exception:
            log.exception("Ошибка запроса к Яндекс Маркету")
            parts = ["⚠️ Не получилось связаться с Маркетом, подробности в логах."]
        for p in parts:
            mx.send(reply_to, p)
        return

    if cmd == "/ozadd":  # дописать в таблицу активные заказы Озона, которых там нет (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return
        if not (config.OZ_CLIENT_ID and config.OZ_API_KEY):
            return ctx.show("Не заданы переменные OZON_CLIENT_ID и OZON_API_KEY в настройках бота.", [MENU_BTN])

        def _show(ctx, res):
            if res is None:
                return ctx.show("⚠️ Не получилось: подробности в логах бота.", [MENU_BTN])
            found, added, manual = res
            text = f"Озон: активных заказов — {found}, добавил в таблицу — {added}."
            if manual:
                text += f"\nНе добавлено автоматически (несколько позиций или незнакомый артикул): {manual}."
            ctx.show(text, [MENU_BTN])
        return bg_check(ctx, "Сверяю заказы Озона с таблицей…", oz.backfill, _show)

    if cmd in ("/oz", "/oznow"):  # Озон: разведка / проверка сейчас (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return ctx.show("Команда только для менеджера.", [MENU_BTN])
        if not (config.OZ_CLIENT_ID and config.OZ_API_KEY):
            return ctx.show("Не заданы переменные OZON_CLIENT_ID и OZON_API_KEY в настройках бота.", [MENU_BTN])
        if cmd == "/oz":
            ctx.show("Запрашиваю данные Озона…", [MENU_BTN])
            try:
                parts = oz.discovery((raw.lower().split() + [""])[1])
            except Exception:
                log.exception("Ошибка запроса к Озону")
                parts = ["⚠️ Не получилось связаться с Озоном, подробности в логах."]
            for p in parts:
                mx.send(reply_to, p)
            return
        def _show(ctx, res):
            if res is None:
                return ctx.show("⚠️ Не получилось проверить Озон. Выполните /oz, чтобы увидеть ответ Озона.", [MENU_BTN])
            text = f"Проверил Озон: необработанных отправлений — {res['total']}, новых — {res['new']}."
            if res["baseline"]:
                text += "\nЭто первый запуск: текущие отправления запомнил без уведомлений, о новых скажу сразу."
            if res["sample"] and not res["new"]:
                text += "\n\nТак будет выглядеть уведомление (последнее отправление):\n" + res["sample"]
            ctx.show(text, [MENU_BTN])
        return bg_check(ctx, "Проверяю Озон…", ozon_check, _show)

    if cmd == "/app":  # пустить телефон в приложение: /app КОД роль Имя (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return ctx.show("Команда только для менеджера.", [MENU_BTN])
        import webapp
        return ctx.show(webapp.app_command(raw, name), [MENU_BTN])
    if cmd == "/status":  # диагностика без доступа к логам (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return
        mx.send({"type": "user", "id": sender_id}, "Меню команд: " + mx.LAST_COMMANDS_RESULT)
        return
    if cmd == "/ymorder":  # разобрать, почему конкретный заказ Маркета не попал в таблицу (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return ctx.show("Команда только для менеджера.", [MENU_BTN])
        parts = raw.split()
        if len(parts) < 2 or not parts[1].isdigit():
            return ctx.show("Напишите номер заказа, например:\n/ymorder 63755321411", [MENU_BTN])
        try:
            return ctx.show(ym_watch.diagnose(parts[1]), [MENU_BTN])
        except Exception as e:
            log.exception("Ошибка разбора заказа Маркета")
            return ctx.show("⚠️ Не получилось: " + str(e)[:300], [MENU_BTN])
    if cmd == "/fixrows":  # починить строки, записанные старой версией бота (до столбца «Количество»)
        if sender_id not in config.MANAGER_IDS:
            return
        try:
            n = sheets.fix_shifted_rows()
        except Exception as e:
            log.exception("Не смог починить строки")
            return ctx.show("⚠️ Не получилось: " + str(e)[:300], [MENU_BTN])
        return ctx.show(f"🛠 Исправлено строк: {n}." if n else "Съехавших строк не нашёл.", [MENU_BTN])
    if cmd == "/need":  # обновить блоки «Нужно / Не хватает» на листе «Остатки» сразу (только менеджер и производство)
        if sender_id not in config.MANAGER_IDS and not allowed(sender_id, "prod"):
            return ctx.show("Команда только для менеджера и производства.", [MENU_BTN])
        try:
            sheets._need_last["grid"] = None
            sheets.need_sync()
        except Exception as e:
            log.exception("Блоки «Нужно / Не хватает»")
            return ctx.show("⚠️ Не получилось: " + str(e)[:300], [MENU_BTN])
        counts = logic.need_counts(sheets.read_orders())
        total = sum(counts.values())
        lack = 0
        try:
            st = sheets.latest_stock()
            lack = sum(max(0, n - st.get(c, (0, ""))[0]) for c, n in counts.items() if c)
        except Exception:
            log.exception("Подсчёт нехватки")
        return ctx.show(f"✅ Лист «Остатки» обновлён. Нужно по заказам: {total} шт., не хватает: {lack} шт.", [MENU_BTN])
    if cmd == "/sortorders":  # упорядочить таблицу заказов по дате доставки прямо сейчас (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return ctx.show("Команда только для менеджера.", [MENU_BTN])
        try:
            n = sheets.sort_orders()
        except Exception as e:
            log.exception("Сортировка таблицы заказов")
            return ctx.show("⚠️ Не получилось: " + str(e)[:300], [MENU_BTN])
        return ctx.show(f"✅ Упорядочил по дате доставки: {n} строк." if n else "Таблица уже упорядочена по дате доставки.", [MENU_BTN])
    if cmd == "/costsort":  # перевести таблицу расчёта на порядок по дате отгрузки (только тот, кто видит расчёт)
        if not pay_ok(sender_id):
            return ctx.show(PAY_DENY if sender_id in config.MANAGER_IDS else "Команда только для менеджера.", [MENU_BTN])
        if not costs or not costs.enabled():
            return ctx.show("Таблица стоимости доставок не подключена (/costsheet <ссылка>).", [MENU_BTN])
        try:
            return ctx.show("✅ " + costs.migrate(), [MENU_BTN])
        except Exception as e:
            log.exception("Не смог упорядочить таблицу расчёта")
            return ctx.show("⚠️ Не получилось: " + str(e)[:300], [MENU_BTN])
    if cmd == "/colors":  # покрасить таблицу и настроить список в «Статусе» прямо сейчас (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return ctx.show("Команда только для менеджера.", [MENU_BTN])
        out = ["🎨 Версия бота с голубым цветом города и списком статусов."]
        try:
            sheets.ensure_status_dropdown(sheets.orders_ws())
            out.append("✅ Список в колонке «Статус» настроен, пустые статусы заполнены словом «Доставляется».")
        except Exception as e:
            log.exception("Список статусов")
            out.append("⚠️ Список в «Статусе» не настроился: " + str(e)[:300])
        try:
            n = sheets.sync_colors()
            out.append(f"✅ Перекрашено строк: {n}.")
        except Exception as e:
            log.exception("Покраска")
            out.append("⚠️ Покраска не удалась: " + str(e)[:300])
        return ctx.show("\n".join(out), [MENU_BTN])
    if cmd == "/dups":  # строки, похожие на копии друг друга (чтобы менеджер сам решил, что отменить)
        if sender_id not in config.MANAGER_IDS and not allowed(sender_id, "prod"):
            return ctx.show("Команда только для менеджера и производства.", [MENU_BTN])
        rows = [o for o in sheets.read_orders(force=True) if o.get("dup_of") and not o["status"]]
        if not rows:
            return ctx.show("Похожих друг на друга строк без статуса не нашёл.", [MENU_BTN])
        lines = [f"• строка {o['row']} похожа на строку {o['dup_of']}: {o['channel']} № {o['order_no']}, "
                 f"{logic.item_line(o)}, {logic.short(o['address'], 40)}" for o in rows[:25]]
        return ctx.show("🔎 Возможные копии (тот же номер заказа, адрес, размер и цвет).\n"
                        "Если это не вторая кровать, а копия — впишите в «Статус» слово «Отмена».\n\n" + "\n".join(lines),
                        [MENU_BTN])
    if cmd == "/planchk":  # почему число в плане производства отличается от таблицы
        if sender_id not in config.MANAGER_IDS and not allowed(sender_id, "prod"):
            return ctx.show("Команда только для менеджера и производства.", [MENU_BTN])
        return ctx.show(logic.plan_check(sheets.read_orders(force=True), now_date()), [MENU_BTN])
    if cmd == "/sverka":  # сверить все площадки с таблицей прямо сейчас (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return ctx.show("Команда только для менеджера.", [MENU_BTN])
        return run_sverka(ctx)
    if cmd == "/ymnow":  # проверить Маркет прямо сейчас (только менеджер)
        if sender_id not in config.MANAGER_IDS:
            return ctx.show("Команда только для менеджера.", [MENU_BTN])
        if not config.YM_TOKEN:
            return ctx.show("Не задана переменная YANDEX_MARKET_TOKEN в настройках бота.", [MENU_BTN])
        def _show(ctx, res):
            if res is None:
                return ctx.show("⚠️ Не получилось проверить Маркет, подробности в логах.", [MENU_BTN])
            text = f"Проверил Маркет: заказов в обработке — {res['total']}, новых — {res['new']}, записано в таблицу — {res['added']}."
            if res["baseline"]:
                text += "\nЭто первый запуск: текущие заказы запомнил без уведомлений, о новых скажу сразу."
            if res["sample"] and not res["new"]:
                text += "\n\nТак будет выглядеть уведомление (последний заказ):\n" + res["sample"]
            ctx.show(text, [MENU_BTN])
        return bg_check(ctx, "Проверяю Яндекс Маркет…", market_check, _show)

    if cmd == "/backup" and sender_id in config.MANAGER_IDS:
        try:
            import pg_backup
            res = pg_backup.create_backup()
            if res.get("ok"):
                return ctx.show(
                    f"💾 Бэкап PostgreSQL создан\n\n"
                    f"Файл: {res['name']}\n"
                    f"Размер: {res['size_kb']} KB\n"
                    f"Таблиц: {res['tables']}, строк: {res['rows']}\n"
                    f"Всего копий в /app/data/backups: {res['kept']}",
                    [MENU_BTN],
                )
            return ctx.show(f"⚠️ Не удалось создать бэкап: {res.get('error')}", [MENU_BTN])
        except Exception as e:
            log.exception("Ошибка /backup")
            return ctx.show(f"⚠️ Ошибка бэкапа: {str(e)[:200]}", [MENU_BTN])
    if cmd == "/stop":
        users.pop(sender_id, None)
        pending.pop(sender_id, None)
        try:
            sheets.delete_user(sender_id)
        except Exception:
            log.exception("Не смог удалить пользователя")
        return ctx.show("Вы вышли. Напишите /start, чтобы выбрать роль заново.")
    if cmd == "/role":
        return role_choice(ctx)
    if cmd in ("/start", "/menu"):
        pending.pop(sender_id, None)
        ai.reset(sender_id)
        if sender_id in users:
            return home(ctx)
        return role_choice(ctx, "Привет! Я бот заказов.")

    mode = pending.get(sender_id)
    if mode and raw and not cmd:
        try:
            if mode[0] == "ai":
                return ai_answer(ctx, raw)
            if mode[0] == "return":
                return save_return(ctx, name, raw, mode[1] or "")
            if mode[0] == "inv":
                return save_inv(ctx, name, raw, mode[1], mode[2])
            if mode[0] == "frames":
                return save_frames(ctx, name, raw)
            if mode[0] == "move":
                return save_move(ctx, name, raw, mode[1], mode[2])
            if mode[0] == "fail_note":
                return save_fail_note(ctx, name, raw, mode[1], mode[2], mode[3])
            return save_stock_from_text(ctx, name, raw)
        except Exception:
            log.exception("Ошибка при записи отгрузки/остатка")
            return ctx.show("⚠️ Не получилось записать. Попробуйте ещё раз.", [MENU_BTN])
    if sender_id in users:
        return home(ctx)
    role_choice(ctx, "Привет! Я бот заказов.")


def handle_update(u: dict) -> None:
    kind = u.get("update_type")
    if kind == "message_callback":
        handle_callback(u)
    elif kind == "message_created":
        handle_message(u)
    elif kind == "bot_started":
        uid = (u.get("user") or {}).get("user_id")
        if uid and not known(uid):
            mx.send({"type": "user", "id": uid}, no_access_text(uid))
        elif uid:
            ctx = Ctx(uid)
            if uid in users:
                home(ctx)
            else:
                role_choice(ctx, "Привет! Я бот заказов.")


# ------------------------------------------------------------------- запуск
def reload_directory() -> None:
    users.clear()
    users.update({uid: u for uid, u in sheets.load_users().items() if allowed(uid, u["role"])})
    groups[:] = sheets.load_groups()
    log.info("Пользователей: %d, групп: %d", len(users), len(groups))


def load_marker():
    p = Path(config.STATE_FILE)
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("marker") if p.exists() else None
    except Exception:
        return None


def save_marker(marker) -> None:
    try:
        Path(config.STATE_FILE).write_text(json.dumps({"marker": marker}), encoding="utf-8")
    except Exception:
        pass  # не страшно: дубли заказов всё равно отсекаются


def main() -> None:
    config.check()
    for key, ids, var in (("курьер", config.COURIER_IDS, "COURIER_IDS"), ("производство", config.PROD_IDS, "PROD_IDS"),
                          ("кладовщик", config.KEEPER_IDS, "KEEPER_IDS")):
        if not ids:
            log.warning("%s пуст: роль «%s» никому не доступна. Впишите ID сотрудников (число из команды /id).", var, key)
    if not config.MANAGER_IDS:
        log.warning("MANAGER_IDS пуст: никто не сможет стать менеджером и загружать PDF. "
                    "Напишите боту /id и впишите свой ID в настройки.")
    def refresh_orders_now() -> dict:
        started = []
        if config.OZ_CLIENT_ID and config.OZ_API_KEY and config.OZ_WATCH:
            oz_state["last"] = time.time()
            _run_async(_oz_busy, ozon_check)
            started.append("Ozon")
        if config.YM_TOKEN and config.YM_WATCH:
            ym_state["last"] = time.time()
            _run_async(_ym_busy, market_check)
            started.append("Яндекс Маркет")
        rows = sheets.read_orders()
        return {"ok": True, "started": started, "total": len(rows)}

    try:  # веб-сервер: приложение для сотрудников + навык Алисы
        import webapp
        webapp.start(deliver=deliver_orders, move=move_orders, notify=notify_managers, shipped=mark_shipped,
                     stock=stock_change, frames=frames_apply, inv_apply=inv_apply, inv_create=inv_create,
                     returns=return_apply, pdf=process_pdf, shipped_done=shipped_done,
                     refresh_orders=refresh_orders_now)
    except Exception:
        log.exception("Не смог запустить веб-сервер приложения")
    try:  # фоновое зеркалирование таблиц в PostgreSQL (если задан DATABASE_URL)
        import pg_sync
        pg_sync.start()
    except Exception:
        log.exception("Не смог запустить фоновую синхронизацию PostgreSQL")
    try:  # ежедневный автобэкап PostgreSQL в /app/data/backups/ (без зависимости от pg_dump)
        import pg_backup
        pg_backup.start()
    except Exception:
        log.exception("Не смог запустить автобэкап PostgreSQL")
    me = mx.get_me()
    if me.status_code in (401, 403):
        sys.exit("MAX не принял токен. Проверьте MAX_BOT_TOKEN.")
    me.raise_for_status()
    log.info("Бот запущен: %s", me.json().get("name") or me.json())
    mx.set_commands()
    # Рабочие логи Bothost не всегда видны, поэтому итог запуска бот сам присылает менеджерам
    for _uid in config.MANAGER_IDS:
        try:
            mx.send({"type": "user", "id": _uid}, "🤖 Бот перезапущен.\nМеню команд: " + mx.LAST_COMMANDS_RESULT)
        except Exception:
            log.exception("Не смог отправить менеджеру отчёт о запуске")

    try:
        reload_directory()
    except Exception:
        log.exception("Не смог загрузить пользователей из таблицы. Проверьте SHEET_ID, "
                      "ключ Google и доступ сервисного аккаунта к таблице")
    try:  # разовая переделка листа «Заготовки»: одно изголовье и одни ноги вместо правых/левых
        merged = sheets.blanks_merge()
        if merged:
            broadcast_managers("🪚 Лист «Заготовки» обновлён: " + "; ".join(merged) +
                               ". Остатки правых и левых сложены.")
    except Exception:
        log.exception("Не смог объединить колонки на листе «Заготовки»")
        broadcast_managers("⚠️ Не получилось объединить колонки изголовья и ног на листе «Заготовки». "
                           "Сделайте вручную: одна колонка «Изголовье (шт.)» и одна «Ноги (шт.)».")
    last_reload = time.time()
    _now = datetime.now(ZoneInfo(config.TIMEZONE))
    daily = {"date": str(_now.date()) if _now.hour >= config.DAILY_HOUR else ""}  # сегодняшнее утро уже прошло — не дублируем

    marker = load_marker()
    if config.OZ_CLIENT_ID and config.OZ_API_KEY and config.OZ_WATCH:
        log.info("Слежение за Озоном включено: проверка раз в %d мин.", config.YM_POLL_MINUTES)
    if config.YM_TOKEN and config.YM_WATCH:
        log.info("Слежение за Яндекс Маркетом включено: проверка раз в %d мин.", config.YM_POLL_MINUTES)
    elif config.YM_TOKEN:
        log.info("Слежение за Яндекс Маркетом выключено (YM_WATCH=0)")
    import requests  # локально, чтобы не тащить наверх ради одного except
    while True:
        _now = datetime.now(ZoneInfo(config.TIMEZONE))
        if config.DAILY_MENU and _now.hour >= config.DAILY_HOUR and daily["date"] != str(_now.date()):
            daily["date"] = str(_now.date())
            daily_refresh()
        if _now.weekday() == 2 and _now.hour >= config.COST_WEEK_HOUR and costs.enabled():
            try:  # каждую среду вечером подбиваем неделю четверг–среда
                if sheets.get_setting("cost_week_done") != str(_now.date()):
                    res = costs.weekly(_now.date())
                    sheets.set_setting("cost_week_done", str(_now.date()))
                    if res:
                        notify_pay("📅 Среда, неделя закрыта.\n" + costs.weekly_text(res[-1:]))  # сумма — только тем, кто в PAY_IDS
            except Exception:
                log.exception("Не смог подбить неделю")
        if (config.OZ_CLIENT_ID and config.OZ_API_KEY and config.OZ_WATCH
                and time.time() - oz_state["last"] >= config.YM_POLL_MINUTES * 60):
            oz_state["last"] = time.time()
            _run_async(_oz_busy, ozon_check)
        if config.YM_TOKEN and config.YM_WATCH and time.time() - ym_state["last"] >= config.YM_POLL_MINUTES * 60:
            ym_state["last"] = time.time()
            _run_async(_ym_busy, market_check)
        try:
            r = mx.get_updates(marker)
            if r.status_code in (401, 403):
                sys.exit("MAX не принял токен. Проверьте MAX_BOT_TOKEN.")
            r.raise_for_status()
            data = r.json()
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout):
            log.warning("MAX не ответил вовремя (обычный сетевой сбой), спрашиваю снова")
            time.sleep(2)
            continue
        except requests.RequestException:
            log.exception("Ошибка связи с MAX, повторю через 5 секунд")
            time.sleep(5)
            continue

        for update in data.get("updates") or []:
            try:
                handle_update(update)
            except Exception:
                log.exception("Ошибка при обработке события")
        if data.get("marker") is not None:
            marker = data["marker"]
            save_marker(marker)

        if time.time() - last_reload > RELOAD_EVERY:
            last_reload = time.time()
            try:
                manual = sheets.stamp_manual_delivered()  # менеджер выбрал «Доставлен» в списке — считаем как доставку
                if manual:
                    today_ = now_date()
                    try:
                        record_shipments(manual, "менеджер", today_)  # таблица «Отгрузки» + списание каркасов
                    except Exception:
                        log.exception("Не смог записать отгрузку по ручной отметке")
                    try:
                        if costs:
                            costs.record(manual, today_)
                    except Exception:
                        log.exception("Не смог записать стоимость по ручной отметке")
                    broadcast_managers(f"✅ Отметка «Доставлен» вручную в таблице: {len(manual)} шт. "
                                       "Записал в отгрузки, списал каркасы и добавил в расчёт доставки.")
            except Exception:
                log.exception("Не смог обработать ручную отметку «Доставлен»")
            try:
                odd_status_check()
            except Exception:
                log.exception("Не смог проверить непонятные статусы")
            if not sheets.safe_sort_orders():  # строки, внесённые вручную внизу таблицы, встают по дате доставки
                sheets.safe_sync_colors()  # подхватываем ручные пометки менеджера («Отмена», «Возврат»)
            try:
                reload_directory()
            except Exception:
                log.exception("Не смог обновить список пользователей")


if __name__ == "__main__":
    main()
