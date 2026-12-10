# Scottish Looser — playbook (v1, 2026-12-10)

Desk research (four literature sweeps, peer-reviewed + exchange data, 2026-12-10) → regime map → tactics → sizing →
reality check. Loaded into the trader's system prompt at every session; revise it from the scorecard, journal every change.
Numbers are historical and gross unless stated; publication decay is real (PUT Sharpe 0.64 in 1986–2018 → 0.52 in 2007–2026).

## 1. What the evidence supports (and how much)

| tactic | evidence | realistic edge for this account | catch |
|---|---|---|---|
| index_premium — defined-risk short premium on the index, 20–45 DTE | Cboe PUT 1986–2018: 9.5%/yr at 2/3 of S&P vol, Sharpe 0.64 vs 0.45; live era 2007–2026: 7.1%/yr, Sharpe 0.52 (below S&P 0.61); IV−RV ≈ 3.4 vol pts/yr, positive 88% of months, still 3.1 pts when VIX is low (Israelov & Nielsen 2015); Carr & Wu 2009 index VRP strongly negative for the buyer | 3–4 vol pts/yr gross; wings remove ~⅓ of return/vol (ORATS/SteadyOptions 2007–21, not peer-reviewed); realistic Sharpe 0.5–0.65 with equity-like drawdowns | weekly/0DTE is WORSE net: WPUT collects 1.6× the premium of PUT and returns less (Bondarenko 2016); retail 0DTE sellers earn below the spread (Beckmeyer et al. 2023); premium does not rise in bears (Cheng RFS 2019) |
| event_vol — earnings implied vs realised move, defined risk | top-50 liquid names 2000–2015: implied earnings jump > realised "uniformly", announcement-day straddle −8% (Dubinsky, Johannes, Kaeck & Seeger RFS 2019); weekly options 2014–17: implied 5.7% vs realised 5.1%, median straddle −17.7% but mean ≈ 0 (fat tails); pre-announcement run-up: ATM straddle bought day −3 sold day 0 +2–3% gross (Gao, Xing & Zhang JFQA 2018), ≈ 0 after half-spread | sell the move on liquid large caps (iron condor / iron fly day −1 → day +1) where the historical move ≤ implied; ~1 in 3–4 prints exceed the implied | spreads 7–15% of premium; retail buying options into earnings loses 5–9% (de Silva, Smith & So 2025) — never be that buyer |
| trend — directional with the trend | TSMOM positive every decade 1880–2016, pays in 8 of 10 worst 60/40 drawdowns (Hurst, Ooi & Pedersen 2017); MA200 timing cuts drawdown (−42% vs −84% worst, Faber) but has not beaten buy-and-hold since 2010 and is insignificant out of sample (Zakamulin) | a FILTER on exposure, not a return source; on a 1–5 name book momentum is swamped by idiosyncratic vol and crashes (skew −4.7, Daniel & Moskowitz 2016) | whipsaw era since 2010; evaluate trend monthly, not daily |
| reversal — fade a sharp move | SPY 2005–26 own test: open-down >1% days (13/yr), +1% from the open touched 60% of days, 16 of 19 years positive, worst −7.6% (shares; via 0DTE calls untested); large-cap weekly reversal 10–29 bp/wk net 1990–2009 (de Groot et al.) | small and rare; dip-buying after −5…−15% corrections has the best 12-month odds (84% up, +15% median) when no recession follows | no peer-reviewed gap study; RSI(2)-type index dip buying ≈ 0 after costs; "skip the bad days" has no signal: every pre-open filter leaves up-day odds at 51–55% |
| stock — single-name thesis, covered calls on it | announcement-month premium ~0.7–0.9%/mo over non-announcers (Barber et al. 2013); single-name VRP mostly insignificant (Carr & Wu: 32/35 names) and covered calls on single stocks did not beat buy-and-hold (1994–99 study) | hold a stock only for a stated catalyst/thesis; CC on it is yield on a position you want, not an edge | assignment/idiosyncratic jumps; PEAD on large caps is gone since 2006 (Martineau 2022) |
| hedge | protective puts: PPUT 6.6%/yr vs 9.8% (Wilshire 1986–2018) | buy protection only when it is cheap or a specific event demands it | a standing hedge is a tax on the account |

NOT supported, do not build a plan on it: day trading (97% of persistent Brazilian day traders lost, Chague et al. 2020; <1% of Taiwanese day traders predictably profitable, Barber et al.); harvesting the overnight premium (gone 2021–25, NY Fed 2026); pre-FOMC drift (gone post-2015, Kurov et al. 2021); VIX level as a monotonic timing signal; backwardation as a direction signal; a 1% daily target of any kind.

