# Dexter CryptoTrack

A Telegram bot in the style of Drops Bot: track **wallets, coins, NFT
collections and Polymarket prediction markets** across **33 networks —
Ethereum, BSC, Polygon, Avalanche, Arbitrum, Optimism, zkSync Era,
PulseChain, Base, opBNB, Linea, Mantle, Scroll, Sonic, Unichain,
HyperEVM, Abstract, Ink, Berachain, Plasma, Story, Monad, MegaETH,
Robinhood, Stable, Fantom, Gnosis, Celo, Cronos, Moonbeam, Aurora,
TRON and Solana** — everything works by tapping inline menus, and
everything can also be done from the **mini app**, no typed commands
needed. Every network on this list was verified live against a working
no-key data source; the Drops-list chains that had to be left out are
named under *Known limits*.

It is **read-only**: it never asks for a private key or seed phrase, it
cannot move funds, and there is **no trading inside the bot** — tracking
only.

<p>
  <a href="https://t.me/CryptoTrackXBot"><img src="https://img.shields.io/badge/Telegram-Open%20the%20Bot-2CA5E0?style=for-the-badge&logo=telegram&logoColor=white" alt="Open the bot on Telegram"></a>
  <a href="https://dexterbots.eu.cc/cryptotrack/"><img src="https://img.shields.io/badge/Mini%20App-Open-7B61FF?style=for-the-badge" alt="Open the mini app"></a>
</p>

**Telegram bot:** [@CryptoTrackXBot](https://t.me/CryptoTrackXBot)

**Mini app:** https://dexterbots.eu.cc/cryptotrack/ (also the bot's menu
button)

## What it does

- **👛 Wallets** — add any wallet and get an alert for **every**
  transaction within seconds: deposits, withdrawals, token transfers,
  NFT transfers. Nothing is filtered; suspected scam tokens get a ⚠️ tag
  with the reasons instead of being hidden. Adding works exactly like
  Drops: send **one address** and a **multi-select network picker**
  appears — every network is a toggle button (✅), all EVM networks are
  pre-selected, with **Select All / Deselect All**, **☑️ Done** and
  **❌ Cancel**. One tap on Done tracks the address on **every selected
  network at once**; then you can give the wallet a **name (label)**
  that shows in the wallet list and in alerts. Wallet cards support
  favorites, per-wallet notification mute, rename and delete.
- **🪙 Coins** — watchlist with live prices, plus **price alerts**
  (target price, or % move up/down from the moment you set it).
- **💎 NFTs** — watch a collection contract and get activity alerts when
  new transfers/mints happen in it. NFT transfers of tracked wallets
  already appear in wallet alerts.
- **🔮 Predictions** — track Polymarket markets by link: live odds,
  trending markets, an alert when odds move 5+ points, and an alert when
  a market closes/resolves.
- **⛽ Gas** — Ethereum gas tiers (fast/normal/slow) + a gas alert when
  fast gas drops to your target.
- **💹 Funding** — Binance futures funding rates + threshold alerts.
- **👥 Holders** — holder concentration analysis: cumulative share of
  the top 10 / 20 / 50 / 80 / 100 holders, with a ⚠️ **RISK** tag when
  the top 70–80 holders together control ≥ 50% of supply.
- **💵 Price check** — ask for any token's price in **private chat,
  groups, and channels**: `/price BNB`, a `$BNB` message, a pasted
  contract address, or — in private — just the token itself. Lookup is
  **case-insensitive and works by symbol or full name** (`btc`, `BTC`,
  `Ethereum` all work); ties resolve to the best-known / highest-
  liquidity match. Replies show the price in **USDT**, the 24h change
  with direction, and 24h high/low + market cap when the source
  provides them.
- **🧮 Calculator** — `/calc` or a plain expression-style message:
  crypto conversions at live prices (`0.5 BTC`, `100 USDT in BNB`,
  `2 ETH to USD`) and plain arithmetic (`100*2.5`, `450/9`, evaluated
  by a safe AST parser — never `eval`). **Currency rule: results
  always land in USDT**; naming another coin as the target only adds
  that coin's own USDT rate as a reference line.
- **ℹ️ xinfo** — Telegram user info, triggered **only** by the
  `/xinfo` command or the plain word **`xinfo`** (never by a bare
  @username — buy/sell groups would spam). Reply to a message +
  `xinfo` → that user's numeric ID, @username, name and bot/human
  flag; `xinfo @username` or `xinfo` alone → that user / yourself.
  Cards also show an **observed name/username history** (see *Known
  limits* for how it works).
