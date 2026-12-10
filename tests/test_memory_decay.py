"""Retention is scheduled decay, not capacity arithmetic.

Measured on cascade-aap (2026-12-10), the archive could neither learn nor
forget:

* capacity eviction is strength-ordered (``heapq.nsmallest(key=strength)``)
  and consolidation's boost is capped at 1.0, so 95.6 % of the archive sat at
  exactly 1.000 having gone untouched for over a day;
* nothing scheduled decay -- ``decay_all_typed`` was called only by tests and
  consolidation only by ``POST /consolidate`` -- so strength could only rise;
* the only evictable population was the freshly formed 0.1 layer, so a new
  memory lived 0.118 s, shorter than any recurrence interval, and 99 % of
  completed classifications were discarded as
  ``linked memory evicted before application``.

These tests pin the pass that fixes it: decay by measured elapsed time, retire
below a threshold, in a bounded batch, without ever removing a memory whose
eviction could not be recorded.
"""

import json
import logging
import math
from datetime import datetime, timedelta, timezone

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.memory import MemoryArchive
from cascade_compression.cascade.memory_intelligence import (
    DecayConfig,
    MemoryIntelligence,
)
from cascade_compression.domain_plugins import load_domain_plugin
from tests.helpers import make_signal

HALF_LIFE = 300.0


def half_life_hours(seconds=HALF_LIFE):
    return seconds / 3600.0


def age(memory, seconds):
    """Backdate a memory so its lifetime is a known, positive number."""
    formed = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    memory.formed_at = formed.isoformat()
    return memory


class TestDecayArithmetic:
    def test_one_half_life_halves_strength(self):
        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        memory = archive.store(make_signal(severity="critical"), classification="x")
        assert memory.strength == 1.0

        result = archive.expire_stale(half_life_hours())

        assert memory.strength == pytest.approx(0.5, rel=1e-9)
        assert result["decayed"] == 1
        assert result["evicted"] == 0

    def test_rate_is_derived_from_the_half_life(self):
        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        assert archive.decay_rate_per_hour() == pytest.approx(
            math.log(2.0) * 3600.0 / HALF_LIFE, rel=1e-12)

        archive.set_decay_half_life(60.0)
        assert archive.decay_rate_per_hour() == pytest.approx(
            math.log(2.0) * 3600.0 / 60.0, rel=1e-12)

    @pytest.mark.parametrize("bad", [0.0, -1.0, float("inf"), float("nan")])
    def test_half_life_must_be_positive_and_finite(self, bad):
        archive = MemoryArchive()
        with pytest.raises(ValueError):
            archive.set_decay_half_life(bad)

    def test_half_life_is_not_persisted_as_state(self):
        """Policy comes from the operator on every start, not from a snapshot."""
        archive = MemoryArchive(decay_half_life_seconds=900.0)
        archive.store(make_signal(), classification="x")
        restored = MemoryArchive.from_dict(json.loads(json.dumps(archive.to_dict())))
        assert restored.decay_half_life_seconds() == HALF_LIFE

    def test_zero_elapsed_is_a_no_op_and_not_a_pass(self):
        archive = MemoryArchive()
        memory = archive.store(make_signal(), classification="x")
        before = memory.strength

        result = archive.expire_stale(0.0)

        assert memory.strength == before
        assert result["decayed"] == 0
        assert archive.stats()["decay_passes"] == 0
        assert archive.stats()["decay_last_pass_at"] is None

    def test_negative_elapsed_is_refused(self):
        archive = MemoryArchive()
        with pytest.raises(ValueError):
            archive.expire_stale(-1.0)


