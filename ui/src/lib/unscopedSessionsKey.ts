// Sentinel group id for active standalone chats ("Not in a Project") in the
// legacy Projects list while the topic-list switch is off. Lives in its own
// module so tests that partially mock WorkbenchProjectsContext stay valid, and
// never collides with server project ids (`proj_<hex>`).
export const UNSCOPED_SESSIONS_KEY = '__unscoped__';
