#!/usr/bin/env bash
set -euo pipefail

BASE=/home/charles/services/nyx-observability
DB_NAME=nyx_observability
DB_USER=nyx_observability

if [[ ! -s /var/lib/postgres/data/PG_VERSION ]]; then
  sudo -u postgres initdb -D /var/lib/postgres/data
fi

sudo systemctl enable --now postgresql.service

sudo cp /var/lib/postgres/data/pg_hba.conf "/var/lib/postgres/data/pg_hba.conf.nyxobsbak-$(date +%s)"
sudo python - <<'PY'
from pathlib import Path
p = Path("/var/lib/postgres/data/pg_hba.conf")
original = p.read_text()
comments = "\n".join(line for line in original.splitlines() if line.startswith("#"))
managed = """
# Nyx observability hardened local auth
local   all             postgres                                peer
local   all             all                                     scram-sha-256
host    all             all             127.0.0.1/32            scram-sha-256
host    all             all             ::1/128                 scram-sha-256
local   replication     postgres                                peer
host    replication     all             127.0.0.1/32            scram-sha-256
host    replication     all             ::1/128                 scram-sha-256
""".lstrip()
p.write_text(comments.rstrip() + "\n\n" + managed)
PY

DB_PASS="$(openssl rand -hex 24)"
GRAFANA_PASS="$(openssl rand -hex 18)"

sudo -u postgres psql -v ON_ERROR_STOP=1 <<SQL
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${DB_USER}') THEN
    CREATE ROLE ${DB_USER} LOGIN PASSWORD '${DB_PASS}';
  ELSE
    ALTER ROLE ${DB_USER} LOGIN PASSWORD '${DB_PASS}';
  END IF;
END
\$\$;
SQL

if ! sudo -u postgres psql -Atqc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1; then
  sudo -u postgres createdb -O "${DB_USER}" "${DB_NAME}"
fi
sudo systemctl reload postgresql.service

cat > "${BASE}/nyx-observability.env" <<EOF
NYX_OBSERVABILITY_DATABASE_URL=postgresql://${DB_USER}:${DB_PASS}@127.0.0.1:5432/${DB_NAME}
EOF
chmod 600 "${BASE}/nyx-observability.env"

printf "%s\n" "${GRAFANA_PASS}" > "${BASE}/grafana-admin-password.txt"
chmod 600 "${BASE}/grafana-admin-password.txt"

python - <<PY
from pathlib import Path
p = Path("${BASE}/grafana/provisioning/datasources/nyx.yml")
text = p.read_text().replace("__NYX_OBSERVABILITY_DB_PASSWORD__", "${DB_PASS}")
p.write_text(text)
PY

sudo install -Dm0644 "${BASE}/prometheus/prometheus.yml" /etc/prometheus/prometheus.yml
sudo install -Dm0644 "${BASE}/prometheus/nyx-alerts.yml" /etc/prometheus/nyx-alerts.yml

sudo mkdir -p /etc/grafana/provisioning/datasources /etc/grafana/provisioning/dashboards
sudo install -Dm0644 "${BASE}/grafana/provisioning/datasources/nyx.yml" /etc/grafana/provisioning/datasources/nyx.yml
sudo install -Dm0644 "${BASE}/grafana/provisioning/dashboards/nyx.yml" /etc/grafana/provisioning/dashboards/nyx.yml
sudo mkdir -p /var/lib/grafana/conf/provisioning/datasources /var/lib/grafana/conf/provisioning/dashboards /var/lib/grafana/conf/provisioning/plugins /var/lib/grafana/conf/provisioning/alerting
sudo install -Dm0644 "${BASE}/grafana/provisioning/datasources/nyx.yml" /var/lib/grafana/conf/provisioning/datasources/nyx.yml
sudo install -Dm0644 "${BASE}/grafana/provisioning/dashboards/nyx.yml" /var/lib/grafana/conf/provisioning/dashboards/nyx.yml
sudo mkdir -p /var/lib/grafana/dashboards/nyx
sudo cp "${BASE}"/grafana/dashboards/*.json /var/lib/grafana/dashboards/nyx/
sudo chown -R grafana:grafana /var/lib/grafana/conf/provisioning /var/lib/grafana/dashboards/nyx

printf "POSTGRES_EXPORTER_ARGS=--web.listen-address=127.0.0.1:9187\nDATA_SOURCE_NAME=postgresql://${DB_USER}:${DB_PASS}@127.0.0.1:5432/${DB_NAME}?sslmode=disable\n" |
  sudo tee /etc/conf.d/prometheus-postgres-exporter >/dev/null

printf "GF_SECURITY_ADMIN_USER=charles\nGF_SECURITY_ADMIN_PASSWORD=%s\nGF_SERVER_HTTP_ADDR=0.0.0.0\nGF_SERVER_HTTP_PORT=3001\nGF_METRICS_ENABLED=true\n" "${GRAFANA_PASS}" |
  sudo tee /etc/conf.d/grafana-nyx >/dev/null
sudo mkdir -p /etc/systemd/system/grafana.service.d
printf "[Service]\nEnvironmentFile=/etc/conf.d/grafana-nyx\n" |
  sudo tee /etc/systemd/system/grafana.service.d/nyx-observability.conf >/dev/null

sudo install -Dm0644 "${BASE}/systemd/nyx-observability.service" /etc/systemd/system/nyx-observability.service

sudo systemctl daemon-reload
sudo systemctl enable --now prometheus-node-exporter.service
sudo systemctl enable --now prometheus-postgres-exporter.service
sudo systemctl enable --now nyx-observability.service
sudo systemctl enable --now prometheus.service
sudo systemctl enable --now grafana.service

if command -v ufw >/dev/null 2>&1; then
  sudo ufw allow 3001/tcp comment "Grafana Nyx observability" || true
  sudo ufw allow 9090/tcp comment "Prometheus Nyx observability" || true
fi

echo "Grafana user: charles"
echo "Grafana password file: ${BASE}/grafana-admin-password.txt"
echo "Nyx observability deployment complete"
