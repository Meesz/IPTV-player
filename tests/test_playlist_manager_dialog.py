"""Playlist Manager: what is saved, what follows an edit, and what is shown (WO-09).

Modal boxes are replaced, so nothing here blocks on exec().
"""

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QDialog, QInputDialog, QLineEdit, QMenu, QMessageBox

from app import main as app_main
from core.errors import RepositoryError
from core.models import Channel, PlaylistReference, PlaylistSourceType, XtreamCredentials
from core.services.playlist_service import PlaylistService
from infra.db.favorites_repository import FavoritesRepository
from infra.db.history_repository import HistoryRepository
from infra.db.playlist_repository import PlaylistRepository
from infra.db.sqlite_connection import SQLiteConnection
from ui.controllers.playlist_controller import PlaylistController
from ui.dialogs.playlist_manager_dialog import PlaylistManagerDialog
from ui.dialogs.xtream_source_dialog import UNENCRYPTED_WARNING, XtreamSourceDialog
from ui.windows import main_window as main_window_module

A = "http://lists.example/a.m3u"
B = "http://lists.example/b.m3u"
C = "http://lists.example/c.m3u"
YES = QMessageBox.StandardButton.Yes
CANCEL = QMessageBox.StandardButton.Cancel


def _url(name: str, url: str, **metadata) -> PlaylistReference:
    return PlaylistReference(name=name, path=url, source_type=PlaylistSourceType.URL, **metadata)


def _xtream(name: str = "Provider", password: str = "old-secret", server: str = "https://tv.example"):
    return PlaylistReference(
        name=name, source_type=PlaylistSourceType.XTREAM, xtream=XtreamCredentials(server, "alice", password)
    )


class Library:
    """A real database behind a dialog, with one favorite and one history entry per source."""

    def __init__(self, tmp_path, *references: PlaylistReference):
        db = SQLiteConnection(db_path=tmp_path / "library.db")
        self.repository = PlaylistRepository(db)
        self.favorites = FavoritesRepository(db)
        self.history = HistoryRepository(db)
        self.controller = PlaylistController(PlaylistService(self.repository))
        self.saves: list[dict[str, str]] = []
        self.failures = 0
        self.repository.save_playlists(list(references))
        for reference in references:
            channel = Channel(name=reference.name, url=f"http://streams.example/{reference.name}")
            channel.playlist_path = reference.source_identity
            self.favorites.add_favorite(channel)
            self.history.record_channel(channel, reference.source_identity, played_at=1)

    def save(self, playlists, previous) -> bool:
        self.saves.append(previous)
        if self.failures:
            self.failures -= 1
            return False
        return self.controller.import_playlists(playlists, previous_identities=previous) is not None

    def dialog(self, active: str = "") -> PlaylistManagerDialog:
        dialog = PlaylistManagerDialog()
        dialog.set_playlist_validator(self.controller.validate_playlist_reference_detailed)
        dialog.set_source_counter(self.controller.source_data_counts)
        dialog.set_playlist_saver(self.save)
        dialog.set_playlists(self.controller.get_saved_playlists())
        dialog.set_active_playlist(active)
        return dialog

    def favorite_owners(self) -> dict[str, str]:
        """Favorite name (the source it was saved under) -> identity that holds it now."""
        return {channel.name: channel.playlist_path for channel in self.favorites.get_favorites()}

    def urls(self) -> dict[str, str]:
        return {reference.name: reference.path for reference in self.controller.get_saved_playlists()}


def _id(url: str) -> str:
    return f"url::{url}"


def _row(dialog, name: str) -> int:
    for index in range(dialog.playlist_list.count()):
        if dialog.playlist_list.item(index).data(Qt.ItemDataRole.UserRole).name == name:
            return index
    raise AssertionError(name)


def _entry(dialog, name: str) -> PlaylistReference:
    return dialog.playlist_list.item(_row(dialog, name)).data(Qt.ItemDataRole.UserRole)


