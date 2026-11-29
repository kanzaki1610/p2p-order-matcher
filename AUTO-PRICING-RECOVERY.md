# Automatic pricing reconciliation

Enabled OKX and MEXC pricing slots now use their existing authenticated,
GET-only recovery routines in the background. This applies independently in
each account schema. No environment variables or API permissions are added.

- Preserve the user's Auto intent; never enable a disabled slot or override
  the global pause. Manual recovery keeps its existing stop-first semantics.
- Ordinary accepted responses still receive immediate readback. Pending work
  is rechecked after 30, 60, 120, 240 and then at most every 300 seconds.
  The per-attempt schedule survives restarts in `pricing_rechecks`.
- After 120 seconds use full recovery, including OKX's unique, authenticated
  replacement discovery and exact amount/limit/budget verification. A timeout
  or malformed response is not evidence that a write failed.
- Do not overwrite the original write error with a subsequent GET failure.
- Clear a lock only with the existing evidence checks. Continue normal fresh
  planning on the next cycle; never replay an uncertain price/quantity request.
- Expired preflight claims may be released only before the durable UNKNOWN
  transition. OKX now conditionally claims that transition to fence stale work.
- OKX uncertain-write alerts allow a three-minute recovery window, then retain
  one warning per request. A warning does not stop background reconciliation.

The recovery button remains optional. Ambiguous IDs, missing evidence, invalid
configuration and insufficient permissions stay blocked and may require an
operator to correct the underlying issue. User-hidden/exhausted advertisements
stay stopped. This does not relax release/payment matching or financial limits.

Validation uses simulated exchange writes/readbacks, including lost replies,
replacement IDs, budget preservation, user stop during readback, and restart
backoff. A successful deployment alone does not prove a live recovery occurred.

## Explicit OKX rate rejection (50011)

An UPDATE_PRICE with a recorded API code 50011 (HTTP 200/400/429), no result
ID, and age at least 120 seconds may reconcile as rejected only when two
owned-ad reads agree and the old fixed-price ad is still at its saved prior
price, different from the requested price. A changed visibility is preserved;
a hidden ad stays hidden with Auto off. Changed snapshots, missing ads, other
429 codes, uncertain transport failures and mismatched pending records remain
locked. The prior request is audited, not replayed.

A durable account-local OKX price-write cooldown lasts 120 seconds after this
rejection/reconciliation. Subsequent ordinary pricing uses a fresh plan and
preflight. Protective hides retain their normal priority. No env vars or API
permissions change. This cannot prevent rate limits imposed by OKX.

Official rate-code reference: https://www.okx.com/docs-v5/en/
