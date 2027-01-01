"""Runs the server from this checkout, for the browser checks of the Alarms page (see seed.py)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from streamscope.app import main  # noqa: E402

main()
