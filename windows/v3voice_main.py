"""Run the paired Windows voice helper or its device-only self-test."""

import argparse
from collections import deque
from contextlib import contextmanager, suppress
from dataclasses import replace
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
from tempfile import NamedTemporaryFile
import threading
import time
import warnings

if __package__:
    from . import v3voice_audio as audio, v3voice_client as client, v3voice_key as key
    from .v3codex_screen import app_running, launch_app
else:
    import v3voice_audio as audio
    import v3voice_client as client
    import v3voice_key as key
    from v3codex_screen import app_running, launch_app


BIND_ADDRESS = "127.0.0.1"
_POSITION_FILE = "popup-position.json"
_POSITION_VERSION = 1
_MAX_ANCHOR_DISTANCE = 32768
_HOOK_STOPPED = "Talk key stopped after a hook error."
_DEVICE_CHANGED = "Audio device changed."
# Windows can switch the default device several times while a Bluetooth device
# connects, and a new endpoint may refuse to open for a moment. Unplugging a USB
# microphone usually fails its stream with a plain error before any default change
# is seen. Reopen after a pause on any device error, up to a burst; after that,
# keep trying the current default devices every few seconds until one opens, so
# replugging (or Windows picking another microphone) recovers without a restart.
_DEVICE_SETTLE_S = 1.0
_DEVICE_REOPENS = 5
_DEVICE_REOPEN_WINDOW_S = 60.0
_DEVICE_WATCH_S = 3.0
# A retried stream counts as recovered once it has stayed open this long.
_DEVICE_RECOVERED_S = 0.5
# Jobs in these states, or a held approval, keep the pop-up on screen while voice is connected.
_LIVE_JOBS = ("waiting", "starting", "running", "needs-you")
# How long v4's helper waits for the one before it: that one hears of its end when it next connects, or gives up.
# Nobody owns the mutex, it only exists while a helper runs, so all there is to do is look again.
_LEAVING_S = client.GIVE_UP_S + 5
_LOOK_AGAIN_S = 0.1


@contextmanager
def single_instance(port):
    import ctypes as c
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (w.LPVOID, w.BOOL, w.LPCWSTR)
    kernel.CreateMutexW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    # Share the port mutex with the previous helper as they use the same port.
    c.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, f"Local\\JarvisVoiceAnywhere-{port}")
    exists = c.get_last_error() == 183
    if not handle:
        raise OSError("Could not acquire the voice helper mutex.")
    try:
        yield not exists
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def log_file(folder):
    handler = RotatingFileHandler(folder / "jarvis-voice.log", maxBytes=128 * 1024,
                                  backupCount=2, encoding="utf-8")
    logger = logging.Logger("Windows voice helper")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        yield logger
    finally:
        handler.close()


def _load_anchor(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if (type(data) is not dict or type(data.get("version")) is not int
            or data["version"] != _POSITION_VERSION):
        return None
    fraction, distance = data.get("fraction"), data.get("distance")
    if (type(fraction) in (int, float) and 0 <= fraction <= 1
            and type(distance) in (int, float) and 0 <= distance <= _MAX_ANCHOR_DISTANCE):
        return fraction, distance
    return None


def _save_anchor(path, anchor, logger):
    temporary = None
    try:
        if anchor is None:
            path.unlink(missing_ok=True)
            return
        fraction, distance = anchor
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"version": _POSITION_VERSION, "fraction": fraction, "distance": distance},
                      stream, allow_nan=False)
        temporary.replace(path)
    except (OSError, ValueError):
        logger.warning("Could not save the voice pop-up position.")
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


