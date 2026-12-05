# Phase 4 — Motivation, curiosity and operational self-determination

## Existing architecture

Phase 4 already contains distinct, tested mechanisms:

- `SelfModelLearningBridge` proposes investigations only for unknown, stale,
  or explicitly eligible low-confidence inferred beliefs, preserving belief
  status and evidence provenance.
- `curiosity_policy.CuriositySelector` ranks caller-authored questions using
  uncertainty, expected information gain, relevance, novelty, cost and risk.
- `AutonomyController` generates internal goals and applies bounded utility,
  risk, repetition and drive-feedback rules.
- `MotivationSystem` maintains persistent drive pressure through
  `temporal_urgencies()`; the coordinator maps each pressure to a bounded
  adjustment using `(pressure - 0.5) * 0.3`.
- `HomeostaticRegulator` proposes drive corrections only after observed
  deviations persist across distinct cycles.
- `CuriosityInvestigationStore` keeps an append-only investigation and
  evidence lifecycle, suppressing questions already present in its history.

## Integrated coordination

`CuriosityGoalCoordinator` composes those existing components without
introducing a second curiosity scoring policy.

For each deliberation it:

1. asks `SelfModelLearningBridge` for evidence/status-gated curiosity goals;
2. converts the proposals and their provenance into the existing
   `CuriosityQuestion` contract;
3. ranks those questions with `curiosity_policy.CuriositySelector`;
4. derives a transparent stability-pressure heuristic from the current
   `HomeostaticProposal`, unless an explicit pressure value is supplied;
5. combines homeostatic drive adjustments with temporal motivational
   adjustments derived from `(temporal_urgency - 0.5) * 0.3`, bounded to
   [-0.3, 0.3];
6. places the selected curiosity proposal alongside optional context- and
   motivation-generated goals for final selection by `AutonomyController`;
7. starts an investigation in `CuriosityInvestigationStore` only if the
   final autonomy decision actually selects that curiosity goal.

The derived homeostatic pressure is the maximum absolute observed deviation
multiplied by its persistence fraction. It is an engineering heuristic, not a
biological measurement. The caller may supply an explicit
`stability_pressure` when a different calibrated signal is appropriate.
Homeostatic proposals must belong to the same cycle as the deliberation.

The coordinator combines its inputs within [-0.3, 0.3]. The existing
`AutonomyController` then applies its narrower final feedback clamp of
[-0.15, 0.15] during goal scoring. This is intentional: upstream proposals
retain their bounded magnitude for inspection, while the autonomy policy
limits their influence on the final choice.

The standalone coordinator records the selected goal, provenance, scoring
decisions, pressure source, drive adjustments and investigation. It never
executes a goal or grants permission for external actions. Previously
investigated questions are suppressed by the existing store before ranking.

## VirtualBrain integration

When configured with a `CuriosityGoalCoordinator` and an investigation store,
`VirtualBrain.run_deliberated_cycle` accepts `curiosity_gap_mappings`. The
coordinator prepares the highest-ranked eligible curiosity candidate without
persisting it. `InternalDeliberator` then compares that candidate in the same
`AutonomyController` decision as context-generated goals, motivation-generated
goals and durable open commitments from `PersistentGoalStore`.

Only after this unified decision selects the curiosity candidate does
`VirtualBrain` start the investigation and append the corresponding event to
its cycle journal. If another goal wins, no curiosity investigation is opened.
The selected cycle ID is shared by the homeostatic proposal, investigation and
brain journal; when a homeostatic proposal is supplied and no explicit cycle
ID is given, its cycle ID anchors the integrated deliberation.

The bridge, outcome learner and coordinator are injected explicitly. This
keeps self-model evidence policy and persistence configuration under the
caller's control.

## Follow-up curiosity across investigation cycles

A closed investigation can record unresolved questions in remaining_unknowns.
SelfModelLearningBridge.propose_follow_up_curiosity_goals() turns only those
recorded unknowns into bounded candidates and suppresses questions already
present in the investigation history.

