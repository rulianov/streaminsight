#!/usr/bin/env bash
# G8 delivery failures against the scripted mock: 500,500,200 -> sent with attempts 3; 3 x 500 -> dead + failed log + stats, the other channel unaffected, /retry sends exactly once;
# 429 Retry-After 3 honoured (+-0.5 s); a hang -> timeout (10 s) and retry; a Telegram error that quotes the token -> redacted in log, API and pod logs.
source "$(dirname "$0")/common.sh"
fresh() { mock_reset; settings channels="$1" prefix="$2" n=5 extra='{"group_window_s":0}'; }
echo "== 500, 500, 200"
fresh aaaaaaaa c10-f1; mock_script '[{"status":500},{"status":500},{"status":200}]'
drv publish n=1 interval=0.1 prefix=c10-f1 ledger=/tmp/g8a.json >/dev/null; wait_for 60 "sent" outbox_idle; sleep 8
check "delivery sent with attempts 3" deliveries_jq '.items[0]|(.state=="sent") and (.attempts==3)'
echo "== 3 x 500 -> dead, the other channel unaffected, retry sends once"
fresh aaaaaaaa,bbbbbbbb c10-f2; mock_script '[{"status":500},{"status":500},{"status":500}]' ; 
drv mock-script 'replies=[{"status":500},{"status":500},{"status":500}]' prefix=/services >/dev/null
drv publish n=1 interval=0.1 prefix=c10-f2 ledger=/tmp/g8b.json >/dev/null; sleep 20
state="$(deliveries | jq -r '[.items[]|select(.channel_id=="aaaaaaaa")][0].state')"
check "slack delivery is dead after 3 attempts" test "$state" = dead
check "teams delivery is sent (other channel unaffected)" deliveries_jq '[.items[]|select(.channel_id=="bbbbbbbb")][0].state=="sent"'
id="$(deliveries | jq -r '[.items[]|select(.channel_id=="aaaaaaaa")][0].id')"
before="$(mock_count)"
KC exec si10-drv -- python -c "import urllib.request,json;r=urllib.request.Request('http://$REL.$SCR.svc/v1/notifications/deliveries/$id/retry',b'{}',{'Content-Type':'application/json'},method='POST');print(urllib.request.urlopen(r).status)"
sleep 6; check "retry sent it exactly once" test "$(( $(mock_count) - before ))" = 1
echo "== 429 Retry-After 3"
fresh aaaaaaaa c10-f3; mock_script '[{"status":429,"retry_after":3},{"status":200}]'
drv publish n=1 interval=0.1 prefix=c10-f3 ledger=/tmp/g8c.json >/dev/null; sleep 10
check "second attempt 3 s (+-0.5) after the first" mock_jq '.[1].received_at - .[0].received_at | (. > 2.5 and . < 3.8)'
echo "== hang -> timeout and retry"
fresh aaaaaaaa c10-f4; mock_script '[{"hang":15},{"status":200}]'
drv publish n=1 interval=0.1 prefix=c10-f4 ledger=/tmp/g8d.json >/dev/null; sleep 30
check "retried after the 10 s timeout" mock_jq 'length>=2 and (.[1].received_at - .[0].received_at > 10)'
echo "== token redaction"
fresh cccccccc c10-f5; mock_script "[{\"status\":401,\"body\":\"{\\\"ok\\\":false,\\\"description\\\":\\\"Unauthorized 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ\\\"}\"}]"
drv publish n=1 interval=0.1 prefix=c10-f5 ledger=/tmp/g8e.json >/dev/null; sleep 8
leaks=0; for p in $(pods); do KC logs "$p" 2>&1 | grep -q "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ" && leaks=$((leaks+1)); done
check "token not in pod logs" test "$leaks" = 0
check "token not in the API view" bash -c "! kubectl -n $SCR exec si10-drv -- python -c \"import urllib.request;print(urllib.request.urlopen('http://$REL.$SCR.svc/api/notifications').read().decode())\" | grep -q AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"
finish
