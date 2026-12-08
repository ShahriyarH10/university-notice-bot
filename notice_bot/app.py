from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Protocol

from notice_bot.categories import categorize
from notice_bot.config import LOCAL_TZ, Settings
from notice_bot.http import FetchError
from notice_bot.models import Attachment, Notice
from notice_bot.parser import DATE_UNAVAILABLE, parse_notice_detail, parse_notice_list
from notice_bot.state import SEEN_AT_FORMAT, SeenEntry, SeenStore
from notice_bot.telegram import OutgoingMessage, TelegramError, format_message

log = logging.getLogger(__name__)

Fetch = Callable[[str], str]
Download = Callable[[str], bytes]


class Messenger(Protocol):
    """Where notices are delivered (TelegramClient in production)."""

    def send_message(
        self, message: OutgoingMessage, files: Sequence[tuple[Attachment, bytes]] = ()
    ) -> int: ...

    def pin_message(self, message_id: int) -> None: ...

    def unpin_message(self, message_id: int) -> None: ...


EXIT_OK = 0
EXIT_FAILED = 1


def run(
    settings: Settings,
    *,
    fetch: Fetch,
    download: Download,
    messenger: Messenger | None,
    dry_run: bool = False,
    resync: bool = False,
) -> int:
    """Check the notice board once and deliver anything new.

    With `resync`, record everything on the board as delivered without sending
    it, keeping the existing state (and pins). That is the way out of the
    flood guard below.

    Returns a process exit code: non-zero if the board could not be read or any
    delivery failed, so the scheduled workflow surfaces the problem.
    """
    log.info("Checking for new AIUB notices…")

    try:
        notices = parse_notice_list(fetch(settings.notice_url))
    except FetchError as exc:
        log.error("%s", exc)
        return EXIT_FAILED
    if not notices:
        log.error(
            "No notices found on %s — the page structure may have changed.", settings.notice_url
        )
        return EXIT_FAILED
    log.info("Found %d notices on the page.", len(notices))

    store = SeenStore(settings.state_file, settings.max_state_entries)
    if not store.exists:
        # First run: record the current board instead of flooding the chat
        # with every notice that is already there.
        log.info("No state file yet; recording %d existing notices without sending.", len(notices))
        _record(store, notices, dry_run=dry_run)
        return EXIT_OK
    store.load()

    new_notices = [n for n in notices if n.url not in store]
    updated_urls = {n.url for n in notices if _is_updated(n, store.get(n.url))}
    if resync:
        log.info("Resync: recording %d notice(s) without sending.", len(new_notices))
        _record(store, new_notices, dry_run=dry_run)
        for notice in notices:
            if notice.url in updated_urls:
                store.update(notice.url, title=notice.title, date=notice.date, seen_at=_now())
        if updated_urls and not dry_run:
            store.save()
        return EXIT_OK
    # Notices are checked every 45 minutes, so the board always overlaps what was
    # already sent. If none of it does, the site most likely changed its URLs,
    # and sending would repeat the whole board in the chat.
    if len(store) and len(new_notices) == len(notices):
        log.error(
            "None of the %d notices on the board were seen before; the site's links may "
            "have changed. Nothing was sent. Check the board, then run with --resync to "
            "record them without sending.",
            len(notices),
        )
        return EXIT_FAILED
    queue = [n for n in notices if n.url not in store or n.url in updated_urls]
    if not queue:
        log.info("No new notices. Standing by.")

    failures = 0
    # Oldest first, so they arrive in chronological order.
    for notice in reversed(queue):
        is_update = notice.url in updated_urls
        log.info("%s notice: %s", "Updated" if is_update else "New", notice.title)
        notice, message, attachments, detail_ok = _prepare(
            notice, fetch, settings, updated=is_update
        )
        pin = not is_update and categorize(notice.title).label in settings.pin_categories
        if dry_run:
            print("--- dry run: would send ---")
            print(f"{message.text}\n[{message.button_label}] {message.button_url}")
            for attachment in attachments:
                print(f"+ {attachment.kind}: {attachment.filename}  ({attachment.url})")
            print("(would pin)\n" if pin else "")
            continue
        assert messenger is not None
        if not detail_ok and (
            is_update or store.attempts(notice.url) + 1 < settings.max_send_attempts
        ):
            # The notice page didn't load, so the message would lack its text
            # and files, and it can't be corrected once sent. Wait for a later
            # run; a notice that never loads is sent bare on its last attempt.
            if not is_update:
                store.record_failure(notice.url, title=notice.title, date=notice.date)
                store.save()
            log.warning("Postponing %r until its page can be read.", notice.title)
            continue
        try:
            message_id = _send(notice, message, _download(attachments, download), messenger)
        except TelegramError as exc:
            log.error("Could not send %r: %s", notice.title, exc)
            if is_update:
                continue  # already delivered once; the next run tries again
            failures += 1
            attempts = store.record_failure(notice.url, title=notice.title, date=notice.date)
            if attempts >= settings.max_send_attempts:
                log.error(
                    "Giving up on %r after %d failed attempts; it will not be retried.",
                    notice.title,
                    attempts,
                )
                store.add(notice.url, title=notice.title, date=notice.date, seen_at=_now())
            store.save()  # otherwise the next run retries it, counting this attempt
            continue
        if is_update:
            store.update(notice.url, title=notice.title, date=notice.date, seen_at=_now())
        else:
            store.add(notice.url, title=notice.title, date=notice.date, seen_at=_now())
        store.save()  # persist per notice so a crash can't cause duplicates

        # Pinning is best-effort: the notice itself is already delivered and
        # recorded, and retrying it would mean sending the notice again.
        if pin:
            try:
                messenger.pin_message(message_id)
            except TelegramError as exc:
                log.warning("Could not pin %r: %s", notice.title, exc)
            else:
                store.set_pinned(notice.url, message_id)
                store.save()

    if queue and dry_run:
        log.info("Dry run: %d notice(s) would be sent.", len(queue))
    elif queue:
        log.info("Done. %d handled, %d failed.", len(queue) - failures, failures)

    _unpin_old(store, messenger, settings, dry_run=dry_run)
    return EXIT_FAILED if failures else EXIT_OK


