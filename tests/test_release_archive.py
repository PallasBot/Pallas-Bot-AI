import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

import app.version as app_version

REPO = Path(__file__).resolve().parents[1]
BUILDER = REPO / "tools/build_release_archive.py"
VERSION = "v4.2.0"
PREFIX = f"pallas-bot-ai-{VERSION}"
SUBMODULE = Path("app/workers/sing/example")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", *args],
        text=True,
    ).strip()


def snapshot(repo: Path) -> str:
    git(repo, "add", "--all", "--force")
    tree = git(repo, "write-tree")
    sha = git(repo, "commit-tree", tree, "-m", "Fixture")
    git(repo, "update-ref", "HEAD", sha)
    return sha


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, str, str]:
    root = tmp_path / "source"
    root.mkdir()
    for name, body in {
        ".env.example": b"EXAMPLE=yes\n",
        "app/main.py": b"release = True\n",
        "resource/media-assets-manifest.json": b'{"manifest_version":1}\n',
        "resource/sing/registry.yaml": b"voices: {}\n",
        "release-manifest.json": (REPO / "release-manifest.json").read_bytes(),
        ".github/workflows/ci.yml": b"private",
        "tests/test_old.py": b"test",
        ".env": b"local configuration",
        ".env.local": b"local secret",
        ".env.dev": b"dev secret",
        "app/weights.model": b"tracked model",
        "app/__pycache__/main.pyc": b"bytecode",
        "app/main.pyc": b"bytecode",
        ".venv/bin/python": b"runtime",
        "node_modules/lib.js": b"dependency",
        "logs/app.log": b"log",
        "data/local.txt": b"data",
        ".pallas-media-redis/redis.conf": b"redis",
        "resource/sing/models/pretrain/model.pth": b"weights",
        "resource/tts/model.bin": b"weights",
        "resource/music/downloaded.txt": b"runtime download",
    }.items():
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(body)

    module = tmp_path / "module"
    module.mkdir()
    git(module, "init", "-q")
    (module / "infer.py").write_text("release = True\n", encoding="utf-8")
    (module / "model.pth").write_bytes(b"tracked weights")
    sub_sha = snapshot(module)
    git(root, "init", "-q")
    git(root, "-c", "protocol.file.allow=always", "submodule", "add", str(module), SUBMODULE.as_posix())
    return root, snapshot(root), sub_sha


