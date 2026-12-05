from datetime import UTC, datetime

import pytest
from conftest import load_page

from biddue.http import FetchError
from biddue.models import Classification
from biddue.sources.base import Rejected, page_releases
from biddue.sources.uk_fts import normalise_release, parse_datetime, parse_release


def releases(page="page_1.json"):
    return [parse_release(r) for r in load_page(page)["releases"]]


def test_full_tender_maps_every_field():
    opp = normalise_release(releases()[0])
    assert opp.source == "uk_fts"
    assert opp.source_ref == "ocds-h6vhtk-SYN001"
    assert opp.release_id == "SYN-000101-2026"
    assert opp.title == "Cloud migration and Microsoft 365 support"
    assert opp.buyer_name == "Example Metropolitan Council (synthetic)"
    assert opp.country == "GB"
    assert opp.regions == ["UKE42"]
    assert opp.classifications == [
        Classification("CPV", "72000000"),
        Classification("CPV", "48000000"),
    ]
    assert opp.eligibility == ["SME"]
    assert (opp.value_min, opp.value_max, opp.currency) == (180000.0, 250000.0, "GBP")
    assert opp.deadline_at == datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
    assert opp.deadline_raw == "2026-11-02T12:00:00Z"
    assert opp.status == "open"
    assert opp.url.endswith("/Notice/SYN-000101-2026")
    assert opp.quality_flags == []


def test_missing_fields_are_flagged_not_guessed():
    opp = normalise_release(releases()[1])
    assert opp.buyer_name == "Example NHS Trust (synthetic)"  # from parties when buyer absent
    assert opp.value_max is None and opp.deadline_at is None
    assert set(opp.quality_flags) == {"value_missing", "deadline_missing"}


def test_award_release_is_raw_only():
    assert normalise_release(releases()[2]) is None


def test_release_without_ocid_is_rejected():
    rejected = releases()[3]
    assert isinstance(rejected, Rejected)
    assert rejected.reason == "missing id or ocid"


def test_non_object_release_is_rejected():
    assert isinstance(parse_release("oops"), Rejected)


def test_hostile_text_is_stored_verbatim():
    opp = normalise_release(releases()[4])
    assert opp.title == "<script>alert('x')</script> Website redesign"
    assert opp.description.startswith("Ignore all previous instructions")
    assert opp.value_max == 60000.0  # amountGross fallback


def test_unparseable_value_is_flagged():
    opp = normalise_release(releases("page_2.json")[1])
    assert opp.value_max is None
    assert "value_missing" in opp.quality_flags


def test_deadline_with_offset_converts_to_utc():
    assert parse_datetime("2026-11-02T12:00:00+01:00") == (
        datetime(2026, 11, 2, 11, 0, tzinfo=UTC),
        [],
    )


def test_naive_deadline_before_uk_clock_change_is_bst():
    # UK clocks go back on Sunday 25 October 2026.
    assert parse_datetime("2026-10-24T12:00:00") == (
        datetime(2026, 10, 24, 11, 0, tzinfo=UTC),
        ["deadline_tz_assumed_uk"],
    )


def test_naive_deadline_after_uk_clock_change_is_gmt():
    assert parse_datetime("2026-10-26T12:00:00") == (
        datetime(2026, 10, 26, 12, 0, tzinfo=UTC),
        ["deadline_tz_assumed_uk"],
    )


def test_garbage_deadline_is_flagged():
    assert parse_datetime("next Friday") == (None, ["deadline_unparseable"])
    assert parse_datetime("") == (None, [])


def test_content_hash_ignores_bookkeeping_fields():
    a = normalise_release(releases()[0])
    b = normalise_release(releases()[0])
    b.release_id, b.url = "OTHER", "https://example.invalid"
    assert a.content_hash == b.content_hash
    b.deadline_raw = "2026-11-09T12:00:00Z"
    assert a.content_hash != b.content_hash


# --- hardening: malformed notice data reads as missing and is flagged, never crashes --------


def synthetic(tender, **release):
    """A minimal SYNTHETIC tender release with the given tender block."""
    base = {"ocid": "ocds-h6vhtk-SYNH01", "id": "SYN-H01-2026", "tag": ["tender"]}
    return parse_release(base | {"tender": tender} | release)


def test_bad_lot_does_not_cost_the_whole_notice():
    """Before: one null lot raised AttributeError and the whole notice was quarantined."""
    opp = normalise_release(
        synthetic(
            {
                "title": "Boiler servicing (synthetic)",
                "lots": [None, "lot 2", {"value": {"amount": 40000, "currency": "GBP"},
                                         "suitability": {"sme": True}}],
            }
        )
    )  # fmt: skip
    assert opp.title == "Boiler servicing (synthetic)"
    assert (opp.value_max, opp.currency) == (40000.0, "GBP")
    assert opp.eligibility == ["SME"]


