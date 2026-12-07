"""Tests for loopia.py, with a fake Loopia API and fake local addresses.

    python3 -m unittest discover -s tests -v
"""
import argparse
import io
import ipaddress
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import loopia  # noqa: E402

loopia.Loopia.interval = 0  # no pacing in tests

OLD, NEW = "203.0.113.10", "203.0.113.20"
OLD6, NEW6 = "2001:db8::10", "2001:db8::20"


class FakeAPI:
    """Loopia's XML-RPC methods over an in-memory zone."""

    def __init__(self, zones, fail=None):
        # zones: {domain: {subdomain: [record, ...]}}
        self.zones = zones
        self.fail = fail or {}
        self.updates = []

    def _check(self, method, user, password):
        if (user, password) != ("u", "p"):
            return ["AUTH_ERROR"]
        return self.fail.get(method)

    def getDomains(self, u, p):
        return self._check("getDomains", u, p) or [{"domain": d} for d in self.zones]

    def getSubdomains(self, u, p, domain):
        return self._check("getSubdomains", u, p) or list(self.zones[domain])

    def getZoneRecords(self, u, p, domain, sub):
        return self._check("getZoneRecords", u, p) or [dict(r) for r in self.zones[domain][sub]]

    def updateZoneRecord(self, u, p, domain, sub, record):
        err = self._check("updateZoneRecord", u, p)
        if err:
            return err[0]
        recs = self.zones[domain][sub]
        for i, r in enumerate(recs):
            if r["record_id"] == record["record_id"]:
                recs[i] = record
        self.updates.append((domain, sub, record["rdata"]))
        return "OK"


def rec(rid, rtype, rdata):
    return {"record_id": rid, "type": rtype, "rdata": rdata, "ttl": 3600, "priority": 0}


def zones():
    return {
        "example.se": {
            "@": [rec(1, "A", OLD), rec(2, "MX", "mail.example.se"), rec(3, "AAAA", OLD6)],
            "www": [rec(4, "A", OLD)],
            "elsewhere": [rec(5, "A", "198.51.100.7")],  # deliberately not this machine
        },
        "example.nu": {"@": [rec(6, "A", OLD)]},
    }


class LoopiaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "addresses.json"
        env = {"STATE_DIRECTORY": self.tmp.name}
        env.pop("JOURNAL_STREAM", None)
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addresses = {"A": NEW}
        patcher = mock.patch.object(loopia, "current_addresses", lambda interface=None: dict(self.addresses))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = FakeAPI(zones())

    def run_once(self, dry_run=False, old=None, api=None):
        args = argparse.Namespace(dry_run=dry_run, old=old, interface=None)
        out, err = io.StringIO(), io.StringIO()
        client = loopia.Loopia("u", "p", proxy=api or self.api)
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = loopia.run(args, api_factory=lambda: client)
            except loopia.Error as e:
                code, _ = 1, err.write(str(e))
        return code, out.getvalue() + err.getvalue()

    def save(self, addresses):
        self.state.write_text(json.dumps(addresses))

    def a_records(self):
        return {(d, s): [r["rdata"] for r in recs if r["type"] == "A"]
                for d, subs in self.api.zones.items() for s, recs in subs.items()}

    def test_first_run_saves_and_changes_nothing(self):
        code, out = self.run_once()
        self.assertEqual(code, 0)
        self.assertIn("first run", out)
        self.assertEqual(json.loads(self.state.read_text()), {"A": NEW})
        self.assertEqual(self.api.updates, [])

    def test_unchanged_address_does_not_call_the_api(self):
        self.save({"A": NEW})
        api = mock.Mock(side_effect=AssertionError("API called"))
        code, _ = self.run_once(api=api)
        self.assertEqual(code, 0)
        api.assert_not_called()

    def test_change_moves_only_records_on_the_old_address(self):
        self.save({"A": OLD})
        code, out = self.run_once()
        self.assertEqual(code, 0)
        self.assertEqual(sorted(self.api.updates), [
            ("example.nu", "@", NEW), ("example.se", "@", NEW), ("example.se", "www", NEW)])
        self.assertEqual(self.a_records()[("example.se", "elsewhere")], ["198.51.100.7"])
        self.assertIn(f"www.example.se A {OLD} -> {NEW}", out)
        self.assertEqual(json.loads(self.state.read_text()), {"A": NEW})

    def test_other_record_fields_are_kept(self):
        self.save({"A": OLD})
        self.run_once()
        r = self.api.zones["example.se"]["www"][0]
        self.assertEqual(r, rec(4, "A", NEW))

    def test_ipv6_changes_move_aaaa_records(self):
        self.addresses = {"A": OLD, "AAAA": NEW6}
        self.save({"A": OLD, "AAAA": OLD6})
        self.run_once()
        self.assertEqual(self.api.updates, [("example.se", "@", NEW6)])

    def test_dry_run_changes_nothing(self):
        self.save({"A": OLD})
        code, out = self.run_once(dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.api.updates, [])
        self.assertIn("would update", out)
        self.assertEqual(json.loads(self.state.read_text()), {"A": OLD})

    def test_from_moves_records_without_state(self):
        code, _ = self.run_once(old=OLD)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.api.updates), 3)

    def test_failed_update_keeps_the_old_state_so_the_next_run_retries(self):
        self.save({"A": OLD})
        broken = FakeAPI(self.api.zones, fail={"updateZoneRecord": ["RATE_LIMITED"]})
        code, out = self.run_once(api=broken)
        self.assertEqual(code, 1)
        self.assertIn("RATE_LIMITED", out)
        self.assertEqual(json.loads(self.state.read_text()), {"A": OLD})
        code, _ = self.run_once()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.api.updates), 3)

    def test_api_error_strings_become_errors(self):
        self.save({"A": OLD})
        client = loopia.Loopia("u", "wrong", proxy=self.api)
        with self.assertRaisesRegex(loopia.Error, "AUTH_ERROR"):
            loopia.move_records(client, {"A": (OLD, NEW)})

    def test_a_lone_at_subdomain_is_not_an_error(self):
        client = loopia.Loopia("u", "p", proxy=self.api)
        self.assertEqual(client.subdomains("example.nu"), ["@"])

    def test_unknown_update_answer_is_an_error(self):
        api = mock.Mock()
        api.updateZoneRecord.return_value = "SOMETHING_NEW"
        with self.assertRaisesRegex(loopia.Error, "SOMETHING_NEW"):
            loopia.Loopia("u", "p", proxy=api).update("example.se", "@", rec(1, "A", NEW))

    def test_journal_priority_prefix(self):
        out = io.StringIO()
        with mock.patch.object(loopia, "IN_JOURNAL", True), redirect_stderr(out):
            loopia.log("boom", 3)
        self.assertEqual(out.getvalue(), "<3>boom\n")

    def test_probe_address_ignores_private_addresses(self):
        sock = mock.MagicMock()
        sock.__enter__.return_value.getsockname.return_value = ("192.168.0.5", 1234)
        with mock.patch.object(loopia.socket, "socket", return_value=sock):
            self.assertIsNone(loopia.probe_address(loopia.socket.AF_INET, "1.1.1.1"))
        sock.__enter__.return_value.getsockname.return_value = ("217.208.186.53", 1234)
        with mock.patch.object(loopia.socket, "socket", return_value=sock):
            self.assertEqual(loopia.probe_address(loopia.socket.AF_INET, "1.1.1.1"), "217.208.186.53")


def describe_reply(*interfaces):
    """A networkd Describe reply: interfaces as (name, [(address, source, flags), ...])."""
    def addr(a, source, flags):
        ip = ipaddress.ip_address(a)
        return {"Family": 2 if ip.version == 4 else 10, "Address": list(ip.packed),
                "ConfigSource": source, "Flags": flags}
    return {"Interfaces": [{"Name": n, "Addresses": [addr(*a) for a in addrs]} for n, addrs in interfaces]}


class UnixServer:
    """A one-thread Unix socket server answering each connection with handler(conn)."""

    def __init__(self, handler):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "s")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen()
        self.handler = handler
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                self.handler(conn)

    def close(self):
        self.sock.close()
        self.dir.cleanup()


def read_until(conn, end):
    buf = b""
    while not buf.endswith(end):
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


