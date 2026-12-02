import subprocess
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from app.discovery import (Rescan, ip_for_mac, ips_for_mac, normalize_mac, parse_arp, port_open,
                           relocate, resolve_cameras, sweep_local_network, valid_ip)

ARP = '''? (192.168.1.1) at 0:1:2:3:4:5 on en1 ifscope [ethernet]
? (192.168.1.202) at (incomplete) on en1 ifscope [ethernet]
? (192.168.1.178) at aa:bb:cc:dd:ee:01 on en1 ifscope [ethernet]
? (192.168.1.180) at c:70:43:ad:c0:b6 on en1 ifscope [ethernet]'''

MAC = 'aa:bb:cc:dd:ee:01'
OLD, NEW, OTHER = '192.0.2.11', '192.0.2.21', '192.0.2.31'


class DiscoveryTests(unittest.TestCase):
    def test_normalize_mac(self):
        for value, expected in [('AA:BB:CC:DD:EE:01', 'aa:bb:cc:dd:ee:01'),
                                 ('AA-BB-CC-DD-EE-01', 'aa:bb:cc:dd:ee:01'),
                                 ('0C:70:43:AD:C0:B6', '0c:70:43:ad:c0:b6'),
                                 ('00:01:02:0A:0F:00', '00:01:02:0a:0f:00'),
                                 ('c:0:1:a:b:ff', '0c:00:01:0a:0b:ff')]:
            with self.subTest(value=value):
                self.assertEqual(normalize_mac(value), expected)

    def test_invalid_mac(self):
        for value in ('74:GG:CE:DD:EE:01', 'aa:bb:cc:7c:98', '0aa:bb:cc:dd:ee:01',
                      'aa-bb:cc:dd:ee:01', '', None, 4, '1:2:3:4:5:6\n'):
            with self.subTest(value=value):
                self.assertIsNone(normalize_mac(value))

    def test_arp_parsing_and_matching(self):
        self.assertEqual(len(parse_arp(ARP)), 3)
        self.assertEqual(ip_for_mac('AA:BB:CC:DD:EE:01', ARP), '192.168.1.178')
        self.assertEqual(ip_for_mac('0C-70-43-AD-C0-B6', ARP), '192.168.1.180')
        self.assertIsNone(ip_for_mac('aa:bb:cc:dd:ee:ff', ARP))
        self.assertIsNone(ip_for_mac('invalid', ARP))
        self.assertEqual(ip_for_mac('c:70:43:ad:c0:b6', '? (192.168.1.181) at 0C:70:43:AD:C0:B6 on en1'), '192.168.1.181')
        self.assertEqual(parse_arp('? (999.1.1.1) at 1:2:3:4:5:6 on en1'), {})

    @patch('app.discovery.subprocess.run')
    def test_system_arp_and_empty_explicit_table(self, run):
        run.return_value = SimpleNamespace(stdout=ARP, returncode=0)
        self.assertEqual(ip_for_mac('aa:bb:cc:dd:ee:01'), '192.168.1.178')
        self.assertEqual(run.call_args.args[0], ['/usr/sbin/arp', '-an'])
        run.reset_mock()
        self.assertIsNone(ip_for_mac('aa:bb:cc:dd:ee:01', ''))
        run.assert_not_called()

    @patch('app.discovery.subprocess.run', side_effect=OSError)
    def test_arp_failure(self, run):
        self.assertIsNone(ip_for_mac('aa:bb:cc:dd:ee:01'))

    def test_ips_for_mac_keeps_distinct_valid_matches_in_table_order(self):
        arp = ARP + '''
? (192.168.1.178) at AA:BB:CC:DD:EE:1 on en0 ifscope [ethernet]
? (999.168.1.179) at aa:bb:cc:dd:ee:01 on en1 ifscope [ethernet]
? (192.168.1.177) at aa:bb:cc:dd:ee:01 on en1 ifscope [ethernet]
? (192.168.1.179) at aa:bb:cc:dd:ee:02 on en1 ifscope [ethernet]'''
        self.assertEqual(ips_for_mac('AA-BB-CC-DD-EE-01', arp), ['192.168.1.178', '192.168.1.177'])
        self.assertEqual(ip_for_mac(MAC, arp), '192.168.1.178')

    @patch('app.discovery.subprocess.run')
    def test_ips_for_mac_uses_the_same_bounded_arp_lookup(self, run):
        for mac, arp in (('invalid', None), (MAC, '')):
            self.assertEqual(ips_for_mac(mac, arp), [])
        run.assert_not_called()
        run.return_value = SimpleNamespace(stdout=ARP, returncode=0)
        self.assertEqual(ips_for_mac(MAC), ['192.168.1.178'])
        run.assert_called_once_with(['/usr/sbin/arp', '-an'], capture_output=True,
                                    text=True, timeout=2, check=False)
        run.return_value.returncode = 1
        self.assertEqual(ips_for_mac(MAC), [])
        for failure in (OSError(), subprocess.TimeoutExpired('arp', 2)):
            run.side_effect = failure
            self.assertEqual(ips_for_mac(MAC), [])

    @patch('app.discovery.socket.create_connection')
    def test_port_open_only_connects_and_closes(self, connect):
        self.assertFalse(port_open('invalid', 19443))
        connect.assert_not_called()
        self.assertTrue(port_open(OLD, 19443))
        connect.assert_called_once_with((OLD, 19443), timeout=1.0)
        self.assertEqual(connect.return_value.mock_calls, [call.__enter__(), call.__exit__(None, None, None)])
        for failure in (OSError(), TimeoutError()):
            connect.side_effect = failure
            self.assertFalse(port_open(OLD, 19443))

    def test_sweep_is_one_parallel_bounded_pass(self):
        child = Mock()
        child.poll.return_value = 0
        answers = [SimpleNamespace(stdout=' interface: en7\n', returncode=0),
                   SimpleNamespace(stdout='192.0.2.44\n', returncode=0)]
        with patch('app.discovery.subprocess.run', side_effect=answers) as run, \
                patch('app.discovery.subprocess.Popen', return_value=child) as popen, \
                patch('app.discovery.time.monotonic', return_value=0):
            sweep_local_network()
        self.assertEqual(run.call_args_list[0].args[0], ['/sbin/route', '-n', 'get', 'default'])
        self.assertEqual(run.call_args_list[1].args[0], ['/usr/sbin/ipconfig', 'getifaddr', 'en7'])
        self.assertEqual(popen.call_count, 254)
        self.assertEqual(popen.call_args_list[-1].args[0], ['/sbin/ping', '-c', '1', '-t', '1', '192.0.2.254'])
        self.assertTrue(all('shell' not in call.kwargs for call in popen.call_args_list))

    def test_sweep_deadline_kills_children(self):
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = subprocess.TimeoutExpired('ping', 0)
        with patch('app.discovery.subprocess.run', side_effect=[
                SimpleNamespace(stdout='interface: en0\n', returncode=0),
                SimpleNamespace(stdout='192.0.2.44', returncode=0)]), \
                patch('app.discovery.subprocess.Popen', return_value=child) as popen, \
                patch('app.discovery.time.monotonic', side_effect=range(1000)):
            sweep_local_network()
        self.assertLess(popen.call_count, 254)
        self.assertTrue(child.kill.called)

    def test_resolve_retries_only_missing(self):
        cameras = [{'id': 'cam1', 'mac': 'a'}, {'id': 'cam2', 'mac': 'b'}]
        lookup = Mock(side_effect=['192.0.2.1', None, '192.0.2.2'])
        sweep = Mock()
        resolved = resolve_cameras(cameras, lookup, sweep)
        self.assertEqual([camera['ip'] for camera in resolved], ['192.0.2.1', '192.0.2.2'])
        self.assertEqual([call.args[0] for call in lookup.call_args_list], ['a', 'b', 'b'])
        sweep.assert_called_once_with()
        self.assertNotIn('ip', cameras[0])

    def test_invalid_ip(self):
        for value in (None, 42, '127.0.0.1;touch x', '999.0.0.1', '::1'):
            self.assertIsNone(valid_ip(value))


