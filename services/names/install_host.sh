#!/bin/sh
# the hub itself (and its host-network containers) asks our dnsmasq for *.lan; undone at once if ordinary names break
F=/etc/systemd/resolved.conf.d/eva-names.conf
ok() { for i in 1 2 3 4 5 6; do getent ahostsv4 github.com >/dev/null && return 0; sleep 1; done; return 1; }
[ -f $F ] && exit 0
ok || { echo "ordinary names do not work even before the change - not touching"; exit 1; }
sudo -n mkdir -p /etc/systemd/resolved.conf.d
printf '# Eva: services/names\n[Resolve]\nDNS=127.0.0.1\nDomains=~lan\n' | sudo -n tee $F >/dev/null
sudo -n systemctl restart systemd-resolved
ok && echo "host asks 127.0.0.1 for .lan" || { sudo -n rm -f $F; sudo -n systemctl restart systemd-resolved; echo "UNDONE: ordinary names broke"; exit 1; }
