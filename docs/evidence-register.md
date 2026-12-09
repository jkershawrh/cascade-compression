# Public evidence register

## Published release and qualification

The published `v0.2.0` tag points to commit
`6800cd270a5e14cd419c65c760048c3fda8c5617`. Its GitHub release lists one
asset, `cascade_compression-0.2.0-py3-none-any.whl`, with SHA-256
`93582eb2b5e29a14b598be15be7808002439dd9fd6dc786d0b7e7ac88f3950c1`.
The digest identifies the published bytes. Its wheel metadata declares
12 domain plugins and eight collectors. [GitHub release](https://github.com/jkershawrh/cascade-compression/releases/tag/v0.2.0)

**Formal staging qualification is unproven.** The tagged profile declared
`staging_qualified`. CI failed locked dependency installation and the
installed-wheel smoke's seven-domain assertion. Release verification failed
at locked installation, and GitHub skipped the evidence, container and release
jobs. There is no verified, attested `staging_success` handoff binding the
published wheel, source archive, image, SBOM and evaluated run to that commit.
[Tag CI](https://github.com/jkershawrh/cascade-compression/actions/runs/41545535769)
· [Release workflow run](https://github.com/jkershawrh/cascade-compression/actions/runs/41545535005)

The tagged candidate is `v0.2.1rc2` (`37ac406`; engine code identical to
the deployed `f8bba91`) with the `incubating_oss` claim level: frozen
commit, green CI, attested candidate package and image — the release
pipeline ran end-to-end on 2026-11-15. Its engine code ran on a
production cluster's instances from 2026-11-13. **That run was not a
validated soak: see the corrections below.** Staging qualification still
requires independent adjudication, the exact tested artifacts and the
complete attested handoff. `v0.2.1rc1` is superseded.
[Release policy](../RELEASING.md) · [Proof handoff](proof-handoff.md)

### Corrections to the attributed production soak (2026-11-17)

Reviewing the deployment on 2026-11-17 found the 2026-11-13→11-15 run does
not support the "soaked unattended, no data loss" attribution previously
recorded here and in the changelog. Three corrections apply:

1. **The instances were not healthy for the whole window.** One instance
   (`cascade-aap`) had been refusing every `/cascade` batch since
   2026-11-12 with HTTP 503 (a retained classification completion blocked
   admission), held a 27-hour-old ledger-memory head at discovery, and was
   compressing 0% while a collector re-sent the same 2,008-signal batch on
   roughly 12,000 attempts. The other instance had restarted at 13:00 that
   day and refilled its 50,000-event ledger spool within hours.
2. **The window was unobserved.** The status feed had been dead since
   macOS reclaimed `/tmp/cascade_status_v3.py`; the script then exited
   without notifying anyone, and the `/health` endpoint it read reported
   `200 degraded` throughout. "Unattended" was therefore also "unmonitored",
   and no evidence in this window should be read as a demonstration of
   unattended reliability.
3. **A collector batch was lost.** Restarting the AAP collector
   re-initialised its source watermarks at the live database edge, dropping
   the 2,008 retained signals it had been retrying. No ledger or memory
   records were lost; the loss is confined to that un-delivered batch.

**Engine code no longer matches the released candidate.** On 2026-11-17 the
`aap` instance was moved onto an in-cluster binary build that carries four
unreleased fixes on top of `f8bba91` (`feb21d7`, `df284e0`, `0f5142d`,
`1fdc7c5`: compressed and settled state snapshots, promotion off the request
path, and build-context hygiene). Behaviour observed after that point cannot
be attributed to `37ac406`, `f8bba91` or the attested image digest.

**Verdict continuity was reset.** Verdict catch-up had never completed on
either instance (one watermark never advanced from zero; the other was
several days stale), so learned suppression authority could not be earned.
Both watermarks were seeded to fifteen minutes before the fix on
2026-11-17, deliberately skipping the historical verdict backlog. These
instances can no longer be cited as evidence of continuous governed
authority; an evidence run must start from a caught-up, unmodified
deployment of an attested artifact.

### Correction: artifact drift on three of four services (2026-11-20)

The `v0.2.1rc2` attribution below and elsewhere in this register does not
describe what the cluster runs today. Hashing all 119
`cascade_compression/*.py` files inside the running `cascade-k8s`,
`cascade-aap`, and `cascade-memory` containers shows them byte-identical to
commit `36c2566` (also matching `70e2789`) — 14 files newer than `f8bba91` —
while only `cascade-knowledge` (`sha256:85704c97…`) still hash-verifies to
`f8bba91`. The `0.2.1rc1` image tag was rebuilt twice on 2026-11-19 (04:52Z
and 05:13:14Z builds) from a local directory with no git source, and three
services were re-pinned to it, so the digest `85704c97…` no longer identifies
what those pods execute. The current pods started at 2026-11-19T05:23:30Z
(k8s) and 2026-11-20T09:40:43Z (aap), so the ~2.5 days of unattended soak
belong to the previous deployment. Observations recorded against the running
pods after 2026-11-19 are not attributable to `v0.2.1rc2`, `f8bba91`, or the
attested image digest. Re-pinning to `85704c97…` would restore attribution but
restart the pods and the observation window.

**Resolution (2026-11-20T21:20Z).** Re-pinning was rejected: `85704c97…`
predates `2d5dfd4`, which made repeat identity a pack-declared policy instead
of hardcoded Kubernetes object shape, so it would have taken AAP back toward
zero compression along with 13 other reverted files. The three instances were
rebuilt in-cluster from `https://github.com/jkershawrh/cascade-compression.git`
at commit `b097f7e` (BuildConfig `cascade-oss-b097f7e`, digest
`sha256:036319a6…`) and all 119 installed engine files hash-verify to that
commit. The digest method is sha256 over the concatenated bytes of the sorted
`cascade_compression/**/*.py` files (`__pycache__` excluded), computed the same
way for the installed package inside the pod and for
`git archive <commit> cascade_compression`; under it `b097f7e` → `c9f3ea1e…`,
`f8bba91` → `71d44a7a…`, `2439184` → `cf7b5901…` and `f4d4fe6` → `4eb0b7fc…`. An earlier `89e81173…`
figure used a serialization that was not written down, so it is not
reproducible and is replaced by these. The attribution is therefore to a
**commit**, not to a release: nothing signs this digest, and the package
version string still reads `0.2.1rc2` although the commit is 29 commits past
the tagged `f8bba91`.
`cascade-knowledge` remained on `85704c97…` at that point and was outside that window.

### Status (2026-11-23): window closed and the fleet drained

That window closed at **19.0 h** of capture coverage (2026-11-20T21:27:41Z →
2026-11-21T16:30:01Z) with `window_open: false`, not at the planned 24 h: the cluster credential
expired and thirteen consecutive capture slots failed auth. `cascade-k8s` contributed only 7.5 h
(→ 2026-11-21T05:01:02Z), because its Bridge process was replaced at 05:02:08Z and refused every
signal afterwards.

The three instances then moved once more, to commit `2439184` (digest `sha256:a63ff8ed…`, installed
engine digest `cf7b5901…`, pods 2026-11-23T17:38Z, 0 restarts), which carries the admission
repairs made after this incident. The ledger's write path accepted nothing from 2026-11-20T21:32:52Z
(`cascade-aap`; `cascade-k8s` last wrote at 21:31:50Z) until 2026-11-23T20:48:11Z, so `cascade-k8s`
and `cascade-aap` were de-routed from 17:38Z while `/health` reported `ok`. The write path was then
fixed on the ledger side — its database `statement_timeout` set to the engine's own 10 s, which ended
a self-renewing convoy of uncancelled `COUNT(*)` backends — and both spools drained inside two
minutes: `cascade-k8s` 98,000 of 100,000 rows in ~82 s, `cascade-aap` its full 150,000. Both answer
`/ready` 200 and admit again; 29,288 entries landed in the chain between 20:48Z and 20:55Z.

### Status (2026-11-23, later): all four instances are in the chain, and one loss is booked

The fleet then moved once more, to commit `f4d4fe6` (image `sha256:37612282…`, installed engine
digest `4eb0b7fc…`, verified identical inside the running `cascade-memory` and `cascade-k8s`
containers): `cascade-memory` at 22:06:07Z, `cascade-knowledge` at 22:09:04Z, `cascade-k8s` and
`cascade-aap` at 22:21:29Z. **All four now carry `CASCADE_LEDGER_URL` and all four wrote attested
`memory.batch` entries in this pass**, so the previous sentence — that memory and knowledge serve but
are unattested — no longer holds. `cascade-memory` wrote at 22:06:32.062Z, 22:10:37–22:15:17Z and
22:35:08Z; `cascade-knowledge` at 22:09:10.622Z; `cascade-k8s` (under `agent_id`
`cascade-kubernetes`) to 22:37:01Z; `cascade-aap` to 22:37:37Z.

Attaching an instance is not retroactive, and this is the part that has to be stated plainly rather
than folded into a drain figure. Before `cascade-memory` had a destination it checkpointed nothing,
because every checkpoint trigger was gated on a ledger handoff; it held 287 audit events, 144
federated memories and 143 evictions in RAM only. It was attached on the explicit decision to book
the loss rather than wait: the 144 captured memories were exported, re-imported and verified, 19,713
other buffered events drained in 10 `memory.batch` entries, and **the 287 audit events were lost and
are recorded as lost**. Nothing in the chain covers them, and no counter was restated to hide the
gap.

Two further defects were found and closed in the same pass, both recorded in detail in the incident
note rather than here. An aggregator drained only at start-up, because `/memories/import` checkpointed
without handing off; that is fixed in `f4d4fe6` and observed on live federation traffic at 22:15Z
(`pending` stayed 0, batches 16 → 18, receipts 22:15:09.213Z and 22:15:17.202Z). And a 12-minute
federation gap (22:00:33Z–22:12:33Z, feed suspended at an archive bound) was closed by an explicit
wide-`since` export from each source rather than silently skipped.

**The readiness flap is measured, fixed in two passes, and rolled; on the wiring that was in place
until 22:45Z it was an outage, not a nuisance.** `process()` holds `_lifecycle_lock` across its
state checkpoint and `/ready` takes that lock with `blocking=False`, so a probe landing during a
checkpoint returns `503 lifecycle_busy` in ~1 ms. After the `f4d4fe6` roll, `cascade-aap` returned
`503` for 91 % of 4 Hz samples and `cascade-k8s` for 44 %, tracking ingest volume. For roughly ten
minutes `cascade-aap` had no endpoints and refused 31 of 40 Service calls with `ECONNREFUSED` before
recovering on its own. With one replica there is no second endpoint to fail over to, so withdrawal
turns a refusal the engine would have counted and shed into a connection error it never sees.

Readiness was then moved, at 22:45:18Z (`cascade-k8s`) and 22:46:07Z (`cascade-aap`), by a rollout
outside this pass: `/ready` became `/health` with the image and every environment entry unchanged.
The lock collision is not fixed by that. Direct reads of `/ready` at 22:49:56Z still returned
`503 lifecycle_busy` for 100 % of 36 samples on `cascade-aap` and 26 % of 43 on `cascade-k8s`, and
`/health` answers `200` with `ready: true` while `admission.open` is `false`. So the endpoint is no
longer withdrawn — a counted refusal is no longer converted into an uncounted connection error — but
the readiness signal no longer reports the refusal either, and the two restarts did not get the
disk-vs-live check that preceded the earlier roll.

Both defects are now closed in code, and the fix was rolled and measured on 2026-11-24. `9e109ff`
makes the probe a read: `/ready` asks the admission gate, takes no lifecycle lock, never drains or
sheds, and arms the same 2 s drain clock `process()` uses; `/health.ready` becomes
`admission["open"]`, so the two routes cannot disagree in principle. Measured on the pre-fix wiring,
`/health` answered `ready: true` beside `admission.open: false` in 24 of 54 samples on `cascade-aap`
(44.4 %) and 62 of 106 on `cascade-k8s` (58.5 %), both blocked by
`classification_completion_pending`; that contradiction is what the `/ready`→`/health` redirection
was hiding.

The first fix exposed a second defect of the same class under load, and the second commit closes it.
The drain verdict was bound to the exact set of completion ids it was computed over, so every new
completion invalidated it; on a classifier that lands a result faster than the 2 s drain interval
that is every arrival. `/ready` then reported the mirror of the original error — a refusal
`process()` does not make, because `process()` drains inline and proceeds. On `9e109ff`, `/ready`
answered `503` on 28 of 141 samples (20 %) on `cascade-k8s` and 355 of 361 (98.3 %) on `cascade-aap`
while that instance was accepting ~150 signals/s; the kubelet withdrew the `cascade-aap` endpoint at
16:46:48Z for 3 min 20 s (28 probe failures) and it self-recovered at 16:50:08Z. `ab4977a` binds the
verdict to the destination: a failed attempt, no attempt at all, or a success older than 30 s reads
closed, and a new arrival does not. Membership is still reported, as
`classification_completion_gate_covered`, so a verdict that predates the current set remains visible
without being enforced.

Roll timestamps and what each measured: `9e109ff` at 16:16:17Z (`cascade-memory`), 16:19:03Z
(`cascade-knowledge`), 16:40:33Z (`cascade-k8s`), 16:43:06Z (`cascade-aap`); `ab4977a` at 16:56:40Z
(`cascade-aap`) and 16:59:53Z (`cascade-k8s`). On `ab4977a`, `/ready` answered `200` on 321 of 321
samples (120 s at 4 Hz) on `cascade-aap` and 274 of 274 on `cascade-k8s`, with 0 probe/gate
disagreements, 0 `/health.ready` contradictions and no `Unhealthy` event, while
`classification_completion_pending` continued to alternate `0`/`1` — the workload is unchanged; the
report is. The two idle instances, which have no classifier, answered `200` on 120 of 120 and 240 of
240. Measured alone, `/ready` is p50 0.9–1.7 ms and p95 1.0–61 ms on both loaded instances against a
3 s probe timeout. The fleet therefore runs two builds: `9e109ff` on `cascade-memory` and
`cascade-knowledge`, `ab4977a` on `cascade-aap` and `cascade-k8s`.

Every one of those rolls carries the disk-vs-live check the 22:45Z/22:46Z pair did not get: the state
file and spools were read against live counters immediately before the patch and again after.
`cascade-memory` and `cascade-knowledge` moved their archives 49,032 → 49,032 and 9,505 → 9,505 with
`formed_total` and `evictions_total` unchanged. `cascade-aap` and `cascade-k8s` matched disk to live
on `signals_processed` and on the completion journal, but neither could be drained first:
`CASCADE_LLM_QUEUE_FILE` is unset, so `_restore_classifier_work` converts every outstanding id into
a `restart_interrupted` terminal receipt instead of replaying it. That loss is booked from
`classifier_restart_terminal_receipts_evicted`: `cascade-k8s` 306,406 → 328,749 (+22,343 against
22,344 outstanding) and 328,749 → 332,285 (+3,536 against 3,543); `cascade-aap` 764,211 → 815,321
(+51,110 against 51,099) and 815,321 → 855,899 (+40,578 against 38,571, the excess being the ~26 s of
admission between the snapshot and termination). A restart that converts a saturated queue into
counted receipts is a booked loss, not a recovery, and it is recorded as one.

The LLM lane is the remaining limit, and the rolls did not change it. Immediately before the first
roll, `cascade-aap` sat at its 64 MiB byte cap (67,108,777 of 67,108,864 B, 87 B of headroom) with
`llm_dropped_by_severity` `{info 13,057,927, low 505,994, medium 59,879, high 399, critical 17,928}`,
an oldest queued item 2.4 h old, and 0.14–0.38 classified/s against continuous ingress. Clearing the
queue did not change the rate that fills it.

The ledger's read API is still broken: paginated reads return 500 at the 10 s ceiling rather than
hanging, because an unbounded `COUNT(*)` cannot finish over 37.4 M rows. No window is open. Nothing
in this register supports a claim about recovery, drain, or post-restart behaviour — a delivered
backlog is not a recovery measurement — and the ratios recorded before this entry are frozen at their
capture dates.

### Status (2026-12-08): the discard is throughput arithmetic, not a record-shape defect

Both platform instances now run `0073fbb` (image `sha256:604628e1…`), verified in a probe pod started
from that image reference at
`/opt/app-root/lib64/python3.11/site-packages/cascade_compression/classification_completion.py`
(`PER_MEMBER`, `QUAL_GUARD` both present). The change resolves a capacity-evicted completion member
individually instead of discarding the whole record: a dead member is counted as dropped and never
applied, survivors apply, and a record that applied nothing is not counted as a qualification
observation.

**The change is correct and, on `cascade-aap`, it cannot move the applied rate.** A record only has
siblings when coalescing folds byte-identical deliveries, and the fold key excludes `signal_id` and
`_memory_ids` while each member keeps its own target (an unbound signal's content hash is bound to
its own `observation_id`). Reading the durable spools at 2026-12-08T17:11Z: `cascade-aap` held
49,751 of 49,751 single-member entries with `llm_coalesced` at 0, and `cascade-k8s` held 1,798
multi-member entries of 8,617 (525 at 2 members, 776 at 3, 269 at 4, and a tail to 43). So sibling
destruction was real on `cascade-k8s` and absent on `cascade-aap`; the commit that introduced the
change first described it as a 200-member batch destroying `cascade-aap`'s survivors, which is wrong
for that instance, and the message was corrected before the artifact was built (same tree,
`95c50edd…`).

The measured binding constraint is inference throughput, not eviction semantics. Over 302 s
(`cascade-k8s` 17:16:11.7Z→17:21:13.2Z, `cascade-aap` 17:16:18.8Z→17:21:21.1Z): `cascade-aap`
enqueued 18,156, dispatched nothing (`process.dispatched` 400 → 400), counted 18,231 in `llm_dropped`
(buffer byte-cap shedding), completed 25 inferences and **discarded 24 of them at application**
(`llm_classified` 1 → 26, `llm_dropped_target_evicted` 1 → 25); `cascade-k8s` enqueued 1,105,
dispatched nothing (3,061 → 3,061), completed 103 inferences, discarded 115 members and grew its
spool by 574 entries. Both read `llm_inflight` 2 of `llm_max_inflight` 2 at each end of the window.
That counter is not a batch count: `_classify_one_limited` increments it per individual
classification behind a `BoundedSemaphore` sized by `CASCADE_LLM_MAX_INFLIGHT`, so the lane runs two
classifications at a time. At 25 and 103 completions per 302 s across two slots, a completed
classification costs about 24 s on `cascade-aap` and 6 s on `cascade-k8s`, against admission of about
60/s and 3.7/s.

The turnover measurement explains why those results land on dead targets. Between 17:21:38Z and
17:23:08Z (90.3 s) `cascade-aap` formed 6,701 memories (74/s) into an archive holding 9,695–9,994 of
its 10,000 bound, so a memory survives roughly 130 s; `cascade-k8s` formed 320 (3.5/s) into
9,145–9,465, so it survives roughly 2,650 s. Queue residence at the same time was 934–973 s on
`cascade-aap` and 3,681 s on `cascade-k8s` (`llm_oldest_queue_age_seconds`). A completion therefore
arrives roughly 7 archive lifetimes late on `cascade-aap` and 1.4 lifetimes late on `cascade-k8s`.
Holding a target that long would need about 72,000 resident memories on `cascade-aap` (74/s × 973 s)
and 12,900 on `cascade-k8s` (3.5/s × 3,681 s) against the 10,000 bound. That is a capacity decision,
not a repair: the lane completes ~0.08 inferences/s against ~60/s of admission, so a larger bound
only lengthens the residence it must cover, and the backlog is not closed by sizing it.

Both rolls booked zero because the durable spool carried the work, not because nothing was
outstanding. `cascade-k8s` was replaced at 17:13:45Z and ready at 17:14:29Z, `cascade-aap` replaced at
17:14:45Z and ready at 17:15:46Z; `classifier_restart_terminal_receipts_evicted` was 482,725 → 482,725
and 1,163,087 → 1,163,087, with `llm_expired` 0 on both, `write_failures` 0,
`uncommitted_changes` 0 and `adopted_from_unspooled_snapshot` false; the spools reopened holding
9,471 and 49,522 entries. An earlier build of the same tree (`0af1c18`, digest `sha256:19c8c982…`)
had been rolled at 17:04:45Z and 17:06:00Z on the same zero booking, and was replaced nine minutes
later only to keep the deployed image's commit label pointing at a commit that exists; no measurement
here is attributed to it beyond a 122 s sample (17:07:09Z→17:09:11Z) showing the same static
dispatch.

Three things are measured but not explained, and they are recorded as open rather than folded into
the figures above. `process.classified` did not move on `cascade-aap` (+0) while `llm_classified`
moved +25 — `llm_classified` counts an inference when its result is recorded, not when it is applied,
so the per-process counter and the lifecycle counter measure different instants and diverge under
near-total discard. `process.dispatched` did not move on either instance between the two snapshots
despite completions returning, which the batch/replay accounting does not yet account for. And the
inherited backlog is still unclosed: `in_flight` 362,895 with `unattributed` 362,303 on
`cascade-aap`, and 1,932,496 with 1,929,445 on `cascade-k8s`, both `reconciled: false`, carried
across restarts.

No claim follows from this entry about an improved applied rate. On `cascade-aap` the discard ratio
after the roll is unchanged, and the lane is limited by two concurrent classifications at 6–24 s
each, which no completion-layer fix raises. What the entry establishes is narrower: the all-or-nothing
discard destroyed siblings where multi-member records exist (`cascade-k8s`), it did not on
`cascade-aap`, and the reason `cascade-aap` applies almost nothing is that its completions arrive
about seven archive lifetimes after admission. No window is open; the ratios above are single
302-second and 90-second samples at the timestamps given.

### Status (2026-12-09): the snapshot paid for work the spool already held

`cascade-k8s` was crash-looping and starving `/health` because every state write
re-serialized the whole open classification working set, including the rows the durable spool
already owned. The cost was measured before it was changed: two snapshots 34 s apart were
99.89% byte-identical (11 rows added and 34 removed of 87,055), the file was 47.6 MB of JSON
/ 14.26 MB gzipped, and `classifier_work.outstanding` alone was 25.9 MB of it.

Attribution is py-spy only; no writer was inferred from timing. On the roll that paid one
snapshot per verdict poll instead of one per page (`7ce92a7`), 4,797 samples put 42.7% in
`_save_state`, reached 45.7% from `_state_save_tick`, verdict `_commit`/`_checkpoint` 5.7%.
On the memory-handoff roll (`74ddedc`), 12,119 samples put `_save_state` at 35.9%, callers
`_state_save_tick` 66.3%, `_stage_memory_events` 19.2% (from 48.5%), `_run_llm` 6.8%,
verdict `_commit` 4.6% and `_checkpoint` 3.1%. `_run_promotion_cycle` appeared in 2 samples,
so the residual burst was not the promotion cycle.

Four things were fixed at their cause rather than relabelled:

1. **Per-page amplification.** Strict verdict catch-up took a snapshot after every page, so a
   poll of ten pages paid ten writes for one unit of durability. The poll is the unit:
   `_consume_page` only applies rows and `_commit` writes once at EOF, page limit or abort.
   Worst case is two strict snapshots per poll (one when no receipt is minted), and
   `verdict_next_offset` advanced exactly 10,000 per cycle (330,000 → 350,000) as evidence the
   work was still being done, not skipped.

2. **Ack durability.** A completion marker may delete its spool row only after a snapshot that
   actually contains it (`_acked_durable`). An in-memory marker is not durable, so the row
   replays instead: at worst a duplicate classification, never a silent loss. A `close()` flush
   was tried and reverted because it re-recorded an admission whose save had explicitly failed,
   turning a counted loss into phantom work.

3. **The memory handoff.** A snapshot contains a prefix of stream positions, not merely what
   was pending when it was written, so `_handoff_offset + pending` is invariant under a
   transfer and one snapshot licenses many transfers; replay is idempotent through the
   `memory-source:{source_id}` offset in the durable queue. The transfer is capped at the
   covered prefix because transferring beyond what was made durable is wrong, not merely
   wasteful.

4. **The spool index mirror.** A spooled row is replayed from the spool, so the snapshot only
   has to record that its admission was already counted and how many signals the count covered.
   Spooled work is now `work_id → signal count` plus an inflight marker; rows the spool does not
   own are still carried whole. Counts, not identity alone: coalescing folds signals into
   existing rows (3.06 signals per row measured here), and `enqueued` is per signal, so
   membership-only would have undercounted every post-snapshot fold. Measured on the same
   snapshot: 47.6 MB → 26.3 MB of JSON, 14.26 MB → 6.97 MB gzipped.

The write cadence was counted the same way each time — state-file mtime+size polled every
0.25 s over a 330 s window on `cascade-k8s` — and it falls across the four rolls: 57 writes
before any of these fixes, 31 after the verdict fix (`7ce92a7`), 23–25 after the memory
handoff (`74ddedc`), 19 and then 25 in two windows on the `d78917c` pod. The count alone is
not a stable metric: it moves with verdict polls and `_run_llm` traffic, so two windows of the
same build disagree. What is stable is the size of each write and the time spent making it.

After the `d78917c` roll (replaced 2026-12-09T16:46:02Z, pod started 16:47:03Z, 0 restarts
through 17:17Z), the on-disk snapshot is 6.92–7.16 MB instead of ~14.3 MB, its `outstanding`
list is empty, and it records 86,905 spooled work ids covering 265,273 signals with 673
inflight. The image is
`cascade-oss-d78917c@sha256:de24c2141ad1832a54c28b5e89e8e56678fce0d3e27494b6839900123b993d47`,
built by Binary BuildConfig `cascade-oss-d78917c-2` from a `git archive` of commit `d78917c`;
that commit is now on `origin/fix/spool-adoption`, so the running digest traces to a pushed
commit rather than to a local tree.

`/health` was measured twice on that pod. Twenty calls gave 20 of 20 `200` with p50 2.45 ms and
max 101.76 ms. A 200-call run at 50 ms spacing gave p50 1.6 ms, p95 44.33 ms, p99 121.89 ms and
max 133.7 ms, with 8 calls above 50 ms; all 8 read the same state-file mtime (`17:17:55Z`), so
the tail is the snapshot write blocking the loop for roughly 130 ms, not a starved probe.

Attribution on the running `d78917c` pod (py-spy, 100 Hz, 5,784 samples, 120 s) puts 24.0% of
sampled time in the save family, down from 42.7% and then 35.9% on the two preceding rolls
measured the same way, of which 23.4 points are inside `_save_state_locked`. The entry points
are named rather than inferred from gaps: `_state_save_tick` 16.8%, verdict `_checkpoint` 3.3%
and `_commit` 2.2%, `_run_llm` 1.6%, completion `apply` 0.0%. The clock is therefore the largest
single writer but not the whole residual — the short gaps in both windows are verdict and
`_run_llm` saves. The save family is still a quarter of sampled time at 7 MB, and three of the
hottest frames are scans over the 87k open rows (`_expire_durable_locked` 5.7%,
`_llm_oldest_queue_age_seconds` 5.2%, `DurableQueue.expire` 4.6%); both remain open levers, not
things this entry claims to have fixed.

Two bookings are recorded rather than rounded away. The restart inherited
`in_flight` 1,943,274 with `unattributed` 1,940,593 and `reconciled: false`, and those figures
were **identical** before and after the restore, so the new snapshot shape introduced no new
residual. The roll also discarded 830 retained classifications because the classifier identity
is derived from the build, and `dropped` moved +916 across the boot; that is the counted cost
of changing the identity, not work that vanished.

### Status (2026-12-09, later): the count-based restore was read back from a real pair

The `d78917c` pod at 16:47 booted from a snapshot written by the previous build, so it restored the
legacy shape with `outstanding` rows. The new shape — `work_id → signal count`, no `outstanding` —
had never been restored by a real process. Two attempts to verify it outside the cluster are
recorded as void rather than as results: the first copied the spool with `cat` from a live SQLite
file in journal mode `delete` and opened as `database disk image is malformed`; the second
predicted against a snapshot re-copied later than the spool backup it was paired with, so its
"missing 715 / short 531 / dropped +1,503" measured capture skew, not restore behaviour.

The pairs used from that point were taken in one in-pod pass — snapshot first, then `sqlite3`
`backup()` of the spool — with the skew recorded. On the pair at `17:27:08Z` (skew 0.159 s,
`sha256:cf3a0243…`) an independent recomputation from the raw rows and a restore of the same data
agree exactly: 86,846 staged rows and 265,405 signals, identical to the spool copy; 0 missing and
0 short; `enqueued` 10,155,295 + 992 = 10,156,287; `in_flight` 1,945,874 − 2,963 = 1,942,911;
`unattributed` 1,940,593 unchanged. A second restore of the same pair is bit-identical on all six
counters, and 192 tests over the spool, durable-queue, restore and completion paths pass.

One term is not restore arithmetic: the buffer byte cap. `_complete_durable_restore` re-enters RAM
and `_enforce_llm_buffer_limit_locked` sheds to `CASCADE_LLM_BUFFER_BYTES`, which is unset in the
deployment and therefore 128 MiB against 108.0 MiB of spool payload plus per-entry overhead. That
shed books `dropped`, and it is the whole of the residual 568 on that pair (78 on the booked pair,
which sat lower under the cap), with `queued` short by the same count. The cap was left as it is:
the instance had dropped 9.54 M signals lifetime under backpressure, so a deeper buffer would
lengthen the queue and the next replay, not the read rate.

Two limits are recorded with the result. Rows the snapshot does not name are replayed as fresh
admissions — 848 rows / 1,010 signals on the booked pair, plus 39 from folds — but admission
increments `enqueued` before the spool write commits, so those signals are already inside the
snapshot's `enqueued` and each restart over-counts it by that amount, about 0.2% of queue depth.
Counting them stays the conservative choice: a process that died before writing a snapshot leaves
the same shape behind, and the restore cannot tell the two apart. `unattributed` is unmoved
because `queued` rises with it.

The production restart was booked before it was issued. At `17:31:54Z` the pod
`cascade-k8s-7f67d679c9-vg6kf` held a snapshot from `17:31:21Z` (spool backup 0.177 s later,
86,493 rows, `quick_check ok`, `uncommitted_changes` 0), and a dry run of that exact pair
reproduced the booked `enqueued` 10,158,198, `in_flight` 1,942,911, `classified` 279,069 and
`failed` 74,891 exactly. The replacement pod `cascade-k8s-7679d45b76-8x8g2` started
`17:32:30Z`, was ready `17:32:58Z` (28 s) and had 0 restarts through `17:35Z`. It logged zero
`cannot replay` warnings, so every row the snapshot named was found, and `unattributed` was
1,940,593 straight after the restore, identical to before it. The snapshot it wrote at
`17:33:11Z` is 7,103,869 bytes with `outstanding` empty, 86,279 spooled ids carrying integer
counts and 1,386 inflight markers: the new shape, written and read back after a second restart.

The booked cost of exercising it: `dropped` and `dropped_in_flight` each rose 637 between the
booked snapshot and the first post-restart snapshot. The pod log over its first ~100 s records 478
of that as completions whose linked memories had been capacity-evicted before application — 277
records / 445 members discarded whole, plus 33 per-member discards — and the dry run measured 78
as buffer-cap shedding on the same pair. That split is a bound, not an attribution; the live pod
was not instrumented to separate the streams. The 16:47 boot logged none of the eviction-discard
class, which reads as the identity change having discarded that journal wholesale first, rather
than as the class being new.

`/health` on the replacement pod: 60 of 60 `200`, p50 1.96 ms, p95 91.36 ms, max 207.09 ms.

No claim follows from these entries about qualification, and none of these figures is a
qualification of the public artifact.

**Correction to the verdict catch-up cause (2026-12-09).** The sentence that stood here said catch-up
"remains behind by construction (window growth ~222/s against a ~33/s read rate)". Measurement
contradicts that: the lag is not a rate race at all, it is a hard failure. `verdict_catchup_error` is
`HTTPStatusError` on both instances and `verdict_checked_through` is 0, so no page has ever been
committed. The watermarks are frozen at `1796722490721` = `2026-12-08T09:34:50Z` on aap (~33 h behind
at the reading) and `1796756836824` = `2026-12-08T19:07:16Z` on k8s (~23 h), and `verdict_next_offset`
sits at 391,500 and 580,000 respectively — offsets that never advance because every attempt dies
before a commit.

The failure is range width, not volume or paging. Probed from inside the aap pod against the gateway,
a window ending now returns `200` up to 8 h (1 h 3.27 s, 2 h 3.63 s, 4 h 3.82 s, 6 h 5.65 s, 8 h
7.68 s) and `500 Internal Server Error` from 12 h outward (12, 16, 20, 24, 28, 32 h), each failure at
10.02–10.07 s. Reducing `page_size` to 1 does not help and neither does supplying `page_token=391500`;
the failure tracks the span, not the page. The gateway returns the 500 from
`/app/api/gateway.py:355 get_entries` → `_run_sync(c.query_page)` → gRPC `QueryEntries`, which raises
`_InactiveRpcError` with `StatusCode.UNAVAILABLE` and `details = "unavailable"`. There is no timeout
in the gateway code; the database has `statement_timeout = 10s`, and `ledger_entries` is 68,059,125
rows / 149 GB, so the wide-range scan is cancelled server-side at exactly that bound. The gateway logs
the gRPC error but `ledger-core` logs no corresponding line — its only recurring output is
`background verification found invalid chain(s)` (`chains: 7`) every ~6 min.

The consequence is a locked loop rather than a backlog: catch-up asks for `from_ts = watermark` to
`to_ts = now` in a single range, the range only widens as the watermark stays put, and every retry is
therefore larger than the one that just failed. It cannot recover by itself. `_verdict_authority_ready()`
stays false and GCL suppression authority stays closed on these instances. The fix has to shorten the
requested span — chunk to roughly 4–6 h per request with a progress commit after each, opening
authority only at a fresh strict EOF — or make the server-side range query cheap enough to finish
inside the statement timeout. Both are open; neither is in the deployed build.

The statement that dies is the count, not the page. The gateway runs a `COUNT(*)` over the whole
requested range and a `LIMIT/OFFSET` page read on every `/api/entries` call. Run directly against
the database, a 12 h count of `audit.verdict` in that window is cancelled at 10 s while a 4 h count
returned 623,043 rows in 2.54 s, and 1 h / 2 h returned 159,737 and 329,291 in 0.87 s and 1.35 s.
Density at the time of reading was 4,910 verdicts in 60 s (about 82/s), so the ~33 h gap is close to
9.6 M rows and the 12 h count alone is ~3.5 M.

The page read has no index for this access path either. `EXPLAIN` of the exact query shape shows
`Index Scan using idx_ledger_written_ts` with `Filter: entry_type LIKE 'audit.verdict%' AND agent_id =
... AND source_id = ...`, i.e. it walks the window in `written_ts` order and fetches the heap for
every candidate, because the only indexes are single-column (`entry_type`, `agent_id`, `source_id`,
`written_ts`, `(entry_type, chain_position)`, `(entry_type, entry_hash)`, `(entry_type,
idempotency_key)`) and the `entry_type` predicate is a parameterized `LIKE`, which a generic plan
cannot turn into an index range. Measured on a 4 h window with `page_size=500`: offset 0 → 2.95 s,
50,000 → 2.98 s, 200,000 → 3.58 s, 500,000 → 11.43 s, 1,000,000 → 7.73 s with the walk ending (56 of
1,000,056 rows left). So a bounded chunk removes the fatal count, but progress at those offsets is
already brushing the 10 s bound per page and the count is repeated on every page request, which is
what makes the whole walk quadratic in the length of the window.

None of this changes the client-side conclusion — the request must be bounded — but it means
chunking alone converts a hard stall into a very slow crawl: at 500 rows per request and 20 requests
per poll, the 9.6 M-row gap is about 960 polls, each committed with a state save.

**Correction and result: the ledger side was fixed, and the first index shape was wrong.** The fix
that was pursed was both a bounded request span in the client and a covering ledger index. The first
index built, `idx_ledger_agent_source_ts` on `(agent_id, source_id, written_ts, chain_position)`
(5,204 MB, 17 m 47 s), was never chosen by the planner: `EXPLAIN` still showed
`Index Scan using idx_ledger_written_ts` for both the count and the page, because both statements
reference `entry_type`, which that index did not cover. It was replaced by
`idx_ledger_agent_source_ts_cover` on the same prefix with `INCLUDE (entry_type)` (6,406 MB,
20 m 05 s), which the planner chose immediately as an `Index Only Scan`; the first index was then
dropped.

That alone was still not enough. Before a table vacuum the 6 h count took 4.47 s and reported
945,752 heap fetches, because an index-only scan still consults the visibility map and the map was
stale. Autovacuum last ran on `ledger_entries` at `2026-12-08 11:09:09Z`, and its insert scale
factor is 0.2 on 68.1 M rows, so the newest ~85 h of inserts are not visible-mapped. A manual
`VACUUM (VERBOSE, ANALYZE, INDEX_CLEANUP OFF, PARALLEL 2)` took 6 m 09 s and scanned 541,749 of
7,229,617 pages (7.49%), removing nothing; after it the same 6 h count took 2.07 s with 23,241 heap
fetches.

Measured after the vacuum, against the database: 4 h 631,091 rows / 1.61 s, 8 h 1,275,023 / 3.19 s,
12 h 1,788,779 / 5.31 s. A literal 33 h count was still cancelled at 10.02 s. Measured through the
gateway from the `aap` pod, every window now answers: 4 h `200` / 2.19 s (629,854 rows), 8 h `200` /
2.70 s (1,275,779), 12 h `200` / 3.34 s (1,789,491), 33 h `200` / 9.14 s (4,933,587). Before the
vacuum the 8 h, 12 h and 33 h requests all returned `500` at 10.0 s. A page read in a 4 h window
cost 1.01 s at offset 0, 0.79 s at 20,000 and 1.11 s at 50,000, against 2.95 s and 11.43 s at
offset 0 and 500,000 before the work.

The server-side fix is therefore real, but it does not by itself restore authority: at 19:37:27Z
`aap` still held `verdict_watermark` `1796722490721` (`2026-12-08T09:34:50Z`) with
`verdict_catchup_error` changed from `HTTPStatusError` to `page_limit` and `verdict_next_offset`
moved 391,500 → 411,500, i.e. it now advances 10,000 rows per poll through a 33 h gap. `k8s` was
still `HTTPStatusError` at 19:37:29Z on a 23 h gap.

**The remaining limit is consumption rate, and it makes a real gap uncertifiable rather than slow.**
`aap` was then seeded rather than left to crawl. It was scaled to 0; the shutdown save was written
at `19:39:06Z` (7,226,150 B), and a seed pod running as the instance's own UID replaced the
snapshot at 19:41 (7,226,077 B), moving `verdict_watermark` from `1796722490721`
(`2026-12-08T09:34:50Z`) to `1796844381438` (`2026-12-09T19:26:21Z`) with `verdict_cursor` cleared.
The pod returned at 1/1 and the first poll opened a window of 54,573 rows, `[19:26:21 → ~19:41]`.

The seed did not converge, and the measurements show why. `verdict_next_offset` moved 10,000 →
20,000 at `19:48:27Z` → 30,000 at `19:53:04Z` → 50,000 at `20:06:10Z`: exactly one page budget
(20 pages × 500 rows) per `CASCADE_PROMOTION_INTERVAL_SECONDS` (300 s), because the poll was spawned
from the promotion cycle. That is 33 rows/s consumed against 54,573 rows arriving in the 15 min
window, about 60 rows/s. The budget that can ever be certified is `MAX_AGE_MS` (20 min) × 33 rows/s
≈ 40,000 rows, about 11 min of arrival, and each cycle adds ~18,000 rows while removing 10,000. So
the walk falls further behind every cycle, and the window's own `to_ts` is what `MAX_AGE_MS` is
measured against.

The prediction was checked against the instance. At `20:08:41Z` the walk reached the end of its
window and reported `verdict_catchup_error` `stale_coverage`, `verdict_catchup_complete` false,
`verdict_checked_through` 0, and the cursor cleared; the watermark did advance, from
`1796844381438` (`19:26:21Z`) to `1796845334988` (`19:42:14.988Z`), which is the newest row actually
observed. So the client advanced the floor correctly and still could not open authority: on this
build, at this density, no gap wider than about 11 min can certify, because the walk is slower than
the arrival and the freshness gate is measured against a window that keeps receding. Raising the
page budget and giving catch-up its own clock is the response; its measured effect belongs in a
later entry, and `k8s` was left unseeded until that build exists.

### Status (2026-12-09, latest): one build across the fleet, and the roll was booked per instance

Two owner-pushed commits landed on `origin/main` while the branch was being verified: `07f4488`
(no cooling-off period for a false-negative demotion) and `2524d89` (the tier-3 dominant-noise
window). The branch was 13 commits ahead and 2 behind, with only `CHANGELOG.md` overlapping, so
the landing was a real merge rather than the fast-forward that had been planned: `1859391`,
1,730 passed and 3 skipped, pushed. The instance roll was then booked per instance, because the
cost is a property of the instance and not of the build.

`cascade-memory` rolled at `17:47:47Z` and `cascade-knowledge` at `17:48:16Z`. Neither has a spool
file, `classification_completion_pending` was 0 and the buffer empty; knowledge had last written
at `2026-12-01T22:25:28Z`. Booked loss 0. Measured: 0 restarts, zero `cannot replay`, and both
wrote the new shape on the first save with `outstanding` empty.

`cascade-aap` was stopped before it was rolled, so its restore is checkable exactly. The
`44f39ef` snapshot is the legacy shape, with `outstanding` as a list rather than a
`work_id → count` map. The pair at `17:49:54.6Z` (snapshot 9,142,131 B,
`sha256:794130e9…`, spool 78,475,264 B, skew 0.305 s) named 50,424 work ids against 50,424
staged rows: 0 unnamed, 0 missing, 0 short. The scale to 0 completed at `17:53:27Z`, and the
shutdown save moved accounting to `enqueued` 58,100,442 and `dropped` 58,026,467 with 50,363
outstanding entries.

With the pod gone, the final pair was taken from the PVC by a reader pod at `17:54:44.2Z`
(snapshot 9,064,496 B, spool 78,475,264 B, `quick_check ok`, skew 0.331 s). The dry-run harness
was calibrated first by replaying the `17:31` k8s pair, which it reproduced on all seven counters
exactly, and against the final pair it predicted `enqueued` 58,100,442, `dispatched` 392,533,
`classified` 16,691, `failed` 6,601, `dropped` 58,026,663, `in_flight` 369,241 and `unattributed`
368,910. The pod that started at `17:56:13Z` (`cascade-oss-1859391@sha256:a7cf854d…`) was ready
13 s later, and its first `/stats` — read while `process.enqueued` was still 0 — returned those
seven values unchanged. `dropped` exceeded the snapshot floor 58,026,467 by 196, the shed at aap's
64 MiB `CASCADE_LLM_BUFFER_BYTES`, which is the same 196 the dry run measured.

The `VACUUM` ran in the same window, from the reader pod, as `VACUUM INTO` followed by
`integrity_check`, a row-count comparison and an atomic swap: verdict-receipts 8,739,418,112 →
382,300,160 B in 24 s with 511,577 receipts before and after and `ok`; ledger-memory 31,653,888 →
20,480 B; ledger-receipts 15,552,512 → 20,480 B. `/state` went from 8.4 GB to 535 MB, and the
pre-vacuum copies were deleted only after the replacement pod had booted and restored against the
compacted files.

The measurement the window was really for: the `44f39ef` snapshot re-serialized 50,363
spool-owned work items into `outstanding` on every save at 9,064,496 B. The same instance under
this build writes 7,109,189 B, with `spooled` carrying 50,099 integer counts, `spooled_inflight`
275 and `outstanding` empty. That shape was read back at `18:02:11Z` without another restart:
`in_flight` 369,241 identical, `enqueued` +11 from unnamed rows, `dropped` +256 from the cap, and
`unattributed` unmoved.

`cascade-k8s` was rolled without a stop, and that choice cost the exact check. The booked pair at
`18:05:28Z` (skew 0.741 s) held 86,458 staged rows / 263,170 signals, with 295 unnamed rows /
463 signals, 0 missing and 0 short; it predicted `enqueued` 10,174,949, `dispatched` 2,364,808,
`classified` 279,122, `failed` 74,891, `dropped` 9,555,448, `in_flight` 1,942,911 and
`unattributed` 1,940,593. The roll was issued at `18:06:23Z`; the new pod started `18:07:24Z`,
restored at `18:07:36Z`, logged zero `cannot replay`, and held 0 restarts with `/health` 20 of 20
(p50 2 ms, max 164 ms).

Because the old pod was not stopped first, the restore consumed its shutdown save, which
superseded the booked pair, and the replacement pod's first save had already overwritten that
snapshot by `18:08:01Z`. The live counters are therefore the booked prediction plus traffic the
pair never saw, and only the closed flows stay comparable to the booking: `unattributed`
1,940,593 and `failed` 74,891 are unmoved. Backing the process block out of the open flows gives
inherited `enqueued` 10,174,814 (10,175,349 − 535) and `dropped` 9,555,560 (9,555,561 − 1), and
`in_flight` 1,945,818 (1,950,730 − 4,912 dispatched since start, with `classified` and `failed`
still 0) against a process block that reports `inherited_work` 1,945,819 — a one-signal difference
this entry does not explain. `dropped` sits 112 above the booked floor,
the same class as the 478 boot eviction discards booked at the `17:32` boot, and the remainder of
the distance from the booking is ingress received between the pair and the shutdown save. An exact
equality check on a live instance therefore requires stopping it first, as aap was, or capturing
the shutdown save from the PVC before the replacement starts.

The k8s image also carries the two suppression commits. One of them, `07f4488`, changes a
docstring, two tests and `CHANGELOG.md` and touches no runtime path, so it cannot alter
behaviour. The other, `2524d89`, is a real fix: `DominantNoiseSuppressor.process` expired every
`_seen` entry at the 300 s default before consulting a type's own window, so a type holding tier 3
(3,600 s) lost its entry after five minutes and was delivered again.

That fix was observed on the instance for 556 s, sampled ten times between `18:14:05Z` and
`18:23:21Z` at 7.1 signals/s. Nothing was activated in the window: `activated_agents` was empty at
every sample, `contextual_suppressor_count` was 0, and every entry in `top_noise_types` reported
`activated: false`. `pool_low`'s noise count held at exactly 49,313 across all ten samples while
overall `noise` moved 0 → 5. The fix is therefore unreached rather than verified, and the reason
is structural rather than the length of the window: the suppressor holds a type only after
activation, which requires at least 200 classified-noise samples and zero important ones, while
tier 3 requires at least 50,000 noise samples on an already-activated type. The only type with
the volume is `pool_low`, whose restored record is 57,066 samples of which 7,753 are important —
excluded from activation for as long as that record stands, so it can never receive the 3,600 s
window. Until a zero-important type crosses 50,000 samples, tier 3 has no holder on this instance
and delivery counts cannot measure the change.

The same night, aap's `ledger-memory` file reached 8,458,240 B within six minutes of boot and then
held that size, with 2,060 of its 2,065 pages on the freelist, for the next eleven minutes
(`18:12:13Z` to `18:23:21Z`). The post-`VACUUM` regrowth is a working-set high-water mark that the
file reuses, not growth of a backlog, and at 8.5 MB on a 50 Gi volume it does not justify a
scheduled `VACUUM` or another stop.

### Status (2026-12-09, closing): catch-up certifies on both instances, and the withholding is measured

Both instances now run `cascade-oss-7ecc5d6@sha256:5e141169…`. `cascade-aap` was stopped before it
was rolled, so its restore is exact: the image was set at `20:29:17Z` and the pod
`cascade-aap-d84746fd8-vn2sd` was 1/1 at `20:29:44Z` with 0 restarts. Neither deployment sets
`CASCADE_VERDICT_MAX_PAGES`, `CASCADE_VERDICT_PAGE_SIZE`, `CASCADE_VERDICT_MAX_SPAN_HOURS` or a
promotion interval, so both run the shipped defaults — 128 pages of 500 rows, a 4 h span, a 30 s
poll and a 300 s promotion interval; both set only `CASCADE_VERDICT_BOOTSTRAP_HOURS=1`. The page and
span limits resolve through `min(default, env)`, so they can be lowered and never raised, which is
why the 6.12 h cursor below could not be accommodated by lifting the span cap.

aap resumed the interrupted cursor exactly: offset 30,000 of a 101,335-row window,
`1796845334988`→`1796847173122`. Walk 1 picked up at `20:30:12.088Z` and reached the page at offset
101,000 at `20:34:22.256Z`, 203 requests for that window across the interrupted walk and this one,
the first logged at `20:12:54.881Z`. It refused to certify. The window's end was 1,289.1 s old at
EOF, past the 1,200 s gate, so `verdict_catchup_complete` stayed false and
`verdict_checked_through` stayed 0, and the watermark advanced only to `1796847173117`, 5 ms short
of the window end. A resumed walk therefore cannot inherit authority from its own progress.

Walk 2 took the window from `20:12:53.117Z` to `20:35:01.432Z`, 68,844 rows, and paged it in 138
pages between `20:35:02.247Z` and `20:37:05.393Z`: 68,844 rows in 123 s, 560 rows/s. It hit the
128-page ceiling once — `verdict_catchup_error` `page_limit` at offset 64,000, `20:36:41Z` — and
finished on the next poll, because the ceiling bounds one poll rather than one window. The window's
end was 124.0 s old at EOF, the window was certified, `verdict_catchup_complete` became true at
`20:37:17Z`, and `checked_through` reached `1796848501432`. Steady state follows at one poll a
cycle, 1 to 23 pages, with 36.06 s, 34.36 s and 35.65 s between polls. One `window_changed`
occurred — a 2-page window to `20:37:44.336Z`, then a wider window from the same floor to
`20:38:18.499Z`, 23 pages and 11,500 rows, certified at `20:38:27Z` — and it recovered on the first
poll.

`cascade-k8s` could not be restored the same way, and the difference is booked rather than smoothed
over. Its saved cursor was at `page_limit` at `20:43:21Z` — offset 710,000 of 798,977, watermark
`1796756836824` (`2026-12-08T19:07:16Z`) — and 6.12 h wide, past the 4 h span cap that cannot be
raised. Instead of replaying that cursor, the shutdown save written at `20:43:10Z` (6,873,415 B) was
replaced by a seed at `1796848133130` (`20:28:53.130Z`) that cleared the cursor; the seed wrote
6,873,313 B. The range `1796756836824`→`1796848133130`, 25.36 h, holds **3,764,416** verdicts
(`total_count` from the gateway, 4.73 s). Those verdicts were never read and never certified, and
the instance is not cited as continuous authority across that gap.

On the new build from `20:44:54Z`, k8s paged a 47,434-row window in 95 pages between
`20:45:16.109Z` and `20:45:53.973Z` — 37.9 s, 1,252 rows/s — and certified at `20:46:17Z`, with
`checked_through` `1796849115627`. Its watermark `1796849115560` is the newest row it actually
observed, 67 ms before the window end, so the floor advanced to observation and not to the clock.

The aap roll left one accounting residue, and it drained. The pair taken at the roll found 333 spool
rows the snapshot did not name. `_complete_durable_restore` sends any row outside
`_durable_recovered_accounted` through the else branch and counts every signal in it as a fresh
admission, so those 333 were counted rather than lost: an over-count of at most 333 claims, the same
class as the unnamed-row residue booked at `18:05:28Z`. The re-census at `20:56:44Z` (in-pod,
read-only, skew 0.139 s, `quick_check ok`) found 51,037 snapshot ids, 51,037 spool rows and 51,037
signals, with 221 `spooled_inflight`, 0 unnamed, 0 missing and 0 count mismatches; the snapshot was
7,365,400 B (`sha256:5658ff5e68af`) against a 78,475,264 B spool. The residue has fully drained.

The cost of the gate is now measured rather than assumed. `poll()` clears
`_verdict_catchup_complete` on entry and sets it only at a strict EOF from a fresh window, so
suppression authority is off for the whole of every poll. Sampled between `21:04:25Z` and
`21:06:25Z` — 106 samples, about 1.1 s apart — 24 read false, 23% of samples. The two complete false
runs were 16.8 s (`21:04:51.921`→`21:05:08.758`) and 13.3 s (`21:05:40.383`→`21:05:53.687`), and
30.1 s of the 120.0 s measured span is 25%, with `checked_through` advancing at the end of each true
run. Two coarser passes had read 3 of 40 and 4 of 20 false; the finer sample is the figure this
entry stands on. At the current verdict density at least a quarter of wall time is spent without
suppression authority, alternating with the ~35 s poll cycle.

The fleet has exactly two consumers of `audit.verdict`. `cascade-aap` and `cascade-k8s` both page
it; `cascade-memory` (`1790602842935`) and `cascade-knowledge` (`1790602870253`) carry watermarks
from `2026-09-28` with `checked_through` 0 and an empty error, so neither has polled since. That
resolves the interleaved pagination seen between `21:05:45.184Z` and `21:05:46.108Z`, where two
self-consistent chains advanced different floors — `to=1796850338647` on client port 52946 and
`to=1796850345442` on 52948 — from the same egress address. One bridge holds one cursor behind a
non-blocking poll lock, so two distinct floors inside one second require two processes, and the
gateway logs a single egress IP for every in-cluster caller, which is why the source address could
not separate them. The duty cycle above describes aap; k8s withholds authority on its own schedule.

## What the historical evidence supports

| Evidence | Bounded observation | Limit |
|---|---|---|
| Deterministic replay | On 817,479 observations, rc7 retained 748,787 (8.4% suppressed). The simple filter retained 5,930. Of 215 recurring events, the filter missed 145 final counts and rc7 missed zero. | One frozen capture. The metric measures count preservation. Incident outcomes and inference savings were outside the replay. [Case study](case-study-platform-pilot.md) |
| Operational report | A separate pilot summary estimated that ~620K of ~7.4M observations reached inference (~92% avoided). It also reported model-call and shadow-check counters. | Historical estimates and operational observations use their own denominators. Matched cost, incident safety and release effectiveness remain unestablished. [Case study](case-study-platform-pilot.md) |
| Tuning | The platform-context prompt agreed on 125/160 cases (78.1%) with four dangerous classification errors. | Single-reviewer development set reused for tuning. [Case study](case-study-platform-pilot.md) |
| Held-out classification | On 100 cases the classifier got 84/84 needs_attention and 0/16 known_pattern correct, tying the always-needs_attention baseline at 84%. | Document-derived reference labels. No real_incident or routine_noise cases. [Case study](case-study-platform-pilot.md) |
| Domain experiments | BGL 100% anomaly recall. RT-IoT 88.6% attack recall, 0% normal false positives. AI4I value rules 97.3% recall. Backblaze 87.3% failure-day, 86.7% lead-up. Multi-sensory rules resolved the seeded corpus deterministically. Fraud recall 73.6% with rules, 82.5% combined. Satellite holdout recall 43%. | Separate corpora, truth sources and experiments. Each result applies to its tested configuration. |
| Model comparison | Qwen2.5-3B had 100% and 97.4% fact agreement with the 8B comparator on two corpora, 3.7 GB RSS and 1.9× throughput at equal CPU. | Model-to-model agreement measures agreement with a comparator. |
| Engine and governance | Source, schemas and focused tests exercise named mechanisms. Historical pilot observations include shadow rechecks and witnessed authority changes. | A passing check covers the tested revision and behavior. Staging health requires the complete candidate-bound run. [Staging evidence](staging-evidence.md) |
| Historical routing benchmark | The router can consume the sanitized benchmark-shaped corpus in `config/corpora.json` and `data/benchmark_matrix.json`. | Historical context. |
| TCO scenarios | The calculator uses `data/hardware_profiles.json`, `data/model_profiles.json`, `data/workload_profiles.json` and request assumptions. | Synthetic scenarios. Realized savings require observed costs and a matched baseline. |
