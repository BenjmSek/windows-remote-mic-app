"""Shared shortcut ownership, deferred releases and input-method confirmations.

Device gestures stay in their device policy. Application callbacks supply status,
configuration and the existing recovery policy; this owner retains one set of
keys, release timers and host generations under the original locks.
"""
from __future__ import annotations
import threading
from dataclasses import dataclass
from typing import Callable, Optional, Tuple
from . import (config, hotkey, voice_controller, voice_program_manager,
               wetype_control_windows, win32_input, win32_keys,
               bridge_runtime_status, doubao_rpc, chatterfly_control_windows)

_VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS = 0.1
_VOICE_HOTKEY_RELEASE_RETRY_MAX_SECONDS = 2.0
_VOICE_HOTKEY_BACKEND_MARKED = "marked_keybd_event"
_VOICE_HOTKEY_BACKEND_CHATTERFLY = "chatterfly_hotkey"
_VOICE_HOTKEY_BACKEND_WETYPE = "wetype_hotkey"
_VOICE_HOTKEY_BACKEND_DOUBAO = "doubao_hotkey"
_INPUT_PROFILE_VOICE_HOTKEY_BACKENDS = frozenset(
    {_VOICE_HOTKEY_BACKEND_WETYPE, _VOICE_HOTKEY_BACKEND_DOUBAO}
)


def voice_input_profile_mode(settings: dict) -> str:
    """Resolve the TSF mode from a settings snapshot.

    Accepts both the current string key and the retired boolean so a config
    that has not been rewritten yet still resolves predictably.
    """
    if not isinstance(settings, dict):
        return config.VOICE_INPUT_PROFILE_MODE_PERSISTENT
    return config.normalize_voice_input_profile_mode(
        settings.get("voice_input_profile_mode"),
        settings.get(config.LEGACY_ACTIVATE_VOICE_INPUT_PROFILE_KEY),
    )

@dataclass(frozen=True)
class ShortcutServices:
    configured_backend: Callable
    prepare_doubao: Callable
    resume_tracking: Callable
    set_result: Callable
    current_state: Callable
    prepare_mute_guard: Callable
    # Optional audio ducking. Defaults keep every existing caller working:
    # nothing is muted unless the application wires these up.
    duck_playback: Callable = lambda: False  # noqa: E731 - dataclass default
    restore_playback: Callable = lambda: None  # noqa: E731 - dataclass default
    # Optional live settings snapshot. Defaults keep every existing caller
    # working: an empty mapping leaves every opt-out at its default.
    settings: Callable = lambda: {}  # noqa: E731 - dataclass default


