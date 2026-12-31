import { describe, expect, it } from 'vitest';

import i18n from '../../i18n';
import { activityText } from './rules';
import type { DeviceActivity } from './types';

// A device no longer in the list is a phrase, not a name: in Chinese its sentences have no space
// around it, while a name keeps the ones that set it off. Every sentence that names a device has one.

const at = '2026-11-25T01:00:00.000Z';
const entry = (device: string | null, event: DeviceActivity['event']): DeviceActivity => ({ id: 'a', at, device, event });

describe('activityText · a device no longer listed', () => {
  it('says its sentences without a space in Chinese', async () => {
    const t = await i18n.changeLanguage('zh');
    expect(activityText(t, 'zh', entry(null, { kind: 'signedOut', actor: 'Max 的 MacBook Pro' })))
      .toBe('一台已不在列表里的设备已被退出 · 由 Max 的 MacBook Pro 操作');
    expect(activityText(t, 'zh', entry(null, { kind: 'signedOut', actor: null }))).toBe('一台已不在列表里的设备已被退出');
    expect(activityText(t, 'zh', entry(null, { kind: 'signedIn' }))).toBe('一台已不在列表里的设备登录');
    expect(activityText(t, 'zh', entry(null, { kind: 'alarmCreated', label: '06:30 起床', confirmed: true })))
      .toBe('创建闹钟「06:30 起床」，已在一台已不在列表里的设备上确认');
    expect(activityText(t, 'zh', entry('iPhone 15 Pro', { kind: 'reminderCreated', label: null, confirmed: true })))
      .toBe('创建了一个提醒，已在 iPhone 15 Pro 上确认');
    // A name keeps its space.
    expect(activityText(t, 'zh', entry('iPhone 15 Pro', { kind: 'signedOut', actor: null }))).toBe('iPhone 15 Pro 已被退出');
  });

  it('says where a first sign-in came from, and that the link in the mail ended a device', async () => {
    const t = await i18n.changeLanguage('zh');
    expect(activityText(t, 'zh', entry('Safari · iPhone', { kind: 'firstSignedIn', country: 'CN', ip: '203.0.113.24' })))
      .toBe('Safari · iPhone 首次登录 · 中国 · 203.0.113.24');
    expect(activityText(t, 'zh', entry('Safari · iPhone', { kind: 'firstSignedIn' }))).toBe('Safari · iPhone 首次登录');
    expect(activityText(t, 'zh', entry(null, { kind: 'firstSignedIn', country: 'ZZ9' }))).toBe('一台已不在列表里的设备首次登录');
    expect(activityText(t, 'zh', entry('Safari · iPhone', { kind: 'signedOut', link: true }))).toBe('Safari · iPhone 已被退出 · 由邮件里的链接操作');
  });

  it('says who asked, who answered and who turned the switch', async () => {
    const t = await i18n.changeLanguage('zh');
    const name = 'Safari · iPhone';
    const said = (event: DeviceActivity['event']) => activityText(t, 'zh', entry(name, event));
    expect(said({ kind: 'asked', country: 'CN', ip: '203.0.113.24' })).toBe('Safari · iPhone 等待确认 · 中国 · 203.0.113.24');
    expect(said({ kind: 'letIn', actor: 'iPhone 15 Pro' })).toBe('Safari · iPhone 已确认 · 由 iPhone 15 Pro 操作');
    expect(said({ kind: 'letIn', actor: null })).toBe('Safari · iPhone 已确认');
    expect(said({ kind: 'letIn', passkey: true })).toBe('Safari · iPhone 已由通行密钥确认');
    expect(said({ kind: 'passkeyMade', key: 'apple_passwords' })).toBe('创建了通行密钥 苹果「密码」');
    expect(said({ kind: 'passkeyRemoved', key: 'Safari · macOS', actor: 'iPhone 15 Pro' })).toBe('删除了通行密钥 Safari · macOS · 由 iPhone 15 Pro 操作');
    expect(said({ kind: 'keptOut', actor: 'iPhone 15 Pro' })).toBe('Safari · iPhone 已被拒绝 · 由 iPhone 15 Pro 操作');
    expect(said({ kind: 'keptOut', link: true })).toBe('Safari · iPhone 已被拒绝 · 由邮件里的链接操作');
    expect(said({ kind: 'guardOn', actor: 'iPhone 15 Pro' })).toBe('「新设备需要我确认」已打开 · 由 iPhone 15 Pro 操作');
    expect(said({ kind: 'guardOff' })).toBe('「新设备需要我确认」已关闭');
  });

  it('says the same in English', async () => {
    const t = await i18n.changeLanguage('en');
    expect(activityText(t, 'en', entry(null, { kind: 'signedOut', actor: 'Max’s MacBook Pro' })))
      .toBe('A device no longer in the list was signed out · from Max’s MacBook Pro');
    expect(activityText(t, 'en', entry(null, { kind: 'signedIn' }))).toBe('A device no longer in the list signed in');
    expect(activityText(t, 'en', entry(null, { kind: 'reminderCreated', label: null, confirmed: true })))
      .toMatch(/, confirmed on a device no longer in the list$/);
  });
});
