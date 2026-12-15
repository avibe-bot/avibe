import type { Tab } from './popup-state';

export function fixtureTab(tab: chrome.tabs.Tab | undefined, origin: string): Tab | undefined {
  if (tab?.id === undefined || !tab.url || tab.pendingUrl) return;
  const url = new URL(tab.url);
  if (url.origin !== origin) return;
  return { id: tab.id, title: tab.title || url.hostname, url: url.href };
}

interface GroupEvents {
  changed(): void;
  removed(id: number): void;
  tabCreated(tab: chrome.tabs.Tab): void;
}

export class BrowserGroup {
  constructor(private readonly origin: string) {}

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
    return fixtureTab(tab, this.origin);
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
    return (await chrome.tabs.query({ groupId })).flatMap((tab) => fixtureTab(tab, this.origin) ?? []);
  }

  async includeChild(groupId: number, tab: chrome.tabs.Tab) {
    const { id, openerTabId } = tab;
    if (id === undefined || openerTabId === undefined || tab.groupId !== chrome.tabGroups.TAB_GROUP_ID_NONE) return;
    const [group, opener, child] = await Promise.all([chrome.tabGroups.get(groupId), chrome.tabs.get(openerTabId), chrome.tabs.get(id)]);
    if (opener.groupId === groupId && fixtureTab(opener, this.origin) && child.windowId === group.windowId &&
        child.groupId === chrome.tabGroups.TAB_GROUP_ID_NONE) {
      await chrome.tabs.group({ tabIds: id, groupId });
    }
  }
}
