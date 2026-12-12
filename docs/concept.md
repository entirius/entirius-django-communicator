---
title: Concept
description: Channels, templates and versions, communicate(), the message lifecycle, review and approvals, sending, unsubscribe, sequences, inbound replies, complaints, suppression and GDPR.
---

django-communicator turns "send this recipient the `lead.cold.shop` message about company 42" into a
reviewed, policy-bound, single delivery — and reads what comes back. It knows nothing about leads,
companies or legal bases: callers pass an opaque `subject_ref`, a recipient, a render context and the
legal footer; the module owns templates, drafts, review, sending and replies.

## Channel

`Channel(idx)` is the unit of configuration. Everything else hangs off it: templates, threads,
suppressions, the send policy, sequences and the IMAP mailbox. Its sending fields:

| Field | Meaning |
|---|---|
| `mode` | `dry_run` (default) · `sandbox` · `live` |
| `sandbox_mailbox` | where every `sandbox` mail goes; required for `sandbox` (C-30) |
| `live_enabled` | the channel half of the live double gate; required for `live` |
| `timezone`, `country` | channel clock and holiday calendar of the send policy — validated against `zoneinfo` and `holidays` |
| `default_language`, `languages` | template fallback language |

## Templates and versions

`MessageTemplate(channel, key, language, audience)` is `static` (subject + body with `{placeholders}`) or
`ai_prompt` (body = system prompt, a line `=== USER ===`, user prompt; plus a toolbox `model` and an
optional `json_schema`). Every content change — subject, body, json_schema, model — goes through
`template_service.save_template` and creates the next immutable `MessageTemplateVersion`
(C-29). A message points at the version it was rendered with, so editing a template never changes an
existing draft.

**Preview and the prompt workbench.** `preview_service.generate_preview(template, context, *, version_fields=None)`
renders and, for `ai_prompt`, drafts once through the toolbox (tag `communicator.test_generate`) without writing
anything. `version_fields` (any of `subject`, `body`, `json_schema`, `model`) drafts on unsaved content over the current
version, validated by `MessageTemplate.full_clean` as a save would (an unknown key is refused too); no version and no
message is created. It answers `{subject, body_text, rendered_prompt, model, usage, cost}`: `cost` is the toolbox
completion's cost (a decimal string, also in `usage.cost`), null for a static template or when the toolbox reports
none. A render error names the missing placeholders. Callers pass the real draft context (leads builds the same
context its `communicate()` call gets), so a research template with `{attr[...]}` renders as it will in a draft.

**Results per template version.** `results_service.summarize(messages, *, date_from=None, date_to=None)` is a public
service for other modules: it takes any queryset of messages (a channel's, one template's, the drafts of one A/B arm)
and returns one `VersionResult` per template version (`template_id`, `template_key`, `language`, `audience`,
`version_id`, `version_number`, `counts`); `results_service.total(results)` adds the rows up. Only outbound messages
rendered from a template count; hand-written ones (`composed`) are left out, follow-ups count under the template of
their step. `counts`: `sent` (delivered: `sent`, `would_send`, and a hard bounce, which was delivered first),
`replied` (sent messages with a human reply) and `reply_rate` (replied / sent, percent), `replies` (human replies —
`reply` and `suspected_optout` — by `Reply.intent`, `unclassified` without one), `rejected` and `reject_reasons`
(drafts a reviewer rejected or skipped, grouped by reason; a draft withdrawn because nobody may mail the recipient
has no reviewer and is not counted), `bounces` (hard) and `optouts` (suspected opt-out replies; an unsubscribe link
is per address, not per message, and is not counted). A reply matched by its sender only (no message) is not
attributed. `date_from` / `date_to` are inclusive days in the time zone given as `zone` — the admin views pass the
channel's (without one the server's `TIME_ZONE`): sent, replies, bounces and opt-outs
follow the send day of the message (a reply in January to a December mail counts in December), `rejected` the review
day. Three queries whatever the size. Admin API: `templates/<id>/results/` and `results/`.

`audience` narrows a template to one audience of the caller — an opaque upper-case code communicator never
interprets (leads passes the lead type). Blank serves every audience. Unique `(channel, key, language, audience)`.

`requires_legal_footer` (default on) makes `communicate()` refuse a call without a footer.
`auto_approve` exists on static templates only.

## communicate()

`services/communicate_service.communicate(*, channel_idx, template_key, recipient, context,
subject_ref, requires_review=True, thread=None, audience="", mailbox_user_id=None, subject_label="",
mailbox_brand="") -> Message` — the one entry point for other modules.
Fixed order:

1. **Can mail** — `suppression_service.can_mail`: an `invalid` address status → `suppressed` with
   `failure_detail = address_invalid`; a suppression (global `email_token`, email or registrable domain of the
   channel or global) → `suppressed` with `failure_detail = suppressed`; no toolbox call (C-06). With
   `COMMUNICATOR_VERIFY_ENABLED` an address never checked or checked longer ago than
   `COMMUNICATOR_VERIFY_MAX_AGE_DAYS` is verified first (DNS, outside any lock). The delivery asks `can_mail`
   again before it claims a message.
