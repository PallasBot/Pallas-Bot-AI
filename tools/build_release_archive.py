"""Build a self-contained deployment archive from a checked-out release commit."""

import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

VERSION = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
COMMIT = re.compile(r"[0-9a-f]{40}")
METADATA = ".pallas-ai-release.json"
MANIFEST = "release-manifest.json"
EXCLUDED_COMPONENTS = {
    ".git",
    ".github",
    "tests",
    "__pycache__",
    ".venv",
    "node_modules",
    "logs",
    "data",
    ".env",
    ".pallas-media-redis",
}
WEIGHT_SUFFIXES = {
    ".bin",
    ".ckpt",
    ".gguf",
    ".h5",
    ".model",
    ".onnx",
    ".pdparams",
    ".pkl",
    ".pt",
    ".pth",
    ".safetensors",
    ".tflite",
}
ALLOWED_DOTENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
STATIC_RESOURCES = {"resource/media-assets-manifest.json", "resource/sing/registry.yaml"}
WINDOWS_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", re.IGNORECASE)
WINDOWS_INVALID = re.compile(r'[<>:"\\|?*\x00-\x1f]')


@dataclass(frozen=True)
class SourceFile:
    checkout: Path
    blob: str
    mode: int


def git(checkout: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "--no-replace-objects", "-C", str(checkout), *args])


def path_parts(name: str) -> list[str]:
    parts = name.split("/")
    for part in parts:
        if (
            not part
            or part.endswith((".", " "))
            or WINDOWS_INVALID.search(part)
            or WINDOWS_RESERVED.fullmatch(part.partition(".")[0])
        ):
            raise ValueError(f"Unsafe release path: {name!r}")
    return parts


def excluded(name: str) -> bool:
    lower = name.lower()
    parts = lower.split("/")
    return (
        bool(EXCLUDED_COMPONENTS.intersection(parts))
        or any(part.startswith(".env.") and part not in ALLOWED_DOTENV_TEMPLATES for part in parts)
        or PurePosixPath(lower).suffix in WEIGHT_SUFFIXES | {".pyc", ".pyo"}
        or (lower.startswith("resource/") and name not in STATIC_RESOURCES)
    )


def declared_submodules(checkout: Path, commit: str) -> set[str]:
    config = git(checkout, "config", "--no-includes", "--null", "--blob", f"{commit}:.gitmodules", "--list")
    paths = set()
    for entry in config.decode("utf-8").split("\0"):
        key, _, value = entry.partition("\n")
        if key.startswith("submodule.") and key.endswith(".path"):
            path_parts(value)
            if value in paths:
                raise ValueError(f"Duplicate submodule path: {value}")
            paths.add(value)
    return paths


def verify_submodule(parent: Path, relative: str, name: str, commit: str) -> Path:
    checkout = parent / relative
    if checkout.resolve() != checkout:
        raise ValueError(f"Unsafe submodule checkout path (symlink): {name}")
    if not (checkout / ".git").exists() or not any(entry.name != ".git" for entry in checkout.iterdir()):
        raise ValueError(f"Missing or empty submodule: {name}; run git submodule update --init --recursive")
    if Path(git(checkout, "rev-parse", "--show-toplevel").decode().rstrip("\n")).resolve() != checkout:
        raise ValueError(f"Invalid submodule checkout: {name}")
    actual = git(checkout, "rev-parse", "HEAD").decode("ascii").strip()
    if actual != commit:
        raise ValueError(f"Wrong submodule commit for {name}: expected {commit}, found {actual}")
    return checkout


