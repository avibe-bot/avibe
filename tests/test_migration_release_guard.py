"""Cover the migration release guard's graph and attestation properties.

The synthetic tests pin the detection itself, so the guard cannot decay into something
that passes because it stopped looking. The repository tests run the guard for real and
exercise the release-history invariants it owns. Migration safety is intentionally an
explicit, finite attestation contract; these tests do not infer data guarantees from
Python or SQL source.

Anything reading release history needs tags, which a shallow CI checkout does not have.
Those tests skip there and the ``migration-release-guard`` workflow runs the same
properties through the CLI with the full history fetched.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import inspect
import io
import itertools
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path

import pytest

from tests.fixtures.post_cut_graph import successor  # noqa: F401
from alembic.script.revision import Revision

from scripts import migration_release_guard as guard
from scripts.release_package_version import package_version_from_release_tag
from storage.migrations import background_tables_ready

pytestmark = pytest.mark.no_sqlite_template


def _release_history() -> list[str]:
    try:
        return guard.released_tags()
    except guard.MigrationGuardError:
        return []


RELEASE_HISTORY = _release_history()

# The last release before the splice shipped. Comparing today's graph against it must
# still surface the rechain, which is what proves the guard detects the real defect and
# not merely a synthetic one.
SPLICED_BASELINE = "v3.0.10"
SPLICED_REVISION = "20260806_0047"

requires_release_history = pytest.mark.skipif(
    not RELEASE_HISTORY,
    reason=(
        "this checkout has no release tags carrying migrations; the migration-release-guard "
        "workflow runs these properties with fetch-depth: 0"
    ),
)
requires_spliced_baseline = pytest.mark.skipif(
    SPLICED_BASELINE not in RELEASE_HISTORY,
    reason=f"{SPLICED_BASELINE} is not present in this checkout",
)


def _graphs(monkeypatch, shipped: dict[str, str], current: dict[str, str]) -> None:
    monkeypatch.setattr(guard, "released_sources", lambda tag: shipped)
    monkeypatch.setattr(guard, "working_tree_sources", lambda: current)


def _revision_file(revision: str, down_revision: str, *, annotated: bool = False, **edges: str) -> str:
    """A migration module declaring exactly the graph fields it is given."""
    revision_type, parent_type = (": str", ": str | None") if annotated else ("", "")
    lines = [f'revision{revision_type} = "{revision}"', f"down_revision{parent_type} = {down_revision}"]
    lines += [f"{field} = {value}" for field, value in edges.items()]
    return '"""a migration"""\n\n' + "\n".join(lines) + "\n"


# One revision of every shape the real graph contains: a root with no parent, an ordinary
# linear child declared in the annotated form, a sibling branch carrying a branch label,
# and a merge with a tuple parent and a dependency edge. Seeding every shape rather than
# listing the ones that must not regress means a shape introduced later is covered the
# moment it joins this table, without editing a single test.
SHIPPED_REVISIONS = (
    ("20260101_0001", "root", "None", {}),
    ("20260102_0002", "linear", '"20260101_0001"', {"annotated": True}),
    ("20260103_0003", "branch", '"20260101_0001"', {"branch_labels": '("side",)'}),
    ("20260104_0004", "merge", '("20260102_0002", "20260103_0003")', {"depends_on": '"20260103_0003"'}),
)

SHIPPED_GRAPH = {
    f"{revision}_{slug}.py": _revision_file(revision, down_revision, **edges)
    for revision, slug, down_revision, edges in SHIPPED_REVISIONS
}


def test_an_unchanged_graph_reports_nothing(monkeypatch):
    _graphs(monkeypatch, SHIPPED_GRAPH, dict(SHIPPED_GRAPH))

    assert guard.rechained_revisions("v0.0.0") == []
    assert guard.new_slot_collisions("v0.0.0") == {}


@pytest.mark.parametrize(
    ("revision", "slug", "edges"),
    [(revision, slug, edges) for revision, slug, _, edges in SHIPPED_REVISIONS],
)
def test_repointing_any_released_revision_is_reported(monkeypatch, revision, slug, edges):
    current = dict(SHIPPED_GRAPH)
    current[f"{revision}_{slug}.py"] = _revision_file(revision, '"20269999_9999"', **edges)
    _graphs(monkeypatch, SHIPPED_GRAPH, current)

    problems = guard.rechained_revisions("v0.0.0")
    assert len(problems) == 1
    assert revision in problems[0]


@pytest.mark.parametrize("field", guard.GRAPH_EDGES)
def test_changing_any_edge_alembic_orders_by_is_reported(monkeypatch, field):
    """Every field Alembic builds its graph from, not just the parent pointer.

    ``depends_on`` and ``branch_labels`` reorder a graph as surely as ``down_revision``
    does, and a dependency added behind a revision users are already stamped at is the
    outage's exact shape: fresh databases traverse it, existing ones record it as
    satisfied. Parametrizing off ``GRAPH_EDGES`` means a field added to the guard is
    covered here without editing this test.
    """
    declarations = {"down_revision": '"20260101_0001"'} | {field: '"20260103_0003"'}
    current = dict(SHIPPED_GRAPH)
    current["20260102_0002_linear.py"] = _revision_file("20260102_0002", annotated=True, **declarations)
    _graphs(monkeypatch, SHIPPED_GRAPH, current)

    problems = guard.rechained_revisions("v0.0.0")

    assert len(problems) == 1
    assert field in problems[0]


def test_the_compared_fields_are_what_alembic_builds_its_graph_from():
    """The field list is measured against Alembic, never maintained by hand here.

    A field Alembic orders revisions by and this guard does not read is a hole of exactly
    the outage's shape -- the graph changes and every comparison still matches. Anchoring
    to the constructor means a field added upstream fails this test rather than going
    unwatched for however long it takes someone to notice.
    """
    parameters = set(inspect.signature(Revision.__init__).parameters) - {"self"}

    assert set(guard.GRAPH_FIELDS.values()) == parameters


@pytest.mark.parametrize(
    ("shipped", "respelled"),
    [('"20260101_0001"', '("20260101_0001",)'), ('("20260101_0001",)', '"20260101_0001"')],
    ids=["scalar-to-tuple", "tuple-to-scalar"],
)
def test_a_spelling_alembic_reads_identically_is_not_drift(monkeypatch, shipped, respelled):
    """Normalization is Alembic's, so the guard agrees with it about what changed.

    A guard that reported a re-spelling would be red for an edit that changes nothing,
    and a guard people expect to be wrong is one they stop reading.
    """
    _graphs(
        monkeypatch,
        dict(SHIPPED_GRAPH) | {"20260102_0002_linear.py": _revision_file("20260102_0002", shipped)},
        dict(SHIPPED_GRAPH) | {"20260102_0002_linear.py": _revision_file("20260102_0002", respelled)},
    )

    assert guard.rechained_revisions("v0.0.0") == []


def test_deleting_a_released_revision_is_reported(monkeypatch):
    current = {name: source for name, source in SHIPPED_GRAPH.items() if "linear" not in name}
    _graphs(monkeypatch, SHIPPED_GRAPH, current)

    problems = guard.rechained_revisions("v0.0.0")
    assert len(problems) == 1
    assert "20260102_0002" in problems[0]


def test_a_slot_taken_twice_since_the_baseline_is_reported(monkeypatch):
    current = dict(SHIPPED_GRAPH)
    current["20260105_0004_second_claim.py"] = _revision_file("20260105_0004", '"20260104_0004"')
    _graphs(monkeypatch, SHIPPED_GRAPH, current)

    assert guard.new_slot_collisions("v0.0.0") == {
        "0004": {"20260104_0004_merge.py", "20260105_0004_second_claim.py"}
    }


def test_a_slot_the_baseline_already_shared_is_not_reported(monkeypatch):
    """Collisions history already carries stay out of the report, without an allowlist.

    The graph really does contain them. Reporting them would leave the guard permanently
    red -- and a permanently red guard is one people learn to ignore.
    """
    shipped = dict(SHIPPED_GRAPH)
    shipped["20260105_0004_second_claim.py"] = _revision_file("20260105_0004", '"20260104_0004"')
    _graphs(monkeypatch, shipped, dict(shipped))

    assert guard.new_slot_collisions("v0.0.0") == {}


def test_a_further_claimant_to_an_already_shared_slot_is_reported(monkeypatch):
    """What history excuses is the filenames it shipped, not the slot number forever.

    Excusing the number would make an already-duplicated slot a permanent blind spot --
    the one place a third branch could fork the graph without the guard saying anything.
    """
    shipped = dict(SHIPPED_GRAPH)
    shipped["20260105_0004_second_claim.py"] = _revision_file("20260105_0004", '"20260104_0004"')
    current = dict(shipped)
    current["20260106_0004_third_claim.py"] = _revision_file("20260106_0004", '"20260105_0004"')
    _graphs(monkeypatch, shipped, current)

    assert guard.new_slot_collisions("v0.0.0") == {
        "0004": {
            "20260104_0004_merge.py",
            "20260105_0004_second_claim.py",
            "20260106_0004_third_claim.py",
        }
    }


@pytest.mark.parametrize(
    "shipped_parent",
    ['"20260101_0001"', "ROOT"],
    ids=["shipped-a-literal", "shipped-a-computed-expression"],
)
def test_computed_revision_metadata_is_reported_rather_than_compared(monkeypatch, shipped_parent):
    """Metadata the guard cannot read is the absence of evidence, never evidence of equality.

    The second case is the one a normalized ``"<computed>"`` string got wrong: two
    different computed expressions rendered identically and so compared equal, which read
    as an unchanged graph precisely where nothing could be verified at all.
    """
    shipped = dict(SHIPPED_GRAPH)
    shipped["20260102_0002_linear.py"] = _revision_file("20260102_0002", shipped_parent)
    current = dict(shipped)
    current["20260102_0002_linear.py"] = _revision_file("20260102_0002", "SOME_OTHER_CONSTANT")
    _graphs(monkeypatch, shipped, current)

    problems = guard.rechained_revisions("v0.0.0")

    assert len(problems) == 1
    assert "20260102_0002_linear.py" in problems[0]
    assert "computes its migration metadata" in problems[0]


def test_two_files_claiming_one_revision_are_reported_rather_than_compared(monkeypatch):
    """Alembic identifies a migration by its revision string, and so must the guard.

    Two files declaring one identifier are indistinguishable to both: a database stamped
    with it has applied whichever one ran, and Alembic will never run the other's body.
    The dangerous outcome is not the collision but the silent survivor -- one claimant
    answering the comparison for a migration whose tables no database has.
    """
    current = dict(SHIPPED_GRAPH)
    current["20260105_0005_impostor.py"] = _revision_file("20260102_0002", '"20260101_0001"')
    _graphs(monkeypatch, SHIPPED_GRAPH, current)

    problems = guard.rechained_revisions("v0.0.0")

    assert len(problems) == 2
    assert {"20260102_0002_linear.py", "20260105_0005_impostor.py"} == {problem.split()[0] for problem in problems}
    assert all("also declares" in problem for problem in problems)


# Every way a migration file's declared metadata can be malformed, alongside the well-formed
# shapes. Seeding the malformed ones rather than listing which failures must be caught is
# what makes the partition below complete: a new way to be unreadable joins this table and
# is covered without editing an assertion.
UNREADABLE_GRAPH = dict(SHIPPED_GRAPH) | {
    "20260105_0005_computed_revision.py": _revision_file("X", "None").replace('"X"', "SOME_CONSTANT"),
    "20260106_0006_computed_parent.py": _revision_file("20260106_0006", "SOME_CONSTANT"),
    "20260107_0007_computed_dependency.py": _revision_file(
        "20260107_0007", '"20260101_0001"', depends_on="SOME_CONSTANT"
    ),
    "20260108_0008_duplicate.py": _revision_file("20260102_0002", '"20260101_0001"'),
    "20260109_0009_no_metadata.py": '"""not a migration at all"""\n',
    "__init__.py": "",
}


@pytest.mark.parametrize("sources", [SHIPPED_GRAPH, UNREADABLE_GRAPH], ids=["well-formed", "malformed"])
def test_every_migration_is_compared_or_reported(sources):
    """The invariant behind every key this guard invents, stated once.

    A key names exactly one migration or it names none. Whatever a file declares, it is
    either a node the comparison reaches or a reason the comparison refuses to run --
    never neither, because a file that is neither has been dropped silently and the
    comparison then passes over a graph missing it.

    Coverage is the property; disjointness is not. Demanding the two halves never overlap
    is what made ``revision_graph`` drop what it could not read, which is right for the
    working tree -- the file is reported instead -- and silently wrong for a baseline,
    where dropping a node discards the only surviving record of what that release
    declared. An unreadable node stays in the graph carrying values that compare unequal
    to everything, so it is reached *and* reported.

    The denominator is the point. Every earlier version of this assertion counted the
    files the guard's own parser had managed to read, which cannot fail: a file it does
    not see is missing from both the numerator and the denominator at once. Counting the
    files Alembic will load is a measurement the parser cannot influence, so a migration
    that becomes invisible to it now fails here instead of passing quietly.
    """
    compared = {name for name, _ in guard.revision_graph(sources).values()}
    reported = set(guard.ungraphable_sources(sources))

    assert compared | reported == {name for name in sources if guard.is_migration_source(name)}


# Every shape a *released* migration's metadata can take: the readable ones, plus an edge
# no reader can resolve. A released revision the guard stops reading is not one it may
# quietly skip -- it is one whose declared parent nothing records any more, which is
# strictly worse than a parent that merely changed.
RELEASED_SHAPES = SHIPPED_REVISIONS + (("20260105_0005", "computed", "SOME_CONSTANT", {}),)

RELEASED_GRAPH = {
    f"{revision}_{slug}.py": _revision_file(revision, down_revision, **edges)
    for revision, slug, down_revision, edges in RELEASED_SHAPES
}


@pytest.mark.parametrize(("revision", "slug"), [(revision, slug) for revision, slug, _, _ in RELEASED_SHAPES])
def test_no_released_revision_can_be_rewritten_without_a_report(monkeypatch, revision, slug):
    """Whatever a release shipped, rewriting it in the working tree has to be visible.

    Stated per released shape rather than per known bug: the hole this closes was a
    released node with a computed edge, which the baseline graph dropped while the now
    readable working-tree node produced no reason of its own, so the rewrite was compared
    against nothing and reported by nobody. A shape whose baseline handling regresses
    fails here whatever the mechanism, and a shape added to the table is covered without
    editing an assertion.
    """
    name = f"{revision}_{slug}.py"
    current = dict(RELEASED_GRAPH)
    current[name] = _revision_file(revision, '"20269999_9999"')
    _graphs(monkeypatch, RELEASED_GRAPH, current)

    problems = guard.rechained_revisions("v0.0.0")

    assert [problem for problem in problems if revision in problem or name in problem]


@pytest.mark.parametrize("renamed", [False, True], ids=["in-place", "renamed"])
@pytest.mark.parametrize(("revision", "slug"), [(revision, slug) for revision, slug, _, _ in SHIPPED_REVISIONS])
def test_no_released_migration_body_can_change_without_a_report(monkeypatch, revision, slug, renamed):
    """What a released migration *does* is as fixed as what it declares.

    A database stamped at the revision never reruns the edited body and a fresh install
    runs only the new one, so the two diverge permanently with nothing raised at either
    moment. The edit here is a comment, which is the weakest case on purpose: an
    exemption for edits that look harmless would put a human judgement back on the path
    this guard exists to take it off.

    Renaming is the same edit wearing a filename, and both axes are stated together
    because they are one defect rather than a case and its afterthought. Alembic keys a
    migration by ``revision`` and scans the directory to find it, so the renamed file runs
    on every fresh install exactly as the original did -- while a check keyed by filename
    sees the old name absent and compares nothing.
    """
    name = f"{revision}_{slug}.py"
    current = dict(SHIPPED_GRAPH)
    edited = current.pop(name) + "\n# a later edit\n"
    current[f"{revision}_renamed.py" if renamed else name] = edited
    _graphs(monkeypatch, SHIPPED_GRAPH, current)

    problems = guard.edited_released_bodies("v0.0.0")

    assert len(problems) == 1
    assert revision in problems[0]


def test_renaming_a_released_migration_without_editing_it_is_not_a_change(monkeypatch):
    """The boundary the property above draws, stated from the side it must not cross.

    A database records the revision it reached and nothing else, and Alembic finds that
    revision by scanning ``version_locations`` rather than by name. A rename leaving the
    body alone is therefore invisible to every database in the field, and reporting it
    would be the guard enforcing a filename convention of its own -- which is the slot
    property's subject, not this one's.
    """
    revision, slug = SHIPPED_REVISIONS[0][0], SHIPPED_REVISIONS[0][1]
    current = dict(SHIPPED_GRAPH)
    current[f"{revision}_moved.py"] = current.pop(f"{revision}_{slug}.py")
    _graphs(monkeypatch, SHIPPED_GRAPH, current)

    assert guard.edited_released_bodies("v0.0.0") == []
    assert guard.rechained_revisions("v0.0.0") == []


# Every way a released revision can stop running what the release ran, keyed by the shape
# of the change rather than by which half of the pair happens to catch it.
RELEASED_REVISION_MUTATIONS = {
    "edited": lambda sources, name: dict(sources) | {name: sources[name] + "\n# a later edit\n"},
    "renamed-and-edited": lambda sources, name: {key: value for key, value in sources.items() if key != name}
    | {"20269999_9999_moved.py": sources[name] + "\n# a later edit\n"},
    "deleted": lambda sources, name: {key: value for key, value in sources.items() if key != name},
    "rechained": lambda sources, name: dict(sources) | {name: _revision_file("20260102_0002", '"20269999_9999"')},
    "made-unreadable": lambda sources, name: dict(sources)
    | {name: sources[name].replace('"20260102_0002"', "SOME_CONSTANT")},
    "duplicated": lambda sources, name: dict(sources) | {"20260102_0002_copy.py": sources[name]},
}


@pytest.mark.parametrize(
    "mutate", list(RELEASED_REVISION_MUTATIONS.values()), ids=list(RELEASED_REVISION_MUTATIONS)
)
def test_a_released_revision_is_always_accounted_for(monkeypatch, mutate):
    """The pair is exhaustive even where neither half is, and that is the claim on record.

    ``rechained_revisions`` watches what a revision declares and ``edited_released_bodies``
    watches what it does, so each passes over what the other owns -- a revision that is
    gone, contested, or unreadable has no body to compare, and a body edit under an
    unchanged declaration produces no drift. Asserting on their union is what makes those
    hand-offs safe: a case falling out of one half without landing in the other fails here
    rather than becoming a silently unguarded shape.
    """
    _graphs(monkeypatch, SHIPPED_GRAPH, mutate(SHIPPED_GRAPH, "20260102_0002_linear.py"))

    assert guard.rechained_revisions("v0.0.0") + guard.edited_released_bodies("v0.0.0")


def test_support_files_are_not_held_to_the_release(monkeypatch):
    """Alembic does not load ``__init__.py`` as a migration, so neither does the guard."""
    shipped = dict(SHIPPED_GRAPH) | {"__init__.py": ""}
    current = dict(shipped) | {"__init__.py": "# touched\n"}
    _graphs(monkeypatch, shipped, current)

    assert guard.edited_released_bodies("v0.0.0") == []
    assert guard.rechained_revisions("v0.0.0") == []


def _declare(monkeypatch, *entries: guard.DeclaredBodyEdit) -> None:
    monkeypatch.setattr(guard, "DECLARED_BODY_EDITS", entries)


DECLARED_EDIT = SHIPPED_GRAPH["20260102_0002_linear.py"] + "\n# a declared edit\n"


@pytest.mark.parametrize(
    ("pinned", "reported"),
    [
        (guard.body_fingerprint(DECLARED_EDIT), False),
        (guard.body_fingerprint(DECLARED_EDIT + "# and one more\n"), True),
    ],
    ids=["pins-the-body-present", "pins-a-different-body"],
)
def test_a_declaration_accepts_exactly_the_body_it_pins(monkeypatch, pinned, reported):
    """What separates a declaration from an exemption, stated from both sides.

    An entry naming only the revision would hand that file a standing permission: the
    edit it was written for and every later one look alike to a check that stops at the
    name. Pinning the replacement means the second edit arrives as an undeclared edit
    again, which is the whole difference between recording a decision and suspending the
    property.
    """
    current = dict(SHIPPED_GRAPH) | {"20260102_0002_linear.py": DECLARED_EDIT}
    _graphs(monkeypatch, SHIPPED_GRAPH, current)
    _declare(monkeypatch, guard.DeclaredBodyEdit(revision="20260102_0002", body=pinned, reason="recorded"))

    assert bool(guard.edited_released_bodies("v0.0.0")) is reported


def test_scoped_pin_cannot_be_reused_against_another_release(monkeypatch):
    edited = dict(SHIPPED_GRAPH) | {"20260102_0002_linear.py": DECLARED_EDIT}
    _declare(monkeypatch, guard.DeclaredBodyEdit(
        revision="20260102_0002", body=guard.body_fingerprint(DECLARED_EDIT), reason="bounded", baseline="v0.0.0",
    ))
    _graphs(monkeypatch, SHIPPED_GRAPH, edited)
    assert not guard.edited_released_bodies("v0.0.0")
    assert guard.edited_released_bodies("v0.0.1")
    _graphs(monkeypatch, SHIPPED_GRAPH, SHIPPED_GRAPH)
    assert guard.spent_body_edit_declarations("v0.0.0")
    _graphs(monkeypatch, edited, edited)
    assert not guard.spent_body_edit_declarations("v0.0.1")


def test_a_declaration_that_describes_no_edit_is_reported_as_spent(monkeypatch):
    """The property that keeps the list from becoming the allowlist this module refuses.

    A declaration is spent the moment a release ships the body it pinned, and a spent one
    is indistinguishable from a live one by inspection. Failing on it is what bounds the
    list to edits made since the last release, and it also catches the entry written for
    an edit that was reverted before shipping -- which would otherwise sit ready to
    excuse an edit nobody reviewed.
    """
    _graphs(monkeypatch, SHIPPED_GRAPH, dict(SHIPPED_GRAPH))
    _declare(monkeypatch, guard.DeclaredBodyEdit(revision="20260102_0002", body="0" * 64, reason="recorded"))

    assert len(guard.spent_body_edit_declarations("v0.0.0")) == 1
    assert guard.edited_released_bodies("v0.0.0") == []


def test_every_declaration_pins_a_fingerprint_and_records_a_reason():
    """A mistyped fingerprint would otherwise surface as an unexplained mismatch."""
    for declared in guard.DECLARED_BODY_EDITS:
        assert declared.revision.strip()
        assert declared.reason.strip()
        assert len(declared.body) == 64 and set(declared.body) <= set("0123456789abcdef")


@requires_release_history
def test_the_real_graph_has_no_undeclared_edit_and_no_spent_declaration():
    """The pair measured against the graph that actually ships, not a synthetic one.

    Both halves, because they fail in opposite directions: an undeclared edit is a
    divergence nobody wrote down, and a spent declaration is a written permission that
    outlived the edit it was written for.
    """
    if guard._git('rev-parse', '--is-shallow-repository').strip() == 'true':
        pytest.skip('pinned tags in a shallow checkout cannot establish the published baseline; '
                    'the required full-history migration-release-guard lane checks both assertions')
    assert guard.edited_released_bodies() == []
    assert guard.spent_body_edit_declarations() == []


def test_an_unreadable_graph_has_its_head_refused_rather_than_guessed():
    """A head is one answer, and a partial graph corrupts it silently rather than loudly.

    Dropping an unreadable node also drops the parent edge pointing past it, so its
    ancestor is left looking like a head. The upgrade property asserts a released database
    ends at a head, so an upgrade that stopped early at that ancestor would satisfy the
    very assertion the property exists to make.
    """
    with pytest.raises(guard.MigrationGuardError):
        guard.shipped_head_revisions(UNREADABLE_GRAPH)

    assert guard.shipped_head_revisions(SHIPPED_GRAPH) == {"20260104_0004"}


@requires_release_history
def test_the_real_graph_is_wholly_comparable():
    """The partition above, run against the graph that actually ships.

    Holding only a synthetic tree to it would leave the possibility that every real
    migration sits in the reported half, where nothing is ever compared.
    """
    assert guard.ungraphable_sources(guard.working_tree_sources()) == {}


@pytest.mark.parametrize(("problems", "expected_exit"), [([], 0), (["a released revision was rechained"], 1)])
def test_the_command_line_exit_code_follows_the_verdict(monkeypatch, capsys, problems, expected_exit):
    """The CLI is how a developer runs this outside CI, so its wiring is part of the guard."""
    monkeypatch.setattr(guard, "collect_problems", lambda baseline, **kwargs: ("v9.9.9", problems, {}))

    assert guard.main([]) == expected_exit
    for problem in problems:
        assert problem in capsys.readouterr().err


def test_the_command_line_refuses_rather_than_passing_without_history(monkeypatch, capsys):
    def unreachable(*args, **kwargs):
        raise guard.MigrationGuardError("no release tag carries the migrations directory")

    monkeypatch.setattr(guard, "collect_problems", unreachable)

    assert guard.main([]) == 2
    assert "could not run" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('MIGRATION_SAFETY = "copy"\n', "copy"),
        ('MIGRATION_SAFETY: str = "additive"\n', "additive"),
        ('MIGRATION_SAFETY = ("copy",)\n', guard.COMPUTED),
        ('MIGRATION_SAFETY = ["copy"]\n', guard.COMPUTED),
        ('MIGRATION_SAFETY = make_safety()\n', guard.COMPUTED),
        ('MIGRATION_SAFETY = "copy"\nMIGRATION_SAFETY = "backfill"\n', guard.COMPUTED),
        ('if enabled:\n    MIGRATION_SAFETY = "copy"\n', None),
        ("", None),
    ],
    ids=["string", "annotated-string", "tuple", "list", "computed", "duplicate", "nested", "absent"],
)
def test_migration_safety_declaration_is_one_top_level_literal(source, expected):
    """The declaration reader never executes migration code or evaluates SQL."""
    actual = guard.declared_migration_safety(source)
    if expected is guard.COMPUTED:
        assert actual is guard.COMPUTED
    else:
        assert actual == expected


@pytest.mark.parametrize("kind", sorted(guard.MIGRATION_SAFETY_KINDS))
def test_each_safety_kind_is_an_accepted_attestation(kind):
    assert guard._migration_safety_declaration_error("r", kind) is None


@pytest.mark.parametrize(
    ("declaration", "expected_fragment"),
    [
        (None, "no MIGRATION_SAFETY"),
        (guard.COMPUTED, "computed or malformed"),
        ("future", "unsupported kind"),
        ("copy", None),
    ],
    ids=["missing", "computed", "unsupported", "accepted"],
)
def test_safety_attestation_shape_fails_closed(declaration, expected_fragment):
    error = guard._migration_safety_declaration_error("r", declaration)
    if expected_fragment is None:
        assert error is None
    else:
        assert expected_fragment in error


def test_attestation_is_metadata_only_and_does_not_execute_alembic(monkeypatch):
    """The graph supplies every subject without a second migration executor."""
    revision = "20260105_0005"
    shipped = dict(SHIPPED_GRAPH)
    current = dict(shipped)
    current[f"{revision}_new.py"] = _revision_file(revision, '"20260104_0004"') + 'MIGRATION_SAFETY = "additive"\n'
    _graphs(monkeypatch, shipped, current)
    monkeypatch.setattr(guard, "latest_released_tag", lambda: "v0.0.0")
    monkeypatch.setattr(guard, "released_graphs", lambda: pytest.fail("attestation must not enumerate upgrade graphs"))
    monkeypatch.setattr(guard.command, "upgrade", lambda *args, **kwargs: pytest.fail("attestation must not execute Alembic"))

    assert guard.migration_safety_problems() == []


def test_attestation_boundary_uses_latest_release_not_comparison_baseline(monkeypatch):
    """An older metadata comparison cannot re-enroll revisions already released later."""
    released_revision = "20260105_0005"
    latest = dict(SHIPPED_GRAPH)
    latest[f"{released_revision}_released.py"] = _revision_file(released_revision, '"20260104_0004"')
    current = dict(latest)
    monkeypatch.setattr(guard, "latest_released_tag", lambda: "v0.0.1")
    monkeypatch.setattr(guard, "released_sources", lambda tag: SHIPPED_GRAPH if tag == "v0.0.0" else latest)
    monkeypatch.setattr(guard, "working_tree_sources", lambda: current)
    monkeypatch.setattr(guard, "releases_with_state_but_no_graph", lambda: [])
    monkeypatch.setattr(guard, "fresh_install_tables", lambda: guard.HEAD_TABLES)
    monkeypatch.setattr(guard, "new_slot_collisions", lambda baseline: {})
    monkeypatch.setattr(guard, "rechained_revisions", lambda baseline: [])
    monkeypatch.setattr(guard, "edited_released_bodies", lambda baseline: [])
    monkeypatch.setattr(guard, "spent_body_edit_declarations", lambda baseline: [])
    monkeypatch.setattr(guard, "unrepairable_releases", lambda: pytest.fail("--skip-upgrade must skip runtime upgrades"))

    _, problems, refused = guard.collect_problems("v0.0.0", include_upgrade=False)

    assert problems == []
    assert refused == {}


def test_only_revisions_after_latest_release_require_attestation(monkeypatch):
    """A missing declaration is reported for a new revision, never for grandfathered history."""
    released_revision = "20260105_0005"
    new_revision = "20260106_0006"
    latest = dict(SHIPPED_GRAPH)
    latest[f"{released_revision}_released.py"] = _revision_file(released_revision, '"20260104_0004"')
    current = dict(latest)
    current[f"{new_revision}_new.py"] = _revision_file(new_revision, f'"{released_revision}"')
    monkeypatch.setattr(guard, "latest_released_tag", lambda: "v0.0.1")
    monkeypatch.setattr(guard, "released_sources", lambda tag: latest)
    monkeypatch.setattr(guard, "working_tree_sources", lambda: current)

    problems = guard.migration_safety_problems()

    assert problems == [f"{new_revision} has no MIGRATION_SAFETY declaration"]


@pytest.mark.parametrize(
    ("declaration", "expected_fragment"),
    [
        ("", "no MIGRATION_SAFETY"),
        ('MIGRATION_SAFETY = "additive"\n', None),
        ('MIGRATION_SAFETY = "future"\n', "unsupported kind"),
        ('MIGRATION_SAFETY = ("copy",)\n', "computed or malformed"),
    ],
    ids=["missing", "accepted", "unknown", "non-string"],
)
def test_new_revision_requires_exact_attestation(monkeypatch, declaration, expected_fragment):
    revision = "20260105_0005"
    shipped = dict(SHIPPED_GRAPH)
    current = dict(shipped)
    current[f"{revision}_new.py"] = _revision_file(revision, '"20260104_0004"') + declaration
    _graphs(monkeypatch, shipped, current)
    monkeypatch.setattr(guard, "latest_released_tag", lambda: "v0.0.0")

    problems = guard.migration_safety_problems()
    if expected_fragment is None:
        assert problems == []
    else:
        assert any(expected_fragment in problem and revision in problem for problem in problems)


def _compatibility_graph(monkeypatch, source: str, *, released: bool = False):
    bridge = (
        _revision_file(guard.BRIDGE_REVISION, '"20260104_0004"')
        + 'MIGRATION_COMPATIBILITY = "breaking"\nCOMPATIBILITY_EPOCH = 1\n'
    )
    shipped = {**SHIPPED_GRAPH, "bridge.py": bridge}
    current = {**shipped, "addition.py": source}
    _graphs(monkeypatch, current if released else shipped, current)
    monkeypatch.setattr(guard, "latest_released_tag", lambda: "v0.0.0")


def _new_compatibility_revision(label: str = "additive", body: str = 'op.create_index("ix", "items", ["value"])', epoch: str = "") -> str:
    return (
        'from alembic import op\n'
        + _revision_file("20990101_9999", repr(guard.BRIDGE_REVISION)).split("def upgrade")[0]
        + f'MIGRATION_COMPATIBILITY = {label!r}\n{epoch}\ndef upgrade():\n    {body}\n'
    )


@pytest.mark.parametrize(("source", "fragment"), [
    (_new_compatibility_revision(), None),
    (_new_compatibility_revision("breaking", 'op.execute("UPDATE items SET value = 1")', "COMPATIBILITY_EPOCH = 2"), None),
    (_new_compatibility_revision("additive", 'op.create_index("uq", "items", ["value"], unique=True)'), "unproven"),
    (_new_compatibility_revision("additive", 'helper()'), "unproven"),
    (_new_compatibility_revision("unknown"), "literal MIGRATION_COMPATIBILITY"),
    (_new_compatibility_revision().replace('MIGRATION_COMPATIBILITY = \'additive\'', ''), "literal MIGRATION_COMPATIBILITY"),
    (_new_compatibility_revision("breaking"), "greater than 1"),
    (_new_compatibility_revision("breaking", epoch="COMPATIBILITY_EPOCH = 1"), "greater than 1"),
    (_new_compatibility_revision("breaking", epoch="COMPATIBILITY_EPOCH = True"), "greater than 1"),
    (_new_compatibility_revision("breaking", epoch="COMPATIBILITY_EPOCH = next_epoch()"), "greater than 1"),
    (_new_compatibility_revision("breaking", epoch="COMPATIBILITY_EPOCH = 2\nCOMPATIBILITY_EPOCH = 3"), "greater than 1"),
    (_new_compatibility_revision(epoch="COMPATIBILITY_EPOCH = 2"), "unproven"),
])
def test_new_compatibility_class_is_mechanical_and_breaking_advances_epoch(monkeypatch, source, fragment):
    _compatibility_graph(monkeypatch, source)
    problems = guard.migration_compatibility_problems()
    if fragment is None:
        assert problems == []
    else:
        assert any(fragment in problem for problem in problems), problems


@pytest.mark.parametrize("rebinding", [
    "COMPATIBILITY_EPOCH -= 1", "if True:\n    COMPATIBILITY_EPOCH = 1",
    "del COMPATIBILITY_EPOCH", "def COMPATIBILITY_EPOCH():\n    return 1",
    "from elsewhere import COMPATIBILITY_EPOCH",
    "try:\n    raise ValueError()\nexcept ValueError as COMPATIBILITY_EPOCH:\n    pass",
    "match 1:\n    case COMPATIBILITY_EPOCH:\n        pass",
    "match {}:\n    case {**COMPATIBILITY_EPOCH}:\n        pass",
])
def test_breaking_epoch_must_be_one_unmodified_literal_binding(monkeypatch, rebinding):
    source = _new_compatibility_revision("breaking", epoch="COMPATIBILITY_EPOCH = 2\n" + rebinding)
    _compatibility_graph(monkeypatch, source)
    assert any("greater than 1" in problem for problem in guard.migration_compatibility_problems())


@pytest.mark.parametrize("dependency", ["epoch_side", "20990101_9998"])
def test_epoch_floor_resolves_real_alembic_dependency_labels(monkeypatch, dependency):
    source = _new_compatibility_revision("breaking", epoch="COMPATIBILITY_EPOCH = 2")
    _compatibility_graph(monkeypatch, source)
    current = dict(guard.working_tree_sources())
    current["dependency.py"] = source.replace("20990101_9999", "20990101_9998") + '\nbranch_labels = ("epoch_side",)\n'
    current["addition.py"] += f'\ndepends_on = {dependency!r}\n'
    monkeypatch.setattr(guard, "working_tree_sources", lambda: current)
    assert any("20990101_9999" in problem and "greater than 2" in problem for problem in guard.migration_compatibility_problems())


@pytest.mark.parametrize(("epoch", "passes"), [(2, False), (3, True)])
def test_new_breaking_sibling_cannot_reuse_a_published_epoch(monkeypatch, epoch, passes):
    source = _new_compatibility_revision("breaking", epoch=f"COMPATIBILITY_EPOCH = {epoch}")
    _compatibility_graph(monkeypatch, source)
    shipped = dict(guard.released_sources("v0.0.0"))
    shipped["released-sibling.py"] = _new_compatibility_revision("breaking", epoch="COMPATIBILITY_EPOCH = 2").replace("20990101_9999", "20990101_9998")
    current = {**shipped, "addition.py": source}
    current["merge.py"] = _new_compatibility_revision().replace("20990101_9999", "20990101_9997").replace(repr(guard.BRIDGE_REVISION), repr(("20990101_9998", "20990101_9999")))
    _graphs(monkeypatch, shipped, current)
    problems = guard.migration_compatibility_problems()
    if passes:
        assert problems == []
    else:
        assert any("20990101_9999" in problem and "greater than 2" in problem for problem in problems)


def test_compatibility_guard_never_relabels_released_migrations(monkeypatch):
    _compatibility_graph(monkeypatch, _new_compatibility_revision("old-unclassified"), released=True)
    assert guard.migration_compatibility_problems() == []


def test_new_branches_cannot_avoid_the_bridge(monkeypatch):
    _compatibility_graph(monkeypatch, _new_compatibility_revision().replace(repr(guard.BRIDGE_REVISION), repr("20260104_0004")))
    assert any("does not descend" in item for item in guard.migration_compatibility_problems())


@pytest.mark.parametrize("body", [
    'op.create_index("ix", "message_search_documents", ["id"])',
    'op.create_index("ix", "payload_blobs", ["sha256"])',
    'op.create_index("ix", "message_search_fts", ["content_text"])',
    'op.create_index("ix", "message_search_fts_data", ["id"])',
    'op.create_index("ix", "messages_fts_idx", ["segid"])',
    'op.create_index("ix", "messages", ["id"])',
    'op.create_index(index_name="ix", table_name="AGENT_EVENTS", columns=["id"])',
    'op.add_column("agent_runs", sa.Column("v", sa.Text(), index=True))',
    'op.add_column("messages", sa.Column("v", sa.Text(), sa.CheckConstraint("v IS NULL")))',
    'op.batch_alter_table("message_deliveries", recreate="always")',
    'op.drop_table("messages_fts_data")',
    'op.rename_table("messages", "old_messages")',
    'sa.Index("ix", sa.table("messages", sa.column("id")).c.id).create(op.get_bind())',
    'op.execute(\'CREATE UNIQUE INDEX IF NOT EXISTS ix ON "Messages"(id)\')',
    'op.execute(sa.text("CREATE /* comment */ INDEX ix ON [agent_runs](id)"))',
    'op.get_bind().exec_driver_sql("REINDEX")',
    'connection.execute("UPDATE agent_events SET v = 1")',
    'op.execute("DELETE FROM main.messages_fts_content")',
    'op.execute("INSERT INTO message_deliveries SELECT * FROM old")',
    'op.execute("VACUUM main")',
    'op.execute("ALTER TABLE [messages] RENAME TO old")',
    'op.execute("DROP TABLE IF EXISTS `AGENT_EVENTS`")',
    'op.execute(f"UPDATE {target} SET id=1")',
    'op.create_index("ix", computed_name(), ["id"])',
    'helper()',
])
def test_collect_rejects_unbounded_startup_even_with_breaking_epoch(monkeypatch, body):
    source = 'import sqlalchemy as sa\nMIGRATION_SAFETY = "copy"\n' + _new_compatibility_revision(
        "breaking", body, "COMPATIBILITY_EPOCH = 2",
    )
    _compatibility_graph(monkeypatch, source)
    monkeypatch.setattr(guard, "fresh_install_tables", lambda: guard.HEAD_TABLES)
    monkeypatch.setattr(guard, "releases_with_state_but_no_graph", lambda: [])
    _, problems, _ = guard.collect_problems(include_upgrade=False)
    assert len(problems) == 1 and "20990101_9999 fails heavy-table startup" in problems[0], problems
    _compatibility_graph(monkeypatch, source, released=True)
    assert guard.startup_migration_problems() == []


@pytest.mark.parametrize("last_known", [guard.BRIDGE_REVISION, "20261125_0100", "20261201_0107"])
def test_shallow_history_only_grandfathers_exact_shipped_bodies(monkeypatch, last_known):
    # Unit shards fetch only selected old tags, unlike the full-history gate.
    current = guard.working_tree_sources()
    graph = guard.revision_graph(current)
    shipped = {name: current[name] for rev, (name, _) in graph.items() if rev <= last_known}
    _graphs(monkeypatch, shipped, current)
    monkeypatch.setattr(guard, "latest_released_tag", lambda: "shallow")
    assert guard.startup_migration_problems() == []

    name, _ = graph["20261209_0108"]
    current["new.py"] = current[name].replace("20261209_0108", "20990101_9999")
    current[name] += "\n# edited after release\n"
    problems = guard.startup_migration_problems()
    assert [problem.split()[0] for problem in problems] == ["20261209_0108", "20990101_9999"]


def test_startup_guard_permits_envelope_and_turn_successors(monkeypatch):
    sources = guard.working_tree_sources()
    shipped = {name: body for name, body in sources.items() if not name.startswith(("20261220_0130_", "20261221_0131_"))}
    assert len(shipped) == len(sources) - 2
    _graphs(monkeypatch, shipped, sources)
    monkeypatch.setattr(guard, "latest_released_tag", lambda: "gh-v3.2.15rc7")
    assert guard.startup_migration_problems() == []
    assert guard.migration_compatibility_problems() == []


@requires_release_history
def test_real_graph_has_only_proven_compatibility_declarations():
    assert guard.startup_migration_problems() == []
    assert guard.migration_compatibility_problems() == []


@requires_release_history
def test_real_release_baseline_has_no_new_migration_safety_obligations():
    """A current graph with no post-release revisions needs no new attestation run."""
    assert guard.migration_safety_problems() == []


def test_head_tables_is_what_a_fresh_install_has():
    """The derivation source for the upgrade property must itself be measured, not maintained.

    Every other check compares against ``HEAD_TABLES``. If a migration adds a table and
    nobody adds it here, the upgrade property stops asking about it and goes on passing.
    """
    assert guard.fresh_install_tables() == guard.HEAD_TABLES


@pytest.mark.no_sqlite_template
def test_unusable_0107_without_schedule_tables_upgrades_to_current_head(tmp_path, monkeypatch):
    """Every successor must migrate ordinary data even if the cut could not seal schedules."""
    from contextlib import closing
    from config import paths
    from vibe import runtime

    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    db = paths.get_sqlite_state_path()
    assert db.resolve() == (home / 'state/vibe.sqlite').resolve()
    db.parent.mkdir(parents=True, exist_ok=True)
    config = guard._alembic_config(db)
    guard.command.upgrade(config, '20261201_0106')
    # This damage control predates the cut. A later binary cannot attest to
    # ordinary availability at 0106 using tables introduced after 0106.
    from tests.fixtures.registry_positions import parent_writer_context
    with parent_writer_context(monkeypatch, tmp_path):
        assert background_tables_ready(db)
        with closing(sqlite3.connect(db)) as reg, reg:
            reg.execute('DROP TABLE system_schedule_attempts')
            reg.execute('DROP TABLE system_schedule_operations')
        assert not background_tables_ready(db)
    runtime.acquire_service_instance_lock()
    try:
        with runtime.service_database_preparation():
            guard.command.upgrade(config, guard.DEVICE_CUT_REVISION)
    finally:
        runtime.release_service_instance_lock()
    assert guard.stamped_revision(db) == guard.DEVICE_CUT_REVISION
    with closing(sqlite3.connect(db)) as reg:
        assert reg.execute("SELECT value_json FROM state_meta WHERE key='device.storage.unusable.v1'").fetchone() == ('true',)
        assert not reg.execute("SELECT 1 FROM sqlite_schema WHERE name IN "
                               "('device_sealed_system_schedule_operations','device_sealed_system_schedule_attempts')").fetchone()
    guard.prepare_fixture_head(db)
    assert guard.stamped_revision(db) in guard.shipped_head_revisions(guard.working_tree_sources())
    from storage import background

    assert background_tables_ready(db), guard.describe_schema_gap(db)
    monkeypatch.setattr(background, 'initialize_background_tables', lambda path: pytest.fail(f'unexpected initialization: {path}'))
    when = '2026-12-05T09:00:00+00:00'
    with closing(background.SQLiteBackgroundTaskStore(db)) as tasks:
        assert tasks.upsert_scheduled_task_with_queued_run(
            {'id': 'guard-task', 'created_at': when, 'schedule_type': 'once', 'run_at': when, 'message': 'ordinary task'},
            expect=None, run_payload={'id': 'guard-run', 'task_id': 'guard-task', 'source_kind': 'scheduler',
                                      'request_type': 'scheduled', 'created_at': when, 'status': 'queued'},
        )
        assert tasks.get_definition_record('scheduled', 'guard-task')['id'] == 'guard-task'
        claimed = tasks.claim_pending_run('guard-run', started_at=when)
        assert claimed['id'] == 'guard-run' and claimed['status'] == 'running'
    with closing(sqlite3.connect(db)) as reg, reg:
        assert reg.execute("SELECT value_json FROM state_meta WHERE key='device.storage.unusable.v1'").fetchone() == ('true',)
        reg.execute('DROP TABLE run_definitions')
    assert not background_tables_ready(db)  # An ordinary schema defect still fails closed.


@pytest.mark.no_sqlite_template
def test_background_store_constructor_initializes_absent_registry_at_head(tmp_path, monkeypatch):
    from contextlib import closing
    from config import paths
    from storage import background
    from tests.fixtures.registry_positions import installed_head

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'new-instance'))
    db = paths.get_sqlite_state_path()
    assert not db.exists()
    with closing(background.SQLiteBackgroundTaskStore(db)):
        assert guard.stamped_revision(db) == installed_head()
        assert background_tables_ready(db)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('held_parent', [False, True], ids=['released-0025', 'held-0106-refuses-before-preparation'])
def test_service_prepares_missing_ordinary_schema_before_background_store_opens(tmp_path, monkeypatch, successor, held_parent):
    from contextlib import closing
    from config import paths
    from config.v2_config import V2Config
    from core import device_channel_release
    from storage import background, migrations
    from tests.fixtures.post_cut_graph import NEXT
    from tests.fixtures.registry_positions import (
        PARENT, assert_refusal_preserved_database, installed_head, seed_empty_predecessor, sqlite_file_snapshot,
    )
    from tests.test_sqlite_migration_preflight import _snapshot
    from vibe import runtime
    import main

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    db = paths.get_sqlite_state_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    if held_parent:
        successor('table')
        seed_empty_predecessor(db, test_root=tmp_path)
        missing = {'opener_fixture'}
        assert guard.stamped_revision(db) == PARENT and missing.isdisjoint(guard.table_names(db))
        # _snapshot opens SQLite. Take both physical observations outside that reader,
        # so only the refused constructor can create files between them.
        before = _snapshot(db)
        physical = sqlite_file_snapshot(db)
        assert set(physical) == {db.name}  # closed WAL-mode home, initially no sidecars
        assert physical[db.name][18:20] == b'\x02\x02'
        with pytest.raises(migrations.ServiceUpdatePending) as pending:
            background.SQLiteBackgroundTaskStore(db)
        assert_refusal_preserved_database(db, physical)
        assert pending.value.code == 'service_update_pending'
        assert _snapshot(db) == before
        expected = NEXT
    else:
        # Preserve the real released layout and its full missing-table inventory.
        guard.command.upgrade(guard._alembic_config(db), '20260627_0025')
        missing = guard.HEAD_TABLES - guard.table_names(db) - {'device_sealed_system_schedule_operations',
                                                              'device_sealed_system_schedule_attempts'}
        expected = installed_head()
    assert missing and not background_tables_ready(db)
    runtime.acquire_service_instance_lock()
    try:
        main.prepare_sqlite_state(V2Config.default())
    finally:
        runtime.release_service_instance_lock()
    assert guard.stamped_revision(db) == expected
    assert missing <= guard.table_names(db)
    with closing(background.SQLiteBackgroundTaskStore(db)):
        assert background_tables_ready(db)


def test_served_predecessor_defers_cli_upgrade_to_service(tmp_path, monkeypatch):
    """A read command used to build both indexes before opening its read-only connection."""
    import main
    from alembic.operations import Operations
    from config import paths
    from config.v2_config import V2Config
    from storage import migrations
    from vibe import runtime

    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    db = paths.get_sqlite_state_path()
    assert db.resolve() == (home / 'state/vibe.sqlite').resolve()
    migrations.run_migrations(db, revision='20261213_0113')
    observed = []
    create_index = Operations.create_index

    def observe(*args, **kwargs):
        status = json.loads(runtime.render_status(detect_extra_processes=False))
        assert status['state'] == 'starting' and status['code'] == 'database_migrating'
        assert status['elapsed_seconds'] >= 0
        observed.append(status['step'])
        result = create_index(*args, **kwargs)
        if status['step'] == '20261213_0115':
            raise RuntimeError('interrupted index build')
        return result

    runtime.acquire_service_instance_lock()
    try:
        runtime.mark_service_instance_started()
        result = subprocess.run(
            [sys.executable, '-c', 'from vibe._fast_cli import main; main()', 'data', 'query', '--sql', 'select 1'],
            env={k: v for k, v in os.environ.items() if not k.startswith(('VIBE_', 'AVIBE_'))} | {
                'HOME': str(tmp_path), 'AVIBE_HOME': str(home), 'PYTHONPATH': str(Path(__file__).resolve().parents[1]),
            }, capture_output=True, text=True, timeout=30,
        )
        assert guard.stamped_revision(db) == '20261213_0113'
        assert result.returncode == 1 and 'service_update_pending' in result.stdout + result.stderr
        with pytest.raises(migrations.ServiceUpdatePending):
            migrations.run_migrations(db)
    finally:
        runtime.release_service_instance_lock()

    monkeypatch.setattr(Operations, 'create_index', observe)
    runtime.acquire_service_instance_lock()
    try:
        with pytest.raises(RuntimeError, match='interrupted index build'):
            main.prepare_sqlite_state(V2Config.default())
        assert observed == ['20261213_0114', '20261213_0115']
        assert not runtime.service_instance_migrating(os.getpid())
    finally:
        runtime.release_service_instance_lock()
    # DDL and stamp roll back together, not the previous committed revision.
    from contextlib import closing
    with closing(sqlite3.connect(db)) as conn:
        assert guard.stamped_revision(db) == '20261213_0114'
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='ix_messages_unread_scope'").fetchone()
    monkeypatch.setattr(Operations, 'create_index', create_index)
    migrations.run_migrations(db, revision='20261213_0115')  # ordinary offline retry
    assert guard.stamped_revision(db) == '20261213_0115'


def test_a_complete_set_of_tables_is_not_by_itself_a_complete_schema(tmp_path):
    """Readiness has to mean what production means by it, columns included.

    An upgrade that creates every table and omits a column leaves a database that starts
    and then fails on the first query touching it -- indistinguishable from success to
    anything comparing table names alone.
    """
    db_path = tmp_path / "vibe.sqlite"
    connection = sqlite3.connect(db_path)
    try:
        for table in guard.HEAD_TABLES:
            connection.execute(f'create table "{table}" (placeholder integer)')
        connection.commit()
    finally:
        connection.close()

    assert not background_tables_ready(db_path)
    gap = guard.describe_schema_gap(db_path)
    assert "table(s) missing" not in gap
    assert "column(s) missing" in gap


def test_a_prerelease_sorts_between_the_releases_it_falls_between():
    """Installable prereleases are releases here, ordered where they actually shipped.

    ``gh-vX.Y.ZrcN`` builds carry a wheel and an sdist, so a database in the field can
    have been built by one. Sorting them as releases is what makes the newest tag a
    baseline rather than a guess.
    """
    assert (
        guard.version_key("v3.0.8")
        < guard.version_key("gh-v3.0.9rc2")
        < guard.version_key("gh-v3.0.9rc10")
        < guard.version_key("v3.0.9")
    )
    # The publisher writes the same version several ways and builds the same wheel from
    # each, so the guard has to read them as the same release rather than as one release
    # and some strings it does not recognise.
    assert guard.release_version("gh-v3.0.9-rc2") == guard.release_version("gh-v3.0.9rc2")


def _independent_versions_trees(tags: list[str]) -> dict[str, str | None]:
    """Resolve ``{tag}^{}:storage/alembic/versions`` independently via one ``git cat-file --batch-check``."""
    if not tags:
        return {}
    specs = [f"{tag}^{{}}:{guard.VERSIONS_PATH}" for tag in tags]
    out = subprocess.check_output(
        ["git", "cat-file", "--batch-check=%(objectname) %(objecttype)"],
        input="".join(f"{spec}\n" for spec in specs),
        text=True,
        cwd=guard.REPO_ROOT,
    )
    lines = out.splitlines()
    assert len(lines) == len(tags)
    resolved: dict[str, str | None] = {}
    for tag, line in zip(tags, lines):
        if line.endswith((" missing", " ambiguous")):
            resolved[tag] = None
        else:
            oid, kind = line.split(" ", 1)
            assert kind == "tree", (tag, line)
            resolved[tag] = oid
    return resolved


@requires_release_history
def test_no_tag_the_publisher_can_build_falls_outside_the_guard():
    """The release universe is the publish path's, because that is the one that decides.

    A tag the guard does not recognise is absent from every property here, so a migration
    first shipped in it can be rechained or edited afterwards with nothing to compare
    against -- the guard would pass, quietly, over the release it was pointed at.

    The denominator is the repository's own tags run through the publish path's parser,
    not a list of the forms in use today. Every tag shipped so far happens to be plain
    ``vX.Y.Z`` or ``gh-vX.Y.ZrcN``, so a filter narrowed back to those would satisfy any
    test written from today's tags and drop the first release that used another form.
    """
    covered = set(guard.released_tags())
    uncovered: list[str] = []
    for tag in guard._git("tag", "-l", "v*", "-l", "gh-v*").split():
        try:
            package_version_from_release_tag(tag)
        except ValueError:
            continue
        if tag not in covered:
            uncovered.append(tag)
    uncovered_trees = _independent_versions_trees(uncovered)
    assert all(oid is None for oid in uncovered_trees.values()), {
        tag: oid for tag, oid in uncovered_trees.items() if oid is not None
    }


@pytest.mark.parametrize(
    ("gap", "short", "expected"),
    [
        (None, {}, []),
        (None, {"messages": "0 of 2 rows; CHECK constraint failed: ck_messages_type"}, ["could not seed messages"]),
        ("1 table(s) missing: scopes", {}, ["upgrade left the database not ready"]),
    ],
    ids=["reaches-head-over-rows", "a-table-it-could-not-seed", "a-schema-that-came-out-short"],
)
def test_a_release_the_property_could_not_cover_is_reported_as_a_failure(monkeypatch, gap, short, expected):
    """An incomplete populated upgrade for a tag in the support window must fail the guard."""
    monkeypatch.setattr(guard, "upgrade_window", lambda: (["v9.9.9"], []))
    monkeypatch.setattr(guard, "schema_gap_after_upgrade", lambda tag: (gap, short, {}))

    reasons = guard.unrepairable_releases()[0].get("v9.9.9", [])

    assert len(reasons) == len(expected)
    assert all(fragment in reason for reason, fragment in zip(reasons, expected))


@requires_release_history
def test_every_release_that_wrote_a_database_is_in_the_graph_inventory():
    """Inventory is independent of the narrower support window used for populated upgrades.

    ``released_tags`` reads "shipped no versions directory" as "left no migrated database
    in the field". That is true today because state and the graph arrived together --
    everything before ``storage/`` persisted JSON, which is why ``storage/importer.py``
    still carries an importer for it rather than a migration -- but it is an equation, and
    a release breaking it would leave a database no property here builds while every
    property here goes on passing. Falling out of a window is the failure with no symptom.

    The second assertion is what keeps the first from being a tautology: the denominator is
    every tag the publisher can build, which is strictly larger than the tags carrying a
    graph. Read off the graph-carrying set instead, the property could never be violated
    and the test would pass forever.
    """
    universe = guard.release_tag_names()
    graphed = guard.released_tags()

    assert guard.releases_with_state_but_no_graph() == []
    assert set(graphed) < set(universe)


def test_every_table_the_schema_accepts_rows_for_gets_them(tmp_path):
    """An upgrade proved on an empty database is proved against the one case no user is in.

    Empty is where adding a NOT NULL column, tightening a nullable one, and building a
    unique index all succeed unconditionally, so it is the state under which a migration
    that cannot survive real data still passes.

    The claim is a pair, the way the released-revision checks are: a table either carries
    its rows or is named in what the seeder returns, with the schema's own objection.
    Asserting only that some tables were seeded would pass a seeder that gave up on the
    awkward ones quietly, and quietly giving up on the awkward ones is the failure that
    reads most like success.
    """
    db_path = tmp_path / "vibe.sqlite"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("create table plain (id text primary key, name text not null)")
        connection.execute(
            "create table enumerated (id text primary key, state text not null "
            "constraint ck_enumerated_state check (state in ('waiting', 'active')))"
        )
        connection.execute("create table defaulted (id integer primary key, note text default 'n')")
        connection.execute(
            "create table shaped (id text primary key, doc text not null "
            "constraint ck_shaped_doc check (json_valid(doc) = 1 "
            "and json_extract(doc, '$.version') = 1 "
            "and json_type(doc, '$.events') = 'array'))"
        )
        connection.execute("create table constrained (id text primary key, slug text not null)")
        connection.execute("create unique index ux_constrained_slug on constrained (slug)")
        connection.execute(
            "create table paired (platform text not null, native_id text not null, "
            "label text not null, primary key (platform, native_id))"
        )
        connection.execute(
            "create table pinned (id text primary key, kind text not null "
            "constraint ck_pinned_kind check (kind in ('only')), ref text not null)"
        )
        connection.execute("create unique index ux_pinned_kind_ref on pinned (kind, ref)")
        connection.execute(
            "create table overlapping (a text not null, b text not null, c text not null, note text)"
        )
        connection.execute("create unique index ux_overlapping_ab on overlapping (a, b)")
        connection.execute("create unique index ux_overlapping_bc on overlapping (b, c)")
        connection.execute("create table nullable (id text primary key, tag text, note text)")
        connection.execute(
            "create table exclusive (id text primary key, kind text not null, left_ref text, right_ref text, "
            "constraint ck_exclusive_shape check ("
            "(kind = 'left' and left_ref is not null and right_ref is null) or "
            "(kind = 'right' and right_ref is not null and left_ref is null) or "
            "(kind = 'none' and left_ref is null and right_ref is null)))"
        )
        connection.execute(
            "create table impossible (id text primary key, shape text not null "
            "constraint ck_impossible_shape check (shape in ('a', 'b') and shape in ('c', 'd')))"
        )
        # A parent whose key a CHECK holds to one literal, so a child cannot guess the value it
        # ends up with, and two children of it: one whose reference may repeat, and one whose
        # reference is its own primary key and therefore may not.
        connection.execute(
            "create table parented (id text primary key "
            "constraint ck_parented_id check (id in ('kept')), note text)"
        )
        connection.execute(
            "create table sharing (id text primary key, parent_id text not null references parented (id), "
            "note text)"
        )
        connection.execute(
            "create table exclusively_owned (parent_id text primary key references parented (id), "
            "note text)"
        )
        connection.commit()
    finally:
        connection.close()

    short, refused = guard.seed_representative_rows(db_path)

    connection = sqlite3.connect(db_path)
    try:
        counted = {
            str(name): connection.execute(f'select count(*) from "{name}"').fetchone()[0]
            for (name,) in connection.execute("select name from sqlite_master where type = 'table'")
        }
        state = connection.execute("select state from enumerated").fetchone()[0]
        doc = connection.execute("select doc from shaped").fetchone()[0]
        slugs = [row[0] for row in connection.execute("select slug from constrained")]
        names = [row[0] for row in connection.execute("select name from plain")]
        pairs = [tuple(row) for row in connection.execute("select platform, native_id from paired")]
        pins = [tuple(row) for row in connection.execute("select kind, ref from pinned")]
        overlaps = [tuple(row) for row in connection.execute("select a, b, c from overlapping")]
        tags = [row[0] for row in connection.execute("select tag from nullable")]
        kinds = [tuple(row) for row in connection.execute("select kind, left_ref, right_ref from exclusive")]
        shared = [row[0] for row in connection.execute("select parent_id from sharing")]
        owned = [row[0] for row in connection.execute("select parent_id from exclusively_owned")]
        dangling = connection.execute("pragma foreign_key_check").fetchall()
    finally:
        connection.close()

    assert set(short) == {"impossible", "parented", "exclusively_owned"}
    assert "ck_impossible_shape" in short["impossible"]
    assert all(count >= guard.SEED_ROWS for table, count in counted.items() if table not in short)
    # Every repair came from the constraint that rejected the row before it, not from a guess.
    assert state in {"waiting", "active"}
    assert json.loads(doc) == {"version": 1, "events": []}
    # A column repeats unless the schema refuses the row that repeats it, and which of the two
    # it is stays the database's answer rather than this module's model of the schema. `slug`
    # and `plain.id` are refused, so those tables fall back to rows differing everywhere;
    # `plain.name` is free, and a migration adding `unique (name)` meets the duplicate.
    assert len(set(slugs)) == len(slugs) == guard.SEED_ROWS
    assert len(set(names)) == 1
    # A composite group constrains the tuple, so each of its members still repeats -- which
    # takes more rows than the group is wide.
    assert len(set(pairs)) == len(pairs)
    assert len({platform for platform, _ in pairs}) < len(pairs)
    assert len({native_id for _, native_id in pairs}) < len(pairs)
    # Overlapping groups share a member, and the shared one is what a per-group choice gets
    # wrong: varying one member of each group leaves `b` distinct in every row, so a later
    # `unique (b)` migration passes here and fails on a release free to repeat it.
    assert len({(a, b) for a, b, _ in overlaps}) == len(overlaps)
    assert len({(b, c) for _, b, c in overlaps}) == len(overlaps)
    assert all(len({row[member] for row in overlaps}) < len(overlaps) for member in range(3))
    # A CHECK pinning one member of a group to a single literal is the schema declining the
    # other's repeat: every row that holds `ref` still carries `kind = 'only'` and collides.
    assert len(set(pins)) == len(pins)
    assert len({kind for kind, _ in pins}) == 1
    # A nullable column carries both shapes a release holds. Only the non-NULL one is new: a
    # migration tightening the column or reading its value is untested against NULLs alone,
    # and one made non-NULL everywhere is untested against the NULLs it will actually meet.
    assert None in tags
    assert [tag for tag in tags if tag is not None]
    # Some tables have no row with every column non-NULL, and no fixture can be asked for one:
    # `ck_exclusive_shape` keys `left_ref` and `right_ref` off `kind`, so each state requires
    # one of them NULL. The table still gets rows, in whichever state the repair reached, and
    # the columns that leaves NULL are what `refused` exists to say out loud rather than to
    # pass over. Reaching every state instead is constraint solving, which this is not.
    assert "exclusive, every column at once" in refused
    assert "ck_exclusive_shape" in refused["exclusive, every column at once"]
    assert "exclusive" not in short
    assert {(left, right) for _, left, right in kinds} == {(None, None)}
    # Every reference resolves, which is not a nicety: `20260806_0047` rebuilds tables and then
    # runs this same check, aborting the upgrade if anything dangles, so a fabricated reference
    # turns a correct migration red. It cannot be resolved by guessing either -- `ck_parented_id`
    # holds the parent's key to one literal, so only reading back what the parent ended up with
    # gets it right.
    assert dangling == []
    assert set(shared) == {"kept"}
    # Whether the children may share that parent is the database's answer: `sharing` keeps its
    # reference in every row, while `exclusively_owned` has it as a primary key and so is bounded
    # by the one parent row there is. Sharing regardless would collapse it to a single row, and
    # one row is what this whole fixture exists to stop being.
    assert owned == ["kept"]
    assert f"of {guard.SEED_ROWS} rows" in short["exclusively_owned"]
    # And the bound is reported at both ends rather than only where it bites. `parented` may hold
    # one row because its key is held to one literal; `exclusively_owned` may hold one because
    # each of its rows needs a parent of its own. Naming only the child would read as the child's
    # problem, and naming neither is the shortfall-as-a-note this whole split exists to refuse.
    assert f"of {guard.SEED_ROWS} rows" in short["parented"]


def test_a_repeat_the_rows_do_not_carry_is_a_violation_however_it_got_there():
    """The claim is read back out of the rows, never inferred from the code that wrote them.

    ``insert_seed_row``'s repair rewrites values to satisfy whatever constraint a row tripped,
    and it picks the column to rewrite out of that constraint's own text -- so it can pick the
    one column the row existed to hold still. SQLite then accepts a row that proves nothing,
    and an accepted insert looks exactly like a successful one until the column is read back.
    """
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("create table t (a text not null, b text not null)")
        connection.executemany("insert into t (a, b) values (?, ?)", [("x", "x"), ("x-1", "x")])

        assert guard.seeded_rows_prove_repetition(connection, "t", ["b"]) == ""
        assert "a" in guard.seeded_rows_prove_repetition(connection, "t", ["a", "b"])
    finally:
        connection.close()


def test_current_schema_gets_valid_rows_in_every_table(tmp_path):
    """New constrained tables must be seedable even before their first release tag exists."""
    db_path = tmp_path / "state" / "vibe.sqlite"
    guard.prepare_fixture_head(db_path)

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        tables = {
            name
            for (name,) in connection.execute(
                "select name from sqlite_master where type = 'table' and name not like 'sqlite_%'"
            )
            if name != guard.ALEMBIC_BOOKKEEPING_TABLE
        }
        assert tables == guard.HEAD_TABLES
        for table in tables:
            assert connection.execute(f'select count(*) from "{table}"').fetchone()[0] >= guard.SEED_ROWS, table
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]
        assert connection.execute("pragma foreign_key_check").fetchall() == []


@pytest.mark.parametrize("minimum", [0, 4])
@pytest.mark.parametrize("order", list(itertools.permutations(range(4))))
@pytest.mark.parametrize("mixed_case", [False, True])
@pytest.mark.parametrize("source_check", ["a glob 'R-[A-C][0-9]'", "a in ('R-A0')"])
def test_shape_repairs_follow_constraints_not_column_names(tmp_path, minimum, order, mixed_case, source_check):
    db_path = tmp_path / "vibe.sqlite"
    columns = "id integer primary key, a text not null, b text not null, c text not null, d integer not null, e integer not null"
    if mixed_case:
        columns = columns.upper()
    checks = (
        f"constraint ck_a check ({source_check})",
        "constraint ck_b check (length(b) = 12 and b not glob '*[^0-9a-f]*')",
        "constraint ck_c check (length(c) = 9 and substr(c, 1, 4) = a)",
        f"constraint ck_counts check (typeof(d) = 'integer' and d >= 0 "
        f"and typeof(e) = 'integer' and e >= 0 and d + e > {minimum} and (d = 0 or c = ''))",
    )
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"create table shaped ({columns}, {', '.join(checks[index] for index in order)})")

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from shaped").fetchone()[0] >= guard.SEED_ROWS
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]


def test_numeric_candidates_use_the_column_affinity():
    with sqlite3.connect(":memory:") as connection:
        proposals = guard.shape_proposals(connection, "n > '0'", [("n", "INTEGER")], {"n": 0})
        assert ("n", 1) in proposals
        assert ("n", -1) not in proposals


@pytest.mark.parametrize("pattern,width", [("[A-Z]*", 4), ("*[A-Z]", 4), ("[A-Z]*[A-Z]", 4), ("*[A-Z]*", 4), ("[A-Z]???", 4), ("[A-Z][A-Z][A-Z][A-Z]", 4), ("*", 0), ("*", guard.SEED_TEXT_LIMIT)])
@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
@pytest.mark.parametrize("separate", [False, True])
@pytest.mark.parametrize("alphabet", ["A-Z", "0-9A-Z"])
def test_text_shape_composition_preserves_every_requirement(tmp_path, pattern, width, order, separate, alphabet):
    requirements = [f"length(code) = {width}", f"code glob '{pattern}'", f"code not glob '*[^{alphabet}]*'"]
    expressions = [requirements[index] for index in order]
    if not separate:
        expressions = [" and ".join(expressions)]
    checks = ", ".join(f"constraint ck_{index} check ({expression})" for index, expression in enumerate(expressions))
    db_path = tmp_path / "vibe.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"create table shaped (id integer primary key, code text not null, {checks})")

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from shaped").fetchone()[0] >= guard.SEED_ROWS
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]


@pytest.mark.parametrize(
    "columns,clauses",
    [
        (columns, clauses)
        for names in [("low", "high"), ("low", "middle", "high")]
        for columns in itertools.permutations(names)
        for clauses in itertools.permutations(["low > 0", *(f"{right} >= {left}" for left, right in itertools.pairwise(names))])
    ],
)
def test_numeric_repairs_coordinate_columns_without_order_dependence(tmp_path, columns, clauses):
    db_path = tmp_path / "vibe.sqlite"
    with sqlite3.connect(db_path) as connection:
        declared = ", ".join(f'"{name}" integer not null' for name in columns)
        connection.execute(f"create table shaped (id integer primary key, {declared}, constraint ck_counts check ({' and '.join(clauses)}))")

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from shaped").fetchone()[0] >= guard.SEED_ROWS
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]


def test_joint_numeric_evaluation_has_a_finite_budget():
    required = [(f"n{index}", "INTEGER") for index in range(6)]
    values = {name: 0 for name, _ in required}
    expression = " and ".join(f"{name} > 0" for name in values) + " and n5 < 0"
    statements = []
    with sqlite3.connect(":memory:") as connection:
        connection.set_trace_callback(statements.append)
        assert guard.shape_proposals(connection, expression, required, values) == []
    assert len(statements) == guard.SEED_ATTEMPTS


@pytest.mark.parametrize("changed", range(6))
def test_joint_numeric_search_preserves_single_column_repairs(changed):
    required = [(f"n{index}", "INTEGER") for index in range(6)]
    values = {name: 0 for name, _ in required}
    expression = " and ".join(f"{name} >= 0" for name in values) + f" and n{changed} > 0"
    with sqlite3.connect(":memory:") as connection:
        assert guard.shape_proposals(connection, expression, required, values) == [(f"n{changed}", 1)]


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
@pytest.mark.parametrize("separate", [False, True])
@pytest.mark.parametrize("patterns", [("A*", "*Z"), ("[A-C]*", "*[Y-Z]"), ("*A*", "*Z*"), ("\u00e9*", "*]")])
def test_positive_globs_are_composed_in_every_check_order(tmp_path, order, separate, patterns):
    requirements = ["length(code) = 4", *(f"code glob '{pattern}'" for pattern in patterns)]
    expressions = [requirements[index] for index in order]
    if not separate:
        expressions = [" and ".join(expressions)]
    checks = ", ".join(f"constraint ck_{index} check ({expression})" for index, expression in enumerate(expressions))
    db_path = tmp_path / "vibe.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"create table shaped (id integer primary key, code text not null, {checks})")

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from shaped").fetchone()[0] >= guard.SEED_ROWS
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]


@pytest.mark.parametrize("pattern", ["[]]", "[^]]", "[]-]", "[-]", "[[]", "[]a]", "[a-]", "[\u00e9]", "?[]]*"])
def test_glob_classes_follow_sqlite_token_semantics(tmp_path, pattern):
    db_path = tmp_path / "vibe.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"create table shaped (id integer primary key, code text not null, constraint ck_code check (code glob '{pattern}'))")

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from shaped").fetchone()[0] >= guard.SEED_ROWS
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]


def test_glob_intersection_matches_sqlite_over_a_finite_domain():
    alphabet = "ab[]-"
    patterns = ("*", "a*", "*b", "?a", "[ab]", "[]]", "[^]]", "[[]", "[-a]", "a**b", "[a-]", "[", "[]", "[^]")
    with sqlite3.connect(":memory:") as connection:
        connection.execute("create table domain (value text, width integer)")
        connection.executemany("insert into domain values (?, ?)", [
            ("".join(chars), width) for width in range(4) for chars in itertools.product(alphabet, repeat=width)
        ])
        for left, right, width in itertools.product(patterns, patterns, range(4)):
            expected = connection.execute(
                "select value from domain where width = ? and value glob ? and value glob ? limit 1",
                (width, left, right),
            ).fetchone()
            witness = guard.glob_witness(connection, (left, right), width=width, alphabet=alphabet)
            assert (witness is None) == (expected is None), (left, right, width, witness)
            if witness is not None:
                assert len(witness) == width
                assert connection.execute("select ? glob ? and ? glob ?", (witness, left, witness, right)).fetchone()[0]


def test_glob_search_has_explicit_width_pattern_and_state_limits(monkeypatch):
    with sqlite3.connect(":memory:") as connection:
        assert guard.glob_witness(connection, ("*",), width=guard.SEED_TEXT_LIMIT + 1) is None
        assert guard.glob_witness(connection, ("a" * (guard.SEED_TEXT_LIMIT + 1),)) is None
        monkeypatch.setattr(guard, "SEED_GLOB_STATES", 3)
        assert guard.glob_witness(connection, ("????",)) is None


@pytest.mark.parametrize("patterns", [("A*", "B*"), ("[]", "*"), ("[", "*")])
def test_unsatisfiable_glob_intersections_remain_visible_failures(tmp_path, patterns):
    db_path = tmp_path / "vibe.sqlite"
    expression = " and ".join(f"code glob '{pattern}'" for pattern in patterns)
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"create table shaped (code text not null, constraint ck_code check ({expression}))")
    short, _ = guard.seed_representative_rows(db_path)
    assert "ck_code" in short["shaped"]


@pytest.mark.parametrize("count", [5, 6, 16])
@pytest.mark.parametrize("bound", [0, 7, -7])
@pytest.mark.parametrize("reverse", [False, True])
def test_joint_boundary_repairs_are_not_starved_by_cartesian_prefix(tmp_path, count, bound, reverse):
    names = [f"n{index}" for index in range(count)]
    clauses = [f"{name} > {bound}" if bound >= 0 else f"{name} < {bound}" for name in names]
    if reverse:
        names.reverse()
    columns = ", ".join(f"{name} integer not null" for name in names)
    db_path = tmp_path / "vibe.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"create table shaped (id integer primary key, {columns}, constraint ck_counts check ({' and '.join(clauses)}))")

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from shaped").fetchone()[0] >= guard.SEED_ROWS
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]


@pytest.mark.parametrize(
    "column,check,expected",
    [
        ("tag TEXT", "tag is null", None),
        ("tag TEXT DEFAULT 'ready'", "tag = 'ready'", "ready"),
        ("tag TEXT DEFAULT (upper('ready'))", "tag = 'READY'", "READY"),
        ("tag INTEGER DEFAULT 7", "tag = 7", 7),
        ("tag INTEGER DEFAULT NULL", "tag is null", None),
        ("tag INTEGER", "tag = 7", None),
        ("tag TEXT GENERATED ALWAYS AS (case when n > 0 then 'ready' end)", "tag = 'ready'", "ready"),
        ("tag TEXT GENERATED ALWAYS AS (case when n > 0 then 'ready' end)", "\"tag\" = 'ready'", "ready"),
        ("tag INTEGER PRIMARY KEY", "\"tag\" > 0", 1),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_numeric_check_context_includes_omitted_columns(column, check, expected, reverse):
    columns = ["n INTEGER NOT NULL", column]
    if reverse:
        columns.reverse()
    ddl = f"create table shaped ({', '.join(columns)}, constraint ck_n check (n > 0 and {check}))"
    with sqlite3.connect(":memory:") as connection:
        connection.execute(ddl)
        objection, settled = guard.insert_seed_row(connection, "shaped", ddl, [("n", "INTEGER")], {"n": 0})
        assert (objection, settled) == ("", True)
        assert connection.execute("select n, tag from shaped").fetchall() == [(1, expected)]
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]


@pytest.mark.parametrize("reverse", [False, True])
def test_prefix_sources_can_be_derived_from_json_checks(tmp_path, reverse):
    db_path = tmp_path / "vibe.sqlite"
    checks = [
        "constraint ck_source check (json_valid(a) = 1 and json_extract(a, '$.version') = 1)",
        "constraint ck_prefix check (length(b) = 20 and substr(b, 1, 13) = a)",
    ]
    if reverse:
        checks.reverse()
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"create table shaped (id integer primary key, a text not null, b text not null, {', '.join(checks)})")

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from shaped").fetchone()[0] >= guard.SEED_ROWS
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]


@pytest.mark.parametrize(
    "comparison",
    ["> 9223372036854775807", "< -9223372036854775808", "> " + "9" * 5000],
    ids=["above-int64", "below-int64", "arbitrary-precision-literal"],
)
def test_unbindable_numeric_boundaries_are_reported_not_raised(tmp_path, comparison):
    db_path = tmp_path / "vibe.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"create table extreme (id integer primary key, n integer not null, constraint ck_n check (n {comparison}))")

    short, _ = guard.seed_representative_rows(db_path)

    assert "ck_n" in short["extreme"]


@pytest.mark.parametrize("value", [-(2**63), 2**63 - 1])
def test_integer_variations_remain_sqlite_bindable(value):
    with sqlite3.connect(":memory:") as connection:
        variants = [guard.varied(value, step) for step in range(1, guard.SEED_ATTEMPTS + 1)]
        assert len(set(variants)) == len(variants)
        assert value not in variants
        for varied in variants:
            assert connection.execute("select ?", (varied,)).fetchone()[0] == varied


def test_literal_and_json_repairs_use_sqlite_identifier_case_rules(tmp_path):
    db_path = tmp_path / "vibe.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute("""
            create table named (id integer primary key, Kind text not null, Payload text not null,
                constraint ck_kind check (kIND in ('ready')),
                constraint ck_payload check (json_valid(PAYLOAD) = 1 and json_extract(payload, '$.CaseSensitive') = 1))
        """)

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from named where Kind = 'ready' and json_extract(Payload, '$.CaseSensitive') = 1").fetchone()[0] >= guard.SEED_ROWS


def test_identifier_folding_matches_sqlite_without_changing_unicode():
    with sqlite3.connect(":memory:") as connection:
        connection.execute('create table names ("A" text, "\u00c4" text, "\u00e4" text)')
        connection.execute('insert into names values (\'ascii\', \'upper\', \'lower\')')
        assert connection.execute('select a, "\u00c4", "\u00e4" from names').fetchone() == ("ascii", "upper", "lower")
    assert guard.identifier_key("A") == guard.identifier_key("a")
    assert guard.identifier_key("\u00c4") != guard.identifier_key("\u00e4")


@pytest.mark.parametrize("width", [str(guard.SEED_TEXT_LIMIT + 1), "9" * 5000], ids=["width-limit", "huge-width"])
def test_unsupported_shapes_remain_a_visible_seed_failure(tmp_path, width):
    db_path = tmp_path / "vibe.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"""
            create table oversized (id integer primary key, value text not null,
                constraint ck_width check (length(value) = {width}))
        """)

    short, _ = guard.seed_representative_rows(db_path)

    assert "ck_width" in short["oversized"]
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from oversized").fetchone()[0] == 0


def test_bounded_numeric_tokens_ignore_leading_zeroes():
    assert guard.bounded_integer("0" * 5000 + "12", 0, 4096) == 12
    assert guard.bounded_integer("-" + "0" * 5000 + "12", -4096, 0) == -12
    with sqlite3.connect(":memory:") as connection:
        assert guard.shape_proposals(connection, "substr(a, " + "9" * 5000 + ", 1) = b", [("a", "TEXT"), ("b", "TEXT")], {"a": "x", "b": "y"}) == []


@pytest.mark.parametrize("literal", ["9223372036854775808", "0001", "1.0", "-0001.5"])
def test_json_numeric_candidates_are_parsed_by_sqlite_without_integer_binding(tmp_path, literal):
    db_path = tmp_path / "vibe.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute(f"""
            create table shaped (id integer primary key, payload text not null,
                constraint ck_payload check (json_valid(payload) = 1 and json_extract(payload, '$.large') = {literal}
                    and typeof(json_extract(payload, '$.large')) = typeof({literal})))
        """)

    short, _ = guard.seed_representative_rows(db_path)

    assert short == {}
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select count(*) from shaped").fetchone()[0] >= guard.SEED_ROWS
        assert connection.execute("pragma integrity_check").fetchall() == [("ok",)]


@requires_release_history
def test_the_upgrade_property_runs_over_a_database_that_carries_rows(monkeypatch):
    """The seeding is only worth anything if the upgrade under test is the thing it precedes.

    Read just before service preparation, because that is the upgrade whose
    behaviour the property is about; counting afterwards would also accept a seeder that
    ran after it, or one whose rows the upgrade had already removed.
    """
    observed: dict[str, int] = {}
    upgrade = guard.prepare_fixture_head

    def counting(db_path):
        connection = sqlite3.connect(db_path)
        try:
            observed.update(
                (str(name), connection.execute(f'select count(*) from "{name}"').fetchone()[0])
                for (name,) in connection.execute(
                    "select name from sqlite_master where type = 'table' and name not like 'sqlite_%'"
                )
                if name != guard.ALEMBIC_BOOKKEEPING_TABLE
            )
        finally:
            connection.close()
        return upgrade(db_path)

    monkeypatch.setattr(guard, "prepare_fixture_head", counting)
    tag = RELEASE_HISTORY[-1]
    gap, short, _ = guard.schema_gap_after_upgrade(tag)

    assert gap is None and not short, (gap, short)
    assert observed
    if guard.DEVICE_CUT_REVISION in guard.revision_graph(guard.released_sources(tag)):
        # Do not accept a blanket exemption: the release actually supplied
        # its cut metadata, and no one populated its sealed/absent device state.
        assert observed.pop('state_meta') >= 2
        for name in ('device_health_links', 'device_sealed_system_schedule_operations',
                     'device_sealed_system_schedule_attempts'):
            assert observed.pop(name) == 0
    assert all(count >= guard.SEED_ROWS for count in observed.values())


@requires_release_history
def test_graph_inventory_covers_every_released_versions_tree():
    """Historical metadata and plain-Alembic refusals do not use the support window."""
    graphs = guard.released_graphs()
    all_tags = guard.released_tags()
    trees = _independent_versions_trees(list(dict.fromkeys([*graphs, *all_tags])))
    graph_oids = {trees[tag] for tag in graphs}
    all_oids = {trees[tag] for tag in all_tags}
    assert None not in all_oids
    assert graph_oids == all_oids


@requires_release_history
def test_latest_released_sources_match_independent_git_show():
    tag = guard.latest_released_tag()
    archive = subprocess.check_output(["git", "archive", tag, guard.VERSIONS_PATH], cwd=guard.REPO_ROOT)
    expected: dict[str, str] = {}
    prefix = f"{guard.VERSIONS_PATH}/"
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tf:
        for member in tf.getmembers():
            if not member.isfile() or not member.name.startswith(prefix) or not member.name.endswith(".py"):
                continue
            rel = member.name[len(prefix) :]
            if "/" in rel:
                continue
            extracted = tf.extractfile(member)
            assert extracted is not None
            expected[rel] = extracted.read().decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    assert expected
    assert guard.released_sources(tag) == expected


@requires_release_history
def test_no_slot_is_newly_taken_twice():
    assert guard.new_slot_collisions() == {}


@requires_release_history
def test_no_released_revision_has_been_rechained():
    assert guard.rechained_revisions() == []


@requires_release_history
def test_rc7_indexes_survive_real_successors_and_released_openers(tmp_path):
    from alembic import command
    from storage import importer, migrations

    if not {"gh-v3.2.15rc6", "gh-v3.2.15rc7"} <= set(RELEASE_HISTORY):
        pytest.skip("requires rc6 and rc7 tags")
    rc7 = tmp_path / "rc7"
    rc6 = tmp_path / "rc6"
    guard._released_tree("gh-v3.2.15rc7", rc7)
    guard._released_tree("gh-v3.2.15rc6", rc6)
    path = tmp_path / "state/vibe.sqlite"

    def optional_indexes():
        with closing(sqlite3.connect(path)) as db:
            return {name: (sql, page) for name, sql, page in db.execute(
                "SELECT name, sql, rootpage FROM sqlite_master WHERE tbl_name='messages' "
                "AND type='index' AND name GLOB '*_open'"
            )}

    guard._released_writer(rc7, tmp_path, "initialize")
    assert guard.stamped_revision(path) == "20261220_0129"
    original = optional_indexes()
    assert original.keys() == {
        "ix_messages_unread_scope_open", "ix_messages_unread_session_open", "ix_messages_mark_read_open",
    }
    cfg = migrations.alembic_config(path)
    command.downgrade(cfg, "20261220_0128")
    assert optional_indexes() == original
    command.upgrade(cfg, "20261220_0129")
    for target in ("20261220_0130", "20261221_0131"):
        assert migrations.run_migrations(path, revision=target).backup_omitted
        assert guard.stamped_revision(path) == target
        assert optional_indexes() == original
    importer.ensure_sqlite_state(db_path=path, state_dir=path.parent)
    assert migrations.background_tables_ready(path)
    with closing(sqlite3.connect(path)) as db:
        assert migrations._compatible_schema_problem(db) is None
    stamp = guard.stamped_revision(path)
    for tree in (rc6, rc7):
        guard._released_writer(tree, tmp_path, "initialize")
        assert guard.stamped_revision(path) == stamp
        assert optional_indexes() == original


@requires_release_history
def test_supported_releases_reach_head_over_populated_databases(capsys):
    """Each tag inside the support window must reach current head with its own populated database."""
    with capsys.disabled():  # Publish the support window and per-tag evidence in the CI job log.
        failures, _ = guard.unrepairable_releases()
    assert failures == {}


@requires_release_history
def test_post_cut_openers_on_installed_graph(tmp_path):
    guard.run_probe(Path(sys.executable), 'post-cut-openers', tmp_path, current=True)


def test_collect_problems_reports_failed_post_cut_probe(monkeypatch):
    for name in ('releases_with_state_but_no_graph', 'rechained_revisions', 'edited_released_bodies',
                 'spent_body_edit_declarations', 'startup_migration_problems',
                 'migration_safety_problems', 'migration_compatibility_problems'):
        monkeypatch.setattr(guard, name, lambda *args: [])
    monkeypatch.setattr(guard, 'fresh_install_tables', lambda: guard.HEAD_TABLES)
    monkeypatch.setattr(guard, 'new_slot_collisions', lambda baseline: {})
    monkeypatch.setattr(guard, 'unrepairable_releases', lambda: ({}, {}))

    def failed(python, action, home, *, current):
        assert python == Path(sys.executable) and action == 'post-cut-openers' and current
        raise RuntimeError('broken opener')

    monkeypatch.setattr(guard, 'run_probe', failed)
    assert guard.collect_problems('v0.0.0', include_upgrade=True)[1] == ['Post-cut application opener: broken opener']


@requires_release_history
@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('broken_fresh_open', [False, True])
def test_release_proof_with_additive_successor(successor, monkeypatch, broken_fresh_open):
    from config import paths
    from scripts.migration_release_openers import check_openers
    from storage import importer, migrations

    successor()
    home = paths.get_sqlite_state_path().parent.parent
    if broken_fresh_open:
        monkeypatch.setattr(importer, 'ensure_sqlite_state', lambda **kw: migrations.run_migrations(revision='20261201_0106'))
        with pytest.raises(guard.MigrationGuardError, match='Fresh non-service open did not reach head'):
            check_openers(home)
    else:
        check_openers(home)


def _pre_cut_versions_digest(sources: dict[str, str]) -> str | None:
    """Hash every file that can run before ``DEVICE_CUT_REVISION``, or ``None`` if not separable."""
    if guard.ungraphable_sources(sources):
        return None
    graph = guard.revision_graph(sources)
    cut = graph.get(guard.DEVICE_CUT_REVISION)
    if cut is None:
        return None
    cut_edges = cut[1]
    if cut_edges["down_revision"] != ("20261201_0106",) or cut_edges["depends_on"] != ():
        return None

    # Only exclude revisions strictly on or downstream of DEVICE_CUT_REVISION whose
    # parents and dependencies stay within that post-cut subgraph. Any sibling branch
    # off 0106 or earlier (or any merge back into pre-cut history) stays hashed into
    # the digest so it never reuses a 0106 template built without it.
    post_cut_revisions = {guard.DEVICE_CUT_REVISION}
    while True:
        added = False
        for rev, (_name, edges) in graph.items():
            if rev in post_cut_revisions:
                continue
            parents = edges["down_revision"]
            deps = edges["depends_on"]
            if (
                parents
                and all(parent in post_cut_revisions for parent in parents)
                and all(dep in post_cut_revisions for dep in deps)
            ):
                post_cut_revisions.add(rev)
                added = True
        if not added:
            break

    for rev, (_name, edges) in graph.items():
        if rev not in post_cut_revisions and any(
            edge in post_cut_revisions for edge in (*edges["down_revision"], *edges["depends_on"])
        ):
            return None

    post_cut_files = {graph[rev][0] for rev in post_cut_revisions}
    digest = hashlib.sha256()
    for name, content in sorted(sources.items()):
        if name in post_cut_files:
            continue
        digest.update(name.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(content.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def _distinct_post_cut_released_graphs() -> list[tuple[str, str | None, str, dict[str, str]]]:
    """Return ``(tag, versions_tree_oid, entry, sources)`` once per distinct shipped post-cut graph."""
    tags = guard.released_graphs()
    if not tags:
        return []
    tree_ids = guard._tree_ids_at(tags, guard.VERSIONS_PATH)
    unique_tree_oids = list(dict.fromkeys(oid for oid in tree_ids.values() if oid is not None))
    trees = guard._read_git_trees(unique_tree_oids) if unique_tree_oids else {}
    selected: list[tuple[str, str | None, str, dict[str, str]]] = []
    seen_tree_oids: set[str] = set()
    for tag in tags:
        tree_oid = tree_ids.get(tag)
        if tree_oid is not None:
            if tree_oid in seen_tree_oids:
                continue
            seen_tree_oids.add(tree_oid)
            sources = guard._sources_from_tree_entries(trees[tree_oid], tag)
        else:
            sources = guard.released_sources(tag)
        if guard.DEVICE_CUT_REVISION not in guard.revision_graph(sources):
            continue
        entry = guard._released_entry(sources)
        selected.append((tag, tree_oid, entry, sources))
    return selected


def _copy_sqlite_db(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(src)) as source_conn, closing(sqlite3.connect(dst)) as dest_conn:
        source_conn.backup(dest_conn)


def test_post_cut_refusal_deduplication_and_pre_cut_digest_invariants(monkeypatch):
    """Deduplication keeps every distinct post-cut tree/entry and pre-cut digest invalidates on any pre-cut change."""
    pre_cut = {
        "20261201_0106_pre.py": _revision_file("20261201_0106", "None"),
    }
    rc1_cut = (
        _revision_file(guard.DEVICE_CUT_REVISION, '"20261201_0106"')
        + "from storage.device_empty_move import seal_empty\n"
    )
    service_cut = (
        _revision_file(guard.DEVICE_CUT_REVISION, '"20261201_0106"')
        + "from vibe.runtime import service_preparation_owns\n"
    )
    post_child = _revision_file("20261209_0108", f'"{guard.DEVICE_CUT_REVISION}"')
    sibling_off_0106 = _revision_file("20261209_0108", '"20261201_0106"')

    sources_rc1 = pre_cut | {"20261201_0107_cut.py": rc1_cut}
    sources_rc2 = pre_cut | {"20261201_0107_cut.py": service_cut}
    sources_rc10 = sources_rc2 | {"20261209_0108_child.py": post_child}
    sources_edited_pre = {"20261201_0106_pre.py": pre_cut["20261201_0106_pre.py"] + "# edit\n"} | {
        "20261201_0107_cut.py": service_cut
    }
    sources_sibling = sources_rc2 | {"20261209_0108_sibling.py": sibling_off_0106}
    sources_bad_parent = pre_cut | {
        "20261201_0107_cut.py": _revision_file(guard.DEVICE_CUT_REVISION, '"20261201_0105"')
        + "from vibe.runtime import service_preparation_owns\n"
    }

    digest_rc1 = _pre_cut_versions_digest(sources_rc1)
    assert digest_rc1 is not None
    assert _pre_cut_versions_digest(sources_rc2) == digest_rc1
    assert _pre_cut_versions_digest(sources_rc10) == digest_rc1
    assert _pre_cut_versions_digest(sources_edited_pre) != digest_rc1
    assert _pre_cut_versions_digest(sources_sibling) != digest_rc1
    assert _pre_cut_versions_digest(sources_bad_parent) is None

    fake_tags = ["v3.2.11", "gh-v3.2.12rc1", "gh-v3.2.12rc2", "gh-v3.2.12rc3", "gh-v3.2.12rc10", "gh-v3.2.12rc11", "gh-v3.2.12rc99"]
    fake_tree_ids = {
        "v3.2.11": "0" * 40,
        "gh-v3.2.12rc1": "1" * 40,
        "gh-v3.2.12rc2": "2" * 40,
        "gh-v3.2.12rc3": "2" * 40,  # duplicate versions tree of rc2
        "gh-v3.2.12rc10": "3" * 40,
        "gh-v3.2.12rc11": "3" * 40,  # duplicate versions tree of rc10
        "gh-v3.2.12rc99": None,  # missing tree OID must never be coalesced
    }
    sources_by_tree = {
        "0" * 40: pre_cut,
        "1" * 40: sources_rc1,
        "2" * 40: sources_rc2,
        "3" * 40: sources_rc10,
    }
    monkeypatch.setattr(guard, "released_graphs", lambda: fake_tags)
    monkeypatch.setattr(guard, "_tree_ids_at", lambda tags, path: {tag: fake_tree_ids[tag] for tag in tags})
    monkeypatch.setattr(guard, "_read_git_trees", lambda oids: {oid: ((oid.encode("ascii"), "100644", "blob", oid),) for oid in oids})
    monkeypatch.setattr(guard, "_sources_from_tree_entries", lambda entries, tag: sources_by_tree[entries[0][3]])
    monkeypatch.setattr(guard, "released_sources", lambda tag: sources_rc10 if tag == "gh-v3.2.12rc99" else pytest.fail(f"unexpected released_sources({tag})"))

    selected = _distinct_post_cut_released_graphs()
    assert [(tag, tree_oid, entry) for tag, tree_oid, entry, _ in selected] == [
        ("gh-v3.2.12rc1", "1" * 40, "locked run_migrations(move_empty=True)"),
        ("gh-v3.2.12rc2", "2" * 40, "service preparation"),
        ("gh-v3.2.12rc10", "3" * 40, "service preparation"),
        ("gh-v3.2.12rc99", None, "service preparation"),
    ]


def test_post_cut_released_graph_refuses_plain_alembic(tmp_path):
    from storage.device_cutover_admission import CutoverNotReady

    def check_plain(versions, sources, db, *, entry: str | None = None):
        resolved_entry = guard._released_entry(sources) if entry is None else entry
        if resolved_entry == 'service preparation':
            error, reason = RuntimeError, 'Only the preparing service can advance its registry epoch'
        else:
            error, reason = CutoverNotReady, 'migration lock or service handoff'
        with pytest.raises(error, match=reason):
            guard.command.upgrade(guard._alembic_config(db, versions), 'head')
        assert guard.stamped_revision(db) == '20261201_0106'

    # Exercise each distinct shipped cut rather than replacing rc1's refusal
    # when a newer tag appears, deduplicating tags that share a byte-identical
    # versions tree and entry mode. A shallow job still checks the checkout's cut.
    checked = False
    full_from_empty_proved: set[tuple[str, str]] = set()
    pre_cut_templates: dict[str, Path] = {}
    for tag, _tree_oid, entry, sources in _distinct_post_cut_released_graphs():
        versions = guard.extract_released_versions(tag, tmp_path / tag)
        db = tmp_path / tag / 'state.sqlite'
        has_only_py_files = all(
            path.is_file() and path.suffix == '.py'
            for path in versions.iterdir()
            if path.name != '__pycache__'
        )
        pre_cut_digest = _pre_cut_versions_digest(sources) if has_only_py_files else None
        if pre_cut_digest is None or (pre_cut_digest, entry) not in full_from_empty_proved:
            # Prove the full empty -> 20261201_0106 -> refuse 0107 path at least once
            # for every distinct (pre-cut migration set, refusal entry mode).
            check_plain(versions, sources, db, entry=entry)
            if pre_cut_digest is not None:
                full_from_empty_proved.add((pre_cut_digest, entry))
        else:
            template_db = pre_cut_templates.get(pre_cut_digest)
            if template_db is None:
                template_db = tmp_path / f'pre-cut-{pre_cut_digest[:16]}.sqlite'
                guard.command.upgrade(guard._alembic_config(template_db, versions), '20261201_0106')
                assert guard.stamped_revision(template_db) == '20261201_0106'
                pre_cut_templates[pre_cut_digest] = template_db
            _copy_sqlite_db(template_db, db)
            check_plain(versions, sources, db, entry=entry)
        checked = True
    if not checked:
        check_plain(guard.REPO_ROOT / guard.VERSIONS_PATH, guard.working_tree_sources(), tmp_path / 'state.sqlite')


def _scratch_git(repo, *args):
    return subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid', *args],
                          cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def test_upgrade_window_rolls_forward_without_coalescing_same_commit_tags(tmp_path, monkeypatch, capsys):
    _scratch_git(tmp_path, 'init')
    versions = tmp_path / guard.VERSIONS_PATH
    versions.mkdir(parents=True)
    cut = next((guard.REPO_ROOT / guard.VERSIONS_PATH).glob('*_0107_*.py'))
    shutil.copyfile(cut, versions / cut.name)
    handoff = tmp_path / 'vibe/device_cutover_handoff.py'
    handoff.parent.mkdir()
    first, second, stable = ('gh-v9.0.0rc1', 'gh-v9.0.0rc10', 'v9.0.0')
    for tag in (first, second):
        handoff.write_text(f'# writer for {tag}\n')
        _scratch_git(tmp_path, 'add', '.')
        _scratch_git(tmp_path, 'commit', '-m', tag)
        _scratch_git(tmp_path, 'tag', tag)
    _scratch_git(tmp_path, 'tag', 'gh-v9.0.0rc2')  # same commit as rc10
    monkeypatch.setattr(guard, 'REPO_ROOT', tmp_path)
    assert guard.versions_tree(first) == guard.versions_tree(second)
    visited = []

    def visit(tag):
        visited.append(tag)
        return None, {}, {}

    monkeypatch.setattr(guard, 'schema_gap_after_upgrade', visit)
    assert guard.unrepairable_releases(workers=1) == ({}, {})
    assert visited == [first, 'gh-v9.0.0rc2', second]
    assert capsys.readouterr().out.splitlines() == [
        f'Populated upgrade sweep (3 tags): {first}, gh-v9.0.0rc2, {second}',
        'Not run (0 historical RC tags outside the support window; 0 RC-only graphs not proved): (none)',
    ]
    # The prior three RCs share one tree. A fourth RC already has the stable tree.
    (versions / 'fixture.py').write_text('# a distinct graph directory\n')
    _scratch_git(tmp_path, 'add', '.')
    _scratch_git(tmp_path, 'commit', '-m', 'next graph')
    _scratch_git(tmp_path, 'tag', 'gh-v9.0.0rc11')
    for tag in (stable, 'v9.0.1', 'gh-v10.0.0rc1'):
        _scratch_git(tmp_path, 'tag', tag)  # all at the very same SHA
    visited.clear()
    assert guard.unrepairable_releases(workers=1) == ({}, {})
    assert visited == [stable, 'v9.0.1', 'gh-v10.0.0rc1']
    assert capsys.readouterr().out.splitlines() == [
        f'Populated upgrade sweep (3 tags): {stable}, v9.0.1, gh-v10.0.0rc1',
        'Not run (4 historical RC tags outside the support window; 1 RC-only graphs not proved): '
        f'{first}, gh-v9.0.0rc2, {second}, gh-v9.0.0rc11',
    ]


def _build_pretag_fixture_origin(origin: Path) -> None:
    """Create a bare test-owned origin from tracked HEAD trees plus a canary test file."""
    subprocess.run(['git', 'init', '--bare', '--quiet', str(origin)], check=True)
    raw_common = _scratch_git(guard.REPO_ROOT, 'rev-parse', '--git-common-dir')
    common_dir = (guard.REPO_ROOT / raw_common).resolve()
    alternates: list[str] = []
    pending_obj_dirs = [common_dir / 'objects']
    visited_obj_dirs: set[Path] = set()
    while pending_obj_dirs:
        obj_dir = pending_obj_dirs.pop(0).resolve()
        if obj_dir in visited_obj_dirs:
            continue
        visited_obj_dirs.add(obj_dir)
        alternates.append(str(obj_dir))
        alt_source = obj_dir / 'info' / 'alternates'
        if alt_source.is_file():
            for line in alt_source.read_text(encoding='utf-8').splitlines():
                entry = line.strip()
                if entry and not entry.startswith('#'):
                    alt_path = Path(entry)
                    if not alt_path.is_absolute():
                        alt_path = (obj_dir / alt_path).resolve()
                    pending_obj_dirs.append(alt_path)
    alt_file = origin / 'objects' / 'info' / 'alternates'
    alt_file.parent.mkdir(parents=True, exist_ok=True)
    alt_file.write_text('\n'.join(alternates) + '\n', encoding='utf-8')

    # Only tracked sources belong in the fixture; never copy a developer's
    # untracked scripts or caches into a Git repository.
    tracked_paths = (*guard._SERVICE_INPUTS, 'scripts')
    root_entries = subprocess.run(
        ['git', 'ls-tree', 'HEAD', *tracked_paths],
        cwd=guard.REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    listed_names = {line.split('\t', 1)[1] for line in root_entries.splitlines() if '\t' in line}
    assert listed_names == set(tracked_paths), (listed_names, tracked_paths)

    canary_oid = subprocess.run(
        ['git', 'hash-object', '-w', '--stdin'],
        cwd=origin,
        input='def test_canary(): pass\n',
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    tests_tree = subprocess.run(
        ['git', 'mktree'],
        cwd=origin,
        input=f'100644 blob {canary_oid}\ttest_migration_release_guard.py\n',
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    root_tree = subprocess.run(
        ['git', 'mktree'],
        cwd=origin,
        input=root_entries + f'040000 tree {tests_tree}\ttests\n',
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    commit_env = {
        **os.environ,
        'GIT_AUTHOR_NAME': 'Fixture',
        'GIT_AUTHOR_EMAIL': 'test@example.invalid',
        'GIT_COMMITTER_NAME': 'Fixture',
        'GIT_COMMITTER_EMAIL': 'test@example.invalid',
    }
    commit_oid = subprocess.run(
        ['git', '-c', 'commit.gpgsign=false', 'commit-tree', root_tree, '-m', 'fixture'],
        cwd=origin,
        env=commit_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _scratch_git(origin, 'update-ref', 'refs/heads/main', commit_oid)
    _scratch_git(origin, 'symbolic-ref', 'HEAD', 'refs/heads/main')
    _scratch_git(origin, '-c', 'tag.gpgsign=false', 'tag', 'v8.0.0', commit_oid)


def test_documented_pretag_command_refuses_unselected_candidate(tmp_path):
    # A published tag appears on a test-owned origin only AFTER the checkout.
    # Use the real guard. A passing canary stands in for the nested pytest so
    # running the wrong tag would actually return green, not recurse.
    origin = tmp_path / 'origin.git'
    _build_pretag_fixture_origin(origin)
    tags = ('gh-v8.1.0rc1', 'not-a-release')
    checkouts = {tag: tmp_path / f'checkout-{index}' for index, tag in enumerate(tags)}

    def clone_checkout(checkout: Path) -> None:
        _scratch_git(tmp_path, 'clone', '--quiet', '--shared', str(origin), str(checkout))

    with ThreadPoolExecutor(max_workers=len(tags)) as pool:
        list(pool.map(clone_checkout, checkouts.values()))
    _scratch_git(origin, '-c', 'tag.gpgsign=false', 'tag', 'v9.0.0', 'refs/heads/main')
    command = textwrap.dedent(guard.__doc__.split('dependencies installed:\n\n', 1)[1].split('\n\n', 1)[0])
    real_mktemp = shutil.which('mktemp')
    assert real_mktemp is not None

    def run_pretag(index_tag: tuple[int, str]) -> tuple[str, Path, list[Path], subprocess.CompletedProcess[str]]:
        index, tag = index_tag
        run_tmp = tmp_path / f'tmp-{index}'
        run_tmp.mkdir()
        wrapper_dir = tmp_path / f'bin-{index}'
        wrapper_dir.mkdir()
        mktemp_log = tmp_path / f'mktemp-{index}.log'
        mktemp_wrapper = wrapper_dir / 'mktemp'
        mktemp_wrapper.write_text(
            '#!/bin/sh\n'
            f'out=$({shlex.quote(real_mktemp)} "$@") || exit $?\n'
            f'printf "%s\\n" "$out" >> {shlex.quote(str(mktemp_log))}\n'
            'printf "%s\\n" "$out"\n',
            encoding='utf-8',
        )
        mktemp_wrapper.chmod(0o700)
        proc = subprocess.run(
            ['sh', '-ec', command],
            cwd=checkouts[tag],
            text=True,
            capture_output=True,
            env={
                **os.environ,
                'CANDIDATE_TAG': tag,
                'TMPDIR': str(run_tmp),
                'PATH': (
                    str(wrapper_dir)
                    + os.pathsep
                    + str(Path(sys.executable).parent)
                    + os.pathsep
                    + os.environ['PATH']
                ),
            },
        )
        created = [
            Path(line)
            for line in (mktemp_log.read_text(encoding='utf-8').splitlines() if mktemp_log.exists() else [])
            if line
        ]
        return tag, run_tmp, created, proc

    with ThreadPoolExecutor(max_workers=len(tags)) as pool:
        results = list(pool.map(run_pretag, enumerate(tags)))

    for tag, run_tmp, created, proc in results:
        assert proc.returncode == 1, proc.stdout
        assert 'migration release guard passed (baseline v9.0.0)' in proc.stdout, proc.stderr
        assert f'{tag} is not the selected latest release (v9.0.0)' in proc.stderr
        assert len(created) == 1, created
        assert created[0].parent.resolve() == run_tmp.resolve(), f'created outside TMPDIR: {created[0]}'
        assert not created[0].exists(), f'scratch dir was not removed: {created[0]}'
        assert list(run_tmp.iterdir()) == []


def test_unpublished_tag_in_a_scratch_clone_reaches_head(tmp_path, monkeypatch):
    # Only the clone receives a tag. Exercise this commit's actual service even
    # if its graph is byte-identical to a previously covered release.
    repo = tmp_path / 'candidate'
    subprocess.run(['git', 'clone', '--quiet', '--shared', '--no-checkout', str(guard.REPO_ROOT), str(repo)], check=True)
    tag = 'gh-v999.0.0rc1'
    subprocess.run(['git', 'tag', tag, 'HEAD'], cwd=repo, check=True)
    subprocess.run(['git', 'checkout', 'HEAD', '--', guard.VERSIONS_PATH], cwd=repo, check=True)
    warm_ok = guard._can_use_warm_prepare_head()
    monkeypatch.setattr(guard, 'REPO_ROOT', repo)
    if warm_ok:
        # `prepare_fixture_head` always targets the current checkout (`current=True`),
        # independent of `guard.REPO_ROOT`, so keeping the warm worker avoids two cold
        # Python startups without altering the tagged service preparation probe.
        monkeypatch.setattr(guard, '_can_use_warm_prepare_head', lambda: guard.run_probe is guard._ORIGINAL_RUN_PROBE)
    assert guard.latest_released_tag() == tag
    assert tag in guard.upgrade_window()[0]
    assert guard.main(['--skip-upgrade']) == 0
    gap, short, _ = guard.schema_gap_after_upgrade(tag)
    assert gap is None and not short


@requires_release_history
@pytest.mark.parametrize("keep", [0, 1], ids=["applies-nothing", "applies-a-prefix"])
def test_a_database_the_release_never_shipped_cannot_pass(monkeypatch, keep, tmp_path):
    """The guard's own false negative, closed at the only revision that proves anything.

    An extraction that resolves to no revisions -- or to some prefix of the release --
    reports success and leaves a database that release never shipped, which then upgrades
    to today's head with a complete schema: a pass proving the opposite of what it claims.
    Every intermediate revision is a database today's graph can legitimately repair, so
    only the released graph's own head is evidence it was applied in full.
    """

    extract = guard.extract_released_versions

    def truncated(tag: str, destination: Path) -> Path:
        versions = extract(tag, destination)
        for path in sorted(versions.glob("*.py"))[keep:]:
            path.unlink()
        return versions

    monkeypatch.setattr(guard, "extract_released_versions", truncated)

    with pytest.raises(guard.MigrationGuardError):
        guard.schema_gap_after_upgrade(RELEASE_HISTORY[-1])


@requires_spliced_baseline
def test_the_guard_still_detects_the_release_it_was_written_for():
    """Run against the release before the splice, the guard must report it.

    Without this, every assertion above could pass because the guard stopped detecting
    anything, and nothing in the suite would notice.
    """
    problems = guard.rechained_revisions(SPLICED_BASELINE)

    assert [problem for problem in problems if SPLICED_REVISION in problem]
    assert guard.new_slot_collisions(SPLICED_BASELINE)


def _raw_git_tree_entry(mode: str, name: bytes, oid: str) -> bytes:
    return f"{mode} ".encode("ascii") + name + b"\x00" + bytes.fromhex(oid)


def _batch_object_record(oid: str, kind: str, payload: bytes) -> bytes:
    return f"{oid} {kind} {len(payload)}\n".encode("ascii") + payload + b"\n"


def test_batched_git_history_reads_fail_closed_on_malformed_or_missing_objects(monkeypatch, tmp_path):
    """Batched git object readers preserve missing/error semantics and cache isolation."""
    import subprocess

    oid = "a" * 40
    oid_b = "b" * 40
    root_oid = "d" * 40
    unreadable_storage_oid = "e" * 40
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "_GIT_TREE_ENTRIES_CACHE", {})
    monkeypatch.setattr(guard, "_GIT_BLOB_BYTES_CACHE", {})
    monkeypatch.setattr(guard, "_GIT_BLOB_TEXT_CACHE", {})

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "cat-file"] and cmd[2].startswith("--batch-check="):
            inp = kwargs.get("input", "")
            if "^{tree}" in inp:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=f"{root_oid} tree\n{root_oid} tree\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f"{oid} tree\nv0.0.1^{{}}:storage/alembic/versions missing\nv0.0.2^{{}}:storage/alembic/versions ambiguous\n",
                stderr="",
            )
        if cmd == ["git", "cat-file", "--batch"]:
            # Genuinely absent storage tree for pre-storage tags (root tree has only README.md).
            tree_payload = _raw_git_tree_entry("100644", b"README.md", oid_b)
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_batch_object_record(root_oid, "tree", tree_payload), stderr=b""
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    assert guard._tree_ids_at(["v0.0.0", "v0.0.1", "v0.0.2"], guard.VERSIONS_PATH) == {
        "v0.0.0": oid,
        "v0.0.1": None,
        "v0.0.2": None,
    }

    # Unreadable existing ancestor tree (present in parent tree, unreadable on disk) must raise MigrationGuardError.
    monkeypatch.setattr(guard, "_GIT_TREE_ENTRIES_CACHE", {})

    def fake_unreadable_ancestor(cmd, **kwargs):
        if cmd[:2] == ["git", "cat-file"] and cmd[2].startswith("--batch-check="):
            inp = kwargs.get("input", "")
            if "^{tree}" in inp:
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{root_oid} tree\n", stderr="")
            return subprocess.CompletedProcess(
                cmd, 0, stdout="v0.0.1^{}:storage/alembic/versions missing\n", stderr=""
            )
        if cmd == ["git", "cat-file", "--batch"]:
            inp = kwargs.get("input", b"")
            if inp == f"{root_oid}\n".encode("ascii"):
                tree_payload = _raw_git_tree_entry("40000", b"storage", unreadable_storage_oid)
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=_batch_object_record(root_oid, "tree", tree_payload), stderr=b""
                )
            if inp == f"{unreadable_storage_oid}\n".encode("ascii"):
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"{unreadable_storage_oid} missing\n".encode("ascii"), stderr=b""
                )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(guard.subprocess, "run", fake_unreadable_ancestor)
    with pytest.raises(guard.MigrationGuardError, match="could not be read"):
        guard._tree_ids_at(["v0.0.1"], guard.VERSIONS_PATH)

    # Malformed or truncated raw tree payload must fail closed.
    with pytest.raises(guard.MigrationGuardError, match="truncated git tree entry hash"):
        guard._parse_git_tree_payload(root_oid, b"100644 file.py\x00short")
    with pytest.raises(guard.MigrationGuardError, match="unsafe git tree entry name"):
        guard._parse_git_tree_payload(root_oid, _raw_git_tree_entry("100644", b"../escape.py", oid_b))

    # Unexpected line count or corrupted output must fail closed rather than silently dropping tags.
    monkeypatch.setattr(
        guard.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="corrupt output\n", stderr=""),
    )
    with pytest.raises(guard.MigrationGuardError):
        guard._tree_ids_at(["v0.0.0"], guard.VERSIONS_PATH)

    monkeypatch.setattr(
        guard.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: bad repo"),
    )
    with pytest.raises(guard.MigrationGuardError):
        guard._tree_ids_at(["v0.0.0"], guard.VERSIONS_PATH)

    # Blob batch reader normalizes CRLF, caches by (REPO_ROOT, oid), and rejects truncated payloads.
    monkeypatch.setattr(guard, "_GIT_BLOB_TEXT_CACHE", {})
    payload = b'revision = "r1"\r\ndown_revision = None\r\n'
    calls = []

    def fake_blob_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=_batch_object_record(oid_b, "blob", payload), stderr=b"")

    monkeypatch.setattr(guard.subprocess, "run", fake_blob_run)
    first = guard._read_git_blobs([oid_b])
    second = guard._read_git_blobs([oid_b])
    assert first == second == {oid_b: 'revision = "r1"\ndown_revision = None\n'}
    assert len(calls) == 1

    # released_sources ignores non-UTF-8 non-.py entries before decoding filenames.
    raw_ls_tree = (
        f"100644 blob {oid_b}\t".encode("ascii") + b"notes-\xff.txt\x00"
        + f"100644 blob {oid_b}\t0001_init.py\x00".encode("ascii")
    )
    monkeypatch.setattr(
        guard.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout=raw_ls_tree, stderr=b""),
    )
    assert guard.released_sources("v0.0.1") == {"0001_init.py": 'revision = "r1"\ndown_revision = None\n'}

    oid_c = "c" * 40
    monkeypatch.setattr(
        guard.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout=f"{oid_c} blob 99\nshort\n".encode("ascii"), stderr=b""),
    )
    with pytest.raises(guard.MigrationGuardError):
        guard._read_git_blobs([oid_c])

    # Parse-once cache returns isolated dicts and preserves COMPUTED non-equality and SyntaxError.
    source = 'revision = "20260101_0001"\ndown_revision = SOME_CONST\n'
    parsed = guard.declared_graph_fields(source)
    assert parsed["down_revision"] is guard.COMPUTED
    assert parsed["down_revision"] != guard.COMPUTED
    parsed["revision"] = "mutated"
    assert guard.declared_graph_fields(source)["revision"] == "20260101_0001"
    with pytest.raises(SyntaxError):
        guard.declared_graph_fields("def broken(:\n")

    # Worker env/argument validation fails closed on invalid values and caps defaults cleanly.
    for invalid in ("0", "-2", "not-an-int"):
        monkeypatch.setenv(guard.MIGRATION_GUARD_WORKERS_ENV, invalid)
        with pytest.raises(guard.MigrationGuardError):
            guard._resolve_upgrade_workers(None)
    monkeypatch.setenv(guard.MIGRATION_GUARD_WORKERS_ENV, "2")
    assert guard._resolve_upgrade_workers(None) == 2
    monkeypatch.delenv(guard.MIGRATION_GUARD_WORKERS_ENV, raising=False)
    monkeypatch.setattr(guard.os, "cpu_count", lambda: 16)
    assert guard._resolve_upgrade_workers(None) == guard.DEFAULT_MAX_UPGRADE_WORKERS
    monkeypatch.setattr(guard.os, "cpu_count", lambda: 2)
    assert guard._resolve_upgrade_workers(None) == 2


def test_scratch_tempdir_tmpfs_selection_and_fallbacks(monkeypatch, tmp_path):
    """Scratch tmpfs selection honors opt-out, space floor, exec flags, and existing /dev/shm TMPDIR."""
    fake_shm = tmp_path / "shm"
    fake_shm.mkdir()
    monkeypatch.delenv(guard.MIGRATION_GUARD_NO_TMPFS_ENV, raising=False)
    monkeypatch.delenv("CI_UNIT_TEST_NO_TMPFS", raising=False)
    monkeypatch.setenv(guard.MIGRATION_GUARD_TMPFS_DIR_ENV, str(fake_shm))

    usage = type("Usage", (), {"total": 2 * 1024**3, "used": 0, "free": guard.MIN_SCRATCH_TMPFS_FREE_BYTES})()
    monkeypatch.setattr(guard.shutil, "disk_usage", lambda _path: usage)
    if hasattr(guard.os, "statvfs"):
        monkeypatch.setattr(guard.os, "statvfs", lambda _path: type("Stat", (), {"f_flag": 0})())
    assert guard._select_scratch_temp_dir() == fake_shm.resolve()
    with guard._scratch_tempdir("test-mrg-") as workspace:
        ws_path = Path(workspace)
        assert ws_path.is_dir()
        assert ws_path.parent == fake_shm.resolve()
    assert not ws_path.exists()

    # Low free space (< 512 MiB) falls back to default temp directory.
    low_usage = type("Usage", (), {"total": 1024**3, "used": 0, "free": guard.MIN_SCRATCH_TMPFS_FREE_BYTES - 1})()
    monkeypatch.setattr(guard.shutil, "disk_usage", lambda _path: low_usage)
    assert guard._select_scratch_temp_dir() is None

    # Opt-out environment variable disables tmpfs selection.
    monkeypatch.setattr(guard.shutil, "disk_usage", lambda _path: usage)
    monkeypatch.setenv(guard.MIGRATION_GUARD_NO_TMPFS_ENV, "1")
    assert guard._select_scratch_temp_dir() is None
    monkeypatch.delenv(guard.MIGRATION_GUARD_NO_TMPFS_ENV)

    # Absent directory falls back cleanly without raising.
    monkeypatch.setenv(guard.MIGRATION_GUARD_TMPFS_DIR_ENV, str(tmp_path / "missing-shm"))
    assert guard._select_scratch_temp_dir() is None

    # Existing TMPDIR already inside /dev/shm is preserved rather than bypassed.
    monkeypatch.delenv(guard.MIGRATION_GUARD_TMPFS_DIR_ENV)
    monkeypatch.setattr(guard.sys, "platform", "linux")
    monkeypatch.setattr(guard, "DEFAULT_SCRATCH_TMPFS_DIR", str(fake_shm))
    lane_tmp = fake_shm / "lane-0"
    lane_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(lane_tmp))
    assert guard._select_scratch_temp_dir() is None

    # TemporaryDirectory OSError under selected tmpfs falls back to default temp cleanly.
    monkeypatch.setenv(guard.MIGRATION_GUARD_TMPFS_DIR_ENV, str(fake_shm))
    real_tempdir = guard.tempfile.TemporaryDirectory

    def failing_tmpfs_tempdir(*args, **kwargs):
        if "dir" in kwargs:
            raise OSError("ENOSPC")
        return real_tempdir(*args, **kwargs)

    monkeypatch.setattr(guard.tempfile, "TemporaryDirectory", failing_tmpfs_tempdir)
    with guard._scratch_tempdir("fallback-") as workspace:
        assert Path(workspace).is_dir()
        assert Path(workspace).parent != fake_shm.resolve()


def test_lpt_schedule_and_parallel_worker_parity_with_failure_detection(monkeypatch):
    """LPT schedules newest/heaviest tags first while keeping failure/refusal verdicts deterministic."""
    tags = ["v2.3.0", "v3.2.11", "gh-v3.2.12rc1", "gh-v3.2.12rc10"]
    assert guard._schedule_upgrade_tags(tags) == ["gh-v3.2.12rc10", "gh-v3.2.12rc1", "v3.2.11", "v2.3.0"]

    mapped_order: list[str] = []

    def fake_evaluate(tag: str):
        if tag == "v3.2.11":
            return tag, ["upgrade left the database not ready: 1 table(s) missing: scopes"], {"shared.col": "from-v3.2.11"}
        if tag == "gh-v3.2.12rc10":
            return tag, [], {"shared.col": "from-rc10", "rc10.col": "unique"}
        return tag, [], {f"{tag}.col": "pk"}

    class FakePool:
        def __init__(self, *, max_workers, mp_context):
            self.max_workers = max_workers

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def map(self, fn, iterable):
            items = list(iterable)
            mapped_order.extend(items)
            return [fn(item) for item in items]

    monkeypatch.setattr(guard, "upgrade_window", lambda: (tags, []))
    monkeypatch.setattr(guard, "_evaluate_release_upgrade", fake_evaluate)
    monkeypatch.setattr(guard, "ProcessPoolExecutor", FakePool)

    seq_failures, seq_refused = guard.unrepairable_releases(workers=1)
    par_failures, par_refused = guard.unrepairable_releases(workers=2)

    assert mapped_order == list(reversed(tags))
    assert par_failures == seq_failures == {
        "v3.2.11": ["upgrade left the database not ready: 1 table(s) missing: scopes"]
    }
    # Because outcomes are reassembled in original `tags` order, later tags override `shared.col` identically.
    assert par_refused == seq_refused
    assert par_refused["shared.col"] == "from-rc10"


@requires_release_history
def test_extract_released_versions_matches_git_archive_and_falls_back_on_non_blob(tmp_path, monkeypatch):
    """Fast git-blob extraction matches ``git archive`` byte-for-byte and falls back for non-blobs."""
    tag = guard.latest_released_tag()
    fast_dir = guard.extract_released_versions(tag, tmp_path / "fast")

    archive = subprocess.check_output(["git", "archive", tag, guard.VERSIONS_PATH], cwd=guard.REPO_ROOT)
    expected: dict[str, bytes] = {}
    prefix = f"{guard.VERSIONS_PATH}/"
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tf:
        for member in tf.getmembers():
            if member.isfile() and member.name.startswith(prefix):
                extracted = tf.extractfile(member)
                assert extracted is not None
                expected[member.name[len(prefix) :]] = extracted.read()

    actual = {path.name: path.read_bytes() for path in fast_dir.iterdir() if path.is_file()}
    assert actual == expected

    # Non-blob entry forces the git-archive fallback cleanly.
    fake_tree_oid = "f" * 40
    monkeypatch.setattr(guard, "_tree_ids_at", lambda tags, path: {t: fake_tree_oid for t in tags})
    monkeypatch.setattr(guard, "_read_git_trees", lambda oids: {fake_tree_oid: ((b"sub", "40000", "tree", "a" * 40),)})
    fallback_dir = guard.extract_released_versions(tag, tmp_path / "fallback")
    assert {path.name: path.read_bytes() for path in fallback_dir.iterdir() if path.is_file()} == expected


def test_prepare_fixture_head_warm_worker_recovery_and_fallback(tmp_path, monkeypatch):
    """Warm prepare-head worker handles sequential homes after prior home deletion, resets on failure, and respects run_probe mocks."""
    guard._close_prepare_head_worker()
    home_a = tmp_path / "home-a"
    home_a2 = tmp_path / "home-a2"
    home_b = tmp_path / "home-b"
    db_a = home_a / "state" / "vibe.sqlite"
    db_a2 = home_a2 / "state" / "vibe.sqlite"
    db_b = home_b / "state" / "vibe.sqlite"
    db_a.parent.mkdir(parents=True)
    db_a2.parent.mkdir(parents=True)
    db_b.parent.mkdir(parents=True)

    guard.prepare_fixture_head(db_a)
    assert guard.background_tables_ready(db_a)
    for scratch_name in ("home", "data", "xdg-state", "cache", "xdg-runtime"):
        assert not (guard._DEFAULT_REPO_ROOT / scratch_name).exists()
    first_pid = guard._PREPARE_HEAD_WORKER.process.pid if guard._PREPARE_HEAD_WORKER is not None else None

    # Removing the first home must not poison tempfile.tempdir on the next request in the same warm worker.
    shutil.rmtree(home_a)
    guard.prepare_fixture_head(db_a2)
    assert guard.background_tables_ready(db_a2)
    if first_pid is not None and guard._PREPARE_HEAD_WORKER is not None:
        assert guard._PREPARE_HEAD_WORKER.process.pid == first_pid

    # Corrupt a third home so the warm worker fails, resets cleanly, and does not poison the next call.
    bad_home = tmp_path / "home-bad"
    (bad_home / "state").mkdir(parents=True)
    bad_db = bad_home / "state" / "vibe.sqlite"
    bad_db.write_bytes(b"not a sqlite database")
    with pytest.raises(RuntimeError, match="Isolated prepare-head probe failed"):
        guard.prepare_fixture_head(bad_db)
    assert guard._PREPARE_HEAD_WORKER is None

    guard.prepare_fixture_head(db_b)
    assert guard.background_tables_ready(db_b)
    if first_pid is not None and guard._PREPARE_HEAD_WORKER is not None:
        assert guard._PREPARE_HEAD_WORKER.process.pid != first_pid

    # Monkeypatching run_probe bypasses the warm worker cleanly.
    calls: list[Path] = []
    monkeypatch.setattr(guard, "run_probe", lambda py, action, home, *, current: calls.append(home) or {})
    guard.prepare_fixture_head(tmp_path / "home-c" / "state" / "vibe.sqlite")
    assert calls == [tmp_path / "home-c"]
    guard._close_prepare_head_worker()


def test_varied_preserves_json_and_plain_string_semantics():
    """Fast JSON-starter prefilter in ``varied()`` preserves exact behavior for JSON and plain strings."""
    assert json.loads(guard.varied("{}", 3)) == {guard.JSON_VARIED_MEMBER: 3}
    assert json.loads(guard.varied("  [1]", 2)) == [1, 2]
    assert json.loads(guard.varied('"abc"', 1)) == "abc-1"
    assert json.loads(guard.varied("42", 5)) == 47
    assert json.loads(guard.varied("true", 1)) is False
    assert guard.varied("plain-text", 4) == "plain-text-4"
    assert guard.varied("1970-01-01T00:00:00+00:00", 2) == "1970-01-01T00:00:00+00:00-2"
    assert guard.varied("", 1) == "-1"
    assert guard.varied("   ", 1) == "   -1"
