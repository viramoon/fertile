"""Run the same offline Drive migration drill shipped in the deployment tree."""

from importlib.util import find_spec
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from drive_format_migration_drill import DriveFormatMigrationTests as DriveFormatMigrationTests


if __name__ == "__main__":
    # The build box puts a bare managed Python on PATH. Run the complete
    # drill under the host controller interpreter if it owns the dependency.
    if find_spec("cryptography") is None:
        controller = Path("/usr/bin/python3")
        if not controller.is_file() or (
            sys.prefix == sys.base_prefix
            and not sys.flags.no_site
            and controller.samefile(sys.executable)
        ):
            raise SystemExit("Drive migration drill requires python3-cryptography")
        print("Drive migration drill: using /usr/bin/python3 -I -B", file=sys.stderr)
        os.execv(controller, [str(controller), "-I", "-B", __file__, *sys.argv[1:]])
    unittest.main()
