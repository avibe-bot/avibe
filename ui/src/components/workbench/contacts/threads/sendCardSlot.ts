// SCRATCH (the mail-threads lab), never merged. Where a chat row asks for the card of a letter that waits: the
// lab puts its card here, a real build reads the letter from the server.
import type { ReactNode } from 'react';

export const sendCardSlot: { render: ((letterId: string) => ReactNode) | null } = { render: null };
