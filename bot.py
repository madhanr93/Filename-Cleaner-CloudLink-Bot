import os
import re
import logging
from collections import defaultdict
from urllib.parse import urlparse

import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode=None)
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("filename-cloudlink-bot")

# In-memory collection: content is grouped by normalized title/season/episode.
# Note: data resets when the bot restarts or the hosting service sleeps/redeploys.
collections = defaultdict(dict)
user_last_collection = {}


def clean_filename(value: str) -> str:
    """Clean noisy release filenames while preserving useful release metadata."""
    s = (value or "").strip()
    s = re.sub(r"https?://\S+", " ", s, flags=re.I)
    s = re.sub(r"@\w+", " ", s)
    s = re.sub(r"(?i)\b(?:www\.)?[a-z0-9-]+\.(?:com|in|net|org|xyz|io)\b", " ", s)
    s = re.sub(r"(?i)^\s*(?:uploaded\s+by|shared\s+by|forwarded\s+from)\s*[:\-]?\s*", "", s)

    # Remove common channel / release noise without touching meaningful title text.
    s = re.sub(r"(?i)\b(?:telegram|t\.me|join\s+our\s+channel|download\s+now)\b", " ", s)
    s = re.sub(r"(?i)^[\W_]*(?:www\s*)?[\w.-]*@[\w.-]+\s*[-:|]+\s*", "", s)

    # Convert common separators to spaces; keep bracket contents and plus signs.
    s = s.replace("_", " ").replace(".", " ")
    s = re.sub(r"(?i)\b(480|720|1080|2160)\s*p\b", r"\1p", s)
    s = re.sub(r"\s*-\s*", " ", s)
    s = re.sub(r"[|•·]+", " ", s)
    s = re.sub(r"[^\w\s\[\]\(\)\+\-'&,]", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip()

    # Normalize common technical labels.
    replacements = {
        r"\bweb\s*dl\b": "WEB-DL",
        r"\bweb\s* rip\b": "WEBRip",
        r"\bblu\s*ray\b": "BluRay",
        r"\btrue\s*web\s*dl\b": "TRUE WEB-DL",
        r"\buntouched\b": "UNTOUCHED",
        r"\bavc\b": "AVC",
        r"\bhevc\b": "HEVC",
        r"\bx265\b": "x265",
        r"\bx264\b": "x264",
        r"\besub\b": "ESub",
        r"\baac\b": "AAC",
    }
    for pattern, replacement in replacements.items():
        s = re.sub(pattern, replacement, s, flags=re.I)

    # Avoid doubled punctuation/spacing but preserve literal square brackets.
    s = re.sub(r"\[\s*", "[", s)
    s = re.sub(r"\s*\]", "]", s)
    s = re.sub(r"\(\s*", "(", s)
    s = re.sub(r"\s*\)", ")", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def extract_urls(text: str):
    found = re.findall(r"https?://[^\s<>\])}]+", text or "", flags=re.I)
    cleaned = []
    for url in found:
        url = url.rstrip(".,!?;:")
        if url and url not in cleaned:
            cleaned.append(url)
    return cleaned


def quality_rank(text: str) -> int:
    m = re.search(r"(?i)\b(360|480|720|1080|2160)\s*p\b", text or "")
    if not m:
        return 999
    return int(m.group(1))


def content_key(filename: str) -> str:
    s = clean_filename(filename)
    # Keep title + year + season/episode identity; quality is not part of the key.
    s = re.sub(r"(?i)\b(?:360|480|720|1080|2160)p\b", " ", s)
    s = re.sub(r"(?i)\b(?:web-dl|webrip|bluray|blu-ray|hdtv|hdrip|avc|hevc|x264|x265|aac|esub|untouched)\b", " ", s)
    s = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mb|gb)\b", " ", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" -_")
    return s.casefold() or s


def guess_filename(message):
    # Telegram forwarded captions and text are both considered.
    candidates = []
    if getattr(message, "caption", None):
        candidates.append(message.caption)
    if getattr(message, "text", None):
        candidates.append(message.text)
    if getattr(message, "document", None) and message.document.file_name:
        candidates.insert(0, message.document.file_name)
    if getattr(message, "video", None) and message.video.file_name:
        candidates.insert(0, message.video.file_name)

    for candidate in candidates:
        lines = [x.strip() for x in candidate.splitlines() if x.strip()]
        for line in lines:
            if extract_urls(line):
                line = re.sub(r"https?://\S+", " ", line, flags=re.I).strip()
            if line and not re.fullmatch(r"(?i)(?:link|download|click here|gofile)", line):
                return line
    return ""


def make_item_key(name, url):
    # One entry per unique URL; quality ordering happens at display time.
    return url


def add_forwarded_message(message):
    user_id = message.from_user.id
    body = "\n".join(x for x in [getattr(message, "text", "") or "",
                                   getattr(message, "caption", "") or ""] if x)
    urls = extract_urls(body)
    filename = guess_filename(message)
    if not urls:
        return 0, "no_links"
    if not filename:
        filename = "Unknown File"
    cleaned = clean_filename(filename)
    group_key = content_key(cleaned)
    bucket = collections[user_id].setdefault(group_key, {
        "title": cleaned, "items": {}
    })
    added = 0
    for url in urls:
        if url not in bucket["items"]:
            bucket["items"][url] = {
                "url": url,
                "name": cleaned,
                "quality": quality_rank(cleaned)
            }
            added += 1
    user_last_collection[user_id] = True
    return added, "ok"


def sorted_items(user_id):
    result = []
    for bucket in collections[user_id].values():
        result.extend(bucket["items"].values())
    return sorted(result, key=lambda x: (x["quality"], x["name"].casefold(), x["url"]))


def build_summary(user_id):
    groups = collections[user_id]
    if not groups:
        return "இன்னும் links collect ஆகவில்லை. நண்பரின் channel-லிருந்து messages forward செய்து, முடிந்ததும் /done அனுப்புங்கள்."
    parts = []
    for bucket in groups.values():
        items = sorted(bucket["items"].values(),
                       key=lambda x: (x["quality"], x["url"]))
        parts.append(f"📁 {bucket['title']}\n" + "\n".join(
            f"• {x['quality'] if x['quality'] != 999 else 'Quality ?'} — {x['url']}"
            for x in items
        ))
    return "\n\n".join(parts)


def copy_keyboard():
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("📋 Copy Links", callback_data="copy_links"))
    kb.add(InlineKeyboardButton("🗑 Clear Collection", callback_data="clear_collection"))
    return kb


