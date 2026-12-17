# Changelog

All notable changes are documented here. This project follows Semantic Versioning.

## Unreleased

Found by a 2026-11-17 review of the deployed instances. None of these are in
`v0.2.1rc2`; the deployment carrying them is not attributable to a release.

- Settle concurrent state snapshots and compress them
  (`CASCADE_STATE_COMPRESSION=gzip`). A 50k-memory archive produced a ~123 MB
  snapshot, and every `/cascade` request serialized and wrote it: a
  single-signal POST exceeded 120 s against a 30 s collector client while
  requests queued behind each other. Concurrent callers now share a write
  that already covers their state generation, and the framed snapshot stays
  readable both ways. Suite: 1,559 passed / 7 skipped.
- Run the periodic promotion sweep off the request path, one sweep at a time.
- Scan the corpus before taking the lifecycle lock. `_discover_and_promote`
  held it across the whole analysis, which stalled unrelated requests
  (`/stats` measured 21 s).
- Keep `build/`, `dist/` and `*.egg-info/` out of the image build context.
  A binary build from a working tree holding them installed the previous
  wheel's code and metadata: the image reported `0.2.1rc1` while the tree was
  `0.2.1rc2`, and none of the source changes were present.
- Correct the promotion engine's docstring, which promised "a cooling-off
  period" after a false-negative demotion. There is none: a demoted agent
  stays deactivated until `reactivate()` is called, and the bridge calls it
  only when authority lapses (activation TTL expiry, or restored evidence or
  configuration no longer valid), never after a false-negative withdrawal.
  A regression test pins that elapsed time alone never lifts a demotion.
- Honour the tier-3 dominant-noise window. `DominantNoiseSuppressor` pruned
  every seen entry at the default 300 s window, so a type earning the
  3600 s tier was delivered again after 5 minutes instead of an hour.
  Expiry now keeps entries for the longest window any type holds; each
  lookup still uses that type's own window, so untiered types keep 300 s.
  Behaviour change: tier-3 dominant-noise types are suppressed for the full
  hour (about 12 times fewer deliveries than before). Suite: 1,626 passed /
  7 skipped.
- Bound the verdict catch-up window. Strict catch-up asked for
  `watermark → now` in one range, and the ledger counts the whole range
  before it returns a page, so an instance more than about 8 hours behind
  had every request cancelled at the database's 10 s statement timeout. The
  watermark never advanced, so each retry asked for a wider range than the
  one that had just failed. A request is now capped at
  `CASCADE_VERDICT_MAX_SPAN_HOURS` (default 4), and the floor still advances
  only to the newest row actually observed, so a verdict written with an
  older timestamp and committed late is never skipped. Suite: 1,739 passed /
  3 skipped.
- Give verdict catch-up a page budget and a clock that can outrun arrival.
  Catch-up was spawned from the promotion cycle, which the request path gates
  at `CASCADE_PROMOTION_INTERVAL_SECONDS` (default 300 s), and each poll walked
  at most 20 pages of 500 rows. Measured on the deployed instance on
  2026-12-09, the ledger emitted about 60 verdicts/s while catch-up consumed
  10,000 rows per 300 s (about 33 rows/s): every cycle fell some 8,000 rows
  further behind, and a backlog wider than about 11 minutes could not certify
  inside the 20 minute freshness gate however long it ran. The page budget is
  now 128 pages (64,000 rows, still `min(default, env)` so it can only be
  lowered), and the service starts `start_verdict_poll_timer()`, which polls
  every `CASCADE_VERDICT_POLL_INTERVAL_SECONDS` (default 30) on its own thread
  instead of riding promotion. A larger backlog is cleared in one or two polls.
  Suite: 1,744 passed / 3 skipped.
