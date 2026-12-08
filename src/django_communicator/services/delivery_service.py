# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Delivery of one due message in its channel mode. Called only by `send_service` (the `send_due` beat).

Send-once: the message is claimed `sending` in a committed transaction, SMTP runs outside any transaction and a
second short transaction records the outcome. A claim that never got its outcome is not re-sent: after
`COMMUNICATOR_SENDING_STALE_MINUTES` it ends `failed/send_outcome_unknown`.

dry_run → `would_send`, no SMTP. sandbox → the sandbox mailbox. live → the recipient, only while the live double
gate holds for the re-read channel. SMTP 5xx → `failed/smtp` (+ suppression of the recipient only when RCPT was
refused with 550/551/553/554 in live); 4xx and transport errors → `scheduled` for the next run, `failed/smtp`
after `COMMUNICATOR_SMTP_MAX_ATTEMPTS`.

A message whose thread sends from a mailbox that is paused, disabled or needs a login waits (`deferred`). A missing
or refused login is an outcome of that message only: it waits, the mailbox gets `needs_login` and the run goes on
with the other messages. So does a channel without an SMTP entry.
"""

import logging
import smtplib
from datetime import datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from django_communicator import settings as communicator_settings
from django_communicator.enums import ChannelMode, FailureCode, MailboxState, MessageStatus, SuppressionSource
from django_communicator.models import Channel, Message
from django_communicator.services import (
    address_service,
    alert_service,
    channel_service,
    health_service,
    mail_builder,
    mailbox_service,
    message_service,
    preflight_service,
    sequence_service,
    suppression_service,
)
from django_communicator.signals import message_bounced, message_sent

logger = logging.getLogger(__name__)

DEFERRED = "deferred"
HARD_BOUNCE_CODES = frozenset({550, 551, 553, 554})
# The provider's daily sending limit of the sender (Gmail: "550 5.4.5 Daily user sending limit exceeded"): a 5xx that
# is about the mailbox, never the recipient.
SEND_LIMIT_MARKERS = ("5.4.5", "daily sending limit", "daily user sending limit")
LIVE_REFUSED = "Live sending refused"


def deliver(message: Message, *, now: datetime) -> str:
    """Outcome: `sent`, `would_send`, `suppressed`, `skipped`, `failed` or `deferred`.

    Mailbox hold, suppression, follow-up blocker and mail build run before the claim; an error after the claim but
    before SMTP releases it.
    """
    current = Message.objects.select_related("thread__channel", "thread__mailbox", "template_version__template").get(
        pk=message.pk
    )
    if current.status not in (MessageStatus.APPROVED, MessageStatus.SCHEDULED) or _held(current, now):
        return DEFERRED
    refusal = _refusal(current)
    mail = None if refusal or current.thread.channel.mode == ChannelMode.DRY_RUN else _build(current, now)
    if isinstance(mail, str):
        return DEFERRED
    claimed = message_service.claim_for_sending(current)
    if claimed is None:
        return DEFERRED
    try:
        outcome = _before_smtp(claimed, current, refusal, now)
    except Exception:
        message_service.release_claim(claimed, current.status)
        raise
    claimed.footer_html = current.footer_html  # filled by the build, stored with the sent status
    return outcome or _send(claimed, mail, now, previous=current.status)


def _held(message: Message, now: datetime) -> bool:
    """The thread's mailbox is paused, disabled or needs a login (read fresh from the database); a missing login is
    announced once a day."""
    mailbox = message.thread.mailbox
    hold = mailbox_service.send_hold(mailbox) if mailbox is not None else None
    if hold == MailboxState.NEEDS_LOGIN:
        mailbox_service.notify_needs_login(mailbox, now)
    return hold is not None


def _build(message: Message, now: datetime) -> mail_builder.UnsubscribeMail | str:
    """The mail, or `deferred` when no login can send it (the mailbox or the channel is told once a day)."""
    try:
        return mail_builder.build(message)
    except mailbox_service.MailboxLoginError:
        mailbox_service.mark_needs_login(message.thread.mailbox, now)
    except mail_builder.SmtpNotConfiguredError:
        title = "SMTP not configured"
        channel = message.thread.channel
        alert_service.notify_once(channel, kind="smtp_missing", severity="high", title=title, day=now.date())
    return DEFERRED


def _before_smtp(claimed: Message, current: Message, refusal: tuple[str, dict] | None, now: datetime) -> str | None:
    """The outcome when the claimed message must not reach SMTP; None to send the mail built before the claim."""
    channel, built_for = claimed.thread.channel, current.thread.channel
    if channel.mode == ChannelMode.LIVE and not channel_service.live_allowed(channel):
        message_service.release_claim(claimed, current.status)
        refuse_live(channel, now)
        return DEFERRED
    if (channel.mode, channel.sandbox_mailbox) != (built_for.mode, built_for.sandbox_mailbox) or _held(claimed, now):
        message_service.release_claim(claimed, current.status)  # the mailbox was paused or disabled meanwhile
        return DEFERRED
    if refusal is not None:
        return _finish(claimed, *refusal)
    if channel.mode == ChannelMode.DRY_RUN:
        return _finish(claimed, MessageStatus.WOULD_SEND, {"sent_at": now})
    return None


def refuse_live(channel: Channel, now: datetime) -> None:
    alert_service.notify_once(channel, kind="live_refused", severity="critical", title=LIVE_REFUSED, day=now.date())


def _refusal(message: Message) -> tuple[str, dict] | None:
    """Suppressed since approval, a preflight problem (`failed/<code>`), or a follow-up whose thread got a reply or
    whose sequence no longer runs."""
    thread = message.thread
    if code := suppression_service.can_mail(thread.channel, thread.recipient_email):
        return MessageStatus.SUPPRESSED, {"failure_detail": code}
    if blocker := preflight_service.problem(message):
        return MessageStatus.FAILED, {"failure_code": blocker[0], "failure_detail": blocker[1]}
    blocker = sequence_service.follow_up_blocker(message)
    return (MessageStatus.SKIPPED, {"failure_detail": blocker}) if blocker else None


def _finish(message: Message, outcome: str, fields: dict) -> str:
    with transaction.atomic():
        message_service.transition(message, outcome, fields=fields)
        sequence_service.on_follow_up_finished(message, outcome)
    return outcome


def _send(message: Message, mail: mail_builder.UnsubscribeMail, now: datetime, *, previous: str) -> str:
    try:
        mail.send()
    except smtplib.SMTPAuthenticationError as error:
        if message.thread.mailbox_id is None:
            return _smtp_error(message, error, now)
        return _login_refused(message, previous, now)
    except (smtplib.SMTPException, OSError) as error:
        return _smtp_error(message, error, now)
    attempts = message.send_attempts + 1
    fields = {
        "sent_at": now,
        "message_id": mail.extra_headers["Message-ID"],
        "send_attempts": attempts,
        "footer_html": message.footer_html,
    }
    _finish(message, MessageStatus.SENT, fields)
    transaction.on_commit(lambda: message_sent.send(sender=Message, message=message))
    _send_copies(message, mail)
    return MessageStatus.SENT


def _send_copies(message: Message, mail: mail_builder.UnsubscribeMail) -> None:
    """The same mail to the mailbox's CC and BCC addresses, after the recipient's delivery succeeded and in its own
    SMTP transaction. A failure is logged and changes nothing: the message stays `sent`."""
    if not mail.copy_recipients():
        return
    mail.copies_only = True
    try:
        mail.send()
    except Exception:
        logger.warning("communicator message %s: copy to CC/BCC addresses failed", message.pk, exc_info=True)


def _login_refused(message: Message, previous: str, now: datetime) -> str:
    """The mailbox's SMTP refused its login: the message goes back to waiting, nothing counts as an attempt."""
    message_service.release_claim(message, previous)
    mailbox_service.mark_needs_login(message.thread.mailbox, now)
    return DEFERRED


