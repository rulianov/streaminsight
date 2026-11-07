cd "$(dirname "$0")/.."
for g in 02-g1-one-pod-per-cr 03-g2-edits 04-g3-default-sizing 05-g4-grow; do echo "== $g $(date -u +%T)"; bash $g.sh > .local/$g.log 2>&1; echo "== $g exit $? $(date -u +%T)"; done
