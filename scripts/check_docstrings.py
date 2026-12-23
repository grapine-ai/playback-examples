"""Check public Python APIs against the Playback documentation style."""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Problem:
    """One source location and rule that needs documentation work."""

    path: str
    line: int
    rule: str
    message: str

    def __str__(self) -> str:
        """Render a stable, grep-friendly diagnostic."""
        return f"{self.path}:{self.line}: {self.rule} {self.message}"


def _sections(doc: str) -> set[str]:
    return {match.group(1) for match in re.finditer(r"(?m)^\s*([A-Z][A-Za-z]+):\s*$", doc)}


def _args(doc: str) -> set[str]:
    match = re.search(r"(?ms)^\s*Args:\s*\n(.*?)(?=^\s*[A-Z][A-Za-z]+:\s*$|\Z)", doc)
    if not match:
        return set()
    return set(re.findall(r"(?m)^\s{4}(\*{0,2}[A-Za-z_][A-Za-z0-9_]*)\s*:", match.group(1)))


def _example_code(doc: str) -> list[str]:
    blocks = re.findall(r"(?ms)^\s*```python\s*\n(.*?)^\s*```", doc)
    result = []
    for block in blocks:
        lines = []
        for line in block.splitlines():
            stripped = line.lstrip()
            if stripped.startswith(">>> "):
                line = stripped[4:]
            elif stripped.startswith("... "):
                line = stripped[4:]
            lines.append(line)
        result.append(textwrap.dedent("\n".join(lines)))
    return result


def _public(node: ast.AST) -> bool:
    name = getattr(node, "name", "")
    return bool(name) and not name.startswith("_")


