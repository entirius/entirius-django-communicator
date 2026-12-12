# Changelog

## 0.6.0 — 2026-12-12

### Added

- **Veto of a follow-up by the owner of the subject.** New synchronous signal
  `follow_up_requested(sender=Thread, thread=..., step=<SequenceStep>)`, sent before a sequence follow-up is created.
  A receiver that returns a non-empty reason vetoes it: no follow-up is created and the thread's sequence stops with
  the new stop reason `blocked` (`SequenceStopReason.BLOCKED`); the reason is logged. None or "" allows it; only a
  returned string vetoes. Sent with `send_robust` in a savepoint: a receiver that raises means "not now" (logged; no
  follow-up, no stop, no step advance; the next tick asks again). Migration `0029_sequence_stop_blocked` (choices
  only).
- **Closed days of sending.** New model `ClosedPeriod` (`start_date`, `end_date`, both inclusive, `label`) on the
  send policy, migration `0030_closed_periods`. A closed day is never a business day, whatever `business_days_only`
  says: nothing is sent (approved mail waits for the first open window after the period, as for a weekend) and no
  follow-up is created (a due follow-up is created on the first open day after it). Admin API (area
  `communicator.settings`): `GET/POST policy/closed-periods/`, `GET/PUT/DELETE policy/closed-periods/<id>/`;
  `GET/PUT policy/` answers `closed_periods` (PUT keeps them). Django admin: an inline on the send policy.
- **Escalating a draft in review.** `POST review/<id>/escalate/` (`{to_user_id?, note}`, same permission as the other
  review actions) hands a `review_required` draft to another reviewer with a note; omitted `to_user_id` = the
  channel's new default `Channel.escalation_target` (`GET/PATCH channel/` field `escalation_target_id`, answer also
  `escalation_target`). The target must be active staff who may review (with django_access enforcing:
  `communicator.review:write`), never the escalator (400 on `to_user_id`). New model `Escalation` (by, to, note,
  time; the journal, never changed) and `Message.escalation` (the open one), migration `0031_escalations`. The draft
  leaves every review queue but the target's: `review/`, `review/next/` and `approvals/` take
  `escalated=none|only|me|all` (default `none`); messages and approval rows carry `escalation`. Accept and reject
  (also bulk approval and withdraw) close the escalation, an edit or rewrite keeps it on the new version, escalating
  again re-targets. The `escalated` filter applies to `review_required` only; an escalation whose target was deleted,
  deactivated or may no longer review is orphaned and its draft is back in the default queue. Bulk approval refuses a
  draft escalated to someone else (`failed[id] = "escalated"`); a single accept or skip by any reviewer stays allowed.
  The target gets a personal notification per escalation (django_notifications `recipient_user_id`, role
  `communicator_review`, `subject_ref` `communicator.Message:<id>`, title `Draft #<id> (<template key>) escalated to
  you, escalation #<n>`: no personal data, no note in the body). The thread timeline shows each escalation
  (`kind=escalation`, `direction` `""`, with `escalated_by`, `escalated_to`, `escalation_note`).
  `GET review/escalation-targets/?search=` lists who can take one and the channel default (`default_id` null when
  that person can no longer take escalated drafts).
