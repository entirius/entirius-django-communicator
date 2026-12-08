# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""F11 / S13: a hand-written message forced out of the queue — past window, closed days and caps, still counted."""

from datetime import timedelta
from importlib.util import find_spec

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from django_communicator.enums import MessageStatus, SuppressionKind
from django_communicator.models import ClosedPeriod, Message, SendPolicy, Suppression
from django_communicator.services import clock_service, counter_service, review_service, send_service
from django_communicator.services.communicate_service import RecipientData, communicate
from django_communicator.services.compose_service import compose
from django_communicator.services.message_service import InvalidTransitionError
from tests.conftest import CHANNEL_IDX, MONDAY_10, api_url, approved_message
from tests.factories import make_mailbox, make_static

EMAIL = "jan@example-shop-1.test"
FOOTER = "Example Sp. z o.o., KRS 0000000000"
DAY = MONDAY_10.date()
needs_access = pytest.mark.skipif(not find_spec("django_access"), reason="django_access not installed")


def client_of(user) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return client


@pytest.fixture
def author(db):
    return get_user_model().objects.create_user(username="anna", first_name="Anna", last_name="Nowak", is_staff=True)


def write(author, **overrides) -> Message:
    recipient = RecipientData(email=EMAIL, first_name="Jan", last_name="Kowalski", language="pl", legal_footer=FOOTER)
    fields = {"subject": "Our call", "body_text": "Hello Jan,\n\nas promised.", "subject_ref": "send:1"}
    return compose(channel_idx=CHANNEL_IDX, recipient=recipient, author=author, **{**fields, **overrides})


def run() -> dict:
    return dict(send_service.run_send_due())


def at(policy: SendPolicy, moment) -> None:
    clock_service.set_override(policy.channel, moment)


def fill_channel_cap(policy: SendPolicy) -> None:
    for _ in range(policy.daily_cap):
        counter_service.reserve(policy.channel, DAY, policy.daily_cap)


# --- past time and volume ---


def test_after_hours_a_forced_message_leaves_on_the_next_run_and_counts(policy, sandbox, author):
    at(policy, MONDAY_10.replace(hour=20))
    message = write(author)
    assert run()["deferred"] == 1

    send_service.force_send(message, user=author)

    assert run()["sent"] == 1 and len(mail.outbox) == 1
    message.refresh_from_db()
    assert (message.status, message.forced_by, message.forced_at) == (
        MessageStatus.SENT,
        author,
        MONDAY_10.replace(hour=20),
    )
    assert counter_service.sent_on(policy.channel, DAY) == 1


def test_inside_a_closed_period_a_forced_message_leaves(policy, sandbox, author):
    ClosedPeriod.objects.create(policy=policy, start_date=DAY, end_date=DAY + timedelta(days=2), label="Break")
    message = write(author)
    assert run()["deferred"] == 1

    send_service.force_send(message, user=author)

    assert run()["sent"] == 1


def test_on_a_weekend_a_forced_message_leaves(policy, sandbox, author):
    at(policy, MONDAY_10 + timedelta(days=5))
    message = write(author)

    send_service.force_send(message, user=author)

    assert run()["sent"] == 1


def test_with_the_channel_cap_reached_a_forced_message_leaves_and_the_counter_grows(policy, sandbox, author):
    fill_channel_cap(policy)
    message = write(author)
    assert run()["deferred"] == 1

    send_service.force_send(message, user=author)

    assert run()["sent"] == 1
    assert counter_service.sent_on(policy.channel, DAY) == policy.daily_cap + 1


def test_with_the_mailbox_warmup_cap_reached_a_forced_message_leaves(policy, sandbox, author):
    mailbox = make_mailbox(policy.channel, user=author, warmup_start_cap=1, warmup_started_on=DAY)
    counter_service.reserve_mailbox(mailbox.pk, DAY, 1)
    message = write(author, mailbox_user_id=author.pk)
    assert run()["deferred"] == 1

    send_service.force_send(message, user=author)

    assert run()["sent"] == 1
    assert counter_service.mailbox_sent_on(mailbox.pk, DAY) == 2


def test_a_forced_message_counts_in_the_day_total_for_the_queue(policy, sandbox, author, static_template):
    SendPolicy.objects.filter(pk=policy.pk).update(daily_cap=1)
    at(policy, MONDAY_10.replace(hour=7))
    send_service.force_send(write(author), user=author)
    queued = approved_message(email="ola@example-shop-2.test", subject_ref="send:2")

    assert run()["sent"] == 1
    at(policy, MONDAY_10)
    assert run() == {"sent": 0, "would_send": 0, "failed": 0, "suppressed": 0, "deferred": 1}
    queued.refresh_from_db()
    assert queued.status == MessageStatus.APPROVED


