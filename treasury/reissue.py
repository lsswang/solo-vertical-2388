"""Re-issuance archive (发行档案): from real old-bond cash to re-issuable face.

The issuer's promise modelled here is that a re-issuance quota opens **only**
when the principal of the specifically named old bond has actually been
received. An announced (预告) but uncredited redemption therefore reserves
nothing: it sits in :class:`reissue_releases` as ``announced`` with zero
released face, and cannot back a single new note.

Invariants enforced here:

* The release basis is kept **per old serial** (``reissue_releases``): each row
  says which old bond it is, which real redemption receipt completed its
  principal, how much face became re-issuable and when it took effect. Rows
  still waiting on actual money stay ``announced`` and are auditable.
* A release is driven by the bond desk's own ``redemption_allocations`` — a
  serial is only complete when its principal allocation reaches face value.
  Amending an announcement changes which serial is named but, by itself,
  unlocks no capacity (no cash has moved).
* Each confirmed release opens (or joins) an issuance window with a value date,
  and every new note issued through that window carries the window's value
  date. Re-syncing after a late receipt is idempotent.
* New notes are issued under their **own** series, serials and value dates.
  Old-debt receipts never touch a new-note row: releases reference old bond
  ids, note archives reference new bond ids, and the two never share a row.
"""

from __future__ import annotations

import sqlite3
from typing import Optional, Sequence

from . import bonds
from .db import norm_dt, now_iso, parse_dt


class ReissueError(ValueError):
    """Raised when a re-issuance book-keeping invariant would be violated."""


# ---------------------------------------------------------------------------
# New series & note archive
# ---------------------------------------------------------------------------

def create_reissue_series(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    face_cents: int,
    coupon_rate_bp: int,
    value_date: str,
    maturity_date: str,
    periods: Sequence[Sequence[str]],
    created_at: Optional[str] = None,
) -> int:
    """Create the NEW series whose notes are sold through the subscription book.

    It is a normal series with its own code, coupon group and calendar; nothing
    about the old series is reused for the new-note archive.
    """
    return bonds.create_series(
        conn,
        code=code,
        name=name,
        face_cents=face_cents,
        coupon_rate_bp=coupon_rate_bp,
        # New notes are not callable in this exercise: post-call == coupon.
        post_call_rate_bp=coupon_rate_bp,
        coupon_paid_through=maturity_date,
        maturity_date=maturity_date,
        periods=periods,
        created_at=created_at or value_date,
    )


