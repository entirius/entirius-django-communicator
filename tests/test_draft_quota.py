# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""F10 / S14: the daily quota of automated first drafts — cap, percent, open days, what counts, the API.

Every test with a policy runs on the frozen channel clock of the `policy` fixture (Monday 2026-09-14, 10:00 Warsaw),
never on the weekday the suite runs."""

from datetime import timedelta

import pytest

from django_communicator.enums import Direction, MessageStatus
from django_communicator.models import Channel, ClosedPeriod, Message, SendPolicy, Thread
from django_communicator.services import clock_service, draft_quota_service
from tests.conftest import CHANNEL_IDX, MONDAY_10, api_url
from tests.factories import make_mailbox

DAY = MONDAY_10.date()


def draft(channel: Channel, *, at=MONDAY_10, **fields) -> Message:
    """An automated outbound draft created at `at` on the channel clock (which stands at Monday 10:00): the stored
    `created_at` is wall clock, moved by the clock's offset."""
    thread, _ = Thread.objects.get_or_create(channel=channel, subject_ref="q:1", recipient_email="jan@shop.test")
    values = {"direction": Direction.OUT, "status": MessageStatus.REVIEW_REQUIRED, "automated": True, **fields}
    message = Message.objects.create(thread=thread, **values)
    Message.objects.filter(pk=message.pk).update(created_at=at - clock_service.offset_for(channel))
    return message


def test_default_quota_is_125_percent_of_the_policy_cap(policy):
    assert draft_quota_service.quota_status(CHANNEL_IDX) == {
        "cap": 10,
        "open_day": True,
        "percent": 125,
        "quota": 12,
        "used": 0,
        "remaining": 12,
    }


def test_only_automated_first_drafts_of_the_channel_day_count(policy):
    channel = policy.channel
    draft(channel)
    draft(channel, status=MessageStatus.APPROVED)
    draft(channel, status=MessageStatus.FAILED)
    draft(channel, at=MONDAY_10.replace(hour=0, minute=1))
    draft(channel, version=2)
    draft(channel, automated=False)  # a person's "draft from template", or hand-written
    draft(channel, sequence_step=1)
    draft(channel, status=MessageStatus.SUPPRESSED)
    draft(channel, direction=Direction.IN)
    draft(channel, at=MONDAY_10 - timedelta(days=1))
    draft(channel, at=MONDAY_10.replace(hour=0) - timedelta(minutes=1))  # 23:59 on Sunday, Warsaw

    assert draft_quota_service.quota_status(CHANNEL_IDX)["used"] == 4
    assert draft_quota_service.remaining_today(CHANNEL_IDX) == 8


def test_a_draft_written_now_counts_on_the_frozen_channel_clock(policy):
    thread = Thread.objects.create(channel=policy.channel, subject_ref="q:2", recipient_email="ola@shop.test")
    Message.objects.create(thread=thread, direction=Direction.OUT, status=MessageStatus.REVIEW_REQUIRED, automated=True)

    assert draft_quota_service.quota_status(CHANNEL_IDX)["used"] == 1


def test_remaining_never_goes_below_zero(policy):
    for _ in range(14):
        draft(policy.channel)

    assert draft_quota_service.remaining_today(CHANNEL_IDX) == 0


def test_percent_zero_means_no_drafts(policy):
    Channel.objects.filter(pk=policy.channel.pk).update(draft_quota_percent=0)

    assert draft_quota_service.quota_status(CHANNEL_IDX)["quota"] == 0


def test_quota_rounds_down(policy):
    SendPolicy.objects.filter(pk=policy.pk).update(daily_cap=7)
    Channel.objects.filter(pk=policy.channel.pk).update(draft_quota_percent=150)

    assert draft_quota_service.quota_status(CHANNEL_IDX)["quota"] == 10


def test_channel_without_a_send_policy_has_no_quota(channel):
    status = draft_quota_service.quota_status(CHANNEL_IDX)

    assert (status["cap"], status["open_day"], status["quota"]) == (0, False, 0)


# --- open days ---


def _closed_status() -> tuple:
    status = draft_quota_service.quota_status(CHANNEL_IDX)
    return status["cap"], status["open_day"], status["quota"], status["remaining"]


def test_a_weekend_has_no_quota(policy):
    clock_service.set_override(policy.channel, MONDAY_10 + timedelta(days=5))

    assert _closed_status() == (10, False, 0, 0)
    assert draft_quota_service.remaining_today(CHANNEL_IDX) == 0


