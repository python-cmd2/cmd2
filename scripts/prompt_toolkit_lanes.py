#!/usr/bin/env python
"""Name the prompt-toolkit versions which CI tests reserved toolbar rendering against.

Reserved rendering is qualified for an exact set of prompt-toolkit versions, kept in
``QUALIFIED_PROMPT_TOOLKIT_VERSIONS`` in ``cmd2/toolbar/selection.py``. The package requirement,
``prompt-toolkit>=3.0.53``, lets a newer release in as soon as it is published, so CI pins the
version it tests rather than taking whatever the resolver picks. This script reads the set from
the source, without importing cmd2, so it can run before anything is installed:

- ``newest-qualified`` prints the version the main test matrix pins.
- ``other-qualified`` prints the rest of the set, one to a line, which have a lane of their own.
- ``is-qualified VERSION`` succeeds if VERSION is in the set. CI asks this of the newest release,
  to know whether there is an upgrade candidate to test.
- ``verify VERSION`` succeeds if the prompt-toolkit installed in the running interpreter is
  exactly VERSION. Run it with the project's interpreter, after pinning.
- ``qualify-candidate VERSION`` adds VERSION to the set in the working tree, so that one run of
  the tests treats an upgrade candidate as qualified, in every process they start. CI's
  candidate lane does this in its own checkout and commits nothing. A candidate joins the set in
  cmd2 only by a reviewed change, after the rest of the qualification has passed.
"""

import argparse
import ast
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

SELECTION_MODULE = Path(__file__).resolve().parent.parent / "cmd2" / "toolbar" / "selection.py"
SET_NAME = "QUALIFIED_PROMPT_TOOLKIT_VERSIONS"


def read_qualified_versions(source: Path = SELECTION_MODULE) -> frozenset[str]:
    """Read the qualified set from the module which defines it.

    :param source: the module to read
    :return: the qualified versions
    :raises ValueError: if the module does not assign the set as ``frozenset({...})`` of strings
    """
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    value = _find_assignment(tree, source).value
    if (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "frozenset"
        and len(value.args) == 1
        and not value.keywords
    ):
        try:
            versions = ast.literal_eval(value.args[0])
        except ValueError:
            versions = None
        if isinstance(versions, (set, frozenset)) and versions and all(isinstance(v, str) for v in versions):
            return frozenset(versions)
    raise ValueError(f"{SET_NAME} in {source} is not a frozenset of version strings")


def _find_assignment(tree: ast.Module, source: Path) -> ast.Assign:
    """Find the assignment of the qualified set.

    :param tree: the parsed module
    :param source: the module, for messages
    :return: the assignment
    :raises ValueError: if the module does not assign the set
    """
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == SET_NAME for t in node.targets):
            return node
    raise ValueError(f"{source} does not assign {SET_NAME}")


def qualify_candidate(candidate: str, source: Path = SELECTION_MODULE) -> frozenset[str]:
    """Add an upgrade candidate to the set in the module, for one test run.

    :param candidate: the exact version to add
    :param source: the module to change
    :return: the set as it now is
    :raises ValueError: if the candidate is qualified already, or is not a final release
    """
    release_key(candidate)
    qualified = read_qualified_versions(source)
    if candidate in qualified:
        raise ValueError(f"prompt-toolkit {candidate} is qualified already, so it is not a candidate")
    text = source.read_text(encoding="utf-8")
    assignment = _find_assignment(ast.parse(text, filename=str(source)), source)
    lines = text.splitlines(keepends=True)
    start = sum(len(line) for line in lines[: assignment.value.lineno - 1]) + assignment.value.col_offset
    end_lineno = assignment.value.end_lineno or assignment.value.lineno
    end_offset = assignment.value.end_col_offset or 0
    end = sum(len(line) for line in lines[: end_lineno - 1]) + end_offset
    updated = qualified | {candidate}
    members = ", ".join(f'"{release}"' for release in sorted(updated, key=release_key))
    source.write_text(f"{text[:start]}frozenset({{{members}}}){text[end:]}", encoding="utf-8")
    return read_qualified_versions(source)


def release_key(release: str) -> tuple[int, ...]:
    """Order final releases such as ``3.0.53``.

    The qualified set holds exact final releases only, so anything else is refused rather than
    guessed at.

    :param release: the version
    :return: its numeric parts
    :raises ValueError: if the version is not made of numbers and dots
    """
    parts = release.split(".")
    if not all(part.isdigit() for part in parts):
        raise ValueError(f"{release!r} is not a final release made of numbers and dots")
    return tuple(int(part) for part in parts)


def newest_first(versions: frozenset[str]) -> list[str]:
    """Sort versions from the newest to the oldest.

    :param versions: the versions
    :return: the versions, newest first
    """
    return sorted(versions, key=release_key, reverse=True)


def installed_prompt_toolkit() -> str | None:
    """Find the version of prompt-toolkit installed for this interpreter.

    :return: the version, or None if it is not installed
    """
    try:
        return version("prompt_toolkit")
    except PackageNotFoundError:
        return None


def main(argv: list[str] | None = None) -> int:
    """Run the command named on the command line.

    :param argv: the arguments, without the program's name
    :return: the exit status
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("newest-qualified", help="print the newest qualified version")
    commands.add_parser("other-qualified", help="print the other qualified versions, one to a line")
    is_qualified = commands.add_parser("is-qualified", help="succeed if VERSION is qualified")
    is_qualified.add_argument("version")
    verify = commands.add_parser("verify", help="succeed if exactly VERSION is installed")
    verify.add_argument("version")
    candidate = commands.add_parser("qualify-candidate", help="add VERSION to the set in the working tree, for one run")
    candidate.add_argument("version")
    args = parser.parse_args(argv)

    qualified = newest_first(read_qualified_versions())
    if args.command == "newest-qualified":
        print(qualified[0])
    elif args.command == "other-qualified":
        for release in qualified[1:]:
            print(release)
    elif args.command == "is-qualified":
        return 0 if args.version in qualified else 1
    elif args.command == "qualify-candidate":
        try:
            updated = qualify_candidate(args.version)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 1
        print(f"For this run only, the qualified set is {', '.join(newest_first(updated))}")
    else:
        installed = installed_prompt_toolkit()
        if installed != args.version:
            print(f"prompt-toolkit {installed or '(not installed)'} is installed, not {args.version}", file=sys.stderr)
            return 1
        print(f"prompt-toolkit {installed} is installed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
