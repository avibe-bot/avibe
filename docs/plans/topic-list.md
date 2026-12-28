# Workbench topic list: server contract

A topic is a visible foreground Workbench chat, not another transcript. Its place is its current Project or the root. Reuse existing Session identity, placement, project access, ordered Projects, Inbox unread and message revisions. No schema changes. Preserve the old API and stream with `experimental.topic-list` off.

- Verify moving a running chat before exposing it. Existing scope-move tests cover IM cache invalidation but not what happens to the live native client, queued dispatch, project instructions, or the last reply when the old Project is archived. A new anchor can orphan a client; a re-derived project base can change its instructions.
- Read a snapshot, one page or one row with one consistent visibility boundary. Verify equal timestamps, pins, a moving cursor boundary, hidden or missing scopes, active memberships, and count conservation. Pin statement count and indexed message access on synthetic history; the old Session pages have neither result previews nor grouped counts.
- Allow only an explicit placement edit and require confirmation for a shared destination. Verify the rights of both ends under the write lock. Enrich the existing live events for eligible chats, not all Inbox messages; verify withdrawal, edits, off-state payloads and read cost. No new runtime, search, creation, or partner-topic behavior.
