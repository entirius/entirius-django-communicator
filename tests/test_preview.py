# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Prompt workbench, communicator part (F9): preview on unsaved version fields, nothing saved, cost reported."""

import json

import httpx
import pytest
from django.core.exceptions import ValidationError
from django_utils.toolbox.testing import CANNED_COMPLETION

from django_communicator.models import Message, MessageTemplateVersion
from django_communicator.services import preview_service
from django_communicator.services.render_service import RenderError
from tests.conftest import DRAFT, api_url

CONTEXT = {"first_name": "Jan", "company_name": "Example Shop", "website": "shop.test"}
UNSAVED_BODY = "Be brief.\n=== USER ===\nWrite to {first_name} about {website}."


def _sent(toolbox) -> dict:
    return json.loads(toolbox["complete"].calls.last.request.content)


def test_preview_drafts_on_unsaved_fields_and_saves_nothing(ai_template, toolbox):
    versions = MessageTemplateVersion.objects.count()

    preview = preview_service.generate_preview(
        ai_template, CONTEXT, version_fields={"body": UNSAVED_BODY, "model": "fake-other"}
    )

    request = _sent(toolbox)
    assert preview["rendered_prompt"] == "Be brief.\n=== USER ===\nWrite to Jan about shop.test."
    assert request["model"] == "fake-other"
    assert [m["content"] for m in request["messages"]] == ["Be brief.", "Write to Jan about shop.test."]
    assert (preview["subject"], preview["cost"]) == (DRAFT["subject"], CANNED_COMPLETION["cost"])
    assert preview["usage"]["input_tokens"] == CANNED_COMPLETION["usage"]["input_tokens"]
    assert MessageTemplateVersion.objects.count() == versions and not Message.objects.exists()
    ai_template.refresh_from_db()
    assert ai_template.current_version.number == 1 and ai_template.model == "fake-chat"


def test_an_omitted_field_keeps_the_current_version_and_null_clears_the_schema(ai_template, toolbox):
    preview_service.generate_preview(ai_template, CONTEXT, version_fields={"json_schema": None})

    request = _sent(toolbox)
    assert request.get("json_schema") is None and request["model"] == "fake-chat"
    assert request["messages"][1]["content"] == "Write to Jan at Example Shop."


def test_without_version_fields_the_current_version_is_drafted(ai_template, toolbox):
    preview = preview_service.generate_preview(ai_template, CONTEXT)

    assert preview["rendered_prompt"].endswith("Write to Jan at Example Shop.")


def test_a_static_preview_renders_unsaved_text_without_the_toolbox(static_template, toolbox):
    preview = preview_service.generate_preview(
        static_template, {"first_name": "Jan"}, version_fields={"subject": "Dear {first_name}", "body": "New."}
    )

    assert (preview["subject"], preview["body_text"], preview["cost"]) == ("Dear Jan", "New.", None)
    assert not toolbox["complete"].called


@pytest.mark.parametrize(
    ("fields", "error_key"),
    [
        ({"model": ""}, "__all__"),  # an ai_prompt template needs a model
        ({"subject": "x" * 256}, "subject"),
        ({"body": ""}, "body"),
        ({"key": "other"}, "key"),  # not version content
    ],
)
def test_unsaved_fields_are_validated_as_saving_would(ai_template, toolbox, fields, error_key):
    with pytest.raises(ValidationError) as error:
        preview_service.generate_preview(ai_template, CONTEXT, version_fields=fields)

    assert error_key in error.value.message_dict
    assert not toolbox["complete"].called


def test_a_static_template_refuses_a_model(static_template):
    with pytest.raises(ValidationError):
        preview_service.generate_preview(static_template, {}, version_fields={"model": "fake-chat"})


def test_a_render_error_names_the_missing_placeholder(ai_template, toolbox):
    with pytest.raises(RenderError, match="missing placeholders: website"):
        preview_service.generate_preview(ai_template, {"first_name": "Jan"}, version_fields={"body": UNSAVED_BODY})


def test_cost_is_null_when_the_toolbox_reports_none(ai_template, toolbox):
    no_cost = {**CANNED_COMPLETION, "parsed": DRAFT, "cost": None}
    toolbox["complete"].mock(return_value=httpx.Response(200, json=no_cost))

    assert preview_service.generate_preview(ai_template, CONTEXT)["cost"] is None


def _test_generate(client, template, **body):
    return client.post(api_url(f"templates/{template.pk}/test-generate/"), body, format="json")


def test_test_generate_accepts_unsaved_fields(ai_template, admin_api, toolbox):
    response = _test_generate(admin_api, ai_template, context=CONTEXT, version={"body": UNSAVED_BODY})

    body = response.json()
    assert response.status_code == 200
    assert body["rendered_prompt"].endswith("Write to Jan about shop.test.")
    assert body["cost"] == CANNED_COMPLETION["cost"] and body["usage"]["cost"] == CANNED_COMPLETION["cost"]
    assert MessageTemplateVersion.objects.filter(template=ai_template).count() == 1
    assert not Message.objects.exists()


def test_test_generate_without_version_is_unchanged(ai_template, admin_api, toolbox):
    response = _test_generate(admin_api, ai_template, context=CONTEXT)

    assert (response.status_code, response.json()["subject"]) == (200, DRAFT["subject"])


@pytest.mark.parametrize(
    ("version", "field"),
    [
        ({"model": ""}, "version"),
        ({"subject": "x" * 256}, "version.subject"),
        ({"key": "other"}, "version.key"),
    ],
)
def test_test_generate_answers_400_for_invalid_unsaved_fields(ai_template, admin_api, toolbox, version, field):
    response = _test_generate(admin_api, ai_template, context=CONTEXT, version=version)

    assert response.status_code == 400
    assert field in json.dumps(response.json())
    assert not toolbox["complete"].called


def test_test_generate_names_the_missing_placeholder(ai_template, admin_api, toolbox):
    response = _test_generate(admin_api, ai_template, context={"first_name": "Jan"}, version={"body": UNSAVED_BODY})

    assert response.status_code == 400 and "website" in json.dumps(response.json())


def test_test_generate_is_staff_only(ai_template, customer_api, toolbox):
    assert _test_generate(customer_api, ai_template, context=CONTEXT).status_code == 403