- Commit a retiring spool row before the snapshot stops naming it. Capacity
  drops, TTL expiry and terminal worker failures retire work by staging the
  spool delete and leaving the commit to the dispatch loop, while
  `_classifier_work_snapshot` derives `spooled` from the RAM queues. A
  snapshot written in that gap named neither the row the spool still held nor
  a journal entry restore could replay it from, so restore read the row as
  work the snapshot had never seen and booked it as a fresh admission:
  `enqueued` counted it a second time and the signal was dispatched again
  after already closing as dropped. Measured at the cascade-aap roll on
  2026-12-09: 333 rows were unnamed and restore counted all 333 again.
  Staged deletes now commit inside the same `_llm_queue_lock` hold that builds
  `spooled`, and a spool that cannot commit withholds the snapshot instead of
  writing an orphan. The opposite order stays booked the way it already was:
  a name whose row is gone closes as `dropped`, the same booking TTL expiry
  uses. Regression tests: `tests/test_spool_orphan_window.py`.
  Suite: 1,748 passed / 3 skipped.
- Refuse classification work that cannot be applied before its memory target
  is evicted. `apply()` was already discarding such work, but only after the
  model had answered, so the cost was paid in full and the loss was booked as
  a classification. Measured on cascade-aap 2026-12-10: 44.7 formations/s
  against a measured 224 s residency, a queue 1,267 s deep, and 54 of 48,273
  completions applied -- every completion in a 121 s window was discarded
  (`llm_classified` and `llm_dropped_target_evicted` both +0.570/s). No
  capacity fixes this: holding the backlog for as long as it takes needs an
  unbounded archive, because the backlog grows at +3.4/s. Two bounds now
  answer it. Admission refuses a normal-lane entry once that lane's own FIFO
  head has already waited longer than the archive's measured residency
  (`CASCADE_LLM_QUEUE_RESIDENCY_FRACTION`, default 1.0; 0 disables), which is
  a measurement of the queue, never a prediction, and fails open while
  turnover is unknown. The priority lane is exempt, and is not used as
  evidence for a normal entry, because it is dispatched ahead of that
  backlog. Dispatch also resolves entries whose linked memories are already
  gone before spending a model call; the eviction is final, since
  `_admit_memory` moves the victim's content hash into the rejection set, so
  the loss is identical and the call is not. Both doors book their refusals
  as queued drops, so the admission identity still closes against
  `enqueued` instead of resurfacing as `unattributed`; the pre-dispatch log
  line is throttled because it fires once per dispatch loop, and the counters
  carry the rate. Regression tests:
  `tests/test_llm_admission_residency.py` (19; 5 fail with either bound
  removed).
- Measure residency from evicted-memory lifetimes, and expose both doors in
  `/stats`. The first roll (cascade-aap 2026-12-10 16:43Z) proved the
  pre-dispatch bound and disproved the residency estimate. Formation arrives
  in bursts there (+262 then +2,015 within 4 s), so `capacity / rate` swung
  across 96.5, 314, 424, 661, 938, 3.96, 330, 91, 432, 663, 930 and 1,091 s
  in 60 s of sampling, and a restart collapsed it to 1.445 s (a 6,900/s
  implied rate) instead of failing open -- a burst drove the budget below the
  queue head and shed fresh, applicable work. Residency is now the median of
  the observed `formed_at`-to-eviction lifetimes of recently evicted memories,
  one sample per eviction (capacity and consolidation eviction alike), so
  arrivals bunching up cannot move it; it stays 0.0 until 64 lifetimes have
  been observed, which keeps admission open after a restart or capacity
  change. `/stats` now reports `llm_shed_target_expired`,
  `llm_shed_target_expired_by_severity` and
  `llm_dropped_dead_target_predispatch`. That roll retired 53,247 members
  before dispatch, but the total was readable only by scraping the throttled
  log lines, because `get_stats()` never exposed the counters the state
  snapshot carried. `/memories/stats` also reports `residency_samples`, so a
  measured residency can be told apart from a fail-open 0.0. Regression
  tests: `tests/test_llm_admission_residency.py` (25; 5 fail with either bound
  removed, 1 with the median replaced by a mean, 1 with capacity evictions
  left unsampled, 1 with the door counters removed from `/stats`).
