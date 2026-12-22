"""Scan results view for SentinelLite (PROJECT_SPEC.md section 12).

Displays summary statistics and a sortable/filterable table of per-file
scan results. This is pure presentation -- it receives already-computed
``core.scanner.ScanResult`` objects and performs no hashing or comparison
logic itself (PROJECT_SPEC.md section 5).

The table uses ``tkinter.ttk.Treeview`` rather than a CustomTkinter widget:
CustomTkinter has no built-in table widget, and Treeview embeds cleanly
inside a CTk layout.
"""

from __future__ import annotations

from tkinter import ttk
from typing import Iterable

import customtkinter as ctk

from core.models import ScanStatus
from core.scanner import ScanResult, ScanSummary
from gui.formatting import describe_read_error

#: Filter options, per PROJECT_SPEC.md section 12.
FILTER_OPTIONS: tuple[str, ...] = ("All", "Modified", "New", "Deleted", "Unchanged", "Errors")

_FILTER_TO_STATUS = {
    "Modified": ScanStatus.MODIFIED,
    "New": ScanStatus.NEW,
    "Deleted": ScanStatus.DELETED,
    "Unchanged": ScanStatus.UNCHANGED,
    "Errors": ScanStatus.ERROR,
}

_STATUS_TAG = {
    ScanStatus.MODIFIED: "modified",
    ScanStatus.NEW: "new",
    ScanStatus.DELETED: "deleted",
    ScanStatus.UNCHANGED: "unchanged",
    ScanStatus.ERROR: "error",
}

_COLUMNS: tuple[str, ...] = ("status", "file", "baseline_hash", "current_hash", "size", "timestamp")
_HEADINGS: dict[str, str] = {
    "status": "Status",
    "file": "File",
    "baseline_hash": "Baseline Hash",
    "current_hash": "Current Hash",
    "size": "Size",
    "timestamp": "Timestamp",
}
#: Relative widths: status and timestamp must fit whole, hashes may be cut off.
_COLUMN_WIDTHS: dict[str, int] = {
    "status": 110,
    "file": 200,
    "baseline_hash": 130,
    "current_hash": 130,
    "size": 80,
    "timestamp": 170,
}

_ERROR_HINT = "Select a file marked ERROR to see why it could not be read."


