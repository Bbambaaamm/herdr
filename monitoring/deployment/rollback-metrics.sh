#!/bin/bash
set -uo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
rc=0
[[ $EUID == 0 ]] || exit 2
# Only stop new monitoring units; leave existing node scrapes and credentials intact.
for unit in herdr-quota-collector.timer herdr-metrics-exporter.service herdr-quota-collector.service; do
 if systemctl cat "$unit" >/dev/null 2>&1; then systemctl stop "$unit" || rc=1; fi
done
for unit in herdr-quota-collector.timer herdr-metrics-exporter.service; do
 if systemctl is-enabled "$unit" >/dev/null 2>&1; then systemctl disable "$unit" || rc=1; fi
done
for unit in herdr-quota-collector.timer herdr-metrics-exporter.service herdr-quota-collector.service; do
 if systemctl is-active --quiet "$unit"; then rc=1; fi
done
echo 'New staging services stopped. Remove only herdr-operator-metrics scrape job on Worker02 if installed.'

exit "$rc"
