"""Subscription book (申购簿): bids, per-account caps, simulated placement.

Rules modelled here:

* The book only keeps *registered valid bids*, each with a paper price and,
  optionally, a whole-lot requirement (整组). A separate per-account cap
  (单户金额限制) bounds how much face any one holder may take.
* Placement uses **only face actually released** by the issuance archive
  (``reissue``). An announced but uncredited old debt frees no face and cannot
  fill a bid, no matter how much paper capacity was advertised.
* Every placed note gets a queryable serial under the new series, carries its
  release window's value date, and books subscription proceeds (认购款) that
  were really received (实到账款). Remaining demand stays on the bid.
* A whole-lot bid is skipped rather than split; an instalment-friendly bid
  (分期出号) takes whatever released face is currently available and waits for
  the rest.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from . import reissue
from .db import get_or_create_holder, norm_dt, now_iso


class SubscriptionError(ValueError):
    """Raised when a subscription invariant would be violated."""


def _round_half_up(numerator: int, denominator: int) -> int:
    return (numerator * 2 + denominator) // (2 * denominator)


# ---------------------------------------------------------------------------
# Account caps and bids
# ---------------------------------------------------------------------------

def set_account_cap(
    conn: sqlite3.Connection,
    holder_name: str,
    cap_face_cents: int,
    updated_at: Optional[str] = None,
) -> int:
    """Set (or lower) the single-holder face cap."""
    if cap_face_cents < 0:
        raise SubscriptionError("account cap cannot be negative")
    holder_id = get_or_create_holder(conn, holder_name)
    updated = norm_dt(updated_at or now_iso())
    conn.execute(
        """INSERT INTO subscriber_limits(holder_id, cap_cents, updated_at)
           VALUES (?,?,?)
           ON CONFLICT(holder_id) DO UPDATE SET cap_cents=excluded.cap_cents,
               updated_at=excluded.updated_at""",
        (holder_id, int(cap_face_cents), updated),
    )
    conn.commit()
    return holder_id


def _cap_cents(conn: sqlite3.Connection, holder_id: int) -> int:
    row = conn.execute(
        "SELECT cap_cents FROM subscriber_limits WHERE holder_id = ?", (holder_id,)
    ).fetchone()
    if row is None:
        raise SubscriptionError("holder has no registered account cap")
    return int(row["cap_cents"])


def register_bid(
    conn: sqlite3.Connection,
    label: str,
    holder_name: str,
    new_series_code: str,
    requested_face_cents: int,
    price_cents: int,
    whole_lot: bool = False,
    lot_face_cents: Optional[int] = None,
    registered_at: Optional[str] = None,
    note: Optional[str] = None,
) -> int:
    """Register a valid bid. The holder must already have an account cap."""
    if requested_face_cents <= 0 or price_cents <= 0:
        raise SubscriptionError("requested face and price must be positive")
    if whole_lot and not lot_face_cents:
        raise SubscriptionError("a whole-lot bid must name its lot face amount")
    if whole_lot and requested_face_cents % int(lot_face_cents) != 0:
        raise SubscriptionError("whole-lot request must be a multiple of the lot face")
    series = reissue._series_row(conn, new_series_code)
    holder_id = get_or_create_holder(conn, holder_name)
    # A cap must exist before a valid bid can be registered.
    _cap_cents(conn, holder_id)
    try:
        cur = conn.execute(
            """INSERT INTO subscription_bids(label, holder_id, series_id,
                   requested_face_cents, price_cents, whole_lot, lot_face_cents,
                   registered_at, status, note)
               VALUES (?,?,?,?,?,?,?,?,'active',?)""",
            (label, holder_id, int(series["id"]), int(requested_face_cents),
             int(price_cents), 1 if whole_lot else 0, int(lot_face_cents or 0),
             norm_dt(registered_at or now_iso()), note),
        )
    except sqlite3.IntegrityError as exc:
        raise SubscriptionError(f"bid {label} already registered") from exc
    conn.commit()
    return int(cur.lastrowid)


def _bid_row(conn: sqlite3.Connection, label: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM subscription_bids WHERE label = ?", (label,)).fetchone()
    if row is None:
        raise SubscriptionError(f"unknown bid: {label}")
    return row


def _holder_allocated_face(conn: sqlite3.Connection, holder_id: int) -> int:
    return int(
        conn.execute(
            """SELECT COALESCE(SUM(na.face_cents),0) AS a
               FROM note_allocations na JOIN subscription_bids b ON b.id = na.bid_id
               WHERE b.holder_id = ?""",
            (holder_id,),
        ).fetchone()["a"]
    )


def compliant_remaining_face(conn: sqlite3.Connection, bid_label: str) -> dict:
    """How much more face this bid may take: min(remaining request, headroom).

    The headroom is the per-account cap minus face already issued to the
    holder. Lowering the cap therefore shrinks the compliant quantity even for
    a bid that was registered earlier; already-issued notes are not clawed back.
    """
    bid = _bid_row(conn, bid_label)
    bid_allocated = _bid_allocated_face(conn, int(bid["id"]))
    already = _holder_allocated_face(conn, int(bid["holder_id"]))
    cap = _cap_cents(conn, int(bid["holder_id"]))
    headroom = max(0, cap - already)
    remaining_request = int(bid["requested_face_cents"]) - bid_allocated
    return {
        "bid": bid_label,
        "requested_face_cents": int(bid["requested_face_cents"]),
        "allocated_face_cents": bid_allocated,
        "cap_cents": cap,
        "holder_headroom_cents": headroom,
        "remaining_request_cents": remaining_request,
        "compliant_remaining_cents": min(max(0, remaining_request), headroom),
    }


def _bid_allocated_face(conn: sqlite3.Connection, bid_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COALESCE(SUM(face_cents),0) AS a FROM note_allocations WHERE bid_id = ?",
            (bid_id,),
        ).fetchone()["a"]
    )


# ---------------------------------------------------------------------------
# Simulated placement against actually released face
# ---------------------------------------------------------------------------

def _proceeds(face_cents: int, price_cents: int) -> int:
    # price is per 100-face note, in cents; e.g. face 10000 at price 10150 -> 10150.
    return _round_half_up(face_cents * price_cents, 10000)


def place(
    conn: sqlite3.Connection,
    new_series_code: str,
    as_of: str,
    serial_prefix: str = "N-",
) -> dict:
    """Run one placement window over the registered, still-open bids.

    Only released face with free room is used. Bids are served in registration
    order; a whole-lot bid that cannot complete a full lot *now* is skipped and
    reported. Each note is archived under the new series and its window's value
    date, and the subscription cash it brings is booked immediately.
    """
    as_of_n = norm_dt(as_of)
    series = reissue._series_row(conn, new_series_code)
    series_face = int(series["face_cents"])
    free = reissue.free_releases(conn, new_series_code)
    notes, skipped = [], []

    open_bids = conn.execute(
        "SELECT * FROM subscription_bids WHERE status IN ('active','partial') ORDER BY registered_at, id"
    ).fetchall()
    for bid in open_bids:
        remaining = compliant_remaining_face(conn, bid["label"])["compliant_remaining_cents"]
        if remaining <= 0:
            skipped.append({"bid": bid["label"], "reason": "no compliant remaining face (cap/request)"})
            continue

        if int(bid["whole_lot"]):
            lot = int(bid["lot_face_cents"])
            lots_possible = min(
                remaining // lot,
                sum(r["free_face_cents"] for r in free) // lot,
            )
            if lots_possible <= 0:
                skipped.append({"bid": bid["label"], "reason": "whole lot cannot be completed from released face"})
                continue
            take = lots_possible * lot
        else:
            take = min(remaining, sum(r["free_face_cents"] for r in free))
            take = (take // series_face) * series_face  # whole notes only
            if take <= 0:
                skipped.append({"bid": bid["label"], "reason": "less than one note of released face"})
                continue

        # Draw notes from the oldest free windows first; each note keeps the
        # value date of the release that actually backs it.
        need = take
        for rel in free:
            if need <= 0:
                break
            window_id = _release_window_id(conn, rel["notice"])
            window = conn.execute(
                "SELECT * FROM reissue_windows WHERE id = ?", (window_id,)
            ).fetchone()
            while need > 0 and rel["free_face_cents"] > 0:
                note = reissue.issue_note(
                    conn, new_series_code, _holder_name(conn, int(bid["holder_id"])),
                    value_date=window["value_date"], serial_prefix=serial_prefix,
                    created_at=as_of_n,
                )
                proceeds = _proceeds(series_face, int(bid["price_cents"]))
                cur = conn.execute(
                    """INSERT INTO note_allocations(bid_id, release_id, window_id,
                           note_bond_id, serial, face_cents, price_cents, proceeds_cents,
                           value_date, allocated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (int(bid["id"]), _release_id(conn, rel["notice"]), int(window["id"]),
                     note["bond_id"], note["serial"], series_face, int(bid["price_cents"]),
                     proceeds, window["value_date"], as_of_n),
                )
                allocation_id = int(cur.lastrowid)
                conn.execute(
                    """INSERT INTO subscription_cash(bid_id, allocation_id, amount_cents,
                           received_at, ref_label)
                       VALUES (?,?,?,?,?)""",
                    (int(bid["id"]), allocation_id, proceeds, as_of_n,
                     f"CASH-{bid['label']}-{note['serial']}"),
                )
                notes.append(
                    {
                        "bid": bid["label"],
                        "serial": note["serial"],
                        "face_cents": series_face,
                        "price_cents": int(bid["price_cents"]),
                        "proceeds_cents": proceeds,
                        "value_date": window["value_date"],
                        "release_notice": rel["notice"],
                    }
                )
                rel["free_face_cents"] -= series_face
                need -= series_face

        allocated = _bid_allocated_face(conn, int(bid["id"]))
        new_status = "filled" if allocated >= int(bid["requested_face_cents"]) else "partial"
        conn.execute("UPDATE subscription_bids SET status = ? WHERE id = ?", (new_status, int(bid["id"])))

    conn.commit()
    cash = cash_received(conn)
    return {
        "as_of": as_of_n,
        "notes": notes,
        "skipped": skipped,
        "cash_received_cents": cash["total_cents"],
        "remaining_released_face_cents": reissue.capacity_report(conn, new_series_code)["free_face_cents"],
    }


