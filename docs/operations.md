---
title: Operations
description: Day 2 — tasks and queues, channel modes, alerts, what to watch, inbound quarantine, and the go/no-go checklist for switching a channel to live.
---

Install-time facts (prerequisites, settings, beat schedule, bootstrap order) are in `install.md`.

## Tasks and queues

| Task | Schedule (host) | Queue | Does |
|---|---|---|---|
| `django_communicator.send_due` | `*/5` min | `communicator_send` | the only send path; `QueueOnce`, graceful |
| `django_communicator.schedule_follow_ups` | hourly | `communicator_default` | creates due sequence follow-ups; `QueueOnce`, graceful |
| `django_communicator.poll_inbox` | `*/5` min | `communicator_inbound` | IMAP poll of every active mailbox; `QueueOnce`, graceful, retried ×3 on IMAP / socket errors |
| `django_communicator.retry_failed_drafts` | `*/10` min | `communicator_default` | retries AI drafts that failed transiently (toolbox down, timeout, 5xx) once `status()` is `configured` — never while it is `disabled`, `unconfigured` or `unreachable`; `QueueOnce`, graceful |
| `django_communicator.reverify_addresses` | daily | `communicator_default` | re-checks up to `COMMUNICATOR_VERIFY_BATCH` addresses older than `COMMUNICATOR_VERIFY_MAX_AGE_DAYS` or with a DNS error (never a hard bounce); nothing while `COMMUNICATOR_VERIFY_ENABLED` is off; `QueueOnce`, graceful |
| `django_communicator.resume_paused_sequences` | hourly | `communicator_default` | resumes a sequence paused by an out-of-office reply once its `resume_at` (the day after the return date, channel timezone) is due — only when it is still paused, the thread is not closed, no suspected opt-out waits for a person and the address may be mailed; `QueueOnce`, graceful |
| `django_communicator.record_objection` | — | `communicator_default` | retry of a confirmed opt-out's agreements objection (×5, backoff) |

**After a toolbox outage** drafts ended `failed/upstream`. `retry_failed_drafts` retries each first-version
AI draft whose last failure was transient (`ToolboxConnectionError`, `ToolboxTimeoutError`, HTTP 5xx) at most
`COMMUNICATOR_DRAFT_RETRY_LIMIT` times, from the stored prompt and template version; a success moves it to
`review_required` (never approved or sent), every attempt adds a `retry N: …` line to `failure_detail`. Skipped:
budget / model / schema / auth failures, follow-ups, rewrite versions, drafts with a newer outbound message in the
thread, suppressed recipients, and drafts that failed before the retry existed (no stored prompt). An alert
fires only when a retry ends the retries (a permanent error or the limit).

**A toolbox switched off on purpose** (`AI_TOOLBOX_ENABLED = False`) produces no failed draft, so there is nothing
to retry: `retry_failed_drafts` makes no call, drafts that failed earlier stay as they are until the switch is on,
and `schedule_follow_ups` logs `follow-up of thread <id> waits: AI toolbox disabled` at info level for each due AI
follow-up.

A queue missing from a worker's `-Q` makes its task queue forever without an error. Workers have no
autoreload — restart them after a module upgrade.

## Channel modes

| From → to | How | Refused when |
|---|---|---|
| `dry_run` → `sandbox` | `PATCH channel/` `{"mode": "sandbox", "sandbox_mailbox": "..."}` or Django admin | no `sandbox_mailbox` (409 / validation error, C-30) |
| any → `live` | `live_enabled = true` and `mode = live`, Django admin only — `PATCH channel/` answers 400 to `mode = live` or any `live_enabled` | `live_enabled` false |
| `live` → `sandbox` / `dry_run` | Django admin or `PATCH channel/` | — |

Saving `mode = live` is not sending live. Delivery also needs `ENVIRONMENT == "production"`; on any
other environment a live channel's messages wait and a `critical` "Live sending refused" alert goes out
once per channel day. Switching back to `sandbox` or `dry_run` takes effect on the next claim — a mail
built for another mode is deferred, not sent.

## Alerts

Every alert is `django_notifications.notify(channel_idx=<communicator channel idx>,
recipient_role="sales_admin", …)`. **The notifications channel must have the same `idx` as the
communicator channel** — `notify` raises for an unknown channel; communicator catches it and logs an ERROR
`communicator alert lost: communicator channel <idx> -> notifications channel <idx> …` with the severity,
subject and title, so the alert survives only in the log. Alert on that line. Without django_notifications
installed, only log lines remain.