class NetworkdTest(unittest.TestCase):
    PUBLIC4, PUBLIC6 = "217.208.186.53", "2001:2040:c00f:15e::8:5bca"

    def serve(self, reply):
        def handler(conn):
            request = json.loads(read_until(conn, b"\0").rstrip(b"\0"))
            self.requests.append(request)
            conn.sendall(json.dumps(reply).encode() + b"\0")
        self.requests = []
        server = UnixServer(handler)
        self.addCleanup(server.close)
        return server.path

    def test_reads_public_addresses_over_varlink(self):
        path = self.serve({"parameters": describe_reply(
            ("lo", [("127.0.0.1", "foreign", 0), ("::1", "foreign", 0)]),
            ("enp3s0", [(self.PUBLIC4, "DHCPv4", 0), (self.PUBLIC6, "DHCPv6", 0),
                        ("fe80::1", "foreign", 0)]),
            ("enp4s0", [("192.168.0.1", "static", 0)]),
            ("docker0", [("172.17.0.1", "foreign", 0)]),
        )})
        self.assertEqual(loopia.networkd_addresses(path=path), {"A": self.PUBLIC4, "AAAA": self.PUBLIC6})
        self.assertEqual(self.requests, [{"method": "io.systemd.Network.Describe", "parameters": {}}])

    def test_skips_temporary_deprecated_and_tentative(self):
        path = self.serve({"parameters": describe_reply(("enp3s0", [
            (self.PUBLIC4, "DHCPv4", 0),
            ("2001:db9::1", "NDisc", 0x01),   # temporary (privacy address)
            ("2001:db9::2", "DHCPv6", 0x20),  # deprecated
            ("2001:db9::3", "DHCPv6", 0x40),  # tentative
        ]))})
        self.assertEqual(loopia.networkd_addresses(path=path), {"A": self.PUBLIC4})

    def test_prefers_the_provider_handed_out_address(self):
        path = self.serve({"parameters": describe_reply(
            ("enp3s0", [(self.PUBLIC4, "DHCPv4", 0), ("2001:db9::9", "NDisc", 0)]),
            ("enp4s0", [("2001:db9::1", "foreign", 0), (self.PUBLIC6, "DHCPv6", 0)]),
        )})
        self.assertEqual(loopia.networkd_addresses(path=path)["AAAA"], self.PUBLIC6)

    def test_interface_filter(self):
        path = self.serve({"parameters": describe_reply(
            ("enp3s0", [(self.PUBLIC4, "DHCPv4", 0)]),
            ("wg0", [("198.51.99.7", "static", 0)]),
        )})
        self.assertEqual(loopia.networkd_addresses("wg0", path=path), {"A": "198.51.99.7"})
        self.assertEqual(loopia.networkd_addresses("enp3s0", path=path), {"A": self.PUBLIC4})

    def test_varlink_error_is_an_error(self):
        path = self.serve({"error": "org.varlink.service.MethodNotFound", "parameters": {}})
        with self.assertRaisesRegex(loopia.Error, "MethodNotFound"):
            loopia.networkd_addresses(path=path)

    def test_no_networkd_means_none(self):
        self.assertIsNone(loopia.networkd_addresses(path="/nonexistent/io.systemd.Network"))

    def test_current_addresses_falls_back_to_the_probe(self):
        with mock.patch.object(loopia, "networkd_addresses", return_value=None), \
                mock.patch.object(loopia, "probe_address", side_effect=[self.PUBLIC4, None]):
            self.assertEqual(loopia.current_addresses(), {"A": self.PUBLIC4})

    def test_interface_without_networkd_is_an_error(self):
        with mock.patch.object(loopia, "networkd_addresses", return_value=None):
            with self.assertRaisesRegex(loopia.Error, "networkd"):
                loopia.current_addresses("enp3s0")

    def test_no_public_ipv4_is_an_error(self):
        with mock.patch.object(loopia, "networkd_addresses", return_value={"AAAA": self.PUBLIC6}):
            with self.assertRaisesRegex(loopia.Error, "no public IPv4"):
                loopia.current_addresses()


class EgressTest(unittest.TestCase):
    """The API through a (fake) egress proxy on a Unix socket."""

    def proxy(self, status):
        def handler(conn):
            self.requests.append(read_until(conn, b"\r\n\r\n").decode())
            reason = {403: "Forbidden", 502: "Bad Gateway"}[status]
            conn.sendall(f"HTTP/1.1 {status} {reason}\r\nContent-Length: 0\r\n\r\n".encode())
        self.requests = []
        server = UnixServer(handler)
        self.addCleanup(server.close)
        return server.path

    def test_api_calls_go_through_the_socket_as_connect(self):
        path = self.proxy(403)
        api = loopia.Loopia("u", "p", egress=path)
        with self.assertRaisesRegex(loopia.Error, "403"):
            api.domains()
        self.assertTrue(self.requests[0].startswith("CONNECT api.loopia.se:443 HTTP/1.1\r\n"), self.requests)

    def test_missing_socket_is_an_error(self):
        api = loopia.Loopia("u", "p", egress="/nonexistent/egress.sock")
        with self.assertRaisesRegex(loopia.Error, "getDomains"):
            api.domains()

    def test_without_egress_the_api_is_reached_directly(self):
        api = loopia.Loopia("u", "p")
        self.assertNotIsInstance(api.api._ServerProxy__transport, loopia.EgressTransport)


if __name__ == "__main__":
    unittest.main()