class Helper:
    _v4 = False

    def __init__(self, host, port, key_path, *, logger, devices=None,
                 make_canceller=audio.Canceller.available, make_client=client.Client,
                 make_key=key.TalkKey, make_popup=None,
                 codex_running=app_running, launch_codex=launch_app, v4=False, talk_key="right-ctrl"):
        if __package__:
            from . import v3voice_render as render
        else:
            import v3voice_render as render
        if make_popup is None:
            if __package__:
                from .v3voice_popup import Popup
            else:
                from v3voice_popup import Popup
            make_popup = Popup

        talk, name = key.KEYS[talk_key]
        render.name_talk_key(name)
        self._logger, self._render = logger, render
        self._codex_running, self._launch_codex, self._v4 = codex_running, launch_codex, v4
        self._lock = threading.RLock()
        self._click_lock = threading.Lock()
        self._notices, self._clicks = SimpleQueue(), deque()
        self._mute_clicks = SimpleQueue()
        self._display = render.PopupState()
        self._target = None
        self._sentences = {}
        self._interrupted = set()
        self._connected = self._key_down = self._playback_down = False
        self._mic_muted = self._speaker_muted = False
        self._jobs = self._asks = ()  # The panel's rows, as the daemon last sent them.
        self._hint = ""  # And its words for the resting pop-up, if v3's are wrong for it.
        # Speech indices increase for the life of one link. Drop late tails after unmuting.
        self._latest_sentence = self._skip_audio_through = -1
        self._pump = self._pump_stop = None
        self._rejected = False
        devices = audio.SoundcardDevices() if devices is None else devices
        self._capture = audio.Capture(devices, make_canceller(), on_error=self._device_error)
        self._playback = audio.Playback(devices, played=self._played,
                                        on_error=lambda reason: self._device_error(reason, playback=True))
        self._client = make_client(
            host, port, key_path, canceller=self._capture.canceller,
            on_connect=self._connect, on_disconnect=self._disconnect, on_event=self._event,
            on_audio=self._audio, on_state=self._state, v4=v4)
        position_options = {}
        if key_path is not None:
            position_file = Path(key_path).with_name(_POSITION_FILE)
            position_options = {
                "anchor": _load_anchor(position_file),
                "on_anchor_change": lambda anchor: _save_anchor(position_file, anchor, logger),
            }
        if v4:      # only v4 has a connection that costs money while the PC is locked or sleeps
            position_options["on_away"] = lambda: self._action("away", "pc")
        self._popup = make_popup(on_click=self._click, on_mute=lambda action: self._mute_clicks.put(action),
                                 on_drop=self._log_click_drop, **position_options)
        self._popup.on_action = self._action
        self._key = make_key(self._on_key, on_error=self._device_error,
                             on_double=lambda: self._action("open", "hud"), on_forget=self._forget_key,
                             talk=talk)

    def run(self):
        self._logger.info("Voice helper started.")
        try:
            # Only v3 hands screen tasks to the Codex app. For v4 it would open over what the owner is asking about.
            if sys.platform == "win32" and not self._v4:
                try:
                    threading.Thread(target=self._start_codex, name="voice-codex-app", daemon=True).start()
                except RuntimeError:
                    self._logger.warning("Could not start the Codex desktop app check.")
            self._key.start()
            self._client.run()
        finally:
            self._client.close()
            self._disconnect()
            self._key.close()
            self._popup.close()
            self._logger.info("Voice helper stopped.")
        return 1 if self._rejected else 0

    def _start_codex(self):
        try:
            if not self._codex_running():
                self._launch_codex()
        except Exception:
            self._logger.warning("Could not check or start the Codex desktop app.")

    def _publish(self, state, *, approval=None, expires=None, click_expires=None):
        state = replace(state, mic_muted=self._mic_muted, speaker_muted=self._speaker_muted)
        # Keep already queued clicks when the playback receipt refreshes the same card.
        if approval is not self._target:
            self._set_card(None)
        shown = replace(state, jobs=self._jobs, asks=self._asks)
        if shown.kind == "hidden" and self._connected and (
                self._asks or any(job[2] in _LIVE_JOBS for job in self._jobs)):
            shown = replace(shown, kind="resting", line=self._render.RESTING_TEXT)
        if self._hint and shown.kind == "resting" and shown.line == self._render.RESTING_TEXT:
            shown = replace(shown, line=self._hint)
        if click_expires is None:
            self._popup.set(shown, expires_in=expires)
        else:
            self._popup.set(shown, expires_in=expires, click_expires_in=click_expires,
                            refresh=approval is not None and approval is self._target)
        self._display = state
        self._set_card(approval)

    def _set_card(self, card):
        with self._click_lock:
            if self._target is not card:
                self._target = card
                self._clicks.clear()
                self._client.set_card(card)

    def _connect(self):
        self._pump_stop = threading.Event()
        self._pump = threading.Thread(target=self._capture_loop, args=(self._pump_stop,), daemon=True)
        with self._lock:
            self._notices = SimpleQueue()
            self._mute_clicks = SimpleQueue()
            self._connected = True
            self._playback_down = False
        self._logger.info("Voice link connected.")
        self._playback.start()
        self._capture.start()
        self._pump.start()

    def _disconnect(self, dropped=0):
        with self._lock:
            if not self._connected:
                return
            self._connected = self._key_down = False
            self._capture.set_forwarding(not self._mic_muted)
            self._latest_sentence = self._skip_audio_through = -1
            self._sentences.clear()
            self._interrupted.clear()
            self._jobs, self._asks, self._hint = (), (), ""
            self._publish(self._render.PopupState())
        self._pump_stop.set()
        self._capture.stop()
        if self._pump.ident is not None:
            self._pump.join()
        self._playback.close()
        drops, repeats = self._capture.corrections
        self._logger.info("Voice link disconnected. Dropped frames: %d. Reference drops: %d. Repeats: %d.",
                          dropped + self._capture.dropped_frames, drops, repeats)

    def _capture_loop(self, stop):
        capture_active = True
        reopens = deque()
        # While a device problem shows, the helper retries quietly every few seconds
        # and clears its own problem once every stream has stayed open again.
        watching = recovering = watch_capture = False
        watch_at = stable_since = shown = None
        while not stop.is_set():
            reasons = []
            while True:
                try:
                    reasons.append(self._notices.get_nowait())
                except Empty:
                    break
            device = [reason for reason in reasons if reason != _HOOK_STOPPED]
            for reason in reasons:
                if reason == _HOOK_STOPPED:
                    self._show_problem(reason)
            now = time.monotonic()
            if device:
                while reopens and now - reopens[0] > _DEVICE_REOPEN_WINDOW_S:
                    reopens.popleft()
                if not watching and len(reopens) < _DEVICE_REOPENS:
                    self._reopen_devices(stop)
                    reopens.append(time.monotonic())
                    capture_active = True
                else:
                    if not watching:
                        shown = _DEVICE_CHANGED if _DEVICE_CHANGED in device else device[0]
                        self._show_problem(shown)
                        self._logger.info("Voice audio will keep retrying the default devices.")
                        watching = True
                    # A playback-only failure leaves working capture running.
                    if not capture_active or self._capture.reason is not None:
                        self._capture.stop()
                        capture_active = False
                        watch_capture = True
                    recovering = False
                    watch_at = time.monotonic() + _DEVICE_WATCH_S
            elif watch_at is not None and now >= watch_at:
                watch_at = None
                if self._reopen_devices(stop, clear_problem=False, capture=watch_capture):
                    capture_active = recovering = True
                    watch_capture = False
                    stable_since = None
            if recovering:
                with self._lock:
                    healthy = (all(self._capture.opened) and self._capture.reason is None
                               and self._playback.opened and not self._playback_down)
                now = time.monotonic()
                if not healthy:
                    stable_since = None
                elif stable_since is None:
                    stable_since = now
                elif now - stable_since >= _DEVICE_RECOVERED_S:
                    recovering = watching = False
                    with self._lock:
                        # Leave a newer problem, such as a stopped talk key, in place.
                        if (self._connected and self._display.kind == "problem"
                                and self._display.line == shown):
                            self._publish(self._render.PopupState())
                    self._logger.info("Voice audio recovered on the current default devices.")
            self._send_clicks()
            while True:
                try:
                    action = self._mute_clicks.get_nowait()
                except Empty:
                    break
                self._toggle_mute(action)
            if not capture_active:
                stop.wait(0.05)
                continue
            generation = self._capture.generation
            frame = self._capture.get(0.05)
            if frame is None:
                continue
            with self._lock:
                if not self._connected or not self._capture.forward(
                        generation, frame, self._client.send_audio,
                        lambda level: self._client.send(client.wire.LEVEL, level)):
                    continue
                level = frame[2]
                if level is not None and self._display.kind == "listening":
                    self._publish(replace(self._display, level=level / 255))

    def _show_problem(self, reason):
        with self._lock:
            if self._connected:
                event = {"kind": "error", "reason": reason}
                self._publish(self._render.state_from_event(self._display, event, device_error=True))

    def _reopen_devices(self, stop, *, clear_problem=True, capture=True):
        """Open the streams again on the current default devices and report whether it started.

        A first reopen closes both streams. A quiet retry while a problem shows
        reopens only what failed, so speech is not cut every few seconds while
        only the microphone is missing, and a missing speaker leaves capture alone.
        """
        with self._lock:
            playback = clear_problem or self._playback_down
            if playback:
                # A receipt from a closing writer or a late tail cannot revive
                # these sentences. The daemon handles their missing receipts.
                self._interrupt_sentences()
        # Closing joins the audio threads, whose callbacks take self._lock.
        if capture:
            self._capture.stop()
        if playback:
            self._playback.close()
        if stop.wait(_DEVICE_SETTLE_S):
            return False
        # Notices from the closed streams describe the old devices.
        stale = []
        while True:
            try:
                stale.append(self._notices.get_nowait())
            except Empty:
                break
        with self._lock:
            # Playback may have failed during the pause.
            late_playback = not playback and self._playback_down
        if late_playback:
            self._playback.close()
        with self._lock:
            if not self._connected:
                return False
            for reason in stale:
                if reason == _HOOK_STOPPED:
                    self._notices.put(reason)
            if clear_problem and self._display.kind == "problem":
                self._publish(self._render.PopupState())
            if playback or late_playback:
                self._playback_down = False
                self._playback.start()
            if capture:
                self._capture.start()
        if clear_problem:
            self._logger.info("Voice audio reopened on the current default devices.")
        return True

    def _interrupt_sentences(self):
        self._interrupted.update(self._sentences)
        self._sentences.clear()

    def _device_error(self, reason, *, playback=False):
        # All producers supply fixed local messages. The log uses a fixed
        # sentence independently of the message displayed in the pop-up.
        self._logger.info("A voice device or hook stopped.")
        with self._lock:
            if self._connected:
                if playback:
                    self._interrupt_sentences()
                    self._playback_down = True
                self._notices.put(reason)

    def _state(self, state):
        if state == client.WRONG_PEER:
            self._rejected = True
            self._logger.warning("That wasn't Jarvis")
            print(client.WRONG_PEER)
        else:
            self._logger.info("Voice link rejected a frame.")

    def _event(self, event):
        kind = event["kind"]
        expires = click_expires = None
        if kind == "asking":
            received_at = time.monotonic()
            expires = None if event.get("voice_waiting") is True else event.get("expires_in")
            click_expires = event.get("click_expires_in")
        with self._lock:
            if kind == "state" and event.get("state") not in self._render.APPROVALS:
                self._set_card(None)
            if kind == "quit":
                self._set_card(None)
                self._client.close()
            elif kind == "earcon":
                if not self._speaker_muted:
                    self._playback.earcon(event["name"])
            elif kind == "mute_supported":
                if self._mic_muted or self._speaker_muted:
                    self._send_mute()
            elif kind == "panel":
                self._jobs = tuple((row["id"], row["title"], row["state"]) for row in event["jobs"])
                self._asks = tuple((row["id"], row["summary"]) for row in event["approvals"])
                self._hint = event["hint"]
                # A v3 approval card shows no rows, and republishing it would restart its countdown.
                if self._display.kind not in self._render.APPROVALS:
                    self._publish(self._display)
            elif kind == "notice":
                notice = self._render.state_from_event(self._display, event)
                if notice is not self._display:
                    self._popup.notice(notice)
            elif kind == "flush":
                self._sentences.clear()
                self._interrupted.clear()
                number = event["n"]
                self._playback.flush(on_silent=lambda: self._client.send(client.wire.FLUSHED, number))
            else:
                if kind == "say":
                    index = event["n"]
                    self._latest_sentence = index
                    if self._speaker_muted or event.get("silent"):
                        self._skip_audio_through = index
                    else:
                        self._sentences[index] = event["id"]
                state = self._render.state_from_event(self._display, event)
                if state is not self._display:
                    approval = None
                    if kind == "asking" and state.buttons:
                        if (click_expires is not None and event.get("voice_waiting") is False
                                and self._target is not None and self._target.accepts(state.id, state.digest)):
                            approval = self._target
                        else:
                            lifetime = event.get("expires_in") if click_expires is None else click_expires
                            approval = client.Card(state.id, state.digest, received_at + lifetime)
                        if state.sub == self._render.SOUND_OFF_HINT:
                            expires, click_expires = None, max(0, approval.expires_at - received_at)
                    self._publish(state, approval=approval, expires=expires, click_expires=click_expires)
                elif kind == "asking":
                    self._set_card(None)

    def _audio(self, index, flags, rate, data):
        with self._lock:
            if self._speaker_muted or index <= self._skip_audio_through or index in self._interrupted:
                return
            accepted = self._playback.put(index, flags, rate, data)
            if not accepted and flags & client.wire.LAST:
                self._sentences.pop(index, None)

    def _on_key(self, down):
        if not down and self._mic_muted:
            # Close the muted hold before waiting for the helper lock, which the capture
            # pump can hold while it forwards a frame. None of these calls takes that lock.
            # Revoking the outbox epoch drops queued frames and one the writer has already
            # taken; closing the gate waits out a forward in progress and refuses new ones;
            # the second revoke drops anything that forward enqueued.
            self._client.discard_capture()
            self._capture.set_forwarding(False)
            self._client.discard_capture()
        with self._lock:
            if self._connected and self._key_down != down:
                self._key_down = down
                if self._mic_muted:
                    self._capture.set_forwarding(down)
                self._client.send(client.wire.KEY, down)
                if down and (self._sentences or self._playback.playing):
                    self._interrupt_sentences()
                    self._playback.flush()

    def _forget_key(self):
        """He went on to a shortcut, so what the microphone took in meanwhile isn't meant for Jarvis."""
        self._client.discard_capture()
        self._action("forget", "key")
        self._on_key(False)

    def _played(self, index):
        with self._lock:
            if index in self._sentences:
                self._client.send(client.wire.PLAYED, {"id": self._sentences.pop(index)})

    def _send_mute(self):
        self._client.send(client.wire.MUTE, (self._mic_muted, self._speaker_muted))

    def _toggle_mute(self, action):
        with self._lock:
            if not self._connected:
                return
            if action == "mic":
                self._mic_muted = not self._mic_muted
                if self._mic_muted:
                    self._client.discard_capture()
                self._capture.set_forwarding(not self._mic_muted or self._key_down, reset=True)
            elif action == "speaker":
                if not self._speaker_muted:
                    self._playback.flush()
                    self._skip_audio_through = self._latest_sentence
                    self._sentences.clear()
                self._speaker_muted = not self._speaker_muted
            else:
                return
            self._send_mute()
            # A click may have arrived just before an approval replaced the panel.
            if self._display.kind not in self._render.APPROVALS:
                self._publish(self._display)
            elif action == "speaker" and self._speaker_muted and self._target is not None:
                click_expires = max(0, self._target.expires_at - time.monotonic())
                self._publish(replace(self._display, kind="needs_click",
                                      label=self._render.LABELS["needs_click"],
                                      sub=self._render.SOUND_OFF_HINT, expires=0,
                                      click_live=click_expires > 0),
                              approval=self._target, click_expires=click_expires)

    def _click(self, decision, ident=None, digest=None):
        # The checked-in popup sends these same three fields as a dictionary.
        if isinstance(decision, dict):
            ident, digest, decision = decision.get("id"), decision.get("digest"), decision.get("decision")
        with self._click_lock:
            if (self._connected and decision in ("approve", "deny")
                    and self._target is not None and self._target.accepts(ident, digest)):
                self._clicks.append({"id": ident, "digest": digest, "decision": decision})

    def _action(self, do, ident):
        # The client refuses this unless the panel was negotiated on the current link.
        self._client.send(client.wire.ACTION, {"do": do, "id": ident})

    def _log_click_drop(self, reason):
        self._logger.info("Voice pop-up click dropped (%s).", reason)

    def _send_clicks(self):
        with self._click_lock:
            while self._clicks:
                click = self._clicks.popleft()
                if (self._connected and self._target is not None
                        and self._target.accepts(click["id"], click["digest"])):
                    self._client.send(client.wire.CLICK, click)