- Retire spent memories on a clock, so capacity is a real bound. The two
  admission bounds above treat the archive's residency as a fact; the roll
  carrying them measured that the fact was broken. On cascade-aap
  2026-12-10 17:08-17:15Z the archive could neither learn nor forget:
  capacity eviction is strength-ordered (`heapq.nsmallest(key=strength)`) and
  consolidation's boost is capped at 1.0, so 8,862 of 9,270 memories (95.6 %)
  sat at exactly 1.000 and untouched for over a day, none of them ever
  recalled, and none at all in the 60 s-10 min band. The only evictable
  population was the freshly formed 0.1 layer, so a new memory lived 0.118 s
  against a 41.3/s formation rate -- shorter than any recurrence interval, so
  dedupe reinforcement could never rescue it -- and `linked memory evicted
  before application (capacity)` was the normal outcome. Nothing scheduled
  decay: `decay_all` and `decay_all_typed` were called only by tests,
  consolidation only by `POST /consolidate`, and the configured default of
  0.01/h needs 230 h to walk a saturated memory down to the 0.1 layer.
  `MemoryArchive.expire_stale()` now decays every memory by the time that
  actually elapsed since the previous pass and retires what falls below the
  eviction threshold, batched at 1,000 per pass -- below capacity's own
  1,024-per-admission eviction, so capacity stays the binding gate and decay
  decides *which* memory capacity takes, which is now the oldest rather than
  the newest. The bridge runs the pass on its own timer
  (`CASCADE_MEMORY_DECAY_INTERVAL_SECONDS`, default 60, floor 5, 0 disables),
  and the retention target is `CASCADE_MEMORY_DECAY_HALF_LIFE_SECONDS`
  (default 300), read from the environment on every start and never restored
  from a snapshot. The half-life is the whole policy: lifetime is
  `half_life * log2(initial_strength / threshold)`, so an info-severity
  memory (0.1) gets one half-life, a saturated survivor crosses 0.05 in about
  1,290 s, and capacity must be sized from the same budget
  (`capacity >= formation_rate * retention`) or the archive still discards
  evidence the queue has not reached. An explicit per-type `DecayConfig` rate
  outranks the half-life; the config *default* never does. A pass never
  applies a restart's downtime as decay -- the archive never measured it --
  and never removes a memory whose `evicted` audit event the buffer refuses:
  that batch is deferred and reported instead. `/memories/stats` now reports
  `decay_half_life_seconds`, `decay_rate_per_hour`, `decay_passes`,
  `decay_last_pass_at`, `decay_evictions_total` and
  `below_eviction_threshold`; `/stats` reports the policy and the measured
  residency without scanning the archive. Regression tests:
  `tests/test_memory_decay.py` (31). Suite: 1,804 passed / 3 skipped.
- Keep the residency the admission door reads to the lifetimes this instance
  actually observed. Scheduled decay made retention real, and in doing so
  exposed what the measurement had always been reading:
  `_note_eviction_lifetimes_unlocked` samples `now - formed_at` and a restore
  preserves the snapshot's `formed_at`, so retiring restored memories reports
  the snapshot's age as this archive's turnover. On cascade-aap 2026-12-10 the
  pod started 17:47:30Z; at 18:09:54Z `/stats` reported
  `memory_residency_seconds` 128,315 -- 35.6 h on a 1,343 s old process --
  because a decay pass had just retired a batch of restored fossils.
  `llm_admission_wait_budget_seconds` is that number multiplied by
  `CASCADE_LLM_QUEUE_RESIDENCY_FRACTION` (1.0 there), so the door stopped
  refusing: `llm_shed_target_expired` fell to 0 and
  `durable_queue.pending_entries` rose 3,794 -> 23,093 at ~30/s in five
  minutes. Before decay this inversion could not happen, because capacity
  always evicted the fresh 0.1 layer and every sample was a real one. The
  archive now records when it started observing and samples only memories
  formed at or after that instant; restored, federated and handed-off memories
  are excluded, and residency stays 0.0 -- read as "no measurement", failing
  open -- until 64 lifetimes this instance provided have been evicted.
  `/memories/stats` reports `residency_observed_since`, because a 0.0 caused
  by "nothing evicted yet" and one caused by "only restored memories have
  been evicted" are the same number and different problems. The trade is a
  warm-up after every restart: until 64 lifetimes this instance formed have
  been evicted the door stays open, and how long that takes is set by the
  retention policy and the arrival rate, not by an operator knob. That 0.0 is
  the fail-open state to expect, not a fault.
  Regression tests: 3 (2 in `tests/test_llm_admission_residency.py`, 1 in
  `tests/test_memory_decay.py`), each failing with the observation-start guard
  removed. Suite: 1,807 passed / 3 skipped.
