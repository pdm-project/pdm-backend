from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import pytest

from pdm.backend import (
    build_wheel,
    prepare_metadata_for_build_editable,
    prepare_metadata_for_build_wheel,
)
from pdm.backend._vendor.packaging.version import Version
from pdm.backend.exceptions import PDMWarning
from pdm.backend.hooks.version import scm as scm_module
from pdm.backend.hooks.version.scm import (
    SCMVersion,
    default_version_formatter,
    get_version_from_scm,
)

# Copied from https://semver.org/
# fmt: off
_SEMVER_REGEX = re.compile(
    r"^(?P<major>0|[1-9]\d*)"
    r"\.(?P<minor>0|[1-9]\d*)"
    r"\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<prerelease>(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
      r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+(?P<buildmetadata>[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)
# fmt: on


def increment_patch(version: str) -> str:
    m = _SEMVER_REGEX.match(version)
    assert m is not None, "Version provided doesn't match semver regex"

    result = [m["major"], ".", m["minor"], ".", str(int(m["patch"]) + 1)]
    if "prerelease" in m.groups():
        result.append("-")
        result.append(m["prerelease"])

    if "buildmetadata" in m.groups():
        result.append("+")
        result.append(m["buildmetadata"])

    return "".join(result)


def compare_version(
    version: SCMVersion,
    main_version: str,
    distance: int | None = None,
    dirty: bool = False,
    node: str | None = None,
) -> None:
    assert (version.version, version.distance, version.dirty, version.node) == (
        Version(main_version),
        distance,
        dirty,
        node,
    )


class Scm(ABC):
    """Common interface for different source code management solutions"""

    __slots__ = (
        "_cmd",
        "_cwd",
    )

    def __init__(self, cmd: Path, cwd: Path) -> None:
        """Creates a new Scm

        Args:
            cmd: The base command to use for the scm
            cwd: The working directory to use when running these commands
        """
        self._cmd = cmd
        self._cwd = cwd

        self._init()

    def run(self, *args: str | Path):
        result = subprocess.run(
            [self._cmd, *args],
            capture_output=True,
            encoding="utf-8",
            check=True,
            cwd=self._cwd,
        )
        return result.stdout

    @abstractmethod
    def _init(self):
        """Initializes the SCM system in the provided directory"""
        ...

    @abstractmethod
    def commit(self, commit_message: str, files: list[Path]):
        """Creates a commit

        Args:
            commit_message: The message to store for the commit
            files: The files to include when creating the commit
        """
        ...

    @abstractmethod
    def tag(self, name: str):
        """Create a tag

        Args:
            name: The name for the provided tag
        """
        ...

    @property
    @abstractmethod
    def current_hash(self) -> str: ...


class GitScm(Scm):
    def __init__(self, cmd: Path, cwd: Path) -> None:
        super().__init__(cmd, cwd)
        self.run("config", "commit.gpgsign", "false")

    def _init(self):
        self.run("init")

    def commit(self, commit_message: str, files: list[Path]):
        self.run("add", *files)
        self.run("commit", "-m", commit_message)

    def tag(self, name: str):
        self.run("tag", "-am", "some tag", name)

    @property
    def current_hash(self) -> str:
        return (
            "g"
            + self.run("-c", "core.abbrev=auto", "rev-parse", "--short", "HEAD").strip()
        )


class HgScm(Scm):
    def _init(self):
        self.run("init")

    def commit(self, commit_message: str, files: list[Path]):
        self.run("add", *files)
        self.run("commit", "-m", commit_message, *files)

    def tag(self, name: str):
        self.run("tag", name)

    @property
    def current_hash(self) -> str:
        return self.run("id", "-i").strip().rstrip("+")


@pytest.fixture
def scm_dir() -> Iterable:
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


@pytest.fixture
def git(scm_dir: Path) -> GitScm:
    git = shutil.which("git")
    if git is None:
        pytest.skip("Cannot find git in path")

    scm = GitScm(Path(git), scm_dir)

    return scm


@pytest.fixture
def hg(scm_dir: Path) -> HgScm:
    hg = shutil.which("hg")
    if hg is None:
        pytest.skip("Cannot find hg in path")

    scm = HgScm(Path(hg), scm_dir)

    return scm


@pytest.fixture(params=["git", "hg"])
def scm(request: pytest.FixtureRequest, scm_dir: Path) -> Scm:
    scm = cast(Scm, request.getfixturevalue(request.param))

    file_path = scm_dir / "test.txt"
    with open(file_path, "w") as f:
        f.write("a\n")

    scm.commit("Add a", [file_path])

    return scm


def test__get_version_from_scm__returns_tag_if_method_unspecified(
    scm_dir: Path, scm: Scm
):
    expected_tag = "0.2.52"
    scm.tag(expected_tag)

    version = get_version_from_scm(scm_dir)

    assert version is not None
    compare_version(version, expected_tag, node=scm.current_hash)


def test__get_version_from_scm__adds_details_if_project_is_dirty(
    scm_dir: Path, scm: Scm
):
    expected_tag = "0.2.52"
    file_path = scm_dir / "some_file.txt"

    with open(file_path, "w") as f:
        f.write("having fun\n")
    scm.commit("some commit", [file_path])
    scm.tag(expected_tag)
    with open(file_path, "a") as f:
        f.write("having fun 2\n")

    version = get_version_from_scm(scm_dir)

    assert version is not None
    compare_version(version, expected_tag, dirty=True, node=scm.current_hash)


def test__get_version_from_scm__returns_version_if_tag_has_v(scm_dir: Path, scm: Scm):
    expected_tag = "0.2.52"
    scm.tag(f"v{expected_tag}")

    version = get_version_from_scm(scm_dir)

    assert version is not None
    compare_version(version, expected_tag, node=scm.current_hash)


def test__get_version_from_scm__returns_default_if_tag_cannot_be_parsed(
    scm_dir: Path, scm: Scm
):
    scm.tag("some-tag-without-numbers")

    version = get_version_from_scm(scm_dir)

    assert version is not None
    compare_version(version, "0.0", distance=1, node=scm.current_hash)


def test__get_version_from_scm__tag_regex(scm_dir: Path, scm: Scm):
    expected_version = "7.2.9"
    tag_regex = "foo/bar-v(?P<version>.*)"
    scm.tag(f"foo/bar-v{expected_version}")

    version = get_version_from_scm(scm_dir, tag_regex=tag_regex)

    assert version is not None
    compare_version(version, expected_version, node=scm.current_hash)


def test__get_version_from_scm__hg_branch_with_hyphen(scm_dir: Path, hg: HgScm):
    hg.run("branch", "feature-x")
    file_path = scm_dir / "test.txt"
    file_path.write_text("a\n", encoding="utf-8")
    hg.commit("Add a", [file_path])
    hg.tag("0.2.52")

    version = get_version_from_scm(scm_dir)

    assert version is not None
    compare_version(version, "0.2.52", node=hg.current_hash)
    assert version.branch == "feature-x"


@pytest.mark.parametrize("index", [0, 1])
def test__get_version_from_scm__selects_by_tag_filter_on_same_commit(
    scm_dir: Path, scm: Scm, index: int
):
    expected_versions = ["4.8.2", "2.4.9"]
    tag_regex = r"tag-\d/(?P<version>.*)"
    for i, version in enumerate(expected_versions):
        scm.tag(f"tag-{i}/v{version}")

    version = get_version_from_scm(
        scm_dir, tag_regex=tag_regex, tag_filter=f"tag-{index}/v*"
    )

    assert version is not None
    compare_version(version, expected_versions[index], node=scm.current_hash)


@pytest.mark.parametrize("index", [0, 1])
def test__get_version_from_scm__selects_by_tag_filter_on_different_commits(
    scm_dir: Path, scm: Scm, index: int
):
    expected_versions = ["4.8.2", "2.4.9"]
    tag_regex = r"tag-\d/(?P<version>.*)"
    for i, version in enumerate(expected_versions):
        file_path = scm_dir / "test_{i}.txt"
        with open(file_path, "w") as f:
            f.write(f"Testing {i}\n")
        scm.commit(f"Add {i}", [file_path])
        scm.tag(f"tag-{i}/v{version}")

    file_path = scm_dir / "test_end.txt"
    with open(file_path, "w") as f:
        f.write("Testing end\n")
    scm.commit("Add end", [file_path])

    version = get_version_from_scm(
        scm_dir, tag_regex=tag_regex, tag_filter=f"tag-{index}/v*"
    )

    num_patches = len(expected_versions) - index
    compare_version(
        version, expected_versions[index], num_patches, node=scm.current_hash
    )


@pytest.mark.parametrize(
    "distance,expected", [(None, "1.0.0"), (1, "1.0.1.dev1+g1234567")]
)
def test_default_version_formatter_distance(distance: int | None, expected: str):
    version = SCMVersion(Version("1.0.0"), distance, False, "g1234567", branch="main")
    assert default_version_formatter(version) == expected


TODAY = datetime.now(timezone.utc).strftime("%Y%m%d")


@pytest.mark.parametrize(
    "distance,expected",
    [(None, f"1.0.0+d{TODAY}"), (1, f"1.0.1.dev1+g1234567.d{TODAY}")],
)
def test_default_version_formatter_dirty(distance: int | None, expected: str):
    version = SCMVersion(Version("1.0.0"), distance, True, "g1234567", branch="main")
    assert default_version_formatter(version) == expected


@pytest.fixture(params=["native", "msys"])
def git_path_style(request, monkeypatch, scm_dir):
    """Emulate only Git's MSYS path spelling; all subprocesses remain real."""
    monkeypatch.delenv("PDM_BUILD_SCM_VERSION", raising=False)
    if request.param == "msys":
        original_call = scm_module._subprocess_call

        def subprocess_call(cmd, cwd=None, extra_env=None):
            ret, out, err = original_call(cmd, cwd, extra_env)
            if (
                not ret
                and not isinstance(cmd, str)
                and list(cmd[1:]) == ["rev-parse", "--show-toplevel"]
            ):
                out = f"/home/msys/{scm_dir.name}"
            return ret, out, err

        monkeypatch.setattr(scm_module, "_subprocess_call", subprocess_call)
    return request.param


@pytest.mark.parametrize("directory", ["root", "nested", "symlink"])
@pytest.mark.parametrize("state", ["tagged", "untagged", "distance", "dirty"])
def test_git_version_uses_native_working_directory(
    scm_dir, git, git_path_style, tmp_path, directory, state
):
    tracked = scm_dir / "tracked.txt"
    tracked.write_text("initial\n")
    git.commit("initial", [tracked])
    if state != "untagged":
        git.tag("1.2.3")
    if state in ("distance", "dirty"):
        tracked.write_text("changed\n")
    if state == "distance":
        git.commit("second", [tracked])

    nested = scm_dir / "project with spaces" / "nested"
    nested.mkdir(parents=True)
    root = scm_dir if directory == "root" else nested
    if directory == "symlink":
        alias = tmp_path / "project-link"
        try:
            alias.symlink_to(nested, target_is_directory=True)
        except OSError:
            pytest.skip("Creating directory symlinks is not supported")
        root = alias

    version = get_version_from_scm(root)

    assert version is not None
    compare_version(
        version,
        "0.0" if state == "untagged" else "1.2.3",
        1 if state in ("untagged", "distance") else None,
        state == "dirty",
        git.current_hash,
    )
    assert version.branch == git.run("symbolic-ref", "--short", "HEAD").strip()


@pytest.mark.parametrize(
    "prepare_metadata",
    [prepare_metadata_for_build_wheel, prepare_metadata_for_build_editable],
)
def test_metadata_with_msys_git(
    scm_dir, git, git_path_style, tmp_path, monkeypatch, prepare_metadata
):
    project = scm_dir / "project with spaces"
    project.mkdir()
    pyproject = project / "pyproject.toml"
    pyproject.write_text(
        '[build-system]\nrequires = ["pdm-backend"]\nbuild-backend = "pdm.backend"\n'
        '[project]\nname = "msys-repro"\ndynamic = ["version"]\n'
        '[tool.pdm.version]\nsource = "scm"\n'
        '[tool.pdm.build]\nincludes = ["demo.py"]\n'
    )
    module = project / "demo.py"
    module.write_text("answer = 42\n")
    git.commit("project", [pyproject, module])
    git.tag("1.2.3")
    monkeypatch.chdir(project)
    metadata_dir = tmp_path / "metadata"
    metadata_dir.mkdir()

    name = prepare_metadata(str(metadata_dir))

    assert "Version: 1.2.3\n" in (metadata_dir / name / "METADATA").read_text()


@pytest.mark.parametrize("nested", [False, True])
def test_shallow_git_native_working_directory(
    scm_dir, git, git_path_style, tmp_path, nested
):
    tracked = scm_dir / "tracked.txt"
    tracked.write_text("initial\n")
    git.commit("initial", [tracked])
    git.tag("1.2.3")
    clone = tmp_path / "shallow clone"
    git.run("clone", "--depth=1", scm_dir.as_uri(), clone)
    root = clone
    if nested:
        root = clone / "nested"
        root.mkdir()

    if git_path_style == "native":
        with pytest.warns(UserWarning, match="is shallow"):
            version = get_version_from_scm(root)
    else:
        version = get_version_from_scm(root)

    assert version is not None
    compare_version(version, "1.2.3", node=git.current_hash)


@pytest.mark.parametrize("bare", [False, True])
def test_non_worktree_is_not_a_git_version(git_path_style, tmp_path, bare):
    if bare:
        subprocess.run(
            ["git", "init", "--bare", str(tmp_path)], check=True, capture_output=True
        )

    assert (
        scm_module.git_parse_version(
            tmp_path, scm_module.Config(scm_module.DEFAULT_TAG_REGEX, None)
        )
        is None
    )


@pytest.fixture
def tagged_archive(git, scm_dir, tmp_path, monkeypatch):
    monkeypatch.delenv("PDM_BUILD_SCM_VERSION", raising=False)
    attributes = scm_dir / ".gitattributes"
    archival = scm_dir / ".git_archival.txt"
    project = scm_dir / "pyproject.toml"
    module = scm_dir / "archive_demo.py"
    attributes.write_text(".git_archival.txt export-subst\n", encoding="utf-8")
    archival.write_text("node: $Format:%H$\nref-names: $Format:%D$\n", encoding="utf-8")
    project.write_text(
        '[project]\nname = "archive-demo"\ndynamic = ["version"]\n'
        'requires-python = ">=3.9"\n'
        '[tool.pdm.version]\nsource = "scm"\n',
        encoding="utf-8",
    )
    module.write_text('"""Demo package."""\n', encoding="utf-8")
    git.commit("release project", [attributes, archival, project, module])
    git.tag("v1.2.3")
    archive = tmp_path / "release.zip"
    git.run("archive", "--format=zip", f"--output={archive}", "v1.2.3")
    exported = tmp_path / "exported"
    with ZipFile(archive) as zf:
        zf.extractall(exported)
    return exported


def test_git_archive_version(tagged_archive, scm_dir, tmp_path, monkeypatch):
    expected = "archive_demo-1.2.3.dist-info"
    monkeypatch.chdir(scm_dir)
    assert prepare_metadata_for_build_wheel(str(tmp_path / "checkout")) == expected

    monkeypatch.chdir(tagged_archive)
    assert not (tagged_archive / ".git").exists()
    assert prepare_metadata_for_build_wheel(str(tmp_path / "archive")) == expected

    wheel = build_wheel(str(tmp_path / "archive"))
    assert wheel == "archive_demo-1.2.3-py3-none-any.whl"
    with ZipFile(tmp_path / "archive" / wheel) as zf:
        assert b"Version: 1.2.3\n" in zf.read(f"{expected}/METADATA")


def test_git_archive_version_precedence(tagged_archive, tmp_path, monkeypatch):
    monkeypatch.chdir(tagged_archive)
    monkeypatch.setenv("PDM_BUILD_SCM_VERSION", "2.0")
    assert (
        prepare_metadata_for_build_wheel(str(tmp_path)) == "archive_demo-2.0.dist-info"
    )


@pytest.mark.parametrize(
    "metadata",
    [
        "node: $Format:%H$\nref-names: $Format:%D$\n",
        "node: not-a-hash\nref-names: tag: 1.2\n",
        "node: " + "a" * 40 + "\nref-names: main\n",
        "node: " + "a" * 40 + "\nref-names: tag: 1.2, tag: 1.3\n",
        "node: " + "a" * 40 + "\nref-names: tag: 1.2-bad\n",
        "node: " + "a" * 40 + "\nref-names: tag: 1.2\nref-names: tag: 1.3\n",
    ],
)
def test_unusable_git_archive_retains_configured_fallback(
    tagged_archive, tmp_path, monkeypatch, metadata
):
    monkeypatch.chdir(tagged_archive)
    (tagged_archive / ".git_archival.txt").write_text(metadata, encoding="utf-8")
    with (tagged_archive / "pyproject.toml").open("a", encoding="utf-8") as f:
        f.write('fallback_version = "0.5"\n')
    with pytest.warns(PDMWarning, match="use fallback_version"):
        assert (
            prepare_metadata_for_build_wheel(str(tmp_path))
            == "archive_demo-0.5.dist-info"
        )


def test_git_archive_tags_honor_scm_configuration(tagged_archive):
    (tagged_archive / ".git_archival.txt").write_text(
        "node: " + "a" * 40 + "\nref-names: tag: v1.2.3, tag: package/2.0\n",
        encoding="utf-8",
    )
    version = get_version_from_scm(
        tagged_archive, tag_filter="package/*", tag_regex=r"^package/(?P<version>.*)$"
    )
    assert version == SCMVersion(Version("2.0"), None, False, "gaaaaaaa", None)


def test_git_archive_does_not_infer_a_version_after_release(
    tagged_archive, git, scm_dir, tmp_path
):
    module = scm_dir / "archive_demo.py"
    module.write_text('"""Updated after release."""\n', encoding="utf-8")
    git.commit("a commit after the release", [module])
    archive = tmp_path / "unreleased.zip"
    git.run("archive", "--format=zip", f"--output={archive}", "HEAD")
    exported = tmp_path / "unreleased"
    with ZipFile(archive) as zf:
        zf.extractall(exported)
    assert get_version_from_scm(exported) is None
