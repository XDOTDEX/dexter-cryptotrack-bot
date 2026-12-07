"""Chain adapters: address detection and recent-transfer feeds.

Data sources are free public APIs (no key required; optional keys in config
raise rate limits):

  EVM (BSC / Ethereum / Base) — Blockscout v2 API
  TRON                        — TronGrid v1 API
  Solana                      — public JSON-RPC

Every adapter returns transfers in one normalized shape:

  {
    "chain": "bsc", "tx_id": "<unique per transfer>", "hash": "<tx hash>",
    "timestamp": 1700000000, "direction": "in" | "out",
    "from": "...", "to": "...",
    "token_symbol": "USDT", "token_name": "Tether USD",
    "token_address": "0x..." ("" for the native coin),
    "amount": 123.45, "is_native": False,
    "token_type": "ERC-20" | "ERC-721" | "TRC-20" | "SPL" | "native",
    "explorer_url": "https://..."
  }

Tracking is READ-ONLY: these adapters never sign or send anything.
"""

import hashlib
import time

import requests

# ---------------------------------------------------------------------------
# Address detection
# ---------------------------------------------------------------------------

_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
# Every EVM chain the data sources realistically cover (verified live from
# the production server, 7 Dec 2026): each chain below has at least one
# working no-key path — a Blockscout instance and/or a public RPC that
# serves eth_getBlockReceipts. Order = display order in the chain picker.
EVM_CHAINS = ("ethereum", "bsc", "polygon", "avalanche", "arbitrum",
              "optimism", "zksync", "pulsechain", "base", "opbnb",
              "linea", "mantle", "scroll", "sonic", "unichain",
              "hyperevm", "abstract", "ink", "berachain", "plasma",
              "story", "monad", "megaeth", "robinhood", "stable",
              "fantom", "gnosis", "celo", "cronos", "moonbeam", "aurora")
CHAINS = EVM_CHAINS + ("tron", "solana")
# Display labels for the bot UI / mini app.
CHAIN_LABEL = {"bsc": "BSC", "ethereum": "Ethereum", "base": "Base",
               "arbitrum": "Arbitrum", "polygon": "Polygon",
               "avalanche": "Avalanche", "optimism": "Optimism",
               "fantom": "Fantom", "linea": "Linea", "scroll": "Scroll",
               "zksync": "zkSync Era", "mantle": "Mantle",
               "gnosis": "Gnosis", "celo": "Celo", "cronos": "Cronos",
               "moonbeam": "Moonbeam", "aurora": "Aurora",
               "pulsechain": "PulseChain", "opbnb": "opBNB",
               "sonic": "Sonic", "unichain": "Unichain",
               "hyperevm": "HyperEVM", "abstract": "Abstract",
               "ink": "Ink", "berachain": "Berachain", "plasma": "Plasma",
               "story": "Story", "monad": "Monad", "megaeth": "MegaETH",
               "robinhood": "Robinhood", "stable": "Stable",
               "tron": "TRON", "solana": "Solana"}
# Short labels for the multi-select network picker (Drops-style).
PICKER_LABEL = {"ethereum": "ETH", "bsc": "BNB", "polygon": "POLYGON",
                "avalanche": "AVAX", "arbitrum": "ARB", "optimism": "OP",
                "zksync": "ZKS", "pulsechain": "PLS", "base": "BASE",
                "opbnb": "OPBNB", "linea": "LINEA", "mantle": "MNT",
                "scroll": "SCROLL", "sonic": "SONIC", "unichain": "UNI",
                "hyperevm": "HYPE-EVM", "abstract": "ABST", "ink": "INK",
                "berachain": "BERA", "plasma": "PLASMA", "story": "STORY",
                "monad": "MON", "megaeth": "MEGAETH",
                "robinhood": "ROBINHOOD", "stable": "STABLE",
                "fantom": "FTM", "gnosis": "GNO", "celo": "CELO",
                "cronos": "CRO", "moonbeam": "GLMR", "aurora": "AURORA",
                "tron": "TRON", "solana": "SOL"}
EVM_HINTS = {key: key for key in EVM_CHAINS}
EVM_HINTS.update({"bnb": "bsc", "eth": "ethereum", "ether": "ethereum"})
# Free-text chain words accepted by the bot UI and the mini app.
CHAIN_ALIASES = {"bsc": "bsc", "bnb": "bsc", "bnbchain": "bsc",
                 "eth": "ethereum", "ethereum": "ethereum", "ether": "ethereum",
                 "base": "base", "arb": "arbitrum", "arbitrum": "arbitrum",
                 "matic": "polygon", "pol": "polygon", "polygon": "polygon",
                 "avax": "avalanche", "avalanche": "avalanche",
                 "op": "optimism", "optimism": "optimism",
                 "ftm": "fantom", "fantom": "fantom", "linea": "linea",
                 "scroll": "scroll", "zksync": "zksync", "era": "zksync",
                 "zksyncera": "zksync", "mnt": "mantle", "mantle": "mantle",
                 "gno": "gnosis", "gnosis": "gnosis", "xdai": "gnosis",
                 "celo": "celo", "cro": "cronos", "cronos": "cronos",
                 "glmr": "moonbeam", "moonbeam": "moonbeam",
                 "aurora": "aurora",
                 "pls": "pulsechain", "pulsechain": "pulsechain",
                 "pulse": "pulsechain", "opbnb": "opbnb",
                 "sonic": "sonic", "unichain": "unichain", "uni": "unichain",
                 "hyperevm": "hyperevm", "hype": "hyperevm",
                 "abstract": "abstract", "abst": "abstract", "ink": "ink",
                 "berachain": "berachain", "bera": "berachain",
                 "plasma": "plasma", "story": "story", "monad": "monad",
                 "mon": "monad", "megaeth": "megaeth", "mega": "megaeth",
                 "robinhood": "robinhood", "stable": "stable",
                 "tron": "tron", "trx": "tron",
                 "sol": "solana", "solana": "solana"}


def normalize(chain, address):
    """Canonical stored form of an address: EVM addresses are lowercased
    (every adapter compares them case-insensitively and the RPC log
    filters key on lowercase); TRON / Solana keep their base58 form."""
    address = (address or "").strip()
    if chain in EVM_CHAINS:
        return address.lower()
    return address


