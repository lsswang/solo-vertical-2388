"""Behavioural tests for the re-issuance archive and subscription book.

These cover the issuer's promise that re-issuable face opens only against
really received old-bond principal (per serial), and that the subscription
book places notes only against that released face, booking real proceeds.
"""

from __future__ import annotations

import os
import tempfile
import unittest

from treasury import bonds, reissue, subscription
from treasury.db import connect
from treasury.scenario import (
    LATE_DAY,
    NEW_FACE,
    OLD_FACE,
    REDAY,
    _ts,
    scenario_cap_lowered,
    scenario_reissue_amendment_no_capacity,
    scenario_reissue_window,
    seed_reissue_books,
)


def _old_coupon(conn) -> int:
    """Total coupon an OLD26 note is owed when it is redeemed."""
    first = bonds.coupon_amount(OLD_FACE, 500, "2026-01-01", "2026-07-01")
    second = bonds.coupon_amount(OLD_FACE, 400, "2026-07-01", _ts(REDAY))
    return first + second


class ReleaseBasisTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        seed_reissue_books(self.conn)

    def test_preview_alone_releases_no_capacity(self):
        rep = reissue.capacity_report(self.conn, "RI27")
        self.assertEqual(rep["released_face_cents"], 0)
        self.assertEqual(rep["free_face_cents"], 0)
        self.assertEqual(rep["waiting_face_cents"], 2 * OLD_FACE)
        self.assertTrue(all(r["status"] == "announced" for r in rep["releases"]))

    def test_real_receipt_opens_window_for_that_serial_only(self):
        conn = connect(":memory:")
        seed = seed_reissue_books(conn)
        per_note = OLD_FACE + seed["old_coupon_cents"]
        bonds.apply_redemption_receipt(
            conn, "CALL-RE-01", "RC-MORN", per_note,
            _ts(REDAY, "09:00:00"), ["OLD-1"],
        )
        sync = reissue.sync_releases(conn, "WIN-MORN", "RI27", _ts(REDAY, "10:00:00"))
        self.assertEqual(sync["released_face_cents"], OLD_FACE)
        self.assertEqual(sync["waiting_face_cents"], OLD_FACE)

        rep = reissue.capacity_report(conn, "RI27")
        one = next(r for r in rep["releases"] if r["old_serial"] == "OLD-1")
        two = next(r for r in rep["releases"] if r["old_serial"] == "OLD-2")
        self.assertEqual(one["status"], "released")
        self.assertEqual(one["receipt"], "RC-MORN")
        self.assertEqual(one["window"], "WIN-MORN")
        self.assertEqual(one["effective_at"], _ts(REDAY, "09:00:00"))
        self.assertEqual(one["free_face_cents"], OLD_FACE)
        # The other same-week serial is still waiting on actual money.
        self.assertEqual(two["status"], "announced")
        self.assertIsNone(two["receipt"])
        self.assertEqual(two["released_face_cents"], 0)

    def test_sync_is_idempotent_and_late_receipt_grows_capacity(self):
        per_note = OLD_FACE + _old_coupon(self.conn)
        bonds.apply_redemption_receipt(
            self.conn, "CALL-RE-01", "RC-MORN", per_note,
            _ts(REDAY, "09:00:00"), ["OLD-1"],
        )
        first = reissue.sync_releases(self.conn, "WIN-MORN", "RI27", _ts(REDAY, "10:00:00"))
        again = reissue.sync_releases(self.conn, "WIN-MORN", "RI27", _ts(REDAY, "10:30:00"))
        self.assertEqual(len(first["released"]), 1)
        self.assertEqual(len(again["released"]), 1)  # no double release

        # Afternoon review while OLD-2 is still preview-only: nothing changes.
        afternoon = reissue.sync_releases(self.conn, "WIN-AFT", "RI27", _ts(REDAY, "15:00:00"))
        self.assertEqual(afternoon["released_face_cents"], OLD_FACE)

        bonds.apply_redemption_receipt(
            self.conn, "CALL-RE-01", "RC-LATE", per_note,
            _ts(LATE_DAY, "09:30:00"), ["OLD-2"],
        )
        late = reissue.sync_releases(self.conn, "WIN-LATE", "RI27", _ts(LATE_DAY, "10:00:00"))
        self.assertEqual(late["released_face_cents"], 2 * OLD_FACE)
        self.assertEqual(late["waiting_face_cents"], 0)
        rep = reissue.capacity_report(self.conn, "RI27")
        two = next(r for r in rep["releases"] if r["old_serial"] == "OLD-2")
        self.assertEqual(two["receipt"], "RC-LATE")
        self.assertEqual(two["window"], "WIN-LATE")
        self.assertEqual(two["effective_at"], _ts(LATE_DAY, "09:30:00"))

    def test_amendment_alone_frees_no_capacity(self):
        res = scenario_reissue_amendment_no_capacity()
        self.assertEqual(res["capacity"]["released_face_cents"], 0)
        self.assertEqual(res["capacity"]["waiting_face_cents"], 2 * OLD_FACE)

    def test_named_old_serial_redeemed_neighbour_keeps_coupons(self):
        per_note = OLD_FACE + _old_coupon(self.conn)
        bonds.apply_redemption_receipt(
            self.conn, "CALL-RE-01", "RC-MORN", per_note,
            _ts(REDAY, "09:00:00"), ["OLD-1"],
        )
        reissue.sync_releases(self.conn, "WIN-MORN", "RI27", _ts(REDAY, "10:00:00"))
        old1 = self.conn.execute("SELECT status FROM bonds WHERE serial='OLD-1'").fetchone()
        old3 = self.conn.execute("SELECT status FROM bonds WHERE serial='OLD-3'").fetchone()
        self.assertEqual(old1["status"], "redeemed")
        # Same-face neighbour never named in the receipt stays outstanding...
        self.assertEqual(old3["status"], "outstanding")
        # ...and keeps a scheduled coupon.
        coupon = self.conn.execute(
            "SELECT c.status FROM coupons c JOIN bonds b ON b.id=c.bond_id "
            "WHERE b.serial='OLD-3' AND c.status='scheduled'"
        ).fetchall()
        self.assertTrue(coupon)


