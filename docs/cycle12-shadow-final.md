# Cycle 12: 24 h shadow window, final analysis

Window 2026-11-05 17:00:00 UTC to 2026-11-06 17:00:00 UTC, 24 hourly records, 13 sources. Evaluation: `tests/cycle12/16-shadow-final.sh` (report in `tests/cycle12/.local/final-report.txt`, git-ignored).
This note re-reads the raw data (ConfigMaps `cycle12-shadow-results` and `cycle12-r2-samples`, copied read-only to `tests/cycle12/.local/shadow-cm.json`, `r2-cm.json`, `pods.json`) and classifies every failed criterion.
Analysis scripts were run ad hoc (not committed); every number below can be recomputed from the `h-<epoch>` records (`streams.<id>.srt.totals_P/L`, `alarm_codes_P/L`, `cpu_mean_P/L`).

## 1. Summary

| Failed criterion | Verdict | Defect? |
|---|---|---|
| 2. cc_errors per hour (1 cell, `apbio-tsoverhttp` SRT, P 1 vs L 2) | Artefact of two SRT sessions (loss is per session) | No |
| 3. alarm multisets per hour (23 cells) | Rate-limiter/hour-boundary phase: `la` PTS_ERROR 20 cells (max 3, 1.2 %), `hallmark` PACKET_LOSS 2 cells (+-1), `apbio-tsoverhttp` CC_ERROR 1 cell (+-1). 24 h totals equal within 0.03 % (`la` 6738 vs 6740, `hallmark` 39 vs 39) | No |
| 5a. SRT/RIST counters (112 of 504 cells) | Mostly per-session noise; one source (`NEWS1-SRT-DIRECT-MAIN`) shows a statistically significant but harmless one-sided difference; `hallmark` retransmits +0.22 % | No defect shown; 1 item to investigate (section 3) |
| 5b. RTT (1018 of 10080 minutes) | 1013 are RIST (independent sessions, different RTT statistic); 5 are SRT, all <= 0.40 ms | No |
| Receiver CPU vs legacy (`hbo` +21.8 %) | Constant every hour (+18 % .. +28 %), but small in absolute terms (+3.6 points of one core) and caused by the cheap legacy `hbo` path rather than an expensive probe | Real but minor; not an outlier hour |
| R2 model fit (CPU, memory) | Design coefficients were wrong; refit below | Model defect, not a service defect |

The hard parts of the shadow design hold: bitrate equal on all 13 sources (<= 0.0007 %), multicast cc/tei/sync exactly equal in all 24 x 6 cells, 0 socket drops, 0 probe restarts, `publisher_drops` 0, telemetry stream max 129 MB, KV age <= 2.0 s, probe row coverage >= 99.3 %, no gap > 1.11 s, production counters unchanged.
All failures are in criteria that compare two independent network sessions or two independently rate-limited alarm streams for strict equality, which the design assumed would hold in a LAN lab.

## 2. Criterion 3 and the cc_errors cell: alarms and error counters

Alarms are rate limited to one per 10 s per (code, pid), so a persistent condition emits at most 360 per hour; two receivers started at different instants have different limiter phases and the hour cut falls between two emissions on one side only.

- `la` PTS_ERROR (about 255 or about 300 per hour, a persistent PTS condition in the source): 24 h totals P 6738, L 6740 (-0.03 %). Per-hour difference is -3..+3 (max 1.2 %), 20 of 24 hours differ, signs are mixed (9 positive, 11 negative, 4 equal; paired t = -0.24), mean -0.08 per hour. A real probe defect would be one-sided; this is not. Hours at the plateau (255-256 emitted) are equal on both sides, as expected when the limiter is the binding constraint.
- `hallmark` PACKET_LOSS: 24 h P 39, L 39; two hourly cells differ by 1 in opposite directions (6 vs 7 in the dry run, 2 vs 3 and 3 vs 2 in the window). `hallmark` loses about 3,775 packets per hour upstream of both sessions (24 h: 90,576 vs 90,603, -0.03 %), so the PACKET_LOSS alarm count follows the same loss events and depends on which side the event falls at the hour boundary.
- `apbio-tsoverhttp` hour ending 1793916000: cc_errors P 1 vs L 2, CC_ERROR alarms 1 vs 2. 24 h: 3 vs 4. SRT recovery makes a continuity error depend on whether one session recovered the single lost packet in time; per-session by nature.
- No alarm code occurs on only one side anywhere in the window. `RECEIVER_RESTART` 0 on both sides.

