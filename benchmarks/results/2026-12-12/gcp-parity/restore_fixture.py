"""Reconstruct the four-way GCP fixture and its exact candidate source archive."""

import argparse
import gzip
import hashlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ARCHIVE = "benchmarks/compare/candidate.tar.gz"


def checked(data, expected, name):
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"SHA-256 differs for {name}")
    return data


def blobs(repository, ref, names):
    """Read recorded Git objects together, independent of the working tree."""
    queries = "".join(f"{ref}:{name}\n" for name in names).encode()
    result = subprocess.check_output(
        ["git", "-C", repository, "cat-file", "--batch"], input=queries
    )
    stream = io.BytesIO(result)
    for name in names:
        header = stream.readline().split()
        if len(header) != 3 or header[1] != b"blob":
            raise ValueError(f"Missing Git blob {ref}:{name}")
        data = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise ValueError(f"Incomplete Git blob {ref}:{name}")
        yield name, data


def add_member(archive, name, data):
    # The measured sources use mode 0644, uid/gid 0 and timestamp zero.
    entry = tarfile.TarInfo(name)
    entry.size = len(data)
    archive.addfile(entry, io.BytesIO(data))


def build_candidate(repository, manifest, destination):
    path = HERE / "candidate-inputs.sha256"
    inputs = checked(path.read_bytes(), manifest["candidate_inputs_sha256"], path.name)
    names = {}
    for line in inputs.decode().splitlines():
        digest, name = line.split("  ", 1)
        names[name] = digest
    files = blobs(repository, manifest["candidate_commit"], names)
    with (
        destination.open("xb") as output,
        gzip.GzipFile(
            filename="candidate.tar",
            mode="wb",
            fileobj=output,
            mtime=0,
            compresslevel=9,
        ) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for name, data in files:
            add_member(archive, name, checked(data, names[name], name))
        add_member(archive, "inputs.sha256", inputs)


def reconstruct(repository, root, manifest):
    patch = HERE / "benchmark-source.patch"
    checked(patch.read_bytes(), manifest["patch_sha256"], patch.name)
    files = manifest["files"]
    base = [name for name, entry in files.items() if entry["in_base"]]
    for name in files:
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"Invalid fixture path {name}")
    for name, data in blobs(repository, manifest["base_commit"], base):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o755 if files[name]["executable"] else 0o644)
    # Keep Git from discovering a checkout above the temporary directory.
    subprocess.run(
        ["git", "apply", "--no-index", str(patch)],
        cwd=root,
        env=os.environ | {"GIT_CEILING_DIRECTORIES": str(root.parent)},
        check=True,
    )
    build_candidate(repository, manifest, root / ARCHIVE)
    restored = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    if restored != files.keys():
        raise ValueError("Restored files differ from the measured fixture")
    for name, entry in files.items():
        path = root / name
        checked(path.read_bytes(), entry["sha256"], name)
        if bool(path.stat().st_mode & 0o111) != entry["executable"]:
            raise ValueError(f"Executable mode differs for {name}")
    inventory = HERE / "published-wheel-inventory.json"
    verified = root / "offline-wheel-validation/verified.json"
    verified.parent.mkdir()
    verified.write_bytes(
        checked(
            inventory.read_bytes(),
            manifest["published_wheel_inventory_sha256"],
            inventory.name,
        )
    )


def restore(repository, destination):
    manifest = json.loads((HERE / "fixture-manifest.json").read_bytes())
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Choose a fresh harness directory: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        root = Path(scratch) / "fixture"
        root.mkdir()
        reconstruct(repository, root, manifest)
        root.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "repository", type=Path, help="Checkout with both recorded commits"
    )
    parser.add_argument(
        "destination", type=Path, help="New benchmark harness directory"
    )
    args = parser.parse_args()
    restore(args.repository.resolve(), args.destination.absolute())
