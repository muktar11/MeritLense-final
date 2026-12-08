# Multi-Role Suitability Assessment: design note (M1)

Approved: Option D, 8 Dec 2026. Credits: one Screening credit per role, through the existing mechanism.
Status: backend built on branch `feat/multi-role-assessment`, not merged and not deployed. The UI (M3) comes next.

## 1. What the employer gets

- **Roles:** pick 2 to 4 active roles from any sector, in any order. Each role runs that role's own approved Screening (7 questions), so the assessment has 14, 21 or 28 questions in total.
- **Credits:** each role uses one Screening credit, so 2, 3 or 4 credits in total, deducted, tracked and audited exactly like a single Screening. If the balance is short, nothing is created, and the message says how many credits are needed and how many are available.
- **Candidate link:** the candidate gets one link and takes the roles one after another, in the order chosen.
- **Results:** shown side by side, one column per role. Each column has that role's readiness, competency results, gaps and training plan, from that role's own report. There is no best-fit ranking and no certificate.
- **States:** a role shows "Insufficient Evidence" if any of its Critical competencies has no scored answer, and "Incomplete" if its session did not finish.
- **What stays the same:** standard Screening, Full Assessment, scoring, readiness and certificates are unchanged.

## 2. How it is built

| Part | Where | Notes |
|---|---|---|
| Parent record | `api/multi_role/models.py` – `MultiRoleAssessment` | Candidate, organisation, creator, language, schedule, status (Active/Cancelled), overlap register version |
| Role entries | `MultiRoleAssessmentRole` | One per role: position, role code, its own `InterviewSession` (one-to-one), overlap outcome (codes avoided / kept) |
| Creation | `api/multi_role/services.py` – `create_assessment` | Checks: 2–4 distinct roles, each with an active Screening configuration on an active bank. Checks the credit balance, then creates one session per role through the standard `InterviewSessionService.create_session`, all inside one transaction |
| Question selection | `api/interviews/question_allocation.py` – `select_questions(avoid_codes=…)` | The overlap register steers later roles away from genuine overlaps (section 3). An empty list gives exactly the same selection as before (tested for all 21 roles) |
| Results | `role_result`, `assessment_summary` | Read each role's own evaluation, report rendition (viewer's language) and readiness record. Results held for human review show "Under review" |
| API | `/api/v1/multi-role/assessments/` | See section 5 |

Each role session is an ordinary Screening session. It has its own configuration, bank version, allocation, scoring, readiness, report, training plan and Slot reservation. Two roles never share evidence, even when they use the same competency code: each role is scored only from its own session's answers.

**Why one session per role:** the credit, expiry, cancellation, scoring, report and human-review code all work per session and are already tested and live. Reusing them unchanged is the safest way to keep existing behaviour intact. The parent record only groups the sessions and builds the combined view.

## 3. Cross-role overlap register (MR-OVERLAP-1.0)

**Rule (as approved):** two questions genuinely overlap when both put essentially the same situation to the candidate and expect essentially the same core actions, so one answer would fully serve both. Same topic with a different task, setting or expected actions is not an overlap.

**How the register was built** (`scripts/multi_role/build_overlap_register.py`, which can be re-run):

1. Every Screening-eligible GOV2.0 question was compared with every question of every other role. The comparison scores text similarity on the question (weighted ×2) plus its Must Include points.
2. Every pair scoring 0.30 or more was reviewed by hand: 468 pairs, of which 356 were accepted and 112 rejected. Pairs involving Cooking were also reviewed from 0.20, because Cooking prompts are short: 23 more were accepted, plus 1 added manually (RS-COM-004 / COK-COM-012).
3. The result is in `api/interviews/fixtures/question_bank/cross_role_overlap_v1.json`: **380 accepted pairs** across 115 role pairs, and **184 reviewed pairs recorded as "not an overlap"**, each with its score.

Typical accepted pair: BPS-SAF-009 / EMS-SAF-011 (same patient-safety situation, same actions).
Typical rejected pair: ECG-TSK-012 / WS-IR-006 (similar wording, different task and setting).

**Most overlapping role pairs:** Elderly Medical Support / Nursing Assistant (22 pairs), Commercial Cleaner / Hotel Housekeeper (21), Home Care Assistant / Nursing Assistant (17), Basic Patient Support / Home Care Assistant (17). Cooking has 39 pairs, mostly with Restaurant Staff (7) and Housekeeper (6). Those Cooking pairs only take effect once the Cooking bank is approved and active.

**Effect (soft exclusion):** before drawing a later role's questions, the system lists the questions that overlap any question already drawn for an earlier role. Within each competency, the selector then prefers other questions. It never draws fewer questions, never changes the allocation, and never drops Critical coverage. If a competency has no alternative, the question is kept and recorded on the role entry (`overlap_kept_codes`).

**Simulation on the real bank (8 Dec):**

| Run | Result |
|---|---|
| All 420 ordered role pairs × 20 draws (8,400 draws, 58,800 questions) | Without the register, 429 overlapping questions would have been asked. With it: **0**. Every draw has 7 questions |
| 3,000 random 4-role assessments | **0** overlaps kept; every role has 7 questions |

So in practice no overlap has to be kept. The fallback exists so the 7-question allocation is never at risk.

## 4. Result states (per role)

| State | When |
|---|---|
| Not started | Session not yet started and still within its window |
| In progress | Candidate is taking it |
| Processing | Finished; scoring or report not ready yet |
| Under review | Result held for human review (the same hold rules as a single assessment) |
| Insufficient Evidence | A Critical competency of the role has no scored answer (the report's own "insufficient evidence" condition, applied to the role profile's Critical competencies). Lists the competencies; no readiness shown |
| Incomplete | Session expired, failed or cancelled before finishing |
| Result | Readiness, overall %, competencies (Critical marked), gaps with training area, evidence limits |
| Cancelled | The employer cancelled the assessment before this role started |

