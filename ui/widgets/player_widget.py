import logging
import re

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QGuiApplication, QKeyEvent
from PyQt6.QtWidgets import QApplication, QFrame, QLabel, QStackedLayout, QVBoxLayout, QWidget

from infra.playback.vlc_backend import VLCBackend

logger = logging.getLogger(__name__)

# Playback errors may echo the stream URL, and Xtream URLs carry the password in the path.
# The lookbehind tries each run of scheme characters once, however long it is.
_URL_RE = re.compile(r"(?<![a-z0-9+.-])[0-9+.-]*[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)

# Header values come from an untrusted playlist.
_UNSAFE_OPTION_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
_MAX_OPTION_LENGTH = 512

_IDLE_TEXT = "No channel playing\nPick a channel from the guide to start watching."
_RETRY_HINT = "Press Retry to try again."
_ACTIVE_STATES = ("connecting", "buffering", "playing")

_DEBOUNCE_MS = 200
_WATCHDOG_MS = 1000
# Watchdog limits, in ticks of _WATCHDOG_MS.
_CONNECT_TIMEOUT_TICKS = 15
_STALL_TIMEOUT_TICKS = 12
_STABLE_TICKS = 10
_AUDIO_SETTLE_TICKS = 3
_CURSOR_HIDE_MS = 3000
_WHEEL_STEP = 120  # angle delta of one wheel notch
# Keys the fullscreen window hands to the main window.
_FORWARDED_KEYS = (Qt.Key.Key_M, Qt.Key.Key_Space, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown, Qt.Key.Key_Backspace)


def _mask_urls(text: str) -> str:
    return _URL_RE.sub("<url>", text)


def _clean_option_value(value: str) -> str:
    return _UNSAFE_OPTION_CHARS.sub("", value)[:_MAX_OPTION_LENGTH].strip()


class MediaEventHandler(QObject):
    """Forwards VLC media events, tagged with the playback generation, to the Qt thread.

    libvlc calls these methods on its own threads, so they must not call libvlc.
    """

    vlc_event = pyqtSignal(int, str, float)

    def __init__(self, player):
        super().__init__()
        self.player = player
        self.vlc = VLCBackend.get_vlc()
        self.generation = 0
        self._setup_events()

    def _setup_events(self) -> None:
        if not self.player:
            return

        events = self.player.event_manager()
        events.event_attach(self.vlc.EventType.MediaPlayerPlaying, self._on_playing)
        events.event_attach(self.vlc.EventType.MediaPlayerStopped, self._on_stopped)
        events.event_attach(self.vlc.EventType.MediaPlayerEndReached, self._on_end_reached)
        events.event_attach(self.vlc.EventType.MediaPlayerEncounteredError, self._on_error)
        events.event_attach(self.vlc.EventType.MediaPlayerBuffering, self._on_buffering)
        events.event_attach(self.vlc.EventType.MediaPlayerVout, self._on_vout)
        for name in ("MediaPlayerAudioVolume", "MediaPlayerMuted", "MediaPlayerUnmuted"):
            events.event_attach(getattr(self.vlc.EventType, name), self._on_audio_changed)

    def _emit(self, kind: str, value: float = 0.0) -> None:
        self.vlc_event.emit(self.generation, kind, float(value))

    def _on_audio_changed(self, event) -> None:
        self._emit("audio")

    def _on_vout(self, event) -> None:
        self._emit("vout", event.u.new_count if hasattr(event, "u") else 0)

    def _on_playing(self, event) -> None:
        self._emit("playing")

    def _on_stopped(self, event) -> None:
        self._emit("stopped")

    def _on_end_reached(self, event) -> None:
        self._emit("ended")

    def _on_error(self, event) -> None:
        logger.error("VLC reported MediaPlayerEncounteredError")
        self._emit("error")

    def _on_buffering(self, event) -> None:
        self._emit("buffering", event.u.new_cache if hasattr(event, "u") else 0)


class FullscreenPlayerWindow(QWidget):
    exit_requested = pyqtSignal()
    key_forwarded = pyqtSignal(object)

    def __init__(self):
        super().__init__(None, Qt.WindowType.Window)
        self.setWindowTitle("Simple IPTV Player")
        self.setObjectName("player_fullscreen_window")
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._layout = layout

    def set_player_widget(self, widget: QWidget) -> None:
        if self._layout.indexOf(widget) == -1:
            self._layout.addWidget(widget)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (Qt.Key.Key_Escape, Qt.Key.Key_F):
            self.exit_requested.emit()
            event.accept()
            return
        volume_key = key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        if volume_key or key in _FORWARDED_KEYS:
            self.key_forwarded.emit(event)
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        self.exit_requested.emit()
        event.ignore()


class VideoSurface(QWidget):
    """Native window VLC renders into. It has no children and Qt never paints it."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("player_video_surface")
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)
        self.setAttribute(Qt.WidgetAttribute.WA_PaintOnScreen, True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)

    def paintEngine(self):
        return None

    def paintEvent(self, event) -> None:
        return None


class PlayerWidget(QFrame):
    """A widget that displays and controls VLC media playback.

    Every start gets a new generation; VLC events from an earlier one are dropped.
    """

    playback_state_changed = pyqtSignal(str, str)
    volume_step_requested = pyqtSignal(int)  # wheel notches over the video; up is positive

    def __init__(self):  # noqa: PLR0915  (Qt widget setup; pre-existing size)
        super().__init__()
        self._wheel_delta = 0
        self.setObjectName("player_canvas")
        self.setMinimumSize(480, 270)
        self.page_stack = QStackedLayout(self)
        self.page_stack.setContentsMargins(0, 0, 0, 0)
        self.page_stack.setStackingMode(QStackedLayout.StackingMode.StackOne)

        # Status text lives on its own page: Qt must never paint into the VLC render window.
        self.message_surface = QFrame()
        self.message_surface.setObjectName("player_message_surface")
        self.message_surface.setFrameStyle(QFrame.Shape.NoFrame)
        self.message_layout = QVBoxLayout(self.message_surface)
        self.message_layout.setContentsMargins(0, 0, 0, 0)
        self.page_stack.addWidget(self.message_surface)

        self.video_surface = VideoSurface()
        self.page_stack.addWidget(self.video_surface)

        self.placeholder = QLabel(_IDLE_TEXT)
        self.placeholder.setTextFormat(Qt.TextFormat.PlainText)
        self.placeholder.setObjectName("player_placeholder")
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder.setWordWrap(True)
        self.message_layout.addWidget(self.placeholder)

        self.status_overlay = QLabel(self.message_surface)
        self.status_overlay.setTextFormat(Qt.TextFormat.PlainText)
        self.status_overlay.setObjectName("player_overlay")
        self.status_overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_overlay.setWordWrap(True)
        self.status_overlay.hide()

        success, error = VLCBackend.initialize()
        self.vlc_available = success
        self.vlc = None
        self.instance = None
        self.player = None
        self.current_state = "idle"
        self.is_fullscreen = False
        self.current_url = None
        self.fullscreen_window: FullscreenPlayerWindow | None = None
        self.normal_parent = None
        self.normal_layout = None
        self.normal_index = None
        self.normal_stretch = None
        self._embedding_warning = ""
        self._embedding_available = True
        self._last_bind_result: tuple[bool, str | None] | None = None

        # The wanted audio state; VLC forgets or ignores it while nothing is playing.
        self._volume = 100
        self._muted = False
        self._user_agent = ""
        self._referrer = ""
        self._media = None  # of the running attempt, for its statistics
        self._video_wanted = False  # VLC has a picture to show
        self._video_covered = False  # something has to be drawn where the picture is
        self._notice = ""  # replaces picture and message while another source is loading
        self._message = _IDLE_TEXT  # the player's own message, to go back to
        self._generation = 0
        self._start_pending = False
        self._paused = False
        self._reset_watchdog_counters()

        self.reconnect_timer = QTimer(self)
        self.reconnect_timer.setSingleShot(True)
        self.reconnect_timer.timeout.connect(self._reconnect)
        self.reconnect_attempts = 0
        self.max_reconnect_attempts = 5

        self.watchdog_timer = QTimer(self)
        self.watchdog_timer.setInterval(_WATCHDOG_MS)
        self.watchdog_timer.timeout.connect(self._on_watchdog_tick)

        self.debounce_timer = QTimer(self)
        self.debounce_timer.setSingleShot(True)
        self.debounce_timer.setInterval(_DEBOUNCE_MS)
        self.debounce_timer.timeout.connect(self._on_debounce_elapsed)

        self.overlay_timer = QTimer(self)
        self.overlay_timer.setSingleShot(True)
        self.overlay_timer.timeout.connect(self.status_overlay.hide)

        self.cursor_timer = QTimer(self)
        self.cursor_timer.setSingleShot(True)
        self.cursor_timer.setInterval(_CURSOR_HIDE_MS)
        self.cursor_timer.timeout.connect(self._hide_cursor)

        for widget in (self, self.message_surface, self.placeholder, self.video_surface):
            widget.setMouseTracking(True)
            widget.installEventFilter(self)

        if not success:
            self.placeholder.setText(error or "VLC backend unavailable")
            self._set_state("error", error or "VLC backend unavailable")
            return

        self.vlc = VLCBackend.get_vlc()
        self.instance = VLCBackend.get_instance()
        self.player = VLCBackend.create_player()

        self.event_handler = MediaEventHandler(self.player)
        # Queued: VLC may fire events inside our own libvlc calls, and handlers call libvlc.
        self.event_handler.vlc_event.connect(self._on_vlc_event, Qt.ConnectionType.QueuedConnection)

        self._setup_player()

        self._set_state("idle", "Awaiting stream selection")

    def _setup_player(self) -> None:
        if not self.vlc_available or not self.player:
            return

        try:
            self.video_surface.winId()
            result = VLCBackend.bind_video_output(
                self.player,
                int(self.video_surface.winId()),
                QGuiApplication.platformName(),
            )
            self._embedding_available, message = result
            self._embedding_warning = message or ""
            # _setup_player re-runs on show and fullscreen changes; log only when the outcome changes.
            if result != self._last_bind_result:
                self._last_bind_result = result
                if not self._embedding_available:
                    logger.warning("Video embedding unavailable: %s", message)
                elif message:
                    logger.info("%s", message)
            self.player.video_set_key_input(False)
            self.player.video_set_mouse_input(False)
        except Exception as exc:
            logger.warning("Failed to bind VLC window handle: %s", exc)
            self._embedding_available = False
            self._embedding_warning = "Could not attach the video surface to VLC"

    def _show_video_page(self) -> None:
        self._video_wanted = True
        self._update_page()

    def _show_message_page(self) -> None:
        self._video_wanted = False
        self._update_page()

    def set_video_covered(self, covered: bool) -> None:
        """Hide the picture while something must be drawn over it; playback goes on.

        The video surface is a native window, so it lies on top of any ordinary widget.
        """
        self._video_covered = covered
        self._update_page()

    def show_notice(self, text: str) -> None:
        """Show ``text`` instead of the picture until ``end_notice``; ``stop`` then keeps fullscreen."""
        self._notice = text
        self.status_overlay.hide()
        self.placeholder.setText(text)
        self.placeholder.show()
        self._update_page()

    def end_notice(self, *, keep_fullscreen: bool = False) -> None:
        """Back to the player's own messages; fullscreen is left unless something follows."""
        if not self._notice:
            return
        self._notice = ""
        self.placeholder.setText(self._message)
        self.placeholder.setVisible(self.current_state != "playing")
        if not keep_fullscreen:
            self._exit_fullscreen()
        self._update_page()

    def _update_page(self) -> None:
        # Nothing of the main window lies over the fullscreen window.
        hidden = self._video_covered and not self.is_fullscreen
        visible = self._video_wanted and not hidden and not self._notice
        self.page_stack.setCurrentWidget(self.video_surface if visible else self.message_surface)

    def _show_message(self, text: str) -> None:
        self.overlay_timer.stop()
        self.status_overlay.hide()
        self._message = text
        if not self._notice:
            self.placeholder.setText(text)
            self.placeholder.show()

    def _on_vlc_event(self, generation: int, kind: str, value: float) -> None:
        if generation != self._generation or self.player is None:
            return
        if kind == "playing":
            self._on_media_playing()
        elif kind == "stopped":
            self._on_media_stopped()
        elif kind == "ended":
            self._on_media_ended()
        elif kind == "error":
            self._handle_playback_error("Media playback failed")
        elif kind == "buffering":
            self._on_media_buffering(value)
        elif kind == "vout":
            self._on_video_output_changed(int(value))
        elif kind == "audio" and self._stable_ticks < _AUDIO_SETTLE_TICKS:
            self._apply_audio()

    def _on_video_output_changed(self, count: int) -> None:
        # Only a real VLC video output makes the render surface visible; buffering ticks never switch.
        # VLC events arrive queued, so a late "vout exists" after stop/error must not reveal the surface.
        if count > 0 and self.current_state in ("idle", "error"):
            return
        if count > 0:
            self._show_video_page()
        else:
            self._show_message_page()

    def play(self, url: str, *, force: bool = False, user_agent: str = "", referrer: str = "") -> None:
        """Start `url`; a repeat of the channel already starting or playing does nothing unless forced."""
        if not self.vlc_available or not self.player:
            self._show_message_page()
            self._show_message("VLC backend unavailable")
            self._set_state("error", "VLC backend unavailable")
            return
        if not force and url == self.current_url and self.current_state in _ACTIVE_STATES:
            return

        self._cancel_attempt()
        self._show_message_page()
        self.reconnect_attempts = 0
        if not self._embedding_available:
            # Without a bound surface VLC would open its own window, and closing it kills the app.
            message = self._embedding_warning or "Embedded video output is unavailable"
            self.current_url = None
            self._show_message(message)
            self._set_state("error", message)
            return
        self._set_source(url, user_agent, referrer)

        # The first start is immediate; further starts inside the window wait for the zapping to end.
        if not force and self.debounce_timer.isActive():
            self._start_pending = True
            self.debounce_timer.start()
            self._show_connecting()
            return
        self.debounce_timer.start()
        self._start()

    def update_source(self, old_url: str, url: str, *, user_agent: str = "", referrer: str = "") -> None:
        """Give later attempts at ``old_url`` a new address and headers; the running stream is left alone."""
        if self.current_url == old_url:
            self._set_source(url, user_agent, referrer)

    def _set_source(self, url: str, user_agent: str, referrer: str) -> None:
        self.current_url = url
        self._user_agent = _clean_option_value(user_agent)
        self._referrer = _clean_option_value(referrer)

    def _on_debounce_elapsed(self) -> None:
        if self._start_pending and self.current_url and self.player:
            self._start_pending = False
            self.debounce_timer.start()
            self._start()

    def _show_connecting(self) -> None:
        self._show_message_page()
        self._show_message("Connecting to the channel...")
        self._set_state("connecting", "Preparing live stream")

    def _start(self) -> None:
        url = self.current_url
        self._generation += 1
        self._reset_watchdog_counters()
        self._paused = False
        self._show_connecting()
        try:
            media = self.instance.media_new(url)

            if url.startswith(("rtmp://", "rtsp://")):
                media.add_option("network-caching=1500")
            else:
                media.add_option("network-caching=1000")

            media.add_option("clock-jitter=0")
            media.add_option("clock-synchro=0")
            if self._user_agent:
                media.add_option(f"http-user-agent={self._user_agent}")
            if self._referrer:
                media.add_option(f"http-referrer={self._referrer}")

            self.player.set_media(media)
            self._media = media
            # Set after set_media, so events from the media it replaces keep the old number.
            self.event_handler.generation = self._generation
            self.player.play()
        except Exception as exc:
            # str(exc) may echo the stream URL, so only the type is logged.
            logger.error("VLC failed to start stream: %s", type(exc).__name__)
            self._handle_playback_error("VLC could not open the stream")
            return
        self.watchdog_timer.start()

    def _cancel_attempt(self) -> None:
        """Forget the running attempt: its events and every pending timer."""
        self._generation += 1
        self._start_pending = False
        self.reconnect_timer.stop()
        self.watchdog_timer.stop()

    def _stop_vlc(self) -> None:
        if self.player is None:
            return
        try:
            self.player.stop()
        except Exception as exc:
            logger.warning("VLC stop failed: %s", type(exc).__name__)

    def stop(self) -> None:
        self._show_message_page()
        self._cancel_attempt()
        if self.vlc_available and self.player:
            if self.is_fullscreen and not self._notice:
                self._exit_fullscreen()
            self.player.stop()
            self._show_message(_IDLE_TEXT)
            self.reconnect_attempts = 0
        self._set_state("idle", "Awaiting stream selection")

    def shutdown(self) -> None:
        """Release playback resources for application exit. Idempotent."""
        self._cancel_attempt()
        for timer in (self.debounce_timer, self.overlay_timer, self.cursor_timer):
            timer.stop()
        self.current_url = None
        self._show_message_page()
        # Stop playback before touching the video surface; _setup_player is a no-op once player is None.
        player, self.player = self.player, None
        if player is not None:
            self._call_vlc_for_shutdown(player, "stop")
        if self.is_fullscreen:
            self._exit_fullscreen()
        if self.fullscreen_window is not None:
            # closeEvent ignores close requests, so hide and schedule deletion instead.
            self.fullscreen_window.hide()
            self.fullscreen_window.deleteLater()
            self.fullscreen_window = None
        if player is not None:
            self._call_vlc_for_shutdown(player, "release")

    @staticmethod
    def _call_vlc_for_shutdown(player, name: str) -> None:
        try:
            getattr(player, name)()
        except Exception as exc:
            # str(exc) may echo the stream URL, so only the type is logged.
            logger.warning("VLC %s failed during shutdown: %s", name, type(exc).__name__)

    def pause(self) -> None:
        if self.vlc_available and self.player:
            self.player.pause()
            self._paused = not self._paused

    def retry_now(self) -> bool:
        if not self.current_url or not self.player:
            return False
        self._cancel_attempt()
        self.reconnect_attempts = 0
        self._start()
        return True

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, volume))
        if self.vlc_available and self.player:
            self.player.audio_set_volume(self._volume)

    def is_muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self.vlc_available and self.player:
            self.player.audio_set_mute(self._muted)

    def toggle_mute(self) -> bool:
        """Toggle mute and return the resulting state; without VLC nothing is muted."""
        if not self.vlc_available or not self.player:
            return False
        self.set_muted(not self._muted)
        return self._muted

    def toggle_fullscreen(self) -> bool:
        if self.is_fullscreen:
            self._exit_fullscreen()
            return True
        if not self.vlc_available or not self.player or not self.player.is_playing():
            return False
        self._enter_fullscreen()
        return True

    def _set_state(self, state: str, detail: str = "") -> None:
        # Buffering re-enters this on every cache tick, so only transitions are logged.
        if state != self.current_state:
            logger.info("Playback state %s -> %s (%s)", self.current_state, state, _mask_urls(detail))
        self.current_state = state
        self.playback_state_changed.emit(state, detail)

    def _show_status(self, message: str, duration: int = 2000) -> None:
        self.status_overlay.setText(message)
        self.status_overlay.adjustSize()
        self._position_overlay()
        self.status_overlay.show()
        self.overlay_timer.start(duration)

    def _on_media_playing(self) -> None:
        self._has_played = True
        if self.player:
            self.player.audio_set_volume(self._volume)
            self.player.audio_set_mute(self._muted)
        self._mark_live()

    def _apply_audio(self) -> None:
        """Correct an audio output that restored its own level after "playing" was reported.

        Only during the first seconds, so that later changes in the system mixer are left alone.
        """
        if not self.player or not self._has_played:
            return
        # -1 means there is no audio output yet; setting an unchanged value would only echo events.
        if self.player.audio_get_volume() not in (-1, self._volume):
            self.player.audio_set_volume(self._volume)
        if self.player.audio_get_mute() not in (-1, int(self._muted)):
            self.player.audio_set_mute(self._muted)

    def _mark_live(self) -> None:
        self.overlay_timer.stop()
        self.status_overlay.hide()
        if not self._notice:
            self.placeholder.hide()
        self._set_state("playing", "Stream is live")

    def _on_media_stopped(self) -> None:
        # A stop must not hide that a connection, retry or error is still current.
        if self.current_state not in ("playing", "buffering"):
            return
        self.watchdog_timer.stop()
        self._show_message_page()
        self._show_message(_IDLE_TEXT)
        self._set_state("idle", "Playback stopped")

    def _on_media_ended(self) -> None:
        length = max(self._length, self.player.get_length()) if self.player else self._length
        if length <= 0:
            # A live stream has no length, so reaching its end means the connection dropped.
            self._handle_playback_error("The stream ended")
            return
        self._cancel_attempt()
        self._show_message_page()
        self._show_message("Playback finished")
        self._set_state("idle", "Playback finished")

    def _on_media_buffering(self, cache_percentage: float) -> None:
        if cache_percentage < 100:
            detail = f"Buffering {int(cache_percentage)}%"
            self._show_status(detail)
            self._set_state("buffering", detail)
            return
        self.overlay_timer.stop()
        self.status_overlay.hide()
        if self.current_state == "buffering" and self._has_played:
            self._mark_live()

    def _reset_watchdog_counters(self) -> None:
        self._has_played = False
        self._last_time: int | None = None
        self._time_advanced = False
        self._units_seen = 0
        self._length = 0
        self._waiting_ticks = 0
        self._stalled_ticks = 0
        self._stable_ticks = 0

    def _on_watchdog_tick(self) -> None:
        if self.player is None or self._paused:
            return
        if not self._has_played:
            self._waiting_ticks += 1
            if self._waiting_ticks >= _CONNECT_TIMEOUT_TICKS:
                self._handle_playback_error("The stream did not start")
            return
        position = self.player.get_time()
        alive = position != self._last_time
        if self._last_time is not None and position > max(self._last_time, 0):
            self._time_advanced = True
        self._last_time = position
        # Some streams carry no usable clock; then only VLC's counters show that data still arrives.
        if not self._time_advanced:
            units = self._decoded_units()
            alive = alive or units > self._units_seen
            self._units_seen = units
        if not alive:
            self._stable_ticks = 0
            self._stalled_ticks += 1
            if self._stalled_ticks >= _STALL_TIMEOUT_TICKS:
                self._handle_playback_error("The stream stopped sending data")
            return
        self._length = self.player.get_length()
        self._stalled_ticks = 0
        self._stable_ticks += 1
        if self._stable_ticks <= _AUDIO_SETTLE_TICKS:
            self._apply_audio()
        if self._stable_ticks >= _STABLE_TICKS:
            self.reconnect_attempts = 0
        if self.current_state == "buffering":
            self._mark_live()

    def _decoded_units(self) -> int:
        """Audio and video blocks decoded and pictures shown so far; 0 when VLC cannot tell."""
        stats = self.vlc.MediaStats()
        if self._media is None or not self._media.get_stats(stats):
            return 0
        return stats.decoded_video + stats.decoded_audio + stats.displayed_pictures

    def _handle_playback_error(self, error_msg: str) -> None:
        message = _mask_urls(error_msg)
        self._cancel_attempt()
        # A hung or stalled input would otherwise keep running behind the message.
        self._stop_vlc()
        self._show_message_page()

        if self.current_url and self.reconnect_attempts < self.max_reconnect_attempts:
            self.reconnect_attempts += 1
            delay = min(2**self.reconnect_attempts, 30)
            logger.warning(
                "Playback error (%s); reconnect attempt %s/%s in %ss",
                message,
                self.reconnect_attempts,
                self.max_reconnect_attempts,
                delay,
            )
            self._show_message(
                f"{message}\nReconnecting in {delay}s "
                f"(attempt {self.reconnect_attempts} of {self.max_reconnect_attempts})."
            )
            self._set_state("reconnecting", f"Retrying in {delay}s")
            self.reconnect_timer.start(int(delay * 1000))
            return

        logger.error("Playback error (%s); giving up after %s reconnect attempts", message, self.reconnect_attempts)
        self._show_message(f"{message}\n{_RETRY_HINT}")
        self._set_state("error", f"{message}. {_RETRY_HINT}")

    def _reconnect(self) -> None:
        if self.current_url and self.player:
            self._start()

    def _on_wheel(self, delta: int) -> None:
        # Touchpads send fractions of a notch; keep the remainder for the next event.
        self._wheel_delta += delta
        notches = int(self._wheel_delta / _WHEEL_STEP)
        self._wheel_delta -= notches * _WHEEL_STEP
        if notches:
            self.volume_step_requested.emit(notches)

    def mouseDoubleClickEvent(self, event) -> None:
        if self.toggle_fullscreen():
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def eventFilter(self, watched, event) -> bool:
        if self.is_fullscreen and event.type() == QEvent.Type.MouseMove:
            self.unsetCursor()
            self.cursor_timer.start()
        if event.type() == QEvent.Type.Wheel and event.angleDelta().y():
            self._on_wheel(event.angleDelta().y())
            event.accept()
            return True
        return super().eventFilter(watched, event)

    def _hide_cursor(self) -> None:
        if self.is_fullscreen:
            self.setCursor(Qt.CursorShape.BlankCursor)

    def _forward_key(self, event: QKeyEvent) -> None:
        """Hand a fullscreen key press to the window the player came from, which owns the actions."""
        target = self.normal_parent.window() if isinstance(self.normal_parent, QWidget) else None
        if target is None:
            return
        copy = QKeyEvent(QEvent.Type.KeyPress, event.key(), event.modifiers(), event.text(), event.isAutoRepeat())
        QApplication.sendEvent(target, copy)

    def _enter_fullscreen(self) -> None:
        # Read before reparenting: fullscreen belongs on the screen the window is on.
        top_level = self.window()
        screen = top_level.screen() if top_level else None
        self.normal_parent = self.parent()
        # A widget's parent is always a QWidget, so parentWidget() is the same object as parent().
        parent_widget = self.parentWidget()
        self.normal_layout = parent_widget.layout() if parent_widget else None
        # QLayout defines __len__, so an empty layout is falsy; compare with None explicitly.
        if self.normal_layout is not None:
            self.normal_index = self.normal_layout.indexOf(self)
            self.normal_stretch = self.normal_layout.stretch(self.normal_index)
            self.normal_layout.removeWidget(self)

        if self.fullscreen_window is None:
            self.fullscreen_window = FullscreenPlayerWindow()
            self.fullscreen_window.exit_requested.connect(self._exit_fullscreen)
            self.fullscreen_window.key_forwarded.connect(self._forward_key)
        # A window of its own does not inherit the theme; without it messages are dark on light grey.
        if top_level is not None:
            self.fullscreen_window.setStyleSheet(top_level.styleSheet())

        self.setParent(self.fullscreen_window)
        self.fullscreen_window.set_player_widget(self)
        if screen is not None:
            self.fullscreen_window.setScreen(screen)
            self.fullscreen_window.setGeometry(screen.geometry())
        self.fullscreen_window.showFullScreen()
        self.fullscreen_window.activateWindow()
        self.fullscreen_window.setFocus()
        self.show()
        self._setup_player()
        self.is_fullscreen = True
        self._update_page()
        self.cursor_timer.start()

    def _exit_fullscreen(self) -> None:
        if not self.is_fullscreen:
            return
        self.cursor_timer.stop()
        self.unsetCursor()
        if self.fullscreen_window is not None:
            fullscreen_layout = self.fullscreen_window.layout()
            assert fullscreen_layout is not None  # set_player_widget installed the layout
            fullscreen_layout.removeWidget(self)
            self.fullscreen_window.hide()
        self.setParent(self.normal_parent)
        # The layout is empty here (we removed ourselves), so a truthiness check would skip re-inserting.
        if self.normal_layout is not None and self.normal_index is not None:
            self.normal_layout.insertWidget(self.normal_index, self, stretch=self.normal_stretch)

        self.show()
        self._setup_player()
        self.is_fullscreen = False
        self.end_notice()  # the window's own loading card takes over
        self._update_page()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self.is_fullscreen:
            self._exit_fullscreen()
            event.accept()
            return
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._setup_player()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_overlay()

    def _position_overlay(self) -> None:
        overlay_width = min(max(220, self.message_surface.width() - 80), 420)
        self.status_overlay.resize(overlay_width, self.status_overlay.sizeHint().height() + 12)
        # Anchor near the bottom edge so it never sits on top of the centred placeholder text.
        self.status_overlay.move(
            (self.message_surface.width() - self.status_overlay.width()) // 2,
            max(0, self.message_surface.height() - self.status_overlay.height() - 20),
        )
