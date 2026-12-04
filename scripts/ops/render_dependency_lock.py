"""Render hash-locked wheels from an explicit pip --dry-run --report resolution.

Prints only; review and commit the output. No installation, credentials or trading.
All wheels for each pinned release allow the same lock on Windows/Linux Python 3.12.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.request import urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    report = json.loads(args.report.read_text(encoding="utf-8"))
    print("# Generated from a reviewed pip resolution; Python 3.12. Do not loosen pins.")
    print("# Install with --require-hashes --only-binary=:all:. No source builds.")
    for item in sorted(report["install"], key=lambda x: x["metadata"]["name"].lower()):
        name = item["metadata"]["name"].lower().replace("_", "-")
        version = item["metadata"]["version"]
        with urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=30) as response:
            metadata = json.load(response)
        hashes = sorted({f["digests"]["sha256"] for f in metadata["urls"]
                         if f["filename"].endswith(".whl") and not f["yanked"]})
        if not hashes:
            raise ValueError("no unyanked wheels: " + name)
        print(name + "==" + version + " \\")
        for index, digest in enumerate(hashes):
            print("    --hash=sha256:" + digest + (" \\" if index < len(hashes)-1 else ""))


if __name__ == "__main__":
    main()
