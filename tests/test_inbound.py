# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
import imaplib
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import override_settings
from django.utils import timezone

from django_communicator import settings as communicator_settings
from django_communicator import tasks
from django_communicator.enums import (
    ChannelMode,
    MessageStatus,
    QuarantineReason,
    ReplyKind,
    ReplyMatch,
    SequenceStopReason,
    ThreadStatus,
)
from django_communicator.models import (
    Channel,
    InboundQuarantine,
    Mailbox,
    Message,
    Reply,
    Sequence,
    SequenceStep,
    Suppression,
    Thread,
    ThreadSequenceState,
)
from django_communicator.services import inbound_service, mailbox_service, message_service, optout_service, poll_service
from django_communicator.services.inbound_service import ingest
from django_communicator.signals import message_bounced, optout_confirmed, reply_received
from tests.conftest import api_url
from tests.factories import ChannelFactory, LanguageFactory

NOTIFY = "django_notifications.services.notify_service.notify"
MAIL = Path(__file__).parent / "fixtures" / "mail"
OUR_ID = "<communicator-1-abcd1234@mail.example.test>"
IMAP_ERROR = imaplib.IMAP4.error  # kept before the tests patch imaplib.IMAP4
IMAP_SECRET = "p"  # noqa: S105 — test-only


def eml(name: str, message_id: str = OUR_ID) -> bytes:
    return (MAIL / name).read_bytes().replace(b"{message_id}", message_id.encode())


LAST_WEEK = datetime(2026, 9, 7, 9, 0, tzinfo=UTC)


def make_sent(
    channel,
    email: str,
    *,
    language: str = "PL",
    message_id: str = OUR_ID,
    ref: str = "leads.Company:1",
    sent_at: datetime | None = None,
):
    """A sent outbound message on a fresh thread with a running sequence."""
    thread = Thread.objects.create(
        channel=channel, subject_ref=ref, recipient_email=email, recipient_language=LanguageFactory(iso2=language)
    )
    message = Message.objects.create(
        thread=thread,
        status=MessageStatus.SENT,
        message_id=message_id,
        sent_at=sent_at or timezone.now(),
        subject="Audit",
    )
    sequence = Sequence.objects.create(channel=channel, key=f"seq-{thread.pk}")
    ThreadSequenceState.objects.create(thread=thread, sequence=sequence, next_due_at=timezone.now())
    return message


def state_of(message: Message) -> ThreadSequenceState:
    return ThreadSequenceState.objects.get(thread_id=message.thread_id)


@pytest.fixture
def received():
    calls = []

    def receiver(**kwargs):
        calls.append(kwargs)

    reply_received.connect(receiver)
    yield calls
    reply_received.disconnect(receiver)


def test_C20_reply_by_in_reply_to_marks_thread_stops_sequence_notifies(
    channel, received, django_capture_on_commit_callbacks
):
    message = make_sent(channel, "owner@example-shop-1.test")

    with mock.patch(NOTIFY) as notify, django_capture_on_commit_callbacks(execute=True):
        reply = ingest(channel, eml("reply_plain.eml"))

    message.refresh_from_db()
    assert (reply.kind, reply.matched_by, reply.message_id) == (ReplyKind.REPLY, ReplyMatch.HEADER, message.pk)
    assert "can we talk on Thursday" in reply.body_text and "Message-ID" in reply.raw_headers
    assert Thread.objects.get(pk=message.thread_id).status == ThreadStatus.REPLIED
    assert message.replied_at is not None and state_of(message).stop_reason == SequenceStopReason.REPLIED
    assert notify.call_count == 1 and notify.call_args.kwargs["severity"] == "high"
    assert notify.call_args.kwargs["subject_ref"] == "leads.Company:1"
    assert [call["reply"] for call in received] == [reply]


def test_C21_reply_without_headers_matches_newest_open_thread_by_sender(channel):
    email = "owner@example-shop-2.test"
    older = make_sent(channel, email, message_id="<a@mail.example.test>", ref="x:1", sent_at=LAST_WEEK)
    newer = make_sent(
        channel, "Owner@Example-Shop-2.test", message_id="<b@mail.example.test>", ref="x:2", sent_at=LAST_WEEK
    )
    closed = make_sent(channel, email, message_id="<c@mail.example.test>", ref="x:3", sent_at=LAST_WEEK)
    Thread.objects.filter(pk=closed.thread_id).update(status=ThreadStatus.CLOSED)

    with mock.patch(NOTIFY):
        reply = ingest(channel, eml("reply_no_headers.eml"))

    assert (reply.thread_id, reply.matched_by, reply.message_id) == (newer.thread_id, ReplyMatch.SENDER, None)
    assert state_of(older).stopped_at is None


def test_C22_autoresponder_kind_auto_sequence_untouched_no_notify(channel):
    message = make_sent(channel, "owner@example-shop-3.test")

    with mock.patch(NOTIFY) as notify:
        reply = ingest(channel, eml("autoresponder.eml"))

    assert reply.kind == ReplyKind.AUTO
    assert Thread.objects.get(pk=message.thread_id).status == ThreadStatus.OPEN
    assert state_of(message).stopped_at is None and notify.call_count == 0


def test_classification_order_autoresponder_beats_optout(channel):
    make_sent(channel, "owner@example-shop-3.test", language="EN")
    raw = eml("autoresponder.eml").replace(b"I am out of the office", b"Unsubscribe. I am out of the office")

    with mock.patch(NOTIFY) as notify:
        assert ingest(channel, raw).kind == ReplyKind.AUTO
    assert notify.call_count == 0


