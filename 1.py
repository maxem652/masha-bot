"""Двусторонний Telegram-бот для отправки картинок и сообщений по расписанию (без Gemini API).

Работает 100% бесплатно на GitHub Actions (или локально с флагом --loop).

Как пользоваться:
- Просто отправь фото (можно с подписью) — бот спросит, когда отправить второй половинке.
- Просто отправь текст — бот сразу перешлёт его второй половинке.
- /queue — список запланированных отправок
- /cancel — отменить последнюю отправку (или /cancel N)
- /help — подсказка

Переменные окружения:
  TELEGRAM_BOT_TOKEN  — токен бота от @BotFather
  USER1_CHAT_ID       — твой числовой Telegram ID
  USER2_CHAT_ID       — числовой Telegram ID Маши
  TIMEZONE_OFFSET     — часовой пояс в часах (по умолчанию 3 = Москва, UTC+3)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "3.json"
QUEUE_PATH = BASE_DIR / "4.json"

TIMEZONE_OFFSET = int(os.getenv("TIMEZONE_OFFSET", "3"))
LOCAL_TZ = timezone(timedelta(hours=TIMEZONE_OFFSET))

HELP_TEXT = (
    "Привет! Я бот для ваших милых открыток и сообщений 💌\n\n"
    "Как мной пользоваться:\n"
    "• Отправь **картинку** (можно сразу с подписью) — я спрошу, в какое время её отправить.\n"
    "• Отправь **текст** — я сразу перешлю его второй половинке.\n\n"
    "Команды:\n"
    "/queue — показать запланированные открытки\n"
    "/cancel — отменить последнюю запланированную\n"
    "/cancel 1 — отменить открытку под номером 1\n"
    "/help — эта подсказка"
)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def tg_call(bot_token: str, method: str, payload: dict[str, Any] | None = None, http_method: str = "POST") -> Any:
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    if http_method == "GET":
        resp = requests.get(url, params=payload or {}, timeout=30)
    else:
        resp = requests.post(url, json=payload or {}, timeout=30)
    if not resp.ok:
        raise RuntimeError(f"Telegram API {method} ({resp.status_code}): {resp.text}")
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API {method} вернул ok=false: {data}")
    return data["result"]


def send_text(bot_token: str, chat_id: str, text: str, reply_markup: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        tg_call(bot_token, "sendMessage", payload)
    except RuntimeError:
        payload.pop("parse_mode", None)
        tg_call(bot_token, "sendMessage", payload)


def send_photo_by_file_id(bot_token: str, chat_id: str, file_id: str, caption: str = "") -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "photo": file_id}
    if caption:
        payload["caption"] = caption
    tg_call(bot_token, "sendPhoto", payload)


def get_partner_id(sender_id: str, user1: str, user2: str) -> str | None:
    if sender_id == user1:
        return user2
    if sender_id == user2:
        return user1
    return None


def next_time_utc(hour: int, minute: int = 0) -> datetime:
    now_local = datetime.now(LOCAL_TZ)
    target = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now_local + timedelta(minutes=1):
        target += timedelta(days=1)
    return target.astimezone(timezone.utc)


def parse_custom_time(text: str) -> datetime | None:
    """Разбирает 'ЧЧ:ММ' или 'ДД.ММ ЧЧ:ММ' (по МСК) и возвращает datetime в UTC."""
    s = text.strip()
    now_local = datetime.now(LOCAL_TZ)

    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\s+(\d{1,2}):(\d{2})", s)
    if m:
        day, month, hour, minute = map(int, m.groups())
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 1 <= month <= 12 and 1 <= day <= 31):
            return None
        try:
            target = datetime(now_local.year, month, day, hour, minute, tzinfo=LOCAL_TZ)
        except ValueError:
            return None
        if target < now_local:
            try:
                target = datetime(now_local.year + 1, month, day, hour, minute, tzinfo=LOCAL_TZ)
            except ValueError:
                return None
        return target.astimezone(timezone.utc)

    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        hour, minute = map(int, m.groups())
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        return next_time_utc(hour, minute)

    return None


def format_local(iso_utc: str) -> str:
    dt = datetime.fromisoformat(iso_utc).astimezone(LOCAL_TZ)
    return dt.strftime("%d.%m в %H:%M МСК")


def time_buttons_markup() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "Сейчас 🚀", "callback_data": "send:now"},
                {"text": "06:00 🌅", "callback_data": "send:06:00"},
            ],
            [
                {"text": "09:00 ☀️", "callback_data": "send:09:00"},
                {"text": "12:00 🌼", "callback_data": "send:12:00"},
            ],
            [
                {"text": "21:00 🌙", "callback_data": "send:21:00"},
                {"text": "Своё время ⏰", "callback_data": "send:custom"},
            ],
            [
                {"text": "Отмена ❌", "callback_data": "send:cancel"},
            ],
        ]
    }


def enqueue_photo(
    queue: list[dict[str, Any]],
    sender_id: str,
    recipient_id: str,
    file_id: str,
    caption: str,
    send_at_utc: datetime,
) -> dict[str, Any]:
    item = {
        "id": int(time.time() * 1000),
        "sender_id": sender_id,
        "recipient_id": recipient_id,
        "file_id": file_id,
        "caption": caption,
        "send_at_utc": send_at_utc.isoformat(),
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    queue.append(item)
    queue.sort(key=lambda x: x["send_at_utc"])
    return item


def handle_message(
    bot_token: str,
    msg: dict[str, Any],
    user1: str,
    user2: str,
    state: dict[str, Any],
    queue: list[dict[str, Any]],
) -> bool:
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id", "")).strip()
    if not chat_id:
        return False

    partner_id = get_partner_id(chat_id, user1, user2)
    if partner_id is None:
        print(f"Игнорирую сообщение от постороннего chat_id={chat_id}")
        return False

    pending: dict[str, Any] = state.setdefault("pending", {})
    text = (msg.get("text") or "").strip()

    if text.startswith("/start") or text.startswith("/help"):
        send_text(bot_token, chat_id, HELP_TEXT)
        return False

    if text.startswith("/queue"):
        my_items = [q for q in queue if q.get("sender_id") == chat_id]
        if not my_items:
            send_text(bot_token, chat_id, "У тебя пока нет запланированных открыток ✨")
            return False
        lines = ["Запланированные открытки:"]
        for i, item in enumerate(my_items, start=1):
            cap = f" — «{item['caption'][:40]}»" if item.get("caption") else ""
            lines.append(f"{i}. {format_local(item['send_at_utc'])}{cap}")
        lines.append("\nЧтобы отменить: `/cancel 1`")
        send_text(bot_token, chat_id, "\n".join(lines))
        return False

    if text.startswith("/cancel"):
        parts = text.split()
        my_indices = [idx for idx, q in enumerate(queue) if q.get("sender_id") == chat_id]
        if not my_indices:
            send_text(bot_token, chat_id, "Нечего отменять — очередь пуста.")
            return False
        if len(parts) >= 2 and parts[1].isdigit():
            pos = int(parts[1]) - 1
            if not (0 <= pos < len(my_indices)):
                send_text(bot_token, chat_id, "Нет открытки с таким номером. Посмотри `/queue`.")
                return False
            removed = queue.pop(my_indices[pos])
        else:
            removed = queue.pop(my_indices[-1])
        send_text(bot_token, chat_id, f"Отменено: {format_local(removed['send_at_utc'])} 🗑")
        return True

    photos = msg.get("photo")
    if photos:
        best_photo = max(photos, key=lambda p: p.get("file_size", 0))
        file_id = best_photo["file_id"]
        caption = (msg.get("caption") or "").strip()
        pending[chat_id] = {
            "file_id": file_id,
            "caption": caption,
            "awaiting_time": False,
        }
        send_text(bot_token, chat_id, "Когда отправить эту картинку?", reply_markup=time_buttons_markup())
        return True

    pend = pending.get(chat_id)
    if pend and pend.get("awaiting_time") and text:
        target_utc = parse_custom_time(text)
        if not target_utc:
            send_text(
                bot_token,
                chat_id,
                "Не понял время 😅 Напиши в формате `ЧЧ:ММ` (например `06:30`) или `ДД.ММ ЧЧ:ММ` (например `25.12 08:00`) по МСК.",
            )
            return False
        item = enqueue_photo(queue, chat_id, partner_id, pend["file_id"], pend.get("caption", ""), target_utc)
        pending.pop(chat_id, None)
        send_text(bot_token, chat_id, f"Готово! Отправлю {format_local(item['send_at_utc'])} 💌")
        return True

    if text:
        send_text(bot_token, partner_id, f"💌 Сообщение:\n{text}")
        send_text(bot_token, chat_id, "Отправлено ✓")
        return False

    return False


def handle_callback(
    bot_token: str,
    cb: dict[str, Any],
    user1: str,
    user2: str,
    state: dict[str, Any],
    queue: list[dict[str, Any]],
) -> bool:
    cb_id = cb["id"]
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
    partner_id = get_partner_id(chat_id, user1, user2)
    if not partner_id or not data.startswith("send:"):
        tg_call(bot_token, "answerCallbackQuery", {"callback_query_id": cb_id})
        return False

    pending: dict[str, Any] = state.setdefault("pending", {})
    pend = pending.get(chat_id)
    if not pend:
        tg_call(bot_token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Картинка не найдена, отправь её ещё раз."})
        return False

    choice = data.split(":", 1)[1]
    if choice == "cancel":
        pending.pop(chat_id, None)
        tg_call(bot_token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Отменено"})
        send_text(bot_token, chat_id, "Отправка отменена.")
        return True

    if choice == "custom":
        pend["awaiting_time"] = True
        tg_call(bot_token, "answerCallbackQuery", {"callback_query_id": cb_id})
        send_text(
            bot_token,
            chat_id,
            "Напиши время по Москве:\n• `06:30` — ближайшее 06:30\n• `25.12 08:00` — точная дата и время",
        )
        return True

    if choice == "now":
        send_photo_by_file_id(bot_token, partner_id, pend["file_id"], pend.get("caption", ""))
        pending.pop(chat_id, None)
        tg_call(bot_token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Отправлено!"})
        send_text(bot_token, chat_id, "Картинка отправлена прямо сейчас 💌")
        return True

    target_utc = parse_custom_time(choice)
    if not target_utc:
        tg_call(bot_token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Ошибка времени"})
        return False

    item = enqueue_photo(queue, chat_id, partner_id, pend["file_id"], pend.get("caption", ""), target_utc)
    pending.pop(chat_id, None)
    tg_call(bot_token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Запланировано!"})
    send_text(bot_token, chat_id, f"Готово! Отправлю {format_local(item['send_at_utc'])} 💌")
    return True


def flush_due_queue(bot_token: str, queue: list[dict[str, Any]]) -> bool:
    now_utc = datetime.now(timezone.utc)
    remaining: list[dict[str, Any]] = []
    changed = False

    for item in queue:
        try:
            send_at = datetime.fromisoformat(item["send_at_utc"])
        except (KeyError, ValueError):
            changed = True
            continue
        if send_at <= now_utc:
            send_photo_by_file_id(bot_token, item["recipient_id"], item["file_id"], item.get("caption", ""))
            send_text(bot_token, item["sender_id"], f"Твоя открытка доставлена! ({format_local(item['send_at_utc'])}) 💌")
            changed = True
        else:
            remaining.append(item)

    if changed:
        queue[:] = remaining
    return changed


def run_once(bot_token: str, user1: str, user2: str) -> None:
    state: dict[str, Any] = load_json(STATE_PATH, {"last_update_id": 0, "pending": {}})
    queue: list[dict[str, Any]] = load_json(QUEUE_PATH, [])

    state_changed = False
    queue_changed = False

    last_uid = int(state.get("last_update_id", 0))
    params: dict[str, Any] = {
        "timeout": 0,
        "allowed_updates": json.dumps(["message", "callback_query"]),
    }
    if last_uid > 0:
        params["offset"] = last_uid + 1

    updates = tg_call(bot_token, "getUpdates", params, http_method="GET")
    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid > last_uid:
            last_uid = uid
            state["last_update_id"] = last_uid
            state_changed = True

        if "message" in upd:
            if handle_message(bot_token, upd["message"], user1, user2, state, queue):
                state_changed = True
                queue_changed = True
        elif "callback_query" in upd:
            if handle_callback(bot_token, upd["callback_query"], user1, user2, state, queue):
                state_changed = True
                queue_changed = True

    if flush_due_queue(bot_token, queue):
        queue_changed = True

    if state_changed:
        save_json(STATE_PATH, state)
    if queue_changed:
        save_json(QUEUE_PATH, queue)

    print(f"Проверено обновлений: {len(updates)} | В очереди: {len(queue)}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Двусторонний бот для открыток по расписанию.")
    parser.add_argument("--loop", action="store_true", help="Работать непрерывно (для локального запуска).")
    parser.add_argument("--interval", type=int, default=3, help="Пауза в секундах между проверками в --loop.")
    args = parser.parse_args()

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    user1 = os.getenv("USER1_CHAT_ID", "").strip()
    user2 = os.getenv("USER2_CHAT_ID", "").strip()
    if not bot_token or not user1 or not user2:
        print("Ошибка: задай TELEGRAM_BOT_TOKEN, USER1_CHAT_ID и USER2_CHAT_ID.", file=sys.stderr)
        return 1

    if args.loop:
        print("Бот запущен в непрерывном режиме. Остановка: Ctrl+C")
        while True:
            try:
                run_once(bot_token, user1, user2)
            except Exception as exc:
                print(f"Ошибка: {exc}", file=sys.stderr)
            time.sleep(max(1, args.interval))
    else:
        run_once(bot_token, user1, user2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
