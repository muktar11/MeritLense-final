# MeritLense assessment rules: implementation register

**Governing source:** MeritLense Assessment Governance and Decision Rulebook v1.0, 20 Oct 2026, issued by Ahmed Bashir. A copy is at [governance/MeritLense_Assessment_Rulebook_Implementation_v1.pdf](governance/MeritLense_Assessment_Rulebook_Implementation_v1.pdf). It replaces the 19 Oct draft "MeritLense Candidate Assessment Rules", which used numbered sections (§1–§12).

**How to use this file.**
- Code cites rules by their rulebook ID, for example `# SCR-04` or `rulebook CER-02`.
- This file records, for each rule, whether the platform follows it and where.
- When a change closes a gap, update the row here in the same commit.
- Open methodology questions are in [governance/RULEBOOK_V1_ESCALATIONS.md](governance/RULEBOOK_V1_ESCALATIONS.md), referred to below as **Esc 1–5**. Don't guess those values (REL-02).
- Management answered Esc 1–5 on 20 Oct 2026 ("following decisions"). The answers are recorded at the top of the escalations file; only the points listed there as still open remain.

**Status key:**
- **Done**: implemented and tested.
- **Done (PR)**: implemented and deployed (backend #224, #225 and later).
- **Partial**: some of the rule is in place; the row says what is missing.
- **Gap**: not built yet.
- **Blocked**: waiting on a methodology decision (Esc 1–4 or the rule named).

## Principles and precedence

| ID | Rule in brief | Status | Where |
| --- | --- | --- | --- |
| GOV-01 | AI extracts evidence, rules score, employer decides | Done | `ResponseInterpretationService` (no scoring in prompt), `Week6ScoringService` |
| GOV-02 | AI-led and employer-led paths stay distinct | Done | AI no longer writes scheduled outcomes (`_apply_evaluation_rollups`). No report is produced for a scheduled assessment until it is rated (`generate_for_evaluation`, `generate_completed_session_outputs`) |
| GOV-03 | Same decision logic for B2B and B2C | Done | Scoring has no account-type branch; readiness display differs only by package entitlement |
| GOV-04 | Completion, evidence, readiness, review, certificate stored separately | Partial | Separate fields exist; evidence validity is per response only |
| GOV-05 | Approved versioned spec governs; record contradictions | Done | Version pinning on session and evaluation; contradictions in the escalations file |
| GOV-06 | Every selectable question has executable bands | Partial | All 2,100 GOV2.0-RC1 questions execute their own note via `rubric_specs.py` and `rubric_specs_gov2_0.json`. HK-PRO-001 and HK-BEH-002 gaps closed by decisions D and E. Five rule templates approved 22 Oct 2026: all 2,026 generic questions have an active rule whose generated acceptance cases pass (16,758 cases, `scripts/validate_rule_decisions_2026_10_22.py`). Selection draws only complete rules; otherwise the session is not started and a "rubric availability exception" is shown. Only ECG-TSK-001 is not selectable (Esc 6) |
| GOV-07 | A new role's question bank goes live only after a recorded SME and bilingual sign-off (or a recorded management authorisation); at most one near-duplicate question per session | Done | 10 Dec 2026: management authorised Cooking's activation without the review; the package records it (`--management-authorisation`, sign-off type MANAGEMENT_AUTHORISATION) and activation also switches on the role's package coverage (`coverage_like`), rollback switches it off; `docs/cooking/COOK1.0_OPERATION_LOG.md`. Earlier: Cooking (Household) COOK1.0, 8 Dec 2026: built from the SME review workbook by `scripts/question_bank/cooking/build_cook_package.py` (refuses undecided items); `import_question_bank_draft` loads it and its four configurations inactive; `activate_question_bank_version` refuses a profile with `requires_sign_off` and no `sign_off`. Exclusion groups in the role profile: `select_questions(exclusion_groups=...)` never changes allocation or coverage. All 100 questions have a complete template rule (`rubric_core_points_cook1_0.json`). Tests: `api/interviews/tests_cooking_bank.py`. Process: `docs/cooking/COOK1.0_BUILD_AND_REVIEW.md` |

## Assessment paths and languages

| ID | Rule in brief | Status | Where |
| --- | --- | --- | --- |
| AI-01 | 21/7 questions by role allocation, no cross-role fallback | Done | `QuestionGenerationService`, `question_allocation.py` |
| AI-02 | Approved question in selected language; AI marks covered, missing and uncertain evidence, never scores | Partial | "Contradicted" is not a separate evidence class |
| AI-03 | Never claim practical observation | Done (PR) | Report reliability factors and methodology |
| SCH-01 | Employer conducts and rates; own equivalent questions allowed; coverage of role criteria required | Partial | The interview guide (`live-calls/.../guide`) shows the session's questions by competency as suggestions; the evaluator may ask their own. No approved per-role criteria list exists, so coverage is shown per competency |
| SCH-02 | Show criteria not yet assessed; link each rating to evidence | Partial | Each live-call turn is saved (`LiveCallSegment`) with the competency open in the guide; a candidate turn takes the competency of the question it answers. The guide shows "Evidence recorded / Not yet assessed" per competency, and the scorecard links turns to each rating (`competency_evidence`, checked against the assessment's own call) |
| SCH-03 | Structured scorecard; no second reviewer; rating attributed to employer | Partial | No second reviewer. An Admin correction overwrites `rated_by` (see AUD-01) |
| LAN-01 | Keep bidirectional voice and text translation | Done | `api/live_calls` |
| LAN-02 | Link original, translation, speaker, language and sequence; claim stored media only if kept | Done | Every live-call turn (both speakers, spoken or typed) is stored with original, translation, languages, speaker and time. Translated audio is not kept, so saved turns are text only. Assessment results return them as `conversation` |
| LAN-03 | EN/AR canonical; same question and rubric identity across languages | Done | Indicator-ID mode, V2 registry |
| LAN-04 | AI never fabricates, coaches or overwrites ratings | Done (PR) | Overwrite closed in `_apply_evaluation_rollups` |

## AI question scoring and calculation

| ID | Rule in brief | Status | Where |
| --- | --- | --- | --- |
| SCR-01 | 5 only when full-credit conditions are met | Done | `_score_response` |
| SCR-02 | 3 where the question's partial rule allows | Done | Decisions of 22 Oct: generic-note questions score 3 when the central practical competence is shown safely with compensable gaps (template rule). The 24 all-central questions: 21 keep a 3 band through a partial mapping, 3 are BINARY with a recorded justification. Conditional Core points count only when their condition is established (interpreter `condition_established`, quoted). Legacy bands per `rubric_specs_gov2_0.json` unchanged. Pre-pooled versions (GOV1.2) keep their released scoring |
| SCR-03 | Confirmed skip = 0 and kept in the denominator | Gap | No explicit skip action exists. Unanswered questions are non-completion (CAL-03) |
| SCR-04 | Evidence loss is not a zero | Partial | Unreliable evidence is left unscored (incomplete). Retry and recapture are not built. A clear non-answer is not evidence loss (decision A6, 9 Dec 2026: off-topic / "I don't know" = 0, no hold): when the interpreter finds no expected point and records no uncertainty note, transcript issue, failed translation, review item, negative evidence or safety/compliance concern, a low confidence alone no longer leaves the answer unscored or held (`EvaluationInputBuilderService._is_clear_non_answer`, metadata `non_answer`; found in the live run of 10 Dec 2026, where "I am not sure." got confidence 0.000 and the Driver role read Incomplete). New results only |
| SCR-05 | 70 legacy notes executed as written (0/5, 0/2/3, completion %) | Done | 66 × 0/5 need only the elements their note names; HK-PRO-001 "calm only" = 2; completion % over the note's steps |
| SCR-06 | Missing point, failed mandatory, zero and critical failure are distinct | Done | Decision 2 (20 Oct): no point is mandatory without an approved specification; none of the 89 D-02 drafts is applied. A missing point lowers the band, an affirmed negative indicator is 0 + critical failure. Core alone never zeroes an answer. Under an approved question rule, a missing approved prerequisite is a separate band (`PREREQUISITE_MISSING`, 0, not a critical failure) |
| SCR-07 | Negative evidence read in context; each negative needs severity | Partial | Context handling done. Affirmed own-conduct negatives are scored by the rules, not sent to review. Severities beyond the note's own bands (HK-BEH-001/002) blocked on D-04 |
| SCR-08 | Resolve "two or more omissions" per question | Done | Templates approved 22 Oct 2026: two or more missing Core outcomes score 3 when the central competence is shown, 0 when it is not; no answer is held for this. Results held under the earlier configuration are re-scored only by a named `recalculate_pending_rubric_results` run (snapshot kept, normal certificate eligibility applied, `--test-data` for test documents). 80 of the 147 additional Core proposals adopted, each with its rationale (`core_additions`) |
| CAL-01 | Overall % = earned / assigned maximum | Done | `_build_session_summary` (RESPONSE_SUM). Check that layer weighting never overrides RESPONSE_SUM |
| CAL-02 | Keep approved aggregation and weights | Done (PR) | FIX-02 weights repaired; equal-competency weighting not used |
| CAL-03 | Every assigned question reconciled to a response state | Done (PR) | `run_for_evaluation`: unanswered questions make the summary incomplete; counts in summary metadata |
| CAL-04 | No final % while evidence is unresolved | Partial | Readiness becomes Incomplete. The percentage is still shown without a "provisional" label |

## Employer scorecard and readiness

| ID | Rule in brief | Status | Where |
| --- | --- | --- | --- |
| SCH-04 | One level per criterion, evidence note, Not Assessed option | Partial | Evidence note per competency (`competency_notes`, required by the scorecard, shown in the report's evidence summary). Levels and Not Assessed wait for SCH-05; the approved 0–100 entry per competency is kept |
| SCH-05 | Level → fixed score mapping | Blocked (SCH-05) | Current 0–100 entry kept until mapping supplied |
| SCH-06 | Behavioral Indicators stays a scoring competency | Blocked (SCH-06) | `behavior_integrity` is excluded from the average today |
| SCH-07 | Draft editing, lock on submit, no AI overwrite | Partial | Lock and audit done. AI overwrite closed (PR). Draft: `evaluator-rating/draft` (`EvaluatorRatingDraft`, no scoring effect, removed on submit, refused after). Rule version not stored on the rating |
| OUT-01 | 60+ Ready, 40–<60 Partially Ready, <40 Not Ready, before rounding, subject to gates | Done | `calculate_evaluator_outcome` (scheduled). AI path is decided by gates |
| OUT-02 | AI path keeps role-profile Critical/Non-Critical checks; verify the versioned threshold configuration | Done | Decision 5 (20 Oct): `_aggregate_competencies` uses 60% per competency, or the role profile's `competency_thresholds` exception, on pooled versions. No approved exception exists today |
| OUT-03 | Confirmed critical failure prevents Ready | Done | `_apply_evaluation_rollups` |
| OUT-04 | High average can't bypass a safety gate on employer path | Done | Decision B (20 Oct): evaluator's confirmed `critical_safety_failure` with required evidence note gives Not Ready and blocks the certificate (`calculate_evaluator_outcome`, `certificate_eligibility`, evaluator report) |
| OUT-05 | Incomplete and Insufficient Evidence shown as their cause, not poor performance | Done | Readiness INCOMPLETE → "Insufficient Evidence" |
| OUT-06 | Ready / Partially Ready / Not Ready = جاهز / جاهز جزئيًا / غير جاهز | Done (PR) | `_resolve_readiness_indicator`, `READINESS_GAUGE`, comparison labels, templates. Frontend label map needs the matching UI PR |
| OUT-07 | A zero-scored answer in a Critical competency (no critical failure) caps the result at Partially Ready and is listed as a High-priority gap with its training, even when the competency meets its pass mark. Unsafe answers stay Not Ready (OUT-03). New rule, manager decision 8 Dec 2026, from the live Multi-Role test | Done | `zero_scored_critical_answers` → summary `metadata.zero_scored_critical_answers`; `evaluate_role_competency_readiness` (GOV2.0+ pooled banks and migrated roles; legacy sessions have no Critical marking); `_build_improvement_plan` gap card (`zero_scored_critical`), `_readiness_gaps` on certificates. Applies to results scored from this release; existing readiness records are not changed. Same decision: every gap in a Critical competency of the role (below its pass mark, a critical failure or a zero-scored answer) is High priority; other gaps keep their risk level (`_build_improvement_plan`) |

## Outputs, certificates and corrections

| ID | Rule in brief | Status | Where |
| --- | --- | --- | --- |
| DOC-01 | Valid results and reports delivered automatically; certificate problems never block them | Partial | Outputs are independent. A report needs signed consent: a manager-started session without consent still gets no report, now logged as an error |
| DOC-02 | Names: Interview Transcript, Assessment Analysis Report, Readiness Certificate | Gap | |
| DOC-03 | Report states path, versions, coverage, reasons; risks under the right competency | Partial | Risk mapping done on both paths. Evaluator report: a risk block and improvement item for each rating, plus the Behavioral row |
| DOC-04 | Competency with a critical failure never "Passed" or "no risk" | Done (PR) | Competency table status, explanation, risk evidence |
| DOC-05 | Report only what was measured; label employer-led results | Done | Audio, observation, simulation and other-role claims removed. "Cognitive" band remains in the API payload only (not displayed) |
| DOC-06 | One consistent picture per competency in every report (management review, 10 Dec 2026): a confirmed gap (below the pass mark, a critical failure or an OUT-07 zero-scored Critical answer) always has its gap card, priority and approved training, whatever the readiness; a Critical-competency gap reads High risk with its reason; the breakdown says Gap Confirmed, never Passed; it is never a strength; Not Assessed / Not Applicable competencies get no card; identity verification is reported apart from readiness. A Ready result scored before OUT-07 keeps its outcome with a note. Presentation only: no score, readiness or stored result changes | Done | `_build_improvement_plan` (no Ready guard), `_zero_scored_critical`, `_align_indicators_with_gaps`, `_earlier_rule_note`, `_build_identity_verification_summary` (`status_display`, `readiness_note`) in `api/reports/services.py`; Multi-Role `role_result` (`assessed`, `*_labels`, `identity_verified`, `PROCEED_WITH_TRAINING`). Tests: `api.multi_role.tests.ResultTests`, `api.reports.tests.ImprovementPlanTrainingRecommendationTests` |
| DOC-07 | Gap-to-training alignment (management review, 12 Dec 2026, all roles): every confirmed gap's training is built from the exact question(s) that fell short - that question's task and its approved procedure (bank Must Include) in the report language, each point marked Not demonstrated from the scoring record (Arabic marks a point only when the EN and AR point lists line up one to one; otherwise none is guessed) - with the question number, score, risk level and priority. The role's competency-wide module is shown only as an optional broader module. Top Risks name the task behind each gap; Top Strengths state they cover only the competency named. Duration is shown to the second with time per answer; a content note on an answer (not an interpretation or audio-transcription concern) no longer lowers Evaluation Reliability, and the reason names the question. Presentation only: no score, readiness or stored result changes | Done (AI path) | `build_targeted_training`, `targeted_rationale` in `api/reports/training_recommendations.py`; `_targeted_training`, `_bank_question`, `_gap_specific_risks`, `_duration_display`, `_derive_evaluation_reliability` in `api/reports/services.py`; plan card templates; Multi-Role `targeted_training`. Review: `scripts/review/gap_training_full_system_review.py` (22 roles, 2,200 questions, EN+AR: 4,400 checks). Employer-led (scheduled) path: ratings are per competency, not per question, so its cards keep the role's module plus the evaluator's note. Tests: `api.reports.tests.GapSpecificTrainingTests`, `DurationAndReliabilityDisplayTests` |
| DOC-08 | One consistent report (manager's review of the sample reports, 15 Dec 2026, all roles and report types): Top Risks list every confirmed gap (no cap of three), High priority first; the readiness message names the gap competencies instead of a generic safety line; an AI note on an answer is worded as information only, never "needs human review", and the Human Review row is "required" exactly when the Candidate Comparison says so (held, engine status, or a technical trigger: failed translation, no usable answer); each risk score is 100 − the competency result (Behavioral at 0% is 100) and its level follows the score bands, raised only by a critical failure, a safety concern or a gap with its stated reason. Presentation only: no score or readiness changes | Done (PR) | `_gap_specific_risks`, `_derive_top_strengths_and_risks`, `_evaluator_top_strengths_and_risks`, `_build_employer_readiness_message` (`gap_names`), `_ai_note_message`, `_actual_human_review_required`, `_integrity_risk_block` in `api/reports/services.py`; `AI_NOTE_EXPLANATION` in `api/evaluations/scoring_services.py`; Q&A templates. Tests: `api.reports.tests_sample_review`. Cross-role review: `api/evaluations/review_report_consistency.py` |
| CER-01 | Document the approved certificate configuration per path | Blocked (Esc 4) | |
| CER-02 | ≥60 alone is not enough; Not Ready gets no readiness certificate | Done (PR) | Scheduled path now refuses Not Ready |
| CER-03 | Keep the approved Partially Ready treatment | Done | Partially Ready is eligible on both paths. The certificate states the level and the training or supervision gaps (scheduled: ratings below 60; AI: below-threshold competencies), `_readiness_gaps` in `certificate_services.py`. Report (15 Dec 2026, #283 and the sample review): the Executive Summary's Certificate Eligibility line gives the gate's decision and reason; a Partially Ready certificate is stated as such with the gaps it lists, including OUT-07 zero-scored Critical answers (`_certificate_eligibility_block`). A Not Ready result gives Not Ready as its reason, never a pending review |
| AUD-01 | Corrections record original, replacement, reason, actor, time | Partial | Evaluator corrections recorded, but `rated_by` is overwritten |
| AUD-02 | Recalculate after correction; no manual readiness selection | Partial | Rule-approval re-scoring (`recalculate_pending_rubric_results`) runs only on named evaluations under a run label, preserves the original records and rule versions in `ScoreRecalculationSnapshot`, then applies normal certificate eligibility; `--test-data` marks certificates as test documents. `HumanReviewService.approve` still accepts a chosen readiness |
| AUD-03 | New output version; previous marked superseded | Done | Reports versioned, earlier ones marked STALE |

## Recovery, exceptions and points

| ID | Rule in brief | Status | Where |
| --- | --- | --- | --- |
| EXC-01 | Routine cases automated; quality monitoring never delays valid outcomes | Partial | An unsure AI reading on an answer no longer makes the summary incomplete (#283, 15 Dec 2026): the answer is scored on what it clearly shows and the note is information only; only a failed translation leaves an answer unscored. Duration no longer blocks a certificate (management decision 23 Oct 2026): the 35%-of-scheduled-time minimum was removed from the "Good" quality band; duration only separates Excellent from Good and is reported as `duration_ratio_percent`. Time limits unchanged |
| EXC-02 | Low confidence is a signal; translation failure doesn't void reliable original | Partial | #283 (15 Dec 2026): low confidence and unconfirmed indicator observations are scored and shown as information-only AI notes (`score_evidence_reliable` = translation not FAILED, `api/translation/services.py`); a possible safety concern in an answer caps readiness at Partially Ready (`safety_concern_answers`, `evaluate_role_competency_readiness`). From the sample review: an unsure reading no longer holds the certificate; a safety concern still does (A4). Translation failure still leaves the answer unscored |
| EXC-03 | Classified, bounded, idempotent retries | Partial | Queue retries exist; `run_async_job` can return FAILED and drop the message |
| EXC-04 | Failed jobs stay retryable or become visible incidents | Done | Output failures logged and opened as incidents; poison-queued jobs open an incident (`run_ai_queue_worker`) |
| EXC-05 | No unsupported Ready; uncertain questions never inflate % | Partial | See CAL-04 |
| EXC-06 | Incident with owner, deadline, next action; admin notified in-system and by email | Partial | `api/monitoring`: `ServiceIncident`, one email per incident to Admin/Super Admin, admin API `/api/v1/monitoring/incidents`, Django admin. No admin UI page yet; the customer is not yet shown the next action |
| EXC-07 | Admin repairs delivery; engine decides readiness | Gap | See AUD-02 |
| CRD-01–03 | Exact once-only points restoration for verified platform failure | Gap | Reservation release exists; confirmed points are never restored |

## Engineering closure

| ID | Item | Status |
| --- | --- | --- |
| FIX-01 | HK-SAF-001 partial case, HK-PRO-001 legacy 2 | Done. Both execute their notes (`tests_rubric_specs`) |
| FIX-02 | Negative and zero indicator weights | Done (PR). Cause was whole-number rounding in `_weighted_indicators`; importer fixed, scorer ignores invalid maps |
| FIX-03 | Same importer patterns across the bank | Partial. The weight guard covers every rule; generic-answer review not done |
| FIX-04 | Reconcile selected IDs with role/tier coverage | Gap |
| QA-01 | Real-provider journeys plus fixtures | Partial. Controlled tests added; real-provider EN/AR run pending |
| REL-01/02 | Controlled release; don't guess undefined values | In progress. This PR plus the escalations file |
