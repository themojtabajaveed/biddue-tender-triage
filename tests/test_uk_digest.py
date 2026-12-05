"""The digest and same-day T1 alerts on a day of real Find a Tender notices, rules only."""

from pathlib import Path

from test_uk_rules import NOW, RULES, sample_store

from biddue.cli import main
from biddue.digest import build_digest, pending_alerts, render_html, render_text, write_alerts
from biddue.rubric import load_ruleset


def digest():
    return build_digest(sample_store(), load_ruleset(RULES), NOW)


def test_text_digest_puts_t1_first_with_link_uk_deadline_buyer_value_reasons_and_quotes():
    text = render_text(digest())
    assert text.startswith("BidDue digest, Wed 14 Oct 2026 10:00 BST")
    t1 = text.index("== T1 (score 90 and over): 1 ")
    t2 = text.index("== T2 (score 70 to 89): 4 ")
    assert t1 < text.index("[T1] Fire Risk Assessments - Domestic") < t2
    block = text[text.index("[T1] Fire Risk Assessments") : t2]
    assert "Buyer:    West Lancashire Borough Council" in block
    assert "Value:    £340,000 excluding VAT" in block
    assert "Deadline: Fri 13 Nov 2026 16:00 GMT (30 days left)" in block
    assert "Notice:   https://www.find-tender.service.gov.uk/Notice/096730-2026" in block
    assert "+40 Core work: engineering, inspection or survey services" in block
    assert '"Fire Risk Assessments - Domestic The Council are looking for a suppler to…"' in block
    assert "? AI: the work is mainly inspection" in block  # rules only: AI shown as unknown
    assert "Notice data needs a human check" not in block  # no data problems: a plain miss
    assert "Value:    £3,780,000 including VAT" in text  # the fire alarm notice states gross
    assert "== T3: 70 skipped by your rules" in text and "- 12 x too_big" in text
    assert "AI: not used (rules only)" in text and "Nothing was emailed or posted" in text
    assert "Open Government Licence v3.0" in text


def test_html_digest_has_the_same_facts_and_real_links():
    page = render_html(digest())
    assert page.index("<h2>T1 (score 90 and over): 1</h2>") < page.index("<h2>T2 (score 70 to")
    href = "https://www.find-tender.service.gov.uk/Notice/096730-2026"
    assert f"<a href='{href}'>" in page
    assert "<td>Fri 13 Nov 2026 16:00 GMT (30 days left)</td>" in page
    assert (
        "<q>Fire Risk Assessments - Domestic The Council are looking for a suppler to…</q>" in page
    )


def test_same_day_t1_alerts_are_text_files_written_once(tmp_path):
    store = sample_store()
    rules = load_ruleset(RULES)
    paths = write_alerts(store, pending_alerts(store, rules, NOW), NOW, tmp_path)
    assert sorted(p.name for p in paths) == [
        "alert-T1-ocds-h6vhtk-077bad-v1.txt",
    ]
    alert = (tmp_path / "alert-T1-ocds-h6vhtk-077bad-v1.txt").read_text()
    assert alert.startswith("New T1 today: Fire Risk Assessments - Domestic\n")
    assert "Deadline: Fri 13 Nov 2026 16:00 GMT" in alert and "Quoted from the notice:" in alert
    assert "Nothing was emailed or posted" in alert
    assert pending_alerts(store, rules, NOW) == []


def test_cli_writes_files_only(tmp_path, capsys):
    db = str(tmp_path / "s.db")
    sample_store(db).close()
    common = ["--db", db, "--rules", str(RULES), "--now", "2026-10-14T10:00:00",
              "--out", str(tmp_path / "out")]  # fmt: skip
    assert main(["digest", *common]) == 0
    assert main(["alerts", *common]) == 0
    out = capsys.readouterr().out
    assert out.count("Nothing was emailed or posted") == 2 and "1 alert(s) written" in out
    names = sorted(p.name for p in Path(tmp_path / "out").iterdir())
    assert names == [
        "alert-T1-ocds-h6vhtk-077bad-v1.txt",
        "digest-2026-10-14-1000.html",
        "digest-2026-10-14-1000.txt",
    ]


def test_the_digest_says_why_a_high_score_is_held_at_t2():
    text = render_text(digest())
    block = text[text.index("[T2] The Friary Multi-Storey Car Park Refurbishment") :]
    block = block[: block.index("\n\n")]
    assert ("Score:    90 of 100 (T2, capped by hard rule 'construction_works': "
            "Construction works led by a main contractor, not our services)") in block  # fmt: skip
    assert '"The Friary Multi-Storey Car Park Refurbishment" (Construction works' in block
    assert "capped by hard rule &#x27;construction_works&#x27;" in render_html(digest())