class ArchiveSeparationTests(unittest.TestCase):
    def test_new_notes_have_own_series_serials_value_dates(self):
        res = scenario_reissue_window()
        conn = res["conn"]
        # New notes live under RI27, never overwrite OLD26 rows or receipts.
        new_notes = conn.execute(
            """SELECT b.serial, s.code, b.status FROM bonds b
               JOIN series s ON s.id=b.series_id WHERE s.code='RI27'"""
        ).fetchall()
        serials = {r["serial"] for r in new_notes}
        self.assertEqual(serials, {"N-001", "N-002"})
        self.assertTrue(all(r["status"] == "outstanding" for r in new_notes))

        old_rows = conn.execute(
            "SELECT serial FROM bonds b JOIN series s ON s.id=b.series_id WHERE s.code='OLD26'"
        ).fetchall()
        self.assertEqual({r["serial"] for r in old_rows}, {"OLD-1", "OLD-2", "OLD-3"})

        # Every release basis still points at an OLD serial; no cross-archive row.
        rep = reissue.capacity_report(conn, "RI27")
        self.assertTrue(all(r["old_series"] == "OLD26" for r in rep["releases"]))
        # Old redemption receipts are intact and never became note archives.
        receipts = {
            r["label"] for r in conn.execute("SELECT label FROM redemption_receipts").fetchall()
        }
        self.assertEqual(receipts, {"RC-MORN", "RC-LATE"})

    def test_note_value_dates_follow_their_release_windows(self):
        res = scenario_reissue_window()
        by_serial = {n["serial"]: n for n in res["jia"]["notes"]}
        self.assertEqual(by_serial["N-001"]["value_date"], _ts(REDAY, "09:00:00"))
        self.assertEqual(by_serial["N-002"]["value_date"], _ts(LATE_DAY, "09:30:00"))


