#!/usr/bin/env python3
"""scripts/drill_restore.py - Alias for scripts/restore_drill.py (§56, §177, Req 20.1)."""

from __future__ import annotations

import sys
from pathlib import Path

# Forward execution to restore_drill.main()
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from scripts.restore_drill import main
except ImportError:
    from restore_drill import main  # type: ignore[import-not-found,no-redef]

if __name__ == "__main__":
    sys.exit(main())
