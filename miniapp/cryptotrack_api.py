"""Dexter CryptoTrack mini app routes: /api/cryptotrack/...

The hosted page at https://dexterbots.eu.cc/cryptotrack/ does everything
by tapping — add/remove wallets, coins, NFT collections and Polymarket
markets, set price/gas/funding alerts, run holder analysis — without
typing bot commands. All state lives in the bot's own SQLite database:
this module imports the bot's Database / chains / marketdata / holders
code so the mini app and the bot chat share one store and one rule set.

Every endpoint is POST with a JSON body carrying Telegram WebApp
"initData", validated against the bot token. The token is read from the
bot's config.json on this server only; it is never logged or returned.

Endpoints (POST, JSON):
  /state        {} -> plan, wallets, coins, price_alerts, nfts,
                      predictions, gas, funding, referrals, trending
  /track        {address, chain?, label?}
  /untrack      {chain, address}
  /wallet_flag  {chain, address, flag: favorite|muted, value}
  /wallet_rename{chain, address, label}
  /coin_search  {query} -> CoinGecko matches or contract info
  /coin_add     {source, ref, chain, symbol, name}
  /coin_del     {id}
  /alert_add    {coin_id, mode, direction, target}
  /alert_del    {id}
  /nft_add      {contract, chain}   /nft_del {id}
  /poly_add     {text}              /poly_del {id}
  /poly_info    {slug} -> live market dict
  /gas_set      {target}            /gas_del {}
  /funding_add  {symbol, direction, threshold}  /funding_del {id}
  /holders      {contract, chain} -> concentration analysis dict
"""

import json
import os
import sys
import time

BOT_DIR = "/home/ubuntu/bots/cryptotrack-bot"
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

import shared  # noqa: E402

_db = None
_cfg = None
_load_failed = False


def _load():
    global _db, _cfg, _load_failed
    if _db is not None:
        return _db, _cfg
    if _load_failed:
        return None, None
    try:
        with open(os.path.join(BOT_DIR, "config.json"),
                  encoding="utf-8") as fh:
            raw = json.load(fh)
        _cfg = raw
        from cryptotrack.db import Database
        db_path = raw.get("database_path", "data/cryptotrack.db")
        if not os.path.isabs(db_path):
            db_path = os.path.join(BOT_DIR, db_path)
        _db = Database(db_path)
        with _db._lock:
            _db._conn.execute("PRAGMA journal_mode=WAL")
            _db._conn.commit()
    except Exception as exc:  # noqa: BLE001
        print("cryptotrack_api: load failed:", repr(exc), flush=True)
        _load_failed = True
        return None, None
    return _db, _cfg


def _is_owner(uid, cfg):
    """The owner (config owner_id) is unlimited everywhere."""
    return bool(cfg) and int(cfg.get("owner_id") or 0) == int(uid)


def _premium(db, uid, cfg):
    return _is_owner(uid, cfg) or db.is_premium(uid)


_gate_cache = {}
GATE_CHANNEL = "@DexterBotsHub"


def _gate_ok(uid, cfg):
    """Must-join gate, same rule as the bot: members of @DexterBotsHub
    only; the owner is exempt. The bot is a channel admin, so Telegram's
    "member not found" is authoritative (not a member); any other check
    failure fails OPEN so a misconfiguration never locks everyone out."""
    if _is_owner(uid, cfg):
        return True
    now = time.time()
    hit = _gate_cache.get(uid)
    if hit and now - hit[0] < 45:
        return hit[1]
    ok = True
    try:
        import requests
        resp = requests.post(
            f"https://api.telegram.org/bot{cfg.get('bot_token', '')}"
            "/getChatMember",
            json={"chat_id": GATE_CHANNEL, "user_id": uid}, timeout=10)
        data = resp.json() or {}
        if data.get("ok"):
            member = data.get("result") or {}
            status = member.get("status")
            ok = status in ("member", "administrator", "creator") or \
                (status == "restricted" and bool(member.get("is_member")))
        elif "member not found" in (data.get("description") or ""):
            ok = False  # admin bot + this answer = not a subscriber
    except Exception as exc:  # noqa: BLE001 — fail open
        print("cryptotrack_api: gate check failed:", repr(exc), flush=True)
        ok = True
    _gate_cache[uid] = (now, ok)
    return ok


def _auth(body):
    db, cfg = _load()
    if db is None:
        return None, None, (503, {"ok": False, "error": "bot_offline",
                                   "message": "Bot is not configured yet."})
    user = shared.validate_init_data((body or {}).get("initData", ""),
                                     cfg.get("bot_token", ""))
    if not user:
        return None, None, (401, {"ok": False, "error": "auth",
                                   "message": "Open this app from the bot chat."})
    db.ensure_user(user["id"], user.get("username", ""))
    if not _gate_ok(user["id"], cfg):
        return None, None, (403, {"ok": False, "error": "gate",
                                   "message": "This app is for members of "
                                              "the Bots & Services channel. "
                                              "Join @DexterBotsHub, then "
                                              "reopen the app.",
                                   "join": "https://t.me/DexterBotsHub"})
    return db, user["id"], None


