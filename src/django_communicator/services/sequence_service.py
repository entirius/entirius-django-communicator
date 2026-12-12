# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Follow-up sequences: start, stop, pause, schedule the next follow-up from the text pool.

`days_after_previous` counts open days of the channel's send policy (`policy_service.add_open_days`; calendar days
when the channel has no policy) from the delivery of the previous message: the state gets its next due date when a
message of the thread is delivered, and none while a scheduled follow-up waits. A follow-up is created only on an
open day; on a closed one it waits for the first open day. Every terminal outcome of a follow-up goes through
`on_follow_up_finished`, so no sequence stays running without a next step.
"""

import logging
import random
from datetime import datetime, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django_utils.toolbox import ToolboxDisabledError

from django_communicator.enums import Direction, MessageStatus, SequenceStopReason, ThreadStatus
from django_communicator.models import (
    Channel,
    Message,
    Sequence,
    SequenceStep,
    TextPool,
    Thread,
    ThreadPoolUsage,
    ThreadSequenceState,
)
from django_communicator.services import clock_service, policy_service
from django_communicator.services.communicate_service import (
    LegalFooterRequiredError,
    RecipientData,
    ThreadMismatchError,
    communicate,
)
from django_communicator.services.exceptions import ClientError
from django_communicator.signals import follow_up_requested, sequence_finished

logger = logging.getLogger(__name__)

DELIVERED = (MessageStatus.SENT, MessageStatus.WOULD_SEND)
_STOP_REASONS = {
    MessageStatus.FAILED: SequenceStopReason.FAILED,
    MessageStatus.SUPPRESSED: SequenceStopReason.SUPPRESSED,
}


class SequenceError(ClientError):
    pass


def _last_delivered(thread: Thread) -> Message | None:
    messages = Message.objects.filter(thread=thread, direction=Direction.OUT, status__in=DELIVERED)
    return messages.exclude(sent_at=None).order_by("-sent_at", "-pk").first()


def start_sequence(thread: Thread, sequence: Sequence) -> ThreadSequenceState:
    """Raises `SequenceError` for a sequence of another channel or without steps."""
    first = sequence.steps.order_by("number").first()
    if sequence.channel_id != thread.channel_id or first is None:
        raise SequenceError(f"sequence {sequence.key} cannot run in thread {thread.pk}")
    last = _last_delivered(thread)
    due = due_after(thread.channel, last.sent_at, first.days_after_previous) if last else None
    fields = {"sequence": sequence, "step": 0, "next_due_at": due, "stopped_at": None, "stop_reason": ""}
    state, _ = ThreadSequenceState.objects.update_or_create(thread=thread, defaults=fields)
    return state


def stop_sequence(thread: Thread, reason: str) -> None:
    """Stops a running or paused sequence; an already stopped one keeps its reason. A planned resume is dropped."""
    active = Q(stopped_at=None) | Q(stop_reason=SequenceStopReason.PAUSED)
    ThreadSequenceState.objects.filter(active, thread=thread).update(
        stopped_at=timezone.now(), stop_reason=reason, next_due_at=None, resume_at=None
    )


def pause_sequence(thread: Thread) -> None:
    stop_sequence(thread, SequenceStopReason.PAUSED)


def resume_sequence(thread: Thread) -> ThreadSequenceState:
    """A paused sequence runs again, re-armed from the last delivery. Raises `SequenceError` when it is not paused."""
    state = ThreadSequenceState.objects.filter(thread=thread, stop_reason=SequenceStopReason.PAUSED).first()
    if state is None:
        raise SequenceError(f"thread {thread.pk} has no paused sequence")
    state.stopped_at, state.stop_reason, state.resume_at = None, "", None
    state.save(update_fields=["stopped_at", "stop_reason", "resume_at", "modified_at"])
    last = _last_delivered(thread)
    _arm(thread, last.sent_at if last else clock_service.now_for(thread.channel))
    state.refresh_from_db()
    return state


def on_follow_up_finished(message: Message, outcome: str) -> None:
    """Delivered → next step or `finished`; a follow-up failed/suppressed → stopped; rejected/skipped → re-armed."""
    if outcome in DELIVERED:
        on_delivered(message)
    elif message.sequence_step is None:
        return
    elif outcome in _STOP_REASONS:
        stop_sequence(message.thread, _STOP_REASONS[outcome])
    else:
        last = _last_delivered(message.thread)
        _arm(message.thread, last.sent_at if last else clock_service.now_for(message.thread.channel))


def on_delivered(message: Message) -> None:
    """A hand-written message (no template version) neither starts nor arms a sequence."""
    if message.template_version_id is None:
        return
    if message.sequence_step is None and _autostart(message):
        return
    _arm(message.thread, message.sent_at)


def _autostart(message: Message) -> bool:
    """The first templated delivery of an open thread that never had a sequence state starts the channel's active
    autostart sequence. A thread that ever had a state (running, paused, stopped) is left alone, and a hand-written
    message (no template version) never starts one."""
    thread = message.thread
    if message.template_version_id is None or thread.status != ThreadStatus.OPEN:
        return False
    if ThreadSequenceState.objects.filter(thread=thread).exists():
        return False
    sequence = Sequence.objects.filter(channel_id=thread.channel_id, autostart=True, is_active=True).first()
    if sequence is None or not sequence.steps.exists():
        return False
    start_sequence(thread, sequence)
    return True


def _arm(thread: Thread, base: datetime) -> None:
    """Next due date `days_after_previous` after `base`, or `finished` (+ `sequence_finished`) after the last step."""
    state = ThreadSequenceState.objects.filter(thread_id=thread.pk, stopped_at=None).first()
    if state is None:
        return
    steps = list(state.sequence.steps.order_by("number"))
    if state.step >= len(steps):
        stop_sequence(thread, SequenceStopReason.FINISHED)
        transaction.on_commit(lambda: sequence_finished.send(sender=Thread, thread=thread))
        return
    state.next_due_at = due_after(thread.channel, base, steps[state.step].days_after_previous)
    state.save(update_fields=["next_due_at", "modified_at"])


def due_after(channel: Channel, base: datetime, days: int) -> datetime:
    """`days` open days of the channel's send policy after `base`; calendar days without a policy, or when the
    channel's country or timezone is invalid (logged: arming a sequence or rejecting a draft never fails on it)."""
    try:
        policy = policy_service.load_policy(channel)
    except policy_service.ChannelConfigError:
        logger.warning(
            "communicator channel %s: invalid country or timezone, follow-ups use calendar days", channel.idx
        )
        policy = None
    if policy is None:
        return base + timedelta(days=days)
    return policy_service.add_open_days(policy, base, days)


