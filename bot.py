import os
import re
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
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

# In-memory collection grouped by source chat. Render restarts reset this data.
collections = defaultdict(dict)
live_posts = {}  # source_chat_id -> summary message_id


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



def message_scope(message):
    if getattr(message, "from_user", None):
        return message.from_user.id
    return message.chat.id


def extract_size_gb(value):
    m = re.search(r"(?i)\b(\d+(?:\.\d+)?)\s*(GB|GIB|MB|MIB)\b", value or "")
    if not m:
        return None
    amount = float(m.group(1))
    return amount if m.group(2).upper().startswith("G") else amount / 1024.0


def add_message_to_collection(message):
    scope_id = message_scope(message)
    body = "\n".join(x for x in [
        getattr(message, "text", "") or "",
        getattr(message, "caption", "") or ""
    ] if x)
    urls = extract_urls(body)
    if not urls:
        return scope_id, 0, "no_links"

    filename = guess_filename(message)
    if not filename:
        filename = re.sub(r"https?://\S+", " ", body, flags=re.I).strip()
    cleaned = clean_filename(filename or "Unknown File")
    group_key = content_key(cleaned)
    bucket = collections[scope_id].setdefault(group_key, {"title": cleaned, "items": {}})

    added = 0
    for url in urls:
        if url in bucket["items"]:
            continue
        source_line = next((line for line in body.splitlines() if url in line), body)
        metadata = body + " " + cleaned
        bucket["items"][url] = {
            "url": url,
            "name": cleaned,
            "quality": quality_rank(metadata),
            "size_gb": extract_size_gb(metadata)
        }
        added += 1
    return scope_id, added, "ok"


def all_items(scope_id):
    result = []
    for bucket in collections[scope_id].values():
        result.extend(bucket["items"].values())
    return sorted(result, key=lambda x: (x["quality"], x["name"].casefold(), x["url"]))


def build_live_summary(scope_id):
    groups = collections[scope_id]
    if not groups:
        return "இன்னும் cloud links வரவில்லை."
    sections = []
    for bucket in groups.values():
        items = sorted(bucket["items"].values(), key=lambda x: (x["quality"], x["url"]))
        lines = [f"🎬 {bucket['title']}", "", "📥 ALL QUALITY LINKS"]
        for item in items:
            quality = f"{item['quality']}p" if item["quality"] != 999 else "Quality ?"
            size = item.get("size_gb")
            size_text = ""
            if size is not None:
                size_text = f" – {size:.2f}GB" if size >= 1 else f" – {size * 1024:.0f}MB"
            lines.extend([f"{quality}{size_text}", item["url"], ""])
        large = [x for x in items if x.get("size_gb") is not None and x["size_gb"] > 4]
        lines.extend(["━━━━━━━━━━━━━━━━━━", "🔥 4GB+ FILES"])
        if large:
            for item in large:
                quality = f"{item['quality']}p" if item["quality"] != 999 else "Quality ?"
                lines.extend([f"{quality} – {item['size_gb']:.2f}GB", item["url"]])
        else:
            lines.append("இன்னும் 4GB-க்கு மேல் files இல்லை.")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def live_keyboard(scope_id):
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("📋 Copy All Quality Links", callback_data=f"copy_all:{scope_id}"))
    kb.add(InlineKeyboardButton("📋 Copy 4GB+ Links", callback_data=f"copy_large:{scope_id}"))
    return kb


def publish_or_update_live_post(scope_id, chat_id):
    text = build_live_summary(scope_id)
    message_id = live_posts.get(scope_id)
    if message_id:
        try:
            bot.edit_message_text(
                text, chat_id, message_id,
                reply_markup=live_keyboard(scope_id),
                disable_web_page_preview=True
            )
            return
        except Exception as exc:
            log.info("Live summary edit failed; sending a new one: %s", exc)
    sent = bot.send_message(
        chat_id, text, reply_markup=live_keyboard(scope_id),
        disable_web_page_preview=True
    )
    live_posts[scope_id] = sent.message_id


