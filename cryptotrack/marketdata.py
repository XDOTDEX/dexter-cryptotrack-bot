"""Live market data for the Coins / Gas / Funding / Predictions screens.

All sources are free and need no API key:
  - CoinGecko public API  — coin search + prices (cached, rate-limit safe)
  - DexScreener           — contract token info + price (via pricing.py)
  - Ethereum public RPC   — gas tiers from eth_feeHistory
  - Binance USD-M futures — funding rates (public premiumIndex)
  - Polymarket Gamma API  — markets, trending list, outcome prices

Every function returns plain data or None/[] on failure — callers render
an honest "unavailable" state instead of inventing numbers.
"""

import json
import time

import requests

from . import chains, pricing

_cache = {}


def _cached(key, ttl):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    return None


def _store(key, value):
    _cache[key] = (time.time(), value)
    return value


# ---------------------------------------------------------------------------
# Coins
# ---------------------------------------------------------------------------

def coingecko_search(query, timeout=20):
    """[{id, symbol, name, market_cap_rank}] for a name/symbol query."""
    key = f"cgsearch:{query.lower()}"
    hit = _cached(key, 120)
    if hit is not None:
        return hit
    out = []
    try:
        resp = requests.get("https://api.coingecko.com/api/v3/search",
                            params={"query": query}, timeout=timeout)
        resp.raise_for_status()
        for coin in (resp.json().get("coins") or [])[:8]:
            out.append({
                "id": coin.get("id"),
                "symbol": (coin.get("symbol") or "").upper(),
                "name": coin.get("name") or "",
                "rank": coin.get("market_cap_rank"),
            })
    except requests.RequestException:
        out = []
    return _store(key, out)


def coingecko_prices(ids, timeout=20):
    """{id: {price, change_24h}} for a list of CoinGecko ids."""
    ids = [i for i in ids if i]
    if not ids:
        return {}
    key = "cgprices:" + ",".join(sorted(ids))
    hit = _cached(key, 60)
    if hit is not None:
        return hit
    out = {}
    try:
        resp = requests.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": ",".join(ids), "vs_currencies": "usd",
                    "include_24hr_change": "true"},
            timeout=timeout)
        resp.raise_for_status()
        for cid, data in resp.json().items():
            out[cid] = {"price": data.get("usd"),
                        "change_24h": data.get("usd_24h_change")}
    except requests.RequestException:
        out = {}
    return _store(key, out)


def coin_price(coin, timeout=20):
    """Current {price, change_24h} for one tracked-coin row, or None."""
    if coin["source"] == "coingecko":
        return coingecko_prices([coin["ref"]], timeout).get(coin["ref"])
    market = pricing.token_market(coin["chain"], coin["ref"], timeout)
    if market and market.get("price_usd"):
        return {"price": market["price_usd"], "change_24h": None}
    return None


def contract_coin_info(chain, address, timeout=20):
    """{symbol, name, price} for a token contract via DexScreener."""
    try:
        resp = requests.get(
            f"https://api.dexscreener.com/latest/dex/tokens/{address}",
            timeout=timeout)
        resp.raise_for_status()
        pairs = [p for p in (resp.json().get("pairs") or [])
                 if p.get("chainId") == pricing.DEX_CHAIN.get(chain)]
        if not pairs:
            pairs = resp.json().get("pairs") or []
        if not pairs:
            return None
        best = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
        base = best.get("baseToken") or {}
        return {"symbol": (base.get("symbol") or "?").upper(),
                "name": base.get("name") or "",
                "price": float(best.get("priceUsd") or 0) or None,
                "chain": best.get("chainId") or chain}
    except (requests.RequestException, ValueError):
        return None


# ---------------------------------------------------------------------------
# One-shot price lookup (group/channel price checks: /price, $TICKER,
# pasted contract address)
# ---------------------------------------------------------------------------

def _dex_pair_card(pair):
    base = pair.get("baseToken") or {}
    change = pair.get("priceChange") or {}
    return {
        "name": base.get("name") or "",
        "symbol": (base.get("symbol") or "?").upper(),
        "price": float(pair.get("priceUsd") or 0) or None,
        "change_24h": change.get("h24"),
        "high_24h": None, "low_24h": None,
        "market_cap": pair.get("marketCap") or pair.get("fdv"),
        "liquidity": (pair.get("liquidity") or {}).get("usd"),
        "chain": pair.get("chainId"),
        "source": "DexScreener",
        "confident": False,
    }


