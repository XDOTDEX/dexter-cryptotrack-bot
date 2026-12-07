"""Suspected-scam heuristics for token transfers.

Nothing is ever filtered out of tracking — every token transfer is shown.
A transfer only gets a ⚠️ tag when one or more heuristics fire:

  - the token impersonates a well-known coin (same symbol, wrong contract)
  - no liquidity pool exists, or liquidity is dust (< $1,000)
  - the trading pair is brand new (< 24 hours old)
  - no market data exists at all (price unknowable)

The tag means "suspected — check before trusting", never a verdict.
"""

import time

# Official contracts of commonly impersonated coins, per chain.
OFFICIAL = {
    "bsc": {
        "USDT": "0x55d398326f99059ff775485246999027b3197955",
        "USDC": "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d",
        "BUSD": "0xe9e7cea3dedca5984780bafc599bd69add087d56",
        "WBNB": "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c",
        "DAI": "0x1af3f329e8be154074d8769d1ffa4ee058b1dbc3",
    },
    "ethereum": {
        "USDT": "0xdac17f958d2ee523a2206206994597c13d831ec7",
        "USDC": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
        "DAI": "0x6b175474e89094c44da98b954eedeac495271d0f",
        "WETH": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
    },
    "base": {
        "USDC": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
        "WETH": "0x4200000000000000000000000000000000000006",
    },
    "arbitrum": {
        "USDT": "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9",
        "USDC": "0xaf88d065e77c8cc2239327c5edb3a432268e5831",
        "WETH": "0x82af49447d8a07e3bd95bd0d56f35241523fbab1",
    },
    "polygon": {
        "USDT": "0xc2132d05d31c914a87c6611c10748aeb04b58e8f",
        "USDC": "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359",
        "WMATIC": "0x0d500b1d8e8ef31e21c99d1db9a6444d3adf1270",
        "WPOL": "0x0d500b1d8e8ef31e21c99d1db9a6444d3adf1270",
    },
    "avalanche": {
        "USDT": "0x9702230a8ea53601f5cd2dc00fdbc13d4df4a8c7",
        "USDC": "0xb97ef9ef8734c71904d8002f8b6bc66dd9c48a6e",
        "WAVAX": "0xb31f66aa3c1e785363f0875a1b74e27b85fd66c7",
    },
    "optimism": {
        "USDT": "0x94b008aa00579c1307b0ef2c499ad98a8ce58e58",
        "USDC": "0x0b2c639c533813f4aa9d7837caf62653d097ff85",
        "WETH": "0x4200000000000000000000000000000000000006",
    },
    "tron": {
        "USDT": "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
    },
    "solana": {
        "USDT": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
        "USDC": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "SOL": "So11111111111111111111111111111111111111112",
    },
}

MIN_LIQUIDITY_USD = 1000
NEW_PAIR_SECONDS = 24 * 3600


def assess(transfer, market):
    """Return a list of suspicion reasons (empty list = no tag)."""
    if transfer["is_native"]:
        return []
    reasons = []
    chain_official = OFFICIAL.get(transfer["chain"], {})
    symbol = (transfer["token_symbol"] or "").upper()
    official_addr = chain_official.get(symbol)
    if official_addr and transfer["token_address"]:
        same = (transfer["token_address"] == official_addr if transfer["chain"] == "tron"
                or transfer["chain"] == "solana"
                else transfer["token_address"].lower() == official_addr.lower())
        if not same:
            reasons.append(f"impersonates {symbol} (not the official contract)")
    if market is None:
        reasons.append("no market / liquidity found")
        return reasons
    liquidity = market.get("liquidity_usd")
    if liquidity is None or liquidity < MIN_LIQUIDITY_USD:
        reasons.append("no real liquidity pool")
    created = market.get("pair_created_at")
    if created and time.time() - created < NEW_PAIR_SECONDS:
        reasons.append("brand-new token (pair < 24h old)")
    return reasons
