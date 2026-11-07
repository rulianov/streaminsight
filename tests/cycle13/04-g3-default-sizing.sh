#!/usr/bin/env bash
# G3: default sizing. expectedBitrateBps 0 and no history -> 20 Mb/s, basis default; 35 Mb/s spec -> 35, basis spec; 20.0015 Mb/s -> the 20 bucket (not 25);
# a replaced pod of a measured source keeps basis measured.
source "$(dirname "$0")/common.sh"; trap cleanup_scratch EXIT
tools_up || { bad tools; finish; exit 1; }
gen_up g3 5
mkcr c13-g3a c13-g3a "$(gen_url g3)" expected=0 seconds=60; mkcr c13-g3b c13-g3b "$(gen_url g3)" expected=35000000 seconds=60; mkcr c13-g3c c13-g3c "$(gen_url g3)" expected=20001500 seconds=60
for c in a b c; do wait_for 120 "c13-g3$c pod" bash -c "[[ \$(kubectl -n $ING_NS get livesource c13-g3$c -o jsonpath='{.status.sizing.bitrateBps}') != '' ]]"; done
for t in "a 20000000 default 255m" "b 35000000 spec 390m" "c 20000000 spec 255m"; do set -- $t
  s=$(sizing "c13-g3$1"); echo "  c13-g3$1 $s"
  check "c13-g3$1: bitrate $2, basis $3, cpu $4" bash -c "echo '$s' | jq -e '.bitrateBps==$2 and .basis==\"$3\" and .cpu==\"$4\"'"
done
check "model constants: 20 Mb/s SRT = 244Mi request, 756Mi limit (memory ring 60 s x 20 / 8 = 150 MiB)" bash -c "kubectl -n $ING_NS get pod \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g3a -o name | head -1 | sed 's#pod/##') -o json | jq -e '.spec.containers[0].resources.requests.memory==\"244Mi\" and .spec.containers[0].resources.limits.memory==\"756Mi\"'"
# measured: let c13-g3a measure, then replace the pod by a spec edit and check the basis of the new pod
gen_rate g3 24; sleep 700
patch_spec c13-g3a '{"displayName":"renamed"}'; wait_for 150 "replaced" bash -c "[[ \$(kubectl -n $ING_NS get pods -l streaminsight.io/cr=c13-g3a --no-headers | wc -l) -eq 1 && \$(kubectl -n $ING_NS get livesource c13-g3a -o jsonpath='{.status.phase}') == Running ]]"
s=$(sizing c13-g3a); echo "  after replacement $s"
check "replaced pod of a measured source keeps basis measured / inherits the grown bucket" bash -c "echo '$s' | jq -e '.basis==\"measured\" or .bitrateBps>=25000000'"
finish