def test_a_holiday_of_the_channel_country_has_no_quota(policy):
    clock_service.set_override(policy.channel, MONDAY_10.replace(month=11, day=11))  # Wednesday, Independence Day

    assert _closed_status() == (10, False, 0, 0)


def test_a_closed_period_has_no_quota(policy):
    ClosedPeriod.objects.create(policy=policy, start_date=DAY, end_date=DAY, label="Break")

    assert _closed_status() == (10, False, 0, 0)


def test_a_weekend_is_open_without_business_days_only(policy):
    SendPolicy.objects.filter(pk=policy.pk).update(business_days_only=False)
    clock_service.set_override(policy.channel, MONDAY_10 + timedelta(days=5))

    assert _closed_status() == (10, True, 12, 12)


def test_mailbox_warmup_lowers_the_cap_when_every_new_thread_sends_from_a_capped_mailbox(policy):
    make_mailbox(policy.channel, is_default=True, warmup_start_cap=2, warmup_step=1, warmup_started_on=DAY)
    make_mailbox(policy.channel, "piotr@mail.example.test", daily_cap=3)

    assert draft_quota_service.quota_status(CHANNEL_IDX)["cap"] == 5


def test_an_uncapped_mailbox_leaves_the_policy_cap(policy):
    make_mailbox(policy.channel, is_default=True, daily_cap=2)
    make_mailbox(policy.channel, "piotr@mail.example.test")

    assert draft_quota_service.quota_status(CHANNEL_IDX)["cap"] == 10


def test_without_a_default_mailbox_the_policy_cap_holds(policy):
    make_mailbox(policy.channel, daily_cap=2)

    assert draft_quota_service.quota_status(CHANNEL_IDX)["cap"] == 10


def test_mailboxes_that_cannot_send_do_not_count(policy):
    make_mailbox(policy.channel, is_default=True, daily_cap=4)
    make_mailbox(policy.channel, "piotr@mail.example.test", send_enabled=False)
    make_mailbox(policy.channel, "ewa@mail.example.test", paused_at=MONDAY_10)
    make_mailbox(policy.channel, "ola@mail.example.test", smtp_password="")  # needs a login

    assert draft_quota_service.quota_status(CHANNEL_IDX)["cap"] == 4


def test_api_says_why_the_quota_is_zero(policy, admin_api):
    clock_service.set_override(policy.channel, MONDAY_10 + timedelta(days=5))

    body = admin_api.get(api_url("drafts/quota/")).json()

    assert (body["open_day"], body["quota"]) == (False, 0)


def test_unknown_channel_raises(db):
    with pytest.raises(Channel.DoesNotExist):
        draft_quota_service.remaining_today("nope")


# --- API ---


def test_api_reads_the_quota(policy, admin_api):
    draft(policy.channel)

    response = admin_api.get(api_url("drafts/quota/"))

    assert (response.status_code, response.json()) == (
        200,
        {"cap": 10, "open_day": True, "percent": 125, "quota": 12, "used": 1, "remaining": 11},
    )


def test_api_unknown_channel_is_404(db, admin_api):
    assert admin_api.get("/api/communicator/v2/admin/nope/drafts/quota/").status_code == 404


def test_api_needs_staff(policy, customer_api):
    assert customer_api.get(api_url("drafts/quota/")).status_code == 403


def test_channel_settings_set_the_percent(policy, admin_api):
    response = admin_api.patch(api_url("channel/"), {"draft_quota_percent": 200}, format="json")

    assert (response.status_code, response.json()["draft_quota_percent"]) == (200, 200)
    assert admin_api.get(api_url("drafts/quota/")).json()["quota"] == 20


def test_channel_settings_keep_the_percent_when_omitted(policy, admin_api):
    admin_api.patch(api_url("channel/"), {"draft_quota_percent": 50}, format="json")

    response = admin_api.patch(api_url("channel/"), {"sandbox_mailbox": "sandbox@mail.example.test"}, format="json")

    assert response.json()["draft_quota_percent"] == 50


@pytest.mark.parametrize("value", [-1, 501, None])
def test_channel_settings_refuse_a_percent_out_of_range(policy, admin_api, value):
    response = admin_api.patch(api_url("channel/"), {"draft_quota_percent": value}, format="json")

    expected = 200 if value is None else 400
    assert response.status_code == expected
    policy.channel.refresh_from_db()
    assert policy.channel.draft_quota_percent == 125
