import { AccountClient, ExpiredAccountError, type AccountConfig, type AccountSession, type DirectoryEntry } from './account';
import { BrowserGroup } from './browser-group';
import { BrowserChannel } from './channel';
import { base64url, credentialGeneration, decodeBase64url } from './encoding';
import { asInteger, asString, currentLocalCandidate, matchesPin, routeFingerprint, updateKnownPin, withoutLanCandidates, type InstancePin, type KnownPin } from './manifest-trust';
import { isPending, sameOffer, type Active, type InstanceRow, type Offer, type PopupCommand, type Snapshot, type Tab } from './popup-state';
import { ChannelError, type Frame } from './secure-frame';
import { snapshotPage } from './snapshot';
import { encodeProtectedFrame, maxProtectedFrameBytes } from './protected-frame';

interface Secret { bindingId: string; credential: string }
interface PendingRevoke { pin: InstancePin; accountId: string; secret: Secret }
interface SavedAccount {
  session?: AccountSession;
  links: Record<string, Secret>;
  pins: Record<string, KnownPin>;
  confirmed: boolean;
  pendingSignOut?: AccountSession;
  pendingRevokes?: Record<string, PendingRevoke>;
  expectsConsent?: boolean;
  /** Instances that ended this link: signed out there, refused, or access is over. Kept, for the link that could say so is gone. */
  ended?: string[];
}
interface ConsentScope { pin: InstancePin; accountId: string; credentialDigest: string }
interface Consent { scope: ConsentScope; nonce: string; groupId: number; tab: Tab }
interface Handover extends Consent { active: Active; waiting: boolean }
interface Pending extends Consent { offer: Offer; clickedAt: number }
interface Attachment { handover: Handover; channel: BrowserChannel }
interface StoredConsent { handover?: Handover; pending?: Pending; takeBacks?: Record<string, Handover | Pending> }
interface LinkPolicy {
  allowsInstanceOrigin(origin: string): boolean;
  localOnly: boolean;
  pageOrigin?: string;
}
// This comparison is only for consent after manifest verification. Live
// transports and key confirmations still require the exact versioned pin.
const keepsConsent = (previous: InstancePin, current: InstancePin) =>
  current.keyVersion >= previous.keyVersion && matchesPin({ ...previous, keyVersion: current.keyVersion }, current);
const consentKey = 'encryptedBrowserConsent';
const blank = (): SavedAccount => ({ links: {}, pins: {}, confirmed: false });
const empty: Snapshot = { instances: [], confirmedSetup: false, offers: [], tabs: [] };
const now = () => Date.now() / 1000;
const refreshAlarm = 'avibe-browser-directory';
const offerKey = (id: string, request: string) => JSON.stringify([id, request]);

const WAITS_AGAIN_MS = 30_000;  // It may take a day until somebody answers.

export class LinkController {
  private readonly account: AccountClient;
  private readonly group: BrowserGroup;
  private saved = blank();
  private directory: DirectoryEntry[] = [];
  private pins = new Map<string, InstancePin>();
  private confirmations = new Map<string, { pin: InstancePin; token: string }>();
  private readonly live = new Map<string, BrowserChannel>();
  private readonly failed = new Set<string>();
  private readonly unreachable = new Set<string>();
  /** New devices need a yes there, and this one has none yet. Its link stays, and it asks again by itself. */
  private readonly waits = new Set<string>();
  private readonly retry = new Map<string, ReturnType<typeof setTimeout>>();
  private readonly retryDelay = new Map<string, number>();
  private readonly offers = new Map<string, Offer>();
  private readonly operations = new Set<string>();
  private readonly recovery = new Map<string, Handover | Pending>();
  private authorityReady = false;
  private pendingTimer?: ReturnType<typeof setTimeout>;
  private attachment?: Attachment;
  private takeBacks: Record<string, Handover | Pending> = {};
  private pending?: Pending;
  private handover?: Handover;
  private ended?: Snapshot['ended'];
  private issue?: Snapshot['issue'];
  private queue: Promise<unknown> = Promise.resolve();
  private offerTimer?: ReturnType<typeof setTimeout>;

  constructor(config: AccountConfig, private readonly policy: LinkPolicy) {
    this.account = new AccountClient(config);
    this.group = new BrowserGroup(policy.pageOrigin, new URL(config.origin).hostname);
  }

