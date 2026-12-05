# loopia

Keeps [Loopia](https://www.loopia.se) DNS records pointing at the machine it
runs on, for a server whose public address can change (a home connection
with DHCP).

Every five minutes `loopia.timer` reads the machine's own public IPv4 and
IPv6 addresses, locally, without asking any outside service. Only when one
has changed since the last run does it call Loopia's API, and then it moves
every A (or AAAA) record in the account that pointed at the old address to
the new one. Records that point anywhere else are left alone.

It needs the public address on the machine itself (a server that is also
the router, or has the address on its interface). Behind NAT it says so
and fails.

## Install

From the apt repository (apt.fika.dev):

```sh
sudo apt install loopia
```

Create an API user on Loopia's customer pages (Account settings →
LoopiaAPI) and allow it `getDomains`, `getSubdomains`, `getZoneRecords` and
`updateZoneRecord`. Give it to the service as two systemd credentials:

```sh
sudo install -d -m 0700 /etc/loopia
sudo install -m 0600 /dev/stdin /etc/loopia/username   # type it, then Ctrl-D
sudo install -m 0600 /dev/stdin /etc/loopia/password
sudo systemctl enable --now loopia.timer
```

The first run only remembers the current addresses. To move records from an
address the machine no longer has, check first, then run it for real:

```sh
sudo env CREDENTIALS_DIRECTORY=/etc/loopia python3 /usr/lib/loopia/loopia.py --from 203.0.113.10 --dry-run
sudo env CREDENTIALS_DIRECTORY=/etc/loopia python3 /usr/lib/loopia/loopia.py --from 203.0.113.10
```

## How it runs

- `loopia.service` is a oneshot as a dynamic user (`DynamicUser=yes`), with
  the credentials from `LoadCredential=` and its state (the last addresses)
  in `/var/lib/loopia/addresses.json`.
- The new address is saved only after every record was updated, so a failed
  run is simply retried five minutes later.
- API calls are paced at one per second (Loopia allows 60 a minute).
- Errors are logged at error priority in the journal and the service fails,
  so `OnFailure=` and journal-watching monitoring see them.

```sh
journalctl -u loopia.service
systemctl list-timers loopia.timer
```

## Development

Python 3, standard library only.

```sh
python3 -m unittest discover -s tests -v
~/git/github.com/jsol/deb-tools/build-deb.sh --lint   # the .deb, in dist/
```

Pushing a version tag (`1.0.0`) runs the tests, builds the package and
publishes it to the apt repository (`.github/workflows/deb.yml`,
[deb-tools](https://github.com/jsol/deb-tools)).