2. **Template** — `template_service.resolve`, most specific active template first: (recipient language,
   audience) → (recipient language, blank) → (channel default language, audience) → (channel default, blank);
   none → `failed/no_template` (C-05). A blank audience asks for the blank-audience template only.
3. **Legal footer** — required and blank → `LegalFooterRequiredError`, nothing created (C-03).
4. **Render** — a missing placeholder → `failed/render` naming the variables (C-04).
5. **Static** → `approved` when `auto_approve and not requires_review`, else `review_required` (C-02).
   **AI prompt** → one toolbox completion (tags `communicator.draft`, `channel:<idx>`) →
   `review_required` (C-01), or `failed` with `budget` (C-10) · `schema` (C-11) · `upstream` (C-12) ·
   `model` (C-33) and a notification. `complete()` is never retried.

The thread is the newest open `Thread(channel, subject_ref, recipient_email)`, or a new one. Before the thread's
first message is created its mailbox is chosen (`mailbox_service.resolve`, sending mailboxes only) and stored in
`Thread.mailbox` for good. With a `mailbox_brand`: (a) the mailbox of `mailbox_user_id` with that brand (several: the
oldest), else (b) any mailbox of that brand in the channel (the channel default first, else the oldest). Then (c) the
user's oldest mailbox, else (d) the channel's default mailbox. A brand nobody has is logged as a warning and the order
goes on at (c). Without a brand: (c), then (d). Else none — the thread then sends through the channel SMTP entry, as before mailboxes existed.
`subject_label` is what the thread is about in the caller's words (leads: the company name): a non-empty value is
stored on `Thread.subject_label` (a later non-empty one replaces it, a blank one keeps it) so screens never show the
opaque `subject_ref`; `compose()` takes it the same way.

## One-off messages

`services/compose_service.compose(*, channel_idx, recipient, subject, body_text, subject_ref, author,
mailbox_user_id=None, thread=None, in_reply_to=None) -> Message` — one message a person wrote by hand: no template, no
AI, no placeholder rendering. Communicator exposes no API for it; the calling module does (leads: the company card).
Fixed order:

1. **Text** — subject 1–255 characters, body 1–`COMMUNICATOR_COMPOSE_MAX_CHARS` (20 000), else `ComposeError`;
   a given thread of another channel, subject or recipient, or a reply of another thread → `ThreadMismatchError`.
   Nothing is created.
2. **Can mail** — as in `communicate()`: a refusal → a `suppressed` message, no footer needed.
3. **Legal footer** — `recipient.legal_footer` blank → `LegalFooterRequiredError`, nothing created. The preflight
   asks again at delivery (a message without a template version always needs one).
4. **Thread** — the given thread (or the thread of `in_reply_to`), else the newest **open or replied** thread of
   (channel, `subject_ref`, email), else a new one; a closed thread is never reused. A replied thread is open again.
5. **Message** — `approved` by its author (`reviewed_by`, `created_by`, `edited_by_human`, `composed`), `body_text` as written
   (the mail builder escapes it into paragraphs; no HTML from the caller), `scheduled_at` = the channel's now. Mode,
   policy window, caps, mailbox hold and the delivery checks apply as to any message; `message_approved` fires on
   commit.

Writing by hand ends the automation of the thread: its sequence (running or paused) stops with reason `manual`, and a
delivered message without a template version never arms, re-arms or autostarts a sequence. A follow-up of a sequence
started again later takes its context and legal footer from the newest outbound message **with** a template version.
With `in_reply_to` the mail answers that reply: `In-Reply-To` is the reply's inbound Message-ID and `References` ends
with it (`Message.in_reply_to`). `Message.composed` marks the message as written by hand, so a timeline entry and a
conversation's draft say so (`composed`) without asking the caller.

## Mailboxes

A channel has any number of `Mailbox` rows. Each is one From address (`address`, `display_name`, `cc_addresses` and
`bcc_addresses` copied on every mail, a `signature_html` after the body, a `brand` slug) with its own SMTP login
(`smtp_*`, `send_enabled`), its own IMAP login (`imap_*`, `receive_enabled`, cursor `last_uid` / `uidvalidity`), its
own daily cap with an optional warm-up and its own pause. `user` (a staff member, any number of mailboxes per user)
makes a person's mail leave from their mailbox — the one of the caller's brand, else the user's oldest; `is_default` (one per channel) serves
everyone else and brands without an owner's mailbox. `auth_method` is `password`, the only method; the
logins sit behind `mailbox_service.smtp_connection` and `imap_login`, so another method is one more branch there.

| State | When | Sending |
|---|---|---|
| `paused` | `paused_at` set — by a person or by the health policy | its mail waits (`deferred`) |
| `needs_login` | sending without an SMTP host or password, SMTP refused the login (`smtp_login_failed_at`), or receiving without an IMAP host or password | its mail waits; one `high` alert per mailbox and day |
| `disabled` | neither sending nor receiving | its mail waits |
| `active` | none of the above | sends |