| Severity | Title | When | Repeats |
|---|---|---|---|
| critical | Live sending refused | a `live` channel outside the live gate | once per channel day |
| high | SMTP not configured | no `EMAIL_SMTP_CONFIGURATION_CHANNELS[<idx>]` | once per channel day |
| high | SMTP refused the sender or the message | `SMTPSenderRefused` / `SMTPDataError` | once per channel day |
| high (`budget`, `model`) / medium | Message draft failed: `<code>` (`<template key>`) | toolbox failure on draft or rewrite | per message |
| plan of the class (high without a class) | Reply from `<sender>` (`<class>`) | a human reply matched to a thread; the severity comes from the reply class plan | per reply |
| high | Spam complaint | an ARF `abuse`/`fraud` report on a live channel (`COMMUNICATOR_COMPLAINT_FEEDBACK`) | per complaint |
| medium (the `unsubscribe` plan for that class) | Possible opt-out | opt-out phrase detected, or the class `unsubscribe` | per reply |
| medium | IMAP poll of mailbox `<address>` failed | a mailbox poll failed | once per mailbox and channel day |
| high | Mailbox `<address>` needs a new login: its mail waits | a sending mailbox without SMTP host or password, or SMTP refused its login | once per mailbox and channel day |
| high | Sending paused on mailbox `<address>`: `<reason>` | the health policy paused a mailbox (live only) | once per pause |
| low | Bounce | hard bounce | per bounce |

Escalation to email / Google Chat is configured in django_notifications (`DeliveryChannelConfig`,
`EscalationRule`), not here.

## Reply classes

With an active `ReplyClassProfile` and the toolbox enabled every human reply costs one toolbox completion (tag
`communicator.reply_class`). A failed call is logged as `communicator reply class in channel <idx> not given:
<error class>` (warning) and the reply is handled as without classes — watch that line after a toolbox change.
Switch classification off with `is_active = false` on the profile; nothing else changes. Replies flagged for a
person: `GET replies/?needs_review=true`.

## What to watch

| Signal | Meaning | Action |
|---|---|---|
| `failed/send_outcome_unknown` | a `sending` claim never recorded its outcome (worker killed mid-SMTP) | check the mailbox / SMTP log; resend by hand only if it did not leave |
| `failed/smtp` with `failure_detail` 5xx | permanent refusal | recipient suppressed in live when RCPT was refused |
| `approved`/`scheduled` piling up | cap reached, window closed, no policy, SMTP missing, live refused | `GET policy/` (`sent_today`, `next_slot`), `GET messages/` (`next_slot`) |
| `InboundQuarantine` rows (Django admin) | mail the poll could never ingest: `oversized`, `unparseable`, `data_error` — no body stored | read the mail in the mailbox by UID |
| `Mailbox.last_polled_at` stale | poll not running or failing | worker `-Q communicator_inbound`, "IMAP poll of mailbox … failed" alerts |
| `GET mailboxes/` `state` not `active` | `paused`, `needs_login` or `disabled`: the mailbox holds its mail | see Mailboxes below |
| `GET health/` rates, `GET health/log/` | bounce / opt-out / complaint rates per mailbox; who paused and resumed | resume only after the cause is fixed |
| `Message.delivery_note` | the last DSN that changed nothing (`delayed`, …) | informational |
| `failed/recipient` | the owner of the subject refused the recipient at delivery (e.g. the contact was flagged as the wrong person after approval) | nothing to fix; the detail names the reason |
| `failed/legal_footer` | an approved message reached the delivery without the legal footer its template (or the missing template) requires | fix the caller's footer; the message stays failed |
| `Reply(kind=complaint)` | a recipient marked our mail as spam | live: already suppressed and stopped; check the template and the list |
| `BulkApprovalLog` (`GET approvals/log/`) | who approved or rejected drafts in bulk, which ids failed and why | audit |
| `Suppression.reason = "unsubscribe link"` | a recipient used the one-click unsubscribe | none — final |

The daily counters live in Redis (`communicator:sent:<idx>:<channel day>` and
`communicator:mailbox:<mailbox id>:<channel day>`, 48 h TTL). Losing Redis
resets today's count — the cap can be exceeded once on that day.

## Outbound

- **Approval inbox.** `GET api/communicator/v2/admin/approvals/` shows every draft waiting for a person across
  channels, oldest first, with a `blocker` when approving would be refused. Bulk approve / reject takes at most
  `COMMUNICATOR_BULK_APPROVAL_MAX` (100) ids per call.
- **Autostart sequence.** `PATCH sequences/<id>/ {"autostart": true}` makes a sequence start by itself after the
  first templated delivery of a new thread; one per channel. Switching it off stops new starts only.
