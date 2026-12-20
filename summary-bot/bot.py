import json
import os
import time
import logging
from datetime import datetime, timedelta

import pytz
import requests
import schedule

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
API_KEY = os.environ["SUMMARY_API_KEY"]
API_URL = os.environ.get("SUMMARY_API_URL", "https://telegram-chat-summary-api.3gus.click/api_summary.php")
MODEL = os.environ.get("SUMMARY_MODEL", "deepseek-chat")
SCHEDULE_TIME = os.environ.get("SCHEDULE_TIME", "18:00")
SCHEDULE_TZ = os.environ.get("SCHEDULE_TZ", "US/Eastern")
# User IDs allowed to run /summary anywhere, even if not a chat admin (comma/space separated).
ADMIN_IDS = {int(x) for x in os.environ.get("SUMMARY_ADMIN_IDS", "").replace(",", " ").split()}

TG = f"https://api.telegram.org/bot{TOKEN}"

with open(os.path.join(os.path.dirname(__file__), "chats.json")) as f:
    CHATS_CONFIG = json.load(f)

CHATS = list(CHATS_CONFIG.keys())
LOCAL_TZ = pytz.timezone(SCHEDULE_TZ)

last_update_id = 0


def api_chat_name(name: str) -> str:
    """Name sent to the summary API. Defaults to the config key, override with 'api_name'."""
    return CHATS_CONFIG[name].get("api_name", name)


def resolve_chat_id(name: str) -> int | None:
    """Telegram chat_id for a configured chat: explicit 'chat_id', else @name lookup."""
    cfg = CHATS_CONFIG[name]
    if "chat_id" in cfg:
        return cfg["chat_id"]
    try:
        r = requests.get(f"{TG}/getChat", params={"chat_id": f"@{name}"}, timeout=10)
        if r.status_code == 200:
            return r.json()["result"]["id"]
    except Exception:
        pass
    return None


def fetch_summary(chat: str, date: str) -> str | None:
    resp = requests.get(API_URL, params={"date": date, "chat": chat, "model": MODEL, "key": API_KEY}, timeout=120)
    resp.raise_for_status()
    text = resp.text.strip()
    if not text or "нет значимых событий" in text.lower() or "не было пользовательских сообщений для сводки" in text.lower():
        return None
    return text


WEEKLY_OFFERS_HEADER = "Наиболее актуальные и обсуждаемые офферы за неделю"


def fetch_weekly_offers(chat: str, date: str) -> str | None:
    """Latest weekly offers digest as of `date` (Saturday -> the week ending Friday). None if not generated."""
    resp = requests.get(API_URL, params={"date": date, "chat": chat, "type": "weekly_offers", "key": API_KEY}, timeout=120)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    text = resp.text.strip()
    if not text:
        return None
    # Replace the API's first line ("Офферы и бонусы DVFinance: 28.11 – 04.12.2026") with our header, keep the period.
    first, _, rest = text.partition("\n")
    period = first.split(":", 1)[1].strip() if first.startswith("Офферы и бонусы") and ":" in first else ""
    if period:
        text = rest.strip()
    return f"{WEEKLY_OFFERS_HEADER}{' ' + period if period else ''}\n\n{text}"


TELEGRAM_TEXT_LIMIT = 4096


def split_message(text: str):
    """Prefer paragraph, line and word boundaries, even for unbroken input."""
    while len(text) > TELEGRAM_TEXT_LIMIT:
        for separator in ("\n\n", "\n", " "):
            cut = text.rfind(separator, 0, TELEGRAM_TEXT_LIMIT + 1)
            if cut > 0 and text[:cut].strip():
                break
        else:
            cut = TELEGRAM_TEXT_LIMIT
        part = text[:cut].rstrip()
        if part:
            yield part
        text = text[cut:].lstrip()
    if text.strip():
        yield text


def send_message(chat_id: int, text: str) -> None:
    for index, part in enumerate(split_message(text)):
        if index:
            time.sleep(1)
        send_part(chat_id, part)


def send_part(chat_id: int, text: str) -> None:
    try:
        resp = requests.post(f"{TG}/sendMessage", json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown", "disable_web_page_preview": True}, timeout=30)
        resp.raise_for_status()
    except requests.RequestException:
        log.warning("Markdown send failed for %s, retrying as plain text", chat_id)
        resp = requests.post(f"{TG}/sendMessage", json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True}, timeout=30)
        resp.raise_for_status()


def resolve_chat_name(chat_id: int) -> str | None:
    """Match a Telegram chat_id to one of the known API chat names."""
    for name in CHATS:
        if CHATS_CONFIG[name].get("chat_id") == chat_id:
            return name
    for name in CHATS:
        if "chat_id" in CHATS_CONFIG[name]:
            continue
        try:
            r = requests.get(f"{TG}/getChat", params={"chat_id": f"@{name}"}, timeout=10)
            if r.status_code == 200 and r.json()["result"]["id"] == chat_id:
                return name
        except Exception:
            continue
    return None


