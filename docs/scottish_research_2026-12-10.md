# Scottish Looser — desk research notes, 2026-12-10

Four literature sweeps (peer-reviewed, SSRN, exchange data) that fed config/scottish_playbook.md. Kept verbatim-condensed so
the playbook's claims can be traced. "Unverified" means the researcher could not open the primary source.

## A. Index premium selling
1. Cboe benchmarks (Wilshire 2019, Jun-1986–Dec-2018, gross): PUT 9.54%/9.9% vol/Sharpe 0.64/DD −35.5%; BXM 8.50/10.6/0.51/−35.8;
   BXMD 10.22/12.8/0.55/−42.7; CMBO 9.20/10.9/0.55/−38.1; PPUT 6.64/12.1/0.29/−38.9; S&P 500 9.80/14.9/0.45/−50.9.
   Live era (Cboe factsheet Jan-2007–Oct-2026): PUT 7.1%/10.7%/0.52/−32.7% vs S&P 11.0/15.4/0.61/−50.9. 2018 −5.9 vs −4.4; 2020 +2.1 vs +18.4;
   2022 −7.7 vs −18.1. CNDR (Black & Szado 2016): lowest vol 7.23%, worst DD 19% vs 51%; annualised return unverified.
2. Weekly < monthly: Bondarenko 2016 (2006–2015): PUT 6.6% / WPUT 5.6% / S&P 7.1%; WPUT collected 39.3%/yr premium vs PUT 24.1% and returned less.
3. VRP: Carr & Wu 2009 (1996–2003) SPX mean ln(RV/SW) −0.594 (t −9.5). Israelov & Nielsen 2015 (1990–2014): IV−RV 3.4 pts, positive 88% of months,
   3.1 pts in the lowest-VIX buckets. Van Tassel (NY Fed SR867): implied-vol premia fall/flat as systematic risk rises; Cheng (RFS 2019) same.
   Simon & Campasano (JoD 2014): VIX futures contango/backwardation trade profitable net; basis does not forecast VIX. 2026 arXiv 0DTE preprint: Sharpe
   peaks VIX 15–25 — unreviewed.
4. 0DTE: Dim/Eraker/Vilkov (2016–2024) tiny, mostly insignificant VRP; Beckmeyer/Branger/Gayda 2023 retail lost ~$70m net 2021–23, market makers earn it
   via spreads; Cboe 2025: retail 50–60% of SPX 0DTE volume, >95% defined risk; Bryzgalova et al.: retail sub-week spread 12.6%.
5. Wings: no peer-reviewed spread-vs-naked study. ORATS/SteadyOptions SPY 2007–21: 30-DTE 40Δ short put 6.85%/yr, vol 9.1, DD −36.5, win 81.7%;
   40/30Δ spread 1.1%/2.4%/−11.1%/76.1%; return/vol 0.64–0.75 vs 0.46; 4× spreads to match vol → 4.5%, DD −43.6%.
6. Failure modes: Feb 2018 XIV/SVXY −90%+ (Augustin et al. FAJ 2021), PUT −7.6% vs S&P −10.1% in the month but behind for the year; Mar 2020 PUT −28.9%
   peak-to-trough, 201 sessions to recover, +2.1% for 2020 vs +18.4%; 2008 PUT −37.1% vs −55.3%; Aug 2024 BIS Bulletin 95: spike quote-driven, SVIX −56%.
Actionable: 20–45 DTE over weekly/0DTE; ceiling Sharpe 0.5–0.65 with equity-like DD; wing = margin tool not alpha; do not wait for high VIX;
measure fill-vs-mid first. Not supported: retail 0DTE edge; "wings keep most of the premium"; weekly beating monthly net; VIX as monotonic timer;
larger VRP in bears; win rate as edge.

## B. Regime detection and trend
1. MA200/10-month SMA (Faber 1901–2012): CAGR 10.18 vs 9.32, worst DD −42 vs −84; Zakamulin (155 yrs): no significant out-of-sample outperformance;
   daily MA200 cross rules trail buy-and-hold since 2000 with smaller DD; monthly evaluation cuts whipsaw.
