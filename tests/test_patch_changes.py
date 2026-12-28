"""Numbering the changes in a patch. A line that's left out here is never reviewed."""

from pathlib import Path

import pytest

from app.services.patch_changes import (
    DamagedPatchError,
    find_changes,
    show_changes,
    split_into_parts,
)
from app.services.repository_intake import show_code_around

PATCH = """\
Subject: a mail header, the way git format-patch writes it
---
diff --git a/queries.sql b/queries.sql
index 1111111..2222222 100644
--- a/queries.sql
+++ b/queries.sql
@@ -1,6 +1,7 @@ SELECT
 first
--- an old comment
+-- a new comment
 third
 fourth
 fifth
-sixth
+6th
+7th
@@ -20,2 +21,3 @@
 twenty
 twenty-one
+the end
\\ No newline at end of file
diff --git a/run.sh b/run.sh
old mode 100644
new mode 100755
diff --git a/old name.txt b/new name.txt
similarity index 100%
rename from old name.txt
rename to new name.txt
diff --git a/notes.txt b/notes.txt
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/notes.txt
@@ -0,0 +1,2 @@
+one
+two
diff --git a/gone.txt b/gone.txt
deleted file mode 100644
index 4444444..0000000
--- a/gone.txt
+++ /dev/null
@@ -1 +0,0 @@
-bye
--\x20
2.51.0
"""


def test_every_change_gets_a_number() -> None:
    changes = find_changes(PATCH)

    assert [(change.number, change.file, change.line, change.code) for change in changes] == [
        (1, "queries.sql", 2, "--- an old comment\n+-- a new comment"),
        (2, "queries.sql", 6, "-sixth\n+6th\n+7th"),
        (3, "queries.sql", 23, "+the end\n\\ No newline at end of file"),
        (4, "run.sh", 0, "old mode 100644\nnew mode 100755"),
        (5, "new name.txt", 0, "rename from old name.txt\nrename to new name.txt"),
        (6, "notes.txt", 1, "+one\n+two"),
        (7, "gone.txt", 0, "-bye"),
    ]


def test_the_reviewer_sees_the_lines_around_a_change() -> None:
    shown = show_changes(find_changes(PATCH)[:2])

    assert (
        shown
        == """\
diff --git a/queries.sql b/queries.sql
@@ -1,6 +1,7 @@ SELECT
 first
[change 1]
--- an old comment
+-- a new comment
 third
 fourth
 fifth
[change 2]
-sixth
+6th
+7th"""
    )


def test_a_file_without_a_git_header_is_not_skipped() -> None:
    hidden = "--- a/hidden.py\n+++ b/hidden.py\n@@ -1 +1 @@\n-safe\n+unsafe\n"

    assert [change.file for change in find_changes(PATCH + hidden)][-1] == "hidden.py"
    assert [change.file for change in find_changes(hidden + PATCH)][0] == "hidden.py"


def test_unusual_file_names_are_read_correctly() -> None:
    name = r"caf\303\251 \"menu\".txt"
    patch = (
        f'diff --git "a/{name}" "b/{name}"\n--- "a/{name}"\n+++ "b/{name}"\n@@ -1 +1 @@\n-1\n+2\n'
    )

    (change,) = find_changes(patch)

    assert change.file == change.old_file == 'café "menu".txt'


@pytest.mark.parametrize(
    "header",
    ["@@ -1,2 +1,2 @@", "@@ -1,2 +1,4 @@", "@@ -1,1 +1,2 @@", "@@ -1,3 +1,3 @@", "@@ greet @@"],
)
def test_wrong_line_counts_are_noticed(header: str) -> None:
    # Git leaves out lines that aren't counted, so nobody would test or review them.
    patch = f"diff --git a/a.py b/a.py\n{header}\n one\n-two\n+2\n+three\n"

    with pytest.raises(DamagedPatchError, match="damaged"):
        find_changes(patch)
    assert len(find_changes(patch.replace(header, "@@ -1,2 +1,3 @@"))) == 1


def test_long_changes_are_cut_up_without_losing_anything() -> None:
    lines = [f"+line {number}" for number in range(100)] + ["+" + "x" * 10_000]
    patch = f"diff --git a/a.js b/a.js\n@@ -0,0 +1,{len(lines)} @@\n" + "\n".join(lines)

    changes = find_changes(patch)

    assert [change.line for change in changes] == [1, 41, 81, 101, 101, 101]
    assert "".join(change.code for change in changes).replace("\n", "") == "".join(lines)


def test_a_long_patch_is_split_between_files() -> None:
    patch = "".join(
        f"diff --git a/{name} b/{name}\n@@ -0,0 +1,300 @@\n" + f"+{name}\n" * 300 for name in "abc"
    )

    by_size = split_into_parts(find_changes(patch), most_changes=100, most_characters=1_500)
    by_number = split_into_parts(find_changes(patch), most_changes=10, most_characters=100_000)

    for parts in (by_size, by_number):
        assert [{change.file for change in part} for part in parts] == [{"a"}, {"b"}, {"c"}]


def test_a_part_never_has_too_many_changes() -> None:
    patch = "diff --git a/a b/a\n@@ -0,0 +1,300 @@\n" + "+a\n" * 300

    parts = split_into_parts(find_changes(patch), most_changes=3, most_characters=100_000)

    assert [len(part) for part in parts] == [3, 3, 2]


def test_the_reviewer_sees_the_old_files(tmp_path: Path) -> None:
    (tmp_path / "queries.sql").write_text("".join(f"line {number}\n" for number in range(1, 400)))
    (tmp_path / "gone.txt").write_text("bye\n")
    changes = find_changes(PATCH)

    everything = show_code_around(tmp_path, changes, changes, maximum_characters=40_000)
    less = show_code_around(tmp_path, changes, changes, maximum_characters=1_500)
    first_part = show_code_around(tmp_path, changes[:1], changes, maximum_characters=40_000)

    assert everything.startswith("## queries.sql\n     1: line 1\n-    2: line 2\n     3: line 3\n")
    assert "   399: line 399\n" in everything
    assert everything.endswith("## gone.txt\n-    1: bye\n     2: ")
    assert "    42: line 42\n\n## gone.txt" in less
    assert "line 43" not in less
    # Another part of the patch removes this line.
    assert "\n-    6: line 6\n" in first_part
    assert "gone.txt" not in first_part


def test_only_uploaded_files_are_shown(tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_text("outside the repository")
    repository = tmp_path / "repository"
    repository.mkdir()
    patch = "--- a/../secret.txt\n+++ b/../secret.txt\n@@ -1 +1 @@\n-a\n+b\n"

    changes = find_changes(patch)

    assert show_code_around(repository, changes, changes, maximum_characters=1_000) == ""
