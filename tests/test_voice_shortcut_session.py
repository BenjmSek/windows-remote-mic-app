import threading
import unittest
from unittest import mock

from ovb import bridge_runtime_status as status, voice_shortcut_session as shortcut


class VoiceResultTests(unittest.TestCase):
    def make_session(self, backend=shortcut._VOICE_HOTKEY_BACKEND_WETYPE):
        services = mock.Mock()
        session = shortcut.VoiceShortcutSession(
            hotkey_text="ctrl+win", logger=mock.Mock(), trace=mock.Mock(), services=services)
        session.begin_runtime(backend)
        session.track_generation(7, backend)
        return session, services

    def test_result_does_not_depend_on_audio_and_cleanup_callback_order(self):
        for confirmed in (None, False, True):
            for frames in (0, 303):
                for clean in (False, True):
                    for audio_first in (False, True):
                        with self.subTest(confirmed=confirmed, frames=frames, clean=clean, audio_first=audio_first):
                            session, services = self.make_session()
                            if confirmed is not None:
                                session.on_confirmation(7, confirmed)
                            if audio_first:
                                session.record_audio_result(frames)
                                session.on_cleanup(7, clean)
                            else:
                                session.on_cleanup(7, clean)
                                session.record_audio_result(frames)
                            expected = (status.VOICE_RUNTIME_HOST_STOP_FAILED if not clean
                                        else status.VOICE_RUNTIME_AUDIO_EMPTY if frames == 0
                                        else status.VOICE_RUNTIME_SUCCESS if confirmed is True
                                        else status.VOICE_RUNTIME_HOST_UNCONFIRMED)
                            services.set_result.assert_called_with(expected, provider="wetype")

    def test_unknown_keeps_protocol_confirmation_pending_and_never_claims_failure(self):
        session, services = self.make_session()
        session.on_confirmation(7, False)
        self.assertIsNone(session.runtime_mic_confirmed)
        self.assertEqual(session.ui_confirmation, "unknown")
        services.set_result.assert_not_called()
        session.logger.warning.assert_not_called()

    def test_late_or_stale_confirmation_cannot_rewrite_completed_or_new_attempt(self):
        for finish_first in (False, True):
            session, services = self.make_session()
            if finish_first:
                session.on_cleanup(7, True)
                session.record_audio_result(303)
            else:
                session.begin_runtime()
                session.track_generation(8)
            services.reset_mock()
            session.on_confirmation(7, True)
            services.set_result.assert_not_called()
            self.assertIsNone(session.runtime_mic_confirmed)

    def test_confirmation_publication_cannot_cross_into_next_generation(self):
        session, services = self.make_session()
        entered, proceed, begun = threading.Event(), threading.Event(), threading.Event()
        def current_state():
            entered.set()
            proceed.wait(2)
            return status.VOICE_RUNTIME_ACTIVE
        services.current_state.side_effect = current_state
        old = threading.Thread(target=lambda: session.on_confirmation(7, True))
        new = threading.Thread(target=lambda: (session.begin_runtime(), begun.set()))
        try:
            old.start()
            self.assertTrue(entered.wait(1))
            new.start()
            self.assertFalse(begun.wait(.02))
        finally:
            proceed.set()
            old.join(1)
            if new.ident is not None:
                new.join(1)
        self.assertFalse(old.is_alive())
        self.assertFalse(new.is_alive())
        self.assertTrue(begun.is_set())
        self.assertIsNone(session.runtime_mic_confirmed)
        services.set_result.assert_called_once_with(status.VOICE_RUNTIME_MIC_CONFIRMED, provider="wetype")

    def test_new_attempt_resets_ui_confirmation(self):
        session, _ = self.make_session()
        session.on_confirmation(7, True)
        session.begin_runtime()
        self.assertEqual(session.ui_confirmation, "unknown")

    def test_doubao_result_does_not_require_wetype_capture(self):
        session, services = self.make_session(shortcut._VOICE_HOTKEY_BACKEND_DOUBAO)
        session.on_cleanup(7, True)
        session.record_audio_result(303)
        services.set_result.assert_called_with(status.VOICE_RUNTIME_SUCCESS, provider="doubao_ime")

    def test_no_audio_expectation_resolves_to_not_tested_not_finishing(self):
        # 三态物理按键只注入快捷键、不接管音频，不会有 record_audio_result()。
        # cleanup 成功后必须直接发布 NOT_TESTED，不能停在 finishing（无复位出口）。
        for backend in (
            shortcut._VOICE_HOTKEY_BACKEND_DOUBAO,
            shortcut._VOICE_HOTKEY_BACKEND_WETYPE,
        ):
            with self.subTest(backend=backend):
                session, services = self.make_session(backend)
                session.runtime_audio_expected = False
                session.on_cleanup(7, True)
                services.set_result.assert_called_once_with(
                    status.VOICE_RUNTIME_NOT_TESTED,
                    provider=session.provider_for_backend(backend),
                )
                # 迟到的音频结果也不能把它改回其它状态。
                services.reset_mock()
                session.record_audio_result(303)
                # record_audio_result 会重算：无音频预期时 cleanup 已完成，
                # 结果仍应是 NOT_TESTED 之类终态，绝不能回到 finishing。
                published = services.set_result.call_args.args[0]
                self.assertNotEqual(published, status.VOICE_RUNTIME_FINISHING)

    def test_begin_runtime_resets_audio_expectation(self):
        session, _ = self.make_session()
        session.runtime_audio_expected = False
        session.begin_runtime(expect_audio_result=True)
        self.assertTrue(session.runtime_audio_expected)
        session.begin_runtime(expect_audio_result=False)
        self.assertFalse(session.runtime_audio_expected)


class VoiceInputProfileModeTests(unittest.TestCase):
    """The dropdown mode is resolved fresh on every key press."""

    def test_current_string_key_is_honoured(self):
        for mode in ("persistent", "temporary", "off"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    shortcut.voice_input_profile_mode(
                        {"voice_input_profile_mode": mode}
                    ),
                    mode,
                )

    def test_legacy_boolean_still_resolves(self):
        self.assertEqual(
            shortcut.voice_input_profile_mode(
                {"activate_voice_input_profile": True}
            ),
            "persistent",
        )
        self.assertEqual(
            shortcut.voice_input_profile_mode(
                {"activate_voice_input_profile": False}
            ),
            "off",
        )

    def test_missing_and_broken_snapshots_fall_back_to_persistent(self):
        for snapshot in ({}, None, [], {"voice_input_profile_mode": 3}):
            with self.subTest(snapshot=snapshot):
                self.assertEqual(
                    shortcut.voice_input_profile_mode(snapshot), "persistent"
                )

    def test_only_temporary_asks_for_a_restore_and_only_off_skips_activation(self):
        cases = {
            "persistent": (True, False),
            "temporary": (True, True),
            "off": (False, False),
        }
        for mode, (activate, restore) in cases.items():
            with self.subTest(mode=mode):
                resolved = shortcut.voice_input_profile_mode(
                    {"voice_input_profile_mode": mode}
                )
                self.assertEqual(
                    (
                        resolved != "off",
                        resolved == "temporary",
                    ),
                    (activate, restore),
                )
