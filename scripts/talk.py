"""Nextcloud Talk high-performance backend: settings, host addresses, rendered configs.

Layout on one VPS:

- Signaling (strukturag/nextcloud-spreed-signaling) runs on nextcloud-net behind
  Caddy at https://<nextcloud.domain>/standalone-signaling/. NATS runs inside it
  (nats://loopback, the upstream image's default): one signaling server needs no
  separate message broker.
- Janus runs on the host network. Browsers send media straight to the server
  over UDP ``janus.port_range``. No Docker port publishing (one proxy process per
  port) and no NAT in the media path. Its websocket API listens only on the
  nextcloud-net gateway address, which only containers on this host reach.
- eturnal (TURN and STUN) runs on the host network on ``turn.port`` (UDP and
  TCP) and relays on ``turn.relay_port_range``. People whose network blocks UDP
  to Janus relay through it. A relay ends on this same host, so calls also work
  while the Janus range is still closed in a cloud firewall (only less direct).
- An optional recording server (Firefox and ffmpeg) runs on nextcloud-net.

Nothing rendered here is secret: Janus needs no secret, and eturnal reads its
shared secret from the environment. The files are therefore world-readable, as
the containers run as their own users (Janus uid 1000, eturnal uid 9000).
"""

from __future__ import annotations

import ipaddress
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

SIGNALING_PATH = "/standalone-signaling/"
SIGNALING_CONTAINER = "nextcloud_talk_signaling"
SIGNALING_PORT = 8081
JANUS_CONTAINER = "nextcloud_talk_janus"
JANUS_WS_PORT = 8188
TURN_CONTAINER = "nextcloud_talk_turn"
RECORDING_CONTAINER = "nextcloud_talk_recording"
# Nextcloud's HTTP client refuses hostnames with "_", so it calls the recording
# server by this network alias.
RECORDING_ALIAS = "talk-recording"
RECORDING_PORT = 1234
RECORDING_URL = f"http://{RECORDING_ALIAS}:{RECORDING_PORT}"

DEFAULT_SIGNALING_IMAGE = ("docker.io/strukturag/nextcloud-spreed-signaling", "2.2.0")
# Nextcloud's AIO Talk image carries a minimal Janus build (videoroom plugin and
# websocket transport only), kept current with Talk. Only Janus runs from it.
DEFAULT_JANUS_IMAGE = ("ghcr.io/nextcloud-releases/aio-talk", "20261119_161514")
DEFAULT_TURN_IMAGE = ("ghcr.io/processone/eturnal", "1.12.3")
DEFAULT_RECORDING_IMAGE = ("ghcr.io/nextcloud-releases/aio-talk-recording", "20261119_161514")

DEFAULT_TURN_PORT = 3478
# Below Linux's ephemeral range (32768-60999), so Janus never races outgoing
# connections for a port.
DEFAULT_JANUS_PORTS = (20000, 29999)
# OpenComp's cloud firewalls already open this range.
DEFAULT_RELAY_PORTS = (49152, 49400)
DEFAULT_MAX_STREAM_BITRATE = 1_048_576
DEFAULT_MAX_SCREEN_BITRATE = 2_097_152

# Docker bridges and VM interfaces never carry media for people's browsers.
JANUS_IGNORED_INTERFACES = ("docker", "br-", "veth", "vmnet", "vboxnet", "virbr")
# Routing lookups only: connect() on a UDP socket sends nothing.
ROUTE_PROBES = {4: "192.0.2.1", 6: "2001:db8::1"}


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _block(config: dict, *path: str) -> dict:
    node: Any = config
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


def _image(block: dict, default: tuple[str, str]) -> str:
    return f"{block.get('image') or default[0]}:{block.get('tag') or default[1]}"


