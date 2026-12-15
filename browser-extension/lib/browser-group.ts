import type { Tab } from './popup-state';

export function fixtureTab(tab: chrome.tabs.Tab | undefined, origin: string): Tab | undefined {
  if (tab?.id === undefined || !tab.url || tab.pendingUrl) return;
  const url = new URL(tab.url);
  if (url.origin !== origin) return;
  return { id: tab.id, title: tab.title || url.hostname, url: url.href };
}

export interface GroupLocation {
  id: number;
  windowId: number;
}

export class BrowserGroup {
  private group?: GroupLocation;

  constructor(private readonly origin: string, private readonly update: () => void, private readonly emptied: () => void) {}

  listen() {
    chrome.tabs.onUpdated.addListener((_id, info) => {
      if (info.groupId !== undefined || info.url !== undefined || info.title !== undefined || info.status === 'complete') this.update();
    });
    chrome.tabs.onActivated.addListener(() => this.update());
    chrome.tabs.onDetached.addListener(() => this.update());
    chrome.tabs.onRemoved.addListener(() => this.update());
    chrome.tabs.onCreated.addListener((tab) => { void this.includeChild(tab).catch(() => this.update()); });
    chrome.tabGroups.onRemoved.addListener(({ id }) => {
      if (this.group?.id === id) {
        this.end();
        this.emptied();
      }
    });
  }

  async activeTab(windowId: number): Promise<Tab | undefined> {
    const [tab] = await chrome.tabs.query({ active: true, windowId });
    return fixtureTab(tab, this.origin);
  }

  async begin(windowId: number, expected: Tab) {
    if (this.group) throw new Error('Browser is already in use');
    const active = await this.activeTab(windowId);
    if (!active || active.id !== expected.id || active.url !== expected.url) throw new Error('The tab changed');
    const id = await chrome.tabs.group({ tabIds: active.id, createProperties: { windowId } });
    const group = { id, windowId };
    this.group = group;
    try {
      await chrome.tabGroups.update(id, { title: 'Avibe', color: 'cyan' });
      if (!(await this.list()).some((tab) => tab.id === active.id && tab.url === expected.url)) throw new Error('The tab changed');
      return group;
    } catch (error) {
      this.end();
      throw error;
    }
  }

  async restore(group: GroupLocation): Promise<boolean> {
    this.group = group;
    const existing = await chrome.tabGroups.query({});
    if (this.group === group && existing.some(({ id, windowId }) => id === group.id && windowId === group.windowId)) return true;
    this.end();
    return false;
  }

  async list(): Promise<Tab[]> {
    const group = this.group;
    if (!group) return [];
    const tabs = await chrome.tabs.query({ groupId: group.id, windowId: group.windowId });
    return this.group === group ? tabs.flatMap((tab) => fixtureTab(tab, this.origin) ?? []) : [];
  }

  end() { this.group = undefined; }

  private async includeChild(tab: chrome.tabs.Tab) {
    const group = this.group;
    const { id, openerTabId } = tab;
    if (!group || id === undefined || openerTabId === undefined || tab.windowId !== group.windowId || tab.groupId !== -1) return;
    const [opener, child] = await Promise.all([chrome.tabs.get(openerTabId), chrome.tabs.get(id)]);
    if (this.group === group && opener.groupId === group.id && fixtureTab(opener, this.origin) && child.groupId === -1) {
      await chrome.tabs.group({ tabIds: id, groupId: group.id });
    }
  }
}
