"""Reject a release ref that disagrees with the declared Python package version."""

import os
from pathlib import Path
import sys
import tomllib


def main() -> int:
    try:
        with Path("pyproject.toml").open("rb") as metadata:
            version = tomllib.load(metadata)["project"]["version"]
    except (OSError, ValueError, KeyError, TypeError):
        print("Cannot read the package version from pyproject.toml.", file=sys.stderr)
        return 1

    if not isinstance(version, str) or not version or any(c.isspace() for c in version):
        print("Invalid package version in pyproject.toml.", file=sys.stderr)
        return 1

    if os.environ.get("HYDRALAB_RELEASE_TAG") != f"v{version}":
        print("Release tag must match v followed by the package version.", file=sys.stderr)
        return 1
    print("Release tag matches the package version.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
