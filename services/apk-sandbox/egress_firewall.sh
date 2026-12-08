#!/bin/sh
# Installed in the same network namespace as Android before its init starts.
set -eu

# Dedicated single-user device: include application, sandbox and isolated UIDs.
uid_range=10000-99999
chain=QD_APP_EGRESS
if [ "${1:-}" = --check ]; then
    iptables -w -C OUTPUT -m owner --uid-owner "$uid_range" -j "$chain"
    ip6tables -w -C OUTPUT -m owner --uid-owner "$uid_range" -j "$chain"
    iptables -w -C "$chain" -j REJECT
    ip6tables -w -C "$chain" -j REJECT
    for family in iptables ip6tables; do
        first=$("$family" -w -S OUTPUT | grep '^-A ' | head -1)
        [ "$first" = "-A OUTPUT -m owner --uid-owner $uid_range -j $chain" ] || exit 1
        # An inserted ACCEPT before the deny rules must not pass the heartbeat.
        rules=$("$family" -w -S "$chain" | grep '^-A ')
        if [ "$family" = iptables ]; then
            [ "$(printf '%s\n' "$rules" | head -1)" = "-A $chain -d 172.28.0.10/32 -p tcp -m tcp --dport 8080 -j ACCEPT" ] || exit 1
            rules=$(printf '%s\n' "$rules" | tail -n +2)
        fi
        if printf '%s\n' "$rules" | grep -vE ' -j REJECT( --reject-with [^ ]+)?$' >/dev/null; then exit 1; fi
    done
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
