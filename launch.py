"""Run the bundled runtime without pip or global Python path changes."""
import sys
from pathlib import Path

if sys.version_info < (3, 11):
    raise SystemExit("Frontier Orchestrator requires Python 3.11+")

# In isolated Python mode, the explicit plugin root is the only added path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from frontier.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
