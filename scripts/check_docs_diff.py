"""Guard the docs-sync result: only docs and docstrings may change."""
from __future__ import annotations

import argparse
import ast
import copy
import shutil
import subprocess
import sys
from pathlib import Path

ALLOWED_NON_PYTHON = ("mkdocs.yml", "CHANGELOG.md")
ALLOWED_PREFIXES = ("docs-site/",)


def is_allowed_path(rel: str) -> bool:
    """Return True when a non-Python path is allowed to change in a docs sync."""
    normalized = rel.replace("\\", "/")
    if normalized in ALLOWED_NON_PYTHON:
        return True
    return any(normalized.startswith(prefix) for prefix in ALLOWED_PREFIXES)


def strip_docstrings(tree: ast.AST) -> ast.AST:
    """Remove module, class and function docstrings so only code remains in the AST."""
    stripped = copy.deepcopy(tree)
    holders = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(stripped):
        if not isinstance(node, holders):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            node.body = body[1:] or [ast.Pass()]
    return stripped


def ast_fingerprint(source: str) -> str:
    """Return a deterministic dump of the code with docstrings stripped."""
    tree = ast.parse(source)
    stripped = strip_docstrings(tree)
    return ast.dump(stripped, include_attributes=False)


def _git(git: str, root: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [git, "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
    )


def _find_git() -> str | None:
    found = shutil.which("git")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files\Git\cmd\git.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8-sig")


class DiffGuardError(Exception):
    """Setup problem that prevents running the guard."""


def _verify_repo(git: str, root: Path, base: str) -> None:
    if not root.is_dir():
        raise DiffGuardError(f"root directory not found: {root}")
    work_tree = _git(git, root, ["rev-parse", "--is-inside-work-tree"])
    if work_tree.returncode != 0 or work_tree.stdout.strip() != b"true":
        raise DiffGuardError(f"not a git work tree: {root}")
    verify = _git(git, root, ["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"])
    if verify.returncode != 0:
        raise DiffGuardError(f"invalid base ref: {base}")


def _changed_paths(git: str, root: Path, base: str) -> list[str]:
    diff = _git(git, root, ["diff", "--name-only", "-z", base, "--"])
    if diff.returncode != 0:
        raise DiffGuardError(diff.stderr.decode("utf-8", errors="replace").strip() or "git diff failed")
    others = _git(git, root, ["ls-files", "--others", "--exclude-standard", "-z"])
    if others.returncode != 0:
        raise DiffGuardError(
            others.stderr.decode("utf-8", errors="replace").strip() or "git ls-files failed"
        )
    paths: set[str] = set()
    for raw in (diff.stdout, others.stdout):
        for entry in raw.split(b"\x00"):
            if entry:
                paths.add(entry.decode("utf-8", errors="replace").replace("\\", "/"))
    return sorted(paths)


def _base_text(git: str, root: Path, base: str, rel: str) -> bytes | None:
    shown = _git(git, root, ["show", f"{base}:{rel}"])
    if shown.returncode != 0:
        return None
    return shown.stdout


def _current_bytes(root: Path, rel: str) -> bytes | None:
    path = root / rel
    if not path.is_file():
        return None
    return path.read_bytes()


def _check_python_file(rel: str, base_raw: bytes | None, current_raw: bytes | None) -> str | None:
    if base_raw is None:
        return f"{rel}: added Python file"
    if current_raw is None:
        return f"{rel}: deleted Python file"
    try:
        base_source = _decode(base_raw)
        current_source = _decode(current_raw)
    except UnicodeDecodeError as error:
        return f"{rel}: cannot parse: {error}"
    try:
        base_fingerprint = ast_fingerprint(base_source)
        current_fingerprint = ast_fingerprint(current_source)
    except (SyntaxError, ValueError) as error:
        message = getattr(error, "msg", str(error))
        return f"{rel}: cannot parse: {message}"
    if base_fingerprint != current_fingerprint:
        return f"{rel}: non-docstring Python change"
    return None


def find_violations(git: str, root: Path, base: str) -> list[str]:
    """Return one message per changed path that breaks the guard rules."""
    violations: list[str] = []
    for rel in _changed_paths(git, root, base):
        base_raw = _base_text(git, root, base, rel)
        current_raw = _current_bytes(root, rel)
        if rel.endswith(".py"):
            violation = _check_python_file(rel, base_raw, current_raw)
            if violation:
                violations.append(violation)
        elif not is_allowed_path(rel):
            violations.append(f"{rel}: change outside docs and docstrings")
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that only docs and docstrings changed.")
    parser.add_argument("--base", required=True, help="git ref to compare against")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    args = parser.parse_args(argv)
    if args.base.startswith("-"):
        print(f"check_docs_diff: invalid base ref: {args.base!r}", file=sys.stderr)
        return 2
    git = _find_git()
    if not git:
        print("check_docs_diff: git executable not found", file=sys.stderr)
        return 2
    root = Path(args.root).resolve()
    try:
        _verify_repo(git, root, args.base)
        violations = find_violations(git, root, args.base)
    except (DiffGuardError, subprocess.TimeoutExpired, OSError) as error:
        print(f"check_docs_diff: {error}", file=sys.stderr)
        return 2
    if violations:
        for violation in violations:
            print(violation)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