class TestRetirement:
    def test_retires_only_below_threshold(self):
        """0.1 halves to exactly 0.05, which is not yet spent."""
        archive = MemoryArchive(decay_half_life_seconds=60.0)
        memory = archive.store(make_signal(severity="info"), classification="x")
        assert memory.strength == pytest.approx(0.1)

        first = archive.expire_stale(half_life_hours(60.0))
        assert memory.strength == pytest.approx(0.05)
        assert first["evicted"] == 0

        second = archive.expire_stale(half_life_hours(60.0))
        assert second["evicted"] == 1
        assert archive.size == 0

    def test_retirement_is_recorded_with_a_reason_and_a_lifetime(self):
        archive = MemoryArchive(decay_half_life_seconds=1.0)
        # These memories are backdated, so the archive must have been
        # observing since before they were formed or they are not its
        # turnover. Residency only samples lifetimes this instance provided.
        archive._observing_since = (
            datetime.now(timezone.utc) - timedelta(seconds=600))
        victims = [age(archive.store(make_signal(content={"m": str(i)}),
                                     classification="x"), 120)
                   for i in range(3)]
        for memory in victims:
            memory.strength = 0.01
        archive.drain_events()

        result = archive.expire_stale(half_life_hours(1.0))

        assert result["evicted"] == 3
        events = archive.drain_events()
        assert [e.event_type for e in events] == ["evicted"] * 3
        assert {e.details["reason"] for e in events} == {"decay"}
        # A retirement is the archive's only direct observation of how long a
        # memory lived, so it must feed the same window admission reads.
        assert len(archive._lifetime_samples) == 3
        assert archive.residency_seconds() == 0.0  # below the minimum sample count
        assert archive.stats()["decay_evictions_total"] == 3

    def test_retiring_restored_memories_reports_no_lifetime(self):
        """The incident: 128,315 s of "residency" on a 1,343 s old process.

        A pass retires what the snapshot restored, whose ``formed_at`` came
        from the snapshot. Admission reads residency x fraction as the wait
        it may allow, so the snapshot's age must never become the archive's
        turnover.
        """
        source = MemoryArchive(decay_half_life_seconds=1.0)
        for i in range(3):
            age(source.store(make_signal(content={"m": str(i)}),
                             classification="x"), 86400)
        archive = MemoryArchive.from_dict(source.to_dict())
        for memory in archive._memories.values():
            memory.strength = 0.01

        result = archive.expire_stale(half_life_hours(1.0))

        assert result["evicted"] == 3
        assert len(archive._lifetime_samples) == 0
        assert archive.residency_seconds() == 0.0

    def test_batch_is_bounded_and_the_rest_are_reported(self):
        archive = MemoryArchive(decay_half_life_seconds=1.0)
        for i in range(5):
            memory = archive.store(make_signal(content={"m": str(i)}),
                                   classification="x")
            memory.strength = 0.01
        archive.drain_events()

        first = archive.expire_stale(half_life_hours(1.0), max_evictions=2)

        assert first["evicted"] == 2
        assert first["remaining_below_threshold"] == 3
        assert archive.size == 3

        second = archive.expire_stale(half_life_hours(1.0), max_evictions=2)
        assert second["evicted"] == 2
        assert archive.size == 1

    def test_recurrence_can_rescue_a_memory_before_it_is_spent(self):
        """The capability the archive lost: dedupe within a lifetime.

        Under the old policy a new memory lived 0.118 s, so a signal recurring
        minutes later always formed a new memory -- and the classification of
        the first one was discarded with it. With decay scheduled the memory
        is still there when the recurrence arrives, so `store` reinforces the
        same record instead of forming another.
        """
        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        # Same observation, so the content hash is the same on every arrival.
        recurring = make_signal(content={"m": "recurring"})
        first = archive.store(recurring, classification="x")
        first.strength = 0.1

        # Three recurrences 120 s apart: 0.1 -> 0.085 -> 0.074 -> 0.065.
        for _ in range(3):
            archive.expire_stale(120.0 / 3600.0)
            again = archive.store(recurring, classification="x")
            assert again.memory_id == first.memory_id

        assert archive.size == 1
        assert first.strength > archive._eviction_threshold
        assert first.recall_count == 0  # recurrence, not recall, is the evidence

    def test_capacity_eviction_takes_the_oldest_memory_not_the_newest(self):
        """Decay is what makes a strength-ordered eviction age-ordered.

        Before decay every resident was pinned at its formation strength, so
        the newest arrival was always the unique weakest and always the victim
        (median victim age 1 ms in the reproduction). Decay is what makes an
        older memory weaker than a newer one: every pass lowers whatever is
        resident at the time, so a memory that has lived through more passes
        carries more decay. Here each arrival is followed by one pass, which
        gives five strictly descending strengths, oldest weakest, with the
        ordering produced by the code under test rather than asserted.
        """
        archive = MemoryArchive(max_capacity=5, decay_half_life_seconds=HALF_LIFE)
        formed = []
        for i in range(5):
            formed.append(archive.store(
                make_signal(severity="critical", content={"m": str(i)}),
                classification="x"))
            archive.expire_stale(60.0 / 3600.0)  # one 60 s pass per arrival

        strengths = [m.strength for m in formed]
        assert strengths == sorted(strengths), "oldest must be weakest"
        assert strengths[0] < strengths[-1]

        # One more admission at capacity retires exactly one victim.
        archive.store(make_signal(severity="critical", content={"m": "new"}),
                      classification="x")

        assert archive.get(formed[0].memory_id) is None, "the oldest was evicted"
        assert archive.get(formed[-1].memory_id) is not None, "the newest survived"

    def test_a_saturated_archive_turns_over(self):
        """The production shape: everything pinned at 1.0, nothing evictable.

        With decay scheduled, a full-strength survivor reaches the threshold
        after ``half_life * log2(1.0 / 0.05)`` seconds, so the archive can
        forget and new evidence gets a real lifetime.
        """
        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        saturated = [archive.store(make_signal(content={"m": str(i)}),
                                   classification="x")
                     for i in range(10)]
        for memory in saturated:
            memory.strength = 1.0

        # 4.32 half-lives is where 1.0 crosses 0.05.
        passes = int(math.ceil(math.log2(1.0 / 0.05)))
        for _ in range(passes):
            archive.expire_stale(half_life_hours())

        assert archive.size == 0
        assert archive.stats()["decay_evictions_total"] == 10

    def test_unrecorded_loss_is_deferred_not_taken(self):
        """No audit record, no retirement -- the pass reports it instead."""
        archive = MemoryArchive(decay_half_life_seconds=1.0, audit_backpressure=True)
        memory = archive.store(make_signal(), classification="x")
        memory.strength = 0.01
        archive.drain_events()
        archive._event_max_pending = 0  # every eviction event is refused

        result = archive.expire_stale(half_life_hours(1.0))

        assert result["deferred"] == 1
        assert result["evicted"] == 0
        assert archive.size == 1
        # The decay itself still happened; only the retirement was withheld.
        assert memory.strength < 0.01
        assert archive.stats()["decay_evictions_total"] == 0


