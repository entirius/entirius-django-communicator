# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
import logging
import random
import smtplib
from datetime import date, datetime, timedelta
from unittest import mock

import pytest
from django.core import mail
from django.db import connection

from django_communicator.enums import SequenceStopReason, ThreadStatus
from django_communicator.models import (
    Channel,
    ClosedPeriod,
    Message,
    MessageTemplate,
    Sequence,
    SequenceStep,
    TextPool,
    Thread,
    ThreadPoolUsage,
    ThreadSequenceState,
)
from django_communicator.services import (
    clock_service,
    counter_service,
    review_service,
    send_service,
    sequence_service,
)
from django_communicator.signals import follow_up_requested, sequence_finished
from tests.conftest import MONDAY_10, WARSAW, api_url, approved_message

THURSDAY_10 = MONDAY_10 + timedelta(days=3)


@pytest.fixture
def sequence(channel) -> Sequence:
    sequence = Sequence.objects.create(channel=channel, key="followup")
    for number, days in ((1, 3), (2, 5)):
        SequenceStep.objects.create(sequence=sequence, number=number, days_after_previous=days, template_key="followup")
    for n in range(1, 4):
        TextPool.objects.create(sequence=sequence, body=f"TEST follow-up {n}/3")
    return sequence


@pytest.fixture
def body_template(channel):
    from tests.factories import make_static

    return make_static(channel, auto_approve=True, body="{body}")


def _sent_cold(sequence, email: str = "jan@example-shop-1.test", subject_ref: str = "send:1") -> ThreadSequenceState:
    cold = approved_message(email=email, subject_ref=subject_ref, footer="Footer.", context={"body": "Cold."})
    send_service.run_send_due()
    return sequence_service.start_sequence(cold.thread, sequence)


def test_C27_pool_exhausted_random_with_warning_seeded(policy, sandbox, body_template, sequence, caplog):
    state = _sent_cold(sequence)
    texts = list(sequence.texts.order_by("pk"))
    ThreadPoolUsage.objects.bulk_create(ThreadPoolUsage(thread=state.thread, text=t) for t in texts[:2])

    fresh = sequence_service.pick_text(state, random.Random(3))
    ThreadPoolUsage.objects.create(thread=state.thread, text=texts[2])
    with caplog.at_level(logging.WARNING):
        reused = [sequence_service.pick_text(state, random.Random(seed)) for seed in (1, 1, 2)]

    assert fresh == texts[2]
    assert reused[0] == reused[1] and {text.pk for text in reused} <= {text.pk for text in texts}
    assert "used the whole pool" in caplog.text


def test_C28_follow_up_references_chain_and_counter(policy, sandbox, body_template, sequence):
    state = _sent_cold(sequence)
    assert state.next_due_at == MONDAY_10 + timedelta(days=3)
    thursday = MONDAY_10 + timedelta(days=3)
    clock_service.set_override(policy.channel, thursday)

    created = sequence_service.run_follow_ups(random.Random(0))
    send_service.run_send_due()

    first, follow_up = mail.outbox
    state.refresh_from_db()
    assert created == 1 and follow_up.subject == "[SANDBOX] Hi Jan"
    assert follow_up.body.startswith("TEST follow-up") and follow_up.body.endswith("-- \nFooter.")
    assert follow_up.extra_headers["References"] == first.extra_headers["Message-ID"]
    assert follow_up.extra_headers["In-Reply-To"] == first.extra_headers["Message-ID"]
    assert counter_service.sent_on(policy.channel, thursday.date()) == 1
    assert (state.step, state.next_due_at) == (1, thursday + timedelta(days=7))  # 5 open days: Fri, Mon-Thu


def test_last_step_delivered_finishes_sequence(
    policy, sandbox, body_template, sequence, django_capture_on_commit_callbacks
):
    state = _sent_cold(sequence)
    ThreadSequenceState.objects.filter(pk=state.pk).update(step=2)
    finished = []
    sequence_finished.connect(lambda sender, thread, **kw: finished.append(thread.pk), weak=False, dispatch_uid="fin")

    with django_capture_on_commit_callbacks(execute=True):
        sequence_service.on_delivered(state.thread.messages.get())

    sequence_finished.disconnect(dispatch_uid="fin")
    state.refresh_from_db()
    assert (state.stop_reason, finished) == (SequenceStopReason.FINISHED, [state.thread.pk])
    assert sequence_service.run_follow_ups() == 0


