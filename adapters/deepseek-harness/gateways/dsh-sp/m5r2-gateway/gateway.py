"""M5-R2 retains the audited M5-R1 Flash provider route and bookkeeping."""
import importlib.util
from pathlib import Path
import sys


previous = Path(__file__).resolve().parents[1] / "m5r1-critic"
sys.path.append(str(previous))
spec = importlib.util.spec_from_file_location("m5r2_frozen_critic", previous / "gateway.py")
critic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(critic)
Ledger, Route, compact, parse_json = critic.Ledger, critic.Route, critic.compact, critic.parse_json

if __name__ == "__main__":
    critic.main()
