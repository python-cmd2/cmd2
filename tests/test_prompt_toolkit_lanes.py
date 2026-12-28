"""Tests for scripts/prompt_toolkit_lanes.py, which names the prompt-toolkit versions CI pins."""

import importlib.metadata
import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from cmd2.toolbar.selection import QUALIFIED_PROMPT_TOOLKIT_VERSIONS

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "prompt_toolkit_lanes.py"


def load_script() -> ModuleType:
    """Import the script, which is not part of a package."""
    spec = importlib.util.spec_from_file_location("prompt_toolkit_lanes", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lanes = load_script()


def write_selection(tmp_path: Path, assignment: str) -> Path:
    source = tmp_path / "selection.py"
    source.write_text(f'"""A module."""\n\nOTHER = 1\n{assignment}\n', encoding="utf-8")
    return source


class TestReadingTheSet:
    def test_it_reads_the_set_selection_judges_by(self) -> None:
        """CI pins what the script names, so it has to name what reserved rendering accepts."""
        assert lanes.read_qualified_versions() == QUALIFIED_PROMPT_TOOLKIT_VERSIONS

    def test_it_reads_more_than_one_version(self, tmp_path: Path) -> None:
        source = write_selection(tmp_path, 'QUALIFIED_PROMPT_TOOLKIT_VERSIONS = frozenset({"3.0.53", "3.0.54"})')
        assert lanes.read_qualified_versions(source) == frozenset({"3.0.53", "3.0.54"})

    @pytest.mark.parametrize(
        "assignment",
        [
            'QUALIFIED_PROMPT_TOOLKIT_VERSIONS = {"3.0.53"}',
            "QUALIFIED_PROMPT_TOOLKIT_VERSIONS = frozenset({3})",
            "QUALIFIED_PROMPT_TOOLKIT_VERSIONS = frozenset()",
            "QUALIFIED_PROMPT_TOOLKIT_VERSIONS = frozenset(VERSIONS)",
        ],
    )
    def test_anything_but_a_frozenset_of_strings_is_refused(self, tmp_path: Path, assignment: str) -> None:
        """A shape the script cannot read must stop CI, not pin nothing."""
        with pytest.raises(ValueError, match="not a frozenset"):
            lanes.read_qualified_versions(write_selection(tmp_path, assignment))

    def test_a_module_without_the_set_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="does not assign"):
            lanes.read_qualified_versions(write_selection(tmp_path, "VERSIONS = 1"))