def selftest(devices=None, make_canceller=audio.Canceller.available):
    import numpy as np

    devices = audio.SoundcardDevices() if devices is None else devices
    canceller = make_canceller()
    pairs = []
    capture = audio.Capture(devices, canceller, on_pair=lambda *frames: pairs.append(frames))
    playback = audio.Playback(devices, played=lambda _: None, flushed=lambda: None)
    try:
        playback.start()
        capture.start()
        time.sleep(0.5)
        playback.put(0, client.wire.FIRST | client.wire.LAST, audio.DEVICE_RATE,
                     audio.pcm16(audio.tone(1, 523, 719, 0.08)).tobytes())
        time.sleep(2.5)
    finally:
        capture.stop()
        playback.close()
    opened = int(all(capture.opened) and playback.opened and capture.reason is None)
    delay_ms = before = after = 0.0
    if pairs:
        near, far, clean = zip(*pairs)
        reference = np.concatenate(far)
        mic = np.concatenate(near)
        delay_ms = audio.Canceller.estimate(mic, reference) or 0
        # Use the time where the reference tone is present, shifted by the
        # measured delay, and measure only the two generated frequencies.
        audible = np.flatnonzero(np.abs(reference) > 128)
        if len(audible):
            start, end = np.minimum(audible[[0, -1]] + round(delay_ms * 16), len(mic))

            def tone_db(samples):
                signal = samples[start:end] / 32768
                if not len(signal):
                    return -120.0
                t = np.arange(len(signal)) / audio.VOICE_RATE
                rms = sum(abs(np.mean(signal * np.exp(2j * np.pi * hz * t)))**2
                          for hz in (523, 719))**0.5 * 2**0.5
                return 20 * np.log10(max(1e-6, rms))

            before = tone_db(mic)
            after = tone_db(np.concatenate(clean)) if canceller is not None else before
    drops, repeats = capture.corrections
    print(f"{opened} {capture.received[0]} {capture.received[1]} "
          f"{delay_ms:.2f} {before:.2f} {after:.2f} {drops} {repeats}")
    return 0 if opened else 1


