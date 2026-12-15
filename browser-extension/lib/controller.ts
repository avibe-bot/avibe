import { BrowserGroup } from './browser-group';
import { isPending, sameOffer, type Active, type Instance, type InstanceRow, type Offer, type PopupCommand, type Snapshot } from './popup-state';

export const fixtureKey = 'popupFixture';
const account = { email: 'browser@example.test' };
const now = () => Date.now() / 1000;

export interface FixtureInstance extends Instance {
  eligible?: boolean;
  identityMismatch?: boolean;
}

interface Fixture {
  instances: FixtureInstance[];
  offers?: Offer[];
}

interface Preferences {
  signedIn: boolean;
  confirmedSetup: boolean;
  connected: [string, string][];
  dismissed: string[];
  handover?: { active: Active; groupId: number };
  ended?: Snapshot['ended'];
}

const defaults: Fixture = { instances: [
  { id: 'home', name: 'Home', origin: 'https://home.example.test', kind: 'personal' },
  { id: 'studio', name: 'Studio', origin: 'https://studio.example.test', kind: 'organization' },
] };
const emptyPreferences: Preferences = { signedIn: false, confirmedSetup: false, connected: [], dismissed: [] };

export class FixtureController {
  private readonly group: BrowserGroup;
  private preferences = emptyPreferences;
  private fixture = defaults;
  private issue?: Snapshot['issue'];
  private queue: Promise<unknown> = Promise.resolve();
  private expiration?: ReturnType<typeof setTimeout>;

  constructor(origin: string) {
    this.group = new BrowserGroup(origin);
  }

  start() {
    this.enqueue(async () => {
      const { popupPreferences, popupFixture } = await chrome.storage.session.get([fixtureKey, 'popupPreferences']);
      this.preferences = (popupPreferences as Preferences | undefined) ?? emptyPreferences;
      this.fixture = (popupFixture as Fixture | undefined) ?? defaults;
      const groupId = this.preferences.handover?.groupId;
      if (groupId === undefined) this.changed();
      else await this.reconcileGroup(groupId);
    });
    this.group.listen({
      changed: () => this.changed(),
      removed: (groupId) => { void this.enqueue(() => this.reconcileGroup(groupId)); },
      tabCreated: (tab) => { void this.enqueue(async () => {
        const groupId = this.preferences.handover?.groupId;
        if (groupId !== undefined) await this.group.includeChild(groupId, tab).catch(() => this.changed());
      }); },
    });
    chrome.storage.session.onChanged.addListener((changes) => {
      const fixture = changes[fixtureKey];
      if (fixture) this.enqueue(async () => {
        this.fixture = (fixture.newValue as Fixture | undefined) ?? defaults;
        this.changed();
      });
    });
    chrome.runtime.onMessage.addListener((message, sender, respond) => {
      if (sender.id !== chrome.runtime.id || sender.url !== chrome.runtime.getURL('popup.html')) return;
      this.enqueue(() => this.handle(message as PopupCommand)).then(respond, () => respond(null));
      return true;
    });
  }

  private enqueue<T>(operation: () => Promise<T>) {
    const next = this.queue.then(operation);
    this.queue = next.catch(() => {});
    return next;
  }

  // Cross-window moves also emit onRemoved. Reconcile in the same queue as
  // accept and take-back so a delayed event cannot end a different handover.
  private async reconcileGroup(groupId: number) {
    if (groupId !== this.preferences.handover?.groupId) return;
    if (await this.group.exists(groupId)) this.changed();
    else {
      this.takeBack('group-emptied');
      await this.publish();
    }
  }

  private rows(): InstanceRow[] {
    const connected = new Map(this.preferences.connected);
    return this.fixture.instances.map((instance) => ({ ...instance,
      status: instance.eligible === false ? 'unavailable'
        : connected.get(instance.id) === instance.origin ? 'connected'
        : connected.get(instance.id) === '' ? 'identity-failed' : 'available',
    }));
  }

