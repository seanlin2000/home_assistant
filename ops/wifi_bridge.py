"""The Home Assistant VM's bridge to this Mac's Wi-Fi, and the fault that cuts the VM off from the Mac (design doc v2/10 §3.4).

UTM bridges the VM onto the home network through bridge100. Wi-Fi accepts frames only from the Mac's own hardware address, so the bridge's Wi-Fi
member runs MACNAT: the VM's frames leave with the Mac's address. Wi-Fi sends some frames back (broadcasts and multicast such as ARP, mDNS, and LLMNR),
still carrying the Mac's address. A bridge that learns addresses on its Wi-Fi member then records the Mac's own address as out on Wi-Fi, and sends
everything the VM addresses to the Mac (speech to text, the voice, the harness) out over the air, where it is lost. Turning learning off on that member
stops it, and the bridge then hands every frame it has no entry for to both the Mac and Wi-Fi. UTM builds the bridge again, with learning on, whenever
the VM starts, so the health check looks every run.
"""

import re
import subprocess
from typing import NamedTuple

from utils.network_utils import read_network_identity

BRIDGE = "bridge100"
IFCONFIG = "/sbin/ifconfig"
SUDO = "/usr/bin/sudo"
SUDOERS_SCRIPT = "scripts/wifi_bridge_sudoers.sh"
SUDO_REFUSED_MARKER = "a password is required"
COMMAND_TIMEOUT_SECONDS = 10
MAC_NAT_HEADING = "MAC NAT list:"
HARDWARE_ADDRESS = r"[0-9a-f]{1,2}(?::[0-9a-f]{1,2}){5}"
MEMBER_LINE = re.compile(r"^\s*member: (?P<interface>\S+) flags=\w+<(?P<flags>[^>]*)>", re.MULTILINE)
CACHE_LINE = re.compile(rf"^\s*(?P<address>{HARDWARE_ADDRESS}) Vlan\d+ (?P<interface>\S+) ", re.MULTILINE)
MAC_NAT_LINE = re.compile(rf"^\s*(?P<interface>\S+) \S+ (?P<address>{HARDWARE_ADDRESS}) \d+$", re.MULTILINE)


class BridgeReading(NamedTuple):
    """What the bridge holds for the Mac's Wi-Fi member."""

    learning: bool
    own_address: str | None  # the Mac's Wi-Fi address as the bridge's MAC NAT list holds it, written the way the sudoers rule names it
    own_address_cached: bool

    @property
    def needs_repair(self) -> bool:
        return self.learning or self.own_address_cached


def read_wifi_interface() -> str:
    """The interface that carries the default route, such as en1; empty when the Mac has none."""
    return read_network_identity("interface")


def read_bridge(interface: str) -> BridgeReading | None:
    """None when there is no bridge100 (the VM is stopped) or its member for this interface does not run MACNAT (an Ethernet bridge, which the
    fault cannot reach)."""
    result = subprocess.run([IFCONFIG, BRIDGE], capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS)
    return parse_bridge(result.stdout, interface) if result.returncode == 0 else None


def parse_bridge(ifconfig_output: str, interface: str) -> BridgeReading | None:
    """The Mac's address is read from the bridge, not from `ifconfig en1`: macOS shows a process launched from the project's Python the placeholder
    02:00:00:00:00:00 on an interface's ether line, but the bridge's own listing in full."""
    flags = member_flags(ifconfig_output, interface)
    if flags is None or "MACNAT" not in flags:
        return None
    own_address = mac_nat_address(ifconfig_output, interface)
    cached = {address_octets(match["address"]) for match in CACHE_LINE.finditer(ifconfig_output) if match["interface"] == interface}
    own_address_cached = own_address is not None and address_octets(own_address) in cached
    return BridgeReading(learning="LEARNING" in flags, own_address=own_address, own_address_cached=own_address_cached)


def member_flags(ifconfig_output: str, interface: str) -> list[str] | None:
    for match in MEMBER_LINE.finditer(ifconfig_output):
        if match["interface"] == interface:
            return match["flags"].split(",")
    return None


def mac_nat_address(ifconfig_output: str, interface: str) -> str | None:
    """The address the bridge translates the VM's frames to on this member, which is the Mac's own."""
    _, _, mac_nat_list = ifconfig_output.partition(MAC_NAT_HEADING)
    for match in MAC_NAT_LINE.finditer(mac_nat_list):
        if match["interface"] == interface:
            return written_address(address_octets(match["address"]))
    return None


def address_octets(address: str) -> tuple[int, ...]:
    """The bridge drops leading zeros (`ec:b5:fa:bc:9:41`) where an ether line keeps them, so addresses are compared as numbers."""
    return tuple(int(octet, 16) for octet in address.split(":"))


def written_address(octets: tuple[int, ...]) -> str:
    """Two lowercase digits an octet, as an ether line prints it and so as the sudoers rule names it."""
    return ":".join(f"{octet:02x}" for octet in octets)


def repair_commands(interface: str, reading: BridgeReading) -> list[list[str]]:
    """Learning goes off before the entry is removed, so no echo can put it back in between. Each command, without `sudo -n`, is exactly one the
    sudoers rule allows: a rule names its arguments, and any other argument asks for a password."""
    commands = []
    if reading.learning:
        commands.append([SUDO, "-n", IFCONFIG, BRIDGE, "-learn", interface])
    if reading.own_address_cached and reading.own_address is not None:
        commands.append([SUDO, "-n", IFCONFIG, BRIDGE, "deladdr", reading.own_address])
    return commands


def repair_bridge() -> subprocess.CompletedProcess:
    """Read the bridge afresh and repair it."""
    interface = read_wifi_interface()
    reading = read_bridge(interface) if interface else None
    if reading is None:
        return subprocess.CompletedProcess([], 0, "no Wi-Fi bridge to repair", "")
    return run_in_order(repair_commands(interface, reading))


def run_in_order(commands: list[list[str]]) -> subprocess.CompletedProcess:
    """The result of the first command that fails, or of the last one."""
    result = subprocess.CompletedProcess([], 0, "nothing to repair", "")
    for command in commands:
        result = subprocess.run(command, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS)
        if result.returncode != 0:
            return explain_refusal(result)
    return result


def explain_refusal(result: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    if SUDO_REFUSED_MARKER not in result.stderr:
        return result
    return subprocess.CompletedProcess(result.args, result.returncode, "", f"no sudo rule for this command: run {SUDOERS_SCRIPT} install")