- Report the age of the oldest classification work, not the age of the RAM
  window. `_llm_oldest_queue_age_seconds` read only the priority and normal
  buffers, but dispatch slices a fixed batch out at a time
  (`CASCADE_LLM_BATCH` x `CASCADE_LLM_THREADS`, 500 x 3 on cascade-aap), so
  during a backlog the buffers are cleared and refilled around a full spool
  and the reported head is whichever batch is loaded, not the queue's head.
  Four samples on cascade-aap 2026-12-14 between 15:03Z and 15:57Z measured
  reported against spool-head age of 716.1 vs 1,108.0 s, 469.9 vs 807.9 s
  (the reported head covered 509 of 1,404 spooled rows), 541.9 vs 880.0 s,
  and 853.1 vs 1,191.0 s. This is the operator's only view of backlog, and
  it understated the wait by up to 6.5 minutes -- hiding exactly the
  condition admission exists to refuse. `DurableQueue` now publishes
  `oldest_born`: the writers that already recompute the pending totals take
  `MIN(born)` in the same statement, the value is seeded at open, refreshed
  after a sweep that deletes rows, and backed by a `work_born` index, so
  `stats()` stays O(1) and disk-free (its 2026-12-09 exit-137 regression
  test is extended to assert it never touches the connection). The index is
  measured, not assumed: on a copy of the live cascade-k8s spool taken from
  the running pod on 2026-12-14 (777 rows, 171,315,200 B, oldest row 728.8 s)
  `MIN(born)` cost 0.156 ms median without it and 0.010 ms with it, and
  opening the spool plus building the index took 10.7 ms. That query runs
  under the write mutex on every ingress batch, so the scan was serialized
  with every spool write. `/stats` reports
  `llm_buffered_oldest_age_seconds` beside the corrected
  `llm_oldest_queue_age_seconds`, and the LLM summary does the same. With no
  spool there is no durable head and the buffered age is the answer,
  unchanged. Regression tests: 6 in
  `tests/test_queue_expiry_accounting.py`. Suite: 1,810 passed / 7 skipped.
- Serve the route ledger from the running instance (`GET /routes`), with the
  partition check beside it. `get_route_ledger()` existed, but only the CLI
  export could reach it, so a live instance could not be asked where its own
  signals went -- the first question an operator has while reading the
  funnel. The response carries `routes` and `partition`; `partition.complete`
  goes false as soon as a signal was processed and no route recorded it, so a
  shortfall is named instead of rounded away, and `scope` names the base
  (`since_process_start`): `signals_processed` and the route counts both start
  at zero with the process and neither is restored from a snapshot, so a
  restart cannot manufacture a gap and a gap cannot be blamed on one.
- Report discarded critical/high work as a bounded, redacted ledger receipt
  (`queue.drop.v1`). The pre-dispatch purge discards critical/high work along
  with everything else -- cascade-aap, measured 2026-12-14T16:32Z over 3.7
  days since pod start, dropped 2,313,310 members there, and the severity
  counters across every drop path named 47,737 critical and 3,336 high -- and
  that loss existed only as counters inside the process. The drop path runs
  inside every dispatch loop holding the queue lock, so it may only add
  integers: a timer owns the write, at most one receipt per
  `CASCADE_QUEUE_DROP_RECEIPT_INTERVAL_SECONDS` (floor 18 s, 200 an hour, and
  the environment may only lengthen it). The body is counts only -- no signal
  ids, payloads, labels or namespaces -- a fixed set of keys that cannot grow
  with the drop rate. A failed delivery restores the window rather than
  discarding it, and a receipt that cannot be sent keeps climbing in
  `queue_drop_receipt_pending_members` instead of disappearing. `/stats`
  reports `queue_drop_receipts_sent`, `queue_drop_receipts_failed` and
  `queue_drop_receipt_pending_members`; at most one interval of drops is
  unrecorded at a roll, so read `queue_drop_receipt_pending_members` before
  restarting an instance. The channel's counters are per-process: a rising
  `queue_drop_receipts_failed` is a live delivery failure, and a value that
  drops to zero is a restart rather than a recovery. 15 regression tests in
  `tests/test_route_partition_and_queue_drop_receipt.py`. Suite: 1,825 passed
  / 7 skipped.
