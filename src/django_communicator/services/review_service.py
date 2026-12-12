# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Review queue of a channel: list, next, accept, rewrite, manual edit, skip. Status changes via `message_service`."""

from django.db import transaction
from django.db.models import QuerySet
from django_utils.toolbox import ToolboxDisabledError, ToolboxError, is_enabled

from django_communicator import settings as communicator_settings
from django_communicator.enums import Direction, MessageStatus
from django_communicator.models import Channel, Message
from django_communicator.services import (
    drafting_service,
    escalation_service,
    message_service,
    preflight_service,
    sequence_service,
)
from django_communicator.services.drafting_service import DraftOutputError
from django_communicator.services.escalation_service import EscalatedFilter
from django_communicator.services.exceptions import ClientError
from django_communicator.services.send_service import initial_slot
from django_communicator.signals import company_skipped, message_approved, message_skipped

REWRITE_TAG = "communicator.rewrite"


class ReviewError(ClientError):
    """The requested review action does not apply to this message."""


class RewriteLimitReachedError(ReviewError):
    pass


_RELATED = (
    "thread__recipient_language",
    "template_version__template",
    "escalation__escalated_by",
    "escalation__escalated_to",
)


def list_messages(channel: Channel, *, status: str = MessageStatus.REVIEW_REQUIRED) -> QuerySet[Message]:
    """Oldest first, with thread, language, template and open escalation loaded in the same query."""
    return (
        Message.objects.select_related(*_RELATED)
        .filter(thread__channel=channel, status=status)
        .order_by("created_at", "pk")
    )


def review_queue(channel: Channel, *, status: str, escalated: EscalatedFilter, user) -> QuerySet[Message]:
    """`list_messages` narrowed by escalation (`escalation_service.filter_queue`; default `none` hides escalated
    drafts) — for `review_required` only: a failed or superseded version inherits its draft's escalation link, and
    only a draft in review is held by an escalation."""
    rows = list_messages(channel, status=status)
    if status != MessageStatus.REVIEW_REQUIRED:
        return rows
    return escalation_service.filter_queue(rows, escalated, user)


def next_for_review(channel: Channel, *, escalated: EscalatedFilter = "none", user=None) -> Message | None:
    return review_queue(channel, status=MessageStatus.REVIEW_REQUIRED, escalated=escalated, user=user).first()


def get_message(channel: Channel, pk: int) -> Message:
    """Raises `Message.DoesNotExist` when the message is not in this channel."""
    return Message.objects.select_related(*_RELATED).get(thread__channel=channel, pk=pk)


def accept(message: Message, *, user) -> Message:
    """`approved` with reviewer, timestamp and `scheduled_at` = next policy slot (none without a policy).

    Signals once, on commit. Raises `ReviewError` when the preflight finds a problem (a missing legal footer).
    """
    if blocker := preflight_service.problem(message):
        raise ReviewError(blocker[1])
    with transaction.atomic():
        slot = initial_slot(message.thread.channel)
        message_service.transition(message, MessageStatus.APPROVED, user=user, fields={"scheduled_at": slot})
        transaction.on_commit(lambda: message_approved.send(sender=Message, message=message))
    return message


def skip(message: Message, *, user, reason: str = "", note: str = "") -> Message:
    """Rejected with `reason` (a `RejectReason` code, stored in `reject_reason`) and the reviewer's `note` (stored in
    `review_notes`); a rejected follow-up re-arms its sequence. Signals `message_skipped` once, on commit."""
    subject_ref = message.thread.subject_ref
    fields = {"review_notes": note} if note else None
    with transaction.atomic():
        message_service.transition(message, MessageStatus.REJECTED, user=user, reason=reason, fields=fields)
        sequence_service.on_follow_up_finished(message, MessageStatus.REJECTED)
        transaction.on_commit(
            lambda: message_skipped.send(
                sender=Message, message=message, subject_ref=subject_ref, reason=reason, note=note
            )
        )
    return message


def withdraw(channel: Channel, email: str, *, reason: str) -> list[Message]:
    """Every draft to `email` in the channel that waits for review becomes `rejected` with `reason` and no reviewer:
    nobody may send it. Unlike `skip`, no sequence is re-armed. A draft changed meanwhile is left alone."""
    waiting = Message.objects.filter(
        thread__channel=channel,
        thread__recipient_email__iexact=email,
        direction=Direction.OUT,
        status=MessageStatus.REVIEW_REQUIRED,
    )
    withdrawn = []
    for message in waiting.order_by("pk"):
        try:
            withdrawn.append(message_service.transition(message, MessageStatus.REJECTED, reason=reason))
        except message_service.InvalidTransitionError:
            continue
    return withdrawn


def skip_company(message: Message, *, user, reason: str = "", note: str = "") -> Message:
    """Reject and tell the owner of `subject_ref` (this module knows no companies). Signals once, on commit."""
    subject_ref = message.thread.subject_ref
    with transaction.atomic():
        skip(message, user=user, reason=reason, note=note)
        transaction.on_commit(
            lambda: company_skipped.send(
                sender=Message, subject_ref=subject_ref, message=message, reason=reason, note=note
            )
        )
    return message


def edit(message: Message, *, subject: str, body_text: str, user=None) -> Message:
    """New version written by `user` — no toolbox call."""
    message_service.ensure_transition(message, MessageStatus.SUPERSEDED)
    changes = {"subject": subject, "body_text": body_text, "edited_by_human": True, "created_by": user}
    return message_service.create_version(message, **changes)


def rewrite(message: Message, *, notes: str, automated: bool = False) -> Message:
    """New AI version with `notes` appended to the user prompt. Automated rewrites stop at the configured limit.

    An automated rewrite is counted on the stored message before the toolbox call, so failures count too.
    A toolbox failure yields a `failed` version and leaves the reviewed message in the queue.
    Raises `ToolboxDisabledError` while the toolbox is switched off — no version is written, nothing is counted.
    """
    message_service.ensure_transition(message, MessageStatus.SUPERSEDED)
    if not (message.rendered_prompt and message.template_version_id):
        raise ReviewError("only AI drafts can be rewritten")
    if not is_enabled():
        raise ToolboxDisabledError()
    limit = communicator_settings.COMMUNICATOR_AUTOMATED_REWRITE_LIMIT
    if automated and not message_service.claim_automated_rewrite(message, limit=limit):
        raise RewriteLimitReachedError("automated rewrite limit reached")
    prompt = f"{message.rendered_prompt}\n\n{notes.strip()}"
    counters = {"review_notes": notes}
    try:
        draft = drafting_service.generate(
            prompt=prompt, version=message.template_version, tag=REWRITE_TAG, channel_idx=message.thread.channel.idx
        )
    except (ToolboxError, DraftOutputError) as error:
        return _failed_rewrite(message, error, counters)
    fields = {"subject": draft.subject, "body_text": draft.body_text, "model": draft.model, "usage": draft.usage}
    return message_service.create_version(
        message, rendered_prompt=prompt, attempts=draft.attempts, **fields, **counters
    )


def _failed_rewrite(message: Message, error: Exception, counters: dict) -> Message:
    code = drafting_service.failure_code(error)
    detail = drafting_service.failure_detail(error)
    failed = message_service.create_version(
        message, status=MessageStatus.FAILED, failure_code=code, failure_detail=detail, attempts=1, **counters
    )
    template_key = message.template_version.template.key
    ref = message.thread.subject_ref
    drafting_service.notify_failure(
        channel_idx=message.thread.channel.idx, subject_ref=ref, code=code, template_key=template_key
    )
    return failed