def test_a_forced_message_does_not_use_up_the_run_budget(policy, sandbox, author, static_template):
    SendPolicy.objects.filter(pk=policy.pk).update(daily_cap=2)
    approved_message(email="ola@example-shop-2.test", subject_ref="send:2")
    send_service.force_send(write(author), user=author)

    assert run()["sent"] == 2


# --- what forcing does not bypass ---


def test_an_accepted_automated_draft_cannot_be_forced(policy, author):
    make_static(policy.channel)
    recipient = RecipientData(email=EMAIL, first_name="Jan", last_name="Kowalski", language="pl")
    draft = communicate(
        channel_idx=CHANNEL_IDX, template_key="followup", recipient=recipient, context={}, subject_ref="a"
    )
    message = review_service.accept(draft, user=author)

    with pytest.raises(send_service.ForceNotAllowedError):
        send_service.force_send(message, user=author)

    message.refresh_from_db()
    assert message.forced_at is None


def test_suppression_still_blocks_a_forced_message(policy, sandbox, author):
    message = write(author)
    send_service.force_send(message, user=author)
    Suppression.objects.create(channel=policy.channel, kind=SuppressionKind.EMAIL, value=EMAIL)

    assert run()["suppressed"] == 1 and mail.outbox == []
    assert counter_service.sent_on(policy.channel, DAY) == 0


def test_dry_run_mode_still_applies(policy, author):
    send_service.force_send(write(author), user=author)

    assert run()["would_send"] == 1 and mail.outbox == []


def test_a_sent_message_cannot_be_forced(policy, sandbox, author):
    message = write(author)
    run()
    message.refresh_from_db()

    with pytest.raises(InvalidTransitionError):
        send_service.force_send(message, user=author)


def test_next_slot_of_a_forced_message_is_now(policy, author):
    at(policy, MONDAY_10.replace(hour=20))
    message = send_service.force_send(write(author), user=author)

    assert send_service.next_slot_for(message, policy) == MONDAY_10.replace(hour=20)


# --- API ---


def test_api_force_marks_the_message_and_the_timeline(policy, sandbox, author):
    message = write(author)
    api = client_of(author)

    response = api.post(api_url(f"messages/{message.pk}/send-now/"), {"force": True}, format="json")

    body = response.json()
    assert response.status_code == 200
    assert (body["forced_by_id"], body["forced_at"]) == (author.pk, "2026-09-14T10:00:00+02:00")
    assert (body["composed"], body["created_by_id"]) == (True, author.pk)  # the CMS offers force to the author
    timeline = api.get(api_url(f"threads/{message.thread_id}/")).json()["timeline"]
    forced = [entry for entry in timeline if entry["kind"] == "forced"]
    assert [(entry["message_id"], entry["forced_by"]) for entry in forced] == [(message.pk, "Anna Nowak")]


@needs_access
def test_only_the_author_or_a_settings_writer_can_force(policy, author, admin_api):
    from django_access.models import Grant, Role

    message = write(author)
    url = api_url(f"messages/{message.pk}/send-now/")

    admin = get_user_model().objects.create_user(username="kate", is_staff=True)
    Grant.objects.create(role=Role.objects.get(key="administrator"), user=admin)

    refused = admin_api.post(url, {"force": True}, format="json")
    allowed = client_of(admin).post(url, {"force": True}, format="json")

    assert (refused.status_code, refused.json()["message"]) == (409, "only the author can force")
    assert (allowed.status_code, allowed.json()["forced_by_id"]) == (200, admin.pk)


def test_a_soft_bounced_message_waiting_for_its_retry_cannot_be_forced(policy, author):
    message = write(author)
    Message.objects.filter(pk=message.pk).update(bounce_retry_at=MONDAY_10 + timedelta(hours=4))
    message.refresh_from_db()

    with pytest.raises(send_service.RetryWaitError):
        send_service.force_send(message, user=author)


def test_api_without_force_keeps_the_old_behaviour(policy, author, admin_api):
    message = write(author)

    response = admin_api.post(api_url(f"messages/{message.pk}/send-now/"), {"force": False}, format="json")

    assert (response.status_code, response.json()["forced_at"]) == (200, None)


def test_api_refuses_to_force_an_automated_message(policy, static_template, admin_api):
    message = approved_message()

    response = admin_api.post(api_url(f"messages/{message.pk}/send-now/"), {"force": True}, format="json")

    assert response.status_code == 409
    assert response.json()["error"] == "FORCE_NOT_ALLOWED"


def test_api_rejects_an_unknown_field(policy, author, admin_api):
    message = write(author)

    response = admin_api.post(api_url(f"messages/{message.pk}/send-now/"), {"forced": True}, format="json")

    assert response.status_code == 400
