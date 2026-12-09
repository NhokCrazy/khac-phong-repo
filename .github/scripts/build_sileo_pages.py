#!/usr/bin/env python3
"""Build the existing Sileo site's compact GitHub Pages artifact."""

import argparse
import bz2
import gzip
import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from functools import cmp_to_key
from pathlib import Path
from urllib.parse import quote


REPOSITORY = "NhokCrazy/khac-phong-repo"
INDEXES = ("Packages", "Packages.gz", "Packages.bz2")
DIGESTS = (("MD5Sum", "md5"), ("SHA256", "sha256"), ("SHA512", "sha512"))
LOCAL_VERSIONS_PER_GROUP = 2
ARTIFACT_MAX_BYTES = 100_000_000
PACKAGE_PATH = re.compile(r"(?:\./)?(debs/[A-Za-z0-9][A-Za-z0-9_.+~-]*\.deb)")
DEB_REFERENCE = re.compile(rb"(?:\./)?(debs/[A-Za-z0-9][A-Za-z0-9_.+~-]*\.deb)")
COMMIT = re.compile(r"[a-f0-9]{40}")


@dataclass(frozen=True)
class Package:
    lines: tuple[str, ...]
    name: str
    version: str
    architecture: str
    path: str
    size: int
    sha256: str

    def with_filename(self, filename: str) -> str:
        return "\n".join(
            f"Filename: {filename}" if line.startswith("Filename:") else line
            for line in self.lines
        )


def package_rows(data: bytes) -> list[Package]:
    rows = []
    names = set()
    for paragraph in re.split(r"\n{2,}", data.decode("utf-8").strip("\n")):
        lines = tuple(paragraph.split("\n"))
        fields = {}
        for line in lines:
            if line.startswith((" ", "\t")):
                continue
            field = re.fullmatch(r"([A-Za-z0-9-]+):[ \t]*(.*)", line)
            if not field or field[1] in fields:
                raise ValueError("Malformed package index field")
            fields[field[1]] = field[2]
        required = ("Package", "Version", "Architecture", "Filename", "Size", "SHA256")
        if any(not fields.get(name) for name in required):
            raise ValueError("Missing package metadata")
        path = PACKAGE_PATH.fullmatch(fields["Filename"])
        size = fields["Size"]
        sha256 = fields["SHA256"]
        if not path or not re.fullmatch(r"[1-9][0-9]*", size) or not re.fullmatch(r"[a-f0-9]{64}", sha256):
            raise ValueError(f"Invalid package path, size, or checksum: {fields['Filename']}")
        if path[1] in names:
            raise ValueError(f"Duplicate package archive: {path[1]}")
        version_parts(fields["Version"])
        names.add(path[1])
        rows.append(Package(lines, fields["Package"], fields["Version"], fields["Architecture"], path[1], int(size), sha256))
    return rows


def version_parts(version: str) -> tuple[int, str, str]:
    epoch, separator, rest = version.partition(":")
    if not separator:
        epoch, rest = "0", epoch
    if not re.fullmatch(r"[0-9]+", epoch) or not re.fullmatch(r"[0-9][0-9A-Za-z.+~-]*", rest):
        raise ValueError(f"Unsupported Debian version: {version}")
    upstream, hyphen, revision = rest.rpartition("-")
    if not hyphen:
        return int(epoch), rest, "0"
    if not upstream or not re.fullmatch(r"[0-9A-Za-z.+~]+", revision):
        raise ValueError(f"Unsupported Debian revision: {version}")
    return int(epoch), upstream, revision


def order(char: str) -> int:
    if char == "~":
        return -1
    if not char or char.isdigit():
        return 0
    return ord(char) if char.isalpha() else ord(char) + 256


def compare_parts(left: str, right: str) -> int:
    # Debian compares nondigit stretches first, then numeric stretches as integers.
    while left or right:
        while (left and not left[0].isdigit()) or (right and not right[0].isdigit()):
            a, b = left[:1], right[:1]
            difference = order(a) - order(b)
            if difference:
                return difference
            if a and not a.isdigit():
                left = left[1:]
            if b and not b.isdigit():
                right = right[1:]
        a = re.match(r"[0-9]*", left)[0]
        b = re.match(r"[0-9]*", right)[0]
        left, right = left[len(a):], right[len(b):]
        a, b = a.lstrip("0"), b.lstrip("0")
        if len(a) != len(b):
            return len(a) - len(b)
        if a != b:
            return 1 if a > b else -1
    return 0


def compare_versions(left: str, right: str) -> int:
    a, b = version_parts(left), version_parts(right)
    return a[0] - b[0] or compare_parts(a[1], b[1]) or compare_parts(a[2], b[2])


def selected_local_paths(packages: list[Package]) -> set[str]:
    groups = {}
    for package in packages:
        groups.setdefault((package.name, package.architecture), []).append(package)

    def by_version(left: Package, right: Package) -> int:
        return compare_versions(left.version, right.version)

    paths = set()
    for group in groups.values():
        newest = sorted(group, key=cmp_to_key(by_version), reverse=True)[:LOCAL_VERSIONS_PER_GROUP]
        paths.update(package.path for package in newest)
    return paths


