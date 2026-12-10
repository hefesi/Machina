from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from machina import (
    AutonomyContext, AutonomyController, IntegrityError, InternalDeliberator,
    PersistentGoalStore, VirtualBrain, HomeostaticProposal, SelfHistoryInfluence, SelfStateTransition,
    MotivationSystem, MotivationalDrive,
)


class FailingExecutor:
    def execute(self, intent):
        raise RuntimeError("tool is unavailable")


class CountingExecutor:
    """External-effect stand-in which honors the ActionIntent idempotency key."""

    def __init__(self) -> None:
        self.calls: dict[str, int] = {}

    def execute(self, intent):
        self.calls[intent.id] = self.calls.get(intent.id, 0) + 1
        return {
            "status": "succeeded",
            "actual_action": {"action": intent.data["action"]},
            "observed_result": {"call_count": self.calls[intent.id]},
            "errors": [],
            "side_effects": [],
            "executed_at": "2026-01-01T00:00:00+00:00",
            "evidence": [{"executor": "counting", "intent_id": intent.id}],
        }


class VirtualBrainLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "brain.sqlite"

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_invalid_injected_components_fail_before_opening_event_store(self) -> None:
        invalid_configurations = (
            {"motivation_system": object()},
            {"homeostatic_regulator": object()},
            {"causal_experiment_store": object()},
        )
        for index, configuration in enumerate(invalid_configurations):
            with self.subTest(configuration=tuple(configuration)):
                database_path = self.database_path.with_name(f"invalid-{index}.sqlite")
                with self.assertRaises(TypeError):
                    VirtualBrain(database_path, **configuration)
                self.assertFalse(database_path.exists())

    def test_later_store_failure_closes_previously_opened_brain_stores(self) -> None:
        from unittest.mock import patch
        from machina.curiosity import CuriosityInvestigationStore
        from machina.event_store import EventStore

        curiosity_path = self.database_path.with_name("rollback-curiosity.sqlite")
        fragment_path = self.database_path.with_name("rollback-fragments.sqlite")
        with patch(
            "machina.brain.FragmentMemory",
            side_effect=RuntimeError("simulated fragment-store initialization failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated fragment-store"):
                VirtualBrain(
                    self.database_path,
                    curiosity_investigation_path=curiosity_path,
                    fragment_memory_path=fragment_path,
                )

        # Both earlier stores must have released their SQLite handles, so a
        # fresh owner can immediately reopen them after constructor rollback.
        event_store = EventStore(self.database_path)
        curiosity_store = CuriosityInvestigationStore(curiosity_path)
        curiosity_store.close()
        event_store.close()

    def test_constructor_rollback_preserves_primary_error_and_continues_cleanup(self) -> None:
        from unittest.mock import patch
        from machina.curiosity import CuriosityInvestigationStore
        from machina.event_store import EventStore

        curiosity_path = self.database_path.with_name("rollback-cleanup-curiosity.sqlite")
        original_close = CuriosityInvestigationStore.close

        def close_then_fail(store):
            original_close(store)
            raise RuntimeError("secondary cleanup failure")

        with patch.object(CuriosityInvestigationStore, "close", close_then_fail):
            with patch(
                "machina.brain.FragmentMemory",
                side_effect=RuntimeError("primary initialization failure"),
            ):
                with self.assertRaisesRegex(RuntimeError, "primary initialization failure"):
                    VirtualBrain(
                        self.database_path,
                        curiosity_investigation_path=curiosity_path,
                        fragment_memory_path=self.database_path.with_name("unused-fragments.sqlite"),
                    )

        event_store = EventStore(self.database_path)
        curiosity_store = CuriosityInvestigationStore(curiosity_path)
        curiosity_store.close()
        event_store.close()

    def test_close_attempts_every_owned_store_after_a_cleanup_failure(self) -> None:
        from unittest.mock import patch
        from machina.curiosity import CuriosityInvestigationStore
        from machina.event_store import EventStore
        from machina.fragment_memory import FragmentMemory

        curiosity_path = self.database_path.with_name("close-curiosity.sqlite")
        fragment_path = self.database_path.with_name("close-fragments.sqlite")
        brain = VirtualBrain(
            self.database_path,
            curiosity_investigation_path=curiosity_path,
            fragment_memory_path=fragment_path,
        )
        original_fragment_close = FragmentMemory.close
        original_curiosity_close = CuriosityInvestigationStore.close
        original_event_close = EventStore.close

        def close_then_fail(close_method, resource):
            close_method(resource)
            raise RuntimeError("simulated close failure")

        with patch.object(
            brain.fragment_memory, "close",
            side_effect=lambda: close_then_fail(original_fragment_close, brain.fragment_memory),
        ) as fragment_close:
            with patch.object(
                brain.curiosity_store, "close",
                side_effect=lambda: close_then_fail(original_curiosity_close, brain.curiosity_store),
            ) as curiosity_close:
                with patch.object(
                    brain.store, "close",
                    side_effect=lambda: close_then_fail(original_event_close, brain.store),
                ) as event_close:
                    with self.assertRaisesRegex(RuntimeError, "simulated close failure"):
                        brain.close()

        fragment_close.assert_called_once()
        curiosity_close.assert_called_once()
        event_close.assert_called_once()
        event_store = EventStore(self.database_path)
        curiosity_store = CuriosityInvestigationStore(curiosity_path)
        fragment_memory = FragmentMemory(fragment_path)
        fragment_memory.close()
        curiosity_store.close()
        event_store.close()

    def test_evaluated_explicit_fulfillment_updates_motivation_once_across_restart(self) -> None:
        def make_motivation():
            return MotivationSystem(drives=[
                MotivationalDrive(
                    "curiosity", level=0.8, setpoint=0.2,
                    recovery_rate=0.0, relief_gain=0.25,
                )
            ])

        original_motivation = make_motivation()
        brain = VirtualBrain(self.database_path, motivation_system=original_motivation)
        cycle_id = brain.start_cycle(
            "An observed outcome.",
            {
                "description": "Evaluate a curiosity task.",
                "motivational_fulfillment": {"curiosity": 0.8},
            },
        )
        self.assertIsNone(brain.advance(cycle_id, stop_after="motivation.feedback_applied"))
        self.assertEqual(1, brain.motivation_system.timestep)
        self.assertAlmostEqual(0.6, brain.motivation_system.drives["curiosity"].level)
        self.assertIs(original_motivation, brain.motivation_system)
        feedback_events = [
            event for event in brain.store.events_for_cycle(cycle_id)
            if event.event_type == "motivation.feedback_applied"
        ]
        self.assertEqual(1, len(feedback_events))
        brain.close()

        restarted = VirtualBrain(self.database_path, motivation_system=make_motivation())
        result = restarted.resume(cycle_id)
        self.assertEqual("completed", result.status)
        self.assertEqual(1, restarted.motivation_system.timestep)
        self.assertAlmostEqual(0.6, restarted.motivation_system.drives["curiosity"].level)
        feedback_events = [
            event for event in result.events
            if event.event_type == "motivation.feedback_applied"
        ]
        self.assertEqual(1, len(feedback_events))
        self.assertEqual(
            {"curiosity": 0.8},
            feedback_events[0].artifact.data["fulfillment"],
        )
        self.assertTrue(restarted.audit_cycle(cycle_id).valid)
        restarted.close()

    def test_failed_action_does_not_apply_predeclared_fulfillment(self) -> None:
        motivation = MotivationSystem(drives=[
            MotivationalDrive("curiosity", level=0.7, setpoint=0.2, recovery_rate=0.0)
        ])
        brain = VirtualBrain(
            self.database_path,
            motivation_system=motivation,
            action_executor=FailingExecutor(),
        )
        result = brain.run_cycle(
            "Observation",
            {
                "description": "Attempt a task that fails.",
                "motivational_fulfillment": {"curiosity": 1.0},
            },
        )
        feedback = next(
            event.artifact for event in result.events
            if event.event_type == "motivation.feedback_applied"
        )
        self.assertFalse(feedback.data["success"])
        self.assertEqual({"curiosity": 1.0}, feedback.data["requested_fulfillment"])
        self.assertEqual({}, feedback.data["fulfillment"])
        self.assertAlmostEqual(0.7, brain.motivation_system.drives["curiosity"].level)
        brain.close()

    def test_motivation_does_not_infer_fulfillment_from_success(self) -> None:
        motivation = MotivationSystem(drives=[
            MotivationalDrive("curiosity", level=0.7, setpoint=0.2, recovery_rate=0.0)
        ])
        brain = VirtualBrain(self.database_path, motivation_system=motivation)
        result = brain.run_cycle("Observation", {"description": "Task completed."})
        feedback = next(
            event.artifact for event in result.events
            if event.event_type == "motivation.feedback_applied"
        )
        self.assertTrue(feedback.data["success"])
        self.assertEqual({}, feedback.data["fulfillment"])
        self.assertAlmostEqual(0.7, brain.motivation_system.drives["curiosity"].level)
        brain.close()

    def test_complete_loop_is_durable_and_causally_connected(self) -> None:
        brain = VirtualBrain(self.database_path)
        result = brain.run_cycle(
            "Water boils at 100 C at standard pressure.",
            "Record the observation safely.",
        )

        self.assertEqual(result.status, "completed")
        self.assertIsNotNone(result.experience_id)
        self.assertIsNotNone(result.model_update_id)

        event_types = [event.event_type for event in result.events]
        expected = [
            "observation.received",
            "goal.activated",
            "cycle.started",
            "workspace.updated",
            "memory.retrieval_requested",
            "memory.retrieved",
            "cognition.requested",
            "cognition.completed",
            "workspace.cognition_updated",
            "decision.requested",
            "decision.made",
            "action.intent_created",
            "action.execution_started",
            "action.result",
            "experience.created",
            "memory.episode_recorded",
            "evaluation.completed",
            "learning.proposed",
            "consolidation.validated",
            "memory.consolidated",
            "model.updated",
            "cycle.completed",
        ]
        self.assertEqual(event_types, expected)

        artifacts = {event.artifact.id: event.artifact for event in result.events}
        for artifact in artifacts.values():
            for reference in artifact.input_refs:
                self.assertIn(reference, artifacts, f"missing causal input {reference}")

        brain.store.verify_integrity()
        audit = brain.audit_cycle(result.cycle_id)
        self.assertTrue(audit.valid, audit.errors)
        brain.close()

    def test_memory_is_retrieved_in_a_later_cycle_after_restart(self) -> None:
        brain = VirtualBrain(self.database_path)
        first = brain.run_cycle("Mars is a planet.", "Remember the fact.")
        brain.close()

        restarted = VirtualBrain(self.database_path)
        second = restarted.run_cycle("What is Mars?", "Use relevant memory.")
        retrieval = next(
            event.artifact
            for event in second.events
            if event.event_type == "memory.retrieved"
        )
        self.assertGreaterEqual(len(retrieval.data["memory_ids"]), 1)
        self.assertEqual(first.status, "completed")
        restarted.store.verify_integrity()
        self.assertTrue(restarted.audit_cycle(second.cycle_id).valid)
        restarted.close()

    def test_failed_action_still_becomes_result_experience_and_rejected_learning(self) -> None:
        brain = VirtualBrain(self.database_path, action_executor=FailingExecutor())
        result = brain.run_cycle("Attempt a controlled action.", "Observe failure.")

        action_result = next(
            event.artifact for event in result.events if event.event_type == "action.result"
        )
        experience = next(
            event.artifact for event in result.events if event.event_type == "experience.created"
        )
        validation = next(
            event.artifact
            for event in result.events
            if event.event_type == "consolidation.validated"
        )
        self.assertEqual(action_result.data["status"], "failed")
        self.assertEqual(experience.data["action_result_ref"], action_result.id)
        self.assertEqual(validation.data["status"], "rejected")
        self.assertIsNone(result.model_update_id)
        self.assertIn("memory.episode_recorded", [event.event_type for event in result.events])
        brain.store.verify_integrity()
        self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        brain.close()

    def test_pause_restart_and_resume_do_not_repeat_a_recorded_action(self) -> None:
        executor = CountingExecutor()
        brain = VirtualBrain(self.database_path, action_executor=executor)
        cycle_id = brain.start_cycle("Persist before restart.", "Test resumption.")
        paused = brain.advance(cycle_id, stop_after="action.result")
        self.assertIsNone(paused)
        intent = brain.store.latest_artifact(cycle_id, "action.intent_created")
        self.assertIsNotNone(intent)
        self.assertEqual(executor.calls[intent.id], 1)
        brain.close()

        restarted = VirtualBrain(self.database_path, action_executor=executor)
        result = restarted.resume(cycle_id)
        self.assertIsNotNone(result)
        self.assertEqual(result.status, "completed")
        self.assertEqual(executor.calls[intent.id], 1)
        self.assertIn("cycle.resumed", [event.event_type for event in result.events])
        restarted.store.verify_integrity()
        self.assertTrue(restarted.audit_cycle(cycle_id).valid)
        restarted.close()

    def test_memory_revisions_preserve_the_prior_version_and_provenance(self) -> None:
        brain = VirtualBrain(self.database_path)
        first = brain.run_cycle("A durable fact.", "Remember the same lesson.")
        second = brain.run_cycle("A durable fact again.", "Remember the same lesson.")

        records = [
            event.artifact
            for event in brain.store.all_events()
            if event.event_type == "memory.consolidated"
        ]
        self.assertEqual(len(records), 2)
        first_record, second_record = records
        self.assertEqual(first_record.data["record_version"], 1)
        self.assertEqual(second_record.data["record_version"], 2)
        self.assertEqual(second_record.data["supersedes"], first_record.id)
        self.assertTrue(first_record.source_refs)
        self.assertTrue(brain.audit_cycle(first.cycle_id).valid)
        self.assertTrue(brain.audit_cycle(second.cycle_id).valid)
        brain.close()

    def test_append_only_trigger_and_hash_verifier_detect_tampering(self) -> None:
        brain = VirtualBrain(self.database_path)
        brain.run_cycle("Keep an audit trail.", "Test journal integrity.")
        with self.assertRaises(Exception):
            brain.store._connection.execute("UPDATE events SET event_type = 'tampered'")

        # The trigger blocks normal mutation; verify the independently
        # recomputed chain as well.
        brain.store.verify_integrity()
        brain.close()


    def test_deliberated_cycle_journals_selection_and_completes(self) -> None:
        goal_store = PersistentGoalStore(
            Path(self.temporary_directory.name) / "internal-goals.sqlite"
        )
        deliberator = InternalDeliberator(AutonomyController(), goal_store)
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=deliberator,
        )
        result = brain.run_deliberated_cycle(
            "Internal state: several unresolved questions.",
            AutonomyContext(unresolved_questions=2, cycles_since_reflection=4),
        )
        self.assertEqual("completed", result.status)
        trace = next(
            event.artifact for event in result.events
            if event.event_type == "goal.deliberated"
        )
        self.assertIn("deliberation", trace.data)
        self.assertIn("internal_goal_id", trace.data)
        self.assertEqual("internal_deliberator", trace.producer)
        self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        self.assertEqual(1, goal_store.summary()["active"])
        brain.close()
        goal_store.close()


    def test_homeostatic_proposal_is_journaled_with_deliberation(self) -> None:
        goal_store = PersistentGoalStore(
            Path(self.temporary_directory.name) / "homeostatic-goals.sqlite"
        )
        deliberator = InternalDeliberator(AutonomyController(), goal_store)
        brain = VirtualBrain(self.database_path, internal_deliberator=deliberator)
        proposal = HomeostaticProposal(
            cycle_id="self-cycle-12",
            adjustments={"error_recovery": 0.12},
            deviations={"prediction_error": 0.4},
            persistence={"prediction_error": 3},
            evidence_refs=("step:12",),
            rationale=("prediction error remained above range",),
        )
        result = brain.run_deliberated_cycle(
            "Elevated internal prediction error.",
            AutonomyContext(failed_cycles=1),
            homeostatic_proposal=proposal,
        )
        trace = next(event.artifact for event in result.events if event.event_type == "goal.deliberated")
        self.assertEqual("self-cycle-12", trace.data["homeostatic_regulation"]["cycle_id"])
        self.assertEqual(["step:12"], trace.data["homeostatic_regulation"]["evidence_refs"])
        failure_option = next(item for item in trace.data["deliberation"]["autonomy"]["alternatives"] if item["goal"]["drive"] == "error_recovery")
        self.assertAlmostEqual(0.12, failure_option["score"]["feedback_adjustment"])
        self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        brain.close()
        goal_store.close()


    def test_homeostatic_proposal_cycle_anchors_deliberated_cycle(self) -> None:
        goals = PersistentGoalStore(
            Path(self.temporary_directory.name) / "homeostatic-anchor-goals.sqlite"
        )
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=InternalDeliberator(AutonomyController(), goals),
        )
        proposal = HomeostaticProposal(
            cycle_id="homeostatic-cycle-anchor",
            adjustments={"error_recovery": 0.08},
            deviations={"prediction_error": 0.4},
            persistence={"prediction_error": 3},
            evidence_refs=("telemetry:anchor",),
            rationale=("prediction error remained elevated",),
        )
        try:
            result = brain.run_deliberated_cycle(
                "Review sustained prediction error.",
                AutonomyContext(failed_cycles=1),
                homeostatic_proposal=proposal,
            )
            trace = next(
                event.artifact for event in result.events
                if event.event_type == "goal.deliberated"
            )
            self.assertEqual("homeostatic-cycle-anchor", result.cycle_id)
            self.assertEqual(result.cycle_id, trace.data["homeostatic_regulation"]["cycle_id"])
            self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        finally:
            brain.close()
            goals.close()

    def test_explicit_cycle_id_must_match_homeostatic_proposal(self) -> None:
        goals = PersistentGoalStore(
            Path(self.temporary_directory.name) / "homeostatic-mismatch-goals.sqlite"
        )
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=InternalDeliberator(AutonomyController(), goals),
        )
        proposal = HomeostaticProposal(
            cycle_id="homeostatic-cycle-expected",
            adjustments={"error_recovery": 0.08},
            deviations={"prediction_error": 0.4},
            persistence={"prediction_error": 3},
            evidence_refs=("telemetry:mismatch",),
            rationale=("prediction error remained elevated",),
        )
        try:
            with self.assertRaisesRegex(
                ValueError,
                "homeostatic proposal cycle_id must match the deliberation cycle",
            ):
                brain.run_deliberated_cycle(
                    "Review sustained prediction error.",
                    AutonomyContext(failed_cycles=1),
                    homeostatic_proposal=proposal,
                    cycle_id="different-brain-cycle",
                )
            self.assertEqual(0, goals.summary()["active"])
        finally:
            brain.close()
            goals.close()

    def test_self_history_influence_is_applied_and_journaled(self) -> None:
        goal_store = PersistentGoalStore(
            Path(self.temporary_directory.name) / "self-history-goals.sqlite"
        )
        deliberator = InternalDeliberator(AutonomyController(), goal_store)
        brain = VirtualBrain(self.database_path, internal_deliberator=deliberator)
        transition = SelfStateTransition(
            "internal.mnn.prediction_error", 0.2, 0.8,
            "self-cycle-1", "self-cycle-3", 3,
            "persistent_since_change", ("telemetry:1", "telemetry:3"),
        )
        influence = SelfHistoryInfluence(
            adjustments={"error_recovery": 0.08},
            transitions=(transition,),
            evidence_refs=("telemetry:1", "telemetry:3"),
            rationale=("persistent prediction error in Self history",),
        )
        result = brain.run_deliberated_cycle(
            "Review persistent internal prediction error.",
            AutonomyContext(failed_cycles=1),
            self_history_influence=influence,
        )
        trace = next(event.artifact for event in result.events if event.event_type == "goal.deliberated")
        self.assertEqual({"error_recovery": 0.08}, trace.data["self_history_influence"]["adjustments"])
        self.assertEqual(["telemetry:1", "telemetry:3"], trace.data["self_history_influence"]["evidence_refs"])
        option = next(item for item in trace.data["deliberation"]["autonomy"]["alternatives"] if item["goal"]["drive"] == "error_recovery")
        self.assertAlmostEqual(0.08, option["score"]["feedback_adjustment"])
        self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        brain.close()
        goal_store.close()

    def test_deliberated_cycle_requires_explicit_configuration(self) -> None:
        brain = VirtualBrain(self.database_path)
        with self.assertRaises(RuntimeError):
            brain.run_deliberated_cycle("state", AutonomyContext())
        brain.close()


    def test_curiosity_investigation_is_linked_to_brain_journal_and_survives_restart(self) -> None:
        curiosity_path = Path(self.temporary_directory.name) / "curiosity.sqlite"
        brain = VirtualBrain(
            self.database_path,
            curiosity_investigation_path=curiosity_path,
        )
        cycle = brain.run_cycle("An unresolved memory question.", "Record the context.")
        started = brain.start_curiosity_investigation(
            cycle.cycle_id, "brain-investigation-1",
            gap_property="memory_recall",
            question="Which fragments improve recall?",
            hypothesis="Temporal indexing may improve retrieval.",
            selection_reason="High information gain with low external risk.",
            goal_id="curiosity:memory-recall",
        )
        self.assertEqual("open", started["status"])
        evidence = brain.record_curiosity_evidence(
            cycle.cycle_id, "brain-investigation-1",
            evidence_ref="experiment:recall-01",
            finding="Indexed fragments ranked higher in this test.",
        )
        self.assertEqual("experiment:recall-01", evidence["evidence_ref"])
        closed = brain.close_curiosity_investigation(
            cycle.cycle_id, "brain-investigation-1",
            outcome="partially_answered",
            answer_summary="Initial evidence supports further testing.",
            remaining_unknowns=["Performance on longer histories"],
        )
        self.assertEqual("partially_answered", closed["outcome"])
        self.assertTrue(brain.audit_cycle(cycle.cycle_id).valid)
        event_types = [event.event_type for event in brain.store.events_for_cycle(cycle.cycle_id)]
        self.assertEqual(1, event_types.count("curiosity.investigation_started"))
        self.assertEqual(1, event_types.count("curiosity.evidence_recorded"))
        self.assertEqual(1, event_types.count("curiosity.investigation_closed"))
        brain.close()

        restarted = VirtualBrain(
            self.database_path,
            curiosity_investigation_path=curiosity_path,
        )
        history = restarted.curiosity_store.history()
        self.assertEqual("brain-investigation-1", history[0]["investigation_id"])
        self.assertEqual("experiment:recall-01", history[0]["evidence"][0]["evidence_ref"])
        journal_events = restarted.store.events_for_cycle(cycle.cycle_id)
        self.assertEqual(
            ["curiosity.investigation_started", "curiosity.evidence_recorded", "curiosity.investigation_closed"],
            [event.event_type for event in journal_events if event.event_type.startswith("curiosity.")],
        )
        restarted.close()

    def test_curiosity_close_recovers_when_brain_journal_append_fails(self) -> None:
        curiosity_path = Path(self.temporary_directory.name) / "curiosity-close-retry.sqlite"
        brain = VirtualBrain(
            self.database_path,
            curiosity_investigation_path=curiosity_path,
        )
        cycle = brain.run_cycle("An unresolved causal question.", "Record the context.")
        brain.start_curiosity_investigation(
            cycle.cycle_id,
            "close-retry-investigation",
            gap_property="causal_memory",
            question="Which evidence supports the proposed relation?",
            hypothesis="The relation may be causal.",
            selection_reason="Test journal recovery after closure.",
            goal_id="curiosity:causal-memory",
        )
        original_append = brain.store.append

        def fail_before_journal_write(event_type, artifact, **kwargs):
            if event_type == "curiosity.investigation_closed":
                raise RuntimeError("simulated journal write failure")
            return original_append(event_type, artifact, **kwargs)

        brain.store.append = fail_before_journal_write
        try:
            with self.assertRaisesRegex(RuntimeError, "simulated journal write failure"):
                brain.close_curiosity_investigation(
                    cycle.cycle_id,
                    "close-retry-investigation",
                    outcome="partially_answered",
                    answer_summary="The first evidence is not conclusive.",
                    remaining_unknowns=["Can the relation be reproduced?"],
                )
        finally:
            brain.store.append = original_append

        persisted = brain.curiosity_store.get_investigation("close-retry-investigation")
        self.assertEqual("closed", persisted["status"])
        self.assertEqual(cycle.cycle_id, persisted["closed_cycle_id"])
        self.assertEqual(
            0,
            sum(
                event.event_type == "curiosity.investigation_closed"
                for event in brain.store.events_for_cycle(cycle.cycle_id)
            ),
        )

        recovered = brain.close_curiosity_investigation(
            cycle.cycle_id,
            "close-retry-investigation",
            outcome="partially_answered",
            answer_summary="The first evidence is not conclusive.",
            remaining_unknowns=["Can the relation be reproduced?"],
        )
        self.assertEqual("closed", recovered["status"])
        self.assertEqual(
            1,
            sum(
                event.event_type == "curiosity.investigation_closed"
                for event in brain.store.events_for_cycle(cycle.cycle_id)
            ),
        )
        brain.close()

    def test_curiosity_close_retry_recognizes_committed_journal_without_duplicate(self) -> None:
        curiosity_path = Path(self.temporary_directory.name) / "curiosity-close-ack.sqlite"
        brain = VirtualBrain(
            self.database_path,
            curiosity_investigation_path=curiosity_path,
        )
        cycle = brain.run_cycle("An unresolved memory question.", "Record the context.")
        brain.start_curiosity_investigation(
            cycle.cycle_id,
            "close-ack-investigation",
            gap_property="memory_recall",
            question="Does the evidence survive a restart?",
            hypothesis="The durable store should retain the evidence.",
            selection_reason="Test recovery after a lost journal acknowledgement.",
            goal_id="curiosity:memory-recall",
        )
        original_append = brain.store.append

        def append_then_lose_ack(event_type, artifact, **kwargs):
            result = original_append(event_type, artifact, **kwargs)
            if event_type == "curiosity.investigation_closed":
                raise RuntimeError("simulated lost journal acknowledgement")
            return result

        brain.store.append = append_then_lose_ack
        try:
            with self.assertRaisesRegex(RuntimeError, "simulated lost journal acknowledgement"):
                brain.close_curiosity_investigation(
                    cycle.cycle_id,
                    "close-ack-investigation",
                    outcome="answered",
                    answer_summary="The evidence remained available after reopening.",
                    remaining_unknowns=[],
                )
        finally:
            brain.store.append = original_append

        recovered = brain.close_curiosity_investigation(
            cycle.cycle_id,
            "close-ack-investigation",
            outcome="answered",
            answer_summary="The evidence remained available after reopening.",
            remaining_unknowns=[],
        )
        replayed = brain.close_curiosity_investigation(
            cycle.cycle_id,
            "close-ack-investigation",
            outcome="answered",
            answer_summary="The evidence remained available after reopening.",
            remaining_unknowns=[],
        )
        self.assertEqual(recovered, replayed)
        self.assertEqual(
            1,
            sum(
                event.event_type == "curiosity.investigation_closed"
                for event in brain.store.events_for_cycle(cycle.cycle_id)
            ),
        )
        with self.assertRaisesRegex(ValueError, "different closure details"):
            brain.close_curiosity_investigation(
                cycle.cycle_id,
                "close-ack-investigation",
                outcome="answered",
                answer_summary="A conflicting retry must not rewrite the closure.",
                remaining_unknowns=[],
            )
        brain.close()

    def test_curiosity_journaling_requires_explicit_store_configuration(self) -> None:
        brain = VirtualBrain(self.database_path)
        cycle = brain.run_cycle("Context", "Complete a simple cycle.")
        with self.assertRaisesRegex(RuntimeError, "curiosity investigation memory is disabled"):
            brain.start_curiosity_investigation(
                cycle.cycle_id, "missing-store",
                gap_property="test", question="Why?",
                hypothesis="Unknown", selection_reason="Explore uncertainty",
                goal_id="curiosity:test",
            )
        brain.close()



    def test_curiosity_candidate_competes_with_commitments_before_investigation_persistence(self) -> None:
        from machina.curiosity_coordination import CuriosityGoalCoordinator
        from machina.goal_outcome_learning import GoalOutcomeLearner
        from machina.self_model import SelfModel
        from machina.self_model_learning import SelfModelLearningBridge

        goals = PersistentGoalStore(
            Path(self.temporary_directory.name) / "curiosity-goals.sqlite"
        )
        learner = GoalOutcomeLearner(
            Path(self.temporary_directory.name) / "curiosity-outcomes.sqlite"
        )
        controller = AutonomyController()
        coordinator = CuriosityGoalCoordinator(
            SelfModelLearningBridge(SelfModel(), learner), controller
        )
        curiosity_path = Path(self.temporary_directory.name) / "integrated-curiosity.sqlite"
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=InternalDeliberator(controller, goals),
            curiosity_investigation_path=curiosity_path,
            curiosity_goal_coordinator=coordinator,
        )
        proposal = HomeostaticProposal(
            cycle_id="shared-homeostasis-cycle",
            adjustments={"curiosity": -0.12},
            deviations={"prediction_error": 0.6},
            persistence={"prediction_error": 3},
            evidence_refs=("telemetry:shared-cycle",),
            rationale=("prediction error remained outside its range",),
        )
        mappings = {
            "memory_gap": {
                "question": "Which evidence explains the memory gap?",
                "hypothesis": "A missing retrieval relation may explain the gap.",
                "information_gain": 0.9,
                "impact": 0.9,
                "urgency": 0.9,
                "estimated_cost": 0.1,
                "risk": 0.02,
            }
        }
        try:
            result = brain.run_deliberated_cycle(
                "An unresolved memory question.",
                AutonomyContext(memory_count=1),
                homeostatic_proposal=proposal,
                curiosity_gap_mappings=mappings,
            )
            trace = next(
                event.artifact for event in result.events
                if event.event_type == "goal.deliberated"
            )
            curiosity = trace.data["curiosity_context"]
            self.assertEqual("investigate_gap:memory-gap", trace.data["internal_goal_id"])
            self.assertEqual("curiosity", trace.data["selected_source"])
            self.assertTrue(curiosity["selected_by_unified_deliberation"])
            self.assertAlmostEqual(0.6, curiosity["stability_pressure"])
            self.assertEqual("shared-homeostasis-cycle", result.cycle_id)
            option = next(
                item for item in trace.data["deliberation"]["autonomy"]["alternatives"]
                if item["goal"]["goal_id"] == "investigate_gap:memory-gap"
            )
            self.assertAlmostEqual(-0.12, option["score"]["feedback_adjustment"])
            investigations = brain.curiosity_store.open_investigations()
            self.assertEqual(1, len(investigations))
            self.assertEqual(result.cycle_id, investigations[0]["cycle_id"])
            self.assertIn(
                "curiosity.investigation_started",
                [event.event_type for event in result.events],
            )
            self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        finally:
            brain.close()
            learner.close()
            goals.close()

    def test_curiosity_investigation_is_not_persisted_when_an_existing_goal_wins(self) -> None:
        from machina.curiosity_coordination import CuriosityGoalCoordinator
        from machina.goal_outcome_learning import GoalOutcomeLearner
        from machina.self_model import SelfModel
        from machina.self_model_learning import SelfModelLearningBridge

        goals = PersistentGoalStore(
            Path(self.temporary_directory.name) / "nonselected-curiosity-goals.sqlite"
        )
        learner = GoalOutcomeLearner(
            Path(self.temporary_directory.name) / "nonselected-curiosity-outcomes.sqlite"
        )
        controller = AutonomyController()
        coordinator = CuriosityGoalCoordinator(
            SelfModelLearningBridge(SelfModel(), learner), controller
        )
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=InternalDeliberator(controller, goals),
            curiosity_investigation_path=(
                Path(self.temporary_directory.name) / "nonselected-curiosity.sqlite"
            ),
            curiosity_goal_coordinator=coordinator,
        )
        mappings = {
            "memory_gap": {
                "question": "What caused the memory gap?",
                "hypothesis": "A missing retrieval relation may be involved.",
                "information_gain": 0.2,
                "impact": 0.2,
                "urgency": 0.1,
                "estimated_cost": 0.7,
                "risk": 0.05,
            }
        }
        try:
            result = brain.run_deliberated_cycle(
                "A recent cognitive cycle failed.",
                AutonomyContext(memory_count=1, failed_cycles=2),
                curiosity_gap_mappings=mappings,
            )
            trace = next(
                event.artifact for event in result.events
                if event.event_type == "goal.deliberated"
            )
            self.assertEqual("analyze_recent_failure", trace.data["internal_goal_id"])
            self.assertFalse(
                trace.data["curiosity_context"]["selected_by_unified_deliberation"]
            )
            self.assertEqual([], brain.curiosity_store.open_investigations())
            self.assertNotIn(
                "curiosity.investigation_started",
                [event.event_type for event in result.events],
            )
            self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        finally:
            brain.close()
            learner.close()
            goals.close()




    def test_follow_up_curiosity_flows_through_selector_brain_and_journal(self) -> None:
        from machina.curiosity_coordination import CuriosityGoalCoordinator
        from machina.goal_outcome_learning import GoalOutcomeLearner
        from machina.self_model import SelfModel
        from machina.self_model_learning import SelfModelLearningBridge

        goals = PersistentGoalStore(
            Path(self.temporary_directory.name) / "follow-up-brain-goals.sqlite"
        )
        learner = GoalOutcomeLearner(
            Path(self.temporary_directory.name) / "follow-up-brain-outcomes.sqlite"
        )
        controller = AutonomyController()
        coordinator = CuriosityGoalCoordinator(
            SelfModelLearningBridge(SelfModel(), learner), controller
        )
        curiosity_path = Path(self.temporary_directory.name) / "follow-up-brain-curiosity.sqlite"
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=InternalDeliberator(controller, goals),
            curiosity_investigation_path=curiosity_path,
            curiosity_goal_coordinator=coordinator,
        )
        try:
            parent_cycle = brain.run_cycle(
                "A first recall benchmark was completed.",
                "Record the initial result.",
            )
            brain.start_curiosity_investigation(
                parent_cycle.cycle_id,
                "parent-recall-investigation",
                gap_property="memory_recall",
                question="Does indexing improve recall?",
                hypothesis="Indexing may improve recall.",
                selection_reason="Initial evidence-backed inquiry.",
                goal_id="investigate_gap:memory-recall",
            )
            brain.record_curiosity_evidence(
                parent_cycle.cycle_id,
                "parent-recall-investigation",
                evidence_ref="benchmark:recall-v1",
                finding="Indexed fragments ranked higher in the initial benchmark.",
            )
            brain.close_curiosity_investigation(
                parent_cycle.cycle_id,
                "parent-recall-investigation",
                outcome="partially_answered",
                answer_summary="The initial benchmark improved, but persistence is unknown.",
                remaining_unknowns=["Does recall remain stable after restart?"],
            )

            proposal = HomeostaticProposal(
                cycle_id="follow-up-brain-cycle",
                adjustments={"curiosity": -0.12},
                deviations={"prediction_error": 0.5},
                persistence={"prediction_error": 3},
                evidence_refs=("telemetry:follow-up-cycle",),
                rationale=("prediction error persisted across the cycle window",),
            )
            result = brain.run_deliberated_cycle(
                "Revisit the unresolved recall question.",
                AutonomyContext(memory_count=1),
                homeostatic_proposal=proposal,
                curiosity_follow_up_investigation_id="parent-recall-investigation",
                curiosity_follow_up_mappings={
                    "Does recall remain stable after restart?": {
                        "hypothesis": "The index may persist across process restarts.",
                        "uncertainty": 0.8,
                        "information_gain": 0.9,
                        "impact": 0.85,
                        "novelty": 0.95,
                        "urgency": 0.8,
                        "estimated_cost": 0.1,
                        "risk": 0.02,
                    }
                },
            )
            trace = next(
                event.artifact for event in result.events
                if event.event_type == "goal.deliberated"
            )
            curiosity = trace.data["curiosity_context"]
            self.assertEqual("curiosity", trace.data["selected_source"])
            self.assertTrue(curiosity["selected_by_unified_deliberation"])
            self.assertEqual(
                "parent-recall-investigation",
                curiosity["follow_up_source_investigation_id"],
            )
            self.assertEqual(
                "parent-recall-investigation",
                curiosity["selected_provenance"]["source_investigation_id"],
            )
            self.assertAlmostEqual(0.5, curiosity["stability_pressure"])
            self.assertEqual("follow-up-brain-cycle", result.cycle_id)

            child = curiosity["investigation"]
            self.assertIsNotNone(child)
            self.assertEqual("open", child["status"])
            self.assertEqual(
                "parent-recall-investigation",
                child["parent_investigation_id"],
            )
            self.assertEqual(
                "The index may persist across process restarts.",
                child["hypothesis"],
            )
            journal_event = next(
                event for event in result.events
                if event.event_type == "curiosity.investigation_started"
            )
            self.assertIn("benchmark:recall-v1", journal_event.artifact.source_refs)
            self.assertEqual(2, len(brain.curiosity_store.history()))
            self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        finally:
            brain.close()
            learner.close()
            goals.close()

    def test_follow_up_duplicate_race_is_visible_without_duplicate_journal_event(self) -> None:
        from machina.curiosity import CuriosityInvestigationStore
        from machina.curiosity_coordination import CuriosityGoalCoordinator
        from machina.goal_outcome_learning import GoalOutcomeLearner
        from machina.self_model import SelfModel
        from machina.self_model_learning import SelfModelLearningBridge

        goals = PersistentGoalStore(
            Path(self.temporary_directory.name) / "follow-up-race-goals.sqlite"
        )
        learner = GoalOutcomeLearner(
            Path(self.temporary_directory.name) / "follow-up-race-outcomes.sqlite"
        )
        controller = AutonomyController()
        coordinator = CuriosityGoalCoordinator(
            SelfModelLearningBridge(SelfModel(), learner), controller
        )
        curiosity_path = Path(self.temporary_directory.name) / "follow-up-race-curiosity.sqlite"
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=InternalDeliberator(controller, goals),
            curiosity_investigation_path=curiosity_path,
            curiosity_goal_coordinator=coordinator,
        )
        try:
            parent_cycle = brain.run_cycle(
                "A first recall benchmark was completed.",
                "Record the initial result.",
            )
            brain.start_curiosity_investigation(
                parent_cycle.cycle_id,
                "follow-up-race-parent",
                gap_property="memory_recall",
                question="Does indexing improve recall?",
                hypothesis="Indexing may improve recall.",
                selection_reason="Initial evidence-backed inquiry.",
                goal_id="investigate_gap:memory-recall",
            )
            brain.close_curiosity_investigation(
                parent_cycle.cycle_id,
                "follow-up-race-parent",
                outcome="partially_answered",
                answer_summary="The initial benchmark improved, but persistence is unknown.",
                remaining_unknowns=["Does recall remain stable after restart?"],
            )

            original_start = brain.curiosity_store.start_investigation

            def persist_competing_child(investigation_id, **kwargs):
                competitor = CuriosityInvestigationStore(curiosity_path)
                try:
                    competing_kwargs = dict(kwargs)
                    competing_kwargs["cycle_id"] = "competing-follow-up-cycle"
                    competing_kwargs["selection_reason"] = (
                        "A concurrent cycle persisted the same parent/goal pair."
                    )
                    competitor.start_investigation(
                        "competing-follow-up-child",
                        **competing_kwargs,
                    )
                finally:
                    competitor.close()
                return original_start(investigation_id, **kwargs)

            # Inject the competing commit between proposal-time selection and
            # the coordinator's final atomic child-persistence transaction.
            brain.curiosity_store.start_investigation = persist_competing_child
            result = brain.run_deliberated_cycle(
                "Revisit the unresolved recall question.",
                AutonomyContext(memory_count=1),
                cycle_id="follow-up-race-cycle",
                curiosity_follow_up_investigation_id="follow-up-race-parent",
                curiosity_follow_up_mappings={
                    "Does recall remain stable after restart?": {
                        "hypothesis": "The index may persist across process restarts.",
                        "uncertainty": 0.8,
                        "information_gain": 0.9,
                        "impact": 0.85,
                        "novelty": 0.95,
                        "urgency": 0.8,
                        "estimated_cost": 0.1,
                        "risk": 0.02,
                    }
                },
            )

            trace = next(
                event.artifact for event in result.events
                if event.event_type == "goal.deliberated"
            )
            curiosity = trace.data["curiosity_context"]
            self.assertEqual("curiosity", trace.data["selected_source"])
            self.assertTrue(curiosity["selected_by_unified_deliberation"])
            self.assertEqual(
                "duplicate_suppressed_after_selection",
                curiosity["persistence_outcome"],
            )
            self.assertIsNone(curiosity["investigation"])
            self.assertEqual(
                "competing-follow-up-child",
                curiosity["existing_follow_up_investigation_id"],
            )
            self.assertEqual(
                "competing-follow-up-cycle",
                curiosity["existing_follow_up_cycle_id"],
            )
            self.assertNotIn(
                "curiosity.investigation_started",
                [event.event_type for event in result.events],
            )
            children = brain.curiosity_store.investigation_lineage(
                "follow-up-race-parent"
            )["descendants"]
            self.assertEqual(["competing-follow-up-child"], [
                item["investigation_id"] for item in children
            ])
            self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        finally:
            brain.close()
            learner.close()
            goals.close()

    def test_integrated_curiosity_history_suppresses_repeat_after_brain_restart(self) -> None:
        from machina.curiosity_coordination import CuriosityGoalCoordinator
        from machina.goal_outcome_learning import GoalOutcomeLearner
        from machina.self_model import SelfModel
        from machina.self_model_learning import SelfModelLearningBridge

        goals_path = Path(self.temporary_directory.name) / "restart-curiosity-goals.sqlite"
        outcomes_path = Path(self.temporary_directory.name) / "restart-curiosity-outcomes.sqlite"
        curiosity_path = Path(self.temporary_directory.name) / "restart-curiosity-history.sqlite"
        mappings = {
            "memory_gap": {
                "question": "Which evidence explains the memory gap?",
                "hypothesis": "A missing retrieval relation may explain the gap.",
                "information_gain": 0.9,
                "impact": 0.9,
                "urgency": 0.9,
                "estimated_cost": 0.1,
                "risk": 0.02,
            }
        }

        def build_brain():
            controller = AutonomyController()
            goals = PersistentGoalStore(goals_path)
            learner = GoalOutcomeLearner(outcomes_path)
            coordinator = CuriosityGoalCoordinator(
                SelfModelLearningBridge(SelfModel(), learner), controller
            )
            brain = VirtualBrain(
                self.database_path,
                internal_deliberator=InternalDeliberator(controller, goals),
                curiosity_investigation_path=curiosity_path,
                curiosity_goal_coordinator=coordinator,
            )
            return brain, goals, learner

        first_brain, first_goals, first_learner = build_brain()
        try:
            first = first_brain.run_deliberated_cycle(
                "Inspect an unresolved memory gap.",
                AutonomyContext(memory_count=1),
                curiosity_gap_mappings=mappings,
            )
            first_trace = next(
                event.artifact for event in first.events
                if event.event_type == "goal.deliberated"
            )
            self.assertEqual("curiosity", first_trace.data["selected_source"])
            self.assertTrue(
                first_trace.data["curiosity_context"]["selected_by_unified_deliberation"]
            )
            first_history = first_brain.curiosity_store.history()
            self.assertEqual(1, len(first_history))
            investigation_id = first_history[0]["investigation_id"]
            self.assertTrue(first_brain.audit_cycle(first.cycle_id).valid)
        finally:
            first_brain.close()
            first_learner.close()
            first_goals.close()

        second_brain, second_goals, second_learner = build_brain()
        try:
            second = second_brain.run_deliberated_cycle(
                "Re-evaluate the same memory gap after restart.",
                AutonomyContext(memory_count=1),
                curiosity_gap_mappings=mappings,
            )
            second_trace = next(
                event.artifact for event in second.events
                if event.event_type == "goal.deliberated"
            )
            curiosity_context = second_trace.data["curiosity_context"]
            self.assertIsNone(curiosity_context["candidate_goal_id"])
            self.assertFalse(curiosity_context["selected_by_unified_deliberation"])
            history = second_brain.curiosity_store.history()
            self.assertEqual([investigation_id], [
                item["investigation_id"] for item in history
            ])
            self.assertNotIn(
                "curiosity.investigation_started",
                [event.event_type for event in second.events],
            )
            self.assertTrue(second_brain.audit_cycle(second.cycle_id).valid)
        finally:
            second_brain.close()
            second_learner.close()
            second_goals.close()


    def test_motivation_and_homeostasis_adjust_curiosity_selection_before_unified_deliberation(self):
        from machina.curiosity_coordination import CuriosityGoalCoordinator
        from machina.goal_outcome_learning import GoalOutcomeLearner
        from machina.self_model import SelfModel
        from machina.self_model_learning import SelfModelLearningBridge

        goals = PersistentGoalStore(
            Path(self.temporary_directory.name) / "motivation-curiosity-goals.sqlite"
        )
        learner = GoalOutcomeLearner(
            Path(self.temporary_directory.name) / "motivation-curiosity-outcomes.sqlite"
        )
        controller = AutonomyController()
        coordinator = CuriosityGoalCoordinator(
            SelfModelLearningBridge(SelfModel(), learner), controller
        )
        motivation = MotivationSystem([
            MotivationalDrive("memory", level=0.7, setpoint=0.5, pressure=0.7),
        ])
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=InternalDeliberator(controller, goals),
            curiosity_investigation_path=(
                Path(self.temporary_directory.name) / "motivation-curiosity.sqlite"
            ),
            curiosity_goal_coordinator=coordinator,
            motivation_system=motivation,
        )
        try:
            proposal = HomeostaticProposal(
                cycle_id="motivation-curiosity-cycle",
                adjustments={"memory": 0.05},
                deviations={"prediction_error": 0.6},
                persistence={"prediction_error": 3},
                evidence_refs=("telemetry:motivation-curiosity",),
                rationale=("prediction error persisted across the cycle window",),
            )
            result = brain.run_deliberated_cycle(
                "Compare two evidence-backed memory questions.",
                AutonomyContext(),
                homeostatic_proposal=proposal,
                curiosity_gap_mappings={
                    "memory_gap": {
                        "question": "Which evidence explains the memory gap?",
                        "drive": "memory",
                        "hypothesis": "A missing retrieval relation may explain the gap.",
                        "information_gain": 0.9,
                        "impact": 0.65,
                        "urgency": 0.9,
                        "estimated_cost": 0.1,
                        "risk": 0.02,
                    },
                    "curiosity_gap": {
                        "question": "Which evidence explains the curiosity gap?",
                        "drive": "curiosity",
                        "hypothesis": "A missing curiosity relation may explain the gap.",
                        "information_gain": 0.9,
                        "impact": 0.8,
                        "urgency": 0.9,
                        "estimated_cost": 0.1,
                        "risk": 0.02,
                    },
                },
            )
            trace = next(
                event.artifact for event in result.events
                if event.event_type == "goal.deliberated"
            )
            curiosity = trace.data["curiosity_context"]
            decision = curiosity["selector_decision"]
            self.assertEqual("investigate_gap:memory-gap", decision["selected"]["question_id"])
            memory_score = next(
                item["score"] for item in decision["ranked"]
                if item["question"]["question_id"] == "investigate_gap:memory-gap"
            )
            self.assertAlmostEqual(0.11, memory_score["drive_adjustment"])
            autonomy_memory_option = next(
                item for item in trace.data["deliberation"]["autonomy"]["alternatives"]
                if item["goal"]["goal_id"] == "investigate_gap:memory-gap"
            )
            self.assertAlmostEqual(
                0.11,
                autonomy_memory_option["score"]["feedback_adjustment"],
            )
            self.assertTrue(curiosity["selected_by_unified_deliberation"])
            self.assertEqual("curiosity", trace.data["selected_source"])
            self.assertEqual(1, len(brain.curiosity_store.open_investigations()))
            self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        finally:
            brain.close()
            learner.close()
            goals.close()



    def test_follow_up_feedback_sources_match_curiosity_preview_and_final_autonomy(self) -> None:
        from machina.curiosity_coordination import CuriosityGoalCoordinator
        from machina.goal_outcome_learning import GoalOutcomeLearner
        from machina.self_model import SelfModel
        from machina.self_model_learning import SelfModelLearningBridge

        goals = PersistentGoalStore(
            Path(self.temporary_directory.name) / "follow-up-feedback-goals.sqlite"
        )
        learner = GoalOutcomeLearner(
            Path(self.temporary_directory.name) / "follow-up-feedback-outcomes.sqlite"
        )
        controller = AutonomyController()
        coordinator = CuriosityGoalCoordinator(
            SelfModelLearningBridge(SelfModel(), learner), controller
        )
        motivation = MotivationSystem([
            MotivationalDrive(
                "curiosity", level=0.5, setpoint=0.5, pressure=0.5
            ),
        ])
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=InternalDeliberator(controller, goals),
            curiosity_investigation_path=(
                Path(self.temporary_directory.name) / "follow-up-feedback-curiosity.sqlite"
            ),
            curiosity_goal_coordinator=coordinator,
            motivation_system=motivation,
        )
        unknown = "Does recall remain stable after restart?"
        try:
            parent_cycle = brain.run_cycle(
                "A first recall benchmark was completed.",
                "Record the initial result.",
            )
            brain.start_curiosity_investigation(
                parent_cycle.cycle_id,
                "follow-up-feedback-parent",
                gap_property="memory_recall",
                question="Does indexing improve recall?",
                hypothesis="Indexing may improve recall.",
                selection_reason="Initial evidence-backed inquiry.",
                goal_id="investigate_gap:memory-recall",
            )
            brain.close_curiosity_investigation(
                parent_cycle.cycle_id,
                "follow-up-feedback-parent",
                outcome="partially_answered",
                answer_summary="The initial benchmark improved, but restart stability is unknown.",
                remaining_unknowns=[unknown],
            )

            proposal = HomeostaticProposal(
                cycle_id="follow-up-feedback-cycle",
                adjustments={"curiosity": -0.03},
                deviations={},
                persistence={},
                evidence_refs=("telemetry:follow-up-feedback",),
                rationale=("small homeostatic correction",),
            )
            history = SelfHistoryInfluence(
                adjustments={"curiosity": 0.02},
                transitions=(),
                evidence_refs=("self-history:follow-up-feedback",),
                rationale=("small autobiographical correction",),
            )
            result = brain.run_deliberated_cycle(
                "Revisit the unresolved recall question.",
                AutonomyContext(memory_count=1),
                motivation=motivation,
                drive_adjustments={"curiosity": 0.08},
                homeostatic_proposal=proposal,
                self_history_influence=history,
                curiosity_follow_up_investigation_id="follow-up-feedback-parent",
                curiosity_follow_up_mappings={
                    unknown: {
                        "drive": "curiosity",
                        "hypothesis": "The index may persist across process restarts.",
                        "uncertainty": 0.8,
                        "information_gain": 0.9,
                        "impact": 0.85,
                        "novelty": 0.95,
                        "urgency": 0.8,
                        "estimated_cost": 0.1,
                        "risk": 0.02,
                    }
                },
            )
            trace = next(
                event.artifact for event in result.events
                if event.event_type == "goal.deliberated"
            )
            curiosity = trace.data["curiosity_context"]
            candidate_id = curiosity["candidate_goal_id"]
            selector_score = next(
                item["score"] for item in curiosity["selector_decision"]["ranked"]
                if item["question"]["question_id"] == candidate_id
            )
            autonomy_score = next(
                item["score"] for item in trace.data["deliberation"]["autonomy"]["alternatives"]
                if item["goal"]["goal_id"] == candidate_id
            )
            # +0.08 caller +0.02 self-history -0.03 homeostasis +0.00
            # temporal motivation = +0.07 in both preview and final choice.
            self.assertAlmostEqual(0.07, selector_score["drive_adjustment"])
            self.assertAlmostEqual(0.07, autonomy_score["feedback_adjustment"])
            self.assertTrue(curiosity["selected_by_unified_deliberation"])
            self.assertEqual("curiosity", trace.data["selected_source"])
            self.assertEqual(
                "follow-up-feedback-parent",
                curiosity["follow_up_source_investigation_id"],
            )
            self.assertEqual(1, len(brain.curiosity_store.open_investigations()))
            self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        finally:
            brain.close()
            learner.close()
            goals.close()

    def test_all_feedback_sources_match_curiosity_preview_and_final_autonomy(self):
        from machina.curiosity_coordination import CuriosityGoalCoordinator
        from machina.goal_outcome_learning import GoalOutcomeLearner
        from machina.self_model import SelfModel
        from machina.self_model_learning import SelfModelLearningBridge

        goals = PersistentGoalStore(
            Path(self.temporary_directory.name) / "feedback-aggregation-goals.sqlite"
        )
        learner = GoalOutcomeLearner(
            Path(self.temporary_directory.name) / "feedback-aggregation-outcomes.sqlite"
        )
        controller = AutonomyController()
        coordinator = CuriosityGoalCoordinator(
            SelfModelLearningBridge(SelfModel(), learner), controller
        )
        motivation = MotivationSystem([
            MotivationalDrive(
                "curiosity", level=0.0, setpoint=0.0, pressure=0.0
            ),
        ])
        brain = VirtualBrain(
            self.database_path,
            internal_deliberator=InternalDeliberator(controller, goals),
            curiosity_investigation_path=(
                Path(self.temporary_directory.name) / "feedback-aggregation-curiosity.sqlite"
            ),
            curiosity_goal_coordinator=coordinator,
            motivation_system=motivation,
        )
        proposal = HomeostaticProposal(
            cycle_id="feedback-aggregation-cycle",
            adjustments={"curiosity": 0.3},
            deviations={},
            persistence={},
            evidence_refs=("telemetry:feedback-aggregation",),
            rationale=("bounded homeostatic contribution",),
        )
        history = SelfHistoryInfluence(
            adjustments={"curiosity": -0.3},
            transitions=(),
            evidence_refs=("self-history:feedback-aggregation",),
            rationale=("bounded autobiographical contribution",),
        )
        try:
            result = brain.run_deliberated_cycle(
                "Compare the evidence-backed curiosity candidate.",
                AutonomyContext(memory_count=1),
                motivation=motivation,
                drive_adjustments={"curiosity": 0.3},
                homeostatic_proposal=proposal,
                self_history_influence=history,
                curiosity_gap_mappings={
                    "memory_gap": {
                        "question": "Which evidence explains the memory gap?",
                        "hypothesis": "A missing retrieval relation may explain the gap.",
                        "information_gain": 0.9,
                        "impact": 0.9,
                        "urgency": 0.9,
                        "estimated_cost": 0.1,
                        "risk": 0.02,
                    }
                },
            )
            trace = next(
                event.artifact for event in result.events
                if event.event_type == "goal.deliberated"
            )
            curiosity = trace.data["curiosity_context"]
            self.assertEqual("curiosity", trace.data["selected_source"])
            self.assertTrue(curiosity["selected_by_unified_deliberation"])
            selector_score = next(
                item["score"] for item in curiosity["selector_decision"]["ranked"]
                if item["question"]["question_id"] == "investigate_gap:memory-gap"
            )
            autonomy_score = next(
                item["score"] for item in trace.data["deliberation"]["autonomy"]["alternatives"]
                if item["goal"]["goal_id"] == "investigate_gap:memory-gap"
            )
            # +0.3 caller +0.3 homeostasis -0.3 self-history -0.15
            # temporal motivation = +0.15 for both preview and final choice.
            self.assertAlmostEqual(0.15, selector_score["drive_adjustment"])
            self.assertAlmostEqual(0.15, autonomy_score["feedback_adjustment"])
            self.assertEqual(1, len(brain.curiosity_store.open_investigations()))
            self.assertTrue(brain.audit_cycle(result.cycle_id).valid)
        finally:
            brain.close()
            learner.close()
            goals.close()


    def test_curiosity_coordinator_and_deliberator_must_share_controller(self) -> None:
        from machina.curiosity_coordination import CuriosityGoalCoordinator
        from machina.goal_outcome_learning import GoalOutcomeLearner
        from machina.self_model import SelfModel
        from machina.self_model_learning import SelfModelLearningBridge

        root = self.temporary_directory.name
        goals = PersistentGoalStore(Path(root) / "mismatched-controller-goals.sqlite")
        learner = GoalOutcomeLearner(Path(root) / "mismatched-controller-outcomes.sqlite")
        try:
            deliberator_controller = AutonomyController()
            coordinator = CuriosityGoalCoordinator(
                SelfModelLearningBridge(SelfModel(), learner),
                AutonomyController(),
            )
            with self.assertRaisesRegex(
                ValueError,
                "must share the same AutonomyController",
            ):
                VirtualBrain(
                    self.database_path,
                    internal_deliberator=InternalDeliberator(
                        deliberator_controller, goals
                    ),
                    curiosity_goal_coordinator=coordinator,
                )
            self.assertFalse(self.database_path.exists())
        finally:
            learner.close()
            goals.close()


if __name__ == "__main__":
    unittest.main()