CuriosityGoalCoordinator.deliberate_follow_up() adds the same integrated
selection path used for initial gaps: it converts follow-up candidates to the
existing CuriosityQuestion contract, ranks them with CuriositySelector under
the current homeostatic stability pressure, combines bounded homeostatic and
motivational drive adjustments, and submits the selected candidate alongside
context-generated goals to the same AutonomyController.

A child investigation is persisted only when the final autonomy decision
selects that curiosity candidate. The child record stores
`parent_investigation_id` as a self-referential foreign key, so lineage remains
queryable after restart rather than existing only in a goal ID or free-text
selection rationale. A child may reference only an existing closed parent.
Existing SQLite databases receive an additive nullable-column migration;
historical investigations remain root records and their data is preserved.
Its goal ID and selection rationale also retain the source investigation ID
and exact unresolved question. A caller may supply an explicit hypothesis;
otherwise the record states that no explanation is presumed. Follow-up
selection does not execute research or external actions.

For end-to-end operation, VirtualBrain.run_deliberated_cycle() accepts
curiosity_follow_up_investigation_id together with
curiosity_follow_up_mappings. It prepares the follow-up candidate without
persisting it, submits that candidate to the same unified deliberation as
context-generated goals and durable commitments, then persists the child
investigation only if the unified winner is that candidate. The brain journal
links the new investigation event to evidence already recorded by the parent.
Initial gap mappings and follow-up mappings are mutually exclusive in one
cycle, preventing two independent curiosity previews from competing under
ambiguous provenance.

## Example

```python
from machina import (
    AutonomyController,
    CuriosityGoalCoordinator,
    CuriosityInvestigationStore,
    GoalOutcomeLearner,
    SelfModel,
    SelfModelLearningBridge,
)

model = SelfModel()
learner = GoalOutcomeLearner("outcomes.sqlite3")
store = CuriosityInvestigationStore("curiosity.sqlite3")
bridge = SelfModelLearningBridge(model, learner)
coordinator = CuriosityGoalCoordinator(bridge, AutonomyController())

result = coordinator.deliberate(
    {
        "memory.coherence": {
            "question": "Which evidence explains this contradiction?",
            "hypothesis": "The observations may refer to different contexts.",
            "information_gain": 0.9,
            "impact": 0.8,
            "urgency": 0.7,
            "estimated_cost": 0.2,
            "risk": 0.05,
        }
    },
    cycle_id="cycle-001",
    investigation_store=store,
)

assert result["execution_performed"] is False
```

For a full brain cycle, inject the same controller into the deliberator and
coordinator, then pass the gap mappings to `run_deliberated_cycle`. VirtualBrain
enforces this identity contract during construction: if both components are
configured with different controller instances, construction fails before the
event journal is opened. This prevents curiosity coordination and final
deliberation from silently using different autonomy policies.

```python
from machina import (
    AutonomyContext, AutonomyController, CuriosityGoalCoordinator,
    GoalOutcomeLearner, InternalDeliberator, PersistentGoalStore,
    SelfModel, SelfModelLearningBridge, VirtualBrain,
)

controller = AutonomyController()
goals = PersistentGoalStore("goals.sqlite3")
learner = GoalOutcomeLearner("outcomes.sqlite3")
coordinator = CuriosityGoalCoordinator(
    SelfModelLearningBridge(SelfModel(), learner), controller
)
brain = VirtualBrain(
    "brain.sqlite3",
    internal_deliberator=InternalDeliberator(controller, goals),
    curiosity_investigation_path="curiosity.sqlite3",
    curiosity_goal_coordinator=coordinator,
)
result = brain.run_deliberated_cycle(
    "Review an unresolved memory gap.",
    AutonomyContext(memory_count=1),
    curiosity_gap_mappings={
        "memory.coherence": {
            "question": "Which evidence explains this gap?",
            "hypothesis": "A missing retrieval relation may be involved.",
            "information_gain": 0.9,
            "impact": 0.8,
            "urgency": 0.7,
            "estimated_cost": 0.2,
            "risk": 0.05,
        }
    },
)
```


## Querying persisted investigation lineage

