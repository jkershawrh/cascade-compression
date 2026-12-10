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
commit (`89e81173…`). The attribution is therefore to a **commit**, not to a
release: nothing signs this digest, and the package version string still reads
`0.2.1rc2` although the commit is 29 commits past the tagged `f8bba91`.
`cascade-knowledge` remains on `85704c97…` and is outside the current window,
which is `20261120T212740Z`.

### Correction: the AAP decay budget is now applied, and throughput is unchanged (2026-12-10)

The `aap` instance runs `cascade-oss-acd5367`, an in-cluster build from the same
public repository at commit `acd536705f839be25132db38fa13d6a3c08b0d6c`
(`sha256:b5dafe8f…`), rolled at 2026-12-10T21:29:23Z and available 21:29:45Z with
zero restarts. As with the earlier rebuild, this attributes behaviour to a
**commit**: nothing signs the digest and the package version string is unchanged.
The observation window opens at that roll.

That commit changes which decay rate the archive applies. The `aap` domain pack
had declared a per-class budget (12 / 48 / 168 / 720 h) but no code path consumed
it, so every class decayed at the archive half-life. The pack's block is now read
at `register_domain`, and the archive resolves a rate per memory as signal-type
override, then declared classification rate, then archive half-life.

Measured on the running pod:

- Over 303 s (21:33:01Z→21:38:02Z) strength ratios match the declared budgets:
  `real_incident` 0.9999 for 720 h (expected 0.99992) and `needs_attention`
  0.9995 for 168 h (expected 0.99965). The same measurement under the previous
  code read ≈0.50.
- `decay_evictions_total` is frozen at 162,028 across 21:29:45Z→21:38:16Z; it had
  been rising at ≈13/s before the roll. `avg_strength` moved 0.0728 → 0.1122 in
  that interval.
- All four declared budgets report their `min_strength` as not applied in the
  startup log, which the previous code could not print.

**Limit.** This is a policy-uptake and decay-path result only. It is not a
throughput result: measured over 125.9 s (21:30:15Z→21:32:21Z) the instance
enqueued 81.10/s, dropped 118.99/s, dispatched 0.119/s and classified 0.159/s,
and residency (255.2 s at 21:38:16Z) remains shorter than the oldest queued
signal (510.1 s), so items still age past retention before dispatch. Two archive
labels, `auth_failure` and `network_failure`, match no declared class and continue
to decay at the archive half-life. The roll also cost a booked loss: the last
snapshot preceded termination by up to ~38 s (21:28:56.163Z vs 21:29:23Z), so the
restored archive holds 24,825 of 25,000 entries, the spool was intact at 25,552
rows, and no classification was lost.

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
| Declared decay budgets | On `aap`, archives apply the pack's four declared class budgets: measured ratios 0.9999 at 720 h and 0.9995 at 168 h over 303 s, with decay evictions frozen at 162,028 across a nine-minute window. | One instance, one nine-minute window, attributed to a commit rather than a release. Throughput, retention and dispatch were unaffected. |
