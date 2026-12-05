"""loopia: keep Loopia DNS records pointing at this machine's public address.

    python3 /usr/lib/loopia/loopia.py [--dry-run] [--from OLD_ADDRESS]

Run by loopia.timer (loopia.service). Each run reads the machine's own public
addresses (IPv4 and, if it has one, IPv6) without asking any outside service,
and compares them with the ones saved by the last run. Only when an address
changed does it call Loopia's API, and then it moves every A (or AAAA) record
that still points at the old address to the new one. Records pointing
anywhere else are left alone. The new address is saved only after every
record was updated, so a failed run is retried by the next one.

The first run has nothing to compare with: it saves the current addresses
and changes nothing. To move records from an address the machine no longer
has, run it once with --from OLD_ADDRESS.

Credentials: the systemd credentials "username" and "password" (the Loopia
API user, made on Loopia's customer pages), read from $CREDENTIALS_DIRECTORY.
State: $STATE_DIRECTORY/addresses.json. Standard library only.
"""
import argparse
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

# Connecting a UDP socket sends nothing: it only makes the kernel pick the
# source address it would use to reach that (any public) address.
PROBES = {"A": (socket.AF_INET, "1.1.1.1"), "AAAA": (socket.AF_INET6, "2606:4700:4700::1111")}

# Under systemd, a "<N>" prefix sets the journal priority of a line (3 = error,
# 4 = warning, 5 = notice), so errors are seen as errors (and by server-monitor).
IN_JOURNAL = "JOURNAL_STREAM" in os.environ


def log(msg, priority=6):
    prefix = f"<{priority}>" if IN_JOURNAL else ""
    print(prefix + msg, file=sys.stderr if priority <= 4 else sys.stdout, flush=True)


class Error(Exception):
    pass


# --- this machine ------------------------------------------------------------------

def public_address(family, probe):
    """The address this machine sends from to reach the internet, if public."""
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.connect((probe, 53))
            address = ipaddress.ip_address(s.getsockname()[0])
    except OSError:
        return None  # no route, e.g. no IPv6
    return str(address) if address.is_global else None


def current_addresses():
    found = {rtype: public_address(*probe) for rtype, probe in PROBES.items()}
    found = {rtype: a for rtype, a in found.items() if a}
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


class Loopia:
    """The few API calls needed, with Loopia's error strings turned into errors."""

    # Loopia allows 60 calls a minute: one a second never runs into it.
    interval = 1.0

    def __init__(self, username, password, proxy=None):
        self.auth = (username, password)
        self.api = proxy or xmlrpc.client.ServerProxy(API_URL)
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
    now = current_addresses()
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
    api = (api_factory or (lambda: Loopia(*credentials())))()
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