`CuriosityInvestigationStore.investigation_lineage(investigation_id)`
returns the selected investigation together with its ancestors and descendants.
Ancestors are ordered oldest-first and descendants follow durable insertion
order, preserving parent-before-child traversal. A migrated monotonic
`lineage_sequence` supplies that order instead of relying on SQLite's
ephemeral `rowid`, which can be reassigned during database compaction. The
method uses recursive SQLite queries and a single read transaction, so the
returned graph is consistent within one database snapshot. It is read-only: it does not create
goals, alter investigation status, infer semantic relationships, or execute
research. This query surface makes multi-generation investigation history
available to later follow-up planners without introducing a second memory
store or changing the existing single-parent follow-up contract.

## Experience-backed strategic review and causal experiment registration

`ExperienceMemoryStore` produces evaluator-grounded autobiographical reports. Their repeated
patterns are descriptive and explicitly non-causal. `StrategySelfReviewStore`
accepts a caller-authored, testable alternative only when the report includes
enough evaluated repetitions, matching evidence references and explicit
confounders.

A strategy proposal must receive an explicit `approved` decision before it can be
registered with `CausalExperimentStore`. Registration maps the current strategy to the
control arm and the proposed alternative to the treatment arm. The registration
also stores a durable proposal-to-experiment link and is idempotent for matching
inputs; conflicting reuse of either identity is rejected.

Registration creates only an experiment definition. It does not assign trials,
execute either strategy, infer a causal effect or change policy. A separately
defined protocol must be carried out and evaluator-backed outcomes recorded
before `CausalExperimentStore.report()` can estimate a comparison. When a
confirmed strategy outcome is projected into a trial, its recorded action must
match the experiment's configured treatment or control label for the requested
arm; mismatches are rejected before persistence. For matched designs, the
caller-supplied context key must also equal the normalized context recorded in
the outcome event, so a trial cannot be assigned to an unrelated comparison
pair. Observational associations
and insufficient samples remain ineligible for causal belief updates. Eligible
randomized or matched reports can be passed explicitly to
`SelfModelLearningBridge.update_belief_from_causal_experiment()`, which records a
bounded inferred belief with its evidence references; it does not prove an
individual counterfactual.

The intended review path is therefore:

1. record and evaluate repeated experiences;
2. propose a testable strategy alternative with confounders;
3. record an explicit approval or rejection;
4. register an approved experiment and its protocol reference;
5. collect trials separately and review the resulting evidence;
6. update inferred beliefs only when the causal-design and uncertainty gates
   are satisfied.

## Validation and research boundary

Unit and integration tests must verify that:

- homeostatic pressure reduces exploration weighting and its drive adjustments
  reach the final autonomy policy within the controller's stricter clamp;
- temporal motivational pressure combines with homeostatic feedback without
  exceeding configured bounds;
- prior questions are suppressed by persistent investigation history;
- an investigation is persisted only when autonomy selects the curiosity goal;
- belief evidence references remain visible in selection provenance;
- risky and external-action goals remain rejected by the existing policies.

