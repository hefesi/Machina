from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from machina import (
    AutonomyContext,
    AutonomyController,
    HomeostaticRegulator,
    HomeostaticRule,
    InternalDeliberator,
    PersistentGoalStore,
    VirtualBrain,
)
from machina.curiosity_coordination import CuriosityGoalCoordinator
from machina.goal_outcome_learning import GoalOutcomeLearner
from machina.self_model import SelfModel
from machina.self_model_learning import SelfModelLearningBridge


class HomeostaticRestartIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.brain_path = self.root / "brain.sqlite"
        self.goals_path = self.root / "goals.sqlite"
        self.curiosity_path = self.root / "curiosity.sqlite"
        self.outcomes_path = self.root / "outcomes.sqlite"
        self.self_model = SelfModel()
        self.rule = HomeostaticRule(
            "internal.mnn.prediction_error",
            "curiosity",
            lower=0.1,
            upper=0.4,
            below_adjustment=-0.05,
            above_adjustment=0.12,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _build_brain(self, regulator: HomeostaticRegulator, *, curiosity: bool):
        controller = AutonomyController()
        goals = PersistentGoalStore(self.goals_path)
        learner = GoalOutcomeLearner(self.outcomes_path) if curiosity else None
        coordinator = (
            CuriosityGoalCoordinator(
                SelfModelLearningBridge(self.self_model, learner), controller
            )
            if learner is not None
            else None
        )
        brain = VirtualBrain(
            self.brain_path,
            internal_deliberator=InternalDeliberator(controller, goals),
            curiosity_investigation_path=self.curiosity_path if curiosity else None,
            curiosity_goal_coordinator=coordinator,
            homeostatic_regulator=regulator,
        )
        return brain, goals, learner

    def test_regulator_streak_survives_restart_and_reaches_curiosity_and_autonomy(self) -> None:
        self.self_model.update(
            {"internal.mnn.prediction_error": 0.8},
            cycle_id="homeostasis-cycle-1",
            evidence_refs={"internal.mnn.prediction_error": "telemetry:cycle-1"},
        )
        first_regulator = HomeostaticRegulator(
            self.self_model, {"prediction_error": self.rule}, persistence_cycles=2
        )
        first_proposal = first_regulator.assess()
        self.assertEqual(1, first_proposal.persistence["prediction_error"])
        self.assertEqual({}, dict(first_proposal.adjustments))

        first_brain, first_goals, _ = self._build_brain(
            first_regulator, curiosity=False
        )
        try:
            first_result = first_brain.run_deliberated_cycle(
                "Record the first persistent prediction-error sample.",
                AutonomyContext(memory_count=1),
                homeostatic_proposal=first_proposal,
            )
            first_trace = next(
                event.artifact for event in first_result.events
                if event.event_type == "goal.deliberated"
            )
            first_snapshot = first_trace.data["homeostatic_regulator_snapshot"]
            self.assertEqual(first_regulator.snapshot(), first_snapshot)
            self.assertTrue(first_brain.audit_cycle(first_result.cycle_id).valid)
        finally:
            first_brain.close()
            first_goals.close()

        # A fresh regulator starts with empty streaks; VirtualBrain must restore
        # the durable streak before the next SelfModel cycle is assessed.
        restored_regulator = HomeostaticRegulator(
            self.self_model, {"prediction_error": self.rule}, persistence_cycles=2
        )
        second_brain, second_goals, second_learner = self._build_brain(
            restored_regulator, curiosity=True
        )
        try:
            self.assertEqual(first_snapshot, restored_regulator.snapshot())

            self.self_model.update(
                {"internal.mnn.prediction_error": 0.9},
                cycle_id="homeostasis-cycle-2",
                evidence_refs={"internal.mnn.prediction_error": "telemetry:cycle-2"},
            )
            second_proposal = restored_regulator.assess()
            self.assertEqual(2, second_proposal.persistence["prediction_error"])
            self.assertEqual({"curiosity": 0.12}, dict(second_proposal.adjustments))

            result = second_brain.run_deliberated_cycle(
                "Compare the evidence-backed curiosity candidate after restart.",
                AutonomyContext(memory_count=1),
                homeostatic_proposal=second_proposal,
                curiosity_gap_mappings={
                    "memory_gap": {
                        "question": "Which evidence explains the persistent prediction error?",
                        "drive": "curiosity",
                        "hypothesis": "A missing retrieval relation may explain the deviation.",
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
            snapshot = trace.data["homeostatic_regulator_snapshot"]
            self.assertEqual("homeostasis-cycle-2", snapshot["last_cycle_id"])
            self.assertEqual(2, snapshot["streaks"]["prediction_error"]["count"])
            self.assertEqual(
                {"curiosity": 0.12},
                trace.data["homeostatic_regulation"]["adjustments"],
            )

            curiosity = trace.data["curiosity_context"]
            self.assertTrue(curiosity["selected_by_unified_deliberation"])
            self.assertEqual("curiosity", trace.data["selected_source"])
            candidate_id = curiosity["candidate_goal_id"]
            selector_score = next(
                item["score"] for item in curiosity["selector_decision"]["ranked"]
                if item["question"]["question_id"] == candidate_id
            )
            autonomy_score = next(
                item["score"] for item in trace.data["deliberation"]["autonomy"]["alternatives"]
                if item["goal"]["goal_id"] == candidate_id
            )
            self.assertAlmostEqual(
                selector_score["drive_adjustment"],
                autonomy_score["feedback_adjustment"],
            )
            self.assertTrue(second_brain.audit_cycle(result.cycle_id).valid)
        finally:
            second_brain.close()
            second_learner.close()
            second_goals.close()

    def test_stale_telemetry_does_not_reinforce_persistence_after_restart(self) -> None:
        self.self_model.update(
            {"internal.mnn.prediction_error": 0.8},
            cycle_id="stale-homeostasis-cycle-1",
            evidence_refs={"internal.mnn.prediction_error": "telemetry:stale-cycle-1"},
        )
        first_regulator = HomeostaticRegulator(
            self.self_model, {"prediction_error": self.rule}, persistence_cycles=2
        )
        first_proposal = first_regulator.assess()
        self.assertEqual(1, first_proposal.persistence["prediction_error"])

        first_brain, first_goals, _ = self._build_brain(
            first_regulator, curiosity=False
        )
        try:
            first_brain.run_deliberated_cycle(
                "Persist the first observed homeostatic sample.",
                AutonomyContext(memory_count=1),
                homeostatic_proposal=first_proposal,
            )
        finally:
            first_brain.close()
            first_goals.close()

        restored_regulator = HomeostaticRegulator(
            self.self_model, {"prediction_error": self.rule}, persistence_cycles=2
        )
        second_brain, second_goals, _ = self._build_brain(
            restored_regulator, curiosity=False
        )
        try:
            # Advance the SelfModel cycle without refreshing this metric. Its
            # old observed value must not count as a second independent sample.
            self.self_model.update({}, cycle_id="stale-homeostasis-cycle-2")
            proposal = restored_regulator.assess()
            self.assertEqual({}, dict(proposal.adjustments))
            self.assertEqual(0, proposal.persistence["prediction_error"])
            self.assertIn("no current observed telemetry", proposal.rationale[0])

            result = second_brain.run_deliberated_cycle(
                "Record that no fresh telemetry was available.",
                AutonomyContext(memory_count=1),
                homeostatic_proposal=proposal,
            )
            trace = next(
                event.artifact for event in result.events
                if event.event_type == "goal.deliberated"
            )
            self.assertEqual(
                0,
                trace.data["homeostatic_regulator_snapshot"]["streaks"]["prediction_error"]["count"],
            )
            self.assertEqual(
                {},
                trace.data["homeostatic_regulation"]["adjustments"],
            )
            self.assertTrue(second_brain.audit_cycle(result.cycle_id).valid)
        finally:
            second_brain.close()
            second_goals.close()


if __name__ == "__main__":
    unittest.main()
