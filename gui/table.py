"""Table widget shared by the results view and the scan history window.

CustomTkinter has no table widget, so this wraps ``ttk.Treeview``.
CustomTkinter enlarges its own widgets to match the display scale (150% is
common on laptops) but leaves ttk widgets alone, whose text would then be too
small to read comfortably. The table therefore scales its text, rows, columns
and scrollbar itself, also when the window moves to another display.
"""

from __future__ import annotations

from tkinter import font, ttk
from typing import Sequence

import customtkinter as ctk

# Sizes in pixels at 100% display scale.
_TEXT_SIZE = 12
_ROW_HEIGHT = 24
_SCROLLBAR_SIZE = 14


class ScaledTable(ctk.CTkFrame):
    """A single-selection ``ttk.Treeview`` (``tree``) with a vertical scrollbar."""

    def __init__(self, master, columns: Sequence[tuple[str, str, int]]) -> None:
        """Create the table. ``columns`` holds (key, heading, width at 100% scale)."""
        super().__init__(master, fg_color="transparent")
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:  # pragma: no cover - theme availability is platform-specific
            pass

        self.tree = ttk.Treeview(
            self, columns=[key for key, _, _ in columns], show="headings", selectmode="browse"
        )
        for key, heading, width in columns:
            self.tree.heading(key, text=heading)
            self.tree.column(key, width=width, anchor="w")
        self._scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=self._scrollbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self._scrollbar.grid(row=0, column=1, sticky="ns")

        self._shown_scale = 1.0
        self._apply_scale()

    def _set_scaling(self, *args, **kwargs) -> None:
        """Called by CustomTkinter when the display scale changes."""
        super()._set_scaling(*args, **kwargs)
        self._apply_scale()

    def _apply_scale(self) -> None:
        scale = self._get_widget_scaling()
        # Styles are shared by all windows, which can be on different displays,
        # so each scale has its own.
        prefix = f"Scale{round(scale * 100)}"
        family = font.nametofont("TkDefaultFont", root=self).actual("family")
        weight = font.nametofont("TkHeadingFont", root=self).actual("weight")
        # A negative size means pixels. Tk's own conversion from points is
        # fixed at startup and does not follow the display scale.
        text_size = -round(_TEXT_SIZE * scale)

        style = ttk.Style(self)
        style.configure(
            f"{prefix}.Treeview", font=(family, text_size), rowheight=round(_ROW_HEIGHT * scale)
        )
        style.configure(f"{prefix}.Treeview.Heading", font=(family, text_size, weight))
        style.configure(f"{prefix}.Vertical.TScrollbar", arrowsize=round(_SCROLLBAR_SIZE * scale))
        self.tree.configure(style=f"{prefix}.Treeview")
        self._scrollbar.configure(style=f"{prefix}.Vertical.TScrollbar")

        # Relative to the current widths, which the user may have changed.
        ratio = scale / self._shown_scale
        for key in self.tree["columns"]:
            self.tree.column(key, width=round(self.tree.column(key, "width") * ratio))
        self._shown_scale = scale
