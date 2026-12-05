# BidDue replay against past picks

Rules: **Example GovCon IT services (synthetic buyer)** v1 (`fab36f01f19a`). Mapping fixed before the run: tiers T1, T2 = bid, others = no_bid.

This is agreement between the rules and the buyer's own past decisions. It is not accuracy: past picks also reflect workload, timing and luck.

## Headline: held-out items

### held-out items

- Agreement with past picks: **3/5 = 60%** (95% range 23% to 88%)
- Baseline, always saying 'no_bid': 60%
- Cohen's kappa (agreement beyond chance): 0.17
- Agreement on the buyer's bids: 50%; on their no-bids: 67%

| buyer did \ rules said | bid | no_bid |
|---|---|---|
| bid | 1 | 1 |
| no_bid | 1 | 2 |

- ⚠ Small sample: 5 items. One item moves agreement by 20 points; the 95% range above is the honest figure.
- ⚠ No better than always saying 'no_bid'.

## Items used to tune the rules (expect these to look better)

### tune

- Agreement with past picks: **5/5 = 100%** (95% range 57% to 100%)
- Baseline, always saying 'no_bid': 80%
- Cohen's kappa (agreement beyond chance): 1.00
- Agreement on the buyer's bids: 100%; on their no-bids: 100%

| buyer did \ rules said | bid | no_bid |
|---|---|---|
| bid | 1 | 0 |
| no_bid | 0 | 4 |

- ⚠ Small sample: 5 items. One item moves agreement by 20 points; the 95% range above is the honest figure.
- ⚠ Meets the 85% target on this sample, but the 95% range starts at 57%, so the target is not shown to hold.

## Same notice scored 3 times

- Same tier every time: 10/10 items (100%)
- Same AI answer every time: 6/6 notice-question pairs (100%)

## Disagreements: 2

- `RFQ1789012` Data Analytics Platform: buyer **no_bid**, rules **bid** (T2, score 85). +40 On our GSA schedule SIN (54151S); +20 Scope we deliver (cloud, migration, help desk, cyber, data); +15 At least 14 days to respond; +10 AI: the work is mainly IT we deliver. Note: team was at capacity that week
- `FP-B4CC93EA46AA4E7A` Website Modernization: buyer **bid**, rules **no_bid** (T3, score 0). -10 Source data needs a human check. Note: known buyer; bid despite the gaps

⚠ Scored on the latest stored version, which may include amendments made after the decision: W912DY26R0012, ocds-h6vhtk-SYN001, RFQ1789012.

Labels with no stored opportunity (excluded): NOT-IN-STORE-0001

What would make this convincing: freeze the rules and the mapping in writing first; keep a held-out split the rules were never tuned on; use 50+ labelled items; have the buyer re-label 10 items blind to see how consistent past picks themselves are; then run two weeks in shadow mode on live notices.