def follow_up_blocker(message: Message) -> str:
    """Why a follow-up must not leave: `thread_replied` or `sequence_not_running`; empty otherwise."""
    if message.sequence_step is None:
        return ""
    if message.thread.status != ThreadStatus.OPEN:
        return "thread_replied"
    running = ThreadSequenceState.objects.filter(thread_id=message.thread_id, stopped_at=None).exists()
    return "" if running else "sequence_not_running"


def run_follow_ups(rng: random.Random | None = None) -> int:
    """Schedule every due follow-up of open threads; returns how many were created."""
    states = ThreadSequenceState.objects.select_related("thread__channel", "sequence").filter(
        stopped_at=None, next_due_at__isnull=False, thread__status=ThreadStatus.OPEN, sequence__is_active=True
    )
    rng = rng or random.Random()  # noqa: S311 — text choice, not security
    due = [state for state in states if state.next_due_at <= clock_service.now_for(state.thread.channel)]
    open_today: dict[int, bool] = {}
    due = [state for state in due if _open_today(state.thread.channel, open_today)]
    return sum(1 for state in due if _schedule_logged(state, rng) is not None)


def _open_today(channel: Channel, seen: dict[int, bool]) -> bool:
    """Today is an open day of the channel's send policy (always without a policy); asked once per channel and run.
    A closed day (a closed period, and with `business_days_only` a weekend or holiday) creates no follow-up."""
    if channel.pk not in seen:
        seen[channel.pk] = _is_open_day(channel)
    return seen[channel.pk]


def _is_open_day(channel: Channel) -> bool:
    try:
        policy = policy_service.load_policy(channel)
    except policy_service.ChannelConfigError:
        logger.warning("communicator follow-ups of channel %s wait: invalid country or timezone", channel.idx)
        return False
    if policy is None:
        return True
    return policy_service.is_business_day(policy, policy_service.channel_day(policy, clock_service.now_for(channel)))


def _schedule_logged(state: ThreadSequenceState, rng: random.Random) -> Message | None:
    try:
        return schedule_follow_up(state, rng)
    except (LegalFooterRequiredError, ThreadMismatchError):
        logger.warning("communicator follow-up of thread %s not created", state.thread_id, exc_info=True)
        return None
    except ToolboxDisabledError:  # the atomic block rolled the step advance back: the next tick tries again
        logger.info("communicator follow-up of thread %s waits: AI toolbox disabled", state.thread_id)
        return None
    except IntegrityError:  # the picked text was deleted meanwhile (deferred FK): all rolled back, next tick retries
        logger.warning("communicator follow-up of thread %s rolled back, retried next tick", state.thread_id)
        return None
    except Exception:  # one broken thread never stops the run for the others; all rolled back, next tick retries
        logger.exception("communicator follow-up of thread %s failed, retried next tick", state.thread_id)
        return None


