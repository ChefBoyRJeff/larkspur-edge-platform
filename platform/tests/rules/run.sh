#!/usr/bin/env bash
# Unit tests for the Prometheus alert and recording rules (run in CI, job rule-checks).
# 1. Pulls the rule groups (spec) out of every PrometheusRule in Git into generated/, including the
#    chart's rules rendered for dev and prod with the same Helm command as chart-checks.
# 2. promtool check rules: every expression parses and every rule is valid.
# 3. promtool test rules: each *.test.yaml feeds made-up series through the rules and checks
#    which alerts fire, when, and with which labels.
# Needs bash, yq v4 (mikefarah), helm and promtool on PATH. Run from anywhere:
#   platform/tests/rules/run.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../../.." && pwd)"
out="$here/generated"
rm -rf "$out" && mkdir -p "$out/render"

extract() { # extract <manifest file> <output name>
  yq eval-all 'select(.kind == "PrometheusRule") | .spec' "$1" > "$out/$2.yaml"
  if ! grep -q 'groups:' "$out/$2.yaml"; then echo "no PrometheusRule in $1" >&2; exit 1; fi
}

extract "$repo/platform/config/monitoring/windows-rules.yaml" windows
extract "$repo/platform/config/monitoring/blackbox-rules.yaml" blackbox
extract "$repo/platform/config/monitoring/cert-manager-rules.yaml" cert-manager
extract "$repo/platform/config/monitoring/larkspur-slo-rules.yaml" larkspur-slo
extract "$repo/platform/config/databases/larkspur-db-dev-monitoring.yaml" larkspur-db-dev
extract "$repo/platform/config/databases/larkspur-db-prod-monitoring.yaml" larkspur-db-prod
for env in dev prod; do
  helm template larkspur-track "$repo/charts/larkspur-track" --namespace "larkspur-$env" \
    -f "$repo/charts/larkspur-track/values-$env.yaml" --show-only templates/prometheusrule.yaml \
    > "$out/render/larkspur-track-$env.yaml"
  extract "$out/render/larkspur-track-$env.yaml" "larkspur-track-$env"
done

# Every PrometheusRule in Git must be extracted above, so a new rule file cannot go untested.
found=$(grep -rl --include='*.yaml' '^kind: PrometheusRule' "$repo/platform" | grep -v '/tests/' | sort)
listed=$(printf '%s\n' "$repo"/platform/config/monitoring/{windows,blackbox,cert-manager,larkspur-slo}-rules.yaml \
  "$repo"/platform/config/databases/larkspur-db-{dev,prod}-monitoring.yaml | sort)
if [ "$found" != "$listed" ]; then
  echo "PrometheusRule files changed; add them to $0:" >&2
  diff <(echo "$listed") <(echo "$found") >&2 || true
  exit 1
fi

promtool check rules --lint-fatal "$out"/*.yaml
cd "$here"
promtool test rules ./*.test.yaml
