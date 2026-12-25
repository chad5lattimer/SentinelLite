"""Tests for reports.exporter (PROJECT_SPEC.md section 15, section 19 - Reports).

Covers:
    - CSV generation with the exact column order from section 15.1.
    - JSON generation with the exact shape from section 15.2.
    - Correct summary counts.
    - Correct file paths.
    - Valid JSON syntax.

These tests operate purely on ``core.scanner.ScanResult`` objects -- no
GUI, filesystem scan, or database is involved (section 5's GUI/core/
storage separation extends naturally to reports).
"""

from __future__ import annotations

import codecs
import csv
import json
from pathlib import Path

import pytest

from core.models import ScanStatus
from core.scanner import ScanResult
from reports.exporter import CSV_FIELDNAMES, default_export_filename, export_csv, export_json

_RESULTS = [
    ScanResult(
        path="modified.txt",
        status=ScanStatus.MODIFIED,
        baseline_hash="a" * 64,
        current_hash="b" * 64,
        size=10,
    ),
    ScanResult(
        path="new.txt",
        status=ScanStatus.NEW,
        baseline_hash=None,
        current_hash="c" * 64,
        size=5,
    ),
    ScanResult(
        path="deleted.txt",
        status=ScanStatus.DELETED,
        baseline_hash="d" * 64,
        current_hash=None,
        size=3,
    ),
    ScanResult(
        path="unchanged.txt",
        status=ScanStatus.UNCHANGED,
        baseline_hash="e" * 64,
        current_hash="e" * 64,
        size=7,
    ),
    ScanResult(
        path="locked.txt",
        status=ScanStatus.ERROR,
        baseline_hash="f" * 64,
        current_hash=None,
        size=None,
        error_message="Permission denied",
    ),
]


def test_default_export_filename_is_filesystem_safe():
    name = default_export_filename(scan_id=12, timestamp="2026-09-08T12:15:00+00:00", extension="csv")
    assert name == "sentinellite_scan_12_2026-09-08T121500Z.csv"
    assert ":" not in name


def test_export_csv_writes_header_and_exact_column_order(tmp_path):
    destination = tmp_path / "export.csv"
    result = export_csv(_RESULTS, destination, timestamp="2026-09-08T12:15:00+00:00")

    assert result == destination
    with destination.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.reader(file)
        header = next(reader)

    assert header == list(CSV_FIELDNAMES)
    assert header == ["status", "path", "baseline_hash", "current_hash", "size", "timestamp"]


def test_export_csv_contains_correct_paths_and_statuses(tmp_path):
    destination = tmp_path / "export.csv"
    export_csv(_RESULTS, destination, timestamp="2026-09-08T12:15:00+00:00")

    with destination.open(newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))

    by_path = {row["path"]: row for row in rows}
    assert len(rows) == len(_RESULTS)
    assert by_path["modified.txt"]["status"] == "MODIFIED"
    assert by_path["modified.txt"]["baseline_hash"] == "a" * 64
    assert by_path["modified.txt"]["current_hash"] == "b" * 64
    assert by_path["new.txt"]["baseline_hash"] == ""  # None -> empty, not "None"
    assert by_path["locked.txt"]["status"] == "ERROR"
    assert all(row["timestamp"] == "2026-09-08T12:15:00+00:00" for row in rows)


def test_export_csv_is_marked_as_utf8_so_excel_shows_accented_names(tmp_path):
    destination = tmp_path / "export.csv"
    path = "Résumé/日本語.txt"
    export_csv([ScanResult(path, ScanStatus.NEW, None, "a" * 64, 1)], destination)

    content = destination.read_bytes()
    assert content.startswith(codecs.BOM_UTF8)
    assert content.count(codecs.BOM_UTF8) == 1
    rows = list(csv.DictReader(content.decode("utf-8-sig").splitlines()))
    assert rows[0]["status"] == "NEW"
    assert rows[0]["path"] == path


def test_export_csv_creates_missing_parent_directory(tmp_path):
    destination = tmp_path / "exports" / "nested" / "export.csv"
    export_csv(_RESULTS, destination)
    assert destination.exists()