def _release_id(conn: sqlite3.Connection, notice_label: str) -> int:
    return int(
        conn.execute("SELECT id FROM reissue_releases WHERE notice_label = ?", (notice_label,))
        .fetchone()["id"]
    )


def _release_window_id(conn: sqlite3.Connection, notice_label: str) -> int:
    row = conn.execute(
        "SELECT window_id FROM reissue_releases WHERE notice_label = ?", (notice_label,)
    ).fetchone()
    if row["window_id"] is None:
        raise SubscriptionError(f"notice {notice_label} has no released window")
    return int(row["window_id"])


def _holder_name(conn: sqlite3.Connection, holder_id: int) -> str:
    return conn.execute("SELECT name FROM holders WHERE id = ?", (holder_id,)).fetchone()["name"]


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def cash_received(conn: sqlite3.Connection) -> dict:
    """Total subscription proceeds actually credited (实到账款)."""
    rows = conn.execute(
        """SELECT sc.*, b.label AS bid_label FROM subscription_cash sc
           JOIN subscription_bids b ON b.id = sc.bid_id
           ORDER BY sc.received_at, sc.id"""
    ).fetchall()
    return {
        "total_cents": sum(int(r["amount_cents"]) for r in rows),
        "entries": [dict(r) for r in rows],
    }