def _state(db, uid, cfg):
    from cryptotrack import marketdata
    timeout = cfg.get("request_timeout", 20)
    coins = db.list_coins(uid)
    prices = marketdata.coingecko_prices(
        [c["ref"] for c in coins if c["source"] == "coingecko"], timeout)
    coin_rows = []
    for coin in coins:
        data = prices.get(coin["ref"]) if coin["source"] == "coingecko" \
            else marketdata.coin_price(coin, timeout)
        coin_rows.append({**coin, "price": (data or {}).get("price"),
                          "change_24h": (data or {}).get("change_24h")})
    gas = marketdata.eth_gas(timeout)
    gas_alert = db.get_gas_alert(uid)
    trending = marketdata.polymarket_trending(5, timeout)
    return {
        "ok": True,
        "premium": _premium(db, uid, cfg),
        "owner": _is_owner(uid, cfg),
        "free_wallet_limit": int(cfg.get("free_wallet_limit", 15)),
        "premium_price_stars": int(cfg.get("premium_price_stars", 100)),
        "premium_days": int(cfg.get("premium_days", 30)),
        "wallets": db.list_wallets(uid),
        "coins": coin_rows,
        "price_alerts": db.list_price_alerts(uid),
        "nfts": db.list_nft_watches(uid),
        "predictions": db.list_poly_watches(uid),
        "gas": gas,
        "gas_alert": gas_alert,
        "funding_rates": marketdata.funding_rates(timeout=timeout),
        "funding_alerts": db.list_funding_alerts(uid),
        "referrals": db.referral_stats(uid),
        "trending": [{"slug": m["slug"], "question": m["question"],
                      "outcomes": m["outcomes"], "prices": m["prices"],
                      "volume": m["volume"]} for m in trending],
    }


