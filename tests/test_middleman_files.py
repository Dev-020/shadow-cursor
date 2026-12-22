"""
#063 MM5a step 1: `src/middleman/files.py`, the middle-man's `list_files` and `search_files`
(brief decisions 9 to 13). Pure functions over a `ReadAccess`, run here on small temp trees.

What these tests pin is that the tools never show more than the read rules allow: a denied file, a
denied folder and what is under it, a file an ignore pattern matches (including one created after the
access was built), a link, `.git`; every spelling of a refused path (case, trailing dot or space,
`..`, the 8.3 name, a path through a link, a device or network path, a relative path, a sibling
folder); and that a result which left something out says only `hidden`. Then the tools' own limits:
depth, caps, the size and binary rules, the time budget (an injected clock).
Everything runs on temp folders; nothing under the real `%LOCALAPPDATA%` or home is read.
Run: python -m pytest tests/test_middleman_files.py
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.middleman import files
from src.middleman.access import IGNORE_FILE_NAME, ReadAccess, build_read_access
from src.middleman.files import Refused, list_files, read_file, search_files
from src.middleman.tools import InvalidArguments

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows path forms")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fake home folder (and an app data folder beside it), so no check sees the real ones."""
    user = tmp_path / "users" / "dev"
    user.mkdir(parents=True)
    local = user / "AppData" / "Local"
    (local / "ShadowCursor" / "engines").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    return user


def touch(base: Path, rel: str, text="x") -> Path:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8", newline="")
    return path


def make_access(*roots) -> ReadAccess:
    return build_read_access(SimpleNamespace(read_roots=tuple(str(r) for r in roots)), SimpleNamespace(target_repo=None))


def make_symlink(link: Path, target: Path):
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("this platform or account can't create symlinks")


def make_junction(link: Path, target: Path):
    if os.name != "nt":
        pytest.skip("junctions are a Windows feature")
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    if result.returncode != 0:
        pytest.skip("can't create a junction here")


def pretend_links(monkeypatch, *names):
    """Entries the walk is told are links, so the walk's side holds where this account can't make real
    symlinks (the access tests do the same)."""
    real = files._is_link
    monkeypatch.setattr(files, "_is_link", lambda entry: entry.name in names or real(entry))


def real(path: Path) -> Path:
    return Path(os.path.realpath(path))


@pytest.fixture
def repo(home, tmp_path):
    """A small repository with secrets, an ignore file and a sibling folder that begins with its name."""
    root = real(tmp_path) / "work" / "repo"
    touch(root, "README.md", "hello\nWorld\n")
    touch(root, "src/app.py", "print('hi')\n# TODO: fix\n")
    touch(root, "src/util.py", "def helper():\n    return 1\n")
    touch(root, "docs/guide.md", "The guide.\n")
    touch(root, "docs/deep/a/b/c/d/e.txt", "deep\n")
    touch(root, ".env", "API_KEY=SECRET_ENV_VALUE\n")
    touch(root, ".git/config", "[core]\nSECRET_GIT_VALUE\n")
    touch(root, "secrets/key.txt", "SECRET_FOLDER_VALUE\n")
    touch(root, "secrets/inner/more.txt", "SECRET_INNER_VALUE\n")
    touch(root, "cert.pem", "SECRET_PEM_VALUE\n")
    touch(root, IGNORE_FILE_NAME, "secrets/\nprivate.txt\nbuild/\n")
    touch(root, "private.txt", "SECRET_PRIVATE_VALUE\n")
    touch(root.parent, "repo-private/notes.txt", "SECRET_SIBLING_VALUE\n")
    return root


@pytest.fixture
def access(repo):
    return make_access(repo)


def rels(result, root: Path):
    """The listed entries as paths relative to the root, with `/`, in the order returned."""
    return [Path(item["path"]).relative_to(root).as_posix() for item in result["entries"]]


def match_rels(result, root: Path):
    return [(Path(item["path"]).relative_to(root).as_posix(), item["line"]) for item in result["matches"]]


SECRET_NAMES = (".env", ".git", "secrets", "cert.pem", "private.txt", "SECRET_")


def assert_shows_no_secret(result):
    """No name or content of anything the rules deny, anywhere in the result."""
    text = json.dumps(result)
    for secret in SECRET_NAMES:
        assert secret not in text, secret


# ---- listing ------------------------------------------------------------------------------------------


@pytest.mark.medium
def test_a_listing_has_the_folder_the_entries_and_the_flags(repo, access):
    result = list_files(access, str(repo))
    assert set(result) == {"folder", "entries", "truncated", "hidden"}
    assert result["folder"] == str(repo)
    assert result["truncated"] is False
    assert result["hidden"] is True  # .env, .git, secrets, cert.pem and private.txt are left out
    for item in result["entries"]:
        assert set(item) == {"path", "type", "size"}
        assert os.path.isabs(item["path"])


@pytest.mark.medium
def test_the_first_level_has_only_what_the_rules_allow_sorted_with_types_and_sizes(repo, access):
    result = list_files(access, str(repo))
    names = rels(result, repo)
    assert names == [".shadowcursorignore", "docs", "README.md", "src"]
    by_name = {Path(item["path"]).name: item for item in result["entries"]}
    assert by_name["README.md"] == {"path": str(repo / "README.md"), "type": "file", "size": len("hello\nWorld\n")}
    assert by_name["docs"] == {"path": str(repo / "docs"), "type": "folder", "size": None}


@pytest.mark.medium
def test_depth_goes_down_that_many_levels_in_tree_order(repo, access):
    two = list_files(access, str(repo), 2)
    assert rels(two, repo) == [".shadowcursorignore", "docs", "docs/deep", "docs/guide.md", "README.md", "src",
                               "src/app.py", "src/util.py"]
    five = list_files(access, str(repo), 5)
    assert "docs/deep/a/b/c" in rels(five, repo)
    assert "docs/deep/a/b/c/d" not in rels(five, repo)  # the sixth level
    assert rels(list_files(access, str(repo / "docs"), 1), repo) == ["docs/deep", "docs/guide.md"]


@pytest.mark.medium
def test_the_order_is_each_folder_then_its_contents_whatever_a_name_sorts_like(home, tmp_path):
    root = real(tmp_path) / "work" / "order"
    touch(root, "a/x.txt")
    touch(root, "a.txt")
    touch(root, "B/y.txt")
    touch(root, "b2.txt")
    result = list_files(make_access(root), str(root), 2)
    assert rels(result, root) == ["a", "a/x.txt", "a.txt", "B", "B/y.txt", "b2.txt"]
    assert result["hidden"] is False


@pytest.mark.medium
def test_nothing_left_out_means_hidden_is_false(home, tmp_path):
    root = real(tmp_path) / "work" / "clean"
    touch(root, "one.txt")
    touch(root, "dir/two.txt")
    result = list_files(make_access(root), str(root), 3)
    assert result["hidden"] is False and result["truncated"] is False
    assert rels(result, root) == ["dir", "dir/two.txt", "one.txt"]


@pytest.mark.medium
@pytest.mark.parametrize("depth", [0, 6, -1, "2", 1.5, True, None])
def test_a_bad_depth_is_refused_naming_the_argument(repo, access, depth):
    with pytest.raises(InvalidArguments) as info:
        list_files(access, str(repo), depth)
    assert info.value.field == "depth"


