"""Двусторонний Telegram-бот для отправки картинок (по одной и пачками по 50–100 шт.)
и сообщений по расписанию (без Gemini API).

Как пользоваться:
- Отправь 1 фото (можно с подписью) — бот сразу спросит, когда отправить второй половинке.
- Нажми «📦 Загрузить пачку фото» — закидывай хоть 50 или 100 фото без лишних меню,
  потом нажми «✅ Готово, настроить время» и выбери ежедневное время (06:00, 09:00, 12:00, 21:00 или своё).
- Отправь обычный текст — бот сразу перешлёт его второй половинке.
- Команды: /queue, /cancel, /cancel N, /batch, /help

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

BTN_BATCH = "📦 Загрузить пачку фото"
BTN_QUEUE = "📋 Очередь"
BTN_CANCEL = "🗑 Отменить последнюю"
BTN_CANCEL_ALL = "🧹 Отменить все"
BTN_HELP = "ℹ️ Помощь"
BTN_BATCH_DONE = "✅ Готово, настроить время"
BTN_BATCH_CANCEL = "❌ Отменить пачку"

HELP_TEXT = (
    "Привет! Я помогу отправлять друг другу открытки и тёплые сообщения по расписанию 💌\n\n"
    "Как это работает:\n"
    "— Пришли фото (можно с подписью), и я спрошу, когда его отправить.\n"
    "— Если хочешь загрузить сразу много фото, нажми «📦 Загрузить пачку фото», отправь всё нужное, "
    "а потом нажми «✅ Готово, настроить время» — буду присылать по одной в день в выбранное время.\n"
    "— Напиши обычное сообщение, и я сразу перешлю его.\n\n"
    "Команды:\n"
    "/queue — посмотреть запланированные открытки\n"
    "/cancel — отменить последнюю (или /cancel 1 по номеру)\n"
    "/cancel_all — отменить все запланированные открытки\n"
    "/help — показать эту подсказку"
)


def main_reply_keyboard() -> dict[str, Any]:
    return {
        "keyboard": [
            [{"text": BTN_BATCH}, {"text": BTN_QUEUE}],
            [{"text": BTN_CANCEL}, {"text": BTN_CANCEL_ALL}],
            [{"text": BTN_HELP}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def batch_reply_keyboard() -> dict[str, Any]:
    return {
        "keyboard": [
            [{"text": BTN_BATCH_DONE}],
            [{"text": BTN_BATCH_CANCEL}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path: Path, data: Any) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def tg_call(
    bot_token: str,
    method: str,
    payload: dict[str, Any] | None = None,
    http_method: str = "POST",
    max_retries: int = 6,
) -> Any:
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    for attempt in range(1, max_retries + 1):
        try:
            if http_method == "GET":
                resp = requests.get(url, params=payload or {}, timeout=30)
            else:
                resp = requests.post(url, json=payload or {}, timeout=30)
        except requests.RequestException as exc:
            if attempt == max_retries:
                raise RuntimeError(f"Telegram API {method} сетевая ошибка: {exc}") from exc
            wait_sec = min(10, attempt * 2)
            print(f"Сетевая ошибка Telegram API {method} (попытка {attempt}/{max_retries}), жду {wait_sec} сек...")
            time.sleep(wait_sec)
            continue

        if resp.status_code == 429:
            retry_after = 5.0
            try:
                err_data = resp.json()
                retry_after = float((err_data.get("parameters") or {}).get("retry_after", 5))
            except (ValueError, TypeError):
                pass
            wait_sec = max(1.0, retry_after) + 1.0
            if attempt == max_retries:
                raise RuntimeError(f"Telegram API {method} (429): превышено число попыток — {resp.text}")
            print(f"Telegram 429 ({method}): лимит запросов, жду {wait_sec:.1f} сек (попытка {attempt}/{max_retries})...")
            time.sleep(wait_sec)
            continue

        if resp.status_code in (500, 502, 503, 504) and attempt < max_retries:
            wait_sec = min(10, attempt * 2)
            print(f"Telegram {resp.status_code} ({method}): временная ошибка, жду {wait_sec} сек...")
            time.sleep(wait_sec)
            continue

        if not resp.ok:
            raise RuntimeError(f"Telegram API {method} ({resp.status_code}): {resp.text}")
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API {method} вернул ok=false: {data}")
        return data["result"]

    raise RuntimeError(f"Telegram API {method}: не удалось выполнить запрос после {max_retries} попыток")


def send_text(
    bot_token: str,
    chat_id: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown"}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        return tg_call(bot_token, "sendMessage", payload)
    except RuntimeError:
        payload.pop("parse_mode", None)
        return tg_call(bot_token, "sendMessage", payload)


def edit_text_safe(bot_token: str, chat_id: str, message_id: int, text: str) -> bool:
    try:
        tg_call(
            bot_token,
            "editMessageText",
            {"chat_id": chat_id, "message_id": message_id, "text": text},
        )
        return True
    except RuntimeError:
        return False


def send_photo_by_file_id(
    bot_token: str,
    chat_id: str,
    file_id: str,
    caption: str = "",
    reply_markup: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "photo": file_id}
    if caption:
        payload["caption"] = caption
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    tg_call(bot_token, "sendPhoto", payload)


def safe_answer_callback(bot_token: str, cb_id: str, text: str = "") -> None:
    payload: dict[str, Any] = {"callback_query_id": cb_id}
    if text:
        payload["text"] = text
    try:
        tg_call(bot_token, "answerCallbackQuery", payload)
    except RuntimeError:
        pass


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
    return dt.strftime("%d.%m.%Y в %H:%M МСК")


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


def batch_time_buttons_markup() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "Каждый день 06:00 🌅", "callback_data": "batch:06:00"},
                {"text": "Каждый день 09:00 ☀️", "callback_data": "batch:09:00"},
            ],
            [
                {"text": "Каждый день 12:00 🌼", "callback_data": "batch:12:00"},
                {"text": "Каждый день 21:00 🌙", "callback_data": "batch:21:00"},
            ],
            [
                {"text": "Своё время ⏰", "callback_data": "batch:custom"},
                {"text": "Отмена ❌", "callback_data": "batch:cancel"},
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
    offset_id: int = 0,
) -> dict[str, Any]:
    item = {
        "id": int(time.time() * 1000) + offset_id,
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


def enqueue_batch(
    queue: list[dict[str, Any]],
    sender_id: str,
    recipient_id: str,
    items: list[dict[str, str]],
    first_send_utc: datetime,
) -> tuple[str, str]:
    first_dt = first_send_utc
    last_dt = first_send_utc + timedelta(days=max(0, len(items) - 1))
    for i, entry in enumerate(items):
        send_dt = first_send_utc + timedelta(days=i)
        enqueue_photo(
            queue=queue,
            sender_id=sender_id,
            recipient_id=recipient_id,
            file_id=entry["file_id"],
            caption=entry.get("caption", ""),
            send_at_utc=send_dt,
            offset_id=i,
        )
    return format_local(first_dt.isoformat()), format_local(last_dt.isoformat())


def send_batch_confirmation(
    bot_token: str,
    chat_id: str,
    items: list[dict[str, str]],
    first_utc: datetime,
    first_str: str,
    last_str: str,
) -> None:
    total = len(items)
    time_hm = first_utc.astimezone(LOCAL_TZ).strftime("%H:%M")
    send_text(
        bot_token,
        chat_id,
        f"Готово! Запланировано {total} фото — по 1 в день в {time_hm} МСК 💌",
        reply_markup=main_reply_keyboard(),
    )
    if not items:
        return

    first_item = items[0]
    first_note = f"\n«{first_item['caption'][:120]}»" if first_item.get("caption") else ""
    first_label = f"Открытка (1 из 1): {first_str}{first_note}" if total == 1 else f"Первая открытка (1 из {total}): {first_str}{first_note}"
    send_photo_by_file_id(bot_token, chat_id, first_item["file_id"], caption=first_label)

    if total > 1:
        time.sleep(0.5)
        last_item = items[-1]
        last_note = f"\n«{last_item['caption'][:120]}»" if last_item.get("caption") else ""
        last_label = f"Последняя открытка ({total} из {total}): {last_str}{last_note}"
        send_photo_by_file_id(bot_token, chat_id, last_item["file_id"], caption=last_label)


def show_queue(bot_token: str, chat_id: str, queue: list[dict[str, Any]]) -> None:
    my_items = [q for q in queue if q.get("sender_id") == chat_id]
    if not my_items:
        send_text(bot_token, chat_id, "У тебя пока нет запланированных открыток ✨", reply_markup=main_reply_keyboard())
        return

    send_text(
        bot_token,
        chat_id,
        f"Запланировано открыток: {len(my_items)} шт.",
        reply_markup=main_reply_keyboard(),
    )
    for i, item in enumerate(my_items, start=1):
        cap = f"\n«{item['caption'][:120]}»" if item.get("caption") else ""
        caption = f"{i}. {format_local(item['send_at_utc'])}{cap}"
        markup = {
            "inline_keyboard": [
                [{"text": "❌ Отменить эту", "callback_data": f"delone:{item['id']}"}]
            ]
        }
        try:
            send_photo_by_file_id(bot_token, chat_id, item["file_id"], caption=caption, reply_markup=markup)
        except RuntimeError as exc:
            print(f"Не удалось отправить фото #{i} из очереди: {exc}", file=sys.stderr)
            send_text(bot_token, chat_id, f"{caption}\n(не удалось загрузить фото)", reply_markup=markup)
        if i < len(my_items):
            time.sleep(1.0)


def cancel_from_queue(bot_token: str, chat_id: str, text: str, queue: list[dict[str, Any]]) -> bool:
    parts = text.split()
    my_indices = [idx for idx, q in enumerate(queue) if q.get("sender_id") == chat_id]
    if not my_indices:
        send_text(bot_token, chat_id, "Нечего отменять — очередь пуста.", reply_markup=main_reply_keyboard())
        return False
    if len(parts) >= 2 and parts[1].isdigit():
        pos = int(parts[1]) - 1
        if not (0 <= pos < len(my_indices)):
            send_text(bot_token, chat_id, "Нет открытки с таким номером. Посмотри `/queue`.", reply_markup=main_reply_keyboard())
            return False
        removed = queue.pop(my_indices[pos])
    else:
        removed = queue.pop(my_indices[-1])
    cap = f"\n«{removed['caption'][:120]}»" if removed.get("caption") else ""
    send_photo_by_file_id(
        bot_token,
        chat_id,
        removed["file_id"],
        caption=f"Отменено: {format_local(removed['send_at_utc'])}{cap} 🗑",
        reply_markup=main_reply_keyboard(),
    )
    return True


def handle_message(
    bot_token: str,
    msg: dict[str, Any],
    user1: str,
    user2: str,
    state: dict[str, Any],
    queue: list[dict[str, Any]],
    dirty_batch_chats: set[str] | None = None,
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
    batches: dict[str, Any] = state.setdefault("batch", {})
    text = (msg.get("text") or "").strip()

    # Кнопка / команда выхода в справку
    if text.startswith("/start") or text.startswith("/help") or text == BTN_HELP:
        send_text(bot_token, chat_id, HELP_TEXT, reply_markup=main_reply_keyboard())
        return False

    # Включить режим загрузки пачки фото
    if text.startswith("/batch") or text == BTN_BATCH:
        batches[chat_id] = {"items": [], "awaiting_time": False, "status_msg_id": None, "status_dirty": False, "last_photo_ts": 0.0}
        send_text(
            bot_token,
            chat_id,
            "📦 Режим загрузки пачки включён!\n\n"
            "Присылай сколько угодно фото — хоть 50, хоть 500 (альбомами или по одному). Я буду тихо их собирать.\n\n"
            "Когда отправишь все, нажми «✅ Готово, настроить время» ниже.",
            reply_markup=batch_reply_keyboard(),
        )
        return True

    # Отмена пачки
    if text == BTN_BATCH_CANCEL:
        if chat_id in batches:
            batches.pop(chat_id, None)
            send_text(bot_token, chat_id, "Загрузка пачки отменена.", reply_markup=main_reply_keyboard())
            return True
        send_text(bot_token, chat_id, "Режим пачки сейчас не включён.", reply_markup=main_reply_keyboard())
        return False

    # Завершить загрузку пачки и показать меню выбора времени
    if text == BTN_BATCH_DONE:
        batch = batches.get(chat_id)
        if not batch or not batch.get("items"):
            send_text(bot_token, chat_id, "Ты ещё не загрузил ни одного фото 😅 Отправь фото и снова нажми кнопку.", reply_markup=batch_reply_keyboard())
            return False
        batch["status_dirty"] = False
        count = len(batch["items"])
        send_text(
            bot_token,
            chat_id,
            f"Отлично! Загружено {count} фото 📸\n\n"
            "Во сколько каждый день отправлять по одной штуке?",
            reply_markup=batch_time_buttons_markup(),
        )
        return True

    # Очередь и отмена
    if text.startswith("/queue") or text == BTN_QUEUE:
        show_queue(bot_token, chat_id, queue)
        return False

    if text.startswith("/cancel_all") or text == BTN_CANCEL_ALL:
        my_items = [q for q in queue if q.get("sender_id") == chat_id]
        if not my_items:
            send_text(bot_token, chat_id, "У тебя нет запланированных открыток ✨", reply_markup=main_reply_keyboard())
            return False
        confirm_markup = {
            "inline_keyboard": [
                [
                    {"text": f"Да, удалить все ({len(my_items)}) 🗑", "callback_data": "clearall:yes"},
                    {"text": "Нет, оставить ↩️", "callback_data": "clearall:no"},
                ]
            ]
        }
        send_text(
            bot_token,
            chat_id,
            f"Точно отменить все {len(my_items)} твоих запланированных открыток?",
            reply_markup=confirm_markup,
        )
        return False

    if text.startswith("/cancel") or text == BTN_CANCEL:
        return cancel_from_queue(bot_token, chat_id, text, queue)

    # Прислано фото
    photos = msg.get("photo")
    if photos:
        best_photo = max(photos, key=lambda p: p.get("file_size", 0))
        file_id = best_photo["file_id"]
        caption = (msg.get("caption") or "").strip()

        # Если включён режим пачки — тихо складываем фото без меню времени!
        batch = batches.get(chat_id)
        if batch is not None and not batch.get("awaiting_time"):
            batch["items"].append({"file_id": file_id, "caption": caption})
            batch["last_photo_ts"] = time.time()
            batch["status_dirty"] = True
            if dirty_batch_chats is not None:
                dirty_batch_chats.add(chat_id)
            return True

        # Обычный режим — 1 фото
        pending[chat_id] = {
            "file_id": file_id,
            "caption": caption,
            "awaiting_time": False,
        }
        send_text(bot_token, chat_id, "Когда отправить эту картинку?", reply_markup=time_buttons_markup())
        return True

    # Если ждём ввод ежедневного времени для пачки
    batch = batches.get(chat_id)
    if batch and batch.get("awaiting_time") and text:
        first_utc = parse_custom_time(text)
        if not first_utc:
            send_text(
                bot_token,
                chat_id,
                "Не понял время 😅 Напиши по Москве: 06:30 (каждый день в 06:30) или 25.12 06:00 (старт 25 декабря в 06:00).",
            )
            return False
        items = batch["items"]
        first_str, last_str = enqueue_batch(queue, chat_id, partner_id, items, first_utc)
        batches.pop(chat_id, None)
        send_batch_confirmation(bot_token, chat_id, items, first_utc, first_str, last_str)
        return True

    # Если ждём ввод времени для 1 фото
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
        send_text(bot_token, chat_id, f"Готово! Отправлю {format_local(item['send_at_utc'])} 💌", reply_markup=main_reply_keyboard())
        return True

    # Обычный текст — сразу пересылаем второй половинке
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
    if not partner_id:
        safe_answer_callback(bot_token, cb_id)
        return False

    pending: dict[str, Any] = state.setdefault("pending", {})
    batches: dict[str, Any] = state.setdefault("batch", {})

    # --- Отмена одной конкретной открытки прямо из очереди ---
    if data.startswith("delone:"):
        target_id = data.split(":", 1)[1]
        idx = next(
            (i for i, q in enumerate(queue) if str(q.get("id")) == target_id and q.get("sender_id") == chat_id),
            None,
        )
        if idx is None:
            safe_answer_callback(bot_token, cb_id, "Эта открытка уже отменена или отправлена.")
            return False
        removed = queue.pop(idx)
        safe_answer_callback(bot_token, cb_id, "Отменено!")
        cap = f"\n«{removed['caption'][:120]}»" if removed.get("caption") else ""
        send_photo_by_file_id(
            bot_token,
            chat_id,
            removed["file_id"],
            caption=f"Отменено: {format_local(removed['send_at_utc'])}{cap} 🗑",
            reply_markup=main_reply_keyboard(),
        )
        return True

    # --- Подтверждение отмены ВСЕХ своих запланированных открыток ---
    if data.startswith("clearall:"):
        choice = data.split(":", 1)[1]
        if choice == "no":
            safe_answer_callback(bot_token, cb_id, "Отменено")
            send_text(bot_token, chat_id, "Хорошо, всё оставил на месте 💌", reply_markup=main_reply_keyboard())
            return False
        before = len(queue)
        queue[:] = [q for q in queue if q.get("sender_id") != chat_id]
        removed = before - len(queue)
        safe_answer_callback(bot_token, cb_id, f"Удалено: {removed}")
        send_text(
            bot_token,
            chat_id,
            f"Готово! Удалено открыток: {removed} шт. Твоя очередь пуста 🗑",
            reply_markup=main_reply_keyboard(),
        )
        return removed > 0

    # --- Кнопки для ПАЧКИ фото ---
    if data.startswith("batch:"):
        batch = batches.get(chat_id)
        if not batch or not batch.get("items"):
            safe_answer_callback(bot_token, cb_id, "Пачка пуста или уже запланирована.")
            return False

        choice = data.split(":", 1)[1]
        if choice == "cancel":
            batches.pop(chat_id, None)
            safe_answer_callback(bot_token, cb_id, "Отменено")
            send_text(bot_token, chat_id, "Загрузка пачки отменена.", reply_markup=main_reply_keyboard())
            return True

        if choice == "custom":
            batch["awaiting_time"] = True
            safe_answer_callback(bot_token, cb_id)
            send_text(
                bot_token,
                chat_id,
                "Напиши ежедневное время по Москве:\n"
                "— 06:30 (по 1 фото каждый день в 06:30)\n"
                "— 25.12 06:00 (старт 25 декабря и дальше каждый день в 06:00)",
            )
            return True

        first_utc = parse_custom_time(choice)
        if not first_utc:
            safe_answer_callback(bot_token, cb_id, "Ошибка времени")
            return False

        items = batch["items"]
        first_str, last_str = enqueue_batch(queue, chat_id, partner_id, items, first_utc)
        batches.pop(chat_id, None)
        safe_answer_callback(bot_token, cb_id, "Запланировано!")
        send_batch_confirmation(bot_token, chat_id, items, first_utc, first_str, last_str)
        return True

    # --- Кнопки для 1 фото ---
    if not data.startswith("send:"):
        safe_answer_callback(bot_token, cb_id)
        return False

    pend = pending.get(chat_id)
    if not pend:
        safe_answer_callback(bot_token, cb_id, "Картинка не найдена, отправь её ещё раз.")
        return False

    choice = data.split(":", 1)[1]
    if choice == "cancel":
        pending.pop(chat_id, None)
        safe_answer_callback(bot_token, cb_id, "Отменено")
        send_text(bot_token, chat_id, "Отправка отменена.", reply_markup=main_reply_keyboard())
        return True

    if choice == "custom":
        pend["awaiting_time"] = True
        safe_answer_callback(bot_token, cb_id)
        send_text(
            bot_token,
            chat_id,
            "Напиши время по Москве:\n• `06:30` — ближайшее 06:30\n• `25.12 08:00` — точная дата и время",
        )
        return True

    if choice == "now":
        send_photo_by_file_id(bot_token, partner_id, pend["file_id"], pend.get("caption", ""))
        pending.pop(chat_id, None)
        safe_answer_callback(bot_token, cb_id, "Отправлено!")
        send_text(bot_token, chat_id, "Картинка отправлена прямо сейчас 💌", reply_markup=main_reply_keyboard())
        return True

    target_utc = parse_custom_time(choice)
    if not target_utc:
        safe_answer_callback(bot_token, cb_id, "Ошибка времени")
        return False

    item = enqueue_photo(queue, chat_id, partner_id, pend["file_id"], pend.get("caption", ""), target_utc)
    pending.pop(chat_id, None)
    safe_answer_callback(bot_token, cb_id, "Запланировано!")
    send_text(bot_token, chat_id, f"Готово! Отправлю {format_local(item['send_at_utc'])} 💌", reply_markup=main_reply_keyboard())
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


def update_batch_status_messages(bot_token: str, state: dict[str, Any], idle_seconds: float = 5.0) -> bool:
    batches: dict[str, Any] = state.get("batch", {})
    now_ts = time.time()
    changed = False
    for chat_id, batch in batches.items():
        if not batch or batch.get("awaiting_time") or not batch.get("status_dirty"):
            continue
        last_ts = float(batch.get("last_photo_ts") or 0.0)
        # Ждём полной паузы (по умолчанию 5 сек) после последнего фото, чтобы не спамить в процессе загрузки
        if now_ts - last_ts < idle_seconds:
            continue
        count = len(batch.get("items", []))
        if count == 0:
            batch["status_dirty"] = False
            changed = True
            continue
        status_text = f"Загружено фото: {count} шт. 📸 (когда все отправишь — нажми «✅ Готово, настроить время»)"
        status_msg_id = batch.get("status_msg_id")
        if status_msg_id and edit_text_safe(bot_token, chat_id, int(status_msg_id), status_text):
            batch["status_dirty"] = False
            changed = True
            continue
        # Без reply_markup, чтобы Telegram разрешал редактировать это же сообщение!
        sent = send_text(bot_token, chat_id, status_text)
        if sent and isinstance(sent, dict) and sent.get("message_id"):
            batch["status_msg_id"] = int(sent["message_id"])
        batch["status_dirty"] = False
        changed = True
    return changed


def run_once(bot_token: str, user1: str, user2: str) -> None:
    state: dict[str, Any] = load_json(STATE_PATH, {"last_update_id": 0, "pending": {}, "batch": {}})
    queue: list[dict[str, Any]] = load_json(QUEUE_PATH, [])

    state_changed = False
    queue_changed = False
    dirty_batch_chats: set[str] = set()

    last_uid = int(state.get("last_update_id", 0))
    total_updates = 0
    try:
        while True:
            params: dict[str, Any] = {
                "timeout": 0,
                "limit": 100,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            }
            if last_uid > 0:
                params["offset"] = last_uid + 1

            updates = tg_call(bot_token, "getUpdates", params, http_method="GET")
            if not updates:
                break
            total_updates += len(updates)

            for upd in updates:
                uid = int(upd.get("update_id", 0))
                if uid > last_uid:
                    last_uid = uid
                    state["last_update_id"] = last_uid
                    state_changed = True

                msg = upd.get("message")
                chat_key = str(((msg or {}).get("chat") or {}).get("id", "")).strip()
                active_batch = (state.get("batch") or {}).get(chat_key)
                is_batch_photo = bool(msg and msg.get("photo") and active_batch is not None and not active_batch.get("awaiting_time"))

                # Для команд и кнопок сохраняем offset сразу до обработки (чтобы длинные команды не повторялись),
                # а фото в режиме пачки копим в памяти и сохраняем порциями по 100 шт. для скорости
                if not is_batch_photo:
                    save_json(STATE_PATH, state)
                    state_changed = False

                if msg is not None:
                    if handle_message(bot_token, msg, user1, user2, state, queue, dirty_batch_chats):
                        state_changed = True
                        queue_changed = True
                elif "callback_query" in upd:
                    if handle_callback(bot_token, upd["callback_query"], user1, user2, state, queue):
                        state_changed = True
                        queue_changed = True

            if state_changed:
                save_json(STATE_PATH, state)
                state_changed = False
            if queue_changed:
                save_json(QUEUE_PATH, queue)
                queue_changed = False

            if len(updates) < 100:
                break

        if update_batch_status_messages(bot_token, state, idle_seconds=5.0):
            state_changed = True

        if flush_due_queue(bot_token, queue):
            queue_changed = True
    finally:
        if state_changed:
            save_json(STATE_PATH, state)
        if queue_changed:
            save_json(QUEUE_PATH, queue)

    print(f"Проверено обновлений: {total_updates} | В очереди: {len(queue)}")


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
