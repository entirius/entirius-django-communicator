# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Admin API v2 — sending: channel mode, send policy and its closed periods, outbox with next slots, send now."""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from django_communicator.api.admin.views._base import ERROR_RESPONSES, AdminPagination, AdminView, Conflict, parse
from django_communicator.enums import ChannelMode, MessageStatus
from django_communicator.models import ClosedPeriod, Message, SendPolicy
from django_communicator.schemas.requests import (
    ChannelConfigRequest,
    ClosedPeriodRequest,
    OutboxQuery,
    PolicyRequest,
    SendNowRequest,
)
from django_communicator.schemas.responses import (
    ChannelConfigResponse,
    ClosedPeriodListResponse,
    ClosedPeriodResponse,
    MessageDetailResponse,
    OutboxListResponse,
    OutboxMessageResponse,
    PolicyResponse,
)
from django_communicator.services import (
    channel_service,
    clock_service,
    counter_service,
    escalation_service,
    policy_service,
    review_service,
    send_service,
    sending_config_service,
)
from django_communicator.services.message_service import InvalidTransitionError

_TAGS = ["Communicator Sending"]


def _policy_response(policy) -> dict:
    channel, now = policy.channel, clock_service.now_for(policy.channel)
    windows = sorted(policy.windows.all(), key=lambda window: (window.order, window.start_time))
    return PolicyResponse(
        business_days_only=policy.business_days_only,
        daily_cap=policy.daily_cap,
        spread=policy.spread,
        windows=windows,
        closed_periods=sorted(policy.closed_periods.all(), key=lambda period: (period.start_date, period.end_date)),
        timezone=channel.timezone,
        country=channel.country,
        sent_today=counter_service.sent_on(channel, now.date()),
        next_slot=policy_service.next_slot(policy, now),
    ).model_dump(mode="json")


