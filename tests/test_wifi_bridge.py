"""Reading and repairing the VM's Wi-Fi bridge, against `ifconfig bridge100` as the Studio printed it on 2026-12-04, and the sudoers rule the
repair depends on, written by scripts/wifi_bridge_sudoers.sh against stand-ins for the commands it runs."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from ops import health, wifi_bridge
from ops.wifi_bridge import BridgeReading

SUDOERS_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "wifi_bridge_sudoers.sh"
STUDIO = "en1"
STUDIO_ADDRESS = "bc:89:c1:e0:f4:ac"
BRIDGE_HEAD = """bridge100: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
	options=3<RXCSUM,TXCSUM>
	ether be:89:c1:cd:d1:64
	Configuration:
		id 0:0:0:0:0:0 priority 0 hellotime 0 fwddelay 0
		maxage 0 holdcnt 0 proto stp maxaddr 256 timeout 1200
	member: vmenet0 flags=3<LEARNING,DISCOVER>
	        ifmaxaddr 0 port 31 priority 0 path cost 0
"""
LEARNING_MEMBER = """	member: en1 flags=8003<LEARNING,DISCOVER,MACNAT>
	        ifmaxaddr 0 port 19 priority 0 path cost 0
"""
REPAIRED_MEMBER = """	member: en1 flags=8002<DISCOVER,MACNAT>
	        ifmaxaddr 0 port 19 priority 0 path cost 0
"""
ETHERNET_MEMBER = """	member: en1 flags=3<LEARNING,DISCOVER>
	        ifmaxaddr 0 port 19 priority 0 path cost 0
"""
OTHER_DEVICES = """	Address cache:
		6a:bb:b6:36:69:e8 Vlan1 en1 1145 flags=0<>
		ec:b5:fa:bc:9:41 Vlan1 en1 1196 flags=0<>
		16:79:37:61:ef:a2 Vlan1 vmenet0 1200 flags=0<>
		78:67:e:5b:7d:d5 Vlan1 en1 1200 flags=0<>
"""
OWN_ADDRESS = "		bc:89:c1:e0:f4:ac Vlan1 en1 1023 flags=0<>\n"
MAC_NAT_LIST = """	MAC NAT list:
		vmenet0 192.168.1.156 16:79:37:61:ef:a2 1200
		en1 192.168.1.167 bc:89:c1:e0:f4:ac 1200
	media: autoselect
	status: active
"""
DROPPED_ZERO_MAC_NAT_LIST = """	MAC NAT list:
		en1 192.168.1.167 ec:b5:fa:bc:9:41 1200
