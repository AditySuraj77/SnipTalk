import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from gemini_live import AudioPlayer


class TestAudioPlayer(unittest.TestCase):
    @patch("gemini_live.sd.OutputStream")
    def test_concurrent_write_callback_and_clear_without_deadlock(self, mock_output_stream):
        captured = {}

        def fake_stream_ctor(**kwargs):
            captured["callback"] = kwargs["callback"]
            stream = MagicMock()
            return stream

        mock_output_stream.side_effect = fake_stream_ctor

        states = []
        player = AudioPlayer(samplerate=24000, on_state_change=states.append)
        player.start()
        cb = captured["callback"]

        errors = []
        stop_flag = threading.Event()

        def audio_thread():
            out = np.zeros((1024, 1), dtype=np.float32)
            try:
                while not stop_flag.is_set():
                    cb(out, 1024, None, None)
                    _ = player.get_output_rms()
                    time.sleep(0.001)
            except Exception as exc:
                errors.append(exc)

        def writer_thread():
            chunk = np.ones(512, dtype=np.float32) * 0.25
            try:
                for i in range(120):
                    gen = player.get_playback_gen()
                    player.write(chunk, expected_gen=gen)
                    if i % 15 == 0:
                        player.stop_and_clear()
                    time.sleep(0.001)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=audio_thread)
        t2 = threading.Thread(target=writer_thread)
        t1.start()
        t2.start()
        t2.join(timeout=5)
        stop_flag.set()
        t1.join(timeout=5)

        player.close()
        self.assertEqual(errors, [])
        self.assertEqual(player.get_output_rms(), 0.0)
        self.assertTrue(any(states))

    @patch("gemini_live.sd.OutputStream")
    def test_generation_tag_rejects_stale_chunk_and_close_releases_lock(self, mock_output_stream):
        mock_stream = MagicMock()
        mock_output_stream.return_value = mock_stream

        player = AudioPlayer(samplerate=24000)
        player.start()
        gen_before = player.get_playback_gen()
        gen_after = player.stop_and_clear()
        self.assertNotEqual(gen_before, gen_after)

        # Stale chunk must be discarded
        player.write(np.ones(256, dtype=np.float32), expected_gen=gen_before)
        self.assertEqual(len(player._chunks), 0)

        # Close sets closed and stops stream outside lock
        player.close()
        mock_stream.stop.assert_called_once()
        mock_stream.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