def _create_follow_up(policy, state: ThreadSequenceState) -> Message:
    clock_service.set_override(policy.channel, THURSDAY_10)
    sequence_service.run_follow_ups(random.Random(0))
    state.refresh_from_db()
    return state.thread.messages.get(sequence_step=1)


def test_C28_failed_follow_up_stops_sequence(policy, sandbox, body_template, sequence):
    state = _sent_cold(sequence)
    follow_up = _create_follow_up(policy, state)

    with mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=smtplib.SMTPDataError(554, b"no")):
        send_service.run_send_due()

    state.refresh_from_db()
    follow_up.refresh_from_db()
    assert (follow_up.status, state.stop_reason, state.next_due_at) == ("failed", SequenceStopReason.FAILED, None)
    assert state.stopped_at is not None and sequence_service.run_follow_ups() == 0


def test_C28_rejected_follow_up_rearms(policy, sandbox, body_template, sequence, admin_api):
    state = _sent_cold(sequence)
    MessageTemplate.objects.filter(pk=body_template.pk).update(auto_approve=False)
    follow_up = _create_follow_up(policy, state)
    waiting = (follow_up.status, state.next_due_at)

    review_service.skip(follow_up, user=admin_api.user)

    state.refresh_from_db()
    assert waiting == ("review_required", None)
    assert (state.step, state.stopped_at, state.next_due_at) == (1, None, MONDAY_10 + timedelta(days=7))


def test_C28_edited_follow_up_keeps_step_and_rearms_on_reject(policy, sandbox, body_template, sequence, admin_api):
    state = _sent_cold(sequence)
    MessageTemplate.objects.filter(pk=body_template.pk).update(auto_approve=False)
    follow_up = _create_follow_up(policy, state)

    edited = review_service.edit(follow_up, subject="Hi again", body_text="TEST edited", user=admin_api.user)
    review_service.skip(edited, user=admin_api.user)

    state.refresh_from_db()
    assert (edited.parent_id, edited.sequence_step) == (follow_up.pk, 1)
    assert (state.step, state.stopped_at, state.next_due_at) == (1, None, MONDAY_10 + timedelta(days=7))


def test_follow_up_not_sent_after_reply_or_pause(policy, sandbox, body_template, sequence):
    replied = _sent_cold(sequence)
    paused = _sent_cold(sequence, "anna@example-shop-2.test", "send:2")
    clock_service.set_override(policy.channel, THURSDAY_10)
    created = sequence_service.run_follow_ups(random.Random(0))
    Thread.objects.filter(pk=replied.thread_id).update(status=ThreadStatus.REPLIED)
    sequence_service.pause_sequence(paused.thread)

    send_service.run_send_due()

    outcomes = sorted(Message.objects.filter(sequence_step=1).values_list("status", "failure_detail"))
    assert (created, len(mail.outbox)) == (2, 2)
    assert outcomes == [("skipped", "sequence_not_running"), ("skipped", "thread_replied")]


@pytest.mark.django_db(transaction=True)
def test_concurrent_schedule_creates_one_follow_up(policy, sandbox, body_template, sequence):
    state = _sent_cold(sequence)
    stale = ThreadSequenceState.objects.get(pk=state.pk)

    first = sequence_service.schedule_follow_up(state, random.Random(0))
    second = sequence_service.schedule_follow_up(stale, random.Random(1))

    assert first is not None and second is None
    assert Message.objects.filter(thread=state.thread, sequence_step__isnull=False).count() == 1


