#!/usr/bin/env bash
# G13 Sizes: measured bytes per row per table (pg_total_relation_size / rows) of the REAL database against the estimates of design 2.2 (samples_1s 285 B, samples_1m 300 B, pid_1m 70 B, srt_1m 150 B).
# Prints the table to paste into plan 6.4. Read only.
source "$(dirname "$0")/common.sh"
tools_up || { bad tools; finish; exit 1; }
for t in samples_1s samples_1m pid_1m srt_1m; do
  r=$(sql "select count(*), coalesce(sum(pg_total_relation_size(c.oid)),0) from pg_inherits i join pg_class c on c.oid=i.inhrelid join pg_class p on p.oid=i.inhparent where p.relname='$t'" | jq -r '.[0]|@tsv')
  rows=$(sql "select count(*) from $t" | jq -r '.[0][0]'); bytes=$(sql "select coalesce(sum(pg_total_relation_size(c.oid)),0) from pg_inherits i join pg_class c on c.oid=i.inhrelid join pg_class p on p.oid=i.inhparent where p.relname='$t'" | jq -r '.[0][0]')
  if [[ "$rows" -gt 0 ]]; then bpr=$(python3 -c "print(round($bytes/$rows,1))"); echo "  $t: $rows rows, $(python3 -c "print(round($bytes/1048576,1))") MiB, $bpr B/row"; ok "$t measured ($bpr B/row)"; else echo "  $t: empty"; fi
done
echo "  database: $(sql "select pg_size_pretty(pg_database_size(current_database()))" | jq -r '.[0][0]')"
echo "  node root disk: $(KS exec si9-drv -- true >/dev/null 2>&1; K get --raw /api/v1/nodes 2>/dev/null | jq -r '.items[0].status.allocatable["ephemeral-storage"]' 2>/dev/null)"
finish
