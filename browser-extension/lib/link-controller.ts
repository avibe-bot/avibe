import { AccountClient, ExpiredAccountError, type AccountConfig, type AccountSession, type DirectoryEntry } from './account';
import { BrowserGroup } from './browser-group';
import { BrowserChannel } from './channel';
import { base64url, decodeBase64url } from './encoding';
import { asInteger, asString, currentLocalCandidate, matchesPin, updateKnownPin, type InstancePin, type KnownPin } from './manifest-trust';
import { isPending, sameOffer, type Active, type InstanceRow, type Offer, type PopupCommand, type Snapshot, type Tab } from './popup-state';
import { ChannelError, type Frame } from './secure-frame';
import { snapshotPage } from './snapshot';
import { encodeProtectedFrame, maxProtectedFrameBytes } from './protected-frame';

interface Secret { bindingId: string; credential: string }
interface SavedAccount {
  session?: AccountSession;
  links: Record<string, Secret>;
  pins: Record<string, KnownPin>;
  confirmed: boolean;
  pendingSignOut?: AccountSession;
}
interface Handover { active: Active; groupId: number; tab: Tab; waiting: boolean; channelId: string }
interface Pending { offer: Offer; groupId: number; tab: Tab; channel: BrowserChannel; timer: ReturnType<typeof setTimeout> }
const blank = (): SavedAccount => ({ links: {}, pins: {}, confirmed: false });
const empty: Snapshot = { instances: [], confirmedSetup: false, offers: [], tabs: [] };
const now = () => Date.now() / 1000;
const refreshAlarm = 'avibe-browser-directory';
const offerKey = (id: string, request: string) => JSON.stringify([id, request]);
const canDial = (row: DirectoryEntry, pin?: InstancePin) => Boolean(pin && (row.available || currentLocalCandidate(pin)));

export class LinkController {
  private readonly account: AccountClient;
  private readonly group: BrowserGroup;
  private saved = blank();
  private directory: DirectoryEntry[] = [];
  private pins = new Map<string, InstancePin>();
  private confirmations = new Map<string, { pin: InstancePin; token: string }>();
  private readonly live = new Map<string, BrowserChannel>();
  private readonly failed = new Set<string>();
  private readonly retry = new Map<string, ReturnType<typeof setTimeout>>();
  private readonly offers = new Map<string, Offer>();
  private readonly operations = new Set<string>();
  private pending?: Pending;
  private handover?: Handover;
  private ended?: Snapshot['ended'];
  private issue?: Snapshot['issue'];
  private queue: Promise<unknown> = Promise.resolve();
  private offerTimer?: ReturnType<typeof setTimeout>;

  constructor(config: AccountConfig, pageOrigin: string) {
    this.account = new AccountClient(config);
    this.group = new BrowserGroup(pageOrigin);
  }

  start() {
    BrowserChannel.beginRestore();
    void this.enqueue(async () => {
      try {
        await chrome.storage.local.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' });
        this.saved = (await chrome.storage.local.get<{ avibeBrowserAccount?: SavedAccount }>('avibeBrowserAccount')).avibeBrowserAccount ?? blank();
        await chrome.alarms.create(refreshAlarm, { periodInMinutes: 0.5 });
        await this.refresh(false);
        await this.restore();
      } finally { BrowserChannel.finishRestore(); }
      await this.refresh();
    }).catch(() => this.changed());
    chrome.alarms.onAlarm.addListener(({ name }) => {
      if (name === refreshAlarm) void this.enqueue(() => this.refresh()).catch(() => this.changed());
    });
    chrome.runtime.onMessage.addListener((message, sender, respond) => {
      if (sender.id !== chrome.runtime.id || sender.url !== chrome.runtime.getURL('popup.html')) return;
      void this.enqueue(() => this.handle(message as PopupCommand)).then(respond, () => respond({ ...empty, issue: 'request-ended' }));
      return true;
    });
    this.group.listen({
      changed: () => this.changed(),
      removed: (id) => { void this.enqueue(async () => {
        if (this.handover?.groupId === id && !await this.group.exists(id)) this.takeBack('group-emptied');
        if (this.pending?.groupId === id && !await this.group.exists(id)) this.clearPending();
      }); },
      tabCreated: (tab) => { void this.enqueue(async () => {
        if (this.handover) await this.group.includeChild(this.handover.groupId, tab).catch(() => {});
      }); },
    });
  }

  private enqueue<T>(operation: () => Promise<T>) {
    const next = this.queue.then(operation);
    this.queue = next.catch(() => {});
    return next;
  }

  private persist() { return chrome.storage.local.set({ avibeBrowserAccount: this.saved }); }