@pytest.fixture
def optout_signal():
    calls = []

    def receiver(**kwargs):
        calls.append(kwargs)

    optout_confirmed.connect(receiver)
    yield calls
    optout_confirmed.disconnect(receiver)


def test_C23_optout_phrase_pauses_sequence_confirm_creates_suppression_and_signal(
    channel, optout_signal, django_capture_on_commit_callbacks
):
    message = make_sent(channel, "owner@example-shop-4.test")
    user = get_user_model().objects.create_user("sales")

    with mock.patch(NOTIFY) as notify:
        reply = ingest(channel, eml("optout_pl.eml"))

    assert reply.kind == ReplyKind.SUSPECTED_OPTOUT and state_of(message).stop_reason == SequenceStopReason.PAUSED
    assert Thread.objects.get(pk=message.thread_id).status == ThreadStatus.REPLIED
    assert notify.call_args.kwargs["severity"] == "medium" and not Suppression.objects.exists()

    with django_capture_on_commit_callbacks(execute=True):
        optout_service.confirm(reply, user=user)

    suppression = Suppression.objects.get()
    assert (suppression.value, suppression.reason, suppression.created_by) == (
        "owner@example-shop-4.test",
        "Confirmed from a reply",
        user,
    )
    assert state_of(message).stop_reason == SequenceStopReason.OPTOUT
    expected = {"subject_ref": "leads.Company:1", "email": "owner@example-shop-4.test", "channel_idx": channel.idx}
    assert [{k: call[k] for k in expected} for call in optout_signal] == [expected]
    with pytest.raises(optout_service.OptoutStateError):
        optout_service.confirm(reply, user=user)


def test_confirmed_optout_withdraws_the_waiting_drafts_of_the_address(channel, django_capture_on_commit_callbacks):
    message = make_sent(channel, "owner@example-shop-4.test")
    waiting = Message.objects.create(thread=message.thread, status=MessageStatus.REVIEW_REQUIRED, subject="Again")
    with mock.patch(NOTIFY):
        reply = ingest(channel, eml("optout_pl.eml"))

    with django_capture_on_commit_callbacks(execute=True):
        optout_service.confirm(reply, user=None)

    waiting.refresh_from_db()
    assert (waiting.status, waiting.reject_reason, waiting.reviewed_by) == (
        MessageStatus.REJECTED,
        "the recipient opted out",
        None,
    )


def test_optout_english_phrase_on_english_thread(channel):
    make_sent(channel, "owner@example-shop-5.test", language="EN")
    with mock.patch(NOTIFY):
        assert ingest(channel, eml("optout_en.eml")).kind == ReplyKind.SUSPECTED_OPTOUT


def test_optout_confirm_without_agreements_no_import_error(channel, django_capture_on_commit_callbacks):
    make_sent(channel, "owner@example-shop-4.test")
    with mock.patch(NOTIFY):
        reply = ingest(channel, eml("optout_pl.eml"))
    optout_service._objection_service.cache_clear()

    with django_capture_on_commit_callbacks(execute=True):
        optout_service.confirm(reply, user=None)

    assert optout_service._objection_service() is None
    optout_service._objection_service.cache_clear()


def test_optout_confirm_records_objection_when_agreements_installed(
    channel, monkeypatch, django_capture_on_commit_callbacks
):
    make_sent(channel, "owner@example-shop-4.test")
    with mock.patch(NOTIFY):
        reply = ingest(channel, eml("optout_pl.eml"))
    fake = SimpleNamespace(record_objection=mock.Mock())
    monkeypatch.setattr(optout_service, "_objection_service", lambda: fake)

    with django_capture_on_commit_callbacks(execute=True):
        optout_service.confirm(reply, user=None)

    fake.record_objection.assert_called_once_with(
        channel_idx=channel.idx, email="owner@example-shop-4.test", source="communicator", reason="reply opt-out"
    )


def go_live(channel) -> Channel:
    Channel.objects.filter(pk=channel.pk).update(mode=ChannelMode.LIVE, live_enabled=True)
    channel.refresh_from_db()
    return channel


def test_C24_dsn_hard_bounce_failed_suppressed_sequence_stopped_notify_low(channel):
    go_live(channel)
    message = make_sent(channel, "owner@example-shop-6.test")

    with mock.patch(NOTIFY) as notify:
        reply = ingest(channel, eml("dsn_hard.eml"))

    message.refresh_from_db()
    assert (reply.kind, reply.matched_by, reply.message_id) == (ReplyKind.BOUNCE_HARD, ReplyMatch.DSN, message.pk)
    assert (message.status, message.failure_code) == (MessageStatus.FAILED, "bounce")
    assert Suppression.objects.get().value == "owner@example-shop-6.test"
    assert state_of(message).stop_reason == SequenceStopReason.BOUNCE
    assert Thread.objects.get(pk=message.thread_id).status == ThreadStatus.OPEN
    assert notify.call_args.kwargs["severity"] == "low" and notify.call_args.kwargs["title"] == "Bounce"


def test_C25_dsn_soft_bounce_retry_after_24h_then_failed(channel):
    message = make_sent(channel, "owner@example-shop-6.test")

    ingest(channel, eml("dsn_soft.eml"))

    message.refresh_from_db()
    assert message.status == MessageStatus.SCHEDULED and message.scheduled_at == message.bounce_retry_at
    assert abs(message.bounce_retry_at - timezone.now() - timedelta(hours=24)) < timedelta(minutes=1)
    resent_id = "<communicator-1-resent00@mail.example.test>"
    message_service.transition(message, MessageStatus.SENDING)
    message_service.transition(message, MessageStatus.SENT, fields={"message_id": resent_id})

    second = eml("dsn_soft.eml", resent_id).replace(b"<dsn-soft-1@", b"<dsn-soft-2@")
    ingest(channel, second)

    message.refresh_from_db()
    assert (message.status, message.failure_code) == (MessageStatus.FAILED, "bounce")
    assert Reply.objects.filter(kind=ReplyKind.BOUNCE_SOFT).count() == 2 and not Suppression.objects.exists()