## 2. Regime map (classify at each decision from SPY close, MA200, 252-day high, VIX)

| regime | definition | do | avoid |
|---|---|---|---|
| calm | SPY > MA200, VIX < 20, drawdown > −5% | index_premium at normal size (the premium is there; VRP 3.1 pts in low VIX); event_vol on liquid names; expect to lag SPY in strong rallies | trend overlays (whipsaw), stacking spreads to "catch up" |
| choppy | VIX 20–25 or SPY within 1.5% of MA200 | index_premium small (1 open), short strikes further out (≥1σ); the worst 12-month bucket historically (+5%, 67% up) | leverage, directional bets |
| correction | drawdown −5…−15%, not bear | the best entry odds of the map (12m +15%, 84% up when no recession): put verticals below the low, dip-buy quality names in small size | cutting delta AFTER the drop (vol-scaling lags), buying puts (expensive) |
| panic | VIX ≥ 30 and rising | nothing new on the short-vol side (the VIX premium falls or turns negative as risk rises — Cheng); manage what is open; reversal only with a 0DTE call, never shares at the open | adding short vol, "catching the knife" with size |
| post_spike | VIX peaked > 30 in the last 15 days and is now < 80% of that peak | strongest forward returns in history (3m +6.6%, 12m +18–33%, 9 episodes only): sell put verticals, buy quality names; size by the inverse-variance rule | ignoring that this is 9 episodes |
| bear | SPY < MA200 and MA200 falling | stay small/cash; trend is the only positive-carry sleeve historically; PUT/BXM lose ~⅔ of the index loss | full long exposure, short vol while the premium is negative |

## 3. Sizing and execution on $10k
- One XSP vertical = full loss ≤ 10% of NLV → width ≤ $10 at XSP ≈ 720; two open at most (≤ 20% at risk) — this IS the planned 20% drawdown.
- 20–45 DTE, short strike 0.75–1σ(30d) below spot, close at 60% of the credit earned, otherwise hold to expiry; no stop (defined risk; stops whipsaw — see the XSP stop study).
- Credit floor ≥ 8% of width; otherwise the spread is not worth its commissions ($1/leg) and slippage.
- Mid fills are the benchmark in every study; measure fill-vs-mid on every order — at this size execution is the dominant variable.
- Event trades: day −1 → day +1, liquid large caps only, max loss ≤ 5% of NLV per name.

## 4. Reality check (the scorecard in every briefing)
- Per tactic: closed trades, wins/losses, realised P&L (FIFO, commissions in). A tactic that is net negative after 20 closed trades is suspended until the journal says why.
- Account vs SPY since start: below SPY over 6 months = the account has no reason to exist (Rain, 2026-12-10). Target 2%/month net, planned max drawdown 20%, judgement 2027-06-30.
- Every change to this file is journaled with the evidence that caused it.

## 5. Dry-run baseline — the playbook replayed on real data, 2026-10-09 → 2026-12-09 (scripts/scottish_playbook_replay.py)
Real: SPY/SPX/VIX daily path and the regime classification (22 calm, 2 choppy, 6 correction, 1 panic, 12 post-spike days; the
Nov 20 crash: SPY 690, VIX 35.9). Modelled: XSP spread prices (Black-Scholes at the close, VIX close + 0.8 vol-pt/1% OTM skew,
3% slippage, $1/leg). Window SPY −6.35%.

| | result |
|---|---|
| NLV | 10,000 → 9,860 (−1.40%), max drawdown −15.3% at the Nov 20 trough with two spreads open |
| index_premium | 4 spreads opened (calm, 0.75σ, $9–10 wide, credit 1.30–1.41), 3 settled, 3 wins, +$306; the 733/724P opened 11-11 (calm, VIX 17.5) sat at −$393 unrealised on 12-09 and expires 12-11 — the crash cost of the tactic, as designed |
| reversal | 2 gap-down days (10-30 −1.0%, 11-25 −2.2%) traded with a 0DTE XSP call: −$344 / +$296, net −$47 |
| event_vol / stock / trend | not replayable without option history and single-name data; the earnings calendar and scorecard start the live record |

Reading: in a −6% window the map kept the account near flat by staying out of new short vol in the panic and selling into the
recovery; the drawdown is exactly the two-spread exposure at the bottom. The modelled prices are the weak point — the live
fill-vs-mid log replaces them from here. This file is the starting point, not the verdict.
