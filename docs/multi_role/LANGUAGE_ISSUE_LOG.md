# Multi-Role candidate languages: operation issue log

**Decision (management, 10 Dec 2026):** the technical validation of the 25 candidate languages (9 Dec 2026) is accepted. Native-speaker reviewers are not available, so Multi-Role runs live in all 25 languages. Actual usage is monitored, and any language issue found in operation is logged here and corrected. This does not hold up Multi-Role.

## What was validated before go-live (9 Dec 2026)

- The between-role candidate screen, rendered in English and all 25 languages with the role names production returns: layout, right-to-left text (Arabic, Urdu) and fonts correct.
- Role names come from the reviewed table `api/multi_role/role_names_v1.json` (MR-ROLENAMES-1.0). 39 machine-translated names were corrected; 4 names show in English until a native speaker supplies them (Akan: Livestock Support, Front Desk Agent; Luganda: Front Desk Agent, Hotel Housekeeper).
- Amharic: the doubled "የ" prefix was fixed.
- Review workbook, for when a native speaker is available: `docs/multi_role/MultiRole_RoleNames_25_Languages_Review.xlsx`.

## How issues are logged and corrected

1. **Sources:** a candidate or employer report (support email, review queue note), a Multi-Role assessment that ends without a result, or the monthly check below.
2. **Log it:** add a row below with the date, language, where it was seen, the exact text, the corrected text and who reported it.
3. **Correct it:**
   - a role name: edit `api/multi_role/role_names_v1.json` (backend PR);
   - a screen sentence: edit the `multiRole` block of `messages/<locale>/…` (UI PR).
4. **Close it:** record the PR and the deploy date in the row. Results are never re-scored for a wording fix; the fix applies to screens shown from then on.

**Monthly check (first working day of each month):** list the Multi-Role assessments of the month by candidate language (Django admin → Multi-Role assessments, filter by answer language) and look for roles that ended incomplete in a non-English, non-Arabic language. Each one is checked for a language cause and, if there is one, logged.

## Log

| # | Date found | Language | Where | Text shown | Corrected text | Reported by | PR / deployed | Status |
|---|---|---|---|---|---|---|---|---|
| — | — | — | — | No issues logged yet (live from 10 Dec 2026) | — | — | — | — |