@bot.message_handler(commands=["start", "help"])
def start(message):
    bot.reply_to(
        message,
        "👋 Filename Cleaner & Cloud Link Organizer\n\n"
        "• Filename text அனுப்பினால் clean செய்து தரும்.\n"
        "• நண்பரின் channel message-ஐ இந்த bot-க்கு forward செய்யுங்கள்.\n"
        "• எல்லா messages-ம் forward செய்ததும் /done அனுப்புங்கள்.\n"
        "• /links — எல்லா cloud links\n"
        "• /clear — collection clear\n\n"
        "குறிப்பு: Bot restart ஆனால் memory collection reset ஆகும்."
    )


@bot.message_handler(commands=["done"])
def done(message):
    uid = message.from_user.id
    if not collections[uid]:
        bot.reply_to(message, "Links கிடைக்கவில்லை. Link உள்ள messages-ஐ forward செய்துவிட்டு /done அனுப்புங்கள்.")
        return
    bot.send_message(message.chat.id, build_summary(uid), reply_markup=copy_keyboard(),
                     disable_web_page_preview=True)


@bot.message_handler(commands=["links"])
def links(message):
    uid = message.from_user.id
    items = sorted_items(uid)
    if not items:
        bot.reply_to(message, "இன்னும் links இல்லை.")
        return
    text = "\n".join(x["url"] for x in items)
    bot.send_message(message.chat.id, text, disable_web_page_preview=True)


@bot.message_handler(commands=["clear"])
def clear(message):
    collections.pop(message.from_user.id, None)
    bot.reply_to(message, "Collection clear செய்யப்பட்டது.")


@bot.callback_query_handler(func=lambda call: call.data == "copy_links")
def copy_links_callback(call):
    uid = call.from_user.id
    items = sorted_items(uid)
    if not items:
        bot.answer_callback_query(call.id, "Links இல்லை.")
        return
    # Telegram Bot API cannot write to the user's device clipboard.
    # Sending only URLs in a plain message makes them easy to long-press and copy.
    text = "\n".join(x["url"] for x in items)
    bot.send_message(call.message.chat.id, text, disable_web_page_preview=True)
    bot.answer_callback_query(call.id, "Links list அனுப்பப்பட்டது — long press செய்து copy செய்யுங்கள்.")


@bot.callback_query_handler(func=lambda call: call.data == "clear_collection")
def clear_collection_callback(call):
    collections.pop(call.from_user.id, None)
    bot.answer_callback_query(call.id, "Collection cleared.")
    bot.send_message(call.message.chat.id, "Collection clear செய்யப்பட்டது.")


@bot.message_handler(content_types=["text", "document", "video", "audio"])
def handle_input(message):
    # Commands are handled above.
    if message.content_type == "text" and (message.text or "").startswith("/"):
        return

    # A forwarded message with one or more URLs is collected.
    body = "\n".join(x for x in [getattr(message, "text", "") or "",
                                   getattr(message, "caption", "") or ""] if x)
    if extract_urls(body):
        added, status = add_forwarded_message(message)
        if status == "ok":
            bot.reply_to(message, f"✅ {added} புதிய link(s) collect ஆனது.")
        return

    # Otherwise treat plain text or media filename/caption as filename-cleaning input.
    raw = ""
    if message.content_type == "text":
        raw = message.text or ""
    elif getattr(message, "document", None):
        raw = message.document.file_name or message.caption or ""
    elif getattr(message, "video", None):
        raw = message.video.file_name or message.caption or ""
    elif getattr(message, "audio", None):
        raw = message.audio.file_name or message.caption or ""
    if raw.strip():
        bot.reply_to(message, clean_filename(raw))


if __name__ == "__main__":
    log.info("Filename Cleaner & Cloud Link Organizer Bot started")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
