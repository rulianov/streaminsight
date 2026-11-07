cd "$(dirname "$0")/.."
export GEN_REPLICAS=3
run(){ n=$1; shift; echo "== $n $(date -u +%T)"; bash $n.sh > .local/$n.log 2>&1; echo "== $n exit $? $(date -u +%T)"; sleep 30; }
run 12-g11-record-flip
run 11-g10-engine-flip
