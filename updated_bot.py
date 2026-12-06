import os
import re
import json
import logging
import tempfile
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

bot = telebot.TeleBot(BOT_TOKEN, parse_mode=None)
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("filename-gofile-organizer")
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
    """Clean a release filename without truncating useful title/quality metadata."""
    s = (value or "").strip()
    if not s:
        return ""

    # When a full Telegram post is pasted, the filename is its first non-empty line.
    s = next((line.strip() for line in s.splitlines() if line.strip()), "")
    if not s:
        return ""

    # Remove a leading channel handle such as "@SKLink_files :" before cleaning.
    s = re.sub(r"(?i)^\s*@[\w]{2,}\s*[:：|—-]*\s*", "", s)

    # Remove URLs, handles, domains, and common promotional fragments.
    s = URL_RE.sub(" ", s)
    s = re.sub(r"(?i)(?<!\w)@[A-Za-z0-9_]{2,}", " ", s)
    s = re.sub(r"(?i)\bt\.me/[A-Za-z0-9_]+", " ", s)
    s = re.sub(r"(?i)\b(?:https?://)?(?:www\.)?[a-z0-9-]+\.(?:com|in|net|org|xyz|io|co|me)\b", " ", s)
    s = re.sub(
        r"(?i)\b(?:join\s+(?:our\s+)?(?:telegram\s+)?channel|"
        r"subscribe\s+now|watch\s+online|download\s+now|"
        r"click\s+here|free\s+download|follow\s+us)\b",
        " ", s,
    )
    s = re.sub(r"(?i)^\s*(?:uploaded\s+by|shared\s+by|forwarded\s+from)\s*[:\-]?\s*", "", s)

    # Normalize common release labels before removing separators.
    s = s.replace("_", " ")
    s = re.sub(r"(?i)\bTRUE\s+WEB\s*[-_. ]\s*DL\b", "TRUE WEBDLTOKEN", s)
    s = re.sub(r"(?i)\bWEB\s*[-_. ]\s*DL\b", "WEBDLTOKEN", s)
    s = re.sub(r"(?i)\bWEB\s*[-_. ]\s*RIP\b", "WEBRip", s)
    s = re.sub(r"(?i)\bBLU\s*[-_. ]\s*RAY\b", "BluRay", s)
    s = re.sub(r"(?i)\b(360|480|540|576|720|1080|1440|2160)\s*p\b", r"\1p", s)
    s = re.sub(r"(?i)\b(x\s*\.?\s*265)\b", "x265", s)
    s = re.sub(r"(?i)\b(x\s*\.?\s*264)\b", "x264", s)
    s = re.sub(
        r"(?i)\b(hevc|avc|aac|esub|hdr10|dovi|ddp?5?\.?1|atmos)\b",
        lambda m: m.group(0).upper(), s,
    )

    # Remove only a known trailing extension; retain the actual title and metadata.
    s = re.sub(r"(?i)\.(?:mkv|mp4|avi|mov|wmv|m4v|mp3|flac|srt|zip|rar|7z)$", "", s)

    # Apply admin-defined words as literal whole-word/phrase matches.
    if apply_custom:
        for word in custom_words():
            word = str(word).strip()
            if word:
                s = re.sub(
                    r"(?<!\w)" + re.escape(word) + r"(?!\w)",
                    " ", s, flags=re.I,
                )

    # Normalize punctuation while WEB-DL is still protected by its placeholder.
    s = s.replace(".", " ")
    s = re.sub(r"\s*[-|•·]+\s*", " ", s)
    s = s.replace("WEBDLTOKEN", "WEB-DL")
    s = re.sub(r"[^\w\s\[\]\(\)\+\,'&-]", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip(" _-")
    return s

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

def add_message_to_collection(message):
    scope_id = message_scope(message)
    body = message_body(message)
    urls = extract_urls(body)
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
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                log.debug("Live summary is already up to date for scope %s", scope_id)
                return
            log.info("Live summary edit failed; sending a new one: %s", exc)
    sent = bot.send_message(
        chat_id, text, reply_markup=live_keyboard(scope_id),
        disable_web_page_preview=True,
    )
    live_posts[str(scope_id)] = sent.message_id
    save_data()

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
@bot.message_handler(commands=["start", "help"])
def start(message):
    bot.reply_to(
        message,
        "👋 Filename Cleaner & Gofile Auto Collection Bot\n\n"
        "• Filename text அனுப்பினால் clean செய்து தரும்.\n"
        "• /rename — File-க்கு reply செய்து பயன்படுத்தவும்.\n"
        "• /links — collected URLs\n"
        "• /clear — உங்கள் collection clear\n"
        "• Admin: /words, /addword, /delword, /clearwords\n"
        "• Admin: /addchannel, /removechannel\n"
        "• Configured channel-ல் வரும் link posts தானாக collect ஆகும்.",
    )

@bot.message_handler(commands=["rename"])
def rename_reply(message):
    if not message.reply_to_message:
        bot.reply_to(message, "மாற்ற வேண்டிய File message-க்கு Reply செய்து /rename கொடுங்கள்.")
        return
    original = get_media_original_filename(message.reply_to_message)
    if not original:
        bot.reply_to(message, "⚠️ Telegram metadata-வில் Original Filename கிடைக்கவில்லை. File மாற்றப்படவில்லை.")
        return
    cleaned = clean_filename(original)
    if not cleaned or cleaned.casefold() == original.casefold():
        bot.reply_to(message, "ℹ️ Clean செய்ய வேண்டிய மாற்றம் இல்லை. Original File மாற்றப்படவில்லை.")
        return

    target = message.reply_to_message
    caption = cleaned  # Caption only; Telegram file_id re-use means no local download.
    try:
        if getattr(target, "document", None):
            sent = bot.send_document(
                message.chat.id, target.document.file_id, caption=caption,
                reply_to_message_id=message.message_id,
            )
        elif getattr(target, "video", None):
            sent = bot.send_video(
                message.chat.id, target.video.file_id, caption=caption,
                reply_to_message_id=message.message_id,
            )
        elif getattr(target, "audio", None):
            sent = bot.send_audio(
                message.chat.id, target.audio.file_id, caption=caption,
                reply_to_message_id=message.message_id,
            )
        else:
            bot.reply_to(message, "இந்த command Document / Video / Audio file-க்கு மட்டும் வேலை செய்யும்.")
            return
        bot.reply_to(message, "✅ Clean Caption உடன் அதே Telegram File அனுப்பப்பட்டது. உண்மையான Filename மாற்றப்படவில்லை.")
    except Exception:
        log.exception("Rename resend failed")
        bot.reply_to(message, "❌ File-ஐ மீண்டும் அனுப்ப முடியவில்லை. Bot permissions / file access சரிபார்க்கவும்.")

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

    original = get_media_original_filename(message)
    raw = original if original else (message.text or "")
    if raw.strip() and message.content_type == "text":
        bot.reply_to(message, clean_filename(raw))

@bot.channel_post_handler(content_types=["text", "photo", "document", "video", "audio"])
def handle_private_channel_post(message):
    """Only the single configured channel is collected."""
    configured = data.get("channel_id")
    if not configured or int(message.chat.id) != int(configured):
        return
    body = message_body(message)
    if "📥 ALL QUALITY LINKS" in body or not extract_urls(body):
        return
    try:
        scope_id, added, status = add_message_to_collection(message)
        if status == "ok" and added:
            log.info("Collected %s link(s) from configured channel %s", added, message.chat.id)
            publish_or_update_live_post(scope_id, message.chat.id)
    except Exception:
        log.exception("Channel post collection failed")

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
        body = b"OK - Filename Cleaner & Gofile Auto Collection Bot is running"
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
    log.info("Filename Cleaner & Gofile Auto Collection Bot started")
    try:
        bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
    except Exception:
        log.exception("Polling stopped unexpectedly")
        raise
