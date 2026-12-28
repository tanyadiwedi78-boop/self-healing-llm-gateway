# The deferrable queue, and what a redelivered job must not do

The queue was a Redis list: `RPUSH` to admit, `LPOP` to take. A worker that dies
after the pop takes the job with it. Nothing re-delivers it, no result is ever
recorded, and the caller polls `GET /v1/requests/{id}` until the result TTL runs
out and then gets a `404`. Losing work silently is the worst failure this
gateway has, worse than refusing it, because the caller was told `202`.

The fix is a Redis Stream with a consumer group, and it changes the guarantee
from at-most-once to at-least-once. That trade has to be paid for explicitly.

## The per-job idempotency key

**Decision: a queued job carries its own idempotency key, derived from its
`request_id`, and the worker claims it before the provider call.**

- The key is `gw:job:{request_id}`, where `request_id` is generated once when the
  job is built and never changes across deliveries.
- The claim is `SET NX` with the job's payload recorded, exactly the mechanism
  the HTTP idempotency store uses, and it happens before `handle_chat`.
- If the claim is already held and the stored value is a finished result, the
  worker records that result and acknowledges the entry. No provider call.
- If the claim is held but unfinished, the first delivery is still running
  somewhere. The second delivery acknowledges nothing and returns; the entry
  stays pending until the first one finishes, and `XAUTOCLAIM` will bring it back
  if that worker died.

Without this, a job delivered twice calls the provider twice and bills twice, and
the caller sees whichever result was written last. The caller's own
`Idempotency-Key` header cannot cover it: it is optional, it is scoped to a
different store, and it is not carried into the queued job today.

A redelivered entry is the lease expiring, so the consumer that claims it takes
the job's key over rather than waiting for a dead worker's key to time out. The
idle window (`QUEUE_CLAIM_IDLE_MS`) is the lease: nothing acknowledges the entry
for that long, so the work is treated as abandoned.

The cost is one Redis round trip per job and one key per job for the result TTL.
That is cheap next to a duplicated provider call.

## What the stream adds

- `XADD` on admit, `XREADGROUP` to take work, `XACK` only after the result is
  recorded.
- A consumer that dies holding an entry leaves it in the group's pending list.
  Another consumer's `XAUTOCLAIM` picks it up after `QUEUE_CLAIM_IDLE_MS`.
- Delivery count is the protection against a job that kills every worker that
  touches it: past `QUEUE_MAX_DELIVERIES` it goes to `gw:queue:dead` with a
  reason and is acknowledged, so it cannot loop forever.

## The wait between attempts

A job that still cannot be served used to come back on the next poll, so the
queue retried every `QUEUE_POLL_SECONDS` for as long as the outage lasted. It now
waits its own backoff before the next attempt: the same jittered, doubling wait
the provider retries use (`app/resilience/retry.py::backoff_seconds`), with the
job's attempt count as the exponent and `RETRY_MAX_DELAY_SECONDS` as the cap.

- The wait lives in `gw:queue:delayed`, a sorted set scored by the time the next
  attempt is due. `pop()` moves due jobs back into the stream; removing the
  member is the lock, so two consumers cannot release the same job.
- The attempt count travels in the job, because a retry is a new stream entry
  and the stream's own delivery count starts again at one.
- The job's claim is released before the entry is acknowledged, so a crash
  between the two leaves a job whose next attempt can claim it.

Ordering is not preserved for a job that is retried: it is re-added at the tail.
The old list queue put it at the front; a stream has no front. That is a
deliberate trade for not losing it.
