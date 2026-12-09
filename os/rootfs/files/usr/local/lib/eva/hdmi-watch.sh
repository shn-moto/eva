#!/bin/sh
# The TV comes and goes (switched off, unplugged): start the UI when the HDMI
# screen appears, stop it when it goes - cog rendering WebGL for no screen only
# burns the Station's 4 weak cores. Acts on changes only, so a hand-stopped UI
# stays stopped until the TV is plugged in again. A grep every 2 s costs nothing
# (sysfs status gives no inotify; this kernel's hotplug uevents were not checked).
#
# Started only once HDMI has stayed connected for STABLE s: a TV being switched on
# drops HDMI and brings it back, sometimes twice (21:41 2026-12-08), and a cog
# started in the middle of that drew a stretched, mangled picture - the face, the
# photos, the status bar - until it was restarted with the TV up (2026-12-09).
STATUS=/sys/class/drm/card0-HDMI-A-1/status
STABLE=10
state() { grep -qx connected "$STATUS" 2>/dev/null && echo on || echo off; }

last=$(state)
since=$(date +%s)
acted=$last
[ "$last" = on ] && systemctl start --no-block eva-ui     # the watch itself (re)started: the TV is up already
echo "hdmi: $last"
while sleep 2; do
	now=$(state)
	if [ "$now" != "$last" ]; then
		echo "hdmi: $now"
		last=$now
		since=$(date +%s)
		if [ "$now" = off ] && [ "$acted" = on ]; then
			systemctl stop --no-block eva-ui
			acted=off
		fi
	fi
	if [ "$now" = on ] && [ "$acted" = off ] && [ $(( $(date +%s) - since )) -ge "$STABLE" ]; then
		echo "hdmi: on for ${STABLE} s, starting the UI"
		systemctl start --no-block eva-ui
		acted=on
	fi
done
