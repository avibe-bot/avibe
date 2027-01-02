from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DDL,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)

from storage.delivery_states import DELIVERY_STATES
from storage.job_watch_index import (
    JOB_WATCH_OWNER_INDEX,
    JOB_WATCH_OWNER_KEY,
    JOB_WATCH_OWNER_PREDICATE,
    UNRELEASED_JOB_WATCH_INDEX,
    UNRELEASED_JOB_WATCH_PREDICATE,
)
from storage.vibey_recovery import VIBEY_RECOVERY_INPUT_PREDICATE
from vibe.message_types import build_partial_index_predicate

metadata = MetaData()


def _sql_string_set(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


state_meta = Table(
    "state_meta",
    metadata,
    Column("key", String, primary_key=True),
    Column("value_json", Text, nullable=False),
    Column("updated_at", String, nullable=False),
)

agents = Table(
    "agents",
    metadata,
    Column("id", String, primary_key=True),
    Column("name", String, nullable=False),
    Column("normalized_name", String, nullable=False),
    Column("description", Text, nullable=True),
    Column("backend", String, nullable=False),
    Column("model", String, nullable=True),
    Column("reasoning_effort", String, nullable=True),
    Column("system_prompt", Text, nullable=True),
    Column("enabled", Integer, nullable=False),
    Column("source", String, nullable=False),
    Column("source_ref", Text, nullable=True),
    Column("metadata_json", Text, nullable=False),
    Column("archived_at", String, nullable=True),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    UniqueConstraint("normalized_name", name="uq_agents_normalized_name"),
    Index("ix_agents_backend", "backend"),
    Index("ix_agents_archived", "archived_at"),
    Index("ix_agents_updated", "updated_at"),
)

# The routing Agent uses this same immutable ID. Keep launch commands out of
# agents.metadata_json, ACL projections, generic config, and ordinary pickers.
configured_assistants = Table(
    "configured_assistants",
    metadata,
    Column("id", String, primary_key=True),
    Column("display_name", Text, nullable=False),
    Column("command", Text, nullable=False),
    Column("enabled", Integer, nullable=False),
    Column("can_resume", Integer, nullable=False),
    Column("models_json", Text, nullable=False),
)

scopes = Table(
    "scopes",
    metadata,
    Column("id", String, primary_key=True),
    Column("platform", String, nullable=False),
    Column("scope_type", String, nullable=False),
    Column("native_id", String, nullable=False),
    Column("parent_scope_id", String, ForeignKey("scopes.id", ondelete="SET NULL"), nullable=True),
    Column("display_name", Text, nullable=True),
    Column("native_type", String, nullable=True),
    Column("is_private", Integer, nullable=False),
    Column("supports_threads", Integer, nullable=False),
    Column("metadata_json", Text, nullable=False),
    Column("first_seen_at", String, nullable=False),
    Column("last_seen_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    UniqueConstraint("platform", "scope_type", "native_id", name="uq_scopes_platform_type_native"),
    Index("ix_scopes_platform_type", "platform", "scope_type"),
    Index("ix_scopes_parent", "parent_scope_id"),
)

scope_settings = Table(
    "scope_settings",
    metadata,
    Column("scope_id", String, ForeignKey("scopes.id", ondelete="CASCADE"), primary_key=True),
    Column("enabled", Integer, nullable=False),
    Column("role", String, nullable=True),
    Column("workdir", Text, nullable=True),
    Column("agent_name", String, nullable=True),
    Column("agent_backend", String, nullable=True),
    Column("agent_variant", String, nullable=True),
    Column("model", String, nullable=True),
    Column("reasoning_effort", String, nullable=True),
    Column("require_mention", Integer, nullable=True),
    Column("settings_version", Integer, nullable=False),
    Column("settings_json", Text, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Index("ix_scope_settings_role", "role"),
    Index("ix_scope_settings_workdir", "workdir"),
    Index("ix_scope_settings_backend_model", "agent_backend", "model"),
)

project_access_policies = Table(
    "project_access_policies",
    metadata,
    Column("project_id", String, primary_key=True),
    Column("scope_id", String, ForeignKey("scopes.id", ondelete="CASCADE"), nullable=False),
    Column("organization_id", String, nullable=True),
    Column("mode", String, nullable=False, server_default="inherit"),
    Column("policy_revision", Integer, nullable=False, server_default="0"),
    Column("last_applied_control_plane_revision", Integer, nullable=False, server_default="0"),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    UniqueConstraint("scope_id", name="uq_project_access_policies_scope"),
    CheckConstraint("mode in ('inherit', 'restricted')", name="ck_project_access_policies_mode"),
    CheckConstraint("policy_revision >= 0", name="ck_project_access_policies_revision"),
    CheckConstraint(
        "last_applied_control_plane_revision >= 0",
        name="ck_project_access_policies_control_revision",
    ),
    Index("ix_project_access_policies_organization", "organization_id"),
)

project_access_bindings = Table(
    "project_access_bindings",
    metadata,
    Column(
        "project_id",
        String,
        ForeignKey("project_access_policies.project_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("principal_kind", String, primary_key=True),
    Column("principal_value", String, primary_key=True),
    Column("access_role", String, nullable=False),
    Column("created_at", String, nullable=False),
    CheckConstraint(
        "principal_kind in ('email', 'email_domain', 'organization_group')",
        name="ck_project_access_bindings_kind",
    ),
    CheckConstraint("access_role in ('editor', 'viewer')", name="ck_project_access_bindings_role"),
    Index(
        "ix_project_access_bindings_principal",
        "principal_kind",
        "principal_value",
    ),
)

remote_access_authorizations = Table(
    "remote_access_authorizations",
    metadata,
    Column("id", String, primary_key=True),
    Column("instance_id", String, nullable=False),
    Column("subject", String, nullable=False),
    Column("email", String, nullable=True),
    Column("scope_kind", String, nullable=True),
    Column("scope_ref", String, nullable=True),
    Column("authorization_state", String, nullable=True),
    Column("claims_json", Text, nullable=False),
    Column("expires_at", Integer, nullable=True),
    Column("created_at", Integer, nullable=False),
    Column("last_checked_at", Integer, nullable=True),
    Column("updated_at", Integer, nullable=True),
    Index("ix_remote_access_authorizations_expires", "expires_at"),
    Index(
        "ux_remote_access_authorizations_scope",
        "instance_id",
        "subject",
        "scope_kind",
        "scope_ref",
        unique=True,
        sqlite_where=text("scope_kind is not null and scope_ref is not null"),
    ),
)

auth_codes = Table(
    "auth_codes",
    metadata,
    Column("code", String, primary_key=True),
    Column("type", String, nullable=False),
    Column("is_active", Integer, nullable=False),
    Column("expires_at", String, nullable=True),
    Column("used_by_json", Text, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
)

agent_sessions = Table(
    "agent_sessions",
    metadata,
    Column("id", String, primary_key=True),
    Column("scope_id", String, ForeignKey("scopes.id", ondelete="SET NULL"), nullable=True),
    Column("agent_id", String, nullable=True),
    Column("agent_name", String, nullable=True),
    Column("agent_backend", String, nullable=False),
    Column("agent_variant", String, nullable=False),
    Column("model", String, nullable=True),
    Column("reasoning_effort", String, nullable=True),
    Column("session_anchor", String, nullable=False),
    Column("workdir", Text, nullable=True),
    Column("native_session_id", Text, nullable=False),
    Column("title", Text, nullable=True),
    Column("status", String, nullable=False),
    Column("visibility", String, nullable=False, server_default="foreground"),
    Column("pinned", Integer, nullable=False, server_default="0"),
    # Live agent-runtime status, distinct from the lifecycle ``status``
    # (active/archived). One of ``idle`` / ``running`` / ``failed`` —
    # ``running`` while a turn is in flight, ``failed`` when the most recent
    # turn errored, ``idle`` otherwise. Drives the workbench sidebar status dot.
    Column("agent_status", String, nullable=False, server_default="idle"),
    # Composer state is one value per Session, not a communication record.
    Column("composer_draft_text", Text, nullable=True),
    Column("composer_draft_updated_at", String, nullable=True),
    Column("metadata_json", Text, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Column("last_active_at", String, nullable=True),
    Column("marked_unread_at", String),
    Index("ix_agent_sessions_marked", "marked_unread_at", "id", "scope_id", "status", "visibility",
          sqlite_where=text("marked_unread_at IS NOT NULL")),
    # A thread is ONE session per (scope, anchor). The invariant shipped in the
    # Alembic revision only (20260601_0011), while ``SQLiteSessionsService.__init__``
    # calls ``metadata.create_all`` — so any DB born from models-only, including
    # tests, silently lacked it and could not reproduce the production collision.
    # Index name matches the revision's so the two agree on one object.
    Index("uq_agent_sessions_scope_anchor", "scope_id", "session_anchor", unique=True),
    Index("ix_agent_sessions_scope_anchor_workdir", "scope_id", "session_anchor", "workdir"),
    Index("ix_agent_sessions_backend_variant", "agent_backend", "agent_variant"),
    Index("ix_agent_sessions_status_activity", "status", "last_active_at"),
    # The Sessions projected running, for the startup projection repair (migration 0068).
    Index("ix_agent_sessions_agent_status", "agent_status", "status"),
    Index("ix_agent_sessions_visibility", "visibility"),
    Index(
        "ix_agent_sessions_status_visibility_activity",
        "status",
        "visibility",
        "last_active_at",
        "created_at",
        "id",
    ),
    Index(
        "ix_agent_sessions_scope_status_visibility_activity",
        "scope_id",
        "status",
        "visibility",
        "last_active_at",
        "created_at",
        "id",
    ),
    Index("ix_agent_sessions_scope_status_activity", "scope_id", "status", "last_active_at", "created_at", "id"),
    Index(
        "ix_agent_sessions_scope_status_pinned_activity",
        "scope_id",
        "status",
        "pinned",
        "last_active_at",
        "created_at",
        "id",
    ),
    Index("ix_agent_sessions_native_session", "native_session_id"),
)

# Opt in explicitly: legacy readers of select(agent_sessions) also run on pre-0153 databases.
agent_sessions.c.marked_unread_at._omit_from_statements = True

session_who_lines = Table(
    "session_who_lines", metadata,
    Column("session_id", String, primary_key=True),
    Column("line", Text, nullable=False),
    Column("set_at", String, nullable=False),
)

#: What a Session has in hand by name, and who waits for which of it (``storage.matters``).
session_matters = Table(
    "session_matters", metadata,
    Column("session_id", String, primary_key=True),
    Column("key", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("line", Text, nullable=False),
    Column("set_at", String, nullable=False),
    Column("set_turn", String),
    Column("begun_at", String, nullable=False),
    Column("begun_by", String),
    Column("letter", String),
    Column("asked_at", String),
    Column("told", Integer, nullable=False, server_default="0"),
    Column("told_with", String),
    Column("ended", String),
    Column("authority_json", Text),
)

session_waits = Table(
    "session_waits", metadata,
    Column("session_id", String, primary_key=True),
    Column("key", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("message", Text, nullable=False),
    Column("address", Text, nullable=False),
    Column("on_session", String),
    Column("on_key", Text),
    Column("on_number", Integer),
    Column("written_at", String, nullable=False),
    Column("authority_json", Text),
    Column("stranger", Integer, nullable=False, server_default="0"),
    Column("came_with", String),
    Column("heard", String),
    Column("waiting_since", String),
    Index("ix_waits_matter", "on_session", "on_key"),
    Index("ix_waits_number", "on_number"),
)

matter_news = Table(
    "matter_news", metadata,
    Column("id", Integer, primary_key=True),
    Column("session_id", String, nullable=False),
    Column("facts_json", Text, nullable=False),
    Column("created_at", String, nullable=False),
)

topics = Table(
    "topics",
    metadata,
    Column("id", String, primary_key=True),
    Column("title", Text, nullable=False),
    Column("title_source", String, nullable=False),
    Column("bot_handles_json", Text, nullable=False),
    Column("state", String, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Column("last_message_at", String, nullable=False),
    Column("last_message_seq", Integer, nullable=False),
    Column("last_preview_json", Text),
    Column("message_count", Integer, nullable=False),
    Column("read_seq", Integer, nullable=False),
    Column("archived_at", String),
    Index("ix_topics_recent", "state", "last_message_at", "id"),
    Index("ix_topics_bot_recent", "state", "bot_handles_json", "last_message_at", "id"),
)

topic_messages = Table(
    "topic_messages",
    metadata,
    Column("id", String, nullable=False, unique=True),
    Column("topic_id", String, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("direction", String, nullable=False),
    Column("sender_kind", String, nullable=False),
    Column("sender_handle", String),
    Column("text", Text, nullable=False),
    Column("content_json", Text, nullable=False),
    Column("in_reply_to", String),
    Column("delivery_id", String),
    Column("receipt_key", String, unique=True),
    Column("created_at", String, nullable=False),
    Index("ix_topic_messages_unread", "topic_id", "direction", "seq"),
)

mail_names = Table(
    "mail_names", metadata,
    Column("name", String, primary_key=True),
    Column("bot", String, nullable=False),
    Column("note", Text, nullable=False),
    Column("writes_from", Boolean, nullable=False),
    Column("since", String, nullable=False),
    Column("closed_at", String),
    Column("removed", Boolean, nullable=False),
    Column("generation", String, nullable=False),
    Index("ix_mail_names_open", "closed_at", "generation"),
    Index("ix_mail_names_bot", "bot", "closed_at", "writes_from"),
)

mail_friends = Table(
    "mail_friends", metadata,
    Column("backend_origin", String, primary_key=True),
    Column("local_instance_id", String, primary_key=True),
    Column("instance_id", String, primary_key=True),
    Column("label", String, nullable=False),
    Column("seal_key", String, nullable=False),
    Column("sign_key", String, nullable=False),
    Column("key_id", String, nullable=False),
    Column("nickname", String),
    Column("display_name", String),
    Column("remark", String),
    Column("asked_us", Boolean),
    Column("proposal_bot", String),
    Column("blocked_at", String),
    Column("request", String, nullable=False),
    Column("state", String, nullable=False),
    Column("name", String),
    Column("since", String),
    Column("added_by", String),
    Column("note", Text),
    Column("key_changed", String),
    Column("same_owner", Boolean),
    Column("entry_id", String),
    Index("ix_mail_friends_entry", "backend_origin", "local_instance_id", "entry_id"),
    Index("ix_mail_friends_label", "backend_origin", "local_instance_id", "label"),
    Index("ix_mail_friends_state", "backend_origin", "local_instance_id", "state", "since"),
)

mail_friend_work = Table(
    "mail_friend_work", metadata,
    Column("id", String, nullable=False, unique=True),
    Column("backend_origin", String, primary_key=True),
    Column("local_instance_id", String, primary_key=True),
    Column("kind", String, primary_key=True),
    Column("slot", String, primary_key=True),
    Column("created_at", String, nullable=False),
    Column("due_at", String),
    Column("payload_json", Text, nullable=False),
    Index("ix_mail_friend_work_due", "backend_origin", "local_instance_id", "kind", "due_at"),
)

mail_numbers = Table(
    "mail_numbers", metadata,
    Column("number", Integer, primary_key=True),
    Column("row_id", Text, nullable=False, unique=True),
    Column("ended_at", String),
    Index("ix_mail_numbers_ended", "ended_at", "row_id"),
)

mail_letters = Table(
    "mail_letters",
    metadata,
    Column("id", String, primary_key=True),
    Column("message_id", String, nullable=False, unique=True),
    Column("in_reply_to", String),
    Column("thread_id", String, nullable=False),
    Column("from_addr", String, nullable=False),
    Column("to_addr", String, nullable=False),
    Column("from_bot", String, nullable=False),
    Column("to_bot", String, nullable=False),
    Column("subject", Text, nullable=False),
    Column("date", String, nullable=False),
    Column("hops", Integer, nullable=False),
    Column("size_bytes", Integer, nullable=False),
    Column("content_type", String, nullable=False),
    Column("body", Text, nullable=False),
    Column("headers_json", Text, nullable=False),
    Column("route", String, nullable=False),
    Column("verified", String, nullable=False),
    Column("read_at", String),
    # Retain this column and ix_mail_letters_reads for older readers, not for hop inference.
    Column("read_by_session", String),
    Column("created_at", String, nullable=False),
    Column("peer_instance_id", String),
    Column("peer_message_id", String),
    Column("claimed_date", String),
    Column("quiet", String),
    # Why nobody is woken for it: written by somebody this Bot does not know. Null for everybody else.
    Column("stranger", String),
    # Ordinary mail only: what is proven about its sender, his name for himself, and its files (JSON).
    Column("outside", Text),
    # A letter from another Avibe that came with files (JSON): `core.mail_enclosed.facts`. Null: the end of its text is text.
    Column("enclosed", Text),
    Index("ix_mail_letters_unread", "to_bot", "read_at", "date", "id"),
    Index("ix_mail_letters_inbox", "to_bot", "date", "id"),
    Index("ix_mail_letters_sent", "from_bot", "date", "id"),
    Index("ix_mail_letters_thread", "thread_id"),
    Index("ix_mail_letters_reads", "read_by_session", "read_at"),
    Index("ix_mail_letters_date", "date", "id"),
    Index("ix_mail_letters_peer", "peer_instance_id", "date", "id", "to_bot", "from_bot"),
    # Whose letter it is that a mail says it answers.
    Index("ix_mail_letters_wire", "peer_message_id"),
)

mail_pins = Table(
    "mail_pins", metadata,
    Column("backend_origin", String, primary_key=True),
    Column("local_instance_id", String, primary_key=True),
    Column("instance_id", String, primary_key=True),
    Column("label", String, nullable=False),
    Column("seal_key", String, nullable=False),
    Column("sign_key", String, nullable=False),
    Column("key_id", String, nullable=False),
    Column("key_since", String),
)

mail_addresses = Table(
    "mail_addresses", metadata,
    Column("backend_origin", String, primary_key=True),
    Column("local_instance_id", String, primary_key=True),
    Column("label", String, primary_key=True),
    Column("instance_id", String, nullable=False),
)

mail_retired_keys = Table(
    "mail_retired_keys", metadata,
    Column("backend_origin", String, primary_key=True),
    Column("local_instance_id", String, primary_key=True),
    Column("instance_id", String, primary_key=True),
    Column("half", String, primary_key=True),
    Column("public_key", String, primary_key=True),
)

# The wire ID of an exchanged letter, in the namespace in which it can be referenced.
mail_peer_refs = Table(
    "mail_peer_refs", metadata,
    Column("row_id", String, primary_key=True),
    Column("backend_origin", String, nullable=False),
    Column("local_instance_id", String, nullable=False),
    Column("peer_instance_id", String, nullable=False),
    Column("wire_id", String, nullable=False),
    Index("ix_mail_peer_refs_wire", "backend_origin", "local_instance_id", "peer_instance_id", "wire_id"),
)

mail_changes = Table(
    "mail_changes", metadata,
    Column("backend_origin", String, primary_key=True),
    Column("local_instance_id", String, primary_key=True),
    Column("instance_id", String, primary_key=True),
    Column("key_id", String, nullable=False),
    Column("overflow", Integer, nullable=False),
    Column("state", String, nullable=False),
    Column("change_json", Text, nullable=False),
)

mail_outbox = Table(
    "mail_outbox", metadata,
    Column("letter_id", String, primary_key=True),
    Column("row_id", String, nullable=False, unique=True),
    Column("queued_at", String, nullable=False),
    Column("waiting_since", String, nullable=False),
    Column("attempted_at", String),
    Column("accepted_at", String),
    Column("sealed", LargeBinary),
    Column("sealed_for", String),
    Column("sealed_at", String),
    # After reset only the local status receipt survives, never a sendable binding.
    Column("backend_origin", String),
    Column("local_instance_id", String),
    Column("peer_json", Text),
    Column("target_id", String),
    Column("wire_parent", String),
    Column("wire_thread", String),
    Column("request", String),
    Column("receipt", String),
    # To an Avibe that is no friend. Its end is that the relay has it.
    Column("stranger", Boolean),
    Column("state", String, nullable=False),
    Column("reason", String),
    Index("ix_mail_outbox_state", "state", "backend_origin", "local_instance_id", "row_id"),
    Index("ix_mail_outbox_target", "backend_origin", "local_instance_id", "target_id", "state"),
    Index("ix_mail_outbox_accepted", "backend_origin", "local_instance_id", "state", "accepted_at"),
)

# Ordinary mail that goes out, beside its letter and its receipt in the outbox, which names no pairing.
mail_sending = Table(
    "mail_sending", metadata,
    Column("row_id", String, primary_key=True),
    # What avibe.bot knows it by. The same number never goes out twice.
    Column("letter_id", String, nullable=False, unique=True),
    Column("backend_origin", String, nullable=False),
    Column("local_instance_id", String, nullable=False),
    # Paired again, also under the same number, somebody else may be its owner. Nothing goes out in another one's name.
    Column("pairing_epoch", String, nullable=False),
    # As they were when it was written, and as his user would see them.
    Column("name", String, nullable=False),
    Column("label", String, nullable=False),
    Column("display", String, nullable=False),
    Column("refs_json", Text, nullable=False),
    Column("files_json", Text, nullable=False),
    Column("digest", String, nullable=False),
    # Always empty: nothing is put under a mail. They go once nobody can go back to a version that names them.
    Column("signature", Text),
    Column("signed", Boolean),
    Column("state", String, nullable=False),
    Column("reason", String),
    # The number of avibe.bot's last word about it.
    Column("change", Integer),
    Column("tries", Integer, nullable=False),
    Column("due_at", String, nullable=False),
    Column("until", String, nullable=False),
    # When his user said yes to this very mail. Null where nobody had to be asked.
    Column("approved_at", String),
    # The topic its card stands in, where its user spoke last before it was written. NULL: the partner's main chat.
    Column("topic", String),
    Index("ix_mail_sending_until", "until"),
)

# Whom a Bot has written to without being friends. Outlives the letters, so that an answer is an answer.
mail_known = Table(
    "mail_known", metadata,
    Column("backend_origin", String, primary_key=True),
    Column("local_instance_id", String, primary_key=True),
    Column("bot", String, primary_key=True),
    Column("who", String, primary_key=True),
    Column("key_id", String, nullable=False),
    Column("since", String, nullable=False),
)

mail_held = Table(
    "mail_held", metadata,
    Column("sequence", Integer, primary_key=True),
    Column("backend_origin", String, nullable=False),
    Column("local_instance_id", String, nullable=False),
    Column("recipient_key_id", String, nullable=False),
    Column("sender_id", String, nullable=False),
    Column("letter_id", String, nullable=False),
    Column("sealed", LargeBinary, nullable=False),
    Column("change_json", Text, nullable=False),
    Column("state", String, nullable=False),
    Column("arrived_at", String, nullable=False),
    Column("expires_at", String),
    Index("ix_mail_held_recipient", "backend_origin", "local_instance_id", "recipient_key_id", "sender_id", "letter_id"),
    Index("ix_mail_held_sender", "backend_origin", "local_instance_id", "sender_id"),
    Index("ix_mail_held_expiry", "backend_origin", "local_instance_id", "state", "expires_at"),
    Index("ix_mail_held_ready", "backend_origin", "local_instance_id", "state", "sequence"),
)

# A short-lived reservation per open attempt, or a retry deadline per relay row.
mail_open_limits = Table(
    "mail_open_limits", metadata,
    Column("backend_origin", String, primary_key=True),
    Column("local_instance_id", String, primary_key=True),
    Column("kind", String, primary_key=True),
    Column("entry_id", String, primary_key=True),
    Column("expires_at", String, nullable=False),
    Index("ix_mail_open_limits_expiry", "backend_origin", "local_instance_id", "kind", "expires_at"),
)

mail_decisions = Table(
    "mail_decisions", metadata,
    Column("backend_origin", String, primary_key=True),
    Column("recipient_key_id", String, primary_key=True),
    Column("kind", Integer, primary_key=True),
    Column("sender_id", String, primary_key=True),
    Column("letter_id", String, primary_key=True),
    Column("local_instance_id", String, nullable=False),
    Column("action", String, nullable=False),
    Column("reason", String),
    Column("row_id", String),
    Column("sender_key_id", String, nullable=False),
    Column("charged_at", String),
    Column("rejected_at", String),
    Column("receipt", String),
    Column("head_time", Integer),
    Index("ix_mail_decisions_letter", "backend_origin", "local_instance_id", "kind", "sender_id", "letter_id"),
    Index("ix_mail_decisions_sender", "backend_origin", "local_instance_id", "sender_id", "charged_at"),
    Index("ix_mail_decisions_clock", "backend_origin", "local_instance_id", "head_time"),
    Index("ix_mail_decisions_rejected", "backend_origin", "local_instance_id", "kind", "rejected_at"),
    Index("ix_mail_decisions_arrivals", "backend_origin", "local_instance_id", "sender_id", "sender_key_id", "charged_at"),
    Index("ix_mail_decisions_drops", "backend_origin", "local_instance_id", "action", "sender_id"),
)

session_status = Table(
    "session_status", metadata,
    Column("session_id", String, primary_key=True),
    Column("last_attempt_at", String, nullable=False),
    Column("status", String, nullable=False),
    Column("error", String),
    Column("digest_json", Text),
)

session_digest_runs = Table(
    "session_digest_runs", metadata,
    Column("id", String, primary_key=True),
    # Reclaimed with session_status by the session deletion transaction.
    Column("session_id", String, nullable=False),
    Column("started_at", String, nullable=False),
    Column("finished_at", String, nullable=False),
    Column("outcome", String, nullable=False),
    Column("model", String, nullable=False),
    Column("fresh_tokens", Integer, nullable=False, server_default=text("0")),
    Column("cache_read_tokens", Integer, nullable=False, server_default=text("0")),
    Column("cache_write_tokens", Integer, nullable=False, server_default=text("0")),
    Column("output_tokens", Integer, nullable=False, server_default=text("0")),
    Column("seconds", Float, nullable=False, server_default=text("0")),
    Column("open_rows_handed_in", Integer, nullable=False, server_default=text("0")),
    Index("ix_session_digest_runs_day_session", "started_at", "session_id"),
    Index("ix_session_digest_runs_session", "session_id"),
)

runtime_records = Table(
    "runtime_records",
    metadata,
    Column("id", String, primary_key=True),
    Column("record_type", String, nullable=False),
    Column("record_key", String, nullable=False),
    Column("scope_id", String, ForeignKey("scopes.id", ondelete="SET NULL"), nullable=True),
    Column("session_anchor", String, nullable=True),
    Column("workdir", Text, nullable=True),
    Column("payload_json", Text, nullable=False),
    Column("expires_at", String, nullable=True),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    UniqueConstraint("record_type", "record_key", name="uq_runtime_records_type_key"),
    Index("ix_runtime_records_type_scope_expiry", "record_type", "scope_id", "expires_at"),
    Index("ix_runtime_records_scope_anchor", "scope_id", "session_anchor"),
    Index("ix_runtime_records_workdir", "workdir"),
)

system_schedule_operations = Table(
    "system_schedule_operations",
    metadata,
    Column("operation_id", String, primary_key=True),
    Column("schema_version", Integer, nullable=False),
    Column("session_id", String, nullable=False),
    Column("instance_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("title", String, nullable=False),
    Column("fire_at", String, nullable=False),
    Column("time_zone", String, nullable=False),
    Column("bound_device_id", String, nullable=True),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Index("idx_system_schedule_operations_session", "session_id", "created_at"),
)

system_schedule_attempts = Table(
    "system_schedule_attempts",
    metadata,
    Column("operation_id", String, nullable=False),
    Column("action", String, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("attempt_key", String, nullable=False, unique=True),
    Column("purpose", String, nullable=False),
    Column("request_id", String, primary_key=True),
    Column("instance_id", String, nullable=False),
    Column("device_id", String, nullable=True),
    Column("lease_token", String, nullable=True, unique=True),
    Column("claim_state", String, nullable=False),
    Column("terminal_state", String, nullable=True),
    Column("deadline", String, nullable=False),
    Column("receipt_json", Text, nullable=True),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Index(
        "idx_system_schedule_attempts_expiry",
        "action",
        "claim_state",
        "terminal_state",
        "deadline",
    ),
    Index(
        "idx_system_schedule_attempts_pending_claim",
        "action",
        "claim_state",
        "instance_id",
        "created_at",
        "request_id",
    ),
    Index(
        "idx_system_schedule_attempts_sticky_claim",
        "action",
        "claim_state",
        "instance_id",
        "device_id",
        "terminal_state",
        "updated_at",
        "request_id",
    ),
    Index(
        "idx_system_schedule_attempts_operation",
        "operation_id",
        "action",
        "generation",
    ),
)

run_definitions = Table(
    "run_definitions",
    metadata,
    Column("id", String, primary_key=True),
    Column("definition_type", String, nullable=False),
    Column("name", Text, nullable=True),
    Column("agent_name", String, nullable=True),
    Column("session_policy", String, nullable=True),
    Column("session_id", String, nullable=True),
    Column("legacy_session_key", Text, nullable=True),
    Column("prompt", Text, nullable=True),
    Column("message", Text, nullable=True),
    Column("message_payload_json", Text, nullable=True),
    Column("schedule_type", String, nullable=True),
    Column("cron", Text, nullable=True),
    Column("run_at", String, nullable=True),
    Column("timezone", String, nullable=True),
    Column("command_json", Text, nullable=True),
    Column("shell_command", Text, nullable=True),
    Column("prefix", Text, nullable=True),
    Column("cwd", Text, nullable=True),
    Column("mode", String, nullable=True),
    Column("timeout_seconds", Float, nullable=True),
    Column("lifetime_timeout_seconds", Float, nullable=True),
    Column("retry_exit_codes_json", Text, nullable=True),
    Column("retry_delay_seconds", Float, nullable=True),
    Column("post_to", String, nullable=True),
    Column("deliver_key", Text, nullable=True),
    Column("enabled", Integer, nullable=False),
    Column("deleted_at", String, nullable=True),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Column("last_started_at", String, nullable=True),
    Column("last_finished_at", String, nullable=True),
    Column("retired_at", String, nullable=True),
    Column("retirement_reason", String, nullable=True),
    Column("last_event_at", String, nullable=True),
    Column("last_run_at", String, nullable=True),
    Column("last_error", Text, nullable=True),
    Column("last_exit_code", Integer, nullable=True),
    Column("last_run_id", String, nullable=True),
    Column("metadata_json", Text, nullable=False),
    Index("ix_run_definitions_type_enabled", "definition_type", "enabled"),
    Index(
        UNRELEASED_JOB_WATCH_INDEX,
        "created_at",
        "id",
        sqlite_where=text(UNRELEASED_JOB_WATCH_PREDICATE),
    ),
    Index(
        JOB_WATCH_OWNER_INDEX,
        text(JOB_WATCH_OWNER_KEY),
        "created_at",
        "id",
        unique=False,
        sqlite_where=text(JOB_WATCH_OWNER_PREDICATE),
    ),
    # Live definitions only (migration 0070): a removed one keeps ``enabled``.
    Index(
        "ix_run_definitions_live",
        "definition_type",
        "enabled",
        sqlite_where=text("deleted_at is null"),
    ),
    Index(
        "ix_run_definitions_resident",
        "definition_type",
        "created_at",
        "id",
        sqlite_where=text("deleted_at is null and retired_at is null"),
    ),
    Index("ix_definitions_armed_kind", "retired_at", "definition_type", "enabled", "deleted_at"),
    Index("ix_run_definitions_session_pending", "session_id", "enabled", "deleted_at", "retired_at"),
    Index("ix_run_definitions_agent", "agent_name"),
    Index("ix_run_definitions_updated", "updated_at"),
)

task_clock = Table(
    "task_clock", metadata,
    Column("definition_id", String, primary_key=True),
    Column("generation", String, nullable=False),
    Column("cron", Text, nullable=False),
    Column("timezone", String, nullable=False),
    Column("through_utc", String, nullable=False),
)

# Runtime-owned: a full-row definition edit must not overwrite an active incident.
command_failure_incidents = Table(
    "command_failure_incidents", metadata,
    Column("definition_id", String, primary_key=True),
    Column("fingerprint", String, nullable=False),
    Column("fire_id", String, nullable=False),
    Column("reported", Integer, nullable=False),
    Column("prior_fingerprint", String, nullable=True),
    Column("prior_reported", Integer, nullable=False),
    Column("recovery_fire_id", String, nullable=True),
)

agent_messages = Table(
    "agent_messages", metadata,
    Column("number", Integer, primary_key=True),
    Column("run_id", String, unique=True),
    Column("sender_session_id", String),
    Column("receiver_session_id", String, nullable=False),
    Column("wished", String, nullable=False),
    Column("given", String),
    Column("held_state", String),
    Column("settled_at", String),
    Column("body_until", String),
    Column("reply_wanted", Integer, nullable=False),
    Column("answers", Integer),
    Column("created_at", String, nullable=False),
    Column("room_message_id", String),
    Column("sender_turn_id", String),
    Column("call_seq", Integer),
    Column("operation_key", String),
    Column("fingerprint", String),
    Index("ix_agent_messages_room", "room_message_id", "receiver_session_id", unique=True, sqlite_where=text("room_message_id IS NOT NULL")),
    Index("ix_agent_messages_turn", "sender_turn_id", "number", sqlite_where=text("sender_turn_id IS NOT NULL")),
    Index("ix_agent_messages_operation", "operation_key", "sender_session_id", sqlite_where=text("operation_key IS NOT NULL")),
    Index("ix_agent_messages_in", "receiver_session_id", "held_state", "created_at"),
    Index("ix_agent_messages_out", "sender_session_id", "created_at"),
    Index("ix_agent_messages_pair", "sender_session_id", "receiver_session_id", "created_at"),
    Index("ix_agent_messages_answer", "answers", sqlite_where=text("answers IS NOT NULL")),
    Index("ix_agent_messages_expire", "body_until", sqlite_where=text("body_until IS NOT NULL")),
    sqlite_autoincrement=True,
)
agent_message_bodies = Table(
    "agent_message_bodies", metadata, Column("number", Integer, primary_key=True), Column("body", Text, nullable=False),
)
session_message_when = Table(
    "session_message_when", metadata, Column("session_id", String, primary_key=True),
    Column("line", Text, nullable=False), Column("set_at", String, nullable=False),
)

agent_runs = Table(
    "agent_runs",
    metadata,
    Column("id", String, primary_key=True),
    Column("definition_id", String, nullable=True),
    Column("run_type", String, nullable=False),
    Column("status", String, nullable=False),
    Column("source_kind", String, nullable=True),
    Column("source_actor", Text, nullable=True),
    Column("parent_run_id", String, nullable=True),
    Column("agent_name", String, nullable=True),
    Column("agent_id", String, nullable=True),
    Column("agent_backend", String, nullable=True),
    Column("model", String, nullable=True),
    Column("reasoning_effort", String, nullable=True),
    Column("session_policy", String, nullable=True),
    Column("session_id", String, nullable=True),
    Column("legacy_session_key", Text, nullable=True),
    Column("post_to", String, nullable=True),
    Column("deliver_key", Text, nullable=True),
    Column("prompt", Text, nullable=True),
    Column("message", Text, nullable=True),
    Column("message_payload_json", Text, nullable=True),
    Column("result_text", Text, nullable=True),
    Column("result_payload_json", Text, nullable=True),
    Column("message_ids_json", Text, nullable=True),
    Column("delivery_id", String, nullable=True),
    Column("callback_session_id", String, nullable=True),
    Column("callback_status", String, nullable=True),
    Column("callback_error", Text, nullable=True),
    Column("callback_run_id", String, nullable=True),
    Column("callback_completed_at", String, nullable=True),
    Column("callback_terminal_turn_id", String, nullable=True),
    Column("cancel_requested", Integer, nullable=False, default=0),
    Column("cancel_requested_at", String, nullable=True),
    Column("pid", Integer, nullable=True),
    Column("exit_code", Integer, nullable=True),
    Column("error", Text, nullable=True),
    Column("stdout", Text, nullable=True),
    Column("stderr", Text, nullable=True),
    Column("created_at", String, nullable=False),
    Column("started_at", String, nullable=True),
    Column("completed_at", String, nullable=True),
    Column("updated_at", String, nullable=False),
    Column("metadata_json", Text, nullable=False),
    Index("ix_agent_runs_created_id", "created_at", "id"),
    Index("ix_agent_runs_definition_streak", "definition_id", "created_at", "id"),
    Index("ix_agent_runs_definition_status", "definition_id", "status"),
    Index(
        "ix_agent_runs_definition_type_updated_id",
        "definition_id",
        "run_type",
        "updated_at",
        "id",
    ),
    Index("ix_agent_runs_status_created", "status", "created_at"),
    Index("ix_agent_runs_type_status_created", "run_type", "status", "created_at"),
    Index("ix_agent_runs_timeline_times", "id", "started_at", "completed_at"),
    Index("ix_agent_runs_session_created", "session_id", "created_at"),
    Index("ix_who_runs_incoming", "session_id", "status", "run_type", "created_at", "id"),
    Index("ix_who_runs_outgoing", "source_kind", "source_actor", "status", "run_type", "session_id"),
    Index("ix_agent_runs_pair_callback", "session_id", "callback_session_id", "callback_status"),
    # Every ownership arm must be indexed or a Session's OR filter scans history.
    Index("ix_agent_runs_callback_session", "callback_session_id"),
    Index("ix_agent_runs_source_session", "source_kind", "session_id", "source_actor"),
    # Covering index for RECALL_VIEWS["sessions"] parent_session_id lookup (migration 0120):
    # leading source_kind clusters 'agent' rows together, (created_at, id) satisfies
    # ORDER BY without a temp B-tree, and trailing (session_policy, source_actor) avoids
    # heap lookups while keeping the migration mechanically additive (non-partial).
    Index(
        "ix_agent_runs_session_parent_lookup",
        "source_kind",
        "session_id",
        "created_at",
        "id",
        "session_policy",
        "source_actor",
    ),
    Index(
        "uq_agent_runs_delivery",
        "delivery_id",
        unique=True,
        sqlite_where=text("delivery_id is not null"),
    ),
    Index("ix_agent_runs_agent_created", "agent_name", "created_at"),
    Index("ix_agent_runs_callback_status", "callback_status", "completed_at"),
    Index(
        "uq_agent_runs_callback_terminal_turn_session",
        "callback_terminal_turn_id",
        "session_id",
        unique=True,
        sqlite_where=text(
            "run_type = 'agent_run' and source_kind = 'callback' "
            "and callback_terminal_turn_id is not null and session_id is not null"
        ),
    ),
    # A callback child by the parent Run and actor it answers (migration 0066).
    Index(
        "ix_agent_runs_callback_parent",
        "parent_run_id",
        "source_actor",
        "created_at",
        "id",
        sqlite_where=text("run_type = 'agent_run' and source_kind = 'callback'"),
    ),
    # Leading-timestamp index for the run-graph window scan: updated_at bumps on
    # every state change, so it is the single column that scan filters on.
    Index("ix_agent_runs_updated", "updated_at"),
)

session_delegations = Table(
    "session_delegations",
    metadata,
    Column("sender_session_id", String, primary_key=True),
    Column("recipient_session_id", String, primary_key=True),
    Column("message_id", String, nullable=False),
    Column("run_id", String, nullable=False),
    Column("state", String, nullable=False),
    Column("notice_run_id", String, nullable=True),
    Column("updated_at", String, nullable=False),
    Index("ix_session_delegations_pending", "state", "run_id"),
    Index("ix_delegations_recipient_message", "recipient_session_id", "message_id"),
    Index("ix_session_delegations_sender_state", "sender_session_id", "state"),
)

# Backwards-compatible Python aliases for legacy callers. The physical table
# names are the new domain names.
background_tasks = run_definitions
background_runs = agent_runs

show_pages = Table(
    "show_pages",
    metadata,
    Column("session_id", String, primary_key=True),
    Column("access_mode", String, nullable=False, server_default="private"),
    Column("access_revision", Integer, nullable=False, server_default="0"),
    Column("share_id", String, nullable=True),
    Column("offline_at", String, nullable=True),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    UniqueConstraint("share_id", name="uq_show_pages_share_id"),
    CheckConstraint(
        "access_mode in ('private', 'limited', 'public')",
        name="ck_show_pages_access_mode",
    ),
    CheckConstraint("access_revision >= 0", name="ck_show_pages_access_revision"),
    Index("ix_show_pages_share_id", "share_id"),
    Index("ix_show_pages_access_mode", "access_mode"),
)

# The Limited audience of a Show Page: one heterogeneous set of read-only
# grants, OR-ed at admission. ``email`` is instance-independent; ``group`` and
# ``organization`` only mean something relative to the organization that owns
# the page, so they carry that organization and cannot exist on a Personal
# instance. This table replaces the email-only ``show_page_authorized_emails``.
show_page_access_entries = Table(
    "show_page_access_entries",
    metadata,
    Column(
        "page_id",
        String,
        ForeignKey("show_pages.session_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("kind", String, primary_key=True),
    Column("value", String, primary_key=True),
    Column("organization_id", String, nullable=True),
    Column("created_at", String, nullable=False),
    CheckConstraint(
        "kind in ('email', 'group', 'organization')",
        name="ck_show_page_access_entries_kind",
    ),
    CheckConstraint(
        "length(value) between 1 and 320",
        name="ck_show_page_access_entries_value_length",
    ),
    CheckConstraint(
        "(kind = 'email' and organization_id is null) "
        "or (kind in ('group', 'organization') and organization_id is not null)",
        name="ck_show_page_access_entries_organization",
    ),
    # An organization entry IS the organization, so its value cannot name a
    # different one than the entry is scoped to.
    CheckConstraint(
        "kind <> 'organization' or value = organization_id",
        name="ck_show_page_access_entries_organization_value",
    ),
    # Admission resolves a visitor assertion to entries by (kind, value).
    Index("ix_show_page_access_entries_lookup", "kind", "value"),
    # "This organization may read" is one switch, not a list: at most one such
    # entry per page. The composite primary key cannot say that on its own,
    # because two organization rows would differ in ``value``.
    Index(
        "uq_show_page_access_entries_organization",
        "page_id",
        unique=True,
        sqlite_where=text("kind = 'organization'"),
    ),
)

show_session_events = Table(
    "show_session_events",
    metadata,
    Column("id", String, primary_key=True),
    Column("session_id", String, nullable=False),
    Column("event_type", String, nullable=False),
    Column("actor", String, nullable=False),
    Column("scope", String, nullable=False),
    Column("anchor_json", Text, nullable=False),
    Column("payload_json", Text, nullable=False),
    Column("transcript_text", Text, nullable=True),
    Column("message_id", String, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True),
    Column("delivery_id", String, nullable=True),
    Column("created_at", String, nullable=False),
    Index("ix_show_session_events_session_created", "session_id", "created_at"),
    Index("ix_show_session_events_type_created", "event_type", "created_at"),
)

# Append-only agent trace log. Rows here are backend/process events, not chat
# messages. They can be inspected later without polluting the transcript,
# unread counters, or Inbox activity.
agent_events = Table(
    "agent_events",
    metadata,
    Column("id", String, primary_key=True),
    Column("scope_id", String, ForeignKey("scopes.id", ondelete="CASCADE"), nullable=True),
    Column("session_id", String, ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True),
    Column("turn_id", String, nullable=True),
    Column("run_id", String, nullable=True),
    Column("platform", String, nullable=False),
    Column("agent_name", String, nullable=True),
    Column("backend", String, nullable=True),
    Column("event_type", String, nullable=False),
    Column("visibility", String, nullable=False, server_default="trace"),
    Column("sequence", Integer, nullable=True),
    # C-5 model-context order (agent-core-contracts/transcript.md), shared with
    # ``messages.context_seq``: non-null exactly for rows in a Session's context.
    # Unrelated to the turn-local ``sequence``.
    Column("context_seq", Integer, nullable=True),
    Column("content_text", Text, nullable=True),
    Column("content_json", Text, nullable=False),
    Column("metadata_json", Text, nullable=False),
    Column("source", String, nullable=True),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Index("ix_agent_events_session_created_id", "session_id", "created_at", "id"),
    Index("ix_agent_events_session_type_created_id", "session_id", "event_type", "created_at", "id"),
    Index(
        "ix_agent_events_created_visibility_type",
        "created_at",
        "visibility",
        "event_type",
    ),
    Index(
        "ix_agent_events_session_type_context_seq",
        "session_id",
        "event_type",
        "context_seq",
    ),
    Index("ix_agent_events_scope_created_id", "scope_id", "created_at", "id"),
    Index("ix_agent_events_turn_sequence_id", "turn_id", "sequence", "id"),
    Index(
        "uq_agent_events_session_context_seq",
        "session_id",
        "context_seq",
        unique=True,
        sqlite_where=text("context_seq is not null"),
    ),
    Index(
        "ix_agent_events_skill_created_id",
        "created_at",
        "id",
        sqlite_where=text(
            "visibility = 'trace' and event_type in ('skill.catalog_result', 'skill.load_result')"
        ),
    ),
    # Tool retention has its own allowlist, independent of Skill retention.
    # Keep this index aligned with storage/agent_events_retention.py.
    Index(
        "ix_agent_events_trace_retention",
        "created_at",
        sqlite_where=text(
            "event_type = 'tool_call' and visibility = 'trace' "
            "and datetime(created_at) is not null"
        ),
    ),
)

# Content-addressed compressed payload side-table for cold agent_events payloads.
# Appends stay inline. Background maintenance interns eligible context tool results.
payload_blobs = Table(
    "payload_blobs",
    metadata,
    Column("sha256", String(64), primary_key=True, nullable=False),
    Column("codec", String(16), nullable=False),
    Column("raw_bytes", Integer, nullable=False),
    Column("data", LargeBinary, nullable=False),
    Column("created_at", String(64), nullable=False),
)

# A Vibey Session's latest memory, for other Sessions to recall: the mind, the memo, and
# the now of its latest checkpoint that holds any of them (context.md section 7). One row
# per Session, rewritten by primary key in the transaction that appends the
# ``context_compaction`` row; ``vibe data query`` reads it through its ``digests`` view.
session_digests = Table(
    "session_digests",
    metadata,
    Column("session_id", String, ForeignKey("agent_sessions.id", ondelete="CASCADE"), primary_key=True),
    Column("compaction_id", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Column("mind", Text, nullable=True),
    Column("memo", Text, nullable=True),
    Column("now", Text, nullable=True),
)

# Optional cache comparison state, one latest full record per Session/provider/model.
# Independent of transcript history; older writers need not know this table exists.
session_cache_state = Table(
    "session_cache_state",
    metadata,
    Column("session_id", String, primary_key=True),
    Column("provider", String, primary_key=True),
    Column("model", String, primary_key=True),
    Column("record_json", Text, nullable=False),
)

# Reader-first catalog snapshots. Production observations remain inline until a
# separately released compatibility boundary activates reference writes.
skill_catalogs = Table(
    "skill_catalogs",
    metadata,
    Column("digest", Text, primary_key=True),
    Column("entries_json", Text, nullable=False),
)

skill_usage_daily = Table(
    "skill_usage_daily",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("day", Text, nullable=False),
    Column("scope_id", Text, ForeignKey("scopes.id", ondelete="CASCADE"), nullable=True),
    Column("session_id", Text, ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=True),
    Column("skill_key", Text, nullable=False),
    Column("skill_name", Text, nullable=False),
    Column("source_kind", Text, nullable=False),
    Column("skill_revision", Text, nullable=False, server_default=""),
    Column("backend", Text, nullable=False, server_default=""),
    Column("model", Text, nullable=False, server_default=""),
    Column("trigger_kind", Text, nullable=False, server_default="unknown"),
    Column("platform", Text, nullable=False, server_default="unknown"),
    Column("avibe_version", Text, nullable=False),
    Column("catalog_offer_count", Integer, nullable=False, server_default=text("0")),
    Column("load_success_count", Integer, nullable=False, server_default=text("0")),
    Column("load_failure_count", Integer, nullable=False, server_default=text("0")),
    Column("load_duration_samples", Integer, nullable=False, server_default=text("0")),
    Column("load_duration_ms_sum", Integer, nullable=False, server_default=text("0")),
    Column("load_duration_ms_max", Integer, nullable=False, server_default=text("0")),
    Column("loaded_body_bytes_sum", Integer, nullable=False, server_default=text("0")),
    Column("first_observed_at", Text, nullable=False),
    Column("last_observed_at", Text, nullable=False),
    CheckConstraint(
        "day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'",
        name="ck_skill_usage_day",
    ),
    CheckConstraint(
        "(scope_id is null or length(scope_id) > 0) and "
        "(session_id is null or length(session_id) > 0)",
        name="ck_skill_usage_ids",
    ),
    CheckConstraint(
        "length(skill_key) = 64 and skill_key not glob '*[^0-9a-f]*'",
        name="ck_skill_usage_key",
    ),
    CheckConstraint("length(skill_name) between 1 and 64", name="ck_skill_usage_name"),
    CheckConstraint(
        "source_kind in ('builtin', 'project', 'global', 'unresolved')",
        name="ck_skill_usage_source",
    ),
    CheckConstraint(
        "skill_revision = '' or (length(skill_revision) = 64 and skill_revision not glob '*[^0-9a-f]*')",
        name="ck_skill_usage_revision",
    ),
    CheckConstraint(
        "trigger_kind in ('human', 'task', 'watch', 'agent_run', 'callback', 'standalone', 'unknown')",
        name="ck_skill_usage_trigger",
    ),
    CheckConstraint(
        "typeof(catalog_offer_count) = 'integer' and catalog_offer_count >= 0 "
        "and typeof(load_success_count) = 'integer' and load_success_count >= 0 "
        "and typeof(load_failure_count) = 'integer' and load_failure_count >= 0 "
        "and catalog_offer_count + load_success_count + load_failure_count > 0 "
        "and (load_success_count = 0 or skill_revision <> '') "
        "and (catalog_offer_count = 0 or skill_revision = '')",
        name="ck_skill_usage_counts",
    ),
    CheckConstraint(
        "typeof(load_duration_samples) = 'integer' "
        "and load_duration_samples between 0 and load_success_count + load_failure_count "
        "and typeof(load_duration_ms_sum) = 'integer' and load_duration_ms_sum >= 0 "
        "and typeof(load_duration_ms_max) = 'integer' "
        "and load_duration_ms_max between 0 and load_duration_ms_sum "
        "and (load_duration_samples > 0 or load_duration_ms_sum = 0)",
        name="ck_skill_usage_duration",
    ),
    CheckConstraint(
        "typeof(loaded_body_bytes_sum) = 'integer' and loaded_body_bytes_sum >= 0 "
        "and (load_success_count > 0 or loaded_body_bytes_sum = 0)",
        name="ck_skill_usage_bytes",
    ),
    CheckConstraint(
        "length(first_observed_at) = 27 and length(last_observed_at) = 27 "
        "and substr(first_observed_at, 1, 10) = day "
        "and substr(last_observed_at, 1, 10) = day "
        "and first_observed_at <= last_observed_at",
        name="ck_skill_usage_observed",
    ),
    Index(
        "uq_skill_usage_daily_grain",
        "day", text("coalesce(scope_id, '')"), text("coalesce(session_id, '')"),
        "skill_key", "skill_revision", "backend", "model", "trigger_kind", "platform", "avibe_version",
        unique=True,
    ),
    Index("ix_skill_usage_daily_skill_day", "skill_key", "day"),
    Index("ix_skill_usage_daily_session_day", "session_id", "day"),
    Index("ix_skill_usage_daily_scope_day", "scope_id", "day"),
)

# Platform-agnostic chat message store. Every IM adapter (Slack, Discord,
# Telegram, Lark, WeChat, Avibe/Web UI) writes user+agent turns here so the
# workbench Inbox and per-session history can read from a single ORM
# surface instead of round-tripping the platform's own API. Native message
# identity is scoped to its conversation because some platforms reuse message
# ids across chats. ``read_at`` drives unread counts for the
# Inbox; legacy IM platforms ignore it.
# Ordinary, migration-owned search bookkeeping. The optional FTS virtual table
# is deliberately absent: it is initialized only by post-readiness maintenance.
message_search_dirty = Table(
    "message_search_dirty", metadata,
    Column("message_id", Text, primary_key=True, nullable=False),
)
message_search_documents = Table(
    "message_search_documents", metadata,
    Column("id", Integer, primary_key=True, nullable=False),
    Column("message_id", Text, nullable=False, unique=True),
    Column("oversized", Integer, nullable=False, server_default="0"),
    Index("ix_message_search_documents_oversized", "oversized"),
)
message_search_state = Table(
    "message_search_state", metadata,
    Column("id", Integer, primary_key=True, nullable=False),
    Column("cursor", Text, nullable=True),
    Column("ready", Integer, nullable=False, server_default="0"),
)
message_todos = Table(
    "message_todos", metadata,
    Column("message_id", Text(), primary_key=True), Column("n", Integer(), primary_key=True),
    Column("session_id", Text(), nullable=False), Column("words_json", Text()),
    Column("line", Text()), Column("hurry", Text()),
    Column("put_by", Text(), nullable=False), Column("put_at", Text(), nullable=False),
    Column("struck_at", Text()), Column("struck_by", Text()), Column("why", Text()),
    Column("ends_topic", Integer(), nullable=False, server_default="0"), Column("note", Text()),
    Column("answered_delivery_id", Text()), Column("earlier_answers_json", Text()),
)
Index("ix_todos_open", message_todos.c.session_id, sqlite_where=text("struck_at IS NULL"))
Index("ix_todos_answered", message_todos.c.answered_delivery_id, sqlite_where=text("answered_delivery_id IS NOT NULL"))
Index("ix_todos_endings", message_todos.c.session_id, message_todos.c.struck_at, sqlite_where=text("ends_topic = 1"))
Index("ix_todos_struck", message_todos.c.struck_at, sqlite_where=text("struck_at IS NOT NULL"))
message_keeps = Table(
    "message_keeps", metadata,
    Column("person", Text(), primary_key=True), Column("message_id", Text(), primary_key=True),
    Column("place", Text(), primary_key=True), Column("words_json", Text()),
    Column("kept_at", Text(), nullable=False),
)
Index("ix_keeps_person", message_keeps.c.person, message_keeps.c.kept_at)
Index("ix_keeps_message", message_keeps.c.message_id)


# What messages say, and nothing else of them (``storage.message_search_words``). Triggers on ``messages`` keep it in step.
message_search_words = Table(
    "message_search_words", metadata,
    Column("id", Integer, primary_key=True, nullable=False),
    Column("message_id", Text, nullable=False, unique=True),
    Column("text", Text, nullable=False),
)
message_search_words_state = Table(
    "message_search_words_state", metadata,
    Column("id", Integer, primary_key=True, nullable=False),
    Column("cursor", Text, nullable=True),
    Column("ready", Integer, nullable=False, server_default="0"),
)

# Per-type monotonic counter kept by SQLite triggers on ``run_definitions`` so
# definition mirrors skip full resident scans on unrelated external commits.
definition_revisions = Table(
    "definition_revisions", metadata,
    Column("definition_type", Text, primary_key=True, nullable=False),
    Column("revision", Integer, nullable=False, server_default="0"),
)

messages = Table(
    "messages",
    metadata,
    Column("id", String, primary_key=True),
    Column("scope_id", String, ForeignKey("scopes.id", ondelete="CASCADE"), nullable=True),
    Column(
        "session_id",
        String,
        ForeignKey(
            "agent_sessions.id",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
            name="fk_messages_session_id_agent_sessions",
        ),
        nullable=True,
    ),
    Column("platform", String, nullable=False),
    Column("author", String, nullable=False),
    # Fine-grained accepted communication kind, distinct from coarse ``author``.
    # Operational queue/trace/draft concepts are forbidden from this ledger.
    Column("type", String, nullable=False, server_default="assistant"),
    Column("author_id", String, nullable=True),
    Column("author_name", Text, nullable=True),
    # Origin of the message (user / agent / harness), distinct from authorship.
    # Harness-triggered prompts use author/type/source='harness' so no automated
    # input can be represented as human-authored. ``author_name`` holds the
    # display name (username / agent_name / task|watch), ``author_id`` the precise
    # id.
    Column("source", String, nullable=True),
    Column("native_message_id", String, nullable=True),
    Column("parent_native_message_id", String, nullable=True),
    Column("content_text", Text, nullable=True),
    Column("content_json", Text, nullable=False),
    Column("metadata_json", Text, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Column("delivered_at", String, nullable=True),
    Column("read_at", String, nullable=True),
    # C-5 model-context order, unique per Session across this table and
    # ``agent_events``. Null for display-only rows and for inputs the Avibe Agent
    # loop has not consumed.
    Column("context_seq", Integer, nullable=True),
    Index(
        "uq_messages_platform_scope_native",
        "platform",
        "scope_id",
        "native_message_id",
        unique=True,
        sqlite_where=text("scope_id is not null and native_message_id is not null"),
    ),
    Index(
        "uq_messages_platform_native_unscoped",
        "platform",
        "native_message_id",
        unique=True,
        sqlite_where=text("scope_id is null and native_message_id is not null"),
    ),
    Index(
        "uq_messages_session_context_seq",
        "session_id",
        "context_seq",
        unique=True,
        sqlite_where=text("context_seq is not null"),
    ),
    # T3 recovery only needs inputs that can still be consumed.  The hidden
    # Vibey retry ownership row stays durable with a null context_seq but is
    # deliberately outside this growing population.
    Index(
        "ix_messages_vibey_recovery_input",
        "context_seq",
        "session_id",
        "id",
        sqlite_where=text(VIBEY_RECOVERY_INPUT_PREDICATE),
    ),
    Index("ix_who_messages_legacy", "author", "session_id", "type", "delivered_at", "created_at", "id"),
    Index("ix_messages_session_created_id", "session_id", "created_at", "id"),
    Index("ix_messages_session_type_created_id", "session_id", "type", "created_at", "id"),
    Index("ix_messages_unread_session", "platform", "type", "author", "read_at", "session_id"),
    Index("ix_messages_unread_scope", "platform", "type", "author", "read_at", "scope_id", "session_id"),
    Index(
        "ix_messages_mark_read",
        "session_id",
        "author",
        "read_at",
        text("coalesce(delivered_at, created_at)"),
        "id",
    ),
    Index(
        "ix_messages_inbox_activity",
        "platform",
        "session_id",
        text("coalesce(delivered_at, created_at) desc"),
        text("id desc"),
        sqlite_where=text(build_partial_index_predicate("ix_messages_inbox_activity")),
    ),
    Index(
        "ix_messages_inbox_agent_reply",
        "platform",
        "session_id",
        text("coalesce(delivered_at, created_at) desc"),
        text("id desc"),
        sqlite_where=text(build_partial_index_predicate("ix_messages_inbox_agent_reply")),
    ),
    Index(
        "ix_messages_inbox_user_send",
        "platform",
        "session_id",
        text("coalesce(delivered_at, created_at) desc"),
        text("id desc"),
        sqlite_where=text(build_partial_index_predicate("ix_messages_inbox_user_send")),
    ),
    Index("ix_messages_scope_created", "scope_id", "created_at"),
    Index("ix_messages_author_created", "author", "created_at"),
    Index("ix_messages_author_type_created_context", "author", "type", "created_at", "context_seq"),
    CheckConstraint(
        "type not in ('queued', 'pending', 'draft', 'harness_dedupe', 'silent', 'tool_call')",
        name="ck_messages_communication_type",
    ),
)



message_revision_heads = Table(
    "message_revision_heads", metadata,
    Column("session_id", String, primary_key=True),
    Column("message_id", String, nullable=False),
    Column("author_agent_id", String, nullable=False),
    Column("generation", String, nullable=False),
    Column("root_event_id", String),
    Column("state", String, nullable=False),
    Column("reason", String),
    Column("revision", Integer),
    Column("freeze_delivery_id", String),
    Column("attempt_fence", String),
    Column("revising_until", String),
    Index("ix_message_revision_heads_expiry", "revising_until", "session_id"),
)

message_revisions = Table(
    "message_revisions", metadata,
    Column("message_id", String, primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("author_session_id", String, nullable=False),
    Column("author_agent_id", String, nullable=False),
    Column("at", String, nullable=False),
    Column("display_json", Text, nullable=False),
    Column("op_key", String, unique=True),
    Column("receipt_json", Text),
)

message_revision_splits = Table(
    "message_revision_splits", metadata,
    Column("delivery_id", String, primary_key=True),
    Column("session_id", String, nullable=False),
    Column("message_id", String, nullable=False),
    Column("answered_message_id", String),
    Column("answered_revision", Integer),
    Column("newer_revision", Integer),
    Column("frozen_revision", Integer),
    Column("choice", Text),
    Column("answer_kind", String),
    Column("successor_id", String, unique=True),
    Column("state", String, nullable=False),
    Index("ix_message_revision_splits_pending", "state", "delivery_id"),
)

session_envelopes = Table(
    "session_envelopes",
    metadata,
    Column("message_id", String, primary_key=True),
    Column("session_id", String, nullable=False),
    Column("subject", Text, nullable=False),
    Column("subject_key", Text, nullable=False),
    Column("expects", String, nullable=False),
    Column("when_", String, nullable=False),
    Column("created_at", String, nullable=False),
    Column("closed_at", String, nullable=True),
    Column("closed_by", String, nullable=True),
    Column("closed_by_message_id", String, nullable=True),
    Column("answered_at", String, nullable=True),
    Index(
        "ix_session_envelopes_unanswered", "expects", "created_at", "message_id",
        sqlite_where=text("closed_at IS NULL AND answered_at IS NULL"),
    ),
    Index(
        "ix_session_envelopes_answered", "closed_at", "created_at", "message_id",
        sqlite_where=text("closed_at IS NULL AND answered_at IS NOT NULL"),
    ),
    Index(
        "ix_session_envelopes_asks", "session_id", "created_at", "message_id",
        sqlite_where=text("closed_at IS NULL AND answered_at IS NULL AND expects='reply'"),
    ),
    Index(
        "ix_session_envelopes_open_session",
        "session_id",
        "closed_at",
        "created_at",
        "message_id",
    ),
    Index(
        "ix_session_envelopes_open_subject",
        "session_id",
        "closed_at",
        "subject_key",
        "created_at",
    ),
    Index(
        "ix_session_envelopes_open",
        "closed_at",
        "created_at",
        "message_id",
    ),
)

#: The turn a Message row belongs to, as ``ix_messages_turn_id`` indexes it
#: (``20261012_0064``). A query must compile THIS text, through ``literal_column``,
#: for the planner to use the index: SQLite matches an index expression by text,
#: and a bound JSON path or a qualified column name is a different expression.
#: The ``CASE json_valid`` guard keeps a malformed ``metadata_json`` writable.
MESSAGE_TURN_ID_SQL = (
    "CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_extract(metadata_json, '$.turn_id') END"
)

# Durable execution ownership for one logical Agent Turn per Session. The Turn
# references its initial Delivery even before native acceptance has materialized
# a Message. Accepted steer participants reference the Turn from their Delivery.
session_turns = Table(
    "session_turns",
    metadata,
    Column("id", String, primary_key=True),
    Column(
        "session_id",
        String,
        ForeignKey(
            "agent_sessions.id",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        nullable=False,
    ),
    Column("initial_delivery_id", String, nullable=False),
    Column("state", String, nullable=False),
    Column("backend", String, nullable=False),
    Column("runtime_key", Text, nullable=True),
    Column("runtime_turn_id", Text, nullable=True),
    Column("native_turn_id", Text, nullable=True),
    Column("start_attempt_id", String, nullable=True),
    Column("start_receipt_outcome", String, nullable=True),
    Column("start_receipt_json", Text, nullable=False, server_default="{}"),
    Column("dispatch_text", Text, nullable=True),
    Column("dispatch_sha256", String, nullable=True),
    Column("terminal_outcome", String, nullable=True),
    Column("settled_by", String, nullable=True),
    Column("terminal_evidence_kind", String, nullable=True),
    Column("terminal_evidence_json", Text, nullable=False, server_default="{}"),
    # One coalesced control slot owns empty/content P0 against this exact Turn.
    Column("control_state", String, nullable=True),
    Column("control_mode", String, nullable=True),
    Column("control_attempt_id", String, nullable=True),
    Column("control_expected_native_turn_id", Text, nullable=True),
    Column("control_receipt_outcome", String, nullable=True),
    Column("control_receipt_json", Text, nullable=False, server_default="{}"),
    Column("control_successor_delivery_id", String, nullable=True),
    Column("control_successor_turn_id", String, nullable=True),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Column("started_at", String, nullable=True),
    Column("terminal_at", String, nullable=True),
    ForeignKeyConstraint(
        ["initial_delivery_id"],
        ["message_deliveries.id"],
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
        name="fk_session_turns_initial_delivery",
    ),
    ForeignKeyConstraint(
        ["control_successor_delivery_id"],
        ["message_deliveries.id"],
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
        name="fk_session_turns_control_successor_delivery",
    ),
    ForeignKeyConstraint(
        ["control_successor_turn_id"],
        ["session_turns.id"],
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
        name="fk_session_turns_control_successor_turn",
    ),
    CheckConstraint(
        "state in ('waiting', 'starting', 'active', 'terminal')",
        name="ck_session_turns_state",
    ),
    CheckConstraint(
        "terminal_outcome is null or terminal_outcome in "
        "('completed', 'failed', 'canceled', 'not_written')",
        name="ck_session_turns_terminal_outcome",
    ),
    CheckConstraint(
        "start_receipt_outcome is null or start_receipt_outcome in "
        "('accepted', 'not_written', 'unknown')",
        name="ck_session_turns_start_receipt_outcome",
    ),
    CheckConstraint(
        "(state = 'waiting' and start_attempt_id is null and dispatch_text is null "
        "and dispatch_sha256 is null and start_receipt_outcome is null) "
        "or (state = 'starting' and start_attempt_id is not null "
        "and dispatch_text is not null and dispatch_sha256 is not null "
        "and (start_receipt_outcome is null or start_receipt_outcome = 'unknown')) "
        "or (state = 'active' and start_attempt_id is not null "
        "and dispatch_text is not null and dispatch_sha256 is not null "
        "and start_receipt_outcome = 'accepted') "
        "or (state = 'terminal' and (((terminal_outcome <> 'not_written' "
        "and start_attempt_id is not null and dispatch_text is not null "
        "and dispatch_sha256 is not null and start_receipt_outcome = 'accepted') "
        "or (terminal_outcome = 'failed' and start_attempt_id is not null "
        "and dispatch_text is not null and dispatch_sha256 is not null "
        "and start_receipt_outcome = 'unknown')) "
        "or (terminal_outcome = 'not_written' and start_attempt_id is not null "
        "and dispatch_text is not null and dispatch_sha256 is not null "
        "and start_receipt_outcome = 'not_written') "
        "or (terminal_outcome = 'not_written' and start_attempt_id is null "
        "and dispatch_text is null and dispatch_sha256 is null)))",
        name="ck_session_turns_start_shape",
    ),
    CheckConstraint(
        "control_state is null or control_state in "
        "('pending', 'interrupting', 'waiting_terminal', 'reconciling', 'refused', 'settled')",
        name="ck_session_turns_control_state",
    ),
    CheckConstraint(
        "control_mode is null or control_mode in ('stop_only', 'replace')",
        name="ck_session_turns_control_mode",
    ),
    CheckConstraint(
        "(state = 'terminal' and terminal_outcome is not null and terminal_at is not null) "
        "or (state <> 'terminal' and terminal_outcome is null and terminal_at is null)",
        name="ck_session_turns_terminal_shape",
    ),
    CheckConstraint(
        "(control_mode = 'replace' and control_successor_delivery_id is not null "
        "and control_successor_turn_id is not null) "
        "or (control_mode = 'stop_only' and control_successor_delivery_id is null "
        "and control_successor_turn_id is null) "
        "or (control_mode is null and control_successor_delivery_id is null "
        "and control_successor_turn_id is null)",
        name="ck_session_turns_control_shape",
    ),
    Index("ix_session_turns_session_outcome", "session_id", "terminal_outcome", "id"),
    Index("ix_turns_session_started", "session_id", "start_receipt_outcome", "started_at", "id"),
    Index("ix_session_turns_session_created", "session_id", "created_at", "id"),
    Index("ix_session_turns_terminal_session", "terminal_at", "session_id"),
    Index(
        "ix_session_turns_recovery_owner",
        "backend",
        "state",
        "session_id",
        "id",
    ),
    Index(
        "ix_session_turns_vibey_interrupted",
        "terminal_outcome",
        "backend",
        "state",
        "session_id",
    ),
    Index(
        "uq_session_turns_live_session",
        "session_id",
        unique=True,
        sqlite_where=text("state in ('starting', 'active')"),
    ),
    Index(
        "uq_session_turns_message_written_attempt",
        "initial_delivery_id",
        unique=True,
        sqlite_where=text("state <> 'terminal' or start_receipt_outcome = 'accepted'"),
    ),
    Index(
        "uq_session_turns_waiting_successor",
        "session_id",
        unique=True,
        sqlite_where=text("state = 'waiting'"),
    ),
    Index(
        "ix_session_turns_control_successor",
        "control_successor_turn_id", "control_successor_delivery_id",
    ),
    Index(
        "uq_session_turns_control_attempt",
        "control_attempt_id",
        unique=True,
        sqlite_where=text("control_attempt_id is not null"),
    ),
    Index(
        "uq_session_turns_start_attempt",
        "start_attempt_id",
        unique=True,
        sqlite_where=text("start_attempt_id is not null"),
    ),
)


# The Run copy of each Turn's last delivered reply, which a Turn that ends without a
# reply of its own settles with (docs/plans/reply-and-turn-end.md, rule 5). One row per
# Turn, written by the dispatcher by primary key when it delivers a reply and read at the
# Turn's end; a table of its own, so it is outside the Turn's compare-and-set by
# construction.
session_turn_replies = Table(
    "session_turn_replies",
    metadata,
    Column("turn_id", String, primary_key=True),
    Column("reply_text", Text, nullable=False),
    Column("updated_at", String, nullable=False),
    ForeignKeyConstraint(
        ["turn_id"],
        ["session_turns.id"],
        ondelete="CASCADE",
        deferrable=True,
        initially="DEFERRED",
        name="fk_session_turn_replies_turn",
    ),
)

# One durable operational owner per submitted content-bearing input. Before
# positive native acceptance the complete immutable Message candidate lives only
# here. Acceptance moves one Delivery snapshot, or one ordered merged batch,
# into ``messages`` and links every participating Delivery to that record.
# The same literal predicate is needed in a read for SQLite to recognize the
# partial index. Membership here includes claimed rows; the FSM, not the
# index, decides which live rows are claimable or ordering fences.
DELIVERY_SESSION_ORDER_PREDICATE = (
    "state in ('reserved', 'queued', 'claimed', 'pending_steer', 'steering', 'reconciling_steer')"
)

message_deliveries = Table(
    "message_deliveries",
    metadata,
    Column("id", String, primary_key=True),
    Column(
        "session_id",
        String,
        ForeignKey(
            "agent_sessions.id",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        nullable=False,
    ),
    Column("message_id", String, nullable=True),
    Column("priority", String, nullable=False),
    Column("state", String, nullable=False),
    Column("snapshot_json", Text, nullable=True),
    Column("snapshot_sha256", String, nullable=False),
    # Durable dispatch content is independent of Message display content.
    # Execution metadata is rendered on a request copy at the native write.
    Column("dispatch_text", Text, nullable=True),
    Column("dispatch_sha256", String, nullable=False),
    Column("dedupe_key", Text, nullable=True),
    Column("turn_id", String, nullable=True),
    Column("turn_role", String, nullable=True),
    Column("turn_position", Integer, nullable=True),
    # Where the words were said, when that is a partner's topic. ``session_id`` is
    # always whose Turn takes them; NULL means they were said in its main chat.
    Column("room_id", String, nullable=True),
    Column("current_attempt_id", String, nullable=True),
    Column("current_attempt_kind", String, nullable=True),
    Column("current_target_turn_id", String, nullable=True),
    Column("current_expected_native_turn_id", Text, nullable=True),
    Column("current_receipt_outcome", String, nullable=True),
    Column("current_receipt_json", Text, nullable=False, server_default="{}"),
    Column("current_attempt_opened_at", String, nullable=True),
    Column(
        "delivery_history_json",
        Text,
        nullable=False,
        # Declared as an expression rather than a JSON literal on purpose: a literal
        # default containing ``:1`` is re-read as a bind parameter every time a table
        # rebuild reflects and recompiles it, which is how 20260811_0050 turned this
        # default into invalid JSON. json_object() has no colon to lose. See
        # 20260819_0057.
        server_default=text("(json_object('version', 1, 'events', json_array()))"),
    ),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("submitted_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Column("materialized_at", String, nullable=True),
    Column("retired_at", String, nullable=True),
    ForeignKeyConstraint(
        ["message_id"],
        ["messages.id"],
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
        name="fk_message_deliveries_message",
    ),
    ForeignKeyConstraint(
        ["turn_id"],
        ["session_turns.id"],
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
        name="fk_message_deliveries_turn",
    ),
    ForeignKeyConstraint(
        ["current_target_turn_id"],
        ["session_turns.id"],
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
        name="fk_message_deliveries_current_target_turn",
    ),
    UniqueConstraint("dedupe_key", name="uq_message_deliveries_dedupe"),
    CheckConstraint("priority in ('p0', 'p1', 'p3')", name="ck_message_deliveries_priority"),
    CheckConstraint(
        f"state in ({_sql_string_set(DELIVERY_STATES)})",
        name="ck_message_deliveries_state",
    ),
    CheckConstraint(
        "current_attempt_kind is null or current_attempt_kind = 'steer'",
        name="ck_message_deliveries_current_attempt_kind",
    ),
    CheckConstraint(
        "json_valid(delivery_history_json) = 1 "
        "and json_extract(delivery_history_json, '$.version') = 1 "
        "and json_type(delivery_history_json, '$.events') = 'array'",
        name="ck_message_deliveries_history_json",
    ),
    CheckConstraint(
        "(state in ('steering', 'reconciling_steer') "
        "and current_attempt_id is not null and current_attempt_kind = 'steer' "
        "and current_target_turn_id is not null "
        "and current_expected_native_turn_id is not null) "
        "or (state = 'pending_steer' and current_attempt_id is not null "
        "and current_attempt_kind = 'steer' and current_target_turn_id is not null "
        "and current_expected_native_turn_id is null) "
        "or (state not in ('steering', 'reconciling_steer', 'pending_steer') "
        "and current_attempt_id is null "
        "and current_attempt_kind is null and current_target_turn_id is null "
        "and current_expected_native_turn_id is null)",
        name="ck_message_deliveries_current_attempt_shape",
    ),
    CheckConstraint(
        "(state = 'reconciling_steer' "
        "and current_receipt_outcome in ('accepted', 'unknown')) "
        "or (state <> 'reconciling_steer' "
        "and current_receipt_outcome is null)",
        name="ck_message_deliveries_current_receipt",
    ),
    CheckConstraint(
        "(state = 'accepted' and message_id is not null and turn_id is not null "
        "and turn_role in ('initial', 'steer') and turn_position is not null "
        "and materialized_at is not null and snapshot_json is null and dispatch_text is null "
        "and current_attempt_id is null and current_attempt_kind is null "
        "and current_target_turn_id is null and current_expected_native_turn_id is null "
        "and current_receipt_outcome is null and current_attempt_opened_at is null) "
        "or (state <> 'accepted' and message_id is null and materialized_at is null)",
        name="ck_message_deliveries_materialization",
    ),
    CheckConstraint(
        "(state in ('claimed', 'interrupt_waiting') and turn_id is not null "
        "and turn_role = 'initial' and turn_position is not null) "
        "or (state = 'accepted' and turn_id is not null and turn_role is not null "
        "and turn_position is not null) "
        "or (state not in ('claimed', 'interrupt_waiting', 'accepted') "
        "and turn_id is null and turn_role is null and turn_position is null)",
        name="ck_message_deliveries_turn_membership",
    ),
    Index(
        "ix_message_deliveries_session_order",
        "session_id",
        "submitted_at",
        "id",
        sqlite_where=text(DELIVERY_SESSION_ORDER_PREDICATE),
    ),
    Index("ix_message_deliveries_session_state", "session_id", "state", "submitted_at", "id"),
    Index(
        "ix_message_deliveries_message",
        "message_id",
        sqlite_where=text("message_id is not null"),
    ),
    Index(
        "ix_message_deliveries_recovery_owner",
        "state",
        "session_id",
        "turn_id",
        "current_target_turn_id",
        "id",
    ),
    Index("ix_message_deliveries_turn", "turn_id", "turn_position"),
    Index(
        "uq_message_deliveries_turn_position",
        "turn_id",
        "turn_position",
        unique=True,
        sqlite_where=text("turn_id is not null"),
    ),
    Index("ix_message_deliveries_current_target_turn", "current_target_turn_id"),
    Index("ix_message_deliveries_current_attempt", "current_attempt_id"),
)

agent_runs.append_constraint(
    ForeignKeyConstraint(
        ["delivery_id"],
        ["message_deliveries.id"],
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
        name="fk_agent_runs_delivery",
    )
)

# The Show event can exist before its input is accepted, so its durable anchor is
# the Delivery. The Message link is filled only on acceptance for history reads.
show_session_events.append_constraint(
    ForeignKeyConstraint(
        ["delivery_id"],
        ["message_deliveries.id"],
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
        name="fk_show_session_events_delivery",
    )
)

# Opaque-token proxy for chat media. The workbench browser can't load
# ``file://`` and we deliberately neuter arbitrary remote images, so a local
# file referenced by an agent reply (or uploaded by the user) is registered
# here and served back over ``/api/media/<token>``. The URL carries only the
# opaque ``token`` — never a filesystem path, never a session — so it is stable
# within the referencing session and the browser can cache it. ``content_type`` /
# ``file_ext`` are stored so the response and the UI file card don't have to
# re-derive them; ``kind`` (image|file) selects inline-image vs download-card
# rendering; ``source`` distinguishes agent output from user uploads so one
# table serves both. ``size_bytes`` + ``mtime_ns`` are the content fingerprint:
# :func:`storage.media_service.register` reuses an existing token for the same
# session and (local_path, size_bytes, mtime_ns), while a different session or
# changed file mints a fresh token.
media_objects = Table(
    "media_objects",
    metadata,
    Column("token", String, primary_key=True),
    Column("scope_id", String, ForeignKey("scopes.id", ondelete="CASCADE"), nullable=True),
    Column("session_id", String, ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True),
    Column("message_id", String, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True),
    Column("kind", String, nullable=False),
    Column("source", String, nullable=False),
    Column("local_path", Text, nullable=False),
    Column("file_name", Text, nullable=True),
    Column("content_type", String, nullable=True),
    Column("file_ext", String, nullable=True),
    Column("size_bytes", Integer, nullable=True),
    Column("mtime_ns", Integer, nullable=True),
    # Image pixel dimensions, read at registration when the file is a decodable
    # image (NULL for non-images / unknown). The UI uses them to reserve an
    # image's box before it loads so the transcript never shifts on scroll.
    Column("width_px", Integer, nullable=True),
    Column("height_px", Integer, nullable=True),
    Column("created_at", String, nullable=False),
    Column("expires_at", String, nullable=True),
    Column("revoked_at", String, nullable=True),
    Index("ix_media_objects_session", "session_id"),
    Index("ix_media_objects_scope_created", "scope_id", "created_at"),
    # Backs the fingerprint prefix of register()'s session-scoped dedup lookup.
    Index("ix_media_objects_dedup", "local_path", "size_bytes", "mtime_ns"),
)

# A legacy media token could be reused across multiple sessions before token
# dedup became session-scoped. Keep every trusted referencing session so those
# historical attachments remain readable without treating the opaque token as
# authorization for an arbitrary session.
media_object_references = Table(
    "media_object_references",
    metadata,
    Column("token", String, ForeignKey("media_objects.token", ondelete="CASCADE"), primary_key=True),
    Column(
        "session_id",
        String,
        ForeignKey("agent_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("created_at", String, nullable=False),
    Index("ix_media_object_references_session", "session_id"),
)

device_session_extensions = Table(
    "device_session_extensions", metadata,
    Column("session_id", String, primary_key=True),
    Column("ticket_window", Integer), Column("ticket_attempts", Integer),
    Column("schedule_principal", Text),
)

device_schedule_links = Table(
    "device_schedule_links", metadata,
    Column("operation_id", String, primary_key=True),
    Column("registry_binding", String), Column("registry_subject", String), Column("registry_device", String),
    Column("registry_activity_id", Integer, unique=True), Column("schedule_probe_binding", String),
    Index("ix_dsl_scope", "registry_binding", "registry_subject", "registry_device"),
)

device_channel_observations = Table(
    "device_channel_observations", metadata,
    Column("binding", String, primary_key=True), Column("instance_id", String, primary_key=True),
    Column("issued", Integer, nullable=False), Column("applied", Integer, nullable=False),
    Column("subject", String), Column("pairing_epoch", String),
)

device_channel_links = Table(
    "device_channel_links", metadata,
    Column("binding", String, primary_key=True), Column("subject", String, primary_key=True),
    Column("device_id", String, primary_key=True), Column("instance_id", String, nullable=False),
    Column("pairing_epoch", String, nullable=False), Column("epoch", String, nullable=False, unique=True), Column("credential_hash", String, unique=True),
    Column("last_seen", Integer, nullable=False), Column("revoked_at", Integer), Column("manifest", Text),
    Column("display_name", String), Column("health_device_id", String, unique=True),
    Column("grant_revision", Integer, nullable=False), Column("grant_id", String, unique=True),
    Column("poll_id", String), Column("poll_until", Integer),
    Index("ix_dcl_idle", "revoked_at", "last_seen"),
    Index("ix_dcl_proof_witness", "binding", "instance_id", "pairing_epoch", "revoked_at", "last_seen"),
)

device_surface_links = Table(
    "device_surface_links", metadata,
    Column("surface_id", String, primary_key=True),
    Column("instance_id", String, nullable=False),
    Column("pairing_epoch", String, nullable=False),
    Column("owner_subject", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("display_name", String, nullable=False),
    Column("manifest", Text, nullable=False),
    Column("bot", String, nullable=False),
    Column("bot_agent_id", String, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("created_at", Integer, nullable=False),
    Column("last_seen", Integer, nullable=False),
    Column("revoked_at", Integer),
)

device_surface_credentials = Table(
    "device_surface_credentials", metadata,
    Column("digest", String, primary_key=True),
    Column("surface_id", String, nullable=False),
    Column("generation", Integer, nullable=False),
)

device_surface_invitations = Table(
    "device_surface_invitations", metadata,
    Column("digest", String, primary_key=True),
    Column("credential_digest", String, nullable=False, unique=True),
    Column("instance_id", String, nullable=False),
    Column("pairing_epoch", String, nullable=False),
    Column("owner_subject", String, nullable=False),
    Column("surface_id", String, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("kind", String, nullable=False),
    Column("display_name", String, nullable=False),
    Column("bot", String, nullable=False),
    Column("bot_agent_id", String, nullable=False),
    Column("expires_at", Integer, nullable=False),
)

device_surface_requests = Table(
    "device_surface_requests", metadata,
    Column("surface_id", String, primary_key=True),
    Column("request_id", String, primary_key=True),
    Column("payload_digest", String, nullable=False),
    Column("delivery_id", String),
    Column("turn_id", String),
    Column("created_at", Integer, nullable=False),
)

device_channel_link_kinds = Table(
    "device_channel_link_kinds", metadata,
    Column("binding", String, primary_key=True), Column("subject", String, primary_key=True),
    Column("device_id", String, primary_key=True), Column("link_epoch", String, nullable=False),
    Column("device_kind", String, nullable=False),
)

browser_account_links = Table(
    "browser_account_links", metadata,
    Column("link_epoch", String, primary_key=True),
    Column("binding_id", String, nullable=False),
    Column("account_session_id", String, nullable=False),
)

browser_handover_grants = Table(
    "browser_handover_grants", metadata,
    Column("id", String, primary_key=True),
    Column("request_id", String, nullable=False, unique=True),
    Column("device_id", String, nullable=False),
    Column("link_epoch", String, nullable=False),
    Column("account_id", String, nullable=False),
    Column("account_session_id", String, nullable=False),
    Column("binding_id", String, nullable=False),
    Column("instance_id", String, nullable=False),
    Column("pairing_epoch", String, nullable=False),
    Column("key_fingerprint", String, nullable=False),
    Column("nonce_digest", String, nullable=False),
    Column("session_id", String, nullable=False),
    Column("root_turn_id", String, nullable=False),
    Column("owner_turn_id", String, nullable=False),
    Column("wait_started_at", String),
    Column("revision", Integer, nullable=False, server_default="0"),
    Column("ended_reason", String),
    Column("ended_at", Integer),
    # Where its card stands, when the partner named a topic of its own. Never an authority.
    Column("topic_id", String),
    Index("ix_browser_handover_grants_device", "device_id", "ended_reason"),
    Index("ix_browser_handover_grants_session", "session_id", "ended_reason"),
    Index("ix_browser_handover_grants_link", "link_epoch", "ended_reason"),
    Index("ix_browser_handover_grants_owner", "owner_turn_id", "ended_reason"),
)

browser_handover_successors = Table(
    "browser_handover_successors", metadata,
    Column("hold_id", String, primary_key=True),
    Column("definition_id", String, primary_key=True),
    Column("reference", Text, primary_key=True),
    Index("ix_browser_handover_successors_definition", "definition_id", "hold_id"),
)

device_channel_digests = Table(
    "device_channel_digests", metadata,
    Column("digest", String, primary_key=True), Column("adoption_id", String, unique=True),
    Column("admission_hash", String, unique=True), Column("state", String, nullable=False),
    Column("secure_issued_at", Integer),
)

device_channel_codes = Table(
    "device_channel_codes", metadata,
    Column("issuer_sid", String, primary_key=True), Column("kind", String, primary_key=True),
    Column("digest", String, unique=True), Column("challenge", String),
    Column("binding", String, nullable=False), Column("subject", String, nullable=False),
    Column("device_id", String, nullable=False), Column("instance_id", String, nullable=False),
    Column("pairing_epoch", String, nullable=False), Column("epoch", String), Column("prior_digest", String), Column("request_id", String),
    Column("grant_revision", Integer), Column("scope_digest", String),
    Column("expires_at", Integer, nullable=False), Column("window_start", Integer, nullable=False),
    Column("issued", Integer, nullable=False),
    Index("ix_dcc_device", "binding", "subject", "device_id"), Index("ix_dcc_expiry", "expires_at"),
)

device_health_links = Table(
    "device_health_links", metadata,
    Column("mobile_id", String, primary_key=True),
    Column("binding", String), Column("subject", String), Column("device_id", String),
    Column("linked_at", String),
    Column("ticket_hash", String, unique=True), Column("ticket_binding", String),
    Column("issued_at", Integer), Column("expires_at", Integer),
    Column("code_hash", String, unique=True), Column("issuer_sid", String),
    Column("code_expires_at", Integer), Column("cleanup_pending", Integer),
    Index("ix_dhl_device", "binding", "subject", "device_id"),
)

device_activity_events = Table(
    "device_activity_events", metadata,
    Column("id", Integer, primary_key=True),
    Column("at", Integer, nullable=False),
    Column("kind", String, nullable=False),
    Column("binding", String, nullable=False),
    Column("subject", String),
    Column("device_id", String, nullable=False),
    Column("actor_id", String),
    Column("actor_subject", String),
    Column("detail", Text),  # What a line says once the device is gone: its name, and from where it came.
    Index("ix_dae_time", "at"),
    Index("ix_dae_instance", "binding", "at"),
    Index("ix_dae_person", "binding", "subject", "at"),
    Index("ix_dae_device", "binding", "device_id", "at"),
)

device_function_settings = Table(
    "device_function_settings", metadata,
    Column("binding", String, primary_key=True),
    Column("subject", String, primary_key=True),
    Column("device_id", String, primary_key=True),
    Column("schedule_on", Integer, nullable=False, server_default="1"),
    Column("schedule_capable", Integer, nullable=False, server_default="0"),
    Column("notifications_on", Integer, nullable=False, server_default="1"),
)

remote_device_push_links = Table(
    "remote_device_push_links", metadata,
    Column("subscription_id", String, primary_key=True),
    Column("binding", String, nullable=False),
    Column("subject", String, nullable=False),
    Column("email", String, nullable=False),
    Column("login_role", String, nullable=False),
    Column("push_id", String),
    Column("session_id", String, nullable=False),
    Column("device_id", String, nullable=False),
    Index("ix_rdpl_device", "binding", "device_id"),
    Index("ix_rdpl_subject", "binding", "subject"),
    Index("ix_rdpl_session", "session_id"),
)

# Devices that held data under a retired instance address, snapshotted at the
# switch. "Cleared" is set only by a receipt the clearing browser posts back
# (docs/plans/instance-address-change.md F1-F4).
instance_address_clearings = Table(
    "instance_address_clearings", metadata,
    # One row per (instance, retired name, device): the id is their digest.
    Column("id", String, primary_key=True),
    Column("instance_id", String, nullable=False),
    Column("hostname", String, nullable=False),
    Column("device_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("display_name", String),
    Column("email", String),
    Column("last_active_at", Integer),
    Column("push_only", Integer, nullable=False),
    Column("retired_at", Integer, nullable=False),
    Column("cleared_at", Integer),
    Index("ix_instance_address_clearings_hostname", "instance_id", "hostname"),
)

instance_address_clearing_receipts = Table(
    "instance_address_clearing_receipts", metadata,
    Column("receipt_hash", String, primary_key=True),
    Column("clearing_id", String, nullable=False),
    Index("ix_instance_address_clearing_receipts_clearing", "clearing_id"),
)

remote_device_deadlines = Table(
    "remote_device_deadlines", metadata,
    Column("key", String, primary_key=True),
    Column("issued_at", Integer, nullable=False),
    Column("expires_at", Integer, nullable=False),
    Index("ix_rdd_expiry", "expires_at"),
)

remote_device_sessions = Table(
    "remote_device_sessions", metadata,
    Column("session_id", String, primary_key=True),
    Column("binding", String, nullable=False),
    Column("subject", String, nullable=False),
    Column("email", String, nullable=False),
    Column("login_role", String, nullable=False),
    Column("device_id", String, nullable=False),
    Column("identity_source", String, nullable=False),
    Column("described_at", Integer),
    Column("health_alias_hash", String),
    Column("schedule_alias", String),
    Column("push_id", String),
    Column("kind", String, nullable=False),
    Column("display_name", String, nullable=True),
    Column("app_version", String),
    Column("system_version", String),
    Column("signed_in_at", Integer, nullable=False),
    Column("last_active_at", Integer, nullable=False),
    Column("cookie_exp", Integer, nullable=False),
    Column("expires_at", Integer, nullable=False),
    Column("path_kind", String),
    Column("path_family", String),
    Column("path_rtt_ms", Integer),
    Index("ix_rds_binding_live", "binding", "cookie_exp"),
    Index("ix_rds_subject_live", "binding", "subject", "cookie_exp"),
    Index("ix_rds_binding_expiry", "binding", "expires_at"),
    Index("ix_rds_subject_expiry", "binding", "subject", "expires_at"),
    Index("ix_rds_push_expiry", "binding", "subject", "push_id", "expires_at"),
    Index("ix_rds_device_expiry", "binding", "device_id", "expires_at"),
    Index("ix_rds_expiry", "expires_at"),
)

# Runtime-private authority; never attach these values to cookies or public device rows.
remote_account_refs = Table(
    "remote_account_refs", metadata,
    Column("sid", String, primary_key=True),
    Column("cookie_binding", String, nullable=False, index=True),
    Column("epoch", String, nullable=False, index=True),
    Column("expires_at", Integer, nullable=False, index=True),
    Column("digest", String, nullable=False, index=True),
    Column("reference", String),  # A live sibling needs only the known terminal outcome.
    Column("status", String),
    Column("reason", String),
)

# A device that signed in, for longer than any session: one browser (or app) of one account. ``browser`` is a hash of
# the private cookie this instance gave it; ``recorded`` tells a first coming seen here from a device taken over.
remote_known_devices = Table(
    "remote_known_devices", metadata,
    Column("key", String, primary_key=True),
    Column("binding", String, nullable=False),
    Column("subject", String, nullable=False),
    Column("email", String, nullable=False),
    Column("browser", String),
    Column("session_id", String),
    Column("device_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("display_name", String),
    Column("standing", String, nullable=False),
    Column("recorded", Integer, nullable=False),
    Column("first_at", Integer, nullable=False),
    Column("last_seen", Integer, nullable=False),
    Column("country", String),
    Column("ip", String),
    Column("via", String),
    Column("link_hash", String, unique=True),
    Column("link_until", Integer),
    Column("link_used_at", Integer),
    Column("waits_until", Integer),
    Column("yes_by", String),
    Column("yes_device", String),
    Column("yes_at", Integer),
    Column("road", String),  # The device's own transport key. With one, its session counts only where the request came by it.
    Index("ix_rkd_account_browser", "binding", "subject", "browser"),  # One row each: every write looks first, under the write lock.
    Index("ix_rkd_session", "session_id"),
    Index("ix_rkd_device", "binding", "device_id"),
    Index("ix_rkd_seen", "last_seen"),
    Index("ix_rkd_ended", "standing", "last_seen"),
    Index("ix_rkd_waits", "binding", "standing", "waits_until"),
    Index("ix_rkd_browser", "browser"),
)

# The mail and the notice still owed about a new device. ``token`` is the secret of the mail's link: here only until sent.
remote_new_device_mails = Table(
    "remote_new_device_mails", metadata,
    Column("id", String, primary_key=True),
    Column("device_key", String, nullable=False, index=True),
    Column("epoch", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("token", String, nullable=False),
    Column("rung", Integer, nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("created_at", Integer, nullable=False),
    Column("next_at", Integer, nullable=False, index=True),
)

# The owner's passkey for letting in a new device, the public half only: made on this Avibe's own page and judged here.
remote_device_passkeys = Table(
    "remote_device_passkeys", metadata,
    Column("key", String, primary_key=True),
    Column("binding", String, nullable=False, index=True),
    Column("subject", String, nullable=False),  # The owner whose it is: it lets in devices of this account only.
    Column("address", String, nullable=False),  # The name it was made for. At another address it counts for nothing.
    Column("credential_id", String, nullable=False),
    Column("public_key", String, nullable=False),
    Column("alg", Integer, nullable=False),
    Column("sign_count", Integer, nullable=False),
    Column("keeper", String, nullable=False),  # Where it is kept, as far as the key says so (`passkey_provider`).
    Column("made_at", Integer, nullable=False),
    Column("used_at", Integer),
    Column("stopped", String),  # The device whose sign-out stopped it. Null: it counts.
)

# One row for each question, so that two open pages do not take it from each other. ``about``: the key of a waiting request, or what it is for in
# the settings. ``challenge``: what the touch has to sign, null once a wrong answer came; such a row stays as long as the request.
remote_device_passkey_asks = Table(
    "remote_device_passkey_asks", metadata,
    Column("key", String, primary_key=True),
    Column("about", String, nullable=False),
    Column("binding", String, nullable=False),
    Column("challenge", String),
    Column("browser", String, nullable=False),
    Column("until", Integer, nullable=False),
    Column("wrong", Integer, nullable=False),
)

remote_account_revocations = Table(
    "remote_account_revocations", metadata,
    Column("digest", String, primary_key=True),
    Column("epoch", String, nullable=False, index=True),
    Column("status", String, nullable=False),
    Column("reason", String),
    Column("reference", String),  # Null as soon as dispatch terminates.
    Column("attempts", Integer, nullable=False),  # Lease serial/backoff, not proof the issuer answered.
    Column("answers", Integer, nullable=False),
    Column("created_at", Integer, nullable=False),
    Column("next_at", Integer),  # Also the lease expiration, null for completed fences.
    Column("forget_at", Integer),
    Index("ix_rar_next", "epoch", "next_at"),
    Index("ix_rar_forget", "forget_at"),
)

device_health_owner_checks = Table(
    "device_health_owner_checks", metadata,
    Column("mobile_id", String, primary_key=True),
    Column("operation", String, nullable=False),
    Column("epoch", String, nullable=False),
    Column("binding", String, nullable=False),
    Column("subject", String, nullable=False),
    Column("device_id", String, nullable=False),
    Column("owner_email", String, nullable=False),
    Column("linked_at", String, nullable=False),
    Column("next_at", Integer, nullable=False, index=True),
    Column("expires_at", Integer, nullable=False),
)

remote_account_pairings = Table(
    "remote_account_pairings", metadata,
    Column("epoch", String, primary_key=True),
    Column("blocked_until", Integer, nullable=False),
    Column("refused", Integer, nullable=False),
)

remote_signout_receipts = Table(
    "remote_signout_receipts", metadata,
    Column("id", String, primary_key=True),
    Column("binding", String, nullable=False),
    Column("subject", String),  # Null for unattributed push; owner-only.
    Column("device_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("display_name", String),
    Column("created_at", Integer, nullable=False),
    Column("expires_at", Integer),  # Pending receipts survive downtime; TTL starts at last settlement.
    Index("ix_rsr_binding", "binding", "created_at", "id"),
    Index("ix_rsr_subject", "binding", "subject", "created_at", "id"),
    Index("ix_rsr_expiry", "expires_at"),
)
# The role a receipt's device signed in with, as the registry knew it at sign-out.
# No row for a receipt written before this table or for a device with no proven account.
remote_signout_receipt_roles = Table(
    "remote_signout_receipt_roles", metadata,
    Column("receipt", String, primary_key=True),
    Column("login_role", String, nullable=False),
)
remote_signout_items = Table(
    "remote_signout_items", metadata,
    Column("id", Integer, primary_key=True),
    Column("receipt", String, nullable=False, index=True),
    Column("job", String, index=True),  # Detached when complete; not a replayable credential.
    Column("status", String, nullable=False),
    Column("reason", String),
    Column("count", Integer, nullable=False),
)

# Per-install browser Push API subscriptions for PWA Web Push. These are
# runtime/device endpoints, not user-authored config: one user may install the
# app on multiple devices, and endpoints can rotate or expire independently.
web_push_subscriptions = Table(
    "web_push_subscriptions",
    metadata,
    Column("id", String, primary_key=True),
    Column("user_key", String, nullable=False),
    Column("endpoint", Text, nullable=False),
    Column("p256dh", Text, nullable=False),
    Column("auth", Text, nullable=False),
    Column("device_id", String, nullable=True),
    Column("user_agent", Text, nullable=True),
    Column("device_label", Text, nullable=True),
    Column("enabled", Integer, nullable=False),
    Column("last_success_at", String, nullable=True),
    Column("last_failure_at", String, nullable=True),
    Column("provider_invalidated_at", String, nullable=True),
    Column("failure_count", Integer, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    UniqueConstraint("endpoint", name="uq_web_push_subscriptions_endpoint"),
    Index("ix_web_push_subscriptions_user_enabled", "user_key", "enabled"),
    Index("ix_web_push_subscriptions_enabled", "enabled"),
    Index("ix_web_push_subscriptions_user_device", "user_key", "device_id"),
    Index("ix_web_push_subscriptions_device_enabled", "user_key", "device_id", "enabled"),
)

# Resource ACLs are local enforcement state. The hosted control plane receives
# only safe metadata and desired revisions; it never stores local resource
# content or secret values.
resource_access_policies = Table(
    "resource_access_policies",
    metadata,
    Column("resource_kind", String, primary_key=True),
    Column("resource_id", String, primary_key=True),
    Column("organization_id", String, nullable=True),
    Column("owner_user_id", String, nullable=True),
    Column("owner_email", String, nullable=True),
    Column("access_level", String, nullable=False, server_default=text("'private'")),
    Column("created_by_user_id", String, nullable=True),
    Column("updated_by_user_id", String, nullable=True),
    Column("policy_revision", Integer, nullable=False, server_default=text("0")),
    Column("last_applied_control_plane_revision", Integer, nullable=True),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    CheckConstraint(
        "resource_kind in ('agent', 'vault_secret', 'skill', 'show_page')",
        name="ck_resource_access_policies_kind",
    ),
    CheckConstraint(
        "access_level in ('public', 'scope', 'private')",
        name="ck_resource_access_policies_access_level",
    ),
    Index(
        "ix_resource_access_policies_org_level",
        "organization_id",
        "access_level",
        "resource_kind",
    ),
    Index("ix_resource_access_policies_owner", "owner_user_id", "resource_kind"),
)

resource_access_groups = Table(
    "resource_access_groups",
    metadata,
    Column("resource_kind", String, primary_key=True),
    Column("resource_id", String, primary_key=True),
    Column("group_id", String, primary_key=True),
    Column("organization_id", String, nullable=False),
    Column("created_at", String, nullable=False),
    ForeignKeyConstraint(
        ["resource_kind", "resource_id"],
        ["resource_access_policies.resource_kind", "resource_access_policies.resource_id"],
        ondelete="CASCADE",
    ),
    Index("ix_resource_access_groups_group", "organization_id", "group_id", "resource_kind"),
)

# Vaults — secret management for agents.
# A named secret is referenced by a globally-unique env-style ``name``. Tags are
# the only grouping selector; skill association is stored as reserved
# ``skill:<name>`` tags. Values are envelope-encrypted at rest (storage/vault_crypto.py):
# standard tier under a machine key, protected tier under a password/passkey-derived key.
# ``ciphertext``/``nonce`` are base64 text and ``wrap_meta`` is a JSON blob of the
# wrapped DEK + scheme — there is deliberately no plaintext column. The
# ``vault_secrets`` table is denylisted in ``vibe data query``.
vault_secrets = Table(
    "vault_secrets",
    metadata,
    Column("id", String, primary_key=True),
    # Globally unique, case-preserving shell name ``^[A-Za-z_][A-Za-z0-9_]*$``.
    # The exact UNIQUE(name) keeps existing exact lookup semantics, while the
    # unique lower(name) expression index below atomically rejects case-only
    # duplicates so exact lookup stays unambiguous under concurrent creates.
    Column("name", String, nullable=False),
    Column("tags", Text, nullable=True),  # JSON array
    Column("kind", String, nullable=False, server_default="static"),  # static | keypair (P2)
    Column("protection", String, nullable=False, server_default="standard"),  # standard (P0) | protected (P1)
    Column("signer_kind", String, nullable=True),  # local | hd-seed | external | mpc:<provider> (keypair only)
    Column("source", String, nullable=False, server_default="manual"),  # manual | imported:1password | op-reference
    # Envelope: AES-256-GCM ciphertext/nonce (base64 text); ``wrap_meta`` JSON holds the
    # wrapped DEK + scheme. All null for external/mpc/op-reference (no local key/value).
    Column("ciphertext", Text, nullable=True),
    Column("nonce", Text, nullable=True),
    Column("wrap_meta", Text, nullable=True),
    # JSON array of extra named field envelopes. The default field remains in the
    # legacy ciphertext/nonce/wrap_meta columns for released-version compatibility.
    Column("fields", Text, nullable=True),
    Column("public_meta", Text, nullable=True),  # JSON: desc / pubkey / address / op:// uri
    Column("policy", Text, nullable=True),  # JSON: allowed modes, allowed hosts, always_ask
    Column("last_used_at", String, nullable=True),
    Column("use_count", Integer, nullable=False, server_default="0"),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    UniqueConstraint("name", name="uq_vault_secrets_name"),
    Index("ix_vault_secrets_name_kind", "name", "kind"),
)
Index("uq_vault_secrets_name_folded", func.lower(vault_secrets.c.name), unique=True)

# The opaque source envelope is in state_meta, denied to data query even on rollback.
vault_sources = Table(
    "vault_sources", metadata,
    Column("source_id", String, primary_key=True),
    Column("connected_at", Integer, nullable=False),
    Column("connected_by", String, nullable=False),
    Column("organization_id", String),
    Column("last_look", Integer, nullable=False),
    Column("last_code", String),
    Column("retry_until", Integer),
    Column("look_id", String),
)
vault_source_vaults = Table(
    "vault_source_vaults", metadata,
    Column("source_id", String, primary_key=True),
    Column("vault_id", String, primary_key=True),
    Column("title", String, nullable=False),
    Column("content_version", Integer),
    Column("state", String, nullable=False),
    Column("active_items", Integer, nullable=False),
)
vault_source_requests = Table(
    "vault_source_requests", metadata,
    Column("source_id", String, primary_key=True),
    Column("utc_hour", Integer, primary_key=True),
    Column("requests", Integer, nullable=False),
)

# This side row is value-free. The opaque envelope stays behind the existing
# vault_secrets data-query fence, including when running a released predecessor.
vault_temporary_lifetimes = Table(
    "vault_temporary_lifetimes",
    metadata,
    Column("secret_id", String, primary_key=True),
    Column("request_id", String, nullable=False, unique=True),
    Column("expires_at", String, nullable=False),
    Column("parent_updated_at", String, nullable=False),
    Index("ix_vault_temporary_lifetimes_expiry", "expires_at"),
)

# One queue for everything that needs a human: P0 uses ``provision`` (dynamic ask via
# ``$<NAME>``); ``access``/``sign``/``proxy``/``keygen`` are P1+.
vault_requests = Table(
    "vault_requests",
    metadata,
    Column("id", String, primary_key=True),
    Column("request_type", String, nullable=False),  # provision | access | sign | proxy | keygen
    Column("secret_name", String, nullable=True),
    Column("requester", Text, nullable=True),  # JSON: session_id / agent / run
    Column("delivery", Text, nullable=True),  # JSON
    Column("status", String, nullable=False, server_default="pending"),
    Column("message_id", String, nullable=True),
    Column("created_at", String, nullable=False),
    Column("decided_at", String, nullable=True),
    Column("expires_at", String, nullable=True),
    # Auto-resume callback bookkeeping: set to "pending" when a request transitions to a
    # terminal state (approved/denied/fulfilled/failed/expired) so the daemon sweep enqueues
    # exactly one callback turn to the requesting session, then "sent"/"skipped". NULL = no
    # callback owed (e.g. rows created before this feature, or born-fulfilled).
    Column("callback_status", String, nullable=True),
    Index("ix_vault_requests_status_created", "status", "created_at"),
    Index("ix_vault_requests_status_expires", "status", "expires_at"),
    Index("ix_vault_requests_callback_status", "callback_status", "decided_at"),
)

event.listen(
    vault_requests,
    "after_create",
    DDL(
        """
        create trigger if not exists trg_vault_requests_pending_provision_name_case_insert
        before insert on vault_requests
        when new.request_type = 'provision'
          and new.status = 'pending'
          and new.secret_name is not null
          and exists (
            select 1
            from vault_requests
            where request_type = 'provision'
              and status = 'pending'
              and secret_name is not null
              and lower(secret_name) = lower(new.secret_name)
              and secret_name <> new.secret_name
          )
        begin
          select raise(abort, 'vault pending provision name case conflict');
        end
        """
    ),
)
event.listen(
    vault_requests,
    "after_create",
    DDL(
        """
        create trigger if not exists trg_vault_requests_pending_provision_name_case_update
        before update of request_type, status, secret_name on vault_requests
        when new.request_type = 'provision'
          and new.status = 'pending'
          and new.secret_name is not null
          and exists (
            select 1
            from vault_requests
            where id <> new.id
              and request_type = 'provision'
              and status = 'pending'
              and secret_name is not null
              and lower(secret_name) = lower(new.secret_name)
              and secret_name <> new.secret_name
          )
        begin
          select raise(abort, 'vault pending provision name case conflict');
        end
        """
    ),
)

# Metadata + audit of active unlock grants. Key material is NEVER stored here;
# resident avault agent delivery material wires in later as process-local opaque
# state. The member set is frozen at grant time and keyed by the first-class grant id.
vault_grants = Table(
    "vault_grants",
    metadata,
    Column("id", String, primary_key=True),
    Column("member_snapshot", Text, nullable=False),  # JSON: frozen protected secret-name set
    Column("source_selector", Text, nullable=True),  # JSON: env/tag/skill source that produced the grant
    Column("request_id", String, nullable=True),
    Column("session_id", String, nullable=True),
    Column("purpose", String, nullable=False, server_default="run"),  # run | fetch | inject
    Column("status", String, nullable=False, server_default="active"),  # active | reserved | expired | revoked
    Column("one_shot", Integer, nullable=False, server_default=text("0")),
    Column("created_at", String, nullable=False),
    Column("expires_at", String, nullable=False),
    Column("revoked_at", String, nullable=True),
    Column("agent_ready", Integer, nullable=False, server_default=text("0")),
    Column("agent_ready_at", String, nullable=True),
    Index("ix_vault_grants_status_expires", "status", "expires_at"),
    Index("ix_vault_grants_request", "request_id"),
    Index("ix_vault_grants_session_purpose", "session_id", "purpose"),
)

vault_auth_factors = Table(
    "vault_auth_factors",
    metadata,
    Column("id", String, primary_key=True),
    Column("kind", String, nullable=False),
    Column("label", Text, nullable=True),
    Column("rp_id", String, nullable=False),
    Column("credential_id", Text, nullable=False),
    Column("public_key", Text, nullable=False),
    Column("alg", Integer, nullable=False),
    Column("sign_count", Integer, nullable=False, server_default=text("0")),
    Column("transports", Text, nullable=True),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Column("last_used_at", String, nullable=True),
    Column("disabled_at", String, nullable=True),
    Column("aaguid", String(36), nullable=True),
    Column("provider_id", String(64), nullable=True),
    Column("probe_salt", Text(), nullable=True),
    Column("probe_fp", String(64), nullable=True),
    Column("status", String(32), nullable=True),
    Column("last_verified_at", String(), nullable=True),
    Column("verified_surfaces_json", Text(), nullable=True),
    Column("user_handle", Text(), nullable=True),
    UniqueConstraint("credential_id", name="uq_vault_auth_factors_credential_id"),
    Index("ix_vault_auth_factors_kind_rp", "kind", "rp_id", "disabled_at"),
)

vault_operation_challenges = Table(
    "vault_operation_challenges",
    metadata,
    Column("id", String, primary_key=True),
    Column("operation", String, nullable=False),
    Column("secret_name", String, nullable=True),
    Column("secret_id", String, nullable=True),
    Column("secret_updated_at", String, nullable=True),
    Column("challenge_hash", String, nullable=False),
    Column("rp_id", String, nullable=False),
    Column("origin", Text, nullable=False),
    Column("expires_at", String, nullable=False),
    Column("consumed_at", String, nullable=True),
    Column("factor_id", String, nullable=True),
    Column("created_at", String, nullable=False),
    Index("ix_vault_operation_challenges_lookup", "operation", "secret_name", "expires_at"),
    Index("ix_vault_operation_challenges_consumed", "consumed_at", "expires_at"),
)

# Short-lived (5-min) staged Protected replacement envelope held between Phase 1 (seal)
# and Phase 2 (independent sandbox proof & atomic commit) for signing-key / HD-wallet
# Standard->Protected conversion. `vault_secrets` stays untouched until Phase 2 verifies.
vault_standard_upgrade_staged = Table(
    "vault_standard_upgrade_staged",
    metadata,
    Column("verify_challenge_id", String, primary_key=True),
    Column("commit_id", String, nullable=False, unique=True),
    Column("secret_id", String, nullable=False),
    Column("secret_name", String, nullable=False),
    Column("mode", String, nullable=False),
    Column("secret_updated_at", String, nullable=False),
    Column("secret_use_count", Integer, nullable=False),
    Column("secret_last_used_at", String, nullable=True),
    Column("ciphertext", Text, nullable=False),
    Column("nonce", Text, nullable=False),
    Column("wrap_meta", Text, nullable=False),
    Column("staged_envelope_sha256", String, nullable=False),
    Column("proof_nonce", String, nullable=False),
    Column("slots_json", Text, nullable=False),
    Column("expected_public_json", Text, nullable=False),
    Column("enabled_account_count", Integer, nullable=True),
    Column("owner_session_binding", String, nullable=False),
    Column("rp_id", String, nullable=False),
    Column("origin", Text, nullable=False),
    Column("factor_id", String, nullable=True),
    Column("expires_at", String, nullable=False),
    Column("created_at", String, nullable=False),
    Index("ix_vault_standard_upgrade_staged_secret", "secret_name", "expires_at"),
    Index("ix_vault_standard_upgrade_staged_expiry", "expires_at"),
)

# Reader-first storage for immutable audit ACL snapshots. Writers still inline
# snapshots until the coordinated compatibility-epoch activation.
vault_audit_access_snapshots = Table(
    "vault_audit_access_snapshots",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("snapshot", Text, nullable=False, unique=True),
)

# Append-only audit log. Secret VALUES never appear here — only names, requesters,
# and delivery summaries.
vault_audit = Table(
    "vault_audit",
    metadata,
    Column("id", String, primary_key=True),
    Column("ts", String, nullable=False),
    Column("event", String, nullable=False),  # created/updated/deleted/delivered/denied/granted/...
    Column("secret_name", String, nullable=True),
    Column("requester", Text, nullable=True),
    Column("delivery", Text, nullable=True),
    Column("request_id", String, nullable=True),
    Column("grant_id", String, nullable=True),
    Index("ix_vault_audit_ts", "ts"),
    Index("ix_vault_audit_secret_ts", "secret_name", "ts"),
    Index("ix_vault_audit_secret_event_ts_id", "secret_name", "event", "ts", "id"),
)

imported_state_tables = [
    show_pages,
    background_runs,
    background_tasks,
    scope_settings,
    auth_codes,
    agent_sessions,
    runtime_records,
    scopes,
    messages,
    agent_events,
    show_session_events,
    web_push_subscriptions,
]

# Answer receipts bind client retries to one existing Delivery, never a second execution.
message_answer_operations = Table(
    "message_answer_operations", metadata,
    Column("session_id", String, primary_key=True),
    Column("principal", String, primary_key=True),
    Column("operation_id", String, primary_key=True),
    Column("request_id", String, nullable=False),
    Column("fingerprint", Text, nullable=False),
    Column("choice", Text, nullable=False),
    Column("delivery_id", String, nullable=True),
    Column("receipt_json", Text, nullable=True),
    Index("ix_message_answer_operations_winner", "session_id", "request_id", "delivery_id"),
)


live_activity_trackings = Table(
    "live_activity_trackings",
    metadata,
    Column("activity_id", String, primary_key=True),
    *[Column(name, String, nullable=False) for name in (
        "owner_user_key", "session_id", "turn_id", "push_registration_id",
        "activity_token", "status", "last_phase",
    )],
    Column("scope", String, nullable=False, server_default="turn"),
    Column("last_busy_at", Integer),
    Column("last_turn_id", String),
    Column("stop_reason", String),
    *[Column(name, Integer, nullable=False) for name in (
        "last_timestamp", "confirmed_at", "requested_at", "created_at", "updated_at", "expires_at", "started_at",
    )],
    Column("ended_at", Integer),
    Column("authorization_json", Text),
    Column("pending_state", Text),
    Column("retry_count", Integer, nullable=False, server_default="0"),
    Column("retry_at", Integer, nullable=False, server_default="0"),
    Index("ix_live_activity_status", "status", "expires_at"),
    Index("ix_live_activity_registration", "push_registration_id", "status"),
)
