"""HLS parsing, key rotation and actual encrypted-media decoding."""
import asyncio
import base64
import json
import shutil
import subprocess
import tempfile
import unittest
import weakref
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

import hls_streaming as hls
import proxy


BASE = "https://example.test/path/list.m3u8?signature=original"
KID = "11" * 16
KEY = "22" * 16
IV = "33" * 16
FFMPEG = shutil.which("ffmpeg") or "/usr/lib/jellyfin-ffmpeg/ffmpeg"
PACKAGER = Path(__file__).resolve().parents[1] / "bin/packager"


class HLSParsingTests(unittest.TestCase):
    def test_attributes_and_variant_limit_keep_matching_spanish_audio(self):
        body = b'''#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",LANGUAGE="eng",URI="en.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",LANGUAGE="spa",NAME="Espa\\xc3\\xb1ol, main",URI="es.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="other",URI="wrong.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1920x1080,CODECS="avc1,mp4a",AUDIO="a"
hd.m3u8?sig=signed
#EXT-X-STREAM-INF:BANDWIDTH=500,RESOLUTION=1280x720,AUDIO="a"
sd.m3u8
'''
        variant, audio = hls.select_master(body, BASE, 720)
        self.assertEqual(variant["RESOLUTION"], "1280x720")
        self.assertEqual([item.get("LANGUAGE") for item in audio], ["spa", "eng"])
        self.assertEqual(hls.select_master(body, BASE)[0]["URI"], "https://example.test/path/hd.m3u8?sig=signed")
        self.assertEqual(hls.select_master(body, BASE, 360)[0]["RESOLUTION"], "1280x720")

    def test_ranges_map_rotating_key_none_discontinuity_and_gap(self):
        body = b'''#EXTM3U
#EXT-X-MEDIA-SEQUENCE:20
#EXT-X-DISCONTINUITY-SEQUENCE:3
#EXT-X-MAP:URI="init.mp4",BYTERANGE="100@20"
#EXT-X-PROGRAM-DATE-TIME:2026-11-02T12:00:00Z
#EXT-X-KEY:METHOD=AES-128,URI="first.key"
#EXTINF:2,
#EXT-X-BYTERANGE:200@0
all.mp4
#EXT-X-KEY:METHOD=AES-128,URI="second.key",IV=0x12
#EXTINF:1.5,
#EXT-X-BYTERANGE:300
all.mp4
#EXT-X-DISCONTINUITY
#EXT-X-KEY:METHOD=NONE
#EXT-X-GAP
#EXTINF:2,
missing.ts
'''
        first, second, third = hls.parse_media(body, BASE)
        self.assertEqual(first.sequence, 20)
        self.assertEqual(first.init, hls.Resource("https://example.test/path/init.mp4", 20, 100))
        self.assertEqual(second.resource.offset, 200)
        self.assertEqual(second.timestamp, first.timestamp + first.duration)
        self.assertEqual(second.key.iv, "0x" + "0" * 30 + "12")
        self.assertNotEqual(first.key.uri, second.key.uri)
        self.assertEqual(third.key.method, "NONE")
        self.assertTrue(third.gap)
        self.assertEqual(third.discontinuity, 4)

    def test_skd_descriptor_uses_supplied_key_and_iv(self):
        descriptor = base64.b64encode(json.dumps({"KeyId": KID, "IV": base64.b64encode(bytes.fromhex(IV)).decode()}).encode()).decode()
        key = hls.parse_key(f'METHOD=SAMPLE-AES,URI="skd://{descriptor}",KEYFORMAT="com.apple.streamingkeydelivery"', BASE)
        self.assertEqual(key.iv, "0x" + IV)
        self.assertEqual(hls.configured_key(key, {KID: KEY}), bytes.fromhex(KEY))
        with self.assertRaises(hls.HLSError):
            hls.configured_key(key, {"44" * 16: KEY})
        segment = hls.Segment(50, 2_000_000, hls.Resource(BASE), key)
        local = hls.local_playlist(segment, "segment.ts", "secret.key")
        self.assertIn('KEYFORMAT="identity"', local)
        self.assertIn("IV=0x" + IV, local)
        self.assertNotIn("skd", local)
        self.assertNotIn(KEY, local)

    def test_sequence_iv_and_encrypted_map_require_explicit_iv(self):
        key = hls.Key("AES-128", "https://example.test/key")
        segment = hls.Segment(99, 2_000_000, hls.Resource(BASE), key)
        self.assertIn(f"IV=0x{99:032x}", hls.local_playlist(segment, "media.ts", "key.bin"))
        with self.assertRaises(hls.HLSError):
            hls.local_playlist(replace(segment, init_key=key), "m.m4s", "key", "init.mp4", "key")

    def test_parser_limits_sliding_window(self):
        body = "#EXTM3U\n" + "".join(f"#EXTINF:2,\nseg{i}.ts\n" for i in range(500))
        parsed = hls.parse_media(body.encode(), BASE)
        self.assertEqual(len(parsed), 32)
        self.assertEqual(parsed[0].sequence, 468)

    def test_reject_bad_manifest_durations_ranges_and_schemes(self):
        for body in (b"<html>Error</html>", b"#EXTM3U\n#EXTINF:nan,\na.ts",
                     b"#EXTM3U\n#EXTINF:2,\nfile:///etc/passwd",
                     b"#EXTM3U\n#EXTINF:2,\n#EXT-X-BYTERANGE:2\na.ts"):
            with self.assertRaises((hls.HLSError, ValueError)):
                hls.parse_media(body, BASE)
        with self.assertRaises(hls.HLSError):
            hls.parse_key('METHOD=UNKNOWN,URI="key"', BASE)

    def test_bom_playlist_detects_hls_and_exports_proxy_url(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "channels.m3u"
            path.write_text('\ufeff#EXTM3U\n#EXTINF:-1,Fixture\n#KODIPROP:inputstream.adaptive.license_key={"' + KID + '":"' + KEY + '"}\nhttps://example.test/master.m3u8?token=private\n')
            playlist = proxy.Playlist(str(path))
            playlist.maybe_reload("test", "")
            self.assertEqual(len(playlist.channels), 1)
            ch = playlist.channels[0]
            self.assertTrue(ch.is_hls)
            self.assertFalse(ch.is_dash)
            output = proxy.render_playlist(playlist, {})
            self.assertIn(proxy.channel_url({}, ch.slug), output)
            self.assertNotIn("private", output)
            self.assertNotIn(KEY, output)

    def test_sliding_timeline_variable_durations_keeps_clock_and_bounds(self):
        session = object.__new__(proxy.HLSSession)
        previous = {}
        for start in range(300):
            segments = [hls.Segment(i, 2_000_000 if i % 2 else 3_000_000,
                        hls.Resource(BASE), hls.Key("NONE")) for i in range(start, start + 32)]
            updated = session._hls_timeline(segments, previous)
            overlap = {s.sequence: t for t, s in previous.items()}
            for t, s in updated.items():
                if s.sequence in overlap:
                    self.assertEqual(t, overlap[s.sequence])
            self.assertEqual(len(updated), 32)
            previous = updated


@unittest.skipUnless(Path(FFMPEG).is_file(), "FFmpeg unavailable")
class HLSMediaTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="shaka-hls-tests-")
        cls.root = Path(cls.directory.name)
        cmd = [FFMPEG, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "8",
               "-c:v", "libx264", "-preset", "fast", "-profile:v", "main", "-g", "50", "-bf", "2", "-c:a", "aac",
               "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", str(cls.root / "clear.m3u8")]
        result = subprocess.run(cmd, capture_output=True, timeout=20)
        if result.returncode:
            raise RuntimeError(result.stderr.decode())
        result = subprocess.run([FFMPEG, "-v", "error", "-i", str(cls.root / "clear.m3u8"),
                                 "-c", "copy", str(cls.root / "source.mp4")], capture_output=True, timeout=15)
        if result.returncode:
            raise RuntimeError(result.stderr.decode())

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    async def make_session(self, name="clear.m3u8", keys=None):
        directory = tempfile.TemporaryDirectory(prefix="shaka-hls-output-")
        self.addCleanup(directory.cleanup)
        async def fetch(url, headers):
            from urllib.parse import urlsplit
            path = self.root / urlsplit(url).path.lstrip("/")
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                return 404, b"", url
            if headers.get("Range"):
                first, last = map(int, headers["Range"][6:].split("-"))
                return 206, data[first:last+1], url
            return 200, data, url
        origin = SimpleNamespace(_get=fetch, headers_for=lambda ch: {}, work_sem=asyncio.Semaphore(2))
        session = proxy.HLSSession(proxy.Channel("hls", "Fixture", "", "https://example.test/" + name,
                                                keys=keys or {}, is_dash=False, is_hls=True),
                                   {"hls_dir": directory.name, "ffmpeg": FFMPEG, "hls_window": 3}, origin)
        self.addAsyncCleanup(session.stop)
        await session.refresh()
        return session

    async def check_decodable(self, session):
        data = []
        continuity = proxy.TSContinuity()
        for t, _ in session.video.entries[:2]:
            path = await session.remux(t)
            data.append(continuity.rewrite(path.read_bytes()))
            self.assertFalse(list(session.hls_dir.glob(".tmp-*")))
        result = await asyncio.to_thread(subprocess.run,
            [FFMPEG, "-v", "error", "-xerror", "-i", "pipe:0", "-f", "null", "-"],
            input=b"".join(data), capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertFalse(result.stderr, result.stderr.decode())
        probe = await asyncio.to_thread(subprocess.run,
            [str(Path(FFMPEG).with_name("ffprobe")), "-v", "error", "-show_streams", "-show_packets", "-of", "json", "pipe:0"],
            input=b"".join(data), capture_output=True, timeout=15)
        report = json.loads(probe.stdout)
        streams = report["streams"]
        self.assertEqual({s["codec_type"] for s in streams}, {"audio", "video"})
        for stream in streams:
            packets = [p for p in report["packets"] if p["stream_index"] == stream["index"]]
            if stream["codec_type"] == "video":
                self.assertEqual(len(packets), 100)
            for previous, current in zip(packets, packets[1:]):
                self.assertGreater(float(current["dts_time"]), float(previous["dts_time"]))
                self.assertAlmostEqual(float(current["dts_time"]),
                    float(previous["dts_time"]) + float(previous["duration_time"]), delta=.001)

    async def test_clear_ts_and_idle_cleanup(self):
        session = await self.make_session()
        self.assertEqual(proxy.session_input_type(session), "HLS · CLEAR")
        await self.check_decodable(session)
        for t, _ in session.video.entries[2:]:
            await session.remux(t)
        self.assertLessEqual(len(list(session.hls_dir.glob("seg_*.ts"))), 3)
        await session.stop()
        self.assertFalse(list(session.hls_dir.iterdir()))
        self.assertFalse(session.hls_segments)
        self.assertFalse(session.hls_audio)

    async def test_aes128_key_rotation_and_implicit_iv(self):
        original = hls.parse_media((self.root / "clear.m3u8").read_bytes(), "https://example.test/clear.m3u8")
        lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:100"]
        for i, seg in enumerate(original):
            key = bytes([40+i]) * 16
            (self.root / f"rotate{i}.key").write_bytes(key)
            raw = (self.root / Path(seg.resource.url).name).read_bytes()
            cipher = AES.new(key, AES.MODE_CBC, (100+i).to_bytes(16, "big")).encrypt(pad(raw, 16))
            (self.root / f"rotate{i}.ts").write_bytes(cipher)
            lines += [f'#EXT-X-KEY:METHOD=AES-128,URI="rotate{i}.key"', "#EXTINF:2,", f"rotate{i}.ts"]
        (self.root / "rotate.m3u8").write_text("\n".join(lines) + "\n#EXT-X-ENDLIST\n")
        session = await self.make_session("rotate.m3u8")
        self.assertEqual(proxy.session_input_type(session), "HLS · DRM")
        await self.check_decodable(session)

    async def test_fmp4_init_map(self):
        result = await asyncio.to_thread(subprocess.run,
            [FFMPEG, "-v", "error", "-i", str(self.root / "source.mp4"), "-c", "copy",
             "-f", "hls", "-hls_segment_type", "fmp4", "-hls_time", "2", "-hls_list_size", "0",
             str(self.root / "fmp4.m3u8")], capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        await self.check_decodable(await self.make_session("fmp4.m3u8"))

    async def test_sample_aes_separate_audio_with_supplied_skd_key(self):
        if not PACKAGER.is_file():
            self.skipTest("Shaka Packager unavailable")
        descriptor = base64.b64encode(json.dumps({"KeyId": KID, "IV": base64.b64encode(bytes.fromhex(IV)).decode()}).encode()).decode()
        cmd = [str(PACKAGER),
               f'in={self.root / "source.mp4"},stream=video,segment_template={self.root}/sample-v-$Number$.ts,playlist_name=sample-v.m3u8',
               f'in={self.root / "source.mp4"},stream=audio,segment_template={self.root}/sample-a-$Number$.ts,playlist_name=sample-a.m3u8,hls_group_id=audio,hls_name=Spanish,language=spa',
               "--enable_raw_key_encryption", "--keys", f"key_id={KID}:key={KEY}",
               "--iv", IV, "--clear_lead", "0", "--protection_scheme", "cbcs",
               "--hls_key_uri", "skd://" + descriptor, "--protection_systems", "FairPlay",
               "--segment_duration", "2", "--hls_master_playlist_output", str(self.root / "sample.m3u8")]
        result = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, "fixture encryption failed")
        session = await self.make_session("sample.m3u8", {KID: KEY})
        self.assertEqual(len(session.audios), 1)
        self.assertEqual(proxy.session_encryption(session), "DRM · SAMPLE-AES")
        await self.check_decodable(session)

    async def test_bad_key_cleans_temporary_media_and_keys(self):
        # Generated clear media is enough to test the failure cleanup path.
        original = (self.root / "clear.m3u8").read_text()
        text = original.replace("#EXTINF:", '#EXT-X-KEY:METHOD=AES-128,URI="missing.key"\n#EXTINF:')
        (self.root / "bad-key.m3u8").write_text(text)
        session = await self.make_session("bad-key.m3u8")
        with self.assertRaises(web.HTTPBadGateway):
            await session.remux(session.video.entries[0][0])
        self.assertFalse(list(session.hls_dir.glob(".tmp-*")))

    async def test_hls_aliases_use_same_session_and_idle_drop_cleans_state(self):
        session = await self.make_session()
        source = session.hls_dir.parent / "channels.m3u"
        source.write_text("#EXTM3U\n#EXTINF:-1,Fixture\nhttps://example.test/clear.m3u8\n")
        state = proxy.AppState({"source_m3u": str(source), "hls_dir": str(session.hls_dir.parent),
                                "default_ua": "test", "referer": "", "cpu_workers": 0})
        self.addAsyncCleanup(state.origin.close)
        first = await state.get_session("fixture")
        self.assertIsInstance(first, proxy.HLSSession)
        self.assertIs(await state.get_session(proxy.public_channel_id("fixture")), first)
        reference = weakref.ref(first)
        await state._drop("fixture")
        self.assertFalse(first.hls_dir.exists())
        del first
        self.assertIsNone(reference())
        self.assertFalse(state.sessions)

    async def test_network_redirect_base_and_signed_urls(self):
        received = []
        async def redirect(request):
            raise web.HTTPFound("/nested/list.m3u8?signature=manifest")
        async def manifest(request):
            return web.Response(text="#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nsegment.ts?signature=media\n")
        async def segment(request):
            received.append((request.query_string, request.headers.get("User-Agent")))
            return web.Response(body=(self.root / "clear0.ts").read_bytes())
        app = web.Application()
        app.router.add_get("/entry.m3u8", redirect)
        app.router.add_get("/nested/list.m3u8", manifest)
        app.router.add_get("/nested/segment.ts", segment)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        cfg = {"origin_transport": "aiohttp", "cpu_workers": 0, "cdn_token_enabled": False,
               "default_ua": "hls-fixture", "origin": "", "referer": "", "cdn_retries": 1}
        origin = proxy.DashOrigin(cfg, None)
        self.addAsyncCleanup(origin.close)
        session = await self.make_session()
        session.ch.url = str(server.make_url("/entry.m3u8"))
        session.origin = origin
        session.hls_streams.clear()
        session.mpd_at = 0
        await session.refresh()
        data = await session._hls_resource(next(iter(session.hls_segments.values())).resource)
        self.assertTrue(data)
        self.assertEqual(received, [("signature=media", "hls-fixture")])


if __name__ == "__main__":
    unittest.main()