A mailbox that cannot send holds its own mail only; the other mailboxes of the channel keep sending. Approval of a
draft whose mailbox cannot send is refused (preflight). Passwords are encrypted (`EncryptedTextField`) and never
returned, logged or notified. A stored password the current `SECRET_KEY` cannot decrypt reads as empty: every write
names its columns and writes a password column only when a new password is sent, so an unrelated save never wipes
the stored ciphertext; the mailbox shows `needs_login` until a password is set again. A stored password is bound
to the login it was entered for: a change of host, port, user or security mode of that side needs its password in
the same write (`mailbox_service.stale_passwords`), so a password never goes to a server it was not typed for.

**Health.** `HealthPolicy` (one per channel, off by default; window 168 h, sample 50, hard bounces 2 %, opt-outs
3 %, complaints 0.1 % of sent) is judged by `health_service.evaluate` at the start of every send run of a live
channel. Counts are per mailbox by `Thread.mailbox`: sent (every delivery, `would_send` included), hard and soft bounces, complaints, replies and opt-outs
(confirmed opt-outs and unsubscribe links, on the mailbox of the address's newest sent mail). A mailbox with at least
`min_sample` sent mails over a limit is paused, `MailboxPauseLog` records the measured rates and a `high` alert goes
out. Only a person resumes it (`resume/`, logged); the policy then counts events after the resume only.
A mailbox row's `sent_today` counts its deliveries of the channel's current day the same way; the cap is enforced with
the reservation counter of `counter_service`, which is not shown. The `24h` and `7d` windows roll back from the
report's `now`, while `sent_today` starts at 00:00 of the channel day (`today_since`, in the channel `timezone`): late
in the day the two agree, early in the morning `24h` still holds most of yesterday.

## Message lifecycle

`Message` is one version of one outbound mail. `status` is written only by `services/message_service`,
as a compare-and-set against `MESSAGE_STATUS_TRANSITIONS` (`enums.py`):

```
draft ─┬─> review_required ─┬─> approved ─┬─> scheduled ─> sending ─┬─> sent ─(DSN)─> failed | scheduled
       │                    ├─> rejected  └─> sending               ├─> failed | suppressed | would_send | skipped
       │                    └─> superseded                          └─> scheduled (4xx retry)
       └─> approved | failed | rejected | superseded
```

`failed`, `suppressed`, `would_send`, `rejected`, `superseded` and `skipped` are terminal — with one exit: a
first-version AI draft that failed transiently (toolbox unreachable, timeout, 5xx) goes back to `review_required`
when the beat `retry_failed_drafts` succeeds (`message_service.recover_draft`, outside the transition table).
`failure_code` says why (`no_template`, `render`, `budget`, `schema`, `model`, `upstream`, `smtp`,
`bounce`, `send_outcome_unknown`, `legal_footer`); `failure_detail` holds the error class, codes and field names —
never the prompt.

**Toolbox switched off.** With `AI_TOOLBOX_ENABLED = False` an AI template is refused before anything is written:
`communicate()` and `review_service.rewrite()` raise `ToolboxDisabledError` — no thread, no message, no version, no
alert, no rewrite counted. Suppression, the missing-template failure and the legal-footer check run first, and static
templates work as before. A due AI follow-up keeps its step and due date and is created by the first
`schedule_follow_ups` run after the switch is turned on. A toolbox that is enabled but not configured still yields a
`failed` draft with an alert.

## Review

| Action | Effect |
|---|---|
| accept | preflight first (refused with `ReviewError` on a problem), then `approved`, reviewer + time, `scheduled_at` = next policy slot (empty without a policy), `message_approved` (C-07) |
| rewrite (notes) | AI drafts only: new version with the notes appended to the user prompt, previous → `superseded`; a toolbox failure creates a `failed` version and keeps the reviewed one in the queue; automated rewrites capped by `COMMUNICATOR_AUTOMATED_REWRITE_LIMIT`, failures count (C-08) |
| edit | new version `edited_by_human`, previous → `superseded`, no toolbox call (C-09) |
| skip (reason, note) | `rejected` with a reason code (`RejectReason`: off_tone, wrong_facts, wrong_person, not_a_fit, duplicate, other — `other` needs a note) in `reject_reason` and the note in `review_notes`; `message_skipped` carries both; a rejected follow-up re-arms its sequence; on the timeline at the moment of the skip, with the reviewer and the reason |
| withdraw (channel, email, reason) | every draft to the address waiting for review → `rejected` with the reason and no reviewer, stamped `reviewed_at`; no sequence re-armed. A confirmed opt-out calls it ("the recipient opted out"); so does the owner of a subject that may no longer mail a recipient |
| skip company | skip + `company_skipped(subject_ref, reason, note)` for the caller to stop the whole subject |
| escalate (target, note) | the draft stays `review_required`; an `Escalation` row (by, to, note, time) and `Message.escalation` points at it: the draft leaves every review queue but the target's and the target is notified. Again = re-target |

**Preflight.** `preflight_service.problem(message) -> (failure_code, detail) | None` runs at accept and again in the
delivery, before the claim. Today it checks the legal footer: required when the message's template requires one —
also a template that started to require it after the draft was made — **and for every message without a template
version**; a blank `legal_footer` then refuses the accept and fails the delivery with `failed/legal_footer`. Then
the mailbox (paused, disabled, needs a login → `mailbox`), then the recipient (`recipient`): `can_mail` refuses the
address ("the recipient opted out or is on the do-not-contact list", "the recipient's address is not valid"), else the
signal `recipient_check(sender=Message, message=...)` asks the owner of the thread's subject — the first sentence a
receiver returns is the detail. This module knows no companies; the owner answers through the signal. At delivery a
suppressed address still ends the message `suppressed` (checked first); an owner's refusal ends it
`failed/recipient`. The single approval, the bulk answer's `failed` and the approval row's `blocker` carry the same
sentence.

**Approval inbox.** `approval_service` lists the `review_required` outbound messages of every channel (filters
channel, template key, search, minimum age; counts per channel; each row with the preflight `blocker`) and
approves or rejects up to `COMMUNICATOR_BULK_APPROVAL_MAX` (100) ids at once through `review_service.accept` /
`skip`, each id on its own — a refused or vanished id lands in `failed` and never blocks the others. Every bulk call
writes a `BulkApprovalLog` (user, action, reason, ids, done, failed) — unless it changed and refused nothing.

**Daily quota of automated first drafts** (S14). `Channel.draft_quota_percent` (default 125, 0–500; 0 = none) sets
how many automated first drafts a day the drafting caller may write: `floor(cap × percent / 100)`, where `cap` is
today's sending cap — the policy's `daily_cap`, lowered to the sum of today's `effective_cap` of the mailboxes that
can send now (`send_hold` None: not paused, disabled or needing a login) when such a default mailbox exists and every
such mailbox has a cap (then every new thread sends from a capped mailbox); 0 without a send policy (nothing would be sent). On a channel-local day that is
not an open sending day (`policy_service.is_business_day`: a closed period, and with `business_days_only` a weekend or
a holiday of the channel country) the quota is 0 and `open_day` false, so drafts do not pile up in review while
nothing leaves; `cap` still reports the day's sending cap. An automated first draft is an outbound message its caller marked `automated`
(`communicate(automated=True)`: leads passes it for rule and rotation drafts, never for a person's draft from a
template), version 1, without `sequence_step` and not `suppressed`, created on the channel-local day of the channel
clock (failed drafts count: the toolbox was asked). `created_at` is wall clock; the day's bounds move by the channel
clock's offset (`clock_service.offset_for`, zero outside a development clock override), so a moved test clock counts
the drafts written while it stands there. `draft_quota_service.remaining_today(channel_idx) -> int` and `quota_status(channel_idx) ->
{cap, open_day, percent, quota, used, remaining}` are public for other modules; leads asks before each rule draft and keeps
the rest waiting. Communicator itself never refuses a draft over the quota: hand-written mail, follow-ups and
`communicate()` calls of other callers are not limited.

**Review activity per person and day** (F13). `review_stats_service.per_person_day(channel_idx, date_from, date_to)
-> dict[(user_id, date), {accepted, edited, rejected, escalated}]`, days inclusive and read in the channel timezone,
four aggregate queries. `accepted` = drafts whose `reviewed_at` is on the day, `reviewed_by` the person, status not
`rejected`; `edited` = versions the person wrote in review (`edited_by_human`, `created_by`) created that day;
`rejected` = drafts rejected by the person that day (skip, skip company, bulk; a withdrawal has no reviewer and does
not count); `escalated` = `Escalation` rows by the person that day. Hand-written (`composed`) messages never count.
A message keeps only its last review, so the counts read the current state; an edited version later accepted by the
same person counts once in each column.

**Escalation.** A reviewer who doubts a draft hands it to another person with a note (`escalation_service.escalate`):
to a named user, or to the channel's default `Channel.escalation_target`. A target is an active staff person (not an
access application's service user) who may act on the review queue — with django_access enforcing, holding
`communicator.review:write`, the permission of the review actions. The escalation is a row (`Escalation`: message,
escalated by, escalated to, note, created at) that is never changed; `Message.escalation` is the open one. The review
list, `review/next/` and the approval inbox leave escalated drafts out by default (`escalated=none`); `escalated=me`
is the target's queue, `only` and `all` the overview; the filter applies to drafts in review only (a failed or
superseded version inherits the link and is listed by its status as any other). An escalation whose target was
deleted, deactivated or may no longer review is orphaned: its draft counts as not escalated (`escalation_service.
live_target_ids`), so it is back in the default queue and in bulk, and the channel default is reported as null.
The target accepts, edits, rewrites or rejects as usual: accept and reject (`message_service.transition` to
`approved` / `rejected`, so bulk and withdraw too) clear `Message.escalation`, an edit or rewrite carries it to the new
version. Any reviewer may still accept or reject an escalated draft one by one; bulk refuses it (`escalated`) unless
the caller is its target. The target gets one personal notification per escalation through django_notifications
(`recipient_user_id`, role `communicator_review`, `subject_ref` `communicator.Message:<id>`, severity `medium`) on
commit; its title holds the draft id, the template key and the escalation id and no personal data, its body is empty
(notifications has no erase path; the note is read on the draft). A missing notifications channel loses it with an
ERROR log, never the escalation. The thread timeline lists every escalation (`kind=escalation`, `direction` `""`):
the journal.

