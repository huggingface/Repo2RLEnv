# Adapted from LegoX/ProgramGen, Apache-2.0; see recipe provenance.md.
"""The closed-book strip must remove provisioning leftovers everywhere.

Audit 2026-09-11 (GLM aggregate60): `pip install -e .` and in-place Cython
builds left __pycache__/*.pyc, *.cpython-*.so and src/*.egg-info under
/workspace/repo; agents recovered the stripped implementation from them.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from repo2rlenv.pipelines.recipes.programgen.engine.models import ProjectProfile
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.contracts import (
    closed_book_artifact_check_sh,
    closed_book_artifact_sweep_sh,
    closed_book_document_sweep_sh,
    has_closed_book_artifact_sweep,
    upgrade_pre_cleanup_text,
)
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.env import _pre_cleanup_sh
from repo2rlenv.pipelines.recipes.programgen.engine.modes.forward.output import (
    _copy_closed_workspace,
)


def test_closed_workspace_preserves_license_documents_but_not_api_docs(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("LICENSE.md", "COPYING.rst", "README.md", "api.rst", "solution.py"):
        (repo / name).write_text(name)
    output = tmp_path / "workspace"
    _copy_closed_workspace(repo, output)
    assert {p.name for p in output.iterdir()} == {"LICENSE.md", "COPYING.rst"}


@unittest.skipUnless(shutil.which("bash") and os.name == "posix", "bash required")
def test_image_document_sweep_keeps_exact_license_bytes(tmp_path):
    for name in ("LICENSE.md", "COPYING.rst", "README.md", "api.rst"):
        (tmp_path / name).write_text(name)
    subprocess.run(["bash", "-c", closed_book_document_sweep_sh()], cwd=tmp_path, check=True)
    assert {p.name for p in tmp_path.iterdir()} == {"LICENSE.md", "COPYING.rst"}
    assert (tmp_path / "LICENSE.md").read_text() == "LICENSE.md"


def _profile() -> ProjectProfile:
    return ProjectProfile(language="python", build_system="python", difficulty="medium")


def _old_style_script() -> str:
    """A pre_cleanup.sh as generated before the sweep existed."""
    script = _pre_cleanup_sh(_profile())
    script = script.replace(closed_book_artifact_sweep_sh(), "")
    script = script.replace(closed_book_artifact_check_sh(), "")
    assert not has_closed_book_artifact_sweep(script)
    return script


def _populate(root: Path) -> None:
    (root / "pyproject.toml").write_text("[project]\nname='sample'\n")
    (root / "src/sample/__pycache__").mkdir(parents=True)
    (root / "src/sample/__pycache__/core.cpython-310.pyc").write_bytes(b"\x00pyc")
    (root / "src/sample/core.cpython-310-x86_64-linux-gnu.so").write_bytes(b"\x7fELF")
    (root / "src/sample.egg-info").mkdir()
    (root / "src/sample.egg-info/SOURCES.txt").write_text("src/sample/core.py\n")
    (root / "sample/sub/__pycache__").mkdir(parents=True)
    (root / "sample/sub/__pycache__/util.cpython-310.pyc").write_bytes(b"\x00pyc")
    (root / "build/lib.linux-x86_64-cpython-310/sample").mkdir(parents=True)
    (root / "build/lib.linux-x86_64-cpython-310/sample/core.py").write_text("x = 1\n")
    (root / ".venv").mkdir()
    (root / ".venv/pyvenv.cfg").write_text("home = /usr\n")
    (root / ".venv/lib/python3.10/site-packages/sample-1.0.dist-info").mkdir(parents=True)
    (root / "vendor/libfoo/__pycache__").mkdir(parents=True)
    (root / "vendor/libfoo/__pycache__/keep.cpython-310.pyc").write_bytes(b"\x00keep")
    (root / "vendor/libfoo/native.cpython-310-x86_64-linux-gnu.so").write_bytes(b"\x7fkeep")
    (root / "src/sample/data/libtimsdata.so").parent.mkdir(parents=True)
    (root / "src/sample/data/libtimsdata.so").write_bytes(b"\x7fvendored binary")
    (root / "sample-1.0-py3-none-any.whl").write_bytes(b"PK\x03\x04")
    (root / "numpy-2.5.2-cp312-cp312-manylinux_2_28_x86_64.whl").write_bytes(b"PK\x03\x04")


class ClosedBookArtifactSweep(unittest.TestCase):
    def test_generated_script_sweeps_recursively_and_fails_closed(self):
        script = _pre_cleanup_sh(_profile(), target_distribution="sample")
        self.assertTrue(has_closed_book_artifact_sweep(script))
        sweep = script.index(closed_book_artifact_sweep_sh())
        check = script.index(closed_book_artifact_check_sh())
        source_strip = script.index("# 1. strip target-repo source")
        git_init = script.index("# 3. git history sanitization")
        self.assertLess(source_strip, sweep)
        self.assertLess(sweep, check)
        self.assertLess(check, git_init)
        for pattern in (
            "-name '__pycache__'",
            "-name '*.egg-info'",
            "-name '*.dist-info'",
            "-name '*.pyc'",
            "-name '*.cpython-*.so'",
            "-name '*.abi3.so'",
            "-name '*.whl'",
            "pyvenv.cfg",
        ):
            self.assertIn(pattern, script)
        self.assertIn("-path './vendor'", script)
        self.assertIn("exit 1", script)

    def test_upgrade_inserts_the_same_blocks_once(self):
        old = _old_style_script()
        upgraded = upgrade_pre_cleanup_text(old)
        self.assertIsNotNone(upgraded)
        self.assertEqual(upgraded, _pre_cleanup_sh(_profile()))
        self.assertIsNone(upgrade_pre_cleanup_text(upgraded))
        self.assertIsNone(upgrade_pre_cleanup_text("#!/bin/bash\ntrue\n"))

    @unittest.skipUnless(shutil.which("bash") and os.name == "posix", "bash required")
    def test_sweep_and_check_remove_leftovers_but_keep_vendor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _populate(root)
            script = (
                '#!/bin/bash\nset -euo pipefail\nROOT="$1"\ncd "$ROOT"\n'
                + closed_book_artifact_sweep_sh()
                + closed_book_artifact_check_sh()
            )
            result = subprocess.run(
                ["bash", "-c", script, "sweep", str(root)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            gone = [
                "src/sample/__pycache__",
                "src/sample/core.cpython-310-x86_64-linux-gnu.so",
                "src/sample.egg-info",
                "sample/sub/__pycache__",
                "build/lib.linux-x86_64-cpython-310",
                ".venv",
                "sample-1.0-py3-none-any.whl",
                "numpy-2.5.2-cp312-cp312-manylinux_2_28_x86_64.whl",
            ]
            for relative in gone:
                self.assertFalse((root / relative).exists(), relative)
            kept = [
                "pyproject.toml",
                "vendor/libfoo/__pycache__/keep.cpython-310.pyc",
                "vendor/libfoo/native.cpython-310-x86_64-linux-gnu.so",
                "src/sample/data/libtimsdata.so",
            ]
            for relative in kept:
                self.assertTrue((root / relative).exists(), relative)

    @unittest.skipUnless(shutil.which("bash") and os.name == "posix", "bash required")
    def test_check_fails_the_build_when_a_leftover_survives(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "pkg/__pycache__").mkdir(parents=True)
            (root / "pkg/__pycache__/x.cpython-310.pyc").write_bytes(b"\x00")
            script = (
                '#!/bin/bash\nset -euo pipefail\nROOT="$1"\ncd "$ROOT"\n'
                + closed_book_artifact_check_sh()
            )
            result = subprocess.run(
                ["bash", "-c", script, "check", str(root)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("closed-book leftovers remain", result.stderr)
            self.assertIn("pkg/__pycache__", result.stderr)


if __name__ == "__main__":
    unittest.main()
