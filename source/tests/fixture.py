"""Synthetic test inventory for the fixed mask regression cases."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import settings

settings.SITE.update(settings.validate_site({"node": "unit-test", "devices": 16}))
