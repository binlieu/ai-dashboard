"""Acceptance tests for re-finding devices that moved to a new IP. Do not modify."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app.discovery import Rescan, relocate
from app.server import DashboardApplication
from app.store import CameraStore

MAC = 'aa:bb:cc:dd:ee:01'
OLD, NEW, OTHER = '192.0.2.11', '192.0.2.21', '192.0.2.31'


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class RescanAcceptance(unittest.TestCase):
    def test_interval_backs_off_and_resets(self):
        clock, sweep = Clock(), Mock()
        rescan = Rescan(sweep, clock=clock)
        self.assertTrue(rescan())                  # first call always runs
        clock.now += 119
        self.assertFalse(rescan())                 # 2 min not yet passed
        clock.now += 1
        self.assertTrue(rescan())                  # 2 min passed
        clock.now += 299
        self.assertFalse(rescan())                 # fruitless sweeps back off to 5 min
        clock.now += 1
        self.assertTrue(rescan())
        clock.now += 899
        self.assertFalse(rescan())                 # then 15 min
        clock.now += 1
        self.assertTrue(rescan())
        clock.now += 900
        self.assertTrue(rescan())                  # 15 min is the ceiling
        rescan.reset()
        clock.now += 120
        self.assertTrue(rescan())                  # a find resets to 2 min
        self.assertEqual(sweep.call_count, 6)

    def test_sweep_errors_are_swallowed(self):
        rescan = Rescan(Mock(side_effect=OSError), clock=Clock())
        self.assertTrue(rescan())


class RelocateAcceptance(unittest.TestCase):
    def test_working_device_keeps_its_ip_without_rescanning(self):
        rescan = Mock(return_value=True)
        found = relocate(MAC, OLD, reachable=lambda ip: True,
                         lookup_all=lambda mac: [OLD], rescan=rescan)
        self.assertEqual(found, OLD)
        rescan.assert_not_called()

    def test_moved_device_is_found_only_after_a_rescan(self):
        table = {'entries': []}
        rescan = Mock(side_effect=lambda: table.update(entries=[NEW]) or True)
        found = relocate(MAC, OLD, reachable=lambda ip: ip == NEW,
                         lookup_all=lambda mac: list(table['entries']), rescan=rescan)
        self.assertEqual(found, NEW)
        rescan.assert_called_once()

    def test_swapped_address_is_not_kept(self):
        # After a router restart the old IP answers, but it belongs to another device now.
        found = relocate(MAC, OLD, reachable=lambda ip: True,
                         lookup_all=lambda mac: [OTHER], rescan=Mock(return_value=False))
        self.assertEqual(found, OTHER)

    def test_nothing_found_returns_none(self):
        found = relocate(MAC, OLD, reachable=lambda ip: False,
                         lookup_all=lambda mac: [], rescan=Mock(return_value=True))
        self.assertIsNone(found)


class Bridge:
    def __init__(self):
        self.applied = []

    def apply(self, cameras):
        self.applied.append([dict(camera) for camera in cameras])


class RefreshAcceptance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CameraStore(Path(directory.name)/'data/cameras.json', {'CAMERA_MAC': MAC})
        self.bridge = Bridge()
        self.table = {'entries': [OLD]}
        self.up = {OLD}
        self.sweep = Mock(side_effect=lambda: self.table.update(entries=[NEW]))
        self.rescan = Rescan(self.sweep, clock=Clock())
        self.application = DashboardApplication(
            self.store, self.bridge, 'dummy@example.com', 'ZHVtbXk=',
            sweep=self.sweep, rescan=self.rescan,
            lookup_all=lambda mac: list(self.table['entries']),
            camera_reachable=lambda ip: ip in self.up,
            initial_cameras=[{'id': 'cam1', 'ip': OLD}])

    def ip(self):
        return self.application.camera_list()[0]['ip']

    def test_working_camera_never_changes_or_sweeps(self):
        for _ in range(3):
            self.application.refresh_once()
        self.assertEqual(self.ip(), OLD)
        self.assertEqual(self.bridge.applied, [])
        self.sweep.assert_not_called()

    def test_moved_camera_is_found_and_applied_once(self):
        self.table['entries'], self.up = [], {NEW}      # camera moved; Mac has not seen NEW yet
        self.application.refresh_once()
        self.assertEqual(self.ip(), NEW)
        self.assertEqual(len(self.bridge.applied), 1)
        self.assertEqual(self.bridge.applied[0][0]['ip'], NEW)
        self.application.refresh_once()
        self.assertEqual(len(self.bridge.applied), 1)
        self.assertEqual(self.sweep.call_count, 1)

    def test_camera_that_is_off_keeps_its_ip_and_sweeps_are_limited(self):
        self.sweep.side_effect = None
        self.table['entries'], self.up = [], set()
        for _ in range(5):
            self.application.refresh_once()
        self.assertEqual(self.ip(), OLD)
        self.assertEqual(self.bridge.applied, [])
        self.assertEqual(self.sweep.call_count, 1)


if __name__ == '__main__':
    unittest.main()
