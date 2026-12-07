"""Real-time wallet polling engine.

Runs in a background thread: every poll interval it walks every tracked
wallet, fetches the newest transfers from the chain adapter, and alerts
each subscriber about transfers it has never seen.

The first poll of a newly tracked wallet only sets a baseline (marks the
current history as seen) so users are not flooded with old transactions —
alerts start with the next new transfer. Chain confirmation + API time
means alerts land a few seconds after a transaction, not in milliseconds.
"""

import threading
import time

from . import alerts, chains


class Tracker:
    def __init__(self, cfg, db, send_message):
        self._cfg = cfg
        self._db = db
        self._send = send_message
        self._stop = threading.Event()

    def start(self):
        thread = threading.Thread(target=self._loop, name="tracker", daemon=True)
        thread.start()
        return thread

    def stop(self):
        self._stop.set()

    def _loop(self):
        interval = max(5, int(self._cfg.get("poll_interval_seconds", 10)))
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # one bad wallet must not kill the loop
                print(f"[tracker] poll error: {exc}")
            self._stop.wait(interval)

    def poll_once(self):
        timeout = self._cfg.get("request_timeout", 20)
        for wallet in self._db.all_wallets():
            chain, address = wallet["chain"], wallet["address"]
            # Persistent cutoff: only transfers NEWER than the moment this
            # wallet started being tracked can alert. The old in-memory
            # "first poll = baseline" design had a race — a transfer landing
            # between /track and the first completed poll was marked seen and
            # swallowed forever (and any bot restart re-baselined everything).
            # created_at lives in SQLite, so restarts and slow polls are safe.
            tracked_since = wallet.get("tracked_since") or 0
            try:
                transfers, new_cursor = chains.fetch_transfers(
                    chain, address, self._cfg, wallet.get("cursor") or "")
            except Exception as exc:
                print(f"[tracker] {chain} {address}: {exc}")
                continue
            if new_cursor:
                self._db.set_cursor(chain, address, new_cursor)
            subscribers = None
            for transfer in transfers:
                if transfer["timestamp"] <= tracked_since:
                    # History from before tracking started: record as seen,
                    # never alert.
                    self._db.mark_seen(chain, transfer["tx_id"], address)
                    continue
                if self._db.already_seen(chain, transfer["tx_id"], address):
                    continue
                # Send FIRST, mark seen only after: if formatting or sending
                # fails, the transfer is retried on the next poll instead of
                # being lost (marking seen before sending swallowed it).
                try:
                    if subscribers is None:
                        subscribers = self._db.subscribers(chain, address)
                    for sub in subscribers:
                        if sub.get("muted"):
                            continue  # this subscriber muted this wallet
                        text = alerts.format_transfer(
                            transfer, label=sub.get("label") or "", timeout=timeout)
                        self._send(sub["user_id"], text)
                except Exception as exc:
                    print(f"[tracker] alert failed for {transfer['tx_id']}: "
                          f"{exc} (will retry next poll)")
                    continue
                self._db.mark_seen(chain, transfer["tx_id"], address)
            time.sleep(0.2)  # be gentle with the public APIs