These mechanisms demonstrate operational goal generation, selection and
persistence. They do not establish subjective curiosity, desire, consciousness
or metaphysical free will. Any consciousness claim remains an experimental
hypothesis requiring independent operationalization and falsifiable tests.
```


## Concurrent curiosity review integrity

Curiosity evidence review holds an SQLite `BEGIN IMMEDIATE` transaction from the review-ID lookup through the optional self-model update and immutable report write. Independent connections therefore serialize the same review ID: one call applies the update and records the report, while a matching retry observes the stored fingerprint and does not apply a second revision. The transaction is released on failure, and the existing fingerprint-based retry path remains necessary because the self-model and investigation ledger are separate stores rather than one atomic database transaction.

## Curiosity review replay and belief restoration

A curiosity review report and a `SelfModel` snapshot are separate persistence
artifacts. When a caller restores a snapshot from before a successfully recorded
review and replays the same review ID and request fingerprint, the bridge
reconciles the reviewed belief into that restored model if the review marker is
absent from its current belief and revision history. A matching replay against
a model that already contains the review marker remains idempotent and does not
create another revision.

Recovery also checks both the previous and new belief records in revision
history. This matters when a review updated the model but its report write
failed, a later review superseded that belief, and the first review is retried:
the earlier review is recognized in the later revision's previous value, so
recovery does not overwrite the newer belief.

The model snapshot and investigation ledger are still not one atomic storage
transaction. Callers remain responsible for persisting and restoring
`SelfModel.snapshot()`; replay reconciles a restored snapshot with the durable
review report rather than claiming cross-store atomicity.


## Drive-aware curiosity ranking

- Curiosity questions retain the drive that generated each candidate; the default remains `curiosity` for callers that do not specify one.
- `CuriositySelector` accepts bounded per-drive feedback and adds a clamped adjustment ([-0.15, 0.15]) to the candidate score. The coordinator combines homeostatic adjustments with temporal motivational urgency before invoking the selector.
- `VirtualBrain.run_deliberated_cycle` supplies the configured `MotivationSystem` to both initial and follow-up curiosity previews. The same final motivation/homeostasis feedback still participates in the unified `InternalDeliberator` decision, while the preview remains non-persistent until that final decision selects the candidate.
- This is a bounded ranking heuristic; it does not execute an investigation or imply subjective needs or consciousness.


### Shared motivational feedback policy

The curiosity coordinator prefers `MotivationSystem.temporal_autonomy_adjustments()`, the same canonical feedback mapping used by `InternalDeliberator`. This keeps curiosity preview ranking aligned with the final autonomy policy if the motivation implementation later adds calibrated or conflict-aware adjustments. For backward compatibility, structural motivation providers that expose only `temporal_urgencies()` retain the existing bounded urgency-based fallback. Both paths validate drive names and finite adjustment bounds before the selector receives them. Initial and follow-up regressions verify that the canonical provider is reused rather than independently re-deriving its policy.


### Aggregating homeostatic signals by drive

When multiple sustained telemetry rules target the same drive, `HomeostaticRegulator` collects every signed correction, sums the contributions with stable summation, and clamps only the final aggregate to [-0.3, 0.3]. Clamping intermediate partial sums would make mixed positive and negative corrections depend on mapping insertion order near the bound. The regulator therefore produces one deterministic, bounded adjustment per drive; regressions cover both unsaturated and saturated mixed-sign aggregates in opposite insertion orders.


## Stable multi-source drive feedback aggregation

The curiosity coordinator combines homeostatic and motivational feedback before
passing one bounded adjustment per drive to the selector and final autonomy
decision. The merge helper validates each source in the existing
`[-0.3, 0.3]` range, uses stable summation across all providers, and applies
the shared bound once after aggregation. This avoids source-order effects when
future integrations add a third or later feedback provider with mixed-sign
contributions. The change does not alter the current two-source values or
increase the allowed feedback range.

## Multi-generation follow-up continuity

A follow-up investigation can itself close with new caller-authored unresolved
questions and become the parent of another follow-up. Each generation is linked
through `parent_investigation_id`; `CuriosityInvestigationStore.investigation_lineage()`
returns the durable ancestry and descendants in insertion order. The bridge
suppresses an exact normalized question already recorded for the same belief
gap, including questions investigated in later generations, while allowing a
new unresolved question to continue the chain. This preserves provenance
without treating a repeated question as new information.

The integration regression `test_follow_up_curiosity_continues_across_multiple_generations`
exercises two follow-up generations, closes the final investigation, reopens
the store, verifies parent/child lineage and source provenance, and confirms
that questions already investigated in descendant records are suppressed.
The test validates continuity and duplicate suppression; it does not claim
that the resulting decisions are empirically better. That requires a separate
controlled longitudinal evaluation.

For `allow_repeat=False`, the final child-persistence operation repeats the
parent/goal duplicate check inside the same SQLite `BEGIN IMMEDIATE` transaction
that inserts the child. This closes the race in which two independent cycles
could both pass proposal-time suppression with differently worded questions
and then persist the same unresolved goal. A losing concurrent cycle leaves the
first child intact and does not append a duplicate investigation event. The
explicit `allow_repeat=True` path bypasses this goal-level guard; the existing
open-question uniqueness constraint still applies.


### System-level temporal feedback contract

`MotivationSystem.temporal_autonomy_adjustments()` is the canonical mapping
consumed by both curiosity preview ranking and `InternalDeliberator`.
It delegates to each drive's persisted temporal pressure and returns one bounded
adjustment per drive. `MotivationalDrive.temporal_autonomy_adjustments()`
provides the corresponding single-drive value. This keeps the final autonomy
score aligned with the feedback used to rank a curiosity candidate; the
instantaneous conflict-adjusted `autonomy_adjustments()` API remains a
separate signal.


### Unified multi-source drive feedback

`merge_drive_adjustments()` is the shared aggregation policy used by
curiosity coordination and final internal deliberation. `VirtualBrain` passes
caller, homeostatic and self-history contributions as separate bounded sources;
the coordinator and final deliberator add the same persisted temporal
motivational mapping before applying one aggregate clamp per drive.

Each source must be finite and within `[-0.3, 0.3]`. Contributions are summed
with stable ordering and `math.fsum()`, then the aggregate is clamped once to
`[-0.3, 0.3]`. The curiosity selector and autonomy scorer apply their existing
downstream per-drive effect bound of `[-0.15, 0.15]`.

This keeps the preview ranking and final unified decision aligned when
caller-supplied, homeostatic, autobiographical and motivational feedback have
mixed signs. It also avoids intermediate saturation changing the sign or
magnitude of the final signal. The integration tests cover both initial and
follow-up curiosity paths.


### Direct autonomy feedback validation

Direct calls to `AutonomyController.choose()` use the same
`merge_drive_adjustments()` validation contract as the coordinator and
deliberator. Each source must be a mapping of non-empty drive names to finite
numbers in `[-0.3, 0.3]`; the downstream per-goal effect remains clamped to
`[-0.15, 0.15]`. This prevents callers from bypassing the shared feedback
contract by invoking the lower-level choice API directly.


### Shared drive-feedback contract

The canonical `merge_drive_adjustments()` implementation lives in `machina.drive_feedback` and is imported by both the autonomy and curiosity-policy layers. This keeps mapping validation, finite-value checks, per-source bounds, stable summation and the single aggregate clamp identical for curiosity preview and final goal scoring. The historical `machina.autonomy.merge_drive_adjustments` import remains available through the module-level re-export.


### Conflict-strength feedback in integrated goal selection

`MotivationSystem.effective_urgencies()` applies each conflict edge as its
strength multiplied by the competing drive's urgency, averages those
strength-scaled contributions across active links, and then applies the
configured conflict gain. A single edge's strength therefore remains
meaningful: increasing it increases inhibition without mutating either raw
drive deficit. Cooperation uses the same bounded mean-contribution pattern.

`MotivationSystem.step()` updates each drive's persistent temporal pressure
from these conflict-adjusted effective urgencies. The canonical
`temporal_autonomy_adjustments()` mapping then carries that pressure into
both curiosity preview and final autonomy scoring. This is intentionally
cycle-based: changing a conflict relation does not mutate stored pressure
until the next motivation step.

The regression suite compares weak and strong single-edge conflicts and
verifies that the resulting adjustment is identical in `CuriositySelector`
and the coordinator's final `AutonomyController` decision. The values are
operational heuristics, not a claim that the system experiences competing
needs.

### Follow-up duplicate suppression

Follow-up identity is anchored to the persisted parent investigation and the
stable goal ID derived from its recorded unresolved item, not only to the
caller-authored wording of the next question. With `allow_repeat=False`, a
rephrased question for an already-persisted child goal is suppressed using the
investigation store. The existing normalized question-history check remains an
additional guard against repeating an equivalent question elsewhere. Explicit
`allow_repeat=True` continues to opt into another investigation.

The parent/goal identity lookup uses the additive composite index
`idx_curiosity_parent_goal_sequence` on `(parent_investigation_id, goal_id,
lineage_sequence)`. Existing databases receive the index through the normal
schema migration; historical investigation records are preserved.


### Follow-up persistence outcome in the VirtualBrain trace

A follow-up can win unified goal selection after another cycle has already
persisted the same parent/goal pair. The final SQLite transaction then
suppresses the duplicate child, and the brain journal deliberately does not
append a second `curiosity.investigation_started` event. The
`curiosity_context.persistence_outcome` trace field distinguishes
`persisted`, `not_selected`, and
`duplicate_suppressed_after_selection`. When a concurrent child already
exists, the trace also records that child's investigation ID and originating
cycle ID. If the duplicate cannot be resolved to a durable child, the outcome
is `persistence_not_confirmed` rather than an unsupported duplicate claim.
This keeps goal selection separate from durable investigation creation and
makes the concurrent outcome auditable.

### Snapshot schema version validation

HomeostaticRegulator and MotivationSystem restore paths validate snapshot schema versions as actual integers, not merely values that compare equal to an integer in Python. Boolean and floating-point versions are rejected, as are non-mapping payloads. MotivationSystem continues to accept its explicitly supported legacy integer schemas (1, 2 and 3) alongside the current schema. This is a metadata integrity check only; valid historical snapshots retain their existing restore behavior.


### Small-sample uncertainty intervals for causal reports

Randomized comparisons now use a Welch two-sample Student-t interval with
Welch-Satterthwaite degrees of freedom. Matched comparisons use paired
differences and a Student-t interval with n_pairs - 1 degrees of freedom.
The critical value is selected conservatively from a two-sided 95% table by
rounding degrees of freedom down to the greatest supported row; values above
120 use the conservative 1.980 critical value.

A zero empirical variance does not produce a zero-width confidence interval.
The report preserves the point estimate but marks its interval unavailable,
and strategy_guidance() returns hold rather than treating a degenerate
interval as certainty. The earlier confidence_interval_95_normal_approx
field remains as a compatibility alias; new callers should use
confidence_interval_95_student_t.

These intervals remain approximations. The store cannot verify random
assignment, protocol adherence, independence, absence of interference or
absence of selection bias. They are decision-support summaries, not proof of
causality and not automatic authorization to change strategy.


### Motivation snapshot restoration across brain restarts

Each successful motivation feedback stage stores a complete `MotivationSystem`
snapshot in the append-only brain event journal. When a new `VirtualBrain` is
constructed with a configured `MotivationSystem`, it restores the latest
committed feedback snapshot before the next deliberation. The caller-provided
object identity is preserved; its drive state, relations and timestep are
rehydrated from the durable snapshot.

If the journal has no motivation feedback yet, the supplied initial
configuration remains authoritative. If the latest feedback event is malformed
or its recorded timestep disagrees with its snapshot, construction fails closed
instead of silently starting from stale defaults. The event's separate timestep
field must itself be a non-negative integer; booleans and floats are rejected
even when Python equality would treat them as equal to an integer snapshot value.
A brain constructed without a `MotivationSystem` does not enable motivation
implicitly.

This complements the existing resume path: a paused cycle still reuses its
persisted `motivation.feedback_applied` event without applying the same
fulfillment twice, while a later cycle after a process restart now begins from
that same durable state. The longitudinal regression exercises two curiosity
decisions separated by a process restart and verifies that the restored
motivational feedback and the next homeostatic proposal reach both selector
preview and final autonomy scoring.

## Durable homeostatic-regulator continuity across VirtualBrain restarts

`VirtualBrain` can optionally receive the existing `HomeostaticRegulator` instance.
When a matching `HomeostaticProposal` is supplied for a deliberated cycle, the
brain stores the regulator snapshot in the append-only `goal.deliberated`
journal artifact. A newly constructed brain restores the latest such snapshot
into the supplied regulator object before another proposal is assessed.

Restoration preserves the caller's regulator and `SelfModel` object identities.
The configured rules and persistence horizon must match the stored snapshot;
a malformed or incompatible latest snapshot fails closed rather than silently
resetting streaks or changing policy. The proposal cycle ID must match the
regulator's latest assessed cycle before its snapshot is recorded.

The caller remains responsible for updating and durably restoring the
`SelfModel` that supplies telemetry. The brain persists the regulator's
temporal streak state, not caller-owned telemetry or observations. Without the
optional regulator parameter, existing proposal-only behavior is unchanged.
This integration only records and restores internal regulation state; it does
not execute actions or grant external permissions.