def test_C26_duplicate_inbound_message_id_idempotent(channel, django_capture_on_commit_callbacks):
    make_sent(channel, "owner@example-shop-1.test")

    with mock.patch(NOTIFY) as notify, django_capture_on_commit_callbacks(execute=True):
        first = ingest(channel, eml("reply_plain.eml"))
        again = ingest(channel, eml("duplicate.eml"))

    assert again.pk == first.pk and Reply.objects.count() == 1 and notify.call_count == 1
    assert "can we talk on Thursday" in Reply.objects.get().body_text


def test_in_reply_to_wins_over_a_newer_references_id(channel):
    answered = make_sent(channel, "owner@example-shop-1.test", message_id="<old@mail.example.test>", ref="x:1")
    make_sent(channel, "owner@example-shop-1.test", message_id="<new@mail.example.test>", ref="x:2")
    raw = eml("reply_plain.eml", "<old@mail.example.test>").replace(
        b"References: <old@mail.example.test>", b"References: <new@mail.example.test>"
    )

    with mock.patch(NOTIFY):
        assert ingest(channel, raw).message_id == answered.pk


def test_own_outbound_mail_in_the_mailbox_is_ignored(channel):
    make_sent(channel, "owner@example-shop-1.test", message_id="<reply-plain-1@example-shop-1.test>")
    assert ingest(channel, eml("reply_plain.eml")) is None and not Reply.objects.exists()


class FakeImap:
    """Enough of imaplib.IMAP4 for the poll: EXAMINE with UIDVALIDITY, UID SEARCH n:* (always includes the highest
    UID), FETCH RFC822.SIZE / BODY.PEEK[]. `status` forces a command's answer, `fetched` records FETCH items."""

    def __init__(self, mails: dict[int, bytes], uidvalidity: int = 1):
        self.mails, self.login_error, self.uidvalidity = mails, None, uidvalidity
        self.status, self.fetched = {}, []

    def __call__(self, host, port, timeout):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def shutdown(self):
        pass

    def login(self, user, password):
        if self.login_error:
            raise self.login_error

    def select(self, folder, readonly=False):
        assert readonly, "the poll must never change flags"
        return "OK", [str(len(self.mails)).encode()]

    def response(self, code):
        return code, [str(self.uidvalidity).encode()]

    def uid(self, command, *args):
        if command in self.status:
            return self.status[command], [None]
        if command == "SEARCH":
            low = int(args[1].split()[1].split(":")[0])
            uids = {uid for uid in self.mails if uid >= low} | ({max(self.mails)} if self.mails else set())
            return "OK", [b" ".join(str(uid).encode() for uid in sorted(uids))]
        self.fetched.append(args[1])
        raw = self.mails[int(args[0])]
        if args[1] == "(RFC822.SIZE)":
            return "OK", [f"{args[0]} (UID {args[0]} RFC822.SIZE {len(raw)})".encode()]
        return "OK", [(f"{args[0]} (UID {args[0]} BODY[] {{{len(raw)}}}".encode(), raw), b")"]


@pytest.fixture
def mailbox(channel):
    return Mailbox.objects.create(
        channel=channel,
        address="replies@mail.example.test",
        receive_enabled=True,
        imap_host="imap.test",
        imap_port=143,
        imap_use_ssl=False,
        imap_user="u",
        imap_password=IMAP_SECRET,  # noqa: S106
    )


def test_unmatched_mail_dropped_cursor_advances(channel, mailbox):
    make_sent(channel, "owner@example-shop-1.test")
    fake = FakeImap({3: eml("reply_no_headers.eml"), 5: eml("reply_plain.eml")})

    with mock.patch.object(imaplib, "IMAP4", fake), mock.patch(NOTIFY):
        first = poll_service.poll_all()
        second = poll_service.poll_all()

    mailbox.refresh_from_db()
    zero = {"ingested": 0, "skipped": 0, "quarantined": 0}
    assert (dict(first), dict(second)) == ({**zero, "ingested": 1, "skipped": 1}, zero)
    assert (mailbox.last_uid, Reply.objects.count()) == (5, 1) and mailbox.last_polled_at is not None


def test_imap_error_raises_for_retry_and_notifies_once_a_day(channel, mailbox):
    fake = FakeImap({})
    fake.login_error = IMAP_ERROR("auth failed")

    with mock.patch.object(imaplib, "IMAP4", fake), mock.patch(NOTIFY) as notify:
        for _ in range(2):
            with pytest.raises(IMAP_ERROR):
                poll_service.poll_all()

    assert (
        notify.call_count == 1
        and notify.call_args.kwargs["title"] == "IMAP poll of mailbox replies@mail.example.test failed"
    )


def test_poll_now_absent_outside_development(channel, admin_api, once_backend):
    assert admin_api.post(api_url("test/poll-now/")).json() == {"ingested": 0, "skipped": 0, "quarantined": 0}
    with override_settings(ENVIRONMENT="production"):
        assert admin_api.post(api_url("test/poll-now/")).status_code == 404


