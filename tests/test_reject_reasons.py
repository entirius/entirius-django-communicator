# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""F18: the reason of a rejected draft — pick list, note, legacy free text, signals."""

import pytest

from django_communicator.models import Message
from django_communicator.services.communicate_service import RecipientData, communicate
from django_communicator.signals import company_skipped, message_skipped
from tests.conftest import CHANNEL_IDX, api_url
from tests.factories import make_static


@pytest.fixture
def drafts(channel):
    make_static(channel)

    def make(number: int) -> Message:
        recipient = RecipientData(email=f"jan{number}@example-shop-1.test", first_name="Jan", language="pl")
        return communicate(
            channel_idx=CHANNEL_IDX, template_key="followup", recipient=recipient, context={}, subject_ref=f"r:{number}"
        )

    return make


def test_reason_code_and_note_reach_the_message_and_both_signals(drafts, admin_api, django_capture_on_commit_callbacks):
    received = []
    message_skipped.connect(lambda sender, **kw: received.append(("message", kw["reason"], kw["note"])), weak=False,
                            dispatch_uid="f18m")  # fmt: skip
    company_skipped.connect(lambda sender, **kw: received.append(("company", kw["reason"], kw["note"])), weak=False,
                            dispatch_uid="f18c")  # fmt: skip
    first, second, third, fourth = (drafts(n) for n in range(4))
    try:
        with django_capture_on_commit_callbacks(execute=True):
            listed = admin_api.get(api_url("review/reject-reasons/")).json()["results"]
            no_note = admin_api.post(api_url(f"review/{first.pk}/skip/"), {"reason": "other"}, format="json")
            body = {"reason": "wrong_person", "note": "Ask for the owner."}
            coded = admin_api.post(api_url(f"review/{second.pk}/skip-company/"), body, format="json")
            legacy = admin_api.post(api_url(f"review/{third.pk}/skip/"), {"reason": "Too pushy"}, format="json")
            bulk = {"action": "reject", "ids": [fourth.pk], "reason": "duplicate"}
            admin_api.post("/api/communicator/v2/admin/approvals/bulk/", bulk, format="json")
    finally:
        message_skipped.disconnect(dispatch_uid="f18m")
        company_skipped.disconnect(dispatch_uid="f18c")

    assert [row["code"] for row in listed] == [
        "off_tone", "wrong_facts", "wrong_person", "not_a_fit", "duplicate", "other",
    ]  # fmt: skip
    assert [row["requires_note"] for row in listed][-1] is True
    assert no_note.status_code == 400
    assert (coded.json()["reject_reason"], coded.json()["review_notes"]) == ("wrong_person", "Ask for the owner.")
    assert (legacy.json()["reject_reason"], legacy.json()["review_notes"]) == ("other", "Too pushy")
    assert Message.objects.get(pk=fourth.pk).reject_reason == "duplicate"
    assert received == [
        ("message", "wrong_person", "Ask for the owner."),
        ("company", "wrong_person", "Ask for the owner."),
        ("message", "other", "Too pushy"),
        ("message", "duplicate", ""),
    ]
