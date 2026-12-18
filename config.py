"""Настройки бота. Берутся из переменных окружения (на хостинге) или из файла .env."""
import os
import sys

from dotenv import load_dotenv

load_dotenv()


def _parse_ids(raw: str) -> set:
    ids = set()
    for part in raw.replace(" ", "").replace(";", ",").split(","):
        if part.lstrip("-").isdigit():
            ids.add(int(part))
        elif part:
            print(f"ВНИМАНИЕ: в MANAGER_IDS должно быть число, а не «{part}» — пропускаю", flush=True)
    return ids


TOKEN = (os.getenv("MAX_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
API = os.getenv("MAX_API_BASE", "https://platform-api.max.ru").rstrip("/")
MANAGER_IDS = _parse_ids(os.getenv("MANAGER_IDS", ""))
COURIER_IDS = _parse_ids(os.getenv("COURIER_IDS", ""))  # кто может быть курьером (ID через запятую)
PROD_IDS = _parse_ids(os.getenv("PROD_IDS", ""))        # кто может быть в отделе производства
KEEPER_IDS = _parse_ids(os.getenv("KEEPER_IDS", ""))    # кто может быть кладовщиком (склад: сырьё и ТМЦ)
PAY_IDS = _parse_ids(os.getenv("PAY_IDS", ""))          # кто видит «Расчёт доставок» в MAX (ID через запятую); пусто — никто

CREDS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
# Либо содержимое credentials.json целиком (для хостингов), либо то же в base64
CREDS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()

OZ_CLIENT_ID = os.getenv("OZON_CLIENT_ID", "").strip()  # Озон: Client-Id и ключ API (только чтение)
OZ_API_KEY = os.getenv("OZON_API_KEY", "").strip()
OZ_WATCH = os.getenv("OZ_WATCH", "1").strip().lower() not in ("0", "false", "no", "нет")
OZ_AUTOADD = os.getenv("OZ_AUTOADD", os.getenv("YM_AUTOADD", "1")).strip().lower() not in ("0", "false", "no", "нет")
COST_SHEET_ID = os.getenv("COST_SHEET_ID", "").strip().strip("\"'")  # отдельная закрытая таблица стоимости доставок
if "/d/" in COST_SHEET_ID:
    COST_SHEET_ID = COST_SHEET_ID.split("/d/")[1].split("/")[0]


def _int_env(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, "").replace(",", ".").strip() or default))
    except ValueError:
        return default


COST_CITY = _int_env("COST_CITY", 2550)      # первая доставка за день по городу, ₽
COST_CITY_EXTRA = _int_env("COST_CITY_EXTRA", 550)  # город: каждая следующая кровать на тот же адрес, ₽
DAILY_HOUR = _int_env("DAILY_HOUR", 8)  # во сколько каждое утро обновлять меню с числом отгрузок на сегодня
DAILY_MENU = os.getenv("DAILY_MENU", "1").strip().lower() not in ("0", "false", "no", "нет")
COST_WEEK_HOUR = _int_env("COST_WEEK_HOUR", 22)  # в среду во сколько подбивать неделю (час)
COST_RETURN = _int_env("COST_RETURN", 1500)  # возврат (за одну кровать), ₽
COST_RUSSIA = _int_env("COST_RUSSIA", 2800)  # первая доставка за день: ЯМ СГТ, ПЭК, ВБ КГТ, ₽
COST_EXTRA = _int_env("COST_EXTRA", 600)     # каждая следующая кровать того же типа в тот же день, ₽
AI_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()  # ИИ-помощник в боте (необязательно)
AI_MODEL = os.getenv("AI_MODEL", "claude-sonnet-5-5").strip()
AI_ROLES = {x.strip() for x in os.getenv("AI_ROLES", "manager").split(",") if x.strip()}  # у кого есть кнопка
YM_TOKEN = os.getenv("YANDEX_MARKET_TOKEN", "").strip()  # Яндекс Маркет, токен только на чтение
YM_WATCH = os.getenv("YM_WATCH", "1").strip().lower() not in ("0", "false", "no", "нет")  # следить за заказами
YM_AUTOADD = os.getenv("YM_AUTOADD", "1").strip().lower() not in ("0", "false", "no", "нет")  # писать СГТ-заказы в таблицу
try:
    YM_POLL_MINUTES = max(1, int(os.getenv("YM_POLL_MINUTES", "15")))  # как часто спрашивать Маркет