def test_optout_actions_api(channel, admin_api):
    make_sent(channel, "owner@example-shop-4.test")
    with mock.patch(NOTIFY):
        suspicion = ingest(channel, eml("optout_pl.eml"))
        auto = ingest(channel, eml("autoresponder.eml"))

    assert admin_api.post(api_url(f"replies/{auto.pk}/confirm-optout/")).status_code == 409
    assert admin_api.post(api_url(f"replies/{suspicion.pk}/dismiss-optout/")).json()["kind"] == "reply"
    assert admin_api.post(api_url(f"replies/{suspicion.pk}/confirm-optout/")).status_code == 409
    assert admin_api.post(api_url("replies/999999/confirm-optout/")).status_code == 404
    listed = admin_api.get(api_url("replies/?kind=auto")).json()
    assert [row["id"] for row in listed["results"]] == [auto.pk]


def test_confirm_optout_api_suppresses(channel, admin_api):
    make_sent(channel, "owner@example-shop-4.test")
    with mock.patch(NOTIFY):
        suspicion = ingest(channel, eml("optout_pl.eml"))

    response = admin_api.post(api_url(f"replies/{suspicion.pk}/confirm-optout/"))

    assert response.status_code == 200 and response.json()["optout_confirmed_at"]
    values = [row["value"] for row in admin_api.get(api_url("suppressions/")).json()["results"]]
    assert values == ["owner@example-shop-4.test"]


def test_threads_list_filters_by_subject_ref(channel, admin_api):
    make_sent(channel, "a@example-shop-1.test", message_id="<a@x.test>", ref="leads.Company:1")
    make_sent(channel, "b@example-shop-1.test", message_id="<b@x.test>", ref="leads.Company:2")

    rows = admin_api.get(api_url("threads/?subject_ref=leads.Company:2")).json()["results"]

    assert [row["recipient_email"] for row in rows] == ["b@example-shop-1.test"]


def test_thread_timeline_in_at_most_5_queries(channel, admin_api, django_assert_max_num_queries):
    """4 before escalations existed; the escalation journal of the thread is the fifth."""
    message = make_sent(channel, "owner@example-shop-1.test")
    with mock.patch(NOTIFY):
        ingest(channel, eml("reply_plain.eml"))
    url = api_url(f"threads/{message.thread_id}/")

    with django_assert_max_num_queries(5):
        response = admin_api.get(url)

    timeline = response.json()["timeline"]
    assert [(e["kind"], e["reply_kind"]) for e in timeline] == [("message", ""), ("reply", "reply")]
    assert admin_api.get(api_url("threads/999999/")).status_code == 404


def test_item13_timeline_entries_carry_the_message_id(channel, admin_api):
    message = make_sent(channel, "owner@example-shop-1.test")
    with mock.patch(NOTIFY):
        ingest(channel, eml("reply_plain.eml"))

    timeline = admin_api.get(api_url(f"threads/{message.thread_id}/")).json()["timeline"]

    assert [(e["kind"], e["message_id"]) for e in timeline] == [("message", message.pk), ("reply", None)]


def test_inbound_admin_pages_render(client, channel, mailbox):
    client.force_login(get_user_model().objects.create_superuser("root", "root@example.test", "pw"))
    for url in (
        "mailbox",
        "reply",
        "inboundquarantine",
        f"mailbox/{mailbox.pk}/change",
        "mailboxpauselog",
        "healthpolicy",
    ):
        assert client.get(f"/admin/django_communicator/{url}/").status_code == 200


# --- FIX-07: cursor safety, UIDVALIDITY, sanitising and size ---


def poll(fake: FakeImap, **patches):
    with mock.patch.object(imaplib, "IMAP4", fake), mock.patch(NOTIFY):
        return poll_service.poll_all(**patches)


def test_C21_transient_db_error_does_not_advance_cursor(channel, mailbox):
    make_sent(channel, "owner@example-shop-1.test")
    fake = FakeImap({4: eml("reply_plain.eml")})

    with mock.patch.object(inbound_service, "ingest", side_effect=OperationalError("db down")):
        with pytest.raises(OperationalError):
            poll(fake)
    mailbox.refresh_from_db()
    assert (mailbox.last_uid, Reply.objects.count()) == (0, 0)

    assert poll(fake)["ingested"] == 1
    mailbox.refresh_from_db()
    assert mailbox.last_uid == 4


def test_fetch_no_does_not_advance_cursor(channel, mailbox):
    fake = FakeImap({4: eml("reply_plain.eml")})
    fake.status["FETCH"] = "NO"

    with pytest.raises(poll_service.ImapStatusError):
        poll(fake)

    mailbox.refresh_from_db()
    assert mailbox.last_uid == 0 and not InboundQuarantine.objects.exists()


def test_search_no_isolated_to_one_mailbox(channel, mailbox):
    other = ChannelFactory(idx="second-channel", label="Second")
    make_sent(other, "owner@example-shop-1.test")
    good = Mailbox.objects.create(
        channel=other,
        address="good@mail.example.test",
        imap_host="imap.good.test",
        imap_password=IMAP_SECRET,
        receive_enabled=True,
    )
    broken, working = FakeImap({}), FakeImap({2: eml("reply_plain.eml")})
    broken.status["SEARCH"] = "NO"

    with mock.patch.object(imaplib, "IMAP4", lambda host, *a, **k: working if host == "imap.good.test" else broken):
        with mock.patch.object(imaplib, "IMAP4_SSL", lambda host, *a, **k: working), mock.patch(NOTIFY) as notify:
            with pytest.raises(poll_service.ImapStatusError):
                poll_service.poll_all()

    good.refresh_from_db()
    assert (good.last_uid, Reply.objects.filter(channel=other).count()) == (2, 1)
    assert "IMAP poll of mailbox replies@mail.example.test failed" in [c.kwargs["title"] for c in notify.call_args_list]


