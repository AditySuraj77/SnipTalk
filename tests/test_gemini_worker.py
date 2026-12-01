import asyncio
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sounddevice as sd
from PyQt6.QtWidgets import QApplication

from gemini_live import GeminiLiveWorker


_APP = QApplication.instance() or QApplication([])


class _FakeInputStream:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeConnectCtx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TestGeminiWorker(unittest.TestCase):
    def _mock_audio(self, mock_sd):
        mock_sd.PortAudioError = sd.PortAudioError
        mock_sd.query_devices.return_value = {"default_samplerate": 16000}
        mock_sd.check_input_settings.return_value = None
        mock_sd.OutputStream.return_value = MagicMock()
        mock_sd.InputStream.side_effect = lambda **kw: _FakeInputStream(**kw)

    @patch("gemini_live.genai.Client")
    @patch("gemini_live.sd")
    def test_tool_call_dispatch_and_turn_suppression(self, mock_sd, mock_client_cls):
        self._mock_audio(mock_sd)

        audio_part = SimpleNamespace(inline_data=SimpleNamespace(data=b"\x01\x00" * 160))
        tool_msg = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=SimpleNamespace(
                function_calls=[
                    SimpleNamespace(id="c1", name="web_search", args={"query": "pyqt6 fix"})
                ]
            ),
            tool_call_cancellation=None,
            server_content=None,
        )
        turn1_audio = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=None,
            tool_call_cancellation=None,
            server_content=SimpleNamespace(
                model_turn=SimpleNamespace(parts=[audio_part]),
                interrupted=False,
                turn_complete=False,
                generation_complete=False,
            ),
        )
        turn1_done = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=None,
            tool_call_cancellation=None,
            server_content=SimpleNamespace(
                model_turn=None,
                interrupted=False,
                turn_complete=True,
                generation_complete=True,
            ),
        )
        turn2_audio = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=None,
            tool_call_cancellation=None,
            server_content=SimpleNamespace(
                model_turn=SimpleNamespace(parts=[audio_part]),
                interrupted=False,
                turn_complete=True,
                generation_complete=True,
            ),
        )

        worker = GeminiLiveWorker("fake-key")
        sent_responses = []
        written_audio = []

        class FakeSession:
            async def send_realtime_input(self, **kwargs):
                return None

            async def send_tool_response(self, *, function_responses):
                sent_responses.extend(function_responses)

            async def receive(self):
                yield tool_msg
                await asyncio.sleep(0.05)
                yield turn1_audio
                # Trigger user Spacebar barge-in during turn 1
                worker.interrupt_gemini()
                yield turn1_audio  # must be suppressed
                yield turn1_done
                yield turn2_audio  # must NOT be suppressed
                worker.request_stop()

        fake_session = FakeSession()
        mock_client = MagicMock()
        mock_client.aio.live.connect.return_value = _FakeConnectCtx(fake_session)
        mock_client.aio.aclose = AsyncMock()
        mock_client_cls.return_value = mock_client

        statuses = []
        worker.status_changed.connect(statuses.append)

        with patch("gemini_live.search_web", return_value={"source": "untrusted_web_search", "results": []}):
            orig_write = None
            from gemini_live import AudioPlayer
            orig_write = AudioPlayer.write

            def spy_write(self_player, data, expected_gen=None):
                written_audio.append(len(data))
                return orig_write(self_player, data, expected_gen=expected_gen)

            with patch.object(AudioPlayer, "write", new=spy_write):
                worker.run()

        self.assertEqual(len(sent_responses), 1)
        self.assertEqual(sent_responses[0].id, "c1")
        self.assertEqual(sent_responses[0].name, "web_search")
        # Only turn2_audio (and possibly first turn1_audio before interrupt) should play; suppressed chunk skipped
        self.assertIn("Searching Web...", statuses)
        self.assertIn("Disconnected", statuses)
        self.assertGreaterEqual(len(written_audio), 1)
        self.assertLessEqual(len(written_audio), 2)

    @patch("gemini_live.genai.Client")
    @patch("gemini_live.sd")
    def test_interrupt_cancels_inflight_tool_once_with_cancelled_status(self, mock_sd, mock_client_cls):
        self._mock_audio(mock_sd)

        worker = GeminiLiveWorker("fake-key")
        sent_responses = []

        def slow_search(query, max_results=5, category="auto"):
            time.sleep(0.3)
            return {"source": "untrusted_web_search", "results": []}

        tool_msg = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=SimpleNamespace(
                function_calls=[
                    SimpleNamespace(id="c_cancel", name="web_search", args={"query": "slow"})
                ]
            ),
            tool_call_cancellation=None,
            server_content=None,
        )

        class FakeSession:
            async def send_realtime_input(self, **kwargs):
                return None

            async def send_tool_response(self, *, function_responses):
                sent_responses.extend(function_responses)

            async def receive(self):
                yield tool_msg
                await asyncio.sleep(0.02)
                worker.interrupt_gemini()
                await asyncio.sleep(0.05)
                worker.request_stop()

        mock_client = MagicMock()
        mock_client.aio.live.connect.return_value = _FakeConnectCtx(FakeSession())
        mock_client.aio.aclose = AsyncMock()
        mock_client_cls.return_value = mock_client

        with patch("gemini_live.search_web", side_effect=slow_search):
            worker.run()

        self.assertEqual(len(sent_responses), 1)
        self.assertEqual(sent_responses[0].id, "c_cancel")
        self.assertEqual(sent_responses[0].response, {"status": "cancelled_by_user"})

    @patch("gemini_live.genai.Client")
    @patch("gemini_live.sd")
    def test_portaudio_error_fails_fast_without_retries(self, mock_sd, mock_client_cls):
        mock_sd.PortAudioError = sd.PortAudioError
        mock_sd.query_devices.side_effect = sd.PortAudioError("No mic/speaker")
        mock_sd.OutputStream.side_effect = sd.PortAudioError("No output device")

        worker = GeminiLiveWorker("fake-key")
        errors = []
        statuses = []
        worker.error_occurred.connect(errors.append)
        worker.status_changed.connect(statuses.append)

        worker.run()

        self.assertEqual(len(errors), 1)
        self.assertIn("Audio", errors[0])
        self.assertEqual(statuses[-1], "Error")
        mock_client_cls.assert_not_called()

    @patch("gemini_live.genai.Client")
    @patch("gemini_live.sd")
    def test_rapid_disconnect_exhausts_retries_even_with_resumption_handle(self, mock_sd, mock_client_cls):
        self._mock_audio(mock_sd)

        class DropFastSession:
            def __init__(self):
                self.calls = 0

            async def send_realtime_input(self, **kwargs):
                return None

            async def receive(self):
                self.calls += 1
                if self.calls == 1:
                    yield SimpleNamespace(
                        session_resumption_update=SimpleNamespace(resumable=True, new_handle="h1"),
                        go_away=None,
                        tool_call=None,
                        tool_call_cancellation=None,
                        server_content=None,
                    )
                return  # clean EOF on subsequent receive()

        mock_client = MagicMock()
        mock_client.aio.live.connect.side_effect = lambda **kw: _FakeConnectCtx(DropFastSession())
        mock_client.aio.aclose = AsyncMock()
        mock_client_cls.return_value = mock_client

        worker = GeminiLiveWorker("fake-key")
        errors = []
        statuses = []
        worker.error_occurred.connect(errors.append)
        worker.status_changed.connect(statuses.append)

        orig_sleep = asyncio.sleep

        async def yield_sleep(_delay):
            await orig_sleep(0)

        with patch("gemini_live.asyncio.sleep", side_effect=yield_sleep), \
             patch("gemini_live.time.time", return_value=1000.0):
            worker.run()

        self.assertEqual(mock_client.aio.live.connect.call_count, 6)  # initial + 5 retries
        self.assertEqual(len(errors), 1)
        self.assertEqual(statuses[-1], "Error")

    @patch("gemini_live.genai.Client")
    @patch("gemini_live.sd")
    def test_duplicate_web_search_query_blocked_with_candidate_urls(self, mock_sd, mock_client_cls):
        self._mock_audio(mock_sd)

        worker = GeminiLiveWorker("fake-key")
        sent_responses = []

        call1 = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=SimpleNamespace(
                function_calls=[SimpleNamespace(id="c1", name="web_search", args={"query": "Amazon stock price"})]
            ),
            tool_call_cancellation=None,
            server_content=None,
        )
        call2 = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=SimpleNamespace(
                function_calls=[SimpleNamespace(id="c2", name="web_search", args={"query": "amazon stock price"})]
            ),
            tool_call_cancellation=None,
            server_content=None,
        )

        class FakeSession:
            async def send_realtime_input(self, **kwargs):
                return None

            async def send_tool_response(self, *, function_responses):
                sent_responses.extend(function_responses)

            async def receive(self):
                yield call1
                await asyncio.sleep(0.05)
                yield call2
                await asyncio.sleep(0.05)
                worker.request_stop()

        mock_client = MagicMock()
        mock_client.aio.live.connect.return_value = _FakeConnectCtx(FakeSession())
        mock_client.aio.aclose = AsyncMock()
        mock_client_cls.return_value = mock_client

        mock_search = MagicMock(
            return_value={
                "source": "untrusted_web_search",
                "query": "Amazon stock price",
                "results": [{"title": "AMZN", "url": "https://stockanalysis.com/stocks/amzn/", "snippet": "Quote"}],
            }
        )
        with patch("gemini_live.search_web", mock_search):
            worker.run()

        self.assertEqual(mock_search.call_count, 1)
        self.assertEqual(len(sent_responses), 2)
        self.assertIn("candidate_urls", sent_responses[1].response)
        self.assertEqual(sent_responses[1].response["candidate_urls"], ["https://stockanalysis.com/stocks/amzn/"])

    @patch("gemini_live.genai.Client")
    @patch("gemini_live.sd")
    def test_receive_task_continues_across_turns_after_tool_response(self, mock_sd, mock_client_cls):
        """Regression test: AsyncSession.receive() exits on turn_complete; worker must keep receiving Turn 2 audio on the same session."""
        self._mock_audio(mock_sd)

        worker = GeminiLiveWorker("fake-key")
        sent_responses = []
        written_audio = []

        audio_part = SimpleNamespace(inline_data=SimpleNamespace(data=b"\x01\x00" * 160))
        tool_msg = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=SimpleNamespace(
                function_calls=[SimpleNamespace(id="c1", name="web_search", args={"query": "NVDA price"})]
            ),
            tool_call_cancellation=None,
            server_content=None,
        )
        turn1_done = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=None,
            tool_call_cancellation=None,
            server_content=SimpleNamespace(
                model_turn=None,
                interrupted=False,
                turn_complete=True,
                generation_complete=True,
            ),
        )
        turn2_audio = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            tool_call=None,
            tool_call_cancellation=None,
            server_content=SimpleNamespace(
                model_turn=SimpleNamespace(parts=[audio_part]),
                interrupted=False,
                turn_complete=True,
                generation_complete=True,
            ),
        )

        class MultiTurnSession:
            def __init__(self):
                self.turn = 0

            async def send_realtime_input(self, **kwargs):
                return None

            async def send_tool_response(self, *, function_responses):
                sent_responses.extend(function_responses)

            async def receive(self):
                self.turn += 1
                if self.turn == 1:
                    yield tool_msg
                    await asyncio.sleep(0.05)
                    yield turn1_done
                    return  # Mirrors AsyncSession.receive() breaking on turn_complete
                if self.turn == 2:
                    yield turn2_audio
                    worker.request_stop()
                    return

        mock_client = MagicMock()
        mock_client.aio.live.connect.return_value = _FakeConnectCtx(MultiTurnSession())
        mock_client.aio.aclose = AsyncMock()
        mock_client_cls.return_value = mock_client

        from gemini_live import AudioPlayer
        orig_write = AudioPlayer.write

        def spy_write(self_player, data, expected_gen=None):
            written_audio.append(len(data))
            return orig_write(self_player, data, expected_gen=expected_gen)

        with patch("gemini_live.search_web", return_value={"source": "untrusted_web_search", "results": [{"title": "NVDA", "url": "https://example.com", "snippet": "$150"}]}), \
             patch.object(AudioPlayer, "write", new=spy_write):
            worker.run()

        self.assertEqual(mock_client.aio.live.connect.call_count, 1)
        self.assertEqual(len(sent_responses), 1)
        self.assertEqual(len(written_audio), 1)

    @patch("gemini_live.genai.Client")
    @patch("gemini_live.sd")
    def test_turn_cap_isolation_and_category_forwarding(self, mock_sd, mock_client_cls):
        self._mock_audio(mock_sd)

        worker = GeminiLiveWorker("fake-key")
        sent_responses = []

        calls = [
            SimpleNamespace(id="d1", name="unknown_tool", args={}),
            SimpleNamespace(id="d2", name="unknown_tool", args={}),
            SimpleNamespace(id="d3", name="unknown_tool", args={}),
            SimpleNamespace(id="d4", name="unknown_tool", args={}),
            SimpleNamespace(id="d5", name="unknown_tool", args={}),  # hits guard cap
            SimpleNamespace(id="q1", name="web_search", args={"query": "err 1", "category": "troubleshooting"}),
            SimpleNamespace(id="q2", name="web_search", args={"query": "err 2"}),
            SimpleNamespace(id="q3", name="web_search", args={"query": "err 3"}),
            SimpleNamespace(id="q4", name="web_search", args={"query": "err 4"}),
            SimpleNamespace(id="q5", name="web_search", args={"query": "err 5"}),  # hits real turn cap
        ]

        class FakeSession:
            async def send_realtime_input(self, **kwargs):
                return None

            async def send_tool_response(self, *, function_responses):
                sent_responses.extend(function_responses)

            async def receive(self):
                yield SimpleNamespace(
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=SimpleNamespace(function_calls=calls),
                    tool_call_cancellation=None,
                    server_content=None,
                )
                await asyncio.sleep(0.08)
                worker.request_stop()

        mock_client = MagicMock()
        mock_client.aio.live.connect.return_value = _FakeConnectCtx(FakeSession())
        mock_client.aio.aclose = AsyncMock()
        mock_client_cls.return_value = mock_client

        mock_search = MagicMock(
            return_value={
                "source": "untrusted_web_search",
                "results": [{"title": "T", "url": "https://example.com", "snippet": "S"}],
            }
        )
        with patch("gemini_live.search_web", mock_search):
            worker.run()

        self.assertEqual(mock_search.call_count, 4)
        self.assertEqual(mock_search.call_args_list[0].args, ("err 1", 5, "troubleshooting"))
        by_id = {r.id: r.response for r in sent_responses}
        self.assertEqual(by_id["d5"]["error"], "Tool call limit reached for this turn.")
        self.assertEqual(by_id["q5"]["error"], "Tool call limit reached for this turn.")

    @patch("gemini_live.genai.Client")
    @patch("gemini_live.sd")
    def test_inflight_cleared_on_error_and_server_cancellation_and_timeout(self, mock_sd, mock_client_cls):
        self._mock_audio(mock_sd)

        worker = GeminiLiveWorker("fake-key")
        sent_responses = []
        attempt = {"n": 0}

        def flaky_search(query, max_results=5, category="auto"):
            attempt["n"] += 1
            if attempt["n"] == 1:
                return {"source": "untrusted_web_search", "error": "temporary error"}
            if query == "cancel_me":
                time.sleep(0.3)
                return {"source": "untrusted_web_search", "results": []}
            return {"source": "untrusted_web_search", "results": [{"title": "OK", "url": "https://example.com", "snippet": "done"}]}

        class FakeSession:
            async def send_realtime_input(self, **kwargs):
                return None

            async def send_tool_response(self, *, function_responses):
                sent_responses.extend(function_responses)

            async def receive(self):
                # 1) First query fails -> must clear in_flight marker so retry succeeds
                yield SimpleNamespace(
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=SimpleNamespace(function_calls=[SimpleNamespace(id="r1", name="web_search", args={"query": "retryable"})]),
                    tool_call_cancellation=None,
                    server_content=None,
                )
                await asyncio.sleep(0.05)
                yield SimpleNamespace(
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=SimpleNamespace(function_calls=[SimpleNamespace(id="r2", name="web_search", args={"query": "retryable"})]),
                    tool_call_cancellation=None,
                    server_content=None,
                )
                # 2) Server cancellation skips sending FunctionResponse
                yield SimpleNamespace(
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=SimpleNamespace(function_calls=[SimpleNamespace(id="c_srv", name="web_search", args={"query": "cancel_me"})]),
                    tool_call_cancellation=None,
                    server_content=None,
                )
                yield SimpleNamespace(
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    tool_call_cancellation=SimpleNamespace(ids=["c_srv"]),
                    server_content=None,
                )
                await asyncio.sleep(0.08)
                worker.request_stop()

        mock_client = MagicMock()
        mock_client.aio.live.connect.return_value = _FakeConnectCtx(FakeSession())
        mock_client.aio.aclose = AsyncMock()
        mock_client_cls.return_value = mock_client

        with patch("gemini_live.search_web", side_effect=flaky_search):
            worker.run()

        by_id = {r.id: r.response for r in sent_responses}
        self.assertIn("error", by_id["r1"])
        self.assertIn("results", by_id["r2"])
        self.assertNotIn("c_srv", by_id)

    @patch("gemini_live.genai.Client")
    @patch("gemini_live.sd")
    def test_exception_disconnect_under_5s_exhausts_retries(self, mock_sd, mock_client_cls):
        self._mock_audio(mock_sd)

        mock_client = MagicMock()
        mock_client.aio.live.connect.side_effect = RuntimeError("ws handshake drop")
        mock_client.aio.aclose = AsyncMock()
        mock_client_cls.return_value = mock_client

        worker = GeminiLiveWorker("fake-key")
        errors = []
        statuses = []
        worker.error_occurred.connect(errors.append)
        worker.status_changed.connect(statuses.append)

        orig_sleep = asyncio.sleep

        async def yield_sleep(_delay):
            await orig_sleep(0)

        with patch("gemini_live.asyncio.sleep", side_effect=yield_sleep), \
             patch("gemini_live.time.time", return_value=2000.0):
            worker.run()

        self.assertEqual(mock_client.aio.live.connect.call_count, 6)  # initial + 5 retries
        self.assertEqual(len(errors), 1)
        self.assertEqual(statuses[-1], "Error")


if __name__ == "__main__":
    unittest.main()
