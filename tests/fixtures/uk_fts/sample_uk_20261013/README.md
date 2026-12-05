Real releases from the Find a Tender API, recorded on 21 Oct 2026. Contains public sector
information licensed under the Open Government Licence v3.0.
Personal contact details are redacted: each contactPoint's name, email, telephone and fax
read "[redacted]", email addresses in text read "[redacted email]" and a person named in
text reads "[redacted name]".

- Window: `ocdsReleasePackages?limit=100&updatedFrom=2026-10-13T09:00:00&updatedTo=2026-10-14T09:00:00`,
  the first three pages (3 calls, following `links.next`).
- Filtered to keep the files small: every tender-stage release (`tender`, `tenderUpdate`,
  `tenderCancellation`) plus four award notices (two direct awards, two after an open procedure).
  The 214 other award, contract and planning releases were dropped. Kept releases are otherwise
  unmodified; the package fields (`uri`, `license`, `links`) are as recorded.
- 86 releases in all; 7 appear on two pages (the API repeats them), so ingest reports them as
  unchanged the second time.

This is sample data for demos and tests. It is not any buyer's data, and any bid / no-bid labels
written against it in this repository are invented.