  private changed() {
    const expires = [...this.offers.values()].map((offer) => offer.expiresAt).filter((expiry) => expiry > now());
    clearTimeout(this.offerTimer);
    if (expires.length) this.offerTimer = setTimeout(() => this.changed(), (Math.min(...expires) - now()) * 1000);
    void chrome.action.setBadgeText({ text: !this.handover && expires.length ? '•' : '' }).catch(() => {});
    void chrome.runtime.sendMessage({ type: 'browser-changed' }).catch(() => {});
  }

  private installLive(pin: InstancePin, channel: BrowserChannel) {
    this.live.set(pin.id, channel);
    channel.listen((frame) => { void this.enqueue(() => this.receive(pin, channel, frame)).catch(() => channel.close()); }, () => {
      void this.enqueue(() => this.closed(pin.id, channel));
    });
  }

  private async restore() {
    const saved = await chrome.storage.session.get<{ encryptedHandover?: Handover }>('encryptedHandover');
    for (const item of await BrowserChannel.existing()) {
      const channel = BrowserChannel.adopt(item.channelId);
      if (!channel) continue;
      const current = this.pins.get(item.pin.id);
      const link = Object.hasOwn(this.saved.links, item.pin.id) && this.saved.links[item.pin.id];
      if (!current || !matchesPin(current, item.pin) || !link || link.bindingId !== current.bindingId || this.live.has(current.id)) {
        channel.close();
        continue;
      }
      this.installLive(current, channel);
      const hold = saved.encryptedHandover;
      if (hold?.channelId === channel.id && hold.active.instanceId === current.id) {
        if (await this.group.exists(hold.groupId)) this.handover = hold;
        else channel.send({ type: 'hold.take_back', hold_id: hold.active.holdId, reason: 'taken_back' });
      }
    }
    await this.persistHandover();
  }

  private persistHandover() {
    return this.handover
      ? chrome.storage.session.set({ encryptedHandover: this.handover })
      : chrome.storage.session.remove('encryptedHandover');
  }

  private async snapshot(windowId: number): Promise<Snapshot> {
    if (!this.saved.session) return { ...empty, issue: this.issue };
    const [tabs, tab] = await Promise.all([this.group.list(this.handover?.groupId), this.group.activeTab(windowId)]);
    return { account: this.saved.session.account, confirmedSetup: this.saved.confirmed, tabs, tab, issue: this.issue,
      ended: this.ended, active: this.handover?.active, offers: [...this.offers.values()].filter((offer) => isPending(offer, now())),
      instances: this.directory.map((row): InstanceRow => {
        const confirmation = this.confirmations.get(row.id);
        return { id: row.id, origin: row.origin, name: row.name,
          kind: row.relationship === 'owner' ? 'personal' : 'organization', pin: this.pins.get(row.id),
          confirmation: confirmation && canDial(row, confirmation.pin) ? confirmation.token : undefined,
          status: confirmation ? 'key-changed' : this.live.has(row.id) ? 'connected' :
            this.failed.has(row.id) ? 'identity-failed' : canDial(row, this.pins.get(row.id)) ? 'available' : 'unavailable' };
      }),
    };
  }

  private async handle(command: PopupCommand) {
    if (command.type === 'snapshot') return this.snapshot(command.windowId);
    this.issue = undefined;
    try {
      if (command.type === 'sign-in' && !this.saved.session) {
        await this.flushSignOut();
        this.saved.session = await this.account.signIn();
        await this.persist();
        await this.refresh();
      } else if (this.saved.session) {
        switch (command.type) {
          case 'sign-out': await this.signOut(); break;
          case 'not-now': this.saved.confirmed = true; await this.persist(); break;
          case 'connect': await this.connect(command.confirmed); break;
          case 'confirm-key': await this.confirmKey(command.instanceId, command.confirmation); break;
          case 'decline-key': {
            const pending = this.confirmations.get(command.instanceId);
            if (pending?.token === command.confirmation) {
              this.confirmations.set(command.instanceId, { pin: pending.pin, token: crypto.randomUUID() });
            }
            break;
          }
          case 'disconnect': await this.unlink(command.instanceId); break;
          case 'decide': await this.decide(command.offer, command.windowId, command.tab); break;
          case 'take-back': if (this.handover?.active.holdId === command.holdId) this.takeBack('taken-back'); break;
          case 'done': this.ended = undefined; break;
        }
      }
    } catch { this.issue = 'request-ended'; }
    this.changed();
    return true;
  }

  private async flushSignOut() {
    const session = this.saved.pendingSignOut;
    if (!session) return;
    try { await this.account.signOut(session); }
    catch (error) { if (!(error instanceof ExpiredAccountError)) return; }
    this.saved.pendingSignOut = undefined;
    await this.persist();
  }

