"""Structural checks for .github/workflows/docs-notify.yml (spec 20, AC5).

Stdlib-only and offline: a strict YAML-subset parser lives in this module so the
workflow is parsed structurally (not grepped) without needing PyYAML.
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "docs-notify.yml"

CHECKOUT_SHA = "11d5960a326750d5838078e36cf38b85af677262"
SETUP_PYTHON_SHA = "a26af69be951a213d495a4c3e4e4022e16d87065"
APP_TOKEN_SHA = "d72941d797fd3113feb6b93fd0dec494b13a2547"
CHECKOUT_REF = f"actions/checkout@{CHECKOUT_SHA}"
SETUP_PYTHON_REF = f"actions/setup-python@{SETUP_PYTHON_SHA}"
APP_TOKEN_REF = f"actions/create-github-app-token@{APP_TOKEN_SHA}"
EXPECTED_USES = {CHECKOUT_REF, SETUP_PYTHON_REF, APP_TOKEN_REF}
DISPATCH_URL = "https://api.github.com/repos/grapine-ai/playback/dispatches"
OLD_NAME_NEEDLES = ("agent" + "_" + "playback", "agent" + "-" + "playback")


# --- small strict YAML-subset parser ---------------------------------------


def _strip_comment(line: str) -> str:
    in_single = in_double = False
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def _find_mapping_colon(text: str) -> int:
    in_single = in_double = False
    escaped = False
    depth = 0
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char in "[{(":
            depth += 1
        elif char in "]})":
            depth -= 1
        elif char == ":" and depth == 0:
            return index
    return -1


def _is_sequence_content(content: str) -> bool:
    return content == "-" or content.startswith("- ")


def _split_flow_items(body: str) -> list[str]:
    items: list[str] = []
    start = 0
    in_single = in_double = False
    escaped = False
    depth = 0
    for index, char in enumerate(body):
        if escaped:
            escaped = False
            continue
        if in_double:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_double = False
            continue
        if in_single:
            if char == "'":
                in_single = False
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char in "[{(":
            depth += 1
        elif char in "]})":
            depth -= 1
        elif char == "," and depth == 0:
            items.append(body[start:index].strip())
            start = index + 1
    tail = body[start:].strip()
    if tail:
        items.append(tail)
    return items


def _parse_scalar(text: str) -> Any:
    value = text.strip()
    if not value:
        return ""
    if value[0] in "\"'":
        quote = value[0]
        if len(value) < 2 or value[-1] != quote:
            raise ValueError(f"unclosed quoted scalar: {value!r}")
        if quote == '"':
            try:
                return json.loads(value)
            except ValueError as exc:
                raise ValueError(f"invalid double-quoted scalar {value!r}: {exc}") from exc
        return value[1:-1].replace("''", "'")
    lowered = value.lower()
    if lowered in {"null", "~"}:
        return None
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def _parse_flow_value(text: str, lineno: int) -> Any:
    value = text.strip()
    if value.startswith("["):
        if not value.endswith("]"):
            raise ValueError(f"unclosed flow sequence at line {lineno}")
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_parse_flow_value(item, lineno) for item in _split_flow_items(inner)]
    if value.startswith("{"):
        if not value.endswith("}"):
            raise ValueError(f"unclosed flow mapping at line {lineno}")
        inner = value[1:-1].strip()
        if not inner:
            return {}
        mapping: dict[str, Any] = {}
        for item in _split_flow_items(inner):
            colon = _find_mapping_colon(item)
            if colon < 0:
                raise ValueError(f"invalid flow mapping entry at line {lineno}: {item!r}")
            key = str(_parse_scalar(item[:colon]))
            if key in mapping:
                raise ValueError(f"duplicate key {key!r} at line {lineno}")
            mapping[key] = _parse_flow_value(item[colon + 1 :], lineno)
        return mapping
    return _parse_scalar(value)


def _tokenize_yaml(text: str) -> list[tuple[int, str, int]]:
    if "\t" in text:
        raise ValueError("tab character in YAML")
    tokens: list[tuple[int, str, int]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = _strip_comment(raw).rstrip()
        if not stripped.strip():
            continue
        content = stripped.lstrip(" ")
        if content in {"---", "..."}:
            continue
        indent = len(stripped) - len(content)
        tokens.append((indent, content, lineno))
    return tokens


def _split_mapping_entry(content: str, lineno: int) -> tuple[str, str]:
    colon = _find_mapping_colon(content)
    if colon < 0:
        raise ValueError(f"expected mapping entry at line {lineno}: {content!r}")
    key = str(_parse_scalar(content[:colon]))
    return key, content[colon + 1 :].strip()


def _parse_block_value(
    tokens: list[tuple[int, str, int]],
    index: int,
    parent_indent: int,
    rest: str,
    lineno: int,
) -> tuple[Any, int]:
    if rest == "":
        if index < len(tokens) and tokens[index][0] > parent_indent:
            return _parse_yaml_block(tokens, index, tokens[index][0])
        return None, index
    if rest[0] in "|>":
        lines: list[tuple[int, str]] = []
        while index < len(tokens) and tokens[index][0] > parent_indent:
            lines.append((tokens[index][0], tokens[index][1]))
            index += 1
        if not lines:
            return "", index
        base = min(indent for indent, _content in lines)
        rendered = [(" " * (indent - base)) + content for indent, content in lines]
        if rest[0] == ">":
            value = " ".join(line.strip() for line in rendered if line.strip())
        else:
            value = "\n".join(rendered)
        if not rest.endswith("-"):
            value += "\n"
        return value, index
    value = (
        _parse_flow_value(rest, lineno)
        if rest[0] in "[{"
        else _parse_scalar(rest)
    )
    if index < len(tokens) and tokens[index][0] > parent_indent:
        raise ValueError(f"unexpected indentation at line {tokens[index][2]}")
    return value, index


def _parse_yaml_mapping(
    tokens: list[tuple[int, str, int]],
    index: int,
    indent: int,
    first_entry: tuple[str, int] | None = None,
) -> tuple[dict[str, Any], int]:
    mapping: dict[str, Any] = {}
    if first_entry is not None:
        content, lineno = first_entry
        key, rest = _split_mapping_entry(content, lineno)
        index = _parse_mapping_entry_into(mapping, tokens, index, indent, key, rest, lineno)
    while index < len(tokens):
        tok_indent, content, lineno = tokens[index]
        if tok_indent < indent:
            break
        if tok_indent > indent:
            raise ValueError(f"unexpected indentation at line {lineno}")
        if _is_sequence_content(content):
            break
        key, rest = _split_mapping_entry(content, lineno)
        index += 1
        index = _parse_mapping_entry_into(mapping, tokens, index, indent, key, rest, lineno)
    return mapping, index


def _parse_mapping_entry_into(
    mapping: dict[str, Any],
    tokens: list[tuple[int, str, int]],
    index: int,
    indent: int,
    key: str,
    rest: str,
    lineno: int,
) -> int:
    if key in mapping:
        raise ValueError(f"duplicate key {key!r} at line {lineno}")
    value, next_index = _parse_block_value(tokens, index, indent, rest, lineno)
    mapping[key] = value
    return next_index


def _parse_yaml_sequence(
    tokens: list[tuple[int, str, int]],
    index: int,
    indent: int,
) -> tuple[list[Any], int]:
    items: list[Any] = []
    while index < len(tokens):
        tok_indent, content, lineno = tokens[index]
        if tok_indent < indent:
            break
        if tok_indent > indent:
            raise ValueError(f"unexpected indentation at line {lineno}")
        if not _is_sequence_content(content):
            break
        index += 1
        after = content[1:]
        stripped_after = after.lstrip(" ")
        if not stripped_after:
            if index < len(tokens) and tokens[index][0] > indent:
                value, index = _parse_yaml_block(tokens, index, tokens[index][0])
            else:
                value = None
            items.append(value)
            continue
        colon = _find_mapping_colon(stripped_after)
        if colon >= 0:
            key_indent = indent + 1 + (len(after) - len(stripped_after))
            mapping, index = _parse_yaml_mapping(
                tokens, index, key_indent, first_entry=(stripped_after, lineno)
            )
            items.append(mapping)
            continue
        items.append(
            _parse_flow_value(stripped_after, lineno)
            if stripped_after[0] in "[{"
            else _parse_scalar(stripped_after)
        )
    return items, index


def _parse_yaml_block(
    tokens: list[tuple[int, str, int]],
    index: int,
    indent: int,
) -> tuple[Any, int]:
    if index >= len(tokens):
        return None, index
    tok_indent, content, lineno = tokens[index]
    if tok_indent != indent:
        raise ValueError(f"bad indentation at line {lineno}")
    if _is_sequence_content(content):
        return _parse_yaml_sequence(tokens, index, indent)
    return _parse_yaml_mapping(tokens, index, indent)


def parse_yaml(text: str) -> Any:
    if "\t" in text:
        raise ValueError("tab character in YAML")
    tokens = _tokenize_yaml(text)
    if not tokens:
        raise ValueError("empty YAML document")
    value, index = _parse_yaml_block(tokens, 0, tokens[0][0])
    if index != len(tokens):
        raise ValueError(f"unexpected content at line {tokens[index][2]}")
    return value


# --- test helpers -----------------------------------------------------------


def _iter_key_value(value: Any):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key, child
            yield from _iter_key_value(child)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_key_value(item)


def _iter_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str):
                yield key
            yield from _iter_strings(child)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_strings(item)


def _expression(value: Any) -> str:
    text = str(value).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    return " ".join(text.split())


def _steps(job: Any) -> list[Any]:
    if not isinstance(job, dict):
        return []
    steps = job.get("steps")
    if not isinstance(steps, list):
        return []
    return steps


def _step_text(step: Any) -> str:
    return "\n".join(_iter_strings(step))


class YamlSubsetParserTest(unittest.TestCase):
    def test_parses_mapping_sequence_and_scalars(self):
        document = parse_yaml(
            "name: docs-notify\n"
            "on:\n"
            "  push:\n"
            "    branches: [main]\n"
            "  pull_request:\n"
            "jobs:\n"
            "  check:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: echo first\n"
            "      - if: \"${{ github.event_name == 'pull_request' }}\"\n"
            "        run: echo second\n"
        )
        self.assertEqual(document["name"], "docs-notify")
        self.assertEqual(document["on"]["push"]["branches"], ["main"])
        self.assertIsNone(document["on"]["pull_request"])
        steps = document["jobs"]["check"]["steps"]
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0], {"run": "echo first"})
        self.assertEqual(steps[1]["run"], "echo second")
        self.assertEqual(steps[1]["if"], "${{ github.event_name == 'pull_request' }}")

    def test_parses_flow_collections(self):
        document = parse_yaml(
            "permissions: {contents: read}\n"
            'tags: [one, "two", 3, true, null]\n'
            "empty_list: []\n"
            "empty_map: {}\n"
            "nested: {a: [1, 2], b: {c: d}}\n"
        )
        self.assertEqual(document["permissions"], {"contents": "read"})
        self.assertEqual(document["tags"], ["one", "two", 3, True, None])
        self.assertEqual(document["empty_list"], [])
        self.assertEqual(document["empty_map"], {})
        self.assertEqual(document["nested"], {"a": [1, 2], "b": {"c": "d"}})

    def test_parses_block_scalars(self):
        literal = parse_yaml(
            "run: |\n"
            "  echo one\n"
            "    echo indented\n"
            "  echo two\n"
            "after: done\n"
        )
        self.assertEqual(literal["run"], "echo one\n  echo indented\necho two\n")
        self.assertEqual(literal["after"], "done")
        folded = parse_yaml("note: >\n  one\n  two\nafter: x\n")
        self.assertEqual(folded["note"], "one two\n")
        self.assertEqual(folded["after"], "x")

    def test_parses_quotes_comments_and_types(self):
        document = parse_yaml(
            "name: docs-notify # trailing comment\n"
            "single: 'it''s # not a comment'\n"
            'double: "line\\nbreak"\n'
            "value: 42\n"
            "enabled: false\n"
        )
        self.assertEqual(document["name"], "docs-notify")
        self.assertEqual(document["single"], "it's # not a comment")
        self.assertEqual(document["double"], "line\nbreak")
        self.assertEqual(document["value"], 42)
        self.assertIs(document["enabled"], False)


class YamlSubsetParserRejectionTest(unittest.TestCase):
    def test_rejects_tabs(self):
        with self.assertRaises(ValueError):
            parse_yaml("name: docs-notify\njobs:\n\tcheck: {}\n")

    def test_rejects_duplicate_keys(self):
        with self.assertRaises(ValueError):
            parse_yaml("name: one\nname: two\n")

    def test_rejects_duplicate_nested_keys(self):
        with self.assertRaises(ValueError):
            parse_yaml("jobs:\n  check:\n    runs-on: a\n    runs-on: b\n")

    def test_rejects_duplicate_flow_mapping_keys(self):
        with self.assertRaises(ValueError):
            parse_yaml("permissions: {contents: read, contents: write}\n")

    def test_rejects_unclosed_flow_sequence(self):
        with self.assertRaises(ValueError):
            parse_yaml("on:\n  push:\n    branches: [main\n")

    def test_rejects_unclosed_flow_mapping(self):
        with self.assertRaises(ValueError):
            parse_yaml("permissions: {contents: read\n")

    def test_rejects_unclosed_quoted_scalar(self):
        with self.assertRaises(ValueError):
            parse_yaml('name: "docs-notify\n')

    def test_rejects_bad_indentation(self):
        with self.assertRaises(ValueError):
            parse_yaml("jobs:\n  check: one\n   notify: two\n")

    def test_rejects_trailing_content_after_nested_value(self):
        with self.assertRaises(ValueError):
            parse_yaml("name: docs-notify\n  extra: value\n")


class DocsNotifyWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        if not WORKFLOW_PATH.is_file():
            self.fail(f"required workflow file is missing: {WORKFLOW_PATH}")
        self.raw_bytes = WORKFLOW_PATH.read_bytes()
        self.text = self.raw_bytes.decode("utf-8")
        try:
            self.document = parse_yaml(self.text)
        except ValueError as exc:
            self.fail(f"docs-notify.yml did not parse: {exc}")

    def job(self, name: str) -> dict[str, Any]:
        jobs = self.document.get("jobs")
        self.assertIsInstance(jobs, dict, "jobs must be a mapping")
        self.assertIn(name, jobs, f"job {name!r} is missing")
        job = jobs[name]
        self.assertIsInstance(job, dict, f"job {name!r} must be a mapping")
        return job

    def single_step_with_uses(self, job_name: str, ref: str) -> dict[str, Any]:
        matches = [
            step
            for step in _steps(self.job(job_name))
            if isinstance(step, dict) and step.get("uses") == ref
        ]
        self.assertEqual(len(matches), 1, f"expected one {ref} step in {job_name!r}")
        return matches[0]

    def send_step(self) -> dict[str, Any]:
        matches = [
            step
            for step in _steps(self.job("notify"))
            if isinstance(step, dict) and DISPATCH_URL in _step_text(step)
        ]
        self.assertEqual(len(matches), 1, "expected one dispatch step in 'notify'")
        return matches[0]

    def run_text(self, step: dict[str, Any]) -> str:
        run = step.get("run")
        self.assertIsInstance(run, str, f"step run must be a string: {step!r}")
        return run

    def token_env_name(self, send: dict[str, Any]) -> str:
        env = send.get("env")
        self.assertIsInstance(env, dict, "send step must set env for the token")
        names = [
            name
            for name, value in env.items()
            if isinstance(value, str) and _expression(value) == "steps.app.outputs.token"
        ]
        self.assertEqual(
            len(names), 1, f"send env must bind steps.app.outputs.token: {env!r}"
        )
        return names[0]

    def test_workflow_file_is_mapping_with_required_top_level_keys(self):
        self.assertIsInstance(self.document, dict)
        for key in ("name", "on", "permissions", "jobs"):
            self.assertIn(key, self.document)

    def test_name_is_docs_notify(self):
        self.assertEqual(self.document.get("name"), "docs-notify")

    def test_on_has_push_pull_request_and_workflow_dispatch(self):
        on = self.document.get("on")
        self.assertIsInstance(on, dict, "on must be a mapping")
        self.assertEqual(set(on), {"push", "pull_request", "workflow_dispatch"})
        self.assertTrue(
            on["pull_request"] is None or isinstance(on["pull_request"], dict)
        )
        self.assertTrue(
            on["workflow_dispatch"] is None or isinstance(on["workflow_dispatch"], dict)
        )

    def test_push_branches_are_exactly_main(self):
        on = self.document.get("on")
        self.assertIsInstance(on, dict)
        push = on.get("push")
        self.assertIsInstance(push, dict, "push trigger must be a mapping")
        self.assertEqual(push.get("branches"), ["main"])

    def test_permissions_are_exactly_contents_read(self):
        self.assertEqual(self.document.get("permissions"), {"contents": "read"})

    def test_no_pull_request_target_or_write_all(self):
        for key, _value in _iter_key_value(self.document):
            self.assertNotEqual(key, "pull_request_target")
        self.assertNotIn("pull_request_target", self.text)
        self.assertNotIn("write-all", self.text)

    def test_jobs_include_check_and_notify_with_steps(self):
        jobs = self.document.get("jobs")
        self.assertIsInstance(jobs, dict)
        self.assertTrue(jobs)
        for name in ("check", "notify"):
            job = self.job(name)
            self.assertIn("runs-on", job, f"{name} job must set runs-on")
            steps = job.get("steps")
            self.assertIsInstance(steps, list, f"{name} steps must be a list")
            self.assertTrue(steps, f"{name} steps must not be empty")
            for step in steps:
                self.assertIsInstance(step, dict, f"{name} step must be a mapping")

    def test_all_uses_are_full_sha_pins(self):
        uses = [
            value
            for key, value in _iter_key_value(self.document)
            if key == "uses"
        ]
        self.assertTrue(uses, "workflow must use pinned actions")
        for ref in uses:
            self.assertIsInstance(ref, str)
            self.assertRegex(
                ref,
                r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$",
                f"action reference is not pinned to a 40-hex SHA: {ref!r}",
            )

    def test_uses_are_exactly_the_expected_pinned_actions(self):
        uses = [
            value
            for key, value in _iter_key_value(self.document)
            if key == "uses"
        ]
        self.assertEqual(set(uses), EXPECTED_USES, f"unexpected action pins: {uses!r}")
        self.assertEqual(len(uses), len(EXPECTED_USES), f"duplicate action pins: {uses!r}")

    def test_pinned_actions_have_version_comments(self):
        for ref, label in (
            (CHECKOUT_REF, "v4"),
            (SETUP_PYTHON_REF, "v5"),
            (APP_TOKEN_REF, "v1"),
        ):
            pattern = re.escape(ref) + r"\s+#\s*" + label + r"\b"
            self.assertRegex(self.text, pattern)

    def test_check_job_runs_on_ubuntu_latest(self):
        self.assertEqual(self.job("check").get("runs-on"), "ubuntu-latest")

    def test_notify_job_runs_on_ubuntu_latest(self):
        self.assertEqual(self.job("notify").get("runs-on"), "ubuntu-latest")

    def test_check_job_is_gated_to_pull_request(self):
        self.assertEqual(
            _expression(self.job("check").get("if")),
            "github.event_name == 'pull_request'",
        )

    def test_notify_job_is_gated_to_push_main(self):
        self.assertEqual(
            _expression(self.job("notify").get("if")),
            "github.event_name == 'push' && github.ref == 'refs/heads/main'",
        )

    def test_check_job_checkout_is_hardened(self):
        checkout = self.single_step_with_uses("check", CHECKOUT_REF)
        with_ = checkout.get("with")
        self.assertIsInstance(with_, dict, "checkout step must set with:")
        self.assertEqual(with_.get("fetch-depth"), 0)
        self.assertIs(with_.get("persist-credentials"), False)

    def test_check_job_setup_python_version(self):
        setup = self.single_step_with_uses("check", SETUP_PYTHON_REF)
        with_ = setup.get("with")
        self.assertIsInstance(with_, dict, "setup-python step must set with:")
        self.assertEqual(with_.get("python-version"), "3.12")

    def test_check_job_installs_playback_from_pypi(self):
        runs = [
            step.get("run")
            for step in _steps(self.job("check"))
            if isinstance(step, dict) and isinstance(step.get("run"), str)
        ]
        installs = [run for run in runs if "pip" in run and "install" in run]
        self.assertEqual(len(installs), 1, f"expected one pip install step: {runs!r}")
        self.assertRegex(
            installs[0],
            r"(?<![\w-])python3?\s+-m\s+pip\s+install\s+playback\b",
            f"install must be PyPI playback only: {installs[0]!r}",
        )

    def test_workflow_has_no_local_install_paths(self):
        forbidden = (
            "--find" + "-links",
            "--no" + "-index",
            "--editable",
            "file:" + "//",
            ".whl",
            "../",
        )
        for text in _iter_strings(self.document):
            for token in forbidden:
                self.assertNotIn(token, text, f"local install token {token!r} in {text!r}")
            self.assertIsNone(
                re.search(r"(?:^|\s)-e\s", text),
                f"editable install flag in {text!r}",
            )

    def test_check_job_runs_docstring_gate(self):
        runs = [
            self.run_text(step)
            for step in _steps(self.job("check"))
            if isinstance(step, dict) and isinstance(step.get("run"), str)
        ]
        matching = [
            run
            for run in runs
            if re.search(
                r"scripts/check_docstrings\.py\s+--packages\s+playback_examples(?:\s|$)",
                run,
            )
        ]
        self.assertEqual(len(matching), 1, f"docstring gate not found once: {runs!r}")
        mentions = [run for run in runs if "check_docstrings.py" in run]
        self.assertEqual(len(mentions), 1, f"unexpected check_docstrings invocations: {mentions!r}")

    def test_check_job_diff_guard_gated_on_docs_sync_branch(self):
        check_steps = _steps(self.job("check"))
        diff_steps = [
            step
            for step in check_steps
            if isinstance(step, dict) and "check_docs_diff.py" in _step_text(step)
        ]
        self.assertEqual(len(diff_steps), 1, "expected one diff guard step in check")
        step = diff_steps[0]
        self.assertEqual(
            _expression(step.get("if")), "startsWith(github.head_ref, 'docs-sync/')"
        )
        run = self.run_text(step)
        self.assertRegex(run, r"scripts/check_docs_diff\.py\s+--base\s+\S+")
        self.assertIn("github.event.pull_request.base.sha", run)
        for notify_step in _steps(self.job("notify")):
            self.assertNotIn("check_docs_diff.py", _step_text(notify_step))

    def test_app_token_step_is_gated_on_app_id_and_tolerates_failure(self):
        app = self.single_step_with_uses("notify", APP_TOKEN_REF)
        self.assertEqual(app.get("id"), "app")
        self.assertIs(app.get("continue-on-error"), True)
        self.assertEqual(_expression(app.get("if")), "vars.DOCS_BOT_APP_ID != ''")

    def test_app_token_step_inputs(self):
        app = self.single_step_with_uses("notify", APP_TOKEN_REF)
        with_ = app.get("with")
        self.assertIsInstance(with_, dict, "app token step must set with:")
        self.assertEqual(_expression(with_.get("app-id")), "vars.DOCS_BOT_APP_ID")
        self.assertEqual(
            _expression(with_.get("private-key")), "secrets.DOCS_BOT_PRIVATE_KEY"
        )
        self.assertEqual(with_.get("owner"), "grapine-ai")
        self.assertEqual(with_.get("repositories"), "playback")

    def test_missing_token_step_logs_message_without_dispatch(self):
        matches = [
            step
            for step in _steps(self.job("notify"))
            if isinstance(step, dict)
            and _expression(step.get("if")) == "steps.app.outputs.token == ''"
        ]
        self.assertEqual(len(matches), 1, "expected one missing-token step")
        run = self.run_text(matches[0])
        self.assertIn("echo", run)
        self.assertNotIn("curl", run)
        self.assertNotIn("dispatches", run)
        self.assertNotIn("api.github.com", run)
        self.assertNotIn("exit 1", run)
        lowered = run.lower()
        self.assertTrue(
            any(word in lowered for word in ("docs-sync", "token", "docs_bot_app_id")),
            f"missing-token message is not clear: {run!r}",
        )

    def test_send_step_gated_on_token_present(self):
        matches = [
            step
            for step in _steps(self.job("notify"))
            if isinstance(step, dict)
            and _expression(step.get("if")) == "steps.app.outputs.token != ''"
        ]
        self.assertEqual(len(matches), 1, "expected one token-guarded send step")
        self.assertIn(DISPATCH_URL, _step_text(matches[0]))

    def test_send_step_posts_dispatch_to_product_repository(self):
        run = self.run_text(self.send_step())
        self.assertIn("curl", run)
        self.assertRegex(run, r"(?:-X|--request)\s+POST\b")
        self.assertEqual(run.count(DISPATCH_URL), 1)
        urls = re.findall(r"https?://[^\s\"']+", run)
        self.assertTrue(urls, f"dispatch URL missing from run: {run!r}")
        self.assertEqual(set(urls), {DISPATCH_URL})

    def test_send_step_payload_event_type_and_source(self):
        run = self.run_text(self.send_step())
        self.assertIn("client_payload", run)
        self.assertRegex(run, r"""["']event_type["']\s*:\s*["']docs-sync["']""")
        self.assertRegex(run, r"""["']source["']\s*:\s*["']playback-examples["']""")

    def test_send_step_payload_sha_and_ref_from_github_env(self):
        run = self.run_text(self.send_step())
        self.assertRegex(run, r"""["']sha["']\s*:[^\n]*GITHUB_SHA""")
        self.assertRegex(run, r"""["']ref["']\s*:[^\n]*GITHUB_REF""")

    def test_send_step_uses_bearer_token_from_app_output(self):
        send = self.send_step()
        env_name = self.token_env_name(send)
        run = self.run_text(send)
        self.assertIn(f"Authorization: Bearer ${env_name}", run)

    def test_send_step_sets_api_headers(self):
        run = self.run_text(self.send_step())
        self.assertIn("Accept: application/vnd.github+json", run)
        self.assertIn("Content-Type: application/json", run)

    def test_only_token_guarded_notify_step_dispatches(self):
        jobs = self.document.get("jobs")
        self.assertIsInstance(jobs, dict)
        offenders = []
        for job_name, job in jobs.items():
            for step in _steps(job):
                text = _step_text(step)
                if any(
                    marker in text
                    for marker in ("curl", "dispatches", "api.github.com", "repository_dispatch")
                ):
                    offenders.append((job_name, step))
        self.assertEqual(len(offenders), 1, f"only the notify send step may dispatch: {offenders!r}")
        job_name, step = offenders[0]
        self.assertEqual(job_name, "notify")
        self.assertEqual(_expression(step.get("if")), "steps.app.outputs.token != ''")

    def test_no_other_dispatch_target(self):
        urls: list[str] = []
        for text in _iter_strings(self.document):
            urls.extend(re.findall(r"https?://[^\s\"']+", text))
        self.assertTrue(urls, "workflow must contain the dispatch URL")
        self.assertEqual(set(urls), {DISPATCH_URL}, f"unexpected URLs in workflow: {urls!r}")
        api_urls = [url for url in urls if "api.github.com" in url]
        self.assertEqual(set(api_urls), {DISPATCH_URL})

    def test_private_key_only_referenced_by_app_step(self):
        mentions = []
        jobs = self.document.get("jobs")
        self.assertIsInstance(jobs, dict)
        for job_name, job in jobs.items():
            for step in _steps(job):
                text = _step_text(step)
                if "secrets." in text or "DOCS_BOT_PRIVATE_KEY" in text:
                    mentions.append((job_name, step))
        self.assertEqual(len(mentions), 1, "private key must only be referenced once")
        job_name, step = mentions[0]
        self.assertEqual(job_name, "notify")
        self.assertEqual(step.get("id"), "app")
        with_ = step.get("with")
        self.assertIsInstance(with_, dict)
        self.assertEqual(
            _expression(with_.get("private-key")), "secrets.DOCS_BOT_PRIVATE_KEY"
        )

    def test_output_references_use_only_app_token_output(self):
        outputs: list[str] = []
        for text in _iter_strings(self.document):
            outputs.extend(
                re.findall(r"[A-Za-z0-9_.-]+\.outputs\.[A-Za-z0-9_-]+", text)
            )
        self.assertTrue(outputs, "workflow must reference the app token output")
        self.assertEqual(set(outputs), {"steps.app.outputs.token"})
        self.assertNotIn("github.token", self.text)
        self.assertNotIn("secrets.GITHUB_TOKEN", self.text)

    def test_no_secret_literals_or_old_names(self):
        for needle in ("-----BEGIN", "ghp_", "gho_", "ghs_", "github_pat_", "pb_"):
            self.assertNotIn(needle, self.text)
        serialized = json.dumps(self.document)
        for old in OLD_NAME_NEEDLES:
            self.assertNotIn(old, self.text)
            self.assertNotIn(old, serialized)

    def test_workflow_is_lf_block_style_without_tabs(self):
        self.assertNotIn(b"\r", self.raw_bytes)
        self.assertNotIn(b"\t", self.raw_bytes)
        self.assertFalse(self.text.lstrip().startswith("{"))


if __name__ == "__main__":
    unittest.main()