class TestPerTypeRates:
    def test_explicit_override_outranks_the_half_life(self):
        config = DecayConfig(default_rate=0.0)
        # 600 s half-life: after the archive's 300 s half-life has passed,
        # this type must have decayed by one half-life, not two.
        config.set_rate("node_notready", math.log(2.0) * 3600.0 / 600.0)

        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        archive.set_decay_config(config)
        fast = archive.store(make_signal(signal_type="pod_crashloop",
                                         content={"m": "fast"}), classification="x")
        slow = archive.store(make_signal(signal_type="node_notready",
                                         content={"m": "slow"}), classification="x")
        fast.strength = slow.strength = 1.0

        archive.expire_stale(half_life_hours())

        # 300 s elapsed: the archive's 300 s half-life halves the untyped
        # memory, the 600 s override only takes the square root.
        assert fast.strength == pytest.approx(0.5, rel=1e-9)
        assert slow.strength == pytest.approx(2 ** -0.5, rel=1e-9)

    def test_the_config_default_rate_is_not_a_retention_policy(self):
        """0.01/h needs 230 h to walk a saturated memory to the 0.1 layer."""
        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        archive.set_decay_config(DecayConfig(default_rate=0.01))
        memory = archive.store(make_signal(signal_type="pod_crashloop"),
                               classification="x")
        memory.strength = 1.0

        archive.expire_stale(1.0)  # one hour = twelve 300 s half-lives

        assert memory.strength == pytest.approx(2 ** -12, rel=1e-9)


