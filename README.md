# Treasury exercise — callable sinking-fund bonds + pension cash desk

A dependency-free (stdlib only) model of two linked desks, persisted in
SQLite so every operation can be re-opened and audited.

* `treasury/db.py` — schema + integer-cents helpers.
* `treasury/bonds.py` — series, serials, transfers, call announcements,
  batch redemption receipts, holder/coupon reports, amendment.
* `treasury/pension.py` — obligations, received-fund evidence, earmarks vs
  daily authorities, payment/voucher/IOU, single account debit.
* `treasury/reissue.py` — re-issuance archive: per-serial release basis from
  *actually received* old-bond principal to re-issuable face, value-dated
  windows, and the new-note archive under its own series.
* `treasury/subscription.py` — subscription book: registered valid bids,
  per-account caps, simulated placement against released face only, note
  serials and subscription cash actually received.
* `treasury/scenario.py` — the concrete numbers from the brief and the
  cross-day request sets.
* `treasury/cli.py` — drive any operation against a database file.
* `tests/test_treasury.py` — behavioural tests (stdlib `unittest`).
* `tests/test_reissue.py` — re-issuance / subscription book tests.
* `baseline_checks/serial.py` — announcement amendment keeps the neighbour.
* `baseline_checks/reissue.py` — previews reserve nothing; real receipts open
  capacity per serial; late receipts grow it; new notes keep their own archive.

## How the brief maps to the model

| Brief requirement | Implementation |
| --- | --- |
| Sinking-fund redeems named serials only | `create_announcement` names explicit serials; `named_bonds` scopes everything to `announcement_bonds` |
| Same series, ordered serials, only a few called | `bonds.serial` unique per series; announcements name a subset |
| Contract: principal, coupon before/after call, registration cutoff | `series.face_cents`, `coupon_rate_bp`/`post_call_rate_bp` split at `coupon_paid_through`, `announcement.registration_cutoff` |
| Counter keeps a confirmed transfer | `transfer_bond`; `holder_at` replays transfers ≤ cutoff |
| Announcement only names a range — don’t cancel all same-face or average cash | `apply_redemption_receipt` allocates serial-by-serial; unlisted serials still keep coupons |
| Coupon stops for truly redeemed serials; batch arrival ≠ whole period paid | `_mark_redeemed` cancels future coupons; partial batches only pay accrued coupon of that serial |
| Output named holder’s receivable, real cash, uncalled face | `holder_report` (per-serial principal/coupon received, `uncalled_face_cents`, `next_coupon`) |
| Next period can recall old announcement + holder | `coupon_inquiry` returns `called_by`, `cutoff`, `holder_at_cutoff` |
| Pension desk has own due dates, beneficiaries, reserved/working funds | `obligations` (due_at, beneficiary, kind), `earmarks` (reserved), receipts |
| Accepts only delivered principal/interest evidence + explicit unreceived part | `add_receipt(amount_cents, unreceived_cents)`; only received−unreceived is spendable |
| Independent agreement: pay for real or sign IOU | `attempt_payment` / `sign_iou` |
| Registered bond gets called, cash in time, authority + enough money | `scenario_happy_path` → paid, on time, one common voucher |
| Change only the named serial of the announcement; same class/amount should reach another client | `amend_announcement` swaps one serial; `scenario_amendment` pays Holder-B’s A-2, leaves Holder-A’s A-1 whole |
| Restore arrival evidence, restrict the same cash to another object → arrival unchanged but payment stops | `set_receipt_restriction` + `scenario_restriction_swap` |
| After reload, one unique account debit per flow | `account_debits.payment_id UNIQUE`; `scenario_reload` checks count = 1 |
| End-of-quarter ordinary 5 values due today noon, targeted 6 values due tomorrow | `ORD-Q4` (500.00 @ today 12:00), `TGT-Q4` (600.00 @ tomorrow 12:00) |
| 08:00 real early-redemption 7 values usable for either class | `REC-EARLY-7` (700.00 @ 08:00, usable any) |
| 14:00 real coupon 4 values, targeted use only | `REC-COUPON-4` (400.00 @ 14:00, targeted) |
| Choose earmark-ahead **or** confirm daily authorities at the due window | `mode="earmark"` vs `mode="authority"`; same full-funding voucher either way |
| Keep the complete common voucher | one `vouchers` row per paid flow with lines per receipt |
| Same cross-day set: which pays on time, which is held/gapped, coupon stopped | `scenario_cross_day` vs `scenario_cross_day_full_targeted` |
| Clerk enters new serial + liability-book row and pays an unseen entry | `scenario_new_entry`; CLI `new-serial` / `new-obligation` / `earmark` / `pay` |
| Re-issue quota opens only when the *named old serial's* principal is really received | `reissue.register_expected_redemption` stays `announced`; `sync_releases` flips a row to `released` only when `redemption_allocations` complete its principal, recording receipt + effective time + window |
| An announced (预告) but uncredited old debt reserves nothing | previews have `released_face_cents = 0`; `free_releases`/`capacity_report` exclude them; placement can only draw released face |
| Same-face neighbour keeps paying; amendment changes names but frees no capacity | bond desk still redeems named serials only; `scenario_reissue_amendment_no_capacity` shows capacity stays zero after a swap with no cash |
| Per-serial basis: which receipt released it, when, what still waits | `capacity_report` lists each old serial's status, receipt, window, effective time, allocated and free face |
| New notes keep their own series, value dates and serials; old receipts never overwrite them | new notes are `RI27` `bonds` rows (`N-001`…); releases reference old bond ids, notes reference new ids; a cross-archive row trips `ReissueError` |
| Book keeps valid bids, single-account caps and the new coupon group | `register_bid` + `subscriber_limits`; `RI27` is its own 4% series; `compliant_remaining_face` = min(remaining request, cap headroom) |
| Placement uses real released face, books proceeds, leaves remaining demand | `subscription.place` draws oldest windows first, writes `note_allocations` + `subscription_cash`; whole-lot bids are skipped rather than split |
| Preview -> real release -> lower compliant quantity changes serials and cash | `scenario_cap_lowered` compares two books: the late note reroutes from Jia's second instalment to Yi's whole lot and cash changes 200.00 -> 201.50 |
| Two same-week notes: morning confirmed, afternoon under review; late receipt back-fill | `scenario_reissue_window`: `RC-MORN` opens `WIN-MORN`, afternoon sync opens nothing, `RC-LATE` opens `WIN-LATE` next day |

