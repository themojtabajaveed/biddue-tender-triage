Real responses recorded from the Find a Tender API on 20 Oct 2026.
Contains public sector information licensed under the Open Government Licence v3.0.
Personal contact details are redacted: each contactPoint's name, email, telephone and fax
read "[redacted]", and email addresses in text read "[redacted email]". Nothing else is changed.

- `all_stages_page_1.json`: `?limit=5&updatedFrom=2026-10-19T09:00:00&updatedTo=2026-10-20T09:00:00`
- `all_stages_page_2.json`: the `links.next` cursor URL from page 1
- `stages_tender.json`: same window with `&stages=tender` (kept as evidence that the filter is not
  reliable: it omits release 098747-2026, which is tagged `tender` in page 2)

A fifth call before these returned `429 "Rate limit of 12 exceeded. Please retry after 120 seconds."`
with `Retry-After: 120`.
