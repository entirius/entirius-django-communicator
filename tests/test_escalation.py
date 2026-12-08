# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Escalating a draft in review: the action, the queues, the target's actions, the notification, the journal."""

from importlib.util import find_spec

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from django_communicator.enums import MessageStatus
from django_communicator.models import Channel, Escalation, Message
from django_communicator.services import review_service
from django_communicator.services.communicate_service import RecipientData, communicate
from tests.conftest import CHANNEL_IDX, api_url
from tests.factories import make_static

APPROVALS = "/api/communicator/v2/admin/approvals/"
NOTE = "Is this tone right for a manufacturer?"
needs_access = pytest.mark.skipif(not find_spec("django_access"), reason="django_access not installed")


def _user(username: str, **flags):
    names = {"first_name": username.capitalize(), "last_name": "Test"}
    return get_user_model().objects.create_user(username=username, **{**names, **flags})


def _client(user) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    client.user = user
    return client


@pytest.fixture
def mid(db):
    """A reviewer who may take escalated drafts whatever the access setup (a superuser)."""
    return _user("anna", is_staff=True, is_superuser=True)


@pytest.fixture
def mid_api(mid) -> APIClient:
    return _client(mid)


def _draft(email: str = "jan@example-shop-1.test", subject_ref: str = "bdd:1") -> Message:
    recipient = RecipientData(email=email, first_name="Jan", last_name="Kowalski", language="pl")
    return communicate(
        channel_idx=CHANNEL_IDX,
        template_key="followup",
        recipient=recipient,
        context={},
        subject_ref=subject_ref,
    )


@pytest.fixture
def draft(channel) -> Message:
    make_static(channel)
    message = _draft()
    assert message.status == MessageStatus.REVIEW_REQUIRED
    return message


def _escalate(client, message: Message, **body):
    return client.post(api_url(f"review/{message.pk}/escalate/"), {"note": NOTE, **body}, format="json")


def _ids(client, query: str = "") -> list[int]:
    return [row["id"] for row in client.get(api_url(f"review/{query}")).json()["results"]]


def test_escalate_stores_who_whom_when_and_why(draft, admin_api, mid):
    response = _escalate(admin_api, draft, to_user_id=mid.pk)

    escalation = response.json()["escalation"]
    assert response.status_code == 200
    assert (escalation["escalated_by_id"], escalation["escalated_to_id"]) == (admin_api.user.pk, mid.pk)
    assert (escalation["escalated_to"], escalation["note"]) == ("Anna Test", NOTE)
    assert escalation["created_at"]
    assert Message.objects.get(pk=draft.pk).escalation_id == escalation["id"]


def test_an_escalated_draft_leaves_every_queue_but_its_targets(draft, admin_api, mid, mid_api):
    other = _draft("ola@example-shop-2.test", "bdd:2")
    _escalate(admin_api, draft, to_user_id=mid.pk)

    assert _ids(admin_api) == [other.pk]
    assert _ids(admin_api, "?escalated=only") == [draft.pk]
    assert _ids(admin_api, "?escalated=me") == []
    assert _ids(mid_api, "?escalated=me") == [draft.pk]
    assert sorted(_ids(admin_api, "?escalated=all")) == sorted([draft.pk, other.pk])
    assert admin_api.get(api_url("review/next/")).json()["id"] == other.pk
    assert mid_api.get(api_url("review/next/?escalated=me")).json()["id"] == draft.pk


def test_the_approval_inbox_leaves_escalated_drafts_out(draft, admin_api, mid, mid_api):
    _escalate(admin_api, draft, to_user_id=mid.pk)

    mine = mid_api.get(f"{APPROVALS}?escalated=me").json()

    assert admin_api.get(APPROVALS).json()["count"] == 0
    assert [row["id"] for row in mine["results"]] == [draft.pk]
    assert mine["results"][0]["escalation"]["escalated_to_id"] == mid.pk


def test_the_channel_default_target_is_used_when_none_is_named(draft, admin_api, mid, channel):
    Channel.objects.filter(pk=channel.pk).update(escalation_target=mid)

    response = _escalate(admin_api, draft)

    assert response.json()["escalation"]["escalated_to_id"] == mid.pk


def test_without_a_default_a_target_must_be_named(draft, admin_api):
    response = _escalate(admin_api, draft)

    assert response.status_code == 400
    assert response.json()["details"][0]["field"] == "to_user_id"
    assert not Escalation.objects.exists()


