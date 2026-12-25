# StreamInsight

Read `AGENTS.md`: product, where to change what, test and release commands, safety rules.
If `CLAUDE.local.md` exists, read it too (local rules; not in git).

## Asking the user
- Every question must be clear on its own, without reading earlier messages or tool output. Say in plain words
  (1) what you found or what led to the question, (2) what each option does, naming the files, services or
  environments it touches, (3) what you recommend and why, and (4) what happens if nothing is decided.
  Explain or avoid project shorthand (cycle numbers, internal service names, abbreviations).