- **🎟 Referrals** — earn **+5 $XOX** for every new user who joins
  with your referral link. $XOX is the bot's internal balance
  (branding only — no on-chain token); convert it into Premium:
  **50 $XOX → 10 days Premium**, **100 $XOX → 30 days Premium**.
  Referral codes are **auto-generated** for every user as
  **`DX_XOX-<your Telegram user ID>`** (e.g.
  `?start=ref_DX_XOX-123456789`); the older plain numeric-id links
  (`?start=ref_<id>`) keep working too.

You can also just **send a wallet address or a Polymarket link** in the
chat — the bot offers to track it. Added to a group, the bot tracks for
the whole group chat, and group members can use the price check,
calculator and xinfo triggers above. The bot **never spams a group**:
it only answers commands and explicit triggers, and ignores all other
chatter. In **channels** where the bot is an admin, a price query
posted as the whole post (a bare `$TICKER`, a `/price` command or a
contract address) is answered with a price post in the channel;
comments in a channel's linked discussion group work exactly like a
normal group. (For `$TICKER`/address triggers in groups the bot must
be able to see ordinary messages — make it a group admin, or disable
its privacy mode in BotFather; `/price`, `/calc` and `/xinfo` commands
work either way.)

## Alerts always show the value

Every deposit / withdraw alert contains the token (name + symbol), the
exact amount, and its **USD / USDT value** at that moment (DexScreener /
CoinGecko prices). If no price exists anywhere, the alert says
`Value: price unavailable` — the transfer is still shown, never dropped.

## ⚠️ Suspected-scam tagging

A token is tagged **Suspected scam** when one or more of these fire: it
impersonates a well-known coin (same symbol, wrong contract); there is
no liquidity pool or liquidity is dust (< $1,000); the trading pair is
brand new (< 24 hours); or no market data exists at all. The tag is a
warning — never a reason to hide a transaction.

## How wallet data is fetched (the 7 Dec 2026 fix)

v1 relied on Blockscout alone. On 7 Dec 2026 `bsc.blockscout.com` turned
out to be **decommissioned** (every endpoint 404) and
`base.blockscout.com` sits behind a 403 wall — every BSC poll failed
silently and a tracked wallet's test transfer never alerted. The data
layer is now a **three-source failover per EVM chain**, with per-source
benching so one dead source can never silently kill alerts again:

1. **Blockscout** v2 API (works for Ethereum)
2. **Etherscan V2** (when a free `explorer_api_key` is configured)
3. **Public chain RPC** (no key): native transfers from block scans,
   token transfers from `eth_getBlockReceipts` log filtering, token
   metadata via `eth_call`. Topic-only `eth_getLogs` scans proved
   unusable on free public nodes (rejected or quota-starved), so the
   receipts design routes around them; endpoints are specialized per
   method class with failover + cooldowns.

TRON uses TronGrid, Solana the public Solana RPC. Polling runs every
~5 seconds; alerts land a few seconds after a transaction.

## Animated icons

Every message, menu, alert, section header **and inline button** uses
**Telegram animated custom emoji** — the same artwork set as the Dexter
escrow bot — driven by [`cryptotrack/icons.py`](cryptotrack/icons.py)
plus a glyph→ID map for buttons:

- Message templates contain icon tokens (`{i:deposit}`, `{i:warning}`, …)
  rendered as custom-emoji entities when IDs are configured.
- IDs are **configuration, not code**: `custom_emoji_ids` (per icon name)
  and `button_icon_ids` (per button glyph) in `config.json`.
- **Graceful fallback:** with no IDs configured — or if Telegram rejects
  an entity — messages are resent with plain fallback characters and
  buttons keep their emoji. A message is never lost because of an icon.

## Free vs Premium

| | Free | Premium ⭐ |
|---|---|---|
| Tracked wallets | up to **15** (any chain) | **unlimited** |
| Transaction alerts with USD value | ✅ | ✅ |
| Scam tagging | ✅ | ✅ |
| Coins, NFTs, Predictions, Gas, Funding | ✅ | ✅ |
| Holder analysis | ✅ (explorer-indexed chains) | ✅ (explorer-indexed chains) |
| Price | free | **100 Telegram Stars / month** |

Premium is paid inside Telegram with **Telegram Stars** and activates
instantly for 30 days.

**Owner account** (`owner_id` in config): unlimited everything — the
free cap and Premium gating never apply.

**Must-join gate:** free users must be members of the owner's channel
**@DexterBotsHub** ("Bots & Services") to use the bot or the mini app.
Membership is checked per interaction (short cache); leaving locks the
bot, rejoining unlocks it, and user data is never deleted. The owner is
exempt. The check is authoritative because the bot is a channel admin;
if the check itself cannot be performed (network, bot removed), it
fails open and logs instead of locking everyone out.