@pytest.mark.parametrize(
    "flags",
    [{"is_staff": False}, {"is_staff": True, "is_active": False}],
    ids=["not staff", "inactive"],
)
def test_a_target_who_cannot_review_is_400(draft, admin_api, flags):
    target = _user("kate", **flags)

    response = _escalate(admin_api, draft, to_user_id=target.pk)

    assert response.status_code == 400
    assert Message.objects.get(pk=draft.pk).escalation_id is None


def test_an_unknown_target_or_the_escalator_is_400(draft, admin_api):
    assert _escalate(admin_api, draft, to_user_id=999999).status_code == 400
    assert _escalate(admin_api, draft, to_user_id=admin_api.user.pk).status_code == 400
    assert not Escalation.objects.exists()


def test_a_note_is_required(draft, admin_api, mid):
    response = admin_api.post(api_url(f"review/{draft.pk}/escalate/"), {"to_user_id": mid.pk}, format="json")

    assert response.status_code == 400


@needs_access
@pytest.mark.parametrize(("role", "status"), [("manager", 200), ("viewer", 400), (None, 400)])
def test_with_access_enforcing_the_target_needs_review_write(draft, admin_api, role, status):
    from django_access.models import Grant, Role

    target = _user("kate", is_staff=True)
    if role:
        Grant.objects.create(role=Role.objects.get(key=role), user=target)

    assert _escalate(admin_api, draft, to_user_id=target.pk).status_code == status


@needs_access
def test_with_the_access_gate_off_any_staff_person_is_a_target(draft, admin_api, settings):
    settings.ACCESS_GATE_MODE = "off"
    target = _user("kate", is_staff=True)

    assert _escalate(admin_api, draft, to_user_id=target.pk).status_code == 200


def test_only_a_draft_in_review_can_be_escalated(draft, admin_api, mid):
    admin_api.post(api_url(f"review/{draft.pk}/accept/"))

    response = _escalate(admin_api, draft, to_user_id=mid.pk)

    assert response.status_code == 409
    assert not Escalation.objects.exists()


def test_escalating_again_retargets_and_keeps_the_history(draft, admin_api, mid, mid_api):
    owner = _user("olek", is_staff=True, is_superuser=True)
    _escalate(admin_api, draft, to_user_id=mid.pk)

    response = _escalate(mid_api, draft, to_user_id=owner.pk, note="Your call.")

    assert response.json()["escalation"]["escalated_to_id"] == owner.pk
    assert _ids(mid_api, "?escalated=me") == []
    assert _ids(_client(owner), "?escalated=me") == [draft.pk]
    assert list(Escalation.objects.values_list("escalated_to", flat=True)) == [mid.pk, owner.pk]


@pytest.mark.parametrize("action", ["accept", "skip"])
def test_the_target_accepts_or_rejects_and_the_escalation_closes(draft, admin_api, mid, mid_api, action):
    _escalate(admin_api, draft, to_user_id=mid.pk)

    response = mid_api.post(api_url(f"review/{draft.pk}/{action}/"), {}, format="json")

    assert response.status_code == 200
    assert (response.json()["escalation"], response.json()["reviewed_by_id"]) == (None, mid.pk)
    assert Escalation.objects.filter(message=draft).count() == 1


def test_an_edit_by_the_target_keeps_the_draft_escalated(draft, admin_api, mid, mid_api):
    _escalate(admin_api, draft, to_user_id=mid.pk)

    edited = mid_api.post(api_url(f"review/{draft.pk}/edit/"), {"subject": "Hi", "body_text": "Better."}, format="json")

    new_id = edited.json()["id"]
    assert edited.json()["escalation"]["escalated_to_id"] == mid.pk
    assert _ids(mid_api, "?escalated=me") == [new_id]
    assert _ids(admin_api) == []


def test_a_withdrawn_draft_closes_its_escalation(draft, admin_api, mid, channel):
    _escalate(admin_api, draft, to_user_id=mid.pk)

    review_service.withdraw(channel, draft.thread.recipient_email, reason="do not contact")

    assert Message.objects.get(pk=draft.pk).escalation_id is None


