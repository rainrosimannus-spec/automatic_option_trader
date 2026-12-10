# Rumor — evidence notes (2026-12-10, two research sweeps; condensed)

## A. What is left of a public catalyst minutes after publication (abnormal returns, gross of costs)
| class | evidence | same-day magnitude | hit rate | what remains for a 1-minute-late reader |
|---|---|---|---|---|
| activist short report | Ljungqvist & Qian 2016 RFS (113 first reports 2006-11) | −8.2% mean / −5.2% median day 0; stamped reports > −10% within 2 h | 73% fall | the most; names small, borrow-constrained; ~30% open UP (Stice-Lawrence et al.) |
| media takeover rumour | Ahern & Sosyura 2015 RFS (501 rumours 2000-11) | +4.3% day 0 (+6.9% accurate / +3.0% not); 1/3 get a bid in a year | ~70% up day 0 | run-up small vs the print; reversal from day +1 → flat-by-close fits |
| 13D activist stake | Brav et al. 2008; Collin-Dufresne & Fos 2015 | +3% (−1,+1), +6% (−10,+1), no 1-yr reversal | — | half pre-priced; usually filed after the close (next-open gap) |
| analyst revision | Bradley et al. 2014 JF (2002-07) | overnight: +1.83 / −1.49% close-to-open; daytime ±1.8–2.1% inside ±15 min | 75% directional | nearly all in the opening print or within 30 min of the wire |
| Form 4 opportunistic buys | Cohen/Malloy/Pomorski 2012; Brochet 2010 | 82 bp/month alpha; 3-day CAR 1.9% | — | monthly signal; EDGAR posts in ~40 s and prices move before (Rogers et al. 2017) |
| 8-K generic | Lerman & Livnat 2010 (~120k filings) | −0.03…+0.15% 3-day | — | ≈ 0 except bankruptcy (−15% drift) and 1.01+3.03 combos |
| FDA decisions | Rothenstein 2011; minute-data thesis 2026 | +9.4 / −4.5% but heavy run-up; intraday no directional signal | — | binary, mostly overnight; volatility only |
| S&P 500 add | Greenwood & Sammon 2025 JF | 7.4% (1990s) → < 1% (2010-20) | — | nothing |
| WSB / retail attention | Bradley et al. 2024; Barber et al. 2022; Cookson 2024 | +1.1% 2-day pre-2021; herding names −5% next month | — | dead since 2021; attention longs reverse |
| post-news continuation | Boudoukh et al. (S&P 500, DJ Newswire) | identified-news days: +0.7% one-day autocorrelation; no-news extreme moves reverse | — | news = 50% of overnight idio variance vs 12% intraday → most real news is a gap |
| machine latency | von Beschwitz/Keim/Massa; Chordia 2018 | 36% of the 120-s reaction inside 10 s; machine edge gone by 60 s | — | the 60-s poller buys after the first wave |

NOT supported: buying opening gaps in attention names; post-rumour drift; generic 8-K; FDA directional day trades; any edge after the first 60 s on machine-readable wires; S&P adds.

## B. Execution (IBKR, IBIE account, Dec 2026)
- Fixed USD 0.005/sh, min 1.00, max 1%; Tiered 0.0035/sh + venue (~0.003/sh taker) + clearing. SEC §31 $20.60/million on sells; FINRA TAF $0.000195/sh (cap 9.79; $0 Oct–Dec 2026). $10k round trip all-in incl. spread and slippage ≈ 11–25 bp in S&P names, 85–100 bp gross needed for +50 bp net in Russell-2000 names.
- IBIE accounts are NOT subject to the PDT rule (IBKR FAQ 28216926); FINRA abolished PDT 2026-06-04 anyway. No margin calls at IBIE: liquidation without notice.
- Extended hours: only LMT (and STP LMT from 09:30) work outside 09:30–16:00; MKT/STP are dead; TRAIL becomes a market order on trigger; pre-open spreads > 4× daytime (Barclay & Hendershott 2004), 04:00–07:00 ≈ 1% of volume dominated by low-priced names. → entries pre-market only as marketable limits with a spread cap; trailing exits simulated by our own code, not IBKR's TRAIL.
- Flat by close: MOC must reach NYSE by 15:50 / Nasdaq 15:55; fallback marketable LMT at 15:58. Our flat time is 15:55 ET with a marketable limit.
- Shorting: no borrow fee on same-day round trips; Rule 201 (−10% day) makes shorts passive-only; pre-market shorting unverified → shorts paper-only in the dry run.
- Spreads: S&P 500 median quoted 7.3 bp, Russell 2000 24.9 bp (Virtu 2025). Driftless model: P(+0.5% before −1%) = 67%, EV ≈ 0 before costs — the edge must come from the catalyst.
- Day-trader literature: Garvey & Murphy 2005 — 50% of traders / 55% of trades profitable net, profits came from supplying liquidity, every group lost when hitting market makers; Barber et al. (Taiwan) 15–20% profitable in a year, < 1% reliably.