- Audit the classification spool for rows nothing in the process can reach.
  A row exists in `work` only so dispatch can pick it up, but on cascade-aap
  a row born `2026-12-15T21:11:14Z` was absent from the RAM buffers, the
  in-flight map, the executing set, the completion and ack markers, the
  staged changes, and the state snapshot -- so nothing would ever dispatch it
  and nothing would delete it before its 24 h TTL. Because
  `llm_oldest_queue_age_seconds` is the spool's `MIN(born)`, that one row made
  the instance report 58,596 s of queue age while the next-oldest owned row
  was 32 min old; k8s, with no such row, read 719 s against buffers at 32 s.
  An alarm that is always ringing is not an alarm. The dispatch loop now
  compares the spool table against every ownership set once per
  `SPOOL_OWNERSHIP_AUDIT_INTERVAL_SECONDS` (60 s) and reports `spool_rows`,
  `spool_owned_rows`, `spool_unowned_rows`, `spool_unowned_bytes`,
  `spool_unowned_oldest_age_seconds`, a bounded `spool_unowned_sample` of at
  most 5 ids, `spool_audit_checked_at` and `spool_audit_age_seconds`. The
  audit reports and never reaps: the ownership sets are derived, so a missing
  owner would make real work look unowned, and a report can be wrong without
  losing anything. A failed read leaves the counters `null` with
  `spool_audit_error` set, so an unread spool cannot present itself as a clean
  one, and `_durable_persisted_ids` is deliberately not an owner -- a row on
  disk while the process's claim says otherwise is the case worth seeing.
  `stats()` reads the cached audit only, so the probe path still does no I/O.
  18 regression tests in `tests/test_spool_ownership_audit.py`. Suite: 1,843
  passed / 7 skipped.
- Name the spool rows that a failed classification retains, and stop letting
  them set the queue age. `_run_llm`'s failure path marked the memory `failed`
  and popped the in-flight claim, but left the spool row behind; by contract
  that row is the retry record a restart replays (`restore()` re-admits
  whatever is still in `work`), so deleting it on failure would give up the
  replay -- and `wait_for_llm` would then report complete evidence over
  signals that were never classified. Between the failure and the restart,
  though, nothing in the process could reach the row, so the ownership audit
  reported it as an unexplained orphan and the spool's `MIN(born)` pinned
  `llm_oldest_queue_age_seconds` for its whole 86,400 s TTL. Measured on
  cascade-aap 2026-12-17: `process.failed = 3` against exactly 3 unowned rows,
  cascade-k8s `process.failed = 0` against 0 of 1,245, and a queue age of
  39,517 s against 198 s of buffered work. The failure path now records the
  work id, and the audit reports those rows in their own bucket --
  `spool_terminal_failed_rows`, `spool_terminal_failed_bytes`,
  `spool_terminal_failed_oldest_age_seconds`, a bounded
  `spool_terminal_failed_sample`, plus `spool_live_rows` and
  `spool_live_oldest_age_seconds` for the rows a worker can still pick up.
  `llm_oldest_queue_age_seconds` now follows `live_oldest_born`, so a retained
  row describes itself instead of describing a backlog that does not exist; an
  audit that has not run or that failed still falls back to the raw spool head,
  because an unread spool must not read as an idle one. The rows stay counted
  in `spool_rows` and `pending_entries`, so `wait_for_llm` keeps reporting
  incomplete evidence, and nothing is deleted or re-admitted: the only thing
  pruned is the in-RAM name of a row that has already left the spool. 8
  regression tests in `tests/test_spool_ownership_audit.py`. Suite: 1,851
  passed / 7 skipped.
