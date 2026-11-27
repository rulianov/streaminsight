# Cycle 30 post-test fixes

- D1 fixed (probe-gateway 1.4.1): group trigger arm returns the flat trigger state plus `group`.
- D3 fixed (monolith 0.21.2): `.file-select` max-width 100% inside `@media (max-width: 600px)`.
- D4 doc only: request modes are `buffer` (default), `record`, `trigger`; code unchanged so single-capture behaviour stays byte-identical (design doc section 6.1).
- D6: none.
- D2 (out of scope): a gateway free-space pre-check could pass `free_bytes` of the capture volume from the probe state
  (probe-worker would publish it in its state document; the gateway reads it from the state KV and compares it with the group's estimate before fan-out).
