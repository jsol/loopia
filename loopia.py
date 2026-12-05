"""loopia: keep Loopia DNS records pointing at this machine's public address.

    python3 /usr/lib/loopia/loopia.py [--dry-run] [--from OLD_ADDRESS] [--interface NAME]

Run by loopia.timer (loopia.service). Each run reads the machine's own public
addresses (IPv4 and, if it has one, IPv6) without asking any outside service
(from systemd-networkd over its Unix socket, else from the kernel's route
choice), and compares them with the ones saved by the last run. Only when an address
changed does it call Loopia's API, and then it moves every A (or AAAA) record
that still points at the old address to the new one. Records pointing
anywhere else are left alone. The new address is saved only after every
record was updated, so a failed run is retried by the next one.

The first run has nothing to compare with: it saves the current addresses
and changes nothing. To move records from an address the machine no longer
has, run it once with --from OLD_ADDRESS.

Credentials: the systemd credentials "username" and "password" (the Loopia
API user, made on Loopia's customer pages), read from $CREDENTIALS_DIRECTORY.
State: $STATE_DIRECTORY/addresses.json. With $EGRESS_SOCKET set, the API is
reached through that egress proxy socket, so the service can run with
PrivateNetwork=yes. Standard library only.
"""
import argparse
import http.client
import ipaddress
import json
import os
import socket
import sys
import time
import xmlrpc.client
from pathlib import Path

API_URL = "https://api.loopia.se/RPCSERV"
TIMEOUT = 30
# Loopia API status codes that mean failure (https://support.loopia.com/wiki/status/).
# Other failures arrive as XML-RPC faults (xmlrpc.client.Fault).
STATUS_ERRORS = {"AUTH_ERROR", "RATE_LIMITED", "BAD_INDATA", "UNKNOWN_ERROR",
                 "DOMAIN_OCCUPIED", "INSUFFICIENT_FUNDS"}

# systemd-networkd's varlink socket: it reports the addresses of every
# interface, and as a Unix socket it works even with PrivateNetwork=yes.
NETWORKD = "/run/systemd/netif/io.systemd.Network"
# Without networkd: connecting a UDP socket sends nothing, it only makes the
# kernel pick the source address it would use to reach that (any public)
# address. Needs the host's network, so not under PrivateNetwork=yes.
PROBES = {"A": (socket.AF_INET, "1.1.1.1"), "AAAA": (socket.AF_INET6, "2606:4700:4700::1111")}
# IFA_F_TEMPORARY | IFA_F_DEPRECATED | IFA_F_TENTATIVE: addresses not to publish.
SKIP_FLAGS = 0x01 | 0x20 | 0x40
# When there are several public addresses of a family: prefer the one the
# provider handed out.
SOURCE_RANK = {"DHCPv4": 0, "DHCPv6": 0, "static": 1, "NDisc": 2}

# Under systemd, a "<N>" prefix sets the journal priority of a line (3 = error,
# 4 = warning, 5 = notice), so errors are seen as errors (and by server-monitor).
IN_JOURNAL = "JOURNAL_STREAM" in os.environ


def log(msg, priority=6):
    prefix = f"<{priority}>" if IN_JOURNAL else ""
    print(prefix + msg, file=sys.stderr if priority <= 4 else sys.stdout, flush=True)


class Error(Exception):
    pass


# --- this machine ------------------------------------------------------------------