def _is_base58(text):
    return all(c in _BASE58 for c in text)


def detect_chain(address, hint=None):
    """Return the chain for an address, or None if the format is unknown.

    EVM addresses (0x…) are ambiguous across EVM chains, so they default to
    BSC and accept an explicit hint: /track eth 0x… / /track base 0x…
    """
    address = (address or "").strip()
    if address.startswith("0x") and len(address) == 42:
        try:
            int(address[2:], 16)
        except ValueError:
            return None
        return EVM_HINTS.get((hint or "").lower(), "bsc")
    if address.startswith("T") and len(address) == 34 and _is_base58(address):
        return "tron"
    if 32 <= len(address) <= 44 and _is_base58(address):
        return "solana"
    return None


def _tron_hex_to_base58(hex_addr):
    """Convert a Tron hex address (41…) to its base58check form."""
    raw = bytes.fromhex(hex_addr)
    checksum = hashlib.sha256(hashlib.sha256(raw).digest()).digest()[:4]
    payload = raw + checksum
    num = int.from_bytes(payload, "big")
    encoded = ""
    while num > 0:
        num, rem = divmod(num, 58)
        encoded = _BASE58[rem] + encoded
    leading = len(payload) - len(payload.lstrip(b"\x00"))
    return "1" * leading + encoded


# ---------------------------------------------------------------------------
# EVM (Blockscout v2)
# ---------------------------------------------------------------------------

BLOCKSCOUT = {
    "bsc": "https://bsc.blockscout.com",
    "ethereum": "https://eth.blockscout.com",
    "base": "https://base.blockscout.com",
    "arbitrum": "https://arbitrum.blockscout.com",
    "polygon": "https://polygon.blockscout.com",
    "optimism": "https://optimism.blockscout.com",
    "scroll": "https://scroll.blockscout.com",
    "zksync": "https://zksync.blockscout.com",
    "gnosis": "https://gnosis.blockscout.com",
    "celo": "https://celo.blockscout.com",
    "cronos": "https://cronos.blockscout.com",
    "aurora": "https://explorer.aurora.dev",
}
# Note (7 Dec 2026): bsc.blockscout.com is decommissioned (404 everywhere)
# and the arbitrum/polygon/gnosis/base instances sit behind a Cloudflare
# 403 wall from this network — those chains are served by the RPC adapter
# below; the Blockscout entries stay so the failover uses them the moment
# they answer again. avalanche/fantom/linea/mantle/moonbeam have no live
# Blockscout instance and are RPC-only.
# Etherscan V2 unified API — fallback when a Blockscout instance is down
# (bsc.blockscout.com returned 404/403 for every endpoint on 7 Dec 2026,
# which silently killed all BSC alerts: _get raises, poll_once skips the
# wallet). Needs ONE free API key in config "explorer_api_key"
# (etherscan.io — the same key covers BSC, Ethereum and Base; no payment).
# The old per-chain v1 hosts (api.bscscan.com/api etc.) now serve an HTML
# migration page instead of JSON, so V2 is the only working endpoint.
ETHERSCAN_V2 = "https://api.etherscan.io/v2/api"
ETHERSCAN_CHAIN_ID = {"bsc": 56, "ethereum": 1, "base": 8453,
                      "arbitrum": 42161, "polygon": 137, "avalanche": 43114,
                      "optimism": 10, "fantom": 250, "linea": 59144,
                      "scroll": 534352, "zksync": 324, "mantle": 5000,
                      "gnosis": 100, "celo": 42220, "cronos": 25,
                      "moonbeam": 1284, "aurora": 1313161554,
                      "pulsechain": 369, "opbnb": 204, "sonic": 146,
                      "unichain": 130, "hyperevm": 999, "abstract": 2741,
                      "ink": 57073, "berachain": 80094, "plasma": 9745,
                      "story": 1514, "monad": 143, "megaeth": 4326,
                      "robinhood": 4660, "stable": 988}
EXPLORERS = {
    "bsc": "https://bscscan.com",
    "ethereum": "https://etherscan.io",
    "base": "https://basescan.org",
    "arbitrum": "https://arbiscan.io",
    "polygon": "https://polygonscan.com",
    "avalanche": "https://snowtrace.io",
    "optimism": "https://optimistic.etherscan.io",
    "fantom": "https://ftmscan.com",
    "linea": "https://lineascan.build",
    "scroll": "https://scrollscan.com",
    "zksync": "https://era.zksync.network",
    "mantle": "https://mantlescan.xyz",
    "gnosis": "https://gnosisscan.io",
    "celo": "https://celoscan.io",
    "cronos": "https://cronoscan.com",
    "moonbeam": "https://moonscan.io",
    "aurora": "https://explorer.aurora.dev",
    "pulsechain": "https://scan.pulsechain.com",
    "opbnb": "https://opbnb.bscscan.com",
    "sonic": "https://sonicscan.org",
    "unichain": "https://uniscan.xyz",
    "hyperevm": "https://hyperevmscan.io",
    "abstract": "https://abscan.org",
    "ink": "https://explorer.inkonchain.com",
    "berachain": "https://berascan.com",
    "plasma": "https://plasmascan.to",
    "story": "https://storyscan.io",
    "monad": "https://monadscan.com",
    "megaeth": "https://megaeth.blockscout.com",
    "robinhood": "https://explorer.mainnet.chain.robinhood.com",
    "stable": "https://stablescan.xyz",
    "tron": "https://tronscan.org",
    "solana": "https://solscan.io",
}
NATIVE = {
    "bsc": ("BNB", "BNB"),
    "ethereum": ("ETH", "Ether"),
    "base": ("ETH", "Ether"),
    "arbitrum": ("ETH", "Ether"),
    "polygon": ("POL", "Polygon Ecosystem Token"),
    "avalanche": ("AVAX", "Avalanche"),
    "optimism": ("ETH", "Ether"),
    "fantom": ("FTM", "Fantom"),
    "linea": ("ETH", "Ether"),
    "scroll": ("ETH", "Ether"),
    "zksync": ("ETH", "Ether"),
    "mantle": ("MNT", "Mantle"),
    "gnosis": ("XDAI", "xDAI"),
    "celo": ("CELO", "Celo"),
    "cronos": ("CRO", "Cronos"),
    "moonbeam": ("GLMR", "Moonbeam"),
    "aurora": ("ETH", "Ether"),
    "pulsechain": ("PLS", "PulseChain"),
    "opbnb": ("BNB", "BNB"),
    "sonic": ("S", "Sonic"),
    "unichain": ("ETH", "Ether"),
    "hyperevm": ("HYPE", "Hyperliquid"),
    "abstract": ("ETH", "Ether"),
    "ink": ("ETH", "Ether"),
    "berachain": ("BERA", "Berachain"),
    "plasma": ("XPL", "Plasma"),
    "story": ("IP", "Story"),
    "monad": ("MON", "Monad"),
    "megaeth": ("ETH", "Ether"),
    "robinhood": ("ETH", "Ether"),
    "stable": ("USDT", "Tether USD"),
    "tron": ("TRX", "TRON"),
    "solana": ("SOL", "Solana"),
}


