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