def test_the_target_gets_a_personal_notification(draft, admin_api, mid, django_capture_on_commit_callbacks):
    from django_notifications.models import Channel as NotificationsChannel
    from django_notifications.models import Notification

    NotificationsChannel.objects.create(idx=CHANNEL_IDX, label="Sales")
    with django_capture_on_commit_callbacks(execute=True):
        _escalate(admin_api, draft, to_user_id=mid.pk)

    notification = Notification.objects.get()
    assert (notification.recipient_user_id, notification.recipient_role) == (mid.pk, "communicator_review")
    assert notification.subject_ref == f"communicator.Message:{draft.pk}"
    escalation = Escalation.objects.get()
    assert notification.title == f"Draft #{draft.pk} (followup) escalated to you, escalation #{escalation.pk}"
    assert notification.body == ""
    assert "jan@" not in notification.title and "Kowalski" not in notification.title


def test_every_escalation_notifies_even_within_the_dedup_window(
    draft, admin_api, mid, django_capture_on_commit_callbacks
):
    from django_notifications.models import Channel as NotificationsChannel
    from django_notifications.models import Notification

    NotificationsChannel.objects.create(idx=CHANNEL_IDX, label="Sales")
    owner = _user("olek", is_staff=True, is_superuser=True)
    with django_capture_on_commit_callbacks(execute=True):
        _escalate(admin_api, draft, to_user_id=mid.pk)
        _escalate(_client(owner), draft, to_user_id=mid.pk, note="Second look.")

    assert Notification.objects.filter(recipient_user_id=mid.pk).count() == 2


def test_a_lost_notification_never_undoes_the_escalation(
    draft, admin_api, mid, django_capture_on_commit_callbacks, caplog
):
    with django_capture_on_commit_callbacks(execute=True):
        response = _escalate(admin_api, draft, to_user_id=mid.pk)

    assert response.status_code == 200
    assert "personal alert lost" in caplog.text


def test_the_thread_timeline_shows_who_escalated_to_whom_and_why(draft, admin_api, mid):
    _escalate(admin_api, draft, to_user_id=mid.pk)
    admin_api.user.first_name, admin_api.user.last_name = "Jan", "Junior"
    admin_api.user.save()

    timeline = admin_api.get(api_url(f"threads/{draft.thread_id}/")).json()["timeline"]

    (entry,) = [entry for entry in timeline if entry["kind"] == "escalation"]
    assert (entry["message_id"], entry["escalation_note"], entry["direction"]) == (draft.pk, NOTE, "")
    assert (entry["escalated_by"], entry["escalated_to"]) == ("Jan Junior", "Anna Test")
    assert all(entry["escalated_to"] == "" for entry in timeline if entry["kind"] != "escalation")


def test_escalation_targets_list_reviewers_and_the_default(channel, admin_api, mid):
    _user("customer2")
    Channel.objects.filter(pk=channel.pk).update(escalation_target=mid)

    body = admin_api.get(api_url("review/escalation-targets/?search=ann")).json()

    assert body == {"results": [{"id": mid.pk, "username": "anna", "name": "Anna Test"}], "default_id": mid.pk}


def test_the_default_target_is_set_through_the_channel_settings(channel, admin_api, mid):
    url = api_url("channel/")
    set_ = admin_api.patch(url, {"escalation_target_id": mid.pk}, format="json")
    kept = admin_api.patch(url, {"mode": "dry_run"}, format="json")
    refused = admin_api.patch(url, {"escalation_target_id": 999999}, format="json")
    after_refusal = admin_api.get(url).json()["escalation_target_id"]
    cleared = admin_api.patch(url, {"escalation_target_id": None}, format="json")

    assert (set_.status_code, set_.json()["escalation_target"]) == (200, "Anna Test")
    assert kept.json()["escalation_target_id"] == mid.pk
    assert (refused.status_code, after_refusal) == (400, mid.pk)
    assert (cleared.json()["escalation_target_id"], cleared.json()["escalation_target"]) == (None, "")


def test_a_refused_mode_keeps_the_old_target(channel, admin_api, mid):
    url = api_url("channel/")

    response = admin_api.patch(url, {"escalation_target_id": mid.pk, "mode": "sandbox"}, format="json")

    assert response.status_code == 409
    assert Channel.objects.get(pk=channel.pk).escalation_target_id is None


def test_escalate_is_staff_only(draft, customer_api, mid):
    assert _escalate(customer_api, draft, to_user_id=mid.pk).status_code == 403


