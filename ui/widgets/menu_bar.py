from typing import cast

from PyQt6.QtGui import QAction, QActionGroup
from PyQt6.QtWidgets import QLineEdit, QMenu, QMenuBar, QPushButton


class MenuBar(QMenuBar):
    """The main menu bar for the application."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("app_menu_bar")
        self._init_file_menu()
        self._init_epg_menu()
        self._init_view_menu()

    def _init_file_menu(self):
        file_menu = cast(QMenu, self.addMenu("&File"))  # None only in the stubs

        self.playlist_manager_action = QAction("&Playlist Manager", self)
        self.playlist_manager_action.setShortcut("Ctrl+P")
        file_menu.addAction(self.playlist_manager_action)

        file_menu.addSeparator()

        exit_action = QAction("&Exit", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.triggered.connect(self._close_window)
        file_menu.addAction(exit_action)

    def _close_window(self) -> None:
        if parent := self.parentWidget():
            parent.close()

    def _init_epg_menu(self):
        epg_menu = cast(QMenu, self.addMenu("&EPG"))

        self.load_epg_file_action = QAction("Load from &File...", self)
        epg_menu.addAction(self.load_epg_file_action)

        self.refresh_epg_action = QAction("&Refresh Last Source", self)
        self.refresh_epg_action.setShortcut("Ctrl+R")
        epg_menu.addAction(self.refresh_epg_action)

        self.epg_url_input = QLineEdit()
        self.epg_url_input.setObjectName("epg_url_input")
        self.epg_url_input.setPlaceholderText("XMLTV guide URL")
        self.epg_url_input.setAccessibleName("XMLTV guide URL")
        self.epg_url_input.setMaximumWidth(320)
        self.epg_url_input.setClearButtonEnabled(True)
        self.load_epg_url_button = QPushButton("Load guide")
        self.load_epg_url_button.setProperty("ghost", True)
        self.load_epg_url_button.setToolTip("Load the XMLTV guide from this URL")

    def _init_view_menu(self):
        view_menu = cast(QMenu, self.addMenu("&View"))

        self.play_on_single_click_action = QAction("Play on Single Click", self)
        self.play_on_single_click_action.setCheckable(True)
        view_menu.addAction(self.play_on_single_click_action)

        self.show_now_playing_action = QAction("Show Current Program in Lists", self)
        self.show_now_playing_action.setCheckable(True)
        view_menu.addAction(self.show_now_playing_action)

        self.show_library_panel_action = QAction("Show Library Panel", self)
        self.show_library_panel_action.setCheckable(True)
        self.show_library_panel_action.setChecked(True)
        view_menu.addAction(self.show_library_panel_action)

        self.theme_menu = cast(QMenu, view_menu.addMenu("&Theme"))
        self.theme_group = QActionGroup(self)
        self.theme_actions: dict[str, QAction] = {}
        for mode, text in (("dark", "&Dark"), ("light", "&Light")):
            action = QAction(text, self.theme_group)
            action.setCheckable(True)
            action.setData(mode)
            self.theme_menu.addAction(action)
            self.theme_actions[mode] = action