"""
POISONED = BRIDGE_HEAD + LEARNING_MEMBER + OTHER_DEVICES + OWN_ADDRESS + MAC_NAT_LIST
LEARNING_BUT_CLEAN = BRIDGE_HEAD + LEARNING_MEMBER + OTHER_DEVICES + MAC_NAT_LIST
REPAIRED = BRIDGE_HEAD + REPAIRED_MEMBER + OTHER_DEVICES + MAC_NAT_LIST
ETHERNET_BRIDGE = BRIDGE_HEAD + ETHERNET_MEMBER + OTHER_DEVICES + MAC_NAT_LIST


def test_the_studio_s_bridge_tonight_learned_its_own_address_on_wi_fi() -> None:
    assert wifi_bridge.parse_bridge(POISONED, STUDIO) == BridgeReading(learning=True, own_address=STUDIO_ADDRESS, own_address_cached=True)


def test_a_bridge_still_learning_needs_repair_before_any_echo_arrives() -> None:
    reading = wifi_bridge.parse_bridge(LEARNING_BUT_CLEAN, STUDIO)

    assert reading == BridgeReading(learning=True, own_address=STUDIO_ADDRESS, own_address_cached=False)
    assert reading.needs_repair


def test_a_repaired_bridge_needs_nothing_though_old_entries_are_still_counting_down() -> None:
    reading = wifi_bridge.parse_bridge(REPAIRED, STUDIO)

    assert reading == BridgeReading(learning=False, own_address=STUDIO_ADDRESS, own_address_cached=False)
    assert not reading.needs_repair


def test_a_bridge_to_ethernet_has_no_macnat_and_is_left_alone() -> None:
    assert wifi_bridge.parse_bridge(ETHERNET_BRIDGE, STUDIO) is None


def test_a_bridge_on_another_interface_is_not_this_mac_s_wi_fi() -> None:
    assert wifi_bridge.parse_bridge(POISONED, "en0") is None


def test_the_bridge_s_dropped_leading_zeros_are_written_back_as_an_ether_line_writes_them() -> None:
    reading = wifi_bridge.parse_bridge(BRIDGE_HEAD + LEARNING_MEMBER + OTHER_DEVICES + DROPPED_ZERO_MAC_NAT_LIST, STUDIO)

    assert (reading.own_address, reading.own_address_cached) == ("ec:b5:fa:bc:09:41", True)


def test_a_bridge_that_has_translated_nothing_yet_is_only_told_to_stop_learning() -> None:
    reading = wifi_bridge.parse_bridge(BRIDGE_HEAD + LEARNING_MEMBER + OTHER_DEVICES + OWN_ADDRESS, STUDIO)

    assert reading == BridgeReading(learning=True, own_address=None, own_address_cached=False)
    assert wifi_bridge.repair_commands(STUDIO, reading) == [["/usr/bin/sudo", "-n", "/sbin/ifconfig", "bridge100", "-learn", "en1"]]


def test_learning_goes_off_before_the_entry_is_removed() -> None:
    commands = wifi_bridge.repair_commands(STUDIO, BridgeReading(learning=True, own_address=STUDIO_ADDRESS, own_address_cached=True))

    assert commands == [
        ["/usr/bin/sudo", "-n", "/sbin/ifconfig", "bridge100", "-learn", "en1"],
        ["/usr/bin/sudo", "-n", "/sbin/ifconfig", "bridge100", "deladdr", "bc:89:c1:e0:f4:ac"],
    ]


def test_an_address_not_cached_is_not_removed() -> None:
    assert wifi_bridge.repair_commands(STUDIO, BridgeReading(learning=True, own_address=STUDIO_ADDRESS, own_address_cached=False)) == [
        ["/usr/bin/sudo", "-n", "/sbin/ifconfig", "bridge100", "-learn", "en1"]
    ]


def test_a_missing_sudo_rule_names_the_script_that_installs_it(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(command: list[str], **options: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, 1, "", "sudo: a password is required\n")

    monkeypatch.setattr(wifi_bridge.subprocess, "run", refused)

    result = wifi_bridge.run_in_order(wifi_bridge.repair_commands(STUDIO, BridgeReading(learning=True, own_address=STUDIO_ADDRESS, own_address_cached=True)))

    assert result.returncode == 1
    assert "scripts/wifi_bridge_sudoers.sh install" in result.stderr


def test_the_repair_stops_at_the_first_command_that_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []

    def failing(command: list[str], **options: object) -> subprocess.CompletedProcess:
        ran.append(command)
        return subprocess.CompletedProcess(command, 1, "", "ifconfig: SIOCSIFFLAGS: device busy\n")

    monkeypatch.setattr(wifi_bridge.subprocess, "run", failing)

    result = wifi_bridge.run_in_order(wifi_bridge.repair_commands(STUDIO, BridgeReading(learning=True, own_address=STUDIO_ADDRESS, own_address_cached=True)))

    assert (len(ran), result.stderr) == (1, "ifconfig: SIOCSIFFLAGS: device busy\n")


@pytest.mark.parametrize(
    ("ifconfig_output", "ok"),
    [(POISONED, False), (LEARNING_BUT_CLEAN, False), (REPAIRED, True), (ETHERNET_BRIDGE, None)],
)
def test_the_health_check_fails_a_bridge_that_needs_repair_and_skips_one_the_fault_cannot_reach(ifconfig_output: str, ok: bool | None) -> None:
    assert health.wifi_bridge_check(wifi_bridge.parse_bridge(ifconfig_output, STUDIO), STUDIO).ok is ok


def test_a_failing_bridge_is_repaired_at_the_first_check_with_no_cooldown() -> None:
    checks = {"wifi_bridge": health.wifi_bridge_check(wifi_bridge.parse_bridge(POISONED, STUDIO), STUDIO)}
    state = health.State(last_action_at={"bridge_repair:wifi_bridge": 999_999.0})

    actions = health.decide_actions(checks, health.update_failure_counts(state, checks), health.Policy(), 1_000_000.0, maintenance=False)

    assert [action.key for action in actions] == ["bridge_repair:wifi_bridge"]


def test_a_repaired_or_missing_bridge_asks_for_nothing() -> None:
    for check in (health.Check(ok=True), health.Check(ok=None)):
        assert health.wifi_bridge_repair(check) is None
    assert health.wifi_bridge_repair(None) is None


FAKE_ROUTE = """#!/bin/bash
echo "   route to: default"
echo "  interface: ${FAKE_INTERFACE}"
"""
FAKE_IFCONFIG = """#!/bin/bash
echo "${1}: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500"
echo "	ether ${FAKE_HARDWARE}"
"""
FAKE_NETWORKSETUP = """#!/bin/bash
printf 'Hardware Port: Ethernet\\nDevice: en0\\nEthernet Address: bc:89:c1:dc:13:e0\\n\\nHardware Port: Wi-Fi\\nDevice: en1\\nEthernet Address: %s\\n' "$FAKE_HARDWARE"
"""
FAKE_SUDO = """#!/bin/bash
echo "sudo $*" >>"$HOME/calls.log"
[[ "$1" == visudo ]] && exit "${VISUDO_EXIT:-0}"
exit 0
"""


def stand_ins(tmp_path: Path) -> dict[str, str]:
    """A PATH whose route, ifconfig, networksetup and sudo are stand-ins, so network_identity.sh reads a made-up Mac and nothing is installed."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("route", FAKE_ROUTE), ("ifconfig", FAKE_IFCONFIG), ("networksetup", FAKE_NETWORKSETUP), ("sudo", FAKE_SUDO)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(stat.S_IRWXU)
    return {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "USER": "studio", "FAKE_INTERFACE": "en1", "FAKE_HARDWARE": STUDIO_ADDRESS}


