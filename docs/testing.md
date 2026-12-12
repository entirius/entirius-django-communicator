---
title: Test suite map
description: Which test file covers what, the edge-case IDs per file, and the end-to-end layers outside this repo.
---

Postgres only (`tests/settings.py`): `DATABASE_URL`, else
`postgresql://postgres:postgres@localhost:5432/test_communicator`. The toolbox is mocked with
`django_utils.toolbox.testing.mock_toolbox` (respx), the daily counter runs on fakeredis, mail lands in
`django.core.mail.outbox`, celery-once uses a file backend, `imaplib` is faked. Migrations run in tests.
Inbound fixtures live in `tests/fixtures/mail/*.eml` (copies of the emporium fixtures — keep them in sync).
Test names carry the edge-case ID (`test_C14_…`); an ID absent from the suites is a gap. This suite covers
C-01…C-33, all of the communicator edge cases.

| File | Covers | IDs |
|---|---|---|
| `test_communicate.py` | suppression, template fallback, footer, render, static vs AI, toolbox failure codes and notifications | C-01…C-06, C-10…C-12, C-33 |
| `test_draft_retry.py` | beat retry of transiently failed drafts: transient vs permanent, attempts cap, unreachable toolbox no-op, claim, skips, no call inside a transaction, dev retry and outage endpoints | — |
| `test_toolbox_disabled.py` | toolbox switched off: AI `communicate()` and rewrite refused with nothing written, static and suppressed paths unchanged, 503 `AI_TOOLBOX_DISABLED` on the admin API, retry no-op, due AI follow-up waits; unconfigured paths unchanged | — |
| `test_review.py` | accept, rewrite (limit, failures count), edit, skip, template versions | C-07…C-09, C-29 |
| `test_recipient_check.py` | the recipient check (suppressed, invalid, `recipient_check` receivers, the first sentence) at approval, bulk, `blocker` and delivery; queries per approval row; `withdraw`; rejected drafts on the timeline, dated by their rejection | — |
| `test_preflight.py` | legal footer at accept (409) and at delivery (`failed/legal_footer`), template-less messages | — |
| `test_approvals.py` | approval inbox across channels: filters, counts, `blocker`, bulk approve / reject each id on its own, limit 400, log, staff only | — |
| `test_unsubscribe.py` | token, RFC 8058 headers on the wire (unfolded, other headers unchanged), links by body language, public GET / POST, idempotency, 400 on a bad token, throttle 429 and its fallback rate | — |
| `test_sending.py` | modes, live gate, send-once claim, stale `sending`, overlapping runs under the cap, SMTP 4xx/5xx and sender refusal, mail structure, send now, soft-bounce retry, dev endpoints, the single `deliver(` caller | C-13…C-16, C-18, C-19, C-31, C-32 |
| `test_reject_reasons.py` | F18: `review/reject-reasons/`, `other` needs a note (400), code and note stored on skip-company, legacy free text → `other` + note, bulk reject, `message_skipped` / `company_skipped` carry reason and note | — |
| `test_force_send.py` | a hand-written message forced out of the queue (S13): after hours, in a closed period, on a weekend, with the channel cap and a mailbox warm-up cap reached it leaves on the next run and the counters grow; it counts in the day's total for the queue and does not use up the run budget; an accepted automated draft cannot be forced; suppression, dry_run and "not waiting" still hold; next slot = now; `send-now/` with `force` (stamps, timeline entry `forced`, 409 `FORCE_NOT_ALLOWED`, 400 on an unknown field, `force: false` unchanged, `composed` / `created_by_id` in the answer); only the author or a `communicator.settings:write` holder forces; no force while a soft-bounce retry is ahead | — |
| `test_draft_quota.py` | daily quota of automated first drafts (S14), on the frozen channel clock (Monday 2026-09-14): default 125 % of the policy cap, quota 0 and `open_day` false on a weekend, a holiday and a closed period (a weekend open without `business_days_only`), what counts (version 1, not composed, no step, no referral, not suppressed, outbound, the channel-local day), floor, never below 0, percent 0, no policy, mailbox warm-up caps (default mailbox, uncapped and disabled mailboxes), `drafts/quota/` (404, 403), `draft_quota_percent` through `channel/` (kept when omitted, 400 out of 0–500); only `automated` drafts count, a draft written now counts on the frozen clock (offset), paused / needs-login mailboxes left out of the cap | — |
| `test_review_stats.py` | review activity per person and channel-local day (F13): accepted / edited / rejected / escalated by person, the day in the channel timezone, the range, withdrawn / auto-approved / hand-written left out, five queries (channel + four aggregates), errors | — |
| `test_policy.py` | windows, holidays, next slot, cap per channel day and spread quota, `CHANNEL_CONFIG_INVALID`, sandbox without mailbox, clock override only in development | C-16, C-17, C-30 |
| `test_compose.py` | hand-written message: suppressed recipient, missing footer, text limits, thread reuse (replied yes, closed no), approval by the author, sandbox delivery from the mailbox with the footer, paused mailbox, cap, footer at delivery, sequence stop `manual` and no arm / autostart, follow-up context source, reply threading headers, dev view | — |
| `test_sequences.py` | follow-ups, pool exhaustion, step compare-and-set, References, autostart (never for a template-less message, never twice in a thread, one per channel via the API), the `follow_up_requested` veto (`blocked`; only a string vetoes, a raising receiver or a database error in it only postpones its thread), one failing thread never stops the run, calendar days on an invalid channel locale, due dates in open days (Friday + 3 = Wednesday, closed periods skipped), no follow-up on a closed day and one on the first open day | C-27, C-28 |
| `test_closed_periods.py` | closed periods of a send policy: not a business day (with and without `business_days_only`), next slot and deferred mail, `add_open_days`, calendar days without a policy, `policy/closed-periods/` CRUD, order, validation, 404 without a policy or across channels, staff only | — |
| `test_escalation.py` | escalate a draft in review: stored who / whom / when / why, queue exclusion (`review/`, `review/next/`, approvals) and the `escalated` filter, the channel default target, target validation (not staff, inactive, unknown, the escalator, access roles, gate off), only `review_required`, re-target with history, the target accepts / rejects / edits, withdraw, the personal notification and a lost one, the timeline entry, `review/escalation-targets/`, the default target through `channel/`; the notification title without personal data and one per escalation; orphaned escalations (target deleted, deactivated, not staff, lost the permission) back in the default queue and in bulk, `default_id` null; bulk refuses a draft escalated to someone else (`escalated`); failed and superseded versions listed by status; timeline `direction` `""` | — |
| `test_results.py` | results per template version: sent / replied / classes / rejects with reasons / bounces / opt-outs on a crafted set, inclusive date range by send and review day, replies dated by the send, composed, inbound, superseded and withdrawn left out, three queries, any queryset (an A/B arm), `templates/<id>/results/` and `results/` (channel days in the channel time zone, channel scoping, 400 on bad dates, 403 for non-staff) | — |
| `test_preview.py` | preview on unsaved version fields: used, nothing saved (no version, no message), omitted fields kept, `json_schema: null`, static without the toolbox, validation as a save (model, subject length, blank body, unknown field), the missing placeholder named, `cost` present / null; `test-generate/` with and without `version`, 400 keys, staff only | — |
| `test_text_pool.py` | pool text PATCH / DELETE (delete vs deactivate), 404 across sequence and channel, inactive texts never picked | — |
| `test_footer.py` | HTML footer API, `{{ legal }}` rule, sanitising, language cascade, text part, sent `footer_html` snapshot, GDPR export / erase | — |
| `test_inbound.py` | poll cursor per mailbox (two mailboxes, each failure announced), quarantine, UIDVALIDITY, thread matching, autoresponders, opt-out (folded phrases, pl and en refusals), DSN, ARF complaints, `message_bounced`, idempotency — on `tests/fixtures/mail/*.eml` (copies of the emporium fixtures) | C-20…C-26 |
| `test_reply_classes.py` | reply classes over a fake toolbox (`tests/fake_toolbox.py`): request shape (reply only as data, closed schema, tags), every failure path (no / inactive profile, toolbox off, transport, 5xx, output outside the schema) back to the unclassified behaviour, threshold and return date, toolbox call outside a transaction, the opt-out / class matrix, every row of the default plan table, stored plans, `reply_received` receivers, out-of-office resume (due, superseded, suppressed, closed), profile / plan / reply APIs, dev `test/ingest-reply/` per class and outside development, the shipped default profile | — |
| `test_reply_golden.py` | the golden set (`tests/fixtures/reply_golden.json`, Polish and English per class) through the fake toolbox, end to end with the default plans; not a measure of a real model | — |
| `test_mailboxes.py` | mailbox resolution (user → default → none; brand in `test_sender_settings.py`), `Thread.mailbox` set once, CRUD API, write-only encrypted passwords, an undecryptable password never overwritten, a changed SMTP / IMAP host, port, user or security mode refused without its password (service and API), states, login test, approval filter / counts / blocker | — |
| `test_sender_settings.py` | several mailboxes per user, CC / BCC lists (live, sandbox headers), brand and signature, resolution by brand (owner, channel, fallbacks, warning), `mailbox_brand` in `communicate()` / `compose()` / dev endpoints, order body → signature → footer → link, footers per brand (lookup, `?brand=` API), `unsubscribe_label` and `{{ unsubscribe }}`, migrations 0027 / 0028 | — |
| `test_mailbox_sending.py` | a provider's daily sending limit (550 5.4.5) pauses the mailbox, reschedules to the next day and suppresses nobody; From / CC / login per mailbox, sandbox CC header, channel without mailbox, unusable or refused login holds one message and alerts once, pause holds one mailbox, per-mailbox cap, warm-up arithmetic, release on failure, soft-bounce retry | — |
| `test_health.py` | counts per mailbox, auto-pause live only and above the sample, manual pause / resume and log, `health/` with `sent_today` (deliveries of the channel day, one query) / `cap_today`, policy API, no password in responses, logs or notifications | — |
| `test_mailbox_migration.py` | `MailboxConfig` → `Mailbox` forward and backward with one old row and with none, ciphertext kept | — |
| `test_suppression_scope.py` | `COMMUNICATOR_SUPPRESSION_SCOPE`: channel scope isolates two channels, install scope blocks in both, rows keep working after a switch; sources of every writer; global-kind constraint; `communicator_suppressions --to-install` dry run and apply; list filters `scope` / `source` / `search`; global delete, token row kept; POST `scope` (default, channel, install, duplicate per scope, unknown → 400) and a global entry refusing mail in another channel; health opt-outs from global rows; the 0019 data migration; `can_mail_many` answers like `can_mail` in two queries | — |
| `test_address_status.py` | every DNS verdict, syntax, disposable (stub resolver, no network); hard bounce final; stale re-check and the beat; `can_mail` reasons and query count; live SMTP and DSN hard bounces, sandbox none; delivery and `communicate()` refusals; verification on and off; `addresses/status/`; GDPR erase and anonymisation drop the row | — |
| `test_gdpr.py` | `contact_anonymised` receiver, export / erase, global token suppression, token parity with django_leads (skipped without it) | — |
| `test_inbox_list.py`, `test_inbox_conversations.py` | the inbox lists: `threads/` (state filter, counts, activity order, row fields) and `conversations/` (one row per `subject_ref`, state from any thread, counts, order, paging), query-count bounds | — |
| `test_admin_api.py` | review / template / suppression endpoints, 401/403/404/409, `test/communicate/` | — |
| `test_v2_error_exposure.py` | admin refusals answer `client_message`, never `str(exc)`; a lower-layer exception is a 500 `INTERNAL_ERROR` with no text of it | — |
| `test_admin.py` | Django admin pages render (address status included), admin save versions, read-only messages | — |
| `test_openapi.py` | the module schema validates | — |
| `test_domains.py`, `test_smoke.py` | registrable domain rule; app installed | — |
| `test_labels.py` | `Thread.subject_label` stored, replaced, kept when blank (communicate, compose, dev views); approval row label and search; reply alert titles in words for every class, no class and the suspected opt-out; one bell entry (`REPLY_ALERTED`, nobody listening, a failing receiver); pause log `user_name` without a query per row | — |
| `test_sender_address.py` | `from_email` of our timeline entries and a row's draft: the thread's mailbox (bare address), else the channel sender; a reply keeps its sender; no query per entry | — |
| `test_screen_fields.py` | `conversations/?needs_review=true` (newest human reply flagged, older threads, auto replies after, counts, a bad value → 400); timeline `reply_id` and `composed`; `composed` on a row's draft; `subject_label` on the thread detail; one reply title helper (`— Needs review` for a flagged reply without a class) | — |
| `test_version.py` | `__version__` equals the `pyproject.toml` version | — |

