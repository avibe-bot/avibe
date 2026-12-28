"""What the owner has seen of a thread of letters. Whatever came before there were threads counts as seen. And an index of what went
out to ordinary addresses."""
from datetime import datetime, timezone
import json

import sqlalchemy as sa
from alembic import op

revision = "20261228_0156"
down_revision = "20261228_0155"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "mail_seen",
        sa.Column("thread", sa.String(), primary_key=True),
        sa.Column("at", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_mail_letters_went", "mail_letters", ["date", "id"], if_not_exists=True,
                    sqlite_where=sa.text("route = 'outgoing' AND instr(peer_instance_id, '@') > 0"))
    now = datetime.now(timezone.utc).isoformat()
    op.get_bind().execute(sa.text("INSERT OR IGNORE INTO state_meta(key, value_json, updated_at) VALUES ('letters.seen_since', :at, :now)"),
                          dict(at=json.dumps(now), now=now))


def downgrade() -> None:
    op.drop_index("ix_mail_letters_went", table_name="mail_letters", if_exists=True)
    op.drop_table("mail_seen", if_exists=True)