**Overall status:** Not started, In progress, Completed, Completed with incomplete roles (those roles are named), or Cancelled.

## 5. API

All endpoints are under `/api/v1/multi-role/assessments/`. Permissions and visibility are the same as Create Assessment (company, team member with Set Evaluation, results viewer, admin).

| Method | Path | Purpose |
|---|---|---|
| GET | `available-roles/?language=EN\|AR` | Roles that can be selected, with sector and question count; 2–4 roles, 1 credit per role |
| POST | `/` | Create: `candidate_id`, `role_codes` (ordered), `language`, optional `answer_language`. Returns the summary and the candidate link. v1 is AI Assessment only: there is no scheduled start time, because a session with one counts as an employer-led Scheduled Assessment |
| GET | `/` and `{id}/` | List and side-by-side summary (`?locale=en\|ar` for the report language) |
| POST | `{id}/cancel/` | Cancels the roles not yet started (their credits are returned); started roles keep their results |
| GET | `{id}/link/` | The current candidate link (the first role still open) |
| POST | `{id}/send-link/` | Emails the candidate the link |
| GET | `candidate-progress/?session_id=&token=` | Candidate side, authorised by the session token: the role list and progress (no results), plus the next role's session to continue with |

## 6. Credits and audit

- One Slot is reserved per role session at creation (`EntitlementService.reserve_slot`), consumed when that role starts, and released if it is cancelled or expires unstarted. This is the existing ledger.
- The balance is checked before anything is created. All role sessions are created in one transaction, so if any role fails, nothing is created and nothing is charged (tested).
- Audit entries:
  - each role session logs the standard `SESSION_CREATED`;
  - the parent logs `MULTI_ROLE_ASSESSMENT_CREATED` (roles, language, register version, session IDs), `MULTI_ROLE_ASSESSMENT_CANCELLED` and `MULTI_ROLE_LINK_SENT`.

## 7. Tests (8 Dec)

`api/multi_role/tests.py` had 19 tests at M2. They run on the real GOV2.0 bank (imported and activated as on production) with the production session, credit and scoring code; only the AI answer interpretation is replaced by a controlled extractor.

- Register: only pairs of different roles, no duplicates, every code exists, and rejected pairs are not in the register.
- Selector: an empty avoid list gives an identical selection for all 21 roles. Avoidance never changes the count or the allocation, even when every question is marked as overlapping. Overlaps are avoided when alternatives exist.
- Creation: 3 roles give 3 Screening sessions with 7 questions each, per-role allocation, Critical coverage, no certificate, 3 credits reserved and an audit entry. Later roles avoid overlaps. The Arabic version uses the Arabic sets. Cooking is not offered while inactive.
- Credits: a shortfall creates nothing; a failure on a later role rolls everything back; cancelling returns the credits.
- Results: side by side shows Result, Insufficient Evidence (naming the missing Critical competency) and Incomplete, with overall "Completed with incomplete roles", and no certificate or ranking. Each role is scored only from its own answers.
- API: available roles, create (201 with link), retrieve, candidate continuation by token, wrong token refused, other accounts cannot see or cancel, credit-shortfall message.

Regression: the multi_role, sessions, interviews and payments suites plus the launch safeguards, **410 tests, all passing**.

Tests added later on 8 Dec (now 22):
- Coverage scope per role (Critical competencies only; the not-assessed list).
- The evaluations list tags each role with its Multi-Role position.
- `clear_trial_data` clears Multi-Role records before their sessions.

## 8. Full simulation (M4, 8 Dec)

`scripts/multi_role/simulate_all_combinations.py` runs every 2-, 3- and 4-role combination of the 21 roles (210 + 1,330 + 5,985 = 7,525). Each runs in English and Arabic, in the selected order and in reverse, for **30,100 assessments and 113,400 role draws**. It uses the production selector and register chain.

| Roles | Assessments | Repeated situations without register | With register | Failed checks |
|---|---|---|---|---|
| 2 | 840 | 48 | 0 | 0 |
| 3 | 5,320 | 797 | 0 | 0 |
| 4 | 23,940 | 7,415 | 0 | 0 |

Checks on every role draw:
- exactly 7 questions;
- the role's exact Screening allocation per competency;
- every Critical competency is asked;
- no question is repeated within the assessment.

Results: `docs/multi_role/M4_SIMULATION_RESULTS.json`.

## 9. Next (per plan)

- **M3 UI: built (8 Dec)**, in MeritLense-ui on branch `feat/multi-role-assessment`:
  - "Multi-Role" type in the Start-session modal (2–4 roles, order shown, credits shown);
  - candidate continuation between roles (EN/AR; other candidate languages show English for now);
  - side-by-side results page with "Critical competencies only · Not assessed" note and Print / Save as PDF;
  - list page and an evaluations-list badge.
- **M4:** simulation done (above).
- **Deployed to production 8 Dec 2026** (backend #257, UI #275), ahead of the planned 4 Jan review. The live test on mengedco1 (Housekeeper + Driver) passed: 2 credits, continuation, independent per-role results, evaluations tags and the report.
- **M5 (4 Jan):** review pack, then release after approval.
- **Cooking (separate track):**
  - the SME review workbook is ready (C1);
  - within-role exclusion groups for its near-duplicates need a small, additive selector change before the staging import (C3);
  - Cooking stays inactive until approved and tested.
