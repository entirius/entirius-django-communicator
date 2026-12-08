# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Admin API v2 — message templates: list, create, detail, replace, versions, test-generate, results per version,
toolbox models."""

from zoneinfo import ZoneInfo

from django.core.exceptions import NON_FIELD_ERRORS
from django.core.exceptions import ValidationError as DjangoValidationError
from django_utils.toolbox import ToolboxClient, ToolboxError, handle_toolbox_error
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from django_communicator.api.admin.views._base import ERROR_RESPONSES, AdminView, parse
from django_communicator.models import MessageTemplate
from django_communicator.schemas.requests import ResultsQuery, TemplateRequest, TestGenerateRequest
from django_communicator.schemas.responses import (
    DraftPreviewResponse,
    ModelListResponse,
    ResultCountsResponse,
    ResultsResponse,
    TemplateListResponse,
    TemplateResponse,
    TemplateVersionListResponse,
    TemplateVersionResponse,
    VersionResultResponse,
)
from django_communicator.services import preview_service, results_service, template_service
from django_communicator.services.drafting_service import DraftOutputError
from django_communicator.services.render_service import RenderError

_TAGS = ["Communicator Templates"]


class DraftOutputInvalid(APIException):
    status_code = 502
    default_detail = "The model output does not match {subject, body_paragraphs}."
    default_code = "schema_invalid"


def _save(template: MessageTemplate, body: TemplateRequest, user) -> dict:
    """Save through the versioning service; model validation errors become the v2 400 shape."""
    fields = body.model_dump(exclude={"language"})
    if "audience" not in body.model_fields_set:  # an older client's PUT never clears a variant's audience
        fields.pop("audience")
    try:
        template_service.update_template(template, language_code=body.language, user=user, **fields)
    except DjangoValidationError as error:
        detail = error.message_dict if hasattr(error, "error_dict") else {"non_field_errors": error.messages}
        raise ValidationError(detail) from None
    return TemplateResponse.of(template).model_dump(mode="json")


class TemplateListView(AdminView):
    access_area = "communicator.content"

    @extend_schema(
        tags=_TAGS,
        operation_id="communicator_templates_list",
        summary="List templates of the channel",
        responses={200: TemplateListResponse, **ERROR_RESPONSES},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        templates = template_service.list_templates(self.channel(channel_idx))
        return Response(
            TemplateListResponse(results=[TemplateResponse.of(t) for t in templates]).model_dump(mode="json")
        )

    @extend_schema(
        tags=_TAGS,
        summary="Create a template (version 1)",
        request=TemplateRequest,
        responses={201: TemplateResponse, **ERROR_RESPONSES},
    )
    def post(self, request: Request, channel_idx: str) -> Response:
        body = parse(TemplateRequest, request.data)
        template = MessageTemplate(channel=self.channel(channel_idx))
        return Response(_save(template, body, request.user), status=201)


class _TemplateObjectView(AdminView):
    access_area = "communicator.content"

    def template(self, channel_idx: str, pk: int) -> MessageTemplate:
        try:
            return template_service.get_template(self.channel(channel_idx), pk)
        except MessageTemplate.DoesNotExist:
            raise NotFound("Template not found.") from None


class TemplateDetailView(_TemplateObjectView):
    @extend_schema(tags=_TAGS, summary="Get one template", responses={200: TemplateResponse, **ERROR_RESPONSES})
    def get(self, request: Request, channel_idx: str, pk: int) -> Response:
        return Response(TemplateResponse.of(self.template(channel_idx, pk)).model_dump(mode="json"))

    @extend_schema(
        tags=_TAGS,
        summary="Replace a template",
        description="A change of subject, body, json_schema or model creates the next version; "
        "existing drafts keep the version they were rendered with.",
        request=TemplateRequest,
        responses={200: TemplateResponse, **ERROR_RESPONSES},
    )
    def put(self, request: Request, channel_idx: str, pk: int) -> Response:
        body = parse(TemplateRequest, request.data)
        return Response(_save(self.template(channel_idx, pk), body, request.user))


class TemplateVersionsView(_TemplateObjectView):
    @extend_schema(
        tags=_TAGS,
        summary="List versions of a template",
        responses={200: TemplateVersionListResponse, **ERROR_RESPONSES},
    )
    def get(self, request: Request, channel_idx: str, pk: int) -> Response:
        versions = template_service.list_versions(self.template(channel_idx, pk))
        results = [TemplateVersionResponse.model_validate(version) for version in versions]
        return Response(TemplateVersionListResponse(results=results).model_dump(mode="json"))


class TemplateTestGenerateView(_TemplateObjectView):
    @extend_schema(
        tags=_TAGS,
        summary="Draft with a sample context without saving",
        description="Static templates only render; ai_prompt templates call the toolbox "
        "(tag `communicator.test_generate`). `version` drafts on unsaved content (subject, body, json_schema, model "
        "over the current version) validated as saving would; nothing is saved either way. 400: `version.<field>` "
        "for content saving would refuse, `context` naming the missing placeholders. Toolbox errors keep their v2 "
        "status and code.",
        request=TestGenerateRequest,
        responses={200: DraftPreviewResponse, **ERROR_RESPONSES, 402: None, 502: None, 503: None, 504: None},
    )
    def post(self, request: Request, channel_idx: str, pk: int) -> Response:
        body = parse(TestGenerateRequest, request.data or {})
        template = self.template(channel_idx, pk)
        unsaved = body.version.fields() if body.version is not None else None
        try:
            preview = preview_service.generate_preview(template, body.context, version_fields=unsaved)
        except DjangoValidationError as error:
            raise ValidationError(_version_errors(error)) from None
        except RenderError as error:
            raise ValidationError({"context": [error.client_message]}) from None
        except ToolboxError as error:
            return handle_toolbox_error(error)
        except DraftOutputError:
            raise DraftOutputInvalid() from None
        return Response(DraftPreviewResponse(**preview).model_dump(mode="json"))


def _version_errors(error: DjangoValidationError) -> dict:
    if not hasattr(error, "error_dict"):
        return {"version": error.messages}
    return {_version_key(name): messages for name, messages in error.message_dict.items()}


def _version_key(name: str) -> str:
    return "version" if name == NON_FIELD_ERRORS else f"version.{name}"


_RESULTS_PARAMETERS = [
    OpenApiParameter("date_from", str, description="First day, inclusive (YYYY-MM-DD, channel time zone)."),
    OpenApiParameter("date_to", str, description="Last day, inclusive (YYYY-MM-DD, channel time zone)."),
]
_RESULTS_DESCRIPTION = (
    "Per template version: sent (delivered, by send day), human replies by class and the reply rate (replies dated "
    "by the send of the message they answer), drafts rejected or skipped by a reviewer with their reasons (by review "
    "day), hard bounces and suspected opt-outs. Hand-written messages are left out; follow-ups count under the "
    "template of their step. A version without activity in the range has no row."
)


def _results(messages, query: ResultsQuery, channel) -> dict:
    zone = ZoneInfo(channel.timezone)
    rows = results_service.summarize(messages, date_from=query.date_from, date_to=query.date_to, zone=zone)
    body = ResultsResponse(
        date_from=query.date_from,
        date_to=query.date_to,
        results=[VersionResultResponse.of(row) for row in rows],
        total=ResultCountsResponse.of(results_service.total(rows)),
    )
    return body.model_dump(mode="json")


class TemplateResultsView(_TemplateObjectView):
    @extend_schema(
        tags=_TAGS,
        summary="Results of one template per version",
        description=_RESULTS_DESCRIPTION,
        parameters=_RESULTS_PARAMETERS,
        responses={200: ResultsResponse, **ERROR_RESPONSES},
    )
    def get(self, request: Request, channel_idx: str, pk: int) -> Response:
        query = parse(ResultsQuery, request.query_params.dict())
        template = self.template(channel_idx, pk)
        messages = results_service.channel_messages(template.channel).filter(template_version__template=template)
        return Response(_results(messages, query, template.channel))


class ResultsView(AdminView):
    access_area = "communicator.content"

    @extend_schema(
        tags=_TAGS,
        operation_id="communicator_results_list",
        summary="Results of every template of the channel per version",
        description=_RESULTS_DESCRIPTION,
        parameters=_RESULTS_PARAMETERS,
        responses={200: ResultsResponse, **ERROR_RESPONSES},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        query = parse(ResultsQuery, request.query_params.dict())
        channel = self.channel(channel_idx)
        return Response(_results(results_service.channel_messages(channel), query, channel))


class ModelListView(AdminView):
    access_area = "communicator.content"

    @extend_schema(
        tags=_TAGS,
        summary="Toolbox models available for templates",
        responses={200: ModelListResponse, **ERROR_RESPONSES, 502: None, 503: None},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        self.channel(channel_idx)
        try:
            with ToolboxClient() as client:
                models = client.list_models()
        except ToolboxError as error:
            return handle_toolbox_error(error)
        return Response(ModelListResponse(results=models).model_dump(mode="json"))
