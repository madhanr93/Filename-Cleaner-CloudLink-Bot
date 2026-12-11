import os
import re
import json
import logging
import tempfile
import time
import signal
import subprocess
from threading import Event
from pathlib import Path
from threading import Thread, RLock
from collections import defaultdict
from queue import Queue, Empty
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
# Delete the original configured-channel media post only after its links have
# been saved and the live summary has been successfully published/updated.
DELETE_SOURCE_AFTER_COLLECTION = os.getenv("DELETE_SOURCE_AFTER_COLLECTION", "true").strip().lower() in {"1", "true", "yes", "on"}
# Render zero-downtime deploys may briefly run old and new instances together.
# Render normally sends SIGTERM to the old instance after its deploy grace
# period; keep the new instance healthy but do not start Telegram polling yet.
RENDER_POLLING_START_DELAY = max(65, int(os.getenv("RENDER_POLLING_START_DELAY", "75")))
shutdown_event = Event()

bot = telebot.TeleBot(BOT_TOKEN, parse_mode=None)
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("filename-gofile-organizer")
data_lock = RLock()
channel1_queue = Queue(maxsize=500)
channel1_queue_lock = RLock()
channel1_queued_ids = set()
CHANNEL1_QUEUE_DELAY = max(0.5, float(os.getenv("CHANNEL1_QUEUE_DELAY", "1.0")))

# Built-in noise words are deliberately conservative. Admin custom words are
# applied as whole words/phrases and are persisted in JSON.
BUILTIN_REMOVE_WORDS = [
    "download now", "join our channel", "join channel", "watch online",
    "uploaded by", "shared by", "forwarded from", "telegram",
    "t.me", "www.",
]

DEFAULT_DATA = {
    # The three workflows are independently configurable by private admin commands.
    "channel_ids": {
        "gofile": -1003701760731,
        "caption": -1003809972498,
        "hidden_name": -1003759240217,
    },
    "channel_id": None,  # legacy setting retained for backward compatibility
    "custom_remove_words": [],
    "collections": {},
    "live_posts": {},
    "channel1_sticker_id": None,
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
        if not isinstance(result.get("channel_ids"), dict):
            result["channel_ids"] = dict(DEFAULT_DATA["channel_ids"])
        else:
            defaults = dict(DEFAULT_DATA["channel_ids"])
            defaults.update(result["channel_ids"])
            result["channel_ids"] = defaults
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

# Per-admin temporary states for setup commands.
pending_channel_setup = set()
pending_sticker_setup = set()

# ---------------------------------------------------------------------------
# Filename cleaning and metadata extraction
# ---------------------------------------------------------------------------
URL_RE = re.compile(r"https?://[^\s<>\])}]+", re.I)
QUALITY_RE = re.compile(r"(?i)\b(360|480|540|576|720|1080|1440|2160)\s*p\b|\b4k\b")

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
    if not match:
        return 999
    return 2160 if match.group(0).casefold() == "4k" else int(match.group(1))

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
                item.get("quality", 999), item.get("name", "").casefold(), item.get("url", "")
            ))
            lines = [f"🎞️ {bucket.get('title', 'Unknown File')}", "", "📥 ALL QUALITY LINKS"]
            for item in items:
                quality = f"{item.get('quality')}p" if item.get("quality", 999) != 999 else "Quality ?"
                size = item.get("size_gb")
                size_text = ""
                if size is not None:
                    size_text = f" ({size:.2f}GB)" if size >= 1 else f" ({size * 1024:.0f}MB)"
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
            log.info("Live summary edit failed; sending a new one: %s", exc)
    sent = bot.send_message(
        chat_id, text, reply_markup=live_keyboard(scope_id),
        disable_web_page_preview=True,
    )
    live_posts[str(scope_id)] = sent.message_id
    save_data()

# ---------------------------------------------------------------------------
# Three channel workflows
# ---------------------------------------------------------------------------
CHANNEL_KEYS = {
    "1": "gofile",
    "2": "caption",
    "3": "hidden_name",
}
CHANNEL_LABELS = {
    "gofile": "Channel 1 - Automatic Cloud Link Organizer",
    "caption": "Movie / Web Series Caption Format",
    "hidden_name": "Hidden Original Filename -> Caption",
}


def current_channel_id(key):
    ids = data.get("channel_ids", {})
    return ids.get(key)


