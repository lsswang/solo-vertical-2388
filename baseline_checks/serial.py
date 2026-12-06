"""公告改点同系列邻券只改变实际点名券。"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from treasury import bonds
from treasury.scenario import VAL, scenario_amendment

result = scenario_amendment()
a1 = next(row for row in result["holder_a"]["bonds"] if row["serial"] == "A-1")
a2 = next(row for row in result["holder_b"]["bonds"] if row["serial"] == "A-2")
assert a1["uncalled_face_cents"] == VAL and a1["principal_received_cents"] == 0
assert a2["status"] == "redeemed" and a2["principal_received_cents"] == VAL
print("Amending the call changes the registered serial only and retains its neighbour.")