  private async signOut() {
    const session = this.saved.session;
    this.takeBack('taken-back');
    this.clearPending();
    this.saved = { ...blank(), pendingSignOut: session };
    this.directory = [];
    this.pins.clear();
    this.confirmations.clear();
    this.offers.clear();
    this.failed.clear();
    this.ended = undefined;
    await this.persist();
    await Promise.allSettled([...this.live].map(([id, channel]) => this.revoke(id, channel)));
    await this.flushSignOut();
  }

  private async refresh(reconnect = true) {
    await this.flushSignOut();
    const session = this.saved.session;
    if (!session) return;
    try {
      const [directory, manifest] = await Promise.all([this.account.directory(session), this.account.manifest(session)]);
      this.directory = directory;
      const next = new Map<string, InstancePin>();
      const confirmations = new Map<string, { pin: InstancePin; token: string }>();
      for (const row of directory) {
        const pin = manifest.instances.get(row.id);
        if (!row.linkable || !pin || pin.origin !== row.origin || new URL(pin.origin).hostname !== 'instance.fixture.test') continue;
        try {
          const previous = Object.hasOwn(this.saved.pins, row.id) ? this.saved.pins[row.id] : undefined;
          const known = updateKnownPin(previous, pin, manifest.issued);
          this.saved.pins = { ...this.saved.pins, [row.id]: known };
          if (known.pending) {
            const pending = this.confirmations.get(row.id);
            const existing = pending && matchesPin(pending.pin, pin) ? pending : undefined;
            confirmations.set(row.id, { pin, token: existing?.token ?? crypto.randomUUID() });
            this.retireIdentity(row.id);
            continue;
          }
          if (previous && !matchesPin(previous.pin, pin)) this.live.get(row.id)?.close();
          next.set(row.id, pin);
        } catch { this.failed.add(row.id); }
      }
      this.pins = next;
      this.confirmations = confirmations;
      for (const [id, channel] of this.live) if (!next.has(id)) channel.close();
      await this.persist();
      if (reconnect) for (const row of directory) {
        const pin = next.get(row.id);
        if (pin && canDial(row, pin) && Object.hasOwn(this.saved.links, row.id)) await this.dial(pin, session, false);
      }
    } catch (error) {
      if (error instanceof ExpiredAccountError) { await this.signOut(); return; }
      this.pins.clear();
      this.confirmations.clear();
      for (const channel of this.live.values()) channel.close();
    } finally { this.changed(); }
  }

  private async connect(confirmed: Extract<PopupCommand, { type: 'connect' }>['confirmed']) {
    await this.refresh(false);
    const session = this.saved.session;
    if (!session) return;
    this.saved.confirmed = true;
    await this.persist();
    for (const entry of confirmed) {
      const pin = this.pins.get(entry.id);
      if (pin && entry.pin && matchesPin(pin, entry.pin) && this.directory.some((row) => row.id === entry.id && canDial(row, pin))) {
        await this.dial(pin, session, true);
      } else this.failed.add(entry.id);
    }
  }

  private retireIdentity(id: string) {
    delete this.saved.links[id];
    clearTimeout(this.retry.get(id));
    this.retry.delete(id);
    const channel = this.live.get(id);
    if (this.handover?.active.instanceId === id) {
      try { this.takeBack('connection-lost'); }
      catch { /* The old channel may already have closed. */ }
    }
    if (channel && this.pending?.channel === channel) this.clearPending();
    for (const [key, offer] of this.offers) if (offer.instanceId === id) this.offers.delete(key);
    this.live.delete(id);
    channel?.close();
  }

  private async confirmKey(id: string, token: string) {
    await this.refresh(false);
    const confirmation = this.confirmations.get(id);
    const session = this.saved.session;
    const known = Object.hasOwn(this.saved.pins, id) ? this.saved.pins[id] : undefined;
    if (!confirmation || confirmation.token !== token || !session || !known?.pending ||
        !matchesPin(known.pending, confirmation.pin) ||
        !this.directory.some((row) => row.id === id && canDial(row, confirmation.pin))) return;

    const { pending, ...previous } = known;
    this.saved.pins = { ...this.saved.pins, [id]: { ...previous, pin: pending } };
    try { await this.persist(); }
    catch (error) {
      this.saved.pins = { ...this.saved.pins, [id]: known };
      throw error;
    }
    this.confirmations.delete(id);
    this.pins.set(id, pending);
    await this.dial(pending, session, true);
  }

