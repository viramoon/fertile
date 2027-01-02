"""Run the same offline Drive migration drill shipped in the deployment tree."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from drive_format_migration_drill import DriveFormatMigrationTests as DriveFormatMigrationTests


if __name__ == "__main__":
    unittest.main()