def test_follow_up_whose_text_was_deleted_meanwhile_retries_next_tick(policy, sandbox, body_template, sequence):
    state = _sent_cold(sequence)
    clock_service.set_override(policy.channel, THURSDAY_10)
    pick = sequence_service.pick_text

    def pick_then_deleted(state, rng):
        text = pick(state, rng)
        TextPool.objects.filter(pk=text.pk).delete()  # a concurrent text removal after the pick
        return text

    with connection.cursor() as cursor:  # the test transaction never commits: check the deferred FK at insert
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with mock.patch.object(sequence_service, "pick_text", pick_then_deleted):
        assert sequence_service.run_follow_ups(random.Random(0)) == 0

    state.refresh_from_db()
    assert (state.step, state.next_due_at) == (0, THURSDAY_10)
    assert not Message.objects.filter(thread=state.thread, sequence_step__isnull=False).exists()
    assert sequence_service.run_follow_ups(random.Random(0)) == 1


# Autostart: a sequence flagged `autostart` starts by itself after the first templated delivery of a thread.


def _send_cold(email: str = "jan@example-shop-1.test", subject_ref: str = "send:1") -> Thread:
    cold = approved_message(email=email, subject_ref=subject_ref, footer="Footer.", context={"body": "Cold."})
    send_service.run_send_due()
    return Thread.objects.get(pk=cold.thread_id)


def test_autostart_sequence_starts_after_first_delivery(policy, sandbox, body_template, sequence):
    Sequence.objects.filter(pk=sequence.pk).update(autostart=True)

    thread = _send_cold()

    state = ThreadSequenceState.objects.get(thread=thread)
    assert (state.sequence_id, state.step, state.stopped_at) == (sequence.pk, 0, None)
    assert state.next_due_at == MONDAY_10 + timedelta(days=3)


def test_autostart_follow_up_is_scheduled_in_sandbox(policy, sandbox, body_template, sequence):
    Sequence.objects.filter(pk=sequence.pk).update(autostart=True)
    thread = _send_cold()
    clock_service.set_override(policy.channel, THURSDAY_10)

    created = sequence_service.run_follow_ups(random.Random(0))

    assert created == 1 and thread.messages.filter(sequence_step=1).exists()


def test_autostart_off_nothing_starts(policy, sandbox, body_template, sequence):
    thread = _send_cold()

    assert not ThreadSequenceState.objects.filter(thread=thread).exists()


def test_autostart_inactive_sequence_is_ignored(policy, sandbox, body_template, sequence):
    Sequence.objects.filter(pk=sequence.pk).update(autostart=True, is_active=False)

    thread = _send_cold()

    assert not ThreadSequenceState.objects.filter(thread=thread).exists()


def test_autostart_never_fires_for_a_template_less_message(policy, sandbox, body_template, sequence):
    Sequence.objects.filter(pk=sequence.pk).update(autostart=True)
    cold = approved_message(footer="Footer.", context={"body": "Cold."})
    Message.objects.filter(pk=cold.pk).update(template_version=None)

    send_service.run_send_due()

    assert not ThreadSequenceState.objects.filter(thread_id=cold.thread_id).exists()


def test_autostart_follow_up_delivery_does_not_restart_the_sequence(policy, sandbox, body_template, sequence):
    Sequence.objects.filter(pk=sequence.pk).update(autostart=True)
    thread = _send_cold()
    clock_service.set_override(policy.channel, THURSDAY_10)

    sequence_service.run_follow_ups(random.Random(0))
    send_service.run_send_due()

    state = ThreadSequenceState.objects.get(thread=thread)
    assert state.step == 1 and state.next_due_at == THURSDAY_10 + timedelta(days=7)


@pytest.mark.parametrize("reason", [SequenceStopReason.PAUSED, SequenceStopReason.FINISHED])
def test_autostart_never_restarts_a_thread_that_had_a_state(policy, sandbox, body_template, sequence, reason):
    Sequence.objects.filter(pk=sequence.pk).update(autostart=True)
    thread = _send_cold()
    sequence_service.stop_sequence(thread, reason)

    approved_message(footer="Footer.", context={"body": "Again."})
    send_service.run_send_due()

    assert ThreadSequenceState.objects.get(thread=thread).stop_reason == reason


