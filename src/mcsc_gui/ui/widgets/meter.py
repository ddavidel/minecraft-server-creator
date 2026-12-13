"""A row of colored blocks (Voxel style): shares of a total, or one block per item."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from PySide6.QtCore import QRectF, QSize
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

from mcsc_gui.ui.theme.tokens import TOKENS

CELLS = 24
GAP = 3
HEIGHT = 8


class Meter(QWidget):
    """Decorative: the numbers it shows are always written next to it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cells: list[str] = []
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(HEIGHT)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(120, HEIGHT)

    @property
    def cells(self) -> list[str]:
        """Color of each block."""
        return list(self._cells)

    def set_cells(self, colors: Iterable[str]) -> None:
        colors = list(colors)
        if colors != self._cells:
            self._cells = colors
            self.update()

    def set_shares(self, shares: Sequence[tuple[float, str]], total: float) -> None:
        """Fill ``amount / total`` of the row with each color, in order.

        An amount that isn't zero always gets a block, however small it is.
        """
        cells: list[str] = []
        for amount, color in shares:
            if amount > 0 and total > 0:
                count = max(1, round(CELLS * amount / total))
                cells += [color] * min(count, CELLS - len(cells))
        cells += [TOKENS.palette.surface_sunken] * (CELLS - len(cells))
        self.set_cells(cells)

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        if not self._cells:
            return
        painter = QPainter(self)
        count = len(self._cells)
        gap = GAP if self.width() > count * 2 * GAP else 0  # hundreds of servers
        width = (self.width() - gap * (count - 1)) / count
        for index, color in enumerate(self._cells):
            painter.fillRect(QRectF(index * (width + gap), 0, width, self.height()),
                             QColor(color))