def test_unparseable_mail_quarantined_and_cursor_advances(channel, mailbox):
    fake = FakeImap({7: eml("reply_plain.eml")})

    with mock.patch.object(inbound_service, "ingest", side_effect=ValueError("broken header")):
        counts = poll(fake)

    mailbox.refresh_from_db()
    row = InboundQuarantine.objects.get()
    assert (counts["quarantined"], mailbox.last_uid) == (1, 7)
    assert (row.mailbox_id, row.uid, row.reason, row.size) == (
        mailbox.pk,
        7,
        QuarantineReason.UNPARSEABLE,
        len(fake.mails[7]),
    )


def test_uidvalidity_change_rescans_without_duplicates(channel, mailbox):
    make_sent(channel, "owner@example-shop-1.test")
    with mock.patch(NOTIFY):
        ingest(channel, eml("reply_plain.eml"))
    Mailbox.objects.filter(pk=mailbox.pk).update(last_uid=50, uidvalidity=1)

    with mock.patch.object(imaplib, "IMAP4", FakeImap({1: eml("reply_plain.eml")}, uidvalidity=2)):
        with mock.patch(NOTIFY) as notify:
            counts = poll_service.poll_all()

    mailbox.refresh_from_db()
    assert (mailbox.uidvalidity, mailbox.last_uid, counts["ingested"]) == (2, 1, 1)
    assert Reply.objects.count() == 1 and notify.call_count == 0


def test_deleting_newest_mail_does_not_rescan(channel, mailbox):
    Mailbox.objects.filter(pk=mailbox.pk).update(last_uid=5, uidvalidity=1)
    fake = FakeImap({3: eml("reply_plain.eml")})

    with mock.patch.object(inbound_service, "ingest") as ingested:
        counts = poll(fake)

    mailbox.refresh_from_db()
    assert (mailbox.last_uid, sum(counts.values()), ingested.call_count, fake.fetched) == (5, 0, 0, [])


def test_mailbox_change_resets_cursor(channel, mailbox, admin_api):
    Mailbox.objects.filter(pk=mailbox.pk).update(last_uid=9, uidvalidity=3)
    url = api_url(f"mailboxes/{mailbox.pk}/")

    assert admin_api.patch(url, {"folder": "INBOX", "daily_cap": 5}, format="json").json()["last_uid"] == 9
    moved = admin_api.patch(url, {"folder": "Replies"}, format="json")

    mailbox.refresh_from_db()
    assert (moved.json()["last_uid"], mailbox.last_uid, mailbox.uidvalidity) == (0, 0, None)


def test_nul_and_overlong_headers_sanitised(channel):
    message = make_sent(channel, "owner@example-shop-1.test")
    long_from = b"a" * 300 + b"@example-shop-1.test"
    raw = (
        eml("reply_plain.eml")
        .replace(b"<reply-plain-1@example-shop-1.test>", b"<" + b"x" * 1200 + b"@example-shop-1.test>")
        .replace(b"owner@example-shop-1.test>", long_from + b">", 1)
        .replace(b"Subject: Re: Your shop audit", b"Subject: Re: Your\x00 shop audit")
        .replace(b"thanks for the audit.", b"thanks\x00 for the audit.")
    )

    with mock.patch(NOTIFY):
        reply = ingest(channel, raw)

    reply.refresh_from_db()
    assert (reply.message_id, reply.subject, len(reply.from_email)) == (message.pk, "Re: Your shop audit", 254)
    assert "thanks for the audit." in reply.body_text and len(reply.inbound_message_id) == 998
    assert all("\x00" not in value and len(value) <= 998 for value in reply.raw_headers.values())


def test_oversized_mail_quarantined_without_fetch(channel, mailbox, monkeypatch):
    monkeypatch.setattr(communicator_settings, "COMMUNICATOR_INBOUND_MAX_BYTES", 100)
    fake = FakeImap({3: eml("reply_plain.eml")})

    counts = poll(fake)

    mailbox.refresh_from_db()
    assert (counts["quarantined"], mailbox.last_uid, fake.fetched) == (1, 3, ["(RFC822.SIZE)"])
    assert InboundQuarantine.objects.get().reason == QuarantineReason.OVERSIZED


# --- FIX-07: DSN trust and soft bounces ---


def test_C22_forged_dsn_other_recipient_does_not_suppress(channel):
    go_live(channel)
    message = make_sent(channel, "owner@example-shop-6.test")
    raw = eml("dsn_hard.eml").replace(b"rfc822; owner@example-shop-6.test", b"rfc822; victim@example-shop-9.test")

    assert ingest(channel, raw) is None

    message.refresh_from_db()
    assert message.status == MessageStatus.SENT and not Suppression.objects.exists()


def test_forwarded_bounce_in_reply_is_a_reply_not_a_dsn(channel):
    go_live(channel)
    message = make_sent(channel, "owner@example-shop-6.test")
    forward = EmailMessage()
    forward["From"], forward["Subject"] = "Owner <owner@example-shop-6.test>", "Fwd: your mail bounced"
    forward["Message-ID"], forward["In-Reply-To"] = "<fwd-1@example-shop-6.test>", OUR_ID
    forward.set_content("Hello, why did this bounce?")
    forward.add_attachment(inbound_service.mail_parser.parse(eml("dsn_hard.eml")))

    with mock.patch(NOTIFY):
        reply = ingest(channel, forward.as_bytes())

    message.refresh_from_db()
    assert (reply.kind, message.status) == (ReplyKind.REPLY, MessageStatus.SENT) and not Suppression.objects.exists()