def _get(url, timeout, params=None, headers=None):
    resp = requests.get(url, params=params, headers=headers, timeout=timeout)
    resp.raise_for_status()
    try:
        return resp.json()
    except ValueError:
        raise RuntimeError(f"non-JSON response from {url} "
                           f"(HTTP {resp.status_code}, first 120 chars: "
                           f"{resp.text[:120]!r})")


def _evm_transfers_blockscout(chain, address, timeout):
    base = BLOCKSCOUT[chain]
    out = []
    # Token transfers (ERC-20 / ERC-721 / ERC-1155)
    data = _get(f"{base}/api/v2/addresses/{address}/token-transfers", timeout)
    for item in data.get("items", []):
        token = item.get("token", {}) or {}
        total = item.get("total", {}) or {}
        decimals = int(total.get("decimals") or 0)
        raw_value = total.get("value") or "0"
        try:
            amount = int(raw_value) / (10 ** decimals) if decimals else float(raw_value)
        except (TypeError, ValueError):
            amount = 0.0
        frm = (item.get("from") or {}).get("hash", "")
        to = (item.get("to") or {}).get("hash", "")
        tx_hash = item.get("transaction_hash", "")
        out.append({
            "chain": chain,
            "tx_id": f"{tx_hash}:{token.get('address_hash', '')}:{frm}:{to}:{raw_value}",
            "hash": tx_hash,
            "timestamp": _parse_ts(item.get("timestamp")),
            "direction": "in" if to.lower() == address.lower() else "out",
            "from": frm, "to": to,
            "token_symbol": token.get("symbol") or "?",
            "token_name": token.get("name") or "",
            "token_address": token.get("address_hash", ""),
            "amount": amount,
            "is_native": False,
            "token_type": token.get("type") or "ERC-20",
            "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
        })
    # Native coin transfers
    data = _get(f"{base}/api/v2/addresses/{address}/transactions", timeout)
    for item in data.get("items", []):
        value = int(item.get("value") or 0) / 1e18
        if value <= 0:
            continue
        frm = (item.get("from") or {}).get("hash", "")
        to = (item.get("to") or {}).get("hash", "")
        if frm.lower() != address.lower() and to.lower() != address.lower():
            continue
        symbol, name = NATIVE[chain]
        tx_hash = item.get("hash", "")
        out.append({
            "chain": chain,
            "tx_id": f"{tx_hash}:native",
            "hash": tx_hash,
            "timestamp": _parse_ts(item.get("timestamp")),
            "direction": "in" if to.lower() == address.lower() else "out",
            "from": frm, "to": to,
            "token_symbol": symbol, "token_name": name,
            "token_address": "", "amount": value,
            "is_native": True, "token_type": "native",
            "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
        })
    return out


def _evm_transfers_etherscan(chain, address, api_key, timeout):
    """Same normalized shape as the Blockscout adapter, from the
    Etherscan V2 unified API (one free key covers all EVM chains).

    txlist gives native transfers, tokentx gives ERC-20/721 transfers.
    A failed tx (isError=1) moves no value, so it is skipped.
    """
    chain_id = ETHERSCAN_CHAIN_ID[chain]
    out = []
    data = _get(ETHERSCAN_V2, timeout, params={
        "chainid": chain_id,
        "module": "account", "action": "tokentx", "address": address,
        "startblock": 0, "endblock": 99999999, "page": 1, "offset": 50,
        "sort": "desc", "apikey": api_key,
    })
    if str(data.get("status")) != "1":
        raise RuntimeError(f"Etherscan V2 API error: {data.get('message')}: "
                           f"{data.get('result')}")
    for item in data.get("result") or []:
        decimals = int(item.get("tokenDecimal") or 0)
        raw_value = item.get("value") or "0"
        try:
            amount = int(raw_value) / (10 ** decimals) if decimals else float(raw_value)
        except (TypeError, ValueError):
            amount = 0.0
        frm = item.get("from", "")
        to = item.get("to", "")
        tx_hash = item.get("hash", "")
        contract = item.get("contractAddress", "")
        out.append({
            "chain": chain,
            "tx_id": f"{tx_hash}:{contract}:{frm}:{to}:{raw_value}",
            "hash": tx_hash,
            "timestamp": int(item.get("timeStamp") or 0),
            "direction": "in" if to.lower() == address.lower() else "out",
            "from": frm, "to": to,
            "token_symbol": item.get("tokenSymbol") or "?",
            "token_name": item.get("tokenName") or "",
            "token_address": contract,
            "amount": amount,
            "is_native": False,
            "token_type": "ERC-20",
            "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
        })
    data = _get(ETHERSCAN_V2, timeout, params={
        "chainid": chain_id,
        "module": "account", "action": "txlist", "address": address,
        "startblock": 0, "endblock": 99999999, "page": 1, "offset": 50,
        "sort": "desc", "apikey": api_key,
    })
    if str(data.get("status")) != "1":
        raise RuntimeError(f"Etherscan V2 API error: {data.get('message')}: "
                           f"{data.get('result')}")
    for item in data.get("result") or []:
        if str(item.get("isError")) == "1":
            continue
        value = int(item.get("value") or 0) / 1e18
        if value <= 0:
            continue
        frm = item.get("from", "")
        to = item.get("to", "")
        if frm.lower() != address.lower() and to.lower() != address.lower():
            continue
        symbol, name = NATIVE[chain]
        tx_hash = item.get("hash", "")
        out.append({
            "chain": chain,
            "tx_id": f"{tx_hash}:native",
            "hash": tx_hash,
            "timestamp": int(item.get("timeStamp") or 0),
            "direction": "in" if to.lower() == address.lower() else "out",
            "from": frm, "to": to,
            "token_symbol": symbol, "token_name": name,
            "token_address": "", "amount": value,
            "is_native": True, "token_type": "native",
            "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
        })
    return out


