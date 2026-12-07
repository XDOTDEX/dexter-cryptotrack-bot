"""Holder concentration analysis for a token contract.

For EVM chains with a live Blockscout instance (Ethereum, Optimism,
Scroll, zkSync Era, Celo, Cronos, Aurora, Metis, …) this uses the
Blockscout token holders endpoint: it pulls the top 100 holders, totals
their share of supply, and reports cumulative concentration at the top
10 / 20 / 50 / 100 marks.

Risk rule (owner's rule): if the top 70–80 holders together control 50% or
more of the supply, the token is tagged ⚠️ RISK — a small group can move or
dump the market at any time.

TRON and Solana holder lists need an indexer API; those paths are scaffolded
and return None (the bot answers "not available yet" for those chains).
"""

import requests

from .chains import BLOCKSCOUT

CHECKPOINTS = (10, 20, 50, 80, 100)
RISK_HOLDER_WINDOW = 80      # "top 70–80 holders"
RISK_SHARE = 50.0            # "≥ 50% of supply"


def _evm_holders(chain, token_address, timeout):
    base = BLOCKSCOUT[chain]
    token_resp = requests.get(f"{base}/api/v2/tokens/{token_address}", timeout=timeout)
    token_resp.raise_for_status()
    token = token_resp.json()
    total_supply = int(token.get("total_supply") or 0)
    decimals = int(token.get("decimals") or 0)
    if total_supply <= 0:
        return None
    # Blockscout v2 paginates with next_page_params (a page_size param is
    # rejected with a 400). One page holds 50 holders; follow the cursor
    # once to reach the top 100.
    items = []
    params = {}
    for _ in range(2):
        holders_resp = requests.get(
            f"{base}/api/v2/tokens/{token_address}/holders",
            params=params, timeout=timeout,
        )
        holders_resp.raise_for_status()
        payload = holders_resp.json()
        items.extend(payload.get("items", []))
        params = payload.get("next_page_params") or {}
        if not params or len(items) >= 100:
            break
    balances = []
    for item in items:
        try:
            balances.append(int(item.get("value") or 0))
        except (TypeError, ValueError):
            continue
    balances.sort(reverse=True)
    if not balances:
        return None
    concentration = {}
    running = 0
    for idx, balance in enumerate(balances, start=1):
        running += balance
        if idx in CHECKPOINTS:
            concentration[idx] = running / total_supply * 100.0
    # Smallest holder count whose cumulative share reaches the risk share.
    running = 0
    holders_for_risk_share = None
    for idx, balance in enumerate(balances, start=1):
        running += balance
        if running / total_supply * 100.0 >= RISK_SHARE:
            holders_for_risk_share = idx
            break
    is_risk = (holders_for_risk_share is not None
               and holders_for_risk_share <= RISK_HOLDER_WINDOW)
    return {
        "chain": chain,
        "symbol": token.get("symbol") or "?",
        "name": token.get("name") or "",
        "decimals": decimals,
        "holders_seen": len(balances),
        "concentration": concentration,
        "holders_for_50pct": holders_for_risk_share,
        "is_risk": is_risk,
    }


def analyze(chain, token_address, timeout=20):
    """Holder analysis dict, or None when unavailable for this chain."""
    if chain in BLOCKSCOUT:
        try:
            return _evm_holders(chain, token_address, timeout)
        except requests.RequestException:
            return None
    # TODO(tron): TronGrid has no public top-holders endpoint; needs an
    # indexer (e.g. TronScan API with key) — scaffolded, not yet wired.
    # TODO(solana): needs an indexed API (e.g. Helius) for largest accounts
    # by mint — scaffolded, not yet wired.
    return None


def format_report(result):
    if result is None:
        return None
    lines = [
        f"{{i:holders}} <b>Holder analysis — {result['symbol']}</b> ({result['chain']})",
        f"Holders sampled: top {result['holders_seen']}",
        "",
    ]
    for mark in CHECKPOINTS:
        if mark in result["concentration"]:
            lines.append(f"Top {mark}: <b>{result['concentration'][mark]:.1f}%</b> of supply")
    lines.append("")
    if result["is_risk"]:
        lines.append(
            f"{{i:warning}} <b>RISK:</b> only {result['holders_for_50pct']} holders control "
            f"≥50% of the supply — a small group can dump this token at any time."
        )
    elif result["holders_for_50pct"] is not None:
        lines.append(
            f"{{i:check}} No concentration risk flag: it takes {result['holders_for_50pct']} "
            f"holders to reach 50% of the supply."
        )
    else:
        lines.append("{i:check} No concentration risk flag: the top 100 holders hold under 50%.")
    return "\n".join(lines)
