"""Recursive filesystem enumeration for SentinelLite.

Per PROJECT_SPEC.md section 8 (Filesystem Scanning):
    - Recursively traverse the selected directory; all files are included
      by default.
    - Directories themselves are not hashed -- only files.
    - Symbolic links are not followed (see ``Design decision`` below).
    - A permission error (or any other unreadable file) must not terminate
      the scan; it is recorded and enumeration continues.

Design decision -- symbolic links (PROJECT_SPEC.md section 8.2):
    This MVP does not follow symbolic links, for both directories and
    individual files. Following symlinked directories risks infinite
    recursion (a link that points back at an ancestor) and can silently
    pull files from outside the monitored root into the baseline, which
    would be surprising for an integrity-monitoring tool. Symlinked files
    are skipped for the same "stay inside the monitored root" reasoning.
    Windows folder junctions are treated the same way. Python does not count
    them as symbolic links, yet they redirect to another folder just the
    same; a user's Documents folder normally contains several ("My Music",
    "My Pictures", ...) that no one is allowed to open.
    This is documented rather than "explicitly determined to be safe", so
    per the spec the conservative default (do not follow) applies.

Design decision -- long Windows paths:
    Windows normally refuses paths longer than about 260 characters and says
    they do not exist, which looks the same as a folder deleted mid-scan. Such
    folders would be left out without any notice. The walk therefore uses the
    extended-length form of the root (``\\\\?\\C:\\...``), which has no such
    limit and also reaches names ending in a dot or a space.

This module only enumerates and hashes files into FileRecord/FileError
objects -- it has no baseline or comparison logic (that lives in
core.baseline and core.scanner).
"""

from __future__ import annotations

import logging
import ntpath
import os
from pathlib import Path
from typing import Callable, Iterator

from core.hasher import calculate_sha256
from core.models import FileError, FileRecord

logger = logging.getLogger(__name__)

#: Optional callback invoked just before each file is read:
#: (files_already_processed, relative_path_about_to_be_read) -> None.
ProgressCallback = Callable[[int, str], None]

#: Recorded for a file whose name is not valid Unicode (see ``scan_directory``).
UNSUPPORTED_NAME_MESSAGE = "Its name contains characters that SentinelLite cannot save, so it was not checked."


def _is_link(path: Path) -> bool:
    """Return True for a symbolic link or a Windows folder junction.

    A path that cannot be examined counts as no link, so that reading it then
    fails and is recorded as an error. ``Path.is_symlink`` is not used because
    in Python 3.12 it raises instead, which would end the whole scan.
    """
    return os.path.islink(path) or path.is_junction()


def _extended_length_path(path: str) -> str:
    """Return the Windows extended-length form of ``path``, which must be absolute."""
    path = ntpath.normpath(path)
    if path.startswith("\\\\?\\") or path.startswith("\\\\.\\"):
        return path
    if path.startswith("\\\\"):  # network share
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _storable(relative_path: str) -> str:
    """Return ``relative_path`` with any characters UTF-8 cannot encode escaped."""
    return relative_path.encode("utf-8", "backslashreplace").decode("utf-8")


def _require_root(root: Path) -> None:
    """Raise ``NotADirectoryError`` if the monitored folder is not there.

    Also called during the walk: once a drive is unplugged or a network share
    drops, everything on it looks deleted, although nothing was checked.
    """
    if not root.is_dir():
        raise NotADirectoryError(f"Monitored folder is not available: {root}")


