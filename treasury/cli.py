"""Small CLI to drive the treasury exercise against a SQLite file.

Usage examples::

    python3 -m treasury.cli init demo.sqlite
    python3 -m treasury.cli bond-report demo.sqlite Holder-A
    python3 -m treasury.cli announcement demo.sqlite CALL-2026-01
    python3 -m treasury.cli inquiry demo.sqlite SF26
    python3 -m treasury.cli pay demo.sqlite ORD-Q4 2026-12-04T12:00:00 earmark
    python3 -m treasury.cli new-serial demo.sqlite SF26 A-9 Holder-C
    python3 -m treasury.cli new-obligation demo.sqlite ORD-NEW ordinary 20000 \
        2026-12-04T15:00:00 AGR-ORD-002 Pensioner-N
    python3 -m treasury.cli flow demo.sqlite ORD-Q4#1
    python3 -m treasury.cli reissue-seed demo.sqlite
    python3 -m treasury.cli capacity demo.sqlite RI27
    python3 -m treasury.cli bids demo.sqlite
    python3 -m treasury.cli place demo.sqlite RI27 2026-12-07T11:00:00

``init`` seeds the bond series, the call announcement, the two real
redemption batches and the pension receipts exactly as in the brief.
"""

from __future__ import annotations

import argparse
import sys

from . import bonds, pension, reissue, subscription
from .db import connect, money
from .scenario import redeem_named_two_batches, seed_bonds, seed_pensions


def _open(path: str):
    return connect(path)


def cmd_init(args):
    conn = _open(args.path)
    seed_bonds(conn)
    redeem_named_two_batches(conn)
    seed_pensions(conn)
    print("seeded bond book and pension receipts")
    print("  announcement CALL-2026-01 names A-1, A-3 (real receipts RC-1/RC-2)")
    print("  pension receipts REC-EARLY-7 (700.00 @08:00) and REC-COUPON-4 (400.00 @14:00)")


def cmd_bond_report(args):
    conn = _open(args.path)
    rep = bonds.holder_report(conn, args.holder)
    print(f"{rep['holder']}:")
    for b in rep["bonds"]:
        print(
            f"  {b['series']}/{b['serial']} status={b['status']} "
            f"face={money(b['face_cents'])} "
            f"principal_received={money(b['principal_received_cents'])} "
            f"coupon_received={money(b['coupon_received_cents'])} "
            f"uncalled_face={money(b['uncalled_face_cents'])} "
            f"future_coupons_cancelled={b['future_coupons_cancelled']}"
        )


def cmd_announcement(args):
    conn = _open(args.path)
    rep = bonds.announcement_report(conn, args.label)
    print(f"{rep['label']} series={rep['series']} "
          f"redemption={rep['redemption_date']} cutoff={rep['registration_cutoff']}")
    for b in rep["bonds"]:
        print(
            f"  #{b['sequence']} {b['serial']} holder_at_cutoff={b['holder_at_cutoff']} "
            f"status={b['status']} principal_received={money(b['principal_received_cents'])} "
            f"coupon_received={money(b['coupon_received_cents'])} "
            f"cancelled_future_coupons={b['future_coupons_cancelled']}"
        )


def cmd_inquiry(args):
    conn = _open(args.path)
    inq = bonds.coupon_inquiry(conn, args.series)
    for p in inq["periods"]:
        per = p["period"]
        print(f"period {per['start_date'][:10]} -> {per['end_date'][:10]} pay {per['pay_date'][:10]}")
        for b in p["bonds"]:
            print(
                f"  {b['serial']}: bond={b['status']} coupon={b['coupon_status']} "
                f"paid={money(b['coupon_paid_cents'])}/{money(b['coupon_amount_cents'])} "
                f"called_by={b['called_by']} cutoff={b['call_cutoff']} "
                f"holder_at_cutoff={b['holder_at_cutoff']}"
            )


def cmd_pay(args):
    conn = _open(args.path)
    try:
        res = pension.attempt_payment(conn, args.obligation, args.as_of, mode=args.mode)
    except pension.PaymentError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"flow {res['flow_ref']}: status={res['status']} "
          f"paid={money(res['amount_paid_cents'])}/{money(res['amount_due_cents'])} "
          f"shortfall={money(res['shortfall_cents'])} on_time={res['on_time']}")
    if res.get("voucher_no"):
        print(f"  common voucher {res['voucher_no']} from {res['sources']}")


def cmd_flow(args):
    conn = _open(args.path)
    s = pension.payment_summary(conn, args.flow_ref)
    if s is None:
        print("no such flow", file=sys.stderr)
        return 2
    print(f"{s['flow_ref']}: {s['status']} due={money(s['amount_due_cents'])} "
          f"paid={money(s['amount_paid_cents'])} voucher={s.get('voucher_no')} "
          f"on_time={bool(s['on_time'])}")
    d = s.get("debit")
    if d:
        print(f"  debit: {money(d['amount_cents'])} from {d['account']} @ {d['posted_at']}")


def cmd_new_serial(args):
    conn = _open(args.path)
    bid = bonds.issue_bond(conn, args.series, args.serial, args.holder)
    print(f"issued {args.series}/{args.serial} to {args.holder} (bond id {bid})")


def cmd_new_obligation(args):
    conn = _open(args.path)
    oid = pension.create_obligation(
        conn, args.label, args.name, args.kind, args.beneficiary,
        args.amount_cents, args.due_at, args.agreement_ref,
    )
    print(f"obligation {args.label} entered (id {oid})")


