#!/usr/bin/env python3
"""Dexter CryptoTrack — Telegram bot (@CryptoTrackXBot).

A Drops-style tracking bot: wallets, coins, NFTs, Polymarket predictions,
gas and funding — laid out as tap-first inline menus exactly like the
reference product, plus a mini app where everything can be done without
typing commands. No trading features: this bot only watches and alerts.

Run:  python3 bot.py        (token + settings come from config.json)

Layout of this file:
  - Bot            raw Bot API client (send / edit / invoice / commands)
  - keyboard help  inline buttons with animated custom-emoji icons
  - screens        one function per menu screen: (text, keyboard)
  - flows          multi-step tap/type flows kept in a per-chat state map
  - commands       the classic text commands, kept fully working
"""

import ast
import json
import math
import operator
import re
import threading
import time
import traceback

import requests

from cryptotrack import chains, config, holders, icons, marketdata, payments
from cryptotrack.db import Database
from cryptotrack.engines import AlertsEngine
from cryptotrack.tracker import Tracker

CHAIN_LABEL = dict(chains.CHAIN_LABEL)
EVM_CHAINS = chains.EVM_CHAINS
NETWORKS_LINE = ", ".join(chains.CHAIN_LABEL[c] for c in chains.CHAINS)
_TEXT_STATES = {
    "await_wallet_address", "await_wallet_name", "await_rename",
    "await_coin_query", "await_alert_value", "await_nft", "await_gas",
    "await_funding_symbol", "await_funding_value", "await_poly",
    "await_holders",
}

# Referral rewards: $XOX is an internal in-bot balance (branding only —
# no on-chain token). +XOX_PER_REFERRAL per genuinely new referred user;
# XOX_CONVERT maps $XOX cost -> Premium days.
XOX_PER_REFERRAL = Database.XOX_PER_REFERRAL
XOX_CONVERT = {50: 10, 100: 30}
# Custom referral codes are AUTO-GENERATED (owner's final format):
# every user's code is REF_CODE_PREFIX + their Telegram user id, e.g.
# DX_XOX-5855933091. There is no manual code-setting flow.
REF_CODE_PREFIX = "DX_XOX-"


def _short(address, head=6, tail=4):
    if not address or len(address) <= head + tail + 1:
        return address or "?"
    return f"{address[:head]}…{address[-tail:]}"


def _fmt_price(price):
    if price is None:
        return "—"
    if price >= 1000:
        return f"${price:,.2f}"
    if price >= 1:
        return f"${price:,.4f}".rstrip("0").rstrip(".")
    if price >= 0.01:
        return f"${price:.4f}"
    return f"${price:.8f}".rstrip("0").rstrip(".")


def _fmt_change(change):
    if change is None:
        return ""
    arrow = "▲" if change >= 0 else "▼"
    return f" {arrow} {change:+.2f}%"


def _fmt_usd(value):
    if not value:
        return "$0"
    if value >= 1_000_000:
        return f"${value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"${value / 1_000:.1f}K"
    return f"${value:,.0f}"


def _fmt_num(value):
    if value == int(value) and abs(value) < 1e16:
        return f"{int(value):,}"
    return f"{value:,.8f}".rstrip("0").rstrip(".")


_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub,
           ast.Mult: operator.mul, ast.Div: operator.truediv,
           ast.Mod: operator.mod}