class RescanTests(unittest.TestCase):
    def test_intervals_are_measured_from_the_start_and_can_be_reset(self):
        now = 0

        def sweep():
            nonlocal now
            now += 10

        rescan = Rescan(sweep, clock=lambda: now)
        self.assertTrue(rescan())
        for delay in (120, 300, 900, 900):
            now += delay - 11
            self.assertFalse(rescan())
            now += 1
            self.assertTrue(rescan())
        now += 100
        rescan.reset()
        now += 9
        self.assertFalse(rescan())
        now += 1
        self.assertTrue(rescan())

    def test_concurrent_sweep_is_refused_even_after_the_wait_has_elapsed(self):
        now = 0
        entered, release = threading.Event(), threading.Event()

        def sweep():
            entered.set()
            release.wait(2)

        rescan = Rescan(Mock(side_effect=sweep), clock=lambda: now)
        first, second = [], []
        worker = threading.Thread(target=lambda: first.append(rescan()), daemon=True)
        contender = threading.Thread(target=lambda: second.append(rescan()), daemon=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            now = 120
            contender.start()
            contender.join(1)
            self.assertEqual(second, [False])
        finally:
            release.set()
            worker.join(1)
        self.assertEqual(first, [True])

    def test_raising_sweep_still_starts_the_wait(self):
        now = 0
        sweep = Mock(side_effect=RuntimeError)
        rescan = Rescan(sweep, clock=lambda: now)
        self.assertTrue(rescan())
        now = 119
        self.assertFalse(rescan())
        sweep.assert_called_once_with()
        now = 120
        self.assertTrue(rescan())
        self.assertEqual(sweep.call_count, 2)


class RelocateTests(unittest.TestCase):
    def test_current_ip_is_verified_against_arp_after_the_probe(self):
        candidates = []

        def probe(ip):
            self.assertEqual(ip, OLD)
            candidates.append(ip)
            return True

        rescan = Mock()
        self.assertEqual(relocate(MAC, OLD, probe, lambda mac: list(candidates), rescan), OLD)
        rescan.assert_not_called()

    def test_reachable_ip_owned_by_another_mac_is_replaced_in_table_order(self):
        lookup = Mock(return_value=[OTHER, NEW])
        probe = Mock(side_effect=lambda ip: ip != OTHER)
        rescan = Mock()
        self.assertEqual(relocate(MAC, OLD, probe, lookup, rescan), NEW)
        self.assertEqual(probe.call_args_list, [call(OLD), call(OTHER), call(NEW)])
        rescan.assert_not_called()

    def test_rescan_rechecks_arp_skips_the_old_ip_and_resets_on_find(self):
        lookup = Mock(side_effect=[[OLD], [OLD, NEW]])
        probe = Mock(side_effect=lambda ip: ip == NEW)
        rescan = Mock(return_value=True)
        self.assertEqual(relocate(MAC, OLD, probe, lookup, rescan), NEW)
        self.assertEqual(lookup.call_args_list, [call(MAC), call(MAC)])
        self.assertEqual(probe.call_args_list, [call(OLD), call(NEW)])
        self.assertEqual(rescan.mock_calls, [call(), call.reset()])

    def test_rescan_without_reset_can_find_a_previously_unknown_ip(self):
        lookup = Mock(side_effect=[[], [NEW]])
        probe = Mock(return_value=True)
        self.assertEqual(relocate(MAC, 'invalid', probe, lookup, lambda: True), NEW)
        probe.assert_called_once_with(NEW)

    def test_missing_addresses_return_none_and_only_a_run_rechecks_arp(self):
        for rescan, lookup_count in ((None, 1), (Mock(return_value=False), 1),
                                     (Mock(return_value=True), 2)):
            with self.subTest(rescan=rescan):
                lookup = Mock(return_value=[])
                self.assertIsNone(relocate(MAC, OLD, lambda ip: False, lookup, rescan))
                self.assertEqual(lookup.call_count, lookup_count)
                if rescan is not None:
                    rescan.assert_called_once_with()
                    rescan.reset.assert_not_called()
