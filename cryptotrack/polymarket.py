"""Polymarket event monitoring — SCAFFOLD.

Planned: poll the Polymarket Gamma API (https://gamma-api.polymarket.com)
for watched events/markets and alert on new markets, big odds moves and
resolution. The watcher interface is defined so bot.py can wire it in
without changes; the polling itself is not implemented yet (see README
roadmap). Read-only: this bot never places bets or trades.
"""

GAMMA_API = "https://gamma-api.polymarket.com"


class PolymarketWatcher:
    def __init__(self, db, send_alert, timeout=20):
        self._db = db
        self._send_alert = send_alert
        self._timeout = timeout

    def poll_once(self):
        """One monitoring pass. TODO: fetch watched events from Gamma API,
        compare odds against the last snapshot, alert on threshold moves."""
        return 0