def _dex_token_card(address, timeout):
    try:
        resp = requests.get(
            f"https://api.dexscreener.com/latest/dex/tokens/{address}",
            timeout=timeout)
        resp.raise_for_status()
        pairs = resp.json().get("pairs") or []
    except (requests.RequestException, ValueError):
        return None
    if not pairs:
        return None
    best = max(pairs,
               key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
    card = _dex_pair_card(best)
    card["confident"] = True  # an exact contract always means this token
    return card if card["price"] else None


def _dex_search_card(query, timeout):
    try:
        resp = requests.get(
            "https://api.dexscreener.com/latest/dex/search",
            params={"q": query}, timeout=timeout)
        resp.raise_for_status()
        pairs = resp.json().get("pairs") or []
    except (requests.RequestException, ValueError):
        return None
    want = query.strip().upper()
    exact = [p for p in pairs
             if ((p.get("baseToken") or {}).get("symbol")
                 or "").upper() == want]
    pool = exact or pairs
    if not pool:
        return None
    best = max(pool,
               key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
    card = _dex_pair_card(best)
    card["confident"] = bool(exact) and (card["liquidity"] or 0) >= 10000
    return card if card["price"] else None


def _coingecko_card(coin_id, timeout):
    try:
        resp = requests.get(
            "https://api.coingecko.com/api/v3/coins/markets",
            params={"vs_currency": "usd", "ids": coin_id}, timeout=timeout)
        resp.raise_for_status()
        rows = resp.json() or []
    except (requests.RequestException, ValueError):
        return None
    if not rows:
        return None
    row = rows[0]
    return {
        "name": row.get("name") or "",
        "symbol": (row.get("symbol") or "?").upper(),
        "price": row.get("current_price"),
        "change_24h": row.get("price_change_percentage_24h"),
        "high_24h": row.get("high_24h"), "low_24h": row.get("low_24h"),
        "market_cap": row.get("market_cap"),
        "liquidity": None,
        "chain": None, "source": "CoinGecko",
        "confident": False,
    }


def price_lookup(query, timeout=20):
    """Price-card data for one explicit query (symbol, name, contract).

    Returns {name, symbol, price, change_24h, high_24h, low_24h,
    market_cap, chain, source} or None. CoinGecko supplies 24h high/low
    and market cap; the DexScreener path has no high/low, so those
    fields are None there and callers simply omit them.
    """
    q = (query or "").strip()
    if not q:
        return None
    if chains.detect_chain(q):
        return _dex_token_card(q, timeout)
    hits = coingecko_search(q, timeout)
    if hits:
        want = q.upper()
        pick = next((h for h in hits if h["symbol"] == want), None)
        exact = pick is not None or next(
            (h for h in hits if h["name"].lower() == q.lower()), None)
        pick = pick or next(
            (h for h in hits if h["name"].lower() == q.lower()), hits[0])
        card = _coingecko_card(pick["id"], timeout)
        if card and card["price"]:
            # Confident when the search hit is the exact symbol or the
            # exact full name (any case) — "btc"/"BTC"/"Ethereum" all
            # resolve to the best-known token; ties go to the highest
            # market-cap match, which is CoinGecko's own ordering.
            card["confident"] = bool(exact)
            return card
    return _dex_search_card(q, timeout)


# ---------------------------------------------------------------------------
# Gas (Ethereum, Drops-style tiers)
# ---------------------------------------------------------------------------

def eth_gas(timeout=20):
    """{slow, normal, fast} in gwei from eth_feeHistory percentiles."""
    hit = _cached("ethgas", 30)
    if hit is not None:
        return hit
    out = None
    try:
        history = chains._rpc("ethereum", "eth_feeHistory",
                              ["0x5", "latest", [10, 50, 90]], timeout)
        base_fees = history.get("baseFeePerGas") or []
        rewards = history.get("reward") or []
        if base_fees and rewards:
            base = int(base_fees[-1], 16) / 1e9
            tips = [0.0, 0.0, 0.0]
            for row in rewards:
                for i, value in enumerate(row):
                    tips[i] += int(value, 16) / 1e9 / len(rewards)
            out = {"slow": base + tips[0], "normal": base + tips[1],
                   "fast": base + tips[2]}
    except Exception:  # noqa: BLE001 — fall back to eth_gasPrice
        out = None
    if out is None:
        try:
            price = int(chains._rpc("ethereum", "eth_gasPrice", [], timeout), 16) / 1e9
            out = {"slow": price * 0.9, "normal": price, "fast": price * 1.25}
        except Exception:  # noqa: BLE001
            out = None
    if out:
        _store("ethgas", out)
    return out


def chain_gas_gwei(chain, timeout=20):
    """Single eth_gasPrice reading (gwei) for any EVM chain."""
    try:
        return int(chains._rpc(chain, "eth_gasPrice", [], timeout), 16) / 1e9
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Funding rates (Binance USD-M futures, public)
# ---------------------------------------------------------------------------

FUNDING_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
                   "DOGEUSDT", "HYPEUSDT", "ZECUSDT", "SUIUSDT", "ADAUSDT"]


def funding_rates(symbols=None, timeout=20):
    """{symbol: rate_fraction} e.g. 0.0001 == 0.01% per interval."""
    symbols = symbols or FUNDING_SYMBOLS
    key = "funding:" + ",".join(sorted(symbols))
    hit = _cached(key, 120)
    if hit is not None:
        return hit
    out = {}
    try:
        resp = requests.get("https://fapi.binance.com/fapi/v1/premiumIndex",
                            timeout=timeout)
        resp.raise_for_status()
        wanted = set(symbols)
        for row in resp.json():
            if row.get("symbol") in wanted:
                try:
                    out[row["symbol"]] = float(row.get("lastFundingRate") or 0)
                except (TypeError, ValueError):
                    continue
    except (requests.RequestException, ValueError):
        out = {}
    return _store(key, out)


# ---------------------------------------------------------------------------
# Polymarket (Gamma API)
# ---------------------------------------------------------------------------

GAMMA = "https://gamma-api.polymarket.com"


def _gamma(path, params, timeout):
    resp = requests.get(f"{GAMMA}{path}", params=params, timeout=timeout,
                        headers={"User-Agent": "DexterCryptoTrack/2.0"})
    resp.raise_for_status()
    return resp.json()


def _parse_market(market):
    def _json_list(raw):
        if isinstance(raw, list):
            return raw
        try:
            return json.loads(raw or "[]")
        except (ValueError, TypeError):
            return []
    outcomes = _json_list(market.get("outcomes"))
    prices = []
    for value in _json_list(market.get("outcomePrices")):
        try:
            prices.append(float(value))
        except (TypeError, ValueError):
            prices.append(0.0)
    return {
        "slug": market.get("slug") or "",
        "question": market.get("question") or "",
        "outcomes": outcomes,
        "prices": prices,
        "volume": float(market.get("volume") or 0),
        "liquidity": float(market.get("liquidity") or 0),
        "closed": bool(market.get("closed")),
        "end_date": market.get("endDate") or "",
    }


def polymarket_by_slug(slug, timeout=20):
    """One market dict by slug; event slugs resolve to their first market."""
    try:
        markets = _gamma("/markets", {"slug": slug}, timeout)
        if markets:
            return _parse_market(markets[0])
        events = _gamma("/events", {"slug": slug}, timeout)
        if events and events[0].get("markets"):
            return _parse_market(events[0]["markets"][0])
    except (requests.RequestException, ValueError):
        return None
    return None


def polymarket_trending(limit=8, timeout=20):
    """Top active markets by 24h volume."""
    try:
        markets = _gamma("/markets", {
            "order": "volume24hr", "ascending": "false",
            "active": "true", "closed": "false", "limit": limit,
        }, timeout)
        return [_parse_market(m) for m in markets if m.get("slug")]
    except (requests.RequestException, ValueError):
        return []


def polymarket_slug_from_text(text):
    """Extract a market/event slug from a Polymarket link or bare slug."""
    text = (text or "").strip()
    if "polymarket.com" in text:
        parts = [p for p in text.split("?", 1)[0].split("/") if p]
        for marker in ("event", "market"):
            if marker in parts:
                idx = parts.index(marker)
                if idx + 1 < len(parts):
                    return parts[idx + 1]
        return parts[-1] if parts else ""
    return text.split()[0] if text else ""
