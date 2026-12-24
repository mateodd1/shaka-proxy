"""Regression cases for segment clocks, continuity and per-channel recovery."""
import asyncio
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import hls_streaming as hls
import proxy


def segment(seq, timestamp, discontinuity=0):
    return hls.Segment(seq, 1_920_000, hls.Resource("https://media.invalid/seg.ts"),
                       hls.Key("NONE"), timestamp=timestamp, discontinuity=discontinuity)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.s = proxy.HLSSession(SimpleNamespace(slug="live"), {"hls_dir": tmp.name}, None)

    def test_sliding_millisecond_dates_preserve_fractional_cadence(self):
        epoch = datetime(2026, 1, 1, tzinfo=timezone.utc)
        previous = {}
        for seq in range(40):
            lines = ["#EXTM3U", f"#EXT-X-MEDIA-SEQUENCE:{seq}"]
            for i in range(seq, seq + 8):
                date = epoch + timedelta(microseconds=i * 2_602_600)
                lines.extend(["#EXT-X-PROGRAM-DATE-TIME:" + date.isoformat(timespec="milliseconds"),
                              "#EXTINF:2.6026,", f"{i}.ts"])
            parsed = hls.parse_media("\n".join(lines).encode(), "https://media.invalid/")
            current = self.s._hls_timeline(parsed, previous)
            starts = list(current)
            self.assertTrue(all(b - a == 2_602_600 for a, b in zip(starts, starts[1:])))
            if previous:
                self.assertEqual(starts[:-1], list(previous)[1:])
            previous = current

    def test_rounding_does_not_hide_gaps_or_discontinuities(self):
        prior = {0: segment(0, 0)}
        for stamp, seq, expected in [(1_916_000, 0, 1_920_000), (1_924_000, 0, 1_920_000),
                                     (1_925_000, 0, 1_925_000), (1_921_000, 1, 1_921_000)]:
            actual = self.s._hls_timeline([segment(1, stamp, seq)], prior)
            self.assertEqual(list(actual), [expected])
        shifted = self.s._hls_timeline([segment(0, 500_000)], prior)
        self.assertIn(500_000, shifted)

    def test_early_pending_segment_is_not_discarded(self):
        self.s._next_t = 1_920_000
        entries = [(0, 1_920_000), (1_919_000, 1_920_000), (3_839_000, 1_920_000)]
        self.assertEqual(self.s.next_pending(entries), entries[1])
        self.assertEqual(self.s.expired_segments, 0)

    def test_private_ts_is_stitched_before_publication(self):
        def packet(cc):
            return bytes([71, 1, 0, 16 + cc]) + bytes(184)

        def publish(t, data):
            target = self.root / "private.ts"
            target.write_bytes(data)
            out = self.root / f"{t}.ts"
            self.s._publish_ts(target, out, t)
            self.s._published[t] = 1
            return out.read_bytes()

        self.assertEqual(publish(1, packet(14)), packet(14))
        with self.assertRaises(ValueError):
            publish(2, packet(0) + bytes(188))
        self.assertFalse((self.root / "2.ts").exists())
        self.assertEqual(publish(2, packet(1) + packet(2)), packet(15) + packet(0))
        publish(0, packet(5))
        self.assertEqual(publish(3, packet(0)), packet(1))
        self.assertEqual((self.root / "1.ts").read_bytes(), packet(14))


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "mux.ts"
        self.origin = SimpleNamespace(cdn_base={"live": "old", "other": "ok"})
        self.s = proxy.ChannelSession(SimpleNamespace(slug="live"),
                                      {"hls_dir": tmp.name, "mux_backend": "pyav"}, self.origin)

    async def test_timeout_backoff_and_channel_isolation(self):
        self.assertEqual([self.s._media_timeout() for _ in range(8)], [0, 5, 10, 20, 40, 60, 60, 60])
        await self.s._recover_origin()
        self.assertEqual(self.origin.cdn_base, {"other": "ok"})

    async def test_partial_output_retries_same_segment_and_cools_down(self):
        command = ["ffmpeg", "-c", "copy", str(self.out)]

        def incomplete():
            self.out.write_bytes(b"partial")

        async def copy(cmd):
            self.assertEqual(cmd, command)
            self.assertFalse(self.out.exists())
            return 0, b""

        with patch.object(proxy.media_mux, "remux_mp4", side_effect=incomplete) as remux, \
                patch.object(proxy, "run_cmd", new=AsyncMock(side_effect=copy)) as ffmpeg:
            with self.assertLogs(proxy.log, level="WARNING"):
                self.assertEqual(await self.s._mux_tracks(self.out, command, ()), (0, b""))
            await self.s._mux_tracks(self.out, command, ())
            self.assertEqual(remux.call_count, 1)
            self.assertEqual(ffmpeg.await_count, 2)
            self.s._copy_until = 0
            remux.side_effect = lambda: self.out.write_bytes(bytes(proxy.MIN_SEGMENT_BYTES + 1))
            self.assertEqual(await self.s._mux_tracks(self.out, command, ()), (0, b""))
            self.assertEqual(remux.call_count, 2)
            self.assertEqual(ffmpeg.await_count, 2)

    async def test_cancel_waits_for_worker_without_retrying(self):
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def remux():
            loop.call_soon_threadsafe(entered.set)
            release.wait(5)
            self.out.write_bytes(b"finished")

        with patch.object(proxy.media_mux, "remux_mp4", remux), \
                patch.object(proxy, "run_cmd", new=AsyncMock()) as ffmpeg:
            task = asyncio.create_task(self.s._mux_tracks(self.out, [], ()))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(self.out.read_bytes(), b"finished")
            ffmpeg.assert_not_awaited()