class ResultsView(ctk.CTkFrame):
    """Summary statistics plus a filterable, sortable results table."""

    def __init__(self, master, on_export_csv=None, on_export_json=None) -> None:
        super().__init__(master, fg_color="transparent")

        self._results: list[ScanResult] = []
        self._result_by_row: dict[str, ScanResult] = {}
        self._timestamp = ""
        self._active_filter = "All"
        self._sort_reverse: dict[str, bool] = {}
        self._on_export_csv = on_export_csv
        self._on_export_json = on_export_json

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        self._build_summary()
        self._build_filter()
        self._build_table()
        self._build_error_detail()

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def _build_summary(self) -> None:
        summary_frame = ctk.CTkFrame(self, fg_color="transparent")
        summary_frame.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 8))

        self._summary_labels: dict[str, ctk.CTkLabel] = {}
        for column, name in enumerate(("Modified", "New", "Deleted", "Unchanged", "Errors")):
            label = ctk.CTkLabel(summary_frame, text=f"{name}: 0", font=ctk.CTkFont(weight="bold"))
            label.grid(row=0, column=column, padx=10, sticky="w")
            self._summary_labels[name] = label

    def _build_filter(self) -> None:
        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 8))
        toolbar.grid_columnconfigure(0, weight=1)

        self.filter_control = ctk.CTkSegmentedButton(
            toolbar, values=list(FILTER_OPTIONS), command=self._on_filter_changed
        )
        self.filter_control.set("All")
        self.filter_control.grid(row=0, column=0, sticky="w")

        # Export buttons (PROJECT_SPEC.md section 15 / Run 6). Disabled
        # until there is at least one result to export; the actual file
        # I/O is delegated to the caller (main_window) via these callbacks
        # so this view stays presentation-only.
        self.export_csv_button = ctk.CTkButton(
            toolbar, text="Export CSV", width=110, state="disabled", command=self._handle_export_csv
        )
        self.export_csv_button.grid(row=0, column=1, sticky="e", padx=(0, 8))

        self.export_json_button = ctk.CTkButton(
            toolbar, text="Export JSON", width=110, state="disabled", command=self._handle_export_json
        )
        self.export_json_button.grid(row=0, column=2, sticky="e")

    def _handle_export_csv(self) -> None:
        if self._on_export_csv is not None:
            self._on_export_csv()

    def _handle_export_json(self) -> None:
        if self._on_export_json is not None:
            self._on_export_json()

    def _build_table(self) -> None:
        table_frame = ctk.CTkFrame(self, fg_color="transparent")
        table_frame.grid(row=2, column=0, sticky="nsew", padx=4, pady=(0, 4))
        table_frame.grid_columnconfigure(0, weight=1)
        table_frame.grid_rowconfigure(0, weight=1)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:  # pragma: no cover - theme availability is platform-specific
            pass
        style.configure("SentinelLite.Treeview", rowheight=24)

        self.tree = ttk.Treeview(
            table_frame,
            columns=_COLUMNS,
            show="headings",
            selectmode="browse",
            style="SentinelLite.Treeview",
        )
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._update_error_detail())
        for column in _COLUMNS:
            self.tree.heading(column, text=_HEADINGS[column], command=lambda c=column: self._sort_by(c))
            self.tree.column(column, width=_COLUMN_WIDTHS[column], anchor="w")

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

        self.tree.tag_configure("modified", foreground="#d97706")
        self.tree.tag_configure("new", foreground="#2563eb")
        self.tree.tag_configure("deleted", foreground="#dc2626")
        self.tree.tag_configure("unchanged", foreground="#16a34a")
        self.tree.tag_configure("error", foreground="#dc2626")

    def _build_error_detail(self) -> None:
        """Line below the table saying why the selected file got ERROR (section 18)."""
        self.error_detail_label = ctk.CTkLabel(
            self, text="", anchor="w", justify="left", wraplength=700
        )
        self.error_detail_label.grid(row=3, column=0, sticky="w", padx=4, pady=(0, 4))
        self.error_detail_label.grid_remove()  # shown only when a scan has errors

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_results(self, results: Iterable[ScanResult], timestamp: str = "") -> None:
        """Replace the displayed results and refresh the summary and table."""
        self._results = list(results)
        self._timestamp = timestamp
        self._sort_reverse.clear()

        summary = ScanSummary.from_results(self._results)
        self._summary_labels["Modified"].configure(text=f"Modified: {summary.modified:,}")
        self._summary_labels["New"].configure(text=f"New: {summary.new:,}")
        self._summary_labels["Deleted"].configure(text=f"Deleted: {summary.deleted:,}")
        self._summary_labels["Unchanged"].configure(text=f"Unchanged: {summary.unchanged:,}")
        self._summary_labels["Errors"].configure(text=f"Errors: {summary.errors:,}")

        export_state = "normal" if self._results else "disabled"
        self.export_csv_button.configure(state=export_state)
        self.export_json_button.configure(state=export_state)

        self._render_rows()

    def clear(self) -> None:
        """Reset to the empty, no-scan-yet state."""
        self.set_results([])

    # ------------------------------------------------------------------
    # Filtering / sorting / rendering
    # ------------------------------------------------------------------

    def _on_filter_changed(self, value: str) -> None:
        self._active_filter = value
        self._render_rows()

    def _visible_results(self) -> list[ScanResult]:
        if self._active_filter == "All":
            return self._results
        wanted_status = _FILTER_TO_STATUS[self._active_filter]
        return [result for result in self._results if result.status == wanted_status]

    def _render_rows(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self._result_by_row.clear()
        for result in self._visible_results():
            row = self.tree.insert(
                "",
                "end",
                values=(
                    result.status.value,
                    result.path,
                    result.baseline_hash or "",
                    result.current_hash or "",
                    result.size if result.size is not None else "",
                    self._timestamp,
                ),
                tags=(_STATUS_TAG[result.status],),
            )
            self._result_by_row[row] = result
        self._update_error_detail()

    def _update_error_detail(self) -> None:
        if not any(result.status == ScanStatus.ERROR for result in self._results):
            self.error_detail_label.grid_remove()
            return
        selection = self.tree.selection()
        selected = self._result_by_row.get(selection[0]) if selection else None
        if selected is not None and selected.status == ScanStatus.ERROR:
            text = f"Unable to read {selected.path}\n{describe_read_error(selected.error_message)}"
        else:
            text = _ERROR_HINT
        self.error_detail_label.configure(text=text)
        self.error_detail_label.grid()

    def _sort_by(self, column: str) -> None:
        reverse = self._sort_reverse.get(column, False)
        index = _COLUMNS.index(column)

        def sort_key(result: ScanResult):
            return (
                result.status.value,
                result.path,
                result.baseline_hash or "",
                result.current_hash or "",
                result.size if result.size is not None else -1,
                self._timestamp,
            )[index]

        self._results.sort(key=sort_key, reverse=reverse)
        self._sort_reverse[column] = not reverse
        self._render_rows()