class PlacementTests(unittest.TestCase):
    def test_jia_instalment_then_yi_whole_lot_skipped_then_filled_late(self):
        res = scenario_reissue_window()
        # Morning: one released note -> Jia's first instalment; Yi whole lot skipped.
        self.assertEqual([n["serial"] for n in res["morning_place"]["notes"]], ["N-001"])
        self.assertEqual(res["morning_place"]["skipped"][0]["bid"], "BID-YI")
        self.assertEqual(res["jia"]["status"], "filled")
        self.assertEqual(res["yi"]["status"], "active")  # never partially filled
        self.assertEqual(res["yi"]["allocated_face_cents"], 0)

        # Afternoon preview-only window places nothing.
        self.assertEqual(res["afternoon_place"]["notes"], [])

        # Late release completes Jia's request across two value-dated tranches.
        self.assertEqual([n["serial"] for n in res["late_place"]["notes"]], ["N-002"])
        self.assertEqual(res["jia"]["allocated_face_cents"], 2 * NEW_FACE)
        # Yi still could not be served because Jia's earlier bid had priority
        # and consumed both released notes.
        self.assertEqual(res["yi"]["allocated_face_cents"], 0)
        self.assertEqual(res["capacity"]["free_face_cents"], 0)

    def test_cap_lowered_reroutes_late_note_and_changes_cash(self):
        cmp_res = scenario_cap_lowered()
        normal, lowered = cmp_res["normal"], cmp_res["cap_lowered"]
        # Preview-only period: zero free face in either book.
        self.assertEqual(normal["free_while_preview_only"], 0)
        self.assertEqual(lowered["free_while_preview_only"], 0)

        self.assertEqual([n["serial"] for n in normal["jia"]["notes"]], ["N-001", "N-002"])
        self.assertEqual(normal["yi"]["allocated_face_cents"], 0)
        self.assertEqual(normal["cash"]["total_cents"], 200 * 100)

        # With Jia capped at one note, the late note goes to Yi's whole lot.
        self.assertEqual([n["serial"] for n in lowered["jia"]["notes"]], ["N-001"])
        self.assertEqual(lowered["jia"]["status"], "partial")
        self.assertEqual([n["serial"] for n in lowered["yi"]["notes"]], ["N-002"])
        self.assertEqual(lowered["yi"]["status"], "filled")
        # Jia's morning note is not clawed back; proceeds differ by price.
        self.assertEqual(lowered["jia"]["cash_received_cents"], 100 * 100)
        self.assertEqual(lowered["yi"]["cash_received_cents"], 101 * 100 + 50)
        self.assertEqual(lowered["cash"]["total_cents"], 201 * 100 + 50)

    def test_cash_received_only_booked_for_actually_placed_notes(self):
        res = scenario_reissue_window()
        entries = res["cash"]["entries"]
        # Two notes placed -> two cash entries; Yi's unfilled bid books nothing.
        self.assertEqual(len(entries), 2)
        labels = {e["ref_label"] for e in entries}
        self.assertEqual(labels, {"CASH-BID-JIA-N-001", "CASH-BID-JIA-N-002"})
        self.assertTrue(all(e["amount_cents"] == NEW_FACE for e in entries))

    def test_bid_cannot_exceed_account_cap_headroom(self):
        conn = connect(":memory:")
        seed = seed_reissue_books(conn)
        per_note = OLD_FACE + seed["old_coupon_cents"]
        bonds.apply_redemption_receipt(
            conn, "CALL-RE-01", "RC-MORN", per_note, _ts(REDAY, "09:00:00"), ["OLD-1"],
        )
        reissue.sync_releases(conn, "WIN-MORN", "RI27", _ts(REDAY, "10:00:00"))
        subscription.set_account_cap(conn, "Holder-Small", NEW_FACE, _ts(REDAY, "08:30:00"))
        subscription.register_bid(
            conn, "BID-SMALL", "Holder-Small", "RI27", 2 * NEW_FACE, 10000,
            registered_at=_ts(REDAY, "08:45:00"),
        )
        subscription.place(conn, "RI27", _ts(REDAY, "11:00:00"))
        rep = subscription.bid_report(conn, "BID-SMALL")
        self.assertEqual(rep["allocated_face_cents"], NEW_FACE)  # cap binds, not request
        self.assertEqual(rep["status"], "partial")
        self.assertEqual(rep["compliant_remaining_cents"], 0)


class PersistenceTests(unittest.TestCase):
    def test_reissue_books_survive_reload(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "reissue.sqlite")
            res = scenario_reissue_window(path)
            res["conn"].close()

            conn = connect(path)
            rep = reissue.capacity_report(conn, "RI27")
            self.assertEqual(rep["released_face_cents"], 2 * OLD_FACE)
            self.assertEqual(rep["allocated_face_cents"], 2 * NEW_FACE)
            notes = conn.execute("SELECT serial FROM note_allocations ORDER BY id").fetchall()
            self.assertEqual([r["serial"] for r in notes], ["N-001", "N-002"])
            cash = subscription.cash_received(conn)
            self.assertEqual(cash["total_cents"], 200 * 100)
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