class VoiceShortcutSession:
    def __init__(self, *, hotkey_text, logger, trace, services):
        self.services = services
        self.logger = logger
        self.trace = trace
        self.lock = threading.Lock()
        self.controller = voice_controller.VoiceController()
        self.hotkey = hotkey.HotkeySpec.parse(hotkey_text)
        self.pending_tokens: Optional[Tuple[str, ...]] = None
        self.active_backend: Optional[str] = None
        self.pending_backend: Optional[str] = None
        self.retry_timer: Optional[object] = None
        self.retry_token: Optional[object] = None
        self.retry_delay = (
            _VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS
        )
        self.retry_stopping = False
        self.timer_factory = threading.Timer
        self.ui_confirmation = "unknown"
        self.runtime_lock = threading.Lock()
        self.runtime_generation: Optional[int] = None
        self.runtime_audio_finished = False
        # A hold that only injects the provider's hotkey (e.g. the physical-key
        # tri-state path) owns no audio result. Such a session must resolve to
        # NOT_TESTED on cleanup instead of waiting forever for a
        # record_audio_result() that will never arrive.
        self.runtime_audio_expected = True
        self.runtime_pcm_frames = 0
        self.runtime_cleanup_result: Optional[bool] = None
        self.runtime_backend: Optional[str] = None
        self.runtime_mic_confirmed: Optional[bool] = None
        self.wetype_control = wetype_control_windows.WeTypeVoiceControl(
            logger=self.logger,
            press_keys=win32_input.send_wetype_voice_key_combo_down,
            release_keys=win32_input.send_wetype_voice_key_combo_up,
            on_completion=self.on_cleanup,
            on_confirmation=self.on_confirmation,
            on_started=lambda generation: self.track_generation(generation, _VOICE_HOTKEY_BACKEND_WETYPE),
            prepare_playback_mute_guard=self.services.prepare_mute_guard,
        )
        self.doubao_control = wetype_control_windows.DoubaoVoiceControl(
            logger=self.logger,
        )
        self.doubao_physicalizer = doubao_rpc.DoubaoPhysicalizer(
            log=self.logger.log,
        )
        self.chatterfly_control = chatterfly_control_windows.ChatterflyVoiceControl(
            logger=logger, on_state=self._chatterfly_state,
        )

    def _chatterfly_state(self, generation, state):
        if generation != self.chatterfly_control.current_generation:
            return
        self.ui_confirmation = "confirmed" if state == "ready" else "unknown"

    @staticmethod
    def provider_for_backend(backend: str) -> str:
        if backend == _VOICE_HOTKEY_BACKEND_DOUBAO:
            return voice_program_manager.VOICE_PROGRAM_DOUBAO_IME
        return voice_program_manager.VOICE_PROGRAM_WETYPE


    def control_for_backend(self, backend: str):
        if backend == _VOICE_HOTKEY_BACKEND_CHATTERFLY:
            return self.chatterfly_control
        if backend == _VOICE_HOTKEY_BACKEND_DOUBAO:
            return self.doubao_control
        return self.wetype_control


    def begin_runtime(
        self,
        backend: str = _VOICE_HOTKEY_BACKEND_WETYPE,
        *,
        expect_audio_result: bool = True,
    ) -> None:
        with self.runtime_lock:
            self.runtime_generation = None
            self.runtime_audio_finished = False
            self.runtime_audio_expected = bool(expect_audio_result)
            self.runtime_pcm_frames = 0
            self.runtime_cleanup_result = None
            self.runtime_backend = backend
            self.runtime_mic_confirmed = None
            self.ui_confirmation = "unknown"


    def control_generation(
        self, backend: str = _VOICE_HOTKEY_BACKEND_WETYPE
    ) -> Optional[int]:
        control = self.control_for_backend(backend)
        value = getattr(control, "current_generation", None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return None


    def control_flag(
        self, name: str, backend: str = _VOICE_HOTKEY_BACKEND_WETYPE
    ) -> bool:
        control = self.control_for_backend(backend)
        value = getattr(control, name, False)
        return value if isinstance(value, bool) else False


    def track_generation(
        self,
        generation: Optional[int],
        backend: str = _VOICE_HOTKEY_BACKEND_WETYPE,
    ) -> None:
        if generation is None:
            return
        with self.runtime_lock:
            self.runtime_generation = generation
            self.runtime_backend = backend


    def record_audio_result(self, frames: int) -> bool:
        with self.runtime_lock:
            if self.runtime_generation is None:
                return False
            self.runtime_audio_finished = True
            self.runtime_pcm_frames = max(0, int(frames))
            backend = self.runtime_backend or _VOICE_HOTKEY_BACKEND_WETYPE
            state = self._finished_result_locked()
        self.services.set_result(
            state,
            provider=self.provider_for_backend(backend),
        )
        return True


    def _finished_result_locked(self) -> str:
        if self.runtime_cleanup_result is False:
            return bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED
        # A session that never expected an audio result (the physical-key
        # tri-state hold only injects the provider hotkey) has nothing to wait
        # for once cleanup succeeded. Resolving to NOT_TESTED here prevents a
        # permanent finishing state that no record_audio_result() can clear.
        if self.runtime_cleanup_result is True and not self.runtime_audio_expected:
            return bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED
        if self.runtime_cleanup_result is None or not self.runtime_audio_finished:
            return bridge_runtime_status.VOICE_RUNTIME_FINISHING
        if self.runtime_pcm_frames <= 0:
            return bridge_runtime_status.VOICE_RUNTIME_AUDIO_EMPTY
        if (self.runtime_backend == _VOICE_HOTKEY_BACKEND_WETYPE
                and self.runtime_mic_confirmed is not True):
            return bridge_runtime_status.VOICE_RUNTIME_HOST_UNCONFIRMED
        return bridge_runtime_status.VOICE_RUNTIME_SUCCESS


    def on_confirmation(
        self,
        generation: int,
        success: bool,
    ) -> None:
        with self.runtime_lock:
            if (
                generation != self.runtime_generation
                or self.runtime_backend != _VOICE_HOTKEY_BACKEND_WETYPE
                or self.runtime_audio_finished
                or self.runtime_cleanup_result is not None
            ):
                self.logger.info(
                    "WeType voice confirmation ignored for stale generation=%s",
                    generation,
                )
                return
            # False here means observation unavailable, not failed delivery.
            # Chromecast keeps its independent ready deadline for that case.
            self.runtime_mic_confirmed = True if success else None
            self.ui_confirmation = "confirmed" if success else "unknown"
            # Publish under the same generation lock so a delayed callback
            # cannot label the next attempt as confirmed.
            if success and self.services.current_state() == bridge_runtime_status.VOICE_RUNTIME_ACTIVE:
                self.services.set_result(
                    bridge_runtime_status.VOICE_RUNTIME_MIC_CONFIRMED,
                    provider=voice_program_manager.VOICE_PROGRAM_WETYPE,
                )
        if success:
            self.logger.info("WeType microphone open confirmed")
            return

        self.logger.info(
            "WeType microphone state is unknown; preserving the active hold "
            "until the microphone key is released; no shortcut retry"
        )


    def on_cleanup(
        self,
        generation: int,
        success: bool,
        backend: Optional[str] = None,
    ) -> None:
        with self.runtime_lock:
            if generation != self.runtime_generation:
                self.logger.info(
                    "input profile runtime completion ignored for stale generation=%s",
                    generation,
                )
                return
            resolved_backend = (
                backend
                or self.runtime_backend
                or _VOICE_HOTKEY_BACKEND_WETYPE
            )
            if (
                self.runtime_backend is not None
                and resolved_backend != self.runtime_backend
            ):
                self.logger.info(
                    "input profile runtime completion ignored for stale backend=%s",
                    resolved_backend,
                )
                return
            self.runtime_cleanup_result = bool(success)
            state = self._finished_result_locked()
        provider = self.provider_for_backend(resolved_backend)
        if not success:
            tokens = tuple(self.hotkey.modifiers) + (self.hotkey.key,)
            with self.lock:
                self.pending_tokens = tokens
                self.pending_backend = resolved_backend
                self.active_backend = None
            self.services.set_result(
                bridge_runtime_status.VOICE_RUNTIME_HOST_STOP_FAILED,
                provider=provider,
            )
            return
        self.services.set_result(state, provider=provider)


    def apply(
        self,
        action: voice_controller.VoiceHostAction,
        *,
        backend_override: Optional[str] = None,
        tokens_override: Optional[Tuple[str, ...]] = None,
        cancelled=None,
        expect_audio_result: bool = True,
    ) -> bool:
        backend = backend_override or self.services.configured_backend()
        tokens = tokens_override or (
            tuple(self.hotkey.modifiers) + (self.hotkey.key,)
        )
        if action == voice_controller.VoiceHostAction.KEY_UP and backend_override is None:
            backend = (
                self.active_backend
                or self.pending_backend
                or backend
            )
        trace_context = {
            **self.trace.current_context(),
            "action": str(action.value),
        }
        self.trace.emit(
            "voice_hotkey_requested",
            **trace_context,
            backend=str(backend),
            tokens=list(tokens),
            source="voice_controller",
        )
        # Ducking quiets the system playback device for exactly this hold: on
        # before the key is handed over, off once the hold is released. A
        # key-down that never reached a host must not leave it muted.
        ducked = False
        if action == voice_controller.VoiceHostAction.KEY_DOWN:
            ducked = bool(self.services.duck_playback())
        else:
            self.services.restore_playback()

        def undelivered() -> bool:
            if ducked:
                self.services.restore_playback()
            return False

        if backend == _VOICE_HOTKEY_BACKEND_CHATTERFLY:
            if action == voice_controller.VoiceHostAction.KEY_DOWN:
                try:
                    delivered = self.chatterfly_control.start(cancelled=cancelled)
                except OSError:
                    self.logger.exception("Chatterfly voice IPC start failed")
                    delivered = False
                if delivered:
                    self.active_backend = backend
                if delivered or self.chatterfly_control.cleanup_pending:
                    self.pending_tokens, self.pending_backend = tokens, backend
                    if not delivered:
                        self.schedule_release_retry()
            else:
                delivered = self.release_pending()
                if not delivered and self.chatterfly_control.completion_pending:
                    # Logical stop was accepted. Keep pending ownership until
                    # the observer confirms close; callers must not reconnect
                    # merely because the host needs time to finish recording.
                    self.services.set_result(bridge_runtime_status.VOICE_RUNTIME_FINISHING)
                    delivered = True
            self.trace.emit("voice_hotkey_result", **trace_context, backend=backend,
                            delivered=bool(delivered), transport="chatterfly_ipc",
                            generation=self.chatterfly_control.current_generation)
            if not delivered:
                return undelivered()
            return delivered
        if backend in _INPUT_PROFILE_VOICE_HOTKEY_BACKENDS:
            control = self.control_for_backend(backend)
            provider = self.provider_for_backend(backend)
            if action == voice_controller.VoiceHostAction.KEY_DOWN:
                if backend == _VOICE_HOTKEY_BACKEND_DOUBAO:
                    # 拉起输入法（切换 Windows 输入法）不应被"豆包语音物理化器
                    # 已就绪"卡死。冷启动时豆包 ImeService.exe 尚未加载，
                    # prepare_doubao 会失败，但切输入法本身正是触发 ImeService
                    # 加载的入口——这里是鸡生蛋死锁。该就绪检查只服务于 Frida
                    # 注入，失败时应降级警告、继续往下走 control.start（拉输入法
                    # 与语音链路），而不是把整条路径（含 input-profile 切换）一并
                    # 丢弃。语音物理按键组合键在进程加载末段可能末次不完全生效，
                    # 但输入法已经拉起，第二次按即全功能。
                    if not self.services.prepare_doubao(
                        tuple(
                            dict.fromkeys(
                                tuple(self.hotkey.modifiers)
                                + (self.hotkey.key,)
                                + tuple(tokens)
                            )
                        )
                    ):
                        self.logger.warning(
                            "Doubao voice physicalizer not ready on first "
                            "press; input-profile switch (拉起输入法) still runs"
                        )
                self.begin_runtime(backend, expect_audio_result=expect_audio_result)
            if backend == _VOICE_HOTKEY_BACKEND_DOUBAO:
                try:
                    expected_markers = len(
                        tuple(dict.fromkeys(win32_keys.resolve_vk_codes(tokens)))
                    )
                except win32_keys.UnknownKeyTokenError:
                    expected_markers = 0
                self.doubao_physicalizer.expect_markers(
                    "down"
                    if action == voice_controller.VoiceHostAction.KEY_DOWN
                    else "up",
                    expected_markers,
                )
            # The provider is summoned by its own global hotkey when the user
            # turns the input-profile switch off; hold/toggle both honour it.
            # The mode is read fresh on every key so a settings change takes
            # effect on the next press without restarting anything.
            activate_profile = True
            restore_profile = False
            if action == voice_controller.VoiceHostAction.KEY_DOWN:
                try:
                    settings = self.services.settings() or {}
                except Exception:
                    settings = {}
                mode = voice_input_profile_mode(settings)
                activate_profile = mode != config.VOICE_INPUT_PROFILE_MODE_OFF
                restore_profile = mode == config.VOICE_INPUT_PROFILE_MODE_TEMPORARY
            try:
                if action == voice_controller.VoiceHostAction.KEY_DOWN:
                    delivered = (
                        control.start(
                            tokens,
                            activate_profile=activate_profile,
                            restore_profile=restore_profile,
                        )
                        if cancelled is None
                        else control.start(
                            tokens,
                            cancelled=cancelled,
                            activate_profile=activate_profile,
                            restore_profile=restore_profile,
                        )
                    )
                else:
                    delivered = control.stop()
            except (win32_input.Win32InputUnavailableError, OSError):
                self.logger.exception(
                    "%s voice shortcut control failed",
                    provider,
                )
                return undelivered()
            generation = self.control_generation(backend)
            self.trace.emit(
                "voice_hotkey_result",
                **trace_context,
                backend=str(backend),
                delivered=bool(delivered),
                generation=int(generation) if generation is not None else -1,
                cleanup_pending=bool(
                    self.control_flag("cleanup_pending", backend)
                ),
            )
            cleanup_pending = self.control_flag("cleanup_pending", backend)
            if delivered or cleanup_pending:
                self.track_generation(generation, backend)
            if not delivered:
                if action == voice_controller.VoiceHostAction.KEY_DOWN and cleanup_pending:
                    self.pending_tokens = tokens
                    self.pending_backend = backend
                    self.schedule_release_retry()
                self.logger.warning(
                    "%s voice shortcut did not confirm logical %s",
                    provider,
                    action.value,
                )
                return undelivered()
            if action == voice_controller.VoiceHostAction.KEY_DOWN:
                self.active_backend = backend
            else:
                self.active_backend = None
                if self.control_flag("completion_pending", backend):
                    self.services.set_result(
                        bridge_runtime_status.VOICE_RUNTIME_FINISHING,
                        provider=provider,
                    )
                elif generation is not None:
                    self.on_cleanup(
                        generation,
                        True,
                        backend,
                    )
            self.pending_tokens = None
            self.pending_backend = None
            if action == voice_controller.VoiceHostAction.KEY_UP:
                self.services.resume_tracking()
            return True
        provider_action = action
        try:
            if provider_action == voice_controller.VoiceHostAction.KEY_DOWN:
                self.pending_tokens = tokens
                self.pending_backend = backend
            self.send_action(provider_action, tokens, backend)
            if action == voice_controller.VoiceHostAction.KEY_DOWN:
                self.active_backend = backend
            if action == voice_controller.VoiceHostAction.KEY_UP:
                self.pending_tokens = None
                self.pending_backend = None
                self.active_backend = None
                self.services.resume_tracking()
            return True
        except win32_input.Win32InputUnavailableError:
            if provider_action == voice_controller.VoiceHostAction.KEY_DOWN:
                self.pending_tokens = None
                self.pending_backend = None
                self.active_backend = None
            self.logger.info("voice hotkey action skipped: no usable voice input backend")
            return undelivered()
        except win32_input.InputCleanupIncompleteError:
            self.pending_tokens = tokens
            self.pending_backend = backend
            self.schedule_release_retry()
            self.logger.exception(
                "voice hotkey action failed and safety key-up remains pending"
            )
            return False
        except OSError:
            if provider_action == voice_controller.VoiceHostAction.KEY_DOWN:
                self.pending_tokens = None
                self.pending_backend = None
                self.active_backend = None
            self.logger.exception("voice hotkey action failed to fully deliver")
            return undelivered()


    @staticmethod
    def send_action(
        action: voice_controller.VoiceHostAction,
        tokens: Tuple[str, ...],
        backend: str,
    ) -> None:
        if backend in _INPUT_PROFILE_VOICE_HOTKEY_BACKENDS or backend == _VOICE_HOTKEY_BACKEND_CHATTERFLY:
            raise OSError("voice action is owned by its provider control")
        if action == voice_controller.VoiceHostAction.KEY_DOWN:
            win32_input.send_voice_key_combo_down(tokens)
        else:
            win32_input.send_voice_key_combo_up(tokens)


    def cancel_release_retry(
        self,
        *,
        reset_delay: bool = True,
    ) -> None:
        timer = self.retry_timer
        self.retry_timer = None
        self.retry_token = None
        if reset_delay:
            self.retry_delay = (
                _VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS
            )
        if timer is not None:
            cancel = getattr(timer, "cancel", None)
            if callable(cancel):
                cancel()


    def schedule_release_retry(self) -> None:
        if (
            self.retry_stopping
            or self.pending_tokens is None
            or self.retry_timer is not None
        ):
            return
        token = object()
        try:
            timer = self.timer_factory(
                self.retry_delay,
                lambda: self._retry_release(token),
            )
            timer.daemon = True
            self.retry_token = token
            self.retry_timer = timer
            timer.start()
        except Exception:
            if self.retry_token is token:
                self.retry_token = None
                self.retry_timer = None
            self.logger.exception("voice hotkey safety-release timer failed")


    def _retry_release(self, token: object) -> None:
        with self.lock:
            if self.retry_token is not token:
                return
            self.retry_token = None
            self.retry_timer = None
            if (
                self.retry_stopping
                or self.pending_tokens is None
            ):
                return
            self.retry_delay = min(
                _VOICE_HOTKEY_RELEASE_RETRY_MAX_SECONDS,
                max(
                    _VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS,
                    self.retry_delay * 2.0,
                ),
            )
            self.release_pending()


    def release_pending(self) -> bool:
        tokens = self.pending_tokens
        if tokens is None:
            return True
        backend = (
            self.pending_backend
            or self.active_backend
            or self.services.configured_backend()
        )
        try:
            if backend == _VOICE_HOTKEY_BACKEND_CHATTERFLY:
                if not self.chatterfly_control.stop():
                    self.schedule_release_retry()
                    return False
                if self.services.current_state() == bridge_runtime_status.VOICE_RUNTIME_FINISHING:
                    self.services.set_result(bridge_runtime_status.VOICE_RUNTIME_NOT_TESTED)
            elif backend in _INPUT_PROFILE_VOICE_HOTKEY_BACKENDS:
                control = self.control_for_backend(backend)
                provider = self.provider_for_backend(backend)
                delivered = control.stop()
                if not delivered:
                    self.schedule_release_retry()
                    return False
                generation = self.control_generation(backend)
                if self.control_flag("completion_pending", backend):
                    self.services.set_result(
                        bridge_runtime_status.VOICE_RUNTIME_FINISHING,
                        provider=provider,
                    )
                elif generation is not None:
                    self.on_cleanup(
                        generation,
                        True,
                        backend,
                    )
            else:
                self.send_action(
                    voice_controller.VoiceHostAction.KEY_UP,
                    tokens,
                    backend,
                )
        except (win32_input.Win32InputUnavailableError, OSError):
            self.logger.exception("voice hotkey safety release failed")
            self.schedule_release_retry()
            return False
        self.pending_tokens = None
        self.pending_backend = None
        self.active_backend = None
        self.cancel_release_retry()
        self.logger.info("voice hotkey safety release completed")
        self.services.restore_playback()
        self.services.resume_tracking()
        return True
