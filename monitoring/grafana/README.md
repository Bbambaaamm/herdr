# Offline dashboard candidates
Not deployed. Node metrics require node_exporter; herdr_* metrics are proposed contracts, not existing exporters. No data must remain no data, never zero. Select a verified Prometheus datasource. Separate project access by datasource/tenant, not dashboard variables. Initial retention 7 days and 30s scrape subject to capacity. No alert-driven remediation. Worker placement remains unknown; staging swap is full. Preserve #53 priority.

The pure snapshot_exporter.render function projects source availability, snapshot age and bounded queue record counts only. No listener or scheduled publication is enabled. Other proposed metrics remain unimplemented.
Router metrics are bounded snapshot gauges, not counters: never use rate/increase or sum over time as billed totals. Missing costs/tokens are omitted per provider. Agent state is observed status, not process liveness. Only Codex quota is available in this snapshot contract; other providers remain unknown.