def test_autostart_api_one_per_channel_and_patch(channel, admin_api):
    url = api_url("sequences/")
    body = {"key": "a", "autostart": True, "steps": [{"number": 1, "days_after_previous": 2, "template_key": "f"}]}
    first = admin_api.post(url, body, format="json")
    second = admin_api.post(url, {**body, "key": "b"}, format="json")
    other = admin_api.post(url, {**body, "key": "c", "autostart": False}, format="json")

    assert (first.status_code, second.status_code, other.status_code) == (201, 409, 201)
    assert first.json()["autostart"] is True
    detail = api_url(f"sequences/{other.json()['id']}/")
    assert admin_api.patch(detail, {"autostart": True}, format="json").status_code == 409
    released = admin_api.patch(api_url(f"sequences/{first.json()['id']}/"), {"autostart": False}, format="json")
    assert released.json()["autostart"] is False
    taken = admin_api.patch(detail, {"autostart": True, "is_active": False}, format="json").json()
    assert (taken["autostart"], taken["is_active"]) == (True, False)


def test_autostart_api_patch_rejects_unknown_fields(channel, admin_api, sequence):
    response = admin_api.patch(api_url(f"sequences/{sequence.pk}/"), {"key": "x"}, format="json")

    assert response.status_code == 400


# follow_up_requested: the owner of the subject may veto a follow-up before it is created.


def test_follow_up_requested_veto_stops_the_sequence_as_blocked(policy, sandbox, body_template, sequence):
    state = _sent_cold(sequence)
    clock_service.set_override(policy.channel, THURSDAY_10)
    asked = []

    def veto(sender, thread, step, **kwargs):
        asked.append((thread.pk, step.number))
        return "contact mode is not ai"

    follow_up_requested.connect(veto, weak=False, dispatch_uid="veto")
    try:
        created = sequence_service.run_follow_ups(random.Random(0))
    finally:
        follow_up_requested.disconnect(dispatch_uid="veto")

    state.refresh_from_db()
    assert (created, asked) == (0, [(state.thread_id, 1)])
    assert (state.stop_reason, state.step, state.next_due_at) == (SequenceStopReason.BLOCKED, 0, None)
    assert state.stopped_at is not None
    assert not state.thread.messages.filter(sequence_step__isnull=False).exists()
    assert sequence_service.run_follow_ups(random.Random(0)) == 0


@pytest.mark.parametrize("answer", [None, ""])
def test_follow_up_requested_empty_answer_allows_the_follow_up(policy, sandbox, body_template, sequence, answer):
    state = _sent_cold(sequence)
    clock_service.set_override(policy.channel, THURSDAY_10)
    follow_up_requested.connect(lambda sender, **kwargs: answer, weak=False, dispatch_uid="allow")
    try:
        created = sequence_service.run_follow_ups(random.Random(0))
    finally:
        follow_up_requested.disconnect(dispatch_uid="allow")

    state.refresh_from_db()
    assert (created, state.step, state.stopped_at) == (1, 1, None)


def _two_due_states(policy, sequence) -> tuple[ThreadSequenceState, ThreadSequenceState]:
    first = _sent_cold(sequence)
    second = _sent_cold(sequence, email="ola@example-shop-2.test", subject_ref="send:2")
    clock_service.set_override(policy.channel, THURSDAY_10)
    return first, second


@pytest.mark.parametrize("failure", ["raise", "db_error"])
def test_a_failing_receiver_only_postpones_its_thread(policy, sandbox, body_template, sequence, failure, caplog):
    first, second = _two_due_states(policy, sequence)

    def broken(sender, thread, step, **kwargs):
        if thread.pk != first.thread_id:
            return None
        if failure == "db_error":
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM no_such_table")
        raise RuntimeError("owner down")

    follow_up_requested.connect(broken, weak=False, dispatch_uid="broken")
    try:
        created = sequence_service.run_follow_ups(random.Random(0))
    finally:
        follow_up_requested.disconnect(dispatch_uid="broken")

    first_due = first.next_due_at
    first.refresh_from_db()
    second.refresh_from_db()
    assert created == 1 and second.step == 1
    assert (first.step, first.stopped_at, first.stop_reason, first.next_due_at) == (0, None, "", first_due)
    assert "follow_up_requested receiver failed" in caplog.text
    assert sequence_service.run_follow_ups(random.Random(0)) == 1  # the next tick asks again and creates it


