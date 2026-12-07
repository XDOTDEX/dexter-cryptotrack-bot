"""Telegram Stars payments for Premium.

Flow (Bot API, currency XTR — no provider token needed for Stars):
  1. /premium → sendInvoice with currency "XTR"
  2. pre_checkout_query → answer ok=True
  3. successful_payment → grant Premium for `premium_days` and log the payment

Prices come from config (premium_price_stars / premium_days), never literals
scattered through the code.
"""

import json


def premium_invoice(cfg):
    price = int(cfg.get("premium_price_stars", 100))
    days = int(cfg.get("premium_days", 30))
    return {
        "title": "Dexter CryptoTrack Premium",
        "description": (
            f"Unlimited wallet tracking on every chain for {days} days. "
            "Free plan covers 15 wallets."
        ),
        "payload": json.dumps({"product": "premium", "days": days}),
        "currency": "XTR",
        "prices": [{"label": f"Premium — {days} days", "amount": price}],
    }


def parse_payload(update_message):
    payment = (update_message or {}).get("successful_payment") or {}
    try:
        return json.loads(payment.get("invoice_payload") or "{}")
    except (ValueError, TypeError):
        return {}