def _answer_inputs(monkeypatch, *answers: str) -> None:
    pending = list(answers)
    monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: (pending.pop(0), True))


def _edit_url(monkeypatch, dialog, name: str, url: str, new_name: str | None = None) -> None:
    dialog.playlist_list.setCurrentRow(_row(dialog, name))
    _answer_inputs(monkeypatch, new_name or name, url)
    dialog._edit_playlist()


def _answer_box(monkeypatch, answer) -> list[tuple]:
    asked: list[tuple] = []

    def question(*args, **kwargs):
        asked.append(args)
        return answer

    monkeypatch.setattr(QMessageBox, "question", question)
    return asked


def _remove(monkeypatch, dialog, name: str, answer=YES) -> str:
    asked = _answer_box(monkeypatch, answer)
    dialog.playlist_list.setCurrentRow(_row(dialog, name))
    dialog._remove_playlist()
    assert asked[0][4] == CANCEL, "the safe button must be the default"
    return asked[0][2]


def _close(dialog, how: str) -> None:
    dialog.show()
    if how == "button":
        dialog.cancel_button.click()
    elif how == "escape":
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
    elif how == "window":
        dialog.close()
    else:
        dialog.select_button.click()


@pytest.mark.parametrize("how", ["button", "escape", "window", "load"])
def test_changes_are_saved_however_the_dialog_closes(qapp, tmp_path, monkeypatch, how):
    library = Library(tmp_path, _url("A", A), _url("B", B))
    dialog = library.dialog()
    loaded: list[PlaylistReference] = []
    dialog.playlist_selected.connect(lambda ref: loaded.append(library.urls()[ref.name]))
    _edit_url(monkeypatch, dialog, "A", C)
    _remove(monkeypatch, dialog, "B")
    dialog.playlist_list.setCurrentRow(_row(dialog, "A"))

    _close(dialog, how)

    assert not dialog.isVisible()
    assert library.urls() == {"A": C}
    assert library.favorite_owners() == {"A": _id(C)}
    assert library.saves == [{_id(A): _id(C)}]
    # Loading happens only once the change is stored.
    assert loaded == ([C] if how == "load" else [])


@pytest.mark.parametrize("how", ["button", "escape", "window", "load"])
def test_closing_without_changes_writes_nothing(qapp, tmp_path, how):
    library = Library(tmp_path, _url("A", A))

    _close(library.dialog(), how)

    assert library.saves == []


def test_two_edits_map_the_original_identity_to_the_final_one(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog()

    _edit_url(monkeypatch, dialog, "A", B)
    _edit_url(monkeypatch, dialog, "A", C)
    dialog.reject()

    assert library.saves == [{_id(A): _id(C)}]
    assert library.favorite_owners() == {"A": _id(C)}
    assert library.repository.count_source_data(_id(C)) == (1, 1)


def test_edit_and_revert_keeps_data_and_metadata_and_writes_nothing(qapp, tmp_path, monkeypatch):
    original = _url("A", A, channel_count=7, last_loaded_at="2026-01-02 10:00", last_status="ready")
    library = Library(tmp_path, original)
    dialog = library.dialog()

    _edit_url(monkeypatch, dialog, "A", B)
    _edit_url(monkeypatch, dialog, "A", A)
    assert _entry(dialog, "A") == original
    dialog.reject()

    assert library.saves == []
    assert library.favorite_owners() == {"A": _id(A)}


def test_edit_then_remove_deletes_the_originals_data(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A), _url("B", B))
    dialog = library.dialog()
    _edit_url(monkeypatch, dialog, "A", C)

    question = _remove(monkeypatch, dialog, "A")
    dialog.reject()

    assert "Favorites: 1. History entries: 1." in question
    assert library.urls() == {"B": B}
    assert library.favorite_owners() == {"B": _id(B)}