def test_dsn_in_sandbox_does_not_suppress(channel, sandbox):
    message = make_sent(sandbox, "owner@example-shop-6.test")

    with mock.patch(NOTIFY):
        assert ingest(sandbox, eml("dsn_hard.eml")).kind == ReplyKind.BOUNCE_HARD

    message.refresh_from_db()
    assert (message.status, state_of(message).stop_reason) == (MessageStatus.FAILED, SequenceStopReason.BOUNCE)
    assert not Suppression.objects.exists()


def test_C23_delayed_dsn_no_resend(channel):
    message = make_sent(channel, "owner@example-shop-6.test")

    reply = ingest(channel, eml("dsn_soft.eml").replace(b"Action: failed", b"Action: delayed"))

    message.refresh_from_db()
    assert (reply.kind, message.status, message.bounce_retry_at) == (ReplyKind.BOUNCE_SOFT, MessageStatus.SENT, None)
    assert message.delivery_note == "delayed 4.2.2"


def test_second_soft_bounce_while_pending_ignored(channel):
    message = make_sent(channel, "owner@example-shop-6.test")
    ingest(channel, eml("dsn_soft.eml"))
    message.refresh_from_db()
    retry_at = message.bounce_retry_at

    ingest(channel, eml("dsn_soft.eml").replace(b"<dsn-soft-1@", b"<dsn-soft-2@"))

    message.refresh_from_db()
    assert (message.status, message.bounce_retry_at, message.failure_code) == (MessageStatus.SCHEDULED, retry_at, "")


# --- FIX-07: opt-out ---


def test_C24_quoted_footer_is_not_optout(channel):
    make_sent(channel, "owner@example-shop-1.test", language="EN")
    raw = eml("reply_plain.eml").replace(
        b"> Here is what we found on your shop.", b"> Here is what we found.\n> -- \n> Unsubscribe: reply STOP"
    )

    with mock.patch(NOTIFY):
        assert ingest(channel, raw).kind == ReplyKind.REPLY


def test_C24_confirmed_optout_suppresses_thread_recipient(channel, optout_signal, django_capture_on_commit_callbacks):
    make_sent(channel, "owner@example-shop-4.test")
    raw = eml("optout_pl.eml").replace(b"<owner@example-shop-4.test>", b"<assistant@example-shop-4.test>")
    with mock.patch(NOTIFY):
        reply = ingest(channel, raw)

    with django_capture_on_commit_callbacks(execute=True):
        optout_service.confirm(reply, user=None)

    assert list(Suppression.objects.values_list("value", flat=True)) == ["owner@example-shop-4.test"]
    assert [call["email"] for call in optout_signal] == ["owner@example-shop-4.test"]


def test_old_mail_does_not_attach_to_newer_thread(channel):
    make_sent(channel, "owner@example-shop-2.test", sent_at=timezone.now())
    raw = eml("reply_no_headers.eml").replace(b"Mon, 14 Sep 2026 11:20:00", b"Mon, 14 Sep 2020 11:20:00")

    with mock.patch(NOTIFY):
        assert ingest(channel, raw) is None
    assert not Reply.objects.exists()


def test_objection_error_does_not_500(channel, admin_api, monkeypatch, django_capture_on_commit_callbacks):
    make_sent(channel, "owner@example-shop-4.test")
    with mock.patch(NOTIFY):
        suspicion = ingest(channel, eml("optout_pl.eml"))
    fake = SimpleNamespace(record_objection=mock.Mock(side_effect=RuntimeError("agreements down")))
    monkeypatch.setattr(optout_service, "_objection_service", lambda: fake)

    with mock.patch.object(tasks.record_objection, "apply_async") as retry:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_api.post(api_url(f"replies/{suspicion.pk}/confirm-optout/"))

    assert response.status_code == 200
    retry.assert_called_once_with((channel.idx, "owner@example-shop-4.test"), countdown=60)


def test_resume_sequence_after_dismissed_optout(channel, admin_api):
    message = make_sent(channel, "owner@example-shop-4.test")
    SequenceStep.objects.create(sequence=state_of(message).sequence, number=1, days_after_previous=3, template_key="f")
    with mock.patch(NOTIFY):
        suspicion = ingest(channel, eml("optout_pl.eml"))
    url = api_url(f"threads/{message.thread_id}/resume-sequence/")

    assert admin_api.post(url).status_code == 409
    admin_api.post(api_url(f"replies/{suspicion.pk}/dismiss-optout/"))
    resumed = admin_api.post(url)

    state = state_of(message)
    assert resumed.status_code == 200 and (state.stopped_at, state.stop_reason) == (None, "")
    assert state.next_due_at == message.sent_at + timedelta(days=3)
    assert Thread.objects.get(pk=message.thread_id).status == ThreadStatus.OPEN
    assert admin_api.post(url).status_code == 409


# --- FIX-07: scoping ---


def test_same_mail_in_two_channels_ingested_twice(channel):
    other = ChannelFactory(idx="second-channel", label="Second")
    make_sent(channel, "owner@example-shop-1.test")
    make_sent(other, "owner@example-shop-1.test")

    with mock.patch(NOTIFY):
        first, second = ingest(channel, eml("reply_plain.eml")), ingest(other, eml("reply_plain.eml"))

    assert first.pk != second.pk and {first.channel_id, second.channel_id} == {channel.pk, other.pk}


