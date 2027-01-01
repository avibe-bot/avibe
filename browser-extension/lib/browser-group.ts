import type { Tab } from './popup-state';

export function fixtureTab(tab: chrome.tabs.Tab | undefined, origin: string): Tab | undefined {
  return browserTab(tab, origin);
}

// Chrome shows us the address of its own store after a click on the icon, but lets no extension read a page there.
const unreadableHosts = new Set(['chromewebstore.google.com', 'chrome.google.com']);

export function browserTab(tab: chrome.tabs.Tab | undefined, requiredOrigin?: string, accountHost?: string): Tab | undefined {
  if (tab?.id === undefined || !tab.url || tab.pendingUrl) return;
  const url = URL.parse(tab.url);
  if (!url || (url.protocol !== 'http:' && url.protocol !== 'https:') || url.username || url.password ||
      (requiredOrigin && url.origin !== requiredOrigin) || url.hostname === accountHost || unreadableHosts.has(url.hostname)) return;
  return { id: tab.id, title: tab.title || url.hostname, url: url.href };
}

interface GroupEvents {
  changed(): void;
  removed(id: number): void;
  tabCreated(tab: chrome.tabs.Tab): void;
}

export class BrowserGroup {
  constructor(private readonly origin?: string, private readonly accountHost?: string) {}

  private eligible(tab: chrome.tabs.Tab | undefined) {
    return browserTab(tab, this.origin, this.accountHost);
  }

  listen({ changed, removed, tabCreated }: GroupEvents) {
    chrome.tabs.onUpdated.addListener((_id, info) => {
      if (info.groupId !== undefined || info.url !== undefined || info.title !== undefined || info.status === 'complete') changed();
    });
    chrome.tabs.onActivated.addListener(changed);
    chrome.tabs.onDetached.addListener(changed);
    chrome.tabs.onRemoved.addListener(changed);
    chrome.tabs.onCreated.addListener(tabCreated);
    chrome.tabGroups.onRemoved.addListener(({ id }) => removed(id));
  }

  async activeTab(windowId: number): Promise<Tab | undefined> {
    const [tab] = await chrome.tabs.query({ active: true, windowId });
    return this.eligible(tab);
  }

  async begin(windowId: number, expected: Tab) {
    const active = await this.activeTab(windowId);
    if (!active || active.id !== expected.id || active.url !== expected.url) throw new Error('The tab changed');
    const id = await chrome.tabs.group({ tabIds: active.id, createProperties: { windowId } });
    await chrome.tabGroups.update(id, { title: 'Avibe', color: 'cyan' });
    if (!(await this.list(id)).some((tab) => tab.id === active.id && tab.url === expected.url)) throw new Error('The tab changed');
    return id;
  }

  async exists(id: number): Promise<boolean> {
    try {
      const group = await chrome.tabGroups.get(id);
      return group.id === id;
    } catch {
      // A group that Chrome cannot confirm has no live handover.
      return false;
    }
  }

  async list(groupId: number | undefined): Promise<Tab[]> {
    if (groupId === undefined) return [];
    return (await chrome.tabs.query({ groupId })).flatMap((tab) => this.eligible(tab) ?? []);
  }

  async includeChild(groupId: number, tab: chrome.tabs.Tab) {
    const { id, openerTabId } = tab;
    if (id === undefined || openerTabId === undefined || tab.groupId !== chrome.tabGroups.TAB_GROUP_ID_NONE) return;
    const [group, opener, child] = await Promise.all([chrome.tabGroups.get(groupId), chrome.tabs.get(openerTabId), chrome.tabs.get(id)]);
    if (opener.groupId === groupId && this.eligible(opener) && child.windowId === group.windowId &&
        child.groupId === chrome.tabGroups.TAB_GROUP_ID_NONE) {
      await chrome.tabs.group({ tabIds: id, groupId });
    }
  }
}