## End-to-end layers (outside this repo)

| Layer | Where | IDs |
|---|---|---|
| BDD | Emporium test package `features/communicator/communicator_draft.feature` | C-01, C-02, C-06, C-07, C-08, C-09, C-29 |
| BDD | `features/communicator/communicator_send.feature` (C-17 is `@communicator-oneshot`) | C-13, C-14, C-16, C-17, C-28 |
| BDD | `features/communicator/communicator_inbound.feature` (needs the GreenMail sandbox) | C-20…C-24 |
| e2e (Playwright) | Emporium `e2e/cms/test_leads_funnel.py` — the leads funnel through the CMS | review, send, reply as one journey |

Dev-only test endpoints (`ENVIRONMENT == "development"`, else 404): `test/communicate/`, `test/clock/`,
`test/send-due/`, `test/start-sequence/`, `test/poll-now/`, `test/reset-counters/`, `test/retry-drafts/`,
`test/toolbox-outage/` — `api.md`.

In the entirius-zeno harness: `make module-test MODULE=entirius-django-communicator` runs this suite in the
service container; `make toolbox-check && make seed && make mail && make bdd TAGS=@communicator` runs the
BDD layer (`communicator_inbound.feature` needs `make mail`); `make e2e-funnel` runs the funnel journey.
`@communicator-oneshot` scenarios (C-17, the daily cap) need a fresh `make seed`.

Guides: the Entirius documentation at https://docs.entirius.com/ and Emporium `docs/e2e-leads-funnel.md`
(page objects, one-shot tags).
