"""Advertised signaling address follows the Blender add-on rule (mocked interfaces and routes only)."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'Omniscient/lib'))
from stream.pairing import best_lan_ip, make_pairing_url
from stream.runtime import StreamRuntime
from stream.signaling_server import LocalSignalingServer

WIFI = ('en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n'
        '\tinet 192.168.1.179 netmask 0xffffff00 broadcast 192.168.1.255\n\tstatus: active\n')
WIRED = ('en7: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n'
         '\tinet 192.168.1.96 netmask 0xffffff00 broadcast 192.168.1.255\n\tstatus: active\n')
COMMON = ('lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384\n\tinet 127.0.0.1 netmask 0xff000000\n'
          'awdl0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n\tstatus: active\n'
          'llw0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n\tstatus: inactive\n'
          'en11: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n'
          '\tinet 169.254.220.121 netmask 0xffff0000 broadcast 169.254.255.255\n'
          'utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1400\n'
          '\tinet 172.20.13.239 --> 172.20.13.239 netmask 0xffffffff\n')
VPN = 'utun5: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380\n\tinet 10.5.0.2 --> 10.5.0.2 netmask 0xffffffff\n'


def pick(ifconfig, routed):
    commands, probes = [], []

    def command_output(args):
        commands.append(args[0])
        return ifconfig if args == ['ifconfig'] else ''

    def route_source(host):
        probes.append(host)
        return routed

    return best_lan_ip(command_output=command_output, route_source=route_source), commands, probes


class FakeServer:
    server_port = 8787

    def __init__(self, address, handler):
        self.address = address

    def serve_forever(self, poll_interval=0.5):
        return None

    def shutdown(self):
        return None

    def server_close(self):
        return None


class AdvertisedAddressTests(unittest.TestCase):
    def test_full_tunnel_vpn_default_route_advertises_wifi_not_tunnel(self):
        chosen, _commands, probes = pick(COMMON + WIFI + VPN, routed='10.5.0.2')
        self.assertEqual(chosen, '192.168.1.179')
        self.assertEqual(probes, ['8.8.8.8', '1.1.1.1', '192.168.0.1', '10.0.0.1'])

    def test_full_tunnel_vpn_with_wired_and_wifi_takes_first_lan_interface_by_name(self):
        # Blender's fallback when no probe routes through a LAN interface: sort by name (en0 < en7).
        self.assertEqual(pick(COMMON + WIRED + WIFI + VPN, routed='10.5.0.2')[0], '192.168.1.179')

    def test_wired_and_wifi_on_same_subnet_follow_the_default_route_interface(self):
        chosen, commands, probes = pick(COMMON + WIFI + WIRED, routed='192.168.1.96')
        self.assertEqual(chosen, '192.168.1.96')
        self.assertEqual((commands, probes), (['ifconfig'], ['8.8.8.8']))
        self.assertEqual(pick(COMMON + WIFI + WIRED, routed='192.168.1.179')[0], '192.168.1.179')

    def test_wifi_only(self):
        self.assertEqual(pick(COMMON + WIFI, routed='192.168.1.179')[0], '192.168.1.179')

    def _start(self, override, lan_ip):
        with tempfile.TemporaryDirectory() as temporary:
            broker = Path(temporary) / 'signaling_server.py'
            broker.write_text('class Handler:\n    pass\n')
            env = {key: value for key, value in os.environ.items() if key != 'OMNISCIENT_C4D_ADVERTISED_IP'}
            if override:
                env['OMNISCIENT_C4D_ADVERTISED_IP'] = override
            manager = LocalSignalingServer(preferred_port=0)
            with patch.dict(os.environ, env, clear=True), \
                    patch('stream.signaling_server.bundled_signaling', return_value=str(broker)), \
                    patch('stream.signaling_server.ThreadingHTTPServer', FakeServer), \
                    patch('stream.signaling_server.best_lan_ip', side_effect=lan_ip):
                try:
                    return manager.ensure_running()
                finally:
                    manager.stop()

    def _assert_follows(self, url, expected):
        self.assertEqual(url, 'http://{0}:8787'.format(expected))
        self.assertIn('signalingHost={0}&signalingPort=8787'.format(expected), make_pairing_url('c4d-test', url))
        runtime = SimpleNamespace(helper_process=SimpleNamespace(config=SimpleNamespace(env_overrides={})))
        StreamRuntime._apply_ice_allow_ip_hint(runtime, url)
        self.assertEqual(runtime.helper_process.config.env_overrides['OMNISCIENT_HELPER_ICE_ALLOW_IPS'], expected)

    def test_override_wins_and_pairing_url_and_allow_list_follow_it(self):
        url = self._start('192.168.1.96', AssertionError('override must win without probing interfaces'))
        self._assert_follows(url, '192.168.1.96')

    def test_pairing_url_and_allow_list_follow_the_chosen_address(self):
        self._assert_follows(self._start(None, lambda: '192.168.1.179'), '192.168.1.179')


if __name__ == '__main__':
    unittest.main()