def collect_sources(
    checkout: Path,
    commit: str,
    prefix: str,
    files: dict[str, SourceFile],
    submodules: dict[str, str],
) -> None:
    entries = git(checkout, "ls-tree", "-rz", "--full-tree", commit).decode("utf-8").split("\0")
    links: dict[str, str] = {}
    has_gitmodules = False
    for entry in filter(None, entries):
        header, relative = entry.split("\t", 1)
        mode, _, object_id = header.split()
        name = prefix + relative
        path_parts(name)
        if mode == "120000":
            raise ValueError(f"Unsupported symlink in release source: {name}")
        if mode == "160000":
            links[relative] = object_id
        elif not excluded(name):
            if mode not in {"100644", "100755"}:
                raise ValueError(f"Unsupported release member: {name}")
            if name == METADATA:
                raise ValueError(f"Reserved release path: {name}")
            files[name] = SourceFile(checkout, object_id, int(mode[-3:], 8))
        has_gitmodules |= relative == ".gitmodules"

    declarations = declared_submodules(checkout, commit) if has_gitmodules else set()
    if declarations != links.keys():
        differences = ", ".join(sorted(declarations.symmetric_difference(links)))
        raise ValueError(f"Declared submodule paths must match Git links: {prefix}{differences}")
    for relative, gitlink in links.items():
        name = prefix + relative
        if excluded(name):
            raise ValueError(f"Submodule uses an excluded release path: {name}")
        child = verify_submodule(checkout, relative, name, gitlink)
        submodules[name] = gitlink
        collect_sources(child, gitlink, f"{name}/", files, submodules)


def verify_member_names(names: set[str]) -> None:
    paths: dict[str, str] = {}
    for name in sorted(names):
        parts = name.split("/")
        for depth in range(1, len(parts) + 1):
            path = "/".join(parts[:depth])
            if paths.setdefault(path.casefold(), path) != path or (depth < len(parts) and path in names):
                raise ValueError(f"Conflicting release paths: {name}")


def add_file(bundle: tarfile.TarFile, name: str, content: bytes, mode: int) -> None:
    member = tarfile.TarInfo(name)
    member.size = len(content)
    member.mode = mode
    bundle.addfile(member, io.BytesIO(content))


def write_archive(target: Path, prefix: str, files: dict[str, SourceFile], metadata: bytes) -> None:
    with target.open("wb") as stream, gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as bundle:
            directory = tarfile.TarInfo(prefix)
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o755
            bundle.addfile(directory)
            for name in sorted(files.keys() | {METADATA}):
                if name == METADATA:
                    add_file(bundle, f"{prefix}/{name}", metadata, 0o444)
                else:
                    source = files[name]
                    add_file(
                        bundle, f"{prefix}/{name}", git(source.checkout, "cat-file", "blob", source.blob), source.mode
                    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_release(checkout: Path, version: str, commit: str, output: Path) -> None:
    if git(checkout, "rev-parse", "HEAD").decode("ascii").strip() != commit:
        raise ValueError("--commit must match the checked-out HEAD")
    files: dict[str, SourceFile] = {}
    submodules: dict[str, str] = {}
    collect_sources(checkout, commit, "", files, submodules)
    verify_member_names(files.keys() | {METADATA})

    manifest_path = checkout / MANIFEST
    if MANIFEST not in files or manifest_path.is_symlink():
        raise ValueError(f"A regular {MANIFEST} is required")
    manifest = manifest_path.read_bytes()
    if manifest != git(checkout, "cat-file", "blob", files[MANIFEST].blob):
        raise ValueError(f"The checked-out {MANIFEST} differs from {commit}")

    prefix = f"pallas-bot-ai-{version}"
    metadata = {"schema_version": 1, "tag": version, "commit": commit, "submodules": submodules}
    metadata_bytes = (json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode("utf-8")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        archive = Path(temp) / f"{prefix}.tar.gz"
        checksums = Path(temp) / "SHA256SUMS.txt"
        write_archive(archive, prefix, files, metadata_bytes)
        digests = {archive.name: sha256_file(archive), MANIFEST: hashlib.sha256(manifest).hexdigest()}
        checksums.write_bytes("".join(f"{digests[name]}  {name}\n" for name in sorted(digests)).encode("ascii"))
        archive.replace(output / archive.name)
        checksums.replace(output / checksums.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()
    commit = args.commit.lower()
    if not VERSION.fullmatch(args.version) or not COMMIT.fullmatch(commit):
        parser.error("expected --version vX.Y.Z and --commit with 40 hexadecimal characters")
    try:
        build_release(Path.cwd(), args.version, commit, args.output_dir)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Release archive build failed: {error}\n")


if __name__ == "__main__":
    main()