def run_sudoers_script(tmp_path: Path, command: str, **environment: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(SUDOERS_SCRIPT), command], capture_output=True, text=True, env={**os.environ, **stand_ins(tmp_path), **environment})


def test_the_rule_allows_exactly_the_commands_the_repair_runs(tmp_path: Path) -> None:
    rule = run_sudoers_script(tmp_path, "show").stdout.splitlines()[-1]
    repair = wifi_bridge.repair_commands(STUDIO, wifi_bridge.parse_bridge(POISONED, STUDIO))

    allowed = rule.split("NOPASSWD: ", 1)[1].split(", ")

    assert rule.startswith("studio ALL=(root) NOPASSWD: ")
    assert [command.replace("\\:", ":") for command in allowed] == [" ".join(command[2:]) for command in repair], "a command the rule does not name word for word asks for a password"


@pytest.mark.skipif(shutil.which("visudo", path="/usr/sbin:/usr/bin:/sbin") is None, reason="visudo is not installed")
def test_visudo_accepts_the_rule(tmp_path: Path) -> None:
    """The real visudo, not a stand-in: on 2026-12-06 it rejected the first rule, whose unescaped colons in the address are sudoers syntax."""
    rule_file = tmp_path / "rule"
    rule_file.write_text(run_sudoers_script(tmp_path, "show").stdout)

    check = subprocess.run([shutil.which("visudo", path="/usr/sbin:/usr/bin:/sbin"), "-cf", str(rule_file)], capture_output=True, text=True)

    assert check.returncode == 0, check.stdout + check.stderr


def test_install_checks_the_rule_before_putting_it_in_place(tmp_path: Path) -> None:
    result = run_sudoers_script(tmp_path, "install")

    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert result.returncode == 0
    assert calls[0].startswith("sudo visudo -cf ")
    assert calls[1].startswith("sudo install -m 440 -o root -g wheel ") and calls[1].endswith(" /etc/sudoers.d/studio-assistant-wifi-bridge")


def test_a_rule_visudo_rejects_is_never_installed(tmp_path: Path) -> None:
    result = run_sudoers_script(tmp_path, "install", VISUDO_EXIT="1")

    assert result.returncode != 0
    assert not any(" install " in line for line in (tmp_path / "calls.log").read_text().splitlines())


def test_a_mac_on_ethernet_gets_no_rule(tmp_path: Path) -> None:
    result = run_sudoers_script(tmp_path, "install", FAKE_INTERFACE="en0")

    assert result.returncode == 0
    assert "not Wi-Fi" in result.stdout
    assert not (tmp_path / "calls.log").exists()


def test_an_address_macos_hid_is_never_written_into_the_rule(tmp_path: Path) -> None:
    result = run_sudoers_script(tmp_path, "install", FAKE_HARDWARE="02:00:00:00:00:00")

    assert result.returncode != 0
    assert "run this script from Terminal" in result.stderr
    assert not (tmp_path / "calls.log").exists()