## Results (from `python3 -m treasury.scenario`)

* Ordinary 5-value payment (due today noon) is fully reserved from the 08:00
  7-value cash → **paid on time**, one common voucher `V-ORD-Q4#1`.
* Targeted 6-value payment (due tomorrow): the 14:00 4-value coupon is real by
  then but targeted-only; with only 4 reserved, the remainder is a **gap**
  (`TGT-Q4#1` = gap, 0 paid) — unless the unused 2 values are also reserved,
  in which case it becomes a single **paid** voucher spanning two receipts.
* Restriction swap: unrestricted early cash → ordinary **paid**; the same
  receipt re-restricted to another targeted object (arrival `700.00 @ 08:00`
  unchanged) → ordinary **held**.
* Reload: exactly **one** account debit for `ORD-Q4#1` after reopening the file.

### Re-issuance archive + subscription book (route a: windowed issuance)

Only the "open a new issuance window each time cash is verified" route is
implemented (the alternative — parking early face for one end-of-round unified
placement — is deliberately not built). From `scenario_reissue_window`:

* Paper previews of both same-week redemptions release **0.00**; both rows stay
  `announced` and are visible as still waiting on actual money.
* Morning receipt `RC-MORN` really completes OLD-1's principal → one
  `100.00` release, effective `2026-12-07T09:00:00`, window `WIN-MORN`.
  Jia (instalment-friendly) receives note **N-001** value-dated that morning;
  Yi's whole-lot bid at the higher paper price is **skipped**, not split.
* The afternoon review still has no real cash for OLD-2, so the afternoon sync
  opens nothing and a further placement issues no notes.
* The back-filled `RC-LATE` next morning releases the second `100.00`
  (effective `2026-12-08T09:30:00`, window `WIN-LATE`); Jia's second
  instalment **N-002** carries that later value date. Yi can only be filled in
  a round where a whole lot of free face remains at his turn.
* `scenario_cap_lowered` reruns the same cash in two books: with Jia's account
  cap lowered to one note before the late window, N-002 reroutes to Yi, Jia
  stays `partial` (the morning note is not clawed back), and cash really
  received changes from `200.00` to `201.50` (Yi's 101.50 paper price).

## Run

```bash
python3 -m treasury.scenario          # human-readable report
python3 -m unittest discover -s tests # 30 behavioural tests
python3 baseline_checks/serial.py     # amendment keeps the neighbour
python3 baseline_checks/reissue.py    # real-cash-only re-issuance basis
python3 -m treasury.cli init /tmp/t.sqlite
python3 -m treasury.cli bond-report /tmp/t.sqlite Holder-A
python3 -m treasury.cli announcement /tmp/t.sqlite CALL-2026-01
python3 -m treasury.cli inquiry /tmp/t.sqlite SF26
python3 -m treasury.cli pay /tmp/t.sqlite ORD-Q4 2026-12-04T12:00:00 earmark
python3 -m treasury.cli flow /tmp/t.sqlite 'ORD-Q4#1'
python3 -m treasury.cli reissue-seed /tmp/r.sqlite
python3 -m treasury.cli capacity /tmp/r.sqlite RI27
python3 -m treasury.cli reissue-sync /tmp/r.sqlite WIN-MORN RI27 2026-12-07T10:00:00
python3 -m treasury.cli place /tmp/r.sqlite RI27 2026-12-07T11:00:00
python3 -m treasury.cli bids /tmp/r.sqlite
```

## Invariants worth noting

* Money is integer cents everywhere; no float drift on reload.
* Calling a serial does not zero same-face neighbours; only the receipt’s own
  allocation marks a serial redeemed (and only when principal is complete).
* Future coupons are `cancelled` only when a serial is truly redeemed; a
  partial batch leaves them `scheduled`.
* A receipt’s `usable_for`/`restricted_object_id` is the only thing the
  restriction swap touches — amount, time and evidence stay put.
* `account_debits.payment_id` is `UNIQUE`, so the account debit is
  one-per-flow even if the flow function is re-entered.
* A re-issuance release is keyed `UNIQUE` per old serial and only leaves
  `announced` when the bond desk marks that serial redeemed and a completing
  receipt is found; re-syncing is idempotent, so a late receipt grows capacity
  exactly once.
* New notes (`RI27/N-…`) and old bonds (`OLD26/OLD-…`) never share a row:
  `note_allocations.note_bond_id` points at new bonds, `reissue_releases`
  points at old bonds, and `capacity_report` raises if the two archives ever
  cross. Old redemption receipts are therefore never overwritten by new issues.
* Subscription cash rows are inserted one per placed note
  (`subscription_cash.allocation_id UNIQUE`); a skipped or unfilled bid books
  no cash, so "实到账款" only ever reflects notes actually issued.