def fail_stale_sending(channel: Channel) -> int:
    """`sending` claims older than the stale limit end `failed/send_outcome_unknown` — never sent again."""
    cutoff = timezone.now() - timedelta(minutes=communicator_settings.COMMUNICATOR_SENDING_STALE_MINUTES)
    stale = Message.objects.select_related("thread__channel").filter(
        thread__channel=channel, status=MessageStatus.SENDING, send_attempted_at__lt=cutoff
    )
    failed = 0
    for message in stale:
        logger.warning("communicator message %s: send outcome unknown, marked failed", message.pk)
        try:
            _finish(message, MessageStatus.FAILED, {"failure_code": FailureCode.SEND_OUTCOME_UNKNOWN})
        except message_service.InvalidTransitionError:
            continue
        failed += 1
    return failed


def smtp_code(error: Exception) -> int:
    """The SMTP reply code of the error; 0 for transport errors without one."""
    if isinstance(error, smtplib.SMTPResponseException):
        return error.smtp_code
    if isinstance(error, smtplib.SMTPRecipientsRefused) and error.recipients:
        return next(iter(error.recipients.values()))[0]
    return 0


def _smtp_error(message: Message, error: Exception, now: datetime) -> str:
    if is_send_limit(error):
        return _send_limit(message, now)
    code = smtp_code(error)
    attempts = message.send_attempts + 1
    logger.warning(
        "communicator message %s: SMTP error %s (attempt %s)", message.pk, code or type(error).__name__, attempts
    )
    if code >= 500 or attempts >= communicator_settings.COMMUNICATOR_SMTP_MAX_ATTEMPTS:
        _fail(message, error, attempts, now)
        return MessageStatus.FAILED
    message_service.transition(message, MessageStatus.SCHEDULED, fields={"send_attempts": attempts})
    return DEFERRED