@pytest.mark.medium
def test_a_listing_is_cut_at_the_entry_cap(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "wide"
    for index in range(7):
        touch(root, f"f{index}.txt")
    access = make_access(root)
    monkeypatch.setattr(files, "LIST_MAX_ENTRIES", 5)
    cut = list_files(access, str(root))
    assert len(cut["entries"]) == 5 and cut["truncated"] is True
    monkeypatch.setattr(files, "LIST_MAX_ENTRIES", 7)
    whole = list_files(access, str(root))
    assert len(whole["entries"]) == 7 and whole["truncated"] is False


def test_the_limits_are_the_ones_the_brief_sets():
    assert (files.LIST_MAX_ENTRIES, files.LIST_MAX_DEPTH) == (500, 5)
    assert (files.MAX_ENTRIES_WALKED, files.TIME_BUDGET_SEC) == (20_000, 20.0)
    assert (files.BINARY_SNIFF_BYTES, files.SEARCH_TEXT_MAX_CHARS) == (8_192, 200)


@pytest.mark.medium
def test_a_listing_stops_at_the_walk_cap_and_says_truncated(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "big"
    for index in range(6):
        touch(root, f"f{index}.txt")
    monkeypatch.setattr(files, "MAX_ENTRIES_WALKED", 4)
    result = list_files(make_access(root), str(root))
    assert result["truncated"] is True and len(result["entries"]) == 4


@pytest.mark.medium
def test_a_listing_is_cut_to_the_result_size(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "long"
    for index in range(40):
        touch(root, f"{'n' * 60}{index:02}.txt")
    monkeypatch.setattr(files, "RESULT_MAX_CHARS", 3_000)
    result = list_files(make_access(root), str(root))
    assert result["truncated"] is True
    assert 0 < len(result["entries"]) < 40
    assert len(json.dumps(result)) <= 3_000


@pytest.mark.medium
def test_the_default_result_size_holds_for_the_largest_listing(home, tmp_path):
    root = real(tmp_path) / "work" / "full"
    for index in range(120):
        touch(root, f"{'long-name-' * 12}{index:03}.txt", "")
    result = list_files(make_access(root), str(root))
    assert len(json.dumps(result)) <= files.RESULT_MAX_CHARS


@pytest.mark.medium
def test_the_time_budget_stops_a_listing_with_an_injected_clock(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "slow"
    for index in range(10):
        touch(root, f"f{index}.txt")
    ticks = iter(range(1000))
    monkeypatch.setattr(files, "TIME_BUDGET_SEC", 3.5)
    result = list_files(make_access(root), str(root), clock=lambda: float(next(ticks)))
    assert result["truncated"] is True
    assert 0 < len(result["entries"]) < 10


@pytest.mark.medium
def test_an_unreadable_top_folder_is_refused_without_a_path_to_guess_from(repo, access, monkeypatch):
    def broken(*args, **kwargs):
        raise PermissionError("nope")

    monkeypatch.setattr(files.os, "scandir", broken)
    with pytest.raises(Refused) as info:
        list_files(access, str(repo))
    assert info.value.reason == files.REASON_CANT_READ


@pytest.mark.medium
def test_an_allowed_path_that_is_missing_or_is_a_file_says_so(repo, access):
    with pytest.raises(Refused) as missing:
        list_files(access, str(repo / "nope"))
    assert missing.value.reason == files.REASON_NOT_FOUND
    with pytest.raises(Refused) as a_file:
        list_files(access, str(repo / "README.md"))
    assert a_file.value.reason == files.REASON_NOT_A_FOLDER
    with pytest.raises(Refused) as a_file_search:
        search_files(access, str(repo / "README.md"), "hello")
    assert a_file_search.value.reason == files.REASON_NOT_A_FOLDER


@pytest.mark.medium
def test_a_forward_slash_spelling_of_an_allowed_folder_is_served_as_its_real_path(repo, access):
    result = list_files(access, str(repo).replace("\\", "/") + "/src")
    assert result["folder"] == str(repo / "src")
    assert rels(result, repo) == ["src/app.py", "src/util.py"]


# ---- what is never shown or read ----------------------------------------------------------------------


@pytest.mark.medium
def test_a_listing_never_shows_what_the_rules_deny(repo, access):
    for depth in (1, 2, 3, 5):
        result = list_files(access, str(repo), depth)
        assert result["hidden"] is True
        assert_shows_no_secret(result)
    everything = rels(list_files(access, str(repo), 5), repo)
    assert not any(part in ("secrets", ".git", ".env") for rel in everything for part in rel.split("/"))


@pytest.mark.medium
def test_a_search_never_reads_what_the_rules_deny(repo, access):
    for text in ("SECRET_", "API_KEY", "[core]", "key"):
        result = search_files(access, str(repo), text)
        assert result["matches"] == [], text
        assert result["hidden"] is True
        assert_shows_no_secret(result)


@pytest.mark.medium
def test_the_result_names_nothing_it_left_out_and_counts_nothing(repo, access):
    listing = list_files(access, str(repo))
    search = search_files(access, str(repo), "TODO")  # (not "e": the ignore file itself is readable and names secrets/)
    assert listing["hidden"] is True and search["hidden"] is True
    assert set(listing) == {"folder", "entries", "truncated", "hidden"}
    assert set(search) == {"matches", "files_searched", "truncated", "hidden", "skipped"}
    assert set(search["skipped"]) == {"too_large", "binary", "unreadable"}
    assert_shows_no_secret(listing)
    assert_shows_no_secret(search)
    # `files_searched` is the files read: not one denied file is in it.
    assert search["files_searched"] == len(["README.md", "src/app.py", "src/util.py", "docs/guide.md",
                                           "docs/deep/a/b/c/d/e.txt", IGNORE_FILE_NAME])


@pytest.mark.medium
@pytest.mark.parametrize("target", ["secrets", "secrets/inner", "secrets/key.txt", ".git", ".git/config", ".env",
                                    "cert.pem", "private.txt"])
def test_a_denied_path_is_refused_by_both_tools_with_the_same_line(repo, access, target):
    folder = str(repo / Path(target))
    with pytest.raises(Refused) as listed:
        list_files(access, folder)
    with pytest.raises(Refused) as searched:
        search_files(access, folder, "SECRET_")
    assert listed.value.reason == searched.value.reason == files.REASON_NOT_ALLOWED
    assert listed.value.path == folder


@pytest.mark.medium
def test_a_refused_path_does_not_say_whether_it_exists(repo, access, tmp_path):
    reasons = set()
    for target in ("secrets", "secrets/never-made", "secrets/never/made/either", ".env", ".env.local", "other.pem",
                   "private.txt", "build", "build/x"):
        with pytest.raises(Refused) as info:
            list_files(access, str(repo / Path(target)))
        reasons.add(info.value.reason)
    outside = real(tmp_path) / "work"
    for target in (outside, outside / "never-made", outside / "repo-private", outside / "repo-private" / "notes.txt"):
        with pytest.raises(Refused) as info:
            list_files(access, str(target))
        reasons.add(info.value.reason)
    assert reasons == {files.REASON_NOT_ALLOWED}


@pytest.mark.medium
def test_a_file_that_matches_a_pattern_is_left_out_though_no_denied_path_names_it(repo):
    access = make_access(repo)
    assert not any(Path(d.path).name == "extra.pem" for d in access.denied)
    touch(repo, "extra.pem", "SECRET_LATE_VALUE\n")  # created after the access was built
    touch(repo, "src/.env.local", "SECRET_LATE_ENV\n")
    touch(repo, "docs/id_rsa_work", "SECRET_LATE_KEY\n")
    assert_shows_no_secret(list_files(access, str(repo), 5))
    names = rels(list_files(access, str(repo), 5), repo)
    assert "extra.pem" not in names and "src/.env.local" not in names and "docs/id_rsa_work" not in names
    result = search_files(access, str(repo), "SECRET_LATE")
    assert result["matches"] == [] and result["hidden"] is True
    for target in ("extra.pem", "src/.env.local", "docs/id_rsa_work"):
        with pytest.raises(Refused) as info:
            list_files(access, str(repo / Path(target)))
        assert info.value.reason == files.REASON_NOT_ALLOWED


@pytest.mark.medium
def test_a_folder_that_matches_a_pattern_and_is_created_later_is_not_entered(repo):
    access = make_access(repo)
    touch(repo, "build/out.txt", "SECRET_BUILD_VALUE\n")  # `build/` is in the ignore file
    touch(repo, "src/build/more.txt", "SECRET_BUILD_NESTED\n")
    result = list_files(access, str(repo), 3)
    assert not any("build" in rel for rel in rels(result, repo))
    assert result["hidden"] is True
    assert search_files(access, str(repo), "SECRET_BUILD")["matches"] == []
    for target in ("build", "build/out.txt", "src/build"):
        with pytest.raises(Refused):
            list_files(access, str(repo / Path(target)))


@pytest.mark.medium
def test_the_patterns_of_the_start_apply_even_if_the_ignore_file_changes_later(repo):
    access = make_access(repo)
    (repo / IGNORE_FILE_NAME).write_text("", encoding="utf-8")  # emptied after the session started
    touch(repo, "private.txt", "SECRET_PRIVATE_VALUE\n")
    with pytest.raises(Refused):
        list_files(access, str(repo / "private.txt"))
    assert "private.txt" not in rels(list_files(access, str(repo)), repo)


@pytest.mark.medium
def test_a_denied_path_is_refused_by_what_the_access_says_even_when_no_pattern_matches_it(home, tmp_path):
    root = real(tmp_path) / "work" / "plain"
    touch(root, "ok.txt", "fine\n")
    touch(root, "odd/name.txt", "ODD_TEXT\n")
    access = ReadAccess(roots=(str(root),), denied=(access_denied(root / "odd", True),))
    assert rels(list_files(access, str(root), 2), root) == ["ok.txt"]
    assert search_files(access, str(root), "ODD_TEXT")["matches"] == []
    with pytest.raises(Refused):
        list_files(access, str(root / "odd" / "name.txt"))


def access_denied(path: Path, is_dir: bool):
    from src.middleman.access import DeniedPath

    return DeniedPath(str(path), is_dir)


@pytest.mark.medium
def test_a_hand_built_access_still_has_the_built_in_rules(home, tmp_path):
    root = real(tmp_path) / "work" / "bare"
    touch(root, "ok.txt")
    touch(root, ".env", "SECRET_BARE_VALUE\n")
    access = ReadAccess(roots=(str(root),))  # no patterns recorded, no denied paths
    assert rels(list_files(access, str(root)), root) == ["ok.txt"]
    assert search_files(access, str(root), "SECRET_BARE")["matches"] == []
    with pytest.raises(Refused):
        list_files(access, str(root / ".env"))


@pytest.mark.medium
def test_a_pattern_that_cannot_be_read_refuses_every_call(home, tmp_path):
    root = real(tmp_path) / "work" / "bad"
    touch(root, "ok.txt")
    access = ReadAccess(roots=(str(root),), patterns=((str(root), ("!negation",)),))
    with pytest.raises(Refused) as info:
        list_files(access, str(root))
    assert info.value.reason == files.REASON_NO_RULES


@pytest.mark.medium
def test_no_roots_serves_nothing(home, tmp_path):
    with pytest.raises(Refused):
        list_files(ReadAccess(), str(real(tmp_path)))


@pytest.mark.medium
def test_a_nested_roots_rules_apply_inside_the_outer_root_too(home, tmp_path):
    outer = real(tmp_path) / "work" / "outer"
    inner = outer / "inner"
    touch(outer, "a.txt", "A_TEXT\n")
    touch(inner, "b.txt", "B_TEXT\n")
    touch(inner, "hidden.txt", "INNER_HIDDEN\n")
    touch(inner, IGNORE_FILE_NAME, "hidden.txt\n")
    access = make_access(outer, inner)
    assert rels(list_files(access, str(outer), 2), outer) == ["a.txt", "inner", "inner/.shadowcursorignore", "inner/b.txt"]
    assert search_files(access, str(outer), "INNER_HIDDEN")["matches"] == []
    with pytest.raises(Refused):
        list_files(access, str(inner / "hidden.txt"))


# ---- links ---------------------------------------------------------------------------------------------


@pytest.fixture
def elsewhere(tmp_path):
    folder = real(tmp_path) / "elsewhere"
    touch(folder, "plain.txt", "OUTSIDE_TEXT\n")
    touch(folder, "deep/more.txt", "OUTSIDE_DEEP\n")
    return folder


@pytest.mark.medium
def test_a_junction_to_a_folder_outside_is_left_out_not_entered_and_refused(repo, elsewhere):
    make_junction(repo / "joined", elsewhere)
    access = make_access(repo)
    for build_first in (True, False):
        result = list_files(access, str(repo), 3)
        assert "joined" not in "".join(rels(result, repo)) and result["hidden"] is True
        assert "OUTSIDE" not in json.dumps(search_files(access, str(repo), "OUTSIDE"))
        assert search_files(access, str(repo), "OUTSIDE")["matches"] == []
        for path in (repo / "joined", repo / "joined" / "plain.txt", repo / "joined" / "deep"):
            with pytest.raises(Refused) as info:
                list_files(access, str(path))
            assert info.value.reason == files.REASON_NOT_ALLOWED
        access = make_access(repo)  # and again with the link known at the start


@pytest.mark.medium
def test_a_junction_to_a_folder_inside_the_root_is_left_out_and_not_a_second_way_in(repo):
    make_junction(repo / "docs" / "alias", repo / "src")
    access = make_access(repo)
    names = rels(list_files(access, str(repo), 3), repo)
    assert "docs/alias" not in names and "docs/alias/app.py" not in names
    assert [m for m in match_rels(search_files(access, str(repo), "helper"), repo)] == [("src/util.py", 1)]
    with pytest.raises(Refused):
        list_files(access, str(repo / "docs" / "alias"))
    with pytest.raises(Refused):
        search_files(access, str(repo / "docs" / "alias" / "util.py"), "helper")


@pytest.mark.medium
def test_a_junction_created_after_the_start_is_covered_by_the_live_check(repo, elsewhere):
    access = make_access(repo)
    make_junction(repo / "later", elsewhere)
    assert "later" not in "".join(rels(list_files(access, str(repo)), repo))
    assert search_files(access, str(repo), "OUTSIDE")["matches"] == []
    with pytest.raises(Refused):
        list_files(access, str(repo / "later"))


@pytest.mark.medium
def test_a_junction_to_a_denied_folder_is_no_way_to_it(repo):
    make_junction(repo / "docs" / "peek", repo / "secrets")
    access = make_access(repo)
    assert "SECRET_" not in json.dumps(search_files(access, str(repo), "SECRET_"))
    for target in ("docs/peek", "docs/peek/key.txt", "docs/peek/inner"):
        with pytest.raises(Refused):
            list_files(access, str(repo / Path(target)))


@pytest.mark.medium
def test_the_roots_own_alias_through_a_junction_is_refused(repo):
    alias = repo.parent / "alias"
    make_junction(alias, repo)
    access = make_access(repo)
    for spelling in (alias, alias / "src"):
        with pytest.raises(Refused) as info:
            list_files(access, str(spelling))
        assert info.value.reason == files.REASON_NOT_ALLOWED


@pytest.mark.medium
def test_a_symlink_to_a_file_and_to_a_folder_is_left_out(repo, elsewhere):
    make_symlink(repo / "peek.txt", elsewhere / "plain.txt")
    make_symlink(repo / "peek-folder", elsewhere)
    access = make_access(repo)
    assert "peek" not in "".join(rels(list_files(access, str(repo), 3), repo))
    assert search_files(access, str(repo), "OUTSIDE")["matches"] == []
    for target in ("peek.txt", "peek-folder", "peek-folder/plain.txt"):
        with pytest.raises(Refused):
            list_files(access, str(repo / Path(target)))


@pytest.mark.medium
def test_an_entry_reported_as_a_link_is_left_out_and_never_entered(repo, monkeypatch):
    """The symlink test above skips where this account can't make symlinks; this pins the walk's side
    with entries it is told are links."""
    touch(repo, "docs/shortcut.txt", "LINKED_FILE_TEXT\n")  # stands in for a link to a file
    touch(repo, "docs/portal/inside.txt", "LINKED_FOLDER_TEXT\n")  # stands in for a link to a folder
    pretend_links(monkeypatch, "shortcut.txt", "portal")
    access = make_access(repo)
    result = list_files(access, str(repo), 3)
    assert "docs/shortcut.txt" not in rels(result, repo) and not any(r.startswith("docs/portal") for r in rels(result, repo))
    assert result["hidden"] is True
    assert search_files(access, str(repo), "LINKED_")["matches"] == []


@pytest.mark.medium
def test_a_link_that_cannot_be_looked_at_counts_as_a_link(repo, monkeypatch):
    class Broken:
        name = "weird"

        def is_symlink(self):
            raise OSError("no")

    assert files._is_link(Broken()) is True


# ---- spellings of a refused path ------------------------------------------------------------------------


def short_name(path: Path):
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    if ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 1024) and buffer.value.lower() != str(path).lower():
        return buffer.value
    return None


def refused_both(access, spelling, reason=files.REASON_NOT_ALLOWED):
    with pytest.raises(Refused) as listed:
        list_files(access, spelling)
    with pytest.raises(Refused) as searched:
        search_files(access, spelling, "SECRET_")
    assert listed.value.reason == searched.value.reason == reason, spelling


@pytest.mark.medium
@windows_only
def test_every_spelling_of_a_denied_file_reaches_the_same_refusal(repo, access):
    target = str(repo / ".env")
    spellings = {
        "another case": str(repo / ".ENV"),
        "all upper case": target.upper(),
        "all lower case": target.lower(),
        "a trailing dot": target + ".",
        "two trailing dots": target + "..",
        "a trailing space": target + " ",
        "a dot and a space": target + ". ",
        "..": str(repo / "docs" / ".." / ".env"),
        "a doubled separator": str(repo) + "\\\\.env",
        "forward slashes": target.replace("\\", "/"),
        "a dot segment": str(repo / "." / ".env"),
        "a stream": target + "::$DATA",
        "a named stream": target + ":stream",
        "a wildcard": str(repo / ".en?"),
        "a star": str(repo / "*"),
    }
    for label, spelling in spellings.items():
        try:
            refused_both(access, spelling)
        except AssertionError as exc:
            raise AssertionError(f"{label}: {exc}") from exc


@pytest.mark.medium
@windows_only
def test_every_spelling_of_a_denied_folder_reaches_the_same_refusal(repo, access):
    spellings = [
        str(repo / "SECRETS"), str(repo / "secrets") + ".", str(repo / "secrets") + " ", str(repo / "secrets") + "\\",
        str(repo / "secrets") + "\\.", str(repo / "docs" / ".." / "secrets"), str(repo / "secrets" / "inner" / ".." / "key.txt"),
        str(repo / "secrets" / "key.txt") + ".", str(repo / "SECRETS" / "KEY.TXT"),
        str(repo / ".git") + "\\config", str(repo / ".GIT" / "CONFIG"),
    ]
    for spelling in spellings:
        refused_both(access, spelling)


@pytest.mark.medium
@windows_only
def test_the_8_3_short_name_of_a_denied_path_is_refused(home, tmp_path):
    root = real(tmp_path) / "work" / "Long Named Repository"
    touch(root, "secret stuff/api key.txt", "SECRET_SHORT_VALUE\n")
    touch(root, IGNORE_FILE_NAME, "secret stuff/\n")
    touch(root, "ordinary file name.txt", "ORDINARY_TEXT\n")
    short_folder = short_name(root / "secret stuff")
    short_file = short_name(root / "secret stuff" / "api key.txt")
    short_root = short_name(root)
    if not (short_folder and short_file and short_root):
        pytest.skip("this volume has no 8.3 short names")
    access = make_access(root)
    for spelling in (short_folder, short_file):
        refused_both(access, spelling)
    # the short spelling of the root itself and of an allowed file reaches the real path, and is served
    served = list_files(access, short_root)
    assert served["folder"] == str(root)
    assert rels(served, root) == [".shadowcursorignore", "ordinary file name.txt"]
    assert list_files(access, short_name(root))["folder"] == str(root)


@pytest.mark.medium
def test_a_path_through_a_link_is_refused_even_where_it_lands_inside_the_root(repo):
    make_junction(repo / "docs" / "again", repo / "docs")
    access = make_access(repo)
    spelled = repo / "docs" / "again" / "guide.md"
    with pytest.raises(Refused) as info:
        list_files(access, str(repo / "docs" / "again"))
    assert info.value.reason == files.REASON_NOT_ALLOWED
    assert not any("again" in rel for rel in rels(list_files(access, str(repo), 3), repo))
    assert os.path.exists(spelled)  # the spelling does reach a real file; the tool still won't take it


@pytest.mark.medium
@windows_only
@pytest.mark.parametrize("make", [
    lambda path: "\\\\?\\" + path,
    lambda path: "\\\\.\\" + path,
    lambda path: "//?/" + path.replace("\\", "/"),
    lambda path: "\\\\?\\UNC\\localhost\\" + path.replace(":", "$"),
    lambda path: "\\\\localhost\\" + path.replace(":", "$"),
    lambda path: "//localhost/" + path.replace(":", "$").replace("\\", "/"),
    lambda path: "\\\\server\\share\\repo",
])
def test_a_device_path_and_a_network_path_are_refused(repo, access, make):
    refused_both(access, make(str(repo / "src")), files.REASON_NOT_ABSOLUTE)
    refused_both(access, make(str(repo)), files.REASON_NOT_ABSOLUTE)


@pytest.mark.medium
@pytest.mark.parametrize("spelling", ["src", ".\\src", "..\\repo\\src", "", "   ", "C:src", "C:", "\\src", "/src", "~", "$HOME"])
def test_a_relative_or_drive_less_path_is_refused(repo, access, spelling, monkeypatch):
    monkeypatch.chdir(repo)  # a relative path would otherwise land inside the repo
    if os.name != "nt" and spelling in ("C:src", "C:", "/src"):
        pytest.skip("Windows path forms")
    refused_both(access, spelling, files.REASON_NOT_ABSOLUTE)


@pytest.mark.medium
@windows_only
def test_f22_resolve_refuses_path_with_unaddressable_trailing_dot_or_space_part(repo, access):
    for path in (
        str(repo / "docs") + ".",
        str(repo / "docs") + " ",
        str(repo / "docs" / "guide.md") + ".",
        str(repo / "docs" / "guide.md") + " ",
        str(repo / "docs.") + "\\guide.md",
    ):
        refused_both(access, path)


@pytest.mark.medium
@pytest.mark.parametrize("bad", [None, 5, ["C:\\work"], {"path": "x"}, b"C:\\work"])
def test_a_path_that_is_not_a_string_is_refused(access, bad):
    with pytest.raises(Refused) as info:
        list_files(access, bad)
    assert info.value.reason == files.REASON_NOT_ABSOLUTE


@pytest.mark.medium
def test_a_nul_character_in_a_path_is_refused(repo, access):
    refused_both(access, str(repo) + "\\src\x00.txt", files.REASON_NOT_ALLOWED)


@pytest.mark.medium
def test_a_sibling_folder_whose_name_starts_with_the_roots_is_outside(repo, access):
    for sibling in (repo.parent / "repo-private", repo.parent / "repo-private" / "notes.txt", Path(str(repo) + "2"),
                    Path(str(repo) + "x") / "a"):
        refused_both(access, str(sibling))
    assert "SECRET_SIBLING_VALUE" not in json.dumps(search_files(access, str(repo.parent / "repo"), "SECRET_"))


@pytest.mark.medium
def test_the_roots_parent_and_the_drive_are_outside(repo, access):
    for outside in (repo.parent, repo.parent.parent, Path(repo.anchor)):
        refused_both(access, str(outside))
    refused_both(access, str(repo) + "\\..")
    refused_both(access, str(repo / ".." / "repo-private"))


@pytest.mark.medium
@windows_only
def test_another_case_of_an_allowed_folder_is_served_as_the_real_path(repo, access):
    result = list_files(access, str(repo).upper() + "\\SRC")
    assert result["folder"] == str(repo / "src")
    assert rels(result, repo) == ["src/app.py", "src/util.py"]


# ---- search ----------------------------------------------------------------------------------------------


@pytest.mark.medium
def test_a_search_finds_lines_in_tree_order_with_numbers(repo, access):
    result = search_files(access, str(repo), "e")
    assert set(result) == {"matches", "files_searched", "truncated", "hidden", "skipped"}
    paths = [rel for rel, _ in match_rels(result, repo)]
    assert paths == sorted(paths, key=lambda rel: [part.lower() for part in rel.split("/")])
    assert ("docs/guide.md", 1) in match_rels(result, repo)
    todo = search_files(access, str(repo), "TODO")
    assert todo["matches"] == [{"path": str(repo / "src" / "app.py"), "line": 2, "text": "# TODO: fix"}]
    assert todo["truncated"] is False and todo["skipped"] == {"too_large": 0, "binary": 0, "unreadable": 0}


@pytest.mark.medium
def test_the_text_is_literal_so_regular_expression_characters_mean_themselves(home, tmp_path):
    root = real(tmp_path) / "work" / "literal"
    touch(root, "a.txt", "aXb(c)\na.b(c)\nabc\nprice: $5 [x] *star* +plus\nA|B\n")
    access = make_access(root)

    def lines(text, **kw):
        return [m["line"] for m in search_files(access, str(root), text, **kw)["matches"]]

    assert lines("a.b(c)") == [2]
    assert lines(".*") == [] and lines("a.*c") == []
    assert lines("[x]") == [4] and lines("*star*") == [4] and lines("$5") == [4] and lines("+plus") == [4]
    assert lines("A|B") == [5] and lines("(") == [1, 2]
    assert lines("\\d") == [] and lines("^a") == []


@pytest.mark.medium
def test_case_is_ignored_unless_asked(home, tmp_path):
    root = real(tmp_path) / "work" / "cases"
    touch(root, "a.txt", "Hello\nhello\nHELLO\n")
    access = make_access(root)
    assert [m["line"] for m in search_files(access, str(root), "hELLo")["matches"]] == [1, 2, 3]
    assert [m["line"] for m in search_files(access, str(root), "hELLo", case_sensitive=False)["matches"]] == [1, 2, 3]
    assert [m["line"] for m in search_files(access, str(root), "hello", case_sensitive=True)["matches"]] == [2]
    assert search_files(access, str(root), "hELLo", case_sensitive=True)["matches"] == []


@pytest.mark.medium
def test_the_name_pattern_limits_the_files_with_star_and_question_mark_only(home, tmp_path):
    root = real(tmp_path) / "work" / "names"
    for name in ("a.py", "b.PY", "c.pyc", "ab.py", "[a].py", "x.txt", "sub/d.py"):
        touch(root, name, "needle\n")
    access = make_access(root)

    def found(pattern):
        result = search_files(access, str(root), "needle", name=pattern)
        return sorted(rel for rel, _ in match_rels(result, root))

    assert found("*.py") == ["[a].py", "a.py", "ab.py", "b.PY", "sub/d.py"]
    assert found("?.py") == ["a.py", "b.PY", "sub/d.py"]
    assert found("a.py") == ["a.py"]
    assert found("[a].py") == ["[a].py"]  # brackets are themselves
    assert found("*.p?") == ["[a].py", "a.py", "ab.py", "b.PY", "sub/d.py"]
    assert found("nothing*") == []
    assert search_files(access, str(root), "needle")["files_searched"] == 7
    assert search_files(access, str(root), "needle", name="*.py")["files_searched"] == 5  # only the named ones are read


@pytest.mark.medium
@pytest.mark.parametrize("name", ["src/*.py", "src\\*.py", "..\\*.py", "x" * 201, "", 5])
def test_a_name_that_is_a_path_or_not_a_pattern_is_refused(repo, access, name):
    with pytest.raises(InvalidArguments) as info:
        search_files(access, str(repo), "x", name=name)
    assert info.value.field == "name"


@pytest.mark.medium
@pytest.mark.parametrize("text", ["", "x" * 201, None, 5, ["x"]])
def test_a_bad_text_is_refused(repo, access, text):
    with pytest.raises(InvalidArguments) as info:
        search_files(access, str(repo), text)
    assert info.value.field == "text"


@pytest.mark.medium
@pytest.mark.parametrize("value", [0, 201, -1, "5", 1.5, True, None])
def test_a_bad_result_count_is_refused(repo, access, value):
    with pytest.raises(InvalidArguments) as info:
        search_files(access, str(repo), "x", max_results=value)
    assert info.value.field == "max_results"


@pytest.mark.medium
def test_a_bad_case_flag_is_refused(repo, access):
    with pytest.raises(InvalidArguments) as info:
        search_files(access, str(repo), "x", case_sensitive="yes")
    assert info.value.field == "case_sensitive"


@pytest.mark.medium
def test_a_search_of_the_limits_themselves_is_served(repo, access):
    assert search_files(access, str(repo), "x" * 200, max_results=200)["matches"] == []
    assert search_files(access, str(repo), "e", max_results=1)["truncated"] is True


@pytest.mark.medium
def test_a_binary_file_is_skipped_and_counted_not_named(home, tmp_path):
    root = real(tmp_path) / "work" / "bin"
    touch(root, "text.txt", "needle in text\n")
    touch(root, "image.bin", b"needle\x00\x01\x02 in a binary")
    touch(root, "late-nul.txt", b"needle " + b"a" * 9_000 + b"\x00")  # a NUL after the first 8 KB: still text
    result = search_files(make_access(root), str(root), "needle")
    assert [rel for rel, _ in match_rels(result, root)] == ["late-nul.txt", "text.txt"]
    assert result["skipped"] == {"too_large": 0, "binary": 1, "unreadable": 0}
    assert result["files_searched"] == 2
    assert "image.bin" not in json.dumps(result)


@pytest.mark.medium
def test_a_file_over_the_size_cap_is_skipped_and_counted_not_named(home, tmp_path):
    root = real(tmp_path) / "work" / "big"
    touch(root, "small.txt", "needle\n")
    touch(root, "exactly.txt", b"needle\n" + b"a" * (files.MAX_FILE_BYTES - 7))
    touch(root, "huge.txt", b"needle\n" + b"a" * files.MAX_FILE_BYTES)
    result = search_files(make_access(root), str(root), "needle")
    assert [rel for rel, _ in match_rels(result, root)] == ["exactly.txt", "small.txt"]
    assert result["skipped"] == {"too_large": 1, "binary": 0, "unreadable": 0}
    assert "huge" not in json.dumps(result)
    assert files.MAX_FILE_BYTES == 1_048_576


@pytest.mark.medium
def test_a_file_that_grew_after_it_was_measured_is_skipped_too(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "grow"
    touch(root, "a.txt", "needle\n" + "a" * 50)
    monkeypatch.setattr(files, "MAX_FILE_BYTES", 40)
    real_lstat = os.lstat

    class Small:
        def __init__(self, info):
            self._info = info
            self.st_size = 5

        def __getattr__(self, name):
            return getattr(self._info, name)

    monkeypatch.setattr(files.os, "lstat", lambda path: Small(real_lstat(path)) if str(path).endswith("a.txt") else real_lstat(path))
    result = search_files(make_access(root), str(root), "needle")
    assert result["skipped"]["too_large"] == 1 and result["matches"] == []


@pytest.mark.medium
def test_a_file_that_cannot_be_decoded_is_skipped_and_counted(home, tmp_path):
    root = real(tmp_path) / "work" / "enc"
    touch(root, "ok.txt", "needle\n")
    touch(root, "latin1.txt", b"needle caf\xe9 \xff\xfe\n")  # not UTF-8
    touch(root, "utf16.txt", "needle\n".encode("utf-16"))  # NULs in the first 8 KB
    touch(root, "bom.txt", b"\xef\xbb\xbfneedle with a BOM\n")
    result = search_files(make_access(root), str(root), "needle")
    assert [rel for rel, _ in match_rels(result, root)] == ["bom.txt", "ok.txt"]
    assert result["skipped"] == {"too_large": 0, "binary": 2, "unreadable": 0}
    assert result["matches"][0]["text"] == "needle with a BOM"


@pytest.mark.medium
def test_a_file_that_cannot_be_opened_is_counted_not_named_and_nothing_stays_open(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "opening"
    touch(root, "ok.txt", "needle\n")
    touch(root, "busy.txt", "needle\n")
    opened = []
    real_open = open

    def fake_open(path, *args, **kwargs):
        if str(path).endswith("busy.txt"):
            raise PermissionError("in use")
        handle = real_open(path, *args, **kwargs)
        opened.append(handle)
        return handle

    monkeypatch.setattr(files, "open", fake_open, raising=False)
    result = search_files(make_access(root), str(root), "needle")
    assert [rel for rel, _ in match_rels(result, root)] == ["ok.txt"]
    assert result["skipped"] == {"too_large": 0, "binary": 0, "unreadable": 1}
    assert "busy" not in json.dumps(result)
    assert opened and all(handle.closed for handle in opened)


@pytest.mark.medium
def test_a_folder_that_cannot_be_read_inside_the_walk_is_counted_unreadable(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "nested"
    touch(root, "ok.txt", "needle\n")
    touch(root, "sub/inner.txt", "needle\n")
    access = make_access(root)
    real_scandir = os.scandir

    def scandir(path):
        if str(path).endswith("sub"):
            raise PermissionError("no")
        return real_scandir(path)

    monkeypatch.setattr(files.os, "scandir", scandir)
    result = search_files(access, str(root), "needle")
    assert [rel for rel, _ in match_rels(result, root)] == ["ok.txt"]
    assert result["skipped"]["unreadable"] == 1 and "sub" not in json.dumps(result["matches"])


@pytest.mark.medium
def test_the_result_count_cuts_the_search_and_says_truncated_only_when_more_exist(home, tmp_path):
    root = real(tmp_path) / "work" / "many"
    touch(root, "a.txt", "hit 1\nhit 2\nhit 3\nhit 4\nhit 5\n")
    access = make_access(root)
    cut = search_files(access, str(root), "hit", max_results=2)
    assert [m["line"] for m in cut["matches"]] == [1, 2] and cut["truncated"] is True
    exact = search_files(access, str(root), "hit", max_results=5)
    assert len(exact["matches"]) == 5 and exact["truncated"] is False
    assert len(search_files(access, str(root), "hit")["matches"]) == 5  # the default is 50
    assert files.SEARCH_DEFAULT_RESULTS == 50 and files.SEARCH_MAX_RESULTS == 200


@pytest.mark.medium
def test_the_result_count_stops_the_walk_so_later_files_are_not_read(home, tmp_path):
    root = real(tmp_path) / "work" / "stop"
    touch(root, "a.txt", "hit\nhit\n")
    touch(root, "b.txt", "hit\n")
    result = search_files(make_access(root), str(root), "hit", max_results=1)
    assert len(result["matches"]) == 1 and result["truncated"] is True
    assert result["files_searched"] == 1


@pytest.mark.medium
def test_a_long_line_is_cut_to_the_line_cap(home, tmp_path):
    root = real(tmp_path) / "work" / "wide"
    touch(root, "a.txt", "needle " + "x" * 1_000 + "\r\nshort needle\r\n")
    result = search_files(make_access(root), str(root), "needle")
    assert [len(m["text"]) for m in result["matches"]] == [files.LINE_MAX_CHARS, len("short needle")]
    assert result["matches"][0]["text"].startswith("needle xxx")
    assert result["matches"][1]["text"] == "short needle"  # no carriage return
    assert files.LINE_MAX_CHARS == 300


@pytest.mark.medium
def test_the_whole_result_is_cut_to_the_size_cap(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "chars"
    touch(root, "a.txt", ("needle " + "y" * 280 + "\n") * 40)
    monkeypatch.setattr(files, "RESULT_MAX_CHARS", 5_000)
    result = search_files(make_access(root), str(root), "needle", max_results=200)
    assert result["truncated"] is True
    assert 0 < len(result["matches"]) < 40
    assert len(json.dumps(result)) <= 5_000


def test_the_result_cap_is_thirty_thousand_characters():
    assert files.RESULT_MAX_CHARS == 30_000


@pytest.mark.medium
def test_the_default_result_cap_holds_with_the_most_matches(home, tmp_path):
    root = real(tmp_path) / "work" / "most"
    for index in range(10):
        touch(root, f"{'f' * 100}{index}.txt", ("needle " + "z" * 290 + "\n") * 30)
    result = search_files(make_access(root), str(root), "needle", max_results=200)
    assert len(json.dumps(result)) <= files.RESULT_MAX_CHARS
    assert result["truncated"] is True


@pytest.mark.medium
def test_the_walk_stops_at_the_entry_cap_and_returns_what_it_has(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "walk"
    for index in range(6):
        touch(root, f"f{index}.txt", "needle\n")
    monkeypatch.setattr(files, "MAX_ENTRIES_WALKED", 4)
    result = search_files(make_access(root), str(root), "needle")
    assert result["truncated"] is True
    assert result["files_searched"] == 4 == len(result["matches"])


@pytest.mark.medium
def test_the_walk_stops_at_the_time_budget_with_an_injected_clock(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "clock"
    for index in range(10):
        touch(root, f"f{index}.txt", "needle\n")
    ticks = iter(range(1_000))  # each look at the clock is one more second
    result = search_files(make_access(root), str(root), "needle", clock=lambda: float(next(ticks)))
    assert result["truncated"] is False  # ten files take ten ticks: inside the 20 s

    ticks = iter(range(1_000))
    monkeypatch.setattr(files, "TIME_BUDGET_SEC", 3.5)
    result = search_files(make_access(root), str(root), "needle", clock=lambda: float(next(ticks)))
    assert result["truncated"] is True
    assert 0 < result["files_searched"] < 10 and len(result["matches"]) == result["files_searched"]


@pytest.mark.medium
def test_a_search_does_not_follow_a_link_to_what_is_outside(repo, elsewhere):
    make_junction(repo / "joined", elsewhere)
    result = search_files(make_access(repo), str(repo), "OUTSIDE")
    assert result["matches"] == [] and result["hidden"] is True


@pytest.mark.medium
def test_a_file_swapped_for_another_between_measuring_and_opening_is_not_read(home, tmp_path, monkeypatch):
    root = real(tmp_path) / "work" / "swap"
    touch(root, "a.txt", "needle\n")
    real_fstat = os.fstat

    class Other:
        st_ino = 1
        st_dev = 1

    monkeypatch.setattr(files.os, "fstat", lambda fd: Other())
    result = search_files(make_access(root), str(root), "needle")
    assert result["matches"] == [] and result["skipped"]["unreadable"] == 1
    monkeypatch.setattr(files.os, "fstat", real_fstat)
    assert len(search_files(make_access(root), str(root), "needle")["matches"]) == 1


@pytest.mark.medium
def test_a_search_of_a_subfolder_reports_real_absolute_paths(repo, access):
    result = search_files(access, str(repo / "src"), "helper")
    assert result["matches"] == [{"path": str(repo / "src" / "util.py"), "line": 1, "text": "def helper():"}]
    assert result["hidden"] is False  # nothing denied in src


@pytest.mark.medium
def test_the_module_imports_nothing_that_could_be_a_second_way_to_files():
    """Standard library plus the read rules and the catalogue; no Qt, no orchestration, no ledger."""
    code = "; ".join([
        "import sys",
        "import src.middleman.files",
        "print(sorted(m for m in sys.modules if m.startswith('src.')), any(m.startswith('PyQt') for m in sys.modules))",
    ])
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    out = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['src.middleman', 'src.middleman.access', 'src.middleman.files', 'src.middleman.tools'] False"


# ---- the review's fixes (#063 MM5a fix round) ---------------------------------------------------------------------

import shutil  # noqa: E402
import time  # noqa: E402
import stat as stat_module  # noqa: E402

RAW_PREFIX = "\\\\?\\"  # the form that keeps a trailing dot or space in a name


def raw_make(path: str, *, folder: bool = False, text: str = "decoy\n") -> None:
    """Creates a file or folder whose name Win32 would normalise (a trailing dot or space, `nul`)."""
    try:
        if folder:
            os.mkdir(RAW_PREFIX + path)
        else:
            with open(RAW_PREFIX + path, "w", encoding="utf-8") as handle:
                handle.write(text)
    except OSError:
        pytest.skip("this volume refuses such a name")


def raw_cleanup(folder: str) -> None:
    shutil.rmtree(RAW_PREFIX + folder, ignore_errors=True)


@pytest.mark.medium
@windows_only
def test_b2_one_reason_line_whether_or_not_a_denied_path_exists_under_any_spelling(home, tmp_path):
    root = real(tmp_path) / "work" / "alias"
    touch(root, IGNORE_FILE_NAME, "secret stuff/\nprivate notes.txt\n")
    touch(root, "docs/a.txt", "hello\n")
    spellings = [
        os.path.join(root, "secret stuff ", "x"), os.path.join(root, "secret stuff .", "x"),
        os.path.join(root, ".env ", "x"), os.path.join(root, "SECRET~1"), os.path.join(root, "PRIVAT~1.TXT"),
        os.path.join(root, "secret stuff"), os.path.join(root, ".env"),
    ]

    def reasons():
        access = make_access(root)
        out = []
        for spelling in spellings:
            with pytest.raises(Refused) as info:
                list_files(access, spelling)
            out.append(info.value.reason)
        return out

    absent = reasons()
    touch(root, "secret stuff/x", "SECRET\n")
    touch(root, "private notes.txt", "SECRET\n")
    touch(root, ".env", "SECRET=1\n")
    present = reasons()
    assert absent == present
    assert set(absent) == {files.REASON_NOT_ALLOWED}


@pytest.mark.medium
def test_b2_the_single_line_covers_missing_outside_linked_excluded_and_device_paths(repo, access, tmp_path):
    lines = set()
    for target in (repo / "missing", repo / "docs" / "missing" / "deeper", repo.parent, repo.parent / "repo-private",
                   repo / ".env", repo / "secrets", repo / "secrets" / "nothing-here", repo / "build" / "x"):
        with pytest.raises(Refused) as info:
            list_files(access, str(target))
        lines.add(info.value.reason)
    assert lines == {files.REASON_NOT_ALLOWED} and files.REASON_NOT_FOUND == files.REASON_NOT_ALLOWED
    assert files.REASON_NOT_ALLOWED.startswith("Nothing readable at that path")
    for words in ("doesn't exist", "outside the folders you may read", "read rules exclude it"):
        assert words in files.REASON_NOT_ALLOWED
    # the form of the path is judged before anything is looked at, and an existing allowed file given
    # as a folder keeps its own line: neither says anything about a denied path
    with pytest.raises(Refused) as info:
        list_files(access, "relative")
    assert info.value.reason == files.REASON_NOT_ABSOLUTE
    with pytest.raises(Refused) as info:
        list_files(access, str(repo / "README.md"))
    assert info.value.reason == files.REASON_NOT_A_FOLDER


def test_reason_not_a_folder_names_no_engine_specific_tool():
    assert "view_file" not in files.REASON_NOT_A_FOLDER


@pytest.mark.medium
@windows_only
def test_b1_a_name_ending_in_a_dot_or_a_space_never_opens_its_denied_twin(home, tmp_path):
    root = real(tmp_path) / "work" / "twins"
    touch(root, IGNORE_FILE_NAME, "private.txt\nsecrets/\n")
    touch(root, "docs/a.txt", "plain\n")
    touch(root, "private.txt", "SECRET_PRIVATE_LINE\n")
    touch(root, "secrets/key-material.txt", "SECRET_FOLDER_LINE\n")
    touch(root, ".env", "SECRET_ENV_LINE\n")
    try:
        raw_make(os.path.join(root, "private.txt."))
        raw_make(os.path.join(root, ".env "))
        raw_make(os.path.join(root, "secrets."), folder=True)
        raw_make(os.path.join(root, "docs", "with space "))
        names = {entry.name for entry in os.scandir(root)}
        if not {"private.txt.", ".env ", "secrets."} <= names:
            pytest.skip("this volume didn't keep the names")
        access = make_access(root)
        listed = json.dumps(list_files(access, str(root), depth=3))
        searched = json.dumps(search_files(access, str(root), "SECRET_"))
        for text in (listed, searched):
            for secret in ("SECRET_PRIVATE_LINE", "SECRET_ENV_LINE", "SECRET_FOLDER_LINE", "key-material.txt"):
                assert secret not in text
        result = list_files(access, str(root), depth=2)
        assert result["hidden"] is True
        assert not any(entry["path"].rstrip().endswith(".") or entry["path"].endswith(" ") for entry in result["entries"])
        assert "a.txt" in listed  # the ordinary files are still there
        assert search_files(access, str(root), "plain")["matches"][0]["path"].endswith("a.txt")
    finally:
        raw_cleanup(os.path.dirname(str(root)))


@pytest.mark.medium
def test_b1_a_walk_leaves_out_a_name_that_windows_cannot_address_plainly_whatever_the_volume(repo, monkeypatch):
    """The names themselves can't be made on every volume: the walk is shown entries that have them."""
    touch(repo, "docs/ordinary.txt", "ORDINARY_TEXT\n")
    real_scandir = os.scandir

    class Entry:
        def __init__(self, name, folder):
            self.name, self.path = name, os.path.join(folder, name)

        def is_symlink(self):
            return False

        def is_junction(self):
            return False

        def is_dir(self, follow_symlinks=True):
            return False

        def is_file(self, follow_symlinks=True):
            return True

        def stat(self, follow_symlinks=True):
            return os.stat(self.path)

    class Scan:
        def __init__(self, folder):
            self._real = real_scandir(folder)
            self._extra = [Entry(name, folder) for name in ("shadow.txt.", "twin ", "NUL", "con.txt", "com1")] \
                if folder.endswith("docs") else []

        def __enter__(self):
            return iter([*self._real.__enter__(), *self._extra])

        def __exit__(self, *exc):
            return self._real.__exit__(*exc)

    monkeypatch.setattr(files.os, "scandir", lambda folder: Scan(folder))
    access = make_access(repo)
    result = list_files(access, str(repo / "docs"))
    assert [Path(e["path"]).name for e in result["entries"]] == ["deep", "guide.md", "ordinary.txt"]
    assert result["hidden"] is True  # the five odd names were left out
    assert search_files(access, str(repo / "docs"), "ORDINARY")["hidden"] is True


@pytest.mark.medium
def test_b1_read_text_never_opens_such_a_name_even_if_handed_one(tmp_path):
    skipped = {"too_large": 0, "binary": 0, "unreadable": 0}
    path = tmp_path / "plain.txt"
    path.write_text("hello", encoding="utf-8")
    for name in ("plain.txt.", "plain.txt ", "NUL", "con.log"):
        assert files._read_text(str(tmp_path / name), skipped) is None
    assert skipped["unreadable"] == 4
    assert files._read_text(str(path), skipped) == "hello"


@pytest.mark.parametrize("pattern,text,expected", [
    ("*.py", "a.py", True), ("*.py", "A.PY", True), ("*.py", "a.pyc", False), ("?.py", "ab.py", False),
    ("?.py", "a.py", True), ("a*c", "abc", True), ("a*c", "ac", True), ("a*c", "abd", False),
    ("*a*b*c*", "xaxbxcx", True), ("*a*b*c*", "xaxcxbx", False), ("[a].py", "[a].py", True), ("[a].py", "a.py", False),
    ("a.b(c)", "a.b(c)", True), ("a.b", "aXb", False), ("**", "anything", True), ("*", "", True), ("?", "", False),
    ("a**b", "a-b", True), ("x" * 5 + "*", "xxxxxyz", True), ("*é*", "CAFÉ.txt", True),
])
def test_s1_wildcard_cases(pattern, text, expected):
    assert files._name_matches(pattern, text) is expected


@pytest.mark.medium
def test_s1_a_pattern_made_to_backtrack_returns_at_once(home, tmp_path):
    root = real(tmp_path) / "work" / "backtrack"
    touch(root, "a" * 60 + ".txt", "needle\n")
    touch(root, "plain.txt", "needle\n")
    access = make_access(root)
    started = time.monotonic()
    result = search_files(access, str(root), "needle", name="*a" * 14 + "*b")
    assert time.monotonic() - started < 2.0 and result["matches"] == []
    started = time.monotonic()
    hit = search_files(access, str(root), "needle", name="*a" * 14 + "*t")
    assert time.monotonic() - started < 2.0 and len(hit["matches"]) == 1  # ends in t: the long name matches
    long_pattern = "*a" * 99 + "*"
    assert files._name_matches(long_pattern, "a" * 255) is True
    assert files._name_matches("*a" * 99 + "b", "a" * 255) is False


def test_s1_no_regular_expression_is_built_from_the_models_pattern():
    assert not hasattr(files, "_name_regex")
    import inspect

    assert "re.compile" not in inspect.getsource(files._name_matches)


@pytest.mark.medium
@windows_only
@pytest.mark.parametrize("name", ["NUL", "nul", "Nul.txt", "CON", "prn", "AUX.log", "COM1", "com9.x", "LPT1", "lpt9", "CONIN$", "nul "])
def test_s2_a_device_name_anywhere_in_a_path_is_a_refusal_with_the_single_line(repo, access, name):
    for path in (repo / name, repo / "docs" / name, repo / name / "deeper"):
        refused_both(access, str(path))


@pytest.mark.medium
@windows_only
def test_s2_a_device_name_is_a_refusal_through_the_service_with_one_on_refusal(repo, access):
    from src.middleman.service import MiddlemanToolService

    told = []
    service = MiddlemanToolService()
    try:
        token = service.open_session("agy", access, lambda tool, detail: told.append((tool, detail)))
        for tool, args in (("list_files", {"folder": str(repo / "NUL")}),
                           ("search_files", {"folder": str(repo / "docs" / "nul"), "text": "x"})):
            result = service.call(token, tool, args)
            assert result == {"refused": files.REASON_NOT_ALLOWED}
        assert [t for t, _ in told] == ["list_files", "search_files"]
    finally:
        service.shutdown()


@pytest.mark.medium
@windows_only
def test_s2_a_stray_file_named_nul_does_not_break_listing_or_searching_its_folder(home, tmp_path):
    root = real(tmp_path) / "work" / "stray"
    touch(root, "docs/a.txt", "hello\n")
    try:
        raw_make(os.path.join(root, "nul"), text="stray\n")
        raw_make(os.path.join(root, "docs", "aux.txt"), text="stray\n")
        access = make_access(root)
        listed = list_files(access, str(root), depth=2)
        assert rels(listed, root) == ["docs", "docs/a.txt"] and listed["hidden"] is True
        found = search_files(access, str(root), "hello")
        assert [m["line"] for m in found["matches"]] == [1] and found["hidden"] is True
        assert "DEVICE_DECOY" not in json.dumps([listed, found])
        assert search_files(access, str(root), "DEVICE_DECOY")["matches"] == []
    finally:
        raw_cleanup(os.path.dirname(str(root)))


@pytest.mark.medium
def test_s2_a_path_that_cannot_be_compared_is_excluded_not_an_error(repo, access, monkeypatch):
    rules = files._Rules(access)
    path = str(repo / "docs" / "a.txt")
    assert rules.path_excluded(path, False) is False
    assert rules.entry_excluded(path, "a.txt", False, False) is False

    def broken(*args, **kwargs):
        raise ValueError("path is on mount '\\\\.\\NUL', start on mount 'C:'")

    monkeypatch.setattr(files.os.path, "relpath", broken)
    assert rules.path_excluded(path, False) is True
    assert rules.entry_excluded(path, "a.txt", False, False) is True
    with pytest.raises(Refused):
        list_files(access, str(repo / "docs"))  # a refusal, never an exception from relpath


@pytest.mark.medium
def test_n4_a_symlink_part_of_a_path_that_lands_inside_the_root_is_refused(repo, access, monkeypatch):
    """Where this account can't make a symlink, `os.lstat` is told that one part of the path is one (the
    junction half of `_through_link` is covered by the real junction tests)."""
    touch(repo, "docs/deep/inside.txt", "INSIDE_TEXT\n")
    real_lstat = os.lstat
    linked = os.path.normcase(str(repo / "docs"))

    def lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if os.path.normcase(os.path.normpath(str(path))) == linked:
            return SimpleNamespace(st_mode=stat_module.S_IFLNK | 0o777, st_ino=info.st_ino, st_dev=info.st_dev)
        return info

    served = list_files(access, str(repo / "docs" / "deep"))  # not yet a link: served
    assert "inside.txt" in [Path(e["path"]).name for e in served["entries"]]
    monkeypatch.setattr(files.os, "lstat", lstat)
    for path in (repo / "docs", repo / "docs" / "deep", repo / "docs" / "deep" / "inside.txt"):
        refused_both(access, str(path))  # the path lands inside the root, and is still refused
    assert files._through_link(str(repo / "docs" / "deep")) is True
    assert files._through_link(str(repo / "src")) is False


# ---- read_file tests --------------------------------------------------------------------------------


@pytest.mark.medium
def test_read_file_serves_allowed_files_and_contents(repo, access):
    result = read_file(access, str(repo / "README.md"))
    assert result == {"path": str(repo / "README.md"), "content": "hello\nWorld\n"}

    src_result = read_file(access, str(repo / "src" / "app.py"))
    assert src_result == {"path": str(repo / "src" / "app.py"), "content": "print('hi')\n# TODO: fix\n"}

    empty_path = touch(repo, "docs/empty.txt", "")
    empty_result = read_file(access, str(empty_path))
    assert empty_result == {"path": str(empty_path), "content": ""}


@pytest.mark.medium
def test_read_file_refuses_denied_paths_secrets_and_ignores(repo, access):
    for denied_rel in (".env", ".git/config", "secrets/key.txt", "secrets/inner/more.txt", "cert.pem", "private.txt"):
        with pytest.raises(Refused) as info:
            read_file(access, str(repo / denied_rel))
        assert info.value.reason == files.REASON_NOT_ALLOWED, denied_rel


@pytest.mark.medium
def test_read_file_refuses_outside_and_sibling_paths(repo, access):
    with pytest.raises(Refused) as info:
        read_file(access, str(repo.parent / "repo-private" / "notes.txt"))
    assert info.value.reason == files.REASON_NOT_ALLOWED

    with pytest.raises(Refused) as info:
        read_file(access, "C:\\Windows\\System32\\drivers\\etc\\hosts")
    assert info.value.reason == files.REASON_NOT_ALLOWED


@pytest.mark.medium
def test_read_file_refuses_missing_path(repo, access):
    with pytest.raises(Refused) as info:
        read_file(access, str(repo / "does_not_exist.txt"))
    assert info.value.reason == files.REASON_NOT_FOUND


@pytest.mark.medium
def test_read_file_refuses_folder(repo, access):
    with pytest.raises(Refused) as info:
        read_file(access, str(repo / "src"))
    assert info.value.reason == files.REASON_NOT_A_FILE


@pytest.mark.medium
def test_read_file_refuses_non_absolute_path(access):
    for bad in ("README.md", "src/app.py", "", "   "):
        with pytest.raises(Refused) as info:
            read_file(access, bad)
        assert info.value.reason == files.REASON_NOT_ABSOLUTE


@pytest.mark.medium
def test_read_file_refuses_binary_files(repo, access):
    bin_file = touch(repo, "data.bin", b"hello\x00world\x01\x02")
    with pytest.raises(Refused) as info:
        read_file(access, str(bin_file))
    assert info.value.reason == files.REASON_NOT_ALLOWED


@pytest.mark.medium
def test_read_file_size_limits_and_max_bytes(repo, access):
    # Oversized file returns the first MAX_FILE_BYTES with a truncation note
    total_big = files.MAX_FILE_BYTES + 10
    big = touch(repo, "big.txt", "a" * total_big)
    big_res = read_file(access, str(big))
    assert big_res["content"] == "a" * files.MAX_FILE_BYTES
    assert big_res["truncated"] is True
    assert big_res["total_bytes"] == total_big
    assert str(total_big) in big_res["note"]

    # Respects custom max_bytes
    sample = str(repo / "README.md")
    cut_res = read_file(access, sample, max_bytes=3)
    assert cut_res["content"] == "hel"
    assert cut_res["truncated"] is True
    assert cut_res["total_bytes"] == len(b"hello\nWorld\n")
    assert str(len(b"hello\nWorld\n")) in cut_res["note"]

    ok_sample = read_file(access, sample, max_bytes=50)
    assert ok_sample["content"] == "hello\nWorld\n"

    # Invalid max_bytes arguments
    for bad_bytes in (-1, 0, files.MAX_FILE_BYTES + 1, "bad", True, False):
        with pytest.raises(InvalidArguments):
            read_file(access, sample, max_bytes=bad_bytes)


@pytest.mark.medium
def test_read_file_truncates_oversized_without_splitting_utf8(repo, access):
    # "hi😀!" is 2 + 4 + 1 = 7 UTF-8 bytes; cutting at 4 bytes must keep "hi" and not split 😀.
    utf8_file = touch(repo, "emoji.txt", "hi😀!".encode("utf-8"))
    res = read_file(access, str(utf8_file), max_bytes=4)
    assert res["content"] == "hi"
    assert res["truncated"] is True
    assert res["total_bytes"] == 7
    assert "2 of 7" in res["note"]


@pytest.mark.medium
def test_read_file_refuses_binary_with_nul_after_max_bytes(repo, access):
    bin_file = touch(repo, "late_nul.dat", b"HEADER_ASCII\x00\x01\x02" + b"A" * 200)
    with pytest.raises(Refused) as info:
        read_file(access, str(bin_file), max_bytes=6)
    assert info.value.reason == files.REASON_NOT_ALLOWED


@pytest.mark.medium
def test_read_text_calls_lstat_and_is_junction_once_per_file(repo, monkeypatch):
    target = touch(repo, "docs/single_stat.txt", "hello\n")
    target_norm = os.path.normcase(os.path.normpath(str(target)))
    real_lstat = os.lstat
    real_is_junction = files._is_junction
    lstat_count = 0
    junction_count = 0
    in_junction = False

    def counting_lstat(path, *args, **kwargs):
        nonlocal lstat_count
        if not in_junction and os.path.normcase(os.path.normpath(str(path))) == target_norm:
            lstat_count += 1
        return real_lstat(path, *args, **kwargs)

    def counting_is_junction(path):
        nonlocal junction_count, in_junction
        if os.path.normcase(os.path.normpath(str(path))) == target_norm:
            junction_count += 1
        in_junction = True
        try:
            return real_is_junction(path)
        finally:
            in_junction = False

    # Reason: count lstat and junction checks on the target file to verify _read_text stats each file once.
    monkeypatch.setattr(files.os, "lstat", counting_lstat)
    monkeypatch.setattr(files, "_is_junction", counting_is_junction)
    skipped = {"too_large": 0, "binary": 0, "unreadable": 0}
    assert files._read_text(str(target), skipped) == "hello\n"
    assert lstat_count == 1
    assert junction_count == 1


@pytest.mark.medium
def test_read_file_refuses_symlink_or_junction(repo, access, monkeypatch):
    touch(repo, "docs/deep/target.txt", "INSIDE\n")
    real_lstat = os.lstat
    linked = os.path.normcase(str(repo / "docs" / "deep" / "target.txt"))

    def lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if os.path.normcase(os.path.normpath(str(path))) == linked:
            return SimpleNamespace(st_mode=stat_module.S_IFLNK | 0o777, st_ino=info.st_ino, st_dev=info.st_dev)
        return info

    monkeypatch.setattr(files.os, "lstat", lstat)
    with pytest.raises(Refused) as info:
        read_file(access, str(repo / "docs" / "deep" / "target.txt"))
    assert info.value.reason == files.REASON_NOT_ALLOWED


@pytest.mark.medium
def test_read_file_through_tool_service(repo, access):
    from src.middleman.service import MiddlemanToolService

    told = []
    service = MiddlemanToolService()
    try:
        # Pi gets read_file; agy uses native read
        pi_token = service.open_session("pi", access, lambda tool, detail: told.append((tool, detail)))
        assert pi_token is not None
        # Allowed read
        res = service.call(pi_token, "read_file", {"path": str(repo / "README.md")})
        assert res == {"path": str(repo / "README.md"), "content": "hello\nWorld\n"}
        # Refused read (denied file)
        denied_res = service.call(pi_token, "read_file", {"path": str(repo / ".env")})
        assert denied_res == {"refused": files.REASON_NOT_ALLOWED}
        assert [t for t, _ in told] == ["read_file"]

        # AGY does not get read_file in MCP
        agy_token = service.open_session("agy", access)
        assert "read_file" not in [s.name for s in service.tools_for(agy_token)]
    finally:
        service.shutdown()
