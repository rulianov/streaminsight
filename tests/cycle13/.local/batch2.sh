cd "$(dirname "$0")/.."
run(){ n=$1; shift; echo "== $n $(date -u +%T)"; env "$@" bash $n.sh > .local/$n.log 2>&1; echo "== $n exit $? $(date -u +%T)"; sleep 25; }
run 03-g2-edits X=1
run 05-g4-grow VARIANT=model
cp .local/05-g4-grow.log .local/05-g4-grow-model.log
run 02-g1-one-pod-per-cr X=1
cp .local/02-g1-one-pod-per-cr.log .local/02b.log
run 04-g3-default-sizing X=1
