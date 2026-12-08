# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Escalating a draft in review: a reviewer hands it to another reviewer with a note. The draft leaves every review
queue but its target's (`filter_queue`), the target is notified, and accepting or rejecting it closes the escalation
(`message_service.transition`); the `Escalation` rows stay as the journal.

Who may be a target: an active staff person (not the service user of an access application) who may act on the
review queue — with django_access enforcing, the permission the review actions need (`communicator.review:write`).
"""

from typing import Literal

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractBaseUser
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from django_communicator.enums import AlertSeverity, Direction, MessageStatus
from django_communicator.models import Channel, Escalation, Message
from django_communicator.services import alert_service
from django_communicator.services.exceptions import ClientError
from django_communicator.services.message_service import InvalidTransitionError

REVIEW_PERMISSION = "communicator.review:write"
NOTIFY_ROLE = "communicator_review"
SUBJECT_REF = "communicator.Message:{pk}"
TITLE_CHARS = 200
TARGETS_LIMIT = 50
# The reverse one-to-one of `django_access.Application.service_user`: the account an application's tokens act as.
ACCESS_SERVICE_USER = "access_application"

EscalatedFilter = Literal["none", "only", "me", "all"]


class InvalidEscalationTargetError(ClientError):
    """The user cannot take an escalated draft (unknown, inactive, not staff, not a reviewer, or the escalator)."""


def _people() -> QuerySet:
    users = get_user_model().objects.filter(is_active=True, is_staff=True)
    if apps.is_installed("django_access"):
        users = users.filter(**{f"{ACCESS_SERVICE_USER}__isnull": True})
    return users


def _access_enforced() -> bool:
    if not apps.is_installed("django_access"):
        return False
    from django_access.services import gate

    return gate.mode() == gate.ENFORCE


def can_review(user: AbstractBaseUser) -> bool:
    """May act on the review queue: active staff; with django_access enforcing, holding `communicator.review:write`."""
    if not (user.is_active and user.is_staff):
        return False
    if not _access_enforced():
        return True
    from django_access.services.permissions import has_permission

    return has_permission(user, REVIEW_PERMISSION)


def targets(search: str = "") -> list[AbstractBaseUser]:
    """People who may take an escalated draft, by name, at most `TARGETS_LIMIT`."""
    users = _people()
    if search:
        match = Q(username__icontains=search) | Q(first_name__icontains=search) | Q(last_name__icontains=search)
        users = users.filter(match)
    ordered = users.order_by("first_name", "last_name", "username")
    return [user for user in ordered.iterator() if can_review(user)][:TARGETS_LIMIT]


def resolve_target(user_id: int) -> AbstractBaseUser:
    """Raises `InvalidEscalationTargetError` unless the id is a person who may review."""
    target = _people().filter(pk=user_id).first()
    if target is None or not can_review(target):
        raise InvalidEscalationTargetError(f"user {user_id} cannot take escalated drafts")
    return target


def default_target_id(channel: Channel) -> int | None:
    """The channel's default target while that person may still take escalated drafts; None otherwise."""
    if channel.escalation_target_id is None:
        return None
    try:
        return resolve_target(channel.escalation_target_id).pk
    except InvalidEscalationTargetError:
        return None


def set_default_target(channel: Channel, user_id: int | None) -> Channel:
    """The channel's default escalation target; None clears it. Raises `InvalidEscalationTargetError`."""
    channel.escalation_target = resolve_target(user_id) if user_id is not None else None
    channel.save(update_fields=["escalation_target", "modified_at"])
    return channel


def escalate(message: Message, *, user: AbstractBaseUser, target_id: int | None, note: str) -> Message:
    """Hand a draft in review to `target_id` (None: the channel default) with `note`; escalating again re-targets.

    Raises `InvalidEscalationTargetError` (no default, not a reviewer, the escalator) and `InvalidTransitionError`
    when the draft no longer waits for review. The target is notified on commit.
    """
    target = _target(message.thread.channel, target_id)
    if target.pk == user.pk:
        raise InvalidEscalationTargetError("a draft cannot be escalated to its escalator")
    with transaction.atomic():
        escalation = Escalation.objects.create(message=message, escalated_by=user, escalated_to=target, note=note)
        waiting = Message.objects.filter(pk=message.pk, status=MessageStatus.REVIEW_REQUIRED, direction=Direction.OUT)
        if not waiting.update(escalation=escalation, modified_at=timezone.now()):
            raise InvalidTransitionError(f"message {message.pk} no longer waits for review")
        transaction.on_commit(lambda: _notify(message, escalation))
    message.escalation = escalation
    return message


def _target(channel: Channel, target_id: int | None) -> AbstractBaseUser:
    if target_id is None and channel.escalation_target_id is None:
        raise InvalidEscalationTargetError("the channel has no default escalation target; name one")
    return resolve_target(target_id if target_id is not None else channel.escalation_target_id)


def notification_title(message: Message, escalation: Escalation) -> str:
    """No personal data (notifications keeps titles past an erasure): ids and the template key only. The escalation
    id keeps every escalation its own notification (the notifications dedup key is subject_ref + title + user)."""
    version = message.template_version
    template = version.template.key if version else "hand-written"
    return f"Draft #{message.pk} ({template}) escalated to you, escalation #{escalation.pk}"[:TITLE_CHARS]


def _notify(message: Message, escalation: Escalation) -> bool:
    """The note stays out of the notification: the target reads it on the draft (`subject_ref`)."""
    alert = alert_service.PersonalAlert(
        role=NOTIFY_ROLE,
        user_id=escalation.escalated_to_id,
        severity=AlertSeverity.MEDIUM,
        subject_ref=SUBJECT_REF.format(pk=message.pk),
        title=notification_title(message, escalation),
    )
    return alert_service.notify_person(message.thread.channel, alert)


def live_target_ids() -> set[int]:
    """People holding an open escalation who may still take it. An escalation whose target was deleted, deactivated
    or lost the review permission is orphaned: its draft counts as not escalated (back in the default queue)."""
    held = Message.objects.filter(status=MessageStatus.REVIEW_REQUIRED, escalation__isnull=False)
    targets = _people().filter(pk__in=held.values("escalation__escalated_to"))
    return {user.pk for user in targets if can_review(user)}


def held_by_other(message: Message, user: AbstractBaseUser, live: set[int]) -> bool:
    """The draft is escalated to a live target other than `user` (`live` from `live_target_ids`)."""
    if message.escalation_id is None:
        return False
    target_id = message.escalation.escalated_to_id
    return target_id in live and target_id != user.pk


def filter_queue(rows: QuerySet[Message], escalated: EscalatedFilter, user: AbstractBaseUser) -> QuerySet[Message]:
    """none: drafts nobody escalated, orphaned escalations included (the default queue) · only: escalated to a live
    target · me: escalated to `user` · all."""
    if escalated == "all":
        return rows
    if escalated == "me":
        return rows.filter(escalation__escalated_to=user)
    live = Q(escalation__escalated_to__in=live_target_ids())
    return rows.exclude(live) if escalated == "none" else rows.filter(live)


def journal(thread_id: int) -> QuerySet[Escalation]:
    """Every escalation of the thread's drafts, oldest first, with both people loaded."""
    rows = Escalation.objects.filter(message__thread_id=thread_id).select_related("escalated_by", "escalated_to")
    return rows.order_by("created_at", "pk")
