"""Cold-start check of a board's thermal model: the board sends from cold with its correction on, the other measures.

  python scripts/cold_start.py BOARD [PORT_A] [PORT_B]      (BOARD A or B; default COM4 COM5; about 7 minutes)

Before it: let both boards rest an hour with nothing running on them, or unplug them for half an hour and plug them back in
just before. Only the sending board starts cold in a run (the other one warms while it receives), so test A and B on different
rests. The run is scripts/thermal_series.py with the plan BOARD180/30,BOARD120/0 and the correction on; it is saved as
captures/thermal/cold_<BOARD>_<date-time>.json, then scored with scripts/thermal_fit.py --eval (the "on the air" column: how
far the carrier moved, the receiver's own drift taken out). Refit with every recording afterwards:

  python scripts/thermal_fit.py captures/thermal/series1.json captures/thermal/verify_v*.json captures/thermal/cold_*.json --save
"""
import json
import subprocess
import sys
import time

COLD_C = 37.0                                                    # above this the "cold" start is not one (they sit at 35-36 C
                                                                 # plugged in and idle, 42-43 C receiving)

board = sys.argv[1].upper() if len(sys.argv) > 1 else ""
if board not in ("A", "B"):
    sys.exit(__doc__)
ports = sys.argv[2:4] or ["COM4", "COM5"]
out = f"captures/thermal/cold_{board}_{time.strftime('%Y%m%d-%H%M')}.json"
plan = f"{board}180/30,{board}120/0"

print(f"cold start of board {board}: {plan} with the correction on -> {out}")
run = subprocess.run([sys.executable, "-u", "scripts/thermal_series.py", out, *ports, plan, "on"])
if run.returncode:
    sys.exit(f"thermal_series.py failed ({run.returncode})")

rec = json.load(open(out))
first = rec["overs"][0]["start_c"]
print(f"\nboard {board} started at {first:.1f} C" + (f": NOT a cold start (above {COLD_C:g} C); rest the boards longer" if first > COLD_C else ""))
subprocess.run([sys.executable, "scripts/thermal_fit.py", "--eval", out])