def _eval_arith(expr):
    """Safe arithmetic only: numbers, + - * / %, brackets (AST-checked,
    no eval, no names/calls — anything else raises ValueError)."""
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) \
                and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
            return _BINOPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) \
                and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = ev(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        raise ValueError("unsupported expression")

    result = ev(ast.parse(expr, mode="eval"))
    if not math.isfinite(result) or abs(result) > 1e18:
        raise ValueError("out of range")
    return result


class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.token = cfg["bot_token"]
        self.api = f"https://api.telegram.org/bot{self.token}"
        self.db = Database(cfg["database_path"])
        self.owner_id = int(cfg.get("owner_id") or 0)
        self.emoji_ids = cfg.get("custom_emoji_ids") or {}
        self.glyph_icons = cfg.get("button_icon_ids") or {}
        self.username = "CryptoTrackXBot"
        self._states = {}
        self._states_lock = threading.Lock()
        self._actor_id = None      # sender of the update being handled
        self._gate_cache = {}      # user_id -> (ts, is_member)
        self._msg_from = {}        # sender object of the current message
        self._reply_to = {}        # reply_to_message of the current one

    # ------------------------------------------------------------------
    # Raw Bot API
    # ------------------------------------------------------------------
    def call(self, method, **params):
        try:
            resp = requests.post(f"{self.api}/{method}", json=params,
                                 timeout=35)
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            print(f"[bot] {method} request failed: {exc}")
            return None
        if not data.get("ok"):
            print(f"[bot] {method} error: {data.get('description')}")
            return None
        return data.get("result")

    def send(self, chat_id, template, reply_markup=None):
        """Send a message written with {i:name} icon tokens.

        Prefers plain text + entities when animated custom-emoji IDs are
        configured; falls back to HTML rendering when Telegram rejects
        the entity version (or none are configured).
        """
        html_text, plain_text, entities = icons.prepare(template,
                                                          self.emoji_ids)
        message_id = None
        if icons.has_custom_emoji(entities):
            payload = {"chat_id": chat_id, "text": plain_text,
                       "entities": entities,
                       "disable_web_page_preview": True}
            if reply_markup:
                payload["reply_markup"] = reply_markup
            result = self.call("sendMessage", **payload)
            if result:
                message_id = result.get("message_id")
            else:
                print("[bot] custom-emoji send failed; resending as HTML")
        if message_id is None:
            payload = {"chat_id": chat_id, "text": html_text,
                       "parse_mode": "HTML",
                       "disable_web_page_preview": True}
            if reply_markup:
                payload["reply_markup"] = reply_markup
            result = self.call("sendMessage", **payload)
            if result:
                message_id = result.get("message_id")
        return message_id

    def edit(self, chat_id, message_id, template, reply_markup=None):
        html_text, plain_text, entities = icons.prepare(template,
                                                          self.emoji_ids)
        base = {"chat_id": chat_id, "message_id": message_id,
                "disable_web_page_preview": True}
        if reply_markup:
            base["reply_markup"] = reply_markup
        if icons.has_custom_emoji(entities):
            result = self.call("editMessageText", text=plain_text,
                               entities=entities, **base)
            if result is not None:
                return True
        result = self.call("editMessageText", text=html_text,
                           parse_mode="HTML", **base)
        return result is not None

    def answer_cb(self, callback_id, text=""):
        self.call("answerCallbackQuery", callback_query_id=callback_id,
                  text=text)

    def send_invoice(self, chat_id):
        invoice = payments.premium_invoice(self.cfg)
        return self.call("sendInvoice", chat_id=chat_id,
                         title=invoice["title"],
                         description=invoice["description"],
                         payload=invoice["payload"],
                         currency=invoice["currency"],
                         prices=invoice["prices"])

    def set_commands(self):
        commands = [
            ("start", "Start the bot and open the main menu"),
            ("menu", "Open the main menu"),
            ("add", "Add a Prediction, Coin, Wallet, NFT, or Alert"),
            ("wallets", "View the list of your tracked wallets"),
            ("track", "Track a wallet, e.g. /track 0x..."),
            ("price", "Token price — /price BNB (works in groups)"),
            ("calc", "Calculator — /calc 0.5 BTC or /calc 100*2.5"),
            ("xinfo", "User info — reply + xinfo, or xinfo @username"),
            ("untrack", "Stop tracking a wallet"),
            ("holders", "Holder concentration analysis for a token"),
            ("coins", "View the list of your tracked coins"),
            ("pricealert", "Set a price alert on a coin"),
            ("nft", "View your NFT collection watches"),
            ("gas", "View the current gas price and set gas alerts"),
            ("funding", "View funding rates and set funding alerts"),
            ("predictions", "View prediction markets that you track"),
            ("premium", "Premium: unlimited tracking"),
            ("referrals", "View your referrals and rewards"),
            ("settings", "Bot and tracking settings"),
            ("help", "View all commands and support information"),
        ]
        self.call("setMyCommands",
                  commands=[{"command": c, "description": d}
                            for c, d in commands])

    # ------------------------------------------------------------------
    # Inline keyboards (buttons get animated icons like the escrow bot)
    # ------------------------------------------------------------------
    def btn(self, text, cb=None, url=None):
        button = {"text": text}
        if cb:
            button["callback_data"] = cb
        if url:
            button["url"] = url
        for glyph in sorted(self.glyph_icons, key=len, reverse=True):
            if text.startswith(glyph):
                rest = text[len(glyph):].lstrip()
                if rest:
                    button["text"] = rest
                    button["icon_custom_emoji_id"] = self.glyph_icons[glyph]
                break
        return button

    def kb(self, rows):
        return {"inline_keyboard": rows}

    # ------------------------------------------------------------------
    # Conversation state (multi-step flows)
    # ------------------------------------------------------------------
    def set_state(self, key, kind, data=None):
        with self._states_lock:
            self._states[key] = {"kind": kind, "data": data or {},
                                 "ts": time.time()}

    def get_state(self, key):
        with self._states_lock:
            state = self._states.get(key)
            if state and time.time() - state["ts"] > 900:
                self._states.pop(key, None)
                return None
            return state

    def clear_state(self, key):
        with self._states_lock:
            self._states.pop(key, None)

    # ------------------------------------------------------------------
    # Screens. Each returns (text_template, keyboard).
    # ------------------------------------------------------------------
    def is_owner_key(self, key):
        """True when this chat key IS the owner, or the acting sender is."""
        return bool(self.owner_id) and (key == self.owner_id
                                        or self._actor_id == self.owner_id)

    def is_premium(self, key):
        # The owner (config owner_id) is never gated: unlimited wallets,
        # unlimited tracking, every feature unlocked.
        if self.is_owner_key(key):
            return True
        return self.db.is_premium(key)

    def plan_line(self, key):
        if self.is_owner_key(key):
            return "{i:gem} Plan: <b>Owner — unlimited</b>"
        if self.is_premium(key):
            return "{i:gem} Plan: <b>Premium</b>"
        return "{i:lock} Plan: <b>Free</b>"

    # ------------------------------------------------------------------
    # Must-join gate (@DexterBotsHub) — same pattern as the owner's
    # other bots: membership checked per interaction, leaving locks the
    # bot, rejoining unlocks it, user data is never deleted. The owner
    # is exempt. The bot is an admin of the channel, so Telegram's
    # "member not found" answer is authoritative (not a member); any
    # OTHER failure (network, bot removed from the channel, API outage)
    # fails OPEN and logs, so a misconfiguration can never lock every
    # user out.
    # ------------------------------------------------------------------
    GATE_CHANNEL = "@DexterBotsHub"
    GATE_URL = "https://t.me/DexterBotsHub"

    def gate_ok(self, user_id):
        if not user_id or user_id == self.owner_id:
            return True
        now = time.time()
        hit = self._gate_cache.get(user_id)
        if hit and now - hit[0] < 45:
            return hit[1]
        ok = True
        try:
            resp = requests.post(
                f"{self.api}/getChatMember",
                json={"chat_id": self.GATE_CHANNEL, "user_id": user_id},
                timeout=15)
            data = resp.json()
            if data.get("ok"):
                member = data.get("result") or {}
                status = member.get("status")
                ok = status in ("member", "administrator", "creator") \
                    or (status == "restricted"
                        and bool(member.get("is_member")))
            elif "member not found" in (data.get("description") or ""):
                ok = False  # admin bot + this answer = not a subscriber
            else:
                print(f"[gate] inconclusive check for {user_id}: "
                      f"{data.get('description')}")
        except (requests.RequestException, ValueError) as exc:
            print(f"[gate] membership check failed for {user_id}: {exc}")
            ok = True
        self._gate_cache[user_id] = (now, ok)
        return ok

    def gate_screen(self):
        text = ("{i:lock} <b>Members Only</b>\n\n"
                "Dexter CryptoTrack is free for members of our channel "
                "<b>Bots &amp; Services</b> (@DexterBotsHub).\n\n"
                "Join the channel, then tap <b>I Joined — Check "
                "Again</b>. Your wallets and settings are kept — "
                "nothing is deleted.")
        rows = [
            [self.btn("📣 Join Bots & Services", url=self.GATE_URL)],
            [self.btn("🔄 I Joined — Check Again", cb="gate:check")],
        ]
        return text, self.kb(rows)

    def screen_main(self, key):
        text = (
            "{i:wave} <b>Welcome to Dexter CryptoTrack!</b>\n\n"
            "{i:prediction} Monitor Polymarket prediction markets by sending links.\n"
            f"{{i:search}} Track wallets, coins &amp; NFTs across {len(chains.CHAINS)} networks — every major EVM chain, TRON and Solana.\n"
            "{i:bell} Instant transaction alerts — every token is shown, suspected scam tokens are tagged.\n\n"
            + self.plan_line(key)
        )
        rows = [
            [self.btn("🔮 Predictions", cb="p:list")],
            [self.btn("🔍 Tracking", cb="m:tracking"),
             self.btn("🎟 Referrals", cb="s:ref")],
            [self.btn("💎 Subscription", cb="s:prem"),
             self.btn("⚙️ Settings", cb="s:settings")],
            [self.btn("📣 Add Bot to Group",
                      url=f"https://t.me/{self.username}?startgroup=true")],
        ]
        return text, self.kb(rows)

    def screen_tracking(self, key):
        text = (
            "{i:search} <b>Track Market Events</b>\n\n"
            "Track Polymarket Events and on-chain activity on Coins, "
            "Wallets, NFTs and many more."
        )
        rows = [
            [self.btn("➕ Add", cb="m:add")],
            [self.btn("🔮 Predictions", cb="p:list")],
            [self.btn("🪙 Coins", cb="c:list"),
             self.btn("👛 Wallets", cb="w:list")],
            [self.btn("💎 NFTs", cb="n:list"),
             self.btn("👥 Holders", cb="h:ask")],
            [self.btn("⛽ Gas Price", cb="g:show"),
             self.btn("💹 Funding", cb="f:show")],
            [self.btn("↩️ Back", cb="m:main")],
        ]
        return text, self.kb(rows)

    def screen_add(self, key):
        text = "{i:plus} <b>Select what to add:</b>"
        rows = [
            [self.btn("🔮 Prediction", cb="p:add"),
             self.btn("🪙 Coin", cb="c:add")],
            [self.btn("👛 Wallet", cb="w:add"),
             self.btn("💎 NFT", cb="n:add")],
            [self.btn("⛽ Gas Alert", cb="g:set"),
             self.btn("💹 Funding Alert", cb="f:add")],
            [self.btn("↩️ Back", cb="m:tracking")],
        ]
        return text, self.kb(rows)

    # -- wallets ---------------------------------------------------------
    def screen_wallets(self, key):
        wallets = self.db.list_wallets(key)
        limit = int(self.cfg.get("free_wallet_limit", 15))
        if wallets:
            text = (f"{{i:wallet}} <b>Wallets Watchlist</b> ({len(wallets)})\n\n"
                    "Tap a wallet to manage it.")
        else:
            text = ("{i:wallet} <b>Wallets Watchlist</b>\n\n"
                    "You are not tracking any wallets yet.\n"
                    "Add a wallet to get instant transaction alerts.")
        if not self.is_premium(key):
            text += f"\n\nFree plan: {len(wallets)}/{limit} wallets"
        rows = []
        for w in wallets:
            label = w.get("label") or _short(w["address"])
            star = "⭐ " if w.get("favorite") else ""
            mute = " 🔕" if w.get("muted") else ""
            rows.append([self.btn(
                f"👛 {star}{label} · {CHAIN_LABEL.get(w['chain'], w['chain'])}{mute}",
                cb=f"w:card:{w['chain']}:{w['address']}")])
        rows.append([self.btn("➕ Add Wallet", cb="w:add")])
        rows.append([self.btn("↩️ Back", cb="m:tracking")])
        return text, self.kb(rows)

    def screen_wallet_card(self, key, chain, address):
        wallet = self.db.get_wallet(key, chain, address)
        if not wallet:
            return self.screen_wallets(key)
        label = wallet.get("label") or "Wallet"
        fav = "On" if wallet.get("favorite") else "Off"
        alerts_on = "Off" if wallet.get("muted") else "On"
        text = (
            f"{{i:wallet}} <b>{label}</b>\n"
            f"<code>{address}</code>\n"
            f"Network: {CHAIN_LABEL.get(chain, chain)}\n\n"
            f"⭐ Favorite: {fav}\n"
            f"{{i:bell}} Notifications: {alerts_on}"
        )
        cb = f"{chain}:{address}"
        rows = [
            [self.btn(f"⭐ Favorite: {fav}", cb=f"w:fav:{cb}"),
             self.btn(f"🔔 Notifications: {alerts_on}", cb=f"w:mute:{cb}")],
            [self.btn("✏️ Rename", cb=f"w:rename:{cb}"),
             self.btn("🗑 Delete", cb=f"w:del:{cb}")],
            [self.btn("↩️ Back to Wallets", cb="w:list")],
        ]
        return text, self.kb(rows)

    # -- coins -------------------------------------------------------------
    def screen_coins(self, key):
        coins = self.db.list_coins(key)
        timeout = self.cfg.get("request_timeout", 20)
        prices = marketdata.coingecko_prices(
            [c["ref"] for c in coins if c["source"] == "coingecko"], timeout)
        if coins:
            text = (f"{{i:token}} <b>Coins Watchlist</b> ({len(coins)})\n\n"
                    "Tap a coin to view it or set price alerts.")
        else:
            text = ("{i:token} <b>Coins Watchlist</b>\n\n"
                    "You are not tracking any coins yet.\n"
                    "Add a coin to watch its price and set alerts.")
        rows = []
        for coin in coins:
            data = prices.get(coin["ref"]) if coin["source"] == "coingecko" \
                else marketdata.coin_price(coin, timeout)
            price_txt = ""
            if data and data.get("price"):
                price_txt = f" — {_fmt_price(data['price'])}" \
                            f"{_fmt_change(data.get('change_24h'))}"
            rows.append([self.btn(
                f"🪙 {coin['symbol']} · {coin['name']}{price_txt}",
                cb=f"c:card:{coin['id']}")])
        rows.append([self.btn("➕ Add Coin", cb="c:add")])
        rows.append([self.btn("↩️ Back", cb="m:tracking")])
        return text, self.kb(rows)

    def screen_coin_card(self, key, coin_id):
        coin = self.db.get_coin(coin_id)
        if not coin or coin["user_id"] != key:
            return self.screen_coins(key)
        timeout = self.cfg.get("request_timeout", 20)
        data = marketdata.coin_price(coin, timeout)
        lines = [f"{{i:token}} <b>{coin['name']} ({coin['symbol']})</b>"]
        if data and data.get("price"):
            lines.append(f"Price: <b>{_fmt_price(data['price'])}</b>"
                         f"{_fmt_change(data.get('change_24h'))}")
        else:
            lines.append("Price: unavailable right now")
        if coin["source"] == "contract":
            lines.append(f"Network: {CHAIN_LABEL.get(coin['chain'], coin['chain'])}")
            lines.append(f"<code>{coin['ref']}</code>")
        alerts = self.db.list_price_alerts(key, coin_id)
        if alerts:
            lines.append("\n{i:bell} <b>Your price alerts:</b>")
            for a in alerts:
                if a.get("mode") == "pct":
                    sign = "+" if a["direction"] == "above" else "-"
                    lines.append(f"• {sign}{a['target_usd']:g}% move from "
                                 f"{_fmt_price(a.get('base_price'))}")
                else:
                    lines.append(f"• {a['direction']} {_fmt_price(a['target_usd'])}")
        rows = [[self.btn("🔔 Set Price Alert", cb=f"c:alert:{coin_id}")]]
        for a in alerts:
            rows.append([self.btn("🗑 Delete alert",
                                  cb=f"c:adel:{a['id']}:{coin_id}")])
        rows.append([self.btn("🗑 Remove Coin", cb=f"c:del:{coin_id}")])
        rows.append([self.btn("↩️ Back to Coins", cb="c:list")])
        return "\n".join(lines), self.kb(rows)

    # -- NFTs ---------------------------------------------------------------
    def screen_nfts(self, key):
        watches = self.db.list_nft_watches(key)
        if watches:
            text = (f"{{i:nft}} <b>NFT Collections Watchlist</b> ({len(watches)})\n\n"
                    "You get an alert whenever new transfers happen in a "
                    "watched collection.")
        else:
            text = ("{i:nft} <b>NFT Collections Watchlist</b>\n\n"
                    "You are not tracking any NFT collections yet.\n"
                    "Add a collection contract to watch its activity.")
        rows = []
        for w in watches:
            name = w.get("name") or _short(w["contract"])
            rows.append([self.btn(
                f"💎 {name} · {CHAIN_LABEL.get(w['chain'], w['chain'])}",
                cb=f"n:card:{w['id']}")])
        rows.append([self.btn("➕ Add NFT Collection", cb="n:add")])
        rows.append([self.btn("↩️ Back", cb="m:tracking")])
        return text, self.kb(rows)

    def screen_nft_card(self, key, watch_id):
        watch = next((w for w in self.db.list_nft_watches(key)
                      if w["id"] == watch_id), None)
        if not watch:
            return self.screen_nfts(key)
        name = watch.get("name") or "NFT Collection"
        text = (f"{{i:nft}} <b>{name}</b>\n"
                f"<code>{watch['contract']}</code>\n"
                f"Network: {CHAIN_LABEL.get(watch['chain'], watch['chain'])}\n\n"
                "Activity alerts are on: new mints, sales and transfers in "
                "this collection will be reported here.")
        rows = [
            [self.btn("🗑 Remove Collection", cb=f"n:del:{watch_id}")],
            [self.btn("↩️ Back to NFTs", cb="n:list")],
        ]
        return text, self.kb(rows)

    # -- gas ------------------------------------------------------------------
    def screen_gas(self, key):
        timeout = self.cfg.get("request_timeout", 20)
        gas = marketdata.eth_gas(timeout)
        bsc = marketdata.chain_gas_gwei("bsc", timeout)
        lines = ["{i:gas} <b>Gas Price</b>", ""]
        if gas:
            lines += [
                "<b>Ethereum</b>",
                f"🚀 Fast — {gas['fast']:.1f} gwei (~30 sec)",
                f"🚗 Normal — {gas['normal']:.1f} gwei (~2 min)",
                f"🐢 Slow — {gas['slow']:.1f} gwei (~10 min)",
            ]
        else:
            lines.append("Ethereum gas is unavailable right now.")
        if bsc is not None:
            lines.append(f"\n<b>BSC</b>: ~{bsc:.2f} gwei")
        alert = self.db.get_gas_alert(key)
        if alert:
            lines.append(f"\n{{i:bell}} Your gas alert: Ethereum fast gas at or "
                         f"below {alert['target_gwei']:g} gwei.")
        else:
            lines.append("\n{i:bell} Gas alert: not set.")
        rows = [[self.btn("🔄 Refresh", cb="g:show"),
                 self.btn("⛽ Set Gas Alert", cb="g:set")]]
        if alert:
            rows.append([self.btn("🗑 Remove Gas Alert", cb="g:del")])
        rows.append([self.btn("↩️ Back", cb="m:tracking")])
        return "\n".join(lines), self.kb(rows)

    # -- funding -----------------------------------------------------------------
    def screen_funding(self, key):
        timeout = self.cfg.get("request_timeout", 20)
        rates = marketdata.funding_rates(timeout=timeout)
        lines = ["{i:funding} <b>Funding Rates</b>",
                 "Binance USD-M futures, per interval (usually 8h).", ""]
        if rates:
            for symbol in marketdata.FUNDING_SYMBOLS:
                if symbol in rates:
                    lines.append(f"• {symbol}: <b>{rates[symbol] * 100:+.4f}%</b>")
        else:
            lines.append("Funding rates are unavailable right now.")
        alerts = self.db.list_funding_alerts(key)
        if alerts:
            lines.append("\n{i:bell} <b>Your funding alerts:</b>")
            for a in alerts:
                sign = "≥" if a["direction"] == "above" else "≤"
                lines.append(f"• {a['symbol']} {sign} {a['threshold']:g}%")
        rows = [[self.btn("➕ Set Funding Alert", cb="f:add")]]
        for a in alerts:
            rows.append([self.btn(f"🗑 {a['symbol']} alert",
                                  cb=f"f:del:{a['id']}")])
        rows.append([self.btn("↩️ Back", cb="m:tracking")])
        return "\n".join(lines), self.kb(rows)

    # -- predictions ---------------------------------------------------------------
    def screen_predictions(self, key):
        watches = self.db.list_poly_watches(key)
        if watches:
            text = (f"{{i:prediction}} <b>Prediction Markets</b> ({len(watches)})\n\n"
                    "Tap a market to view live odds. You are alerted when "
                    "odds move 5+ points or a market closes.")
        else:
            text = ("{i:prediction} <b>Prediction Markets</b>\n\n"
                    "You are not tracking any Prediction Markets yet.\n\n"
                    "To start tracking, send a Polymarket link or tap "
                    "Add Market.")
        rows = []
        for w in watches:
            title = (w.get("question") or w["slug"])[:38]
            rows.append([self.btn(f"🔮 {title}", cb=f"p:card:{w['id']}")])
        rows.append([self.btn("➕ Add Market", cb="p:add")])
        rows.append([self.btn("🟦 Trending Markets", cb="p:trend")])
        rows.append([self.btn("↩️ Back", cb="m:tracking")])
        return text, self.kb(rows)

    def screen_prediction_card(self, key, watch_id):
        watch = self.db.get_poly_watch(key, watch_id)
        if not watch:
            return self.screen_predictions(key)
        market = marketdata.polymarket_by_slug(
            watch["slug"], self.cfg.get("request_timeout", 20))
        lines = [f"{{i:prediction}} <b>{watch.get('question') or watch['slug']}</b>"]
        if market:
            for outcome, price in zip(market["outcomes"], market["prices"]):
                lines.append(f"• {outcome}: <b>{price * 100:.0f}%</b>")
            lines.append(f"\nVolume: {_fmt_usd(market['volume'])} · "
                         f"Liquidity: {_fmt_usd(market['liquidity'])}")
            if market["closed"]:
                lines.append("Status: closed")
        else:
            lines.append("Live odds are unavailable right now.")
        rows = [
            [self.btn("🔄 Refresh", cb=f"p:card:{watch_id}"),
             self.btn("🗑 Remove", cb=f"p:del:{watch_id}")],
            [self.btn("↩️ Back to Predictions", cb="p:list")],
        ]
        return "\n".join(lines), self.kb(rows)

    # -- premium / referrals / settings / help ---------------------------------------
    def premium_until(self, key):
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT premium_until FROM users WHERE user_id=?",
                (key,)).fetchone()
        return row["premium_until"] if row else 0

    def screen_premium(self, key):
        price = int(self.cfg.get("premium_price_stars", 100))
        days = int(self.cfg.get("premium_days", 30))
        limit = int(self.cfg.get("free_wallet_limit", 15))
        if self.is_owner_key(key):
            text = ("{i:gem} <b>Dexter CryptoTrack Premium</b>\n\n"
                    "{i:check} <b>Owner account</b> — unlimited wallets, "
                    "coins, NFT collections and prediction markets. "
                    "No expiry, no limits.")
            return text, self.kb([[self.btn("↩️ Back", cb="m:main")]])
        if self.is_premium(key):
            until = time.strftime("%d %b %Y",
                                  time.gmtime(self.premium_until(key)))
            text = (f"{{i:gem}} <b>Dexter CryptoTrack Premium</b>\n\n"
                    f"{{i:check}} Your Premium is active until {until}.\n"
                    "Unlimited wallets, coins, NFTs and prediction markets.")
            rows = [[self.btn("↩️ Back", cb="m:main")]]
        else:
            text = (
                "{i:gem} <b>Dexter CryptoTrack Premium</b>\n\n"
                f"Free plan: up to {limit} tracked wallets.\n"
                "<b>Premium: unlimited</b> wallets, coins, NFT collections "
                "and prediction markets.\n\n"
                f"Price: ⭐ {price} Stars / {days} days"
            )
            rows = [
                [self.btn(f"⭐ Buy Premium — {price} Stars", cb="pg:buy")],
                [self.btn("↩️ Back", cb="m:main")],
            ]
        return text, self.kb(rows)

    def _resolve_referrer(self, token):
        """Resolve a /start ref token to the referrer's user id.

        Accepted forms: DX_XOX-<id> (the auto-generated codes),
        a bare numeric id (legacy plain links), or — as a fallback —
        any custom code stored in the DB."""
        if not token:
            return None
        if token.isdigit():
            return int(token)
        if token.lower().startswith(REF_CODE_PREFIX.lower()):
            rest = token[len(REF_CODE_PREFIX):]
            if rest.isdigit():
                return int(rest)
        return self.db.find_user_by_ref_code(token)

    def referral_code(self, key):
        """Auto-generated referral code: DX_XOX-<telegram user id>."""
        return f"{REF_CODE_PREFIX}{key}"

    def referral_link(self, key):
        return f"https://t.me/{self.username}?start=ref_{self.referral_code(key)}"

    def screen_referrals(self, key, note=""):
        stats = self.db.referral_stats(key)
        link = self.referral_link(key)
        text = (
            "{i:referral} <b>Referral Program</b>\n\n"
            f"Earn <b>+{XOX_PER_REFERRAL} $XOX</b> for every new user "
            "who joins with your link. $XOX is the bot's in-app "
            "balance — convert it into Premium:\n"
            "• <b>50 $XOX</b> → 10 days Premium\n"
            "• <b>100 $XOX</b> → 30 days Premium\n\n"
            f"Your referral code: <code>{self.referral_code(key)}</code>\n"
            f"Your referral link:\n{link}\n\n"
            f"Referrals: <b>{stats['count']}</b>\n"
            f"Balance: <b>{stats['xox_balance']} $XOX</b>"
        )
        if note:
            text = note + "\n\n" + text
        rows = [
            [self.btn("📤 Share Referral Link",
                      url=f"https://t.me/share/url?url={link}")],
            [self.btn("🔄 50 $XOX → 10 days Premium", cb="ref:conv50"),
             self.btn("🔄 100 $XOX → 30 days Premium", cb="ref:conv100")],
            [self.btn("↩️ Back", cb="m:main")],
        ]
        return text, self.kb(rows)

    def screen_settings(self, key):
        wallets = self.db.count_wallets(key)
        limit = int(self.cfg.get("free_wallet_limit", 15))
        coins_n = len(self.db.list_coins(key))
        nfts = len(self.db.list_nft_watches(key))
        preds = len(self.db.list_poly_watches(key))
        plan = "Owner (unlimited)" if self.is_owner_key(key) else \
            ("Premium (unlimited)" if self.is_premium(key)
             else f"Free ({wallets}/{limit} wallets)")
        text = (
            "{i:settings} <b>Settings</b>\n\n"
            f"Plan: <b>{plan}</b>\n"
            f"{{i:wallet}} Wallets: {wallets}\n"
            f"{{i:token}} Coins: {coins_n}\n"
            f"{{i:nft}} NFT collections: {nfts}\n"
            f"{{i:prediction}} Prediction markets: {preds}"
        )
        rows = [
            [self.btn("💎 Premium", cb="s:prem"),
             self.btn("🎟 Referrals", cb="s:ref")],
            [self.btn("❓ Help", cb="h:show")],
            [self.btn("↩️ Main Menu", cb="m:main")],
        ]
        return text, self.kb(rows)

    def screen_help(self, key):
        text = (
            "{i:info} <b>Dexter CryptoTrack — Help</b>\n\n"
            "/start — Start the bot and open the main menu\n"
            "/menu — Open the main menu\n"
            "/add — Add a Prediction, Coin, Wallet, NFT, or Alert\n"
            "/wallets — View the list of your tracked wallets\n"
            "/track — Track a wallet, e.g. /track 0x...\n"
            "/untrack — Stop tracking a wallet\n"
            "/holders — Holder concentration analysis for a token\n"
            "/coins — View the list of your tracked coins\n"
            "/pricealert — Set a price alert on a coin\n"
            "/nft — View your NFT collection watches\n"
            "/gas — View the current gas price and set gas alerts\n"
            "/funding — View funding rates and set funding alerts\n"
            "/predictions — View prediction markets that you track\n"
            "/premium — Premium: unlimited tracking\n"
            "/referrals — View your referrals and rewards\n"
            "/settings — Bot and tracking settings\n\n"
            "You can also just send a wallet address or a Polymarket "
            "link in the chat — the bot will offer to track it.\n\n"
            "Every token transaction is shown, including suspected scam "
            "tokens (they get a ⚠️ tag with the reasons — nothing is "
            "hidden). Holder risk rule: if the top 70–80 holders control "
            "50%+ of a token's supply, it is flagged as a risk."
        )
        rows = [[self.btn("↩️ Main Menu", cb="m:main")]]
        return text, self.kb(rows)

    # ------------------------------------------------------------------
    # Shared add logic (used by flows, commands and quick-send)
    # ------------------------------------------------------------------
    def wallet_limit_reached(self, key):
        if self.is_premium(key):
            return False
        return self.db.count_wallets(key) >= int(
            self.cfg.get("free_wallet_limit", 15))

    def add_wallet_final(self, chat_id, key, chain, address, label=""):
        """Single-network add (commands / explicit chain hints)."""
        return self.add_wallets_final(
            chat_id, key,
            {"chains": [chain], "address": address, "skipped_format": []},
            label)

    def add_wallets_final(self, chat_id, key, data, label=""):
        """Insert the wallet on every selected network and confirm.

        Duplicates are reported, Free-limit overflow is reported (never
        silently dropped), and networks whose address format does not
        match (TRON/Solana picked for an EVM address) are explained.
        """
        address = data["address"]
        chain_list = data.get("chains") or []
        skipped_format = data.get("skipped_format") or []
        limit = int(self.cfg.get("free_wallet_limit", 15))
        added, already, blocked = [], [], []
        for chain in chain_list:
            if self.db.get_wallet(key, chain, address):
                already.append(chain)
            elif self.wallet_limit_reached(key):
                blocked.append(chain)
            else:
                self.db.add_wallet(key, chain, address, label)
                added.append(chain)
        name = label or _short(address)
        lines = ["{i:check} <b>Wallet Added</b>\n",
                 f"{{i:wallet}} {name}",
                 f"<code>{address}</code>"]
        if added:
            labels = ", ".join(CHAIN_LABEL.get(c, c) for c in added)
            lines.append(f"\n✅ Tracking on {len(added)} network(s): "
                         f"{labels}")
        if already:
            labels = ", ".join(CHAIN_LABEL.get(c, c) for c in already)
            lines.append(f"ℹ️ Already tracked on: {labels}")
        if blocked:
            labels = ", ".join(CHAIN_LABEL.get(c, c) for c in blocked)
            lines.append(f"\n{{i:lock}} Not added — Free plan limit "
                         f"({limit} wallets): {labels}\n"
                         "Premium = unlimited wallets on every network.")
        if skipped_format:
            labels = ", ".join(CHAIN_LABEL.get(c, c)
                               for c in skipped_format)
            lines.append(f"\n⚠️ {labels} use a different address "
                         "format — send that network's address "
                         "separately to track it there.")
        if added:
            lines.append("\nYou will now get an alert for every "
                         "transaction — deposits, withdrawals, token "
                         "transfers and NFT transfers.")
        rows = [
            [self.btn("➕ Add Another Wallet", cb="w:add")],
            [self.btn("👛 Wallets", cb="w:list"),
             self.btn("🔍 Tracking", cb="m:tracking")],
        ]
        if blocked:
            rows.insert(0, [self.btn("💎 View Premium", cb="s:prem")])
        return "\n".join(lines), self.kb(rows)

    def prompt_wallet_name(self, key, chain_list, address,
                           skipped_format=None):
        if isinstance(chain_list, str):
            chain_list = [chain_list]
        self.set_state(key, "await_wallet_name",
                       {"chains": list(chain_list), "address": address,
                        "skipped_format": list(skipped_format or [])})
        labels = ", ".join(CHAIN_LABEL.get(c, c) for c in chain_list)
        text = (
            "{i:check} <b>Wallet Address Accepted</b>\n\n"
            f"<code>{address}</code>\n"
            f"Networks: {labels}\n\n"
            "Enter a name for this wallet, or tap Skip to use the address."
        )
        rows = [
            [self.btn("⏭ Skip", cb="x:skipname")],
            [self.btn("↩️ Cancel", cb="m:tracking")],
        ]
        return text, self.kb(rows)

    def multi_picker(self, address, selected, warn=""):
        """Drops-style multi-select network picker -> (text, kb).

        Every network is a toggle button (✅ = selected); all EVM
        networks are pre-selected. One Done tap tracks the address on
        every selected network at once.
        """
        selected = set(selected)
        rows = []
        all_chains = list(chains.CHAINS)
        for i in range(0, len(all_chains), 2):
            row = []
            for c in all_chains[i:i + 2]:
                mark = "✅" if c in selected else "⬜"
                row.append(self.btn(f"{mark} {chains.PICKER_LABEL[c]}",
                                    cb=f"p:tgl:{c}"))
            rows.append(row)
        if len(selected) >= len(all_chains):
            rows.append([self.btn("Deselect All Networks", cb="p:none")])
        else:
            rows.append([self.btn("Select All Networks", cb="p:all")])
        rows.append([self.btn("❌ Cancel", cb="p:cancel"),
                     self.btn("☑️ Done", cb="p:done")])
        text = ("{i:wallet} <b>Select Networks</b>\n\n"
                f"<code>{address}</code>\n\n"
                "Tap networks to toggle them. The address will be "
                f"tracked on every selected network "
                f"({len(selected)} selected).")
        if warn:
            text += f"\n\n⚠️ {warn}"
        return text, self.kb(rows)

    def chain_picker(self, address, page=0):
        """Drops-style paginated EVM network picker -> (text, kb)."""
        all_chains = list(chains.EVM_CHAINS)
        per_page = 9
        pages = (len(all_chains) + per_page - 1) // per_page
        page = max(0, min(page, pages - 1))
        chunk = all_chains[page * per_page:(page + 1) * per_page]
        rows = []
        for i in range(0, len(chunk), 3):
            rows.append([self.btn(chains.CHAIN_LABEL[c],
                                  cb=f"x:chain:{c}")
                         for c in chunk[i:i + 3]])
        nav = []
        if page > 0:
            nav.append(self.btn("⬅️ Prev Networks",
                                cb=f"x:page:{page - 1}"))
        if page < pages - 1:
            nav.append(self.btn("Other Networks ➡️",
                                cb=f"x:page:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([self.btn("↩️ Cancel", cb="m:tracking")])
        text = ("{i:wallet} <b>Select the Network</b>\n\n"
                f"<code>{address}</code>\n\n"
                "This address format works on several networks. "
                "Which one should be tracked?")
        return text, self.kb(rows)

    def start_wallet_flow(self, key, address=None):
        """Begin (or continue) the Add Wallet flow. Returns (text, kb)."""
        if self.wallet_limit_reached(key):
            limit = int(self.cfg.get("free_wallet_limit", 15))
            text = (
                f"{{i:lock}} <b>Free Wallet Limit Reached</b>\n\n"
                f"The Free plan covers up to {limit} tracked wallets. "
                "Upgrade to Premium for unlimited tracking."
            )
            rows = [
                [self.btn("💎 View Premium", cb="s:prem")],
                [self.btn("↩️ Back", cb="w:list")],
            ]
            return text, self.kb(rows)
        if address:
            return self.wallet_address_received(key, address)
        self.set_state(key, "await_wallet_address")
        text = (
            "{i:wallet} <b>Send a Wallet Address</b>\n\n"
            "Send one wallet address to start tracking it.\n"
            f"Supported networks: {NETWORKS_LINE}."
        )
        rows = [[self.btn("↩️ Cancel", cb="m:tracking")]]
        return text, self.kb(rows)

    def wallet_address_received(self, key, text):
        parts = text.strip().split()
        chain_hint = None
        address = parts[-1] if parts else ""
        if len(parts) > 1 and parts[0].lower() in chains.CHAIN_ALIASES:
            chain_hint = chains.CHAIN_ALIASES[parts[0].lower()]
        chain = chain_hint or chains.detect_chain(address)
        if not chain:
            return ("{i:cross} That does not look like a supported wallet "
                    f"address. Send an EVM (0x...), TRON (T...) or Solana "
                    f"address — {len(chains.CHAINS)} networks are "
                    "supported.", None)
        address = chains.normalize(chain, address)
        if chain in EVM_CHAINS and not chain_hint:
            self.set_state(key, "await_wallet_chain",
                           {"address": address,
                            "selected": list(chains.EVM_CHAINS)})
            return self.multi_picker(address, list(chains.EVM_CHAINS))
        return self.prompt_wallet_name(key, [chain], address)

    def add_prediction_from_text(self, key, text):
        """Resolve a Polymarket link/slug and start watching it."""
        slug = marketdata.polymarket_slug_from_text(text)
        if not slug:
            return ("{i:cross} That link could not be read. Send a "
                    "Polymarket market or event link.", None)
        market = marketdata.polymarket_by_slug(
            slug, self.cfg.get("request_timeout", 20))
        if not market:
            return ("{i:cross} That market was not found on Polymarket. "
                    "Check the link and try again.", None)
        added = self.db.add_poly_watch(
            key, market["slug"], market["question"],
            json.dumps(market["outcomes"]), json.dumps(market["prices"]))
        watch = next((w for w in self.db.list_poly_watches(key)
                      if w["slug"] == market["slug"]), None)
        lines = [f"{{i:check}} <b>{'Prediction Added' if added else 'Already Tracking'}</b>",
                 f"\n{{i:prediction}} <b>{market['question']}</b>"]
        for outcome, price in zip(market["outcomes"], market["prices"]):
            lines.append(f"• {outcome}: <b>{price * 100:.0f}%</b>")
        lines.append(f"\nVolume: {_fmt_usd(market['volume'])} · "
                     f"Liquidity: {_fmt_usd(market['liquidity'])}")
        rows = []
        if watch:
            rows.append([self.btn("🔮 View Market",
                                  cb=f"p:card:{watch['id']}")])
        rows.append([self.btn("🔮 Predictions", cb="p:list"),
                     self.btn("↩️ Tracking", cb="m:tracking")])
        return "\n".join(lines), self.kb(rows)

    def holders_reply(self, key, args_text):
        parts = args_text.strip().split()
        if not parts:
            return None
        chain = "ethereum"
        contract = parts[-1]
        if len(parts) > 1 and parts[0].lower() in chains.CHAIN_ALIASES:
            chain = chains.CHAIN_ALIASES[parts[0].lower()]
        contract = chains.normalize(chain, contract)
        if chain not in EVM_CHAINS:
            return ("{i:info} Holder analysis is available for EVM "
                    "tokens.", None)
        result = holders.analyze(chain, contract,
                                 self.cfg.get("request_timeout", 20))
        report = holders.format_report(result) if result else None
        if report:
            return report, self.kb([[self.btn("↩️ Tracking",
                                               cb="m:tracking")]])
        if chain in chains.BLOCKSCOUT:
            msg = ("{i:cross} Holder data could not be loaded for that "
                   "token right now. Check the contract address and try "
                   "again.")
        else:
            msg = (f"{{i:info}} Holder lists need a live explorer index, "
                   f"which is not available for "
                   f"{chains.CHAIN_LABEL[chain]} right now. Wallet "
                   f"tracking on that network is unaffected.")
        return msg, self.kb([[self.btn("↩️ Tracking", cb="m:tracking")]])

    # ------------------------------------------------------------------
    # Callback queries (all menu navigation)
    # ------------------------------------------------------------------
    def show(self, chat_id, message_id, screen):
        text, markup = screen
        if message_id:
            self.edit(chat_id, message_id, text, markup)
        else:
            self.send(chat_id, text, markup)

    def handle_callback(self, query):
        """Callback entry point: an unexpected error must NEVER die
        silently (the 7 Dec wallet-add crash taught that) — log the
        traceback AND tell the user visibly."""
        try:
            return self._handle_callback(query)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            try:
                chat = (query.get("message") or {}).get("chat") or {}
                if chat.get("id"):
                    self.send(chat["id"],
                              "{i:cross} <b>Something went wrong</b> — "
                              "please try again, or send /start to reopen "
                              "the menu.")
            except Exception:  # noqa: BLE001
                pass

    def _handle_callback(self, query):
        data = query.get("data") or ""
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        message_id = message.get("message_id")
        key = chat_id  # private: == user id; groups: the group chat id
        user = query.get("from") or {}
        self.db.ensure_user(user.get("id", key),
                            user.get("username", ""))
        self.db.observe_user(user.get("id", key),
                             user.get("first_name", ""),
                             user.get("last_name", ""),
                             user.get("username", ""))
        self.answer_cb(query.get("id", ""))
        self._actor_id = user.get("id", key)
        parts = data.split(":")
        head = parts[0]

        def go(screen):
            self.show(chat_id, message_id, screen)

        # -- must-join gate --------------------------------------------
        if data == "gate:check":
            self._gate_cache.pop(self._actor_id, None)
            if self.gate_ok(self._actor_id):
                return go(self.screen_main(key))
            return go(self.gate_screen())
        if not self.gate_ok(self._actor_id):
            return go(self.gate_screen())

        # -- navigation ------------------------------------------------
        if data == "m:main":
            self.clear_state(key)
            return go(self.screen_main(key))
        if data == "m:tracking":
            self.clear_state(key)
            return go(self.screen_tracking(key))
        if data == "m:add":
            self.clear_state(key)
            return go(self.screen_add(key))
        if data == "s:prem":
            return go(self.screen_premium(key))
        if data == "s:ref":
            self.clear_state(key)
            return go(self.screen_referrals(key))
        if data in ("ref:conv50", "ref:conv100"):
            cost = 50 if data == "ref:conv50" else 100
            days = XOX_CONVERT[cost]
            ok, info = self.db.convert_xox(key, cost, days)
            if ok:
                until = time.strftime("%d %b %Y", time.gmtime(info))
                note = (f"{{i:check}} <b>Converted {cost} $XOX</b> — "
                        f"Premium extended by {days} days "
                        f"(until {until}).")
            else:
                note = (f"{{i:cross}} Not enough $XOX: you have "
                        f"<b>{info} $XOX</b> — you need "
                        f"{cost - info} more for {days} days of Premium.")
            return go(self.screen_referrals(key, note))
        if data == "s:settings":
            return go(self.screen_settings(key))
        if data == "h:show":
            return go(self.screen_help(key))
        if data == "pg:buy":
            if chat.get("type") != "private":
                return self.send(chat_id, "{i:info} Premium is bought in a "
                                          "private chat with the bot.")
            self.send_invoice(chat_id)
            return
        # -- wallets -----------------------------------------------------
        if data == "w:list":
            self.clear_state(key)
            return go(self.screen_wallets(key))
        if data == "w:add":
            return go(self.start_wallet_flow(key))
        if head == "w" and len(parts) >= 4 and parts[1] in (
                "card", "fav", "mute", "rename", "del", "delok"):
            action, chain, address = parts[1], parts[2], parts[3]
            wallet = self.db.get_wallet(key, chain, address)
            if not wallet:
                return go(self.screen_wallets(key))
            if action == "card":
                return go(self.screen_wallet_card(key, chain, address))
            if action == "fav":
                self.db.set_wallet_flag(key, chain, address, "favorite",
                                        not wallet.get("favorite"))
                return go(self.screen_wallet_card(key, chain, address))
            if action == "mute":
                self.db.set_wallet_flag(key, chain, address, "muted",
                                        not wallet.get("muted"))
                return go(self.screen_wallet_card(key, chain, address))
            if action == "rename":
                self.set_state(key, "await_rename",
                               {"chain": chain, "address": address})
                text = ("{i:token} <b>Rename Wallet</b>\n\n"
                        f"<code>{address}</code>\n\n"
                        "Send the new name for this wallet.")
                return go((text, self.kb(
                    [[self.btn("↩️ Cancel", cb=f"w:card:{chain}:{address}")]])))
            if action == "del":
                text = ("{i:warning} <b>Delete this wallet?</b>\n\n"
                        f"<code>{address}</code>\n"
                        f"Network: {CHAIN_LABEL.get(chain, chain)}\n\n"
                        "Its alerts will stop. This cannot be undone.")
                rows = [
                    [self.btn("❌ Yes, Delete",
                              cb=f"w:delok:{chain}:{address}")],
                    [self.btn("↩️ Cancel", cb=f"w:card:{chain}:{address}")],
                ]
                return go((text, self.kb(rows)))
            if action == "delok":
                self.db.remove_wallet_by(key, chain, address)
                return go(self.screen_wallets(key))
        if head == "p":
            state = self.get_state(key)
            if not state or state["kind"] != "await_wallet_chain":
                return go(self.screen_main(key))
            data = dict(state["data"])
            selected = list(data.get("selected") or [])
            action = parts[1] if len(parts) > 1 else ""
            if action == "tgl" and len(parts) == 3 \
                    and parts[2] in chains.CHAINS:
                if parts[2] in selected:
                    selected.remove(parts[2])
                else:
                    selected.append(parts[2])
                data["selected"] = selected
                self.set_state(key, "await_wallet_chain", data)
                return go(self.multi_picker(data["address"], selected))
            if action == "all":
                data["selected"] = list(chains.CHAINS)
                self.set_state(key, "await_wallet_chain", data)
                return go(self.multi_picker(data["address"],
                                            data["selected"]))
            if action == "none":
                data["selected"] = []
                self.set_state(key, "await_wallet_chain", data)
                return go(self.multi_picker(data["address"], []))
            if action == "cancel":
                self.clear_state(key)
                return go(self.screen_tracking(key))
            if action == "done":
                evm_selected = [c for c in chains.EVM_CHAINS
                                if c in selected]
                other = [c for c in ("tron", "solana") if c in selected]
                if not evm_selected and not other:
                    return go(self.multi_picker(
                        data["address"], selected,
                        warn="Select at least one network first."))
                if not evm_selected:
                    self.clear_state(key)
                    labels = ", ".join(CHAIN_LABEL[c] for c in other)
                    return go((
                        "{i:info} <b>Different Address Format</b>\n\n"
                        f"{labels} addresses do not look like "
                        f"<code>{data['address']}</code>. Send the "
                        f"{labels} address itself and it will be "
                        "tracked there.",
                        self.kb([[self.btn("🔍 Tracking",
                                           cb="m:tracking")]])))
                self.clear_state(key)
                return go(self.prompt_wallet_name(
                    key, evm_selected, data["address"],
                    skipped_format=other))
            return go(self.screen_main(key))
        if data == "x:skipname":
            state = self.get_state(key)
            if state and state["kind"] == "await_wallet_name":
                self.clear_state(key)
                return go(self.add_wallets_final(
                    chat_id, key, state["data"], ""))
            return go(self.screen_main(key))
        if head == "x" and len(parts) == 3 and parts[1] == "page":
            state = self.get_state(key)
            if state and state["kind"] == "await_coin_chain":
                try:
                    page = int(parts[2])
                except ValueError:
                    page = 0
                return go(self.chain_picker(state["data"]["address"],
                                            page))
            return go(self.screen_main(key))
        if head == "x" and len(parts) == 3 and parts[1] == "chain":
            state = self.get_state(key)
            if state and state["kind"] == "await_coin_chain":
                return self._coin_contract_finish(chat_id, message_id, key,
                                                  parts[2],
                                                  state["data"]["address"])
            return go(self.screen_main(key))
        # -- coins ---------------------------------------------------------
        if data == "c:list":
            self.clear_state(key)
            return go(self.screen_coins(key))
        if data == "c:add":
            self.set_state(key, "await_coin_query")
            text = ("{i:token} <b>Add a Coin</b>\n\n"
                    "Enter the coin symbol or name (e.g. BTC, LINK), "
                    "or send a token contract address.")
            return go((text, self.kb(
                [[self.btn("↩️ Cancel", cb="m:tracking")]])))
        if head == "c" and len(parts) >= 3 and parts[1] == "card":
            return go(self.screen_coin_card(key, int(parts[2])))
        if head == "c" and len(parts) >= 3 and parts[1] == "del":
            self.db.remove_coin(key, int(parts[2]))
            return go(self.screen_coins(key))
        if head == "c" and len(parts) >= 4 and parts[1] == "adel":
            self.db.delete_price_alert(key, int(parts[2]))
            return go(self.screen_coin_card(key, int(parts[3])))
        if head == "c" and len(parts) >= 3 and parts[1] == "pick":
            state = self.get_state(key)
            results = (state or {}).get("data", {}).get("results", {})
            info = results.get(parts[2])
            if not info:
                return go(self.screen_coins(key))
            self.clear_state(key)
            self.db.add_coin(key, "coingecko", parts[2], "",
                             info["symbol"], info["name"])
            coin = next((c for c in self.db.list_coins(key)
                         if c["source"] == "coingecko"
                         and c["ref"] == parts[2]), None)
            if coin:
                return go(self.screen_coin_card(key, coin["id"]))
            return go(self.screen_coins(key))
        if head == "c" and len(parts) >= 3 and parts[1] == "alert":
            coin_id = int(parts[2])
            text = ("{i:bell} <b>Set a Price Alert</b>\n\n"
                    "What kind of alert do you want?")
            rows = [
                [self.btn("🎯 Target Price", cb=f"c:amode:{coin_id}:target"),
                 self.btn("📊 % Change", cb=f"c:amode:{coin_id}:pct")],
                [self.btn("↩️ Back", cb=f"c:card:{coin_id}")],
            ]
            return go((text, self.kb(rows)))
        if head == "c" and len(parts) >= 4 and parts[1] == "amode":
            coin_id, mode = int(parts[2]), parts[3]
            if mode == "target":
                ask = "Alert when the price goes:"
            else:
                ask = "Alert when the price moves:"
            rows = [
                [self.btn("↗️ Above / Up", cb=f"c:adir:{coin_id}:{mode}:above"),
                 self.btn("↘️ Below / Down", cb=f"c:adir:{coin_id}:{mode}:below")],
                [self.btn("↩️ Back", cb=f"c:card:{coin_id}")],
            ]
            return go((f"{{i:bell}} <b>Set a Price Alert</b>\n\n{ask}",
                       self.kb(rows)))
        if head == "c" and len(parts) >= 5 and parts[1] == "adir":
            coin_id, mode, direction = int(parts[2]), parts[3], parts[4]
            self.set_state(key, "await_alert_value",
                           {"coin_id": coin_id, "mode": mode,
                            "direction": direction})
            if mode == "target":
                prompt = "Enter the target price in USD (e.g. 95000):"
            else:
                prompt = "Enter the percentage (e.g. 5 for a 5% move):"
            return go((f"{{i:bell}} <b>Set a Price Alert</b>\n\n{prompt}",
                       self.kb([[self.btn(
                           "↩️ Cancel", cb=f"c:card:{coin_id}")]])))
        # -- NFTs ------------------------------------------------------------
        if data == "n:list":
            self.clear_state(key)
            return go(self.screen_nfts(key))
        if data == "n:add":
            self.set_state(key, "await_nft")
            text = ("{i:nft} <b>Add an NFT Collection</b>\n\n"
                    "Send the collection contract address.\n"
                    "Ethereum is the default — for another network, "
                    "start with the chain, e.g. <code>bsc 0x...</code>")
            return go((text, self.kb(
                [[self.btn("↩️ Cancel", cb="m:tracking")]])))
        if head == "n" and len(parts) >= 3 and parts[1] == "card":
            return go(self.screen_nft_card(key, int(parts[2])))
        if head == "n" and len(parts) >= 3 and parts[1] == "del":
            self.db.remove_nft_watch(key, int(parts[2]))
            return go(self.screen_nfts(key))
        # -- gas ----------------------------------------------------------------
        if data == "g:show":
            self.clear_state(key)
            return go(self.screen_gas(key))
        if data == "g:set":
            self.set_state(key, "await_gas")
            text = ("{i:gas} <b>Set a Gas Alert</b>\n\n"
                    "Enter the Ethereum gas price in gwei. You will be "
                    "alerted when the fast gas price drops to it or below.")
            return go((text, self.kb(
                [[self.btn("↩️ Cancel", cb="g:show")]])))
        if data == "g:del":
            self.db.clear_gas_alert(key)
            return go(self.screen_gas(key))
        # -- funding ---------------------------------------------------------------
        if data == "f:show":
            self.clear_state(key)
            return go(self.screen_funding(key))
        if data == "f:add":
            self.set_state(key, "await_funding_symbol")
            text = ("{i:funding} <b>Set a Funding Alert</b>\n\n"
                    "Enter the futures pair symbol (e.g. BTCUSDT):")
            return go((text, self.kb(
                [[self.btn("↩️ Cancel", cb="f:show")]])))
        if head == "f" and len(parts) >= 3 and parts[1] == "del":
            self.db.delete_funding_alert(key, int(parts[2]))
            return go(self.screen_funding(key))
        if head == "f" and len(parts) == 3 and parts[1] == "dir":
            state = self.get_state(key)
            if state and state["kind"] == "await_funding_value":
                state["data"]["direction"] = parts[2]
                self.set_state(key, "await_funding_value", state["data"])
                text = ("{i:funding} <b>Set a Funding Alert</b>\n\n"
                        "Enter the funding rate in % (e.g. 0.05):")
                return go((text, self.kb(
                    [[self.btn("↩️ Cancel", cb="f:show")]])))
            return go(self.screen_funding(key))
        # -- predictions --------------------------------------------------------------
        if data == "p:list":
            self.clear_state(key)
            return go(self.screen_predictions(key))
        if data == "p:add":
            self.set_state(key, "await_poly")
            text = ("{i:prediction} <b>Add a Prediction Market</b>\n\n"
                    "Send a Polymarket market or event link.")
            return go((text, self.kb(
                [[self.btn("↩️ Cancel", cb="p:list")]])))
        if data == "p:trend":
            return go(self.screen_trending(key))
        if head == "p" and len(parts) >= 3 and parts[1] == "card":
            return go(self.screen_prediction_card(key, int(parts[2])))
        if head == "p" and len(parts) >= 3 and parts[1] == "del":
            self.db.remove_poly_watch(key, int(parts[2]))
            return go(self.screen_predictions(key))
        if head == "p" and len(parts) >= 3 and parts[1] == "tadd":
            state = self.get_state(key)
            slugs = (state or {}).get("data", {}).get("slugs", [])
            try:
                slug = slugs[int(parts[2])]
            except (ValueError, IndexError):
                return go(self.screen_predictions(key))
            text, markup = self.add_prediction_from_text(key, slug)
            return self.send(chat_id, text, markup)
        # -- holders ---------------------------------------------------------------------
        if data == "h:ask":
            self.set_state(key, "await_holders")
            text = ("{i:holders} <b>Holder Analysis</b>\n\n"
                    "Send a token contract address. For another "
                    "network, start with the chain, e.g. "
                    "<code>bsc 0x...</code> "
                    "(Ethereum is the default).")
            return go((text, self.kb(
                [[self.btn("↩️ Cancel", cb="m:tracking")]])))
        return go(self.screen_main(key))

    def screen_trending(self, key):
        markets = marketdata.polymarket_trending(
            8, self.cfg.get("request_timeout", 20))
        if not markets:
            text = ("{i:prediction} <b>Trending Markets</b>\n\n"
                    "Trending markets are unavailable right now.")
            return text, self.kb([[self.btn("↩️ Back", cb="p:list")]])
        self.set_state(key, "trending",
                       {"slugs": [m["slug"] for m in markets]})
        lines = ["{i:prediction} <b>Trending Markets</b>",
                 "Top markets by 24h volume. Tap to start tracking.", ""]
        rows = []
        for idx, m in enumerate(markets):
            yes = ""
            if m["outcomes"] and m["prices"]:
                yes = f" · {m['outcomes'][0]} {m['prices'][0] * 100:.0f}%"
            lines.append(f"{idx + 1}. {m['question'][:60]}")
            rows.append([self.btn(
                f"🔮 {m['question'][:34]} — {_fmt_usd(m['volume'])}{yes}",
                cb=f"p:tadd:{idx}")])
        rows.append([self.btn("↩️ Back", cb="p:list")])
        return "\n".join(lines), self.kb(rows)

    def _coin_contract_finish(self, chat_id, message_id, key, chain, address):
        info = marketdata.contract_coin_info(
            chain, address, self.cfg.get("request_timeout", 20))
        if not info:
            text = ("{i:cross} No market was found for that contract, so "
                    "the coin cannot be priced. Check the address/chain "
                    "and try again.")
            return self.show(chat_id, message_id,
                             (text, self.kb([[self.btn(
                                 "↩️ Back", cb="c:list")]])))
        self.clear_state(key)
        self.db.add_coin(key, "contract", address, chain,
                         info["symbol"], info["name"])
        coin = next((c for c in self.db.list_coins(key)
                     if c["source"] == "contract" and c["ref"] == address
                     and c["chain"] == chain), None)
        if coin:
            return self.show(chat_id, message_id,
                             self.screen_coin_card(key, coin["id"]))
        return self.show(chat_id, message_id, self.screen_coins(key))

    # ------------------------------------------------------------------
    # Text messages: state flows first, then commands, then quick-send
    # ------------------------------------------------------------------
    def handle_state_text(self, chat_id, key, state, text):
        kind = state["kind"]
        timeout = self.cfg.get("request_timeout", 20)
        if kind == "await_wallet_address":
            result_text, markup = self.wallet_address_received(key, text)
            if markup is None:  # invalid address — stay in the flow
                return self.send(chat_id, result_text)
            return self.send(chat_id, result_text, markup)
        if kind == "await_wallet_name":
            self.clear_state(key)
            label = text.strip()[:40]
            result = self.add_wallets_final(chat_id, key,
                                            state["data"], label)
            return self.send(chat_id, result[0], result[1])
        if kind == "await_rename":
            self.clear_state(key)
            self.db.rename_wallet(key, state["data"]["chain"],
                                  state["data"]["address"],
                                  text.strip()[:40])
            screen = self.screen_wallet_card(key, state["data"]["chain"],
                                             state["data"]["address"])
            return self.send(chat_id, screen[0], screen[1])
        if kind == "await_coin_query":
            return self._coin_query(chat_id, key, text)
        if kind == "await_alert_value":
            return self._alert_value(chat_id, key, state, text)
        if kind == "await_nft":
            return self._nft_add(chat_id, key, text)
        if kind == "await_gas":
            try:
                target = float(text.strip().replace(",", "."))
                if target <= 0:
                    raise ValueError
            except ValueError:
                return self.send(chat_id, "{i:cross} Send a gas price in "
                                          "gwei, e.g. 12.")
            self.clear_state(key)
            self.db.set_gas_alert(key, target)
            screen = self.screen_gas(key)
            return self.send(chat_id, screen[0], screen[1])
        if kind == "await_funding_symbol":
            symbol = text.strip().upper().replace("/", "")
            if not re.fullmatch(r"[A-Z0-9]{5,20}", symbol):
                return self.send(chat_id, "{i:cross} Send a pair symbol "
                                          "like BTCUSDT.")
            self.set_state(key, "await_funding_value",
                           {"symbol": symbol})
            rows = [
                [self.btn("↗️ Rate ≥ threshold", cb="f:dir:above"),
                 self.btn("↘️ Rate ≤ threshold", cb="f:dir:below")],
                [self.btn("↩️ Cancel", cb="f:show")],
            ]
            return self.send(
                chat_id,
                f"{{i:funding}} <b>Funding Alert — {symbol}</b>\n\n"
                "Alert when the funding rate is:", self.kb(rows))
        if kind == "await_funding_value":
            try:
                threshold = float(text.strip().replace(",", "."))
            except ValueError:
                return self.send(chat_id, "{i:cross} Send the rate in %, "
                                          "e.g. 0.05.")
            self.clear_state(key)
            self.db.add_funding_alert(key, state["data"]["symbol"],
                                      state["data"].get("direction",
                                                         "above"),
                                      threshold)
            screen = self.screen_funding(key)
            return self.send(chat_id, screen[0], screen[1])
        if kind == "await_poly":
            self.clear_state(key)
            result_text, markup = self.add_prediction_from_text(key, text)
            return self.send(chat_id, result_text, markup)
        if kind == "await_holders":
            self.clear_state(key)
            result = self.holders_reply(key, text)
            if result:
                return self.send(chat_id, result[0], result[1])
            return self.send(chat_id, "{i:cross} Send a token contract "
                                      "address.")
        return self.send(chat_id, "{i:info} That step expired — open the "
                                  "menu again with /menu.")

    def _coin_query(self, chat_id, key, text):
        timeout = self.cfg.get("request_timeout", 20)
        query = text.strip()
        parts = query.split()
        address = parts[-1] if parts else ""
        chain_hint = None
        if len(parts) > 1 and parts[0].lower() in chains.CHAIN_ALIASES:
            chain_hint = chains.CHAIN_ALIASES[parts[0].lower()]
        chain = chains.detect_chain(address)
        if chain:  # a contract address was sent
            address = chains.normalize(chain_hint or chain, address)
            use_chain = chain_hint or chain
            if use_chain in EVM_CHAINS and not chain_hint:
                self.set_state(key, "await_coin_chain",
                               {"address": address})
                text, markup = self.chain_picker(address)
                return self.send(chat_id, text, markup)
            info = marketdata.contract_coin_info(use_chain, address, timeout)
            if not info:
                return self.send(chat_id, "{i:cross} No market was found "
                                          "for that contract.")
            self.clear_state(key)
            self.db.add_coin(key, "contract", address, use_chain,
                             info["symbol"], info["name"])
            coin = next((c for c in self.db.list_coins(key)
                         if c["source"] == "contract"
                         and c["ref"] == address
                         and c["chain"] == use_chain), None)
            if coin:
                screen = self.screen_coin_card(key, coin["id"])
                return self.send(chat_id, screen[0], screen[1])
            screen = self.screen_coins(key)
            return self.send(chat_id, screen[0], screen[1])
        results = marketdata.coingecko_search(query, timeout)
        if not results:
            return self.send(chat_id, "{i:cross} No coins matched that. "
                                      "Try another name or symbol, or "
                                      "send a contract address.")
        self.set_state(key, "coin_results",
                       {"results": {r["id"]: r for r in results}})
        prices = marketdata.coingecko_prices([r["id"] for r in results],
                                             timeout)
        rows = []
        for r in results:
            price = prices.get(r["id"], {}).get("price")
            rank = f" · #{r['rank']}" if r.get("rank") else ""
            price_txt = f" · {_fmt_price(price)}" if price else ""
            rows.append([self.btn(
                f"🪙 {r['name']} ({r['symbol']}){rank}{price_txt}",
                cb=f"c:pick:{r['id']}")])
        rows.append([self.btn("↩️ Cancel", cb="c:list")])
        return self.send(chat_id,
                         "{i:search} <b>Select a Coin:</b>", self.kb(rows))

    def _alert_value(self, chat_id, key, state, text):
        timeout = self.cfg.get("request_timeout", 20)
        try:
            value = float(text.strip().replace(",", "").replace("$", ""))
            if value <= 0:
                raise ValueError
        except ValueError:
            return self.send(chat_id, "{i:cross} Send a number, e.g. "
                                      "95000 or 5.")
        coin = self.db.get_coin(state["data"]["coin_id"])
        if not coin:
            self.clear_state(key)
            screen = self.screen_coins(key)
            return self.send(chat_id, screen[0], screen[1])
        base_price = 0.0
        if state["data"]["mode"] == "pct":
            data = marketdata.coin_price(coin, timeout)
            if not data or not data.get("price"):
                return self.send(chat_id, "{i:cross} The current price "
                                          "could not be loaded — try "
                                          "again in a moment.")
            base_price = float(data["price"])
        self.clear_state(key)
        self.db.add_price_alert(
            key, coin["id"], coin["symbol"], coin["source"], coin["ref"],
            coin["chain"], state["data"]["direction"], state["data"]["mode"],
            value, base_price)
        screen = self.screen_coin_card(key, coin["id"])
        return self.send(chat_id,
                         "{i:check} <b>Price alert set.</b>\n\n"
                         + screen[0], screen[1])

    def _nft_add(self, chat_id, key, text):
        parts = text.strip().split()
        chain = "ethereum"
        contract = parts[-1] if parts else ""
        if len(parts) > 1 and parts[0].lower() in chains.CHAIN_ALIASES:
            chain = chains.CHAIN_ALIASES[parts[0].lower()]
        if chain not in EVM_CHAINS or not chains.detect_chain(contract):
            return self.send(chat_id, "{i:cross} Send an EVM collection "
                                      "contract address (any supported "
                                      "EVM network). Solana NFT collections "
                                      "are not supported yet.")
        contract = chains.normalize(chain, contract)
        _symbol, name, _dec = chains._token_meta(
            chain, contract, self.cfg.get("request_timeout", 20))
        self.clear_state(key)
        self.db.add_nft_watch(key, chain, contract, name)
        screen = self.screen_nfts(key)
        return self.send(chat_id, "{i:check} <b>NFT collection added.</b>"
                                  "\n\n" + screen[0], screen[1])

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    def handle_command(self, chat_id, key, user_id, command, args, chat_type):
        timeout = self.cfg.get("request_timeout", 20)
        if command == "/xinfo":
            return self._send_user_info(chat_id, args)
        if command == "/price":
            query = (args or "").strip()
            if not query:
                return self.send(chat_id, "{i:chart} Usage: "
                                          "<b>/price &lt;symbol or "
                                          "contract&gt;</b> — e.g. "
                                          "/price BNB, or just type "
                                          "$BNB in any chat with the bot.")
            return self._send_price(chat_id, query)
        if command == "/calc":
            expr = (args or "").strip()
            if not expr:
                return self.send(chat_id, "{i:calc} Usage: "
                                          "<b>/calc &lt;expression&gt;</b>"
                                          " — e.g. /calc 0.5 BTC, "
                                          "/calc 100 USDT in BNB, "
                                          "/calc 100*2.5")
            reply = self._calc_reply(expr, explicit=True)
            return self.send(chat_id, reply or
                             "{i:calc} Couldn't calculate that. Try "
                             "<b>0.5 BTC</b>, <b>100 USDT in BNB</b> or "
                             "<b>100*2.5</b>.")
        if command in ("/start", "/menu"):
            screen = self.screen_main(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/add":
            screen = self.screen_add(key)
            return self.send(chat_id, screen[0], screen[1])
        if command in ("/wallets", "/list"):
            screen = self.screen_wallets(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/track":
            if not args:
                screen = self.start_wallet_flow(key)
                return self.send(chat_id, screen[0], screen[1])
            if self.wallet_limit_reached(key):
                screen = self.start_wallet_flow(key)
                return self.send(chat_id, screen[0], screen[1])
            parts = args.split()
            chain_hint = None
            address = parts[-1]
            if len(parts) > 1 and parts[0].lower() in chains.CHAIN_ALIASES:
                chain_hint = chains.CHAIN_ALIASES[parts[0].lower()]
            chain = chain_hint or chains.detect_chain(address)
            if not chain:
                return self.send(chat_id, "{i:cross} That does not look "
                                          "like a supported wallet "
                                          "address.")
            address = chains.normalize(chain, address)
            label = ""
            screen = self.add_wallet_final(chat_id, key, chain, address,
                                           label)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/untrack":
            if not args:
                screen = self.screen_wallets(key)
                return self.send(chat_id, screen[0], screen[1])
            address = args.split()[-1]
            if self.db.remove_wallet(key, address):
                return self.send(chat_id, "{i:check} Stopped tracking "
                                          f"<code>{address}</code>.")
            return self.send(chat_id, "{i:cross} That wallet is not in "
                                      "your list.")
        if command == "/holders":
            if not args:
                self.set_state(key, "await_holders")
                return self.send(chat_id, "{i:holders} <b>Holder "
                                          "Analysis</b>\n\nSend a token "
                                          "contract address (Ethereum "
                                          "default; prefix with bsc/base "
                                          "for other chains).")
            result = self.holders_reply(key, args)
            if result:
                return self.send(chat_id, result[0], result[1])
        if command == "/coins":
            screen = self.screen_coins(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/pricealert":
            parts = args.split()
            if len(parts) >= 3:  # legacy: /pricealert <contract> <above|below> <usd>
                contract = parts[0]
                direction = parts[1].lower()
                try:
                    target = float(parts[2])
                except ValueError:
                    target = 0
                chain = chains.detect_chain(contract) or "bsc"
                if direction in ("above", "below") and target > 0:
                    contract = chains.normalize(chain, contract)
                    info = marketdata.contract_coin_info(chain, contract,
                                                         timeout)
                    symbol = info["symbol"] if info else "?"
                    name = info["name"] if info else ""
                    self.db.add_coin(key, "contract", contract, chain,
                                     symbol, name)
                    coin = next((c for c in self.db.list_coins(key)
                                 if c["source"] == "contract"
                                 and c["ref"] == contract), None)
                    self.db.add_price_alert(
                        key, coin["id"] if coin else 0, symbol, "contract",
                        contract, chain, direction, "target", target, 0.0)
                    return self.send(chat_id, "{i:check} <b>Price alert "
                                              f"set</b> — {symbol} "
                                              f"{direction} "
                                              f"{_fmt_price(target)}.")
            screen = self.screen_coins(key)
            return self.send(chat_id,
                             "{i:bell} Pick a coin, then tap "
                             "<b>Set Price Alert</b>.\n\n" + screen[0],
                             screen[1])
        if command == "/nft":
            if args:
                return self._nft_add(chat_id, key, args)
            screen = self.screen_nfts(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/gas":
            screen = self.screen_gas(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/funding":
            screen = self.screen_funding(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/predictions":
            screen = self.screen_predictions(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/premium":
            screen = self.screen_premium(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/referrals":
            screen = self.screen_referrals(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/settings":
            screen = self.screen_settings(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/help":
            screen = self.screen_help(key)
            return self.send(chat_id, screen[0], screen[1])
        if command == "/grantpremium":
            if user_id != self.owner_id or chat_type != "private":
                return
            parts = args.split()
            if len(parts) != 2:
                return self.send(chat_id, "Usage: /grantpremium "
                                          "&lt;user_id&gt; &lt;days&gt;")
            try:
                target_id, days = int(parts[0]), int(parts[1])
            except ValueError:
                return self.send(chat_id, "Usage: /grantpremium "
                                          "&lt;user_id&gt; &lt;days&gt;")
            self.db.ensure_user(target_id)
            until = self.db.grant_premium(target_id, days)
            when = time.strftime("%d %b %Y", time.gmtime(until))
            self.send(chat_id, f"{{i:check}} Premium granted to "
                               f"{target_id} for {days} days "
                               f"(until {when}).")
            self.send(target_id, "{i:gem} <b>Premium activated!</b> "
                                 f"You now have unlimited tracking for "
                                 f"{days} days (until {when}).")
            return
        screen = self.screen_help(key)
        return self.send(chat_id, screen[0], screen[1])

    # ------------------------------------------------------------------
    # Update dispatch
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Price checks + calculator + xinfo (private, groups, channels)
    #
    # Currency rule (owner): every value is shown in USDT. Conversions
    # always LAND in USDT; naming another coin as the target only adds
    # that coin's own USDT rate for reference — a result is never
    # denominated in BNB or any other coin.
    # ------------------------------------------------------------------
    @staticmethod
    def _usdt(value):
        return _fmt_price(value).lstrip("$") + " USDT"

    def _send_price_card(self, chat_id, data):
        lines = [f"{{i:chart}} <b>{data['name']} ({data['symbol']})</b>",
                 f"💵 Price: <b>{self._usdt(data['price'])}</b>"]
        if data.get("change_24h") is not None:
            lines.append("24h Change: <b>"
                         f"{_fmt_change(data['change_24h']).strip()}</b>")
        if data.get("high_24h") is not None \
                and data.get("low_24h") is not None:
            lines.append(f"24h High: {self._usdt(data['high_24h'])} · "
                         f"Low: {self._usdt(data['low_24h'])}")
        if data.get("market_cap"):
            lines.append("🏦 Market Cap: "
                         f"{_fmt_usd(data['market_cap']).lstrip('$')} USDT")
        return self.send(chat_id, "\n".join(lines))

    def _send_price(self, chat_id, query, silent_notfound=False):
        query = (query or "").strip().replace("<", "") \
            .replace(">", "")[:60]
        if not query:
            return
        data = marketdata.price_lookup(
            query, self.cfg.get("request_timeout", 20))
        if not data:
            if not silent_notfound:
                self.send(chat_id,
                          "{i:search} Couldn't find a token matching "
                          f"<b>{query}</b>. Try the symbol (e.g. $BNB) "
                          "or paste the contract address.")
            return
        return self._send_price_card(chat_id, data)

    _PRICE_CMD_RE = re.compile(r"^/price(?:@[A-Za-z0-9_]+)?\s+(.+)$",
                               re.IGNORECASE | re.DOTALL)
    _DOLLAR_RE = re.compile(r"^\$([A-Za-z0-9][A-Za-z0-9.\-]{1,14})\b")

    def _price_query_from_text(self, text, strict=False):
        """(query, silent_if_missing) for explicit price triggers only,
        else None. Triggers: /price <q>, a $TICKER message, or a bare
        contract address (answered only when it really is a token).
        strict=True (channels): the whole post must be the query."""
        t = (text or "").strip()
        if not t:
            return None
        m = self._PRICE_CMD_RE.match(t)
        if m:
            return m.group(1).strip(), False
        m = self._DOLLAR_RE.match(t)
        if m and (not strict or t == "$" + m.group(1)):
            return m.group(1), False
        if " " not in t and chains.detect_chain(t):
            return t, True
        return None

    _STABLES = {"USD", "USDT", "USDC", "DAI", "BUSD", "FDUSD", "TUSD"}
    _CONVERT_RE = re.compile(
        r"(\d[\d,]*\.?\d*|\.\d+)\s*([A-Za-z][A-Za-z0-9.\-]{0,14})"
        r"(?:\s+(?:to|in)\s+([A-Za-z][A-Za-z0-9.\-]{0,14}))?",
        re.IGNORECASE)

    def _token_price(self, symbol):
        """(price_usdt, name, symbol) for a calculator token, or None."""
        sym = (symbol or "").upper()
        if sym in self._STABLES:
            return 1.0, sym, sym
        data = marketdata.price_lookup(
            symbol, self.cfg.get("request_timeout", 20))
        if not data or not data.get("price"):
            return None
        return float(data["price"]), data["name"], data["symbol"]

    def _looks_calc(self, text):
        """Cheap shape test (no lookups): is this a calculator message?"""
        t = (text or "").strip()
        if not t:
            return False
        arith = t.replace(",", "").replace("×", "*")
        arith = re.sub(r"(\d)\s*x\s*(\d)", r"\1*\2", arith)
        if re.fullmatch(r"[0-9\.\s\+\-\*/\(\)%]+", arith) and \
                re.search(r"\d\s*[\+\-\*/%]\s*\(?\s*\d", arith):
            return True
        return bool(self._CONVERT_RE.fullmatch(t))

    def _calc_reply(self, text, explicit=False):
        """Calculator reply text, or None when not calculable.

        Arithmetic (100*2.5, 450/9) via a safe AST evaluator; crypto
        conversions (0.5 BTC, 100 USDT in BNB) via live prices — the
        result always lands in USDT (owner's currency rule).
        """
        t = (text or "").strip()
        if not t:
            return None
        arith = t.replace(",", "").replace("×", "*")
        arith = re.sub(r"(\d)\s*x\s*(\d)", r"\1*\2", arith)
        if re.fullmatch(r"[0-9\.\s\+\-\*/\(\)%]+", arith) and \
                re.search(r"\d\s*[\+\-\*/%]\s*\(?\s*\d", arith):
            try:
                value = _eval_arith(arith)
            except ZeroDivisionError:
                return "{i:calc} Can't divide by zero."
            except (ValueError, SyntaxError, OverflowError):
                if explicit:
                    return ("{i:calc} That expression is not supported. "
                            "Use + − * / % and brackets.")
                return None
            return f"{{i:calc}} <b>{t}</b> = <b>{_fmt_num(value)}</b>"
        m = self._CONVERT_RE.fullmatch(t)
        if not m:
            return None
        amount = float(m.group(1).replace(",", ""))
        src = self._token_price(m.group(2))
        if not src:
            if explicit or m.group(3):
                return ("{i:calc} Couldn't find a token matching "
                        f"<b>{m.group(2)}</b>.")
            return None
        src_price, src_name, src_sym = src
        usd_value = amount * src_price
        name_part = f" ({src_name})" if src_name and src_name != src_sym \
            else ""
        reply = (f"{{i:calc}} <b>{_fmt_num(amount)} {src_sym}</b>"
                 f"{name_part} = <b>{self._usdt(usd_value)}</b>")
        target = m.group(3)
        if target and target.upper() not in self._STABLES:
            dst = self._token_price(target)
            if dst:
                reply += (f"\nReference: 1 {dst[2]} = "
                          f"{self._usdt(dst[0])}")
            elif explicit:
                reply += (f"\n{{i:search}} Couldn't find a token "
                          f"matching <b>{target}</b> for the reference "
                          "rate.")
        return reply

    def _user_info_card(self, user, note=""):
        uid = user.get("id")
        history = self.db.user_history_list(uid) if uid else []
        username = user.get("username") or \
            (history[0]["username"] if history else "")
        first = user.get("first_name") or \
            (history[0]["first_name"] if history else "")
        last = user.get("last_name") or \
            (history[0]["last_name"] if history else "")
        name = " ".join(x for x in [first, last] if x) or "—"
        kind = "🤖 Bot" if user.get("is_bot") else "👤 Human"
        lines = ["{i:info} <b>User Info</b>",
                 f"ID: <code>{uid}</code>",
                 f"Username: {'@' + username if username else '—'}",
                 f"Name: {name}",
                 f"Type: {kind}"]
        if note:
            lines.append(note)
        past = history[1:5] if len(history) > 1 else []
        if past:
            lines.append("\n{i:clock} <b>Previously seen as</b> "
                         "(observed by this bot)")
            for h in past:
                when = time.strftime("%d %b %Y",
                                     time.gmtime(h["seen_at"]))
                hname = " ".join(x for x in [h["first_name"],
                                             h["last_name"]] if x) or "—"
                huname = "@" + h["username"] if h["username"] \
                    else "no username"
                lines.append(f"• {hname} · {huname} · first seen {when}")
        return "\n".join(lines)

    _XINFO_RE = re.compile(r"^xinfo(?:\s+(@[A-Za-z0-9_]{3,}|\d+))?\s*$",
                           re.IGNORECASE)

    def _send_user_info(self, chat_id, args):
        """xinfo — Telegram user info. The ONLY triggers are the /xinfo
        command and the plain word "xinfo" (never a bare @username in a
        group — buy/sell groups would spam). Reply-based and self
        lookups always work (the data rides on the message itself).
        @username / numeric lookups resolve only users the bot has seen
        (its own user table) or that Telegram's getChat will answer
        for — an arbitrary @username the bot never encountered cannot
        be resolved, and that is said honestly instead of guessing.
        The name/username history is OBSERVED history: the Bot API has
        no history endpoint, so entries exist only from when this bot
        first saw the user."""
        reply = self._reply_to or {}
        if reply.get("from"):
            return self.send(chat_id,
                             self._user_info_card(reply["from"]))
        if reply.get("sender_chat"):
            chat = reply["sender_chat"]
            return self.send(chat_id,
                             "{i:group} <b>Chat Info</b>\n"
                             f"ID: <code>{chat.get('id')}</code>\n"
                             f"Title: {chat.get('title') or '—'}\n"
                             f"Type: {chat.get('type') or 'channel'}")
        arg = (args or "").strip()
        if arg.startswith("@"):
            uname = arg[1:].strip()
            row = self.db.find_user_by_username(uname)
            if row:
                return self.send(chat_id, self._user_info_card(
                    {"id": row["user_id"], "username": row["username"]},
                    note="ℹ️ Name/type are only available for reply-based "
                         "and self lookups."))
            return self.send(chat_id,
                             "{i:search} Couldn't find "
                             f"<b>@{uname}</b>. I can only look up users "
                             "I have seen — reply to one of their "
                             "messages with xinfo instead.")
        if arg.isdigit():
            chat = self.call("getChat", chat_id=int(arg))
            if isinstance(chat, dict) and chat.get("type") == "private":
                return self.send(chat_id, self._user_info_card(chat))
            with self.db._lock:
                row = self.db._conn.execute(
                    "SELECT * FROM users WHERE user_id=?",
                    (int(arg),)).fetchone()
            if row:
                return self.send(chat_id, self._user_info_card(
                    {"id": row["user_id"], "username": row["username"]},
                    note="ℹ️ Name/type are only available for reply-based "
                         "and self lookups."))
            return self.send(chat_id,
                             "{i:search} Couldn't find a user with ID "
                             f"<code>{arg}</code> — Telegram only lets "
                             "me look up users who have interacted with "
                             "me. Reply to their message with xinfo "
                             "instead.")
        return self.send(chat_id,
                         self._user_info_card(self._msg_from or {}))

    def _handle_group(self, chat_id, key, user_id, message):
        """Group / supergroup chats (incl. channel discussion groups).

        Anti-spam by design: the bot answers commands, in-progress
        button flows, and explicit price/calc/xinfo triggers only —
        all other chatter is ignored. The must-join gate is silent for
        passive triggers (no gate spam in other people's groups); an
        explicit command from a non-member gets the join screen once,
        since they addressed the bot directly.
        """
        self._actor_id = user_id
        text = (message.get("text") or "").strip()
        if text.startswith("/"):
            if not self.gate_ok(user_id):
                text_screen, markup = self.gate_screen()
                return self.send(chat_id, text_screen, markup)
            parts = text.split(None, 1)
            command = parts[0].split("@")[0].lower()
            args = parts[1] if len(parts) > 1 else ""
            self.clear_state(key)
            return self.handle_command(chat_id, key, user_id, command,
                                       args, "group")
        state = self.get_state(key)
        if state and state["kind"] in _TEXT_STATES:
            if self.gate_ok(user_id):
                return self.handle_state_text(chat_id, key, state, text)
            return
        xm = self._XINFO_RE.match(text)
        if xm:
            if not self.gate_ok(user_id):
                return
            return self._send_user_info(chat_id, xm.group(1) or "")
        parsed = self._price_query_from_text(text)
        if parsed:
            if not self.gate_ok(user_id):
                return
            query, silent = parsed
            return self._send_price(chat_id, query,
                                    silent_notfound=silent)
        if self._looks_calc(text):
            if not self.gate_ok(user_id):
                return
            reply = self._calc_reply(text)
            if reply:
                return self.send(chat_id, reply)
        return

    def _handle_channel_post(self, post):
        """Channel posts: where the bot is a channel admin, an explicit
        price query posted as the whole post (a bare $TICKER, a /price
        command, or a contract address) is answered with a price post
        in the same channel. Everything else is ignored, and the bot's
        own price posts never match the strict trigger — no loops, no
        spam. (Channel posts are anonymous, so the member gate cannot
        apply; adding the bot as a channel admin is itself the opt-in.)
        Discussion-group comments arrive as ordinary group messages
        and are handled by _handle_group."""
        chat = post.get("chat") or {}
        chat_id = chat.get("id")
        text = (post.get("text") or "").strip()
        if not chat_id or not text:
            return
        parsed = self._price_query_from_text(text, strict=True)
        if not parsed:
            return
        query, silent = parsed
        return self._send_price(chat_id, query, silent_notfound=silent)

    def handle(self, update):
        """Message entry point: same no-silent-failure rule as
        handle_callback — state-text handlers included."""
        try:
            return self._handle(update)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            try:
                message = update.get("message") or {}
                chat = message.get("chat") or {}
                if chat.get("id"):
                    self.send(chat["id"],
                              "{i:cross} <b>Something went wrong</b> — "
                              "please try again, or send /start to reopen "
                              "the menu.")
            except Exception:  # noqa: BLE001
                pass

    def _handle(self, update):
        if "channel_post" in update:
            return self._handle_channel_post(update["channel_post"])
        if "callback_query" in update:
            return self.handle_callback(update["callback_query"])
        if "pre_checkout_query" in update:
            query = update["pre_checkout_query"]
            return self.call("answerPreCheckoutQuery",
                             pre_checkout_query_id=query["id"], ok=True)
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        chat_type = chat.get("type", "private")
        user = message.get("from") or {}
        user_id = user.get("id", chat_id)
        key = chat_id  # private chats: chat id == user id
        is_new_user = not self.db.user_exists(user_id)
        self.db.ensure_user(user_id, user.get("username", ""))
        self.db.observe_user(user_id, user.get("first_name", ""),
                             user.get("last_name", ""),
                             user.get("username", ""))
        self._msg_from = user
        self._reply_to = message.get("reply_to_message") or {}

        # Referral attribution: a genuinely NEW user's first /start via
        # a ref link credits the referrer +XOX_PER_REFERRAL $XOX, exactly
        # once. This runs BEFORE the must-join gate on purpose: the gate
        # would otherwise swallow the first /start (and its ref arg) of
        # every referred user who has not joined the channel yet, and by
        # their next /start they would no longer be new. Accepted link
        # forms: ref_DX_XOX-<id> (auto-generated codes) and the legacy
        # plain ref_<id>.
        if is_new_user and chat_type == "private":
            start_text = (message.get("text") or "").strip()
            if start_text.startswith("/start"):
                start_parts = start_text.split(None, 1)
                start_args = start_parts[1] if len(start_parts) > 1 else ""
                ref_match = re.search(r"ref_([A-Za-z0-9_-]+)", start_args)
                if ref_match:
                    referrer_id = self._resolve_referrer(ref_match.group(1))
                    if referrer_id and self.db.set_referrer(
                            user_id, referrer_id):
                        self.db.credit_xox(referrer_id, XOX_PER_REFERRAL)

        payment = message.get("successful_payment")
        if payment:
            payload = payments.parse_payload(message)
            days = int(payload.get("days") or
                       self.cfg.get("premium_days", 30))
            self.db.log_payment(user_id,
                                payment.get("telegram_payment_charge_id", ""),
                                int(payment.get("total_amount") or 0), days)
            until = self.db.grant_premium(user_id, days)
            when = time.strftime("%d %b %Y", time.gmtime(until))
            return self.send(chat_id,
                             "{i:gem} <b>Premium activated!</b>\n"
                             f"Unlimited tracking for {days} days "
                             f"(until {when}).")

        # Groups (incl. discussion groups) have their own anti-spam
        # handling: explicit triggers only.
        if chat_type in ("group", "supergroup"):
            return self._handle_group(chat_id, key, user_id, message)

        # Must-join gate: checked per message/command for the sender.
        # Payments above are always processed; the owner is exempt.
        self._actor_id = user_id
        if not self.gate_ok(user_id):
            text_screen, markup = self.gate_screen()
            return self.send(chat_id, text_screen, markup)

        text = (message.get("text") or "").strip()
        if not text:
            return
        if text.startswith("/"):
            self.clear_state(key)
            parts = text.split(None, 1)
            command = parts[0].split("@")[0].lower()
            args = parts[1] if len(parts) > 1 else ""
            return self.handle_command(chat_id, key, user_id, command,
                                       args, chat_type)
        state = self.get_state(key)
        if state and state["kind"] in _TEXT_STATES:
            return self.handle_state_text(chat_id, key, state, text)
        if state:
            self.clear_state(key)
        # Quick-send: a bare address or Polymarket link starts tracking.
        if "polymarket.com" in text:
            result_text, markup = self.add_prediction_from_text(key, text)
            return self.send(chat_id, result_text, markup)
        if chains.detect_chain(text.split()[-1]):
            if self.wallet_limit_reached(key):
                screen = self.start_wallet_flow(key)
                return self.send(chat_id, screen[0], screen[1])
            result_text, markup = self.wallet_address_received(key, text)
            return self.send(chat_id, result_text, markup)
        # xinfo: the plain-word user-info trigger.
        xm = self._XINFO_RE.match(text)
        if xm:
            return self._send_user_info(chat_id, xm.group(1) or "")
        # Price triggers ($TICKER) — bare addresses were already
        # claimed by wallet tracking above.
        parsed = self._price_query_from_text(text)
        if parsed:
            query, silent = parsed
            return self._send_price(chat_id, query,
                                    silent_notfound=silent)
        # Calculator: arithmetic + crypto conversions (explicit shapes
        # only — ordinary chat never triggers it).
        if self._looks_calc(text):
            reply = self._calc_reply(text)
            if reply:
                return self.send(chat_id, reply)
        # Effortless price: one word, any case — a token symbol or full
        # name with a confident match gets a price card.
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]{1,19}", text):
            data = marketdata.price_lookup(
                text, self.cfg.get("request_timeout", 20))
            if data and data.get("confident"):
                return self._send_price_card(chat_id, data)
        screen = self.screen_main(key)
        return self.send(chat_id,
                         "{i:info} Send a wallet address or a Polymarket "
                         "link to track it, type a token (e.g. BTC) for "
                         "its price, or a calculation (e.g. 0.5 BTC, "
                         "100*2.5) — or use the menu:\n\n"
                         + screen[0], screen[1])

    def run(self):
        me = self.call("getMe")
        if me:
            self.username = me.get("username") or self.username
            print(f"[bot] running as @{self.username}")
        self.set_commands()
        tracker = Tracker(self.cfg, self.db,
                          lambda uid, text: self.send(uid, text))
        tracker.start()
        engine = AlertsEngine(self.cfg, self.db,
                              lambda uid, text: self.send(uid, text))
        engine.start()
        offset = 0
        while True:
            try:
                resp = requests.get(
                    f"{self.api}/getUpdates",
                    params={"offset": offset, "timeout": 30,
                            "allowed_updates": json.dumps(
                                ["message", "callback_query",
                                 "pre_checkout_query"])},
                    timeout=40)
                data = resp.json()
                if not data.get("ok"):
                    print(f"[bot] getUpdates error: {data.get('description')}")
                    time.sleep(3)
                    continue
                for update in data.get("result", []):
                    offset = update["update_id"] + 1
                    try:
                        self.handle(update)
                    except Exception:  # noqa: BLE001 — one bad update
                        traceback.print_exc()
            except (requests.RequestException, ValueError) as exc:
                print(f"[bot] polling error: {exc}")
                time.sleep(3)


def main():
    cfg = config.load_config()
    bot = Bot(cfg)
    bot.run()


if __name__ == "__main__":
    main()
