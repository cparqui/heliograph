"""Default-deny networking for the container backend. Nothing on the host's firewall is touched.

A restricted sandbox sits on an internal Docker network, plus any listed networks. Docker would still let it reach
the host through each bridge's address (and the internet through a listed network), so a short-lived helper removes
the sandbox's default route and blackholes those addresses. The sandbox has no NET_ADMIN to undo that, and no
NET_RAW to send around it. Each listed host name gets a gateway container that forwards only the listed ports, and
the sandbox's /etc/hosts points the name at it. (Not a network alias: the gateway itself would then resolve the name
to itself.)
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import shlex
import socket

# Names that mean the machine running Docker.
THIS_HOST = ("host.local", "host.docker.internal")
_DOCKERFILE = "FROM alpine:3.20\nRUN apk add --no-cache socat\n"
LABEL = "heliograph.sandbox"
GATEWAY_LABEL = "heliograph.gateway"
# The sandbox container's own options. 127.0.0.1 as upstream DNS: names on its networks resolve, nothing else is
# forwarded (which would be a way out).
RUN_OPTIONS = ["--dns", "127.0.0.1", "--cap-drop", "NET_RAW", "--sysctl", "net.ipv6.conf.all.disable_ipv6=1"]


def restricted(profile) -> bool:
    return bool(profile.docker or profile.hosts or profile.build_hosts)


def network_name(instance) -> str:
    return f"{instance.container}-net"


def image(backend) -> str:
    tag = f"heliograph-gateway:{hashlib.sha256(_DOCKERFILE.encode()).hexdigest()[:16]}"
    if backend.runner(["docker", "image", "inspect", tag]).returncode != 0:
        backend._check(["docker", "build", "-t", tag, "-"], input=_DOCKERFILE.encode(), timeout=900)
    return tag


def inspect_networks(backend, names) -> list[dict]:
    """The listed networks must exist and be bridges (anything else could expose a whole LAN)."""
    out = []
    for name in names:
        p = backend.runner(["docker", "network", "inspect", name])
        if p.returncode != 0:
            raise backend.error(f"network.docker: there is no Docker network {name!r}")
        info = json.loads(p.stdout)[0]
        if info["Driver"] != "bridge":
            raise backend.error(f"network.docker: {name!r} uses the {info['Driver']} driver; only bridge is supported")
        out.append(info)
    return out


def _bridge_addresses(info: dict) -> list[str]:
    out = []
    for c in info["IPAM"]["Config"] or []:
        subnet = ipaddress.ip_network(c["Subnet"], strict=False)
        if subnet.version == 4:
            out.append((c.get("Gateway") or str(subnet.network_address + 1)).split("/")[0])
    return out


def fence(backend, instance, networks) -> None:
    """Join the listed networks, then cut every way to the host and the outside."""
    for info in networks:
        backend._check(["docker", "network", "connect", info["Name"], instance.container])
    internal = inspect_networks(backend, [network_name(instance)])
    script = ["set -e", "while ip route del default 2>/dev/null; do :; done"]
    script += [f"ip route replace blackhole {a}/32" for info in (*internal, *networks) for a in _bridge_addresses(info)]
    script.append("! ip route | grep -q '^default'")  # last, so it is the script's status
    backend._check(["docker", "run", "--rm", "--network", f"container:{instance.container}", "--cap-add", "NET_ADMIN",
                    "--entrypoint", "sh", image(backend), "-c", "; ".join(script)], timeout=120)


def target(name: str) -> tuple[str, str | None]:
    """(what the gateway connects to, --add-host entry it needs) for a listed name."""
    this = ("host.docker.internal", "host.docker.internal:host-gateway")
    if name in THIS_HOST:
        return this
    try:
        found = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(name, None, socket.AF_INET)]
    except OSError:
        return name, None
    if all(a.is_loopback for a in found):
        return this
    # A name only this host knows (/etc/hosts, mDNS, split DNS) is pinned; public ones are looked up per connection.
    local = [a for a in found if a.is_private and not a.is_loopback]
    return name, f"{name}:{local[0]}" if local else None


def close(backend, instance) -> None:
    ids = backend.runner(["docker", "ps", "-aq", "--filter", f"label={GATEWAY_LABEL}={instance.name}"]).stdout.split()
    if ids:
        backend._check(["docker", "rm", "-f", *ids], timeout=120)


def open_(backend, instance, entries) -> None:
    """Replace the gateways with ones for `entries`, (name, port) pairs."""
    close(backend, instance)
    _point(backend, instance, [])
    ports: dict[str, list[int]] = {}
    for name, port in entries:
        ports.setdefault(name, []).append(port)
    if not ports:
        return
    img, net, addresses = image(backend), network_name(instance), []
    for i, (name, listed) in enumerate(ports.items()):
        to, add_host = target(name)
        gw = f"{instance.container}-gw{i}"
        script = "".join(f"socat TCP4-LISTEN:{p},fork,reuseaddr {shlex.quote(f'TCP4:{to}:{p}')} & " for p in listed)
        backend._check(["docker", "run", "-d", "--init", "--name", gw, "--label", f"{GATEWAY_LABEL}={instance.name}",
                        "--network", "bridge", *(["--add-host", add_host] if add_host else []), "--cap-drop", "ALL",
                        "--cap-add", "NET_BIND_SERVICE", "--entrypoint", "sh", img, "-c",
                        f"{script}exec sleep {instance.lifetime}"])
        backend._check(["docker", "network", "connect", net, gw])
        address = f'{{{{(index .NetworkSettings.Networks "{net}").IPAddress}}}}'
        addresses.append((backend._check(["docker", "inspect", "-f", address, gw]).stdout.strip(), name))
        listening = " && ".join(f"netstat -ltn | grep -q ':{p} '" for p in listed)
        backend._check(["docker", "exec", gw, "sh", "-c",
                        f"for i in $(seq 50); do {listening} && exit 0; sleep 0.1; done; echo not listening >&2; exit 1"])
    _point(backend, instance, addresses)


def _point(backend, instance, addresses) -> None:
    """Replace our lines in the sandbox's /etc/hosts. The file is a mount, so it is rewritten in place."""
    script = ("keep=$(grep -v '# heliograph$' /etc/hosts); "
              '{ printf "%s\\n" "$keep"; for l; do echo "$l # heliograph"; done; } > /etc/hosts')
    backend._check(["docker", "exec", "-u", "root", instance.container, "sh", "-c", script, "sh",
                    *(f"{a} {n}" for a, n in addresses)])


def remove(backend, instance) -> None:
    """Remove gateways and the sandbox's own network. Listed networks are not ours and stay."""
    close(backend, instance)
    nets = backend.runner(["docker", "network", "ls", "-q", "--filter", f"label={LABEL}={instance.name}"]).stdout.split()
    if nets:
        backend._check(["docker", "network", "rm", *nets])