- Split the target-eviction loss by outlet and by severity.
  `llm_dropped_target_evicted` was one number for two different losses: the
  members the dispatch purge retires before the model sees them, and the
  members `apply()` discards after the model answered because their target
  was capacity-evicted during the wait. Only the second is what keeping a
  target alive would recover, and neither said how much was critical/high
  work. Measured on the fleet 2026-12-17 (40.6 h, receipts plus counters):
  1,025 critical/high members retired pre-dispatch across 48 receipts --
  0.12 % of 838,570 dead-target members -- while the combined counter read
  206,282 on cascade-aap and 44,616 on cascade-k8s since restart, with no
  severity breakdown at all. `/stats` now reports
  `llm_target_eviction_census`: `members_predispatch` (never dispatched),
  `members_postdispatch` (answered, could not apply),
  `members_restore_discard` (a retained record whose target was already gone
  at boot), a per-severity map for each, `members_total`, and
  `members_combined_counter` for the old number. The retention context now
  carries `severity`, so a record speaks for the work it holds; a record
  retained by an older build reads `unknown` rather than being guessed. The
  two live outlets close against the combined counter
  (`predispatch + postdispatch == llm_dropped_target_evicted`), the `restore`
  outlet is reported separately because it was never counted in that total,
  and the census is per process while `members_predispatch_lifetime` resumes
  across a roll. What gets classified and dropped is unchanged. 12
  regression tests in `tests/test_target_eviction_census.py`. Suite: 1,863
  passed / 7 skipped.

## 0.2.1rc1 - 2026-11-12

The rc1 tag is superseded: deploying it reintroduces the admission
deadlock, the ledger receipt poisoning, and the archive saturation
defects fixed in rc2 below. Do not deploy rc1.

## 0.2.1rc2 - 2026-11-15

The rc1 tag points to `efa0c9c`. This candidate is the commit
`f8bba91` plus this version bump — byte-identical engine code to what the
production instances were deployed with from 2026-11-13. Suite: 1,549 passed / 7 skipped.

The 2026-11-13→11-15 window is not a validated soak. A review on
2026-11-17 found one instance rejecting every batch since 2026-11-12, a
27-hour ledger backlog, unmonitored status reporting, and one un-delivered
collector batch lost when its collector restarted. The deployed instances
have since moved onto an unreleased build. See the
[evidence register corrections](docs/evidence-register.md#corrections-to-the-attributed-production-soak-2026-11-17).

- Chunk ledger receipt envelopes below the gateway's 1 MiB content limit
  and drop permanently rejected receipts instead of retrying them forever.
  The ledger gateway answers oversized content with a permanent HTTP 400;
  decision batches with thousands of members built single oversized
  envelopes that poisoned the durable receipt spool — undeliverable under
  the preserve-queued-reject-new policy, pinning the spool at its byte
  bound for two weeks and severing decision-receipt delivery (observed on
  a production deployment since 2026-10-29). Decision and memory-event
  envelopes now chunk with headroom (768 KiB) under distinct idempotency
  keys, and a gateway 400/413 raises `LedgerPermanentRejection`: the drain
  drops the entry with a `ledger_receipts_poisoned` counter and a meta
  signal instead of requeueing it. Regression tests:
  `tests/test_ledger_contract.py::TestByteBoundedEnvelopes`.

- Resolve classification work with evicted member targets as dropped at
  application time, mirroring the restore-time discard. A retained record
  whose destination was capacity-evicted previously stayed pending forever,
  and the admission gate refused every new batch while pending work could
  not complete — collectors retried HTTP 503 for 40+ minutes against an
  otherwise healthy instance (observed on a production deployment,
  2026-11-12). The record is now removed and its unapplied members counted
  as dropped: never a manufactured success, and admission continues.
  Mid-flight eviction inside the application loop keeps the deferral (the
  audit buffer may drain and resume). Regression tests:
  `test_missing_linked_memory_resolves_as_dropped_never_success`,
  `test_runtime_evicted_target_resolves_without_fencing`.

The published tag points to `aba960b88fa2e4e51d34e5f6d1bd618d913a4285`.
Five production-fatal defects found by deploying this candidate are fixed
below; every original safety invariant remains test-pinned and the suite
grew from 1,434 to 1,539 tests.

- Separate learning fences from state-snapshot health. Audit-capacity
  backpressure on a restored archive marked the snapshot unhealthy
  (/health 503), the liveness probe killed the pod, and the restart cycle
  could never drain the backlog — instances with large archives
  crash-looped on every restart (observed on a production deployment,
  2026-11-12). `fence_learning` now withdraws adaptive authority only and
  records a reason; only repeated snapshot write failures mark the snapshot
  itself unhealthy. /health reports a learning fence as HTTP 200
  "degraded" with a `learning_fenced` field, so the instance keeps serving
  while it drains. A classification whose qualification count cannot be
  recorded (learning fenced) now completes with a warning instead of
  raising and fencing the bridge. Regression tests:
  `test_audit_backpressure_withdraws_learning_not_state_health`,
  `test_health_reports_learning_fence_as_degraded_200`.
- Discard retained classification work bound to a different classifier
  identity instead of failing the restore. The identity binds the package
  implementation, so any code change invalidates retained journals from
  previous builds; restarts after an upgrade raised "retained classification
  binding mismatch" and fenced the instance (observed on a production
  deployment, 2026-11-12). A different build is a durable fact, not
  ambiguity: those entries are discarded with a warning — their results are
  not trusted by this build — while tamper evidence (the event_id digest)
  remains fatal. Regression test:
  `tests/test_final_memory_audit.py::test_retained_work_from_a_different_identity_is_discarded_not_fatal`.