def _public_members(tree: ast.Module) -> list[ast.AST]:
    """Return module and class API declarations, excluding local callbacks."""
    members: list[ast.AST] = []

    def add_class_members(class_node: ast.ClassDef) -> None:
        for member in class_node.body:
            if isinstance(member, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and _public(member):
                members.append(member)
                if isinstance(member, ast.ClassDef):
                    add_class_members(member)

    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and _public(node):
            members.append(node)
            if isinstance(node, ast.ClassDef):
                add_class_members(node)
    return members


def _parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
    names = {arg.arg for arg in args} - {"self", "cls"}
    if node.args.vararg:
        names.add("*" + node.args.vararg.arg)
    if node.args.kwarg:
        names.add("**" + node.args.kwarg.arg)
    return names


def _return_required(node: ast.AST) -> bool:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        if node.returns is not None and ast.unparse(node.returns) not in {"None", "NoneType"}:
            return True
        for child in _walk_scope(node):
            if isinstance(child, ast.Return) and child.value is not None:
                return True
        return _is_generator(node)
    return False


def _walk_scope(node: ast.AST):
    """Walk a declaration without entering nested functions or classes."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        if current is not node and isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(current))))


def _is_generator(node: ast.AST) -> bool:
    return any(isinstance(child, (ast.Yield, ast.YieldFrom)) for child in _walk_scope(node))


def _raised(node: ast.AST) -> set[str]:
    names = set()
    for child in _walk_scope(node):
        if isinstance(child, ast.Raise) and child.exc:
            if isinstance(child.exc, ast.Call):
                target = child.exc.func
            else:
                target = child.exc
            if isinstance(target, ast.Name):
                names.add(target.id)
            elif isinstance(target, ast.Attribute):
                names.add(target.attr)
    return names


def check_file(path: str, top_level: set[str]) -> list[Problem]:
    """Return all rule violations found in one Python module."""
    source_path = Path(path)
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    problems: list[Problem] = []
    if not top_level:
        for item in tree.body:
            if isinstance(item, (ast.Assign, ast.AnnAssign)):
                targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                if any(isinstance(target, ast.Name) and target.id == "__all__" for target in targets):
                    value = item.value
                    if isinstance(value, (ast.List, ast.Tuple)):
                        top_level = {elt.value for elt in value.elts if isinstance(elt, ast.Constant) and isinstance(elt.value, str)}
    assigned_docs: dict[str, tuple[int, str]] = {}
    for index, item in enumerate(tree.body[:-1]):
        if not isinstance(item, (ast.Assign, ast.AnnAssign)):
            continue
        following = tree.body[index + 1]
        if not isinstance(following, ast.Expr) or not isinstance(following.value, ast.Constant) or not isinstance(following.value.value, str):
            continue
        targets = item.targets if isinstance(item, ast.Assign) else [item.target]
        for target in targets:
            if isinstance(target, ast.Name):
                assigned_docs[target.id] = (following.lineno, following.value.value)
    for symbol in sorted(top_level & assigned_docs.keys()):
        line, doc = assigned_docs[symbol]
        if "Example" not in _sections(doc):
            problems.append(Problem(str(source_path), line, "R6", f"Example section missing ({symbol})"))
        for code in _example_code(doc):
            try:
                ast.parse(code)
            except SyntaxError as exc:
                problems.append(Problem(str(source_path), line, "R7", f"invalid Python example ({symbol}): {exc.msg}"))
    module_doc = ast.get_docstring(tree) or ""
    if not module_doc:
        problems.append(Problem(str(source_path), 1, "R1", "public module has no docstring"))
    else:
        _summary(problems, source_path, 1, module_doc, "module")
    for node in _public_members(tree):
        symbol = node.name
        doc = ast.get_docstring(node) or ""
        if not doc:
            problems.append(Problem(str(source_path), node.lineno, "R1", f"public name has no docstring ({symbol})"))
            continue
        _summary(problems, source_path, node.lineno, doc, symbol)
        if isinstance(node, ast.ClassDef):
            init = next((member for member in node.body if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name == "__init__"), None)
            if init is not None:
                undocumented = _parameters(init) - _args(doc)
                for param in sorted(undocumented):
                    problems.append(Problem(str(source_path), node.lineno, "R3", f"constructor parameter '{param}' not documented in class Args ({symbol})"))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = _parameters(node)
            documented_args = _args(doc)
            undocumented = params - documented_args
            if undocumented:
                for param in sorted(undocumented):
                    problems.append(Problem(str(source_path), node.lineno, "R3", f"parameter '{param}' not documented in Args ({symbol})"))
            undocumented_extras = documented_args - params
            for param in sorted(undocumented_extras):
                problems.append(Problem(str(source_path), node.lineno, "R3", f"unknown parameter '{param}' documented in Args ({symbol})"))
            if _return_required(node) and "Returns" not in _sections(doc) and "Yields" not in _sections(doc):
                section = "Yields" if _is_generator(node) else "Returns"
                problems.append(Problem(str(source_path), node.lineno, "R4", f"{section} section missing ({symbol})"))
            missing_raises = _raised(node) - set(re.findall(r"(?m)^\s{4}([A-Za-z_][A-Za-z0-9_]*):", doc))
            for exception in sorted(missing_raises):
                problems.append(Problem(str(source_path), node.lineno, "R5", f"exception {exception} not documented in Raises ({symbol})"))
        if symbol in top_level and "Example" not in _sections(doc):
            problems.append(Problem(str(source_path), node.lineno, "R6", f"Example section missing ({symbol})"))
        if "TODO(docs):" in doc:
            problems.append(Problem(str(source_path), node.lineno, "R1", f"TODO(docs): remains in public docstring ({symbol})"))
        for code in _example_code(doc):
            try:
                ast.parse(code)
            except SyntaxError as exc:
                problems.append(Problem(str(source_path), node.lineno, "R7", f"invalid Python example ({symbol}): {exc.msg}"))
    return problems


def _summary(problems: list[Problem], path: Path, line: int, doc: str, symbol: str) -> None:
    first = next((item.strip() for item in doc.splitlines() if item.strip()), "")
    if not first.endswith(".") or len(first) > 100:
        problems.append(Problem(str(path), line, "R2", f"summary must be one sentence ending in a period, at most 100 characters ({symbol})"))


def _package_paths(args: argparse.Namespace) -> list[Path]:
    if args.packages:
        return [Path(item) for item in args.packages]
    if not args.config:
        sdk = Path(__file__).resolve().parents[1] / "playback"
        connector = sdk.parent.parent / "playback-connector" / "playback_connector"
        return [path for path in (sdk, connector) if path.is_dir()]
    config_path = Path(args.config).resolve()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    repo_root = config_path.parent.parent if config_path.parent.name == "docs-site" else config_path.parent
    return [
        (repo_root / item["src"]).resolve()
        if not Path(item["src"]).is_absolute()
        else Path(item["src"])
        for item in config["packages"]
    ]


def _package_problems(package: Path) -> list[Problem]:
    """Check every module and resolve package exports to their definitions."""
    files = sorted(package.rglob("*.py"))
    init = package / "__init__.py"
    problems: list[Problem] = []
    trees = {path: ast.parse(path.read_text(encoding="utf-8"), filename=str(path)) for path in files}
    init_tree = trees.get(init)
    if init_tree is None:
        return [Problem(str(package), 1, "R1", "package has no __init__.py")]
    exports = None
    aliases: dict[str, str] = {}
    for item in init_tree.body:
        if isinstance(item, (ast.Assign, ast.AnnAssign)):
            targets = item.targets if isinstance(item, ast.Assign) else [item.target]
            if any(isinstance(target, ast.Name) and target.id == "__all__" for target in targets):
                value = item.value
                if isinstance(value, (ast.List, ast.Tuple)):
                    exports = {elt.value for elt in value.elts if isinstance(elt, ast.Constant) and isinstance(elt.value, str)}
        if isinstance(item, ast.ImportFrom):
            for alias in item.names:
                aliases[alias.asname or alias.name] = alias.name
    if exports is None:
        problems.append(Problem(str(init), 1, "R1", "package must define __all__"))
        exports = set()
    definitions: dict[str, list[Path]] = {}
    for path, tree in trees.items():
        for node in tree.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                definitions.setdefault(node.name, []).append(path)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        definitions.setdefault(target.id, []).append(path)
    exported_by_file: dict[Path, set[str]] = {}
    for export in sorted(exports):
        target = aliases.get(export, export)
        paths = definitions.get(target, [])
        if len(paths) != 1:
            problems.append(Problem(str(init), 1, "R6", f"export {export!r} does not resolve to one local definition"))
        else:
            exported_by_file.setdefault(paths[0], set()).add(target)
    for path, tree in trees.items():
        problems.extend(check_file(str(path), exported_by_file.get(path, set())))
    return problems


def main(argv: list[str] | None = None) -> int:
    """Scan configured package trees and print every finding."""
    parser = argparse.ArgumentParser(description="Check Google-style public API docstrings")
    parser.add_argument("--config")
    parser.add_argument("--baseline")
    parser.add_argument("--fix-report", action="store_true")
    parser.add_argument("--packages", nargs="+")
    args = parser.parse_args(argv)
    try:
        packages = _package_paths(args)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"configuration error: {exc}")
        return 2
    problems: list[Problem] = []
    for package in packages:
        problems.extend(_package_problems(package))
    baseline = set()
    if args.baseline:
        baseline_path = Path(args.baseline)
        baseline = set(baseline_path.read_text(encoding="utf-8").splitlines())
    problems = [problem for problem in problems if str(problem) not in baseline]
    if args.fix_report:
        for path in sorted({problem.path for problem in problems}):
            print(path)
            for problem in problems:
                if problem.path == path:
                    print(f"  {problem}")
    else:
        for problem in problems:
            print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