def run_for_chat(chat_id: int, chat_name: str) -> None:
    """Fetch and post summary for a single chat."""
    yesterday = (datetime.now(LOCAL_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
    log.info("Running summary for @%s date=%s", chat_name, yesterday)
    summary = fetch_summary(api_chat_name(chat_name), yesterday)
    if summary is None:
        log.info("No meaningful summary for @%s", chat_name)
        send_message(chat_id, "No summary available for yesterday.")
        return
    send_message(chat_id, summary)
    log.info("Posted summary to @%s", chat_name)


def run_offers_for_chat(chat_id: int, chat_name: str) -> None:
    """/offers: post the latest weekly offers digest to a chat with weekly_offers enabled."""
    if not CHATS_CONFIG[chat_name].get("weekly_offers"):
        send_message(chat_id, "Weekly offers are not enabled for this chat.")
        return
    today = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    offers = fetch_weekly_offers(api_chat_name(chat_name), today)
    send_message(chat_id, offers or "Подборка офферов за неделю пока не сформирована.")
    log.info("Posted weekly offers to @%s (found=%s)", chat_name, offers is not None)


def post_weekly_offers(chat_id: int, name: str) -> None:
    """Saturday: post the weekly offers digest right after the daily summary."""
    now = datetime.now(LOCAL_TZ)
    if now.weekday() != 5 or not CHATS_CONFIG[name].get("weekly_offers"):
        return
    try:
        offers = fetch_weekly_offers(api_chat_name(name), now.strftime("%Y-%m-%d"))
        if offers is None:
            log.info("No weekly offers digest for @%s, skipping", name)
            return
        send_message(chat_id, offers)
        log.info("Posted weekly offers to @%s", name)
    except Exception:
        log.exception("Failed to post weekly offers to @%s", name)


def run_all() -> None:
    """Scheduled job: post summaries to all chats the bot is in."""
    yesterday = (datetime.now(LOCAL_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
    log.info("Running scheduled summary job for date=%s", yesterday)

    scheduled_chats = [name for name in CHATS if CHATS_CONFIG[name].get("scheduled")]
    log.info("Scheduled chats: %s", scheduled_chats)

    for name in scheduled_chats:
        chat_id = resolve_chat_id(name)
        if chat_id is None:
            log.info("Cannot resolve @%s, skipping", name)
            continue

        try:
            summary = fetch_summary(api_chat_name(name), yesterday)
            if summary is None:
                log.info("No meaningful summary for @%s, skipping", name)
            else:
                send_message(chat_id, summary)
                log.info("Posted summary to @%s", name)
        except Exception:
            log.exception("Failed to process @%s", name)

        post_weekly_offers(chat_id, name)


def delete_message(chat_id: int, message_id: int) -> None:
    """Try to delete a message; logs a warning if it fails."""
    try:
        resp = requests.post(f"{TG}/deleteMessage", json={"chat_id": chat_id, "message_id": message_id}, timeout=10)
        if resp.status_code != 200:
            log.debug("deleteMessage failed for chat_id=%s message_id=%s: %s", chat_id, message_id, resp.text)
    except requests.RequestException as e:
        log.debug("deleteMessage error for chat_id=%s message_id=%s: %s", chat_id, message_id, e)


def is_chat_admin(chat_id: int, user_id: int) -> bool:
    try:
        resp = requests.get(f"{TG}/getChatMember", params={"chat_id": chat_id, "user_id": user_id}, timeout=10)
        if resp.status_code != 200:
            return False
        status = resp.json().get("result", {}).get("status", "")
        return status in ("creator", "administrator")
    except Exception:
        return False


def poll_commands() -> None:
    global last_update_id
    try:
        resp = requests.get(f"{TG}/getUpdates", params={"offset": last_update_id + 1, "timeout": 0}, timeout=10)
        if resp.status_code != 200:
            return
        updates = resp.json().get("result", [])
    except Exception:
        return

    for update in updates:
        last_update_id = update["update_id"]
        msg = update.get("message")
        if not msg:
            continue
        text = msg.get("text", "")
        user_id = msg.get("from", {}).get("id")
        chat_id = msg["chat"]["id"]

        if text.startswith("/summary") or text.startswith("/offers"):
            is_private = msg["chat"]["type"] == "private"
            is_operator = user_id in ADMIN_IDS
            if not is_private and not is_operator and not is_chat_admin(chat_id, user_id):
                delete_message(chat_id, msg["message_id"])
                log.warning("Unauthorized /summary from user_id=%s in chat_id=%s, deleted", user_id, chat_id)
                continue
            chat_name = resolve_chat_name(chat_id)
            if not chat_name:
                send_message(chat_id, "This chat is not in the known list.")
                log.info("/summary in unknown chat_id=%s", chat_id)
                continue
            if text.startswith("/offers"):
                log.info("/offers triggered by user_id=%s in @%s", user_id, chat_name)
                run_offers_for_chat(chat_id, chat_name)
                continue
            log.info("/summary triggered by user_id=%s in @%s", user_id, chat_name)
            run_for_chat(chat_id, chat_name)


if __name__ == "__main__":
    log.info("Scheduling summary job at %s %s daily", SCHEDULE_TIME, SCHEDULE_TZ)
    schedule.every().day.at(SCHEDULE_TIME, SCHEDULE_TZ).do(run_all)

    while True:
        schedule.run_pending()
        poll_commands()
        time.sleep(2)
