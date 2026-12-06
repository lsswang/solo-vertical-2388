"""再发行只认旧券实收回款：预告不拨款，实款才开窗，新券独立成档。

旁挂在原 serial.py 同目录，独立运行；复用情景但不改动旧券工作树。
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from treasury import reissue, subscription
from treasury.scenario import (
    LATE_DAY,
    NEW_FACE,
    REDAY,
    _ts,
    scenario_cap_lowered,
    scenario_reissue_window,
)

win = scenario_reissue_window()

# 1. 纸面预告阶段：两笔旧债都只是预告，可再发行面额为零。
assert win["preview"]["released_face_cents"] == 0
assert win["preview"]["waiting_face_cents"] == 2 * NEW_FACE
assert all(r["status"] == "announced" for r in win["preview"]["releases"])

# 2. 上午实收 OLD-1：逐号依据指向真实回执 RC-MORN；午后复核时 OLD-2 仍等实款。
#    （用午后预告阶段的同步快照，而不是迟补回执到达后的终态。）
assert win["morning_sync"]["released_face_cents"] == NEW_FACE
morning_notice = win["morning_sync"]["released"][0]
assert morning_notice["notice_label"] == "NOTICE-OLD-1"
assert morning_notice["receipt_id"] is not None and morning_notice["effective_at"] == _ts(REDAY, "09:00:00")
assert win["afternoon_sync"]["waiting_face_cents"] == NEW_FACE
assert all(r["status"] == "announced" for r in win["afternoon_sync"]["waiting"])

# 终态档案里两笔释放都能逐号回溯到各自的真实回执与生效时刻。
cap = win["capacity"]
one = next(r for r in cap["releases"] if r["old_serial"] == "OLD-1")
two = next(r for r in cap["releases"] if r["old_serial"] == "OLD-2")
assert one["status"] == "released" and one["receipt"] == "RC-MORN"
assert one["effective_at"] == _ts(REDAY, "09:00:00")
assert two["status"] == "released" and two["receipt"] == "RC-LATE"
assert two["effective_at"] == _ts(LATE_DAY, "09:30:00")

# 3. 午后仍只预告：没有新券、没有实到账款。
assert win["afternoon_place"]["notes"] == []

# 4. 迟补回执 RC-LATE 后可发面额才增加；甲的两张票起息日各不相同。
jia = {n["serial"]: n for n in win["jia"]["notes"]}
assert jia["N-001"]["value_date"] == _ts(REDAY, "09:00:00")
assert jia["N-002"]["value_date"] == _ts(LATE_DAY, "09:30:00")
assert win["jia"]["status"] == "filled" and win["yi"]["allocated_face_cents"] == 0

# 5. 新券档案属于独立系列 RI27，旧回执标签原样保留、未被覆盖。
serials = {r["serial"] for r in win["conn"].execute(
    "SELECT b.serial FROM bonds b JOIN series s ON s.id=b.series_id WHERE s.code='RI27'"
)}
assert serials == {"N-001", "N-002"}
assert {r["label"] for r in win["conn"].execute("SELECT label FROM redemption_receipts")} == {
    "RC-MORN", "RC-LATE",
}

# 6. 调低单户合规量后，迟来的释放改投乙的整组，配售号与实到账款都改变。
cmp_res = scenario_cap_lowered()
assert [n["serial"] for n in cmp_res["normal"]["yi"]["notes"]] == []
assert [n["serial"] for n in cmp_res["cap_lowered"]["yi"]["notes"]] == ["N-002"]
assert cmp_res["normal"]["cash"]["total_cents"] == 20000
assert cmp_res["cap_lowered"]["cash"]["total_cents"] == 20150

print("Re-issuance opens only on real principal; previews reserve nothing,")
print("late receipts grow the capacity, and new notes keep their own archive.")