class ChannelConfigView(AdminView):
    access_area = "communicator.settings"

    @extend_schema(
        tags=_TAGS, summary="Channel sending mode", responses={200: ChannelConfigResponse, **ERROR_RESPONSES}
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        return Response(ChannelConfigResponse.of(self.channel(channel_idx)).model_dump(mode="json"))

    @extend_schema(
        tags=_TAGS,
        summary="Change mode, sandbox mailbox or default escalation target",
        description="live and live_enabled are set in Django admin only: `mode=live` or any `live_enabled` answers "
        "400. sandbox without a mailbox answers 409 (C-30). `escalation_target_id` must be a staff user who may "
        "review (400 otherwise); null clears it. `draft_quota_percent` 0-500 sets the daily quota of automated first "
        "drafts (`drafts/quota/`).",
        request=ChannelConfigRequest,
        responses={200: ChannelConfigResponse, **ERROR_RESPONSES, 409: None},
    )
    def patch(self, request: Request, channel_idx: str) -> Response:
        body = parse(ChannelConfigRequest, request.data)
        channel = self.channel(channel_idx)
        if body.mode == ChannelMode.LIVE and channel.mode != ChannelMode.LIVE:
            raise ValidationError({"mode": ["live is set in Django admin only"]})
        with transaction.atomic():  # a refused mode keeps the old target and a refused target the old mode
            if "escalation_target_id" in body.model_fields_set:
                _set_escalation_target(channel, body.escalation_target_id)
            try:
                channel_service.set_mode(channel, **body.model_dump(mode="json", exclude={"escalation_target_id"}))
            except DjangoValidationError as error:
                raise Conflict("; ".join(error.messages), code="channel_mode_invalid") from None
        return Response(ChannelConfigResponse.of(channel).model_dump(mode="json"))


def _set_escalation_target(channel, user_id: int | None) -> None:
    try:
        escalation_service.set_default_target(channel, user_id)
    except escalation_service.InvalidEscalationTargetError as error:
        raise ValidationError({"escalation_target_id": [error.client_message]}) from None


class PolicyView(AdminView):
    access_area = "communicator.settings"

    @extend_schema(
        tags=_TAGS, summary="Send policy of the channel", responses={200: PolicyResponse, **ERROR_RESPONSES, 409: None}
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        policy = policy_service.load_policy(self.channel(channel_idx))
        if policy is None:
            raise NotFound("The channel has no send policy.")
        return Response(_policy_response(policy))

    @extend_schema(
        tags=_TAGS,
        summary="Create or replace the send policy",
        request=PolicyRequest,
        responses={200: PolicyResponse, **ERROR_RESPONSES, 409: None},
    )
    def put(self, request: Request, channel_idx: str) -> Response:
        body = parse(PolicyRequest, request.data)
        channel = self.channel(channel_idx)
        sending_config_service.save_policy(channel, **body.model_dump())
        return Response(_policy_response(policy_service.load_policy(channel)))


class _ClosedPeriodView(AdminView):
    access_area = "communicator.settings"

    def policy(self, channel_idx: str) -> SendPolicy:
        policy = policy_service.load_policy(self.channel(channel_idx))
        if policy is None:
            raise NotFound("The channel has no send policy.")
        return policy

    def period(self, channel_idx: str, pk: int) -> ClosedPeriod:
        try:
            return sending_config_service.get_closed_period(self.policy(channel_idx), pk)
        except ClosedPeriod.DoesNotExist:
            raise NotFound("Closed period not found.") from None


def _period(period: ClosedPeriod) -> dict:
    return ClosedPeriodResponse.model_validate(period).model_dump(mode="json")


class ClosedPeriodListView(_ClosedPeriodView):
    @extend_schema(
        tags=_TAGS,
        operation_id="communicator_closed_periods_list",
        summary="Closed periods of the send policy",
        description="By start date. 404 when the channel has no send policy.",
        responses={200: ClosedPeriodListResponse, **ERROR_RESPONSES, 409: None},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        rows = sending_config_service.list_closed_periods(self.policy(channel_idx))
        return Response(ClosedPeriodListResponse(results=list(rows)).model_dump(mode="json"))

    @extend_schema(
        tags=_TAGS,
        summary="Add a closed period",
        description="Days from `start_date` to `end_date` (both inclusive, channel calendar) are closed: nothing is "
        "sent (mail waits for the first open day) and no follow-up is created; follow-up delays count open days only.",
        request=ClosedPeriodRequest,
        responses={201: ClosedPeriodResponse, **ERROR_RESPONSES, 409: None},
    )
    def post(self, request: Request, channel_idx: str) -> Response:
        body = parse(ClosedPeriodRequest, request.data)
        period = sending_config_service.create_closed_period(self.policy(channel_idx), body.model_dump())
        return Response(_period(period), status=201)


class ClosedPeriodDetailView(_ClosedPeriodView):
    @extend_schema(
        tags=_TAGS, summary="One closed period", responses={200: ClosedPeriodResponse, **ERROR_RESPONSES, 409: None}
    )
    def get(self, request: Request, channel_idx: str, pk: int) -> Response:
        return Response(_period(self.period(channel_idx, pk)))

    @extend_schema(
        tags=_TAGS,
        summary="Replace a closed period",
        description="Dates and label replaced as a whole.",
        request=ClosedPeriodRequest,
        responses={200: ClosedPeriodResponse, **ERROR_RESPONSES, 409: None},
    )
    def put(self, request: Request, channel_idx: str, pk: int) -> Response:
        body = parse(ClosedPeriodRequest, request.data)
        period = sending_config_service.update_closed_period(self.period(channel_idx, pk), body.model_dump())
        return Response(_period(period))

    @extend_schema(
        tags=_TAGS,
        summary="Remove a closed period",
        request=None,
        responses={204: None, **ERROR_RESPONSES, 409: None},
    )
    def delete(self, request: Request, channel_idx: str, pk: int) -> Response:
        sending_config_service.delete_closed_period(self.period(channel_idx, pk))
        return Response(status=204)


class OutboxListView(AdminView):
    access_area = "communicator.conversations"

    @extend_schema(
        tags=_TAGS,
        summary="Outbound messages by status with their next slot",
        parameters=[
            OpenApiParameter("status", str, enum=MessageStatus.values, description="Default approved."),
            OpenApiParameter("page", int),
            OpenApiParameter("page_size", int),
        ],
        responses={200: OutboxListResponse, **ERROR_RESPONSES, 409: None},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        query = parse(OutboxQuery, request.query_params.dict())
        channel = self.channel(channel_idx)
        policy = policy_service.load_policy(channel)
        paginator = AdminPagination()
        page = paginator.paginate_queryset(
            review_service.list_messages(channel, status=query.status), request, view=self
        )
        results = [_outbox(message, policy) for message in page]
        return paginator.get_paginated_response(results)


def _outbox(message: Message, policy) -> dict:
    base = MessageDetailResponse.of(message).model_dump()
    slot = send_service.next_slot_for(message, policy)
    return OutboxMessageResponse(**base, next_slot=slot).model_dump(mode="json")


class SendNowView(AdminView):
    access_area = "communicator.conversations"

    @extend_schema(
        tags=_TAGS,
        summary="Send now",
        description="Without a body or with `force: false`: sets scheduled_at to the channel clock only; the next "
        "beat run still applies mode, policy and cap. `force: true` (hand-written messages only and only by their "
        "author or a holder of communicator.settings:write, else 409 `force_not_allowed`; 409 `retry_wait` while a "
        "soft-bounce retry is pending): the message leaves in the next run past the sending window, closed days and the daily "
        "caps of channel and mailbox, still counts in the day's total and is stamped `forced_at` / `forced_by_id` "
        "(a `forced` entry in the thread timeline). Mode, mailbox hold, suppression and preflight still apply. 409 "
        "`not_waiting` when the message does not wait to be sent.",
        request=SendNowRequest,
        responses={200: MessageDetailResponse, **ERROR_RESPONSES, 409: None},
    )
    def post(self, request: Request, channel_idx: str, pk: int) -> Response:
        body = parse(SendNowRequest, request.data or {})
        try:
            message = review_service.get_message(self.channel(channel_idx), pk)
            _send_now(message, force=body.force, user=request.user)
        except Message.DoesNotExist:
            raise NotFound("Message not found.") from None
        except send_service.ForceNotAllowedError as error:
            raise Conflict(error.client_message, code="force_not_allowed") from None
        except send_service.RetryWaitError as error:
            raise Conflict(error.client_message, code="retry_wait") from None
        except InvalidTransitionError as error:
            raise Conflict(error.client_message, code="not_waiting") from None
        return Response(MessageDetailResponse.of(message).model_dump(mode="json"))


def _send_now(message: Message, *, force: bool, user) -> None:
    if force:
        send_service.force_send(message, user=user)
    else:
        send_service.send_now(message)
