"""Sender and time filtering shared by every scan entry point."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from email.utils import getaddresses

ADDRESS = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")


@dataclass(frozen=True)
class ApprovedSender:
    email: str
    added_at: datetime
    backfill_before: datetime | None = None

    def bounds(self, since: int | None, boundary: int, historical: bool,
               checkpoint_override: bool = False) -> tuple[float, float]:
        if historical:
            if self.backfill_before is None:
                raise ValueError("Historical scans require a saved request time")
            end = self.backfill_before.timestamp()
            return end - 3 * 86400, end
        if checkpoint_override and since is not None:
            return since, boundary
        return max(since or 0, self.added_at.timestamp()), boundary


def build_whitelist_query(senders: list[ApprovedSender], since: int | None,
                          boundary: int, historical: bool = False, base_query: str = "",
                          checkpoint_override: bool = False) -> str:
    if not senders:
        raise ValueError("Add a sender to start scanning.")
    clauses = []
    for sender in senders:
        if not ADDRESS.fullmatch(sender.email) or len(sender.email) > 254:
            raise ValueError("Invalid approved sender address")
        start, end = sender.bounds(since, boundary, historical, checkpoint_override)
        # Overlap one second; exact metadata timestamps enforce the bounds.
        clauses.append(f'(from:"{sender.email}" after:{int(start) - 1} before:{int(end) + 1})')
    # Explicitly approved mail should not disappear into Promotions. Preserve
    # any other configured filters, grouped so OR cannot bypass the whitelist.
    base = re.sub(r"(?<!\S)-category:promotions(?=\s|$)", "", base_query, flags=re.I).strip()
    prefix = f"({base}) " if base else ""
    return prefix + '-in:spam -in:trash {' + ' '.join(clauses) + '}'


def sender_allowed(header: str, received_epoch: float, senders: list[ApprovedSender],
                   since: int | None, boundary: int, historical: bool = False,
                   checkpoint_override: bool = False) -> bool:
    try:
        addresses = getaddresses([header])
    except ValueError:
        return False
    # A display name or multiple From addresses must not impersonate a sender.
    if len(addresses) != 1:
        return False
    address = addresses[0][1].lower()
    for sender in senders:
        if sender.email == address:
            start, end = sender.bounds(since, boundary, historical, checkpoint_override)
            return start <= received_epoch < end
    return False