- **One-click unsubscribe.** Set `COMMUNICATOR_UNSUBSCRIBE_BASE_URL` to the public URL of the service before
  going live; the route `api/communicator/v2/public/unsubscribe/<token>/` must be reachable from the internet and is
  throttled per client address (`DEFAULT_THROTTLE_RATES["communicator_unsubscribe"]`, fallback `60/min`). Behind a
  proxy set DRF `NUM_PROXIES` so the throttle sees the client, not the proxy.
- **Complaints.** Point the provider's feedback loop at a polled mailbox and set
  `COMMUNICATOR_COMPLAINT_FEEDBACK = True`.


## Suppression scope and address verification

- **Scope.** `COMMUNICATOR_SUPPRESSION_SCOPE = "channel"` (default): an opt-out, unsubscribe, bounce, complaint or
  manual suppression holds in its channel. `"install"`: every new `email` / `domain` suppression is global and holds
  in every channel. Decide it once per install; global rows are honoured under both settings and the switch rewrites
  nothing. Moving to `install` with history: `manage.py communicator_suppressions --to-install` counts the channel
  rows that would become global (dry run), `--apply` writes them (idempotent, the oldest channel row gives
  `source` and `reason`). Going back to `channel` leaves the global rows in place: delete them in
  `suppressions/` when they must stop holding everywhere.
- **Why is an address refused?** `GET addresses/status/?email=` per channel: the refusal, the matching rows with
  scope and source, the address status.
- **Verification.** Off by default. To switch it on: install the extra `entirius-django-communicator[verify]`
  (dnspython — without it every check ends `unknown / dns_error`), set `COMMUNICATOR_VERIFY_ENABLED = True` and
  schedule `reverify_addresses` daily. `communicate()` then verifies an address never checked or stale before it
  drafts — one DNS lookup (5 s timeout) on that call. Only `invalid` blocks; `risky` (no MX, A/AAAA only) and
  `unknown` mail as before. A hard bounce is final: remove the `AddressStatus` row in Django admin only when the
  mailbox truly exists again.
- Logs carry reason codes, never addresses at info level.

## Mailboxes

