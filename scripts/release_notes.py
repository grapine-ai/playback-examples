"""Print the changelog section for one release, and refuse a tag that does not match the package."""
import re
import sys


def main(tag: str) -> int:
    version = tag.removeprefix("v")
    project = open("pyproject.toml", encoding="utf-8").read()
    declared = re.search(r'^version\s*=\s*"([^"]+)"', project, re.M)
    if not declared or declared.group(1) != version:
        print(f"Tag {tag} does not match the version in pyproject.toml", file=sys.stderr)
        return 1
    parts = re.split(r"^## +", open("CHANGELOG.md", encoding="utf-8").read(), flags=re.M)[1:]
    sections = {head.strip(): body.strip() for head, _, body in (p.partition("\n") for p in parts)}
    if any(head.strip("[]").lower() == "unreleased" and body for head, body in sections.items()):
        print("CHANGELOG.md still has Unreleased entries: move them under the version", file=sys.stderr)
        return 1
    for head, body in sections.items():
        if head.split()[0].strip("[]") == version and body:
            print(body)
            return 0
    print(f"CHANGELOG.md has no section for {version}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
