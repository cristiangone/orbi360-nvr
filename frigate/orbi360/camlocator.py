"""Camera network locator: follow cameras by MAC and spot new ones.

Cameras get their address from a DHCP server we do not control, so an IP in
config.yml can start pointing at another device. Every few minutes
(orbi360-camlocator.timer) this module scans the LAN with arp-scan and:

* learns the MAC behind each configured camera address, once the camera's own
  RTSP URL returns video there (or takes one set by hand with ``set``);
* when a known MAC shows up at a different address, rewrites that camera's
  URLs in config.yml and restarts go2rtc (and the NVR if the camera reads the
  device directly);
* reports devices with RTSP (554) or DVRIP (34567) that no camera uses yet.

Addresses answered by several MACs are never trusted: Xiongmai cameras keep
their factory address 192.168.1.10 as an alias, so every one of them answers
there. Findings are kept in /config/orbi360/camera-network.json and sent to
Telegram when alerts are enabled.

Usage::

    python3 -m frigate.orbi360.camlocator run [--dry-run]
    python3 -m frigate.orbi360.camlocator forget <camera> [...]
    python3 -m frigate.orbi360.camlocator set <camera> <mac>
"""

import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from ruamel.yaml import YAML

from frigate.const import CONFIG_DIR
from frigate.orbi360 import telegram

logger = logging.getLogger(__name__)

CONFIG_FILE = Path(CONFIG_DIR) / "config.yml"
STATE_FILE = Path(CONFIG_DIR) / "orbi360" / "camera-network.json"
LOCK_FILE = Path("/run/orbi360-camlocator.lock")
ENV_FILE = "/etc/orbi360-nvr.env"
FACTORY_IPS = {"192.168.1.10"}
# a MAC on this many addresses is a repeater translating the MACs behind it
BRIDGE_MIN_IPS = 3
RTSP_PORT = 554
# Xiongmai NETsurveillance (DVRIP): some iCSee cameras ship with RTSP off and
# only serve video here, read by go2rtc as dvrip://
DVRIP_PORT = 34567
MAX_EVENTS = 50

# Host of an RTSP/HTTP URL: preceded by "//" or "user:pass@", followed by ":" or "/"
URL_IP = re.compile(r"(?<=[/@])(\d{1,3}(?:\.\d{1,3}){3})(?=[:/])")
ARP_LINE = re.compile(
    r"^(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\s*(.*)$"
)
MAC_PATTERN = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")
DUP_SUFFIX = re.compile(r"\s*\(DUP: \d+\)\s*$")
LOCAL_HOSTS = {"127.0.0.1", "localhost"}
# MAC prefixes of virtual machines and containers (Proxmox, QEMU/KVM, Docker):
# never a camera, even when a guest holds an address the router also leased
VIRTUAL_OUIS = ("bc:24:11", "52:54:00", "02:42:")


def is_virtual(mac: str) -> bool:
    return mac.lower().startswith(VIRTUAL_OUIS)


def forget(state: dict, names: list[str]) -> list[str]:
    """Drop the learned MAC of these cameras so the next scan learns it again."""
    forgotten = []
    for name in names:
        rec = state["cameras"].get(name)
        if rec and rec.pop("mac", None):
            rec["status"] = "not_seen"
            forgotten.append(name)
    return forgotten


def ip_key(ip: str) -> tuple:
    return tuple(int(p) for p in ip.split("."))


def parse_arp_scan(text: str) -> list[tuple[str, str, str]]:
    """(ip, mac, vendor) for every reply line of arp-scan, duplicates included."""
    found = []
    for line in text.splitlines():
        match = ARP_LINE.match(line.strip())
        if not match:
            continue
        ip, mac, vendor = match.groups()
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        found.append((ip, mac.lower(), DUP_SUFFIX.sub("", vendor).strip()))
    return found