**Add one.** `POST mailboxes/` with `address`, `display_name`, the SMTP login (`smtp_host`, `smtp_port`,
`smtp_security` `starttls` | `ssl`, `smtp_user` — empty = the address — `smtp_password`) and, for replies, the IMAP
login (`imap_host`, `imap_port`, `imap_use_ssl`, `imap_user`, `imap_password`, `folder`). `user_id` ties it to a
staff member (their mail leaves from it), `is_default` makes it the channel's fallback. Then `POST
mailboxes/<id>/test/` (`{smtp, imap}`: `ok`, `not_configured`, `no_password`, `auth_failed`, `certificate` — the
host does not accept the server's certificate — `unreachable`; SMTP logs in the way a send does) and only
then `PATCH {"send_enabled": true}` / `{"receive_enabled": true}`. A new mailbox: start a warm-up (`daily_cap` as the
ceiling, `warmup_start_cap`, `warmup_step`; `GET health/` shows `cap_today`).

**App passwords.** A provider with two-step sign-in refuses the account password over SMTP/IMAP: create an app
password for the account and store that. IMAP access may have to be switched on in the account first.

**`needs_login`** means the mailbox cannot log in: no SMTP host or password while sending, SMTP refused the login
(535), or no IMAP host or password while receiving. Its mail waits (nothing fails, other mailboxes keep sending) and
a `high` alert goes out once a day. Fix the login, `PATCH` the new password (clears it) or run `test/` (a working
SMTP login clears it); the waiting mail leaves on the next run.

**Pause.** `POST mailboxes/<id>/pause/` and `resume/` (`{reason}`, logged with the user). The health policy
(`GET/PUT health/policy/`, off by default) pauses on live channels only and never resumes.

**Key rotation.** Passwords are encrypted with a key derived from `SECRET_KEY`. After a change every stored password
reads as empty: mailboxes show `needs_login` and hold their mail; the ciphertext stays untouched (no save writes it
unless a new password is sent), so restoring the old key brings it back. Otherwise set each password again.

**Delete.** Refused (409 `MAILBOX_IN_USE`) for the default or while a thread sends from it — disable it instead.
A disabled mailbox holds the mail of its threads for good (a thread never changes its mailbox, and new drafts on
those threads cannot be approved): reject or wait them out, or enable it again. New threads no longer pick it.

**Passwords** are ASCII only (SMTP and IMAP logins send ASCII); another character answers 400. A stored password
stays with the server it was entered for: changing the server address, port, user or security mode of the SMTP or
the IMAP login requires entering that login's password again in the same `PATCH` (else 400 on `smtp_password` /
`imap_password`, nothing saved). Name, signature, flags, caps and the folder change without it.

**Receiving.** The poll never deletes or flags mail; it moves a UID cursor per mailbox. A changed host, user, folder
or UIDVALIDITY resets the cursor to 0, and per-channel dedup by Message-ID skips already known mail, also a reply
that reached two mailboxes of the channel.

**Upgrade.** Migration 0017 turns the old single IMAP config of a channel into its default mailbox, receiving as
before and not sending (`send_enabled = false`) — the channel SMTP entry keeps sending until a person enables it.

**Rollback of 0027 / 0028 (sender settings).** `migrate django_communicator 0026` succeeds after the features were
used, and loses this: per channel and user, every mailbox but the oldest is detached (`user` becomes empty; the
mailbox, its threads and logins stay, it is nobody's personal mailbox any more); every footer with a brand is
deleted (the brand-less footer stays); mailbox brands, signatures and BCC lists; CC addresses after the first
(it goes back into `cc_address`); every `unsubscribe_label`. Migrating forward again does not restore any of it.

## Go/no-go: switching a channel to live

Tick every item per channel before `mode = live`. One unticked item = no-go. Keep the ticked copy with
the release record of that channel.

Channel: `________` · Date: `________` · Operator: `________` · Sales owner: `________`

- [ ] **Environment.** The service runs with `ENVIRONMENT = "production"` (half of the live gate; no
      other setting relaxes it).
- [ ] **Double gate set deliberately.** In Django admin (Grappelli) the channel has `live_enabled = true`
      and `mode = live` — set by the operator as the last step of this list. `GET channel/` reads
      `{"mode": "live", "live_enabled": true}`. The admin API cannot set either (`PATCH channel/` answers
      400).
- [ ] **Legal texts final.** For every legal basis × language the channel sends in, the current published
      `django_agreements` `ClauseSet` (info, opt-out and retention clauses) holds the lawyer's final text,
      not a TEST placeholder. Every template used by the channel keeps `requires_legal_footer = true`.
- [ ] **Suppression list seeded.** Known opt-outs and do-not-contact domains are in `GET suppressions/`
      (kinds `email` / `domain`) for this channel.
- [ ] **Unsubscribe.** `COMMUNICATOR_UNSUBSCRIBE_BASE_URL` is the public URL of the service; a sandbox mail
      carries `List-Unsubscribe` and the link, and a POST to that link from outside suppresses the canary address.
- [ ] **SendPolicy reviewed.** `GET policy/` shows the agreed windows, `daily_cap`, `spread` and
      `business_days_only`, and the `closed_periods` (holiday breaks: no mail, no follow-up); the channel
      `timezone` and `country` (holiday calendar) are correct; the sales owner reviewed them.
- [ ] **SMTP and sender.** `EMAIL_SMTP_CONFIGURATION_CHANNELS[<idx>]` points at the production mail
      account with the intended `DEFAULT_FROM_EMAIL`; SPF/DKIM/DMARC for that domain pass.
- [ ] **Mailboxes.** `GET mailboxes/` lists every sending and reply mailbox `active` (`receive_enabled`,
      `imap_password_set`), `test/` answers `ok` for both logins, and `poll_inbox` runs (`last_polled_at`
      recent), so replies, opt-outs and bounces stop the sequences. A new address runs a warm-up; the health
      policy (`GET health/policy/`) is reviewed and enabled.
- [ ] **Sandbox canary accepted.** The same templates (same keys and current versions), sequences and
      policy ran in `sandbox` on staging with a real model and a real sandbox mailbox; the canary report
      has zero blockers and the sales owner signed off the generated copy.
- [ ] **Monitoring recipient.** A django_notifications channel with the same `idx` exists, with an email
      and a Google Chat `DeliveryChannelConfig` and an `EscalationRule` for `high` and `critical`; a test
      notification reached both.
- [ ] **Toolbox catalogue.** The production toolbox channel lists only the intended models — `GET models/`
      shows no `fake` or test model — and a monthly budget cap is set. (zeno's `make toolbox-check` is red
      on any real model by design; on production read the catalogue instead.)
- [ ] **Workers.** Queues `communicator_send`, `communicator_inbound`, `communicator_default` are consumed;
      beat has `send_due`, `schedule_follow_ups`, `poll_inbox`; `app.conf.ONCE` is set.
- [ ] **Rollback known.** Everyone involved knows that `PATCH channel/` `{"mode": "dry_run"}` stops live
      delivery at the next claim.
