#!/usr/bin/env bash
# Let the health check repair the Home Assistant VM's Wi-Fi bridge without a password (ops/wifi_bridge.py, design docs v2/10 §3.4 and v2/12).
#
#   scripts/wifi_bridge_sudoers.sh install   write the rule to /etc/sudoers.d (asks for your password through sudo; bootstrap step 4 runs it)
#   scripts/wifi_bridge_sudoers.sh show      print the rule install would write
#   scripts/wifi_bridge_sudoers.sh remove    delete the rule
#
# The rule lets this user run two commands as root, each with its arguments written out, and nothing else: turn off address learning on the
# bridge's Wi-Fi member, and remove this Mac's own address from the bridge. Any other command, or these with other arguments, still asks for a
# password. A Mac whose network connection is Ethernet gets no rule: its bridge has no MACNAT, so the fault cannot happen.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
NETWORK_IDENTITY="$PROJECT_DIR/scripts/network_identity.sh"
BRIDGE="bridge100"
IFCONFIG="/sbin/ifconfig"
RULE_PATH="/etc/sudoers.d/studio-assistant-wifi-bridge"
# What macOS shows some processes, such as one the project's Python starts, instead of an interface's real address.
HIDDEN_ADDRESS="02:00:00:00:00:00"

wifi_interface() {
    networksetup -listallhardwareports | awk '/^Hardware Port: Wi-Fi$/ { getline; print $2 }'
}

rule() {
    local interface hardware
    interface="$("$NETWORK_IDENTITY" interface)"
    hardware="$("$NETWORK_IDENTITY" hardware)"
    if [[ "$hardware" == "$HIDDEN_ADDRESS" ]]; then
        echo "macOS hid $interface's address from this process (it read $HIDDEN_ADDRESS); run this script from Terminal" >&2
        return 1
    fi
    echo "# studio-assistant: the health check turns off address learning on the VM's Wi-Fi bridge and clears this Mac's address from it."
    # sudoers reads ":" in a command's arguments as part of its own syntax, so each one in the address is escaped; sudo matches the command
    # against the unescaped text.
    echo "$USER ALL=(root) NOPASSWD: $IFCONFIG $BRIDGE -learn $interface, $IFCONFIG $BRIDGE deladdr ${hardware//:/\\:}"
}

install_rule() {
    local interface draft
    interface="$("$NETWORK_IDENTITY" interface)"
    if [[ "$interface" != "$(wifi_interface)" ]]; then
        echo "skipped: this Mac reaches the network over $interface, not Wi-Fi, so the VM's bridge has no MACNAT and needs no rule"
        return
    fi
    draft="$(mktemp)"
    trap 'rm -f "$draft"' RETURN
    rule >"$draft" || return 1
    # A sudoers file with a mistake in it stops sudo working at all, so the draft is checked before it goes in place.
    if ! sudo visudo -cf "$draft" >/dev/null; then
        echo "visudo rejected the rule; nothing installed:" >&2
        cat "$draft" >&2
        return 1
    fi
    sudo install -m 440 -o root -g wheel "$draft" "$RULE_PATH"
    echo "installed $RULE_PATH"
}

case "${1:-}" in
install) install_rule ;;
show) rule ;;
remove) sudo rm -f "$RULE_PATH" && echo "removed $RULE_PATH" ;;
*)
    sed -n '2,6p' "$0"
    exit 1
    ;;
esac