def _series_row(conn: sqlite3.Connection, series_code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM series WHERE code = ?", (series_code,)).fetchone()
    if row is None:
        raise ReissueError(f"unknown series: {series_code}")
    return row


def _next_serial(conn: sqlite3.Connection, series_id: int, prefix: str) -> str:
    """Allocate the next unique note number inside the new series."""
    rows = conn.execute(
        "SELECT serial FROM bonds WHERE series_id = ? ORDER BY id", (series_id,)
    ).fetchall()
    used = {r["serial"] for r in rows}
    n = 1
    while f"{prefix}{n:03d}" in used:
        n += 1
    return f"{prefix}{n:03d}"


def issue_note(
    conn: sqlite3.Connection,
    series_code: str,
    holder_name: str,
    value_date: str,
    serial_prefix: str = "N-",
    created_at: Optional[str] = None,
) -> dict:
    """Archive one new note under the new series with its own serial/value date.

    The note is a distinct ``bonds`` row; it is never an update to an old bond
    or an old redemption receipt.
    """
    series = _series_row(conn, series_code)
    serial = _next_serial(conn, int(series["id"]), serial_prefix)
    bond_id = bonds.issue_bond(
        conn, series_code, serial, holder_name, created_at=created_at or value_date
    )
    return {"bond_id": bond_id, "serial": serial, "value_date": norm_dt(value_date)}


# ---------------------------------------------------------------------------
# Release basis: notices first, real cash turns them into capacity
# ---------------------------------------------------------------------------

def register_expected_redemption(
    conn: sqlite3.Connection,
    notice_label: str,
    old_series_code: str,
    old_serial: str,
    announced_at: str,
    note: Optional[str] = None,
) -> int:
    """Register an *announced* old-bond redemption (预告), with no cash yet.

    The release stays ``announced`` and contributes zero re-issuable face until
    a real receipt completes the serial's principal.
    """
    bond = bonds._bond_row(conn, old_series_code, old_serial)
    face = conn.execute(
        "SELECT face_cents FROM series WHERE id = ?", (int(bond["series_id"]),)
    ).fetchone()["face_cents"]
    try:
        cur = conn.execute(
            """INSERT INTO reissue_releases(old_bond_id, notice_label, receipt_id,
                   window_id, face_cents, released_face_cents, status, announced_at, note)
               VALUES (?,?, NULL, NULL, ?, 0, 'announced', ?, ?)""",
            (int(bond["id"]), notice_label, int(face), norm_dt(announced_at), note),
        )
    except sqlite3.IntegrityError as exc:
        raise ReissueError(f"notice {notice_label} / serial {old_serial} already registered") from exc
    conn.commit()
    return int(cur.lastrowid)


def _completing_receipt(conn: sqlite3.Connection, bond_id: int, face_cents: int):
    """Find the receipt on whose allocation the serial's principal completed.

    Allocations are replayed in arrival order; the first receipt that brings
    cumulative principal to face value is the completing one. Returns
    ``(receipt_row, effective_at)`` or ``(None, None)`` while still short.
    """
    rows = conn.execute(
        """SELECT ra.receipt_id, rr.received_at, ra.principal_cents
           FROM redemption_allocations ra
           JOIN redemption_receipts rr ON rr.id = ra.receipt_id
           WHERE ra.bond_id = ?
           ORDER BY rr.received_at, rr.id""",
        (bond_id,),
    ).fetchall()
    cumulative = 0
    for row in rows:
        cumulative += int(row["principal_cents"])
        if cumulative >= face_cents:
            receipt = conn.execute(
                "SELECT * FROM redemption_receipts WHERE id = ?", (int(row["receipt_id"]),)
            ).fetchone()
            return receipt, norm_dt(row["received_at"])
    return None, None


def sync_releases(
    conn: sqlite3.Connection,
    window_label: str,
    new_series_code: str,
    as_of: str,
    note: Optional[str] = None,
) -> dict:
    """Recompute every registered release against the actual redemption books.

    A serial whose principal is now fully received becomes ``released``: its
    real receipt and effective time are recorded on its own row and it joins
    (or opens) the value-dated issuance window. Serials still waiting on money
    remain ``announced``. Re-running is idempotent and is how a *late* receipt
    grows the re-issuable face.
    """
    series = _series_row(conn, new_series_code)
    as_of_n = norm_dt(as_of)
    released_now, still_waiting = [], []

    for rel in conn.execute("SELECT * FROM reissue_releases ORDER BY id").fetchall():
        if rel["status"] == "released":
            released_now.append(dict(rel))
            continue
        bond = conn.execute("SELECT * FROM bonds WHERE id = ?", (int(rel["old_bond_id"]),)).fetchone()
        if bond["status"] != "redeemed":
            still_waiting.append(dict(rel))
            continue
        receipt, effective_at = _completing_receipt(
            conn, int(rel["old_bond_id"]), int(rel["face_cents"])
        )
        if receipt is None or parse_dt(effective_at) > parse_dt(as_of_n):
            # Principal short, or the completing cash arrives after this sync.
            still_waiting.append(dict(rel))
            continue

        window = conn.execute(
            "SELECT * FROM reissue_windows WHERE label = ?", (window_label,)
        ).fetchone()
        if window is None:
            cur = conn.execute(
                """INSERT INTO reissue_windows(label, series_id, opened_at, value_date, note)
                   VALUES (?,?,?,?,?)""",
                (window_label, int(series["id"]), as_of_n, effective_at, note),
            )
            window_id = int(cur.lastrowid)
        else:
            window_id = int(window["id"])
        conn.execute(
            """UPDATE reissue_releases
               SET status='released', receipt_id=?, window_id=?,
                   released_face_cents=face_cents, effective_at=?
               WHERE id=?""",
            (int(receipt["id"]), window_id, effective_at, int(rel["id"])),
        )
        row = conn.execute("SELECT * FROM reissue_releases WHERE id = ?", (int(rel["id"]),)).fetchone()
        released_now.append(dict(row))

    conn.commit()
    return {
        "released": released_now,
        "waiting": still_waiting,
        "released_face_cents": sum(int(r["released_face_cents"]) for r in released_now),
        "waiting_face_cents": sum(int(r["face_cents"]) for r in still_waiting),
    }


def capacity_report(conn: sqlite3.Connection, new_series_code: str) -> dict:
    """Per-serial basis from actual old-bond cash to re-issuable face.

    Lists every release with the receipt that frees it, its effective time and
    window, and how much of its released face is still unsubscribed (free).
    """
    series = _series_row(conn, new_series_code)
    releases = []
    for rel in conn.execute(
        "SELECT * FROM reissue_releases ORDER BY announced_at, id"
    ).fetchall():
        old = conn.execute(
            """SELECT b.serial, s.code AS series_code FROM bonds b
               JOIN series s ON s.id = b.series_id WHERE b.id = ?""",
            (int(rel["old_bond_id"]),),
        ).fetchone()
        if old["series_code"] == new_series_code:
            # Defensive: a release must always point at an OLD serial.
            raise ReissueError("release basis points at a new-series note; archive crossed")
        allocated_face = int(
            conn.execute(
                "SELECT COALESCE(SUM(face_cents),0) AS a FROM note_allocations WHERE release_id = ?",
                (int(rel["id"]),),
            ).fetchone()["a"]
        )
        receipt_label, window_label = None, None
        if rel["receipt_id"] is not None:
            receipt_label = conn.execute(
                "SELECT label FROM redemption_receipts WHERE id = ?", (int(rel["receipt_id"]),)
            ).fetchone()["label"]
        if rel["window_id"] is not None:
            window_label = conn.execute(
                "SELECT label, value_date FROM reissue_windows WHERE id = ?",
                (int(rel["window_id"]),),
            ).fetchone()["label"]
        releases.append(
            {
                "notice": rel["notice_label"],
                "old_series": old["series_code"],
                "old_serial": old["serial"],
                "status": rel["status"],
                "face_cents": int(rel["face_cents"]),
                "released_face_cents": int(rel["released_face_cents"]),
                "allocated_face_cents": allocated_face,
                "free_face_cents": int(rel["released_face_cents"]) - allocated_face,
                "receipt": receipt_label,
                "window": window_label,
                "announced_at": rel["announced_at"],
                "effective_at": rel["effective_at"],
            }
        )
    released_face = sum(r["released_face_cents"] for r in releases)
    allocated_face = sum(r["allocated_face_cents"] for r in releases)
    return {
        "series": new_series_code,
        "released_face_cents": released_face,
        "waiting_face_cents": sum(r["face_cents"] for r in releases if r["status"] == "announced"),
        "allocated_face_cents": allocated_face,
        "free_face_cents": released_face - allocated_face,
        "releases": releases,
    }


def free_releases(conn: sqlite3.Connection, new_series_code: str):
    """Released rows that still have unsubscribed face, oldest window first."""
    report = capacity_report(conn, new_series_code)
    free = [r for r in report["releases"] if r["free_face_cents"] > 0]
    free.sort(key=lambda r: (r["effective_at"] or now_iso(), r["notice"]))
    return free
