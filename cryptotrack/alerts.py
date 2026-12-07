"""Alert message formatting (all bot UI text is English)."""

from . import pricing, scam

CHAIN_LABEL = {"bsc": "BSC", "ethereum": "Ethereum", "base": "Base",
               "tron": "TRON", "solana": "Solana"}


def _fmt_amount(amount):
    if amount >= 1000:
        return f"{amount:,.2f}"
    if amount >= 1:
        return f"{amount:,.4f}".rstrip("0").rstrip(".")
    return f"{amount:.6f}".rstrip("0").rstrip(".")


def _short(address):
    if not address or len(address) <= 13:
        return address or "?"
    return f"{address[:6]}…{address[-4:]}"


def format_transfer(transfer, label="", timeout=20):
    """Build the alert text for one transfer.

    Every transfer is shown — including suspected scam tokens, which get a
    ⚠️ tag with the reasons instead of being filtered out. The USD/USDT
    value is always shown when a price exists; otherwise the alert says
    "price unavailable" and still shows the transfer.
    """
    value_usd, market = pricing.transfer_value_usd(transfer, timeout)
    reasons = scam.assess(transfer, market)
    is_in = transfer["direction"] == "in"
    arrow = "{i:deposit} DEPOSIT" if is_in else "{i:withdraw} WITHDRAW"
    wallet_line = f" ({label})" if label else ""
    lines = [
        f"{arrow} — {CHAIN_LABEL.get(transfer['chain'], transfer['chain'])}",
        f"{{i:wallet}} Wallet: <code>{_short(transfer['from'] if not is_in else transfer['to'])}</code>"
        f"{wallet_line}",
        f"{{i:token}} Token: <b>{transfer['token_symbol']}</b>"
        + (f" ({transfer['token_name']})" if transfer["token_name"] else "")
        + (f" · {transfer['token_type']}" if transfer["token_type"] == "ERC-721" else ""),
        f"Amount: <b>{_fmt_amount(transfer['amount'])} {transfer['token_symbol']}</b>",
    ]
    if value_usd is not None:
        lines.append(f"{{i:money}} Value: <b>≈ ${value_usd:,.2f}</b> USDT")
    else:
        lines.append("{i:money} Value: price unavailable")
    counterparty = transfer["to"] if is_in else transfer["from"]
    if counterparty:
        kind = "From" if is_in else "To"
        lines.append(f"{kind}: <code>{_short(counterparty)}</code>")
    if reasons:
        lines.append("")
        lines.append("{i:warning} <b>Suspected scam token</b> — " + "; ".join(reasons))
        lines.append("It is shown for tracking only. Do not buy or approve it.")
    lines.append(f"{{i:link}} <a href=\"{transfer['explorer_url']}\">View transaction</a>")
    return "\n".join(lines)
