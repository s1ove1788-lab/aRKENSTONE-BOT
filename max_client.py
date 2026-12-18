"""Тонкая обёртка над HTTP API мессенджера MAX."""
import json
import logging
import os
import time

import requests

import config

log = logging.getLogger("orders-bot")

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_TEXT_LEN = 3500  # у MAX лимит на сообщение ~4000 символов
_last_sent: dict = {}

# Журнал сообщений для команды /clear: бот помнит, что и кому отправлял (и что писали ему).
# Хранится в файле рядом с ботом; если контейнер пересоздан, журнал начинается заново.
_TRACK_FILE = "sent_messages.json"
_TRACK_LIMIT = 300  # на один чат
tracked: dict = {}


def _tkey(target: dict) -> str:
    return f"{target['type']}:{target['id']}"


def _load_tracked() -> None:
    import json
    try:
        with open(_TRACK_FILE, encoding="utf-8") as f:
            tracked.update(json.load(f))
    except (OSError, ValueError):
        pass


def _save_tracked() -> None:
    import json
    try:
        with open(_TRACK_FILE, "w", encoding="utf-8") as f:
            json.dump(tracked, f)
    except OSError:
        pass


def track(target: dict, mid) -> None:
    if not mid:
        return
    lst = tracked.setdefault(_tkey(target), [])
    if mid not in lst:
        lst.append(mid)
        del lst[:-_TRACK_LIMIT]
        _save_tracked()


def forget(target: dict, mids) -> None:
    key = _tkey(target)
    if key in tracked:
        tracked[key] = [m for m in tracked[key] if m not in set(mids)]
        _save_tracked()


_load_tracked()


def _headers() -> dict:
    return {"Authorization": config.TOKEN}


# ---------------------------------------------------------------- кнопки
def cb(text: str, payload: str) -> dict:
    """Кнопка, по нажатию на которую бот получит payload."""
    return {"type": "callback", "text": text[:120], "payload": payload}


def link(text: str, url: str) -> dict:
    """Кнопка-ссылка (открывает адрес в браузере)."""
    return {"type": "link", "text": text[:120], "url": url}


def _keyboard(rows):
    if not rows:
        return []
    return [{"type": "inline_keyboard", "payload": {"buttons": rows}}]


# ------------------------------------------------------------- сообщения
def split_text(text: str) -> list:
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > MAX_TEXT_LEN and cur:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        parts.append(cur.rstrip("\n"))
    return parts or [""]


def _throttle(target: dict) -> None:
    """MAX разрешает не больше 2 сообщений в секунду в один чат."""
    key = (target["type"], target["id"])
    wait = 0.55 - (time.time() - _last_sent.get(key, 0))
    if wait > 0:
        time.sleep(wait)
    _last_sent[key] = time.time()


def _ok(r) -> bool:
    if r.status_code != 200:
        return False
    try:
        return r.json().get("success", True) is not False
    except ValueError:
        return True


def send(target: dict, text: str, rows=None):
    """Отправляет сообщение. Возвращает id сообщения (строка), '' если id не пришёл, None при ошибке.
    target = {"type": "user" | "chat", "id": 123}; rows — ряды кнопок (необязательно)."""
    param = "user_id" if target["type"] == "user" else "chat_id"
    chunks = split_text(text)
    ok, last = True, ""
    for i, chunk in enumerate(chunks):
        body = {"text": chunk}
        if rows and i == len(chunks) - 1:
            body["attachments"] = _keyboard(rows)
        _throttle(target)
        try:
            r = requests.post(f"{config.API}/messages", params={param: target["id"]},
                              headers=_headers(), json=body, timeout=30)
            if r.status_code == 400 and body.get("attachments"):
                # чаще всего MAX не принял одну из кнопок. Пишем в лог, какие были кнопки, и шлём текст без них,
                # чтобы сообщение не потерялось
                log.warning("MAX не принял кнопки для %s: %s %s | кнопки: %s", target, r.status_code, r.text[:200],
                            json.dumps(rows, ensure_ascii=False)[:600])
                _throttle(target)
                r = requests.post(f"{config.API}/messages", params={param: target["id"]},
                                  headers=_headers(), json={"text": chunk}, timeout=30)
            if r.status_code != 200:
                log.warning("Не отправилось %s: %s %s", target, r.status_code, r.text[:300])
                ok = False
            else:
                try:
                    msg = r.json().get("message") or {}
                    last = (msg.get("body") or {}).get("mid") or last
                    track(target, (msg.get("body") or {}).get("mid"))
                except ValueError:
                    pass
        except requests.RequestException:
            log.exception("Ошибка сети при отправке %s", target)
            ok = False
    return last if ok else None


