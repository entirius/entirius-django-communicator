# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Template editor preview: render a template with a context and draft it without saving anything.

`version_fields` (any of `template_service.CONTENT_FIELDS`: subject, body, json_schema, model) drafts on unsaved
content instead of the current version — the prompt workbench tries a prompt before it becomes a version.
"""

import copy
from typing import Any

from django.core.exceptions import ValidationError

from django_communicator.enums import TemplateKind
from django_communicator.models import MessageTemplate, MessageTemplateVersion
from django_communicator.services import drafting_service, template_service
from django_communicator.services.render_service import render

TEST_GENERATE_TAG = "communicator.test_generate"


def generate_preview(
    template: MessageTemplate, context: dict[str, Any], *, version_fields: dict[str, Any] | None = None
) -> dict[str, Any]:
    """{subject, body_text, rendered_prompt, model, usage, cost}; `cost` is the toolbox's decimal string, None for a
    static template or when the toolbox reports none.

    Raises `ValidationError` (unsaved fields that saving would refuse), `RenderError` (names the missing
    placeholders), `ToolboxError` or `DraftOutputError`; static templates never call the toolbox.
    """
    version = draft_version(template, version_fields) if version_fields is not None else template.current_version
    if template.kind == TemplateKind.STATIC:
        subject, body_text = render(version.subject, context), render(version.body, context)
        return {
            "subject": subject,
            "body_text": body_text,
            "rendered_prompt": "",
            "model": "",
            "usage": {},
            "cost": None,
        }
    prompt = render(version.body, context)
    draft = drafting_service.generate(
        prompt=prompt, version=version, tag=TEST_GENERATE_TAG, channel_idx=template.channel.idx
    )
    fields = {"subject": draft.subject, "body_text": draft.body_text, "model": draft.model, "usage": draft.usage}
    return {**fields, "rendered_prompt": prompt, "cost": draft.usage.get("cost")}


def draft_version(template: MessageTemplate, version_fields: dict[str, Any]) -> MessageTemplateVersion:
    """An unsaved version: the current content with `version_fields` over it, validated as saving would validate it.

    Raises `ValidationError` for a field that is not version content or content the template would refuse.
    """
    unknown = set(version_fields) - set(template_service.CONTENT_FIELDS)
    if unknown:
        raise ValidationError({name: ["Not a template version field."] for name in sorted(unknown)})
    candidate = copy.copy(template)
    for name, value in version_fields.items():
        setattr(candidate, name, value)
    candidate.full_clean(exclude=["current_version"], validate_unique=False, validate_constraints=False)
    content = {name: getattr(candidate, name) for name in template_service.CONTENT_FIELDS}
    return MessageTemplateVersion(template=template, number=0, **content)
