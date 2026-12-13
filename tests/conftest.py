"""Shared pytest configuration for papervisor tests."""

import sys
from pathlib import Path

# Import the package from src without installing it.
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