def clean_release_caption(value):
    """Extract and normalize a release filename from varied forwarded captions."""
    raw = (value or "").strip()
    if not raw:
        return ""

    # Captions often contain a filename followed by download links and promo text.
    # Prefer the line that actually contains a supported media extension.
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    extension_pattern = re.compile(r"(?i)\.(mkv|mp4|avi|mov|wmv|m4v)\b")
    filename_line = next((line for line in lines if extension_pattern.search(line)), raw)
    s = filename_line

    s = URL_RE.sub(" ", s)
    s = re.sub(r"(?i)\b(?:https?://)?(?:www\.)?[a-z0-9-]+\.(?:com|in|net|org|xyz|io|co|me)\b", " ", s)
    s = re.sub(r"(?i)@[A-Za-z0-9_]{2,}", " ", s)
    s = re.sub(
        r"(?i)\b(?:uploaded\s+by|shared\s+by|forwarded\s+from|join\s+(?:(?:our|now)\s+)?(?:channel|now)?|join\s+telegram|subscribe\s+now|download\s+now|watch\s+online|click\s+here|follow\s+us|best\s+experience)\b",
        " ", s,
    )
    # Remove common promo / download labels even when the emoji differs.
    s = re.sub(r"(?im)^\s*(?:🔥|📢|📥|👇|➡️|⚡|💢|🍿|🤝|channel\s*:|admin\s*:|main\s+channel\s*:|office(?:/backup)?\s*:|sony\s+vizha\s*:).*?$", " ", s)

    s = s.replace("_", " ")
    ext_match = re.search(r"(?i)\.(mkv|mp4|avi|mov|wmv|m4v)\s*$", s)
    extension = "." + ext_match.group(1).lower() if ext_match else ""
    if ext_match:
        s = s[:ext_match.start()]

    # Repair occasional split words such as "A ccordion" without merging
    # ordinary title words such as "A Silent Voice".
    s = re.sub(r"\b([A-Z])\s+([a-z]{3,})\b", lambda m: m.group(1) + m.group(2), s)

    s = re.sub(r"(?i)\btrue\s*[._ -]*\s*web\s*[._ -]*\s*dl\b", "TRUE WEB-DL", s)
    s = re.sub(r"(?i)\bweb\s*[._ -]*\s*dl\b", "WEB-DL", s)
    s = re.sub(r"(?i)\bweb\s*[._ -]*\s*rip\b", "WEBRip", s)
    s = re.sub(r"(?i)\bblu\s*[._ -]*\s*ray\b", "BluRay", s)
    s = re.sub(r"(?i)\b(\d{3,4})\s*p\b", r"\1p", s)

    # Normalize episode tokens before dots are converted to separators.
    s = re.sub(
        r"(?i)\bS\s*(\d{1,2})[\s._-]*E\s*(\d{1,3})\b",
        lambda m: f"S{int(m.group(1)):02d} E{int(m.group(2)):02d}", s,
    )
    s = re.sub(
        r"(?i)\bSeason\s*(\d{1,2})[\s._-]*Episode\s*(\d{1,3})\b",
        lambda m: f"S{int(m.group(1)):02d} E{int(m.group(2)):02d}", s,
    )

    # Preserve meaningful hyphens and decimal audio values while spacing separators.
    protected = {}
    for index, token in enumerate(("TRUE WEB-DL", "WEB-DL", "BD-Rip", "WEBRip", "BluRay")):
        placeholder = f"ZZTOKEN{index}ZZ"
        pattern = re.compile(re.escape(token), re.I)
        if pattern.search(s):
            s = pattern.sub(placeholder, s)
            protected[placeholder] = token
    decimals = {}
    def keep_decimal(match):
        key = f"ZZDECIMAL{len(decimals)}ZZ"
        decimals[key] = match.group(0)
        return key
    s = re.sub(r"(?<=\d)\.(?=\d)(?!\d{3,4}\s*p\b)", keep_decimal, s)
    s = s.replace(".", " ")
    for placeholder, decimal in decimals.items():
        s = s.replace(placeholder, decimal)
    s = re.sub(r"\s*[-|•·]+\s*", " - ", s)
    for placeholder, token in protected.items():
        s = s.replace(placeholder, token)
    s = re.sub(r"\s+", " ", s).strip(" -_|:;")
    s = re.sub(r"\s*\(\s*", " (", s)
    s = re.sub(r"\s*\)\s*", ") ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if extension:
        s += extension
    return s[:1024]


def extract_hidden_video_title(message):
    """Try embedded video metadata tags if Telegram did not expose a filename.

    Telegram's Bot API often omits the original filename for messages sent as
    Video. This fallback reads embedded title/description tags with ffprobe.
    It cannot recover a filename that is not present in the uploaded media.
    """
    video = getattr(message, "video", None)
    media = video or getattr(message, "document", None)
    file_id = getattr(media, "file_id", None) if media else None
    if not file_id:
        return None
    try:
        info = bot.get_file(file_id)
        # Avoid attempting very large downloads through Telegram's Bot API.
        if getattr(info, "file_size", 0) and info.file_size > 20 * 1024 * 1024:
            log.info("Skip embedded metadata read: media exceeds Bot API download limit")
            return None
        payload = bot.download_file(info.file_path)
        suffix = Path(getattr(info, "file_path", "video.bin")).suffix or ".bin"
        with tempfile.NamedTemporaryFile(suffix=suffix) as temp:
            temp.write(payload)
            temp.flush()
            result = subprocess.run(
                ["ffprobe", "-v", "quiet", "-show_entries",
                 "format_tags=title,filename,description,comment",
                 "-of", "json", temp.name],
                capture_output=True, text=True, timeout=15, check=False,
            )
        if result.returncode != 0:
            return None
        parsed = json.loads(result.stdout or "{}")
        tags = parsed.get("format", {}).get("tags", {})
        for key in ("title", "filename", "description", "comment"):
            value = tags.get(key) or tags.get(key.upper())
            if value and str(value).strip():
                candidate = str(value).strip()
                candidate = re.sub(r"(?i)\.(?:mkv|mp4|avi|mov|wmv|m4v)$", "", candidate)
                if len(candidate) > 3 and candidate.casefold() not in {"video", "unknown", "file"}:
                    return candidate
    except FileNotFoundError:
        log.warning("ffprobe is not installed; cannot inspect hidden video metadata")
    except Exception:
        log.exception("Could not inspect embedded video filename metadata")
    return None


def channel1_identity_parts(filename):
    """Build a conservative identity: movie title+year, or series title+year+season.

    Quality, episode, language, audio and release-source labels are item metadata,
    not identity. This prevents a language/quality variation from splitting a show.
    """
    raw = str(filename or "").strip()
    raw = re.sub(r"(?i)^\s*🎬\s*", "", raw)
    raw = re.sub(r"(?i)^\s*EDITING\s+AREA\s*:?\s*", "", raw)

    # Capture season before stripping episode information.
    season_match = re.search(r"(?i)\bS\s*(\d{1,2})\b|\bSEASON\s*(\d{1,2})\b", raw)
    season = int(next((g for g in season_match.groups() if g), 0)) if season_match else 0
    is_series = bool(season_match or re.search(
        r"(?i)\b(?:EP(?:ISODE)?\s*\d{1,3}|S\d{1,2}\s*E\d{1,3})\b", raw
    ))

    # Remove language lists in brackets, but keep ordinary title words.
    language_words = r"Tamil|Telugu|Malayalam|Kannada|Hindi|English|Korean|Japanese|Chinese|Arabic|Bengali|Marathi|Punjabi|Gujarati|Spanish|French|German|Thai|Indonesian|Vietnamese|Tam|Tel|Mal|Kan|Hin|Kor|Eng"
    raw = re.sub(r"(?i)\[[^\]]*(?:" + language_words + r")[^\]]*\]", " ", raw)
    raw = re.sub(r"(?i)\([^)]*(?:" + language_words + r")[^)]*\)", " ", raw)
    # Language labels outside brackets are release metadata when placed before
    # common quality/source tags (e.g. "S01 Tamil TRUE WEB DL").
    raw = re.sub(
        r"(?i)\b(?:" + language_words + r")\b(?=\s*(?:TRUE\s+)?(?:WEB|HQ|HD|PRE\s*[-_. ]?DVD|(?:360|480|540|576|720|1080|1440|2160)\s*p)\b)",
        " ", raw,
    )

    # Strip audio/technical/release descriptors, but retain title, year and season.
    raw = re.sub(r"(?i)\([^)]*(?:DDP?|DD\s*\+|Kbps|AAC|AC3|EAC3|DTS|\b(?:2[ ._]0|5[ ._]1|7[ ._]1)\b)[^)]*\)", " ", raw)
    raw = re.sub(r"(?i)\bDD\s*\+?\s*5[ ._]?1\b|\b\d{2,4}\s*Kbps\b|\b(?:AAC|AC3|EAC3|DTS|DDP?)\b", " ", raw)
    # Quality/source tags are link metadata, never part of the movie identity.
    raw = re.sub(r"(?i)\b(?:360|480|540|576|720|1080|1440|2160)\s*p\b|\b4k\b", " ", raw)
    raw = re.sub(r"(?i)\b(?:TRUE\s+)?WEB\s*[-_. ]?DL\b|\bWEB\s*[-_. ]?RIP\b|\bBLU\s*[-_. ]?RAY\b|\bBD\s*[-_. ]?RIP\b|\bBR\s*[-_. ]?RIP\b|\bHDRIP\b|\bHDTV\b|\bPRE\s*[-_. ]?DVD\b", " ", raw)
    raw = re.sub(r"(?i)\b(?:SDR|HDR10|HDR|HQ|HD|x264|x265|H264|H265|HEVC|AVC|DOVI|ATMOS|ESUB)\b", " ", raw)
    raw = re.sub(r"(?i)\b\d+(?:\.\d+)?\s*(?:MB|GB|MIB|GIB)\b", " ", raw)

    # Remove episode labels/ranges; episode remains attached to each link below.
    raw = re.sub(r"(?i)\bS\s*\d{1,2}\s*E\s*\d{1,3}\b", " ", raw)
    raw = re.sub(r"(?i)\b(?:EP|EPISODE)\s*\(\s*\d{1,3}\s+\d{1,3}\s*\)", " ", raw)
    raw = re.sub(r"(?i)\b(?:EP|EPISODE|E)\s*\(?\s*\d{1,3}(?:\s*[-–]\s*\d{1,3})?\s*\)?", " ", raw)
    raw = re.sub(r"(?i)\bSEASON\s*\d{1,2}\b", " ", raw)
    # Remove stray audio-track suffixes only when audio metadata was present.
    if re.search(r"(?i)DDP?|Kbps|AAC|AC3|EAC3|DTS|WEB\s*[-_. ]?DL|WEB\s*[-_. ]?RIP", filename or ""):
        raw = re.sub(r"\s+\d{1,2}\s*$", "", raw)

    title = clean_filename(raw) or "Unknown File"
    # Repair unmatched brackets left behind when a release title ends in a year.
    if title.count("(") > title.count(")"):
        title = title.replace("(", "")
    if title.count("[") > title.count("]"):
        title = title.replace("[", "")
    # Preserve year exactly; normalize punctuation/case only for matching.
    title = re.sub(r"\s+", " ", title).strip(" -_()[]")
    title = re.sub(r"\s*\((19\d{2}|20\d{2})$", r" \1", title)
    year = re.search(r"\b(19\d{2}|20\d{2})\b", title)
    year_text = year.group(1) if year else ""
    season_text = f"S{season:02d}" if is_series and season else ("S00" if is_series else "")
    identity = re.sub(r"[^a-z0-9]+", " ", title.casefold()).strip()
    identity = re.sub(r"\s+", " ", identity)
    return title or "Unknown File", identity, year_text, season_text, is_series


def channel1_detect_languages(value):
    """Return every recognized language in source order (including multi-audio)."""
    text = str(value or "")
    aliases = [
        ("Tamil", ("Tamil", "Tam")),
        ("Telugu", ("Telugu", "Tel")),
        ("Hindi", ("Hindi", "Hin")),
        ("Malayalam", ("Malayalam", "Mal")),
        ("Kannada", ("Kannada", "Kan")),
        ("English", ("English", "Eng")),
        ("Korean", ("Korean", "Kor")),
        ("Japanese", ("Japanese", "Jap")),
        ("Chinese", ("Chinese", "Chi")),
        ("Arabic", ("Arabic",)),
        ("Bengali", ("Bengali",)),
        ("Marathi", ("Marathi",)),
        ("Punjabi", ("Punjabi",)),
        ("Gujarati", ("Gujarati",)),
        ("Spanish", ("Spanish",)),
        ("French", ("French",)),
        ("German", ("German",)),
        ("Thai", ("Thai",)),
        ("Indonesian", ("Indonesian",)),
        ("Vietnamese", ("Vietnamese",)),
    ]
    found = []
    for canonical, names in aliases:
        pattern = r"(?i)(?<![A-Za-z])(?:" + "|".join(map(re.escape, names)) + r")(?![A-Za-z])"
        match = re.search(pattern, text)
        if match:
            found.append((match.start(), canonical))
    return [name for _pos, name in sorted(found)]


def channel1_detect_language(value):
    languages = channel1_detect_languages(value)
    return languages[0] if languages else "Unknown Language"


def channel1_display_title(filename):
    title = channel1_identity_parts(filename)[0]
    languages = channel1_detect_languages(filename)
    if len(languages) == 1:
        return f"{title} {languages[0]}"
    if len(languages) > 1:
        return f"{title} Multi Audio"
    return f"{title} Unknown Language"


def channel1_group_key(filename, metadata=""):
    _title, identity, year, season, is_series = channel1_identity_parts(filename)
    languages = channel1_detect_languages(f"{filename} {metadata}")
    language_key = "+".join(languages).casefold() if languages else "unknown language"
    kind = "series" if is_series else "movie"
    # Full language set is part of identity: multi-audio remains one group,
    # while separate Tamil and Telugu releases remain separate groups.
    return "|".join((kind, identity or "unknown", year, season, language_key))


def channel1_episode_label(value):
    """Extract the episode label belonging to an individual link."""
    text = str(value or "")
    match = re.search(r"(?i)\bS\s*(\d{1,2})\s*E\s*(\d{1,3})\b", text)
    if match:
        return f"S{int(match.group(1)):02d}E{int(match.group(2)):02d}"
    match = re.search(r"(?i)\b(?:EP(?:ISODE)?|E)\s*\(?\s*(\d{1,3})", text)
    if match:
        return f"EP{int(match.group(1)):02d}"
    return ""


def channel1_parse_sections(body, fallback_name=None):
    """Parse one or many 🎬 title blocks from a forwarded/editing-area message."""
    lines = str(body or "").splitlines()
    sections = []
    current_title = None
    current_lines = []
    for line in lines:
        stripped = line.strip()
        if re.match(r"^🎬\s*", stripped):
            if current_title is not None:
                sections.append((current_title, current_lines))
            current_title = re.sub(r"^🎬\s*", "", stripped).strip()
            current_lines = []
        elif current_title is not None:
            current_lines.append(stripped)
    if current_title is not None:
        sections.append((current_title, current_lines))

    if not sections:
        # A GoFile Dump may contain many filename + Cloud Link pairs in one
        # message without 🎬 headings. Treat each filename as its own release
        # block so its language/quality/size stay attached to the right URL.
        filename_re = re.compile(r"(?i)\.(?:mkv|mp4|avi|mov|wmv|m4v|mp3|flac)\b")
        file_blocks = []
        current_title = None
        current_lines = []
        for line in lines:
            stripped = line.strip()
            if filename_re.search(stripped):
                if current_title is not None:
                    file_blocks.append((current_title, current_lines))
                current_title = stripped
                current_lines = [stripped]
            elif current_title is not None:
                current_lines.append(stripped)
        if current_title is not None:
            file_blocks.append((current_title, current_lines))

        if file_blocks:
            sections = file_blocks
        else:
            title = fallback_name or next((x.strip() for x in lines if x.strip() and x.strip().casefold() not in {"editing area:", "editing area"}), "Unknown File")
            sections = [(title, lines)]

    parsed = []
    for title, section_lines in sections:
        pending_meta = []
        for line in section_lines:
            if not line:
                continue
            if URL_RE.search(line):
                urls = extract_urls(line)
                meta = " ".join(pending_meta[-2:])
                # If no per-link line exists, use the title only; never borrow
                # quality/size from a different movie or episode block.
                for url in urls:
                    parsed.append((title, meta or title, url))
                pending_meta = []
            else:
                # Ignore editing labels and keep only nearby metadata lines.
                if line.casefold() not in {"editing area:", "editing area"}:
                    pending_meta.append(line)
                    if len(pending_meta) > 3:
                        pending_meta = pending_meta[-3:]
    return parsed


def channel1_item_sort_key(item):
    episode = item.get("episode", "")
    match = re.search(r"(?i)(?:S\d{2}E|EP)(\d{1,3})", episode)
    episode_number = int(match.group(1)) if match else 0
    return (episode_number, item.get("quality", 999), item.get("url", ""))

def channel1_group_token(group_key):
    import hashlib
    return hashlib.md5(str(group_key).encode("utf-8")).hexdigest()[:12]


def channel1_live_key(scope_id, group_key):
    return f"channel1:{scope_id}:{channel1_group_token(group_key)}"


def channel1_keyboard(scope_id, group_key, bucket=None):
    """Copy only sub-4GB links; show a separate button for each 4GB+ file."""
    import hashlib
    token = channel1_group_token(group_key)
    keyboard = InlineKeyboardMarkup(row_width=1)
    if (bucket or {}).get("size_class") != "4gbplus":
        keyboard.add(InlineKeyboardButton(
            "📋 Copy All Links (Under 4GB)", callback_data=f"c1copy:{scope_id}:{token}"
        ))
    items = sorted((bucket or {}).get("items", {}).values(), key=channel1_item_sort_key)
    for item in items:
        size = item.get("size_gb")
        if size is None or size < 4:
            continue
        languages = item.get("languages") or []
        language_text = " + ".join(languages) if languages else "Language ?"
        size_text = f"({size:.2f}".rstrip("0").rstrip(".") + "GB)" if size >= 1 else f"({size * 1024:.0f}MB)"
        item_token = hashlib.md5(item.get("url", "").encode("utf-8")).hexdigest()[:10]
        label = f"⬆️ 4GB+ | {language_text} | {size_text}"
        keyboard.add(InlineKeyboardButton(
            label[:60], callback_data=f"c1one:{scope_id}:{token}:{item_token}"
        ))
    return keyboard


def find_channel1_group(scope_id, token):
    for group_key, bucket in collections[str(scope_id)].items():
        if channel1_group_token(group_key) == token:
            return group_key, bucket
    return None, None


def premium_movie_title(value):
    """Give the heading a premium bold-sans look without changing stored identity."""
    text = str(value or "Unknown File")
    normal = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    styled = (
        "𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭"
        "𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇"
        "𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵"
    )
    return "🎬 " + text.translate(str.maketrans(normal, styled))


def build_channel1_group_summary(bucket):
    items = sorted(bucket.get("items", {}).values(), key=channel1_item_sort_key)
    lines = [premium_movie_title(bucket.get("title", "Unknown File")), ""]
    for item in items:
        size = item.get("size_gb")
        # Every file at or above 4GB is available only through its own button.
        if size is not None and size >= 4:
            continue
        quality = f"{item.get('quality')}p" if item.get("quality", 999) != 999 else "Quality ?"
        size_text = ""
        if size is not None:
            size_text = f" ({size:.2f}GB)" if size >= 1 else f" ({size * 1024:.0f}MB)"
        episode = (item.get("episode", "") + " – ") if item.get("episode") else ""
        lines.extend([f"📥 {episode}{quality}{size_text}", item.get("url", ""), ""])
    result = "\n".join(lines).strip()
    if len(result) > MAX_TELEGRAM_TEXT:
        result = result[:MAX_TELEGRAM_TEXT - 40] + "\n…More links available with Copy Links."
    return result


def add_channel1_message(message):
    """Collect links into separate per-language and 4GB+ movie tasks."""
    scope_id = str(message.chat.id)
    body = message_body(message)
    urls = extract_urls(body)
    if not urls:
        return scope_id, None, 0, "no_links"

    original_name = get_media_original_filename(message)
    entries = channel1_parse_sections(body, original_name or "")
    if not entries:
        return scope_id, None, 0, "no_links"

    total_added = 0
    migrated = False
    touched_groups = []
    for raw_title, metadata, url in entries:
        metadata_text = f"{raw_title} {metadata} {original_name or ''}"
        languages = channel1_detect_languages(metadata_text)
        clean_title, _identity, _year, _season, is_series = channel1_identity_parts(raw_title)
        kind = "series" if is_series else "movie"

        # Resolve size before choosing the task: 4.00GB belongs to 4GB+.
        size_gb = extract_size_gb(metadata_text)
        media_size = None
        for media_kind in ("document", "video", "audio"):
            media = getattr(message, media_kind, None)
            if media and getattr(media, "file_size", None):
                media_size = int(media.file_size) / (1024 ** 3)
                break
        if media_size is not None and len(entries) == 1:
            size_gb = media_size

        size_class = "4gbplus" if size_gb is not None and size_gb >= 4 else "under4"
        base_group_key = channel1_group_key(raw_title, f"{metadata} {original_name or ''}")
        group_key = f"{base_group_key}|{size_class}"

        if len(languages) == 1:
            title = f"{clean_title} {languages[0]}"
        elif len(languages) > 1:
            title = f"{clean_title} Multi Audio"
        else:
            title = f"{clean_title} Unknown Language"
        # Keep large files in their own movie task, separate from the
        # under-4GB post even when title and language are otherwise identical.
        if size_class == "4gbplus":
            title = f"{title} 4GB+"

        # Migrate legacy language-specific buckets once, splitting their
        # saved links into the new under-4GB and 4GB+ task buckets.
        for old_key, old_bucket in list(collections[scope_id].items()):
            if old_key == group_key or old_key.endswith(("|under4", "|4gbplus")):
                continue
            old_title = old_bucket.get("title", "")
            if channel1_group_key(old_title) != base_group_key:
                continue
            old_languages = old_bucket.get("languages") or channel1_detect_languages(old_title)
            for old_item in old_bucket.get("items", {}).values():
                old_size = old_item.get("size_gb")
                old_class = "4gbplus" if old_size is not None and old_size >= 4 else "under4"
                old_key_new = f"{base_group_key}|{old_class}"
                item_languages = old_item.get("languages") or old_languages
                if len(item_languages) == 1:
                    old_display_title = f"{clean_title} {item_languages[0]}"
                elif len(item_languages) > 1:
                    old_display_title = f"{clean_title} Multi Audio"
                else:
                    old_display_title = f"{clean_title} Unknown Language"
                if old_class == "4gbplus":
                    old_display_title += " 4GB+"
                migrated_bucket = collections[scope_id].setdefault(old_key_new, {
                    "title": old_display_title, "items": {}, "kind": old_bucket.get("kind", kind),
                    "languages": list(item_languages), "size_class": old_class,
                })
                migrated_bucket.setdefault("items", {}).setdefault(old_item.get("url"), old_item)
                migrated_bucket["size_class"] = old_class
                if old_key_new not in touched_groups:
                    touched_groups.append(old_key_new)
            old_post_key = channel1_live_key(scope_id, old_key)
            old_post_id = live_posts.pop(old_post_key, None)
            old_sticker_id = live_posts.pop(old_post_key + ":sticker", None)
            if old_post_id:
                try:
                    bot.delete_message(message.chat.id, int(old_post_id))
                except Exception:
                    log.info("Could not remove migrated legacy summary post %s", old_post_id)
            if old_sticker_id:
                canonical_sticker_key = channel1_live_key(scope_id, group_key) + ":sticker"
                if not live_posts.get(canonical_sticker_key):
                    live_posts[canonical_sticker_key] = old_sticker_id
                else:
                    try:
                        bot.delete_message(message.chat.id, int(old_sticker_id))
                    except Exception:
                        log.info("Could not remove duplicate legacy sticker %s", old_sticker_id)
            collections[scope_id].pop(old_key, None)
            migrated = True

        bucket = collections[scope_id].setdefault(group_key, {
            "title": title, "items": {}, "kind": kind, "languages": [],
            "size_class": size_class,
        })
        bucket.setdefault("languages", [])
        bucket["size_class"] = size_class
        for language in languages:
            if language not in bucket["languages"]:
                bucket["languages"].append(language)
        if not bucket.get("title"):
            bucket["title"] = title
        if kind == "series":
            bucket["kind"] = "series"

        quality = quality_rank(metadata_text)
        episode = channel1_episode_label(metadata_text)

        # A URL is unique across all task buckets in this channel.
        duplicate = any(url in other.get("items", {}) for other in collections[scope_id].values())
        if duplicate:
            if group_key not in touched_groups:
                touched_groups.append(group_key)
            continue

        bucket["items"][url] = {
            "url": url,
            "name": title,
            "quality": quality,
            "size_gb": size_gb,
            "episode": episode,
            "languages": languages,
        }
        total_added += 1
        if group_key not in touched_groups:
            touched_groups.append(group_key)

    if total_added or migrated:
        save_data()
    if not total_added and not migrated:
        return scope_id, [], 0, "duplicate_only"
    return scope_id, touched_groups, total_added, "ok"


def publish_or_update_channel1_post(scope_id, chat_id, group_key):
    """Maintain one automatically updated summary post per movie/series."""
    bucket = collections[str(scope_id)].get(group_key)
    if not bucket:
        return None
    text = build_channel1_group_summary(bucket)
    post_key = channel1_live_key(scope_id, group_key)
    message_id = live_posts.get(post_key)
    keyboard = channel1_keyboard(scope_id, group_key, bucket)
    sticker_key = post_key + ":sticker"
    if message_id:
        try:
            bot.edit_message_text(
                text, chat_id, int(message_id), reply_markup=keyboard,
                disable_web_page_preview=True,
            )
            # Add the configured separator once, never on every edit/update.
            sticker_id = data.get("channel1_sticker_id")
            if sticker_id and not live_posts.get(sticker_key):
                try:
                    sticker_message = bot.send_sticker(chat_id, sticker_id)
                    live_posts[sticker_key] = sticker_message.message_id
                    save_data()
                except Exception:
                    log.exception("Could not send configured separator sticker")
            return int(message_id)
        except Exception as exc:
            if "message is not modified" in str(exc).casefold():
                log.debug("Channel 1 summary already up to date: chat=%s post=%s", chat_id, message_id)
                return int(message_id)
            # Replace only when Telegram confirms the old post is gone. If delete
            # fails for a permission/network reason, do not create a duplicate.
            log.warning(
                "Channel 1 summary edit failed for chat=%s post=%s; replacing it: %s",
                chat_id, message_id, exc,
            )
            deleted = False
            try:
                bot.delete_message(chat_id, int(message_id))
                deleted = True
            except Exception as delete_exc:
                error_text = str(delete_exc).casefold()
                # Telegram says the post is already absent: safe to replace it.
                deleted = any(token in error_text for token in (
                    "message to delete not found", "message_id_invalid",
                    "message to edit not found", "message not found",
                ))
                log.warning(
                    "Could not delete stale Channel 1 summary chat=%s post=%s: %s",
                    chat_id, message_id, delete_exc,
                )
            if not deleted:
                return None
            live_posts.pop(post_key, None)
            save_data()
    sent = bot.send_message(
        chat_id, text, reply_markup=keyboard, disable_web_page_preview=True,
    )
    live_posts[post_key] = sent.message_id
    sticker_id = data.get("channel1_sticker_id")
    # This also covers the replacement-post path after an edit failure: retain
    # the existing sticker instead of sending another one for the same group.
    if sticker_id and not live_posts.get(sticker_key):
        try:
            sticker_message = bot.send_sticker(chat_id, sticker_id)
            live_posts[sticker_key] = sticker_message.message_id
        except Exception:
            log.exception("Could not send configured separator sticker")
    save_data()
    return sent.message_id


def process_gofile_channel(message):
    """Channel 1: automatically aggregate cloud links into one post per title."""
    body = message_body(message)
    if not extract_urls(body):
        return
    try:
        scope_id, group_keys, added, status = add_channel1_message(message)
        if status != "ok" or not group_keys:
            return
        # A single EDITING AREA message may contain several title sections.
        # Refresh all touched groups, including groups merged from old keys.
        published_ids = []
        for group_key in group_keys:
            published_id = publish_or_update_channel1_post(
                scope_id, message.chat.id, group_key
            )
            if not published_id:
                raise RuntimeError(f"Summary post was not confirmed for group {group_key}")
            published_ids.append(int(published_id))
            log.info(
                "Channel 1 cloud links processed: channel=%s title=%s added=%s",
                message.chat.id, collections[scope_id][group_key].get("title"), added,
            )

        # Delete the original received media post only after every related
        # cloud-link summary has been successfully created/updated in this
        # same channel. Text-only source messages are left untouched.
        is_media = any(
            getattr(message, kind, None)
            for kind in ("photo", "document", "video", "audio")
        )
        if (
            DELETE_SOURCE_AFTER_COLLECTION
            and is_media
            and published_ids
            and int(message.message_id) not in published_ids
        ):
            try:
                bot.delete_message(message.chat.id, message.message_id)
                log.info(
                    "Deleted processed source media: channel=%s message_id=%s",
                    message.chat.id, message.message_id,
                )
            except Exception:
                log.exception("Could not delete processed Channel 1 source media post")
    except Exception:
        log.exception("Channel 1 automatic cloud-link processing failed")


def enqueue_channel1_message(message):
    """Queue Channel 1 updates and ignore duplicate Telegram update IDs."""
    queue_id = (int(message.chat.id), int(message.message_id))
    with channel1_queue_lock:
        if queue_id in channel1_queued_ids:
            return False
        try:
            channel1_queue.put_nowait(message)
        except Exception:
            log.exception("Channel 1 queue is full; update was not accepted: %s", queue_id)
            return False
        channel1_queued_ids.add(queue_id)
    log.info("Channel 1 update queued: chat=%s message=%s pending=%s", *queue_id, channel1_queue.qsize())
    return True


def channel1_queue_worker():
    """Process Channel 1 source posts one at a time at a steady rate."""
    log.info("Channel 1 sequential queue worker started; delay=%.2fs", CHANNEL1_QUEUE_DELAY)
    while not shutdown_event.is_set() or not channel1_queue.empty():
        try:
            message = channel1_queue.get(timeout=1.0)
        except Empty:
            continue
        queue_id = (int(message.chat.id), int(message.message_id))
        try:
            process_gofile_channel(message)
        except Exception:
            log.exception("Unhandled Channel 1 queue worker error: %s", queue_id)
        finally:
            with channel1_queue_lock:
                channel1_queued_ids.discard(queue_id)
            channel1_queue.task_done()
        # Small, steady pause avoids burst API calls and Telegram flood limits.
        if CHANNEL1_QUEUE_DELAY and (not shutdown_event.is_set()):
            time.sleep(CHANNEL1_QUEUE_DELAY)


def start_channel1_queue_worker():
    Thread(
        target=channel1_queue_worker, daemon=True,
        name="channel1-sequential-queue",
    ).start()


def process_caption_channel(message):
    """Normalize any incoming caption into a clean movie/series release name."""
    if not any(getattr(message, kind, None) for kind in ("document", "video", "audio")):
        return
    caption = (getattr(message, "caption", None) or "").strip()
    original_filename = get_media_original_filename(message)
    # Prefer the full caption filename when present. Telegram's file_name
    # metadata can sometimes be shortened or malformed (for example S01 E.mkv).
    has_filename_in_caption = bool(
        re.search(r"(?i)\.(?:mkv|mp4|avi|mov|wmv|m4v)\b", caption)
    )
    source = caption if has_filename_in_caption else (original_filename or caption)
    formatted = clean_release_caption(source)
    if not formatted:
        return
    if formatted == (getattr(message, "caption", "") or "").strip():
        return
    try:
        bot.edit_message_caption(chat_id=message.chat.id, message_id=message.message_id, caption=formatted)
        log.info("Standardized movie/series caption in channel %s", message.chat.id)
    except Exception:
        log.exception("Could not update formatted caption in channel %s", message.chat.id)


def process_hidden_name_channel(message):
    """If Telegram has no filename, try embedded metadata and add it to caption."""
    if not getattr(message, "video", None):
        return
    existing_filename = get_media_original_filename(message)
    if existing_filename:
        log.info("Video already has filename metadata; leaving channel post unchanged")
        return
    hidden_name = extract_hidden_video_title(message)
    if not hidden_name:
        log.info("No embedded original filename/title found for video in channel %s", message.chat.id)
        return
    caption = (getattr(message, "caption", None) or "").strip()
    if hidden_name.casefold() in caption.casefold():
        return
    updated = (caption + "\n" + hidden_name).strip() if caption else hidden_name
    try:
        bot.edit_message_caption(chat_id=message.chat.id, message_id=message.message_id, caption=updated[:1024])
        log.info("Embedded filename added to caption in channel %s", message.chat.id)
    except Exception:
        log.exception("Could not add embedded filename to caption")

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
@bot.message_handler(commands=["start", "help"])
def start(message):
    bot.reply_to(
        message,
        "👋 Filename Cleaner & Gofile Auto Collection Bot\n\n"
        "• Filename text அனுப்பினால் clean செய்து தரும்.\n"
        "• /caption — Reply செய்த Channel media caption-ஐ clean செய்யவும்.\n"
        "• Bulk Caption Clean — Configured Channel-ல் பல Files/Album வந்தால் தானாக clean ஆகும்.\n"
        "• /links — collected URLs\n"
        "• /clear — உங்கள் collection clear\n"
        "• Channel 1: Movie / Web Series Cloud Links auto collect + group செய்யும்.\n"
        "• Channel 2: Movie / Web Series caption format செய்யும்.\n"
        "• Channel 3: Video-வில் filename இல்லையெனில் embedded title கண்டுபிடித்து caption-ல் சேர்க்க முயலும்.\n\n"
        "Admin commands (private chat): /channels, /setchannel1 ID, /setchannel2 ID, /setchannel3 ID\n"
        "• /words, /addword, /delword, /clearwords\n"
        "• /setsticker — Movie Posts நடுவில் வரும் Sticker-ஐ அமைக்கவும்.",
    )

@bot.message_handler(commands=["setsticker"])
def set_channel1_sticker(message):
    if not private_admin_only(message):
        return
    pending_sticker_setup.add(message.from_user.id)
    bot.reply_to(message, "🎨 இப்போது விரும்பும் Telegram Sticker-ஐ அனுப்புங்கள். அது Movie / Web Series Posts நடுவில் வரும்.")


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

@bot.message_handler(commands=["channels"])
def show_channels(message):
    if not private_admin_only(message):
        return
    ids = data.get("channel_ids", {})
    lines = ["⚙️ மூன்று Channel Settings:"]
    for number, key in CHANNEL_KEYS.items():
        lines.append(f"{number}. {CHANNEL_LABELS[key]}: {ids.get(key)}")
    lines.append("\nChange செய்ய: /setchannel1 -100... அல்லது /setchannel2 -100... அல்லது /setchannel3 -100...")
    bot.reply_to(message, "\n".join(lines))


def set_channel_from_command(message, number):
    if not private_admin_only(message):
        return
    raw = (message.text or "").partition(" ")[2].strip()
    if not re.fullmatch(r"-100\d{6,}", raw):
        bot.reply_to(message, f"பயன்பாடு: /setchannel{number} -1001234567890")
        return
    channel_id = int(raw)
    key = CHANNEL_KEYS[number]
    try:
        chat = bot.get_chat(channel_id)
        if getattr(chat, "type", None) != "channel":
            bot.reply_to(message, "❌ இந்த ID Telegram Channel அல்ல.")
            return
        member = bot.get_chat_member(channel_id, bot.get_me().id)
        if getattr(member, "status", None) != "administrator":
            bot.reply_to(message, "❌ Bot இந்த Channel-ல் Admin இல்லை. முதலில் Admin ஆக add செய்யுங்கள்.")
            return
        if getattr(member, "can_edit_messages", True) is False:
            bot.reply_to(message, "❌ Bot-க்கு Edit Messages permission கொடுக்க வேண்டும்.")
            return
        if key == "gofile" and getattr(member, "can_delete_messages", True) is False:
            bot.reply_to(message, "❌ Channel 1-ல் ஒரே Movie-க்கு ஒரே Post வைத்திருக்க Bot-க்கு Delete Messages permission-யும் கொடுக்க வேண்டும்.")
            return
        with data_lock:
            data.setdefault("channel_ids", {})[key] = channel_id
            save_data()
        bot.reply_to(message, f"✅ {CHANNEL_LABELS[key]} Channel மாற்றப்பட்டது.\n{getattr(chat, 'title', 'Channel')}\n{channel_id}")
    except Exception as exc:
        log.exception("Channel ID update failed")
        bot.reply_to(message, f"❌ Channel சரிபார்க்க முடியவில்லை: {exc}")


@bot.message_handler(commands=["setchannel1"])
def set_channel1(message):
    set_channel_from_command(message, "1")


@bot.message_handler(commands=["setchannel2"])
def set_channel2(message):
    set_channel_from_command(message, "2")


@bot.message_handler(commands=["setchannel3"])
def set_channel3(message):
    set_channel_from_command(message, "3")


@bot.message_handler(commands=["addchannel"])
def add_channel_legacy(message):
    if private_admin_only(message):
        bot.reply_to(message, "இப்போது தனித்தனி Channel மாற்றம் செய்யலாம்:\n/setchannel1 ID\n/setchannel2 ID\n/setchannel3 ID\n/channels")


@bot.message_handler(commands=["removechannel"])
def remove_channel_legacy(message):
    if not private_admin_only(message):
        return
    bot.reply_to(message, "ஒரு Channel மட்டும் மாற்ற வேண்டுமெனில் அதற்கான /setchannel1, /setchannel2 அல்லது /setchannel3 command-ல் புதிய ID கொடுங்கள். தற்போதைய மூன்று ID-களும் மாற்றமின்றி உள்ளன.")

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

@bot.callback_query_handler(func=lambda call: (
    call.data.startswith(("copy_all:", "copy_large:", "c1copy:", "c1one:", "c1large:", "c1langs:", "c1clear:"))
))
def copy_links_callback(call):
    try:
        parts = call.data.split(":")
        action = parts[0]
        if action in {"c1copy", "c1one", "c1large", "c1langs", "c1clear"}:
            scope_id = str(int(parts[1]))
            token = parts[2]
            group_key, bucket = find_channel1_group(scope_id, token)
            if not bucket:
                bot.answer_callback_query(call.id, "இந்த Movie Collection இல்லை.")
                return
            if action == "c1langs":
                languages = bucket.get("languages", [])
                if not languages:
                    # Backward compatibility: derive languages from saved filenames.
                    languages = sorted({
                        lang for item in bucket.get("items", {}).values()
                        for lang in channel1_detect_languages(item.get("name", ""))
                    })
                language_text = "🌐 Available Languages\n" + (" + ".join(languages) if languages else "Language details unavailable.")
                bot.answer_callback_query(call.id, "Language list அனுப்பப்பட்டது.")
                bot.send_message(call.message.chat.id, language_text)
                return
            if action == "c1clear":
                collections[scope_id].pop(group_key, None)
                post_key = channel1_live_key(scope_id, group_key)
                live_posts.pop(post_key, None)
                sticker_message_id = live_posts.pop(post_key + ":sticker", None)
                if sticker_message_id:
                    try:
                        bot.delete_message(call.message.chat.id, int(sticker_message_id))
                    except Exception:
                        pass
                save_data()
                try:
                    bot.delete_message(call.message.chat.id, call.message.message_id)
                except Exception:
                    pass
                bot.answer_callback_query(call.id, "இந்த Movie Collection clear செய்யப்பட்டது.")
                return
            items = sorted(bucket.get("items", {}).values(), key=channel1_item_sort_key)
            if action == "c1copy":
                items = [item for item in items if item.get("size_gb") is not None and item.get("size_gb") < 4]
            elif action == "c1large":
                items = [item for item in items if item.get("size_gb") is not None and item.get("size_gb") >= 4]
            elif action == "c1one":
                import hashlib
                if len(parts) < 4:
                    bot.answer_callback_query(call.id, "Invalid file selection.")
                    return
                selected_token = parts[3]
                selected = next((item for item in items if hashlib.md5(item.get("url", "").encode("utf-8")).hexdigest()[:10] == selected_token), None)
                if not selected:
                    bot.answer_callback_query(call.id, "இந்த File கிடைக்கவில்லை.")
                    return
                items = [selected]
        else:
            scope_id = str(int(parts[1]))
            items = all_items(scope_id)
            if action == "copy_large":
                items = [item for item in items if item.get("size_gb") is not None and item["size_gb"] > 4]
    except (ValueError, IndexError, AttributeError):
        bot.answer_callback_query(call.id, "Invalid request.")
        return

    if not items:
        bot.answer_callback_query(call.id, "இந்தப் பகுதியில் links இல்லை அல்லது file size தெரியவில்லை.")
        return
    text = "\n".join(item["url"] for item in items)
    for offset in range(0, len(text), MAX_TELEGRAM_TEXT):
        bot.send_message(call.message.chat.id, text[offset:offset + MAX_TELEGRAM_TEXT], disable_web_page_preview=True)
    bot.answer_callback_query(call.id, "URL list அனுப்பப்பட்டது; long-press செய்து Copy செய்யுங்கள்.")


# ---------------------------------------------------------------------------
# Incoming messages: admin setup, cleaner, and private-chat collection
# ---------------------------------------------------------------------------
@bot.message_handler(content_types=["text", "document", "video", "audio", "sticker"])
def handle_input(message):
    # Save the next sticker sent by an admin after /setsticker.
    if (
        message.content_type == "sticker"
        and getattr(message.chat, "type", None) == "private"
        and message.from_user
        and message.from_user.id in pending_sticker_setup
        and is_admin(message.from_user.id)
    ):
        pending_sticker_setup.discard(message.from_user.id)
        data["channel1_sticker_id"] = message.sticker.file_id
        save_data()
        bot.reply_to(message, "✅ Sticker Save செய்யப்பட்டது. இனி புதிய Movie / Web Series Post-களுக்குப் பிறகு இது வரும். Existing Post update ஆகும்போது மீண்டும் அனுப்பப்படாது.")
        return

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
    """Route each channel post to exactly one of the three independent workflows."""
    chat_id = int(message.chat.id)
    ids = data.get("channel_ids", {})
    if ids.get("gofile") and chat_id == int(ids["gofile"]):
        enqueue_channel1_message(message)
        return
    if ids.get("caption") and chat_id == int(ids["caption"]):
        process_caption_channel(message)
        return
    if ids.get("hidden_name") and chat_id == int(ids["hidden_name"]):
        process_hidden_name_channel(message)
        return
    # Legacy single-channel config: retain old cleaner/collection behavior only
    # if an old installation still has channel_id and it is not one of the new IDs.
    legacy = data.get("channel_id")
    if not legacy or chat_id != int(legacy) or chat_id in {int(v) for v in ids.values() if v}:
        return
    body = message_body(message)
    if getattr(message, "caption", None) and any(
        getattr(message, kind, None) for kind in ("photo", "document", "video", "audio")
    ):
        cleaned_caption = clean_caption_text(message.caption)
        if cleaned_caption and cleaned_caption != message.caption:
            try:
                bot.edit_message_caption(chat_id=message.chat.id, message_id=message.message_id, caption=cleaned_caption)
            except Exception:
                log.exception("Could not edit legacy channel caption")
    if "📥 ALL QUALITY LINKS" in body or not extract_urls(body):
        return
    try:
        scope_id, added, status = add_message_to_collection(message)
        if status == "ok" and added:
            publish_or_update_live_post(scope_id, message.chat.id)
            is_media = any(getattr(message, kind, None) for kind in ("photo", "document", "video", "audio"))
            if DELETE_SOURCE_AFTER_COLLECTION and is_media and (message.caption or "").strip():
                try:
                    bot.delete_message(message.chat.id, message.message_id)
                except Exception:
                    log.exception("Could not delete legacy source channel post")
    except Exception:
        log.exception("Legacy channel post collection failed")

# ---------------------------------------------------------------------------
# Render health endpoint
# ---------------------------------------------------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def _send_health_response(self, include_body=True):
        # UptimeRobot's free HTTP monitor may use HEAD. Return the same status
        # and headers as GET, but never write a response body for HEAD.
        if self.path not in ("/", "/health"):
            body = b"Not Found"
            self.send_response(404)
        else:
            body = b"OK - MY CINI SPOT 3-Channel Processor is running"
            self.send_response(200)

        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def do_GET(self):
        self._send_health_response(include_body=True)

    def do_HEAD(self):
        self._send_health_response(include_body=False)

    def log_message(self, fmt, *args):
        return

def start_render_web_server():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    Thread(target=server.serve_forever, daemon=True, name="render-health-server").start()
    log.info("Render health server listening on 0.0.0.0:%s", port)
    return server

def handle_shutdown(signum, frame):
    """Stop this instance cleanly when Render replaces or stops it."""
    log.info("Received shutdown signal %s; stopping Telegram polling", signum)
    shutdown_event.set()
    try:
        bot.stop_polling()
    except Exception:
        log.exception("Error while requesting Telegram polling shutdown")


if __name__ == "__main__":
    # Start the HTTP health endpoint immediately so Render can mark this
    # deployment healthy while Telegram polling remains paused.
    start_render_web_server()
    start_channel1_queue_worker()
    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    log.info("MY CINI SPOT 3-channel bot process started; DELETE_SOURCE_AFTER_COLLECTION=%s", DELETE_SOURCE_AFTER_COLLECTION)
    log.info(
        "Render deployment safety: waiting %s seconds before Telegram polling "
        "so the previous zero-downtime deployment instance can stop",
        RENDER_POLLING_START_DELAY,
    )

    # The old Render instance is normally terminated during this grace period.
    # If this instance itself is stopped while waiting, do not start polling.
    if not shutdown_event.wait(RENDER_POLLING_START_DELAY):
        log.info("Startup grace period complete; starting the single Telegram poller")
        try:
            # infinity_polling handles transient polling errors internally.
            # The startup delay is the important protection against Render's
            # old/new instance overlap during zero-downtime deployments.
            bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
        except Exception:
            if not shutdown_event.is_set():
                log.exception("Telegram polling stopped unexpectedly")
                raise
    else:
        log.info("Shutdown requested before polling started; exiting safely")
