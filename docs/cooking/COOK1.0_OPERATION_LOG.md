# Cooking (Household) COOK1.0: activation record and operation log

**Decision (management, 10 Dec 2026):** "Cooking: Proceed with activation and make it available for use. No further approval is required."

The SME and bilingual review of the C2 workbook is therefore not carried out before go-live. The package is built from the C1 proposals that the review workbook presented, and the authorisation is recorded as its sign-off:

```bash
python -I scripts/question_bank/cooking/build_cook_package.py \
    --handoff "<MeritLense_Cooking_Skill_Question_Bank_Technical_Handoff_v1.0.xlsx>" \
    --review docs/cooking/MeritLense_Cooking_SME_Review_C2.xlsx --management-authorisation 2026-12-10
```

The question content is identical to the 8 Dec pre-review build (checked field by field); only the status, the per-question `review_status` (`MGMT_AUTHORISED`) and the sign-off record differ.

## What goes live

- 100 questions (EN/AR), all with a complete rule on the approved GOV2.0 templates; scoring exactly as on the live roles (5/3/0 note, OUT-07, Critical gaps High).
- Full: 21 questions (Safety 5, Task 6, Hygiene 5, Behavioral 3, Communication 2). Screening: 7 (Safety 2, Task 2, Hygiene 2, Communication 1). 9 exclusion groups.
- Role name "Cooking (Household)" / «الطبخ المنزلي», code `domestic_worker_cooking`.
- Package coverage: the same as Domestic Worker (Housekeeper), switched on by `activate_question_bank_version` and off again by `--rollback`.
- Available for Full, Screening and Multi-Role assessments.

## Production steps

1. Back up the database on the VM.
2. `python manage.py import_question_bank_draft api/interviews/fixtures/question_bank/cooking_v1_0.json` (loads inactive).
3. `python manage.py activate_question_bank_version COOK1.0 --dry-run`, then without `--dry-run`.
4. Check: Cooking appears in Multi-Role available roles (EN and AR) and in the role picker; a test session generates 7 / 21 questions on COOK1.0.
5. **Rollback** if needed: `python manage.py activate_question_bank_version COOK1.0 --rollback`. Sessions already created keep their own questions and scoring.

## Known open content points (from the C1 review, not decided by an SME)

These are logged so they are checked first if issues arise in operation:

- 26 questions carry review flags (e.g. draft Core points flagged CENTRAL_CHECK, the COM-010/015 central-point proposals).
- Arabic wording and the Arabic training text have had no bilingual review.

## Operation log

Issues found in use: date, question code or label, language, what was wrong, the correction, PR and deploy date. A content correction is a new package version or an amendment rebuilt through the build script; results already scored are not re-scored.

| # | Date found | Question / label | Language | Issue | Correction | PR / deployed | Status |
|---|---|---|---|---|---|---|---|
| — | — | — | — | No issues logged yet | — | — | — |