def varlink_call(path, method, parameters=None):
    """One varlink call (JSON messages ended by a NUL byte) over a Unix socket."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(10)
        s.connect(path)
        s.sendall(json.dumps({"method": method, "parameters": parameters or {}}).encode() + b"\0")
        buf = b""
        while not buf.endswith(b"\0"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    reply = json.loads(buf.rstrip(b"\0") or b"{}")
    if "error" in reply:
        raise Error(f"{method}: {reply['error']}")
    return reply.get("parameters", {})


def networkd_addresses(interface=None, path=NETWORKD):
    """Public addresses per record type from systemd-networkd, or None without networkd."""
    try:
        described = varlink_call(path, "io.systemd.Network.Describe")
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    except (OSError, ValueError) as e:
        raise Error(f"asking systemd-networkd for the addresses: {e}") from None
    candidates = {"A": [], "AAAA": []}
    for iface in described.get("Interfaces", []):
        if interface and iface.get("Name") != interface:
            continue
        for a in iface.get("Addresses", []):
            ip = ipaddress.ip_address(bytes(a["Address"]))
            if not ip.is_global or (a.get("Flags") or 0) & SKIP_FLAGS:
                continue
            rank = SOURCE_RANK.get(a.get("ConfigSource"), 3)
            candidates["A" if ip.version == 4 else "AAAA"].append((rank, ip))
    return {t: str(min(c)[1]) for t, c in candidates.items() if c}


def probe_address(family, probe):
    """The address this machine sends from to reach the internet, if public."""
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.connect((probe, 53))
            address = ipaddress.ip_address(s.getsockname()[0])
    except OSError:
        return None  # no route, e.g. no IPv6
    return str(address) if address.is_global else None


def current_addresses(interface=None):
    found = networkd_addresses(interface)
    if found is None:
        if interface:
            raise Error("--interface needs systemd-networkd (" + NETWORKD + ")")
        found = {t: probe_address(*probe) for t, probe in PROBES.items()}
        found = {t: a for t, a in found.items() if a}
    if "A" not in found:
        raise Error("this machine has no public IPv4 address (is it behind NAT?)")
    return found


# --- state ----------------------------------------------------------------------------

def state_file():
    return Path(os.environ.get("STATE_DIRECTORY", "/var/lib/loopia")) / "addresses.json"


def load_state(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except ValueError:
        log(f"{path} is not valid JSON; starting over", 4)
        return None


def save_state(path, addresses):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(addresses) + "\n")
    tmp.replace(path)


# --- Loopia ---------------------------------------------------------------------------

def credentials():
    d = os.environ.get("CREDENTIALS_DIRECTORY")
    if not d:
        raise Error("no $CREDENTIALS_DIRECTORY (run through loopia.service, "
                    "or set it to a directory holding 'username' and 'password')")
    try:
        return tuple((Path(d) / name).read_text().strip() for name in ("username", "password"))
    except OSError as e:
        raise Error(f"cannot read the credentials: {e}") from None


class EgressHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS through an egress proxy's Unix socket (CONNECT; TLS end to end),
    for a service without network of its own (PrivateNetwork=yes)."""

    def __init__(self, host, socket_path, timeout=TIMEOUT, context=None):
        name, _, port = host.partition(":")
        super().__init__("egress", timeout=timeout, context=context)  # never dialled
        self.set_tunnel(name, int(port or 443))
        self.socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock
        self._tunnel()
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._tunnel_host)


class EgressTransport(xmlrpc.client.SafeTransport):
    """xmlrpc's HTTPS transport, connecting through EgressHTTPSConnection."""

    def __init__(self, socket_path):
        super().__init__()
        self.socket_path = socket_path

    def make_connection(self, host):
        if self._connection and host == self._connection[0]:
            return self._connection[1]
        chost, self._extra_headers, _ = self.get_host_info(host)
        self._connection = host, EgressHTTPSConnection(chost, self.socket_path, context=self.context)
        return self._connection[1]