class TestDeclaredClassBudgets:
    """A pack's ``decay`` block must reach the archive, or say it did not.

    Measured on cascade-aap (2026-12-10): the AAP pack declared a 720 h budget
    for ``real_incident`` and the archive applied 300 s, because the pack keyed
    by classification and the consumer read only ``decay_overrides`` keyed by
    signal type. Nothing failed and nothing logged; the policy was simply
    unreadable. These tests pin the consumption, the precedence, and the two
    loud refusals that keep the next schema mismatch from being silent.
    """

    AAP_CLASSES = {
        "routine_noise": 12.0,
        "known_pattern": 48.0,
        "needs_attention": 168.0,
        "real_incident": 720.0,
    }

    def archive_for(self, domain):
        intelligence = MemoryIntelligence()
        plugin = load_domain_plugin(domain)
        intelligence.register_domain(domain, plugin.memory_config)
        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        archive.set_decay_config(intelligence.decay_config)
        return archive

    @pytest.mark.parametrize("domain", ["aap", "robotic"])
    def test_a_class_budget_is_read_as_a_half_life(self, domain):
        config = load_domain_plugin(domain)
        intelligence = MemoryIntelligence()
        intelligence.register_domain(domain, config.memory_config)

        for classification, hours in self.AAP_CLASSES.items():
            assert intelligence.decay_config.classification_rate_for(
                classification) == pytest.approx(
                    math.log(2.0) / hours, rel=1e-12)

    def test_the_declared_budget_reaches_the_archive(self):
        """The pass, not just the config object, must honour the class."""
        archive = self.archive_for("aap")
        incident = archive.store(make_signal(content={"m": "incident"}),
                                 classification="real_incident")
        noise = archive.store(make_signal(content={"m": "noise"}),
                              classification="routine_noise")
        incident.strength = noise.strength = 1.0

        archive.expire_stale(1.0)  # one hour

        assert incident.strength == pytest.approx(2 ** (-1.0 / 720.0), rel=1e-9)
        assert noise.strength == pytest.approx(2 ** (-1.0 / 12.0), rel=1e-9)
        # The gap the bug collapsed: 60x between the two declared classes.
        assert incident.strength > noise.strength

    def test_noise_is_retired_while_the_incident_survives(self):
        """Capacity still bounds noise; attention is what outlives it."""
        archive = self.archive_for("aap")
        incident = archive.store(make_signal(content={"m": "incident"}),
                                 classification="real_incident")
        noise = archive.store(make_signal(severity="info", content={"m": "noise"}),
                              classification="routine_noise")
        formed = incident.strength
        archive.drain_events()

        # 24 h: routine_noise (0.1) passes through two half-lives to 0.025.
        result = archive.expire_stale(24.0)

        assert archive.get(noise.memory_id) is None
        assert archive.get(incident.memory_id) is incident
        assert incident.strength == pytest.approx(formed * 2 ** (-24.0 / 720.0), rel=1e-9)
        assert result["evicted"] == 1

    def test_an_unclassified_memory_keeps_the_archive_policy(self):
        """"Not yet classified" is not a statement about importance.

        Classification lands only after the model answers, and in production
        the unclassified layer is ~99.6 % of the archive. It must stay on the
        archive-wide clock rather than inherit some class by accident.
        """
        archive = self.archive_for("aap")
        blank = archive.store(make_signal(content={"m": "blank"}))
        marker = archive.store(make_signal(content={"m": "marker"}),
                               classification="x")
        unknown = archive.store(make_signal(content={"m": "unknown"}),
                                classification="never_heard_of")
        for memory in (blank, marker, unknown):
            memory.strength = 1.0

        archive.expire_stale(half_life_hours())

        for memory in (blank, marker, unknown):
            assert memory.strength == pytest.approx(0.5, rel=1e-9)

    def test_a_signal_type_override_still_outranks_the_class(self):
        """k8s and macos declare types; their behaviour must not move."""
        intelligence = MemoryIntelligence()
        intelligence.register_domain("kubernetes",
                                    load_domain_plugin("kubernetes").memory_config)
        intelligence.decay_config.set_classification_rate("real_incident", 0.0)

        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        archive.set_decay_config(intelligence.decay_config)
        typed = archive.store(make_signal(signal_type="node_notready",
                                         content={"m": "typed"}),
                              classification="real_incident")
        typed.strength = 1.0

        archive.expire_stale(half_life_hours())

        declared = load_domain_plugin("kubernetes").memory_config[
            "decay_overrides"]["node_notready"]
        assert typed.strength == pytest.approx(
            math.exp(-declared * half_life_hours()), rel=1e-9)

    def test_reclassifying_moves_the_memory_to_its_new_budget(self):
        archive = self.archive_for("aap")
        memory = archive.store(make_signal(content={"m": "escalated"}),
                               classification="routine_noise")
        memory.strength = 1.0

        archive.expire_stale(1.0)
        as_noise = memory.strength

        memory.classification = "real_incident"
        memory.strength = 1.0
        archive.expire_stale(1.0)

        assert memory.strength > as_noise

    def test_decay_all_typed_honours_the_class_budget_too(self):
        archive = self.archive_for("aap")
        incident = archive.store(make_signal(content={"m": "i"}),
                                 classification="real_incident")
        noise = archive.store(make_signal(content={"m": "n"}),
                              classification="routine_noise")
        incident.strength = noise.strength = 1.0

        archive.decay_all_typed(hours_elapsed=12.0)

        assert noise.strength == pytest.approx(0.5, rel=1e-9)
        assert incident.strength == pytest.approx(2 ** (-12.0 / 720.0), rel=1e-9)

    def test_a_budget_without_a_half_life_is_refused_out_loud(self, caplog):
        intelligence = MemoryIntelligence()
        with caplog.at_level(logging.WARNING,
                             logger="cascade_compression.cascade.memory_intelligence"):
            intelligence.register_domain("broken", {"decay": {
                "real_incident": {"min_strength": 0.2}}})

        assert intelligence.decay_config.classification_rate_for(
            "real_incident") is None
        assert "half_life_hours" in caplog.text

    @pytest.mark.parametrize("budget", [
        {"half_life_hours": 0}, {"half_life_hours": -1},
        {"half_life_hours": float("nan")}, {"half_life_hours": "12h"},
        "not-a-mapping",
    ])
    def test_an_unusable_budget_degrades_instead_of_crashing(self, budget, caplog):
        """A stale pack must not fence the service at start-up."""
        intelligence = MemoryIntelligence()
        with caplog.at_level(logging.WARNING,
                             logger="cascade_compression.cascade.memory_intelligence"):
            intelligence.register_domain("stale", {"decay": {
                "real_incident": budget}})

        assert intelligence.decay_config.classification_rate_for(
            "real_incident") is None
        assert caplog.text

    def test_an_unapplied_min_strength_is_named_not_ignored(self, caplog):
        """The next field in the same block must not go silently inert."""
        intelligence = MemoryIntelligence()
        with caplog.at_level(logging.WARNING,
                             logger="cascade_compression.cascade.memory_intelligence"):
            intelligence.register_domain("aap", {
                "decay": {"real_incident": {
                    "half_life_hours": 720, "min_strength": 0.2}}})

        # The half-life still lands; only the threshold is unapplied.
        assert intelligence.decay_config.classification_rate_for(
            "real_incident") == pytest.approx(math.log(2.0) / 720.0)
        assert "min_strength" in caplog.text
        assert "does not apply" in caplog.text


