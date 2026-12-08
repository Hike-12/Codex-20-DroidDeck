"""Fixed-height inventory tables with stable row keys and cheap filtered views."""

from collections.abc import Iterable

from rich.cells import cell_len, set_cell_size
from rich.text import Text
from textual._two_way_dict import TwoWayDict
from textual.geometry import Size
from textual.widgets import DataTable
from textual.widgets.data_table import Row, RowKey


def middle_truncate(value: str, width: int) -> str:
    if width <= 1:
        return "…"[:width]
    if cell_len(value) <= width:
        return value
    left = width // 2
    right = width - left - 1
    # Rich counts terminal cells, including wide filename characters.
    prefix = set_cell_size(value[:left], left)
    suffix = set_cell_size(value[::-1][:right], right)[::-1]
    return prefix + "…" + suffix


class InventoryTable(DataTable):
    """Reuse DataTable's cell data across searches. Only the visible index changes."""

    def __init__(self, **kwargs):
        super().__init__(show_row_labels=False, **kwargs)
        self.catalog: dict[str, Row] = {}
        self._cells = {}

    def load_rows(self, records: Iterable[tuple[str, tuple]], visible: Iterable[str] | None = None) -> None:
        columns = tuple(self.columns)
        self.catalog = {}
        self._cells = {}
        for name, values in records:
            key = RowKey(name)
            self.catalog[name] = Row(key, height=1, label=None, auto_height=False)
            self._cells[key] = dict(zip(columns, values, strict=True))
        self.show_rows(self.catalog if visible is None else visible)

    def show_rows(self, names: Iterable[str]) -> None:
        old_index = self.cursor_row
        selected = self._row_locations.get_key(old_index)
        offset = self.scroll_offset

        # Textual 8 has no bulk row-view API. Replace its three synchronized
        # indexes together, using the same cache generation as DataTable.sort().
        visible = (self.catalog[name] for name in names)
        rows = {row.key: row for row in visible}
        self.rows = rows
        self._data = {key: self._cells[key] for key in rows}
        self._row_locations = TwoWayDict({key: i for i, key in enumerate(rows)})
        self._update_count += 1
        self._fit_columns()
        index = self._row_locations.get(selected) if selected else None
        self.move_cursor(row=min(old_index, max(0, len(rows) - 1)) if index is None else index, scroll=False)
        self.scroll_to(x=offset.x, y=offset.y, animate=False, immediate=True, force=True)
        self.refresh(layout=True)

    def _fit_columns(self) -> None:
        if not self.columns:
            return
        *fixed, flexible = self.columns.values()
        fixed_width = sum(column.get_render_width(self) for column in fixed)
        # Reserve a cell for the vertical scrollbar so widths stay stable.
        width = max(1, self.size.width - fixed_width - 2 * self.cell_padding - 1)
        if flexible.width != width:
            flexible.width = width
            self._update_count += 1
        self.virtual_size = Size(fixed_width + flexible.get_render_width(self),
                                 self.row_count + (self.header_height if self.show_header else 0))

    def on_resize(self) -> None:
        self._fit_columns()

    def get_row_at(self, row_index: int) -> list:
        cells = super().get_row_at(row_index)
        last = next(reversed(self.columns.values()))
        value = cells[-1]
        label = middle_truncate(str(value), last.width)
        cells[-1] = Text(label) if isinstance(value, Text) else label
        return cells
