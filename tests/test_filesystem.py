"""Tests for core.filesystem (PROJECT_SPEC.md section 8 / Run 2).

Covers recursive enumeration, FileRecord production, permission-error
handling (the scan continues after an inaccessible file), and that
symbolic links are not followed.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import PureWindowsPath

import pytest

from core import filesystem
from core.filesystem import _extended_length_path, scan_directory
from core.models import FileError, FileRecord


def _write(path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_scan_directory_enumerates_nested_files(tmp_path):
    _write(tmp_path / "file1.txt", b"one")
    _write(tmp_path / "Documents" / "notes.txt", b"two")
    _write(tmp_path / "Config" / "settings.ini", b"three")

    records, errors = scan_directory(tmp_path)

    assert errors == []
    paths = {record.path for record in records}
    assert paths == {"file1.txt", "Documents/notes.txt", "Config/settings.ini"}


def test_scan_directory_produces_correct_file_records(tmp_path):
    content = b"hello world"
    _write(tmp_path / "file1.txt", content)

    records, errors = scan_directory(tmp_path)

    assert errors == []
    assert len(records) == 1
    record = records[0]
    assert isinstance(record, FileRecord)
    assert record.path == "file1.txt"
    assert record.sha256 == hashlib.sha256(content).hexdigest()
    assert record.size == len(content)
    assert record.modified_time == pytest.approx((tmp_path / "file1.txt").stat().st_mtime)


def test_scan_directory_uses_forward_slashes_for_relative_paths(tmp_path):
    _write(tmp_path / "a" / "b" / "c.txt", b"data")

    records, _errors = scan_directory(tmp_path)

    assert records[0].path == "a/b/c.txt"
    assert "\\" not in records[0].path


def test_scan_directory_continues_after_permission_error(tmp_path):
    if os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("Permission bits are not enforced for root or on Windows.")

    _write(tmp_path / "readable.txt", b"ok")
    blocked = tmp_path / "blocked.txt"
    _write(blocked, b"secret")
    blocked.chmod(0)

    try:
        records, errors = scan_directory(tmp_path)
    finally:
        blocked.chmod(stat.S_IRUSR | stat.S_IWUSR)

    readable_paths = {record.path for record in records}
    error_paths = {error.path for error in errors}

    assert "readable.txt" in readable_paths
    assert "blocked.txt" in error_paths
    assert isinstance(errors[0], FileError)


def test_scan_directory_continues_after_unlistable_directory(tmp_path, monkeypatch, caplog):
    """Exercises the ``os.walk`` ``onerror`` callback (a directory that
    cannot be listed) directly, so this branch is covered even in
    environments -- such as this container, which runs as root -- where a
    real chmod-based permission error is not enforced by the OS."""
    import core.filesystem as filesystem

    _write(tmp_path / "readable.txt", b"ok")

    real_walk = os.walk

    def fake_walk(root, onerror=None, **kwargs):
        if onerror is not None:
            onerror(OSError(13, "Permission denied", os.path.join(root, "Blocked")))
        yield from real_walk(root, onerror=onerror, **kwargs)

    monkeypatch.setattr(filesystem.os, "walk", fake_walk)

    with caplog.at_level("WARNING"):
        records, errors = scan_directory(tmp_path)

    assert [(error.path, error.is_directory) for error in errors] == [("Blocked", True)]
    assert {record.path for record in records} == {"readable.txt"}
    assert any("Cannot list directory" in message for message in caplog.messages)


def _deny_listing(monkeypatch, denied, error_type=PermissionError):
    real_scandir = os.scandir

    def fake_scandir(path):
        # On Windows the scan uses extended-length paths.
        if os.fspath(path).removeprefix("\\\\?\\") == str(denied):
            raise error_type(13, "denied", os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", fake_scandir)


def test_scan_directory_raises_when_root_cannot_be_listed(tmp_path, monkeypatch):
    """An unreadable root must not look like an empty folder."""
    _deny_listing(monkeypatch, tmp_path)
    with pytest.raises(PermissionError):
        scan_directory(tmp_path)


def test_scan_directory_ignores_folder_removed_mid_scan(tmp_path, monkeypatch):
    _write(tmp_path / "gone" / "a.txt", b"a")
    _deny_listing(monkeypatch, tmp_path / "gone", FileNotFoundError)
    assert scan_directory(tmp_path) == ([], [])


def test_scan_directory_leaves_out_file_removed_mid_scan(tmp_path):
    _write(tmp_path / "gone.txt", b"a")
    _write(tmp_path / "kept.txt", b"b")

    records, errors = scan_directory(
        tmp_path, progress_callback=lambda *_: (tmp_path / "gone.txt").unlink(missing_ok=True)
    )

    assert [record.path for record in records] == ["kept.txt"]
    assert errors == []


def test_scan_directory_reports_file_that_exists_but_is_not_found_when_read(tmp_path, monkeypatch):
    """Only a file that is really gone may be left out without an error."""
    _write(tmp_path / "odd.txt", b"a")

    def fake_hash(file_path, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", str(file_path))

    monkeypatch.setattr(filesystem, "calculate_sha256", fake_hash)

    records, errors = scan_directory(tmp_path)

    assert records == []
    assert [error.path for error in errors] == ["odd.txt"]


def test_scan_directory_records_error_for_unreadable_file(tmp_path, monkeypatch):
    """Exercises the OSError-during-hashing branch (PROJECT_SPEC.md
    section 7.3 / 8.3) via a monkeypatched hasher rather than a real
    permission error, for the same root-user reason as above."""
    import core.filesystem as filesystem

    _write(tmp_path / "readable.txt", b"ok")
    _write(tmp_path / "blocked.txt", b"secret")

    real_hash = filesystem.calculate_sha256

    def fake_hash(file_path, **kwargs):
        if file_path.name == "blocked.txt":
            raise PermissionError(13, "Permission denied", str(file_path))
        return real_hash(file_path, **kwargs)

    monkeypatch.setattr(filesystem, "calculate_sha256", fake_hash)

    records, errors = scan_directory(tmp_path)

    readable_paths = {record.path for record in records}
    error_paths = {error.path for error in errors}

    assert readable_paths == {"readable.txt"}
    assert error_paths == {"blocked.txt"}
    assert isinstance(errors[0], FileError)
    assert "Permission denied" in errors[0].message


def test_scan_directory_does_not_follow_symlinked_directories(tmp_path):
    if os.name == "nt":
        pytest.skip("Symlinks require elevated privileges on Windows.")

    monitored = tmp_path / "monitored"
    outside = tmp_path / "outside"
    _write(monitored / "inside.txt", b"inside")
    _write(outside / "secret.txt", b"outside data")

    try:
        (monitored / "link_to_outside").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment.")

    records, _errors = scan_directory(monitored)

    paths = {record.path for record in records}
    assert paths == {"inside.txt"}


def test_scan_directory_does_not_follow_symlinked_files(tmp_path):
    if os.name == "nt":
        pytest.skip("Symlinks require elevated privileges on Windows.")

    target = tmp_path / "real.txt"
    _write(target, b"real content")
    link = tmp_path / "monitored" / "link.txt"
    link.parent.mkdir(parents=True, exist_ok=True)

    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment.")

    records, _errors = scan_directory(tmp_path / "monitored")

    assert records == []


def test_scan_directory_reports_progress(tmp_path):
    _write(tmp_path / "a.txt", b"a")
    _write(tmp_path / "b.txt", b"b")

    progress_calls = []
    scan_directory(tmp_path, progress_callback=lambda count, path: progress_calls.append((count, path)))

    assert [count for count, _path in progress_calls] == [0, 1]


def test_progress_names_a_file_before_it_is_read(tmp_path, monkeypatch):
    """A large file must be named while it is being hashed, not afterwards."""
    (tmp_path / "big.iso").write_text("x")
    events = []
    monkeypatch.setattr(filesystem, "calculate_sha256", lambda path: events.append("hashed") or "0" * 64)
    scan_directory(tmp_path, progress_callback=lambda count, path: events.append((count, path)))

    assert events == [(0, "big.iso"), "hashed"]


def test_scan_directory_rejects_non_directory(tmp_path):
    file_path = tmp_path / "not_a_dir.txt"
    _write(file_path, b"data")

    with pytest.raises(NotADirectoryError):
        scan_directory(file_path)


def test_scan_directory_empty_directory_returns_no_records(tmp_path):
    records, errors = scan_directory(tmp_path)

    assert records == []
    assert errors == []


def test_scan_directory_does_not_follow_windows_junctions(tmp_path, monkeypatch):
    """os.walk follows junctions and is_symlink() is False for them, so they
    need their own check. Simulated, as only Windows has real ones."""
    _write(tmp_path / "inside.txt", b"inside")
    _write(tmp_path / "My Music" / "song.mp3", b"from another folder")
    monkeypatch.setattr(type(tmp_path), "is_junction", lambda self: self.name == "My Music")

    records, errors = scan_directory(tmp_path)

    assert {record.path for record in records} == {"inside.txt"}
    assert errors == []


@pytest.mark.skipif(os.name != "nt", reason="Junctions exist only on Windows.")
def test_scan_directory_does_not_follow_real_junction(tmp_path):
    import _winapi

    _write(tmp_path / "outside" / "secret.txt", b"outside data")
    _write(tmp_path / "monitored" / "inside.txt", b"inside")
    _winapi.CreateJunction(str(tmp_path / "outside"), str(tmp_path / "monitored" / "link"))

    records, errors = scan_directory(tmp_path / "monitored")

    assert {record.path for record in records} == {"inside.txt"}
    assert errors == []


@pytest.mark.parametrize(
    "path, expected",
    [
        ("C:\\Users\\Me", "\\\\?\\C:\\Users\\Me"),
        ("C:/Users/Me", "\\\\?\\C:\\Users\\Me"),
        ("C:\\", "\\\\?\\C:\\"),
        ("\\\\server\\share\\docs", "\\\\?\\UNC\\server\\share\\docs"),
        ("\\\\?\\C:\\Users\\Me", "\\\\?\\C:\\Users\\Me"),
    ],
)
def test_extended_length_path(path, expected):
    result = _extended_length_path(path)

    assert result == expected
    # Stored paths are relative to the root, so the prefix must not leak in.
    child = PureWindowsPath(result) / "sub" / "a.txt"
    assert child.relative_to(PureWindowsPath(result)).as_posix() == "sub/a.txt"


@pytest.mark.skipif(os.name != "nt", reason="The path length limit exists only on Windows.")
def test_scan_directory_includes_paths_beyond_the_windows_limit(tmp_path):
    names = ["d" * 100] * 3
    deep = _extended_length_path(str(tmp_path.joinpath(*names)))
    os.makedirs(deep)
    with open(os.path.join(deep, "deep.txt"), "wb") as file:
        file.write(b"deep")

    records, errors = scan_directory(tmp_path)

    assert errors == []
    assert [record.path for record in records] == ["/".join([*names, "deep.txt"])]


def _make_folders(root) -> None:
    _write(root / "top.txt", b"top")
    for name in ("a", "b", "c"):
        _write(root / name / "file.txt", b"content")


def test_scan_directory_fails_when_root_disappears_mid_scan(tmp_path):
    """A disconnected drive must not make unchecked files look deleted."""
    root = tmp_path / "Monitored"
    _make_folders(root)

    with pytest.raises(NotADirectoryError):
        scan_directory(root, progress_callback=lambda *_: root.exists() and root.rename(tmp_path / "away"))


def test_scan_directory_fails_when_root_disappears_during_last_folder(tmp_path):
    """No folder is left to list here, so only the check after the walk notices."""
    root = tmp_path / "Monitored"
    _write(root / "only.txt", b"content")

    with pytest.raises(NotADirectoryError):
        scan_directory(root, progress_callback=lambda *_: root.rename(tmp_path / "away"))


def test_scan_directory_continues_when_a_file_cannot_be_examined(tmp_path, monkeypatch):
    """Finding out whether a file is a link can itself fail, e.g. on a damaged disk."""
    _write(tmp_path / "readable.txt", b"ok")
    _write(tmp_path / "damaged.txt", b"data")
    real_lstat, real_stat = os.lstat, os.stat

    def failing(real):
        def call(path, *args, **kwargs):
            if str(path).endswith("damaged.txt"):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)

        return call

    monkeypatch.setattr(os, "lstat", failing(real_lstat))
    monkeypatch.setattr(os, "stat", failing(real_stat))

    records, errors = scan_directory(tmp_path)

    assert [record.path for record in records] == ["readable.txt"]
    assert [error.path for error in errors] == ["damaged.txt"]
