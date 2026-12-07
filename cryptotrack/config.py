"""Configuration loading for Dexter CryptoTrack.

The bot token is NEVER hard-coded. It is read, in order, from:
  1. the BOT_TOKEN environment variable
  2. the "bot_token" field of config.json (see config.example.json)

On the owner's stack the token is delivered through the bot-drop page and
written into config.json on the server only — it never travels through chat.

The same applies to "explorer_api_key": a free Etherscan API key,
server-side only. It powers the Etherscan V2 fallback when a Blockscout
instance is down — without it, a dead Blockscout host silently kills
alerts for that chain (what happened to BSC on 7 Dec 2026).
"""

import json
import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

DEFAULTS = {
    "bot_token": "",
    "owner_id": 0,                 # Telegram user id of the bot owner (admin commands)
    "database_path": "data/cryptotrack.db",
    "poll_interval_seconds": 10,   # chain polling cadence (alerts land a few seconds after a tx)
    "free_wallet_limit": 15,       # free tier: max tracked wallets per user
    "premium_price_stars": 100,    # Telegram Stars price of Premium
    "premium_days": 30,            # Premium duration: 1 month
    "explorer_api_key": "",        # free Etherscan API key (one key covers
                                   # BSC/Ethereum/Base) — fallback when Blockscout is down
    "trongrid_api_key": "",        # optional: TronGrid API key (raises rate limits)
    "custom_emoji_ids": {},        # animated custom-emoji IDs per icon name (see
                                   # cryptotrack/icons.py + config.example.json);
                                   # empty = unicode fallback characters are used
    "button_icon_ids": {},         # animated custom-emoji IDs per leading button
                                   # glyph (same artwork set as the escrow bot);
                                   # empty = buttons keep their plain emoji
    "engine_interval_seconds": 60,  # price/gas/funding/NFT/Polymarket engine cadence
    "poly_move_points": 5,          # Polymarket odds-move alert threshold (points)
    "request_timeout": 20,
}


def load_config(path=CONFIG_PATH):
    cfg = dict(DEFAULTS)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    env_token = os.environ.get("BOT_TOKEN", "").strip()
    if env_token:
        cfg["bot_token"] = env_token
    if not cfg["bot_token"]:
        raise RuntimeError(
            "No bot token configured. Set the BOT_TOKEN environment variable "
            "or put \"bot_token\" in config.json (see config.example.json)."
        )
    db_path = cfg["database_path"]
    if not os.path.isabs(db_path):
        cfg["database_path"] = os.path.join(BASE_DIR, db_path)
    return cfg
