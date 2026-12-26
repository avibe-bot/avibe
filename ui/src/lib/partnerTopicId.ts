/** The address of a topic with a partner. It is only ever ended, never archived: its page, its box and what waits in it stay. */
export const isPartnerTopicId = (id: string): boolean => /^top[a-z0-9]{10}$/.test(id);