class Loopia:
    """The few API calls needed, with Loopia's error strings turned into errors."""

    # Loopia allows 60 calls a minute: one a second never runs into it.
    interval = 1.0

    def __init__(self, username, password, proxy=None, egress=None):
        """egress: an egress proxy's Unix socket to reach the API through."""
        self.auth = (username, password)
        if proxy is None:
            proxy = xmlrpc.client.ServerProxy(API_URL, transport=EgressTransport(egress) if egress else None)
        self.api = proxy
        self.last = None

    def _call(self, method, *args):
        if self.last is not None:
            time.sleep(max(0.0, self.last + self.interval - time.monotonic()))
        self.last = time.monotonic()
        try:
            result = getattr(self.api, method)(*self.auth, *args)
        except (OSError, xmlrpc.client.Error) as e:
            raise Error(f"Loopia API {method}: {e}") from None
        # Errors come back as a status string, alone or as the only item of a
        # list. Match the known codes: ["@"] is a valid list of subdomains.
        status = result[0] if isinstance(result, list) and len(result) == 1 else result
        if isinstance(status, str) and status in STATUS_ERRORS:
            raise Error(f"Loopia API {method}: {status}")
        if method.startswith("update") and result != "OK":
            raise Error(f"Loopia API {method}: {result!r}")
        return result

    def domains(self):
        return [d["domain"] for d in self._call("getDomains")]

    def subdomains(self, domain):
        return [str(s) for s in self._call("getSubdomains", domain)]

    def records(self, domain, subdomain):
        return self._call("getZoneRecords", domain, subdomain)

    def update(self, domain, subdomain, record):
        self._call("updateZoneRecord", domain, subdomain, record)


def name_of(domain, subdomain):
    return domain if subdomain == "@" else f"{subdomain}.{domain}"


def move_records(api, changes, dry_run=False):
    """Point every record of a changed type at its new address.

    changes: {"A": (old, new), ...}. Returns the number of records changed.
    """
    n = 0
    for domain in api.domains():
        for sub in api.subdomains(domain):
            for record in api.records(domain, sub):
                old_new = changes.get(record.get("type"))
                if not old_new or record.get("rdata") != old_new[0]:
                    continue
                old, new = old_new
                what = f"{name_of(domain, sub)} {record['type']} {old} -> {new}"
                if dry_run:
                    log("would update " + what)
                else:
                    api.update(domain, sub, dict(record, rdata=new))
                    log("updated " + what, 5)
                n += 1
    return n


# --- main -----------------------------------------------------------------------------

def run(args, api_factory=None):
    now = current_addresses(args.interface)
    path = state_file()
    saved = load_state(path)

    if args.old:
        rtype = "A" if ipaddress.ip_address(args.old).version == 4 else "AAAA"
        saved = dict(saved or now, **{rtype: args.old})
    elif saved is None:
        log("first run: saving " + ", ".join(now.values()) + "; nothing to change")
        if not args.dry_run:
            save_state(path, now)
        return 0

    changes = {t: (saved[t], a) for t, a in now.items() if saved.get(t) and saved[t] != a}
    if not changes:
        if not args.dry_run and saved != now:
            save_state(path, now)  # e.g. an IPv6 address appeared or went away
        return 0

    log("address changed: " + ", ".join(f"{old} -> {new}" for old, new in changes.values()), 5)
    api = (api_factory or (lambda: Loopia(*credentials(), egress=os.environ.get("EGRESS_SOCKET"))))()
    n = move_records(api, changes, dry_run=args.dry_run)
    if n == 0:
        log("no records pointed at the old address", 4)
    if not args.dry_run:
        save_state(path, now)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="Keep Loopia DNS records pointing at this machine.")
    p.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    p.add_argument("--from", dest="old", metavar="OLD_ADDRESS", type=ipaddress.ip_address,
                   help="move records from this address even if the last run did not see it")
    p.add_argument("--interface", default=os.environ.get("LOOPIA_INTERFACE") or None,
                   help="only use this interface's addresses (default: $LOOPIA_INTERFACE, or any)")
    args = p.parse_args(argv)
    if args.old:
        args.old = str(args.old)
    socket.setdefaulttimeout(TIMEOUT)
    try:
        return run(args)
    except Error as e:
        log(str(e), 3)
        return 1


if __name__ == "__main__":
    sys.exit(main())