class TestObservability:
    def test_stats_report_the_retention_policy_and_its_effect(self):
        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        spent = archive.store(make_signal(content={"m": "spent"}), classification="x")
        spent.strength = 0.01
        archive.store(make_signal(content={"m": "live"}), classification="x")

        archive.expire_stale(half_life_hours())

        stats = archive.stats()
        assert stats["decay_half_life_seconds"] == HALF_LIFE
        assert stats["decay_rate_per_hour"] == pytest.approx(
            math.log(2.0) * 3600.0 / HALF_LIFE, rel=1e-6)
        assert stats["decay_passes"] == 1
        assert stats["decay_last_pass_at"]
        assert stats["decay_evictions_total"] == 1
        assert stats["below_eviction_threshold"] == 0

    def test_counters_are_readable_without_scanning_the_archive(self):
        """/stats is scraped continuously and must not pay a strength scan."""
        archive = MemoryArchive(decay_half_life_seconds=HALF_LIFE)
        memory = archive.store(make_signal(), classification="x")
        memory.strength = 0.01
        archive.expire_stale(half_life_hours())

        counters = archive.decay_counters()

        assert counters["decay_half_life_seconds"] == HALF_LIFE
        assert counters["decay_passes"] == 1
        assert counters["decay_evictions_total"] == 1
        assert counters["decay_last_pass_at"]
        assert counters["residency_seconds"] == 0.0
        # The scan-backed fields stay out of the scrape path.
        assert "below_eviction_threshold" not in counters
        assert "avg_strength" not in counters

    def test_decay_counters_survive_a_round_trip(self):
        archive = MemoryArchive(decay_half_life_seconds=1.0)
        memory = archive.store(make_signal(), classification="x")
        memory.strength = 0.01
        archive.expire_stale(half_life_hours(1.0))

        restored = MemoryArchive.from_dict(json.loads(json.dumps(archive.to_dict())))

        assert restored.stats()["decay_evictions_total"] == 1
        assert restored.stats()["decay_passes"] == 1


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    b = CascadeBridge(llm_url="http://fixture.invalid")
    yield b
    b.close()