2. TSMOM (Hurst-Ooi-Pedersen 2017, 1880–2016): positive every decade, 8 of 10 worst 60/40 drawdowns positive; SG Trend −0.8%/yr 2009–13, +27.3% 2022.
3. Dual momentum (Antonacci 1974–2013: 17.4% CAGR, DD −22.7, Sharpe 0.87) — lookback regressed to median out of sample.
4. Vol-managed (Moreira-Muir 2017): alpha 4.86%/yr; Cederburg et al. 2020 real-time: market Sharpe 0.42 managed vs 0.46 unmanaged → drawdown tool, not Sharpe tool.
5. After VIX spikes (1990–2026, SPX): VIX 30–40 → +2.5% 1m, +6.6% 3m (81% up), +18% 12m; ≥40 → +33% 12m (96% up) but 9 episodes; 20–25 worst bucket
   (12m +5%, 67% up). Backwardation: no directional edge, ~60% higher dispersion.
6. Dips (1950–): month-end ≥10% below high → 12m +15%, 84% up; 11 of 40 corrections became bears; recession is the discriminator.
7. Bears: 2000–02 SPX −47.4 vs BXM −32.5; 2007–09 PUT DD −32.7 vs −50.9; 2022 SPX −18.1, PUT −7.7, BXM −11.4; 2018 fast crash no cushion.
8. Cheng (RFS 2019): cutting short vol when the estimated VIX premium turns negative raised Sharpe. No peer-reviewed OOS breadth/credit-spread filter.
Regime map and "not supported" → playbook §2.

## C. Short-horizon patterns
1. Overnight vs intraday: Lou-Polk-Skouras (JFE 2019) factor profits earned overnight; Boyarchenko et al. (RFS 2023) 02–03 ET hour 3.7%/yr of 5.9%;
   NY Fed Liberty Street 2026-07-01: that drift ≈ zero 2021–25. Single stocks: high overnight return → underperform (Aboody et al. 2018).
2. Reversal: Da-Liu-Schaumburg 0.67%/mo gross declining; de Groot et al. (1990–2009) net 29 bp/wk on 100 largest, −31 bp/wk on 1,500; RSI(2) SPY 1993–2026
   next-day +0.125% (blog), disappears after costs on members (blog).
3. Gaps: no peer-reviewed SPY study; blogs conflict. Unverified.
4. Calendar: pre-FOMC +49 bp (Lucca-Moench 1994–2011) gone after 2015 (Kurov et al. 2021); turn-of-month (McConnell-Xu 1926–2005) untested post-2020;
   weekend effect gone; expiration week +0.45% vs +0.12% (Stivers-Sun 1996–2008); last-30-min momentum 6.86%/yr gross Sharpe 1.73 (Baltussen et al. 2021),
   net ≈ 0 at option spreads.
5. Retail day trading: Brazil 97% lost, 1.1% beat minimum wage (Chague et al. 2020); Taiwan <1% predictably profitable (Barber et al.).

## D. Earnings and single names
1. Straddles: Gao-Xing-Zhang (1996–2010) +2.3% [−1,0], +3.0% [−3,0] gross; −8% at half-spread; Dubinsky et al. (RFS 2019, top-50, 2000–15) announcement-day
   straddle −8%; weekly 2014–17: implied 5.72 vs realised 5.07, median straddle −17.7%, mean ≈ 0; sort on hist−implied: Q1 −5.4%, Q5 +8.8%.
   Vendor 2023–26 (unverified): implied ±9.2 vs realised ±6.3, 25% exceed; large caps 7.9 vs 6.8, 36% exceed.
2. PEAD gone for all-but-microcaps since 2006 (Martineau 2022); announcement premium 66.8 bp/mo (Barber et al. 2013), US 75.9 bp/mo.
3. Momentum: winners 15.3%/yr excess vs market 7.6, skew −4.70, Mar–May 2009 losers +163% vs winners +8% (Daniel-Moskowitz); no test at 1–5 names.
4. Single-name VRP: raw insignificant 32/35 (Carr-Wu); individual variance not priced (Driessen et al. 2009); covered calls on single stocks < buy-and-hold (1994–99).
5. Retail: derivatives traders underperform by >3.5%/mo (Bauer et al. 2009); retail loses 5–9% around earnings (de Silva-Smith-So 2025); weeklies spread 12.6%.
