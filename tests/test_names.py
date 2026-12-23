"""Guard: no git-tracked file may still mention the retired package name.

The needles are assembled from fragments at runtime so this file never carries
the retired spellings itself once it becomes a tracked file.
"""
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
# Spec 02 release files intentionally carry the retired name; the shared docstring
# gate is a byte-identical copy from the product repository (spec 20).
EXCLUDED_PATHS = {"CHANGELOG.md", "scripts/check_dist.py", "scripts/check_docstrings.py"}
EXCLUDED_PREFIXES = ("release/placeholders/",)


def old_name_needles():
    """Build the retired name forms from fragments so this source never spells them out."""
    stem = "agent"
    return tuple(
        (stem + separator + "playback").encode("utf-8")
        for separator in ("_", "-")
    )


def tracked_paths():
    """Return repo-relative tracked paths from git; raise RuntimeError if git fails."""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(f"could not run git ls-files in {REPO_ROOT}: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-files failed with exit code {proc.returncode}: {detail}")
    return [
        Path(raw.decode("utf-8", errors="surrogateescape"))
        for raw in proc.stdout.split(b"\0")
        if raw
    ]


class NamesTest(unittest.TestCase):
    def test_no_old_names(self):
        try:
            paths = tracked_paths()
        except RuntimeError as exc:
            self.fail(str(exc))
        needles = old_name_needles()
        hits = []
        for relative in paths:
            posix = relative.as_posix()
            if posix in EXCLUDED_PATHS or posix.startswith(EXCLUDED_PREFIXES):
                continue
            content = (REPO_ROOT / relative).read_bytes()
            for number, line in enumerate(content.split(b"\n"), start=1):
                if any(needle in line for needle in needles):
                    text = line.rstrip(b"\r").decode("utf-8", errors="replace").strip()
                    hits.append(f"{relative.as_posix()}:{number}: {text[:200]}")
        if hits:
            self.fail(
                "tracked files still mention the retired package name:\n" + "\n".join(hits)
            )


if __name__ == "__main__":
    unittest.main()
