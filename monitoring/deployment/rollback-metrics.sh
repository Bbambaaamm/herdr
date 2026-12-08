#!/bin/bash
set -euo pipefail
[[ $EUID == 0 ]] || exit 2
# Only stop new monitoring units; leave existing node scrapes and credentials intact.
for unit in herdr-quota-collector.timer herdr-metrics-exporter.service herdr-quota-collector.service; do
 if systemctl cat "$unit" >/dev/null 2>&1; then systemctl stop "$unit"; fi
done
for unit in herdr-quota-collector.timer herdr-metrics-exporter.service; do
 if systemctl is-enabled "$unit" >/dev/null 2>&1; then systemctl disable "$unit"; fi
done
echo 'New staging services stopped. Remove only herdr-operator-metrics scrape job on Worker02 if installed.'