def test_a_non_string_answer_never_vetoes(policy, sandbox, body_template, sequence):
    state = _sent_cold(sequence)
    clock_service.set_override(policy.channel, THURSDAY_10)
    follow_up_requested.connect(lambda sender, **kwargs: True, weak=False, dispatch_uid="truthy")
    try:
        created = sequence_service.run_follow_ups(random.Random(0))
    finally:
        follow_up_requested.disconnect(dispatch_uid="truthy")

    state.refresh_from_db()
    assert (created, state.step, state.stop_reason) == (1, 1, "")


def test_an_unexpected_error_in_one_thread_never_stops_the_run(policy, sandbox, body_template, sequence, caplog):
    first, second = _two_due_states(policy, sequence)
    pick = sequence_service.pick_text

    def picky(state, rng):
        if state.thread_id == first.thread_id:
            raise RuntimeError("boom")
        return pick(state, rng)

    with mock.patch.object(sequence_service, "pick_text", side_effect=picky):
        created = sequence_service.run_follow_ups(random.Random(0))

    first.refresh_from_db()
    assert (created, first.step) == (1, 0)
    assert "retried next tick" in caplog.text


def test_an_invalid_channel_locale_arms_in_calendar_days(policy, sandbox, body_template, sequence, caplog):
    state = _sent_cold(sequence)
    Channel.objects.filter(pk=policy.channel.pk).update(country="XX")
    thread = Thread.objects.select_related("channel").get(pk=state.thread_id)
    base = datetime(2026, 9, 18, 10, 0, tzinfo=WARSAW)  # a Friday

    due = sequence_service.due_after(thread.channel, base, 3)
    restarted = sequence_service.start_sequence(thread, sequence)

    assert due == base + timedelta(days=3)
    assert restarted.next_due_at is not None and "calendar days" in caplog.text


# Closed days (S6) and open-day delays (Q4).


def test_a_friday_mail_with_a_3_day_follow_up_is_due_on_wednesday(policy, sandbox, body_template, sequence):
    clock_service.set_override(policy.channel, MONDAY_10 + timedelta(days=4))

    state = _sent_cold(sequence)

    assert state.next_due_at == datetime(2026, 9, 23, 10, 0, tzinfo=WARSAW)


def test_the_due_date_skips_a_closed_period(policy, sandbox, body_template, sequence):
    ClosedPeriod.objects.create(policy=policy, start_date=date(2026, 9, 15), end_date=date(2026, 9, 16), label="Off")

    state = _sent_cold(sequence)

    assert state.next_due_at == datetime(2026, 9, 21, 10, 0, tzinfo=WARSAW)  # Thu 17, Fri 18, Mon 21


def test_no_follow_up_in_a_closed_period_then_on_the_first_open_day(policy, sandbox, body_template, sequence):
    state = _sent_cold(sequence)  # due Thursday 17 10:00
    ClosedPeriod.objects.create(policy=policy, start_date=date(2026, 9, 17), end_date=date(2026, 9, 21), label="Off")
    created = []
    for day in (17, 18, 19, 21, 22):
        clock_service.set_override(policy.channel, datetime(2026, 9, day, 10, 0, tzinfo=WARSAW))
        created.append(sequence_service.run_follow_ups(random.Random(0)))

    state.refresh_from_db()
    assert created == [0, 0, 0, 0, 1]
    assert state.step == 1


def test_no_follow_up_on_a_weekend_with_business_days_only(policy, sandbox, body_template, sequence):
    _sent_cold(sequence)
    clock_service.set_override(policy.channel, datetime(2026, 9, 19, 10, 0, tzinfo=WARSAW))

    assert sequence_service.run_follow_ups(random.Random(0)) == 0
