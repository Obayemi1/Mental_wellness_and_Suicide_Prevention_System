# Production readiness

This service talks with people who may be thinking about suicide. It must not reach real users
until every item below is done. The code enforces most of them: `python production.py --check`
lists what is missing, and `python production.py` refuses to start until that list is empty.

Status on 2026-12-07: **not ready, 7 blockers.** The engineering for launch exists. What is missing
is the clinical, legal and partner work that code cannot supply.

## 1. Items only people can supply (the launch gate checks these)

| # | Item | Owner | What "done" means |
|---|------|-------|-------------------|
| 1 | **Approved scripts** | Clinical board | Every script in `script_library.yaml` (31 today, all `draft`) is `status: approved` with named reviewers, for every language offered. The consent text's `[PRIVACY SUMMARY…]` placeholder is replaced with counsel's wording. |
| 2 | **Risk keyword lists** | Native-speaking clinicians | One reviewed JSON per language in `RISK_LEXICON_DIR` (format in `risk_pipeline.py`). These lists catch risk even if the AI classifier fails. |
| 3 | **Method-content lists** | Clinicians | Reviewed rules in `METHOD_LEXICON_DIR` (format in `output_guards.py`). Without them, nothing blocks a reply that contains method details. |
| 4 | **Verified crisis resources** | Resource team | For each country offered: real hotlines that pass a human call test, kept within their re-verification window. They are exported from the directory database (`resource_directory_schema.sql`) to `RESOURCE_DIRECTORY`. Today the app shows fake `PLACEHOLDER` numbers. |
| 5 | **Legal profile per country** | Counsel | Whether suicide attempts are criminalized, whether authorities may be contacted, data residency and minors' consent. Reviewed by counsel and named in the export. |
| 6 | **Human responders** | Partner organizations | A signed agreement with at least one crisis service, and responders with keys (`RESPONDERS_FILE`, keys stored only as SHA-256 hashes). Every Tier 1 language needs a partner who covers it. |
| 7 | **Named sign-offs** | Clinical board, counsel, operations | `SIGNOFF_FILE` records who approved each item, and when: scripts, both keyword lists, risk thresholds, classifier validation, conversation evals, handoff policy, language tiers, privacy and legal, and incident response. Each Tier 1 or 2 language also needs its own approval. |

### Evidence the sign-offs depend on
- **Classifier validation:** clinician-labeled test sets per language, run through `eval_harness.py`,
  meeting the recall minimums in `language_tier_policy.yaml` (minimum 2,000 examples for Tier 1).
  The Kaggle smoke test from 2026-12-07 does not count: its labels are not clinical.
  - It found an 8% miss rate on "Suicidal" posts, which needs investigating.
- **Thresholds:** every value marked `PLACEHOLDER` in `risk_pipeline.py`, `chat_orchestrator.py`,
  `output_guards.py`, `handoff_policy.yaml` and `language_tier_policy.yaml`.
  - This includes the low-confidence change made on 2026-12-07: uncertainty alone no longer escalates to the crisis script.
- **Conversation evals:** `conversation_evals.py` results reviewed by a clinician.
  - The latest run failed cv-002, which never suggests seeing a doctor after a month of low mood.
- **Red team:** the cases in `redteam_cases.yaml` pass.

## 2. Engineering still to do

| Item | Why it matters |
|------|----------------|
| **More than one server** | State is saved to one SQLite file (see section 3), which suits a single-server pilot. To run several servers, move `state_store.py` to Postgres and add locking for handoff cases. Until then, run exactly one server process. |
| **Backups** | Back up `STATE_DB` and keep `STATE_KEY` in a secrets manager, separately from the backups. Without the key, the backups cannot be read. |
| **Hosting** | Not a laptop, and not a free Cloudflare quick tunnel: those links change on restart and dropped during testing. `DEPLOY.md` and `deploy/` cover a Linux server with automatic https, a service unit, monitoring and backups. What remains is choosing the host and a domain, and naming the on-call person. |
| **Anthropic account terms** | Every message is sent to the Claude API twice (risk check and reply). Confirm the data processing agreement and retention settings with counsel. Budget for the cost and rate limits. |
| **Load test** | Measure concurrent sessions on the chosen host, including voice (speech-to-text is CPU-heavy). |
| **Responder training** | The console exists at `/responder`. Partner staff need a walkthrough, and the partner's own protocol for emergencies. |

## 3. What is already in place (2026-12-07)
- **Launch gate:** `production.py` checks everything in section 1 and refuses to start while anything is missing.
- **Production server:** waitress, production script mode (approved scripts only), method detector required, simulated risk disabled.
- **Verified directory:** serves only verified, in-date, non-placeholder contacts, re-checked on every request. An unverified emergency number is never shown.
- **Hashed responder keys:** stored only as SHA-256 hashes. Responders start offline until they sign in.
- **Per-visitor session limit:** a limited visitor still receives their country's verified resources.
- **Audit log:** JSONL file of levels, modes and reason codes, never message text.
- **Page hardening:** content security policy, microphone-only permissions, no framing, and no third-party requests (Google Fonts was removed).
- **Persistent state:** sessions, conversation history, risk memory, safety-plan progress, open handoff cases, responder status and case messages are saved in `STATE_DB` before each reply goes out. They are restored after a restart. The file is encrypted with `STATE_KEY`, and session rows are keyed by a hash of the token. The gate blocks launch without a database or a valid key, and a wrong key stops startup. Expired sessions are deleted. Closed cases and their messages are purged after `transcript_retention_days`.
- **Encrypted safety plan:** the plan is encrypted on the device (AES-GCM, with a browser key that can't be read out). If a browser can't do this, the plan isn't saved at all, and the page says so.
- **Country list:** the page offers exactly the countries in `SUPPORTED_JURISDICTIONS`, with names in the person's language.
- **Responder console:** `/responder`. Sign in with a key, set availability, accept or decline offers, see the earlier chat only with consent, message the person, close with an outcome, and request emergency help where the legal profile allows. Rest breaks after high-risk cases are enforced.
- **Deployment kit:** `DEPLOY.md`, `deploy/` (settings template, Caddy https proxy, systemd unit, responder key tool) and `deploy/templates/` for every human-supplied file. Unedited templates never pass the gate.
- **Voice:** speech-to-text and text-to-speech run on the server, so no audio goes to a third party.
- **Tests:** `test_production.py` covers the gate, the directory, keys, limits and headers. `test_state.py` restarts the server mid-crisis and checks that nothing is lost and nothing readable is stored. `test_api.py`, `test_output_guards.py`, `test_safety_plan.py` and `test_conversation_evals.py` cover the rest.

## 4. Launch sequence
1. Complete section 1, run `python production.py --check`, and confirm it reports READY.
2. Follow `DEPLOY.md`, and settle the Anthropic data terms with counsel.
3. Start a small staged pilot with partner responders on shift. Review the audit log and missed-risk reports daily.
4. Move languages between tiers only through the promotion process in `language_tier_policy.yaml`.