def handle(method, subpath, body):
    if method != "POST":
        return 405, {"ok": False, "error": "method"}
    db, uid, err = _auth(body)
    if err:
        return err
    cfg = _cfg
    timeout = cfg.get("request_timeout", 20)
    from cryptotrack import chains, holders, marketdata
    try:
        if subpath in ("", "/state"):
            return 200, _state(db, uid, cfg)

        if subpath == "/track":
            address = str(body.get("address") or "").strip()
            chain_hint = str(body.get("chain") or "").strip().lower()
            label = str(body.get("label") or "").strip()[:40]
            chain = chains.CHAIN_ALIASES.get(chain_hint) \
                or chains.detect_chain(address)
            if not chain:
                return 400, {"ok": False, "error": "address",
                             "message": "That is not a supported wallet address."}
            address = chains.normalize(chain, address)
            if not _premium(db, uid, cfg) and not db.get_wallet(uid, chain, address) \
                    and db.count_wallets(uid) >= int(cfg.get("free_wallet_limit", 15)):
                return 403, {"ok": False, "error": "limit",
                             "message": "Free plan wallet limit reached. Premium = unlimited."}
            db.add_wallet(uid, chain, address, label)
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/untrack":
            db.remove_wallet_by(uid, str(body.get("chain") or ""),
                                str(body.get("address") or ""))
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/wallet_flag":
            flag = str(body.get("flag") or "")
            if flag not in ("favorite", "muted"):
                return 400, {"ok": False, "error": "flag"}
            db.set_wallet_flag(uid, str(body.get("chain") or ""),
                               str(body.get("address") or ""), flag,
                               bool(body.get("value")))
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/wallet_rename":
            db.rename_wallet(uid, str(body.get("chain") or ""),
                             str(body.get("address") or ""),
                             str(body.get("label") or "")[:40])
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/coin_search":
            query = str(body.get("query") or "").strip()
            address = query.split()[-1] if query else ""
            chain = chains.detect_chain(address)
            if chain:
                hint = chains.CHAIN_ALIASES.get(query.split()[0].lower()) \
                    if len(query.split()) > 1 else None
                use_chain = hint or chain
                info = marketdata.contract_coin_info(
                    use_chain, chains.normalize(use_chain, address), timeout)
                if not info:
                    return 200, {"ok": True, "results": [], "contract": None}
                return 200, {"ok": True, "results": [], "contract": {
                    "source": "contract",
                    "ref": chains.normalize(use_chain, address),
                    "chain": use_chain, "symbol": info["symbol"],
                    "name": info["name"], "price": info["price"]}}
            results = marketdata.coingecko_search(query, timeout)
            prices = marketdata.coingecko_prices([r["id"] for r in results],
                                                 timeout)
            for r in results:
                r["price"] = prices.get(r["id"], {}).get("price")
            return 200, {"ok": True, "results": results, "contract": None}

        if subpath == "/coin_add":
            db.add_coin(uid, str(body.get("source") or "coingecko"),
                        str(body.get("ref") or ""),
                        str(body.get("chain") or ""),
                        str(body.get("symbol") or ""),
                        str(body.get("name") or ""))
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/coin_del":
            db.remove_coin(uid, int(body.get("id") or 0))
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/alert_add":
            coin = db.get_coin(int(body.get("coin_id") or 0))
            if not coin or coin["user_id"] != uid:
                return 404, {"ok": False, "error": "coin"}
            mode = str(body.get("mode") or "target")
            direction = str(body.get("direction") or "above")
            target = float(body.get("target") or 0)
            if target <= 0 or direction not in ("above", "below"):
                return 400, {"ok": False, "error": "target"}
            base_price = 0.0
            if mode == "pct":
                data = marketdata.coin_price(coin, timeout)
                if not data or not data.get("price"):
                    return 502, {"ok": False, "error": "price",
                                 "message": "Current price unavailable; try again."}
                base_price = float(data["price"])
            db.add_price_alert(uid, coin["id"], coin["symbol"],
                               coin["source"], coin["ref"], coin["chain"],
                               direction, mode, target, base_price)
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/alert_del":
            db.delete_price_alert(uid, int(body.get("id") or 0))
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/nft_add":
            contract = str(body.get("contract") or "").strip()
            chain = chains.CHAIN_ALIASES.get(
                str(body.get("chain") or "ethereum").strip().lower(),
                "ethereum")
            if chain not in chains.EVM_CHAINS \
                    or not chains.detect_chain(contract):
                return 400, {"ok": False, "error": "contract",
                             "message": "Send an EVM collection contract address."}
            contract = chains.normalize(chain, contract)
            _sym, name, _dec = chains._token_meta(chain, contract, timeout)
            db.add_nft_watch(uid, chain, contract, name)
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/nft_del":
            db.remove_nft_watch(uid, int(body.get("id") or 0))
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/poly_add":
            slug = marketdata.polymarket_slug_from_text(
                str(body.get("text") or ""))
            market = marketdata.polymarket_by_slug(slug, timeout) if slug \
                else None
            if not market:
                return 404, {"ok": False, "error": "market",
                             "message": "That market was not found on Polymarket."}
            db.add_poly_watch(uid, market["slug"], market["question"],
                              json.dumps(market["outcomes"]),
                              json.dumps(market["prices"]))
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/poly_del":
            db.remove_poly_watch(uid, int(body.get("id") or 0))
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/poly_info":
            market = marketdata.polymarket_by_slug(
                str(body.get("slug") or ""), timeout)
            if not market:
                return 502, {"ok": False, "error": "market"}
            return 200, {"ok": True, "market": market}

        if subpath == "/gas_set":
            target = float(body.get("target") or 0)
            if target <= 0:
                return 400, {"ok": False, "error": "target"}
            db.set_gas_alert(uid, target)
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/gas_del":
            db.clear_gas_alert(uid)
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/funding_add":
            symbol = str(body.get("symbol") or "").strip().upper()
            direction = str(body.get("direction") or "above")
            threshold = float(body.get("threshold") or 0)
            if not symbol or direction not in ("above", "below"):
                return 400, {"ok": False, "error": "symbol"}
            db.add_funding_alert(uid, symbol, direction, threshold)
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/funding_del":
            db.delete_funding_alert(uid, int(body.get("id") or 0))
            return 200, {"ok": True, "state": _state(db, uid, cfg)}

        if subpath == "/holders":
            contract = str(body.get("contract") or "").strip()
            chain = chains.CHAIN_ALIASES.get(
                str(body.get("chain") or "ethereum").strip().lower(),
                "ethereum")
            if chain not in chains.EVM_CHAINS:
                return 400, {"ok": False, "error": "chain"}
            contract = chains.normalize(chain, contract)
            result = holders.analyze(chain, contract, timeout)
            if not result:
                return 200, {"ok": True, "analysis": None,
                             "message": "Holder lists are unavailable for "
                                        "this chain/token right now "
                                        "(they need a live explorer index; "
                                        "Ethereum, Optimism, Scroll, zkSync, "
                                        "Celo, Cronos and Aurora work)."}
            return 200, {"ok": True, "analysis": result}

        return 404, {"ok": False, "error": "route"}
    except Exception as exc:  # noqa: BLE001 — one bad request must not 500 the API
        print("cryptotrack_api error:", subpath, repr(exc), flush=True)
        return 500, {"ok": False, "error": "server",
                     "message": "Something went wrong; try again."}