Verdict: artefact (boundary timing and per-session recovery). Proposed revision: (a) the set of alarm codes per (source, hour) must be equal (strict, passes: 0 violations); (b) per code, per hour: `|P-L| <= max(3, 2 %)`; (c) per code, 24 h total: `|P-L| <= max(3, 1 %)`. Observed worst: 3 (la, 1.2 %) in an hour, 2 (la) and 1 (hallmark, apbio) over 24 h, so all three pass. For error counters of SRT/RIST sources use the same rule as section 3; multicast stays exact (0 differing cells in 24 h, 6 sources).

## 3. Criterion 5: SRT/RIST statistics

### Counters (lost, retransmitted, belated per hour)

Packet loss and retransmission are properties of one SRT/RIST session on one path at one time. Two receivers on the same source have two sessions, so strict or 5 % equality cannot hold for sources with per-session loss. Where the loss is upstream of both sessions the totals agree closely:

| Source | 24 h lost P / L | 24 h retrans P / L | Note |
|---|---|---|---|
| `hallmark` | 90,576 / 90,603 (-0.03 %) | 91,437 / 91,240 (+0.22 %) | loss upstream of both |
| `apbio-tsoverhttp` | 90,600 / 90,627 (-0.03 %) | 91,764 / 91,730 (+0.04 %) | loss upstream of both |
| `NEWS1-SRT-DIRECT-BACKUP` | 1,165 / 1,174 (-0.8 %) | 1,153 / 1,192 (-3.3 %) | per session, no bias (t = -0.17) |
| `NEWS1-SRT-DIRECT-MAIN` | 1,025 / 1,292 (-20.7 %) | 1,031 / 1,270 (-18.8 %) | one-sided, see below |
| `APBIO-vDCM-PATCH-TEST` | 251 / 263 | 268 / 271 | differs in 2 of 24 hours |
| `SPORTS1-VVC` | 83 / 86 | 87 / 87 | |
| `RIST-TEST` | 101 / 78 (+29 %) | 101 / 78 | differs in 2 of 24 hours, pooled z = 1.7 (noise) |

Every source: `dropped` 0 on both sides, and `unique` packet totals equal within 0.0005 % (for example `NEWS1-SRT-DIRECT-MAIN` 164,133,000 vs 164,133,599 over 24 h). Nothing was lost that the other side received.

- The 5 % / 2 packet rule fails 112 of 504 (source, hour, counter) cells because counts of 30-100 per hour have a Poisson spread of +-10 and +-20 % alone. A count-aware rule `|P-L| <= 3 x sqrt(P+L+1)` (Skellam, three sigma) fails 3 of 504 cells (4 sigma: 1); all three are `lost` in `NEWS1-SRT-DIRECT-MAIN` (35 vs 78, 31 vs 63, 31 vs 63), so they are the one-sided signal below, not noise.
- `NEWS1-SRT-DIRECT-MAIN` is the one real signal: 19 of 24 hours have the probe reporting less loss (mean -11 packets per hour, paired t = -4.1; pooled z = -5.5; hours are not fully independent, so treat it as significant but not as precise). `lost == retrans` on both sides and `dropped` 0, so the probe recovers every packet it loses and delivers the same unique count; it is a difference in how many packets each session had to ask for again (path or timing of the two sessions to the same encoder, the encoder-side per-caller behaviour, or the srt tool vs the legacy tool). `BACKUP` of the same encoder pair shows no bias. This is not a probe defect (the probe sees less loss, not more, and nothing is missing), but it is unexplained. Proposed follow-up if the cause matters: run a second scratch probe on `MAIN` for 2 h and compare probe1 vs probe2 against legacy. If probe1 vs probe2 differ as much as probe vs legacy, it is session noise; if both probes agree and differ from legacy, it is legacy-core's session or path.
- `hallmark` retransmits are higher on the probe in 20 of 24 hours (mean +8.2 per hour of about 3,800, t = 5.3; +0.22 %) while `lost` agrees. Likely a NAK/retransmit-request timing difference between the SRT tools; magnitude is negligible. Report only.
- `belated`: 0-19 per hour, noisy and session-bound (`apbio-tsoverhttp` 277 vs 234 over 24 h, `hallmark` 142 vs 104; z = 1.9 and 2.4). Do not gate on it.