# ---------------------------------------------------------------------------
# EVM via public JSON-RPC (no API key needed)
#
# bsc.blockscout.com was decommissioned (every path 404s, root included)
# and base.blockscout.com sits behind a 403 wall, so explorer APIs alone
# cannot be trusted. This adapter talks straight to public chain RPCs:
#   - token transfers  -> Transfer logs inside eth_getBlockReceipts
#                         (topic-only eth_getLogs scans are rejected or
#                         quota-starved on every free public node)
#   - native transfers -> scanning new blocks' transaction lists
# It is cursor-based: the cursor is "rpc:<last fully scanned block>".
# The first call for a wallet only sets the baseline at the chain head;
# later calls scan forward in bounded windows so a long outage catches
# up progressively without ever skipping blocks.
# ---------------------------------------------------------------------------

RPC_ENDPOINTS = {
    # Verified live from the production server on 7 Dec 2026: the first
    # endpoint of each chain serves eth_getBlockReceipts (the transfer
    # scan's core call); the rest are fallbacks — per-endpoint benching
    # routes around any that reject a method. 1RPC was dropped: its free
    # shared quota is exhausted. Aurora has no receipts-capable public
    # RPC and is Blockscout-only (empty list on purpose).
    "bsc": [
        "https://bsc-dataseed.binance.org",
        "https://bsc-rpc.publicnode.com",
        "https://bsc-dataseed1.defibit.io",
        "https://bsc.drpc.org",
    ],
    "ethereum": [
        "https://ethereum-rpc.publicnode.com",
        "https://eth.drpc.org",
        "https://eth.llamarpc.com",
    ],
    "base": [
        "https://mainnet.base.org",
        "https://base-rpc.publicnode.com",
        "https://base.drpc.org",
    ],
    "arbitrum": [
        "https://arb1.arbitrum.io/rpc",
        "https://arbitrum.drpc.org",
    ],
    "polygon": [
        "https://polygon.drpc.org",
        "https://polygon.llamarpc.com",
    ],
    "avalanche": [
        "https://avalanche.drpc.org",
        "https://api.avax.network/ext/bc/C/rpc",
    ],
    "optimism": [
        "https://optimism.drpc.org",
        "https://mainnet.optimism.io",
    ],
    "fantom": [
        "https://rpcapi.fantom.network",
        "https://fantom.drpc.org",
    ],
    "linea": [
        "https://rpc.linea.build",
        "https://linea.drpc.org",
    ],
    "scroll": [
        "https://rpc.scroll.io",
        "https://scroll.drpc.org",
    ],
    "zksync": [
        "https://mainnet.era.zksync.io",
        "https://zksync.drpc.org",
    ],
    "mantle": [
        "https://rpc.mantle.xyz",
        "https://mantle.drpc.org",
    ],
    "gnosis": [
        "https://rpc.gnosischain.com",
        "https://gnosis.drpc.org",
    ],
    "celo": [
        "https://forno.celo.org",
        "https://celo.drpc.org",
    ],
    "cronos": [
        "https://evm.cronos.org",
        "https://cronos.drpc.org",
    ],
    "moonbeam": [
        "https://moonbeam.drpc.org",
    ],
    "aurora": [],
    "pulsechain": [
        "https://rpc.pulsechain.com",
    ],
    "opbnb": [
        "https://opbnb-mainnet-rpc.bnbchain.org",
    ],
    "sonic": [
        "https://rpc.soniclabs.com",
        "https://sonic.drpc.org",
    ],
    "unichain": [
        "https://mainnet.unichain.org",
        "https://unichain.drpc.org",
    ],
    "hyperevm": [
        "https://rpc.hyperliquid.xyz/evm",
    ],
    "abstract": [
        "https://api.mainnet.abs.xyz",
    ],
    "ink": [
        "https://rpc-gel.inkonchain.com",
        "https://ink.drpc.org",
    ],
    "berachain": [
        "https://rpc.berachain.com",
        "https://berachain.drpc.org",
    ],
    "plasma": [
        "https://rpc.plasma.to",
    ],
    "story": [
        "https://mainnet.storyrpc.io",
    ],
    "monad": [
        "https://rpc.monad.xyz",
    ],
    "megaeth": [
        "https://mainnet.megaeth.com/rpc",
    ],
    "robinhood": [
        "https://rpc.mainnet.chain.robinhood.com",
    ],
    "stable": [
        "https://rpc.stable.xyz",
    ],
}
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
TRANSFER_SINGLE_TOPIC = "0xc3d58168c5ae7397731d063d5bbf3d657854427343f4c083240f7aacaa2d0f62"
RPC_WINDOW_BLOCKS = 150        # blocks scanned per poll (native + logs share it)
RPC_LOG_CHUNK = 50             # eth_getLogs range chunk: 1RPC (the endpoint
                               # that accepts topic-only scans) caps a logs
                               # query at 50 blocks, so all log scans chunk to it

_rpc_down_until = {}           # endpoint url -> unix ts (cooldown after errors)
_token_meta_cache = {}


# Endpoints that accept topic-only eth_getLogs scans (verified live).
# Block data is served by the general RPC_ENDPOINTS list instead: the
# Binance dataseeds happily serve block batches but reject log scans,
# while 1RPC's free quota is too small to waste on full blocks.
RPC_LOG_ENDPOINTS = {
    "bsc": ["https://bsc.drpc.org"],
    "ethereum": ["https://eth.drpc.org"],
    "base": ["https://base.drpc.org"],
}
_LOG_METHODS = {"eth_getLogs"}


