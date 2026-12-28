from __future__ import annotations

from collections.abc import Callable, Iterable

from PyQt6.QtCore import (
    QEvent,
    QModelIndex,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    QStringListModel,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QColor, QContextMenuEvent, QFont, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import QAbstractItemView, QListView, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QWidget

from core.models import Channel, Program
from ui.styles.themes import Themes
from ui.utils.time_format import format_display_time

_LOGO_SETTLE_MS = 120


class ChannelListModel(QStringListModel):
    """Channel rows. Rows live in a C++ string list, so only ``data()`` is implemented in Python.

    A Python ``rowCount()`` is called twice per row on every layout, which makes a 57k list too
    slow to lay out in one pass, and a batched layout cannot scroll to rows it has not reached.
    """

    ChannelRole = Qt.ItemDataRole.UserRole + 1
    TitleRole = Qt.ItemDataRole.UserRole + 2
    SubtitleRole = Qt.ItemDataRole.UserRole + 3
    MetaRole = Qt.ItemDataRole.UserRole + 4
    BadgesRole = Qt.ItemDataRole.UserRole + 5
    LogoPixmapRole = Qt.ItemDataRole.UserRole + 6
    LogoSourceRole = Qt.ItemDataRole.UserRole + 7

    def __init__(
        self,
        logo_provider,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._logo_provider = logo_provider
        self._channels: list[Channel] = []
        self._favorite_keys: set[tuple[str, str]] = set()
        self._current_channel_key: tuple[str, str] | None = None
        self._show_now_playing = True
        self._programs_by_epg_id: dict[str, Program] = {}
        self._rows_by_logo_source: dict[str, list[int]] = {}
        self._rows_by_epg_id: dict[str, list[int]] = {}
        self._meta_suffixes: dict[int, str] = {}

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: PLR0911  (role dispatch)
        if not index.isValid() or not 0 <= index.row() < len(self._channels):
            return None

        channel = self._channels[index.row()]
        program = self._programs_by_epg_id.get(channel.epg_id)

        if role in (Qt.ItemDataRole.DisplayRole, self.TitleRole):
            return channel.name
        if role == self.ChannelRole:
            return channel
        if role == self.SubtitleRole:
            if self._show_now_playing and program:
                return program.title
            return channel.group or "Uncategorized"
        if role == self.MetaRole:
            suffix = self._meta_suffixes.get(index.row(), "")
            if not (self._show_now_playing and program):
                return suffix
            epg_meta = (
                f"{format_display_time(program.start_time)} - "
                f"{format_display_time(program.end_time)}  |  "
                f"{channel.group or 'Uncategorized'}"
            )
            return f"{epg_meta}  |  {suffix}" if suffix else epg_meta
        if role == self.BadgesRole:
            badges: list[tuple[str, str]] = []
            if channel.identity_key() == self._current_channel_key:
                badges.append(("PLAYING", "live"))
            if channel.identity_key() in self._favorite_keys:
                badges.append(("FAV", "warning"))
            return badges
        if role == self.LogoSourceRole:
            return channel.logo
        if role == self.LogoPixmapRole:
            return self._logo_provider.pixmap(channel.logo, channel.name)
        return None

    def set_channels(
        self,
        channels: list[Channel],
        *,
        favorite_keys: set[tuple[str, str]] | None = None,
        current_channel_key: tuple[str, str] | None = None,
        show_now_playing: bool = True,
        meta_suffixes: dict[int, str] | None = None,
    ) -> None:
        self._channels = list(channels)
        self._favorite_keys = set(favorite_keys or set())
        self._current_channel_key = current_channel_key
        self._show_now_playing = show_now_playing
        self._meta_suffixes = meta_suffixes or {}
        self._programs_by_epg_id = {}
        self._index_rows()
        self.setStringList([""] * len(self._channels))  # resets the model

    def sync_channels(
        self,
        channels: list[Channel],
        *,
        favorite_keys: set[tuple[str, str]],
        current_channel_key: tuple[str, str] | None,
        show_now_playing: bool,
        meta_suffixes: dict[int, str],
    ) -> None:
        """Become ``channels`` by removing, moving and inserting rows, so the view keeps its place.

        Quadratic in the number of rows: meant for the short favorites and recent lists.
        """
        self._favorite_keys = set(favorite_keys)
        self._current_channel_key = current_channel_key
        self._show_now_playing = show_now_playing
        wanted = [channel.identity_key() for channel in channels]
        for row in reversed(range(len(self._channels))):
            if self._channels[row].identity_key() not in wanted:
                del self._channels[row]
                self.removeRows(row, 1)
        for row, channel in enumerate(channels):
            keys = [shown.identity_key() for shown in self._channels]
            if keys[row : row + 1] == [wanted[row]]:
                self._channels[row] = channel
            elif wanted[row] in keys[row:]:
                source = keys.index(wanted[row], row)
                del self._channels[source]
                self._channels.insert(row, channel)
                self.moveRows(QModelIndex(), source, 1, QModelIndex(), row)
            else:
                self._channels.insert(row, channel)
                self.insertRows(row, 1)
        self._meta_suffixes = meta_suffixes
        self._index_rows()
        if self._channels:
            self._emit_rows(0, len(self._channels) - 1, sorted(_DATA_ONLY_ROLES))

    def _index_rows(self) -> None:
        self._rows_by_logo_source = {}
        self._rows_by_epg_id = {}
        for row, channel in enumerate(self._channels):
            if channel.logo:
                self._rows_by_logo_source.setdefault(channel.logo, []).append(row)
            if channel.epg_id:
                self._rows_by_epg_id.setdefault(channel.epg_id, []).append(row)

    def _emit_rows(self, first: int, last: int, roles: list[int]) -> None:
        self.dataChanged.emit(self.index(first), self.index(last), roles)

    def channels(self) -> list[Channel]:
        return list(self._channels)

    def set_favorite_keys(self, favorite_keys: set[tuple[str, str]]) -> None:
        changed = self._favorite_keys ^ favorite_keys
        self._favorite_keys = set(favorite_keys)
        self._emit_badges(changed)

    def set_current_channel_key(self, channel_key: tuple[str, str] | None) -> None:
        if channel_key == self._current_channel_key:
            return
        changed = {key for key in (self._current_channel_key, channel_key) if key is not None}
        self._current_channel_key = channel_key
        self._emit_badges(changed)

    def _emit_badges(self, keys: set[tuple[str, str]]) -> None:
        if not keys:
            return
        for row, channel in enumerate(self._channels):
            if channel.identity_key() in keys:
                self._emit_rows(row, row, [self.BadgesRole])

    def reset_programs(self, show_now_playing: bool) -> None:
        """Forget every row's programme; the caller looks up the rows it wants to show again."""
        self._show_now_playing = show_now_playing
        self._programs_by_epg_id = {}
        if self._channels:
            self._emit_rows(0, len(self._channels) - 1, [self.SubtitleRole, self.MetaRole])

    def clear(self) -> None:
        self.set_channels([])

    def channel_at(self, row: int) -> Channel | None:
        if 0 <= row < len(self._channels):
            return self._channels[row]
        return None

    def row_for_channel_key(self, channel_key: tuple[str, str] | None) -> int:
        if channel_key is None:
            return -1
        for row, channel in enumerate(self._channels):
            if channel.identity_key() == channel_key:
                return row
        return -1

    def row_for_entry(self, channel: Channel) -> int:
        """The row holding this very object; comparing 57k channels by value is far slower."""
        return next((row for row, shown in enumerate(self._channels) if shown is channel), -1)

    def update_current_programs(self, programs: dict[str, Program]) -> None:
        if not programs:
            return
        changed_rows: set[int] = set()
        for epg_id, program in programs.items():
            self._programs_by_epg_id[epg_id] = program
            changed_rows.update(self._rows_by_epg_id.get(epg_id, []))
        for row in sorted(changed_rows):
            index = self.index(row)
            self.dataChanged.emit(
                index,
                index,
                [self.SubtitleRole, self.MetaRole],
            )

    def replace_programs(self, first_row: int, channels: list[Channel], programs: dict[str, Program]) -> None:
        """Set the programmes of consecutive rows; a channel missing from ``programs`` has none now."""
        for channel in channels:
            if program := programs.get(channel.epg_id):
                self._programs_by_epg_id[channel.epg_id] = program
            else:
                self._programs_by_epg_id.pop(channel.epg_id, None)
        # One data-only signal for the block: no reset, so scroll position and selection stay.
        self.dataChanged.emit(
            self.index(first_row),
            self.index(first_row + len(channels) - 1),
            [self.SubtitleRole, self.MetaRole],
        )

    def notify_logo_changed(self, source: str) -> None:
        # One change over the span: a logo shared by every row would else signal 57k times.
        if rows := self._rows_by_logo_source.get(source):
            self._emit_rows(rows[0], rows[-1], [self.LogoPixmapRole])


class ChannelRowDelegate(QStyledItemDelegate):
    """Flat, hairline-separated channel rows painted with painter-safe theme colors."""

    LOGO_SIZE = 36
    ROW_HEIGHT = 70
    _PAD_X = 12
    _PAD_Y = 8
    _BAR_WIDTH = 3

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._mode = "dark"
        self._font_scale = 1.0
        self.row_height = self.ROW_HEIGHT

    def set_theme_mode(self, mode: str) -> None:
        self._mode = mode

    def set_font_scale(self, scale: float) -> bool:
        """Grow text and rows with the system font; say whether rows changed height."""
        self._font_scale = scale
        previous, self.row_height = self.row_height, round(self.ROW_HEIGHT * scale)
        return previous != self.row_height

    def _color(self, key: str) -> QColor:
        return Themes.color(self._mode, key)

    def _font(self, base: QFont, pixel_size: int, *, semibold: bool) -> QFont:
        font = QFont(base)
        font.setPixelSize(round(pixel_size * self._font_scale))
        font.setWeight(QFont.Weight.DemiBold if semibold else QFont.Weight.Normal)
        return font

    @staticmethod
    def _secondary_lines(subtitle: str, meta: str) -> list[str]:
        """Secondary text lines, without repeating the subtitle that meta already contains."""
        if subtitle and meta and subtitle in (part.strip() for part in meta.split("|")):
            return [meta]
        return [line for line in (subtitle, meta) if line]

    def paint(  # noqa: PLR0915  (custom delegate painting)
        self,
        painter: QPainter | None,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        assert painter is not None  # Qt always supplies a painter
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

            rect = option.rect
            selected = bool(option.state & QStyle.StateFlag.State_Selected)
            hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

            fill: QColor | None = None
            if selected:
                fill = self._color("accent_soft")
            elif hovered:
                fill = self._color("row_hover")
            if fill is not None:
                path = QPainterPath()
                path.addRoundedRect(QRectF(rect.adjusted(4, 2, -4, -2)), 8, 8)
                painter.fillPath(path, fill)

            # Hairline separator between rows.
            painter.setPen(QPen(self._color("hairline"), 1))
            painter.drawLine(rect.left() + self._PAD_X, rect.bottom(), rect.right() - self._PAD_X, rect.bottom())

            title = str(index.data(ChannelListModel.TitleRole) or "")
            subtitle = str(index.data(ChannelListModel.SubtitleRole) or "")
            meta = str(index.data(ChannelListModel.MetaRole) or "")
            badges = list(index.data(ChannelListModel.BadgesRole) or [])
            playing = any(text == "PLAYING" for text, _tone in badges)

            if playing:
                bar = QPainterPath()
                bar.addRoundedRect(
                    QRectF(rect.left() + 1, rect.top() + 10, self._BAR_WIDTH, rect.height() - 20),
                    1.5,
                    1.5,
                )
                painter.fillPath(bar, self._color("live"))

            content = rect.adjusted(self._PAD_X + 2, self._PAD_Y, -self._PAD_X, -self._PAD_Y)
            logo_rect = QRect(
                content.left(),
                rect.top() + (rect.height() - self.LOGO_SIZE) // 2,
                self.LOGO_SIZE,
                self.LOGO_SIZE,
            )
            self._paint_logo(painter, logo_rect, index.data(ChannelListModel.LogoPixmapRole))

            text_left = logo_rect.right() + 1 + 12
            text_rect = QRect(text_left, content.top(), max(0, content.right() + 1 - text_left), content.height())

            title_font = self._font(option.font, 13, semibold=True)
            # Subtitle (12px, muted) then meta (11px, faint); both must fit under the title.
            line_fonts = (
                self._font(option.font, 12, semibold=False),
                self._font(option.font, 11, semibold=False),
            )
            painter.setFont(title_font)
            title_h = painter.fontMetrics().height()

            badges_width = self._paint_badges(
                painter, QRect(text_rect.left(), text_rect.top(), text_rect.width(), title_h), badges
            )
            title_rect = QRect(
                text_rect.left(),
                text_rect.top(),
                max(0, text_rect.width() - (badges_width + 8 if badges_width else 0)),
                title_h,
            )
            painter.setFont(title_font)
            painter.setPen(self._color("text"))
            painter.drawText(
                title_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                painter.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, title_rect.width()),
            )

            y = text_rect.top() + title_h + 2
            for position, line in enumerate(self._secondary_lines(subtitle, meta)):
                painter.setFont(line_fonts[min(position, 1)])
                metrics = painter.fontMetrics()
                line_h = metrics.height()
                if y + line_h > rect.bottom() - 1:
                    break
                painter.setPen(self._color("muted" if position == 0 else "faint"))
                line_rect = QRect(text_rect.left(), y, text_rect.width(), line_h)
                painter.drawText(
                    line_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    metrics.elidedText(line, Qt.TextElideMode.ElideRight, line_rect.width()),
                )
                y += line_h
        finally:
            painter.restore()

    def _paint_logo(self, painter: QPainter, logo_rect: QRect, pixmap: QPixmap | None) -> None:
        tile = QPainterPath()
        tile.addRoundedRect(QRectF(logo_rect), 8, 8)
        painter.fillPath(tile, self._color("logo_tile"))
        if pixmap is None or pixmap.isNull():
            return
        # Centred at its own size: logos are fitted into the tile, never cropped.
        size = pixmap.deviceIndependentSize()
        left = logo_rect.x() + (logo_rect.width() - size.width()) / 2
        top = logo_rect.y() + (logo_rect.height() - size.height()) / 2
        painter.drawPixmap(QPointF(left, top), pixmap)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        # Width is intentionally small and independent of option.rect: the view stretches rows
        # to the viewport, and a stale rect width would create a horizontal scroll range.
        return QSize(1, self.row_height)

    def _paint_badges(
        self,
        painter: QPainter,
        title_line: QRect,
        badges: list[tuple[str, str]],
    ) -> int:
        """Paint right-aligned status markers on the title line and return the width used."""
        if not badges:
            return 0

        marker_font = self._font(painter.font(), 11, semibold=True)
        painter.setFont(marker_font)
        metrics = painter.fontMetrics()
        x = title_line.right() + 1
        total_width = 0

        for badge_text, tone in reversed(badges):
            glyph = "★" if badge_text == "FAV" else badge_text
            width = metrics.horizontalAdvance(glyph)
            badge_rect = QRect(x - width, title_line.top(), width, title_line.height())
            painter.setPen(self._color("warning" if tone == "warning" else "live"))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, glyph)
            x -= width + 8
            total_width += width + 8

        return max(0, total_width - 8)


_DATA_ONLY_ROLES = frozenset(
    {
        ChannelListModel.SubtitleRole,
        ChannelListModel.MetaRole,
        ChannelListModel.BadgesRole,
        ChannelListModel.LogoPixmapRole,
        ChannelListModel.LogoSourceRole,
    }
)


class ChannelListView(QListView):
    channel_clicked = pyqtSignal(object)
    channel_activated = pyqtSignal(object)
    visible_channels_changed = pyqtSignal()
    menu_requested = pyqtSignal(object, QPoint)  # the row's channel or None, and where to open

    def __init__(
        self,
        logo_provider,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("channel_list")
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSelectionMode(QListView.SelectionMode.SingleSelection)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setEditTriggers(QListView.EditTrigger.NoEditTriggers)

        self._model = ChannelListModel(logo_provider, self)
        self._delegate = ChannelRowDelegate(self)
        self.setModel(self._model)
        self.setItemDelegate(self._delegate)

        self._visible_channels_timer = QTimer(self)
        self._visible_channels_timer.setSingleShot(True)
        self._visible_channels_timer.timeout.connect(self.visible_channels_changed.emit)

        # Logos are asked for only once the rows on screen have stopped changing.
        self._logo_provider = logo_provider
        self._logo_timer = QTimer(self)
        self._logo_timer.setSingleShot(True)
        self._logo_timer.setInterval(_LOGO_SETTLE_MS)
        self._logo_timer.timeout.connect(self._request_visible_logos)
        for rows_changed in (self._model.rowsInserted, self._model.rowsRemoved, self._model.rowsMoved):
            rows_changed.connect(self._schedule_logos)

        logo_provider.logo_loaded.connect(self._on_logo_loaded)
        self.clicked.connect(self._emit_channel_clicked)
        self.doubleClicked.connect(self._emit_channel_activated)
        scroll_bar = self.verticalScrollBar()
        assert scroll_bar is not None  # QAbstractScrollArea always creates its scroll bars
        scroll_bar.valueChanged.connect(self._schedule_visible_channels_changed)
        self.installEventFilter(self)

    @property
    def channel_model(self) -> ChannelListModel:
        return self._model

    def dataChanged(
        self,
        top_left: QModelIndex,
        bottom_right: QModelIndex,
        roles: Iterable[int] = (),
    ) -> None:
        # QListView::dataChanged lays out every row again for any change. Roles that cannot
        # change row geometry (fixed row height + uniform sizes) only need a repaint, which
        # QAbstractItemView::dataChanged does for the visible rows in range. An empty role
        # list means "everything", so it keeps the full QListView handling.
        role_list = list(roles)
        if ChannelListModel.LogoSourceRole in role_list:  # rows replaced in place
            self._schedule_logos()
        if role_list and _DATA_ONLY_ROLES.issuperset(role_list):
            QAbstractItemView.dataChanged(self, top_left, bottom_right, role_list)
            return
        super().dataChanged(top_left, bottom_right, role_list)

    def set_theme_mode(self, mode: str, font_scale: float = 1.0) -> None:
        self._delegate.set_theme_mode(mode)
        first_row = self._first_visible_row()
        if self._delegate.set_font_scale(font_scale):
            self.doItemsLayout()  # type: ignore[attr-defined]  # missing from the PyQt6 stubs
            if self._model.rowCount():
                self.scrollTo(self._model.index(first_row), QListView.ScrollHint.PositionAtTop)
        viewport = self.viewport()
        assert viewport is not None  # item views always have a viewport
        viewport.update()

    def set_channels(
        self,
        channels: list[Channel],
        *,
        favorite_keys: set[tuple[str, str]] | None = None,
        current_channel_key: tuple[str, str] | None = None,
        show_now_playing: bool = True,
        meta_suffixes: dict[int, str] | None = None,
        keep_scroll: bool = False,
    ) -> None:
        """Replace the rows. A selected channel that is still listed stays selected.

        It also stays at the same height on screen; ``keep_scroll`` keeps the scroll position instead.
        """
        selected = self.highlighted_channel()
        top = self._on_screen_top(self.currentIndex()) if selected else None
        bar = self.verticalScrollBar()
        assert bar is not None  # QAbstractScrollArea always creates its scroll bars
        scroll = bar.value()
        self._model.set_channels(
            channels,
            favorite_keys=favorite_keys,
            current_channel_key=current_channel_key,
            show_now_playing=show_now_playing,
            meta_suffixes=meta_suffixes,
        )
        self.clearSelection()
        # The scroll range must cover the new rows before positioning.
        self.doItemsLayout()  # type: ignore[attr-defined]  # missing from the PyQt6 stubs
        row = self._row_of(selected) if selected else -1
        if row >= 0:
            self._set_current_row(row)
        if keep_scroll:
            bar.setValue(scroll)
        elif row >= 0 and top is not None:
            bar.setValue(0)
            bar.setValue(self.visualRect(self._model.index(row)).top() - top)
        else:
            bar.setValue(0)
        self._schedule_visible_channels_changed()

    def highlighted_channel(self) -> Channel | None:
        index = self.currentIndex()
        selection = self.selectionModel()
        if selection is None or not index.isValid() or not selection.isSelected(index):
            return None
        return self._model.channel_at(index.row())

    def _on_screen_top(self, index: QModelIndex) -> int | None:
        viewport = self.viewport()
        assert viewport is not None  # item views always have a viewport
        rect = self.visualRect(index)
        return rect.top() if rect.intersects(viewport.rect()) else None

    def _row_of(self, channel: Channel) -> int:
        # Several rows can share an identity; prefer the very same entry.
        row = self._model.row_for_entry(channel)
        return row if row >= 0 else self._model.row_for_channel_key(channel.identity_key())

    def _set_current_row(self, row: int) -> None:
        # Auto-scroll would move the list before we have decided whether it should move.
        auto_scroll = self.hasAutoScroll()
        self.setAutoScroll(False)
        self.setCurrentIndex(self._model.index(row))
        self.setAutoScroll(auto_scroll)

    def clear_channels(self) -> None:
        self._model.clear()
        self.clearSelection()

    def update_current_programs(self, programs: dict[str, Program]) -> None:
        self._model.update_current_programs(programs)

    def select_channel_key(self, channel_key: tuple[str, str] | None) -> None:
        """Select the channel's row, scrolling to it only when it is off screen."""
        selected = self.highlighted_channel()
        if selected and selected.identity_key() == channel_key:
            row = self.currentIndex().row()
        else:
            row = self._model.row_for_channel_key(channel_key)
        if row >= 0:
            self.select_row(row)

    def select_row(self, row: int) -> None:
        """Select the row, scrolling to it only when it is off screen."""
        self._set_current_row(row)
        index = self._model.index(row)
        if self._on_screen_top(index) is None:
            self.scrollTo(index, QListView.ScrollHint.PositionAtCenter)

    def refresh_visible_programs(self, resolver: Callable[[list[Channel]], dict[str, Program]]) -> None:
        channels = self.visible_channels()
        if channels:
            self._model.replace_programs(self._first_visible_row(), channels, resolver(channels))

    def _first_visible_row(self) -> int:
        top_index = self.indexAt(QPoint(8, 8))
        return top_index.row() if top_index.isValid() else 0

    def visible_channels(self) -> list[Channel]:
        row_count = self._model.rowCount()
        if row_count == 0:
            return []

        viewport = self.viewport()
        assert viewport is not None  # item views always have a viewport
        bottom_index = self.indexAt(QPoint(8, max(8, viewport.height() - 8)))

        start_row = self._first_visible_row()
        if bottom_index.isValid():
            end_row = bottom_index.row()
        else:
            estimated = max(1, viewport.height() // self._delegate.row_height + 1)
            end_row = min(row_count - 1, start_row + estimated)

        return [
            channel
            for row in range(start_row, min(end_row + 1, row_count))
            if (channel := self._model.channel_at(row)) is not None
        ]

    def cancel_pending_updates(self) -> None:
        self._visible_channels_timer.stop()

    def keyPressEvent(self, event) -> None:
        # Qt's own Enter emits `activated`, which also fires on double click on some platforms.
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat():
                self._emit_channel_activated(self.currentIndex())
            event.accept()
            return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event) -> None:
        viewport = self.viewport()
        assert viewport is not None  # item views always have a viewport
        if event.reason() == QContextMenuEvent.Reason.Mouse:
            index = self.indexAt(event.pos())
            position = event.globalPos()
        else:
            index = self.currentIndex()
            if index.isValid():
                self.scrollTo(index)
                position = viewport.mapToGlobal(self.visualRect(index).center())
            else:
                position = viewport.mapToGlobal(QPoint(8, 8))
        if index.isValid():
            self._set_current_row(index.row())
        self.menu_requested.emit(self._model.channel_at(index.row()) if index.isValid() else None, position)
        event.accept()

    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:
        assert event is not None  # Qt always supplies an event
        if watched is self and event.type() in {
            QEvent.Type.Show,
            QEvent.Type.Resize,
        }:
            self._schedule_visible_channels_changed()
        elif watched is self and event.type() == QEvent.Type.Hide:
            self._logo_timer.stop()
            self._request_visible_logos()  # nothing is on screen any more
        return super().eventFilter(watched, event)

    def _emit_channel_clicked(self, index: QModelIndex) -> None:
        channel = index.data(ChannelListModel.ChannelRole)
        if isinstance(channel, Channel):
            self.channel_clicked.emit(channel)

    def _emit_channel_activated(self, index: QModelIndex) -> None:
        channel = index.data(ChannelListModel.ChannelRole)
        if isinstance(channel, Channel):
            self.channel_activated.emit(channel)

    def _on_logo_loaded(self, source: str, _pixmap: object) -> None:
        self._model.notify_logo_changed(source)

    def _schedule_visible_channels_changed(self) -> None:
        self._visible_channels_timer.start(50)
        self._schedule_logos()

    def _schedule_logos(self) -> None:
        self._logo_timer.start()

    def _request_visible_logos(self) -> None:
        channels = self.visible_channels() if self.isVisible() else []
        logos = [(channel.logo, channel.playlist_path) for channel in channels]
        self._logo_provider.set_wanted(self, logos, self.devicePixelRatioF())