def tracked_files(source: Path, commit: str, repository: str) -> set[str]:
    if repository.casefold() != REPOSITORY.casefold() or not COMMIT.fullmatch(commit):
        raise ValueError("Invalid publishing repository or commit")

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", "-C", str(source), *args], timeout=30)
    if git("rev-parse", "HEAD").decode().strip() != commit:
        raise ValueError("Checkout does not match the publishing commit")
    expected_remote = "https://github.com/" + REPOSITORY.casefold()
    remote = git("remote", "get-url", "origin").decode().strip().casefold()
    if remote.removesuffix(".git") != expected_remote:
        raise ValueError("Checkout does not match the publishing repository")
    paths = set()
    for entry in git("ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, kind, _ = metadata.split(b" ")
        path = name.decode("utf-8")
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError(f"Unsupported Git entry: {path}")
        paths.add(path)
    return paths


def regular_file(source: Path, name: str) -> Path:
    path = source.joinpath(*name.split("/"))
    if not path.is_file() or path.resolve() != path:
        raise ValueError(f"Expected regular repository file: {name}")
    return path


def hashes(data: dict[str, bytes]) -> str:
    rows = []
    for field, algorithm in DIGESTS:
        rows.append(f"{field}:")
        for name, contents in data.items():
            digest = hashlib.new(algorithm, contents).hexdigest()
            rows.append(f" {digest} {len(contents)} {name}")
    return "\n".join(rows) + "\n"


def release_headers(release: bytes, indexes: dict[str, bytes]) -> str:
    original = release.decode("utf-8")
    first = re.search(r"(?m)^MD5Sum:\n", original)
    if first is None or original[first.start():] != hashes(indexes):
        raise ValueError("Original index checksums do not match Release")
    return original[:first.start()]


def checksum(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def build(source: Path, output: Path, commit: str, repository: str) -> dict[str, int | str]:
    source, output = source.resolve(), output.resolve()
    if output.exists() or output.is_relative_to(source):
        raise ValueError("Use a fresh output directory outside the source checkout")
    paths = tracked_files(source, commit, repository)
    if not set(INDEXES + ("Release",)).issubset(paths) or {"InRelease", "Release.gpg"} & paths:
        raise ValueError("Expected the existing unsigned APT index format")
    indexes = {name: regular_file(source, name).read_bytes() for name in INDEXES}
    if gzip.decompress(indexes["Packages.gz"]) != indexes["Packages"] or bz2.decompress(indexes["Packages.bz2"]) != indexes["Packages"]:
        raise ValueError("Original plain and compressed indexes disagree")
    headers = release_headers(regular_file(source, "Release").read_bytes(), indexes)
    packages = package_rows(indexes["Packages"])
    local = selected_local_paths(packages)

    static_paths = {
        name for name in paths
        if not name.endswith(".deb") and not name.startswith(".github/")
        and name not in INDEXES + ("Release", ".gitattributes", ".gitignore", ".gitmodules")
    }
    for name in sorted(static_paths):
        if Path(name).suffix.lower() not in (".html", ".htm", ".json", ".md"):
            continue
        # Preserve direct archive URLs that are intentionally linked by the landing page.
        for reference in DEB_REFERENCE.findall(regular_file(source, name).read_bytes()):
            linked = reference.decode("ascii")
            if linked in paths:
                local.add(linked)

    for package in packages:
        if package.path not in paths:
            raise ValueError(f"Missing tracked archive: {package.path}")
        archive = regular_file(source, package.path)
        if archive.stat().st_size != package.size or checksum(archive) != package.sha256:
            raise ValueError(f"Archive does not match Packages: {package.path}")

    raw = f"https://raw.githubusercontent.com/{REPOSITORY}/{commit}/"
    rendered = "\n\n".join(
        row.with_filename(row.path if row.path in local else raw + quote(row.path, safe="/"))
        for row in packages
    )
    text = (rendered + "\n").encode("utf-8")
    published = {"Packages": text, "Packages.gz": gzip.compress(text, mtime=0), "Packages.bz2": bz2.compress(text)}
    published["Release"] = (headers + hashes(published)).encode("utf-8")
    output_bytes = sum(regular_file(source, name).stat().st_size for name in static_paths | local)
    output_bytes += sum(len(data) for data in published.values())
    if output_bytes > ARTIFACT_MAX_BYTES:
        raise ValueError(f"Compact Pages output exceeds {ARTIFACT_MAX_BYTES} bytes: {output_bytes}")

    output.mkdir(parents=True)
    for name, data in published.items():
        (output / name).write_bytes(data)
    for name in sorted(static_paths | local):
        destination = output / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(regular_file(source, name), destination)
    return {"commit": commit, "packages": len(packages), "local_archives": len(local), "bytes": output_bytes}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--repo", required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.source, args.output, args.commit, args.repo), sort_keys=True))


if __name__ == "__main__":
    main()