def _endpoints_for(chain, method):
    if method in _LOG_METHODS and chain in RPC_LOG_ENDPOINTS:
        return RPC_LOG_ENDPOINTS[chain]
    return RPC_ENDPOINTS[chain]


def _rpc_post(chain, payload, timeout, method=None, use_core=False):
    """POST one JSON-RPC payload (single call or batch) with failover.

    Public endpoints answer bursts with -32005 "limit exceeded"; one
    short backoff retry per endpoint is done before benching it.
    Benching is per endpoint AND per method class, so an endpoint that
    rejects log scans still serves block data (and vice versa).
    `use_core` forces the general endpoint list (for address-filtered
    log queries, which every endpoint accepts).
    """
    kind = "core" if use_core or method not in _LOG_METHODS else "logs"
    endpoints = RPC_ENDPOINTS[chain] if use_core \
        else _endpoints_for(chain, method)
    last_exc = None
    for url in endpoints:
        bench_key = (url, kind)
        if _rpc_down_until.get(bench_key, 0) > time.time():
            continue
        for attempt in range(2):
            try:
                resp = requests.post(url, json=payload, timeout=timeout)
                if resp.status_code == 429:
                    raise RuntimeError(f"HTTP 429 from {url}")
                resp.raise_for_status()
                data = resp.json()
            except Exception as exc:  # noqa: BLE001 — retry / next endpoint
                last_exc = exc
                if attempt == 0:
                    time.sleep(1.5)
                continue
            if isinstance(data, dict) and data.get("error"):
                # Endpoint-level rejection (quota, method rules, range
                # rules): bench this endpoint and fail over — a quota
                # error on 1RPC must not abort a call dRPC can serve.
                last_exc = RuntimeError(
                    f"RPC error from {url}: {data['error']}")
                break
            return data
        _rpc_down_until[bench_key] = time.time() + 120
    raise RuntimeError(f"all {chain} RPC endpoints failed: {last_exc}")


def _rpc(chain, method, params, timeout, use_core=False):
    """One JSON-RPC call with endpoint failover + per-endpoint cooldown
    (error payloads fail over too — see _rpc_post)."""
    data = _rpc_post(chain, {"jsonrpc": "2.0", "id": 1,
                             "method": method, "params": params},
                     timeout, method=method, use_core=use_core)
    return data.get("result") if isinstance(data, dict) else None


def _rpc_batch(chain, calls, timeout):
    """Many JSON-RPC calls in ONE HTTP request. Returns the result list
    in call order; raises if any item errors (callers then skip the poll
    without advancing their cursor, so nothing is silently lost)."""
    payload = [{"jsonrpc": "2.0", "id": idx, "method": method,
                "params": params} for idx, (method, params)
               in enumerate(calls)]
    data = _rpc_post(chain, payload, timeout,
                     method=calls[0][0] if calls else None)
    if not isinstance(data, list):
        raise RuntimeError(f"unexpected batch response: {str(data)[:120]}")
    by_id = {}
    for item in data:
        if item.get("error"):
            raise RuntimeError(f"RPC batch error: {item['error']}")
        by_id[item.get("id")] = item.get("result")
    return [by_id.get(idx) for idx in range(len(calls))]


_block_cache = {}


def _blocks_full(chain, numbers, timeout):
    """Full blocks for `numbers`, batched, with a few seconds of cache so
    wallets polled in the same cycle share the fetches. Stale entries are
    pruned on every call — full blocks are ~200 KB each, so an unbounded
    cache would leak memory for the life of the process."""
    now = time.time()
    for stale in [k for k, (ts, _b) in _block_cache.items()
                  if now - ts > 12]:
        _block_cache.pop(stale, None)
    out = {}
    missing = []
    for n in numbers:
        hit = _block_cache.get((chain, n))
        if hit and now - hit[0] < 6:
            out[n] = hit[1]
        else:
            missing.append(n)
    if missing:
        # Public nodes cap batch length (Binance dataseed: 100) — chunk.
        for i in range(0, len(missing), 90):
            part = missing[i:i + 90]
            results = _rpc_batch(
                chain, [("eth_getBlockByNumber", [hex(n), True])
                        for n in part], timeout)
            for n, block in zip(part, results):
                if block:
                    _block_cache[(chain, n)] = (now, block)
                    out[n] = block
    return out


def _decode_string_result(raw):
    """Decode an eth_call result that is either a string or bytes32."""
    if not raw or raw == "0x":
        return ""
    try:
        data = bytes.fromhex(raw[2:])
        if len(data) >= 64:
            offset = int.from_bytes(data[:32], "big")
            if offset + 32 <= len(data):
                length = int.from_bytes(data[offset:offset + 32], "big")
                return data[offset + 32:offset + 32 + length].decode(
                    "utf-8", "replace").strip("\x00").strip()
        return data.rstrip(b"\x00").decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def _token_meta(chain, contract, timeout):
    """(symbol, name, decimals) for an ERC-20 contract, cached."""
    key = (chain, contract.lower())
    if key in _token_meta_cache:
        return _token_meta_cache[key]
    meta = ("?", "", 18)
    try:
        def call(sig):
            return _rpc(chain, "eth_call",
                        [{"to": contract, "data": sig}, "latest"], timeout)
        symbol = _decode_string_result(call("0x95d89b41")) or "?"
        name = _decode_string_result(call("0x06fdde03"))
        dec_raw = call("0x313ce567")
        decimals = int(dec_raw, 16) if dec_raw and dec_raw != "0x" else 18
        meta = (symbol, name, decimals)
    except Exception:  # noqa: BLE001 — metadata is best-effort
        pass
    _token_meta_cache[key] = meta
    return meta


