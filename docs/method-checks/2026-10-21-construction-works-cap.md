# Method check: the construction works cap (21 Oct 2026)

A method check on sample data, not a measure of how good the rules are. Data: the 86 recorded
Find a Tender releases in `tests/fixtures/uk_fts/sample_uk_20261013` and the 24 invented picks in
`tests/fixtures/replay/sample_uk_picks.csv` (no real firm made them). Rules only, no AI. Both runs
used `scripts/quickstart.sh`; the bid mapping (T1, T2 = bid) was fixed before either run.

**Change.** Rules v2 adds a `cap` hard rule, `construction_works`: a notice whose main CPV is
construction work (45, except electrical and heating installation, 4531 and 4533) and whose title
names building work (refurbishment, construction, extension, demolition, roof and so on) can be
T2 at most. It fires on two of the 75 sample notices.

| Notice | Before (v1) | After (v2) |
|---|---|---|
| The Friary Multi-Storey Car Park Refurbishment | T1, score 90 | T2, score 90, capped by `construction_works` |
| Flat roof for Monnow Ward, Bronllys | T3, score 40 | T3, score 40 (cap fires, nothing to lower) |
| Every other sample notice | unchanged | unchanged |

Tiers on the sample: T1 2, T2 3, T3 70 before; T1 1, T2 4, T3 70 after.

**Replay on past notices, before and after.**

| | Before | After |
|---|---|---|
| Held-out: agreement with the invented picks | 9/11 | 9/11 |
| Held-out: skip-everything baseline | 64% | 64% |
| Tuning items: agreement | 9/11 | 9/11 |
| Same verdict across 3 runs | 22/22 | 22/22 |

**Reading it.** The cap does what it was asked to do: the car park is no longer T1, and the
digest says why ("capped by hard rule 'construction_works'", with the title quoted). It does not
change agreement with the picks, because the mapping fixed before the run counts T2 as "bid" and
the invented pick for the car park is "no bid". Moving the car park to T3 would have made the
numbers look better on an item in the tuning split, which is exactly the kind of fitting to past
picks the held-out split is there to catch, so the cap stops at T2 and leaves the decision to a
person. The synthetic cases in `tests/test_works_cap.py` show what the rule catches and what it
deliberately leaves alone (a roof survey, fire alarm installation, heating plant refurbishment).

**Update, rules v3 (review finding).** v2 also demoted genuine services tenders whose titles
name building work, such as "Refurbishment feasibility study" or "Condition survey ahead of roof
replacement". v3 leaves a notice alone when its title says it is a professional service (survey,
feasibility, study, inspection, design and the like) and adds fire-prevention installation
(45343) to the firm's own trades. On the sample it still caps only the car park, so every number
above is unchanged.
