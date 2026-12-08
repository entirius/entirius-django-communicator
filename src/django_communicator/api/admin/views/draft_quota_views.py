# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Admin API v2 — the daily quota of automated first drafts (S14), read only; the percent is set on `channel/`."""

from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response

from django_communicator.api.admin.views._base import ERROR_RESPONSES, AdminView
from django_communicator.models import Channel
from django_communicator.schemas.responses import DraftQuotaResponse
from django_communicator.services import draft_quota_service

_TAGS = ["Communicator Review"]


class DraftQuotaView(AdminView):
    access_area = "communicator.review"

    @extend_schema(
        tags=_TAGS,
        summary="Daily quota of automated first drafts",
        description="quota = floor(cap × percent / 100) on an open sending day, 0 when `open_day` is false "
        "(weekend or holiday with business_days_only, closed period, no send policy); used counts today's automated first drafts (outbound, "
        "version 1, not hand-written, not a follow-up, not a referral request, not suppressed) on the channel-local "
        "day. The caller that writes drafts (leads) stops at remaining 0; hand-written mail and follow-ups never "
        "count.",
        responses={200: DraftQuotaResponse, **ERROR_RESPONSES, 409: None},
    )
    def get(self, request: Request, channel_idx: str) -> Response:
        try:
            status = draft_quota_service.quota_status(channel_idx)
        except Channel.DoesNotExist:
            raise NotFound("Channel not found.") from None
        return Response(DraftQuotaResponse(**status).model_dump(mode="json"))