def test_counts_that_cannot_be_read_are_unknown_rather_than_zero(tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A))

    def broken(identity):
        raise RepositoryError("unreadable")

    monkeypatch.setattr(library.repository, "count_source_data", broken)

    assert library.controller.source_data_counts(_url("A", A)) is None


@pytest.mark.parametrize(
    ("counts", "shown"),
    [(None, "They could not be counted."), ((0, 0), "Favorites: 0. History entries: 0.")],
)
def test_removal_question_tells_unknown_counts_from_zero(qapp, tmp_path, monkeypatch, counts, shown):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog()
    dialog.set_source_counter(lambda _ref: counts)

    question = _remove(monkeypatch, dialog, "A", CANCEL)  # also checks that Cancel is the default

    assert "saved favorites and history are deleted too" in question
    assert question.endswith(shown)


def test_removing_and_adding_the_same_source_again_keeps_its_data(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog()
    _remove(monkeypatch, dialog, "A")

    dialog._add_item("Again", A, True)
    dialog.reject()

    assert library.urls() == {"Again": A}
    assert library.favorite_owners() == {"A": _id(A)}


def test_two_entries_can_swap_addresses_and_their_data_follows(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A), _url("B", B))
    dialog = library.dialog()

    _edit_url(monkeypatch, dialog, "A", C)
    _edit_url(monkeypatch, dialog, "B", A)
    _edit_url(monkeypatch, dialog, "A", B)
    dialog.reject()

    assert library.saves == [{_id(A): _id(B), _id(B): _id(A)}]
    assert library.urls() == {"A": B, "B": A}
    assert library.favorite_owners() == {"A": _id(B), "B": _id(A)}


@pytest.mark.parametrize("how", ["button", "escape", "window", "load"])
def test_failed_save_keeps_the_dialog_and_a_retry_still_maps_from_the_original(qapp, tmp_path, monkeypatch, how):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog()
    loaded = []
    dialog.playlist_selected.connect(loaded.append)
    asked = _answer_box(monkeypatch, CANCEL)
    library.failures = 1
    _edit_url(monkeypatch, dialog, "A", B)

    _close(dialog, how)

    assert dialog.isVisible()
    assert asked[0][4] == CANCEL
    assert "could not be saved" in dialog.feedback_label.text()
    assert _entry(dialog, "A").path == B
    assert loaded == []
    assert library.favorite_owners() == {"A": _id(A)}

    _edit_url(monkeypatch, dialog, "A", C)
    dialog.reject()

    assert not dialog.isVisible()
    assert library.saves[-1] == {_id(A): _id(C)}
    assert library.favorite_owners() == {"A": _id(C)}