def test_reply_does_not_reopen_closed_thread(channel):
    message = make_sent(channel, "owner@example-shop-1.test")
    Thread.objects.filter(pk=message.thread_id).update(status=ThreadStatus.CLOSED)

    with mock.patch(NOTIFY):
        reply = ingest(channel, eml("reply_plain.eml"))

    assert reply.thread_id == message.thread_id
    assert Thread.objects.get(pk=message.thread_id).status == ThreadStatus.CLOSED


def test_dev_poll_now_scoped_to_channel(channel, mailbox, admin_api, once_backend):
    other = ChannelFactory(idx="second-channel", label="Second")
    Mailbox.objects.create(
        channel=other,
        address="o@mail.example.test",
        imap_host="imap.other.test",
        imap_password=IMAP_SECRET,
        receive_enabled=True,
    )
    poll_inbox = tasks.poll_inbox
    with mock.patch.object(poll_service, "poll_mailbox", return_value={"ingested": 1}) as polled:
        assert admin_api.post(api_url("test/poll-now/")).json()["ingested"] == 1
        key = poll_inbox.get_key((), {})
        poll_inbox.once_backend.raise_or_lock(key, timeout=60)
        try:
            assert admin_api.post(api_url("test/poll-now/")).status_code == 409
        finally:
            poll_inbox.once_backend.clear_lock(key)

    assert [call.args[0].pk for call in polled.call_args_list] == [mailbox.pk]


# Opt-out phrases are matched on folded text, so natural wording and stems are caught.


@pytest.mark.parametrize(
    "body",
    [
        "Prosimy o usunięcie mnie z listy.",
        "Proszę o nie kontaktowanie się z nami w tej sprawie.",
        "PROSZĘ MNIE WYPISAĆ",
        "Rezygnujemy z dalszej korespondencji",
        "Nie jesteśmy zainteresowani, dziękujemy",
        "Prosze nie pisac wiecej",
        "Proszę\nnie\npisać",
    ],
)
def test_polish_refusals_are_suspected_optouts(body):
    thread = SimpleNamespace(recipient_language=SimpleNamespace(iso2="PL"))

    assert inbound_service.has_optout_phrase(thread, body)


@pytest.mark.parametrize(
    "body",
    ["Dzień dobry, chętnie porozmawiam we wtorek.", "Proszę przesłać ofertę.", "Czy możemy się umówić na 15:00?"],
)
def test_ordinary_polish_replies_are_not_suspected(body):
    thread = SimpleNamespace(recipient_language=SimpleNamespace(iso2="PL"))

    assert not inbound_service.has_optout_phrase(thread, body)


@pytest.mark.parametrize(
    "body", ["Please don't email me again", "Take me off this list", "We are not interested, thanks", "OPT-OUT"]
)
def test_english_refusals_are_suspected_optouts(body):
    thread = SimpleNamespace(recipient_language=SimpleNamespace(iso2="EN"))

    assert inbound_service.has_optout_phrase(thread, body)


def test_languageless_thread_uses_every_list():
    thread = SimpleNamespace(recipient_language=None)

    assert inbound_service.has_optout_phrase(thread, "usuń mnie z bazy")
    assert inbound_service.has_optout_phrase(thread, "remove me please")


def test_fold_lowers_strips_diacritics_and_l_stroke():
    assert inbound_service.fold("Łódź, ŻÓŁĆ!  ok") == "lodz zolc ok"
    assert inbound_service.fold(inbound_service.fold("Łódź")) == "lodz"


def test_soft_refusal_is_a_suspicion_that_pauses_the_sequence(channel):
    message = make_sent(channel, "owner@example-shop-4.test")
    raw = eml("optout_pl.eml").replace(
        "Proszę nie pisać do mnie więcej.".encode(), "Nie jesteśmy zainteresowani.".encode()
    )

    with mock.patch(NOTIFY):
        reply = ingest(channel, raw)

    assert reply.kind == ReplyKind.SUSPECTED_OPTOUT and state_of(message).stop_reason == SequenceStopReason.PAUSED
    assert not Suppression.objects.exists()


# Spam complaints (ARF) and the bounce signal.


@pytest.fixture
def bounced():
    calls = []

    def receiver(**kwargs):
        calls.append(kwargs)

    message_bounced.connect(receiver)
    yield calls
    message_bounced.disconnect(receiver)


@pytest.fixture
def feedback_on(monkeypatch):
    monkeypatch.setattr(communicator_settings, "COMMUNICATOR_COMPLAINT_FEEDBACK", True)


def arf(feedback_type: str = "abuse", message_id: str = OUR_ID) -> bytes:
    return eml("arf_abuse.eml", message_id).replace(b"{feedback_type}", feedback_type.encode())


def test_complaints_are_ignored_while_the_feedback_loop_is_off(channel):
    go_live(channel)
    make_sent(channel, "owner@example-shop-6.test")

    assert ingest(channel, arf()) is None
    assert not Suppression.objects.exists() and not Reply.objects.exists()


def test_live_complaint_suppresses_stops_the_sequence_notifies_and_signals(
    channel, bounced, feedback_on, django_capture_on_commit_callbacks
):
    go_live(channel)
    message = make_sent(channel, "owner@example-shop-6.test")

    with mock.patch(NOTIFY) as notify, django_capture_on_commit_callbacks(execute=True):
        reply = ingest(channel, arf())

    message.refresh_from_db()
    assert (reply.kind, reply.matched_by, reply.message_id) == (ReplyKind.COMPLAINT, ReplyMatch.FEEDBACK, message.pk)
    assert message.status == MessageStatus.SENT
    row = Suppression.objects.get()
    assert (row.value, row.reason) == ("owner@example-shop-6.test", "complaint")
    assert state_of(message).stop_reason == SequenceStopReason.COMPLAINT
    assert notify.call_args.kwargs["severity"] == "high" and notify.call_args.kwargs["title"] == "Spam complaint"
    assert [(c["hard"], c["reason"], c["message"].pk) for c in bounced] == [(True, "complaint", message.pk)]
    assert ingest(channel, arf()).pk == reply.pk


