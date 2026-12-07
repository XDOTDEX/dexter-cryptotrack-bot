"""USD pricing for transfer alerts.

Sources (free, no key):
  - DexScreener token endpoint for token prices + liquidity + pair age
  - CoinGecko simple price for native coins

Results are cached for 60 seconds. A token with no market returns None —
alerts then show the transfer with "price unavailable" instead of hiding it.
"""

import time

import requests

DEX_CHAIN = {"bsc": "bsc", "ethereum": "ethereum", "base": "base",
             "arbitrum": "arbitrum", "polygon": "polygon",
             "avalanche": "avalanche", "optimism": "optimism",
             "fantom": "fantom", "linea": "linea", "scroll": "scroll",
             "zksync": "zksync", "mantle": "mantle", "gnosis": "gnosis",
             "celo": "celo", "cronos": "cronos", "moonbeam": "moonbeam",
             "aurora": "aurora", "pulsechain": "pulsechain",
             "opbnb": "opbnb", "sonic": "sonic", "unichain": "unichain",
             "hyperevm": "hyperevm", "abstract": "abstract", "ink": "ink",
             "berachain": "berachain", "plasma": "plasma", "story": "story",
             "monad": "monad", "megaeth": "megaeth",
             "robinhood": "robinhood", "stable": "stable",
             "tron": "tron", "solana": "solana"}
COINGECKO_NATIVE = {"bsc": "binancecoin", "ethereum": "ethereum",
                    "base": "ethereum", "arbitrum": "ethereum",
                    "optimism": "ethereum", "linea": "ethereum",
                    "scroll": "ethereum", "zksync": "ethereum",
                    "aurora": "ethereum",
                    "polygon": "polygon-ecosystem-token",
                    "avalanche": "avalanche-2", "fantom": "fantom",
                    "mantle": "mantle", "gnosis": "xdai", "celo": "celo",
                    "cronos": "crypto-com-chain", "moonbeam": "moonbeam",
                    "pulsechain": "pulsechain", "opbnb": "binancecoin",
                    "sonic": "sonic-3", "unichain": "ethereum",
                    "hyperevm": "hyperliquid", "abstract": "ethereum",
                    "ink": "ethereum", "berachain": "berachain-bera",
                    "plasma": "plasma", "story": "story-2",
                    "monad": "monad", "megaeth": "ethereum",
                    "robinhood": "ethereum", "stable": "tether",
                    "tron": "tron", "solana": "solana"}

_cache = {}
_CACHE_TTL = 60


def _cached(key):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    return None


def _store(key, value):
    _cache[key] = (time.time(), value)
    return value


def token_market(chain, token_address, timeout=20):
    """Market data for a token: {price_usd, liquidity_usd, pair_created_at}.

    Returns None when no market exists anywhere we look.
    """
    if not token_address:
        return None
    key = f"tok:{chain}:{token_address.lower()}"
    hit = _cached(key)
    if hit is not None:
        return hit or None
    result = None
    try:
        resp = requests.get(
            f"https://api.dexscreener.com/latest/dex/tokens/{token_address}",
            timeout=timeout,
        )
        resp.raise_for_status()
        pairs = [p for p in (resp.json().get("pairs") or [])
                 if p.get("chainId") == DEX_CHAIN.get(chain)]
        if pairs:
            best = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
            result = {
                "price_usd": float(best.get("priceUsd") or 0) or None,
                "liquidity_usd": (best.get("liquidity") or {}).get("usd"),
                "pair_created_at": (best.get("pairCreatedAt") or 0) // 1000 or None,
            }
    except requests.RequestException:
        result = None
    _store(key, result or False)
    return result


def native_price(chain, timeout=20):
    """USD price of the chain's native coin, or None."""
    coin = COINGECKO_NATIVE.get(chain)
    if not coin:
        return None
    key = f"native:{coin}"
    hit = _cached(key)
    if hit is not None:
        return hit or None
    price = None
    try:
        resp = requests.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": coin, "vs_currencies": "usd"}, timeout=timeout,
        )
        resp.raise_for_status()
        price = (resp.json().get(coin) or {}).get("usd")
    except requests.RequestException:
        price = None
    _store(key, price or False)
    return price


def transfer_value_usd(transfer, timeout=20):
    """(value_usd, market) for a normalized transfer; value may be None."""
    if transfer["is_native"]:
        price = native_price(transfer["chain"], timeout)
        if price:
            return transfer["amount"] * price, {"price_usd": price}
        return None, None
    market = token_market(transfer["chain"], transfer["token_address"], timeout)
    if market and market.get("price_usd"):
        return transfer["amount"] * market["price_usd"], market
    return None, market
