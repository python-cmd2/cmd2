"""cmd2 can be imported under another name, as it is by an application which vendors it."""

import shutil
import subprocess
import sys
from pathlib import Path

import cmd2

# Imports every module of the copy, then fails if any of them imported the installed cmd2 by its own name.
IMPORT_EVERY_MODULE = """
import importlib
import pkgutil
import sys

import vendor.cmd2

for module in pkgutil.walk_packages(vendor.cmd2.__path__, "vendor.cmd2."):
    importlib.import_module(module.name)

outside = sorted(name for name in sys.modules if name == "cmd2" or name.startswith("cmd2."))
if outside:
    raise SystemExit("imported from outside the vendored copy: " + ", ".join(outside))
"""


def test_a_vendored_copy_imports_only_itself(tmp_path: Path) -> None:
    """A module which imports another by the name ``cmd2`` breaks an application whose copy is ``vendor.cmd2``.

    With no cmd2 installed the import fails. With one installed, as where the tests run, a second copy starts to
    load beside the vendored one, and fails because the first has already extended argparse.
    """
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "__init__.py").touch()
    shutil.copytree(Path(cmd2.__file__).parent, vendor / "cmd2", ignore=shutil.ignore_patterns("__pycache__"))

    result = subprocess.run(
        [sys.executable, "-c", IMPORT_EVERY_MODULE], cwd=tmp_path, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
