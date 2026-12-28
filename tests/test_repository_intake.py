import dataclasses
import stat
import zipfile
from pathlib import Path

import pytest

from app.config import Settings
from app.services.evidence import missing_references
from app.services.planning_workflow import CoderAnalysis
from app.services.repository_intake import (
    RepositoryIntakeError,
    RepositorySnapshot,
    prepare_repository,
    validate_patch_text,
)
from tests.helpers import repository_zip


def _prepare(
    tmp_path: Path,
    archive: bytes,
    settings: Settings,
    issue: str = "",
    name: str = "upload.zip",
) -> RepositorySnapshot:
    archive_path = tmp_path / "upload.zip"
    archive_path.write_bytes(archive)
    return prepare_repository(
        archive_path,
        tmp_path / "repository",
        archive_name=name,
        issue_text=issue,
        constraints_text="",
        settings=settings,
    )


@pytest.mark.parametrize(
    "name",
    [
        "../escape.py",
        "app/../../escape.py",
        "/etc/passwd",
        "C:/Windows/escape.py",
        "app\\..\\..\\escape.py",
        "app/notes.txt:hidden",
        ".. /escape.py",
        "app/trailing.",
    ],
)
def test_unsafe_paths_are_refused(tmp_path: Path, settings: Settings, name: str) -> None:
    with pytest.raises(RepositoryIntakeError, match="unsafe path"):
        _prepare(tmp_path, repository_zip({"README.md": "# Hi", name: "x"}), settings)

    assert not (tmp_path / "repository").exists()
    assert not (tmp_path / "escape.py").exists()


def test_symbolic_links_are_refused(tmp_path: Path, settings: Settings) -> None:
    archive_path = tmp_path / "links.zip"
    link = zipfile.ZipInfo("link")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(link, "/etc/passwd")

    with pytest.raises(RepositoryIntakeError, match="Symbolic links"):
        _prepare(tmp_path, archive_path.read_bytes(), settings)


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({}, "does not contain repository files"),
        ({"a.py": "1", "A.PY": "2"}, "duplicate path"),
        ({"inner.zip": "x"}, "Nested archives"),
        ({"big.txt": "x" * 2_000}, "per-file limit"),
        ({"bomb.txt": "0" * 900}, "suspicious compression"),
        ({f"{number}.py": "x" for number in range(5)}, "too many files"),
        ({"a.txt": "ab" * 400, "b.txt": "cd" * 400}, "too large"),
    ],
)
def test_archives_past_the_limits_are_refused(
    tmp_path: Path, settings: Settings, files: dict[str, str], message: str
) -> None:
    limited = dataclasses.replace(
        settings,
        planning_max_files=4,
        planning_max_file_bytes=1_000,
        planning_extract_max_bytes=1_500,
    )
    archive = repository_zip(files)
    if message == "suspicious compression":
        limited = dataclasses.replace(limited, planning_max_file_bytes=10**7)
        archive = repository_zip({"bomb.txt": "0" * 1_000_000})

    with pytest.raises(RepositoryIntakeError, match=message):
        _prepare(tmp_path, archive, limited)


def test_something_that_is_not_a_zip_is_refused(tmp_path: Path, settings: Settings) -> None:
    with pytest.raises(RepositoryIntakeError, match="valid ZIP"):
        _prepare(tmp_path, b"not a zip", settings)


@pytest.mark.parametrize(
    "files",
    [
        {"README.md": "# Hi", ".env": "TOKEN=abc"},
        {"config.py": "KEY = 'AKIA" + "A1B2" * 4 + "'"},
        {"deploy/key.pem": "-----BEGIN PRIVATE" + " KEY-----"},
    ],
)
def test_repositories_with_secrets_are_refused(
    tmp_path: Path, settings: Settings, files: dict[str, str]
) -> None:
    with pytest.raises(RepositoryIntakeError, match="Potential credentials"):
        _prepare(tmp_path, repository_zip(files), settings)


