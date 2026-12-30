/**
 * Single source of truth for the default page size of workbench session/topic
 * groups — both the initial row count on expand and the step added by each
 * "Load more" tap — across Projects, unscoped chats, and the root/Project
 * groups of the topic list on both desktop sidebar and mobile Workbench.
 *
 * Partner-card topics keep their own smaller page size (`PARTNER_TOPICS_PAGE_SIZE`).
 */
export const WORKBENCH_LIST_PAGE_SIZE = 8;