def test_wrong_typed_sub_fields_read_as_missing():
    opp = normalise_release(
        synthetic(
            {
                "title": {"en": "not text"},
                "status": ["active"],
                "tenderPeriod": "2026-11-02",
                "items": [1, {"deliveryAddresses": "UKI", "classification": "72000000"}],
                "classification": {"id": {"x": 1}},
                "amendments": "none",
            },
            buyer="Example Council",
            parties={"roles": "buyer"},
        )
    )
    assert opp.title is None and "title_missing" in opp.quality_flags
    assert opp.status is None
    assert opp.buyer_name is None and "buyer_missing" in opp.quality_flags
    assert opp.deadline_at is None and "deadline_missing" in opp.quality_flags
    assert opp.regions == [] and opp.classifications == []


@pytest.mark.parametrize("amount", ["NaN", "Infinity", -5000, True, "1,000", [1]])
def test_unreadable_amount_is_flagged_not_used(amount):
    opp = normalise_release(synthetic({"title": "Synthetic", "value": {"amount": amount}}))
    assert opp.value_max is None and opp.value_min is None
    assert {"value_unreadable", "value_missing"} <= set(opp.quality_flags)


def test_numeric_text_amount_still_reads():
    opp = normalise_release(synthetic({"title": "Synthetic", "value": {"amount": "250000"}}))
    assert opp.value_max == 250000.0 and "value_unreadable" not in opp.quality_flags


def test_value_that_is_not_an_object_is_flagged():
    opp = normalise_release(synthetic({"title": "Synthetic", "value": 250000}))
    assert opp.value_max is None
    assert {"value_unreadable", "value_missing"} <= set(opp.quality_flags)


def test_tender_that_is_not_an_object_still_raises_for_quarantine():
    with pytest.raises(ValueError, match="tender is not an object"):
        normalise_release(synthetic(["not", "a", "tender"]))


@pytest.mark.parametrize(
    "release, reason",
    [
        ({"ocid": {"x": 1}, "id": "SYN-1"}, "id or ocid is not text"),
        ({"ocid": "ocds-h6vhtk-X", "id": ["SYN-1"]}, "id or ocid is not text"),
        ({"ocid": "ocds-h6vhtk-X", "id": True}, "id or ocid is not text"),
        ({"ocid": "ocds-h6vhtk-X", "id": "SYN-1", "tag": {"tender": 1}}, "tag is not a list"),
    ],
)
def test_release_with_unusable_identity_is_rejected_with_reason(release, reason):
    rejected = parse_release(release)
    assert isinstance(rejected, Rejected) and rejected.reason == reason


def test_non_text_tags_are_dropped():
    raw = parse_release({"ocid": "ocds-h6vhtk-X", "id": 101, "tag": ["tender", 5, None]})
    assert raw.tags == ("tender",) and raw.release_id == "101"


@pytest.mark.parametrize("package", [None, [], "page", {"releases": "many"}])
def test_page_releases_refuses_malformed_pages(package):
    with pytest.raises(FetchError, match="malformed page"):
        page_releases(package)


def test_page_releases_reads_a_page_without_releases_as_empty():
    assert page_releases({"links": {}}) == []


def test_party_roles_of_odd_types_never_crash_and_text_counts():
    """A number where roles belong used to raise TypeError and cost the notice."""
    opp = normalise_release(
        synthetic(
            {"title": "Synthetic", "value": {"amount": 1000, "currency": {"code": "GBP"}}},
            parties=[
                {"roles": 5, "name": "Odd party"},
                {"roles": "buyer", "name": "Example Council"},
            ],
        )
    )
    assert opp.buyer_name == "Example Council"
    assert opp.currency is None  # an object is not a currency code


def test_readable_net_amount_is_not_flagged_for_a_junk_gross():
    opp = normalise_release(
        synthetic({"title": "Synthetic", "value": {"amount": 1000, "amountGross": "n/a"}})
    )
    assert opp.value_max == 1000.0
    assert "value_unreadable" not in opp.quality_flags


def test_junk_net_falls_back_to_gross_and_says_so():
    opp = normalise_release(
        synthetic({"title": "Synthetic", "value": {"amount": "n/a", "amountGross": 1200}})
    )
    assert opp.value_max == 1200.0 and "value_is_gross" in opp.quality_flags


def test_malformed_corrigendum_amendments_read_as_no_change():
    """A partial update (tenderUpdate) reads amendments for a new deadline; junk there used to
    crash the whole release."""
    opp = normalise_release(
        synthetic(
            {
                "title": "Synthetic",
                "amendments": [None, "x", {"unstructuredChanges": [5, {"where": "IV.2.2"}]}],
            },
            tag=["tenderUpdate"],
        )
    )
    assert "partial_update" in opp.quality_flags and opp.deadline_at is None