def test_failed_save_can_be_discarded_on_request(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog()
    _answer_box(monkeypatch, QMessageBox.StandardButton.Discard)
    library.failures = 1
    _edit_url(monkeypatch, dialog, "A", B)

    _close(dialog, "load")

    assert not dialog.isVisible()
    assert dialog.result() == QDialog.DialogCode.Rejected
    assert library.urls() == {"A": A}


def test_a_saver_that_raises_keeps_the_dialog_open(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog()

    def broken(playlists, previous):
        raise RepositoryError("disk full")

    dialog.set_playlist_saver(broken)
    _answer_box(monkeypatch, CANCEL)
    _edit_url(monkeypatch, dialog, "A", B)

    _close(dialog, "window")

    assert dialog.isVisible()
    dialog.set_playlist_saver(library.save)


def test_cancelling_the_removal_changes_nothing(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog()

    question = _remove(monkeypatch, dialog, "A", CANCEL)
    dialog.reject()

    assert "'A'" in question
    assert "lists.example" in question
    assert library.saves == []
    assert dialog.playlist_list.count() == 1


def test_details_follow_the_selection_after_removal(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A), _url("B", B))
    dialog = library.dialog()

    _remove(monkeypatch, dialog, "A")

    assert dialog.playlist_list.currentItem() is not None
    assert dialog.detail_name.text() == "B"
    assert dialog.details_form_host.isVisibleTo(dialog)
    assert dialog.select_button.isEnabled()


def test_the_active_playlist_can_be_repointed_but_not_removed(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog(active=_id(A))
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))
    dialog.playlist_list.setCurrentRow(0)

    _edit_url(monkeypatch, dialog, "A", B)

    assert _entry(dialog, "A").path == B
    assert "reloaded" in dialog.feedback_label.text()
    assert "ACTIVE" in dialog.playlist_list.currentItem().text()
    dialog._remove_playlist()
    assert len(warnings) == 1
    dialog.done(QDialog.DialogCode.Accepted)
    assert library.favorite_owners() == {"A": _id(B)}


@pytest.mark.parametrize(
    ("url", "new_name", "expected"),
    [(B, "A", (0, "", "")), (A, "Renamed", (7, "2026-01-02 10:00", "ready"))],
)
def test_only_a_changed_source_resets_count_date_and_status(qapp, tmp_path, monkeypatch, url, new_name, expected):
    library = Library(tmp_path, _url("A", A, channel_count=7, last_loaded_at="2026-01-02 10:00", last_status="ready"))
    dialog = library.dialog()

    _edit_url(monkeypatch, dialog, "A", url, new_name)

    entry = _entry(dialog, new_name)
    assert (entry.channel_count, entry.last_loaded_at, entry.last_status) == expected


def test_an_edit_cancels_the_running_test_of_that_entry(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _xtream())
    dialog = library.dialog()
    started: list = []
    monkeypatch.setattr(dialog._thread_pool, "start", started.append)
    dialog.set_playlist_tester(lambda ref, **_kwargs: _xtream(password="old-secret"))
    dialog._test_selected_playlist()

    # Same identity, other password: the pending result describes the old one.
    dialog._apply_edit(dialog.playlist_list.item(0), _xtream(password="new-secret"))
    started[0].run()

    assert "verified" not in dialog.feedback_label.text()
    assert _entry(dialog, "Provider").last_status == ""
    assert dialog._validation_messages == {}


def test_path_and_messages_hide_passwords_and_tokens(qapp):
    dialog = PlaylistManagerDialog()
    dialog.set_playlists([_url("Secret", "http://bob:hunter2@lists.example/get/tok123?token=tok456")])

    shown = [dialog.detail_path.text(), dialog.detail_path.toolTip(), dialog.detail_path.accessibleName()]
    assert shown[0] == "http://lists.example/…"
    dialog._set_feedback("error", "Failed: http://lists.example/live/bob/hunter2/1.ts")
    shown.append(dialog.feedback_label.text())
    for text in shown:
        assert "hunter2" not in text
        assert "tok" not in text


@pytest.mark.parametrize(
    ("typed", "used", "insecure"),
    [
        ("tv.example:8080", "http://tv.example:8080", True),
        ("http://tv.example", "", True),
        ("https://tv.example", "", False),
        ("", "", False),
    ],
)
def test_xtream_form_shows_the_address_and_warns_about_http(qapp, typed, used, insecure):
    dialog = XtreamSourceDialog()

    dialog.server_input.setText(typed)

    assert dialog.address_label.isVisibleTo(dialog) is bool(used)
    assert used in dialog.address_label.text()
    assert dialog.insecure_label.isVisibleTo(dialog) is insecure
    assert dialog.insecure_label.property("stateTone") == "warning"
    assert dialog.insecure_label.accessibleName() == UNENCRYPTED_WARNING
    assert dialog.server_input.accessibleDescription() == (UNENCRYPTED_WARNING if insecure else "")


def test_xtream_password_placeholder_and_field_when_editing_only(qapp):
    assert XtreamSourceDialog().password_input.placeholderText() == ""
    editing = XtreamSourceDialog(reference=_xtream())
    assert "keep the saved password" in editing.password_input.placeholderText()
    assert editing.password_input.text() == ""
    assert editing.password_input.echoMode() == QLineEdit.EchoMode.Password


def _fill(form: XtreamSourceDialog, name: str) -> None:
    form.name_input.setText(name)
    form.server_input.setText("https://tv.example")
    form.username_input.setText("alice")
    form.password_input.setText("typed-secret")


def test_xtream_form_stays_filled_on_a_duplicate_and_submits_once(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _xtream())
    dialog = library.dialog()
    seen: list[tuple[str, str]] = []

    def fill_and_submit(form):
        _fill(form, "Second")
        form.accept()
        seen.append((form.error_label.text(), form.password_input.text()))
        form.username_input.setText("carol")
        form.accept()
        form.accept()  # a second click while the form is already accepted
        return form.result()

    monkeypatch.setattr(XtreamSourceDialog, "exec", fill_and_submit)

    dialog._add_playlist_xtream()

    assert seen == [("That playlist is already in the library.", "typed-secret")]
    assert dialog.playlist_list.count() == 2


def test_editing_an_xtream_entry_asks_for_the_name_only_in_the_form(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _xtream())
    dialog = library.dialog()
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: pytest.fail("name asked twice"))

    def rename(form):
        form.name_input.setText("Renamed")
        form.accept()
        return form.result()

    monkeypatch.setattr(XtreamSourceDialog, "exec", rename)

    dialog._edit_playlist()

    assert _entry(dialog, "Renamed").xtream.password == "old-secret"