## Sending

One path: beat `send_due` → `send_service.run_send_due` → `delivery_service.deliver`. Only channels
with a `SendPolicy` are visited.

**Due** = outbound `approved`/`scheduled` with `scheduled_at` empty or reached on the channel clock.
"Send now" only moves `scheduled_at` to now; mode, policy and cap still apply (C-31).

**Forced send** (S13). One queue and the caps hold for all mail; the single exception is a hand-written message
(`composed`) forced by its author — anyone else needs `communicator.settings:write` (with django_access enforcing;
otherwise a superuser) — (`send_service.force_send(message, *, user)`, `send-now/` with `force: true`). A soft-bounced
message whose retry is still ahead cannot be forced (`RetryWaitError`). Forcing stamps
`forced_at` (channel clock) and `forced_by` are stamped, `scheduled_at` moves to now, and the next run delivers it
regardless of the window, closed days, `business_days_only`, the run budget (spread) and the daily caps of channel and
mailbox (warm-up included). Its place is still reserved — without a cap — so it counts in `sent_today` and the
mailbox's day and leaves that much less for the queue. It never uses up the run's budget. Mode (dry_run / sandbox /
the live gate), the mailbox hold (paused, disabled, needs login), suppression, preflight and send-once apply as to any
message. An automated draft, accepted or not, cannot be forced (`ForceNotAllowedError`). The thread timeline shows
it as an entry `kind=forced` (who, when). Rejected alternative: hand-written mail always bypassing the queue — it
would hide a mailbox's real daily volume during warm-up.

