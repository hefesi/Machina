"""Persistent, append-only memory for curiosity investigations.

Questions and hypotheses are caller-authored. Evidence is stored separately
from interpretation and must carry an external reference supplied by the caller.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator


class FollowUpAlreadyExists(ValueError):
    """A concurrent cycle already persisted this parent's follow-up goal."""


class CuriosityInvestigationStore:
    """SQLite-backed investigation lifecycle and evidence ledger.

    Investigation identity and evidence are durable across process restarts.
    Records are append-only: evidence cannot be edited/deleted and a closed
    investigation cannot be reopened or closed a second time.
    """

    OUTCOMES = {"answered", "partially_answered", "unanswered", "abandoned"}

    def __init__(self, database: str | Path) -> None:
        self.path = Path(database)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path)
        try:
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS curiosity_investigations (
                    investigation_id TEXT PRIMARY KEY,
                    gap_property TEXT NOT NULL,
                    question TEXT NOT NULL,
                    question_key TEXT NOT NULL,
                    hypothesis TEXT NOT NULL,
                    selection_reason TEXT NOT NULL,
                    cycle_id TEXT NOT NULL,
                    goal_id TEXT NOT NULL,
                    parent_investigation_id TEXT REFERENCES curiosity_investigations(investigation_id),
                    lineage_sequence INTEGER,
                    status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
                    outcome TEXT CHECK (outcome IS NULL OR outcome IN
                        ('answered','partially_answered','unanswered','abandoned')),
                    answer_summary TEXT,
                    remaining_unknowns TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    closed_at TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_curiosity_one_open_question
                    ON curiosity_investigations(gap_property, question_key)
                    WHERE status = 'open';
                CREATE INDEX IF NOT EXISTS idx_curiosity_question_history
                    ON curiosity_investigations(gap_property, question_key, created_at);
                CREATE TABLE IF NOT EXISTS curiosity_evidence (
                    record_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    investigation_id TEXT NOT NULL REFERENCES
                        curiosity_investigations(investigation_id),
                    evidence_ref TEXT NOT NULL,
                    finding TEXT NOT NULL,
                    cycle_id TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(investigation_id, evidence_ref)
                );
                CREATE TABLE IF NOT EXISTS curiosity_reviews (
                    review_id TEXT PRIMARY KEY,
                    investigation_id TEXT NOT NULL REFERENCES curiosity_investigations(investigation_id),
                    report TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS curiosity_closures (
                    investigation_id TEXT PRIMARY KEY REFERENCES
                        curiosity_investigations(investigation_id),
                    cycle_id TEXT NOT NULL,
                    closed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            # Additive migrations keep historical investigations intact. The explicit
            # sequence preserves insertion order even if SQLite later rewrites rowids
            # (for example during VACUUM). Existing databases avoid a write lock on
            # every open; only connections that observe incomplete migration work
            # enter the serialized schema-upgrade transaction.
            columns = {
                row["name"]
                for row in self._db.execute("PRAGMA table_info(curiosity_investigations)")
            }
            indexes = {
                row["name"]
                for row in self._db.execute("PRAGMA index_list(curiosity_investigations)")
            }
            needs_migration = (
                "parent_investigation_id" not in columns
                or "lineage_sequence" not in columns
                or "idx_curiosity_lineage_sequence" not in indexes
                or "idx_curiosity_parent_investigation" not in indexes
                or "idx_curiosity_parent_goal_sequence" not in indexes
            )
            if "lineage_sequence" in columns:
                needs_migration = needs_migration or (
                    self._db.execute(
                        "SELECT 1 FROM curiosity_investigations "
                        "WHERE lineage_sequence IS NULL LIMIT 1"
                    ).fetchone() is not None
                )
            if needs_migration:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    columns = {
                        row["name"]
                        for row in self._db.execute("PRAGMA table_info(curiosity_investigations)")
                    }
                    if "parent_investigation_id" not in columns:
                        self._db.execute(
                            "ALTER TABLE curiosity_investigations "
                            "ADD COLUMN parent_investigation_id TEXT "
                            "REFERENCES curiosity_investigations(investigation_id)"
                        )
                    if "lineage_sequence" not in columns:
                        self._db.execute(
                            "ALTER TABLE curiosity_investigations ADD COLUMN lineage_sequence INTEGER"
                        )

                    next_sequence = self._db.execute(
                        "SELECT COALESCE(MAX(lineage_sequence), 0) + 1 "
                        "FROM curiosity_investigations"
                    ).fetchone()[0]
                    legacy_rows = self._db.execute(
                        "SELECT investigation_id FROM curiosity_investigations "
                        "WHERE lineage_sequence IS NULL ORDER BY rowid"
                    ).fetchall()
                    for row in legacy_rows:
                        self._db.execute(
                            "UPDATE curiosity_investigations SET lineage_sequence=? "
                            "WHERE investigation_id=?",
                            (next_sequence, row["investigation_id"]),
                        )
                        next_sequence += 1

                    self._db.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS idx_curiosity_lineage_sequence "
                        "ON curiosity_investigations(lineage_sequence)"
                    )
                    self._db.execute(
                        "CREATE INDEX IF NOT EXISTS idx_curiosity_parent_investigation "
                        "ON curiosity_investigations(parent_investigation_id)"
                    )
                    self._db.execute(
                        "CREATE INDEX IF NOT EXISTS idx_curiosity_parent_goal_sequence "
                        "ON curiosity_investigations("
                        "parent_investigation_id, goal_id, lineage_sequence)"
                    )
                    self._db.commit()
                except Exception:
                    self._db.rollback()
                    raise

        except Exception:
            self._db.close()
            raise
    def close(self) -> None:
        self._db.close()

    @contextmanager
    def review_transaction(self) -> Iterator[None]:
        """Serialize review lookup, model update and immutable report write.

        The immediate transaction is held across the caller's self-model
        mutation so independent connections cannot apply the same review ID
        concurrently. The self-model and investigation ledger are still
        separate stores; retry recovery remains necessary after a process
        failure between their writes.
        """
        if self._db.in_transaction:
            raise RuntimeError("curiosity review transaction cannot be nested")
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise

    @contextmanager
    def _read_snapshot(self) -> Iterator[None]:
        """Keep multi-query reads on one SQLite snapshot.

        Nested callers reuse their existing transaction, including write
        transactions used by lifecycle and review operations.
        """
        owns_transaction = not self._db.in_transaction
        if owns_transaction:
            self._db.execute("BEGIN")
        try:
            yield
            if owns_transaction:
                self._db.commit()
        except Exception:
            if owns_transaction:
                self._db.rollback()
            raise

    @staticmethod
    def _label(value: str, name: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
        return value.strip()

    @staticmethod
    def _question_key(question: str) -> str:
        return " ".join(question.casefold().split())

    @staticmethod
    def _unknowns(values: Iterable[str]) -> list[str]:
        if isinstance(values, (str, bytes)):
            raise ValueError("remaining_unknowns must be an iterable of non-empty strings")
        try:
            result = [CuriosityInvestigationStore._label(item, "remaining unknown") for item in values]
        except TypeError as exc:
            raise ValueError("remaining_unknowns must be an iterable of non-empty strings") from exc
        if len(set(item.casefold() for item in result)) != len(result):
            raise ValueError("remaining_unknowns must not contain duplicates")
        return result

    def start_investigation(
        self,
        investigation_id: str,
        *,
        gap_property: str,
        question: str,
        hypothesis: str,
        selection_reason: str,
        cycle_id: str,
        goal_id: str,
        parent_investigation_id: str | None = None,
        deduplicate_follow_up: bool = False,
    ) -> dict[str, Any]:
        key = self._label(investigation_id, "investigation_id")
        prop = self._label(gap_property, "gap_property")
        prompt = self._label(question, "question")
        theory = self._label(hypothesis, "hypothesis")
        reason = self._label(selection_reason, "selection_reason")
        cycle = self._label(cycle_id, "cycle_id")
        goal = self._label(goal_id, "goal_id")
        parent_key = (
            self._label(parent_investigation_id, "parent_investigation_id")
            if parent_investigation_id is not None else None
        )
        if not isinstance(deduplicate_follow_up, bool):
            raise ValueError("deduplicate_follow_up must be a boolean")
        if deduplicate_follow_up and parent_key is None:
            raise ValueError("deduplicate_follow_up requires parent_investigation_id")
        if self._db.in_transaction:
            raise RuntimeError("start_investigation cannot run inside an existing transaction")
        self._db.execute("BEGIN IMMEDIATE")
        try:
            if parent_key is not None:
                if parent_key == key:
                    raise ValueError("an investigation cannot be its own parent")
                parent = self._db.execute(
                    "SELECT status FROM curiosity_investigations WHERE investigation_id=?",
                    (parent_key,),
                ).fetchone()
                if parent is None:
                    raise ValueError("unknown parent_investigation_id")
                if parent["status"] != "closed":
                    raise ValueError("parent_investigation_id must refer to a closed investigation")
                if deduplicate_follow_up:
                    existing = self._db.execute(
                        "SELECT investigation_id FROM curiosity_investigations "
                        "WHERE parent_investigation_id=? AND goal_id=? "
                        "ORDER BY lineage_sequence LIMIT 1",
                        (parent_key, goal),
                    ).fetchone()
                    if existing is not None:
                        raise FollowUpAlreadyExists(
                            "follow-up goal already exists for this parent investigation"
                        )
            next_sequence = self._db.execute(
                "SELECT COALESCE(MAX(lineage_sequence), 0) + 1 "
                "FROM curiosity_investigations"
            ).fetchone()[0]
            self._db.execute(
                """INSERT INTO curiosity_investigations
                (investigation_id, gap_property, question, question_key,
                 hypothesis, selection_reason, cycle_id, goal_id,
                 parent_investigation_id, lineage_sequence, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')""",
                (
                    key, prop, prompt, self._question_key(prompt), theory, reason,
                    cycle, goal, parent_key, next_sequence,
                ),
            )
            self._db.commit()
        except sqlite3.IntegrityError as exc:
            self._db.rollback()
            raise ValueError(
                "investigation_id already exists or an equivalent question is already open"
            ) from exc
        except Exception:
            self._db.rollback()
            raise
        return self.get_investigation(key)

    def record_evidence(
        self,
        investigation_id: str,
        *,
        evidence_ref: str,
        finding: str,
        cycle_id: str,
    ) -> dict[str, Any]:
        """Append evidence only while the investigation is still open.

        Reserve the SQLite write lock before reading lifecycle status. This
        prevents a concurrent close from committing between the status check
        and the evidence insert.
        """
        key = self._label(investigation_id, "investigation_id")
        ref = self._label(evidence_ref, "evidence_ref")
        note = self._label(finding, "finding")
        cycle = self._label(cycle_id, "cycle_id")
        if self._db.in_transaction:
            raise RuntimeError("record_evidence cannot run inside an existing transaction")
        self._db.execute("BEGIN IMMEDIATE")
        try:
            investigation = self.get_investigation(key)
            if investigation["status"] != "open":
                raise ValueError("cannot add evidence to a closed investigation")
            cursor = self._db.execute(
                """INSERT INTO curiosity_evidence
                (investigation_id, evidence_ref, finding, cycle_id)
                VALUES (?, ?, ?, ?)""",
                (key, ref, note, cycle),
            )
            self._db.commit()
        except sqlite3.IntegrityError as exc:
            self._db.rollback()
            raise ValueError("evidence_ref has already been recorded for this investigation") from exc
        except Exception:
            self._db.rollback()
            raise
        return {
            "record_id": int(cursor.lastrowid), "investigation_id": key,
            "evidence_ref": ref, "finding": note, "cycle_id": cycle,
        }

    def close_investigation(
        self,
        investigation_id: str,
        *,
        outcome: str,
        answer_summary: str,
        remaining_unknowns: Iterable[str],
        cycle_id: str,
    ) -> dict[str, Any]:
        key = self._label(investigation_id, "investigation_id")
        result = self._label(outcome, "outcome")
        if result not in self.OUTCOMES:
            raise ValueError("outcome must be answered, partially_answered, unanswered, or abandoned")
        summary = self._label(answer_summary, "answer_summary")
        unknowns = self._unknowns(remaining_unknowns)
        cycle = self._label(cycle_id, "cycle_id")
        if self._db.in_transaction:
            raise RuntimeError("close_investigation cannot run inside an existing transaction")

        # Serialize the status transition and its immutable closure event. If
        # either write fails, both changes roll back and the store remains usable.
        self._db.execute("BEGIN IMMEDIATE")
        try:
            cursor = self._db.execute(
                """UPDATE curiosity_investigations
                SET status='closed', outcome=?, answer_summary=?,
                    remaining_unknowns=?, closed_at=CURRENT_TIMESTAMP
                WHERE investigation_id=? AND status='open'""",
                (result, summary, json.dumps(unknowns, ensure_ascii=False), key),
            )
            if cursor.rowcount != 1:
                exists = self._db.execute(
                    "SELECT 1 FROM curiosity_investigations WHERE investigation_id=?",
                    (key,),
                ).fetchone()
                if exists is None:
                    raise ValueError("unknown investigation_id")
                raise ValueError("investigation is already closed")

            self._db.execute(
                """CREATE TABLE IF NOT EXISTS curiosity_closures (
                    investigation_id TEXT PRIMARY KEY REFERENCES
                        curiosity_investigations(investigation_id),
                    cycle_id TEXT NOT NULL,
                    closed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            self._db.execute(
                "INSERT INTO curiosity_closures (investigation_id, cycle_id) VALUES (?, ?)",
                (key, cycle),
            )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return self.get_investigation(key)

    def record_review(self, review_id: str, investigation_id: str, report: dict[str, Any]) -> dict[str, Any]:
        """Persist one immutable assessment report per caller-supplied review ID."""
        review = self._label(review_id, "review_id")
        key = self._label(investigation_id, "investigation_id")
        if not isinstance(report, dict):
            raise ValueError("report must be a mapping")
        payload = json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False)
        owns_transaction = not self._db.in_transaction
        if owns_transaction:
            self._db.execute("BEGIN IMMEDIATE")
        try:
            self.get_investigation(key)
            self._db.execute(
                "INSERT INTO curiosity_reviews (review_id, investigation_id, report) VALUES (?, ?, ?)",
                (review, key, payload),
            )
            if owns_transaction:
                self._db.commit()
        except sqlite3.IntegrityError as exc:
            if owns_transaction:
                self._db.rollback()
            raise ValueError("review_id already exists") from exc
        except Exception:
            if owns_transaction:
                self._db.rollback()
            raise
        return self.get_review(review)

    def get_review(self, review_id: str) -> dict[str, Any]:
        review = self._label(review_id, "review_id")
        row = self._db.execute(
            "SELECT review_id, investigation_id, report, created_at FROM curiosity_reviews WHERE review_id=?",
            (review,),
        ).fetchone()
        if row is None:
            raise ValueError("unknown review_id")
        result = dict(row)
        result["report"] = json.loads(result["report"])
        return result

    def find_review(self, review_id: str) -> dict[str, Any] | None:
        review = self._label(review_id, "review_id")
        row = self._db.execute("SELECT 1 FROM curiosity_reviews WHERE review_id=?", (review,)).fetchone()
        return self.get_review(review) if row else None

    def get_investigation(self, investigation_id: str) -> dict[str, Any]:
        key = self._label(investigation_id, "investigation_id")
        with self._read_snapshot():
            row = self._db.execute(
                "SELECT * FROM curiosity_investigations WHERE investigation_id=?", (key,)
            ).fetchone()
            if row is None:
                raise ValueError("unknown investigation_id")
            result = dict(row)
            result["remaining_unknowns"] = json.loads(result["remaining_unknowns"])
            result["evidence"] = [
                dict(item) for item in self._db.execute(
                    "SELECT record_id, evidence_ref, finding, cycle_id, created_at "
                    "FROM curiosity_evidence WHERE investigation_id=? ORDER BY record_id",
                    (key,),
                ).fetchall()
            ]
            closure = self._db.execute(
                "SELECT cycle_id FROM curiosity_closures WHERE investigation_id=?", (key,)
            ).fetchone()
            result["closed_cycle_id"] = closure["cycle_id"] if closure else None
            return result

    def investigation_lineage(self, investigation_id: str) -> dict[str, Any]:
        """Return one investigation's ancestors and descendants from durable lineage.

        Ancestors are ordered oldest-first; descendants follow insertion order,
        which is parent-before-child because a parent must be closed before a
        child can be created. Recursive UNION deduplicates IDs, so even a
        malformed legacy cycle cannot make the query recurse indefinitely.
        The read transaction keeps all three result groups on one snapshot.
        """
        key = self._label(investigation_id, "investigation_id")
        if self._db.in_transaction:
            raise RuntimeError("investigation_lineage cannot run inside an existing transaction")
        self._db.execute("BEGIN")
        try:
            root = self.get_investigation(key)
            ancestor_rows = self._db.execute(
                """WITH RECURSIVE ancestor_ids(investigation_id) AS (
                    SELECT parent_investigation_id
                    FROM curiosity_investigations
                    WHERE investigation_id=? AND parent_investigation_id IS NOT NULL
                    UNION
                    SELECT parent.parent_investigation_id
                    FROM curiosity_investigations AS parent
                    JOIN ancestor_ids AS current
                      ON parent.investigation_id = current.investigation_id
                    WHERE parent.parent_investigation_id IS NOT NULL
                )
                SELECT investigation_id
                FROM curiosity_investigations
                WHERE investigation_id IN (
                    SELECT investigation_id FROM ancestor_ids
                ) AND investigation_id <> ?
                ORDER BY lineage_sequence ASC""",
                (key, key),
            ).fetchall()
            descendant_rows = self._db.execute(
                """WITH RECURSIVE descendant_ids(investigation_id) AS (
                    SELECT investigation_id
                    FROM curiosity_investigations
                    WHERE investigation_id=?
                    UNION
                    SELECT child.investigation_id
                    FROM curiosity_investigations AS child
                    JOIN descendant_ids AS parent
                      ON child.parent_investigation_id = parent.investigation_id
                )
                SELECT investigation_id
                FROM curiosity_investigations
                WHERE investigation_id IN (
                    SELECT investigation_id FROM descendant_ids
                ) AND investigation_id <> ?
                ORDER BY lineage_sequence ASC""",
                (key, key),
            ).fetchall()
            ancestors = [
                self.get_investigation(row["investigation_id"])
                for row in ancestor_rows
            ]
            descendants = [
                self.get_investigation(row["investigation_id"])
                for row in descendant_rows
            ]
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return {
            "investigation": root,
            "ancestors": ancestors,
            "descendants": descendants,
        }

    def open_investigations(self) -> list[dict[str, Any]]:
        """Return one consistent snapshot of open investigations in creation order."""
        with self._read_snapshot():
            rows = self._db.execute(
                "SELECT investigation_id FROM curiosity_investigations "
                "WHERE status='open' ORDER BY lineage_sequence"
            ).fetchall()
            return [self.get_investigation(row["investigation_id"]) for row in rows]

    def history(self, *, gap_property: str | None = None) -> list[dict[str, Any]]:
        """Return investigation history from one consistent database snapshot."""
        with self._read_snapshot():
            query = "SELECT investigation_id FROM curiosity_investigations"
            params: tuple[Any, ...] = ()
            if gap_property is not None:
                query += " WHERE gap_property=?"
                params = (self._label(gap_property, "gap_property"),)
            query += " ORDER BY lineage_sequence"
            return [self.get_investigation(row["investigation_id"])
                    for row in self._db.execute(query, params).fetchall()]

    def has_prior_question(self, gap_property: str, question: str) -> bool:
        prop = self._label(gap_property, "gap_property")
        prompt = self._label(question, "question")
        row = self._db.execute(
            """SELECT 1 FROM curiosity_investigations
            WHERE gap_property=? AND question_key=? LIMIT 1""",
            (prop, self._question_key(prompt)),
        ).fetchone()
        return row is not None

    def has_open_question(self, gap_property: str, question: str) -> bool:
        prop = self._label(gap_property, "gap_property")
        prompt = self._label(question, "question")
        row = self._db.execute(
            """SELECT 1 FROM curiosity_investigations
            WHERE gap_property=? AND question_key=? AND status='open' LIMIT 1""",
            (prop, self._question_key(prompt)),
        ).fetchone()
        return row is not None

    def _follow_up_goal_id(self, parent: str, goal: str) -> str | None:
        row = self._db.execute(
            """SELECT investigation_id FROM curiosity_investigations
            WHERE parent_investigation_id=? AND goal_id=?
            ORDER BY lineage_sequence DESC LIMIT 1""",
            (parent, goal),
        ).fetchone()
        return row["investigation_id"] if row is not None else None

    def has_follow_up_goal(
        self, parent_investigation_id: str, goal_id: str
    ) -> bool:
        """Return whether this parent already has a persisted child for goal_id."""
        parent = self._label(parent_investigation_id, "parent_investigation_id")
        goal = self._label(goal_id, "goal_id")
        return self._follow_up_goal_id(parent, goal) is not None

    def get_follow_up_goal(
        self, parent_investigation_id: str, goal_id: str
    ) -> dict[str, Any] | None:
        """Return the latest durable child for a parent/goal pair, if present.

        The read snapshot keeps the identity lookup and investigation details
        consistent while another cycle may be persisting follow-up work.
        """
        parent = self._label(parent_investigation_id, "parent_investigation_id")
        goal = self._label(goal_id, "goal_id")
        with self._read_snapshot():
            investigation_id = self._follow_up_goal_id(parent, goal)
            return (
                self.get_investigation(investigation_id)
                if investigation_id is not None else None
            )
