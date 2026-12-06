import os
import re
import json
import logging
import tempfile
import time
from pathlib import Path
from threading import Thread, RLock
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required")

ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().lstrip("-").isdigit()
}
DATA_FILE = Path(os.getenv("DATA_FILE", "bot_data.json"))
MAX_TELEGRAM_TEXT = 3900
DELETE_SOURCE_AFTER_COLLECTION = os.getenv(
    "DELETE_SOURCE_AFTER_COLLECTION", "true"
).strip().lower() in {"1", "true", "yes", "on"}

bot = telebot.TeleBot(BOT_TOKEN, parse_mode=None)
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("my-cini-spot")
data_lock = RLock()

# Built-in noise words are deliberately conservative. Admin custom words are
# applied as whole words/phrases and are persisted in JSON.
BUILTIN_REMOVE_WORDS = [
    "download now", "join our channel", "join channel", "watch online",
    "uploaded by", "shared by", "forwarded from", "telegram",
    "t.me", "www.",
]

DEFAULT_DATA = {
    "channel_id": None,
    "custom_remove_words": [],
    "collections": {},
    "live_posts": {},
}

def load_data():
    if not DATA_FILE.exists():
        return json.loads(json.dumps(DEFAULT_DATA))
    try:
        with DATA_FILE.open("r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        result = json.loads(json.dumps(DEFAULT_DATA))
        if isinstance(loaded, dict):
            result.update(loaded)
        if not isinstance(result.get("custom_remove_words"), list):
            result["custom_remove_words"] = []
        if not isinstance(result.get("collections"), dict):
            result["collections"] = {}
        if not isinstance(result.get("live_posts"), dict):
            result["live_posts"] = {}
        return result
    except Exception:
        log.exception("Could not read JSON storage; starting with defaults")
        return json.loads(json.dumps(DEFAULT_DATA))

data = load_data()
# Existing convenient runtime views, backed by persistent JSON.
collections = defaultdict(dict)
for scope, groups in data.get("collections", {}).items():
    if isinstance(groups, dict):
        collections[str(scope)].update(groups)
live_posts = {
    str(key): value for key, value in data.get("live_posts", {}).items()
}

def save_data():
    """Atomic JSON write. Use a Render persistent disk for restart durability."""
    with data_lock:
        data["collections"] = {str(k): v for k, v in collections.items()}
        data["live_posts"] = {str(k): v for k, v in live_posts.items()}
        DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=DATA_FILE.name + ".", suffix=".tmp",
            dir=str(DATA_FILE.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, DATA_FILE)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

def is_admin(user_id):
    return bool(user_id and user_id in ADMIN_IDS)

def private_admin_only(message):
    if getattr(message.chat, "type", None) != "private":
        bot.reply_to(message, "இந்த command-ஐ Bot private chat-ல் மட்டும் பயன்படுத்துங்கள்.")
        return False
    if not is_admin(getattr(message.from_user, "id", None)):
        bot.reply_to(message, "⛔ Admin மட்டும் இந்த command-ஐ பயன்படுத்த முடியும்.")
        return False
    return True

# Per-admin temporary state for /addchannel confirmation.
pending_channel_setup = set()

# ---------------------------------------------------------------------------
# Filename cleaning and metadata extraction
# ---------------------------------------------------------------------------
URL_RE = re.compile(r"https?://[^\s<>\])}]+", re.I)
QUALITY_RE = re.compile(r"(?i)\b(360|480|540|576|720|1080|1440|2160)\s*p\b")

def extract_urls(text):
    found = URL_RE.findall(text or "")
    cleaned = []
    for url in found:
        url = url.rstrip(".,!?;:")
        if url and url not in cleaned:
            cleaned.append(url)
    return cleaned

def custom_words():
    with data_lock:
        return list(data.get("custom_remove_words", []))

def clean_filename(value, apply_custom=True):
    """Clean noisy release names while retaining release metadata."""
    s = (value or "").strip()
    if not s:
        return ""

    # Remove URLs, email-like handles, and common promotional fragments.
    s = URL_RE.sub(" ", s)
    s = re.sub(r"(?i)\b(?:https?://)?(?:www\.)?[a-z0-9-]+\.(?:com|in|net|org|xyz|io|co|me)\b", " ", s)
    s = re.sub(r"(?i)\b(?:@[A-Za-z0-9_]{2,}|t\.me/[A-Za-z0-9_]+)\b", " ", s)
    s = re.sub(
        r"(?i)\b(?:join\s+(?:our\s+)?(?:telegram\s+)?channel|"
        r"subscribe\s+now|watch\s+online|download\s+now|"
        r"click\s+here|free\s+download|follow\s+us)\b",
        " ", s,
    )
    s = re.sub(r"(?i)^\s*(?:uploaded\s+by|shared\s+by|forwarded\s+from)\s*[:\-]?\s*", "", s)

    # Preserve dots inside known release tokens before normalizing punctuation.
    s = s.replace("_", " ")
    s = re.sub(r"(?i)\b(web)\s*[\.\-_ ]?\s*(dl)\b", "WEB-DL", s)
    s = re.sub(r"(?i)\b(web)\s*[\.\-_ ]?\s*(rip)\b", "WEBRip", s)
    s = re.sub(r"(?i)\b(blu)\s*[\.\-_ ]?\s*(ray)\b", "BluRay", s)
    s = re.sub(r"(?i)\b(true)\s+web\s*dl\b", "TRUE WEB-DL", s)
    s = re.sub(r"(?i)\b(480|540|576|720|1080|1440|2160)\s*p\b", r"\1p", s)
    s = re.sub(r"(?i)\b(x\s*\.?\s*265)\b", "x265", s)
    s = re.sub(r"(?i)\b(x\s*\.?\s*264)\b", "x264", s)
    s = re.sub(r"(?i)\b(hevc|avc|aac|esub|hdr10|dovi|ddp?5?\.?1|atmos)\b",
               lambda m: m.group(0).upper(), s)
    # Remove file extension only from the end; it is not useful in a caption.
    s = re.sub(r"(?i)\.(?:mkv|mp4|avi|mov|wmv|m4v|mp3|flac|srt|zip|rar|7z)$", "", s)

    # Apply custom words conservatively as literal whole-word/phrase matches.
    if apply_custom:
        for word in custom_words():
            word = str(word).strip()
            if word:
                s = re.sub(
                    r"(?<!\w)" + re.escape(word) + r"(?!\w)",
                    " ", s, flags=re.I,
                )

    # Remove remaining separator noise without deleting meaningful metadata.
    s = s.replace(".", " ")
    s = re.sub(r"\s*[-|•·]+\s*", " ", s)
    s = re.sub(r"[^\w\s\[\]\(\)\+\,'&]", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip(" _-")
    return s

def clean_caption_text(value):
    """Remove configured noise words while preserving caption labels/format."""
    if not value:
        return ""
    words = list(BUILTIN_REMOVE_WORDS) + custom_words()
    output = []
    for line in str(value).splitlines():
        current = line
        # Don't alter a line that consists only of a download URL.
        if current.strip().startswith(("http://", "https://")):
            output.append(current.strip())
            continue
        for word in sorted({str(w).strip() for w in words if str(w).strip()}, key=len, reverse=True):
            pattern = r"(?<!\w)" + re.escape(word) + r"(?!\w)"
            current = re.sub(pattern, "", current, flags=re.I)
        current = re.sub(r"[ \t]{2,}", " ", current)
        current = re.sub(r"[ \t]+([,:|])", r"\1", current)
        current = re.sub(r"([,:|])[ \t]{2,}", r"\1 ", current)
        current = current.strip(" \t-–|•")
        if current:
            output.append(current)
    result = "\n".join(output).strip()
    return result[:1024]

def quality_rank(text):
    match = QUALITY_RE.search(text or "")
    return int(match.group(1)) if match else 999

def extract_size_gb(value):
    match = re.search(r"(?i)\b(\d+(?:\.\d+)?)\s*(GB|GIB|MB|MIB)\b", value or "")
    if not match:
        return None
    amount = float(match.group(1))
    return amount if match.group(2).upper().startswith("G") else amount / 1024.0

def content_key(filename):
    value = clean_filename(filename)
    # Keep year, language, season and episode; strip only quality/codec/size.
    value = re.sub(r"(?i)\b(?:360|480|540|576|720|1080|1440|2160)p\b", " ", value)
    value = re.sub(
        r"(?i)\b(?:web-dl|webrip|bluray|hdtv|hdrip|avc|hevc|x264|x265|"
        r"aac|esub|hdr10|dovi|atmos)\b", " ", value,
    )
    value = re.sub(r"(?i)\b\d+(?:\.\d+)?\s*(?:mb|gb|mib|gib)\b", " ", value)
    value = re.sub(r"\s+", " ", value).strip(" -_")
    return value.casefold() or "unknown"

def get_media_original_filename(message):
    """Return only Telegram's actual file metadata; never infer from caption."""
    document = getattr(message, "document", None)
    video = getattr(message, "video", None)
    audio = getattr(message, "audio", None)
    candidates = [
        getattr(document, "file_name", None),
        getattr(video, "file_name", None),
        getattr(audio, "file_name", None),
    ]
    for candidate in candidates:
        if candidate and str(candidate).strip():
            name = str(candidate).strip()
            if name.casefold() not in {"file", "document", "video", "audio", "unknown"}:
                return name
    return None

def message_body(message):
    return "\n".join(
        part for part in [
            getattr(message, "text", "") or "",
            getattr(message, "caption", "") or "",
        ] if part
    )

# ---------------------------------------------------------------------------
# Link collection and live summary
# ---------------------------------------------------------------------------
def message_scope(message):
    # Keep private-chat collections separated by user; channel collections by chat.
    if getattr(message.chat, "type", None) == "private" and getattr(message, "from_user", None):
        return str(message.from_user.id)
    return str(message.chat.id)

def add_message_to_collection(message, body_override=None):
    scope_id = message_scope(message)
    original_body = message_body(message)
    body = body_override if body_override is not None else original_body
    # Extract URLs from original content so caption cleaning cannot lose them.
    urls = extract_urls(original_body)
    if not urls:
        return scope_id, 0, "no_links"

    original_name = get_media_original_filename(message)
    if original_name:
        filename = original_name
    else:
        # Link-post text is needed for collection heading; remove URLs first.
        filename = URL_RE.sub(" ", body)
        filename = next((line.strip() for line in filename.splitlines() if line.strip()), "")
    cleaned = clean_filename(filename) or "Unknown File"
    group_key = content_key(cleaned)
    bucket = collections[scope_id].setdefault(
        group_key, {"title": cleaned, "items": {}, "kind": "series" if re.search(
            r"(?i)\b(?:S\d{1,2}E\d{1,3}|Season\s*\d+|Episode\s*\d+)\b", cleaned
        ) else "movie"}
    )

    added = 0
    for url in urls:
        if url in bucket["items"]:
            continue
        metadata = body + " " + cleaned
        bucket["items"][url] = {
            "url": url,
            "name": cleaned,
            "quality": quality_rank(metadata),
            "size_gb": extract_size_gb(metadata),
        }
        added += 1
    if added:
        save_data()
    return scope_id, added, "ok"

def all_items(scope_id):
    result = []
    for bucket in collections[str(scope_id)].values():
        result.extend(bucket.get("items", {}).values())
    return sorted(result, key=lambda item: (
        item.get("quality", 999), item.get("name", "").casefold(), item.get("url", "")
    ))

def build_live_summary(scope_id):
    groups = collections[str(scope_id)]
    if not groups:
        return "இன்னும் cloud links வரவில்லை."
    sections = []
    ordered_groups = sorted(groups.values(), key=lambda b: (
        b.get("kind", "movie"), b.get("title", "").casefold()
    ))
    for kind, label in (("movie", "🎬 MOVIES"), ("series", "📺 WEB SERIES")):
        kind_groups = [b for b in ordered_groups if b.get("kind", "movie") == kind]
        if not kind_groups:
            continue
        sections.append(label)
        for bucket in kind_groups:
            items = sorted(bucket.get("items", {}).values(), key=lambda item: (
                item.get("quality", 999), item.get("url", "")
            ))
            lines = [f"🎞️ {bucket.get('title', 'Unknown File')}", "", "📥 ALL QUALITY LINKS"]
            for item in items:
                quality = f"{item.get('quality')}p" if item.get("quality", 999) != 999 else "Quality ?"
                size = item.get("size_gb")
                size_text = ""
                if size is not None:
                    size_text = f" – {size:.2f}GB" if size >= 1 else f" – {size * 1024:.0f}MB"
                lines.extend([f"{quality}{size_text}", item.get("url", ""), ""])
            large = [
                item for item in items
                if item.get("size_gb") is not None and item["size_gb"] > 4
            ]
            lines.extend(["━━━━━━━━━━━━━━━━━━", "🔥 4GB+ FILES"])
            if large:
                for item in large:
                    quality = f"{item.get('quality')}p" if item.get("quality", 999) != 999 else "Quality ?"
                    lines.extend([f"{quality} – {item['size_gb']:.2f}GB", item.get("url", "")])
            else:
                lines.append("இன்னும் 4GB-க்கு மேல் files இல்லை.")
            sections.append("\n".join(lines))
    result = "\n\n".join(sections)
    if len(result) > MAX_TELEGRAM_TEXT:
        result = result[:MAX_TELEGRAM_TEXT - 80] + "\n\n…Summary நீளமாக உள்ளது. /links மூலம் எல்லா URLs-ஐப் பெறுங்கள்."
    return result

def live_keyboard(scope_id):
    keyboard = InlineKeyboardMarkup()
    keyboard.add(InlineKeyboardButton(
        "📋 Copy All Quality Links", callback_data=f"copy_all:{scope_id}"
    ))
    keyboard.add(InlineKeyboardButton(
        "📋 Copy 4GB+ Links", callback_data=f"copy_large:{scope_id}"
    ))
    return keyboard

def publish_or_update_live_post(scope_id, chat_id):
    text = build_live_summary(scope_id)
    message_id = live_posts.get(str(scope_id))
    if message_id:
        try:
            bot.edit_message_text(
                text, chat_id, int(message_id),
                reply_markup=live_keyboard(scope_id),
                disable_web_page_preview=True,
            )
            return True
        except Exception as exc:
            log.info("Live summary edit failed; sending a new one: %s", exc)
    sent = bot.send_message(
        chat_id, text, reply_markup=live_keyboard(scope_id),
        disable_web_page_preview=True,
    )
    live_posts[str(scope_id)] = sent.message_id
    save_data()
    return True

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
@bot.message_handler(commands=["start", "help"])
def start(message):
    bot.reply_to(
        message,
        "👋 Filename Cleaner & Automatic Link Collection Bot\n\n"
        "• Filename text அனுப்பினால் clean செய்து தரும்.\n"
        "• /caption — Reply செய்த Channel media caption-ஐ clean செய்யவும்.\n"
        "• Bulk Caption Clean — Configured Channel-ல் பல Files/Album வந்தால் தானாக clean ஆகும்.\n"
        "• /links — collected URLs\n"
        "• /clear — உங்கள் collection clear\n"
        "• Admin: /words, /addword, /delword, /clearwords\n"
        "• Admin: /addchannel, /removechannel\n"
        "• Configured channel-ல் வரும் link posts தானாக collect ஆகும்.",
    )

@bot.message_handler(commands=["caption", "rename"])
def rename_reply(message):
    """Edit caption only; never re-upload or rename the underlying file."""
    target = getattr(message, "reply_to_message", None)
    if not target:
        bot.reply_to(message, "Caption மாற்ற வேண்டிய Channel File message-க்கு Reply செய்து /caption கொடுங்கள்.")
        return
    if not getattr(target, "caption", None):
        bot.reply_to(message, "இந்த File-ல் Caption இல்லை. Caption உள்ள Media-க்கு மட்டும் edit செய்ய முடியும்.")
        return
    cleaned = clean_caption_text(target.caption)
    if not cleaned or cleaned == target.caption:
        bot.reply_to(message, "ℹ️ Caption-ல் மாற்றம் தேவையில்லை.")
        return
    try:
        bot.edit_message_caption(
            chat_id=target.chat.id,
            message_id=target.message_id,
            caption=cleaned,
        )
        bot.reply_to(message, "✅ Caption மட்டும் மாற்றப்பட்டது. Original File / Filename மாற்றப்படவில்லை.")
    except Exception as exc:
        log.exception("Caption edit failed")
        bot.reply_to(
            message,
            "❌ Telegram இந்த Message-ன் Caption-ஐ Edit செய்ய அனுமதிக்கவில்லை.\n"
            "Channel-ல் Bot-க்கு Edit Messages permission இருக்க வேண்டும்; Bot-ஆல் edit செய்யக்கூடிய message ஆகவும் இருக்க வேண்டும்.\n"
            f"Details: {exc}",
        )

@bot.message_handler(commands=["words"])
def show_words(message):
    if not private_admin_only(message):
        return
    words = custom_words()
    bot.reply_to(message, "🧹 Custom Remove Words:\n" + ("\n".join(f"• {w}" for w in words) if words else "எதுவும் சேர்க்கப்படவில்லை."))

@bot.message_handler(commands=["addword"])
def add_word(message):
    if not private_admin_only(message):
        return
    word = (message.text or "").partition(" ")[2].strip()
    if not word:
        bot.reply_to(message, "பயன்பாடு: /addword unwantedword")
        return
    if len(word) > 80 or "\n" in word:
        bot.reply_to(message, "ஒரு வார்த்தை அல்லது குறுகிய phrase மட்டும் கொடுக்கவும் (அதிகபட்சம் 80 எழுத்துகள்).")
        return
    with data_lock:
        words = data.setdefault("custom_remove_words", [])
        if any(str(item).casefold() == word.casefold() for item in words):
            bot.reply_to(message, "இந்த word ஏற்கனவே உள்ளது.")
            return
        words.append(word)
        save_data()
    bot.reply_to(message, f"✅ '{word}' சேர்க்கப்பட்டது.")

@bot.message_handler(commands=["delword"])
def delete_word(message):
    if not private_admin_only(message):
        return
    word = (message.text or "").partition(" ")[2].strip()
    if not word:
        bot.reply_to(message, "பயன்பாடு: /delword unwantedword")
        return
    with data_lock:
        words = data.setdefault("custom_remove_words", [])
        remaining = [item for item in words if str(item).casefold() != word.casefold()]
        if len(remaining) == len(words):
            bot.reply_to(message, "அந்த word பட்டியலில் இல்லை.")
            return
        data["custom_remove_words"] = remaining
        save_data()
    bot.reply_to(message, f"✅ '{word}' நீக்கப்பட்டது.")

@bot.message_handler(commands=["clearwords"])
def clear_words(message):
    if not private_admin_only(message):
        return
    with data_lock:
        data["custom_remove_words"] = []
        save_data()
    bot.reply_to(message, "✅ Custom Remove Words மட்டும் clear செய்யப்பட்டது.")

@bot.message_handler(commands=["addchannel"])
def add_channel(message):
    if not private_admin_only(message):
        return
    pending_channel_setup.add(message.from_user.id)
    bot.reply_to(message, "Enable செய்ய வேண்டிய Channel ID-ஐ அனுப்புங்கள்.\nஉதாரணம்: -1001234567890\nBot அந்த Channel-ல் Admin ஆக இருக்க வேண்டும்.")

@bot.message_handler(commands=["removechannel"])
def remove_channel(message):
    if not private_admin_only(message):
        return
    with data_lock:
        data["channel_id"] = None
        save_data()
    bot.reply_to(message, "✅ Configured Channel நீக்கப்பட்டது. இனி எந்த Channel-யும் collect செய்யாது.")

def validate_and_save_channel(message):
    user_id = message.from_user.id
    raw = (message.text or "").strip()
    if not re.fullmatch(r"-100\d{6,}", raw):
        bot.reply_to(message, "❌ தவறான Channel ID. -100 என்று தொடங்கும் numeric Channel ID அனுப்புங்கள்.")
        return
    channel_id = int(raw)
    try:
        chat = bot.get_chat(channel_id)
        if getattr(chat, "type", None) != "channel":
            bot.reply_to(message, "❌ இந்த ID Telegram Channel அல்ல.")
            return
        bot_member = bot.get_chat_member(channel_id, bot.get_me().id)
        if getattr(bot_member, "status", None) != "administrator":
            bot.reply_to(message, "❌ Bot இந்த Channel-ல் Admin இல்லை. முதலில் Admin ஆக add செய்யுங்கள்.")
            return
        if getattr(bot_member, "can_post_messages", True) is False:
            bot.reply_to(message, "❌ Bot-க்கு Post Messages permission இல்லை.")
            return
        if DELETE_SOURCE_AFTER_COLLECTION and getattr(bot_member, "can_delete_messages", False) is False:
            log.warning(
                "Bot lacks can_delete_messages in channel %s; collection will work, but auto-delete may fail",
                channel_id
            )
        if getattr(bot_member, "can_edit_messages", True) is False:
            bot.reply_to(message, "❌ Caption auto-edit செய்ய Bot-க்கு Edit Messages permission தேவை. அந்த permission கொடுத்து மீண்டும் முயற்சிக்கவும்.")
            return
        with data_lock:
            data["channel_id"] = channel_id
            save_data()
        pending_channel_setup.discard(user_id)
        bot.reply_to(message, f"✅ இந்த Channel மட்டும் Enable செய்யப்பட்டது.\nChannel: {getattr(chat, 'title', 'Channel')}\nID: {channel_id}")
    except Exception as exc:
        log.exception("Channel validation failed")
        bot.reply_to(message, f"❌ Channel சரிபார்க்க முடியவில்லை: {exc}\nChannel ID மற்றும் Bot Admin permission சரிபார்க்கவும்.")

@bot.message_handler(commands=["done"])
def done(message):
    # Backward-compatible legacy command; live collection does not require it.
    scope_id = message_scope(message)
    bot.send_message(
        message.chat.id, build_live_summary(scope_id),
        reply_markup=live_keyboard(scope_id),
        disable_web_page_preview=True,
    )

@bot.message_handler(commands=["links"])
def links(message):
    items = all_items(message_scope(message))
    if not items:
        bot.reply_to(message, "இன்னும் links இல்லை.")
        return
    text = "\n".join(item["url"] for item in items)
    for offset in range(0, len(text), MAX_TELEGRAM_TEXT):
        bot.send_message(message.chat.id, text[offset:offset + MAX_TELEGRAM_TEXT], disable_web_page_preview=True)

@bot.message_handler(commands=["clear"])
def clear(message):
    scope_id = message_scope(message)
    collections.pop(str(scope_id), None)
    live_posts.pop(str(scope_id), None)
    save_data()
    bot.reply_to(message, "Collection clear செய்யப்பட்டது.")

@bot.callback_query_handler(func=lambda call: call.data.startswith("copy_all:") or call.data.startswith("copy_large:"))
def copy_links_callback(call):
    try:
        action, raw_scope = call.data.split(":", 1)
        scope_id = str(int(raw_scope))
    except (ValueError, AttributeError):
        bot.answer_callback_query(call.id, "Invalid request.")
        return
    items = all_items(scope_id)
    if action == "copy_large":
        items = [item for item in items if item.get("size_gb") is not None and item["size_gb"] > 4]
    if not items:
        bot.answer_callback_query(call.id, "இந்தப் பகுதியில் links இல்லை.")
        return
    text = "\n".join(item["url"] for item in items)
    for offset in range(0, len(text), MAX_TELEGRAM_TEXT):
        bot.send_message(call.message.chat.id, text[offset:offset + MAX_TELEGRAM_TEXT], disable_web_page_preview=True)
    bot.answer_callback_query(call.id, "URL list அனுப்பப்பட்டது; long-press செய்து Copy செய்யுங்கள்.")

# ---------------------------------------------------------------------------
# Incoming messages: admin setup, cleaner, and private-chat collection
# ---------------------------------------------------------------------------
@bot.message_handler(content_types=["text", "document", "video", "audio"])
def handle_input(message):
    # Consume the next plain-text reply after an admin starts /addchannel.
    if (
        message.content_type == "text"
        and getattr(message.chat, "type", None) == "private"
        and message.from_user
        and message.from_user.id in pending_channel_setup
        and not (message.text or "").startswith("/")
    ):
        pending_channel_setup.discard(message.from_user.id)
        validate_and_save_channel(message)
        return

    if message.content_type == "text" and (message.text or "").startswith("/"):
        return

    # Link collection in private bot chat remains available as in the original.
    body = message_body(message)
    if extract_urls(body):
        scope_id, added, status = add_message_to_collection(message)
        if status == "ok":
            bot.reply_to(message, f"✅ {added} புதிய link(s) collect ஆனது.")
            try:
                publish_or_update_live_post(scope_id, message.chat.id)
            except Exception:
                log.exception("Could not publish private-chat summary")
        return

    # Debug Telegram's Video metadata so we can verify whether Telegram
    # actually sends the original filename when the user uses "Send as Video".
    if getattr(message, "video", None):
        video = message.video
        log.info(
            "VIDEO DEBUG | file_name=%r | mime_type=%r | file_size=%r | duration=%r",
            getattr(video, "file_name", None),
            getattr(video, "mime_type", None),
            getattr(video, "file_size", None),
            getattr(video, "duration", None),
        )

    original = get_media_original_filename(message)
    raw = original if original else (message.text or "")
    if raw.strip() and message.content_type == "text":
        bot.reply_to(message, clean_filename(raw))

@bot.channel_post_handler(content_types=["text", "photo", "document", "video", "audio"])
def handle_private_channel_post(message):
    """Collect from the configured channel; delete source media only after publish."""
    configured = data.get("channel_id")
    if not configured or int(message.chat.id) != int(configured):
        return

    body = message_body(message)
    has_media = any(
        getattr(message, kind, None)
        for kind in ("photo", "document", "video", "audio")
    )
    original_caption = getattr(message, "caption", None) or ""
    original_urls = extract_urls(body)

    # Existing automatic caption cleaning remains active.
    cleaned_caption = clean_caption_text(original_caption) if original_caption else ""
    if has_media and original_caption and cleaned_caption and cleaned_caption != original_caption:
        try:
            bot.edit_message_caption(
                chat_id=message.chat.id,
                message_id=message.message_id,
                caption=cleaned_caption,
            )
            log.info("Caption cleaned in channel post %s", message.message_id)
        except Exception:
            log.exception("Could not edit media caption in configured channel")

    # Never process/delete the bot's own live collection summary.
    if "📥 ALL QUALITY LINKS" in body:
        return
    if not original_urls:
        return

    # A source media message is eligible only if it has BOTH caption and URL.
    should_consider_delete = (
        DELETE_SOURCE_AFTER_COLLECTION
        and has_media
        and bool(original_caption.strip())
        and bool(original_urls)
    )

    collection_body = body
    if original_caption and cleaned_caption:
        collection_body = body.replace(original_caption, cleaned_caption, 1)

    try:
        scope_id, added, status = add_message_to_collection(
            message, body_override=collection_body
        )
        if status != "ok":
            log.warning(
                "Collection skipped for channel message %s: status=%s",
                message.message_id, status
            )
            return

        log.info(
            "Collected %s new link(s) from configured channel %s (message %s)",
            added, message.chat.id, message.message_id
        )

        # True means Telegram confirmed that the summary was edited or sent.
        published = publish_or_update_live_post(scope_id, message.chat.id)
        if not published:
            log.error(
                "Live collection was not confirmed; keeping source message %s",
                message.message_id
            )
            return

        if should_consider_delete:
            # Telegram Bot API generally permits deletion only within 48 hours.
            # Skip the API call when the source message is already too old.
            message_date = getattr(message, "date", None)
            if message_date:
                try:
                    age_seconds = time.time() - int(message_date)
                except (TypeError, ValueError):
                    age_seconds = None
            else:
                age_seconds = None

            if age_seconds is not None and age_seconds >= 48 * 60 * 60:
                log.warning(
                    "Source media message %s is older than Telegram's 48-hour "
                    "delete limit; keeping source message",
                    message.message_id
                )
            else:
                try:
                    bot.delete_message(
                        chat_id=message.chat.id,
                        message_id=message.message_id,
                    )
                    log.info(
                        "Deleted source media message %s after collection publish",
                        message.message_id
                    )
                except Exception:
                    # Includes missing can_delete_messages permission and other
                    # Telegram API restrictions. Do not crash the polling bot.
                    log.exception(
                        "Could not delete source media message %s in channel %s; "
                        "collection remains published",
                        message.message_id, message.chat.id
                    )
    except Exception:
        # Any collection or summary publishing failure leaves the original intact.
        log.exception(
            "Channel post collection/publish failed; source message %s retained",
            message.message_id
        )

# ---------------------------------------------------------------------------
# Render health endpoint
# ---------------------------------------------------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/health"):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")
            return
        body = b"OK - My Cini Spot Telegram bot is running"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return

def start_render_web_server():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    Thread(target=server.serve_forever, daemon=True, name="render-health-server").start()
    log.info("Render health server listening on 0.0.0.0:%s", port)
    return server

if __name__ == "__main__":
    start_render_web_server()
    log.info("My Cini Spot Telegram bot started; source auto-delete=%s", DELETE_SOURCE_AFTER_COLLECTION)
    try:
        bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
    except Exception:
        log.exception("Polling stopped unexpectedly")
        raise