@bot.message_handler(commands=["start", "help"])
def start(message):
    bot.reply_to(
        message,
        "👋 Filename Cleaner & Cloud Link Organizer\\n\\n"
        "• Filename text அனுப்பினால் clean செய்து தரும்.\\n"
        "• Private channel-ல் Admin ஆக add செய்தால் புதிய posts-ஐ live-ஆக collect செய்யும்.\\n"
        "• /links — collected URLs\\n"
        "• /clear — collection clear\\n"
        "• /done இனி தேவையில்லை.\\n\\n"
        "குறிப்பு: Render restart/redeploy ஆனால் memory collection reset ஆகலாம்."
    )



@bot.message_handler(commands=["done"])
def done(message):
    # Backward-compatible only; live collection does not need /done.
    scope_id = message_scope(message)
    bot.send_message(message.chat.id, build_live_summary(scope_id),
                     reply_markup=live_keyboard(scope_id),
                     disable_web_page_preview=True)


@bot.message_handler(commands=["links"])
def links(message):
    items = all_items(message_scope(message))
    if not items:
        bot.reply_to(message, "இன்னும் links இல்லை.")
        return
    bot.send_message(message.chat.id, "\n".join(x["url"] for x in items),
                     disable_web_page_preview=True)


@bot.message_handler(commands=["clear"])
def clear(message):
    scope_id = message_scope(message)
    collections.pop(scope_id, None)
    live_posts.pop(scope_id, None)
    bot.reply_to(message, "Collection clear செய்யப்பட்டது.")


@bot.callback_query_handler(func=lambda call: call.data.startswith("copy_all:") or call.data.startswith("copy_large:"))
def copy_links_callback(call):
    try:
        action, raw_scope = call.data.split(":", 1)
        scope_id = int(raw_scope)
    except (ValueError, AttributeError):
        bot.answer_callback_query(call.id, "Invalid request.")
        return
    items = all_items(scope_id)
    if action == "copy_large":
        items = [x for x in items if x.get("size_gb") is not None and x["size_gb"] > 4]
    if not items:
        bot.answer_callback_query(call.id, "இந்தப் பகுதியில் links இல்லை.")
        return
    # Telegram Bot API cannot directly write to the phone clipboard.
    bot.send_message(call.message.chat.id, "\n".join(x["url"] for x in items),
                     disable_web_page_preview=True)
    bot.answer_callback_query(call.id, "URL list அனுப்பப்பட்டது; long-press செய்து Copy செய்யுங்கள்.")


@bot.message_handler(content_types=["text", "document", "video", "audio"])
def handle_input(message):
    if message.content_type == "text" and (message.text or "").startswith("/"):
        return
    body = "\n".join(x for x in [
        getattr(message, "text", "") or "",
        getattr(message, "caption", "") or ""
    ] if x)
    if extract_urls(body):
        scope_id, added, status = add_message_to_collection(message)
        if status == "ok":
            bot.reply_to(message, f"✅ {added} புதிய link(s) collect ஆனது.")
            publish_or_update_live_post(scope_id, message.chat.id)
        return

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


@bot.channel_post_handler(content_types=["text", "photo", "document", "video", "audio"])
def handle_private_channel_post(message):
    """Automatically collect new posts from channels where this bot is admin."""
    body = "\n".join(x for x in [
        getattr(message, "text", "") or "",
        getattr(message, "caption", "") or ""
    ] if x)
    # Ignore the bot's own generated summary.
    if "📥 ALL QUALITY LINKS" in body or not extract_urls(body):
        return
    scope_id, added, status = add_message_to_collection(message)
    if status == "ok":
        log.info("Collected %s link(s) from channel %s", added, message.chat.id)
        publish_or_update_live_post(scope_id, message.chat.id)


class HealthHandler(BaseHTTPRequestHandler):
    """Minimal HTTP endpoint so Render Free Web Service detects an open port."""

    def do_GET(self):
        if self.path not in ("/", "/health"):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")
            return

        body = b"OK - Filename Cleaner & Cloud Link Organizer Bot is running"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # Keep routine health checks out of the Render logs.
        return


def start_render_web_server():
    # Render injects PORT for Web Services. 10000 is only a local fallback.
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    thread = Thread(target=server.serve_forever, daemon=True, name="render-health-server")
    thread.start()
    log.info("Render health server listening on 0.0.0.0:%s", port)
    return server


if __name__ == "__main__":
    start_render_web_server()
    log.info("Filename Cleaner & Cloud Link Organizer Bot started")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
