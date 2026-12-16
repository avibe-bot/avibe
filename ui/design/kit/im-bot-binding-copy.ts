// Draft copy for the IM Bot binding (approved 2026-12-16); moves to src/i18n when the selector ships.

/** The owner's choice (12-16, 「IM 选 A」): what the Bot does for the other people in a room. */
export const CLAUSE_A = '对其他人，它会帮忙，但不替他们用你的凭据，也不说你在别处讲过的话。';

/** A bound DM user's sentence: one person, so whether that person counts as you, without a pronoun. */
export function dmSentence(user: string, bot: string, admin: boolean) {
  return admin
    ? `${user} 的私聊会进${bot}的同一个对话；这位管理员会被当作你本人。`
    : `${user} 的私聊会进${bot}的同一个对话；它会帮这位用户，但不替对方用你的凭据，也不说你在别处讲过的话。`;
}

/** The sentence at the binding, true under the room's own switches: who reaches the Bot, then who counts as you. */
export function bindSentence(o: { length: 's' | 'm'; bot: string; place?: string; bind: boolean; mention: boolean }) {
  const { length, bot, place = '这个群', bind, mention } = o;
  if (length === 's') {
    const who = bind ? '绑定用户' : '任何人';
    return mention ? `${who} @ ${bot}的话都进它的同一个对话；管理员被当作你。` : `${who}的话都进${bot}的同一个对话；管理员被当作你。`;
  }
  const who = bind ? `绑定用户在${place}里` : `${place}里任何人`;
  return mention
    ? `${who} @ ${bot}的话，都进它的同一个对话；标为管理员的用户会被当作你本人。`
    : `${who}说的话，都进${bot}的同一个对话；标为管理员的用户会被当作你本人。`;
}

/** The bind-code card's fact (owner, 12-16 18:21, 「用 1：一行」), with the main Bot's name. */
export function bindCodeSentence(mainBot: string) {
  return `用这个码绑定的人，私聊会进${mainBot}的同一个对话。`;
}