- Stop fencing the live bridge when a classification member's linked memory
  was capacity-evicted before application. On archives running at capacity,
  routine eviction between retention and application raised "classification
  application uncertain", degraded /health to 503, and crash-looped the
  instance (observed on a production deployment, 2026-11-12). Application now
  pre-checks destinations all-or-nothing: the work stays pending and the
  caller reports classification_completion_pending backpressure — never a
  manufactured success — while mid-flight eviction inside the application
  loop keeps the uncertainty fence. Regression test:
  `tests/test_final_memory_audit.py::test_runtime_evicted_target_keeps_work_pending_without_fencing`.
- Discard retained classification work whose member targets are absent from
  the restored archive, instead of fencing the restore. Capacity eviction
  between checkpoint and completion leaves the completion journal
  referencing memories the same snapshot no longer contains; the previous
  behavior raised "classification application uncertain" on restart and the
  instance could not start (observed on a production deployment, 2026-11-12).
  The snapshot itself testifies the destination is gone, so those records are
  dropped with a warning and counted as dropped work. Live application keeps
  the stricter uncertainty fence. Regression test:
  `tests/test_final_memory_audit.py::test_evicted_classification_target_abandons_member_without_fencing`.
- Fix `MemoryArchive.stats()` reading `federated_sources` outside the archive
  lock. The unlocked set comprehension over the live `_memories` dict raised
  `RuntimeError: dictionary changed size during iteration` under concurrent
  `store()` traffic, surfacing as intermittent HTTP 500s on `/stats` and
  `/memories/stats` (observed on a production deployment, ~1% of reads with
  a 1s dashboard poll). The whole stats read now holds `self._lock`, matching
  the strengths comprehension. Regression test:
  `tests/test_stats_concurrency.py`.
- Checkpoint final memory labels with their linked classification-update audit
  events. Recover retained results without treating a failed write as completed.
- Consume delayed governance verdicts from a bounded, persisted cursor. In
  strict mode, incomplete catch-up withholds learned suppression authority.

- Set the local candidate to `0.2.1rc1` with the `incubating_oss` profile.
  The corresponding Helm chart version is `0.2.1-rc.1`.
- Correct the public evidence register and pilot claims.
- Repair the project lock and installed-wheel plugin smoke.
  Include NumPy in the dev extra for the head contract tests.
- Require an unambiguous fact response with a JSON boolean `designed`.
  Malformed evidence abstains instead of acquiring a benign label.
- Reuse results only on matching decision evidence and backend settings.
  Changed or lossy queue inputs cannot claim an exact repeat; cache hits
  do not earn a fresh positive qualification sample.
- Preserve severity validity through classification work. An invalid
  severity or unverified restored rule cannot take a healthy-by-spec
  shortcut. Successful value-rule work is counted separately from inference.
- Omit the authorization header on credential-free model endpoints.
  Configured bearer credentials and authentication failures are unchanged.

## 0.2.0 - 2026-11-02

The published tag points to `6800cd270a5e14cd419c65c760048c3fda8c5617`.
Its profile declared `staging_qualified`, but tag CI and release verification
failed. The published wheel has no verified, candidate-bound staging handoff.
[Published wheel SHA-256 and workflow records](docs/evidence-register.md)

