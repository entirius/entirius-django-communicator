---
title: Admin API
description: Admin API v2 per channel, the approval inbox, the public unsubscribe page — endpoints, auth, pagination, errors, development-only endpoints, OpenAPI.
---

Admin endpoints live under `/api/communicator/v2/admin/<channel_idx>/`, the approval inbox under
`/api/communicator/v2/admin/approvals/` (declared before the channel include, so it wins over a channel idx
`approvals` — the system check `communicator.reserved_idx` refuses such a channel) and the one public route under
`/api/communicator/v2/public/` (the host mounts `django_communicator.urls`). Request and response shapes are Pydantic models in `schemas/`; the
generated document is `docs/openapi.yaml`. Views are thin: parse, call a service, serialise.

## Auth

| | |
|---|---|
| Authentication | `JWTAuthentication` — declared on every view, never inherited from host defaults |
| Permission | `IsAdminUser` (staff) |
| Channel | an unknown `<channel_idx>` → 404; an object of another channel → 404 |

## Endpoints

| Endpoint | Meaning |
|---|---|
| `GET review/?status=&escalated=&page=&page_size=` | messages by status (default `review_required`), oldest first; `escalated` = `none` (default: drafts nobody escalated — the review queue; a draft whose target was deleted, deactivated or may no longer review is back here) · `only` (escalated to a target who may take it) · `me` (escalated to the caller) · `all` — for `review_required` only, other statuses list every message (a failed or superseded version keeps its draft's escalation link); every row carries `escalation` (the open one, else null) |
| `GET review/next/?escalated=` | oldest `review_required` of the same `escalated` filter (default `none`); 404 when the queue is empty |
| `POST review/<id>/escalate/` (`{to_user_id?, note}`) | 200 with the draft and its `escalation {id, escalated_by_id, escalated_by, escalated_to_id, escalated_to, note, created_at}`; hands a `review_required` draft to `to_user_id` (omitted or null = the channel's `escalation_target_id`) with a note (1–2000 chars): it leaves every queue but the target's (`escalated=me`) and the target gets a personal notification (role `communicator_review`, `subject_ref` `communicator.Message:<id>`, title `Draft #<id> (<template key>) escalated to you, escalation #<n>` — no personal data and no note, which the target reads on the draft; every escalation notifies, also twice within the notifications dedup window). Escalating again re-targets (a new journal row). Accept and reject (also bulk and withdraw) close it, an edit or rewrite keeps it on the new version. 400 on `to_user_id` when the target is unknown, inactive, not staff, cannot review (with django_access enforcing: no `communicator.review:write`), is the caller, or none is named and the channel has no default; 409 `ALREADY_REVIEWED` when the draft no longer waits |
| `GET review/escalation-targets/?search=` | people a draft can be escalated to (active staff who may review; by name, at most 50): `{results: [{id, username, name}], default_id}`; `default_id` is null when none is set or that person can no longer take escalated drafts |
| `GET review/<id>/` | one message of the channel, any status (`MessageDetailResponse`); 404 for another channel's message |
| `POST review/<id>/accept/` | 200 `approved`; 409 `REVIEW_REFUSED` when the preflight finds a problem (a legal footer is required and missing, the mailbox cannot send, the recipient may not be mailed — the sentence is the `message`) |
| `GET review/reject-reasons/` | area `communicator.review`; the pick list of a rejection (F18), in display order: `{results: [{code, label, requires_note}]}` — `off_tone`, `wrong_facts`, `wrong_person`, `not_a_fit`, `duplicate`, `other` (`requires_note` true) |
| `POST review/<id>/skip/` · `skip-company/` (`{reason?, note?}`) | 200 `rejected`; `reason` = a code of `review/reject-reasons/` (stored in `reject_reason`), `note` ≤ 1000 chars (stored in `review_notes`); `other` without a note → 400; both optional (backwards compatible), and a `reason` that is not a code (the free text of older clients) is stored as `other` with the text as the note; `skip-company` also emits `company_skipped`; both signals carry `reason` and `note` |
| `POST review/<id>/rewrite/` (`{notes}`) | 201 new AI version (or a `failed` version on a toolbox error); 503 `AI_TOOLBOX_DISABLED` and no version while the toolbox is switched off |
| `POST review/<id>/edit/` (`{subject, body_text}`) | 201 new human version |
| `GET/POST templates/` · `GET/PUT templates/<id>/` · `GET templates/<id>/versions/` | editor; a content change creates a version; `audience` (upper-case code, blank = every audience) — a PUT without `audience` keeps the stored one, `""` clears it; the list is ordered by key, then audience |
| `POST templates/<id>/test-generate/` (`{context, version?}`) | draft preview, nothing saved: `{subject, body_text, rendered_prompt, model, usage, cost}`; `version {subject?, body?, json_schema?, model?}` drafts on unsaved content over the current version (an omitted field keeps the current value, `json_schema: null` clears it), validated as saving would validate it — no version, no message is written. `usage` is the toolbox's (`input_tokens`, `output_tokens`, `cost`); `cost` its decimal string, null for a static template or when the toolbox reports none. 400 `version` (non-field, e.g. an `ai_prompt` without a model) or `version.<field>` for refused content, `context` naming the missing placeholders (`missing placeholders: website`) |
| `GET templates/<id>/results/?date_from=&date_to=` · `GET results/?date_from=&date_to=` | area `communicator.content`; results per template version — of one template, or of every template of the channel: `{date_from, date_to, results: [{template_id, template_key, language, audience, version_id, version_number, counts}], total: counts}` with `counts {sent, replied, reply_rate, replies_total, replies: {<intent> \| unclassified: n}, rejected, reject_reasons: {<reason> \| "": n}, bounces, optouts}` (`results_service.summarize`, `docs/concept.md` § Results per template version). Dates are inclusive `YYYY-MM-DD` days in the channel's time zone; `sent`, replies, bounces and opt-outs follow the send day, `rejected` the review day; a version without activity in the range has no row. 400 for a malformed date or `date_from` after `date_to` |
| `GET models/` | toolbox catalogue of the configured toolbox channel |
| `GET suppressions/?value=&scope=&source=&search=` · `POST suppressions/` · `DELETE suppressions/<id>/` | area `communicator.settings`; the channel's rows and the global rows, each with `scope` (`channel` · `install` = every channel) and `source` (`manual`, `optout_confirmed`, `unsubscribe_link`, `bounce`, `complaint`, `erased`); POST (`kind` `email` or `domain` only, source `manual`, optional `scope`) writes a channel row for `scope` `channel`, a global one (every channel) for `install`, and without `scope` follows `COMMUNICATOR_SUPPRESSION_SCOPE`; a duplicate is judged in that scope (409); DELETE removes a channel row or a global `email` / `domain` row (then it holds nowhere) — a global `email_token` row is a 404 |
| `GET addresses/status/?email=` | area `communicator.settings`; why the channel may (not) mail the address: `refusal` (`address_invalid` · `suppressed` · null — what `communicate()` and the delivery answer), the matching suppression rows (`kind`, `scope`, `source`, `reason`, `created_at`) and `address_status` (`status`, `reason`, `verified_at`; null when nothing is known) |
| `GET/PATCH channel/` (`{mode, sandbox_mailbox, escalation_target_id, draft_quota_percent}`; `live_enabled` read-only) | `draft_quota_percent` 0–500 (default 125, 0 = no automated first drafts; omitted or null = kept, outside the range = 400) steers `drafts/quota/`; sending mode; `mode=live` or any `live_enabled` in a PATCH is a 400 — live is set in Django admin only; `escalation_target_id` = the default person reviewers escalate to (omitted = kept, null = cleared, a user who cannot review = 400); the answer carries `escalation_target_id` and `escalation_target` (display name, `""` when none). A refused mode keeps the old target and a refused target the old mode |
| `GET/PUT policy/` | policy + windows (PUT replaces the windows; closed periods are kept), `closed_periods`, `timezone`, `country`, `sent_today`, `next_slot` |
| `GET/POST policy/closed-periods/` · `GET/PUT/DELETE policy/closed-periods/<id>/` (`{start_date, end_date, label}`) | area `communicator.settings`; closed days of the send policy, both ends inclusive in the channel calendar (`end_date` ≥ `start_date`, `label` 1–128 chars, else 400); the list `{results}` is by start date; PUT replaces dates and label; DELETE → 204; 404 when the channel has no policy. A closed day sends nothing (mail waits for the first open day), creates no follow-up and is not counted in `days_after_previous`, whatever `business_days_only` says |
| `GET messages/?status=` | outbox (default `approved`) with `next_slot` per message |
| `POST messages/<id>/send-now/` (`{force?}`) | without a body or `force: false`: `scheduled_at` = channel now; mode, policy and cap still apply (C-31). `force: true` (S13, hand-written messages only and only by their author — or a holder of `communicator.settings:write`, a superuser while the access gate is off — else 409 `FORCE_NOT_ALLOWED`; 409 `RETRY_WAIT` while a soft-bounce retry is ahead): `scheduled_at` = `forced_at` = channel now, `forced_by_id` = the caller; the next `send_due` run sends it past the sending window, closed days, the run budget and the daily caps of channel and mailbox (warm-up included), and still counts it in the day's counters. Mode, mailbox hold (paused, disabled, needs login), suppression and preflight still apply. Forcing again re-stamps it. 409 `NOT_WAITING` when the message is not `approved` / `scheduled`. Every message answer carries `forced_at`, `forced_by_id` (null when not forced), `composed` and `created_by_id`; the inbox `waiting` row carries `composed`, `created_by_id` and `forced_at` — the CMS offers force only to the author of a hand-written mail |
| `GET drafts/quota/` | area `communicator.review`; the daily quota of automated first drafts (S14): `{cap, open_day, percent, quota, used, remaining}` — `cap` = today's sending cap (the policy's `daily_cap`, lowered to the sum of today's mailbox caps with warm-up when the channel has a send-enabled default mailbox and every send-enabled mailbox has a cap; 0 without a policy), `open_day` = today (channel-local) is an open sending day (`policy_service.is_business_day`: not in a closed period; with `business_days_only` not a weekend or a holiday of the channel country; false without a policy), `percent` = the channel's `draft_quota_percent`, `quota` = `floor(cap × percent / 100)` on an open day, else 0, `used` = automated first drafts created on the channel-local day of the channel clock (outbound, `automated` — `communicate(automated=True)`, a rule or rotation draft, never a person's draft from a template — version 1, no `sequence_step`, not `suppressed`), the `cap` sums only mailboxes that can send now (not paused, disabled or needing a login), `remaining` = `max(quota − used, 0)`. The drafting caller (leads) stops at 0; communicator itself never refuses a draft |
| `GET/POST sequences/` · `GET sequences/<id>/steps/` · `GET/POST sequences/<id>/texts/` | sequences, steps, text pool; `autostart` on POST (default false); a step's `days_after_previous` counts open days of the send policy (calendar days without a policy) |
| `PATCH sequences/<id>/` (`{is_active?, autostart?}`) | switch a sequence on or off, or make it the channel's autostart sequence; a second autostart sequence of the channel → 409 `DUPLICATE_AUTOSTART` (also on POST) |
| `PATCH sequences/<id>/texts/<text_id>/` (`{body?, is_active?}`) · `DELETE` same path | edit or restore a pool text (future follow-ups only — sent mail keeps its body); DELETE of a text no thread used → 204, deleted; of a used one → 200 with the row, `is_active=false` (the thread history stays, no thread gets the same text twice) |
| `GET threads/?subject_ref=&state=&sort=` · `GET threads/<id>/` | the inbox list: newest created first, or `sort=activity` (latest mail, draft or reply first); `state` = `draft` (a draft waits for review) · `waiting` (a mail waits for the send beat) · `replied`; each row adds `activity_at`, `subject`, `last_text` (300 chars), `reply_intent` and `needs_review` (of the newest human reply), `draft {id, subject, composed, from_email}` (`from_email`: the address the draft will leave from), `waiting {id, status, scheduled_at, next_slot, composed, created_by_id, forced_at}`; the page carries `counts {all, draft, waiting, replied}` (ignoring `state`) — one thread with `subject_label` (`""` when unknown), `sequence` state and `timeline` (messages + replies; `message_id` and `composed` (written by hand through `compose()`) on message entries, `reply_id` on replies (null on messages, `composed` false); `from_email` = the sender of a reply, and on our message the bare address it left or will leave from (the thread's mailbox, else the channel's sender address — the From of `mail_builder`); `intent`, `intent_confidence`, `intent_return_date`, `needs_review` on replies; a rejected draft is on the timeline at the moment it was rejected (`at` = `reviewed_at`) with `rejected_by` (the reviewer's name, `""` for a draft withdrawn because nobody may mail the recipient) and `reject_reason`, both `""` on every other entry; every escalation is an entry `kind=escalation` at the moment it happened, `direction` `""` (neither in nor out), `message_id` = the escalated draft, with `escalated_by`, `escalated_to` (display names) and `escalation_note`, all three `""` on every other entry; a forced hand-written message adds an entry `kind=forced` at `forced_at`, `direction` `out`, `message_id` = the message, with `forced_by` (display name, `""` on every other entry)) |
| `GET conversations/?state=&needs_review=true` | the Inbox list: one row per `subject_ref` (a conversation) = a `threads/` row of its newest thread (newest created) plus `thread_count` and `replied` (any thread in status replied); `state` holds when any thread is in it; `needs_review=true` keeps only conversations whose newest human reply (any thread) is flagged for a person, any other value is a 400; `draft`, `waiting` and `last_text` come from any thread (the draft to open may sit in an older one, so `draft` adds `recipient_email` of its own thread), `subject` is the newest thread's; latest activity of any thread first; `counts` count conversations (ignoring `state`, following `needs_review`) |
| `POST threads/<id>/resume-sequence/` | paused sequence runs again, thread `open` |
| `GET replies/?kind=&thread=&intent=&needs_review=` | replies, newest first; each with its class (`intent`, `intent_confidence`, `intent_source`, `intent_return_date`), `needs_review` and `plan_applied` |
| `GET/PUT reply-classes/profile/` | area `communicator.content`; prompt, model, `min_confidence` (0.7), `max_chars` (3000), `is_active` of the reply classes (PUT replaces it); GET 404 while the channel has none (no classification) |
| `GET reply-classes/plans/` · `PUT/DELETE reply-classes/plans/<intent>/` (`{sequence, notify, needs_review}`) | area `communicator.settings`; one plan per class (`is_default` = the code default); PUT replaces a class's plan, DELETE returns to the default; 400 for an unknown class, `pause_until_return` outside `out_of_office`, an `unsubscribe` plan that does not `pause`, a severity other than `low` / `medium` / `high` |
| `POST replies/<id>/confirm-optout/` · `dismiss-optout/` | decide a `suspected_optout` |
| `GET footers/` · `GET/PUT/DELETE footers/<language>/?brand=` (`{html, unsubscribe_label?}`) | HTML mail footer per ISO 639-1 language and brand; `brand` = the slug of the mailboxes it serves, omitted or empty = the channel-wide footer (the behaviour before brands; an invalid slug → 400); the list carries every language and brand, each row `{language, brand, html, unsubscribe_label, modified_at}`; PUT replaces (an omitted `unsubscribe_label` = empty = the default text of the mail language: pl "Nie chcę otrzymywać kolejnych wiadomości", every other "I don't want to receive further messages"; max 120), sanitises to an allowlist and needs `{{ legal }}` exactly once and `{{ unsubscribe }}` at most once, both as text — not in an attribute (else 400 on `html`); unknown language → 404; GET 404 when none. A mail takes (its language, its mailbox brand) → (language, no brand) → (channel default language, brand) → (channel default language, no brand) → none. With `COMMUNICATOR_UNSUBSCRIBE_BASE_URL` the link `<a href="…" style="color:#555555">label</a>` replaces `{{ unsubscribe }}`, or a `<p>` with it (Arial 11px, `#555555`) is appended below the footer; without the setting the placeholder is removed |
| `GET/POST mailboxes/` · `GET/PATCH/DELETE mailboxes/<id>/` | the channel's mailboxes (replace the removed singular `mailbox/`); passwords write-only (`smtp_password_set`, `imap_password_set` on read; omitted or null = kept); PATCH changes only the fields sent (`cc_addresses` / `bcc_addresses` replace as a whole); a changed `smtp_host`, `smtp_port`, `smtp_user` or `smtp_security` needs `smtp_password` in the same PATCH when one is stored (`imap_host`, `imap_port`, `imap_user`, `imap_use_ssl` likewise `imap_password`), else 400 on the password field and nothing is saved; a new default takes the flag from the old one; a user may have several mailboxes; `cc_addresses` / `bcc_addresses` (each max 10, valid, lower-cased, duplicates dropped; BCC never appears in a header; in sandbox neither leaves and `X-Original-Cc` / `X-Original-Bcc` name them), `brand` (slug `[a-z0-9.-]{0,32}`, empty = none), `signature_html` (the footer allowlist, no placeholders; after the body, before the footer); `state` = `active` · `paused` · `needs_login` · `disabled`; a taken address, a non-staff `user_id`, an invalid copy address, brand or signature, or a warm-up without `daily_cap` → 400; DELETE of the default or of a mailbox threads send from → 409 `MAILBOX_IN_USE` |
| `POST mailboxes/<id>/test/` | SMTP and IMAP login, nothing sent → `{smtp, imap}`: `ok` · `not_configured` · `no_password` · `auth_failed` · `certificate` (the host does not accept the server's certificate) · `unreachable` (the server does not answer); SMTP logs in through the host's mail backend, the connection a send uses |
| `POST mailboxes/<id>/pause/` · `resume/` (`{reason}`) | hold or release the mailbox's mail, logged with the user; 409 `MAILBOX_STATE` when already in that state |
| `GET health/` | channel and each mailbox: counts and rates for `24h` and `7d` (`sent` counts deliveries, `would_send` included), per mailbox `state`, `sent_today` (deliveries whose `sent_at` lies on the channel's current day, as `sent` counts them), `cap_today` |
| `GET/PUT health/policy/` | auto-pause policy (`enabled`, `window_hours`, `min_sample`, `max_bounce_pct`, `max_optout_pct`, `max_complaint_pct`) |
| `GET health/log/` | pauses and resumes, newest first; `user_name` = the user's full name, else the username, `""` for an automatic pause |

## Approval inbox (all channels)

Under `/api/communicator/v2/admin/approvals/`, area `communicator.review`, same auth as above.

| Endpoint | Meaning |
|---|---|
| `GET approvals/?channel=&template_key=&search=&min_age_hours=&mailbox=&escalated=` | outbound `review_required` messages of every channel, oldest first; `escalated` as in `review/` (default `none`: escalated drafts are left out; each row carries `escalation`, the open one or null); each row carries `subject_label` (the thread's label, e.g. the company name; `""` when unknown); `search` matches the subject reference and label, the recipient address or name and the subject; `mailbox` = a mailbox id; each row carries `blocker` (the preflight detail — legal footer, a mailbox that is paused, disabled or needs a login, or the recipient: opted out or on the do-not-contact list, an invalid address, or refused by the owner of the subject through `recipient_check` — null when it may be approved; a constant number of queries per row) and `mailbox_id` (null = the channel SMTP entry); `counts {total, by_channel, by_mailbox, mailboxes}` cover the whole filtered set (`by_mailbox` key `none` = the channel SMTP entry; `mailboxes` = `{id, address, user_name, hold}` of the mailboxes of the set the other filters leave, whatever `mailbox` is, by address — `hold` is `paused`, `disabled` or `needs_login` when the mailbox cannot send, else null) |
| `POST approvals/bulk/` (`{action: approve \| reject, ids, reason?, note?}`; reject: `reason` and `note` as on `skip/`) | each id handled on its own through `review_service.accept` / `skip`; answer `{id, action, done, failed: {id: reason}}`; a draft escalated to another person who may still take it is refused with reason `escalated` (only its target acts on it in bulk; a single accept or skip by anyone stays allowed); more than `COMMUNICATOR_BULK_APPROVAL_MAX` (100) ids → 400 and nothing changes; `failed` carries the same sentence as the row's `blocker`; every call that changed or refused a draft writes a `BulkApprovalLog` (user, action, reason, ids) |
| `GET approvals/log/` | the bulk log, newest first |

## Public unsubscribe

`/api/communicator/v2/public/unsubscribe/<token>/`: no authentication (the signed token is the credential), no CSRF,
throttled per client address (scope `communicator_unsubscribe`, fallback `60/min` when
`DEFAULT_THROTTLE_RATES` has no valid rate; 429 above it). Not an admin route, so the access gate lets it through
without an area.

| Method | Meaning |
|---|---|
| `GET` | HTML confirmation page with a button; changes nothing (a link scanner unsubscribes nobody) |
| `POST` | one-click (RFC 8058, body `List-Unsubscribe=One-Click`) or the page button: suppresses the address on the channel (reason `unsubscribe link`), stops its sequences, sends `optout_confirmed` per `subject_ref`, records the agreements objection; a second POST changes nothing |
| invalid token | 400, HTML page with one generic message, for GET and POST |

The page speaks Polish for a channel whose default language is `pl`, English otherwise.

List endpoints `review/`, `messages/`, `threads/`, `conversations/`, `replies/`, `health/log/`, `approvals/` and `approvals/log/` are paginated (`page`, `page_size`
≤ 100, default 20) with `count`, `next`, `previous`, `results`.

## Errors

| Status | Cause |
|---|---|
| 400 | `approvals/bulk/` over the limit; `PATCH channel/` with `mode=live` or `live_enabled` (field named in `details`); Pydantic validation (v2 error shape via `raise_pydantic_as_drf`); template model validation; unrenderable `test-generate` context; invalid suppression value |
| 401 / 403 | no or invalid JWT / not staff |
| 404 | unknown channel or object; empty review queue; no policy (`GET policy/`); no footer or unknown language (`footers/<language>/`) |
| 409 | a conflict; `error` names its kind — see the table below |
| 402 / 403 / 502 / 503 / 504 | `test-generate/` and `models/` only: toolbox budget, `MODEL_NOT_ALLOWED`, provider error or invalid draft output, toolbox not configured, timeout (`django_utils.toolbox.views.handle_toolbox_error`) |
| 503 `AI_TOOLBOX_DISABLED` | `review/<id>/rewrite/`, `test/communicate/` (AI template), `test-generate/` and `models/` while `AI_TOOLBOX_ENABLED` is `False`; body `{error, message}`, nothing is written |
| 500 `INTERNAL_ERROR` | anything that is not a refusal written by the module; body carries a `debug_id` and no exception text, the traceback is logged under the same id |

Every 409 uses the v2 error shape; `error` tells the kinds apart, `message` explains:

| `error` | When |
|---|---|
| `ALREADY_REVIEWED` | a review action (accept, skip, skip-company, rewrite, edit) on a message no longer waiting for review |
| `REVIEW_REFUSED` | rewrite of a message that is not an AI draft; accept of a message the preflight refuses (legal footer, mailbox that cannot send, recipient) |
| `MAILBOX_IN_USE` | delete of the default mailbox or of one a thread sends from |
| `MAILBOX_STATE` | pause of a paused mailbox, resume of one that is not paused |
| `NOT_WAITING` | `send-now/` of a message that is not `approved` / `scheduled` |
| `FORCE_NOT_ALLOWED` | `send-now/` with `force: true` of a message that is not hand-written (`composed`), or by someone else than its author without `communicator.settings:write` (a superuser while the access gate is off) — message `only the author can force` |
| `RETRY_WAIT` | `send-now/` with `force: true` of a soft-bounced message whose retry (`bounce_retry_at`) is still ahead |
| `CHANNEL_MODE_INVALID` | `PATCH channel/` `sandbox` without a mailbox (C-30) |
| `CHANNEL_CONFIG_INVALID` | the stored channel country or timezone cannot drive a policy |
| `DUPLICATE_SUPPRESSION` · `DUPLICATE_SEQUENCE` | the suppression value or sequence key already exists |
| `DUPLICATE_AUTOSTART` | a second autostart sequence in the channel |
| `OPTOUT_STATE` | opt-out action on anything but an undecided `suspected_optout`; `resume-sequence/` while an opt-out is undecided or the sequence is not paused |
| `ALREADY_RUNNING` | development `test/send-due/`, `test/poll-now/` or `test/retry-drafts/` while the beat holds the lock |

`communicate()` failures on the review path never surface as HTTP errors — they are `failed` messages.

## Development-only endpoints

Mounted only when `ENVIRONMENT == "development"` at URL import, and each view answers 404 otherwise.
They exist for BDD and e2e and are not part of `openapi.yaml`.

| Endpoint | Does |
|---|---|
| `POST test/communicate/` | `communicate()` with a template key, recipient, context, `subject_ref`, optional `subject_label`, `mailbox_user_id`, `mailbox_brand`; missing footer → 400 |
| `POST test/compose/` (`{recipient, subject, body_text, subject_ref, thread_id?, in_reply_to_id?, mailbox_user_id?, mailbox_brand?, subject_label?}`) | `compose()` by the requesting user → 201 `approved` or `suppressed` message; missing footer, blank or too long text, a thread or reply of another subject → 400; a thread or reply of another channel → 404 |
| `POST test/clock/` (`{iso_datetime}` or null) | freeze / clear the channel clock |
| `POST test/send-due/` | `schedule_follow_ups` then `send_due` in-process under the beat's celery-once lock (409 while held) |
| `POST test/start-sequence/` (`{thread_id, sequence_key}`) | start a sequence in a thread |
| `POST test/ingest-reply/` (`{thread_id, body, intent?, confidence?, return_date?}`) | a human reply to the thread through the normal write path (opt-out detection, plan of the class, alert, `reply_received`) with this class instead of a toolbox call; no `intent` = an unclassified reply → 201 reply |
| `POST test/poll-now/` | poll this channel's receiving mailboxes under the `poll_inbox` lock (409 while held) |
| `POST test/reset-counters/` (`{days}`) | clear the daily send counters of the channel and its mailboxes |
| `POST test/retry-drafts/` | `retry_failed_drafts` in-process under its celery-once lock (409 while held) → `{recovered, failed}` |
| `POST test/toolbox-outage/` (`{down}`) | turn the `django_utils.toolbox.outage` switch on / off; 404 where the switch is not allowed (no `DEBUG` and no `AI_TOOLBOX_TEST_SWITCH`, or production) |

## OpenAPI

`docs/openapi.yaml` is generated from a host (`manage.py spectacular`) and filtered to
`/api/communicator/` with the referenced components; `tests/test_openapi.py` validates the module's own
schema. Regenerate it whenever a request or response model changes.
