# Unified browserless transport

This integration consolidates the tested 0.4.1 transport candidate into the
CWA repository. PR #260 integrated the transport into main; version 0.4.2
is the staged package version. Publication remains a separate release action.

- Canonical persistent final text requires exact submitted-user lineage,
  a completed final assistant message, and strict finality.
- `on_dispatch_identity` is a synchronous pre-generation callback. Failure
  prevents the main generation POST; persistence is the caller's duty.
- `reconcile_stalled_stream=True` is opt-in for an existing persistent ordinary
  text conversation with canonical verification and a bound parent. The
  independent observer uses bounded read-only polling, exact lineage checks,
  activity fences and a second canonical read. No generation replay.
- Canonical reads use bounded 5/10/20 windows when the prefix is explicitly
  missing or a read fails transiently. Contradictory identity is not repaired.
- Existing phase timing diagnostics are retained.

The original CWA test contracts now supply exact dispatch identities and the
observer fixtures use the stricter parent-bound readback interface. The new
negative cases cover contradictory identity, missing finality and cancellation.
No production verification bypass is introduced.
The response-integrity regressions from PR #259 are retained as a separate
suite; the positive canonical fixture now supplies the required explicit stop
marker. The SDK documentation describes both response integrity and opt-in
stream recovery. Ruff changes follow the CI formatter and import diagnostics.

Evidence before promotion: 2766 broad offline cases passed on Linux with the
adapted fixtures; 150 focused cases and 88 subtests passed on Windows. Three
live calls (temporary Instant and two persistent High turns) and a denied
pre-dispatch callback passed. A real stalled stream did not occur in that
smoke; actual stalled-stream recovery remains unexercised live. The integrated transport passed all 16 GitHub CI jobs at the exact PR head
`1289ff8d73fbbd1bf3051dc5dae8e467e3200df0` (run 47627552074).
This is not a claim of server-side tool isolation.