def test_export_json_is_valid_json_with_expected_shape(tmp_path):
    destination = tmp_path / "export.json"
    export_json(
        _RESULTS,
        destination,
        scan_id=42,
        timestamp="2026-09-08T12:15:00+00:00",
        root_directory="/monitored",
    )

    with destination.open(encoding="utf-8") as file:
        payload = json.load(file)  # raises if not valid JSON

    assert payload["scan_id"] == 42
    assert payload["timestamp"] == "2026-09-08T12:15:00+00:00"
    assert payload["root_directory"] == "/monitored"
    assert payload["summary"] == {
        "modified": 1,
        "new": 1,
        "deleted": 1,
        "unchanged": 1,
        "errors": 1,
    }
    assert len(payload["results"]) == len(_RESULTS)


def test_export_json_results_preserve_paths_and_fields(tmp_path):
    destination = tmp_path / "export.json"
    export_json(
        _RESULTS,
        destination,
        scan_id=1,
        timestamp="2026-09-08T12:15:00+00:00",
        root_directory="/monitored",
    )

    payload = json.loads(destination.read_text(encoding="utf-8"))
    by_path = {row["path"]: row for row in payload["results"]}

    assert by_path["modified.txt"]["status"] == "MODIFIED"
    assert by_path["modified.txt"]["baseline_hash"] == "a" * 64
    assert by_path["modified.txt"]["current_hash"] == "b" * 64
    assert by_path["new.txt"]["baseline_hash"] is None
    assert by_path["locked.txt"]["status"] == "ERROR"
    assert by_path["locked.txt"]["error_message"] == "Permission denied"


def test_export_json_creates_missing_parent_directory(tmp_path):
    destination = tmp_path / "exports" / "nested" / "export.json"
    export_json(
        _RESULTS, destination, scan_id=1, timestamp="2026-09-08T12:15:00+00:00", root_directory="/monitored"
    )
    assert destination.exists()


def test_export_empty_results_still_produces_valid_files(tmp_path):
    csv_destination = tmp_path / "empty.csv"
    json_destination = tmp_path / "empty.json"

    export_csv([], csv_destination, timestamp="2026-09-08T12:15:00+00:00")
    export_json(
        [], json_destination, scan_id=1, timestamp="2026-09-08T12:15:00+00:00", root_directory="/monitored"
    )

    with csv_destination.open(newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    assert rows == []

    payload = json.loads(json_destination.read_text(encoding="utf-8"))
    assert payload["summary"] == {"modified": 0, "new": 0, "deleted": 0, "unchanged": 0, "errors": 0}
    assert payload["results"] == []


def _export(file_type: str, results, destination: Path) -> None:
    if file_type == "csv":
        export_csv(results, destination, timestamp="t")
    else:
        export_json(results, destination, scan_id=1, timestamp="t", root_directory="r")


class _FullDisk:
    """File wrapper that writes a little, then fails like a full disk."""

    def __init__(self, file) -> None:
        self._file = file
        self._writes = 0

    def __enter__(self):
        return self

    def __exit__(self, *_exc_info) -> None:
        self._file.close()

    def write(self, text: str) -> int:
        self._writes += 1
        if self._writes > 2:
            raise OSError(28, "No space left on device")
        return self._file.write(text)


@pytest.mark.parametrize("file_type", ["csv", "json"])
@pytest.mark.parametrize("earlier_report", [None, "earlier report"])
def test_failed_export_leaves_no_partial_file_and_keeps_earlier_report(
    tmp_path, monkeypatch, file_type, earlier_report
):
    destination = tmp_path / f"scan.{file_type}"
    if earlier_report is not None:
        destination.write_text(earlier_report, encoding="utf-8")
    results = [ScanResult(path=f"{n}.txt", status=ScanStatus.NEW, current_hash="a") for n in range(5)]

    real_open = Path.open
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", lambda self, *args, **kwargs: _FullDisk(real_open(self, *args, **kwargs)))
        with pytest.raises(OSError, match="No space left"):
            _export(file_type, results, destination)

    if earlier_report is None:
        assert list(tmp_path.iterdir()) == []
    else:
        assert list(tmp_path.iterdir()) == [destination]
        assert destination.read_text(encoding="utf-8") == earlier_report


@pytest.mark.parametrize("file_type", ["csv", "json"])
def test_export_replaces_earlier_report_and_leaves_nothing_else(tmp_path, file_type):
    destination = tmp_path / f"scan.{file_type}"
    destination.write_text("earlier report", encoding="utf-8")

    _export(file_type, [ScanResult(path="a.txt", status=ScanStatus.NEW)], destination)

    assert "a.txt" in destination.read_text(encoding="utf-8")
    assert list(tmp_path.iterdir()) == [destination]
