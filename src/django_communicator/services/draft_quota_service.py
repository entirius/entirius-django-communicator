# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Daily quota of automated first drafts (S14): a percentage of the channel's daily sending cap, so one number
steers both. Communicator only counts; the caller (leads) asks `remaining_today` before it writes a rule draft and
keeps the rest waiting.

Cap of the day = `SendPolicy.daily_cap`, lowered to the sum of today's mailbox caps (`mailbox_service.effective_cap`,
warm-up included) of the mailboxes that can send now (`mailbox_service.send_hold` None: not paused, disabled or
needing a login) when every new thread sends from a capped one: such a default mailbox exists and every such mailbox
has a cap. A channel without a send policy sends nothing: cap 0.

Open day = `policy_service.is_business_day` on the channel-local day (not in a closed period; with
`business_days_only` not a weekend or a holiday of the channel country). On a day that is not open — and without a
send policy — the quota is 0, so drafts do not pile up in review while nothing leaves; `cap` still reports the
day's sending cap.

Automated first draft = an outbound message of the channel marked `automated` by its caller (`communicate(automated=
True)`: a rule or rotation draft, never a person's "draft from template"), version 1, not a sequence follow-up
(`sequence_step` empty), not `suppressed` (no draft was written), created on the channel-local day of the channel
clock.
"""

from datetime import date, datetime, time, timedelta
from typing import TypedDict

from django.db.models import QuerySet

from django_communicator.enums import Direction, MessageStatus
from django_communicator.models import Channel, Mailbox, Message, SendPolicy
from django_communicator.services import channel_service, clock_service, mailbox_service, policy_service


class QuotaStatus(TypedDict):
    cap: int
    open_day: bool
    percent: int
    quota: int
    used: int
    remaining: int


def remaining_today(channel_idx: str) -> int:
    """Automated first drafts the channel may still get today; never below 0. Raises `Channel.DoesNotExist`."""
    return quota_status(channel_idx)["remaining"]


def quota_status(channel_idx: str) -> QuotaStatus:
    """cap (today's sending cap), open_day (today is an open sending day), percent, quota = floor(cap × percent /
    100) on an open day else 0, used (automated first drafts created today), remaining = max(quota − used, 0).
    Raises `Channel.DoesNotExist` (and `policy_service.ChannelConfigError` for a bad stored country or timezone)."""
    channel = channel_service.get_channel(channel_idx)
    today = clock_service.now_for(channel).date()
    policy = policy_service.load_policy(channel)
    cap = daily_cap(policy, today)
    open_day = policy is not None and policy_service.is_business_day(policy, today)
    quota = cap * channel.draft_quota_percent // 100 if open_day else 0
    used = automated_first_drafts(channel, today).count()
    return {
        "cap": cap,
        "open_day": open_day,
        "percent": channel.draft_quota_percent,
        "quota": quota,
        "used": used,
        "remaining": max(quota - used, 0),
    }


def daily_cap(policy: SendPolicy | None, day: date) -> int:
    """The channel's sending cap on `day` (module docstring); 0 without a policy."""
    if policy is None:
        return 0
    mailbox_caps = _mailbox_caps(policy.channel, day)
    return policy.daily_cap if mailbox_caps is None else min(policy.daily_cap, sum(mailbox_caps))


def _mailbox_caps(channel: Channel, day: date) -> list[int] | None:
    """Today's caps of the mailboxes that can send now (`send_hold` None: not paused, disabled or needing a login);
    None when some new thread could send without a mailbox cap."""
    sending = [
        mailbox for mailbox in Mailbox.objects.filter(channel=channel) if mailbox_service.send_hold(mailbox) is None
    ]
    if not any(mailbox.is_default for mailbox in sending):
        return None
    caps = [mailbox_service.effective_cap(mailbox, day) for mailbox in sending]
    return None if None in caps else caps


def automated_first_drafts(channel: Channel, day: date) -> QuerySet[Message]:
    """`day` is a channel-clock day; `created_at` is wall clock, so the bounds move by the clock's offset (zero
    outside a development clock override)."""
    zone = clock_service.now_for(channel).tzinfo
    start = datetime.combine(day, time.min, tzinfo=zone) - clock_service.offset_for(channel)
    return Message.objects.filter(
        thread__channel=channel,
        direction=Direction.OUT,
        automated=True,
        version=1,
        sequence_step__isnull=True,
        created_at__gte=start,
        created_at__lt=start + timedelta(days=1),
    ).exclude(status=MessageStatus.SUPPRESSED)