@transaction.atomic
def schedule_follow_up(state: ThreadSequenceState, rng: random.Random) -> Message | None:
    """The next follow-up; the step advance is a compare-and-set, so a concurrent run creates nothing (None)."""
    steps = list(state.sequence.steps.order_by("number"))
    if state.step >= len(steps) or not _owner_allows(state.thread, steps[state.step]):
        return None
    text = pick_text(state, rng)
    if text is None or not _advance(state):
        return None
    thread, step = state.thread, steps[state.step]
    message = communicate(
        channel_idx=thread.channel.idx,
        template_key=step.template_key,
        recipient=_recipient(thread),
        context={**_previous_context(thread), "body": text.body},
        subject_ref=thread.subject_ref,
        requires_review=False,
        thread=thread,
    )
    ThreadPoolUsage.objects.get_or_create(thread=thread, text=text)
    Message.objects.filter(pk=message.pk).update(sequence_step=step.number)
    message.sequence_step = step.number
    if message.status in _STOP_REASONS:
        on_follow_up_finished(message, message.status)
    return message


class _ReceiverFailedError(Exception):
    pass


def _owner_allows(thread: Thread, step: SequenceStep) -> bool:
    """Asks the owner of the subject (`follow_up_requested`). Only a returned non-empty string vetoes: the sequence
    stops as `blocked`. A receiver that raises means "not now": its savepoint is rolled back, the error logged, and
    nothing changes (no follow-up, no stop, no step advance), so the next tick asks again."""
    try:
        reason = _ask_owner(thread, step)
    except _ReceiverFailedError as error:
        logger.error(
            "communicator follow-up of thread %s waits: a follow_up_requested receiver failed",
            thread.pk,
            exc_info=error.__cause__,
        )
        return False
    if not reason:
        return True
    stop_sequence(thread, SequenceStopReason.BLOCKED)
    logger.info("communicator follow-up of thread %s blocked by its subject: %s", thread.pk, reason)
    return False


def _ask_owner(thread: Thread, step: SequenceStep) -> str:
    """The first non-empty string a receiver returned; raises `_ReceiverFailedError` (savepoint rolled back) when
    a receiver raised."""
    with transaction.atomic():
        answers = follow_up_requested.send_robust(sender=Thread, thread=thread, step=step)
        if failed := next((answer for _, answer in answers if isinstance(answer, Exception)), None):
            raise _ReceiverFailedError() from failed
    return next((answer for _, answer in answers if isinstance(answer, str) and answer), "")


def _advance(state: ThreadSequenceState) -> bool:
    running = ThreadSequenceState.objects.filter(pk=state.pk, step=state.step, stopped_at=None)
    return bool(running.update(step=state.step + 1, next_due_at=None, modified_at=timezone.now()))


def pick_text(state: ThreadSequenceState, rng: random.Random) -> TextPool | None:
    """A random unused active text; the whole pool again with a warning once every text was used (C-27)."""
    texts = list(TextPool.objects.filter(sequence=state.sequence, is_active=True).order_by("pk"))
    if not texts:
        logger.warning("communicator sequence %s has no active texts", state.sequence.key)
        return None
    used = set(ThreadPoolUsage.objects.filter(thread=state.thread).values_list("text_id", flat=True))
    fresh = [text for text in texts if text.pk not in used]
    if not fresh:
        logger.warning("communicator thread %s used the whole pool of %s", state.thread_id, state.sequence.key)
    return rng.choice(fresh or texts)


def _last_templated(thread: Thread) -> Message | None:
    """The newest outbound message rendered from a template — a hand-written one has no context to carry on."""
    messages = Message.objects.filter(thread=thread, direction=Direction.OUT, template_version__isnull=False)
    return messages.order_by("-created_at", "-pk").first()


def _previous_context(thread: Thread) -> dict:
    last = _last_templated(thread)
    return dict(last.render_context) if last else {}


def _recipient(thread: Thread) -> RecipientData:
    last = _last_templated(thread)
    first_name, _, last_name = thread.recipient_name.partition(" ")
    language = thread.recipient_language.iso2.lower() if thread.recipient_language else ""
    footer = last.legal_footer if last else ""
    return RecipientData(
        email=thread.recipient_email, first_name=first_name, last_name=last_name, language=language, legal_footer=footer
    )