**Policy** (`SendPolicy` + `SendWindow` + `ClosedPeriod`, in the channel timezone): open days only — never a day of
a closed period (`start_date`–`end_date`, both inclusive, a holiday break), and with `business_days_only` neither
weekends nor `holidays` of the channel country — hour windows (start inclusive, end exclusive), a daily cap in
Redis per channel day (C-16, C-17). With `spread` the cap is released as a running quota across the
day's beat runs: `floor(daily_cap × runs elapsed / runs today) − sent today`. Each delivery reserves
its place (`INCR`, `DECR` when over) before it is attempted, so overlapping runs cannot exceed the cap.
A soft-bounce retry takes no new place. A thread with a mailbox also reserves a place under the mailbox's
`effective_cap(mailbox, day)`: `daily_cap`, or with a warm-up `warmup_start_cap + warmup_step × days since
warmup_started_on` (calendar days), never above `daily_cap`; no `daily_cap` = only the channel cap. Redis key
`communicator:mailbox:<mailbox id>:<channel day>`; a place that did not end in `sent` is given back.

**Modes** (C-13, C-14, C-15):

| Mode | Where the mail goes | Status |
|---|---|---|
| `dry_run` | nowhere | `would_send` |
| `sandbox` | `sandbox_mailbox`, `X-Original-To: <recipient>`, subject prefixed `[SANDBOX] ` | `sent` |
| `live` | the recipient — only while `ENVIRONMENT == "production"` **and** `live_enabled` **and** `mode == live` | `sent`; otherwise the message waits and a `critical` alert goes out once per channel day |

No setting relaxes the live gate. It is checked per message on the channel re-read with the claim; a
mode or sandbox mailbox changed between mail build and claim, or a mailbox paused or disabled meanwhile, defers the
message.

**Send-once** (C-18): suppression, follow-up blocker and the mail are checked and built first; the claim
`approved|scheduled → sending` commits on its own; SMTP runs outside any transaction; a second short
transaction records the outcome. A `sending` row older than `COMMUNICATOR_SENDING_STALE_MINUTES` is
never re-sent — it becomes `failed/send_outcome_unknown` for a human. At most once beats at least once.

**Mail** (C-32): multipart/alternative, footer after `-- `, `Message-ID:
<communicator-<id>-<hex8>@<from domain>>`, `In-Reply-To`/`References` from the thread's earlier sent
messages. With a mailbox: From `display_name <address>`, CC `cc_addresses`, BCC `bcc_addresses` (envelope only,
never a header; a sandbox sends to neither and names them in `X-Original-Cc` / `X-Original-Bcc`; the copies go in a separate SMTP transaction after the recipient's delivery succeeded, a failed copy is only logged), the mailbox's
signature and its SMTP login. Both parts run body → signature → footer → unsubscribe link. Without one: From `DEFAULT_FROM_EMAIL` and the SMTP connection of
`EMAIL_SMTP_CONFIGURATION_CHANNELS[<channel idx>]` (django_email). A missing or refused login is an outcome of that
message, not of the run: it waits and the run goes on with the others; a channel without its SMTP entry likewise
(`SMTP not configured`, once a day).

**Footer.** One HTML footer per (channel, language, brand) — `MailFooter`, `footers/<language>/?brand=` — is the layout around
the legal text: signature, logo, company data, links. It carries `{{ legal }}` exactly once, as text (never inside an attribute); the caller's
`legal_footer` (leads: the agreements clause set of the legal basis) replaces it as escaped paragraphs. Saved HTML
is sanitised to an allowlist (a, img, p, br, strong, em, span, div, table family; text, colour, size and spacing
styles without `url(`/`expression(` values; http/https/mailto/tel links). At send, `mail_builder` picks the
footer of the body's language (its template version's; the thread language without one) and the thread mailbox's
brand: (language, brand) → (language, no brand) → (channel default language, brand) → (channel default language,
no brand) → none — the legal text then goes out alone, as before footers existed. The text
part is the footer converted: blocks become lines, links `text <url>`, images dropped. The sent message stores the
rendered footer in `footer_html`, so a later footer edit never rewrites sent mail.