Proposed criterion 5a: for `lost`, `retrans` per source and hour, pass if `|P-L| <= max(3 x sqrt(P+L+1), 5 % of max(P,L))`; 24 h pooled: `|P-L| <= max(4 x sqrt(P+L+1), 5 %)` as a WARN, not a FAIL, with an explicit investigate-item (today: `NEWS1-SRT-DIRECT-MAIN`); `dropped` must be 0 on both sides and `unique` equal within 0.01 % over 24 h (hard gates, both pass); `belated` report only.

### RTT

- SRT: 8,640 minutes compared, 5 outside max(5 %, 0.2 ms), worst 0.401 ms (`hallmark` 4, `apbio-tsoverhttp` 1; both carry the heavy upstream loss). At max(5 %, 0.5 ms) there are 0 outside. Proposed SRT rule: `max(5 %, 0.5 ms)` per minute, 0 allowed.
- RIST: 1,013 of 1,440 minutes outside, 35-50 of 60 minutes in every hour, worst 4.129 ms. The two sessions are independent and RIST RTT per second varies 0.8-5 ms inside one minute. A live sample of 8 consecutive minutes (taken after the window): legacy minute averages are flat (1.56-1.85 ms, one at 3.39), probe minute averages 1.6-3.9 ms (mean about 2.7 ms), i.e. the probe's statistic is noisier and about 0.8 ms higher. The legacy value looks smoother (a smoothed or sampled statistic, not verified in the code); the probe publishes per-second values. This is most likely a metric-definition difference on a single source (`RIST-TEST`, 6 Mb/s, flannel path); the transport itself shows loss within noise (pooled z = 1.7). Proposed RIST rule: RTT is informational (do not gate per minute); gate on the 24 h median of per-minute averages within max(50 %, 1.5 ms) and on `connected` for 100 % of the rows. Evidence for this threshold is thin (one RIST source, one 8-minute live comparison, hourly worst only in the records); the records store only the count of outside minutes, not the signed difference. If it matters, store signed RTT differences in the collector.

## 4. Receiver CPU: `hbo` +21.8 %

Not an outlier hour. Ratio probe/legacy per hour for `hbo`: 1.18-1.28, median 1.214, all 24 hours above 1.18 (probe 19.1-21.1 %, legacy 15.6-17.8 %). For the other 12 sources the 24 h ratio is 0.972-1.045 (hourly 0.955-1.103); pooled ratio over all 13 is 1.033 (1.018 without `hbo`).
The cause is on the legacy side: at the same 20 Mb/s multicast, the legacy receiver of `hbo` uses 16.5 % of a core against 22.5 % for `sports1` and 16.2 % for `hallmark`; the probe's `hbo` uses 20.0 % against 23.1 % for `sports1` (probe cost is nearly flat across equal-bitrate sources: 20.0-23.1, legacy 15.6-22.5). The CR specs of `hbo` and `sports1` are identical except for names and group (same limits, same `captureSeconds`), so a content difference (fewer PIDs or PES to parse in legacy's analyser) is the likely cause. I did not profile it.
Absolute: +3.6 percentage points of one core (about 36 mCPU) per `hbo` probe.

Verdict: a real, constant, small difference; not a correctness issue. Proposed rule: per source ratio <= 1.25 AND absolute difference <= 5 points of a core, plus the pooled ratio (sum P / sum L) <= 1.10. Measured: worst ratio 1.218, worst absolute +3.6, pooled 1.033: all pass. Receiver RSS is 17-31 MiB lower on the probe for every source (unchanged finding).

## 5. Resource model refit (R2, 145 ten-minute cgroup samples, 13 probes, 24 h)

