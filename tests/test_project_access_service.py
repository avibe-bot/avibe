from __future__ import annotations

import sqlalchemy as sa

from storage import project_access_service, projects_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import project_access_bindings, project_access_policies
from vibe.authorization import (
    AuthorizationContext,
    context_from_session_payload,
    instance_owner_context,
)


def _context(
    role: str,
    *,
    email: str = "member@example.com",
    organization_id: str | None = None,
    group_ids: tuple[str, ...] = (),
    instance_kind: str | None = None,
) -> AuthorizationContext:
    return AuthorizationContext(
        instance_role=role,
        email=email,
        organization_id=organization_id,
        group_ids=frozenset(group_ids),
        is_remote=True,
        instance_kind=instance_kind,
    )


def _engine_with_project(tmp_path):
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    folder = tmp_path / "project"
    folder.mkdir()
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(folder), display_name="Project One")
    return engine, project


def _intent(project_id: str, revision: int, *, mode="restricted", bindings=None):
    return {
        "project_id": project_id,
        "revision": revision,
        "mode": mode,
        "bindings": bindings or [],
    }


def test_migration_creates_project_policy_schema(tmp_path) -> None:
    engine, _project = _engine_with_project(tmp_path)
    inspector = sa.inspect(engine)

    assert "project_access_policies" in inspector.get_table_names()
    assert "project_access_bindings" in inspector.get_table_names()
    assert {column["name"] for column in inspector.get_columns("project_access_policies")} >= {
        "project_id",
        "scope_id",
        "organization_id",
        "mode",
        "policy_revision",
        "last_applied_control_plane_revision",
    }
    foreign_keys = inspector.get_foreign_keys("project_access_bindings")
    assert foreign_keys[0]["referred_table"] == "project_access_policies"
    assert foreign_keys[0]["options"]["ondelete"] == "CASCADE"


