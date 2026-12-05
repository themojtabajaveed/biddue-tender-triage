# Demo run, 20 Oct 2026 (generated, not edited)

Produced by `scripts/demo.sh` from a clean database. Every number in these files was computed
by the code during that run; nothing was typed in.

- **Data:** synthetic and sample only. Two recorded UK Find a Tender pages (OGL v3), synthetic
  UK pages, nine synthetic US alert emails, and synthetic past-pick labels. No client data.
- **AI:** `gemini-3.5-flash-lite` (free tier), 12 live calls in the run: 3 while scoring (then
  cached) and 9 for the replay's repeat check, which re-asks on purpose. No API key is held in
  the code or the repository; the key came from the environment.
- **Files:** `terminal.txt` (what the screen showed), `summary.txt` (the screenshot block),
  `replay.md` (the full replay report), `scores-explained.txt` (every rule, every notice).

This shows the method on sample data. It is a replay on past notices against synthetic labels,
and says nothing about how the rules would do on a real client's notices.

The three output files above are kept exactly as that run printed them, so they use the
earlier report wording. Today's replay report and summary say "replay on past notices", add a
skip-everything baseline and score each notice three times by default.