def test_fraud_report_is_a_complaint(channel, feedback_on):
    make_sent(channel, "owner@example-shop-6.test")

    assert ingest(channel, arf("fraud")).kind == ReplyKind.COMPLAINT


def test_complaint_in_sandbox_is_stored_but_changes_nothing(
    channel, sandbox, bounced, feedback_on, django_capture_on_commit_callbacks
):
    message = make_sent(channel, "owner@example-shop-6.test")

    with mock.patch(NOTIFY) as notify, django_capture_on_commit_callbacks(execute=True):
        reply = ingest(channel, arf())

    assert reply.kind == ReplyKind.COMPLAINT and not Suppression.objects.exists() and not bounced
    assert state_of(message).stopped_at is None and not notify.called


def test_not_spam_reports_are_ignored(channel, feedback_on):
    go_live(channel)
    make_sent(channel, "owner@example-shop-6.test")

    assert ingest(channel, arf("not-spam")) is None
    assert not Suppression.objects.exists()


def test_redacted_recipient_still_counts_by_message_id(channel, feedback_on):
    go_live(channel)
    make_sent(channel, "owner@example-shop-6.test")
    redacted = arf().replace(b"<owner@example-shop-6.test>", b"<redacted@fbl.example-shop-6.test>")

    with mock.patch(NOTIFY):
        assert ingest(channel, redacted).kind == ReplyKind.COMPLAINT

    assert Suppression.objects.get().value == "owner@example-shop-6.test"


def test_complaint_for_an_unknown_message_is_ignored(channel, feedback_on):
    make_sent(channel, "owner@example-shop-6.test")

    assert ingest(channel, arf(message_id="<unknown@mail.example.test>")) is None


def test_live_hard_bounce_sends_message_bounced(channel, bounced, django_capture_on_commit_callbacks):
    go_live(channel)
    message = make_sent(channel, "owner@example-shop-6.test")

    with django_capture_on_commit_callbacks(execute=True):
        ingest(channel, eml("dsn_hard.eml"))

    assert [(c["hard"], c["reason"], c["message"].pk) for c in bounced] == [(True, "", message.pk)]


def test_sandbox_hard_bounce_sends_no_signal(channel, sandbox, bounced, django_capture_on_commit_callbacks):
    make_sent(channel, "owner@example-shop-6.test")

    with django_capture_on_commit_callbacks(execute=True):
        ingest(channel, eml("dsn_hard.eml"))

    assert bounced == []


def test_our_quoted_unsubscribe_line_is_not_an_optout():
    thread = SimpleNamespace(recipient_language=SimpleNamespace(iso2="PL"))
    body = (
        "Dziękuję, proszę o telefon we wtorek.\n\nFrom: Outreach\nSent: Monday\nWypisz się z listy: "
        "https://api.example.test/api/communicator/v2/public/unsubscribe/abc/"
    )

    assert not inbound_service.has_optout_phrase(thread, body)


def _receiving(channel, address: str, host: str) -> Mailbox:
    return Mailbox.objects.create(
        channel=channel, address=address, imap_host=host, imap_use_ssl=False, imap_password=IMAP_SECRET,
        receive_enabled=True,
    )  # fmt: skip


def test_two_mailboxes_of_one_channel_keep_their_own_cursor(channel, mailbox):
    second = _receiving(channel, "anna@mail.example.test", "imap.second.test")
    make_sent(channel, "owner@example-shop-1.test")
    first_box, second_box = FakeImap({4: eml("reply_plain.eml")}), FakeImap({9: eml("reply_no_headers.eml")})
    route = {"imap.test": first_box, "imap.second.test": second_box}

    with mock.patch.object(imaplib, "IMAP4", lambda host, *a, **k: route[host]), mock.patch(NOTIFY):
        counts = poll_service.poll_all(channel)

    mailbox.refresh_from_db()
    second.refresh_from_db()
    assert (mailbox.last_uid, second.last_uid, counts["ingested"]) == (4, 9, 1)


def test_every_broken_mailbox_is_announced(channel, mailbox):
    _receiving(channel, "anna@mail.example.test", "imap.second.test")
    broken = FakeImap({})
    broken.login_error = IMAP_ERROR("auth failed")

    with mock.patch.object(imaplib, "IMAP4", broken), mock.patch(NOTIFY) as notify:
        with pytest.raises(IMAP_ERROR):
            poll_service.poll_all()

    titles = sorted(call.kwargs["title"] for call in notify.call_args_list)
    assert titles == [
        "IMAP poll of mailbox anna@mail.example.test failed",
        "IMAP poll of mailbox replies@mail.example.test failed",
    ]


def test_receiving_mailbox_without_password_is_not_logged_in(channel, mailbox):
    Mailbox.objects.filter(pk=mailbox.pk).update(imap_password="")
    fake = FakeImap({})

    with mock.patch.object(imaplib, "IMAP4", mock.Mock(side_effect=fake)) as opened, mock.patch(NOTIFY) as notify:
        with pytest.raises(mailbox_service.MailboxLoginError):
            poll_service.poll_all()

    assert (opened.call_count, notify.call_count) == (0, 1)