class TestTimer:
    def test_half_life_comes_from_the_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
        monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
        monkeypatch.setenv("CASCADE_LEDGER_URL", "")
        monkeypatch.setenv("CASCADE_MEMORY_DECAY_HALF_LIFE_SECONDS", "900")
        b = CascadeBridge(llm_url="http://fixture.invalid")
        try:
            assert b.memory_archive.decay_half_life_seconds() == 900.0
        finally:
            b.close()

    def test_timer_is_started_once(self, bridge, monkeypatch):
        monkeypatch.setenv("CASCADE_MEMORY_DECAY_INTERVAL_SECONDS", "5")
        assert bridge.start_memory_decay_timer()
        assert bridge.start_memory_decay_timer() is False

    def test_timer_can_be_disabled(self, bridge, monkeypatch):
        monkeypatch.setenv("CASCADE_MEMORY_DECAY_INTERVAL_SECONDS", "0")
        assert bridge.start_memory_decay_timer() is False
        assert bridge._memory_decay_timer_started is False

    def test_interval_has_a_floor(self, bridge, monkeypatch):
        """A sub-5 s tick would decay in effectively continuous small steps."""
        monkeypatch.setenv("CASCADE_MEMORY_DECAY_INTERVAL_SECONDS", "0.001")
        assert bridge.start_memory_decay_timer()
        bridge._memory_decay_stop.set()

    def test_close_stops_the_timer(self, bridge):
        assert bridge.start_memory_decay_timer()
        bridge.close()
        assert bridge._memory_decay_stop.is_set()

    def test_a_pass_decays_by_the_time_it_is_given(self, bridge):
        memory = bridge.memory_archive.store(
            make_signal(severity="critical"), classification="x")
        memory.strength = 1.0

        result = bridge.run_memory_decay_pass(HALF_LIFE)

        assert result["decayed"] == 1
        assert memory.strength == pytest.approx(0.5, rel=1e-9)

    def test_a_retiring_pass_marks_state_dirty(self, bridge):
        memory = bridge.memory_archive.store(make_signal(), classification="x")
        memory.strength = 0.01
        before = bridge._state_gen

        result = bridge.run_memory_decay_pass(3600.0)

        assert result["evicted"] == 1
        assert bridge._state_gen > before

    def test_a_decaying_pass_alone_does_not_force_a_snapshot(self, bridge):
        """One interval of lower strengths is not worth a full snapshot write."""
        memory = bridge.memory_archive.store(
            make_signal(severity="critical"), classification="x")
        memory.strength = 1.0
        before = bridge._state_gen

        result = bridge.run_memory_decay_pass(HALF_LIFE)

        assert result["evicted"] == 0
        assert bridge._state_gen == before

    def test_the_retention_knob_survives_a_restore(self, tmp_path, monkeypatch):
        """A restored archive keeps the operator's half-life, not the default."""
        monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
        monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
        monkeypatch.setenv("CASCADE_LEDGER_URL", "")
        monkeypatch.setenv("CASCADE_MEMORY_DECAY_HALF_LIFE_SECONDS", "900")

        first = CascadeBridge(llm_url="http://fixture.invalid")
        try:
            first.memory_archive.store(make_signal(), classification="x")
            assert first._save_state()
        finally:
            first.close()

        restored = CascadeBridge(llm_url="http://fixture.invalid")
        try:
            assert restored.memory_archive.size == 1
            assert restored.memory_archive.decay_half_life_seconds() == 900.0
        finally:
            restored.close()

    def test_stats_expose_the_decay_and_the_residency(self, bridge):
        stats = bridge.get_stats()
        assert stats["memory_decay_half_life_seconds"] == HALF_LIFE
        assert stats["memory_decay_passes"] == 0
        assert stats["memory_decay_evictions_total"] == 0
        assert stats["memory_residency_seconds"] == 0.0
