# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Admin API v2 — review queue: list, next, accept, rewrite, edit, skip, skip company, escalate, escalation
targets."""

from django_utils.toolbox import ToolboxDisabledError, handle_toolbox_error
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from django_communicator.api.admin.views._base import ERROR_RESPONSES, AdminPagination, AdminView, Conflict, parse
from django_communicator.enums import REJECT_REASON_NEEDS_NOTE, RejectReason
from django_communicator.models import Message
from django_communicator.schemas.requests import (
    ESCALATED_HELP,
    EditRequest,
    EscalateRequest,
    EscalationTargetsQuery,
    ReviewListQuery,
    ReviewNextQuery,
    RewriteRequest,
    SkipRequest,
)
from django_communicator.schemas.responses import (
    EscalationTargetListResponse,
    EscalationTargetResponse,
    MessageDetailResponse,
    MessageListResponse,
    RejectReasonListResponse,
)
from django_communicator.services import escalation_service, review_service
from django_communicator.services.message_service import InvalidTransitionError

_TAGS = ["Communicator Review"]
_ACTION_ERRORS = {**ERROR_RESPONSES, 409: None}


def _payload(message: Message) -> dict:
    return MessageDetailResponse.of(message).model_dump(mode="json")


class ReviewListView(AdminView):
    access_area = "communicator.review"

    @extend_schema(
        tags=_TAGS,
        operation_id="communicator_review_list",
        summary="List messages of the channel by status",
        description="Oldest first, paginated (`page`, `page_size` ≤ 100). Default status `review_required`. "
        "By default a draft somebody escalated is left out: it waits for its target (`escalated=me`). The escalation "
        "filter applies to `review_required` only.",
        parameters=[
            OpenApiParameter("status", str, description="Message status."),
            OpenApiParameter("escalated", str, enum=["none", "only", "me", "all"], description=ESCALATED_HELP),
            OpenApiParameter("page", int, description="Page number."),
        ],
        responses={200: MessageListResponse, **ERROR_RESPONSES},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        query = parse(ReviewListQuery, request.query_params.dict())
        channel = self.channel(channel_idx)
        qs = review_service.review_queue(channel, status=query.status, escalated=query.escalated, user=request.user)
        paginator = AdminPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        payload = MessageListResponse(
            count=paginator.page.paginator.count,
            next=paginator.get_next_link(),
            previous=paginator.get_previous_link(),
            results=[MessageDetailResponse.of(message) for message in page],
        )
        return Response(payload.model_dump(mode="json"))


class ReviewNextView(AdminView):
    access_area = "communicator.review"

    @extend_schema(
        tags=_TAGS,
        summary="Oldest message waiting for review",
        description="With thread, template version and the caller's context; 404 when the queue is empty. Escalated "
        "drafts are left out unless `escalated` asks for them.",
        parameters=[
            OpenApiParameter("escalated", str, enum=["none", "only", "me", "all"], description=ESCALATED_HELP),
        ],
        responses={200: MessageDetailResponse, **ERROR_RESPONSES},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        query = parse(ReviewNextQuery, request.query_params.dict())
        channel = self.channel(channel_idx)
        message = review_service.next_for_review(channel, escalated=query.escalated, user=request.user)
        if message is None:
            raise NotFound("No message waits for review.")
        return Response(_payload(message))


class _MessageActionView(AdminView):
    access_area = "communicator.review"

    def message(self, channel_idx: str, pk: int) -> Message:
        try:
            return review_service.get_message(self.channel(channel_idx), pk)
        except Message.DoesNotExist:
            raise NotFound("Message not found.") from None

    def act(self, action, *args, status: int = 200, **kwargs) -> Response:
        """Run a review action; a message no longer waiting (`ALREADY_REVIEWED`) or a refused action answers 409."""
        try:
            return Response(_payload(action(*args, **kwargs)), status=status)
        except InvalidTransitionError as error:
            raise Conflict(error.client_message, code="already_reviewed") from None
        except ToolboxDisabledError as error:
            return handle_toolbox_error(error)
        except review_service.ReviewError as error:
            raise Conflict(error.client_message, code="review_refused") from None


class ReviewDetailView(_MessageActionView):
    @extend_schema(
        tags=_TAGS,
        summary="One message of the channel by id",
        description="Any status; 404 for an unknown id or another channel's message.",
        responses={200: MessageDetailResponse, **ERROR_RESPONSES},
    )
    def get(self, request: Request, channel_idx: str, pk: int) -> Response:
        return Response(_payload(self.message(channel_idx, pk)))


class AcceptView(_MessageActionView):
    @extend_schema(
        tags=_TAGS, summary="Accept a message", request=None, responses={200: MessageDetailResponse, **_ACTION_ERRORS}
    )
    def post(self, request: Request, channel_idx: str, pk: int) -> Response:
        return self.act(review_service.accept, self.message(channel_idx, pk), user=request.user)


class RewriteView(_MessageActionView):
    @extend_schema(
        tags=_TAGS,
        summary="Rewrite an AI draft with reviewer notes",
        description="Creates the next version through the toolbox; the reviewed one becomes `superseded`. "
        "A toolbox failure returns a `failed` version and keeps the reviewed message in the queue. "
        "503 `AI_TOOLBOX_DISABLED` while the toolbox is switched off: no version is created.",
        request=RewriteRequest,
        responses={201: MessageDetailResponse, **_ACTION_ERRORS, 503: None},
    )
    def post(self, request: Request, channel_idx: str, pk: int) -> Response:
        body = parse(RewriteRequest, request.data)
        return self.act(review_service.rewrite, self.message(channel_idx, pk), notes=body.notes, status=201)


class EditView(_MessageActionView):
    @extend_schema(
        tags=_TAGS,
        summary="Edit a message by hand",
        description="Creates the next version with `edited_by_human`; no toolbox call.",
        request=EditRequest,
        responses={201: MessageDetailResponse, **_ACTION_ERRORS},
    )
    def post(self, request: Request, channel_idx: str, pk: int) -> Response:
        body = parse(EditRequest, request.data)
        message = self.message(channel_idx, pk)
        fields = {"subject": body.subject, "body_text": body.body_text, "user": request.user}
        return self.act(review_service.edit, message, **fields, status=201)


class SkipView(_MessageActionView):
    @extend_schema(
        tags=_TAGS,
        summary="Reject a message",
        request=SkipRequest,
        responses={200: MessageDetailResponse, **_ACTION_ERRORS},
    )
    def post(self, request: Request, channel_idx: str, pk: int) -> Response:
        body = parse(SkipRequest, request.data or {})
        message = self.message(channel_idx, pk)
        return self.act(review_service.skip, message, user=request.user, reason=body.reason, note=body.note)


class SkipCompanyView(_MessageActionView):
    @extend_schema(
        tags=_TAGS,
        summary="Reject a message and skip its subject",
        description="Emits `company_skipped(subject_ref)`; the owner of the reference decides what that means.",
        request=SkipRequest,
        responses={200: MessageDetailResponse, **_ACTION_ERRORS},
    )
    def post(self, request: Request, channel_idx: str, pk: int) -> Response:
        body = parse(SkipRequest, request.data or {})
        message = self.message(channel_idx, pk)
        return self.act(review_service.skip_company, message, user=request.user, reason=body.reason, note=body.note)


class EscalateView(_MessageActionView):
    @extend_schema(
        tags=_TAGS,
        summary="Escalate a draft in review to another reviewer",
        description="Hands the draft to `to_user_id` (omitted: the channel's default escalation target) with a note: it "
        "leaves the review queue of everyone else (`review/?escalated=me` is the target's) and the target gets a "
        "personal notification (`subject_ref` `communicator.Message:<id>`). Escalating an escalated draft again "
        "re-targets it. The target accepts, edits or rejects it as usual; accept and reject close the escalation, "
        "an edit keeps it on the new version. 400 `to_user_id` when the target cannot review, is the caller, or "
        "no target is named and the channel has no default; 409 when the draft no longer waits for review.",
        request=EscalateRequest,
        responses={200: MessageDetailResponse, **_ACTION_ERRORS},
    )
    def post(self, request: Request, channel_idx: str, pk: int) -> Response:
        body = parse(EscalateRequest, request.data)
        message = self.message(channel_idx, pk)
        try:
            return self.act(
                escalation_service.escalate, message, user=request.user, target_id=body.to_user_id, note=body.note
            )
        except escalation_service.InvalidEscalationTargetError as error:
            raise ValidationError({"to_user_id": [error.client_message]}) from None


class RejectReasonsView(AdminView):
    access_area = "communicator.review"

    @extend_schema(
        tags=_TAGS,
        summary="Reasons a draft can be rejected with",
        description="The pick list of `skip/`, `skip-company/` and bulk reject, in display order; `requires_note`: "
        "the reason needs a `note`.",
        responses={200: RejectReasonListResponse, **ERROR_RESPONSES},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        self.channel(channel_idx)
        rows = [
            {"code": code, "label": label, "requires_note": code in REJECT_REASON_NEEDS_NOTE}
            for code, label in RejectReason.choices
        ]
        return Response(RejectReasonListResponse(results=rows).model_dump(mode="json"))


class EscalationTargetsView(AdminView):
    access_area = "communicator.review"

    @extend_schema(
        tags=_TAGS,
        summary="People a draft can be escalated to",
        description="Active staff who may act on the review queue (with django_access enforcing: "
        "`communicator.review:write`), by name, at most 50; `default_id` is the channel's default target, null when "
        "none is set or that person can no longer take escalated drafts.",
        parameters=[OpenApiParameter("search", str, description="Part of the username, first or last name.")],
        responses={200: EscalationTargetListResponse, **ERROR_RESPONSES},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        query = parse(EscalationTargetsQuery, request.query_params.dict())
        channel = self.channel(channel_idx)
        rows = [EscalationTargetResponse.of(user) for user in escalation_service.targets(query.search)]
        body = EscalationTargetListResponse(results=rows, default_id=escalation_service.default_target_id(channel))
        return Response(body.model_dump(mode="json"))
