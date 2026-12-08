# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The approval inbox: outbound drafts waiting for a person across every channel, filters, counts, and bulk
approve / reject with a size limit and a log of who did it. Single-message review stays in `review_service`."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Count, Q, QuerySet

from django_communicator import settings as communicator_settings
from django_communicator.enums import Direction, MessageStatus
from django_communicator.models import BulkApprovalLog, Mailbox, Message
from django_communicator.services import escalation_service, message_service, review_service
from django_communicator.services.escalation_service import EscalatedFilter
from django_communicator.services.exceptions import ClientError

APPROVE, REJECT = "approve", "reject"
NOT_FOUND = "message not found"
ESCALATED = "escalated"
NO_MAILBOX = "none"


class BulkLimitError(ClientError):
    """More ids than `COMMUNICATOR_BULK_APPROVAL_MAX`."""


@dataclass(frozen=True)
class Filters:
    channel_idx: str = ""
    template_key: str = ""
    search: str = ""
    min_age_hours: float | None = None
    mailbox: int | None = None
    escalated: EscalatedFilter = "none"
    user: Any = None


_RELATED = (
    "thread__channel",
    "thread__mailbox",
    "template_version__template",
    "escalation__escalated_by",
    "escalation__escalated_to",
)


def pending(filters: Filters, now: datetime) -> QuerySet[Message]:
    """Outbound drafts in `review_required`, oldest first. `search` matches the subject reference and label, the
    recipient address or name and the subject; `escalated` as `escalation_service.filter_queue` (default: drafts
    nobody escalated) for `user`."""
    rows = Message.objects.select_related(*_RELATED).filter(
        status=MessageStatus.REVIEW_REQUIRED, direction=Direction.OUT
    )
    rows = escalation_service.filter_queue(rows, filters.escalated, filters.user)
    if filters.mailbox is not None:
        rows = rows.filter(thread__mailbox_id=filters.mailbox)
    if filters.channel_idx:
        rows = rows.filter(thread__channel__idx=filters.channel_idx)
    if filters.template_key:
        rows = rows.filter(template_version__template__key=filters.template_key)
    if term := filters.search.strip():
        rows = rows.filter(_search(term))
    if filters.min_age_hours:
        rows = rows.filter(created_at__lte=now - timedelta(hours=filters.min_age_hours))
    return rows.order_by("created_at", "pk")


def _search(term: str) -> Q:
    return (
        Q(thread__subject_ref__icontains=term)
        | Q(thread__subject_label__icontains=term)
        | Q(thread__recipient_email__icontains=term)
        | Q(thread__recipient_name__icontains=term)
        | Q(subject__icontains=term)
    )


def counts_by_channel(rows: QuerySet[Message]) -> dict[str, int]:
    grouped = rows.order_by().values("thread__channel__idx").annotate(n=Count("pk"))
    return {row["thread__channel__idx"]: row["n"] for row in grouped}


def counts_by_mailbox(rows: QuerySet[Message]) -> dict[str, int]:
    """Mailbox id (as text) → drafts; "none" for threads that send through the channel SMTP entry."""
    grouped = rows.order_by().values("thread__mailbox").annotate(n=Count("pk"))
    return {str(row["thread__mailbox"] or NO_MAILBOX): row["n"] for row in grouped}


def mailboxes_of(rows: QuerySet[Message]) -> QuerySet[Mailbox]:
    """The mailboxes the drafts leave from, by address (the keys of `counts_by_mailbox` but "none")."""
    ids = rows.order_by().exclude(thread__mailbox=None).values("thread__mailbox")
    return Mailbox.objects.select_related("user").filter(pk__in=ids).order_by("address", "pk")


def bulk(*, user, action: str, ids: list[int], reason: str = "", note: str = "") -> BulkApprovalLog:
    """Approve or reject each id on its own (a failing draft never blocks the others, a draft escalated to someone
    else is refused as `escalated`) and log the batch — unless
    nothing was changed and nothing refused (the returned log is then not saved).

    Raises `BulkLimitError` above `COMMUNICATOR_BULK_APPROVAL_MAX` ids and `ValueError` for an unknown action."""
    if action not in (APPROVE, REJECT):
        raise ValueError(f"unknown bulk action {action!r}")
    ids = list(dict.fromkeys(ids))
    limit = communicator_settings.COMMUNICATOR_BULK_APPROVAL_MAX
    if len(ids) > limit:
        raise BulkLimitError(f"at most {limit} drafts per request")
    related = ("thread__channel", "thread__mailbox", "template_version__template", "escalation")
    found = Message.objects.select_related(*related).in_bulk(ids)
    live = escalation_service.live_target_ids()
    done, failed = [], {}
    try:  # an unexpected error still logs the ids already changed
        for pk in ids:
            if (problem := _apply(found.get(pk), user, action, (reason, note), live)) is None:
                done.append(pk)
            else:
                failed[str(pk)] = problem
    finally:
        log = BulkApprovalLog(user=user, action=action, reason=reason, ids=ids, done=done, failed=failed)
        if done or failed:
            log.save()
    return log


def _apply(message: Message | None, user, action: str, why: tuple[str, str], live: set[int]) -> str | None:
    """None when done, else the client-facing reason. A draft escalated to another live target is refused
    (`escalated`): only its target acts on it in bulk; a single accept or skip by anyone stays allowed."""
    if message is None or message.direction != Direction.OUT:
        return NOT_FOUND
    if escalation_service.held_by_other(message, user, live):
        return ESCALATED
    try:
        if action == APPROVE:
            review_service.accept(message, user=user)
        else:
            review_service.skip(message, user=user, reason=why[0], note=why[1])
    except (message_service.InvalidTransitionError, review_service.ReviewError) as error:
        return error.client_message
    return None


def list_logs() -> QuerySet[BulkApprovalLog]:
    return BulkApprovalLog.objects.order_by("-created_at", "-pk")