def main(argv=None, *, mutex=single_instance, make_helper=Helper):
    parser = argparse.ArgumentParser(prog="v3voice_main.py")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("host", nargs="?")
    parser.add_argument("port", nargs="?", type=int)
    parser.add_argument("key_file", nargs="?", type=Path)
    parser.add_argument("--v4", action="store_true")
    parser.add_argument("--talk-key", choices=tuple(key.KEYS), default="right-ctrl")
    args = parser.parse_args(argv)
    warnings.filterwarnings("ignore", module=r"(soundcard|livekit)(\.|$)")
    if args.selftest:
        try:
            return selftest()
        except Exception:
            print("0 0 0 0 0 0 0 0")
            return 1
    if args.host != BIND_ADDRESS or args.port is None or not 0 < args.port <= 65535 or args.key_file is None:
        parser.error("Provide the loopback address, a port and a pairing file.")
    try:
        until = time.monotonic() + (_LEAVING_S if args.v4 else 0)
        while True:
            with mutex(args.port) as acquired:
                if acquired:
                    with log_file(args.key_file.parent) as logger:
                        return make_helper(args.host, args.port, args.key_file, logger=logger, v4=args.v4,
                                           talk_key=args.talk_key).run()
            if time.monotonic() >= until:
                return 0
            time.sleep(_LOOK_AGAIN_S)
    except KeyboardInterrupt:
        return 0
    except Exception:
        # Never marshal exceptions from a library, path or frame to a console.
        print("The voice helper could not run.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
