"""peer_identity: real loopback sockets return the owner SID; failures are closed (None)."""
import os
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import peer_identity as pi


def pair(family, host):
    server = socket.socket(family)
    server.bind((host, 0))
    server.listen()
    client = socket.create_connection(server.getsockname()[:2], timeout=4)
    accepted, _ = server.accept()
    return server, client, accepted


@unittest.skipUnless(os.name == 'nt', 'Windows only')
class PeerIdentityTests(unittest.TestCase):
    def sockets(self, family=socket.AF_INET, host='127.0.0.1'):
        try:
            made = pair(family, host)
        except OSError:
            self.skipTest('loopback %s unavailable' % host)
        for item in made:
            self.addCleanup(item.close)
        return made

    def test_real_loopback_ipv4_is_owner(self):
        _, client, accepted = self.sockets()
        self.assertRegex(pi.own_sid() or '', r'^S-1-')
        self.assertEqual(pi.peer_sid(accepted), pi.own_sid())
        self.assertTrue(pi.is_owner(accepted))
        self.assertEqual(pi.find_pid(pi._endpoint(accepted.getpeername()),
                                     pi._endpoint(accepted.getsockname())), os.getpid())

    def test_real_loopback_ipv6_is_owner(self):
        _, _, accepted = self.sockets(socket.AF_INET6, '::1')
        self.assertTrue(pi.is_owner(accepted))

    def test_inaccessible_process_is_not_owner(self):
        _, _, accepted = self.sockets()
        with patch.object(pi, '_open_process', return_value=None):
            self.assertIsNone(pi.peer_sid(accepted))
            self.assertFalse(pi.is_owner(accepted))

    def test_unreadable_token_is_not_owner(self):
        _, _, accepted = self.sockets()
        with patch.object(pi, '_token_sid', return_value=None):
            self.assertIsNone(pi.peer_sid(accepted))

    def test_pid_changed_after_open_is_not_owner(self):
        _, _, accepted = self.sockets()
        answers = iter([os.getpid(), 999999])
        with patch.object(pi, 'find_pid', side_effect=lambda *a: next(answers)):
            self.assertIsNone(pi.peer_sid(accepted))

    def test_missing_row_system_and_wsl_hosts_are_not_owner(self):
        _, _, accepted = self.sockets()
        with patch.object(pi, 'find_pid', return_value=None):
            self.assertIsNone(pi.peer_sid(accepted))
        with patch.object(pi, 'find_pid', return_value=4):
            self.assertIsNone(pi.peer_sid(accepted))
        for image in (r'C:\Windows\System32\vmmemWSL', r'C:\Program Files\WSL\wslrelay.exe',
                      r'C:\Program Files\WSL\wslservice.exe'):
            with patch.object(pi, '_image_name', return_value=image):
                self.assertIsNone(pi.peer_sid(accepted))
        with patch.object(pi, '_image_name', return_value=None):
            self.assertIsNone(pi.peer_sid(accepted))

    def test_non_loopback_and_broken_socket_are_not_owner(self):
        class Fake:
            def getpeername(self):
                return ('192.168.0.10', 5000)

            def getsockname(self):
                return ('127.0.0.1', 8765)
        self.assertIsNone(pi.peer_sid(Fake()))

        class Broken:
            def getpeername(self):
                raise OSError('closed')
        self.assertIsNone(pi.peer_sid(Broken()))
        self.assertFalse(pi.is_owner(Broken()))

    def test_tailscaled_only_as_local_system(self):
        _, _, accepted = self.sockets()
        self.assertFalse(pi.is_tailscaled(accepted))  # this test process is not tailscaled
        cases = {(r'C:\Program Files\Tailscale\tailscaled.exe', pi.LOCAL_SYSTEM): True,
                 (r'C:\Program Files\Tailscale\tailscaled.exe', pi.own_sid()): False,
                 (r'C:\tmp\tailscaled.exe.evil', pi.LOCAL_SYSTEM): False,
                 (r'C:\Windows\System32\svchost.exe', pi.LOCAL_SYSTEM): False}
        for found, expected in cases.items():
            with patch.object(pi, 'peer_process', return_value=found):
                self.assertIs(pi.is_tailscaled(accepted), expected, found)
        with patch.object(pi, 'peer_process', return_value=None):
            self.assertFalse(pi.is_tailscaled(accepted))

    def test_ipv4_mapped_address_is_normalized(self):
        self.assertEqual(pi._normal('::ffff:127.0.0.1'), pi._normal('127.0.0.1'))
        self.assertTrue(pi._normal('::1').is_loopback)


class NonWindowsTests(unittest.TestCase):
    def test_fail_closed_off_windows(self):
        with patch.object(pi.os, 'name', 'posix'):
            self.assertIsNone(pi.peer_sid(object()))
            self.assertIsNone(pi.own_sid())


if __name__ == '__main__':
    unittest.main()