def test_gdpr_erase_scrubs_the_escalation_notes(draft, admin_api, mid):
    from django_communicator import gdpr

    _escalate(admin_api, draft, to_user_id=mid.pk)

    gdpr.gdpr_erase(draft.thread.recipient_email)

    assert Escalation.objects.get().note == "[erased]"


# An orphaned escalation: its target was deleted, deactivated or may no longer review.


@pytest.mark.parametrize("change", ["deactivated", "deleted", "not staff"])
def test_a_draft_whose_target_is_gone_is_back_in_the_default_queue(draft, admin_api, change):
    target = _user("kate", is_staff=True, is_superuser=True)
    _escalate(admin_api, draft, to_user_id=target.pk)
    if change == "deleted":
        target.delete()
    else:
        get_user_model().objects.filter(pk=target.pk).update(
            **{"is_active": False} if change == "deactivated" else {"is_staff": False}
        )

    assert _ids(admin_api) == [draft.pk]
    assert _ids(admin_api, "?escalated=only") == []
    assert admin_api.get(f"{APPROVALS}").json()["count"] == 1


@needs_access
def test_a_target_who_lost_the_review_permission_releases_the_draft(
    draft, admin_api, django_capture_on_commit_callbacks
):
    from django_access.models import Grant, Role

    target = _user("kate", is_staff=True)
    grant = Grant.objects.create(role=Role.objects.get(key="manager"), user=target)
    _escalate(admin_api, draft, to_user_id=target.pk)
    assert _ids(admin_api) == []

    with django_capture_on_commit_callbacks(execute=True):  # access invalidates its permission cache on commit
        grant.delete()

    assert _ids(admin_api) == [draft.pk]


def test_the_default_target_id_is_null_once_that_person_cannot_review(channel, admin_api, mid):
    Channel.objects.filter(pk=channel.pk).update(escalation_target=mid)
    get_user_model().objects.filter(pk=mid.pk).update(is_active=False)

    body = admin_api.get(api_url("review/escalation-targets/")).json()

    assert body["default_id"] is None


# Bulk approval and escalated drafts.


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_bulk_refuses_a_draft_escalated_to_someone_else(draft, admin_api, mid, mid_api, action):
    other = _draft("ola@example-shop-2.test", "bdd:2")
    _escalate(admin_api, draft, to_user_id=mid.pk)

    body = admin_api.post(f"{APPROVALS}bulk/", {"action": action, "ids": [draft.pk, other.pk]}, format="json").json()

    assert (body["done"], body["failed"]) == ([other.pk], {str(draft.pk): "escalated"})
    assert Message.objects.get(pk=draft.pk).status == MessageStatus.REVIEW_REQUIRED
    by_target = mid_api.post(f"{APPROVALS}bulk/", {"action": action, "ids": [draft.pk]}, format="json").json()
    assert by_target["done"] == [draft.pk]


def test_a_single_accept_by_another_reviewer_stays_allowed(draft, admin_api, mid):
    _escalate(admin_api, draft, to_user_id=mid.pk)

    response = admin_api.post(api_url(f"review/{draft.pk}/accept/"))

    assert (response.status_code, response.json()["escalation"]) == (200, None)


def test_bulk_takes_an_orphaned_escalation(draft, admin_api):
    target = _user("kate", is_staff=True, is_superuser=True)
    _escalate(admin_api, draft, to_user_id=target.pk)
    get_user_model().objects.filter(pk=target.pk).update(is_active=False)

    body = admin_api.post(f"{APPROVALS}bulk/", {"action": "approve", "ids": [draft.pk]}, format="json").json()

    assert body["done"] == [draft.pk]


# Failed and superseded versions inherit the escalation link; the filter applies to drafts in review only.


def test_failed_and_superseded_versions_are_listed_by_status(draft, admin_api, mid, mid_api):
    from django_communicator.services import message_service

    _escalate(admin_api, draft, to_user_id=mid.pk)
    failed = message_service.create_version(Message.objects.get(pk=draft.pk), status=MessageStatus.FAILED)
    edited = mid_api.post(api_url(f"review/{draft.pk}/edit/"), {"subject": "Hi", "body_text": "Better."}, format="json")

    assert failed.escalation_id is not None
    assert _ids(admin_api, "?status=failed") == [failed.pk]
    assert _ids(admin_api, "?status=superseded") == [draft.pk]
    assert _ids(admin_api) == [] and _ids(mid_api, "?escalated=me") == [edited.json()["id"]]
