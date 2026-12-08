# Governed Transport Boundary v1 — experimental opt-in

Base: v0.4.2 (a99e6df6317651649e6b3cad601c6ea4ec8604f6).

BrowserlessHTTPClient.send_governed reuses existing Direct HTTP.
A single-use GovernedTransportBoundary accepts an explicit synchronous
authority callback. Caller owns authentication, durable commitment and
recovery. Use a dedicated client provisioned by ordinary session setup.
No provider challenge handling or credential changes, no live test here.

The opt-in path checks setup (structural events only, never credential body
or headers), fresh prepare, dispatch, exact prepared generation bytes,
process launch, response identity, one canonical GET and final evidence.
Bodies travel via stdin, not a mutable request file. Controlled processes
disable curl config/retries, refuse redirects, auth refresh, protocol download,
optional refill, handoff and missing-identity recovery. Non-200 fails closed.
Local protocol module must already exist and match the existing reviewed hash.

Raw canonical JSON and normalized conversation view are distinct. This is
a cooperating process contract, not a sandbox, atomic TLS fence, or server
context isolation proof. Size budgets apply to material after acquisition,
not network resource consumption. Failure after launch is ambiguous: no
durable no-retry across instances; caller must persist exact commitment.

Ordinary send retains its historical branch. Actual prepared turns have
extra fields and a separate prepare call: Shell's unprepared-only audit must
be extended before Host connection. Retention and admission remain Host duties.