@pytest.mark.parametrize("how", ["double-click", "enter"])
def test_double_click_and_enter_load_the_source(qapp, tmp_path, monkeypatch, how):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog()
    loaded: list[str] = []
    dialog.playlist_selected.connect(lambda ref: loaded.append(ref.name))
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: pytest.fail("opened the editor"))
    dialog.show()
    dialog.playlist_list.setFocus()

    if how == "enter":
        QTest.keyClick(dialog.playlist_list, Qt.Key.Key_Return)
    else:
        dialog.playlist_list.itemDoubleClicked.emit(dialog.playlist_list.item(0))

    assert loaded == ["A"]
    assert not dialog.isVisible()


def test_context_menu_belongs_to_the_dialog(qapp, tmp_path, monkeypatch):
    library = Library(tmp_path, _url("A", A))
    dialog = library.dialog()
    parents = []
    monkeypatch.setattr(QMenu, "exec", lambda menu, *_args: parents.append(menu.parent()))
    dialog.show()

    item = dialog.playlist_list.item(0)
    dialog._show_context_menu(dialog.playlist_list.visualItemRect(item).center())

    assert parents == [dialog]
    dialog.close()


@pytest.mark.parametrize("load_chosen", [False, True])
def test_window_saves_through_the_dialog_and_reloads_a_changed_account(qapp, monkeypatch, load_chosen):
    window = app_main.create_window()
    try:
        controller = window.playlist_controller
        reference = _xtream()
        controller.import_playlists([reference], previous_identities={})
        window._active_playlist_path = reference.source_identity
        loads: list[PlaylistReference] = []
        monkeypatch.setattr(controller, "load_playlist", loads.append)
        saved_with: list = []
        real_import = controller.import_playlists

        def spy(playlists, **kwargs):
            saved_with.append(kwargs["previous_identities"])
            return real_import(playlists, **kwargs)

        monkeypatch.setattr(controller, "import_playlists", spy)

        def change_password(dialog):
            dialog._apply_edit(dialog.playlist_list.item(0), _xtream(password="new-secret"))
            if load_chosen:
                dialog.select_button.click()
            else:
                dialog.reject()

        monkeypatch.setattr(main_window_module.PlaylistManagerDialog, "exec", change_password)

        window._open_playlist_manager()

        assert saved_with == [{}]
        assert [ref.xtream.password for ref in loads] == ["new-secret"]
        assert window._active_playlist_path == reference.source_identity
    finally:
        window.close()
