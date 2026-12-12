# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Results per template version (F5): `results_service.summarize` on a crafted set, and the two admin endpoints."""

from datetime import UTC, date, datetime

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext

from django_communicator.enums import Direction, FailureCode, MessageStatus, ReplyIntent, ReplyKind, ReplyMatch
from django_communicator.models import Channel, Message, MessageTemplate, Reply, Thread
from django_communicator.services import results_service, template_service
from tests.conftest import api_url
from tests.factories import ChannelFactory, make_static

DAY_1 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
DAY_2 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
DAY_3_LATE = datetime(2026, 12, 3, 23, 59, tzinfo=UTC)
DAY_4 = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
_counter = iter(range(1, 10_000))


def _new_version(template: MessageTemplate, body: str) -> MessageTemplate:
    template.body = body
    return template_service.save_template(template)


def _message(version, status: str, *, sent_at=None, reviewer=None, reviewed_at=None, **fields) -> Message:
    template = version.template
    n = next(_counter)
    thread = Thread.objects.create(channel=template.channel, subject_ref=f"r:{n}", recipient_email=f"p{n}@shop.test")
    review = {"reviewed_by": reviewer, "reviewed_at": reviewed_at}
    return Message.objects.create(
        thread=thread, status=status, template_version=version, sent_at=sent_at, **review, **fields
    )


def _reply(message: Message, intent: str = "", kind: str = ReplyKind.REPLY) -> Reply:
    n = next(_counter)
    return Reply.objects.create(
        channel=message.thread.channel,
        thread=message.thread,
        message=message,
        from_email=message.thread.recipient_email,
        kind=kind,
        intent=intent,
        matched_by=ReplyMatch.HEADER,
        inbound_message_id=f"<{n}@shop.test>",
        received_at=message.sent_at,
    )


@pytest.fixture
def reviewer(db):
    return get_user_model().objects.create_user(username="ola", is_staff=True)


@pytest.fixture
def crafted(channel, reviewer):
    """followup v1: 3 sent (2 replied: interested + unclassified twice on one), 1 bounce, 2 rejected with reasons,
    1 withdrawn; followup v2: 1 sent with a suspected opt-out; other v1: 1 sent on day 4; plus noise that never
    counts (composed, inbound, superseded, in review)."""
    followup = make_static(channel)
    v1 = followup.current_version
    v2 = _new_version(followup, "Second try.").current_version
    other = make_static(channel, key="other").current_version
    sent = [_message(v1, MessageStatus.SENT, sent_at=DAY_1) for _ in range(3)]
    _reply(sent[0], ReplyIntent.INTERESTED)
    _reply(sent[1])
    _reply(sent[1])
    _reply(sent[2], kind=ReplyKind.AUTO)
    _message(v1, MessageStatus.FAILED, sent_at=DAY_2, failure_code=FailureCode.BOUNCE)
    _message(v1, MessageStatus.REJECTED, reviewer=reviewer, reviewed_at=DAY_2, reject_reason="Too long")
    _message(v1, MessageStatus.REJECTED, reviewer=reviewer, reviewed_at=DAY_3_LATE, reject_reason="Too long")
    _message(v1, MessageStatus.REJECTED, reviewed_at=DAY_2, reject_reason="do not contact")  # withdrawn
    optout = _message(v2, MessageStatus.WOULD_SEND, sent_at=DAY_2)
    _reply(optout, ReplyIntent.UNSUBSCRIBE, kind=ReplyKind.SUSPECTED_OPTOUT)
    _message(other, MessageStatus.SENT, sent_at=DAY_4)
    _message(v1, MessageStatus.SENT, sent_at=DAY_1, composed=True)
    _message(v1, MessageStatus.SENT, sent_at=DAY_1, direction=Direction.IN)
    _message(v1, MessageStatus.SUPERSEDED)
    _message(v1, MessageStatus.REVIEW_REQUIRED)
    return {"v1": v1, "v2": v2, "other": other, "sent": sent}


def _rows(channel, **dates) -> dict[tuple[str, int], results_service.VersionResult]:
    results = results_service.summarize(Message.objects.filter(thread__channel=channel), **dates)
    return {(row.template_key, row.version_number): row for row in results}


def test_summarize_counts_per_template_version(channel, crafted):
    rows = _rows(channel)

    v1, v2, other = rows[("followup", 1)].counts, rows[("followup", 2)].counts, rows[("other", 1)].counts
    assert list(rows) == [("followup", 1), ("followup", 2), ("other", 1)]
    assert (v1.sent, v1.replied, v1.reply_rate, v1.bounces) == (4, 2, 50.0, 1)
    assert v1.replies == {"interested": 1, "unclassified": 2} and v1.replies_total == 3
    assert (v1.rejected, v1.reject_reasons, v1.optouts) == (2, {"Too long": 2}, 0)
    assert (v2.sent, v2.replied, v2.replies, v2.optouts) == (1, 1, {"unsubscribe": 1}, 1)
    assert (other.sent, other.replied, other.reply_rate) == (1, 0, 0.0)
    assert rows[("followup", 1)].language == "pl" and rows[("followup", 1)].version_id == crafted["v1"].pk


