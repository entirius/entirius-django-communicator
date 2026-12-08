# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Closed periods of a send policy: closed days send nothing, open-day arithmetic, the admin API."""

from datetime import date, datetime, timedelta

import pytest
from django.core import mail

from django_communicator.models import ClosedPeriod, SendPolicy
from django_communicator.services import clock_service, policy_service, send_service, sequence_service
from tests.conftest import WARSAW, api_url, approved_message


def _at(*args) -> datetime:
    return datetime(*args, tzinfo=WARSAW)


def _close(policy: SendPolicy, start: date, end: date, label: str = "Break") -> ClosedPeriod:
    return ClosedPeriod.objects.create(policy=policy, start_date=start, end_date=end, label=label)


def _loaded(policy: SendPolicy) -> SendPolicy:
    return policy_service.load_policy(policy.channel)


def test_a_closed_period_is_not_a_business_day_and_the_next_slot_skips_it(policy):
    _close(policy, date(2026, 9, 15), date(2026, 9, 17))
    policy = _loaded(policy)

    assert not policy_service.is_business_day(policy, date(2026, 9, 15))
    assert not policy_service.is_business_day(policy, date(2026, 9, 17))
    assert policy_service.is_business_day(policy, date(2026, 9, 18))
    assert not policy_service.is_open(policy, _at(2026, 9, 16, 10, 0))
    assert policy_service.next_slot(policy, _at(2026, 9, 14, 17, 0)) == _at(2026, 9, 18, 8, 0)


def test_a_closed_period_closes_even_without_business_days_only(policy):
    SendPolicy.objects.filter(pk=policy.pk).update(business_days_only=False)
    _close(policy, date(2026, 9, 19), date(2026, 9, 19))
    policy = _loaded(policy)

    assert policy_service.is_business_day(policy, date(2026, 9, 20))  # a Sunday is open here
    assert not policy_service.is_business_day(policy, date(2026, 9, 19))


def test_mail_due_in_a_closed_period_waits_for_the_first_open_day(policy, sandbox, static_template):
    _close(policy, date(2026, 9, 15), date(2026, 9, 17))
    clock_service.set_override(policy.channel, _at(2026, 9, 16, 10, 0))
    message = approved_message()

    counts = send_service.run_send_due()

    message.refresh_from_db()
    assert (counts["deferred"], message.status, len(mail.outbox)) == (1, "approved", 0)
    assert send_service.next_slot_for(message, _loaded(policy)) == _at(2026, 9, 18, 8, 0)
    clock_service.set_override(policy.channel, _at(2026, 9, 18, 8, 0))
    assert send_service.run_send_due()["sent"] == 1


@pytest.mark.parametrize(
    ("at", "days", "due"),
    [
        (_at(2026, 9, 18, 10, 0), 3, _at(2026, 9, 23, 10, 0)),  # Friday + 3 open days = Wednesday, never Monday
        (_at(2026, 9, 14, 10, 0), 3, _at(2026, 9, 17, 10, 0)),  # Monday + 3 = Thursday
        (_at(2026, 9, 14, 10, 0), 0, _at(2026, 9, 14, 10, 0)),
        (_at(2026, 11, 10, 9, 0), 1, _at(2026, 11, 12, 9, 0)),  # PL Independence Day is not counted
    ],
)
def test_open_days_skip_weekends_and_holidays(policy, at, days, due):
    assert policy_service.add_open_days(_loaded(policy), at, days) == due


def test_open_days_skip_closed_periods(policy):
    _close(policy, date(2026, 9, 21), date(2026, 9, 22))

    assert policy_service.add_open_days(_loaded(policy), _at(2026, 9, 18, 10, 0), 3) == _at(2026, 9, 25, 10, 0)


def test_without_business_days_only_open_days_are_calendar_days(policy):
    SendPolicy.objects.filter(pk=policy.pk).update(business_days_only=False)

    assert policy_service.add_open_days(_loaded(policy), _at(2026, 9, 18, 10, 0), 3) == _at(2026, 9, 21, 10, 0)


def test_without_a_policy_follow_up_delays_are_calendar_days(channel):
    base = _at(2026, 9, 18, 10, 0)

    assert sequence_service.due_after(channel, base, 3) == base + timedelta(days=3)


# Admin API: policy/closed-periods/


BODY = {"start_date": "2026-12-20", "end_date": "2027-01-06", "label": "Christmas break"}


def test_closed_periods_crud(policy, admin_api):
    created = admin_api.post(api_url("policy/closed-periods/"), BODY, format="json")
    url = api_url(f"policy/closed-periods/{created.json()['id']}/")
    replaced = admin_api.put(url, {**BODY, "end_date": "2027-01-03"}, format="json")
    listed = admin_api.get(api_url("policy/closed-periods/")).json()
    shown = admin_api.get(api_url("policy/")).json()["closed_periods"]
    deleted = admin_api.delete(url)

    assert created.status_code == 201
    assert created.json() == {"id": created.json()["id"], **BODY}
    assert (replaced.status_code, replaced.json()["end_date"]) == (200, "2027-01-03")
    assert listed["results"] == shown == [replaced.json()]
    assert (deleted.status_code, ClosedPeriod.objects.count()) == (204, 0)
    assert admin_api.get(url).status_code == 404


def test_closed_periods_are_listed_by_start_date(policy, admin_api):
    for start in ("2027-04-03", "2026-12-20"):
        admin_api.post(
            api_url("policy/closed-periods/"), {**BODY, "start_date": start, "end_date": start}, format="json"
        )

    starts = [row["start_date"] for row in admin_api.get(api_url("policy/closed-periods/")).json()["results"]]

    assert starts == ["2026-12-20", "2027-04-03"]


def test_putting_the_policy_keeps_its_closed_periods(policy, admin_api):
    _close(policy, date(2026, 12, 20), date(2027, 1, 6))
    body = {"daily_cap": 5, "windows": [{"start_time": "09:00", "end_time": "12:00"}]}

    response = admin_api.put(api_url("policy/"), body, format="json")

    assert [row["label"] for row in response.json()["closed_periods"]] == ["Break"]


@pytest.mark.parametrize(
    "body",
    [
        {**BODY, "end_date": "2026-12-19"},
        {**BODY, "label": ""},
        {"start_date": "2026-12-20", "end_date": "2027-01-06"},
        {**BODY, "policy": 1},
    ],
)
def test_a_bad_closed_period_is_400(policy, admin_api, body):
    response = admin_api.post(api_url("policy/closed-periods/"), body, format="json")

    assert (response.status_code, ClosedPeriod.objects.count()) == (400, 0)


def test_closed_periods_need_a_policy(channel, admin_api):
    assert admin_api.get(api_url("policy/closed-periods/")).status_code == 404
    assert admin_api.post(api_url("policy/closed-periods/"), BODY, format="json").status_code == 404


def test_a_period_of_another_channel_is_404(policy, admin_api):
    from tests.factories import ChannelFactory

    other = SendPolicy.objects.create(channel=ChannelFactory(idx="other-channel"))
    foreign = _close(other, date(2026, 12, 20), date(2026, 12, 21))

    assert admin_api.get(api_url(f"policy/closed-periods/{foreign.pk}/")).status_code == 404
    assert admin_api.delete(api_url(f"policy/closed-periods/{foreign.pk}/")).status_code == 404


def test_closed_periods_are_staff_only(policy, customer_api):
    assert customer_api.get(api_url("policy/closed-periods/")).status_code == 403
