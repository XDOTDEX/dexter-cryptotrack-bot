"""Animated Telegram custom-emoji icons — one central map for the whole bot.

Every bot message, menu, alert and section header is written as a template
with icon tokens, e.g.:

    "{i:deposit} DEPOSIT — BSC"
    "{i:warning} <b>Suspected scam token</b>"

ICONS below maps each token name to its fallback unicode character. The
ANIMATED custom-emoji IDs live in config.json under "custom_emoji_ids"
(name -> id) so the owner can swap in his own animated emoji set (the same
style the Dexter escrow bot uses) without touching code.

Rules:
  - A custom-emoji ID counts as configured only when it is a numeric
    string. Placeholder values in config.example.json are ignored, and the
    bot then renders the fallback character — it still looks right.
  - prepare() returns (html_text, plain_text, entities): when at least one
    real custom-emoji ID is configured, callers send plain_text + entities
    (Telegram ignores parse_mode when entities are present, so bold /
    code / links are converted to entities here too). If Telegram rejects
    the send anyway, callers fall back to html_text with parse_mode=HTML.
"""

import re

# name -> fallback unicode character (also the character the custom-emoji
# entity is attached to — Telegram requires a real emoji in the text).
ICONS = {
    "wave": "👋",
    "bolt": "⚡",
    "deposit": "📥",
    "withdraw": "📤",
    "wallet": "👛",
    "token": "🪙",
    "money": "💵",
    "warning": "⚠️",
    "shield": "🛡️",
    "link": "🔗",
    "check": "✅",
    "cross": "❌",
    "info": "ℹ️",
    "lock": "🔒",
    "star": "⭐",
    "gem": "💎",
    "holders": "👥",
    "chart": "📊",
    "clock": "⏳",
    "bell": "🔔",
    "nft": "🖼️",
    "trophy": "🏆",
    "list": "📋",
    "search": "🔍",
    "sparkles": "✨",
    "prediction": "🔮",
    "gas": "⛽",
    "calc": "🧮",
    "funding": "💹",
    "referral": "🎟",
    "settings": "⚙️",
    "group": "📣",
    "back": "↩️",
    "plus": "➕",
    "refresh": "🔄",
    "target": "🎯",
    "crown": "👑",
}

_TOKEN_RE = re.compile(r"\{i:([a-z_]+)\}")
_MASTER_RE = re.compile(
    r"\{i:([a-z_]+)\}"                       # icon token
    r"|<(b|code|a)(?:\s+href=\"([^\"]*)\")?>"  # opening tag
    r"|</(b|code|a)>"                        # closing tag
    r"|&(lt|gt|amp);"                        # html entity
)


def _u16len(text):
    """Length in UTF-16 code units — Telegram entity offsets use these."""
    return len(text.encode("utf-16-le")) // 2


def _is_real_id(value):
    return isinstance(value, str) and value.isdigit()


def html_version(template):
    """Template with icon tokens replaced by fallback characters (HTML kept)."""
    return _TOKEN_RE.sub(lambda m: ICONS.get(m.group(1), ""), template)


def prepare(template, emoji_ids=None):
    """Render a template three ways.

    Returns (html_text, plain_text, entities). entities covers the icon
    tokens (custom_emoji, only for names with a real configured ID) plus
    the template's <b>/<code>/<a> formatting, with UTF-16 offsets.
    """
    emoji_ids = emoji_ids or {}
    plain_parts = []
    entities = []
    stack = []  # (tag, start_offset, url)
    offset = 0
    pos = 0

    def append(text):
        nonlocal offset
        if text:
            plain_parts.append(text)
            offset += _u16len(text)

    for match in _MASTER_RE.finditer(template):
        append(template[pos:match.start()])
        pos = match.end()
        icon, open_tag, url, close_tag, entity = match.groups()
        if icon is not None:
            char = ICONS.get(icon, "")
            if char:
                start = offset
                append(char)
                emoji_id = emoji_ids.get(icon)
                if _is_real_id(emoji_id):
                    entities.append({
                        "type": "custom_emoji",
                        "offset": start,
                        "length": _u16len(char),
                        "custom_emoji_id": emoji_id,
                    })
        elif open_tag is not None:
            stack.append((open_tag, offset, url))
        elif close_tag is not None:
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == close_tag:
                    tag, start, tag_url = stack.pop(i)
                    ent = {"type": {"b": "bold", "code": "code",
                                    "a": "text_link"}[tag],
                           "offset": start, "length": offset - start}
                    if tag == "a" and tag_url:
                        ent["url"] = tag_url
                    if ent["length"] > 0:
                        entities.append(ent)
                    break
        elif entity is not None:
            append({"lt": "<", "gt": ">", "amp": "&"}[entity])
    append(template[pos:])
    entities.sort(key=lambda e: e["offset"])
    return html_version(template), "".join(plain_parts), entities


def has_custom_emoji(entities):
    return any(e.get("type") == "custom_emoji" for e in entities)
