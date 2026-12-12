# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Admin API URL routing — manual `path()` per Volkanos convention."""

from django.urls import path

from django_communicator.api.admin.views import draft_quota_views as draft_quota
from django_communicator.api.admin.views import footer_views as footer
from django_communicator.api.admin.views import health_views as health
from django_communicator.api.admin.views import mailbox_views as mailbox
from django_communicator.api.admin.views import reply_views as reply
from django_communicator.api.admin.views import review_views as review
from django_communicator.api.admin.views import sending_views as sending
from django_communicator.api.admin.views import sequence_views as sequence
from django_communicator.api.admin.views import suppression_views as suppression
from django_communicator.api.admin.views import template_views as template
from django_communicator.api.admin.views import test_views as dev
from django_communicator.api.admin.views import thread_views as thread
from django_communicator.api.admin.views._base import is_development

urlpatterns = [
    path("review/", review.ReviewListView.as_view(), name="admin-communicator-review-list"),
    path("review/next/", review.ReviewNextView.as_view(), name="admin-communicator-review-next"),
    path("review/reject-reasons/", review.RejectReasonsView.as_view(), name="admin-communicator-review-reject-reasons"),
    path(
        "review/escalation-targets/",
        review.EscalationTargetsView.as_view(),
        name="admin-communicator-review-escalation-targets",
    ),
    path("review/<int:pk>/", review.ReviewDetailView.as_view(), name="admin-communicator-review-detail"),
    path("review/<int:pk>/accept/", review.AcceptView.as_view(), name="admin-communicator-review-accept"),
    path("review/<int:pk>/rewrite/", review.RewriteView.as_view(), name="admin-communicator-review-rewrite"),
    path("review/<int:pk>/edit/", review.EditView.as_view(), name="admin-communicator-review-edit"),
    path("review/<int:pk>/skip/", review.SkipView.as_view(), name="admin-communicator-review-skip"),
    path(
        "review/<int:pk>/skip-company/", review.SkipCompanyView.as_view(), name="admin-communicator-review-skip-company"
    ),
    path("review/<int:pk>/escalate/", review.EscalateView.as_view(), name="admin-communicator-review-escalate"),
    path("drafts/quota/", draft_quota.DraftQuotaView.as_view(), name="admin-communicator-draft-quota"),
    path("templates/", template.TemplateListView.as_view(), name="admin-communicator-templates"),
    path("templates/<int:pk>/", template.TemplateDetailView.as_view(), name="admin-communicator-template"),
    path(
        "templates/<int:pk>/versions/",
        template.TemplateVersionsView.as_view(),
        name="admin-communicator-template-versions",
    ),
    path(
        "templates/<int:pk>/test-generate/",
        template.TemplateTestGenerateView.as_view(),
        name="admin-communicator-template-test-generate",
    ),
    path(
        "templates/<int:pk>/results/",
        template.TemplateResultsView.as_view(),
        name="admin-communicator-template-results",
    ),
    path("results/", template.ResultsView.as_view(), name="admin-communicator-results"),
    path("models/", template.ModelListView.as_view(), name="admin-communicator-models"),
    path("suppressions/", suppression.SuppressionListView.as_view(), name="admin-communicator-suppressions"),
    path("suppressions/<int:pk>/", suppression.SuppressionDetailView.as_view(), name="admin-communicator-suppression"),
    path("addresses/status/", suppression.AddressStatusView.as_view(), name="admin-communicator-address-status"),
    path("channel/", sending.ChannelConfigView.as_view(), name="admin-communicator-channel"),
    path("policy/", sending.PolicyView.as_view(), name="admin-communicator-policy"),
    path("policy/closed-periods/", sending.ClosedPeriodListView.as_view(), name="admin-communicator-closed-periods"),
    path(
        "policy/closed-periods/<int:pk>/",
        sending.ClosedPeriodDetailView.as_view(),
        name="admin-communicator-closed-period",
    ),
    path("messages/", sending.OutboxListView.as_view(), name="admin-communicator-messages"),
    path("messages/<int:pk>/send-now/", sending.SendNowView.as_view(), name="admin-communicator-send-now"),
    path("sequences/", sequence.SequenceListView.as_view(), name="admin-communicator-sequences"),
    path("sequences/<int:pk>/", sequence.SequenceDetailView.as_view(), name="admin-communicator-sequence"),
    path(
        "sequences/<int:pk>/steps/", sequence.SequenceStepListView.as_view(), name="admin-communicator-sequence-steps"
    ),
    path("sequences/<int:pk>/texts/", sequence.TextListView.as_view(), name="admin-communicator-sequence-texts"),
    path(
        "sequences/<int:pk>/texts/<int:text_pk>/",
        sequence.TextDetailView.as_view(),
        name="admin-communicator-sequence-text",
    ),
    path("threads/", thread.ThreadListView.as_view(), name="admin-communicator-threads"),
    path("conversations/", thread.ConversationListView.as_view(), name="admin-communicator-conversations"),
    path("threads/<int:pk>/", thread.ThreadDetailView.as_view(), name="admin-communicator-thread"),
    path(
        "threads/<int:pk>/resume-sequence/",
        thread.ResumeSequenceView.as_view(),
        name="admin-communicator-thread-resume-sequence",
    ),
    path("replies/", reply.ReplyListView.as_view(), name="admin-communicator-replies"),
    path(
        "reply-classes/profile/", reply.ReplyClassProfileView.as_view(), name="admin-communicator-reply-class-profile"
    ),
    path("reply-classes/plans/", reply.ReplyClassPlanListView.as_view(), name="admin-communicator-reply-class-plans"),
    path(
        "reply-classes/plans/<str:intent>/",
        reply.ReplyClassPlanDetailView.as_view(),
        name="admin-communicator-reply-class-plan",
    ),
    path(
        "replies/<int:pk>/confirm-optout/",
        reply.ConfirmOptoutView.as_view(),
        name="admin-communicator-reply-confirm-optout",
    ),
    path(
        "replies/<int:pk>/dismiss-optout/",
        reply.DismissOptoutView.as_view(),
        name="admin-communicator-reply-dismiss-optout",
    ),
    path("mailboxes/", mailbox.MailboxListView.as_view(), name="admin-communicator-mailboxes"),
    path("mailboxes/<int:pk>/", mailbox.MailboxDetailView.as_view(), name="admin-communicator-mailbox"),
    path("mailboxes/<int:pk>/test/", mailbox.MailboxTestView.as_view(), name="admin-communicator-mailbox-test"),
    path("mailboxes/<int:pk>/pause/", mailbox.MailboxPauseView.as_view(), name="admin-communicator-mailbox-pause"),
    path("mailboxes/<int:pk>/resume/", mailbox.MailboxResumeView.as_view(), name="admin-communicator-mailbox-resume"),
    path("health/", health.HealthView.as_view(), name="admin-communicator-health"),
    path("health/policy/", health.HealthPolicyView.as_view(), name="admin-communicator-health-policy"),
    path("health/log/", health.HealthLogView.as_view(), name="admin-communicator-health-log"),
    path("footers/", footer.FooterListView.as_view(), name="admin-communicator-footers"),
    path("footers/<str:language>/", footer.FooterDetailView.as_view(), name="admin-communicator-footer"),
]

if is_development():
    urlpatterns += [
        path("test/communicate/", dev.DevCommunicateView.as_view(), name="admin-communicator-test-communicate"),
        path("test/compose/", dev.DevComposeView.as_view(), name="admin-communicator-test-compose"),
        path("test/clock/", dev.DevClockView.as_view(), name="admin-communicator-test-clock"),
        path("test/send-due/", dev.DevSendDueView.as_view(), name="admin-communicator-test-send-due"),
        path("test/reset-counters/", dev.DevResetCountersView.as_view(), name="admin-communicator-test-reset-counters"),
        path("test/start-sequence/", dev.DevStartSequenceView.as_view(), name="admin-communicator-test-start-sequence"),
        path("test/ingest-reply/", dev.DevIngestReplyView.as_view(), name="admin-communicator-test-ingest-reply"),
        path("test/poll-now/", dev.DevPollNowView.as_view(), name="admin-communicator-test-poll-now"),
        path("test/retry-drafts/", dev.DevRetryDraftsView.as_view(), name="admin-communicator-test-retry-drafts"),
        path("test/toolbox-outage/", dev.DevToolboxOutageView.as_view(), name="admin-communicator-test-toolbox-outage"),
    ]
