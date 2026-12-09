"""Reconstruct the measured RC14/Axum benchmark fixture from the Bessemer checkout."""

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def restore(repository, destination):
    here = Path(__file__).resolve().parent
    manifest = json.loads((here / "fixture-manifest.json").read_text())
    patch = here / "benchmark-source.patch"
    if digest(patch) != manifest["patch_sha256"]:
        raise ValueError("Benchmark patch SHA-256 differs from the manifest")
    if destination.exists():
        raise FileExistsError(f"Choose a fresh harness directory: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        root = Path(scratch) / "fixture"
        root.mkdir()
        for name, entry in manifest["files"].items():
            if not entry["in_base"]:
                continue
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            ref = manifest["base_commit"]
            path.write_bytes(
                subprocess.check_output(
                    ["git", "-C", repository, "show", f"{ref}:{name}"]
                )
            )
            listing = subprocess.check_output(
                ["git", "-C", repository, "ls-tree", ref, "--", name]
            )
            path.chmod(0o755 if listing.startswith(b"100755 ") else 0o644)
        # Apply outside the checkout, even when the destination is inside a repository.
        subprocess.run(["git", "apply", "--no-index", str(patch)], cwd=root, check=True)
        for name, entry in manifest["files"].items():
            path = root / name
            if (
                digest(path) != entry["sha256"]
                or os.access(path, os.X_OK) != entry["executable"]
            ):
                raise ValueError(f"Fixture hash or executable mode differs for {name}")
        root.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "repository", type=Path, help="Bessemer checkout with the base commit"
    )
    parser.add_argument(
        "destination", type=Path, help="New benchmark harness directory"
    )
    args = parser.parse_args()
    restore(args.repository.resolve(), args.destination.resolve())