except ValueError:
    YM_POLL_MINUTES = 15

SHEET_ID = os.getenv("SHEET_ID", "").strip().strip("\"'")
if "/d/" in SHEET_ID:  # вставили ссылку целиком — достаём из неё код
    SHEET_ID = SHEET_ID.split("/d/")[1].split("/")[0]
SHEET_TAB = os.getenv("SHEET_TAB", "").strip()  # лист с заказами; пусто = первый лист

TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow")
STATE_FILE = os.getenv("STATE_FILE", "state.json")

# Названия служебных листов в Google Таблице (создаются автоматически)
USERS_TAB = "Пользователи"
GROUPS_TAB = "Подписчики"
STOCK_TAB = "Остатки"
SHIP_TAB = "Отгрузки"
OZON_TAB = "Озон"  # какие отправления Озона уже видели
INV_TABS = {"raw": os.getenv("RAW_TAB", "Сырьё").strip(), "tmc": os.getenv("TMC_TAB", "ТМЦ").strip()}  # склад: сырьё и товарно-материальные ценности
INV_TITLES = {"raw": "🧱 Сырьё", "tmc": "🧰 ТМЦ"}
try:
    APP_PORT = int(os.getenv("PORT") or os.getenv("ALICE_PORT") or "3000")  # порт приложения сотрудников (ALICE_PORT — старое имя переменной)
except ValueError:
    APP_PORT = 3000
FRAMES_TAB = os.getenv("FRAMES_TAB", "Свареные каркасы").strip()  # вкладка со сваренными каркасами (размер и количество)
BLANKS_TAB = os.getenv("BLANKS_TAB", "Заготовки").strip()  # заготовки (детали кроватей) по размерам
LONG_TAB = os.getenv("LONG_TAB", "Длинные заготовки").strip()  # длинные заготовки: одни на все размеры кроватей
PACK_TAB = os.getenv("PACK_TAB", "Упаковка").strip()  # склад готовых кроватей в упаковке (размер, ножки, цвет)
PACKSHIP_TAB = os.getenv("PACKSHIP_TAB", "Таблица отгрузки").strip()  # что упаковщики отгрузили по дням
RETURNS_TAB = "Возвраты"  # таблица возвратов: дата, тип возврата, размер, статус
REVISION_TAB = "Ревизия"  # ревизия склада и производства: по системе / по факту, кто и когда внёс, отправлена ли ген. директору
SETTINGS_TAB = "Настройки"  # служебные значения бота (код таблицы стоимости доставок и т.п.)
MARKET_TAB = "Маркет"  # запоминаем, какие заказы Маркета уже видели

# «Чистый чат»: бот правит одно сообщение-меню и пытается удалять сообщения пользователей.
# Отключить: переменная окружения CLEAN_CHAT=0
CLEAN_CHAT = os.getenv("CLEAN_CHAT", "1").strip().lower() not in ("0", "false", "no", "нет")

# Роли: ключ -> как называется в таблице и на кнопках
ROLE_LABELS = {"manager": "Менеджер", "courier": "Курьер", "prod": "Производство", "keeper": "Кладовщик"}

# Кому приходят уведомления о новых заказах (уберите "courier", если курьерам не нужно)
NOTIFY_ROLES = {"manager", "courier", "prod"}

# Размеры, по которым производство вносит остатки: <ширина>.<цвет> (04 чёрный, 06 белый)
STOCK_CODES = [f"{w}.{c}" for w in (120, 140, 160, 180, 200) for c in ("04", "06")]


def check() -> None:
    if not TOKEN or not SHEET_ID:
        wanted = ["MAX_BOT_TOKEN", "BOT_TOKEN", "SHEET_ID", "GOOGLE_CREDENTIALS_JSON", "MANAGER_IDS"]
        seen = ", ".join(f"{k}={'есть' if os.getenv(k) else 'ПУСТО'}" for k in wanted)
        extra = [k for k in os.environ if "SHEET" in k.upper() and k != "SHEET_ID"]
        hint = f" Похожие по названию: {extra}." if extra else ""
        sys.exit(
            "Не хватает настроек (переменные окружения в панели хостинга или файл .env). "
            f"Бот видит: {seen}.{hint} Проверьте написание ключей: латиница, заглавные, без пробелов."
        )