def _parse_transfer_log(chain, log, address, block_ts, timeout):
    """One Transfer log entry (eth_getLogs or block receipts) -> a
    normalized transfer dict (or None). Handles ERC-20, ERC-721 and
    ERC-1155 Transfer/TransferSingle shapes."""
    topics = log.get("topics") or []
    if len(topics) < 3:
        return None
    contract = log.get("address", "")
    tx_hash = log.get("transactionHash", "")
    data = log.get("data") or "0x"
    if topics[0].lower() == TRANSFER_SINGLE_TOPIC and len(topics) >= 4:
        # ERC-1155 TransferSingle: topics are operator, from, to; the
        # data packs (tokenId, value) as two uint256 words.
        frm = "0x" + topics[2][-40:]
        to = "0x" + topics[3][-40:]
        is_in = to.lower() == address.lower()
        token_id, amount = 0, 1
        try:
            raw = bytes.fromhex(data[2:])
            if len(raw) >= 64:
                token_id = int.from_bytes(raw[:32], "big")
                amount = int.from_bytes(raw[32:64], "big")
        except ValueError:
            pass
        symbol, name, _ = _token_meta(chain, contract, timeout)
        return {
            "chain": chain,
            "tx_id": f"{tx_hash}:{contract}:{frm}:{to}:nft{token_id}",
            "hash": tx_hash, "timestamp": block_ts,
            "direction": "in" if is_in else "out",
            "from": frm, "to": to,
            "token_symbol": symbol, "token_name": name,
            "token_address": contract, "amount": amount,
            "is_native": False, "token_type": "ERC-1155",
            "token_id": token_id,
            "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
        }
    frm = "0x" + topics[1][-40:]
    to = "0x" + topics[2][-40:]
    is_in = to.lower() == address.lower()
    if len(topics) == 4:
        # ERC-721: tokenId sits in topic 3, no amount payload.
        token_id = int(topics[3], 16)
        symbol, name, _ = _token_meta(chain, contract, timeout)
        return {
            "chain": chain,
            "tx_id": f"{tx_hash}:{contract}:{frm}:{to}:nft{token_id}",
            "hash": tx_hash, "timestamp": block_ts,
            "direction": "in" if is_in else "out",
            "from": frm, "to": to,
            "token_symbol": symbol, "token_name": name,
            "token_address": contract, "amount": 1,
            "is_native": False, "token_type": "ERC-721",
            "token_id": token_id,
            "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
        }
    try:
        raw_value = int(data, 16) if data != "0x" else 0
    except ValueError:
        raw_value = 0
    symbol, name, decimals = _token_meta(chain, contract, timeout)
    amount = raw_value / (10 ** decimals) if decimals else float(raw_value)
    return {
        "chain": chain,
        "tx_id": f"{tx_hash}:{contract}:{frm}:{to}:{raw_value}",
        "hash": tx_hash, "timestamp": block_ts,
        "direction": "in" if is_in else "out",
        "from": frm, "to": to,
        "token_symbol": symbol, "token_name": name,
        "token_address": contract, "amount": amount,
        "is_native": False, "token_type": "ERC-20",
        "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
    }


def _rpc_window(chain, cursor, timeout):
    """(from_block, to_block, head) for the next scan, or None to baseline.

    Returns None when there is no usable cursor yet: the caller then sets
    the baseline at the current head and reports no transfers.
    """
    head = int(_rpc(chain, "eth_blockNumber", [], timeout), 16)
    if not cursor or not str(cursor).startswith("rpc:"):
        return None, head
    try:
        last = int(str(cursor).split(":", 1)[1])
    except (ValueError, IndexError):
        return None, head
    if last >= head:
        return None, head
    return last + 1, head


def _evm_transfers_rpc(chain, address, timeout, cursor=""):
    """Wallet transfers from public chain RPC (see section header).

    The whole window costs two batched HTTP requests: one for the two
    Transfer-log queries, one for the window's full blocks (whose
    timestamps also date the logs, and whose transaction lists yield
    the native-coin transfers).
    """
    start, head = _rpc_window(chain, cursor, timeout)
    if start is None:
        return [], f"rpc:{head}"
    end = min(head, start + RPC_WINDOW_BLOCKS - 1)
    out = []
    seen_ids = set()

    def add(transfer):
        if transfer and transfer["tx_id"] not in seen_ids:
            seen_ids.add(transfer["tx_id"])
            out.append(transfer)

    blocks = _blocks_full(chain, list(range(start, end + 1)), timeout)
    block_ts = {n: int(b["timestamp"], 16) for n, b in blocks.items()}
    # Token transfers: scan the window's block RECEIPTS for Transfer
    # logs touching the wallet. eth_getLogs topic scans turned out to
    # be unusable on free public nodes (dataseed rejects them, 1RPC's
    # quota is tiny, PublicNode demands an address filter), while
    # eth_getBlockReceipts is served by every core endpoint — and one
    # batched receipts call covers the whole window.
    padded = "0x" + "0" * 24 + address[2:].lower()
    for chunk_start in range(start, end + 1, 30):
        numbers = list(range(chunk_start,
                             min(end, chunk_start + 29) + 1))
        results = _rpc_batch(
            chain, [("eth_getBlockReceipts", [hex(n)]) for n in numbers],
            timeout)
        for block_no, receipts in zip(numbers, results):
            ts = block_ts.get(block_no)
            if ts is None or not receipts:
                continue
            for receipt in receipts:
                for log in receipt.get("logs") or []:
                    topics = log.get("topics") or []
                    if len(topics) < 3:
                        continue
                    topic0 = topics[0].lower()
                    if topic0 == TRANSFER_TOPIC:
                        if topics[1].lower() != padded \
                                and topics[2].lower() != padded:
                            continue
                    elif topic0 == TRANSFER_SINGLE_TOPIC:
                        if len(topics) < 4 or (
                                topics[2].lower() != padded
                                and topics[3].lower() != padded):
                            continue
                    else:
                        continue
                    add(_parse_transfer_log(chain, log, address, ts,
                                            timeout))
    # Native coin transfers: scan the blocks themselves.
    symbol, name = NATIVE[chain]
    for block_no in range(start, end + 1):
        block = blocks.get(block_no)
        if not block:
            continue
        ts = block_ts[block_no]
        for tx in block.get("transactions") or []:
            value = int(tx.get("value") or "0x0", 16)
            if value <= 0:
                continue
            frm = (tx.get("from") or "")
            to = tx.get("to") or ""
            if frm.lower() != address.lower() and to.lower() != address.lower():
                continue
            tx_hash = tx.get("hash", "")
            add({
                "chain": chain, "tx_id": f"{tx_hash}:native", "hash": tx_hash,
                "timestamp": ts,
                "direction": "in" if to.lower() == address.lower() else "out",
                "from": frm, "to": to,
                "token_symbol": symbol, "token_name": name,
                "token_address": "", "amount": value / 1e18,
                "is_native": True, "token_type": "native",
                "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
            })
    out.sort(key=lambda t: t["timestamp"], reverse=True)
    return out, f"rpc:{end}"


