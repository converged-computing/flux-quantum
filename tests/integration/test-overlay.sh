#!/bin/bash
# The reserved space of a held pair is not idle. Under the coschedule
# policy a job submitted with attributes.system.preemptible is allocated
# on the resources the held classical half has reserved, while ordinary
# jobs stay fenced out of them. When the scout releases the pair, the
# jobtap plugin cancels the preemptible occupant and the classical half
# starts. Needs a fluxion with the preemptible overlay (the hold branch);
# without one the test skips.
#
#     bash tests/integration/run-with-static-graph.sh 2 mock 2 \
#         bash tests/integration/test-overlay.sh
#
# Needs at least 4 cores: scout, a 2 core filler, and room to tell the
# fenced job from the fence.

set -u
HERE=$(cd "$(dirname "$0")/../.." && pwd)
export FLUX_CLI_PLUGINPATH="$HERE/cli-plugins"
export PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}"
rc=0

if [ -z "${FLUX_QUANTUM_MOCK:-}" ]; then
    echo "FAIL FLUX_QUANTUM_MOCK must be exported before flux start"
    exit 1
fi

CORES=$(flux resource list -s all -no "{ncores}" 2>/dev/null)
CORES=${CORES:-0}
echo "=== cluster has $CORES cores ==="
if [ "$CORES" -lt 4 ]; then
    echo "SKIP need at least 4 cores"
    exit 0
fi

make -s -C "$HERE/flux_quantum/jobtap" || { echo "FAIL build"; exit 1; }

. "$HERE/tests/integration/fluxion.sh"
ensure_fluxion || { echo "FAIL could not load fluxion"; exit 1; }

# does this fluxion carry the overlay? hold everything, offer it a
# preemptible one core job, see whether the fence opens
probe_hold=$(flux submit --setattr=system.hold=1 -n "$CORES" sleep 60)
probe_pre=$(flux submit --setattr=system.preemptible=1 -n1 true)
if ! flux job wait-event -t 10 "$probe_pre" start >/dev/null 2>&1; then
    echo "SKIP this fluxion has no preemptible overlay (need the hold branch)"
    flux cancel "$probe_hold" "$probe_pre" 2>/dev/null
    exit 0
fi
flux cancel "$probe_hold" 2>/dev/null
flux job wait-event -t 10 "$probe_hold" clean >/dev/null 2>&1

flux jobtap load "$HERE/flux_quantum/jobtap/quantum.so" \
    vendors="mock" total_cores="$CORES" reserve_cores=0 \
    protect_types="qpu" preempt=1 settle=2 || { echo "FAIL load"; exit 1; }

# the pair waits about 8 seconds in the simulated queue, long enough to
# watch who may use the reserved space in the meantime
export FLUX_QUANTUM_MOCK_BASE_OVERHEAD=8
export FLUX_QUANTUM_MOCK_POLL=1

err=$(mktemp)
scout=$(flux submit --quantum-vendor mock -n $((CORES - 2)) -- \
    sh -c 'echo classical ran' 2>"$err")
main=$(grep -oE 'held classical job [0-9]+' "$err" | awk '{print $NF}')
rm -f "$err"
if [ -z "$main" ]; then
    echo "FAIL no pair was created"
    exit 1
fi
echo "  scout=$scout classical=$main ($((CORES - 2)) cores, held)"

for _ in $(seq 1 20); do
    sel=$(flux jobs -no '{annotations.sched.selection_type}' "$main" 2>/dev/null)
    [ "$sel" = "reserved" ] && break
    sleep 0.5
done
if [ "$sel" = "reserved" ]; then
    echo "  the classical half is reserved"
else
    echo "FAIL the classical half was never reserved (got '$sel')"
    rc=1
fi

# an ordinary job that needs the reserved space stays fenced out of it,
# a preemptible job of the same shape runs on it
fenced=$(flux submit -n2 sleep 600)
filler=$(flux submit --setattr=system.preemptible=1 -t20m -n2 sleep 600)
if flux job wait-event -t 10 "$filler" start >/dev/null 2>&1; then
    echo "  the preemptible job runs on the reserved space"
else
    echo "FAIL the preemptible job never started, the overlay is not open"
    rc=1
fi
sleep 1
fs=$(flux jobs -no '{state}' "$fenced")
if [ "$fs" = "SCHED" ]; then
    echo "  the ordinary job is still fenced out"
else
    echo "FAIL the ordinary job is $fs, the fence is broken"
    rc=1
fi

# the release: the scout opens the session, the plugin cancels the
# preemptible occupant for the shortfall, and the classical half runs
if flux job wait-event -t 120 "$main" clean </dev/null >/dev/null 2>&1; then
    echo "  the classical half ran after the release"
else
    echo "FAIL the classical half never ran"
    flux jobs -a | sed 's/^/    /'
    rc=1
fi
if flux job eventlog "$filler" 2>/dev/null | grep -q 'type="preempt"'; then
    echo "  the preemptible occupant was preempted for it"
else
    echo "FAIL the preemptible occupant was not preempted"
    rc=1
fi
if flux job eventlog "$fenced" 2>/dev/null | grep -q 'type="preempt"'; then
    echo "FAIL the ordinary job was preempted, opt-in is not holding"
    rc=1
else
    echo "  the ordinary job was not preempted"
fi

for id in $(flux jobs -no '{id}'); do flux cancel "$id" 2>/dev/null; done
flux jobtap remove quantum.so 2>/dev/null

echo ""
echo "=== overlay test rc=$rc ==="
exit "$rc"