def test_the_date_range_is_inclusive_and_uses_send_and_review_days(channel, crafted):
    rows = _rows(channel, date_from=date(2026, 12, 2), date_to=date(2026, 12, 3))

    v1 = rows[("followup", 1)].counts
    assert set(rows) == {("followup", 1), ("followup", 2)}
    assert (v1.sent, v1.bounces, v1.replied, v1.replies) == (1, 1, 0, {})
    assert (v1.rejected, v1.reject_reasons) == (2, {"Too long": 2})
    assert _rows(channel, date_from=date(2026, 12, 4))[("other", 1)].counts.sent == 1
    assert ("other", 1) not in _rows(channel, date_to=date(2026, 12, 3))


def test_replies_are_dated_by_the_send_of_the_message_they_answer(channel, crafted):
    Reply.objects.update(received_at=DAY_4)

    v1 = _rows(channel, date_to=date(2026, 12, 1))[("followup", 1)].counts

    assert (v1.sent, v1.replied, v1.replies_total) == (3, 2, 3)


def test_total_adds_the_rows_and_recomputes_the_rate(channel, crafted):
    combined = results_service.total(results_service.summarize(Message.objects.filter(thread__channel=channel)))

    assert (combined.sent, combined.replied, combined.reply_rate) == (6, 3, 50.0)
    assert combined.replies == {"interested": 1, "unclassified": 2, "unsubscribe": 1}
    assert (combined.rejected, combined.bounces, combined.optouts) == (2, 1, 1)
    assert results_service.total([]).reply_rate is None


def test_summarize_runs_three_queries_whatever_the_size(channel, crafted):
    with CaptureQueriesContext(connection) as queries:
        results_service.summarize(Message.objects.filter(thread__channel=channel))

    assert len(queries) == 3


def test_summarize_takes_any_queryset_of_messages(channel, crafted):
    """The leads module passes the messages of one A/B arm."""
    arm = Message.objects.filter(pk__in=[message.pk for message in crafted["sent"][:2]])

    (row,) = results_service.summarize(arm)

    assert (row.template_key, row.counts.sent, row.counts.replied) == ("followup", 2, 2)


def test_template_results_endpoint(channel, crafted, admin_api):
    template = crafted["v1"].template

    body = admin_api.get(api_url(f"templates/{template.pk}/results/?date_from=2026-12-01&date_to=2026-12-03")).json()

    assert [row["version_number"] for row in body["results"]] == [1, 2]
    assert body["results"][0]["counts"] == {
        "sent": 4,
        "replied": 2,
        "reply_rate": 50.0,
        "replies_total": 3,
        "replies": {"interested": 1, "unclassified": 2},
        "rejected": 1,  # DAY_3_LATE is 00:59 on 4 Dec in the channel's Warsaw: outside the range
        "reject_reasons": {"Too long": 1},
        "bounces": 1,
        "optouts": 0,
    }
    assert (body["total"]["sent"], body["date_from"], body["date_to"]) == (5, "2026-12-01", "2026-12-03")


def test_channel_results_endpoint_lists_every_template_of_the_channel_only(channel, crafted, admin_api):
    elsewhere = ChannelFactory(idx="other-channel", default_language=channel.default_language)
    _message(make_static(elsewhere, key="elsewhere").current_version, MessageStatus.SENT, sent_at=DAY_1)

    body = admin_api.get(api_url("results/")).json()

    assert [row["template_key"] for row in body["results"]] == ["followup", "followup", "other"]
    assert body["total"]["sent"] == 6


def test_results_endpoints_refuse_bad_ranges_other_channels_and_non_staff(channel, crafted, admin_api, customer_api):
    template = crafted["v1"].template
    foreign = make_static(ChannelFactory(idx="other-channel", default_language=channel.default_language))

    reversed_range = admin_api.get(api_url("results/?date_from=2026-12-03&date_to=2026-12-01"))
    not_a_date = admin_api.get(api_url("results/?date_from=yesterday"))

    assert (reversed_range.status_code, not_a_date.status_code) == (400, 400)
    assert admin_api.get(api_url(f"templates/{foreign.pk}/results/")).status_code == 404
    assert admin_api.get(api_url(f"templates/{template.pk}/results/")).status_code == 200
    assert customer_api.get(api_url("results/")).status_code == 403
    assert customer_api.get(api_url(f"templates/{template.pk}/results/")).status_code == 403
    assert admin_api.get("/api/communicator/v2/admin/no-channel/results/").status_code == 404
    assert Channel.objects.count() == 2


def test_days_are_the_channel_days(channel, admin_api):
    version = make_static(channel).current_version
    _message(version, MessageStatus.SENT, sent_at=datetime(2026, 12, 1, 23, 30, tzinfo=UTC))  # 00:30 on 2 Dec, Warsaw

    def sent(day: str) -> int:
        body = admin_api.get(api_url(f"results/?date_from={day}&date_to={day}")).json()
        return body["total"]["sent"]

    assert (sent("2026-12-01"), sent("2026-12-02")) == (0, 1)
