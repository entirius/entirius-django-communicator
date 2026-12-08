# AGENTS.md

entirius-django-communicator (Django app `django_communicator`) — channel-agnostic communication module of
Entirius: templates with versions, AI drafts and review, policy-bound sending (dry_run / sandbox / live),
follow-up sequences and inbound IMAP replies. Table prefix `django_communicator_`.

## Commands

| Command | Meaning |
|---|---|
| `make install` | `uv sync --all-extras` |
| `make test` | pytest — PostgreSQL only: `DATABASE_URL`, else the default in `tests/settings.py` (`docs/testing.md`) |
| `make check` / `fix` | ruff lint + format (+ canonical `.gitleaks.toml` guard) |

## Conventions

- English only; MPL-2.0 header on every `.py` (`insert-license`).
- Layered: API → services → models. No logic in models beyond `clean()` validation; views parse, call a
  service, serialise.
- Never rename the package, the app label or the table prefix; never edit a released migration.
- Access: areas live on the AppConfig (`access_areas`, `access_route_rules`), every admin view carries
  `access_area`; a new admin route without one fails `tests/test_access_ownership.py`.
- Git flow: `develop` + `master`, PRs, semver tag on `master`. Do not commit by default — the operator decides.
- **NEVER add `Co-Authored-By: Claude …` or any Claude/Anthropic attribution** to commits or PR descriptions —
  no co-author trailer, no "Generated with Claude Code" line.

## Architecture

Read first: `docs/install.md` (host) · `docs/api.md` (caller) · `docs/concept.md` (why) ·
`docs/operations.md` (day 2, go/no-go for live) · `docs/gotchas.md` (before editing).

```
src/django_communicator/
├── apps.py  enums.py (statuses + MESSAGE_STATUS_TRANSITIONS)  settings.py  urls.py  gdpr.py  admin.py
├── models/     channel  message_template  message_template_version  thread  message  suppression
│               send_policy  send_window  sequence  sequence_step  text_pool  thread_pool_usage
│               thread_sequence_state  mailbox  health (HealthPolicy, MailboxPauseLog)  mail_footer  reply
│               inbound_quarantine  bulk_approval_log  address_status  reply_class_profile  reply_class_plan
│               closed_period  escalation
├── schemas/    requests.py  responses.py (Pydantic)
├── api/admin/  urls.py  views/ (review, template, suppression, sending, sequence, thread, reply, mailbox, health,
│               footer, draft_quota, approval — mounted before the channel include in the root urls.py, test)
├── api/public/ views (one-click unsubscribe page)  throttling
├── templates/  django_communicator/unsubscribe.html
├── services/   communicate_service (communicate)  drafting_service  render_service  template_service
│               message_service (the only status writer)  review_service  preview_service
│               send_service (send_due run)  delivery_service (deliver)  policy_service  counter_service
│               clock_service  channel_service (live_allowed)  mail_builder  footer_service  alert_service
│               sequence_service  sending_config_service  compose_service (hand-written message)
│               poll_service  inbound_service (ingest)  mail_parser  dsn_service  optout_service  inbox_service
│               anonymisation_service  draft_retry_service (transient failure retry)
│               preflight_service (legal footer, mailbox, recipient at accept and delivery)
│               approval_service (cross-channel inbox)
│               unsubscribe_service (signed token, headers, public action)
│               mailbox_service (mailboxes, resolution, state, logins, cap)  health_service (rates, pause)
│               suppression_service (scope, can_mail, explain)  address_service (status, DNS verification)
│               reply_class_service (class of a reply, profile)  reply_plan_service (plan per class)
│               resume_service (out-of-office resume)
│               escalation_service (escalate a draft in review, targets, queue filter, journal)
│               results_service (results per template version: summarize, total — public for other modules)
│               draft_quota_service (daily quota of automated first drafts — public for other modules)
│               review_stats_service (review activity per person and day — public for other modules)
│               exceptions (ClientError: base of refusals shown to API clients)
├── signals/    __init__.py (message_approved, company_skipped, message_sent, sequence_finished,
│               reply_received, optout_confirmed, message_bounced, draft_retry_requested, recipient_check,
│               message_skipped, follow_up_requested)
│               leads_receivers.py (contact_anonymised)
├── tasks/      send_due  schedule_follow_ups  poll_inbox  record_objection  retry_failed_drafts  reverify_addresses
│               resume_paused_sequences
├── fixtures/   reply_class_profile.json (default reply class prompt — documentation, never loaded by code)
├── management/ commands/communicator_suppressions (--to-install)
└── utils/      domains  emails  encryption  encrypted_field (copies — never cross-imported)
```

Flow: caller `communicate()` → `Message` (`review_required` | `approved` | `failed` | `suppressed`) → review
(accept / rewrite / edit / skip) → beat `send_due` → `delivery_service.deliver` (mode, policy, cap, send-once)
→ SMTP of the thread's mailbox (or the channel entry of django_email) → IMAP `poll_inbox` per mailbox
→ `inbound_service.ingest` → class (toolbox, optional) → `Reply` + plan of the class + signals + alerts.

| Topic | Where |
|---|---|
| A setting's name, default, meaning | `settings.py`; the table in `docs/install.md` |
| Allowed status changes | `enums.MESSAGE_STATUS_TRANSITIONS`; diagram in `docs/concept.md` |
| The `communicate()` contract | `services/communicate_service.py`; `docs/concept.md` § communicate() |
| The live double gate | `channel_service.live_allowed`; `docs/concept.md` § Sending |
| Cap, spread quota, next slot, open days (closed periods), forced send | `policy_service.py`, `counter_service.py`, `send_service.force_send`; per mailbox `mailbox_service.effective_cap` |
| Daily draft quota, review activity per person and day | `draft_quota_service.py`, `review_stats_service.py`; `docs/concept.md` § Review |
| Mailboxes, needs_login, pause, health | `docs/concept.md` § Mailboxes; `docs/operations.md` § Mailboxes |
| Inbound order (duplicate → DSN → complaint → thread → auto → class → opt-out → reply) | `inbound_service.ingest`; `docs/concept.md` § Inbound |
| Request / response shape, auth, errors | `docs/api.md`; `schemas/`; `docs/openapi.yaml` |
| Results per template version, preview on unsaved content (services for other modules) | `results_service.py`, `preview_service.py`; `docs/concept.md` § Templates and versions |
| Tasks, queues, alerts, what to watch, live checklist | `docs/operations.md` |
| Which test file covers what; BDD and e2e in the entirius-zeno harness | `docs/testing.md` |
| What changed and why | `CHANGELOG.md` |

## Gotchas

- `docs/gotchas.md` is the only list. Read it before touching statuses, sending, sequences, inbound or GDPR.