- **Results per template version.** New public service `results_service.summarize(messages, *, date_from=None,
  date_to=None, zone=None) -> list[VersionResult]` (days read in `zone`, the server time zone without one; the admin
  endpoints pass the channel's) (and `total(results) -> Counts`) for other modules: per template version,
  sent (delivered), human replies by class and the reply rate, drafts rejected or skipped by a reviewer with their
  reasons, hard bounces and suspected opt-outs; hand-written messages left out, follow-ups under their step's
  template; the send day dates sent and replies, the review day rejects; three queries. Admin API (area
  `communicator.content`): `GET templates/<id>/results/?date_from=&date_to=` and `GET results/?date_from=&date_to=`.
- **Preview on unsaved template content (prompt workbench).** `preview_service.generate_preview(template, context, *,
  version_fields=None)` drafts on unsaved `subject` / `body` / `json_schema` / `model` over the current version,
  validated as a save would, and saves nothing. `POST templates/<id>/test-generate/` takes the same content as an
  optional `version` object (backwards compatible) and answers `cost` (the toolbox's, null when none) next to
  `usage`; refused content is a 400 on `version` / `version.<field>`.
- **Send now, outside the queue.** `POST messages/<id>/send-now/` takes an optional body `{force: bool}`
  (default false = the old behaviour, same permission). `force: true` on a hand-written (`composed`) message, by its author (anyone else needs
  `communicator.settings:write`; a superuser while the access gate is off), stamps
  the new `Message.forced_at` (channel clock) and `Message.forced_by` and moves `scheduled_at` to now; the next
  `send_due` run delivers it past the sending window, closed days, the run budget and the daily caps of channel and
  mailbox (warm-up included). It still reserves its place, so it counts in the day's total and leaves less for the
  queue. Mode, the live gate, the mailbox hold, suppression and preflight still apply. Any other message answers 409
  `FORCE_NOT_ALLOWED` (`send_service.ForceNotAllowedError`, also "only the author can force"); a soft-bounced message
  whose retry is still ahead answers 409 `RETRY_WAIT` (`RetryWaitError`). Message answers carry `forced_at` and `forced_by_id`;
  the thread timeline adds an entry `kind=forced` with `forced_by` (display name). Service:
  `send_service.force_send(message, *, user)`.
- **Daily quota of automated first drafts.** New channel setting `Channel.draft_quota_percent` (default 125,
  0–500, 0 = none) through `GET/PATCH channel/`. New public service `draft_quota_service`:
  `remaining_today(channel_idx) -> int` and `quota_status(channel_idx) -> {cap, open_day, percent, quota, used,
  remaining}`; `cap` = the policy's `daily_cap`, lowered to the sum of today's mailbox caps (warm-up included) when
  every new thread sends from a capped mailbox, 0 without a policy; `quota = floor(cap × percent / 100)` on an open
  sending day, 0 on a day that is not (`open_day` false: a weekend or holiday with `business_days_only`, a closed
  period, or no send policy), so drafts do not pile up while nothing leaves; `used` = automated
  first drafts (outbound, `automated`, version 1, no `sequence_step`, not suppressed) created on the channel-local day
  of the channel clock (bounds moved by a development clock's offset); the cap sums only mailboxes that can send now
  (not paused, disabled or needing a login). Admin API (area `communicator.review`): `GET drafts/quota/`. Communicator does not
  refuse drafts itself; the drafting caller (leads) stops at 0.
- **Review activity per person and day.** New public service
  `review_stats_service.per_person_day(channel_idx, date_from, date_to) -> dict[(user_id, date), {accepted, edited,
  rejected, escalated}]`, channel-local days, four aggregate queries; definitions in `docs/concept.md` § Review.
- Migration `0032_force_send_draft_quota` (`Channel.draft_quota_percent`, `Message.forced_at`, `Message.forced_by`).
- **Reason of a rejected draft.** `skip/`, `skip-company/` and bulk reject take `reason` (a code of the new
  `GET review/reject-reasons/`: `off_tone`, `wrong_facts`, `wrong_person`, `not_a_fit`, `duplicate`, `other`; enum
  `RejectReason`) and an optional `note` (≤ 1000 chars; required with `other`, else 400). The code goes to
  `reject_reason`, the note to `review_notes`. Both stay optional; a `reason` that is not a code (older clients' free
  text) is stored as `other` with the text as the note. `message_skipped` and `company_skipped` carry `reason` and
  `note` (`company_skipped` newly); `review_service.skip` / `skip_company` and `approval_service.bulk` take `note`.
- **Provider's daily sending limit.** An SMTP refusal naming the sender's daily limit (`5.4.5`, "daily sending
  limit", Gmail's "Daily user sending limit exceeded") no longer counts as a hard bounce even with code 550: nobody
  is suppressed, the message goes back to `scheduled` for the next channel day without an attempt counted, and the
  thread's mailbox is paused (`HealthTrigger.SEND_LIMIT`, logged, `high` alert); without a mailbox the channel is
  alerted once a day.
- `communicate(..., automated=False)` and `Message.automated`: a draft of automation (a rule, a rotation). Migration
  `0033_message_automated` (field, the `send_limit` pause trigger, and a data step marking the outbound first
  versions of the last two days that are not hand-written, follow-ups or referral requests as automated, so the
  quota of the deploy day keeps counting them).
- Message answers carry `composed` and `created_by_id`; the inbox `waiting` row `composed`, `created_by_id` and
  `forced_at` (the CMS offers force only to the author).
- `clock_service.offset_for(channel)`: how far a development clock override stands from the wall clock.

### Changed

- **`days_after_previous` counts open days, not calendar days — on every channel.** A follow-up step's delay is now
  counted in open days of the channel's send policy: weekends and the channel country's holidays are skipped when
  `business_days_only` is on (the default), closed periods always; the due time keeps the wall-clock time of the
  previous delivery. A 3-day follow-up after a Friday mail is due on Wednesday, no longer on Monday; a 5-day one after
  a Monday mail is due the next Monday, no longer on Saturday. Calendar days remain only for a channel without a send
  policy (which never sends) or with `business_days_only` off and no closed period. Due dates already stored are not
  recomputed; the next arm (a delivery, a rejected follow-up, a resume) uses the new rule.
- Follow-ups are created only on an open day of the send policy (before, a due follow-up was created on a Saturday
  and waited there for Monday's window).
- `sequence_service.due_after` falls back to calendar days (with a warning) when the channel's country or timezone is
  invalid, so arming, resuming and rejecting a follow-up never fail on it; `run_follow_ups` logs and skips a thread
  whose follow-up raises anything unexpected instead of stopping the run for every channel.
- The thread timeline answers one more query (the escalations), the conversation and thread lists one more (the
  closed periods of the policy).
- `docs/openapi.yaml` regenerated (also picks up the `example-store` examples of 0.5.1).

### Fixed

- **A mail with mailbox CC/BCC left twice.** The copies went in a second SMTP transaction after the delivery, with
  the same `To` and `Cc` headers, so Gmail filed (and showed) every mail twice in Sent. The recipient and the copies
  now leave in one SMTP transaction. A refusal of the recipient at RCPT while a copy is accepted still fails the
  message (`failed`, suppression on a hard code): the send reads the refused addresses that the SMTP backend would
  otherwise drop. A refused copy is logged and changes nothing.
- Sending works on Django 6.1, which removed `EmailMessage.get_connection()`; every send raised `AttributeError` there.
- The `notifications` extra needs `entirius-django-notifications` 0.3.0: an older one has no personal notifications, so
  the notice of an escalated draft was lost.

### Upgrade

- `manage.py migrate` (`0029` to `0033`).
- **Follow-ups leave later than before**: their delay counts open days. A sequence meant in calendar days needs smaller
  numbers in `days_after_previous`.
- Automated first drafts have a daily quota, 125 % of the sending cap by default. It is enforced by the drafting module
  (django-leads 0.6.0); raise `draft_quota_percent` when reviewers want a longer queue.

## 0.5.1 — 2026-11-29

### Changed

- The OpenAPI examples of channel identifiers read `example-store`, a neutral name.

## 0.5.0 — 2026-11-29

Release as 0.5.0 (new fields, new service, changed sequence behaviour).

### Added

- **Sender settings per mailbox and brand (U20–U23, U25).** Migrations `0027_sender_settings` (fields and data) and
  `0028_sender_settings_constraints`.
  - A user may have **several mailboxes**; without a flag, the user's oldest one is the default of that user.
  - `Mailbox.brand` (slug `[a-z0-9.-]{0,32}`, blank = none) and `Mailbox.signature_html` (the footer allowlist, no
    placeholders), both in `mailboxes/` and the Django admin.
  - `Mailbox.cc_addresses` and `bcc_addresses` (each max 10, validated, lower-cased, deduplicated; PATCH replaces a
    list as a whole). BCC is an envelope recipient only, never a header; a sandbox sends to neither and names them
    in `X-Original-Cc` / `X-Original-Bcc`. The mail goes to the recipient alone; only after that delivery
    succeeded the same message goes to the CC and BCC addresses in a separate SMTP transaction, so a refused
    recipient is never hidden by an accepted copy. A failed copy is logged and never changes the message status.
  - `mailbox_service.resolve(channel, user_id, brand="")`: with a brand: the owner's sending mailbox of that brand (the
    oldest) → any sending mailbox of that brand in the channel (the channel default first, else the oldest) → the
    owner's oldest → the channel default; without one: the owner's oldest → the channel default. A brand nobody has
    is logged as a warning (brand and channel id). So a company without an owner still gets its brand's mailbox, and
    an owner without that brand's mailbox no longer sends silently from another brand when the channel has one.
    `communicate()`, `compose()` and the development endpoints `test/communicate/` (now also with
    `mailbox_user_id`) and `test/compose/` take `mailbox_brand`.
  - `MailFooter.brand` (blank = channel-wide; unique per channel, language and brand). A mail takes (its language,
    its mailbox brand) → (language, no brand) → (channel default language, brand) → (channel default language, no
    brand). `GET/PUT/DELETE footers/<language>/?brand=`; without `brand` the channel-wide footer, as before.
    `GET footers/` lists every brand; each row carries `brand` and `unsubscribe_label`.
  - `MailFooter.unsubscribe_label` (max 120, through the same PUT; blank = the default of the mail language) and the
    optional placeholder `{{ unsubscribe }}` (at most once, as text): the link goes there as
    `<a … style="color:#555555">label</a>`, else a small grey paragraph with it is appended below the footer.
    Without `COMMUNICATOR_UNSUBSCRIBE_BASE_URL` the placeholder is removed and nothing is added.
  - A soft-bounced message whose stored `footer_html` has no unsubscribe link (sent before this release) gets the
    link appended on retry, in both parts.
  - Rolling back to 0026 works after use: 0028 detaches a user's second and later mailboxes and deletes branded
    footers before the old constraints return; `docs/operations.md` lists what is lost.
  - Both parts of a mail run body → mailbox signature → footer → unsubscribe link. `footer_html` of a sent message
    now includes the link (the footer as it went out).

- **Sending health names its clock (U15).** `GET health/` carries `timezone` (the channel's), `now` (when it was
  counted; the `24h` and `7d` windows roll back from here) and `today_since` (00:00 of the channel day, where
  `sent_today` starts). The numbers keep their meaning: the windows roll, `sent_today` is the calendar day.

- **The approval inbox names its mailboxes (U13, U14).** Each row of `GET approvals/` carries `mailbox_id` (null = the
  channel SMTP entry) and `counts.mailboxes` lists every mailbox of the filtered set — `{id, address, user_name,
  hold}`, by address — so a mailbox filter shows addresses instead of ids and a screen can say before an approval
  that a draft's mailbox is on hold (`hold`: `paused`, `disabled`, `needs_login`; null when it can send). One query
  more per list; `counts.mailboxes` ignores the `mailbox` filter itself, so the filter keeps listing every mailbox.
- **A skipped draft is announced.** New signal `message_skipped(sender=Message, message=..., subject_ref=...,
  reason="")`, sent on commit whenever a reviewer skips a draft (review queue, bulk approval, and before
  `company_skipped` on a skip of the whole subject). A draft withdrawn because nobody may send it sends none.
- **Referral request (U3).** A `wrong_person` reply gets one draft answer per thread asking who the right person is
  (`referral_service`, fixed Polish / English text, `review_required`, `in_reply_to` the reply), drafted after
  `reply_received` so receivers that withdraw drafts run first. `Message.referral_request` (migration `0026`, in
  `MessageResponse`) lets the owner of the subject pass it through `recipient_check`. Setting
  `COMMUNICATOR_REFERRAL_REQUEST` (default `True`).
- **Our mail names its sender.** A timeline entry of an outbound message carries `from_email`: the bare address it
  left or will leave from — the thread's mailbox, else the channel's sender address, from the same function as the
  From of the mail (`mail_builder.sender`). The draft of an inbox row carries it too (`draft.from_email`). No query
  per entry.
- **Do-not-contact reach per entry.** `POST suppressions/` takes `scope` (`channel` · `install` = every channel);
  without it the row follows `COMMUNICATOR_SUPPRESSION_SCOPE` as before. A duplicate is judged in the scope asked for.
- **One check for the recipient.** `preflight_service.problem` asks, after the legal footer and the mailbox, whether
  the recipient may be mailed: `can_mail` ("the recipient opted out or is on the do-not-contact list", "the
  recipient's address is not valid"), then the new synchronous signal `recipient_check(sender=Message, message=...)`,
  whose first non-empty answer (a sentence from the owner of the thread's subject) refuses. New failure code
  `recipient` (migration 0025). The single approval, the bulk answer's `failed`, the approval row's `blocker` and the
  delivery follow (an owner's refusal at delivery → `failed/recipient`; a suppressed address still ends `suppressed`).
- **Drafts nobody may send leave the queue.** `review_service.withdraw(channel, email, *, reason)`: every draft to the
  address waiting for review → `rejected` with the reason and no reviewer, no sequence re-armed. A confirmed opt-out
  withdraws with "the recipient opted out".
- **Rejected drafts on the timeline.** `rejected` is no longer hidden; a timeline entry carries `rejected_by` (the
  reviewer's display name, `""` for a withdrawn draft and every other entry) and `reject_reason`.
- **Login test `certificate`.** The mailbox login test answers `certificate` for a server certificate the host does
  not accept (SMTP and IMAP); `unreachable` stays for a server that does not answer.

- **What the screens no longer guess.** `GET conversations/?needs_review=true`: only conversations whose newest human
  reply is flagged for a person, the counts follow it (any other value → 400). A timeline entry carries `reply_id`
  (inbound entries) and `composed`; `Message.composed` (migration 0024, no backfill) is set by `compose()` and shown
  on the draft of a thread or conversation row too. The thread detail carries `subject_label` (`""` when unknown).
  `reply_plan_service.reply_title(sender, reply)` is the one reply title helper: a flagged reply without a class reads
  `Reply from <sender> — Needs review`. `suppression_service.can_mail_many(channel, emails)`: `can_mail` of a list
  of addresses in two queries.
- **Words for the screens.** `Thread.subject_label` (migration 0023): `communicate()` and `compose()` take an optional
  `subject_label` (what the thread is about, e.g. a company name); a non-empty value is stored on the thread, a blank
  one keeps it; the development views `test/communicate/` and `test/compose/` accept it. The approval row carries
  `subject_label` and `search` matches it. The pause log row carries `user_name` (full name, else username; `""` for
  an automatic pause), users joined with the page.
- **Reply alerts in words, one per reply.** `reply_plan_service.reply_type_label(intent)` gives the class words;
  titles read `Reply from <sender> — <class words>`, `Reply from <sender>` and `Reply from <sender> — Possible
  opt-out` — every title starts with `Reply from`, no bracket, no raw value. `reply_received` is sent with `send_robust`; a receiver that raised its own alert returns
  `REPLY_ALERTED` (`django_communicator.signals`) and communicator then raises none. The reply alert now goes out
  after the commit.
- `__version__` matches `pyproject.toml` (0.5.0); a test keeps them equal.

- **Hand-written messages.** `compose_service.compose(*, channel_idx, recipient, subject, body_text, subject_ref,
  author, mailbox_user_id=None, thread=None, in_reply_to=None)`: no template, no AI; can mail → legal footer
  (`LegalFooterRequiredError`) → thread (given, else the newest open or replied one, never a closed one) → `approved`
  by the author, due now, `message_approved` on commit. Subject ≤ 255, body ≤ `COMMUNICATOR_COMPOSE_MAX_CHARS`
  (20 000; `ComposeError`). Stops the thread's sequence with reason `manual`; a replied thread is open again.
  `Message.in_reply_to` (FK `Reply`, migration 0022): the answer's `In-Reply-To` is the reply's Message-ID and
  `References` ends with it. Development view `POST test/compose/`.

- **Sequence autostart.** `Sequence.autostart` (at most one per channel, partial unique constraint, migration 0012):
  the first delivered templated message of an open thread that never had a sequence state starts the channel's
  active autostart sequence. A hand-written message (no template version) never starts one, and a thread that ever
  had a state is never restarted. `POST sequences/` accepts `autostart`; new `PATCH sequences/<id>/`
  (`is_active`, `autostart`); a second autostart sequence answers 409 `DUPLICATE_AUTOSTART`.
- **One-click unsubscribe (RFC 8058).** With `COMMUNICATOR_UNSUBSCRIBE_BASE_URL` set every mail carries
  `List-Unsubscribe` (one unfolded line) and `List-Unsubscribe-Post`, and a link in the text and HTML parts labelled
  by the body language. Public route `api/communicator/v2/public/unsubscribe/<token>/` (signed token, no expiry):
  GET shows a confirmation page, POST suppresses the address on the channel (reason `unsubscribe link`), stops its
  sequences, sends `optout_confirmed` per `subject_ref` and records the agreements objection; idempotent; an invalid
  token is 400; throttled per client address (scope `communicator_unsubscribe`, fallback `60/min`).
- **Preflight.** `preflight_service.problem` checks the legal footer at accept (409 `REVIEW_REFUSED`) and again at
  delivery (`failed/legal_footer`, new `FailureCode.LEGAL_FOOTER`, migration 0014). A message without a template
  version always needs one.
- **Spam complaints.** With `COMMUNICATOR_COMPLAINT_FEEDBACK` an ARF report (`abuse`, `fraud`) for one of our
  messages is stored as `Reply(kind=complaint, matched_by=feedback)`; on a live channel the recipient is suppressed,
  the sequence stops (`complaint`) and a `high` alert goes out (migration 0013).
- **Signal `message_bounced(message, hard, reason="")`**, on commit, live channels only: hard DSN, SMTP 5xx recipient
  refusal, complaint (`reason="complaint"`).
- **Approval inbox across channels.** `GET admin/approvals/` (filters `channel`, `template_key`, `search`,
  `min_age_hours`; `counts.by_channel`; a `blocker` per row), `POST admin/approvals/bulk/` (approve / reject, at most
  `COMMUNICATOR_BULK_APPROVAL_MAX` = 100 ids, each id on its own, `done` / `failed`), `GET admin/approvals/log/`;
  model `BulkApprovalLog` (migration 0015). Area `communicator.review`. System check `communicator.reserved_idx`
  refuses a channel idx `approvals`.
- **Mailboxes.** `Mailbox` replaces `MailboxConfig` (migrations 0016–0018; the old row becomes the channel's default
  mailbox, receiving as before, `send_enabled = false`): several per channel, each with its From address, display
  name, optional CC, its own SMTP and IMAP login (encrypted, write-only), daily cap with warm-up and pause.
  `communicate(..., mailbox_user_id=None)` picks a new thread's mailbox (the user's, else the default, else none =
  the channel SMTP entry); `Thread.mailbox` keeps it. A mailbox that is paused, disabled or `needs_login` holds its
  own mail; the others keep sending. Per-mailbox Redis counter `communicator:mailbox:<id>:<day>`. Approval of a
  draft whose mailbox cannot send is refused (new `FailureCode.MAILBOX`). Admin API `mailboxes/` (CRUD, `test/`,
  `pause/`, `resume/`), `health/`, `health/policy/`, `health/log/`.
- **Sending health.** `HealthPolicy` (per channel, off by default) pauses a mailbox of a live channel over the
  bounce, opt-out or complaint limit (minimum sample); `MailboxPauseLog` records every pause and resume; only a person
  resumes.
- Approval inbox: filter `mailbox`, `counts.by_mailbox`.
- **Suppression scope.** `COMMUNICATOR_SUPPRESSION_SCOPE = "channel"` (default) or `"install"`: under `install`
  every new `email` / `domain` suppression (manual, opt-out confirm, unsubscribe link, bounce, complaint) is a global
  row (`channel = NULL`) and holds in every channel; global rows are honoured under both settings and a switch
  rewrites nothing. `suppression_service.scope()`; command `manage.py communicator_suppressions --to-install`
  (dry run unless `--apply`, idempotent) copies channel rows to global rows. Check constraint: a global row only for
  kinds `email_token`, `email`, `domain` (migration 0019).
- **`Suppression.source`**: `manual`, `optout_confirmed`, `unsubscribe_link`, `bounce`, `complaint`, `erased`; the data
  migration derives it from the old `reason` text where it is unambiguous, else `manual`; `reason` stays a free note.
- **Address status.** `AddressStatus` (one row per address, install-wide: `unknown`, `valid`, `risky`, `invalid`, a
  reason code, `verified_at`); a live hard bounce (DSN, SMTP 550/551/553/554 on RCPT) writes `invalid / hard_bounce`,
  final. `address_service`: `status_of`, `verify` (syntax → disposable domain → DNS, injected resolver, no SMTP
  probe), `mark_hard_bounce`, `stale`, `reverify_stale`. Off until `COMMUNICATOR_VERIFY_ENABLED`; then
  `communicate()` verifies an unknown or stale address (`COMMUNICATOR_VERIFY_MAX_AGE_DAYS`, 30) before it drafts and
  the daily task `django_communicator.reverify_addresses` re-checks up to `COMMUNICATOR_VERIFY_BATCH` (200).
  `COMMUNICATOR_DISPOSABLE_DOMAINS`; optional extra `verify` (dnspython).
- **One question: `suppression_service.can_mail(channel, email)`** → `address_invalid`, `suppressed` or None (at most
  two queries), asked by `communicate()`, the delivery before its claim and the draft retry; a refusal is a
  `suppressed` message with `failure_detail` = the code. `explain(channel, email)` adds the matching rows and the
  address status.
- Admin API: `GET addresses/status/?email=` (the `explain` answer); `GET suppressions/` filters `scope`, `source`,
  `search` and every row carries `scope` and `source`.
- **Reply classes.** A human reply may get one of seven classes (`interested`, `not_now`, `not_interested`,
  `out_of_office`, `wrong_person`, `unsubscribe`, `unclear`) from one toolbox completion (tags
  `communicator.reply_class`, `channel:<idx>`, temperature 0, closed JSON schema, reply text only as data). It runs
  only with an active per-channel `ReplyClassProfile` (prompt, model, `min_confidence` 0.7, `max_chars` 3000) and the
  toolbox enabled; a starting prompt ships in `fixtures/reply_class_profile.json`, never in code. Any failure means
  no class and the behaviour as before. Stored on `Reply`: `intent`, `intent_confidence`, `intent_source`,
  `intent_return_date`, `needs_review`, `plan_applied` (migration 0020).
- **Plan per class.** `ReplyClassPlan(channel, intent)`: sequence `stop` / `pause` / `pause_until_return`, alert
  severity, `needs_review`; no row = the code default (migration 0021). `unsubscribe` is always a suspected opt-out a
  person confirms; a confident `not_interested` wins over an opt-out phrase, any other confident class with a phrase
  hit is a suspected opt-out. No plan suppresses, reminds or moves a stage.
- **Resume after an out-of-office reply.** `ThreadSequenceState.resume_at` (the day after the return date, channel
  timezone) and beat task `django_communicator.resume_paused_sequences` (hourly, see `docs/install.md`): resumes a
  due state still paused, in a thread not closed, to an address that may be mailed.
- Admin API: `GET/PUT reply-classes/profile/` (area `communicator.content`), `GET reply-classes/plans/`,
  `PUT/DELETE reply-classes/plans/<intent>/` (area `communicator.settings`); `GET replies/` filters `intent` and
  `needs_review`; replies, thread rows (`reply_intent`, `needs_review`) and timeline entries carry the class.
  Development only: `POST test/ingest-reply/` ingests a reply with a given class.

### Changed

- **Mailbox: changing the server address, port, user or security mode requires entering the password again.**
  An update of `smtp_host`, `smtp_port`, `smtp_user` or `smtp_security` without `smtp_password` (and of `imap_host`,
  `imap_port`, `imap_user` or `imap_use_ssl` without `imap_password`) is refused with a 400 on the password field
  when that side has a stored password; nothing is saved. Same in the Django admin. Changes of other fields (name,
  signature, flags, caps, folder) and of a side without a stored password work as before.
- **Unsubscribe link text.** The default label is now "Nie chcę otrzymywać kolejnych wiadomości" (pl) / "I don't
  want to receive further messages" (every other language) instead of "Wypisz się z listy" / "Unsubscribe", and the
  HTML link is styled (grey, 11 px Arial when appended). Inside a footer the text part shows it as `label <url>`.
- Mailbox API: `cc_address` (read and write) is replaced by `cc_addresses`; a second mailbox of the same user is
  no longer a 400. The database column `cc_address` stays, unused, for one release: the previous release still reads
  it during a deploy and after a rollback.
- The mailbox login test logs in through the host's mail backend, the connection a send uses (`SMTP_BACKEND` and the
  `backend` argument of `mailbox_service.smtp_connection` are gone): a mailbox that sends no longer reads unreachable.
- Sending health: `sent` of a window counts every delivery, `would_send` included, as `sent_today` does; rates and the
  automatic pause read the same number.
- A bulk approval that changed nothing and refused nothing writes no `BulkApprovalLog` row.
- A rejected draft's timeline entry is dated by its rejection (`at` = `reviewed_at`; a withdrawal stamps it too), so a
  draft skipped now appears now on the timeline, whenever it was written.
- Sending health: a mailbox row's `sent_today` counts the deliveries (what `sent` of a window counts) whose `sent_at`
  lies on the channel's current day, in one query for every mailbox; the cap's reservation counter is no longer shown.
- The suppression note of a confirmed opt-out reads "Confirmed from a reply" (`OPTOUT_REASON`); existing rows keep
  their text.

- A delivered message without a template version never arms or re-arms a sequence; a follow-up reads its context and
  legal footer from the newest outbound message with a template version.
- **`inbound_service.ingest` is no longer one transaction:** the reply class call runs first, outside any
  transaction; the writes of one reply, a DSN and a complaint stay atomic each. A plain reply's alert severity comes
  from the plan of its class (`high` without one, as before).

- **Opt-out phrases match on folded text** (lower case, no diacritics, `ł` → `l`, other characters → one space), so a
  phrase is a stem; wider default `pl` and `en` lists. A hit is still a suspicion a person confirms or dismisses.
- `suppression_service.suppress_email` returns whether it wrote a row; `optout_service.record_objection` is public.
- A missing channel SMTP entry defers each message on its own (alert once a day) instead of stopping the channel's
  run; a refused mailbox login holds that mailbox's mail (`needs_login`, `high` alert once a day).
- The IMAP poll alert is per mailbox (`IMAP poll of mailbox <address> failed`), so a second broken mailbox is
  announced.
- Suppression routes moved to area `communicator.settings` (was `communicator.conversations`); `POST suppressions/`
  accepts kinds `email` and `domain` only (an `email_token` row could match nothing) and follows the scope;
  `DELETE suppressions/<id>/` also removes a global `email` / `domain` row (a token row stays a 404).
- Health opt-out counts read `Suppression.source` (`optout_confirmed`, `unsubscribe_link`), global rows included,
  instead of the `reason` text.
- GDPR erasure and the `contact_anonymised` receiver drop the address's `AddressStatus` row; the export lists it.
- `docs/openapi.yaml` regenerated.

### Fixed

- **`migrate` no longer crashes on a database upgraded from 0.4.x.** The `entirius_config` checks (`communicator.smtp`,
  `communicator.reserved_idx`) ran in `migrate`'s database checks, before any migration, and queried
  `django_communicator_mailbox`, which only migration `0016` creates (`ProgrammingError`). They now read rows only
  once every migration of the app is applied. Tested by upgrading from 0011 (the last migration of 0.4.0 and 0.4.1)
  with a sending channel, a thread and a message.

### Removed

- `MailboxConfig` and the singular `GET/PUT <channel_idx>/mailbox/` routes — use `mailboxes/`.

## 0.4.1 — 2026-11-04

### Security

- Admin API refusals answer with the text the module wrote, never with `str(exc)` (CodeQL
  `py/stack-trace-exposure`, 12 alerts). Refusals the module writes for a client derive from
  `services.exceptions.ClientError` and the views answer with its `client_message`, never `str(exc)`:
  `InvalidTransitionError`, `ReviewError`, `OptoutStateError`, `SequenceError`, `FooterError`, `RenderError`,
  `LegalFooterRequiredError`, `DuplicateSuppressionError`, `DuplicateSequenceError`, `ChannelConfigError` and the
  new `InvalidSuppressionValueError`. Any other exception reaches the v2 handler: 500 `INTERNAL_ERROR` with a
  `debug_id`, the traceback only in the log. Unchanged on purpose: Django model validation messages (`PATCH channel/`,
  template save) and toolbox errors (`handle_toolbox_error` in django-utils) keep their texts.
- CI workflow token is read-only (`permissions: contents: read`; CodeQL `actions/missing-workflow-permissions`).

### Changed

- `POST suppressions/`: only the module's `InvalidSuppressionValueError` is a 400 on `value` (same messages:
  "not an email address", "a domain has no @", "not a domain"); any other `ValueError` from below is now a 500
  `INTERNAL_ERROR` instead of a 400 with its text. It is still a `ValueError`, so callers that catch that keep
  working. Every other status, `error` code and message is unchanged.
- `POST suppressions/` with a NUL byte in `value` is a 400 on `value` ("not an email address" / "not a domain")
  instead of a 500 from the database.

## 0.4.0 — 2026-10-12

- **Toolbox switched off (`AI_TOOLBOX_ENABLED = False`).** An AI template is refused before anything is written:
  `communicate()` and `review_service.rewrite()` raise `ToolboxDisabledError` (no thread, message, version, alert or
  counted rewrite); `POST review/<id>/rewrite/` and `POST test/communicate/` answer 503 `AI_TOOLBOX_DISABLED`, as
  `test-generate/` and `models/` do. Static templates, suppression and the no-template failure are unchanged. A due
  AI follow-up keeps its step and due date and is created once the switch is on; `retry_failed_drafts` makes no
  call. Callers of `communicate()` must handle the new exception. An enabled but unconfigured toolbox behaves as
  before.
- Access: the module declares its own access areas on its AppConfig and its admin views (copied from the
  entirius-django-access defaults; behaviour unchanged).
- Access: `POST templates/<id>/test-generate/` needs `communicator.content:write` (it calls the paid AI toolbox; it
  was a read); the `communicator.review` area is flagged `pii` (same as the access catalogue).
- OpenAPI: tags in Title Case (`Communicator Footers`, `Inbox`, `Review`, `Sending`, `Sequences`, `Suppressions`,
  `Templates`), also in `docs/openapi.yaml`. Metadata only; a client that groups by tag name sees the new names.
- Requires `entirius-django-utils` 2.3.0 or later (the AI toolbox switch and `ToolboxDisabledError`).

## 0.3.0 — 2026-09-30

- **HTML mail footer per channel and language.** `MailFooter` (migration `0011`, also `Message.footer_html`):
  the layout around the legal text, with `{{ legal }}` exactly once as text — inside an attribute (`href`, `alt`)
  it is refused with 400 on `html`, since the recipient would never see the legal text; sanitised on save with
  `nh3` (new dependency, already in the Volkanos lock via django-utils-translator), style values with `url(` or
  `expression(` dropped. Admin API `GET footers/`, `GET/PUT/DELETE footers/<language>/`. `mail_builder` resolves
  the footer of the body's language (the template version the message was rendered from; the thread language when
  it has none), else the channel default language's, else none (legal text alone, as before); the text part is the footer as plain text. The sent
  message stores the rendered footer in `footer_html` (exported and erased by `gdpr.py`); `MessageResponse` shows it.
- **Pool texts can be edited and removed.** `PATCH sequences/<id>/texts/<text_id>/` (`body`, `is_active`) and
  `DELETE` on the same path: a text no thread used is deleted (204), a used one deactivated (200 with the row), so
  the thread history stays.
- **Inbox list of conversations.** `GET conversations/` (`state`, `page`, `page_size`): one row per `subject_ref`,
  the newest thread's row plus `thread_count`, `replied` and the draft's own `recipient_email`; the state, `draft`,
  `waiting` and `last_text` come from any thread of the conversation, ordering by its latest activity, `counts` per
  state count conversations. Three queries for a page's rows. `threads/` is unchanged.
- **Inbox list over `threads/`.** `state` filter (`draft`, `waiting`, `replied`), `sort=activity` (latest mail, draft
  or reply first; the default stays newest created, which a caller's "newest thread" relies on), `counts` per state
  in every page, and per row `activity_at`, `subject`, `last_text`, the newest `draft` and the first `waiting` mail
  with its `next_slot` — two queries for a page's rows instead of one detail call per thread.
- **Templates target an audience.** `MessageTemplate.audience` (upper-case code, blank = every audience; migration
  `0010`), unique `(channel, key, language, audience)`. `template_service.resolve` and `communicate(audience=…)`
  walk (language, audience) → (language, blank) → (default language, audience) → (default language, blank). The
  caller owns the meaning — leads passes the lead type. Template admin API reads and writes `audience`; a PUT
  without it keeps the stored value. `test/communicate/` takes `audience`.
- **SMTP health check.** System check `communicator.smtp` (tag `entirius_config`): a channel outside `dry_run`
  without its `EMAIL_SMTP_CONFIGURATION_CHANNELS` entry — the same test `mail_builder.build` makes, visible before
  the first send (django-munin `health/`, or `manage.py check --database default --tag communicator.smtp`). Reads
  the DB only when `databases` is passed, so boot stays quiet. The runtime `smtp_missing` alert stays as the
  safety net.

## 0.2.0 — 2026-09-16

- **Draft recovery after a toolbox outage.** New beat task `django_communicator.retry_failed_drafts` (host
  schedule every 10 min, queue `communicator_default`): once `status()` reports the toolbox reachable, a
  first-version AI draft that failed transiently (`ToolboxConnectionError`, timeout, HTTP 5xx) is generated again
  from its stored prompt, at most `COMMUNICATOR_DRAFT_RETRY_LIMIT` (3) times; success → `review_required`, never
  sent without review. Budget, model and schema failures stay failed. Migration `0009`: `Message.draft_retries`.
  A transiently failed draft now keeps `rendered_prompt`; every retry appends a line to `failure_detail`.
- Development endpoints `test/retry-drafts/` and `test/toolbox-outage/` (the `django_utils.toolbox.outage`
  switch — needs `entirius-django-utils` with the outage switch).
- Draft retries ask the subject owner first: new synchronous signal `draft_retry_requested(sender=Message,
  message=...)`; a returned reason ends the retries without spending one (`failure_detail` line
  `retry: blocked_by_subject <reason>`). `test/toolbox-outage/` rejects unknown keys with 400.

## 0.1.0 — 2026-09-15

Initial release. Channel-agnostic communication for Volkanos: a caller asks for a message by template key
and gets a reviewed, policy-bound, single delivery and the replies that come back.

- **Templates and drafts.** `MessageTemplate` per channel, key and language (`static` or `ai_prompt`) with
  immutable versions; `communicate()` — suppression, language fallback, required legal footer, render, AI
  drafts over the AI toolbox with typed failure codes (`budget`, `schema`, `model`, `upstream`) and
  notifications. Covers C-01…C-06, C-10…C-12, C-29, C-33.
- **Review.** Accept, rewrite with notes (automated rewrites capped), manual edit, skip, skip company;
  `message_approved` and `company_skipped` signals. Covers C-07…C-09.
- **Sending.** Channel modes `dry_run` / `sandbox` / `live` with the live double gate
  (`ENVIRONMENT=production` + `live_enabled` + `mode=live`); `SendPolicy` with hour windows, business days,
  channel-country holidays and a Redis daily cap spread over the day; the `send_due` beat under celery-once
  with a durable send-once claim; multipart mail with Message-ID and References on the django_email channel
  connection; SMTP 4xx retry, 5xx failure, live-only suppression on RCPT refusal; send now. Covers C-13…C-19,
  C-30…C-32.
- **Sequences.** Follow-up steps over text pools, re-armed or stopped by every delivery outcome, reply and
  opt-out. Covers C-27, C-28.
- **Inbound.** Read-only IMAP poll (`poll_inbox`, UID cursor, UIDVALIDITY, quarantine) into `Reply` rows:
  header and sender thread matching, autoresponders, suspected opt-outs with confirm / dismiss (suppression,
  `optout_confirmed`, agreements objection), DSN hard and soft bounces, idempotent by inbound Message-ID;
  `MailboxConfig` with an encrypted password. Covers C-20…C-26.
- **Retention and GDPR.** `contact_anonymised` receiver (soft django_leads dependency), `gdpr.py` export and
  erase scoped to the subject's own replies, global `email_token` suppression of erased and anonymised
  addresses (no plain address kept). Covers L-16, L-17.
- **Admin API v2** under `api/communicator/v2/admin/<channel_idx>/` (JWT + `IsAdminUser`): review, templates,
  models, suppressions, channel mode, policy, outbox, sequences, threads with timeline, replies, mailbox;
  development-only `test/` endpoints for BDD and e2e.
- **Pre-release fixes.** `PATCH channel/` answers 400 to `mode=live` or any `live_enabled` — the live double
  gate is set in Django admin only. An alert whose notifications channel (same idx) is missing or failing is
  logged at ERROR with both idx values instead of a warning. Every 409 carries a distinct `error` code
  (`ALREADY_REVIEWED`, `REVIEW_REFUSED`, `NOT_WAITING`, …, listed in `docs/api.md`; needs django_utils 2.1.0).
  `GET review/<id>/` reads one message of the channel; timeline entries carry `message_id`.
- Module docs (`docs/api.md`, `concept.md`, `install.md`, `operations.md` with the go/no-go checklist for live
  channels, `testing.md`, `gotchas.md`), `docs/openapi.yaml` and ERD config (`docs/erd-config.yaml`).
