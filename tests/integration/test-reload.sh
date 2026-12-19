#!/bin/bash
# Unload the plugin with a preemption decision pending, then reload it with
# jobs running. The timer must die with the plugin, and the reloaded plugin
# must still see the running jobs, since job.new is replayed but
# job.state.run is not.
#
#     FLUX_QUANTUM_MOCK=1 flux start bash tests/integration/test-reload.sh
#
# Needs at least 3 cores.

set -u
HERE=$(cd "$(dirname "$0")/../.." && pwd)
export FLUX_CLI_PLUGINPATH="$HERE/cli-plugins"
PLUGIN="$HERE/flux_quantum/jobtap/quantum.so"
rc=0

if [ -z "${FLUX_QUANTUM_MOCK:-}" ]; then
    echo "FAIL FLUX_QUANTUM_MOCK must be exported before flux start"
    exit 1
fi

CORES=$(flux resource list -s all -no "{ncores}" 2>/dev/null)
CORES=${CORES:-0}
echo "=== cluster has $CORES cores ==="
if [ "$CORES" -lt 3 ]; then
    echo "SKIP need at least 3 cores"
    exit 0
fi

# a pair needs fluxion, and rc1 does not always load it
. "$HERE/tests/integration/fluxion.sh"
ensure_fluxion || { echo "FAIL could not load fluxion"; exit 1; }

make -s -C "$HERE/flux_quantum/jobtap" || { echo "FAIL build"; exit 1; }
# The vendor must already be in the graph: the instance is started with the
# static scheduling graph (run-with-static-graph.sh). Growing a live graph is
# the thing that corrupted fluxion, and that path no longer exists.
flux python -c "
import flux
from flux_quantum import graph
assert 'mock' in graph.vendors_present(graph.get_live_graph(flux.Flux()))
" 2>/dev/null || echo "WARNING qdevice_mock not in the graph; start me via run-with-static-graph.sh"

query () {
    flux jobtap query quantum.so
}

load () {
    flux jobtap load "$PLUGIN" vendors="mock" total_cores="$CORES" \
        reserve_cores=0 protect_types="qpu" preempt=1 settle=4 \
        || { echo "FAIL load"; exit 1; }
}

echo ""
echo "=== fill all but one core with preemptible work ==="
# the free core is for the scout, which has to run to release its partner
load
fill=""
for _ in $(seq 1 $((CORES - 1))); do
    id=$(flux submit --setattr=system.preemptible=1 -n1 sleep 600) \
        && fill="$fill $id"
done
for _ in $(seq 1 20); do
    [ "$(flux jobs -no '{state}' | grep -c RUN)" -eq $((CORES - 1)) ] && break
    sleep 0.5
done
echo "  $(flux jobs -no '{state}' | grep -c RUN) running"

echo ""
echo "=== the plugin reports what it sees ==="
before=$(query)
echo "$before" | sed 's/^/    /'
if ! echo "$before" | grep -q '"preemptible_cores": *'"$((CORES - 1))"; then
    echo "FAIL expected $((CORES - 1)) preemptible cores"
    rc=1
fi

echo ""
echo "=== remove the plugin while a preemption decision is pending ==="
# the scout's release arms the settle timer, and cancelling the pair before
# it fires leaves it armed with nothing to decide
err=$(mktemp)
scout=$(flux submit --quantum-vendor mock -n1 -- true 2>"$err")
main=$(grep -oE 'held classical job [0-9]+' "$err" | awk '{print $NF}')
rm -f "$err"
if [ -z "$main" ]; then
    echo "FAIL no pair was created"; exit 1
fi
if flux job wait-event -t 60 -m released=1 "$main" memo </dev/null >/dev/null 2>&1; then
    echo "  the scout released its partner"
else
    echo "FAIL the scout never released its partner"; rc=1
fi
if query | grep -q '"pending_decisions": *1'; then
    echo "  a decision is pending"
else
    echo "FAIL no decision pending after the release"; rc=1
fi
flux cancel "$main" "$scout" 2>/dev/null
flux jobtap remove quantum.so || { echo "FAIL remove"; rc=1; }
sleep 6
if flux jobs -a >/dev/null 2>&1 && flux ping -c1 job-manager >/dev/null 2>&1; then
    echo "  job manager is still alive after the timer would have fired"
else
    echo "FAIL the job manager is gone, the timer fired into the unloaded plugin"
    rc=1
fi
if flux dmesg 2>/dev/null | grep -qiE "segfault|job-manager.*(exited|crash)"; then
    echo "FAIL the log shows a crash"; rc=1
fi

echo ""
echo "=== reload with jobs running: they must still count as running ==="
load
after=$(query)
echo "$after" | sed 's/^/    /'
if ! echo "$after" | grep -q '"preemptible_cores": *'"$((CORES - 1))"; then
    echo "FAIL after reload the running jobs are not counted, cores would be handed out twice"
    rc=1
fi
if ! echo "$after" | grep -q '"free_cores": *1'; then
    echo "FAIL after reload the plugin does not see exactly one free core"
    rc=1
fi

echo ""
echo "=== and a pair too big for what is reachable is still refused ==="
err=$(mktemp)
if flux submit --quantum-vendor mock -n"$CORES" -- true >/dev/null 2>"$err"; then
    echo "FAIL a pair needing $((CORES + 1)) was admitted onto $CORES reachable cores"
    rc=1
elif grep -q "no room for another pair" "$err"; then
    echo "  refused, and the message says why"
else
    echo "FAIL refused for the wrong reason"; sed 's/^/    /' "$err"; rc=1
fi
rm -f "$err"

# shellcheck disable=SC2086
flux cancel $fill 2>/dev/null
flux jobtap remove quantum.so 2>/dev/null

echo ""
echo "=== reload test rc=$rc ==="
exit "$rc"
