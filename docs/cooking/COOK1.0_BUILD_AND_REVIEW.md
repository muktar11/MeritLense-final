# Cooking (Household) bank COOK1.0: review, build, import, activation

Status (10 Dec 2026): **activation authorised by management without the SME and bilingual review.** The committed package is built from the proposals with `--management-authorisation 2026-12-10`, which records that authorisation as the sign-off. Activation record, production steps and the operation log: `docs/cooking/COOK1.0_OPERATION_LOG.md`. The review process below remains available for a later review.

Earlier status (8 Dec 2026): built for staging tests and inactive; a pre-review build, so the platform refused to activate it.

## Files

| File | What it is |
|---|---|
| `docs/cooking/MeritLense_Cooking_SME_Review_C2.xlsx` | **The review workbook to send.** It is C1 plus two additions: the central-outcome proposals for COK-COM-010/015, and an "Arabic labels" sheet (role name and training wording) for the bilingual reviewer. |
| `scripts/question_bank/cooking/build_sme_review_workbook.py` | Builds the review workbook from the authoring handoff. |
| `scripts/question_bank/cooking/build_cook_package.py` | Builds the package from the handoff plus the decided workbook. |
| `api/interviews/fixtures/question_bank/cooking_v1_0.json` | The package: questions, role profile, exclusion groups and sign-off. |
| `api/interviews/fixtures/question_bank/rubric_specs_cook1_0.json` | The generic 5/3/0 scoring note for COOK1.0. |
| `api/interviews/fixtures/question_bank/rubric_core_points_cook1_0.json` | Each question's Core, central and conditional points, mapped onto the five approved GOV2.0 templates (22 Oct 2026), which are reused unchanged. |
| `api/interviews/tests_cooking_bank.py` | Tests for the package, selection, import, the activation guard, and the signed path end to end. |

## Process

1. **Review.** Send the C2 workbook.
   - **SME:** decides every Questions row (APPROVE, AMEND or REJECT) and the Allocation, Exclusion groups, EN-AR point fixes and Decisions sheets.
   - **Bilingual reviewer:** checks the Arabic columns and the Arabic labels sheet.
   - **Both:** complete the Sign-off sheet with their names, the date and both Y confirmations.
2. **Amendments.** For each AMEND row, an engineer writes the amended values into `docs/cooking/sme_amendments.json`, from the SME's comment, and the SME confirms them. Nothing is read from free-text comments. The allowed fields are: `question_en`, `question_ar`, `must_include_en`, `must_include_ar`, `negative_indicators`, `competency_code`, `screening_eligible`, `central`, `conditional`, `partial`, `exception`, `binary_justification`.
   - **Example:** `{"COK-SAF-001": {"question_en": "..."}}`
3. **Build.**

   ```bash
   python -I scripts/question_bank/cooking/build_cook_package.py --handoff "<handoff .xlsx>" \
       --review "<decided C2 .xlsx>" --amendments docs/cooking/sme_amendments.json
   ```

   The build refuses:
   - any undecided item;
   - an AMEND row without amended values;
   - an incomplete Sign-off sheet;
   - an allocation that differs from the proposal;
   - a pool that cannot meet the allocation.

   A REJECTed question is dropped (`questions_per_role` records the new count). An exclusion group left with one question is dissolved. If an Arabic label is amended, update `ROLE_NAME_AR` and the Cooking entries in `api/reports/training_recommendations.py` first.
4. **Test.** Run `python manage.py test api.interviews.tests_cooking_bank`.
5. **Import on staging.** Run `python manage.py import_question_bank_draft api/interviews/fixtures/question_bank/cooking_v1_0.json`. Everything it loads is inactive, including the four new Cooking configurations (EN/AR × Full/Screening). Cooking is not offered anywhere.
6. **Activation** (production needs management approval): `python manage.py activate_question_bank_version COOK1.0`.
   - It is refused while the package has no recorded sign-off.
   - Rollback: run the same command with `--rollback`.

## What is decided where

- **Scoring:** the generic 5/3/0 note through the approved templates. A Core point is never an automatic zero; only an affirmed negative indicator scores 0 (S-06/S-07). OUT-07 applies as on every role: a Critical answer scored 0 caps the result at Partially Ready and becomes a gap.
- **Selection:**
  - Full: 21 questions, Safety 5, Task 6, Hygiene 5, Behavioral 3, Communication 2.
  - Screening: 7 questions, Safety 2, Task 2, Hygiene 2, Communication 1.
  - At most one question from each exclusion group per session (`select_questions(exclusion_groups=...)`). A group never changes the allocation or the coverage.
- **Training wording:** the Training Mapping modules from the handoff (`ROLE_TRAINING_AREAS["domestic_worker_cooking"]`). The Arabic is pending the bilingual review.
- **Arabic role name:** "الطبخ المنزلي" (`ROLE_NAME_AR`). It is pending the bilingual review.
