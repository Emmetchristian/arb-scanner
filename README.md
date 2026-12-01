# Arb Scanner — Kalshi · Polymarket US · Gemini · Robinhood · PredictIt · sportsbooks

A dashboard that runs on your laptop and compares the same bets across Kalshi, Polymarket US, PredictIt and — with a free key from the-odds-api.com — about 25 US sportsbooks plus the Novig and ProphetX exchanges.

It lists, in this order:
1. **Arbitrage** — profit locked in whatever happens.
2. **Highly hedged** — uneven bets on both sides where the worst case loses at most your chosen % (e.g. 5% = "95% hedged") and the expected value is positive. Not risk-free.
3. **Value bets** (off by default) — one side only, cheap compared with the fair price. Can lose everything.

Filters at the top: **Pays out within** (1 day … any), **Hedge level**, and **Sort** (soonest payout, best yearly return, most profit). Pairs where one market is about reaching a stage (finalist, conference/league champion, playoffs, top 4) and the other about winning it all are always excluded. Open "How the math and score work" on the main page for the formulas.

Kalshi and Polymarket US orders can be placed from the app; PredictIt and sportsbook legs are placed by hand.

## Start it
You need Python 3.10 or newer ([python.org/downloads](https://www.python.org/downloads/)).

- **Mac:** double-click `Start Arb Scanner (Mac).command`. The first time, macOS may block it: right-click it → **Open** → **Open**.
- **Windows:** double-click `Start Arb Scanner (Windows).bat`.

The first run takes about a minute to install. Your browser then opens the dashboard at http://127.0.0.1:8765. Keep the window that opened running; close it to stop the app.

**Just want to look around?** Use `Start Demo` instead. It uses fake markets and fake money.

## How to use it
1. **Accounts tab:** connect Kalshi and Polymarket US. Each card shows where to create an API key.
2. **Opportunities tab:** the app suggests pairs of markets that look like the same question.
   - Open both "Read the rules" links.
   - Only press **Same market** if both settle on the same event, deadline, time zone and data source.
   - Only confirmed pairs can be traded.
3. **Trade:** live prices are refreshed and the full cost, fees and locked-in profit are shown before anything is placed.
4. **Settings:** **Live trading** is off by default. While it's off, Trade only makes paper trades.

## How a trade is placed
1. It buys on Polymarket US first, as an immediate-or-cancel order: whatever doesn't fill right away is cancelled.
2. It then buys the opposite side on Kalshi, for exactly the number of contracts that filled.
3. If Kalshi can't fill all of them, the trade is marked **NOT HEDGED** in the Trades tab, with a **Retry hedge** button.
   - Retry hedge buys the missing contracts at Kalshi's current price, even if that's no longer profitable.
   - You can also sell the extra contracts on Polymarket yourself.

## Safety built in
- Keys are stored only on this computer, in `~/.arb-scanner/`, readable only by your user account. They're only used to sign requests sent straight to each exchange.
- The app only accepts connections from your own computer.
- Every trade has to pass these checks:
  - you confirmed the pair is the same market,
  - the gap still exists at refreshed prices,
  - the trade is within your max-per-trade limit,
  - both accounts have enough cash.

## Limits to know
- **Fees are estimates.** They use Kalshi's 0.07 × p × (1 − p) formula and each Polymarket US market's fee coefficient. The exchanges' actual fees are final.
- **Real gaps are rare and short-lived.** Fast bots close most of them within seconds. Expect few hits, and expect some to disappear when you press Trade.
- **Kalshi sports markets aren't available in Massachusetts.** A court order in early 2026 blocked them there.
- Not financial advice.

## On your phone
Settings → **Phone & notifications** → turn on **Open on my phone**. The app makes a private link through Cloudflare's free secure tunnel (it downloads Cloudflare's `cloudflared` program once). Point your phone camera at the QR code — you're logged in for 30 days — then Share → **Add to Home Screen**. Works on Wi-Fi or cellular while the laptop is on, awake, and the app is running. The link changes when the app restarts; with notifications on, your phone gets the new one. Live trading and phone access can only be switched on/off from the laptop.

## Notifications
Turn on **Push notifications**, install the free **ntfy** app, and subscribe to the topic shown. You get an alert when a new bet passes your filters with at least the chosen **chance of profit** (default 70%) and expected profit. Chance of profit = 100% for arbitrage; for hedged/value bets it's the fair probability of the outcome where you come out ahead. The same bet won't alert again for 12 hours unless its profit grows by 50%.

## New in this version
- **Robinhood** (prices only, no login): the app reads Robinhood's public prediction-market prices from its own exchanges (Rothera, ForecastEx, Crypto.com). Contracts Robinhood routes to Kalshi are skipped, since buying on Kalshi directly is cheaper. Legs on Robinhood show **✋ Place by hand in the Robinhood app**. Fees counted: 10%·p·(1−p) commission, max 1¢ a contract (5% with Robinhood Gold, which you can tick in Settings), plus ~1¢ exchange fee.
- **Gemini Predictions** (its own exchange, 18+): prices are scanned automatically; link an API key in **Accounts** to trade it from the app (gemini.com → Settings → API, with trading permission; accept the Predictions terms once on gemini.com).
- **Stricter "same bet" check**: pairs only match when they're the same *kind* of question. "Closest race", "margin of victory", "popular vote", "flip", "nominee", "finalist/conference", "top 4", seat counts, turnout and mention markets never pair with a plain "who wins" market, and both must name the same state/district, year and candidate/team.
- **Multi-bet hedges and arbitrage**: for events where exactly one outcome wins (a nomination, a multi-candidate race), the app looks for combinations of 3+ bets across sites (YES and/or NO on several outcomes) that lock in a profit whoever wins, or keep the worst case within your hedge level. Each card shows the profit for every possible winner. If a site's list of outcomes might be incomplete, a "None of these" outcome is included so the math stays honest.


## Selling early (Trades → Open positions)
Every position you hold — trades placed from the app, and bets you placed by hand and recorded with
**"✓ I placed these — track it"** (in *How to place it*) — is re-priced every scan:

- **Sell now (E):** what you'd get selling every side into the current bids, level by level, after fees
  (Kalshi/Gemini/Polymarket/Robinhood charge their fee again on a sale; PredictIt keeps 10% of the profit).
- **Hold (H):** what comes back at settlement in the worst outcome (locked in for arbitrage).
- **Sell both now** shows (and your phone gets an alert) when E ≥ H: more money, sooner.
- **Can cash out early** shows when selling is profitable (E > what you paid) and the best bet listed now
  earns more than twice the yearly rate of holding the rest.

Kalshi, Polymarket US and Gemini sides are sold from the app (immediate-or-cancel, only at the shown bid
or better; the least-liquid side first, and if it can't sell, nothing is sold). Robinhood and PredictIt
sides are sold by hand — do those first, then sell the rest, then tap **I sold it**.
