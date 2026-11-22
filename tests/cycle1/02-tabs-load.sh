#!/usr/bin/env bash
# Every UI tab can load. LIMIT: no headless browser is assumed, so "no console errors" is approximated by static
# checks plus the API calls the UI makes on load. Set CHROME_CHECK=1 with node + puppeteer/playwright installed to
# add a real console-error pass (see the end of this script).
source "$(dirname "$0")/common.sh"
html=$(mktemp); trap 'rm -f "$html"; legacy_pf_stop' EXIT
curl -s --max-time 15 "$GATEWAY_URL/" > "$html"
# 1. Every script/stylesheet/link referenced by index.html resolves (200) through the Gateway.
refs=$(grep -Eo '(src|href)="/[^"#]*"' "$html" | sed -E 's/^(src|href)="//; s/"$//' | sort -u)
[[ -n "$refs" ]] && ok "index.html references: $(echo $refs)" || bad "no local references found in index.html"
for r in $refs; do
  c=$(code_of "$GATEWAY_URL$r"); [[ "$c" == "200" ]] && ok "GET $r (200)" || bad "GET $r returned $c"
done
# 2. Every tab button (data-view) has a matching <section id=...> and is wired in app.js.
views=$(grep -Eo 'data-view="[^"]+"' "$html" | sed -E 's/data-view="//; s/"$//' | sort -u)
[[ $(echo "$views" | wc -w) -ge 8 ]] && ok "tabs found: $(echo $views)" || bad "expected the 8 tabs, found: $(echo $views)"
app=$(mktemp); curl -s --max-time 15 "$GATEWAY_URL/app.js" > "$app"
for v in $views; do
  # cycle 18: the Admin tab has no own section; it opens its sub-sections (<section id="admin-display"> etc., see ADMIN_VIEWS)
  s=$v; [[ "$v" == "admin" ]] && s=admin-display
  grep -q "<section id=\"$s\"" "$html" && ok "tab '$v' has its section" || bad "tab '$v' has no <section id=\"$s\">"
  grep -q "$v" "$app" && ok "tab '$v' is referenced by app.js" || bad "tab '$v' not referenced by app.js"
done
rm -f "$app"
# 3. The read-only API calls the UI issues when each tab opens answer 200 through the Gateway (legacy-core).
for a in /api/health /api/status /api/interfaces /api/notifications /api/alarms /api/analyses /api/files; do
  c=$(code_of "$GATEWAY_URL$a"); [[ "$c" == "200" ]] && ok "GET $a (200)" || bad "GET $a returned $c"
done
# 4. app.js is syntactically valid JavaScript (node, if present).
if command -v node >/dev/null; then
  curl -s --max-time 15 "$GATEWAY_URL/app.js" > "${html}.js"
  node --check "${html}.js" && ok "app.js parses (node --check)" || bad "app.js does not parse"; rm -f "${html}.js"
else echo "SKIP: node not installed, app.js syntax not checked"; fi
# 5. Optional real-browser pass.
if [[ "${CHROME_CHECK:-0}" == "1" ]]; then
  if node -e "require('puppeteer')" 2>/dev/null; then
    node "$(dirname "$0")/console-errors.js" "$GATEWAY_URL" "$(echo $views)" && ok "no console errors on any tab (puppeteer)" || bad "console errors in a tab"
  else echo "SKIP: CHROME_CHECK=1 but puppeteer is not installed"; fi
fi
finish