  private async dial(pin: InstancePin, session: AccountSession, confirmed: boolean) {
    if (this.live.has(pin.id)) return;
    let channel: BrowserChannel | undefined;
    try {
      this.failed.delete(pin.id);
      let secret = Object.hasOwn(this.saved.links, pin.id) ? this.saved.links[pin.id] : undefined;
      if (secret?.bindingId !== pin.bindingId) secret = undefined;
      if (!secret && !confirmed) return;
      channel = await BrowserChannel.open(pin);
      if (!secret) {
        const challenge = asString((await channel.exchange({ type: 'link_challenge' }, 'link_challenge')).challenge);
        if (decodeBase64url(challenge).length !== 32) throw new Error('Invalid challenge');
        const raw = crypto.getRandomValues(new Uint8Array(32));
        const digest = base64url(new Uint8Array(await crypto.subtle.digest('SHA-256', raw)));
        const assertion = await this.account.assertion(session, pin, challenge, digest);
        secret = { bindingId: pin.bindingId, credential: base64url(raw) };
        this.saved.links = { ...this.saved.links, [pin.id]: secret };
        await this.persist();
        await channel.exchange({ type: 'link', assertion, credential: secret.credential }, 'linked');
      }
      await channel.exchange({ type: 'authenticate', credential: secret.credential }, 'ready');
      this.installLive(pin, channel);
      channel = undefined;
    } catch (error) {
      if (error instanceof ChannelError && ['invalid_link', 'invalid_assertion', 'credential_reused'].includes(error.code)) {
        delete this.saved.links[pin.id];
        await this.persist();
      }
      this.failed.add(pin.id);
      this.scheduleReconnect(pin.id);
    } finally { channel?.close(); this.changed(); }
  }

  private scheduleReconnect(id: string) {
    if (!Object.hasOwn(this.saved.links, id) || this.retry.has(id)) return;
    this.retry.set(id, setTimeout(() => {
      this.retry.delete(id);
      void this.enqueue(() => this.refresh()).catch(() => this.changed());
    }, 1_000));
  }

  private async unlink(id: string) {
    this.confirmations.delete(id);
    delete this.saved.links[id];
    await this.persist();
    const channel = this.live.get(id);
    if (channel) await this.revoke(id, channel);
  }

  private async revoke(id: string, channel: BrowserChannel) {
    if (this.handover?.active.instanceId === id) this.takeBack('taken-back');
    try { await channel.exchange({ type: 'link.revoke' }, 'link.revoked', 1_500); }
    finally { channel.close(); }
  }

  private async closed(id: string, channel: BrowserChannel) {
    if (this.live.get(id) !== channel) return;
    this.live.delete(id);
    for (const [key, offer] of this.offers) if (offer.instanceId === id) this.offers.delete(key);
    if (this.pending?.channel === channel) this.clearPending();
    if (this.handover?.active.instanceId === id) this.takeBack('connection-lost', false);
    this.scheduleReconnect(id);
    this.changed();
  }

  private async decide(expected: Offer, windowId: number, tab?: Tab) {
    const key = offerKey(expected.instanceId, expected.requestId);
    const offer = this.offers.get(key);
    const channel = this.live.get(expected.instanceId);
    if (!offer || !channel || !this.pins.has(expected.instanceId) || !Object.hasOwn(this.saved.links, expected.instanceId) ||
        !isPending(offer, now()) || !sameOffer(offer, expected) || !offer.target) {
      this.issue = 'request-ended';
      return;
    }
    if (tab) {
      if (this.handover || this.pending) return;
      let groupId: number;
      try { groupId = await this.group.begin(windowId, tab); }
      catch { this.issue = 'tab-changed'; return; }
      if (!isPending(offer, now())) { this.issue = 'request-ended'; return; }
      const timer = setTimeout(() => { void this.enqueue(async () => {
        if (this.pending?.offer === offer) { this.clearPending(); channel.close(); this.changed(); }
      }); }, 8_000);
      this.pending = { offer, groupId, tab, channel, timer };
      this.ended = undefined;
    }
    this.offers.delete(key);
    channel.send({ type: 'handover.click', request_id: offer.requestId, target: offer.target, decision: tab ? 'accept' : 'decline' });
  }

  private clearPending() {
    clearTimeout(this.pending?.timer);
    this.pending = undefined;
  }

  private takeBack(reason: NonNullable<Snapshot['ended']>['reason'], send = true) {
    const handover = this.handover;
    if (!handover) return;
    this.handover = undefined;
    void this.persistHandover().catch(() => this.live.get(handover.active.instanceId)?.close());
    this.operations.clear();
    this.ended = { reason, active: handover.active };
    if (send) this.live.get(handover.active.instanceId)?.send({ type: 'hold.take_back', hold_id: handover.active.holdId, reason: 'taken_back' });
    this.changed();
  }

