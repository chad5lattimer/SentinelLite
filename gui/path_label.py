"""Label for text containing a file or folder path.

An ordinary label cuts off whatever does not fit at its right-hand end. For a
path that is the most useful part: the name of the file or folder itself.
"""

from __future__ import annotations

from typing import Callable

import customtkinter as ctk


def shorten_middle(text: str, fits: Callable[[str], bool]) -> str:
    """Return ``text``, with its middle replaced by "…" if ``fits`` rejects it whole."""
    if fits(text):
        return text

    def shortened(kept: int) -> str:
        head = kept // 2
        return f"{text[:head]}…{text[len(text) - (kept - head):]}"

    # Binary search for the largest number of characters that can be kept.
    low, high = 0, len(text) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if fits(shortened(middle)):
            low = middle
        else:
            high = middle - 1
    return shortened(low)


class PathLabel(ctk.CTkLabel):
    """A label that shortens each line in the middle to fit its current width.

    Grid it with ``sticky="ew"``, so that its width follows the window rather
    than its text. ``cget("text")`` always returns the full text.
    """

    def configure(self, require_redraw: bool = False, **kwargs) -> None:
        super().configure(require_redraw=require_redraw, **kwargs)
        if "text" in kwargs or "font" in kwargs:
            self._fit_text()

    def _update_dimensions_event(self, event) -> None:
        """Called by CustomTkinter when the label's size changes."""
        super()._update_dimensions_event(event)
        self._fit_text()

    def _set_scaling(self, *args, **kwargs) -> None:
        """Called by CustomTkinter when the display scale changes."""
        super()._set_scaling(*args, **kwargs)
        self._fit_text()

    def _fit_text(self) -> None:
        available = self.winfo_width() - 2 * self._apply_widget_scaling(self._corner_radius)
        if available <= 1:
            return  # not laid out yet; the first size change gets here again
        label_font = self._label.cget("font")

        def fits(text: str) -> bool:
            # Not tkinter.font.Font: it converts the size to whole points, so
            # its measurements come out a little too small.
            width = self.tk.call("font", "measure", label_font, "-displayof", self, text)
            return int(width) <= available

        self._label.configure(
            text="\n".join(shorten_middle(line, fits) for line in self._text.split("\n"))
        )