  private canDial(row: DirectoryEntry, pin?: InstancePin) {
    return Boolean(pin && (currentLocalCandidate(pin) || (!this.policy.localOnly && row.available) ||
      (row.relationship === 'owner' && pin.lanCandidates?.some((candidate) => candidate.expires > now()))));
  }

  start() {
    BrowserChannel.beginRestore();
    chrome.runtime.onInstalled.addListener(({ reason, previousVersion }) => {
      if (reason === 'update' && previousVersion && previousVersion !== chrome.runtime.getManifest().version) {
        void this.enqueue(async () => {
          if (this.issue === 'consent-lost') this.issue = 'extension-updated';
          this.changed();
        });
      }
    });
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
        if (this.handover?.groupId === id && !await this.group.exists(id)) await this.takeBack('group-emptied');
        if (this.pending?.groupId === id && !await this.group.exists(id)) await this.takeBack('group-emptied');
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

  private setEnded(id: string, ended: boolean) {
    const others = (this.saved.ended ?? []).filter((each) => each !== id);
    this.saved.ended = ended ? [...others, id] : others;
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
    const saved = (await chrome.storage.session.get<{ encryptedBrowserConsent?: StoredConsent }>(consentKey))[consentKey];
    this.handover = saved?.handover;
    this.pending = saved?.pending;
    this.takeBacks = saved?.takeBacks ?? {};
    const consent = this.handover ?? this.pending;
    if (consent) {
      const known = this.saved.pins[consent.scope.pin.id];
      const scope = known && !known.pending ? await this.consentScope(known.pin) : undefined;
      if (!scope || !keepsConsent(consent.scope.pin, scope.pin) || scope.accountId !== consent.scope.accountId ||
          scope.credentialDigest !== consent.scope.credentialDigest) {
        this.handover = undefined;
        this.clearPending();
        await this.persistHandover();
      }
    }
    if (!this.handover && !this.pending && this.saved.expectsConsent) this.issue = 'consent-lost';
    for (const item of await BrowserChannel.existing()) {
      const channel = BrowserChannel.adopt(item.channelId);
      if (!channel) continue;
      const current = this.pins.get(item.pin.id) ?? this.saved.pins[item.pin.id]?.pin;
      const link = Object.hasOwn(this.saved.links, item.pin.id) && this.saved.links[item.pin.id];
      if (!current || !matchesPin(current, item.pin) || !link || link.bindingId !== current.bindingId ||
          item.generation !== await credentialGeneration(link.credential) || this.live.has(current.id)) {
        channel.close();
        continue;
      }
      this.installLive(current, channel);
      if (this.authorityReady) await this.reconcile(current, channel);
    }
  }

  private async persistHandover() {
    await chrome.storage.session.set({
      [consentKey]: { handover: this.handover, pending: this.pending, takeBacks: this.takeBacks },
    });
    const expectsConsent = !!(this.handover || this.pending);
    if (this.saved.expectsConsent !== expectsConsent) {
      this.saved.expectsConsent = expectsConsent;
      await this.persist();
    }
  }

  private async consentScope(pin: InstancePin): Promise<ConsentScope | undefined> {
    const link = this.saved.links[pin.id];
    const accountId = this.saved.session?.account.id;
    if (!accountId || !link || link.bindingId !== pin.bindingId) return;
    return { pin: withoutLanCandidates(pin), accountId, credentialDigest: await credentialGeneration(link.credential) };
  }

  private async reconcile(pin: InstancePin, channel: BrowserChannel) {
    if (this.recovery.has(channel.id)) return;
    const scope = await this.consentScope(pin);
    const sameScope = (consent: Consent) => scope && keepsConsent(consent.scope.pin, pin) &&
      scope.accountId === consent.scope.accountId && scope.credentialDigest === consent.scope.credentialDigest;
    if (Object.hasOwn(this.takeBacks, pin.id)) {
      const takenBack = this.takeBacks[pin.id]!;
      if (sameScope(takenBack)) await channel.exchange(this.takeBackFrame(takenBack), 'hold.ended');
      delete this.takeBacks[pin.id];
      await this.persistHandover();
    }
    const consent = this.handover ?? this.pending;
    if (!consent || consent.scope.pin.id !== pin.id) {
      channel.send({ type: 'hold.recover', state: 'none' });
      return;
    }
    if (!sameScope(consent)) {
      await this.takeBack('instance-ended', false);
      channel.send({ type: 'hold.recover', state: 'none' });
      return;
    }
    if (!await this.group.exists(consent.groupId)) {
      await this.takeBack('group-emptied');
      return;
    }
    this.recovery.set(channel.id, consent);
    channel.send({ type: 'hold.recover', state: 'present', consent_nonce: consent.nonce,
      ...('active' in consent ? { hold_id: consent.active.holdId } : { request_id: consent.offer.requestId }),
    });
  }

  private async snapshot(windowId: number): Promise<Snapshot> {
    if (!this.saved.session) return { ...empty, issue: this.issue };
    const consent = this.handover ?? this.pending;
    const [tabs, tab] = await Promise.all([this.group.list(consent?.groupId), this.group.activeTab(windowId)]);
    return { account: this.saved.session.account, confirmedSetup: this.saved.confirmed, tabs, tab, issue: this.issue,
      ended: this.ended, active: this.handover?.active, offers: [...this.offers.values()].filter((offer) => isPending(offer, now())),
      staged: this.pending?.offer, paused: !!consent && !this.attachment, waiting: this.handover?.waiting,
      instances: await Promise.all(this.directory.map(async (row): Promise<InstanceRow> => {
        const confirmation = this.confirmations.get(row.id);
        const pin = this.pins.get(row.id);
        const secret = this.live.has(row.id) ? this.saved.links[row.id] : undefined;
        return { id: row.id, origin: row.origin, name: row.name,
          kind: row.relationship === 'owner' ? 'personal' : 'organization', pin: pin && withoutLanCandidates(pin),
          confirmation: confirmation && this.canDial(row, confirmation.pin) ? confirmation.token : undefined,
          disconnectGeneration: secret ? await credentialGeneration(secret.credential) : undefined,
          status: confirmation ? 'key-changed' : this.live.has(row.id) ? 'connected' :
            this.waits.has(row.id) ? 'waits' : this.saved.ended?.includes(row.id) ? 'link-ended' : this.failed.has(row.id) ? 'identity-failed' : !this.canDial(row, pin) ? 'unavailable' :
            this.unreachable.has(row.id) ? 'route-unavailable' : 'available' };
      })),
    };
  }

  private async handle(command: PopupCommand) {
    if (command.type === 'snapshot') return this.snapshot(command.windowId);
    this.issue = undefined;
    if (command.type === 'disconnect') {
      try { return await this.unlink(command.instanceId, command.generation); }
      catch { return false; }
      finally { this.changed(); }
    }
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
          case 'decide': await this.decide(command.offer, command.windowId, command.tab); break;
          case 'take-back':
            if ((this.handover?.active.holdId ?? this.pending?.offer.requestId) === command.holdId) await this.takeBack('taken-back');
            break;
          case 'done': this.ended = undefined; break;
        }
      }
    } catch { this.issue = command.type === 'decide' || command.type === 'take-back' ? 'request-ended' : 'action-failed'; }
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
    await this.takeBack('taken-back');
    this.saved = { ...blank(), pendingSignOut: session, pins: this.saved.pins,
      pendingRevokes: this.saved.pendingRevokes };
    this.directory = [];
    this.pins.clear();
    this.confirmations.clear();
    this.offers.clear();
    this.failed.clear();
    this.unreachable.clear();
    this.waits.clear();
    for (const timeout of this.retry.values()) clearTimeout(timeout);
    this.retry.clear();
    this.retryDelay.clear();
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
        const verified = manifest.instances.get(row.id);
        if (!row.linkable || !verified || verified.origin !== row.origin || !this.policy.allowsInstanceOrigin(verified.origin)) continue;
        const pin = row.relationship === 'owner' ? verified : withoutLanCandidates(verified);
        try {
          const previous = Object.hasOwn(this.saved.pins, row.id) ? this.saved.pins[row.id] : undefined;
          const known = updateKnownPin(previous, withoutLanCandidates(pin), manifest.issued);
          this.saved.pins = { ...this.saved.pins, [row.id]: known };
          if (known.pending) {
            const pending = this.confirmations.get(row.id);
            const existing = pending && matchesPin(pending.pin, pin) ? pending : undefined;
            confirmations.set(row.id, { pin, token: existing?.token ?? crypto.randomUUID() });
            await this.retireIdentity(row.id);
            continue;
          }
          if (previous && !matchesPin(previous.pin, pin)) {
            if (keepsConsent(previous.pin, pin)) {
              const channel = this.live.get(row.id);
              if (channel) {
                channel.close();
                await this.closed(row.id, channel);
              }
              this.resetRetry(row.id);
            } else await this.retireIdentity(row.id);
          }
          next.set(row.id, pin);
        } catch { this.failed.add(row.id); }
      }
      const regainedAuthority = !this.authorityReady;
      this.authorityReady = true;
      for (const id of new Set([...this.pins.keys(), ...next.keys()])) {
        if (routeFingerprint(this.pins.get(id)) !== routeFingerprint(next.get(id))) {
          this.resetRetry(id);
        }
      }
      this.pins = next;
      this.confirmations = confirmations;
      for (const [id, channel] of this.live) if (!next.has(id)) channel.close();
      if (regainedAuthority) for (const [id, channel] of this.live) {
        const pin = next.get(id);
        if (pin) await this.reconcile(pin, channel);
      }
      await this.persist();
      await this.flushRevokes(session);
      if (reconnect) for (const row of directory) {
        const pin = next.get(row.id);
        if (pin && this.canDial(row, pin) && !this.retry.has(row.id) && Object.hasOwn(this.saved.links, row.id)) {
          await this.dial(pin, session, false);
        }
      }
    } catch (error) {
      if (error instanceof ExpiredAccountError) { await this.signOut(); return; }
      this.authorityReady = false;
      this.attachment = undefined;
      this.confirmations.clear();
      if (reconnect) for (const id of Object.keys(this.saved.links)) {
        if (!this.live.has(id)) this.scheduleReconnect(id);
      }
    } finally { this.changed(); }
  }

  private async connect(confirmed: Extract<PopupCommand, { type: 'connect' }>['confirmed']) {
    await this.refresh(false);
    const session = this.saved.session;
    if (!session || !this.authorityReady) return;
    this.saved.confirmed = true;
    await this.persist();
    for (const entry of confirmed) {
      const pin = this.pins.get(entry.id);
      if (!pin || !entry.pin || !matchesPin(pin, entry.pin)) {
        this.failed.add(entry.id);
      } else if (this.directory.some((row) => row.id === entry.id && this.canDial(row, pin))) {
        await this.dial(pin, session, true);
      }
    }
  }

  private async retireIdentity(id: string) {
    delete this.saved.links[id];
    this.resetRetry(id);
    const channel = this.live.get(id);
    if ((this.handover ?? this.pending)?.scope.pin.id === id) await this.takeBack('instance-ended', false);
    for (const [key, offer] of this.offers) if (offer.instanceId === id) this.offers.delete(key);
    this.live.delete(id);
    channel?.close();
  }

  private async confirmKey(id: string, token: string) {
    await this.refresh(false);
    const confirmation = this.confirmations.get(id);
    const session = this.saved.session;
    const known = Object.hasOwn(this.saved.pins, id) ? this.saved.pins[id] : undefined;
    if (!this.authorityReady || !confirmation || confirmation.token !== token || !session || !known?.pending ||
        !matchesPin(known.pending, confirmation.pin) ||
        !this.directory.some((row) => row.id === id && this.canDial(row, confirmation.pin))) return;

    const { pending, ...previous } = known;
    this.saved.pins = { ...this.saved.pins, [id]: { ...previous, pin: pending } };
    try { await this.persist(); }
    catch (error) {
      this.saved.pins = { ...this.saved.pins, [id]: known };
      throw error;
    }
    this.confirmations.delete(id);
    this.pins.set(id, confirmation.pin);
    await this.dial(confirmation.pin, session, true);
  }

  private async dial(pin: InstancePin, session: AccountSession, confirmed: boolean) {
    if (this.live.has(pin.id) || Object.values(this.saved.pendingRevokes ?? {}).some((revoke) =>
      revoke.accountId === session.account.id && keepsConsent(revoke.pin, pin))) return;
    let channel: BrowserChannel | undefined;
    try {
      if (confirmed) this.resetRetry(pin.id);
      this.failed.delete(pin.id);
      this.setEnded(pin.id, false);
      this.unreachable.delete(pin.id);
      let secret = Object.hasOwn(this.saved.links, pin.id) ? this.saved.links[pin.id] : undefined;
      if (secret?.bindingId !== pin.bindingId) secret = undefined;
      if (!secret && !confirmed) return;
      channel = await BrowserChannel.open(pin);
      this.retryDelay.delete(pin.id);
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
      this.waits.delete(pin.id);
      this.installLive(pin, channel);
      await this.reconcile(pin, channel);
      channel = undefined;
    } catch (error) {
      if (error instanceof ChannelError && ['invalid_link', 'invalid_assertion', 'credential_reused', 'credential_retired'].includes(error.code)) {
        if ((this.handover ?? this.pending)?.scope.pin.id === pin.id) await this.takeBack('instance-ended', false);
        delete this.saved.links[pin.id];
        this.resetRetry(pin.id);
        if (['invalid_link', 'credential_retired'].includes(error.code)) this.setEnded(pin.id, true);
        await this.persist();
      }
      if (error instanceof ChannelError && error.code === 'new_device_waits') {
        this.waits.add(pin.id);
        this.retryDelay.set(pin.id, WAITS_AGAIN_MS);
      } else if (error instanceof ChannelError && ['transport_unavailable', 'handshake_timeout'].includes(error.code)) {
        this.unreachable.add(pin.id);
      } else {
        this.waits.delete(pin.id);
        if (!this.saved.ended?.includes(pin.id)) this.failed.add(pin.id);
      }
      this.scheduleReconnect(pin.id);
    } finally { channel?.close(); this.changed(); }
  }

  private scheduleReconnect(id: string) {
    if (!Object.hasOwn(this.saved.links, id) || this.retry.has(id)) return;
    const wait = this.retryDelay.get(id) ?? 1_000;
    this.retryDelay.set(id, Math.min(wait * 2, 15_000));
    this.retry.set(id, setTimeout(() => {
      this.retry.delete(id);
      void this.enqueue(() => this.refresh()).catch(() => this.changed());
    }, wait));
  }

  private resetRetry(id: string) {
    clearTimeout(this.retry.get(id));
    this.retry.delete(id);
    this.retryDelay.delete(id);
    this.unreachable.delete(id);
    this.waits.delete(id);
  }

  private async unlink(id: string, generation: string) {
    const secret = this.saved.links[id];
    const known = this.saved.pins[id];
    const pin = known?.pin;
    const session = this.saved.session;
    if (!secret || !pin || known.pending || pin.bindingId !== secret.bindingId || !session ||
        await credentialGeneration(secret.credential) !== generation) return false;
    const key = JSON.stringify([session.account.id, id, pin.origin, pin.bindingId, pin.publicKey, generation]);
    const links = { ...this.saved.links };
    delete links[id];
    const hadConsent = (this.handover ?? this.pending)?.scope.pin.id === id;
    const next: SavedAccount = { ...this.saved, links, expectsConsent: hadConsent ? false : this.saved.expectsConsent,
      pendingRevokes: { ...this.saved.pendingRevokes, [key]: { pin, accountId: session.account.id, secret } } };
    await chrome.storage.local.set({ avibeBrowserAccount: next });
    this.saved = next;
    this.confirmations.delete(id);
    this.resetRetry(id);
    const channel = this.live.get(id);
    const clearing = hadConsent ? this.takeBack('taken-back', false) : undefined;
    if (channel) {
      channel.close();
      await this.closed(id, channel);
    }
    await clearing?.catch(() => {});
    await this.refresh().catch(() => {});
    return true;
  }

  private async flushRevokes(session: AccountSession) {
    for (const [key, { pin, accountId, secret }] of Object.entries(this.saved.pendingRevokes ?? {})) {
      const current = this.pins.get(pin.id);
      if (accountId !== session.account.id || !this.authorityReady || !current || !keepsConsent(pin, current) ||
          secret.bindingId !== current.bindingId || !this.directory.some((row) => row.id === pin.id && this.canDial(row, current))) continue;
      let channel: BrowserChannel | undefined;
      try {
        channel = await BrowserChannel.open(current, true);
        await channel.exchange({ type: 'authenticate', credential: secret.credential }, 'ready');
        await channel.exchange({ type: 'link.revoke' }, 'link.revoked', 1_500);
      } catch (error) {
        if (!(error instanceof ChannelError) || error.code !== 'credential_retired') continue;
      } finally { channel?.close(); }
      const pendingRevokes = { ...this.saved.pendingRevokes };
      delete pendingRevokes[key];
      const next = { ...this.saved, pendingRevokes };
      await chrome.storage.local.set({ avibeBrowserAccount: next });
      this.saved = next;
    }
  }

  private async revoke(id: string, channel: BrowserChannel) {
    if ((this.handover ?? this.pending)?.scope.pin.id === id) await this.takeBack('taken-back');
    try { await channel.exchange({ type: 'link.revoke' }, 'link.revoked', 1_500); }
    finally { channel.close(); }
  }

  private async closed(id: string, channel: BrowserChannel) {
    if (this.live.get(id) !== channel) return;
    this.live.delete(id);
    for (const [key, offer] of this.offers) if (offer.instanceId === id) this.offers.delete(key);
    this.recovery.delete(channel.id);
    if (this.attachment?.channel === channel) this.attachment = undefined;
    this.scheduleReconnect(id);
    this.changed();
  }

  private async decide(expected: Offer, windowId: number, tab?: Tab) {
    const key = offerKey(expected.instanceId, expected.requestId);
    const offer = this.offers.get(key);
    const channel = this.live.get(expected.instanceId);
    if (!this.authorityReady || !offer || !channel || !this.pins.has(expected.instanceId) || !Object.hasOwn(this.saved.links, expected.instanceId) ||
        !isPending(offer, now()) || !sameOffer(offer, expected) || !offer.target) {
      this.issue = 'request-ended';
      return;
    }
    if (tab) {
      if (this.handover || this.pending || Object.hasOwn(this.takeBacks, offer.instanceId)) return;
      let groupId: number;
      try { groupId = await this.group.begin(windowId, tab); }
      catch { this.issue = 'tab-changed'; return; }
      if (!isPending(offer, now())) { this.issue = 'request-ended'; return; }
      const pin = this.pins.get(offer.instanceId);
      const scope = pin && await this.consentScope(pin);
      if (!scope) { this.issue = 'request-ended'; return; }
      const nonce = base64url(crypto.getRandomValues(new Uint8Array(32)));
      this.pending = { offer, groupId, tab, scope, nonce, clickedAt: Date.now() };
      await this.persistHandover();
      this.pendingTimer = setTimeout(() => { void this.enqueue(async () => {
        if (this.pending?.offer === offer) channel.close();
      }); }, 8_000);
      this.ended = undefined;
    }
    this.offers.delete(key);
    channel.send({ type: 'handover.click', request_id: offer.requestId, target: offer.target,
      ...(tab ? { decision: 'accept', consent_nonce: this.pending!.nonce } : { decision: 'decline' }),
    });
  }

  private clearPending() {
    clearTimeout(this.pendingTimer);
    this.pending = undefined;
  }

  private async takeBack(reason: NonNullable<Snapshot['ended']>['reason'], send = true) {
    const handover = this.handover;
    const consent = handover ?? this.pending;
    if (!consent) return;
    this.handover = undefined;
    this.clearPending();
    this.attachment = undefined;
    const id = consent.scope.pin.id;
    const channel = this.live.get(id);
    if (channel) this.recovery.delete(channel.id);
    if (send) this.takeBacks = { ...this.takeBacks, [id]: consent };
    await this.persistHandover();
    this.operations.clear();
    if (handover) this.ended = { reason, active: handover.active };
    if (send && channel) {
      try {
        await channel.exchange(this.takeBackFrame(consent), 'hold.ended', 1_500);
        delete this.takeBacks[id];
        await this.persistHandover();
      } catch { channel.close(); }
    }
    this.changed();
  }

  private takeBackFrame(consent: Handover | Pending): Frame {
    return { type: 'hold.take_back', reason: 'taken_back', consent_nonce: consent.nonce,
      ...('active' in consent ? { hold_id: consent.active.holdId } : { request_id: consent.offer.requestId }),
    };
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
        if (isPending(offer, now()) && offer.expiresAt <= now() + 310) {
          this.offers.set(offerKey(pin.id, offer.requestId), offer);
          this.ended = undefined; // The end of the last handover has been said; it must not stand in front of a new request.
        }
        break;
      }
      case 'handover.cancelled':
        this.offers.delete(offerKey(pin.id, asString(frame.request_id)));
        if (this.pending?.offer.instanceId === pin.id && this.pending.offer.requestId === frame.request_id) {
          await this.takeBack('instance-ended', false);
        }
        break;
      case 'handover.result': {
        const pending = this.pending?.offer.instanceId === pin.id && this.pending.offer.requestId === frame.request_id
          ? this.pending : undefined;
        if (frame.code === 'accepted') {
          const holdId = asString(frame.hold_id);
          if (pending && await this.group.exists(pending.groupId)) {
            this.promote(pending, holdId, false);
            await this.persistHandover();
            await this.reconcile(pin, channel);
          } else if (pending) await this.takeBack('group-emptied');
        } else if (pending && frame.code !== 'authorization_unavailable') {
          await this.takeBack('instance-ended', false);
          this.issue = 'request-ended';
        }
        break;
      }
      case 'hold.recovery':
        await this.handleRecovery(pin, channel, frame);
        break;
      case 'hold.ended':
        if (ownsHold || (this.pending?.offer.instanceId === pin.id && this.pending.offer.requestId === frame.request_id)) {
          await this.takeBack('instance-ended', false);
        }
        break;
      case 'hold.waiting_for_user': case 'hold.resumed':
        if (ownsHold) { active.waiting = frame.type === 'hold.waiting_for_user'; await this.persistHandover(); }
        break;
      case 'browser.read': void this.read(pin.id, channel, frame).catch(() => channel.close()); break;
      case 'error':
        if (frame.code === 'invalid_link') {
          if ((this.handover ?? this.pending)?.scope.pin.id === pin.id) await this.takeBack('instance-ended', false);
          delete this.saved.links[pin.id];
          this.setEnded(pin.id, true);
          await this.persist();
          channel.close('invalid_link');
        }
        break;
      default: channel.close('invalid_frame');
    }
    this.changed();
  }

  private promote(pending: Pending, holdId: string, waiting: boolean) {
    const { scope, nonce, groupId, tab, offer, clickedAt } = pending;
    this.handover = { scope, nonce, groupId, tab, active: { ...offer, holdId, startedAt: clickedAt }, waiting };
    this.clearPending();
  }

  private async handleRecovery(pin: InstancePin, channel: BrowserChannel, frame: Frame) {
    const sent = this.recovery.get(channel.id);
    this.recovery.delete(channel.id);
    const consent = this.handover ?? this.pending;
    if (!consent || consent.scope.pin.id !== pin.id) return;
    const knownId = 'active' in consent && consent.active.holdId === frame.hold_id;
    if (sent !== consent && !knownId) return;
    if (frame.code === 'ended') {
      await this.takeBack('instance-ended', false);
      return;
    }
    if (frame.code === 'pending') {
      this.attachment = undefined;
      if (sent === consent) this.recovery.set(channel.id, consent);
      return;
    }
    if (frame.code !== 'attached' || typeof frame.waiting_for_user !== 'boolean') throw new Error('Invalid recovery receipt');
    const holdId = asString(frame.hold_id);
    if ('active' in consent && consent.active.holdId !== holdId) throw new Error('Unexpected recovered handover');
    if (!await this.group.exists(consent.groupId)) { await this.takeBack('group-emptied'); return; }
    const attached = this.handover;
    if (attached) attached.waiting = frame.waiting_for_user;
    else this.promote(consent as Pending, holdId, frame.waiting_for_user);
    await this.persistHandover();
    if (this.authorityReady && this.handover) this.attachment = { handover: this.handover, channel };
  }

  private async read(id: string, channel: BrowserChannel, frame: Frame) {
    const holdId = asString(frame.hold_id);
    const operation = asString(frame.operation_id);
    const reply = { type: 'browser.result', hold_id: holdId, operation_id: operation };
    const hold = this.handover;
    const attachment = this.attachment;
    if (!this.authorityReady || !hold || attachment?.handover !== hold || attachment.channel !== channel ||
        hold.active.instanceId !== id || hold.active.holdId !== holdId) {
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
      if (!this.authorityReady || this.attachment !== attachment) { channel.send({ ...reply, code: 'hold_inactive' }); return; }
      if (hold.waiting) { channel.send({ ...reply, code: 'user_turn' }); return; }
      const read = result.result.result;
      if (read.code !== 'ok') { channel.send({ ...reply, code: read.code }); return; }
      const payload = { ...reply, code: 'ok', snapshot: read.text };
      channel.send(encodeProtectedFrame(payload) ? payload : { ...reply, code: 'result_too_large' });
    } catch { channel.send({ ...reply, code: 'target_changed' }); }
  }
}
