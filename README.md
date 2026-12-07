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

Where the addresses come from:

- **systemd-networkd**, when it runs: its varlink socket
  (`/run/systemd/netif/io.systemd.Network`, method `Describe`) lists every
  interface's addresses. loopia takes the global ones that are not
  temporary, deprecated or tentative, and prefers what the provider handed
  out (DHCPv4/DHCPv6) over static or router-advertised ones. It is a Unix
  socket, so this works even when the service has no network of its own
  (`PrivateNetwork=yes`).
- **Otherwise the kernel's route choice**: a UDP socket "connected" to a
  public address (nothing is sent) tells which source address would be
  used. This needs the host's network.

`LOOPIA_INTERFACE=enp3s0` (or `--interface`) limits it to one interface;
that needs networkd.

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

## Without a network of its own (egress)

The packaged `loopia.service` has network access (`AF_INET`, `AF_INET6`,
`AF_UNIX`). It can run fully isolated instead, reaching only Loopia's API
through an [egress](https://github.com/jsol/egress) proxy socket: with
`EGRESS_SOCKET` set, the API calls go to that Unix socket as `CONNECT
api.loopia.se:443`, with TLS end to end. With networkd giving the
addresses, nothing else needs the network. A drop-in,
`/etc/systemd/system/loopia.service.d/50-site.conf`:

```ini
[Unit]
Wants=egress@loopia.socket
After=egress@loopia.socket

[Service]
PrivateNetwork=yes
RestrictAddressFamilies=
RestrictAddressFamilies=AF_UNIX
Environment=EGRESS_SOCKET=/run/egress/loopia.sock
Environment=LOOPIA_INTERFACE=enp3s0
```

and egress's `/etc/egress/loopia.conf`:

```
unit loopia.service
allow api.loopia.se
```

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