def test_missing_and_inherit_policies_preserve_instance_role(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    viewer = _context("viewer")
    member = _context("member")

    with engine.begin() as conn:
        assert project_access_service.get_effective_project_role(conn, viewer, project["id"]) == "viewer"
        assert project_access_service.get_effective_project_role(conn, member, project["id"]) == "member"
        result = project_access_service.apply_project_access_intent(
            conn,
            _intent(project["id"], 1, mode="inherit"),
        )
        assert result.outcome == "applied"
        assert project_access_service.get_effective_project_role(conn, viewer, project["id"]) == "viewer"
        assert project_access_service.get_effective_project_role(conn, member, project["id"]) == "member"
        assert project_access_service.get_effective_project_role(
            conn, instance_owner_context(), project["id"]
        ) == "owner"


def test_restricted_policy_matches_email_domain_and_group(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    intent = _intent(
        project["id"],
        1,
        bindings=[
            {
                "principal_kind": "email",
                "principal_value": "VIEWER@example.com",
                "access_role": "viewer",
            },
            {
                "principal_kind": "email_domain",
                "principal_value": "Example.com",
                "access_role": "editor",
            },
            {
                "principal_kind": "organization_group",
                "principal_value": "grp_engineering",
                "access_role": "editor",
            },
        ],
    )
    with engine.begin() as conn:
        assert project_access_service.apply_project_access_intent(conn, intent).outcome == "applied"
        policy = project_access_service.get_project_policy(conn, project["id"])
        assert policy is not None
        assert {
            (binding["principal_kind"], binding["principal_value"]): binding["access_role"]
            for binding in policy["bindings"]
        } == {
            ("email", "viewer@example.com"): "viewer",
            ("email_domain", "example.com"): "editor",
            ("organization_group", "grp_engineering"): "editor",
        }
        email_and_domain_viewer = _context("viewer", email="viewer@example.com")
        group_viewer = _context("viewer", email="guest@elsewhere.net", group_ids=("grp_engineering",))
        unmatched_viewer = _context("viewer", email="guest@elsewhere.net")
        assert (
            project_access_service._matching_binding_role(
                email_and_domain_viewer, policy, policy["bindings"]
            )
            == "editor"
        )
        assert (
            project_access_service._matching_binding_role(
                group_viewer, policy, policy["bindings"]
            )
            == "editor"
        )
        assert (
            project_access_service.get_effective_project_role(
                conn, email_and_domain_viewer, project["id"]
            )
            == "viewer"
        )
        assert project_access_service.can_read_project(conn, email_and_domain_viewer, project["id"]) is True
        assert project_access_service.can_chat_project(conn, email_and_domain_viewer, project["id"]) is False
        assert (
            project_access_service.get_effective_project_role(
                conn, group_viewer, project["id"]
            )
            == "viewer"
        )
        assert project_access_service.can_read_project(conn, group_viewer, project["id"]) is True
        assert project_access_service.can_chat_project(conn, group_viewer, project["id"]) is False
        assert (
            project_access_service.get_effective_project_role(
                conn, unmatched_viewer, project["id"]
            )
            is None
        )
        assert (
            project_access_service.get_effective_project_role(
                conn, _context("member", email="guest@elsewhere.net"), project["id"]
            )
            == "member"
        )


def test_member_and_legacy_editor_alias_manage_restricted_projects_while_viewer_follows_acl(
    tmp_path,
) -> None:
    engine, project = _engine_with_project(tmp_path)
    intent = _intent(
        project["id"],
        1,
        bindings=[
            {
                "principal_kind": "email",
                "principal_value": "other@example.com",
                "access_role": "viewer",
            }
        ],
    )
    personal_member = _context(
        "member",
        email="personal@example.com",
        instance_kind="personal",
    )
    organization_member = _context(
        "member",
        email="organization@example.com",
        instance_kind="organization",
    )
    legacy_wire_editor = context_from_session_payload(
        {
            "vibe_instance_role": "editor",
            "vibe_instance_access_source": "email",
            "email": "legacy@example.com",
            "vibe_instance_kind": "personal",
        }
    )
    personal_viewer = _context(
        "viewer",
        email="personal@example.com",
        instance_kind="personal",
    )
    organization_viewer = _context(
        "viewer",
        email="organization@example.com",
        instance_kind="organization",
    )

    assert legacy_wire_editor.instance_role == "member"
    with engine.begin() as conn:
        assert project_access_service.apply_project_access_intent(conn, intent).outcome == "applied"
        assert project_access_service.get_effective_project_role(
            conn, personal_member, project["id"]
        ) == "member"
        assert project_access_service.get_effective_project_role(
            conn, organization_member, project["id"]
        ) == "member"
        assert project_access_service.get_effective_project_role(
            conn, legacy_wire_editor, project["id"]
        ) == "member"
        assert project_access_service.get_effective_project_role(
            conn, personal_viewer, project["id"]
        ) is None
        assert project_access_service.get_effective_project_role(
            conn, organization_viewer, project["id"]
        ) is None


def test_highest_match_is_capped_by_instance_role(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    intent = _intent(
        project["id"],
        1,
        bindings=[
            {
                "principal_kind": "email",
                "principal_value": "member@example.com",
                "access_role": "viewer",
            },
            {
                "principal_kind": "email_domain",
                "principal_value": "example.com",
                "access_role": "editor",
            },
            {
                "principal_kind": "email",
                "principal_value": "editor-bound@other.test",
                "access_role": "editor",
            },
        ],
    )
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(conn, intent)
        policy = project_access_service.get_project_policy(conn, project["id"])
        assert policy is not None
        viewer = _context("viewer")
        editor_bound_viewer = _context("viewer", email="editor-bound@other.test")
        assert project_access_service._matching_binding_role(viewer, policy, policy["bindings"]) == "editor"
        assert (
            project_access_service._matching_binding_role(
                editor_bound_viewer, policy, policy["bindings"]
            )
            == "editor"
        )
        assert project_access_service.get_effective_project_role(conn, viewer, project["id"]) == "viewer"
        assert project_access_service.can_chat_project(conn, viewer, project["id"]) is False
        assert (
            project_access_service.get_effective_project_role(
                conn, editor_bound_viewer, project["id"]
            )
            == "viewer"
        )
        assert project_access_service.can_read_project(conn, editor_bound_viewer, project["id"]) is True
        assert project_access_service.can_chat_project(conn, editor_bound_viewer, project["id"]) is False
        assert project_access_service.get_effective_project_role(
            conn, _context("member"), project["id"]
        ) == "member"
        assert project_access_service.can_chat_project(conn, _context("member"), project["id"]) is True


def test_project_binding_rejects_member_access_role(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    with engine.begin() as conn:
        result = project_access_service.apply_project_access_intent(
            conn,
            _intent(
                project["id"],
                1,
                bindings=[
                    {
                        "principal_kind": "email",
                        "principal_value": "member@example.com",
                        "access_role": "member",
                    }
                ],
            ),
        )
        policy = project_access_service.get_project_policy(conn, project["id"])

    assert result.outcome == "rejected"
    assert result.error_code == "invalid_project_access_binding"
    assert policy is None


def test_restricted_empty_bindings_denies_viewer_and_keeps_managers(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(
            conn,
            _intent(project["id"], 1),
        )
        assert project_access_service.can_read_project(conn, _context("viewer"), project["id"]) is False
        assert project_access_service.can_chat_project(conn, _context("viewer"), project["id"]) is False
        assert project_access_service.can_read_project(conn, _context("member"), project["id"]) is True
        assert project_access_service.can_manage_project(conn, _context("member"), project["id"]) is True
        assert project_access_service.can_read_project(conn, instance_owner_context(), project["id"]) is True
        assert project_access_service.can_manage_project(conn, _context("owner"), project["id"]) is True


def test_organization_binding_respects_policy_organization(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    intent = {
        **_intent(
            project["id"],
            1,
            bindings=[
                {
                    "principal_kind": "organization_group",
                    "principal_value": "grp_engineering",
                    "access_role": "editor",
                }
            ],
        ),
        "organization_id": "org_expected",
    }
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(conn, intent)
        policy = project_access_service.get_project_policy(conn, project["id"])
        assert policy is not None
        expected_viewer = _context(
            "viewer",
            organization_id="org_expected",
            group_ids=("grp_engineering",),
        )
        other_viewer = _context(
            "viewer",
            organization_id="org_other",
            group_ids=("grp_engineering",),
        )
        assert (
            project_access_service._matching_binding_role(
                expected_viewer, policy, policy["bindings"]
            )
            == "editor"
        )
        assert (
            project_access_service._matching_binding_role(
                other_viewer, policy, policy["bindings"]
            )
            is None
        )
        assert project_access_service.get_effective_project_role(conn, expected_viewer, project["id"]) == "viewer"
        assert project_access_service.can_read_project(conn, expected_viewer, project["id"]) is True
        assert project_access_service.can_chat_project(conn, expected_viewer, project["id"]) is False
        assert project_access_service.can_read_project(conn, other_viewer, project["id"]) is False


def test_newer_duplicate_and_stale_intents_are_idempotent(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    first = _intent(
        project["id"],
        3,
        bindings=[
            {
                "principal_kind": "email",
                "principal_value": "member@example.com",
                "access_role": "viewer",
            }
        ],
    )
    with engine.begin() as conn:
        applied = project_access_service.apply_project_access_intent(conn, first)
        duplicate = project_access_service.apply_project_access_intent(conn, first)
        stale = project_access_service.apply_project_access_intent(
            conn,
            _intent(project["id"], 2),
        )
        policy = project_access_service.get_project_policy(conn, project["id"])

    assert applied.changed is True
    assert duplicate == project_access_service.ProjectAccessIntentResult(
        project_id=project["id"], revision=3, outcome="applied"
    )
    assert stale.outcome == "stale"
    assert policy is not None
    assert policy["policy_revision"] == 1
    assert policy["last_applied_control_plane_revision"] == 3
    assert len(policy["bindings"]) == 1


def test_invalid_or_duplicate_bindings_fail_without_replacing_policy(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    valid = _intent(
        project["id"],
        1,
        bindings=[
            {
                "principal_kind": "email",
                "principal_value": "member@example.com",
                "access_role": "editor",
            }
        ],
    )
    duplicate = _intent(project["id"], 2, bindings=[valid["bindings"][0], valid["bindings"][0]])
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(conn, valid)
        rejected = project_access_service.apply_project_access_intent(conn, duplicate)
        policy = project_access_service.get_project_policy(conn, project["id"])

    assert rejected.outcome == "rejected"
    assert rejected.error_code == "duplicate_project_access_principal"
    assert policy is not None
    assert policy["last_applied_control_plane_revision"] == 1
    assert policy["bindings"][0]["access_role"] == "editor"


def test_archived_or_missing_project_intent_is_rejected(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    with engine.begin() as conn:
        projects_service.archive_project(conn, project["id"])
        result = project_access_service.apply_project_access_intent(
            conn,
            _intent(project["id"], 1),
        )
    assert result.outcome == "rejected"
    assert result.error_code == "project_not_found"


def test_archived_project_denies_lower_role_effective_roles(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    viewer = _context("viewer")
    member = _context("member")
    with engine.begin() as conn:
        assert project_access_service.get_effective_project_role(
            conn,
            viewer,
            project["id"],
        ) == "viewer"
        projects_service.archive_project(conn, project["id"])
        assert project_access_service.get_effective_project_role(
            conn,
            viewer,
            project["id"],
        ) is None
        assert project_access_service.can_read_project(
            conn,
            viewer,
            project["id"],
        ) is False
        assert project_access_service.get_effective_project_role(
            conn,
            member,
            project["id"],
        ) == "member"
        assert project_access_service.get_effective_project_role(
            conn,
            instance_owner_context(),
            project["id"],
        ) == "owner"


def test_policy_delete_cascades_bindings(tmp_path) -> None:
    engine, project = _engine_with_project(tmp_path)
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(
            conn,
            _intent(
                project["id"],
                1,
                bindings=[
                    {
                        "principal_kind": "email",
                        "principal_value": "member@example.com",
                        "access_role": "editor",
                    }
                ],
            ),
        )
        conn.execute(
            project_access_policies.delete().where(
                project_access_policies.c.project_id == project["id"]
            )
        )
        remaining = conn.execute(
            project_access_bindings.select().where(
                project_access_bindings.c.project_id == project["id"]
            )
        ).all()
    assert remaining == []


def test_reader_access_digest_names_projects_only_for_roles_that_do_not_read_them_all(tmp_path) -> None:
    """A client compares this digest to notice an access change it missed
    (``docs/plans/local-sync-store.md``, access digest). Every role has its own,
    and a new project is a change only for a role that does not read every one.
    """
    engine, _project = _engine_with_project(tmp_path)
    readers = {"owner": instance_owner_context(), "manager": _context("member"), "viewer": _context("viewer")}
    second = tmp_path / "second"
    second.mkdir()
    with engine.begin() as conn:
        before = {name: project_access_service.reader_access_digest(conn, ctx) for name, ctx in readers.items()}
        projects_service.create_project(conn, str(second), display_name="Project Two")
        after = {name: project_access_service.reader_access_digest(conn, ctx) for name, ctx in readers.items()}

    assert len(set(before.values())) == 3
    assert after["owner"] == before["owner"]
    assert after["manager"] == before["manager"]
    assert after["viewer"] != before["viewer"]