def build(root: Path, sha: str, output: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(BUILDER), "--version", VERSION, "--commit", sha, "--output-dir", str(output)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


def test_build_release_archive(checkout: tuple[Path, str, str], tmp_path: Path) -> None:
    root, sha, sub_sha = checkout
    output = tmp_path / "artifacts"
    (root / "app/main.py").write_bytes(b"local change")
    (root / "app/untracked.py").write_bytes(b"local file")

    result = build(root, sha, output)
    assert result.returncode == 0, result.stderr
    archive = output / f"{PREFIX}.tar.gz"
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        assert members[0].name == PREFIX
        assert members[0].isdir()
        assert [item.name for item in members] == sorted(item.name for item in members)
        assert bundle.getmember(f"{PREFIX}/.pallas-ai-release.json").mode == 0o444
        files = {
            item.name.removeprefix(f"{PREFIX}/"): bundle.extractfile(item).read() for item in members if item.isfile()
        }
    metadata = json.loads(files.pop(".pallas-ai-release.json"))
    assert metadata == {
        "schema_version": 1,
        "tag": VERSION,
        "commit": sha,
        "submodules": {SUBMODULE.as_posix(): sub_sha},
    }
    assert files == {
        ".env.example": b"EXAMPLE=yes\n",
        ".gitmodules": (root / ".gitmodules").read_bytes(),
        "app/main.py": b"release = True\n",
        f"{SUBMODULE.as_posix()}/infer.py": b"release = True\n",
        "release-manifest.json": (root / "release-manifest.json").read_bytes(),
        "resource/media-assets-manifest.json": b'{"manifest_version":1}\n',
        "resource/sing/registry.yaml": b"voices: {}\n",
    }
    targets = {archive.name: archive, "release-manifest.json": root / "release-manifest.json"}
    expected = "".join(
        f"{hashlib.sha256(targets[name].read_bytes()).hexdigest()}  {name}\n" for name in sorted(targets)
    )
    assert (output / "SHA256SUMS.txt").read_bytes() == expected.encode("ascii")
    repeat = tmp_path / "repeat"
    result = build(root, sha.upper(), repeat)
    assert result.returncode == 0, result.stderr
    assert (repeat / archive.name).read_bytes() == archive.read_bytes()


def test_rejects_missing_submodule(checkout: tuple[Path, str, str], tmp_path: Path) -> None:
    root, sha, _ = checkout
    shutil.rmtree(root / SUBMODULE)
    (root / SUBMODULE).mkdir()
    output = tmp_path / "artifacts"
    result = build(root, sha, output)
    assert result.returncode != 0
    assert "submodule" in result.stderr
    assert SUBMODULE.as_posix() in result.stderr
    assert not output.exists()


def test_rejects_outside_symlink(checkout: tuple[Path, str, str], tmp_path: Path) -> None:
    root, _, _ = checkout
    outside = tmp_path / "outside"
    outside.write_text("private", encoding="utf-8")
    (root / "app/link").symlink_to(outside)
    output = tmp_path / "artifacts"
    result = build(root, snapshot(root), output)
    assert result.returncode != 0
    assert "symlink" in result.stderr
    assert "app/link" in result.stderr
    assert not output.exists()


def test_rejects_submodule_at_unexpected_commit(checkout: tuple[Path, str, str], tmp_path: Path) -> None:
    root, sha, _ = checkout
    (root / SUBMODULE / "infer.py").write_bytes(b"wrong release")
    snapshot(root / SUBMODULE)
    output = tmp_path / "artifacts"
    result = build(root, sha, output)
    assert result.returncode != 0
    assert "submodule" in result.stderr
    assert SUBMODULE.as_posix() in result.stderr
    assert not output.exists()


def test_build_includes_nested_submodule(checkout: tuple[Path, str, str], tmp_path: Path) -> None:
    root, _, _ = checkout
    nested = tmp_path / "nested"
    nested.mkdir()
    git(nested, "init", "-q")
    (nested / "source.py").write_bytes(b"nested source")
    nested_sha = snapshot(nested)
    module = root / SUBMODULE
    git(module, "-c", "protocol.file.allow=always", "submodule", "add", str(nested), "vendor/nested")
    module_sha = snapshot(module)
    sha = snapshot(root)

    output = tmp_path / "artifacts"
    result = build(root, sha, output)
    assert result.returncode == 0, result.stderr
    nested_path = f"{SUBMODULE.as_posix()}/vendor/nested"
    with tarfile.open(output / f"{PREFIX}.tar.gz", "r:gz") as bundle:
        metadata = json.load(bundle.extractfile(f"{PREFIX}/.pallas-ai-release.json"))
        assert metadata["submodules"] == {SUBMODULE.as_posix(): module_sha, nested_path: nested_sha}
        assert bundle.extractfile(f"{PREFIX}/{nested_path}/source.py").read() == b"nested source"


def test_rejects_modified_compatibility_manifest(checkout: tuple[Path, str, str], tmp_path: Path) -> None:
    root, sha, _ = checkout
    (root / "release-manifest.json").write_bytes(b"{}\n")
    output = tmp_path / "artifacts"
    result = build(root, sha, output)
    assert result.returncode != 0
    assert "release-manifest.json differs" in result.stderr
    assert not output.exists()


def test_release_workflow_uploads_archive_and_checksums() -> None:
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load((REPO / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["create-release"]["steps"]
    checkout_step = next(step for step in steps if step.get("uses") == "actions/checkout@v4")
    assert checkout_step["with"] == {"fetch-depth": 0}
    tag_step = next(step for step in steps if step.get("id") == "get_version")
    verify_tag, update_submodule = "tools/release_tag.py", "git submodule update --init --recursive"
    assert tag_step["run"].index(verify_tag) < tag_step["run"].index(update_submodule)
    release_step = next(step for step in steps if step.get("uses") == "softprops/action-gh-release@v2")
    build_step = next(step for step in steps if "--output-dir dist" in step.get("run", ""))
    assert "build_release_archive.py" in build_step["run"]
    assert '--version "${VERSION}" --commit "${COMMIT}"' in build_step["run"]
    assert steps.index(build_step) < steps.index(release_step)
    assert release_step["with"]["files"].splitlines() == [
        "release-manifest.json",
        "dist/pallas-bot-ai-${{ steps.get_version.outputs.version }}.tar.gz",
        "dist/SHA256SUMS.txt",
    ]


def test_archive_release_version_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    receipt = tmp_path / ".pallas-ai-release.json"
    receipt.write_text(json.dumps({"schema_version": 1, "tag": "v4.2.0", "commit": "a" * 40}), encoding="utf-8")
    monkeypatch.delenv("PALLAS_AI_VERSION", raising=False)
    monkeypatch.setattr(app_version, "_RELEASE_RECEIPT", receipt)
    monkeypatch.setattr(app_version, "version", lambda _name: "0.0.0.dev0")
    assert app_version.package_version() == "4.2.0"