def is_send_limit(error: Exception) -> bool:
    """The SMTP reply names the sender's daily sending limit (enhanced status 5.4.5 or the provider's words)."""
    replies = [getattr(error, "smtp_error", b"")]
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        replies += [reply[1] for reply in error.recipients.values()]
    text = " ".join(r.decode(errors="replace") if isinstance(r, bytes) else str(r) for r in replies).lower()
    return any(marker in text for marker in SEND_LIMIT_MARKERS)


def _send_limit(message: Message, now: datetime) -> str:
    """Not a bounce: the message waits for the next channel day (no attempt counted, nobody suppressed); the mailbox
    is paused, or without one the channel is alerted once a day."""
    retry_at = datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=now.tzinfo)
    message_service.transition(message, MessageStatus.SCHEDULED, fields={"scheduled_at": retry_at})
    reason = "daily sending limit of the provider reached (SMTP 5.4.5)"
    if (mailbox := message.thread.mailbox) is not None:
        health_service.pause_for_send_limit(mailbox, now, reason=reason)
        return DEFERRED
    title = "SMTP daily sending limit reached"
    alert_service.notify_once(
        message.thread.channel, kind="smtp_send_limit", severity="high", title=title, day=now.date()
    )
    return DEFERRED


def _fail(message: Message, error: Exception, attempts: int, now: datetime) -> None:
    code = smtp_code(error)
    fields = {"failure_code": FailureCode.SMTP, "failure_detail": str(code), "send_attempts": attempts}
    _finish(message, MessageStatus.FAILED, fields)
    channel = message.thread.channel
    if isinstance(error, smtplib.SMTPSenderRefused | smtplib.SMTPDataError):
        title = "SMTP refused the sender or the message"
        alert_service.notify_once(channel, kind="smtp_rejected", severity="high", title=title, day=now.date())
        return
    if isinstance(error, smtplib.SMTPRecipientsRefused) and code in HARD_BOUNCE_CODES:
        _suppress_live_recipient(message, code)


def _suppress_live_recipient(message: Message, code: int) -> None:
    """Live only: the recipient is suppressed, its address `invalid / hard_bounce`, and `message_bounced` follows on
    commit."""
    if message.thread.channel.mode != ChannelMode.LIVE:
        return
    _create_smtp_suppression(message, code)
    address_service.mark_hard_bounce(message.thread.recipient_email)
    transaction.on_commit(lambda: message_bounced.send(sender=Message, message=message, hard=True, reason=""))


def _create_smtp_suppression(message: Message, code: int) -> None:
    channel = message.thread.channel
    suppression_service.suppress_email(
        channel, message.thread.recipient_email, source=SuppressionSource.BOUNCE, reason=f"smtp {code}"
    )
