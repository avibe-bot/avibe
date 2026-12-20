"""Frozen SQL shared by the tap read, metadata DDL and migration proof."""

TAP_INDEX = 'ix_messages_envelope_tap'
TAP_KEY = "CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json,'$.quick_reply_for') END"
TAP_STAMP = 'coalesce(delivered_at,created_at)'
TAP_PREDICATE = f"author='user' AND {TAP_KEY} IS NOT NULL"
