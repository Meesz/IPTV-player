"""Contrast, font scaling and accessible names. Window behaviour is in test_main_window_wiring."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtGui import QColor, QFont, QImage
from PyQt6.QtWidgets import QLineEdit, QPushButton, QVBoxLayout, QWidget

from core.models import Channel
from core.services.settings_service import SettingsService
from ui.styles.themes import Themes
from ui.widgets.channel_list_view import ChannelListView
from ui.widgets.left_panel import LeftPanel, _unsaved_source
from ui.widgets.logo_provider import ChannelLogoProvider

MODES = ("dark", "light")


def _luminance(color: QColor) -> float:
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in color.getRgbF()[:3]]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(first: QColor, second: QColor) -> float:
    low, high = sorted((_luminance(first), _luminance(second)))
    return (high + 0.05) / (low + 0.05)


def _over(color: QColor, background: QColor, alpha: int) -> QColor:
    share = alpha / 255
    pairs = zip(color.getRgbF()[:3], background.getRgbF()[:3], strict=True)
    return QColor.fromRgbF(*(fore * share + back * (1 - share) for fore, back in pairs))


@pytest.mark.parametrize("mode", MODES)
def test_text_reaches_contrast_on_every_surface_it_is_painted_on(mode):
    def color(key):
        return Themes.color(mode, key)

    rows = ("panel", "row_hover", "accent_soft")  # plain, hovered and selected rows
    pairs = [(fg, bg) for fg in ("text", "muted", "faint", "live", "warning") for bg in rows]
    pairs += [(fg, "raised") for fg in ("text", "muted", "faint", "error", "warning", "success")]
    pairs += [(fg, "panel") for fg in ("accent", "error", "success")]
    pairs += [("accent_text", "accent"), ("accent_text", "accent_hover"), ("accent", "accent_soft")]
    pairs += [("text", "sunken"), ("text", "bg")]  # pressed buttons
    for fg, bg in pairs:
        assert _contrast(color(fg), color(bg)) >= 4.5, f"{mode}: {fg} on {bg}"
    for tone in ("accent", "success", "warning", "error", "live"):  # status chips
        chip = _over(color(tone), color("panel"), 38)
        assert _contrast(color(tone), chip) >= 4.5, f"{mode}: {tone} chip"
    assert _contrast(color("video_text"), QColor("#000000")) >= 4.5


def test_unknown_saved_theme_falls_back_to_the_default():
    class Stored:
        def get_all(self):
            return {"theme": "solarized"}

        def save_settings(self, values):
            pass

    assert SettingsService(Stored()).get_setting("theme") == "dark"


@pytest.mark.parametrize("points,scale", [(7, 1.0), (10, 1.0), (15, 20 / 13)])
def test_font_scale_follows_the_system_font_but_never_shrinks(qapp, points, scale):
    font = QFont(qapp.font())
    font.setPointSizeF(points)
    assert Themes.font_scale(font) == pytest.approx(scale, abs=0.01)
    assert f"font-size: {round(13 * scale)}px" in Themes.stylesheet("dark", Themes.font_scale(font))


def test_controls_have_accessible_names(qapp):
    panel = LeftPanel()
    assert panel.category_combo.accessibleName() == "Category"
    assert panel.category_combo.search_field.accessibleName() == "Search categories"
    assert panel.sort_combo.accessibleName() == "Sort channels"
    lists = (panel.channel_list, panel.favorites_list, panel.recent_list)
    assert [view.accessibleName() for view in lists] == ["Channels", "Favorite channels", "Recent channels"]


@pytest.mark.parametrize("mode", MODES)
def test_focused_accent_button_looks_different_and_keeps_its_size(qapp, mode):
    host = QWidget()
    host.setStyleSheet(Themes.stylesheet(mode))
    layout = QVBoxLayout(host)
    other, button = QLineEdit(), QPushButton("Load Playlist")
    button.setProperty("accent", True)
    layout.addWidget(other)
    layout.addWidget(button)
    host.show()
    host.activateWindow()
    other.setFocus()
    qapp.processEvents()
    size = button.sizeHint()
    unfocused = button.grab().toImage()
    button.setFocus()
    qapp.processEvents()

    assert button.hasFocus()
    assert button.grab().toImage() != unfocused
    assert button.sizeHint() == size


@pytest.mark.parametrize("mode", MODES)
def test_stylesheet_images_exist(mode):
    sheet = Themes.stylesheet(mode)
    paths = [line.split('url("')[1].split('")')[0] for line in sheet.splitlines() if 'url("' in line]
    assert len(paths) == 2
    for path in paths:
        assert Path(path).is_file()
        assert not QImage(path).isNull()


def test_unsaved_xtream_source_is_named_by_server_only():
    assert _unsaved_source("xtream::https://host.example::ann::ts") == "https://host.example"


def test_growing_the_rows_keeps_the_selection_and_list_virtualized(qapp):
    view = ChannelListView(ChannelLogoProvider())
    view.set_channels([Channel(name=f"C{i}", url=f"https://e.example/{i}") for i in range(500)])
    view.resize(360, 400)
    view.show()
    view.select_row(300)
    view.set_theme_mode("light", 1.5)
    assert view.sizeHintForRow(0) == 105
    assert view.visualRect(view.model().index(1, 0)).height() == 105
    assert view.highlighted_channel().name == "C300"
    assert view.indexWidget(view.model().index(300, 0)) is None