  private async receive(pin: InstancePin, channel: BrowserChannel, frame: Frame) {
    const current = this.pins.get(pin.id);
    if (this.live.get(pin.id) !== channel || !current || !matchesPin(pin, current) ||
        !Object.hasOwn(this.saved.links, pin.id)) return;
    const active = this.handover;
    const ownsHold = active && active.active.instanceId === pin.id && active.active.holdId === frame.hold_id;
    switch (frame.type) {
      case 'handover.offer': {
        const offer: Offer = { requestId: asString(frame.request_id), target: asString(frame.target), instanceId: pin.id,
          instanceName: asString(frame.instance_name), origin: pin.origin, expiresAt: asInteger(frame.expires_at),
          chatTitle: frame.chat_title === undefined ? undefined : asString(frame.chat_title),
          agentName: frame.agent_name === undefined ? undefined : asString(frame.agent_name) };
        if (isPending(offer, now()) && offer.expiresAt <= now() + 310) this.offers.set(offerKey(pin.id, offer.requestId), offer);
        break;
      }
      case 'handover.cancelled':
        this.offers.delete(offerKey(pin.id, asString(frame.request_id)));
        if (this.pending?.channel === channel && this.pending.offer.requestId === frame.request_id) this.clearPending();
        break;
      case 'handover.result': {
        const pending = this.pending?.channel === channel && this.pending.offer.requestId === frame.request_id ? this.pending : undefined;
        if (pending) this.clearPending();
        if (frame.code === 'accepted') {
          const holdId = asString(frame.hold_id);
          if (pending && await this.group.exists(pending.groupId)) {
            this.handover = { active: { ...pending.offer, holdId, startedAt: Date.now() }, groupId: pending.groupId, tab: pending.tab, waiting: false, channelId: channel.id };
            await this.persistHandover();
          } else channel.send({ type: 'hold.take_back', hold_id: holdId, reason: 'taken_back' });
        } else if (pending) this.issue = 'request-ended';
        break;
      }
      case 'hold.ended': if (ownsHold) this.takeBack('instance-ended', false); break;
      case 'hold.waiting_for_user': case 'hold.resumed':
        if (ownsHold) { active.waiting = frame.type === 'hold.waiting_for_user'; await this.persistHandover(); }
        break;
      case 'browser.read': void this.read(pin.id, channel, frame).catch(() => channel.close()); break;
      case 'error': break;
      default: channel.close('invalid_frame');
    }
    this.changed();
  }

  private async read(id: string, channel: BrowserChannel, frame: Frame) {
    const holdId = asString(frame.hold_id);
    const operation = asString(frame.operation_id);
    const reply = { type: 'browser.result', hold_id: holdId, operation_id: operation };
    const hold = this.handover;
    if (!hold || hold.active.instanceId !== id || hold.active.holdId !== holdId) {
      channel.send({ ...reply, code: 'hold_inactive' }); return;
    }
    if (hold.waiting) { channel.send({ ...reply, code: 'user_turn' }); return; }
    if (frame.kind !== 'snapshot') { channel.send({ ...reply, code: 'unsupported_operation' }); return; }
    if (this.operations.has(operation)) return;
    if (this.operations.size >= 1_024) { channel.close('operation_limit'); return; }
    this.operations.add(operation);
    try {
      const original = await chrome.tabs.get(hold.tab.id);
      if (original.groupId !== hold.groupId || original.url !== hold.tab.url || original.pendingUrl) throw new Error('Tab changed');
      const [result] = await chrome.scripting.executeScript({
        target: { tabId: hold.tab.id }, func: snapshotPage, args: [maxProtectedFrameBytes],
      });
      const current = await chrome.tabs.get(hold.tab.id);
      if (!result?.result || result.result.url !== hold.tab.url || current.groupId !== hold.groupId || current.url !== hold.tab.url || current.pendingUrl) {
        throw new Error('Tab changed');
      }
      if (this.handover !== hold) { channel.send({ ...reply, code: 'hold_inactive' }); return; }
      if (hold.waiting) { channel.send({ ...reply, code: 'user_turn' }); return; }
      const read = result.result.result;
      if (read.code !== 'ok') { channel.send({ ...reply, code: read.code }); return; }
      const payload = { ...reply, code: 'ok', snapshot: read.text };
      channel.send(encodeProtectedFrame(payload) ? payload : { ...reply, code: 'result_too_large' });
    } catch { channel.send({ ...reply, code: 'target_changed' }); }
  }
}
