# Backtest strategy template: how to fill it

This is the Excel / CSV file used to **import many strategies at once** into the
Backtest page, and the same layout you get from **Export strategies**. It
works on the **Options Backtest** tab (NIFTY, SENSEX) and the **Crude
Backtest** tab (CRUDEOIL options or futures).

**One row is one strategy.** Each strategy has some columns for the whole
strategy (name, index, times, days, MTM...), then a group of columns for each
leg (`L_1_...`, `L_2_...`, up to `L_6_...`).

The code that reads the file is `backend/backtest/template.py`. If this guide
and the code ever disagree, the code wins, and this guide should be fixed.

---

## Contents

1. [Quick start](#1-quick-start)
2. [File rules](#2-file-rules)
3. [How values are written](#3-how-values-are-written)
4. [Strategy columns](#4-strategy-columns)
5. [Leg columns](#5-leg-columns)
6. [Strike rules](#6-strike-rules)
7. [Stop-loss, target, trailing stop-loss and Wait & Trade](#7-stop-loss-target-trailing-stop-loss-and-wait--trade)
8. [MTM stop-loss and target](#8-mtm-stop-loss-and-target)
9. [Range breakout (RBO)](#9-range-breakout-rbo)
10. [Associated hedge](#10-associated-hedge)
11. [After a stop-loss or target: re-entry, re-cost, re-execute](#11-after-a-stop-loss-or-target-re-entry-re-cost-re-execute)
12. [Journeys](#12-journeys)
13. [Crude oil: options and futures](#13-crude-oil-options-and-futures)
14. [The broker template's columns](#14-the-broker-templates-columns)
15. [Examples](#15-examples)
16. [The import report and common mistakes](#16-the-import-report-and-common-mistakes)

---

## 1. Quick start

1. Open **Backtest → Options Backtest** (or **Crude Backtest**).
2. Press **Template**. It downloads one **.zip** holding two files:
   - **`backtest-template-options.xlsx`** (or `-crude.xlsx`), the template, with three sheets:
     - **Strategies**: the rows to fill, already holding examples of every feature;
     - **How to fill**: a short version of this guide;
     - **Journey**: the journey format;
   - **`BACKTEST_TEMPLATE.md`**, this guide.

   Unzip it (on Windows: right-click → Extract All) and fill the .xlsx.
3. Fill one row per strategy. Delete the example rows you don't want.
4. Press **Import strategies** and choose the file. Choosing the downloaded
   .zip itself also works: the .xlsx inside it is read.
5. The file becomes a **new basket** named after the file, with every strategy
   ticked. A report lists each row: ✓ imported (with any notes) or ✕ not
   imported (and why).
6. Press **Run all** (or tick some and **Run selected**).

To change strategies you already have, press **Export strategies**. It writes
the open basket into this same template. Edit it and import it again; it comes
back as a new basket, and the old one is not changed.

---

## 2. File rules

| Rule | Detail |
|---|---|
| File type | **.xlsx** or **.csv**. A CSV can use commas, semicolons or tabs; save it as "CSV UTF-8". The template's own .zip download is read too (the one .xlsx inside it). |
| Which sheet | The sheet named **Strategies**, or else the first sheet whose first row has a **Strategy Name** column. |
| First row | The column names. Every row after that is one strategy. Empty rows are skipped. |
| Column order | Any order. Columns the template doesn't know are ignored. |
| Column names | Case, spaces, underscores and brackets don't matter: `Strategy Name`, `STRATEGY_NAME` and `strategyname` are the same column. |
| Legs | `L_1_...` to `L_6_...`. The template has 4 leg groups; for a 5th or 6th leg add `L_5_Side`, `L_5_OptionType` ... the same way. A leg is used only when its **`L_n_Side`** is filled. Legs don't have to be consecutive. |
| Size | Up to 5 MB. |
| Baskets | A basket holds 1,000 strategies (Options and Crude). A file with more becomes several baskets: "file (1)", "file (2)" ... |
| Which tab | The Options tab takes NIFTY and SENSEX rows; the Crude tab takes CRUDEOIL rows. A row for the other tab is refused, with a reason. |
| Journeys in a CSV | A journey contains commas, so in a CSV that cell must be in quotes. Excel adds them when it saves as CSV; take care only if you write the CSV by hand. |

---

## 3. How values are written

Case never matters (`sell` = `SELL`), and extra spaces are fine.

**Amounts** (stop-loss, target, Wait & Trade, MTM, trailing stop-loss):

| Write | Means |
|---|---|
| `30 PERCENT` (also `30%`, `30 PCT`) | 30 percent |
| `20 POINTS` (also `20 POINT`, `20 PTS`, `20 PT`) | 20 points. For MTM, points are **rupees**. |
| `20 RS`, `20 ₹`, `20 RUPEES` | The same as POINTS |
| `30` (a bare number) | **PERCENT** for a leg's stop-loss, target and Wait & Trade; **POINTS (₹)** for MTM |
| `NONE`, blank, `0`, `NA`, `N/A`, `-`, `NULL` | Not set |

Write amounts **without thousands commas**: `5000 POINTS`, not
`5,000 POINTS`.

**Times:** `09:20`, `9:20`, `09_20_00`, `0920`, or an Excel time cell. `00:00`
and `00_00_00` mean "not set".

**Yes / no columns:** `YES`, `Y`, `1`, `TRUE`, `ON` mean yes; anything else
(blank included) means no.

> **Excel tip:** a value that starts with `-` or `+` (for example
> `-2.5 PERCENT`) is taken by Excel as a formula and shows `#NAME?`. Type an
> apostrophe first (`'-2.5 PERCENT`) or format the column as Text. Cells in a
> downloaded or exported template are already text, so editing them is safe.

---

## 4. Strategy columns

| Column | What it does | Values | If blank |
|---|---|---|---|
| **Strategy Name** | The strategy's name in the basket (up to 80 characters) | any text | "Imported strategy" |
| **Index** | What it trades | `NIFTY`, `SENSEX` (Options tab); `CRUDEOIL` (Crude tab). `NIFTY50`, `NIFTY 50`, `CRUDE`, `CRUDE OIL` work too. | NIFTY (Options tab), CRUDEOIL (Crude tab) |
| **Instrument** | Crude tab only: the options, or the futures' own price | `OPTIONS`, `FUTURES` (anything starting `FUT`) | OPTIONS |
| **Expiry** | Which expiry the options are | `WEEKLY` (or `WEEK`), `MONTHLY` (or `MONTH`). `CURRENT` / `CW` = the default. Crude options are always monthly. | WEEKLY (Options), MONTHLY (Crude) |
| **EntryTime** | Entry time. A time is its first second: `09:20` is the 09:20 minute's open. | NIFTY / SENSEX `09:15`-`15:30`; crude `09:00`-`23:55` | 09:20 (Options), 10:00 (Crude) |
| **ExitTime** | Exit time. INTRADAY: the same day, after the entry. STBT: the **next trading day**. POSITIONAL: on the exit day. | a time | 15:15 (Options), 23:00 (Crude) |
| **TradeType** | How long a trade is held | `INTRADAY`; `STBT` (also `BTST`, `OVERNIGHT`, `NEXTDAY`): out at ExitTime on the next trading day; `POSITIONAL` | INTRADAY |
| **ExitDTE** | POSITIONAL **options**: out at ExitTime this many trading days before the expiry | `0` = the expiry day, `1` = the day before ... up to `30` | 0 |
| **HoldDays** | POSITIONAL **crude futures**: trading days held | `1`-`60` | 1 |
| **Days** | Which days it enters | Weekdays: `MON TUE WED THU FRI` (any of them; `MONDAY` works too). Or days to expiry (options only): `DTE 0 1 2` (0 = the expiry day, up to 10). `ALL`, `DAILY`, `EVERY DAY` = every weekday. | every weekday |
| **RBO_Start** | Range breakout: when the range starts | a time | EntryTime (when RBO_End is set) |
| **RBO_End** | Range breakout: when the range ends. **Blank = no breakout.** | a time, before the exit (or the session close for STBT / POSITIONAL) | no breakout |
| **RBO_On** | What the range is of | `PREMIUM` (each leg's own premium), `INDEX` (also `SPOT`) the index. Crude futures: always the futures price. | PREMIUM |
| **MTM_StopLoss** | Overall stop-loss on the whole strategy | `NONE`, `5000 POINTS` (₹), `80 PERCENT` (see [section 8](#8-mtm-stop-loss-and-target)) | none |
| **MTM_Target** | Overall target on the whole strategy | `NONE`, `5000 POINTS`, `2 PERCENT` | none |
| **Multiplier** | Every leg's lots are multiplied by this | `1`-`50` | 1 |
| **Slippage_%** | Slippage on each fill, as a % of the price | `0`-`5` (e.g. `0.5`) | the ⚙ Settings slippage (0.5% unless you changed it) |
| **Hedge_Legs_Enabled** | Use the legs' hedges (the `L_n_Hedge` columns and the journeys' hedges). With NO, every hedge is ignored. | `YES`, `NO` | NO |
| **MoveSLToCost** | StockMock's "Move SL to cost": when any leg's stop-loss is hit, every other open leg's stop-loss moves to its own entry price from the next minute. It only tightens. Such an exit is marked "SL at cost". Options only. | `YES`, `NO` | NO |
| **ProtectProfits** | StockMock's "Protect The Profits" on the whole strategy's P&L, in ₹ (see [section 8](#8-mtm-stop-loss-and-target)) | `NONE`, `LOCK 1000 AT 0`, `TRAIL 1000 BY 500`, `LOCK 1000 AT 0 TRAIL 1000 BY 500` | none |

Notes:

- **STBT on an expiry day:** with the ⚙ Settings tick "consider next week for
  STBT" (on by default), a trade entered on an expiry day goes into the next
  expiry.
- **With a range breakout,** EntryTime is not when the legs fill (they fill on
  the breakout). It is only used as RBO_Start when that is blank.

---

## 5. Leg columns

Replace `n` with the leg number, 1 to 6: `L_1_Side`, `L_2_Strike` ...

| Column | What it does | Values | If blank |
|---|---|---|---|
| **L_n_Side** | Buy or sell. **A leg is used only when this is filled.** | `BUY`, `SELL` | leg not used |
| **L_n_OptionType** | Call or put. Crude futures: leave blank. | `CE`, `PE` (`CALL`, `PUT`, `C`, `P` too) | required for options |
| **L_n_Lot** | Lots of this leg (× Multiplier). The lot size comes from ⚙ Settings: NIFTY 65, SENSEX 20, crude oil 100 barrels (Oct 2026). | `1`-`100` | 1 |
| **L_n_Strike** | Which strike: see [section 6](#6-strike-rules). Crude futures: leave blank. | `ATM`, `OTM 2`, `ITM 1`, `ATM +1%`, `PREMIUM ~100`, `STRADDLE WIDTH 0.5`, `STRADDLE PREMIUM ~50%` ... | ATM |
| **L_n_StopLoss** | The leg's stop-loss, from its entry fill | `NONE`, `30 PERCENT`, `20 POINTS` | none |
| **L_n_Target** | The leg's target, from its entry fill | `NONE`, `50 PERCENT`, `40 POINTS` | none |
| **L_n_TrailSL** | Trailing stop-loss (needs L_n_StopLoss): see [section 7](#7-stop-loss-target-trailing-stop-loss-and-wait--trade) | `NONE`, `EVERY 10 PERCENT MOVE 5 PERCENT`, `EVERY 20 POINTS MOVE 10 POINTS`, `ON CLOSE` | none |
| **L_n_WaitBeforeTrade** | Wait & Trade: enter only after the price moves this much from its price at the entry time | `NONE`, `10 PERCENT DOWN`, `5 POINTS UP`; with no direction, DOWN for a SELL and UP for a BUY | none |
| **L_n_BreakoutOn** | With a range breakout: enter when the range's high or low breaks | `HIGH`, `LOW` (anything starting with L = LOW) | HIGH for a BUY, LOW for a SELL |
| **L_n_Hedge** | The leg's associated hedge (needs Hedge_Legs_Enabled = YES): see [section 10](#10-associated-hedge) | `NONE`, `PREMIUM ~5`, `2.5 PERCENT`, `-2.5 PERCENT`, `OTM 6`, plus optional `LOTS 2` and `SELL` | none |
| **L_n_ActionOnSlHit** | What happens after the leg's stop-loss: see [section 11](#11-after-a-stop-loss-or-target-re-entry-re-cost-re-execute) | `NONE`, `1 RE_ENTRY`, `2 RE_COST`, `1 RE_EXECUTE`, `JOURNEY` | stop (nothing more) |
| **L_n_ActionOnTargetHit** | What happens after the leg's target | the same values | stop |
| **L_n_Journey** | The journey legs, used with `JOURNEY` above: see [section 12](#12-journeys) | `M.SL: SELL\|PE\|ATM\|NONE\|30 PERCENT\|NONE, ...` | none |

---

## 6. Strike rules

The strike is picked when the leg enters, from the stored option chain:
NIFTY / SENSEX **ATM−10 to ATM+10** strikes, crude oil **ATM−3 to ATM+3**.
The ATM is the strike nearest the index at that moment.

| Write | Meaning | Allowed |
|---|---|---|
| `ATM` | At the money | |
| `OTM 2` | 2 strikes out of the money: **above** ATM for a CE, **below** for a PE | up to 10 (crude 3) |
| `ITM 1` | 1 strike in the money: **below** ATM for a CE, **above** for a PE | up to 10 (crude 3) |
| `ATM +2` / `ATM -2` | 2 strikes above / below ATM, whatever the option type | −10 to +10 |
| `ATM +1%` / `ATM -1.5%` (`+1 PERCENT` too) | The strike nearest the index × (1 + 1%) | −30% to +30% |
| `PREMIUM ~100` (also `PREMIUM 100`, `PREMIUM =100`) | The strike whose premium is **closest** to ₹100 | 0.05 and up |
| `PREMIUM >=100` | The closest premium **at or above** ₹100 | |
| `PREMIUM <=100` | The closest premium **at or below** ₹100 | |
| `STRADDLE WIDTH 0.5` | ATM + 0.5 × the ATM straddle's premium (CE + PE). The sign is yours: use `0.5` for a CE above and `-0.5` for a PE below. | −5 to +5 |
| `STRADDLE PREMIUM ~50%` | The strike whose premium is closest to 50% of the ATM straddle's premium; `>=` / `<=` work as with PREMIUM | 1% to 300% |

`CP 100` is accepted as PREMIUM ~100 and `SP 50` as STRADDLE PREMIUM ~50%.

---

## 7. Stop-loss, target, trailing stop-loss and Wait & Trade

**Stop-loss and target** are measured from the leg's entry fill. `30 PERCENT`
on a sell at ₹100 stops out at ₹130; `20 POINTS` stops out at ₹120. For a buy
they work the other way round. The fill includes slippage, as StockMock's
does.

**Trailing stop-loss** (`L_n_TrailSL`). For options it needs `L_n_StopLoss`,
and there are two kinds:

- **`EVERY X MOVE Y`**: every time the price moves X in the leg's favour, the
  stop-loss moves Y the same way. X and Y can each be PERCENT (of the entry)
  or POINTS, for example `EVERY 10 PERCENT MOVE 5 PERCENT` or
  `EVERY 20 POINTS MOVE 10 POINTS`.
- **`ON CLOSE`**: each minute that closes better than the entry (or than the
  last close that moved the stop-loss) sets the stop-loss at the leg's
  stop-loss distance from that close. For example, sell at 100 with a 25% SL
  → SL 125; a minute closes at 90 → SL 112.5; a later close at 98 → SL stays
  112.5.

For **crude futures** there is a third kind, a stock's trailing stop:

- **`PEAK X`** (also `PEAK X AFTER Y`): the stop-loss follows X (PERCENT or
  POINTS = ₹) below the highest price since the entry - above the lowest, for
  a sell. With `AFTER Y` it starts only once the price has gone Y the leg's way.
  It needs no `L_n_StopLoss`; with one, the tighter of the two holds. For
  example, `PEAK 1 PERCENT AFTER 2 PERCENT`.

It never loosens. A stop-loss hit after it has trailed exits as "Trailing SL".

**Wait & Trade** (`L_n_WaitBeforeTrade`): at the entry time the leg doesn't
enter yet. It waits for its premium to move the set amount from its price at
the entry time, then enters. `10 PERCENT DOWN` on a sell at ₹100 enters when
the premium reaches ₹90; `5 POINTS UP` on a buy at ₹100 enters at ₹105.

---

## 8. MTM stop-loss and target

The overall stop-loss / target on the strategy's combined P&L:

- **`5000 POINTS`** (or a bare `5000`): ₹5,000.
- **`2 PERCENT`**: a percent of the legs' entry premiums × the lot size.

```
level = (sum of each main leg's entry premium × its lots) × lot size × Multiplier × MTM %

NIFTY: CE 200 + PE 200 at 2%, lot 65   →  (200 + 200) × 65 × 2% = ₹520
Crude: CE 150 + PE 150 at 2%, lot 100  →  (150 + 150) × 100 × 2% = ₹600
```

It counts only once a leg has entered.

**Protect The Profits** (`ProtectProfits`; the editor's "+ Protect The Profits"),
in rupees on the same combined P&L:

- **`LOCK 1000 AT 0`** - Lock Minimum Profit: once the profit reaches ₹1,000,
  everything exits if it falls back to ₹0.
- **`TRAIL 1000 BY 500`** - Trail Profits: for every ₹1,000 of profit, the
  profit kept rises by ₹500 (₹1,000 keeps ₹500, ₹2,000 keeps ₹1,000 ...).
- **`LOCK 1000 AT 0 TRAIL 1000 BY 500`** - Lock & Trail Profits: ₹1,000 locks
  ₹0, then every further ₹1,000 raises it by ₹500 (₹2,000 keeps ₹500).

```
profit kept = lock + whole steps of (best P&L - reach) / every × trail
best P&L ₹3,400 with LOCK 1000 AT 0 TRAIL 1000 BY 500  →  0 + 2 × 500 = ₹1,000
```

The best P&L is taken at each minute's close and the profit kept is checked
from the next minute, like the MTM stop-loss (with "check the overall MTM on
candle close only" off, on the minute's high / low too, exiting where the P&L
meets it). With an MTM stop-loss as well, the higher of the two counts. The
exit is marked "Profit locked" or "Profit trailed". The editor keeps
StockMock's limits on what is typed (the profit to reach at least ₹500, the
increase ₹500 - ₹100 after a lock - and the profit locked and the trail at
most half of what they follow); an imported file only needs the lock below
the profit to reach and the trail no more than its increase.

---

## 9. Range breakout (RBO)

Set **RBO_End** (and usually RBO_Start) to use one. The range runs from the
first tick of RBO_Start to the first tick of RBO_End.

- **`RBO_On` = PREMIUM**: each leg's strike is fixed at the range start. The
  leg enters when its own premium breaks above the range high
  (`L_n_BreakoutOn` = HIGH) or below the range low (LOW).
- **`RBO_On` = INDEX**: the range is the index's. A leg with HIGH enters when
  the index breaks above the range high, and one with LOW when it breaks
  below the low. It enters at the end of that minute, at the strike nearest
  the index then.
- **Crude futures**: the range is of the futures price.
- **Wait & Trade with a breakout** works on the premium: from the premium's
  range edge (for example range high + 10%), or, after an index breakout,
  from the premium at the breakout.

Example: a BUY CE with HIGH and a BUY PE with LOW on an INDEX range
09:15-09:30 buys a call if NIFTY breaks up and a put if it breaks down.

---

## 10. Associated hedge

A protective option for a leg (StockMock's "associated hedge"). It has the
same type and expiry as the leg, **enters at the same moment as the leg and
exits when the leg exits**. It needs **`Hedge_Legs_Enabled` = YES**.

Write a strike rule, then optionally `LOTS n` and `SELL`:

| Write | Meaning |
|---|---|
| `PREMIUM ~5` | The strike with a premium closest to ₹5 (`>=` / `<=` work too) |
| `2.5 PERCENT` / `+2.5 PERCENT` | **2.5% above the leg's own strike**, to the nearest strike. A CE sold at 22700 → 23267.5 → the **23250** strike. |
| `-2.5 PERCENT` | 2.5% below the leg's own strike: a PE sold at 22600 → 22035 → the **22050** strike |
| `OTM 6`, `ATM +8` | Strikes from ATM, up to ATM ± 40 |
| `STRADDLE WIDTH 1`, `STRADDLE PREMIUM ~10%` | As in [section 6](#6-strike-rules) |
| `... LOTS 2` | 2 lots (default: the leg's lots) |
| `... SELL` | Sell the hedge (default: BUY) |

For example, `PREMIUM ~5 LOTS 2` buys 2 lots of the ≈₹5 strike.

- A hedge strike beyond the stored ATM ± 10 is priced with Black-Scholes and
  marked "estimated".
- The hedge's P&L is part of the strategy's, and its orders pay charges.
- The results show the **Associated hedge cost**.
- Crude futures have no hedges.

---

## 11. After a stop-loss or target: re-entry, re-cost, re-execute

Set **`L_n_ActionOnSlHit`** (after the stop-loss) and/or
**`L_n_ActionOnTargetHit`** (after the target). The number is how many times,
from 1 to 20.

| Write | What happens |
|---|---|
| `NONE` (or blank, `STOP`, `0`) | The leg is done |
| `1 RE_ENTRY` | Same strike. It enters again when the premium comes back to **the previous entry price**. |
| `2 RE_COST` | Same strike. It enters again when the premium comes back to **the first entry price**. |
| `1 RE_EXECUTE` | The leg's whole entry logic runs again at the close of the exit minute: **a new strike** by its strike rule, and Wait & Trade as set. |
| `JOURNEY` | Starts the next leg written in `L_n_Journey` (see the next section) |

`RE-ENTRY`, `REENTRY` and `RE_ENTRY 2` are read too.

- With Wait & Trade set, a re-entry waits from the exit minute's close and a
  re-cost from the previous entry.
- **ActionOnSlHit needs a StopLoss, and ActionOnTargetHit needs a Target.**
  Without one it is left out, and the import report says so.

---

## 12. Journeys

A journey lets a leg's stop-loss or target start a **different next trade**:
a new side, type, strike, SL and target. That trade can have its own next
trade, up to 5 levels deep.

**Smart Journey** (the strategy editor's tick box: waits - the next minute or
the premium moving X% - repeats of a leg up to 3 times, and a separate
SL Profit path for a trailing stop-loss that exits in profit) is not part of
StockMock's template: a template exported from a Smart Journey strategy
carries its legs without their journeys, and an imported one starts with it off.
Nor is a leg's own expiry (the leg's Weekly / Next Weekly / Monthly in the
editor): the template's Expiry is the strategy's, and an exported leg is in it.

### The format

```
PATH: SIDE | OPTION_TYPE | STRIKE | TARGET | STOP_LOSS | WAIT_BEFORE_TRADE  [ | HEDGE | LOTS ]
```

- **Comma** (`,`) separates the rules. A semicolon or a new line works too.
- **Colon** (`:`) separates the path from the trade.
- **Pipe** (`|`) separates the trade's parts.
- Note the order: **TARGET comes before STOP_LOSS.**

### The path

The path says **when** the trade starts. It begins with `M` (the leg itself),
then one `.SL` or `.TGT` step per level:

| Path | Starts when |
|---|---|
| `M.SL` | the leg's stop-loss is hit |
| `M.TGT` | the leg's target is hit |
| `M.SL.SL` | the `M.SL` trade's stop-loss is hit |
| `M.SL.TGT` | the `M.SL` trade's target is hit |
| `M.TGT.SL` | the `M.TGT` trade's stop-loss is hit |

A path needs its parent: `M.SL.TGT` needs an `M.SL` rule.

### The parts

| Part | Values |
|---|---|
| SIDE | `BUY`, `SELL` |
| OPTION_TYPE | `CE`, `PE` (`FUT` for crude futures) |
| STRIKE | Any rule from [section 6](#6-strike-rules), worked out when that trade starts (crude futures: `ATM`, ignored) |
| TARGET | `NONE`, `0.5 PERCENT`, `20 POINTS` |
| STOP_LOSS | `NONE`, `30 PERCENT`, `20 POINTS` |
| WAIT_BEFORE_TRADE | `NONE` (or `0 PERCENT`), `10 PERCENT DOWN`, `5 POINTS UP` |
| HEDGE (optional, 7th) | As in [section 10](#10-associated-hedge), for example `PREMIUM ~5` or `2.5 PERCENT`; needs Hedge_Legs_Enabled = YES |
| LOTS (optional, 8th) | That trade's lots. When left out, the leg's lots. To give lots without a hedge, write `NONE` as the 7th part. |

### Rules to remember

- Set the leg's **`L_n_ActionOnSlHit`** to `JOURNEY` to use the `M.SL...`
  rules, and **`L_n_ActionOnTargetHit`** to `JOURNEY` to use the `M.TGT...`
  rules.
- A trade needs a **stop-loss to have `.SL` children** and a **target to have
  `.TGT` children**. Without one, they are left out with a note.
- A journey trade starts at the **close of the minute** its parent exited.
- The same path twice, a path with no parent, or more than 5 levels is an
  error.

### Example

```
M.SL: SELL|PE|ATM|0.5 PERCENT|0.5 PERCENT|0 PERCENT,
M.TGT: SELL|PE|ITM 1|0.5 PERCENT|0.5 PERCENT|0 PERCENT,
M.SL.SL: SELL|CE|ATM|0.5 PERCENT|0.5 PERCENT|NONE,
M.SL.TGT: SELL|CE|ITM 1|0.5 PERCENT|0.5 PERCENT|NONE
```

Read as follows, for a SELL CE leg with a stop-loss and a target, and both
actions set to `JOURNEY`:

- the CE's **SL** hits → sell an ATM PE (target 0.5%, SL 0.5%);
  - that PE's **SL** hits → sell an ATM CE;
  - that PE's **target** hits → sell an ITM 1 CE;
- the CE's **target** hits → sell an ITM 1 PE.

In one cell (commas between rules, written on one line or several):
`M.SL: SELL|PE|ATM|NONE|30 PERCENT|NONE, M.SL.SL: SELL|CE|OTM 1|NONE|30 PERCENT|NONE`

---

## 13. Crude oil: options and futures

Use the **Crude Backtest** tab, with Index = `CRUDEOIL`.

| | Options (`Instrument` = OPTIONS) | Futures (`Instrument` = FUTURES) |
|---|---|---|
| Expiry | Monthly (WEEKLY is changed to MONTHLY, with a note) | leave blank |
| Session | 09:00-23:55 | 09:00-23:55 |
| Lot | 100 barrels | 100 barrels |
| Strikes | ATM−3 to ATM+3 | `L_n_OptionType` and `L_n_Strike` blank |
| Days | weekdays or `DTE ...` | weekdays only (a DTE list is not used: it enters every weekday) |
| POSITIONAL | ExitDTE | HoldDays (1-60) |
| Range breakout | PREMIUM or INDEX | always the futures price |
| Hedges, MoveSLToCost | yes | not used |
| Journey OPTION_TYPE | CE / PE | FUT |

The defaults when blank are entry 10:00 and exit 23:00.

---

## 14. The broker template's columns

A file in the broker's own template layout is read too. Its columns map like
this:

| Broker column | Read as |
|---|---|
| `Portfolio (Strategy Name)` | Strategy Name |
| `L_n_OptionChain` + `L_n_StrikeDepth` (e.g. OTM + 2) | L_n_Strike `OTM 2` |
| `EntryTime` `09_16_00` | 09:16 (`00_00_00` = not set) |
| `Carry_Forward_Days (STBT/BTST)` (used when TradeType is blank) | `1` → STBT. Options with more than 1 → STBT, with a note (use TradeType POSITIONAL + ExitDTE instead). Futures → POSITIONAL with that many HoldDays. |
| `Range_End_time (RBO)` | RBO_End |
| `Hedge_Legs_Enabled` + `HedgeDepth_Value_Type` + `L_n_HedgeDepth` | the leg's hedge: PERCENT → `n PERCENT`, PREMIUM → `PREMIUM ~n`, otherwise `ATM n` |
| a bare number in `L_n_WaitBeforeTrade` + `WaitBeforeTrade_IN(%)` | `1` → PERCENT, else POINTS. The direction is DOWN for a sell, UP for a buy. |
| a bare number in `L_n_TrailSL` + `IndividualLegTrailStep` + `Symbol_Trail_IN(%)` | `EVERY step MOVE number` (in % when Symbol_Trail_IN(%) is 1), with a note to check it. Without the step it is left out. |
| `TrailToCost` | MoveSLToCost, with a note |
| Expiry `NEXT ...` or a fixed date | The current expiry (the history stores the nearest one), with a note |

Other alternative names also work: `Underlying` for Index, `Series` for
Expiry, `Entry` / `Exit`, `L_n_Lots`, `L_n_Type`, `L_n_SL`,
`L_n_WaitAndTrade`, and any column starting with `Slippage`.

---

## 15. Examples

These are the examples in the downloaded template. Columns not shown are
blank or NONE.

**Short straddle with Move SL to cost and a 2% MTM target**

| Column | Value |
|---|---|
| Strategy Name | Short straddle 09:20, SL to cost |
| Index / Expiry | NIFTY / WEEKLY |
| EntryTime / ExitTime / TradeType | 09:20 / 15:15 / INTRADAY |
| Days | MON TUE WED THU FRI |
| MTM_Target | 2 PERCENT |
| MoveSLToCost | YES |
| L_1 | SELL, CE, 1 lot, ATM, StopLoss 30 PERCENT |
| L_2 | SELL, PE, 1 lot, ATM, StopLoss 30 PERCENT |

**STBT straddle with Wait & Trade and hedges**

| Column | Value |
|---|---|
| Strategy Name | STBT straddle W&T 10%, hedged |
| Index / Expiry | NIFTY / WEEKLY |
| EntryTime / ExitTime / TradeType | 09:20 / 09:19 (next day) / STBT |
| MTM_StopLoss | 80 PERCENT |
| Hedge_Legs_Enabled | YES |
| L_1 | SELL, CE, ATM, StopLoss 30 PERCENT, WaitBeforeTrade 10 PERCENT DOWN, Hedge PREMIUM ~5 |
| L_2 | SELL, PE, ATM, StopLoss 30 PERCENT, WaitBeforeTrade 10 PERCENT DOWN, Hedge -2.5 PERCENT |

**Iron condor on 0 and 1 DTE, ₹3,000 MTM stop-loss**

| Column | Value |
|---|---|
| EntryTime / ExitTime | 09:30 / 15:15 |
| Days | DTE 0 1 |
| MTM_StopLoss | 3000 POINTS |
| ProtectProfits | LOCK 1000 AT 0 TRAIL 1000 BY 500 |
| L_1 / L_2 | SELL CE OTM 2 / BUY CE OTM 4 |
| L_3 / L_4 | SELL PE OTM 2 / BUY PE OTM 4 |

**Straddle with a journey on one leg and re-entries on the other**

| Column | Value |
|---|---|
| L_1 | SELL, CE, ATM, StopLoss 30 PERCENT, ActionOnSlHit JOURNEY |
| L_1_Journey | `M.SL: SELL\|PE\|ATM\|NONE\|30 PERCENT\|NONE, M.SL.SL: SELL\|CE\|OTM 1\|NONE\|30 PERCENT\|NONE` |
| L_2 | SELL, PE, ATM, StopLoss 30 PERCENT, ActionOnSlHit 2 RE_ENTRY |

**Index range breakout with trailing stop-losses**

| Column | Value |
|---|---|
| EntryTime / ExitTime | 09:30 / 15:15 |
| RBO_Start / RBO_End / RBO_On | 09:15 / 09:30 / INDEX |
| L_1 | BUY, CE, ATM, StopLoss 25 PERCENT, Target 50 PERCENT, TrailSL EVERY 10 PERCENT MOVE 5 PERCENT, BreakoutOn HIGH |
| L_2 | BUY, PE, ATM, StopLoss 25 PERCENT, Target 50 PERCENT, TrailSL EVERY 10 PERCENT MOVE 5 PERCENT, BreakoutOn LOW |

**Closest-premium strangle on Mon, Tue and Fri, re-executed once after a stop-loss**

| Column | Value |
|---|---|
| Days | MON TUE FRI |
| L_1 | SELL, CE, PREMIUM ~100, StopLoss 40 PERCENT, ActionOnSlHit 1 RE_EXECUTE |
| L_2 | SELL, PE, PREMIUM ~100, StopLoss 40 PERCENT, ActionOnSlHit 1 RE_EXECUTE |

**SENSEX positional: in at 3 DTE, out 1 DTE**

| Column | Value |
|---|---|
| Index | SENSEX |
| EntryTime / ExitTime / TradeType / ExitDTE | 14:00 / 15:00 / POSITIONAL / 1 |
| Days | DTE 3 |
| L_1 | SELL, CE, STRADDLE WIDTH 0.5, StopLoss 50 PERCENT |
| L_2 | SELL, PE, STRADDLE WIDTH -0.5, StopLoss 50 PERCENT |

**Crude oil (Crude tab)**

| Strategy | Settings |
|---|---|
| Crude short straddle 10:00 | OPTIONS, MONTHLY, 10:00-23:00 INTRADAY, MTM_Target 2 PERCENT, ProtectProfits TRAIL 1000 BY 500; SELL CE ATM SL 30 PERCENT; SELL PE ATM SL 30 PERCENT |
| Crude strangle STBT, hedged | OPTIONS, MONTHLY, 15:00-15:00 STBT, Hedge_Legs_Enabled YES; SELL CE OTM 1 SL 40 PERCENT Hedge +2.5 PERCENT; SELL PE OTM 1 SL 40 PERCENT Hedge -2.5 PERCENT |
| Crude futures breakout | FUTURES, 10:00-23:00, RBO 09:00-10:00; BUY (no type, no strike) SL 1 PERCENT, Target 2 PERCENT, TrailSL ON CLOSE, BreakoutOn HIGH |

---

## 16. The import report and common mistakes

After an import, every row is listed:

- **✓ "as written"**: imported exactly as you wrote it.
- **✓ with notes**: imported, with something read a particular way or left
  out. For example: "L2: ActionOnSlHit 1 RE_ENTRY needs a stop-loss - left
  out", "crude oil options are monthly - MONTHLY used", "L1 TrailSL 5 alone
  says no step ... left out".
- **✕ with the reason**: not imported. Each strategy is checked the way the
  backtest reads it, so anything it would refuse is caught here, not
  mid-run.

| Mistake | What happens / fix |
|---|---|
| `L_n_Side` empty | That leg is skipped. A row with no legs at all is refused: "no legs - fill L_1_Side". |
| NIFTY on the Crude tab, or CRUDEOIL on the Options tab | Refused; import it on the other tab |
| More than 6 legs | Refused |
| `OTM 12` (beyond the stored chain) | Refused: the history has ATM−10 to ATM+10 (crude ±3) |
| Lots above 100, Multiplier above 50, Slippage above 5 | Refused with the limit |
| An entry outside the session, or exit before entry (INTRADAY) | Refused with the session hours |
| A range end after the exit time | Refused |
| TrailSL without StopLoss | The trailing stop-loss is left out (note) - except `PEAK`, which needs none |
| ActionOnSlHit without StopLoss / ActionOnTargetHit without Target | Left out (note) |
| ActionOnSlHit = JOURNEY but no `M.SL` rule | The leg stops there (note) |
| A journey written but the action left NONE | The journey is used anyway (note) |
| A journey written but the action is RE_ENTRY / RE_COST / RE_EXECUTE | The journey's rules for that side are not used (note) |
| L_n_Hedge filled but Hedge_Legs_Enabled not YES | Hedges ignored |
| `-2.5 PERCENT` shows `#NAME?` in Excel | Type `'-2.5 PERCENT` or format the column as Text |
| Journey split across CSV columns | Quote the journey cell (Excel does this when saving as CSV) |
| `5,000 POINTS` (a thousands comma) | Refused; write `5000 POINTS` |
| A time Excel turned into a number (`9.2`) | Refused; write `09:20` (Excel keeps that as a time) |
| Days `DTE ...` on crude futures | Not used: futures go by weekdays, so a DTE list means every weekday. List the weekdays instead. |