  private offers() {
    const rows = this.rows();
    return (this.fixture.offers ?? []).filter((offer) => !this.preferences.dismissed.includes(offer.requestId) && isPending(offer, now()) &&
      rows.some((row) => row.id === offer.instanceId && row.origin === offer.origin && row.status === 'connected'));
  }

  private changed() {
    const offers = this.offers();
    void chrome.action.setBadgeText({ text: !this.preferences.handover && offers.length ? '•' : '' }).catch(() => {});
    void chrome.runtime.sendMessage({ type: 'browser-changed' }).catch(() => {});
    clearTimeout(this.expiration);
    if (offers.length) this.expiration = setTimeout(() => this.changed(), (Math.min(...offers.map((offer) => offer.expiresAt)) - now()) * 1000);
  }

  private async snapshot(windowId: number): Promise<Snapshot> {
    const [tabs, tab] = await Promise.all([this.group.list(this.preferences.handover?.groupId), this.group.activeTab(windowId)]);
    return {
      account: this.preferences.signedIn ? account : undefined,
      instances: this.preferences.signedIn ? this.rows() : [],
      confirmedSetup: this.preferences.confirmedSetup,
      offers: this.offers(), active: this.preferences.handover?.active, ended: this.preferences.ended, issue: this.issue, tab, tabs,
    };
  }

  private takeBack(reason: NonNullable<Snapshot['ended']>['reason']) {
    const handover = this.preferences.handover;
    if (!handover) return;
    this.preferences.ended = { reason, active: handover.active };
    this.preferences.handover = undefined;
  }

  private async publish() {
    await chrome.storage.session.set({ popupPreferences: this.preferences });
    this.changed();
  }

  private async handle(command: PopupCommand) {
    if (command.type === 'snapshot') return this.snapshot(command.windowId);
    this.issue = undefined;
    if (command.type === 'sign-in' && !this.preferences.signedIn) this.preferences = { ...emptyPreferences, signedIn: true };
    else if (this.preferences.signedIn) {
      switch (command.type) {
        case 'sign-out':
          this.takeBack('taken-back');
          this.preferences = emptyPreferences;
          break;
        case 'not-now': this.preferences.confirmedSetup = true; break;
        case 'connect': {
          const connected = new Map(this.preferences.connected);
          for (const { id, origin } of command.confirmed) {
            const row = this.fixture.instances.find((instance) => instance.id === id && instance.origin === origin);
            if (row && row.eligible !== false) connected.set(id, row.identityMismatch ? '' : row.origin);
          }
          this.preferences.confirmedSetup = true;
          this.preferences.connected = [...connected];
          break;
        }
        case 'disconnect':
          if (this.preferences.handover?.active.instanceId === command.instanceId) this.takeBack('taken-back');
          this.preferences.connected = this.preferences.connected.filter(([id]) => id !== command.instanceId);
          break;
        case 'decide': await this.decide(command); break;
        case 'take-back': if (this.preferences.handover?.active.holdId === command.holdId) this.takeBack('taken-back'); break;
        case 'done': this.preferences.ended = undefined; break;
      }
    }
    await this.publish();
    return true;
  }

  private async decide({ offer, windowId, tab }: Extract<PopupCommand, { type: 'decide' }>) {
    if (!this.offers().some((pending) => sameOffer(pending, offer))) { this.issue = 'request-ended'; return; }
    if (tab) {
      if (this.preferences.handover) return;
      let groupId: number;
      try { groupId = await this.group.begin(windowId, tab); }
      catch { this.issue = 'tab-changed'; return; }
      if (!isPending(offer, now())) { this.issue = 'request-ended'; return; }
      this.preferences.ended = undefined;
      const active = { ...offer, holdId: crypto.randomUUID(), startedAt: Date.now() };
      this.preferences.handover = { active, groupId };
    }
    this.preferences.dismissed = [...this.preferences.dismissed, offer.requestId];
  }
}
