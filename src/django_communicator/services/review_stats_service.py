# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Review activity per person and channel-local day (F13): what each reviewer did with outbound drafts.

Counts, all for outbound messages of the channel, the day read in the channel timezone:

- `accepted`: drafts whose `reviewed_at` falls on the day with `reviewed_by` the person and a status other than
  `rejected` (accept stamps the reviewer; nothing moves an accepted message to `rejected`). Hand-written messages
  (`composed`) are approved by their author and never count.
- `edited`: versions the person wrote by hand in review (`edited_by_human`, not `composed`, `created_by` the person)
  created on the day. An edited version accepted by the same person counts once as edited and once as accepted.
- `rejected`: drafts whose `reviewed_at` falls on the day with status `rejected` and `reviewed_by` the person (skip,
  skip company, bulk reject). Drafts withdrawn because nobody may mail the recipient have no reviewer: not counted.
- `escalated`: `Escalation` rows created on the day with `escalated_by` the person.

A message keeps only its last review, so the counts read the current state: four aggregate queries, no per-message
work. A person or day with nothing has no key.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Count, Q, QuerySet
from django.db.models.functions import TruncDate

from django_communicator.enums import Direction, MessageStatus
from django_communicator.models import Escalation, Message
from django_communicator.services import channel_service

COUNTS = ("accepted", "edited", "rejected", "escalated")

Span = tuple[datetime, datetime]


def per_person_day(channel_idx: str, date_from: date, date_to: date) -> dict[tuple[int, date], dict[str, int]]:
    """{(user id, channel-local day): {accepted, edited, rejected, escalated}} for days `date_from` to `date_to`, both
    inclusive; every present key carries all four counts. Raises `Channel.DoesNotExist` and `ValueError` when
    `date_to` is before `date_from`."""
    if date_to < date_from:
        raise ValueError("date_to is before date_from")
    channel = channel_service.get_channel(channel_idx)
    zone = ZoneInfo(channel.timezone)
    span = (_midnight(date_from, zone), _midnight(date_to + timedelta(days=1), zone))
    outbound = Message.objects.filter(thread__channel=channel, direction=Direction.OUT)
    escalations = Escalation.objects.filter(message__thread__channel=channel)
    result: dict[tuple[int, date], dict[str, int]] = {}
    for name, rows in _queries(outbound, escalations, zone, span):
        for user_id, day, count in rows:
            result.setdefault((user_id, day), dict.fromkeys(COUNTS, 0))[name] = count
    return result


def _queries(outbound: QuerySet, escalations: QuerySet, zone: ZoneInfo, span: Span) -> list[tuple[str, QuerySet]]:
    reviewed = outbound.filter(composed=False)
    rejected = Q(status=MessageStatus.REJECTED)
    return [
        ("accepted", _grouped(reviewed.exclude(rejected), "reviewed_by", "reviewed_at", zone, span)),
        ("edited", _grouped(reviewed.filter(edited_by_human=True), "created_by", "created_at", zone, span)),
        ("rejected", _grouped(reviewed.filter(rejected), "reviewed_by", "reviewed_at", zone, span)),
        ("escalated", _grouped(escalations, "escalated_by", "created_at", zone, span)),
    ]


def _grouped(rows: QuerySet, user_field: str, at_field: str, zone: ZoneInfo, span: Span) -> QuerySet:
    """(user id, local day, count) of `rows` whose `at_field` lies in `span`; one GROUP BY query."""
    bounds = {f"{user_field}__isnull": False, f"{at_field}__gte": span[0], f"{at_field}__lt": span[1]}
    return (
        rows.filter(**bounds)
        .annotate(day=TruncDate(at_field, tzinfo=zone))
        .order_by()
        .values(user_field, "day")
        .annotate(count=Count("pk"))
        .values_list(user_field, "day", "count")
    )


def _midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=zone)