def _is_gone(path: Path) -> bool:
    """Return True only if ``path`` certainly no longer exists.

    ``os.path.exists`` will not do: it also returns False when the path merely
    cannot be examined.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _iter_file_paths(root: Path, errors: list[FileError]) -> Iterator[Path]:
    """Yield every regular file under ``root``, recursively.

    Symbolic links and Windows junctions are not followed -- see the
    module-level "Design decision" note above. A subdirectory that cannot
    be listed (e.g. permission denied) is logged and appended to ``errors``
    rather than aborting enumeration. If ``root`` itself cannot be listed
    the error is raised: there is no meaningful partial result.
    """

    def _on_walk_error(error: OSError) -> None:
        logger.warning("Cannot list directory %s: %s", error.filename, error)
        if error.filename is None or Path(error.filename) == root:
            raise error
        if isinstance(error, FileNotFoundError):
            _require_root(root)
            return  # removed mid-scan: its files really are gone
        relative_path = _storable(Path(error.filename).relative_to(root).as_posix())
        errors.append(FileError(path=relative_path, message=str(error), is_directory=True))

    for dirpath, dirnames, filenames in os.walk(root, onerror=_on_walk_error, followlinks=False):
        current_dir = Path(dirpath)

        # Do not descend into linked subdirectories. os.walk skips symlinks
        # by itself, but would follow junctions.
        linked = {name for name in dirnames if _is_link(current_dir / name)}
        for name in sorted(linked):
            logger.info("Skipping linked folder (not followed): %s", current_dir / name)
        dirnames[:] = [name for name in dirnames if name not in linked]

        for name in filenames:
            file_path = current_dir / name
            if _is_link(file_path):
                logger.info("Skipping link (not followed): %s", file_path)
                continue
            yield file_path


def scan_directory(
    root: Path,
    progress_callback: ProgressCallback | None = None,
    chunk_size: int | None = None,
) -> tuple[list[FileRecord], list[FileError]]:
    """Recursively enumerate and hash every file under ``root``.

    Args:
        root: Directory to scan. Must exist and be a directory.
        progress_callback: Optional callback invoked just before each file
            is read, receiving the number of files already processed and the
            path, relative to ``root``, of the one about to be read. Calling
            it first means that a large file is named while it is being
            hashed, not once it is done. Intended for GUI progress display
            (PROJECT_SPEC.md section 13); this module has no GUI
            dependency itself.
        chunk_size: Optional override for the hashing chunk size, in bytes.
            Defaults to ``core.hasher``'s default (1 MiB) when omitted.

    Returns:
        A tuple ``(records, errors)``:
            - ``records``: a ``FileRecord`` for every file that was
              successfully hashed, with ``path`` relative to ``root``
              using forward slashes.
            - ``errors``: a ``FileError`` for every file that could not be
              read (e.g. permission denied) and every
              subdirectory that could not be listed (``is_directory``), in
              the same relative-path form. These do not stop the scan.
              A file or folder deleted mid-scan is in neither list.
              A file whose name is not valid Unicode is also listed, with
              the name escaped: neither the database nor the exports can
              hold such a name, and one must not make the whole scan fail.

    Raises:
        NotADirectoryError: If ``root`` does not exist, is not a
            directory, or disappears before the scan ends (e.g. its drive
            was disconnected). Partial results would report unchecked files
            as deleted, so this is not swallowed into ``errors``.
        OSError: If ``root`` exists but cannot be listed.
    """
    requested_root = root
    root = Path(root)
    if os.name == "nt":
        root = Path(_extended_length_path(os.path.abspath(root)))
    if not root.is_dir():
        raise NotADirectoryError(f"Not a directory: {requested_root}")

    records: list[FileRecord] = []
    errors: list[FileError] = []
    processed = 0

    hash_kwargs = {} if chunk_size is None else {"chunk_size": chunk_size}

    for file_path in _iter_file_paths(root, errors):
        original_path = file_path.relative_to(root).as_posix()
        relative_path = _storable(original_path)
        if progress_callback is not None:
            progress_callback(processed, relative_path)

        if relative_path != original_path:
            logger.warning("Cannot check file with an unsupported name: %s", relative_path)
            errors.append(FileError(path=relative_path, message=UNSUPPORTED_NAME_MESSAGE))
        else:
            try:
                stat_result = file_path.stat()
                digest = calculate_sha256(file_path, **hash_kwargs)
            except OSError as error:
                if isinstance(error, FileNotFoundError) and _is_gone(file_path):
                    _require_root(root)
                    # Deleted since its folder was listed. Left out like any
                    # other missing file, so a baselined one becomes DELETED.
                    logger.info("File was deleted during the scan: %s", file_path)
                else:
                    logger.warning("Could not read file %s: %s", file_path, error)
                    errors.append(FileError(path=relative_path, message=str(error)))
            else:
                records.append(
                    FileRecord(
                        path=relative_path,
                        sha256=digest,
                        size=stat_result.st_size,
                        modified_time=stat_result.st_mtime,
                    )
                )

        processed += 1

    _require_root(root)
    return records, errors
