# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Results per template version: what was sent, how recipients replied (by class), what reviewers rejected and why.

A public service for other modules: `summarize(messages)` takes any queryset of messages (one channel, one template,
the drafts of one A/B arm) and counts the outbound messages rendered from a template; hand-written messages
(`compose()`) and inbound mail are left out. Follow-ups count under the template of their step.

- `sent`: delivered (`sent`, `would_send`, and a hard bounce, which was delivered first), by `sent_at`.
- `replies`: human replies (`reply`, `suspected_optout`) attached to a sent message of the version, by class
  (`Reply.intent`, blank = `unclassified`); `replied`: sent messages with at least one; `reply_rate` = replied / sent,
  percent. A reply matched by its sender only (no message) is not attributed. Dated by the send of the message.
- `rejected`: drafts a reviewer rejected or skipped (a withdrawn draft has no reviewer and is not counted), by
  `reviewed_at`; `reject_reasons` groups them by their reason (blank = no reason given).
- `bounces`: delivered messages that hard bounced; `optouts`: suspected opt-out replies. Both dated by the send.

`date_from` / `date_to` are inclusive days read in `zone` — the channel's time zone for a channel's results (the
admin views pass it); without one the server time zone (`TIME_ZONE`). Three queries whatever the size.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo

from django.db.models import Count, Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from django_communicator.enums import Direction, FailureCode, MessageStatus, ReplyKind
from django_communicator.models import Channel, Message, Reply

UNCLASSIFIED = "unclassified"
HUMAN_REPLY_KINDS = (ReplyKind.REPLY, ReplyKind.SUSPECTED_OPTOUT)
_DELIVERED = Q(status__in=(MessageStatus.SENT, MessageStatus.WOULD_SEND)) | Q(
    status=MessageStatus.FAILED, failure_code=FailureCode.BOUNCE
)
_BOUNCED = Q(status=MessageStatus.FAILED, failure_code=FailureCode.BOUNCE)
_REJECTED = Q(status=MessageStatus.REJECTED, reviewed_by__isnull=False)
_IDENTITY = {
    "template_version": "version_id",
    "template_version__number": "version_number",
    "template_version__template": "template_id",
    "template_version__template__key": "template_key",
    "template_version__template__audience": "audience",
    "template_version__template__language__iso2": "language",
}


@dataclass
class Counts:
    sent: int = 0
    replied: int = 0
    replies: dict[str, int] = field(default_factory=dict)
    rejected: int = 0
    reject_reasons: dict[str, int] = field(default_factory=dict)
    bounces: int = 0
    optouts: int = 0

    @property
    def replies_total(self) -> int:
        return sum(self.replies.values())

    @property
    def reply_rate(self) -> float | None:
        """Percent of sent messages with a human reply, two decimals; None when nothing was sent."""
        return round(self.replied * 100 / self.sent, 2) if self.sent else None

    def add(self, other: "Counts") -> None:
        self.sent += other.sent
        self.replied += other.replied
        self.rejected += other.rejected
        self.bounces += other.bounces
        self.optouts += other.optouts
        _merge(self.replies, other.replies)
        _merge(self.reject_reasons, other.reject_reasons)


@dataclass
class VersionResult:
    """One template version; `language` is the ISO 639-1 code in lower case."""

    template_id: int
    template_key: str
    language: str
    audience: str
    version_id: int
    version_number: int
    counts: Counts = field(default_factory=Counts)


def summarize(
    messages: QuerySet[Message],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    zone: tzinfo | None = None,
) -> list[VersionResult]:
    """Results per template version of `messages`, ordered by template key, language, audience and version number.

    A version with nothing sent, replied, bounced or rejected in the range is left out.
    """
    base = messages.filter(direction=Direction.OUT, composed=False, template_version__isnull=False)
    zone = zone or timezone.get_current_timezone()
    sent_in_range = _DELIVERED & _day_range("sent_at", (date_from, date_to), zone)
    rejected_in_range = _REJECTED & _day_range("reviewed_at", (date_from, date_to), zone)
    results = _counted(base, sent_in_range, rejected_in_range)
    _add_reject_reasons(results, base.filter(rejected_in_range))
    _add_replies(results, base.filter(sent_in_range))
    rows = [result for result in results.values() if _active(result.counts)]
    return sorted(rows, key=lambda r: (r.template_key, r.language, r.audience, r.version_number))


def channel_messages(channel: Channel) -> QuerySet[Message]:
    """Every message of the channel: the input of `summarize` for a channel's results."""
    return Message.objects.filter(thread__channel=channel)


def total(results: list[VersionResult]) -> Counts:
    """The counts of every row added up; the reply rate is recomputed from the sums."""
    combined = Counts()
    for result in results:
        combined.add(result.counts)
    return combined


def _counted(base: QuerySet[Message], sent: Q, rejected: Q) -> dict[int, VersionResult]:
    rows = (
        base.filter(sent | rejected)
        .order_by()
        .values(*_IDENTITY)
        .annotate(
            sent=Count("pk", filter=sent),
            replied=Count("pk", filter=sent & Q(_has_reply())),
            bounces=Count("pk", filter=sent & _BOUNCED),
            rejected=Count("pk", filter=rejected),
        )
    )
    results = {}
    for row in rows:
        identity = {name: row[source] for source, name in _IDENTITY.items()}
        identity["language"] = (identity["language"] or "").lower()
        counts = Counts(**{name: row[name] for name in ("sent", "replied", "bounces", "rejected")})
        results[row["template_version"]] = VersionResult(**identity, counts=counts)
    return results


def _add_reject_reasons(results: dict[int, VersionResult], rejected: QuerySet[Message]) -> None:
    grouped = rejected.order_by().values("template_version", "reject_reason").annotate(n=Count("pk"))
    for row in grouped:
        results[row["template_version"]].counts.reject_reasons[row["reject_reason"]] = row["n"]


def _add_replies(results: dict[int, VersionResult], sent: QuerySet[Message]) -> None:
    """Human replies by class (and the suspected opt-outs among them) per version — one query over the replies."""
    replies = Reply.objects.filter(message__in=sent.values("pk"), kind__in=HUMAN_REPLY_KINDS).order_by()
    grouped = replies.values("message__template_version", "kind", "intent").annotate(n=Count("pk"))
    for row in grouped:
        counts = results[row["message__template_version"]].counts
        _merge(counts.replies, {row["intent"] or UNCLASSIFIED: row["n"]})
        if row["kind"] == ReplyKind.SUSPECTED_OPTOUT:
            counts.optouts += row["n"]


def _has_reply() -> Exists:
    return Exists(Reply.objects.filter(message=OuterRef("pk"), kind__in=HUMAN_REPLY_KINDS))


def _day_range(name: str, days: tuple[date | None, date | None], zone: tzinfo) -> Q:
    """`name` set and within the days (inclusive), each day from its midnight in `zone`."""
    date_from, date_to = days
    bounds = Q(**{f"{name}__isnull": False})
    if date_from is not None:
        bounds &= Q(**{f"{name}__gte": datetime.combine(date_from, time.min, tzinfo=zone)})
    if date_to is not None:
        bounds &= Q(**{f"{name}__lt": datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=zone)})
    return bounds


def _active(counts: Counts) -> bool:
    return bool(counts.sent or counts.rejected or counts.replies)


def _merge(into: dict[str, int], other: dict[str, int]) -> None:
    for key, n in other.items():
        into[key] = into.get(key, 0) + n
