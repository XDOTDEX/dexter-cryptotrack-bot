"""Background alert engines for everything that is not wallet transfers.

One thread, one pass every `engine_interval_seconds` (default 60):
  - price alerts   — target price / % move on tracked coins (one-shot)
  - gas alerts     — Ethereum fast gas at or below the user's gwei target
  - funding alerts — Binance funding rate crossing a threshold (one-shot)
  - NFT activity   — new transfers in a watched collection
  - Polymarket     — outcome odds moving >= `poly_move_points` points,
                     or a watched market closing/resolving

Every engine is isolated: one failing source never blocks the others,
and a fired one-shot alert is deactivated BEFORE sending is attempted a
second time (deactivation happens after a successful send).
"""

import json
import threading
import time

from . import chains, marketdata


class AlertsEngine:
    def __init__(self, cfg, db, send_message):
        self._cfg = cfg
        self._db = db
        self._send = send_message
        self._stop = threading.Event()

    def start(self):
        thread = threading.Thread(target=self._loop, name="engines",
                                  daemon=True)
        thread.start()
        return thread

    def stop(self):
        self._stop.set()

    def _loop(self):
        interval = max(30, int(self._cfg.get("engine_interval_seconds", 60)))
        # Let the bot finish starting before the first pass.
        self._stop.wait(10)
        while not self._stop.is_set():
            for name, fn in (("price", self._price_alerts),
                             ("gas", self._gas_alerts),
                             ("funding", self._funding_alerts),
                             ("nft", self._nft_activity),
                             ("polymarket", self._polymarket)):
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001 — isolate engines
                    print(f"[engines] {name} pass failed: {exc}")
            self._stop.wait(interval)

    # -- price alerts ------------------------------------------------------
    def _price_alerts(self):
        timeout = self._cfg.get("request_timeout", 20)
        for alert in self._db.all_active_price_alerts():
            coin = {"source": "coingecko" if alert.get("coin_id") else None,
                    "ref": alert["token"], "chain": alert["chain"]}
            # Prefer the live coin row when the alert is tied to one.
            row = self._db.get_coin(alert["coin_id"]) if alert.get("coin_id") else None
            if row:
                coin = row
            elif alert["chain"]:
                coin = {"source": "contract", "ref": alert["token"],
                        "chain": alert["chain"]}
            else:
                coin = {"source": "coingecko", "ref": alert["token"],
                        "chain": ""}
            data = marketdata.coin_price(coin, timeout)
            if not data or not data.get("price"):
                continue
            price = float(data["price"])
            symbol = alert.get("symbol") or coin.get("symbol") or alert["token"]
            fired = None
            if alert.get("mode") == "pct" and alert.get("base_price"):
                change = (price - alert["base_price"]) / alert["base_price"] * 100
                if alert["direction"] == "above" and change >= alert["target_usd"]:
                    fired = (f"{{i:chart}} <b>Price alert — {symbol}</b>\n"
                             f"Price is UP {change:.2f}% since you set the alert "
                             f"(now ${price:,.4f}, target +{alert['target_usd']:g}%).")
                elif alert["direction"] == "below" and change <= -alert["target_usd"]:
                    fired = (f"{{i:chart}} <b>Price alert — {symbol}</b>\n"
                             f"Price is DOWN {abs(change):.2f}% since you set the alert "
                             f"(now ${price:,.4f}, target -{alert['target_usd']:g}%).")
            else:
                if alert["direction"] == "above" and price >= alert["target_usd"]:
                    fired = (f"{{i:chart}} <b>Price alert — {symbol}</b>\n"
                             f"Price crossed ABOVE ${alert['target_usd']:,.4f} "
                             f"— now ${price:,.4f}.")
                elif alert["direction"] == "below" and price <= alert["target_usd"]:
                    fired = (f"{{i:chart}} <b>Price alert — {symbol}</b>\n"
                             f"Price crossed BELOW ${alert['target_usd']:,.4f} "
                             f"— now ${price:,.4f}.")
            if fired:
                self._send(alert["user_id"], fired)
                self._db.deactivate_price_alert(alert["id"])

    # -- gas alerts ----------------------------------------------------------
    def _gas_alerts(self):
        alerts = self._db.all_active_gas_alerts()
        if not alerts:
            return
        gas = marketdata.eth_gas(self._cfg.get("request_timeout", 20))
        if not gas:
            return
        for alert in alerts:
            if gas["fast"] <= alert["target_gwei"]:
                self._send(alert["user_id"],
                           f"{{i:gas}} <b>Gas alert</b>\n"
                           f"Ethereum fast gas is now {gas['fast']:.1f} gwei "
                           f"(your target: {alert['target_gwei']:g} gwei or lower).\n"
                           f"Normal: {gas['normal']:.1f} gwei · Slow: {gas['slow']:.1f} gwei.")
                self._db.deactivate_gas_alert(alert["id"])

    # -- funding alerts --------------------------------------------------------
    def _funding_alerts(self):
        alerts = self._db.all_active_funding_alerts()
        if not alerts:
            return
        symbols = sorted({a["symbol"] for a in alerts})
        rates = marketdata.funding_rates(symbols,
                                         self._cfg.get("request_timeout", 20))
        for alert in alerts:
            rate = rates.get(alert["symbol"])
            if rate is None:
                continue
            pct = rate * 100
            fired = False
            if alert["direction"] == "above" and pct >= alert["threshold"]:
                fired = True
            elif alert["direction"] == "below" and pct <= alert["threshold"]:
                fired = True
            if fired:
                self._send(alert["user_id"],
                           f"{{i:funding}} <b>Funding alert — {alert['symbol']}</b>\n"
                           f"Funding rate is now {pct:+.4f}% "
                           f"(your alert: {alert['direction']} {alert['threshold']:g}%).")
                self._db.deactivate_funding_alert(alert["id"])

    # -- NFT collection activity --------------------------------------------------
    def _nft_activity(self):
        for watch in self._db.all_nft_watches():
            transfers, new_cursor = chains.fetch_contract_transfers(
                watch["chain"], watch["contract"], self._cfg,
                watch.get("last_cursor") or "")
            if new_cursor and new_cursor != watch.get("last_cursor"):
                self._db.set_nft_cursor(watch["id"], new_cursor)
            if not transfers:
                continue
            name = watch.get("name") or watch["contract"][:10] + "…"
            lines = [
                f"{{i:nft}} <b>NFT activity — {name}</b> ({watch['chain']})",
                f"{len(transfers)} new transfer(s) in the collection.",
            ]
            for t in transfers[:3]:
                tid = t.get("token_id")
                what = f"NFT #{tid}" if tid is not None else "a token"
                lines.append(
                    f"• {what}: <code>{t['from'][:6]}…{t['from'][-4:]}</code> → "
                    f"<code>{t['to'][:6]}…{t['to'][-4:]}</code> · "
                    f"<a href=\"{t['explorer_url']}\">tx</a>")
            self._send(watch["user_id"], "\n".join(lines))

    # -- Polymarket -----------------------------------------------------------------
    def _polymarket(self):
        timeout = self._cfg.get("request_timeout", 20)
        threshold = float(self._cfg.get("poly_move_points", 5))
        for watch in self._db.all_active_poly_watches():
            market = marketdata.polymarket_by_slug(watch["slug"], timeout)
            if not market:
                continue
            new_prices = json.dumps(market["prices"])
            try:
                old_prices = json.loads(watch.get("last_prices") or "[]")
            except ValueError:
                old_prices = []
            title = watch.get("question") or market["question"]
            if market["closed"]:
                self._send(watch["user_id"],
                           f"{{i:prediction}} <b>Prediction closed</b>\n{title}\n"
                           f"The market has closed/resolved on Polymarket.")
                self._db.update_poly_watch(watch["id"], new_prices, active=False)
                continue
            moves = []
            for idx, (old, new) in enumerate(zip(old_prices, market["prices"])):
                if abs(new - old) * 100 >= threshold:
                    outcome = (market["outcomes"][idx]
                               if idx < len(market["outcomes"]) else f"#{idx + 1}")
                    moves.append(f"• {outcome}: {old * 100:.0f}% → {new * 100:.0f}%")
            if moves:
                self._send(watch["user_id"],
                           f"{{i:prediction}} <b>Odds moved — {title}</b>\n"
                           + "\n".join(moves))
            if new_prices != (watch.get("last_prices") or ""):
                self._db.update_poly_watch(watch["id"], new_prices)