### Classification and pilot evidence

- Added platform context to fact extraction and the Kubernetes domain-pack
  prompt. Agreement rose from 41.9% to 78.1% on the 160 tuning cases, with
  four dangerous classifications. On the held-out 100, 84% agreement tied
  the always-needs_attention baseline.
- The earlier rc7 replay retained 748,787/817,479 and preserved the final
  count for all 215 recurring events. The separate ~92% figure was a
  reported estimate of live traffic avoiding inference. [Case study](docs/case-study-platform-pilot.md)

The measurements below describe the historical experiments cited with the tag.

### Value rules (deterministic sensor lanes)

- `ValueRuleAgent` (engine, domain-agnostic): declarative threshold rules
  over structured numeric content fields with derived quantities
  (expression trees), categorical gating, and range/membership ops.
- Healthy-by-spec else labels: covered signal types with no rule match
  resolve deterministically without a model call. 100% deterministic
  resolution on the multi-sensory corpus (1,880 rule + 18,120 else =
  zero model calls).
- AI4I modality boundary closed: 97.3% deterministic recall (the earlier
  91.2% fact-first number was leak-inflated; clean-input fact-first is 0%
  — the modality boundary is total). Backblaze: 87.3% failure-day, 86.7%
  7-day lead-up.

### Sensor adapters (numeric-sense front ends)

- `sensor_fields` module: vibration/acoustic (pure-Python radix-2 FFT),
  force/tactile, proprioception. Validated on the 20K multi-sensory
  corpus: 100% recall, 0% false positives, 57K signals/second.

### Small-model comparison

- The event-lane comparison reported for Qwen2.5-3B: 100% fact-level agreement
  with the 8B on K8s doc-truth, 97.4% on BGL, 3.7GB RSS (5x smaller),
  1.9x faster at equal CPU. granite-3.2-2b rejected (0% fact agreement,
  systematic impact inflation).

### Cross-domain truth measurements

- Network intrusion (RT-IoT2022, 12 classes): fact-first 88.6% attack
  recall, 0.0% normal FP. Dev-fitted single-feature flow rules do not
  transfer (43.5%/73.9%).
- Credit-card fraud (rare-class, 0.173% prevalence): value rules 73.6%
  recall at 76.1% at-prevalence precision; combined 82.5%/78.1%.
- Satellite telemetry (SMAP/MSL): 43% holdout recall — the
  temporal-context boundary (contextual anomalies invisible to
  window-local rules).

### Memory and governance

- Memory durability: SQLite-backed durable memory queue (survives
  restarts), LLM request coalescing (in-flight dedup).
- Digest/RAG surface: memory digests, grounded RAG with canonicalized
  citations, read-only workspace API.
- MCP server: 8 read-only tools (recall, memories_stats, query_memories,
  export_memories, system_perspective, explain_signal, search_knowledge,
  system_narrative). Standalone-file deployment fix (import fallback).
- Truth-regression monitor: weekly CronJob comparing current classifier
  against a frozen baseline.
- Drift-watcher v2: webhook-ready alert channel.

### Documentation and distribution

- Added a quickstart and MCP server documentation to the README.
- Case study published: `docs/case-study-platform-pilot.md` — platform pilot observations.
- Helm chart: version 0.2.0, appVersion 0.2.0.

## 0.2.0rc28 - 2026-10-28

- Template cache: facts are template-intrinsic by default — context
  scoping is now opt-in (`CASCADE_TEMPLATE_CACHE_CONTEXT_KEYS`) and
  separate from the suppression context keys, because context-dependent
  handling belongs to the contextual suppressors downstream. Template
  normalization is a deployment convention
  (`CASCADE_TEMPLATE_CACHE_NORMALIZE=digits|none`): numbers-as-parameters
  for templated event streams, verbatim messages for streams where
  numbers are semantics (amounts, measurements).

## 0.2.0rc27 - 2026-10-28

- Add the template cache: deterministic per-template classification reuse
  in the engine (`CASCADE_TEMPLATE_CACHE=1`). The first occurrence of a
  template pays the generative backend's cost; repeats within the TTL
  are served from cache with full provenance.