def edit(message_id: str, text: str, rows=None, target=None) -> bool:
    """Заменяет текст и кнопки у уже отправленного сообщения."""
    if target:
        _throttle(target)
    try:
        r = requests.put(f"{config.API}/messages", params={"message_id": message_id},
                         headers=_headers(),
                         json={"text": text[:4000], "attachments": _keyboard(rows)}, timeout=30)
        if not _ok(r):
            log.info("Не удалось изменить сообщение: %s %s", r.status_code, r.text[:200])
            return False
        return True
    except requests.RequestException:
        log.exception("Ошибка сети при изменении сообщения")
        return False


_delete_warned = False


def delete(message_id: str, target=None) -> bool:
    """Пытается удалить сообщение. Если MAX не разрешает, один раз пишет об этом в лог."""
    global _delete_warned
    if target:
        _throttle(target)
    try:
        r = requests.delete(f"{config.API}/messages", params={"message_id": message_id},
                            headers=_headers(), timeout=30)
        ok = _ok(r)
        if ok and target:
            forget(target, [message_id])
        if not ok and not _delete_warned:
            _delete_warned = True
            log.warning("MAX не дал удалить сообщение (%s %s). Если так будет всегда, сообщения "
                        "пользователей в чате останутся — бот просто будет присылать меню заново "
                        "внизу чата.", r.status_code, r.text[:200])
        return ok
    except requests.RequestException:
        log.exception("Ошибка сети при удалении сообщения")
        return False


def answer(callback_id: str, text=None, rows=None, notification=None) -> bool:
    """Ответ на нажатие кнопки: всплывающая подсказка и/или замена текста сообщения с кнопками."""
    body = {}
    if notification:
        body["notification"] = notification
    if text is not None:
        body["message"] = {"text": text[:4000], "attachments": _keyboard(rows)}
    if not body:
        return True
    try:
        r = requests.post(f"{config.API}/answers", params={"callback_id": callback_id},
                          headers=_headers(), json=body, timeout=30)
        if r.status_code != 200:
            log.warning("Не удалось ответить на кнопку: %s %s", r.status_code, r.text[:300])
            return False
        return True
    except requests.RequestException:
        log.exception("Ошибка сети при ответе на кнопку")
        return False


# --------------------------------------------------------------- прочее
def get_me():
    return requests.get(f"{config.API}/me", headers=_headers(), timeout=30)


def get_updates(marker):
    params = {"timeout": 30, "limit": 100, "types": "message_created,message_callback,bot_started"}
    if marker is not None:
        params["marker"] = marker
    return requests.get(f"{config.API}/updates", params=params, headers=_headers(), timeout=45)


def download(url: str, dest: str) -> None:
    from urllib.parse import urlparse
    api_host = (urlparse(config.API).hostname or "").lower()
    url_host = (urlparse(url).hostname or "").lower()
    r = requests.get(url, stream=True, timeout=60)
    try:
        if r.status_code in (401, 403) and api_host and url_host == api_host:
            r.close()
            r = requests.get(url, stream=True, timeout=60, headers=_headers())
        r.raise_for_status()
        size = 0
        with open(dest, "wb") as f:
            for part in r.iter_content(65536):
                size += len(part)
                if size > MAX_PDF_BYTES:
                    raise ValueError("Файл слишком большой (больше 20 МБ).")
                f.write(part)
    except Exception:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise
    finally:
        r.close()


# ------------------------------------------------------- меню команд бота
BOT_COMMANDS = [
    {"name": "menu", "description": "Открыть меню"},
    {"name": "role", "description": "Сменить роль"},
]


LAST_COMMANDS_RESULT = "команды ещё не регистрировались"


def set_commands(commands=None) -> bool:
    """Регистрирует команды бота: MAX показывает их кнопкой меню рядом со строкой ввода.
    У MAX путь менялся (PATCH /me/commands, раньше PATCH /me), поэтому пробуем оба. Не критично, если не вышло."""
    global LAST_COMMANDS_RESULT
    body = {"commands": commands or BOT_COMMANDS}
    details = []
    for path in ("/me/commands", "/me"):
        try:
            r = requests.patch(f"{config.API}{path}", headers=_headers(), json=body, timeout=30)
        except requests.RequestException:
            log.exception("Ошибка сети при регистрации команд")
            LAST_COMMANDS_RESULT = "ошибка сети"
            return False
        if _ok(r):
            log.info("Команды бота зарегистрированы (%s)", path)
            saved = "?"
            try:
                g = requests.get(f"{config.API}/me", headers=_headers(), timeout=30).json()
                saved = ", ".join("/" + str(c.get("name")) for c in (g.get("commands") or [])) or "пусто"
            except Exception:
                pass
            LAST_COMMANDS_RESULT = f"отправлены через {path}; MAX хранит: {saved}"
            return True
        log.info("Команды не приняты через %s: %s %s", path, r.status_code, r.text[:200])
        details.append(f"{path}: {r.status_code} {r.text[:150]}")
    LAST_COMMANDS_RESULT = "НЕ приняты: " + " | ".join(details)
    log.warning("Не удалось зарегистрировать меню команд. Бот работает как обычно, просто кнопки меню "
                "рядом со строкой ввода не будет (команды /menu и /role по-прежнему работают).")
    return False
