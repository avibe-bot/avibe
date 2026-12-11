const Jn = "avibe.vault.crypto";
const he = {
  sandboxVersion: "0.1.0",
  // Resource hashes are the authority; this source-input identity additionally
  // binds ready/handshake and same-release top-level ceremony pairing.
  buildHash: "e06d95f8ad327762df73bc0c01573767336de7f7ecd2173d48f3da1c2cd9a4b1"
};
class S extends Error {
  code;
  retryable;
  constructor(t, n, r = !1) {
    super(n ?? t), this.code = t, this.retryable = r;
  }
}
function Ud(e) {
  let t;
  try {
    t = new URL(e);
  } catch {
    return !1;
  }
  const n = t.hostname.toLowerCase();
  return n === "localhost" || n === "127.0.0.1" || n === "::1" || n === "[::1]" ? t.protocol === "http:" || t.protocol === "https:" : !!(t.protocol === "https:" && (n === "avibe.bot" || n.endsWith(".avibe.bot")));
}
function Km(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return t.channel === Jn && t.version === 2 && typeof t.id == "string" && t.id.length > 0 && typeof t.op == "string";
}
const Fm = /^[A-Za-z0-9_-]{16,128}$/;
function Ep(e) {
  return typeof e == "object" && e !== null;
}
function jm(e) {
  return Ep(e) ? e.channel === Jn && e.version === 2 && e.kind === "event" && e.event === "confirm.surface" : !1;
}
class Vm {
  handlers = /* @__PURE__ */ new Map();
  pinnedParentOrigin = null;
  pinnedSource = null;
  handshakeNonce = null;
  activeSurfaceSlots = /* @__PURE__ */ new Map();
  register(t, n) {
    this.handlers.set(t, n);
  }
  emit(t, n) {
    !this.pinnedSource || this.pinnedParentOrigin === null || this.pinnedSource.postMessage(
      {
        channel: Jn,
        version: 2,
        kind: "event",
        event: t,
        ...n !== void 0 ? { payload: n } : {}
      },
      this.pinnedParentOrigin
    );
  }
  /** Start listening + announce readiness to the embedder. */
  start() {
    window.addEventListener("message", (t) => void this.onMessage(t)), window.parent !== window && this.announceReady();
  }
  announceReady() {
    this.postToParent(window.parent, {
      type: "ready",
      channel: Jn,
      version: 2,
      build: he,
      capabilities: {
        operations: Array.from(this.handlers.keys())
      }
    });
  }
  async onMessage(t) {
    if (window.parent === window || t.source !== window.parent || !Ud(t.origin)) return;
    if (jm(t.data)) {
      if (t.origin === this.pinnedParentOrigin && t.source === this.pinnedSource) {
        const c = t.data.surface ?? t.data.payload;
        c !== void 0 && this.recordParentSurfaceEvent(t.data, c);
      }
      return;
    }
    if (!Km(t.data)) return;
    const n = t.data, r = this.pinnedParentOrigin === null;
    if (r) {
      const c = this.validateInitialHandshake(n, t.origin);
      if (!c) return;
      this.pinnedParentOrigin = t.origin, this.pinnedSource = t.source, this.handshakeNonce = c;
    } else if (t.origin !== this.pinnedParentOrigin || t.source !== this.pinnedSource || this.handshakeNonce === null)
      return;
    const i = this.handlers.get(n.op);
    if (!i) {
      this.reply(t.source, this.fail(n.id, "unknown_operation")), r && this.clearPin();
      return;
    }
    if (n.authorizationWindow !== void 0 && (typeof n.authorizationWindow != "string" || !Fm.test(n.authorizationWindow))) {
      this.reply(t.source, this.fail(n.id, "invalid_payload", "authorizationWindow is invalid")), r && this.clearPin();
      return;
    }
    let o = n.authorizationWindow;
    const s = {
      ...n.surface !== void 0 ? { surface: this.parentSurface(n.surface) } : {}
    };
    this.activeSurfaceSlots.set(n.id, s);
    const a = {
      ...s.surface ? { surface: s.surface } : {},
      latestSurface: () => s.surface,
      takeAuthorizationWindow: () => {
        const c = o;
        return o = void 0, c;
      }
    };
    try {
      const c = await i(n.payload, a);
      this.reply(t.source, {
        channel: Jn,
        version: 2,
        id: n.id,
        ok: !0,
        result: c
      });
    } catch (c) {
      const l = c instanceof S ? c.code : "internal_error", d = c instanceof S ? c.retryable : !1, u = c instanceof S ? c.message : void 0;
      this.reply(t.source, this.fail(n.id, l, u, d)), r && this.clearPin();
    } finally {
      this.activeSurfaceSlots.delete(n.id);
    }
  }
  validateInitialHandshake(t, n) {
    if (t.op !== "handshake" || !Ep(t.payload)) return null;
    const r = t.payload.parentOrigin, i = t.payload.nonce;
    return typeof r != "string" || r !== n || !Ud(r) || typeof i != "string" || i.length < 16 || i.length > 256 ? null : i;
  }
  clearPin() {
    this.pinnedParentOrigin = null, this.pinnedSource = null, this.handshakeNonce = null, this.activeSurfaceSlots.clear();
  }
  parentSurface(t) {
    return { value: t, receivedAt: Date.now() };
  }
  recordParentSurfaceEvent(t, n) {
    const r = typeof t.id == "string" ? t.id : typeof t.requestId == "string" ? t.requestId : null;
    if (r) {
      const o = this.activeSurfaceSlots.get(r);
      o && (o.surface = this.parentSurface(n));
      return;
    }
    if (this.activeSurfaceSlots.size !== 1) return;
    const [i] = this.activeSurfaceSlots.values();
    i && (i.surface = this.parentSurface(n));
  }
  fail(t, n, r, i = !1) {
    return { channel: Jn, version: 2, id: t, ok: !1, error: { code: n, message: r, retryable: i } };
  }
  reply(t, n) {
    !t || this.pinnedParentOrigin === null || t.postMessage(n, this.pinnedParentOrigin);
  }
  postToParent(t, n) {
    t.postMessage(n, "*");
  }
}
function tl() {
  return new URLSearchParams((window.location.hash ?? "").slice(1));
}
function Ap(e, t, n, r = {}) {
  const i = new URL(window.location.href);
  return he.buildHash !== "dev" && (i.pathname = `/v/${he.buildHash}/index.html`), i.search = "", i.hash = new URLSearchParams({ mode: e, id: t, ...n, ...r }).toString(), i.toString();
}
function Lr(e) {
  if (!e || typeof e != "object") return !1;
  const t = e;
  return t.buildHash === he.buildHash && t.sandboxVersion === he.sandboxVersion;
}
async function qm() {
  if (he.buildHash === "dev") return;
  const e = new URL(window.location.href);
  if (e.pathname !== `/v/${he.buildHash}/index.html` || e.search)
    throw new Error("Sandbox release document URL mismatch");
  const t = document.querySelectorAll('link[rel="stylesheet"]');
  if (t.length !== 1 || !t[0].integrity.startsWith("sha256-") || !t[0].href.startsWith(`${e.origin}/v/${he.buildHash}/assets/`))
    throw new Error("Sandbox release stylesheet is not pinned");
  const n = t[0];
  n.sheet || await new Promise((r, i) => {
    const o = () => a(new Error("Sandbox release stylesheet failed integrity or loading")), s = () => n.sheet ? a() : o(), a = (l) => {
      clearTimeout(c), n.removeEventListener("load", s), n.removeEventListener("error", o), window.removeEventListener("load", s), window.removeEventListener("pagehide", o), l ? i(l) : r();
    }, c = setTimeout(o, 1e4);
    n.addEventListener("load", s, { once: !0 }), n.addEventListener("error", o, { once: !0 }), window.addEventListener("load", s, { once: !0 }), window.addEventListener("pagehide", o, { once: !0 }), (n.sheet || document.readyState === "complete") && s();
  });
}
class St extends Error {
  constructor(t) {
    let n;
    t instanceof Error ? n = t.message : typeof t == "string" ? n = t : n = "", super(n), this.name = this.constructor.name;
  }
}
class Ot extends St {
}
class Fo extends St {
}
class oo extends St {
}
class Wm extends St {
}
class Gm extends St {
}
class Zm extends St {
}
class Ym extends St {
}
class Xm extends St {
}
class Jm extends St {
}
class Qm extends St {
}
class nl extends St {
}
const eb = {}, Sp = tb(globalThis, eb);
function tb(e, t) {
  return new Proxy(e, {
    get(n, r, i) {
      return r in t ? t[r] : e[r];
    },
    set(n, r, i) {
      return r in t && delete t[r], e[r] = i, !0;
    },
    deleteProperty(n, r) {
      let i = !1;
      return r in t && (delete t[r], i = !0), r in e && (delete e[r], i = !0), i;
    },
    ownKeys(n) {
      const r = Reflect.ownKeys(e), i = Reflect.ownKeys(t), o = new Set(i);
      return [...r.filter((s) => !o.has(s)), ...i];
    },
    defineProperty(n, r, i) {
      return r in t && delete t[r], Reflect.defineProperty(e, r, i), !0;
    },
    getOwnPropertyDescriptor(n, r) {
      return r in t ? Reflect.getOwnPropertyDescriptor(t, r) : Reflect.getOwnPropertyDescriptor(e, r);
    },
    has(n, r) {
      return r in t || r in e;
    }
  });
}
async function nb() {
  if (Sp !== void 0 && globalThis.crypto !== void 0)
    return globalThis.crypto.subtle;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => Um);
    return e.subtle;
  } catch (e) {
    throw new nl(e);
  }
}
class rl {
  constructor() {
    Object.defineProperty(this, "_api", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    });
  }
  async _setup() {
    this._api === void 0 && (this._api = await nb());
  }
}
const wn = {
  Base: 0,
  Psk: 1,
  Auth: 2,
  AuthPsk: 3
}, Dd = {
  DhkemX25519HkdfSha256: 32
}, _p = {
  HkdfSha256: 1
}, il = {
  Aes128Gcm: 1,
  Aes256Gcm: 2,
  ExportOnly: 65535
}, ts = 8192, rb = 268435456, zd = 32, je = /* @__PURE__ */ new Uint8Array(0), Ct = 0n, kr = 1n, so = 2n, ib = /* @__PURE__ */ new Uint8Array([
  75,
  69,
  77,
  0,
  0
]), Md = /* @__PURE__ */ new Uint8Array([
  72,
  80,
  75,
  69,
  45,
  118,
  49
]);
function jo(e) {
  return new Uint8Array(ue(e));
}
function ue(e) {
  return e instanceof ArrayBuffer ? e : ArrayBuffer.isView(e) ? new Uint8Array(e.buffer, e.byteOffset, e.byteLength).slice().buffer : new Uint8Array(e).slice().buffer;
}
class ob extends rl {
  constructor() {
    super(), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: _p.HkdfSha256
    }), Object.defineProperty(this, "hashSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "_suiteId", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: je
    }), Object.defineProperty(this, "algHash", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: {
        name: "HMAC",
        hash: "SHA-256",
        length: 256
      }
    });
  }
  init(t) {
    this._suiteId = t;
  }
  buildLabeledIkm(t, n) {
    this._checkInit();
    const r = new Uint8Array(7 + this._suiteId.byteLength + t.byteLength + n.byteLength);
    return r.set(Md, 0), r.set(this._suiteId, 7), r.set(t, 7 + this._suiteId.byteLength), r.set(n, 7 + this._suiteId.byteLength + t.byteLength), r;
  }
  buildLabeledInfo(t, n, r) {
    this._checkInit();
    const i = new Uint8Array(9 + this._suiteId.byteLength + t.byteLength + n.byteLength);
    return i.set(new Uint8Array([0, r]), 0), i.set(Md, 2), i.set(this._suiteId, 9), i.set(t, 9 + this._suiteId.byteLength), i.set(n, 9 + this._suiteId.byteLength + t.byteLength), i;
  }
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : ue(t);
    if (r.byteLength !== this.hashSize)
      throw new Ot("The salt length must be the same as the hashSize");
    const i = ue(n), o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
  async expand(t, n, r) {
    await this._setup();
    const i = ue(t), o = await this._api.importKey("raw", i, this.algHash, !1, [
      "sign"
    ]), s = new ArrayBuffer(r), a = new Uint8Array(s);
    let c = je;
    const l = jo(n), d = new Uint8Array(1);
    if (r > 255 * this.hashSize)
      throw new Error("Entropy limit reached");
    const u = new Uint8Array(this.hashSize + l.length + 1);
    for (let f = 1, p = 0; p < a.length; f++)
      d[0] = f, u.set(c, 0), u.set(l, c.length), u.set(d, c.length + l.length), c = new Uint8Array(await this._api.sign("HMAC", o, u.slice(0, c.length + l.length + 1))), a.length - p >= c.length ? (a.set(c, p), p += c.length) : (a.set(c.slice(0, a.length - p), p), p += a.length - p);
    return s;
  }
  async extractAndExpand(t, n, r, i) {
    await this._setup();
    const o = ue(n), s = await this._api.importKey("raw", o, "HKDF", !1, ["deriveBits"]);
    return await this._api.deriveBits({
      name: "HKDF",
      hash: this.algHash.hash,
      salt: ue(t),
      info: ue(r)
    }, s, i * 8);
  }
  async labeledExtract(t, n, r) {
    return await this.extract(t, this.buildLabeledIkm(n, r));
  }
  async labeledExpand(t, n, r, i) {
    return await this.expand(t, this.buildLabeledInfo(n, r, i), i);
  }
  _checkInit() {
    if (this._suiteId === je)
      throw new Error("Not initialized. Call init()");
  }
}
class Ip extends ob {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: _p.HkdfSha256
    }), Object.defineProperty(this, "hashSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 32
    }), Object.defineProperty(this, "algHash", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: {
        name: "HMAC",
        hash: "SHA-256",
        length: 256
      }
    });
  }
}
const pi = (e) => typeof e == "object" && e !== null && typeof e.privateKey == "object" && typeof e.publicKey == "object";
function Bi(e, t) {
  if (t <= 0)
    throw new Error("i2Osp: too small size");
  if (e >= 256 ** t)
    throw new Error("i2Osp: too large integer");
  const n = new Uint8Array(t);
  for (let r = 0; r < t && e; r++)
    n[t - (r + 1)] = e % 256, e = Math.floor(e / 256);
  return n;
}
function ao(e, t) {
  const n = new Uint8Array(e.length + t.length);
  return n.set(e, 0), n.set(t, e.length), n;
}
function Kd(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = atob(t), r = new Uint8Array(n.length);
  for (let i = 0; i < n.length; i++)
    r[i] = n.charCodeAt(i);
  return r;
}
async function sb() {
  if (typeof Sp < "u" && globalThis.crypto !== void 0)
    return globalThis.crypto;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => Um);
    return e;
  } catch {
    throw new Error("failed to load Crypto");
  }
}
function ab(e, t) {
  if (e.byteLength !== t.byteLength)
    throw new Error("xor: different length inputs");
  const n = new Uint8Array(e.byteLength);
  for (let r = 0; r < e.byteLength; r++)
    n[r] = e[r] ^ t[r];
  return n;
}
const cb = /* @__PURE__ */ new Uint8Array([
  101,
  97,
  101,
  95,
  112,
  114,
  107
]), lb = /* @__PURE__ */ new Uint8Array([
  115,
  104,
  97,
  114,
  101,
  100,
  95,
  115,
  101,
  99,
  114,
  101,
  116
]);
function db(e, t, n) {
  const r = new Uint8Array(e.length + t.length + n.length);
  return r.set(e, 0), r.set(t, e.length), r.set(n, e.length + t.length), r;
}
class ub {
  constructor(t, n, r) {
    Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "secretSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "encSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "publicKeySize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "privateKeySize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "_prim", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_kdf", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.id = t, this._prim = n, this._kdf = r;
    const i = new Uint8Array(ib);
    i.set(Bi(this.id, 2), 3), this._kdf.init(i);
  }
  async serializePublicKey(t) {
    return await this._prim.serializePublicKey(t);
  }
  async deserializePublicKey(t) {
    return await this._prim.deserializePublicKey(ue(t));
  }
  async serializePrivateKey(t) {
    return await this._prim.serializePrivateKey(t);
  }
  async deserializePrivateKey(t) {
    return await this._prim.deserializePrivateKey(ue(t));
  }
  async importKey(t, n, r = !0) {
    return await this._prim.importKey(t, n, r);
  }
  async generateKeyPair() {
    return await this._prim.generateKeyPair();
  }
  async deriveKeyPair(t) {
    const n = ue(t);
    if (n.byteLength > ts)
      throw new Ot("Too long ikm");
    return await this._prim.deriveKeyPair(n);
  }
  async encap(t) {
    let n;
    t.ekm === void 0 ? n = await this.generateKeyPair() : pi(t.ekm) ? n = t.ekm : n = await this.deriveKeyPair(t.ekm);
    const r = await this._prim.serializePublicKey(n.publicKey), i = await this._prim.serializePublicKey(t.recipientPublicKey);
    try {
      let o;
      if (t.senderKey === void 0)
        o = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey));
      else {
        const c = pi(t.senderKey) ? t.senderKey.privateKey : t.senderKey, l = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey)), d = new Uint8Array(await this._prim.dh(c, t.recipientPublicKey));
        o = ao(l, d);
      }
      let s;
      if (t.senderKey === void 0)
        s = ao(new Uint8Array(r), new Uint8Array(i));
      else {
        const c = pi(t.senderKey) ? t.senderKey.publicKey : await this._prim.derivePublicKey(t.senderKey), l = await this._prim.serializePublicKey(c);
        s = db(new Uint8Array(r), new Uint8Array(i), new Uint8Array(l));
      }
      const a = await this._generateSharedSecret(o, s);
      return {
        enc: r,
        sharedSecret: a
      };
    } catch (o) {
      throw new Wm(o);
    }
  }
  async decap(t) {
    const n = ue(t.enc), r = await this._prim.deserializePublicKey(n), i = pi(t.recipientKey) ? t.recipientKey.privateKey : t.recipientKey, o = pi(t.recipientKey) ? t.recipientKey.publicKey : await this._prim.derivePublicKey(t.recipientKey), s = await this._prim.serializePublicKey(o);
    try {
      let a;
      if (t.senderPublicKey === void 0)
        a = new Uint8Array(await this._prim.dh(i, r));
      else {
        const l = new Uint8Array(await this._prim.dh(i, r)), d = new Uint8Array(await this._prim.dh(i, t.senderPublicKey));
        a = ao(l, d);
      }
      let c;
      if (t.senderPublicKey === void 0)
        c = ao(new Uint8Array(n), new Uint8Array(s));
      else {
        const l = await this._prim.serializePublicKey(t.senderPublicKey);
        c = new Uint8Array(n.byteLength + s.byteLength + l.byteLength), c.set(new Uint8Array(n), 0), c.set(new Uint8Array(s), n.byteLength), c.set(new Uint8Array(l), n.byteLength + s.byteLength);
      }
      return await this._generateSharedSecret(a, c);
    } catch (a) {
      throw new Gm(a);
    }
  }
  async _generateSharedSecret(t, n) {
    const r = this._kdf.buildLabeledIkm(cb, t), i = this._kdf.buildLabeledInfo(lb, n, this.secretSize);
    return await this._kdf.extractAndExpand(je, r, i, this.secretSize);
  }
}
const co = ["deriveBits"], fb = /* @__PURE__ */ new Uint8Array([
  100,
  107,
  112,
  95,
  112,
  114,
  107
]), pb = /* @__PURE__ */ new Uint8Array([115, 107]);
class Er {
  constructor(t, n, r, i = []) {
    Object.defineProperty(this, "key", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "type", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "extractable", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: !0
    }), Object.defineProperty(this, "algorithm", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "usages", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.key = n, this.type = r, this.algorithm = { name: t }, this.usages = i, r === "public" && (this.usages = []);
  }
}
class hb {
  constructor(t, n, r, i) {
    Object.defineProperty(this, "_algName", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_curve", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_hkdf", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_nPk", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_nSk", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this._algName = t, this._nPk = n, this._nSk = n, this._curve = r, this._hkdf = i;
  }
  serializePublicKey(t) {
    try {
      return Promise.resolve(t.key.buffer);
    } catch (n) {
      return Promise.reject(new Fo(n));
    }
  }
  async deserializePublicKey(t) {
    try {
      return await this._importRawKey(ue(t), !0);
    } catch (n) {
      throw new oo(n);
    }
  }
  serializePrivateKey(t) {
    try {
      return Promise.resolve(t.key.buffer);
    } catch (n) {
      return Promise.reject(new Fo(n));
    }
  }
  async deserializePrivateKey(t) {
    try {
      return await this._importRawKey(ue(t), !1);
    } catch (n) {
      throw new oo(n);
    }
  }
  async importKey(t, n, r) {
    try {
      if (t === "raw")
        return await this._importRawKey(n, r);
      if (n instanceof ArrayBuffer)
        throw new Error("Invalid jwk key format");
      return await this._importJWK(n, r);
    } catch (i) {
      throw new oo(i);
    }
  }
  async generateKeyPair() {
    try {
      const t = await this._curve.utils.randomSecretKey(), n = new Er(this._algName, t, "private", co);
      return { publicKey: await this.derivePublicKey(n), privateKey: n };
    } catch (t) {
      throw new nl(t);
    }
  }
  async deriveKeyPair(t) {
    try {
      const n = ue(t), r = await this._hkdf.labeledExtract(je.buffer, fb, new Uint8Array(n)), i = await this._hkdf.labeledExpand(r, pb, je, this._nSk), o = new Er(this._algName, new Uint8Array(i), "private", co);
      return {
        privateKey: o,
        publicKey: await this.derivePublicKey(o)
      };
    } catch (n) {
      throw new Qm(n);
    }
  }
  derivePublicKey(t) {
    try {
      const n = this._curve.getPublicKey(t.key);
      return Promise.resolve(new Er(this._algName, n, "public"));
    } catch (n) {
      return Promise.reject(new oo(n));
    }
  }
  dh(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t.key, n.key).buffer);
    } catch (r) {
      return Promise.reject(new Fo(r));
    }
  }
  _importRawKey(t, n) {
    return new Promise((r, i) => {
      n && t.byteLength !== this._nPk && i(new Error("Invalid length of the key")), !n && t.byteLength !== this._nSk && i(new Error("Invalid length of the key")), r(new Er(this._algName, new Uint8Array(t), n ? "public" : "private", n ? [] : co));
    });
  }
  _importJWK(t, n) {
    return new Promise((r, i) => {
      t.kty !== "OKP" && i(new Error(`Invalid kty: ${t.kty}`)), t.crv !== this._algName && i(new Error(`Invalid crv: ${t.crv}`)), n ? (typeof t.d < "u" && i(new Error("Invalid key: `d` should not be set")), typeof t.x != "string" && i(new Error("Invalid key: `x` not found")), r(new Er(this._algName, Kd(t.x), "public"))) : (typeof t.d != "string" && i(new Error("Invalid key: `d` not found")), r(new Er(this._algName, Kd(t.d), "private", co)));
    });
  }
}
const wb = ["encrypt", "decrypt"];
function yb(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Ci(e, t = "") {
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new Error(`${n}expected integer >0, got ${e}`);
  }
}
function on(e, t, n = "") {
  const r = yb(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(s + "expected Uint8Array" + a + ", got " + c);
  }
  return e;
}
function ns(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function gb(e, t) {
  on(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new Error('"digestInto() output" expected to be of length >=' + n);
}
function mb(e) {
  if (typeof e == "bigint") {
    if (!Vo(e))
      throw new Error("positive bigint expected, got " + e);
  } else
    Ci(e);
  return e;
}
function rs(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
const bb = /* @__PURE__ */ new Uint32Array([287454020]), vb = /* @__PURE__ */ new Uint8Array(bb.buffer);
vb[0];
function $a(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function It(e, t) {
  return e << 32 - t | e >>> t;
}
const Tp = /* @ts-ignore: to use toHex */ typeof Uint8Array.from([]).toHex == "function" && // @ts-ignore: to use fromHex
typeof Uint8Array.fromHex == "function", xb = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0")), kb = [
  0n,
  1n,
  2n,
  3n,
  4n,
  5n,
  6n,
  7n,
  8n,
  9n,
  10n,
  11n,
  12n,
  13n,
  14n,
  15n
];
function Eb(e) {
  if (on(e), Tp)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += xb[e[n]];
  return t;
}
const Vt = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function gc(e) {
  if (e >= Vt._0 && e <= Vt._9)
    return e - Vt._0;
  if (e >= Vt.A && e <= Vt.F)
    return e - (Vt.A - 10);
  if (e >= Vt.a && e <= Vt.f)
    return e - (Vt.a - 10);
}
function Ab(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (Tp)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const s = gc(e.charCodeAt(o)), a = gc(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function Sb(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  let t = Ct;
  for (let n = 0; n < e.length; n++) {
    const r = gc(e.charCodeAt(n));
    if (r === void 0)
      throw new Error('hex string expected, got non-hex character "' + e[n] + '" at index ' + n);
    t = t << 4n | kb[r];
  }
  return t;
}
function _b(e) {
  Ci(e, "numberToBigint");
  let t = e, n = Ct, r = 1n;
  for (; t > 0; )
    t % 2 === 1 && (n += r), t = Math.floor(t / 2), r <<= 1n;
  return n;
}
function Fd(e) {
  return Sb(Eb(mc(on(e)).reverse()));
}
function Ib(e, t) {
  Ci(t), e = mb(e);
  const n = Ab(e.toString(16).padStart(t * 2, "0"));
  if (n.length !== t)
    throw new Error("number too large");
  return n;
}
function Tb(e, t) {
  return Ib(e, t).reverse();
}
function mc(e) {
  return Uint8Array.from(e);
}
function Vo(e) {
  return typeof e == "bigint" && Ct <= e;
}
function Bb(e, t, n) {
  return Vo(e) && Vo(t) && Vo(n) && t <= e && e < n;
}
function jd(e, t, n, r) {
  if (!Bb(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function Pb(e, t = {}, n = {}) {
  if (!e || typeof e != "object")
    throw new Error("expected valid options object");
  function r(o, s, a) {
    const c = e[o];
    if (a && c === void 0)
      return;
    const l = typeof c;
    if (l !== s || c === null)
      throw new Error(`param "${o}" is invalid: expected ${s}, got ${l}`);
  }
  const i = (o, s) => Object.entries(o).forEach(([a, c]) => r(a, c, s));
  i(t, !1), i(n, !0);
}
async function $b(e = 32) {
  const t = await sb(), n = new Uint8Array(e);
  return t.getRandomValues(n), n;
}
function Ob(e) {
  return {
    oid: Uint8Array.from([
      6,
      9,
      96,
      134,
      72,
      1,
      101,
      3,
      4,
      2,
      e
    ])
  };
}
function Cb(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash must wrapped by utils.createHasher");
  Ci(e.outputLen), Ci(e.blockLen);
}
function Rb(e, t = {}) {
  const n = (o, s) => e(s).update(o).digest(), r = e(void 0), i = Object.assign(n, {
    outputLen: r.outputLen,
    blockLen: r.blockLen,
    create: (o) => e(o),
    ...t
  });
  return Object.freeze(i);
}
let Bp = class {
  constructor(t, n) {
    if (Object.defineProperty(this, "oHash", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "iHash", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "blockLen", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "outputLen", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "finished", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: !1
    }), Object.defineProperty(this, "destroyed", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: !1
    }), Cb(t), on(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), rs(i);
  }
  update(t) {
    return ns(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    ns(this), on(t, this.outputLen, "output"), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.oHash.outputLen);
    return this.digestInto(t), t;
  }
  _cloneInto(t) {
    t ||= Object.create(Object.getPrototypeOf(this), {});
    const { oHash: n, iHash: r, finished: i, destroyed: o, blockLen: s, outputLen: a } = this;
    return t = t, t.finished = i, t.destroyed = o, t.blockLen = s, t.outputLen = a, t.oHash = n._cloneInto(t.oHash), t.iHash = r._cloneInto(t.iHash), t;
  }
  clone() {
    return this._cloneInto();
  }
  destroy() {
    this.destroyed = !0, this.oHash.destroy(), this.iHash.destroy();
  }
};
const Pp = (e, t, n) => new Bp(e, t).update(n).digest();
Pp.create = (e, t) => new Bp(e, t);
function Lb(e, t, n) {
  return e & t ^ ~e & n;
}
function Hb(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Nb = class {
  constructor(t, n, r, i) {
    Object.defineProperty(this, "blockLen", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "outputLen", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "padOffset", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "isLE", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "buffer", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "view", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "finished", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: !1
    }), Object.defineProperty(this, "length", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "pos", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "destroyed", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: !1
    }), this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = $a(this.buffer);
  }
  update(t) {
    ns(this), on(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = $a(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    ns(this), gb(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, rs(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    r.setBigUint64(i - 8, _b(this.length * 8), o), this.process(r, 0);
    const a = $a(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen must be aligned to 32bit");
    const l = c / 4, d = this.get();
    if (l > d.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < l; u++)
      a.setUint32(4 * u, d[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t ||= new this.constructor(), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: s, pos: a } = this;
    return t.destroyed = s, t.finished = o, t.length = i, t.pos = a, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
};
const yn = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), Ub = /* @__PURE__ */ Uint32Array.from([
  1116352408,
  1899447441,
  3049323471,
  3921009573,
  961987163,
  1508970993,
  2453635748,
  2870763221,
  3624381080,
  310598401,
  607225278,
  1426881987,
  1925078388,
  2162078206,
  2614888103,
  3248222580,
  3835390401,
  4022224774,
  264347078,
  604807628,
  770255983,
  1249150122,
  1555081692,
  1996064986,
  2554220882,
  2821834349,
  2952996808,
  3210313671,
  3336571891,
  3584528711,
  113926993,
  338241895,
  666307205,
  773529912,
  1294757372,
  1396182291,
  1695183700,
  1986661051,
  2177026350,
  2456956037,
  2730485921,
  2820302411,
  3259730800,
  3345764771,
  3516065817,
  3600352804,
  4094571909,
  275423344,
  430227734,
  506948616,
  659060556,
  883997877,
  958139571,
  1322822218,
  1537002063,
  1747873779,
  1955562222,
  2024104815,
  2227730452,
  2361852424,
  2428436474,
  2756734187,
  3204031479,
  3329325298
]), gn = /* @__PURE__ */ new Uint32Array(64);
let Db = class extends Nb {
  constructor(t) {
    super(64, t, 8, !1);
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: s, G: a, H: c } = this;
    return [t, n, r, i, o, s, a, c];
  }
  set(t, n, r, i, o, s, a, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = s | 0, this.G = a | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      gn[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = gn[u - 15], p = gn[u - 2], h = It(f, 7) ^ It(f, 18) ^ f >>> 3, y = It(p, 17) ^ It(p, 19) ^ p >>> 10;
      gn[u] = y + gn[u - 7] + h + gn[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = It(a, 6) ^ It(a, 11) ^ It(a, 25), p = d + f + Lb(a, c, l) + Ub[u] + gn[u] | 0, y = (It(r, 2) ^ It(r, 13) ^ It(r, 22)) + Hb(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    rs(gn);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), rs(this.buffer);
  }
}, zb = class extends Db {
  constructor() {
    super(32), Object.defineProperty(this, "A", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: yn[0] | 0
    }), Object.defineProperty(this, "B", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: yn[1] | 0
    }), Object.defineProperty(this, "C", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: yn[2] | 0
    }), Object.defineProperty(this, "D", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: yn[3] | 0
    }), Object.defineProperty(this, "E", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: yn[4] | 0
    }), Object.defineProperty(this, "F", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: yn[5] | 0
    }), Object.defineProperty(this, "G", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: yn[6] | 0
    }), Object.defineProperty(this, "H", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: yn[7] | 0
    });
  }
};
const Mb = /* @__PURE__ */ Rb(
  () => new zb(),
  /* @__PURE__ */ Ob(1)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function $p(e, t) {
  const n = e % t;
  return n >= Ct ? n : t + n;
}
function yt(e, t, n) {
  let r = e;
  for (; t-- > Ct; )
    r *= r, r %= n;
  return r;
}
function Kb(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function Fb(e) {
  return Pb(e, {
    adjustScalarBytes: "function",
    powPminus2: "function"
  }), Object.freeze({ ...e });
}
function jb(e) {
  const t = Fb(e), { P: n, type: r, adjustScalarBytes: i, powPminus2: o, randomBytes: s } = t, a = r === "x25519";
  if (!a && r !== "x448")
    throw new Error("invalid type");
  const c = s || $b, l = a ? 255n : 448n, d = a ? 32 : 56, u = a ? 9n : 5n, f = a ? 121665n : 39081n, p = a ? so ** 254n : so ** 447n, h = a ? 8n * so ** 251n - kr : 4n * so ** 445n - kr, y = p + h + kr, w = (v) => $p(v, n), m = g(u);
  function g(v) {
    return Tb(w(v), d);
  }
  function E(v) {
    const b = mc(on(v, d, "uCoordinate"));
    return a && (b[31] &= 127), w(Fd(b));
  }
  function O(v) {
    return Fd(i(mc(on(v, d, "scalar"))));
  }
  function B(v, b) {
    const _ = N(E(b), O(v));
    if (_ === Ct)
      throw new Error("invalid private or public key received");
    return g(_);
  }
  function L(v) {
    return B(v, m);
  }
  const H = L, R = B;
  function T(v, b, _) {
    const P = w(v * (b - _));
    return b = w(b - P), _ = w(_ + P), { x_2: b, x_3: _ };
  }
  function N(v, b) {
    jd("u", v, Ct, n), jd("scalar", b, p, y);
    const _ = b, P = v;
    let A = kr, I = Ct, $ = v, C = kr, U = Ct;
    for (let D = l - 1n; D >= Ct; D--) {
      const K = _ >> D & kr;
      U ^= K, { x_2: A, x_3: $ } = T(U, A, $), { x_2: I, x_3: C } = T(U, I, C), U = K;
      const j = A + I, q = w(j * j), M = A - I, W = w(M * M), G = q - W, re = $ + C, ne = $ - C, xe = w(ne * j), Ze = w(re * M), fn = xe + Ze, xr = xe - Ze;
      $ = w(fn * fn), C = w(P * w(xr * xr)), A = w(q * W), I = w(G * (q + w(f * G)));
    }
    ({ x_2: A, x_3: $ } = T(U, A, $)), { x_2: I, x_3: C } = T(U, I, C);
    const F = o(I);
    return w(A * F);
  }
  const z = {
    secretKey: d,
    publicKey: d,
    seed: d
  }, x = async (v) => (v === void 0 && (v = await c(d)), on(v, z.seed, "seed"), v), k = { randomSecretKey: x };
  return Object.freeze({
    keygen: Kb(x, H),
    getSharedSecret: R,
    getPublicKey: H,
    scalarMult: B,
    scalarMultBase: L,
    utils: k,
    GuBytes: m.slice(),
    lengths: z
  });
}
class Vb extends rl {
  constructor(t) {
    super(), Object.defineProperty(this, "_rawKey", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_key", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this._rawKey = ue(t);
  }
  async seal(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: ue(t),
      additionalData: ue(r)
    };
    return await this._api.encrypt(i, this._key, ue(n));
  }
  async open(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: ue(t),
      additionalData: ue(r)
    };
    return await this._api.decrypt(i, this._key, ue(n));
  }
  async _setupKey() {
    if (this._key !== void 0)
      return;
    await this._setup();
    const t = await this._importKey(this._rawKey);
    new Uint8Array(this._rawKey).fill(0), this._key = t;
  }
  async _importKey(t) {
    return await this._api.importKey("raw", t, { name: "AES-GCM" }, !0, wb);
  }
}
class qb {
  constructor() {
    Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: il.Aes128Gcm
    }), Object.defineProperty(this, "keySize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 16
    }), Object.defineProperty(this, "nonceSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 12
    }), Object.defineProperty(this, "tagSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 16
    });
  }
  createEncryptionContext(t) {
    return new Vb(t);
  }
}
class Wb extends qb {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: il.Aes256Gcm
    }), Object.defineProperty(this, "keySize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 32
    }), Object.defineProperty(this, "nonceSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 12
    }), Object.defineProperty(this, "tagSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 16
    });
  }
}
function Vd() {
  return new Promise((e, t) => {
    t(new nl("Not supported"));
  });
}
const Gb = new Uint8Array([115, 101, 99]);
class ol {
  constructor(t, n, r) {
    Object.defineProperty(this, "_api", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "exporterSecret", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_kdf", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this._api = t, this._kdf = n, this.exporterSecret = r;
  }
  async seal(t, n) {
    return await Vd();
  }
  async open(t, n) {
    return await Vd();
  }
  async export(t, n) {
    const r = ue(t);
    if (r.byteLength > ts)
      throw new Ot("Too long exporter context");
    try {
      return await this._kdf.labeledExpand(this.exporterSecret, Gb, new Uint8Array(r), n);
    } catch (i) {
      throw new Zm(i);
    }
  }
}
class Zb extends ol {
}
class Yb extends ol {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.enc = i;
  }
}
class Op extends ol {
  constructor(t, n, r) {
    if (super(t, n, r.exporterSecret), Object.defineProperty(this, "_aead", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_nK", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_nN", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_nT", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_ctx", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), r.key === void 0 || r.baseNonce === void 0 || r.seq === void 0)
      throw new Error("Required parameters are missing");
    this._aead = r.aead, this._nK = this._aead.keySize, this._nN = this._aead.nonceSize, this._nT = this._aead.tagSize;
    const i = this._aead.createEncryptionContext(r.key);
    this._ctx = {
      key: i,
      baseNonce: r.baseNonce,
      seq: r.seq
    };
  }
  computeNonce(t) {
    const n = Bi(t.seq, t.baseNonce.byteLength);
    return ab(t.baseNonce, n).buffer;
  }
  incrementSeq(t) {
    if (t.seq > Number.MAX_SAFE_INTEGER)
      throw new Jm("Message limit reached");
    t.seq += 1;
  }
}
var Xb = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, Jb = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, qo;
class Cp {
  constructor() {
    qo.set(this, Promise.resolve());
  }
  async lock() {
    let t;
    const n = new Promise((i) => {
      t = i;
    }), r = Xb(this, qo, "f");
    return Jb(this, qo, n, "f"), await r, t;
  }
}
qo = /* @__PURE__ */ new WeakMap();
var qd = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, Qb = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, ki;
class e0 extends Op {
  constructor() {
    super(...arguments), ki.set(this, void 0);
  }
  async open(t, n = je.buffer) {
    Qb(this, ki, qd(this, ki, "f") ?? new Cp(), "f");
    const r = await qd(this, ki, "f").lock();
    let i;
    try {
      i = await this._ctx.key.open(this.computeNonce(this._ctx), ue(t), ue(n));
    } catch (o) {
      throw new Xm(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
ki = /* @__PURE__ */ new WeakMap();
var Wd = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, t0 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, Ei;
class n0 extends Op {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Ei.set(this, void 0), this.enc = i;
  }
  async seal(t, n = je.buffer) {
    t0(this, Ei, Wd(this, Ei, "f") ?? new Cp(), "f");
    const r = await Wd(this, Ei, "f").lock();
    let i;
    try {
      i = await this._ctx.key.seal(this.computeNonce(this._ctx), ue(t), ue(n));
    } catch (o) {
      throw new Ym(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
Ei = /* @__PURE__ */ new WeakMap();
const r0 = new Uint8Array([
  98,
  97,
  115,
  101,
  95,
  110,
  111,
  110,
  99,
  101
]), i0 = new Uint8Array([101, 120, 112]), o0 = new Uint8Array([
  105,
  110,
  102,
  111,
  95,
  104,
  97,
  115,
  104
]), s0 = new Uint8Array([107, 101, 121]), a0 = new Uint8Array([
  112,
  115,
  107,
  95,
  105,
  100,
  95,
  104,
  97,
  115,
  104
]), c0 = new Uint8Array([115, 101, 99, 114, 101, 116]), l0 = new Uint8Array([
  72,
  80,
  75,
  69,
  0,
  0,
  0,
  0,
  0,
  0
]);
class d0 extends rl {
  /**
   * @param params A set of parameters for building a cipher suite.
   *
   * If the error occurred, throws {@link InvalidParamError}.
   *
   * @throws {@link InvalidParamError}
   */
  constructor(t) {
    if (super(), Object.defineProperty(this, "_kem", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_kdf", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_aead", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "_suiteId", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), typeof t.kem == "number")
      throw new Ot("KemId cannot be used");
    if (this._kem = t.kem, typeof t.kdf == "number")
      throw new Ot("KdfId cannot be used");
    if (this._kdf = t.kdf, typeof t.aead == "number")
      throw new Ot("AeadId cannot be used");
    this._aead = t.aead, this._suiteId = new Uint8Array(l0), this._suiteId.set(Bi(this._kem.id, 2), 4), this._suiteId.set(Bi(this._kdf.id, 2), 6), this._suiteId.set(Bi(this._aead.id, 2), 8), this._kdf.init(this._suiteId);
  }
  /**
   * Gets the KEM context of the ciphersuite.
   */
  get kem() {
    return this._kem;
  }
  /**
   * Gets the KDF context of the ciphersuite.
   */
  get kdf() {
    return this._kdf;
  }
  /**
   * Gets the AEAD context of the ciphersuite.
   */
  get aead() {
    return this._aead;
  }
  /**
   * Creates an encryption context for a sender.
   *
   * If the error occurred, throws {@link DecapError} | {@link ValidationError}.
   *
   * @param params A set of parameters for the sender encryption context.
   * @returns A sender encryption context.
   * @throws {@link EncapError}, {@link ValidationError}
   */
  async createSenderContext(t) {
    this._validateInputLength(t), await this._setup();
    const n = await this._kem.encap(t);
    let r;
    return t.psk !== void 0 ? r = t.senderKey !== void 0 ? wn.AuthPsk : wn.Psk : r = t.senderKey !== void 0 ? wn.Auth : wn.Base, await this._keyScheduleS(r, n.sharedSecret, n.enc, t);
  }
  /**
   * Creates an encryption context for a recipient.
   *
   * If the error occurred, throws {@link DecapError}
   * | {@link DeserializeError} | {@link ValidationError}.
   *
   * @param params A set of parameters for the recipient encryption context.
   * @returns A recipient encryption context.
   * @throws {@link DecapError}, {@link DeserializeError}, {@link ValidationError}
   */
  async createRecipientContext(t) {
    this._validateInputLength(t), await this._setup();
    const n = await this._kem.decap(t);
    let r;
    return t.psk !== void 0 ? r = t.senderPublicKey !== void 0 ? wn.AuthPsk : wn.Psk : r = t.senderPublicKey !== void 0 ? wn.Auth : wn.Base, await this._keyScheduleR(r, n, t);
  }
  /**
   * Encrypts a message to a recipient.
   *
   * If the error occurred, throws `EncapError` | `MessageLimitReachedError` | `SealError` | `ValidationError`.
   *
   * @param params A set of parameters for building a sender encryption context.
   * @param pt A plain text as bytes to be encrypted.
   * @param aad Additional authenticated data as bytes fed by an application.
   * @returns A cipher text and an encapsulated key as bytes.
   * @throws {@link EncapError}, {@link MessageLimitReachedError}, {@link SealError}, {@link ValidationError}
   */
  async seal(t, n, r = je.buffer) {
    const i = await this.createSenderContext(t);
    return {
      ct: await i.seal(n, r),
      enc: i.enc
    };
  }
  /**
   * Decrypts a message from a sender.
   *
   * If the error occurred, throws `DecapError` | `DeserializeError` | `OpenError` | `ValidationError`.
   *
   * @param params A set of parameters for building a recipient encryption context.
   * @param ct An encrypted text as bytes to be decrypted.
   * @param aad Additional authenticated data as bytes fed by an application.
   * @returns A decrypted plain text as bytes.
   * @throws {@link DecapError}, {@link DeserializeError}, {@link OpenError}, {@link ValidationError}
   */
  async open(t, n, r = je.buffer) {
    return await (await this.createRecipientContext(t)).open(n, r);
  }
  // private verifyPskInputs(mode: Mode, params: KeyScheduleParams) {
  //   const gotPsk = (params.psk !== undefined);
  //   const gotPskId = (params.psk !== undefined && params.psk.id.byteLength > 0);
  //   if (gotPsk !== gotPskId) {
  //     throw new Error('Inconsistent PSK inputs');
  //   }
  //   if (gotPsk && (mode === Mode.Base || mode === Mode.Auth)) {
  //     throw new Error('PSK input provided when not needed');
  //   }
  //   if (!gotPsk && (mode === Mode.Psk || mode === Mode.AuthPsk)) {
  //     throw new Error('Missing required PSK input');
  //   }
  //   return;
  // }
  async _keySchedule(t, n, r) {
    const i = r.psk === void 0 ? je : jo(r.psk.id), o = await this._kdf.labeledExtract(je, a0, i), s = r.info === void 0 ? je : jo(r.info), a = await this._kdf.labeledExtract(je, o0, s), c = new Uint8Array(1 + o.byteLength + a.byteLength);
    c.set(new Uint8Array([t]), 0), c.set(new Uint8Array(o), 1), c.set(new Uint8Array(a), 1 + o.byteLength);
    const l = r.psk === void 0 ? je : jo(r.psk.key), d = this._kdf.buildLabeledIkm(c0, l), u = this._kdf.buildLabeledInfo(i0, c, this._kdf.hashSize), f = await this._kdf.extractAndExpand(n, d, u, this._kdf.hashSize);
    if (this._aead.id === il.ExportOnly)
      return { aead: this._aead, exporterSecret: f };
    const p = this._kdf.buildLabeledInfo(s0, c, this._aead.keySize), h = await this._kdf.extractAndExpand(n, d, p, this._aead.keySize), y = this._kdf.buildLabeledInfo(r0, c, this._aead.nonceSize), w = await this._kdf.extractAndExpand(n, d, y, this._aead.nonceSize);
    return {
      aead: this._aead,
      exporterSecret: f,
      key: h,
      baseNonce: new Uint8Array(w),
      seq: 0
    };
  }
  async _keyScheduleS(t, n, r, i) {
    const o = await this._keySchedule(t, n, i);
    return o.key === void 0 ? new Yb(this._api, this._kdf, o.exporterSecret, r) : new n0(this._api, this._kdf, o, r);
  }
  async _keyScheduleR(t, n, r) {
    const i = await this._keySchedule(t, n, r);
    return i.key === void 0 ? new Zb(this._api, this._kdf, i.exporterSecret) : new e0(this._api, this._kdf, i);
  }
  _validateInputLength(t) {
    if (t.info !== void 0 && t.info.byteLength > rb)
      throw new Ot("Too long info");
    if (t.psk !== void 0) {
      if (t.psk.key.byteLength < zd)
        throw new Ot(`PSK must have at least ${zd} bytes`);
      if (t.psk.key.byteLength > ts)
        throw new Ot("Too long psk.key");
      if (t.psk.id.byteLength > ts)
        throw new Ot("Too long psk.id");
    }
  }
}
class u0 extends d0 {
}
let f0 = class extends Ip {
};
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const p0 = 1n, Gd = 2n, h0 = 3n, w0 = 5n, Rp = 0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffedn;
function y0(e) {
  const t = 10n, n = 20n, r = 40n, i = 80n, o = Rp, a = e * e % o * e % o, c = yt(a, Gd, o) * a % o, l = yt(c, p0, o) * e % o, d = yt(l, w0, o) * l % o, u = yt(d, t, o) * d % o, f = yt(u, n, o) * u % o, p = yt(f, r, o) * f % o, h = yt(p, i, o) * p % o, y = yt(h, i, o) * p % o, w = yt(y, t, o) * d % o;
  return { pow_p_5_8: yt(w, Gd, o) * e % o, b2: a };
}
function g0(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const m0 = /* @__PURE__ */ (() => {
  const e = Rp;
  return jb({
    P: e,
    type: "x25519",
    powPminus2: (t) => {
      const { pow_p_5_8: n, b2: r } = y0(t);
      return $p(yt(n, h0, e) * r, e);
    },
    adjustScalarBytes: g0
  });
})();
class b0 extends Ip {
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : ue(t), i = ue(n);
    if (r.byteLength !== this.hashSize)
      return Pp(Mb, new Uint8Array(r), new Uint8Array(i)).buffer;
    const o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
}
class v0 extends hb {
  constructor(t) {
    super("X25519", 32, m0, t);
  }
  derive(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t, n));
    } catch (r) {
      return Promise.reject(new Fo(r));
    }
  }
}
class x0 extends ub {
  constructor() {
    const t = new b0();
    super(Dd.DhkemX25519HkdfSha256, new v0(t), t), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Dd.DhkemX25519HkdfSha256
    }), Object.defineProperty(this, "secretSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 32
    }), Object.defineProperty(this, "encSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 32
    }), Object.defineProperty(this, "publicKeySize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 32
    }), Object.defineProperty(this, "privateKeySize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 32
    });
  }
}
function Lp(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array" && "BYTES_PER_ELEMENT" in e && e.BYTES_PER_ELEMENT === 1;
}
function Dt(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(`${n}expected number, got ${typeof e}`);
  }
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new RangeError(`${n}expected integer >= 0, got ${e}`);
  }
}
function zt(e, t, n = "") {
  const r = Lp(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`, l = s + "expected Uint8Array" + a + ", got " + c;
    throw r ? new RangeError(l) : new TypeError(l);
  }
  return e;
}
function Hp(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new TypeError("Hash must wrapped by utils.createHasher");
  if (Dt(e.outputLen), Dt(e.blockLen), e.outputLen < 1)
    throw new Error('"outputLen" must be >= 1');
  if (e.blockLen < 1)
    throw new Error('"blockLen" must be >= 1');
}
function qr(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function sl(e, t) {
  zt(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new RangeError('"digestInto() output" expected to be of length >=' + n);
}
function k0(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function Mt(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Oa(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Tt(e, t) {
  return e << 32 - t | e >>> t;
}
function lo(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const E0 = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function A0(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function S0(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = A0(e[t]);
  return e;
}
const Zd = E0 ? (e) => e : S0, Np = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", _0 = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function al(e) {
  if (zt(e), Np)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += _0[e[n]];
  return t;
}
const qt = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function Yd(e) {
  if (e >= qt._0 && e <= qt._9)
    return e - qt._0;
  if (e >= qt.A && e <= qt.F)
    return e - (qt.A - 10);
  if (e >= qt.a && e <= qt.f)
    return e - (qt.a - 10);
}
function cl(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  if (Np)
    try {
      return Uint8Array.fromHex(e);
    } catch (i) {
      throw i instanceof SyntaxError ? new RangeError(i.message) : i;
    }
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new RangeError("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const s = Yd(e.charCodeAt(o)), a = Yd(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new RangeError('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function I0(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    zt(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
function Js(e, t = {}) {
  const n = (i, o) => e(o).update(i).digest(), r = e(void 0);
  return n.outputLen = r.outputLen, n.blockLen = r.blockLen, n.canXOF = r.canXOF, n.create = (i) => e(i), Object.assign(n, t), Object.freeze(n);
}
function ll(e = 32) {
  Dt(e, "bytesLength");
  const t = typeof globalThis == "object" ? globalThis.crypto : null;
  if (typeof t?.getRandomValues != "function")
    throw new Error("crypto.getRandomValues must be defined");
  if (e > 65536)
    throw new RangeError(`"bytesLength" expected <= 65536, got ${e}`);
  return t.getRandomValues(new Uint8Array(e));
}
const Up = (e) => ({
  // Current NIST hashAlgs suffixes used here fit in one DER subidentifier octet.
  // Larger suffix values would need base-128 OID encoding and a different length byte.
  oid: Uint8Array.from([6, 9, 96, 134, 72, 1, 101, 3, 4, 2, e])
});
function T0(e, t, n) {
  return e & t ^ ~e & n;
}
function B0(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let dl = class {
  blockLen;
  outputLen;
  canXOF = !1;
  padOffset;
  isLE;
  // For partial updates less than block size
  buffer;
  view;
  finished = !1;
  length = 0;
  pos = 0;
  destroyed = !1;
  constructor(t, n, r, i) {
    this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Oa(this.buffer);
  }
  update(t) {
    qr(this), zt(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Oa(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    qr(this), sl(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, Mt(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    r.setBigUint64(i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Oa(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen must be aligned to 32bit");
    const l = c / 4, d = this.get();
    if (l > d.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < l; u++)
      a.setUint32(4 * u, d[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t ||= new this.constructor(), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: s, pos: a } = this;
    return t.destroyed = s, t.finished = o, t.length = i, t.pos = a, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
};
const mn = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), He = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  4089235720,
  3144134277,
  2227873595,
  1013904242,
  4271175723,
  2773480762,
  1595750129,
  1359893119,
  2917565137,
  2600822924,
  725511199,
  528734635,
  4215389547,
  1541459225,
  327033209
]), uo = /* @__PURE__ */ BigInt(2 ** 32 - 1), Xd = /* @__PURE__ */ BigInt(32);
function P0(e, t = !1) {
  return t ? { h: Number(e & uo), l: Number(e >> Xd & uo) } : { h: Number(e >> Xd & uo) | 0, l: Number(e & uo) | 0 };
}
function Dp(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = P0(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const Jd = (e, t, n) => e >>> n, Qd = (e, t, n) => e << 32 - n | t >>> n, Ar = (e, t, n) => e >>> n | t << 32 - n, Sr = (e, t, n) => e << 32 - n | t >>> n, fo = (e, t, n) => e << 64 - n | t >>> n - 32, po = (e, t, n) => e >>> n - 32 | t << 64 - n, $0 = (e, t, n) => e << n | t >>> 32 - n, O0 = (e, t, n) => t << n | e >>> 32 - n, C0 = (e, t, n) => t << n - 32 | e >>> 64 - n, R0 = (e, t, n) => e << n - 32 | t >>> 64 - n;
function Wt(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const L0 = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), H0 = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, N0 = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), U0 = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, D0 = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), z0 = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, M0 = /* @__PURE__ */ Uint32Array.from([
  1116352408,
  1899447441,
  3049323471,
  3921009573,
  961987163,
  1508970993,
  2453635748,
  2870763221,
  3624381080,
  310598401,
  607225278,
  1426881987,
  1925078388,
  2162078206,
  2614888103,
  3248222580,
  3835390401,
  4022224774,
  264347078,
  604807628,
  770255983,
  1249150122,
  1555081692,
  1996064986,
  2554220882,
  2821834349,
  2952996808,
  3210313671,
  3336571891,
  3584528711,
  113926993,
  338241895,
  666307205,
  773529912,
  1294757372,
  1396182291,
  1695183700,
  1986661051,
  2177026350,
  2456956037,
  2730485921,
  2820302411,
  3259730800,
  3345764771,
  3516065817,
  3600352804,
  4094571909,
  275423344,
  430227734,
  506948616,
  659060556,
  883997877,
  958139571,
  1322822218,
  1537002063,
  1747873779,
  1955562222,
  2024104815,
  2227730452,
  2361852424,
  2428436474,
  2756734187,
  3204031479,
  3329325298
]), bn = /* @__PURE__ */ new Uint32Array(64);
class K0 extends dl {
  constructor(t) {
    super(64, t, 8, !1);
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: s, G: a, H: c } = this;
    return [t, n, r, i, o, s, a, c];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = s | 0, this.G = a | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      bn[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = bn[u - 15], p = bn[u - 2], h = Tt(f, 7) ^ Tt(f, 18) ^ f >>> 3, y = Tt(p, 17) ^ Tt(p, 19) ^ p >>> 10;
      bn[u] = y + bn[u - 7] + h + bn[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = Tt(a, 6) ^ Tt(a, 11) ^ Tt(a, 25), p = d + f + T0(a, c, l) + M0[u] + bn[u] | 0, y = (Tt(r, 2) ^ Tt(r, 13) ^ Tt(r, 22)) + B0(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    Mt(bn);
  }
  destroy() {
    this.destroyed = !0, this.set(0, 0, 0, 0, 0, 0, 0, 0), Mt(this.buffer);
  }
}
class F0 extends K0 {
  // We cannot use array here since array allows indexing by variable
  // which means optimizer/compiler cannot use registers.
  A = mn[0] | 0;
  B = mn[1] | 0;
  C = mn[2] | 0;
  D = mn[3] | 0;
  E = mn[4] | 0;
  F = mn[5] | 0;
  G = mn[6] | 0;
  H = mn[7] | 0;
  constructor() {
    super(32);
  }
}
const zp = Dp([
  "0x428a2f98d728ae22",
  "0x7137449123ef65cd",
  "0xb5c0fbcfec4d3b2f",
  "0xe9b5dba58189dbbc",
  "0x3956c25bf348b538",
  "0x59f111f1b605d019",
  "0x923f82a4af194f9b",
  "0xab1c5ed5da6d8118",
  "0xd807aa98a3030242",
  "0x12835b0145706fbe",
  "0x243185be4ee4b28c",
  "0x550c7dc3d5ffb4e2",
  "0x72be5d74f27b896f",
  "0x80deb1fe3b1696b1",
  "0x9bdc06a725c71235",
  "0xc19bf174cf692694",
  "0xe49b69c19ef14ad2",
  "0xefbe4786384f25e3",
  "0x0fc19dc68b8cd5b5",
  "0x240ca1cc77ac9c65",
  "0x2de92c6f592b0275",
  "0x4a7484aa6ea6e483",
  "0x5cb0a9dcbd41fbd4",
  "0x76f988da831153b5",
  "0x983e5152ee66dfab",
  "0xa831c66d2db43210",
  "0xb00327c898fb213f",
  "0xbf597fc7beef0ee4",
  "0xc6e00bf33da88fc2",
  "0xd5a79147930aa725",
  "0x06ca6351e003826f",
  "0x142929670a0e6e70",
  "0x27b70a8546d22ffc",
  "0x2e1b21385c26c926",
  "0x4d2c6dfc5ac42aed",
  "0x53380d139d95b3df",
  "0x650a73548baf63de",
  "0x766a0abb3c77b2a8",
  "0x81c2c92e47edaee6",
  "0x92722c851482353b",
  "0xa2bfe8a14cf10364",
  "0xa81a664bbc423001",
  "0xc24b8b70d0f89791",
  "0xc76c51a30654be30",
  "0xd192e819d6ef5218",
  "0xd69906245565a910",
  "0xf40e35855771202a",
  "0x106aa07032bbd1b8",
  "0x19a4c116b8d2d0c8",
  "0x1e376c085141ab53",
  "0x2748774cdf8eeb99",
  "0x34b0bcb5e19b48a8",
  "0x391c0cb3c5c95a63",
  "0x4ed8aa4ae3418acb",
  "0x5b9cca4f7763e373",
  "0x682e6ff3d6b2b8a3",
  "0x748f82ee5defb2fc",
  "0x78a5636f43172f60",
  "0x84c87814a1f0ab72",
  "0x8cc702081a6439ec",
  "0x90befffa23631e28",
  "0xa4506cebde82bde9",
  "0xbef9a3f7b2c67915",
  "0xc67178f2e372532b",
  "0xca273eceea26619c",
  "0xd186b8c721c0c207",
  "0xeada7dd6cde0eb1e",
  "0xf57d4f7fee6ed178",
  "0x06f067aa72176fba",
  "0x0a637dc5a2c898a6",
  "0x113f9804bef90dae",
  "0x1b710b35131c471b",
  "0x28db77f523047d84",
  "0x32caab7b40c72493",
  "0x3c9ebe0a15c9bebc",
  "0x431d67c49c100d4c",
  "0x4cc5d4becb3e42b6",
  "0x597f299cfc657e2a",
  "0x5fcb6fab3ad6faec",
  "0x6c44198c4a475817"
].map((e) => BigInt(e))), j0 = zp[0], V0 = zp[1], vn = /* @__PURE__ */ new Uint32Array(80), xn = /* @__PURE__ */ new Uint32Array(80);
class q0 extends dl {
  constructor(t) {
    super(128, t, 16, !1);
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: s, Dh: a, Dl: c, Eh: l, El: d, Fh: u, Fl: f, Gh: p, Gl: h, Hh: y, Hl: w } = this;
    return [t, n, r, i, o, s, a, c, l, d, u, f, p, h, y, w];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c, l, d, u, f, p, h, y, w) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = s | 0, this.Dh = a | 0, this.Dl = c | 0, this.Eh = l | 0, this.El = d | 0, this.Fh = u | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = h | 0, this.Hh = y | 0, this.Hl = w | 0;
  }
  process(t, n) {
    for (let E = 0; E < 16; E++, n += 4)
      vn[E] = t.getUint32(n), xn[E] = t.getUint32(n += 4);
    for (let E = 16; E < 80; E++) {
      const O = vn[E - 15] | 0, B = xn[E - 15] | 0, L = Ar(O, B, 1) ^ Ar(O, B, 8) ^ Jd(O, B, 7), H = Sr(O, B, 1) ^ Sr(O, B, 8) ^ Qd(O, B, 7), R = vn[E - 2] | 0, T = xn[E - 2] | 0, N = Ar(R, T, 19) ^ fo(R, T, 61) ^ Jd(R, T, 6), z = Sr(R, T, 19) ^ po(R, T, 61) ^ Qd(R, T, 6), x = N0(H, z, xn[E - 7], xn[E - 16]), k = U0(x, L, N, vn[E - 7], vn[E - 16]);
      vn[E] = k | 0, xn[E] = x | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: l, Dl: d, Eh: u, El: f, Fh: p, Fl: h, Gh: y, Gl: w, Hh: m, Hl: g } = this;
    for (let E = 0; E < 80; E++) {
      const O = Ar(u, f, 14) ^ Ar(u, f, 18) ^ fo(u, f, 41), B = Sr(u, f, 14) ^ Sr(u, f, 18) ^ po(u, f, 41), L = u & p ^ ~u & y, H = f & h ^ ~f & w, R = D0(g, B, H, V0[E], xn[E]), T = z0(R, m, O, L, j0[E], vn[E]), N = R | 0, z = Ar(r, i, 28) ^ fo(r, i, 34) ^ fo(r, i, 39), x = Sr(r, i, 28) ^ po(r, i, 34) ^ po(r, i, 39), k = r & o ^ r & a ^ o & a, v = i & s ^ i & c ^ s & c;
      m = y | 0, g = w | 0, y = p | 0, w = h | 0, p = u | 0, h = f | 0, { h: u, l: f } = Wt(l | 0, d | 0, T | 0, N | 0), l = a | 0, d = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const b = L0(N, x, v);
      r = H0(b, T, z, k), i = b | 0;
    }
    ({ h: r, l: i } = Wt(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = Wt(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = Wt(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: l, l: d } = Wt(this.Dh | 0, this.Dl | 0, l | 0, d | 0), { h: u, l: f } = Wt(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: h } = Wt(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: y, l: w } = Wt(this.Gh | 0, this.Gl | 0, y | 0, w | 0), { h: m, l: g } = Wt(this.Hh | 0, this.Hl | 0, m | 0, g | 0), this.set(r, i, o, s, a, c, l, d, u, f, p, h, y, w, m, g);
  }
  roundClean() {
    Mt(vn, xn);
  }
  destroy() {
    this.destroyed = !0, Mt(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
class W0 extends q0 {
  Ah = He[0] | 0;
  Al = He[1] | 0;
  Bh = He[2] | 0;
  Bl = He[3] | 0;
  Ch = He[4] | 0;
  Cl = He[5] | 0;
  Dh = He[6] | 0;
  Dl = He[7] | 0;
  Eh = He[8] | 0;
  El = He[9] | 0;
  Fh = He[10] | 0;
  Fl = He[11] | 0;
  Gh = He[12] | 0;
  Gl = He[13] | 0;
  Hh = He[14] | 0;
  Hl = He[15] | 0;
  constructor() {
    super(64);
  }
}
const fe = /* @__PURE__ */ Js(
  () => new F0(),
  /* @__PURE__ */ Up(1)
), bc = /* @__PURE__ */ Js(
  () => new W0(),
  /* @__PURE__ */ Up(3)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ae = (e, t, n) => zt(e, t, n), Mp = Dt, Y = al, ut = (...e) => I0(...e), We = (e) => cl(e), ul = Lp, fl = (e) => ll(e), is = /* @__PURE__ */ BigInt(0), vc = /* @__PURE__ */ BigInt(1);
function Fn(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function pl(e) {
  if (typeof e == "bigint") {
    if (!Wo(e))
      throw new RangeError("positive bigint expected, got " + e);
  } else
    Mp(e);
  return e;
}
function os(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected number, got type=" + typeof e);
  }
  if (!Number.isSafeInteger(e)) {
    const n = t && `"${t}" `;
    throw new RangeError(n + "expected safe integer, got " + e);
  }
}
function ho(e) {
  const t = pl(e).toString(16);
  return t.length & 1 ? "0" + t : t;
}
function Kp(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  return e === "" ? is : BigInt("0x" + e);
}
function Xi(e) {
  return Kp(al(e));
}
function Wr(e) {
  return Kp(al(xc(zt(e)).reverse()));
}
function hl(e, t) {
  if (Dt(t), t === 0)
    throw new RangeError("zero length");
  e = pl(e);
  const n = e.toString(16);
  if (n.length > t * 2)
    throw new RangeError("number too large");
  return cl(n.padStart(t * 2, "0"));
}
function Fp(e, t) {
  return hl(e, t).reverse();
}
function G0(e, t) {
  if (e = ae(e), t = ae(t), e.length !== t.length)
    return !1;
  let n = 0;
  for (let r = 0; r < e.length; r++)
    n |= e[r] ^ t[r];
  return n === 0;
}
function xc(e) {
  return Uint8Array.from(ae(e));
}
function Z0(e) {
  if (typeof e != "string")
    throw new TypeError("ascii string expected, got " + typeof e);
  return Uint8Array.from(e, (t, n) => {
    const r = t.charCodeAt(0);
    if (t.length !== 1 || r > 127)
      throw new RangeError(`string contains non-ASCII character "${e[n]}" with code ${r} at position ${n}`);
    return r;
  });
}
const Wo = (e) => typeof e == "bigint" && is <= e;
function Y0(e, t, n) {
  return Wo(e) && Wo(t) && Wo(n) && t <= e && e < n;
}
function ss(e, t, n, r) {
  if (!Y0(t, n, r))
    throw new RangeError("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function wl(e) {
  if (e < is)
    throw new Error("expected non-negative bigint, got " + e);
  let t;
  for (t = 0; e > is; e >>= vc, t += 1)
    ;
  return t;
}
const yl = (e) => (vc << BigInt(e)) - vc;
function X0(e, t, n) {
  if (Dt(e, "hashLen"), Dt(t, "qByteLen"), typeof n != "function")
    throw new TypeError("hmacFn must be a function");
  const r = (w) => new Uint8Array(w), i = Uint8Array.of(), o = Uint8Array.of(0), s = Uint8Array.of(1), a = 1e3;
  let c = r(e), l = r(e), d = 0;
  const u = () => {
    c.fill(1), l.fill(0), d = 0;
  }, f = (...w) => n(l, ut(c, ...w)), p = (w = i) => {
    l = f(o, w), c = f(), w.length !== 0 && (l = f(s, w), c = f());
  }, h = () => {
    if (d++ >= a)
      throw new Error("drbg: tried max amount of iterations");
    let w = 0;
    const m = [];
    for (; w < t; ) {
      c = f();
      const g = c.slice();
      m.push(g), w += c.length;
    }
    return ut(...m);
  };
  return (w, m) => {
    u(), p(w);
    let g;
    for (; (g = m(h())) === void 0; )
      p();
    return u(), g;
  };
}
function ii(e, t = {}, n = {}) {
  if (Object.prototype.toString.call(e) !== "[object Object]")
    throw new TypeError("expected valid options object");
  function r(o, s, a) {
    if (!a && s !== "function" && !Object.hasOwn(e, o))
      throw new TypeError(`param "${o}" is invalid: expected own property`);
    const c = e[o];
    if (a && c === void 0)
      return;
    const l = typeof c;
    if (l !== s || c === null)
      throw new TypeError(`param "${o}" is invalid: expected ${s}, got ${l}`);
  }
  const i = (o, s) => Object.entries(o).forEach(([a, c]) => r(a, c, s));
  i(t, !1), i(n, !0);
}
const eu = () => {
  throw new Error("not implemented");
};
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Me = /* @__PURE__ */ BigInt(0), Ee = /* @__PURE__ */ BigInt(1), Qn = /* @__PURE__ */ BigInt(2), jp = /* @__PURE__ */ BigInt(3), Vp = /* @__PURE__ */ BigInt(4), qp = /* @__PURE__ */ BigInt(5), J0 = /* @__PURE__ */ BigInt(7), Wp = /* @__PURE__ */ BigInt(8), Q0 = /* @__PURE__ */ BigInt(9), Gp = /* @__PURE__ */ BigInt(16);
function Ie(e, t) {
  if (t <= Me)
    throw new Error("mod: expected positive modulus, got " + t);
  const n = e % t;
  return n >= Me ? n : t + n;
}
function ge(e, t, n) {
  if (t < Me)
    throw new Error("pow2: expected non-negative exponent, got " + t);
  let r = e;
  for (; t-- > Me; )
    r *= r, r %= n;
  return r;
}
function tu(e, t) {
  if (e === Me)
    throw new Error("invert: expected non-zero number");
  if (t <= Me)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = Ie(e, t), r = t, i = Me, o = Ee;
  for (; n !== Me; ) {
    const a = r / n, c = r - n * a, l = i - o * a;
    r = n, n = c, i = o, o = l;
  }
  if (r !== Ee)
    throw new Error("invert: does not exist");
  return Ie(i, t);
}
function gl(e, t, n) {
  const r = e;
  if (!r.eql(r.sqr(t), n))
    throw new Error("Cannot find square root");
}
function Zp(e, t) {
  const n = e, r = (n.ORDER + Ee) / Vp, i = n.pow(t, r);
  return gl(n, i, t), i;
}
function ev(e, t) {
  const n = e, r = (n.ORDER - qp) / Wp, i = n.mul(t, Qn), o = n.pow(i, r), s = n.mul(t, o), a = n.mul(n.mul(s, Qn), o), c = n.mul(s, n.sub(a, n.ONE));
  return gl(n, c, t), c;
}
function tv(e) {
  const t = Qs(e), n = Yp(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), s = (e + J0) / Gp;
  return ((a, c) => {
    const l = a;
    let d = l.pow(c, s), u = l.mul(d, r);
    const f = l.mul(d, i), p = l.mul(d, o), h = l.eql(l.sqr(u), c), y = l.eql(l.sqr(f), c);
    d = l.cmov(d, u, h), u = l.cmov(p, f, y);
    const w = l.eql(l.sqr(u), c), m = l.cmov(d, u, w);
    return gl(l, m, c), m;
  });
}
function Yp(e) {
  if (e < jp)
    throw new Error("sqrt is not defined for small field");
  let t = e - Ee, n = 0;
  for (; t % Qn === Me; )
    t /= Qn, n++;
  let r = Qn;
  const i = Qs(e);
  for (; nu(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return Zp;
  let o = i.pow(r, t);
  const s = (t + Ee) / Qn;
  return function(c, l) {
    const d = c;
    if (d.is0(l))
      return l;
    if (nu(d, l) !== 1)
      throw new Error("Cannot find square root");
    let u = n, f = d.mul(d.ONE, o), p = d.pow(l, t), h = d.pow(l, s);
    for (; !d.eql(p, d.ONE); ) {
      if (d.is0(p))
        return d.ZERO;
      let y = 1, w = d.sqr(p);
      for (; !d.eql(w, d.ONE); )
        if (y++, w = d.sqr(w), y === u)
          throw new Error("Cannot find square root");
      const m = Ee << BigInt(u - y - 1), g = d.pow(f, m);
      u = y, f = d.sqr(g), p = d.mul(p, f), h = d.mul(h, g);
    }
    return h;
  };
}
function nv(e) {
  return e % Vp === jp ? Zp : e % Wp === qp ? ev : e % Gp === Q0 ? tv(e) : Yp(e);
}
const Gn = (e, t) => (Ie(e, t) & Ee) === Ee, rv = [
  "create",
  "isValid",
  "is0",
  "neg",
  "inv",
  "sqrt",
  "sqr",
  "eql",
  "add",
  "sub",
  "mul",
  "pow",
  "div",
  "addN",
  "subN",
  "mulN",
  "sqrN"
];
function iv(e) {
  const t = {
    ORDER: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = rv.reduce((r, i) => (r[i] = "function", r), t);
  if (ii(e, n), os(e.BYTES, "BYTES"), os(e.BITS, "BITS"), e.BYTES < 1 || e.BITS < 1)
    throw new Error("invalid field: expected BYTES/BITS > 0");
  if (e.ORDER <= Ee)
    throw new Error("invalid field: expected ORDER > 1, got " + e.ORDER);
  return e;
}
function ov(e, t, n) {
  const r = e;
  if (n < Me)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === Me)
    return r.ONE;
  if (n === Ee)
    return t;
  let i = r.ONE, o = t;
  for (; n > Me; )
    n & Ee && (i = r.mul(i, o)), o = r.sqr(o), n >>= Ee;
  return i;
}
function Xp(e, t, n = !1) {
  const r = e, i = new Array(t.length).fill(n ? r.ZERO : void 0), o = t.reduce((a, c, l) => r.is0(c) ? a : (i[l] = a, r.mul(a, c)), r.ONE), s = r.inv(o);
  return t.reduceRight((a, c, l) => r.is0(c) ? a : (i[l] = r.mul(a, i[l]), r.mul(a, c)), s), i;
}
function nu(e, t) {
  const n = e, r = (n.ORDER - Ee) / Qn, i = n.pow(t, r), o = n.eql(i, n.ONE), s = n.eql(i, n.ZERO), a = n.eql(i, n.neg(n.ONE));
  if (!o && !s && !a)
    throw new Error("invalid Legendre symbol result");
  return o ? 1 : s ? 0 : -1;
}
function sv(e, t) {
  if (t !== void 0 && Mp(t), e <= Me)
    throw new Error("invalid n length: expected positive n, got " + e);
  if (t !== void 0 && t < 1)
    throw new Error("invalid n length: expected positive bit length, got " + t);
  const n = wl(e);
  if (t !== void 0 && t < n)
    throw new Error(`invalid n length: expected bit length (${n}) >= n.length (${t})`);
  const r = t !== void 0 ? t : n, i = Math.ceil(r / 8);
  return { nBitLength: r, nByteLength: i };
}
const ru = /* @__PURE__ */ new WeakMap();
class Jp {
  ORDER;
  BITS;
  BYTES;
  isLE;
  ZERO = Me;
  ONE = Ee;
  _lengths;
  _mod;
  constructor(t, n = {}) {
    if (t <= Ee)
      throw new Error("invalid field: expected ORDER > 1, got " + t);
    let r;
    this.isLE = !1, n != null && typeof n == "object" && (typeof n.BITS == "number" && (r = n.BITS), typeof n.sqrt == "function" && Object.defineProperty(this, "sqrt", { value: n.sqrt, enumerable: !0 }), typeof n.isLE == "boolean" && (this.isLE = n.isLE), n.allowedLengths && (this._lengths = Object.freeze(n.allowedLengths.slice())), typeof n.modFromBytes == "boolean" && (this._mod = n.modFromBytes));
    const { nBitLength: i, nByteLength: o } = sv(t, r);
    if (o > 2048)
      throw new Error("invalid field: expected ORDER of <= 2048 bytes");
    this.ORDER = t, this.BITS = i, this.BYTES = o, Object.freeze(this);
  }
  create(t) {
    return Ie(t, this.ORDER);
  }
  isValid(t) {
    if (typeof t != "bigint")
      throw new TypeError("invalid field element: expected bigint, got " + typeof t);
    return Me <= t && t < this.ORDER;
  }
  is0(t) {
    return t === Me;
  }
  // is valid and invertible
  isValidNot0(t) {
    return !this.is0(t) && this.isValid(t);
  }
  isOdd(t) {
    return (t & Ee) === Ee;
  }
  neg(t) {
    return Ie(-t, this.ORDER);
  }
  eql(t, n) {
    return t === n;
  }
  sqr(t) {
    return Ie(t * t, this.ORDER);
  }
  add(t, n) {
    return Ie(t + n, this.ORDER);
  }
  sub(t, n) {
    return Ie(t - n, this.ORDER);
  }
  mul(t, n) {
    return Ie(t * n, this.ORDER);
  }
  pow(t, n) {
    return ov(this, t, n);
  }
  div(t, n) {
    return Ie(t * tu(n, this.ORDER), this.ORDER);
  }
  // Same as above, but doesn't normalize
  sqrN(t) {
    return t * t;
  }
  addN(t, n) {
    return t + n;
  }
  subN(t, n) {
    return t - n;
  }
  mulN(t, n) {
    return t * n;
  }
  inv(t) {
    return tu(t, this.ORDER);
  }
  sqrt(t) {
    let n = ru.get(this);
    return n || ru.set(this, n = nv(this.ORDER)), n(this, t);
  }
  toBytes(t) {
    return this.isLE ? Fp(t, this.BYTES) : hl(t, this.BYTES);
  }
  fromBytes(t, n = !1) {
    ae(t);
    const { _lengths: r, BYTES: i, isLE: o, ORDER: s, _mod: a } = this;
    if (r) {
      if (t.length < 1 || !r.includes(t.length) || t.length > i)
        throw new Error("Field.fromBytes: expected " + r + " bytes, got " + t.length);
      const l = new Uint8Array(i);
      l.set(t, o ? 0 : l.length - t.length), t = l;
    }
    if (t.length !== i)
      throw new Error("Field.fromBytes: expected " + i + " bytes, got " + t.length);
    let c = o ? Wr(t) : Xi(t);
    if (a && (c = Ie(c, s)), !n && !this.isValid(c))
      throw new Error("invalid field element: outside of range 0..ORDER");
    return c;
  }
  // TODO: we don't need it here, move out to separate fn
  invertBatch(t) {
    return Xp(this, t);
  }
  // We can't move this out because Fp6, Fp12 implement it
  // and it's unclear what to return in there.
  cmov(t, n, r) {
    return Fn(r, "condition"), r ? n : t;
  }
}
Object.freeze(Jp.prototype);
function Qs(e, t = {}) {
  return new Jp(e, t);
}
function Qp(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  if (e <= Ee)
    throw new Error("field order must be greater than 1");
  const t = wl(e - Ee);
  return Math.ceil(t / 8);
}
function eh(e) {
  const t = Qp(e);
  return t + Math.ceil(t / 2);
}
function th(e, t, n = !1) {
  ae(e);
  const r = e.length, i = Qp(t), o = Math.max(eh(t), 16);
  if (r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const s = n ? Wr(e) : Xi(e), a = Ie(s, t - Ee) + Ee;
  return n ? Fp(a, i) : hl(a, i);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Gr = /* @__PURE__ */ BigInt(0), er = /* @__PURE__ */ BigInt(1);
function as(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function Pi(e, t) {
  const n = Xp(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function nh(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function Ca(e, t) {
  nh(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = yl(e), s = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: s };
}
function iu(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: s } = n;
  let a = Number(e & i), c = e >> s;
  a > r && (a -= o, c += er);
  const l = t * r, d = l + Math.abs(a) - 1, u = a === 0, f = a < 0, p = t % 2 !== 0;
  return { nextN: c, offset: d, isZero: u, isNeg: f, isNegF: p, offsetF: l };
}
const Ra = /* @__PURE__ */ new WeakMap(), rh = /* @__PURE__ */ new WeakMap();
function La(e) {
  return rh.get(e) || 1;
}
function ou(e) {
  if (e !== Gr)
    throw new Error("invalid wNAF");
}
let ih = class {
  BASE;
  ZERO;
  Fn;
  bits;
  // Parametrized with a given Point class (not individual point)
  constructor(t, n) {
    this.BASE = t.BASE, this.ZERO = t.ZERO, this.Fn = t.Fn, this.bits = n;
  }
  // non-const time multiplication ladder
  _unsafeLadder(t, n, r = this.ZERO) {
    let i = t;
    for (; n > Gr; )
      n & er && (r = r.add(i)), i = i.double(), n >>= er;
    return r;
  }
  /**
   * Creates a wNAF precomputation window. Used for caching.
   * Default window size is set by `utils.precompute()` and is equal to 8.
   * Number of precomputed points depends on the curve size:
   * 2^(𝑊−1) * (Math.ceil(𝑛 / 𝑊) + 1), where:
   * - 𝑊 is the window size
   * - 𝑛 is the bitlength of the curve order.
   * For a 256-bit curve and window size 8, the number of precomputed points is 128 * 33 = 4224.
   * @param point - Point instance
   * @param W - window size
   * @returns precomputed point tables flattened to a single array
   */
  precomputeWindow(t, n) {
    const { windows: r, windowSize: i } = Ca(n, this.bits), o = [];
    let s = t, a = s;
    for (let c = 0; c < r; c++) {
      a = s, o.push(a);
      for (let l = 1; l < i; l++)
        a = a.add(s), o.push(a);
      s = a.double();
    }
    return o;
  }
  /**
   * Implements ec multiplication using precomputed tables and w-ary non-adjacent form.
   * More compact implementation:
   * https://github.com/paulmillr/noble-secp256k1/blob/47cb1669b6e506ad66b35fe7d76132ae97465da2/index.ts#L502-L541
   * @returns real and fake (for const-time) points
   */
  wNAF(t, n, r) {
    if (!this.Fn.isValid(r))
      throw new Error("invalid scalar");
    let i = this.ZERO, o = this.BASE;
    const s = Ca(t, this.bits);
    for (let a = 0; a < s.windows; a++) {
      const { nextN: c, offset: l, isZero: d, isNeg: u, isNegF: f, offsetF: p } = iu(r, a, s);
      r = c, d ? o = o.add(as(f, n[p])) : i = i.add(as(u, n[l]));
    }
    return ou(r), { p: i, f: o };
  }
  /**
   * Implements unsafe EC multiplication using precomputed tables
   * and w-ary non-adjacent form.
   * @param acc - accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = Ca(t, this.bits);
    for (let s = 0; s < o.windows && r !== Gr; s++) {
      const { nextN: a, offset: c, isZero: l, isNeg: d } = iu(r, s, o);
      if (r = a, !l) {
        const u = n[c];
        i = i.add(d ? u.negate() : u);
      }
    }
    return ou(r), i;
  }
  getPrecomputes(t, n, r) {
    let i = Ra.get(n);
    return i || (i = this.precomputeWindow(n, t), t !== 1 && (typeof r == "function" && (i = r(i)), Ra.set(n, i))), i;
  }
  cached(t, n, r) {
    const i = La(t);
    return this.wNAF(i, this.getPrecomputes(i, t, r), n);
  }
  unsafe(t, n, r, i) {
    const o = La(t);
    return o === 1 ? this._unsafeLadder(t, n, i) : this.wNAFUnsafe(o, this.getPrecomputes(o, t, r), n, i);
  }
  // We calculate precomputes for elliptic curve point multiplication
  // using windowed method. This specifies window size and
  // stores precomputed values. Usually only base point would be precomputed.
  createCache(t, n) {
    nh(n, this.bits), rh.set(t, n), Ra.delete(t);
  }
  hasCache(t) {
    return La(t) !== 1;
  }
};
function av(e, t, n, r) {
  let i = t, o = e.ZERO, s = e.ZERO;
  for (; n > Gr || r > Gr; )
    n & er && (o = o.add(i)), r & er && (s = s.add(i)), i = i.double(), n >>= er, r >>= er;
  return { p1: o, p2: s };
}
function su(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return iv(t), t;
  } else
    return Qs(e, { isLE: n });
}
function oh(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const l = t[c];
    if (!(typeof l == "bigint" && l > Gr))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = su(t.p, n.Fp, r), o = su(t.n, n.Fn, r), a = ["Gx", "Gy", "a", e === "weierstrass" ? "b" : "d"];
  for (const c of a)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
function ml(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const kn = /* @__PURE__ */ BigInt(0), Oe = /* @__PURE__ */ BigInt(1), Ha = /* @__PURE__ */ BigInt(2), cv = /* @__PURE__ */ BigInt(8);
function lv(e, t, n, r) {
  const i = e.sqr(n), o = e.sqr(r), s = e.add(e.mul(t.a, i), o), a = e.add(e.ONE, e.mul(t.d, e.mul(i, o)));
  return e.eql(s, a);
}
function dv(e, t = {}) {
  const n = t, r = oh("edwards", e, n, n.FpFnLE), { Fp: i, Fn: o } = r;
  let s = r.CURVE;
  const { h: a } = s;
  ii(n, {}, { uvRatio: "function" });
  const c = Ha << BigInt(o.BYTES * 8) - Oe, l = (y) => i.create(y), d = n.uvRatio === void 0 ? (y, w) => {
    try {
      return { isValid: !0, value: i.sqrt(i.div(y, w)) };
    } catch {
      return { isValid: !1, value: kn };
    }
  } : n.uvRatio;
  if (!lv(i, s, s.Gx, s.Gy))
    throw new Error("bad curve params: generator point");
  function u(y, w, m = !1) {
    const g = m ? Oe : kn;
    return ss("coordinate " + y, w, g, c), w;
  }
  function f(y) {
    if (!(y instanceof p))
      throw new Error("EdwardsPoint expected");
  }
  class p {
    // base / generator point
    static BASE = new p(s.Gx, s.Gy, Oe, l(s.Gx * s.Gy));
    // zero / infinity / identity point
    static ZERO = new p(kn, Oe, Oe, kn);
    // 0, 1, 1, 0
    // math field
    static Fp = i;
    // scalar field
    static Fn = o;
    X;
    Y;
    Z;
    T;
    constructor(w, m, g, E) {
      this.X = u("x", w), this.Y = u("y", m), this.Z = u("z", g, !0), this.T = u("t", E), Object.freeze(this);
    }
    static CURVE() {
      return s;
    }
    /**
     * Create one extended Edwards point from affine coordinates.
     * Does NOT validate that the point is on-curve or torsion-free.
     * Use `.assertValidity()` on adversarial inputs.
     */
    static fromAffine(w) {
      if (w instanceof p)
        throw new Error("extended point not allowed");
      const { x: m, y: g } = w || {};
      return u("x", m), u("y", g), new p(m, g, Oe, l(m * g));
    }
    // Uses algo from RFC8032 5.1.3.
    static fromBytes(w, m = !1) {
      const g = i.BYTES, { a: E, d: O } = s;
      w = xc(ae(w, g, "point")), Fn(m, "zip215");
      const B = xc(w), L = w[g - 1];
      B[g - 1] = L & -129;
      const H = Wr(B), R = m ? c : i.ORDER;
      ss("point.y", H, kn, R);
      const T = l(H * H), N = l(T - Oe), z = l(O * T - E);
      let { isValid: x, value: k } = d(N, z);
      if (!x)
        throw new Error("bad point: invalid y coordinate");
      const v = (k & Oe) === Oe, b = (L & 128) !== 0;
      if (!m && k === kn && b)
        throw new Error("bad point: x=0 and x_0=1");
      return b !== v && (k = l(-k)), p.fromAffine({ x: k, y: H });
    }
    static fromHex(w, m = !1) {
      return p.fromBytes(We(w), m);
    }
    get x() {
      return this.toAffine().x;
    }
    get y() {
      return this.toAffine().y;
    }
    precompute(w = 8, m = !0) {
      return h.createCache(this, w), m || this.multiply(Ha), this;
    }
    // Useful in fromAffine() - not for fromBytes(), which always created valid points.
    assertValidity() {
      const w = this, { a: m, d: g } = s;
      if (w.is0())
        throw new Error("bad point: ZERO");
      const { X: E, Y: O, Z: B, T: L } = w, H = l(E * E), R = l(O * O), T = l(B * B), N = l(T * T), z = l(H * m), x = l(T * l(z + R)), k = l(N + l(g * l(H * R)));
      if (x !== k)
        throw new Error("bad point: equation left != right (1)");
      const v = l(E * O), b = l(B * L);
      if (v !== b)
        throw new Error("bad point: equation left != right (2)");
    }
    // Compare one point to another.
    equals(w) {
      f(w);
      const { X: m, Y: g, Z: E } = this, { X: O, Y: B, Z: L } = w, H = l(m * L), R = l(O * E), T = l(g * L), N = l(B * E);
      return H === R && T === N;
    }
    is0() {
      return this.equals(p.ZERO);
    }
    negate() {
      return new p(l(-this.X), this.Y, this.Z, l(-this.T));
    }
    // Fast algo for doubling Extended Point.
    // https://hyperelliptic.org/EFD/g1p/auto-twisted-extended.html#doubling-dbl-2008-hwcd
    // Cost: 4M + 4S + 1*a + 6add + 1*2.
    double() {
      const { a: w } = s, { X: m, Y: g, Z: E } = this, O = l(m * m), B = l(g * g), L = l(Ha * l(E * E)), H = l(w * O), R = m + g, T = l(l(R * R) - O - B), N = H + B, z = N - L, x = H - B, k = l(T * z), v = l(N * x), b = l(T * x), _ = l(z * N);
      return new p(k, v, _, b);
    }
    // Fast algo for adding 2 Extended Points.
    // https://hyperelliptic.org/EFD/g1p/auto-twisted-extended.html#addition-add-2008-hwcd
    // Cost: 9M + 1*a + 1*d + 7add.
    add(w) {
      f(w);
      const { a: m, d: g } = s, { X: E, Y: O, Z: B, T: L } = this, { X: H, Y: R, Z: T, T: N } = w, z = l(E * H), x = l(O * R), k = l(L * g * N), v = l(B * T), b = l((E + O) * (H + R) - z - x), _ = v - k, P = v + k, A = l(x - m * z), I = l(b * _), $ = l(P * A), C = l(b * A), U = l(_ * P);
      return new p(I, $, U, C);
    }
    subtract(w) {
      return f(w), this.add(w.negate());
    }
    // Constant-time multiplication.
    multiply(w) {
      if (!o.isValidNot0(w))
        throw new RangeError("invalid scalar: expected 1 <= sc < curve.n");
      const { p: m, f: g } = h.cached(this, w, (E) => Pi(p, E));
      return Pi(p, [m, g])[0];
    }
    // Non-constant-time multiplication. Uses double-and-add algorithm.
    // It's faster, but should only be used when you don't care about
    // an exposed private key e.g. sig verification.
    // Keeps the same subgroup-scalar contract: 0 is allowed for public-scalar callers, but
    // n and larger values are rejected instead of being reduced mod n to the identity point.
    multiplyUnsafe(w) {
      if (!o.isValid(w))
        throw new RangeError("invalid scalar: expected 0 <= sc < curve.n");
      return w === kn ? p.ZERO : this.is0() || w === Oe ? this : h.unsafe(this, w, (m) => Pi(p, m));
    }
    // Checks if point is of small order.
    // If you add something to small order point, you will have "dirty"
    // point with torsion component.
    // Clears cofactor and checks if the result is 0.
    isSmallOrder() {
      return this.clearCofactor().is0();
    }
    // Multiplies point by curve order and checks if the result is 0.
    // Returns `false` is the point is dirty.
    isTorsionFree() {
      return h.unsafe(this, s.n).is0();
    }
    // Converts Extended point to default (x, y) coordinates.
    // Can accept precomputed Z^-1 - for example, from invertBatch.
    toAffine(w) {
      const m = this;
      let g = w;
      const { X: E, Y: O, Z: B } = m, L = m.is0();
      g == null && (g = L ? cv : i.inv(B));
      const H = l(E * g), R = l(O * g), T = i.mul(B, g);
      if (L)
        return { x: kn, y: Oe };
      if (T !== Oe)
        throw new Error("invZ was invalid");
      return { x: H, y: R };
    }
    clearCofactor() {
      return a === Oe ? this : this.multiplyUnsafe(a);
    }
    toBytes() {
      const { x: w, y: m } = this.toAffine(), g = i.toBytes(m);
      return g[g.length - 1] |= w & Oe ? 128 : 0, g;
    }
    toHex() {
      return Y(this.toBytes());
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const h = new ih(p, o.BITS);
  return o.BITS >= 8 && p.BASE.precompute(8), Object.freeze(p.prototype), Object.freeze(p), p;
}
class uv {
  static BASE;
  static ZERO;
  static Fp;
  static Fn;
  ep;
  /**
   * Wrap one internal Edwards representative directly.
   * This is not a canonical encoding boundary: alternate Edwards
   * representatives may still describe the same abstract wrapper element.
   */
  constructor(t) {
    this.ep = t;
  }
  // Static methods that must be implemented by subclasses
  static fromBytes(t) {
    eu();
  }
  static fromHex(t) {
    eu();
  }
  get x() {
    return this.toAffine().x;
  }
  get y() {
    return this.toAffine().y;
  }
  // Common implementations
  clearCofactor() {
    return this;
  }
  assertValidity() {
    this.ep.assertValidity();
  }
  /**
   * Return affine coordinates of the current internal Edwards representative.
   * This is a convenience helper, not a canonical Ristretto/Decaf encoding.
   * Equal abstract elements may expose different `x` / `y`; use
   * `toBytes()` / `fromBytes()` for canonical roundtrips.
   */
  toAffine(t) {
    return this.ep.toAffine(t);
  }
  toHex() {
    return Y(this.toBytes());
  }
  toString() {
    return this.toHex();
  }
  isTorsionFree() {
    return !0;
  }
  isSmallOrder() {
    return !1;
  }
  add(t) {
    return this.assertSame(t), this.init(this.ep.add(t.ep));
  }
  subtract(t) {
    return this.assertSame(t), this.init(this.ep.subtract(t.ep));
  }
  multiply(t) {
    return this.init(this.ep.multiply(t));
  }
  multiplyUnsafe(t) {
    return this.init(this.ep.multiplyUnsafe(t));
  }
  double() {
    return this.init(this.ep.double());
  }
  negate() {
    return this.init(this.ep.negate());
  }
  precompute(t, n) {
    return this.ep.precompute(t, n), this;
  }
}
function fv(e, t, n = {}) {
  if (typeof t != "function")
    throw new Error('"hash" function param is required');
  const r = t, i = n;
  ii(i, {}, {
    adjustScalarBytes: "function",
    randomBytes: "function",
    domain: "function",
    prehash: "function",
    zip215: "boolean",
    mapToCurve: "function"
  });
  const { prehash: o } = i, { BASE: s, Fp: a, Fn: c } = e, l = r.outputLen, d = 2 * a.BYTES;
  if (l !== void 0 && (os(l, "hash.outputLen"), l !== d))
    throw new Error(`hash.outputLen must be ${d}, got ${l}`);
  const u = i.randomBytes === void 0 ? fl : i.randomBytes, f = i.adjustScalarBytes === void 0 ? (x) => x : i.adjustScalarBytes, p = i.domain === void 0 ? (x, k, v) => {
    if (Fn(v, "phflag"), k.length || v)
      throw new Error("Contexts/pre-hash are not supported");
    return x;
  } : i.domain;
  function h(x) {
    return c.create(Wr(x));
  }
  function y(x) {
    const k = H.secretKey;
    ae(x, H.secretKey, "secretKey");
    const v = ae(r(x), 2 * k, "hashedSecretKey"), b = f(v.slice(0, k)), _ = v.slice(k, 2 * k), P = h(b);
    return { head: b, prefix: _, scalar: P };
  }
  function w(x) {
    const { head: k, prefix: v, scalar: b } = y(x), _ = s.multiply(b), P = _.toBytes();
    return { head: k, prefix: v, scalar: b, point: _, pointBytes: P };
  }
  function m(x) {
    return w(x).pointBytes;
  }
  function g(x = Uint8Array.of(), ...k) {
    const v = ut(...k);
    return h(r(p(v, ae(x, void 0, "context"), !!o)));
  }
  function E(x, k, v = {}) {
    x = ae(x, void 0, "message"), o && (x = o(x));
    const { prefix: b, scalar: _, pointBytes: P } = w(k), A = g(v.context, b, x), I = s.multiply(A).toBytes(), $ = g(v.context, I, P, x), C = c.create(A + $ * _);
    if (!c.isValid(C))
      throw new Error("sign failed: invalid s");
    const U = ut(I, c.toBytes(C));
    return ae(U, H.signature, "result");
  }
  const O = {
    zip215: i.zip215
  };
  function B(x, k, v, b = O) {
    const { context: _ } = b, P = b.zip215 === void 0 ? !!O.zip215 : b.zip215, A = H.signature;
    x = ae(x, A, "signature"), k = ae(k, void 0, "message"), v = ae(v, H.publicKey, "publicKey"), P !== void 0 && Fn(P, "zip215"), o && (k = o(k));
    const I = A / 2, $ = x.subarray(0, I), C = Wr(x.subarray(I, A));
    let U, F, D;
    try {
      U = e.fromBytes(v, P), F = e.fromBytes($, P), D = s.multiplyUnsafe(C);
    } catch {
      return !1;
    }
    if (!P && U.isSmallOrder())
      return !1;
    const K = g(_, $, v, k);
    return F.add(U.multiplyUnsafe(K)).subtract(D).clearCofactor().is0();
  }
  const L = a.BYTES, H = {
    secretKey: L,
    publicKey: L,
    signature: 2 * L,
    seed: L
  };
  function R(x) {
    return x = x === void 0 ? u(H.seed) : x, ae(x, H.seed, "seed");
  }
  function T(x) {
    return ul(x) && x.length === H.secretKey;
  }
  function N(x, k) {
    try {
      return !!e.fromBytes(x, k === void 0 ? O.zip215 : k);
    } catch {
      return !1;
    }
  }
  const z = {
    getExtendedPublicKey: w,
    randomSecretKey: R,
    isValidSecretKey: T,
    isValidPublicKey: N,
    /**
     * Converts ed public key to x public key. Uses formula:
     * - ed25519:
     *   - `(u, v) = ((1+y)/(1-y), sqrt(-486664)*u/x)`
     *   - `(x, y) = (sqrt(-486664)*u/v, (u-1)/(u+1))`
     * - ed448:
     *   - `(u, v) = ((y-1)/(y+1), sqrt(156324)*u/x)`
     *   - `(x, y) = (sqrt(156324)*u/v, (1+u)/(1-u))`
     */
    toMontgomery(x) {
      const { y: k } = e.fromBytes(x), v = H.publicKey, b = v === 32;
      if (!b && v !== 57)
        throw new Error("only defined for 25519 and 448");
      const _ = b ? a.div(Oe + k, Oe - k) : a.div(k - Oe, k + Oe);
      return a.toBytes(_);
    },
    toMontgomerySecret(x) {
      const k = H.secretKey;
      ae(x, k);
      const v = r(x.subarray(0, k));
      return f(v).subarray(0, k);
    }
  };
  return Object.freeze(H), Object.freeze(z), Object.freeze({
    keygen: ml(R, m),
    getPublicKey: m,
    sign: E,
    verify: B,
    utils: z,
    Point: e,
    lengths: H
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const pv = /* @__PURE__ */ BigInt(0), $i = /* @__PURE__ */ BigInt(1), au = /* @__PURE__ */ BigInt(2), hv = /* @__PURE__ */ BigInt(5), wv = /* @__PURE__ */ BigInt(8), Ri = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffed"), sh = {
  p: Ri,
  n: BigInt("0x1000000000000000000000000000000014def9dea2f79cd65812631a5cf5d3ed"),
  h: wv,
  a: BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffec"),
  d: BigInt("0x52036cee2b6ffe738cc740797779e89800700a4d4141d8ab75eb4dca135978a3"),
  Gx: BigInt("0x216936d3cd6e53fec0a4e231fdd6dc5c692cc7609525a7b2c9562d608f25d51a"),
  Gy: BigInt("0x6666666666666666666666666666666666666666666666666666666666666658")
};
function yv(e) {
  const t = BigInt(10), n = BigInt(20), r = BigInt(40), i = BigInt(80), o = Ri, a = e * e % o * e % o, c = ge(a, au, o) * a % o, l = ge(c, $i, o) * e % o, d = ge(l, hv, o) * l % o, u = ge(d, t, o) * d % o, f = ge(u, n, o) * u % o, p = ge(f, r, o) * f % o, h = ge(p, i, o) * p % o, y = ge(h, i, o) * p % o, w = ge(y, t, o) * d % o;
  return { pow_p_5_8: ge(w, au, o) * e % o, b2: a };
}
function gv(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const kc = /* @__PURE__ */ BigInt("19681161376707505956807079304988542015446066515923890162744021073123829784752");
function ah(e, t) {
  const n = Ri, r = Ie(t * t * t, n), i = Ie(r * r * t, n), o = yv(e * i).pow_p_5_8;
  let s = Ie(e * r * o, n);
  const a = Ie(t * s * s, n), c = s, l = Ie(s * kc, n), d = a === e, u = a === Ie(-e, n), f = a === Ie(-e * kc, n);
  return d && (s = c), (u || f) && (s = l), Gn(s, n) && (s = Ie(-s, n)), { isValid: d || u, value: s };
}
const tr = /* @__PURE__ */ dv(sh, { uvRatio: ah }), Zn = tr.Fp, mv = tr.Fn;
function bv(e) {
  return fv(tr, bc, Object.assign({ adjustScalarBytes: gv, zip215: !0 }, e));
}
const kt = /* @__PURE__ */ bv({}), cu = kc, vv = /* @__PURE__ */ BigInt("54469307008909316920995813868745141605393597292927456921205312896311721017578"), lu = (e) => ah($i, e), xv = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"), kv = (e) => Zn.create(Wr(e) & xv);
class Qe extends uv {
  // Do NOT change syntax: the following gymnastics is done,
  // because typescript strips comments, which makes bundlers disable tree-shaking.
  // prettier-ignore
  static BASE = new Qe(tr.BASE);
  // prettier-ignore
  static ZERO = new Qe(tr.ZERO);
  // prettier-ignore
  static Fp = Zn;
  // prettier-ignore
  static Fn = mv;
  constructor(t) {
    super(t);
  }
  /**
   * Create one Ristretto255 point from affine Edwards coordinates.
   * This wraps the internal Edwards representative directly and is not a
   * canonical ristretto255 decoding path.
   * Use `toBytes()` / `fromBytes()` if canonical ristretto255 bytes matter.
   */
  static fromAffine(t) {
    return new Qe(tr.fromAffine(t));
  }
  assertSame(t) {
    if (!(t instanceof Qe))
      throw new Error("RistrettoPoint expected");
  }
  init(t) {
    return new Qe(t);
  }
  static fromBytes(t) {
    zt(t, 32);
    const { a: n, d: r } = sh, i = Ri, o = (O) => Zn.create(O), s = kv(t);
    if (!G0(Zn.toBytes(s), t) || Gn(s, i))
      throw new Error("invalid ristretto255 encoding 1");
    const a = o(s * s), c = o($i + n * a), l = o($i - n * a), d = o(c * c), u = o(l * l), f = o(n * r * d - u), { isValid: p, value: h } = lu(o(f * u)), y = o(h * l), w = o(h * y * f);
    let m = o((s + s) * y);
    Gn(m, i) && (m = o(-m));
    const g = o(c * w), E = o(m * g);
    if (!p || Gn(E, i) || g === pv)
      throw new Error("invalid ristretto255 encoding 2");
    return new Qe(new tr(m, g, $i, E));
  }
  /**
   * Converts ristretto-encoded string to ristretto point.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-decode).
   * @param hex - Ristretto-encoded 32 bytes. Not every 32-byte string is valid ristretto encoding
   */
  static fromHex(t) {
    return Qe.fromBytes(cl(t));
  }
  /**
   * Encodes ristretto point to Uint8Array.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-encode).
   */
  toBytes() {
    let { X: t, Y: n, Z: r, T: i } = this.ep;
    const o = Ri, s = (w) => Zn.create(w), a = s(s(r + n) * s(r - n)), c = s(t * n), l = s(c * c), { value: d } = lu(s(a * l)), u = s(d * a), f = s(d * c), p = s(u * f * i);
    let h;
    if (Gn(i * p, o)) {
      let w = s(n * cu), m = s(t * cu);
      t = w, n = m, h = s(u * vv);
    } else
      h = f;
    Gn(t * p, o) && (n = s(-n));
    let y = s((r - n) * h);
    return Gn(y, o) && (y = s(-y)), Zn.toBytes(y);
  }
  /**
   * Compares two Ristretto points.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-equals).
   */
  equals(t) {
    this.assertSame(t);
    const { X: n, Y: r } = this.ep, { X: i, Y: o } = t.ep, s = (l) => Zn.create(l), a = s(n * o) === s(r * i), c = s(r * o) === s(n * i);
    return a || c;
  }
  is0() {
    return this.equals(Qe.ZERO);
  }
}
Object.freeze(Qe.BASE);
Object.freeze(Qe.ZERO);
Object.freeze(Qe.prototype);
Object.freeze(Qe);
class du {
  oHash;
  iHash;
  blockLen;
  outputLen;
  canXOF = !1;
  finished = !1;
  destroyed = !1;
  constructor(t, n) {
    if (Hp(t), zt(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), Mt(i);
  }
  update(t) {
    return qr(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    qr(this), sl(t, this), this.finished = !0;
    const n = t.subarray(0, this.outputLen);
    this.iHash.digestInto(n), this.oHash.update(n), this.oHash.digestInto(n), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.oHash.outputLen);
    return this.digestInto(t), t;
  }
  _cloneInto(t) {
    t ||= Object.create(Object.getPrototypeOf(this), {});
    const { oHash: n, iHash: r, finished: i, destroyed: o, blockLen: s, outputLen: a } = this;
    return t = t, t.finished = i, t.destroyed = o, t.blockLen = s, t.outputLen = a, t.oHash = n._cloneInto(t.oHash), t.iHash = r._cloneInto(t.iHash), t;
  }
  clone() {
    return this._cloneInto();
  }
  destroy() {
    this.destroyed = !0, this.oHash.destroy(), this.iHash.destroy();
  }
}
const Ec = /* @__PURE__ */ (() => {
  const e = ((t, n, r) => new du(t, n).update(r).digest());
  return e.create = (t, n) => new du(t, n), e;
})();
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const uu = (e, t) => (e + (e >= 0 ? t : -t) / ch) / t;
function Ev(e, t, n) {
  ss("scalar", e, Rt, n);
  const [[r, i], [o, s]] = t, a = uu(s * e, n), c = uu(-i * e, n);
  let l = e - a * r - c * o, d = -a * i - c * s;
  const u = l < Rt, f = d < Rt;
  u && (l = -l), f && (d = -d);
  const p = yl(Math.ceil(wl(n) / 2)) + Un;
  if (l < Rt || l >= p || d < Rt || d >= p)
    throw new Error("splitScalar (endomorphism): failed for k");
  return { k1neg: u, k1: l, k2neg: f, k2: d };
}
function Ac(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function Na(e, t) {
  ii(e);
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return Fn(n.lowS, "lowS"), Fn(n.prehash, "prehash"), n.format !== void 0 && Ac(n.format), n;
}
let Av = class extends Error {
  constructor(t = "") {
    super(t);
  }
};
const mt = {
  // asn.1 DER encoding utils
  Err: Av,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = mt;
      if (os(e, "tag"), e < 0 || e > 255)
        throw new n("tlv.encode: wrong tag");
      if (typeof t != "string")
        throw new TypeError('"data" expected string, got type=' + typeof t);
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = ho(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? ho(i.length / 2 | 128) : "";
      return ho(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = mt;
      t = ae(t, void 0, "DER data");
      let r = 0;
      if (e < 0 || e > 255)
        throw new n("tlv.encode: wrong tag");
      if (t.length < 2 || t[r++] !== e)
        throw new n("tlv.decode: wrong tlv");
      const i = t[r++], o = !!(i & 128);
      let s = 0;
      if (!o)
        s = i;
      else {
        const c = i & 127;
        if (!c)
          throw new n("tlv.decode(long): indefinite length not supported");
        if (c > 4)
          throw new n("tlv.decode(long): byte length is too big");
        const l = t.subarray(r, r + c);
        if (l.length !== c)
          throw new n("tlv.decode: length bytes not complete");
        if (l[0] === 0)
          throw new n("tlv.decode(long): zero leftmost byte");
        for (const d of l)
          s = s << 8 | d;
        if (r += c, s < 128)
          throw new n("tlv.decode(long): not minimal encoding");
      }
      const a = t.subarray(r, r + s);
      if (a.length !== s)
        throw new n("tlv.decode: wrong value length");
      return { v: a, l: t.subarray(r + s) };
    }
  },
  // https://crypto.stackexchange.com/a/57734 Leftmost bit of first byte is 'negative' flag,
  // since we always use positive integers here. It must always be empty:
  // - add zero byte if exists
  // - if next byte doesn't have a flag, leading zero is not allowed (minimal encoding)
  _int: {
    encode(e) {
      const { Err: t } = mt;
      if (pl(e), e < Rt)
        throw new t("integer: negative integers are not allowed");
      let n = ho(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = mt;
      if (e.length < 1)
        throw new t("invalid signature integer: empty");
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e.length > 1 && e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return Xi(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = mt, i = ae(e, void 0, "signature"), { v: o, l: s } = r.decode(48, i);
    if (s.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: a, l: c } = r.decode(2, o), { v: l, l: d } = r.decode(2, c);
    if (d.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(a), s: n.decode(l) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = mt, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
};
Object.freeze(mt._tlv);
Object.freeze(mt._int);
Object.freeze(mt);
const Rt = /* @__PURE__ */ BigInt(0), Un = /* @__PURE__ */ BigInt(1), ch = /* @__PURE__ */ BigInt(2), wo = /* @__PURE__ */ BigInt(3), Sv = /* @__PURE__ */ BigInt(4);
function _v(e, t = {}) {
  const n = oh("weierstrass", e, t), r = n.Fp, i = n.Fn;
  let o = n.CURVE;
  const { h: s, n: a } = o;
  ii(t, {}, {
    allowInfinityPoint: "boolean",
    clearCofactor: "function",
    isTorsionFree: "function",
    fromBytes: "function",
    toBytes: "function",
    endo: "object"
  });
  const { endo: c, allowInfinityPoint: l } = t;
  if (c && (!r.is0(o.a) || typeof c.beta != "bigint" || !Array.isArray(c.basises)))
    throw new Error('invalid endo: expected "beta": bigint and "basises": array');
  const d = dh(r, i);
  function u() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function f(z, x, k) {
    if (l && x.is0())
      return Uint8Array.of(0);
    const { x: v, y: b } = x.toAffine(), _ = r.toBytes(v);
    if (Fn(k, "isCompressed"), k) {
      u();
      const P = !r.isOdd(b);
      return ut(lh(P), _);
    } else
      return ut(Uint8Array.of(4), _, r.toBytes(b));
  }
  function p(z) {
    ae(z, void 0, "Point");
    const { publicKey: x, publicKeyUncompressed: k } = d, v = z.length, b = z[0], _ = z.subarray(1);
    if (l && v === 1 && b === 0)
      return { x: r.ZERO, y: r.ZERO };
    if (v === x && (b === 2 || b === 3)) {
      const P = r.fromBytes(_);
      if (!r.isValid(P))
        throw new Error("bad point: is not on curve, wrong x");
      const A = w(P);
      let I;
      try {
        I = r.sqrt(A);
      } catch (U) {
        const F = U instanceof Error ? ": " + U.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + F);
      }
      u();
      const $ = r.isOdd(I);
      return (b & 1) === 1 !== $ && (I = r.neg(I)), { x: P, y: I };
    } else if (v === k && b === 4) {
      const P = r.BYTES, A = r.fromBytes(_.subarray(0, P)), I = r.fromBytes(_.subarray(P, P * 2));
      if (!m(A, I))
        throw new Error("bad point: is not on curve");
      return { x: A, y: I };
    } else
      throw new Error(`bad point: got length ${v}, expected compressed=${x} or uncompressed=${k}`);
  }
  const h = t.toBytes === void 0 ? f : t.toBytes, y = t.fromBytes === void 0 ? p : t.fromBytes;
  function w(z) {
    const x = r.sqr(z), k = r.mul(x, z);
    return r.add(r.add(k, r.mul(z, o.a)), o.b);
  }
  function m(z, x) {
    const k = r.sqr(x), v = w(z);
    return r.eql(k, v);
  }
  if (!m(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const g = r.mul(r.pow(o.a, wo), Sv), E = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(g, E)))
    throw new Error("bad curve params: a or b");
  function O(z, x, k = !1) {
    if (!r.isValid(x) || k && r.is0(x))
      throw new Error(`bad point coordinate ${z}`);
    return x;
  }
  function B(z) {
    if (!(z instanceof R))
      throw new Error("Weierstrass Point expected");
  }
  function L(z) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return Ev(z, c.basises, i.ORDER);
  }
  function H(z, x, k, v, b) {
    return k = new R(r.mul(k.X, z), k.Y, k.Z), x = as(v, x), k = as(b, k), x.add(k);
  }
  class R {
    // base / generator point
    static BASE = new R(o.Gx, o.Gy, r.ONE);
    // zero / infinity / identity point
    static ZERO = new R(r.ZERO, r.ONE, r.ZERO);
    // 0, 1, 0
    // math field
    static Fp = r;
    // scalar field
    static Fn = i;
    X;
    Y;
    Z;
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    constructor(x, k, v) {
      this.X = O("x", x), this.Y = O("y", k, !0), this.Z = O("z", v), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(x) {
      const { x: k, y: v } = x || {};
      if (!x || !r.isValid(k) || !r.isValid(v))
        throw new Error("invalid affine point");
      if (x instanceof R)
        throw new Error("projective point not allowed");
      return r.is0(k) && r.is0(v) ? R.ZERO : new R(k, v, r.ONE);
    }
    static fromBytes(x) {
      const k = R.fromAffine(y(ae(x, void 0, "point")));
      return k.assertValidity(), k;
    }
    static fromHex(x) {
      return R.fromBytes(We(x));
    }
    get x() {
      return this.toAffine().x;
    }
    get y() {
      return this.toAffine().y;
    }
    /**
     *
     * @param windowSize
     * @param isLazy - true will defer table computation until the first multiplication
     * @returns
     */
    precompute(x = 8, k = !0) {
      return N.createCache(this, x), k || this.multiply(wo), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      const x = this;
      if (x.is0()) {
        if (t.allowInfinityPoint && r.is0(x.X) && r.eql(x.Y, r.ONE) && r.is0(x.Z))
          return;
        throw new Error("bad point: ZERO");
      }
      const { x: k, y: v } = x.toAffine();
      if (!r.isValid(k) || !r.isValid(v))
        throw new Error("bad point: x or y not field elements");
      if (!m(k, v))
        throw new Error("bad point: equation left != right");
      if (!x.isTorsionFree())
        throw new Error("bad point: not in prime-order subgroup");
    }
    hasEvenY() {
      const { y: x } = this.toAffine();
      if (!r.isOdd)
        throw new Error("Field doesn't support isOdd");
      return !r.isOdd(x);
    }
    /** Compare one point to another. */
    equals(x) {
      B(x);
      const { X: k, Y: v, Z: b } = this, { X: _, Y: P, Z: A } = x, I = r.eql(r.mul(k, A), r.mul(_, b)), $ = r.eql(r.mul(v, A), r.mul(P, b));
      return I && $;
    }
    /** Flips point to one corresponding to (x, -y) in Affine coordinates. */
    negate() {
      return new R(this.X, r.neg(this.Y), this.Z);
    }
    // Renes-Costello-Batina exception-free doubling formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 3
    // Cost: 8M + 3S + 3*a + 2*b3 + 15add.
    double() {
      const { a: x, b: k } = o, v = r.mul(k, wo), { X: b, Y: _, Z: P } = this;
      let A = r.ZERO, I = r.ZERO, $ = r.ZERO, C = r.mul(b, b), U = r.mul(_, _), F = r.mul(P, P), D = r.mul(b, _);
      return D = r.add(D, D), $ = r.mul(b, P), $ = r.add($, $), A = r.mul(x, $), I = r.mul(v, F), I = r.add(A, I), A = r.sub(U, I), I = r.add(U, I), I = r.mul(A, I), A = r.mul(D, A), $ = r.mul(v, $), F = r.mul(x, F), D = r.sub(C, F), D = r.mul(x, D), D = r.add(D, $), $ = r.add(C, C), C = r.add($, C), C = r.add(C, F), C = r.mul(C, D), I = r.add(I, C), F = r.mul(_, P), F = r.add(F, F), C = r.mul(F, D), A = r.sub(A, C), $ = r.mul(F, U), $ = r.add($, $), $ = r.add($, $), new R(A, I, $);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(x) {
      B(x);
      const { X: k, Y: v, Z: b } = this, { X: _, Y: P, Z: A } = x;
      let I = r.ZERO, $ = r.ZERO, C = r.ZERO;
      const U = o.a, F = r.mul(o.b, wo);
      let D = r.mul(k, _), K = r.mul(v, P), j = r.mul(b, A), q = r.add(k, v), M = r.add(_, P);
      q = r.mul(q, M), M = r.add(D, K), q = r.sub(q, M), M = r.add(k, b);
      let W = r.add(_, A);
      return M = r.mul(M, W), W = r.add(D, j), M = r.sub(M, W), W = r.add(v, b), I = r.add(P, A), W = r.mul(W, I), I = r.add(K, j), W = r.sub(W, I), C = r.mul(U, M), I = r.mul(F, j), C = r.add(I, C), I = r.sub(K, C), C = r.add(K, C), $ = r.mul(I, C), K = r.add(D, D), K = r.add(K, D), j = r.mul(U, j), M = r.mul(F, M), K = r.add(K, j), j = r.sub(D, j), j = r.mul(U, j), M = r.add(M, j), D = r.mul(K, M), $ = r.add($, D), D = r.mul(W, M), I = r.mul(q, I), I = r.sub(I, D), D = r.mul(q, K), C = r.mul(W, C), C = r.add(C, D), new R(I, $, C);
    }
    subtract(x) {
      return B(x), this.add(x.negate());
    }
    is0() {
      return this.equals(R.ZERO);
    }
    /**
     * Constant time multiplication.
     * Uses wNAF method. Windowed method may be 10% faster,
     * but takes 2x longer to generate and consumes 2x memory.
     * Uses precomputes when available.
     * Uses endomorphism for Koblitz curves.
     * @param scalar - by which the point would be multiplied
     * @returns New point
     */
    multiply(x) {
      const { endo: k } = t;
      if (!i.isValidNot0(x))
        throw new RangeError("invalid scalar: out of range");
      let v, b;
      const _ = (P) => N.cached(this, P, (A) => Pi(R, A));
      if (k) {
        const { k1neg: P, k1: A, k2neg: I, k2: $ } = L(x), { p: C, f: U } = _(A), { p: F, f: D } = _($);
        b = U.add(D), v = H(k.beta, C, F, P, I);
      } else {
        const { p: P, f: A } = _(x);
        v = P, b = A;
      }
      return Pi(R, [v, b])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(x) {
      const { endo: k } = t, v = this, b = x;
      if (!i.isValid(b))
        throw new RangeError("invalid scalar: out of range");
      if (b === Rt || v.is0())
        return R.ZERO;
      if (b === Un)
        return v;
      if (N.hasCache(this))
        return this.multiply(b);
      if (k) {
        const { k1neg: _, k1: P, k2neg: A, k2: I } = L(b), { p1: $, p2: C } = av(R, v, P, I);
        return H(k.beta, $, C, _, A);
      } else
        return N.unsafe(v, b);
    }
    /**
     * Converts Projective point to affine (x, y) coordinates.
     * (X, Y, Z) ∋ (x=X/Z, y=Y/Z).
     * @param invertedZ - Z^-1 (inverted zero) - optional, precomputation is useful for invertBatch
     */
    toAffine(x) {
      const k = this;
      let v = x;
      const { X: b, Y: _, Z: P } = k;
      if (r.eql(P, r.ONE))
        return { x: b, y: _ };
      const A = k.is0();
      v == null && (v = A ? r.ONE : r.inv(P));
      const I = r.mul(b, v), $ = r.mul(_, v), C = r.mul(P, v);
      if (A)
        return { x: r.ZERO, y: r.ZERO };
      if (!r.eql(C, r.ONE))
        throw new Error("invZ was invalid");
      return { x: I, y: $ };
    }
    /**
     * Checks whether Point is free of torsion elements (is in prime subgroup).
     * Always torsion-free for cofactor=1 curves.
     */
    isTorsionFree() {
      const { isTorsionFree: x } = t;
      return s === Un ? !0 : x ? x(R, this) : N.unsafe(this, a).is0();
    }
    clearCofactor() {
      const { clearCofactor: x } = t;
      return s === Un ? this : x ? x(R, this) : this.multiplyUnsafe(s);
    }
    isSmallOrder() {
      return s === Un ? this.is0() : this.clearCofactor().is0();
    }
    toBytes(x = !0) {
      return Fn(x, "isCompressed"), this.assertValidity(), h(R, this, x);
    }
    toHex(x = !0) {
      return Y(this.toBytes(x));
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const T = i.BITS, N = new ih(R, t.endo ? Math.ceil(T / 2) : T);
  return T >= 8 && R.BASE.precompute(8), Object.freeze(R.prototype), Object.freeze(R), R;
}
function lh(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function dh(e, t) {
  return {
    secretKey: t.BYTES,
    publicKey: 1 + e.BYTES,
    publicKeyUncompressed: 1 + 2 * e.BYTES,
    publicKeyHasPrefix: !0,
    // Raw compact `(r || s)` signature width; DER and recovered signatures use
    // different lengths outside this helper.
    signature: 2 * t.BYTES
  };
}
function Iv(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes === void 0 ? fl : t.randomBytes, i = Object.assign(dh(e.Fp, n), {
    seed: Math.max(eh(n.ORDER), 16)
  });
  function o(p) {
    try {
      const h = n.fromBytes(p);
      return n.isValidNot0(h);
    } catch {
      return !1;
    }
  }
  function s(p, h) {
    const { publicKey: y, publicKeyUncompressed: w } = i;
    try {
      const m = p.length;
      return h === !0 && m !== y || h === !1 && m !== w ? !1 : !!e.fromBytes(p);
    } catch {
      return !1;
    }
  }
  function a(p) {
    return p = p === void 0 ? r(i.seed) : p, th(ae(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, h = !0) {
    return e.BASE.multiply(n.fromBytes(p)).toBytes(h);
  }
  function l(p) {
    const { secretKey: h, publicKey: y, publicKeyUncompressed: w } = i, m = n._lengths;
    if (!ul(p))
      return;
    const g = ae(p, void 0, "key").length, E = g === y || g === w, O = g === h || !!m?.includes(g);
    if (!(E && O))
      return E;
  }
  function d(p, h, y = !0) {
    if (l(p) === !0)
      throw new Error("first arg must be private key");
    if (l(h) === !1)
      throw new Error("second arg must be public key");
    const w = n.fromBytes(p);
    return e.fromBytes(h).multiply(w).toBytes(y);
  }
  const u = {
    isValidSecretKey: o,
    isValidPublicKey: s,
    randomSecretKey: a
  }, f = ml(a, c);
  return Object.freeze(u), Object.freeze(i), Object.freeze({ getPublicKey: c, getSharedSecret: d, keygen: f, Point: e, utils: u, lengths: i });
}
function Tv(e, t, n = {}) {
  const r = t;
  Hp(r), ii(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  }), n = Object.assign({}, n);
  const i = n.randomBytes === void 0 ? fl : n.randomBytes, o = n.hmac === void 0 ? (b, _) => Ec(r, b, _) : n.hmac, { Fp: s, Fn: a } = e, { ORDER: c, BITS: l } = a, { keygen: d, getPublicKey: u, getSharedSecret: f, utils: p, lengths: h } = Iv(e, n), y = {
    prehash: !0,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !0,
    format: "compact",
    extraEntropy: !1
  }, w = c * ch + Un < s.ORDER;
  function m(b) {
    const _ = c >> Un;
    return b > _;
  }
  function g(b, _) {
    if (!a.isValidNot0(_))
      throw new Error(`invalid signature ${b}: out of range 1..Point.Fn.ORDER`);
    return _;
  }
  function E() {
    if (w)
      throw new Error('"recovered" sig type is not supported for cofactor >2 curves');
  }
  function O(b, _) {
    Ac(_);
    const P = h.signature, A = _ === "compact" ? P : _ === "recovered" ? P + 1 : void 0;
    return ae(b, A);
  }
  class B {
    r;
    s;
    recovery;
    constructor(_, P, A) {
      if (this.r = g("r", _), this.s = g("s", P), A != null) {
        if (E(), ![0, 1, 2, 3].includes(A))
          throw new Error("invalid recovery id");
        this.recovery = A;
      }
      Object.freeze(this);
    }
    static fromBytes(_, P = y.format) {
      O(_, P);
      let A;
      if (P === "der") {
        const { r: U, s: F } = mt.toSig(ae(_));
        return new B(U, F);
      }
      P === "recovered" && (A = _[0], P = "compact", _ = _.subarray(1));
      const I = h.signature / 2, $ = _.subarray(0, I), C = _.subarray(I, I * 2);
      return new B(a.fromBytes($), a.fromBytes(C), A);
    }
    static fromHex(_, P) {
      return this.fromBytes(We(_), P);
    }
    assertRecovery() {
      const { recovery: _ } = this;
      if (_ == null)
        throw new Error("invalid recovery id: must be present");
      return _;
    }
    addRecoveryBit(_) {
      return new B(this.r, this.s, _);
    }
    // Unlike the top-level helper below, this method expects a digest that has
    // already been hashed to the curve's message representative.
    recoverPublicKey(_) {
      const { r: P, s: A } = this, I = this.assertRecovery(), $ = I === 2 || I === 3 ? P + c : P;
      if (!s.isValid($))
        throw new Error("invalid recovery id: sig.r+curve.n != R.x");
      const C = s.toBytes($), U = e.fromBytes(ut(lh((I & 1) === 0), C)), F = a.inv($), D = H(ae(_, void 0, "msgHash")), K = a.create(-D * F), j = a.create(A * F), q = e.BASE.multiplyUnsafe(K).add(U.multiplyUnsafe(j));
      if (q.is0())
        throw new Error("invalid recovery: point at infinify");
      return q.assertValidity(), q;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return m(this.s);
    }
    toBytes(_ = y.format) {
      if (Ac(_), _ === "der")
        return We(mt.hexFromSig(this));
      const { r: P, s: A } = this, I = a.toBytes(P), $ = a.toBytes(A);
      return _ === "recovered" ? (E(), ut(Uint8Array.of(this.assertRecovery()), I, $)) : ut(I, $);
    }
    toHex(_) {
      return Y(this.toBytes(_));
    }
  }
  Object.freeze(B.prototype), Object.freeze(B);
  const L = n.bits2int === void 0 ? function(_) {
    if (_.length > 8192)
      throw new Error("input is too large");
    const P = Xi(_), A = _.length * 8 - l;
    return A > 0 ? P >> BigInt(A) : P;
  } : n.bits2int, H = n.bits2int_modN === void 0 ? function(_) {
    return a.create(L(_));
  } : n.bits2int_modN, R = yl(l);
  function T(b) {
    return ss("num < 2^" + l, b, Rt, R), a.toBytes(b);
  }
  function N(b, _) {
    return ae(b, void 0, "message"), _ ? ae(r(b), void 0, "prehashed message") : b;
  }
  function z(b, _, P) {
    const { lowS: A, prehash: I, extraEntropy: $ } = Na(P, y);
    b = N(b, I);
    const C = H(b), U = a.fromBytes(_);
    if (!a.isValidNot0(U))
      throw new Error("invalid private key");
    const F = [T(U), T(C)];
    if ($ != null && $ !== !1) {
      const q = $ === !0 ? i(h.secretKey) : $;
      F.push(ae(q, void 0, "extraEntropy"));
    }
    const D = ut(...F), K = C;
    function j(q) {
      const M = L(q);
      if (!a.isValidNot0(M))
        return;
      const W = a.inv(M), G = e.BASE.multiply(M).toAffine(), re = a.create(G.x);
      if (re === Rt)
        return;
      const ne = a.create(W * a.create(K + re * U));
      if (ne === Rt)
        return;
      let xe = (G.x === re ? 0 : 2) | Number(G.y & Un), Ze = ne;
      return A && m(ne) && (Ze = a.neg(ne), xe ^= 1), new B(re, Ze, w ? void 0 : xe);
    }
    return { seed: D, k2sig: j };
  }
  function x(b, _, P = {}) {
    const { seed: A, k2sig: I } = z(b, _, P);
    return X0(r.outputLen, a.BYTES, o)(A, I).toBytes(P.format);
  }
  function k(b, _, P, A = {}) {
    const { lowS: I, prehash: $, format: C } = Na(A, y);
    if (P = ae(P, void 0, "publicKey"), _ = N(_, $), !ul(b)) {
      const U = b instanceof B ? ", use sig.toBytes()" : "";
      throw new Error("verify expects Uint8Array signature" + U);
    }
    O(b, C);
    try {
      const U = B.fromBytes(b, C), F = e.fromBytes(P);
      if (I && U.hasHighS())
        return !1;
      const { r: D, s: K } = U, j = H(_), q = a.inv(K), M = a.create(j * q), W = a.create(D * q), G = e.BASE.multiplyUnsafe(M).add(F.multiplyUnsafe(W));
      return G.is0() ? !1 : a.create(G.x) === D;
    } catch {
      return !1;
    }
  }
  function v(b, _, P = {}) {
    const { prehash: A } = Na(P, y);
    return _ = N(_, A), B.fromBytes(b, "recovered").recoverPublicKey(_).toBytes();
  }
  return Object.freeze({
    keygen: d,
    getPublicKey: u,
    getSharedSecret: f,
    utils: p,
    lengths: h,
    Point: e,
    sign: x,
    verify: k,
    recoverPublicKey: v,
    Signature: B,
    hash: r
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ea = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, Bv = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, Pv = /* @__PURE__ */ BigInt(0), Sc = /* @__PURE__ */ BigInt(2);
function $v(e) {
  const t = ea.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), s = BigInt(23), a = BigInt(44), c = BigInt(88), l = e * e * e % t, d = l * l * e % t, u = ge(d, n, t) * d % t, f = ge(u, n, t) * d % t, p = ge(f, Sc, t) * l % t, h = ge(p, i, t) * p % t, y = ge(h, o, t) * h % t, w = ge(y, a, t) * y % t, m = ge(w, c, t) * w % t, g = ge(m, a, t) * y % t, E = ge(g, n, t) * d % t, O = ge(E, s, t) * h % t, B = ge(O, r, t) * l % t, L = ge(B, Sc, t);
  if (!cs.eql(cs.sqr(L), e))
    throw new Error("Cannot find square root");
  return L;
}
const cs = Qs(ea.p, { sqrt: $v }), yr = /* @__PURE__ */ _v(ea, {
  Fp: cs,
  endo: Bv
}), pe = /* @__PURE__ */ Tv(yr, fe), fu = {};
function ls(e, ...t) {
  let n = fu[e];
  if (n === void 0) {
    const r = fe(Z0(e));
    n = ut(r, r), fu[e] = n;
  }
  return fe(ut(n, ...t));
}
const ta = (e) => e.toBytes(!0).slice(1), na = (e) => e % Sc === Pv;
function uh(e) {
  const { Fn: t, BASE: n } = yr, r = t.fromBytes(e), i = n.multiply(r);
  return { scalar: na(i.y) ? r : t.neg(r), bytes: ta(i) };
}
function fh(e) {
  const t = cs;
  if (!t.isValidNot0(e))
    throw new Error("invalid x: Fail if x ≥ p");
  const n = t.create(e * e), r = t.create(n * e + BigInt(7));
  let i = t.sqrt(r);
  na(i) || (i = t.neg(i));
  const o = yr.fromAffine({ x: e, y: i });
  return o.assertValidity(), o;
}
const zr = Xi;
function ph(...e) {
  return yr.Fn.create(zr(ls("BIP0340/challenge", ...e)));
}
function pu(e) {
  return uh(e).bytes;
}
function Ov(e, t, n = ll(32)) {
  const { Fn: r, BASE: i } = yr, o = ae(e, void 0, "message"), { bytes: s, scalar: a } = uh(t), c = ae(n, 32, "auxRand"), l = r.toBytes(a ^ zr(ls("BIP0340/aux", c))), d = ls("BIP0340/nonce", l, s, o), u = r.create(zr(d));
  if (u === 0n)
    throw new Error("sign failed: k is zero");
  const f = i.multiply(u), p = na(f.y) ? u : r.neg(u), h = ta(f), y = ph(h, s, o), w = new Uint8Array(64);
  if (w.set(h, 0), w.set(r.toBytes(r.create(p + y * a)), 32), !hh(w, o, s))
    throw new Error("sign: Invalid signature produced");
  return w;
}
function hh(e, t, n) {
  const { Fp: r, Fn: i, BASE: o } = yr, s = ae(e, 64, "signature"), a = ae(t, void 0, "message"), c = ae(n, 32, "publicKey");
  try {
    const l = fh(zr(c)), d = zr(s.subarray(0, 32));
    if (!r.isValidNot0(d))
      return !1;
    const u = zr(s.subarray(32, 64));
    if (!i.isValidNot0(u))
      return !1;
    const f = ph(i.toBytes(d), ta(l), a), p = o.multiplyUnsafe(u).add(l.multiplyUnsafe(i.neg(f))), { x: h, y } = p.toAffine();
    return !(p.is0() || !na(y) || h !== d);
  } catch {
    return !1;
  }
}
const Cn = /* @__PURE__ */ (() => {
  const n = (r) => (r = r === void 0 ? ll(48) : r, th(r, ea.n));
  return Object.freeze({
    keygen: ml(n, pu),
    getPublicKey: pu,
    sign: Ov,
    verify: hh,
    Point: yr,
    utils: Object.freeze({
      randomSecretKey: n,
      taggedHash: ls,
      lift_x: fh,
      pointToBytes: ta
    }),
    lengths: Object.freeze({
      secretKey: 32,
      publicKey: 32,
      publicKeyHasPrefix: !1,
      signature: 64,
      seed: 48
    })
  });
})(), Cv = /* @__PURE__ */ Uint8Array.from([
  7,
  4,
  13,
  1,
  10,
  6,
  15,
  3,
  12,
  0,
  9,
  5,
  2,
  14,
  11,
  8
]), wh = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), Rv = wh.map((e) => (9 * e + 5) % 16), yh = /* @__PURE__ */ (() => {
  const n = [[wh], [Rv]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => Cv[o]));
  return n;
})(), gh = yh[0], mh = yh[1], bh = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), Lv = /* @__PURE__ */ gh.map((e, t) => e.map((n) => bh[t][n])), Hv = /* @__PURE__ */ mh.map((e, t) => e.map((n) => bh[t][n])), Nv = /* @__PURE__ */ Uint32Array.from([
  0,
  1518500249,
  1859775393,
  2400959708,
  2840853838
]), Uv = /* @__PURE__ */ Uint32Array.from([
  1352829926,
  1548603684,
  1836072691,
  2053994217,
  0
]);
function hu(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const yo = /* @__PURE__ */ new Uint32Array(16);
class Dv extends dl {
  h0 = 1732584193;
  h1 = -271733879;
  h2 = -1732584194;
  h3 = 271733878;
  h4 = -1009589776;
  constructor() {
    super(64, 20, 8, !0);
  }
  get() {
    const { h0: t, h1: n, h2: r, h3: i, h4: o } = this;
    return [t, n, r, i, o];
  }
  set(t, n, r, i, o) {
    this.h0 = t | 0, this.h1 = n | 0, this.h2 = r | 0, this.h3 = i | 0, this.h4 = o | 0;
  }
  process(t, n) {
    for (let p = 0; p < 16; p++, n += 4)
      yo[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, s = o, a = this.h2 | 0, c = a, l = this.h3 | 0, d = l, u = this.h4 | 0, f = u;
    for (let p = 0; p < 5; p++) {
      const h = 4 - p, y = Nv[p], w = Uv[p], m = gh[p], g = mh[p], E = Lv[p], O = Hv[p];
      for (let B = 0; B < 16; B++) {
        const L = lo(r + hu(p, o, a, l) + yo[m[B]] + y, E[B]) + u | 0;
        r = u, u = l, l = lo(a, 10) | 0, a = o, o = L;
      }
      for (let B = 0; B < 16; B++) {
        const L = lo(i + hu(h, s, c, d) + yo[g[B]] + w, O[B]) + f | 0;
        i = f, f = d, d = lo(c, 10) | 0, c = s, s = L;
      }
    }
    this.set(this.h1 + a + d | 0, this.h2 + l + f | 0, this.h3 + u + i | 0, this.h4 + r + s | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    Mt(yo);
  }
  destroy() {
    this.destroyed = !0, Mt(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const bl = /* @__PURE__ */ Js(() => new Dv()), zv = BigInt(0), hi = BigInt(1), Mv = BigInt(2), Kv = BigInt(7), Fv = BigInt(256), jv = BigInt(113), vh = [], xh = [], kh = [];
for (let e = 0, t = hi, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], vh.push(2 * (5 * r + n)), xh.push((e + 1) * (e + 2) / 2 % 64);
  let i = zv;
  for (let o = 0; o < 7; o++)
    t = (t << hi ^ (t >> Kv) * jv) % Fv, t & Mv && (i ^= hi << (hi << BigInt(o)) - hi);
  kh.push(i);
}
const Eh = Dp(kh, !0), Vv = Eh[0], qv = Eh[1], wu = (e, t, n) => n > 32 ? C0(e, t, n) : $0(e, t, n), yu = (e, t, n) => n > 32 ? R0(e, t, n) : O0(e, t, n);
function Wv(e, t = 24) {
  if (Dt(t, "rounds"), t < 1 || t > 24)
    throw new Error('"rounds" expected integer 1..24');
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let s = 0; s < 10; s++)
      n[s] = e[s] ^ e[s + 10] ^ e[s + 20] ^ e[s + 30] ^ e[s + 40];
    for (let s = 0; s < 10; s += 2) {
      const a = (s + 8) % 10, c = (s + 2) % 10, l = n[c], d = n[c + 1], u = wu(l, d, 1) ^ n[a], f = yu(l, d, 1) ^ n[a + 1];
      for (let p = 0; p < 50; p += 10)
        e[s + p] ^= u, e[s + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let s = 0; s < 24; s++) {
      const a = xh[s], c = wu(i, o, a), l = yu(i, o, a), d = vh[s];
      i = e[d], o = e[d + 1], e[d] = c, e[d + 1] = l;
    }
    for (let s = 0; s < 50; s += 10) {
      const a = e[s], c = e[s + 1], l = e[s + 2], d = e[s + 3];
      e[s] ^= ~e[s + 2] & e[s + 4], e[s + 1] ^= ~e[s + 3] & e[s + 5], e[s + 2] ^= ~e[s + 4] & e[s + 6], e[s + 3] ^= ~e[s + 5] & e[s + 7], e[s + 4] ^= ~e[s + 6] & e[s + 8], e[s + 5] ^= ~e[s + 7] & e[s + 9], e[s + 6] ^= ~e[s + 8] & a, e[s + 7] ^= ~e[s + 9] & c, e[s + 8] ^= ~a & l, e[s + 9] ^= ~c & d;
    }
    e[0] ^= Vv[r], e[1] ^= qv[r];
  }
  Mt(n);
}
let Gv = class Ah {
  state;
  pos = 0;
  posOut = 0;
  finished = !1;
  state32;
  destroyed = !1;
  blockLen;
  suffix;
  outputLen;
  canXOF;
  enableXOF = !1;
  rounds;
  // NOTE: we accept arguments in bytes instead of bits here.
  constructor(t, n, r, i = !1, o = 24) {
    if (this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.canXOF = i, this.rounds = o, Dt(r, "outputLen"), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = k0(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    Zd(this.state32), Wv(this.state32, this.rounds), Zd(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    qr(this), zt(t);
    const { blockLen: n, state: r } = this, i = t.length;
    for (let o = 0; o < i; ) {
      const s = Math.min(n - this.pos, i - o);
      for (let a = 0; a < s; a++)
        r[this.pos++] ^= t[o++];
      this.pos === n && this.keccak();
    }
    return this;
  }
  finish() {
    if (this.finished)
      return;
    this.finished = !0;
    const { state: t, suffix: n, pos: r, blockLen: i } = this;
    t[r] ^= n, (n & 128) !== 0 && r === i - 1 && this.keccak(), t[i - 1] ^= 128, this.keccak();
  }
  writeInto(t) {
    qr(this, !1), zt(t), this.finish();
    const n = this.state, { blockLen: r } = this;
    for (let i = 0, o = t.length; i < o; ) {
      this.posOut >= r && this.keccak();
      const s = Math.min(r - this.posOut, o - i);
      t.set(n.subarray(this.posOut, this.posOut + s), i), this.posOut += s, i += s;
    }
    return t;
  }
  xofInto(t) {
    if (!this.enableXOF)
      throw new Error("XOF is not possible for this instance");
    return this.writeInto(t);
  }
  xof(t) {
    return Dt(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (sl(t, this), this.finished)
      throw new Error("digest() was already called");
    this.writeInto(t.subarray(0, this.outputLen)), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.outputLen);
    return this.digestInto(t), t;
  }
  destroy() {
    this.destroyed = !0, Mt(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: s } = this;
    return t ||= new Ah(n, r, i, s, o), t.blockLen = n, t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = s, t.canXOF = this.canXOF, t.destroyed = this.destroyed, t;
  }
};
const Zv = (e, t, n, r = {}) => Js(() => new Gv(t, e, n), r), ds = /* @__PURE__ */ Zv(1, 136, 32), Yv = 1024 * 1024, Sh = Object.getPrototypeOf(Uint8Array.prototype), Xv = Object.getOwnPropertyDescriptor(Sh, Symbol.toStringTag).get, Jv = Object.getOwnPropertyDescriptor(Sh, "byteLength").get, Qv = Uint8Array.prototype.set;
function _h(e) {
  if (!Number.isSafeInteger(e) || e < 0) throw new Error("exact message byte length is invalid");
  if (e > Yv) throw new Error("exact message exceeds the 1 MiB decoded limit");
}
function Ih(e) {
  const t = e.startsWith("0x") ? 2 : 0;
  _h(Math.ceil((e.length - t) / 2));
}
function vl(e) {
  if (typeof e == "string")
    return Ih(e), We(e.startsWith("0x") ? e.slice(2) : e);
  if (Xv.call(e) !== "Uint8Array") throw new TypeError("exact message must be hex or Uint8Array");
  const t = Jv.call(e);
  _h(t);
  const n = new Uint8Array(t);
  return Qv.call(n, e), n;
}
const _r = typeof globalThis == "object" && "crypto" in globalThis ? globalThis.crypto : void 0;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function ra(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function _c(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function et(e, ...t) {
  if (!ra(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Th(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  _c(e.outputLen), _c(e.blockLen);
}
function us(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function e1(e, t) {
  et(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function jn(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Mr(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Bt(e, t) {
  return e << 32 - t | e >>> t;
}
function go(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const Bh = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", t1 = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function lr(e) {
  if (et(e), Bh)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += t1[e[n]];
  return t;
}
const Gt = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function gu(e) {
  if (e >= Gt._0 && e <= Gt._9)
    return e - Gt._0;
  if (e >= Gt.A && e <= Gt.F)
    return e - (Gt.A - 10);
  if (e >= Gt.a && e <= Gt.f)
    return e - (Gt.a - 10);
}
function Li(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (Bh)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const s = gu(e.charCodeAt(o)), a = gu(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function Ph(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function xl(e) {
  return typeof e == "string" && (e = Ph(e)), et(e), e;
}
function lt(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    et(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
let $h = class {
};
function kl(e) {
  const t = (r) => e().update(xl(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
function Oh(e = 32) {
  if (_r && typeof _r.getRandomValues == "function")
    return _r.getRandomValues(new Uint8Array(e));
  if (_r && typeof _r.randomBytes == "function")
    return Uint8Array.from(_r.randomBytes(e));
  throw new Error("crypto.getRandomValues must be defined");
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const El = /* @__PURE__ */ BigInt(0), Ic = /* @__PURE__ */ BigInt(1);
function fs(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}"`;
    throw new Error(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function nr(e, t, n = "") {
  const r = ra(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(s + "expected Uint8Array" + a + ", got " + c);
  }
  return e;
}
function mo(e) {
  const t = e.toString(16);
  return t.length & 1 ? "0" + t : t;
}
function Ch(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  return e === "" ? El : BigInt("0x" + e);
}
function ia(e) {
  return Ch(lr(e));
}
function Rh(e) {
  return et(e), Ch(lr(Uint8Array.from(e).reverse()));
}
function Al(e, t) {
  return Li(e.toString(16).padStart(t * 2, "0"));
}
function Lh(e, t) {
  return Al(e, t).reverse();
}
function Ye(e, t, n) {
  let r;
  if (typeof t == "string")
    try {
      r = Li(t);
    } catch (i) {
      throw new Error(e + " must be hex string or Uint8Array, cause: " + i);
    }
  else if (ra(t))
    r = Uint8Array.from(t);
  else
    throw new Error(e + " must be hex string or Uint8Array");
  return r.length, r;
}
const Ua = (e) => typeof e == "bigint" && El <= e;
function n1(e, t, n) {
  return Ua(e) && Ua(t) && Ua(n) && t <= e && e < n;
}
function r1(e, t, n, r) {
  if (!n1(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function Hh(e) {
  let t;
  for (t = 0; e > El; e >>= Ic, t += 1)
    ;
  return t;
}
const Ji = (e) => (Ic << BigInt(e)) - Ic;
function i1(e, t, n) {
  if (typeof e != "number" || e < 2)
    throw new Error("hashLen must be a number");
  if (typeof t != "number" || t < 2)
    throw new Error("qByteLen must be a number");
  if (typeof n != "function")
    throw new Error("hmacFn must be a function");
  const r = (p) => new Uint8Array(p), i = (p) => Uint8Array.of(p);
  let o = r(e), s = r(e), a = 0;
  const c = () => {
    o.fill(1), s.fill(0), a = 0;
  }, l = (...p) => n(s, o, ...p), d = (p = r(0)) => {
    s = l(i(0), p), o = l(), p.length !== 0 && (s = l(i(1), p), o = l());
  }, u = () => {
    if (a++ >= 1e3)
      throw new Error("drbg: tried 1000 values");
    let p = 0;
    const h = [];
    for (; p < t; ) {
      o = l();
      const y = o.slice();
      h.push(y), p += o.length;
    }
    return lt(...h);
  };
  return (p, h) => {
    c(), d(p);
    let y;
    for (; !(y = h(u())); )
      d();
    return c(), y;
  };
}
function Sl(e, t, n = {}) {
  if (!e || typeof e != "object")
    throw new Error("expected valid options object");
  function r(i, o, s) {
    const a = e[i];
    if (s && a === void 0)
      return;
    const c = typeof a;
    if (c !== o || a === null)
      throw new Error(`param "${i}" is invalid: expected ${o}, got ${c}`);
  }
  Object.entries(t).forEach(([i, o]) => r(i, o, !1)), Object.entries(n).forEach(([i, o]) => r(i, o, !0));
}
function mu(e) {
  const t = /* @__PURE__ */ new WeakMap();
  return (n, ...r) => {
    const i = t.get(n);
    if (i !== void 0)
      return i;
    const o = e(n, ...r);
    return t.set(n, o), o;
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Xe = BigInt(0), Ge = BigInt(1), rr = /* @__PURE__ */ BigInt(2), Nh = /* @__PURE__ */ BigInt(3), Uh = /* @__PURE__ */ BigInt(4), Dh = /* @__PURE__ */ BigInt(5), o1 = /* @__PURE__ */ BigInt(7), zh = /* @__PURE__ */ BigInt(8), s1 = /* @__PURE__ */ BigInt(9), Mh = /* @__PURE__ */ BigInt(16);
function ct(e, t) {
  const n = e % t;
  return n >= Xe ? n : t + n;
}
function ot(e, t, n) {
  let r = e;
  for (; t-- > Xe; )
    r *= r, r %= n;
  return r;
}
function bu(e, t) {
  if (e === Xe)
    throw new Error("invert: expected non-zero number");
  if (t <= Xe)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = ct(e, t), r = t, i = Xe, o = Ge;
  for (; n !== Xe; ) {
    const a = r / n, c = r % n, l = i - o * a;
    r = n, n = c, i = o, o = l;
  }
  if (r !== Ge)
    throw new Error("invert: does not exist");
  return ct(i, t);
}
function _l(e, t, n) {
  if (!e.eql(e.sqr(t), n))
    throw new Error("Cannot find square root");
}
function Kh(e, t) {
  const n = (e.ORDER + Ge) / Uh, r = e.pow(t, n);
  return _l(e, r, t), r;
}
function a1(e, t) {
  const n = (e.ORDER - Dh) / zh, r = e.mul(t, rr), i = e.pow(r, n), o = e.mul(t, i), s = e.mul(e.mul(o, rr), i), a = e.mul(o, e.sub(s, e.ONE));
  return _l(e, a, t), a;
}
function c1(e) {
  const t = Qi(e), n = Fh(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), s = (e + o1) / Mh;
  return (a, c) => {
    let l = a.pow(c, s), d = a.mul(l, r);
    const u = a.mul(l, i), f = a.mul(l, o), p = a.eql(a.sqr(d), c), h = a.eql(a.sqr(u), c);
    l = a.cmov(l, d, p), d = a.cmov(f, u, h);
    const y = a.eql(a.sqr(d), c), w = a.cmov(l, d, y);
    return _l(a, w, c), w;
  };
}
function Fh(e) {
  if (e < Nh)
    throw new Error("sqrt is not defined for small field");
  let t = e - Ge, n = 0;
  for (; t % rr === Xe; )
    t /= rr, n++;
  let r = rr;
  const i = Qi(e);
  for (; vu(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return Kh;
  let o = i.pow(r, t);
  const s = (t + Ge) / rr;
  return function(c, l) {
    if (c.is0(l))
      return l;
    if (vu(c, l) !== 1)
      throw new Error("Cannot find square root");
    let d = n, u = c.mul(c.ONE, o), f = c.pow(l, t), p = c.pow(l, s);
    for (; !c.eql(f, c.ONE); ) {
      if (c.is0(f))
        return c.ZERO;
      let h = 1, y = c.sqr(f);
      for (; !c.eql(y, c.ONE); )
        if (h++, y = c.sqr(y), h === d)
          throw new Error("Cannot find square root");
      const w = Ge << BigInt(d - h - 1), m = c.pow(u, w);
      d = h, u = c.sqr(m), f = c.mul(f, u), p = c.mul(p, m);
    }
    return p;
  };
}
function l1(e) {
  return e % Uh === Nh ? Kh : e % zh === Dh ? a1 : e % Mh === s1 ? c1(e) : Fh(e);
}
const d1 = [
  "create",
  "isValid",
  "is0",
  "neg",
  "inv",
  "sqrt",
  "sqr",
  "eql",
  "add",
  "sub",
  "mul",
  "pow",
  "div",
  "addN",
  "subN",
  "mulN",
  "sqrN"
];
function u1(e) {
  const t = {
    ORDER: "bigint",
    MASK: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = d1.reduce((r, i) => (r[i] = "function", r), t);
  return Sl(e, n), e;
}
function f1(e, t, n) {
  if (n < Xe)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === Xe)
    return e.ONE;
  if (n === Ge)
    return t;
  let r = e.ONE, i = t;
  for (; n > Xe; )
    n & Ge && (r = e.mul(r, i)), i = e.sqr(i), n >>= Ge;
  return r;
}
function jh(e, t, n = !1) {
  const r = new Array(t.length).fill(n ? e.ZERO : void 0), i = t.reduce((s, a, c) => e.is0(a) ? s : (r[c] = s, e.mul(s, a)), e.ONE), o = e.inv(i);
  return t.reduceRight((s, a, c) => e.is0(a) ? s : (r[c] = e.mul(s, r[c]), e.mul(s, a)), o), r;
}
function vu(e, t) {
  const n = (e.ORDER - Ge) / rr, r = e.pow(t, n), i = e.eql(r, e.ONE), o = e.eql(r, e.ZERO), s = e.eql(r, e.neg(e.ONE));
  if (!i && !o && !s)
    throw new Error("invalid Legendre symbol result");
  return i ? 1 : o ? 0 : -1;
}
function Vh(e, t) {
  t !== void 0 && _c(t);
  const n = t !== void 0 ? t : e.toString(2).length, r = Math.ceil(n / 8);
  return { nBitLength: n, nByteLength: r };
}
function Qi(e, t, n = !1, r = {}) {
  if (e <= Xe)
    throw new Error("invalid field: expected ORDER > 0, got " + e);
  let i, o, s = !1, a;
  if (typeof t == "object" && t != null) {
    if (r.sqrt || n)
      throw new Error("cannot specify opts in two arguments");
    const f = t;
    f.BITS && (i = f.BITS), f.sqrt && (o = f.sqrt), typeof f.isLE == "boolean" && (n = f.isLE), typeof f.modFromBytes == "boolean" && (s = f.modFromBytes), a = f.allowedLengths;
  } else
    typeof t == "number" && (i = t), r.sqrt && (o = r.sqrt);
  const { nBitLength: c, nByteLength: l } = Vh(e, i);
  if (l > 2048)
    throw new Error("invalid field: expected ORDER of <= 2048 bytes");
  let d;
  const u = Object.freeze({
    ORDER: e,
    isLE: n,
    BITS: c,
    BYTES: l,
    MASK: Ji(c),
    ZERO: Xe,
    ONE: Ge,
    allowedLengths: a,
    create: (f) => ct(f, e),
    isValid: (f) => {
      if (typeof f != "bigint")
        throw new Error("invalid field element: expected bigint, got " + typeof f);
      return Xe <= f && f < e;
    },
    is0: (f) => f === Xe,
    // is valid and invertible
    isValidNot0: (f) => !u.is0(f) && u.isValid(f),
    isOdd: (f) => (f & Ge) === Ge,
    neg: (f) => ct(-f, e),
    eql: (f, p) => f === p,
    sqr: (f) => ct(f * f, e),
    add: (f, p) => ct(f + p, e),
    sub: (f, p) => ct(f - p, e),
    mul: (f, p) => ct(f * p, e),
    pow: (f, p) => f1(u, f, p),
    div: (f, p) => ct(f * bu(p, e), e),
    // Same as above, but doesn't normalize
    sqrN: (f) => f * f,
    addN: (f, p) => f + p,
    subN: (f, p) => f - p,
    mulN: (f, p) => f * p,
    inv: (f) => bu(f, e),
    sqrt: o || ((f) => (d || (d = l1(e)), d(u, f))),
    toBytes: (f) => n ? Lh(f, l) : Al(f, l),
    fromBytes: (f, p = !0) => {
      if (a) {
        if (!a.includes(f.length) || f.length > l)
          throw new Error("Field.fromBytes: expected " + a + " bytes, got " + f.length);
        const y = new Uint8Array(l);
        y.set(f, n ? 0 : y.length - f.length), f = y;
      }
      if (f.length !== l)
        throw new Error("Field.fromBytes: expected " + l + " bytes, got " + f.length);
      let h = n ? Rh(f) : ia(f);
      if (s && (h = ct(h, e)), !p && !u.isValid(h))
        throw new Error("invalid field element: outside of range 0..ORDER");
      return h;
    },
    // TODO: we don't need it here, move out to separate fn
    invertBatch: (f) => jh(u, f),
    // We can't move this out because Fp6, Fp12 implement it
    // and it's unclear what to return in there.
    cmov: (f, p, h) => h ? p : f
  });
  return Object.freeze(u);
}
function qh(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  const t = e.toString(2).length;
  return Math.ceil(t / 8);
}
function Wh(e) {
  const t = qh(e);
  return t + Math.ceil(t / 2);
}
function p1(e, t, n = !1) {
  const r = e.length, i = qh(t), o = Wh(t);
  if (r < 16 || r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const s = n ? Rh(e) : ia(e), a = ct(s, t - Ge) + Ge;
  return n ? Lh(a, i) : Al(a, i);
}
function h1(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, l = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + l, a, r);
}
function w1(e, t, n) {
  return e & t ^ ~e & n;
}
function y1(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Il = class extends $h {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Mr(this.buffer);
  }
  update(t) {
    us(this), t = xl(t), et(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Mr(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    us(this), e1(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, jn(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    h1(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Mr(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const l = c / 4, d = this.get();
    if (l > d.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < l; u++)
      a.setUint32(4 * u, d[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t || (t = new this.constructor()), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: s, pos: a } = this;
    return t.destroyed = s, t.finished = o, t.length = i, t.pos = a, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
};
const En = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), Ne = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  4089235720,
  3144134277,
  2227873595,
  1013904242,
  4271175723,
  2773480762,
  1595750129,
  1359893119,
  2917565137,
  2600822924,
  725511199,
  528734635,
  4215389547,
  1541459225,
  327033209
]), bo = /* @__PURE__ */ BigInt(2 ** 32 - 1), xu = /* @__PURE__ */ BigInt(32);
function g1(e, t = !1) {
  return t ? { h: Number(e & bo), l: Number(e >> xu & bo) } : { h: Number(e >> xu & bo) | 0, l: Number(e & bo) | 0 };
}
function m1(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = g1(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const ku = (e, t, n) => e >>> n, Eu = (e, t, n) => e << 32 - n | t >>> n, Ir = (e, t, n) => e >>> n | t << 32 - n, Tr = (e, t, n) => e << 32 - n | t >>> n, vo = (e, t, n) => e << 64 - n | t >>> n - 32, xo = (e, t, n) => e >>> n - 32 | t << 64 - n;
function Zt(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const b1 = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), v1 = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, x1 = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), k1 = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, E1 = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), A1 = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, S1 = /* @__PURE__ */ Uint32Array.from([
  1116352408,
  1899447441,
  3049323471,
  3921009573,
  961987163,
  1508970993,
  2453635748,
  2870763221,
  3624381080,
  310598401,
  607225278,
  1426881987,
  1925078388,
  2162078206,
  2614888103,
  3248222580,
  3835390401,
  4022224774,
  264347078,
  604807628,
  770255983,
  1249150122,
  1555081692,
  1996064986,
  2554220882,
  2821834349,
  2952996808,
  3210313671,
  3336571891,
  3584528711,
  113926993,
  338241895,
  666307205,
  773529912,
  1294757372,
  1396182291,
  1695183700,
  1986661051,
  2177026350,
  2456956037,
  2730485921,
  2820302411,
  3259730800,
  3345764771,
  3516065817,
  3600352804,
  4094571909,
  275423344,
  430227734,
  506948616,
  659060556,
  883997877,
  958139571,
  1322822218,
  1537002063,
  1747873779,
  1955562222,
  2024104815,
  2227730452,
  2361852424,
  2428436474,
  2756734187,
  3204031479,
  3329325298
]), An = /* @__PURE__ */ new Uint32Array(64);
let _1 = class extends Il {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = En[0] | 0, this.B = En[1] | 0, this.C = En[2] | 0, this.D = En[3] | 0, this.E = En[4] | 0, this.F = En[5] | 0, this.G = En[6] | 0, this.H = En[7] | 0;
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: s, G: a, H: c } = this;
    return [t, n, r, i, o, s, a, c];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = s | 0, this.G = a | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      An[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = An[u - 15], p = An[u - 2], h = Bt(f, 7) ^ Bt(f, 18) ^ f >>> 3, y = Bt(p, 17) ^ Bt(p, 19) ^ p >>> 10;
      An[u] = y + An[u - 7] + h + An[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = Bt(a, 6) ^ Bt(a, 11) ^ Bt(a, 25), p = d + f + w1(a, c, l) + S1[u] + An[u] | 0, y = (Bt(r, 2) ^ Bt(r, 13) ^ Bt(r, 22)) + y1(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    jn(An);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), jn(this.buffer);
  }
};
const Gh = m1([
  "0x428a2f98d728ae22",
  "0x7137449123ef65cd",
  "0xb5c0fbcfec4d3b2f",
  "0xe9b5dba58189dbbc",
  "0x3956c25bf348b538",
  "0x59f111f1b605d019",
  "0x923f82a4af194f9b",
  "0xab1c5ed5da6d8118",
  "0xd807aa98a3030242",
  "0x12835b0145706fbe",
  "0x243185be4ee4b28c",
  "0x550c7dc3d5ffb4e2",
  "0x72be5d74f27b896f",
  "0x80deb1fe3b1696b1",
  "0x9bdc06a725c71235",
  "0xc19bf174cf692694",
  "0xe49b69c19ef14ad2",
  "0xefbe4786384f25e3",
  "0x0fc19dc68b8cd5b5",
  "0x240ca1cc77ac9c65",
  "0x2de92c6f592b0275",
  "0x4a7484aa6ea6e483",
  "0x5cb0a9dcbd41fbd4",
  "0x76f988da831153b5",
  "0x983e5152ee66dfab",
  "0xa831c66d2db43210",
  "0xb00327c898fb213f",
  "0xbf597fc7beef0ee4",
  "0xc6e00bf33da88fc2",
  "0xd5a79147930aa725",
  "0x06ca6351e003826f",
  "0x142929670a0e6e70",
  "0x27b70a8546d22ffc",
  "0x2e1b21385c26c926",
  "0x4d2c6dfc5ac42aed",
  "0x53380d139d95b3df",
  "0x650a73548baf63de",
  "0x766a0abb3c77b2a8",
  "0x81c2c92e47edaee6",
  "0x92722c851482353b",
  "0xa2bfe8a14cf10364",
  "0xa81a664bbc423001",
  "0xc24b8b70d0f89791",
  "0xc76c51a30654be30",
  "0xd192e819d6ef5218",
  "0xd69906245565a910",
  "0xf40e35855771202a",
  "0x106aa07032bbd1b8",
  "0x19a4c116b8d2d0c8",
  "0x1e376c085141ab53",
  "0x2748774cdf8eeb99",
  "0x34b0bcb5e19b48a8",
  "0x391c0cb3c5c95a63",
  "0x4ed8aa4ae3418acb",
  "0x5b9cca4f7763e373",
  "0x682e6ff3d6b2b8a3",
  "0x748f82ee5defb2fc",
  "0x78a5636f43172f60",
  "0x84c87814a1f0ab72",
  "0x8cc702081a6439ec",
  "0x90befffa23631e28",
  "0xa4506cebde82bde9",
  "0xbef9a3f7b2c67915",
  "0xc67178f2e372532b",
  "0xca273eceea26619c",
  "0xd186b8c721c0c207",
  "0xeada7dd6cde0eb1e",
  "0xf57d4f7fee6ed178",
  "0x06f067aa72176fba",
  "0x0a637dc5a2c898a6",
  "0x113f9804bef90dae",
  "0x1b710b35131c471b",
  "0x28db77f523047d84",
  "0x32caab7b40c72493",
  "0x3c9ebe0a15c9bebc",
  "0x431d67c49c100d4c",
  "0x4cc5d4becb3e42b6",
  "0x597f299cfc657e2a",
  "0x5fcb6fab3ad6faec",
  "0x6c44198c4a475817"
].map((e) => BigInt(e))), I1 = Gh[0], T1 = Gh[1], Sn = /* @__PURE__ */ new Uint32Array(80), _n = /* @__PURE__ */ new Uint32Array(80);
let B1 = class extends Il {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = Ne[0] | 0, this.Al = Ne[1] | 0, this.Bh = Ne[2] | 0, this.Bl = Ne[3] | 0, this.Ch = Ne[4] | 0, this.Cl = Ne[5] | 0, this.Dh = Ne[6] | 0, this.Dl = Ne[7] | 0, this.Eh = Ne[8] | 0, this.El = Ne[9] | 0, this.Fh = Ne[10] | 0, this.Fl = Ne[11] | 0, this.Gh = Ne[12] | 0, this.Gl = Ne[13] | 0, this.Hh = Ne[14] | 0, this.Hl = Ne[15] | 0;
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: s, Dh: a, Dl: c, Eh: l, El: d, Fh: u, Fl: f, Gh: p, Gl: h, Hh: y, Hl: w } = this;
    return [t, n, r, i, o, s, a, c, l, d, u, f, p, h, y, w];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c, l, d, u, f, p, h, y, w) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = s | 0, this.Dh = a | 0, this.Dl = c | 0, this.Eh = l | 0, this.El = d | 0, this.Fh = u | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = h | 0, this.Hh = y | 0, this.Hl = w | 0;
  }
  process(t, n) {
    for (let E = 0; E < 16; E++, n += 4)
      Sn[E] = t.getUint32(n), _n[E] = t.getUint32(n += 4);
    for (let E = 16; E < 80; E++) {
      const O = Sn[E - 15] | 0, B = _n[E - 15] | 0, L = Ir(O, B, 1) ^ Ir(O, B, 8) ^ ku(O, B, 7), H = Tr(O, B, 1) ^ Tr(O, B, 8) ^ Eu(O, B, 7), R = Sn[E - 2] | 0, T = _n[E - 2] | 0, N = Ir(R, T, 19) ^ vo(R, T, 61) ^ ku(R, T, 6), z = Tr(R, T, 19) ^ xo(R, T, 61) ^ Eu(R, T, 6), x = x1(H, z, _n[E - 7], _n[E - 16]), k = k1(x, L, N, Sn[E - 7], Sn[E - 16]);
      Sn[E] = k | 0, _n[E] = x | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: l, Dl: d, Eh: u, El: f, Fh: p, Fl: h, Gh: y, Gl: w, Hh: m, Hl: g } = this;
    for (let E = 0; E < 80; E++) {
      const O = Ir(u, f, 14) ^ Ir(u, f, 18) ^ vo(u, f, 41), B = Tr(u, f, 14) ^ Tr(u, f, 18) ^ xo(u, f, 41), L = u & p ^ ~u & y, H = f & h ^ ~f & w, R = E1(g, B, H, T1[E], _n[E]), T = A1(R, m, O, L, I1[E], Sn[E]), N = R | 0, z = Ir(r, i, 28) ^ vo(r, i, 34) ^ vo(r, i, 39), x = Tr(r, i, 28) ^ xo(r, i, 34) ^ xo(r, i, 39), k = r & o ^ r & a ^ o & a, v = i & s ^ i & c ^ s & c;
      m = y | 0, g = w | 0, y = p | 0, w = h | 0, p = u | 0, h = f | 0, { h: u, l: f } = Zt(l | 0, d | 0, T | 0, N | 0), l = a | 0, d = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const b = b1(N, x, v);
      r = v1(b, T, z, k), i = b | 0;
    }
    ({ h: r, l: i } = Zt(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = Zt(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = Zt(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: l, l: d } = Zt(this.Dh | 0, this.Dl | 0, l | 0, d | 0), { h: u, l: f } = Zt(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: h } = Zt(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: y, l: w } = Zt(this.Gh | 0, this.Gl | 0, y | 0, w | 0), { h: m, l: g } = Zt(this.Hh | 0, this.Hl | 0, m | 0, g | 0), this.set(r, i, o, s, a, c, l, d, u, f, p, h, y, w, m, g);
  }
  roundClean() {
    jn(Sn, _n);
  }
  destroy() {
    jn(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
};
const Tl = /* @__PURE__ */ kl(() => new _1()), Au = /* @__PURE__ */ kl(() => new B1());
let Zh = class extends $h {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, Th(t);
    const r = xl(n);
    if (this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const i = this.blockLen, o = new Uint8Array(i);
    o.set(r.length > i ? t.create().update(r).digest() : r);
    for (let s = 0; s < o.length; s++)
      o[s] ^= 54;
    this.iHash.update(o), this.oHash = t.create();
    for (let s = 0; s < o.length; s++)
      o[s] ^= 106;
    this.oHash.update(o), jn(o);
  }
  update(t) {
    return us(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    us(this), et(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.oHash.outputLen);
    return this.digestInto(t), t;
  }
  _cloneInto(t) {
    t || (t = Object.create(Object.getPrototypeOf(this), {}));
    const { oHash: n, iHash: r, finished: i, destroyed: o, blockLen: s, outputLen: a } = this;
    return t = t, t.finished = i, t.destroyed = o, t.blockLen = s, t.outputLen = a, t.oHash = n._cloneInto(t.oHash), t.iHash = r._cloneInto(t.iHash), t;
  }
  clone() {
    return this._cloneInto();
  }
  destroy() {
    this.destroyed = !0, this.oHash.destroy(), this.iHash.destroy();
  }
};
const ps = (e, t, n) => new Zh(e, t).update(n).digest();
ps.create = (e, t) => new Zh(e, t);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Zr = BigInt(0), ir = BigInt(1);
function hs(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function Da(e, t) {
  const n = jh(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function Yh(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function za(e, t) {
  Yh(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = Ji(e), s = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: s };
}
function Su(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: s } = n;
  let a = Number(e & i), c = e >> s;
  a > r && (a -= o, c += ir);
  const l = t * r, d = l + Math.abs(a) - 1, u = a === 0, f = a < 0, p = t % 2 !== 0;
  return { nextN: c, offset: d, isZero: u, isNeg: f, isNegF: p, offsetF: l };
}
function P1(e, t) {
  if (!Array.isArray(e))
    throw new Error("array expected");
  e.forEach((n, r) => {
    if (!(n instanceof t))
      throw new Error("invalid point at index " + r);
  });
}
function $1(e, t) {
  if (!Array.isArray(e))
    throw new Error("array of scalars expected");
  e.forEach((n, r) => {
    if (!t.isValid(n))
      throw new Error("invalid scalar at index " + r);
  });
}
const Ma = /* @__PURE__ */ new WeakMap(), Xh = /* @__PURE__ */ new WeakMap();
function Ka(e) {
  return Xh.get(e) || 1;
}
function _u(e) {
  if (e !== Zr)
    throw new Error("invalid wNAF");
}
class O1 {
  // Parametrized with a given Point class (not individual point)
  constructor(t, n) {
    this.BASE = t.BASE, this.ZERO = t.ZERO, this.Fn = t.Fn, this.bits = n;
  }
  // non-const time multiplication ladder
  _unsafeLadder(t, n, r = this.ZERO) {
    let i = t;
    for (; n > Zr; )
      n & ir && (r = r.add(i)), i = i.double(), n >>= ir;
    return r;
  }
  /**
   * Creates a wNAF precomputation window. Used for caching.
   * Default window size is set by `utils.precompute()` and is equal to 8.
   * Number of precomputed points depends on the curve size:
   * 2^(𝑊−1) * (Math.ceil(𝑛 / 𝑊) + 1), where:
   * - 𝑊 is the window size
   * - 𝑛 is the bitlength of the curve order.
   * For a 256-bit curve and window size 8, the number of precomputed points is 128 * 33 = 4224.
   * @param point Point instance
   * @param W window size
   * @returns precomputed point tables flattened to a single array
   */
  precomputeWindow(t, n) {
    const { windows: r, windowSize: i } = za(n, this.bits), o = [];
    let s = t, a = s;
    for (let c = 0; c < r; c++) {
      a = s, o.push(a);
      for (let l = 1; l < i; l++)
        a = a.add(s), o.push(a);
      s = a.double();
    }
    return o;
  }
  /**
   * Implements ec multiplication using precomputed tables and w-ary non-adjacent form.
   * More compact implementation:
   * https://github.com/paulmillr/noble-secp256k1/blob/47cb1669b6e506ad66b35fe7d76132ae97465da2/index.ts#L502-L541
   * @returns real and fake (for const-time) points
   */
  wNAF(t, n, r) {
    if (!this.Fn.isValid(r))
      throw new Error("invalid scalar");
    let i = this.ZERO, o = this.BASE;
    const s = za(t, this.bits);
    for (let a = 0; a < s.windows; a++) {
      const { nextN: c, offset: l, isZero: d, isNeg: u, isNegF: f, offsetF: p } = Su(r, a, s);
      r = c, d ? o = o.add(hs(f, n[p])) : i = i.add(hs(u, n[l]));
    }
    return _u(r), { p: i, f: o };
  }
  /**
   * Implements ec unsafe (non const-time) multiplication using precomputed tables and w-ary non-adjacent form.
   * @param acc accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = za(t, this.bits);
    for (let s = 0; s < o.windows && r !== Zr; s++) {
      const { nextN: a, offset: c, isZero: l, isNeg: d } = Su(r, s, o);
      if (r = a, !l) {
        const u = n[c];
        i = i.add(d ? u.negate() : u);
      }
    }
    return _u(r), i;
  }
  getPrecomputes(t, n, r) {
    let i = Ma.get(n);
    return i || (i = this.precomputeWindow(n, t), t !== 1 && (typeof r == "function" && (i = r(i)), Ma.set(n, i))), i;
  }
  cached(t, n, r) {
    const i = Ka(t);
    return this.wNAF(i, this.getPrecomputes(i, t, r), n);
  }
  unsafe(t, n, r, i) {
    const o = Ka(t);
    return o === 1 ? this._unsafeLadder(t, n, i) : this.wNAFUnsafe(o, this.getPrecomputes(o, t, r), n, i);
  }
  // We calculate precomputes for elliptic curve point multiplication
  // using windowed method. This specifies window size and
  // stores precomputed values. Usually only base point would be precomputed.
  createCache(t, n) {
    Yh(n, this.bits), Xh.set(t, n), Ma.delete(t);
  }
  hasCache(t) {
    return Ka(t) !== 1;
  }
}
function C1(e, t, n, r) {
  let i = t, o = e.ZERO, s = e.ZERO;
  for (; n > Zr || r > Zr; )
    n & ir && (o = o.add(i)), r & ir && (s = s.add(i)), i = i.double(), n >>= ir, r >>= ir;
  return { p1: o, p2: s };
}
function R1(e, t, n, r) {
  P1(n, e), $1(r, t);
  const i = n.length, o = r.length;
  if (i !== o)
    throw new Error("arrays of points and scalars must have equal length");
  const s = e.ZERO, a = Hh(BigInt(i));
  let c = 1;
  a > 12 ? c = a - 3 : a > 4 ? c = a - 2 : a > 0 && (c = 2);
  const l = Ji(c), d = new Array(Number(l) + 1).fill(s), u = Math.floor((t.BITS - 1) / c) * c;
  let f = s;
  for (let p = u; p >= 0; p -= c) {
    d.fill(s);
    for (let y = 0; y < o; y++) {
      const w = r[y], m = Number(w >> BigInt(p) & l);
      d[m] = d[m].add(n[y]);
    }
    let h = s;
    for (let y = d.length - 1, w = s; y > 0; y--)
      w = w.add(d[y]), h = h.add(w);
    if (f = f.add(h), p !== 0)
      for (let y = 0; y < c; y++)
        f = f.double();
  }
  return f;
}
function Iu(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return u1(t), t;
  } else
    return Qi(e, { isLE: n });
}
function L1(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const l = t[c];
    if (!(typeof l == "bigint" && l > Zr))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = Iu(t.p, n.Fp, r), o = Iu(t.n, n.Fn, r), a = ["Gx", "Gy", "a", "b"];
  for (const c of a)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Tu = (e, t) => (e + (e >= 0 ? t : -t) / Jh) / t;
function H1(e, t, n) {
  const [[r, i], [o, s]] = t, a = Tu(s * e, n), c = Tu(-i * e, n);
  let l = e - a * r - c * o, d = -a * i - c * s;
  const u = l < nn, f = d < nn;
  u && (l = -l), f && (d = -d);
  const p = Ji(Math.ceil(Hh(n) / 2)) + Kr;
  if (l < nn || l >= p || d < nn || d >= p)
    throw new Error("splitScalar (endomorphism): failed, k=" + e);
  return { k1neg: u, k1: l, k2neg: f, k2: d };
}
function Tc(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function Fa(e, t) {
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return fs(n.lowS, "lowS"), fs(n.prehash, "prehash"), n.format !== void 0 && Tc(n.format), n;
}
class N1 extends Error {
  constructor(t = "") {
    super(t);
  }
}
const en = {
  // asn.1 DER encoding utils
  Err: N1,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = en;
      if (e < 0 || e > 256)
        throw new n("tlv.encode: wrong tag");
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = mo(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? mo(i.length / 2 | 128) : "";
      return mo(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = en;
      let r = 0;
      if (e < 0 || e > 256)
        throw new n("tlv.encode: wrong tag");
      if (t.length < 2 || t[r++] !== e)
        throw new n("tlv.decode: wrong tlv");
      const i = t[r++], o = !!(i & 128);
      let s = 0;
      if (!o)
        s = i;
      else {
        const c = i & 127;
        if (!c)
          throw new n("tlv.decode(long): indefinite length not supported");
        if (c > 4)
          throw new n("tlv.decode(long): byte length is too big");
        const l = t.subarray(r, r + c);
        if (l.length !== c)
          throw new n("tlv.decode: length bytes not complete");
        if (l[0] === 0)
          throw new n("tlv.decode(long): zero leftmost byte");
        for (const d of l)
          s = s << 8 | d;
        if (r += c, s < 128)
          throw new n("tlv.decode(long): not minimal encoding");
      }
      const a = t.subarray(r, r + s);
      if (a.length !== s)
        throw new n("tlv.decode: wrong value length");
      return { v: a, l: t.subarray(r + s) };
    }
  },
  // https://crypto.stackexchange.com/a/57734 Leftmost bit of first byte is 'negative' flag,
  // since we always use positive integers here. It must always be empty:
  // - add zero byte if exists
  // - if next byte doesn't have a flag, leading zero is not allowed (minimal encoding)
  _int: {
    encode(e) {
      const { Err: t } = en;
      if (e < nn)
        throw new t("integer: negative integers are not allowed");
      let n = mo(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = en;
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return ia(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = en, i = Ye("signature", e), { v: o, l: s } = r.decode(48, i);
    if (s.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: a, l: c } = r.decode(2, o), { v: l, l: d } = r.decode(2, c);
    if (d.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(a), s: n.decode(l) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = en, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
}, nn = BigInt(0), Kr = BigInt(1), Jh = BigInt(2), ko = BigInt(3), U1 = BigInt(4);
function Hr(e, t) {
  const { BYTES: n } = e;
  let r;
  if (typeof t == "bigint")
    r = t;
  else {
    let i = Ye("private key", t);
    try {
      r = e.fromBytes(i);
    } catch {
      throw new Error(`invalid private key: expected ui8a of size ${n}, got ${typeof t}`);
    }
  }
  if (!e.isValidNot0(r))
    throw new Error("invalid private key: out of range [1..N-1]");
  return r;
}
function D1(e, t = {}) {
  const n = L1("weierstrass", e, t), { Fp: r, Fn: i } = n;
  let o = n.CURVE;
  const { h: s, n: a } = o;
  Sl(t, {}, {
    allowInfinityPoint: "boolean",
    clearCofactor: "function",
    isTorsionFree: "function",
    fromBytes: "function",
    toBytes: "function",
    endo: "object",
    wrapPrivateKey: "boolean"
  });
  const { endo: c } = t;
  if (c && (!r.is0(o.a) || typeof c.beta != "bigint" || !Array.isArray(c.basises)))
    throw new Error('invalid endo: expected "beta": bigint and "basises": array');
  const l = ew(r, i);
  function d() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function u(x, k, v) {
    const { x: b, y: _ } = k.toAffine(), P = r.toBytes(b);
    if (fs(v, "isCompressed"), v) {
      d();
      const A = !r.isOdd(_);
      return lt(Qh(A), P);
    } else
      return lt(Uint8Array.of(4), P, r.toBytes(_));
  }
  function f(x) {
    nr(x, void 0, "Point");
    const { publicKey: k, publicKeyUncompressed: v } = l, b = x.length, _ = x[0], P = x.subarray(1);
    if (b === k && (_ === 2 || _ === 3)) {
      const A = r.fromBytes(P);
      if (!r.isValid(A))
        throw new Error("bad point: is not on curve, wrong x");
      const I = y(A);
      let $;
      try {
        $ = r.sqrt(I);
      } catch (F) {
        const D = F instanceof Error ? ": " + F.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + D);
      }
      d();
      const C = r.isOdd($);
      return (_ & 1) === 1 !== C && ($ = r.neg($)), { x: A, y: $ };
    } else if (b === v && _ === 4) {
      const A = r.BYTES, I = r.fromBytes(P.subarray(0, A)), $ = r.fromBytes(P.subarray(A, A * 2));
      if (!w(I, $))
        throw new Error("bad point: is not on curve");
      return { x: I, y: $ };
    } else
      throw new Error(`bad point: got length ${b}, expected compressed=${k} or uncompressed=${v}`);
  }
  const p = t.toBytes || u, h = t.fromBytes || f;
  function y(x) {
    const k = r.sqr(x), v = r.mul(k, x);
    return r.add(r.add(v, r.mul(x, o.a)), o.b);
  }
  function w(x, k) {
    const v = r.sqr(k), b = y(x);
    return r.eql(v, b);
  }
  if (!w(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const m = r.mul(r.pow(o.a, ko), U1), g = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(m, g)))
    throw new Error("bad curve params: a or b");
  function E(x, k, v = !1) {
    if (!r.isValid(k) || v && r.is0(k))
      throw new Error(`bad point coordinate ${x}`);
    return k;
  }
  function O(x) {
    if (!(x instanceof T))
      throw new Error("ProjectivePoint expected");
  }
  function B(x) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return H1(x, c.basises, i.ORDER);
  }
  const L = mu((x, k) => {
    const { X: v, Y: b, Z: _ } = x;
    if (r.eql(_, r.ONE))
      return { x: v, y: b };
    const P = x.is0();
    k == null && (k = P ? r.ONE : r.inv(_));
    const A = r.mul(v, k), I = r.mul(b, k), $ = r.mul(_, k);
    if (P)
      return { x: r.ZERO, y: r.ZERO };
    if (!r.eql($, r.ONE))
      throw new Error("invZ was invalid");
    return { x: A, y: I };
  }), H = mu((x) => {
    if (x.is0()) {
      if (t.allowInfinityPoint && !r.is0(x.Y))
        return;
      throw new Error("bad point: ZERO");
    }
    const { x: k, y: v } = x.toAffine();
    if (!r.isValid(k) || !r.isValid(v))
      throw new Error("bad point: x or y not field elements");
    if (!w(k, v))
      throw new Error("bad point: equation left != right");
    if (!x.isTorsionFree())
      throw new Error("bad point: not in prime-order subgroup");
    return !0;
  });
  function R(x, k, v, b, _) {
    return v = new T(r.mul(v.X, x), v.Y, v.Z), k = hs(b, k), v = hs(_, v), k.add(v);
  }
  class T {
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    constructor(k, v, b) {
      this.X = E("x", k), this.Y = E("y", v, !0), this.Z = E("z", b), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(k) {
      const { x: v, y: b } = k || {};
      if (!k || !r.isValid(v) || !r.isValid(b))
        throw new Error("invalid affine point");
      if (k instanceof T)
        throw new Error("projective point not allowed");
      return r.is0(v) && r.is0(b) ? T.ZERO : new T(v, b, r.ONE);
    }
    static fromBytes(k) {
      const v = T.fromAffine(h(nr(k, void 0, "point")));
      return v.assertValidity(), v;
    }
    static fromHex(k) {
      return T.fromBytes(Ye("pointHex", k));
    }
    get x() {
      return this.toAffine().x;
    }
    get y() {
      return this.toAffine().y;
    }
    /**
     *
     * @param windowSize
     * @param isLazy true will defer table computation until the first multiplication
     * @returns
     */
    precompute(k = 8, v = !0) {
      return z.createCache(this, k), v || this.multiply(ko), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      H(this);
    }
    hasEvenY() {
      const { y: k } = this.toAffine();
      if (!r.isOdd)
        throw new Error("Field doesn't support isOdd");
      return !r.isOdd(k);
    }
    /** Compare one point to another. */
    equals(k) {
      O(k);
      const { X: v, Y: b, Z: _ } = this, { X: P, Y: A, Z: I } = k, $ = r.eql(r.mul(v, I), r.mul(P, _)), C = r.eql(r.mul(b, I), r.mul(A, _));
      return $ && C;
    }
    /** Flips point to one corresponding to (x, -y) in Affine coordinates. */
    negate() {
      return new T(this.X, r.neg(this.Y), this.Z);
    }
    // Renes-Costello-Batina exception-free doubling formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 3
    // Cost: 8M + 3S + 3*a + 2*b3 + 15add.
    double() {
      const { a: k, b: v } = o, b = r.mul(v, ko), { X: _, Y: P, Z: A } = this;
      let I = r.ZERO, $ = r.ZERO, C = r.ZERO, U = r.mul(_, _), F = r.mul(P, P), D = r.mul(A, A), K = r.mul(_, P);
      return K = r.add(K, K), C = r.mul(_, A), C = r.add(C, C), I = r.mul(k, C), $ = r.mul(b, D), $ = r.add(I, $), I = r.sub(F, $), $ = r.add(F, $), $ = r.mul(I, $), I = r.mul(K, I), C = r.mul(b, C), D = r.mul(k, D), K = r.sub(U, D), K = r.mul(k, K), K = r.add(K, C), C = r.add(U, U), U = r.add(C, U), U = r.add(U, D), U = r.mul(U, K), $ = r.add($, U), D = r.mul(P, A), D = r.add(D, D), U = r.mul(D, K), I = r.sub(I, U), C = r.mul(D, F), C = r.add(C, C), C = r.add(C, C), new T(I, $, C);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(k) {
      O(k);
      const { X: v, Y: b, Z: _ } = this, { X: P, Y: A, Z: I } = k;
      let $ = r.ZERO, C = r.ZERO, U = r.ZERO;
      const F = o.a, D = r.mul(o.b, ko);
      let K = r.mul(v, P), j = r.mul(b, A), q = r.mul(_, I), M = r.add(v, b), W = r.add(P, A);
      M = r.mul(M, W), W = r.add(K, j), M = r.sub(M, W), W = r.add(v, _);
      let G = r.add(P, I);
      return W = r.mul(W, G), G = r.add(K, q), W = r.sub(W, G), G = r.add(b, _), $ = r.add(A, I), G = r.mul(G, $), $ = r.add(j, q), G = r.sub(G, $), U = r.mul(F, W), $ = r.mul(D, q), U = r.add($, U), $ = r.sub(j, U), U = r.add(j, U), C = r.mul($, U), j = r.add(K, K), j = r.add(j, K), q = r.mul(F, q), W = r.mul(D, W), j = r.add(j, q), q = r.sub(K, q), q = r.mul(F, q), W = r.add(W, q), K = r.mul(j, W), C = r.add(C, K), K = r.mul(G, W), $ = r.mul(M, $), $ = r.sub($, K), K = r.mul(M, j), U = r.mul(G, U), U = r.add(U, K), new T($, C, U);
    }
    subtract(k) {
      return this.add(k.negate());
    }
    is0() {
      return this.equals(T.ZERO);
    }
    /**
     * Constant time multiplication.
     * Uses wNAF method. Windowed method may be 10% faster,
     * but takes 2x longer to generate and consumes 2x memory.
     * Uses precomputes when available.
     * Uses endomorphism for Koblitz curves.
     * @param scalar by which the point would be multiplied
     * @returns New point
     */
    multiply(k) {
      const { endo: v } = t;
      if (!i.isValidNot0(k))
        throw new Error("invalid scalar: out of range");
      let b, _;
      const P = (A) => z.cached(this, A, (I) => Da(T, I));
      if (v) {
        const { k1neg: A, k1: I, k2neg: $, k2: C } = B(k), { p: U, f: F } = P(I), { p: D, f: K } = P(C);
        _ = F.add(K), b = R(v.beta, U, D, A, $);
      } else {
        const { p: A, f: I } = P(k);
        b = A, _ = I;
      }
      return Da(T, [b, _])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(k) {
      const { endo: v } = t, b = this;
      if (!i.isValid(k))
        throw new Error("invalid scalar: out of range");
      if (k === nn || b.is0())
        return T.ZERO;
      if (k === Kr)
        return b;
      if (z.hasCache(this))
        return this.multiply(k);
      if (v) {
        const { k1neg: _, k1: P, k2neg: A, k2: I } = B(k), { p1: $, p2: C } = C1(T, b, P, I);
        return R(v.beta, $, C, _, A);
      } else
        return z.unsafe(b, k);
    }
    multiplyAndAddUnsafe(k, v, b) {
      const _ = this.multiplyUnsafe(v).add(k.multiplyUnsafe(b));
      return _.is0() ? void 0 : _;
    }
    /**
     * Converts Projective point to affine (x, y) coordinates.
     * @param invertedZ Z^-1 (inverted zero) - optional, precomputation is useful for invertBatch
     */
    toAffine(k) {
      return L(this, k);
    }
    /**
     * Checks whether Point is free of torsion elements (is in prime subgroup).
     * Always torsion-free for cofactor=1 curves.
     */
    isTorsionFree() {
      const { isTorsionFree: k } = t;
      return s === Kr ? !0 : k ? k(T, this) : z.unsafe(this, a).is0();
    }
    clearCofactor() {
      const { clearCofactor: k } = t;
      return s === Kr ? this : k ? k(T, this) : this.multiplyUnsafe(s);
    }
    isSmallOrder() {
      return this.multiplyUnsafe(s).is0();
    }
    toBytes(k = !0) {
      return fs(k, "isCompressed"), this.assertValidity(), p(T, this, k);
    }
    toHex(k = !0) {
      return lr(this.toBytes(k));
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
    // TODO: remove
    get px() {
      return this.X;
    }
    get py() {
      return this.X;
    }
    get pz() {
      return this.Z;
    }
    toRawBytes(k = !0) {
      return this.toBytes(k);
    }
    _setWindowSize(k) {
      this.precompute(k);
    }
    static normalizeZ(k) {
      return Da(T, k);
    }
    static msm(k, v) {
      return R1(T, i, k, v);
    }
    static fromPrivateKey(k) {
      return T.BASE.multiply(Hr(i, k));
    }
  }
  T.BASE = new T(o.Gx, o.Gy, r.ONE), T.ZERO = new T(r.ZERO, r.ONE, r.ZERO), T.Fp = r, T.Fn = i;
  const N = i.BITS, z = new O1(T, t.endo ? Math.ceil(N / 2) : N);
  return T.BASE.precompute(8), T;
}
function Qh(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function ew(e, t) {
  return {
    secretKey: t.BYTES,
    publicKey: 1 + e.BYTES,
    publicKeyUncompressed: 1 + 2 * e.BYTES,
    publicKeyHasPrefix: !0,
    signature: 2 * t.BYTES
  };
}
function z1(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes || Oh, i = Object.assign(ew(e.Fp, n), { seed: Wh(n.ORDER) });
  function o(p) {
    try {
      return !!Hr(n, p);
    } catch {
      return !1;
    }
  }
  function s(p, h) {
    const { publicKey: y, publicKeyUncompressed: w } = i;
    try {
      const m = p.length;
      return h === !0 && m !== y || h === !1 && m !== w ? !1 : !!e.fromBytes(p);
    } catch {
      return !1;
    }
  }
  function a(p = r(i.seed)) {
    return p1(nr(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, h = !0) {
    return e.BASE.multiply(Hr(n, p)).toBytes(h);
  }
  function l(p) {
    const h = a(p);
    return { secretKey: h, publicKey: c(h) };
  }
  function d(p) {
    if (typeof p == "bigint")
      return !1;
    if (p instanceof e)
      return !0;
    const { secretKey: h, publicKey: y, publicKeyUncompressed: w } = i;
    if (n.allowedLengths || h === y)
      return;
    const m = Ye("key", p).length;
    return m === y || m === w;
  }
  function u(p, h, y = !0) {
    if (d(p) === !0)
      throw new Error("first arg must be private key");
    if (d(h) === !1)
      throw new Error("second arg must be public key");
    const w = Hr(n, p);
    return e.fromHex(h).multiply(w).toBytes(y);
  }
  return Object.freeze({ getPublicKey: c, getSharedSecret: u, keygen: l, Point: e, utils: {
    isValidSecretKey: o,
    isValidPublicKey: s,
    randomSecretKey: a,
    // TODO: remove
    isValidPrivateKey: o,
    randomPrivateKey: a,
    normPrivateKeyToScalar: (p) => Hr(n, p),
    precompute(p = 8, h = e.BASE) {
      return h.precompute(p, !1);
    }
  }, lengths: i });
}
function M1(e, t, n = {}) {
  Th(t), Sl(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  });
  const r = n.randomBytes || Oh, i = n.hmac || ((v, ...b) => ps(t, v, lt(...b))), { Fp: o, Fn: s } = e, { ORDER: a, BITS: c } = s, { keygen: l, getPublicKey: d, getSharedSecret: u, utils: f, lengths: p } = z1(e, n), h = {
    prehash: !1,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !1,
    format: void 0,
    //'compact' as ECDSASigFormat,
    extraEntropy: !1
  }, y = "compact";
  function w(v) {
    const b = a >> Kr;
    return v > b;
  }
  function m(v, b) {
    if (!s.isValidNot0(b))
      throw new Error(`invalid signature ${v}: out of range 1..Point.Fn.ORDER`);
    return b;
  }
  function g(v, b) {
    Tc(b);
    const _ = p.signature, P = b === "compact" ? _ : b === "recovered" ? _ + 1 : void 0;
    return nr(v, P, `${b} signature`);
  }
  class E {
    constructor(b, _, P) {
      this.r = m("r", b), this.s = m("s", _), P != null && (this.recovery = P), Object.freeze(this);
    }
    static fromBytes(b, _ = y) {
      g(b, _);
      let P;
      if (_ === "der") {
        const { r: C, s: U } = en.toSig(nr(b));
        return new E(C, U);
      }
      _ === "recovered" && (P = b[0], _ = "compact", b = b.subarray(1));
      const A = s.BYTES, I = b.subarray(0, A), $ = b.subarray(A, A * 2);
      return new E(s.fromBytes(I), s.fromBytes($), P);
    }
    static fromHex(b, _) {
      return this.fromBytes(Li(b), _);
    }
    addRecoveryBit(b) {
      return new E(this.r, this.s, b);
    }
    recoverPublicKey(b) {
      const _ = o.ORDER, { r: P, s: A, recovery: I } = this;
      if (I == null || ![0, 1, 2, 3].includes(I))
        throw new Error("recovery id invalid");
      if (a * Jh < _ && I > 1)
        throw new Error("recovery id is ambiguous for h>1 curve");
      const C = I === 2 || I === 3 ? P + a : P;
      if (!o.isValid(C))
        throw new Error("recovery id 2 or 3 invalid");
      const U = o.toBytes(C), F = e.fromBytes(lt(Qh((I & 1) === 0), U)), D = s.inv(C), K = B(Ye("msgHash", b)), j = s.create(-K * D), q = s.create(A * D), M = e.BASE.multiplyUnsafe(j).add(F.multiplyUnsafe(q));
      if (M.is0())
        throw new Error("point at infinify");
      return M.assertValidity(), M;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return w(this.s);
    }
    toBytes(b = y) {
      if (Tc(b), b === "der")
        return Li(en.hexFromSig(this));
      const _ = s.toBytes(this.r), P = s.toBytes(this.s);
      if (b === "recovered") {
        if (this.recovery == null)
          throw new Error("recovery bit must be present");
        return lt(Uint8Array.of(this.recovery), _, P);
      }
      return lt(_, P);
    }
    toHex(b) {
      return lr(this.toBytes(b));
    }
    // TODO: remove
    assertValidity() {
    }
    static fromCompact(b) {
      return E.fromBytes(Ye("sig", b), "compact");
    }
    static fromDER(b) {
      return E.fromBytes(Ye("sig", b), "der");
    }
    normalizeS() {
      return this.hasHighS() ? new E(this.r, s.neg(this.s), this.recovery) : this;
    }
    toDERRawBytes() {
      return this.toBytes("der");
    }
    toDERHex() {
      return lr(this.toBytes("der"));
    }
    toCompactRawBytes() {
      return this.toBytes("compact");
    }
    toCompactHex() {
      return lr(this.toBytes("compact"));
    }
  }
  const O = n.bits2int || function(b) {
    if (b.length > 8192)
      throw new Error("input is too large");
    const _ = ia(b), P = b.length * 8 - c;
    return P > 0 ? _ >> BigInt(P) : _;
  }, B = n.bits2int_modN || function(b) {
    return s.create(O(b));
  }, L = Ji(c);
  function H(v) {
    return r1("num < 2^" + c, v, nn, L), s.toBytes(v);
  }
  function R(v, b) {
    return nr(v, void 0, "message"), b ? nr(t(v), void 0, "prehashed message") : v;
  }
  function T(v, b, _) {
    if (["recovered", "canonical"].some((j) => j in _))
      throw new Error("sign() legacy options not supported");
    const { lowS: P, prehash: A, extraEntropy: I } = Fa(_, h);
    v = R(v, A);
    const $ = B(v), C = Hr(s, b), U = [H(C), H($)];
    if (I != null && I !== !1) {
      const j = I === !0 ? r(p.secretKey) : I;
      U.push(Ye("extraEntropy", j));
    }
    const F = lt(...U), D = $;
    function K(j) {
      const q = O(j);
      if (!s.isValidNot0(q))
        return;
      const M = s.inv(q), W = e.BASE.multiply(q).toAffine(), G = s.create(W.x);
      if (G === nn)
        return;
      const re = s.create(M * s.create(D + G * C));
      if (re === nn)
        return;
      let ne = (W.x === G ? 0 : 2) | Number(W.y & Kr), xe = re;
      return P && w(re) && (xe = s.neg(re), ne ^= 1), new E(G, xe, ne);
    }
    return { seed: F, k2sig: K };
  }
  function N(v, b, _ = {}) {
    v = Ye("message", v);
    const { seed: P, k2sig: A } = T(v, b, _);
    return i1(t.outputLen, s.BYTES, i)(P, A);
  }
  function z(v) {
    let b;
    const _ = typeof v == "string" || ra(v), P = !_ && v !== null && typeof v == "object" && typeof v.r == "bigint" && typeof v.s == "bigint";
    if (!_ && !P)
      throw new Error("invalid signature, expected Uint8Array, hex string or Signature instance");
    if (P)
      b = new E(v.r, v.s);
    else if (_) {
      try {
        b = E.fromBytes(Ye("sig", v), "der");
      } catch (A) {
        if (!(A instanceof en.Err))
          throw A;
      }
      if (!b)
        try {
          b = E.fromBytes(Ye("sig", v), "compact");
        } catch {
          return !1;
        }
    }
    return b || !1;
  }
  function x(v, b, _, P = {}) {
    const { lowS: A, prehash: I, format: $ } = Fa(P, h);
    if (_ = Ye("publicKey", _), b = R(Ye("message", b), I), "strict" in P)
      throw new Error("options.strict was renamed to lowS");
    const C = $ === void 0 ? z(v) : E.fromBytes(Ye("sig", v), $);
    if (C === !1)
      return !1;
    try {
      const U = e.fromBytes(_);
      if (A && C.hasHighS())
        return !1;
      const { r: F, s: D } = C, K = B(b), j = s.inv(D), q = s.create(K * j), M = s.create(F * j), W = e.BASE.multiplyUnsafe(q).add(U.multiplyUnsafe(M));
      return W.is0() ? !1 : s.create(W.x) === F;
    } catch {
      return !1;
    }
  }
  function k(v, b, _ = {}) {
    const { prehash: P } = Fa(_, h);
    return b = R(b, P), E.fromBytes(v, "recovered").recoverPublicKey(b).toBytes();
  }
  return Object.freeze({
    keygen: l,
    getPublicKey: d,
    getSharedSecret: u,
    utils: f,
    lengths: p,
    Point: e,
    sign: N,
    verify: x,
    recoverPublicKey: k,
    Signature: E,
    hash: t
  });
}
function K1(e) {
  const t = {
    a: e.a,
    b: e.b,
    p: e.Fp.ORDER,
    n: e.n,
    h: e.h,
    Gx: e.Gx,
    Gy: e.Gy
  }, n = e.Fp;
  let r = e.allowedPrivateKeyLengths ? Array.from(new Set(e.allowedPrivateKeyLengths.map((s) => Math.ceil(s / 2)))) : void 0;
  const i = Qi(t.n, {
    BITS: e.nBitLength,
    allowedLengths: r,
    modFromBytes: e.wrapPrivateKey
  }), o = {
    Fp: n,
    Fn: i,
    allowInfinityPoint: e.allowInfinityPoint,
    endo: e.endo,
    isTorsionFree: e.isTorsionFree,
    clearCofactor: e.clearCofactor,
    fromBytes: e.fromBytes,
    toBytes: e.toBytes
  };
  return { CURVE: t, curveOpts: o };
}
function F1(e) {
  const { CURVE: t, curveOpts: n } = K1(e), r = {
    hmac: e.hmac,
    randomBytes: e.randomBytes,
    lowS: e.lowS,
    bits2int: e.bits2int,
    bits2int_modN: e.bits2int_modN
  };
  return { CURVE: t, curveOpts: n, hash: e.hash, ecdsaOpts: r };
}
function j1(e, t) {
  const n = t.Point;
  return Object.assign({}, t, {
    ProjectivePoint: n,
    CURVE: Object.assign({}, e, Vh(n.Fn.ORDER, n.Fn.BITS))
  });
}
function V1(e) {
  const { CURVE: t, curveOpts: n, hash: r, ecdsaOpts: i } = F1(e), o = D1(t, n), s = M1(o, r, i);
  return j1(e, s);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function q1(e, t) {
  const n = (r) => V1({ ...e, hash: r });
  return { ...n(t), create: n };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Bl = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, W1 = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, Bu = /* @__PURE__ */ BigInt(2);
function G1(e) {
  const t = Bl.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), s = BigInt(23), a = BigInt(44), c = BigInt(88), l = e * e * e % t, d = l * l * e % t, u = ot(d, n, t) * d % t, f = ot(u, n, t) * d % t, p = ot(f, Bu, t) * l % t, h = ot(p, i, t) * p % t, y = ot(h, o, t) * h % t, w = ot(y, a, t) * y % t, m = ot(w, c, t) * w % t, g = ot(m, a, t) * y % t, E = ot(g, n, t) * d % t, O = ot(E, s, t) * h % t, B = ot(O, r, t) * l % t, L = ot(B, Bu, t);
  if (!Bc.eql(Bc.sqr(L), e))
    throw new Error("Cannot find square root");
  return L;
}
const Bc = Qi(Bl.p, { sqrt: G1 }), Jt = q1({ ...Bl, Fp: Bc, lowS: !0, endo: W1 }, Tl), Z1 = /* @__PURE__ */ Uint8Array.from([
  7,
  4,
  13,
  1,
  10,
  6,
  15,
  3,
  12,
  0,
  9,
  5,
  2,
  14,
  11,
  8
]), tw = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), Y1 = tw.map((e) => (9 * e + 5) % 16), nw = /* @__PURE__ */ (() => {
  const n = [[tw], [Y1]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => Z1[o]));
  return n;
})(), rw = nw[0], iw = nw[1], ow = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), X1 = /* @__PURE__ */ rw.map((e, t) => e.map((n) => ow[t][n])), J1 = /* @__PURE__ */ iw.map((e, t) => e.map((n) => ow[t][n])), Q1 = /* @__PURE__ */ Uint32Array.from([
  0,
  1518500249,
  1859775393,
  2400959708,
  2840853838
]), ex = /* @__PURE__ */ Uint32Array.from([
  1352829926,
  1548603684,
  1836072691,
  2053994217,
  0
]);
function Pu(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const Eo = /* @__PURE__ */ new Uint32Array(16);
class tx extends Il {
  constructor() {
    super(64, 20, 8, !0), this.h0 = 1732584193, this.h1 = -271733879, this.h2 = -1732584194, this.h3 = 271733878, this.h4 = -1009589776;
  }
  get() {
    const { h0: t, h1: n, h2: r, h3: i, h4: o } = this;
    return [t, n, r, i, o];
  }
  set(t, n, r, i, o) {
    this.h0 = t | 0, this.h1 = n | 0, this.h2 = r | 0, this.h3 = i | 0, this.h4 = o | 0;
  }
  process(t, n) {
    for (let p = 0; p < 16; p++, n += 4)
      Eo[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, s = o, a = this.h2 | 0, c = a, l = this.h3 | 0, d = l, u = this.h4 | 0, f = u;
    for (let p = 0; p < 5; p++) {
      const h = 4 - p, y = Q1[p], w = ex[p], m = rw[p], g = iw[p], E = X1[p], O = J1[p];
      for (let B = 0; B < 16; B++) {
        const L = go(r + Pu(p, o, a, l) + Eo[m[B]] + y, E[B]) + u | 0;
        r = u, u = l, l = go(a, 10) | 0, a = o, o = L;
      }
      for (let B = 0; B < 16; B++) {
        const L = go(i + Pu(h, s, c, d) + Eo[g[B]] + w, O[B]) + f | 0;
        i = f, f = d, d = go(c, 10) | 0, c = s, s = L;
      }
    }
    this.set(this.h1 + a + d | 0, this.h2 + l + f | 0, this.h3 + u + i | 0, this.h4 + r + s | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    jn(Eo);
  }
  destroy() {
    this.destroyed = !0, jn(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const nx = /* @__PURE__ */ kl(() => new tx());
/*! scure-base - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function Hi(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function sw(e, t) {
  return Array.isArray(t) ? t.length === 0 ? !0 : e ? t.every((n) => typeof n == "string") : t.every((n) => Number.isSafeInteger(n)) : !1;
}
function aw(e) {
  if (typeof e != "function")
    throw new Error("function expected");
  return !0;
}
function Yr(e, t) {
  if (typeof t != "string")
    throw new Error(`${e}: string expected`);
  return !0;
}
function oi(e) {
  if (!Number.isSafeInteger(e))
    throw new Error(`invalid integer: ${e}`);
}
function ws(e) {
  if (!Array.isArray(e))
    throw new Error("array expected");
}
function ys(e, t) {
  if (!sw(!0, t))
    throw new Error(`${e}: array of strings expected`);
}
function Pl(e, t) {
  if (!sw(!1, t))
    throw new Error(`${e}: array of numbers expected`);
}
// @__NO_SIDE_EFFECTS__
function oa(...e) {
  const t = (o) => o, n = (o, s) => (a) => o(s(a)), r = e.map((o) => o.encode).reduceRight(n, t), i = e.map((o) => o.decode).reduce(n, t);
  return { encode: r, decode: i };
}
// @__NO_SIDE_EFFECTS__
function $l(e) {
  const t = typeof e == "string" ? e.split("") : e, n = t.length;
  ys("alphabet", t);
  const r = new Map(t.map((i, o) => [i, o]));
  return {
    encode: (i) => (ws(i), i.map((o) => {
      if (!Number.isSafeInteger(o) || o < 0 || o >= n)
        throw new Error(`alphabet.encode: digit index outside alphabet "${o}". Allowed: ${e}`);
      return t[o];
    })),
    decode: (i) => (ws(i), i.map((o) => {
      Yr("alphabet.decode", o);
      const s = r.get(o);
      if (s === void 0)
        throw new Error(`Unknown letter: "${o}". Allowed: ${e}`);
      return s;
    }))
  };
}
// @__NO_SIDE_EFFECTS__
function Ol(e = "") {
  return Yr("join", e), {
    encode: (t) => (ys("join.decode", t), t.join(e)),
    decode: (t) => (Yr("join.decode", t), t.split(e))
  };
}
// @__NO_SIDE_EFFECTS__
function rx(e, t = "=") {
  return oi(e), Yr("padding", t), {
    encode(n) {
      for (ys("padding.encode", n); n.length * e % 8; )
        n.push(t);
      return n;
    },
    decode(n) {
      ys("padding.decode", n);
      let r = n.length;
      if (r * e % 8)
        throw new Error("padding: invalid, string should have whole number of bytes");
      for (; r > 0 && n[r - 1] === t; r--)
        if ((r - 1) * e % 8 === 0)
          throw new Error("padding: invalid, string has too much padding");
      return n.slice(0, r);
    }
  };
}
function Pc(e, t, n) {
  if (t < 2)
    throw new Error(`convertRadix: invalid from=${t}, base cannot be less than 2`);
  if (n < 2)
    throw new Error(`convertRadix: invalid to=${n}, base cannot be less than 2`);
  if (ws(e), !e.length)
    return [];
  let r = 0;
  const i = [], o = Array.from(e, (a) => {
    if (oi(a), a < 0 || a >= t)
      throw new Error(`invalid integer: ${a}`);
    return a;
  }), s = o.length;
  for (; ; ) {
    let a = 0, c = !0;
    for (let l = r; l < s; l++) {
      const d = o[l], u = t * a, f = u + d;
      if (!Number.isSafeInteger(f) || u / t !== a || f - d !== u)
        throw new Error("convertRadix: carry overflow");
      const p = f / n;
      a = f % n;
      const h = Math.floor(p);
      if (o[l] = h, !Number.isSafeInteger(h) || h * n + a !== f)
        throw new Error("convertRadix: carry overflow");
      if (c)
        h ? c = !1 : r = l;
      else continue;
    }
    if (i.push(a), c)
      break;
  }
  for (let a = 0; a < e.length - 1 && e[a] === 0; a++)
    i.push(0);
  return i.reverse();
}
const cw = (e, t) => t === 0 ? e : cw(t, e % t), gs = /* @__NO_SIDE_EFFECTS__ */ (e, t) => e + (t - cw(e, t)), Go = /* @__PURE__ */ (() => {
  let e = [];
  for (let t = 0; t < 40; t++)
    e.push(2 ** t);
  return e;
})();
function ms(e, t, n, r) {
  if (ws(e), t <= 0 || t > 32)
    throw new Error(`convertRadix2: wrong from=${t}`);
  if (n <= 0 || n > 32)
    throw new Error(`convertRadix2: wrong to=${n}`);
  if (/* @__PURE__ */ gs(t, n) > 32)
    throw new Error(`convertRadix2: carry overflow from=${t} to=${n} carryBits=${/* @__PURE__ */ gs(t, n)}`);
  let i = 0, o = 0;
  const s = Go[t], a = Go[n] - 1, c = [];
  for (const l of e) {
    if (oi(l), l >= s)
      throw new Error(`convertRadix2: invalid data word=${l} from=${t}`);
    if (i = i << t | l, o + t > 32)
      throw new Error(`convertRadix2: carry overflow pos=${o} from=${t}`);
    for (o += t; o >= n; o -= n)
      c.push((i >> o - n & a) >>> 0);
    const d = Go[o];
    if (d === void 0)
      throw new Error("invalid carry");
    i &= d - 1;
  }
  if (i = i << n - o & a, !r && o >= t)
    throw new Error("Excess padding");
  if (!r && i > 0)
    throw new Error(`Non-zero padding: ${i}`);
  return r && o > 0 && c.push(i >>> 0), c;
}
// @__NO_SIDE_EFFECTS__
function lw(e) {
  oi(e);
  const t = 2 ** 8;
  return {
    encode: (n) => {
      if (!Hi(n))
        throw new Error("radix.encode input should be Uint8Array");
      return Pc(Array.from(n), t, e);
    },
    decode: (n) => (Pl("radix.decode", n), Uint8Array.from(Pc(n, e, t)))
  };
}
// @__NO_SIDE_EFFECTS__
function dw(e, t = !1) {
  if (oi(e), e <= 0 || e > 32)
    throw new Error("radix2: bits should be in (0..32]");
  if (/* @__PURE__ */ gs(8, e) > 32 || /* @__PURE__ */ gs(e, 8) > 32)
    throw new Error("radix2: carry overflow");
  return {
    encode: (n) => {
      if (!Hi(n))
        throw new Error("radix2.encode input should be Uint8Array");
      return ms(Array.from(n), 8, e, !t);
    },
    decode: (n) => (Pl("radix2.decode", n), Uint8Array.from(ms(n, e, 8, t)))
  };
}
function $u(e) {
  return aw(e), function(...t) {
    try {
      return e.apply(null, t);
    } catch {
    }
  };
}
function uw(e, t) {
  return oi(e), aw(t), {
    encode(n) {
      if (!Hi(n))
        throw new Error("checksum.encode: input should be Uint8Array");
      const r = t(n).slice(0, e), i = new Uint8Array(n.length + e);
      return i.set(n), i.set(r, n.length), i;
    },
    decode(n) {
      if (!Hi(n))
        throw new Error("checksum.decode: input should be Uint8Array");
      const r = n.slice(0, -e), i = n.slice(-e), o = t(r).slice(0, e);
      for (let s = 0; s < e; s++)
        if (o[s] !== i[s])
          throw new Error("Invalid checksum");
      return r;
    }
  };
}
const Ao = {
  alphabet: $l,
  chain: oa,
  checksum: uw,
  convertRadix: Pc,
  convertRadix2: ms,
  radix: lw,
  radix2: dw,
  join: Ol,
  padding: rx
}, ix = /* @__NO_SIDE_EFFECTS__ */ (e) => /* @__PURE__ */ oa(/* @__PURE__ */ lw(58), /* @__PURE__ */ $l(e), /* @__PURE__ */ Ol("")), fw = /* @__PURE__ */ ix("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"), pw = (e) => /* @__PURE__ */ oa(uw(4, (t) => e(e(t))), fw), ox = pw, $c = /* @__PURE__ */ oa(/* @__PURE__ */ $l("qpzry9x8gf2tvdw0s3jn54khce6mua7l"), /* @__PURE__ */ Ol("")), Ou = [996825010, 642813549, 513874426, 1027748829, 705979059];
function wi(e) {
  const t = e >> 25;
  let n = (e & 33554431) << 5;
  for (let r = 0; r < Ou.length; r++)
    (t >> r & 1) === 1 && (n ^= Ou[r]);
  return n;
}
function Cu(e, t, n = 1) {
  const r = e.length;
  let i = 1;
  for (let o = 0; o < r; o++) {
    const s = e.charCodeAt(o);
    if (s < 33 || s > 126)
      throw new Error(`Invalid prefix (${e})`);
    i = wi(i) ^ s >> 5;
  }
  i = wi(i);
  for (let o = 0; o < r; o++)
    i = wi(i) ^ e.charCodeAt(o) & 31;
  for (let o of t)
    i = wi(i) ^ o;
  for (let o = 0; o < 6; o++)
    i = wi(i);
  return i ^= n, $c.encode(ms([i % Go[30]], 30, 5, !1));
}
// @__NO_SIDE_EFFECTS__
function hw(e) {
  const t = e === "bech32" ? 1 : 734539939, n = /* @__PURE__ */ dw(5), r = n.decode, i = n.encode, o = $u(r);
  function s(u, f, p = 90) {
    Yr("bech32.encode prefix", u), Hi(f) && (f = Array.from(f)), Pl("bech32.encode", f);
    const h = u.length;
    if (h === 0)
      throw new TypeError(`Invalid prefix length ${h}`);
    const y = h + 7 + f.length;
    if (p !== !1 && y > p)
      throw new TypeError(`Length ${y} exceeds limit ${p}`);
    const w = u.toLowerCase(), m = Cu(w, f, t);
    return `${w}1${$c.encode(f)}${m}`;
  }
  function a(u, f = 90) {
    Yr("bech32.decode input", u);
    const p = u.length;
    if (p < 8 || f !== !1 && p > f)
      throw new TypeError(`invalid string length: ${p} (${u}). Expected (8..${f})`);
    const h = u.toLowerCase();
    if (u !== h && u !== u.toUpperCase())
      throw new Error("String must be lowercase or uppercase");
    const y = h.lastIndexOf("1");
    if (y === 0 || y === -1)
      throw new Error('Letter "1" must be present between prefix and data only');
    const w = h.slice(0, y), m = h.slice(y + 1);
    if (m.length < 6)
      throw new Error("Data must be at least 6 characters long");
    const g = $c.decode(m).slice(0, -6), E = Cu(w, g, t);
    if (!m.endsWith(E))
      throw new Error(`Invalid checksum in ${u}: expected "${E}"`);
    return { prefix: w, words: g };
  }
  const c = $u(a);
  function l(u) {
    const { prefix: f, words: p } = a(u, !1);
    return { prefix: f, words: p, bytes: r(p) };
  }
  function d(u, f) {
    return s(u, i(f));
  }
  return {
    encode: s,
    decode: a,
    encodeFromBytes: d,
    decodeToBytes: l,
    decodeUnsafe: c,
    fromWords: r,
    fromWordsUnsafe: o,
    toWords: i
  };
}
const Ru = /* @__PURE__ */ hw("bech32"), Lu = /* @__PURE__ */ hw("bech32m");
/*! scure-bip32 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const So = Jt.ProjectivePoint, ja = pw(Tl);
function Hu(e) {
  et(e);
  const t = e.length === 0 ? "0" : lr(e);
  return BigInt("0x" + t);
}
function sx(e) {
  if (typeof e != "bigint")
    throw new Error("bigint expected");
  return Li(e.toString(16).padStart(64, "0"));
}
const ax = Ph("Bitcoin seed"), Va = { private: 76066276, public: 76067358 }, qa = 2147483648, cx = (e) => nx(Tl(e)), lx = (e) => Mr(e).getUint32(0, !1), _o = (e) => {
  if (!Number.isSafeInteger(e) || e < 0 || e > 2 ** 32 - 1)
    throw new Error("invalid number, should be from 0 to 2**32-1, got " + e);
  const t = new Uint8Array(4);
  return Mr(t).setUint32(0, e, !1), t;
};
class Ln {
  get fingerprint() {
    if (!this.pubHash)
      throw new Error("No publicKey set!");
    return lx(this.pubHash);
  }
  get identifier() {
    return this.pubHash;
  }
  get pubKeyHash() {
    return this.pubHash;
  }
  get privateKey() {
    return this.privKeyBytes || null;
  }
  get publicKey() {
    return this.pubKey || null;
  }
  get privateExtendedKey() {
    const t = this.privateKey;
    if (!t)
      throw new Error("No private key");
    return ja.encode(this.serialize(this.versions.private, lt(new Uint8Array([0]), t)));
  }
  get publicExtendedKey() {
    if (!this.pubKey)
      throw new Error("No public key");
    return ja.encode(this.serialize(this.versions.public, this.pubKey));
  }
  static fromMasterSeed(t, n = Va) {
    if (et(t), 8 * t.length < 128 || 8 * t.length > 512)
      throw new Error("HDKey: seed length must be between 128 and 512 bits; 256 bits is advised, got " + t.length);
    const r = ps(Au, ax, t);
    return new Ln({
      versions: n,
      chainCode: r.slice(32),
      privateKey: r.slice(0, 32)
    });
  }
  static fromExtendedKey(t, n = Va) {
    const r = ja.decode(t), i = Mr(r), o = i.getUint32(0, !1), s = {
      versions: n,
      depth: r[4],
      parentFingerprint: i.getUint32(5, !1),
      index: i.getUint32(9, !1),
      chainCode: r.slice(13, 45)
    }, a = r.slice(45), c = a[0] === 0;
    if (o !== n[c ? "private" : "public"])
      throw new Error("Version mismatch");
    return c ? new Ln({ ...s, privateKey: a.slice(1) }) : new Ln({ ...s, publicKey: a });
  }
  static fromJSON(t) {
    return Ln.fromExtendedKey(t.xpriv);
  }
  constructor(t) {
    if (this.depth = 0, this.index = 0, this.chainCode = null, this.parentFingerprint = 0, !t || typeof t != "object")
      throw new Error("HDKey.constructor must not be called directly");
    if (this.versions = t.versions || Va, this.depth = t.depth || 0, this.chainCode = t.chainCode || null, this.index = t.index || 0, this.parentFingerprint = t.parentFingerprint || 0, !this.depth && (this.parentFingerprint || this.index))
      throw new Error("HDKey: zero depth with non-zero index/parent fingerprint");
    if (t.publicKey && t.privateKey)
      throw new Error("HDKey: publicKey and privateKey at same time.");
    if (t.privateKey) {
      if (!Jt.utils.isValidPrivateKey(t.privateKey))
        throw new Error("Invalid private key");
      this.privKey = typeof t.privateKey == "bigint" ? t.privateKey : Hu(t.privateKey), this.privKeyBytes = sx(this.privKey), this.pubKey = Jt.getPublicKey(t.privateKey, !0);
    } else if (t.publicKey)
      this.pubKey = So.fromHex(t.publicKey).toRawBytes(!0);
    else
      throw new Error("HDKey: no public or private key provided");
    this.pubHash = cx(this.pubKey);
  }
  derive(t) {
    if (!/^[mM]'?/.test(t))
      throw new Error('Path must start with "m" or "M"');
    if (/^[mM]'?$/.test(t))
      return this;
    const n = t.replace(/^[mM]'?\//, "").split("/");
    let r = this;
    for (const i of n) {
      const o = /^(\d+)('?)$/.exec(i), s = o && o[1];
      if (!o || o.length !== 3 || typeof s != "string")
        throw new Error("invalid child index: " + i);
      let a = +s;
      if (!Number.isSafeInteger(a) || a >= qa)
        throw new Error("Invalid index");
      o[2] === "'" && (a += qa), r = r.deriveChild(a);
    }
    return r;
  }
  deriveChild(t) {
    if (!this.pubKey || !this.chainCode)
      throw new Error("No publicKey or chainCode set");
    let n = _o(t);
    if (t >= qa) {
      const a = this.privateKey;
      if (!a)
        throw new Error("Could not derive hardened child key");
      n = lt(new Uint8Array([0]), a, n);
    } else
      n = lt(this.pubKey, n);
    const r = ps(Au, this.chainCode, n), i = Hu(r.slice(0, 32)), o = r.slice(32);
    if (!Jt.utils.isValidPrivateKey(i))
      throw new Error("Tweak bigger than curve order");
    const s = {
      versions: this.versions,
      chainCode: o,
      depth: this.depth + 1,
      parentFingerprint: this.fingerprint,
      index: t
    };
    try {
      if (this.privateKey) {
        const a = ct(this.privKey + i, Jt.CURVE.n);
        if (!Jt.utils.isValidPrivateKey(a))
          throw new Error("The tweak was out of range or the resulted private key is invalid");
        s.privateKey = a;
      } else {
        const a = So.fromHex(this.pubKey).add(So.fromPrivateKey(i));
        if (a.equals(So.ZERO))
          throw new Error("The tweak was equal to negative P, which made the result key invalid");
        s.publicKey = a.toRawBytes(!0);
      }
      return new Ln(s);
    } catch {
      return this.deriveChild(t + 1);
    }
  }
  sign(t) {
    if (!this.privateKey)
      throw new Error("No privateKey set!");
    return et(t, 32), Jt.sign(t, this.privKey).toCompactRawBytes();
  }
  verify(t, n) {
    if (et(t, 32), et(n, 64), !this.publicKey)
      throw new Error("No publicKey set!");
    let r;
    try {
      r = Jt.Signature.fromCompact(n);
    } catch {
      return !1;
    }
    return Jt.verify(r, t, this.publicKey);
  }
  wipePrivateData() {
    return this.privKey = void 0, this.privKeyBytes && (this.privKeyBytes.fill(0), this.privKeyBytes = void 0), this;
  }
  toJSON() {
    return {
      xpriv: this.privateExtendedKey,
      xpub: this.publicExtendedKey
    };
  }
  serialize(t, n) {
    if (!this.chainCode)
      throw new Error("No chainCode set");
    return et(n, 33), lt(_o(t), new Uint8Array([this.depth]), _o(this.parentFingerprint), _o(this.index), this.chainCode, n);
  }
}
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function dx(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Oi(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function si(e, ...t) {
  if (!dx(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function ww(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  Oi(e.outputLen), Oi(e.blockLen);
}
function bs(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function ux(e, t) {
  si(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function fr(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Zo(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Pt(e, t) {
  return e << 32 - t | e >>> t;
}
function yw(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function Cl(e) {
  return typeof e == "string" && (e = yw(e)), si(e), e;
}
function Nu(e) {
  return typeof e == "string" && (e = yw(e)), si(e), e;
}
function fx(e, t) {
  if (t !== void 0 && {}.toString.call(t) !== "[object Object]")
    throw new Error("options should be object or undefined");
  return Object.assign(e, t);
}
let gw = class {
};
function mw(e) {
  const t = (r) => e().update(Cl(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
class bw extends gw {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, ww(t);
    const r = Cl(n);
    if (this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const i = this.blockLen, o = new Uint8Array(i);
    o.set(r.length > i ? t.create().update(r).digest() : r);
    for (let s = 0; s < o.length; s++)
      o[s] ^= 54;
    this.iHash.update(o), this.oHash = t.create();
    for (let s = 0; s < o.length; s++)
      o[s] ^= 106;
    this.oHash.update(o), fr(o);
  }
  update(t) {
    return bs(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    bs(this), si(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.oHash.outputLen);
    return this.digestInto(t), t;
  }
  _cloneInto(t) {
    t || (t = Object.create(Object.getPrototypeOf(this), {}));
    const { oHash: n, iHash: r, finished: i, destroyed: o, blockLen: s, outputLen: a } = this;
    return t = t, t.finished = i, t.destroyed = o, t.blockLen = s, t.outputLen = a, t.oHash = n._cloneInto(t.oHash), t.iHash = r._cloneInto(t.iHash), t;
  }
  clone() {
    return this._cloneInto();
  }
  destroy() {
    this.destroyed = !0, this.oHash.destroy(), this.iHash.destroy();
  }
}
const vw = (e, t, n) => new bw(e, t).update(n).digest();
vw.create = (e, t) => new bw(e, t);
function px(e, t, n, r) {
  ww(e);
  const i = fx({ dkLen: 32, asyncTick: 10 }, r), { c: o, dkLen: s, asyncTick: a } = i;
  if (Oi(o), Oi(s), Oi(a), o < 1)
    throw new Error("iterations (c) should be >= 1");
  const c = Nu(t), l = Nu(n), d = new Uint8Array(s), u = vw.create(e, c), f = u._cloneInto().update(l);
  return { c: o, dkLen: s, asyncTick: a, DK: d, PRF: u, PRFSalt: f };
}
function hx(e, t, n, r, i) {
  return e.destroy(), t.destroy(), r && r.destroy(), fr(i), n;
}
function wx(e, t, n, r) {
  const { c: i, dkLen: o, DK: s, PRF: a, PRFSalt: c } = px(e, t, n, r);
  let l;
  const d = new Uint8Array(4), u = Zo(d), f = new Uint8Array(a.outputLen);
  for (let p = 1, h = 0; h < o; p++, h += a.outputLen) {
    const y = s.subarray(h, h + a.outputLen);
    u.setInt32(0, p, !1), (l = c._cloneInto(l)).update(d).digestInto(f), y.set(f.subarray(0, y.length));
    for (let w = 1; w < i; w++) {
      a._cloneInto(l).update(f).digestInto(f);
      for (let m = 0; m < y.length; m++)
        y[m] ^= f[m];
    }
  }
  return hx(a, c, s, l, f);
}
function yx(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, l = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + l, a, r);
}
function gx(e, t, n) {
  return e & t ^ ~e & n;
}
function mx(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let xw = class extends gw {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Zo(this.buffer);
  }
  update(t) {
    bs(this), t = Cl(t), si(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Zo(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    bs(this), ux(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, fr(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    yx(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Zo(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const l = c / 4, d = this.get();
    if (l > d.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < l; u++)
      a.setUint32(4 * u, d[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t || (t = new this.constructor()), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: s, pos: a } = this;
    return t.destroyed = s, t.finished = o, t.length = i, t.pos = a, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
};
const In = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), Ue = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  4089235720,
  3144134277,
  2227873595,
  1013904242,
  4271175723,
  2773480762,
  1595750129,
  1359893119,
  2917565137,
  2600822924,
  725511199,
  528734635,
  4215389547,
  1541459225,
  327033209
]), Io = /* @__PURE__ */ BigInt(2 ** 32 - 1), Uu = /* @__PURE__ */ BigInt(32);
function bx(e, t = !1) {
  return t ? { h: Number(e & Io), l: Number(e >> Uu & Io) } : { h: Number(e >> Uu & Io) | 0, l: Number(e & Io) | 0 };
}
function vx(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = bx(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const Du = (e, t, n) => e >>> n, zu = (e, t, n) => e << 32 - n | t >>> n, Br = (e, t, n) => e >>> n | t << 32 - n, Pr = (e, t, n) => e << 32 - n | t >>> n, To = (e, t, n) => e << 64 - n | t >>> n - 32, Bo = (e, t, n) => e >>> n - 32 | t << 64 - n;
function Yt(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const xx = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), kx = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, Ex = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), Ax = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, Sx = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), _x = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, Ix = /* @__PURE__ */ Uint32Array.from([
  1116352408,
  1899447441,
  3049323471,
  3921009573,
  961987163,
  1508970993,
  2453635748,
  2870763221,
  3624381080,
  310598401,
  607225278,
  1426881987,
  1925078388,
  2162078206,
  2614888103,
  3248222580,
  3835390401,
  4022224774,
  264347078,
  604807628,
  770255983,
  1249150122,
  1555081692,
  1996064986,
  2554220882,
  2821834349,
  2952996808,
  3210313671,
  3336571891,
  3584528711,
  113926993,
  338241895,
  666307205,
  773529912,
  1294757372,
  1396182291,
  1695183700,
  1986661051,
  2177026350,
  2456956037,
  2730485921,
  2820302411,
  3259730800,
  3345764771,
  3516065817,
  3600352804,
  4094571909,
  275423344,
  430227734,
  506948616,
  659060556,
  883997877,
  958139571,
  1322822218,
  1537002063,
  1747873779,
  1955562222,
  2024104815,
  2227730452,
  2361852424,
  2428436474,
  2756734187,
  3204031479,
  3329325298
]), Tn = /* @__PURE__ */ new Uint32Array(64);
let Tx = class extends xw {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = In[0] | 0, this.B = In[1] | 0, this.C = In[2] | 0, this.D = In[3] | 0, this.E = In[4] | 0, this.F = In[5] | 0, this.G = In[6] | 0, this.H = In[7] | 0;
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: s, G: a, H: c } = this;
    return [t, n, r, i, o, s, a, c];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = s | 0, this.G = a | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      Tn[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = Tn[u - 15], p = Tn[u - 2], h = Pt(f, 7) ^ Pt(f, 18) ^ f >>> 3, y = Pt(p, 17) ^ Pt(p, 19) ^ p >>> 10;
      Tn[u] = y + Tn[u - 7] + h + Tn[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = Pt(a, 6) ^ Pt(a, 11) ^ Pt(a, 25), p = d + f + gx(a, c, l) + Ix[u] + Tn[u] | 0, y = (Pt(r, 2) ^ Pt(r, 13) ^ Pt(r, 22)) + mx(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    fr(Tn);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), fr(this.buffer);
  }
};
const kw = vx([
  "0x428a2f98d728ae22",
  "0x7137449123ef65cd",
  "0xb5c0fbcfec4d3b2f",
  "0xe9b5dba58189dbbc",
  "0x3956c25bf348b538",
  "0x59f111f1b605d019",
  "0x923f82a4af194f9b",
  "0xab1c5ed5da6d8118",
  "0xd807aa98a3030242",
  "0x12835b0145706fbe",
  "0x243185be4ee4b28c",
  "0x550c7dc3d5ffb4e2",
  "0x72be5d74f27b896f",
  "0x80deb1fe3b1696b1",
  "0x9bdc06a725c71235",
  "0xc19bf174cf692694",
  "0xe49b69c19ef14ad2",
  "0xefbe4786384f25e3",
  "0x0fc19dc68b8cd5b5",
  "0x240ca1cc77ac9c65",
  "0x2de92c6f592b0275",
  "0x4a7484aa6ea6e483",
  "0x5cb0a9dcbd41fbd4",
  "0x76f988da831153b5",
  "0x983e5152ee66dfab",
  "0xa831c66d2db43210",
  "0xb00327c898fb213f",
  "0xbf597fc7beef0ee4",
  "0xc6e00bf33da88fc2",
  "0xd5a79147930aa725",
  "0x06ca6351e003826f",
  "0x142929670a0e6e70",
  "0x27b70a8546d22ffc",
  "0x2e1b21385c26c926",
  "0x4d2c6dfc5ac42aed",
  "0x53380d139d95b3df",
  "0x650a73548baf63de",
  "0x766a0abb3c77b2a8",
  "0x81c2c92e47edaee6",
  "0x92722c851482353b",
  "0xa2bfe8a14cf10364",
  "0xa81a664bbc423001",
  "0xc24b8b70d0f89791",
  "0xc76c51a30654be30",
  "0xd192e819d6ef5218",
  "0xd69906245565a910",
  "0xf40e35855771202a",
  "0x106aa07032bbd1b8",
  "0x19a4c116b8d2d0c8",
  "0x1e376c085141ab53",
  "0x2748774cdf8eeb99",
  "0x34b0bcb5e19b48a8",
  "0x391c0cb3c5c95a63",
  "0x4ed8aa4ae3418acb",
  "0x5b9cca4f7763e373",
  "0x682e6ff3d6b2b8a3",
  "0x748f82ee5defb2fc",
  "0x78a5636f43172f60",
  "0x84c87814a1f0ab72",
  "0x8cc702081a6439ec",
  "0x90befffa23631e28",
  "0xa4506cebde82bde9",
  "0xbef9a3f7b2c67915",
  "0xc67178f2e372532b",
  "0xca273eceea26619c",
  "0xd186b8c721c0c207",
  "0xeada7dd6cde0eb1e",
  "0xf57d4f7fee6ed178",
  "0x06f067aa72176fba",
  "0x0a637dc5a2c898a6",
  "0x113f9804bef90dae",
  "0x1b710b35131c471b",
  "0x28db77f523047d84",
  "0x32caab7b40c72493",
  "0x3c9ebe0a15c9bebc",
  "0x431d67c49c100d4c",
  "0x4cc5d4becb3e42b6",
  "0x597f299cfc657e2a",
  "0x5fcb6fab3ad6faec",
  "0x6c44198c4a475817"
].map((e) => BigInt(e))), Bx = kw[0], Px = kw[1], Bn = /* @__PURE__ */ new Uint32Array(80), Pn = /* @__PURE__ */ new Uint32Array(80);
class $x extends xw {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = Ue[0] | 0, this.Al = Ue[1] | 0, this.Bh = Ue[2] | 0, this.Bl = Ue[3] | 0, this.Ch = Ue[4] | 0, this.Cl = Ue[5] | 0, this.Dh = Ue[6] | 0, this.Dl = Ue[7] | 0, this.Eh = Ue[8] | 0, this.El = Ue[9] | 0, this.Fh = Ue[10] | 0, this.Fl = Ue[11] | 0, this.Gh = Ue[12] | 0, this.Gl = Ue[13] | 0, this.Hh = Ue[14] | 0, this.Hl = Ue[15] | 0;
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: s, Dh: a, Dl: c, Eh: l, El: d, Fh: u, Fl: f, Gh: p, Gl: h, Hh: y, Hl: w } = this;
    return [t, n, r, i, o, s, a, c, l, d, u, f, p, h, y, w];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c, l, d, u, f, p, h, y, w) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = s | 0, this.Dh = a | 0, this.Dl = c | 0, this.Eh = l | 0, this.El = d | 0, this.Fh = u | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = h | 0, this.Hh = y | 0, this.Hl = w | 0;
  }
  process(t, n) {
    for (let E = 0; E < 16; E++, n += 4)
      Bn[E] = t.getUint32(n), Pn[E] = t.getUint32(n += 4);
    for (let E = 16; E < 80; E++) {
      const O = Bn[E - 15] | 0, B = Pn[E - 15] | 0, L = Br(O, B, 1) ^ Br(O, B, 8) ^ Du(O, B, 7), H = Pr(O, B, 1) ^ Pr(O, B, 8) ^ zu(O, B, 7), R = Bn[E - 2] | 0, T = Pn[E - 2] | 0, N = Br(R, T, 19) ^ To(R, T, 61) ^ Du(R, T, 6), z = Pr(R, T, 19) ^ Bo(R, T, 61) ^ zu(R, T, 6), x = Ex(H, z, Pn[E - 7], Pn[E - 16]), k = Ax(x, L, N, Bn[E - 7], Bn[E - 16]);
      Bn[E] = k | 0, Pn[E] = x | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: l, Dl: d, Eh: u, El: f, Fh: p, Fl: h, Gh: y, Gl: w, Hh: m, Hl: g } = this;
    for (let E = 0; E < 80; E++) {
      const O = Br(u, f, 14) ^ Br(u, f, 18) ^ To(u, f, 41), B = Pr(u, f, 14) ^ Pr(u, f, 18) ^ Bo(u, f, 41), L = u & p ^ ~u & y, H = f & h ^ ~f & w, R = Sx(g, B, H, Px[E], Pn[E]), T = _x(R, m, O, L, Bx[E], Bn[E]), N = R | 0, z = Br(r, i, 28) ^ To(r, i, 34) ^ To(r, i, 39), x = Pr(r, i, 28) ^ Bo(r, i, 34) ^ Bo(r, i, 39), k = r & o ^ r & a ^ o & a, v = i & s ^ i & c ^ s & c;
      m = y | 0, g = w | 0, y = p | 0, w = h | 0, p = u | 0, h = f | 0, { h: u, l: f } = Yt(l | 0, d | 0, T | 0, N | 0), l = a | 0, d = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const b = xx(N, x, v);
      r = kx(b, T, z, k), i = b | 0;
    }
    ({ h: r, l: i } = Yt(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = Yt(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = Yt(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: l, l: d } = Yt(this.Dh | 0, this.Dl | 0, l | 0, d | 0), { h: u, l: f } = Yt(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: h } = Yt(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: y, l: w } = Yt(this.Gh | 0, this.Gl | 0, y | 0, w | 0), { h: m, l: g } = Yt(this.Hh | 0, this.Hl | 0, m | 0, g | 0), this.set(r, i, o, s, a, c, l, d, u, f, p, h, y, w, m, g);
  }
  roundClean() {
    fr(Bn, Pn);
  }
  destroy() {
    fr(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
const Ox = /* @__PURE__ */ mw(() => new Tx()), Cx = /* @__PURE__ */ mw(() => new $x());
/*! scure-bip39 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const Rx = (e) => e[0] === "あいこくしん";
function Ew(e) {
  if (typeof e != "string")
    throw new TypeError("invalid mnemonic type: " + typeof e);
  return e.normalize("NFKD");
}
function Aw(e) {
  const t = Ew(e), n = t.split(" ");
  if (![12, 15, 18, 21, 24].includes(n.length))
    throw new Error("Invalid mnemonic");
  return { nfkd: t, words: n };
}
function Sw(e) {
  si(e, 16, 20, 24, 28, 32);
}
const Lx = (e) => {
  const t = 8 - e.length / 4;
  return new Uint8Array([Ox(e)[0] >> t << t]);
};
function _w(e) {
  if (!Array.isArray(e) || e.length !== 2048 || typeof e[0] != "string")
    throw new Error("Wordlist: expected array of 2048 strings");
  return e.forEach((t) => {
    if (typeof t != "string")
      throw new Error("wordlist: non-string element: " + t);
  }), Ao.chain(Ao.checksum(1, Lx), Ao.radix2(11, !0), Ao.alphabet(e));
}
function Iw(e, t) {
  const { words: n } = Aw(e), r = _w(t).decode(n);
  return Sw(r), r;
}
function Hx(e, t) {
  return Sw(e), _w(t).encode(e).join(Rx(t) ? "　" : " ");
}
function Nx(e, t) {
  try {
    Iw(e, t);
  } catch {
    return !1;
  }
  return !0;
}
const Ux = (e) => Ew("mnemonic" + e);
function Dx(e, t = "") {
  return wx(Cx, Aw(e).nfkd, Ux(t), { c: 2048, dkLen: 64 });
}
const ai = `abandon
ability
able
about
above
absent
absorb
abstract
absurd
abuse
access
accident
account
accuse
achieve
acid
acoustic
acquire
across
act
action
actor
actress
actual
adapt
add
addict
address
adjust
admit
adult
advance
advice
aerobic
affair
afford
afraid
again
age
agent
agree
ahead
aim
air
airport
aisle
alarm
album
alcohol
alert
alien
all
alley
allow
almost
alone
alpha
already
also
alter
always
amateur
amazing
among
amount
amused
analyst
anchor
ancient
anger
angle
angry
animal
ankle
announce
annual
another
answer
antenna
antique
anxiety
any
apart
apology
appear
apple
approve
april
arch
arctic
area
arena
argue
arm
armed
armor
army
around
arrange
arrest
arrive
arrow
art
artefact
artist
artwork
ask
aspect
assault
asset
assist
assume
asthma
athlete
atom
attack
attend
attitude
attract
auction
audit
august
aunt
author
auto
autumn
average
avocado
avoid
awake
aware
away
awesome
awful
awkward
axis
baby
bachelor
bacon
badge
bag
balance
balcony
ball
bamboo
banana
banner
bar
barely
bargain
barrel
base
basic
basket
battle
beach
bean
beauty
because
become
beef
before
begin
behave
behind
believe
below
belt
bench
benefit
best
betray
better
between
beyond
bicycle
bid
bike
bind
biology
bird
birth
bitter
black
blade
blame
blanket
blast
bleak
bless
blind
blood
blossom
blouse
blue
blur
blush
board
boat
body
boil
bomb
bone
bonus
book
boost
border
boring
borrow
boss
bottom
bounce
box
boy
bracket
brain
brand
brass
brave
bread
breeze
brick
bridge
brief
bright
bring
brisk
broccoli
broken
bronze
broom
brother
brown
brush
bubble
buddy
budget
buffalo
build
bulb
bulk
bullet
bundle
bunker
burden
burger
burst
bus
business
busy
butter
buyer
buzz
cabbage
cabin
cable
cactus
cage
cake
call
calm
camera
camp
can
canal
cancel
candy
cannon
canoe
canvas
canyon
capable
capital
captain
car
carbon
card
cargo
carpet
carry
cart
case
cash
casino
castle
casual
cat
catalog
catch
category
cattle
caught
cause
caution
cave
ceiling
celery
cement
census
century
cereal
certain
chair
chalk
champion
change
chaos
chapter
charge
chase
chat
cheap
check
cheese
chef
cherry
chest
chicken
chief
child
chimney
choice
choose
chronic
chuckle
chunk
churn
cigar
cinnamon
circle
citizen
city
civil
claim
clap
clarify
claw
clay
clean
clerk
clever
click
client
cliff
climb
clinic
clip
clock
clog
close
cloth
cloud
clown
club
clump
cluster
clutch
coach
coast
coconut
code
coffee
coil
coin
collect
color
column
combine
come
comfort
comic
common
company
concert
conduct
confirm
congress
connect
consider
control
convince
cook
cool
copper
copy
coral
core
corn
correct
cost
cotton
couch
country
couple
course
cousin
cover
coyote
crack
cradle
craft
cram
crane
crash
crater
crawl
crazy
cream
credit
creek
crew
cricket
crime
crisp
critic
crop
cross
crouch
crowd
crucial
cruel
cruise
crumble
crunch
crush
cry
crystal
cube
culture
cup
cupboard
curious
current
curtain
curve
cushion
custom
cute
cycle
dad
damage
damp
dance
danger
daring
dash
daughter
dawn
day
deal
debate
debris
decade
december
decide
decline
decorate
decrease
deer
defense
define
defy
degree
delay
deliver
demand
demise
denial
dentist
deny
depart
depend
deposit
depth
deputy
derive
describe
desert
design
desk
despair
destroy
detail
detect
develop
device
devote
diagram
dial
diamond
diary
dice
diesel
diet
differ
digital
dignity
dilemma
dinner
dinosaur
direct
dirt
disagree
discover
disease
dish
dismiss
disorder
display
distance
divert
divide
divorce
dizzy
doctor
document
dog
doll
dolphin
domain
donate
donkey
donor
door
dose
double
dove
draft
dragon
drama
drastic
draw
dream
dress
drift
drill
drink
drip
drive
drop
drum
dry
duck
dumb
dune
during
dust
dutch
duty
dwarf
dynamic
eager
eagle
early
earn
earth
easily
east
easy
echo
ecology
economy
edge
edit
educate
effort
egg
eight
either
elbow
elder
electric
elegant
element
elephant
elevator
elite
else
embark
embody
embrace
emerge
emotion
employ
empower
empty
enable
enact
end
endless
endorse
enemy
energy
enforce
engage
engine
enhance
enjoy
enlist
enough
enrich
enroll
ensure
enter
entire
entry
envelope
episode
equal
equip
era
erase
erode
erosion
error
erupt
escape
essay
essence
estate
eternal
ethics
evidence
evil
evoke
evolve
exact
example
excess
exchange
excite
exclude
excuse
execute
exercise
exhaust
exhibit
exile
exist
exit
exotic
expand
expect
expire
explain
expose
express
extend
extra
eye
eyebrow
fabric
face
faculty
fade
faint
faith
fall
false
fame
family
famous
fan
fancy
fantasy
farm
fashion
fat
fatal
father
fatigue
fault
favorite
feature
february
federal
fee
feed
feel
female
fence
festival
fetch
fever
few
fiber
fiction
field
figure
file
film
filter
final
find
fine
finger
finish
fire
firm
first
fiscal
fish
fit
fitness
fix
flag
flame
flash
flat
flavor
flee
flight
flip
float
flock
floor
flower
fluid
flush
fly
foam
focus
fog
foil
fold
follow
food
foot
force
forest
forget
fork
fortune
forum
forward
fossil
foster
found
fox
fragile
frame
frequent
fresh
friend
fringe
frog
front
frost
frown
frozen
fruit
fuel
fun
funny
furnace
fury
future
gadget
gain
galaxy
gallery
game
gap
garage
garbage
garden
garlic
garment
gas
gasp
gate
gather
gauge
gaze
general
genius
genre
gentle
genuine
gesture
ghost
giant
gift
giggle
ginger
giraffe
girl
give
glad
glance
glare
glass
glide
glimpse
globe
gloom
glory
glove
glow
glue
goat
goddess
gold
good
goose
gorilla
gospel
gossip
govern
gown
grab
grace
grain
grant
grape
grass
gravity
great
green
grid
grief
grit
grocery
group
grow
grunt
guard
guess
guide
guilt
guitar
gun
gym
habit
hair
half
hammer
hamster
hand
happy
harbor
hard
harsh
harvest
hat
have
hawk
hazard
head
health
heart
heavy
hedgehog
height
hello
helmet
help
hen
hero
hidden
high
hill
hint
hip
hire
history
hobby
hockey
hold
hole
holiday
hollow
home
honey
hood
hope
horn
horror
horse
hospital
host
hotel
hour
hover
hub
huge
human
humble
humor
hundred
hungry
hunt
hurdle
hurry
hurt
husband
hybrid
ice
icon
idea
identify
idle
ignore
ill
illegal
illness
image
imitate
immense
immune
impact
impose
improve
impulse
inch
include
income
increase
index
indicate
indoor
industry
infant
inflict
inform
inhale
inherit
initial
inject
injury
inmate
inner
innocent
input
inquiry
insane
insect
inside
inspire
install
intact
interest
into
invest
invite
involve
iron
island
isolate
issue
item
ivory
jacket
jaguar
jar
jazz
jealous
jeans
jelly
jewel
job
join
joke
journey
joy
judge
juice
jump
jungle
junior
junk
just
kangaroo
keen
keep
ketchup
key
kick
kid
kidney
kind
kingdom
kiss
kit
kitchen
kite
kitten
kiwi
knee
knife
knock
know
lab
label
labor
ladder
lady
lake
lamp
language
laptop
large
later
latin
laugh
laundry
lava
law
lawn
lawsuit
layer
lazy
leader
leaf
learn
leave
lecture
left
leg
legal
legend
leisure
lemon
lend
length
lens
leopard
lesson
letter
level
liar
liberty
library
license
life
lift
light
like
limb
limit
link
lion
liquid
list
little
live
lizard
load
loan
lobster
local
lock
logic
lonely
long
loop
lottery
loud
lounge
love
loyal
lucky
luggage
lumber
lunar
lunch
luxury
lyrics
machine
mad
magic
magnet
maid
mail
main
major
make
mammal
man
manage
mandate
mango
mansion
manual
maple
marble
march
margin
marine
market
marriage
mask
mass
master
match
material
math
matrix
matter
maximum
maze
meadow
mean
measure
meat
mechanic
medal
media
melody
melt
member
memory
mention
menu
mercy
merge
merit
merry
mesh
message
metal
method
middle
midnight
milk
million
mimic
mind
minimum
minor
minute
miracle
mirror
misery
miss
mistake
mix
mixed
mixture
mobile
model
modify
mom
moment
monitor
monkey
monster
month
moon
moral
more
morning
mosquito
mother
motion
motor
mountain
mouse
move
movie
much
muffin
mule
multiply
muscle
museum
mushroom
music
must
mutual
myself
mystery
myth
naive
name
napkin
narrow
nasty
nation
nature
near
neck
need
negative
neglect
neither
nephew
nerve
nest
net
network
neutral
never
news
next
nice
night
noble
noise
nominee
noodle
normal
north
nose
notable
note
nothing
notice
novel
now
nuclear
number
nurse
nut
oak
obey
object
oblige
obscure
observe
obtain
obvious
occur
ocean
october
odor
off
offer
office
often
oil
okay
old
olive
olympic
omit
once
one
onion
online
only
open
opera
opinion
oppose
option
orange
orbit
orchard
order
ordinary
organ
orient
original
orphan
ostrich
other
outdoor
outer
output
outside
oval
oven
over
own
owner
oxygen
oyster
ozone
pact
paddle
page
pair
palace
palm
panda
panel
panic
panther
paper
parade
parent
park
parrot
party
pass
patch
path
patient
patrol
pattern
pause
pave
payment
peace
peanut
pear
peasant
pelican
pen
penalty
pencil
people
pepper
perfect
permit
person
pet
phone
photo
phrase
physical
piano
picnic
picture
piece
pig
pigeon
pill
pilot
pink
pioneer
pipe
pistol
pitch
pizza
place
planet
plastic
plate
play
please
pledge
pluck
plug
plunge
poem
poet
point
polar
pole
police
pond
pony
pool
popular
portion
position
possible
post
potato
pottery
poverty
powder
power
practice
praise
predict
prefer
prepare
present
pretty
prevent
price
pride
primary
print
priority
prison
private
prize
problem
process
produce
profit
program
project
promote
proof
property
prosper
protect
proud
provide
public
pudding
pull
pulp
pulse
pumpkin
punch
pupil
puppy
purchase
purity
purpose
purse
push
put
puzzle
pyramid
quality
quantum
quarter
question
quick
quit
quiz
quote
rabbit
raccoon
race
rack
radar
radio
rail
rain
raise
rally
ramp
ranch
random
range
rapid
rare
rate
rather
raven
raw
razor
ready
real
reason
rebel
rebuild
recall
receive
recipe
record
recycle
reduce
reflect
reform
refuse
region
regret
regular
reject
relax
release
relief
rely
remain
remember
remind
remove
render
renew
rent
reopen
repair
repeat
replace
report
require
rescue
resemble
resist
resource
response
result
retire
retreat
return
reunion
reveal
review
reward
rhythm
rib
ribbon
rice
rich
ride
ridge
rifle
right
rigid
ring
riot
ripple
risk
ritual
rival
river
road
roast
robot
robust
rocket
romance
roof
rookie
room
rose
rotate
rough
round
route
royal
rubber
rude
rug
rule
run
runway
rural
sad
saddle
sadness
safe
sail
salad
salmon
salon
salt
salute
same
sample
sand
satisfy
satoshi
sauce
sausage
save
say
scale
scan
scare
scatter
scene
scheme
school
science
scissors
scorpion
scout
scrap
screen
script
scrub
sea
search
season
seat
second
secret
section
security
seed
seek
segment
select
sell
seminar
senior
sense
sentence
series
service
session
settle
setup
seven
shadow
shaft
shallow
share
shed
shell
sheriff
shield
shift
shine
ship
shiver
shock
shoe
shoot
shop
short
shoulder
shove
shrimp
shrug
shuffle
shy
sibling
sick
side
siege
sight
sign
silent
silk
silly
silver
similar
simple
since
sing
siren
sister
situate
six
size
skate
sketch
ski
skill
skin
skirt
skull
slab
slam
sleep
slender
slice
slide
slight
slim
slogan
slot
slow
slush
small
smart
smile
smoke
smooth
snack
snake
snap
sniff
snow
soap
soccer
social
sock
soda
soft
solar
soldier
solid
solution
solve
someone
song
soon
sorry
sort
soul
sound
soup
source
south
space
spare
spatial
spawn
speak
special
speed
spell
spend
sphere
spice
spider
spike
spin
spirit
split
spoil
sponsor
spoon
sport
spot
spray
spread
spring
spy
square
squeeze
squirrel
stable
stadium
staff
stage
stairs
stamp
stand
start
state
stay
steak
steel
stem
step
stereo
stick
still
sting
stock
stomach
stone
stool
story
stove
strategy
street
strike
strong
struggle
student
stuff
stumble
style
subject
submit
subway
success
such
sudden
suffer
sugar
suggest
suit
summer
sun
sunny
sunset
super
supply
supreme
sure
surface
surge
surprise
surround
survey
suspect
sustain
swallow
swamp
swap
swarm
swear
sweet
swift
swim
swing
switch
sword
symbol
symptom
syrup
system
table
tackle
tag
tail
talent
talk
tank
tape
target
task
taste
tattoo
taxi
teach
team
tell
ten
tenant
tennis
tent
term
test
text
thank
that
theme
then
theory
there
they
thing
this
thought
three
thrive
throw
thumb
thunder
ticket
tide
tiger
tilt
timber
time
tiny
tip
tired
tissue
title
toast
tobacco
today
toddler
toe
together
toilet
token
tomato
tomorrow
tone
tongue
tonight
tool
tooth
top
topic
topple
torch
tornado
tortoise
toss
total
tourist
toward
tower
town
toy
track
trade
traffic
tragic
train
transfer
trap
trash
travel
tray
treat
tree
trend
trial
tribe
trick
trigger
trim
trip
trophy
trouble
truck
true
truly
trumpet
trust
truth
try
tube
tuition
tumble
tuna
tunnel
turkey
turn
turtle
twelve
twenty
twice
twin
twist
two
type
typical
ugly
umbrella
unable
unaware
uncle
uncover
under
undo
unfair
unfold
unhappy
uniform
unique
unit
universe
unknown
unlock
until
unusual
unveil
update
upgrade
uphold
upon
upper
upset
urban
urge
usage
use
used
useful
useless
usual
utility
vacant
vacuum
vague
valid
valley
valve
van
vanish
vapor
various
vast
vault
vehicle
velvet
vendor
venture
venue
verb
verify
version
very
vessel
veteran
viable
vibrant
vicious
victory
video
view
village
vintage
violin
virtual
virus
visa
visit
visual
vital
vivid
vocal
voice
void
volcano
volume
vote
voyage
wage
wagon
wait
walk
wall
walnut
want
warfare
warm
warrior
wash
wasp
waste
water
wave
way
wealth
weapon
wear
weasel
weather
web
wedding
weekend
weird
welcome
west
wet
whale
what
wheat
wheel
when
where
whip
whisper
wide
width
wife
wild
will
win
window
wine
wing
wink
winner
winter
wire
wisdom
wise
wish
witness
wolf
woman
wonder
wood
wool
word
work
world
worry
worth
wrap
wreck
wrestle
wrist
write
wrong
yard
year
yellow
you
young
youth
zebra
zero
zone
zoo`.split(`
`), vs = "bitcoin-address-types-v1", Rl = 20, Tw = new TextEncoder().encode(`avibe:protected-hd-wallet:v1
`), Bw = [16, 20, 24, 28, 32], zx = ["account", "evm", "bitcoin", "bitcoin_p2pkh", "bitcoin_p2wpkh", "solana"];
function Et(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new Error("invalid protected HD object");
  return e;
}
function Ut(e, t) {
  if (Object.keys(e).length !== t.length || t.some((n) => !Object.hasOwn(e, n))) throw new Error("invalid protected HD fields");
}
function Ll(e) {
  if (typeof e != "number" || !Number.isInteger(e) || e < 0 || e >= Rl) throw new Error("invalid protected HD account");
  return e;
}
function Pw(e) {
  const t = Et(e), n = Ll(t.account);
  if (t.chain === "bitcoin") {
    if (Ut(t, ["chain", "account", "address_type"]), t.address_type !== "p2pkh" && t.address_type !== "p2wpkh" && t.address_type !== "p2tr") throw new Error("invalid protected HD Bitcoin address type");
    return { chain: "bitcoin", account: n, address_type: t.address_type };
  }
  if (Ut(t, ["chain", "account"]), t.chain !== "evm" && t.chain !== "solana") throw new Error("invalid protected HD chain");
  return { chain: t.chain, account: n };
}
function xs(e, t, n = "p2tr") {
  if (Ll(t), e === "evm") return `m/44'/60'/0'/0/${t}`;
  if (e === "bitcoin") {
    const r = n === "p2pkh" ? 44 : n === "p2wpkh" ? 84 : n === "p2tr" ? 86 : void 0;
    if (r === void 0) throw new Error("invalid protected HD Bitcoin address type");
    return `m/${r}'/0'/0'/0/${t}`;
  }
  if (e === "solana") return `m/44'/501'/${t}'/0'`;
  throw new Error("invalid protected HD chain");
}
function tn(e, t = !1) {
  if (typeof e != "string" || !(t ? /^[0-9a-f]{64}$/ : /^(02|03)[0-9a-f]{64}$/).test(e)) throw new Error("invalid protected HD public key");
  const n = We(e);
  if (t ? !kt.utils.isValidPublicKey(n, !1) : !pe.utils.isValidPublicKey(n)) throw new Error("invalid protected HD public key");
  return e;
}
function sa(e) {
  const t = Et(e);
  if (Ut(t, ["kind", "profile", "accounts"]), t.kind !== "hd-seed" || t.profile !== vs || !Array.isArray(t.accounts) || t.accounts.length !== Rl) throw new Error("invalid protected HD profile/table");
  return { kind: "hd-seed", profile: vs, accounts: t.accounts.map((n, r) => {
    const i = Et(n);
    if (Ut(i, zx), Ll(i.account) !== r) throw new Error("protected HD accounts must be ordered 0..19");
    return { account: r, evm: tn(i.evm), bitcoin: tn(i.bitcoin), solana: tn(i.solana, !0), bitcoin_p2pkh: tn(i.bitcoin_p2pkh), bitcoin_p2wpkh: tn(i.bitcoin_p2wpkh) };
  }) };
}
function Mx(e) {
  if (!Bw.includes(e.entropy.length) || e.seed.length !== 64 || typeof e.passphraseRequired != "boolean") throw new Error("invalid protected HD payload");
  const t = new Uint8Array(95 + e.entropy.length);
  return t.set(Tw), t[29] = e.entropy.length, t.set(e.entropy, 30), t.set(e.seed, 30 + e.entropy.length), t[t.length - 1] = Number(e.passphraseRequired), t;
}
function $w(e) {
  const t = e[29];
  if (!Bw.includes(t) || e.length !== 95 + t || Tw.some((n, r) => n !== e[r]) || ![0, 1].includes(e[e.length - 1])) throw new Error("invalid protected HD payload");
  return { entropy: e.slice(30, 30 + t), seed: e.slice(30 + t, 94 + t), passphraseRequired: e[e.length - 1] === 1 };
}
function ks(e) {
  e?.entropy.fill(0), e?.seed.fill(0);
}
function Ow(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean).join(" ");
}
function Kx(e) {
  return Hx(e, ai);
}
function Cw(e, t) {
  const n = Ow(e), r = Iw(n, ai);
  try {
    return { entropy: r, seed: Dx(n, t), passphraseRequired: t.normalize("NFKD").length > 0 };
  } catch (i) {
    throw r.fill(0), i;
  }
}
function Rw(e, t) {
  let n = Ec(bc, new TextEncoder().encode("ed25519 seed"), e);
  try {
    for (const r of [44, 501, t, 0]) {
      const i = new Uint8Array(37);
      i.set(n.subarray(0, 32), 1), new DataView(i.buffer).setUint32(33, 2147483648 + r, !1);
      let o;
      try {
        o = Ec(bc, n.subarray(32), i);
      } finally {
        i.fill(0);
      }
      n.fill(0), n = o;
    }
    return n.slice(0, 32);
  } finally {
    n.fill(0);
  }
}
function Fx(e, t, n) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const r = Ln.fromMasterSeed(e);
  let i, o;
  try {
    if (i = r.derive(t), !i.privateKey) throw new Error("protected HD derivation failed");
    return o = new Uint8Array(i.privateKey), n(o);
  } finally {
    o?.fill(0), i?.wipePrivateData(), r.wipePrivateData();
  }
}
function Mu(e, t, n) {
  const r = Pw(t);
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  if (r.chain !== "solana") return Fx(e, xs(r.chain, r.account, r.chain === "bitcoin" ? r.address_type : void 0), n);
  const i = Rw(e, r.account);
  try {
    return n(i);
  } finally {
    i.fill(0);
  }
}
function Oc(e) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const t = Ln.fromMasterSeed(e);
  try {
    return Array.from({ length: Rl }, (n, r) => {
      const i = (s) => {
        const a = t.derive(s);
        try {
          if (!a.publicKey) throw new Error("protected HD derivation failed");
          return Y(a.publicKey);
        } finally {
          a.wipePrivateData();
        }
      }, o = Rw(e, r);
      try {
        return { account: r, evm: i(xs("evm", r)), bitcoin: i(xs("bitcoin", r)), solana: Y(kt.getPublicKey(o)), bitcoin_p2pkh: i(`m/44'/0'/0'/0/${r}`), bitcoin_p2wpkh: i(`m/84'/0'/0'/0/${r}`) };
      } finally {
        o.fill(0);
      }
    });
  } finally {
    t.wipePrivateData();
  }
}
function Hl(e) {
  const t = We(tn(e.evm)), n = Y(ds(pe.Point.fromBytes(t).toBytes(!1).slice(1)).slice(-20)), r = Y(ds(new TextEncoder().encode(n))), i = (l) => bl(fe(We(tn(l)))), o = We(tn(e.bitcoin)).slice(1), s = BigInt(`0x${Y(Cn.utils.taggedHash("TapTweak", o))}`);
  if (s >= pe.Point.Fn.ORDER) throw new Error("invalid protected HD Taproot tweak");
  const a = pe.Point.fromBytes(new Uint8Array([2, ...o])), c = s === 0n ? a : a.add(pe.Point.BASE.multiply(s));
  if (c.equals(pe.Point.ZERO)) throw new Error("invalid protected HD Taproot output");
  return {
    eth: "0x" + [...n].map((l, d) => parseInt(r[d], 16) >= 8 ? l.toUpperCase() : l).join(""),
    btc_legacy: ox(fe).encode(new Uint8Array([0, ...i(e.bitcoin_p2pkh)])),
    btc_segwit: Ru.encode("bc", [0, ...Ru.toWords(i(e.bitcoin_p2wpkh))]),
    btc_taproot: Lu.encode("bc", [1, ...Lu.toWords(c.toBytes(!0).slice(1))]),
    solana: fw.encode(We(tn(e.solana, !0)))
  };
}
function Lw(e) {
  const t = JSON.stringify([e.ciphertext, e.nonce, e.wrap_meta]).replace(/[\u007f-\uffff]/g, (n) => "\\u" + n.charCodeAt(0).toString(16).padStart(4, "0"));
  return Y(fe(new TextEncoder().encode(t)));
}
function Es(e) {
  if (typeof e != "string" || e.length === 0 || e.length > 65536 || new TextEncoder().encode(e).length > 65536) throw new Error("invalid protected HD wrap_meta size/type");
  let t;
  try {
    t = JSON.parse(e);
  } catch {
    throw new Error("invalid protected HD wrap_meta JSON");
  }
  const n = (i) => {
    for (let o = 0; o < i.length; o++) {
      const s = i.charCodeAt(o);
      if (s >= 55296 && s <= 56319) {
        const a = i.charCodeAt(++o);
        if (!(a >= 56320 && a <= 57343)) throw new Error("invalid protected HD Unicode");
      } else if (s >= 56320 && s <= 57343) throw new Error("invalid protected HD Unicode");
    }
  }, r = (i, o) => {
    if (typeof i == "string") n(i);
    else {
      if (typeof i == "number" && !Number.isFinite(i)) throw new Error("invalid protected HD JSON number");
      if (i && typeof i == "object") {
        if (o > 64) throw new Error("protected HD JSON is too deep");
        for (const [s, a] of Object.entries(i))
          n(s), r(a, o + 1);
      }
    }
  };
  return r(t, 1), Et(t);
}
function or(e, t) {
  if (typeof e != "string" || e.length > Math.ceil(Math.max(...t) / 3) * 4 || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) throw new Error("invalid protected HD base64");
  const n = Uint8Array.from(atob(e), (r) => r.charCodeAt(0));
  if (!t.includes(n.length) || btoa(String.fromCharCode(...n)) !== e) throw new Error("invalid protected HD field length/encoding");
  return n;
}
function jx(e, t) {
  if (t.v !== 1 || t.scheme !== "machine-aesgcm-v1") throw new Error("invalid protected HD envelope version/scheme");
  or(e.nonce, [12]), or(e.ciphertext, [127, 131, 135, 139, 143]), or(t.dek_nonce, [12]), or(t.wrapped_dek, [48]);
}
const Ku = { '"': 34, "\\": 92, "/": 47, b: 8, f: 12, n: 10, r: 13, t: 9 };
function Vx(e) {
  if (typeof e != "string") return !1;
  let t = 0;
  const n = () => {
    for (; t < e.length && /[\x20\t\r\n]/.test(e[t]); ) t += 1;
  }, r = (a) => {
    if (e[t++] !== '"') return !1;
    let c = 0, l = a !== void 0;
    for (; t < e.length; ) {
      let d = e.charCodeAt(t++);
      if (d === 34) return l && c === a.length;
      if (d === 92) {
        if (t >= e.length) return !1;
        const u = e[t++];
        if (u === "u") {
          const f = e.slice(t, t + 4);
          if (f.length !== 4 || !/^[0-9a-fA-F]{4}$/.test(f)) return !1;
          d = Number.parseInt(f, 16), t += 4;
        } else {
          if (!Object.hasOwn(Ku, u)) return !1;
          d = Ku[u];
        }
      }
      (a === void 0 || c >= a.length || d !== a.charCodeAt(c)) && (l = !1), c += 1;
    }
    return !1;
  }, i = () => {
    if (n(), e[t] === '"') {
      r();
      return;
    }
    if (e[t] !== "{" && e[t] !== "[") {
      for (; t < e.length && !/[,}\]\x20\t\r\n]/.test(e[t]); ) t += 1;
      return;
    }
    let a = 0;
    for (; t < e.length; ) {
      const c = e[t];
      if (c === '"') {
        r();
        continue;
      }
      if (t += 1, (c === "{" || c === "[") && (a += 1), (c === "}" || c === "]") && (a -= 1, a === 0))
        return;
    }
  }, o = () => {
    if (n(), e[t] !== "{")
      return i(), !1;
    t += 1;
    let a = !1;
    for (; ; ) {
      if (n(), e[t] === "}")
        return t += 1, a;
      if (e[t] !== '"') return !1;
      const c = r("kind");
      if (n(), e[t++] !== ":") return !1;
      if (n(), c && e[t] === '"' ? a = r("hd-seed") : (i(), c && (a = !1)), n(), e[t] === "}")
        return t += 1, a;
      if (e[t++] !== ",") return !1;
    }
  };
  if (n(), e[t++] !== "{") return !1;
  let s = !1;
  for (; ; ) {
    if (n(), e[t] === "}") return s;
    if (e[t] !== '"') return !1;
    const a = r("record_meta");
    if (n(), e[t++] !== ":") return !1;
    if (a ? s = o() : i(), n(), e[t] === "}") return s;
    if (e[t++] !== ",") return !1;
  }
}
const qx = "hpke-x25519-hkdfsha256-aes256gcm-v1", Wx = "avault:blind-box:v1", Gx = "avault:blind-box:aad:v1", As = "machine-aesgcm-v1", aa = 1, ca = "ecdsa-secp256k1-recoverable", Ni = "ed25519", Ss = "ecdsa-secp256k1-der", Nl = "schnorr-secp256k1-bip340", Ui = "schnorr-secp256k1-bip341-keypath", Ae = 32, _s = 12, la = 32, Zx = "avault:protected-vmk:kek-passkey:v1", Yx = /^[A-Za-z_][A-Za-z0-9_]*$/, Xx = /^[A-Za-z_][A-Za-z0-9_]*(?:\.[a-z][a-z0-9_]{0,63})?$/, Jx = "avault:protected-root-meta:v1", Qx = new TextEncoder(), e2 = new TextDecoder();
function Ul(e) {
  switch (e) {
    case Ni:
    case ca:
    case Ss:
    case Nl:
    case Ui:
      return e;
    default:
      throw new Error("unsupported signing scheme");
  }
}
function ci(e) {
  if (e === void 0 || e === "secp256k1") return "secp256k1";
  if (e === "ed25519") return e;
  throw new Error("unsupported signing curve");
}
function Dl(e) {
  if (Ul(e), e === Ni) throw new Error("Ed25519 requires exact-message signing, not a digest");
}
function Se(e, t = "bytes") {
  if (e instanceof Uint8Array)
    return new Uint8Array(e);
  if (e instanceof ArrayBuffer)
    return new Uint8Array(e.slice(0));
  if (ArrayBuffer.isView(e))
    return new Uint8Array(e.buffer.slice(e.byteOffset, e.byteOffset + e.byteLength));
  if (typeof e == "object" && e !== null && typeof e.length == "number")
    return Uint8Array.from(e);
  throw new TypeError(`${t} must be bytes`);
}
function rt(e) {
  const t = Se(e), n = new ArrayBuffer(t.byteLength);
  return new Uint8Array(n).set(t), t.fill(0), n;
}
function Ve(e) {
  return Qx.encode(e);
}
function Is(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(Is).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${Is(t[n])}`).join(",")}}`;
}
function dr(e) {
  const t = new Uint8Array(e);
  return crypto.getRandomValues(t), t;
}
function le(e) {
  const t = Se(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return t.fill(0), btoa(n);
}
function ve(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = t.padEnd(Math.ceil(t.length / 4) * 4, "=");
  return Uint8Array.from(atob(n), (r) => r.charCodeAt(0));
}
function ft(e) {
  return We(e.startsWith("0x") ? e.slice(2) : e);
}
function Fu(e) {
  return /^(0x)?[0-9a-fA-F]+$/.test(e) && (e.startsWith("0x"), e.length % 2 === 0) ? ft(e) : ve(e);
}
function t2(e) {
  return Y(Se(e));
}
function Hw(e, t = "bytes") {
  return Se(e, t);
}
function Re(e, t, n) {
  if (e.length !== t)
    throw new Error(`${n} must be ${t} bytes`);
}
function vt(e) {
  e && new Uint8Array(e).fill(0);
}
async function Ts(e, t, n, r) {
  let i, o, s, a;
  try {
    i = rt(e), o = rt(t), s = rt(n), a = r ? rt(r) : void 0;
    const c = await crypto.subtle.importKey("raw", i, "AES-GCM", !1, ["encrypt"]), l = await crypto.subtle.encrypt(
      {
        name: "AES-GCM",
        iv: o,
        ...a ? { additionalData: a } : {}
      },
      c,
      s
    );
    return new Uint8Array(l);
  } finally {
    vt(i), vt(o), vt(s), vt(a);
  }
}
async function da(e, t, n, r) {
  let i, o, s, a;
  try {
    i = rt(e), o = rt(t), s = rt(n), a = r ? rt(r) : void 0;
    const c = await crypto.subtle.importKey("raw", i, "AES-GCM", !1, ["decrypt"]), l = await crypto.subtle.decrypt(
      {
        name: "AES-GCM",
        iv: o,
        ...a ? { additionalData: a } : {}
      },
      c,
      s
    );
    return new Uint8Array(l);
  } finally {
    vt(i), vt(o), vt(s), vt(a);
  }
}
async function n2(e, t, n, r) {
  let i, o, s;
  try {
    i = rt(e), o = rt(t), s = rt(n);
    const a = await crypto.subtle.importKey("raw", i, "HKDF", !1, ["deriveBits"]), c = await crypto.subtle.deriveBits(
      {
        name: "HKDF",
        hash: "SHA-256",
        salt: o,
        info: s
      },
      a,
      r * 8
    );
    return new Uint8Array(c);
  } finally {
    vt(i), vt(o), vt(s);
  }
}
async function Nw(e, t) {
  const n = Se(e, "passkey PRF output");
  try {
    const r = Se(t, "passkey PRF salt");
    try {
      if (n.length === 0)
        throw new Error("passkey PRF output is empty");
      return Re(r, la, "passkey PRF salt"), await n2(n, r, Ve(Zx), Ae);
    } finally {
      r.fill(0);
    }
  } finally {
    n.fill(0);
  }
}
function r2() {
  return dr(Ae);
}
function i2() {
  return dr(la);
}
function o2(e) {
  const t = Se(e, "passkey PRF salt");
  try {
    return Re(t, la, "passkey PRF salt"), { prf: { eval: { first: rt(t) } } };
  } finally {
    t.fill(0);
  }
}
function _t(e) {
  const t = typeof e == "string" ? JSON.parse(e) : e;
  if (t?.v !== aa || !Array.isArray(t.copies))
    throw new Error("invalid protected wrap_meta");
  return t;
}
async function s2(e, t) {
  const n = Se(e, "VMK"), r = dr(_s);
  let i, o;
  try {
    Re(n, Ae, "VMK"), o = Se(t.prfSalt, "passkey PRF salt"), Re(o, la, "passkey PRF salt"), i = await Nw(t.prfOutput, o);
    const s = await Ts(i, r, n);
    return {
      kind: "passkey",
      kdf: "webauthn-prf-hkdf-sha256",
      prf_salt: le(o),
      nonce: le(r),
      wrapped: le(s),
      ...t.credentialId ? { credential_id: t.credentialId } : {}
    };
  } finally {
    i?.fill(0), o?.fill(0), n.fill(0);
  }
}
async function a2(e, t) {
  const n = Se(e, "VMK");
  try {
    if (Re(n, Ae, "VMK"), t.length === 0)
      throw new Error("at least one protected unlock factor is required");
    const r = [];
    for (const i of t)
      r.push(await s2(n, i));
    return JSON.stringify({ v: aa, copies: r });
  } finally {
    n.fill(0);
  }
}
async function c2(e, t) {
  const n = ve(e.prf_salt);
  if (t.prfSalt && le(t.prfSalt) !== e.prf_salt)
    throw n.fill(0), new Error("passkey PRF salt does not match copy");
  const r = await Nw(t.prfOutput, n);
  try {
    return await da(r, ve(e.nonce), ve(e.wrapped));
  } finally {
    r.fill(0), n.fill(0);
  }
}
async function Uw(e, t) {
  const n = _t(e);
  for (const r of n.copies)
    try {
      if (r.kind === "passkey") {
        const i = await c2(r, t);
        try {
          return Re(i, Ae, "VMK"), i;
        } catch (o) {
          throw i.fill(0), o;
        }
      }
    } catch {
    }
  throw new Error("no protected VMK copy could be unwrapped");
}
function ua(e) {
  return _t(e).copies.filter((t) => t.kind === "passkey").map((t) => ({
    prfSalt: ve(t.prf_salt),
    ...t.credential_id ? { credentialId: t.credential_id } : {}
  }));
}
function l2(e, t) {
  const n = _t(e);
  return JSON.stringify({
    ...n,
    rp_id: t.rpId,
    vault_user_handle: t.vaultUserHandle
  });
}
function Dw(e) {
  const t = _t(e);
  return delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, JSON.stringify(t);
}
function zl(e) {
  if (e.kind === "hd-seed") {
    if (e.publicKey !== void 0 || e.curve !== void 0 || !e.hd) throw new Error("invalid protected HD context");
    return sa(e.hd);
  }
  if (e.hd !== void 0) throw new Error("protected HD table requires HD metadata");
  if (!e.kind) {
    if (e.curve !== void 0) throw new Error("protected record curve requires keypair metadata");
    return;
  }
  const t = ci(e.curve);
  if (e.kind === "static") {
    if (e.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (e.kind === "keypair") {
    if (typeof e.publicKey != "string" || e.publicKey.length === 0)
      throw new Error("keypair protected record requires a public key");
    return t === "ed25519" && Wl(e.publicKey), {
      kind: "keypair",
      public_key: e.publicKey.toLowerCase(),
      ...t === "ed25519" ? { curve: t } : {}
    };
  }
  throw new Error("unsupported protected record kind");
}
function d2(e) {
  if (e === void 0) return;
  if (typeof e != "object" || e === null)
    throw new Error("protected record metadata is invalid");
  const t = e;
  if (t.kind === "hd-seed") return sa(t);
  if (t.curve !== void 0 && t.curve !== "ed25519")
    throw new Error("protected record metadata curve is invalid");
  if (t.kind === "static") {
    if (t.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (t.kind === "keypair")
    return zl({ kind: "keypair", publicKey: t.public_key, curve: t.curve });
  throw new Error("protected record metadata kind is invalid");
}
function fa(e, t) {
  return t?.kind === "hd-seed" ? { name: e, kind: "hd-seed", hd: sa(t) } : {
    name: e,
    ...t ? { kind: t.kind } : {},
    ...t?.public_key ? { publicKey: t.public_key } : {},
    ...t?.curve ? { curve: t.curve } : {}
  };
}
function Ml(e) {
  return Ve(
    Is({
      domain: "avault:protected-record:aad:v2",
      name: e.kind === "keypair" || e.kind === "hd-seed" ? Fw(e.name) : Xr(e.name),
      scheme: e.scheme ?? As,
      version: e.version ?? aa,
      record: zl(e) ?? null
    })
  );
}
async function Kl(e, t, n) {
  const r = Se(t, "VMK"), i = dr(Ae);
  let o;
  try {
    Re(r, Ae, "VMK"), o = Se(e, "value");
    const s = Ml(n), a = dr(_s), c = await Ts(i, a, o, s), l = dr(_s), d = await Ts(r, l, i, s);
    return {
      ciphertext: le(c),
      nonce: le(a),
      dek_nonce: le(l),
      wrapped_dek: le(d)
    };
  } finally {
    i.fill(0), r.fill(0), o?.fill(0);
  }
}
async function zw(e, t, n) {
  const r = Se(t, "VMK");
  try {
    Re(r, Ae, "VMK");
    const i = await da(
      r,
      ve(e.dek_nonce),
      ve(e.wrapped_dek),
      Ml(n)
    );
    try {
      return Re(i, Ae, "DEK"), i;
    } catch (o) {
      throw i.fill(0), o;
    }
  } finally {
    r.fill(0);
  }
}
async function li(e, t, n) {
  const r = await zw(e, t, n);
  try {
    return await da(
      r,
      ve(e.nonce),
      ve(e.ciphertext),
      Ml(n)
    );
  } finally {
    r.fill(0);
  }
}
function Fl(e, t, n) {
  const r = _t(t);
  if ("dek_nonce" in r || "wrapped_dek" in r)
    throw new Error("vmk wrap_meta must not already carry a wrapped DEK");
  if ("scheme" in r && r.scheme !== As)
    throw new Error("protected wrap_meta has unsupported scheme");
  const i = n ? zl(n) : void 0;
  return {
    ciphertext: e.ciphertext,
    nonce: e.nonce,
    wrap_meta: JSON.stringify({
      ...r,
      scheme: As,
      ...i ? { record_meta: i } : {},
      dek_nonce: e.dek_nonce,
      wrapped_dek: e.wrapped_dek
    })
  };
}
function Vn(e) {
  const t = Vx(e.wrap_meta), n = _t(t ? Es(e.wrap_meta) : e.wrap_meta);
  if (n.record_meta?.kind === "hd-seed") {
    const c = t ? n : Es(e.wrap_meta);
    jx(e, c);
  }
  const { dek_nonce: r, wrapped_dek: i, record_meta: o, ...s } = n;
  if (typeof r != "string" || typeof i != "string")
    throw new Error("protected record wrap_meta is missing the wrapped DEK");
  const a = d2(o);
  return {
    sealed: { ciphertext: e.ciphertext, nonce: e.nonce, dek_nonce: r, wrapped_dek: i },
    vmkWrapMeta: JSON.stringify(s),
    ...a ? { recordMetadata: a } : {}
  };
}
function Mw(e) {
  const t = { ..._t(e) };
  return delete t.root_meta, delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, delete t.scheme, Ve(Is({ domain: Jx, vault: t }));
}
async function u2(e, t, n) {
  const r = dr(_s), i = Ve(JSON.stringify(t));
  try {
    const o = await Ts(e, r, i, Mw(n));
    return { v: 1, nonce: le(r), ciphertext: le(o) };
  } finally {
    i.fill(0);
  }
}
async function Bs(e, t) {
  const n = _t(e).root_meta;
  if (!n) return null;
  if (n.v !== 1 || typeof n.nonce != "string" || typeof n.ciphertext != "string")
    throw new Error("invalid protected root metadata");
  const r = await da(t, ve(n.nonce), ve(n.ciphertext), Mw(e));
  try {
    const i = JSON.parse(e2.decode(r));
    if (typeof i != "object" || i === null) throw new Error("invalid protected root metadata");
    return i;
  } finally {
    r.fill(0);
  }
}
function f2(e, t) {
  const n = _t(e);
  return JSON.stringify({ ...n, root_meta: t });
}
function p2() {
  return new u0({
    kem: new x0(),
    kdf: new f0(),
    aead: new Wb()
  });
}
function jl(e) {
  return ve(typeof e == "string" ? e : e.public_key);
}
async function Kw(e) {
  const t = await crypto.subtle.digest("SHA-256", rt(e));
  return Y(new Uint8Array(t));
}
async function h2(e) {
  return Kw(jl(e));
}
function w2(e) {
  if (!e.fingerprint)
    throw new Error("protected DEK release requires a pinned avault public key fingerprint");
  return e;
}
async function y2(e) {
  const t = w2(e), n = jl(t);
  if (Re(n, Ae, "avault public key"), await Kw(n) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  return t;
}
async function g2(e, t, n) {
  const r = p2(), i = jl(t);
  if (Re(i, Ae, "avault public key"), typeof t != "string" && t.fingerprint && await h2(t) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  const o = await r.kem.deserializePublicKey(i), s = typeof e == "string" ? Ve(e) : Se(e, "plaintext");
  try {
    const a = await r.seal(
      { recipientPublicKey: o, info: Ve(Wx) },
      s,
      S2(n)
    );
    return {
      scheme: qx,
      enc: le(new Uint8Array(a.enc)),
      ct: le(new Uint8Array(a.ct))
    };
  } finally {
    s.fill(0);
  }
}
function Fw(e) {
  if (typeof e != "string" || !Yx.test(e))
    throw new Error("vault secret name must match ^[A-Za-z_][A-Za-z0-9_]*$");
  return e;
}
function Xr(e) {
  if (typeof e != "string" || !Xx.test(e))
    throw new Error("vault record name must match ^[A-Za-z_][A-Za-z0-9_]*(\\.[a-z][a-z0-9_]{0,63})?$");
  return e;
}
function ju(e, t) {
  if (typeof e != "string" || e.trim() === "")
    throw new Error(`${t} is required`);
  return e;
}
function Vl(e) {
  const t = typeof e == "string" ? ft(e) : Se(e, "digest");
  return Re(t, Ae, "digest"), t;
}
function m2(e) {
  const t = typeof e == "string" ? ft(e) : Se(e, "private key");
  try {
    if (Re(t, Ae, "private key"), !pe.utils.isValidSecretKey(t))
      throw new Error("invalid secp256k1 private key");
    return t;
  } catch (n) {
    throw t.fill(0), n;
  }
}
function Ps(e, t) {
  return typeof e == "string" ? ft(e) : Se(e, t);
}
function $s(e) {
  const t = Ps(e, "operation hash");
  return Re(t, Ae, "operation hash"), t;
}
function Os(e, t) {
  if (typeof e == "number" && (!Number.isSafeInteger(e) || e < 0))
    throw new Error(`${t} out of bounds`);
  const n = typeof e == "bigint" ? e : BigInt(e);
  if (n < 0n || n > 0xffffffffffffffffn)
    throw new Error(`${t} out of bounds`);
  return n;
}
function jw(e, t) {
  const n = Os(e, t), r = new Uint8Array(8);
  return new DataView(r.buffer).setBigUint64(0, n, !1), r;
}
function b2(e) {
  return jw(e, "approval expiry");
}
function Vu(e) {
  const t = Se(e.nonce, "approval nonce");
  if (t.length < 16 || t.length > 128)
    throw new Error("approval nonce must be 16..128 bytes");
  return { approvalNonce: t, approvalExpiresAtUnix: Os(e.expiresAtUnix, "approval expiry") };
}
function at(e, t) {
  const n = Se(t);
  if (n.length > 4294967295)
    throw new Error("blind-box AAD field is too large");
  e.push(n.length >>> 24 & 255, n.length >>> 16 & 255, n.length >>> 8 & 255, n.length & 255), e.push(...n);
}
function v2(e) {
  switch (e.purpose) {
    case "seal":
      return x2(e.name);
    case "agent-deliver": {
      const t = Vu({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-deliver",
        name: Xr(e.name),
        grantId: ju(e.grantId, "grant id"),
        ttlSecs: Os(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: $s(e.operationHash)
      };
    }
    case "agent-sign": {
      Dl(e.signScheme);
      const t = Vu({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-sign",
        name: Fw(e.name),
        grantId: ju(e.grantId, "grant id"),
        signScheme: e.signScheme,
        digest: Vl(e.digest),
        ttlSecs: Os(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: $s(e.operationHash)
      };
    }
    default:
      throw new Error("unsupported blind-box context purpose");
  }
}
function x2(e) {
  return { purpose: "seal", name: Xr(e) };
}
async function k2(e) {
  const t = $s(e.operationHash), n = await A2(e.name, e.ttlSecs);
  if (Y(t) !== Y(n))
    throw new Error("operation hash does not match release operation fields");
}
async function E2(e) {
  const t = [];
  for (const n of e)
    at(t, typeof n == "string" ? Ve(n) : Se(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new Uint8Array(t)));
}
async function A2(e, t) {
  return E2(["agent-deliver", Xr(e), jw(t, "ttl seconds")]);
}
function S2(e) {
  const t = v2(e), n = [...Ve(Gx)];
  return at(n, Ve(t.purpose)), at(n, Ve(t.name)), at(n, Ve(As)), at(n, new Uint8Array([aa])), at(n, t.purpose === "agent-deliver" || t.purpose === "agent-sign" ? Ve(t.grantId) : new Uint8Array()), at(n, new Uint8Array()), at(n, t.purpose === "agent-sign" ? Ve(t.signScheme) : new Uint8Array()), at(n, t.purpose === "agent-sign" ? Vl(t.digest) : new Uint8Array()), at(n, t.purpose === "seal" ? new Uint8Array() : Se(t.approvalNonce, "approval nonce")), at(n, t.purpose === "seal" ? new Uint8Array() : b2(t.approvalExpiresAtUnix)), at(n, t.purpose === "seal" ? new Uint8Array() : $s(t.operationHash)), new Uint8Array(n);
}
async function _2(e, t, n, r, i) {
  if (r.kind !== void 0 && r.kind !== "static")
    throw new Error("protected DEK release requires a static protected record");
  if (Xr(r.name) !== Xr(i.name))
    throw new Error("protected DEK release context name does not match record name");
  await k2(i);
  const o = await y2(n), s = await zw(e, t, r);
  try {
    return await g2(s, o, i);
  } finally {
    s.fill(0);
  }
}
function I2(e = "secp256k1") {
  if (ci(e) === "ed25519") {
    const n = kt.utils.randomSecretKey();
    try {
      return { privateKey: n, publicKey: Y(kt.getPublicKey(n)) };
    } catch (r) {
      throw n.fill(0), r;
    }
  }
  const t = pe.utils.randomSecretKey();
  return { privateKey: t, publicKey: Y(pe.getPublicKey(t, !0)) };
}
function qu(e) {
  return ft(e.toString(16).padStart(Ae * 2, "0"));
}
function ql(e, t, n, r = {}) {
  if (Dl(n), !r || typeof r != "object" || Array.isArray(r) || Object.keys(r).some((s) => s !== "schnorrAuxRand"))
    throw new Error("unsupported signing option; script trees are not supported");
  const i = m2(e);
  let o;
  try {
    const s = Vl(t);
    if (n === ca) {
      const a = pe.sign(s, i, { prehash: !1, lowS: !0, format: "recovered" });
      return {
        scheme: n,
        signature: Y(a.slice(1)),
        recovery_id: a[0] ?? null
      };
    }
    if (n === Ss)
      return {
        scheme: n,
        signature: Y(pe.sign(s, i, { prehash: !1, lowS: !0, format: "der" })),
        recovery_id: null
      };
    if (n === Nl) {
      o = r.schnorrAuxRand !== void 0 ? Ps(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Ae)), Re(o, Ae, "schnorr aux randomness");
      const a = Cn.sign(s, i, o);
      if (!Cn.verify(a, s, Cn.getPublicKey(i))) throw new Error("signing self-verification failed");
      return { scheme: n, signature: Y(a), recovery_id: null };
    }
    if (n === Ui) {
      const a = pe.getPublicKey(i, !0), c = Gl(a.slice(1));
      let l = BigInt(`0x${Y(i)}`);
      a[0] === 3 && (l = Ai - l);
      const d = BigInt(`0x${Y(Cn.utils.taggedHash("TapTweak", a.slice(1)))}`);
      if (d >= Ai) throw new Error("invalid taproot tweak");
      let u = (l + d) % Ai;
      if (u === 0n) throw new Error("invalid taproot signing key");
      let f = qu(u);
      try {
        c.toBytes(!0)[0] === 3 && (u = Ai - u, f.fill(0), f = qu(u)), o = r.schnorrAuxRand !== void 0 ? Ps(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Ae)), Re(o, Ae, "schnorr aux randomness");
        const p = Cn.sign(s, f, o);
        if (!Cn.verify(p, s, c.toBytes(!0).slice(1))) throw new Error("Taproot signing self-verification failed");
        return { scheme: n, signature: Y(p), recovery_id: null };
      } finally {
        f.fill(0);
      }
    }
    throw new Error("unsupported signing scheme");
  } finally {
    o?.fill(0), i.fill(0);
  }
}
async function T2(e, t, n, r, i, o = {}) {
  if (n.kind !== "keypair" || !n.publicKey)
    throw new Error("protected signing requires a keypair protected record");
  if (Dl(i), ci(n.curve) !== "secp256k1") throw new Error("digest signing requires a secp256k1 protected record");
  const s = await li(e, t, n);
  try {
    if (Y(pe.getPublicKey(s, !0)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return ql(s, r, i, o);
  } finally {
    s.fill(0);
  }
}
function Vw(e, t) {
  const n = vl(t), r = Ps(e, "Ed25519 seed");
  try {
    Re(r, Ae, "Ed25519 seed");
    const i = kt.sign(n, r);
    if (!kt.verify(i, n, kt.getPublicKey(r), { zip215: !1 }))
      throw new Error("Ed25519 signing self-verification failed");
    return { scheme: Ni, signature: Y(i), recovery_id: null };
  } finally {
    r.fill(0);
  }
}
function Wl(e) {
  if (!/^[0-9a-fA-F]{64}$/.test(e)) throw new Error("expected a 32-byte Ed25519 public key");
  const t = ft(e);
  if (!kt.utils.isValidPublicKey(t, !1)) throw new Error("invalid Ed25519 public key");
  return t;
}
async function B2(e, t, n, r) {
  if (n.kind !== "keypair" || n.curve !== "ed25519" || !n.publicKey)
    throw new Error("exact-message signing requires an Ed25519 keypair protected record");
  const i = vl(r);
  if (i.length === 0) throw new Error("protected Ed25519 message must not be empty");
  Wl(n.publicKey);
  const o = await li(e, t, n);
  try {
    if (Re(o, Ae, "Ed25519 seed"), Y(kt.getPublicKey(o)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return Vw(o, i);
  } finally {
    o.fill(0);
  }
}
function P2(e) {
  return Gw(Wl(e));
}
function $2(e) {
  const t = e.rootMetadata?.daemon?.verificationKeys?.find(
    (n) => n.alg === "ed25519" && n.keyId === e.keyId
  );
  if (!t)
    throw new Error("daemon verification key is not pinned");
  return kt.verify(Fu(e.signature), Ve(e.message), Fu(t.publicKey));
}
function qw(e) {
  const t = ft(e.trim());
  if (t.length === 33 && (t[0] === 2 || t[0] === 3) && pe.utils.isValidPublicKey(t))
    return t;
  if (t.length === 65 && t[0] === 4 && pe.utils.isValidPublicKey(t))
    return pe.Point.fromBytes(t).toBytes(!0);
  throw new Error("expected a valid secp256k1 public key");
}
const O2 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", C2 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", R2 = 1, L2 = 734539939, Ai = BigInt("0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141");
function H2(e) {
  return bl(fe(e));
}
function Ww(e) {
  const t = fe(fe(e)).slice(0, 4), n = new Uint8Array(e.length + t.length);
  return n.set(e), n.set(t, e.length), Gw(n);
}
function Gw(e) {
  let t = BigInt(`0x${Y(e)}`), n = "";
  for (; t > 0n; ) {
    const i = Number(t % 58n);
    t /= 58n, n = O2[i] + n;
  }
  let r = 0;
  for (const i of e) {
    if (i !== 0) break;
    r += 1;
  }
  return "1".repeat(r) + n;
}
function N2(e) {
  const t = [996825010, 642813549, 513874426, 1027748829, 705979059];
  let n = 1;
  for (const r of e) {
    const i = n >>> 25;
    n = (n & 33554431) << 5 ^ r;
    for (let o = 0; o < 5; o += 1)
      i >>> o & 1 && (n ^= t[o]);
  }
  return n;
}
function U2(e) {
  return [...e].map((t) => t.charCodeAt(0) >>> 5).concat([0], [...e].map((t) => t.charCodeAt(0) & 31));
}
function D2(e, t, n) {
  const r = U2(e).concat(t), i = N2(r.concat([0, 0, 0, 0, 0, 0])) ^ n;
  return [0, 1, 2, 3, 4, 5].map((o) => i >>> 5 * (5 - o) & 31);
}
function z2(e, t, n) {
  let r = 0, i = 0;
  const o = [], s = (1 << n) - 1;
  for (const a of e)
    for (r = r << t | a, i += t; i >= n; )
      i -= n, o.push(r >>> i & s);
  return i && o.push(r << n - i & s), o;
}
function Cc(e, t, n) {
  const r = t === 0 ? R2 : L2, i = [t].concat(z2(n, 8, 5));
  return `${e}1${i.concat(D2(e, i, r)).map((o) => C2[o]).join("")}`;
}
function Zw(e) {
  const t = e.toLowerCase(), n = Y(ds(Ve(t)));
  return [...t].map((r, i) => /[a-f]/.test(r) && Number.parseInt(n[i], 16) >= 8 ? r.toUpperCase() : r).join("");
}
function Gl(e) {
  const t = BigInt(`0x${Y(Cn.utils.taggedHash("TapTweak", e))}`);
  if (t >= Ai) throw new Error("invalid taproot tweak");
  const n = pe.Point.fromBytes(new Uint8Array([2, ...e])), r = t === 0n ? n : n.add(pe.Point.BASE.multiply(t));
  if (r.equals(pe.Point.ZERO)) throw new Error("invalid taproot output key");
  return r;
}
function Yw(e) {
  return Gl(qw(e).slice(1)).toBytes(!0).slice(1);
}
function pa(e) {
  const t = qw(e), n = pe.Point.fromBytes(t), r = n.toBytes(!1).slice(1), i = ds(r), o = H2(t), s = new Uint8Array(21);
  s[0] = 0, s.set(o, 1);
  const a = n.toBytes(!1).slice(1, 33), c = Gl(a);
  return {
    eth: `0x${Zw(Y(i.slice(-20)))}`,
    btc_legacy: Ww(s),
    btc_segwit: Cc("bc", 0, o),
    btc_taproot: Cc("bc", 1, c.toBytes(!1).slice(1, 33))
  };
}
const Zl = {
  windowSeconds: 600,
  strictApprovals: !1,
  parentValueSealAllowed: !0
};
let Rc = { ...Zl };
function M2(e) {
  return e === 300 || e === 600 || e === 1800 ? e : Zl.windowSeconds;
}
function K2(e, t) {
  if (e === 300 || e === 600 || e === 1800) return e;
  throw new S("invalid_payload", `${t}.windowSeconds must be 300, 600, or 1800`);
}
function Yl(e, t = "policy") {
  if (typeof e != "object" || e === null) throw new S("invalid_payload", `${t} must be an object`);
  const n = e;
  if (typeof n.strictApprovals != "boolean") throw new S("invalid_payload", `${t}.strictApprovals must be a boolean`);
  if (typeof n.parentValueSealAllowed != "boolean")
    throw new S("invalid_payload", `${t}.parentValueSealAllowed must be a boolean`);
  return {
    windowSeconds: K2(n.windowSeconds, t),
    strictApprovals: n.strictApprovals,
    parentValueSealAllowed: n.parentValueSealAllowed
  };
}
function F2(e) {
  if (typeof e != "object" || e === null) return { ...Zl };
  const t = e;
  return {
    windowSeconds: M2(t.windowSeconds),
    strictApprovals: t.strictApprovals === !0,
    parentValueSealAllowed: t.parentValueSealAllowed !== !1
  };
}
function Xl(e) {
  return Rc = F2(e), Rc;
}
function Le() {
  return { ...Rc };
}
const j2 = "avibe-vault-lock:v1:", V = {
  vmk: null,
  wrapMeta: null,
  freshSetup: !1,
  scopeId: null
};
let sn = null, Jr = null, ur = null, Di = null, Lc = null, ln = 0;
const Cs = /* @__PURE__ */ new Set();
let Nr = 0, Xw = null;
function V2(e) {
  Xw = e;
}
function Wu() {
  return V.vmk ? "unlocked" : V.wrapMeta ? "locked" : "needs-setup";
}
function Jw(e) {
  Xw?.({
    state: Wu(),
    ...sn !== null && Wu() === "unlocked" ? { expiresAt: sn } : {},
    reason: e
  });
}
function Jl() {
  ur !== null && (clearTimeout(ur), ur = null);
}
function zi() {
  Di?.close(), Di = null, Lc = null;
}
function Qw(e) {
  const t = new TextEncoder().encode(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return btoa(n).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function q2(e) {
  let t = 2166136261;
  for (let n = 0; n < e.length; n += 1)
    t ^= e.charCodeAt(n), t = Math.imul(t, 16777619) >>> 0;
  return t.toString(16).padStart(8, "0");
}
function ey(e) {
  const t = _t(e);
  return typeof t.vault_user_handle == "string" && t.vault_user_handle.length > 0 ? Qw(t.vault_user_handle) : `wrap-${q2(e)}`;
}
function W2(e) {
  return Qw(e);
}
function Ql(e) {
  if (typeof window > "u" || typeof BroadcastChannel > "u" || !e) {
    zi();
    return;
  }
  const t = `${j2}${e}`;
  Lc !== t && (zi(), Lc = t, Di = new BroadcastChannel(t), Di.onmessage = (n) => {
    const r = n.data;
    r?.type === "lock" && r.scopeId === e && ht({ broadcast: !1, reason: "manual-lock" });
  });
}
function G2() {
  V.scopeId && (Ql(V.scopeId), Di?.postMessage({ type: "lock", scopeId: V.scopeId }));
}
function Lt() {
  return new Error("vault-operation-aborted");
}
function ty(e = {}) {
  ln += 1;
  for (const t of Cs)
    t.abort(Lt());
  Cs.clear();
  for (const [t, n] of nt)
    e.preserveAutoLockOperations && n.surviveAutoLock || (t.abort(Lt()), nt.delete(t));
}
function tt(e) {
  const t = { ..._t(e) };
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return t;
}
function rn(e, t) {
  const n = [[e, t]];
  for (; n.length; ) {
    const [r, i] = n.pop();
    if (r === i) continue;
    if (r === null || i === null || typeof r != "object" || typeof i != "object" || Array.isArray(r) !== Array.isArray(i)) return !1;
    const o = Object.keys(r);
    if (o.length !== Object.keys(i).length) return !1;
    for (const s of o) {
      if (!Object.hasOwn(i, s)) return !1;
      n.push([r[s], i[s]]);
    }
  }
  return !0;
}
const nt = /* @__PURE__ */ new Map();
function ny(e) {
  if (nt.size === 0) return;
  const t = tt(e);
  for (const [n, r] of nt)
    rn(r.root, t) || n.abort(Lt());
}
function ha(e, t = {}) {
  Rs();
  const n = tt(e);
  if (V.wrapMeta && !rn(tt(V.wrapMeta), n) || (pt(e), !V.wrapMeta || !rn(tt(V.wrapMeta), n))) throw Lt();
  for (const l of nt.keys()) l.abort(Lt());
  nt.clear();
  const r = ++Nr, i = ln, o = t.surviveAutoLock === !0, s = o ? Gu() : Hc(), a = Gu(), c = new AbortController();
  return nt.set(c, { root: n, surviveAutoLock: o }), Ql(V.scopeId), {
    freshSetup: s,
    signal: c.signal,
    assertCurrent: () => {
      if (Rs(), c.signal.aborted || r !== Nr || !o && i !== ln || !o && s !== Hc() || !V.wrapMeta || !rn(tt(V.wrapMeta), n)) throw Lt();
    },
    lockIfCurrent: (l = {}) => c.signal.aborted || r !== Nr ? !1 : ry(i, n, l),
    release: (l = {}) => {
      const d = !l.completed && !c.signal.aborted && r === Nr && a && !V.vmk && V.freshSetup && V.wrapMeta !== null && rn(tt(V.wrapMeta), n);
      nt.delete(c), c.abort(Lt()), d && iy(), !V.vmk && nt.size === 0 && zi();
    }
  };
}
function ry(e, t, n = {}) {
  return e !== ln || !V.vmk || !V.wrapMeta || !rn(tt(V.wrapMeta), t) ? !1 : (ht(n), !0);
}
function iy() {
  V.wrapMeta = null, V.freshSetup = !1, V.scopeId = null;
}
function Z2(e = {}) {
  V.vmk?.fill(0), V.vmk = null, sn = null, Jr = null, Jl(), e.preserveLockChannel || zi(), V.freshSetup && !e.preserveFreshSetupRoot && iy();
}
function Y2() {
  return sn !== null && Date.now() >= sn;
}
function Rs() {
  return V.vmk && Y2() ? (ht({ broadcast: !1, reason: "auto-lock" }), !1) : V.vmk !== null;
}
function oy(e) {
  const t = setTimeout(() => {
    ur !== t || Jr !== e || e.epoch !== ln || !V.vmk || (ur = null, ht({ broadcast: !1, reason: "auto-lock" }));
  }, Math.max(0, e.expiresAt - Date.now()));
  ur = t;
}
function sy(e, t = Le()) {
  if (!V.vmk)
    throw new Error("vault VMK is not loaded");
  const n = t.windowSeconds * 1e3;
  return sn = Date.now() + n, Jr = { epoch: ln, expiresAt: sn, pendingCommits: 0 }, Jl(), oy(Jr), Jw(e), sn;
}
function X2() {
  const e = Jr;
  if (!V.vmk || !e) return () => {
  };
  e.pendingCommits += 1, Jl();
  let t = !1;
  return () => {
    if (!t && (t = !0, e.pendingCommits -= 1, !(Jr !== e || e.epoch !== ln || !V.vmk || e.pendingCommits !== 0 || ur !== null))) {
      if (e.expiresAt <= Date.now()) {
        ht({ broadcast: !1, reason: "auto-lock" });
        return;
      }
      oy(e);
    }
  };
}
function J2(e) {
  if (e instanceof S && e.retryable) return !0;
  const t = e instanceof Error ? e.message : String(e);
  return t === "operation-cancelled" || t === "operation-superseded" || t === "passkey-cancelled" || t === "vault-operation-aborted";
}
function Q2(e) {
  if (e.signal.aborted || e.epoch !== ln || !V.vmk)
    throw Lt();
}
async function wa(e, t = {}) {
  if (!Rs() || !V.vmk || !V.wrapMeta)
    throw new Error("vault-locked");
  const n = V.wrapMeta, r = t.expectedWrapMeta === void 0 ? void 0 : tt(t.expectedWrapMeta);
  if (r !== void 0 && !rn(tt(n), r)) throw Lt();
  const i = new Uint8Array(V.vmk), o = ln, s = Nr, a = new AbortController();
  Cs.add(a), r !== void 0 && nt.set(a, { root: r, surviveAutoLock: !1 });
  const c = {
    epoch: o,
    signal: a.signal,
    assertCurrent: () => Q2(c)
  };
  let l = null;
  try {
    c.assertCurrent();
    const d = await e(i, n, c);
    return c.assertCurrent(), t.renewOnSuccess !== !1 && sy("renew"), c.assertCurrent(), t.beforeSuccess && (l = X2(), await t.beforeSuccess(), c.assertCurrent(), l(), l = null), d;
  } catch (d) {
    throw J2(d) || (r !== void 0 ? !a.signal.aborted && s === Nr && ry(o, r, { broadcast: !0, reason: "manual-lock" }) : ht({ broadcast: !0, reason: "manual-lock" })), d;
  } finally {
    l?.(), Cs.delete(a), nt.delete(a), i.fill(0);
  }
}
function Hc() {
  return V.vmk !== null && V.freshSetup;
}
function Gu() {
  return V.freshSetup && V.wrapMeta !== null;
}
function ay(e) {
  ty(), V.vmk?.fill(0), V.vmk = e.vmk, V.wrapMeta = e.wrapMeta, V.freshSetup = e.freshSetup, V.scopeId = e.scopeId, Ql(e.scopeId);
  const t = { state: "unlocked", expiresAt: sy("unlock", e.policy) };
  if (e.onCommitted) {
    const n = ha(e.wrapMeta);
    try {
      e.onCommitted(n);
    } catch (r) {
      throw n.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), n.release(), r;
    }
  }
  return t;
}
function ht(e = {}) {
  e.broadcast && G2();
  const t = e.reason === "auto-lock", n = t && V.freshSetup && [...nt.values()].some((r) => r.surviveAutoLock);
  return ty({ preserveAutoLockOperations: t }), Z2({
    preserveFreshSetupRoot: n,
    preserveLockChannel: t && nt.size > 0
  }), Jw(e.reason ?? "manual-lock"), { state: "locked" };
}
function pt(e) {
  Rs();
  const t = e ? Dw(e) : void 0;
  if (t && ny(t), V.vmk)
    return {
      state: "unlocked",
      expiresAt: sn ?? void 0,
      ...V.freshSetup ? { freshSetup: !0 } : {}
    };
  if (t) {
    const n = V.wrapMeta !== null && rn(tt(V.wrapMeta), tt(t));
    V.freshSetup && !n && (V.freshSetup = !1), V.wrapMeta = t, V.scopeId = ey(t);
  }
  return V.wrapMeta ? { state: "locked" } : { state: "needs-setup" };
}
function ed(e) {
  const t = Dw(e), n = ey(t), r = V.wrapMeta !== null && rn(tt(V.wrapMeta), tt(t));
  return ny(t), V.freshSetup && !r && (V.freshSetup = !1), V.vmk && !r && ht({ broadcast: !1, reason: "manual-lock" }), V.wrapMeta = t, V.scopeId = n, { wrapMeta: t, scopeId: n };
}
function ek() {
  ht({ broadcast: !1, reason: "unload" }), zi();
}
const Po = "Avibe Vault", Zu = "avibe-vault";
function pr(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function Dn(e) {
  const t = new ArrayBuffer(e.byteLength);
  return new Uint8Array(t).set(e), t;
}
function cy() {
  return Dn(crypto.getRandomValues(new Uint8Array(32)));
}
function ly(e) {
  try {
    return ve(e);
  } catch {
    return null;
  }
}
function ya(e, t) {
  if (e instanceof ArrayBuffer || ArrayBuffer.isView(e))
    return Dn(Hw(e));
  if (typeof e == "string") {
    const n = ly(e);
    return Dn(n ?? new TextEncoder().encode(e));
  }
  if (Array.isArray(e))
    return Dn(Uint8Array.from(e));
  throw new Error("webauthn bytes are missing");
}
function Wa(e) {
  if (typeof e != "object" || e === null || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null)
    throw new Error("invalid webauthn creation options object");
  return e;
}
function tk(e) {
  if (typeof e != "string" || e.length === 0 || e.length > 88 || !/^[A-Za-z0-9+/_-]+={0,2}$/.test(e) || /[+/]/.test(e) && /[-_]/.test(e))
    throw new Error("invalid webauthn user.id encoding");
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = ly(t);
  if (!n || n.byteLength === 0 || n.byteLength > 64)
    throw new Error("webauthn user.id must be 1-64 bytes");
  const r = le(n);
  if (t !== r && t !== r.replace(/=+$/, ""))
    throw new Error("invalid webauthn user.id encoding");
  return Dn(n);
}
function nk(e) {
  const t = ya(e);
  if (t.byteLength === 0 || t.byteLength > 64)
    throw new Error("vault user handle must be 1-64 bytes");
  return t;
}
function Ls(e) {
  if (Array.isArray(e))
    return e.map((t) => {
      const n = pr(t);
      if (!n || n.type !== "public-key")
        throw new Error("invalid WebAuthn credential descriptor");
      return {
        type: "public-key",
        id: ya(n.id),
        ...Array.isArray(n.transports) ? { transports: n.transports } : {}
      };
    });
}
function Yu(e) {
  return !Array.isArray(e) || e.length === 0 ? [
    { type: "public-key", alg: -7 },
    { type: "public-key", alg: -257 }
  ] : e.map((t) => {
    const n = pr(t);
    if (!n || n.type !== "public-key" || typeof n.alg != "number")
      throw new Error("invalid WebAuthn pubKeyCredParams");
    return { type: "public-key", alg: n.alg };
  });
}
function Xu(e) {
  return {
    ...pr(e) ?? {},
    residentKey: "required",
    userVerification: "required"
  };
}
function Ju(e) {
  if (e === "none" || e === "indirect" || e === "direct" || e === "enterprise") return e;
}
function rk(e) {
  const t = pr(e) ?? {};
  return { ...t, prf: pr(t.prf) ?? {} };
}
function Ft() {
  return window.location.hostname;
}
function ik(e) {
  const t = e.authzCreationOptions === void 0 ? void 0 : Wa(e.authzCreationOptions), n = t && Object.prototype.hasOwnProperty.call(t, "webauthn") ? Wa(t.webauthn) : t, r = typeof t?.challenge_id == "string" ? t.challenge_id : void 0, i = pr(n?.rp), o = typeof i?.id == "string" ? i.id : void 0;
  if (o && o !== e.rpId)
    throw new Error("webauthn rp_id does not match sandbox host");
  if (!n)
    return {
      options: {
        rp: { name: Po, id: e.rpId },
        user: {
          id: nk(e.vaultUserHandle),
          name: e.vaultUserHandle || Zu,
          displayName: e.displayName || Po
        },
        challenge: cy(),
        pubKeyCredParams: Yu(void 0),
        authenticatorSelection: Xu(void 0),
        extensions: { prf: {} }
      }
    };
  const s = Wa(n.user);
  return {
    options: {
      rp: {
        name: typeof i?.name == "string" ? i.name : Po,
        id: e.rpId
      },
      user: {
        id: tk(s.id),
        name: typeof s.name == "string" ? s.name : e.vaultUserHandle || Zu,
        displayName: typeof s.displayName == "string" ? s.displayName : e.displayName || Po
      },
      challenge: ya(n.challenge),
      pubKeyCredParams: Yu(n.pubKeyCredParams),
      authenticatorSelection: Xu(n.authenticatorSelection),
      extensions: rk(n.extensions),
      ...Ls(n.excludeCredentials) ? { excludeCredentials: Ls(n.excludeCredentials) } : {},
      ...typeof n.timeout == "number" ? { timeout: n.timeout } : {},
      ...Ju(n.attestation) ? { attestation: Ju(n.attestation) } : {}
    },
    ...r ? { challengeId: r } : {}
  };
}
function ok(e) {
  if (e.length === 0) throw new Error("passkey-not-configured");
  if (e.length > 1) throw new Error("passkey-multiple-not-supported");
  return e[0];
}
function sk(e, t) {
  const n = ok(e), r = {
    challenge: cy(),
    rpId: t,
    userVerification: "required",
    extensions: o2(n.prfSalt)
  };
  return n.credentialId && (r.allowCredentials = [
    {
      type: "public-key",
      id: Dn(ve(n.credentialId))
    }
  ]), r;
}
function ak(e, t, n) {
  const r = {
    challenge: Dn(n),
    rpId: t,
    userVerification: "required"
  }, i = e.filter((o) => o.credentialId).map((o) => ({ type: "public-key", id: Dn(ve(o.credentialId)) }));
  return i.length > 0 && (r.allowCredentials = i), r;
}
function ck(e, t = Ft()) {
  const n = pr(e);
  if (!n) throw new Error("webauthn assertion options are missing");
  const r = typeof n.rpId == "string" ? n.rpId : typeof n.rp_id == "string" ? n.rp_id : void 0;
  if (r && r !== t)
    throw new Error("webauthn rpId does not match sandbox host");
  return {
    challenge: ya(n.challenge),
    rpId: t,
    userVerification: "required",
    ...Ls(n.allowCredentials) ? { allowCredentials: Ls(n.allowCredentials) } : {},
    ...typeof n.timeout == "number" ? { timeout: n.timeout } : {}
  };
}
function dy(e, t) {
  return {
    publicKey: e,
    ...t ? { signal: t } : {}
  };
}
function uy(e) {
  return {
    id: e.id,
    rawId: le(e.rawId),
    type: e.type
  };
}
function lk(e) {
  const t = e.response, n = typeof t.getTransports == "function" ? t.getTransports() : [];
  return {
    ...uy(e),
    response: {
      clientDataJSON: le(t.clientDataJSON),
      attestationObject: le(t.attestationObject),
      transports: n
    }
  };
}
function fy(e) {
  const t = e.response;
  return {
    ...uy(e),
    response: {
      clientDataJSON: le(t.clientDataJSON),
      authenticatorData: le(t.authenticatorData),
      signature: le(t.signature),
      userHandle: t.userHandle ? le(t.userHandle) : null
    }
  };
}
function dk(e) {
  const n = e?.getClientExtensionResults()?.prf?.results?.first;
  if (!n) throw new Error("passkey-prf-unavailable");
  const r = Hw(n, "passkey PRF output");
  if (r.byteLength === 0) throw new Error("passkey-prf-unavailable");
  return r;
}
async function ga(e, t, n) {
  const r = await navigator.credentials.get(
    dy(sk(e, t), n)
  );
  if (!r) throw new Error("passkey-cancelled");
  const i = dk(r), o = le(r.rawId), s = e.find((a) => a.credentialId === o);
  return { prfOutput: i, prfSalt: s?.prfSalt ?? e[0].prfSalt, credentialId: o };
}
async function uk(e, t, n, r) {
  if (!await navigator.credentials.get(
    dy(ak(e, t, n), r)
  )) throw new Error("passkey-cancelled");
}
async function fk(e) {
  const t = await navigator.credentials.get({
    publicKey: ck(e)
  });
  if (!t) throw new Error("passkey-cancelled");
  return fy(t);
}
const pk = /ancestor|not the same as its|cross-?origin|different origin/i;
function py(e) {
  return typeof e?.name == "string" ? e.name : "";
}
function hk(e) {
  return e instanceof Error || typeof e?.message == "string" ? e.message : typeof e == "string" ? e : "";
}
function hy(e) {
  const t = py(e);
  return t === "SecurityError" || t === "NotSupportedError" || pk.test(hk(e));
}
function wy(e) {
  return py(e) === "NotAllowedError" && !hy(e);
}
function td(e) {
  const { options: t, challengeId: n } = ik(e);
  return navigator.credentials.create({
    publicKey: t
  }).then((i) => {
    if (!i) throw new Error("passkey-cancelled");
    const o = le(i.rawId), s = lk(i), a = e.authzCreationOptions !== void 0;
    return {
      credentialId: o,
      ...a ? { authzRegistration: n ? { challenge_id: n, credential: s } : s } : {}
    };
  });
}
const Nc = {
  en: {
    "common.cancel": "Cancel",
    "common.continue": "Continue",
    "common.done": "Done",
    "sandbox.intro": "Your protected vault keys are created and used here, isolated from the rest of Avibe. This runs entirely in your browser — Avibe's servers only serve this code, never your keys.",
    "authorize.waiting": "Preparing your approval…",
    "authorize.waitingLong": "Still waiting for Avibe. If nothing appears, close this window and approve again in Avibe.",
    "authorize.continuingTitle": "One moment",
    "authorize.continuing": "Checking the request. Keep this window open.",
    "authorize.continueInAvibe": "Continue in Avibe.",
    "setup.title": "Create vault passkey",
    "setup.subtitle": "Protected vault setup",
    "setup.iframeBody": "Create a passkey in this sandbox frame. Your vault key stays on this origin.",
    "setup.topLevelBody": "Confirm to create a resident passkey on this sandbox origin. Your vault key stays in this browser.",
    "setup.createPasskey": "Create passkey",
    "setup.finish": "Finish setup",
    "setup.ready": "Ready.",
    "setup.readyOnOrigin": "Ready on this origin.",
    "setup.popupBlocked": "Popup was blocked. Tap Create passkey again.",
    "setup.popupPrompt": "Create the passkey in the new window.",
    "setup.createdFinish": "Passkey created. Tap Finish setup to continue.",
    "setup.passkeyPrompt": "Follow your browser passkey prompt...",
    "setup.requestMissing": "Setup request is missing.",
    "setup.requestInvalid": "Setup request is invalid.",
    "setup.created": "Passkey created.",
    "unlock.sessionTitle": "Unlock vault",
    "unlock.sessionSubtitle": "Available in this browser for {{minutes}} min",
    "unlock.sessionBody": "Use your passkey once. While the vault stays unlocked, access requests only need confirmation; signing still verifies your passkey every time.",
    "plaintext.copyTitle": "Copy protected value",
    "plaintext.title": "View secret",
    "plaintext.valueLabel": "Value",
    "plaintext.show": "Show",
    "plaintext.hide": "Hide",
    "plaintext.copied": "Copied",
    "plaintext.copyRow": "Copy {{label}}",
    "plaintext.copiedRow": "Copied {{label}}",
    "plaintext.showRow": "Show {{label}}",
    "plaintext.hideRow": "Hide {{label}}",
    "plaintext.hiddenValue": "Hidden",
    "plaintext.copyReadyRow": "Passkey confirmed for {{label}}. Click its Copy again to write it to the clipboard.",
    "plaintext.body": "Values are shown only in this secure window.",
    "plaintext.copy": "Copy",
    "plaintext.copyReady": "Passkey confirmed. Click Copy again to write to clipboard.",
    "plaintext.copyFailed": "Couldn't copy. Try again.",
    "plaintext.totpTitle": "2FA code",
    "plaintext.totpBody": "Live code updates automatically inside this secure window.",
    "plaintext.totpCountdown": "{{seconds}}s",
    "plaintext.totpInvalid": "Invalid 2FA secret",
    "reveal.showConfirmTitle": "View secret",
    "reveal.showSecretTitle": "View secret",
    "reveal.confirmSecretBody": "Continue to show this secret's values in this window. The plaintext will not be returned to Avibe.",
    "reveal.openWindowTitle": "Approved",
    "reveal.openWindowBody": "The values open in the secure window.",
    "reveal.openWindowBodyOne": "The value opens in the secure window.",
    "reveal.openWindow": "Open window",
    "reveal.confirmBody": "Continue to show the value in this window. The plaintext will not be returned to Avibe.",
    "sign.title": "Sign protected operation",
    "hd.stepsLabel": "Steps",
    "hd.stepSetup": "Set up",
    "hd.stepBackup": "Write it down",
    "hd.stepCheck": "Check",
    "hd.generateHint": "Next you get 12 words; write them down, then tap 3 of them to check.",
    "hd.generateCta": "Generate the words",
    "hd.importHint": "Each word is checked as you paste, and account #0’s addresses show so you can compare before creating.",
    "hd.importCta": "Import wallet",
    "hd.createCta": "Create wallet",
    "hd.passphraseTitle": "Add a passphrase (optional)",
    "hd.passphraseFolded": "Most people don’t need one",
    "hd.passphraseSet": "Set",
    "hd.passphraseBody": "The passphrase and the words together decide the wallet’s addresses. Recovering it needs the words plus this exact passphrase; forget it and the wallet can’t be recovered.",
    "hd.passphraseLabel": "Passphrase",
    "hd.passphraseAgain": "Enter it again",
    "hd.passphraseMismatch": "The two entries don’t match.",
    "hd.passphraseMatch": "They match. Case and spaces count.",
    "hd.passphraseHint": "Case and spaces count and are kept as typed. Leave both empty for none.",
    "hd.passphraseConfirmPending": "Enter the passphrase again to continue.",
    "hd.passphraseBackupReminder": "This wallet also has a passphrase. Write it down separately from the words: recovering needs both, and the passphrase must be exact.",
    "hd.backupTitle": "Write these {{count}} words down, in order",
    "hd.backupBody": "Avibe won’t show them again after saving. If this computer fails or you move wallets, this backup is the only way back.",
    "hd.backupShow": "Show the {{count}} words",
    "hd.backupScreen": "Make sure no one can see your screen",
    "hd.backupCopy": "Copy",
    "hd.backupCopied": "Copied",
    "hd.backupHide": "Hide",
    "hd.backupClipboard": "Other apps can read the clipboard; paper is safer.",
    "hd.backupAgentNote": "Agents never need these words to sign; they are only for recovery. Never send them to an Agent or a chat.",
    "hd.backupDone": "I wrote them down",
    "hd.hiddenWord": "•••••",
    "hd.checkTitle": "Using your paper, pick these 3 words",
    "hd.checkBody": "Three taps to prove the backup works.",
    "hd.checkWord": "Word #{{position}}",
    "hd.checkWrong": "Word #{{position}} doesn’t match.",
    "hd.checkWrongHint": "Tap “See the words” and compare word #{{position}} on your paper; it may be miscopied.",
    "hd.checkAgain": "See the words",
    "hd.importLabel": "Paste the phrase",
    "hd.importPlaceholder": "12 or 24 English words separated by spaces. Each word is checked as you paste.",
    "hd.importLocal": "The phrase stays on this computer and never reaches a chat or a model.",
    "hd.importOk": "{{count}} words · checksum OK",
    "hd.importUnknown": "Word #{{position}}, “{{word}}”, is not a seed phrase word.",
    "hd.importDidYouMean": "Did you mean “{{word}}”?",
    "hd.importUse": "Use {{word}}",
    "hd.importChecksum": "All {{count}} words are valid, but together they fail the checksum.",
    "hd.importChecksumHint": "Usually one word was copied as another valid word, or two are swapped. Compare each word with your original.",
    "hd.importCount": "A phrase has 12, 15, 18, 21 or 24 words; this one has {{count}}.",
    "hd.importPassphrase": "Passphrase (optional)",
    "hd.importPassphraseFolded": "Most wallets don’t use one",
    "hd.importPassphraseHint": "Only if your old wallet used one. A wrong passphrase gives no error, just different addresses, so check them below.",
    "hd.importPreviewTitle": "Compare with your old wallet’s first account",
    "hd.importPreviewHint": "MetaMask’s Account 1 and Phantom’s first account show the same EVM and Solana addresses. The Taproot address shows only in wallets that support Taproot, such as Phantom.",
    "hd.btcTaprootInfo": "This is a Taproot address (starts with bc1p). Phantom and some other wallets show a SegWit address (bc1q) by default; switch them to Taproot before comparing.",
    "hd.accountIndex": "#{{account}}",
    "hd.back": "Back",
    "hd.showValue": "Show value",
    "hd.hideValue": "Hide value",
    "hd.title": "Seed phrase wallet",
    "hd.reviewEvm": "ETH",
    "hd.reviewBitcoin": "BTC · Taproot",
    "hd.reviewSolana": "Solana",
    "hd.passkeyNote": "Saving is confirmed with your passkey; the secure window then reopens the encrypted result to check it before handing the encrypted result to Avibe.",
    "hd.working": "Saving and checking…",
    "hd.unlockTitle": "Unlock protected wallet",
    "hd.unlockBody": "Unlock with your passkey. After checking the account and address, click Confirm sign to complete this signature.",
    "hd.unlockBodyStrict": "First unlock with your passkey. Then review the actual account and derivation path and use your passkey again to approve this signature.",
    "sign.unlockBody": "Unlock with your passkey. After checking this signature, click Confirm sign.",
    "review.field.walletAccount": "Wallet account",
    "review.group.hdAccount": "Protected wallet account",
    "sign.confirm": "Confirm sign",
    "review.details": "Details",
    "review.copy": "Copy",
    "review.copied": "Copied",
    "review.copySelected": "Selected; copy with the keyboard",
    "review.kind.solanaSystemTransfer": "Solana · SOL transfer",
    "review.kind.solanaTokenTransfer": "Solana · token transfer",
    "review.kind.solanaTransaction": "Solana transaction",
    "review.kind.evmTransaction": "EVM transaction",
    "review.kind.bitcoinTransfer": "Bitcoin · Taproot (P2TR) transfer",
    "review.kind.eip712": "Ethereum · typed data (EIP-712)",
    "review.kind.erc2612Permit": "Token authorization · ERC-2612 permit",
    "review.kind.permit2Allowance": "Token authorization · Permit2 allowance",
    "review.kind.permit2Transfer": "Token transfer authorization · Permit2 (one-time)",
    "review.field.typedField": "{{name}}",
    "review.field.domainName": "Domain name",
    "review.field.verifyingContract": "Verifying contract",
    "review.field.primaryType": "Primary type",
    "review.field.spender": "Spender",
    "review.field.permitAmount": "Allowance amount",
    "review.field.permitOwner": "Owner (in message)",
    "review.field.permitDeadline": "Signature deadline",
    "review.field.permitNonce": "Permit nonce",
    "review.field.permitToken": "Token {{index}}",
    "review.field.permitTokenAmount": "Token {{index}} amount",
    "review.field.permitExpiration": "Token {{index}} allowance expires",
    "review.field.moreTokens": "More tokens",
    "review.field.signatureDeadline": "Signature deadline",
    "review.field.moreFields": "More fields",
    "review.field.notInTypedHash": "Outside the typed-data hash",
    "review.field.typedTypes": "Types",
    "review.field.typedData": "Complete typed data",
    "review.note.unknownChain": "unrecognized chain ID",
    "review.note.notInTypedHash": "not in the typed-data hash",
    "review.note.messageNotHashed": "the message is not hashed",
    "review.note.fieldsOutsideHash": "{{count}} values present but not signed by the typed data; see Details",
    "review.note.rawTokenUnits": "raw token units",
    "review.note.permitDeadline": "the permit must be used by this time; not how long the allowance lasts",
    "review.note.permit2Expiration": "allowance expiry; 0 means it expires in the block it is used",
    "review.note.signatureDeadline": "the signature must be used by this time",
    "review.note.moreInRawData": "and {{count}} more in the complete typed data",
    "review.note.pathShortened": "path shortened; complete in the typed data",
    "review.warning.tokenAuthorization": "This signature lets the spender move your tokens.",
    "review.warning.unlimitedAllowance": "Unlimited amount: the allowance is the largest value the field can hold.",
    "review.warning.oneTimeTransfer": "This signature lets the spender make one transfer of your tokens.",
    "review.warning.maximumOneTimeTransfer": "The permitted amount is the largest value the field can hold, for that one transfer.",
    "review.group.typedDomain": "Domain",
    "review.group.typedMessage": "Message",
    "review.group.notInTypedHash": "Outside the typed-data hash",
    "review.field.network": "Network",
    "review.field.returnToKey": "Returning to this key",
    "review.field.returnAmount": "Return amount",
    "review.field.fee": "Fee",
    "review.field.feeRate": "Fee rate",
    "review.field.netLeaving": "Net leaving this key",
    "review.field.send": "Send",
    "review.field.recipientAddress": "Recipient address",
    "review.value.unlimited": "Unlimited",
    "review.value.maximumOneTime": "Maximum, for one transfer only",
    "review.note.exactInDetails": "exact value in Details",
    "review.kind.erc20Transfer": "Token transfer (ERC-20 format)",
    "review.kind.tokenApprove": "Token authorization · approve",
    "review.kind.tokenIncreaseAllowance": "Token authorization · increaseAllowance",
    "review.field.transferTo": "To",
    "review.field.tokenContract": "Token contract",
    "review.field.approvalValue": "Allowance or NFT token ID",
    "review.field.allowanceIncrease": "Allowance increase",
    "review.field.nativeTransfer": "Transfer",
    "review.field.maxEntries": "Entries at the maximum",
    "review.value.maximum": "Maximum",
    "review.value.maximumIncrease": "Maximum increase",
    "review.note.addedToAllowance": "added to the current allowance; the resulting total is not in this transaction",
    "review.note.moreEntriesInDetails": "{{count}} more, see Details",
    "review.note.ofEntries": "of {{count}} entries",
    "review.warning.maximumApproval": "This value is the largest uint256. If it is an ERC-20 allowance, that usually means unlimited; it may also be an NFT token ID.",
    "review.amount.baseUnitsDecimals": "({{value}} base units, decimals {{count}})",
    "review.time.raw": "({{value}})",
    "review.time.noDate": "(no calendar date for this value)",
    "review.field.internalKey": "Internal key",
    "review.field.outputKey": "Taproot output key",
    "review.field.input": "Input",
    "review.field.inputAmount": "Input amount",
    "review.field.outputIndexed": "Output {{index}}",
    "review.field.outputAmountIndexed": "Output {{index}} amount",
    "review.field.signedVsize": "Signed size",
    "review.field.sequence": "Sequence",
    "review.field.locktime": "Locktime",
    "review.field.unsignedTxid": "Unsigned transaction ID",
    "review.field.prevoutScript": "Spent output script",
    "review.note.requesterNetwork": "selected by the requester, not proven on chain",
    "review.note.networkNotChainProof": "selected by the requester; not chain proof. Verify the destination and funding independently, and do not treat testnet or Signet as safer.",
    "review.note.recipient": "recipient",
    "review.note.sameKeyReturn": "returns to this key",
    "review.note.vbytes": "vB",
    "review.note.rbfSignals": "signals RBF",
    "review.note.rbfDoesNotSignal": "does not signal RBF",
    "review.warning.highFee": "This fee is above the V1 review threshold (100 sat/vB or 2% of the input).",
    "review.kind.bitcoinLegacyTransfer": "Bitcoin · Legacy (P2PKH) transfer",
    "review.kind.bitcoinNativeTransfer": "Bitcoin · Native SegWit (P2WPKH) transfer",
    "review.field.returnToAccount": "Returning to this wallet account",
    "review.field.netLeavingAccount": "Net leaving this wallet account",
    "review.field.addressType": "Address type",
    "review.field.derivationPath": "Derivation path",
    "review.field.sighashType": "Signature hash type",
    "review.field.digestAlgorithm": "Digest algorithm",
    "review.field.scriptCode": "Script code (BIP143)",
    "review.field.vsizeRange": "Signed size",
    "review.field.feeRateRange": "Fee rate",
    "review.field.unsignedTemplateHash": "Unsigned template hash",
    "review.field.parentTransaction": "Funding transaction (complete)",
    "review.field.parentTxid": "Funding transaction ID",
    "review.field.outputScriptIndexed": "Output {{index}} script",
    "review.note.sameAccountReturn": "returns to this wallet account",
    "review.note.scriptP2pkh": "P2PKH (Legacy)",
    "review.note.scriptP2sh": "P2SH",
    "review.note.scriptP2wpkh": "P2WPKH (Native SegWit)",
    "review.note.scriptP2wsh": "P2WSH",
    "review.note.scriptP2tr": "P2TR (Taproot)",
    "review.note.legacyAmountFromParent": "matches the complete funding transaction in Details; not proof that it is confirmed or unspent",
    "review.note.legacyNoAmountField": "a Legacy signature does not commit to this amount directly; the verified funding transaction binds it indirectly",
    "review.note.nativeAmountSupplied": "supplied by the requester and committed by this signature; not independently verified on chain",
    "review.note.nativeFormOnly": "requested native form only; check the actual output and assembly before broadcasting",
    "review.field.requestedPrevoutScript": "Requested spent-output script",
    "review.note.requestedNativeScript": "this key's Native SegWit script, as requested; the signature does not prove the spent output uses it",
    "review.note.scriptFromParent": "matches the selected output of the funding transaction",
    "review.note.notFinalTxid": "not the final transaction ID: the Legacy signature changes it",
    "review.note.finalTxidUnchanged": "also the final transaction ID; the witness changes only the wtxid",
    "review.note.sizeRange": "the exact size depends on the signature; the fee limit uses the smallest size",
    "review.field.signingKey": "Signing key",
    "review.field.signingAddress": "Signing address",
    "review.field.publicKey": "Public key",
    "review.field.from": "From",
    "review.field.to": "To",
    "review.field.fromTokenAccount": "From token account",
    "review.field.toTokenAccount": "To token account",
    "review.field.mint": "Mint",
    "review.field.amount": "Amount",
    "review.field.program": "Program",
    "review.field.undecodedInstruction": "Undecoded instruction",
    "review.field.durableNonce": "Includes a durable-nonce advance instruction",
    "review.field.nonceAccount": "Nonce account",
    "review.field.nonceAuthority": "Nonce authority (as encoded)",
    "review.field.recentBlockhashesSysvar": "RecentBlockhashes sysvar",
    "review.field.instruction": "Instruction",
    "review.field.instructions": "Instructions",
    "review.field.transferSol": "{{index}} · SOL transfer",
    "review.field.transferToken": "{{index}} · Token transfer",
    "review.field.transferTokenNoMint": "{{index}} · Token transfer · mint not in instruction",
    "review.field.moreTransfers": "More transfers",
    "review.field.moreUndecoded": "More undecoded instructions",
    "review.field.authority": "Authority",
    "review.field.accountIndexes": "Account indexes",
    "review.field.data": "Data",
    "review.field.messageFormat": "Message format",
    "review.field.feePayer": "Fee payer",
    "review.field.blockhashOrNonce": "Blockhash or nonce value",
    "review.field.scheme": "Signature scheme",
    "review.field.account": "Account {{index}}",
    "review.field.message": "Complete message",
    "review.field.chainId": "Chain ID",
    "review.field.contract": "To",
    "review.field.value": "Value",
    "review.field.selector": "Selector",
    "review.field.type": "Type",
    "review.field.nonce": "Nonce",
    "review.field.gas": "Gas limit",
    "review.field.maxFeePerGas": "Max fee per gas",
    "review.field.gasPrice": "Gas price",
    "review.field.maxPriorityFeePerGas": "Max priority fee per gas",
    "review.field.call": "Call",
    "review.field.argument": "Argument {{index}} · {{name}}",
    "review.field.initCode": "Contract init code",
    "review.field.calldata": "Complete calldata",
    "review.field.unsignedTransaction": "Unsigned transaction",
    "review.field.digest": "Signing digest",
    "review.note.wei": "wei",
    "review.note.baseUnits": "base units",
    "review.note.decimals": "decimals {{count}}",
    "review.note.bytes": "{{count}} bytes",
    "review.note.dataBytes": "{{count}} bytes of data",
    "review.note.notDecoded": "not decoded",
    "review.note.transfersDecoded": "{{count}} decoded transfers",
    "review.note.instructionsNotDecoded": "{{count}} not decoded",
    "review.note.nonceAdvances": "{{count}} nonce advances",
    "review.note.moreInDetails": "and {{count}} more, see Details",
    "review.note.moreInstructionsInDetails": "and {{count}} more, see Details",
    "review.note.argumentsInDetails": "{{count}} arguments in Details",
    "review.note.contractCreation": "contract creation",
    "review.note.signer": "signer",
    "review.note.writable": "writable",
    "review.note.readOnly": "read-only",
    "review.note.systemProgram": "System Program",
    "review.note.tokenProgram": "SPL Token Program",
    "review.group.request": "Request",
    "review.group.transaction": "Transaction",
    "review.group.accounts": "Accounts in message",
    "review.group.instruction": "Instruction {{index}}",
    "review.group.call": "Decoded call",
    "review.group.exact": "Exact content to sign",
    "bitcoin.signingIdentity": `BIP341 Taproot key-path Schnorr (BIP86 empty tree)
Internal key: {{key}}`,
    "bitcoin.title": "Review Bitcoin Taproot payment",
    "bitcoin.network": "Network (requester's selection): {{network}}",
    "bitcoin.networkWarning": "This network label is not chain proof. Verify the destination and funding independently; do not treat testnet or Signet as safer.",
    "bitcoin.input": "Input: {{txid}}:{{vout}}",
    "bitcoin.inputAmount": "Input amount: {{sats}} sats ({{btc}} BTC)",
    "bitcoin.outputs": "Outputs",
    "bitcoin.output": "Output {{index}}: {{address}} · {{sats}} sats ({{btc}} BTC) · {{role}}",
    "bitcoin.sameKeyReturn": "same-key return",
    "bitcoin.recipient": "recipient",
    "bitcoin.fee": "Fee: {{sats}} sats ({{btc}} BTC) · {{rate}}",
    "bitcoin.vsize": "Signed vsize: {{vsize}} vB",
    "bitcoin.rbfSignals": "This transaction signals RBF.",
    "bitcoin.rbfDoesNotSignal": "This transaction does not signal RBF.",
    "bitcoin.netLeaving": "Net value leaving this key: {{sats}} sats ({{btc}} BTC)",
    "bitcoin.unsignedTxid": "Unsigned transaction ID: {{txid}}",
    "bitcoin.outputKey": "Taproot output key Q: {{key}}",
    "bitcoin.highFeeWarning": "Warning: this fee is above the V1 review threshold (100 sat/vB or 2% of input).",
    "sign.blindNotice": "Some content is not decoded; approving it is blind signing.",
    "evm.title": "EVM transaction on chain {{chainId}}",
    "evm.type": "type: {{type}}",
    "evm.to": "to: {{to}}",
    "evm.contractCreation": "to: (contract creation)",
    "evm.value": "value: {{value}} wei",
    "evm.nonce": "nonce: {{value}}",
    "evm.gas": "gas: {{value}}",
    "evm.gasPrice": "gasPrice: {{value}} wei",
    "evm.maxFeePerGas": "maxFeePerGas: {{value}} wei",
    "evm.maxPriorityFeePerGas": "maxPriorityFeePerGas: {{value}} wei",
    "evm.call": "call: {{call}}",
    "evm.selector": "selector: {{selector}}",
    "evm.selectorNone": "selector: none",
    "evm.calldata": "calldata ({{bytes}} bytes, complete): {{calldata}}",
    "evm.calldataNone": "calldata: none",
    "release.title": "Release protected access",
    "release.subtitle": "{{count}} protected item(s)",
    "release.confirm": "Confirm release",
    "policyDowngrade.title": 'Turn off "Ask before signing"',
    "policyDowngrade.confirm": "Turn off confirmation",
    "policyDowngrade.standardWarning": "After this, Agents can sign with it without asking you. This confirmation only guards against mistakes; to protect funds, use the protected tier.",
    "policyDowngrade.protectedNotice": "Protected keys still need your Passkey approval in the browser for every signature.",
    "policyDowngrade.setting": "Setting",
    "policyDowngrade.settingValue": "Ask before signing: On → Off",
    "policyDowngrade.key": "Key",
    "policyDowngrade.tier": "Tier",
    "policyDowngrade.standard": "Standard",
    "policyDowngrade.protected": "Protected",
    "policyDowngrade.account": "Account",
    "policyDowngrade.accountNamed": "#{{index}} {{name}}",
    "policyDowngrade.accountUnnamed": "#{{index}} (no name)",
    "policyDowngrade.appliesTo": "Applies to",
    "policyDowngrade.appliesToValue": "This account's signing on ETH, BTC and Solana",
    "policyDowngrade.onlyPolicy": "This only changes the setting. It doesn't sign anything or touch the key.",
    "policyDowngrade.details": "Request details",
    "policyDowngrade.serverFacts": "Server-asserted target facts",
    "policyDowngrade.eth": "EVM address",
    "policyDowngrade.btcLegacy": "Bitcoin legacy address",
    "policyDowngrade.btcSegwit": "Bitcoin SegWit address",
    "policyDowngrade.btcTaproot": "Bitcoin Taproot address",
    "policyDowngrade.solana": "Solana address",
    "policyDowngrade.recordId": "Record ID",
    "policyDowngrade.identity": "Identity digest",
    "policyDowngrade.revision": "Record revision",
    "policyDowngrade.expires": "Approval expires",
    "policyDowngrade.challengeId": "Challenge ID",
    "policyDowngrade.notUsed": "Not used for this signer",
    "context.session": "Session",
    "context.command": "Command",
    "context.egress": "Egress",
    "context.source": "Source",
    "context.sourceEnv": "env",
    "context.signReturns": "Returns",
    "context.sourceRequestedName": "requested as",
    "context.sourceTag": "tag",
    "context.sourceSkill": "skill",
    "context.agent": "Agent",
    "context.grant": "Grant",
    "context.agentAccess": "Agent access",
    "context.secrets": "Secrets",
    "context.kindStatic": "static",
    "context.kindKeypair": "keypair",
    "context.oneTime": "one-time",
    "context.minutes": "{{count}} min",
    "context.seconds": "{{count}} sec"
  },
  zh: {
    "common.cancel": "取消",
    "common.continue": "继续",
    "common.done": "完成",
    "sandbox.intro": "受保护的保险库密钥在这里创建和使用，与 Avibe 的其他部分隔离。一切都在你的浏览器里完成——Avibe 的服务器只提供这段代码，从不接触你的密钥。",
    "authorize.waiting": "正在准备授权…",
    "authorize.waitingLong": "仍在等待 Avibe。如果一直没有出现，请关闭这个窗口，回到 Avibe 重新批准。",
    "authorize.continuingTitle": "请稍候",
    "authorize.continuing": "正在核对请求，请保持这个窗口打开。",
    "authorize.continueInAvibe": "请回到 Avibe 继续。",
    "setup.title": "创建保险库 passkey",
    "setup.subtitle": "保护档设置",
    "setup.iframeBody": "在这个沙箱窗口里创建 passkey。保险库密钥只留在这里。",
    "setup.topLevelBody": "确认在沙箱域名上创建 passkey。保险库密钥只留在这个浏览器里。",
    "setup.createPasskey": "创建 passkey",
    "setup.finish": "完成设置",
    "setup.ready": "准备好了。",
    "setup.readyOnOrigin": "当前域名已准备好。",
    "setup.popupBlocked": "弹窗被拦截了。再点一次创建 passkey。",
    "setup.popupPrompt": "请在新窗口里创建 passkey。",
    "setup.createdFinish": "passkey 已创建。点「完成设置」继续。",
    "setup.passkeyPrompt": "请按浏览器里的 passkey 提示操作…",
    "setup.requestMissing": "缺少设置请求。",
    "setup.requestInvalid": "设置请求无效。",
    "setup.created": "passkey 已创建。",
    "unlock.sessionTitle": "解锁保险库",
    "unlock.sessionSubtitle": "本浏览器内保持 {{minutes}} 分钟",
    "unlock.sessionBody": "使用一次 Passkey 解锁。解锁期间，普通授权只需确认；签名仍会每次验证 Passkey。",
    "plaintext.copyTitle": "复制保护档值",
    "plaintext.title": "查看密钥",
    "plaintext.valueLabel": "值",
    "plaintext.show": "显示",
    "plaintext.hide": "隐藏",
    "plaintext.copied": "已复制",
    "plaintext.copyRow": "复制 {{label}}",
    "plaintext.copiedRow": "已复制 {{label}}",
    "plaintext.showRow": "显示 {{label}}",
    "plaintext.hideRow": "隐藏 {{label}}",
    "plaintext.hiddenValue": "已隐藏",
    "plaintext.copyReadyRow": "{{label}} 的 Passkey 已确认。再次点击它的「复制」写入剪贴板。",
    "plaintext.body": "值只在这个安全窗口里显示。",
    "plaintext.copy": "复制",
    "plaintext.copyReady": "passkey 已确认。再次点击「复制」写入剪贴板。",
    "plaintext.copyFailed": "没有复制成功，请再试一次。",
    "plaintext.totpTitle": "动态验证码",
    "plaintext.totpBody": "验证码在此安全窗口内自动刷新，种子永不离开安全环境。",
    "plaintext.totpCountdown": "{{seconds}} 秒",
    "plaintext.totpInvalid": "无效的 2FA 种子",
    "reveal.showConfirmTitle": "查看密钥",
    "reveal.showSecretTitle": "查看密钥",
    "reveal.confirmSecretBody": "继续后，这个密钥的值会在这个窗口里显示，不会交给 Avibe。",
    "reveal.openWindowTitle": "已批准",
    "reveal.openWindowBody": "值会在安全窗口里显示。",
    "reveal.openWindowBodyOne": "值会在安全窗口里显示。",
    "reveal.openWindow": "打开窗口",
    "reveal.confirmBody": "继续后，明文会在这个窗口里显示，不会交给 Avibe。",
    "sign.title": "签名保护档操作",
    "hd.stepsLabel": "步骤",
    "hd.stepSetup": "设置",
    "hd.stepBackup": "抄下助记词",
    "hd.stepCheck": "核对",
    "hd.generateHint": "下一步生成 12 个词，抄下来后点 3 个词核对。",
    "hd.generateCta": "生成助记词",
    "hd.importHint": "粘贴后逐词检查，并显示账户 #0 的地址，可以先核对再创建。",
    "hd.importCta": "导入钱包",
    "hd.createCta": "创建钱包",
    "hd.passphraseTitle": "添加 Passphrase（可选）",
    "hd.passphraseFolded": "大多数人不需要",
    "hd.passphraseSet": "已设置",
    "hd.passphraseBody": "Passphrase 和这些词一起决定钱包的地址。恢复时需要词，加上一字不差的 Passphrase；忘了它，钱包就找不回来。",
    "hd.passphraseLabel": "Passphrase",
    "hd.passphraseAgain": "再输入一次",
    "hd.passphraseMismatch": "两次输入不一样。",
    "hd.passphraseMatch": "两次输入一致。区分大小写和空格。",
    "hd.passphraseHint": "区分大小写和空格，原样保留。两栏都空着就是不设置。",
    "hd.passphraseConfirmPending": "请再输入一次 Passphrase，再继续。",
    "hd.passphraseBackupReminder": "这个钱包还设置了 Passphrase。把它和这些词分开记下：恢复时两样都要，Passphrase 要一字不差。",
    "hd.backupTitle": "按顺序抄下这 {{count}} 个词",
    "hd.backupBody": "保存后 Avibe 不会再显示它们。这台电脑坏了或要换到别的钱包时，只能靠这份备份。",
    "hd.backupShow": "显示 {{count}} 个词",
    "hd.backupScreen": "先确认没人能看到你的屏幕",
    "hd.backupCopy": "复制",
    "hd.backupCopied": "已复制",
    "hd.backupHide": "隐藏",
    "hd.backupClipboard": "复制后其他应用可能读到剪贴板，写在纸上更安全。",
    "hd.backupAgentNote": "Agent 签名不需要这些词，它们只用来恢复。不要发给任何 Agent 或聊天。",
    "hd.backupDone": "我已抄好",
    "hd.hiddenWord": "•••••",
    "hd.checkTitle": "看着你的纸，选出这 3 个词",
    "hd.checkBody": "只用点 3 下，确认备份能用。",
    "hd.checkWord": "第 {{position}} 个词",
    "hd.checkWrong": "第 {{position}} 个词对不上。",
    "hd.checkWrongHint": "点「再看一遍」，对照纸上的第 {{position}} 个词，可能抄错了。",
    "hd.checkAgain": "再看一遍",
    "hd.importLabel": "粘贴助记词",
    "hd.importPlaceholder": "12 或 24 个英文单词，用空格分开。粘贴后会逐个检查。",
    "hd.importLocal": "助记词只在这台电脑上处理，不会进入聊天或模型。",
    "hd.importOk": "{{count}} 个词 · 校验通过",
    "hd.importUnknown": "第 {{position}} 个词“{{word}}”不在助记词词表里。",
    "hd.importDidYouMean": "是不是“{{word}}”？",
    "hd.importUse": "改成 {{word}}",
    "hd.importChecksum": "{{count}} 个词都对得上词表，但合在一起校验不通过。",
    "hd.importChecksumHint": "通常是某个词抄成了另一个有效的词，或两个词顺序颠倒。请逐个对照原件。",
    "hd.importCount": "助记词应是 12、15、18、21 或 24 个词，现在是 {{count}} 个。",
    "hd.importPassphrase": "Passphrase（可选）",
    "hd.importPassphraseFolded": "大多数钱包没有设置",
    "hd.importPassphraseHint": "只有原钱包设置过才填。填错不会报错，只会得到另一组地址，所以请对照下面的地址。",
    "hd.importPreviewTitle": "和原钱包的第一个账户核对",
    "hd.importPreviewHint": "MetaMask 的 Account 1、Phantom 的第一个账户应显示相同的 EVM 和 Solana 地址。Taproot 地址只在 Phantom 等支持 Taproot 的钱包里看得到。",
    "hd.btcTaprootInfo": "这是 Taproot 地址（bc1p 开头）。Phantom 等钱包默认显示 SegWit 地址（bc1q 开头），核对时请先在钱包里切换到 Taproot。",
    "hd.accountIndex": "#{{account}}",
    "hd.back": "上一步",
    "hd.showValue": "显示值",
    "hd.hideValue": "隐藏值",
    "hd.title": "助记词钱包",
    "hd.reviewEvm": "ETH",
    "hd.reviewBitcoin": "BTC · Taproot",
    "hd.reviewSolana": "Solana",
    "hd.passkeyNote": "保存时用 Passkey 确认；随后在安全窗口里重新打开加密结果核对，再把加密结果交给 Avibe。",
    "hd.working": "正在保存并核对…",
    "hd.unlockTitle": "解锁保护档钱包",
    "hd.unlockBody": "先用 Passkey 解锁，核对账户和地址后，点「确认签名」完成这次签名。",
    "hd.unlockBodyStrict": "先使用 Passkey 解锁，再核对实际账户和派生路径，并再次使用 Passkey 批准本次签名。",
    "sign.unlockBody": "先用 Passkey 解锁，核对这次签名后，点「确认签名」。",
    "review.field.walletAccount": "钱包账户",
    "review.group.hdAccount": "保护档钱包账户",
    "sign.confirm": "确认签名",
    "review.details": "详情",
    "review.copy": "复制",
    "review.copied": "已复制",
    "review.copySelected": "已选中，请用键盘复制",
    "review.kind.solanaSystemTransfer": "Solana · SOL 转账",
    "review.kind.solanaTokenTransfer": "Solana · 代币转账",
    "review.kind.solanaTransaction": "Solana 交易",
    "review.kind.evmTransaction": "EVM 交易",
    "review.kind.bitcoinTransfer": "Bitcoin · Taproot（P2TR）转账",
    "review.kind.eip712": "以太坊 · 结构化签名（EIP-712）",
    "review.kind.erc2612Permit": "代币授权 · ERC-2612 Permit",
    "review.kind.permit2Allowance": "代币授权 · Permit2 额度",
    "review.kind.permit2Transfer": "代币转账授权 · Permit2（一次性）",
    "review.field.typedField": "{{name}}",
    "review.field.domainName": "域名称（domain.name）",
    "review.field.verifyingContract": "验证合约",
    "review.field.primaryType": "主类型",
    "review.field.spender": "被授权方（spender）",
    "review.field.permitAmount": "授权额度",
    "review.field.permitOwner": "所有者（消息中）",
    "review.field.permitDeadline": "签名截止时间",
    "review.field.permitNonce": "Permit nonce",
    "review.field.permitToken": "代币 {{index}}",
    "review.field.permitTokenAmount": "代币 {{index}} 数额",
    "review.field.permitExpiration": "代币 {{index}} 额度到期",
    "review.field.moreTokens": "其余代币",
    "review.field.signatureDeadline": "签名截止时间",
    "review.field.moreFields": "其余字段",
    "review.field.notInTypedHash": "未纳入结构化签名哈希",
    "review.field.typedTypes": "类型定义",
    "review.field.typedData": "完整结构化数据",
    "review.note.unknownChain": "未识别的链 ID",
    "review.note.notInTypedHash": "未纳入结构化签名哈希",
    "review.note.messageNotHashed": "消息未被哈希",
    "review.note.fieldsOutsideHash": "有 {{count}} 个值未被结构化签名覆盖，见详情",
    "review.note.rawTokenUnits": "代币最小单位",
    "review.note.permitDeadline": "须在此时间前使用该授权；不是额度的有效期",
    "review.note.permit2Expiration": "额度到期时间；0 表示在使用的区块内到期",
    "review.note.signatureDeadline": "须在此时间前使用该签名",
    "review.note.moreInRawData": "另有 {{count}} 项，见完整结构化数据",
    "review.note.pathShortened": "路径已缩略，完整路径见结构化数据",
    "review.warning.tokenAuthorization": "代币授权：此签名允许被授权方动用你的代币。",
    "review.warning.unlimitedAllowance": "无限授权：额度为该字段能表示的最大值。",
    "review.warning.oneTimeTransfer": "代币转账授权：此签名允许被授权方转走你的代币一次。",
    "review.warning.maximumOneTimeTransfer": "许可数额为该字段能表示的最大值，仅限这一次转账。",
    "review.group.typedDomain": "域（domain）",
    "review.group.typedMessage": "消息（message）",
    "review.group.notInTypedHash": "未纳入结构化签名哈希",
    "review.field.network": "网络",
    "review.field.returnToKey": "退回此密钥",
    "review.field.returnAmount": "退回金额",
    "review.field.fee": "手续费",
    "review.field.feeRate": "费率",
    "review.field.netLeaving": "实际离开此密钥",
    "review.field.send": "转出",
    "review.field.recipientAddress": "收款地址",
    "review.value.unlimited": "无限",
    "review.value.maximumOneTime": "最大值，仅限这一次转账",
    "review.note.exactInDetails": "原始数值见详情",
    "review.kind.erc20Transfer": "代币转账（ERC-20 格式）",
    "review.kind.tokenApprove": "代币授权 · approve",
    "review.kind.tokenIncreaseAllowance": "代币授权 · 增加额度（increaseAllowance）",
    "review.field.transferTo": "转给",
    "review.field.tokenContract": "代币合约",
    "review.field.approvalValue": "额度或 NFT 编号",
    "review.field.allowanceIncrease": "增加额度",
    "review.field.nativeTransfer": "转账",
    "review.field.maxEntries": "最大值条目",
    "review.value.maximum": "最大值",
    "review.value.maximumIncrease": "最大增量",
    "review.note.addedToAllowance": "在现有额度上增加；结果总额不在此交易中",
    "review.note.moreEntriesInDetails": "另外 {{count}} 项，见详情",
    "review.note.ofEntries": "共 {{count}} 项",
    "review.warning.maximumApproval": "该值为 uint256 最大值：若为 ERC-20 额度，通常表示无限授权；也可能是 NFT 编号。",
    "review.amount.baseUnitsDecimals": "（{{value}} 最小单位，小数位 {{count}}）",
    "review.time.raw": "（{{value}}）",
    "review.time.noDate": "（该数值无法换算为日期）",
    "review.field.internalKey": "内部公钥",
    "review.field.outputKey": "Taproot 输出公钥",
    "review.field.input": "输入",
    "review.field.inputAmount": "输入金额",
    "review.field.outputIndexed": "输出 {{index}}",
    "review.field.outputAmountIndexed": "输出 {{index}} 金额",
    "review.field.signedVsize": "签名后大小",
    "review.field.sequence": "Sequence",
    "review.field.locktime": "Locktime",
    "review.field.unsignedTxid": "未签名交易 ID",
    "review.field.prevoutScript": "被花费输出脚本",
    "review.note.requesterNetwork": "请求方标注，未经链上证明",
    "review.note.networkNotChainProof": "由请求方标注，不是链上证明。请独立核对收款地址和资金来源；不要因为是测试网或 Signet 就降低警惕。",
    "review.note.recipient": "收款方",
    "review.note.sameKeyReturn": "退回此密钥",
    "review.note.vbytes": "vB",
    "review.note.rbfSignals": "发出 RBF 信号",
    "review.note.rbfDoesNotSignal": "不发出 RBF 信号",
    "review.warning.highFee": "手续费高于 V1 审核阈值（100 sat/vB 或输入金额的 2%）。",
    "review.kind.bitcoinLegacyTransfer": "Bitcoin · Legacy（P2PKH）转账",
    "review.kind.bitcoinNativeTransfer": "Bitcoin · Native SegWit（P2WPKH）转账",
    "review.field.returnToAccount": "退回此钱包账户",
    "review.field.netLeavingAccount": "实际离开此钱包账户",
    "review.field.addressType": "地址类型",
    "review.field.derivationPath": "派生路径",
    "review.field.sighashType": "签名哈希类型",
    "review.field.digestAlgorithm": "摘要算法",
    "review.field.scriptCode": "Script code（BIP143）",
    "review.field.vsizeRange": "签名后大小",
    "review.field.feeRateRange": "费率",
    "review.field.unsignedTemplateHash": "未签名模板哈希",
    "review.field.parentTransaction": "资金来源交易（完整）",
    "review.field.parentTxid": "资金来源交易 ID",
    "review.field.outputScriptIndexed": "输出 {{index}} 脚本",
    "review.note.sameAccountReturn": "退回此钱包账户",
    "review.note.scriptP2pkh": "P2PKH（Legacy）",
    "review.note.scriptP2sh": "P2SH",
    "review.note.scriptP2wpkh": "P2WPKH（Native SegWit）",
    "review.note.scriptP2wsh": "P2WSH",
    "review.note.scriptP2tr": "P2TR（Taproot）",
    "review.note.legacyAmountFromParent": "与详情中的完整资金来源交易一致；不证明它已确认或未被花费",
    "review.note.legacyNoAmountField": "Legacy 签名不直接承诺此金额；由已校验的资金来源交易间接绑定",
    "review.note.nativeAmountSupplied": "由请求方提供并由本签名承诺；未经链上独立验证",
    "review.note.nativeFormOnly": "仅为请求的 Native 形式；广播前请核对实际输出和组装方式",
    "review.field.requestedPrevoutScript": "请求的被花费输出脚本",
    "review.note.requestedNativeScript": "按请求为此密钥的 Native SegWit 脚本；签名不能证明被花费的输出用的就是它",
    "review.note.scriptFromParent": "与资金交易中被选中的输出一致",
    "review.note.notFinalTxid": "不是最终交易 ID：Legacy 签名会改变它",
    "review.note.finalTxidUnchanged": "也是最终交易 ID；见证数据只改变 wtxid",
    "review.note.sizeRange": "具体大小取决于签名；手续费上限按最小大小计算",
    "review.field.signingKey": "签名密钥",
    "review.field.signingAddress": "签名地址",
    "review.field.publicKey": "公钥",
    "review.field.from": "转出账户",
    "review.field.to": "转入账户",
    "review.field.fromTokenAccount": "转出代币账户",
    "review.field.toTokenAccount": "转入代币账户",
    "review.field.mint": "代币 Mint",
    "review.field.amount": "数量",
    "review.field.program": "程序",
    "review.field.undecodedInstruction": "未解析指令",
    "review.field.durableNonce": "包含持久 nonce 推进指令",
    "review.field.nonceAccount": "Nonce 账户",
    "review.field.nonceAuthority": "Nonce 授权账户（指令所列）",
    "review.field.recentBlockhashesSysvar": "RecentBlockhashes 系统变量",
    "review.field.instruction": "指令",
    "review.field.instructions": "指令数",
    "review.field.transferSol": "{{index}} · SOL 转账",
    "review.field.transferToken": "{{index}} · 代币转账",
    "review.field.transferTokenNoMint": "{{index}} · 代币转账 · 指令未包含 mint",
    "review.field.moreTransfers": "其余转账",
    "review.field.moreUndecoded": "其余未解析指令",
    "review.field.authority": "授权账户",
    "review.field.accountIndexes": "账户索引",
    "review.field.data": "数据",
    "review.field.messageFormat": "消息格式",
    "review.field.feePayer": "手续费支付方",
    "review.field.blockhashOrNonce": "区块哈希或 nonce 值",
    "review.field.scheme": "签名方案",
    "review.field.account": "账户 {{index}}",
    "review.field.message": "完整消息",
    "review.field.chainId": "链 ID",
    "review.field.contract": "目标地址",
    "review.field.value": "转账金额",
    "review.field.selector": "函数选择器",
    "review.field.type": "类型",
    "review.field.nonce": "Nonce",
    "review.field.gas": "Gas 上限",
    "review.field.maxFeePerGas": "每单位 Gas 最高费用",
    "review.field.gasPrice": "Gas 价格",
    "review.field.maxPriorityFeePerGas": "每单位 Gas 最高优先费",
    "review.field.call": "调用",
    "review.field.argument": "参数 {{index}} · {{name}}",
    "review.field.initCode": "合约初始化代码",
    "review.field.calldata": "完整 calldata",
    "review.field.unsignedTransaction": "未签名交易",
    "review.field.digest": "签名摘要",
    "review.note.wei": "wei",
    "review.note.baseUnits": "最小单位",
    "review.note.decimals": "小数位 {{count}}",
    "review.note.bytes": "{{count}} 字节",
    "review.note.dataBytes": "数据 {{count}} 字节",
    "review.note.notDecoded": "未解析",
    "review.note.transfersDecoded": "{{count}} 笔已解析转账",
    "review.note.instructionsNotDecoded": "{{count}} 条未解析",
    "review.note.nonceAdvances": "共 {{count}} 次 nonce 推进",
    "review.note.moreInDetails": "还有 {{count}} 笔，见详情",
    "review.note.moreInstructionsInDetails": "还有 {{count}} 条，见详情",
    "review.note.argumentsInDetails": "{{count}} 个参数见详情",
    "review.note.contractCreation": "创建合约",
    "review.note.signer": "签名者",
    "review.note.writable": "可写",
    "review.note.readOnly": "只读",
    "review.note.systemProgram": "System Program",
    "review.note.tokenProgram": "SPL Token Program",
    "review.group.request": "请求来源",
    "review.group.transaction": "交易",
    "review.group.accounts": "消息内账户",
    "review.group.instruction": "指令 {{index}}",
    "review.group.call": "已解析调用",
    "review.group.exact": "待签名的完整内容",
    "bitcoin.signingIdentity": `BIP341 Taproot 密钥路径 Schnorr（BIP86 空脚本树）
内部公钥：{{key}}`,
    "bitcoin.title": "审核 Bitcoin Taproot 支付",
    "bitcoin.network": "网络（请求方选择）：{{network}}",
    "bitcoin.networkWarning": "这个网络标签不是链上证明。请独立核对收款地址和资金来源；不要因为是测试网或 Signet 就降低警惕。",
    "bitcoin.input": "输入：{{txid}}:{{vout}}",
    "bitcoin.inputAmount": "输入金额：{{sats}} sats（{{btc}} BTC）",
    "bitcoin.outputs": "输出",
    "bitcoin.output": "输出 {{index}}：{{address}} · {{sats}} sats（{{btc}} BTC）· {{role}}",
    "bitcoin.sameKeyReturn": "同一密钥找零",
    "bitcoin.recipient": "收款方",
    "bitcoin.fee": "手续费：{{sats}} sats（{{btc}} BTC）· {{rate}}",
    "bitcoin.vsize": "签名后 vsize：{{vsize}} vB",
    "bitcoin.rbfSignals": "此交易会发出 RBF 信号。",
    "bitcoin.rbfDoesNotSignal": "此交易不会发出 RBF 信号。",
    "bitcoin.netLeaving": "离开此密钥的净金额：{{sats}} sats（{{btc}} BTC）",
    "bitcoin.unsignedTxid": "未签名交易 ID：{{txid}}",
    "bitcoin.outputKey": "Taproot 输出密钥 Q：{{key}}",
    "bitcoin.highFeeWarning": "警告：手续费高于 V1 审核阈值（100 sat/vB 或输入金额的 2%）。",
    "sign.blindNotice": "部分内容未解析，批准即为盲签。",
    "evm.title": "EVM 交易，链 ID {{chainId}}",
    "evm.type": "类型：{{type}}",
    "evm.to": "目标地址：{{to}}",
    "evm.contractCreation": "目标地址：（创建合约）",
    "evm.value": "转账金额：{{value}} wei",
    "evm.nonce": "nonce：{{value}}",
    "evm.gas": "gas：{{value}}",
    "evm.gasPrice": "gasPrice：{{value}} wei",
    "evm.maxFeePerGas": "maxFeePerGas：{{value}} wei",
    "evm.maxPriorityFeePerGas": "maxPriorityFeePerGas：{{value}} wei",
    "evm.call": "调用：{{call}}",
    "evm.selector": "函数选择器：{{selector}}",
    "evm.selectorNone": "函数选择器：无",
    "evm.calldata": "calldata（{{bytes}} 字节，完整）：{{calldata}}",
    "evm.calldataNone": "calldata：无",
    "release.title": "批准保护档访问",
    "release.subtitle": "{{count}} 个保护档项目",
    "release.confirm": "确认批准",
    "policyDowngrade.title": "关闭「签名前问我」",
    "policyDowngrade.confirm": "关闭确认",
    "policyDowngrade.standardWarning": "关闭后，Agent 用它签名时不再问你。这个确认只防误操作；要保护资金，请用保护档。",
    "policyDowngrade.protectedNotice": "保护档密钥每次签名仍要在浏览器里用 Passkey 批准。",
    "policyDowngrade.setting": "设置",
    "policyDowngrade.settingValue": "签名前问我：开 → 关",
    "policyDowngrade.key": "密钥",
    "policyDowngrade.tier": "档位",
    "policyDowngrade.standard": "标准档",
    "policyDowngrade.protected": "保护档",
    "policyDowngrade.account": "账户",
    "policyDowngrade.accountNamed": "#{{index}} {{name}}",
    "policyDowngrade.accountUnnamed": "#{{index}}（未命名）",
    "policyDowngrade.appliesTo": "适用于",
    "policyDowngrade.appliesToValue": "这个账户在 ETH、BTC、Solana 上的签名",
    "policyDowngrade.onlyPolicy": "这一步只改这个设置，不会签名，也不会动密钥。",
    "policyDowngrade.details": "请求信息",
    "policyDowngrade.serverFacts": "服务器断言的目标信息",
    "policyDowngrade.eth": "EVM 地址",
    "policyDowngrade.btcLegacy": "Bitcoin Legacy 地址",
    "policyDowngrade.btcSegwit": "Bitcoin SegWit 地址",
    "policyDowngrade.btcTaproot": "Bitcoin Taproot 地址",
    "policyDowngrade.solana": "Solana 地址",
    "policyDowngrade.recordId": "记录 ID",
    "policyDowngrade.identity": "身份摘要",
    "policyDowngrade.revision": "记录修订号",
    "policyDowngrade.expires": "授权过期时间",
    "policyDowngrade.challengeId": "挑战 ID",
    "policyDowngrade.notUsed": "此签名者未使用",
    "context.session": "会话",
    "context.command": "命令",
    "context.egress": "外联",
    "context.source": "来源",
    "context.sourceEnv": "环境变量",
    "context.signReturns": "返回内容",
    "context.sourceRequestedName": "请求名称",
    "context.sourceTag": "标签",
    "context.sourceSkill": "技能",
    "context.agent": "Agent",
    "context.grant": "授权",
    "context.agentAccess": "Agent 授权时长",
    "context.secrets": "保护档",
    "context.kindStatic": "静态值",
    "context.kindKeypair": "签名密钥",
    "context.oneTime": "一次性",
    "context.minutes": "{{count}} 分钟",
    "context.seconds": "{{count}} 秒"
  }
};
let Hs = "en";
function wk(e) {
  return e === "zh" ? "zh" : "en";
}
function yk(e) {
  const t = wk(e);
  return t === Hs ? !1 : (Hs = t, !0);
}
function gk() {
  return Hs;
}
function mk(e) {
  return typeof e == "string" && Object.hasOwn(Nc.en, e);
}
function Z(e, t = {}) {
  const n = Nc[Hs], r = Nc.en;
  return (n[e] ?? r[e] ?? e).replace(/\{\{(\w+)\}\}/g, (o, s) => String(t[s] ?? ""));
}
function bk(e) {
  return JSON.stringify(e ?? {});
}
function Qu(e) {
  if (!e) return {};
  try {
    const t = JSON.parse(e);
    return typeof t == "object" && t !== null ? t : {};
  } catch {
    return {};
  }
}
function be(e, t, n) {
  e.dataset.i18nKey = t, e.dataset.i18nParams = bk(n), e.textContent = Z(t, n);
}
function ze(e, t) {
  delete e.dataset.i18nKey, delete e.dataset.i18nParams, e.textContent = t;
}
function vk(e = document) {
  e.querySelectorAll("[data-i18n-key]").forEach((t) => {
    const n = t.dataset.i18nKey;
    n && (t.textContent = Z(n, Qu(t.dataset.i18nParams)));
  }), e.querySelectorAll("[data-i18n-placeholder-key]").forEach((t) => {
    const n = t.dataset.i18nPlaceholderKey;
    n && (t.placeholder = Z(n, Qu(t.dataset.i18nPlaceholderParams)));
  });
}
function yy(e) {
  return {
    title: "policyDowngrade.title",
    subtitle: { text: e.target.name },
    confirmLabel: "policyDowngrade.confirm",
    policyDowngrade: e
  };
}
function Ht(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
function st(e, t, n = "mono") {
  const r = Ht("div", "review-field"), i = Ht("span", "review-label");
  be(i, e);
  const o = Ht("div", "review-value"), s = Ht("span", n === "word" ? "review-word" : "review-mono");
  return typeof t == "string" ? ze(s, t) : be(s, t.key, t.params), o.append(s), r.append(i, o), r;
}
function $o(e, t) {
  const n = Ht("p", t);
  return be(n, e), n;
}
function xk(e, t) {
  ze(e, "");
  const { target: n } = t, r = Ht("div", "review policy-downgrade-review");
  r.append(n.protection === "standard" ? $o("policyDowngrade.standardWarning", "review-warning") : $o("policyDowngrade.protectedNotice", "review-info"));
  const i = Ht("div", "review-summary");
  i.append(
    st("policyDowngrade.setting", { key: "policyDowngrade.settingValue" }, "word"),
    st("policyDowngrade.key", n.name),
    st("policyDowngrade.tier", { key: n.protection === "standard" ? "policyDowngrade.standard" : "policyDowngrade.protected" }, "word")
  ), n.account !== null && i.append(
    st("policyDowngrade.account", n.accountName !== null ? { key: "policyDowngrade.accountNamed", params: { index: n.account, name: n.accountName } } : { key: "policyDowngrade.accountUnnamed", params: { index: n.account } }, "word"),
    st("policyDowngrade.appliesTo", { key: "policyDowngrade.appliesToValue" }, "word")
  ), r.append(i, $o("policyDowngrade.onlyPolicy", "confirmation-note"));
  const o = Ht("details", "review-details"), s = Ht("summary", "review-details-toggle");
  be(s, "policyDowngrade.details");
  const a = Ht("div", "review-details-body"), c = [
    ["eth", "policyDowngrade.eth"],
    ["btc_legacy", "policyDowngrade.btcLegacy"],
    ["btc_segwit", "policyDowngrade.btcSegwit"],
    ["btc_taproot", "policyDowngrade.btcTaproot"],
    ["solana", "policyDowngrade.solana"]
  ];
  a.append($o("policyDowngrade.serverFacts", "confirmation-note"));
  for (const [l, d] of c) {
    const u = n.addresses[l];
    u !== null ? a.append(st(d, u)) : n.signerKind === "hd-seed" && a.append(st(d, { key: "policyDowngrade.notUsed" }));
  }
  a.append(
    st("policyDowngrade.recordId", n.secretId),
    st("policyDowngrade.identity", n.identitySha256),
    st("policyDowngrade.revision", t.change.revision),
    st("policyDowngrade.expires", t.expiresAt),
    st("policyDowngrade.challengeId", t.challengeId)
  ), o.append(s, a), r.append(o), e.append(r);
}
const gy = {
  sol: { symbol: "SOL", baseUnit: "lamports", decimals: 9 },
  eth: { symbol: "ETH", baseUnit: "wei", decimals: 18 },
  btc: { symbol: "BTC", baseUnit: "sats", decimals: 8 }
}, nd = /^(?:0|[1-9][0-9]*)$/;
function my(e, t) {
  if (t === 0) return e;
  const n = e.padStart(t + 1, "0"), r = n.slice(-t).replace(/0+$/, "");
  return `${n.slice(0, -t)}${r ? `.${r}` : ""}`;
}
function ef(e, t, n) {
  const { symbol: r, baseUnit: i, decimals: o } = gy[t];
  if (!nd.test(e) || n === "base") return `${e} ${i}`;
  const s = `${my(e, o)} ${r}`;
  return n === "symbol" ? s : `${s} (${e} ${i})`;
}
const kk = 253402300799n;
function Ek(e) {
  if (!nd.test(e) || e.length > 12 || BigInt(e) > kk) return null;
  const t = new Date(Number(e) * 1e3).toISOString(), n = t.slice(17, 19);
  return `${t.slice(0, 10)} ${t.slice(11, 16)}${n === "00" ? "" : `:${n}`} UTC`;
}
const Ns = 8, Us = 6, tf = 28;
function nf(e, t) {
  if (!t || e.length <= Ns + Us + 2) {
    const r = se("span", "review-mono");
    return ze(r, e), r;
  }
  const n = se("button", "review-mono review-elided");
  return n.type = "button", n.setAttribute("aria-expanded", "false"), n.title = e, ze(n, `${e.slice(0, Ns)}…${e.slice(-Us)}`), n.addEventListener("click", () => {
    n.getAttribute("aria-expanded") !== "true" && (n.setAttribute("aria-expanded", "true"), ze(n, e));
  }), n;
}
function se(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
const Ak = "http://www.w3.org/2000/svg";
function Oo(e, t) {
  const n = document.createElementNS(Ak, e);
  for (const [r, i] of Object.entries(t)) n.setAttribute(r, i);
  return n;
}
function rf() {
  const e = Oo("svg", {
    class: "review-notice-icon",
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "2",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true"
  });
  return e.append(
    Oo("path", { d: "M10.3 3.9 2.4 17.5A2 2 0 0 0 4.1 20.5h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" }),
    Oo("path", { d: "M12 9v4.5" }),
    Oo("path", { d: "M12 17h.01" })
  ), e;
}
function Sk(e) {
  if (!e.notes?.length) return null;
  const t = se("span", "review-notes");
  for (const n of e.notes) {
    const r = se("span", "review-note");
    typeof n == "string" ? be(r, n) : be(r, n.key, { count: n.count }), t.append(r);
  }
  return t;
}
function Ga(e, t = "review-label") {
  const n = se(e.heading ? "p" : "span", t), r = {
    ...e.index === void 0 ? {} : { index: e.index },
    ...e.name === void 0 ? {} : { name: e.name }
  };
  return be(n, e.label, Object.keys(r).length > 0 ? r : void 0), n;
}
function _k(e, t) {
  const n = se("button", "review-copy");
  return n.type = "button", be(n, "review.copy"), n.addEventListener("click", () => {
    const r = () => {
      window.getSelection()?.selectAllChildren(e), be(n, "review.copySelected");
    };
    let i;
    try {
      i = navigator.clipboard.writeText(t);
    } catch {
      r();
      return;
    }
    i.then(() => be(n, "review.copied"), r);
  }), n;
}
function Co(e, t = !1) {
  if (e.heading) return Ga(e, "review-subheading");
  const n = se("div", e.raw ? "review-field review-field-raw" : "review-field"), r = Sk(e);
  if (e.raw) {
    const c = se("div", "review-raw-head"), l = se("pre", "review-raw");
    return ze(l, e.value), c.append(Ga(e)), r && c.append(r), c.append(_k(l, e.value)), n.append(c, l), n;
  }
  const i = se("div", "review-value"), o = e.decimals !== void 0 && nd.test(e.value) ? my(e.value, e.decimals) : null, s = e.time ? Ek(e.value) : null, a = t && e.shownAs ? 0 : e.native ? ef(e.value, e.native, e.unit).length : o !== null || e.time ? tf + 1 : t && e.elide && e.value.length > Ns + Us + 2 ? Ns + Us + 1 : e.value.length;
  if (t && e.to === void 0 && a + (e.secondary?.length ?? 0) <= tf && n.classList.add("review-field-inline"), t && e.shownAs) {
    const c = se("span", "review-word");
    be(c, e.shownAs), i.append(c);
  } else if (e.native) {
    const c = se("span", "review-mono");
    ze(c, ef(e.value, e.native, e.unit)), i.append(c);
  } else if (o !== null) {
    const c = se("span", "review-mono");
    ze(c, o);
    const l = se("span", "review-exact");
    be(l, "review.amount.baseUnitsDecimals", { value: e.value, count: e.decimals }), i.append(c, l);
  } else if (e.time) {
    const c = se("span", "review-mono");
    ze(c, s ?? e.value);
    const l = se("span", "review-exact");
    s === null ? be(l, "review.time.noDate") : be(l, "review.time.raw", { value: e.value }), i.append(c, l);
  } else
    i.append(nf(e.value, t && e.elide === !0));
  if (e.secondary !== void 0) {
    const c = se("span", "review-mono review-secondary");
    ze(c, e.secondary), i.append(c);
  }
  if (e.to !== void 0) {
    const c = se("span", "review-arrow");
    ze(c, "→"), i.append(c, nf(e.to, t));
  }
  return r && i.append(r), n.append(Ga(e), i), n;
}
function of(e, t, n) {
  const r = se("section", "review-group"), i = se("h2", "review-group-title");
  return be(i, e, t === void 0 ? void 0 : { index: t }), r.append(i, ...n), r;
}
function Ik(e, t, n = {}) {
  ze(e, "");
  const r = se("div", "review"), i = se("div", "review-heading"), o = se("p", "review-kind");
  if (be(o, t.kind), i.append(o), n.session) {
    const d = se("p", "review-session"), u = se("span", "review-session-label");
    be(u, "context.session");
    const f = se("span", "review-session-value");
    ze(f, n.session), d.append(u, f), i.append(d);
  }
  r.append(i);
  for (const d of t.warnings ?? []) {
    const u = se("p", "review-warning"), f = se("span", "review-warning-text");
    be(f, d), u.append(rf(), f), r.append(u);
  }
  if (t.undecoded) {
    const d = se("p", "review-notice"), u = se("span", "review-notice-text");
    be(u, "sign.blindNotice"), d.append(rf(), u), r.append(d);
  }
  const s = se("div", "review-summary");
  s.append(...t.summary.map((d) => Co(d, !0)), Co(t.signer, !0)), r.append(s);
  const a = se("details", "review-details"), c = se("summary", "review-details-toggle");
  be(c, "review.details");
  const l = se("div", "review-details-body");
  t.details.forEach((d, u) => {
    const f = d.fields.map((p) => Co(p));
    l.append(of(d.title, d.index, u === 0 ? [Co(t.signer), ...f] : f));
  }), n.rows && l.append(of("review.group.request", void 0, [n.rows])), a.append(c, l), r.append(a), e.append(r);
}
function Be(e) {
  throw new Error(`signing review is malformed: ${e}`);
}
function Ds(e, t, n) {
  (typeof e != "object" || e === null || Array.isArray(e)) && Be(`${n} must be an object`);
  const r = e;
  for (const i of Object.keys(r)) t.includes(i) || Be(`${n}.${i} is not a review field`);
  return r;
}
function sr(e, t, n) {
  return (!mk(e) || !e.startsWith(`${t}.`)) && Be(`${n} must be a ${t} translation key`), e;
}
function Uc(e, t) {
  if (e !== void 0)
    return (typeof e != "number" || !Number.isSafeInteger(e) || e < 0) && Be(`${t} must be a non-negative integer`), e;
}
function Si(e, t) {
  return Array.isArray(e) || Be(`${t} must be a list`), e;
}
const Tk = 4096, Bk = /^[A-Za-z_][A-Za-z0-9_]{0,63} \([a-z][a-z0-9[\]]{0,31}\)$/;
function Za(e, t) {
  const n = Ds(e, ["label", "index", "name", "value", "native", "unit", "decimals", "time", "to", "secondary", "elide", "shownAs", "notes", "raw", "heading"], t), r = Uc(n.index, `${t}.index`);
  n.name !== void 0 && (typeof n.name != "string" || (n.label === "review.field.typedField" ? n.name.length > Tk : !Bk.test(n.name))) && Be(`${t}.name is not a valid field name`), typeof n.value != "string" && Be(`${t}.value must be a string`), n.native !== void 0 && !Object.hasOwn(gy, n.native) && Be(`${t}.native is not a native currency`), n.unit !== void 0 && (n.native === void 0 || n.unit !== "symbol" && n.unit !== "base") && Be(`${t}.unit is not a unit of its currency`), n.decimals !== void 0 && (typeof n.decimals != "number" || !Number.isInteger(n.decimals) || n.decimals < 0 || n.decimals > 255 || n.native !== void 0) && Be(`${t}.decimals must be an encoded decimal count`), n.time !== void 0 && (n.time !== "unix-seconds" || n.native !== void 0 || n.decimals !== void 0) && Be(`${t}.time is not a time form`), n.to !== void 0 && typeof n.to != "string" && Be(`${t}.to must be a string`), n.secondary !== void 0 && typeof n.secondary != "string" && Be(`${t}.secondary must be a string`), n.elide !== void 0 && typeof n.elide != "boolean" && Be(`${t}.elide must be a boolean`);
  const i = n.shownAs === void 0 ? void 0 : sr(n.shownAs, "review.value", `${t}.shownAs`);
  n.raw !== void 0 && typeof n.raw != "boolean" && Be(`${t}.raw must be a boolean`), n.heading !== void 0 && typeof n.heading != "boolean" && Be(`${t}.heading must be a boolean`), n.heading && (n.value !== "" || n.native !== void 0 || n.decimals !== void 0 || n.time !== void 0 || n.notes !== void 0 || n.raw !== void 0 || n.to !== void 0 || n.secondary !== void 0 || n.elide !== void 0 || i !== void 0) && Be(`${t} is a heading and cannot carry a value`);
  const o = n.notes === void 0 ? void 0 : Si(n.notes, `${t}.notes`).map((s, a) => {
    const c = `${t}.notes[${a}]`;
    if (typeof s == "string") return sr(s, "review.note", c);
    const l = Ds(s, ["key", "count"], c), d = Uc(l.count, `${c}.count`);
    return d === void 0 && Be(`${c}.count is required`), { key: sr(l.key, "review.note", `${c}.key`), count: d };
  });
  return {
    label: sr(n.label, "review.field", `${t}.label`),
    ...r === void 0 ? {} : { index: r },
    ...n.name === void 0 ? {} : { name: n.name },
    value: n.value,
    ...n.native === void 0 ? {} : { native: n.native },
    ...n.unit === void 0 ? {} : { unit: n.unit },
    ...n.decimals === void 0 ? {} : { decimals: n.decimals },
    ...n.time === void 0 ? {} : { time: "unix-seconds" },
    ...n.to === void 0 ? {} : { to: n.to },
    ...n.secondary === void 0 ? {} : { secondary: n.secondary },
    ...n.elide === void 0 ? {} : { elide: n.elide },
    ...i === void 0 ? {} : { shownAs: i },
    ...o === void 0 ? {} : { notes: o },
    ...n.raw === void 0 ? {} : { raw: n.raw },
    ...n.heading === void 0 ? {} : { heading: n.heading }
  };
}
function by(e) {
  const t = Ds(e, ["kind", "signer", "summary", "undecoded", "warnings", "details"], "review");
  typeof t.undecoded != "boolean" && Be("review.undecoded must be a boolean");
  const n = t.warnings === void 0 ? void 0 : Si(t.warnings, "review.warnings").map((r, i) => sr(r, "review.warning", `review.warnings[${i}]`));
  return {
    kind: sr(t.kind, "review.kind", "review.kind"),
    signer: Za(t.signer, "review.signer"),
    summary: Si(t.summary, "review.summary").map((r, i) => Za(r, `review.summary[${i}]`)),
    undecoded: t.undecoded,
    ...n === void 0 ? {} : { warnings: n },
    details: Si(t.details, "review.details").map((r, i) => {
      const o = `review.details[${i}]`, s = Ds(r, ["title", "index", "fields"], o), a = Uc(s.index, `${o}.index`);
      return {
        title: sr(s.title, "review.group", `${o}.title`),
        ...a === void 0 ? {} : { index: a },
        fields: Si(s.fields, `${o}.fields`).map((c, l) => Za(c, `${o}.fields[${l}]`))
      };
    })
  };
}
let rd = null, id = 0;
function Pk(e) {
  rd = e;
}
function vy() {
  return Date.now() < id;
}
function $k() {
  id = Date.now() + 150, rd?.("ui.show");
}
function Ok() {
  id = 0, rd?.("ui.hide");
}
function Ck() {
  const e = document.getElementById("page"), t = e?.querySelector(".card"), n = e?.querySelector("h1"), r = e?.querySelector(".sub"), i = e?.querySelector(".body"), o = e?.querySelector(".card-scroll"), s = e?.querySelector(".card-footer");
  if (!t || !n || !r || !i || !o || !s)
    throw new Error("sandbox UI is unavailable");
  return {
    card: t,
    title: n,
    subtitle: r,
    body: i,
    scroll: o,
    footer: s
  };
}
function xy(e) {
  e.querySelectorAll(".dynamic").forEach((t) => t.remove());
}
function me(e) {
  return { text: e };
}
function $e(e, t) {
  return { key: e, params: t };
}
function J(e, t) {
  if (typeof t == "string") {
    be(e, t);
    return;
  }
  if ("text" in t) {
    ze(e, t.text);
    return;
  }
  be(e, t.key, t.params);
}
function eo(e, t, n) {
  const r = Ck();
  return document.body.classList.add("interactive"), document.body.classList.remove("confirming"), $k(), r.card.classList.remove("confirm-card"), J(r.title, e), J(r.subtitle, t), n ? J(r.body, n) : ze(r.body, ""), xy(r.card), r;
}
function ma() {
  document.body.classList.remove("interactive"), document.body.classList.remove("confirming");
  const e = document.getElementById("page")?.querySelector(".card");
  e && (e.classList.remove("confirm-card"), xy(e)), Ok();
}
function te(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic"), (e.querySelector(".card-scroll") ?? e).append(t);
}
function sf(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic");
  const n = e.querySelector(".card-footer");
  if (!n) throw new Error("sandbox confirmation footer is unavailable");
  n.append(t);
}
function Rk(e) {
  const t = document.createElement("div");
  if (t.className = "detail-value", e.variant === "chips") {
    t.classList.add("detail-chips");
    for (const r of e.values) {
      const i = document.createElement("span");
      i.className = `detail-chip${e.tone === "warning" ? " detail-chip-warning" : ""}`, J(i, r), t.append(i);
    }
    return t;
  }
  const n = document.createElement(e.variant === "command" ? "code" : "span");
  return n.className = e.variant === "command" ? "detail-command" : e.variant === "mono" ? "detail-mono" : "detail-text", J(n, e.value), e.variant === "mono" && (n.title = n.textContent ?? ""), t.append(n), t;
}
function ky(e) {
  const t = document.createElement("div");
  t.className = "confirmation-details";
  for (const n of e.rows) {
    const r = document.createElement("div");
    r.className = "detail-row";
    const i = document.createElement("span");
    i.className = "detail-label", J(i, n.label), r.append(i, Rk(n)), t.append(r);
  }
  return t;
}
function Lk(e, t, n) {
  if (ze(e, ""), e.append(ky(t)), n) {
    const r = document.createElement("p");
    r.className = "confirmation-note", J(r, n), e.append(r);
  }
}
function dt(e) {
  const t = document.createElement("button");
  return t.type = "button", t.className = "action dynamic", J(t, e), t;
}
function zs(e = me("")) {
  const t = document.createElement("p");
  return t.className = "setup-status dynamic", J(t, e), t;
}
let Ro = null;
function Ey() {
  return new Error("operation-superseded");
}
function Hk(e) {
  const t = e.reason;
  return t instanceof Error ? t : Ey();
}
function dn(e) {
  Ro?.abort(Ey());
  const t = new AbortController();
  return Ro = t, Promise.resolve().then(() => e(t.signal)).finally(() => {
    Ro === t && (Ro = null);
  });
}
function Qr(e, t, n, r) {
  const i = eo(e.title, e.subtitle, e.review ? void 0 : e.body);
  document.body.classList.add("confirming"), i.card.classList.add("confirm-card"), e.policyDowngrade ? xk(i.body, e.policyDowngrade) : e.review ? Ik(i.body, e.review, {
    session: e.reviewSession,
    rows: e.details && ky(e.details)
  }) : e.details && Lk(i.body, e.details, e.body);
  const o = dt(e.confirmLabel), s = dt("common.cancel");
  return s.classList.add("secondary"), sf(i.card, s), sf(i.card, o), o.disabled = !0, new Promise((a, c) => {
    let l = !1, d;
    const u = setTimeout(() => {
      try {
        d = n?.(i.card);
      } catch (y) {
        p(() => c(y));
        return;
      }
      (d?.ready ?? Promise.resolve()).then(
        () => {
          !l && !t.aborted && (o.disabled = !1);
        },
        (y) => p(() => c(y))
      );
    }, 500), f = () => {
      p(() => c(Hk(t)));
    }, p = (h) => {
      l || (l = !0, clearTimeout(u), d?.dispose(), t.removeEventListener("abort", f), ma(), h());
    };
    if (t.aborted) {
      f();
      return;
    }
    t.addEventListener("abort", f, { once: !0 }), o.addEventListener("click", () => {
      if (o.disabled) return;
      o.disabled = !0, s.disabled = !0;
      let h;
      try {
        d?.assertCurrent(), h = r ? r() : Promise.resolve();
      } catch (y) {
        p(() => c(y));
        return;
      }
      h.then(
        () => p(a),
        (y) => p(() => c(y))
      );
    }), s.addEventListener(
      "click",
      () => {
        p(() => c(new Error("operation-cancelled")));
      },
      { once: !0 }
    );
  });
}
function Ms(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function Nk(e) {
  return new Promise((t, n) => {
    const r = () => n(Ms(e));
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function af(e) {
  if (e?.aborted) throw Ms(e);
}
async function Ay(e) {
  const t = ed(e.wrapMeta), n = ua(t.wrapMeta);
  let r;
  try {
    const i = await Promise.race([
      ga(n, e.currentRpId, e.abortSignal).then(
        (o) => {
          if (e.abortSignal?.aborted)
            throw o.prfOutput.fill(0), Ms(e.abortSignal);
          return o;
        },
        (o) => {
          throw e.abortSignal?.aborted ? Ms(e.abortSignal) : o;
        }
      ),
      ...e.abortSignal ? [Nk(e.abortSignal)] : []
    ]);
    return r = i.prfOutput, await Sy({
      wrapMeta: t.wrapMeta,
      currentRpId: e.currentRpId,
      assertion: i,
      ...e.abortSignal ? { abortSignal: e.abortSignal } : {},
      ...e.policy ? { policy: e.policy } : {},
      ...e.onCommitted ? { onCommitted: e.onCommitted } : {}
    });
  } finally {
    r?.fill(0);
  }
}
async function Sy(e) {
  const t = ed(e.wrapMeta);
  let n;
  try {
    af(e.abortSignal), n = await Uw(t.wrapMeta, {
      kind: "passkey",
      prfOutput: e.assertion.prfOutput,
      prfSalt: e.assertion.prfSalt
    }), af(e.abortSignal);
    const r = ay({
      vmk: n,
      wrapMeta: t.wrapMeta,
      freshSetup: !1,
      scopeId: t.scopeId,
      ...e.policy ? { policy: e.policy } : {},
      ...e.onCommitted ? { onCommitted: e.onCommitted } : {}
    });
    return n = void 0, { state: r.state, rpId: e.currentRpId, expiresAt: r.expiresAt };
  } finally {
    e.assertion.prfOutput.fill(0), n?.fill(0);
  }
}
function Uk(e) {
  if (typeof e != "object" || e === null)
    throw new S("invalid_payload", "request payload must be an object");
  return e;
}
function Dk(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new S("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function cf(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new S("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function zk(e) {
  const t = Uk(e), n = t.kind === "keypair" ? "keypair" : t.kind === "static" ? "static" : null;
  if (!n) throw new S("invalid_payload", "kind must be static or keypair");
  const r = cf(t.name, "name");
  if (t.rootMetadata !== void 0) throw new S("invalid_payload", "seal cannot set vault root metadata");
  const i = Dk(t.wrapMeta, "wrapMeta");
  if (n === "static") {
    if (t.curve !== void 0) throw new S("invalid_payload", "static seal cannot carry a curve");
    if (t.inputMode !== "parent-value")
      throw new S("invalid_payload", "static seal inputMode must be parent-value");
    return {
      name: r,
      kind: "static",
      inputMode: "parent-value",
      value: cf(t.value, "value"),
      wrapMeta: i
    };
  }
  if (t.inputMode !== void 0)
    throw new S("invalid_payload", "keypair seal is generate-only and does not accept inputMode");
  if (t.value !== void 0)
    throw new S("invalid_payload", "keypair seal cannot accept parent-provided private key material");
  let o;
  try {
    o = ci(t.curve);
  } catch {
    throw new S("invalid_payload", "unsupported signing curve");
  }
  return {
    name: r,
    kind: "keypair",
    ...t.curve !== void 0 ? { curve: o } : {},
    wrapMeta: i
  };
}
function gr(e) {
  const t = /* @__PURE__ */ new Set();
  function n(i) {
    for (let o = 0; o < i.length; o += 1) {
      const s = i.charCodeAt(o);
      if (s >= 55296 && s <= 56319) {
        const a = i.charCodeAt(++o);
        if (!(a >= 56320 && a <= 57343)) throw new Error("signing context contains an unpaired UTF-16 surrogate");
      } else if (s >= 56320 && s <= 57343)
        throw new Error("signing context contains an unpaired UTF-16 surrogate");
    }
  }
  function r(i) {
    if (!(i === null || typeof i == "boolean")) {
      if (typeof i == "string") {
        n(i);
        return;
      }
      if (typeof i == "number") {
        if (!Number.isSafeInteger(i)) throw new Error("signing context numbers must be safe integers; use strings for large quantities");
        return;
      }
      if (typeof i != "object") throw new Error("signing context must contain only JSON values");
      if (!Array.isArray(i) && Object.getPrototypeOf(i) !== Object.prototype && Object.getPrototypeOf(i) !== null)
        throw new Error("signing context must contain only plain JSON objects");
      if (t.has(i)) throw new Error("signing context must not contain cycles");
      if (t.add(i), Array.isArray(i))
        for (const o of i) r(o);
      else
        for (const [o, s] of Object.entries(i))
          n(o), r(s);
      t.delete(i);
    }
  }
  r(e);
}
const Mk = 512, _y = "avibe-vault-signed-context-replay:v2", Kk = "avibe-vault-signed-context-replay:v2", Fk = "avibe-vault-signed-context-replay:v2", xt = /* @__PURE__ */ new Map();
let lf = !1, _i = null;
function gt(e) {
  return typeof e == "object" && e !== null;
}
function Qt(e, t) {
  if (typeof e != "string" || e.length === 0) throw new S("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function yi(e, t) {
  if (e !== void 0) {
    if (typeof e != "string") throw new S("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function Ya(e, t) {
  if (e !== void 0) {
    if (!Array.isArray(e) || !e.every((n) => typeof n == "string"))
      throw new S("invalid_payload", `${t} must be a string array`);
    return e;
  }
}
function jk(e, t) {
  if (e !== "static" && e !== "keypair") throw new S("invalid_payload", `${t} must be static or keypair`);
  return e;
}
function Vk(e) {
  if (e !== "agent-deliver" && e !== "sign" && e !== "reveal")
    throw new S("invalid_payload", "context purpose is invalid");
  return e;
}
function Dc(e, t) {
  if (typeof e != "number" || !Number.isSafeInteger(e) || e < 0)
    throw new S("invalid_payload", `${t} must be a non-negative integer`);
  return e;
}
function qk(e, t) {
  if (!Array.isArray(e) || e.length < 16 || e.length > 128 || !e.every((n) => Number.isInteger(n) && n >= 0 && n <= 255))
    throw new S("invalid_payload", `${t} must contain 16..128 byte integers`);
  return e;
}
function od(e, t) {
  if (!gt(e)) throw new S(t, "agent delivery context.release must be an object");
  return {
    name: Qt(e.name, "context.release.name"),
    ttlSecs: Dc(e.ttlSecs, "context.release.ttlSecs"),
    approvalNonce: qk(e.approvalNonce, "context.release.approvalNonce"),
    approvalExpiresAtUnix: Dc(e.approvalExpiresAtUnix, "context.release.approvalExpiresAtUnix"),
    operationHash: Qt(e.operationHash, "context.release.operationHash")
  };
}
function ye(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(ye).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${ye(t[n])}`).join(",")}}`;
}
function sd(e) {
  const t = gt(e) ? e : null;
  if (!t) throw new S("invalid_payload", "context must be an object");
  if (t.v !== 2) throw new S("invalid_payload", "context version must be 2");
  const n = Vk(t.purpose);
  Qt(t.requestId, "context.requestId"), t.grantId !== void 0 && yi(t.grantId, "context.grantId");
  const r = gt(t.display) ? t.display : null;
  if (!r) throw new S("invalid_payload", "context.display must be an object");
  if (!Array.isArray(r.secrets) || r.secrets.length === 0)
    throw new S("invalid_payload", "context.display.secrets must be a non-empty array");
  r.secrets.forEach((c, l) => {
    if (!gt(c)) throw new S("invalid_payload", `context.display.secrets[${l}] must be an object`);
    Qt(c.name, `context.display.secrets[${l}].name`), jk(c.kind, `context.display.secrets[${l}].kind`);
  }), r.sessionLabel !== void 0 && yi(r.sessionLabel, "context.display.sessionLabel"), r.command !== void 0 && yi(r.command, "context.display.command"), r.egress !== void 0 && yi(r.egress, "context.display.egress");
  const i = r.source;
  if (i !== void 0) {
    if (!gt(i)) throw new S("invalid_payload", "context.display.source must be an object");
    i.env !== void 0 && Ya(i.env, "context.display.source.env"), i.tags !== void 0 && Ya(i.tags, "context.display.source.tags"), i.skills !== void 0 && Ya(i.skills, "context.display.source.skills");
  }
  r.grantTtlSeconds !== void 0 && Dc(r.grantTtlSeconds, "context.display.grantTtlSeconds");
  const o = gt(t.signature) ? t.signature : null;
  if (!o) throw new S("invalid_payload", "context.signature must be an object");
  if (o.alg !== "ed25519") throw new S("invalid_payload", "context signature alg must be ed25519");
  Qt(o.keyId, "context.signature.keyId"), Qt(o.value, "context.signature.value");
  const s = t.agent;
  if (s !== void 0) {
    if (!gt(s)) throw new S("invalid_payload", "context.agent must be an object");
    const c = gt(s.publicKey) ? s.publicKey : null;
    if (!c) throw new S("invalid_payload", "context.agent.publicKey must be an object");
    Qt(c.public_key, "context.agent.publicKey.public_key"), c.fingerprint !== void 0 && yi(c.fingerprint, "context.agent.publicKey.fingerprint"), Qt(s.fingerprint, "context.agent.fingerprint");
  }
  const a = t.release;
  if (n === "agent-deliver") {
    const c = od(a, "invalid_payload");
    if (r.grantTtlSeconds === void 0)
      throw new S("invalid_payload", "agent delivery context must display its release TTL");
    if (r.grantTtlSeconds !== c.ttlSecs)
      throw new S("invalid_payload", "signed release TTL does not match display TTL");
  } else if (a !== void 0 && !gt(a))
    throw new S("invalid_payload", "context.release must be an object");
  return Qt(t.expiresAt, "context.expiresAt"), t;
}
function ba(e) {
  const { signature: t, ...n } = e;
  return ye(n);
}
function ad(e) {
  if (e.context.purpose !== e.expectedPurpose)
    throw new S("invalid_context", `${e.expectedPurpose} context has the wrong purpose`);
  if (!e.context.display.secrets.some(
    (n) => n.name === e.secret.name && n.kind === e.secret.kind
  )) {
    const n = e.secret.kind === "keypair" ? "key" : "secret";
    throw new S("invalid_context", `${e.expectedPurpose} context does not cover the requested ${n}`);
  }
}
function Ks(e) {
  if (e.expectedPurpose && e.context.purpose !== e.expectedPurpose)
    throw new S("invalid_context", "signed context purpose does not match operation");
  const t = e.now ?? Date.now(), n = Date.parse(e.context.expiresAt);
  if (!Number.isFinite(n) || n <= t)
    throw new S("context_expired", "signed context is expired", !0);
  if (!$2({
    rootMetadata: e.rootMetadata,
    keyId: e.context.signature.keyId,
    signature: e.context.signature.value,
    message: ba(e.context)
  })) throw new S("invalid_context_signature", "signed context signature is invalid");
  if (e.context.purpose === "agent-deliver" && od(e.context.release, "invalid_context").approvalExpiresAtUnix * 1e3 <= t)
    throw new S("context_expired", "signed release approval is expired", !0);
}
function cd(e) {
  for (const [t, n] of xt)
    n <= e && xt.delete(t);
}
function Wk() {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}
function ei() {
  return typeof window < "u";
}
function ld() {
  return new S("context_replay_state_unavailable", "signed context replay state is unavailable", !0);
}
function Iy(e) {
  const t = Wk();
  if (!t && e && ei()) throw ld();
  return t;
}
function Ty(e, t) {
  const n = /* @__PURE__ */ new Map();
  if (!gt(e) || e.version !== 2 || !Array.isArray(e.entries)) return n;
  for (const r of e.entries) {
    if (!Array.isArray(r) || r.length !== 2) continue;
    const [i, o] = r;
    typeof i != "string" || i.length === 0 || typeof o != "number" || !Number.isFinite(o) || o > t && n.set(i, Math.max(n.get(i) ?? 0, o));
  }
  return n;
}
function dd(e = Date.now(), t = !1) {
  cd(e);
  const n = Iy(t);
  if (n)
    try {
      n.setItem(_y, JSON.stringify({ version: 2, entries: [...xt] }));
    } catch {
      if (t && ei()) throw ld();
    }
}
function By(e, t = Date.now(), n = !0) {
  for (const [r, i] of e)
    i > t && xt.set(r, Math.max(xt.get(r) ?? 0, i));
  n && dd(t);
}
function ud() {
  if (!(_i || typeof BroadcastChannel > "u"))
    try {
      _i = new BroadcastChannel(Kk), _i.addEventListener("message", (e) => {
        const t = gt(e.data) ? e.data : null;
        !t || t.type !== "signed-context-consumed" || By(Ty({ version: 2, entries: t.entries }, Date.now()));
      });
    } catch {
      _i = null;
    }
}
function Gk(e = Date.now()) {
  lf || (ud(), Py(e, ei()), lf = !0);
}
function Py(e = Date.now(), t = !1) {
  ud();
  const n = Iy(t);
  if (n)
    try {
      By(Ty(JSON.parse(n.getItem(_y) ?? "null"), e), e, !1), cd(e);
    } catch {
      if (t && ei()) throw ld();
      dd(e);
    }
}
function Zk(e) {
  ud();
  try {
    _i?.postMessage({ type: "signed-context-consumed", entries: e });
  } catch {
  }
}
function Yk() {
  const t = globalThis.navigator?.locks;
  return !t || typeof t != "object" || typeof t.request != "function" ? null : t;
}
async function Xk(e) {
  const t = Yk();
  if (t) return await t.request(Fk, { mode: "exclusive" }, e);
  if (typeof window < "u")
    throw new S("context_replay_lock_unavailable", "signed context replay lock is unavailable", !0);
  return await e();
}
function $y(e, t) {
  Gk(t);
  const n = /* @__PURE__ */ new Map();
  for (const r of e) {
    const i = Date.parse(r.expiresAt);
    if (!Number.isFinite(i) || i <= t)
      throw new S("context_expired", "signed context is expired", !0);
    n.set(r.requestId, Math.max(n.get(r.requestId) ?? 0, i));
  }
  cd(t);
  for (const r of n.keys())
    if (xt.has(r))
      throw new S("context_replayed", "signed context requestId was already used", !0);
  if (xt.size + n.size > Mk)
    throw new S("context_replay_cache_full", "signed context replay cache is full", !0);
  return n;
}
function ti(e, t = Date.now()) {
  $y(e, t);
}
async function Mi(e, t = Date.now()) {
  const n = [...e];
  await Xk(() => {
    Py(t, ei());
    const r = $y(n, t), i = /* @__PURE__ */ new Map();
    for (const o of r.keys()) i.set(o, xt.get(o));
    for (const [o, s] of r) xt.set(o, s);
    try {
      dd(t, ei());
    } catch (o) {
      for (const [s, a] of i)
        a === void 0 ? xt.delete(s) : xt.set(s, a);
      throw o;
    }
    Zk([...r]);
  });
}
async function Jk(e, t) {
  if (e.purpose !== "agent-deliver") throw new S("invalid_context", "context is not an agent delivery");
  if (!e.grantId) throw new S("invalid_context", "agent delivery context is missing grantId");
  const n = od(e.release, "invalid_context");
  if (n.name !== t) throw new S("invalid_context", "signed release name does not match release item");
  if (e.display.grantTtlSeconds === void 0 || e.display.grantTtlSeconds !== n.ttlSecs)
    throw new S("invalid_context", "signed release TTL does not match display TTL");
  return {
    purpose: "agent-deliver",
    name: n.name,
    grantId: e.grantId,
    ttlSecs: n.ttlSecs,
    approvalNonce: new Uint8Array(n.approvalNonce),
    approvalExpiresAtUnix: n.approvalExpiresAtUnix,
    operationHash: n.operationHash
  };
}
function Qk(e) {
  if (!e.agent) throw new S("invalid_context", "agent delivery context is missing agent key");
  if (e.agent.publicKey.fingerprint && e.agent.publicKey.fingerprint !== e.agent.fingerprint)
    throw new S("invalid_context", "agent public key fingerprint mismatch");
  return { ...e.agent.publicKey, fingerprint: e.agent.fingerprint };
}
async function eE(e) {
  const t = e.map((n) => ba(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(ye(t))));
}
function df(e) {
  return ye(e.display);
}
const tE = "1.2.3";
let wt = class zc extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof zc ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof zc && n.cause.docsPath || n.docsPath, o = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...i ? [`Docs: https://abitype.dev${i}`] : [],
      ...r ? [`Details: ${r}`] : [],
      `Version: abitype@${tE}`
    ].join(`
`);
    super(o), Object.defineProperty(this, "details", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "docsPath", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "metaMessages", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "shortMessage", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "AbiTypeError"
    }), n.cause && (this.cause = n.cause), this.details = r, this.docsPath = i, this.metaMessages = n.metaMessages, this.shortMessage = t;
  }
};
function un(e, t) {
  return e.exec(t)?.groups;
}
const Oy = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, Cy = /^u?int(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/, Ry = /^\(.+?\).*?$/, uf = /^tuple(?<array>(\[(\d*)\])*)$/;
function Mc(e) {
  let t = e.type;
  if (uf.test(e.type) && "components" in e) {
    t = "(";
    const n = e.components.length;
    for (let i = 0; i < n; i++) {
      const o = e.components[i];
      t += Mc(o), i < n - 1 && (t += ", ");
    }
    const r = un(uf, e.type);
    return t += `)${r?.array || ""}`, Mc({
      ...e,
      type: t
    });
  }
  return "indexed" in e && e.indexed && (t = `${t} indexed`), e.name ? `${t} ${e.name}` : t;
}
function gi(e) {
  let t = "";
  const n = e.length;
  for (let r = 0; r < n; r++) {
    const i = e[r];
    t += Mc(i), r !== n - 1 && (t += ", ");
  }
  return t;
}
function nE(e) {
  return e.type === "function" ? `function ${e.name}(${gi(e.inputs)})${e.stateMutability && e.stateMutability !== "nonpayable" ? ` ${e.stateMutability}` : ""}${e.outputs?.length ? ` returns (${gi(e.outputs)})` : ""}` : e.type === "event" ? `event ${e.name}(${gi(e.inputs)})` : e.type === "error" ? `error ${e.name}(${gi(e.inputs)})` : e.type === "constructor" ? `constructor(${gi(e.inputs)})${e.stateMutability === "payable" ? " payable" : ""}` : e.type === "fallback" ? `fallback() external${e.stateMutability === "payable" ? " payable" : ""}` : "receive() external payable";
}
const Ly = /^error (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function rE(e) {
  return Ly.test(e);
}
function iE(e) {
  return un(Ly, e);
}
const Hy = /^event (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function oE(e) {
  return Hy.test(e);
}
function sE(e) {
  return un(Hy, e);
}
const Ny = /^function (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)(?: (?<scope>external|public{1}))?(?: (?<stateMutability>pure|view|nonpayable|payable{1}))?(?: returns\s?\((?<returns>.*?)\))?$/;
function aE(e) {
  return Ny.test(e);
}
function cE(e) {
  return un(Ny, e);
}
const Uy = /^struct (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*) \{(?<properties>.*?)\}$/;
function Dy(e) {
  return Uy.test(e);
}
function lE(e) {
  return un(Uy, e);
}
const zy = /^constructor\((?<parameters>.*?)\)(?:\s(?<stateMutability>payable{1}))?$/;
function dE(e) {
  return zy.test(e);
}
function uE(e) {
  return un(zy, e);
}
const My = /^fallback\(\) external(?:\s(?<stateMutability>payable{1}))?$/;
function fE(e) {
  return My.test(e);
}
function pE(e) {
  return un(My, e);
}
const hE = /^receive\(\) external payable$/;
function wE(e) {
  return hE.test(e);
}
const yE = /* @__PURE__ */ new Set(["indexed"]), Kc = /* @__PURE__ */ new Set([
  "calldata",
  "memory",
  "storage"
]);
class gE extends wt {
  constructor({ type: t }) {
    super("Unknown type.", {
      metaMessages: [
        `Type "${t}" is not a valid ABI type. Perhaps you forgot to include a struct signature?`
      ]
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "UnknownTypeError"
    });
  }
}
class mE extends wt {
  constructor({ type: t }) {
    super("Unknown type.", {
      metaMessages: [`Type "${t}" is not a valid ABI type.`]
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "UnknownSolidityTypeError"
    });
  }
}
class bE extends wt {
  constructor({ param: t }) {
    super("Invalid ABI parameter.", {
      details: t
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "InvalidParameterError"
    });
  }
}
class vE extends wt {
  constructor({ param: t, name: n }) {
    super("Invalid ABI parameter.", {
      details: t,
      metaMessages: [
        `"${n}" is a protected Solidity keyword. More info: https://docs.soliditylang.org/en/latest/cheatsheet.html`
      ]
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "SolidityProtectedKeywordError"
    });
  }
}
class xE extends wt {
  constructor({ param: t, type: n, modifier: r }) {
    super("Invalid ABI parameter.", {
      details: t,
      metaMessages: [
        `Modifier "${r}" not allowed${n ? ` in "${n}" type` : ""}.`
      ]
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "InvalidModifierError"
    });
  }
}
class kE extends wt {
  constructor({ param: t, type: n, modifier: r }) {
    super("Invalid ABI parameter.", {
      details: t,
      metaMessages: [
        `Modifier "${r}" not allowed${n ? ` in "${n}" type` : ""}.`,
        `Data location can only be specified for array, struct, or mapping types, but "${r}" was given.`
      ]
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "InvalidFunctionModifierError"
    });
  }
}
class EE extends wt {
  constructor({ abiParameter: t }) {
    super("Invalid ABI parameter.", {
      details: JSON.stringify(t, null, 2),
      metaMessages: ["ABI parameter type is invalid."]
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "InvalidAbiTypeParameterError"
    });
  }
}
class di extends wt {
  constructor({ signature: t, type: n }) {
    super(`Invalid ${n} signature.`, {
      details: t
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "InvalidSignatureError"
    });
  }
}
class AE extends wt {
  constructor({ signature: t }) {
    super("Unknown signature.", {
      details: t
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "UnknownSignatureError"
    });
  }
}
class SE extends wt {
  constructor({ signature: t }) {
    super("Invalid struct signature.", {
      details: t,
      metaMessages: ["No properties exist."]
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "InvalidStructSignatureError"
    });
  }
}
class _E extends wt {
  constructor({ type: t }) {
    super("Circular reference detected.", {
      metaMessages: [`Struct "${t}" is a circular reference.`]
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "CircularReferenceError"
    });
  }
}
class IE extends wt {
  constructor({ current: t, depth: n }) {
    super("Unbalanced parentheses.", {
      metaMessages: [
        `"${t.trim()}" has too many ${n > 0 ? "opening" : "closing"} parentheses.`
      ],
      details: `Depth "${n}"`
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "InvalidParenthesisError"
    });
  }
}
function TE(e, t, n) {
  let r = "";
  if (n)
    for (const i of Object.entries(n)) {
      if (!i)
        continue;
      let o = "";
      for (const s of i[1])
        o += `[${s.type}${s.name ? `:${s.name}` : ""}]`;
      r += `(${i[0]}{${o}})`;
    }
  return t ? `${t}:${e}${r}` : `${e}${r}`;
}
const Xa = /* @__PURE__ */ new Map([
  // Unnamed
  ["address", { type: "address" }],
  ["bool", { type: "bool" }],
  ["bytes", { type: "bytes" }],
  ["bytes32", { type: "bytes32" }],
  ["int", { type: "int256" }],
  ["int256", { type: "int256" }],
  ["string", { type: "string" }],
  ["uint", { type: "uint256" }],
  ["uint8", { type: "uint8" }],
  ["uint16", { type: "uint16" }],
  ["uint24", { type: "uint24" }],
  ["uint32", { type: "uint32" }],
  ["uint64", { type: "uint64" }],
  ["uint96", { type: "uint96" }],
  ["uint112", { type: "uint112" }],
  ["uint160", { type: "uint160" }],
  ["uint192", { type: "uint192" }],
  ["uint256", { type: "uint256" }],
  // Named
  ["address owner", { type: "address", name: "owner" }],
  ["address to", { type: "address", name: "to" }],
  ["bool approved", { type: "bool", name: "approved" }],
  ["bytes _data", { type: "bytes", name: "_data" }],
  ["bytes data", { type: "bytes", name: "data" }],
  ["bytes signature", { type: "bytes", name: "signature" }],
  ["bytes32 hash", { type: "bytes32", name: "hash" }],
  ["bytes32 r", { type: "bytes32", name: "r" }],
  ["bytes32 root", { type: "bytes32", name: "root" }],
  ["bytes32 s", { type: "bytes32", name: "s" }],
  ["string name", { type: "string", name: "name" }],
  ["string symbol", { type: "string", name: "symbol" }],
  ["string tokenURI", { type: "string", name: "tokenURI" }],
  ["uint tokenId", { type: "uint256", name: "tokenId" }],
  ["uint8 v", { type: "uint8", name: "v" }],
  ["uint256 balance", { type: "uint256", name: "balance" }],
  ["uint256 tokenId", { type: "uint256", name: "tokenId" }],
  ["uint256 value", { type: "uint256", name: "value" }],
  // Indexed
  [
    "event:address indexed from",
    { type: "address", name: "from", indexed: !0 }
  ],
  ["event:address indexed to", { type: "address", name: "to", indexed: !0 }],
  [
    "event:uint indexed tokenId",
    { type: "uint256", name: "tokenId", indexed: !0 }
  ],
  [
    "event:uint256 indexed tokenId",
    { type: "uint256", name: "tokenId", indexed: !0 }
  ]
]);
function BE(e, t = {}) {
  if (aE(e))
    return PE(e, t);
  if (oE(e))
    return $E(e, t);
  if (rE(e))
    return OE(e, t);
  if (dE(e))
    return CE(e, t);
  if (fE(e))
    return RE(e);
  if (wE(e))
    return {
      type: "receive",
      stateMutability: "payable"
    };
  throw new AE({ signature: e });
}
function PE(e, t = {}) {
  const n = cE(e);
  if (!n)
    throw new di({ signature: e, type: "function" });
  const r = bt(n.parameters), i = [], o = r.length;
  for (let a = 0; a < o; a++)
    i.push(hr(r[a], {
      modifiers: Kc,
      structs: t,
      type: "function"
    }));
  const s = [];
  if (n.returns) {
    const a = bt(n.returns), c = a.length;
    for (let l = 0; l < c; l++)
      s.push(hr(a[l], {
        modifiers: Kc,
        structs: t,
        type: "function"
      }));
  }
  return {
    name: n.name,
    type: "function",
    stateMutability: n.stateMutability ?? "nonpayable",
    inputs: i,
    outputs: s
  };
}
function $E(e, t = {}) {
  const n = sE(e);
  if (!n)
    throw new di({ signature: e, type: "event" });
  const r = bt(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(hr(r[s], {
      modifiers: yE,
      structs: t,
      type: "event"
    }));
  return { name: n.name, type: "event", inputs: i };
}
function OE(e, t = {}) {
  const n = iE(e);
  if (!n)
    throw new di({ signature: e, type: "error" });
  const r = bt(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(hr(r[s], { structs: t, type: "error" }));
  return { name: n.name, type: "error", inputs: i };
}
function CE(e, t = {}) {
  const n = uE(e);
  if (!n)
    throw new di({ signature: e, type: "constructor" });
  const r = bt(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(hr(r[s], { structs: t, type: "constructor" }));
  return {
    type: "constructor",
    stateMutability: n.stateMutability ?? "nonpayable",
    inputs: i
  };
}
function RE(e) {
  const t = pE(e);
  if (!t)
    throw new di({ signature: e, type: "fallback" });
  return {
    type: "fallback",
    stateMutability: t.stateMutability ?? "nonpayable"
  };
}
const LE = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*(?:\spayable)?)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, HE = /^\((?<type>.+?)\)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, NE = /^u?int$/;
function hr(e, t) {
  const n = TE(e, t?.type, t?.structs);
  if (Xa.has(n))
    return Xa.get(n);
  const r = Ry.test(e), i = un(r ? HE : LE, e);
  if (!i)
    throw new bE({ param: e });
  if (i.name && DE(i.name))
    throw new vE({ param: e, name: i.name });
  const o = i.name ? { name: i.name } : {}, s = i.modifier === "indexed" ? { indexed: !0 } : {}, a = t?.structs ?? {};
  let c, l = {};
  if (r) {
    c = "tuple";
    const u = bt(i.type), f = [], p = u.length;
    for (let h = 0; h < p; h++)
      f.push(hr(u[h], { structs: a }));
    l = { components: f };
  } else if (i.type in a)
    c = "tuple", l = { components: a[i.type] };
  else if (NE.test(i.type))
    c = `${i.type}256`;
  else if (i.type === "address payable")
    c = "address";
  else if (c = i.type, t?.type !== "struct" && !Ky(c))
    throw new mE({ type: c });
  if (i.modifier) {
    if (!t?.modifiers?.has?.(i.modifier))
      throw new xE({
        param: e,
        type: t?.type,
        modifier: i.modifier
      });
    if (Kc.has(i.modifier) && !zE(c, !!i.array))
      throw new kE({
        param: e,
        type: t?.type,
        modifier: i.modifier
      });
  }
  const d = {
    type: `${c}${i.array ?? ""}`,
    ...o,
    ...s,
    ...l
  };
  return Xa.set(n, d), d;
}
function bt(e, t = [], n = "", r = 0) {
  const i = e.trim().length;
  for (let o = 0; o < i; o++) {
    const s = e[o], a = e.slice(o + 1);
    switch (s) {
      case ",":
        return r === 0 ? bt(a, [...t, n.trim()]) : bt(a, t, `${n}${s}`, r);
      case "(":
        return bt(a, t, `${n}${s}`, r + 1);
      case ")":
        return bt(a, t, `${n}${s}`, r - 1);
      default:
        return bt(a, t, `${n}${s}`, r);
    }
  }
  if (n === "")
    return t;
  if (r !== 0)
    throw new IE({ current: n, depth: r });
  return t.push(n.trim()), t;
}
function Ky(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || Oy.test(e) || Cy.test(e);
}
const UE = /^(?:after|alias|anonymous|apply|auto|byte|calldata|case|catch|constant|copyof|default|defined|error|event|external|false|final|function|immutable|implements|in|indexed|inline|internal|let|mapping|match|memory|mutable|null|of|override|partial|private|promise|public|pure|reference|relocatable|return|returns|sizeof|static|storage|struct|super|supports|switch|this|true|try|typedef|typeof|var|view|virtual)$/;
function DE(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || e === "tuple" || Oy.test(e) || Cy.test(e) || UE.test(e);
}
function zE(e, t) {
  return t || e === "bytes" || e === "string" || e === "tuple";
}
function ME(e) {
  const t = {}, n = e.length;
  for (let s = 0; s < n; s++) {
    const a = e[s];
    if (!Dy(a))
      continue;
    const c = lE(a);
    if (!c)
      throw new di({ signature: a, type: "struct" });
    const l = c.properties.split(";"), d = [], u = l.length;
    for (let f = 0; f < u; f++) {
      const h = l[f].trim();
      if (!h)
        continue;
      const y = hr(h, {
        type: "struct"
      });
      d.push(y);
    }
    if (!d.length)
      throw new SE({ signature: a });
    t[c.name] = d;
  }
  const r = {}, i = Object.entries(t), o = i.length;
  for (let s = 0; s < o; s++) {
    const [a, c] = i[s];
    r[a] = Fy(c, t);
  }
  return r;
}
const KE = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*)(?<array>(?:\[\d*?\])+?)?$/;
function Fy(e = [], t = {}, n = /* @__PURE__ */ new Set()) {
  const r = [], i = e.length;
  for (let o = 0; o < i; o++) {
    const s = e[o];
    if (Ry.test(s.type))
      r.push(s);
    else {
      const c = un(KE, s.type);
      if (!c?.type)
        throw new EE({ abiParameter: s });
      const { array: l, type: d } = c;
      if (d in t) {
        if (n.has(d))
          throw new _E({ type: d });
        r.push({
          ...s,
          type: `tuple${l ?? ""}`,
          components: Fy(t[d], t, /* @__PURE__ */ new Set([...n, d]))
        });
      } else if (Ky(d))
        r.push(s);
      else
        throw new gE({ type: d });
    }
  }
  return r;
}
function FE(e) {
  const t = ME(e), n = [], r = e.length;
  for (let i = 0; i < r; i++) {
    const o = e[i];
    Dy(o) || n.push(BE(o, t));
  }
  return n;
}
function jy(e, { includeName: t = !1 } = {}) {
  return e ? e.map((n) => jE(n, { includeName: t })).join(t ? ", " : ",") : "";
}
function jE(e, { includeName: t }) {
  return e.type.startsWith("tuple") ? `(${jy(e.components, { includeName: t })})${e.type.slice(5)}` : e.type + (t && e.name ? ` ${e.name}` : "");
}
function to(e, { strict: t = !0 } = {}) {
  return !e || typeof e != "string" ? !1 : t ? /^0x[0-9a-fA-F]*$/.test(e) : e.startsWith("0x");
}
function Te(e) {
  return to(e, { strict: !1 }) ? Math.ceil((e.length - 2) / 2) : e.length;
}
const Vy = "2.54.6";
let Ja = {
  getDocsUrl: ({ docsBaseUrl: e, docsPath: t = "", docsSlug: n }) => t ? `${e ?? "https://viem.sh"}${t}${n ? `#${n}` : ""}` : void 0,
  version: `viem@${Vy}`
};
class ee extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof ee ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof ee && n.cause.docsPath || n.docsPath, o = Ja.getDocsUrl?.({ ...n, docsPath: i }), s = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...o ? [`Docs: ${o}`] : [],
      ...r ? [`Details: ${r}`] : [],
      ...Ja.version ? [`Version: ${Ja.version}`] : []
    ].join(`
`);
    super(s, n.cause ? { cause: n.cause } : void 0), Object.defineProperty(this, "details", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "docsPath", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "metaMessages", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "shortMessage", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "version", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "name", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: "BaseError"
    }), this.details = r, this.docsPath = i, this.metaMessages = n.metaMessages, this.name = n.name ?? this.name, this.shortMessage = t, this.version = Vy;
  }
  walk(t) {
    return qy(this, t);
  }
}
function qy(e, t) {
  return t?.(e) ? e : e && typeof e == "object" && "cause" in e && e.cause !== void 0 ? qy(e.cause, t) : t ? null : e;
}
class VE extends ee {
  constructor({ data: t, params: n, size: r }) {
    super([`Data size of ${r} bytes is too small for given parameters.`].join(`
`), {
      metaMessages: [
        `Params: (${jy(n, { includeName: !0 })})`,
        `Data:   ${t} (${r} bytes)`
      ],
      name: "AbiDecodingDataSizeTooSmallError"
    }), Object.defineProperty(this, "data", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "params", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Object.defineProperty(this, "size", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.data = t, this.params = n, this.size = r;
  }
}
class qE extends ee {
  constructor({ cause: t } = {}) {
    super('Cannot decode zero data ("0x") with ABI parameters.', {
      name: "AbiDecodingZeroDataError",
      cause: t
    });
  }
}
class WE extends ee {
  constructor({ expectedLength: t, givenLength: n, type: r }) {
    super([
      `ABI encoding array length mismatch for type ${r}.`,
      `Expected length: ${t}`,
      `Given length: ${n}`
    ].join(`
`), { name: "AbiEncodingArrayLengthMismatchError" });
  }
}
class GE extends ee {
  constructor({ expectedSize: t, value: n }) {
    super(`Size of bytes "${n}" (bytes${Te(n)}) does not match expected size (bytes${t}).`, { name: "AbiEncodingBytesSizeMismatchError" });
  }
}
class ZE extends ee {
  constructor({ expectedLength: t, givenLength: n }) {
    super([
      "ABI encoding params/values length mismatch.",
      `Expected length (params): ${t}`,
      `Given length (values): ${n}`
    ].join(`
`), { name: "AbiEncodingLengthMismatchError" });
  }
}
class YE extends ee {
  constructor({ expectedSize: t, givenSize: n }) {
    super(`Expected bytes${t}, got bytes${n}.`, {
      name: "BytesSizeMismatchError"
    });
  }
}
class XE extends ee {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid encoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiEncodingType" });
  }
}
class JE extends ee {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid decoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiDecodingType" });
  }
}
class QE extends ee {
  constructor(t) {
    super([`Value "${t}" is not a valid array.`].join(`
`), {
      name: "InvalidArrayError"
    });
  }
}
class Wy extends ee {
  constructor({ offset: t, position: n, size: r }) {
    super(`Slice ${n === "start" ? "starting" : "ending"} at offset "${t}" is out-of-bounds (size: ${r}).`, { name: "SliceOffsetOutOfBoundsError" });
  }
}
class Gy extends ee {
  constructor({ size: t, targetSize: n, type: r }) {
    super(`${r.charAt(0).toUpperCase()}${r.slice(1).toLowerCase()} size (${t}) exceeds padding size (${n}).`, { name: "SizeExceedsPaddingSizeError" });
  }
}
function ui(e, { dir: t, size: n = 32 } = {}) {
  return typeof e == "string" ? zn(e, { dir: t, size: n }) : eA(e, { dir: t, size: n });
}
function zn(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  const r = e.replace("0x", "");
  if (r.length > n * 2)
    throw new Gy({
      size: Math.ceil(r.length / 2),
      targetSize: n,
      type: "hex"
    });
  return `0x${r[t === "right" ? "padEnd" : "padStart"](n * 2, "0")}`;
}
function eA(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  if (e.length > n)
    throw new Gy({
      size: e.length,
      targetSize: n,
      type: "bytes"
    });
  const r = new Uint8Array(n);
  for (let i = 0; i < n; i++) {
    const o = t === "right";
    r[o ? i : n - i - 1] = e[o ? i : e.length - i - 1];
  }
  return r;
}
class fd extends ee {
  constructor({ max: t, min: n, signed: r, size: i, value: o }) {
    super(`Number "${o}" is not in safe ${i ? `${i * 8}-bit ${r ? "signed" : "unsigned"} ` : ""}integer range ${t ? `(${n} to ${t})` : `(above ${n})`}`, { name: "IntegerOutOfRangeError" });
  }
}
class tA extends ee {
  constructor(t) {
    super(`Bytes value "${t}" is not a valid boolean. The bytes array must contain a single byte of either a 0 or 1 value.`, {
      name: "InvalidBytesBooleanError"
    });
  }
}
class nA extends ee {
  constructor({ givenSize: t, maxSize: n }) {
    super(`Size cannot exceed ${n} bytes. Given size: ${t} bytes.`, { name: "SizeOverflowError" });
  }
}
function Ki(e, { dir: t = "left" } = {}) {
  let n = typeof e == "string" ? e.replace("0x", "") : e, r = 0;
  for (let i = 0; i < n.length - 1 && n[t === "left" ? i : n.length - i - 1].toString() === "0"; i++)
    r++;
  return n = t === "left" ? n.slice(r) : n.slice(0, n.length - r), typeof e == "string" ? (n.length === 1 && t === "right" && (n = `${n}0`), `0x${n.length % 2 === 1 ? `0${n}` : n}`) : n;
}
function jt(e, { size: t }) {
  if (Te(e) > t)
    throw new nA({
      givenSize: Te(e),
      maxSize: t
    });
}
function Zy(e, t = {}) {
  const { signed: n } = t;
  t.size && jt(e, { size: t.size });
  const r = BigInt(e);
  if (!n)
    return r;
  const i = (e.length - 2) / 2, o = (1n << BigInt(i) * 8n - 1n) - 1n;
  return r <= o ? r : r - BigInt(`0x${"f".padStart(i * 2, "f")}`) - 1n;
}
function pd(e, t = {}) {
  const n = Zy(e, t), r = Number(n);
  if (!Number.isSafeInteger(r))
    throw new fd({
      max: `${Number.MAX_SAFE_INTEGER}`,
      min: `${Number.MIN_SAFE_INTEGER}`,
      signed: t.signed,
      size: t.size,
      value: `${n}n`
    });
  return r;
}
const rA = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function Fi(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? Q(e, t) : typeof e == "string" ? Xy(e, t) : typeof e == "boolean" ? Yy(e, t) : Je(e, t);
}
function Yy(e, t = {}) {
  const n = `0x${Number(e)}`;
  return typeof t.size == "number" ? (jt(n, { size: t.size }), ui(n, { size: t.size })) : n;
}
function Je(e, t = {}) {
  let n = "";
  for (let i = 0; i < e.length; i++)
    n += rA[e[i]];
  const r = `0x${n}`;
  return typeof t.size == "number" ? (jt(r, { size: t.size }), ui(r, { dir: "right", size: t.size })) : r;
}
function Q(e, t = {}) {
  const { signed: n, size: r } = t, i = BigInt(e);
  let o;
  r ? n ? o = (1n << BigInt(r) * 8n - 1n) - 1n : o = 2n ** (BigInt(r) * 8n) - 1n : typeof e == "number" && (o = BigInt(Number.MAX_SAFE_INTEGER));
  const s = typeof o == "bigint" && n ? -o - 1n : 0;
  if (o && i > o || i < s) {
    const c = typeof e == "bigint" ? "n" : "";
    throw new fd({
      max: o ? `${o}${c}` : void 0,
      min: `${s}${c}`,
      signed: n,
      size: r,
      value: `${e}${c}`
    });
  }
  const a = `0x${(n && i < 0 ? (1n << BigInt(r * 8)) + BigInt(i) : i).toString(16)}`;
  return r ? ui(a, { size: r }) : a;
}
const iA = /* @__PURE__ */ new TextEncoder();
function Xy(e, t = {}) {
  const n = iA.encode(e);
  return Je(n, t);
}
const oA = /* @__PURE__ */ new TextEncoder();
function hd(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? aA(e, t) : typeof e == "boolean" ? sA(e, t) : to(e) ? qn(e, t) : Jy(e, t);
}
function sA(e, t = {}) {
  const n = new Uint8Array(1);
  return n[0] = Number(e), typeof t.size == "number" ? (jt(n, { size: t.size }), ui(n, { size: t.size })) : n;
}
const Xt = {
  zero: 48,
  nine: 57,
  A: 65,
  F: 70,
  a: 97,
  f: 102
};
function ff(e) {
  if (e >= Xt.zero && e <= Xt.nine)
    return e - Xt.zero;
  if (e >= Xt.A && e <= Xt.F)
    return e - (Xt.A - 10);
  if (e >= Xt.a && e <= Xt.f)
    return e - (Xt.a - 10);
}
function qn(e, t = {}) {
  let n = e;
  t.size && (jt(n, { size: t.size }), n = ui(n, { dir: "right", size: t.size }));
  let r = n.slice(2);
  r.length % 2 && (r = `0${r}`);
  const i = r.length / 2, o = new Uint8Array(i);
  for (let s = 0, a = 0; s < i; s++) {
    const c = ff(r.charCodeAt(a++)), l = ff(r.charCodeAt(a++));
    if (c === void 0 || l === void 0)
      throw new ee(`Invalid byte sequence ("${r[a - 2]}${r[a - 1]}" in "${r}").`);
    o[s] = c * 16 + l;
  }
  return o;
}
function aA(e, t) {
  const n = Q(e, t);
  return qn(n);
}
function Jy(e, t = {}) {
  const n = oA.encode(e);
  return typeof t.size == "number" ? (jt(n, { size: t.size }), ui(n, { dir: "right", size: t.size })) : n;
}
const Lo = /* @__PURE__ */ BigInt(2 ** 32 - 1), pf = /* @__PURE__ */ BigInt(32);
function cA(e, t = !1) {
  return t ? { h: Number(e & Lo), l: Number(e >> pf & Lo) } : { h: Number(e >> pf & Lo) | 0, l: Number(e & Lo) | 0 };
}
function lA(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = cA(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const dA = (e, t, n) => e << n | t >>> 32 - n, uA = (e, t, n) => t << n | e >>> 32 - n, fA = (e, t, n) => t << n - 32 | e >>> 64 - n, pA = (e, t, n) => e << n - 32 | t >>> 64 - n;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function hA(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function hf(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function ji(e, ...t) {
  if (!hA(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Fs(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function Qy(e, t) {
  ji(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function wA(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function Vi(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Qa(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function $t(e, t) {
  return e << 32 - t | e >>> t;
}
const yA = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function gA(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function mA(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = gA(e[t]);
  return e;
}
const wf = yA ? (e) => e : mA;
function bA(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function wd(e) {
  return typeof e == "string" && (e = bA(e)), ji(e), e;
}
class eg {
}
function tg(e) {
  const t = (r) => e().update(wd(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
const vA = BigInt(0), mi = BigInt(1), xA = BigInt(2), kA = BigInt(7), EA = BigInt(256), AA = BigInt(113), ng = [], rg = [], ig = [];
for (let e = 0, t = mi, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], ng.push(2 * (5 * r + n)), rg.push((e + 1) * (e + 2) / 2 % 64);
  let i = vA;
  for (let o = 0; o < 7; o++)
    t = (t << mi ^ (t >> kA) * AA) % EA, t & xA && (i ^= mi << (mi << /* @__PURE__ */ BigInt(o)) - mi);
  ig.push(i);
}
const og = lA(ig, !0), SA = og[0], _A = og[1], yf = (e, t, n) => n > 32 ? fA(e, t, n) : dA(e, t, n), gf = (e, t, n) => n > 32 ? pA(e, t, n) : uA(e, t, n);
function IA(e, t = 24) {
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let s = 0; s < 10; s++)
      n[s] = e[s] ^ e[s + 10] ^ e[s + 20] ^ e[s + 30] ^ e[s + 40];
    for (let s = 0; s < 10; s += 2) {
      const a = (s + 8) % 10, c = (s + 2) % 10, l = n[c], d = n[c + 1], u = yf(l, d, 1) ^ n[a], f = gf(l, d, 1) ^ n[a + 1];
      for (let p = 0; p < 50; p += 10)
        e[s + p] ^= u, e[s + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let s = 0; s < 24; s++) {
      const a = rg[s], c = yf(i, o, a), l = gf(i, o, a), d = ng[s];
      i = e[d], o = e[d + 1], e[d] = c, e[d + 1] = l;
    }
    for (let s = 0; s < 50; s += 10) {
      for (let a = 0; a < 10; a++)
        n[a] = e[s + a];
      for (let a = 0; a < 10; a++)
        e[s + a] ^= ~n[(a + 2) % 10] & n[(a + 4) % 10];
    }
    e[0] ^= SA[r], e[1] ^= _A[r];
  }
  Vi(n);
}
class yd extends eg {
  // NOTE: we accept arguments in bytes instead of bits here.
  constructor(t, n, r, i = !1, o = 24) {
    if (super(), this.pos = 0, this.posOut = 0, this.finished = !1, this.destroyed = !1, this.enableXOF = !1, this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.rounds = o, hf(r), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = wA(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    wf(this.state32), IA(this.state32, this.rounds), wf(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    Fs(this), t = wd(t), ji(t);
    const { blockLen: n, state: r } = this, i = t.length;
    for (let o = 0; o < i; ) {
      const s = Math.min(n - this.pos, i - o);
      for (let a = 0; a < s; a++)
        r[this.pos++] ^= t[o++];
      this.pos === n && this.keccak();
    }
    return this;
  }
  finish() {
    if (this.finished)
      return;
    this.finished = !0;
    const { state: t, suffix: n, pos: r, blockLen: i } = this;
    t[r] ^= n, (n & 128) !== 0 && r === i - 1 && this.keccak(), t[i - 1] ^= 128, this.keccak();
  }
  writeInto(t) {
    Fs(this, !1), ji(t), this.finish();
    const n = this.state, { blockLen: r } = this;
    for (let i = 0, o = t.length; i < o; ) {
      this.posOut >= r && this.keccak();
      const s = Math.min(r - this.posOut, o - i);
      t.set(n.subarray(this.posOut, this.posOut + s), i), this.posOut += s, i += s;
    }
    return t;
  }
  xofInto(t) {
    if (!this.enableXOF)
      throw new Error("XOF is not possible for this instance");
    return this.writeInto(t);
  }
  xof(t) {
    return hf(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (Qy(t, this), this.finished)
      throw new Error("digest() was already called");
    return this.writeInto(t), this.destroy(), t;
  }
  digest() {
    return this.digestInto(new Uint8Array(this.outputLen));
  }
  destroy() {
    this.destroyed = !0, Vi(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: s } = this;
    return t || (t = new yd(n, r, i, s, o)), t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = s, t.destroyed = this.destroyed, t;
  }
}
const TA = (e, t, n) => tg(() => new yd(t, e, n)), BA = TA(1, 136, 256 / 8);
function Nt(e, t) {
  const n = t || "hex", r = BA(to(e, { strict: !1 }) ? hd(e) : e);
  return n === "bytes" ? r : Fi(r);
}
const PA = (e) => Nt(hd(e));
function $A(e) {
  return PA(e);
}
function OA(e) {
  let t = !0, n = "", r = 0, i = "", o = !1;
  for (let s = 0; s < e.length; s++) {
    const a = e[s];
    if (["(", ")", ","].includes(a) && (t = !0), a === "(" && r++, a === ")" && r--, !!t) {
      if (r === 0) {
        if (a === " " && ["event", "function", ""].includes(i))
          i = "";
        else if (i += a, a === ")") {
          o = !0;
          break;
        }
        continue;
      }
      if (a === " ") {
        e[s - 1] !== "," && n !== "," && n !== ",(" && (n = "", t = !1);
        continue;
      }
      i += a, n += a;
    }
  }
  if (!o)
    throw new ee("Unable to normalize signature.");
  return i;
}
const CA = (e) => {
  const t = typeof e == "string" ? e : nE(e);
  return OA(t);
};
function RA(e) {
  return $A(CA(e));
}
class mr extends ee {
  constructor({ address: t }) {
    super(`Address "${t}" is invalid.`, {
      metaMessages: [
        "- Address must be a hex value of 20 bytes (40 hex characters).",
        "- Address must match its checksum counterpart."
      ],
      name: "InvalidAddressError"
    });
  }
}
class sg extends Map {
  constructor(t) {
    super(), Object.defineProperty(this, "maxSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.maxSize = t;
  }
  get(t) {
    const n = super.get(t);
    return super.has(t) && (super.delete(t), super.set(t, n)), n;
  }
  set(t, n) {
    if (super.has(t) && super.delete(t), super.set(t, n), this.maxSize && this.size > this.maxSize) {
      const r = super.keys().next().value;
      r !== void 0 && super.delete(r);
    }
    return this;
  }
}
const ec = /* @__PURE__ */ new sg(8192);
function ag(e, t) {
  if (ec.has(`${e}.${t}`))
    return ec.get(`${e}.${t}`);
  const n = e.substring(2).toLowerCase(), r = Nt(Jy(n), "bytes"), i = n.split("");
  for (let s = 0; s < 40; s += 2)
    r[s >> 1] >> 4 >= 8 && i[s] && (i[s] = i[s].toUpperCase()), (r[s >> 1] & 15) >= 8 && i[s + 1] && (i[s + 1] = i[s + 1].toUpperCase());
  const o = `0x${i.join("")}`;
  return ec.set(`${e}.${t}`, o), o;
}
const LA = /^0x[a-fA-F0-9]{40}$/, tc = /* @__PURE__ */ new sg(8192);
function br(e, t) {
  const { strict: n = !0 } = t ?? {}, r = `${e}.${n}`;
  if (tc.has(r))
    return tc.get(r);
  const i = LA.test(e) ? e.toLowerCase() === e ? !0 : n ? ag(e) === e : !0 : !1;
  return tc.set(r, i), i;
}
function HA(e) {
  return typeof e[0] == "string" ? At(e) : NA(e);
}
function NA(e) {
  let t = 0;
  for (const i of e)
    t += i.length;
  const n = new Uint8Array(t);
  let r = 0;
  for (const i of e)
    n.set(i, r), r += i.length;
  return n;
}
function At(e) {
  return `0x${e.reduce((t, n) => t + n.replace("0x", ""), "")}`;
}
function gd(e, t, n, { strict: r } = {}) {
  return to(e, { strict: !1 }) ? ug(e, t, n, {
    strict: r
  }) : dg(e, t, n, {
    strict: r
  });
}
function cg(e, t) {
  if (typeof t == "number" && t > 0 && t > Te(e) - 1)
    throw new Wy({
      offset: t,
      position: "start",
      size: Te(e)
    });
}
function lg(e, t, n) {
  if (typeof t == "number" && typeof n == "number" && Te(e) !== n - t)
    throw new Wy({
      offset: n,
      position: "end",
      size: Te(e)
    });
}
function dg(e, t, n, { strict: r } = {}) {
  cg(e, t);
  const i = e.slice(t, n);
  return r && lg(i, t, n), i;
}
function ug(e, t, n, { strict: r } = {}) {
  cg(e, t);
  const i = `0x${e.replace("0x", "").slice((t ?? 0) * 2, (n ?? e.length) * 2)}`;
  return r && lg(i, t, n), i;
}
const UA = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, fg = /^(u?int)(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/;
function md(e, t) {
  if (e.length !== t.length)
    throw new ZE({
      expectedLength: e.length,
      givenLength: t.length
    });
  const n = DA({
    params: e,
    values: t
  });
  return vd(n);
}
function DA({ params: e, values: t }) {
  const n = [];
  for (let r = 0; r < e.length; r++)
    n.push(bd({ param: e[r], value: t[r] }));
  return n;
}
function bd({ param: e, value: t }) {
  const n = va(e.type);
  if (n) {
    const [r, i] = n;
    return MA(t, { length: r, param: { ...e, type: i } });
  }
  if (e.type === "tuple")
    return qA(t, {
      param: e
    });
  if (e.type === "address")
    return zA(t);
  if (e.type === "bool")
    return FA(t);
  if (e.type.startsWith("uint") || e.type.startsWith("int")) {
    const r = e.type.startsWith("int"), [, , i = "256"] = fg.exec(e.type) ?? [];
    return jA(t, {
      signed: r,
      size: Number(i)
    });
  }
  if (e.type.startsWith("bytes"))
    return KA(t, { param: e });
  if (e.type === "string")
    return VA(t);
  throw new XE(e.type, {
    docsPath: "/docs/contract/encodeAbiParameters"
  });
}
function vd(e) {
  let t = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: s, encoded: a } = e[o];
    s ? t += 32 : t += Te(a);
  }
  const n = [], r = [];
  let i = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: s, encoded: a } = e[o];
    s ? (n.push(Q(t + i, { size: 32 })), r.push(a), i += Te(a)) : n.push(a);
  }
  return At([...n, ...r]);
}
function zA(e) {
  if (!br(e))
    throw new mr({ address: e });
  return { dynamic: !1, encoded: zn(e.toLowerCase()) };
}
function MA(e, { length: t, param: n }) {
  const r = t === null;
  if (!Array.isArray(e))
    throw new QE(e);
  if (!r && e.length !== t)
    throw new WE({
      expectedLength: t,
      givenLength: e.length,
      type: `${n.type}[${t}]`
    });
  let i = e.length === 0 && Fc(n);
  const o = [];
  for (let s = 0; s < e.length; s++) {
    const a = bd({ param: n, value: e[s] });
    a.dynamic && (i = !0), o.push(a);
  }
  if (r || i) {
    const s = vd(o);
    if (r) {
      const a = Q(o.length, { size: 32 });
      return {
        dynamic: !0,
        encoded: At([a, s])
      };
    }
    if (i)
      return { dynamic: !0, encoded: s };
  }
  return {
    dynamic: !1,
    encoded: At(o.map(({ encoded: s }) => s))
  };
}
function KA(e, { param: t }) {
  const [, n] = t.type.split("bytes"), r = Te(e);
  if (!n) {
    let i = e;
    return r % 32 !== 0 && (i = zn(i, {
      dir: "right",
      size: Math.ceil((e.length - 2) / 2 / 32) * 32
    })), {
      dynamic: !0,
      encoded: At([
        zn(Q(r, { size: 32 })),
        i
      ])
    };
  }
  if (r !== Number.parseInt(n, 10))
    throw new GE({
      expectedSize: Number.parseInt(n, 10),
      value: e
    });
  return { dynamic: !1, encoded: zn(e, { dir: "right" }) };
}
function FA(e) {
  if (typeof e != "boolean")
    throw new ee(`Invalid boolean value: "${e}" (type: ${typeof e}). Expected: \`true\` or \`false\`.`);
  return { dynamic: !1, encoded: zn(Yy(e)) };
}
function jA(e, { signed: t, size: n = 256 }) {
  if (typeof n == "number") {
    const r = 2n ** (BigInt(n) - (t ? 1n : 0n)) - 1n, i = t ? -r - 1n : 0n;
    if (e > r || e < i)
      throw new fd({
        max: r.toString(),
        min: i.toString(),
        signed: t,
        size: n / 8,
        value: e.toString()
      });
  }
  return {
    dynamic: !1,
    encoded: Q(e, {
      size: 32,
      signed: t
    })
  };
}
function VA(e) {
  const t = Xy(e), n = Math.ceil(Te(t) / 32), r = [];
  for (let i = 0; i < n; i++)
    r.push(zn(gd(t, i * 32, (i + 1) * 32), {
      dir: "right"
    }));
  return {
    dynamic: !0,
    encoded: At([
      zn(Q(Te(t), { size: 32 })),
      ...r
    ])
  };
}
function qA(e, { param: t }) {
  let n = !1;
  const r = [];
  for (let i = 0; i < t.components.length; i++) {
    const o = t.components[i], s = Array.isArray(e) ? i : o.name, a = bd({
      param: o,
      value: e[s]
    });
    r.push(a), a.dynamic && (n = !0);
  }
  return {
    dynamic: n,
    encoded: n ? vd(r) : At(r.map(({ encoded: i }) => i))
  };
}
function va(e) {
  const t = e.match(/^(.*)\[(\d+)?\]$/);
  return t ? (
    // Return `null` if the array is dynamic.
    [t[2] ? Number(t[2]) : null, t[1]]
  ) : void 0;
}
function Fc(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components.some(Fc);
  const n = va(t);
  return n ? Fc({ ...e, type: n[1] }) : !1;
}
const WA = (e) => gd(RA(e), 0, 4);
class mf extends ee {
  constructor({ offset: t }) {
    super(`Offset \`${t}\` cannot be negative.`, {
      name: "NegativeOffsetError"
    });
  }
}
class GA extends ee {
  constructor({ length: t, position: n }) {
    super(`Position \`${n}\` is out of bounds (\`0 < position < ${t}\`).`, { name: "PositionOutOfBoundsError" });
  }
}
class ZA extends ee {
  constructor({ count: t, limit: n }) {
    super(`Recursive read limit of \`${n}\` exceeded (recursive read count: \`${t}\`).`, { name: "RecursiveReadLimitExceededError" });
  }
}
const YA = {
  bytes: new Uint8Array(),
  dataView: new DataView(new ArrayBuffer(0)),
  position: 0,
  positionReadCount: /* @__PURE__ */ new Map(),
  recursiveReadCount: 0,
  recursiveReadLimit: Number.POSITIVE_INFINITY,
  assertReadLimit() {
    if (this.recursiveReadCount >= this.recursiveReadLimit)
      throw new ZA({
        count: this.recursiveReadCount + 1,
        limit: this.recursiveReadLimit
      });
  },
  assertPosition(e) {
    if (e < 0 || e > this.bytes.length - 1)
      throw new GA({
        length: this.bytes.length,
        position: e
      });
  },
  decrementPosition(e) {
    if (e < 0)
      throw new mf({ offset: e });
    const t = this.position - e;
    this.assertPosition(t), this.position = t;
  },
  getReadCount(e) {
    return this.positionReadCount.get(e || this.position) || 0;
  },
  incrementPosition(e) {
    if (e < 0)
      throw new mf({ offset: e });
    const t = this.position + e;
    this.assertPosition(t), this.position = t;
  },
  inspectByte(e) {
    const t = e ?? this.position;
    return this.assertPosition(t), this.bytes[t];
  },
  inspectBytes(e, t) {
    const n = t ?? this.position;
    return this.assertPosition(n + e - 1), this.bytes.subarray(n, n + e);
  },
  inspectUint8(e) {
    const t = e ?? this.position;
    return this.assertPosition(t), this.bytes[t];
  },
  inspectUint16(e) {
    const t = e ?? this.position;
    return this.assertPosition(t + 1), this.dataView.getUint16(t);
  },
  inspectUint24(e) {
    const t = e ?? this.position;
    return this.assertPosition(t + 2), (this.dataView.getUint16(t) << 8) + this.dataView.getUint8(t + 2);
  },
  inspectUint32(e) {
    const t = e ?? this.position;
    return this.assertPosition(t + 3), this.dataView.getUint32(t);
  },
  pushByte(e) {
    this.assertPosition(this.position), this.bytes[this.position] = e, this.position++;
  },
  pushBytes(e) {
    this.assertPosition(this.position + e.length - 1), this.bytes.set(e, this.position), this.position += e.length;
  },
  pushUint8(e) {
    this.assertPosition(this.position), this.bytes[this.position] = e, this.position++;
  },
  pushUint16(e) {
    this.assertPosition(this.position + 1), this.dataView.setUint16(this.position, e), this.position += 2;
  },
  pushUint24(e) {
    this.assertPosition(this.position + 2), this.dataView.setUint16(this.position, e >> 8), this.dataView.setUint8(this.position + 2, e & 255), this.position += 3;
  },
  pushUint32(e) {
    this.assertPosition(this.position + 3), this.dataView.setUint32(this.position, e), this.position += 4;
  },
  readByte() {
    this.assertReadLimit(), this._touch();
    const e = this.inspectByte();
    return this.position++, e;
  },
  readBytes(e, t) {
    this.assertReadLimit(), this._touch();
    const n = this.inspectBytes(e);
    return this.position += t ?? e, n;
  },
  readUint8() {
    this.assertReadLimit(), this._touch();
    const e = this.inspectUint8();
    return this.position += 1, e;
  },
  readUint16() {
    this.assertReadLimit(), this._touch();
    const e = this.inspectUint16();
    return this.position += 2, e;
  },
  readUint24() {
    this.assertReadLimit(), this._touch();
    const e = this.inspectUint24();
    return this.position += 3, e;
  },
  readUint32() {
    this.assertReadLimit(), this._touch();
    const e = this.inspectUint32();
    return this.position += 4, e;
  },
  get remaining() {
    return this.bytes.length - this.position;
  },
  setPosition(e) {
    const t = this.position;
    return this.assertPosition(e), this.position = e, () => this.position = t;
  },
  _touch() {
    if (this.recursiveReadLimit === Number.POSITIVE_INFINITY)
      return;
    const e = this.getReadCount();
    this.positionReadCount.set(this.position, e + 1), e > 0 && this.recursiveReadCount++;
  }
};
function xd(e, { recursiveReadLimit: t = 8192 } = {}) {
  const n = Object.create(YA);
  return n.bytes = e, n.dataView = new DataView(e.buffer ?? e, e.byteOffset, e.byteLength), n.positionReadCount = /* @__PURE__ */ new Map(), n.recursiveReadLimit = t, n;
}
function XA(e, t = {}) {
  typeof t.size < "u" && jt(e, { size: t.size });
  const n = Je(e, t);
  return Zy(n, t);
}
function JA(e, t = {}) {
  let n = e;
  if (typeof t.size < "u" && (jt(n, { size: t.size }), n = Ki(n)), n.length > 1 || n[0] > 1)
    throw new tA(n);
  return !!n[0];
}
function an(e, t = {}) {
  typeof t.size < "u" && jt(e, { size: t.size });
  const n = Je(e, t);
  return pd(n, t);
}
function QA(e, t = {}) {
  let n = e;
  return typeof t.size < "u" && (jt(n, { size: t.size }), n = Ki(n, { dir: "right" })), new TextDecoder().decode(n);
}
function eS(e, t) {
  const n = typeof t == "string" ? qn(t) : t, r = xd(n);
  if (Te(n) === 0 && e.length > 0)
    throw new qE();
  if (Te(t) && Te(t) < 32)
    throw new VE({
      data: typeof t == "string" ? t : Je(t),
      params: e,
      size: Te(t)
    });
  let i = 0;
  const o = [];
  for (let s = 0; s < e.length; ++s) {
    const a = e[s];
    i < n.length && r.setPosition(i);
    const [c, l] = Fr(r, a, {
      staticPosition: 0
    });
    i += l, o.push(c);
  }
  return o;
}
function Fr(e, t, { staticPosition: n }) {
  const r = va(t.type);
  if (r) {
    const [i, o] = r;
    return nS(e, { ...t, type: o }, { length: i, staticPosition: n });
  }
  if (t.type === "tuple")
    return sS(e, t, { staticPosition: n });
  if (t.type === "address")
    return tS(e);
  if (t.type === "bool")
    return rS(e);
  if (t.type.startsWith("bytes"))
    return iS(e, t, { staticPosition: n });
  if (t.type.startsWith("uint") || t.type.startsWith("int"))
    return oS(e, t);
  if (t.type === "string")
    return aS(e, { staticPosition: n });
  throw new JE(t.type, {
    docsPath: "/docs/contract/decodeAbiParameters"
  });
}
const bf = 32, jc = 32;
function tS(e) {
  const t = e.readBytes(32);
  return [ag(Je(dg(t, -20))), 32];
}
function nS(e, t, { length: n, staticPosition: r }) {
  if (n === null) {
    const s = an(e.readBytes(jc)), a = r + s, c = a + bf;
    e.setPosition(a);
    const l = an(e.readBytes(bf)), d = qi(t);
    let u = 0;
    const f = [];
    for (let p = 0; p < l; ++p) {
      e.setPosition(c + (d ? p * 32 : u));
      const [h, y] = Fr(e, t, {
        staticPosition: c
      });
      u += y, f.push(h), y === 0 && (e.assertReadLimit(), e._touch());
    }
    return e.setPosition(r + 32), [f, 32];
  }
  if (qi(t)) {
    const s = an(e.readBytes(jc)), a = r + s, c = [];
    for (let l = 0; l < n; ++l) {
      e.setPosition(a + l * 32);
      const [d] = Fr(e, t, {
        staticPosition: a
      });
      c.push(d);
    }
    return e.setPosition(r + 32), [c, 32];
  }
  let i = 0;
  const o = [];
  for (let s = 0; s < n; ++s) {
    const [a, c] = Fr(e, t, {
      staticPosition: r + i
    });
    i += c, o.push(a), c === 0 && (e.assertReadLimit(), e._touch());
  }
  return [o, i];
}
function rS(e) {
  return [JA(e.readBytes(32), { size: 32 }), 32];
}
function iS(e, t, { staticPosition: n }) {
  const [r, i] = t.type.split("bytes");
  if (!i) {
    const s = an(e.readBytes(32));
    e.setPosition(n + s);
    const a = an(e.readBytes(32));
    if (a === 0)
      return e.setPosition(n + 32), ["0x", 32];
    const c = e.readBytes(a);
    return e.setPosition(n + 32), [Je(c), 32];
  }
  return [Je(e.readBytes(Number.parseInt(i, 10), 32)), 32];
}
function oS(e, t) {
  const n = t.type.startsWith("int"), r = Number.parseInt(t.type.split("int")[1] || "256", 10), i = e.readBytes(32);
  return [
    r > 48 ? XA(i, { signed: n }) : an(i, { signed: n }),
    32
  ];
}
function sS(e, t, { staticPosition: n }) {
  const r = t.components.length === 0 || t.components.some(({ name: s }) => !s), i = r ? [] : {};
  let o = 0;
  if (qi(t)) {
    const s = an(e.readBytes(jc)), a = n + s;
    for (let c = 0; c < t.components.length; ++c) {
      const l = t.components[c];
      e.setPosition(a + o);
      const [d, u] = Fr(e, l, {
        staticPosition: a
      });
      o += u, i[r ? c : l?.name] = d;
    }
    return e.setPosition(n + 32), [i, 32];
  }
  for (let s = 0; s < t.components.length; ++s) {
    const a = t.components[s], [c, l] = Fr(e, a, {
      staticPosition: n
    });
    i[r ? s : a?.name] = c, o += l;
  }
  return [i, o];
}
function aS(e, { staticPosition: t }) {
  const n = an(e.readBytes(32)), r = t + n;
  e.setPosition(r);
  const i = an(e.readBytes(32));
  if (i === 0)
    return e.setPosition(t + 32), ["", 32];
  const o = e.readBytes(i, 32), s = QA(Ki(o));
  return e.setPosition(t + 32), [s, 32];
}
function qi(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components?.some(qi);
  const n = va(e.type);
  return !!(n && qi({ ...e, type: n[1] }));
}
const cS = (e, t, n) => JSON.stringify(e, (r, i) => typeof i == "bigint" ? i.toString() : i, n), lS = {
  ether: -9,
  wei: 9
};
function dS(e, t) {
  let n = e.toString();
  const r = n.startsWith("-");
  r && (n = n.slice(1)), n = n.padStart(t, "0");
  let [i, o] = [
    n.slice(0, n.length - t),
    n.slice(n.length - t)
  ];
  return o = o.replace(/(0+)$/, ""), `${r ? "-" : ""}${i || "0"}${o ? `.${o}` : ""}`;
}
function Vc(e, t = "wei") {
  return dS(e, lS[t]);
}
function uS(e) {
  const t = Object.entries(e).map(([r, i]) => i === void 0 || i === !1 ? null : [r, i]).filter(Boolean), n = t.reduce((r, [i]) => Math.max(r, i.length), 0);
  return t.map(([r, i]) => `  ${`${r}:`.padEnd(n + 1)}  ${i}`).join(`
`);
}
class fS extends ee {
  constructor({ transaction: t }) {
    super("Cannot infer a transaction type from provided transaction.", {
      metaMessages: [
        "Provided Transaction:",
        "{",
        uS(t),
        "}",
        "",
        "To infer the type, either provide:",
        "- a `type` to the Transaction, or",
        "- an EIP-1559 Transaction with `maxFeePerGas`, or",
        "- an EIP-2930 Transaction with `gasPrice` & `accessList`, or",
        "- an EIP-4844 Transaction with `blobs`, `blobVersionedHashes`, `sidecars`, or",
        "- an EIP-7702 Transaction with `authorizationList`, or",
        "- a Legacy Transaction with `gasPrice`"
      ],
      name: "InvalidSerializableTransactionError"
    });
  }
}
class pS extends ee {
  constructor({ serializedType: t }) {
    super(`Serialized transaction type "${t}" is invalid.`, {
      name: "InvalidSerializedTransactionType"
    }), Object.defineProperty(this, "serializedType", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.serializedType = t;
  }
}
class hS extends ee {
  constructor({ storageKey: t }) {
    super(`Size for storage key "${t}" is invalid. Expected 32 bytes. Got ${Math.floor((t.length - 2) / 2)} bytes.`, { name: "InvalidStorageKeySizeError" });
  }
}
function ni(e, t = "hex") {
  const n = pg(e), r = xd(new Uint8Array(n.length));
  return n.encode(r), t === "hex" ? Je(r.bytes) : r.bytes;
}
function pg(e) {
  return Array.isArray(e) ? wS(e.map((t) => pg(t))) : yS(e);
}
function wS(e) {
  const t = e.reduce((i, o) => i + o.length, 0), n = hg(t);
  return {
    length: t <= 55 ? 1 + t : 1 + n + t,
    encode(i) {
      t <= 55 ? i.pushByte(192 + t) : (i.pushByte(247 + n), n === 1 ? i.pushUint8(t) : n === 2 ? i.pushUint16(t) : n === 3 ? i.pushUint24(t) : i.pushUint32(t));
      for (const { encode: o } of e)
        o(i);
    }
  };
}
function yS(e) {
  const t = typeof e == "string" ? qn(e) : e, n = hg(t.length);
  return {
    length: t.length === 1 && t[0] < 128 ? 1 : t.length <= 55 ? 1 + t.length : 1 + n + t.length,
    encode(i) {
      t.length === 1 && t[0] < 128 ? i.pushBytes(t) : t.length <= 55 ? (i.pushByte(128 + t.length), i.pushBytes(t)) : (i.pushByte(183 + n), n === 1 ? i.pushUint8(t.length) : n === 2 ? i.pushUint16(t.length) : n === 3 ? i.pushUint24(t.length) : i.pushUint32(t.length), i.pushBytes(t));
    }
  };
}
function hg(e) {
  if (e < 2 ** 8)
    return 1;
  if (e < 2 ** 16)
    return 2;
  if (e < 2 ** 24)
    return 3;
  if (e < 2 ** 32)
    return 4;
  throw new ee("Length is too large.");
}
class xa extends ee {
  constructor({ cause: t, maxFeePerGas: n } = {}) {
    super(`The fee cap (\`maxFeePerGas\`${n ? ` = ${Vc(n)} gwei` : ""}) cannot be higher than the maximum allowed value (2^256-1).`, {
      cause: t,
      name: "FeeCapTooHighError"
    });
  }
}
Object.defineProperty(xa, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max fee per gas higher than 2\^256-1|fee cap higher than 2\^256-1/
});
class wg extends ee {
  constructor({ cause: t, maxPriorityFeePerGas: n, maxFeePerGas: r } = {}) {
    super([
      `The provided tip (\`maxPriorityFeePerGas\`${n ? ` = ${Vc(n)} gwei` : ""}) cannot be higher than the fee cap (\`maxFeePerGas\`${r ? ` = ${Vc(r)} gwei` : ""}).`
    ].join(`
`), {
      cause: t,
      name: "TipAboveFeeCapError"
    });
  }
}
Object.defineProperty(wg, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max priority fee per gas higher than max fee per gas|tip higher than fee cap/
});
const kd = 2n ** 256n - 1n;
function yg(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((o) => qn(o)) : e.blobs, i = [];
  for (const o of r)
    i.push(Uint8Array.from(t.blobToKzgCommitment(o)));
  return n === "bytes" ? i : i.map((o) => Je(o));
}
function gg(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((s) => qn(s)) : e.blobs, i = typeof e.commitments[0] == "string" ? e.commitments.map((s) => qn(s)) : e.commitments, o = [];
  for (let s = 0; s < r.length; s++) {
    const a = r[s], c = i[s];
    o.push(Uint8Array.from(t.computeBlobKzgProof(a, c)));
  }
  return n === "bytes" ? o : o.map((s) => Je(s));
}
function gS(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, l = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + l, a, r);
}
function mS(e, t, n) {
  return e & t ^ ~e & n;
}
function bS(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
class vS extends eg {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Qa(this.buffer);
  }
  update(t) {
    Fs(this), t = wd(t), ji(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Qa(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Fs(this), Qy(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, Vi(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    gS(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Qa(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const l = c / 4, d = this.get();
    if (l > d.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < l; u++)
      a.setUint32(4 * u, d[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t || (t = new this.constructor()), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: s, pos: a } = this;
    return t.destroyed = s, t.finished = o, t.length = i, t.pos = a, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
}
const $n = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), xS = /* @__PURE__ */ Uint32Array.from([
  1116352408,
  1899447441,
  3049323471,
  3921009573,
  961987163,
  1508970993,
  2453635748,
  2870763221,
  3624381080,
  310598401,
  607225278,
  1426881987,
  1925078388,
  2162078206,
  2614888103,
  3248222580,
  3835390401,
  4022224774,
  264347078,
  604807628,
  770255983,
  1249150122,
  1555081692,
  1996064986,
  2554220882,
  2821834349,
  2952996808,
  3210313671,
  3336571891,
  3584528711,
  113926993,
  338241895,
  666307205,
  773529912,
  1294757372,
  1396182291,
  1695183700,
  1986661051,
  2177026350,
  2456956037,
  2730485921,
  2820302411,
  3259730800,
  3345764771,
  3516065817,
  3600352804,
  4094571909,
  275423344,
  430227734,
  506948616,
  659060556,
  883997877,
  958139571,
  1322822218,
  1537002063,
  1747873779,
  1955562222,
  2024104815,
  2227730452,
  2361852424,
  2428436474,
  2756734187,
  3204031479,
  3329325298
]), On = /* @__PURE__ */ new Uint32Array(64);
class kS extends vS {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = $n[0] | 0, this.B = $n[1] | 0, this.C = $n[2] | 0, this.D = $n[3] | 0, this.E = $n[4] | 0, this.F = $n[5] | 0, this.G = $n[6] | 0, this.H = $n[7] | 0;
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: s, G: a, H: c } = this;
    return [t, n, r, i, o, s, a, c];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = s | 0, this.G = a | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      On[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = On[u - 15], p = On[u - 2], h = $t(f, 7) ^ $t(f, 18) ^ f >>> 3, y = $t(p, 17) ^ $t(p, 19) ^ p >>> 10;
      On[u] = y + On[u - 7] + h + On[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = $t(a, 6) ^ $t(a, 11) ^ $t(a, 25), p = d + f + mS(a, c, l) + xS[u] + On[u] | 0, y = ($t(r, 2) ^ $t(r, 13) ^ $t(r, 22)) + bS(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    Vi(On);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), Vi(this.buffer);
  }
}
const ES = /* @__PURE__ */ tg(() => new kS()), AS = ES;
function SS(e, t) {
  return AS(to(e, { strict: !1 }) ? hd(e) : e);
}
function _S(e) {
  const { commitment: t, version: n = 1 } = e, r = e.to ?? (typeof t == "string" ? "hex" : "bytes"), i = SS(t);
  return i.set([n], 0), r === "bytes" ? i : Je(i);
}
function IS(e) {
  const { commitments: t, version: n } = e, r = e.to ?? (typeof t[0] == "string" ? "hex" : "bytes"), i = [];
  for (const o of t)
    i.push(_S({
      commitment: o,
      to: r,
      version: n
    }));
  return i;
}
const vf = 6, mg = 32, Ed = 4096, bg = mg * Ed, xf = bg * vf - // terminator byte (0x80).
1 - // zero byte (0x00) appended to each field element.
1 * Ed * vf, vg = 1;
class TS extends ee {
  constructor({ maxSize: t, size: n }) {
    super("Blob size is too large.", {
      metaMessages: [`Max: ${t} bytes`, `Given: ${n} bytes`],
      name: "BlobSizeTooLargeError"
    });
  }
}
class xg extends ee {
  constructor() {
    super("Blob data must not be empty.", { name: "EmptyBlobError" });
  }
}
class BS extends ee {
  constructor({ hash: t, size: n }) {
    super(`Versioned hash "${t}" size is invalid.`, {
      metaMessages: ["Expected: 32", `Received: ${n}`],
      name: "InvalidVersionedHashSizeError"
    });
  }
}
class PS extends ee {
  constructor({ hash: t, version: n }) {
    super(`Versioned hash "${t}" version is invalid.`, {
      metaMessages: [
        `Expected: ${vg}`,
        `Received: ${n}`
      ],
      name: "InvalidVersionedHashVersionError"
    });
  }
}
function $S(e) {
  const t = e.to ?? (typeof e.data == "string" ? "hex" : "bytes"), n = typeof e.data == "string" ? qn(e.data) : e.data, r = Te(n);
  if (!r)
    throw new xg();
  if (r > xf)
    throw new TS({
      maxSize: xf,
      size: r
    });
  const i = [];
  let o = !0, s = 0;
  for (; o; ) {
    const a = xd(new Uint8Array(bg));
    let c = 0;
    for (; c < Ed; ) {
      const l = n.slice(s, s + (mg - 1));
      if (a.pushByte(0), a.pushBytes(l), l.length < 31) {
        a.pushByte(128), o = !1;
        break;
      }
      c++, s += 31;
    }
    i.push(a);
  }
  return t === "bytes" ? i.map((a) => a.bytes) : i.map((a) => Je(a.bytes));
}
function OS(e) {
  const { data: t, kzg: n, to: r } = e, i = e.blobs ?? $S({ data: t, to: r }), o = e.commitments ?? yg({ blobs: i, kzg: n, to: r }), s = e.proofs ?? gg({ blobs: i, commitments: o, kzg: n, to: r }), a = [];
  for (let c = 0; c < i.length; c++)
    a.push({
      blob: i[c],
      commitment: o[c],
      proof: s[c]
    });
  return a;
}
function CS(e) {
  if (e.type)
    return e.type;
  if (typeof e.authorizationList < "u")
    return "eip7702";
  if (typeof e.blobs < "u" || typeof e.blobVersionedHashes < "u" || typeof e.maxFeePerBlobGas < "u" || typeof e.sidecars < "u")
    return "eip4844";
  if (typeof e.maxFeePerGas < "u" || typeof e.maxPriorityFeePerGas < "u")
    return "eip1559";
  if (typeof e.gasPrice < "u")
    return typeof e.accessList < "u" ? "eip2930" : "legacy";
  throw new fS({ transaction: e });
}
class ka extends ee {
  constructor({ chainId: t }) {
    super(typeof t == "number" ? `Chain ID "${t}" is invalid.` : "Chain ID is invalid.", { name: "InvalidChainIdError" });
  }
}
function RS(e) {
  const { authorizationList: t } = e;
  if (t)
    for (const n of t) {
      const { chainId: r } = n, i = n.address;
      if (!br(i))
        throw new mr({ address: i });
      if (r < 0)
        throw new ka({ chainId: r });
    }
  Ad(e);
}
function LS(e) {
  const { blobVersionedHashes: t } = e;
  if (t) {
    if (t.length === 0)
      throw new xg();
    for (const n of t) {
      const r = Te(n), i = pd(gd(n, 0, 1));
      if (r !== 32)
        throw new BS({ hash: n, size: r });
      if (i !== vg)
        throw new PS({
          hash: n,
          version: i
        });
    }
  }
  Ad(e);
}
function Ad(e) {
  const { chainId: t, maxPriorityFeePerGas: n, maxFeePerGas: r, to: i } = e;
  if (t <= 0)
    throw new ka({ chainId: t });
  if (i && !br(i))
    throw new mr({ address: i });
  if (r && r > kd)
    throw new xa({ maxFeePerGas: r });
  if (n && r && n > r)
    throw new wg({ maxFeePerGas: r, maxPriorityFeePerGas: n });
}
function HS(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (t <= 0)
    throw new ka({ chainId: t });
  if (o && !br(o))
    throw new mr({ address: o });
  if (n || i)
    throw new ee("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid EIP-2930 Transaction attribute.");
  if (r && r > kd)
    throw new xa({ maxFeePerGas: r });
}
function NS(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (o && !br(o))
    throw new mr({ address: o });
  if (typeof t < "u" && t <= 0)
    throw new ka({ chainId: t });
  if (n || i)
    throw new ee("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid Legacy Transaction attribute.");
  if (r && r > kd)
    throw new xa({ maxFeePerGas: r });
}
function Ea(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (let n = 0; n < e.length; n++) {
    const { address: r, storageKeys: i } = e[n];
    for (let o = 0; o < i.length; o++)
      if (i[o].length - 2 !== 64)
        throw new hS({ storageKey: i[o] });
    if (!br(r, { strict: !1 }))
      throw new mr({ address: r });
    t.push([r, i]);
  }
  return t;
}
function US(e, t) {
  const n = CS(e);
  return n === "eip1559" ? MS(e, t) : n === "eip2930" ? KS(e, t) : n === "eip4844" ? zS(e, t) : n === "eip7702" ? DS(e, t) : FS(e);
}
function DS(e, t) {
  const { authorizationList: n, chainId: r, gas: i, nonce: o, to: s, value: a, maxFeePerGas: c, maxPriorityFeePerGas: l, accessList: d, data: u } = e;
  RS(e);
  const f = Ea(d), p = jS(n);
  return At([
    "0x04",
    ni([
      Q(r),
      o ? Q(o) : "0x",
      l ? Q(l) : "0x",
      c ? Q(c) : "0x",
      i ? Q(i) : "0x",
      s ?? "0x",
      a ? Q(a) : "0x",
      u ?? "0x",
      f,
      p,
      ...no(e, t)
    ])
  ]);
}
function zS(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: s, maxFeePerBlobGas: a, maxFeePerGas: c, maxPriorityFeePerGas: l, accessList: d, data: u } = e;
  LS(e);
  let f = e.blobVersionedHashes, p = e.sidecars;
  if (e.blobs && (typeof f > "u" || typeof p > "u")) {
    const E = typeof e.blobs[0] == "string" ? e.blobs : e.blobs.map((L) => Je(L)), O = e.kzg, B = yg({
      blobs: E,
      kzg: O
    });
    if (typeof f > "u" && (f = IS({
      commitments: B
    })), typeof p > "u") {
      const L = gg({ blobs: E, commitments: B, kzg: O });
      p = OS({ blobs: E, commitments: B, proofs: L });
    }
  }
  const h = Ea(d), y = [
    Q(n),
    i ? Q(i) : "0x",
    l ? Q(l) : "0x",
    c ? Q(c) : "0x",
    r ? Q(r) : "0x",
    o ?? "0x",
    s ? Q(s) : "0x",
    u ?? "0x",
    h,
    a ? Q(a) : "0x",
    f ?? [],
    ...no(e, t)
  ], w = [], m = [], g = [];
  if (p)
    for (let E = 0; E < p.length; E++) {
      const { blob: O, commitment: B, proof: L } = p[E];
      w.push(O), m.push(B), g.push(L);
    }
  return At([
    "0x03",
    // If sidecars are enabled, envelope turns into a "wrapper":
    ni(p ? [y, w, m, g] : y)
  ]);
}
function MS(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: s, maxFeePerGas: a, maxPriorityFeePerGas: c, accessList: l, data: d } = e;
  Ad(e);
  const u = Ea(l), f = [
    Q(n),
    i ? Q(i) : "0x",
    c ? Q(c) : "0x",
    a ? Q(a) : "0x",
    r ? Q(r) : "0x",
    o ?? "0x",
    s ? Q(s) : "0x",
    d ?? "0x",
    u,
    ...no(e, t)
  ];
  return At([
    "0x02",
    ni(f)
  ]);
}
function KS(e, t) {
  const { chainId: n, gas: r, data: i, nonce: o, to: s, value: a, accessList: c, gasPrice: l } = e;
  HS(e);
  const d = Ea(c), u = [
    Q(n),
    o ? Q(o) : "0x",
    l ? Q(l) : "0x",
    r ? Q(r) : "0x",
    s ?? "0x",
    a ? Q(a) : "0x",
    i ?? "0x",
    d,
    ...no(e, t)
  ];
  return At([
    "0x01",
    ni(u)
  ]);
}
function FS(e, t) {
  const { chainId: n = 0, gas: r, data: i, nonce: o, to: s, value: a, gasPrice: c } = e;
  NS(e);
  let l = [
    o ? Q(o) : "0x",
    c ? Q(c) : "0x",
    r ? Q(r) : "0x",
    s ?? "0x",
    a ? Q(a) : "0x",
    i ?? "0x"
  ];
  return n > 0 && (l = [
    ...l,
    Q(n),
    "0x",
    "0x"
  ]), ni(l);
}
function no(e, t) {
  const n = t ?? e, { v: r, yParity: i } = n;
  if (typeof n.r > "u")
    return [];
  if (typeof n.s > "u")
    return [];
  if (typeof r > "u" && typeof i > "u")
    return [];
  const o = Ki(n.r), s = Ki(n.s);
  return [typeof i == "number" ? i ? Q(1) : "0x" : r === 0n ? "0x" : r === 1n ? Q(1) : r === 27n ? "0x" : Q(1), o === "0x00" ? "0x" : o, s === "0x00" ? "0x" : s];
}
function jS(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (const n of e) {
    const { chainId: r, nonce: i, ...o } = n, s = n.address;
    t.push([
      r ? Fi(r) : "0x",
      s,
      i ? Fi(i) : "0x",
      ...no({}, o)
    ]);
  }
  return t;
}
class VS extends ee {
  constructor({ domain: t }) {
    super(`Invalid domain "${cS(t)}".`, {
      metaMessages: ["Must be a valid EIP-712 domain."]
    });
  }
}
class qS extends ee {
  constructor({ primaryType: t, types: n }) {
    super(`Invalid primary type \`${t}\` must be one of \`${JSON.stringify(Object.keys(n))}\`.`, {
      docsPath: "/api/glossary/Errors#typeddatainvalidprimarytypeerror",
      metaMessages: ["Check that the primary type is a key in `types`."]
    });
  }
}
class WS extends ee {
  constructor({ type: t }) {
    super(`Struct type "${t}" is invalid.`, {
      metaMessages: ["Struct type must not be a Solidity type."],
      name: "InvalidStructTypeError"
    });
  }
}
function GS(e) {
  const { domain: t, message: n, primaryType: r, types: i } = e, o = (s, a) => {
    for (const c of s) {
      const { name: l, type: d } = c, u = a[l], f = d.match(fg);
      if (f && (typeof u == "number" || typeof u == "bigint")) {
        const [y, w, m] = f;
        Q(u, {
          signed: w === "int",
          size: Number.parseInt(m, 10) / 8
        });
      }
      if (d === "address" && typeof u == "string" && !br(u))
        throw new mr({ address: u });
      const p = d.match(UA);
      if (p) {
        const [y, w] = p;
        if (w && Te(u) !== Number.parseInt(w, 10))
          throw new YE({
            expectedSize: Number.parseInt(w, 10),
            givenSize: Te(u)
          });
      }
      const h = i[d];
      h && (ZS(d), o(h, u));
    }
  };
  if (i.EIP712Domain && t) {
    if (typeof t != "object")
      throw new VS({ domain: t });
    o(i.EIP712Domain, t);
  }
  if (r !== "EIP712Domain")
    if (i[r])
      o(i[r], n);
    else
      throw new qS({ primaryType: r, types: i });
}
function kg({ domain: e }) {
  return [
    typeof e?.name == "string" && { name: "name", type: "string" },
    e?.version && { name: "version", type: "string" },
    (typeof e?.chainId == "number" || typeof e?.chainId == "bigint") && {
      name: "chainId",
      type: "uint256"
    },
    e?.verifyingContract && {
      name: "verifyingContract",
      type: "address"
    },
    e?.salt && { name: "salt", type: "bytes32" }
  ].filter(Boolean);
}
function ZS(e) {
  if (e === "address" || e === "bool" || e === "string" || e.startsWith("bytes") || e.startsWith("uint") || e.startsWith("int"))
    throw new WS({ type: e });
}
function YS(e) {
  const { domain: t = {}, message: n, primaryType: r } = e, i = {
    EIP712Domain: kg({ domain: t }),
    ...e.types
  };
  GS({
    domain: t,
    message: n,
    primaryType: r,
    types: i
  });
  const o = ["0x1901"];
  return t && o.push(XS({
    domain: t,
    types: i
  })), r !== "EIP712Domain" && o.push(Eg({
    data: n,
    primaryType: r,
    types: i
  })), Nt(HA(o));
}
function XS({ domain: e, types: t }) {
  return Eg({
    data: e,
    primaryType: "EIP712Domain",
    types: t
  });
}
function Eg({ data: e, primaryType: t, types: n }) {
  const r = Ag({
    data: e,
    primaryType: t,
    types: n
  });
  return Nt(r);
}
function Ag({ data: e, primaryType: t, types: n }) {
  const r = [{ type: "bytes32" }], i = [JS({ primaryType: t, types: n })];
  for (const o of n[t]) {
    const [s, a] = _g({
      types: n,
      name: o.name,
      type: o.type,
      value: e[o.name]
    });
    r.push(s), i.push(a);
  }
  return md(r, i);
}
function JS({ primaryType: e, types: t }) {
  const n = Fi(QS({ primaryType: e, types: t }));
  return Nt(n);
}
function QS({ primaryType: e, types: t }) {
  let n = "";
  const r = Sg({ primaryType: e, types: t });
  r.delete(e);
  const i = [e, ...Array.from(r).sort()];
  for (const o of i)
    n += `${o}(${t[o].map(({ name: s, type: a }) => `${a} ${s}`).join(",")})`;
  return n;
}
function Sg({ primaryType: e, types: t }, n = /* @__PURE__ */ new Set()) {
  const i = e.match(/^\w*/u)?.[0];
  if (n.has(i) || t[i] === void 0)
    return n;
  n.add(i);
  for (const o of t[i])
    Sg({ primaryType: o.type, types: t }, n);
  return n;
}
function _g({ types: e, name: t, type: n, value: r }) {
  if (e[n] !== void 0)
    return [
      { type: "bytes32" },
      Nt(Ag({ data: r, primaryType: n, types: e }))
    ];
  if (n === "bytes")
    return [{ type: "bytes32" }, Nt(r)];
  if (n === "string")
    return [{ type: "bytes32" }, Nt(Fi(r))];
  if (n.lastIndexOf("]") === n.length - 1) {
    const i = n.slice(0, n.lastIndexOf("[")), o = r.map((s) => _g({
      name: t,
      type: i,
      types: e,
      value: s
    }));
    return [
      { type: "bytes32" },
      Nt(md(o.map(([s]) => s), o.map(([, s]) => s)))
    ];
  }
  return [{ type: n }, r];
}
function e_(e) {
  const t = ug(e, 0, 1);
  if (t === "0x04")
    return "eip7702";
  if (t === "0x03")
    return "eip4844";
  if (t === "0x02")
    return "eip1559";
  if (t === "0x01")
    return "eip2930";
  if (t !== "0x" && pd(t) >= 192)
    return "legacy";
  throw new pS({ serializedType: t });
}
const kf = "bitcoin-taproot-keypath-v1", Ef = "bip341-sighash-default-keypath", Ig = ["bitcoin", "testnet", "signet", "regtest"], ri = 21000000n * 100000000n, Tg = 137, Bg = /^[0-9a-f]+$/, t_ = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", n_ = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", r_ = 734539939, i_ = 1;
function oe(e) {
  throw new S("invalid_payload", e);
}
function Af(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && oe(`${t} must be an object`), e;
}
function Sf(e, t, n) {
  const r = Object.keys(e).filter((o) => !t.includes(o));
  r.length > 0 && oe(`${n} carries unsupported fields: ${r.sort().join(", ")}`);
  const i = t.filter((o) => !(o in e));
  i.length > 0 && oe(`${n} is missing required fields: ${i.join(", ")}`);
}
function Yo(e, t, n) {
  return (typeof e != "string" || n !== void 0 && e.length !== n || e.length === 0 || !Bg.test(e)) && oe(`${t} must be lowercase hexadecimal${n === void 0 ? "" : ` of length ${n}`}`), e;
}
function o_(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < n || e > r) && oe(`${t} must be an integer in ${n}..${r}`), e;
}
function we(...e) {
  const t = new Uint8Array(e.reduce((r, i) => r + i.length, 0));
  let n = 0;
  for (const r of e)
    t.set(r, n), n += r.length;
  return t;
}
function $r(e, t, n, r) {
  return t + n > e.length && oe(`transaction is truncated while reading ${r}`), [e.slice(t, t + n), t + n];
}
function Ho(e, t, n) {
  t >= e.length && oe(`transaction is truncated before ${n}`);
  const r = e[t];
  return r >= 253 && oe(`${n} must use a single-byte CompactSize`), [r, t + 1];
}
function nc(e) {
  return ((e[0] ?? 0) | (e[1] ?? 0) << 8 | (e[2] ?? 0) << 16 | (e[3] ?? 0) << 24) >>> 0;
}
function s_(e) {
  let t = 0n;
  for (let n = 0; n < 8; n += 1) t |= BigInt(e[n] ?? 0) << BigInt(n * 8);
  return t;
}
function Fe(e) {
  return new Uint8Array([e & 255, e >>> 8 & 255, e >>> 16 & 255, e >>> 24 & 255]);
}
function js(e) {
  const t = new Uint8Array(8);
  let n = e;
  for (let r = 0; r < 8; r += 1)
    t[r] = Number(n & 0xffn), n >>= 8n;
  return t;
}
function Pg(e) {
  if (e.length === 25 && e[0] === 118 && e[1] === 169 && e[2] === 20 && e[23] === 136 && e[24] === 172) return "p2pkh";
  if (e.length === 23 && e[0] === 169 && e[1] === 20 && e[22] === 135) return "p2sh";
  if (e.length === 22 && e[0] === 0 && e[1] === 20) return "p2wpkh";
  if (e.length === 34 && e[0] === 0 && e[1] === 32) return "p2wsh";
  if (e.length === 34 && e[0] === 81 && e[1] === 32) return "p2tr";
  oe("transaction output uses an unsupported script template");
}
function $g(e) {
  (e.length === 0 || e.length % 2 || e.length > Tg * 2 || !Bg.test(e)) && oe("unsignedTransaction must be lowercase hex, without 0x or whitespace, and at most 137 bytes");
  const t = Uint8Array.from(e.match(/../g), (H) => Number.parseInt(H, 16));
  (t.length < 4 || t[0] !== 2 || t[1] !== 0 || t[2] !== 0 || t[3] !== 0) && oe("transaction version must be exactly 2");
  let n = 4;
  const [r, i] = Ho(t, n, "input count");
  n = i, r !== 1 && oe("transaction must contain exactly one input");
  const [o, s] = $r(t, n, 32, "outpoint hash");
  n = s, o.every((H) => H === 0) && oe("outpoint hash must not be null");
  const [a, c] = $r(t, n, 4, "outpoint index");
  n = c;
  const l = nc(a), [d, u] = Ho(t, n, "scriptSig length");
  n = u, d !== 0 && oe("scriptSig must be empty");
  const [f, p] = $r(t, n, 4, "sequence");
  n = p;
  const h = nc(f);
  h !== 4294967293 && h !== 4294967294 && h !== 4294967295 && oe("sequence must be 0xfffffffd, 0xfffffffe, or 0xffffffff");
  const [y, w] = Ho(t, n, "output count");
  n = w, y !== 1 && y !== 2 && oe("transaction must contain one or two outputs");
  const m = [], g = { p2pkh: 546n, p2sh: 540n, p2wpkh: 294n, p2wsh: 330n, p2tr: 330n };
  for (let H = 0; H < y; H += 1) {
    const [R, T] = $r(t, n, 8, `output ${H} amount`);
    n = T;
    const N = s_(R);
    (N < 1n || N > ri) && oe(`output ${H} amount is outside the Bitcoin money range`);
    const [z, x] = Ho(t, n, `output ${H} script length`);
    n = x;
    const [k, v] = $r(t, n, z, `output ${H} script`);
    n = v;
    const b = Pg(k);
    z !== { p2pkh: 25, p2sh: 23, p2wpkh: 22, p2wsh: 34, p2tr: 34 }[b] && oe(`output ${H} script length is not canonical for ${b}`), N < g[b] && oe(`output ${H} is below the V1 ${b} dust floor`), m.push({ amountSats: N, scriptPubKey: k, kind: b });
  }
  const [E, O] = $r(t, n, 4, "locktime");
  n = O;
  const B = nc(E);
  B !== 0 && oe("locktime must be exactly zero"), n !== t.length && oe("transaction has trailing bytes");
  const L = m.reduce((H, R) => H + R.amountSats, 0n);
  return (L < 1n || L > ri) && oe("output total is outside the Bitcoin money range"), { raw: t, prevoutHashLe: o, prevoutIndex: l, sequence: h, outputs: m, locktime: B };
}
function a_(e, t) {
  const n = fe(new TextEncoder().encode(e));
  return fe(we(n, n, t));
}
function c_(e, t, n) {
  const r = we(e.prevoutHashLe, Fe(e.prevoutIndex)), i = we(new Uint8Array([n.length]), n), o = e.outputs.map((a) => we(js(a.amountSats), new Uint8Array([a.scriptPubKey.length]), a.scriptPubKey)), s = we(
    new Uint8Array([0, 0]),
    Fe(2),
    Fe(e.locktime),
    fe(r),
    fe(js(t)),
    fe(i),
    fe(Fe(e.sequence)),
    fe(we(...o)),
    new Uint8Array([0]),
    Fe(0)
  );
  return a_("TapSighash", s);
}
function l_(e) {
  return BigInt(`0x${Y(e)}`);
}
function qc(e) {
  return bl(fe(e));
}
function _f(e, t) {
  const n = we(new Uint8Array([e]), t), r = fe(fe(n)).slice(0, 4), i = we(n, r);
  let o = l_(i), s = "";
  for (; o > 0n; ) {
    const a = Number(o % 58n);
    s = t_[a] + s, o /= 58n;
  }
  for (const a of i) {
    if (a !== 0) break;
    s = `1${s}`;
  }
  return s;
}
function d_(e, t, n) {
  let r = 0, i = 0;
  const o = [], s = (1 << n) - 1;
  for (const a of e)
    for (r = r << t | a, i += t; i >= n; )
      i -= n, o.push(r >> i & s);
  return i > 0 && o.push(r << n - i & s), o;
}
function u_(e) {
  const t = [996825010, 642813549, 513874426, 1027748829, 705979059];
  let n = 1;
  for (const r of e) {
    const i = n >>> 25;
    n = (n & 33554431) << 5 ^ r;
    for (let o = 0; o < 5; o += 1) i >>> o & 1 && (n ^= t[o]);
  }
  return n >>> 0;
}
function rc(e, t, n) {
  const r = e === "bitcoin" ? "bc" : e === "regtest" ? "bcrt" : "tb", i = [t, ...d_(n, 8, 5)], o = [...r].map((l) => l.charCodeAt(0) >> 5).concat([0], [...r].map((l) => l.charCodeAt(0) & 31)), s = t === 0 ? i_ : r_, a = u_(o.concat(i, [0, 0, 0, 0, 0, 0])) ^ s, c = Array.from({ length: 6 }, (l, d) => a >>> 5 * (5 - d) & 31);
  return `${r}1${i.concat(c).map((l) => n_[l]).join("")}`;
}
function Wi(e, t) {
  const n = Pg(t), r = e === "bitcoin";
  return n === "p2pkh" ? _f(r ? 0 : 111, t.slice(3, 23)) : n === "p2sh" ? _f(r ? 5 : 196, t.slice(2, 22)) : n === "p2wpkh" || n === "p2wsh" ? rc(e, 0, t.slice(2)) : rc(e, 1, t.slice(2));
}
function f_(e) {
  const t = qc(e), n = we(new Uint8Array([0, 20]), t);
  return [
    we(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    n,
    we(new Uint8Array([169, 20]), qc(n), new Uint8Array([135]))
  ];
}
function jr(e, t) {
  return e.length === t.length && e.every((n, r) => n === t[r]);
}
function No(e) {
  const t = e / 100000000n, n = e % 100000000n;
  return n === 0n ? `${t}.00000000` : `${t}.${n.toString().padStart(8, "0")}`;
}
function Og(e, t) {
  const n = e / BigInt(t), r = e % BigInt(t);
  if (r === 0n) return `${n.toString()} sat/vB`;
  const i = (r * 10000n / BigInt(t)).toString().padStart(4, "0").replace(/0+$/, "");
  return `${n.toString()}.${i} sat/vB`;
}
function Cg(e) {
  return Y(fe(fe(e.raw)).slice().reverse());
}
function p_(e, t) {
  const n = t.transaction, r = Z("bitcoin.network", { network: e.network }), i = [
    Z("bitcoin.title"),
    ...t.highFeeWarning ? [Z("bitcoin.highFeeWarning"), ""] : [],
    r,
    Z("bitcoin.networkWarning"),
    Z("bitcoin.input", { txid: Y(n.prevoutHashLe.slice().reverse()), vout: n.prevoutIndex }),
    Z("bitcoin.inputAmount", { sats: e.prevout.amountSats, btc: No(BigInt(e.prevout.amountSats)) }),
    Z("bitcoin.outputs")
  ];
  return n.outputs.forEach((o, s) => {
    const a = t.sameKeyOutputIndexes.includes(s);
    i.push(Z("bitcoin.output", {
      index: s + 1,
      address: Wi(e.network, o.scriptPubKey),
      sats: o.amountSats.toString(),
      btc: No(o.amountSats),
      role: Z(a ? "bitcoin.sameKeyReturn" : "bitcoin.recipient")
    }));
  }), i.push(
    Z("bitcoin.fee", { sats: t.feeSats.toString(), btc: No(t.feeSats), rate: Og(t.feeSats, t.signedVsize) }),
    Z("bitcoin.vsize", { vsize: t.signedVsize }),
    Z(n.sequence === 4294967293 ? "bitcoin.rbfSignals" : "bitcoin.rbfDoesNotSignal"),
    Z("bitcoin.netLeaving", { sats: t.netLeavingSats.toString(), btc: No(t.netLeavingSats) }),
    Z("bitcoin.unsignedTxid", { txid: Cg(n) }),
    Z("bitcoin.outputKey", { key: Y(t.outputKeyXOnly) })
  ), i.join(`
`);
}
function h_(e, t) {
  const n = Af(e, "signingContext");
  Sf(n, ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"], "bitcoin signingContext"), n.kind !== kf && oe("unsupported Bitcoin signing_context kind"), (typeof n.network != "string" || !Ig.includes(n.network)) && oe("bitcoin signing_context network is invalid");
  const r = Yo(n.unsignedTransaction, "unsignedTransaction");
  r.length > Tg * 2 && oe("unsignedTransaction exceeds the 137-byte V1 limit");
  const i = Af(n.prevout, "signingContext.prevout");
  Sf(i, ["amountSats", "scriptPubKey"], "signingContext.prevout");
  const o = o_(i.amountSats, "prevout.amountSats", 1, Number(ri)), s = Yo(i.scriptPubKey, "prevout.scriptPubKey", 68);
  s.startsWith("5120") || oe("prevout.scriptPubKey must be a lowercase P2TR output key script"), n.digestAlgorithm !== Ef && oe("unsupported Bitcoin digest algorithm");
  const a = Yo(n.digest, "signingContext.digest", 64);
  return a !== t && oe("Bitcoin signing_context digest must match the sign request digest exactly"), {
    kind: kf,
    network: n.network,
    unsignedTransaction: r,
    prevout: { amountSats: o, scriptPubKey: s },
    digestAlgorithm: Ef,
    digest: a
  };
}
function Rg(e, t, n) {
  const r = h_(e, t), i = $g(r.unsignedTransaction), o = Uint8Array.from(r.prevout.scriptPubKey.match(/../g), (m) => Number.parseInt(m, 16)), s = o.slice(2);
  let a;
  if (n !== void 0) {
    const m = Yo(n, "signing public key", 66);
    a = Uint8Array.from(m.match(/../g), (E) => Number.parseInt(E, 16)), a[0] !== 2 && a[0] !== 3 && oe("signing public key must be compressed secp256k1");
    const g = Yw(m);
    jr(s, g) || oe("prevout.scriptPubKey does not bind to the signing key's BIP86 output key");
  }
  if (a)
    for (const m of i.outputs)
      f_(a).some((g) => jr(g, m.scriptPubKey)) && oe("transaction sends to a same-key legacy or SegWit-v0 address this workflow cannot spend");
  const c = i.outputs.flatMap((m, g) => jr(m.scriptPubKey, o) ? [g] : []);
  c.length > 1 && oe("transaction may contain at most one same-key P2TR return output");
  const l = i.outputs.reduce((m, g) => m + g.amountSats, 0n), d = BigInt(r.prevout.amountSats) - l;
  d <= 0n && oe("transaction fee must be positive");
  const u = i.raw.length * 4 + 68, f = Math.ceil(u / 4);
  d > 10000n * BigInt(f) && oe("transaction fee rate exceeds the 10,000 sat/vB V1 safety ceiling");
  const p = Y(c_(i, BigInt(r.prevout.amountSats), o));
  p !== r.digest && oe("Bitcoin signing_context digest does not match the independently computed BIP341 digest");
  const h = c.reduce((m, g) => m + i.outputs[g].amountSats, 0n), y = d > 100n * BigInt(f) || d * 100n > BigInt(r.prevout.amountSats) * 2n, w = BigInt(r.prevout.amountSats) - h;
  return {
    digest: p,
    display: p_(r, {
      transaction: i,
      outputKeyXOnly: s,
      feeSats: d,
      signedVsize: f,
      sameKeyOutputIndexes: c,
      highFeeWarning: y,
      netLeavingSats: w
    }),
    facts: {
      network: r.network,
      spendingAddress: Wi(r.network, o),
      inputTxid: Y(i.prevoutHashLe.slice().reverse()),
      inputVout: i.prevoutIndex,
      inputAmountSats: BigInt(r.prevout.amountSats),
      outputs: i.outputs.map((m, g) => ({
        address: Wi(r.network, m.scriptPubKey),
        amountSats: m.amountSats,
        sameKey: c.includes(g)
      })),
      feeSats: d,
      feeRate: Og(d, f),
      signedVsize: f,
      netLeavingSats: w,
      highFeeWarning: y,
      sequence: i.sequence,
      signalsRbf: i.sequence === 4294967293,
      locktime: i.locktime,
      unsignedTxid: Cg(i),
      ...n !== void 0 ? { internalKeyXOnly: n.slice(2).toLowerCase() } : {},
      outputKeyXOnly: Y(s),
      unsignedTransaction: r.unsignedTransaction,
      prevoutScriptPubKey: r.prevout.scriptPubKey
    },
    transaction: i,
    outputKeyXOnly: s
  };
}
const If = `avault-agent-operation:v1
`;
function Or(e) {
  if (typeof e != "object" || e === null || Array.isArray(e)) throw new Error("signing context is malformed");
  return e;
}
function Tf(e) {
  return e.startsWith("0x") ? e.toLowerCase() : `0x${e.toLowerCase()}`;
}
function ic(e, t) {
  const n = Tf(e), r = Tf(t);
  if (n !== r)
    throw new Error("signing digest does not match verified context");
  return r.slice(2);
}
function Xo(e) {
  return typeof e == "bigint" ? e.toString() : typeof e == "string" || typeof e == "number" || typeof e == "boolean" ? String(e) : e == null ? "" : Vr(e);
}
function Vr(e) {
  if (typeof e == "bigint") return JSON.stringify(e.toString());
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(Vr).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${Vr(t[n])}`).join(",")}}`;
}
const w_ = FE([
  "function approve(address spender,uint256 amount)",
  // A common extension, not an EIP-20 method: the amount is added to the current allowance.
  "function increaseAllowance(address spender,uint256 addedValue)",
  "function transfer(address to,uint256 amount)",
  "function transferFrom(address from,address to,uint256 amount)",
  "function permit(address owner,address spender,uint256 value,uint256 deadline,uint8 v,bytes32 r,bytes32 s)",
  "function setApprovalForAll(address operator,bool approved)",
  "function safeTransferFrom(address from,address to,uint256 tokenId)",
  "function safeTransferFrom(address from,address to,uint256 tokenId,bytes data)"
]), y_ = {
  approve: "ERC-20/ERC-721 approve",
  increaseAllowance: "ERC-20 increaseAllowance (extension)",
  transfer: "ERC-20 transfer",
  transferFrom: "ERC-20/ERC-721 transferFrom",
  permit: "ERC-20 permit",
  setApprovalForAll: "ERC-721 setApprovalForAll",
  safeTransferFrom: "ERC-721 safeTransferFrom",
  safeTransferFromWithData: "ERC-721 safeTransferFrom"
}, g_ = new Map(
  w_.map((e) => {
    const t = e.name === "safeTransferFrom" && e.inputs.length === 4 ? "safeTransferFromWithData" : e.name;
    return [WA(e), { call: t, item: e }];
  })
);
function m_(e) {
  return `${e.name}(${e.inputs.map((t) => t.type).join(",")})`;
}
function b_(e) {
  if (e == null || e === "" || e === "0x") return "0x";
  if (typeof e != "string" || !/^0x[0-9a-fA-F]*$/.test(e) || e.length % 2 !== 0)
    throw new Error("EVM transaction calldata is malformed");
  return e.toLowerCase();
}
const v_ = /* @__PURE__ */ new Set([
  "chainId",
  "type",
  "to",
  "value",
  "nonce",
  "gas",
  "gasPrice",
  "maxFeePerGas",
  "maxPriorityFeePerGas",
  "data"
]), x_ = /* @__PURE__ */ new Set(["domain", "types", "primaryType", "message"]);
function oc(e, t, n) {
  const r = Object.keys(e).filter((i) => !t.has(i));
  if (r.length > 0)
    throw new Error(`${n} carries unsupported field: ${r.sort().join(", ")}`);
}
function Lg(e) {
  if (e.type !== void 0 && e.type !== "legacy" && e.type !== "eip1559")
    throw new Error("unsupported EVM transaction type");
  const t = e.maxFeePerGas !== void 0 || e.maxPriorityFeePerGas !== void 0;
  if (e.type === "legacy" && t)
    throw new Error("EVM legacy transaction cannot carry maxFeePerGas or maxPriorityFeePerGas");
  if (e.type === "eip1559" || t) {
    if (e.gasPrice !== void 0) throw new Error("EVM EIP-1559 transaction cannot carry gasPrice");
    return "eip1559";
  }
  return "legacy";
}
function k_(e, t) {
  if (t.chainId === void 0 || t.chainId === null || t.chainId === "")
    throw new Error("EVM transaction chain id is required");
  if (String(t.chainId) !== String(e.chainId))
    throw new Error("EVM transaction chain id mismatch");
}
function E_(e) {
  const t = { ...e };
  for (const n of ["chainId", "nonce", "value", "gas", "gasPrice", "maxFeePerGas", "maxPriorityFeePerGas"]) {
    const r = e[n];
    if (r === void 0) continue;
    if (!(typeof r == "number" && Number.isSafeInteger(r) && r >= 0 || typeof r == "string" && /^(?:[0-9]+|0x[0-9a-fA-F]+)$/.test(r)))
      throw new Error(`EVM transaction ${n} must be an unsigned integer or integer string`);
    const i = BigInt(r);
    if (i >= 1n << 256n) throw new Error(`EVM transaction ${n} is out of range`);
    t[n] = i;
  }
  return t;
}
function A_(e) {
  if (e.length < 10) return null;
  const t = g_.get(e.slice(0, 10));
  if (!t) return null;
  let n;
  try {
    if (n = eS(t.item.inputs, `0x${e.slice(10)}`), md(t.item.inputs, n).toLowerCase() !== `0x${e.slice(10)}`) return null;
  } catch {
    return null;
  }
  return {
    call: t.call,
    signature: m_(t.item),
    arguments: t.item.inputs.map((r, i) => ({
      name: r.name ?? `arg${i}`,
      type: r.type,
      value: Xo(n[i])
    }))
  };
}
function S_(e, t, n) {
  const r = Lg(e), i = b_(e.data), o = (c) => (t[c] === void 0 ? 0n : t[c]).toString(), s = e.to === void 0 || e.to === null || e.to === "" ? null : String(e.to), a = s === null ? null : A_(i);
  return {
    chainId: o("chainId"),
    type: r,
    to: s,
    value: o("value"),
    nonce: o("nonce"),
    gas: o("gas"),
    ...r === "legacy" ? { gasPrice: o("gasPrice") } : { maxFeePerGas: o("maxFeePerGas"), maxPriorityFeePerGas: o("maxPriorityFeePerGas") },
    selector: i === "0x" ? null : i.slice(0, 10),
    unsignedTransactionHex: n,
    calldata: i,
    calldataBytes: (i.length - 2) / 2,
    decoded: a,
    blindSigning: i !== "0x" && a === null
  };
}
function __(e) {
  const t = [Z("evm.title", { chainId: e.chainId })];
  if (e.blindSigning && t.push(Z("sign.blindNotice")), t.push(
    Z("evm.type", { type: e.type }),
    e.to === null ? Z("evm.contractCreation") : Z("evm.to", { to: e.to }),
    Z("evm.value", { value: e.value }),
    Z("evm.nonce", { value: e.nonce }),
    Z("evm.gas", { value: e.gas })
  ), e.gasPrice !== void 0 && t.push(Z("evm.gasPrice", { value: e.gasPrice })), e.maxFeePerGas !== void 0 && t.push(Z("evm.maxFeePerGas", { value: e.maxFeePerGas })), e.maxPriorityFeePerGas !== void 0 && t.push(Z("evm.maxPriorityFeePerGas", { value: e.maxPriorityFeePerGas })), e.decoded) {
    t.push(Z("evm.call", { call: `${y_[e.decoded.call]} ${e.decoded.signature}` }));
    for (const n of e.decoded.arguments) t.push(`  ${n.name} (${n.type}): ${n.value}`);
  }
  return t.push(
    e.selector === null ? Z("evm.selectorNone") : Z("evm.selector", { selector: e.selector }),
    e.calldata === "0x" ? Z("evm.calldataNone") : Z("evm.calldata", { bytes: e.calldataBytes, calldata: e.calldata })
  ), t.join(`
`);
}
function I_(e) {
  gr(e);
  const t = Or(e), n = {
    "evm-transaction": ["kind", "chainId", "unsignedTransaction", "digestAlgorithm", "digest"],
    "eip-712-typed-data": ["kind", "typedData", "digestAlgorithm", "digest"],
    "avault-agent-operation": ["kind", "canonicalPreimage", "digestAlgorithm", "digest"],
    "bitcoin-taproot-keypath-v1": ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"]
  }, r = Object.hasOwn(n, e.kind) ? n[e.kind] : void 0;
  if (!r) throw new Error("unsupported signing context");
  if (oc(t, new Set(r), "signing context"), typeof e.digest != "string" || !/^(?:0x)?[0-9a-fA-F]{64}$/.test(e.digest))
    throw new Error("signing context digest must be 32 bytes");
  switch (e.kind) {
    case "evm-transaction": {
      if (e.digestAlgorithm !== "keccak256") throw new Error("unsupported EVM digest algorithm");
      const i = Or(e.unsignedTransaction);
      oc(i, v_, "EVM transaction"), k_(e, i), Lg(i);
      const o = E_(i), s = US(o), a = ic(e.digest, Nt(s)), c = S_(i, o, s);
      if (e_(s) !== c.type) throw new Error("EVM transaction type does not match its serialization");
      return {
        digest: a,
        challenge: ft(a),
        display: __(c),
        evm: c
      };
    }
    case "eip-712-typed-data": {
      if (e.digestAlgorithm !== "eip712") throw new Error("unsupported EIP-712 digest algorithm");
      const i = Or(e.typedData);
      oc(i, x_, "EIP-712 typed data");
      const o = Or(i.domain);
      if (o.chainId === void 0 || o.verifyingContract === void 0)
        throw new Error("EIP-712 domain must include chainId and verifyingContract");
      const s = ic(e.digest, YS(i));
      return {
        digest: s,
        challenge: ft(s),
        display: [
          "EIP-712 typed data",
          `domain.chainId: ${Xo(o.chainId)}`,
          `domain.verifyingContract: ${Xo(o.verifyingContract)}`,
          `domain: ${Vr(o)}`,
          `types: ${Vr(Or(i.types))}`,
          `primaryType: ${Xo(i.primaryType)}`,
          `message: ${Vr(Or(i.message))}`
        ].join(`
`),
        typedData: i
      };
    }
    case "avault-agent-operation": {
      if (e.digestAlgorithm !== "avault-operation-hash-v1") throw new Error("unsupported avault digest algorithm");
      if (typeof e.canonicalPreimage != "string" || !e.canonicalPreimage.startsWith(If) || e.canonicalPreimage.slice(If.length).trim().length === 0)
        throw new Error("canonical preimage must start with avault-agent-operation:v1\\n followed by operation text; recreate the request");
      const i = ic(e.digest, t2(fe(new TextEncoder().encode(e.canonicalPreimage))));
      return {
        digest: i,
        challenge: ft(i),
        display: ["Avault agent operation", e.canonicalPreimage].join(`
`)
      };
    }
    case "bitcoin-taproot-keypath-v1": {
      const i = Rg(e, e.digest);
      return {
        digest: i.digest,
        challenge: ft(i.digest),
        display: i.display
      };
    }
    default:
      throw new Error("unsupported signing context");
  }
}
function Jo(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) return;
  const t = e.messageHex;
  if (typeof t == "string")
    try {
      Ih(t);
    } catch {
      throw new S("invalid_payload", "signing messageHex exceeds the 1 MiB decoded limit");
    }
}
function Aa(e) {
  if (Jo(e), gr(e), !e || typeof e != "object" || Array.isArray(e)) throw new S("invalid_payload", "Solana signing context must be an object");
  const t = e;
  if (t.kind !== "solana-transaction-v1" || Object.keys(t).some((n) => n !== "kind" && n !== "messageHex") || typeof t.messageHex != "string" || t.messageHex.length === 0 || t.messageHex.length % 2 !== 0 || !/^[0-9a-f]+$/.test(t.messageHex))
    throw new S("invalid_payload", "Solana context requires only kind and nonempty lowercase even messageHex; no digest alias");
  return { kind: "solana-transaction-v1", messageHex: t.messageHex };
}
function T_(e, t, n) {
  if (n.kind !== "keypair" || !n.publicKey) throw new Error("protected signing requires a keypair protected record");
  const r = ci(n.curve);
  if (e === Ni || t.kind === "solana-transaction-v1" || r === "ed25519") {
    if (e !== Ni || t.kind !== "solana-transaction-v1" || r !== "ed25519")
      throw new S("invalid_payload", "Ed25519 signing requires an Ed25519 record, ed25519 scheme and Solana context together");
    Aa(t);
  }
}
const ro = 1048576, B_ = ["bitcoin-p2pkh-v1", "bitcoin-p2wpkh-v1"];
function qe(e, t, n, r) {
  if (typeof e != "string" || e.length === 0 || e.length > t * 2 || e.length % 2 || r !== void 0 && e.length !== r * 2) throw new S("invalid_payload", `${n} has an invalid hexadecimal size`);
  for (let i = 0; i < e.length; i++) {
    const o = e.charCodeAt(i);
    if (!(o >= 48 && o <= 57) && !(o >= 97 && o <= 102)) throw new S("invalid_payload", `${n} must be lowercase hexadecimal`);
  }
  return e;
}
const Bf = 524288, P_ = 4718592, $_ = 2162688;
function ke(e) {
  throw new S("invalid_payload", `Bitcoin resource limit: ${e}`);
}
function de(e, t) {
  if (!(!e || typeof e != "object"))
    return Object.getOwnPropertyDescriptor(e, t)?.value;
}
function Vs(e, t) {
  return !!e && typeof e == "object" && Object.hasOwn(e, t);
}
function O_(e) {
  return B_.includes(de(e, "kind")) || Vs(de(e, "prevout"), "parentTransaction");
}
function Hg(e, t) {
  if (!e || typeof e != "object") return;
  const n = de(e, "prevout");
  Vs(n, "parentTransaction") && (qe(de(n, "parentTransaction"), ro, "parentTransaction"), t.set(n, "parentTransaction"));
  const r = de(e, "unsignedTransaction");
  r !== void 0 && qe(r, 137, "unsignedTransaction");
  const i = de(e, "digest");
  i !== void 0 && qe(i, 32, "digest", 32);
  const o = de(n, "txid");
  o !== void 0 && qe(o, 32, "parent txid", 32);
  const s = de(n, "scriptPubKey");
  s !== void 0 && qe(s, 25, "prevout script");
}
function Sd(e, t, n, r = 2) {
  let i = 0, o = 0, s = 0, a = 0, c = 0;
  const l = /* @__PURE__ */ new Set();
  function d(p, h = !1) {
    i += p, h || (o += p), (i > n || o > Bf) && ke("canonical byte budget exceeded");
  }
  function u(p, h = !1) {
    p.length > (h ? ro * 2 : Bf) && ke("string size exceeded"), d(2);
    for (let y = 0; y < p.length; y++) {
      const w = p.charCodeAt(y);
      let m;
      if (w === 34 || w === 92 || w === 8 || w === 9 || w === 10 || w === 12 || w === 13) m = 2;
      else if (w < 32) m = 6;
      else if (w < 128) m = 1;
      else if (w < 2048) m = 2;
      else if (w >= 55296 && w <= 56319) {
        const g = p.charCodeAt(++y);
        g >= 56320 && g <= 57343 || ke("unpaired Unicode surrogate"), m = 4;
      } else
        w >= 56320 && w <= 57343 && ke("unpaired Unicode surrogate"), m = 3;
      d(m, h);
    }
  }
  const f = [{ value: e, depth: 0 }];
  for (; f.length; ) {
    const p = f.pop();
    if ("exit" in p) {
      l.delete(p.exit);
      continue;
    }
    (++s > 4096 || p.depth > 16) && ke("node/depth budget exceeded");
    const h = p.value;
    if (h === null) {
      d(4);
      continue;
    }
    if (typeof h == "boolean") {
      d(h ? 4 : 5);
      continue;
    }
    if (typeof h == "number") {
      Number.isSafeInteger(h) || ke("numbers must be safe integers"), d(String(h).length);
      continue;
    }
    if (typeof h == "string") {
      p.proof && (++a > r || (c += h.length) > 4194304) && ke("proof-copy budget exceeded"), u(h, p.proof);
      continue;
    }
    (!h || typeof h != "object") && ke("only JSON values are permitted"), l.has(h) && ke("cyclic structure");
    const y = Array.isArray(h);
    !y && Object.getPrototypeOf(h) !== Object.prototype && Object.getPrototypeOf(h) !== null && ke("only plain JSON objects are permitted"), y && h.length > 2048 && ke("array size/shape exceeded"), l.add(h), f.push({ exit: h });
    const w = Reflect.ownKeys(h);
    if (y) {
      w.length !== h.length + 1 && ke("array size/shape exceeded"), d(2 + Math.max(0, h.length - 1));
      for (let m = h.length - 1; m >= 0; m--) {
        const g = Object.getOwnPropertyDescriptor(h, String(m));
        (!g || !("value" in g) || !g.enumerable) && ke("array accessors/holes are not JSON"), f.push({ value: g.value, depth: p.depth + 1 });
      }
    } else {
      w.length > 128 && ke("object field budget exceeded");
      const m = [];
      for (const g of w) {
        typeof g != "string" && ke("symbol fields are not JSON");
        const E = Object.getOwnPropertyDescriptor(h, g);
        (!("value" in E) || !E.enumerable) && ke("accessor/nonenumerable fields are not JSON"), m.push([g, E.value]);
      }
      d(2 + Math.max(0, m.length - 1));
      for (const [g, E] of m) {
        u(g), d(1), g === "parentTransaction" && t.get(h) !== g && ke("additional embedded proof copy");
        const O = t.get(h) === g;
        O && typeof E != "string" && ke("proof must be a string"), f.push({ value: E, depth: p.depth + 1, proof: O });
      }
    }
  }
}
function Ng(e) {
  const t = /* @__PURE__ */ new Map();
  Hg(e, t), Sd(e, t, de(e, "kind") === "bitcoin-p2wpkh-v1" ? 4096 : $_);
}
function C_(e) {
  const t = de(de(e, "context"), "release"), n = de(e, "delivery"), r = de(de(n, "operation_context"), "release"), i = [de(e, "signingContext"), de(e, "signing_context"), de(t, "signingContext"), de(n, "signing_context"), de(r, "signingContext")];
  if (!i.some(O_)) return;
  Vs(e, "signingContext") && Vs(e, "signing_context") && ke("multiple direct context aliases");
  const o = /* @__PURE__ */ new Map();
  for (const a of i) Hg(a, o);
  const s = de(de(e, "material"), "envelope");
  if (s && typeof s == "object") {
    const a = Reflect.ownKeys(s);
    a.length > 128 && ke("material envelope field budget exceeded");
    for (const c of a) {
      const l = Object.getOwnPropertyDescriptor(s, c)?.value;
      typeof l == "string" && l.length > 262144 && ke("material envelope string exceeded");
    }
  }
  Sd(e, o, P_);
  for (const a of i) a !== void 0 && Ng(a);
}
const R_ = ["review.kind.bitcoinLegacyTransfer", "review.kind.bitcoinNativeTransfer"], L_ = 2621440;
function Ug(e) {
  const t = de(e, "review");
  if (!R_.includes(de(t, "kind"))) return;
  const n = de(t, "details"), r = /* @__PURE__ */ new Map();
  if (Array.isArray(n) && n.length <= 16)
    for (let i = 0; i < n.length; i++) {
      const o = de(de(n, String(i)), "fields");
      if (!(!Array.isArray(o) || o.length > 512))
        for (let s = 0; s < o.length; s++) {
          const a = de(o, String(s));
          de(a, "label") === "review.field.parentTransaction" && (qe(de(a, "value"), ro, "parentTransaction"), r.set(a, "value"));
        }
    }
  Sd(e, r, L_, 1);
}
function Wn(e) {
  if (!e || typeof e != "object") return !1;
  const t = e.kind;
  return t === "bitcoin-p2pkh-v1" || t === "bitcoin-p2wpkh-v1";
}
function ce(e) {
  throw new S("invalid_payload", e);
}
function Pf(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && ce(`${t} must be an object`), e;
}
function $f(e, t, n) {
  (Object.keys(e).length !== t.length || t.some((r) => !Object.hasOwn(e, r))) && ce(`${n} has unsupported or missing fields`);
}
function Of(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < t || e > n) && ce(`${r} is outside its integer range`), e;
}
function Ur(e) {
  return fe(fe(e));
}
function Wc(e) {
  return Y(Ur(e).reverse());
}
function _d(e) {
  qe(e, 33, "selected public key", 33), /^(02|03)/.test(e) || ce("selected public key must be compressed secp256k1");
  const t = We(e);
  try {
    pe.Point.fromBytes(t).assertValidity();
  } catch {
    ce("selected public key is not a secp256k1 point");
  }
  return t;
}
function Uo(e) {
  const t = qc(_d(e));
  return {
    p2pkh: we(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    p2wpkh: we(new Uint8Array([0, 20]), t),
    p2tr: we(new Uint8Array([81, 32]), Yw(e))
  };
}
function H_(e) {
  const t = qe(e, ro, "parentTransaction"), n = We(t);
  let r = 0;
  function i(f) {
    (!Number.isSafeInteger(f) || f < 0 || f > n.length - r) && ce("funding transaction is truncated");
    const p = n.subarray(r, r + f);
    return r += f, p;
  }
  function o(f) {
    const p = i(f);
    let h = 0n;
    for (let y = 0; y < f; y++) h |= BigInt(p[y]) << BigInt(y * 8);
    return h;
  }
  function s(f, p) {
    const h = i(1)[0], y = h < 253 ? BigInt(h) : o(h === 253 ? 2 : h === 254 ? 4 : 8);
    return (h === 253 && y < 253n || h === 254 && y < 65536n || h === 255 && y < 4294967296n) && ce(`funding ${p} has a nonminimal CompactSize`), (y > BigInt(Number.MAX_SAFE_INTEGER) || y > BigInt(f)) && ce(`funding ${p} exceeds its bound`), Number(y);
  }
  i(4);
  const a = s(128, "input count");
  a === 0 && ce("funding transaction must have 1..128 inputs, without witness serialization");
  for (let f = 0; f < a; f++)
    i(36), i(s(1e4, "input script length")), i(4);
  const c = s(128, "output count");
  c === 0 && ce("funding transaction must have 1..128 outputs");
  const l = [];
  let d = 0n;
  for (let f = 0; f < c; f++) {
    const p = o(8);
    d += p, (p > ri || d > ri) && ce("funding output amount/total exceeds the Bitcoin money range");
    const h = i(s(1e4, "output script length"));
    l.push({ amountSats: p, scriptPubKey: h });
  }
  i(4), r !== n.length && ce("funding transaction has trailing bytes or witnesses");
  const u = Ur(n);
  return { raw: n, outputs: l, hash: u, txid: Y(u.slice().reverse()) };
}
function N_(e, t) {
  Ng(e);
  const n = Pf(e, "Bitcoin signingContext"), r = Pf(n.prevout, "Bitcoin prevout");
  Object.hasOwn(r, "parentTransaction") && qe(r.parentTransaction, ro, "parentTransaction"), $f(n, ["kind", "addressType", "network", "unsignedTransaction", "prevout", "sighashType", "digestAlgorithm", "digest"], "Bitcoin signingContext");
  const i = n.kind === "bitcoin-p2pkh-v1";
  return (!i && n.kind !== "bitcoin-p2wpkh-v1" || n.addressType !== (i ? "p2pkh" : "p2wpkh") || n.digestAlgorithm !== (i ? "bitcoin-legacy-sighash-all" : "bitcoin-bip143-sighash-all") || n.sighashType !== 1) && ce("Bitcoin context kind/type/algorithm/SIGHASH_ALL mismatch"), Ig.includes(n.network) || ce("Bitcoin network is invalid"), qe(n.unsignedTransaction, 137, "unsignedTransaction"), qe(n.digest, 32, "digest", 32), n.digest !== t && ce("Bitcoin context digest differs from request digest"), $f(r, i ? ["parentTransaction", "txid", "vout", "amountSats", "scriptPubKey"] : ["amountSats", "scriptPubKey"], "Bitcoin prevout"), Of(r.amountSats, 1, Number(ri), "prevout amount"), qe(r.scriptPubKey, i ? 25 : 22, "prevout script", i ? 25 : 22), i && (qe(r.txid, 32, "parent txid", 32), Of(r.vout, 0, 4294967295, "prevout vout")), n;
}
function U_(e) {
  return we(...e.outputs.map((t) => we(js(t.amountSats), new Uint8Array([t.scriptPubKey.length]), t.scriptPubKey)));
}
function D_(e, t, n, r) {
  t !== "p2pkh" && t !== "p2wpkh" && ce("unsupported ECDSA Bitcoin type");
  const i = we(e.prevoutHashLe, Fe(e.prevoutIndex)), o = we(new Uint8Array([r.length]), r), s = U_(e), a = t === "p2pkh" ? we(Fe(2), new Uint8Array([1]), i, o, Fe(e.sequence), new Uint8Array([e.outputs.length]), s, Fe(e.locktime), Fe(1)) : we(Fe(2), Ur(i), Ur(Fe(e.sequence)), i, o, js(n), Fe(e.sequence), Ur(s), Fe(e.locktime), Fe(1));
  return Y(Ur(a));
}
function z_(e, t) {
  return e === "p2pkh" ? { min: t + 44, max: t + 107 } : { min: Math.ceil((4 * t + 47) / 4), max: Math.ceil((4 * t + 110) / 4) };
}
function Dg(e, t, n) {
  const r = 100n * e / BigInt(n), i = (100n * e + BigInt(t) - 1n) / BigInt(t), o = (s) => `${s / 100n}.${(s % 100n).toString().padStart(2, "0")}`;
  return { lo100: r, hi100: i, lower: o(r), upper: o(i) };
}
function zg(e, t, n) {
  return e <= 0n && ce("transaction fee must be positive"), e > 10000n * BigInt(n) && ce("transaction fee exceeds the conservative 10,000 sat/vB ceiling"), e > 100n * BigInt(n) || 100n * e > 2n * t;
}
function Mg(e, t, n, r) {
  const i = N_(e, t), o = $g(i.unsignedTransaction), s = Uo(n), a = s[i.addressType];
  let c;
  if (i.kind === "bitcoin-p2pkh-v1") {
    const g = i.prevout;
    c = H_(g.parentTransaction), (!jr(o.prevoutHashLe, c.hash) || g.txid !== c.txid || g.vout !== o.prevoutIndex || g.vout >= c.outputs.length) && ce("Legacy parent txid/outpoint/vout mismatch");
    const E = c.outputs[g.vout];
    (E.amountSats <= 0n || E.amountSats !== BigInt(g.amountSats) || Y(E.scriptPubKey) !== g.scriptPubKey) && ce("Legacy selected parent amount/script mismatch");
  }
  i.prevout.scriptPubKey !== Y(a) && ce("prevout script does not match the selected key/type");
  const l = D_(o, i.addressType, BigInt(i.prevout.amountSats), s.p2pkh);
  l !== i.digest && ce("Bitcoin digest differs from independently computed SIGHASH_ALL");
  const d = r ?? { p2pkh: n, p2wpkh: n, p2tr: n };
  d[i.addressType] !== n && ce("selected BTC purpose point differs from selected key");
  const u = r ? [Uo(d.p2pkh).p2pkh, Uo(d.p2wpkh).p2wpkh, Uo(d.p2tr).p2tr] : Object.values(s), f = o.outputs.flatMap((g, E) => u.some((O) => jr(O, g.scriptPubKey)) ? [E] : []);
  f.length > 1 && ce("transaction must not have more than one same-key/account return OUTPUT");
  const p = BigInt(i.prevout.amountSats), h = p - o.outputs.reduce((g, E) => g + E.amountSats, 0n), y = z_(i.addressType, o.raw.length), w = zg(h, p, y.min), m = f.length ? o.outputs[f[0]].amountSats : 0n;
  return {
    context: i,
    transaction: o,
    digest: l,
    publicKey: n,
    facts: {
      network: i.network,
      addressType: i.addressType,
      spendingAddress: Wi(i.network, a),
      inputTxid: Y(o.prevoutHashLe.slice().reverse()),
      inputVout: o.prevoutIndex,
      inputAmountSats: p,
      prevoutScriptPubKey: i.prevout.scriptPubKey,
      scriptCode: Y(s.p2pkh),
      serializedScriptCode: `19${Y(s.p2pkh)}`,
      outputs: o.outputs.map((g, E) => ({ index: E, address: Wi(i.network, g.scriptPubKey), kind: g.kind, amountSats: g.amountSats, scriptPubKey: Y(g.scriptPubKey), returned: f.includes(E) })),
      feeSats: h,
      vsize: y,
      rate: Dg(h, y.min, y.max),
      highFeeWarning: w,
      returnedSats: m,
      netLeavingSats: p - m,
      sequence: o.sequence,
      signalsRbf: o.sequence === 4294967293,
      locktime: o.locktime,
      unsignedTransaction: i.unsignedTransaction,
      unsignedTemplateHash: Wc(o.raw),
      ...c ? { parent: { transaction: i.kind === "bitcoin-p2pkh-v1" ? i.prevout.parentTransaction : "", txid: c.txid, byteLength: c.raw.length } } : {}
    }
  };
}
function M_(e, t, n) {
  const r = qe(e, 71, "DER signature");
  r.length < 16 && ce("DER signature must be 8..71 bytes"), qe(t, 32, "digest", 32);
  const i = _d(n), o = We(r);
  try {
    const s = pe.Signature.fromBytes(o, "der");
    (s.r <= 0n || s.s <= 0n || s.hasHighS() || !jr(s.toBytes("der"), o) || !pe.verify(o, We(t), i, { prehash: !1, lowS: !0, format: "der" })) && ce("invalid strict low-S DER signature for selected point/digest");
  } catch {
    ce("invalid strict low-S DER signature for selected point/digest");
  }
  return o;
}
function K_(e, t, n, r, i) {
  const o = Mg(e, t, n, i), s = M_(r, o.digest, n), a = o.transaction, c = _d(n), l = we(s, new Uint8Array([1]));
  let d, u;
  if (o.context.addressType === "p2pkh") {
    const h = we(new Uint8Array([l.length]), l, new Uint8Array([33]), c);
    d = we(a.raw.subarray(0, 41), new Uint8Array([h.length]), h, a.raw.subarray(42)), u = 4 * d.length, d.length !== a.raw.length + s.length + 36 && ce("Legacy signed size closure failed");
  } else {
    const h = we(new Uint8Array([2, l.length]), l, new Uint8Array([33]), c);
    d = we(a.raw.subarray(0, 4), new Uint8Array([0, 1]), a.raw.subarray(4, a.raw.length - 4), h, a.raw.subarray(a.raw.length - 4)), u = 3 * a.raw.length + d.length, u !== 4 * a.raw.length + s.length + 39 && ce("Native signed weight closure failed");
  }
  const f = Math.ceil(u / 4);
  (f < o.facts.vsize.min || f > o.facts.vsize.max) && ce("signed vsize is outside its conservative range");
  const p = zg(o.facts.feeSats, o.facts.inputAmountSats, f);
  return {
    signature: Y(s),
    signedTransaction: Y(d),
    weight: u,
    vsize: f,
    txid: Wc(o.context.addressType === "p2wpkh" ? a.raw : d),
    wtxid: Wc(d),
    feeSats: o.facts.feeSats,
    rate: Dg(o.facts.feeSats, f, f),
    highFeeWarning: p || o.facts.highFeeWarning
  };
}
const Qo = Object.freeze({
  // The source now includes authenticated fresh-UV/key proof and one-sign local
  // closure for BOTH new kinds. Release/pin registry enablement remains separate.
  ordinaryInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  hdInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  ecdsaReturnTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"])
});
function F_(e = Qo) {
  return ["p2pkh", "p2wpkh", "p2tr"].every((t) => e.ordinaryInputTypes.includes(t));
}
const Kg = "11111111111111111111111111111111", Fg = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", j_ = "SysvarRecentB1ockHashes11111111111111111111", V_ = 2, q_ = 4, W_ = 3, G_ = 12;
function cn(e) {
  return { decoded: null, undecodedReason: e };
}
function jg(e, t) {
  let n = 0n;
  for (let r = 7; r >= 0; r -= 1) n = n << 8n | BigInt(e[t + r]);
  return n.toString();
}
function Id(e) {
  const t = [];
  for (const n of e) {
    if (n.source !== "static") return null;
    t.push(n.address);
  }
  return t;
}
function Z_(e, t) {
  const n = t.length >= 4 ? (t[0] | t[1] << 8 | t[2] << 16 | t[3] << 24) >>> 0 : -1;
  return n === V_ && t.length === 12 ? Y_(e, t) : n === q_ && t.length === 4 ? X_(e) : cn("unsupported_instruction");
}
function Y_(e, t) {
  if (e.length !== 2) return cn("unsupported_instruction");
  const n = Id(e);
  if (!n) return cn("unresolved_account");
  const [r, i] = n;
  return { decoded: { kind: "system-transfer", source: r, destination: i, lamports: jg(t, 4) }, undecodedReason: null };
}
function X_(e) {
  if (e.length !== 3) return cn("unsupported_instruction");
  const t = Id(e);
  if (!t) return cn("unresolved_account");
  const [n, r, i] = t;
  return r !== j_ ? cn("unsupported_instruction") : { decoded: { kind: "system-advance-nonce", nonceAccount: n, recentBlockhashesSysvar: r, nonceAuthority: i }, undecodedReason: null };
}
function J_(e, t) {
  const n = t.length === 9 && t[0] === W_ && e.length === 3, r = t.length === 10 && t[0] === G_ && e.length === 4;
  if (!n && !r) return cn("unsupported_instruction");
  const i = Id(e);
  if (!i) return cn("unresolved_account");
  const o = jg(t, 1);
  if (n) {
    const [d, u, f] = i;
    return { decoded: { kind: "spl-transfer", sourceTokenAccount: d, destinationTokenAccount: u, authority: f, amount: o }, undecodedReason: null };
  }
  const [s, a, c, l] = i;
  return {
    decoded: { kind: "spl-transfer-checked", sourceTokenAccount: s, mint: a, destinationTokenAccount: c, authority: l, amount: o, decimals: t[9] },
    undecodedReason: null
  };
}
function Q_(e, t, n) {
  return e === Kg ? Z_(t, n) : e === Fg ? J_(t, n) : cn("unsupported_program");
}
const e3 = 32, sc = 512, bi = 256, Cf = 8, Vg = 3, qg = /* @__PURE__ */ new Map([
  ["1", "Ethereum"],
  ["10", "OP Mainnet"],
  ["56", "BNB Smart Chain"],
  ["137", "Polygon"],
  ["8453", "Base"],
  ["42161", "Arbitrum One"],
  ["11155111", "Sepolia"],
  ["11155420", "OP Sepolia"],
  ["84532", "Base Sepolia"],
  ["421614", "Arbitrum Sepolia"]
]), Wg = /* @__PURE__ */ new Set(["1", "10", "8453", "42161", "11155111", "11155420", "84532", "421614"]);
function Gg(e) {
  return qg.has(e) ? [] : ["review.note.unknownChain"];
}
function Zg(e) {
  const t = qg.get(e);
  return t === void 0 ? e : `${e} · ${t}`;
}
function qs(e) {
  return typeof e == "object" && e !== null && !Array.isArray(e);
}
function Yg(e) {
  if (typeof e == "bigint") return e;
  if (typeof e != "string" && typeof e != "number" && typeof e != "boolean" && !Array.isArray(e)) return null;
  try {
    return BigInt(e);
  } catch {
    return null;
  }
}
function Mn(e, t) {
  if (/^u?int\d*$/.test(e)) {
    const n = Yg(t);
    return n === null ? JSON.stringify(t) ?? String(t) : n.toString();
  }
  return typeof t == "string" ? t : JSON.stringify(t) ?? String(t);
}
class Rf extends Error {
}
function Ws(e, t, n, r, i, o) {
  if (i > e3) {
    o.omitted += 1;
    return;
  }
  const s = e[t];
  if (s !== void 0) {
    if (!Object.hasOwn(e, t) || !Array.isArray(s) || n === null || n === void 0) throw new Rf(r);
    const a = Object(n), c = new Set(s.map((l) => l.name));
    for (const l of s) Ws(e, l.type, a[l.name], r ? `${r}.${l.name}` : l.name, i + 1, o);
    if (typeof n == "object")
      for (const l of Object.keys(n)) c.has(l) || o.uncovered.push(r ? `${r}.${l}` : l);
    return;
  }
  if (t !== "bytes" && t !== "string" && t.endsWith("]")) {
    if (!Array.isArray(n)) throw new Rf(r);
    const a = t.slice(0, t.lastIndexOf("["));
    n.length === 0 && o.covered.push({ path: r, type: t, value: "[]" }), n.forEach((c, l) => Ws(e, a, c, `${r}[${l}]`, i + 1, o));
    return;
  }
  o.covered.push({ path: r, type: t, value: Mn(t, n) });
}
function t3(e, t) {
  const n = /* @__PURE__ */ new Set(), r = (i) => {
    const o = /^\w*/.exec(i)[0];
    if (!(n.has(o) || !e[o])) {
      n.add(o);
      for (const s of e[o]) r(s.type);
    }
  };
  return r(t), n;
}
const Xg = [["token", "address"], ["amount", "uint160"], ["expiration", "uint48"], ["nonce", "uint48"]], Jg = [["token", "address"], ["amount", "uint256"]], n3 = { primaryType: "Permit", types: { Permit: [["owner", "address"], ["spender", "address"], ["value", "uint256"], ["nonce", "uint256"], ["deadline", "uint256"]] } }, r3 = { primaryType: "PermitSingle", types: { PermitSingle: [["details", "PermitDetails"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: Xg } }, i3 = { primaryType: "PermitBatch", types: { PermitBatch: [["details", "PermitDetails[]"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: Xg } }, o3 = {
  primaryType: "PermitTransferFrom",
  types: { PermitTransferFrom: [["permitted", "TokenPermissions"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: Jg }
}, s3 = {
  primaryType: "PermitBatchTransferFrom",
  types: { PermitBatchTransferFrom: [["permitted", "TokenPermissions[]"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: Jg }
};
function vi(e, t, n) {
  if (t !== n.primaryType) return !1;
  const r = t3(e, t), i = Object.keys(n.types);
  return r.size !== i.length || !i.every((o) => r.has(o)) ? !1 : i.every((o) => {
    const s = e[o], a = n.types[o];
    return Array.isArray(s) && s.length === a.length && s.every((c, l) => c.name === a[l][0] && c.type === a[l][1]);
  });
}
const Lf = (1n << 256n) - 1n, a3 = (1n << 160n) - 1n;
function ac(e, t, n, r, i) {
  const o = Yg(t), s = o === n;
  return {
    field: {
      label: e,
      ...i === void 0 ? {} : { index: i },
      value: o === null ? Mn("string", t) : o.toString(),
      ...s ? { shownAs: r, notes: ["review.note.exactInDetails"] } : { notes: ["review.note.rawTokenUnits"] }
    },
    isMax: s
  };
}
function Yn(e) {
  return typeof e == "string" ? e : Mn("string", e);
}
function cc(e, t, n) {
  return { label: e, value: Mn("uint256", t), time: "unix-seconds", notes: [n] };
}
function Hf(e) {
  const t = e.filter((o) => o.isMax), n = e.filter((o) => !o.isMax), r = n.slice(0, Math.max(0, Vg - t.length)), i = n.length - r.length;
  return {
    rows: [
      ...[...t, ...r].flatMap((o) => o.rows()),
      ...i > 0 ? [{ label: "review.field.moreTokens", value: "", notes: [{ key: "review.note.moreEntriesInDetails", count: i }] }] : []
    ],
    maxima: t.length
  };
}
function Nf(e, t, n, r) {
  return t.maxima <= Vg ? [e, ...t.rows, r] : [
    e,
    { label: "review.field.maxEntries", value: String(t.maxima), notes: [{ key: "review.note.ofEntries", count: n }] },
    r,
    ...t.rows
  ];
}
function c3(e, t, n) {
  const r = ["review.warning.tokenAuthorization"];
  if (vi(e, t, n3)) {
    const s = ac("review.field.permitAmount", n.value, Lf, "review.value.unlimited");
    return {
      kind: "review.kind.erc2612Permit",
      warnings: s.isMax ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: [
        { label: "review.field.spender", value: Yn(n.spender), elide: !0 },
        s.field,
        cc("review.field.permitDeadline", n.deadline, "review.note.permitDeadline")
      ],
      identity: [
        { label: "review.field.permitOwner", value: Yn(n.owner), elide: !0 },
        { label: "review.field.permitNonce", value: Mn("uint256", n.nonce) }
      ]
    };
  }
  const i = vi(e, t, r3);
  if (i || vi(e, t, i3)) {
    const s = i ? [n.details] : Array.isArray(n.details) ? n.details : [], a = Hf(s.map((c, l) => {
      const d = qs(c) ? c : {}, u = ac("review.field.permitTokenAmount", d.amount, a3, "review.value.unlimited", l + 1);
      return {
        isMax: u.isMax,
        rows: () => [
          u.field,
          { label: "review.field.permitToken", index: l + 1, value: Yn(d.token), elide: !0 },
          { label: "review.field.permitExpiration", index: l + 1, value: Mn("uint48", d.expiration), notes: ["review.note.permit2Expiration"] }
        ]
      };
    }));
    return {
      kind: "review.kind.permit2Allowance",
      warnings: a.maxima > 0 ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: Nf(
        { label: "review.field.spender", value: Yn(n.spender), elide: !0 },
        a,
        s.length,
        cc("review.field.signatureDeadline", n.sigDeadline, "review.note.signatureDeadline")
      ),
      identity: []
    };
  }
  const o = vi(e, t, o3);
  if (o || vi(e, t, s3)) {
    const s = o ? [n.permitted] : Array.isArray(n.permitted) ? n.permitted : [], a = Hf(s.map((c, l) => {
      const d = qs(c) ? c : {}, u = ac("review.field.permitTokenAmount", d.amount, Lf, "review.value.maximumOneTime", l + 1);
      return {
        isMax: u.isMax,
        rows: () => [u.field, { label: "review.field.permitToken", index: l + 1, value: Yn(d.token), elide: !0 }]
      };
    }));
    return {
      kind: "review.kind.permit2Transfer",
      warnings: a.maxima > 0 ? ["review.warning.oneTimeTransfer", "review.warning.maximumOneTimeTransfer"] : ["review.warning.oneTimeTransfer"],
      summary: Nf(
        // The Permit2 contract signs msg.sender as the spender; this is the value in the message.
        { label: "review.field.spender", value: Yn(n.spender), elide: !0 },
        a,
        s.length,
        cc("review.field.permitDeadline", n.deadline, "review.note.signatureDeadline")
      ),
      identity: [{ label: "review.field.permitNonce", value: Mn("uint256", n.nonce) }]
    };
  }
  return null;
}
function Qg(e) {
  return e.length <= sc ? { name: e } : { name: `${e.slice(0, sc / 2)} … ${e.slice(-sc / 4)}`, notes: ["review.note.pathShortened"] };
}
function lc(e) {
  const { name: t, notes: n } = Qg(`${e.path} (${e.type})`);
  return { label: "review.field.typedField", name: t, value: e.value, ...n ? { notes: n } : {} };
}
function l3(e, t) {
  const n = e, r = qs(n.domain) ? n.domain : {}, i = n.types, o = {
    EIP712Domain: kg({ domain: r }),
    ...i
  }, s = pa(t.publicKey).eth;
  if (!s) throw new Error("EIP-712 review requires a secp256k1 signing key");
  const a = { covered: [], uncovered: [], omitted: 0 };
  Ws(o, "EIP712Domain", r, "domain", 0, a);
  const c = a.covered, l = a.uncovered, d = new Set(o.EIP712Domain.map((H) => H.name)), u = (H, R) => {
    if (!Object.hasOwn(r, H)) return [];
    const T = d.has(H), N = o.EIP712Domain.find((x) => x.name === H), z = T && N ? Mn(N.type, r[H]) : Yn(r[H]);
    return [{
      label: R,
      value: H === "chainId" ? Zg(z) : z,
      notes: [...H === "chainId" ? Gg(z) : [], ...T ? [] : ["review.note.notInTypedHash"]]
    }];
  }, f = n.primaryType !== "EIP712Domain", p = qs(n.message) ? n.message : {}, h = { covered: [], uncovered: l, omitted: 0 };
  f ? Ws(o, n.primaryType, n.message, "", 0, h) : n.message !== void 0 && l.push("message");
  const y = h.covered, w = a.omitted + h.omitted;
  let m = null;
  try {
    m = f ? c3(o, n.primaryType, p) : null;
  } catch {
    m = null;
  }
  const g = y.slice(0, Cf).map((H) => H.type === "address" ? { ...lc(H), elide: !0 } : lc(H)), E = Math.max(0, y.length - Cf) + w;
  E > 0 && g.push({ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInstructionsInDetails", count: E }] });
  const O = (H, R = 0) => {
    const T = Math.max(0, H.length - bi) + R;
    return [
      ...H.slice(0, bi).map(lc),
      ...T > 0 ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: T }] }] : []
    ];
  }, B = JSON.stringify(n, null, 2), L = [
    { title: "review.group.typedDomain", fields: O(c, a.omitted) },
    ...f ? [{ title: "review.group.typedMessage", fields: O(y, h.omitted) }] : [],
    ...l.length > 0 ? [{
      title: "review.group.notInTypedHash",
      fields: [
        ...l.slice(0, bi).map((H) => {
          const R = Qg(H);
          return { label: "review.field.typedField", name: R.name, value: "", notes: ["review.note.notInTypedHash", ...R.notes ?? []] };
        }),
        ...l.length > bi ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: l.length - bi }] }] : []
      ]
    }] : [],
    {
      title: "review.group.transaction",
      fields: [
        { label: "review.field.publicKey", value: t.publicKey.toLowerCase() },
        { label: "review.field.scheme", value: t.scheme },
        { label: "review.field.primaryType", value: n.primaryType },
        { label: "review.field.digest", value: `0x${t.digest}` }
      ]
    },
    {
      title: "review.group.exact",
      fields: [
        { label: "review.field.typedTypes", value: JSON.stringify(i, null, 2), raw: !0 },
        { label: "review.field.typedData", value: B, notes: [{ key: "review.note.bytes", count: new TextEncoder().encode(B).length }], raw: !0 }
      ]
    }
  ];
  return {
    kind: m?.kind ?? "review.kind.eip712",
    signer: { label: "review.field.signingAddress", value: s, elide: !0 },
    // What the signature grants first, then where it applies, then who; the signer last.
    summary: [
      ...m ? m.summary : g,
      ...l.length > 0 ? [{ label: "review.field.notInTypedHash", value: "", notes: [{ key: "review.note.fieldsOutsideHash", count: l.length }] }] : [],
      ...u("chainId", "review.field.chainId"),
      ...u("name", "review.field.domainName"),
      ...u("verifyingContract", "review.field.verifyingContract").map((H) => ({ ...H, elide: !0 })),
      { label: "review.field.primaryType", value: n.primaryType, ...f ? {} : { notes: ["review.note.messageNotHashed"] } },
      ...m ? m.identity : []
    ],
    // Every hashed value is shown; nothing is blind.
    undecoded: !1,
    ...m ? { warnings: m.warnings } : {},
    details: L
  };
}
const Uf = 3, Df = 3, d3 = 3;
function em(e) {
  return e === Kg ? ["review.note.systemProgram"] : e === Fg ? ["review.note.tokenProgram"] : [];
}
function io(e) {
  return e.length / 2;
}
function tm(e) {
  switch (e.kind) {
    case "system-transfer":
      return [
        { label: "review.field.from", value: e.source },
        { label: "review.field.to", value: e.destination },
        { label: "review.field.amount", value: e.lamports, native: "sol" }
      ];
    case "spl-transfer":
      return [
        { label: "review.field.fromTokenAccount", value: e.sourceTokenAccount },
        { label: "review.field.toTokenAccount", value: e.destinationTokenAccount },
        { label: "review.field.amount", value: e.amount, notes: ["review.note.baseUnits"] }
      ];
    case "spl-transfer-checked":
      return [
        { label: "review.field.fromTokenAccount", value: e.sourceTokenAccount },
        { label: "review.field.toTokenAccount", value: e.destinationTokenAccount },
        { label: "review.field.mint", value: e.mint },
        // The instruction encodes its decimals: the exact decimal amount, then the integer and the count.
        { label: "review.field.amount", value: e.amount, decimals: e.decimals }
      ];
  }
}
function u3(e) {
  return e.kind === "spl-transfer-checked" ? "TransferChecked" : "Transfer";
}
function zf(e) {
  return {
    label: "review.field.undecodedInstruction",
    value: e.programId,
    notes: [{ key: "review.note.dataBytes", count: io(e.dataHex) }, "review.note.notDecoded"]
  };
}
function f3(e, t) {
  const n = (r) => ({ label: r, index: t, value: "", heading: !0 });
  switch (e.kind) {
    case "system-transfer":
      return [
        n("review.field.transferSol"),
        { label: "review.field.amount", value: e.lamports, native: "sol" },
        { label: "review.field.to", value: e.destination, elide: !0 }
      ];
    case "spl-transfer":
      return [
        n("review.field.transferTokenNoMint"),
        { label: "review.field.amount", value: e.amount, notes: ["review.note.baseUnits"] },
        { label: "review.field.toTokenAccount", value: e.destinationTokenAccount, elide: !0 }
      ];
    case "spl-transfer-checked":
      return [
        n("review.field.transferToken"),
        { label: "review.field.amount", value: e.amount, decimals: e.decimals },
        { label: "review.field.toTokenAccount", value: e.destinationTokenAccount, elide: !0 },
        { label: "review.field.mint", value: e.mint, elide: !0 }
      ];
  }
}
function Mf(e) {
  return e === 0 ? [] : [{ label: "review.field.durableNonce", value: "", ...e > 1 ? { notes: [{ key: "review.note.nonceAdvances", count: e }] } : {} }];
}
function p3(e) {
  const t = tm(e).map((r) => r.label === "review.field.amount" ? r : { ...r, elide: !0 }), n = ["review.field.amount", "review.field.to", "review.field.toTokenAccount", "review.field.mint", "review.field.from", "review.field.fromTokenAccount"];
  return [...t].sort((r, i) => n.indexOf(r.label) - n.indexOf(i.label));
}
const Gs = (e) => e.kind !== "system-advance-nonce";
function h3(e) {
  if (e.instructions.length === 1) {
    const [s] = e.instructions;
    return s.decoded ? Gs(s.decoded) ? p3(s.decoded) : Mf(1) : [{ ...zf(s), elide: !0 }];
  }
  let t = 0, n = 0, r = 0;
  const i = e.instructions.flatMap((s) => {
    const a = s.decoded;
    return a && Gs(a) ? (t += 1, t <= Uf ? f3(a, t) : []) : a ? (n += 1, []) : (r += 1, r <= Df ? [{ ...zf(s), elide: !0 }] : []);
  }), o = (s, a, c, l) => c > l ? [{ label: s, value: "", notes: [{ key: a, count: c - l }] }] : [];
  return [
    {
      label: "review.field.instructions",
      value: String(e.instructions.length),
      notes: [
        ...t > 0 ? [{ key: "review.note.transfersDecoded", count: t }] : [],
        ...r > 0 ? [{ key: "review.note.instructionsNotDecoded", count: r }] : []
      ]
    },
    ...i,
    ...o("review.field.moreTransfers", "review.note.moreInDetails", t, Uf),
    ...o("review.field.moreUndecoded", "review.note.moreInstructionsInDetails", r, Df),
    ...Mf(n)
  ];
}
function w3(e) {
  return Gs(e) ? [
    { label: "review.field.instruction", value: u3(e) },
    ...tm(e),
    ...e.kind === "system-transfer" ? [] : [{ label: "review.field.authority", value: e.authority }]
  ] : [
    { label: "review.field.instruction", value: "AdvanceNonceAccount" },
    { label: "review.field.nonceAccount", value: e.nonceAccount },
    { label: "review.field.recentBlockhashesSysvar", value: e.recentBlockhashesSysvar },
    { label: "review.field.nonceAuthority", value: e.nonceAuthority }
  ];
}
function y3(e) {
  return e.map((t) => t.index).join(", ");
}
function g3(e) {
  const t = e.decoded, n = {
    label: "review.field.data",
    value: e.dataHex,
    notes: [{ key: "review.note.bytes", count: io(e.dataHex) }, ...t ? [] : ["review.note.notDecoded"]]
  };
  return {
    title: "review.group.instruction",
    index: e.index + 1,
    fields: [
      { label: "review.field.program", value: e.programId, notes: em(e.programId) },
      ...t ? w3(t) : [],
      { label: "review.field.accountIndexes", value: y3(e.accounts) },
      n
    ]
  };
}
function m3(e) {
  const t = e.instructions.length === 1 ? e.instructions[0].decoded : null;
  return {
    kind: !t || !Gs(t) ? "review.kind.solanaTransaction" : t.kind === "system-transfer" ? "review.kind.solanaSystemTransfer" : "review.kind.solanaTokenTransfer",
    signer: { label: "review.field.signingKey", value: e.expectedSigner.address, elide: !0 },
    summary: h3(e),
    // Any undecoded instruction, and any account loaded through an address table.
    undecoded: e.hasUndecodedContent,
    details: [
      {
        title: "review.group.transaction",
        fields: [
          { label: "review.field.messageFormat", value: e.version },
          { label: "review.field.scheme", value: "ed25519" },
          { label: "review.field.feePayer", value: e.feePayer },
          { label: "review.field.blockhashOrNonce", value: e.recentBlockhash }
        ]
      },
      {
        title: "review.group.accounts",
        fields: e.staticAccountKeys.map((n) => ({
          label: "review.field.account",
          index: n.index,
          value: n.address,
          notes: [
            ...n.signer ? ["review.note.signer"] : [],
            n.writable ? "review.note.writable" : "review.note.readOnly",
            ...em(n.address)
          ]
        }))
      },
      ...e.instructions.map(g3),
      {
        title: "review.group.exact",
        fields: [{
          label: "review.field.message",
          value: e.messageHex,
          notes: [{ key: "review.note.bytes", count: e.messageLength }],
          raw: !0
        }]
      }
    ]
  };
}
function Gc(e) {
  return Wg.has(e.chainId) ? { label: "review.field.value", value: e.value, native: "eth" } : { label: "review.field.value", value: e.value, notes: ["review.note.wei"] };
}
function nm(e) {
  return e.to === null ? { label: "review.field.contract", value: "", notes: ["review.note.contractCreation"] } : { label: "review.field.contract", value: e.to };
}
function rm(e) {
  return (e.decoded?.arguments ?? []).map((t, n) => ({
    label: "review.field.argument",
    index: n + 1,
    name: `${t.name} (${t.type})`,
    value: t.value
  }));
}
function b3(e) {
  if (e.decoded) {
    const n = { label: "review.field.call", value: e.decoded.signature }, r = rm(e).map((i) => i.name?.endsWith(" (address)") ? { ...i, elide: !0 } : i);
    return r.length <= d3 ? [n, ...r] : [{ ...n, notes: [{ key: "review.note.argumentsInDetails", count: r.length }] }];
  }
  if (e.calldata === "0x") return [];
  const t = [{ key: "review.note.dataBytes", count: e.calldataBytes }, "review.note.notDecoded"];
  return e.to === null || e.selector === null ? [{ label: "review.field.initCode", value: "", notes: t }] : [{ label: "review.field.selector", value: e.selector, notes: t }];
}
const Kf = ((1n << 256n) - 1n).toString();
function v3(e) {
  const t = e.decoded;
  if (!t || e.to === null) return null;
  const [n, r] = t.arguments;
  if (t.call === "transfer")
    return {
      kind: "review.kind.erc20Transfer",
      lead: [
        { label: "review.field.transferTo", value: n.value, elide: !0 },
        { label: "review.field.amount", value: r.value, notes: ["review.note.rawTokenUnits"] }
      ]
    };
  if (t.call === "approve") {
    const i = r.value === Kf;
    return {
      kind: "review.kind.tokenApprove",
      warnings: i ? ["review.warning.tokenAuthorization", "review.warning.maximumApproval"] : ["review.warning.tokenAuthorization"],
      lead: [
        { label: "review.field.spender", value: n.value, elide: !0 },
        i ? { label: "review.field.approvalValue", value: r.value, shownAs: "review.value.maximum", notes: ["review.note.exactInDetails"] } : { label: "review.field.approvalValue", value: r.value }
      ]
    };
  }
  if (t.call === "increaseAllowance") {
    const i = r.value === Kf;
    return {
      kind: "review.kind.tokenIncreaseAllowance",
      warnings: ["review.warning.tokenAuthorization"],
      lead: [
        { label: "review.field.spender", value: n.value, elide: !0 },
        i ? { label: "review.field.allowanceIncrease", value: r.value, shownAs: "review.value.maximumIncrease", notes: ["review.note.exactInDetails", "review.note.addedToAllowance"] } : { label: "review.field.allowanceIncrease", value: r.value, notes: ["review.note.rawTokenUnits", "review.note.addedToAllowance"] }
      ]
    };
  }
  return null;
}
function x3(e) {
  const t = { label: "review.field.chainId", value: Zg(e.chainId), notes: Gg(e.chainId) };
  if (e.to !== null && e.calldata === "0x")
    return { kind: "review.kind.evmTransaction", summary: [Wg.has(e.chainId) ? { label: "review.field.nativeTransfer", value: e.value, native: "eth", unit: "symbol", to: e.to } : { label: "review.field.nativeTransfer", value: e.value, notes: ["review.note.wei"], to: e.to }, t] };
  const n = v3(e);
  return n ? {
    kind: n.kind,
    ...n.warnings ? { warnings: n.warnings } : {},
    // The native value the transaction carries, as encoded, never assumed to be zero.
    summary: [...n.lead, { label: "review.field.tokenContract", value: e.to, elide: !0 }, Gc(e), t]
  } : { kind: "review.kind.evmTransaction", summary: [{ ...nm(e), elide: !0 }, Gc(e), ...b3(e), t] };
}
function k3(e, t) {
  const n = pa(t.publicKey).eth;
  if (!n) throw new Error("EVM review requires a secp256k1 signing key");
  const r = (a, c) => c === void 0 ? [] : [{ label: a, value: c, notes: ["review.note.wei"] }], { kind: i, summary: o, warnings: s } = x3(e);
  return {
    kind: i,
    signer: { label: "review.field.signingAddress", value: n, elide: !0 },
    summary: o,
    undecoded: e.blindSigning,
    ...s ? { warnings: s } : {},
    details: [
      {
        title: "review.group.transaction",
        fields: [
          { label: "review.field.publicKey", value: t.publicKey.toLowerCase() },
          { label: "review.field.scheme", value: t.scheme },
          { label: "review.field.type", value: e.type },
          { label: "review.field.chainId", value: e.chainId },
          nm(e),
          Gc(e),
          { label: "review.field.nonce", value: e.nonce },
          { label: "review.field.gas", value: e.gas },
          ...r("review.field.gasPrice", e.gasPrice),
          ...r("review.field.maxFeePerGas", e.maxFeePerGas),
          ...r("review.field.maxPriorityFeePerGas", e.maxPriorityFeePerGas)
        ]
      },
      ...e.decoded ? [{
        title: "review.group.call",
        fields: [
          { label: "review.field.call", value: e.decoded.signature },
          ...e.selector === null ? [] : [{ label: "review.field.selector", value: e.selector }],
          ...rm(e)
        ]
      }] : [],
      {
        title: "review.group.exact",
        fields: [
          {
            label: "review.field.calldata",
            value: e.calldata,
            notes: [{ key: "review.note.bytes", count: e.calldataBytes }, ...e.blindSigning ? ["review.note.notDecoded"] : []],
            raw: e.calldata !== "0x"
          },
          {
            label: "review.field.unsignedTransaction",
            value: e.unsignedTransactionHex,
            notes: [{ key: "review.note.bytes", count: io(e.unsignedTransactionHex) - 1 }],
            raw: !0
          },
          { label: "review.field.digest", value: `0x${t.digest}` }
        ]
      }
    ]
  };
}
function im(e, t) {
  return [...e.filter((n) => !t(n)), ...e.filter(t)];
}
function E3(e, t) {
  const n = (s) => s.toString(), r = { label: "review.field.network", value: e.network, notes: ["review.note.requesterNetwork"] }, i = im(e.outputs, (s) => s.sameKey).map((s) => s.sameKey ? { label: "review.field.returnToKey", value: n(s.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(s.amountSats), native: "btc", unit: "symbol", to: s.address }), o = e.outputs.filter((s) => !s.sameKey).map((s) => ({ label: "review.field.recipientAddress", value: s.address }));
  return {
    kind: "review.kind.bitcoinTransfer",
    signer: { label: "review.field.signingAddress", value: e.spendingAddress, elide: !0 },
    summary: [
      ...i,
      { label: "review.field.fee", value: n(e.feeSats), native: "btc", unit: "base", secondary: e.feeRate },
      { label: "review.field.netLeaving", value: n(e.netLeavingSats), native: "btc", unit: "symbol" },
      ...o,
      r
    ],
    // Every byte is parsed by the bounded verifier; nothing here is blind.
    undecoded: !1,
    ...e.highFeeWarning ? { warnings: ["review.warning.highFee"] } : {},
    details: [
      {
        title: "review.group.transaction",
        fields: [
          { label: "review.field.scheme", value: t.scheme },
          ...e.internalKeyXOnly ? [{ label: "review.field.internalKey", value: e.internalKeyXOnly }] : [],
          { label: "review.field.outputKey", value: e.outputKeyXOnly },
          { label: "review.field.network", value: e.network, notes: ["review.note.networkNotChainProof"] },
          { label: "review.field.input", value: `${e.inputTxid}:${e.inputVout}` },
          { label: "review.field.inputAmount", value: n(e.inputAmountSats), native: "btc" },
          ...e.outputs.flatMap((s, a) => [
            { label: "review.field.outputIndexed", index: a + 1, value: s.address, notes: [s.sameKey ? "review.note.sameKeyReturn" : "review.note.recipient"] },
            { label: "review.field.outputAmountIndexed", index: a + 1, value: n(s.amountSats), native: "btc" }
          ]),
          { label: "review.field.fee", value: n(e.feeSats), native: "btc" },
          { label: "review.field.feeRate", value: e.feeRate },
          { label: "review.field.signedVsize", value: String(e.signedVsize), notes: ["review.note.vbytes"] },
          { label: "review.field.netLeaving", value: n(e.netLeavingSats), native: "btc" },
          {
            label: "review.field.sequence",
            value: `0x${e.sequence.toString(16).padStart(8, "0")}`,
            notes: [e.signalsRbf ? "review.note.rbfSignals" : "review.note.rbfDoesNotSignal"]
          },
          { label: "review.field.locktime", value: String(e.locktime) },
          { label: "review.field.unsignedTxid", value: e.unsignedTxid },
          { label: "review.field.digest", value: t.digest }
        ]
      },
      {
        title: "review.group.exact",
        fields: [
          {
            label: "review.field.unsignedTransaction",
            value: e.unsignedTransaction,
            notes: [{ key: "review.note.bytes", count: io(e.unsignedTransaction) }],
            raw: !0
          },
          { label: "review.field.prevoutScript", value: e.prevoutScriptPubKey }
        ]
      }
    ]
  };
}
const Ff = {
  p2pkh: "review.note.scriptP2pkh",
  p2sh: "review.note.scriptP2sh",
  p2wpkh: "review.note.scriptP2wpkh",
  p2wsh: "review.note.scriptP2wsh",
  p2tr: "review.note.scriptP2tr"
};
function A3(e, t) {
  const n = (f) => f.toString(), r = t.boundary.kind === "account", i = e.addressType === "p2pkh", o = `${e.rate.lower} – ${e.rate.upper} sat/vB`, s = r ? "review.field.returnToAccount" : "review.field.returnToKey", a = r ? "review.field.netLeavingAccount" : "review.field.netLeaving", c = r ? "review.note.sameAccountReturn" : "review.note.sameKeyReturn", l = im(e.outputs, (f) => f.returned).map((f) => f.returned ? { label: s, value: n(f.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(f.amountSats), native: "btc", unit: "symbol", to: f.address }), d = e.outputs.filter((f) => !f.returned).map((f) => ({ label: "review.field.recipientAddress", value: f.address })), u = i ? ["review.note.legacyAmountFromParent", "review.note.legacyNoAmountField"] : ["review.note.nativeAmountSupplied", "review.note.nativeFormOnly"];
  return {
    kind: i ? "review.kind.bitcoinLegacyTransfer" : "review.kind.bitcoinNativeTransfer",
    signer: { label: "review.field.signingAddress", value: e.spendingAddress, elide: !0 },
    summary: [
      ...l,
      { label: "review.field.fee", value: n(e.feeSats), native: "btc", unit: "base", secondary: o },
      { label: a, value: n(e.netLeavingSats), native: "btc", unit: "symbol" },
      // Which shared receiving index "this wallet account" is, on the first screen,
      // in the same "#i · path" form as the other protected seed-wallet reviews.
      ...t.boundary.kind === "account" ? [{ label: "review.field.walletAccount", value: `#${t.boundary.index} · ${t.boundary.path}` }] : [],
      ...d,
      { label: "review.field.network", value: e.network, notes: ["review.note.requesterNetwork"] }
    ],
    // Every byte, including the Legacy funding transaction, is parsed by the bounded verifier.
    undecoded: !1,
    ...e.highFeeWarning ? { warnings: ["review.warning.highFee"] } : {},
    details: [
      {
        title: "review.group.transaction",
        fields: [
          { label: "review.field.addressType", value: e.addressType, notes: [Ff[e.addressType]] },
          { label: "review.field.publicKey", value: t.publicKey.toLowerCase() },
          ...t.boundary.kind === "account" ? [
            { label: "review.field.walletAccount", value: `#${t.boundary.index}` },
            { label: "review.field.derivationPath", value: t.boundary.path }
          ] : [],
          { label: "review.field.scheme", value: t.scheme },
          { label: "review.field.network", value: e.network, notes: ["review.note.networkNotChainProof"] },
          { label: "review.field.input", value: `${e.inputTxid}:${e.inputVout}` },
          { label: "review.field.inputAmount", value: n(e.inputAmountSats), native: "btc", notes: u },
          ...e.outputs.flatMap((f) => [
            {
              label: "review.field.outputIndexed",
              index: f.index + 1,
              value: f.address,
              notes: [Ff[f.kind], f.returned ? c : "review.note.recipient"]
            },
            { label: "review.field.outputAmountIndexed", index: f.index + 1, value: n(f.amountSats), native: "btc" }
          ]),
          { label: "review.field.fee", value: n(e.feeSats), native: "btc" },
          { label: "review.field.feeRateRange", value: o },
          { label: "review.field.vsizeRange", value: `${e.vsize.min} – ${e.vsize.max}`, notes: ["review.note.vbytes", "review.note.sizeRange"] },
          { label: "review.field.returnAmount", value: n(e.returnedSats), native: "btc" },
          { label: a, value: n(e.netLeavingSats), native: "btc" },
          {
            label: "review.field.sequence",
            value: `0x${e.sequence.toString(16).padStart(8, "0")}`,
            notes: [e.signalsRbf ? "review.note.rbfSignals" : "review.note.rbfDoesNotSignal"]
          },
          { label: "review.field.locktime", value: String(e.locktime) },
          { label: "review.field.sighashType", value: "SIGHASH_ALL (0x01)" },
          { label: "review.field.digestAlgorithm", value: i ? "bitcoin-legacy-sighash-all" : "bitcoin-bip143-sighash-all" },
          { label: "review.field.digest", value: t.digest },
          {
            label: "review.field.unsignedTemplateHash",
            value: e.unsignedTemplateHash,
            notes: [i ? "review.note.notFinalTxid" : "review.note.finalTxidUnchanged"]
          },
          ...e.parent ? [{ label: "review.field.parentTxid", value: e.parent.txid }] : []
        ]
      },
      {
        title: "review.group.exact",
        fields: [
          {
            label: "review.field.unsignedTransaction",
            value: e.unsignedTransaction,
            notes: [{ key: "review.note.bytes", count: io(e.unsignedTransaction) }],
            raw: !0
          },
          // Legacy's script is checked against the funding transaction; Native's is only the requested form.
          i ? { label: "review.field.prevoutScript", value: e.prevoutScriptPubKey, notes: ["review.note.scriptFromParent"] } : { label: "review.field.requestedPrevoutScript", value: e.prevoutScriptPubKey, notes: ["review.note.requestedNativeScript"] },
          ...i ? [] : [{ label: "review.field.scriptCode", value: e.serializedScriptCode }],
          ...e.outputs.map((f) => ({ label: "review.field.outputScriptIndexed", index: f.index + 1, value: f.scriptPubKey })),
          ...e.parent ? [{
            label: "review.field.parentTransaction",
            value: e.parent.transaction,
            notes: [{ key: "review.note.bytes", count: e.parent.byteLength }],
            raw: !0
          }] : []
        ]
      }
    ]
  };
}
function Td(e, t) {
  try {
    const n = Pw(e.context.release?.derivation), r = t.accounts[n.account], i = n.chain === "bitcoin" ? n.address_type : void 0, o = i === "p2pkh" ? r.bitcoin_p2pkh : i === "p2wpkh" ? r.bitcoin_p2wpkh : r[n.chain], s = e.signingContext.kind, a = i === "p2tr" ? e.scheme === "schnorr-secp256k1-bip341-keypath" && s === "bitcoin-taproot-keypath-v1" : e.scheme === "ecdsa-secp256k1-der" && s === (i === "p2pkh" ? "bitcoin-p2pkh-v1" : "bitcoin-p2wpkh-v1");
    if (n.chain === "bitcoin" ? !a : n.chain === "solana" ? e.scheme !== "ed25519" || s !== "solana-transaction-v1" : e.scheme !== "ecdsa-secp256k1-recoverable" || s !== "evm-transaction" && s !== "eip-712-typed-data") throw new Error("protected HD chain/scheme/context mismatch");
    const c = e.context.release?.signingKey;
    if (!c || typeof c != "object" || Array.isArray(c)) throw new Error("missing protected HD signing key binding");
    const l = c;
    if (Object.keys(l).length !== 3 || typeof l.secret_id != "string" || l.secret_id.length === 0 || l.public_key !== o || e.context.release?.publicKey !== o || typeof l.envelope_sha256 != "string" || !/^[0-9a-f]{64}$/.test(l.envelope_sha256) || l.envelope_sha256 !== Lw(e.material.envelope)) throw new Error("protected HD signing identity mismatch");
    return {
      selection: n,
      publicKey: o,
      path: xs(n.chain, n.account, i),
      ...i && i !== "p2tr" ? { bitcoinReturnKeys: { p2pkh: r.bitcoin_p2pkh, p2wpkh: r.bitcoin_p2wpkh, p2tr: r.bitcoin } } : {}
    };
  } catch {
    throw new S("invalid_sign_binding", "protected HD signing requires the exact signed selection/key/envelope binding");
  }
}
async function Bd(e, t) {
  if (e.context.kind !== "hd-seed") throw new Error("protected HD custody requires HD metadata");
  const n = await li(e.sealed, e.vmk, e.context);
  let r;
  try {
    return r = $w(n), Mu(r.seed, e.identity.selection, (i) => {
      const o = Y(e.identity.selection.chain === "solana" ? kt.getPublicKey(i) : pe.getPublicKey(i, !0));
      if (o !== e.identity.publicKey) throw new S("invalid_sign_binding", "protected HD seed does not match the selected authenticated public key");
      const s = e.identity.selection, a = e.identity.bitcoinReturnKeys;
      if (s.chain === "bitcoin" && s.address_type !== "p2tr") {
        if (!a || a[s.address_type] !== o) throw new S("invalid_sign_binding", "protected HD Bitcoin return identity is missing");
        for (const c of ["p2pkh", "p2wpkh", "p2tr"])
          c !== s.address_type && Mu(r.seed, { chain: "bitcoin", account: s.account, address_type: c }, (l) => {
            if (Y(pe.getPublicKey(l, !0)) !== a[c]) throw new S("invalid_sign_binding", "protected HD seed does not match an authenticated Bitcoin sibling point");
          });
      }
      return t(i);
    });
  } finally {
    n.fill(0), ks(r);
  }
}
async function S3(e) {
  return Bd(e, (t) => e.payload.kind === "message" ? Vw(t, e.payload.messageHex) : ql(t, e.payload.digest, e.request.scheme));
}
const _3 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function Ii(e) {
  let t = 0;
  for (; t < e.length && e[t] === 0; ) t += 1;
  let n = 0n;
  for (const i of e) n = n << 8n | BigInt(i);
  let r = "";
  for (; n > 0n; )
    r = _3[Number(n % 58n)] + r, n /= 58n;
  return "1".repeat(t) + r;
}
class om extends Error {
  code;
  constructor(t, n) {
    super(n), this.name = "SolanaMessageError", this.code = t;
  }
}
const Do = 1232, jf = 64, xi = 32, I3 = 32, Vf = 128, qf = 256;
function Pe(e, t) {
  throw new om(e, t);
}
function Wf(e) {
  let t = "";
  for (const n of e) t += n.toString(16).padStart(2, "0");
  return t;
}
function T3(e) {
  return e < 128 ? 1 : e < 16384 ? 2 : 3;
}
function B3(e, t, n = "compact-u16") {
  let r = 0;
  for (let i = 0; ; i += 1) {
    t + i >= e.length && Pe("truncated", `message ends inside ${n}`);
    const o = e[t + i];
    o === 0 && i !== 0 && Pe("invalid_compact_u16", `${n} is not minimally encoded`);
    const s = (o & 128) === 0;
    if (i === 2 && !s && Pe("invalid_compact_u16", `${n} is longer than three bytes`), r |= (o & 127) << 7 * i, r > 65535 && Pe("invalid_compact_u16", `${n} exceeds 65535`), s) return { value: r, length: i + 1 };
  }
}
class P3 {
  bytes;
  offset = 0;
  constructor(t) {
    this.bytes = t;
  }
  get remaining() {
    return this.bytes.length - this.offset;
  }
  u8(t) {
    return this.remaining < 1 && Pe("truncated", `message ends before ${t}`), this.bytes[this.offset++];
  }
  take(t, n) {
    this.remaining < t && Pe("truncated", `message ends inside ${n}`);
    const r = this.bytes.subarray(this.offset, this.offset + t);
    return this.offset += t, r;
  }
  compactU16(t) {
    const { value: n, length: r } = B3(this.bytes, this.offset, t);
    return this.offset += r, n;
  }
}
function sm(e) {
  if (typeof e == "object" && e !== null) {
    for (const t of Object.values(e)) sm(t);
    Object.freeze(e);
  }
  return e;
}
function $3(e, t) {
  e instanceof Uint8Array || Pe("invalid_input", "message must be a byte array"), (!(t instanceof Uint8Array) || t.length !== xi) && Pe("invalid_input", "expected public key must be 32 bytes"), e.length > Do - 1 - jf && Pe("packet_too_large", `message of ${e.length} bytes cannot fit a ${Do}-byte transaction`);
  const n = new Uint8Array(e), r = Ii(new Uint8Array(t)), i = new P3(n), o = i.u8("message prefix");
  let s = "legacy", a = o;
  if ((o & Vf) !== 0) {
    const T = o & ~Vf;
    T !== 0 && Pe("unsupported_version", `Solana message version ${T} is not supported`), s = "v0", a = i.u8("required signature count");
  }
  const c = i.u8("read-only signed account count"), l = i.u8("read-only unsigned account count"), d = i.compactU16("account key count"), u = i.take(d * xi, "account keys"), f = Array.from({ length: d }, (T, N) => Ii(u.subarray(N * xi, (N + 1) * xi))), p = Ii(i.take(I3, "recent blockhash")), h = [];
  for (let T = i.compactU16("instruction count"); T > 0; T -= 1) {
    const N = i.u8("instruction program id index"), z = i.take(i.compactU16("instruction account count"), "instruction account indexes"), x = i.take(i.compactU16("instruction data length"), "instruction data");
    h.push({ programIdIndex: N, accountIndexes: z, data: x });
  }
  const y = [];
  if (s === "v0")
    for (let T = i.compactU16("address table lookup count"); T > 0; T -= 1) {
      const N = i.take(xi, "address table key"), z = i.take(i.compactU16("writable lookup index count"), "writable lookup indexes"), x = i.take(i.compactU16("read-only lookup index count"), "read-only lookup indexes");
      y.push({ accountKey: N, writableIndexes: z, readonlyIndexes: x });
    }
  i.remaining !== 0 && Pe("trailing_bytes", `${i.remaining} bytes follow the message`), a + l > d && Pe("invalid_header", "header counts more signed and read-only unsigned accounts than the message carries"), c >= a && Pe("invalid_header", "header leaves no writable signer to pay the fee");
  let w = 0, m = 0;
  for (const T of y)
    T.writableIndexes.length + T.readonlyIndexes.length === 0 && Pe("invalid_address_table_lookup", "an address table lookup loads no account"), w += T.writableIndexes.length, m += T.readonlyIndexes.length;
  const g = d + w + m;
  g > qf && Pe("invalid_address_table_lookup", `message addresses ${g} accounts; the limit is ${qf}`);
  for (const T of h) {
    (T.programIdIndex === 0 || T.programIdIndex >= d) && Pe("invalid_program_id_index", `instruction program id index ${T.programIdIndex} is not a static non-payer key`);
    for (const N of T.accountIndexes)
      N >= g && Pe("invalid_account_index", `instruction account index ${N} is outside the message's ${g} accounts`);
  }
  const E = T3(a) + a * jf + n.length;
  E > Do && Pe("packet_too_large", `signed transaction would be ${E} bytes; the limit is ${Do}`);
  const O = f.indexOf(r);
  (O === -1 || O >= a) && Pe("signer_not_required", "the expected key is not a required signer of this message");
  const B = f.map((T, N) => ({
    index: N,
    address: T,
    signer: N < a,
    writable: N < a ? N < a - c : N < d - l
  })), L = y.map((T) => ({
    accountKey: Ii(T.accountKey),
    writableIndexes: Array.from(T.writableIndexes),
    readonlyIndexes: Array.from(T.readonlyIndexes)
  })), H = (T) => {
    if (T < d) return { source: "static", ...B[T] };
    const N = T - d < w;
    let z = T - d - (N ? 0 : w);
    for (const [x, k] of L.entries()) {
      const v = N ? k.writableIndexes : k.readonlyIndexes;
      if (z < v.length)
        return { source: "lookup", index: T, lookupIndex: x, accountKey: k.accountKey, tableIndex: v[z], writable: N };
      z -= v.length;
    }
    throw new Error("account index was validated against the lookup tables");
  }, R = h.map((T, N) => {
    const z = f[T.programIdIndex], x = Array.from(T.accountIndexes, H);
    return {
      index: N,
      programIdIndex: T.programIdIndex,
      programId: z,
      accounts: x,
      dataHex: Wf(T.data),
      ...Q_(z, x, T.data)
    };
  });
  return sm({
    version: s,
    messageHex: Wf(n),
    messageLength: n.length,
    transactionLength: E,
    header: { numRequiredSignatures: a, numReadonlySignedAccounts: c, numReadonlyUnsignedAccounts: l },
    feePayer: f[0],
    expectedSigner: { index: O, address: r, isFeePayer: O === 0 },
    staticAccountKeys: B,
    recentBlockhash: p,
    instructions: R,
    addressTableLookups: L,
    hasUndecodedContent: L.length > 0 || R.some((T) => T.decoded === null)
  });
}
function Rn(e, t) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new S("invalid_payload", `${t} must be an object`);
  return e;
}
function zo(e, t) {
  if (typeof e != "string" || e.length === 0) throw new S("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function ar(e, t, n) {
  if (Object.keys(e).some((r) => !t.includes(r)))
    throw new S("invalid_payload", `${n} carries unsupported fields; script trees are not supported`);
}
function Pd(e) {
  if (e && typeof e == "object") {
    for (const t of Object.values(e)) Pd(t);
    Object.freeze(e);
  }
  return e;
}
function $d(e, t) {
  if (Jo(e), t && typeof t == "object") {
    const n = t.release;
    Jo(n), n && typeof n == "object" && Jo(n.signingContext);
  }
}
function am(e) {
  const t = Rn(e, "sign request");
  C_(t), $d(t.signingContext, t.context), gr(t);
  const n = Rn(structuredClone(t), "sign request");
  ar(n, ["material", "scheme", "signingContext", "context"], "sign request");
  const r = Rn(n.material, "material");
  ar(r, ["name", "envelope"], "material");
  const i = Rn(r.envelope, "envelope");
  ar(i, ["ciphertext", "nonce", "wrap_meta"], "envelope");
  const o = sd(n.context);
  ar(Rn(o, "context"), ["v", "purpose", "requestId", "grantId", "display", "release", "agent", "expiresAt", "signature"], "sign context");
  let s;
  try {
    s = Ul(n.scheme);
  } catch {
    throw new S("invalid_payload", "unsupported signing scheme");
  }
  const a = Rn(n.signingContext, "signingContext");
  return a.kind === "solana-transaction-v1" && Aa(a), Pd({
    material: {
      name: zo(r.name, "material.name"),
      envelope: {
        ciphertext: zo(i.ciphertext, "envelope.ciphertext"),
        nonce: zo(i.nonce, "envelope.nonce"),
        wrap_meta: zo(i.wrap_meta, "envelope.wrap_meta")
      }
    },
    scheme: s,
    signingContext: a,
    context: o
  });
}
function De() {
  throw new S("invalid_sign_binding", "signing approval is missing or does not match its signed binding; update Avibe and recreate the request");
}
function Zc(e, t, n) {
  $d(e.signingContext, e.context), ad({ context: e.context, expectedPurpose: "sign", secret: { name: e.material.name, kind: "keypair" } });
  const r = e.context.release;
  (!r || Array.isArray(r)) && De();
  const i = t.kind === "message";
  !i && (t.kind !== "digest" || !/^[0-9a-f]{64}$/.test(t.digest)) && De();
  const o = Vn(e.material.envelope).recordMetadata, s = o?.kind === "hd-seed" ? Td(e, o) : void 0;
  s && s.publicKey !== n && De();
  const a = Wn(e.signingContext);
  if (ar(r, ["name", "scheme", i ? "messageHex" : "digest", "publicKey", "signingContext", ...s || a ? ["signingKey"] : [], ...s ? ["derivation"] : [], ...a ? ["sandboxCohort"] : []], "sign context.release"), a && Wn(e.signingContext)) {
    const c = s ? Qo.hdInputTypes : Qo.ordinaryInputTypes;
    ["p2pkh", "p2wpkh", "p2tr"].every((f) => c.includes(f) && Qo.ecdsaReturnTypes.includes(f)) || De();
    const l = Rn(r.signingKey, "sign context.release.signingKey");
    ar(l, ["secret_id", "public_key", "envelope_sha256"], "sign context.release.signingKey");
    const d = Rn(r.sandboxCohort, "sign context.release.sandboxCohort");
    ar(d, ["buildHash", "manifestHash"], "sign context.release.sandboxCohort"), (Object.keys(l).length !== 3 || typeof l.secret_id != "string" || l.secret_id.length === 0 || !/^(02|03)[0-9a-f]{64}$/.test(n) || l.public_key !== n || r.publicKey !== n || l.envelope_sha256 !== Lw(e.material.envelope) || Object.keys(d).length !== 2 || d.buildHash !== he.buildHash || typeof d.manifestHash != "string" || !/^sha256-[A-Za-z0-9+/]{43}=$/.test(d.manifestHash)) && De();
    const u = d.manifestHash.slice(7);
    le(ve(u)) !== u && De(), s && (s.selection.chain !== "bitcoin" || s.selection.address_type !== e.signingContext.addressType) && De();
  }
  if (i) {
    const c = Aa(e.signingContext);
    (t.messageHex !== c.messageHex || r.messageHex !== t.messageHex || e.scheme !== "ed25519" || !/^[0-9a-f]{64}$/.test(n) || r.publicKey !== n) && De();
  } else (e.scheme === "ed25519" || e.signingContext.kind === "solana-transaction-v1" || r.digest !== t.digest) && De();
  (r.name !== e.material.name || r.scheme !== e.scheme || typeof r.publicKey != "string" || r.publicKey.toLowerCase() !== n.toLowerCase() || !r.signingContext || ye(r.signingContext) !== ye(e.signingContext)) && De();
}
function O3(e) {
  return $d(e.signingContext, e.context), fe(new TextEncoder().encode(ba(e.context)));
}
function Gf(e, t) {
  if (Ul(e), e === "ed25519") throw new Error("Ed25519 exact-message signing is reviewed structurally and has no prose description");
  if (!/^(02|03)[0-9a-fA-F]{64}$/.test(t)) throw new Error("signing public key must be compressed secp256k1");
  return e === Nl ? `BIP340 raw Schnorr (untweaked internal key)
internal key: ${t.slice(2).toLowerCase()}` : e === Ui ? Z("bitcoin.signingIdentity", { key: t.slice(2).toLowerCase() }) : `${e === ca ? "ECDSA secp256k1 recoverable" : "ECDSA secp256k1 DER"}
public key: ${t.toLowerCase()}`;
}
function C3(e, t) {
  const n = Aa(e.signingContext);
  Zc(e, { kind: "message", messageHex: n.messageHex }, t);
  let r;
  try {
    r = $3(vl(n.messageHex), ft(t));
  } catch (i) {
    throw i instanceof om ? new S("invalid_payload", `Solana message cannot be signed (${i.code}): ${i.message}`) : i;
  }
  return r.messageHex !== n.messageHex && De(), { payload: { kind: "message", messageHex: r.messageHex }, review: m3(r) };
}
function R3(e, t, n) {
  const r = e.signingContext;
  if (r.kind === "solana-transaction-v1" && De(), Wn(r)) {
    if (e.scheme !== Ss) throw new S("invalid_payload", "Legacy/Native Bitcoin contexts require the DER ECDSA scheme");
    const s = Mg(r, r.digest, t, n?.bitcoinReturnKeys);
    return Zc(e, { kind: "digest", digest: s.digest }, t), {
      payload: { kind: "digest", digest: s.digest },
      display: Gf(e.scheme, t),
      review: A3(s.facts, {
        scheme: e.scheme,
        digest: s.digest,
        publicKey: t,
        boundary: n ? { kind: "account", index: n.selection.account, path: n.path } : { kind: "key" }
      })
    };
  }
  let i = I_(r);
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    if (e.scheme !== Ui)
      throw new S("invalid_payload", "Bitcoin Taproot contexts require the BIP341 key-path signing scheme");
  } else {
    if (e.scheme === Ui)
      throw new S("invalid_payload", "the BIP341 key-path signing scheme requires a Bitcoin Taproot context");
    if (r.kind !== "avault-agent-operation" && e.scheme !== ca && e.scheme !== Ss)
      throw new S("invalid_payload", "EVM signing contexts require an ECDSA scheme");
  }
  let o;
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    const s = Rg(r, i.digest, t);
    i = { digest: s.digest, challenge: i.challenge, display: s.display }, o = s.facts;
  }
  return Zc(e, { kind: "digest", digest: i.digest }, t), {
    payload: { kind: "digest", digest: i.digest },
    display: `${Gf(e.scheme, t)}
scheme: ${e.scheme}
${i.display}`,
    ...i.evm ? { review: k3(i.evm, { publicKey: t, scheme: e.scheme, digest: i.digest }) } : {},
    ...o ? { review: E3(o, { scheme: e.scheme, digest: i.digest }) } : {},
    ...L3(i.typedData, { publicKey: t, scheme: e.scheme, digest: i.digest })
  };
}
function L3(e, t) {
  if (e === void 0) return {};
  try {
    const n = l3(e, t);
    return by(JSON.parse(JSON.stringify(n))), { review: n };
  } catch {
    return {};
  }
}
function cm(e) {
  const t = Vn(e.material.envelope), n = fa(e.material.name, t.recordMetadata), r = t.recordMetadata?.kind === "hd-seed" ? Td(e, t.recordMetadata) : void 0, i = r ? {
    name: e.material.name,
    kind: "keypair",
    publicKey: r.publicKey,
    ...r.selection.chain === "solana" ? { curve: "ed25519" } : {}
  } : n;
  T_(e.scheme, e.signingContext, i);
  const o = i.publicKey, s = e.signingContext.kind === "solana-transaction-v1" ? C3(e, o) : R3(e, o, r);
  if (r && !Wn(e.signingContext)) {
    const a = `#${r.selection.account} · ${r.path}${r.selection.chain === "bitcoin" ? " · Taproot" : ""}`;
    if (s.review) {
      const c = [{ label: "review.field.walletAccount", value: a }];
      s.review = { ...s.review, summary: [...s.review.summary, ...c], details: [{ title: "review.group.hdAccount", fields: c }, ...s.review.details] };
    } else if (typeof s.display == "string") {
      const c = pa(r.publicKey).eth;
      (!c || r.selection.chain !== "evm") && De(), s.display = `${Z("review.field.walletAccount")}: ${a}
${Z("review.field.signingAddress")}: ${c}

${s.display}`;
    }
  }
  return { unpacked: t, recordContext: n, content: s, ...r ? { hd: r } : {} };
}
function H3(e) {
  const t = am(e), { unpacked: n, recordContext: r, content: i } = cm(t), o = O3(t);
  return Pd({ request: t, verified: i, unpacked: n, recordContext: r, challenge: [...o], ...n.recordMetadata?.kind === "hd-seed" ? { hd: Td(t, n.recordMetadata) } : {} });
}
async function lm(e, t, n, r = !0) {
  const i = am(e.request), o = cm(i);
  (!e.verified || ye(e.verified.payload) !== ye(o.content.payload)) && De();
  const s = await Bs(n, t);
  return Ks({ context: i.context, rootMetadata: s, expectedPurpose: "sign" }), ti([i.context]), r && (o.hd ? await Bd({ sealed: o.unpacked.sealed, vmk: t, context: o.recordContext, identity: o.hd }, () => {
  }) : Wn(i.signingContext) && await dm(o, t, () => {
  })), { request: i, ...o };
}
async function Zf(e, t, n) {
  return (await lm(e, t, n)).content;
}
async function dm(e, t, n) {
  const { recordContext: r } = e;
  (r.kind !== "keypair" || !r.publicKey || r.curve === "ed25519") && De();
  const i = await li(e.unpacked.sealed, t, r);
  try {
    return Y(pe.getPublicKey(i, !0)) !== r.publicKey && De(), n(i);
  } finally {
    i.fill(0);
  }
}
async function Yf(e, t, n, r) {
  const i = await lm(e, t, n, !Wn(e.request.signingContext)), { request: o, content: s, unpacked: a, recordContext: c, hd: l } = i;
  if (Wn(o.signingContext)) {
    if (!r || s.payload.kind !== "digest") throw new S("invalid_sign_binding", "new Bitcoin signing requires the current scoped authorization lease");
    const d = l?.publicKey ?? c.publicKey, u = s.payload.digest, f = (p) => {
      r(), ti([o.context]);
      const h = ql(p, u, o.scheme);
      return K_(o.signingContext, u, d, h.signature, l?.bitcoinReturnKeys), r(), h;
    };
    return l ? Bd({ sealed: a.sealed, vmk: t, context: c, identity: l }, f) : dm(i, t, f);
  }
  return l ? S3({ request: o, sealed: a.sealed, vmk: t, context: c, identity: l, payload: s.payload }) : s.payload.kind === "message" ? B2(a.sealed, t, c, s.payload.messageHex) : T2(a.sealed, t, c, s.payload.digest, o.scheme);
}
function um(e, t = e.label) {
  return {
    title: e.title,
    subtitle: e.subtitle,
    ...e.body !== void 0 ? { body: e.body } : {},
    ...e.details ? { details: e.details } : {},
    ...e.review ? { review: e.review } : {},
    ...e.reviewSession !== void 0 ? { reviewSession: e.reviewSession } : {},
    confirmLabel: t
  };
}
function N3(e) {
  const { challenge: t, ...n } = e;
  return {
    ...n,
    ...t ? { challenge: le(t) } : {}
  };
}
function Yc(e, t) {
  if (typeof e != "object" || e === null) throw new S("invalid_payload", `${t} must be an object`);
  return e;
}
function cr(e, t) {
  if (typeof e == "string" && e.length > 0) return e;
  if (typeof e != "object" || e === null) throw new S("invalid_payload", `${t} must be a text spec`);
  const n = e;
  if (typeof n.text == "string") return me(n.text);
  if (typeof n.key == "string") {
    const r = n.params;
    if (r !== void 0 && (typeof r != "object" || r === null || Array.isArray(r)))
      throw new S("invalid_payload", `${t}.params must be an object`);
    return {
      key: n.key,
      ...r !== void 0 ? { params: r } : {}
    };
  }
  throw new S("invalid_payload", `${t} must be a text spec`);
}
function U3(e) {
  const t = Yc(e, "details");
  if (!Array.isArray(t.rows)) throw new S("invalid_payload", "details must contain rows");
  const n = [];
  for (const [r, i] of t.rows.entries()) {
    const o = Yc(i, `details.rows[${r}]`), s = o.variant;
    if (s !== void 0 && s !== "text" && s !== "command" && s !== "mono" && s !== "chips")
      throw new S("invalid_payload", `details.rows[${r}].variant is invalid`);
    const a = cr(o.label, `details.rows[${r}].label`);
    if (s === "chips") {
      if (!Array.isArray(o.values)) throw new S("invalid_payload", `details.rows[${r}].values must be an array`);
      const c = o.tone;
      if (c !== void 0 && c !== "default" && c !== "warning")
        throw new S("invalid_payload", `details.rows[${r}].tone is invalid`);
      const l = c === "default" || c === "warning" ? c : void 0;
      n.push({
        label: a,
        values: o.values.map((d, u) => cr(d, `details.rows[${r}].values[${u}]`)),
        variant: "chips",
        ...l !== void 0 ? { tone: l } : {}
      });
      continue;
    }
    n.push({
      label: a,
      value: cr(o.value, `details.rows[${r}].value`),
      ...s !== void 0 ? { variant: s } : {}
    });
  }
  return { rows: n };
}
function D3(e) {
  try {
    return by(e);
  } catch (t) {
    throw new S("invalid_payload", t instanceof Error ? t.message : "signing review is malformed");
  }
}
function z3(e) {
  const t = Yc(e, "authorization prompt");
  if (t.challenge !== void 0 && (typeof t.challenge != "string" || t.challenge.length === 0))
    throw new S("invalid_payload", "prompt.challenge must be a non-empty string");
  if (t.reviewSession !== void 0 && typeof t.reviewSession != "string")
    throw new S("invalid_payload", "prompt.reviewSession must be a string");
  const n = t.challenge === void 0 ? void 0 : ve(t.challenge);
  return {
    title: cr(t.title, "prompt.title"),
    subtitle: cr(t.subtitle, "prompt.subtitle"),
    ...t.body !== void 0 ? { body: cr(t.body, "prompt.body") } : {},
    ...t.details !== void 0 ? { details: U3(t.details) } : {},
    ...t.review !== void 0 ? { review: D3(t.review) } : {},
    ...t.reviewSession !== void 0 ? { reviewSession: t.reviewSession } : {},
    ...n ? { challenge: n } : {},
    label: cr(t.label, "prompt.label")
  };
}
const Xf = 320, Jf = 220, M3 = 6e4, K3 = 1e3;
function F3(e, t = {}) {
  if (e.uiShowPending) return { ok: !1, code: "sandbox_not_visible", detail: "ui show is still pending" };
  if (!e.documentVisible) return { ok: !1, code: "sandbox_not_visible", detail: "document is not visible" };
  if ((t.requireFocus ?? !0) && !e.documentFocused)
    return { ok: !1, code: "sandbox_not_visible", detail: "document is not focused" };
  if (e.frameWidth < Xf || e.frameHeight < Jf)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is too small" };
  if (!e.visibleByIntersectionObserver || e.intersectionRatio < 0.99)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is not fully visible" };
  const n = [];
  if (e.embedded) {
    const r = e.parent;
    r ? (r.ageMs > M3 && n.push("parent frame visibility is stale"), (r.frameWidth < Xf || r.frameHeight < Jf) && n.push("parent frame is too small"), (!r.visibleByIntersectionObserver || r.intersectionRatio < 0.99) && n.push("parent frame is not fully visible"), (r.opacity < 0.99 || !r.pointerEvents) && n.push("parent frame is visually occluded")) : n.push("parent frame visibility is not attested");
  }
  return n.length > 0 ? { ok: !0, warnings: n } : { ok: !0 };
}
function Qf(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function Xn(e) {
  if (typeof e == "number") return Number.isFinite(e) ? e : void 0;
  if (typeof e != "string" || e.trim() === "") return;
  const t = Number(e);
  return Number.isFinite(t) ? t : void 0;
}
function Cr(e) {
  const t = Xn(e);
  if (t !== void 0) return t;
  if (typeof e != "string" || e.trim() === "") return;
  const n = Date.parse(e);
  return Number.isFinite(n) ? n : void 0;
}
function dc(e) {
  return typeof e == "boolean" ? e : void 0;
}
function j3(e) {
  if (typeof e == "boolean") return e;
  if (typeof e == "string")
    return e.toLowerCase() !== "none";
}
function V3(e) {
  if (!e) return;
  const t = Qf(e.value);
  if (!t) return;
  const n = Qf(t.frame) ?? t, r = Xn(n.frameWidth) ?? Xn(n.width), i = Xn(n.frameHeight) ?? Xn(n.height), o = Xn(n.intersectionRatio), s = dc(n.visibleByIntersectionObserver) ?? dc(n.isVisible) ?? dc(n.visible), a = Xn(n.opacity), c = j3(n.pointerEvents), l = Cr(t.sampledAt) ?? Cr(t.measuredAt) ?? Cr(t.timestamp) ?? Cr(n.sampledAt) ?? Cr(n.measuredAt) ?? Cr(n.timestamp);
  if (r === void 0 || i === void 0 || o === void 0 || s === void 0 || a === void 0 || c === void 0 || l === void 0)
    return;
  const d = Date.now();
  if (!(l > d + K3))
    return {
      frameWidth: r,
      frameHeight: i,
      intersectionRatio: o,
      visibleByIntersectionObserver: s,
      opacity: a,
      pointerEvents: c,
      ageMs: Math.max(0, d - l)
    };
}
function fm(e) {
  const t = e.visibilityTarget ?? document.body ?? document.documentElement;
  let n = { ratio: 0, visible: !1 }, r = !1, i = !1, o, s;
  const a = () => ({
    documentVisible: document.visibilityState === "visible",
    documentFocused: typeof document.hasFocus == "function" ? document.hasFocus() : !1,
    frameWidth: window.innerWidth,
    frameHeight: window.innerHeight,
    intersectionRatio: n.ratio,
    visibleByIntersectionObserver: n.visible,
    uiShowPending: e.uiShowPending(),
    embedded: window.parent !== window,
    parent: V3(e.parentSurface?.())
  }), c = (h) => {
    const y = a(), w = F3(y, { requireFocus: h });
    if (!w.ok) throw new S(w.code, w.detail, !0);
    if (e.requireParentSurface && y.embedded && (w.warnings?.length ?? 0) > 0)
      throw new S("sandbox_not_visible", w.warnings[0], !0);
    for (const m of w.warnings ?? []) console.warn(`[vault-sandbox] Confirm surface advisory: ${m}`);
  }, l = () => c(!0), d = new Promise((h, y) => {
    o = h, s = y;
  }), u = () => {
    if (!(i || r)) {
      i = !0;
      try {
        c(!1), o();
      } catch (h) {
        s(h);
      }
    }
  }, f = typeof IntersectionObserver > "u" ? null : new IntersectionObserver(
    (h) => {
      const y = h[0], w = y?.isVisible;
      n = y ? {
        ratio: y.intersectionRatio,
        visible: w === void 0 ? y.intersectionRatio >= 0.99 : w === !0
      } : { ratio: 0, visible: !1 }, u();
    },
    {
      threshold: [0, 0.99, 1],
      trackVisibility: !0,
      delay: 100
    }
  );
  f?.observe(t);
  const p = setTimeout(u, 250);
  return {
    ready: d,
    assertCurrent: l,
    dispose: () => {
      r || (r = !0, clearTimeout(p), f?.disconnect());
    }
  };
}
function pm(e) {
  const t = e.tier === "R2" && e.policy.strictApprovals ? "R3" : e.tier, n = e.vaultState !== "unlocked";
  return t === "R1" ? {
    tier: e.tier,
    effectiveTier: t,
    confirm: !1,
    passkey: n ? "unlock" : "none",
    renewOnSuccess: !0
  } : n ? {
    tier: e.tier,
    effectiveTier: t,
    confirm: !0,
    passkey: "unlock",
    renewOnSuccess: t !== "R3"
  } : {
    tier: e.tier,
    effectiveTier: t,
    confirm: !0,
    passkey: t === "R3" ? "uv" : "none",
    renewOnSuccess: t !== "R3"
  };
}
async function q3(e) {
  let t = new TextEncoder().encode(e.value);
  try {
    const n = { name: e.name, kind: "static" }, r = await Kl(t, e.vmk, n);
    return { envelope: Fl(r, e.wrapMeta, n) };
  } finally {
    t?.fill(0), t = void 0;
  }
}
async function W3(e) {
  const t = ci(e.curve), n = I2(t);
  let r = n.privateKey;
  try {
    const i = {
      name: e.name,
      kind: "keypair",
      publicKey: n.publicKey,
      ...t === "ed25519" ? { curve: t } : {}
    }, o = await Kl(r, e.vmk, i);
    return {
      envelope: Fl(o, e.wrapMeta, i),
      publicKey: n.publicKey,
      addresses: t === "ed25519" ? { solana: P2(n.publicKey) } : pa(n.publicKey)
    };
  } finally {
    r?.fill(0), r = void 0;
  }
}
function Od(e) {
  return (e?.kind ?? "static") === "static";
}
function G3(e, t) {
  if (typeof e != "object" || e === null) throw new S("invalid_payload", "approveRelease item must be an object");
  const n = e;
  return {
    material: t(n.material),
    context: sd(n.context)
  };
}
function hm(e) {
  const t = e[0]?.context.display;
  if (!t) throw new S("invalid_payload", "approveRelease requires at least one item");
  if (e[0].context.purpose !== "agent-deliver") throw new S("invalid_context", "approveRelease only accepts agent-deliver contexts");
  const n = df(e[0].context), r = ep(e[0].context);
  for (const s of e) {
    if (s.context.purpose !== "agent-deliver") throw new S("invalid_context", "approveRelease only accepts agent-deliver contexts");
    if (df(s.context) !== n)
      throw new S("invalid_context", "approveRelease batch contexts must share one signed display block");
    if (ep(s.context) !== r)
      throw new S("invalid_context", "approveRelease batch contexts must share one signed recipient");
  }
  const i = new Set(t.secrets.map((s) => `${s.name}:${s.kind}`));
  for (const s of e) {
    const { recordMetadata: a } = Vn(s.material.envelope), c = a?.kind ?? "static";
    if (!i.has(`${s.material.name}:${c}`))
      throw new S("invalid_context", "signed display block does not cover every release item");
  }
  const o = e[0].context;
  return {
    display: t,
    recipient: {
      agentFingerprint: o.agent?.fingerprint,
      grantId: o.grantId
    }
  };
}
function ep(e) {
  if (!e.grantId) throw new S("invalid_context", "agent delivery context is missing grantId");
  if (!e.agent) throw new S("invalid_context", "agent delivery context is missing agent key");
  return ye({ agent: e.agent, grantId: e.grantId });
}
async function Z3(e) {
  if (e.items.length === 0) throw new S("invalid_payload", "approveRelease requires at least one item");
  const t = hm(e.items), n = await Bs(e.wrapMeta, e.vmk), r = e.items.map((a) => a.context);
  for (const a of e.items)
    Ks({
      context: a.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: e.now
    });
  ti(r, e.now);
  const i = await eE(r);
  await e.confirm({
    ...t,
    challenge: i
  });
  const o = e.now ?? Date.now();
  for (const a of e.items)
    Ks({
      context: a.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: o
    });
  e.onApprovalAccepted?.(o), ti(r, o);
  const s = [];
  for (const a of e.items) {
    const { sealed: c, recordMetadata: l } = Vn(a.material.envelope);
    if (!Od(l)) throw new S("invalid_payload", "approveRelease requires static protected records");
    s.push(
      await _2(
        c,
        e.vmk,
        Qk(a.context),
        fa(a.material.name, l),
        await Jk(a.context, a.material.name)
      )
    );
  }
  return e.consumeReplayIds !== !1 && await Mi(r, o), { blindBoxes: s };
}
const tp = "vault-signing-policy-downgrade", Y3 = `avibe:vault:signing-policy-downgrade:v1
`, Dr = 65536, X3 = /^[A-Za-z0-9_-]{1,80}$/, np = ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"];
function ie(e) {
  throw new S("policy_context_invalid", e);
}
function Hn(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && ie(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && ie(`${n} has missing or unknown fields`), r;
}
function Xc(e, t) {
  return (typeof e != "string" || e.length === 0) && ie(`${t} must be a nonempty string`), e;
}
function uc(e, t) {
  return (typeof e != "string" || !X3.test(e)) && ie(`${t} is not a valid ID`), e;
}
function Nn(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && ie("noncanonical policy base64");
  const r = ve(e);
  return (r.length < t || r.length > n || le(r) !== e) && ie("policy base64 length or padding is invalid"), r;
}
const J3 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function Q3(e) {
  let t = 0n;
  for (const i of e) {
    const o = J3.indexOf(i);
    o < 0 && ie("invalid Base58 address"), t = t * 58n + BigInt(o);
  }
  const n = [];
  for (; t > 0n; )
    n.push(Number(t & 255n)), t >>= 8n;
  const r = /^1*/.exec(e)[0].length;
  return Uint8Array.from([...new Array(r).fill(0), ...n.reverse()]);
}
const rp = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
function ip(e, t, n) {
  (!e.startsWith(`bc1${rp[t]}`) || e.length !== (n === 20 ? 42 : 62)) && ie("invalid mainnet witness address");
  const r = [...e.slice(4, -6)].map((c) => {
    const l = rp.indexOf(c);
    return l < 0 && ie("invalid Bech32 address character"), l;
  });
  let i = 0, o = 0;
  const s = [];
  for (const c of r)
    i = (i << 5 | c) & 65535, o += 5, o >= 8 && (o -= 8, s.push(i >>> o & 255));
  (o >= 5 || (i & (1 << o) - 1) !== 0 || s.length !== n) && ie("noncanonical witness address padding");
  const a = Uint8Array.from(s);
  return Cc("bc", t, a) !== e && ie("invalid witness address checksum"), a;
}
function e5(e, t) {
  if (e === null) return null;
  const n = Xc(e, `addresses.${t}`);
  if (n.length > 128 && ie("policy address is too long"), t === "eth")
    (!/^0x[0-9a-fA-F]{40}$/.test(n) || `0x${Zw(n.slice(2))}` !== n) && ie("noncanonical EIP-55 address");
  else if (t === "btc_segwit") ip(n, 0, 20);
  else if (t === "btc_taproot") ip(n, 1, 32);
  else {
    const r = Q3(n);
    t === "solana" ? (r.length !== 32 || Ii(r) !== n) && ie("noncanonical Solana address") : (r.length !== 25 || r[0] !== 0 || Ww(r.slice(0, 21)) !== n) && ie("invalid mainnet P2PKH address");
  }
  return n;
}
function t5(e) {
  return Y3 + ye(e);
}
function wm(e) {
  return fe(new TextEncoder().encode(t5(e)));
}
function Kn(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || ie("invalid policy expiry"), n <= 0) throw new S("policy_context_expired", "policy context has expired", !0);
  if (n > 15e4) throw new S("policy_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function ym(e, t, n = Date.now(), r) {
  try {
    const i = JSON.stringify(e);
    (i === void 0 || i.length > Dr) && ie("policy context exceeds its size bound"), gr(e);
    const o = Hn(e, ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "change", "factors"], "context");
    (o.v !== 1 || o.purpose !== tp) && ie("unsupported policy context version or purpose"), (o.origin !== t.origin || o.rpId !== t.hostname) && ie("policy origin or RP does not match this sandbox");
    const s = Xc(o.expiresAt, "expiresAt"), a = Date.parse(s);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(s) || !Number.isFinite(a) || new Date(a).toISOString() !== s) && ie("policy expiry must be an exact UTC millisecond date"), Nn(o.nonce, 32, 32);
    const c = Hn(o.target, ["secretId", "name", "protection", "signerKind", "account", "accountName", "addresses", "identitySha256"], "target");
    c.protection !== "standard" && c.protection !== "protected" && ie("invalid protection tier"), c.signerKind !== "local" && c.signerKind !== "hd-seed" && ie("unsupported signer kind"), (typeof c.identitySha256 != "string" || !/^[0-9a-f]{64}$/.test(c.identitySha256)) && ie("invalid identity digest");
    const l = Hn(c.addresses, np, "addresses"), d = Object.fromEntries(np.map((w) => [w, e5(l[w], w)]));
    if (c.signerKind === "hd-seed")
      (c.protection !== "standard" || typeof c.account != "number" || !Number.isSafeInteger(c.account) || c.account < 0 || c.account > 19) && ie("invalid shared HD account"), c.accountName !== null && (typeof c.accountName != "string" || [...c.accountName].length < 1 || [...c.accountName].length > 80) && ie("invalid HD account name"), (d.eth === null || d.btc_taproot === null || d.solana === null || d.btc_legacy !== null || d.btc_segwit !== null) && ie("invalid shared HD address set");
    else {
      (c.account !== null || c.accountName !== null) && ie("ordinary keys cannot carry an HD account");
      const w = d.eth !== null && d.btc_legacy !== null && d.btc_segwit !== null && d.btc_taproot !== null && d.solana === null, m = d.solana !== null && d.eth === null && d.btc_legacy === null && d.btc_segwit === null && d.btc_taproot === null;
      !w && !m && ie("invalid ordinary key address set"), w && c.protection === "protected" && !F_(r) && ie("this sandbox build does not support every protected Bitcoin address type");
    }
    const u = Hn(o.change, ["field", "from", "to", "revision"], "change");
    (u.field !== "always_ask" || u.from !== !0 || u.to !== !1 || typeof u.revision != "string" || !/^(?:legacy|[0-9a-f]{32})$/.test(u.revision)) && ie("only true-to-false always_ask changes are supported"), (!Array.isArray(o.factors) || o.factors.length === 0) && ie("policy factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const h = o.factors.map((w) => {
      const m = Hn(w, ["factorId", "credentialId"], "factor"), g = uc(m.factorId, "factorId");
      Nn(m.credentialId, 1, 1023);
      const E = m.credentialId;
      return (g <= p || f.has(E)) && ie("policy factors must have unique credentials and sorted unique IDs"), p = g, f.add(E), { factorId: g, credentialId: E };
    }), y = {
      v: 1,
      purpose: tp,
      challengeId: uc(o.challengeId, "challengeId"),
      nonce: o.nonce,
      expiresAt: s,
      rpId: o.rpId,
      origin: o.origin,
      target: {
        secretId: uc(c.secretId, "secretId"),
        name: Xc(c.name, "name"),
        protection: c.protection,
        signerKind: c.signerKind,
        account: c.account,
        accountName: c.accountName,
        addresses: d,
        identitySha256: c.identitySha256
      },
      change: { field: "always_ask", from: !0, to: !1, revision: u.revision },
      factors: h
    };
    return new TextEncoder().encode(ye(y)).length > Dr && ie("policy context exceeds its UTF-8 size bound"), Kn(y, n), y;
  } catch (i) {
    if (i instanceof S) throw i;
    ie("policy context is not canonical JSON");
  }
}
function n5(e, t) {
  return ym(Hn(e, ["context"], "payload").context, t);
}
function r5(e) {
  const t = Kn(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new S("policy_context_expired", "policy context has expired", !0);
  return {
    challenge: new Uint8Array(wm(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({ type: "public-key", id: new Uint8Array(Nn(r.credentialId, 1, 1023)).buffer }))
  };
}
function op(e) {
  return le(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function Jc(e, t) {
  try {
    const n = Hn(e, ["id", "rawId", "type", "response"], "assertion"), r = Nn(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== op(r) || !t.factors.some((l) => l.credentialId === n.rawId)) && ie("assertion does not identify a frozen factor");
    const i = Hn(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = Nn(i.clientDataJSON, 1, Dr), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== op(wm(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && ie("assertion client data does not bind this policy context");
    const a = Nn(i.authenticatorData, 37, Dr), c = fe(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((l, d) => l === c[d])) && ie("assertion RP or UP/UV flags are invalid"), Nn(i.signature, 1, Dr), i.userHandle !== null && Nn(i.userHandle, 0, Dr), Kn(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof S && n.code !== "policy_context_invalid" ? n : new S("authorization_result_invalid", "invalid policy assertion");
  }
}
async function i5(e, t) {
  if (t.aborted) throw t.reason;
  const n = await navigator.credentials.get({ publicKey: r5(e), signal: t });
  if (t.aborted) throw t.reason;
  if (!n) throw new Error("passkey-cancelled");
  return Jc(fy(n), e);
}
function es(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new S("invalid_payload", "reveal material must be an object");
  return e;
}
function Mo(e) {
  if (typeof e != "string" || e.length === 0) throw new S("invalid_payload", "reveal material requires nonempty strings");
  return e;
}
function Zs(e) {
  return e && typeof e == "object" && (Object.values(e).forEach(Zs), Object.freeze(e)), e;
}
function o5(e) {
  const t = { ciphertext: e.ciphertext, nonce: e.nonce, wrap_meta: e.wrap_meta };
  return gr(t), Y(fe(new TextEncoder().encode(ye(t))));
}
function gm(e) {
  ad({ context: e.context, expectedPurpose: "reveal", secret: { name: e.material.name, kind: "static" } });
  const t = e.context.release, n = t?.envelopeHash;
  if (!t || t.name !== e.material.name || !n || typeof n != "object" || Array.isArray(n))
    throw new S("invalid_reveal_binding", "reveal approval does not bind this envelope");
  const r = n;
  if (Object.keys(r).length !== 2 || r.alg !== "sha256" || typeof r.digest != "string" || !/^[0-9a-f]{64}$/.test(r.digest) || r.digest !== o5(e.material.envelope))
    throw new S("invalid_reveal_binding", "reveal approval does not bind this envelope");
}
const s5 = /* @__PURE__ */ new Set(["material", "context", "fieldType"]), a5 = /* @__PURE__ */ new Set(["name", "envelope", "kind"]), c5 = /* @__PURE__ */ new Set(["ciphertext", "nonce", "wrap_meta"]);
function fc(e, t, n) {
  for (const r of Object.keys(e))
    if (!t.has(r)) throw new S("invalid_payload", `${n} has unknown fields`);
}
function l5(e) {
  gr(e);
  const t = es(structuredClone(e));
  fc(t, s5, "reveal request");
  const n = es(t.material);
  if (fc(n, a5, "reveal material"), n.kind !== void 0 && n.kind !== null && n.kind !== "static")
    throw new S("invalid_payload", "reveal material kind must be static");
  const r = es(n.envelope);
  fc(r, c5, "reveal envelope");
  let i;
  if (t.fieldType !== void 0) {
    if (t.fieldType !== "secret" && t.fieldType !== "totp")
      throw new S("invalid_payload", "reveal fieldType must be secret or totp");
    i = t.fieldType;
  }
  const o = Zs({
    material: { name: Mo(n.name), envelope: {
      ciphertext: Mo(r.ciphertext),
      nonce: Mo(r.nonce),
      wrap_meta: Mo(r.wrap_meta)
    } },
    context: sd(t.context),
    ...i !== void 0 ? { fieldType: i } : {}
  });
  return gm(o), o;
}
const Qc = 128, d5 = /^[A-Za-z_][A-Za-z0-9_]*$/, mm = /^[a-z][a-z0-9_]{0,63}$/;
function u5(e) {
  const t = e.indexOf("."), n = t < 0 ? e : e.slice(0, t), r = t < 0 ? null : e.slice(t + 1);
  if (!d5.test(n) || r !== null && !mm.test(r))
    throw new S("invalid_payload", "reveal record name is invalid");
  return { secret: n, field: r };
}
function f5(e) {
  gr(e);
  const t = es(e), n = !Object.hasOwn(t, "items");
  if (!n) {
    for (const c of Object.keys(t))
      if (c !== "items" && c !== "defaultFieldLabel") throw new S("invalid_payload", "reveal request has unknown fields");
  }
  const r = n ? [t] : t.items;
  if (!Array.isArray(r) || r.length < 1 || r.length > Qc)
    throw new S("invalid_payload", `reveal items must hold 1 to ${Qc} fields`);
  const i = n ? void 0 : t.defaultFieldLabel;
  if (i !== void 0 && (typeof i != "string" || !mm.test(i)))
    throw new S("invalid_payload", "reveal defaultFieldLabel is invalid");
  const o = /* @__PURE__ */ new Set();
  let s;
  const a = r.map((c) => {
    const l = l5(c), d = u5(l.material.name);
    if (s !== void 0 && d.secret !== s) throw new S("invalid_payload", "reveal items must belong to one secret");
    if (o.has(l.material.name)) throw new S("invalid_payload", "reveal items must be distinct fields");
    return s = d.secret, o.add(l.material.name), Zs({ ...l, field: d.field });
  });
  return Zs({ secret: s, items: a, ...i !== void 0 ? { defaultFieldLabel: i } : {} });
}
const sp = 30, ap = 6, cp = 300, p5 = 512, h5 = 4096;
function w5(e) {
  const t = e.trim().toUpperCase();
  if (t === "SHA1" || t === "SHA-1") return "SHA-1";
  if (t === "SHA256" || t === "SHA-256") return "SHA-256";
  if (t === "SHA512" || t === "SHA-512") return "SHA-512";
  throw new Error("unsupported TOTP algorithm");
}
function y5(e) {
  return e >= 65 && e <= 90 ? e - 65 : e >= 97 && e <= 122 ? e - 97 : e >= 50 && e <= 55 ? e - 50 + 26 : -1;
}
function lp(e) {
  const t = [];
  let n = !1;
  try {
    for (let l = 0; l < e.length; l += 1) {
      const d = e.charCodeAt(l);
      if (d === 32 || d === 45 || d === 9 || d === 13 || d === 10) continue;
      if (d === 61) {
        n = !0;
        continue;
      }
      if (n) throw new Error("invalid Base32 padding");
      const u = y5(d);
      if (u < 0) throw new Error("invalid Base32 character in TOTP secret");
      t.push(u);
    }
    if (t.length === 0) throw new Error("TOTP Base32 secret is empty");
    const r = t.length % 8;
    if (r === 1 || r === 3 || r === 6) throw new Error("invalid Base32 length");
    const i = Math.floor(t.length * 5 / 8);
    if (i === 0) throw new Error("TOTP Base32 secret decoded to zero bytes");
    if (i > p5) throw new Error("TOTP secret exceeds maximum length");
    const o = new Uint8Array(i);
    let s = 0, a = 0, c = 0;
    for (let l = 0; l < t.length; l += 1)
      a = a << 5 | t[l], c += 5, c >= 8 && (c -= 8, o[s++] = a >>> c & 255);
    return o.subarray(0, s);
  } finally {
    t.fill(0);
  }
}
function g5(e) {
  if (e.length > h5) throw new Error("TOTP seed input exceeds maximum length");
  const t = e.trim();
  if (!t) throw new Error("TOTP seed input is empty");
  if (t.slice(0, 10).toLowerCase() === "otpauth://") {
    const n = t.slice(10), r = n.indexOf("?");
    if (r < 0) throw new Error("otpauth URI is missing query parameters");
    if (n.slice(0, r).split("/")[0]?.toLowerCase() !== "totp") throw new Error("only otpauth://totp URIs are supported");
    const o = n.indexOf("#", r + 1), s = o >= 0 ? n.slice(r + 1, o) : n.slice(r + 1), a = new URLSearchParams(s), c = a.get("secret");
    if (!c) throw new Error("otpauth URI is missing secret parameter");
    const l = a.get("algorithm"), d = l && l.trim() ? w5(l) : "SHA-1", u = a.get("digits");
    let f = ap;
    if (u !== null && u.trim() !== "") {
      const y = Number(u.trim());
      if (y !== 6 && y !== 8) throw new Error("TOTP digits must be 6 or 8");
      f = y;
    }
    const p = a.get("period");
    let h = sp;
    if (p !== null && p.trim() !== "") {
      const y = Number(p.trim());
      if (!Number.isInteger(y) || y < 1 || y > cp)
        throw new Error(`TOTP period must be between 1 and ${cp} seconds`);
      h = y;
    }
    return {
      secret: lp(c),
      algorithm: d,
      digits: f,
      period: h
    };
  }
  return {
    secret: lp(t),
    algorithm: "SHA-1",
    digits: ap,
    period: sp
  };
}
function m5(e) {
  e?.secret.fill(0);
}
function b5(e) {
  const t = Math.floor(e.length / 2);
  return t > 0 ? `${e.slice(0, t)} ${e.slice(t)}` : e;
}
async function pc(e, t) {
  if (!Number.isFinite(t) || t < 0)
    throw new Error("TOTP timestamp must be a non-negative finite number");
  const n = Math.floor(t), r = BigInt(Math.floor(n / e.period)), i = new ArrayBuffer(8);
  new DataView(i).setBigUint64(0, r, !1);
  const o = new Uint8Array(e.secret.byteLength);
  o.set(e.secret);
  let s;
  try {
    const a = await crypto.subtle.importKey(
      "raw",
      o,
      { name: "HMAC", hash: { name: e.algorithm } },
      !1,
      ["sign"]
    ), c = await crypto.subtle.sign("HMAC", a, i);
    s = new Uint8Array(c);
    const l = s[s.length - 1] & 15, d = (s[l] & 127) << 24 | (s[l + 1] & 255) << 16 | (s[l + 2] & 255) << 8 | s[l + 3] & 255, u = 10 ** e.digits, f = String((d >>> 0) % u).padStart(e.digits, "0"), p = e.period - n % e.period;
    return {
      code: f,
      period: e.period,
      remainingSeconds: p,
      expiresAtUnix: n + p
    };
  } finally {
    o.fill(0), s?.fill(0);
  }
}
const v5 = "••••••••";
function Ko(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function x5(e) {
  return dn(async (t) => {
    const n = [], r = [], i = [];
    try {
      if (t.aborted) throw Ko(t);
      if (e.abortSignal?.aborted) throw Ko(e.abortSignal);
      const o = e.rows.length === 1, s = e.rows.length > 0 && e.rows.every((g) => g.fieldType === "totp"), a = eo(
        s ? "plaintext.totpTitle" : "plaintext.title",
        me(e.name),
        s ? "plaintext.totpBody" : "plaintext.body"
      ), c = document.createElement("div");
      c.className = "secret-rows";
      const l = zs();
      l.classList.add("secret-status"), l.setAttribute("role", "status");
      const d = (g) => {
        if (g === null) {
          l.textContent = "";
          return;
        }
        J(l, g);
      }, u = e.clipboard ?? ((g) => navigator.clipboard.writeText(g)), f = [];
      let p = !1, h = !1;
      const y = /* @__PURE__ */ new Set(), w = (g) => new TextDecoder().decode(g.value);
      for (const g of e.rows) {
        const E = document.createElement("div");
        E.className = "secret-row";
        const O = g.label ?? Z("plaintext.valueLabel"), B = document.createElement("span");
        B.className = "secret-row-label", B.textContent = O;
        const L = document.createElement("div");
        if (L.className = "secret-row-actions", g.fieldType === "totp") {
          const x = document.createElement("div");
          x.className = "secret-row-totp";
          let k = null;
          try {
            k = g5(w(g)), n.push(k);
          } catch {
            k = null;
          } finally {
            g.value.fill(0);
          }
          const v = dt("plaintext.copy");
          if (v.classList.add("secondary", "secret-row-button"), v.setAttribute("aria-label", Z("plaintext.copyRow", { label: O })), k) {
            const b = k, _ = document.createElement("span");
            _.className = "secret-row-totp-code";
            const P = document.createElement("span");
            P.className = "secret-row-totp-timer", x.append(_, P);
            let A = null, I = null, $ = null, C = null, U = "", F = -1;
            i.push(() => {
              A = null, I = null, $ = null, C = null;
            });
            const D = (M) => {
              const W = Math.floor(M / b.period);
              return A && A.counter === W && M < A.expiresAtUnix ? A : I && I.counter === W && M < I.expiresAtUnix ? (A = I, I = null, A) : null;
            }, K = (M, W) => {
              if (p) return;
              M.code !== U && (U = M.code, _.textContent = b5(M.code));
              const G = Math.max(1, M.expiresAtUnix - W);
              G !== F && (F = G, P.textContent = Z("plaintext.totpCountdown", { seconds: G }), G <= 5 ? P.classList.add("secret-row-totp-timer-urgent") : P.classList.remove("secret-row-totp-timer-urgent"));
              const re = M.counter + 1;
              !I && C !== re && (C = re, pc(b, M.expiresAtUnix).then(
                (ne) => {
                  p || (I = { counter: re, code: ne.code, expiresAtUnix: ne.expiresAtUnix });
                },
                () => {
                  C === re && (C = null);
                }
              ));
            }, j = () => {
              if (p) return;
              const M = Math.floor(Date.now() / 1e3), W = D(M);
              if (W) {
                K(W, M);
                return;
              }
              const G = Math.floor(M / b.period);
              $ !== G && ($ = G, pc(b, M).then((re) => {
                p || (A = { counter: G, code: re.code, expiresAtUnix: re.expiresAtUnix }, I = null, C = null, K(A, Math.floor(Date.now() / 1e3)));
              }, () => {
                p || ($ === G && ($ = null), _.textContent = "", P.textContent = Z("plaintext.totpInvalid"));
              }));
            };
            j(), r.push(setInterval(j, 500));
            let q = !g.prepareCopy;
            f.push({ node: v, reset: () => {
              J(v, "plaintext.copy"), v.setAttribute("aria-label", Z("plaintext.copyRow", { label: O }));
            } }), v.addEventListener("click", () => {
              if (p || h) return;
              h = !0, v.disabled = !0;
              const M = new AbortController();
              y.add(M);
              const W = () => {
                if (!(M.signal.aborted || p)) {
                  g.prepareCopy && (q = !1);
                  for (const re of f) re.reset();
                  J(v, "plaintext.copied"), v.setAttribute("aria-label", Z("plaintext.copiedRow", { label: O })), d(null);
                }
              };
              let G;
              if (g.prepareCopy && !q)
                G = g.prepareCopy(M.signal).then(() => {
                  M.signal.aborted || p || (q = !0, d(o ? "plaintext.copyReady" : $e("plaintext.copyReadyRow", { label: O })));
                });
              else {
                const re = D(Math.floor(Date.now() / 1e3));
                re ? G = u(re.code).then(W) : G = pc(b, Math.floor(Date.now() / 1e3)).then((ne) => {
                  if (!(M.signal.aborted || p))
                    return u(ne.code);
                }).then(W);
              }
              G.then(
                () => {
                },
                () => {
                  !M.signal.aborted && !p && d("plaintext.copyFailed");
                }
              ).finally(() => {
                y.delete(M), h = !1, p || (v.disabled = !1);
              });
            });
          } else {
            const b = document.createElement("span");
            b.className = "secret-row-totp-invalid", b.textContent = Z("plaintext.totpInvalid"), x.append(b), v.disabled = !0;
          }
          L.append(v), E.append(B, x, L), c.append(E);
          continue;
        }
        const H = document.createElement("pre");
        H.className = "secret-row-value plaintext";
        let R = o;
        const T = () => {
          if (H.textContent = "", R) {
            H.textContent = w(g), H.classList.remove("secret-row-hidden");
            return;
          }
          const x = document.createElement("span");
          x.setAttribute("aria-hidden", "true"), x.textContent = v5;
          const k = document.createElement("span");
          k.className = "secret-row-spoken", k.textContent = Z("plaintext.hiddenValue"), H.append(x, k), H.classList.add("secret-row-hidden");
        };
        if (T(), !o) {
          const x = dt("plaintext.show");
          x.classList.add("secondary", "secret-row-button"), x.setAttribute("aria-label", Z("plaintext.showRow", { label: O })), x.addEventListener("click", () => {
            p || (R = !R, T(), J(x, R ? "plaintext.hide" : "plaintext.show"), x.setAttribute("aria-label", Z(R ? "plaintext.hideRow" : "plaintext.showRow", { label: O })));
          }), L.append(x);
        }
        const N = dt("plaintext.copy");
        N.classList.add("secondary", "secret-row-button"), N.setAttribute("aria-label", Z("plaintext.copyRow", { label: O }));
        let z = !g.prepareCopy;
        f.push({ node: N, reset: () => {
          J(N, "plaintext.copy"), N.setAttribute("aria-label", Z("plaintext.copyRow", { label: O }));
        } }), N.addEventListener("click", () => {
          if (p || h) return;
          h = !0, N.disabled = !0;
          const x = new AbortController();
          y.add(x), (g.prepareCopy && !z ? g.prepareCopy(x.signal).then(() => {
            x.signal.aborted || p || (z = !0, d(o ? "plaintext.copyReady" : $e("plaintext.copyReadyRow", { label: O })));
          }) : u(w(g)).then(() => {
            if (!(x.signal.aborted || p)) {
              g.prepareCopy && (z = !1);
              for (const v of f) v.reset();
              J(N, "plaintext.copied"), N.setAttribute("aria-label", Z("plaintext.copiedRow", { label: O })), d(null);
            }
          })).then(
            () => {
            },
            () => {
              !x.signal.aborted && !p && d("plaintext.copyFailed");
            }
          ).finally(() => {
            y.delete(x), h = !1, p || (N.disabled = !1);
          });
        }), L.append(N), E.append(B, H, L), c.append(E);
      }
      const m = dt("common.done");
      te(a.card, c), te(a.card, l), te(a.card, m), await new Promise((g, E) => {
        const O = (H) => {
          if (!p) {
            p = !0;
            for (const R of y) R.abort(new Error("operation-superseded"));
            t.removeEventListener("abort", B), e.abortSignal?.removeEventListener("abort", L), H();
          }
        }, B = () => O(() => E(Ko(t))), L = () => O(() => E(Ko(e.abortSignal)));
        t.addEventListener("abort", B, { once: !0 }), e.abortSignal?.addEventListener("abort", L, { once: !0 }), m.addEventListener("click", () => O(g), { once: !0 });
      });
    } finally {
      for (const o of r) clearInterval(o);
      for (const o of i) o();
      for (const o of n) m5(o);
      for (const o of e.rows) o.value.fill(0);
      ma();
    }
  });
}
function bm(e) {
  const t = Es(e);
  if (t.v !== 1 || !Array.isArray(t.copies) || t.copies.length === 0 || ["record_meta", "dek_nonce", "wrapped_dek"].some((n) => Object.hasOwn(t, n)) || t.scheme !== void 0 && t.scheme !== "machine-aesgcm-v1") throw new Error("protected HD requires an existing base/root wrap");
  for (const n of t.copies) {
    const r = Et(n);
    if (r.kind !== "passkey" || r.kdf !== "webauthn-prf-hkdf-sha256" || r.credential_id !== void 0 && (typeof r.credential_id != "string" || r.credential_id.length === 0)) throw new Error("invalid protected HD passkey copy");
    or(r.prf_salt, [32]), or(r.nonce, [12]), or(r.wrapped, [48]);
  }
  return e;
}
function dp(e) {
  const t = Es(e);
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return ye(t);
}
function vm(e, t, n) {
  const r = Et(e);
  Ut(r, ["envelope", "accounts", "expectedAccount0"]);
  const i = Et(r.envelope);
  if (Ut(i, ["ciphertext", "nonce", "wrap_meta"]), typeof i.ciphertext != "string" || typeof i.nonce != "string" || typeof i.wrap_meta != "string") throw new Error("invalid protected HD envelope");
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(t)) throw new Error("invalid protected HD name");
  const o = i, s = Vn(o);
  if (s.recordMetadata?.kind !== "hd-seed" || dp(o.wrap_meta) !== dp(n)) throw new Error("protected HD result root mismatch");
  const a = sa({ kind: "hd-seed", profile: vs, accounts: r.accounts });
  if (ye(a) !== ye(s.recordMetadata)) throw new Error("protected HD result table mismatch");
  const c = Et(r.expectedAccount0);
  Ut(c, ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"]);
  const l = Hl(a.accounts[0]);
  if (ye(c) !== ye(l)) throw new Error("protected HD result account0 mismatch");
  return { envelope: { ...o }, accounts: a.accounts, expectedAccount0: l };
}
async function k5(e) {
  e.assertCurrent(), bm(e.wrapMeta);
  const t = Cw(e.words, e.passphrase);
  let n, r, i;
  try {
    const o = Oc(t.seed);
    e.assertCurrent();
    const s = { kind: "hd-seed", profile: vs, accounts: o }, a = fa(e.name, s);
    n = Mx(t);
    const c = await Kl(n, e.vmk, a);
    e.assertCurrent();
    const d = { envelope: Fl(c, e.wrapMeta, a), accounts: o, expectedAccount0: Hl(o[0]) };
    r = await li(c, e.vmk, a), e.assertCurrent(), i = $w(r);
    const u = (p, h) => p.length === h.length && p.every((y, w) => y === h[w]);
    if (!u(i.entropy, t.entropy) || !u(i.seed, t.seed) || i.passphraseRequired !== t.passphraseRequired || ye(Oc(i.seed)) !== ye(o)) throw new Error("protected HD creation reopen mismatch");
    const f = vm(d, e.name, e.wrapMeta);
    return e.assertCurrent(), f;
  } finally {
    n?.fill(0), r?.fill(0), ks(i), ks(t);
  }
}
const xm = 21e5;
function km(e) {
  try {
    const t = Et(e);
    if (Ut(t, ["name", "mode", "wrapMeta"]), typeof t.name != "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(t.name) || t.mode !== "create" && t.mode !== "import") throw new Error("invalid protected HD name/mode");
    return { name: t.name, mode: t.mode, wrapMeta: bm(t.wrapMeta) };
  } catch {
    throw new S("invalid_payload", "sealHdWallet requires only name, create/import mode and an existing base root");
  }
}
function wr(e) {
  const t = e.deadlineAt - Date.now();
  if (!Number.isSafeInteger(e.deadlineAt) || t <= 0 || t > xm) throw new S("authorization_window_timeout", "protected HD window expired", !0);
  return t;
}
function E5(e) {
  const t = Et(e);
  if (Ut(t, ["kind", "name", "mode", "wrapMeta", "deadlineAt"]), t.kind !== "protected-hd-wallet" || typeof t.deadlineAt != "number") throw new S("invalid_payload", "invalid protected HD window request");
  const r = { ...km({ name: t.name, mode: t.mode, wrapMeta: t.wrapMeta }), kind: "protected-hd-wallet", deadlineAt: t.deadlineAt };
  return wr(r), Object.freeze(r);
}
function Ys(e, t) {
  try {
    const n = Et(e);
    if (Ut(n, ["kind", "envelope", "accounts", "expectedAccount0"]), n.kind !== "sealed-hd-wallet") throw new Error("invalid result kind");
    return wr(t), { kind: "sealed-hd-wallet", ...vm({ envelope: n.envelope, accounts: n.accounts, expectedAccount0: n.expectedAccount0 }, t.name, t.wrapMeta) };
  } catch (n) {
    throw n instanceof S ? n : new S("authorization_result_invalid", "protected HD result is invalid");
  }
}
async function A5(e, t, n) {
  const r = new AbortController(), i = () => t.reason instanceof Error ? t.reason : new S("authorization_cancelled", "protected HD operation cancelled", !0), o = () => r.abort(i());
  t.addEventListener("abort", o, { once: !0 }), t.aborted && o();
  const s = () => {
    if (r.signal.aborted) throw r.signal.reason;
    wr(e);
  };
  let a, c;
  const l = (d) => c ? Promise.reject(new S("authorization_result_invalid", "protected HD wallet is already being sealed")) : (c = (async () => {
    let u, f, p, h = [];
    try {
      s(), h = ua(e.wrapMeta);
      const y = await ga(h, Ft(), r.signal);
      u = y.prfOutput, f = y.prfSalt, s(), p = await Uw(e.wrapMeta, { kind: "passkey", prfOutput: u, prfSalt: f }), s();
      const w = await k5({ name: e.name, words: d.words, passphrase: d.passphrase, vmk: p, wrapMeta: e.wrapMeta, assertCurrent: s });
      if (s(), ye(w.accounts) !== ye(d.reviewedAccounts)) throw new S("authorization_result_invalid", "protected HD reviewed account table changed");
      a = Ys({ kind: "sealed-hd-wallet", ...w }, e);
    } finally {
      u?.fill(0), f?.fill(0), p?.fill(0), h.forEach((y) => y.prfSalt.fill(0)), d.words = "", d.passphrase = "", d.reviewedAccounts = [];
    }
  })(), c);
  try {
    if (s(), await n(e, r.signal, l), c && await c, s(), !a) throw new S("authorization_result_invalid", "protected HD wallet was not sealed");
    return Ys(a, e);
  } catch (d) {
    throw r.abort(d), c && await c.catch(() => {
    }), d;
  } finally {
    t.removeEventListener("abort", o);
  }
}
const S5 = [12, 15, 18, 21, 24];
function el(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean);
}
const _5 = new Set(ai);
function I5(e, t = 3) {
  for (let n = Math.min(4, e.length); n >= 1; n -= 1) {
    const r = e.slice(0, n), i = ai.filter((o) => o.startsWith(r));
    if (i.length > 0) return i.slice(0, t);
  }
  return [];
}
function up(e) {
  const t = el(e);
  if (t.length === 0) return { ok: !1, reason: "empty" };
  const n = t.findIndex((r) => !_5.has(r));
  return n >= 0 ? { ok: !1, reason: "unknown-word", position: n + 1, word: t[n], suggestions: I5(t[n]) } : S5.includes(t.length) ? Nx(t.join(" "), ai) ? { ok: !0, words: t } : { ok: !1, reason: "checksum" } : { ok: !1, reason: "count", count: t.length };
}
function T5(e, t = Math.random) {
  const n = /* @__PURE__ */ new Set();
  for (; n.size < 3; ) n.add(1 + Math.floor(t() * e.length));
  const r = [...n].sort((c, l) => c - l), i = new Set(r.map((c) => e[c - 1])), o = new Set(i), s = (c) => {
    const l = c.filter((u) => !o.has(u));
    if (l.length === 0) return null;
    const d = l[Math.floor(t() * l.length)];
    return o.add(d), d;
  }, a = [...new Set(e)];
  return r.map((c) => {
    const l = e[c - 1], d = [];
    for (; d.length < 2; ) d.push(s(a) ?? s(ai));
    const u = [l, ...d];
    for (let f = u.length - 1; f > 0; f -= 1) {
      const p = Math.floor(t() * (f + 1));
      [u[f], u[p]] = [u[p], u[f]];
    }
    return { position: c, options: u, answer: l };
  });
}
const fp = (e, t) => e.every((n) => t[n.position] === n.answer);
async function B5(e, t) {
  if (!t()) return !1;
  try {
    if (navigator.clipboard?.writeText)
      return await navigator.clipboard.writeText(e), !0;
  } catch {
  }
  if (!t()) return !1;
  const n = document.createElement("textarea");
  n.value = e, n.setAttribute("readonly", ""), n.style.cssText = "position:fixed;top:0;left:0;opacity:0;pointer-events:none";
  const r = document.activeElement instanceof HTMLElement ? document.activeElement : null, i = document.getSelection?.(), o = i && i.rangeCount > 0 ? i.getRangeAt(0) : null;
  try {
    return document.body.append(n), n.focus(), n.select(), n.setSelectionRange(0, n.value.length), document.execCommand("copy") === !0;
  } catch {
    return !1;
  } finally {
    if (n.value = "", n.remove(), t())
      try {
        i?.removeAllRanges(), o && i?.addRange(o), r?.focus();
      } catch {
      }
  }
}
function P5() {
  const e = new Uint32Array(1);
  return crypto.getRandomValues(e), e[0] / 2 ** 32;
}
function $5(e, t = P5) {
  return T5(e, t);
}
function X(e, t, n) {
  const r = document.createElement(e);
  return r.className = `${t} dynamic`, n !== void 0 && J(r, n), r;
}
function Em(e) {
  const t = document.createElement(e);
  return t.className = e === "textarea" ? "field textarea" : "field", t.setAttribute("autocomplete", "off"), t.setAttribute("autocapitalize", "off"), t.setAttribute("autocorrect", "off"), t.setAttribute("spellcheck", "false"), t instanceof HTMLInputElement && (t.type = "password"), t;
}
const Xs = "http://www.w3.org/2000/svg", O5 = ["M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0", "M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0"], C5 = [
  "M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49",
  "M14.084 14.158a3 3 0 0 1-4.242-4.242",
  "M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143",
  "m2 2 20 20"
];
function R5(e) {
  const t = document.createElementNS(Xs, "svg"), n = {
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "2",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true"
  };
  for (const [r, i] of Object.entries(n)) t.setAttribute(r, i);
  for (const r of e ? C5 : O5) {
    const i = document.createElementNS(Xs, "path");
    i.setAttribute("d", r), t.append(i);
  }
  return t;
}
function L5(e) {
  const t = document.createElementNS(Xs, "svg");
  for (const [r, i] of Object.entries({ viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round" })) t.setAttribute(r, i);
  const n = document.createElementNS(Xs, "path");
  return n.setAttribute("d", e ? "m6 9 6 6 6-6" : "m9 18 6-6-6-6"), t.append(n), t;
}
let H5 = 0;
function hc(e) {
  const t = X("div", "hd-field"), n = `hd-passphrase-${++H5}`, r = X("label", "hd-field-label", e);
  r.htmlFor = n;
  const i = X("div", "hd-secret-row"), o = Em("input");
  o.id = n;
  const s = document.createElement("button");
  s.type = "button", s.className = "hd-reveal", s.setAttribute("aria-controls", n);
  const a = X("span", "hd-reveal-label"), c = (l) => {
    o.type = l ? "text" : "password", s.setAttribute("aria-pressed", String(l)), J(a, l ? "hd.hideValue" : "hd.showValue"), s.textContent = "", s.append(R5(l), a);
  };
  return s.addEventListener("click", () => c(o.type === "password")), c(!1), i.append(o, s), t.append(r, i), { wrap: t, input: o, toggle: s, hide: () => c(!1) };
}
function N5(e, t, n) {
  return t === "" || !n && t.length < e.length ? "hint" : e === t ? "match" : "mismatch";
}
function Rr(e, ...t) {
  const n = X("div", `hd-notice hd-notice-${e}`);
  return n.setAttribute("role", e === "error" ? "alert" : "note"), t.forEach((r, i) => n.append(X("span", i === 0 && t.length > 1 ? "hd-notice-lead" : "hd-notice-text", r))), n;
}
function wc(e) {
  const t = X("ol", "hd-stepper");
  return Am(t, "hd.stepsLabel"), ["hd.stepSetup", "hd.stepBackup", "hd.stepCheck"].forEach((n, r) => {
    const i = r + 1, o = document.createElement("li");
    o.className = i < e ? "done" : i === e ? "current" : "", i === e && o.setAttribute("aria-current", "step");
    const s = document.createElement("span");
    s.className = "hd-step-dot", s.textContent = i < e ? "✓" : String(i);
    const a = document.createElement("span");
    a.className = "hd-step-name", J(a, n), o.append(s, a), t.append(o);
  }), t;
}
function Am(e, t) {
  const n = document.createElement("span");
  J(n, t), e.setAttribute("aria-label", n.textContent ?? "");
}
function pp(e, t, n) {
  const r = X("div", "hd-fold"), i = document.createElement("button");
  i.type = "button", i.className = "hd-fold-header";
  const o = X("span", "hd-fold-chevron");
  o.setAttribute("aria-hidden", "true");
  const s = X("span", "hd-fold-title", e), a = X("span", "hd-fold-hint");
  i.append(o, s, a);
  const c = X("div", "hd-fold-body"), l = () => {
    i.setAttribute("aria-expanded", String(n)), o.textContent = "", o.append(L5(n)), c.hidden = !n, a.hidden = n, J(a, n ? me("") : t());
  };
  return i.addEventListener("click", () => {
    n = !n, l();
  }), l(), r.append(i, c), { wrap: r, body: c, refresh: l };
}
function hp(e, t = {}) {
  const n = X("ol", "hd-words");
  return Am(n, "hd.stepBackup"), t.hidden && (n.classList.add("hd-words-hidden"), n.setAttribute("aria-hidden", "true")), e.forEach((r, i) => {
    const o = document.createElement("li");
    t.bad === i && (o.className = "bad");
    const s = document.createElement("span");
    s.className = "hd-word-index", s.textContent = String(i + 1);
    const a = document.createElement("span");
    t.hidden ? J(a, "hd.hiddenWord") : a.textContent = r, o.append(s, a), n.append(o);
  }), n;
}
function U5(e) {
  const t = Hl(e), n = X("div", "hd-addresses"), r = [
    ["hd.reviewEvm", t.eth],
    ["hd.reviewBitcoin", t.btc_taproot],
    ["hd.reviewSolana", t.solana]
  ];
  for (const [i, o] of r) {
    const s = document.createElement("div");
    s.className = "hd-address";
    const a = document.createElement("span");
    a.className = "hd-address-label", J(a, i);
    const c = document.createElement("span");
    c.className = "hd-address-value", c.textContent = o, s.append(a, c), n.append(s);
  }
  return n;
}
function wp(e, t) {
  const n = Cw(e, t);
  try {
    return Oc(n.seed);
  } finally {
    ks(n);
  }
}
const D5 = 250, z5 = (e, t, n) => new Promise((r, i) => {
  const o = [];
  let s = [], a = "", c = "", l = "", d = [], u = {}, f = [], p = !1, h = !1, y = 0;
  const w = () => {
    for (const A of o.splice(0)) A();
  }, m = (A, I) => (w(), y += 1, eo(A, I)), g = (A) => {
    if (!p) {
      p = !0, t.removeEventListener("abort", E), w(), s = [], a = "", c = "", l = "";
      for (const I of d)
        I.answer = "", I.options.fill("");
      d = [], u = {}, f = [], ma(), A();
    }
  }, E = () => g(() => i(t.reason instanceof Error ? t.reason : new Error("operation-cancelled")));
  if (t.aborted) {
    E();
    return;
  }
  t.addEventListener("abort", E, { once: !0 });
  const O = "hd.title", B = me(e.name), L = (A, I, $ = !1, C = !1) => {
    const U = y;
    A.addEventListener("click", () => {
      if (!(p || U !== y || h && !C))
        try {
          I();
        } catch (F) {
          g(() => i(F));
        }
    }, { once: $ });
  }, H = (A, I, $ = "input") => {
    const C = y;
    A.addEventListener($, (U) => {
      if (!(p || C !== y || h))
        try {
          I(U);
        } catch (F) {
          g(() => i(F));
        }
    });
  }, R = (A) => {
    const I = dt(A);
    return I.classList.add("secondary"), I;
  }, T = () => {
    const A = R("common.cancel");
    return L(A, () => g(() => i(new Error("operation-cancelled"))), !0, !0), A;
  }, N = (A) => {
    o.push(() => {
      A.value = "";
    });
  }, z = (A) => {
    o.push(() => {
      A.textContent = "";
    });
  }, x = (A, I, $, C) => {
    if (h) return;
    h = !0;
    for (const F of ["input", "textarea", "button"])
      A.querySelectorAll(F).forEach((D) => {
        D !== I && (D.disabled = !0);
      });
    J($, "hd.working"), n(C).then(() => g(r), (F) => g(() => i(F)));
  }, k = () => {
    const A = () => !!(a || c);
    let I = !1;
    const $ = () => N5(a, c, I), C = () => {
      const M = $();
      return M === "mismatch" ? "hd.passphraseMismatch" : M === "match" ? "hd.passphraseMatch" : a !== c ? "hd.passphraseConfirmPending" : "hd.passphraseHint";
    }, U = pp("hd.passphraseTitle", () => a !== c ? C() : A() ? "hd.passphraseSet" : "hd.passphraseFolded", A()), F = hc("hd.passphraseLabel"), D = hc("hd.passphraseAgain");
    F.input.value = a, D.input.value = c;
    for (const M of [F, D])
      N(M.input), o.push(M.hide);
    const K = X("p", "hd-hint"), j = () => {
      c === "" && (I = !1);
      const M = $() === "mismatch";
      K.className = `hd-hint dynamic${M ? " hd-error" : $() === "match" ? " hd-ok" : ""}`, K.setAttribute("role", M ? "alert" : "status"), D.input.setAttribute("aria-invalid", String(M)), J(K, C());
    }, q = () => {
      I = !0, j();
    };
    return H(D.input, q, "blur"), H(D.input, (M) => {
      M.key === "Enter" && q();
    }, "keydown"), L(D.toggle, q), H(D.input, () => {
      I = !1, j();
    }, "focus"), U.body.append(X("p", "hd-hint", "hd.passphraseBody"), F.wrap, D.wrap, K), { wrap: U.wrap, fields: [F, D], refresh: j };
  }, v = () => {
    const A = m(O, B);
    te(A.card, wc(1)), te(A.card, X("p", "hd-hint", "hd.generateHint"));
    const I = k(), $ = dt("hd.generateCta"), C = () => {
      a = I.fields[0].input.value, c = I.fields[1].input.value, I.refresh(), $.disabled = a !== c;
    };
    I.fields.forEach((U) => H(U.input, C)), I.refresh(), $.disabled = a !== c, L($, () => {
      if (a === c) {
        if (s.length === 0) {
          const U = new Uint8Array(16);
          try {
            crypto.getRandomValues(U), s = Kx(U).split(" ");
          } finally {
            U.fill(0);
          }
        }
        d.length === 0 && (d = $5(s)), b();
      }
    }), te(A.card, I.wrap), te(A.card, $), te(A.card, T());
  }, b = () => {
    const A = m(O, B);
    te(A.card, wc(2)), te(A.card, X("p", "hd-step-title", $e("hd.backupTitle", { count: s.length }))), te(A.card, X("p", "hd-hint", "hd.backupBody"));
    const I = X("div", "hd-backup");
    z(I);
    let $ = !1;
    const C = (D) => {
      I.textContent = "";
      const K = X("div", "hd-words-frame");
      if (K.append(hp(s, { hidden: D })), D) {
        const G = X("div", "hd-reveal-overlay"), re = R($e("hd.backupShow", { count: s.length }));
        re.classList.add("hd-inline"), L(re, () => C(!1)), G.append(re, X("span", "hd-reveal-note", "hd.backupScreen")), K.append(G), I.append(K);
        return;
      }
      const j = X("div", "hd-word-tools"), q = R($ ? "hd.backupCopied" : "hd.backupCopy");
      q.classList.add("hd-inline");
      const M = y;
      L(q, () => {
        B5(s.join(" "), () => !p && M === y).then((G) => {
          !G || p || M !== y || ($ = !0, J(q, "hd.backupCopied"));
        }, () => {
        });
      });
      const W = R("hd.backupHide");
      W.classList.add("hd-inline"), L(W, () => C(!0)), j.append(q, W, X("span", "hd-hint", "hd.backupClipboard")), I.append(K, j);
    };
    C(!0), te(A.card, I), a && te(A.card, Rr("warning", "hd.passphraseBackupReminder")), te(A.card, Rr("note", "hd.backupAgentNote"));
    const U = R("hd.back");
    L(U, () => {
      u = {}, v();
    }, !0);
    const F = dt("hd.backupDone");
    L(F, () => _(), !0), te(A.card, F), te(A.card, U), te(A.card, T());
  }, _ = () => {
    const A = m(O, B);
    f = wp(s.join(" "), a), te(A.card, wc(3)), te(A.card, X("p", "hd-step-title", "hd.checkTitle")), te(A.card, X("p", "hd-hint", "hd.checkBody"));
    const I = X("div", "hd-problem"), $ = dt("hd.createCta");
    $.classList.add("hd-gated");
    const C = () => {
      const K = d.find((j) => u[j.position] && u[j.position] !== j.answer);
      I.textContent = "", K && I.append(Rr("error", $e("hd.checkWrong", { position: K.position }), $e("hd.checkWrongHint", { position: K.position }))), $.disabled = h || !fp(d, u);
    };
    for (const K of d) {
      const j = X("div", "hd-quiz");
      j.setAttribute("role", "radiogroup");
      const q = X("span", "hd-field-label", $e("hd.checkWord", { position: K.position }));
      q.id = `hd-quiz-${K.position}`, j.setAttribute("aria-labelledby", q.id), j.append(q);
      const M = K.options.map((W) => {
        const G = document.createElement("button");
        return G.type = "button", G.className = "hd-option", G.setAttribute("role", "radio"), G.setAttribute("aria-checked", "false"), G.textContent = W, L(G, () => {
          u = { ...u, [K.position]: W }, M.forEach((re) => {
            const ne = re === G;
            re.setAttribute("aria-checked", String(ne)), re.classList.remove("selected", "wrong"), ne && re.classList.add(W === K.answer ? "selected" : "wrong");
          }), C();
        }), G;
      });
      j.append(...M), z(j), te(A.card, j);
    }
    C();
    const U = zs(), F = R("hd.checkAgain"), D = T();
    L(F, () => {
      u = {}, f = [], b();
    }, !0), L($, () => {
      $.disabled || !fp(d, u) || x(A.card, D, U, { words: s.join(" "), passphrase: a, reviewedAccounts: f });
    }), te(A.card, I), te(A.card, X("p", "hd-hint", "hd.passkeyNote")), te(A.card, U), te(A.card, $), te(A.card, F), te(A.card, D);
  }, P = () => {
    const A = m(O, B);
    te(A.card, X("p", "hd-hint", "hd.importHint"));
    const I = X("label", "hd-field"), $ = X("span", "hd-field-label", "hd.importLabel"), C = Em("textarea");
    C.rows = 3;
    const U = document.createElement("span");
    J(U, "hd.importPlaceholder"), C.placeholder = U.textContent ?? "", C.value = l, N(C), I.append($, C);
    const F = X("div", "hd-import-words"), D = X("div", "hd-import-verdict"), K = X("div", "hd-import-passphrase"), j = X("div", "hd-preview");
    for (const _e of [F, D, j]) z(_e);
    const q = pp("hd.importPassphrase", () => "hd.importPassphraseFolded", !!a), M = hc("hd.passphraseLabel");
    M.input.value = a, N(M.input), o.push(M.hide), q.body.append(M.wrap, X("p", "hd-hint", "hd.importPassphraseHint")), K.append(q.wrap);
    const W = zs(), G = dt("hd.importCta"), re = T();
    G.classList.add("hd-gated");
    let ne = up(l), xe = null, Ze, fn = 0;
    o.push(() => {
      Ze !== void 0 && clearTimeout(Ze), Ze = void 0, fn += 1, xe = null;
    });
    const xr = () => ne.ok ? { words: Ow(ne.words.join(" ")), passphrase: a } : null, Dm = () => {
      D.textContent = "";
      const _e = el(l);
      if (F.textContent = "", _e.length > 0 ? F.append(hp(_e, { bad: !ne.ok && ne.reason === "unknown-word" ? ne.position - 1 : void 0 })) : F.append(X("p", "hd-hint", "hd.importLocal")), ne.ok)
        D.append(X("p", "hd-hint hd-ok", $e("hd.importOk", { count: ne.words.length })));
      else if (ne.reason === "unknown-word") {
        const pn = Rr(
          "error",
          $e("hd.importUnknown", { position: ne.position, word: ne.word }),
          ...ne.suggestions[0] ? [$e("hd.importDidYouMean", { word: ne.suggestions[0] })] : []
        );
        if (ne.suggestions.length > 0) {
          const hn = X("div", "hd-suggestions"), fi = ne.position;
          for (const Nd of ne.suggestions) {
            const Pa = R($e("hd.importUse", { word: Nd }));
            Pa.classList.add("hd-inline"), L(Pa, () => {
              l = el(l).map((zm, Mm) => Mm === fi - 1 ? Nd : zm).join(" "), C.value = l, Ba();
            }), hn.append(Pa);
          }
          pn.append(hn);
        }
        D.append(pn);
      } else ne.reason === "checksum" ? D.append(Rr("error", $e("hd.importChecksum", { count: _e.length }), "hd.importChecksumHint")) : ne.reason === "count" && D.append(Rr("error", $e("hd.importCount", { count: ne.count })));
      K.hidden = !ne.ok;
    }, Ld = () => {
      j.textContent = "";
      const _e = xr();
      if (G.disabled = h || !xe || !_e || xe.words !== _e.words || xe.passphrase !== _e.passphrase, !xe || G.disabled) return;
      const pn = X("div", "hd-preview-box"), hn = X("p", "hd-preview-title");
      hn.append(X("span", "hd-account-index", $e("hd.accountIndex", { account: 0 })), X("span", "", "hd.importPreviewTitle")), pn.append(hn, U5(xe.accounts[0]), X("p", "hd-hint", "hd.btcTaprootInfo"), X("p", "hd-hint", "hd.importPreviewHint")), j.append(pn);
    }, Hd = () => {
      Ze !== void 0 && clearTimeout(Ze), Ze = void 0, xe = null, fn += 1, Ld();
      const _e = xr();
      if (!_e) return;
      const pn = fn, hn = y;
      Ze = setTimeout(() => {
        if (Ze = void 0, !(p || hn !== y || pn !== fn))
          try {
            const fi = wp(_e.words, _e.passphrase);
            if (p || hn !== y || pn !== fn) return;
            xe = { ..._e, accounts: fi }, Ld();
          } catch (fi) {
            g(() => i(fi));
          }
      }, D5);
    }, Ba = () => {
      ne = up(l), Dm(), Hd();
    };
    H(C, () => {
      l = C.value, Ba();
    }), H(M.input, () => {
      a = M.input.value, Hd();
    }), L(G, () => {
      const _e = xr();
      G.disabled || !_e || !xe || xe.words !== _e.words || xe.passphrase !== _e.passphrase || x(A.card, re, W, { words: _e.words, passphrase: _e.passphrase, reviewedAccounts: xe.accounts });
    }), Ba(), te(A.card, I), te(A.card, F), te(A.card, D), te(A.card, K), te(A.card, j), te(A.card, X("p", "hd-hint", "hd.passkeyNote")), te(A.card, W), te(A.card, G), te(A.card, re);
  };
  try {
    e.mode === "create" ? v() : P();
  } catch (A) {
    g(() => i(A));
  }
}), Sm = `avibe-vault-setup:v1:${he.buildHash}:`, M5 = `avibe-vault-setup-result:${he.buildHash}:`, K5 = `avibe-vault-setup-error:${he.buildHash}:`, F5 = 300 * 1e3, _m = 300 * 1e3, yp = 30 * 1e3, j5 = 8 * 1e3, V5 = 5 * 1e3, q5 = 1500, Ke = new Vm();
let gp = !1;
function W5(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return (t.locale === "en" || t.locale === "zh") && (t.theme === "light" || t.theme === "dark");
}
function Im(e) {
  if (!W5(e))
    throw new S("invalid_payload", "appearance must include locale and theme");
  return e;
}
function G5(e) {
  return e == null ? null : Im(e);
}
function Sa(e) {
  const t = yk(e.locale);
  document.documentElement.setAttribute("data-theme", e.theme), t && vk();
}
function Tm() {
  const e = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
  return { locale: gk(), theme: e };
}
function Kt(e) {
  if (typeof e != "object" || e === null)
    throw new S("invalid_payload", "request payload must be an object");
  return e;
}
function Bm(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new S("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function Ce(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new S("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function Cd(e, t) {
  if (typeof e != "object" || e === null) throw new S("invalid_payload", `${t} must be an object`);
  return e;
}
function Z5(e) {
  const t = Cd(e, "envelope");
  return {
    ciphertext: Ce(t.ciphertext, "envelope.ciphertext"),
    nonce: Ce(t.nonce, "envelope.nonce"),
    wrap_meta: Ce(t.wrap_meta, "envelope.wrap_meta")
  };
}
function Y5(e) {
  const t = Cd(e, "material");
  return { name: Ce(t.name, "material.name"), envelope: Z5(t.envelope) };
}
function X5(e) {
  const t = e == null ? {} : Kt(e);
  return { wrapMeta: Bm(t.wrapMeta, "wrapMeta") };
}
function Pm(e) {
  const t = Kt(e), n = !!t.existingProtectedVault;
  if (n && t.rootMetadata !== void 0)
    throw new S("invalid_payload", "vault root metadata cannot be replaced during setup");
  const r = t.registrationSurface;
  if (r !== void 0 && r !== "top-level")
    throw new S("invalid_payload", "invalid setup registration surface");
  return {
    vaultUserHandle: Ce(t.vaultUserHandle, "vaultUserHandle"),
    displayName: Ce(t.displayName, "displayName"),
    existingProtectedVault: n,
    ...r === "top-level" ? { registrationSurface: r } : {},
    authzCreationOptions: t.authzCreationOptions,
    ...t.rootMetadata !== void 0 ? { rootMetadata: t.rootMetadata } : {},
    ...t.policy !== void 0 ? { policy: Yl(t.policy) } : {}
  };
}
function J5(e) {
  const t = Kt(e);
  return {
    wrapMeta: Ce(t.wrapMeta, "wrapMeta"),
    ...t.policy !== void 0 ? { policy: Yl(t.policy) } : {}
  };
}
function Q5(e) {
  const t = Kt(e);
  if (!Array.isArray(t.items) || t.items.length === 0)
    throw new S("invalid_payload", "approveRelease requires a non-empty items array");
  return { items: t.items.map((n) => G3(n, Y5)) };
}
function e6(e) {
  const t = Kt(e);
  if (t.operation !== "delete_secret") throw new S("invalid_payload", "deleteAuthzAssertion only supports delete_secret");
  return {
    challengeId: Ce(t.challengeId, "challengeId"),
    operation: "delete_secret",
    secretName: Ce(t.secretName, "secretName"),
    webauthn: t.webauthn
  };
}
function $m() {
  if (typeof crypto.randomUUID == "function") return crypto.randomUUID();
  const e = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(e, (t) => t.toString(16).padStart(2, "0")).join("");
}
async function mp(e) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(e)));
}
function t6(e) {
  return new Promise((t, n) => {
    const r = () => {
      n(vr(e));
    };
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function n6(e) {
  for (const t of e)
    if (t.aborted) return vr(t);
  return new Error("operation-superseded");
}
function Gi(e) {
  const t = new AbortController(), n = [], r = (i) => {
    t.signal.aborted || t.abort(vr(i));
  };
  for (const i of e) {
    if (i.aborted) {
      r(i);
      continue;
    }
    const o = () => r(i);
    i.addEventListener("abort", o, { once: !0 }), n.push(() => i.removeEventListener("abort", o));
  }
  return { signal: t.signal, cleanup: () => n.forEach((i) => i()) };
}
async function bp(e) {
  const t = Gi(e.abortSignals);
  try {
    await Promise.race([
      uk(ua(e.wrapMeta), Ft(), e.challenge, t.signal).catch((n) => {
        throw t.signal.aborted ? n6(e.abortSignals) : n;
      }),
      ...e.abortSignals.map((n) => t6(n))
    ]);
  } finally {
    t.cleanup();
  }
}
async function _a(e) {
  await dn(async (t) => {
    const n = async (o, s) => {
      const a = Gi([t, ...e.abortSignal ? [e.abortSignal] : []]);
      try {
        const c = await Zi(
          {
            prompt: vp(e),
            wrapMeta: e.wrapMeta,
            passkey: e.passkey
          },
          a.signal,
          o,
          { onKeepOpen: e.keepOpen, knownTarget: s }
        );
        if (e.passkey === "unlock") {
          if (c.kind !== "unlock") throw new Error("authorization unlock result is missing");
          await Sy({
            wrapMeta: e.wrapMeta,
            currentRpId: Ft(),
            assertion: {
              prfOutput: ve(c.prfOutput),
              prfSalt: ve(c.prfSalt)
            },
            abortSignal: a.signal,
            ...e.policy ? { policy: e.policy } : {},
            ...e.onUnlocked ? { onCommitted: e.onUnlocked } : {}
          });
        } else if (c.kind !== "confirmed")
          throw new Error("authorization result is invalid");
      } finally {
        a.cleanup();
      }
    }, r = e.keptWindow;
    if (r?.isOpen())
      try {
        await n(r.id, r.target);
        return;
      } catch (o) {
        if (!Om(o)) throw o;
      }
    const i = e.authorizationWindow?.();
    if (i) {
      await n(i);
      return;
    }
    await Qr(um(vp(e), "common.continue"), t, void 0, n);
  });
}
function vp(e) {
  return {
    title: e.title,
    subtitle: e.subtitle,
    ...e.body ? { body: e.body } : {},
    ...e.details ? { details: e.details } : {},
    ...e.review ? { review: e.review } : {},
    ...e.reviewSession !== void 0 ? { reviewSession: e.reviewSession } : {},
    ...e.challenge ? { challenge: e.challenge } : {},
    label: e.label
  };
}
function r6(e) {
  if ("kind" in e && e.kind === "protected-display")
    return {
      ...e,
      rows: e.rows.map(({ copyChallenge: n, ...r }) => ({ ...r, ...n ? { copyChallenge: le(n) } : {} }))
    };
  if ("kind" in e) return e;
  const t = N3(e.prompt);
  return Ug(t), { ...e, prompt: t };
}
function i6(e) {
  const t = Kt(e);
  if (!t) throw new S("invalid_payload", "authorization request must be an object");
  if (t.kind === "protected-hd-wallet") return E5(t);
  if (t.kind === "protected-display") {
    for (const r of Object.keys(t))
      if (!["kind", "name", "rows", "wrapMeta", "notAfter"].includes(r)) throw new S("invalid_payload", "display request has unknown fields");
    if (!Array.isArray(t.rows) || t.rows.length < 1 || t.rows.length > Qc)
      throw new S("invalid_payload", "display rows are invalid");
    if (t.notAfter !== void 0 && (typeof t.notAfter != "number" || !Number.isFinite(t.notAfter)))
      throw new S("invalid_payload", "display notAfter is invalid");
    return {
      kind: "protected-display",
      name: Ce(t.name, "name"),
      wrapMeta: Ce(t.wrapMeta, "wrapMeta"),
      ...t.notAfter !== void 0 ? { notAfter: t.notAfter } : {},
      rows: t.rows.map((r) => {
        const i = Cd(r, "row");
        for (const o of Object.keys(i))
          if (!["label", "value", "fieldType", "copyChallenge"].includes(o)) throw new S("invalid_payload", "display row has unknown fields");
        if (typeof i.value != "string") throw new S("invalid_payload", "display value must be a string");
        if (i.fieldType !== void 0 && i.fieldType !== "secret" && i.fieldType !== "totp")
          throw new S("invalid_payload", "display fieldType must be secret or totp");
        return {
          ...i.label !== void 0 ? { label: Ce(i.label, "row.label") } : {},
          value: i.value,
          ...i.fieldType !== void 0 ? { fieldType: i.fieldType } : {},
          ...i.copyChallenge !== void 0 ? { copyChallenge: ve(Ce(i.copyChallenge, "row.copyChallenge")) } : {}
        };
      })
    };
  }
  if (t.kind === "signing-policy-downgrade") {
    if (Object.keys(t).length !== 2 || !Object.hasOwn(t, "context"))
      throw new S("invalid_payload", "policy authorization request has unknown fields");
    return {
      kind: "signing-policy-downgrade",
      context: ym(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      })
    };
  }
  if (t.kind !== void 0) throw new S("invalid_payload", "authorization request kind is invalid");
  const n = t.passkey;
  if (n !== "none" && n !== "unlock" && n !== "uv")
    throw new S("invalid_payload", "authorization passkey requirement is invalid");
  if (t.keepOpen !== void 0 && t.keepOpen !== !0) throw new S("invalid_payload", "authorization keepOpen is invalid");
  return Ug(t.prompt), {
    prompt: z3(t.prompt),
    wrapMeta: Ce(t.wrapMeta, "wrapMeta"),
    passkey: n,
    ...t.keepOpen === !0 ? { keepOpen: !0 } : {}
  };
}
function o6(e) {
  return Ap("authorize", e, Tm());
}
function s6(e, t) {
  const n = Kt(e);
  if (!n) throw new S("authorization_result_invalid", "authorization result is invalid");
  if ("kind" in t) {
    if (t.kind === "protected-hd-wallet") return Ys(n, t);
    if (t.kind === "protected-display") {
      if (n.kind !== "displayed" || Object.keys(n).length !== 1) throw new S("authorization_result_invalid", "display result is invalid");
      return { kind: "displayed" };
    }
    if (t.kind !== "signing-policy-downgrade")
      throw new S("authorization_result_invalid", "authorization request kind is invalid");
    if (n.kind !== "assertion" || !Object.hasOwn(n, "assertion"))
      throw new S("authorization_result_invalid", "policy authorization result kind is invalid");
    return { kind: "assertion", assertion: n.assertion };
  }
  if (n.kind === "confirmed") return { kind: "confirmed" };
  if (n.kind === "unlock")
    return {
      kind: "unlock",
      prfOutput: Ce(n.prfOutput, "result.prfOutput"),
      prfSalt: Ce(n.prfSalt, "result.prfSalt")
    };
  throw new S("authorization_result_invalid", "authorization result kind is invalid");
}
function Zi(e, t, n, r = {}) {
  const { onKeepOpen: i, knownTarget: o, onPosted: s } = r;
  Ti(t);
  const a = !!i && !("kind" in e), c = "kind" in e && e.kind === "protected-hd-wallet" ? e : void 0;
  c && wr(c);
  const l = n ?? $m(), d = `avibe-vault-authorization-${l}`;
  return new Promise((u, f) => {
    let p = null, h = !1, y = null, w = null, m = null, g = null;
    const E = () => R(() => f(vr(t))), O = () => R(() => f(new S("authorization_cancelled", "requesting sandbox was unloaded", !0))), B = () => new S("authorization_window_closed", "authorization window was closed", !0), L = (T) => {
      p = T, w = setInterval(() => {
        !T.closed || m || (m = setTimeout(() => R(() => f(B())), 2500));
      }, 500);
    }, H = (T) => {
      if (T.origin !== window.location.origin) return;
      const N = T.data;
      if (!(!N || N.id !== l || !Lr(N.build)) && (!p && n && N.type === "authorization-ready" && T.source && (g && clearTimeout(g), g = null, L(T.source)), T.source === p))
        if (N.type === "authorization-ready") {
          g && clearTimeout(g), g = null;
          try {
            p?.postMessage(
              {
                type: "authorization-request",
                build: he,
                id: l,
                request: r6(a && !("kind" in e) ? { ...e, keepOpen: !0 } : e)
              },
              window.location.origin
            ), s?.();
          } catch (z) {
            R(() => f(z));
          }
        } else if (N.type === "authorization-approved")
          try {
            const z = s6(N.result, e);
            if (a && i) {
              const x = p, k = {
                id: l,
                target: x,
                isOpen: () => !x.closed,
                dismiss: () => {
                  try {
                    x.closed || x.postMessage({ type: "authorization-dismiss", build: he, id: l }, window.location.origin);
                  } catch {
                  }
                }
              };
              R(() => {
                i(k), u(z);
              }, !0);
            } else R(() => u(z));
          } catch (z) {
            R(() => f(z));
          }
        else N.type === "authorization-error" && R(() => f(new S(N.code, N.message, !!N.retryable)));
    }, R = (T, N = !1) => {
      if (!h) {
        h = !0, y && clearTimeout(y), w && clearInterval(w), m && clearTimeout(m), g && clearTimeout(g), window.removeEventListener("message", H), window.removeEventListener("pagehide", O), t?.removeEventListener("abort", E);
        try {
          !N && p && !p.closed && p.close();
        } catch {
        }
        T();
      }
    };
    if (window.addEventListener("message", H), window.addEventListener("pagehide", O, { once: !0 }), n && o) {
      if (o.closed) {
        R(() => f(B()));
        return;
      }
      L(o), g = setTimeout(() => R(() => f(B())), yp);
    } else if (n)
      g = setTimeout(() => R(() => f(B())), yp);
    else {
      const T = window.open(o6(l), d, "popup,width=520,height=760");
      if (!T) {
        R(() => f(new S("authorization_popup_blocked", "authorization window was blocked", !0)));
        return;
      }
      T.focus(), L(T);
    }
    if (y = setTimeout(
      () => R(() => f(new S("authorization_window_timeout", "authorization window timed out", !0))),
      c ? wr(c) : _m
    ), t) {
      if (t.aborted) {
        E();
        return;
      }
      t.addEventListener("abort", E, { once: !0 });
    }
  });
}
function a6(e) {
  return e === 0 ? "context.oneTime" : e % 60 === 0 ? $e("context.minutes", { count: e / 60 }) : $e("context.seconds", { count: e });
}
function Yi(e, t, n = "access") {
  const r = [];
  e.sessionLabel && r.push({ label: "context.session", value: me(e.sessionLabel) }), e.command && r.push({ label: "context.command", value: me(e.command), variant: "command" }), e.egress && r.push({ label: n === "sign" ? "context.signReturns" : "context.egress", value: me(e.egress) });
  const i = [
    ...e.source?.env?.map((o) => me(`${Z(n === "sign" ? "context.sourceRequestedName" : "context.sourceEnv")}: ${o}`)) ?? [],
    ...e.source?.tags?.map((o) => me(`${Z("context.sourceTag")}: ${o}`)) ?? [],
    ...e.source?.skills?.map((o) => me(`${Z("context.sourceSkill")}: ${o}`)) ?? []
  ];
  return i.length > 0 && r.push({ label: "context.source", values: i, variant: "chips" }), t?.agentFingerprint && r.push({ label: "context.agent", value: me(t.agentFingerprint), variant: "mono" }), t?.grantId && r.push({ label: "context.grant", value: me(t.grantId), variant: "mono" }), e.grantTtlSeconds !== void 0 && r.push({ label: "context.agentAccess", value: a6(e.grantTtlSeconds) }), r.push({
    label: "context.secrets",
    values: e.secrets.map(
      (o) => me(`${o.name} · ${Z(o.kind === "static" ? "context.kindStatic" : "context.kindKeypair")}`)
    ),
    variant: "chips",
    tone: "warning"
  }), { rows: r };
}
function Om(e) {
  return e instanceof S && e.code === "authorization_window_closed";
}
async function c6(e, t, n, r) {
  let i = !1;
  const o = () => {
    i = !0, r();
  }, s = (a) => i && (a instanceof S && (a.code === "authorization_window_closed" || a.code === "authorization_window_timeout") || a instanceof Error && a.message === "operation-superseded");
  if (!(t?.isOpen() && await dn(async (c) => {
    const l = Gi([c, n]);
    try {
      return await Zi(e, l.signal, t.id, { knownTarget: t.target, onPosted: o }), !0;
    } catch (d) {
      if (s(d)) return !0;
      if (i || !Om(d)) throw d;
      return !1;
    } finally {
      l.cleanup();
    }
  })))
    try {
      await dn(async (a) => {
        const c = Gi([a, n]);
        try {
          await Qr(
            { title: "reveal.openWindowTitle", subtitle: me(e.name), body: e.rows.length === 1 ? "reveal.openWindowBodyOne" : "reveal.openWindowBody", confirmLabel: "reveal.openWindow" },
            c.signal,
            void 0,
            async () => {
              try {
                await Zi(e, c.signal, void 0, { onPosted: o });
              } catch (l) {
                if (!s(l)) throw l;
              }
            }
          );
        } finally {
          c.cleanup();
        }
      });
    } catch (a) {
      if (!s(a)) throw a;
    }
}
function l6(e) {
  return e instanceof Error && e.message === "vault-locked";
}
function d6(e) {
  return e instanceof Error && e.message === "vault-operation-aborted";
}
function Cm(e, t) {
  return l6(e) ? !0 : d6(e) && pt(t).state === "locked";
}
async function u6(e, t = Le(), n) {
  await Ay({ wrapMeta: e, currentRpId: Ft(), policy: t, abortSignal: n });
}
async function f6(e, t = Le()) {
  await dn((n) => u6(e, t, n));
}
async function Rd(e) {
  let t;
  try {
    await _a({
      ...e,
      passkey: "unlock",
      ...e.abortSignal ? { onUnlocked: (n) => {
        t = n, e.onUnlocked?.(n);
      } } : {}
    });
  } catch (n) {
    throw e.abortSignal ? (t?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), t?.release()) : pt(e.wrapMeta).state === "unlocked" && ht({ broadcast: !0, reason: "manual-lock" }), n;
  } finally {
    e.onUnlocked || t?.release();
  }
}
async function p6(e, t) {
  if (pt(e).state !== "unlocked") {
    if (!e) throw new Error("vault-locked");
    await f6(e);
  }
  return await wa(t, { renewOnSuccess: !0, ...e ? { expectedWrapMeta: e } : {} });
}
async function Rm(e) {
  const t = pt(e.bindRoot ? void 0 : e.wrapMeta).state, n = Le(), r = pm({ tier: e.tier, vaultState: t, policy: n });
  let i = !1, o;
  const s = async () => {
    const c = e.bindRoot ? ha(e.wrapMeta) : void 0;
    try {
      await Rd({
        ...e.lockedPrompt,
        wrapMeta: e.wrapMeta,
        policy: n,
        ...c ? { abortSignal: c.signal, onUnlocked: (l) => {
          o = l;
        } } : {},
        ...e.keepOpen ? { keepOpen: e.keepOpen } : {},
        parentSurface: e.parentSurface,
        authorizationWindow: e.authorizationWindow
      }), i = !0;
    } finally {
      c?.release();
    }
  }, a = async (c, l = !1) => {
    let d = !1;
    try {
      o?.assertCurrent();
      const u = await wa(
        async (f, p, h) => {
          const y = await e.buildPrompt(f, p, h);
          return r.confirm && !l && (await _a({
            ...y,
            wrapMeta: p,
            passkey: c,
            abortSignal: h.signal,
            ...e.keepOpen ? { keepOpen: e.keepOpen } : {},
            parentSurface: e.parentSurface,
            authorizationWindow: e.authorizationWindow
          }), h.assertCurrent()), e.operation(f, p, h);
        },
        {
          renewOnSuccess: r.renewOnSuccess,
          beforeSuccess: e.beforeSuccess,
          ...e.bindRoot ? { expectedWrapMeta: e.wrapMeta } : {}
        }
      );
      return d = !0, u;
    } catch (u) {
      throw !e.bindRoot && i && !d && pt().state === "unlocked" && ht({ broadcast: !0, reason: "manual-lock" }), u;
    }
  };
  try {
    return r.passkey === "unlock" ? (await s(), await a("none", !0)) : await a(r.passkey === "uv" ? "uv" : "none");
  } catch (c) {
    if (!e.bindRoot && r.passkey !== "unlock" && Cm(c, e.wrapMeta))
      return await s(), await a("none", !0);
    throw e.bindRoot && o?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), c;
  } finally {
    o?.release();
  }
}
function it(e, t) {
  if (e instanceof S) return e;
  if (wy(e)) return new S("passkey_cancelled", "passkey-cancelled", !0);
  const n = e instanceof Error ? e.message : t;
  switch (n) {
    case "passkey-cancelled":
      return new S("passkey_cancelled", n, !0);
    case "passkey-prf-unavailable":
      return new S("passkey_prf_unavailable", n);
    case "passkey-not-configured":
      return new S("passkey_not_configured", n);
    case "passkey-multiple-not-supported":
      return new S("passkey_multiple_not_supported", n);
    case "vault-operation-aborted":
      return new S("vault_operation_aborted", n, !0);
    default:
      return new S(t, n);
  }
}
function h6(e) {
  return le(new TextEncoder().encode(JSON.stringify(e))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function w6(e) {
  return Pm(JSON.parse(new TextDecoder().decode(ve(e))));
}
function y6(e, t) {
  return Ap("setup", e, Tm(), { req: h6(t) });
}
function yc(e) {
  const t = Kt(e);
  return {
    credentialId: Ce(t.credentialId, "credentialId"),
    ...t.authzRegistration !== void 0 ? { authzRegistration: t.authzRegistration } : {}
  };
}
function Ia(e) {
  return `${M5}${e}`;
}
function Ta(e) {
  return `${K5}${e}`;
}
function xp(e) {
  try {
    localStorage.removeItem(Ia(e)), localStorage.removeItem(Ta(e));
  } catch {
  }
}
function g6(e, t) {
  try {
    localStorage.setItem(Ia(e), JSON.stringify({ build: he, result: t })), localStorage.removeItem(Ta(e));
  } catch {
  }
}
function m6(e, t) {
  try {
    localStorage.setItem(
      Ta(e),
      JSON.stringify({ build: he, code: t.code, message: t.message, retryable: t.retryable })
    ), localStorage.removeItem(Ia(e));
  } catch {
  }
}
function Lm(e) {
  if (window.self === window.top)
    return td({
      rpId: Ft(),
      vaultUserHandle: e.vaultUserHandle,
      displayName: e.displayName,
      authzCreationOptions: e.authzCreationOptions
    });
  const t = $m(), n = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${Sm}${t}`);
  let r = null;
  return xp(t), new Promise((i, o) => {
    let s = !1, a = null, c = null, l = null;
    const d = () => u(() => o(new S("setup_window_closed", "requesting sandbox was unloaded", !0))), u = (y) => {
      if (!s) {
        s = !0, a && clearTimeout(a), c && clearInterval(c), l && clearTimeout(l), window.removeEventListener("visibilitychange", p), window.removeEventListener("focus", p), window.removeEventListener("storage", p), window.removeEventListener("message", h), window.removeEventListener("pagehide", d), n?.close(), xp(t);
        try {
          r?.close();
        } catch {
        }
        y();
      }
    }, f = () => {
      let y = null, w = null;
      try {
        y = localStorage.getItem(Ia(t)), w = localStorage.getItem(Ta(t));
      } catch {
        return !1;
      }
      if (y) {
        try {
          const m = Kt(JSON.parse(y));
          if (!Lr(m.build)) throw new S("sandbox_build_mismatch");
          const g = yc(m.result);
          u(() => i(g));
        } catch (m) {
          const g = m instanceof Error ? m.message : "stored setup result is invalid";
          u(() => o(new S("setup_storage_invalid", g)));
        }
        return !0;
      }
      if (w) {
        try {
          const m = Kt(JSON.parse(w));
          if (!Lr(m.build)) throw new S("sandbox_build_mismatch");
          u(
            () => o(new S(Ce(m.code, "code"), Bm(m.message, "message"), !!m.retryable))
          );
        } catch (m) {
          const g = m instanceof Error ? m.message : "stored setup error is invalid";
          u(() => o(new S("setup_storage_invalid", g)));
        }
        return !0;
      }
      return !1;
    }, p = () => {
      f();
    }, h = (y) => {
      if (y.origin !== window.location.origin || y.source !== r) return;
      const w = y.data;
      !w || w.id !== t || !Lr(w.build) || (w.type === "setup-created" ? u(() => i(yc(w.result))) : w.type === "setup-error" && u(() => o(new S(w.code, w.message, !!w.retryable))));
    };
    if (a = setTimeout(() => {
      f() || u(() => o(new S("setup_window_timeout", "setup window timed out", !0)));
    }, F5), c = setInterval(() => {
      !r?.closed || l || f() || (l = setTimeout(() => {
        f() || u(() => o(new S("setup_window_closed", "setup window was closed", !0)));
      }, 2500));
    }, 500), n && (n.onmessage = (y) => {
      const w = y.data;
      !w || w.id !== t || !Lr(w.build) || (w.type === "setup-created" ? u(() => i(yc(w.result))) : w.type === "setup-error" && u(() => o(new S(w.code, w.message, !!w.retryable))));
    }), window.addEventListener("visibilitychange", p), window.addEventListener("focus", p), window.addEventListener("storage", p), window.addEventListener("message", h), window.addEventListener("pagehide", d, { once: !0 }), r = window.open(y6(t, e), "avibe-vault-setup", "popup,width=440,height=620"), !r) {
      u(() => o(new S("setup_popup_blocked", "setup window was blocked", !0)));
      return;
    }
    r.focus();
  });
}
function vr(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function Ti(e) {
  if (e?.aborted) throw vr(e);
}
function b6() {
  const e = window.navigator;
  return /iP(?:hone|ad|od)/.test(e.userAgent) || e.platform === "MacIntel" && e.maxTouchPoints > 1;
}
function kp(e) {
  return b6() && hy(e);
}
async function Hm(e, t, n, r, i = Le()) {
  const o = i2();
  let s, a;
  try {
    Ti(r), s = (await ga([{ credentialId: n.credentialId, prfSalt: o }], t, r)).prfOutput, Ti(r), a = r2();
    const l = await a2(a, [{ kind: "passkey", prfOutput: s, prfSalt: o, credentialId: n.credentialId }]);
    Ti(r);
    let d = l2(l, {
      rpId: t,
      vaultUserHandle: e.vaultUserHandle
    });
    e.rootMetadata && (d = f2(d, await u2(a, e.rootMetadata, d)), Ti(r));
    const u = ay({
      vmk: a,
      wrapMeta: d,
      freshSetup: !e.existingProtectedVault,
      scopeId: W2(e.vaultUserHandle),
      policy: i
    });
    return a = void 0, {
      wrapMeta: d,
      rpId: t,
      credentialId: n.credentialId,
      state: u.state,
      expiresAt: u.expiresAt,
      ...n.authzRegistration ? { authzRegistration: n.authzRegistration } : {}
    };
  } finally {
    s?.fill(0), o.fill(0), a?.fill(0);
  }
}
function v6(e, t, n) {
  return dn((r) => {
    const i = eo(
      "setup.title",
      "setup.subtitle",
      "setup.iframeBody"
    ), o = dt("setup.createPasskey"), s = zs("setup.ready");
    return te(i.card, o), te(i.card, s), new Promise((a, c) => {
      let l = !1, d = "create", u = null, f = e.registrationSurface === "top-level";
      const p = (B) => {
        l || (l = !0, r.removeEventListener("abort", w), ma(), B());
      }, h = (B) => {
        p(() => c(B));
      }, y = (B) => {
        l || (d = "create", u = null, J(o, "setup.createPasskey"), o.disabled = !1, J(s, B));
      }, w = () => {
        h(vr(r));
      }, m = (B) => {
        if (B instanceof S && B.code === "setup_popup_blocked") {
          y("setup.popupBlocked");
          return;
        }
        h(B);
      }, g = () => {
        f = !0, o.disabled = !0, J(s, "setup.popupPrompt");
        let B;
        try {
          B = Lm(e);
        } catch (L) {
          m(L);
          return;
        }
        B.then(
          (L) => {
            l || (u = L, d = "finish", J(o, "setup.finish"), o.disabled = !1, J(s, "setup.createdFinish"));
          },
          (L) => {
            m(L);
          }
        );
      }, E = (B) => {
        o.disabled = !0, J(s, "setup.passkeyPrompt"), Hm(e, t, B, r, n).then(
          (L) => p(() => a(L)),
          (L) => h(L)
        );
      }, O = () => {
        o.disabled = !0, J(s, "setup.passkeyPrompt");
        let B;
        try {
          B = td({
            rpId: t,
            vaultUserHandle: e.vaultUserHandle,
            displayName: e.displayName,
            authzCreationOptions: e.authzCreationOptions
          });
        } catch (L) {
          if (kp(L)) {
            g();
            return;
          }
          h(L);
          return;
        }
        B.then(
          (L) => E(L),
          (L) => {
            if (kp(L)) {
              g();
              return;
            }
            h(L);
          }
        );
      };
      if (r.aborted) {
        w();
        return;
      }
      r.addEventListener("abort", w, { once: !0 }), o.addEventListener("click", () => {
        if (!(l || o.disabled)) {
          if (d === "finish" && u) {
            E(u);
            return;
          }
          if (f) {
            g();
            return;
          }
          O();
        }
      });
    });
  });
}
async function x6(e) {
  const t = Pm(e);
  try {
    const n = Ft(), r = t.policy ?? Le(), i = window.self !== window.top ? await v6(t, n, r) : await Hm(t, n, await Lm(t), void 0, r), o = t.policy ? Xl(r) : Le();
    return { ...i, policy: o };
  } catch (n) {
    throw it(n, "setup_failed");
  }
}
async function k6(e) {
  const t = J5(e);
  try {
    const n = Ft(), r = t.policy ?? Le(), i = await dn(async (s) => {
      let a;
      if (await Qr(
        {
          title: "unlock.sessionTitle",
          subtitle: $e("unlock.sessionSubtitle", {
            minutes: r.windowSeconds / 60
          }),
          body: "unlock.sessionBody",
          confirmLabel: "common.continue"
        },
        s,
        void 0,
        async () => {
          a = await Ay({ wrapMeta: t.wrapMeta, currentRpId: n, abortSignal: s, policy: r });
        }
      ), !a) throw new Error("vault unlock did not complete");
      return a;
    }), o = t.policy ? Xl(r) : Le();
    return { ...i, policy: o };
  } catch (n) {
    throw it(n, "unlock_failed");
  }
}
async function E6(e) {
  const t = zk(e);
  t.wrapMeta && ed(t.wrapMeta);
  try {
    if (t.kind === "static" && !Le().parentValueSealAllowed)
      throw new S("parent_value_seal_disabled", "parent-value sealing is disabled by policy");
    return await p6(t.wrapMeta, async (n, r) => ({ ...t.kind === "static" ? await q3({ name: t.name, value: t.value, vmk: n, wrapMeta: r }) : await W3({ name: t.name, curve: t.curve, vmk: n, wrapMeta: r }), establishingVmk: Hc() }));
  } catch (n) {
    throw it(n, "seal_failed");
  }
}
async function A6(e, t) {
  try {
    const n = km(e), r = t.takeAuthorizationWindow();
    if (!r) throw new S("invalid_payload", "sealHdWallet requires a parent-opened authorization window");
    const i = ha(n.wrapMeta, { surviveAutoLock: !0 });
    let o = !1;
    const s = { ...n, kind: "protected-hd-wallet", deadlineAt: Date.now() + xm };
    try {
      const a = await dn(async (c) => {
        const l = Gi([c, i.signal]);
        try {
          i.assertCurrent();
          const d = await Zi(s, l.signal, r);
          i.assertCurrent();
          const u = Ys(d, s);
          return i.assertCurrent(), { envelope: u.envelope, accounts: u.accounts, expectedAccount0: u.expectedAccount0, establishingVmk: i.freshSetup };
        } finally {
          l.cleanup();
        }
      });
      return o = !0, a;
    } finally {
      i.release({ completed: o });
    }
  } catch (n) {
    throw it(n, "seal_hd_failed");
  }
}
async function S6(e, t) {
  const n = f5(e);
  let r, i = !1;
  try {
    const o = n.items.map((u) => {
      const f = Vn(u.material.envelope);
      if (!Od(f.recordMetadata)) throw new Error("only static protected records can be revealed as plaintext");
      return ad({ context: u.context, expectedPurpose: "reveal", secret: { name: u.material.name, kind: "static" } }), { item: u, ...f };
    }), s = o[0].vmkWrapMeta;
    if (o.some((u) => u.vmkWrapMeta !== s)) throw new S("invalid_payload", "reveal items must share one VMK context");
    const a = n.items.map((u) => u.context), c = (u) => {
      const { secrets: f, ...p } = u.display;
      return ye(p);
    };
    if (a.some((u) => c(u) !== c(a[0])))
      throw new S("invalid_payload", "reveal items must share one request display");
    const l = { ...a[0].display, secrets: a.flatMap((u) => u.display.secrets) }, d = (u) => {
      for (const f of n.items)
        Ks({ context: f.context, rootMetadata: u, expectedPurpose: "reveal" }), gm(f);
    };
    return await Rm({
      tier: "R2",
      wrapMeta: s,
      bindRoot: !0,
      parentSurface: t.latestSurface,
      authorizationWindow: t.takeAuthorizationWindow,
      keepOpen: (u) => {
        r?.dismiss(), r = u;
      },
      lockedPrompt: {
        title: n.items.length > 1 ? "reveal.showSecretTitle" : "reveal.showConfirmTitle",
        subtitle: me(n.secret),
        body: n.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: Yi(l),
        label: "common.continue"
      },
      buildPrompt: async (u, f) => (d(await Bs(f, u)), ti(a), {
        title: n.items.length > 1 ? "reveal.showSecretTitle" : "reveal.showConfirmTitle",
        subtitle: me(n.secret),
        body: n.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: Yi(l),
        challenge: await mp(a.map((p) => ba(p)).join(`
`)),
        label: "common.continue"
      }),
      operation: async (u, f, p) => {
        const h = await Bs(f, u);
        p.assertCurrent(), d(h), ti(a);
        const y = [];
        try {
          for (const O of o)
            y.push(await li(O.sealed, u, fa(O.item.material.name, O.recordMetadata))), p.assertCurrent();
          d(h), await Mi(a), p.assertCurrent(), d(h);
          const w = r;
          r = void 0;
          const m = Le().strictApprovals, g = [];
          for (const [O, B] of o.entries()) {
            const L = B.item.field ?? n.defaultFieldLabel;
            g.push({
              ...L !== void 0 ? { label: L } : {},
              value: new TextDecoder().decode(y[O]),
              ...B.item.fieldType !== void 0 ? { fieldType: B.item.fieldType } : {},
              ...m ? { copyChallenge: await mp(`reveal-copy:${B.item.context.requestId}:${B.item.material.name}`) } : {}
            });
          }
          const E = pt().expiresAt;
          await c6({ kind: "protected-display", name: n.secret, rows: g, wrapMeta: f, ...E !== void 0 ? { notAfter: E } : {} }, w, p.signal, () => {
            i = !0;
          });
        } finally {
          for (const w of y) w.fill(0);
        }
        return { completed: !0 };
      }
    });
  } catch (o) {
    if (i && o instanceof Error && ["vault-operation-aborted", "operation-superseded"].includes(o.message)) return { completed: !0 };
    throw it(o, "reveal_failed");
  } finally {
    r?.dismiss();
  }
}
async function _6(e, t) {
  try {
    const n = H3(e), { request: r, unpacked: { vmkWrapMeta: i } } = n, o = (s) => {
      const a = r.context.display.sessionLabel;
      if (!s.review && s.display === void 0) throw new S("invalid_payload", "signing request has no reviewable content");
      return {
        title: "sign.title",
        subtitle: me(r.material.name),
        ...s.review ? { review: s.review, ...a ? { reviewSession: a } : {} } : { body: me(s.display ?? "") },
        details: Yi(r.context.display, void 0, "sign"),
        label: "sign.confirm"
      };
    };
    if (n.hd || Wn(r.signingContext)) {
      const s = !Le().strictApprovals;
      let a, c;
      try {
        if (pt().state !== "unlocked") {
          const l = ha(i);
          try {
            await Rd({
              title: n.hd ? "hd.unlockTitle" : "unlock.sessionTitle",
              subtitle: me(r.material.name),
              body: s ? n.hd ? "hd.unlockBody" : "sign.unlockBody" : n.hd ? "hd.unlockBodyStrict" : "unlock.sessionBody",
              label: "common.continue",
              wrapMeta: i,
              policy: Le(),
              abortSignal: l.signal,
              onUnlocked: (d) => {
                a = d;
              },
              ...s ? { keepOpen: (d) => {
                c = d;
              } } : {},
              parentSurface: t.latestSurface,
              authorizationWindow: t.takeAuthorizationWindow
            });
          } finally {
            l.release();
          }
        }
        return a?.assertCurrent(), await wa(async (l, d, u) => {
          const f = await Zf(n, l, d);
          u.assertCurrent();
          const p = s && a !== void 0 && c !== void 0, h = c;
          return c = void 0, await _a({
            ...o(f),
            wrapMeta: d,
            ...p && h ? { passkey: "none", keptWindow: h } : { passkey: "uv", challenge: new Uint8Array(n.challenge), authorizationWindow: t.takeAuthorizationWindow },
            abortSignal: u.signal,
            parentSurface: t.latestSurface
          }), p && a.assertCurrent(), u.assertCurrent(), Yf(n, l, d, u.assertCurrent);
        }, { renewOnSuccess: !1, expectedWrapMeta: i, beforeSuccess: () => Mi([r.context]) });
      } catch (l) {
        throw a?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), l;
      } finally {
        c?.dismiss(), a?.release();
      }
    }
    return await Rm({
      tier: "R3",
      wrapMeta: i,
      parentSurface: t.latestSurface,
      authorizationWindow: t.takeAuthorizationWindow,
      lockedPrompt: o(n.verified),
      // Shown only after the daemon signature, expiry and replay state are
      // verified with the vault key, from content re-derived at that moment.
      buildPrompt: async (s, a) => ({
        ...o(await Zf(n, s, a)),
        challenge: new Uint8Array(n.challenge)
      }),
      operation: (s, a) => Yf(n, s, a),
      beforeSuccess: () => Mi([r.context])
    });
  } catch (n) {
    throw it(n, "sign_failed");
  }
}
async function I6(e, t) {
  const n = Q5(e);
  try {
    const i = Vn(n.items[0].material.envelope).vmkWrapMeta;
    for (const f of n.items) {
      const p = Vn(f.material.envelope);
      if (p.vmkWrapMeta !== i) throw new S("invalid_payload", "approveRelease items must share one VMK context");
      if (!Od(p.recordMetadata)) throw new S("invalid_payload", "approveRelease only supports static protected records");
    }
    const o = hm(n.items), s = pt(i).state, a = Le(), c = pm({ tier: "R2", vaultState: s, policy: a });
    let l = !1;
    const d = async () => {
      await Rd({
        title: "release.title",
        subtitle: $e("release.subtitle", { count: n.items.length }),
        details: Yi(o.display, o.recipient),
        label: "release.confirm",
        wrapMeta: i,
        policy: a,
        parentSurface: t.latestSurface,
        authorizationWindow: t.takeAuthorizationWindow
      }), l = !0;
    }, u = async (f, p = !1) => {
      let h = !1, y;
      try {
        const w = await wa(
          async (m, g, E) => {
            const O = await Z3({
              items: n.items,
              vmk: m,
              wrapMeta: g,
              consumeReplayIds: !1,
              onApprovalAccepted: (B) => {
                y = B;
              },
              confirm: (B) => !c.confirm || p ? Promise.resolve() : _a({
                title: "release.title",
                subtitle: $e("release.subtitle", { count: n.items.length }),
                details: Yi(B.display, B.recipient),
                challenge: B.challenge,
                label: "release.confirm",
                wrapMeta: g,
                passkey: f,
                abortSignal: E.signal,
                parentSurface: t.latestSurface,
                authorizationWindow: t.takeAuthorizationWindow
              })
            });
            return E.assertCurrent(), O;
          },
          {
            renewOnSuccess: c.renewOnSuccess,
            beforeSuccess: () => Mi(n.items.map((m) => m.context), y)
          }
        );
        return h = !0, w;
      } catch (w) {
        throw l && !h && pt().state === "unlocked" && ht({ broadcast: !0, reason: "manual-lock" }), w;
      }
    };
    try {
      return c.passkey === "unlock" ? (await d(), await u("none", !0)) : await u(c.passkey === "uv" ? "uv" : "none");
    } catch (f) {
      if (c.passkey !== "unlock" && Cm(f, i))
        return await d(), await u("none", !0);
      throw f;
    }
  } catch (r) {
    throw it(r, "approve_release_failed");
  }
}
async function T6(e, t) {
  let n;
  if (await dn(async (r) => {
    Kn(e);
    const i = { kind: "signing-policy-downgrade", context: e }, o = async (c) => {
      Kn(e);
      const l = await Zi(i, r, c);
      if (l.kind !== "assertion") throw new S("authorization_result_invalid", "policy assertion is missing");
      n = Jc(l.assertion, e);
    }, s = t.takeAuthorizationWindow();
    if (s) {
      await o(s);
      return;
    }
    Kn(e);
    const a = yy(e);
    await Qr(
      a,
      r,
      (c) => fm({
        uiShowPending: vy,
        parentSurface: () => t.latestSurface(),
        visibilityTarget: c,
        requireParentSurface: !0
      }),
      () => o()
    );
  }), !n) throw new S("authorization_result_invalid", "policy assertion is missing");
  return Jc(n, e);
}
async function B6(e, t) {
  try {
    const n = n5(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await T6(n, t);
    return { challengeId: n.challengeId, assertion: r };
  } catch (n) {
    throw it(n, "policy_authorization_failed");
  }
}
async function P6(e) {
  const t = e6(e);
  try {
    const n = await fk(t.webauthn);
    return { challengeId: t.challengeId, assertion: n };
  } catch (n) {
    throw it(n, "delete_authz_failed");
  }
}
function $6() {
  const e = tl();
  if (e.get("mode") !== "setup") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && Sa({ locale: t, theme: n });
  const r = e.get("id"), i = document.getElementById("page"), o = i?.querySelector(".card"), s = i?.querySelector("h1"), a = i?.querySelector(".sub"), c = i?.querySelector(".body");
  if (!r || !o || !s || !a || !c) return;
  document.body.classList.add("setup-mode"), J(s, "setup.title"), J(a, "setup.subtitle"), J(c, "setup.topLevelBody");
  const l = document.createElement("button");
  l.type = "button", l.className = "action", J(l, "setup.createPasskey");
  const d = document.createElement("p");
  d.className = "setup-status", J(d, "setup.readyOnOrigin"), o.append(l, d);
  const u = new URLSearchParams(window.location.hash.slice(1)).get("req");
  if (!u) {
    l.disabled = !0, J(d, "setup.requestMissing");
    return;
  }
  let f;
  try {
    f = w6(u);
  } catch {
    l.disabled = !0, J(d, "setup.requestInvalid");
    return;
  }
  const p = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${Sm}${r}`), h = (y) => {
    const w = it(y, "setup_create_failed"), m = {
      type: "setup-error",
      build: he,
      id: r,
      code: w.code,
      message: w.message,
      retryable: w.retryable
    };
    m6(r, w), p?.postMessage(m);
    try {
      window.opener?.postMessage(m, window.location.origin);
    } catch {
    }
    l.disabled = !1, J(d, me(w.message));
  };
  l.addEventListener("click", () => {
    l.disabled = !0, J(d, "setup.passkeyPrompt");
    let y;
    try {
      y = td({
        rpId: Ft(),
        vaultUserHandle: f.vaultUserHandle,
        displayName: f.displayName,
        authzCreationOptions: f.authzCreationOptions
      });
    } catch (w) {
      h(w);
      return;
    }
    y.then((w) => {
      const m = { type: "setup-created", build: he, id: r, result: w };
      g6(r, w), p?.postMessage(m);
      try {
        window.opener?.postMessage(m, window.location.origin);
      } catch {
      }
      J(d, "setup.created"), setTimeout(() => window.close(), 250);
    }).catch(h);
  });
}
function O6() {
  const e = tl();
  if (e.get("mode") !== "authorize") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && Sa({ locale: t, theme: n });
  const r = e.get("id"), o = document.getElementById("page")?.querySelector(".card"), s = o?.querySelector(".body");
  if (!r || !o || !s || (s.classList.add("waiting"), J(s, window.opener ? "authorize.waiting" : "authorize.waitingLong"), !window.opener)) return;
  const a = () => {
    const g = window.opener;
    if (!g) return [];
    const E = [g];
    try {
      for (let O = 0; O < g.frames.length; O += 1) E.push(g.frames[O]);
    } catch {
    }
    return E;
  };
  let c = null;
  const l = (g) => {
    try {
      c?.postMessage(g, window.location.origin);
    } catch {
    }
  };
  let d = !1, u = !1, f = null, p = null;
  const h = setTimeout(() => J(s, "authorize.waitingLong"), j5), y = () => {
    if (!d)
      for (const g of u ? c ? [c] : [] : a())
        try {
          g.postMessage({ type: "authorization-ready", build: he, id: r }, window.location.origin);
        } catch {
        }
  }, w = (g) => {
    if (d) return;
    d = !0, p && clearInterval(p), f && clearTimeout(f), clearTimeout(h), s.classList.remove("waiting"), document.body.classList.add("setup-mode");
    const E = new AbortController(), O = u;
    if (!(!O || ("kind" in g ? g.kind === "protected-display" : g.passkey === "none" && !g.keepOpen))) {
      l({ type: "authorization-error", build: he, id: r, code: "authorization_request_invalid", message: "authorization follow-up is not allowed", retryable: !1 }), setTimeout(() => window.close(), 250);
      return;
    }
    const L = !O && !("kind" in g) && g.keepOpen === !0;
    L || window.removeEventListener("message", m);
    const H = (x) => {
      const k = it(x, x instanceof Error && x.message === "operation-cancelled" ? "authorization_cancelled" : "authorization_failed");
      l({
        type: "authorization-error",
        build: he,
        id: r,
        code: k.code,
        message: k.message,
        retryable: k.retryable
      }), setTimeout(() => window.close(), 250);
    }, R = (x, k) => {
      x.then(
        () => {
          try {
            l({ type: "authorization-approved", build: he, id: r, result: k() }), L ? T() : setTimeout(() => window.close(), 250);
          } catch (v) {
            H(v);
          }
        },
        H
      );
    }, T = () => {
      u = !0, d = !1;
      const x = eo("authorize.continuingTitle", "kind" in g ? me("") : g.prompt.subtitle);
      x.body.classList.add("waiting"), J(x.body, "authorize.continuing"), f = setTimeout(() => {
        d = !0, p && clearInterval(p), window.removeEventListener("message", m), x.body.classList.remove("waiting"), J(x.body, "authorize.continueInAvibe"), setTimeout(() => window.close(), q5);
      }, V5), y(), p = setInterval(y, 500);
    };
    if ("kind" in g && g.kind === "protected-display") {
      const x = Math.min(Date.now() + _m, g.notAfter ?? Number.POSITIVE_INFINITY);
      if (x <= Date.now()) {
        H(new S("authorization_window_timeout", "the unlocked session already ended", !0));
        return;
      }
      const k = () => E.abort(new S("authorization_window_timeout", "secure window display expired", !0)), v = () => {
        Date.now() >= x && k();
      }, b = () => E.abort(new S("authorization_window_closed", "secure window was closed", !0)), _ = setTimeout(k, Math.max(0, x - Date.now()));
      window.addEventListener("pagehide", b, { once: !0 });
      for (const A of ["pageshow", "focus", "visibilitychange"]) window.addEventListener(A, v);
      const P = x5({
        name: g.name,
        abortSignal: E.signal,
        rows: g.rows.map((A) => {
          const I = A.copyChallenge;
          return {
            label: A.label,
            value: new TextEncoder().encode(A.value),
            ...A.fieldType !== void 0 ? { fieldType: A.fieldType } : {},
            ...I ? {
              prepareCopy: async ($) => {
                await bp({ wrapMeta: g.wrapMeta, challenge: I, abortSignals: [$, E.signal] });
              }
            } : {}
          };
        })
      }).finally(() => {
        clearTimeout(_), window.removeEventListener("pagehide", b);
        for (const A of ["pageshow", "focus", "visibilitychange"]) window.removeEventListener(A, v);
      });
      R(P, () => ({ kind: "displayed" }));
      return;
    }
    if ("kind" in g) {
      if (g.kind === "protected-hd-wallet") {
        let v;
        const b = () => E.abort(new S("authorization_cancelled", "protected HD window closed", !0)), _ = setTimeout(() => E.abort(new S("authorization_window_timeout", "protected HD window expired", !0)), wr(g));
        window.addEventListener("pagehide", b, { once: !0 });
        const P = A5(g, E.signal, z5).then((A) => {
          v = A;
        }).catch((A) => {
          throw wy(A) || A instanceof Error && ["operation-cancelled", "passkey-cancelled"].includes(A.message) ? new S("authorization_cancelled", "protected HD operation cancelled", !0) : A;
        }).finally(() => {
          clearTimeout(_), window.removeEventListener("pagehide", b);
        });
        R(P, () => {
          if (E.signal.aborted) throw vr(E.signal);
          if (wr(g), !v) throw new S("authorization_result_invalid", "protected HD result is missing");
          return v;
        });
        return;
      }
      if (g.kind !== "signing-policy-downgrade") {
        H(new S("authorization_request_invalid", "authorization request kind is invalid"));
        return;
      }
      try {
        Kn(g.context);
      } catch (v) {
        H(v);
        return;
      }
      let x;
      const k = yy(g.context);
      R(
        Qr(
          k,
          E.signal,
          (v) => fm({
            uiShowPending: vy,
            visibilityTarget: v,
            requireParentSurface: !0
          }),
          async () => {
            Kn(g.context), x = await i5(g.context, E.signal);
          }
        ),
        () => {
          if (!x) throw new S("authorization_result_invalid", "policy assertion is missing");
          return { kind: "assertion", assertion: x };
        }
      );
      return;
    }
    let N = { kind: "confirmed" };
    const z = async () => {
      if (g.passkey === "none") return;
      if (g.passkey === "uv") {
        if (!g.prompt.challenge) throw new S("invalid_payload", "authorization challenge is missing");
        await bp({
          wrapMeta: g.wrapMeta,
          challenge: g.prompt.challenge,
          abortSignals: [E.signal]
        });
        return;
      }
      const x = await ga(ua(g.wrapMeta), Ft(), E.signal);
      N = {
        kind: "unlock",
        prfOutput: le(x.prfOutput),
        prfSalt: le(x.prfSalt)
      }, x.prfOutput.fill(0);
    };
    R(Qr(um(g.prompt), E.signal, void 0, z), () => N);
  }, m = (g) => {
    if (g.origin !== window.location.origin) return;
    const E = g.data;
    if (!E || E.id !== r || !Lr(E.build)) return;
    if (E.type === "authorization-dismiss") {
      u && !d && g.source === c && window.close();
      return;
    }
    if (E.type !== "authorization-request" || d) return;
    const O = u ? g.source === c ? c : void 0 : a().find((B) => B === g.source);
    if (O) {
      c = O;
      try {
        w(i6(E.request));
      } catch (B) {
        const L = it(B, "authorization_request_invalid");
        l({
          type: "authorization-error",
          build: he,
          id: r,
          code: L.code,
          message: L.message,
          retryable: L.retryable
        });
      }
    }
  };
  window.addEventListener("message", m), y(), p = setInterval(y, 500);
}
function C6() {
  if (window.self !== window.top || tl().has("mode")) return;
  const e = document.querySelector("#page .body");
  e && J(e, "sandbox.intro");
}
Ke.register("handshake", (e) => {
  const t = e ?? {}, n = typeof t.expectedBuildHash == "string" ? t.expectedBuildHash : null;
  if (typeof t.parentOrigin != "string" || typeof t.nonce != "string" || t.nonce.length < 16)
    throw new S("invalid_handshake", "handshake must include parentOrigin and nonce");
  if (n !== null && n !== he.buildHash)
    throw new S("build_hash_mismatch", "sandbox build hash does not match parent expectation");
  const r = G5(t.appearance);
  r && Sa(r);
  const i = gp ? Le() : Xl(t.policy === void 0 ? void 0 : Yl(t.policy));
  return gp = !0, {
    accepted: !0,
    channel: Jn,
    version: 2,
    sandboxOrigin: window.location.origin,
    build: he,
    policy: i
  };
});
Ke.register("set-appearance", (e) => (Sa(Im(e)), { accepted: !0 }));
Ke.register("status", (e) => {
  const t = X5(e);
  try {
    t.wrapMeta && pt(t.wrapMeta);
    const n = pt(), r = Le();
    return {
      ...n,
      policy: r,
      session: {
        ...n.expiresAt !== void 0 ? { expiresAt: n.expiresAt } : {},
        strict: r.strictApprovals
      }
    };
  } catch (n) {
    throw it(n, "invalid_wrap_meta");
  }
});
Ke.register("setup", x6);
Ke.register("unlock", k6);
Ke.register("lock", () => ({ ...ht({ broadcast: !0, reason: "manual-lock" }), policy: Le() }));
Ke.register("seal", E6);
Ke.register("sealHdWallet", A6);
Ke.register("reveal", S6);
Ke.register("sign", _6);
Ke.register("approveRelease", I6);
Ke.register("deleteAuthzAssertion", P6);
Ke.register("authorizeSigningPolicyDowngrade", B6);
V2((e) => Ke.emit("vault.state", e));
Pk((e) => Ke.emit(e));
await qm();
Ke.start();
window.addEventListener("pagehide", ek);
$6();
O6();
C6();
window.self !== window.top && document.body.classList.add("embedded");
const Nm = globalThis.crypto, R6 = { webcrypto: Nm }, Um = /* @__PURE__ */ Object.freeze(/* @__PURE__ */ Object.defineProperty({
  __proto__: null,
  default: R6,
  webcrypto: Nm
}, Symbol.toStringTag, { value: "Module" }));
