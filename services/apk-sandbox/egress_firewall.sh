#!/bin/sh
# Installed in the same network namespace as Android before its init starts.
set -eu

uid_range="${APP_UID:-10000-2147483647}"
case "$uid_range" in ""|*[!0-9-]*) echo "Invalid APP_UID" >&2; exit 2 ;; esac
chain=QD_APP_EGRESS
if [ "${1:-}" = --check ]; then
    iptables -w -C OUTPUT -m owner --uid-owner "$uid_range" -j "$chain"
    ip6tables -w -C OUTPUT -m owner --uid-owner "$uid_range" -j "$chain"
    iptables -w -C "$chain" -j REJECT
    ip6tables -w -C "$chain" -j REJECT
    exit
fi
# Replace the rules as a transaction in each family. IPv6 failure is fatal.
for family in iptables ip6tables; do
    {
        echo '*filter'
        echo ":$chain - [0:0]"
        echo "-F $chain"
        if [ "$family" = iptables ]; then
            echo "-A $chain -p tcp -d 172.28.0.10 --dport 8080 -j ACCEPT"
            ranges='127.0.0.0/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10'
        else
            ranges='::1/128 fc00::/7 fe80::/10 ::ffff:0:0/96'
        fi
        for cidr in $ranges; do
            echo "-A $chain -d $cidr -j REJECT"
        done
        echo "-A $chain -p udp --dport 443 -j REJECT"
        echo "-A $chain -j REJECT"
        echo COMMIT
    } | "${family}-restore" -w --noflush
    if ! "$family" -w -C OUTPUT -m owner --uid-owner "$uid_range" -j "$chain"; then
        "$family" -w -I OUTPUT 1 -m owner --uid-owner "$uid_range" -j "$chain"
    fi
done