🏆 The **top 2 players of [Crypto Crash](https://t.me/BtcGamesGTAbot)
each month get Premium free** for that month (owner grants it with
`/grantpremium`).

## Commands

| Command | What it does |
|---|---|
| `/start`, `/menu` | Open the main menu |
| `/add` | Add a Prediction, Coin, Wallet, NFT, or Alert |
| `/wallets`, `/list` | Your tracked wallets |
| `/track [chain] <address>` | Start tracking a wallet |
| `/untrack <address>` | Stop tracking a wallet |
| `/price <symbol, name or contract>` | Token price in USDT (works in groups & channels) |
| `/calc <expression>` | Calculator: `0.5 BTC`, `100 USDT in BNB`, `100*2.5` (results in USDT) |
| `/xinfo` | User info — reply to a message, `xinfo @username`, or plain `xinfo` for yourself |
| `/holders [chain] <contract>` | Holder concentration analysis |
| `/coins` | Your tracked coins |
| `/pricealert` | Set a price alert (pick a coin, tap Set Price Alert) |
| `/nft` | Your NFT collection watches |
| `/gas` | Ethereum gas price + gas alerts |
| `/funding` | Funding rates + funding alerts |
| `/predictions` | Prediction markets you track |
| `/premium` | Premium: unlimited tracking (100 Stars / month) |
| `/referrals` | Your referrals and rewards |
| `/settings` | Plan and watchlist counts |
| `/help` | All commands and how the bot works |
| `/grantpremium <user_id> <days>` | Owner only — grant Premium manually |

## Known limits (honest list)

- **Drops-list chains not trackable yet** (no working no-key source —
  support is never faked): **Blast** (public RPC unreachable from the
  server, no Blockscout instance), **HYPE-L1** (Hyperliquid's non-EVM
  core chain — its EVM side, HyperEVM, *is* supported), **ARC** (no
  live public mainnet RPC found), **ELYSIUM** (no identifiable public
  mainnet RPC/explorer). **Metis** is likewise excluded: its explorer
  runs an old Blockscout whose address API 404s even for active
  contracts, and its public RPC cannot serve block receipts.
- **Holder analysis** works on chains with a live Blockscout index
  (Ethereum, Optimism, Scroll, zkSync Era, Celo, Cronos, Aurora).
  BSC/Base/Arbitrum/Polygon/Gnosis holder lists need a keyed
  explorer/indexer API — no free no-key source exists for them
  (Blockscout's BSC instance is gone, the others sit behind a 403
  wall). Wallet tracking on those chains is unaffected.
- **NFT floor prices** are not shown (no free no-key floor API);
  collection *activity* is tracked instead.
- **xinfo history is observed history.** The Telegram Bot API has no
  name/username history endpoint, so the bot records an identity
  (name + @username) the first time it sees a user and adds a row only
  when a later sighting differs (max 25 rows per user). History
  therefore exists **only from when the bot first saw that user** —
  nothing earlier can be recovered. Likewise, `xinfo @username` can
  only resolve users the bot has already seen; reply-based lookups
  always work.
- Drops features not replicated: in-bot Solana trading (excluded by
  design), DEX swap alerts per coin, token-unlock calendars and
  predictor-wallet leaderboards (they need DropsTab's proprietary
  indexes).

## Setup

```bash
git clone https://github.com/XDOTDEX/dexter-cryptotrack-bot
cd dexter-cryptotrack-bot
pip install -r requirements.txt
cp config.example.json config.json   # put your BotFather token in bot_token
python3 bot.py
```

The token can also come from the `BOT_TOKEN` environment variable; it is
never hard-coded. `explorer_api_key` (a free Etherscan key; one covers
every EVM chain) strengthens the EVM failover chain but is optional —
the public-RPC source needs no key. `trongrid_api_key` is optional.
State lives in a local SQLite database (`data/cryptotrack.db`).

On the owner's stack the bot runs as a systemd service
(`cryptotrack-bot.service`, auto-restart), and the mini app is served
from `dexterbots.eu.cc/cryptotrack/` with its API module
(`miniapp/cryptotrack_api.py`) inside the shared mini-app API service.

## Part of the Dexter bots family

- [AutoPost Pro](https://github.com/XDOTDEX/autopost-pro-bot) — scheduled auto-posting to Telegram groups and DMs
- [Telegram Escrow Bot](https://github.com/XDOTDEX/telegram-escrow-bot) — fully automated OTC escrow, no human middleman
- Community: [@DexterBotsHub](https://t.me/DexterBotsHub)

## License

MIT
