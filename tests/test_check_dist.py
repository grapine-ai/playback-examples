"""Tests for scripts/check_dist.py using synthetic wheel and sdist archives."""
from __future__ import annotations

import contextlib
import io
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from scripts import check_dist

MAX_FILE_BYTES = 1_048_576
OLD_PKG_SEGMENT = "agent" + "_" + "playback"
OLD_DIST_SEGMENT = "agent" + "-" + "playback"


def _metadata(
    *,
    name: str = "playback-examples",
    version: str = "0.2.0",
    license_expression: str | None = "Apache-2.0",
    requires_python: str | None = ">=3.10",
    requires_dist: tuple[str, ...] = ("playback>=0.2.0",),
) -> str:
    lines = [
        "Metadata-Version: 2.4",
        f"Name: {name}",
        f"Version: {version}",
    ]
    if license_expression is not None:
        lines.append(f"License-Expression: {license_expression}")
    if requires_python is not None:
        lines.append(f"Requires-Python: {requires_python}")
    for dependency in requires_dist:
        lines.append(f"Requires-Dist: {dependency}")
    return "\n".join(lines) + "\n"


def _wheel(
    directory: Path,
    *,
    metadata: str | None = None,
    extra_files: dict[str, bytes] | None = None,
    include_pkg_init: bool = True,
    include_metadata: bool = True,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    wheel_path = directory / "playback_examples-0.2.0-py3-none-any.whl"
    dist_info = "playback_examples-0.2.0.dist-info"
    with zipfile.ZipFile(wheel_path, "w") as archive:
        if include_pkg_init:
            archive.writestr("playback_examples/__init__.py", b"")
        if include_metadata:
            archive.writestr(
                f"{dist_info}/METADATA",
                metadata if metadata is not None else _metadata(),
            )
        archive.writestr(
            f"{dist_info}/WHEEL",
            b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{dist_info}/RECORD", b"")
        for name, content in (extra_files or {}).items():
            archive.writestr(name, content)
    return wheel_path


def _sdist(
    directory: Path,
    *,
    extra_files: dict[str, bytes] | None = None,
    include_license: bool = True,
    include_notice: bool = True,
    second_root: bool = False,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    sdist_path = directory / "playback-examples-0.2.0.tar.gz"
    root = "playback-examples-0.2.0"
    entries: dict[str, bytes] = {
        f"{root}/pyproject.toml": (
            b'[project]\nname = "playback-examples"\nversion = "0.2.0"\n'
        ),
        f"{root}/playback_examples/__init__.py": b"",
    }
    if include_license:
        entries[f"{root}/LICENSE"] = b"Apache License 2.0\n"
    if include_notice:
        entries[f"{root}/NOTICE"] = b"Playback notice\n"
    for name, content in (extra_files or {}).items():
        entries[f"{root}/{name}"] = content
    if second_root:
        entries["unexpected/extra.txt"] = b"extra\n"
    with tarfile.open(sdist_path, "w:gz") as archive:
        for name, content in entries.items():
            member_info = tarfile.TarInfo(name=name)
            member_info.size = len(content)
            archive.addfile(member_info, io.BytesIO(content))
    return sdist_path


class CheckDistTest(unittest.TestCase):
    def test_valid_dist_passes(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory)
            sdist = _sdist(directory)

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertEqual(problems, [])

    def test_env_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(
                directory,
                extra_files={"playback_examples/.env": b"SECRET=1\n"},
            )
            sdist = _sdist(directory)

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(any(".env" in problem for problem in problems), problems)

    def test_sdist_forbidden_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory)
            sdist = _sdist(directory, extra_files={"local.db": b"sqlite"})

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(any("local.db" in problem for problem in problems), problems)

    def test_old_name_in_path_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(
                directory,
                extra_files={f"playback_examples/{OLD_PKG_SEGMENT}.py": b""},
            )
            sdist = _sdist(
                directory,
                extra_files={f"{OLD_DIST_SEGMENT}/README.md": b"old"},
            )

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(
                any(OLD_PKG_SEGMENT in problem for problem in problems), problems
            )
            self.assertTrue(
                any(OLD_DIST_SEGMENT in problem for problem in problems), problems
            )

    def test_python_upper_cap_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(
                directory,
                metadata=_metadata(requires_python=">=3.10,<3.14"),
            )
            sdist = _sdist(directory)

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(
                any(
                    "Requires-Python" in problem or ">=3.10" in problem
                    for problem in problems
                ),
                problems,
            )

    def test_python_wrong_floor_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory, metadata=_metadata(requires_python=">=3.11"))
            sdist = _sdist(directory)

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(
                any("Requires-Python" in problem for problem in problems), problems
            )

    def test_missing_playback_dependency_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory, metadata=_metadata(requires_dist=()))
            sdist = _sdist(directory)

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(
                any(
                    "Requires-Dist" in problem or "playback" in problem
                    for problem in problems
                ),
                problems,
            )

    def test_wrong_dependency_name_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(
                directory,
                metadata=_metadata(requires_dist=("playback-connector>=0.2.0",)),
            )
            sdist = _sdist(directory)

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(
                any("Requires-Dist" in problem for problem in problems), problems
            )

    def test_unexpected_wheel_top_level_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory, extra_files={"tests/helper.py": b""})
            sdist = _sdist(directory)

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(any("tests" in problem for problem in problems), problems)

    def test_package_must_be_allowed_top(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory)
            sdist = _sdist(directory)

            problems = check_dist.check(
                str(wheel), str(sdist), "playback-connector"
            )
            self.assertTrue(problems)

    def test_missing_license_or_notice_in_sdist_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory)

            no_license_dir = directory / "no_license"
            sdist_no_license = _sdist(no_license_dir, include_license=False)
            problems_license = check_dist.check(
                str(wheel), str(sdist_no_license), "playback-examples"
            )
            self.assertTrue(
                any("LICENSE" in problem for problem in problems_license),
                problems_license,
            )

            no_notice_dir = directory / "no_notice"
            sdist_no_notice = _sdist(no_notice_dir, include_notice=False)
            problems_notice = check_dist.check(
                str(wheel), str(sdist_no_notice), "playback-examples"
            )
            self.assertTrue(
                any("NOTICE" in problem for problem in problems_notice),
                problems_notice,
            )

    def test_multiple_sdist_roots_fail(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory)
            sdist = _sdist(directory, second_root=True)

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(
                any(
                    "root" in problem.lower() or "top-level" in problem.lower()
                    for problem in problems
                ),
                problems,
            )

    def test_wrong_license_expression_fails(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory, metadata=_metadata(license_expression="MIT"))
            sdist = _sdist(directory)

            problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(
                any(
                    "License-Expression" in problem or "Apache-2.0" in problem
                    for problem in problems
                ),
                problems,
            )

    def test_file_size_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            at_limit_minus_one = b"a" * (MAX_FILE_BYTES - 1)
            at_limit = b"a" * MAX_FILE_BYTES

            # At limit - 1 (1,048,575 bytes): passes in both wheel and sdist.
            ok_dir = directory / "ok"
            wheel_ok = _wheel(
                ok_dir,
                extra_files={"playback_examples/blob.bin": at_limit_minus_one},
            )
            sdist_ok = _sdist(ok_dir, extra_files={"blob.bin": at_limit_minus_one})
            self.assertEqual(
                check_dist.check(str(wheel_ok), str(sdist_ok), "playback-examples"), []
            )

            # At limit (1,048,576 bytes): fails in wheel.
            wheel_fail_dir = directory / "wheel_fail"
            wheel_big = _wheel(
                wheel_fail_dir,
                extra_files={"playback_examples/big.bin": at_limit},
            )
            sdist_small = _sdist(wheel_fail_dir)
            problems_wheel = check_dist.check(
                str(wheel_big), str(sdist_small), "playback-examples"
            )
            self.assertTrue(
                any("big.bin" in problem for problem in problems_wheel),
                problems_wheel,
            )

            # At limit (1,048,576 bytes): fails in sdist.
            sdist_fail_dir = directory / "sdist_fail"
            wheel_small = _wheel(sdist_fail_dir)
            sdist_big = _sdist(sdist_fail_dir, extra_files={"big.bin": at_limit})
            problems_sdist = check_dist.check(
                str(wheel_small), str(sdist_big), "playback-examples"
            )
            self.assertTrue(
                any("big.bin" in problem for problem in problems_sdist),
                problems_sdist,
            )

    def test_twine_failure_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory)
            sdist = _sdist(directory)
            failed = subprocess.CompletedProcess(
                args=["twine", "check"],
                returncode=1,
                stdout="",
                stderr="invalid description",
            )
            with mock.patch("shutil.which", return_value="twine"), mock.patch(
                "subprocess.run", return_value=failed
            ):
                problems = check_dist.check(str(wheel), str(sdist), "playback-examples")
            self.assertTrue(
                any("twine check failed" in problem for problem in problems), problems
            )

    def test_cli_twine_skipped_and_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(directory)
            sdist = _sdist(directory)
            output = io.StringIO()
            with mock.patch("shutil.which", return_value=None):
                with contextlib.redirect_stdout(output):
                    returncode = check_dist.main(
                        [
                            "--wheel",
                            str(wheel),
                            "--sdist",
                            str(sdist),
                            "--package",
                            "playback-examples",
                        ]
                    )
            text = output.getvalue()
            self.assertEqual(returncode, 0)
            self.assertIn("twine check skipped", text)
            self.assertIn("OK", text)

    def test_cli_bad_dist_exits_one(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace)
            wheel = _wheel(
                directory,
                extra_files={"playback_examples/.env": b"SECRET=1\n"},
            )
            sdist = _sdist(directory)
            output = io.StringIO()
            with mock.patch("shutil.which", return_value=None):
                with contextlib.redirect_stdout(output):
                    returncode = check_dist.main(
                        [
                            "--wheel",
                            str(wheel),
                            "--sdist",
                            str(sdist),
                            "--package",
                            "playback-examples",
                        ]
                    )
            self.assertEqual(returncode, 1)
            self.assertIn(".env", output.getvalue())


if __name__ == "__main__":
    unittest.main()
