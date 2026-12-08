# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Signals consumers connect to (all sent on commit, except `draft_retry_requested`, `recipient_check` and
`follow_up_requested`).

- `message_approved(sender=Message, message=...)` — a reviewer accepted the message.
- `message_skipped(sender=Message, message=..., subject_ref=..., reason="", note="")` — a reviewer skipped (rejected)
  one draft (`reason` a `RejectReason` code or "", `note` the reviewer's words or ""),
  in the review queue or in a bulk approval; `company_skipped` sends it too, before its own signal. Not for a draft
  withdrawn because nobody may send it.
- `company_skipped(sender=Message, subject_ref=..., message=..., reason="", note="")` — the reviewer skipped the whole
  subject (reason and note as in `message_skipped`).
- `message_sent(sender=Message, message=...)`, `sequence_finished(sender=Thread, thread=...)`.
- `reply_received(sender=Thread, thread=..., reply=...)` — a human reply (or a dismissed opt-out suspicion), sent with
  `send_robust`. A receiver that raised its own alert for the reply returns `REPLY_ALERTED`; communicator then raises
  none (one bell entry per reply). Without such an answer communicator alerts as before.
- `optout_confirmed(sender=Reply, subject_ref=..., email=..., channel_idx=...)` — a human confirmed an opt-out.
- `message_bounced(sender=Message, message=..., hard=True, reason="")` — a live message hit a permanent failure (hard
  DSN or an SMTP 5xx recipient refusal); a spam complaint is sent the same way with `reason="complaint"`. Never for a
  sandbox or dry-run channel.
- `draft_retry_requested(sender=Message, message=...)` — sent synchronously before a failed draft is retried; the
  owner of the thread's `subject_ref` returns a reason code to block the retry, None to allow it.
- `recipient_check(sender=Message, message=...)` — sent synchronously whenever a message is checked before approval
  or delivery (`preflight_service.problem`); the owner of the thread's `subject_ref` returns a readable sentence to
  refuse the recipient, None to accept. The first sentence is the refusal (failure code `recipient`).
- `follow_up_requested(sender=Thread, thread=..., step=<SequenceStep>)` — sent synchronously before a sequence
  follow-up is created (`sequence_service.schedule_follow_up`, `send_robust` in a savepoint); the owner of the
  thread's `subject_ref` returns a non-empty string (the reason) to veto it, None or "" to allow it. Only a returned
  string vetoes: a veto creates no follow-up and stops the sequence with reason `blocked`; the first reason is logged.
  A receiver that raises means "not now": logged, nothing changes, the next tick asks again.
"""

from django.dispatch import Signal

REPLY_ALERTED = "reply_alerted"

message_approved = Signal()
message_skipped = Signal()
company_skipped = Signal()
message_sent = Signal()
sequence_finished = Signal()
reply_received = Signal()
optout_confirmed = Signal()
draft_retry_requested = Signal()
message_bounced = Signal()
recipient_check = Signal()
follow_up_requested = Signal()