**One-click unsubscribe.** With `COMMUNICATOR_UNSUBSCRIBE_BASE_URL` set every mail carries `List-Unsubscribe: <url>`
and `List-Unsubscribe-Post: List-Unsubscribe=One-Click` (RFC 8058) and a link in the text and HTML parts: at the
footer's `{{ unsubscribe }}` (optional, once, as text), else in a small grey paragraph after the footer; labelled with
the footer's `unsubscribe_label`, else the default of the body language (pl "Nie chcę otrzymywać kolejnych
wiadomości", else "I don't want to receive further messages"). Without the setting the placeholder is removed. `List-Unsubscribe` is written as one unfolded line —
Python's SMTP policy would otherwise turn the long URL into RFC 2047 encoded words no mail client reads; every other
header is written as before. The URL carries a `django.core.signing` token over `{c: channel idx, e: address}` with
its own salt and no expiry. The public route shows a confirmation page on GET; a POST suppresses the address on the
channel (reason `unsubscribe link`), stops every sequence of the address in the channel (`optout`), sends
`optout_confirmed` once per `subject_ref` and records the agreements objection. An address already suppressed for
another reason (bounce, manual) takes the reason `unsubscribe link` and gets the same steps; a second POST changes
nothing. Our own unsubscribe line quoted back in a reply is ignored by the opt-out phrase match.
Empty base URL = no headers, no link.

**Provider sending limit.** A refusal naming the sender's daily sending limit (enhanced status `5.4.5`, "daily sending
limit", Gmail's "Daily user sending limit exceeded") is about the mailbox, not the recipient, whatever its code
(`delivery_service.is_send_limit`): the message goes back to `scheduled` for 00:00 of the next channel day without an
attempt counted, nobody is suppressed, and the thread's mailbox is paused (trigger `send_limit`, logged, `high`
alert; a person resumes it); without a mailbox the channel gets one `SMTP daily sending limit reached` alert a day.

**SMTP errors** (C-19): 5xx → `failed/smtp`; the recipient is suppressed only in `live` and only when
RCPT was refused (550/551/553/554), followed by `message_bounced(hard=True)`. Sender or data refusals suppress nobody and raise a `high` alert.
4xx / transport errors → `scheduled` for the next run, `failed/smtp` at `COMMUNICATOR_SMTP_MAX_ATTEMPTS`.

## Sequences

`Sequence(channel, key)` → `SequenceStep(number, days_after_previous, template_key)` + `TextPool`
texts. `ThreadSequenceState` tracks a thread's step and next due date. Beat `schedule_follow_ups`
creates the next follow-up through `communicate(requires_review=False)` with the previous context and
`body` = a random pool text not yet used in the thread; once the pool is exhausted, any text with a
warning (C-27). Inactive texts are never picked. A text no thread used can be deleted; removing a used one
only deactivates it — deleting would cascade away the usage and a thread could get the same text twice.
Follow-ups ride the same send path, policy and cap (C-28).

The next due date counts `days_after_previous` **open days** of the policy from the delivery
(`policy_service.add_open_days`, same wall-clock time; calendar days without a policy): a 3-day follow-up after a Friday mail is due on
Wednesday. A follow-up is created only on an open day: one due in a closed period is created on the first open day
after it, and the mail itself waits for an open window like any other. Before it is created, the owner of the subject
is asked (`follow_up_requested`); a veto (a returned reason) creates nothing and stops the sequence (`blocked`); a
receiver that raises postpones the follow-up to the next tick. Terminal outcomes go through
`sequence_service.on_follow_up_finished`: delivered → next due date or `finished`
(`sequence_finished`); failed / suppressed → stopped; rejected / skipped → re-armed from the last
delivery. A reply stops or pauses the sequence by the plan of its class; a suspected opt-out pauses it.

A hand-written message (`compose()`) stops the thread's sequence with reason `manual`; see § One-off messages.

**Autostart.** A sequence with `autostart` (at most one per channel, a partial unique constraint) starts by itself:
the first delivered message of an open thread that never had a sequence state starts the channel's active
autostart sequence, armed from that delivery — only when the message was rendered from a template
(`template_version` set). A thread that ever had a state (running, paused, stopped, finished) is never restarted, and
a hand-written message never starts one.

## Inbound

Beat `poll_inbox` reads each `Mailbox` with `receive_enabled` read-only (`EXAMINE`, UID cursor, UIDVALIDITY
tracked per mailbox; each mailbox fails and is announced on its own) and hands each mail to `inbound_service.ingest`, in fixed order:

1. **Duplicate** inbound Message-ID in the channel → the existing `Reply` (C-26). Our own outbound
   Message-ID (the sandbox copy) → dropped.
2. **DSN** (top-level `multipart/report; report-type=delivery-status` only): `5.x.x` → `bounce_hard`,
   message `failed/bounce`, recipient suppressed in `live` only (then `message_bounced(hard=True)`), sequence
   stopped, `low` alert (C-24);
   `4.x.x` → `bounce_soft`, one retry after `COMMUNICATOR_SOFT_BOUNCE_RETRY_H`, a second →
   `failed/bounce` (C-25). A `Final-Recipient` other than the thread recipient is dropped as forged.
   **Complaint** (with `COMMUNICATOR_COMPLAINT_FEEDBACK` only): an ARF report (`multipart/report;
   report-type=feedback-report`) of type `abuse` or `fraud` for one of our messages → `Reply(kind=complaint,
   matched_by=feedback)`; the message status stays. On a live channel the recipient is suppressed (reason
   `complaint`), the sequence stops (`complaint`), a `high` alert goes out and `message_bounced(hard=True,
   reason="complaint")` follows. A sandbox or dry-run complaint is stored only — it says nothing about the real
   recipient. Another feedback type is dropped; `Original-Rcpt-To` is not compared (feedback loops redact it, our
   Message-ID names the recipient).
3. **Thread match** — our Message-ID in `In-Reply-To`/`References` (`header`, C-20), else the newest open
   thread of the sender whose last outbound predates the mail (`sender`, C-21); no match → dropped.
4. **Autoresponder** headers or subject patterns → `auto`, nothing else (C-22).
5. **Class** (only with an active reply class profile and the toolbox enabled, see Reply classes) — one toolbox
   call, outside any transaction; every write that follows is one transaction.
6. **Opt-out** → `suspected_optout`, sequence paused, thread `replied`, `medium` alert — no suppression until a
   human confirms (C-23). The class `unsubscribe` always is one; without a usable class (or `unclear`) the opt-out
   phrase of the recipient language above the quote decides; a confident other class with a phrase hit is one too,
   except `not_interested`, whose refusal wins over the phrase. Phrase matching runs on folded text (lower case, no
   diacritics, `ł` → `l`, any other run of characters → one space), so a phrase is a stem: "rezygnuj" covers
   "Rezygnujemy", "prosze nie pisac" covers "Proszę nie pisać".
7. **Reply** → thread `replied`, `Message.replied_at`, the plan of the class (sequence, review flag), then after
   the commit `reply_received` and the alert. Without a class: sequence stopped, `high` alert.

Alerts of a reply carry words, never a raw value: `Reply from <sender> — <class words>` (`reply_type_label`:
`not_now` → "Not now" …), `Reply from <sender> — Needs review` without a class but flagged for a person,
`Reply from <sender>` without either, `Reply from <sender> — Possible opt-out` for a suspected opt-out (every
title starts with `Reply from`). One helper builds every
reply title, `reply_plan_service.reply_title(sender, reply)`; leads titles its alert with it too. One bell entry per reply: `reply_received` goes out with `send_robust`, and a receiver that raised its own
alert for the reply (leads, with the company name) returns `REPLY_ALERTED` (`django_communicator.signals`);
communicator's own alert goes out only when no receiver did — a thread nobody listens to, or a receiver that failed.

Confirm opt-out → suppression of the thread recipient (note "Confirmed from a reply"), sequence `optout`, `optout_confirmed`, and a
`django_agreements` objection when installed (retried by task `record_objection`). Dismiss → kind
`reply`, sequence stays paused until `threads/<id>/resume-sequence/`.

### Reply classes

A human reply may get one of seven classes: `interested`, `not_now`, `not_interested`, `out_of_office`,
`wrong_person`, `unsubscribe`, `unclear`. The class is advice. It runs only when the channel has an active
`ReplyClassProfile` (prompt, model, `min_confidence` 0.7, `max_chars` 3000) and the toolbox is enabled; a
starting prompt ships in `fixtures/reply_class_profile.json` (the body of `PUT reply-classes/profile/`), never in
code. One completion per reply, temperature 0, a closed JSON schema (`intent`, `confidence`, `return_date`); the
reply's own text (quote removed, cut to `max_chars`) reaches the model only as data inside `<reply>…</reply>`.
Below `min_confidence` the class is `unclear` (confidence kept); `return_date` is kept only for `out_of_office`,
after today and at most a year away. Any failure — no profile, toolbox off, transport error, output outside the
schema — gives no class, and the reply is handled exactly as without classes. Stored on `Reply`: `intent` (blank
= none), `intent_confidence`, `intent_source` (`toolbox`), `intent_return_date`, `needs_review`, `plan_applied`.

The plan of a class (`ReplyClassPlan(channel, intent)`, no row = the default):

| Class | Sequence | Alert | Needs review |
|---|---|---|---|
| `interested` | stop | high | no |
| `not_now` | pause | medium | no |
| `not_interested` | stop | medium | no |
| `out_of_office` | pause_until_return | low | no |
| `wrong_person` | stop | medium | yes |
| `unsubscribe` | pause (the suspected opt-out path, always) | medium | yes |
| `unclear` | stop | high | yes |
| no class | stop | high | no |