def _record(store: SeenStore, notices: Sequence[Notice], *, dry_run: bool) -> None:
    """Mark `notices` as delivered without sending them."""
    seen_at = _now()
    for notice in notices:
        store.add(notice.url, title=notice.title, date=notice.date, seen_at=seen_at)
    if not dry_run:
        store.save()


def _unpin_old(
    store: SeenStore, messenger: Messenger | None, settings: Settings, *, dry_run: bool
) -> None:
    """Unpin the bot's pins beyond the newest `max_pins`, and any older than
    `pin_days`. Pins made by people in the chat are never touched."""
    pinned = store.pinned()
    now = datetime.strptime(_now(), SEEN_AT_FORMAT).replace(tzinfo=LOCAL_TZ)
    cutoff = now - timedelta(days=settings.pin_days)
    overflow = max(len(pinned) - settings.max_pins, 0)
    expired = pinned[:overflow] + [
        e for e in pinned[overflow:] if e.seen_time is not None and e.seen_time < cutoff
    ]

    for entry in expired:
        assert entry.pinned is not None
        if dry_run:
            print(f"--- dry run: would unpin {entry.title or entry.url}")
            continue
        assert messenger is not None
        try:
            messenger.unpin_message(entry.pinned)
        except TelegramError as exc:
            # Someone deleted the message: there is nothing left to unpin.
            # Anything else may be temporary, so try again next run.
            if "not found" not in str(exc):
                log.warning("Could not unpin %r: %s", entry.title, exc)
                continue
        log.info("Unpinned %r", entry.title)
        store.set_pinned(entry.url, None)
        store.save()


def _is_truncation_of(short: str, full: str) -> bool:
    """True if `short` is the site's "..."-truncated form of `full`.

    Only letters and digits are compared: the listing also drops punctuation
    (e.g. "LL B" for "LL.B."), so an exact prefix match would miss them.
    """
    if not short.endswith("..."):
        return False
    stem, target = _alnum(short[:-3]), _alnum(full)
    return bool(stem) and target.startswith(stem)


def _is_updated(listed: Notice, seen: SeenEntry | None) -> bool:
    """True if a notice we already delivered now shows a different date or
    title on the board. Entries from older versions lack these fields and are
    never treated as updated."""
    if seen is None:
        return False
    if seen.date and listed.date != DATE_UNAVAILABLE and listed.date != seen.date:
        return True
    if seen.title and listed.title != seen.title:
        return not (
            _is_truncation_of(listed.title, seen.title)
            or _is_truncation_of(seen.title, listed.title)
        )
    return False


def _alnum(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _now() -> str:
    """Current local (UTC+6) date and time, e.g. 2026-10-12 16:14:33."""
    return datetime.now(LOCAL_TZ).strftime(SEEN_AT_FORMAT)


def _prepare(
    notice: Notice, fetch: Fetch, settings: Settings, *, updated: bool = False
) -> tuple[Notice, OutgoingMessage, tuple[Attachment, ...], bool]:
    """Fetch the notice page; return the notice (with its full title, if the
    listing truncated it), the message to send, the files to send with it, and
    whether the page could be read."""
    detail_ok = True
    body = ""
    attachments: tuple[Attachment, ...] = ()
    try:
        detail = parse_notice_detail(fetch(notice.url))
    except FetchError as exc:
        detail_ok = False
        log.warning("Could not read the page of %r: %s", notice.title, exc)
    else:
        body = detail.body
        attachments = detail.attachments[: settings.max_attachments]
        # A notice that is only a file often has "Please Click Here for More
        # Details" as its whole text; the file itself is attached.
        if attachments and len(body) < 80 and "click here" in body.casefold():
            body = ""
        if len(detail.attachments) > len(attachments):
            log.info(
                "Sending %d of %d attachments of %r",
                len(attachments),
                len(detail.attachments),
                notice.title,
            )
        # The listing truncates long titles with "..."; prefer the full one.
        if detail.title and _is_truncation_of(notice.title, detail.title):
            notice = replace(notice, title=detail.title)
    message = format_message(
        notice,
        body,
        max_body_length=settings.max_body_length,
        caption=bool(attachments),
        updated=updated,
    )
    return notice, message, attachments, detail_ok


def _download(
    attachments: tuple[Attachment, ...], download: Download
) -> list[tuple[Attachment, bytes]]:
    """Download what can be downloaded; a missing file shouldn't hold back the notice."""
    files = []
    for attachment in attachments:
        try:
            files.append((attachment, download(attachment.url)))
        except FetchError as exc:
            log.warning("Could not download attachment %s: %s", attachment.filename, exc)
    return files


def _send(
    notice: Notice,
    message: OutgoingMessage,
    files: list[tuple[Attachment, bytes]],
    messenger: Messenger,
) -> int:
    """Send the notice with its files attached, or on its own if Telegram
    rejects the files."""
    if files:
        try:
            return messenger.send_message(message, files)
        except TelegramError as exc:
            log.warning("Sending %r without its files: %s", notice.title, exc)
    return messenger.send_message(message)
