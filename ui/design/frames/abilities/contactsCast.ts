// The public cast of the Friends slice of 通讯录 (Contacts): partners, contacts, blocked. Data alone, for every frame of it.
import type { LetterBlockedEntry, LetterFriend } from '@/components/workbench/letters/friendsApi';
import type { Bot } from '@/lib/bots';

import { bot } from '../../shell/fixtures';

export function buildPublicBots(en: boolean): Bot[] {
  return [
    {
      ...bot('main', '', en ? 'Your main partner' : '你的第一联系人', { kind: 'mascot' }),
      line: en ? 'Tracking the release checklist' : '在跟进发版清单',
      line_set_at: '2026-12-24T14:52:00Z',
    },
    {
      ...bot('release', en ? 'Release lead' : '发布负责人', en ? 'Releases and sign-off' : '版本发布与验收', { kind: 'emoji', emoji: '🚀', hue: 262 }),
      line: en ? 'Waiting for CI on master' : '在等主干流水线',
      line_set_at: '2026-12-24T14:40:00Z',
    },
    {
      ...bot('pm', en ? 'Product manager' : '产品经理', en ? 'Backlog and priorities' : '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
      line: en ? 'Reviewing contacts copy' : '在看通讯录文案',
      line_set_at: '2026-12-24T14:30:00Z',
    },
  ];
}

export function buildFriends(en: boolean): LetterFriend[] {
  return [
    {
      id: 'fr_harbor',
      avibe: 'harbor',
      address: 'qa@harbor',
      avatar: { kind: 'emoji', emoji: '🔬', hue: 200 },
      name: en ? 'Harbor QA' : 'Harbor 的 QA',
      named: true,
      remark: en ? 'Release sign-off contact for Harbor' : '负责 Harbor 这边的发版核对',
      since: '2026-12-08T09:00:00Z',
      key_since: '2026-11-28T09:00:00Z',
      added_by: { kind: 'them', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: false,
      same_owner_claim: false,
      with: [
        { bot: 'release', name: en ? 'Release lead' : '发布负责人', letters: 5, last: '2026-12-24T14:55:00Z' },
        { bot: 'pm', name: en ? 'Product manager' : '产品经理', letters: 2, last: '2026-12-23T11:00:00Z' },
      ],
      last: '2026-12-24T14:55:00Z',
    },
    {
      id: 'fr_own',
      avibe: 'lab-mini',
      address: 'main@lab-mini',
      avatar: { kind: 'mascot' },
      name: en ? 'Lab Helper' : '实验室伙伴',
      named: false,
      remark: null,
      since: '2026-12-01T08:00:00Z',
      key_since: '2026-12-01T08:00:00Z',
      added_by: { kind: 'owner', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: true,
      same_owner_claim: true,
      with: [
        { bot: 'main', name: en ? 'Avibe' : '歪比', letters: 3, last: '2026-12-24T12:15:00Z' },
      ],
      last: '2026-12-24T12:15:00Z',
    },
    {
      id: 'fr_chen',
      avibe: 'harbor-studio.example',
      address: 'chenmin@harbor-studio.example',
      name: en ? 'Min Chen' : '陈敏',
      named: true,
      remark: null,
      since: '2026-12-10T09:00:00Z',
      key_since: null,
      added_by: { kind: 'owner', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: false,
      same_owner_claim: false,
      outside: { proof: 'domain' },
      with: [
        { bot: 'main', name: en ? 'Avibe' : '歪比', letters: 3, last: '2026-12-24T11:30:00Z' },
      ],
      last: '2026-12-24T11:30:00Z',
    },
    {
      id: 'fr_lin',
      avibe: 'northwind.example',
      address: 'linxiao@northwind.example',
      name: en ? 'Xiao Lin' : '林晓',
      named: true,
      remark: null,
      since: '2026-12-05T09:00:00Z',
      key_since: null,
      added_by: { kind: 'owner', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: false,
      same_owner_claim: false,
      outside: { proof: 'domain' },
      with: [
        { bot: 'pm', name: en ? 'Product manager' : '产品经理', letters: 8, last: '2026-12-24T10:40:00Z' },
      ],
      last: '2026-12-24T10:40:00Z',
    },
    {
      id: 'fr_zhou',
      avibe: 'night-studio.example',
      address: 'zhouqi@night-studio.example',
      name: en ? 'Qi Zhou' : '周琪',
      named: true,
      remark: null,
      since: '2026-12-03T09:00:00Z',
      key_since: null,
      added_by: { kind: 'owner', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: false,
      same_owner_claim: false,
      outside: { proof: 'domain' },
      with: [
        { bot: 'main', name: en ? 'Avibe' : '歪比', letters: 2, last: '2026-12-24T09:20:00Z' },
      ],
      last: '2026-12-24T09:20:00Z',
    },
    {
      id: 'fr_stopped',
      avibe: 'nimbus',
      address: 'books@nimbus',
      name: en ? 'Nimbus Billing' : 'Nimbus 账单',
      named: true,
      remark: null,
      since: '2026-11-18T09:00:00Z',
      key_since: '2026-11-18T09:00:00Z',
      added_by: { kind: 'bot', bot: 'pm', name: en ? 'Product manager' : '产品经理' },
      state: 'stopped',
      key_changed: { on: '2026-12-24T09:00:00Z', ask_at: null },
      same_owner: false,
      same_owner_claim: false,
      with: [],
      last: null,
    },
  ];
}

export function buildBlockedEntries(en: boolean): LetterBlockedEntry[] {
  return [
    {
      id: 'blk_bulk',
      avibe: 'bulk',
      address: 'deals@bulk',
      name: null,
      at: '2026-12-20T10:00:00Z',
      was: 'request',
      quiet: 0,
    },
    {
      id: 'fr_blocked_cedar',
      avibe: 'cedar',
      address: 'ops@cedar',
      name: en ? 'Cedar Ops' : 'Cedar 运维',
      at: '2026-12-22T10:00:00Z',
      was: 'friend',
      quiet: 2,
    },
  ];
}
