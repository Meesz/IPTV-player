"""Player state machine, watchdog, audio state, fullscreen and HTTP options against a fake VLC.

Timers are driven by emitting their timeout signal; nothing sleeps.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QEvent, QPointF, Qt
from PyQt6.QtGui import QKeyEvent, QMouseEvent
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from core.models import Channel, Playlist
from infra.playback import vlc_backend
from infra.playback.vlc_backend import VLCBackend
from ui.widgets.player_widget import PlayerWidget
from ui.windows.main_window import MainWindow

URL = "http://provider.example/live/alice/SECRETTOKEN/101.ts"
OTHER = "http://provider.example/live/alice/SECRETTOKEN/102.ts"


@pytest.fixture
def player(qapp, monkeypatch):
    vlc_player = MagicMock()
    vlc_player.get_length.return_value = 0
    vlc_player.get_time.return_value = 0
    vlc_player.is_playing.return_value = True
    instance = MagicMock()
    instance.media_new.return_value.get_stats.return_value = False
    monkeypatch.setattr(VLCBackend, "initialize", classmethod(lambda cls: (True, "")))
    monkeypatch.setattr(VLCBackend, "get_vlc", classmethod(lambda cls: MagicMock()))
    monkeypatch.setattr(VLCBackend, "get_instance", classmethod(lambda cls: instance))
    monkeypatch.setattr(VLCBackend, "create_player", classmethod(lambda cls: vlc_player))
    monkeypatch.setattr(VLCBackend, "bind_video_output", classmethod(lambda cls, *_args: (True, None)))
    widget = PlayerWidget()
    yield widget
    widget.shutdown()
    widget.deleteLater()


def _fire(widget, kind, value=0.0, generation=None):
    """Deliver a VLC event the way the callbacks do: tagged and queued."""
    handler = widget.event_handler
    handler.vlc_event.emit(handler.generation if generation is None else generation, kind, value)
    QApplication.processEvents()


def _tick(widget, count, advance=False):
    for _ in range(count):
        if advance:
            widget.player.get_time.return_value += 1000
        widget.watchdog_timer.timeout.emit()


def _playing(widget, url=URL):
    widget.play(url)
    _fire(widget, "playing")
    assert widget.current_state == "playing"


def _urls(widget):
    return [call.args[0] for call in widget.instance.media_new.call_args_list]


def test_end_of_live_stream_reconnects(player):
    _playing(player)

    _fire(player, "ended")

    assert player.current_state == "reconnecting"
    assert player.reconnect_timer.isActive()


def test_end_of_finite_media_just_ends(player):
    _playing(player)
    player.player.get_length.return_value = 60_000

    _fire(player, "ended")

    assert player.current_state == "idle"
    assert not player.reconnect_timer.isActive()
    assert not player.watchdog_timer.isActive()


def test_attempts_reset_only_after_stable_playback(player):
    _playing(player)
    _fire(player, "ended")
    player.reconnect_timer.timeout.emit()
    _fire(player, "playing")
    _tick(player, 9, advance=True)
    assert player.reconnect_attempts == 1

    _tick(player, 1, advance=True)

    assert player.reconnect_attempts == 0


@pytest.mark.parametrize("recovery", ["buffer_full", "playing", "time_advances"])
def test_rebuffering_returns_to_live(player, recovery):
    _playing(player)
    _fire(player, "buffering", 96)
    assert player.current_state == "buffering"

    if recovery == "buffer_full":
        _fire(player, "buffering", 100)
    elif recovery == "playing":
        _fire(player, "playing")
    else:
        _tick(player, 1, advance=True)

    assert player.current_state == "playing"
    assert player.status_overlay.isHidden()


@pytest.mark.parametrize("before", ["connecting", "reconnecting", "error"])
def test_stopped_event_keeps_state(player, before):
    player.play(URL)
    if before == "reconnecting":
        _fire(player, "error")
    elif before == "error":
        player.max_reconnect_attempts = 0
        _fire(player, "error")

    _fire(player, "stopped", generation=player._generation)

    assert player.current_state == before


def test_final_error_names_reason_and_retry_and_stays(player):
    player.max_reconnect_attempts = 0
    _playing(player)
    states = []
    player.playback_state_changed.connect(lambda state, detail: states.append((state, detail)))

    _fire(player, "ended")
    _fire(player, "stopped")

    assert states == [("error", "The stream ended. Press Retry to try again.")]
    assert player.placeholder.text() == "The stream ended\nPress Retry to try again."


def test_watchdog_reconnects_when_stream_never_starts(player):
    player.play(URL)
    _tick(player, 14)
    assert player.current_state == "connecting"

    _tick(player, 1)

    assert player.current_state == "reconnecting"
    assert "did not start" in player.placeholder.text()
    player.player.stop.assert_called()


def test_watchdog_reconnects_when_time_stops_advancing(player):
    _playing(player)
    _tick(player, 3, advance=True)
    _tick(player, 11)
    assert player.current_state == "playing"

    _tick(player, 1)

    assert player.current_state == "reconnecting"
    assert "stopped sending data" in player.placeholder.text()


def test_watchdog_leaves_an_advancing_stream_alone(player):
    _playing(player)

    _tick(player, 60, advance=True)

    assert player.current_state == "playing"


def test_events_after_stop_are_ignored_and_retry_still_works(player):
    player.play(URL)
    old = player.event_handler.generation

    player.stop()
    for kind in ("error", "playing", "ended", "buffering"):
        _fire(player, kind, generation=old)

    assert player.current_state == "idle"
    assert not player.reconnect_timer.isActive()
    assert not player.watchdog_timer.isActive()
    assert player.retry_now() is True
    assert player.current_state == "connecting"


def test_events_from_the_replaced_channel_are_ignored(player):
    player.play(URL)
    old = player.event_handler.generation
    player.debounce_timer.stop()
    player.play(OTHER)

    _fire(player, "error", generation=old)

    assert player.current_state == "connecting"
    assert not player.reconnect_timer.isActive()


def test_events_fired_during_set_media_keep_the_old_generation(player):
    _playing(player)
    player.player.set_media.side_effect = lambda _media: player.event_handler._on_error(None)
    player.debounce_timer.stop()

    player.play(OTHER)
    QApplication.processEvents()

    assert player.current_state == "connecting"


def test_callbacks_do_not_call_libvlc(player):
    player.play(URL)
    player.player.reset_mock()

    player.event_handler._on_playing(None)
    player.event_handler._on_end_reached(None)

    assert player.player.method_calls == []


def test_fast_zapping_opens_only_the_first_and_last_channel(player):
    for index in range(5):
        player.play(f"http://provider.example/{index}")

    assert _urls(player) == ["http://provider.example/0"]
    assert player.current_state == "connecting"

    player.debounce_timer.timeout.emit()

    assert _urls(player) == ["http://provider.example/0", "http://provider.example/4"]


def test_stop_cancels_a_debounced_start(player):
    player.play(URL)
    player.play(OTHER)

    player.stop()
    player.debounce_timer.timeout.emit()

    assert _urls(player) == [URL]


def test_replaying_the_current_channel_does_nothing_unless_forced(player):
    _playing(player)

    player.play(URL)

    assert _urls(player) == [URL]
    assert player.current_state == "playing"
    player.play(URL, force=True)
    assert _urls(player) == [URL, URL]


def test_play_after_final_error_starts_again(player):
    player.max_reconnect_attempts = 0
    player.play(URL)
    _fire(player, "error")
    player.debounce_timer.stop()

    player.play(URL)

    assert _urls(player) == [URL, URL]


def test_volume_and_mute_survive_being_stopped_and_are_applied_on_playing(player):
    player.player.audio_get_mute.return_value = -1
    player.set_volume(30)

    assert player.toggle_mute() is True
    assert player.toggle_mute() is False
    assert player.toggle_mute() is True
    assert player.is_muted() is True

    player.player.reset_mock()
    _playing(player)

    player.player.audio_set_volume.assert_called_once_with(30)
    player.player.audio_set_mute.assert_called_once_with(True)


def test_audio_restored_by_the_output_is_corrected_only_while_starting(player):
    player.set_volume(30)
    player.set_muted(True)
    _playing(player)
    player.player.audio_get_volume.return_value = 90
    player.player.audio_get_mute.return_value = 0
    player.player.reset_mock()

    _fire(player, "audio")

    player.player.audio_set_volume.assert_called_once_with(30)
    player.player.audio_set_mute.assert_called_once_with(True)

    # Later changes come from the system mixer and are left alone.
    _tick(player, 3, advance=True)
    player.player.reset_mock()
    _fire(player, "audio")

    player.player.audio_set_volume.assert_not_called()
    player.player.audio_set_mute.assert_not_called()


def test_placeholder_follows_the_state_with_one_overlay_timer(player):
    neutral = player.placeholder.text()
    player.play(URL)
    assert player.placeholder.text() == "Connecting to the channel..."

    _fire(player, "buffering", 10)
    assert player.overlay_timer.isActive()
    player.stop()

    assert player.placeholder.text() == neutral
    assert player.status_overlay.isHidden()
    assert not player.overlay_timer.isActive()


@pytest.fixture
def hosted(player):
    class Host(QWidget):
        keys: list[int] = []

        def keyPressEvent(self, event):
            self.keys.append(event.key())

    window = Host()
    QVBoxLayout(window).addWidget(player)
    window.show()
    yield window, player
    if player.is_fullscreen:
        player.toggle_fullscreen()
    player.setParent(None)
    window.deleteLater()


def _press(widget, key):
    QApplication.sendEvent(widget, QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier))


@pytest.mark.parametrize("key", [Qt.Key.Key_F, Qt.Key.Key_Escape])
def test_fullscreen_can_be_left_after_the_stream_ends(hosted, key):
    window, player = hosted
    _playing(player)
    assert player.toggle_fullscreen() is True
    assert player.fullscreen_window.screen() is window.screen()
    player.player.is_playing.return_value = False

    _press(player.fullscreen_window, key)

    assert not player.is_fullscreen


def test_fullscreen_double_click_exits_when_not_playing(hosted):
    _window, player = hosted
    _playing(player)
    player.toggle_fullscreen()
    player.player.is_playing.return_value = False

    point = QPointF(10, 10)
    button = Qt.MouseButton.LeftButton
    event = QMouseEvent(QEvent.Type.MouseButtonDblClick, point, point, button, button, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(player, event)

    assert not player.is_fullscreen


def test_fullscreen_forwards_mute_and_space_to_the_main_window(hosted):
    window, player = hosted
    _playing(player)
    player.toggle_fullscreen()

    _press(player.fullscreen_window, Qt.Key.Key_M)
    _press(player.fullscreen_window, Qt.Key.Key_Space)

    assert window.keys == [Qt.Key.Key_M, Qt.Key.Key_Space]
    assert player.is_fullscreen


def test_fullscreen_forwards_the_zapping_and_volume_keys(hosted):
    window, player = hosted
    _playing(player)
    player.toggle_fullscreen()
    keys = [Qt.Key.Key_PageUp, Qt.Key.Key_PageDown, Qt.Key.Key_Backspace]

    for key in keys:
        _press(player.fullscreen_window, key)
    for key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
        QApplication.sendEvent(
            player.fullscreen_window, QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.ControlModifier)
        )

    assert window.keys == [*keys, Qt.Key.Key_Up, Qt.Key.Key_Down]


def test_fullscreen_hides_the_idle_cursor_until_the_mouse_moves(hosted):
    _window, player = hosted
    _playing(player)
    player.toggle_fullscreen()
    assert player.cursor_timer.isActive()

    player.cursor_timer.timeout.emit()
    assert player.cursor().shape() == Qt.CursorShape.BlankCursor

    point = QPointF(5, 5)
    none = Qt.MouseButton.NoButton
    move = QMouseEvent(QEvent.Type.MouseMove, point, point, none, none, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(player.video_surface, move)

    assert player.cursor().shape() != Qt.CursorShape.BlankCursor


def test_http_options_are_passed_and_cannot_smuggle_a_second_option(player):
    player.play(URL, user_agent="Agent/1\r\n:sout=file\x00x", referrer="http://ref.example/" + "a" * 2000)

    options = [call.args[0] for call in player.instance.media_new.return_value.add_option.call_args_list]
    assert "http-user-agent=Agent/1:sout=filex" in options
    (referrer,) = [option for option in options if option.startswith("http-referrer=")]
    assert len(referrer) == len("http-referrer=") + 512
    assert not any("\n" in option or "\x00" in option for option in options)


def test_retry_keeps_the_http_options(player):
    player.play(URL, user_agent="Agent/1")
    player.instance.media_new.return_value.reset_mock()

    player.retry_now()

    player.instance.media_new.return_value.add_option.assert_any_call("http-user-agent=Agent/1")


def test_stored_entry_takes_http_headers_from_the_loaded_playlist():
    listed = Channel(name="News", url=URL, http_user_agent="Agent/1", http_referrer="http://ref.example/")
    widget = MagicMock()
    window = SimpleNamespace(
        _current_playlist=lambda: Playlist(name="P", channels=[listed]),
        _active_playlist_path="p.m3u",
        right_panel=SimpleNamespace(player_widget=widget),
    )

    MainWindow._start_player(window, Channel(name="News", url=URL, playlist_path="p.m3u"))

    widget.play.assert_called_once_with(URL, user_agent="Agent/1", referrer="http://ref.example/")


def test_no_vlc_instance_is_reported_as_unavailable(monkeypatch):
    fake = MagicMock()
    fake.Instance.return_value = None
    monkeypatch.setitem(__import__("sys").modules, "vlc", fake)
    monkeypatch.setattr(vlc_backend.sys, "platform", "linux")
    monkeypatch.setattr(VLCBackend, "_instance", None)
    monkeypatch.setattr(VLCBackend, "_vlc", None)

    success, message = VLCBackend.initialize()

    assert success is False
    assert "VLC could not be started" in message


def _with_statistics(widget, step):
    """VLC reports statistics whose decoded count grows by ``step`` each time it is asked."""
    media = widget.instance.media_new.return_value
    seen = [0]

    def get_stats(stats):
        seen[0] += step
        stats.decoded_video, stats.decoded_audio, stats.displayed_pictures = seen[0], 0, 0
        return True

    media.get_stats.side_effect = get_stats
    widget.vlc.MediaStats = SimpleNamespace


def test_a_stream_without_a_clock_lives_while_pictures_are_decoded(player):
    _with_statistics(player, 25)
    _playing(player)

    _tick(player, 40)

    assert player.current_state == "playing"
    assert player.reconnect_attempts == 0


def test_a_stream_without_a_clock_stalls_when_decoding_stops(player):
    _with_statistics(player, 0)
    _playing(player)

    _tick(player, 14)

    assert player.current_state == "reconnecting"


def test_a_clock_that_stops_is_a_stall_even_while_statistics_grow(player):
    _with_statistics(player, 25)
    _playing(player)
    _tick(player, 3, advance=True)

    _tick(player, 12)

    assert player.current_state == "reconnecting"


def test_a_new_source_address_is_used_by_later_attempts_only(player, caplog):
    _playing(player)
    started = player.instance.media_new.call_count

    player.update_source(URL, OTHER, user_agent="UA/2")

    assert player.instance.media_new.call_count == started
    assert player.current_state == "playing"
    assert player.retry_now()
    player.instance.media_new.assert_called_with(OTHER)
    player.instance.media_new.return_value.add_option.assert_any_call("http-user-agent=UA/2")
    assert "SECRETTOKEN" not in caplog.text

    player.update_source("http://unrelated.example/x", URL)
    assert player.current_url == OTHER


def test_a_covered_video_stays_hidden_while_the_stream_runs(player):
    _playing(player)
    _fire(player, "vout", 1)
    assert player.page_stack.currentWidget() is player.video_surface

    player.set_video_covered(True)
    _fire(player, "vout", 1)

    assert player.page_stack.currentWidget() is player.message_surface
    assert player.current_state == "playing"
    player.player.stop.assert_not_called()

    player.set_video_covered(False)
    assert player.page_stack.currentWidget() is player.video_surface
