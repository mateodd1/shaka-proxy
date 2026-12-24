"""Pooled downloads under load, route preservation and channel failure isolation."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web

import proxy


class PooledOriginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.connections = set()
        self.paths = []

        async def handle(request):
            self.connections.add(request.transport)
            self.paths.append(request.raw_path)
            if request.path == '/redirect':
                return web.Response(status=302, headers={'Location': '/cdn/Manifest?token=a%2Fb'})
            await asyncio.sleep(.005)
            return web.Response(body=bytes(256))

        app = web.Application()
        app.router.add_get('/{path:.*}', handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        self.base = f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'
        self.origin = proxy.DashOrigin(
            dict(default_ua='fixture', origin='', referer='', cdn_retries=1,
                 origin_transport='aiohttp', origin_connections=8),
            SimpleNamespace(get=lambda: ''))

    async def asyncTearDown(self):
        await self.origin.close()
        await self.runner.cleanup()

    async def test_200_channels_share_bounded_persistent_connections(self):
        async def channel(index):
            ch = proxy.Channel(str(index), str(index), '', self.base + '/Manifest')
            for _ in range(2):
                self.assertEqual(await self.origin.fetch_mpd(ch), bytes(256))
            self.assertEqual(await self.origin.fetch_rel(ch, 'video.m4s'), bytes(256))

        with patch.object(proxy, 'run_cmd_out', side_effect=AssertionError('unexpected subprocess')):
            await asyncio.gather(*(channel(i) for i in range(200)))
        self.assertEqual(len(self.paths), 600)
        self.assertLessEqual(len(self.connections), 8)

    async def test_redirect_base_and_signed_paths_are_preserved(self):
        ch = proxy.Channel('c', 'C', '', self.base + '/redirect')
        await self.origin.fetch_mpd(ch)
        await self.origin.fetch_rel(ch, 'Fragments(video=1)?token=a%2Fb&x=%2f')
        self.assertEqual(self.paths[-1], '/cdn/Fragments(video=1)?token=a%2Fb&x=%2f')
        self.assertEqual(self.origin.cdn_base['c'], self.base + '/cdn/Manifest?token=a%2Fb')

    async def test_one_channel_failure_keeps_other_channels_pool_alive(self):
        await self.origin._http_hop(self.base + '/Manifest', {})
        session = self.origin.session
        self.origin.cdn_base['healthy'] = self.base + '/Manifest'
        with patch.object(self.origin, '_http_hop', side_effect=TimeoutError), self.assertLogs(proxy.log):
            for _ in range(8):
                with self.assertRaises(TimeoutError):
                    await self.origin._get(self.base + '/broken', {})
        self.assertIn('healthy', self.origin.cdn_base)
        self.assertEqual((await self.origin._get(self.base + '/healthy', {}))[0], 200)
        self.assertIs(self.origin.session, session)
        self.assertFalse(session.closed)

    async def test_separate_manifest_pool_does_not_change_media_routing(self):
        self.origin.cfg['manifest_proxy_url'] = self.base
        ch = proxy.Channel('c', 'C', '', 'http://fixture.invalid/live.mpd')
        await self.origin.fetch_mpd(ch)
        self.assertTrue(self.paths[-1].startswith('http://fixture.invalid/live.mpd?'))
        await self.origin.fetch_rel(ch, self.base + '/segment.m4s')
        self.assertEqual(self.paths[-1], '/segment.m4s')
        manifest, media = self.origin.manifest_session, self.origin.session
        self.assertIsNot(manifest, media)
        await self.origin.close()
        self.assertTrue(manifest.closed and media.closed)

    async def test_bound_dns_is_cached_and_wireguard_precedes_proxy(self):
        self.origin.cfg.update(egress_bind='127.0.0.1', egress_dns='192.0.2.53',
                               proxy_url='socks5://unreachable.invalid:1080')
        url = self.base.replace('127.0.0.1', 'origin.invalid') + '/Manifest'
        with patch.object(proxy, 'dns_query_a', return_value='127.0.0.1') as dns:
            await self.origin._http_hop(url, {})
            await self.origin._http_hop(url, {})
        dns.assert_called_once_with('origin.invalid', '192.0.2.53', '127.0.0.1')