def fetch_contract_transfers(chain, contract, cfg, cursor=""):
    """Recent transfers OF one token/NFT contract (collection activity).

    Returns (transfers, new_cursor). Used by the NFT watch engine: for
    EVM chains this scans Transfer logs emitted by the contract itself.
    A working Blockscout instance is tried first where one exists; the
    RPC path covers the other EVM chains without any API key.
    """
    timeout = cfg.get("request_timeout", 20)
    if chain in BLOCKSCOUT and not _benched(chain, "blockscout"):
        try:
            data = _get(f"{BLOCKSCOUT[chain]}/api/v2/addresses/{contract}"
                        f"/token-transfers", timeout)
            last_ts = 0
            if cursor and str(cursor).startswith("ts:"):
                last_ts = int(str(cursor).split(":", 1)[1])
            out = []
            max_ts = last_ts
            for item in data.get("items", []):
                ts = _parse_ts(item.get("timestamp"))
                max_ts = max(max_ts, ts)
                if ts <= last_ts:
                    continue
                token = item.get("token", {}) or {}
                total = item.get("total", {}) or {}
                frm = (item.get("from") or {}).get("hash", "")
                to = (item.get("to") or {}).get("hash", "")
                tx_hash = item.get("transaction_hash", "")
                out.append({
                    "chain": chain,
                    "tx_id": f"{tx_hash}:{token.get('address_hash', '')}:{frm}:{to}",
                    "hash": tx_hash, "timestamp": ts,
                    "direction": "in", "from": frm, "to": to,
                    "token_symbol": token.get("symbol") or "?",
                    "token_name": token.get("name") or "",
                    "token_address": contract, "amount": 1,
                    "is_native": False,
                    "token_type": token.get("type") or "ERC-721",
                    "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
                })
            return out, f"ts:{max_ts}"
        except Exception as exc:  # noqa: BLE001 — fall through to RPC
            _bench(chain, "blockscout")
            print(f"[chains] contract transfers via Blockscout failed: {exc}")
    if chain not in RPC_ENDPOINTS:
        return [], cursor
    start, head = _rpc_window(chain, cursor, timeout)
    if start is None:
        return [], f"rpc:{head}"
    end = min(head, start + RPC_WINDOW_BLOCKS - 1)
    out = []
    all_logs = []
    chunk = start
    while chunk <= end:
        chunk_end = min(end, chunk + RPC_LOG_CHUNK - 1)
        logs = _rpc(chain, "eth_getLogs", [{
            "fromBlock": hex(chunk), "toBlock": hex(chunk_end),
            "address": contract, "topics": [TRANSFER_TOPIC],
        }], timeout, use_core=True) or []
        all_logs.extend(logs)
        chunk = chunk_end + 1
    if all_logs:
        numbers = sorted({int(l["blockNumber"], 16) for l in all_logs})
        headers = _rpc_batch(
            chain, [("eth_getBlockByNumber", [hex(n), False])
                    for n in numbers], timeout)
        block_ts = {n: int(h["timestamp"], 16)
                    for n, h in zip(numbers, headers) if h}
        for log in all_logs:
            block_no = int(log["blockNumber"], 16)
            if block_no not in block_ts:
                continue
            topics = log.get("topics") or []
            if len(topics) < 3:
                continue
            frm = "0x" + topics[1][-40:]
            to = "0x" + topics[2][-40:]
            tx_hash = log.get("transactionHash", "")
            token_id = int(topics[3], 16) if len(topics) == 4 else None
            out.append({
                "chain": chain,
                "tx_id": f"{tx_hash}:{contract}:{frm}:{to}:{topics[3] if len(topics) == 4 else ''}",
                "hash": tx_hash, "timestamp": block_ts[block_no],
                "direction": "in", "from": frm, "to": to,
                "token_symbol": "?", "token_name": "",
                "token_address": contract, "amount": 1,
                "is_native": False,
                "token_type": "ERC-721" if token_id is not None else "ERC-20",
                "token_id": token_id,
                "explorer_url": f"{EXPLORERS[chain]}/tx/{tx_hash}",
            })
    return out, f"rpc:{end}"


# ---------------------------------------------------------------------------
# EVM source selection: Blockscout -> Etherscan V2 (key) -> public RPC.
# A failing source is benched for 10 minutes so one dead explorer can
# never silently kill alerts again (the BSC failure of 7 Dec 2026).
# ---------------------------------------------------------------------------

_source_benched_until = {}


def _benched(chain, source):
    return _source_benched_until.get((chain, source), 0) > time.time()


def _bench(chain, source):
    _source_benched_until[(chain, source)] = time.time() + 600


def _evm_transfers(chain, address, timeout, api_key="", cursor=""):
    errors = []
    if chain in BLOCKSCOUT and not _benched(chain, "blockscout"):
        try:
            return _evm_transfers_blockscout(chain, address, timeout), cursor
        except Exception as exc:  # noqa: BLE001
            _bench(chain, "blockscout")
            errors.append(f"Blockscout: {exc}")
    if api_key and not _benched(chain, "etherscan"):
        try:
            return _evm_transfers_etherscan(chain, address, api_key,
                                            timeout), cursor
        except Exception as exc:  # noqa: BLE001
            _bench(chain, "etherscan")
            errors.append(f"Etherscan: {exc}")
    try:
        return _evm_transfers_rpc(chain, address, timeout, cursor)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"RPC: {exc}")
    raise RuntimeError(f"all {chain} sources failed — " + " | ".join(errors))


# ---------------------------------------------------------------------------
# TRON (TronGrid v1)
# ---------------------------------------------------------------------------