def cmd_earmark(args):
    conn = _open(args.path)
    try:
        em = pension.earmark_funds(conn, args.receipt, args.obligation, args.amount_cents)
    except pension.PaymentError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"earmark {em}: {money(args.amount_cents)} of {args.receipt} -> {args.obligation}")


def cmd_reissue_seed(args):
    from .scenario import seed_reissue_books
    conn = _open(args.path)
    seed_reissue_books(conn)
    print("seeded OLD26 call (OLD-1/OLD-2), RI27 re-issue series and two preview notices")
    print("  notices reserve nothing: run receipts + reissue-sync to open real capacity")


def cmd_reissue_sync(args):
    conn = _open(args.path)
    res = reissue.sync_releases(conn, args.window, args.series, args.as_of)
    print(f"window {args.window}: released={money(res['released_face_cents'])} "
          f"waiting={money(res['waiting_face_cents'])}")
    for r in res["released"]:
        print(f"  {r['notice_label']}: effective={r['effective_at']}")


def cmd_capacity(args):
    conn = _open(args.path)
    rep = reissue.capacity_report(conn, args.series)
    print(f"{rep['series']}: released={money(rep['released_face_cents'])} "
          f"allocated={money(rep['allocated_face_cents'])} "
          f"free={money(rep['free_face_cents'])} waiting={money(rep['waiting_face_cents'])}")
    for r in rep["releases"]:
        print(
            f"  {r['old_series']}/{r['old_serial']} ({r['notice']}): {r['status']} "
            f"released={money(r['released_face_cents'])} free={money(r['free_face_cents'])} "
            f"receipt={r['receipt']} effective={r['effective_at']} window={r['window']}"
        )


def cmd_bids(args):
    conn = _open(args.path)
    for b in subscription.open_bids(conn):
        print(
            f"{b['bid']} {b['holder']}: status={b['status']} "
            f"requested={money(b['requested_face_cents'])} "
            f"allocated={money(b['allocated_face_cents'])} cap={money(b['cap_cents'])} "
            f"whole_lot={b['whole_lot']} cash={money(b['cash_received_cents'])}"
        )
        for n in b["notes"]:
            print(f"    {n['serial']} value={n['value_date'][:10]} proceeds={money(n['proceeds_cents'])}")


def cmd_place(args):
    conn = _open(args.path)
    res = subscription.place(conn, args.series, args.as_of)
    print(f"placement @ {res['as_of']}: {len(res['notes'])} note(s), "
          f"cash={money(res['cash_received_cents'])}, "
          f"free released face left={money(res['remaining_released_face_cents'])}")
    for n in res["notes"]:
        print(f"  {n['serial']} -> {n['bid']} value={n['value_date']} "
              f"face={money(n['face_cents'])} proceeds={money(n['proceeds_cents'])}")
    for s in res["skipped"]:
        print(f"  skipped {s['bid']}: {s['reason']}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="treasury.cli", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="seed a fresh database")
    s.add_argument("path")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("bond-report")
    s.add_argument("path")
    s.add_argument("holder")
    s.set_defaults(func=cmd_bond_report)

    s = sub.add_parser("announcement")
    s.add_argument("path")
    s.add_argument("label")
    s.set_defaults(func=cmd_announcement)

    s = sub.add_parser("inquiry")
    s.add_argument("path")
    s.add_argument("series")
    s.set_defaults(func=cmd_inquiry)

    s = sub.add_parser("pay")
    s.add_argument("path")
    s.add_argument("obligation")
    s.add_argument("as_of")
    s.add_argument("mode", choices=["earmark", "authority"])
    s.set_defaults(func=cmd_pay)

    s = sub.add_parser("flow")
    s.add_argument("path")
    s.add_argument("flow_ref")
    s.set_defaults(func=cmd_flow)

    s = sub.add_parser("new-serial")
    s.add_argument("path")
    s.add_argument("series")
    s.add_argument("serial")
    s.add_argument("holder")
    s.set_defaults(func=cmd_new_serial)

    s = sub.add_parser("new-obligation")
    s.add_argument("path")
    s.add_argument("label")
    s.add_argument("kind", choices=["ordinary", "targeted"])
    s.add_argument("amount_cents", type=int)
    s.add_argument("due_at")
    s.add_argument("agreement_ref")
    s.add_argument("beneficiary")
    s.add_argument("--name", default="Ad-hoc benefit")
    s.set_defaults(func=cmd_new_obligation)

    s = sub.add_parser("earmark")
    s.add_argument("path")
    s.add_argument("receipt")
    s.add_argument("obligation")
    s.add_argument("amount_cents", type=int)
    s.set_defaults(func=cmd_earmark)

    s = sub.add_parser("reissue-seed", help="seed OLD26 call, RI27 series, preview notices")
    s.add_argument("path")
    s.set_defaults(func=cmd_reissue_seed)

    s = sub.add_parser("reissue-sync", help="turn really received principal into capacity")
    s.add_argument("path")
    s.add_argument("window")
    s.add_argument("series")
    s.add_argument("as_of")
    s.set_defaults(func=cmd_reissue_sync)

    s = sub.add_parser("capacity")
    s.add_argument("path")
    s.add_argument("series")
    s.set_defaults(func=cmd_capacity)

    s = sub.add_parser("bids")
    s.add_argument("path")
    s.set_defaults(func=cmd_bids)

    s = sub.add_parser("place")
    s.add_argument("path")
    s.add_argument("series")
    s.add_argument("as_of")
    s.set_defaults(func=cmd_place)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    raise SystemExit(main())