@pytest.mark.parametrize("name", ["my-app-main.zip", "my-app-main (1).zip"])
def test_the_folder_github_adds_is_left_out(tmp_path: Path, settings: Settings, name: str) -> None:
    archive = repository_zip(
        {"my-app-main/README.md": "# My app", "my-app-main/app/main.py": "print('hi')"}
    )

    snapshot = _prepare(tmp_path, archive, settings, name=name)

    assert snapshot.tree.splitlines() == ["README.md (8 bytes)", "app/main.py (11 bytes)"]
    assert (tmp_path / "repository" / "app" / "main.py").is_file()


def test_a_real_top_folder_is_kept(tmp_path: Path, settings: Settings) -> None:
    snapshot = _prepare(tmp_path, repository_zip({"src/main.py": "1"}), settings)

    assert snapshot.tree == "src/main.py (1 bytes)"


def test_the_models_see_the_files_that_matter(tmp_path: Path, settings: Settings) -> None:
    files = {f"docs/page_{number:02}.md": "Nothing to see." for number in range(30)}
    files |= {
        "README.md": "# Shop",
        "requirements.txt": "fastapi",
        "app/invoices.py": "def total():\n    return 1\n",
        "node_modules/left/index.js": "ignored",
        "logo.png": "\x00binary",
    }

    snapshot = _prepare(tmp_path, repository_zip(files), settings, "The invoices page is wrong")

    context = snapshot.context
    positions = [
        context.index(f"## {name}") for name in ("README.md", "requirements.txt", "app/invoices.py")
    ]
    assert positions == sorted(positions)
    assert "     2:     return 1" in context
    assert "node_modules" not in context
    assert "## logo.png" not in context
    assert context.count("\n## ") == 16


def test_a_long_repository_is_cut_to_fit(tmp_path: Path, settings: Settings) -> None:
    small = dataclasses.replace(settings, planning_context_max_characters=6_000)
    files = {f"module_{number}.py": "value = 1\n" * 400 for number in range(8)}

    snapshot = _prepare(tmp_path, repository_zip(files), small)

    assert snapshot.context.endswith("[context truncated]")
    assert len(snapshot.context) < 6_100


def test_citations_are_checked_against_the_files(tmp_path: Path, settings: Settings) -> None:
    _prepare(tmp_path, repository_zip({"app/main.py": "one\ntwo\nthree\n"}), settings)
    real = {"path": "app/main.py", "reason": "x"}
    analysis = CoderAnalysis(
        summary="x",
        affected_files=[
            {**real, "references": ["app/main.py:1", "app/main.py:2-3", "app/main.py"]},
            {**real, "references": ["app/main.py:4", "app/main.py:0", "app/other.py:1"]},
        ],
        important_symbols=[
            {"name": "x", "path": "../upload.zip", "reason": "x", "references": ["app/main.py:9-1"]}
        ],
        architectural_constraints=[],
        risks=[],
        tests=[],
        questions=[],
    )

    assert missing_references(tmp_path / "repository", analysis) == [
        "app/main.py:4",
        "app/main.py:0",
        "app/other.py:1",
        "../upload.zip",
    ]


@pytest.mark.parametrize(
    "path", ["../../escape.py", ".git/config", "/etc/passwd", "C:/escape.py", "app\\..\\..\\x"]
)
def test_patches_cannot_write_outside_the_repository(path: str) -> None:
    patch = f"diff --git a/app.py b/{path}\n--- a/app.py\n+++ b/{path}\n"

    problems = validate_patch_text(patch)

    assert len([problem for problem in problems if "unsafe path" in problem]) == 1


def test_a_normal_patch_has_no_problems() -> None:
    patch = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-1\n+2\n"
    new_file = "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n"

    assert validate_patch_text(patch) == []
    assert validate_patch_text(new_file) == []
    assert validate_patch_text("just some text") == ["The artifact is not a Git unified diff."]