def _tron_transfers(address, timeout, api_key=""):
    headers = {"TRON-PRO-API-KEY": api_key} if api_key else {}
    out = []
    data = _get(
        f"https://api.trongrid.io/v1/accounts/{address}/transactions/trc20",
        timeout, params={"limit": 50, "only_confirmed": "true"}, headers=headers,
    )
    for item in data.get("data", []):
        token = item.get("token_info", {}) or {}
        decimals = int(token.get("decimals") or 0)
        raw_value = item.get("value") or "0"
        try:
            amount = int(raw_value) / (10 ** decimals) if decimals else float(raw_value)
        except (TypeError, ValueError):
            amount = 0.0
        tx_id = item.get("transaction_id", "")
        out.append({
            "chain": "tron",
            "tx_id": f"{tx_id}:{token.get('address', '')}",
            "hash": tx_id,
            "timestamp": int(item.get("block_timestamp", 0)) // 1000,
            "direction": "in" if item.get("to") == address else "out",
            "from": item.get("from", ""), "to": item.get("to", ""),
            "token_symbol": token.get("symbol") or "?",
            "token_name": token.get("name") or "",
            "token_address": token.get("address", ""),
            "amount": amount,
            "is_native": False, "token_type": "TRC-20",
            "explorer_url": f"{EXPLORERS['tron']}/transaction/{tx_id}",
        })
    data = _get(
        f"https://api.trongrid.io/v1/accounts/{address}/transactions",
        timeout, params={"limit": 50, "only_confirmed": "true"}, headers=headers,
    )
    for item in data.get("data", []):
        raw = (item.get("raw_data", {}).get("contract") or [{}])[0]
        if raw.get("type") != "TransferContract":
            continue
        value = raw.get("parameter", {}).get("value", {}) or {}
        amount = int(value.get("amount") or 0) / 1e6
        if amount <= 0:
            continue
        owner = _tron_hex_to_base58(value.get("owner_address", ""))
        to = _tron_hex_to_base58(value.get("to_address", ""))
        tx_id = item.get("txID", "")
        out.append({
            "chain": "tron",
            "tx_id": f"{tx_id}:native",
            "hash": tx_id,
            "timestamp": int(item.get("block_timestamp", 0)) // 1000,
            "direction": "in" if to == address else "out",
            "from": owner, "to": to,
            "token_symbol": "TRX", "token_name": "TRON",
            "token_address": "", "amount": amount,
            "is_native": True, "token_type": "native",
            "explorer_url": f"{EXPLORERS['tron']}/transaction/{tx_id}",
        })
    return out


# ---------------------------------------------------------------------------
# Solana (public JSON-RPC)
# ---------------------------------------------------------------------------

SOLANA_RPC = "https://api.mainnet-beta.solana.com"


def _solana_rpc(method, params, timeout):
    resp = requests.post(
        SOLANA_RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json().get("result")


def _solana_transfers(address, timeout, cursor=""):
    sigs = _solana_rpc("getSignaturesForAddress", [address, {"limit": 25}], timeout) or []
    out = []
    for sig_info in sigs:
        sig = sig_info.get("signature", "")
        if sig == cursor:
            break
        if sig_info.get("err"):
            continue
        tx = _solana_rpc("getTransaction",
                  [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
                  timeout)
        if not tx:
            continue
        meta = tx.get("meta") or {}
        keys = [k.get("pubkey") for k in
                (tx.get("transaction", {}).get("message", {}).get("accountKeys") or [])]
        ts = tx.get("blockTime") or sig_info.get("blockTime") or 0
        # Native SOL balance change for the tracked address
        if address in keys:
            idx = keys.index(address)
            pre = (meta.get("preBalances") or [0] * len(keys))[idx]
            post = (meta.get("postBalances") or [0] * len(keys))[idx]
            change = (post - pre) / 1e9
            if change != 0:
                out.append({
                    "chain": "solana", "tx_id": f"{sig}:native", "hash": sig,
                    "timestamp": ts,
                    "direction": "in" if change > 0 else "out",
                    "from": "", "to": "",
                    "token_symbol": "SOL", "token_name": "Solana",
                    "token_address": "", "amount": abs(change),
                    "is_native": True, "token_type": "native",
                    "explorer_url": f"{EXPLORERS['solana']}/tx/{sig}",
                })
        # SPL token balance changes for the tracked address
        pre_map = {}
        for bal in meta.get("preTokenBalances") or []:
            if bal.get("owner") == address:
                pre_map[bal.get("mint")] = bal
        for bal in meta.get("postTokenBalances") or []:
            if bal.get("owner") != address:
                continue
            mint = bal.get("mint")
            post_amt = float((bal.get("uiTokenAmount") or {}).get("uiAmount") or 0)
            pre_amt = float(((pre_map.get(mint) or {}).get("uiTokenAmount") or {})
                            .get("uiAmount") or 0)
            change = post_amt - pre_amt
            if change == 0:
                continue
            out.append({
                "chain": "solana", "tx_id": f"{sig}:{mint}", "hash": sig,
                "timestamp": ts,
                "direction": "in" if change > 0 else "out",
                "from": "", "to": "",
                "token_symbol": mint[:4] + "…" if mint else "?",
                "token_name": "SPL token",
                "token_address": mint or "",
                "amount": abs(change),
                "is_native": False, "token_type": "SPL",
                "explorer_url": f"{EXPLORERS['solana']}/tx/{sig}",
            })
    newest = sigs[0].get("signature", "") if sigs else cursor
    return out, newest


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _parse_ts(value):
    if not value:
        return int(time.time())
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return int(time.time())


def fetch_transfers(chain, address, cfg, cursor=""):
    """Fetch the newest transfers for a wallet.

    Returns (transfers, new_cursor). Transfers are newest-first where the
    source allows; callers must dedupe via the seen_transfers table.
    """
    timeout = cfg.get("request_timeout", 20)
    if chain in EVM_CHAINS:
        return _evm_transfers(chain, address, timeout,
                              cfg.get("explorer_api_key", ""), cursor)
    if chain == "tron":
        return _tron_transfers(address, timeout, cfg.get("trongrid_api_key", "")), cursor
    if chain == "solana":
        return _solana_transfers(address, timeout, cursor)
    return [], cursor