def parse_port_range(value: Any, default: tuple[int, int], name: str) -> tuple[int, int]:
    if value in (None, ""):
        return default
    text = str(value).strip()
    low, sep, high = text.partition("-")
    try:
        first, last = int(low), int(high if sep else low)
    except ValueError as exc:
        raise ValueError(f"{name} must look like 20000-29999, got {text!r}") from exc
    if not 1024 <= first < last <= 65535:
        raise ValueError(f"{name} must be a range of ports between 1024 and 65535, got {text!r}")
    return first, last


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def _address(value: Any, family: int, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        address = ipaddress.ip_address(text)
    except ValueError as exc:
        raise ValueError(f"{name} must be an IPv{family} address, got {text!r}") from exc
    if address.version != family:
        raise ValueError(f"{name} must be an IPv{family} address, got {text!r}")
    return str(address)


@dataclass(frozen=True)
class TalkSettings:
    enabled: bool
    domain: str
    signaling_image: str
    janus_image: str
    turn_image: str
    turn_port: int
    janus_ports: tuple[int, int]
    relay_ports: tuple[int, int]
    public_ipv4: str
    public_ipv6: str
    max_stream_bitrate: int
    max_screen_bitrate: int
    recording: bool
    recording_image: str

    @property
    def signaling_url(self) -> str:
        return f"wss://{self.domain}{SIGNALING_PATH}"

    @property
    def turn_server(self) -> str:
        return f"{self.domain}:{self.turn_port}"

    def firewall_ports(self) -> list[str]:
        """What must be open to the internet, for the summary and docs."""
        return [
            f"TCP+UDP {self.turn_port} (TURN/STUN)",
            f"UDP {self.janus_ports[0]}-{self.janus_ports[1]} (Janus media)",
            f"UDP {self.relay_ports[0]}-{self.relay_ports[1]} (TURN relays)",
        ]


def talk_settings(config: dict) -> TalkSettings:
    """Read the talk: block. Older keys (talk.turn_port) still work."""
    talk = _block(config, "talk")
    turn = _block(talk, "turn")
    janus = _block(talk, "janus")
    recording = _block(talk, "recording")
    domain = str(_block(config, "nextcloud").get("domain") or "").strip()
    turn_port = int(turn.get("port") or talk.get("turn_port") or DEFAULT_TURN_PORT)
    if not 1 <= turn_port <= 65535:
        raise ValueError("talk.turn.port must be a port number")
    janus_ports = parse_port_range(janus.get("port_range"), DEFAULT_JANUS_PORTS, "talk.janus.port_range")
    relay_ports = parse_port_range(turn.get("relay_port_range"), DEFAULT_RELAY_PORTS,
                                   "talk.turn.relay_port_range")
    if _overlaps(janus_ports, relay_ports):
        raise ValueError("talk.janus.port_range and talk.turn.relay_port_range must not overlap")
    for name, ports in (("talk.janus.port_range", janus_ports), ("talk.turn.relay_port_range", relay_ports)):
        if ports[0] <= turn_port <= ports[1]:
            raise ValueError(f"{name} must not contain the TURN port {turn_port}")
    return TalkSettings(
        enabled=_to_bool(talk.get("enabled", True)),
        domain=domain,
        signaling_image=_image(_block(talk, "signaling"), DEFAULT_SIGNALING_IMAGE),
        janus_image=_image(janus, DEFAULT_JANUS_IMAGE),
        turn_image=_image(turn, DEFAULT_TURN_IMAGE),
        turn_port=turn_port,
        janus_ports=janus_ports,
        relay_ports=relay_ports,
        public_ipv4=_address(talk.get("public_ipv4"), 4, "talk.public_ipv4"),
        public_ipv6=_address(talk.get("public_ipv6"), 6, "talk.public_ipv6"),
        max_stream_bitrate=int(talk.get("max_stream_bitrate") or DEFAULT_MAX_STREAM_BITRATE),
        max_screen_bitrate=int(talk.get("max_screen_bitrate") or DEFAULT_MAX_SCREEN_BITRATE),
        recording=_to_bool(recording.get("enabled", False)),
        recording_image=_image(recording, DEFAULT_RECORDING_IMAGE),
    )


# --- This host ---------------------------------------------------------------


def route_source(family: int) -> str:
    """The address this host sends from on its default route ('' when there is none)."""
    sock_family = socket.AF_INET if family == 4 else socket.AF_INET6
    try:
        with socket.socket(sock_family, socket.SOCK_DGRAM) as sock:
            sock.connect((ROUTE_PROBES[family], 9))
            return str(sock.getsockname()[0]).split("%", 1)[0]
    except OSError:
        return ""


def ipv6_available() -> bool:
    return Path("/proc/net/if_inet6").is_file()


def network_gateway(name: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """The IPv4 gateway (this host's address) of a Docker network, or ''."""
    result = run(
        ["docker", "network", "inspect", name, "--format",
         "{{range .IPAM.Config}}{{.Gateway}} {{end}}"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        return ""
    for value in (result.stdout or "").split():
        try:
            if ipaddress.ip_address(value).version == 4:
                return value
        except ValueError:
            continue
    return ""


def network_bridge(name: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """The Linux bridge interface behind a Docker network, or ''."""
    result = run(
        ["docker", "network", "inspect", name, "--format",
         '{{.Id}} {{index .Options "com.docker.network.bridge.name"}}'],
        capture_output=True, text=True, check=False,
    )
    parts = (result.stdout or "").split() if result.returncode == 0 else []
    if len(parts) > 1 and parts[1] != "<no":
        return parts[1]
    return f"br-{parts[0][:12]}" if parts else ""


def host_firewall_active(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> bool:
    try:
        result = run(["systemctl", "is-active", "--quiet", "ufw"], capture_output=True, check=False)
    except OSError:
        return False
    return result.returncode == 0


def ufw_commands(settings: TalkSettings, bridge: str, gateway: str) -> list[str]:
    """ufw rules for Talk: the public ports, and signaling reaching Janus's API."""
    low, high = settings.janus_ports
    relay_low, relay_high = settings.relay_ports
    commands = [
        f"sudo ufw allow {settings.turn_port}/tcp",
        f"sudo ufw allow {settings.turn_port}/udp",
        f"sudo ufw allow {low}:{high}/udp",
        f"sudo ufw allow {relay_low}:{relay_high}/udp",
    ]
    if bridge and gateway:
        commands.append(f"sudo ufw allow in on {bridge} to {gateway} port {JANUS_WS_PORT} proto tcp")
    return commands


def janus_unreachable_hint(settings: TalkSettings, gateway: str,
                           run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                           network: str = "nextcloud-net") -> str:
    """Explain why signaling cannot reach Janus, or '' when it can (or we cannot tell)."""
    probe = run(
        ["docker", "exec", SIGNALING_CONTAINER, "nc", "-z", "-w", "3", gateway, str(JANUS_WS_PORT)],
        capture_output=True, text=True, check=False,
    )
    if probe.returncode == 0:
        return ""
    bridge = network_bridge(network, run)
    rule = (f"sudo ufw allow in on {bridge} to {gateway} port {JANUS_WS_PORT} proto tcp"
            if host_firewall_active(run) else
            f"sudo iptables -I INPUT -i {bridge} -d {gateway} -p tcp --dport {JANUS_WS_PORT} -j ACCEPT")
    return (
        f"The Talk signaling server cannot reach Janus at {gateway}:{JANUS_WS_PORT}. Janus runs on "
        f"the host network, and a host firewall drops connections from containers to the host. "
        f"Allow it, then re-run apply:\n  {rule}"
    )


@dataclass(frozen=True)
class TalkHost:
    """Addresses Janus and eturnal announce, and where Janus serves its API."""

    ipv4: str               # announced IPv4 (public)
    ipv6: str               # announced IPv6, or ''
    local_ipv4: str         # IPv4 on the default route; differs from ipv4 behind 1:1 NAT
    gateway: str            # nextcloud-net gateway: Janus websocket address
    dual_stack: bool        # the host has IPv6 at all (listen on :: instead of 0.0.0.0)

    @property
    def nat_mapping(self) -> str:
        return self.ipv4 if self.ipv4 and self.local_ipv4 and self.ipv4 != self.local_ipv4 else ""

    @property
    def janus_url(self) -> str:
        return f"ws://{self.gateway}:{JANUS_WS_PORT}"


def detect_host(settings: TalkSettings, gateway: str) -> tuple[TalkHost, list[str]]:
    """Work out the addresses to announce. Returns the host and warnings."""
    notes: list[str] = []
    local4 = route_source(4)
    ipv4 = settings.public_ipv4 or local4
    if not ipv4:
        notes.append("Warning: Talk found no IPv4 default route; set talk.public_ipv4.")
    elif not settings.public_ipv4 and not ipaddress.ip_address(ipv4).is_global:
        notes.append(
            f"Warning: this server's IPv4 address {ipv4} is private. If it sits behind 1:1 NAT, "
            "set talk.public_ipv4 to its public address, or calls from outside will not connect."
        )
    ipv6 = settings.public_ipv6
    if not ipv6:
        local6 = route_source(6)
        if local6 and ipaddress.ip_address(local6).is_global:
            ipv6 = local6
    if not gateway:
        raise RuntimeError("Could not find the nextcloud-net gateway address for Janus.")
    return TalkHost(ipv4=ipv4, ipv6=ipv6, local_ipv4=local4, gateway=gateway,
                    dual_stack=ipv6_available()), notes


# --- Rendered configuration --------------------------------------------------


def janus_config(settings: TalkSettings, host: TalkHost) -> str:
    nat = [
        "\tnice_debug = false",
        "\tfull_trickle = true",
        "\tice_lite = false",
        "\tice_tcp = false",
        "\tignore_mdns = true",
        f'\tice_ignore_list = "{",".join(JANUS_IGNORED_INTERFACES)}"',
    ]
    if host.nat_mapping:
        # Behind 1:1 NAT: announce the public address in place of the local one.
        nat += [f'\tnat_1_1_mapping = "{host.nat_mapping}"', "\tkeep_private_host = false"]
    low, high = settings.janus_ports
    lines = [
        "# Generated by nextcloud-easy-deploy apply. Do not edit; re-run apply.",
        "general: {",
        '\tconfigs_folder = "/etc/easydeploy-janus"',
        '\tplugins_folder = "/usr/lib/janus/plugins"',
        '\ttransports_folder = "/usr/lib/janus/transports"',
        '\tevents_folder = "/usr/lib/janus/events"',
        '\tloggers_folder = "/usr/lib/janus/loggers"',
        "\tdebug_level = 3",
        '\tserver_name = "nextcloud-easy-deploy"',
        "\tsession_timeout = 60",
        "}",
        "certificates: {",
        "}",
        "media: {",
        f"\tipv6 = {'true' if host.ipv6 else 'false'}",
        "\tipv6_linklocal = false",
        f'\trtp_port_range = "{low}-{high}"',
        "\tdtls_mtu = 1200",
        "\tno_media_timer = 1",
        "\tslowlink_threshold = 4",
        "\ttwcc_period = 100",
        "\tnack_optimizations = false",
        "\tmin_nack_queue = 500",
        "}",
        "nat: {",
        *nat,
        "}",
        "plugins: {",
        "}",
        "transports: {",
        "}",
        "events: {",
        "\tbroadcast = false",
        "}",
        "loggers: {",
        "}",
    ]
    return "\n".join(lines) + "\n"


def janus_websockets_config(host: TalkHost) -> str:
    return (
        "# Generated by nextcloud-easy-deploy apply. Do not edit; re-run apply.\n"
        "# Janus runs on the host network. Its API answers only on the nextcloud-net\n"
        "# gateway address, so only containers on this server reach it.\n"
        "general: {\n"
        '\tjson = "compact"\n'
        "\tws = true\n"
        f"\tws_port = {JANUS_WS_PORT}\n"
        f'\tws_ip = "{host.gateway}"\n'
        "\twss = false\n"
        "}\n"
        "admin: {\n"
        "\tadmin_ws = false\n"
        "\tadmin_wss = false\n"
        "}\n"
    )


def janus_videoroom_config() -> str:
    # The signaling server creates and destroys rooms through the API.
    return (
        "# Generated by nextcloud-easy-deploy apply. Do not edit; re-run apply.\n"
        "general: {\n"
        "}\n"
    )


def eturnal_config(settings: TalkSettings, host: TalkHost) -> str:
    listen_ip = "::" if host.dual_stack else "0.0.0.0"
    lines = [
        "# Generated by nextcloud-easy-deploy apply. Do not edit; re-run apply.",
        "# The shared secret comes from ETURNAL_SECRET in the container environment.",
        "eturnal:",
        "  listen:",
        f'    - ip: "{listen_ip}"',
        f"      port: {settings.turn_port}",
        "      transport: udp",
        f'    - ip: "{listen_ip}"',
        f"      port: {settings.turn_port}",
        "      transport: tcp",
        f'  realm: "{settings.domain}"',
        f"  relay_min_port: {settings.relay_ports[0]}",
        f"  relay_max_port: {settings.relay_ports[1]}",
    ]
    if host.ipv4:
        lines.append(f'  relay_ipv4_addr: "{host.ipv4}"')
    if host.ipv6:
        lines.append(f'  relay_ipv6_addr: "{host.ipv6}"')
    lines += [
        "  # Never relay to loopback, private, link-local or Docker addresses.",
        "  blacklist_peers:",
        "    - recommended",
        "  log_dir: stdout",
        "  log_level: warning",
    ]
    return "\n".join(lines) + "\n"


def render(state_dir: Path, settings: TalkSettings, host: TalkHost) -> Path:
    """Write the Janus and eturnal configs. Returns the directory compose mounts."""
    root = state_dir / "talk"
    janus = root / "janus"
    janus.mkdir(parents=True, exist_ok=True)
    files = {
        janus / "janus.jcfg": janus_config(settings, host),
        janus / "janus.transport.websockets.jcfg": janus_websockets_config(host),
        janus / "janus.plugin.videoroom.jcfg": janus_videoroom_config(),
        root / "eturnal.yml": eturnal_config(settings, host),
    }
    for directory in (root, janus):
        directory.chmod(0o755)
    for path, text in files.items():
        path.write_text(text)
        path.chmod(0o644)
    return root