Measured per probe (pod cgroup): CPU mean 96 m (SPORTS1-VVC, 6 Mb/s) to 452 m (tsn, 50 Mb/s), peak per-sample +-11 % above the mean at most; anon memory mean 102 Mi to 454 Mi, `memory.current` at most 7.3 % above anon mean. Supervisor RSS mean 34.7 MiB (34.3-34.9) and `multiprocessing` resource tracker 13.3 MiB (13.1-13.4): 48 MiB per pod.

Least squares over the 13 probes (rate = measured 24 h mean bitrate, ring = captureSeconds x Mb/s / 8 MiB, tool = 1 for SRT/RIST):

| Quantity | Fit | R2 | Max residual |
|---|---|---|---|
| CPU mean | `66 m + 7.73 m x Mb/s` | 0.944 | 47 m |
| CPU peak (max 10-min sample) | `61 m + 8.74 m x Mb/s` | 0.950 | 52 m |
| Memory, anon mean | `55.4 Mi + 1.056 x ring + 6.8 Mi x tool` | 0.995 | 14 Mi |
| Memory, `memory.current` max | `60.6 Mi + 1.062 x ring + 9.8 Mi x tool` | 0.995 | 14 Mi |

Interpretation: the memory intercept (55 Mi) is just the supervisor + tracker (48 MiB) plus about 7 MiB; the design's `100 + 15 + 40` double counted the supervisor and overshot the fixed part by about 100 MiB per pod. The ring coefficient 1.06 matches the design's 1.0. The CPU is not well predicted by bitrate alone (R2 0.94): at 20 Mb/s the pods use 174-182 m (NEWS1 SRT), 206 m (`hbo`) and 232-239 m (`sports1`, `hallmark`, `apbio-tsoverhttp`, vDCM); the residual is content dependent (see section 4).

Proposed requests (cover the measured 24 h maximum of every one of the 13 probes with margin >= 0):
- CPU request `75 m + 9 m x Mb/s` (margins over the 24 h peak sample: 0-70 m; tsn 525 m vs 501 m peak). No CPU limit, as in the plan.
- Memory request `75 Mi + 1.06 x ring + 10 Mi x tool` (margins over `memory.current` max: 1-24 Mi). Limit stays request + the existing 256 MiB receive queue + 256 MiB thumbnail headroom.
- Supervisor: 48 MiB per pod (34.7 + 13.3) is above the design's 30 MiB threshold for the `inline` fallback; decision for cycle 14 stays as F-T2 (inline, or stop the resource tracker). Dropping the tracker would save 13.3 MiB per pod, 3.1 GiB at 235 pods.

For tsn (50 Mb/s) the new memory request is 472 Mi (deployed 515 Mi); for 20 Mb/s UDP 288 Mi (deployed 328 Mi); CPU rises (tsn 525 m vs 380 m, 20 Mb/s 255 m vs 205 m).

## 6. Revised criteria (proposal for the plan)

| # | Criterion | Revised rule | Observed |
|---|---|---|---|
| 1 | bitrate | unchanged: mean difference < 0.1 % on >= 80,000 aligned seconds | <= 0.0007 %, PASS |
| 2 | cc/tei/sync | multicast exact per hour; SRT/RIST: criterion 5a rule | 0 differing multicast cells; the one SRT cell is within the rule |
| 3 | alarms | code set equal per (source, hour); per code and hour `max(3, 2 %)`; 24 h total `max(3, 1 %)` | PASS (3, 2, 1 worst) |
| 5a | SRT/RIST counters | per hour Skellam 3 sigma or 5 %; 24 h pooled 4 sigma as WARN; dropped 0; unique within 0.01 % | 3 cells beyond 3 sigma, all `lost` of `MAIN`; `MAIN` pooled WARN |
| 5b | RTT | SRT `max(5 %, 0.5 ms)`; RIST informational plus 24 h median `max(50 %, 1.5 ms)` | SRT PASS; RIST not evaluable from the records |
| CPU | receiver CPU vs legacy | per source ratio <= 1.25 and <= +5 points; pooled <= 1.10 | PASS |
| R2 | fit | replace the plan coefficients with section 5 | adopted by the coder/architect |

These are test-method corrections, not loosened product requirements: the probe delivered the same unique packets, bitrate, and error events everywhere.
