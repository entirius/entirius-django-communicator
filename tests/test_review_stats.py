# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""F13: review activity per person and channel-local day — accepted, edited, rejected, escalated."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model

from django_communicator.models import Channel, Escalation, Message
from django_communicator.services import escalation_service, review_service, review_stats_service
from django_communicator.services.communicate_service import RecipientData, communicate
from django_communicator.services.compose_service import compose
from tests.conftest import CHANNEL_IDX
from tests.factories import make_static

WARSAW = ZoneInfo("Europe/Warsaw")
MONDAY = date(2026, 9, 14)
TUESDAY = date(2026, 9, 15)
FOOTER = "Example Sp. z o.o., KRS 0000000000"
ZERO = {"accepted": 0, "edited": 0, "rejected": 0, "escalated": 0}


def _user(username: str):
    return get_user_model().objects.create_user(username=username, is_staff=True, is_superuser=True)


@pytest.fixture
def anna(db):
    return _user("anna")


@pytest.fixture
def piotr(db):
    return _user("piotr")


@pytest.fixture
def drafts(channel):
    make_static(channel)
    counter = iter(range(1, 100))

    def make() -> Message:
        number = next(counter)
        recipient = RecipientData(
            email=f"jan{number}@example-shop-1.test",
            first_name="Jan",
            last_name="K",
            language="pl",
            legal_footer=FOOTER,
        )
        return communicate(
            channel_idx=CHANNEL_IDX, template_key="followup", recipient=recipient, context={}, subject_ref=f"s:{number}"
        )

    return make


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=WARSAW)


def _move(message: Message, **stamps) -> None:
    Message.objects.filter(pk=message.pk).update(**stamps)


def _stats(date_from: date = MONDAY, date_to: date = TUESDAY) -> dict:
    return review_stats_service.per_person_day(CHANNEL_IDX, date_from, date_to)


def test_each_review_action_counts_for_its_person_and_day(drafts, anna, piotr):
    accepted = review_service.accept(drafts(), user=anna)
    edited = review_service.edit(drafts(), subject="Hi", body_text="Edited by hand.", user=anna)
    review_service.accept(edited, user=piotr)
    rejected = review_service.skip(drafts(), user=piotr, reason="Not a fit")
    escalated = drafts()
    escalation_service.escalate(escalated, user=anna, target_id=piotr.pk, note="Tone?")
    _move(accepted, reviewed_at=_at(MONDAY, 10))
    _move(edited, created_at=_at(MONDAY, 11), reviewed_at=_at(TUESDAY, 9))
    _move(rejected, reviewed_at=_at(TUESDAY, 9))
    Escalation.objects.update(created_at=_at(TUESDAY, 12))

    assert _stats() == {
        (anna.pk, MONDAY): {**ZERO, "accepted": 1, "edited": 1},
        (anna.pk, TUESDAY): {**ZERO, "escalated": 1},
        (piotr.pk, TUESDAY): {**ZERO, "accepted": 1, "rejected": 1},
    }


def test_the_day_is_read_in_the_channel_timezone(drafts, anna):
    late = review_service.accept(drafts(), user=anna)
    after_midnight = review_service.accept(drafts(), user=anna)
    _move(late, reviewed_at=_at(MONDAY, 23, 30))  # 21:30 UTC
    _move(after_midnight, reviewed_at=_at(TUESDAY, 0, 30))  # 22:30 UTC on Monday

    stats = _stats()

    assert (stats[(anna.pk, MONDAY)]["accepted"], stats[(anna.pk, TUESDAY)]["accepted"]) == (1, 1)


def test_days_outside_the_range_are_left_out(drafts, anna):
    before = review_service.accept(drafts(), user=anna)
    after = review_service.accept(drafts(), user=anna)
    _move(before, reviewed_at=_at(date(2026, 9, 13), 23))
    _move(after, reviewed_at=_at(date(2026, 9, 16), 0))

    assert _stats() == {}


def test_withdrawn_auto_approved_and_hand_written_messages_do_not_count(drafts, channel, anna):
    review_service.withdraw(channel, drafts().thread.recipient_email, reason="suppressed")
    make_static(channel, key="auto", auto_approve=True)
    recipient = RecipientData(email="ola@example-shop-2.test", first_name="Ola", last_name="K", language="pl")
    communicate(
        channel_idx=CHANNEL_IDX,
        template_key="auto",
        recipient=recipient,
        context={},
        subject_ref="auto:1",
        requires_review=False,
    )
    compose(
        channel_idx=CHANNEL_IDX,
        recipient=RecipientData(email="ewa@example-shop-3.test", first_name="Ewa", legal_footer=FOOTER),
        subject="Call",
        body_text="Hello.",
        subject_ref="c:1",
        author=anna,
    )
    Message.objects.update(created_at=_at(MONDAY, 10), reviewed_at=_at(MONDAY, 10))

    assert _stats() == {}


def test_four_aggregate_queries(drafts, anna, django_assert_num_queries):
    for _ in range(3):
        review_service.accept(drafts(), user=anna)
    Message.objects.update(reviewed_at=_at(MONDAY, 10))

    with django_assert_num_queries(5):  # the channel, then one query per count
        stats = _stats()

    assert stats == {(anna.pk, MONDAY): {**ZERO, "accepted": 3}}


def test_reversed_range_raises(channel):
    with pytest.raises(ValueError):
        _stats(TUESDAY, MONDAY)


def test_unknown_channel_raises(db):
    with pytest.raises(Channel.DoesNotExist):
        review_stats_service.per_person_day("nope", MONDAY, TUESDAY)