`pause_until_return` (only for `out_of_office`): with a return date the sequence resumes the day after it at 00:00
in the channel timezone (`ThreadSequenceState.resume_at`, beat `resume_paused_sequences`, hourly), when it is still
paused, the thread is not closed, no suspected opt-out waits for a person and the address may be mailed; any
newer reply drops `resume_at`. Without a date
it is a plain pause. `plan_applied` is the snapshot of what ran (`sequence`, `notify`, `needs_review`,
`is_default`, `resume_at`); `reply_received` receivers read `reply.intent`, `reply.intent_return_date`,
`reply.needs_review` and `reply.plan_applied["notify"]`. Nothing here suppresses, reminds or moves a stage — no
plan can confirm an opt-out.

**Referral request.** A human `wrong_person` reply (not a suspected opt-out) gets one draft answer per thread asking
who the right person is (`referral_service`, after the commit and after `reply_received`, so a receiver that
withdraws the drafts to a wrong person runs first). A fixed text in the thread's language (Polish, else English), no
template and no AI, `review_required` like every draft, `in_reply_to` the reply, the legal footer of the thread's last
outbound message, and `Message.referral_request = True` — the flag the owner of the subject reads in
`recipient_check` to let the answer reach a contact it flagged as the wrong person. `COMMUNICATOR_REFERRAL_REQUEST =
False` turns it off. A failure is logged and never breaks the poll.

Unreadable mail (oversized, unparseable, data error) is recorded in `InboundQuarantine` (no body) and
the cursor moves on; transient failures leave the cursor for the next beat. Mail is never deleted or
flagged.

## Suppression and GDPR

`Suppression` is the one do-not-contact store. A row is a channel row or a global row (`channel = NULL`,
every channel). Kind `email_token` is always global: the token is `utils/emails.anonymised_address` of an erased
or retention-anonymised address; the plain address is never kept, and a token address itself is always
suppressed. Kinds `email` and `domain` (registrable domain) follow `COMMUNICATOR_SUPPRESSION_SCOPE`: `channel`
(default) writes channel rows, `install` global rows. The scope is an install fact, never a per-channel switch;
the reader honours global rows under both settings, so a row written under `install` keeps protecting after a
switch back, and switching never rewrites rows (`manage.py communicator_suppressions --to-install` copies channel
rows to global ones). `source` says what wrote the row (`manual`, `optout_confirmed`, `unsubscribe_link`,
`bounce`, `complaint`, `erased`); `reason` is a free note.

`AddressStatus` (one row per address, install-wide) is what is known about an address: `unknown`, `valid`,
`risky` or `invalid`, a reason code and `verified_at`. Only `invalid` blocks. A hard bounce on a live channel (a
hard DSN, an SMTP 550/551/553/554 on RCPT) writes `invalid / hard_bounce`, final; a sandbox or dry-run bounce
writes nothing. Verification (`address_service.verify`, off until `COMMUNICATOR_VERIFY_ENABLED`): syntax →
disposable domain (`COMMUNICATOR_DISPOSABLE_DOMAINS`) → DNS: no domain `domain_not_found`, null MX `null_mx`, MX
`mx_ok` (`valid`), no MX but A/AAAA `no_mx_address_fallback` (`risky`), nothing `no_mail_server`, a failed lookup
`dns_error` (`unknown`). Never an SMTP probe or an external API. `suppression_service.can_mail(channel, email)`
answers `address_invalid`, `suppressed` or None in at most two queries; `can_mail_many(channel, emails)` gives the
same answer for every address of a list in two queries (a page of contacts); `explain(channel, email)` adds the rows.

With django_leads installed, `contact_anonymised(email_hash, anonymised_email, subject_ref)` suppresses
the token globally and rewrites that subject's thread recipients and the subject's own reply senders.
Both drop the address status row. `gdpr.py` exports and erases a subject's threads, messages, replies,
suppressions and address status; erase scrubs
subjects, bodies, footers (`legal_footer`, `footer_html`), prompts and render contexts. A colleague's reply in the same thread is not
the subject's data.

## Signals

All sent on commit (`signals/__init__.py`): `message_approved`, `company_skipped`, `message_sent`,
`sequence_finished`, `reply_received` (`send_robust`; a receiver that alerted answers `REPLY_ALERTED`), `optout_confirmed`, `message_bounced(message, hard, reason="")` — a hard DSN,
an SMTP 5xx recipient refusal or a complaint (`reason="complaint"`), live channels only.

Synchronous, answered by the owner of the thread's `subject_ref`: `draft_retry_requested(message)` (a reason code
blocks the retry of a failed draft), `recipient_check(message)` (a readable sentence refuses the recipient at
approval, in the approval list and at delivery; None accepts) and `follow_up_requested(thread, step)` (sent with
`sender=Thread` before a sequence follow-up is created, `send_robust` in a savepoint; only a returned non-empty string
vetoes it: no follow-up, the sequence stops with reason `blocked`; None or "" allows it; a receiver that raises means
"not now": logged, nothing changes, the next tick asks again).