def bid_report(conn: sqlite3.Connection, label: str) -> dict:
    bid = _bid_row(conn, label)
    comp = compliant_remaining_face(conn, label)
    notes = conn.execute(
        "SELECT * FROM note_allocations WHERE bid_id = ? ORDER BY allocated_at, id",
        (int(bid["id"]),),
    ).fetchall()
    cash = int(
        conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) AS a FROM subscription_cash WHERE bid_id = ?",
            (int(bid["id"]),),
        ).fetchone()["a"]
    )
    return {
        "bid": label,
        "holder": _holder_name(conn, int(bid["holder_id"])),
        "status": bid["status"],
        "requested_face_cents": int(bid["requested_face_cents"]),
        "price_cents": int(bid["price_cents"]),
        "whole_lot": bool(int(bid["whole_lot"])),
        "allocated_face_cents": int(comp["allocated_face_cents"]),
        "remaining_request_cents": int(comp["remaining_request_cents"]),
        "cap_cents": int(comp["cap_cents"]),
        "compliant_remaining_cents": int(comp["compliant_remaining_cents"]),
        "cash_received_cents": cash,
        "notes": [
            {
                "serial": n["serial"],
                "face_cents": int(n["face_cents"]),
                "value_date": n["value_date"],
                "proceeds_cents": int(n["proceeds_cents"]),
            }
            for n in notes
        ],
    }


def open_bids(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for bid in conn.execute(
        "SELECT label FROM subscription_bids WHERE status IN ('active','partial') ORDER BY registered_at, id"
    ).fetchall():
        out.append(bid_report(conn, bid["label"]))
    return out
