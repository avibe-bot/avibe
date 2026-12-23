export type MailCheckCause = 'key' | 'moved';
export type MailCheckState = 'open' | 'kept' | 'blocked';
export type MailCheckAnswer = 'yes' | 'no' | 'allow_again';

export interface MailCheckBot {
  handle: string;
  session_id: string;
  name: string;
}

export interface MailCheckCard {
  instance_id: string;
  key_id: string;
  address: string;
  cause: MailCheckCause;
  can_confirm: boolean;
  state: MailCheckState;
  /** Number of letters (101 means "more than 100" when open). */
  letters: number;
  placed_at: string;
  answered_at: string | null;
  bot: MailCheckBot;
}

export interface MailCheckAnswerRequest {
  instance_id: string;
  key_id: string;
  address: string;
  cause: MailCheckCause;
  answer: MailCheckAnswer;
}

export type MailCheckAnswerResponse =
  | { status: 200; card: MailCheckCard | null }
  | { status: 409; card: MailCheckCard | null }
  | { status: 503; error: 'later' };

/** Raised when a mail-check answer request did not receive a valid answer from Avibe itself. */
export class MailCheckLostAnswerError extends Error {
  constructor() {
    super('mail_check_lost_answer');
    this.name = 'MailCheckLostAnswerError';
  }
}