class TestQualifyingACandidate:
    def test_the_candidate_joins_the_set_in_the_source(self, tmp_path: Path) -> None:
        source = write_selection(tmp_path, '#: The set\nQUALIFIED_PROMPT_TOOLKIT_VERSIONS = frozenset({"3.0.53"})  # exact')
        assert lanes.qualify_candidate("3.0.54", source) == frozenset({"3.0.53", "3.0.54"})
        text = source.read_text(encoding="utf-8")
        assert 'QUALIFIED_PROMPT_TOOLKIT_VERSIONS = frozenset({"3.0.53", "3.0.54"})  # exact\n' in text
        assert text.startswith('"""A module."""\n\nOTHER = 1\n#: The set\n')

    def test_a_set_written_over_several_lines(self, tmp_path: Path) -> None:
        source = write_selection(
            tmp_path, 'QUALIFIED_PROMPT_TOOLKIT_VERSIONS = frozenset(\n    {\n        "3.0.53",\n    }\n)'
        )
        assert lanes.qualify_candidate("3.0.54", source) == frozenset({"3.0.53", "3.0.54"})
        assert source.read_text(encoding="utf-8").endswith('frozenset({"3.0.53", "3.0.54"})\n')

    def test_a_qualified_version_is_not_a_candidate(self, tmp_path: Path) -> None:
        source = write_selection(tmp_path, 'QUALIFIED_PROMPT_TOOLKIT_VERSIONS = frozenset({"3.0.53"})')
        with pytest.raises(ValueError, match="qualified already"):
            lanes.qualify_candidate("3.0.53", source)

    def test_a_candidate_is_a_final_release(self, tmp_path: Path) -> None:
        source = write_selection(tmp_path, 'QUALIFIED_PROMPT_TOOLKIT_VERSIONS = frozenset({"3.0.53"})')
        with pytest.raises(ValueError, match="final release"):
            lanes.qualify_candidate("3.1.0rc1", source)
        assert "3.1.0rc1" not in source.read_text(encoding="utf-8")

    def test_the_command_reports_a_refusal(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        def refuse(candidate: str) -> frozenset[str]:
            raise ValueError("qualified already")

        monkeypatch.setattr(lanes, "qualify_candidate", refuse)
        assert lanes.main(["qualify-candidate", "3.0.53"]) == 1
        assert "qualified already" in capsys.readouterr().err

    def test_the_command_names_the_set(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.setattr(lanes, "qualify_candidate", lambda candidate: frozenset({"3.0.53", candidate}))
        assert lanes.main(["qualify-candidate", "3.0.54"]) == 0
        assert capsys.readouterr().out == "For this run only, the qualified set is 3.0.54, 3.0.53\n"


class TestOrdering:
    def test_newest_first_compares_numbers_not_text(self) -> None:
        assert lanes.newest_first(frozenset({"3.0.9", "3.0.53", "3.1.0"})) == ["3.1.0", "3.0.53", "3.0.9"]

    @pytest.mark.parametrize("release", ["3.0.54rc1", "3.0.x", ""])
    def test_only_final_releases_are_ordered(self, release: str) -> None:
        with pytest.raises(ValueError, match="final release"):
            lanes.release_key(release)


class TestCommands:
    @pytest.fixture
    def two_versions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(lanes, "read_qualified_versions", lambda: frozenset({"3.0.53", "3.0.60"}))

    @pytest.mark.usefixtures("two_versions")
    def test_newest_qualified(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert lanes.main(["newest-qualified"]) == 0
        assert capsys.readouterr().out == "3.0.60\n"

    @pytest.mark.usefixtures("two_versions")
    def test_other_qualified(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert lanes.main(["other-qualified"]) == 0
        assert capsys.readouterr().out == "3.0.53\n"

    def test_one_qualified_version_has_no_others(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(lanes, "read_qualified_versions", lambda: frozenset({"3.0.53"}))
        assert lanes.main(["other-qualified"]) == 0
        assert capsys.readouterr().out == ""

    @pytest.mark.usefixtures("two_versions")
    def test_is_qualified(self) -> None:
        assert lanes.main(["is-qualified", "3.0.53"]) == 0
        assert lanes.main(["is-qualified", "3.0.61"]) == 1

    def test_verify_accepts_the_installed_version(self, capsys: pytest.CaptureFixture[str]) -> None:
        installed = importlib.metadata.version("prompt_toolkit")
        assert lanes.main(["verify", installed]) == 0
        assert installed in capsys.readouterr().out

    def test_verify_refuses_another_version(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert lanes.main(["verify", "0.0.1"]) == 1
        assert "not 0.0.1" in capsys.readouterr().err

    def test_verify_refuses_a_missing_package(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(lanes, "installed_prompt_toolkit", lambda: None)
        assert lanes.main(["verify", "3.0.53"]) == 1
        assert "(not installed)" in capsys.readouterr().err

    def test_it_runs_as_a_script(self) -> None:
        """CI runs it with a bare interpreter, before cmd2 is installed."""
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "newest-qualified"], capture_output=True, text=True, check=True
        )
        assert result.stdout.strip() == lanes.newest_first(lanes.read_qualified_versions())[0]


def test_a_candidate_which_hangs_does_not_fail_the_run() -> None:
    """``continue-on-error`` covers a step which runs out of its own time, and not the job running out of its."""
    workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    job = workflow.split("\n  prompt-toolkit-lanes:\n")[1].split("\n  all-tests-passed:\n")[0]
    step = job.split("- name: Test the upgrade candidate\n")[1].split("- name: ")[0]
    assert "continue-on-error: true" in step
    limit = re.compile(r"^ +timeout-minutes: (\d+)$", re.MULTILINE)
    (of_step,) = limit.findall(step)
    assert 2 * int(of_step) <= int(limit.findall(job)[0])