def scan_network() -> list[tuple[str, str, str]]:
    result = subprocess.run(
        ["arp-scan", "--localnet", "--retry=3"],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if result.returncode != 0 and not result.stdout:
        raise RuntimeError(result.stderr.strip() or "arp-scan failed")
    return parse_arp_scan(result.stdout)


def port_open(ip: str, port: int = RTSP_PORT, timeout: float = 3) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def video_port_open(ip: str) -> bool:
    """RTSP or DVRIP open: the device can serve camera video."""
    return port_open(ip, RTSP_PORT) or port_open(ip, DVRIP_PORT)


def _env_vars() -> dict[str, str]:
    """FRIGATE_* variables, also when run by hand outside the systemd units."""
    env = {}
    try:
        for line in Path(ENV_FILE).read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key.startswith("FRIGATE_"):
                env[key] = value
    except OSError:
        pass
    env.update({k: v for k, v in os.environ.items() if k.startswith("FRIGATE_")})
    return env


def _ffprobe() -> str | None:
    version = os.environ.get("DEFAULT_FFMPEG_VERSION", "")
    for path in (f"/usr/lib/ffmpeg/{version}/bin/ffprobe", shutil.which("ffprobe")):
        if path and os.access(path, os.X_OK):
            return path
    found = sorted(Path("/usr/lib/ffmpeg").glob("*/bin/ffprobe"))
    return str(found[-1]) if found else None


def stream_ok(url: str, timeout: int = 15) -> bool:
    """True when the camera URL from config.yml really serves video.

    A port 554 check is not enough: an Amazon device that got a camera's old
    lease answered on 554 too (2026-10-11). With the camera's credentials only
    the camera itself returns a video stream.
    """
    ffprobe = _ffprobe()
    if not ffprobe:
        return False
    for key, value in _env_vars().items():
        url = url.replace("{" + key + "}", value)
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-rtsp_transport",
                "tcp",
                "-timeout",
                "5000000",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "video" in result.stdout


def _base_name(stream: str) -> str:
    return stream[: -len("_sub")] if stream.endswith("_sub") else stream


def _urls(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [v for v in value if isinstance(v, str)]
    return []


def camera_hosts(cfg: dict) -> dict[str, set[str]]:
    """Device addresses used by each camera, from go2rtc streams and direct inputs.

    "entrada" and "entrada_sub" both belong to camera "entrada". Inputs that
    read the local go2rtc restream are ignored.
    """
    hosts: dict[str, set[str]] = {}
    streams = ((cfg.get("go2rtc") or {}).get("streams")) or {}
    for name, sources in streams.items():
        for url in _urls(sources):
            for ip in URL_IP.findall(url):
                if ip not in LOCAL_HOSTS:
                    hosts.setdefault(_base_name(str(name)), set()).add(ip)
    for name, cam in (cfg.get("cameras") or {}).items():
        inputs = ((cam or {}).get("ffmpeg") or {}).get("inputs") or []
        for inp in inputs:
            for ip in URL_IP.findall(str((inp or {}).get("path", ""))):
                if ip not in LOCAL_HOSTS:
                    hosts.setdefault(str(name), set()).add(ip)
    return hosts


def camera_urls(cfg: dict) -> dict[tuple[str, str], str]:
    """An RTSP URL per (camera, device address), main streams first."""
    urls: dict[tuple[str, str], str] = {}
    streams = ((cfg.get("go2rtc") or {}).get("streams")) or {}
    sources = sorted(streams.items(), key=lambda item: str(item[0]).endswith("_sub"))
    sources = [(_base_name(str(n)), u) for n, s in sources for u in _urls(s)]
    for name, cam in (cfg.get("cameras") or {}).items():
        for inp in ((cam or {}).get("ffmpeg") or {}).get("inputs") or []:
            sources.append((str(name), str((inp or {}).get("path", ""))))
    for name, url in sources:
        start = url.find("rtsp://")
        if start < 0:
            continue
        url = url[start:].split("#", 1)[0]  # drop go2rtc "ffmpeg:" prefix and options
        for ip in URL_IP.findall(url):
            if ip not in LOCAL_HOSTS:
                urls.setdefault((name, ip), url)
    return urls


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text())
            if isinstance(state, dict):
                state.setdefault("cameras", {})
                state.setdefault("discovered", {})
                state.setdefault("ignored", [])
                state.setdefault("bridged", [])
                state.setdefault("events", [])
                return state
        except ValueError:
            logger.warning("camera-network.json is corrupt, starting over")
    return {
        "cameras": {},
        "discovered": {},
        "ignored": [],
        "bridged": [],
        "events": [],
        "last_scan": None,
    }


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    tmp.replace(STATE_FILE)


def _event(state: dict, kind: str, text: str, now: int) -> None:
    state["events"] = ([{"time": now, "kind": kind, "text": text}] + state["events"])[
        :MAX_EVENTS
    ]


def _replace_ip(url: str, old: str, new: str) -> str:
    return re.sub(rf"(?<=[/@]){re.escape(old)}(?=[:/])", new, url)


def apply_moves(cfg, moves: dict[str, tuple[str, str]]) -> bool:
    """Rewrite the URLs of moved cameras in a round-trip loaded config.

    Returns True when a camera input reads the device directly, which needs an
    NVR restart; go2rtc streams only need go2rtc restarted.
    """
    direct = False
    streams = ((cfg.get("go2rtc") or {}).get("streams")) or {}
    for name in list(streams):
        base = _base_name(str(name))
        if base not in moves:
            continue
        old, new = moves[base]
        value = streams[name]
        if isinstance(value, str):
            streams[name] = _replace_ip(value, old, new)
        else:
            for i, url in enumerate(value):
                if isinstance(url, str):
                    value[i] = _replace_ip(url, old, new)
    for name, cam in (cfg.get("cameras") or {}).items():
        if name not in moves:
            continue
        old, new = moves[name]
        for inp in ((cam or {}).get("ffmpeg") or {}).get("inputs") or []:
            path = str(inp.get("path", ""))
            replaced = _replace_ip(path, old, new)
            if replaced != path:
                inp["path"] = replaced
                direct = True
    return direct


def _notify(text: str) -> None:
    try:
        settings = telegram.load()
        if settings.enabled:
            error = telegram.send(settings, text)
            if error:
                logger.warning("Telegram: %s", error)
    except Exception as e:  # never let an alert break the scan
        logger.warning("Telegram: %s", e)


def _systemctl(*args: str) -> None:
    if shutil.which("systemctl") and Path("/run/systemd/system").is_dir():
        subprocess.run(["systemctl", *args], capture_output=True, timeout=120)


def bridge_macs(by_mac: dict[str, set[str]]) -> set[str]:
    """MACs answering BRIDGE_MIN_IPS or more addresses: a Wi-Fi repeater that
    puts its own MAC on every device behind it (TP-Link .31 on 2026-10-13
    answered .31, .100, .102, .111 and the factory .10). Such a MAC tells
    nothing about which camera is which."""
    return {
        mac
        for mac, ips in by_mac.items()
        if not is_virtual(mac) and len(ips - FACTORY_IPS) >= BRIDGE_MIN_IPS
    }


def locate(
    state: dict,
    hosts: dict[str, set[str]],
    entries: list[tuple[str, str, str]],
    now: int,
    probe=video_port_open,
    verify=None,
) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Update state from one scan. Returns (camera moves, messages to send).

    probe(ip) tells whether a device serves camera video (RTSP or DVRIP);
    verify(camera, ip), when given, must also confirm it is that camera before
    its MAC is learned.
    """
    if verify is None:
        verify = lambda name, ip: probe(ip)  # noqa: E731
    by_ip: dict[str, set[str]] = {}
    by_mac: dict[str, set[str]] = {}
    vendors: dict[str, str] = {}
    for ip, mac, vendor in entries:
        by_ip.setdefault(ip, set()).add(mac)
        by_mac.setdefault(mac, set()).add(ip)
        if vendor:
            vendors[mac] = vendor

    # remembered across scans: a repeater may answer fewer addresses some time
    bridged = set(state.setdefault("bridged", [])) | bridge_macs(by_mac)
    state["bridged"] = sorted(bridged)

    def own_ips(mac: str) -> list[str]:
        """Addresses only this MAC answers, factory alias excluded."""
        return sorted(
            (
                ip
                for ip in by_mac.get(mac, ())
                if ip not in FACTORY_IPS and len(by_ip[ip]) == 1
            ),
            key=ip_key,
        )

    moves: dict[str, tuple[str, str]] = {}
    messages: list[str] = []
    cameras = state["cameras"]
    for name in list(cameras):
        if name not in hosts:
            del cameras[name]

    for name, ips in sorted(hosts.items()):
        rec = cameras.setdefault(name, {})
        current = sorted(ips, key=ip_key)[0] if len(ips) == 1 else None
        rec["ip"] = current or ", ".join(sorted(ips, key=ip_key))
        mac = rec.get("mac")
        if mac and (is_virtual(mac) or mac in bridged):
            # a Proxmox guest sharing the address or a repeater's MAC, learned
            # by an older version: it would move the camera to the wrong device
            del rec["mac"]
            mac = None
        current_macs = by_ip.get(current or "", set())
        # Learn the MAC only from an address a single, non-virtual device answers
        # and that serves video: a VM or another gadget may hold the camera's old IP
        if (
            not mac
            and current
            and current not in FACTORY_IPS
            and len(current_macs) == 1
            and not is_virtual(next(iter(current_macs)))
            and next(iter(current_macs)) not in bridged
            and probe(current)
            and verify(name, current)
        ):
            mac = next(iter(current_macs))
            rec["mac"] = mac
        if not mac:
            if current in FACTORY_IPS:
                rec["status"] = "factory_ip"
            elif current_macs & bridged:
                rec["status"] = "bridged"
            elif len(current_macs) > 1:
                rec["status"] = "shared_ip"
            else:
                rec["status"] = "not_seen"
            continue
        rec["vendor"] = vendors.get(mac, rec.get("vendor", ""))
        if mac not in by_mac:
            rec["status"] = "not_seen"
            continue
        rec["last_seen"] = now
        own = own_ips(mac)
        if current and current in own:
            rec["status"] = "ok"
            continue
        # never move a camera to an address that does not serve video
        new = next((ip for ip in own if probe(ip)), None) if current else None
        if new:
            moves[name] = (current, new)
            rec["ip"] = new
            rec["status"] = "moved"
            rec["moved_at"] = now
            text = f"La cámara «{name}» cambió de IP: {current} → {new}. Orbi360 la actualizó solo."
            _event(state, "moved", text, now)
            messages.append(f"📷 Orbi360 NVR: {text}")
        else:
            rec["status"] = "shared_ip"

    # Devices with camera video that no camera uses yet
    known_macs = {rec.get("mac") for rec in cameras.values() if rec.get("mac")}
    # the factory alias is shared by every Xiongmai camera: it does not tell which
    used_ips = (set().union(*hosts.values()) if hosts else set()) - FACTORY_IPS
    ignored = set(state["ignored"])
    discovered = state["discovered"]

    def report(key: str, ip: str, mac: str, behind_repeater: bool) -> None:
        entry = discovered.get(key)
        if entry is None:
            entry = discovered[key] = {"first_seen": now}
            vendor = vendors.get(mac, "")
            where = " (detrás de un repetidor)" if behind_repeater else ""
            text = f"Cámara nueva detectada en {ip}{where} (MAC {mac}{', ' + vendor if vendor else ''})."
            _event(state, "new", text, now)
            messages.append(f"🆕 Orbi360 NVR: {text} Agrégala desde Ajustes.")
        entry.update({"ip": ip, "vendor": vendors.get(mac, ""), "last_seen": now})
        if behind_repeater:
            entry["bridged"] = True

    def not_new(key: str) -> bool:
        mac, _, ip = key.partition("@")
        if ip:  # one device behind a repeater
            return key in ignored or ip in used_ips
        return (
            mac in known_macs
            or mac in ignored
            or mac in bridged
            or is_virtual(mac)
            or bool(by_mac.get(mac, set()) & used_ips)
        )

    for mac, ips in by_mac.items():
        if mac in bridged:
            # each address behind the repeater can be a different camera
            for ip in sorted(ips - FACTORY_IPS, key=ip_key):
                key = f"{mac}@{ip}"
                if not not_new(key) and len(by_ip[ip]) == 1 and probe(ip):
                    report(key, ip, mac, True)
            continue
        if not_new(mac):
            continue
        own = own_ips(mac)
        ip = next((ip for ip in own if probe(ip)), None)
        if ip is None and ips & FACTORY_IPS:
            # Only Xiongmai cameras answer the factory alias: a camera even when
            # its own address is slow to open RTSP (2026-10-12, a camera at .37)
            ip = own[0] if own else sorted(ips & FACTORY_IPS)[0]
        if ip is None:
            continue
        report(mac, ip, mac, False)
    # also drops entries an older version reported for a camera already in use
    for key in list(discovered):
        if not_new(key):
            del discovered[key]

    state["last_scan"] = now
    return moves, messages


def _with_saved_state(change):
    """Apply change(state) to the saved state, under the same lock as a scan."""
    import fcntl

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state()
        result = change(state)
        save_state(state)
        return result


def forget_saved(names: list[str]) -> list[str]:
    return _with_saved_state(lambda state: forget(state, names))


def assign(state: dict, name: str, mac: str) -> None:
    """Set a camera's MAC by hand (from the label or the router), e.g. while it
    is off or shares its address with another device."""
    mac = mac.lower()
    if not MAC_PATTERN.match(mac) or is_virtual(mac):
        raise ValueError(f"MAC inválida: {mac}")
    for other, rec in state["cameras"].items():
        if other != name and rec.get("mac") == mac:
            rec.pop("mac")
            rec["status"] = "not_seen"
    rec = state["cameras"].setdefault(name, {})
    rec["mac"] = mac
    rec["status"] = "not_seen"  # the next scan confirms where it is
    state["discovered"].pop(mac, None)


def assign_saved(name: str, mac: str) -> None:
    _with_saved_state(lambda state: assign(state, name, mac))


def detect_path(cam: dict) -> str | None:
    for item in ((cam.get("ffmpeg") or {}).get("inputs")) or []:
        if "detect" in (item.get("roles") or []):
            return item.get("path")
    return None


def stream_size(url: str, timeout: int = 12) -> tuple[int, int] | None:
    """(width, height) of the video at url, or None when it serves no video now."""
    ffprobe = _ffprobe()
    if not ffprobe or not url:
        return None
    for key, value in _env_vars().items():
        url = url.replace("{" + key + "}", value)
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-rtsp_transport",
                "tcp",
                "-timeout",
                "5000000",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=p=0",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    parts = result.stdout.strip().split(",")
    if len(parts) == 2 and all(p.isdigit() and int(p) > 0 for p in parts):
        return int(parts[0]), int(parts[1])
    return None


def pin_detect_sizes(cfg: dict, size_of) -> list[str]:
    """Write the real detect size of cameras that leave it automatic.

    Frigate measures it on startup; a camera that is down then gets the default
    1280x720 and, once back, every frame has the wrong size ("Unable to read
    frames", 0 fps until a CT reboot clears /dev/shm; 2026-11-17 and 2026-12-06).
    size_of(cam) returns (width, height) or None while the camera is down.
    """
    pinned = []
    for name, cam in (cfg.get("cameras") or {}).items():
        detect = cam.get("detect") or {}
        if detect.get("width") and detect.get("height"):
            continue
        size = size_of(cam)
        if not size:
            continue
        if "detect" not in cam or cam["detect"] is None:
            cam["detect"] = {}
        cam["detect"]["width"], cam["detect"]["height"] = size
        pinned.append(f"{name} {size[0]}x{size[1]}")
    return pinned


def run(dry_run: bool = False) -> dict:
    """One scan: update state, fix moved cameras, notify. Serialized by a lock."""
    import fcntl  # Linux only; imported here so the logic stays testable elsewhere

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yaml = YAML()
        yaml.preserve_quotes = True
        yaml.indent(mapping=2, sequence=4, offset=2)  # same style as config.yml
        cfg = yaml.load(CONFIG_FILE.read_text()) or {}
        state = load_state()
        urls = camera_urls(cfg)

        def verify(name: str, ip: str) -> bool:
            url = urls.get((name, ip))
            return stream_ok(url) if url else True  # dvrip:// or other: port check only

        moves, messages = locate(
            state, camera_hosts(cfg), scan_network(), int(time.time()), verify=verify
        )
        # before the moves: they restart go2rtc, which serves the detect streams
        pinned = pin_detect_sizes(cfg, lambda cam: stream_size(detect_path(cam)))
        if (moves or pinned) and not dry_run:
            backup = CONFIG_FILE.with_name(f"config.yml.bak-locator-{int(time.time())}")
            shutil.copy(CONFIG_FILE, backup)
            direct = apply_moves(cfg, moves)
            tmp = CONFIG_FILE.with_suffix(".yml.tmp")
            with tmp.open("w") as f:
                yaml.dump(cfg, f)
            tmp.replace(CONFIG_FILE)
            if pinned:
                # takes effect on the next NVR start, no restart needed now
                logger.info("detect size pinned: %s", ", ".join(pinned))
        if moves and not dry_run:
            logger.info("cameras moved: %s (backup %s)", moves, backup.name)
            _systemctl("restart", "orbi360-go2rtc.service")
            if direct:
                _systemctl("restart", "orbi360-nvr.service")
        if not dry_run:
            save_state(state)
            for text in messages:
                _notify(text)
        return state


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(argv) >= 3 and argv[1] == "forget":
        done = forget_saved(argv[2:])
        print("MAC olvidada:", ", ".join(done) or "ninguna (sin MAC aprendida)")
        return 0
    if len(argv) == 4 and argv[1] == "set":
        try:
            assign_saved(argv[2], argv[3])
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        print(f"MAC asignada: {argv[2]} = {argv[3].lower()}")
        return 0
    if len(argv) < 2 or argv[1] != "run":
        print(
            "usage: python3 -m frigate.orbi360.camlocator run [--dry-run]\n"
            "       python3 -m frigate.orbi360.camlocator forget <camara> [...]\n"
            "       python3 -m frigate.orbi360.camlocator set <camara> <mac>",
            file=sys.stderr,
        )
        return 2
    state = run(dry_run="--dry-run" in argv)
    for name, rec in sorted(state["cameras"].items()):
        print(
            f"{name:20} {rec.get('ip', '?'):16} {rec.get('mac', '?'):18} {rec.get('status')}"
        )
    for mac, entry in state["discovered"].items():
        print(f"NUEVA {entry['ip']:16} {mac:18} {entry.get('vendor', '')}")
    return 0


if __name__ == "__main__":
    os.umask(0o022)
    sys.exit(main(sys.argv))
