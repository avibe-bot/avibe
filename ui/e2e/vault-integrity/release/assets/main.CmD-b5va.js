const Rr = "avibe.vault.crypto";
const xe = {
  sandboxVersion: "0.1.0",
  // Resource hashes are the authority; this source-input identity additionally
  // binds ready/handshake and same-release top-level ceremony pairing.
  buildHash: "7f90ab8f63c9d9bb4ccccac6b98d9a925588deb7db00768e500d9631c3961370"
};
class m extends Error {
  code;
  retryable;
  constructor(t, n, r = !1) {
    super(n ?? t), this.code = t, this.retryable = r;
  }
}
function nf(e) {
  let t;
  try {
    t = new URL(e);
  } catch {
    return !1;
  }
  const n = t.hostname.toLowerCase();
  return n === "localhost" || n === "127.0.0.1" || n === "::1" || n === "[::1]" ? t.protocol === "http:" || t.protocol === "https:" : !!(t.protocol === "https:" && (n === "avibe.bot" || n.endsWith(".avibe.bot")));
}
function B0(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return t.channel === Rr && t.version === 2 && typeof t.id == "string" && t.id.length > 0 && typeof t.op == "string";
}
const P0 = /^[A-Za-z0-9_-]{16,128}$/;
function qh(e) {
  return typeof e == "object" && e !== null;
}
function $0(e) {
  return qh(e) ? e.channel === Rr && e.version === 2 && e.kind === "event" && e.event === "confirm.surface" : !1;
}
class O0 {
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
        channel: Rr,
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
      channel: Rr,
      version: 2,
      build: xe,
      capabilities: {
        operations: Array.from(this.handlers.keys())
      }
    });
  }
  async onMessage(t) {
    if (window.parent === window || t.source !== window.parent || !nf(t.origin)) return;
    if ($0(t.data)) {
      if (t.origin === this.pinnedParentOrigin && t.source === this.pinnedSource) {
        const c = t.data.surface ?? t.data.payload;
        c !== void 0 && this.recordParentSurfaceEvent(t.data, c);
      }
      return;
    }
    if (!B0(t.data)) return;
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
    if (n.authorizationWindow !== void 0 && (typeof n.authorizationWindow != "string" || !P0.test(n.authorizationWindow))) {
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
        channel: Rr,
        version: 2,
        id: n.id,
        ok: !0,
        result: c
      });
    } catch (c) {
      const d = c instanceof m ? c.code : "internal_error", u = c instanceof m ? c.retryable : !1, l = c instanceof m ? c.message : void 0;
      this.reply(t.source, this.fail(n.id, d, l, u)), r && this.clearPin();
    } finally {
      this.activeSurfaceSlots.delete(n.id);
    }
  }
  validateInitialHandshake(t, n) {
    if (t.op !== "handshake" || !qh(t.payload)) return null;
    const r = t.payload.parentOrigin, i = t.payload.nonce;
    return typeof r != "string" || r !== n || !nf(r) || typeof i != "string" || i.length < 16 || i.length > 256 ? null : i;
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
    return { channel: Rr, version: 2, id: t, ok: !1, error: { code: n, message: r, retryable: i } };
  }
  reply(t, n) {
    !t || this.pinnedParentOrigin === null || t.postMessage(n, this.pinnedParentOrigin);
  }
  postToParent(t, n) {
    t.postMessage(n, "*");
  }
}
function gl() {
  return new URLSearchParams((window.location.hash ?? "").slice(1));
}
function Wh(e, t, n, r = {}) {
  const i = new URL(window.location.href);
  return xe.buildHash !== "dev" && (i.pathname = `/v/${xe.buildHash}/index.html`), i.search = "", i.hash = new URLSearchParams({ mode: e, id: t, ...n, ...r }).toString(), i.toString();
}
function Ii(e) {
  if (!e || typeof e != "object") return !1;
  const t = e;
  return t.buildHash === xe.buildHash && t.sandboxVersion === xe.sandboxVersion;
}
async function C0() {
  if (xe.buildHash === "dev") return;
  const e = new URL(window.location.href);
  if (e.pathname !== `/v/${xe.buildHash}/index.html` || e.search)
    throw new Error("Sandbox release document URL mismatch");
  const t = document.querySelectorAll('link[rel="stylesheet"]');
  if (t.length !== 1 || !t[0].integrity.startsWith("sha256-") || !t[0].href.startsWith(`${e.origin}/v/${xe.buildHash}/assets/`))
    throw new Error("Sandbox release stylesheet is not pinned");
  const n = t[0];
  n.sheet || await new Promise((r, i) => {
    const o = () => a(new Error("Sandbox release stylesheet failed integrity or loading")), s = () => n.sheet ? a() : o(), a = (d) => {
      clearTimeout(c), n.removeEventListener("load", s), n.removeEventListener("error", o), window.removeEventListener("load", s), window.removeEventListener("pagehide", o), d ? i(d) : r();
    }, c = setTimeout(o, 1e4);
    n.addEventListener("load", s, { once: !0 }), n.addEventListener("error", o, { once: !0 }), window.addEventListener("load", s, { once: !0 }), window.addEventListener("pagehide", o, { once: !0 }), (n.sheet || document.readyState === "complete") && s();
  });
}
class Ft extends Error {
  constructor(t) {
    let n;
    t instanceof Error ? n = t.message : typeof t == "string" ? n = t : n = "", super(n), this.name = this.constructor.name;
  }
}
class Xt extends Ft {
}
class na extends Ft {
}
class gs extends Ft {
}
class R0 extends Ft {
}
class U0 extends Ft {
}
class L0 extends Ft {
}
class H0 extends Ft {
}
class N0 extends Ft {
}
class D0 extends Ft {
}
class z0 extends Ft {
}
class ml extends Ft {
}
const M0 = {}, Gh = K0(globalThis, M0);
function K0(e, t) {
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
async function F0() {
  if (Gh !== void 0 && globalThis.crypto !== void 0)
    return globalThis.crypto.subtle;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => A0);
    return e.subtle;
  } catch (e) {
    throw new ml(e);
  }
}
class bl {
  constructor() {
    Object.defineProperty(this, "_api", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    });
  }
  async _setup() {
    this._api === void 0 && (this._api = await F0());
  }
}
const jn = {
  Base: 0,
  Psk: 1,
  Auth: 2,
  AuthPsk: 3
}, rf = {
  DhkemX25519HkdfSha256: 32
}, Zh = {
  HkdfSha256: 1
}, vl = {
  Aes128Gcm: 1,
  Aes256Gcm: 2,
  ExportOnly: 65535
}, ha = 8192, j0 = 268435456, of = 32, tt = /* @__PURE__ */ new Uint8Array(0), Jt = 0n, fi = 1n, ms = 2n, V0 = /* @__PURE__ */ new Uint8Array([
  75,
  69,
  77,
  0,
  0
]), sf = /* @__PURE__ */ new Uint8Array([
  72,
  80,
  75,
  69,
  45,
  118,
  49
]);
function ra(e) {
  return new Uint8Array(we(e));
}
function we(e) {
  return e instanceof ArrayBuffer ? e : ArrayBuffer.isView(e) ? new Uint8Array(e.buffer, e.byteOffset, e.byteLength).slice().buffer : new Uint8Array(e).slice().buffer;
}
class q0 extends bl {
  constructor() {
    super(), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Zh.HkdfSha256
    }), Object.defineProperty(this, "hashSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "_suiteId", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: tt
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
    return r.set(sf, 0), r.set(this._suiteId, 7), r.set(t, 7 + this._suiteId.byteLength), r.set(n, 7 + this._suiteId.byteLength + t.byteLength), r;
  }
  buildLabeledInfo(t, n, r) {
    this._checkInit();
    const i = new Uint8Array(9 + this._suiteId.byteLength + t.byteLength + n.byteLength);
    return i.set(new Uint8Array([0, r]), 0), i.set(sf, 2), i.set(this._suiteId, 9), i.set(t, 9 + this._suiteId.byteLength), i.set(n, 9 + this._suiteId.byteLength + t.byteLength), i;
  }
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : we(t);
    if (r.byteLength !== this.hashSize)
      throw new Xt("The salt length must be the same as the hashSize");
    const i = we(n), o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
  async expand(t, n, r) {
    await this._setup();
    const i = we(t), o = await this._api.importKey("raw", i, this.algHash, !1, [
      "sign"
    ]), s = new ArrayBuffer(r), a = new Uint8Array(s);
    let c = tt;
    const d = ra(n), u = new Uint8Array(1);
    if (r > 255 * this.hashSize)
      throw new Error("Entropy limit reached");
    const l = new Uint8Array(this.hashSize + d.length + 1);
    for (let f = 1, p = 0; p < a.length; f++)
      u[0] = f, l.set(c, 0), l.set(d, c.length), l.set(u, c.length + d.length), c = new Uint8Array(await this._api.sign("HMAC", o, l.slice(0, c.length + d.length + 1))), a.length - p >= c.length ? (a.set(c, p), p += c.length) : (a.set(c.slice(0, a.length - p), p), p += a.length - p);
    return s;
  }
  async extractAndExpand(t, n, r, i) {
    await this._setup();
    const o = we(n), s = await this._api.importKey("raw", o, "HKDF", !1, ["deriveBits"]);
    return await this._api.deriveBits({
      name: "HKDF",
      hash: this.algHash.hash,
      salt: we(t),
      info: we(r)
    }, s, i * 8);
  }
  async labeledExtract(t, n, r) {
    return await this.extract(t, this.buildLabeledIkm(n, r));
  }
  async labeledExpand(t, n, r, i) {
    return await this.expand(t, this.buildLabeledInfo(n, r, i), i);
  }
  _checkInit() {
    if (this._suiteId === tt)
      throw new Error("Not initialized. Call init()");
  }
}
class Yh extends q0 {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Zh.HkdfSha256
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
const fo = (e) => typeof e == "object" && e !== null && typeof e.privateKey == "object" && typeof e.publicKey == "object";
function To(e, t) {
  if (t <= 0)
    throw new Error("i2Osp: too small size");
  if (e >= 256 ** t)
    throw new Error("i2Osp: too large integer");
  const n = new Uint8Array(t);
  for (let r = 0; r < t && e; r++)
    n[t - (r + 1)] = e % 256, e = Math.floor(e / 256);
  return n;
}
function bs(e, t) {
  const n = new Uint8Array(e.length + t.length);
  return n.set(e, 0), n.set(t, e.length), n;
}
function af(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = atob(t), r = new Uint8Array(n.length);
  for (let i = 0; i < n.length; i++)
    r[i] = n.charCodeAt(i);
  return r;
}
async function W0() {
  if (typeof Gh < "u" && globalThis.crypto !== void 0)
    return globalThis.crypto;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => A0);
    return e;
  } catch {
    throw new Error("failed to load Crypto");
  }
}
function G0(e, t) {
  if (e.byteLength !== t.byteLength)
    throw new Error("xor: different length inputs");
  const n = new Uint8Array(e.byteLength);
  for (let r = 0; r < e.byteLength; r++)
    n[r] = e[r] ^ t[r];
  return n;
}
const Z0 = /* @__PURE__ */ new Uint8Array([
  101,
  97,
  101,
  95,
  112,
  114,
  107
]), Y0 = /* @__PURE__ */ new Uint8Array([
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
function X0(e, t, n) {
  const r = new Uint8Array(e.length + t.length + n.length);
  return r.set(e, 0), r.set(t, e.length), r.set(n, e.length + t.length), r;
}
class J0 {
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
    const i = new Uint8Array(V0);
    i.set(To(this.id, 2), 3), this._kdf.init(i);
  }
  async serializePublicKey(t) {
    return await this._prim.serializePublicKey(t);
  }
  async deserializePublicKey(t) {
    return await this._prim.deserializePublicKey(we(t));
  }
  async serializePrivateKey(t) {
    return await this._prim.serializePrivateKey(t);
  }
  async deserializePrivateKey(t) {
    return await this._prim.deserializePrivateKey(we(t));
  }
  async importKey(t, n, r = !0) {
    return await this._prim.importKey(t, n, r);
  }
  async generateKeyPair() {
    return await this._prim.generateKeyPair();
  }
  async deriveKeyPair(t) {
    const n = we(t);
    if (n.byteLength > ha)
      throw new Xt("Too long ikm");
    return await this._prim.deriveKeyPair(n);
  }
  async encap(t) {
    let n;
    t.ekm === void 0 ? n = await this.generateKeyPair() : fo(t.ekm) ? n = t.ekm : n = await this.deriveKeyPair(t.ekm);
    const r = await this._prim.serializePublicKey(n.publicKey), i = await this._prim.serializePublicKey(t.recipientPublicKey);
    try {
      let o;
      if (t.senderKey === void 0)
        o = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey));
      else {
        const c = fo(t.senderKey) ? t.senderKey.privateKey : t.senderKey, d = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey)), u = new Uint8Array(await this._prim.dh(c, t.recipientPublicKey));
        o = bs(d, u);
      }
      let s;
      if (t.senderKey === void 0)
        s = bs(new Uint8Array(r), new Uint8Array(i));
      else {
        const c = fo(t.senderKey) ? t.senderKey.publicKey : await this._prim.derivePublicKey(t.senderKey), d = await this._prim.serializePublicKey(c);
        s = X0(new Uint8Array(r), new Uint8Array(i), new Uint8Array(d));
      }
      const a = await this._generateSharedSecret(o, s);
      return {
        enc: r,
        sharedSecret: a
      };
    } catch (o) {
      throw new R0(o);
    }
  }
  async decap(t) {
    const n = we(t.enc), r = await this._prim.deserializePublicKey(n), i = fo(t.recipientKey) ? t.recipientKey.privateKey : t.recipientKey, o = fo(t.recipientKey) ? t.recipientKey.publicKey : await this._prim.derivePublicKey(t.recipientKey), s = await this._prim.serializePublicKey(o);
    try {
      let a;
      if (t.senderPublicKey === void 0)
        a = new Uint8Array(await this._prim.dh(i, r));
      else {
        const d = new Uint8Array(await this._prim.dh(i, r)), u = new Uint8Array(await this._prim.dh(i, t.senderPublicKey));
        a = bs(d, u);
      }
      let c;
      if (t.senderPublicKey === void 0)
        c = bs(new Uint8Array(n), new Uint8Array(s));
      else {
        const d = await this._prim.serializePublicKey(t.senderPublicKey);
        c = new Uint8Array(n.byteLength + s.byteLength + d.byteLength), c.set(new Uint8Array(n), 0), c.set(new Uint8Array(s), n.byteLength), c.set(new Uint8Array(d), n.byteLength + s.byteLength);
      }
      return await this._generateSharedSecret(a, c);
    } catch (a) {
      throw new U0(a);
    }
  }
  async _generateSharedSecret(t, n) {
    const r = this._kdf.buildLabeledIkm(Z0, t), i = this._kdf.buildLabeledInfo(Y0, n, this.secretSize);
    return await this._kdf.extractAndExpand(tt, r, i, this.secretSize);
  }
}
const vs = ["deriveBits"], Q0 = /* @__PURE__ */ new Uint8Array([
  100,
  107,
  112,
  95,
  112,
  114,
  107
]), ev = /* @__PURE__ */ new Uint8Array([115, 107]);
class pi {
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
class tv {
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
      return Promise.reject(new na(n));
    }
  }
  async deserializePublicKey(t) {
    try {
      return await this._importRawKey(we(t), !0);
    } catch (n) {
      throw new gs(n);
    }
  }
  serializePrivateKey(t) {
    try {
      return Promise.resolve(t.key.buffer);
    } catch (n) {
      return Promise.reject(new na(n));
    }
  }
  async deserializePrivateKey(t) {
    try {
      return await this._importRawKey(we(t), !1);
    } catch (n) {
      throw new gs(n);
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
      throw new gs(i);
    }
  }
  async generateKeyPair() {
    try {
      const t = await this._curve.utils.randomSecretKey(), n = new pi(this._algName, t, "private", vs);
      return { publicKey: await this.derivePublicKey(n), privateKey: n };
    } catch (t) {
      throw new ml(t);
    }
  }
  async deriveKeyPair(t) {
    try {
      const n = we(t), r = await this._hkdf.labeledExtract(tt.buffer, Q0, new Uint8Array(n)), i = await this._hkdf.labeledExpand(r, ev, tt, this._nSk), o = new pi(this._algName, new Uint8Array(i), "private", vs);
      return {
        privateKey: o,
        publicKey: await this.derivePublicKey(o)
      };
    } catch (n) {
      throw new z0(n);
    }
  }
  derivePublicKey(t) {
    try {
      const n = this._curve.getPublicKey(t.key);
      return Promise.resolve(new pi(this._algName, n, "public"));
    } catch (n) {
      return Promise.reject(new gs(n));
    }
  }
  dh(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t.key, n.key).buffer);
    } catch (r) {
      return Promise.reject(new na(r));
    }
  }
  _importRawKey(t, n) {
    return new Promise((r, i) => {
      n && t.byteLength !== this._nPk && i(new Error("Invalid length of the key")), !n && t.byteLength !== this._nSk && i(new Error("Invalid length of the key")), r(new pi(this._algName, new Uint8Array(t), n ? "public" : "private", n ? [] : vs));
    });
  }
  _importJWK(t, n) {
    return new Promise((r, i) => {
      t.kty !== "OKP" && i(new Error(`Invalid kty: ${t.kty}`)), t.crv !== this._algName && i(new Error(`Invalid crv: ${t.crv}`)), n ? (typeof t.d < "u" && i(new Error("Invalid key: `d` should not be set")), typeof t.x != "string" && i(new Error("Invalid key: `x` not found")), r(new pi(this._algName, af(t.x), "public"))) : (typeof t.d != "string" && i(new Error("Invalid key: `d` not found")), r(new pi(this._algName, af(t.d), "private", vs)));
    });
  }
}
const nv = ["encrypt", "decrypt"];
function rv(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function No(e, t = "") {
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new Error(`${n}expected integer >0, got ${e}`);
  }
}
function Bn(e, t, n = "") {
  const r = rv(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(s + "expected Uint8Array" + a + ", got " + c);
  }
  return e;
}
function ya(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function iv(e, t) {
  Bn(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new Error('"digestInto() output" expected to be of length >=' + n);
}
function ov(e) {
  if (typeof e == "bigint") {
    if (!ia(e))
      throw new Error("positive bigint expected, got " + e);
  } else
    No(e);
  return e;
}
function wa(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
const sv = /* @__PURE__ */ new Uint32Array([287454020]), av = /* @__PURE__ */ new Uint8Array(sv.buffer);
av[0];
function Nc(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function qt(e, t) {
  return e << 32 - t | e >>> t;
}
const Xh = /* @ts-ignore: to use toHex */ typeof Uint8Array.from([]).toHex == "function" && // @ts-ignore: to use fromHex
typeof Uint8Array.fromHex == "function", cv = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0")), dv = [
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
function lv(e) {
  if (Bn(e), Xh)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += cv[e[n]];
  return t;
}
const wn = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function Td(e) {
  if (e >= wn._0 && e <= wn._9)
    return e - wn._0;
  if (e >= wn.A && e <= wn.F)
    return e - (wn.A - 10);
  if (e >= wn.a && e <= wn.f)
    return e - (wn.a - 10);
}
function uv(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (Xh)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const s = Td(e.charCodeAt(o)), a = Td(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function fv(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  let t = Jt;
  for (let n = 0; n < e.length; n++) {
    const r = Td(e.charCodeAt(n));
    if (r === void 0)
      throw new Error('hex string expected, got non-hex character "' + e[n] + '" at index ' + n);
    t = t << 4n | dv[r];
  }
  return t;
}
function pv(e) {
  No(e, "numberToBigint");
  let t = e, n = Jt, r = 1n;
  for (; t > 0; )
    t % 2 === 1 && (n += r), t = Math.floor(t / 2), r <<= 1n;
  return n;
}
function cf(e) {
  return fv(lv(Bd(Bn(e)).reverse()));
}
function hv(e, t) {
  No(t), e = ov(e);
  const n = uv(e.toString(16).padStart(t * 2, "0"));
  if (n.length !== t)
    throw new Error("number too large");
  return n;
}
function yv(e, t) {
  return hv(e, t).reverse();
}
function Bd(e) {
  return Uint8Array.from(e);
}
function ia(e) {
  return typeof e == "bigint" && Jt <= e;
}
function wv(e, t, n) {
  return ia(e) && ia(t) && ia(n) && t <= e && e < n;
}
function df(e, t, n, r) {
  if (!wv(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function gv(e, t = {}, n = {}) {
  if (!e || typeof e != "object")
    throw new Error("expected valid options object");
  function r(o, s, a) {
    const c = e[o];
    if (a && c === void 0)
      return;
    const d = typeof c;
    if (d !== s || c === null)
      throw new Error(`param "${o}" is invalid: expected ${s}, got ${d}`);
  }
  const i = (o, s) => Object.entries(o).forEach(([a, c]) => r(a, c, s));
  i(t, !1), i(n, !0);
}
async function mv(e = 32) {
  const t = await W0(), n = new Uint8Array(e);
  return t.getRandomValues(n), n;
}
function bv(e) {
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
function vv(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash must wrapped by utils.createHasher");
  No(e.outputLen), No(e.blockLen);
}
function xv(e, t = {}) {
  const n = (o, s) => e(s).update(o).digest(), r = e(void 0), i = Object.assign(n, {
    outputLen: r.outputLen,
    blockLen: r.blockLen,
    create: (o) => e(o),
    ...t
  });
  return Object.freeze(i);
}
let Jh = class {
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
    }), vv(t), Bn(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), wa(i);
  }
  update(t) {
    return ya(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    ya(this), Bn(t, this.outputLen, "output"), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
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
const Qh = (e, t, n) => new Jh(e, t).update(n).digest();
Qh.create = (e, t) => new Jh(e, t);
function kv(e, t, n) {
  return e & t ^ ~e & n;
}
function Sv(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Ev = class {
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
    }), this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Nc(this.buffer);
  }
  update(t) {
    ya(this), Bn(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Nc(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    ya(this), iv(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, wa(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let l = s; l < i; l++)
      n[l] = 0;
    r.setBigUint64(i - 8, pv(this.length * 8), o), this.process(r, 0);
    const a = Nc(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen must be aligned to 32bit");
    const d = c / 4, u = this.get();
    if (d > u.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let l = 0; l < d; l++)
      a.setUint32(4 * l, u[l], o);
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
const Vn = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), Av = /* @__PURE__ */ Uint32Array.from([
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
]), qn = /* @__PURE__ */ new Uint32Array(64);
let _v = class extends Ev {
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
    for (let l = 0; l < 16; l++, n += 4)
      qn[l] = t.getUint32(n, !1);
    for (let l = 16; l < 64; l++) {
      const f = qn[l - 15], p = qn[l - 2], h = qt(f, 7) ^ qt(f, 18) ^ f >>> 3, w = qt(p, 17) ^ qt(p, 19) ^ p >>> 10;
      qn[l] = w + qn[l - 7] + h + qn[l - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: u } = this;
    for (let l = 0; l < 64; l++) {
      const f = qt(a, 6) ^ qt(a, 11) ^ qt(a, 25), p = u + f + kv(a, c, d) + Av[l] + qn[l] | 0, w = (qt(r, 2) ^ qt(r, 13) ^ qt(r, 22)) + Sv(r, i, o) | 0;
      u = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, u = u + this.H | 0, this.set(r, i, o, s, a, c, d, u);
  }
  roundClean() {
    wa(qn);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), wa(this.buffer);
  }
}, Iv = class extends _v {
  constructor() {
    super(32), Object.defineProperty(this, "A", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Vn[0] | 0
    }), Object.defineProperty(this, "B", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Vn[1] | 0
    }), Object.defineProperty(this, "C", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Vn[2] | 0
    }), Object.defineProperty(this, "D", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Vn[3] | 0
    }), Object.defineProperty(this, "E", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Vn[4] | 0
    }), Object.defineProperty(this, "F", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Vn[5] | 0
    }), Object.defineProperty(this, "G", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Vn[6] | 0
    }), Object.defineProperty(this, "H", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Vn[7] | 0
    });
  }
};
const Tv = /* @__PURE__ */ xv(
  () => new Iv(),
  /* @__PURE__ */ bv(1)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function ey(e, t) {
  const n = e % t;
  return n >= Jt ? n : t + n;
}
function $t(e, t, n) {
  let r = e;
  for (; t-- > Jt; )
    r *= r, r %= n;
  return r;
}
function Bv(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function Pv(e) {
  return gv(e, {
    adjustScalarBytes: "function",
    powPminus2: "function"
  }), Object.freeze({ ...e });
}
function $v(e) {
  const t = Pv(e), { P: n, type: r, adjustScalarBytes: i, powPminus2: o, randomBytes: s } = t, a = r === "x25519";
  if (!a && r !== "x448")
    throw new Error("invalid type");
  const c = s || mv, d = a ? 255n : 448n, u = a ? 32 : 56, l = a ? 9n : 5n, f = a ? 121665n : 39081n, p = a ? ms ** 254n : ms ** 447n, h = a ? 8n * ms ** 251n - fi : 4n * ms ** 445n - fi, w = p + h + fi, y = (x) => ey(x, n), b = g(l);
  function g(x) {
    return yv(y(x), u);
  }
  function v(x) {
    const k = Bd(Bn(x, u, "uCoordinate"));
    return a && (k[31] &= 127), y(cf(k));
  }
  function O(x) {
    return cf(i(Bd(Bn(x, u, "scalar"))));
  }
  function T(x, k) {
    const _ = N(v(k), O(x));
    if (_ === Jt)
      throw new Error("invalid private or public key received");
    return g(_);
  }
  function C(x) {
    return T(x, b);
  }
  const U = C, L = T;
  function $(x, k, _) {
    const B = y(x * (k - _));
    return k = y(k - B), _ = y(_ + B), { x_2: k, x_3: _ };
  }
  function N(x, k) {
    df("u", x, Jt, n), df("scalar", k, p, w);
    const _ = k, B = x;
    let A = fi, I = Jt, P = x, R = fi, H = Jt;
    for (let D = d - 1n; D >= Jt; D--) {
      const K = _ >> D & fi;
      H ^= K, { x_2: A, x_3: P } = $(H, A, P), { x_2: I, x_3: R } = $(H, I, R), H = K;
      const j = A + I, q = y(j * j), z = A - I, W = y(z * z), G = q - W, se = P + R, ie = P - R, Pe = y(ie * j), ot = y(se * z), Mn = Pe + ot, ui = Pe - ot;
      P = y(Mn * Mn), R = y(B * y(ui * ui)), A = y(q * W), I = y(G * (q + y(f * G)));
    }
    ({ x_2: A, x_3: P } = $(H, A, P)), { x_2: I, x_3: R } = $(H, I, R);
    const F = o(I);
    return y(A * F);
  }
  const M = {
    secretKey: u,
    publicKey: u,
    seed: u
  }, S = async (x) => (x === void 0 && (x = await c(u)), Bn(x, M.seed, "seed"), x), E = { randomSecretKey: S };
  return Object.freeze({
    keygen: Bv(S, U),
    getSharedSecret: L,
    getPublicKey: U,
    scalarMult: T,
    scalarMultBase: C,
    utils: E,
    GuBytes: b.slice(),
    lengths: M
  });
}
class Ov extends bl {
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
    }), this._rawKey = we(t);
  }
  async seal(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: we(t),
      additionalData: we(r)
    };
    return await this._api.encrypt(i, this._key, we(n));
  }
  async open(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: we(t),
      additionalData: we(r)
    };
    return await this._api.decrypt(i, this._key, we(n));
  }
  async _setupKey() {
    if (this._key !== void 0)
      return;
    await this._setup();
    const t = await this._importKey(this._rawKey);
    new Uint8Array(this._rawKey).fill(0), this._key = t;
  }
  async _importKey(t) {
    return await this._api.importKey("raw", t, { name: "AES-GCM" }, !0, nv);
  }
}
class Cv {
  constructor() {
    Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: vl.Aes128Gcm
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
    return new Ov(t);
  }
}
class Rv extends Cv {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: vl.Aes256Gcm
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
function lf() {
  return new Promise((e, t) => {
    t(new ml("Not supported"));
  });
}
const Uv = new Uint8Array([115, 101, 99]);
class xl {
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
    return await lf();
  }
  async open(t, n) {
    return await lf();
  }
  async export(t, n) {
    const r = we(t);
    if (r.byteLength > ha)
      throw new Xt("Too long exporter context");
    try {
      return await this._kdf.labeledExpand(this.exporterSecret, Uv, new Uint8Array(r), n);
    } catch (i) {
      throw new L0(i);
    }
  }
}
class Lv extends xl {
}
class Hv extends xl {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.enc = i;
  }
}
class ty extends xl {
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
    const n = To(t.seq, t.baseNonce.byteLength);
    return G0(t.baseNonce, n).buffer;
  }
  incrementSeq(t) {
    if (t.seq > Number.MAX_SAFE_INTEGER)
      throw new D0("Message limit reached");
    t.seq += 1;
  }
}
var Nv = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, Dv = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, oa;
class ny {
  constructor() {
    oa.set(this, Promise.resolve());
  }
  async lock() {
    let t;
    const n = new Promise((i) => {
      t = i;
    }), r = Nv(this, oa, "f");
    return Dv(this, oa, n, "f"), await r, t;
  }
}
oa = /* @__PURE__ */ new WeakMap();
var uf = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, zv = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, xo;
class Mv extends ty {
  constructor() {
    super(...arguments), xo.set(this, void 0);
  }
  async open(t, n = tt.buffer) {
    zv(this, xo, uf(this, xo, "f") ?? new ny(), "f");
    const r = await uf(this, xo, "f").lock();
    let i;
    try {
      i = await this._ctx.key.open(this.computeNonce(this._ctx), we(t), we(n));
    } catch (o) {
      throw new N0(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
xo = /* @__PURE__ */ new WeakMap();
var ff = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, Kv = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, ko;
class Fv extends ty {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), ko.set(this, void 0), this.enc = i;
  }
  async seal(t, n = tt.buffer) {
    Kv(this, ko, ff(this, ko, "f") ?? new ny(), "f");
    const r = await ff(this, ko, "f").lock();
    let i;
    try {
      i = await this._ctx.key.seal(this.computeNonce(this._ctx), we(t), we(n));
    } catch (o) {
      throw new H0(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
ko = /* @__PURE__ */ new WeakMap();
const jv = new Uint8Array([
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
]), Vv = new Uint8Array([101, 120, 112]), qv = new Uint8Array([
  105,
  110,
  102,
  111,
  95,
  104,
  97,
  115,
  104
]), Wv = new Uint8Array([107, 101, 121]), Gv = new Uint8Array([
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
]), Zv = new Uint8Array([115, 101, 99, 114, 101, 116]), Yv = new Uint8Array([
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
class Xv extends bl {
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
      throw new Xt("KemId cannot be used");
    if (this._kem = t.kem, typeof t.kdf == "number")
      throw new Xt("KdfId cannot be used");
    if (this._kdf = t.kdf, typeof t.aead == "number")
      throw new Xt("AeadId cannot be used");
    this._aead = t.aead, this._suiteId = new Uint8Array(Yv), this._suiteId.set(To(this._kem.id, 2), 4), this._suiteId.set(To(this._kdf.id, 2), 6), this._suiteId.set(To(this._aead.id, 2), 8), this._kdf.init(this._suiteId);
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
    return t.psk !== void 0 ? r = t.senderKey !== void 0 ? jn.AuthPsk : jn.Psk : r = t.senderKey !== void 0 ? jn.Auth : jn.Base, await this._keyScheduleS(r, n.sharedSecret, n.enc, t);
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
    return t.psk !== void 0 ? r = t.senderPublicKey !== void 0 ? jn.AuthPsk : jn.Psk : r = t.senderPublicKey !== void 0 ? jn.Auth : jn.Base, await this._keyScheduleR(r, n, t);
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
  async seal(t, n, r = tt.buffer) {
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
  async open(t, n, r = tt.buffer) {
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
    const i = r.psk === void 0 ? tt : ra(r.psk.id), o = await this._kdf.labeledExtract(tt, Gv, i), s = r.info === void 0 ? tt : ra(r.info), a = await this._kdf.labeledExtract(tt, qv, s), c = new Uint8Array(1 + o.byteLength + a.byteLength);
    c.set(new Uint8Array([t]), 0), c.set(new Uint8Array(o), 1), c.set(new Uint8Array(a), 1 + o.byteLength);
    const d = r.psk === void 0 ? tt : ra(r.psk.key), u = this._kdf.buildLabeledIkm(Zv, d), l = this._kdf.buildLabeledInfo(Vv, c, this._kdf.hashSize), f = await this._kdf.extractAndExpand(n, u, l, this._kdf.hashSize);
    if (this._aead.id === vl.ExportOnly)
      return { aead: this._aead, exporterSecret: f };
    const p = this._kdf.buildLabeledInfo(Wv, c, this._aead.keySize), h = await this._kdf.extractAndExpand(n, u, p, this._aead.keySize), w = this._kdf.buildLabeledInfo(jv, c, this._aead.nonceSize), y = await this._kdf.extractAndExpand(n, u, w, this._aead.nonceSize);
    return {
      aead: this._aead,
      exporterSecret: f,
      key: h,
      baseNonce: new Uint8Array(y),
      seq: 0
    };
  }
  async _keyScheduleS(t, n, r, i) {
    const o = await this._keySchedule(t, n, i);
    return o.key === void 0 ? new Hv(this._api, this._kdf, o.exporterSecret, r) : new Fv(this._api, this._kdf, o, r);
  }
  async _keyScheduleR(t, n, r) {
    const i = await this._keySchedule(t, n, r);
    return i.key === void 0 ? new Lv(this._api, this._kdf, i.exporterSecret) : new Mv(this._api, this._kdf, i);
  }
  _validateInputLength(t) {
    if (t.info !== void 0 && t.info.byteLength > j0)
      throw new Xt("Too long info");
    if (t.psk !== void 0) {
      if (t.psk.key.byteLength < of)
        throw new Xt(`PSK must have at least ${of} bytes`);
      if (t.psk.key.byteLength > ha)
        throw new Xt("Too long psk.key");
      if (t.psk.id.byteLength > ha)
        throw new Xt("Too long psk.id");
    }
  }
}
class Jv extends Xv {
}
let Qv = class extends Yh {
};
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ex = 1n, pf = 2n, tx = 3n, nx = 5n, ry = 0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffedn;
function rx(e) {
  const t = 10n, n = 20n, r = 40n, i = 80n, o = ry, a = e * e % o * e % o, c = $t(a, pf, o) * a % o, d = $t(c, ex, o) * e % o, u = $t(d, nx, o) * d % o, l = $t(u, t, o) * u % o, f = $t(l, n, o) * l % o, p = $t(f, r, o) * f % o, h = $t(p, i, o) * p % o, w = $t(h, i, o) * p % o, y = $t(w, t, o) * u % o;
  return { pow_p_5_8: $t(y, pf, o) * e % o, b2: a };
}
function ix(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const ox = /* @__PURE__ */ (() => {
  const e = ry;
  return $v({
    P: e,
    type: "x25519",
    powPminus2: (t) => {
      const { pow_p_5_8: n, b2: r } = rx(t);
      return ey($t(n, tx, e) * r, e);
    },
    adjustScalarBytes: ix
  });
})();
class sx extends Yh {
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : we(t), i = we(n);
    if (r.byteLength !== this.hashSize)
      return Qh(Tv, new Uint8Array(r), new Uint8Array(i)).buffer;
    const o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
}
class ax extends tv {
  constructor(t) {
    super("X25519", 32, ox, t);
  }
  derive(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t, n));
    } catch (r) {
      return Promise.reject(new na(r));
    }
  }
}
class cx extends J0 {
  constructor() {
    const t = new sx();
    super(rf.DhkemX25519HkdfSha256, new ax(t), t), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: rf.DhkemX25519HkdfSha256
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
function iy(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array" && "BYTES_PER_ELEMENT" in e && e.BYTES_PER_ELEMENT === 1;
}
function un(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(`${n}expected number, got ${typeof e}`);
  }
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new RangeError(`${n}expected integer >= 0, got ${e}`);
  }
}
function fn(e, t, n = "") {
  const r = iy(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`, d = s + "expected Uint8Array" + a + ", got " + c;
    throw r ? new RangeError(d) : new TypeError(d);
  }
  return e;
}
function oy(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new TypeError("Hash must wrapped by utils.createHasher");
  if (un(e.outputLen), un(e.blockLen), e.outputLen < 1)
    throw new Error('"outputLen" must be >= 1');
  if (e.blockLen < 1)
    throw new Error('"blockLen" must be >= 1');
}
function Ki(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function kl(e, t) {
  fn(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new RangeError('"digestInto() output" expected to be of length >=' + n);
}
function dx(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function pn(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Dc(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Wt(e, t) {
  return e << 32 - t | e >>> t;
}
function xs(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const lx = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function ux(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function fx(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = ux(e[t]);
  return e;
}
const hf = lx ? (e) => e : fx, sy = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", px = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function Sl(e) {
  if (fn(e), sy)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += px[e[n]];
  return t;
}
const gn = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function yf(e) {
  if (e >= gn._0 && e <= gn._9)
    return e - gn._0;
  if (e >= gn.A && e <= gn.F)
    return e - (gn.A - 10);
  if (e >= gn.a && e <= gn.f)
    return e - (gn.a - 10);
}
function El(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  if (sy)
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
    const s = yf(e.charCodeAt(o)), a = yf(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new RangeError('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function hx(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    fn(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
function dc(e, t = {}) {
  const n = (i, o) => e(o).update(i).digest(), r = e(void 0);
  return n.outputLen = r.outputLen, n.blockLen = r.blockLen, n.canXOF = r.canXOF, n.create = (i) => e(i), Object.assign(n, t), Object.freeze(n);
}
function Al(e = 32) {
  un(e, "bytesLength");
  const t = typeof globalThis == "object" ? globalThis.crypto : null;
  if (typeof t?.getRandomValues != "function")
    throw new Error("crypto.getRandomValues must be defined");
  if (e > 65536)
    throw new RangeError(`"bytesLength" expected <= 65536, got ${e}`);
  return t.getRandomValues(new Uint8Array(e));
}
const ay = (e) => ({
  // Current NIST hashAlgs suffixes used here fit in one DER subidentifier octet.
  // Larger suffix values would need base-128 OID encoding and a different length byte.
  oid: Uint8Array.from([6, 9, 96, 134, 72, 1, 101, 3, 4, 2, e])
});
function yx(e, t, n) {
  return e & t ^ ~e & n;
}
function wx(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let _l = class {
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
    this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Dc(this.buffer);
  }
  update(t) {
    Ki(this), fn(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Dc(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Ki(this), kl(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, pn(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let l = s; l < i; l++)
      n[l] = 0;
    r.setBigUint64(i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Dc(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen must be aligned to 32bit");
    const d = c / 4, u = this.get();
    if (d > u.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let l = 0; l < d; l++)
      a.setUint32(4 * l, u[l], o);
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
const Wn = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), Ze = /* @__PURE__ */ Uint32Array.from([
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
]), ks = /* @__PURE__ */ BigInt(2 ** 32 - 1), wf = /* @__PURE__ */ BigInt(32);
function gx(e, t = !1) {
  return t ? { h: Number(e & ks), l: Number(e >> wf & ks) } : { h: Number(e >> wf & ks) | 0, l: Number(e & ks) | 0 };
}
function cy(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = gx(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const gf = (e, t, n) => e >>> n, mf = (e, t, n) => e << 32 - n | t >>> n, hi = (e, t, n) => e >>> n | t << 32 - n, yi = (e, t, n) => e << 32 - n | t >>> n, Ss = (e, t, n) => e << 64 - n | t >>> n - 32, Es = (e, t, n) => e >>> n - 32 | t << 64 - n, mx = (e, t, n) => e << n | t >>> 32 - n, bx = (e, t, n) => t << n | e >>> 32 - n, vx = (e, t, n) => t << n - 32 | e >>> 64 - n, xx = (e, t, n) => e << n - 32 | t >>> 64 - n;
function mn(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const kx = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), Sx = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, Ex = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), Ax = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, _x = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), Ix = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, Tx = /* @__PURE__ */ Uint32Array.from([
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
]), Gn = /* @__PURE__ */ new Uint32Array(64);
class Bx extends _l {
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
    for (let l = 0; l < 16; l++, n += 4)
      Gn[l] = t.getUint32(n, !1);
    for (let l = 16; l < 64; l++) {
      const f = Gn[l - 15], p = Gn[l - 2], h = Wt(f, 7) ^ Wt(f, 18) ^ f >>> 3, w = Wt(p, 17) ^ Wt(p, 19) ^ p >>> 10;
      Gn[l] = w + Gn[l - 7] + h + Gn[l - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: u } = this;
    for (let l = 0; l < 64; l++) {
      const f = Wt(a, 6) ^ Wt(a, 11) ^ Wt(a, 25), p = u + f + yx(a, c, d) + Tx[l] + Gn[l] | 0, w = (Wt(r, 2) ^ Wt(r, 13) ^ Wt(r, 22)) + wx(r, i, o) | 0;
      u = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, u = u + this.H | 0, this.set(r, i, o, s, a, c, d, u);
  }
  roundClean() {
    pn(Gn);
  }
  destroy() {
    this.destroyed = !0, this.set(0, 0, 0, 0, 0, 0, 0, 0), pn(this.buffer);
  }
}
class Px extends Bx {
  // We cannot use array here since array allows indexing by variable
  // which means optimizer/compiler cannot use registers.
  A = Wn[0] | 0;
  B = Wn[1] | 0;
  C = Wn[2] | 0;
  D = Wn[3] | 0;
  E = Wn[4] | 0;
  F = Wn[5] | 0;
  G = Wn[6] | 0;
  H = Wn[7] | 0;
  constructor() {
    super(32);
  }
}
const dy = cy([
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
].map((e) => BigInt(e))), $x = dy[0], Ox = dy[1], Zn = /* @__PURE__ */ new Uint32Array(80), Yn = /* @__PURE__ */ new Uint32Array(80);
class Cx extends _l {
  constructor(t) {
    super(128, t, 16, !1);
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: s, Dh: a, Dl: c, Eh: d, El: u, Fh: l, Fl: f, Gh: p, Gl: h, Hh: w, Hl: y } = this;
    return [t, n, r, i, o, s, a, c, d, u, l, f, p, h, w, y];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c, d, u, l, f, p, h, w, y) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = s | 0, this.Dh = a | 0, this.Dl = c | 0, this.Eh = d | 0, this.El = u | 0, this.Fh = l | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = h | 0, this.Hh = w | 0, this.Hl = y | 0;
  }
  process(t, n) {
    for (let v = 0; v < 16; v++, n += 4)
      Zn[v] = t.getUint32(n), Yn[v] = t.getUint32(n += 4);
    for (let v = 16; v < 80; v++) {
      const O = Zn[v - 15] | 0, T = Yn[v - 15] | 0, C = hi(O, T, 1) ^ hi(O, T, 8) ^ gf(O, T, 7), U = yi(O, T, 1) ^ yi(O, T, 8) ^ mf(O, T, 7), L = Zn[v - 2] | 0, $ = Yn[v - 2] | 0, N = hi(L, $, 19) ^ Ss(L, $, 61) ^ gf(L, $, 6), M = yi(L, $, 19) ^ Es(L, $, 61) ^ mf(L, $, 6), S = Ex(U, M, Yn[v - 7], Yn[v - 16]), E = Ax(S, C, N, Zn[v - 7], Zn[v - 16]);
      Zn[v] = E | 0, Yn[v] = S | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: d, Dl: u, Eh: l, El: f, Fh: p, Fl: h, Gh: w, Gl: y, Hh: b, Hl: g } = this;
    for (let v = 0; v < 80; v++) {
      const O = hi(l, f, 14) ^ hi(l, f, 18) ^ Ss(l, f, 41), T = yi(l, f, 14) ^ yi(l, f, 18) ^ Es(l, f, 41), C = l & p ^ ~l & w, U = f & h ^ ~f & y, L = _x(g, T, U, Ox[v], Yn[v]), $ = Ix(L, b, O, C, $x[v], Zn[v]), N = L | 0, M = hi(r, i, 28) ^ Ss(r, i, 34) ^ Ss(r, i, 39), S = yi(r, i, 28) ^ Es(r, i, 34) ^ Es(r, i, 39), E = r & o ^ r & a ^ o & a, x = i & s ^ i & c ^ s & c;
      b = w | 0, g = y | 0, w = p | 0, y = h | 0, p = l | 0, h = f | 0, { h: l, l: f } = mn(d | 0, u | 0, $ | 0, N | 0), d = a | 0, u = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const k = kx(N, S, x);
      r = Sx(k, $, M, E), i = k | 0;
    }
    ({ h: r, l: i } = mn(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = mn(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = mn(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: d, l: u } = mn(this.Dh | 0, this.Dl | 0, d | 0, u | 0), { h: l, l: f } = mn(this.Eh | 0, this.El | 0, l | 0, f | 0), { h: p, l: h } = mn(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: w, l: y } = mn(this.Gh | 0, this.Gl | 0, w | 0, y | 0), { h: b, l: g } = mn(this.Hh | 0, this.Hl | 0, b | 0, g | 0), this.set(r, i, o, s, a, c, d, u, l, f, p, h, w, y, b, g);
  }
  roundClean() {
    pn(Zn, Yn);
  }
  destroy() {
    this.destroyed = !0, pn(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
class Rx extends Cx {
  Ah = Ze[0] | 0;
  Al = Ze[1] | 0;
  Bh = Ze[2] | 0;
  Bl = Ze[3] | 0;
  Ch = Ze[4] | 0;
  Cl = Ze[5] | 0;
  Dh = Ze[6] | 0;
  Dl = Ze[7] | 0;
  Eh = Ze[8] | 0;
  El = Ze[9] | 0;
  Fh = Ze[10] | 0;
  Fl = Ze[11] | 0;
  Gh = Ze[12] | 0;
  Gl = Ze[13] | 0;
  Hh = Ze[14] | 0;
  Hl = Ze[15] | 0;
  constructor() {
    super(64);
  }
}
const ce = /* @__PURE__ */ dc(
  () => new Px(),
  /* @__PURE__ */ ay(1)
), Pd = /* @__PURE__ */ dc(
  () => new Rx(),
  /* @__PURE__ */ ay(3)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ue = (e, t, n) => fn(e, t, n), ly = un, Z = Sl, St = (...e) => hx(...e), Fe = (e) => El(e), Il = iy, Tl = (e) => Al(e), ga = /* @__PURE__ */ BigInt(0), $d = /* @__PURE__ */ BigInt(1);
function kr(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function Bl(e) {
  if (typeof e == "bigint") {
    if (!sa(e))
      throw new RangeError("positive bigint expected, got " + e);
  } else
    ly(e);
  return e;
}
function ma(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected number, got type=" + typeof e);
  }
  if (!Number.isSafeInteger(e)) {
    const n = t && `"${t}" `;
    throw new RangeError(n + "expected safe integer, got " + e);
  }
}
function As(e) {
  const t = Bl(e).toString(16);
  return t.length & 1 ? "0" + t : t;
}
function uy(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  return e === "" ? ga : BigInt("0x" + e);
}
function ss(e) {
  return uy(Sl(e));
}
function Fi(e) {
  return uy(Sl(Od(fn(e)).reverse()));
}
function Pl(e, t) {
  if (un(t), t === 0)
    throw new RangeError("zero length");
  e = Bl(e);
  const n = e.toString(16);
  if (n.length > t * 2)
    throw new RangeError("number too large");
  return El(n.padStart(t * 2, "0"));
}
function fy(e, t) {
  return Pl(e, t).reverse();
}
function Ux(e, t) {
  if (e = ue(e), t = ue(t), e.length !== t.length)
    return !1;
  let n = 0;
  for (let r = 0; r < e.length; r++)
    n |= e[r] ^ t[r];
  return n === 0;
}
function Od(e) {
  return Uint8Array.from(ue(e));
}
function Lx(e) {
  if (typeof e != "string")
    throw new TypeError("ascii string expected, got " + typeof e);
  return Uint8Array.from(e, (t, n) => {
    const r = t.charCodeAt(0);
    if (t.length !== 1 || r > 127)
      throw new RangeError(`string contains non-ASCII character "${e[n]}" with code ${r} at position ${n}`);
    return r;
  });
}
const sa = (e) => typeof e == "bigint" && ga <= e;
function Hx(e, t, n) {
  return sa(e) && sa(t) && sa(n) && t <= e && e < n;
}
function ba(e, t, n, r) {
  if (!Hx(t, n, r))
    throw new RangeError("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function $l(e) {
  if (e < ga)
    throw new Error("expected non-negative bigint, got " + e);
  let t;
  for (t = 0; e > ga; e >>= $d, t += 1)
    ;
  return t;
}
const Ol = (e) => ($d << BigInt(e)) - $d;
function Nx(e, t, n) {
  if (un(e, "hashLen"), un(t, "qByteLen"), typeof n != "function")
    throw new TypeError("hmacFn must be a function");
  const r = (y) => new Uint8Array(y), i = Uint8Array.of(), o = Uint8Array.of(0), s = Uint8Array.of(1), a = 1e3;
  let c = r(e), d = r(e), u = 0;
  const l = () => {
    c.fill(1), d.fill(0), u = 0;
  }, f = (...y) => n(d, St(c, ...y)), p = (y = i) => {
    d = f(o, y), c = f(), y.length !== 0 && (d = f(s, y), c = f());
  }, h = () => {
    if (u++ >= a)
      throw new Error("drbg: tried max amount of iterations");
    let y = 0;
    const b = [];
    for (; y < t; ) {
      c = f();
      const g = c.slice();
      b.push(g), y += c.length;
    }
    return St(...b);
  };
  return (y, b) => {
    l(), p(y);
    let g;
    for (; (g = b(h())) === void 0; )
      p();
    return l(), g;
  };
}
function no(e, t = {}, n = {}) {
  if (Object.prototype.toString.call(e) !== "[object Object]")
    throw new TypeError("expected valid options object");
  function r(o, s, a) {
    if (!a && s !== "function" && !Object.hasOwn(e, o))
      throw new TypeError(`param "${o}" is invalid: expected own property`);
    const c = e[o];
    if (a && c === void 0)
      return;
    const d = typeof c;
    if (d !== s || c === null)
      throw new TypeError(`param "${o}" is invalid: expected ${s}, got ${d}`);
  }
  const i = (o, s) => Object.entries(o).forEach(([a, c]) => r(a, c, s));
  i(t, !1), i(n, !0);
}
const bf = () => {
  throw new Error("not implemented");
};
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Qe = /* @__PURE__ */ BigInt(0), Ce = /* @__PURE__ */ BigInt(1), Ur = /* @__PURE__ */ BigInt(2), py = /* @__PURE__ */ BigInt(3), hy = /* @__PURE__ */ BigInt(4), yy = /* @__PURE__ */ BigInt(5), Dx = /* @__PURE__ */ BigInt(7), wy = /* @__PURE__ */ BigInt(8), zx = /* @__PURE__ */ BigInt(9), gy = /* @__PURE__ */ BigInt(16);
function Le(e, t) {
  if (t <= Qe)
    throw new Error("mod: expected positive modulus, got " + t);
  const n = e % t;
  return n >= Qe ? n : t + n;
}
function Ie(e, t, n) {
  if (t < Qe)
    throw new Error("pow2: expected non-negative exponent, got " + t);
  let r = e;
  for (; t-- > Qe; )
    r *= r, r %= n;
  return r;
}
function vf(e, t) {
  if (e === Qe)
    throw new Error("invert: expected non-zero number");
  if (t <= Qe)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = Le(e, t), r = t, i = Qe, o = Ce;
  for (; n !== Qe; ) {
    const a = r / n, c = r - n * a, d = i - o * a;
    r = n, n = c, i = o, o = d;
  }
  if (r !== Ce)
    throw new Error("invert: does not exist");
  return Le(i, t);
}
function Cl(e, t, n) {
  const r = e;
  if (!r.eql(r.sqr(t), n))
    throw new Error("Cannot find square root");
}
function my(e, t) {
  const n = e, r = (n.ORDER + Ce) / hy, i = n.pow(t, r);
  return Cl(n, i, t), i;
}
function Mx(e, t) {
  const n = e, r = (n.ORDER - yy) / wy, i = n.mul(t, Ur), o = n.pow(i, r), s = n.mul(t, o), a = n.mul(n.mul(s, Ur), o), c = n.mul(s, n.sub(a, n.ONE));
  return Cl(n, c, t), c;
}
function Kx(e) {
  const t = lc(e), n = by(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), s = (e + Dx) / gy;
  return ((a, c) => {
    const d = a;
    let u = d.pow(c, s), l = d.mul(u, r);
    const f = d.mul(u, i), p = d.mul(u, o), h = d.eql(d.sqr(l), c), w = d.eql(d.sqr(f), c);
    u = d.cmov(u, l, h), l = d.cmov(p, f, w);
    const y = d.eql(d.sqr(l), c), b = d.cmov(u, l, y);
    return Cl(d, b, c), b;
  });
}
function by(e) {
  if (e < py)
    throw new Error("sqrt is not defined for small field");
  let t = e - Ce, n = 0;
  for (; t % Ur === Qe; )
    t /= Ur, n++;
  let r = Ur;
  const i = lc(e);
  for (; xf(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return my;
  let o = i.pow(r, t);
  const s = (t + Ce) / Ur;
  return function(c, d) {
    const u = c;
    if (u.is0(d))
      return d;
    if (xf(u, d) !== 1)
      throw new Error("Cannot find square root");
    let l = n, f = u.mul(u.ONE, o), p = u.pow(d, t), h = u.pow(d, s);
    for (; !u.eql(p, u.ONE); ) {
      if (u.is0(p))
        return u.ZERO;
      let w = 1, y = u.sqr(p);
      for (; !u.eql(y, u.ONE); )
        if (w++, y = u.sqr(y), w === l)
          throw new Error("Cannot find square root");
      const b = Ce << BigInt(l - w - 1), g = u.pow(f, b);
      l = w, f = u.sqr(g), p = u.mul(p, f), h = u.mul(h, g);
    }
    return h;
  };
}
function Fx(e) {
  return e % hy === py ? my : e % wy === yy ? Mx : e % gy === zx ? Kx(e) : by(e);
}
const Pr = (e, t) => (Le(e, t) & Ce) === Ce, jx = [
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
function Vx(e) {
  const t = {
    ORDER: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = jx.reduce((r, i) => (r[i] = "function", r), t);
  if (no(e, n), ma(e.BYTES, "BYTES"), ma(e.BITS, "BITS"), e.BYTES < 1 || e.BITS < 1)
    throw new Error("invalid field: expected BYTES/BITS > 0");
  if (e.ORDER <= Ce)
    throw new Error("invalid field: expected ORDER > 1, got " + e.ORDER);
  return e;
}
function qx(e, t, n) {
  const r = e;
  if (n < Qe)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === Qe)
    return r.ONE;
  if (n === Ce)
    return t;
  let i = r.ONE, o = t;
  for (; n > Qe; )
    n & Ce && (i = r.mul(i, o)), o = r.sqr(o), n >>= Ce;
  return i;
}
function vy(e, t, n = !1) {
  const r = e, i = new Array(t.length).fill(n ? r.ZERO : void 0), o = t.reduce((a, c, d) => r.is0(c) ? a : (i[d] = a, r.mul(a, c)), r.ONE), s = r.inv(o);
  return t.reduceRight((a, c, d) => r.is0(c) ? a : (i[d] = r.mul(a, i[d]), r.mul(a, c)), s), i;
}
function xf(e, t) {
  const n = e, r = (n.ORDER - Ce) / Ur, i = n.pow(t, r), o = n.eql(i, n.ONE), s = n.eql(i, n.ZERO), a = n.eql(i, n.neg(n.ONE));
  if (!o && !s && !a)
    throw new Error("invalid Legendre symbol result");
  return o ? 1 : s ? 0 : -1;
}
function Wx(e, t) {
  if (t !== void 0 && ly(t), e <= Qe)
    throw new Error("invalid n length: expected positive n, got " + e);
  if (t !== void 0 && t < 1)
    throw new Error("invalid n length: expected positive bit length, got " + t);
  const n = $l(e);
  if (t !== void 0 && t < n)
    throw new Error(`invalid n length: expected bit length (${n}) >= n.length (${t})`);
  const r = t !== void 0 ? t : n, i = Math.ceil(r / 8);
  return { nBitLength: r, nByteLength: i };
}
const kf = /* @__PURE__ */ new WeakMap();
class xy {
  ORDER;
  BITS;
  BYTES;
  isLE;
  ZERO = Qe;
  ONE = Ce;
  _lengths;
  _mod;
  constructor(t, n = {}) {
    if (t <= Ce)
      throw new Error("invalid field: expected ORDER > 1, got " + t);
    let r;
    this.isLE = !1, n != null && typeof n == "object" && (typeof n.BITS == "number" && (r = n.BITS), typeof n.sqrt == "function" && Object.defineProperty(this, "sqrt", { value: n.sqrt, enumerable: !0 }), typeof n.isLE == "boolean" && (this.isLE = n.isLE), n.allowedLengths && (this._lengths = Object.freeze(n.allowedLengths.slice())), typeof n.modFromBytes == "boolean" && (this._mod = n.modFromBytes));
    const { nBitLength: i, nByteLength: o } = Wx(t, r);
    if (o > 2048)
      throw new Error("invalid field: expected ORDER of <= 2048 bytes");
    this.ORDER = t, this.BITS = i, this.BYTES = o, Object.freeze(this);
  }
  create(t) {
    return Le(t, this.ORDER);
  }
  isValid(t) {
    if (typeof t != "bigint")
      throw new TypeError("invalid field element: expected bigint, got " + typeof t);
    return Qe <= t && t < this.ORDER;
  }
  is0(t) {
    return t === Qe;
  }
  // is valid and invertible
  isValidNot0(t) {
    return !this.is0(t) && this.isValid(t);
  }
  isOdd(t) {
    return (t & Ce) === Ce;
  }
  neg(t) {
    return Le(-t, this.ORDER);
  }
  eql(t, n) {
    return t === n;
  }
  sqr(t) {
    return Le(t * t, this.ORDER);
  }
  add(t, n) {
    return Le(t + n, this.ORDER);
  }
  sub(t, n) {
    return Le(t - n, this.ORDER);
  }
  mul(t, n) {
    return Le(t * n, this.ORDER);
  }
  pow(t, n) {
    return qx(this, t, n);
  }
  div(t, n) {
    return Le(t * vf(n, this.ORDER), this.ORDER);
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
    return vf(t, this.ORDER);
  }
  sqrt(t) {
    let n = kf.get(this);
    return n || kf.set(this, n = Fx(this.ORDER)), n(this, t);
  }
  toBytes(t) {
    return this.isLE ? fy(t, this.BYTES) : Pl(t, this.BYTES);
  }
  fromBytes(t, n = !1) {
    ue(t);
    const { _lengths: r, BYTES: i, isLE: o, ORDER: s, _mod: a } = this;
    if (r) {
      if (t.length < 1 || !r.includes(t.length) || t.length > i)
        throw new Error("Field.fromBytes: expected " + r + " bytes, got " + t.length);
      const d = new Uint8Array(i);
      d.set(t, o ? 0 : d.length - t.length), t = d;
    }
    if (t.length !== i)
      throw new Error("Field.fromBytes: expected " + i + " bytes, got " + t.length);
    let c = o ? Fi(t) : ss(t);
    if (a && (c = Le(c, s)), !n && !this.isValid(c))
      throw new Error("invalid field element: outside of range 0..ORDER");
    return c;
  }
  // TODO: we don't need it here, move out to separate fn
  invertBatch(t) {
    return vy(this, t);
  }
  // We can't move this out because Fp6, Fp12 implement it
  // and it's unclear what to return in there.
  cmov(t, n, r) {
    return kr(r, "condition"), r ? n : t;
  }
}
Object.freeze(xy.prototype);
function lc(e, t = {}) {
  return new xy(e, t);
}
function ky(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  if (e <= Ce)
    throw new Error("field order must be greater than 1");
  const t = $l(e - Ce);
  return Math.ceil(t / 8);
}
function Sy(e) {
  const t = ky(e);
  return t + Math.ceil(t / 2);
}
function Ey(e, t, n = !1) {
  ue(e);
  const r = e.length, i = ky(t), o = Math.max(Sy(t), 16);
  if (r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const s = n ? Fi(e) : ss(e), a = Le(s, t - Ce) + Ce;
  return n ? fy(a, i) : Pl(a, i);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ji = /* @__PURE__ */ BigInt(0), Lr = /* @__PURE__ */ BigInt(1);
function va(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function Bo(e, t) {
  const n = vy(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function Ay(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function zc(e, t) {
  Ay(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = Ol(e), s = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: s };
}
function Sf(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: s } = n;
  let a = Number(e & i), c = e >> s;
  a > r && (a -= o, c += Lr);
  const d = t * r, u = d + Math.abs(a) - 1, l = a === 0, f = a < 0, p = t % 2 !== 0;
  return { nextN: c, offset: u, isZero: l, isNeg: f, isNegF: p, offsetF: d };
}
const Mc = /* @__PURE__ */ new WeakMap(), _y = /* @__PURE__ */ new WeakMap();
function Kc(e) {
  return _y.get(e) || 1;
}
function Ef(e) {
  if (e !== ji)
    throw new Error("invalid wNAF");
}
let Iy = class {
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
    for (; n > ji; )
      n & Lr && (r = r.add(i)), i = i.double(), n >>= Lr;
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
    const { windows: r, windowSize: i } = zc(n, this.bits), o = [];
    let s = t, a = s;
    for (let c = 0; c < r; c++) {
      a = s, o.push(a);
      for (let d = 1; d < i; d++)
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
    const s = zc(t, this.bits);
    for (let a = 0; a < s.windows; a++) {
      const { nextN: c, offset: d, isZero: u, isNeg: l, isNegF: f, offsetF: p } = Sf(r, a, s);
      r = c, u ? o = o.add(va(f, n[p])) : i = i.add(va(l, n[d]));
    }
    return Ef(r), { p: i, f: o };
  }
  /**
   * Implements unsafe EC multiplication using precomputed tables
   * and w-ary non-adjacent form.
   * @param acc - accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = zc(t, this.bits);
    for (let s = 0; s < o.windows && r !== ji; s++) {
      const { nextN: a, offset: c, isZero: d, isNeg: u } = Sf(r, s, o);
      if (r = a, !d) {
        const l = n[c];
        i = i.add(u ? l.negate() : l);
      }
    }
    return Ef(r), i;
  }
  getPrecomputes(t, n, r) {
    let i = Mc.get(n);
    return i || (i = this.precomputeWindow(n, t), t !== 1 && (typeof r == "function" && (i = r(i)), Mc.set(n, i))), i;
  }
  cached(t, n, r) {
    const i = Kc(t);
    return this.wNAF(i, this.getPrecomputes(i, t, r), n);
  }
  unsafe(t, n, r, i) {
    const o = Kc(t);
    return o === 1 ? this._unsafeLadder(t, n, i) : this.wNAFUnsafe(o, this.getPrecomputes(o, t, r), n, i);
  }
  // We calculate precomputes for elliptic curve point multiplication
  // using windowed method. This specifies window size and
  // stores precomputed values. Usually only base point would be precomputed.
  createCache(t, n) {
    Ay(n, this.bits), _y.set(t, n), Mc.delete(t);
  }
  hasCache(t) {
    return Kc(t) !== 1;
  }
};
function Gx(e, t, n, r) {
  let i = t, o = e.ZERO, s = e.ZERO;
  for (; n > ji || r > ji; )
    n & Lr && (o = o.add(i)), r & Lr && (s = s.add(i)), i = i.double(), n >>= Lr, r >>= Lr;
  return { p1: o, p2: s };
}
function Af(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return Vx(t), t;
  } else
    return lc(e, { isLE: n });
}
function Ty(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const d = t[c];
    if (!(typeof d == "bigint" && d > ji))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = Af(t.p, n.Fp, r), o = Af(t.n, n.Fn, r), a = ["Gx", "Gy", "a", e === "weierstrass" ? "b" : "d"];
  for (const c of a)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
function Rl(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Xn = /* @__PURE__ */ BigInt(0), je = /* @__PURE__ */ BigInt(1), Fc = /* @__PURE__ */ BigInt(2), Zx = /* @__PURE__ */ BigInt(8);
function Yx(e, t, n, r) {
  const i = e.sqr(n), o = e.sqr(r), s = e.add(e.mul(t.a, i), o), a = e.add(e.ONE, e.mul(t.d, e.mul(i, o)));
  return e.eql(s, a);
}
function Xx(e, t = {}) {
  const n = t, r = Ty("edwards", e, n, n.FpFnLE), { Fp: i, Fn: o } = r;
  let s = r.CURVE;
  const { h: a } = s;
  no(n, {}, { uvRatio: "function" });
  const c = Fc << BigInt(o.BYTES * 8) - je, d = (w) => i.create(w), u = n.uvRatio === void 0 ? (w, y) => {
    try {
      return { isValid: !0, value: i.sqrt(i.div(w, y)) };
    } catch {
      return { isValid: !1, value: Xn };
    }
  } : n.uvRatio;
  if (!Yx(i, s, s.Gx, s.Gy))
    throw new Error("bad curve params: generator point");
  function l(w, y, b = !1) {
    const g = b ? je : Xn;
    return ba("coordinate " + w, y, g, c), y;
  }
  function f(w) {
    if (!(w instanceof p))
      throw new Error("EdwardsPoint expected");
  }
  class p {
    // base / generator point
    static BASE = new p(s.Gx, s.Gy, je, d(s.Gx * s.Gy));
    // zero / infinity / identity point
    static ZERO = new p(Xn, je, je, Xn);
    // 0, 1, 1, 0
    // math field
    static Fp = i;
    // scalar field
    static Fn = o;
    X;
    Y;
    Z;
    T;
    constructor(y, b, g, v) {
      this.X = l("x", y), this.Y = l("y", b), this.Z = l("z", g, !0), this.T = l("t", v), Object.freeze(this);
    }
    static CURVE() {
      return s;
    }
    /**
     * Create one extended Edwards point from affine coordinates.
     * Does NOT validate that the point is on-curve or torsion-free.
     * Use `.assertValidity()` on adversarial inputs.
     */
    static fromAffine(y) {
      if (y instanceof p)
        throw new Error("extended point not allowed");
      const { x: b, y: g } = y || {};
      return l("x", b), l("y", g), new p(b, g, je, d(b * g));
    }
    // Uses algo from RFC8032 5.1.3.
    static fromBytes(y, b = !1) {
      const g = i.BYTES, { a: v, d: O } = s;
      y = Od(ue(y, g, "point")), kr(b, "zip215");
      const T = Od(y), C = y[g - 1];
      T[g - 1] = C & -129;
      const U = Fi(T), L = b ? c : i.ORDER;
      ba("point.y", U, Xn, L);
      const $ = d(U * U), N = d($ - je), M = d(O * $ - v);
      let { isValid: S, value: E } = u(N, M);
      if (!S)
        throw new Error("bad point: invalid y coordinate");
      const x = (E & je) === je, k = (C & 128) !== 0;
      if (!b && E === Xn && k)
        throw new Error("bad point: x=0 and x_0=1");
      return k !== x && (E = d(-E)), p.fromAffine({ x: E, y: U });
    }
    static fromHex(y, b = !1) {
      return p.fromBytes(Fe(y), b);
    }
    get x() {
      return this.toAffine().x;
    }
    get y() {
      return this.toAffine().y;
    }
    precompute(y = 8, b = !0) {
      return h.createCache(this, y), b || this.multiply(Fc), this;
    }
    // Useful in fromAffine() - not for fromBytes(), which always created valid points.
    assertValidity() {
      const y = this, { a: b, d: g } = s;
      if (y.is0())
        throw new Error("bad point: ZERO");
      const { X: v, Y: O, Z: T, T: C } = y, U = d(v * v), L = d(O * O), $ = d(T * T), N = d($ * $), M = d(U * b), S = d($ * d(M + L)), E = d(N + d(g * d(U * L)));
      if (S !== E)
        throw new Error("bad point: equation left != right (1)");
      const x = d(v * O), k = d(T * C);
      if (x !== k)
        throw new Error("bad point: equation left != right (2)");
    }
    // Compare one point to another.
    equals(y) {
      f(y);
      const { X: b, Y: g, Z: v } = this, { X: O, Y: T, Z: C } = y, U = d(b * C), L = d(O * v), $ = d(g * C), N = d(T * v);
      return U === L && $ === N;
    }
    is0() {
      return this.equals(p.ZERO);
    }
    negate() {
      return new p(d(-this.X), this.Y, this.Z, d(-this.T));
    }
    // Fast algo for doubling Extended Point.
    // https://hyperelliptic.org/EFD/g1p/auto-twisted-extended.html#doubling-dbl-2008-hwcd
    // Cost: 4M + 4S + 1*a + 6add + 1*2.
    double() {
      const { a: y } = s, { X: b, Y: g, Z: v } = this, O = d(b * b), T = d(g * g), C = d(Fc * d(v * v)), U = d(y * O), L = b + g, $ = d(d(L * L) - O - T), N = U + T, M = N - C, S = U - T, E = d($ * M), x = d(N * S), k = d($ * S), _ = d(M * N);
      return new p(E, x, _, k);
    }
    // Fast algo for adding 2 Extended Points.
    // https://hyperelliptic.org/EFD/g1p/auto-twisted-extended.html#addition-add-2008-hwcd
    // Cost: 9M + 1*a + 1*d + 7add.
    add(y) {
      f(y);
      const { a: b, d: g } = s, { X: v, Y: O, Z: T, T: C } = this, { X: U, Y: L, Z: $, T: N } = y, M = d(v * U), S = d(O * L), E = d(C * g * N), x = d(T * $), k = d((v + O) * (U + L) - M - S), _ = x - E, B = x + E, A = d(S - b * M), I = d(k * _), P = d(B * A), R = d(k * A), H = d(_ * B);
      return new p(I, P, H, R);
    }
    subtract(y) {
      return f(y), this.add(y.negate());
    }
    // Constant-time multiplication.
    multiply(y) {
      if (!o.isValidNot0(y))
        throw new RangeError("invalid scalar: expected 1 <= sc < curve.n");
      const { p: b, f: g } = h.cached(this, y, (v) => Bo(p, v));
      return Bo(p, [b, g])[0];
    }
    // Non-constant-time multiplication. Uses double-and-add algorithm.
    // It's faster, but should only be used when you don't care about
    // an exposed private key e.g. sig verification.
    // Keeps the same subgroup-scalar contract: 0 is allowed for public-scalar callers, but
    // n and larger values are rejected instead of being reduced mod n to the identity point.
    multiplyUnsafe(y) {
      if (!o.isValid(y))
        throw new RangeError("invalid scalar: expected 0 <= sc < curve.n");
      return y === Xn ? p.ZERO : this.is0() || y === je ? this : h.unsafe(this, y, (b) => Bo(p, b));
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
    toAffine(y) {
      const b = this;
      let g = y;
      const { X: v, Y: O, Z: T } = b, C = b.is0();
      g == null && (g = C ? Zx : i.inv(T));
      const U = d(v * g), L = d(O * g), $ = i.mul(T, g);
      if (C)
        return { x: Xn, y: je };
      if ($ !== je)
        throw new Error("invZ was invalid");
      return { x: U, y: L };
    }
    clearCofactor() {
      return a === je ? this : this.multiplyUnsafe(a);
    }
    toBytes() {
      const { x: y, y: b } = this.toAffine(), g = i.toBytes(b);
      return g[g.length - 1] |= y & je ? 128 : 0, g;
    }
    toHex() {
      return Z(this.toBytes());
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const h = new Iy(p, o.BITS);
  return o.BITS >= 8 && p.BASE.precompute(8), Object.freeze(p.prototype), Object.freeze(p), p;
}
class Jx {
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
    bf();
  }
  static fromHex(t) {
    bf();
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
    return Z(this.toBytes());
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
function Qx(e, t, n = {}) {
  if (typeof t != "function")
    throw new Error('"hash" function param is required');
  const r = t, i = n;
  no(i, {}, {
    adjustScalarBytes: "function",
    randomBytes: "function",
    domain: "function",
    prehash: "function",
    zip215: "boolean",
    mapToCurve: "function"
  });
  const { prehash: o } = i, { BASE: s, Fp: a, Fn: c } = e, d = r.outputLen, u = 2 * a.BYTES;
  if (d !== void 0 && (ma(d, "hash.outputLen"), d !== u))
    throw new Error(`hash.outputLen must be ${u}, got ${d}`);
  const l = i.randomBytes === void 0 ? Tl : i.randomBytes, f = i.adjustScalarBytes === void 0 ? (S) => S : i.adjustScalarBytes, p = i.domain === void 0 ? (S, E, x) => {
    if (kr(x, "phflag"), E.length || x)
      throw new Error("Contexts/pre-hash are not supported");
    return S;
  } : i.domain;
  function h(S) {
    return c.create(Fi(S));
  }
  function w(S) {
    const E = U.secretKey;
    ue(S, U.secretKey, "secretKey");
    const x = ue(r(S), 2 * E, "hashedSecretKey"), k = f(x.slice(0, E)), _ = x.slice(E, 2 * E), B = h(k);
    return { head: k, prefix: _, scalar: B };
  }
  function y(S) {
    const { head: E, prefix: x, scalar: k } = w(S), _ = s.multiply(k), B = _.toBytes();
    return { head: E, prefix: x, scalar: k, point: _, pointBytes: B };
  }
  function b(S) {
    return y(S).pointBytes;
  }
  function g(S = Uint8Array.of(), ...E) {
    const x = St(...E);
    return h(r(p(x, ue(S, void 0, "context"), !!o)));
  }
  function v(S, E, x = {}) {
    S = ue(S, void 0, "message"), o && (S = o(S));
    const { prefix: k, scalar: _, pointBytes: B } = y(E), A = g(x.context, k, S), I = s.multiply(A).toBytes(), P = g(x.context, I, B, S), R = c.create(A + P * _);
    if (!c.isValid(R))
      throw new Error("sign failed: invalid s");
    const H = St(I, c.toBytes(R));
    return ue(H, U.signature, "result");
  }
  const O = {
    zip215: i.zip215
  };
  function T(S, E, x, k = O) {
    const { context: _ } = k, B = k.zip215 === void 0 ? !!O.zip215 : k.zip215, A = U.signature;
    S = ue(S, A, "signature"), E = ue(E, void 0, "message"), x = ue(x, U.publicKey, "publicKey"), B !== void 0 && kr(B, "zip215"), o && (E = o(E));
    const I = A / 2, P = S.subarray(0, I), R = Fi(S.subarray(I, A));
    let H, F, D;
    try {
      H = e.fromBytes(x, B), F = e.fromBytes(P, B), D = s.multiplyUnsafe(R);
    } catch {
      return !1;
    }
    if (!B && H.isSmallOrder())
      return !1;
    const K = g(_, P, x, E);
    return F.add(H.multiplyUnsafe(K)).subtract(D).clearCofactor().is0();
  }
  const C = a.BYTES, U = {
    secretKey: C,
    publicKey: C,
    signature: 2 * C,
    seed: C
  };
  function L(S) {
    return S = S === void 0 ? l(U.seed) : S, ue(S, U.seed, "seed");
  }
  function $(S) {
    return Il(S) && S.length === U.secretKey;
  }
  function N(S, E) {
    try {
      return !!e.fromBytes(S, E === void 0 ? O.zip215 : E);
    } catch {
      return !1;
    }
  }
  const M = {
    getExtendedPublicKey: y,
    randomSecretKey: L,
    isValidSecretKey: $,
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
    toMontgomery(S) {
      const { y: E } = e.fromBytes(S), x = U.publicKey, k = x === 32;
      if (!k && x !== 57)
        throw new Error("only defined for 25519 and 448");
      const _ = k ? a.div(je + E, je - E) : a.div(E - je, E + je);
      return a.toBytes(_);
    },
    toMontgomerySecret(S) {
      const E = U.secretKey;
      ue(S, E);
      const x = r(S.subarray(0, E));
      return f(x).subarray(0, E);
    }
  };
  return Object.freeze(U), Object.freeze(M), Object.freeze({
    keygen: Rl(L, b),
    getPublicKey: b,
    sign: v,
    verify: T,
    utils: M,
    Point: e,
    lengths: U
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const e1 = /* @__PURE__ */ BigInt(0), Po = /* @__PURE__ */ BigInt(1), _f = /* @__PURE__ */ BigInt(2), t1 = /* @__PURE__ */ BigInt(5), n1 = /* @__PURE__ */ BigInt(8), Do = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffed"), By = {
  p: Do,
  n: BigInt("0x1000000000000000000000000000000014def9dea2f79cd65812631a5cf5d3ed"),
  h: n1,
  a: BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffec"),
  d: BigInt("0x52036cee2b6ffe738cc740797779e89800700a4d4141d8ab75eb4dca135978a3"),
  Gx: BigInt("0x216936d3cd6e53fec0a4e231fdd6dc5c692cc7609525a7b2c9562d608f25d51a"),
  Gy: BigInt("0x6666666666666666666666666666666666666666666666666666666666666658")
};
function r1(e) {
  const t = BigInt(10), n = BigInt(20), r = BigInt(40), i = BigInt(80), o = Do, a = e * e % o * e % o, c = Ie(a, _f, o) * a % o, d = Ie(c, Po, o) * e % o, u = Ie(d, t1, o) * d % o, l = Ie(u, t, o) * u % o, f = Ie(l, n, o) * l % o, p = Ie(f, r, o) * f % o, h = Ie(p, i, o) * p % o, w = Ie(h, i, o) * p % o, y = Ie(w, t, o) * u % o;
  return { pow_p_5_8: Ie(y, _f, o) * e % o, b2: a };
}
function i1(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const Cd = /* @__PURE__ */ BigInt("19681161376707505956807079304988542015446066515923890162744021073123829784752");
function Py(e, t) {
  const n = Do, r = Le(t * t * t, n), i = Le(r * r * t, n), o = r1(e * i).pow_p_5_8;
  let s = Le(e * r * o, n);
  const a = Le(t * s * s, n), c = s, d = Le(s * Cd, n), u = a === e, l = a === Le(-e, n), f = a === Le(-e * Cd, n);
  return u && (s = c), (l || f) && (s = d), Pr(s, n) && (s = Le(-s, n)), { isValid: u || l, value: s };
}
const Hr = /* @__PURE__ */ Xx(By, { uvRatio: Py }), $r = Hr.Fp, o1 = Hr.Fn;
function s1(e) {
  return Qx(Hr, Pd, Object.assign({ adjustScalarBytes: i1, zip215: !0 }, e));
}
const dt = /* @__PURE__ */ s1({}), If = Cd, a1 = /* @__PURE__ */ BigInt("54469307008909316920995813868745141605393597292927456921205312896311721017578"), Tf = (e) => Py(Po, e), c1 = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"), d1 = (e) => $r.create(Fi(e) & c1);
class ft extends Jx {
  // Do NOT change syntax: the following gymnastics is done,
  // because typescript strips comments, which makes bundlers disable tree-shaking.
  // prettier-ignore
  static BASE = new ft(Hr.BASE);
  // prettier-ignore
  static ZERO = new ft(Hr.ZERO);
  // prettier-ignore
  static Fp = $r;
  // prettier-ignore
  static Fn = o1;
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
    return new ft(Hr.fromAffine(t));
  }
  assertSame(t) {
    if (!(t instanceof ft))
      throw new Error("RistrettoPoint expected");
  }
  init(t) {
    return new ft(t);
  }
  static fromBytes(t) {
    fn(t, 32);
    const { a: n, d: r } = By, i = Do, o = (O) => $r.create(O), s = d1(t);
    if (!Ux($r.toBytes(s), t) || Pr(s, i))
      throw new Error("invalid ristretto255 encoding 1");
    const a = o(s * s), c = o(Po + n * a), d = o(Po - n * a), u = o(c * c), l = o(d * d), f = o(n * r * u - l), { isValid: p, value: h } = Tf(o(f * l)), w = o(h * d), y = o(h * w * f);
    let b = o((s + s) * w);
    Pr(b, i) && (b = o(-b));
    const g = o(c * y), v = o(b * g);
    if (!p || Pr(v, i) || g === e1)
      throw new Error("invalid ristretto255 encoding 2");
    return new ft(new Hr(b, g, Po, v));
  }
  /**
   * Converts ristretto-encoded string to ristretto point.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-decode).
   * @param hex - Ristretto-encoded 32 bytes. Not every 32-byte string is valid ristretto encoding
   */
  static fromHex(t) {
    return ft.fromBytes(El(t));
  }
  /**
   * Encodes ristretto point to Uint8Array.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-encode).
   */
  toBytes() {
    let { X: t, Y: n, Z: r, T: i } = this.ep;
    const o = Do, s = (y) => $r.create(y), a = s(s(r + n) * s(r - n)), c = s(t * n), d = s(c * c), { value: u } = Tf(s(a * d)), l = s(u * a), f = s(u * c), p = s(l * f * i);
    let h;
    if (Pr(i * p, o)) {
      let y = s(n * If), b = s(t * If);
      t = y, n = b, h = s(l * a1);
    } else
      h = f;
    Pr(t * p, o) && (n = s(-n));
    let w = s((r - n) * h);
    return Pr(w, o) && (w = s(-w)), $r.toBytes(w);
  }
  /**
   * Compares two Ristretto points.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-equals).
   */
  equals(t) {
    this.assertSame(t);
    const { X: n, Y: r } = this.ep, { X: i, Y: o } = t.ep, s = (d) => $r.create(d), a = s(n * o) === s(r * i), c = s(r * o) === s(n * i);
    return a || c;
  }
  is0() {
    return this.equals(ft.ZERO);
  }
}
Object.freeze(ft.BASE);
Object.freeze(ft.ZERO);
Object.freeze(ft.prototype);
Object.freeze(ft);
class Bf {
  oHash;
  iHash;
  blockLen;
  outputLen;
  canXOF = !1;
  finished = !1;
  destroyed = !1;
  constructor(t, n) {
    if (oy(t), fn(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), pn(i);
  }
  update(t) {
    return Ki(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    Ki(this), kl(t, this), this.finished = !0;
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
const Rd = /* @__PURE__ */ (() => {
  const e = ((t, n, r) => new Bf(t, n).update(r).digest());
  return e.create = (t, n) => new Bf(t, n), e;
})();
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Pf = (e, t) => (e + (e >= 0 ? t : -t) / $y) / t;
function l1(e, t, n) {
  ba("scalar", e, Qt, n);
  const [[r, i], [o, s]] = t, a = Pf(s * e, n), c = Pf(-i * e, n);
  let d = e - a * r - c * o, u = -a * i - c * s;
  const l = d < Qt, f = u < Qt;
  l && (d = -d), f && (u = -u);
  const p = Ol(Math.ceil($l(n) / 2)) + yr;
  if (d < Qt || d >= p || u < Qt || u >= p)
    throw new Error("splitScalar (endomorphism): failed for k");
  return { k1neg: l, k1: d, k2neg: f, k2: u };
}
function Ud(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function jc(e, t) {
  no(e);
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return kr(n.lowS, "lowS"), kr(n.prehash, "prehash"), n.format !== void 0 && Ud(n.format), n;
}
let u1 = class extends Error {
  constructor(t = "") {
    super(t);
  }
};
const Ct = {
  // asn.1 DER encoding utils
  Err: u1,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = Ct;
      if (ma(e, "tag"), e < 0 || e > 255)
        throw new n("tlv.encode: wrong tag");
      if (typeof t != "string")
        throw new TypeError('"data" expected string, got type=' + typeof t);
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = As(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? As(i.length / 2 | 128) : "";
      return As(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = Ct;
      t = ue(t, void 0, "DER data");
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
        const d = t.subarray(r, r + c);
        if (d.length !== c)
          throw new n("tlv.decode: length bytes not complete");
        if (d[0] === 0)
          throw new n("tlv.decode(long): zero leftmost byte");
        for (const u of d)
          s = s << 8 | u;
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
      const { Err: t } = Ct;
      if (Bl(e), e < Qt)
        throw new t("integer: negative integers are not allowed");
      let n = As(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = Ct;
      if (e.length < 1)
        throw new t("invalid signature integer: empty");
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e.length > 1 && e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return ss(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = Ct, i = ue(e, void 0, "signature"), { v: o, l: s } = r.decode(48, i);
    if (s.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: a, l: c } = r.decode(2, o), { v: d, l: u } = r.decode(2, c);
    if (u.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(a), s: n.decode(d) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = Ct, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
};
Object.freeze(Ct._tlv);
Object.freeze(Ct._int);
Object.freeze(Ct);
const Qt = /* @__PURE__ */ BigInt(0), yr = /* @__PURE__ */ BigInt(1), $y = /* @__PURE__ */ BigInt(2), _s = /* @__PURE__ */ BigInt(3), f1 = /* @__PURE__ */ BigInt(4);
function p1(e, t = {}) {
  const n = Ty("weierstrass", e, t), r = n.Fp, i = n.Fn;
  let o = n.CURVE;
  const { h: s, n: a } = o;
  no(t, {}, {
    allowInfinityPoint: "boolean",
    clearCofactor: "function",
    isTorsionFree: "function",
    fromBytes: "function",
    toBytes: "function",
    endo: "object"
  });
  const { endo: c, allowInfinityPoint: d } = t;
  if (c && (!r.is0(o.a) || typeof c.beta != "bigint" || !Array.isArray(c.basises)))
    throw new Error('invalid endo: expected "beta": bigint and "basises": array');
  const u = Cy(r, i);
  function l() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function f(M, S, E) {
    if (d && S.is0())
      return Uint8Array.of(0);
    const { x, y: k } = S.toAffine(), _ = r.toBytes(x);
    if (kr(E, "isCompressed"), E) {
      l();
      const B = !r.isOdd(k);
      return St(Oy(B), _);
    } else
      return St(Uint8Array.of(4), _, r.toBytes(k));
  }
  function p(M) {
    ue(M, void 0, "Point");
    const { publicKey: S, publicKeyUncompressed: E } = u, x = M.length, k = M[0], _ = M.subarray(1);
    if (d && x === 1 && k === 0)
      return { x: r.ZERO, y: r.ZERO };
    if (x === S && (k === 2 || k === 3)) {
      const B = r.fromBytes(_);
      if (!r.isValid(B))
        throw new Error("bad point: is not on curve, wrong x");
      const A = y(B);
      let I;
      try {
        I = r.sqrt(A);
      } catch (H) {
        const F = H instanceof Error ? ": " + H.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + F);
      }
      l();
      const P = r.isOdd(I);
      return (k & 1) === 1 !== P && (I = r.neg(I)), { x: B, y: I };
    } else if (x === E && k === 4) {
      const B = r.BYTES, A = r.fromBytes(_.subarray(0, B)), I = r.fromBytes(_.subarray(B, B * 2));
      if (!b(A, I))
        throw new Error("bad point: is not on curve");
      return { x: A, y: I };
    } else
      throw new Error(`bad point: got length ${x}, expected compressed=${S} or uncompressed=${E}`);
  }
  const h = t.toBytes === void 0 ? f : t.toBytes, w = t.fromBytes === void 0 ? p : t.fromBytes;
  function y(M) {
    const S = r.sqr(M), E = r.mul(S, M);
    return r.add(r.add(E, r.mul(M, o.a)), o.b);
  }
  function b(M, S) {
    const E = r.sqr(S), x = y(M);
    return r.eql(E, x);
  }
  if (!b(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const g = r.mul(r.pow(o.a, _s), f1), v = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(g, v)))
    throw new Error("bad curve params: a or b");
  function O(M, S, E = !1) {
    if (!r.isValid(S) || E && r.is0(S))
      throw new Error(`bad point coordinate ${M}`);
    return S;
  }
  function T(M) {
    if (!(M instanceof L))
      throw new Error("Weierstrass Point expected");
  }
  function C(M) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return l1(M, c.basises, i.ORDER);
  }
  function U(M, S, E, x, k) {
    return E = new L(r.mul(E.X, M), E.Y, E.Z), S = va(x, S), E = va(k, E), S.add(E);
  }
  class L {
    // base / generator point
    static BASE = new L(o.Gx, o.Gy, r.ONE);
    // zero / infinity / identity point
    static ZERO = new L(r.ZERO, r.ONE, r.ZERO);
    // 0, 1, 0
    // math field
    static Fp = r;
    // scalar field
    static Fn = i;
    X;
    Y;
    Z;
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    constructor(S, E, x) {
      this.X = O("x", S), this.Y = O("y", E, !0), this.Z = O("z", x), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(S) {
      const { x: E, y: x } = S || {};
      if (!S || !r.isValid(E) || !r.isValid(x))
        throw new Error("invalid affine point");
      if (S instanceof L)
        throw new Error("projective point not allowed");
      return r.is0(E) && r.is0(x) ? L.ZERO : new L(E, x, r.ONE);
    }
    static fromBytes(S) {
      const E = L.fromAffine(w(ue(S, void 0, "point")));
      return E.assertValidity(), E;
    }
    static fromHex(S) {
      return L.fromBytes(Fe(S));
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
    precompute(S = 8, E = !0) {
      return N.createCache(this, S), E || this.multiply(_s), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      const S = this;
      if (S.is0()) {
        if (t.allowInfinityPoint && r.is0(S.X) && r.eql(S.Y, r.ONE) && r.is0(S.Z))
          return;
        throw new Error("bad point: ZERO");
      }
      const { x: E, y: x } = S.toAffine();
      if (!r.isValid(E) || !r.isValid(x))
        throw new Error("bad point: x or y not field elements");
      if (!b(E, x))
        throw new Error("bad point: equation left != right");
      if (!S.isTorsionFree())
        throw new Error("bad point: not in prime-order subgroup");
    }
    hasEvenY() {
      const { y: S } = this.toAffine();
      if (!r.isOdd)
        throw new Error("Field doesn't support isOdd");
      return !r.isOdd(S);
    }
    /** Compare one point to another. */
    equals(S) {
      T(S);
      const { X: E, Y: x, Z: k } = this, { X: _, Y: B, Z: A } = S, I = r.eql(r.mul(E, A), r.mul(_, k)), P = r.eql(r.mul(x, A), r.mul(B, k));
      return I && P;
    }
    /** Flips point to one corresponding to (x, -y) in Affine coordinates. */
    negate() {
      return new L(this.X, r.neg(this.Y), this.Z);
    }
    // Renes-Costello-Batina exception-free doubling formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 3
    // Cost: 8M + 3S + 3*a + 2*b3 + 15add.
    double() {
      const { a: S, b: E } = o, x = r.mul(E, _s), { X: k, Y: _, Z: B } = this;
      let A = r.ZERO, I = r.ZERO, P = r.ZERO, R = r.mul(k, k), H = r.mul(_, _), F = r.mul(B, B), D = r.mul(k, _);
      return D = r.add(D, D), P = r.mul(k, B), P = r.add(P, P), A = r.mul(S, P), I = r.mul(x, F), I = r.add(A, I), A = r.sub(H, I), I = r.add(H, I), I = r.mul(A, I), A = r.mul(D, A), P = r.mul(x, P), F = r.mul(S, F), D = r.sub(R, F), D = r.mul(S, D), D = r.add(D, P), P = r.add(R, R), R = r.add(P, R), R = r.add(R, F), R = r.mul(R, D), I = r.add(I, R), F = r.mul(_, B), F = r.add(F, F), R = r.mul(F, D), A = r.sub(A, R), P = r.mul(F, H), P = r.add(P, P), P = r.add(P, P), new L(A, I, P);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(S) {
      T(S);
      const { X: E, Y: x, Z: k } = this, { X: _, Y: B, Z: A } = S;
      let I = r.ZERO, P = r.ZERO, R = r.ZERO;
      const H = o.a, F = r.mul(o.b, _s);
      let D = r.mul(E, _), K = r.mul(x, B), j = r.mul(k, A), q = r.add(E, x), z = r.add(_, B);
      q = r.mul(q, z), z = r.add(D, K), q = r.sub(q, z), z = r.add(E, k);
      let W = r.add(_, A);
      return z = r.mul(z, W), W = r.add(D, j), z = r.sub(z, W), W = r.add(x, k), I = r.add(B, A), W = r.mul(W, I), I = r.add(K, j), W = r.sub(W, I), R = r.mul(H, z), I = r.mul(F, j), R = r.add(I, R), I = r.sub(K, R), R = r.add(K, R), P = r.mul(I, R), K = r.add(D, D), K = r.add(K, D), j = r.mul(H, j), z = r.mul(F, z), K = r.add(K, j), j = r.sub(D, j), j = r.mul(H, j), z = r.add(z, j), D = r.mul(K, z), P = r.add(P, D), D = r.mul(W, z), I = r.mul(q, I), I = r.sub(I, D), D = r.mul(q, K), R = r.mul(W, R), R = r.add(R, D), new L(I, P, R);
    }
    subtract(S) {
      return T(S), this.add(S.negate());
    }
    is0() {
      return this.equals(L.ZERO);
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
    multiply(S) {
      const { endo: E } = t;
      if (!i.isValidNot0(S))
        throw new RangeError("invalid scalar: out of range");
      let x, k;
      const _ = (B) => N.cached(this, B, (A) => Bo(L, A));
      if (E) {
        const { k1neg: B, k1: A, k2neg: I, k2: P } = C(S), { p: R, f: H } = _(A), { p: F, f: D } = _(P);
        k = H.add(D), x = U(E.beta, R, F, B, I);
      } else {
        const { p: B, f: A } = _(S);
        x = B, k = A;
      }
      return Bo(L, [x, k])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(S) {
      const { endo: E } = t, x = this, k = S;
      if (!i.isValid(k))
        throw new RangeError("invalid scalar: out of range");
      if (k === Qt || x.is0())
        return L.ZERO;
      if (k === yr)
        return x;
      if (N.hasCache(this))
        return this.multiply(k);
      if (E) {
        const { k1neg: _, k1: B, k2neg: A, k2: I } = C(k), { p1: P, p2: R } = Gx(L, x, B, I);
        return U(E.beta, P, R, _, A);
      } else
        return N.unsafe(x, k);
    }
    /**
     * Converts Projective point to affine (x, y) coordinates.
     * (X, Y, Z) ∋ (x=X/Z, y=Y/Z).
     * @param invertedZ - Z^-1 (inverted zero) - optional, precomputation is useful for invertBatch
     */
    toAffine(S) {
      const E = this;
      let x = S;
      const { X: k, Y: _, Z: B } = E;
      if (r.eql(B, r.ONE))
        return { x: k, y: _ };
      const A = E.is0();
      x == null && (x = A ? r.ONE : r.inv(B));
      const I = r.mul(k, x), P = r.mul(_, x), R = r.mul(B, x);
      if (A)
        return { x: r.ZERO, y: r.ZERO };
      if (!r.eql(R, r.ONE))
        throw new Error("invZ was invalid");
      return { x: I, y: P };
    }
    /**
     * Checks whether Point is free of torsion elements (is in prime subgroup).
     * Always torsion-free for cofactor=1 curves.
     */
    isTorsionFree() {
      const { isTorsionFree: S } = t;
      return s === yr ? !0 : S ? S(L, this) : N.unsafe(this, a).is0();
    }
    clearCofactor() {
      const { clearCofactor: S } = t;
      return s === yr ? this : S ? S(L, this) : this.multiplyUnsafe(s);
    }
    isSmallOrder() {
      return s === yr ? this.is0() : this.clearCofactor().is0();
    }
    toBytes(S = !0) {
      return kr(S, "isCompressed"), this.assertValidity(), h(L, this, S);
    }
    toHex(S = !0) {
      return Z(this.toBytes(S));
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const $ = i.BITS, N = new Iy(L, t.endo ? Math.ceil($ / 2) : $);
  return $ >= 8 && L.BASE.precompute(8), Object.freeze(L.prototype), Object.freeze(L), L;
}
function Oy(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function Cy(e, t) {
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
function h1(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes === void 0 ? Tl : t.randomBytes, i = Object.assign(Cy(e.Fp, n), {
    seed: Math.max(Sy(n.ORDER), 16)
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
    const { publicKey: w, publicKeyUncompressed: y } = i;
    try {
      const b = p.length;
      return h === !0 && b !== w || h === !1 && b !== y ? !1 : !!e.fromBytes(p);
    } catch {
      return !1;
    }
  }
  function a(p) {
    return p = p === void 0 ? r(i.seed) : p, Ey(ue(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, h = !0) {
    return e.BASE.multiply(n.fromBytes(p)).toBytes(h);
  }
  function d(p) {
    const { secretKey: h, publicKey: w, publicKeyUncompressed: y } = i, b = n._lengths;
    if (!Il(p))
      return;
    const g = ue(p, void 0, "key").length, v = g === w || g === y, O = g === h || !!b?.includes(g);
    if (!(v && O))
      return v;
  }
  function u(p, h, w = !0) {
    if (d(p) === !0)
      throw new Error("first arg must be private key");
    if (d(h) === !1)
      throw new Error("second arg must be public key");
    const y = n.fromBytes(p);
    return e.fromBytes(h).multiply(y).toBytes(w);
  }
  const l = {
    isValidSecretKey: o,
    isValidPublicKey: s,
    randomSecretKey: a
  }, f = Rl(a, c);
  return Object.freeze(l), Object.freeze(i), Object.freeze({ getPublicKey: c, getSharedSecret: u, keygen: f, Point: e, utils: l, lengths: i });
}
function y1(e, t, n = {}) {
  const r = t;
  oy(r), no(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  }), n = Object.assign({}, n);
  const i = n.randomBytes === void 0 ? Tl : n.randomBytes, o = n.hmac === void 0 ? (k, _) => Rd(r, k, _) : n.hmac, { Fp: s, Fn: a } = e, { ORDER: c, BITS: d } = a, { keygen: u, getPublicKey: l, getSharedSecret: f, utils: p, lengths: h } = h1(e, n), w = {
    prehash: !0,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !0,
    format: "compact",
    extraEntropy: !1
  }, y = c * $y + yr < s.ORDER;
  function b(k) {
    const _ = c >> yr;
    return k > _;
  }
  function g(k, _) {
    if (!a.isValidNot0(_))
      throw new Error(`invalid signature ${k}: out of range 1..Point.Fn.ORDER`);
    return _;
  }
  function v() {
    if (y)
      throw new Error('"recovered" sig type is not supported for cofactor >2 curves');
  }
  function O(k, _) {
    Ud(_);
    const B = h.signature, A = _ === "compact" ? B : _ === "recovered" ? B + 1 : void 0;
    return ue(k, A);
  }
  class T {
    r;
    s;
    recovery;
    constructor(_, B, A) {
      if (this.r = g("r", _), this.s = g("s", B), A != null) {
        if (v(), ![0, 1, 2, 3].includes(A))
          throw new Error("invalid recovery id");
        this.recovery = A;
      }
      Object.freeze(this);
    }
    static fromBytes(_, B = w.format) {
      O(_, B);
      let A;
      if (B === "der") {
        const { r: H, s: F } = Ct.toSig(ue(_));
        return new T(H, F);
      }
      B === "recovered" && (A = _[0], B = "compact", _ = _.subarray(1));
      const I = h.signature / 2, P = _.subarray(0, I), R = _.subarray(I, I * 2);
      return new T(a.fromBytes(P), a.fromBytes(R), A);
    }
    static fromHex(_, B) {
      return this.fromBytes(Fe(_), B);
    }
    assertRecovery() {
      const { recovery: _ } = this;
      if (_ == null)
        throw new Error("invalid recovery id: must be present");
      return _;
    }
    addRecoveryBit(_) {
      return new T(this.r, this.s, _);
    }
    // Unlike the top-level helper below, this method expects a digest that has
    // already been hashed to the curve's message representative.
    recoverPublicKey(_) {
      const { r: B, s: A } = this, I = this.assertRecovery(), P = I === 2 || I === 3 ? B + c : B;
      if (!s.isValid(P))
        throw new Error("invalid recovery id: sig.r+curve.n != R.x");
      const R = s.toBytes(P), H = e.fromBytes(St(Oy((I & 1) === 0), R)), F = a.inv(P), D = U(ue(_, void 0, "msgHash")), K = a.create(-D * F), j = a.create(A * F), q = e.BASE.multiplyUnsafe(K).add(H.multiplyUnsafe(j));
      if (q.is0())
        throw new Error("invalid recovery: point at infinify");
      return q.assertValidity(), q;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return b(this.s);
    }
    toBytes(_ = w.format) {
      if (Ud(_), _ === "der")
        return Fe(Ct.hexFromSig(this));
      const { r: B, s: A } = this, I = a.toBytes(B), P = a.toBytes(A);
      return _ === "recovered" ? (v(), St(Uint8Array.of(this.assertRecovery()), I, P)) : St(I, P);
    }
    toHex(_) {
      return Z(this.toBytes(_));
    }
  }
  Object.freeze(T.prototype), Object.freeze(T);
  const C = n.bits2int === void 0 ? function(_) {
    if (_.length > 8192)
      throw new Error("input is too large");
    const B = ss(_), A = _.length * 8 - d;
    return A > 0 ? B >> BigInt(A) : B;
  } : n.bits2int, U = n.bits2int_modN === void 0 ? function(_) {
    return a.create(C(_));
  } : n.bits2int_modN, L = Ol(d);
  function $(k) {
    return ba("num < 2^" + d, k, Qt, L), a.toBytes(k);
  }
  function N(k, _) {
    return ue(k, void 0, "message"), _ ? ue(r(k), void 0, "prehashed message") : k;
  }
  function M(k, _, B) {
    const { lowS: A, prehash: I, extraEntropy: P } = jc(B, w);
    k = N(k, I);
    const R = U(k), H = a.fromBytes(_);
    if (!a.isValidNot0(H))
      throw new Error("invalid private key");
    const F = [$(H), $(R)];
    if (P != null && P !== !1) {
      const q = P === !0 ? i(h.secretKey) : P;
      F.push(ue(q, void 0, "extraEntropy"));
    }
    const D = St(...F), K = R;
    function j(q) {
      const z = C(q);
      if (!a.isValidNot0(z))
        return;
      const W = a.inv(z), G = e.BASE.multiply(z).toAffine(), se = a.create(G.x);
      if (se === Qt)
        return;
      const ie = a.create(W * a.create(K + se * H));
      if (ie === Qt)
        return;
      let Pe = (G.x === se ? 0 : 2) | Number(G.y & yr), ot = ie;
      return A && b(ie) && (ot = a.neg(ie), Pe ^= 1), new T(se, ot, y ? void 0 : Pe);
    }
    return { seed: D, k2sig: j };
  }
  function S(k, _, B = {}) {
    const { seed: A, k2sig: I } = M(k, _, B);
    return Nx(r.outputLen, a.BYTES, o)(A, I).toBytes(B.format);
  }
  function E(k, _, B, A = {}) {
    const { lowS: I, prehash: P, format: R } = jc(A, w);
    if (B = ue(B, void 0, "publicKey"), _ = N(_, P), !Il(k)) {
      const H = k instanceof T ? ", use sig.toBytes()" : "";
      throw new Error("verify expects Uint8Array signature" + H);
    }
    O(k, R);
    try {
      const H = T.fromBytes(k, R), F = e.fromBytes(B);
      if (I && H.hasHighS())
        return !1;
      const { r: D, s: K } = H, j = U(_), q = a.inv(K), z = a.create(j * q), W = a.create(D * q), G = e.BASE.multiplyUnsafe(z).add(F.multiplyUnsafe(W));
      return G.is0() ? !1 : a.create(G.x) === D;
    } catch {
      return !1;
    }
  }
  function x(k, _, B = {}) {
    const { prehash: A } = jc(B, w);
    return _ = N(_, A), T.fromBytes(k, "recovered").recoverPublicKey(_).toBytes();
  }
  return Object.freeze({
    keygen: u,
    getPublicKey: l,
    getSharedSecret: f,
    utils: p,
    lengths: h,
    Point: e,
    sign: S,
    verify: E,
    recoverPublicKey: x,
    Signature: T,
    hash: r
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const uc = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, w1 = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, g1 = /* @__PURE__ */ BigInt(0), Ld = /* @__PURE__ */ BigInt(2);
function m1(e) {
  const t = uc.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), s = BigInt(23), a = BigInt(44), c = BigInt(88), d = e * e * e % t, u = d * d * e % t, l = Ie(u, n, t) * u % t, f = Ie(l, n, t) * u % t, p = Ie(f, Ld, t) * d % t, h = Ie(p, i, t) * p % t, w = Ie(h, o, t) * h % t, y = Ie(w, a, t) * w % t, b = Ie(y, c, t) * y % t, g = Ie(b, a, t) * w % t, v = Ie(g, n, t) * u % t, O = Ie(v, s, t) * h % t, T = Ie(O, r, t) * d % t, C = Ie(T, Ld, t);
  if (!xa.eql(xa.sqr(C), e))
    throw new Error("Cannot find square root");
  return C;
}
const xa = lc(uc.p, { sqrt: m1 }), oi = /* @__PURE__ */ p1(uc, {
  Fp: xa,
  endo: w1
}), fe = /* @__PURE__ */ y1(oi, ce), $f = {};
function ka(e, ...t) {
  let n = $f[e];
  if (n === void 0) {
    const r = ce(Lx(e));
    n = St(r, r), $f[e] = n;
  }
  return ce(St(n, ...t));
}
const fc = (e) => e.toBytes(!0).slice(1), pc = (e) => e % Ld === g1;
function Ry(e) {
  const { Fn: t, BASE: n } = oi, r = t.fromBytes(e), i = n.multiply(r);
  return { scalar: pc(i.y) ? r : t.neg(r), bytes: fc(i) };
}
function Uy(e) {
  const t = xa;
  if (!t.isValidNot0(e))
    throw new Error("invalid x: Fail if x ≥ p");
  const n = t.create(e * e), r = t.create(n * e + BigInt(7));
  let i = t.sqrt(r);
  pc(i) || (i = t.neg(i));
  const o = oi.fromAffine({ x: e, y: i });
  return o.assertValidity(), o;
}
const Ri = ss;
function Ly(...e) {
  return oi.Fn.create(Ri(ka("BIP0340/challenge", ...e)));
}
function Of(e) {
  return Ry(e).bytes;
}
function b1(e, t, n = Al(32)) {
  const { Fn: r, BASE: i } = oi, o = ue(e, void 0, "message"), { bytes: s, scalar: a } = Ry(t), c = ue(n, 32, "auxRand"), d = r.toBytes(a ^ Ri(ka("BIP0340/aux", c))), u = ka("BIP0340/nonce", d, s, o), l = r.create(Ri(u));
  if (l === 0n)
    throw new Error("sign failed: k is zero");
  const f = i.multiply(l), p = pc(f.y) ? l : r.neg(l), h = fc(f), w = Ly(h, s, o), y = new Uint8Array(64);
  if (y.set(h, 0), y.set(r.toBytes(r.create(p + w * a)), 32), !Hy(y, o, s))
    throw new Error("sign: Invalid signature produced");
  return y;
}
function Hy(e, t, n) {
  const { Fp: r, Fn: i, BASE: o } = oi, s = ue(e, 64, "signature"), a = ue(t, void 0, "message"), c = ue(n, 32, "publicKey");
  try {
    const d = Uy(Ri(c)), u = Ri(s.subarray(0, 32));
    if (!r.isValidNot0(u))
      return !1;
    const l = Ri(s.subarray(32, 64));
    if (!i.isValidNot0(l))
      return !1;
    const f = Ly(i.toBytes(u), fc(d), a), p = o.multiplyUnsafe(l).add(d.multiplyUnsafe(i.neg(f))), { x: h, y: w } = p.toAffine();
    return !(p.is0() || !pc(w) || h !== u);
  } catch {
    return !1;
  }
}
const cr = /* @__PURE__ */ (() => {
  const n = (r) => (r = r === void 0 ? Al(48) : r, Ey(r, uc.n));
  return Object.freeze({
    keygen: Rl(n, Of),
    getPublicKey: Of,
    sign: b1,
    verify: Hy,
    Point: oi,
    utils: Object.freeze({
      randomSecretKey: n,
      taggedHash: ka,
      lift_x: Uy,
      pointToBytes: fc
    }),
    lengths: Object.freeze({
      secretKey: 32,
      publicKey: 32,
      publicKeyHasPrefix: !1,
      signature: 64,
      seed: 48
    })
  });
})(), v1 = /* @__PURE__ */ Uint8Array.from([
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
]), Ny = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), x1 = Ny.map((e) => (9 * e + 5) % 16), Dy = /* @__PURE__ */ (() => {
  const n = [[Ny], [x1]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => v1[o]));
  return n;
})(), zy = Dy[0], My = Dy[1], Ky = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), k1 = /* @__PURE__ */ zy.map((e, t) => e.map((n) => Ky[t][n])), S1 = /* @__PURE__ */ My.map((e, t) => e.map((n) => Ky[t][n])), E1 = /* @__PURE__ */ Uint32Array.from([
  0,
  1518500249,
  1859775393,
  2400959708,
  2840853838
]), A1 = /* @__PURE__ */ Uint32Array.from([
  1352829926,
  1548603684,
  1836072691,
  2053994217,
  0
]);
function Cf(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const Is = /* @__PURE__ */ new Uint32Array(16);
class _1 extends _l {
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
      Is[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, s = o, a = this.h2 | 0, c = a, d = this.h3 | 0, u = d, l = this.h4 | 0, f = l;
    for (let p = 0; p < 5; p++) {
      const h = 4 - p, w = E1[p], y = A1[p], b = zy[p], g = My[p], v = k1[p], O = S1[p];
      for (let T = 0; T < 16; T++) {
        const C = xs(r + Cf(p, o, a, d) + Is[b[T]] + w, v[T]) + l | 0;
        r = l, l = d, d = xs(a, 10) | 0, a = o, o = C;
      }
      for (let T = 0; T < 16; T++) {
        const C = xs(i + Cf(h, s, c, u) + Is[g[T]] + y, O[T]) + f | 0;
        i = f, f = u, u = xs(c, 10) | 0, c = s, s = C;
      }
    }
    this.set(this.h1 + a + u | 0, this.h2 + d + f | 0, this.h3 + l + i | 0, this.h4 + r + s | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    pn(Is);
  }
  destroy() {
    this.destroyed = !0, pn(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const Ul = /* @__PURE__ */ dc(() => new _1()), I1 = BigInt(0), po = BigInt(1), T1 = BigInt(2), B1 = BigInt(7), P1 = BigInt(256), $1 = BigInt(113), Fy = [], jy = [], Vy = [];
for (let e = 0, t = po, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], Fy.push(2 * (5 * r + n)), jy.push((e + 1) * (e + 2) / 2 % 64);
  let i = I1;
  for (let o = 0; o < 7; o++)
    t = (t << po ^ (t >> B1) * $1) % P1, t & T1 && (i ^= po << (po << BigInt(o)) - po);
  Vy.push(i);
}
const qy = cy(Vy, !0), O1 = qy[0], C1 = qy[1], Rf = (e, t, n) => n > 32 ? vx(e, t, n) : mx(e, t, n), Uf = (e, t, n) => n > 32 ? xx(e, t, n) : bx(e, t, n);
function R1(e, t = 24) {
  if (un(t, "rounds"), t < 1 || t > 24)
    throw new Error('"rounds" expected integer 1..24');
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let s = 0; s < 10; s++)
      n[s] = e[s] ^ e[s + 10] ^ e[s + 20] ^ e[s + 30] ^ e[s + 40];
    for (let s = 0; s < 10; s += 2) {
      const a = (s + 8) % 10, c = (s + 2) % 10, d = n[c], u = n[c + 1], l = Rf(d, u, 1) ^ n[a], f = Uf(d, u, 1) ^ n[a + 1];
      for (let p = 0; p < 50; p += 10)
        e[s + p] ^= l, e[s + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let s = 0; s < 24; s++) {
      const a = jy[s], c = Rf(i, o, a), d = Uf(i, o, a), u = Fy[s];
      i = e[u], o = e[u + 1], e[u] = c, e[u + 1] = d;
    }
    for (let s = 0; s < 50; s += 10) {
      const a = e[s], c = e[s + 1], d = e[s + 2], u = e[s + 3];
      e[s] ^= ~e[s + 2] & e[s + 4], e[s + 1] ^= ~e[s + 3] & e[s + 5], e[s + 2] ^= ~e[s + 4] & e[s + 6], e[s + 3] ^= ~e[s + 5] & e[s + 7], e[s + 4] ^= ~e[s + 6] & e[s + 8], e[s + 5] ^= ~e[s + 7] & e[s + 9], e[s + 6] ^= ~e[s + 8] & a, e[s + 7] ^= ~e[s + 9] & c, e[s + 8] ^= ~a & d, e[s + 9] ^= ~c & u;
    }
    e[0] ^= O1[r], e[1] ^= C1[r];
  }
  pn(n);
}
let U1 = class Wy {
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
    if (this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.canXOF = i, this.rounds = o, un(r, "outputLen"), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = dx(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    hf(this.state32), R1(this.state32, this.rounds), hf(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    Ki(this), fn(t);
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
    Ki(this, !1), fn(t), this.finish();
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
    return un(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (kl(t, this), this.finished)
      throw new Error("digest() was already called");
    this.writeInto(t.subarray(0, this.outputLen)), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.outputLen);
    return this.digestInto(t), t;
  }
  destroy() {
    this.destroyed = !0, pn(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: s } = this;
    return t ||= new Wy(n, r, i, s, o), t.blockLen = n, t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = s, t.canXOF = this.canXOF, t.destroyed = this.destroyed, t;
  }
};
const L1 = (e, t, n, r = {}) => dc(() => new U1(t, e, n), r), Sa = /* @__PURE__ */ L1(1, 136, 32), H1 = 1024 * 1024, Gy = Object.getPrototypeOf(Uint8Array.prototype), N1 = Object.getOwnPropertyDescriptor(Gy, Symbol.toStringTag).get, D1 = Object.getOwnPropertyDescriptor(Gy, "byteLength").get, z1 = Uint8Array.prototype.set;
function Zy(e) {
  if (!Number.isSafeInteger(e) || e < 0) throw new Error("exact message byte length is invalid");
  if (e > H1) throw new Error("exact message exceeds the 1 MiB decoded limit");
}
function Yy(e) {
  const t = e.startsWith("0x") ? 2 : 0;
  Zy(Math.ceil((e.length - t) / 2));
}
function Ll(e) {
  if (typeof e == "string")
    return Yy(e), Fe(e.startsWith("0x") ? e.slice(2) : e);
  if (N1.call(e) !== "Uint8Array") throw new TypeError("exact message must be hex or Uint8Array");
  const t = D1.call(e);
  Zy(t);
  const n = new Uint8Array(t);
  return z1.call(n, e), n;
}
const wi = typeof globalThis == "object" && "crypto" in globalThis ? globalThis.crypto : void 0;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function hc(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Hd(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function pt(e, ...t) {
  if (!hc(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Xy(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  Hd(e.outputLen), Hd(e.blockLen);
}
function Ea(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function M1(e, t) {
  pt(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function Sr(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Ui(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Gt(e, t) {
  return e << 32 - t | e >>> t;
}
function Ts(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const Jy = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", K1 = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function Wr(e) {
  if (pt(e), Jy)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += K1[e[n]];
  return t;
}
const bn = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function Lf(e) {
  if (e >= bn._0 && e <= bn._9)
    return e - bn._0;
  if (e >= bn.A && e <= bn.F)
    return e - (bn.A - 10);
  if (e >= bn.a && e <= bn.f)
    return e - (bn.a - 10);
}
function zo(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (Jy)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const s = Lf(e.charCodeAt(o)), a = Lf(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function Qy(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function Hl(e) {
  return typeof e == "string" && (e = Qy(e)), pt(e), e;
}
function xt(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    pt(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
let ew = class {
};
function Nl(e) {
  const t = (r) => e().update(Hl(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
function tw(e = 32) {
  if (wi && typeof wi.getRandomValues == "function")
    return wi.getRandomValues(new Uint8Array(e));
  if (wi && typeof wi.randomBytes == "function")
    return Uint8Array.from(wi.randomBytes(e));
  throw new Error("crypto.getRandomValues must be defined");
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Dl = /* @__PURE__ */ BigInt(0), Nd = /* @__PURE__ */ BigInt(1);
function Aa(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}"`;
    throw new Error(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function Nr(e, t, n = "") {
  const r = hc(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(s + "expected Uint8Array" + a + ", got " + c);
  }
  return e;
}
function Bs(e) {
  const t = e.toString(16);
  return t.length & 1 ? "0" + t : t;
}
function nw(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  return e === "" ? Dl : BigInt("0x" + e);
}
function yc(e) {
  return nw(Wr(e));
}
function rw(e) {
  return pt(e), nw(Wr(Uint8Array.from(e).reverse()));
}
function zl(e, t) {
  return zo(e.toString(16).padStart(t * 2, "0"));
}
function iw(e, t) {
  return zl(e, t).reverse();
}
function st(e, t, n) {
  let r;
  if (typeof t == "string")
    try {
      r = zo(t);
    } catch (i) {
      throw new Error(e + " must be hex string or Uint8Array, cause: " + i);
    }
  else if (hc(t))
    r = Uint8Array.from(t);
  else
    throw new Error(e + " must be hex string or Uint8Array");
  return r.length, r;
}
const Vc = (e) => typeof e == "bigint" && Dl <= e;
function F1(e, t, n) {
  return Vc(e) && Vc(t) && Vc(n) && t <= e && e < n;
}
function j1(e, t, n, r) {
  if (!F1(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function ow(e) {
  let t;
  for (t = 0; e > Dl; e >>= Nd, t += 1)
    ;
  return t;
}
const as = (e) => (Nd << BigInt(e)) - Nd;
function V1(e, t, n) {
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
  }, d = (...p) => n(s, o, ...p), u = (p = r(0)) => {
    s = d(i(0), p), o = d(), p.length !== 0 && (s = d(i(1), p), o = d());
  }, l = () => {
    if (a++ >= 1e3)
      throw new Error("drbg: tried 1000 values");
    let p = 0;
    const h = [];
    for (; p < t; ) {
      o = d();
      const w = o.slice();
      h.push(w), p += o.length;
    }
    return xt(...h);
  };
  return (p, h) => {
    c(), u(p);
    let w;
    for (; !(w = h(l())); )
      u();
    return c(), w;
  };
}
function Ml(e, t, n = {}) {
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
function Hf(e) {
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
const ct = BigInt(0), it = BigInt(1), Dr = /* @__PURE__ */ BigInt(2), sw = /* @__PURE__ */ BigInt(3), aw = /* @__PURE__ */ BigInt(4), cw = /* @__PURE__ */ BigInt(5), q1 = /* @__PURE__ */ BigInt(7), dw = /* @__PURE__ */ BigInt(8), W1 = /* @__PURE__ */ BigInt(9), lw = /* @__PURE__ */ BigInt(16);
function vt(e, t) {
  const n = e % t;
  return n >= ct ? n : t + n;
}
function gt(e, t, n) {
  let r = e;
  for (; t-- > ct; )
    r *= r, r %= n;
  return r;
}
function Nf(e, t) {
  if (e === ct)
    throw new Error("invert: expected non-zero number");
  if (t <= ct)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = vt(e, t), r = t, i = ct, o = it;
  for (; n !== ct; ) {
    const a = r / n, c = r % n, d = i - o * a;
    r = n, n = c, i = o, o = d;
  }
  if (r !== it)
    throw new Error("invert: does not exist");
  return vt(i, t);
}
function Kl(e, t, n) {
  if (!e.eql(e.sqr(t), n))
    throw new Error("Cannot find square root");
}
function uw(e, t) {
  const n = (e.ORDER + it) / aw, r = e.pow(t, n);
  return Kl(e, r, t), r;
}
function G1(e, t) {
  const n = (e.ORDER - cw) / dw, r = e.mul(t, Dr), i = e.pow(r, n), o = e.mul(t, i), s = e.mul(e.mul(o, Dr), i), a = e.mul(o, e.sub(s, e.ONE));
  return Kl(e, a, t), a;
}
function Z1(e) {
  const t = cs(e), n = fw(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), s = (e + q1) / lw;
  return (a, c) => {
    let d = a.pow(c, s), u = a.mul(d, r);
    const l = a.mul(d, i), f = a.mul(d, o), p = a.eql(a.sqr(u), c), h = a.eql(a.sqr(l), c);
    d = a.cmov(d, u, p), u = a.cmov(f, l, h);
    const w = a.eql(a.sqr(u), c), y = a.cmov(d, u, w);
    return Kl(a, y, c), y;
  };
}
function fw(e) {
  if (e < sw)
    throw new Error("sqrt is not defined for small field");
  let t = e - it, n = 0;
  for (; t % Dr === ct; )
    t /= Dr, n++;
  let r = Dr;
  const i = cs(e);
  for (; Df(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return uw;
  let o = i.pow(r, t);
  const s = (t + it) / Dr;
  return function(c, d) {
    if (c.is0(d))
      return d;
    if (Df(c, d) !== 1)
      throw new Error("Cannot find square root");
    let u = n, l = c.mul(c.ONE, o), f = c.pow(d, t), p = c.pow(d, s);
    for (; !c.eql(f, c.ONE); ) {
      if (c.is0(f))
        return c.ZERO;
      let h = 1, w = c.sqr(f);
      for (; !c.eql(w, c.ONE); )
        if (h++, w = c.sqr(w), h === u)
          throw new Error("Cannot find square root");
      const y = it << BigInt(u - h - 1), b = c.pow(l, y);
      u = h, l = c.sqr(b), f = c.mul(f, l), p = c.mul(p, b);
    }
    return p;
  };
}
function Y1(e) {
  return e % aw === sw ? uw : e % dw === cw ? G1 : e % lw === W1 ? Z1(e) : fw(e);
}
const X1 = [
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
function J1(e) {
  const t = {
    ORDER: "bigint",
    MASK: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = X1.reduce((r, i) => (r[i] = "function", r), t);
  return Ml(e, n), e;
}
function Q1(e, t, n) {
  if (n < ct)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === ct)
    return e.ONE;
  if (n === it)
    return t;
  let r = e.ONE, i = t;
  for (; n > ct; )
    n & it && (r = e.mul(r, i)), i = e.sqr(i), n >>= it;
  return r;
}
function pw(e, t, n = !1) {
  const r = new Array(t.length).fill(n ? e.ZERO : void 0), i = t.reduce((s, a, c) => e.is0(a) ? s : (r[c] = s, e.mul(s, a)), e.ONE), o = e.inv(i);
  return t.reduceRight((s, a, c) => e.is0(a) ? s : (r[c] = e.mul(s, r[c]), e.mul(s, a)), o), r;
}
function Df(e, t) {
  const n = (e.ORDER - it) / Dr, r = e.pow(t, n), i = e.eql(r, e.ONE), o = e.eql(r, e.ZERO), s = e.eql(r, e.neg(e.ONE));
  if (!i && !o && !s)
    throw new Error("invalid Legendre symbol result");
  return i ? 1 : o ? 0 : -1;
}
function hw(e, t) {
  t !== void 0 && Hd(t);
  const n = t !== void 0 ? t : e.toString(2).length, r = Math.ceil(n / 8);
  return { nBitLength: n, nByteLength: r };
}
function cs(e, t, n = !1, r = {}) {
  if (e <= ct)
    throw new Error("invalid field: expected ORDER > 0, got " + e);
  let i, o, s = !1, a;
  if (typeof t == "object" && t != null) {
    if (r.sqrt || n)
      throw new Error("cannot specify opts in two arguments");
    const f = t;
    f.BITS && (i = f.BITS), f.sqrt && (o = f.sqrt), typeof f.isLE == "boolean" && (n = f.isLE), typeof f.modFromBytes == "boolean" && (s = f.modFromBytes), a = f.allowedLengths;
  } else
    typeof t == "number" && (i = t), r.sqrt && (o = r.sqrt);
  const { nBitLength: c, nByteLength: d } = hw(e, i);
  if (d > 2048)
    throw new Error("invalid field: expected ORDER of <= 2048 bytes");
  let u;
  const l = Object.freeze({
    ORDER: e,
    isLE: n,
    BITS: c,
    BYTES: d,
    MASK: as(c),
    ZERO: ct,
    ONE: it,
    allowedLengths: a,
    create: (f) => vt(f, e),
    isValid: (f) => {
      if (typeof f != "bigint")
        throw new Error("invalid field element: expected bigint, got " + typeof f);
      return ct <= f && f < e;
    },
    is0: (f) => f === ct,
    // is valid and invertible
    isValidNot0: (f) => !l.is0(f) && l.isValid(f),
    isOdd: (f) => (f & it) === it,
    neg: (f) => vt(-f, e),
    eql: (f, p) => f === p,
    sqr: (f) => vt(f * f, e),
    add: (f, p) => vt(f + p, e),
    sub: (f, p) => vt(f - p, e),
    mul: (f, p) => vt(f * p, e),
    pow: (f, p) => Q1(l, f, p),
    div: (f, p) => vt(f * Nf(p, e), e),
    // Same as above, but doesn't normalize
    sqrN: (f) => f * f,
    addN: (f, p) => f + p,
    subN: (f, p) => f - p,
    mulN: (f, p) => f * p,
    inv: (f) => Nf(f, e),
    sqrt: o || ((f) => (u || (u = Y1(e)), u(l, f))),
    toBytes: (f) => n ? iw(f, d) : zl(f, d),
    fromBytes: (f, p = !0) => {
      if (a) {
        if (!a.includes(f.length) || f.length > d)
          throw new Error("Field.fromBytes: expected " + a + " bytes, got " + f.length);
        const w = new Uint8Array(d);
        w.set(f, n ? 0 : w.length - f.length), f = w;
      }
      if (f.length !== d)
        throw new Error("Field.fromBytes: expected " + d + " bytes, got " + f.length);
      let h = n ? rw(f) : yc(f);
      if (s && (h = vt(h, e)), !p && !l.isValid(h))
        throw new Error("invalid field element: outside of range 0..ORDER");
      return h;
    },
    // TODO: we don't need it here, move out to separate fn
    invertBatch: (f) => pw(l, f),
    // We can't move this out because Fp6, Fp12 implement it
    // and it's unclear what to return in there.
    cmov: (f, p, h) => h ? p : f
  });
  return Object.freeze(l);
}
function yw(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  const t = e.toString(2).length;
  return Math.ceil(t / 8);
}
function ww(e) {
  const t = yw(e);
  return t + Math.ceil(t / 2);
}
function e2(e, t, n = !1) {
  const r = e.length, i = yw(t), o = ww(t);
  if (r < 16 || r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const s = n ? rw(e) : yc(e), a = vt(s, t - it) + it;
  return n ? iw(a, i) : zl(a, i);
}
function t2(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, d = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + d, a, r);
}
function n2(e, t, n) {
  return e & t ^ ~e & n;
}
function r2(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Fl = class extends ew {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Ui(this.buffer);
  }
  update(t) {
    Ea(this), t = Hl(t), pt(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Ui(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Ea(this), M1(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, Sr(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let l = s; l < i; l++)
      n[l] = 0;
    t2(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Ui(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const d = c / 4, u = this.get();
    if (d > u.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let l = 0; l < d; l++)
      a.setUint32(4 * l, u[l], o);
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
const Jn = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), Ye = /* @__PURE__ */ Uint32Array.from([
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
]), Ps = /* @__PURE__ */ BigInt(2 ** 32 - 1), zf = /* @__PURE__ */ BigInt(32);
function i2(e, t = !1) {
  return t ? { h: Number(e & Ps), l: Number(e >> zf & Ps) } : { h: Number(e >> zf & Ps) | 0, l: Number(e & Ps) | 0 };
}
function o2(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = i2(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const Mf = (e, t, n) => e >>> n, Kf = (e, t, n) => e << 32 - n | t >>> n, gi = (e, t, n) => e >>> n | t << 32 - n, mi = (e, t, n) => e << 32 - n | t >>> n, $s = (e, t, n) => e << 64 - n | t >>> n - 32, Os = (e, t, n) => e >>> n - 32 | t << 64 - n;
function vn(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const s2 = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), a2 = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, c2 = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), d2 = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, l2 = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), u2 = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, f2 = /* @__PURE__ */ Uint32Array.from([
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
]), Qn = /* @__PURE__ */ new Uint32Array(64);
let p2 = class extends Fl {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = Jn[0] | 0, this.B = Jn[1] | 0, this.C = Jn[2] | 0, this.D = Jn[3] | 0, this.E = Jn[4] | 0, this.F = Jn[5] | 0, this.G = Jn[6] | 0, this.H = Jn[7] | 0;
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
    for (let l = 0; l < 16; l++, n += 4)
      Qn[l] = t.getUint32(n, !1);
    for (let l = 16; l < 64; l++) {
      const f = Qn[l - 15], p = Qn[l - 2], h = Gt(f, 7) ^ Gt(f, 18) ^ f >>> 3, w = Gt(p, 17) ^ Gt(p, 19) ^ p >>> 10;
      Qn[l] = w + Qn[l - 7] + h + Qn[l - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: u } = this;
    for (let l = 0; l < 64; l++) {
      const f = Gt(a, 6) ^ Gt(a, 11) ^ Gt(a, 25), p = u + f + n2(a, c, d) + f2[l] + Qn[l] | 0, w = (Gt(r, 2) ^ Gt(r, 13) ^ Gt(r, 22)) + r2(r, i, o) | 0;
      u = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, u = u + this.H | 0, this.set(r, i, o, s, a, c, d, u);
  }
  roundClean() {
    Sr(Qn);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), Sr(this.buffer);
  }
};
const gw = o2([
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
].map((e) => BigInt(e))), h2 = gw[0], y2 = gw[1], er = /* @__PURE__ */ new Uint32Array(80), tr = /* @__PURE__ */ new Uint32Array(80);
let w2 = class extends Fl {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = Ye[0] | 0, this.Al = Ye[1] | 0, this.Bh = Ye[2] | 0, this.Bl = Ye[3] | 0, this.Ch = Ye[4] | 0, this.Cl = Ye[5] | 0, this.Dh = Ye[6] | 0, this.Dl = Ye[7] | 0, this.Eh = Ye[8] | 0, this.El = Ye[9] | 0, this.Fh = Ye[10] | 0, this.Fl = Ye[11] | 0, this.Gh = Ye[12] | 0, this.Gl = Ye[13] | 0, this.Hh = Ye[14] | 0, this.Hl = Ye[15] | 0;
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: s, Dh: a, Dl: c, Eh: d, El: u, Fh: l, Fl: f, Gh: p, Gl: h, Hh: w, Hl: y } = this;
    return [t, n, r, i, o, s, a, c, d, u, l, f, p, h, w, y];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c, d, u, l, f, p, h, w, y) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = s | 0, this.Dh = a | 0, this.Dl = c | 0, this.Eh = d | 0, this.El = u | 0, this.Fh = l | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = h | 0, this.Hh = w | 0, this.Hl = y | 0;
  }
  process(t, n) {
    for (let v = 0; v < 16; v++, n += 4)
      er[v] = t.getUint32(n), tr[v] = t.getUint32(n += 4);
    for (let v = 16; v < 80; v++) {
      const O = er[v - 15] | 0, T = tr[v - 15] | 0, C = gi(O, T, 1) ^ gi(O, T, 8) ^ Mf(O, T, 7), U = mi(O, T, 1) ^ mi(O, T, 8) ^ Kf(O, T, 7), L = er[v - 2] | 0, $ = tr[v - 2] | 0, N = gi(L, $, 19) ^ $s(L, $, 61) ^ Mf(L, $, 6), M = mi(L, $, 19) ^ Os(L, $, 61) ^ Kf(L, $, 6), S = c2(U, M, tr[v - 7], tr[v - 16]), E = d2(S, C, N, er[v - 7], er[v - 16]);
      er[v] = E | 0, tr[v] = S | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: d, Dl: u, Eh: l, El: f, Fh: p, Fl: h, Gh: w, Gl: y, Hh: b, Hl: g } = this;
    for (let v = 0; v < 80; v++) {
      const O = gi(l, f, 14) ^ gi(l, f, 18) ^ $s(l, f, 41), T = mi(l, f, 14) ^ mi(l, f, 18) ^ Os(l, f, 41), C = l & p ^ ~l & w, U = f & h ^ ~f & y, L = l2(g, T, U, y2[v], tr[v]), $ = u2(L, b, O, C, h2[v], er[v]), N = L | 0, M = gi(r, i, 28) ^ $s(r, i, 34) ^ $s(r, i, 39), S = mi(r, i, 28) ^ Os(r, i, 34) ^ Os(r, i, 39), E = r & o ^ r & a ^ o & a, x = i & s ^ i & c ^ s & c;
      b = w | 0, g = y | 0, w = p | 0, y = h | 0, p = l | 0, h = f | 0, { h: l, l: f } = vn(d | 0, u | 0, $ | 0, N | 0), d = a | 0, u = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const k = s2(N, S, x);
      r = a2(k, $, M, E), i = k | 0;
    }
    ({ h: r, l: i } = vn(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = vn(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = vn(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: d, l: u } = vn(this.Dh | 0, this.Dl | 0, d | 0, u | 0), { h: l, l: f } = vn(this.Eh | 0, this.El | 0, l | 0, f | 0), { h: p, l: h } = vn(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: w, l: y } = vn(this.Gh | 0, this.Gl | 0, w | 0, y | 0), { h: b, l: g } = vn(this.Hh | 0, this.Hl | 0, b | 0, g | 0), this.set(r, i, o, s, a, c, d, u, l, f, p, h, w, y, b, g);
  }
  roundClean() {
    Sr(er, tr);
  }
  destroy() {
    Sr(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
};
const jl = /* @__PURE__ */ Nl(() => new p2()), Ff = /* @__PURE__ */ Nl(() => new w2());
let mw = class extends ew {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, Xy(t);
    const r = Hl(n);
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
    this.oHash.update(o), Sr(o);
  }
  update(t) {
    return Ea(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    Ea(this), pt(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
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
const _a = (e, t, n) => new mw(e, t).update(n).digest();
_a.create = (e, t) => new mw(e, t);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Vi = BigInt(0), zr = BigInt(1);
function Ia(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function qc(e, t) {
  const n = pw(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function bw(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function Wc(e, t) {
  bw(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = as(e), s = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: s };
}
function jf(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: s } = n;
  let a = Number(e & i), c = e >> s;
  a > r && (a -= o, c += zr);
  const d = t * r, u = d + Math.abs(a) - 1, l = a === 0, f = a < 0, p = t % 2 !== 0;
  return { nextN: c, offset: u, isZero: l, isNeg: f, isNegF: p, offsetF: d };
}
function g2(e, t) {
  if (!Array.isArray(e))
    throw new Error("array expected");
  e.forEach((n, r) => {
    if (!(n instanceof t))
      throw new Error("invalid point at index " + r);
  });
}
function m2(e, t) {
  if (!Array.isArray(e))
    throw new Error("array of scalars expected");
  e.forEach((n, r) => {
    if (!t.isValid(n))
      throw new Error("invalid scalar at index " + r);
  });
}
const Gc = /* @__PURE__ */ new WeakMap(), vw = /* @__PURE__ */ new WeakMap();
function Zc(e) {
  return vw.get(e) || 1;
}
function Vf(e) {
  if (e !== Vi)
    throw new Error("invalid wNAF");
}
class b2 {
  // Parametrized with a given Point class (not individual point)
  constructor(t, n) {
    this.BASE = t.BASE, this.ZERO = t.ZERO, this.Fn = t.Fn, this.bits = n;
  }
  // non-const time multiplication ladder
  _unsafeLadder(t, n, r = this.ZERO) {
    let i = t;
    for (; n > Vi; )
      n & zr && (r = r.add(i)), i = i.double(), n >>= zr;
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
    const { windows: r, windowSize: i } = Wc(n, this.bits), o = [];
    let s = t, a = s;
    for (let c = 0; c < r; c++) {
      a = s, o.push(a);
      for (let d = 1; d < i; d++)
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
    const s = Wc(t, this.bits);
    for (let a = 0; a < s.windows; a++) {
      const { nextN: c, offset: d, isZero: u, isNeg: l, isNegF: f, offsetF: p } = jf(r, a, s);
      r = c, u ? o = o.add(Ia(f, n[p])) : i = i.add(Ia(l, n[d]));
    }
    return Vf(r), { p: i, f: o };
  }
  /**
   * Implements ec unsafe (non const-time) multiplication using precomputed tables and w-ary non-adjacent form.
   * @param acc accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = Wc(t, this.bits);
    for (let s = 0; s < o.windows && r !== Vi; s++) {
      const { nextN: a, offset: c, isZero: d, isNeg: u } = jf(r, s, o);
      if (r = a, !d) {
        const l = n[c];
        i = i.add(u ? l.negate() : l);
      }
    }
    return Vf(r), i;
  }
  getPrecomputes(t, n, r) {
    let i = Gc.get(n);
    return i || (i = this.precomputeWindow(n, t), t !== 1 && (typeof r == "function" && (i = r(i)), Gc.set(n, i))), i;
  }
  cached(t, n, r) {
    const i = Zc(t);
    return this.wNAF(i, this.getPrecomputes(i, t, r), n);
  }
  unsafe(t, n, r, i) {
    const o = Zc(t);
    return o === 1 ? this._unsafeLadder(t, n, i) : this.wNAFUnsafe(o, this.getPrecomputes(o, t, r), n, i);
  }
  // We calculate precomputes for elliptic curve point multiplication
  // using windowed method. This specifies window size and
  // stores precomputed values. Usually only base point would be precomputed.
  createCache(t, n) {
    bw(n, this.bits), vw.set(t, n), Gc.delete(t);
  }
  hasCache(t) {
    return Zc(t) !== 1;
  }
}
function v2(e, t, n, r) {
  let i = t, o = e.ZERO, s = e.ZERO;
  for (; n > Vi || r > Vi; )
    n & zr && (o = o.add(i)), r & zr && (s = s.add(i)), i = i.double(), n >>= zr, r >>= zr;
  return { p1: o, p2: s };
}
function x2(e, t, n, r) {
  g2(n, e), m2(r, t);
  const i = n.length, o = r.length;
  if (i !== o)
    throw new Error("arrays of points and scalars must have equal length");
  const s = e.ZERO, a = ow(BigInt(i));
  let c = 1;
  a > 12 ? c = a - 3 : a > 4 ? c = a - 2 : a > 0 && (c = 2);
  const d = as(c), u = new Array(Number(d) + 1).fill(s), l = Math.floor((t.BITS - 1) / c) * c;
  let f = s;
  for (let p = l; p >= 0; p -= c) {
    u.fill(s);
    for (let w = 0; w < o; w++) {
      const y = r[w], b = Number(y >> BigInt(p) & d);
      u[b] = u[b].add(n[w]);
    }
    let h = s;
    for (let w = u.length - 1, y = s; w > 0; w--)
      y = y.add(u[w]), h = h.add(y);
    if (f = f.add(h), p !== 0)
      for (let w = 0; w < c; w++)
        f = f.double();
  }
  return f;
}
function qf(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return J1(t), t;
  } else
    return cs(e, { isLE: n });
}
function k2(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const d = t[c];
    if (!(typeof d == "bigint" && d > Vi))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = qf(t.p, n.Fp, r), o = qf(t.n, n.Fn, r), a = ["Gx", "Gy", "a", "b"];
  for (const c of a)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Wf = (e, t) => (e + (e >= 0 ? t : -t) / xw) / t;
function S2(e, t, n) {
  const [[r, i], [o, s]] = t, a = Wf(s * e, n), c = Wf(-i * e, n);
  let d = e - a * r - c * o, u = -a * i - c * s;
  const l = d < Tn, f = u < Tn;
  l && (d = -d), f && (u = -u);
  const p = as(Math.ceil(ow(n) / 2)) + Li;
  if (d < Tn || d >= p || u < Tn || u >= p)
    throw new Error("splitScalar (endomorphism): failed, k=" + e);
  return { k1neg: l, k1: d, k2neg: f, k2: u };
}
function Dd(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function Yc(e, t) {
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return Aa(n.lowS, "lowS"), Aa(n.prehash, "prehash"), n.format !== void 0 && Dd(n.format), n;
}
class E2 extends Error {
  constructor(t = "") {
    super(t);
  }
}
const An = {
  // asn.1 DER encoding utils
  Err: E2,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = An;
      if (e < 0 || e > 256)
        throw new n("tlv.encode: wrong tag");
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = Bs(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? Bs(i.length / 2 | 128) : "";
      return Bs(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = An;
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
        const d = t.subarray(r, r + c);
        if (d.length !== c)
          throw new n("tlv.decode: length bytes not complete");
        if (d[0] === 0)
          throw new n("tlv.decode(long): zero leftmost byte");
        for (const u of d)
          s = s << 8 | u;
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
      const { Err: t } = An;
      if (e < Tn)
        throw new t("integer: negative integers are not allowed");
      let n = Bs(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = An;
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return yc(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = An, i = st("signature", e), { v: o, l: s } = r.decode(48, i);
    if (s.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: a, l: c } = r.decode(2, o), { v: d, l: u } = r.decode(2, c);
    if (u.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(a), s: n.decode(d) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = An, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
}, Tn = BigInt(0), Li = BigInt(1), xw = BigInt(2), Cs = BigInt(3), A2 = BigInt(4);
function Ti(e, t) {
  const { BYTES: n } = e;
  let r;
  if (typeof t == "bigint")
    r = t;
  else {
    let i = st("private key", t);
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
function _2(e, t = {}) {
  const n = k2("weierstrass", e, t), { Fp: r, Fn: i } = n;
  let o = n.CURVE;
  const { h: s, n: a } = o;
  Ml(t, {}, {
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
  const d = Sw(r, i);
  function u() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function l(S, E, x) {
    const { x: k, y: _ } = E.toAffine(), B = r.toBytes(k);
    if (Aa(x, "isCompressed"), x) {
      u();
      const A = !r.isOdd(_);
      return xt(kw(A), B);
    } else
      return xt(Uint8Array.of(4), B, r.toBytes(_));
  }
  function f(S) {
    Nr(S, void 0, "Point");
    const { publicKey: E, publicKeyUncompressed: x } = d, k = S.length, _ = S[0], B = S.subarray(1);
    if (k === E && (_ === 2 || _ === 3)) {
      const A = r.fromBytes(B);
      if (!r.isValid(A))
        throw new Error("bad point: is not on curve, wrong x");
      const I = w(A);
      let P;
      try {
        P = r.sqrt(I);
      } catch (F) {
        const D = F instanceof Error ? ": " + F.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + D);
      }
      u();
      const R = r.isOdd(P);
      return (_ & 1) === 1 !== R && (P = r.neg(P)), { x: A, y: P };
    } else if (k === x && _ === 4) {
      const A = r.BYTES, I = r.fromBytes(B.subarray(0, A)), P = r.fromBytes(B.subarray(A, A * 2));
      if (!y(I, P))
        throw new Error("bad point: is not on curve");
      return { x: I, y: P };
    } else
      throw new Error(`bad point: got length ${k}, expected compressed=${E} or uncompressed=${x}`);
  }
  const p = t.toBytes || l, h = t.fromBytes || f;
  function w(S) {
    const E = r.sqr(S), x = r.mul(E, S);
    return r.add(r.add(x, r.mul(S, o.a)), o.b);
  }
  function y(S, E) {
    const x = r.sqr(E), k = w(S);
    return r.eql(x, k);
  }
  if (!y(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const b = r.mul(r.pow(o.a, Cs), A2), g = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(b, g)))
    throw new Error("bad curve params: a or b");
  function v(S, E, x = !1) {
    if (!r.isValid(E) || x && r.is0(E))
      throw new Error(`bad point coordinate ${S}`);
    return E;
  }
  function O(S) {
    if (!(S instanceof $))
      throw new Error("ProjectivePoint expected");
  }
  function T(S) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return S2(S, c.basises, i.ORDER);
  }
  const C = Hf((S, E) => {
    const { X: x, Y: k, Z: _ } = S;
    if (r.eql(_, r.ONE))
      return { x, y: k };
    const B = S.is0();
    E == null && (E = B ? r.ONE : r.inv(_));
    const A = r.mul(x, E), I = r.mul(k, E), P = r.mul(_, E);
    if (B)
      return { x: r.ZERO, y: r.ZERO };
    if (!r.eql(P, r.ONE))
      throw new Error("invZ was invalid");
    return { x: A, y: I };
  }), U = Hf((S) => {
    if (S.is0()) {
      if (t.allowInfinityPoint && !r.is0(S.Y))
        return;
      throw new Error("bad point: ZERO");
    }
    const { x: E, y: x } = S.toAffine();
    if (!r.isValid(E) || !r.isValid(x))
      throw new Error("bad point: x or y not field elements");
    if (!y(E, x))
      throw new Error("bad point: equation left != right");
    if (!S.isTorsionFree())
      throw new Error("bad point: not in prime-order subgroup");
    return !0;
  });
  function L(S, E, x, k, _) {
    return x = new $(r.mul(x.X, S), x.Y, x.Z), E = Ia(k, E), x = Ia(_, x), E.add(x);
  }
  class $ {
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    constructor(E, x, k) {
      this.X = v("x", E), this.Y = v("y", x, !0), this.Z = v("z", k), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(E) {
      const { x, y: k } = E || {};
      if (!E || !r.isValid(x) || !r.isValid(k))
        throw new Error("invalid affine point");
      if (E instanceof $)
        throw new Error("projective point not allowed");
      return r.is0(x) && r.is0(k) ? $.ZERO : new $(x, k, r.ONE);
    }
    static fromBytes(E) {
      const x = $.fromAffine(h(Nr(E, void 0, "point")));
      return x.assertValidity(), x;
    }
    static fromHex(E) {
      return $.fromBytes(st("pointHex", E));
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
    precompute(E = 8, x = !0) {
      return M.createCache(this, E), x || this.multiply(Cs), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      U(this);
    }
    hasEvenY() {
      const { y: E } = this.toAffine();
      if (!r.isOdd)
        throw new Error("Field doesn't support isOdd");
      return !r.isOdd(E);
    }
    /** Compare one point to another. */
    equals(E) {
      O(E);
      const { X: x, Y: k, Z: _ } = this, { X: B, Y: A, Z: I } = E, P = r.eql(r.mul(x, I), r.mul(B, _)), R = r.eql(r.mul(k, I), r.mul(A, _));
      return P && R;
    }
    /** Flips point to one corresponding to (x, -y) in Affine coordinates. */
    negate() {
      return new $(this.X, r.neg(this.Y), this.Z);
    }
    // Renes-Costello-Batina exception-free doubling formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 3
    // Cost: 8M + 3S + 3*a + 2*b3 + 15add.
    double() {
      const { a: E, b: x } = o, k = r.mul(x, Cs), { X: _, Y: B, Z: A } = this;
      let I = r.ZERO, P = r.ZERO, R = r.ZERO, H = r.mul(_, _), F = r.mul(B, B), D = r.mul(A, A), K = r.mul(_, B);
      return K = r.add(K, K), R = r.mul(_, A), R = r.add(R, R), I = r.mul(E, R), P = r.mul(k, D), P = r.add(I, P), I = r.sub(F, P), P = r.add(F, P), P = r.mul(I, P), I = r.mul(K, I), R = r.mul(k, R), D = r.mul(E, D), K = r.sub(H, D), K = r.mul(E, K), K = r.add(K, R), R = r.add(H, H), H = r.add(R, H), H = r.add(H, D), H = r.mul(H, K), P = r.add(P, H), D = r.mul(B, A), D = r.add(D, D), H = r.mul(D, K), I = r.sub(I, H), R = r.mul(D, F), R = r.add(R, R), R = r.add(R, R), new $(I, P, R);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(E) {
      O(E);
      const { X: x, Y: k, Z: _ } = this, { X: B, Y: A, Z: I } = E;
      let P = r.ZERO, R = r.ZERO, H = r.ZERO;
      const F = o.a, D = r.mul(o.b, Cs);
      let K = r.mul(x, B), j = r.mul(k, A), q = r.mul(_, I), z = r.add(x, k), W = r.add(B, A);
      z = r.mul(z, W), W = r.add(K, j), z = r.sub(z, W), W = r.add(x, _);
      let G = r.add(B, I);
      return W = r.mul(W, G), G = r.add(K, q), W = r.sub(W, G), G = r.add(k, _), P = r.add(A, I), G = r.mul(G, P), P = r.add(j, q), G = r.sub(G, P), H = r.mul(F, W), P = r.mul(D, q), H = r.add(P, H), P = r.sub(j, H), H = r.add(j, H), R = r.mul(P, H), j = r.add(K, K), j = r.add(j, K), q = r.mul(F, q), W = r.mul(D, W), j = r.add(j, q), q = r.sub(K, q), q = r.mul(F, q), W = r.add(W, q), K = r.mul(j, W), R = r.add(R, K), K = r.mul(G, W), P = r.mul(z, P), P = r.sub(P, K), K = r.mul(z, j), H = r.mul(G, H), H = r.add(H, K), new $(P, R, H);
    }
    subtract(E) {
      return this.add(E.negate());
    }
    is0() {
      return this.equals($.ZERO);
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
    multiply(E) {
      const { endo: x } = t;
      if (!i.isValidNot0(E))
        throw new Error("invalid scalar: out of range");
      let k, _;
      const B = (A) => M.cached(this, A, (I) => qc($, I));
      if (x) {
        const { k1neg: A, k1: I, k2neg: P, k2: R } = T(E), { p: H, f: F } = B(I), { p: D, f: K } = B(R);
        _ = F.add(K), k = L(x.beta, H, D, A, P);
      } else {
        const { p: A, f: I } = B(E);
        k = A, _ = I;
      }
      return qc($, [k, _])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(E) {
      const { endo: x } = t, k = this;
      if (!i.isValid(E))
        throw new Error("invalid scalar: out of range");
      if (E === Tn || k.is0())
        return $.ZERO;
      if (E === Li)
        return k;
      if (M.hasCache(this))
        return this.multiply(E);
      if (x) {
        const { k1neg: _, k1: B, k2neg: A, k2: I } = T(E), { p1: P, p2: R } = v2($, k, B, I);
        return L(x.beta, P, R, _, A);
      } else
        return M.unsafe(k, E);
    }
    multiplyAndAddUnsafe(E, x, k) {
      const _ = this.multiplyUnsafe(x).add(E.multiplyUnsafe(k));
      return _.is0() ? void 0 : _;
    }
    /**
     * Converts Projective point to affine (x, y) coordinates.
     * @param invertedZ Z^-1 (inverted zero) - optional, precomputation is useful for invertBatch
     */
    toAffine(E) {
      return C(this, E);
    }
    /**
     * Checks whether Point is free of torsion elements (is in prime subgroup).
     * Always torsion-free for cofactor=1 curves.
     */
    isTorsionFree() {
      const { isTorsionFree: E } = t;
      return s === Li ? !0 : E ? E($, this) : M.unsafe(this, a).is0();
    }
    clearCofactor() {
      const { clearCofactor: E } = t;
      return s === Li ? this : E ? E($, this) : this.multiplyUnsafe(s);
    }
    isSmallOrder() {
      return this.multiplyUnsafe(s).is0();
    }
    toBytes(E = !0) {
      return Aa(E, "isCompressed"), this.assertValidity(), p($, this, E);
    }
    toHex(E = !0) {
      return Wr(this.toBytes(E));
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
    toRawBytes(E = !0) {
      return this.toBytes(E);
    }
    _setWindowSize(E) {
      this.precompute(E);
    }
    static normalizeZ(E) {
      return qc($, E);
    }
    static msm(E, x) {
      return x2($, i, E, x);
    }
    static fromPrivateKey(E) {
      return $.BASE.multiply(Ti(i, E));
    }
  }
  $.BASE = new $(o.Gx, o.Gy, r.ONE), $.ZERO = new $(r.ZERO, r.ONE, r.ZERO), $.Fp = r, $.Fn = i;
  const N = i.BITS, M = new b2($, t.endo ? Math.ceil(N / 2) : N);
  return $.BASE.precompute(8), $;
}
function kw(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function Sw(e, t) {
  return {
    secretKey: t.BYTES,
    publicKey: 1 + e.BYTES,
    publicKeyUncompressed: 1 + 2 * e.BYTES,
    publicKeyHasPrefix: !0,
    signature: 2 * t.BYTES
  };
}
function I2(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes || tw, i = Object.assign(Sw(e.Fp, n), { seed: ww(n.ORDER) });
  function o(p) {
    try {
      return !!Ti(n, p);
    } catch {
      return !1;
    }
  }
  function s(p, h) {
    const { publicKey: w, publicKeyUncompressed: y } = i;
    try {
      const b = p.length;
      return h === !0 && b !== w || h === !1 && b !== y ? !1 : !!e.fromBytes(p);
    } catch {
      return !1;
    }
  }
  function a(p = r(i.seed)) {
    return e2(Nr(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, h = !0) {
    return e.BASE.multiply(Ti(n, p)).toBytes(h);
  }
  function d(p) {
    const h = a(p);
    return { secretKey: h, publicKey: c(h) };
  }
  function u(p) {
    if (typeof p == "bigint")
      return !1;
    if (p instanceof e)
      return !0;
    const { secretKey: h, publicKey: w, publicKeyUncompressed: y } = i;
    if (n.allowedLengths || h === w)
      return;
    const b = st("key", p).length;
    return b === w || b === y;
  }
  function l(p, h, w = !0) {
    if (u(p) === !0)
      throw new Error("first arg must be private key");
    if (u(h) === !1)
      throw new Error("second arg must be public key");
    const y = Ti(n, p);
    return e.fromHex(h).multiply(y).toBytes(w);
  }
  return Object.freeze({ getPublicKey: c, getSharedSecret: l, keygen: d, Point: e, utils: {
    isValidSecretKey: o,
    isValidPublicKey: s,
    randomSecretKey: a,
    // TODO: remove
    isValidPrivateKey: o,
    randomPrivateKey: a,
    normPrivateKeyToScalar: (p) => Ti(n, p),
    precompute(p = 8, h = e.BASE) {
      return h.precompute(p, !1);
    }
  }, lengths: i });
}
function T2(e, t, n = {}) {
  Xy(t), Ml(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  });
  const r = n.randomBytes || tw, i = n.hmac || ((x, ...k) => _a(t, x, xt(...k))), { Fp: o, Fn: s } = e, { ORDER: a, BITS: c } = s, { keygen: d, getPublicKey: u, getSharedSecret: l, utils: f, lengths: p } = I2(e, n), h = {
    prehash: !1,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !1,
    format: void 0,
    //'compact' as ECDSASigFormat,
    extraEntropy: !1
  }, w = "compact";
  function y(x) {
    const k = a >> Li;
    return x > k;
  }
  function b(x, k) {
    if (!s.isValidNot0(k))
      throw new Error(`invalid signature ${x}: out of range 1..Point.Fn.ORDER`);
    return k;
  }
  function g(x, k) {
    Dd(k);
    const _ = p.signature, B = k === "compact" ? _ : k === "recovered" ? _ + 1 : void 0;
    return Nr(x, B, `${k} signature`);
  }
  class v {
    constructor(k, _, B) {
      this.r = b("r", k), this.s = b("s", _), B != null && (this.recovery = B), Object.freeze(this);
    }
    static fromBytes(k, _ = w) {
      g(k, _);
      let B;
      if (_ === "der") {
        const { r: R, s: H } = An.toSig(Nr(k));
        return new v(R, H);
      }
      _ === "recovered" && (B = k[0], _ = "compact", k = k.subarray(1));
      const A = s.BYTES, I = k.subarray(0, A), P = k.subarray(A, A * 2);
      return new v(s.fromBytes(I), s.fromBytes(P), B);
    }
    static fromHex(k, _) {
      return this.fromBytes(zo(k), _);
    }
    addRecoveryBit(k) {
      return new v(this.r, this.s, k);
    }
    recoverPublicKey(k) {
      const _ = o.ORDER, { r: B, s: A, recovery: I } = this;
      if (I == null || ![0, 1, 2, 3].includes(I))
        throw new Error("recovery id invalid");
      if (a * xw < _ && I > 1)
        throw new Error("recovery id is ambiguous for h>1 curve");
      const R = I === 2 || I === 3 ? B + a : B;
      if (!o.isValid(R))
        throw new Error("recovery id 2 or 3 invalid");
      const H = o.toBytes(R), F = e.fromBytes(xt(kw((I & 1) === 0), H)), D = s.inv(R), K = T(st("msgHash", k)), j = s.create(-K * D), q = s.create(A * D), z = e.BASE.multiplyUnsafe(j).add(F.multiplyUnsafe(q));
      if (z.is0())
        throw new Error("point at infinify");
      return z.assertValidity(), z;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return y(this.s);
    }
    toBytes(k = w) {
      if (Dd(k), k === "der")
        return zo(An.hexFromSig(this));
      const _ = s.toBytes(this.r), B = s.toBytes(this.s);
      if (k === "recovered") {
        if (this.recovery == null)
          throw new Error("recovery bit must be present");
        return xt(Uint8Array.of(this.recovery), _, B);
      }
      return xt(_, B);
    }
    toHex(k) {
      return Wr(this.toBytes(k));
    }
    // TODO: remove
    assertValidity() {
    }
    static fromCompact(k) {
      return v.fromBytes(st("sig", k), "compact");
    }
    static fromDER(k) {
      return v.fromBytes(st("sig", k), "der");
    }
    normalizeS() {
      return this.hasHighS() ? new v(this.r, s.neg(this.s), this.recovery) : this;
    }
    toDERRawBytes() {
      return this.toBytes("der");
    }
    toDERHex() {
      return Wr(this.toBytes("der"));
    }
    toCompactRawBytes() {
      return this.toBytes("compact");
    }
    toCompactHex() {
      return Wr(this.toBytes("compact"));
    }
  }
  const O = n.bits2int || function(k) {
    if (k.length > 8192)
      throw new Error("input is too large");
    const _ = yc(k), B = k.length * 8 - c;
    return B > 0 ? _ >> BigInt(B) : _;
  }, T = n.bits2int_modN || function(k) {
    return s.create(O(k));
  }, C = as(c);
  function U(x) {
    return j1("num < 2^" + c, x, Tn, C), s.toBytes(x);
  }
  function L(x, k) {
    return Nr(x, void 0, "message"), k ? Nr(t(x), void 0, "prehashed message") : x;
  }
  function $(x, k, _) {
    if (["recovered", "canonical"].some((j) => j in _))
      throw new Error("sign() legacy options not supported");
    const { lowS: B, prehash: A, extraEntropy: I } = Yc(_, h);
    x = L(x, A);
    const P = T(x), R = Ti(s, k), H = [U(R), U(P)];
    if (I != null && I !== !1) {
      const j = I === !0 ? r(p.secretKey) : I;
      H.push(st("extraEntropy", j));
    }
    const F = xt(...H), D = P;
    function K(j) {
      const q = O(j);
      if (!s.isValidNot0(q))
        return;
      const z = s.inv(q), W = e.BASE.multiply(q).toAffine(), G = s.create(W.x);
      if (G === Tn)
        return;
      const se = s.create(z * s.create(D + G * R));
      if (se === Tn)
        return;
      let ie = (W.x === G ? 0 : 2) | Number(W.y & Li), Pe = se;
      return B && y(se) && (Pe = s.neg(se), ie ^= 1), new v(G, Pe, ie);
    }
    return { seed: F, k2sig: K };
  }
  function N(x, k, _ = {}) {
    x = st("message", x);
    const { seed: B, k2sig: A } = $(x, k, _);
    return V1(t.outputLen, s.BYTES, i)(B, A);
  }
  function M(x) {
    let k;
    const _ = typeof x == "string" || hc(x), B = !_ && x !== null && typeof x == "object" && typeof x.r == "bigint" && typeof x.s == "bigint";
    if (!_ && !B)
      throw new Error("invalid signature, expected Uint8Array, hex string or Signature instance");
    if (B)
      k = new v(x.r, x.s);
    else if (_) {
      try {
        k = v.fromBytes(st("sig", x), "der");
      } catch (A) {
        if (!(A instanceof An.Err))
          throw A;
      }
      if (!k)
        try {
          k = v.fromBytes(st("sig", x), "compact");
        } catch {
          return !1;
        }
    }
    return k || !1;
  }
  function S(x, k, _, B = {}) {
    const { lowS: A, prehash: I, format: P } = Yc(B, h);
    if (_ = st("publicKey", _), k = L(st("message", k), I), "strict" in B)
      throw new Error("options.strict was renamed to lowS");
    const R = P === void 0 ? M(x) : v.fromBytes(st("sig", x), P);
    if (R === !1)
      return !1;
    try {
      const H = e.fromBytes(_);
      if (A && R.hasHighS())
        return !1;
      const { r: F, s: D } = R, K = T(k), j = s.inv(D), q = s.create(K * j), z = s.create(F * j), W = e.BASE.multiplyUnsafe(q).add(H.multiplyUnsafe(z));
      return W.is0() ? !1 : s.create(W.x) === F;
    } catch {
      return !1;
    }
  }
  function E(x, k, _ = {}) {
    const { prehash: B } = Yc(_, h);
    return k = L(k, B), v.fromBytes(x, "recovered").recoverPublicKey(k).toBytes();
  }
  return Object.freeze({
    keygen: d,
    getPublicKey: u,
    getSharedSecret: l,
    utils: f,
    lengths: p,
    Point: e,
    sign: N,
    verify: S,
    recoverPublicKey: E,
    Signature: v,
    hash: t
  });
}
function B2(e) {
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
  const i = cs(t.n, {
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
function P2(e) {
  const { CURVE: t, curveOpts: n } = B2(e), r = {
    hmac: e.hmac,
    randomBytes: e.randomBytes,
    lowS: e.lowS,
    bits2int: e.bits2int,
    bits2int_modN: e.bits2int_modN
  };
  return { CURVE: t, curveOpts: n, hash: e.hash, ecdsaOpts: r };
}
function $2(e, t) {
  const n = t.Point;
  return Object.assign({}, t, {
    ProjectivePoint: n,
    CURVE: Object.assign({}, e, hw(n.Fn.ORDER, n.Fn.BITS))
  });
}
function O2(e) {
  const { CURVE: t, curveOpts: n, hash: r, ecdsaOpts: i } = P2(e), o = _2(t, n), s = T2(o, r, i);
  return $2(e, s);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function C2(e, t) {
  const n = (r) => O2({ ...e, hash: r });
  return { ...n(t), create: n };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Vl = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, R2 = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, Gf = /* @__PURE__ */ BigInt(2);
function U2(e) {
  const t = Vl.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), s = BigInt(23), a = BigInt(44), c = BigInt(88), d = e * e * e % t, u = d * d * e % t, l = gt(u, n, t) * u % t, f = gt(l, n, t) * u % t, p = gt(f, Gf, t) * d % t, h = gt(p, i, t) * p % t, w = gt(h, o, t) * h % t, y = gt(w, a, t) * w % t, b = gt(y, c, t) * y % t, g = gt(b, a, t) * w % t, v = gt(g, n, t) * u % t, O = gt(v, s, t) * h % t, T = gt(O, r, t) * d % t, C = gt(T, Gf, t);
  if (!zd.eql(zd.sqr(C), e))
    throw new Error("Cannot find square root");
  return C;
}
const zd = cs(Vl.p, { sqrt: U2 }), Sn = C2({ ...Vl, Fp: zd, lowS: !0, endo: R2 }, jl), L2 = /* @__PURE__ */ Uint8Array.from([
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
]), Ew = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), H2 = Ew.map((e) => (9 * e + 5) % 16), Aw = /* @__PURE__ */ (() => {
  const n = [[Ew], [H2]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => L2[o]));
  return n;
})(), _w = Aw[0], Iw = Aw[1], Tw = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), N2 = /* @__PURE__ */ _w.map((e, t) => e.map((n) => Tw[t][n])), D2 = /* @__PURE__ */ Iw.map((e, t) => e.map((n) => Tw[t][n])), z2 = /* @__PURE__ */ Uint32Array.from([
  0,
  1518500249,
  1859775393,
  2400959708,
  2840853838
]), M2 = /* @__PURE__ */ Uint32Array.from([
  1352829926,
  1548603684,
  1836072691,
  2053994217,
  0
]);
function Zf(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const Rs = /* @__PURE__ */ new Uint32Array(16);
class K2 extends Fl {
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
      Rs[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, s = o, a = this.h2 | 0, c = a, d = this.h3 | 0, u = d, l = this.h4 | 0, f = l;
    for (let p = 0; p < 5; p++) {
      const h = 4 - p, w = z2[p], y = M2[p], b = _w[p], g = Iw[p], v = N2[p], O = D2[p];
      for (let T = 0; T < 16; T++) {
        const C = Ts(r + Zf(p, o, a, d) + Rs[b[T]] + w, v[T]) + l | 0;
        r = l, l = d, d = Ts(a, 10) | 0, a = o, o = C;
      }
      for (let T = 0; T < 16; T++) {
        const C = Ts(i + Zf(h, s, c, u) + Rs[g[T]] + y, O[T]) + f | 0;
        i = f, f = u, u = Ts(c, 10) | 0, c = s, s = C;
      }
    }
    this.set(this.h1 + a + u | 0, this.h2 + d + f | 0, this.h3 + l + i | 0, this.h4 + r + s | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    Sr(Rs);
  }
  destroy() {
    this.destroyed = !0, Sr(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const F2 = /* @__PURE__ */ Nl(() => new K2());
/*! scure-base - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function Mo(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Bw(e, t) {
  return Array.isArray(t) ? t.length === 0 ? !0 : e ? t.every((n) => typeof n == "string") : t.every((n) => Number.isSafeInteger(n)) : !1;
}
function Pw(e) {
  if (typeof e != "function")
    throw new Error("function expected");
  return !0;
}
function qi(e, t) {
  if (typeof t != "string")
    throw new Error(`${e}: string expected`);
  return !0;
}
function ro(e) {
  if (!Number.isSafeInteger(e))
    throw new Error(`invalid integer: ${e}`);
}
function Ta(e) {
  if (!Array.isArray(e))
    throw new Error("array expected");
}
function Ba(e, t) {
  if (!Bw(!0, t))
    throw new Error(`${e}: array of strings expected`);
}
function ql(e, t) {
  if (!Bw(!1, t))
    throw new Error(`${e}: array of numbers expected`);
}
// @__NO_SIDE_EFFECTS__
function wc(...e) {
  const t = (o) => o, n = (o, s) => (a) => o(s(a)), r = e.map((o) => o.encode).reduceRight(n, t), i = e.map((o) => o.decode).reduce(n, t);
  return { encode: r, decode: i };
}
// @__NO_SIDE_EFFECTS__
function Wl(e) {
  const t = typeof e == "string" ? e.split("") : e, n = t.length;
  Ba("alphabet", t);
  const r = new Map(t.map((i, o) => [i, o]));
  return {
    encode: (i) => (Ta(i), i.map((o) => {
      if (!Number.isSafeInteger(o) || o < 0 || o >= n)
        throw new Error(`alphabet.encode: digit index outside alphabet "${o}". Allowed: ${e}`);
      return t[o];
    })),
    decode: (i) => (Ta(i), i.map((o) => {
      qi("alphabet.decode", o);
      const s = r.get(o);
      if (s === void 0)
        throw new Error(`Unknown letter: "${o}". Allowed: ${e}`);
      return s;
    }))
  };
}
// @__NO_SIDE_EFFECTS__
function Gl(e = "") {
  return qi("join", e), {
    encode: (t) => (Ba("join.decode", t), t.join(e)),
    decode: (t) => (qi("join.decode", t), t.split(e))
  };
}
// @__NO_SIDE_EFFECTS__
function j2(e, t = "=") {
  return ro(e), qi("padding", t), {
    encode(n) {
      for (Ba("padding.encode", n); n.length * e % 8; )
        n.push(t);
      return n;
    },
    decode(n) {
      Ba("padding.decode", n);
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
function Md(e, t, n) {
  if (t < 2)
    throw new Error(`convertRadix: invalid from=${t}, base cannot be less than 2`);
  if (n < 2)
    throw new Error(`convertRadix: invalid to=${n}, base cannot be less than 2`);
  if (Ta(e), !e.length)
    return [];
  let r = 0;
  const i = [], o = Array.from(e, (a) => {
    if (ro(a), a < 0 || a >= t)
      throw new Error(`invalid integer: ${a}`);
    return a;
  }), s = o.length;
  for (; ; ) {
    let a = 0, c = !0;
    for (let d = r; d < s; d++) {
      const u = o[d], l = t * a, f = l + u;
      if (!Number.isSafeInteger(f) || l / t !== a || f - u !== l)
        throw new Error("convertRadix: carry overflow");
      const p = f / n;
      a = f % n;
      const h = Math.floor(p);
      if (o[d] = h, !Number.isSafeInteger(h) || h * n + a !== f)
        throw new Error("convertRadix: carry overflow");
      if (c)
        h ? c = !1 : r = d;
      else continue;
    }
    if (i.push(a), c)
      break;
  }
  for (let a = 0; a < e.length - 1 && e[a] === 0; a++)
    i.push(0);
  return i.reverse();
}
const $w = (e, t) => t === 0 ? e : $w(t, e % t), Pa = /* @__NO_SIDE_EFFECTS__ */ (e, t) => e + (t - $w(e, t)), aa = /* @__PURE__ */ (() => {
  let e = [];
  for (let t = 0; t < 40; t++)
    e.push(2 ** t);
  return e;
})();
function $a(e, t, n, r) {
  if (Ta(e), t <= 0 || t > 32)
    throw new Error(`convertRadix2: wrong from=${t}`);
  if (n <= 0 || n > 32)
    throw new Error(`convertRadix2: wrong to=${n}`);
  if (/* @__PURE__ */ Pa(t, n) > 32)
    throw new Error(`convertRadix2: carry overflow from=${t} to=${n} carryBits=${/* @__PURE__ */ Pa(t, n)}`);
  let i = 0, o = 0;
  const s = aa[t], a = aa[n] - 1, c = [];
  for (const d of e) {
    if (ro(d), d >= s)
      throw new Error(`convertRadix2: invalid data word=${d} from=${t}`);
    if (i = i << t | d, o + t > 32)
      throw new Error(`convertRadix2: carry overflow pos=${o} from=${t}`);
    for (o += t; o >= n; o -= n)
      c.push((i >> o - n & a) >>> 0);
    const u = aa[o];
    if (u === void 0)
      throw new Error("invalid carry");
    i &= u - 1;
  }
  if (i = i << n - o & a, !r && o >= t)
    throw new Error("Excess padding");
  if (!r && i > 0)
    throw new Error(`Non-zero padding: ${i}`);
  return r && o > 0 && c.push(i >>> 0), c;
}
// @__NO_SIDE_EFFECTS__
function Ow(e) {
  ro(e);
  const t = 2 ** 8;
  return {
    encode: (n) => {
      if (!Mo(n))
        throw new Error("radix.encode input should be Uint8Array");
      return Md(Array.from(n), t, e);
    },
    decode: (n) => (ql("radix.decode", n), Uint8Array.from(Md(n, e, t)))
  };
}
// @__NO_SIDE_EFFECTS__
function Cw(e, t = !1) {
  if (ro(e), e <= 0 || e > 32)
    throw new Error("radix2: bits should be in (0..32]");
  if (/* @__PURE__ */ Pa(8, e) > 32 || /* @__PURE__ */ Pa(e, 8) > 32)
    throw new Error("radix2: carry overflow");
  return {
    encode: (n) => {
      if (!Mo(n))
        throw new Error("radix2.encode input should be Uint8Array");
      return $a(Array.from(n), 8, e, !t);
    },
    decode: (n) => (ql("radix2.decode", n), Uint8Array.from($a(n, e, 8, t)))
  };
}
function Yf(e) {
  return Pw(e), function(...t) {
    try {
      return e.apply(null, t);
    } catch {
    }
  };
}
function Rw(e, t) {
  return ro(e), Pw(t), {
    encode(n) {
      if (!Mo(n))
        throw new Error("checksum.encode: input should be Uint8Array");
      const r = t(n).slice(0, e), i = new Uint8Array(n.length + e);
      return i.set(n), i.set(r, n.length), i;
    },
    decode(n) {
      if (!Mo(n))
        throw new Error("checksum.decode: input should be Uint8Array");
      const r = n.slice(0, -e), i = n.slice(-e), o = t(r).slice(0, e);
      for (let s = 0; s < e; s++)
        if (o[s] !== i[s])
          throw new Error("Invalid checksum");
      return r;
    }
  };
}
const Us = {
  alphabet: Wl,
  chain: wc,
  checksum: Rw,
  convertRadix: Md,
  convertRadix2: $a,
  radix: Ow,
  radix2: Cw,
  join: Gl,
  padding: j2
}, V2 = /* @__NO_SIDE_EFFECTS__ */ (e) => /* @__PURE__ */ wc(/* @__PURE__ */ Ow(58), /* @__PURE__ */ Wl(e), /* @__PURE__ */ Gl("")), Uw = /* @__PURE__ */ V2("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"), Lw = (e) => /* @__PURE__ */ wc(Rw(4, (t) => e(e(t))), Uw), q2 = Lw, Kd = /* @__PURE__ */ wc(/* @__PURE__ */ Wl("qpzry9x8gf2tvdw0s3jn54khce6mua7l"), /* @__PURE__ */ Gl("")), Xf = [996825010, 642813549, 513874426, 1027748829, 705979059];
function ho(e) {
  const t = e >> 25;
  let n = (e & 33554431) << 5;
  for (let r = 0; r < Xf.length; r++)
    (t >> r & 1) === 1 && (n ^= Xf[r]);
  return n;
}
function Jf(e, t, n = 1) {
  const r = e.length;
  let i = 1;
  for (let o = 0; o < r; o++) {
    const s = e.charCodeAt(o);
    if (s < 33 || s > 126)
      throw new Error(`Invalid prefix (${e})`);
    i = ho(i) ^ s >> 5;
  }
  i = ho(i);
  for (let o = 0; o < r; o++)
    i = ho(i) ^ e.charCodeAt(o) & 31;
  for (let o of t)
    i = ho(i) ^ o;
  for (let o = 0; o < 6; o++)
    i = ho(i);
  return i ^= n, Kd.encode($a([i % aa[30]], 30, 5, !1));
}
// @__NO_SIDE_EFFECTS__
function Hw(e) {
  const t = e === "bech32" ? 1 : 734539939, n = /* @__PURE__ */ Cw(5), r = n.decode, i = n.encode, o = Yf(r);
  function s(l, f, p = 90) {
    qi("bech32.encode prefix", l), Mo(f) && (f = Array.from(f)), ql("bech32.encode", f);
    const h = l.length;
    if (h === 0)
      throw new TypeError(`Invalid prefix length ${h}`);
    const w = h + 7 + f.length;
    if (p !== !1 && w > p)
      throw new TypeError(`Length ${w} exceeds limit ${p}`);
    const y = l.toLowerCase(), b = Jf(y, f, t);
    return `${y}1${Kd.encode(f)}${b}`;
  }
  function a(l, f = 90) {
    qi("bech32.decode input", l);
    const p = l.length;
    if (p < 8 || f !== !1 && p > f)
      throw new TypeError(`invalid string length: ${p} (${l}). Expected (8..${f})`);
    const h = l.toLowerCase();
    if (l !== h && l !== l.toUpperCase())
      throw new Error("String must be lowercase or uppercase");
    const w = h.lastIndexOf("1");
    if (w === 0 || w === -1)
      throw new Error('Letter "1" must be present between prefix and data only');
    const y = h.slice(0, w), b = h.slice(w + 1);
    if (b.length < 6)
      throw new Error("Data must be at least 6 characters long");
    const g = Kd.decode(b).slice(0, -6), v = Jf(y, g, t);
    if (!b.endsWith(v))
      throw new Error(`Invalid checksum in ${l}: expected "${v}"`);
    return { prefix: y, words: g };
  }
  const c = Yf(a);
  function d(l) {
    const { prefix: f, words: p } = a(l, !1);
    return { prefix: f, words: p, bytes: r(p) };
  }
  function u(l, f) {
    return s(l, i(f));
  }
  return {
    encode: s,
    decode: a,
    encodeFromBytes: u,
    decodeToBytes: d,
    decodeUnsafe: c,
    fromWords: r,
    fromWordsUnsafe: o,
    toWords: i
  };
}
const Qf = /* @__PURE__ */ Hw("bech32"), ep = /* @__PURE__ */ Hw("bech32m");
/*! scure-bip32 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const Ls = Sn.ProjectivePoint, Xc = Lw(jl);
function tp(e) {
  pt(e);
  const t = e.length === 0 ? "0" : Wr(e);
  return BigInt("0x" + t);
}
function W2(e) {
  if (typeof e != "bigint")
    throw new Error("bigint expected");
  return zo(e.toString(16).padStart(64, "0"));
}
const G2 = Qy("Bitcoin seed"), Jc = { private: 76066276, public: 76067358 }, Qc = 2147483648, Z2 = (e) => F2(jl(e)), Y2 = (e) => Ui(e).getUint32(0, !1), Hs = (e) => {
  if (!Number.isSafeInteger(e) || e < 0 || e > 2 ** 32 - 1)
    throw new Error("invalid number, should be from 0 to 2**32-1, got " + e);
  const t = new Uint8Array(4);
  return Ui(t).setUint32(0, e, !1), t;
};
class lr {
  get fingerprint() {
    if (!this.pubHash)
      throw new Error("No publicKey set!");
    return Y2(this.pubHash);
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
    return Xc.encode(this.serialize(this.versions.private, xt(new Uint8Array([0]), t)));
  }
  get publicExtendedKey() {
    if (!this.pubKey)
      throw new Error("No public key");
    return Xc.encode(this.serialize(this.versions.public, this.pubKey));
  }
  static fromMasterSeed(t, n = Jc) {
    if (pt(t), 8 * t.length < 128 || 8 * t.length > 512)
      throw new Error("HDKey: seed length must be between 128 and 512 bits; 256 bits is advised, got " + t.length);
    const r = _a(Ff, G2, t);
    return new lr({
      versions: n,
      chainCode: r.slice(32),
      privateKey: r.slice(0, 32)
    });
  }
  static fromExtendedKey(t, n = Jc) {
    const r = Xc.decode(t), i = Ui(r), o = i.getUint32(0, !1), s = {
      versions: n,
      depth: r[4],
      parentFingerprint: i.getUint32(5, !1),
      index: i.getUint32(9, !1),
      chainCode: r.slice(13, 45)
    }, a = r.slice(45), c = a[0] === 0;
    if (o !== n[c ? "private" : "public"])
      throw new Error("Version mismatch");
    return c ? new lr({ ...s, privateKey: a.slice(1) }) : new lr({ ...s, publicKey: a });
  }
  static fromJSON(t) {
    return lr.fromExtendedKey(t.xpriv);
  }
  constructor(t) {
    if (this.depth = 0, this.index = 0, this.chainCode = null, this.parentFingerprint = 0, !t || typeof t != "object")
      throw new Error("HDKey.constructor must not be called directly");
    if (this.versions = t.versions || Jc, this.depth = t.depth || 0, this.chainCode = t.chainCode || null, this.index = t.index || 0, this.parentFingerprint = t.parentFingerprint || 0, !this.depth && (this.parentFingerprint || this.index))
      throw new Error("HDKey: zero depth with non-zero index/parent fingerprint");
    if (t.publicKey && t.privateKey)
      throw new Error("HDKey: publicKey and privateKey at same time.");
    if (t.privateKey) {
      if (!Sn.utils.isValidPrivateKey(t.privateKey))
        throw new Error("Invalid private key");
      this.privKey = typeof t.privateKey == "bigint" ? t.privateKey : tp(t.privateKey), this.privKeyBytes = W2(this.privKey), this.pubKey = Sn.getPublicKey(t.privateKey, !0);
    } else if (t.publicKey)
      this.pubKey = Ls.fromHex(t.publicKey).toRawBytes(!0);
    else
      throw new Error("HDKey: no public or private key provided");
    this.pubHash = Z2(this.pubKey);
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
      if (!Number.isSafeInteger(a) || a >= Qc)
        throw new Error("Invalid index");
      o[2] === "'" && (a += Qc), r = r.deriveChild(a);
    }
    return r;
  }
  deriveChild(t) {
    if (!this.pubKey || !this.chainCode)
      throw new Error("No publicKey or chainCode set");
    let n = Hs(t);
    if (t >= Qc) {
      const a = this.privateKey;
      if (!a)
        throw new Error("Could not derive hardened child key");
      n = xt(new Uint8Array([0]), a, n);
    } else
      n = xt(this.pubKey, n);
    const r = _a(Ff, this.chainCode, n), i = tp(r.slice(0, 32)), o = r.slice(32);
    if (!Sn.utils.isValidPrivateKey(i))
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
        const a = vt(this.privKey + i, Sn.CURVE.n);
        if (!Sn.utils.isValidPrivateKey(a))
          throw new Error("The tweak was out of range or the resulted private key is invalid");
        s.privateKey = a;
      } else {
        const a = Ls.fromHex(this.pubKey).add(Ls.fromPrivateKey(i));
        if (a.equals(Ls.ZERO))
          throw new Error("The tweak was equal to negative P, which made the result key invalid");
        s.publicKey = a.toRawBytes(!0);
      }
      return new lr(s);
    } catch {
      return this.deriveChild(t + 1);
    }
  }
  sign(t) {
    if (!this.privateKey)
      throw new Error("No privateKey set!");
    return pt(t, 32), Sn.sign(t, this.privKey).toCompactRawBytes();
  }
  verify(t, n) {
    if (pt(t, 32), pt(n, 64), !this.publicKey)
      throw new Error("No publicKey set!");
    let r;
    try {
      r = Sn.Signature.fromCompact(n);
    } catch {
      return !1;
    }
    return Sn.verify(r, t, this.publicKey);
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
    return pt(n, 33), xt(Hs(t), new Uint8Array([this.depth]), Hs(this.parentFingerprint), Hs(this.index), this.chainCode, n);
  }
}
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function X2(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function $o(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function io(e, ...t) {
  if (!X2(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Nw(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  $o(e.outputLen), $o(e.blockLen);
}
function Oa(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function J2(e, t) {
  io(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function Qr(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function ca(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Zt(e, t) {
  return e << 32 - t | e >>> t;
}
function Dw(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function Zl(e) {
  return typeof e == "string" && (e = Dw(e)), io(e), e;
}
function np(e) {
  return typeof e == "string" && (e = Dw(e)), io(e), e;
}
function Q2(e, t) {
  if (t !== void 0 && {}.toString.call(t) !== "[object Object]")
    throw new Error("options should be object or undefined");
  return Object.assign(e, t);
}
let zw = class {
};
function Mw(e) {
  const t = (r) => e().update(Zl(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
class Kw extends zw {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, Nw(t);
    const r = Zl(n);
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
    this.oHash.update(o), Qr(o);
  }
  update(t) {
    return Oa(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    Oa(this), io(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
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
const Fw = (e, t, n) => new Kw(e, t).update(n).digest();
Fw.create = (e, t) => new Kw(e, t);
function ek(e, t, n, r) {
  Nw(e);
  const i = Q2({ dkLen: 32, asyncTick: 10 }, r), { c: o, dkLen: s, asyncTick: a } = i;
  if ($o(o), $o(s), $o(a), o < 1)
    throw new Error("iterations (c) should be >= 1");
  const c = np(t), d = np(n), u = new Uint8Array(s), l = Fw.create(e, c), f = l._cloneInto().update(d);
  return { c: o, dkLen: s, asyncTick: a, DK: u, PRF: l, PRFSalt: f };
}
function tk(e, t, n, r, i) {
  return e.destroy(), t.destroy(), r && r.destroy(), Qr(i), n;
}
function nk(e, t, n, r) {
  const { c: i, dkLen: o, DK: s, PRF: a, PRFSalt: c } = ek(e, t, n, r);
  let d;
  const u = new Uint8Array(4), l = ca(u), f = new Uint8Array(a.outputLen);
  for (let p = 1, h = 0; h < o; p++, h += a.outputLen) {
    const w = s.subarray(h, h + a.outputLen);
    l.setInt32(0, p, !1), (d = c._cloneInto(d)).update(u).digestInto(f), w.set(f.subarray(0, w.length));
    for (let y = 1; y < i; y++) {
      a._cloneInto(d).update(f).digestInto(f);
      for (let b = 0; b < w.length; b++)
        w[b] ^= f[b];
    }
  }
  return tk(a, c, s, d, f);
}
function rk(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, d = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + d, a, r);
}
function ik(e, t, n) {
  return e & t ^ ~e & n;
}
function ok(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let jw = class extends zw {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = ca(this.buffer);
  }
  update(t) {
    Oa(this), t = Zl(t), io(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = ca(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Oa(this), J2(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, Qr(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let l = s; l < i; l++)
      n[l] = 0;
    rk(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = ca(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const d = c / 4, u = this.get();
    if (d > u.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let l = 0; l < d; l++)
      a.setUint32(4 * l, u[l], o);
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
const nr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), Xe = /* @__PURE__ */ Uint32Array.from([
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
]), Ns = /* @__PURE__ */ BigInt(2 ** 32 - 1), rp = /* @__PURE__ */ BigInt(32);
function sk(e, t = !1) {
  return t ? { h: Number(e & Ns), l: Number(e >> rp & Ns) } : { h: Number(e >> rp & Ns) | 0, l: Number(e & Ns) | 0 };
}
function ak(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = sk(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const ip = (e, t, n) => e >>> n, op = (e, t, n) => e << 32 - n | t >>> n, bi = (e, t, n) => e >>> n | t << 32 - n, vi = (e, t, n) => e << 32 - n | t >>> n, Ds = (e, t, n) => e << 64 - n | t >>> n - 32, zs = (e, t, n) => e >>> n - 32 | t << 64 - n;
function xn(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const ck = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), dk = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, lk = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), uk = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, fk = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), pk = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, hk = /* @__PURE__ */ Uint32Array.from([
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
]), rr = /* @__PURE__ */ new Uint32Array(64);
let yk = class extends jw {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = nr[0] | 0, this.B = nr[1] | 0, this.C = nr[2] | 0, this.D = nr[3] | 0, this.E = nr[4] | 0, this.F = nr[5] | 0, this.G = nr[6] | 0, this.H = nr[7] | 0;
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
    for (let l = 0; l < 16; l++, n += 4)
      rr[l] = t.getUint32(n, !1);
    for (let l = 16; l < 64; l++) {
      const f = rr[l - 15], p = rr[l - 2], h = Zt(f, 7) ^ Zt(f, 18) ^ f >>> 3, w = Zt(p, 17) ^ Zt(p, 19) ^ p >>> 10;
      rr[l] = w + rr[l - 7] + h + rr[l - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: u } = this;
    for (let l = 0; l < 64; l++) {
      const f = Zt(a, 6) ^ Zt(a, 11) ^ Zt(a, 25), p = u + f + ik(a, c, d) + hk[l] + rr[l] | 0, w = (Zt(r, 2) ^ Zt(r, 13) ^ Zt(r, 22)) + ok(r, i, o) | 0;
      u = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, u = u + this.H | 0, this.set(r, i, o, s, a, c, d, u);
  }
  roundClean() {
    Qr(rr);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), Qr(this.buffer);
  }
};
const Vw = ak([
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
].map((e) => BigInt(e))), wk = Vw[0], gk = Vw[1], ir = /* @__PURE__ */ new Uint32Array(80), or = /* @__PURE__ */ new Uint32Array(80);
class mk extends jw {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = Xe[0] | 0, this.Al = Xe[1] | 0, this.Bh = Xe[2] | 0, this.Bl = Xe[3] | 0, this.Ch = Xe[4] | 0, this.Cl = Xe[5] | 0, this.Dh = Xe[6] | 0, this.Dl = Xe[7] | 0, this.Eh = Xe[8] | 0, this.El = Xe[9] | 0, this.Fh = Xe[10] | 0, this.Fl = Xe[11] | 0, this.Gh = Xe[12] | 0, this.Gl = Xe[13] | 0, this.Hh = Xe[14] | 0, this.Hl = Xe[15] | 0;
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: s, Dh: a, Dl: c, Eh: d, El: u, Fh: l, Fl: f, Gh: p, Gl: h, Hh: w, Hl: y } = this;
    return [t, n, r, i, o, s, a, c, d, u, l, f, p, h, w, y];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c, d, u, l, f, p, h, w, y) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = s | 0, this.Dh = a | 0, this.Dl = c | 0, this.Eh = d | 0, this.El = u | 0, this.Fh = l | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = h | 0, this.Hh = w | 0, this.Hl = y | 0;
  }
  process(t, n) {
    for (let v = 0; v < 16; v++, n += 4)
      ir[v] = t.getUint32(n), or[v] = t.getUint32(n += 4);
    for (let v = 16; v < 80; v++) {
      const O = ir[v - 15] | 0, T = or[v - 15] | 0, C = bi(O, T, 1) ^ bi(O, T, 8) ^ ip(O, T, 7), U = vi(O, T, 1) ^ vi(O, T, 8) ^ op(O, T, 7), L = ir[v - 2] | 0, $ = or[v - 2] | 0, N = bi(L, $, 19) ^ Ds(L, $, 61) ^ ip(L, $, 6), M = vi(L, $, 19) ^ zs(L, $, 61) ^ op(L, $, 6), S = lk(U, M, or[v - 7], or[v - 16]), E = uk(S, C, N, ir[v - 7], ir[v - 16]);
      ir[v] = E | 0, or[v] = S | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: d, Dl: u, Eh: l, El: f, Fh: p, Fl: h, Gh: w, Gl: y, Hh: b, Hl: g } = this;
    for (let v = 0; v < 80; v++) {
      const O = bi(l, f, 14) ^ bi(l, f, 18) ^ Ds(l, f, 41), T = vi(l, f, 14) ^ vi(l, f, 18) ^ zs(l, f, 41), C = l & p ^ ~l & w, U = f & h ^ ~f & y, L = fk(g, T, U, gk[v], or[v]), $ = pk(L, b, O, C, wk[v], ir[v]), N = L | 0, M = bi(r, i, 28) ^ Ds(r, i, 34) ^ Ds(r, i, 39), S = vi(r, i, 28) ^ zs(r, i, 34) ^ zs(r, i, 39), E = r & o ^ r & a ^ o & a, x = i & s ^ i & c ^ s & c;
      b = w | 0, g = y | 0, w = p | 0, y = h | 0, p = l | 0, h = f | 0, { h: l, l: f } = xn(d | 0, u | 0, $ | 0, N | 0), d = a | 0, u = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const k = ck(N, S, x);
      r = dk(k, $, M, E), i = k | 0;
    }
    ({ h: r, l: i } = xn(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = xn(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = xn(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: d, l: u } = xn(this.Dh | 0, this.Dl | 0, d | 0, u | 0), { h: l, l: f } = xn(this.Eh | 0, this.El | 0, l | 0, f | 0), { h: p, l: h } = xn(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: w, l: y } = xn(this.Gh | 0, this.Gl | 0, w | 0, y | 0), { h: b, l: g } = xn(this.Hh | 0, this.Hl | 0, b | 0, g | 0), this.set(r, i, o, s, a, c, d, u, l, f, p, h, w, y, b, g);
  }
  roundClean() {
    Qr(ir, or);
  }
  destroy() {
    Qr(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
const bk = /* @__PURE__ */ Mw(() => new yk()), vk = /* @__PURE__ */ Mw(() => new mk());
/*! scure-bip39 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const xk = (e) => e[0] === "あいこくしん";
function qw(e) {
  if (typeof e != "string")
    throw new TypeError("invalid mnemonic type: " + typeof e);
  return e.normalize("NFKD");
}
function Ww(e) {
  const t = qw(e), n = t.split(" ");
  if (![12, 15, 18, 21, 24].includes(n.length))
    throw new Error("Invalid mnemonic");
  return { nfkd: t, words: n };
}
function Gw(e) {
  io(e, 16, 20, 24, 28, 32);
}
const kk = (e) => {
  const t = 8 - e.length / 4;
  return new Uint8Array([bk(e)[0] >> t << t]);
};
function Zw(e) {
  if (!Array.isArray(e) || e.length !== 2048 || typeof e[0] != "string")
    throw new Error("Wordlist: expected array of 2048 strings");
  return e.forEach((t) => {
    if (typeof t != "string")
      throw new Error("wordlist: non-string element: " + t);
  }), Us.chain(Us.checksum(1, kk), Us.radix2(11, !0), Us.alphabet(e));
}
function Yw(e, t) {
  const { words: n } = Ww(e), r = Zw(t).decode(n);
  return Gw(r), r;
}
function Sk(e, t) {
  return Gw(e), Zw(t).encode(e).join(xk(t) ? "　" : " ");
}
function Ek(e, t) {
  try {
    Yw(e, t);
  } catch {
    return !1;
  }
  return !0;
}
const Ak = (e) => qw("mnemonic" + e);
function _k(e, t = "") {
  return nk(vk, Ww(e).nfkd, Ak(t), { c: 2048, dkLen: 64 });
}
const oo = `abandon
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
`), Wi = "bitcoin-address-types-v1", Nn = 20, Xw = new TextEncoder().encode(`avibe:protected-hd-wallet:v1
`), Mr = new TextEncoder().encode(`avibe:protected-hd-seed-only:v1
`), Jw = [16, 20, 24, 28, 32], Ik = ["account", "evm", "bitcoin", "bitcoin_p2pkh", "bitcoin_p2wpkh", "solana"];
function zt(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new Error("invalid protected HD object");
  return e;
}
function an(e, t) {
  if (Object.keys(e).length !== t.length || t.some((n) => !Object.hasOwn(e, n))) throw new Error("invalid protected HD fields");
}
function Yl(e) {
  if (typeof e != "number" || !Number.isInteger(e) || e < 0 || e >= Nn) throw new Error("invalid protected HD account");
  return e;
}
function Qw(e) {
  const t = zt(e), n = Yl(t.account);
  if (t.chain === "bitcoin") {
    if (an(t, ["chain", "account", "address_type"]), t.address_type !== "p2pkh" && t.address_type !== "p2wpkh" && t.address_type !== "p2tr") throw new Error("invalid protected HD Bitcoin address type");
    return { chain: "bitcoin", account: n, address_type: t.address_type };
  }
  if (an(t, ["chain", "account"]), t.chain !== "evm" && t.chain !== "solana") throw new Error("invalid protected HD chain");
  return { chain: t.chain, account: n };
}
function Ko(e, t, n = "p2tr") {
  if (Yl(t), e === "evm") return `m/44'/60'/0'/0/${t}`;
  if (e === "bitcoin") {
    const r = n === "p2pkh" ? 44 : n === "p2wpkh" ? 84 : n === "p2tr" ? 86 : void 0;
    if (r === void 0) throw new Error("invalid protected HD Bitcoin address type");
    return `m/${r}'/0'/0'/0/${t}`;
  }
  if (e === "solana") return `m/44'/501'/${t}'/0'`;
  throw new Error("invalid protected HD chain");
}
function In(e, t = !1) {
  if (typeof e != "string" || !(t ? /^[0-9a-f]{64}$/ : /^(02|03)[0-9a-f]{64}$/).test(e)) throw new Error("invalid protected HD public key");
  const n = Fe(e);
  if (t ? !dt.utils.isValidPublicKey(n, !1) : !fe.utils.isValidPublicKey(n)) throw new Error("invalid protected HD public key");
  return e;
}
function si(e) {
  const t = zt(e);
  if (an(t, ["kind", "profile", "accounts"]), t.kind !== "hd-seed" || t.profile !== Wi || !Array.isArray(t.accounts) || t.accounts.length !== Nn) throw new Error("invalid protected HD profile/table");
  return { kind: "hd-seed", profile: Wi, accounts: t.accounts.map((n, r) => {
    const i = zt(n);
    if (an(i, Ik), Yl(i.account) !== r) throw new Error("protected HD accounts must be ordered 0..19");
    return { account: r, evm: In(i.evm), bitcoin: In(i.bitcoin), solana: In(i.solana, !0), bitcoin_p2pkh: In(i.bitcoin_p2pkh), bitcoin_p2wpkh: In(i.bitcoin_p2wpkh) };
  }) };
}
function Tk(e) {
  if (!Jw.includes(e.entropy.length) || e.seed.length !== 64 || typeof e.passphraseRequired != "boolean") throw new Error("invalid protected HD payload");
  const t = new Uint8Array(95 + e.entropy.length);
  return t.set(Xw), t[29] = e.entropy.length, t.set(e.entropy, 30), t.set(e.seed, 30 + e.entropy.length), t[t.length - 1] = Number(e.passphraseRequired), t;
}
function eg(e) {
  const t = e[29];
  if (!Jw.includes(t) || e.length !== 95 + t || Xw.some((n, r) => n !== e[r]) || ![0, 1].includes(e[e.length - 1])) throw new Error("invalid protected HD payload");
  return { entropy: e.slice(30, 30 + t), seed: e.slice(30 + t, 94 + t), passphraseRequired: e[e.length - 1] === 1 };
}
function Bk(e) {
  if (e.length !== 64) throw new Error("invalid protected HD seed-only payload");
  const t = new Uint8Array(Mr.length + 64);
  return t.set(Mr), t.set(e, Mr.length), t;
}
function tg(e) {
  if (e.length === Mr.length + 64 && Mr.every((n, r) => n === e[r]))
    return e.slice(Mr.length, Mr.length + 64);
  const t = eg(e);
  return t.entropy.fill(0), t.seed;
}
function Fd(e) {
  e?.entropy.fill(0), e?.seed.fill(0);
}
function ng(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean).join(" ");
}
function Pk(e) {
  return Sk(e, oo);
}
function rg(e, t) {
  const n = ng(e), r = Yw(n, oo);
  try {
    return { entropy: r, seed: _k(n, t), passphraseRequired: t.normalize("NFKD").length > 0 };
  } catch (i) {
    throw r.fill(0), i;
  }
}
function ig(e, t) {
  let n = Rd(Pd, new TextEncoder().encode("ed25519 seed"), e);
  try {
    for (const r of [44, 501, t, 0]) {
      const i = new Uint8Array(37);
      i.set(n.subarray(0, 32), 1), new DataView(i.buffer).setUint32(33, 2147483648 + r, !1);
      let o;
      try {
        o = Rd(Pd, n.subarray(32), i);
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
function $k(e, t, n) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const r = lr.fromMasterSeed(e);
  let i, o;
  try {
    if (i = r.derive(t), !i.privateKey) throw new Error("protected HD derivation failed");
    return o = new Uint8Array(i.privateKey), n(o);
  } finally {
    o?.fill(0), i?.wipePrivateData(), r.wipePrivateData();
  }
}
function sp(e, t, n) {
  const r = Qw(t);
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  if (r.chain !== "solana") return $k(e, Ko(r.chain, r.account, r.chain === "bitcoin" ? r.address_type : void 0), n);
  const i = ig(e, r.account);
  try {
    return n(i);
  } finally {
    i.fill(0);
  }
}
function Fo(e) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const t = lr.fromMasterSeed(e);
  try {
    return Array.from({ length: Nn }, (n, r) => {
      const i = (s) => {
        const a = t.derive(s);
        try {
          if (!a.publicKey) throw new Error("protected HD derivation failed");
          return Z(a.publicKey);
        } finally {
          a.wipePrivateData();
        }
      }, o = ig(e, r);
      try {
        return { account: r, evm: i(Ko("evm", r)), bitcoin: i(Ko("bitcoin", r)), solana: Z(dt.getPublicKey(o)), bitcoin_p2pkh: i(`m/44'/0'/0'/0/${r}`), bitcoin_p2wpkh: i(`m/84'/0'/0'/0/${r}`) };
      } finally {
        o.fill(0);
      }
    });
  } finally {
    t.wipePrivateData();
  }
}
function gc(e) {
  const t = Fe(In(e.evm)), n = Z(Sa(fe.Point.fromBytes(t).toBytes(!1).slice(1)).slice(-20)), r = Z(Sa(new TextEncoder().encode(n))), i = (d) => Ul(ce(Fe(In(d)))), o = Fe(In(e.bitcoin)).slice(1), s = BigInt(`0x${Z(cr.utils.taggedHash("TapTweak", o))}`);
  if (s >= fe.Point.Fn.ORDER) throw new Error("invalid protected HD Taproot tweak");
  const a = fe.Point.fromBytes(new Uint8Array([2, ...o])), c = s === 0n ? a : a.add(fe.Point.BASE.multiply(s));
  if (c.equals(fe.Point.ZERO)) throw new Error("invalid protected HD Taproot output");
  return {
    eth: "0x" + [...n].map((d, u) => parseInt(r[u], 16) >= 8 ? d.toUpperCase() : d).join(""),
    btc_legacy: q2(ce).encode(new Uint8Array([0, ...i(e.bitcoin_p2pkh)])),
    btc_segwit: Qf.encode("bc", [0, ...Qf.toWords(i(e.bitcoin_p2wpkh))]),
    btc_taproot: ep.encode("bc", [1, ...ep.toWords(c.toBytes(!0).slice(1))]),
    solana: Uw.encode(Fe(In(e.solana, !0)))
  };
}
function Xl(e) {
  const t = JSON.stringify([e.ciphertext, e.nonce, e.wrap_meta]).replace(/[\u007f-\uffff]/g, (n) => "\\u" + n.charCodeAt(0).toString(16).padStart(4, "0"));
  return Z(ce(new TextEncoder().encode(t)));
}
function Ca(e) {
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
  return r(t, 1), zt(t);
}
function Kr(e, t) {
  if (typeof e != "string" || e.length > Math.ceil(Math.max(...t) / 3) * 4 || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) throw new Error("invalid protected HD base64");
  const n = Uint8Array.from(atob(e), (r) => r.charCodeAt(0));
  if (!t.includes(n.length) || btoa(String.fromCharCode(...n)) !== e) throw new Error("invalid protected HD field length/encoding");
  return n;
}
function Ok(e, t) {
  if (t.v !== 1 || t.scheme !== "machine-aesgcm-v1") throw new Error("invalid protected HD envelope version/scheme");
  Kr(e.nonce, [12]), Kr(e.ciphertext, [112, 127, 131, 135, 139, 143]), Kr(t.dek_nonce, [12]), Kr(t.wrapped_dek, [48]);
}
const ap = { '"': 34, "\\": 92, "/": 47, b: 8, f: 12, n: 10, r: 13, t: 9 };
function Ck(e) {
  if (typeof e != "string") return !1;
  let t = 0;
  const n = () => {
    for (; t < e.length && /[\x20\t\r\n]/.test(e[t]); ) t += 1;
  }, r = (a) => {
    if (e[t++] !== '"') return !1;
    let c = 0, d = a !== void 0;
    for (; t < e.length; ) {
      let u = e.charCodeAt(t++);
      if (u === 34) return d && c === a.length;
      if (u === 92) {
        if (t >= e.length) return !1;
        const l = e[t++];
        if (l === "u") {
          const f = e.slice(t, t + 4);
          if (f.length !== 4 || !/^[0-9a-fA-F]{4}$/.test(f)) return !1;
          u = Number.parseInt(f, 16), t += 4;
        } else {
          if (!Object.hasOwn(ap, l)) return !1;
          u = ap[l];
        }
      }
      (a === void 0 || c >= a.length || u !== a.charCodeAt(c)) && (d = !1), c += 1;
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
const Gi = "hpke-x25519-hkdfsha256-aes256gcm-v1", og = "avault:blind-box:v1", Rk = "avault:blind-box:aad:v1", Ra = "machine-aesgcm-v1", mc = 1, bc = "ecdsa-secp256k1-recoverable", jo = "ed25519", Ua = "ecdsa-secp256k1-der", Jl = "schnorr-secp256k1-bip340", Vo = "schnorr-secp256k1-bip341-keypath", Ee = 32, La = 12, vc = 32, Uk = "avault:protected-vmk:kek-passkey:v1", Lk = /^[A-Za-z_][A-Za-z0-9_]*$/, Hk = /^[A-Za-z_][A-Za-z0-9_]*(?:\.[a-z][a-z0-9_]{0,63})?$/, Nk = "avault:protected-root-meta:v1", Dk = new TextEncoder(), zk = new TextDecoder();
function Ql(e) {
  switch (e) {
    case jo:
    case bc:
    case Ua:
    case Jl:
    case Vo:
      return e;
    default:
      throw new Error("unsupported signing scheme");
  }
}
function Dn(e) {
  if (e === void 0 || e === "secp256k1") return "secp256k1";
  if (e === "ed25519") return e;
  throw new Error("unsupported signing curve");
}
function eu(e) {
  if (Ql(e), e === jo) throw new Error("Ed25519 requires exact-message signing, not a digest");
}
function _e(e, t = "bytes") {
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
function We(e) {
  const t = _e(e), n = new ArrayBuffer(t.byteLength);
  return new Uint8Array(n).set(t), t.fill(0), n;
}
function Ke(e) {
  return Dk.encode(e);
}
function Ha(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(Ha).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${Ha(t[n])}`).join(",")}}`;
}
function Gr(e) {
  const t = new Uint8Array(e);
  return crypto.getRandomValues(t), t;
}
function ee(e) {
  const t = _e(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return t.fill(0), btoa(n);
}
function oe(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = t.padEnd(Math.ceil(t.length / 4) * 4, "=");
  return Uint8Array.from(atob(n), (r) => r.charCodeAt(0));
}
function Et(e) {
  return Fe(e.startsWith("0x") ? e.slice(2) : e);
}
function cp(e) {
  return /^(0x)?[0-9a-fA-F]+$/.test(e) && (e.startsWith("0x"), e.length % 2 === 0) ? Et(e) : oe(e);
}
function Mk(e) {
  return Z(_e(e));
}
function sg(e, t = "bytes") {
  return _e(e, t);
}
function me(e, t, n) {
  if (e.length !== t)
    throw new Error(`${n} must be ${t} bytes`);
}
function Nt(e) {
  e && new Uint8Array(e).fill(0);
}
async function Na(e, t, n, r) {
  let i, o, s, a;
  try {
    i = We(e), o = We(t), s = We(n), a = r ? We(r) : void 0;
    const c = await crypto.subtle.importKey("raw", i, "AES-GCM", !1, ["encrypt"]), d = await crypto.subtle.encrypt(
      {
        name: "AES-GCM",
        iv: o,
        ...a ? { additionalData: a } : {}
      },
      c,
      s
    );
    return new Uint8Array(d);
  } finally {
    Nt(i), Nt(o), Nt(s), Nt(a);
  }
}
async function xc(e, t, n, r) {
  let i, o, s, a;
  try {
    i = We(e), o = We(t), s = We(n), a = r ? We(r) : void 0;
    const c = await crypto.subtle.importKey("raw", i, "AES-GCM", !1, ["decrypt"]), d = await crypto.subtle.decrypt(
      {
        name: "AES-GCM",
        iv: o,
        ...a ? { additionalData: a } : {}
      },
      c,
      s
    );
    return new Uint8Array(d);
  } finally {
    Nt(i), Nt(o), Nt(s), Nt(a);
  }
}
async function Kk(e, t, n, r) {
  let i, o, s;
  try {
    i = We(e), o = We(t), s = We(n);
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
    Nt(i), Nt(o), Nt(s);
  }
}
async function ag(e, t) {
  const n = _e(e, "passkey PRF output");
  try {
    const r = _e(t, "passkey PRF salt");
    try {
      if (n.length === 0)
        throw new Error("passkey PRF output is empty");
      return me(r, vc, "passkey PRF salt"), await Kk(n, r, Ke(Uk), Ee);
    } finally {
      r.fill(0);
    }
  } finally {
    n.fill(0);
  }
}
function Fk() {
  return Gr(Ee);
}
function jk() {
  return Gr(vc);
}
function Vk(e) {
  const t = _e(e, "passkey PRF salt");
  try {
    return me(t, vc, "passkey PRF salt"), { prf: { eval: { first: We(t) } } };
  } finally {
    t.fill(0);
  }
}
function jt(e) {
  const t = typeof e == "string" ? JSON.parse(e) : e;
  if (t?.v !== mc || !Array.isArray(t.copies))
    throw new Error("invalid protected wrap_meta");
  return t;
}
async function qk(e, t) {
  const n = _e(e, "VMK"), r = Gr(La);
  let i, o;
  try {
    me(n, Ee, "VMK"), o = _e(t.prfSalt, "passkey PRF salt"), me(o, vc, "passkey PRF salt"), i = await ag(t.prfOutput, o);
    const s = await Na(i, r, n);
    return {
      kind: "passkey",
      kdf: "webauthn-prf-hkdf-sha256",
      prf_salt: ee(o),
      nonce: ee(r),
      wrapped: ee(s),
      ...t.credentialId ? { credential_id: t.credentialId } : {}
    };
  } finally {
    i?.fill(0), o?.fill(0), n.fill(0);
  }
}
async function Wk(e, t) {
  const n = _e(e, "VMK");
  try {
    if (me(n, Ee, "VMK"), t.length === 0)
      throw new Error("at least one protected unlock factor is required");
    const r = [];
    for (const i of t)
      r.push(await qk(n, i));
    return JSON.stringify({ v: mc, copies: r });
  } finally {
    n.fill(0);
  }
}
async function Gk(e, t) {
  const n = oe(e.prf_salt);
  if (t.prfSalt && ee(t.prfSalt) !== e.prf_salt)
    throw n.fill(0), new Error("passkey PRF salt does not match copy");
  const r = await ag(t.prfOutput, n);
  try {
    return await xc(r, oe(e.nonce), oe(e.wrapped));
  } finally {
    r.fill(0), n.fill(0);
  }
}
async function cg(e, t) {
  const n = jt(e);
  for (const r of n.copies)
    try {
      if (r.kind === "passkey") {
        const i = await Gk(r, t);
        try {
          return me(i, Ee, "VMK"), i;
        } catch (o) {
          throw i.fill(0), o;
        }
      }
    } catch {
    }
  throw new Error("no protected VMK copy could be unwrapped");
}
function ei(e) {
  return jt(e).copies.filter((t) => t.kind === "passkey").map((t) => ({
    prfSalt: oe(t.prf_salt),
    ...t.credential_id ? { credentialId: t.credential_id } : {}
  }));
}
function Zk(e, t) {
  const n = jt(e);
  return JSON.stringify({
    ...n,
    rp_id: t.rpId,
    vault_user_handle: t.vaultUserHandle
  });
}
function dg(e) {
  const t = jt(e);
  return delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, JSON.stringify(t);
}
function tu(e) {
  if (e.kind === "hd-seed") {
    if (e.publicKey !== void 0 || e.curve !== void 0 || !e.hd) throw new Error("invalid protected HD context");
    return si(e.hd);
  }
  if (e.hd !== void 0) throw new Error("protected HD table requires HD metadata");
  if (!e.kind) {
    if (e.curve !== void 0) throw new Error("protected record curve requires keypair metadata");
    return;
  }
  const t = Dn(e.curve);
  if (e.kind === "static") {
    if (e.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (e.kind === "keypair") {
    if (typeof e.publicKey != "string" || e.publicKey.length === 0)
      throw new Error("keypair protected record requires a public key");
    return t === "ed25519" && ou(e.publicKey), {
      kind: "keypair",
      public_key: e.publicKey.toLowerCase(),
      ...t === "ed25519" ? { curve: t } : {}
    };
  }
  throw new Error("unsupported protected record kind");
}
function Yk(e) {
  if (e === void 0) return;
  if (typeof e != "object" || e === null)
    throw new Error("protected record metadata is invalid");
  const t = e;
  if (t.kind === "hd-seed") return si(t);
  if (t.curve !== void 0 && t.curve !== "ed25519")
    throw new Error("protected record metadata curve is invalid");
  if (t.kind === "static") {
    if (t.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (t.kind === "keypair")
    return tu({ kind: "keypair", publicKey: t.public_key, curve: t.curve });
  throw new Error("protected record metadata kind is invalid");
}
function ai(e, t) {
  return t?.kind === "hd-seed" ? { name: e, kind: "hd-seed", hd: si(t) } : {
    name: e,
    ...t ? { kind: t.kind } : {},
    ...t?.public_key ? { publicKey: t.public_key } : {},
    ...t?.curve ? { curve: t.curve } : {}
  };
}
function nu(e) {
  return Ke(
    Ha({
      domain: "avault:protected-record:aad:v2",
      name: e.kind === "keypair" || e.kind === "hd-seed" ? wr(e.name) : Un(e.name),
      scheme: e.scheme ?? Ra,
      version: e.version ?? mc,
      record: tu(e) ?? null
    })
  );
}
async function Zr(e, t, n) {
  const r = _e(t, "VMK"), i = Gr(Ee);
  let o;
  try {
    me(r, Ee, "VMK"), o = _e(e, "value");
    const s = nu(n), a = Gr(La), c = await Na(i, a, o, s), d = Gr(La), u = await Na(r, d, i, s);
    return {
      ciphertext: ee(c),
      nonce: ee(a),
      dek_nonce: ee(d),
      wrapped_dek: ee(u)
    };
  } finally {
    i.fill(0), r.fill(0), o?.fill(0);
  }
}
async function lg(e, t, n) {
  const r = _e(t, "VMK");
  try {
    me(r, Ee, "VMK");
    const i = await xc(
      r,
      oe(e.dek_nonce),
      oe(e.wrapped_dek),
      nu(n)
    );
    try {
      return me(i, Ee, "DEK"), i;
    } catch (o) {
      throw i.fill(0), o;
    }
  } finally {
    r.fill(0);
  }
}
async function cn(e, t, n) {
  const r = await lg(e, t, n);
  try {
    return await xc(
      r,
      oe(e.nonce),
      oe(e.ciphertext),
      nu(n)
    );
  } finally {
    r.fill(0);
  }
}
function Yr(e, t, n) {
  const r = jt(t);
  if ("dek_nonce" in r || "wrapped_dek" in r)
    throw new Error("vmk wrap_meta must not already carry a wrapped DEK");
  if ("scheme" in r && r.scheme !== Ra)
    throw new Error("protected wrap_meta has unsupported scheme");
  const i = n ? tu(n) : void 0;
  return {
    ciphertext: e.ciphertext,
    nonce: e.nonce,
    wrap_meta: JSON.stringify({
      ...r,
      scheme: Ra,
      ...i ? { record_meta: i } : {},
      dek_nonce: e.dek_nonce,
      wrapped_dek: e.wrapped_dek
    })
  };
}
function _t(e) {
  const t = Ck(e.wrap_meta), n = jt(t ? Ca(e.wrap_meta) : e.wrap_meta);
  if (n.record_meta?.kind === "hd-seed") {
    const c = t ? n : Ca(e.wrap_meta);
    Ok(e, c);
  }
  const { dek_nonce: r, wrapped_dek: i, record_meta: o, ...s } = n;
  if (typeof r != "string" || typeof i != "string")
    throw new Error("protected record wrap_meta is missing the wrapped DEK");
  const a = Yk(o);
  return {
    sealed: { ciphertext: e.ciphertext, nonce: e.nonce, dek_nonce: r, wrapped_dek: i },
    vmkWrapMeta: JSON.stringify(s),
    ...a ? { recordMetadata: a } : {}
  };
}
function ug(e) {
  const t = { ...jt(e) };
  return delete t.root_meta, delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, delete t.scheme, Ke(Ha({ domain: Nk, vault: t }));
}
async function Xk(e, t, n) {
  const r = Gr(La), i = Ke(JSON.stringify(t));
  try {
    const o = await Na(e, r, i, ug(n));
    return { v: 1, nonce: ee(r), ciphertext: ee(o) };
  } finally {
    i.fill(0);
  }
}
async function Da(e, t) {
  const n = jt(e).root_meta;
  if (!n) return null;
  if (n.v !== 1 || typeof n.nonce != "string" || typeof n.ciphertext != "string")
    throw new Error("invalid protected root metadata");
  const r = await xc(t, oe(n.nonce), oe(n.ciphertext), ug(e));
  try {
    const i = JSON.parse(zk.decode(r));
    if (typeof i != "object" || i === null) throw new Error("invalid protected root metadata");
    return i;
  } finally {
    r.fill(0);
  }
}
function Jk(e, t) {
  const n = jt(e);
  return JSON.stringify({ ...n, root_meta: t });
}
function fg() {
  return new Jv({
    kem: new cx(),
    kdf: new Qv(),
    aead: new Rv()
  });
}
function ru(e) {
  return oe(typeof e == "string" ? e : e.public_key);
}
async function pg(e) {
  const t = await crypto.subtle.digest("SHA-256", We(e));
  return Z(new Uint8Array(t));
}
async function Qk(e) {
  return pg(ru(e));
}
function eS(e) {
  if (!e.fingerprint)
    throw new Error("protected DEK release requires a pinned avault public key fingerprint");
  return e;
}
async function tS(e) {
  const t = eS(e), n = ru(t);
  if (me(n, Ee, "avault public key"), await pg(n) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  return t;
}
async function nS(e, t, n) {
  const r = fg(), i = ru(t);
  if (me(i, Ee, "avault public key"), typeof t != "string" && t.fingerprint && await Qk(t) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  const o = await r.kem.deserializePublicKey(i), s = typeof e == "string" ? Ke(e) : _e(e, "plaintext");
  try {
    const a = await r.seal(
      { recipientPublicKey: o, info: Ke(og) },
      s,
      wg(n)
    );
    return {
      scheme: Gi,
      enc: ee(new Uint8Array(a.enc)),
      ct: ee(new Uint8Array(a.ct))
    };
  } finally {
    s.fill(0);
  }
}
async function hg() {
  const e = fg(), t = await e.kem.generateKeyPair();
  let n = t.privateKey;
  const r = new Uint8Array(await e.kem.serializePublicKey(t.publicKey));
  me(r, Ee, "standard upgrade public key");
  const i = ee(r), o = Z(new Uint8Array(await crypto.subtle.digest("SHA-256", We(r)))), s = async (a, c) => {
    if (!n)
      throw new Error("standard upgrade keypair has been destroyed");
    if (a.scheme !== Gi)
      throw new Error("unsupported blind-box scheme");
    const d = oe(a.enc), u = oe(a.ct), l = await e.open(
      {
        recipientKey: n,
        enc: We(d),
        info: Ke(og)
      },
      We(u),
      We(wg(c))
    );
    return new Uint8Array(l);
  };
  return {
    publicKeyB64: i,
    publicKeySha256: o,
    async openRaw(a, c, d) {
      const u = await lS(c, d, r);
      return s(a, u);
    },
    async openKeypairRaw(a, c, d, u, l) {
      const f = await fS(
        c,
        d,
        u,
        l,
        r
      );
      return s(a, f);
    },
    async openHdSeedRaw(a, c, d, u) {
      const l = await hS(
        c,
        d,
        u,
        r
      );
      return s(a, l);
    },
    destroy() {
      const a = n?.key;
      a instanceof Uint8Array && a.fill(0), n = null, r.fill(0);
    }
  };
}
function wr(e) {
  if (typeof e != "string" || !Lk.test(e))
    throw new Error("vault secret name must match ^[A-Za-z_][A-Za-z0-9_]*$");
  return e;
}
function Un(e) {
  if (typeof e != "string" || !Hk.test(e))
    throw new Error("vault record name must match ^[A-Za-z_][A-Za-z0-9_]*(\\.[a-z][a-z0-9_]{0,63})?$");
  return e;
}
function Rt(e, t) {
  if (typeof e != "string" || e.trim() === "")
    throw new Error(`${t} is required`);
  return e;
}
function iu(e) {
  const t = typeof e == "string" ? Et(e) : _e(e, "digest");
  return me(t, Ee, "digest"), t;
}
function rS(e) {
  const t = typeof e == "string" ? Et(e) : _e(e, "private key");
  try {
    if (me(t, Ee, "private key"), !fe.utils.isValidSecretKey(t))
      throw new Error("invalid secp256k1 private key");
    return t;
  } catch (n) {
    throw t.fill(0), n;
  }
}
function gr(e, t) {
  return typeof e == "string" ? Et(e) : _e(e, t);
}
function ur(e) {
  const t = gr(e, "operation hash");
  return me(t, Ee, "operation hash"), t;
}
function za(e, t) {
  if (typeof e == "number" && (!Number.isSafeInteger(e) || e < 0))
    throw new Error(`${t} out of bounds`);
  const n = typeof e == "bigint" ? e : BigInt(e);
  if (n < 0n || n > 0xffffffffffffffffn)
    throw new Error(`${t} out of bounds`);
  return n;
}
function yg(e, t) {
  const n = za(e, t), r = new Uint8Array(8);
  return new DataView(r.buffer).setBigUint64(0, n, !1), r;
}
function iS(e) {
  return yg(e, "approval expiry");
}
function dp(e) {
  const t = _e(e.nonce, "approval nonce");
  if (t.length < 16 || t.length > 128)
    throw new Error("approval nonce must be 16..128 bytes");
  return { approvalNonce: t, approvalExpiresAtUnix: za(e.expiresAtUnix, "approval expiry") };
}
function bt(e, t) {
  const n = _e(t);
  if (n.length > 4294967295)
    throw new Error("blind-box AAD field is too large");
  e.push(n.length >>> 24 & 255, n.length >>> 16 & 255, n.length >>> 8 & 255, n.length & 255), e.push(...n);
}
function oS(e) {
  switch (e.purpose) {
    case "seal":
      return sS(e.name);
    case "standard-reveal":
      return {
        purpose: "standard-reveal",
        name: Un(e.name),
        requestId: Rt(e.requestId, "request id"),
        operationHash: ur(e.operationHash)
      };
    case "standard-upgrade-keypair":
      return {
        purpose: "standard-upgrade-keypair",
        name: wr(e.name),
        requestId: Rt(e.requestId, "request id"),
        curve: Dn(e.curve),
        operationHash: ur(e.operationHash)
      };
    case "standard-upgrade-hd-seed":
      return {
        purpose: "standard-upgrade-hd-seed",
        name: wr(e.name),
        requestId: Rt(e.requestId, "request id"),
        operationHash: ur(e.operationHash)
      };
    case "agent-deliver": {
      const t = dp({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-deliver",
        name: Un(e.name),
        grantId: Rt(e.grantId, "grant id"),
        ttlSecs: za(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: ur(e.operationHash)
      };
    }
    case "agent-sign": {
      eu(e.signScheme);
      const t = dp({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-sign",
        name: wr(e.name),
        grantId: Rt(e.grantId, "grant id"),
        signScheme: e.signScheme,
        digest: iu(e.digest),
        ttlSecs: za(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: ur(e.operationHash)
      };
    }
    default:
      throw new Error("unsupported blind-box context purpose");
  }
}
function sS(e) {
  return { purpose: "seal", name: Un(e) };
}
async function aS(e) {
  const t = ur(e.operationHash), n = await cS(e.name, e.ttlSecs);
  if (Z(t) !== Z(n))
    throw new Error("operation hash does not match release operation fields");
}
async function kc(e) {
  const t = [];
  for (const n of e)
    bt(t, typeof n == "string" ? Ke(n) : _e(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new Uint8Array(t)));
}
async function cS(e, t) {
  return kc(["agent-deliver", Un(e), yg(t, "ttl seconds")]);
}
async function dS(e, t, n) {
  const r = typeof n == "string" ? oe(n) : _e(n, "recipient public key");
  return me(r, Ee, "recipient public key"), kc([
    "standard-reveal",
    Rt(e, "request id"),
    Un(t),
    r
  ]);
}
async function lS(e, t, n) {
  const r = Un(t), i = Rt(e, "request id");
  return {
    purpose: "standard-reveal",
    name: r,
    requestId: i,
    operationHash: await dS(
      i,
      r,
      n
    )
  };
}
async function uS(e, t, n, r, i) {
  const o = Dn(n), s = gr(r, "expected public key");
  me(s, o === "ed25519" ? 32 : 33, "expected public key");
  const a = typeof i == "string" ? oe(i) : _e(i, "recipient public key");
  return me(a, Ee, "recipient public key"), kc([
    "standard-upgrade-keypair",
    Rt(e, "request id"),
    wr(t),
    o,
    s,
    a
  ]);
}
async function fS(e, t, n, r, i) {
  const o = wr(t), s = Rt(e, "request id"), a = Dn(n);
  return {
    purpose: "standard-upgrade-keypair",
    name: o,
    requestId: s,
    curve: a,
    operationHash: await uS(
      s,
      o,
      a,
      r,
      i
    )
  };
}
async function pS(e, t, n, r) {
  const i = gr(n.evm, "expected account0 evm public key"), o = gr(n.bitcoin, "expected account0 bitcoin public key"), s = gr(n.solana, "expected account0 solana public key");
  me(i, 33, "expected account0 evm public key"), me(o, 33, "expected account0 bitcoin public key"), me(s, 32, "expected account0 solana public key");
  const a = typeof r == "string" ? oe(r) : _e(r, "recipient public key");
  return me(a, Ee, "recipient public key"), kc([
    "standard-upgrade-hd-seed",
    Rt(e, "request id"),
    wr(t),
    "hd-seed",
    i,
    o,
    s,
    a
  ]);
}
async function hS(e, t, n, r) {
  const i = wr(t), o = Rt(e, "request id");
  return {
    purpose: "standard-upgrade-hd-seed",
    name: i,
    requestId: o,
    operationHash: await pS(
      o,
      i,
      n,
      r
    )
  };
}
function wg(e) {
  const t = oS(e), n = t.purpose === "agent-deliver" || t.purpose === "agent-sign" ? t : null, r = t.purpose === "standard-reveal" || t.purpose === "standard-upgrade-keypair" || t.purpose === "standard-upgrade-hd-seed" ? t : null, i = new Uint8Array(), o = [...Ke(Rk)];
  return bt(o, Ke(t.purpose)), bt(o, Ke(t.name)), bt(o, Ke(Ra)), bt(o, new Uint8Array([mc])), bt(o, n ? Ke(n.grantId) : r ? Ke(r.requestId) : i), bt(o, i), bt(
    o,
    t.purpose === "agent-sign" ? Ke(t.signScheme) : t.purpose === "standard-upgrade-keypair" ? Ke(t.curve) : t.purpose === "standard-upgrade-hd-seed" ? Ke("hd-seed") : i
  ), bt(o, t.purpose === "agent-sign" ? iu(t.digest) : i), bt(o, n ? _e(n.approvalNonce, "approval nonce") : i), bt(o, n ? iS(n.approvalExpiresAtUnix) : i), bt(
    o,
    n ? ur(n.operationHash) : r ? ur(r.operationHash) : i
  ), new Uint8Array(o);
}
async function yS(e, t, n, r, i) {
  if (r.kind !== void 0 && r.kind !== "static")
    throw new Error("protected DEK release requires a static protected record");
  if (Un(r.name) !== Un(i.name))
    throw new Error("protected DEK release context name does not match record name");
  await aS(i);
  const o = await tS(n), s = await lg(e, t, r);
  try {
    return await nS(s, o, i);
  } finally {
    s.fill(0);
  }
}
function wS(e = "secp256k1") {
  if (Dn(e) === "ed25519") {
    const n = dt.utils.randomSecretKey();
    try {
      return { privateKey: n, publicKey: Z(dt.getPublicKey(n)) };
    } catch (r) {
      throw n.fill(0), r;
    }
  }
  const t = fe.utils.randomSecretKey();
  return { privateKey: t, publicKey: Z(fe.getPublicKey(t, !0)) };
}
function lp(e) {
  return Et(e.toString(16).padStart(Ee * 2, "0"));
}
function qo(e, t, n, r = {}) {
  if (eu(n), !r || typeof r != "object" || Array.isArray(r) || Object.keys(r).some((s) => s !== "schnorrAuxRand"))
    throw new Error("unsupported signing option; script trees are not supported");
  const i = rS(e);
  let o;
  try {
    const s = iu(t);
    if (n === bc) {
      const a = fe.sign(s, i, { prehash: !1, lowS: !0, format: "recovered" });
      return {
        scheme: n,
        signature: Z(a.slice(1)),
        recovery_id: a[0] ?? null
      };
    }
    if (n === Ua)
      return {
        scheme: n,
        signature: Z(fe.sign(s, i, { prehash: !1, lowS: !0, format: "der" })),
        recovery_id: null
      };
    if (n === Jl) {
      o = r.schnorrAuxRand !== void 0 ? gr(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Ee)), me(o, Ee, "schnorr aux randomness");
      const a = cr.sign(s, i, o);
      if (!cr.verify(a, s, cr.getPublicKey(i))) throw new Error("signing self-verification failed");
      return { scheme: n, signature: Z(a), recovery_id: null };
    }
    if (n === Vo) {
      const a = fe.getPublicKey(i, !0), c = su(a.slice(1));
      let d = BigInt(`0x${Z(i)}`);
      a[0] === 3 && (d = So - d);
      const u = BigInt(`0x${Z(cr.utils.taggedHash("TapTweak", a.slice(1)))}`);
      if (u >= So) throw new Error("invalid taproot tweak");
      let l = (d + u) % So;
      if (l === 0n) throw new Error("invalid taproot signing key");
      let f = lp(l);
      try {
        c.toBytes(!0)[0] === 3 && (l = So - l, f.fill(0), f = lp(l)), o = r.schnorrAuxRand !== void 0 ? gr(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Ee)), me(o, Ee, "schnorr aux randomness");
        const p = cr.sign(s, f, o);
        if (!cr.verify(p, s, c.toBytes(!0).slice(1))) throw new Error("Taproot signing self-verification failed");
        return { scheme: n, signature: Z(p), recovery_id: null };
      } finally {
        f.fill(0);
      }
    }
    throw new Error("unsupported signing scheme");
  } finally {
    o?.fill(0), i.fill(0);
  }
}
async function gS(e, t, n, r, i, o = {}) {
  if (n.kind !== "keypair" || !n.publicKey)
    throw new Error("protected signing requires a keypair protected record");
  if (eu(i), Dn(n.curve) !== "secp256k1") throw new Error("digest signing requires a secp256k1 protected record");
  const s = await cn(e, t, n);
  try {
    if (Z(fe.getPublicKey(s, !0)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return qo(s, r, i, o);
  } finally {
    s.fill(0);
  }
}
function Ma(e, t) {
  const n = Ll(t), r = gr(e, "Ed25519 seed");
  try {
    me(r, Ee, "Ed25519 seed");
    const i = dt.sign(n, r);
    if (!dt.verify(i, n, dt.getPublicKey(r), { zip215: !1 }))
      throw new Error("Ed25519 signing self-verification failed");
    return { scheme: jo, signature: Z(i), recovery_id: null };
  } finally {
    r.fill(0);
  }
}
function ou(e) {
  if (!/^[0-9a-fA-F]{64}$/.test(e)) throw new Error("expected a 32-byte Ed25519 public key");
  const t = Et(e);
  if (!dt.utils.isValidPublicKey(t, !1)) throw new Error("invalid Ed25519 public key");
  return t;
}
async function mS(e, t, n, r) {
  if (n.kind !== "keypair" || n.curve !== "ed25519" || !n.publicKey)
    throw new Error("exact-message signing requires an Ed25519 keypair protected record");
  const i = Ll(r);
  if (i.length === 0) throw new Error("protected Ed25519 message must not be empty");
  ou(n.publicKey);
  const o = await cn(e, t, n);
  try {
    if (me(o, Ee, "Ed25519 seed"), Z(dt.getPublicKey(o)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return Ma(o, i);
  } finally {
    o.fill(0);
  }
}
function Ka(e) {
  return bg(ou(e));
}
function bS(e) {
  const t = e.rootMetadata?.daemon?.verificationKeys?.find(
    (n) => n.alg === "ed25519" && n.keyId === e.keyId
  );
  if (!t)
    throw new Error("daemon verification key is not pinned");
  return dt.verify(cp(e.signature), Ke(e.message), cp(t.publicKey));
}
function gg(e) {
  const t = Et(e.trim());
  if (t.length === 33 && (t[0] === 2 || t[0] === 3) && fe.utils.isValidPublicKey(t))
    return t;
  if (t.length === 65 && t[0] === 4 && fe.utils.isValidPublicKey(t))
    return fe.Point.fromBytes(t).toBytes(!0);
  throw new Error("expected a valid secp256k1 public key");
}
const vS = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", xS = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", kS = 1, SS = 734539939, So = BigInt("0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141");
function ES(e) {
  return Ul(ce(e));
}
function mg(e) {
  const t = ce(ce(e)).slice(0, 4), n = new Uint8Array(e.length + t.length);
  return n.set(e), n.set(t, e.length), bg(n);
}
function bg(e) {
  let t = BigInt(`0x${Z(e)}`), n = "";
  for (; t > 0n; ) {
    const i = Number(t % 58n);
    t /= 58n, n = vS[i] + n;
  }
  let r = 0;
  for (const i of e) {
    if (i !== 0) break;
    r += 1;
  }
  return "1".repeat(r) + n;
}
function AS(e) {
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
function _S(e) {
  return [...e].map((t) => t.charCodeAt(0) >>> 5).concat([0], [...e].map((t) => t.charCodeAt(0) & 31));
}
function IS(e, t, n) {
  const r = _S(e).concat(t), i = AS(r.concat([0, 0, 0, 0, 0, 0])) ^ n;
  return [0, 1, 2, 3, 4, 5].map((o) => i >>> 5 * (5 - o) & 31);
}
function TS(e, t, n) {
  let r = 0, i = 0;
  const o = [], s = (1 << n) - 1;
  for (const a of e)
    for (r = r << t | a, i += t; i >= n; )
      i -= n, o.push(r >>> i & s);
  return i && o.push(r << n - i & s), o;
}
function jd(e, t, n) {
  const r = t === 0 ? kS : SS, i = [t].concat(TS(n, 8, 5));
  return `${e}1${i.concat(IS(e, i, r)).map((o) => xS[o]).join("")}`;
}
function vg(e) {
  const t = e.toLowerCase(), n = Z(Sa(Ke(t)));
  return [...t].map((r, i) => /[a-f]/.test(r) && Number.parseInt(n[i], 16) >= 8 ? r.toUpperCase() : r).join("");
}
function su(e) {
  const t = BigInt(`0x${Z(cr.utils.taggedHash("TapTweak", e))}`);
  if (t >= So) throw new Error("invalid taproot tweak");
  const n = fe.Point.fromBytes(new Uint8Array([2, ...e])), r = t === 0n ? n : n.add(fe.Point.BASE.multiply(t));
  if (r.equals(fe.Point.ZERO)) throw new Error("invalid taproot output key");
  return r;
}
function xg(e) {
  return su(gg(e).slice(1)).toBytes(!0).slice(1);
}
function mr(e) {
  const t = gg(e), n = fe.Point.fromBytes(t), r = n.toBytes(!1).slice(1), i = Sa(r), o = ES(t), s = new Uint8Array(21);
  s[0] = 0, s.set(o, 1);
  const a = n.toBytes(!1).slice(1, 33), c = su(a);
  return {
    eth: `0x${vg(Z(i.slice(-20)))}`,
    btc_legacy: mg(s),
    btc_segwit: jd("bc", 0, o),
    btc_taproot: jd("bc", 1, c.toBytes(!1).slice(1, 33))
  };
}
const au = {
  windowSeconds: 600,
  strictApprovals: !1,
  parentValueSealAllowed: !0
};
let Vd = { ...au };
function BS(e) {
  return e === 300 || e === 600 || e === 1800 ? e : au.windowSeconds;
}
function PS(e, t) {
  if (e === 300 || e === 600 || e === 1800) return e;
  throw new m("invalid_payload", `${t}.windowSeconds must be 300, 600, or 1800`);
}
function cu(e, t = "policy") {
  if (typeof e != "object" || e === null) throw new m("invalid_payload", `${t} must be an object`);
  const n = e;
  if (typeof n.strictApprovals != "boolean") throw new m("invalid_payload", `${t}.strictApprovals must be a boolean`);
  if (typeof n.parentValueSealAllowed != "boolean")
    throw new m("invalid_payload", `${t}.parentValueSealAllowed must be a boolean`);
  return {
    windowSeconds: PS(n.windowSeconds, t),
    strictApprovals: n.strictApprovals,
    parentValueSealAllowed: n.parentValueSealAllowed
  };
}
function $S(e) {
  if (typeof e != "object" || e === null) return { ...au };
  const t = e;
  return {
    windowSeconds: BS(t.windowSeconds),
    strictApprovals: t.strictApprovals === !0,
    parentValueSealAllowed: t.parentValueSealAllowed !== !1
  };
}
function du(e) {
  return Vd = $S(e), Vd;
}
function Ge() {
  return { ...Vd };
}
const OS = "avibe-vault-lock:v1:", V = {
  vmk: null,
  wrapMeta: null,
  freshSetup: !1,
  scopeId: null
};
let Pn = null, Zi = null, Xr = null, Wo = null, qd = null, Ln = 0;
const Fa = /* @__PURE__ */ new Set();
let Bi = 0, kg = null;
const Wd = /* @__PURE__ */ new Set();
function Sg(e) {
  return Wd.add(e), () => {
    Wd.delete(e);
  };
}
function Eg(e) {
  for (const t of Wd)
    try {
      t(e);
    } catch {
    }
}
function CS(e) {
  kg = e;
}
function up() {
  return V.vmk ? "unlocked" : V.wrapMeta ? "locked" : "needs-setup";
}
function Ag(e) {
  kg?.({
    state: up(),
    ...Pn !== null && up() === "unlocked" ? { expiresAt: Pn } : {},
    reason: e
  });
}
function lu() {
  Xr !== null && (clearTimeout(Xr), Xr = null);
}
function Go() {
  Wo?.close(), Wo = null, qd = null;
}
function _g(e) {
  const t = new TextEncoder().encode(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return btoa(n).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function RS(e) {
  let t = 2166136261;
  for (let n = 0; n < e.length; n += 1)
    t ^= e.charCodeAt(n), t = Math.imul(t, 16777619) >>> 0;
  return t.toString(16).padStart(8, "0");
}
function Ig(e) {
  const t = jt(e);
  return typeof t.vault_user_handle == "string" && t.vault_user_handle.length > 0 ? _g(t.vault_user_handle) : `wrap-${RS(e)}`;
}
function US(e) {
  return _g(e);
}
function uu(e) {
  if (typeof window > "u" || typeof BroadcastChannel > "u" || !e) {
    Go();
    return;
  }
  const t = `${OS}${e}`;
  qd !== t && (Go(), qd = t, Wo = new BroadcastChannel(t), Wo.onmessage = (n) => {
    const r = n.data;
    r?.type === "lock" && r.scopeId === e && Bt({ broadcast: !1, reason: "manual-lock" });
  });
}
function LS() {
  V.scopeId && (uu(V.scopeId), Wo?.postMessage({ type: "lock", scopeId: V.scopeId }));
}
function en() {
  return new Error("vault-operation-aborted");
}
function Tg(e = {}) {
  Ln += 1;
  for (const t of Fa)
    t.abort(en());
  Fa.clear();
  for (const [t, n] of ht)
    e.preserveAutoLockOperations && n.surviveAutoLock || (t.abort(en()), ht.delete(t));
}
function nt(e) {
  const t = { ...jt(e) };
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return t;
}
function on(e, t) {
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
function Er(e, t) {
  return on(nt(e), nt(t));
}
function Hi(e) {
  return Zo(), !V.vmk || !V.wrapMeta ? !1 : Er(V.wrapMeta, e);
}
const ht = /* @__PURE__ */ new Map();
function Bg(e) {
  if (ht.size === 0) return;
  const t = nt(e);
  for (const [n, r] of ht)
    on(r.root, t) || n.abort(en());
}
function so(e, t = {}) {
  Zo();
  const n = nt(e);
  if (V.wrapMeta && !on(nt(V.wrapMeta), n) || (It(e), !V.wrapMeta || !on(nt(V.wrapMeta), n))) throw en();
  for (const d of ht.keys()) d.abort(en());
  ht.clear();
  const r = ++Bi, i = Ln, o = t.surviveAutoLock === !0, s = o ? fp() : Gd(), a = fp(), c = new AbortController();
  return ht.set(c, { root: n, surviveAutoLock: o }), uu(V.scopeId), {
    freshSetup: s,
    signal: c.signal,
    assertCurrent: () => {
      if (Zo(), c.signal.aborted || r !== Bi || !o && i !== Ln || !o && s !== Gd() || !V.wrapMeta || !on(nt(V.wrapMeta), n)) throw en();
    },
    lockIfCurrent: (d = {}) => c.signal.aborted || r !== Bi ? !1 : Pg(i, n, d),
    release: (d = {}) => {
      const u = !d.completed && !c.signal.aborted && r === Bi && a && !V.vmk && V.freshSetup && V.wrapMeta !== null && on(nt(V.wrapMeta), n);
      ht.delete(c), c.abort(en()), u && $g(), !V.vmk && ht.size === 0 && Go();
    }
  };
}
function Pg(e, t, n = {}) {
  return e !== Ln || !V.vmk || !V.wrapMeta || !on(nt(V.wrapMeta), t) ? !1 : (Bt(n), !0);
}
function $g() {
  V.wrapMeta = null, V.freshSetup = !1, V.scopeId = null;
}
function HS(e = {}) {
  V.vmk?.fill(0), V.vmk = null, Pn = null, Zi = null, lu(), e.preserveLockChannel || Go(), V.freshSetup && !e.preserveFreshSetupRoot && $g();
}
function NS() {
  return Pn !== null && Date.now() >= Pn;
}
function Zo() {
  return V.vmk && NS() ? (Bt({ broadcast: !1, reason: "auto-lock" }), !1) : V.vmk !== null;
}
function Og(e) {
  const t = setTimeout(() => {
    Xr !== t || Zi !== e || e.epoch !== Ln || !V.vmk || (Xr = null, Bt({ broadcast: !1, reason: "auto-lock" }));
  }, Math.max(0, e.expiresAt - Date.now()));
  Xr = t;
}
function Cg(e, t = Ge()) {
  if (!V.vmk)
    throw new Error("vault VMK is not loaded");
  const n = t.windowSeconds * 1e3;
  return Pn = Date.now() + n, Zi = { epoch: Ln, expiresAt: Pn, pendingCommits: 0 }, lu(), Og(Zi), Ag(e), Pn;
}
function DS() {
  const e = Zi;
  if (!V.vmk || !e) return () => {
  };
  e.pendingCommits += 1, lu();
  let t = !1;
  return () => {
    if (!t && (t = !0, e.pendingCommits -= 1, !(Zi !== e || e.epoch !== Ln || !V.vmk || e.pendingCommits !== 0 || Xr !== null))) {
      if (e.expiresAt <= Date.now()) {
        Bt({ broadcast: !1, reason: "auto-lock" });
        return;
      }
      Og(e);
    }
  };
}
function zS(e) {
  if (e instanceof m && e.retryable) return !0;
  const t = e instanceof Error ? e.message : String(e);
  return t === "operation-cancelled" || t === "operation-superseded" || t === "passkey-cancelled" || t === "vault-operation-aborted";
}
function MS(e) {
  if (e.signal.aborted || e.epoch !== Ln || !V.vmk)
    throw en();
}
async function ci(e, t = {}) {
  if (!Zo() || !V.vmk || !V.wrapMeta)
    throw new Error("vault-locked");
  const n = V.wrapMeta, r = t.expectedWrapMeta === void 0 ? void 0 : nt(t.expectedWrapMeta);
  if (r !== void 0 && !on(nt(n), r)) throw en();
  const i = new Uint8Array(V.vmk), o = Ln, s = Bi, a = new AbortController();
  Fa.add(a), r !== void 0 && ht.set(a, { root: r, surviveAutoLock: !1 });
  const c = {
    epoch: o,
    signal: a.signal,
    assertCurrent: () => MS(c)
  };
  let d = null;
  try {
    c.assertCurrent();
    const u = await e(i, n, c);
    return c.assertCurrent(), t.renewOnSuccess !== !1 && Cg("renew"), c.assertCurrent(), t.beforeSuccess && (d = DS(), await t.beforeSuccess(), c.assertCurrent(), d(), d = null), u;
  } catch (u) {
    throw zS(u) || (r !== void 0 ? !a.signal.aborted && s === Bi && Pg(o, r, { broadcast: !0, reason: "manual-lock" }) : Bt({ broadcast: !0, reason: "manual-lock" })), u;
  } finally {
    d?.(), Fa.delete(a), ht.delete(a), i.fill(0);
  }
}
function Gd() {
  return V.vmk !== null && V.freshSetup;
}
function fp() {
  return V.freshSetup && V.wrapMeta !== null;
}
function Rg(e) {
  Tg(), Eg({ kind: "commit", wrapMeta: e.wrapMeta }), V.vmk?.fill(0), V.vmk = e.vmk, V.wrapMeta = e.wrapMeta, V.freshSetup = e.freshSetup, V.scopeId = e.scopeId, uu(e.scopeId);
  const t = { state: "unlocked", expiresAt: Cg("unlock", e.policy) };
  if (e.onCommitted) {
    const n = so(e.wrapMeta);
    try {
      e.onCommitted(n);
    } catch (r) {
      throw n.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), n.release(), r;
    }
  }
  return t;
}
function Ug(e, t) {
  e.broadcast && LS();
  const n = e.reason === "auto-lock", r = n && V.freshSetup && [...ht.values()].some((i) => i.surviveAutoLock);
  return Tg({ preserveAutoLockOperations: n }), Eg(t), HS({
    preserveFreshSetupRoot: r,
    preserveLockChannel: n && ht.size > 0
  }), Ag(e.reason ?? "manual-lock"), { state: "locked" };
}
function Bt(e = {}) {
  return Ug(e, { kind: e.reason === "unload" ? "unload" : "lock" });
}
function It(e) {
  Zo();
  const t = e ? dg(e) : void 0;
  if (t && Bg(t), V.vmk)
    return {
      state: "unlocked",
      expiresAt: Pn ?? void 0,
      ...V.freshSetup ? { freshSetup: !0 } : {}
    };
  if (t) {
    const n = V.wrapMeta !== null && on(nt(V.wrapMeta), nt(t));
    V.freshSetup && !n && (V.freshSetup = !1), V.wrapMeta = t, V.scopeId = Ig(t);
  }
  return V.wrapMeta ? { state: "locked" } : { state: "needs-setup" };
}
function fu(e) {
  const t = dg(e), n = Ig(t), r = V.wrapMeta !== null && on(nt(V.wrapMeta), nt(t));
  return Bg(t), V.freshSetup && !r && (V.freshSetup = !1), V.vmk && !r && Ug({ broadcast: !1, reason: "manual-lock" }, { kind: "root-switch", wrapMeta: t }), V.wrapMeta = t, V.scopeId = n, { wrapMeta: t, scopeId: n };
}
function KS() {
  Bt({ broadcast: !1, reason: "unload" }), Go();
}
const Ms = "Avibe Vault", pp = "avibe-vault";
function ti(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function $n(e) {
  const t = new ArrayBuffer(e.byteLength);
  return new Uint8Array(t).set(e), t;
}
function Lg() {
  return $n(crypto.getRandomValues(new Uint8Array(32)));
}
function Hg(e) {
  try {
    return oe(e);
  } catch {
    return null;
  }
}
function Sc(e, t) {
  if (e instanceof ArrayBuffer || ArrayBuffer.isView(e))
    return $n(sg(e));
  if (typeof e == "string") {
    const n = Hg(e);
    return $n(n ?? new TextEncoder().encode(e));
  }
  if (Array.isArray(e))
    return $n(Uint8Array.from(e));
  throw new Error("webauthn bytes are missing");
}
function ed(e) {
  if (typeof e != "object" || e === null || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null)
    throw new Error("invalid webauthn creation options object");
  return e;
}
function FS(e) {
  if (typeof e != "string" || e.length === 0 || e.length > 88 || !/^[A-Za-z0-9+/_-]+={0,2}$/.test(e) || /[+/]/.test(e) && /[-_]/.test(e))
    throw new Error("invalid webauthn user.id encoding");
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = Hg(t);
  if (!n || n.byteLength === 0 || n.byteLength > 64)
    throw new Error("webauthn user.id must be 1-64 bytes");
  const r = ee(n);
  if (t !== r && t !== r.replace(/=+$/, ""))
    throw new Error("invalid webauthn user.id encoding");
  return $n(n);
}
function jS(e) {
  const t = Sc(e);
  if (t.byteLength === 0 || t.byteLength > 64)
    throw new Error("vault user handle must be 1-64 bytes");
  return t;
}
function ja(e) {
  if (Array.isArray(e))
    return e.map((t) => {
      const n = ti(t);
      if (!n || n.type !== "public-key")
        throw new Error("invalid WebAuthn credential descriptor");
      return {
        type: "public-key",
        id: Sc(n.id),
        ...Array.isArray(n.transports) ? { transports: n.transports } : {}
      };
    });
}
function hp(e) {
  return !Array.isArray(e) || e.length === 0 ? [
    { type: "public-key", alg: -7 },
    { type: "public-key", alg: -257 }
  ] : e.map((t) => {
    const n = ti(t);
    if (!n || n.type !== "public-key" || typeof n.alg != "number")
      throw new Error("invalid WebAuthn pubKeyCredParams");
    return { type: "public-key", alg: n.alg };
  });
}
function yp(e) {
  return {
    ...ti(e) ?? {},
    residentKey: "required",
    userVerification: "required"
  };
}
function wp(e) {
  if (e === "none" || e === "indirect" || e === "direct" || e === "enterprise") return e;
}
function VS(e) {
  const t = ti(e) ?? {};
  return { ...t, prf: ti(t.prf) ?? {} };
}
function lt() {
  return window.location.hostname;
}
function qS(e) {
  const t = e.authzCreationOptions === void 0 ? void 0 : ed(e.authzCreationOptions), n = t && Object.prototype.hasOwnProperty.call(t, "webauthn") ? ed(t.webauthn) : t, r = typeof t?.challenge_id == "string" ? t.challenge_id : void 0, i = ti(n?.rp), o = typeof i?.id == "string" ? i.id : void 0;
  if (o && o !== e.rpId)
    throw new Error("webauthn rp_id does not match sandbox host");
  if (!n)
    return {
      options: {
        rp: { name: Ms, id: e.rpId },
        user: {
          id: jS(e.vaultUserHandle),
          name: e.vaultUserHandle || pp,
          displayName: e.displayName || Ms
        },
        challenge: Lg(),
        pubKeyCredParams: hp(void 0),
        authenticatorSelection: yp(void 0),
        extensions: { prf: {} }
      }
    };
  const s = ed(n.user);
  return {
    options: {
      rp: {
        name: typeof i?.name == "string" ? i.name : Ms,
        id: e.rpId
      },
      user: {
        id: FS(s.id),
        name: typeof s.name == "string" ? s.name : e.vaultUserHandle || pp,
        displayName: typeof s.displayName == "string" ? s.displayName : e.displayName || Ms
      },
      challenge: Sc(n.challenge),
      pubKeyCredParams: hp(n.pubKeyCredParams),
      authenticatorSelection: yp(n.authenticatorSelection),
      extensions: VS(n.extensions),
      ...ja(n.excludeCredentials) ? { excludeCredentials: ja(n.excludeCredentials) } : {},
      ...typeof n.timeout == "number" ? { timeout: n.timeout } : {},
      ...wp(n.attestation) ? { attestation: wp(n.attestation) } : {}
    },
    ...r ? { challengeId: r } : {}
  };
}
function WS(e) {
  if (e.length === 0) throw new Error("passkey-not-configured");
  if (e.length > 1) throw new Error("passkey-multiple-not-supported");
  return e[0];
}
function Ng(e, t, n) {
  const r = WS(e), i = {
    challenge: n ? $n(n) : Lg(),
    rpId: t,
    userVerification: "required",
    extensions: Vk(r.prfSalt)
  };
  return r.credentialId && (i.allowCredentials = [
    {
      type: "public-key",
      id: $n(oe(r.credentialId))
    }
  ]), i;
}
function GS(e, t, n) {
  const r = {
    challenge: $n(n),
    rpId: t,
    userVerification: "required"
  }, i = e.filter((o) => o.credentialId).map((o) => ({ type: "public-key", id: $n(oe(o.credentialId)) }));
  return i.length > 0 && (r.allowCredentials = i), r;
}
function ZS(e, t = lt()) {
  const n = ti(e);
  if (!n) throw new Error("webauthn assertion options are missing");
  const r = typeof n.rpId == "string" ? n.rpId : typeof n.rp_id == "string" ? n.rp_id : void 0;
  if (r && r !== t)
    throw new Error("webauthn rpId does not match sandbox host");
  return {
    challenge: Sc(n.challenge),
    rpId: t,
    userVerification: "required",
    ...ja(n.allowCredentials) ? { allowCredentials: ja(n.allowCredentials) } : {},
    ...typeof n.timeout == "number" ? { timeout: n.timeout } : {}
  };
}
function pu(e, t) {
  return {
    publicKey: e,
    ...t ? { signal: t } : {}
  };
}
function Dg(e) {
  return {
    id: e.id,
    rawId: ee(e.rawId),
    type: e.type
  };
}
function YS(e) {
  const t = e.response, n = typeof t.getTransports == "function" ? t.getTransports() : [];
  return {
    ...Dg(e),
    response: {
      clientDataJSON: ee(t.clientDataJSON),
      attestationObject: ee(t.attestationObject),
      transports: n
    }
  };
}
function ao(e) {
  const t = e.response;
  return {
    ...Dg(e),
    response: {
      clientDataJSON: ee(t.clientDataJSON),
      authenticatorData: ee(t.authenticatorData),
      signature: ee(t.signature),
      userHandle: t.userHandle ? ee(t.userHandle) : null
    }
  };
}
function zg(e) {
  const n = e?.getClientExtensionResults()?.prf?.results?.first;
  if (!n) throw new Error("passkey-prf-unavailable");
  const r = sg(n, "passkey PRF output");
  if (r.byteLength === 0) throw new Error("passkey-prf-unavailable");
  return r;
}
async function Yo(e, t, n) {
  const r = await navigator.credentials.get(
    pu(Ng(e, t), n)
  );
  if (!r) throw new Error("passkey-cancelled");
  const i = zg(r), o = ee(r.rawId), s = e.find((a) => a.credentialId === o);
  return { prfOutput: i, prfSalt: s?.prfSalt ?? e[0].prfSalt, credentialId: o };
}
async function Mg(e, t, n, r, i) {
  const o = Ng(e, t, n);
  i !== void 0 && (o.timeout = i);
  const s = await navigator.credentials.get(
    pu(o, r)
  );
  if (!s) throw new Error("passkey-cancelled");
  const a = zg(s), c = ee(s.rawId), d = e.find((u) => u.credentialId === c);
  return {
    prfOutput: a,
    prfSalt: d?.prfSalt ?? e[0].prfSalt,
    credentialId: c,
    assertion: ao(s)
  };
}
async function XS(e, t, n, r) {
  if (!await navigator.credentials.get(
    pu(GS(e, t, n), r)
  )) throw new Error("passkey-cancelled");
}
async function JS(e) {
  const t = await navigator.credentials.get({
    publicKey: ZS(e)
  });
  if (!t) throw new Error("passkey-cancelled");
  return ao(t);
}
const QS = /ancestor|not the same as its|cross-?origin|different origin/i;
function Kg(e) {
  return typeof e?.name == "string" ? e.name : "";
}
function eE(e) {
  return e instanceof Error || typeof e?.message == "string" ? e.message : typeof e == "string" ? e : "";
}
function Fg(e) {
  const t = Kg(e);
  return t === "SecurityError" || t === "NotSupportedError" || QS.test(eE(e));
}
function jg(e) {
  return Kg(e) === "NotAllowedError" && !Fg(e);
}
function hu(e) {
  const { options: t, challengeId: n } = qS(e);
  return navigator.credentials.create({
    publicKey: t
  }).then((i) => {
    if (!i) throw new Error("passkey-cancelled");
    const o = ee(i.rawId), s = YS(i), a = e.authzCreationOptions !== void 0;
    return {
      credentialId: o,
      ...a ? { authzRegistration: n ? { challenge_id: n, credential: s } : s } : {}
    };
  });
}
const Zd = {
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
    "standardReveal.title": "View or copy value",
    "standardReveal.confirm": "Verify with passkey",
    "standardUpgrade.title": "Move to Protected",
    "standardUpgrade.confirm": "Move to Protected",
    "standardUpgrade.fieldCountOne": "1 field",
    "standardUpgrade.fieldCountMany": "{{count}} fields",
    "standardUpgradeKey.kindWallet": "Wallet",
    "standardUpgradeKey.kindSigningKey": "Signing key",
    "standardUpgradeKey.accountCountOne": "1 account",
    "standardUpgradeKey.accountCountMany": "{{count}} accounts",
    "standardUpgradeKey.verifyTitle": "Move to Protected · Verify key",
    "standardUpgradeKey.verifySubtitle": "Not a transaction: tests the new key with one check signature to confirm it works.",
    "standardUpgradeKey.verifyConfirm": "Verify key",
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
    "standardReveal.title": "查看或复制值",
    "standardReveal.confirm": "使用通行密钥验证",
    "standardUpgrade.title": "改为保护档",
    "standardUpgrade.confirm": "改为保护档",
    "standardUpgrade.fieldCountOne": "1 个字段",
    "standardUpgrade.fieldCountMany": "{{count}} 个字段",
    "standardUpgradeKey.kindWallet": "钱包",
    "standardUpgradeKey.kindSigningKey": "签名密钥",
    "standardUpgradeKey.accountCountOne": "1 个账户",
    "standardUpgradeKey.accountCountMany": "{{count}} 个账户",
    "standardUpgradeKey.verifyTitle": "改为保护档 · 试签确认",
    "standardUpgradeKey.verifySubtitle": "这不是一笔交易：只用新密钥试签一次，确认它能用。",
    "standardUpgradeKey.verifyConfirm": "确认试签",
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
let Va = "en";
function tE(e) {
  return e === "zh" ? "zh" : "en";
}
function nE(e) {
  const t = tE(e);
  return t === Va ? !1 : (Va = t, !0);
}
function rE() {
  return Va;
}
function iE(e) {
  return typeof e == "string" && Object.hasOwn(Zd.en, e);
}
function X(e, t = {}) {
  const n = Zd[Va], r = Zd.en;
  return (n[e] ?? r[e] ?? e).replace(/\{\{(\w+)\}\}/g, (o, s) => String(t[s] ?? ""));
}
function oE(e) {
  return JSON.stringify(e ?? {});
}
function gp(e) {
  if (!e) return {};
  try {
    const t = JSON.parse(e);
    return typeof t == "object" && t !== null ? t : {};
  } catch {
    return {};
  }
}
function ke(e, t, n) {
  e.dataset.i18nKey = t, e.dataset.i18nParams = oE(n), e.textContent = X(t, n);
}
function ve(e, t) {
  delete e.dataset.i18nKey, delete e.dataset.i18nParams, e.textContent = t;
}
function sE(e = document) {
  e.querySelectorAll("[data-i18n-key]").forEach((t) => {
    const n = t.dataset.i18nKey;
    n && (t.textContent = X(n, gp(t.dataset.i18nParams)));
  }), e.querySelectorAll("[data-i18n-placeholder-key]").forEach((t) => {
    const n = t.dataset.i18nPlaceholderKey;
    n && (t.placeholder = X(n, gp(t.dataset.i18nPlaceholderParams)));
  });
}
function Vg(e) {
  return {
    title: "policyDowngrade.title",
    subtitle: { text: e.target.name },
    confirmLabel: "policyDowngrade.confirm",
    policyDowngrade: e
  };
}
function tn(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
function mt(e, t, n = "mono") {
  const r = tn("div", "review-field"), i = tn("span", "review-label");
  ke(i, e);
  const o = tn("div", "review-value"), s = tn("span", n === "word" ? "review-word" : "review-mono");
  return typeof t == "string" ? ve(s, t) : ke(s, t.key, t.params), o.append(s), r.append(i, o), r;
}
function Ks(e, t) {
  const n = tn("p", t);
  return ke(n, e), n;
}
function aE(e, t) {
  ve(e, "");
  const { target: n } = t, r = tn("div", "review policy-downgrade-review");
  r.append(n.protection === "standard" ? Ks("policyDowngrade.standardWarning", "review-warning") : Ks("policyDowngrade.protectedNotice", "review-info"));
  const i = tn("div", "review-summary");
  i.append(
    mt("policyDowngrade.setting", { key: "policyDowngrade.settingValue" }, "word"),
    mt("policyDowngrade.key", n.name),
    mt("policyDowngrade.tier", { key: n.protection === "standard" ? "policyDowngrade.standard" : "policyDowngrade.protected" }, "word")
  ), n.account !== null && i.append(
    mt("policyDowngrade.account", n.accountName !== null ? { key: "policyDowngrade.accountNamed", params: { index: n.account, name: n.accountName } } : { key: "policyDowngrade.accountUnnamed", params: { index: n.account } }, "word"),
    mt("policyDowngrade.appliesTo", { key: "policyDowngrade.appliesToValue" }, "word")
  ), r.append(i, Ks("policyDowngrade.onlyPolicy", "confirmation-note"));
  const o = tn("details", "review-details"), s = tn("summary", "review-details-toggle");
  ke(s, "policyDowngrade.details");
  const a = tn("div", "review-details-body"), c = [
    ["eth", "policyDowngrade.eth"],
    ["btc_legacy", "policyDowngrade.btcLegacy"],
    ["btc_segwit", "policyDowngrade.btcSegwit"],
    ["btc_taproot", "policyDowngrade.btcTaproot"],
    ["solana", "policyDowngrade.solana"]
  ];
  a.append(Ks("policyDowngrade.serverFacts", "confirmation-note"));
  for (const [d, u] of c) {
    const l = n.addresses[d];
    l !== null ? a.append(mt(u, l)) : n.signerKind === "hd-seed" && a.append(mt(u, { key: "policyDowngrade.notUsed" }));
  }
  a.append(
    mt("policyDowngrade.recordId", n.secretId),
    mt("policyDowngrade.identity", n.identitySha256),
    mt("policyDowngrade.revision", t.change.revision),
    mt("policyDowngrade.expires", t.expiresAt),
    mt("policyDowngrade.challengeId", t.challengeId)
  ), o.append(s, a), r.append(o), e.append(r);
}
const qg = {
  sol: { symbol: "SOL", baseUnit: "lamports", decimals: 9 },
  eth: { symbol: "ETH", baseUnit: "wei", decimals: 18 },
  btc: { symbol: "BTC", baseUnit: "sats", decimals: 8 }
}, yu = /^(?:0|[1-9][0-9]*)$/;
function Wg(e, t) {
  if (t === 0) return e;
  const n = e.padStart(t + 1, "0"), r = n.slice(-t).replace(/0+$/, "");
  return `${n.slice(0, -t)}${r ? `.${r}` : ""}`;
}
function mp(e, t, n) {
  const { symbol: r, baseUnit: i, decimals: o } = qg[t];
  if (!yu.test(e) || n === "base") return `${e} ${i}`;
  const s = `${Wg(e, o)} ${r}`;
  return n === "symbol" ? s : `${s} (${e} ${i})`;
}
const cE = 253402300799n;
function dE(e) {
  if (!yu.test(e) || e.length > 12 || BigInt(e) > cE) return null;
  const t = new Date(Number(e) * 1e3).toISOString(), n = t.slice(17, 19);
  return `${t.slice(0, 10)} ${t.slice(11, 16)}${n === "00" ? "" : `:${n}`} UTC`;
}
const qa = 8, Wa = 6, bp = 28;
function vp(e, t) {
  if (!t || e.length <= qa + Wa + 2) {
    const r = le("span", "review-mono");
    return ve(r, e), r;
  }
  const n = le("button", "review-mono review-elided");
  return n.type = "button", n.setAttribute("aria-expanded", "false"), n.title = e, ve(n, `${e.slice(0, qa)}…${e.slice(-Wa)}`), n.addEventListener("click", () => {
    n.getAttribute("aria-expanded") !== "true" && (n.setAttribute("aria-expanded", "true"), ve(n, e));
  }), n;
}
function le(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
const lE = "http://www.w3.org/2000/svg";
function Fs(e, t) {
  const n = document.createElementNS(lE, e);
  for (const [r, i] of Object.entries(t)) n.setAttribute(r, i);
  return n;
}
function xp() {
  const e = Fs("svg", {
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
    Fs("path", { d: "M10.3 3.9 2.4 17.5A2 2 0 0 0 4.1 20.5h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" }),
    Fs("path", { d: "M12 9v4.5" }),
    Fs("path", { d: "M12 17h.01" })
  ), e;
}
function uE(e) {
  if (!e.notes?.length) return null;
  const t = le("span", "review-notes");
  for (const n of e.notes) {
    const r = le("span", "review-note");
    typeof n == "string" ? ke(r, n) : ke(r, n.key, { count: n.count }), t.append(r);
  }
  return t;
}
function td(e, t = "review-label") {
  const n = le(e.heading ? "p" : "span", t), r = {
    ...e.index === void 0 ? {} : { index: e.index },
    ...e.name === void 0 ? {} : { name: e.name }
  };
  return ke(n, e.label, Object.keys(r).length > 0 ? r : void 0), n;
}
function fE(e, t) {
  const n = le("button", "review-copy");
  return n.type = "button", ke(n, "review.copy"), n.addEventListener("click", () => {
    const r = () => {
      window.getSelection()?.selectAllChildren(e), ke(n, "review.copySelected");
    };
    let i;
    try {
      i = navigator.clipboard.writeText(t);
    } catch {
      r();
      return;
    }
    i.then(() => ke(n, "review.copied"), r);
  }), n;
}
function js(e, t = !1) {
  if (e.heading) return td(e, "review-subheading");
  const n = le("div", e.raw ? "review-field review-field-raw" : "review-field"), r = uE(e);
  if (e.raw) {
    const c = le("div", "review-raw-head"), d = le("pre", "review-raw");
    return ve(d, e.value), c.append(td(e)), r && c.append(r), c.append(fE(d, e.value)), n.append(c, d), n;
  }
  const i = le("div", "review-value"), o = e.decimals !== void 0 && yu.test(e.value) ? Wg(e.value, e.decimals) : null, s = e.time ? dE(e.value) : null, a = t && e.shownAs ? 0 : e.native ? mp(e.value, e.native, e.unit).length : o !== null || e.time ? bp + 1 : t && e.elide && e.value.length > qa + Wa + 2 ? qa + Wa + 1 : e.value.length;
  if (t && e.to === void 0 && a + (e.secondary?.length ?? 0) <= bp && n.classList.add("review-field-inline"), t && e.shownAs) {
    const c = le("span", "review-word");
    ke(c, e.shownAs), i.append(c);
  } else if (e.native) {
    const c = le("span", "review-mono");
    ve(c, mp(e.value, e.native, e.unit)), i.append(c);
  } else if (o !== null) {
    const c = le("span", "review-mono");
    ve(c, o);
    const d = le("span", "review-exact");
    ke(d, "review.amount.baseUnitsDecimals", { value: e.value, count: e.decimals }), i.append(c, d);
  } else if (e.time) {
    const c = le("span", "review-mono");
    ve(c, s ?? e.value);
    const d = le("span", "review-exact");
    s === null ? ke(d, "review.time.noDate") : ke(d, "review.time.raw", { value: e.value }), i.append(c, d);
  } else
    i.append(vp(e.value, t && e.elide === !0));
  if (e.secondary !== void 0) {
    const c = le("span", "review-mono review-secondary");
    ve(c, e.secondary), i.append(c);
  }
  if (e.to !== void 0) {
    const c = le("span", "review-arrow");
    ve(c, "→"), i.append(c, vp(e.to, t));
  }
  return r && i.append(r), n.append(td(e), i), n;
}
function kp(e, t, n) {
  const r = le("section", "review-group"), i = le("h2", "review-group-title");
  return ke(i, e, t === void 0 ? void 0 : { index: t }), r.append(i, ...n), r;
}
function pE(e, t, n = {}) {
  ve(e, "");
  const r = le("div", "review"), i = le("div", "review-heading"), o = le("p", "review-kind");
  if (ke(o, t.kind), i.append(o), n.session) {
    const u = le("p", "review-session"), l = le("span", "review-session-label");
    ke(l, "context.session");
    const f = le("span", "review-session-value");
    ve(f, n.session), u.append(l, f), i.append(u);
  }
  r.append(i);
  for (const u of t.warnings ?? []) {
    const l = le("p", "review-warning"), f = le("span", "review-warning-text");
    ke(f, u), l.append(xp(), f), r.append(l);
  }
  if (t.undecoded) {
    const u = le("p", "review-notice"), l = le("span", "review-notice-text");
    ke(l, "sign.blindNotice"), u.append(xp(), l), r.append(u);
  }
  const s = le("div", "review-summary");
  s.append(...t.summary.map((u) => js(u, !0)), js(t.signer, !0)), r.append(s);
  const a = le("details", "review-details"), c = le("summary", "review-details-toggle");
  ke(c, "review.details");
  const d = le("div", "review-details-body");
  t.details.forEach((u, l) => {
    const f = u.fields.map((p) => js(p));
    d.append(kp(u.title, u.index, l === 0 ? [js(t.signer), ...f] : f));
  }), n.rows && d.append(kp("review.group.request", void 0, [n.rows])), a.append(c, d), r.append(a), e.append(r);
}
function De(e) {
  throw new Error(`signing review is malformed: ${e}`);
}
function Ga(e, t, n) {
  (typeof e != "object" || e === null || Array.isArray(e)) && De(`${n} must be an object`);
  const r = e;
  for (const i of Object.keys(r)) t.includes(i) || De(`${n}.${i} is not a review field`);
  return r;
}
function Fr(e, t, n) {
  return (!iE(e) || !e.startsWith(`${t}.`)) && De(`${n} must be a ${t} translation key`), e;
}
function Yd(e, t) {
  if (e !== void 0)
    return (typeof e != "number" || !Number.isSafeInteger(e) || e < 0) && De(`${t} must be a non-negative integer`), e;
}
function Eo(e, t) {
  return Array.isArray(e) || De(`${t} must be a list`), e;
}
const hE = 4096, yE = /^[A-Za-z_][A-Za-z0-9_]{0,63} \([a-z][a-z0-9[\]]{0,31}\)$/;
function nd(e, t) {
  const n = Ga(e, ["label", "index", "name", "value", "native", "unit", "decimals", "time", "to", "secondary", "elide", "shownAs", "notes", "raw", "heading"], t), r = Yd(n.index, `${t}.index`);
  n.name !== void 0 && (typeof n.name != "string" || (n.label === "review.field.typedField" ? n.name.length > hE : !yE.test(n.name))) && De(`${t}.name is not a valid field name`), typeof n.value != "string" && De(`${t}.value must be a string`), n.native !== void 0 && !Object.hasOwn(qg, n.native) && De(`${t}.native is not a native currency`), n.unit !== void 0 && (n.native === void 0 || n.unit !== "symbol" && n.unit !== "base") && De(`${t}.unit is not a unit of its currency`), n.decimals !== void 0 && (typeof n.decimals != "number" || !Number.isInteger(n.decimals) || n.decimals < 0 || n.decimals > 255 || n.native !== void 0) && De(`${t}.decimals must be an encoded decimal count`), n.time !== void 0 && (n.time !== "unix-seconds" || n.native !== void 0 || n.decimals !== void 0) && De(`${t}.time is not a time form`), n.to !== void 0 && typeof n.to != "string" && De(`${t}.to must be a string`), n.secondary !== void 0 && typeof n.secondary != "string" && De(`${t}.secondary must be a string`), n.elide !== void 0 && typeof n.elide != "boolean" && De(`${t}.elide must be a boolean`);
  const i = n.shownAs === void 0 ? void 0 : Fr(n.shownAs, "review.value", `${t}.shownAs`);
  n.raw !== void 0 && typeof n.raw != "boolean" && De(`${t}.raw must be a boolean`), n.heading !== void 0 && typeof n.heading != "boolean" && De(`${t}.heading must be a boolean`), n.heading && (n.value !== "" || n.native !== void 0 || n.decimals !== void 0 || n.time !== void 0 || n.notes !== void 0 || n.raw !== void 0 || n.to !== void 0 || n.secondary !== void 0 || n.elide !== void 0 || i !== void 0) && De(`${t} is a heading and cannot carry a value`);
  const o = n.notes === void 0 ? void 0 : Eo(n.notes, `${t}.notes`).map((s, a) => {
    const c = `${t}.notes[${a}]`;
    if (typeof s == "string") return Fr(s, "review.note", c);
    const d = Ga(s, ["key", "count"], c), u = Yd(d.count, `${c}.count`);
    return u === void 0 && De(`${c}.count is required`), { key: Fr(d.key, "review.note", `${c}.key`), count: u };
  });
  return {
    label: Fr(n.label, "review.field", `${t}.label`),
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
function Gg(e) {
  const t = Ga(e, ["kind", "signer", "summary", "undecoded", "warnings", "details"], "review");
  typeof t.undecoded != "boolean" && De("review.undecoded must be a boolean");
  const n = t.warnings === void 0 ? void 0 : Eo(t.warnings, "review.warnings").map((r, i) => Fr(r, "review.warning", `review.warnings[${i}]`));
  return {
    kind: Fr(t.kind, "review.kind", "review.kind"),
    signer: nd(t.signer, "review.signer"),
    summary: Eo(t.summary, "review.summary").map((r, i) => nd(r, `review.summary[${i}]`)),
    undecoded: t.undecoded,
    ...n === void 0 ? {} : { warnings: n },
    details: Eo(t.details, "review.details").map((r, i) => {
      const o = `review.details[${i}]`, s = Ga(r, ["title", "index", "fields"], o), a = Yd(s.index, `${o}.index`);
      return {
        title: Fr(s.title, "review.group", `${o}.title`),
        ...a === void 0 ? {} : { index: a },
        fields: Eo(s.fields, `${o}.fields`).map((c, d) => nd(c, `${o}.fields[${d}]`))
      };
    })
  };
}
function Zg(e, t = {}) {
  return {
    title: "standardReveal.title",
    subtitle: { text: "" },
    confirmLabel: "standardReveal.confirm",
    standardReveal: e,
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function wE(e, t) {
  ve(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  if (r.className = "compact-secret-name", ve(r, t.target.name), n.append(r), t.target.fields.length > 1 || t.target.fields.length === 1 && t.target.fields[0] !== "value") {
    const o = document.createElement("div");
    o.className = "compact-fields";
    for (const s of t.target.fields) {
      const a = document.createElement("span");
      a.className = "compact-field-chip", ve(a, s), o.append(a);
    }
    n.append(o);
  }
  e.append(n);
}
function Yg(e, t = {}) {
  return {
    title: "standardUpgrade.title",
    subtitle: { text: "" },
    confirmLabel: "standardUpgrade.confirm",
    standardUpgrade: e,
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function gE(e, t) {
  ve(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  r.className = "compact-secret-name", ve(r, t.target.name), n.append(r);
  const i = t.target.fields.length, o = document.createElement("div");
  o.className = "compact-fields";
  const s = document.createElement("span");
  s.className = "compact-field-chip", ke(s, i === 1 ? "standardUpgrade.fieldCountOne" : "standardUpgrade.fieldCountMany", { count: i }), o.append(s), n.append(o), e.append(n);
}
function Vt(e) {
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
const mE = 512, Xg = "avibe-vault-signed-context-replay:v2", bE = "avibe-vault-signed-context-replay:v2", vE = "avibe-vault-signed-context-replay:v2", Dt = /* @__PURE__ */ new Map();
let Sp = !1, Ao = null;
function Ot(e) {
  return typeof e == "object" && e !== null;
}
function En(e, t) {
  if (typeof e != "string" || e.length === 0) throw new m("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function yo(e, t) {
  if (e !== void 0) {
    if (typeof e != "string") throw new m("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function rd(e, t) {
  if (e !== void 0) {
    if (!Array.isArray(e) || !e.every((n) => typeof n == "string"))
      throw new m("invalid_payload", `${t} must be a string array`);
    return e;
  }
}
function xE(e, t) {
  if (e !== "static" && e !== "keypair") throw new m("invalid_payload", `${t} must be static or keypair`);
  return e;
}
function kE(e) {
  if (e !== "agent-deliver" && e !== "sign" && e !== "reveal")
    throw new m("invalid_payload", "context purpose is invalid");
  return e;
}
function Xd(e, t) {
  if (typeof e != "number" || !Number.isSafeInteger(e) || e < 0)
    throw new m("invalid_payload", `${t} must be a non-negative integer`);
  return e;
}
function SE(e, t) {
  if (!Array.isArray(e) || e.length < 16 || e.length > 128 || !e.every((n) => Number.isInteger(n) && n >= 0 && n <= 255))
    throw new m("invalid_payload", `${t} must contain 16..128 byte integers`);
  return e;
}
function wu(e, t) {
  if (!Ot(e)) throw new m(t, "agent delivery context.release must be an object");
  return {
    name: En(e.name, "context.release.name"),
    ttlSecs: Xd(e.ttlSecs, "context.release.ttlSecs"),
    approvalNonce: SE(e.approvalNonce, "context.release.approvalNonce"),
    approvalExpiresAtUnix: Xd(e.approvalExpiresAtUnix, "context.release.approvalExpiresAtUnix"),
    operationHash: En(e.operationHash, "context.release.operationHash")
  };
}
function ye(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(ye).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${ye(t[n])}`).join(",")}}`;
}
function gu(e) {
  const t = Ot(e) ? e : null;
  if (!t) throw new m("invalid_payload", "context must be an object");
  if (t.v !== 2) throw new m("invalid_payload", "context version must be 2");
  const n = kE(t.purpose);
  En(t.requestId, "context.requestId"), t.grantId !== void 0 && yo(t.grantId, "context.grantId");
  const r = Ot(t.display) ? t.display : null;
  if (!r) throw new m("invalid_payload", "context.display must be an object");
  if (!Array.isArray(r.secrets) || r.secrets.length === 0)
    throw new m("invalid_payload", "context.display.secrets must be a non-empty array");
  r.secrets.forEach((c, d) => {
    if (!Ot(c)) throw new m("invalid_payload", `context.display.secrets[${d}] must be an object`);
    En(c.name, `context.display.secrets[${d}].name`), xE(c.kind, `context.display.secrets[${d}].kind`);
  }), r.sessionLabel !== void 0 && yo(r.sessionLabel, "context.display.sessionLabel"), r.command !== void 0 && yo(r.command, "context.display.command"), r.egress !== void 0 && yo(r.egress, "context.display.egress");
  const i = r.source;
  if (i !== void 0) {
    if (!Ot(i)) throw new m("invalid_payload", "context.display.source must be an object");
    i.env !== void 0 && rd(i.env, "context.display.source.env"), i.tags !== void 0 && rd(i.tags, "context.display.source.tags"), i.skills !== void 0 && rd(i.skills, "context.display.source.skills");
  }
  r.grantTtlSeconds !== void 0 && Xd(r.grantTtlSeconds, "context.display.grantTtlSeconds");
  const o = Ot(t.signature) ? t.signature : null;
  if (!o) throw new m("invalid_payload", "context.signature must be an object");
  if (o.alg !== "ed25519") throw new m("invalid_payload", "context signature alg must be ed25519");
  En(o.keyId, "context.signature.keyId"), En(o.value, "context.signature.value");
  const s = t.agent;
  if (s !== void 0) {
    if (!Ot(s)) throw new m("invalid_payload", "context.agent must be an object");
    const c = Ot(s.publicKey) ? s.publicKey : null;
    if (!c) throw new m("invalid_payload", "context.agent.publicKey must be an object");
    En(c.public_key, "context.agent.publicKey.public_key"), c.fingerprint !== void 0 && yo(c.fingerprint, "context.agent.publicKey.fingerprint"), En(s.fingerprint, "context.agent.fingerprint");
  }
  const a = t.release;
  if (n === "agent-deliver") {
    const c = wu(a, "invalid_payload");
    if (r.grantTtlSeconds === void 0)
      throw new m("invalid_payload", "agent delivery context must display its release TTL");
    if (r.grantTtlSeconds !== c.ttlSecs)
      throw new m("invalid_payload", "signed release TTL does not match display TTL");
  } else if (a !== void 0 && !Ot(a))
    throw new m("invalid_payload", "context.release must be an object");
  return En(t.expiresAt, "context.expiresAt"), t;
}
function Ec(e) {
  const { signature: t, ...n } = e;
  return ye(n);
}
function mu(e) {
  if (e.context.purpose !== e.expectedPurpose)
    throw new m("invalid_context", `${e.expectedPurpose} context has the wrong purpose`);
  if (!e.context.display.secrets.some(
    (n) => n.name === e.secret.name && n.kind === e.secret.kind
  )) {
    const n = e.secret.kind === "keypair" ? "key" : "secret";
    throw new m("invalid_context", `${e.expectedPurpose} context does not cover the requested ${n}`);
  }
}
function Za(e) {
  if (e.expectedPurpose && e.context.purpose !== e.expectedPurpose)
    throw new m("invalid_context", "signed context purpose does not match operation");
  const t = e.now ?? Date.now(), n = Date.parse(e.context.expiresAt);
  if (!Number.isFinite(n) || n <= t)
    throw new m("context_expired", "signed context is expired", !0);
  if (!bS({
    rootMetadata: e.rootMetadata,
    keyId: e.context.signature.keyId,
    signature: e.context.signature.value,
    message: Ec(e.context)
  })) throw new m("invalid_context_signature", "signed context signature is invalid");
  if (e.context.purpose === "agent-deliver" && wu(e.context.release, "invalid_context").approvalExpiresAtUnix * 1e3 <= t)
    throw new m("context_expired", "signed release approval is expired", !0);
}
function bu(e) {
  for (const [t, n] of Dt)
    n <= e && Dt.delete(t);
}
function EE() {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}
function Yi() {
  return typeof window < "u";
}
function vu() {
  return new m("context_replay_state_unavailable", "signed context replay state is unavailable", !0);
}
function Jg(e) {
  const t = EE();
  if (!t && e && Yi()) throw vu();
  return t;
}
function Qg(e, t) {
  const n = /* @__PURE__ */ new Map();
  if (!Ot(e) || e.version !== 2 || !Array.isArray(e.entries)) return n;
  for (const r of e.entries) {
    if (!Array.isArray(r) || r.length !== 2) continue;
    const [i, o] = r;
    typeof i != "string" || i.length === 0 || typeof o != "number" || !Number.isFinite(o) || o > t && n.set(i, Math.max(n.get(i) ?? 0, o));
  }
  return n;
}
function xu(e = Date.now(), t = !1) {
  bu(e);
  const n = Jg(t);
  if (n)
    try {
      n.setItem(Xg, JSON.stringify({ version: 2, entries: [...Dt] }));
    } catch {
      if (t && Yi()) throw vu();
    }
}
function em(e, t = Date.now(), n = !0) {
  for (const [r, i] of e)
    i > t && Dt.set(r, Math.max(Dt.get(r) ?? 0, i));
  n && xu(t);
}
function ku() {
  if (!(Ao || typeof BroadcastChannel > "u"))
    try {
      Ao = new BroadcastChannel(bE), Ao.addEventListener("message", (e) => {
        const t = Ot(e.data) ? e.data : null;
        !t || t.type !== "signed-context-consumed" || em(Qg({ version: 2, entries: t.entries }, Date.now()));
      });
    } catch {
      Ao = null;
    }
}
function AE(e = Date.now()) {
  Sp || (ku(), tm(e, Yi()), Sp = !0);
}
function tm(e = Date.now(), t = !1) {
  ku();
  const n = Jg(t);
  if (n)
    try {
      em(Qg(JSON.parse(n.getItem(Xg) ?? "null"), e), e, !1), bu(e);
    } catch {
      if (t && Yi()) throw vu();
      xu(e);
    }
}
function _E(e) {
  ku();
  try {
    Ao?.postMessage({ type: "signed-context-consumed", entries: e });
  } catch {
  }
}
function IE() {
  const t = globalThis.navigator?.locks;
  return !t || typeof t != "object" || typeof t.request != "function" ? null : t;
}
async function TE(e) {
  const t = IE();
  if (t) return await t.request(vE, { mode: "exclusive" }, e);
  if (typeof window < "u")
    throw new m("context_replay_lock_unavailable", "signed context replay lock is unavailable", !0);
  return await e();
}
function nm(e, t) {
  AE(t);
  const n = /* @__PURE__ */ new Map();
  for (const r of e) {
    const i = Date.parse(r.expiresAt);
    if (!Number.isFinite(i) || i <= t)
      throw new m("context_expired", "signed context is expired", !0);
    n.set(r.requestId, Math.max(n.get(r.requestId) ?? 0, i));
  }
  bu(t);
  for (const r of n.keys())
    if (Dt.has(r))
      throw new m("context_replayed", "signed context requestId was already used", !0);
  if (Dt.size + n.size > mE)
    throw new m("context_replay_cache_full", "signed context replay cache is full", !0);
  return n;
}
function Xi(e, t = Date.now()) {
  nm(e, t);
}
async function Xo(e, t = Date.now()) {
  const n = [...e];
  await TE(() => {
    tm(t, Yi());
    const r = nm(n, t), i = /* @__PURE__ */ new Map();
    for (const o of r.keys()) i.set(o, Dt.get(o));
    for (const [o, s] of r) Dt.set(o, s);
    try {
      xu(t, Yi());
    } catch (o) {
      for (const [s, a] of i)
        a === void 0 ? Dt.delete(s) : Dt.set(s, a);
      throw o;
    }
    _E([...r]);
  });
}
async function BE(e, t) {
  if (e.purpose !== "agent-deliver") throw new m("invalid_context", "context is not an agent delivery");
  if (!e.grantId) throw new m("invalid_context", "agent delivery context is missing grantId");
  const n = wu(e.release, "invalid_context");
  if (n.name !== t) throw new m("invalid_context", "signed release name does not match release item");
  if (e.display.grantTtlSeconds === void 0 || e.display.grantTtlSeconds !== n.ttlSecs)
    throw new m("invalid_context", "signed release TTL does not match display TTL");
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
function PE(e) {
  if (!e.agent) throw new m("invalid_context", "agent delivery context is missing agent key");
  if (e.agent.publicKey.fingerprint && e.agent.publicKey.fingerprint !== e.agent.fingerprint)
    throw new m("invalid_context", "agent public key fingerprint mismatch");
  return { ...e.agent.publicKey, fingerprint: e.agent.fingerprint };
}
async function $E(e) {
  const t = e.map((n) => Ec(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(ye(t))));
}
function Ep(e) {
  return ye(e.display);
}
function Su(e, t) {
  try {
    const n = Qw(e.context.release?.derivation), r = t.accounts[n.account], i = n.chain === "bitcoin" ? n.address_type : void 0, o = i === "p2pkh" ? r.bitcoin_p2pkh : i === "p2wpkh" ? r.bitcoin_p2wpkh : r[n.chain], s = e.signingContext.kind, a = i === "p2tr" ? e.scheme === "schnorr-secp256k1-bip341-keypath" && s === "bitcoin-taproot-keypath-v1" : e.scheme === "ecdsa-secp256k1-der" && s === (i === "p2pkh" ? "bitcoin-p2pkh-v1" : "bitcoin-p2wpkh-v1");
    if (n.chain === "bitcoin" ? !a : n.chain === "solana" ? e.scheme !== "ed25519" || s !== "solana-transaction-v1" : e.scheme !== "ecdsa-secp256k1-recoverable" || s !== "evm-transaction" && s !== "eip-712-typed-data") throw new Error("protected HD chain/scheme/context mismatch");
    const c = e.context.release?.signingKey;
    if (!c || typeof c != "object" || Array.isArray(c)) throw new Error("missing protected HD signing key binding");
    const d = c;
    if (Object.keys(d).length !== 3 || typeof d.secret_id != "string" || d.secret_id.length === 0 || d.public_key !== o || e.context.release?.publicKey !== o || typeof d.envelope_sha256 != "string" || !/^[0-9a-f]{64}$/.test(d.envelope_sha256) || d.envelope_sha256 !== Xl(e.material.envelope)) throw new Error("protected HD signing identity mismatch");
    return {
      selection: n,
      publicKey: o,
      path: Ko(n.chain, n.account, i),
      ...i && i !== "p2tr" ? { bitcoinReturnKeys: { p2pkh: r.bitcoin_p2pkh, p2wpkh: r.bitcoin_p2wpkh, p2tr: r.bitcoin } } : {}
    };
  } catch {
    throw new m("invalid_sign_binding", "protected HD signing requires the exact signed selection/key/envelope binding");
  }
}
async function Ac(e, t) {
  if (e.context.kind !== "hd-seed") throw new Error("protected HD custody requires HD metadata");
  const n = await cn(e.sealed, e.vmk, e.context);
  let r;
  try {
    return r = tg(n), sp(r, e.identity.selection, (i) => {
      const o = Z(e.identity.selection.chain === "solana" ? dt.getPublicKey(i) : fe.getPublicKey(i, !0));
      if (o !== e.identity.publicKey) throw new m("invalid_sign_binding", "protected HD seed does not match the selected authenticated public key");
      const s = e.identity.selection, a = e.identity.bitcoinReturnKeys;
      if (s.chain === "bitcoin" && s.address_type !== "p2tr") {
        if (!a || a[s.address_type] !== o) throw new m("invalid_sign_binding", "protected HD Bitcoin return identity is missing");
        for (const c of ["p2pkh", "p2wpkh", "p2tr"])
          c !== s.address_type && sp(r, { chain: "bitcoin", account: s.account, address_type: c }, (d) => {
            if (Z(fe.getPublicKey(d, !0)) !== a[c]) throw new m("invalid_sign_binding", "protected HD seed does not match an authenticated Bitcoin sibling point");
          });
      }
      return t(i);
    });
  } finally {
    n.fill(0), r?.fill(0);
  }
}
async function OE(e) {
  return Ac(e, (t) => e.payload.kind === "message" ? Ma(t, e.payload.messageHex) : qo(t, e.payload.digest, e.request.scheme));
}
const Ap = "vault-standard-upgrade-key", CE = `avibe:vault:standard-upgrade-key:v1
`, _p = "vault-standard-upgrade-key-verify", RE = "avibe:vault-standard-upgrade:key-proof:v1\0", jr = 131072, UE = 300 * 1e3, Jd = /^[A-Za-z0-9_-]{1,80}$/, Jo = /^[0-9a-f]{64}$/, LE = /^(02|03)[0-9a-f]{64}$/, HE = /^[0-9a-f]{64}$/, NE = /[\u0000-\u001f\u007f]/, Oo = /^[A-Za-z_][A-Za-z0-9_]*$/, DE = /^hd:([0-9]|1[0-9]):(evm|btc:p2pkh|btc:p2wpkh|btc:p2tr|solana)$/;
let ge = null;
const Ji = /* @__PURE__ */ new Map();
let Ar = 0;
function Br(e) {
  if (!e.controller.signal.aborted) return;
  const t = e.controller.signal.reason;
  throw t instanceof m ? t : new m("authorization_cancelled", "upgrade key session cancelled", !0);
}
function At(e, t = "upgrade key session cancelled") {
  e.controller.signal.aborted || e.controller.abort(new m("authorization_cancelled", t, !0));
  try {
    e.keypair.destroy();
  } finally {
    ge === e && (ge = null), Ji.get(e.id) === e && Ji.delete(e.id);
  }
}
function Eu(e = "upgrade key session cancelled") {
  for (const t of [...Ji.values()])
    At(t, e);
}
Sg((e) => {
  if (e.kind === "commit" || e.kind === "root-switch") {
    let n = !1;
    ge && (ge.unlockingWrapMeta === null || !Er(ge.unlockingWrapMeta, e.wrapMeta)) && (n = !0, At(ge, "vault root changed"));
    for (const r of [...Ji.values()])
      (!r.authorized || !Er(r.authorized.wrapMeta, e.wrapMeta)) && (n = !0, At(r, "vault root changed"));
    n && (Ar += 1);
    return;
  }
  Ar += 1;
  const t = e.kind === "unload" ? "sandbox unloaded" : "vault locked";
  ge && At(ge, t), Eu(t);
});
function Y(e) {
  throw new m("standard_upgrade_context_invalid", e);
}
function qe(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && Y(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && Y(`${n} has missing or unknown fields`), r;
}
function Co(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || NE.test(e)) && Y(`${t} must be a valid nonempty label`), e;
}
function Ut(e, t) {
  return (typeof e != "string" || !Jd.test(e)) && Y(`${t} is not a valid ID`), e;
}
function Lt(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && Y("noncanonical base64");
  const r = oe(e);
  return (r.length < t || r.length > n || ee(r) !== e) && Y("base64 length or padding is invalid"), r;
}
function Qd(e) {
  return ee(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function Ro(e, t) {
  return (typeof e != "string" || !LE.test(e)) && Y(`${t} must be 66 lowercase hex compressed secp256k1`), fe.utils.isValidPublicKey(Fe(e)) || Y(`${t} is not a valid secp256k1 point`), e;
}
function Ya(e, t) {
  return (typeof e != "string" || !HE.test(e)) && Y(`${t} must be 64 lowercase hex ed25519`), dt.utils.isValidPublicKey(Fe(e), !1) || Y(`${t} is not a valid ed25519 point`), e;
}
function rm(e) {
  const t = Co(e, "expiresAt", 32), n = Date.parse(t);
  return (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(t) || !Number.isFinite(n) || new Date(n).toISOString() !== t) && Y("upgrade expiry must be an exact UTC millisecond date"), t;
}
function _n(e, t) {
  const n = t.length;
  e.push(n >>> 24 & 255, n >>> 16 & 255, n >>> 8 & 255, n & 255);
  for (let r = 0; r < n; r += 1) e.push(t[r]);
}
function im(e) {
  const t = new TextEncoder(), n = [];
  return _n(n, t.encode(e.ciphertext)), _n(n, t.encode(e.nonce)), _n(n, t.encode(e.wrap_meta)), Z(ce(new Uint8Array(n)));
}
function zE(e) {
  return e === "local:secp256k1:ecdsa" || e === "local:secp256k1:taproot" || e === "local:ed25519" || e === "hd:0:evm" || e === "hd:0:btc:p2pkh" || e === "hd:0:btc:p2wpkh" || e === "hd:0:btc:p2tr" || e === "hd:0:solana" ? !0 : !!/^hd:([1-9]|1[0-9]):(evm|btc:p2tr|solana)$/.exec(e);
}
function ME(e) {
  if (e.mode === "keypair-secp256k1") {
    const n = mr(Ro(e.expectedPublicKey, "context.expectedPublicKey"));
    return { eth: n.eth, btc_taproot: n.btc_taproot };
  }
  if (e.mode === "keypair-ed25519")
    return { solana: Ka(Ya(e.expectedPublicKey, "context.expectedPublicKey")) };
  (!e.expectedAccounts || e.expectedAccounts.length !== Nn) && Y("context.expectedAccounts must have 20 accounts");
  const t = gc(e.expectedAccounts[0]);
  return { eth: t.eth, btc_taproot: t.btc_taproot, solana: t.solana };
}
function om(e, t) {
  const n = _t(e);
  if (oe(e.nonce).length !== 12)
    throw new m("upgrade_self_verify_failed", "staged envelope nonce must be 12 bytes");
  const i = oe(e.ciphertext);
  if (i.length < 16)
    throw new m("upgrade_self_verify_failed", "staged envelope ciphertext is too short");
  const o = ai(t.name, n.recordMetadata);
  if (t.mode === "keypair-secp256k1") {
    if (o.kind !== "keypair" || o.curve && o.curve !== "secp256k1")
      throw new m("upgrade_self_verify_failed", "staged envelope metadata is not a secp256k1 keypair");
    if (o.publicKey !== t.expectedPublicKey)
      throw new m("upgrade_self_verify_failed", "staged envelope secp256k1 public key mismatch");
    return n;
  }
  if (t.mode === "keypair-ed25519") {
    if (o.kind !== "keypair" || o.curve !== "ed25519")
      throw new m("upgrade_self_verify_failed", "staged envelope metadata is not an ed25519 keypair");
    if (o.publicKey !== t.expectedPublicKey)
      throw new m("upgrade_self_verify_failed", "staged envelope ed25519 public key mismatch");
    return n;
  }
  if (o.kind !== "hd-seed" || !t.expectedAccounts)
    throw new m("upgrade_self_verify_failed", "staged envelope metadata is not an HD wallet");
  if (i.length !== 112)
    throw new m("upgrade_self_verify_failed", "staged seed-only HD ciphertext must be exactly 112 bytes");
  const s = si(n.recordMetadata);
  for (let a = 0; a < Nn; a += 1) {
    const c = s.accounts[a], d = t.expectedAccounts[a];
    if (c.evm !== d.evm || c.bitcoin !== d.bitcoin || c.bitcoin_p2pkh !== d.bitcoin_p2pkh || c.bitcoin_p2wpkh !== d.bitcoin_p2wpkh || c.solana !== d.solana)
      throw new m("upgrade_self_verify_failed", `staged envelope HD metadata disagrees at account ${a}`);
  }
  return n;
}
function id(e) {
  Jd.test(e.verifyChallengeId) || Y("invalid verifyChallengeId for proof message"), Jd.test(e.secretId) || Y("invalid secretId for proof message"), Oo.test(e.name) || Y("invalid secret name for proof message"), Jo.test(e.proofNonceHex) || Y("invalid proofNonce for proof message"), Jo.test(e.actualEnvelopeSha256Hex) || Y("invalid envelope digest for proof message"), zE(e.slot) || Y("invalid slot for proof message");
  const t = new TextEncoder(), n = t.encode(RE), r = Array.from(n);
  return _n(r, t.encode(e.verifyChallengeId)), _n(r, t.encode(e.secretId)), _n(r, t.encode(e.name)), _n(r, Fe(e.proofNonceHex)), _n(r, Fe(e.actualEnvelopeSha256Hex)), _n(r, t.encode(e.slot)), new Uint8Array(r);
}
function KE(e, t) {
  if (e === "keypair-secp256k1") return ["local:secp256k1:ecdsa", "local:secp256k1:taproot"];
  if (e === "keypair-ed25519") return ["local:ed25519"];
  const n = t ?? 1;
  (!Number.isInteger(n) || n < 1 || n > Nn) && Y("enabledAccountCount must be an integer between 1 and 20");
  const r = ["hd:0:evm", "hd:0:btc:p2pkh", "hd:0:btc:p2wpkh", "hd:0:btc:p2tr", "hd:0:solana"];
  if (n > 1) {
    const i = n - 1;
    r.push(`hd:${i}:evm`, `hd:${i}:btc:p2tr`, `hd:${i}:solana`);
  }
  return r;
}
function FE(e) {
  return CE + ye(e);
}
function Au(e) {
  return ce(new TextEncoder().encode(FE(e)));
}
function Ve(e, t = Date.now(), n = 15e4) {
  const r = Date.parse(e) - t;
  if (Number.isFinite(r) || Y("invalid upgrade expiry"), r <= 0) throw new m("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  if (r > n) throw new m("standard_upgrade_context_clock_skew", "check this device's clock and retry", !0);
  return r;
}
function sm(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > jr) && Y("upgrade key context exceeds its size bound"), Vt(e);
    const i = qe(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== Ap) && Y("unsupported upgrade key context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && Y("upgrade origin or RP does not match this sandbox");
    const o = rm(i.expiresAt);
    Lt(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !Jo.test(i.recipientPublicKeySha256)) && Y("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const s = i.target;
    (!s || typeof s != "object" || Array.isArray(s)) && Y("target must be an object");
    const a = s.mode;
    let c;
    if (a === "keypair-secp256k1") {
      const p = qe(s, ["secretId", "name", "mode", "expectedPublicKey", "addresses"], "target"), h = Ut(p.secretId, "target.secretId"), w = Co(p.name, "target.name", 256);
      Oo.test(w) || Y("target.name must be a valid vault secret name");
      const y = Ro(p.expectedPublicKey, "target.expectedPublicKey"), b = mr(y);
      (!b.eth || !b.btc_legacy || !b.btc_segwit || !b.btc_taproot) && Y("derived secp256k1 addresses are incomplete");
      const g = qe(p.addresses, ["eth", "btc_legacy", "btc_segwit", "btc_taproot"], "target.addresses");
      (g.eth !== b.eth || g.btc_legacy !== b.btc_legacy || g.btc_segwit !== b.btc_segwit || g.btc_taproot !== b.btc_taproot) && Y("target.addresses disagree with derived secp256k1 addresses"), c = {
        secretId: h,
        name: w,
        mode: a,
        expectedPublicKey: y,
        addresses: {
          eth: b.eth,
          btc_legacy: b.btc_legacy,
          btc_segwit: b.btc_segwit,
          btc_taproot: b.btc_taproot
        }
      };
    } else if (a === "keypair-ed25519") {
      const p = qe(s, ["secretId", "name", "mode", "expectedPublicKey", "addresses"], "target"), h = Ut(p.secretId, "target.secretId"), w = Co(p.name, "target.name", 256);
      Oo.test(w) || Y("target.name must be a valid vault secret name");
      const y = Ya(p.expectedPublicKey, "target.expectedPublicKey"), b = Ka(y);
      qe(p.addresses, ["solana"], "target.addresses").solana !== b && Y("target.addresses.solana disagrees with derived ed25519 address"), c = { secretId: h, name: w, mode: a, expectedPublicKey: y, addresses: { solana: b } };
    } else if (a === "hd-seed") {
      const p = qe(
        s,
        ["secretId", "name", "mode", "enabledAccountCount", "expectedAccount0", "account0Addresses"],
        "target"
      ), h = Ut(p.secretId, "target.secretId"), w = Co(p.name, "target.name", 256);
      Oo.test(w) || Y("target.name must be a valid vault secret name"), (typeof p.enabledAccountCount != "number" || !Number.isInteger(p.enabledAccountCount) || p.enabledAccountCount < 1 || p.enabledAccountCount > Nn) && Y("target.enabledAccountCount must be an integer 1..20");
      const y = qe(p.expectedAccount0, ["evm", "bitcoin", "solana"], "target.expectedAccount0"), b = Ro(y.evm, "target.expectedAccount0.evm"), g = Ro(y.bitcoin, "target.expectedAccount0.bitcoin"), v = Ya(y.solana, "target.expectedAccount0.solana"), O = mr(b).eth, T = mr(g).btc_taproot;
      (!O || !T) && Y("derived account-0 addresses are incomplete");
      const C = Ka(v), U = qe(p.account0Addresses, ["eth", "btc_taproot", "solana"], "target.account0Addresses");
      (U.eth !== O || U.btc_taproot !== T || U.solana !== C) && Y("target.account0Addresses disagree with derived account-0 addresses"), c = {
        secretId: h,
        name: w,
        mode: a,
        enabledAccountCount: p.enabledAccountCount,
        expectedAccount0: { evm: b, bitcoin: g, solana: v },
        account0Addresses: { eth: O, btc_taproot: T, solana: C }
      };
    } else
      Y("unsupported upgrade key mode");
    (!Array.isArray(i.factors) || i.factors.length === 0) && Y("upgrade factors must be nonempty");
    const d = /* @__PURE__ */ new Set();
    let u = "";
    const l = i.factors.map((p) => {
      const h = qe(p, ["factorId", "credentialId"], "factor"), w = Ut(h.factorId, "factorId");
      Lt(h.credentialId, 1, 1023);
      const y = h.credentialId;
      return (w <= u || d.has(y)) && Y("upgrade factors must have unique credentials and sorted unique IDs"), u = w, d.add(y), { factorId: w, credentialId: y };
    }), f = {
      v: 1,
      purpose: Ap,
      challengeId: Ut(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: c,
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: l
    };
    return new TextEncoder().encode(ye(f)).length > jr && Y("upgrade key context exceeds its UTF-8 size bound"), Ve(f.expiresAt, n), f;
  } catch (r) {
    if (r instanceof m) throw r;
    Y("upgrade key context is not canonical JSON");
  }
}
function jE(e, t, n = Date.now()) {
  const r = qe(e, ["upgradeSessionId", "context", "wrapMeta"], "payload"), i = Ut(r.upgradeSessionId, "upgradeSessionId");
  if (typeof r.wrapMeta != "string" || r.wrapMeta.length === 0)
    throw new m("invalid_payload", "wrapMeta must be a non-empty string");
  const o = sm(r.context, t, n);
  return { upgradeSessionId: i, context: o, wrapMeta: r.wrapMeta };
}
function VE(e) {
  const t = qe(e, ["upgradeSessionId", "requestId", "wrapMeta", "blindBox"], "payload"), n = Ut(t.upgradeSessionId, "upgradeSessionId"), r = Ut(t.requestId, "requestId");
  if (typeof t.wrapMeta != "string" || t.wrapMeta.length === 0)
    throw new m("invalid_payload", "wrapMeta must be a non-empty string");
  const i = qe(t.blindBox, ["scheme", "enc", "ct"], "blindBox");
  if (i.scheme !== Gi)
    throw new m("invalid_payload", "blindBox has unsupported scheme");
  return Lt(i.enc, 32, 32), Lt(i.ct, 16, 1024), {
    upgradeSessionId: n,
    requestId: r,
    wrapMeta: t.wrapMeta,
    blindBox: { scheme: Gi, enc: i.enc, ct: i.ct }
  };
}
function qE(e) {
  if (e == null) return {};
  if (typeof e != "object" || Array.isArray(e))
    throw new m("invalid_payload", "cancel payload must be an object");
  const t = e, n = Object.keys(t);
  if (n.length === 0) return {};
  if (n.length !== 1 || !Object.hasOwn(t, "upgradeSessionId"))
    throw new m("invalid_payload", "cancel payload has unknown fields");
  return { upgradeSessionId: Ut(t.upgradeSessionId, "upgradeSessionId") };
}
function am(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > jr) && Y("verify payload exceeds size bound"), Vt(e);
    const i = qe(e, ["context", "stagedEnvelope"], "payload"), o = qe(i.stagedEnvelope, ["ciphertext", "nonce", "wrap_meta"], "stagedEnvelope");
    (typeof o.ciphertext != "string" || o.ciphertext.length === 0 || typeof o.nonce != "string" || o.nonce.length === 0 || typeof o.wrap_meta != "string" || o.wrap_meta.length === 0) && Y("stagedEnvelope fields must be non-empty strings");
    const s = {
      ciphertext: o.ciphertext,
      nonce: o.nonce,
      wrap_meta: o.wrap_meta
    }, a = i.context;
    (!a || typeof a != "object" || Array.isArray(a)) && Y("context must be an object");
    const c = a.mode;
    c !== "keypair-secp256k1" && c !== "keypair-ed25519" && c !== "hd-seed" && Y("unsupported verify key mode");
    const d = [
      "v",
      "purpose",
      "verifyChallengeId",
      "secretId",
      "name",
      "mode",
      "proofNonce",
      "stagedEnvelopeSha256",
      "expiresAt",
      "rpId",
      "origin",
      "slots"
    ], u = c === "hd-seed" ? ["expectedAccounts", "enabledAccountCount"] : ["expectedPublicKey"], l = qe(a, [...d, ...u], "context");
    (l.v !== 1 || l.purpose !== _p) && Y("unsupported verify context version or purpose"), (l.origin !== t.origin || l.rpId !== t.hostname) && Y("verify origin or RP does not match this sandbox");
    const f = Ut(l.verifyChallengeId, "context.verifyChallengeId"), p = Ut(l.secretId, "context.secretId"), h = Co(l.name, "context.name", 256);
    Oo.test(h) || Y("context.name must be a valid vault secret name"), (typeof l.proofNonce != "string" || !Jo.test(l.proofNonce)) && Y("context.proofNonce must be 64 lowercase hex characters"), (typeof l.stagedEnvelopeSha256 != "string" || !Jo.test(l.stagedEnvelopeSha256)) && Y("context.stagedEnvelopeSha256 must be 64 lowercase hex characters");
    const w = rm(l.expiresAt);
    if (Ve(w, n, 33e4), im(s) !== l.stagedEnvelopeSha256)
      throw new m("upgrade_self_verify_failed", "staged envelope digest does not match context");
    let b, g, v;
    c === "keypair-secp256k1" ? b = Ro(l.expectedPublicKey, "context.expectedPublicKey") : c === "keypair-ed25519" ? b = Ya(l.expectedPublicKey, "context.expectedPublicKey") : ((typeof l.enabledAccountCount != "number" || !Number.isInteger(l.enabledAccountCount) || l.enabledAccountCount < 1 || l.enabledAccountCount > Nn) && Y("context.enabledAccountCount must be an integer 1..20"), v = l.enabledAccountCount, g = si({ kind: "hd-seed", profile: Wi, accounts: l.expectedAccounts }).accounts);
    const O = KE(c, v), T = l.slots;
    (!Array.isArray(T) || T.length !== O.length || !O.every((U, L) => T[L] === U)) && Y("context.slots do not match the closed verification slot allowlist for this key");
    const C = {
      v: 1,
      purpose: _p,
      verifyChallengeId: f,
      secretId: p,
      name: h,
      mode: c,
      proofNonce: l.proofNonce,
      stagedEnvelopeSha256: l.stagedEnvelopeSha256,
      expiresAt: w,
      rpId: l.rpId,
      origin: l.origin,
      slots: [...O],
      ...b !== void 0 ? { expectedPublicKey: b } : {},
      ...g !== void 0 ? { expectedAccounts: g } : {},
      ...v !== void 0 ? { enabledAccountCount: v } : {}
    };
    return om(s, C), {
      context: C,
      stagedEnvelope: s
    };
  } catch (r) {
    if (r instanceof m) throw r;
    Y("verify payload is not canonical JSON");
  }
}
function WE(e) {
  const t = Ve(e.expiresAt), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new m("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  return {
    challenge: new Uint8Array(Au(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({
      type: "public-key",
      id: new Uint8Array(Lt(r.credentialId, 1, 1023)).buffer
    }))
  };
}
function Uo(e, t) {
  try {
    const n = qe(e, ["id", "rawId", "type", "response"], "assertion"), r = Lt(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== Qd(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && Y("assertion does not identify a frozen factor");
    const i = qe(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = Lt(i.clientDataJSON, 1, jr), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== Qd(Au(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && Y("assertion client data does not bind this upgrade key context");
    const a = Lt(i.authenticatorData, 37, jr), c = ce(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((d, u) => d === c[u])) && Y("assertion RP or UP/UV flags are invalid"), Lt(i.signature, 1, jr), i.userHandle !== null && Lt(i.userHandle, 0, jr), Ve(t.expiresAt), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof m && n.code !== "standard_upgrade_context_invalid" ? n : new m("authorization_result_invalid", "invalid standard upgrade key assertion");
  }
}
async function GE(e, t, n) {
  if (t.aborted) throw t.reason;
  if (!n) {
    const a = await navigator.credentials.get({
      publicKey: WE(e),
      signal: t
    });
    if (t.aborted) throw t.reason;
    if (!a) throw new Error("passkey-cancelled");
    return { kind: "assertion", assertion: Uo(ao(a), e) };
  }
  if (!e.factors.some((a) => a.credentialId === n.credentialId))
    throw new m("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
  const r = Ve(e.expiresAt), i = Math.min(12e4, Math.floor(r));
  if (i <= 0) throw new m("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  const o = Lt(n.prfSalt, 16, 128), s = await Mg(
    [{ credentialId: n.credentialId, prfSalt: o }],
    e.rpId,
    Au(e),
    t,
    i
  );
  try {
    if (t.aborted) throw t.reason;
    return {
      kind: "standard-upgrade-unlock",
      assertion: Uo(s.assertion, e),
      prfOutput: ee(s.prfOutput),
      prfSalt: ee(s.prfSalt)
    };
  } finally {
    s.prfOutput.fill(0), o.fill(0);
  }
}
function ZE() {
  const e = crypto.getRandomValues(new Uint8Array(18));
  return `upgk_${Qd(e)}`;
}
function _u() {
  Ar += 1, ge && At(ge, "vault locked"), Eu("vault locked");
}
async function YE(e = Date.now()) {
  const t = ++Ar;
  ge && At(ge, "upgrade key session superseded");
  const n = await hg();
  if (Ar !== t)
    throw n.destroy(), new m("upgrade_session_invalid", "sandbox upgrade key session was invalidated during initialization", !0);
  ge && At(ge, "upgrade key session superseded");
  const r = ZE();
  return ge = {
    id: r,
    keypair: n,
    createdAt: e,
    controller: new AbortController(),
    unlockingWrapMeta: null,
    authorized: null
  }, {
    upgradeSessionId: r,
    recipientPublicKey: n.publicKeyB64,
    recipientPublicKeySha256: n.publicKeySha256
  };
}
function ds(e, t = Date.now()) {
  if (!ge || ge.id !== e)
    throw new m("upgrade_session_invalid", "no active sandbox upgrade key session matches this id");
  if (t - ge.createdAt > UE)
    throw Ar += 1, At(ge, "upgrade key session expired"), new m("upgrade_session_expired", "sandbox upgrade key session expired", !0);
  return ge;
}
function XE(e, t = Date.now()) {
  return ds(e, t).controller.signal;
}
async function JE(e, t, n, r = Date.now()) {
  const i = ds(e, r);
  i.unlockingWrapMeta = t;
  try {
    return await n();
  } finally {
    i.unlockingWrapMeta = null;
  }
}
function Vs(e, t, n = Date.now()) {
  const r = ds(e, n);
  if (r.authorized !== null)
    throw new m("upgrade_session_used", "this sandbox upgrade key session was already authorized");
  if (t.recipientPublicKeySha256 !== r.keypair.publicKeySha256)
    throw new m(
      "upgrade_recipient_key_mismatch",
      "upgrade key context recipientPublicKeySha256 does not match this sandbox session key"
    );
}
function QE(e, t, n, r = Date.now()) {
  const i = ds(e, r);
  if (t.recipientPublicKeySha256 !== i.keypair.publicKeySha256)
    throw new m(
      "upgrade_recipient_key_mismatch",
      "upgrade key context recipientPublicKeySha256 does not match this sandbox session key"
    );
  i.authorized = {
    requestId: t.challengeId,
    secretName: t.target.name,
    target: t.target,
    wrapMeta: n
  };
}
async function eA(e) {
  const t = ds(e.upgradeSessionId, e.now);
  ge = null, Ji.set(t.id, t);
  try {
    Br(t);
    const n = t.authorized;
    if (!n)
      throw new m("upgrade_session_unauthorized", "sandbox upgrade key session has not been authorized");
    if (!Er(e.wrapMeta, n.wrapMeta))
      throw new m("upgrade_root_mismatch", "vault root does not match the authorized upgrade key session");
    if (e.requestId !== n.requestId)
      throw new m("upgrade_request_mismatch", "requestId does not match the authorized upgrade key challenge");
    const r = n.target;
    let i, o;
    try {
      if (r.mode === "keypair-secp256k1") {
        if (i = await t.keypair.openKeypairRaw(
          e.blindBox,
          e.requestId,
          r.name,
          "secp256k1",
          r.expectedPublicKey
        ), Br(t), i.length !== 32 || !fe.utils.isValidSecretKey(i))
          throw new m("upgrade_self_verify_failed", "reboxed secp256k1 key material is invalid");
        const u = Z(fe.getPublicKey(i, !0));
        if (u !== r.expectedPublicKey)
          throw new m("upgrade_self_verify_failed", "reboxed secp256k1 public key mismatch");
        const l = { name: r.name, kind: "keypair", publicKey: u }, f = await Zr(i, e.vmk, l);
        Br(t);
        const p = Yr(f, e.wrapMeta, l);
        return { name: r.name, mode: r.mode, envelope: p };
      }
      if (r.mode === "keypair-ed25519") {
        if (i = await t.keypair.openKeypairRaw(
          e.blindBox,
          e.requestId,
          r.name,
          "ed25519",
          r.expectedPublicKey
        ), Br(t), i.length !== 32)
          throw new m("upgrade_self_verify_failed", "reboxed ed25519 key material has invalid length");
        const u = Z(dt.getPublicKey(i));
        if (u !== r.expectedPublicKey)
          throw new m("upgrade_self_verify_failed", "reboxed ed25519 public key mismatch");
        const l = { name: r.name, kind: "keypair", publicKey: u, curve: "ed25519" }, f = await Zr(i, e.vmk, l);
        Br(t);
        const p = Yr(f, e.wrapMeta, l);
        return { name: r.name, mode: r.mode, envelope: p };
      }
      if (i = await t.keypair.openHdSeedRaw(
        e.blindBox,
        e.requestId,
        r.name,
        r.expectedAccount0
      ), Br(t), i.length !== 64)
        throw new m("upgrade_self_verify_failed", "reboxed HD seed has invalid length");
      const s = Fo(i);
      if (s[0].evm !== r.expectedAccount0.evm || s[0].bitcoin !== r.expectedAccount0.bitcoin || s[0].solana !== r.expectedAccount0.solana)
        throw new m("upgrade_self_verify_failed", "reboxed HD seed account-0 public keys mismatch");
      o = Bk(i);
      const a = {
        name: r.name,
        kind: "hd-seed",
        hd: { kind: "hd-seed", profile: Wi, accounts: s }
      }, c = await Zr(o, e.vmk, a);
      Br(t);
      const d = Yr(c, e.wrapMeta, a);
      return { name: r.name, mode: r.mode, envelope: d };
    } finally {
      i?.fill(0), o?.fill(0);
    }
  } finally {
    At(t, "upgrade key session completed");
  }
}
function cm(e) {
  if (e === void 0) {
    Ar += 1, ge && At(ge, "upgrade key session cancelled"), Eu("upgrade key session cancelled");
    return;
  }
  const t = ge && ge.id === e ? ge : null, n = Ji.get(e) ?? null;
  !t && !n || (Ar += 1, t && At(t, "upgrade key session cancelled"), n && n !== t && At(n, "upgrade key session cancelled"));
}
function tA(e) {
  const t = DE.exec(e);
  t || Y(`invalid HD verification slot: ${e}`);
  const n = Number(t[1]), r = t[2];
  return r === "evm" ? { derivation: { chain: "evm", account: n }, scheme: "ecdsa-secp256k1-recoverable" } : r === "solana" ? { derivation: { chain: "solana", account: n }, scheme: "ed25519" } : r === "btc:p2pkh" ? { derivation: { chain: "bitcoin", account: n, address_type: "p2pkh" }, scheme: "ecdsa-secp256k1-der" } : r === "btc:p2wpkh" ? { derivation: { chain: "bitcoin", account: n, address_type: "p2wpkh" }, scheme: "ecdsa-secp256k1-der" } : { derivation: { chain: "bitcoin", account: n, address_type: "p2tr" }, scheme: "schnorr-secp256k1-bip341-keypath" };
}
async function nA(e) {
  const { context: t, stagedEnvelope: n, vmk: r, activeWrapMeta: i } = e, o = im(n);
  if (o !== t.stagedEnvelopeSha256)
    throw new m("upgrade_self_verify_failed", "staged envelope digest mismatch");
  const s = om(n, t);
  if (!Er(s.vmkWrapMeta, i))
    throw new m("upgrade_root_mismatch", "staged envelope root disagrees with freshly unlocked Passkey root");
  const a = ai(t.name, s.recordMetadata);
  if (t.mode === "keypair-secp256k1") {
    const p = await cn(s.sealed, r, a);
    try {
      if (p.length !== 32 || !fe.utils.isValidSecretKey(p))
        throw new m("upgrade_self_verify_failed", "reopened secp256k1 scalar is invalid");
      if (Z(fe.getPublicKey(p, !0)) !== t.expectedPublicKey)
        throw new m("upgrade_self_verify_failed", "reopened secp256k1 public key disagrees with stored key");
      const w = {};
      for (const y of t.slots) {
        y !== "local:secp256k1:ecdsa" && y !== "local:secp256k1:taproot" && Y(`unsupported secp256k1 verification slot ${y}`);
        const b = id({
          verifyChallengeId: t.verifyChallengeId,
          secretId: t.secretId,
          name: t.name,
          proofNonceHex: t.proofNonce,
          actualEnvelopeSha256Hex: o,
          slot: y
        }), g = Z(ce(b)), v = y === "local:secp256k1:ecdsa" ? "ecdsa-secp256k1-recoverable" : "schnorr-secp256k1-bip341-keypath";
        w[y] = qo(p, g, v);
      }
      return { verifyChallengeId: t.verifyChallengeId, actualEnvelopeSha256: o, signatures: w };
    } finally {
      p.fill(0);
    }
  }
  if (t.mode === "keypair-ed25519") {
    const p = await cn(s.sealed, r, a);
    try {
      if (p.length !== 32)
        throw new m("upgrade_self_verify_failed", "reopened ed25519 seed has invalid length");
      if (Z(dt.getPublicKey(p)) !== t.expectedPublicKey)
        throw new m("upgrade_self_verify_failed", "reopened ed25519 public key disagrees with stored key");
      const w = {};
      for (const y of t.slots) {
        y !== "local:ed25519" && Y(`unsupported ed25519 verification slot ${y}`);
        const b = id({
          verifyChallengeId: t.verifyChallengeId,
          secretId: t.secretId,
          name: t.name,
          proofNonceHex: t.proofNonce,
          actualEnvelopeSha256Hex: o,
          slot: y
        });
        w[y] = Ma(p, Z(b));
      }
      return { verifyChallengeId: t.verifyChallengeId, actualEnvelopeSha256: o, signatures: w };
    } finally {
      p.fill(0);
    }
  }
  const c = t.expectedAccounts;
  if (!c)
    throw new m("upgrade_self_verify_failed", "staged envelope metadata is not an HD wallet");
  const d = si(s.recordMetadata), u = await cn(s.sealed, r, a);
  let l;
  try {
    l = tg(u);
    const p = Fo(l);
    for (let h = 0; h < Nn; h += 1) {
      const w = p[h], y = d.accounts[h], b = c[h];
      if (w.evm !== y.evm || w.bitcoin !== y.bitcoin || w.bitcoin_p2pkh !== y.bitcoin_p2pkh || w.bitcoin_p2wpkh !== y.bitcoin_p2wpkh || w.solana !== y.solana || w.evm !== b.evm || w.bitcoin !== b.bitcoin || w.bitcoin_p2pkh !== b.bitcoin_p2pkh || w.bitcoin_p2wpkh !== b.bitcoin_p2wpkh || w.solana !== b.solana)
        throw new m("upgrade_self_verify_failed", `reopened HD seed disagrees at account ${h}`);
    }
  } finally {
    u.fill(0), l?.fill(0);
  }
  Xl(n);
  const f = {};
  for (const p of t.slots) {
    const { derivation: h, scheme: w } = tA(p), y = d.accounts[h.account], b = h.chain === "bitcoin" ? h.address_type : void 0, g = b === "p2pkh" ? y.bitcoin_p2pkh : b === "p2wpkh" ? y.bitcoin_p2wpkh : y[h.chain], v = {
      selection: h,
      publicKey: g,
      path: Ko(h.chain, h.account, b),
      ...b && b !== "p2tr" ? { bitcoinReturnKeys: { p2pkh: y.bitcoin_p2pkh, p2wpkh: y.bitcoin_p2wpkh, p2tr: y.bitcoin } } : {}
    }, O = id({
      verifyChallengeId: t.verifyChallengeId,
      secretId: t.secretId,
      name: t.name,
      proofNonceHex: t.proofNonce,
      actualEnvelopeSha256Hex: o,
      slot: p
    });
    f[p] = await Ac(
      { sealed: s.sealed, vmk: r, context: a, identity: v },
      (T) => w === "ed25519" ? Ma(T, Z(O)) : qo(T, Z(ce(O)), w)
    );
  }
  return { verifyChallengeId: t.verifyChallengeId, actualEnvelopeSha256: o, signatures: f };
}
function rA(e) {
  const t = e.target;
  return t.mode === "keypair-secp256k1" ? { name: t.name, mode: t.mode, addresses: { eth: t.addresses.eth, btc_taproot: t.addresses.btc_taproot } } : t.mode === "keypair-ed25519" ? { name: t.name, mode: t.mode, addresses: { solana: t.addresses.solana } } : {
    name: t.name,
    mode: t.mode,
    enabledAccountCount: t.enabledAccountCount,
    addresses: {
      eth: t.account0Addresses.eth,
      btc_taproot: t.account0Addresses.btc_taproot,
      solana: t.account0Addresses.solana
    }
  };
}
function iA(e) {
  return {
    name: e.name,
    mode: e.mode,
    ...e.enabledAccountCount !== void 0 ? { enabledAccountCount: e.enabledAccountCount } : {},
    addresses: ME(e)
  };
}
function dm(e, t = {}) {
  return {
    title: "standardUpgrade.title",
    subtitle: { text: "" },
    confirmLabel: "standardUpgrade.confirm",
    standardUpgradeKey: rA(e),
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function lm(e, t = {}) {
  return {
    title: "standardUpgradeKey.verifyTitle",
    subtitle: "standardUpgradeKey.verifySubtitle",
    confirmLabel: "standardUpgradeKey.verifyConfirm",
    standardUpgradeKey: iA(e),
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function od(e, t, n) {
  const r = document.createElement("div");
  r.className = "compact-address-row";
  const i = document.createElement("span");
  i.className = "compact-address-label", ve(i, t);
  const o = document.createElement("span");
  o.className = "compact-address-value", ve(o, n), r.append(i, o), e.append(r);
}
function oA(e, t) {
  ve(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  r.className = "compact-secret-name", ve(r, t.name), n.append(r);
  const i = document.createElement("div");
  i.className = "compact-fields";
  const o = document.createElement("span");
  if (o.className = "compact-field-chip", ke(o, t.mode === "hd-seed" ? "standardUpgradeKey.kindWallet" : "standardUpgradeKey.kindSigningKey"), i.append(o), t.mode === "hd-seed" && t.enabledAccountCount !== void 0) {
    const a = document.createElement("span");
    a.className = "compact-field-chip", ke(
      a,
      t.enabledAccountCount === 1 ? "standardUpgradeKey.accountCountOne" : "standardUpgradeKey.accountCountMany",
      { count: t.enabledAccountCount }
    ), i.append(a);
  }
  n.append(i);
  const s = document.createElement("div");
  s.className = "compact-address-list", t.addresses.eth && od(s, "ETH", t.addresses.eth), t.addresses.btc_taproot && od(s, "BTC", t.addresses.btc_taproot), t.addresses.solana && od(s, "SOL", t.addresses.solana), n.append(s), e.append(n);
}
let Iu = null, Tu = 0;
function sA(e) {
  Iu = e;
}
function nn() {
  return Date.now() < Tu;
}
function aA() {
  Tu = Date.now() + 150, Iu?.("ui.show");
}
function cA() {
  Tu = 0, Iu?.("ui.hide");
}
function dA() {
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
function um(e) {
  e.querySelectorAll(".dynamic").forEach((t) => t.remove());
}
function Te(e) {
  return { text: e };
}
function Me(e, t) {
  return { key: e, params: t };
}
function Q(e, t) {
  if (typeof t == "string") {
    ke(e, t);
    return;
  }
  if ("text" in t) {
    ve(e, t.text);
    return;
  }
  ke(e, t.key, t.params);
}
function ls(e, t, n) {
  const r = dA();
  return document.body.classList.add("interactive"), document.body.classList.remove("confirming"), document.body.classList.remove("compact-confirm"), aA(), r.card.classList.remove("confirm-card"), r.card.classList.remove("compact-card"), Q(r.title, e), Q(r.subtitle, t), n ? Q(r.body, n) : ve(r.body, ""), um(r.card), r;
}
function _c() {
  document.body.classList.remove("interactive"), document.body.classList.remove("confirming"), document.body.classList.remove("compact-confirm");
  const e = document.getElementById("page")?.querySelector(".card");
  e && (e.classList.remove("confirm-card"), e.classList.remove("compact-card"), um(e)), cA();
}
function re(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic"), (e.querySelector(".card-scroll") ?? e).append(t);
}
function Ip(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic");
  const n = e.querySelector(".card-footer");
  if (!n) throw new Error("sandbox confirmation footer is unavailable");
  n.append(t);
}
function lA(e) {
  const t = document.createElement("div");
  if (t.className = "detail-value", e.variant === "chips") {
    t.classList.add("detail-chips");
    for (const r of e.values) {
      const i = document.createElement("span");
      i.className = `detail-chip${e.tone === "warning" ? " detail-chip-warning" : ""}`, Q(i, r), t.append(i);
    }
    return t;
  }
  const n = document.createElement(e.variant === "command" ? "code" : "span");
  return n.className = e.variant === "command" ? "detail-command" : e.variant === "mono" ? "detail-mono" : "detail-text", Q(n, e.value), e.variant === "mono" && (n.title = n.textContent ?? ""), t.append(n), t;
}
function fm(e) {
  const t = document.createElement("div");
  t.className = "confirmation-details";
  for (const n of e.rows) {
    const r = document.createElement("div");
    r.className = "detail-row";
    const i = document.createElement("span");
    i.className = "detail-label", Q(i, n.label), r.append(i, lA(n)), t.append(r);
  }
  return t;
}
function uA(e, t, n) {
  if (ve(e, ""), e.append(fm(t)), n) {
    const r = document.createElement("p");
    r.className = "confirmation-note", Q(r, n), e.append(r);
  }
}
function kt(e) {
  const t = document.createElement("button");
  return t.type = "button", t.className = "action dynamic", Q(t, e), t;
}
function Xa(e = Te("")) {
  const t = document.createElement("p");
  return t.className = "setup-status dynamic", Q(t, e), t;
}
let qs = null;
function pm() {
  return new Error("operation-superseded");
}
function fA(e) {
  const t = e.reason;
  return t instanceof Error ? t : pm();
}
function wt(e) {
  qs?.abort(pm());
  const t = new AbortController();
  return qs = t, Promise.resolve().then(() => e(t.signal)).finally(() => {
    qs === t && (qs = null);
  });
}
function at(e, t, n, r) {
  const i = ls(e.title, e.subtitle, e.review ? void 0 : e.body);
  document.body.classList.add("confirming"), i.card.classList.add("confirm-card"), e.compact && (document.body.classList.add("compact-confirm"), i.card.classList.add("compact-card")), e.standardReveal ? wE(i.body, e.standardReveal) : e.standardUpgrade ? gE(i.body, e.standardUpgrade) : e.standardUpgradeKey ? oA(i.body, e.standardUpgradeKey) : e.policyDowngrade ? aE(i.body, e.policyDowngrade) : e.review ? pE(i.body, e.review, {
    session: e.reviewSession,
    rows: e.details && fm(e.details)
  }) : e.details && uA(i.body, e.details, e.body);
  const o = kt(e.confirmLabel), s = e.hideCancel ? null : kt("common.cancel");
  return s && (s.classList.add("secondary"), Ip(i.card, s)), Ip(i.card, o), o.disabled = !0, new Promise((a, c) => {
    let d = !1, u;
    const l = setTimeout(() => {
      try {
        u = n?.(i.card);
      } catch (y) {
        h(() => c(y));
        return;
      }
      (u?.ready ?? Promise.resolve()).then(
        () => {
          !d && !t.aborted && (o.disabled = !1);
        },
        (y) => h(() => c(y))
      );
    }, 500), f = () => {
      h(() => c(fA(t)));
    }, p = (w) => {
      w.key === "Escape" && h(() => c(new Error("operation-cancelled")));
    }, h = (w) => {
      d || (d = !0, clearTimeout(l), u?.dispose(), t.removeEventListener("abort", f), e.hideCancel && typeof window < "u" && typeof window.removeEventListener == "function" && window.removeEventListener("keydown", p), _c(), w());
    };
    if (t.aborted) {
      f();
      return;
    }
    t.addEventListener("abort", f, { once: !0 }), e.hideCancel && typeof window < "u" && typeof window.addEventListener == "function" && window.addEventListener("keydown", p), o.addEventListener("click", () => {
      if (o.disabled) return;
      o.disabled = !0, s && (s.disabled = !0);
      let w;
      try {
        u?.assertCurrent(), w = r ? r() : Promise.resolve();
      } catch (y) {
        h(() => c(y));
        return;
      }
      w.then(
        () => h(a),
        (y) => h(() => c(y))
      );
    }), s?.addEventListener(
      "click",
      () => {
        h(() => c(new Error("operation-cancelled")));
      },
      { once: !0 }
    );
  });
}
function Ja(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function pA(e) {
  return new Promise((t, n) => {
    const r = () => n(Ja(e));
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function Tp(e) {
  if (e?.aborted) throw Ja(e);
}
async function hm(e) {
  const t = fu(e.wrapMeta), n = ei(t.wrapMeta);
  let r;
  try {
    const i = await Promise.race([
      Yo(n, e.currentRpId, e.abortSignal).then(
        (o) => {
          if (e.abortSignal?.aborted)
            throw o.prfOutput.fill(0), Ja(e.abortSignal);
          return o;
        },
        (o) => {
          throw e.abortSignal?.aborted ? Ja(e.abortSignal) : o;
        }
      ),
      ...e.abortSignal ? [pA(e.abortSignal)] : []
    ]);
    return r = i.prfOutput, await us({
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
async function us(e) {
  const t = fu(e.wrapMeta);
  let n;
  try {
    Tp(e.abortSignal), n = await cg(t.wrapMeta, {
      kind: "passkey",
      prfOutput: e.assertion.prfOutput,
      prfSalt: e.assertion.prfSalt
    }), Tp(e.abortSignal);
    const r = Rg({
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
function hA(e) {
  if (typeof e != "object" || e === null)
    throw new m("invalid_payload", "request payload must be an object");
  return e;
}
function yA(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new m("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function Bp(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new m("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function wA(e) {
  const t = hA(e), n = t.kind === "keypair" ? "keypair" : t.kind === "static" ? "static" : null;
  if (!n) throw new m("invalid_payload", "kind must be static or keypair");
  const r = Bp(t.name, "name");
  if (t.rootMetadata !== void 0) throw new m("invalid_payload", "seal cannot set vault root metadata");
  const i = yA(t.wrapMeta, "wrapMeta");
  if (n === "static") {
    if (t.curve !== void 0) throw new m("invalid_payload", "static seal cannot carry a curve");
    if (t.inputMode !== "parent-value")
      throw new m("invalid_payload", "static seal inputMode must be parent-value");
    return {
      name: r,
      kind: "static",
      inputMode: "parent-value",
      value: Bp(t.value, "value"),
      wrapMeta: i
    };
  }
  if (t.inputMode !== void 0)
    throw new m("invalid_payload", "keypair seal is generate-only and does not accept inputMode");
  if (t.value !== void 0)
    throw new m("invalid_payload", "keypair seal cannot accept parent-provided private key material");
  let o;
  try {
    o = Dn(t.curve);
  } catch {
    throw new m("invalid_payload", "unsupported signing curve");
  }
  return {
    name: r,
    kind: "keypair",
    ...t.curve !== void 0 ? { curve: o } : {},
    wrapMeta: i
  };
}
const gA = "1.2.3";
let Pt = class el extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof el ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof el && n.cause.docsPath || n.docsPath, o = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...i ? [`Docs: https://abitype.dev${i}`] : [],
      ...r ? [`Details: ${r}`] : [],
      `Version: abitype@${gA}`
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
function zn(e, t) {
  return e.exec(t)?.groups;
}
const ym = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, wm = /^u?int(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/, gm = /^\(.+?\).*?$/, Pp = /^tuple(?<array>(\[(\d*)\])*)$/;
function tl(e) {
  let t = e.type;
  if (Pp.test(e.type) && "components" in e) {
    t = "(";
    const n = e.components.length;
    for (let i = 0; i < n; i++) {
      const o = e.components[i];
      t += tl(o), i < n - 1 && (t += ", ");
    }
    const r = zn(Pp, e.type);
    return t += `)${r?.array || ""}`, tl({
      ...e,
      type: t
    });
  }
  return "indexed" in e && e.indexed && (t = `${t} indexed`), e.name ? `${t} ${e.name}` : t;
}
function wo(e) {
  let t = "";
  const n = e.length;
  for (let r = 0; r < n; r++) {
    const i = e[r];
    t += tl(i), r !== n - 1 && (t += ", ");
  }
  return t;
}
function mA(e) {
  return e.type === "function" ? `function ${e.name}(${wo(e.inputs)})${e.stateMutability && e.stateMutability !== "nonpayable" ? ` ${e.stateMutability}` : ""}${e.outputs?.length ? ` returns (${wo(e.outputs)})` : ""}` : e.type === "event" ? `event ${e.name}(${wo(e.inputs)})` : e.type === "error" ? `error ${e.name}(${wo(e.inputs)})` : e.type === "constructor" ? `constructor(${wo(e.inputs)})${e.stateMutability === "payable" ? " payable" : ""}` : e.type === "fallback" ? `fallback() external${e.stateMutability === "payable" ? " payable" : ""}` : "receive() external payable";
}
const mm = /^error (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function bA(e) {
  return mm.test(e);
}
function vA(e) {
  return zn(mm, e);
}
const bm = /^event (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function xA(e) {
  return bm.test(e);
}
function kA(e) {
  return zn(bm, e);
}
const vm = /^function (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)(?: (?<scope>external|public{1}))?(?: (?<stateMutability>pure|view|nonpayable|payable{1}))?(?: returns\s?\((?<returns>.*?)\))?$/;
function SA(e) {
  return vm.test(e);
}
function EA(e) {
  return zn(vm, e);
}
const xm = /^struct (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*) \{(?<properties>.*?)\}$/;
function km(e) {
  return xm.test(e);
}
function AA(e) {
  return zn(xm, e);
}
const Sm = /^constructor\((?<parameters>.*?)\)(?:\s(?<stateMutability>payable{1}))?$/;
function _A(e) {
  return Sm.test(e);
}
function IA(e) {
  return zn(Sm, e);
}
const Em = /^fallback\(\) external(?:\s(?<stateMutability>payable{1}))?$/;
function TA(e) {
  return Em.test(e);
}
function BA(e) {
  return zn(Em, e);
}
const PA = /^receive\(\) external payable$/;
function $A(e) {
  return PA.test(e);
}
const OA = /* @__PURE__ */ new Set(["indexed"]), nl = /* @__PURE__ */ new Set([
  "calldata",
  "memory",
  "storage"
]);
class CA extends Pt {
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
class RA extends Pt {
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
class UA extends Pt {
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
class LA extends Pt {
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
class HA extends Pt {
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
class NA extends Pt {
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
class DA extends Pt {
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
class co extends Pt {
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
class zA extends Pt {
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
class MA extends Pt {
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
class KA extends Pt {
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
class FA extends Pt {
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
function jA(e, t, n) {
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
const sd = /* @__PURE__ */ new Map([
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
function VA(e, t = {}) {
  if (SA(e))
    return qA(e, t);
  if (xA(e))
    return WA(e, t);
  if (bA(e))
    return GA(e, t);
  if (_A(e))
    return ZA(e, t);
  if (TA(e))
    return YA(e);
  if ($A(e))
    return {
      type: "receive",
      stateMutability: "payable"
    };
  throw new zA({ signature: e });
}
function qA(e, t = {}) {
  const n = EA(e);
  if (!n)
    throw new co({ signature: e, type: "function" });
  const r = Ht(n.parameters), i = [], o = r.length;
  for (let a = 0; a < o; a++)
    i.push(ni(r[a], {
      modifiers: nl,
      structs: t,
      type: "function"
    }));
  const s = [];
  if (n.returns) {
    const a = Ht(n.returns), c = a.length;
    for (let d = 0; d < c; d++)
      s.push(ni(a[d], {
        modifiers: nl,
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
function WA(e, t = {}) {
  const n = kA(e);
  if (!n)
    throw new co({ signature: e, type: "event" });
  const r = Ht(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(ni(r[s], {
      modifiers: OA,
      structs: t,
      type: "event"
    }));
  return { name: n.name, type: "event", inputs: i };
}
function GA(e, t = {}) {
  const n = vA(e);
  if (!n)
    throw new co({ signature: e, type: "error" });
  const r = Ht(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(ni(r[s], { structs: t, type: "error" }));
  return { name: n.name, type: "error", inputs: i };
}
function ZA(e, t = {}) {
  const n = IA(e);
  if (!n)
    throw new co({ signature: e, type: "constructor" });
  const r = Ht(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(ni(r[s], { structs: t, type: "constructor" }));
  return {
    type: "constructor",
    stateMutability: n.stateMutability ?? "nonpayable",
    inputs: i
  };
}
function YA(e) {
  const t = BA(e);
  if (!t)
    throw new co({ signature: e, type: "fallback" });
  return {
    type: "fallback",
    stateMutability: t.stateMutability ?? "nonpayable"
  };
}
const XA = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*(?:\spayable)?)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, JA = /^\((?<type>.+?)\)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, QA = /^u?int$/;
function ni(e, t) {
  const n = jA(e, t?.type, t?.structs);
  if (sd.has(n))
    return sd.get(n);
  const r = gm.test(e), i = zn(r ? JA : XA, e);
  if (!i)
    throw new UA({ param: e });
  if (i.name && t_(i.name))
    throw new LA({ param: e, name: i.name });
  const o = i.name ? { name: i.name } : {}, s = i.modifier === "indexed" ? { indexed: !0 } : {}, a = t?.structs ?? {};
  let c, d = {};
  if (r) {
    c = "tuple";
    const l = Ht(i.type), f = [], p = l.length;
    for (let h = 0; h < p; h++)
      f.push(ni(l[h], { structs: a }));
    d = { components: f };
  } else if (i.type in a)
    c = "tuple", d = { components: a[i.type] };
  else if (QA.test(i.type))
    c = `${i.type}256`;
  else if (i.type === "address payable")
    c = "address";
  else if (c = i.type, t?.type !== "struct" && !Am(c))
    throw new RA({ type: c });
  if (i.modifier) {
    if (!t?.modifiers?.has?.(i.modifier))
      throw new HA({
        param: e,
        type: t?.type,
        modifier: i.modifier
      });
    if (nl.has(i.modifier) && !n_(c, !!i.array))
      throw new NA({
        param: e,
        type: t?.type,
        modifier: i.modifier
      });
  }
  const u = {
    type: `${c}${i.array ?? ""}`,
    ...o,
    ...s,
    ...d
  };
  return sd.set(n, u), u;
}
function Ht(e, t = [], n = "", r = 0) {
  const i = e.trim().length;
  for (let o = 0; o < i; o++) {
    const s = e[o], a = e.slice(o + 1);
    switch (s) {
      case ",":
        return r === 0 ? Ht(a, [...t, n.trim()]) : Ht(a, t, `${n}${s}`, r);
      case "(":
        return Ht(a, t, `${n}${s}`, r + 1);
      case ")":
        return Ht(a, t, `${n}${s}`, r - 1);
      default:
        return Ht(a, t, `${n}${s}`, r);
    }
  }
  if (n === "")
    return t;
  if (r !== 0)
    throw new FA({ current: n, depth: r });
  return t.push(n.trim()), t;
}
function Am(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || ym.test(e) || wm.test(e);
}
const e_ = /^(?:after|alias|anonymous|apply|auto|byte|calldata|case|catch|constant|copyof|default|defined|error|event|external|false|final|function|immutable|implements|in|indexed|inline|internal|let|mapping|match|memory|mutable|null|of|override|partial|private|promise|public|pure|reference|relocatable|return|returns|sizeof|static|storage|struct|super|supports|switch|this|true|try|typedef|typeof|var|view|virtual)$/;
function t_(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || e === "tuple" || ym.test(e) || wm.test(e) || e_.test(e);
}
function n_(e, t) {
  return t || e === "bytes" || e === "string" || e === "tuple";
}
function r_(e) {
  const t = {}, n = e.length;
  for (let s = 0; s < n; s++) {
    const a = e[s];
    if (!km(a))
      continue;
    const c = AA(a);
    if (!c)
      throw new co({ signature: a, type: "struct" });
    const d = c.properties.split(";"), u = [], l = d.length;
    for (let f = 0; f < l; f++) {
      const h = d[f].trim();
      if (!h)
        continue;
      const w = ni(h, {
        type: "struct"
      });
      u.push(w);
    }
    if (!u.length)
      throw new MA({ signature: a });
    t[c.name] = u;
  }
  const r = {}, i = Object.entries(t), o = i.length;
  for (let s = 0; s < o; s++) {
    const [a, c] = i[s];
    r[a] = _m(c, t);
  }
  return r;
}
const i_ = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*)(?<array>(?:\[\d*?\])+?)?$/;
function _m(e = [], t = {}, n = /* @__PURE__ */ new Set()) {
  const r = [], i = e.length;
  for (let o = 0; o < i; o++) {
    const s = e[o];
    if (gm.test(s.type))
      r.push(s);
    else {
      const c = zn(i_, s.type);
      if (!c?.type)
        throw new DA({ abiParameter: s });
      const { array: d, type: u } = c;
      if (u in t) {
        if (n.has(u))
          throw new KA({ type: u });
        r.push({
          ...s,
          type: `tuple${d ?? ""}`,
          components: _m(t[u], t, /* @__PURE__ */ new Set([...n, u]))
        });
      } else if (Am(u))
        r.push(s);
      else
        throw new CA({ type: u });
    }
  }
  return r;
}
function o_(e) {
  const t = r_(e), n = [], r = e.length;
  for (let i = 0; i < r; i++) {
    const o = e[i];
    km(o) || n.push(VA(o, t));
  }
  return n;
}
function Im(e, { includeName: t = !1 } = {}) {
  return e ? e.map((n) => s_(n, { includeName: t })).join(t ? ", " : ",") : "";
}
function s_(e, { includeName: t }) {
  return e.type.startsWith("tuple") ? `(${Im(e.components, { includeName: t })})${e.type.slice(5)}` : e.type + (t && e.name ? ` ${e.name}` : "");
}
function fs(e, { strict: t = !0 } = {}) {
  return !e || typeof e != "string" ? !1 : t ? /^0x[0-9a-fA-F]*$/.test(e) : e.startsWith("0x");
}
function Ne(e) {
  return fs(e, { strict: !1 }) ? Math.ceil((e.length - 2) / 2) : e.length;
}
const Tm = "2.54.6";
let ad = {
  getDocsUrl: ({ docsBaseUrl: e, docsPath: t = "", docsSlug: n }) => t ? `${e ?? "https://viem.sh"}${t}${n ? `#${n}` : ""}` : void 0,
  version: `viem@${Tm}`
};
class ne extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof ne ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof ne && n.cause.docsPath || n.docsPath, o = ad.getDocsUrl?.({ ...n, docsPath: i }), s = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...o ? [`Docs: ${o}`] : [],
      ...r ? [`Details: ${r}`] : [],
      ...ad.version ? [`Version: ${ad.version}`] : []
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
    }), this.details = r, this.docsPath = i, this.metaMessages = n.metaMessages, this.name = n.name ?? this.name, this.shortMessage = t, this.version = Tm;
  }
  walk(t) {
    return Bm(this, t);
  }
}
function Bm(e, t) {
  return t?.(e) ? e : e && typeof e == "object" && "cause" in e && e.cause !== void 0 ? Bm(e.cause, t) : t ? null : e;
}
class a_ extends ne {
  constructor({ data: t, params: n, size: r }) {
    super([`Data size of ${r} bytes is too small for given parameters.`].join(`
`), {
      metaMessages: [
        `Params: (${Im(n, { includeName: !0 })})`,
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
class c_ extends ne {
  constructor({ cause: t } = {}) {
    super('Cannot decode zero data ("0x") with ABI parameters.', {
      name: "AbiDecodingZeroDataError",
      cause: t
    });
  }
}
class d_ extends ne {
  constructor({ expectedLength: t, givenLength: n, type: r }) {
    super([
      `ABI encoding array length mismatch for type ${r}.`,
      `Expected length: ${t}`,
      `Given length: ${n}`
    ].join(`
`), { name: "AbiEncodingArrayLengthMismatchError" });
  }
}
class l_ extends ne {
  constructor({ expectedSize: t, value: n }) {
    super(`Size of bytes "${n}" (bytes${Ne(n)}) does not match expected size (bytes${t}).`, { name: "AbiEncodingBytesSizeMismatchError" });
  }
}
class u_ extends ne {
  constructor({ expectedLength: t, givenLength: n }) {
    super([
      "ABI encoding params/values length mismatch.",
      `Expected length (params): ${t}`,
      `Given length (values): ${n}`
    ].join(`
`), { name: "AbiEncodingLengthMismatchError" });
  }
}
class f_ extends ne {
  constructor({ expectedSize: t, givenSize: n }) {
    super(`Expected bytes${t}, got bytes${n}.`, {
      name: "BytesSizeMismatchError"
    });
  }
}
class p_ extends ne {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid encoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiEncodingType" });
  }
}
class h_ extends ne {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid decoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiDecodingType" });
  }
}
class y_ extends ne {
  constructor(t) {
    super([`Value "${t}" is not a valid array.`].join(`
`), {
      name: "InvalidArrayError"
    });
  }
}
class Pm extends ne {
  constructor({ offset: t, position: n, size: r }) {
    super(`Slice ${n === "start" ? "starting" : "ending"} at offset "${t}" is out-of-bounds (size: ${r}).`, { name: "SliceOffsetOutOfBoundsError" });
  }
}
class $m extends ne {
  constructor({ size: t, targetSize: n, type: r }) {
    super(`${r.charAt(0).toUpperCase()}${r.slice(1).toLowerCase()} size (${t}) exceeds padding size (${n}).`, { name: "SizeExceedsPaddingSizeError" });
  }
}
function lo(e, { dir: t, size: n = 32 } = {}) {
  return typeof e == "string" ? br(e, { dir: t, size: n }) : w_(e, { dir: t, size: n });
}
function br(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  const r = e.replace("0x", "");
  if (r.length > n * 2)
    throw new $m({
      size: Math.ceil(r.length / 2),
      targetSize: n,
      type: "hex"
    });
  return `0x${r[t === "right" ? "padEnd" : "padStart"](n * 2, "0")}`;
}
function w_(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  if (e.length > n)
    throw new $m({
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
class Bu extends ne {
  constructor({ max: t, min: n, signed: r, size: i, value: o }) {
    super(`Number "${o}" is not in safe ${i ? `${i * 8}-bit ${r ? "signed" : "unsigned"} ` : ""}integer range ${t ? `(${n} to ${t})` : `(above ${n})`}`, { name: "IntegerOutOfRangeError" });
  }
}
class g_ extends ne {
  constructor(t) {
    super(`Bytes value "${t}" is not a valid boolean. The bytes array must contain a single byte of either a 0 or 1 value.`, {
      name: "InvalidBytesBooleanError"
    });
  }
}
class m_ extends ne {
  constructor({ givenSize: t, maxSize: n }) {
    super(`Size cannot exceed ${n} bytes. Given size: ${t} bytes.`, { name: "SizeOverflowError" });
  }
}
function Qo(e, { dir: t = "left" } = {}) {
  let n = typeof e == "string" ? e.replace("0x", "") : e, r = 0;
  for (let i = 0; i < n.length - 1 && n[t === "left" ? i : n.length - i - 1].toString() === "0"; i++)
    r++;
  return n = t === "left" ? n.slice(r) : n.slice(0, n.length - r), typeof e == "string" ? (n.length === 1 && t === "right" && (n = `${n}0`), `0x${n.length % 2 === 1 ? `0${n}` : n}`) : n;
}
function yn(e, { size: t }) {
  if (Ne(e) > t)
    throw new m_({
      givenSize: Ne(e),
      maxSize: t
    });
}
function Om(e, t = {}) {
  const { signed: n } = t;
  t.size && yn(e, { size: t.size });
  const r = BigInt(e);
  if (!n)
    return r;
  const i = (e.length - 2) / 2, o = (1n << BigInt(i) * 8n - 1n) - 1n;
  return r <= o ? r : r - BigInt(`0x${"f".padStart(i * 2, "f")}`) - 1n;
}
function Pu(e, t = {}) {
  const n = Om(e, t), r = Number(n);
  if (!Number.isSafeInteger(r))
    throw new Bu({
      max: `${Number.MAX_SAFE_INTEGER}`,
      min: `${Number.MIN_SAFE_INTEGER}`,
      signed: t.signed,
      size: t.size,
      value: `${n}n`
    });
  return r;
}
const b_ = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function es(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? te(e, t) : typeof e == "string" ? Rm(e, t) : typeof e == "boolean" ? Cm(e, t) : ut(e, t);
}
function Cm(e, t = {}) {
  const n = `0x${Number(e)}`;
  return typeof t.size == "number" ? (yn(n, { size: t.size }), lo(n, { size: t.size })) : n;
}
function ut(e, t = {}) {
  let n = "";
  for (let i = 0; i < e.length; i++)
    n += b_[e[i]];
  const r = `0x${n}`;
  return typeof t.size == "number" ? (yn(r, { size: t.size }), lo(r, { dir: "right", size: t.size })) : r;
}
function te(e, t = {}) {
  const { signed: n, size: r } = t, i = BigInt(e);
  let o;
  r ? n ? o = (1n << BigInt(r) * 8n - 1n) - 1n : o = 2n ** (BigInt(r) * 8n) - 1n : typeof e == "number" && (o = BigInt(Number.MAX_SAFE_INTEGER));
  const s = typeof o == "bigint" && n ? -o - 1n : 0;
  if (o && i > o || i < s) {
    const c = typeof e == "bigint" ? "n" : "";
    throw new Bu({
      max: o ? `${o}${c}` : void 0,
      min: `${s}${c}`,
      signed: n,
      size: r,
      value: `${e}${c}`
    });
  }
  const a = `0x${(n && i < 0 ? (1n << BigInt(r * 8)) + BigInt(i) : i).toString(16)}`;
  return r ? lo(a, { size: r }) : a;
}
const v_ = /* @__PURE__ */ new TextEncoder();
function Rm(e, t = {}) {
  const n = v_.encode(e);
  return ut(n, t);
}
const x_ = /* @__PURE__ */ new TextEncoder();
function $u(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? S_(e, t) : typeof e == "boolean" ? k_(e, t) : fs(e) ? _r(e, t) : Um(e, t);
}
function k_(e, t = {}) {
  const n = new Uint8Array(1);
  return n[0] = Number(e), typeof t.size == "number" ? (yn(n, { size: t.size }), lo(n, { size: t.size })) : n;
}
const kn = {
  zero: 48,
  nine: 57,
  A: 65,
  F: 70,
  a: 97,
  f: 102
};
function $p(e) {
  if (e >= kn.zero && e <= kn.nine)
    return e - kn.zero;
  if (e >= kn.A && e <= kn.F)
    return e - (kn.A - 10);
  if (e >= kn.a && e <= kn.f)
    return e - (kn.a - 10);
}
function _r(e, t = {}) {
  let n = e;
  t.size && (yn(n, { size: t.size }), n = lo(n, { dir: "right", size: t.size }));
  let r = n.slice(2);
  r.length % 2 && (r = `0${r}`);
  const i = r.length / 2, o = new Uint8Array(i);
  for (let s = 0, a = 0; s < i; s++) {
    const c = $p(r.charCodeAt(a++)), d = $p(r.charCodeAt(a++));
    if (c === void 0 || d === void 0)
      throw new ne(`Invalid byte sequence ("${r[a - 2]}${r[a - 1]}" in "${r}").`);
    o[s] = c * 16 + d;
  }
  return o;
}
function S_(e, t) {
  const n = te(e, t);
  return _r(n);
}
function Um(e, t = {}) {
  const n = x_.encode(e);
  return typeof t.size == "number" ? (yn(n, { size: t.size }), lo(n, { dir: "right", size: t.size })) : n;
}
const Ws = /* @__PURE__ */ BigInt(2 ** 32 - 1), Op = /* @__PURE__ */ BigInt(32);
function E_(e, t = !1) {
  return t ? { h: Number(e & Ws), l: Number(e >> Op & Ws) } : { h: Number(e >> Op & Ws) | 0, l: Number(e & Ws) | 0 };
}
function A_(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = E_(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const __ = (e, t, n) => e << n | t >>> 32 - n, I_ = (e, t, n) => t << n | e >>> 32 - n, T_ = (e, t, n) => t << n - 32 | e >>> 64 - n, B_ = (e, t, n) => e << n - 32 | t >>> 64 - n;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function P_(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Cp(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function ts(e, ...t) {
  if (!P_(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Qa(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function Lm(e, t) {
  ts(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function $_(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function ns(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function cd(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Yt(e, t) {
  return e << 32 - t | e >>> t;
}
const O_ = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function C_(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function R_(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = C_(e[t]);
  return e;
}
const Rp = O_ ? (e) => e : R_;
function U_(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function Ou(e) {
  return typeof e == "string" && (e = U_(e)), ts(e), e;
}
class Hm {
}
function Nm(e) {
  const t = (r) => e().update(Ou(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
const L_ = BigInt(0), go = BigInt(1), H_ = BigInt(2), N_ = BigInt(7), D_ = BigInt(256), z_ = BigInt(113), Dm = [], zm = [], Mm = [];
for (let e = 0, t = go, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], Dm.push(2 * (5 * r + n)), zm.push((e + 1) * (e + 2) / 2 % 64);
  let i = L_;
  for (let o = 0; o < 7; o++)
    t = (t << go ^ (t >> N_) * z_) % D_, t & H_ && (i ^= go << (go << /* @__PURE__ */ BigInt(o)) - go);
  Mm.push(i);
}
const Km = A_(Mm, !0), M_ = Km[0], K_ = Km[1], Up = (e, t, n) => n > 32 ? T_(e, t, n) : __(e, t, n), Lp = (e, t, n) => n > 32 ? B_(e, t, n) : I_(e, t, n);
function F_(e, t = 24) {
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let s = 0; s < 10; s++)
      n[s] = e[s] ^ e[s + 10] ^ e[s + 20] ^ e[s + 30] ^ e[s + 40];
    for (let s = 0; s < 10; s += 2) {
      const a = (s + 8) % 10, c = (s + 2) % 10, d = n[c], u = n[c + 1], l = Up(d, u, 1) ^ n[a], f = Lp(d, u, 1) ^ n[a + 1];
      for (let p = 0; p < 50; p += 10)
        e[s + p] ^= l, e[s + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let s = 0; s < 24; s++) {
      const a = zm[s], c = Up(i, o, a), d = Lp(i, o, a), u = Dm[s];
      i = e[u], o = e[u + 1], e[u] = c, e[u + 1] = d;
    }
    for (let s = 0; s < 50; s += 10) {
      for (let a = 0; a < 10; a++)
        n[a] = e[s + a];
      for (let a = 0; a < 10; a++)
        e[s + a] ^= ~n[(a + 2) % 10] & n[(a + 4) % 10];
    }
    e[0] ^= M_[r], e[1] ^= K_[r];
  }
  ns(n);
}
class Cu extends Hm {
  // NOTE: we accept arguments in bytes instead of bits here.
  constructor(t, n, r, i = !1, o = 24) {
    if (super(), this.pos = 0, this.posOut = 0, this.finished = !1, this.destroyed = !1, this.enableXOF = !1, this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.rounds = o, Cp(r), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = $_(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    Rp(this.state32), F_(this.state32, this.rounds), Rp(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    Qa(this), t = Ou(t), ts(t);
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
    Qa(this, !1), ts(t), this.finish();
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
    return Cp(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (Lm(t, this), this.finished)
      throw new Error("digest() was already called");
    return this.writeInto(t), this.destroy(), t;
  }
  digest() {
    return this.digestInto(new Uint8Array(this.outputLen));
  }
  destroy() {
    this.destroyed = !0, ns(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: s } = this;
    return t || (t = new Cu(n, r, i, s, o)), t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = s, t.destroyed = this.destroyed, t;
  }
}
const j_ = (e, t, n) => Nm(() => new Cu(t, e, n)), V_ = j_(1, 136, 256 / 8);
function sn(e, t) {
  const n = t || "hex", r = V_(fs(e, { strict: !1 }) ? $u(e) : e);
  return n === "bytes" ? r : es(r);
}
const q_ = (e) => sn($u(e));
function W_(e) {
  return q_(e);
}
function G_(e) {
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
    throw new ne("Unable to normalize signature.");
  return i;
}
const Z_ = (e) => {
  const t = typeof e == "string" ? e : mA(e);
  return G_(t);
};
function Y_(e) {
  return W_(Z_(e));
}
class di extends ne {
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
class Fm extends Map {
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
const dd = /* @__PURE__ */ new Fm(8192);
function jm(e, t) {
  if (dd.has(`${e}.${t}`))
    return dd.get(`${e}.${t}`);
  const n = e.substring(2).toLowerCase(), r = sn(Um(n), "bytes"), i = n.split("");
  for (let s = 0; s < 40; s += 2)
    r[s >> 1] >> 4 >= 8 && i[s] && (i[s] = i[s].toUpperCase()), (r[s >> 1] & 15) >= 8 && i[s + 1] && (i[s + 1] = i[s + 1].toUpperCase());
  const o = `0x${i.join("")}`;
  return dd.set(`${e}.${t}`, o), o;
}
const X_ = /^0x[a-fA-F0-9]{40}$/, ld = /* @__PURE__ */ new Fm(8192);
function li(e, t) {
  const { strict: n = !0 } = t ?? {}, r = `${e}.${n}`;
  if (ld.has(r))
    return ld.get(r);
  const i = X_.test(e) ? e.toLowerCase() === e ? !0 : n ? jm(e) === e : !0 : !1;
  return ld.set(r, i), i;
}
function J_(e) {
  return typeof e[0] == "string" ? Kt(e) : Q_(e);
}
function Q_(e) {
  let t = 0;
  for (const i of e)
    t += i.length;
  const n = new Uint8Array(t);
  let r = 0;
  for (const i of e)
    n.set(i, r), r += i.length;
  return n;
}
function Kt(e) {
  return `0x${e.reduce((t, n) => t + n.replace("0x", ""), "")}`;
}
function Ru(e, t, n, { strict: r } = {}) {
  return fs(e, { strict: !1 }) ? Gm(e, t, n, {
    strict: r
  }) : Wm(e, t, n, {
    strict: r
  });
}
function Vm(e, t) {
  if (typeof t == "number" && t > 0 && t > Ne(e) - 1)
    throw new Pm({
      offset: t,
      position: "start",
      size: Ne(e)
    });
}
function qm(e, t, n) {
  if (typeof t == "number" && typeof n == "number" && Ne(e) !== n - t)
    throw new Pm({
      offset: n,
      position: "end",
      size: Ne(e)
    });
}
function Wm(e, t, n, { strict: r } = {}) {
  Vm(e, t);
  const i = e.slice(t, n);
  return r && qm(i, t, n), i;
}
function Gm(e, t, n, { strict: r } = {}) {
  Vm(e, t);
  const i = `0x${e.replace("0x", "").slice((t ?? 0) * 2, (n ?? e.length) * 2)}`;
  return r && qm(i, t, n), i;
}
const eI = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, Zm = /^(u?int)(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/;
function Uu(e, t) {
  if (e.length !== t.length)
    throw new u_({
      expectedLength: e.length,
      givenLength: t.length
    });
  const n = tI({
    params: e,
    values: t
  });
  return Hu(n);
}
function tI({ params: e, values: t }) {
  const n = [];
  for (let r = 0; r < e.length; r++)
    n.push(Lu({ param: e[r], value: t[r] }));
  return n;
}
function Lu({ param: e, value: t }) {
  const n = Ic(e.type);
  if (n) {
    const [r, i] = n;
    return rI(t, { length: r, param: { ...e, type: i } });
  }
  if (e.type === "tuple")
    return cI(t, {
      param: e
    });
  if (e.type === "address")
    return nI(t);
  if (e.type === "bool")
    return oI(t);
  if (e.type.startsWith("uint") || e.type.startsWith("int")) {
    const r = e.type.startsWith("int"), [, , i = "256"] = Zm.exec(e.type) ?? [];
    return sI(t, {
      signed: r,
      size: Number(i)
    });
  }
  if (e.type.startsWith("bytes"))
    return iI(t, { param: e });
  if (e.type === "string")
    return aI(t);
  throw new p_(e.type, {
    docsPath: "/docs/contract/encodeAbiParameters"
  });
}
function Hu(e) {
  let t = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: s, encoded: a } = e[o];
    s ? t += 32 : t += Ne(a);
  }
  const n = [], r = [];
  let i = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: s, encoded: a } = e[o];
    s ? (n.push(te(t + i, { size: 32 })), r.push(a), i += Ne(a)) : n.push(a);
  }
  return Kt([...n, ...r]);
}
function nI(e) {
  if (!li(e))
    throw new di({ address: e });
  return { dynamic: !1, encoded: br(e.toLowerCase()) };
}
function rI(e, { length: t, param: n }) {
  const r = t === null;
  if (!Array.isArray(e))
    throw new y_(e);
  if (!r && e.length !== t)
    throw new d_({
      expectedLength: t,
      givenLength: e.length,
      type: `${n.type}[${t}]`
    });
  let i = e.length === 0 && rl(n);
  const o = [];
  for (let s = 0; s < e.length; s++) {
    const a = Lu({ param: n, value: e[s] });
    a.dynamic && (i = !0), o.push(a);
  }
  if (r || i) {
    const s = Hu(o);
    if (r) {
      const a = te(o.length, { size: 32 });
      return {
        dynamic: !0,
        encoded: Kt([a, s])
      };
    }
    if (i)
      return { dynamic: !0, encoded: s };
  }
  return {
    dynamic: !1,
    encoded: Kt(o.map(({ encoded: s }) => s))
  };
}
function iI(e, { param: t }) {
  const [, n] = t.type.split("bytes"), r = Ne(e);
  if (!n) {
    let i = e;
    return r % 32 !== 0 && (i = br(i, {
      dir: "right",
      size: Math.ceil((e.length - 2) / 2 / 32) * 32
    })), {
      dynamic: !0,
      encoded: Kt([
        br(te(r, { size: 32 })),
        i
      ])
    };
  }
  if (r !== Number.parseInt(n, 10))
    throw new l_({
      expectedSize: Number.parseInt(n, 10),
      value: e
    });
  return { dynamic: !1, encoded: br(e, { dir: "right" }) };
}
function oI(e) {
  if (typeof e != "boolean")
    throw new ne(`Invalid boolean value: "${e}" (type: ${typeof e}). Expected: \`true\` or \`false\`.`);
  return { dynamic: !1, encoded: br(Cm(e)) };
}
function sI(e, { signed: t, size: n = 256 }) {
  if (typeof n == "number") {
    const r = 2n ** (BigInt(n) - (t ? 1n : 0n)) - 1n, i = t ? -r - 1n : 0n;
    if (e > r || e < i)
      throw new Bu({
        max: r.toString(),
        min: i.toString(),
        signed: t,
        size: n / 8,
        value: e.toString()
      });
  }
  return {
    dynamic: !1,
    encoded: te(e, {
      size: 32,
      signed: t
    })
  };
}
function aI(e) {
  const t = Rm(e), n = Math.ceil(Ne(t) / 32), r = [];
  for (let i = 0; i < n; i++)
    r.push(br(Ru(t, i * 32, (i + 1) * 32), {
      dir: "right"
    }));
  return {
    dynamic: !0,
    encoded: Kt([
      br(te(Ne(t), { size: 32 })),
      ...r
    ])
  };
}
function cI(e, { param: t }) {
  let n = !1;
  const r = [];
  for (let i = 0; i < t.components.length; i++) {
    const o = t.components[i], s = Array.isArray(e) ? i : o.name, a = Lu({
      param: o,
      value: e[s]
    });
    r.push(a), a.dynamic && (n = !0);
  }
  return {
    dynamic: n,
    encoded: n ? Hu(r) : Kt(r.map(({ encoded: i }) => i))
  };
}
function Ic(e) {
  const t = e.match(/^(.*)\[(\d+)?\]$/);
  return t ? (
    // Return `null` if the array is dynamic.
    [t[2] ? Number(t[2]) : null, t[1]]
  ) : void 0;
}
function rl(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components.some(rl);
  const n = Ic(t);
  return n ? rl({ ...e, type: n[1] }) : !1;
}
const dI = (e) => Ru(Y_(e), 0, 4);
class Hp extends ne {
  constructor({ offset: t }) {
    super(`Offset \`${t}\` cannot be negative.`, {
      name: "NegativeOffsetError"
    });
  }
}
class lI extends ne {
  constructor({ length: t, position: n }) {
    super(`Position \`${n}\` is out of bounds (\`0 < position < ${t}\`).`, { name: "PositionOutOfBoundsError" });
  }
}
class uI extends ne {
  constructor({ count: t, limit: n }) {
    super(`Recursive read limit of \`${n}\` exceeded (recursive read count: \`${t}\`).`, { name: "RecursiveReadLimitExceededError" });
  }
}
const fI = {
  bytes: new Uint8Array(),
  dataView: new DataView(new ArrayBuffer(0)),
  position: 0,
  positionReadCount: /* @__PURE__ */ new Map(),
  recursiveReadCount: 0,
  recursiveReadLimit: Number.POSITIVE_INFINITY,
  assertReadLimit() {
    if (this.recursiveReadCount >= this.recursiveReadLimit)
      throw new uI({
        count: this.recursiveReadCount + 1,
        limit: this.recursiveReadLimit
      });
  },
  assertPosition(e) {
    if (e < 0 || e > this.bytes.length - 1)
      throw new lI({
        length: this.bytes.length,
        position: e
      });
  },
  decrementPosition(e) {
    if (e < 0)
      throw new Hp({ offset: e });
    const t = this.position - e;
    this.assertPosition(t), this.position = t;
  },
  getReadCount(e) {
    return this.positionReadCount.get(e || this.position) || 0;
  },
  incrementPosition(e) {
    if (e < 0)
      throw new Hp({ offset: e });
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
function Nu(e, { recursiveReadLimit: t = 8192 } = {}) {
  const n = Object.create(fI);
  return n.bytes = e, n.dataView = new DataView(e.buffer ?? e, e.byteOffset, e.byteLength), n.positionReadCount = /* @__PURE__ */ new Map(), n.recursiveReadLimit = t, n;
}
function pI(e, t = {}) {
  typeof t.size < "u" && yn(e, { size: t.size });
  const n = ut(e, t);
  return Om(n, t);
}
function hI(e, t = {}) {
  let n = e;
  if (typeof t.size < "u" && (yn(n, { size: t.size }), n = Qo(n)), n.length > 1 || n[0] > 1)
    throw new g_(n);
  return !!n[0];
}
function On(e, t = {}) {
  typeof t.size < "u" && yn(e, { size: t.size });
  const n = ut(e, t);
  return Pu(n, t);
}
function yI(e, t = {}) {
  let n = e;
  return typeof t.size < "u" && (yn(n, { size: t.size }), n = Qo(n, { dir: "right" })), new TextDecoder().decode(n);
}
function wI(e, t) {
  const n = typeof t == "string" ? _r(t) : t, r = Nu(n);
  if (Ne(n) === 0 && e.length > 0)
    throw new c_();
  if (Ne(t) && Ne(t) < 32)
    throw new a_({
      data: typeof t == "string" ? t : ut(t),
      params: e,
      size: Ne(t)
    });
  let i = 0;
  const o = [];
  for (let s = 0; s < e.length; ++s) {
    const a = e[s];
    i < n.length && r.setPosition(i);
    const [c, d] = Ni(r, a, {
      staticPosition: 0
    });
    i += d, o.push(c);
  }
  return o;
}
function Ni(e, t, { staticPosition: n }) {
  const r = Ic(t.type);
  if (r) {
    const [i, o] = r;
    return mI(e, { ...t, type: o }, { length: i, staticPosition: n });
  }
  if (t.type === "tuple")
    return kI(e, t, { staticPosition: n });
  if (t.type === "address")
    return gI(e);
  if (t.type === "bool")
    return bI(e);
  if (t.type.startsWith("bytes"))
    return vI(e, t, { staticPosition: n });
  if (t.type.startsWith("uint") || t.type.startsWith("int"))
    return xI(e, t);
  if (t.type === "string")
    return SI(e, { staticPosition: n });
  throw new h_(t.type, {
    docsPath: "/docs/contract/decodeAbiParameters"
  });
}
const Np = 32, il = 32;
function gI(e) {
  const t = e.readBytes(32);
  return [jm(ut(Wm(t, -20))), 32];
}
function mI(e, t, { length: n, staticPosition: r }) {
  if (n === null) {
    const s = On(e.readBytes(il)), a = r + s, c = a + Np;
    e.setPosition(a);
    const d = On(e.readBytes(Np)), u = rs(t);
    let l = 0;
    const f = [];
    for (let p = 0; p < d; ++p) {
      e.setPosition(c + (u ? p * 32 : l));
      const [h, w] = Ni(e, t, {
        staticPosition: c
      });
      l += w, f.push(h), w === 0 && (e.assertReadLimit(), e._touch());
    }
    return e.setPosition(r + 32), [f, 32];
  }
  if (rs(t)) {
    const s = On(e.readBytes(il)), a = r + s, c = [];
    for (let d = 0; d < n; ++d) {
      e.setPosition(a + d * 32);
      const [u] = Ni(e, t, {
        staticPosition: a
      });
      c.push(u);
    }
    return e.setPosition(r + 32), [c, 32];
  }
  let i = 0;
  const o = [];
  for (let s = 0; s < n; ++s) {
    const [a, c] = Ni(e, t, {
      staticPosition: r + i
    });
    i += c, o.push(a), c === 0 && (e.assertReadLimit(), e._touch());
  }
  return [o, i];
}
function bI(e) {
  return [hI(e.readBytes(32), { size: 32 }), 32];
}
function vI(e, t, { staticPosition: n }) {
  const [r, i] = t.type.split("bytes");
  if (!i) {
    const s = On(e.readBytes(32));
    e.setPosition(n + s);
    const a = On(e.readBytes(32));
    if (a === 0)
      return e.setPosition(n + 32), ["0x", 32];
    const c = e.readBytes(a);
    return e.setPosition(n + 32), [ut(c), 32];
  }
  return [ut(e.readBytes(Number.parseInt(i, 10), 32)), 32];
}
function xI(e, t) {
  const n = t.type.startsWith("int"), r = Number.parseInt(t.type.split("int")[1] || "256", 10), i = e.readBytes(32);
  return [
    r > 48 ? pI(i, { signed: n }) : On(i, { signed: n }),
    32
  ];
}
function kI(e, t, { staticPosition: n }) {
  const r = t.components.length === 0 || t.components.some(({ name: s }) => !s), i = r ? [] : {};
  let o = 0;
  if (rs(t)) {
    const s = On(e.readBytes(il)), a = n + s;
    for (let c = 0; c < t.components.length; ++c) {
      const d = t.components[c];
      e.setPosition(a + o);
      const [u, l] = Ni(e, d, {
        staticPosition: a
      });
      o += l, i[r ? c : d?.name] = u;
    }
    return e.setPosition(n + 32), [i, 32];
  }
  for (let s = 0; s < t.components.length; ++s) {
    const a = t.components[s], [c, d] = Ni(e, a, {
      staticPosition: n
    });
    i[r ? s : a?.name] = c, o += d;
  }
  return [i, o];
}
function SI(e, { staticPosition: t }) {
  const n = On(e.readBytes(32)), r = t + n;
  e.setPosition(r);
  const i = On(e.readBytes(32));
  if (i === 0)
    return e.setPosition(t + 32), ["", 32];
  const o = e.readBytes(i, 32), s = yI(Qo(o));
  return e.setPosition(t + 32), [s, 32];
}
function rs(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components?.some(rs);
  const n = Ic(e.type);
  return !!(n && rs({ ...e, type: n[1] }));
}
const EI = (e, t, n) => JSON.stringify(e, (r, i) => typeof i == "bigint" ? i.toString() : i, n), AI = {
  ether: -9,
  wei: 9
};
function _I(e, t) {
  let n = e.toString();
  const r = n.startsWith("-");
  r && (n = n.slice(1)), n = n.padStart(t, "0");
  let [i, o] = [
    n.slice(0, n.length - t),
    n.slice(n.length - t)
  ];
  return o = o.replace(/(0+)$/, ""), `${r ? "-" : ""}${i || "0"}${o ? `.${o}` : ""}`;
}
function ol(e, t = "wei") {
  return _I(e, AI[t]);
}
function II(e) {
  const t = Object.entries(e).map(([r, i]) => i === void 0 || i === !1 ? null : [r, i]).filter(Boolean), n = t.reduce((r, [i]) => Math.max(r, i.length), 0);
  return t.map(([r, i]) => `  ${`${r}:`.padEnd(n + 1)}  ${i}`).join(`
`);
}
class TI extends ne {
  constructor({ transaction: t }) {
    super("Cannot infer a transaction type from provided transaction.", {
      metaMessages: [
        "Provided Transaction:",
        "{",
        II(t),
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
class BI extends ne {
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
class PI extends ne {
  constructor({ storageKey: t }) {
    super(`Size for storage key "${t}" is invalid. Expected 32 bytes. Got ${Math.floor((t.length - 2) / 2)} bytes.`, { name: "InvalidStorageKeySizeError" });
  }
}
function Qi(e, t = "hex") {
  const n = Ym(e), r = Nu(new Uint8Array(n.length));
  return n.encode(r), t === "hex" ? ut(r.bytes) : r.bytes;
}
function Ym(e) {
  return Array.isArray(e) ? $I(e.map((t) => Ym(t))) : OI(e);
}
function $I(e) {
  const t = e.reduce((i, o) => i + o.length, 0), n = Xm(t);
  return {
    length: t <= 55 ? 1 + t : 1 + n + t,
    encode(i) {
      t <= 55 ? i.pushByte(192 + t) : (i.pushByte(247 + n), n === 1 ? i.pushUint8(t) : n === 2 ? i.pushUint16(t) : n === 3 ? i.pushUint24(t) : i.pushUint32(t));
      for (const { encode: o } of e)
        o(i);
    }
  };
}
function OI(e) {
  const t = typeof e == "string" ? _r(e) : e, n = Xm(t.length);
  return {
    length: t.length === 1 && t[0] < 128 ? 1 : t.length <= 55 ? 1 + t.length : 1 + n + t.length,
    encode(i) {
      t.length === 1 && t[0] < 128 ? i.pushBytes(t) : t.length <= 55 ? (i.pushByte(128 + t.length), i.pushBytes(t)) : (i.pushByte(183 + n), n === 1 ? i.pushUint8(t.length) : n === 2 ? i.pushUint16(t.length) : n === 3 ? i.pushUint24(t.length) : i.pushUint32(t.length), i.pushBytes(t));
    }
  };
}
function Xm(e) {
  if (e < 2 ** 8)
    return 1;
  if (e < 2 ** 16)
    return 2;
  if (e < 2 ** 24)
    return 3;
  if (e < 2 ** 32)
    return 4;
  throw new ne("Length is too large.");
}
class Tc extends ne {
  constructor({ cause: t, maxFeePerGas: n } = {}) {
    super(`The fee cap (\`maxFeePerGas\`${n ? ` = ${ol(n)} gwei` : ""}) cannot be higher than the maximum allowed value (2^256-1).`, {
      cause: t,
      name: "FeeCapTooHighError"
    });
  }
}
Object.defineProperty(Tc, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max fee per gas higher than 2\^256-1|fee cap higher than 2\^256-1/
});
class Jm extends ne {
  constructor({ cause: t, maxPriorityFeePerGas: n, maxFeePerGas: r } = {}) {
    super([
      `The provided tip (\`maxPriorityFeePerGas\`${n ? ` = ${ol(n)} gwei` : ""}) cannot be higher than the fee cap (\`maxFeePerGas\`${r ? ` = ${ol(r)} gwei` : ""}).`
    ].join(`
`), {
      cause: t,
      name: "TipAboveFeeCapError"
    });
  }
}
Object.defineProperty(Jm, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max priority fee per gas higher than max fee per gas|tip higher than fee cap/
});
const Du = 2n ** 256n - 1n;
function Qm(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((o) => _r(o)) : e.blobs, i = [];
  for (const o of r)
    i.push(Uint8Array.from(t.blobToKzgCommitment(o)));
  return n === "bytes" ? i : i.map((o) => ut(o));
}
function eb(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((s) => _r(s)) : e.blobs, i = typeof e.commitments[0] == "string" ? e.commitments.map((s) => _r(s)) : e.commitments, o = [];
  for (let s = 0; s < r.length; s++) {
    const a = r[s], c = i[s];
    o.push(Uint8Array.from(t.computeBlobKzgProof(a, c)));
  }
  return n === "bytes" ? o : o.map((s) => ut(s));
}
function CI(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, d = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + d, a, r);
}
function RI(e, t, n) {
  return e & t ^ ~e & n;
}
function UI(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
class LI extends Hm {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = cd(this.buffer);
  }
  update(t) {
    Qa(this), t = Ou(t), ts(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = cd(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Qa(this), Lm(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, ns(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let l = s; l < i; l++)
      n[l] = 0;
    CI(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = cd(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const d = c / 4, u = this.get();
    if (d > u.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let l = 0; l < d; l++)
      a.setUint32(4 * l, u[l], o);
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
const sr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), HI = /* @__PURE__ */ Uint32Array.from([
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
]), ar = /* @__PURE__ */ new Uint32Array(64);
class NI extends LI {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = sr[0] | 0, this.B = sr[1] | 0, this.C = sr[2] | 0, this.D = sr[3] | 0, this.E = sr[4] | 0, this.F = sr[5] | 0, this.G = sr[6] | 0, this.H = sr[7] | 0;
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
    for (let l = 0; l < 16; l++, n += 4)
      ar[l] = t.getUint32(n, !1);
    for (let l = 16; l < 64; l++) {
      const f = ar[l - 15], p = ar[l - 2], h = Yt(f, 7) ^ Yt(f, 18) ^ f >>> 3, w = Yt(p, 17) ^ Yt(p, 19) ^ p >>> 10;
      ar[l] = w + ar[l - 7] + h + ar[l - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: u } = this;
    for (let l = 0; l < 64; l++) {
      const f = Yt(a, 6) ^ Yt(a, 11) ^ Yt(a, 25), p = u + f + RI(a, c, d) + HI[l] + ar[l] | 0, w = (Yt(r, 2) ^ Yt(r, 13) ^ Yt(r, 22)) + UI(r, i, o) | 0;
      u = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, u = u + this.H | 0, this.set(r, i, o, s, a, c, d, u);
  }
  roundClean() {
    ns(ar);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), ns(this.buffer);
  }
}
const DI = /* @__PURE__ */ Nm(() => new NI()), zI = DI;
function MI(e, t) {
  return zI(fs(e, { strict: !1 }) ? $u(e) : e);
}
function KI(e) {
  const { commitment: t, version: n = 1 } = e, r = e.to ?? (typeof t == "string" ? "hex" : "bytes"), i = MI(t);
  return i.set([n], 0), r === "bytes" ? i : ut(i);
}
function FI(e) {
  const { commitments: t, version: n } = e, r = e.to ?? (typeof t[0] == "string" ? "hex" : "bytes"), i = [];
  for (const o of t)
    i.push(KI({
      commitment: o,
      to: r,
      version: n
    }));
  return i;
}
const Dp = 6, tb = 32, zu = 4096, nb = tb * zu, zp = nb * Dp - // terminator byte (0x80).
1 - // zero byte (0x00) appended to each field element.
1 * zu * Dp, rb = 1;
class jI extends ne {
  constructor({ maxSize: t, size: n }) {
    super("Blob size is too large.", {
      metaMessages: [`Max: ${t} bytes`, `Given: ${n} bytes`],
      name: "BlobSizeTooLargeError"
    });
  }
}
class ib extends ne {
  constructor() {
    super("Blob data must not be empty.", { name: "EmptyBlobError" });
  }
}
class VI extends ne {
  constructor({ hash: t, size: n }) {
    super(`Versioned hash "${t}" size is invalid.`, {
      metaMessages: ["Expected: 32", `Received: ${n}`],
      name: "InvalidVersionedHashSizeError"
    });
  }
}
class qI extends ne {
  constructor({ hash: t, version: n }) {
    super(`Versioned hash "${t}" version is invalid.`, {
      metaMessages: [
        `Expected: ${rb}`,
        `Received: ${n}`
      ],
      name: "InvalidVersionedHashVersionError"
    });
  }
}
function WI(e) {
  const t = e.to ?? (typeof e.data == "string" ? "hex" : "bytes"), n = typeof e.data == "string" ? _r(e.data) : e.data, r = Ne(n);
  if (!r)
    throw new ib();
  if (r > zp)
    throw new jI({
      maxSize: zp,
      size: r
    });
  const i = [];
  let o = !0, s = 0;
  for (; o; ) {
    const a = Nu(new Uint8Array(nb));
    let c = 0;
    for (; c < zu; ) {
      const d = n.slice(s, s + (tb - 1));
      if (a.pushByte(0), a.pushBytes(d), d.length < 31) {
        a.pushByte(128), o = !1;
        break;
      }
      c++, s += 31;
    }
    i.push(a);
  }
  return t === "bytes" ? i.map((a) => a.bytes) : i.map((a) => ut(a.bytes));
}
function GI(e) {
  const { data: t, kzg: n, to: r } = e, i = e.blobs ?? WI({ data: t, to: r }), o = e.commitments ?? Qm({ blobs: i, kzg: n, to: r }), s = e.proofs ?? eb({ blobs: i, commitments: o, kzg: n, to: r }), a = [];
  for (let c = 0; c < i.length; c++)
    a.push({
      blob: i[c],
      commitment: o[c],
      proof: s[c]
    });
  return a;
}
function ZI(e) {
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
  throw new TI({ transaction: e });
}
class Bc extends ne {
  constructor({ chainId: t }) {
    super(typeof t == "number" ? `Chain ID "${t}" is invalid.` : "Chain ID is invalid.", { name: "InvalidChainIdError" });
  }
}
function YI(e) {
  const { authorizationList: t } = e;
  if (t)
    for (const n of t) {
      const { chainId: r } = n, i = n.address;
      if (!li(i))
        throw new di({ address: i });
      if (r < 0)
        throw new Bc({ chainId: r });
    }
  Mu(e);
}
function XI(e) {
  const { blobVersionedHashes: t } = e;
  if (t) {
    if (t.length === 0)
      throw new ib();
    for (const n of t) {
      const r = Ne(n), i = Pu(Ru(n, 0, 1));
      if (r !== 32)
        throw new VI({ hash: n, size: r });
      if (i !== rb)
        throw new qI({
          hash: n,
          version: i
        });
    }
  }
  Mu(e);
}
function Mu(e) {
  const { chainId: t, maxPriorityFeePerGas: n, maxFeePerGas: r, to: i } = e;
  if (t <= 0)
    throw new Bc({ chainId: t });
  if (i && !li(i))
    throw new di({ address: i });
  if (r && r > Du)
    throw new Tc({ maxFeePerGas: r });
  if (n && r && n > r)
    throw new Jm({ maxFeePerGas: r, maxPriorityFeePerGas: n });
}
function JI(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (t <= 0)
    throw new Bc({ chainId: t });
  if (o && !li(o))
    throw new di({ address: o });
  if (n || i)
    throw new ne("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid EIP-2930 Transaction attribute.");
  if (r && r > Du)
    throw new Tc({ maxFeePerGas: r });
}
function QI(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (o && !li(o))
    throw new di({ address: o });
  if (typeof t < "u" && t <= 0)
    throw new Bc({ chainId: t });
  if (n || i)
    throw new ne("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid Legacy Transaction attribute.");
  if (r && r > Du)
    throw new Tc({ maxFeePerGas: r });
}
function Pc(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (let n = 0; n < e.length; n++) {
    const { address: r, storageKeys: i } = e[n];
    for (let o = 0; o < i.length; o++)
      if (i[o].length - 2 !== 64)
        throw new PI({ storageKey: i[o] });
    if (!li(r, { strict: !1 }))
      throw new di({ address: r });
    t.push([r, i]);
  }
  return t;
}
function e5(e, t) {
  const n = ZI(e);
  return n === "eip1559" ? r5(e, t) : n === "eip2930" ? i5(e, t) : n === "eip4844" ? n5(e, t) : n === "eip7702" ? t5(e, t) : o5(e);
}
function t5(e, t) {
  const { authorizationList: n, chainId: r, gas: i, nonce: o, to: s, value: a, maxFeePerGas: c, maxPriorityFeePerGas: d, accessList: u, data: l } = e;
  YI(e);
  const f = Pc(u), p = s5(n);
  return Kt([
    "0x04",
    Qi([
      te(r),
      o ? te(o) : "0x",
      d ? te(d) : "0x",
      c ? te(c) : "0x",
      i ? te(i) : "0x",
      s ?? "0x",
      a ? te(a) : "0x",
      l ?? "0x",
      f,
      p,
      ...ps(e, t)
    ])
  ]);
}
function n5(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: s, maxFeePerBlobGas: a, maxFeePerGas: c, maxPriorityFeePerGas: d, accessList: u, data: l } = e;
  XI(e);
  let f = e.blobVersionedHashes, p = e.sidecars;
  if (e.blobs && (typeof f > "u" || typeof p > "u")) {
    const v = typeof e.blobs[0] == "string" ? e.blobs : e.blobs.map((C) => ut(C)), O = e.kzg, T = Qm({
      blobs: v,
      kzg: O
    });
    if (typeof f > "u" && (f = FI({
      commitments: T
    })), typeof p > "u") {
      const C = eb({ blobs: v, commitments: T, kzg: O });
      p = GI({ blobs: v, commitments: T, proofs: C });
    }
  }
  const h = Pc(u), w = [
    te(n),
    i ? te(i) : "0x",
    d ? te(d) : "0x",
    c ? te(c) : "0x",
    r ? te(r) : "0x",
    o ?? "0x",
    s ? te(s) : "0x",
    l ?? "0x",
    h,
    a ? te(a) : "0x",
    f ?? [],
    ...ps(e, t)
  ], y = [], b = [], g = [];
  if (p)
    for (let v = 0; v < p.length; v++) {
      const { blob: O, commitment: T, proof: C } = p[v];
      y.push(O), b.push(T), g.push(C);
    }
  return Kt([
    "0x03",
    // If sidecars are enabled, envelope turns into a "wrapper":
    Qi(p ? [w, y, b, g] : w)
  ]);
}
function r5(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: s, maxFeePerGas: a, maxPriorityFeePerGas: c, accessList: d, data: u } = e;
  Mu(e);
  const l = Pc(d), f = [
    te(n),
    i ? te(i) : "0x",
    c ? te(c) : "0x",
    a ? te(a) : "0x",
    r ? te(r) : "0x",
    o ?? "0x",
    s ? te(s) : "0x",
    u ?? "0x",
    l,
    ...ps(e, t)
  ];
  return Kt([
    "0x02",
    Qi(f)
  ]);
}
function i5(e, t) {
  const { chainId: n, gas: r, data: i, nonce: o, to: s, value: a, accessList: c, gasPrice: d } = e;
  JI(e);
  const u = Pc(c), l = [
    te(n),
    o ? te(o) : "0x",
    d ? te(d) : "0x",
    r ? te(r) : "0x",
    s ?? "0x",
    a ? te(a) : "0x",
    i ?? "0x",
    u,
    ...ps(e, t)
  ];
  return Kt([
    "0x01",
    Qi(l)
  ]);
}
function o5(e, t) {
  const { chainId: n = 0, gas: r, data: i, nonce: o, to: s, value: a, gasPrice: c } = e;
  QI(e);
  let d = [
    o ? te(o) : "0x",
    c ? te(c) : "0x",
    r ? te(r) : "0x",
    s ?? "0x",
    a ? te(a) : "0x",
    i ?? "0x"
  ];
  return n > 0 && (d = [
    ...d,
    te(n),
    "0x",
    "0x"
  ]), Qi(d);
}
function ps(e, t) {
  const n = t ?? e, { v: r, yParity: i } = n;
  if (typeof n.r > "u")
    return [];
  if (typeof n.s > "u")
    return [];
  if (typeof r > "u" && typeof i > "u")
    return [];
  const o = Qo(n.r), s = Qo(n.s);
  return [typeof i == "number" ? i ? te(1) : "0x" : r === 0n ? "0x" : r === 1n ? te(1) : r === 27n ? "0x" : te(1), o === "0x00" ? "0x" : o, s === "0x00" ? "0x" : s];
}
function s5(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (const n of e) {
    const { chainId: r, nonce: i, ...o } = n, s = n.address;
    t.push([
      r ? es(r) : "0x",
      s,
      i ? es(i) : "0x",
      ...ps({}, o)
    ]);
  }
  return t;
}
class a5 extends ne {
  constructor({ domain: t }) {
    super(`Invalid domain "${EI(t)}".`, {
      metaMessages: ["Must be a valid EIP-712 domain."]
    });
  }
}
class c5 extends ne {
  constructor({ primaryType: t, types: n }) {
    super(`Invalid primary type \`${t}\` must be one of \`${JSON.stringify(Object.keys(n))}\`.`, {
      docsPath: "/api/glossary/Errors#typeddatainvalidprimarytypeerror",
      metaMessages: ["Check that the primary type is a key in `types`."]
    });
  }
}
class d5 extends ne {
  constructor({ type: t }) {
    super(`Struct type "${t}" is invalid.`, {
      metaMessages: ["Struct type must not be a Solidity type."],
      name: "InvalidStructTypeError"
    });
  }
}
function l5(e) {
  const { domain: t, message: n, primaryType: r, types: i } = e, o = (s, a) => {
    for (const c of s) {
      const { name: d, type: u } = c, l = a[d], f = u.match(Zm);
      if (f && (typeof l == "number" || typeof l == "bigint")) {
        const [w, y, b] = f;
        te(l, {
          signed: y === "int",
          size: Number.parseInt(b, 10) / 8
        });
      }
      if (u === "address" && typeof l == "string" && !li(l))
        throw new di({ address: l });
      const p = u.match(eI);
      if (p) {
        const [w, y] = p;
        if (y && Ne(l) !== Number.parseInt(y, 10))
          throw new f_({
            expectedSize: Number.parseInt(y, 10),
            givenSize: Ne(l)
          });
      }
      const h = i[u];
      h && (u5(u), o(h, l));
    }
  };
  if (i.EIP712Domain && t) {
    if (typeof t != "object")
      throw new a5({ domain: t });
    o(i.EIP712Domain, t);
  }
  if (r !== "EIP712Domain")
    if (i[r])
      o(i[r], n);
    else
      throw new c5({ primaryType: r, types: i });
}
function ob({ domain: e }) {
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
function u5(e) {
  if (e === "address" || e === "bool" || e === "string" || e.startsWith("bytes") || e.startsWith("uint") || e.startsWith("int"))
    throw new d5({ type: e });
}
function f5(e) {
  const { domain: t = {}, message: n, primaryType: r } = e, i = {
    EIP712Domain: ob({ domain: t }),
    ...e.types
  };
  l5({
    domain: t,
    message: n,
    primaryType: r,
    types: i
  });
  const o = ["0x1901"];
  return t && o.push(p5({
    domain: t,
    types: i
  })), r !== "EIP712Domain" && o.push(sb({
    data: n,
    primaryType: r,
    types: i
  })), sn(J_(o));
}
function p5({ domain: e, types: t }) {
  return sb({
    data: e,
    primaryType: "EIP712Domain",
    types: t
  });
}
function sb({ data: e, primaryType: t, types: n }) {
  const r = ab({
    data: e,
    primaryType: t,
    types: n
  });
  return sn(r);
}
function ab({ data: e, primaryType: t, types: n }) {
  const r = [{ type: "bytes32" }], i = [h5({ primaryType: t, types: n })];
  for (const o of n[t]) {
    const [s, a] = db({
      types: n,
      name: o.name,
      type: o.type,
      value: e[o.name]
    });
    r.push(s), i.push(a);
  }
  return Uu(r, i);
}
function h5({ primaryType: e, types: t }) {
  const n = es(y5({ primaryType: e, types: t }));
  return sn(n);
}
function y5({ primaryType: e, types: t }) {
  let n = "";
  const r = cb({ primaryType: e, types: t });
  r.delete(e);
  const i = [e, ...Array.from(r).sort()];
  for (const o of i)
    n += `${o}(${t[o].map(({ name: s, type: a }) => `${a} ${s}`).join(",")})`;
  return n;
}
function cb({ primaryType: e, types: t }, n = /* @__PURE__ */ new Set()) {
  const i = e.match(/^\w*/u)?.[0];
  if (n.has(i) || t[i] === void 0)
    return n;
  n.add(i);
  for (const o of t[i])
    cb({ primaryType: o.type, types: t }, n);
  return n;
}
function db({ types: e, name: t, type: n, value: r }) {
  if (e[n] !== void 0)
    return [
      { type: "bytes32" },
      sn(ab({ data: r, primaryType: n, types: e }))
    ];
  if (n === "bytes")
    return [{ type: "bytes32" }, sn(r)];
  if (n === "string")
    return [{ type: "bytes32" }, sn(es(r))];
  if (n.lastIndexOf("]") === n.length - 1) {
    const i = n.slice(0, n.lastIndexOf("[")), o = r.map((s) => db({
      name: t,
      type: i,
      types: e,
      value: s
    }));
    return [
      { type: "bytes32" },
      sn(Uu(o.map(([s]) => s), o.map(([, s]) => s)))
    ];
  }
  return [{ type: n }, r];
}
function w5(e) {
  const t = Gm(e, 0, 1);
  if (t === "0x04")
    return "eip7702";
  if (t === "0x03")
    return "eip4844";
  if (t === "0x02")
    return "eip1559";
  if (t === "0x01")
    return "eip2930";
  if (t !== "0x" && Pu(t) >= 192)
    return "legacy";
  throw new BI({ serializedType: t });
}
const Mp = "bitcoin-taproot-keypath-v1", Kp = "bip341-sighash-default-keypath", lb = ["bitcoin", "testnet", "signet", "regtest"], eo = 21000000n * 100000000n, ub = 137, fb = /^[0-9a-f]+$/, g5 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", m5 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", b5 = 734539939, v5 = 1;
function de(e) {
  throw new m("invalid_payload", e);
}
function Fp(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && de(`${t} must be an object`), e;
}
function jp(e, t, n) {
  const r = Object.keys(e).filter((o) => !t.includes(o));
  r.length > 0 && de(`${n} carries unsupported fields: ${r.sort().join(", ")}`);
  const i = t.filter((o) => !(o in e));
  i.length > 0 && de(`${n} is missing required fields: ${i.join(", ")}`);
}
function da(e, t, n) {
  return (typeof e != "string" || n !== void 0 && e.length !== n || e.length === 0 || !fb.test(e)) && de(`${t} must be lowercase hexadecimal${n === void 0 ? "" : ` of length ${n}`}`), e;
}
function x5(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < n || e > r) && de(`${t} must be an integer in ${n}..${r}`), e;
}
function Se(...e) {
  const t = new Uint8Array(e.reduce((r, i) => r + i.length, 0));
  let n = 0;
  for (const r of e)
    t.set(r, n), n += r.length;
  return t;
}
function xi(e, t, n, r) {
  return t + n > e.length && de(`transaction is truncated while reading ${r}`), [e.slice(t, t + n), t + n];
}
function Gs(e, t, n) {
  t >= e.length && de(`transaction is truncated before ${n}`);
  const r = e[t];
  return r >= 253 && de(`${n} must use a single-byte CompactSize`), [r, t + 1];
}
function ud(e) {
  return ((e[0] ?? 0) | (e[1] ?? 0) << 8 | (e[2] ?? 0) << 16 | (e[3] ?? 0) << 24) >>> 0;
}
function k5(e) {
  let t = 0n;
  for (let n = 0; n < 8; n += 1) t |= BigInt(e[n] ?? 0) << BigInt(n * 8);
  return t;
}
function et(e) {
  return new Uint8Array([e & 255, e >>> 8 & 255, e >>> 16 & 255, e >>> 24 & 255]);
}
function ec(e) {
  const t = new Uint8Array(8);
  let n = e;
  for (let r = 0; r < 8; r += 1)
    t[r] = Number(n & 0xffn), n >>= 8n;
  return t;
}
function pb(e) {
  if (e.length === 25 && e[0] === 118 && e[1] === 169 && e[2] === 20 && e[23] === 136 && e[24] === 172) return "p2pkh";
  if (e.length === 23 && e[0] === 169 && e[1] === 20 && e[22] === 135) return "p2sh";
  if (e.length === 22 && e[0] === 0 && e[1] === 20) return "p2wpkh";
  if (e.length === 34 && e[0] === 0 && e[1] === 32) return "p2wsh";
  if (e.length === 34 && e[0] === 81 && e[1] === 32) return "p2tr";
  de("transaction output uses an unsupported script template");
}
function hb(e) {
  (e.length === 0 || e.length % 2 || e.length > ub * 2 || !fb.test(e)) && de("unsignedTransaction must be lowercase hex, without 0x or whitespace, and at most 137 bytes");
  const t = Uint8Array.from(e.match(/../g), (U) => Number.parseInt(U, 16));
  (t.length < 4 || t[0] !== 2 || t[1] !== 0 || t[2] !== 0 || t[3] !== 0) && de("transaction version must be exactly 2");
  let n = 4;
  const [r, i] = Gs(t, n, "input count");
  n = i, r !== 1 && de("transaction must contain exactly one input");
  const [o, s] = xi(t, n, 32, "outpoint hash");
  n = s, o.every((U) => U === 0) && de("outpoint hash must not be null");
  const [a, c] = xi(t, n, 4, "outpoint index");
  n = c;
  const d = ud(a), [u, l] = Gs(t, n, "scriptSig length");
  n = l, u !== 0 && de("scriptSig must be empty");
  const [f, p] = xi(t, n, 4, "sequence");
  n = p;
  const h = ud(f);
  h !== 4294967293 && h !== 4294967294 && h !== 4294967295 && de("sequence must be 0xfffffffd, 0xfffffffe, or 0xffffffff");
  const [w, y] = Gs(t, n, "output count");
  n = y, w !== 1 && w !== 2 && de("transaction must contain one or two outputs");
  const b = [], g = { p2pkh: 546n, p2sh: 540n, p2wpkh: 294n, p2wsh: 330n, p2tr: 330n };
  for (let U = 0; U < w; U += 1) {
    const [L, $] = xi(t, n, 8, `output ${U} amount`);
    n = $;
    const N = k5(L);
    (N < 1n || N > eo) && de(`output ${U} amount is outside the Bitcoin money range`);
    const [M, S] = Gs(t, n, `output ${U} script length`);
    n = S;
    const [E, x] = xi(t, n, M, `output ${U} script`);
    n = x;
    const k = pb(E);
    M !== { p2pkh: 25, p2sh: 23, p2wpkh: 22, p2wsh: 34, p2tr: 34 }[k] && de(`output ${U} script length is not canonical for ${k}`), N < g[k] && de(`output ${U} is below the V1 ${k} dust floor`), b.push({ amountSats: N, scriptPubKey: E, kind: k });
  }
  const [v, O] = xi(t, n, 4, "locktime");
  n = O;
  const T = ud(v);
  T !== 0 && de("locktime must be exactly zero"), n !== t.length && de("transaction has trailing bytes");
  const C = b.reduce((U, L) => U + L.amountSats, 0n);
  return (C < 1n || C > eo) && de("output total is outside the Bitcoin money range"), { raw: t, prevoutHashLe: o, prevoutIndex: d, sequence: h, outputs: b, locktime: T };
}
function S5(e, t) {
  const n = ce(new TextEncoder().encode(e));
  return ce(Se(n, n, t));
}
function E5(e, t, n) {
  const r = Se(e.prevoutHashLe, et(e.prevoutIndex)), i = Se(new Uint8Array([n.length]), n), o = e.outputs.map((a) => Se(ec(a.amountSats), new Uint8Array([a.scriptPubKey.length]), a.scriptPubKey)), s = Se(
    new Uint8Array([0, 0]),
    et(2),
    et(e.locktime),
    ce(r),
    ce(ec(t)),
    ce(i),
    ce(et(e.sequence)),
    ce(Se(...o)),
    new Uint8Array([0]),
    et(0)
  );
  return S5("TapSighash", s);
}
function A5(e) {
  return BigInt(`0x${Z(e)}`);
}
function sl(e) {
  return Ul(ce(e));
}
function Vp(e, t) {
  const n = Se(new Uint8Array([e]), t), r = ce(ce(n)).slice(0, 4), i = Se(n, r);
  let o = A5(i), s = "";
  for (; o > 0n; ) {
    const a = Number(o % 58n);
    s = g5[a] + s, o /= 58n;
  }
  for (const a of i) {
    if (a !== 0) break;
    s = `1${s}`;
  }
  return s;
}
function _5(e, t, n) {
  let r = 0, i = 0;
  const o = [], s = (1 << n) - 1;
  for (const a of e)
    for (r = r << t | a, i += t; i >= n; )
      i -= n, o.push(r >> i & s);
  return i > 0 && o.push(r << n - i & s), o;
}
function I5(e) {
  const t = [996825010, 642813549, 513874426, 1027748829, 705979059];
  let n = 1;
  for (const r of e) {
    const i = n >>> 25;
    n = (n & 33554431) << 5 ^ r;
    for (let o = 0; o < 5; o += 1) i >>> o & 1 && (n ^= t[o]);
  }
  return n >>> 0;
}
function fd(e, t, n) {
  const r = e === "bitcoin" ? "bc" : e === "regtest" ? "bcrt" : "tb", i = [t, ..._5(n, 8, 5)], o = [...r].map((d) => d.charCodeAt(0) >> 5).concat([0], [...r].map((d) => d.charCodeAt(0) & 31)), s = t === 0 ? v5 : b5, a = I5(o.concat(i, [0, 0, 0, 0, 0, 0])) ^ s, c = Array.from({ length: 6 }, (d, u) => a >>> 5 * (5 - u) & 31);
  return `${r}1${i.concat(c).map((d) => m5[d]).join("")}`;
}
function is(e, t) {
  const n = pb(t), r = e === "bitcoin";
  return n === "p2pkh" ? Vp(r ? 0 : 111, t.slice(3, 23)) : n === "p2sh" ? Vp(r ? 5 : 196, t.slice(2, 22)) : n === "p2wpkh" || n === "p2wsh" ? fd(e, 0, t.slice(2)) : fd(e, 1, t.slice(2));
}
function T5(e) {
  const t = sl(e), n = Se(new Uint8Array([0, 20]), t);
  return [
    Se(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    n,
    Se(new Uint8Array([169, 20]), sl(n), new Uint8Array([135]))
  ];
}
function Di(e, t) {
  return e.length === t.length && e.every((n, r) => n === t[r]);
}
function Zs(e) {
  const t = e / 100000000n, n = e % 100000000n;
  return n === 0n ? `${t}.00000000` : `${t}.${n.toString().padStart(8, "0")}`;
}
function yb(e, t) {
  const n = e / BigInt(t), r = e % BigInt(t);
  if (r === 0n) return `${n.toString()} sat/vB`;
  const i = (r * 10000n / BigInt(t)).toString().padStart(4, "0").replace(/0+$/, "");
  return `${n.toString()}.${i} sat/vB`;
}
function wb(e) {
  return Z(ce(ce(e.raw)).slice().reverse());
}
function B5(e, t) {
  const n = t.transaction, r = X("bitcoin.network", { network: e.network }), i = [
    X("bitcoin.title"),
    ...t.highFeeWarning ? [X("bitcoin.highFeeWarning"), ""] : [],
    r,
    X("bitcoin.networkWarning"),
    X("bitcoin.input", { txid: Z(n.prevoutHashLe.slice().reverse()), vout: n.prevoutIndex }),
    X("bitcoin.inputAmount", { sats: e.prevout.amountSats, btc: Zs(BigInt(e.prevout.amountSats)) }),
    X("bitcoin.outputs")
  ];
  return n.outputs.forEach((o, s) => {
    const a = t.sameKeyOutputIndexes.includes(s);
    i.push(X("bitcoin.output", {
      index: s + 1,
      address: is(e.network, o.scriptPubKey),
      sats: o.amountSats.toString(),
      btc: Zs(o.amountSats),
      role: X(a ? "bitcoin.sameKeyReturn" : "bitcoin.recipient")
    }));
  }), i.push(
    X("bitcoin.fee", { sats: t.feeSats.toString(), btc: Zs(t.feeSats), rate: yb(t.feeSats, t.signedVsize) }),
    X("bitcoin.vsize", { vsize: t.signedVsize }),
    X(n.sequence === 4294967293 ? "bitcoin.rbfSignals" : "bitcoin.rbfDoesNotSignal"),
    X("bitcoin.netLeaving", { sats: t.netLeavingSats.toString(), btc: Zs(t.netLeavingSats) }),
    X("bitcoin.unsignedTxid", { txid: wb(n) }),
    X("bitcoin.outputKey", { key: Z(t.outputKeyXOnly) })
  ), i.join(`
`);
}
function P5(e, t) {
  const n = Fp(e, "signingContext");
  jp(n, ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"], "bitcoin signingContext"), n.kind !== Mp && de("unsupported Bitcoin signing_context kind"), (typeof n.network != "string" || !lb.includes(n.network)) && de("bitcoin signing_context network is invalid");
  const r = da(n.unsignedTransaction, "unsignedTransaction");
  r.length > ub * 2 && de("unsignedTransaction exceeds the 137-byte V1 limit");
  const i = Fp(n.prevout, "signingContext.prevout");
  jp(i, ["amountSats", "scriptPubKey"], "signingContext.prevout");
  const o = x5(i.amountSats, "prevout.amountSats", 1, Number(eo)), s = da(i.scriptPubKey, "prevout.scriptPubKey", 68);
  s.startsWith("5120") || de("prevout.scriptPubKey must be a lowercase P2TR output key script"), n.digestAlgorithm !== Kp && de("unsupported Bitcoin digest algorithm");
  const a = da(n.digest, "signingContext.digest", 64);
  return a !== t && de("Bitcoin signing_context digest must match the sign request digest exactly"), {
    kind: Mp,
    network: n.network,
    unsignedTransaction: r,
    prevout: { amountSats: o, scriptPubKey: s },
    digestAlgorithm: Kp,
    digest: a
  };
}
function gb(e, t, n) {
  const r = P5(e, t), i = hb(r.unsignedTransaction), o = Uint8Array.from(r.prevout.scriptPubKey.match(/../g), (b) => Number.parseInt(b, 16)), s = o.slice(2);
  let a;
  if (n !== void 0) {
    const b = da(n, "signing public key", 66);
    a = Uint8Array.from(b.match(/../g), (v) => Number.parseInt(v, 16)), a[0] !== 2 && a[0] !== 3 && de("signing public key must be compressed secp256k1");
    const g = xg(b);
    Di(s, g) || de("prevout.scriptPubKey does not bind to the signing key's BIP86 output key");
  }
  if (a)
    for (const b of i.outputs)
      T5(a).some((g) => Di(g, b.scriptPubKey)) && de("transaction sends to a same-key legacy or SegWit-v0 address this workflow cannot spend");
  const c = i.outputs.flatMap((b, g) => Di(b.scriptPubKey, o) ? [g] : []);
  c.length > 1 && de("transaction may contain at most one same-key P2TR return output");
  const d = i.outputs.reduce((b, g) => b + g.amountSats, 0n), u = BigInt(r.prevout.amountSats) - d;
  u <= 0n && de("transaction fee must be positive");
  const l = i.raw.length * 4 + 68, f = Math.ceil(l / 4);
  u > 10000n * BigInt(f) && de("transaction fee rate exceeds the 10,000 sat/vB V1 safety ceiling");
  const p = Z(E5(i, BigInt(r.prevout.amountSats), o));
  p !== r.digest && de("Bitcoin signing_context digest does not match the independently computed BIP341 digest");
  const h = c.reduce((b, g) => b + i.outputs[g].amountSats, 0n), w = u > 100n * BigInt(f) || u * 100n > BigInt(r.prevout.amountSats) * 2n, y = BigInt(r.prevout.amountSats) - h;
  return {
    digest: p,
    display: B5(r, {
      transaction: i,
      outputKeyXOnly: s,
      feeSats: u,
      signedVsize: f,
      sameKeyOutputIndexes: c,
      highFeeWarning: w,
      netLeavingSats: y
    }),
    facts: {
      network: r.network,
      spendingAddress: is(r.network, o),
      inputTxid: Z(i.prevoutHashLe.slice().reverse()),
      inputVout: i.prevoutIndex,
      inputAmountSats: BigInt(r.prevout.amountSats),
      outputs: i.outputs.map((b, g) => ({
        address: is(r.network, b.scriptPubKey),
        amountSats: b.amountSats,
        sameKey: c.includes(g)
      })),
      feeSats: u,
      feeRate: yb(u, f),
      signedVsize: f,
      netLeavingSats: y,
      highFeeWarning: w,
      sequence: i.sequence,
      signalsRbf: i.sequence === 4294967293,
      locktime: i.locktime,
      unsignedTxid: wb(i),
      ...n !== void 0 ? { internalKeyXOnly: n.slice(2).toLowerCase() } : {},
      outputKeyXOnly: Z(s),
      unsignedTransaction: r.unsignedTransaction,
      prevoutScriptPubKey: r.prevout.scriptPubKey
    },
    transaction: i,
    outputKeyXOnly: s
  };
}
const qp = `avault-agent-operation:v1
`;
function ki(e) {
  if (typeof e != "object" || e === null || Array.isArray(e)) throw new Error("signing context is malformed");
  return e;
}
function Wp(e) {
  return e.startsWith("0x") ? e.toLowerCase() : `0x${e.toLowerCase()}`;
}
function pd(e, t) {
  const n = Wp(e), r = Wp(t);
  if (n !== r)
    throw new Error("signing digest does not match verified context");
  return r.slice(2);
}
function la(e) {
  return typeof e == "bigint" ? e.toString() : typeof e == "string" || typeof e == "number" || typeof e == "boolean" ? String(e) : e == null ? "" : zi(e);
}
function zi(e) {
  if (typeof e == "bigint") return JSON.stringify(e.toString());
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(zi).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${zi(t[n])}`).join(",")}}`;
}
const $5 = o_([
  "function approve(address spender,uint256 amount)",
  // A common extension, not an EIP-20 method: the amount is added to the current allowance.
  "function increaseAllowance(address spender,uint256 addedValue)",
  "function transfer(address to,uint256 amount)",
  "function transferFrom(address from,address to,uint256 amount)",
  "function permit(address owner,address spender,uint256 value,uint256 deadline,uint8 v,bytes32 r,bytes32 s)",
  "function setApprovalForAll(address operator,bool approved)",
  "function safeTransferFrom(address from,address to,uint256 tokenId)",
  "function safeTransferFrom(address from,address to,uint256 tokenId,bytes data)"
]), O5 = {
  approve: "ERC-20/ERC-721 approve",
  increaseAllowance: "ERC-20 increaseAllowance (extension)",
  transfer: "ERC-20 transfer",
  transferFrom: "ERC-20/ERC-721 transferFrom",
  permit: "ERC-20 permit",
  setApprovalForAll: "ERC-721 setApprovalForAll",
  safeTransferFrom: "ERC-721 safeTransferFrom",
  safeTransferFromWithData: "ERC-721 safeTransferFrom"
}, C5 = new Map(
  $5.map((e) => {
    const t = e.name === "safeTransferFrom" && e.inputs.length === 4 ? "safeTransferFromWithData" : e.name;
    return [dI(e), { call: t, item: e }];
  })
);
function R5(e) {
  return `${e.name}(${e.inputs.map((t) => t.type).join(",")})`;
}
function U5(e) {
  if (e == null || e === "" || e === "0x") return "0x";
  if (typeof e != "string" || !/^0x[0-9a-fA-F]*$/.test(e) || e.length % 2 !== 0)
    throw new Error("EVM transaction calldata is malformed");
  return e.toLowerCase();
}
const L5 = /* @__PURE__ */ new Set([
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
]), H5 = /* @__PURE__ */ new Set(["domain", "types", "primaryType", "message"]);
function hd(e, t, n) {
  const r = Object.keys(e).filter((i) => !t.has(i));
  if (r.length > 0)
    throw new Error(`${n} carries unsupported field: ${r.sort().join(", ")}`);
}
function mb(e) {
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
function N5(e, t) {
  if (t.chainId === void 0 || t.chainId === null || t.chainId === "")
    throw new Error("EVM transaction chain id is required");
  if (String(t.chainId) !== String(e.chainId))
    throw new Error("EVM transaction chain id mismatch");
}
function D5(e) {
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
function z5(e) {
  if (e.length < 10) return null;
  const t = C5.get(e.slice(0, 10));
  if (!t) return null;
  let n;
  try {
    if (n = wI(t.item.inputs, `0x${e.slice(10)}`), Uu(t.item.inputs, n).toLowerCase() !== `0x${e.slice(10)}`) return null;
  } catch {
    return null;
  }
  return {
    call: t.call,
    signature: R5(t.item),
    arguments: t.item.inputs.map((r, i) => ({
      name: r.name ?? `arg${i}`,
      type: r.type,
      value: la(n[i])
    }))
  };
}
function M5(e, t, n) {
  const r = mb(e), i = U5(e.data), o = (c) => (t[c] === void 0 ? 0n : t[c]).toString(), s = e.to === void 0 || e.to === null || e.to === "" ? null : String(e.to), a = s === null ? null : z5(i);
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
function K5(e) {
  const t = [X("evm.title", { chainId: e.chainId })];
  if (e.blindSigning && t.push(X("sign.blindNotice")), t.push(
    X("evm.type", { type: e.type }),
    e.to === null ? X("evm.contractCreation") : X("evm.to", { to: e.to }),
    X("evm.value", { value: e.value }),
    X("evm.nonce", { value: e.nonce }),
    X("evm.gas", { value: e.gas })
  ), e.gasPrice !== void 0 && t.push(X("evm.gasPrice", { value: e.gasPrice })), e.maxFeePerGas !== void 0 && t.push(X("evm.maxFeePerGas", { value: e.maxFeePerGas })), e.maxPriorityFeePerGas !== void 0 && t.push(X("evm.maxPriorityFeePerGas", { value: e.maxPriorityFeePerGas })), e.decoded) {
    t.push(X("evm.call", { call: `${O5[e.decoded.call]} ${e.decoded.signature}` }));
    for (const n of e.decoded.arguments) t.push(`  ${n.name} (${n.type}): ${n.value}`);
  }
  return t.push(
    e.selector === null ? X("evm.selectorNone") : X("evm.selector", { selector: e.selector }),
    e.calldata === "0x" ? X("evm.calldataNone") : X("evm.calldata", { bytes: e.calldataBytes, calldata: e.calldata })
  ), t.join(`
`);
}
function F5(e) {
  Vt(e);
  const t = ki(e), n = {
    "evm-transaction": ["kind", "chainId", "unsignedTransaction", "digestAlgorithm", "digest"],
    "eip-712-typed-data": ["kind", "typedData", "digestAlgorithm", "digest"],
    "avault-agent-operation": ["kind", "canonicalPreimage", "digestAlgorithm", "digest"],
    "bitcoin-taproot-keypath-v1": ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"]
  }, r = Object.hasOwn(n, e.kind) ? n[e.kind] : void 0;
  if (!r) throw new Error("unsupported signing context");
  if (hd(t, new Set(r), "signing context"), typeof e.digest != "string" || !/^(?:0x)?[0-9a-fA-F]{64}$/.test(e.digest))
    throw new Error("signing context digest must be 32 bytes");
  switch (e.kind) {
    case "evm-transaction": {
      if (e.digestAlgorithm !== "keccak256") throw new Error("unsupported EVM digest algorithm");
      const i = ki(e.unsignedTransaction);
      hd(i, L5, "EVM transaction"), N5(e, i), mb(i);
      const o = D5(i), s = e5(o), a = pd(e.digest, sn(s)), c = M5(i, o, s);
      if (w5(s) !== c.type) throw new Error("EVM transaction type does not match its serialization");
      return {
        digest: a,
        challenge: Et(a),
        display: K5(c),
        evm: c
      };
    }
    case "eip-712-typed-data": {
      if (e.digestAlgorithm !== "eip712") throw new Error("unsupported EIP-712 digest algorithm");
      const i = ki(e.typedData);
      hd(i, H5, "EIP-712 typed data");
      const o = ki(i.domain);
      if (o.chainId === void 0 || o.verifyingContract === void 0)
        throw new Error("EIP-712 domain must include chainId and verifyingContract");
      const s = pd(e.digest, f5(i));
      return {
        digest: s,
        challenge: Et(s),
        display: [
          "EIP-712 typed data",
          `domain.chainId: ${la(o.chainId)}`,
          `domain.verifyingContract: ${la(o.verifyingContract)}`,
          `domain: ${zi(o)}`,
          `types: ${zi(ki(i.types))}`,
          `primaryType: ${la(i.primaryType)}`,
          `message: ${zi(ki(i.message))}`
        ].join(`
`),
        typedData: i
      };
    }
    case "avault-agent-operation": {
      if (e.digestAlgorithm !== "avault-operation-hash-v1") throw new Error("unsupported avault digest algorithm");
      if (typeof e.canonicalPreimage != "string" || !e.canonicalPreimage.startsWith(qp) || e.canonicalPreimage.slice(qp.length).trim().length === 0)
        throw new Error("canonical preimage must start with avault-agent-operation:v1\\n followed by operation text; recreate the request");
      const i = pd(e.digest, Mk(ce(new TextEncoder().encode(e.canonicalPreimage))));
      return {
        digest: i,
        challenge: Et(i),
        display: ["Avault agent operation", e.canonicalPreimage].join(`
`)
      };
    }
    case "bitcoin-taproot-keypath-v1": {
      const i = gb(e, e.digest);
      return {
        digest: i.digest,
        challenge: Et(i.digest),
        display: i.display
      };
    }
    default:
      throw new Error("unsupported signing context");
  }
}
function ua(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) return;
  const t = e.messageHex;
  if (typeof t == "string")
    try {
      Yy(t);
    } catch {
      throw new m("invalid_payload", "signing messageHex exceeds the 1 MiB decoded limit");
    }
}
function $c(e) {
  if (ua(e), Vt(e), !e || typeof e != "object" || Array.isArray(e)) throw new m("invalid_payload", "Solana signing context must be an object");
  const t = e;
  if (t.kind !== "solana-transaction-v1" || Object.keys(t).some((n) => n !== "kind" && n !== "messageHex") || typeof t.messageHex != "string" || t.messageHex.length === 0 || t.messageHex.length % 2 !== 0 || !/^[0-9a-f]+$/.test(t.messageHex))
    throw new m("invalid_payload", "Solana context requires only kind and nonempty lowercase even messageHex; no digest alias");
  return { kind: "solana-transaction-v1", messageHex: t.messageHex };
}
function j5(e, t, n) {
  if (n.kind !== "keypair" || !n.publicKey) throw new Error("protected signing requires a keypair protected record");
  const r = Dn(n.curve);
  if (e === jo || t.kind === "solana-transaction-v1" || r === "ed25519") {
    if (e !== jo || t.kind !== "solana-transaction-v1" || r !== "ed25519")
      throw new m("invalid_payload", "Ed25519 signing requires an Ed25519 record, ed25519 scheme and Solana context together");
    $c(t);
  }
}
const hs = 1048576, V5 = ["bitcoin-p2pkh-v1", "bitcoin-p2wpkh-v1"];
function rt(e, t, n, r) {
  if (typeof e != "string" || e.length === 0 || e.length > t * 2 || e.length % 2 || r !== void 0 && e.length !== r * 2) throw new m("invalid_payload", `${n} has an invalid hexadecimal size`);
  for (let i = 0; i < e.length; i++) {
    const o = e.charCodeAt(i);
    if (!(o >= 48 && o <= 57) && !(o >= 97 && o <= 102)) throw new m("invalid_payload", `${n} must be lowercase hexadecimal`);
  }
  return e;
}
const Gp = 524288, q5 = 4718592, W5 = 2162688;
function $e(e) {
  throw new m("invalid_payload", `Bitcoin resource limit: ${e}`);
}
function he(e, t) {
  if (!(!e || typeof e != "object"))
    return Object.getOwnPropertyDescriptor(e, t)?.value;
}
function tc(e, t) {
  return !!e && typeof e == "object" && Object.hasOwn(e, t);
}
function G5(e) {
  return V5.includes(he(e, "kind")) || tc(he(e, "prevout"), "parentTransaction");
}
function bb(e, t) {
  if (!e || typeof e != "object") return;
  const n = he(e, "prevout");
  tc(n, "parentTransaction") && (rt(he(n, "parentTransaction"), hs, "parentTransaction"), t.set(n, "parentTransaction"));
  const r = he(e, "unsignedTransaction");
  r !== void 0 && rt(r, 137, "unsignedTransaction");
  const i = he(e, "digest");
  i !== void 0 && rt(i, 32, "digest", 32);
  const o = he(n, "txid");
  o !== void 0 && rt(o, 32, "parent txid", 32);
  const s = he(n, "scriptPubKey");
  s !== void 0 && rt(s, 25, "prevout script");
}
function Ku(e, t, n, r = 2) {
  let i = 0, o = 0, s = 0, a = 0, c = 0;
  const d = /* @__PURE__ */ new Set();
  function u(p, h = !1) {
    i += p, h || (o += p), (i > n || o > Gp) && $e("canonical byte budget exceeded");
  }
  function l(p, h = !1) {
    p.length > (h ? hs * 2 : Gp) && $e("string size exceeded"), u(2);
    for (let w = 0; w < p.length; w++) {
      const y = p.charCodeAt(w);
      let b;
      if (y === 34 || y === 92 || y === 8 || y === 9 || y === 10 || y === 12 || y === 13) b = 2;
      else if (y < 32) b = 6;
      else if (y < 128) b = 1;
      else if (y < 2048) b = 2;
      else if (y >= 55296 && y <= 56319) {
        const g = p.charCodeAt(++w);
        g >= 56320 && g <= 57343 || $e("unpaired Unicode surrogate"), b = 4;
      } else
        y >= 56320 && y <= 57343 && $e("unpaired Unicode surrogate"), b = 3;
      u(b, h);
    }
  }
  const f = [{ value: e, depth: 0 }];
  for (; f.length; ) {
    const p = f.pop();
    if ("exit" in p) {
      d.delete(p.exit);
      continue;
    }
    (++s > 4096 || p.depth > 16) && $e("node/depth budget exceeded");
    const h = p.value;
    if (h === null) {
      u(4);
      continue;
    }
    if (typeof h == "boolean") {
      u(h ? 4 : 5);
      continue;
    }
    if (typeof h == "number") {
      Number.isSafeInteger(h) || $e("numbers must be safe integers"), u(String(h).length);
      continue;
    }
    if (typeof h == "string") {
      p.proof && (++a > r || (c += h.length) > 4194304) && $e("proof-copy budget exceeded"), l(h, p.proof);
      continue;
    }
    (!h || typeof h != "object") && $e("only JSON values are permitted"), d.has(h) && $e("cyclic structure");
    const w = Array.isArray(h);
    !w && Object.getPrototypeOf(h) !== Object.prototype && Object.getPrototypeOf(h) !== null && $e("only plain JSON objects are permitted"), w && h.length > 2048 && $e("array size/shape exceeded"), d.add(h), f.push({ exit: h });
    const y = Reflect.ownKeys(h);
    if (w) {
      y.length !== h.length + 1 && $e("array size/shape exceeded"), u(2 + Math.max(0, h.length - 1));
      for (let b = h.length - 1; b >= 0; b--) {
        const g = Object.getOwnPropertyDescriptor(h, String(b));
        (!g || !("value" in g) || !g.enumerable) && $e("array accessors/holes are not JSON"), f.push({ value: g.value, depth: p.depth + 1 });
      }
    } else {
      y.length > 128 && $e("object field budget exceeded");
      const b = [];
      for (const g of y) {
        typeof g != "string" && $e("symbol fields are not JSON");
        const v = Object.getOwnPropertyDescriptor(h, g);
        (!("value" in v) || !v.enumerable) && $e("accessor/nonenumerable fields are not JSON"), b.push([g, v.value]);
      }
      u(2 + Math.max(0, b.length - 1));
      for (const [g, v] of b) {
        l(g), u(1), g === "parentTransaction" && t.get(h) !== g && $e("additional embedded proof copy");
        const O = t.get(h) === g;
        O && typeof v != "string" && $e("proof must be a string"), f.push({ value: v, depth: p.depth + 1, proof: O });
      }
    }
  }
}
function vb(e) {
  const t = /* @__PURE__ */ new Map();
  bb(e, t), Ku(e, t, he(e, "kind") === "bitcoin-p2wpkh-v1" ? 4096 : W5);
}
function Z5(e) {
  const t = he(he(e, "context"), "release"), n = he(e, "delivery"), r = he(he(n, "operation_context"), "release"), i = [he(e, "signingContext"), he(e, "signing_context"), he(t, "signingContext"), he(n, "signing_context"), he(r, "signingContext")];
  if (!i.some(G5)) return;
  tc(e, "signingContext") && tc(e, "signing_context") && $e("multiple direct context aliases");
  const o = /* @__PURE__ */ new Map();
  for (const a of i) bb(a, o);
  const s = he(he(e, "material"), "envelope");
  if (s && typeof s == "object") {
    const a = Reflect.ownKeys(s);
    a.length > 128 && $e("material envelope field budget exceeded");
    for (const c of a) {
      const d = Object.getOwnPropertyDescriptor(s, c)?.value;
      typeof d == "string" && d.length > 262144 && $e("material envelope string exceeded");
    }
  }
  Ku(e, o, q5);
  for (const a of i) a !== void 0 && vb(a);
}
const Y5 = ["review.kind.bitcoinLegacyTransfer", "review.kind.bitcoinNativeTransfer"], X5 = 2621440;
function xb(e) {
  const t = he(e, "review");
  if (!Y5.includes(he(t, "kind"))) return;
  const n = he(t, "details"), r = /* @__PURE__ */ new Map();
  if (Array.isArray(n) && n.length <= 16)
    for (let i = 0; i < n.length; i++) {
      const o = he(he(n, String(i)), "fields");
      if (!(!Array.isArray(o) || o.length > 512))
        for (let s = 0; s < o.length; s++) {
          const a = he(o, String(s));
          he(a, "label") === "review.field.parentTransaction" && (rt(he(a, "value"), hs, "parentTransaction"), r.set(a, "value"));
        }
    }
  Ku(e, r, X5, 1);
}
function Ir(e) {
  if (!e || typeof e != "object") return !1;
  const t = e.kind;
  return t === "bitcoin-p2pkh-v1" || t === "bitcoin-p2wpkh-v1";
}
function pe(e) {
  throw new m("invalid_payload", e);
}
function Zp(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && pe(`${t} must be an object`), e;
}
function Yp(e, t, n) {
  (Object.keys(e).length !== t.length || t.some((r) => !Object.hasOwn(e, r))) && pe(`${n} has unsupported or missing fields`);
}
function Xp(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < t || e > n) && pe(`${r} is outside its integer range`), e;
}
function Pi(e) {
  return ce(ce(e));
}
function al(e) {
  return Z(Pi(e).reverse());
}
function Fu(e) {
  rt(e, 33, "selected public key", 33), /^(02|03)/.test(e) || pe("selected public key must be compressed secp256k1");
  const t = Fe(e);
  try {
    fe.Point.fromBytes(t).assertValidity();
  } catch {
    pe("selected public key is not a secp256k1 point");
  }
  return t;
}
function Ys(e) {
  const t = sl(Fu(e));
  return {
    p2pkh: Se(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    p2wpkh: Se(new Uint8Array([0, 20]), t),
    p2tr: Se(new Uint8Array([81, 32]), xg(e))
  };
}
function J5(e) {
  const t = rt(e, hs, "parentTransaction"), n = Fe(t);
  let r = 0;
  function i(f) {
    (!Number.isSafeInteger(f) || f < 0 || f > n.length - r) && pe("funding transaction is truncated");
    const p = n.subarray(r, r + f);
    return r += f, p;
  }
  function o(f) {
    const p = i(f);
    let h = 0n;
    for (let w = 0; w < f; w++) h |= BigInt(p[w]) << BigInt(w * 8);
    return h;
  }
  function s(f, p) {
    const h = i(1)[0], w = h < 253 ? BigInt(h) : o(h === 253 ? 2 : h === 254 ? 4 : 8);
    return (h === 253 && w < 253n || h === 254 && w < 65536n || h === 255 && w < 4294967296n) && pe(`funding ${p} has a nonminimal CompactSize`), (w > BigInt(Number.MAX_SAFE_INTEGER) || w > BigInt(f)) && pe(`funding ${p} exceeds its bound`), Number(w);
  }
  i(4);
  const a = s(128, "input count");
  a === 0 && pe("funding transaction must have 1..128 inputs, without witness serialization");
  for (let f = 0; f < a; f++)
    i(36), i(s(1e4, "input script length")), i(4);
  const c = s(128, "output count");
  c === 0 && pe("funding transaction must have 1..128 outputs");
  const d = [];
  let u = 0n;
  for (let f = 0; f < c; f++) {
    const p = o(8);
    u += p, (p > eo || u > eo) && pe("funding output amount/total exceeds the Bitcoin money range");
    const h = i(s(1e4, "output script length"));
    d.push({ amountSats: p, scriptPubKey: h });
  }
  i(4), r !== n.length && pe("funding transaction has trailing bytes or witnesses");
  const l = Pi(n);
  return { raw: n, outputs: d, hash: l, txid: Z(l.slice().reverse()) };
}
function Q5(e, t) {
  vb(e);
  const n = Zp(e, "Bitcoin signingContext"), r = Zp(n.prevout, "Bitcoin prevout");
  Object.hasOwn(r, "parentTransaction") && rt(r.parentTransaction, hs, "parentTransaction"), Yp(n, ["kind", "addressType", "network", "unsignedTransaction", "prevout", "sighashType", "digestAlgorithm", "digest"], "Bitcoin signingContext");
  const i = n.kind === "bitcoin-p2pkh-v1";
  return (!i && n.kind !== "bitcoin-p2wpkh-v1" || n.addressType !== (i ? "p2pkh" : "p2wpkh") || n.digestAlgorithm !== (i ? "bitcoin-legacy-sighash-all" : "bitcoin-bip143-sighash-all") || n.sighashType !== 1) && pe("Bitcoin context kind/type/algorithm/SIGHASH_ALL mismatch"), lb.includes(n.network) || pe("Bitcoin network is invalid"), rt(n.unsignedTransaction, 137, "unsignedTransaction"), rt(n.digest, 32, "digest", 32), n.digest !== t && pe("Bitcoin context digest differs from request digest"), Yp(r, i ? ["parentTransaction", "txid", "vout", "amountSats", "scriptPubKey"] : ["amountSats", "scriptPubKey"], "Bitcoin prevout"), Xp(r.amountSats, 1, Number(eo), "prevout amount"), rt(r.scriptPubKey, i ? 25 : 22, "prevout script", i ? 25 : 22), i && (rt(r.txid, 32, "parent txid", 32), Xp(r.vout, 0, 4294967295, "prevout vout")), n;
}
function e6(e) {
  return Se(...e.outputs.map((t) => Se(ec(t.amountSats), new Uint8Array([t.scriptPubKey.length]), t.scriptPubKey)));
}
function t6(e, t, n, r) {
  t !== "p2pkh" && t !== "p2wpkh" && pe("unsupported ECDSA Bitcoin type");
  const i = Se(e.prevoutHashLe, et(e.prevoutIndex)), o = Se(new Uint8Array([r.length]), r), s = e6(e), a = t === "p2pkh" ? Se(et(2), new Uint8Array([1]), i, o, et(e.sequence), new Uint8Array([e.outputs.length]), s, et(e.locktime), et(1)) : Se(et(2), Pi(i), Pi(et(e.sequence)), i, o, ec(n), et(e.sequence), Pi(s), et(e.locktime), et(1));
  return Z(Pi(a));
}
function n6(e, t) {
  return e === "p2pkh" ? { min: t + 44, max: t + 107 } : { min: Math.ceil((4 * t + 47) / 4), max: Math.ceil((4 * t + 110) / 4) };
}
function kb(e, t, n) {
  const r = 100n * e / BigInt(n), i = (100n * e + BigInt(t) - 1n) / BigInt(t), o = (s) => `${s / 100n}.${(s % 100n).toString().padStart(2, "0")}`;
  return { lo100: r, hi100: i, lower: o(r), upper: o(i) };
}
function Sb(e, t, n) {
  return e <= 0n && pe("transaction fee must be positive"), e > 10000n * BigInt(n) && pe("transaction fee exceeds the conservative 10,000 sat/vB ceiling"), e > 100n * BigInt(n) || 100n * e > 2n * t;
}
function Eb(e, t, n, r) {
  const i = Q5(e, t), o = hb(i.unsignedTransaction), s = Ys(n), a = s[i.addressType];
  let c;
  if (i.kind === "bitcoin-p2pkh-v1") {
    const g = i.prevout;
    c = J5(g.parentTransaction), (!Di(o.prevoutHashLe, c.hash) || g.txid !== c.txid || g.vout !== o.prevoutIndex || g.vout >= c.outputs.length) && pe("Legacy parent txid/outpoint/vout mismatch");
    const v = c.outputs[g.vout];
    (v.amountSats <= 0n || v.amountSats !== BigInt(g.amountSats) || Z(v.scriptPubKey) !== g.scriptPubKey) && pe("Legacy selected parent amount/script mismatch");
  }
  i.prevout.scriptPubKey !== Z(a) && pe("prevout script does not match the selected key/type");
  const d = t6(o, i.addressType, BigInt(i.prevout.amountSats), s.p2pkh);
  d !== i.digest && pe("Bitcoin digest differs from independently computed SIGHASH_ALL");
  const u = r ?? { p2pkh: n, p2wpkh: n, p2tr: n };
  u[i.addressType] !== n && pe("selected BTC purpose point differs from selected key");
  const l = r ? [Ys(u.p2pkh).p2pkh, Ys(u.p2wpkh).p2wpkh, Ys(u.p2tr).p2tr] : Object.values(s), f = o.outputs.flatMap((g, v) => l.some((O) => Di(O, g.scriptPubKey)) ? [v] : []);
  f.length > 1 && pe("transaction must not have more than one same-key/account return OUTPUT");
  const p = BigInt(i.prevout.amountSats), h = p - o.outputs.reduce((g, v) => g + v.amountSats, 0n), w = n6(i.addressType, o.raw.length), y = Sb(h, p, w.min), b = f.length ? o.outputs[f[0]].amountSats : 0n;
  return {
    context: i,
    transaction: o,
    digest: d,
    publicKey: n,
    facts: {
      network: i.network,
      addressType: i.addressType,
      spendingAddress: is(i.network, a),
      inputTxid: Z(o.prevoutHashLe.slice().reverse()),
      inputVout: o.prevoutIndex,
      inputAmountSats: p,
      prevoutScriptPubKey: i.prevout.scriptPubKey,
      scriptCode: Z(s.p2pkh),
      serializedScriptCode: `19${Z(s.p2pkh)}`,
      outputs: o.outputs.map((g, v) => ({ index: v, address: is(i.network, g.scriptPubKey), kind: g.kind, amountSats: g.amountSats, scriptPubKey: Z(g.scriptPubKey), returned: f.includes(v) })),
      feeSats: h,
      vsize: w,
      rate: kb(h, w.min, w.max),
      highFeeWarning: y,
      returnedSats: b,
      netLeavingSats: p - b,
      sequence: o.sequence,
      signalsRbf: o.sequence === 4294967293,
      locktime: o.locktime,
      unsignedTransaction: i.unsignedTransaction,
      unsignedTemplateHash: al(o.raw),
      ...c ? { parent: { transaction: i.kind === "bitcoin-p2pkh-v1" ? i.prevout.parentTransaction : "", txid: c.txid, byteLength: c.raw.length } } : {}
    }
  };
}
function r6(e, t, n) {
  const r = rt(e, 71, "DER signature");
  r.length < 16 && pe("DER signature must be 8..71 bytes"), rt(t, 32, "digest", 32);
  const i = Fu(n), o = Fe(r);
  try {
    const s = fe.Signature.fromBytes(o, "der");
    (s.r <= 0n || s.s <= 0n || s.hasHighS() || !Di(s.toBytes("der"), o) || !fe.verify(o, Fe(t), i, { prehash: !1, lowS: !0, format: "der" })) && pe("invalid strict low-S DER signature for selected point/digest");
  } catch {
    pe("invalid strict low-S DER signature for selected point/digest");
  }
  return o;
}
function i6(e, t, n, r, i) {
  const o = Eb(e, t, n, i), s = r6(r, o.digest, n), a = o.transaction, c = Fu(n), d = Se(s, new Uint8Array([1]));
  let u, l;
  if (o.context.addressType === "p2pkh") {
    const h = Se(new Uint8Array([d.length]), d, new Uint8Array([33]), c);
    u = Se(a.raw.subarray(0, 41), new Uint8Array([h.length]), h, a.raw.subarray(42)), l = 4 * u.length, u.length !== a.raw.length + s.length + 36 && pe("Legacy signed size closure failed");
  } else {
    const h = Se(new Uint8Array([2, d.length]), d, new Uint8Array([33]), c);
    u = Se(a.raw.subarray(0, 4), new Uint8Array([0, 1]), a.raw.subarray(4, a.raw.length - 4), h, a.raw.subarray(a.raw.length - 4)), l = 3 * a.raw.length + u.length, l !== 4 * a.raw.length + s.length + 39 && pe("Native signed weight closure failed");
  }
  const f = Math.ceil(l / 4);
  (f < o.facts.vsize.min || f > o.facts.vsize.max) && pe("signed vsize is outside its conservative range");
  const p = Sb(o.facts.feeSats, o.facts.inputAmountSats, f);
  return {
    signature: Z(s),
    signedTransaction: Z(u),
    weight: l,
    vsize: f,
    txid: al(o.context.addressType === "p2wpkh" ? a.raw : u),
    wtxid: al(u),
    feeSats: o.facts.feeSats,
    rate: kb(o.facts.feeSats, f, f),
    highFeeWarning: p || o.facts.highFeeWarning
  };
}
const fa = Object.freeze({
  // The source now includes authenticated fresh-UV/key proof and one-sign local
  // closure for BOTH new kinds. Release/pin registry enablement remains separate.
  ordinaryInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  hdInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  ecdsaReturnTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"])
});
function o6(e = fa) {
  return ["p2pkh", "p2wpkh", "p2tr"].every((t) => e.ordinaryInputTypes.includes(t));
}
const Ab = "11111111111111111111111111111111", _b = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", s6 = "SysvarRecentB1ockHashes11111111111111111111", a6 = 2, c6 = 4, d6 = 3, l6 = 12;
function Cn(e) {
  return { decoded: null, undecodedReason: e };
}
function Ib(e, t) {
  let n = 0n;
  for (let r = 7; r >= 0; r -= 1) n = n << 8n | BigInt(e[t + r]);
  return n.toString();
}
function ju(e) {
  const t = [];
  for (const n of e) {
    if (n.source !== "static") return null;
    t.push(n.address);
  }
  return t;
}
function u6(e, t) {
  const n = t.length >= 4 ? (t[0] | t[1] << 8 | t[2] << 16 | t[3] << 24) >>> 0 : -1;
  return n === a6 && t.length === 12 ? f6(e, t) : n === c6 && t.length === 4 ? p6(e) : Cn("unsupported_instruction");
}
function f6(e, t) {
  if (e.length !== 2) return Cn("unsupported_instruction");
  const n = ju(e);
  if (!n) return Cn("unresolved_account");
  const [r, i] = n;
  return { decoded: { kind: "system-transfer", source: r, destination: i, lamports: Ib(t, 4) }, undecodedReason: null };
}
function p6(e) {
  if (e.length !== 3) return Cn("unsupported_instruction");
  const t = ju(e);
  if (!t) return Cn("unresolved_account");
  const [n, r, i] = t;
  return r !== s6 ? Cn("unsupported_instruction") : { decoded: { kind: "system-advance-nonce", nonceAccount: n, recentBlockhashesSysvar: r, nonceAuthority: i }, undecodedReason: null };
}
function h6(e, t) {
  const n = t.length === 9 && t[0] === d6 && e.length === 3, r = t.length === 10 && t[0] === l6 && e.length === 4;
  if (!n && !r) return Cn("unsupported_instruction");
  const i = ju(e);
  if (!i) return Cn("unresolved_account");
  const o = Ib(t, 1);
  if (n) {
    const [u, l, f] = i;
    return { decoded: { kind: "spl-transfer", sourceTokenAccount: u, destinationTokenAccount: l, authority: f, amount: o }, undecodedReason: null };
  }
  const [s, a, c, d] = i;
  return {
    decoded: { kind: "spl-transfer-checked", sourceTokenAccount: s, mint: a, destinationTokenAccount: c, authority: d, amount: o, decimals: t[9] },
    undecodedReason: null
  };
}
function y6(e, t, n) {
  return e === Ab ? u6(t, n) : e === _b ? h6(t, n) : Cn("unsupported_program");
}
const w6 = 32, yd = 512, mo = 256, Jp = 8, Tb = 3, Bb = /* @__PURE__ */ new Map([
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
]), Pb = /* @__PURE__ */ new Set(["1", "10", "8453", "42161", "11155111", "11155420", "84532", "421614"]);
function $b(e) {
  return Bb.has(e) ? [] : ["review.note.unknownChain"];
}
function Ob(e) {
  const t = Bb.get(e);
  return t === void 0 ? e : `${e} · ${t}`;
}
function nc(e) {
  return typeof e == "object" && e !== null && !Array.isArray(e);
}
function Cb(e) {
  if (typeof e == "bigint") return e;
  if (typeof e != "string" && typeof e != "number" && typeof e != "boolean" && !Array.isArray(e)) return null;
  try {
    return BigInt(e);
  } catch {
    return null;
  }
}
function vr(e, t) {
  if (/^u?int\d*$/.test(e)) {
    const n = Cb(t);
    return n === null ? JSON.stringify(t) ?? String(t) : n.toString();
  }
  return typeof t == "string" ? t : JSON.stringify(t) ?? String(t);
}
class Qp extends Error {
}
function rc(e, t, n, r, i, o) {
  if (i > w6) {
    o.omitted += 1;
    return;
  }
  const s = e[t];
  if (s !== void 0) {
    if (!Object.hasOwn(e, t) || !Array.isArray(s) || n === null || n === void 0) throw new Qp(r);
    const a = Object(n), c = new Set(s.map((d) => d.name));
    for (const d of s) rc(e, d.type, a[d.name], r ? `${r}.${d.name}` : d.name, i + 1, o);
    if (typeof n == "object")
      for (const d of Object.keys(n)) c.has(d) || o.uncovered.push(r ? `${r}.${d}` : d);
    return;
  }
  if (t !== "bytes" && t !== "string" && t.endsWith("]")) {
    if (!Array.isArray(n)) throw new Qp(r);
    const a = t.slice(0, t.lastIndexOf("["));
    n.length === 0 && o.covered.push({ path: r, type: t, value: "[]" }), n.forEach((c, d) => rc(e, a, c, `${r}[${d}]`, i + 1, o));
    return;
  }
  o.covered.push({ path: r, type: t, value: vr(t, n) });
}
function g6(e, t) {
  const n = /* @__PURE__ */ new Set(), r = (i) => {
    const o = /^\w*/.exec(i)[0];
    if (!(n.has(o) || !e[o])) {
      n.add(o);
      for (const s of e[o]) r(s.type);
    }
  };
  return r(t), n;
}
const Rb = [["token", "address"], ["amount", "uint160"], ["expiration", "uint48"], ["nonce", "uint48"]], Ub = [["token", "address"], ["amount", "uint256"]], m6 = { primaryType: "Permit", types: { Permit: [["owner", "address"], ["spender", "address"], ["value", "uint256"], ["nonce", "uint256"], ["deadline", "uint256"]] } }, b6 = { primaryType: "PermitSingle", types: { PermitSingle: [["details", "PermitDetails"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: Rb } }, v6 = { primaryType: "PermitBatch", types: { PermitBatch: [["details", "PermitDetails[]"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: Rb } }, x6 = {
  primaryType: "PermitTransferFrom",
  types: { PermitTransferFrom: [["permitted", "TokenPermissions"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: Ub }
}, k6 = {
  primaryType: "PermitBatchTransferFrom",
  types: { PermitBatchTransferFrom: [["permitted", "TokenPermissions[]"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: Ub }
};
function bo(e, t, n) {
  if (t !== n.primaryType) return !1;
  const r = g6(e, t), i = Object.keys(n.types);
  return r.size !== i.length || !i.every((o) => r.has(o)) ? !1 : i.every((o) => {
    const s = e[o], a = n.types[o];
    return Array.isArray(s) && s.length === a.length && s.every((c, d) => c.name === a[d][0] && c.type === a[d][1]);
  });
}
const eh = (1n << 256n) - 1n, S6 = (1n << 160n) - 1n;
function wd(e, t, n, r, i) {
  const o = Cb(t), s = o === n;
  return {
    field: {
      label: e,
      ...i === void 0 ? {} : { index: i },
      value: o === null ? vr("string", t) : o.toString(),
      ...s ? { shownAs: r, notes: ["review.note.exactInDetails"] } : { notes: ["review.note.rawTokenUnits"] }
    },
    isMax: s
  };
}
function Or(e) {
  return typeof e == "string" ? e : vr("string", e);
}
function gd(e, t, n) {
  return { label: e, value: vr("uint256", t), time: "unix-seconds", notes: [n] };
}
function th(e) {
  const t = e.filter((o) => o.isMax), n = e.filter((o) => !o.isMax), r = n.slice(0, Math.max(0, Tb - t.length)), i = n.length - r.length;
  return {
    rows: [
      ...[...t, ...r].flatMap((o) => o.rows()),
      ...i > 0 ? [{ label: "review.field.moreTokens", value: "", notes: [{ key: "review.note.moreEntriesInDetails", count: i }] }] : []
    ],
    maxima: t.length
  };
}
function nh(e, t, n, r) {
  return t.maxima <= Tb ? [e, ...t.rows, r] : [
    e,
    { label: "review.field.maxEntries", value: String(t.maxima), notes: [{ key: "review.note.ofEntries", count: n }] },
    r,
    ...t.rows
  ];
}
function E6(e, t, n) {
  const r = ["review.warning.tokenAuthorization"];
  if (bo(e, t, m6)) {
    const s = wd("review.field.permitAmount", n.value, eh, "review.value.unlimited");
    return {
      kind: "review.kind.erc2612Permit",
      warnings: s.isMax ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: [
        { label: "review.field.spender", value: Or(n.spender), elide: !0 },
        s.field,
        gd("review.field.permitDeadline", n.deadline, "review.note.permitDeadline")
      ],
      identity: [
        { label: "review.field.permitOwner", value: Or(n.owner), elide: !0 },
        { label: "review.field.permitNonce", value: vr("uint256", n.nonce) }
      ]
    };
  }
  const i = bo(e, t, b6);
  if (i || bo(e, t, v6)) {
    const s = i ? [n.details] : Array.isArray(n.details) ? n.details : [], a = th(s.map((c, d) => {
      const u = nc(c) ? c : {}, l = wd("review.field.permitTokenAmount", u.amount, S6, "review.value.unlimited", d + 1);
      return {
        isMax: l.isMax,
        rows: () => [
          l.field,
          { label: "review.field.permitToken", index: d + 1, value: Or(u.token), elide: !0 },
          { label: "review.field.permitExpiration", index: d + 1, value: vr("uint48", u.expiration), notes: ["review.note.permit2Expiration"] }
        ]
      };
    }));
    return {
      kind: "review.kind.permit2Allowance",
      warnings: a.maxima > 0 ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: nh(
        { label: "review.field.spender", value: Or(n.spender), elide: !0 },
        a,
        s.length,
        gd("review.field.signatureDeadline", n.sigDeadline, "review.note.signatureDeadline")
      ),
      identity: []
    };
  }
  const o = bo(e, t, x6);
  if (o || bo(e, t, k6)) {
    const s = o ? [n.permitted] : Array.isArray(n.permitted) ? n.permitted : [], a = th(s.map((c, d) => {
      const u = nc(c) ? c : {}, l = wd("review.field.permitTokenAmount", u.amount, eh, "review.value.maximumOneTime", d + 1);
      return {
        isMax: l.isMax,
        rows: () => [l.field, { label: "review.field.permitToken", index: d + 1, value: Or(u.token), elide: !0 }]
      };
    }));
    return {
      kind: "review.kind.permit2Transfer",
      warnings: a.maxima > 0 ? ["review.warning.oneTimeTransfer", "review.warning.maximumOneTimeTransfer"] : ["review.warning.oneTimeTransfer"],
      summary: nh(
        // The Permit2 contract signs msg.sender as the spender; this is the value in the message.
        { label: "review.field.spender", value: Or(n.spender), elide: !0 },
        a,
        s.length,
        gd("review.field.permitDeadline", n.deadline, "review.note.signatureDeadline")
      ),
      identity: [{ label: "review.field.permitNonce", value: vr("uint256", n.nonce) }]
    };
  }
  return null;
}
function Lb(e) {
  return e.length <= yd ? { name: e } : { name: `${e.slice(0, yd / 2)} … ${e.slice(-yd / 4)}`, notes: ["review.note.pathShortened"] };
}
function md(e) {
  const { name: t, notes: n } = Lb(`${e.path} (${e.type})`);
  return { label: "review.field.typedField", name: t, value: e.value, ...n ? { notes: n } : {} };
}
function A6(e, t) {
  const n = e, r = nc(n.domain) ? n.domain : {}, i = n.types, o = {
    EIP712Domain: ob({ domain: r }),
    ...i
  }, s = mr(t.publicKey).eth;
  if (!s) throw new Error("EIP-712 review requires a secp256k1 signing key");
  const a = { covered: [], uncovered: [], omitted: 0 };
  rc(o, "EIP712Domain", r, "domain", 0, a);
  const c = a.covered, d = a.uncovered, u = new Set(o.EIP712Domain.map((U) => U.name)), l = (U, L) => {
    if (!Object.hasOwn(r, U)) return [];
    const $ = u.has(U), N = o.EIP712Domain.find((S) => S.name === U), M = $ && N ? vr(N.type, r[U]) : Or(r[U]);
    return [{
      label: L,
      value: U === "chainId" ? Ob(M) : M,
      notes: [...U === "chainId" ? $b(M) : [], ...$ ? [] : ["review.note.notInTypedHash"]]
    }];
  }, f = n.primaryType !== "EIP712Domain", p = nc(n.message) ? n.message : {}, h = { covered: [], uncovered: d, omitted: 0 };
  f ? rc(o, n.primaryType, n.message, "", 0, h) : n.message !== void 0 && d.push("message");
  const w = h.covered, y = a.omitted + h.omitted;
  let b = null;
  try {
    b = f ? E6(o, n.primaryType, p) : null;
  } catch {
    b = null;
  }
  const g = w.slice(0, Jp).map((U) => U.type === "address" ? { ...md(U), elide: !0 } : md(U)), v = Math.max(0, w.length - Jp) + y;
  v > 0 && g.push({ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInstructionsInDetails", count: v }] });
  const O = (U, L = 0) => {
    const $ = Math.max(0, U.length - mo) + L;
    return [
      ...U.slice(0, mo).map(md),
      ...$ > 0 ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: $ }] }] : []
    ];
  }, T = JSON.stringify(n, null, 2), C = [
    { title: "review.group.typedDomain", fields: O(c, a.omitted) },
    ...f ? [{ title: "review.group.typedMessage", fields: O(w, h.omitted) }] : [],
    ...d.length > 0 ? [{
      title: "review.group.notInTypedHash",
      fields: [
        ...d.slice(0, mo).map((U) => {
          const L = Lb(U);
          return { label: "review.field.typedField", name: L.name, value: "", notes: ["review.note.notInTypedHash", ...L.notes ?? []] };
        }),
        ...d.length > mo ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: d.length - mo }] }] : []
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
        { label: "review.field.typedData", value: T, notes: [{ key: "review.note.bytes", count: new TextEncoder().encode(T).length }], raw: !0 }
      ]
    }
  ];
  return {
    kind: b?.kind ?? "review.kind.eip712",
    signer: { label: "review.field.signingAddress", value: s, elide: !0 },
    // What the signature grants first, then where it applies, then who; the signer last.
    summary: [
      ...b ? b.summary : g,
      ...d.length > 0 ? [{ label: "review.field.notInTypedHash", value: "", notes: [{ key: "review.note.fieldsOutsideHash", count: d.length }] }] : [],
      ...l("chainId", "review.field.chainId"),
      ...l("name", "review.field.domainName"),
      ...l("verifyingContract", "review.field.verifyingContract").map((U) => ({ ...U, elide: !0 })),
      { label: "review.field.primaryType", value: n.primaryType, ...f ? {} : { notes: ["review.note.messageNotHashed"] } },
      ...b ? b.identity : []
    ],
    // Every hashed value is shown; nothing is blind.
    undecoded: !1,
    ...b ? { warnings: b.warnings } : {},
    details: C
  };
}
const rh = 3, ih = 3, _6 = 3;
function Hb(e) {
  return e === Ab ? ["review.note.systemProgram"] : e === _b ? ["review.note.tokenProgram"] : [];
}
function ys(e) {
  return e.length / 2;
}
function Nb(e) {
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
function I6(e) {
  return e.kind === "spl-transfer-checked" ? "TransferChecked" : "Transfer";
}
function oh(e) {
  return {
    label: "review.field.undecodedInstruction",
    value: e.programId,
    notes: [{ key: "review.note.dataBytes", count: ys(e.dataHex) }, "review.note.notDecoded"]
  };
}
function T6(e, t) {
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
function sh(e) {
  return e === 0 ? [] : [{ label: "review.field.durableNonce", value: "", ...e > 1 ? { notes: [{ key: "review.note.nonceAdvances", count: e }] } : {} }];
}
function B6(e) {
  const t = Nb(e).map((r) => r.label === "review.field.amount" ? r : { ...r, elide: !0 }), n = ["review.field.amount", "review.field.to", "review.field.toTokenAccount", "review.field.mint", "review.field.from", "review.field.fromTokenAccount"];
  return [...t].sort((r, i) => n.indexOf(r.label) - n.indexOf(i.label));
}
const ic = (e) => e.kind !== "system-advance-nonce";
function P6(e) {
  if (e.instructions.length === 1) {
    const [s] = e.instructions;
    return s.decoded ? ic(s.decoded) ? B6(s.decoded) : sh(1) : [{ ...oh(s), elide: !0 }];
  }
  let t = 0, n = 0, r = 0;
  const i = e.instructions.flatMap((s) => {
    const a = s.decoded;
    return a && ic(a) ? (t += 1, t <= rh ? T6(a, t) : []) : a ? (n += 1, []) : (r += 1, r <= ih ? [{ ...oh(s), elide: !0 }] : []);
  }), o = (s, a, c, d) => c > d ? [{ label: s, value: "", notes: [{ key: a, count: c - d }] }] : [];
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
    ...o("review.field.moreTransfers", "review.note.moreInDetails", t, rh),
    ...o("review.field.moreUndecoded", "review.note.moreInstructionsInDetails", r, ih),
    ...sh(n)
  ];
}
function $6(e) {
  return ic(e) ? [
    { label: "review.field.instruction", value: I6(e) },
    ...Nb(e),
    ...e.kind === "system-transfer" ? [] : [{ label: "review.field.authority", value: e.authority }]
  ] : [
    { label: "review.field.instruction", value: "AdvanceNonceAccount" },
    { label: "review.field.nonceAccount", value: e.nonceAccount },
    { label: "review.field.recentBlockhashesSysvar", value: e.recentBlockhashesSysvar },
    { label: "review.field.nonceAuthority", value: e.nonceAuthority }
  ];
}
function O6(e) {
  return e.map((t) => t.index).join(", ");
}
function C6(e) {
  const t = e.decoded, n = {
    label: "review.field.data",
    value: e.dataHex,
    notes: [{ key: "review.note.bytes", count: ys(e.dataHex) }, ...t ? [] : ["review.note.notDecoded"]]
  };
  return {
    title: "review.group.instruction",
    index: e.index + 1,
    fields: [
      { label: "review.field.program", value: e.programId, notes: Hb(e.programId) },
      ...t ? $6(t) : [],
      { label: "review.field.accountIndexes", value: O6(e.accounts) },
      n
    ]
  };
}
function R6(e) {
  const t = e.instructions.length === 1 ? e.instructions[0].decoded : null;
  return {
    kind: !t || !ic(t) ? "review.kind.solanaTransaction" : t.kind === "system-transfer" ? "review.kind.solanaSystemTransfer" : "review.kind.solanaTokenTransfer",
    signer: { label: "review.field.signingKey", value: e.expectedSigner.address, elide: !0 },
    summary: P6(e),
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
            ...Hb(n.address)
          ]
        }))
      },
      ...e.instructions.map(C6),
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
function cl(e) {
  return Pb.has(e.chainId) ? { label: "review.field.value", value: e.value, native: "eth" } : { label: "review.field.value", value: e.value, notes: ["review.note.wei"] };
}
function Db(e) {
  return e.to === null ? { label: "review.field.contract", value: "", notes: ["review.note.contractCreation"] } : { label: "review.field.contract", value: e.to };
}
function zb(e) {
  return (e.decoded?.arguments ?? []).map((t, n) => ({
    label: "review.field.argument",
    index: n + 1,
    name: `${t.name} (${t.type})`,
    value: t.value
  }));
}
function U6(e) {
  if (e.decoded) {
    const n = { label: "review.field.call", value: e.decoded.signature }, r = zb(e).map((i) => i.name?.endsWith(" (address)") ? { ...i, elide: !0 } : i);
    return r.length <= _6 ? [n, ...r] : [{ ...n, notes: [{ key: "review.note.argumentsInDetails", count: r.length }] }];
  }
  if (e.calldata === "0x") return [];
  const t = [{ key: "review.note.dataBytes", count: e.calldataBytes }, "review.note.notDecoded"];
  return e.to === null || e.selector === null ? [{ label: "review.field.initCode", value: "", notes: t }] : [{ label: "review.field.selector", value: e.selector, notes: t }];
}
const ah = ((1n << 256n) - 1n).toString();
function L6(e) {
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
    const i = r.value === ah;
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
    const i = r.value === ah;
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
function H6(e) {
  const t = { label: "review.field.chainId", value: Ob(e.chainId), notes: $b(e.chainId) };
  if (e.to !== null && e.calldata === "0x")
    return { kind: "review.kind.evmTransaction", summary: [Pb.has(e.chainId) ? { label: "review.field.nativeTransfer", value: e.value, native: "eth", unit: "symbol", to: e.to } : { label: "review.field.nativeTransfer", value: e.value, notes: ["review.note.wei"], to: e.to }, t] };
  const n = L6(e);
  return n ? {
    kind: n.kind,
    ...n.warnings ? { warnings: n.warnings } : {},
    // The native value the transaction carries, as encoded, never assumed to be zero.
    summary: [...n.lead, { label: "review.field.tokenContract", value: e.to, elide: !0 }, cl(e), t]
  } : { kind: "review.kind.evmTransaction", summary: [{ ...Db(e), elide: !0 }, cl(e), ...U6(e), t] };
}
function N6(e, t) {
  const n = mr(t.publicKey).eth;
  if (!n) throw new Error("EVM review requires a secp256k1 signing key");
  const r = (a, c) => c === void 0 ? [] : [{ label: a, value: c, notes: ["review.note.wei"] }], { kind: i, summary: o, warnings: s } = H6(e);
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
          Db(e),
          cl(e),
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
          ...zb(e)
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
            notes: [{ key: "review.note.bytes", count: ys(e.unsignedTransactionHex) - 1 }],
            raw: !0
          },
          { label: "review.field.digest", value: `0x${t.digest}` }
        ]
      }
    ]
  };
}
function Mb(e, t) {
  return [...e.filter((n) => !t(n)), ...e.filter(t)];
}
function D6(e, t) {
  const n = (s) => s.toString(), r = { label: "review.field.network", value: e.network, notes: ["review.note.requesterNetwork"] }, i = Mb(e.outputs, (s) => s.sameKey).map((s) => s.sameKey ? { label: "review.field.returnToKey", value: n(s.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(s.amountSats), native: "btc", unit: "symbol", to: s.address }), o = e.outputs.filter((s) => !s.sameKey).map((s) => ({ label: "review.field.recipientAddress", value: s.address }));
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
            notes: [{ key: "review.note.bytes", count: ys(e.unsignedTransaction) }],
            raw: !0
          },
          { label: "review.field.prevoutScript", value: e.prevoutScriptPubKey }
        ]
      }
    ]
  };
}
const ch = {
  p2pkh: "review.note.scriptP2pkh",
  p2sh: "review.note.scriptP2sh",
  p2wpkh: "review.note.scriptP2wpkh",
  p2wsh: "review.note.scriptP2wsh",
  p2tr: "review.note.scriptP2tr"
};
function z6(e, t) {
  const n = (f) => f.toString(), r = t.boundary.kind === "account", i = e.addressType === "p2pkh", o = `${e.rate.lower} – ${e.rate.upper} sat/vB`, s = r ? "review.field.returnToAccount" : "review.field.returnToKey", a = r ? "review.field.netLeavingAccount" : "review.field.netLeaving", c = r ? "review.note.sameAccountReturn" : "review.note.sameKeyReturn", d = Mb(e.outputs, (f) => f.returned).map((f) => f.returned ? { label: s, value: n(f.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(f.amountSats), native: "btc", unit: "symbol", to: f.address }), u = e.outputs.filter((f) => !f.returned).map((f) => ({ label: "review.field.recipientAddress", value: f.address })), l = i ? ["review.note.legacyAmountFromParent", "review.note.legacyNoAmountField"] : ["review.note.nativeAmountSupplied", "review.note.nativeFormOnly"];
  return {
    kind: i ? "review.kind.bitcoinLegacyTransfer" : "review.kind.bitcoinNativeTransfer",
    signer: { label: "review.field.signingAddress", value: e.spendingAddress, elide: !0 },
    summary: [
      ...d,
      { label: "review.field.fee", value: n(e.feeSats), native: "btc", unit: "base", secondary: o },
      { label: a, value: n(e.netLeavingSats), native: "btc", unit: "symbol" },
      // Which shared receiving index "this wallet account" is, on the first screen,
      // in the same "#i · path" form as the other protected seed-wallet reviews.
      ...t.boundary.kind === "account" ? [{ label: "review.field.walletAccount", value: `#${t.boundary.index} · ${t.boundary.path}` }] : [],
      ...u,
      { label: "review.field.network", value: e.network, notes: ["review.note.requesterNetwork"] }
    ],
    // Every byte, including the Legacy funding transaction, is parsed by the bounded verifier.
    undecoded: !1,
    ...e.highFeeWarning ? { warnings: ["review.warning.highFee"] } : {},
    details: [
      {
        title: "review.group.transaction",
        fields: [
          { label: "review.field.addressType", value: e.addressType, notes: [ch[e.addressType]] },
          { label: "review.field.publicKey", value: t.publicKey.toLowerCase() },
          ...t.boundary.kind === "account" ? [
            { label: "review.field.walletAccount", value: `#${t.boundary.index}` },
            { label: "review.field.derivationPath", value: t.boundary.path }
          ] : [],
          { label: "review.field.scheme", value: t.scheme },
          { label: "review.field.network", value: e.network, notes: ["review.note.networkNotChainProof"] },
          { label: "review.field.input", value: `${e.inputTxid}:${e.inputVout}` },
          { label: "review.field.inputAmount", value: n(e.inputAmountSats), native: "btc", notes: l },
          ...e.outputs.flatMap((f) => [
            {
              label: "review.field.outputIndexed",
              index: f.index + 1,
              value: f.address,
              notes: [ch[f.kind], f.returned ? c : "review.note.recipient"]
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
            notes: [{ key: "review.note.bytes", count: ys(e.unsignedTransaction) }],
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
const M6 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function _o(e) {
  let t = 0;
  for (; t < e.length && e[t] === 0; ) t += 1;
  let n = 0n;
  for (const i of e) n = n << 8n | BigInt(i);
  let r = "";
  for (; n > 0n; )
    r = M6[Number(n % 58n)] + r, n /= 58n;
  return "1".repeat(t) + r;
}
class Kb extends Error {
  code;
  constructor(t, n) {
    super(n), this.name = "SolanaMessageError", this.code = t;
  }
}
const Xs = 1232, dh = 64, vo = 32, K6 = 32, lh = 128, uh = 256;
function ze(e, t) {
  throw new Kb(e, t);
}
function fh(e) {
  let t = "";
  for (const n of e) t += n.toString(16).padStart(2, "0");
  return t;
}
function F6(e) {
  return e < 128 ? 1 : e < 16384 ? 2 : 3;
}
function j6(e, t, n = "compact-u16") {
  let r = 0;
  for (let i = 0; ; i += 1) {
    t + i >= e.length && ze("truncated", `message ends inside ${n}`);
    const o = e[t + i];
    o === 0 && i !== 0 && ze("invalid_compact_u16", `${n} is not minimally encoded`);
    const s = (o & 128) === 0;
    if (i === 2 && !s && ze("invalid_compact_u16", `${n} is longer than three bytes`), r |= (o & 127) << 7 * i, r > 65535 && ze("invalid_compact_u16", `${n} exceeds 65535`), s) return { value: r, length: i + 1 };
  }
}
class V6 {
  bytes;
  offset = 0;
  constructor(t) {
    this.bytes = t;
  }
  get remaining() {
    return this.bytes.length - this.offset;
  }
  u8(t) {
    return this.remaining < 1 && ze("truncated", `message ends before ${t}`), this.bytes[this.offset++];
  }
  take(t, n) {
    this.remaining < t && ze("truncated", `message ends inside ${n}`);
    const r = this.bytes.subarray(this.offset, this.offset + t);
    return this.offset += t, r;
  }
  compactU16(t) {
    const { value: n, length: r } = j6(this.bytes, this.offset, t);
    return this.offset += r, n;
  }
}
function Fb(e) {
  if (typeof e == "object" && e !== null) {
    for (const t of Object.values(e)) Fb(t);
    Object.freeze(e);
  }
  return e;
}
function q6(e, t) {
  e instanceof Uint8Array || ze("invalid_input", "message must be a byte array"), (!(t instanceof Uint8Array) || t.length !== vo) && ze("invalid_input", "expected public key must be 32 bytes"), e.length > Xs - 1 - dh && ze("packet_too_large", `message of ${e.length} bytes cannot fit a ${Xs}-byte transaction`);
  const n = new Uint8Array(e), r = _o(new Uint8Array(t)), i = new V6(n), o = i.u8("message prefix");
  let s = "legacy", a = o;
  if ((o & lh) !== 0) {
    const $ = o & ~lh;
    $ !== 0 && ze("unsupported_version", `Solana message version ${$} is not supported`), s = "v0", a = i.u8("required signature count");
  }
  const c = i.u8("read-only signed account count"), d = i.u8("read-only unsigned account count"), u = i.compactU16("account key count"), l = i.take(u * vo, "account keys"), f = Array.from({ length: u }, ($, N) => _o(l.subarray(N * vo, (N + 1) * vo))), p = _o(i.take(K6, "recent blockhash")), h = [];
  for (let $ = i.compactU16("instruction count"); $ > 0; $ -= 1) {
    const N = i.u8("instruction program id index"), M = i.take(i.compactU16("instruction account count"), "instruction account indexes"), S = i.take(i.compactU16("instruction data length"), "instruction data");
    h.push({ programIdIndex: N, accountIndexes: M, data: S });
  }
  const w = [];
  if (s === "v0")
    for (let $ = i.compactU16("address table lookup count"); $ > 0; $ -= 1) {
      const N = i.take(vo, "address table key"), M = i.take(i.compactU16("writable lookup index count"), "writable lookup indexes"), S = i.take(i.compactU16("read-only lookup index count"), "read-only lookup indexes");
      w.push({ accountKey: N, writableIndexes: M, readonlyIndexes: S });
    }
  i.remaining !== 0 && ze("trailing_bytes", `${i.remaining} bytes follow the message`), a + d > u && ze("invalid_header", "header counts more signed and read-only unsigned accounts than the message carries"), c >= a && ze("invalid_header", "header leaves no writable signer to pay the fee");
  let y = 0, b = 0;
  for (const $ of w)
    $.writableIndexes.length + $.readonlyIndexes.length === 0 && ze("invalid_address_table_lookup", "an address table lookup loads no account"), y += $.writableIndexes.length, b += $.readonlyIndexes.length;
  const g = u + y + b;
  g > uh && ze("invalid_address_table_lookup", `message addresses ${g} accounts; the limit is ${uh}`);
  for (const $ of h) {
    ($.programIdIndex === 0 || $.programIdIndex >= u) && ze("invalid_program_id_index", `instruction program id index ${$.programIdIndex} is not a static non-payer key`);
    for (const N of $.accountIndexes)
      N >= g && ze("invalid_account_index", `instruction account index ${N} is outside the message's ${g} accounts`);
  }
  const v = F6(a) + a * dh + n.length;
  v > Xs && ze("packet_too_large", `signed transaction would be ${v} bytes; the limit is ${Xs}`);
  const O = f.indexOf(r);
  (O === -1 || O >= a) && ze("signer_not_required", "the expected key is not a required signer of this message");
  const T = f.map(($, N) => ({
    index: N,
    address: $,
    signer: N < a,
    writable: N < a ? N < a - c : N < u - d
  })), C = w.map(($) => ({
    accountKey: _o($.accountKey),
    writableIndexes: Array.from($.writableIndexes),
    readonlyIndexes: Array.from($.readonlyIndexes)
  })), U = ($) => {
    if ($ < u) return { source: "static", ...T[$] };
    const N = $ - u < y;
    let M = $ - u - (N ? 0 : y);
    for (const [S, E] of C.entries()) {
      const x = N ? E.writableIndexes : E.readonlyIndexes;
      if (M < x.length)
        return { source: "lookup", index: $, lookupIndex: S, accountKey: E.accountKey, tableIndex: x[M], writable: N };
      M -= x.length;
    }
    throw new Error("account index was validated against the lookup tables");
  }, L = h.map(($, N) => {
    const M = f[$.programIdIndex], S = Array.from($.accountIndexes, U);
    return {
      index: N,
      programIdIndex: $.programIdIndex,
      programId: M,
      accounts: S,
      dataHex: fh($.data),
      ...y6(M, S, $.data)
    };
  });
  return Fb({
    version: s,
    messageHex: fh(n),
    messageLength: n.length,
    transactionLength: v,
    header: { numRequiredSignatures: a, numReadonlySignedAccounts: c, numReadonlyUnsignedAccounts: d },
    feePayer: f[0],
    expectedSigner: { index: O, address: r, isFeePayer: O === 0 },
    staticAccountKeys: T,
    recentBlockhash: p,
    instructions: L,
    addressTableLookups: C,
    hasUndecodedContent: C.length > 0 || L.some(($) => $.decoded === null)
  });
}
function dr(e, t) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new m("invalid_payload", `${t} must be an object`);
  return e;
}
function Js(e, t) {
  if (typeof e != "string" || e.length === 0) throw new m("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function Vr(e, t, n) {
  if (Object.keys(e).some((r) => !t.includes(r)))
    throw new m("invalid_payload", `${n} carries unsupported fields; script trees are not supported`);
}
function Vu(e) {
  if (e && typeof e == "object") {
    for (const t of Object.values(e)) Vu(t);
    Object.freeze(e);
  }
  return e;
}
function qu(e, t) {
  if (ua(e), t && typeof t == "object") {
    const n = t.release;
    ua(n), n && typeof n == "object" && ua(n.signingContext);
  }
}
function jb(e) {
  const t = dr(e, "sign request");
  Z5(t), qu(t.signingContext, t.context), Vt(t);
  const n = dr(structuredClone(t), "sign request");
  Vr(n, ["material", "scheme", "signingContext", "context"], "sign request");
  const r = dr(n.material, "material");
  Vr(r, ["name", "envelope"], "material");
  const i = dr(r.envelope, "envelope");
  Vr(i, ["ciphertext", "nonce", "wrap_meta"], "envelope");
  const o = gu(n.context);
  Vr(dr(o, "context"), ["v", "purpose", "requestId", "grantId", "display", "release", "agent", "expiresAt", "signature"], "sign context");
  let s;
  try {
    s = Ql(n.scheme);
  } catch {
    throw new m("invalid_payload", "unsupported signing scheme");
  }
  const a = dr(n.signingContext, "signingContext");
  return a.kind === "solana-transaction-v1" && $c(a), Vu({
    material: {
      name: Js(r.name, "material.name"),
      envelope: {
        ciphertext: Js(i.ciphertext, "envelope.ciphertext"),
        nonce: Js(i.nonce, "envelope.nonce"),
        wrap_meta: Js(i.wrap_meta, "envelope.wrap_meta")
      }
    },
    scheme: s,
    signingContext: a,
    context: o
  });
}
function Je() {
  throw new m("invalid_sign_binding", "signing approval is missing or does not match its signed binding; update Avibe and recreate the request");
}
function dl(e, t, n) {
  qu(e.signingContext, e.context), mu({ context: e.context, expectedPurpose: "sign", secret: { name: e.material.name, kind: "keypair" } });
  const r = e.context.release;
  (!r || Array.isArray(r)) && Je();
  const i = t.kind === "message";
  !i && (t.kind !== "digest" || !/^[0-9a-f]{64}$/.test(t.digest)) && Je();
  const o = _t(e.material.envelope).recordMetadata, s = o?.kind === "hd-seed" ? Su(e, o) : void 0;
  s && s.publicKey !== n && Je();
  const a = Ir(e.signingContext);
  if (Vr(r, ["name", "scheme", i ? "messageHex" : "digest", "publicKey", "signingContext", ...s || a ? ["signingKey"] : [], ...s ? ["derivation"] : [], ...a ? ["sandboxCohort"] : []], "sign context.release"), a && Ir(e.signingContext)) {
    const c = s ? fa.hdInputTypes : fa.ordinaryInputTypes;
    ["p2pkh", "p2wpkh", "p2tr"].every((f) => c.includes(f) && fa.ecdsaReturnTypes.includes(f)) || Je();
    const d = dr(r.signingKey, "sign context.release.signingKey");
    Vr(d, ["secret_id", "public_key", "envelope_sha256"], "sign context.release.signingKey");
    const u = dr(r.sandboxCohort, "sign context.release.sandboxCohort");
    Vr(u, ["buildHash", "manifestHash"], "sign context.release.sandboxCohort"), (Object.keys(d).length !== 3 || typeof d.secret_id != "string" || d.secret_id.length === 0 || !/^(02|03)[0-9a-f]{64}$/.test(n) || d.public_key !== n || r.publicKey !== n || d.envelope_sha256 !== Xl(e.material.envelope) || Object.keys(u).length !== 2 || u.buildHash !== xe.buildHash || typeof u.manifestHash != "string" || !/^sha256-[A-Za-z0-9+/]{43}=$/.test(u.manifestHash)) && Je();
    const l = u.manifestHash.slice(7);
    ee(oe(l)) !== l && Je(), s && (s.selection.chain !== "bitcoin" || s.selection.address_type !== e.signingContext.addressType) && Je();
  }
  if (i) {
    const c = $c(e.signingContext);
    (t.messageHex !== c.messageHex || r.messageHex !== t.messageHex || e.scheme !== "ed25519" || !/^[0-9a-f]{64}$/.test(n) || r.publicKey !== n) && Je();
  } else (e.scheme === "ed25519" || e.signingContext.kind === "solana-transaction-v1" || r.digest !== t.digest) && Je();
  (r.name !== e.material.name || r.scheme !== e.scheme || typeof r.publicKey != "string" || r.publicKey.toLowerCase() !== n.toLowerCase() || !r.signingContext || ye(r.signingContext) !== ye(e.signingContext)) && Je();
}
function W6(e) {
  return qu(e.signingContext, e.context), ce(new TextEncoder().encode(Ec(e.context)));
}
function ph(e, t) {
  if (Ql(e), e === "ed25519") throw new Error("Ed25519 exact-message signing is reviewed structurally and has no prose description");
  if (!/^(02|03)[0-9a-fA-F]{64}$/.test(t)) throw new Error("signing public key must be compressed secp256k1");
  return e === Jl ? `BIP340 raw Schnorr (untweaked internal key)
internal key: ${t.slice(2).toLowerCase()}` : e === Vo ? X("bitcoin.signingIdentity", { key: t.slice(2).toLowerCase() }) : `${e === bc ? "ECDSA secp256k1 recoverable" : "ECDSA secp256k1 DER"}
public key: ${t.toLowerCase()}`;
}
function G6(e, t) {
  const n = $c(e.signingContext);
  dl(e, { kind: "message", messageHex: n.messageHex }, t);
  let r;
  try {
    r = q6(Ll(n.messageHex), Et(t));
  } catch (i) {
    throw i instanceof Kb ? new m("invalid_payload", `Solana message cannot be signed (${i.code}): ${i.message}`) : i;
  }
  return r.messageHex !== n.messageHex && Je(), { payload: { kind: "message", messageHex: r.messageHex }, review: R6(r) };
}
function Z6(e, t, n) {
  const r = e.signingContext;
  if (r.kind === "solana-transaction-v1" && Je(), Ir(r)) {
    if (e.scheme !== Ua) throw new m("invalid_payload", "Legacy/Native Bitcoin contexts require the DER ECDSA scheme");
    const s = Eb(r, r.digest, t, n?.bitcoinReturnKeys);
    return dl(e, { kind: "digest", digest: s.digest }, t), {
      payload: { kind: "digest", digest: s.digest },
      display: ph(e.scheme, t),
      review: z6(s.facts, {
        scheme: e.scheme,
        digest: s.digest,
        publicKey: t,
        boundary: n ? { kind: "account", index: n.selection.account, path: n.path } : { kind: "key" }
      })
    };
  }
  let i = F5(r);
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    if (e.scheme !== Vo)
      throw new m("invalid_payload", "Bitcoin Taproot contexts require the BIP341 key-path signing scheme");
  } else {
    if (e.scheme === Vo)
      throw new m("invalid_payload", "the BIP341 key-path signing scheme requires a Bitcoin Taproot context");
    if (r.kind !== "avault-agent-operation" && e.scheme !== bc && e.scheme !== Ua)
      throw new m("invalid_payload", "EVM signing contexts require an ECDSA scheme");
  }
  let o;
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    const s = gb(r, i.digest, t);
    i = { digest: s.digest, challenge: i.challenge, display: s.display }, o = s.facts;
  }
  return dl(e, { kind: "digest", digest: i.digest }, t), {
    payload: { kind: "digest", digest: i.digest },
    display: `${ph(e.scheme, t)}
scheme: ${e.scheme}
${i.display}`,
    ...i.evm ? { review: N6(i.evm, { publicKey: t, scheme: e.scheme, digest: i.digest }) } : {},
    ...o ? { review: D6(o, { scheme: e.scheme, digest: i.digest }) } : {},
    ...Y6(i.typedData, { publicKey: t, scheme: e.scheme, digest: i.digest })
  };
}
function Y6(e, t) {
  if (e === void 0) return {};
  try {
    const n = A6(e, t);
    return Gg(JSON.parse(JSON.stringify(n))), { review: n };
  } catch {
    return {};
  }
}
function Vb(e) {
  const t = _t(e.material.envelope), n = ai(e.material.name, t.recordMetadata), r = t.recordMetadata?.kind === "hd-seed" ? Su(e, t.recordMetadata) : void 0, i = r ? {
    name: e.material.name,
    kind: "keypair",
    publicKey: r.publicKey,
    ...r.selection.chain === "solana" ? { curve: "ed25519" } : {}
  } : n;
  j5(e.scheme, e.signingContext, i);
  const o = i.publicKey, s = e.signingContext.kind === "solana-transaction-v1" ? G6(e, o) : Z6(e, o, r);
  if (r && !Ir(e.signingContext)) {
    const a = `#${r.selection.account} · ${r.path}${r.selection.chain === "bitcoin" ? " · Taproot" : ""}`;
    if (s.review) {
      const c = [{ label: "review.field.walletAccount", value: a }];
      s.review = { ...s.review, summary: [...s.review.summary, ...c], details: [{ title: "review.group.hdAccount", fields: c }, ...s.review.details] };
    } else if (typeof s.display == "string") {
      const c = mr(r.publicKey).eth;
      (!c || r.selection.chain !== "evm") && Je(), s.display = `${X("review.field.walletAccount")}: ${a}
${X("review.field.signingAddress")}: ${c}

${s.display}`;
    }
  }
  return { unpacked: t, recordContext: n, content: s, ...r ? { hd: r } : {} };
}
function X6(e) {
  const t = jb(e), { unpacked: n, recordContext: r, content: i } = Vb(t), o = W6(t);
  return Vu({ request: t, verified: i, unpacked: n, recordContext: r, challenge: [...o], ...n.recordMetadata?.kind === "hd-seed" ? { hd: Su(t, n.recordMetadata) } : {} });
}
async function qb(e, t, n, r = !0) {
  const i = jb(e.request), o = Vb(i);
  (!e.verified || ye(e.verified.payload) !== ye(o.content.payload)) && Je();
  const s = await Da(n, t);
  return Za({ context: i.context, rootMetadata: s, expectedPurpose: "sign" }), Xi([i.context]), r && (o.hd ? await Ac({ sealed: o.unpacked.sealed, vmk: t, context: o.recordContext, identity: o.hd }, () => {
  }) : Ir(i.signingContext) && await Wb(o, t, () => {
  })), { request: i, ...o };
}
async function hh(e, t, n) {
  return (await qb(e, t, n)).content;
}
async function Wb(e, t, n) {
  const { recordContext: r } = e;
  (r.kind !== "keypair" || !r.publicKey || r.curve === "ed25519") && Je();
  const i = await cn(e.unpacked.sealed, t, r);
  try {
    return Z(fe.getPublicKey(i, !0)) !== r.publicKey && Je(), n(i);
  } finally {
    i.fill(0);
  }
}
async function yh(e, t, n, r) {
  const i = await qb(e, t, n, !Ir(e.request.signingContext)), { request: o, content: s, unpacked: a, recordContext: c, hd: d } = i;
  if (Ir(o.signingContext)) {
    if (!r || s.payload.kind !== "digest") throw new m("invalid_sign_binding", "new Bitcoin signing requires the current scoped authorization lease");
    const u = d?.publicKey ?? c.publicKey, l = s.payload.digest, f = (p) => {
      r(), Xi([o.context]);
      const h = qo(p, l, o.scheme);
      return i6(o.signingContext, l, u, h.signature, d?.bitcoinReturnKeys), r(), h;
    };
    return d ? Ac({ sealed: a.sealed, vmk: t, context: c, identity: d }, f) : Wb(i, t, f);
  }
  return d ? OE({ request: o, sealed: a.sealed, vmk: t, context: c, identity: d, payload: s.payload }) : s.payload.kind === "message" ? mS(a.sealed, t, c, s.payload.messageHex) : gS(a.sealed, t, c, s.payload.digest, o.scheme);
}
function Gb(e, t = e.label) {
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
function J6(e) {
  const { challenge: t, ...n } = e;
  return {
    ...n,
    ...t ? { challenge: ee(t) } : {}
  };
}
function ll(e, t) {
  if (typeof e != "object" || e === null) throw new m("invalid_payload", `${t} must be an object`);
  return e;
}
function qr(e, t) {
  if (typeof e == "string" && e.length > 0) return e;
  if (typeof e != "object" || e === null) throw new m("invalid_payload", `${t} must be a text spec`);
  const n = e;
  if (typeof n.text == "string") return Te(n.text);
  if (typeof n.key == "string") {
    const r = n.params;
    if (r !== void 0 && (typeof r != "object" || r === null || Array.isArray(r)))
      throw new m("invalid_payload", `${t}.params must be an object`);
    return {
      key: n.key,
      ...r !== void 0 ? { params: r } : {}
    };
  }
  throw new m("invalid_payload", `${t} must be a text spec`);
}
function Q6(e) {
  const t = ll(e, "details");
  if (!Array.isArray(t.rows)) throw new m("invalid_payload", "details must contain rows");
  const n = [];
  for (const [r, i] of t.rows.entries()) {
    const o = ll(i, `details.rows[${r}]`), s = o.variant;
    if (s !== void 0 && s !== "text" && s !== "command" && s !== "mono" && s !== "chips")
      throw new m("invalid_payload", `details.rows[${r}].variant is invalid`);
    const a = qr(o.label, `details.rows[${r}].label`);
    if (s === "chips") {
      if (!Array.isArray(o.values)) throw new m("invalid_payload", `details.rows[${r}].values must be an array`);
      const c = o.tone;
      if (c !== void 0 && c !== "default" && c !== "warning")
        throw new m("invalid_payload", `details.rows[${r}].tone is invalid`);
      const d = c === "default" || c === "warning" ? c : void 0;
      n.push({
        label: a,
        values: o.values.map((u, l) => qr(u, `details.rows[${r}].values[${l}]`)),
        variant: "chips",
        ...d !== void 0 ? { tone: d } : {}
      });
      continue;
    }
    n.push({
      label: a,
      value: qr(o.value, `details.rows[${r}].value`),
      ...s !== void 0 ? { variant: s } : {}
    });
  }
  return { rows: n };
}
function e3(e) {
  try {
    return Gg(e);
  } catch (t) {
    throw new m("invalid_payload", t instanceof Error ? t.message : "signing review is malformed");
  }
}
function t3(e) {
  const t = ll(e, "authorization prompt");
  if (t.challenge !== void 0 && (typeof t.challenge != "string" || t.challenge.length === 0))
    throw new m("invalid_payload", "prompt.challenge must be a non-empty string");
  if (t.reviewSession !== void 0 && typeof t.reviewSession != "string")
    throw new m("invalid_payload", "prompt.reviewSession must be a string");
  const n = t.challenge === void 0 ? void 0 : oe(t.challenge);
  return {
    title: qr(t.title, "prompt.title"),
    subtitle: qr(t.subtitle, "prompt.subtitle"),
    ...t.body !== void 0 ? { body: qr(t.body, "prompt.body") } : {},
    ...t.details !== void 0 ? { details: Q6(t.details) } : {},
    ...t.review !== void 0 ? { review: e3(t.review) } : {},
    ...t.reviewSession !== void 0 ? { reviewSession: t.reviewSession } : {},
    ...n ? { challenge: n } : {},
    label: qr(t.label, "prompt.label")
  };
}
const wh = 320, gh = 220, n3 = 6e4, r3 = 1e3;
function i3(e, t = {}) {
  if (e.uiShowPending) return { ok: !1, code: "sandbox_not_visible", detail: "ui show is still pending" };
  if (!e.documentVisible) return { ok: !1, code: "sandbox_not_visible", detail: "document is not visible" };
  if ((t.requireFocus ?? !0) && !e.documentFocused)
    return { ok: !1, code: "sandbox_not_visible", detail: "document is not focused" };
  if (e.frameWidth < wh || e.frameHeight < gh)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is too small" };
  if (!e.visibleByIntersectionObserver || e.intersectionRatio < 0.99)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is not fully visible" };
  const n = [];
  if (e.embedded) {
    const r = e.parent;
    r ? (r.ageMs > n3 && n.push("parent frame visibility is stale"), (r.frameWidth < wh || r.frameHeight < gh) && n.push("parent frame is too small"), (!r.visibleByIntersectionObserver || r.intersectionRatio < 0.99) && n.push("parent frame is not fully visible"), (r.opacity < 0.99 || !r.pointerEvents) && n.push("parent frame is visually occluded")) : n.push("parent frame visibility is not attested");
  }
  return n.length > 0 ? { ok: !0, warnings: n } : { ok: !0 };
}
function mh(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function Cr(e) {
  if (typeof e == "number") return Number.isFinite(e) ? e : void 0;
  if (typeof e != "string" || e.trim() === "") return;
  const t = Number(e);
  return Number.isFinite(t) ? t : void 0;
}
function Si(e) {
  const t = Cr(e);
  if (t !== void 0) return t;
  if (typeof e != "string" || e.trim() === "") return;
  const n = Date.parse(e);
  return Number.isFinite(n) ? n : void 0;
}
function bd(e) {
  return typeof e == "boolean" ? e : void 0;
}
function o3(e) {
  if (typeof e == "boolean") return e;
  if (typeof e == "string")
    return e.toLowerCase() !== "none";
}
function s3(e) {
  if (!e) return;
  const t = mh(e.value);
  if (!t) return;
  const n = mh(t.frame) ?? t, r = Cr(n.frameWidth) ?? Cr(n.width), i = Cr(n.frameHeight) ?? Cr(n.height), o = Cr(n.intersectionRatio), s = bd(n.visibleByIntersectionObserver) ?? bd(n.isVisible) ?? bd(n.visible), a = Cr(n.opacity), c = o3(n.pointerEvents), d = Si(t.sampledAt) ?? Si(t.measuredAt) ?? Si(t.timestamp) ?? Si(n.sampledAt) ?? Si(n.measuredAt) ?? Si(n.timestamp);
  if (r === void 0 || i === void 0 || o === void 0 || s === void 0 || a === void 0 || c === void 0 || d === void 0)
    return;
  const u = Date.now();
  if (!(d > u + r3))
    return {
      frameWidth: r,
      frameHeight: i,
      intersectionRatio: o,
      visibleByIntersectionObserver: s,
      opacity: a,
      pointerEvents: c,
      ageMs: Math.max(0, u - d)
    };
}
function rn(e) {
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
    parent: s3(e.parentSurface?.())
  }), c = (h) => {
    const w = a(), y = i3(w, { requireFocus: h });
    if (!y.ok) throw new m(y.code, y.detail, !0);
    if (e.requireParentSurface && w.embedded && (y.warnings?.length ?? 0) > 0)
      throw new m("sandbox_not_visible", y.warnings[0], !0);
    for (const b of y.warnings ?? []) console.warn(`[vault-sandbox] Confirm surface advisory: ${b}`);
  }, d = () => c(!0), u = new Promise((h, w) => {
    o = h, s = w;
  }), l = () => {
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
      const w = h[0], y = w?.isVisible;
      n = w ? {
        ratio: w.intersectionRatio,
        visible: y === void 0 ? w.intersectionRatio >= 0.99 : y === !0
      } : { ratio: 0, visible: !1 }, l();
    },
    {
      threshold: [0, 0.99, 1],
      trackVisibility: !0,
      delay: 100
    }
  );
  f?.observe(t);
  const p = setTimeout(l, 250);
  return {
    ready: u,
    assertCurrent: d,
    dispose: () => {
      r || (r = !0, clearTimeout(p), f?.disconnect());
    }
  };
}
function Zb(e) {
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
async function a3(e) {
  let t = new TextEncoder().encode(e.value);
  try {
    const n = { name: e.name, kind: "static" }, r = await Zr(t, e.vmk, n);
    return { envelope: Yr(r, e.wrapMeta, n) };
  } finally {
    t?.fill(0), t = void 0;
  }
}
async function c3(e) {
  const t = Dn(e.curve), n = wS(t);
  let r = n.privateKey;
  try {
    const i = {
      name: e.name,
      kind: "keypair",
      publicKey: n.publicKey,
      ...t === "ed25519" ? { curve: t } : {}
    }, o = await Zr(r, e.vmk, i);
    return {
      envelope: Yr(o, e.wrapMeta, i),
      publicKey: n.publicKey,
      addresses: t === "ed25519" ? { solana: Ka(n.publicKey) } : mr(n.publicKey)
    };
  } finally {
    r?.fill(0), r = void 0;
  }
}
function Wu(e) {
  return (e?.kind ?? "static") === "static";
}
function d3(e, t) {
  if (typeof e != "object" || e === null) throw new m("invalid_payload", "approveRelease item must be an object");
  const n = e;
  return {
    material: t(n.material),
    context: gu(n.context)
  };
}
function Yb(e) {
  const t = e[0]?.context.display;
  if (!t) throw new m("invalid_payload", "approveRelease requires at least one item");
  if (e[0].context.purpose !== "agent-deliver") throw new m("invalid_context", "approveRelease only accepts agent-deliver contexts");
  const n = Ep(e[0].context), r = bh(e[0].context);
  for (const s of e) {
    if (s.context.purpose !== "agent-deliver") throw new m("invalid_context", "approveRelease only accepts agent-deliver contexts");
    if (Ep(s.context) !== n)
      throw new m("invalid_context", "approveRelease batch contexts must share one signed display block");
    if (bh(s.context) !== r)
      throw new m("invalid_context", "approveRelease batch contexts must share one signed recipient");
  }
  const i = new Set(t.secrets.map((s) => `${s.name}:${s.kind}`));
  for (const s of e) {
    const { recordMetadata: a } = _t(s.material.envelope), c = a?.kind ?? "static";
    if (!i.has(`${s.material.name}:${c}`))
      throw new m("invalid_context", "signed display block does not cover every release item");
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
function bh(e) {
  if (!e.grantId) throw new m("invalid_context", "agent delivery context is missing grantId");
  if (!e.agent) throw new m("invalid_context", "agent delivery context is missing agent key");
  return ye({ agent: e.agent, grantId: e.grantId });
}
async function l3(e) {
  if (e.items.length === 0) throw new m("invalid_payload", "approveRelease requires at least one item");
  const t = Yb(e.items), n = await Da(e.wrapMeta, e.vmk), r = e.items.map((a) => a.context);
  for (const a of e.items)
    Za({
      context: a.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: e.now
    });
  Xi(r, e.now);
  const i = await $E(r);
  await e.confirm({
    ...t,
    challenge: i
  });
  const o = e.now ?? Date.now();
  for (const a of e.items)
    Za({
      context: a.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: o
    });
  e.onApprovalAccepted?.(o), Xi(r, o);
  const s = [];
  for (const a of e.items) {
    const { sealed: c, recordMetadata: d } = _t(a.material.envelope);
    if (!Wu(d)) throw new m("invalid_payload", "approveRelease requires static protected records");
    s.push(
      await yS(
        c,
        e.vmk,
        PE(a.context),
        ai(a.material.name, d),
        await BE(a.context, a.material.name)
      )
    );
  }
  return e.consumeReplayIds !== !1 && await Xo(r, o), { blindBoxes: s };
}
const vh = "vault-signing-policy-downgrade", u3 = `avibe:vault:signing-policy-downgrade:v1
`, $i = 65536, f3 = /^[A-Za-z0-9_-]{1,80}$/, xh = ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"];
function ae(e) {
  throw new m("policy_context_invalid", e);
}
function fr(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && ae(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && ae(`${n} has missing or unknown fields`), r;
}
function ul(e, t) {
  return (typeof e != "string" || e.length === 0) && ae(`${t} must be a nonempty string`), e;
}
function vd(e, t) {
  return (typeof e != "string" || !f3.test(e)) && ae(`${t} is not a valid ID`), e;
}
function pr(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && ae("noncanonical policy base64");
  const r = oe(e);
  return (r.length < t || r.length > n || ee(r) !== e) && ae("policy base64 length or padding is invalid"), r;
}
const p3 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function h3(e) {
  let t = 0n;
  for (const i of e) {
    const o = p3.indexOf(i);
    o < 0 && ae("invalid Base58 address"), t = t * 58n + BigInt(o);
  }
  const n = [];
  for (; t > 0n; )
    n.push(Number(t & 255n)), t >>= 8n;
  const r = /^1*/.exec(e)[0].length;
  return Uint8Array.from([...new Array(r).fill(0), ...n.reverse()]);
}
const kh = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
function Sh(e, t, n) {
  (!e.startsWith(`bc1${kh[t]}`) || e.length !== (n === 20 ? 42 : 62)) && ae("invalid mainnet witness address");
  const r = [...e.slice(4, -6)].map((c) => {
    const d = kh.indexOf(c);
    return d < 0 && ae("invalid Bech32 address character"), d;
  });
  let i = 0, o = 0;
  const s = [];
  for (const c of r)
    i = (i << 5 | c) & 65535, o += 5, o >= 8 && (o -= 8, s.push(i >>> o & 255));
  (o >= 5 || (i & (1 << o) - 1) !== 0 || s.length !== n) && ae("noncanonical witness address padding");
  const a = Uint8Array.from(s);
  return jd("bc", t, a) !== e && ae("invalid witness address checksum"), a;
}
function y3(e, t) {
  if (e === null) return null;
  const n = ul(e, `addresses.${t}`);
  if (n.length > 128 && ae("policy address is too long"), t === "eth")
    (!/^0x[0-9a-fA-F]{40}$/.test(n) || `0x${vg(n.slice(2))}` !== n) && ae("noncanonical EIP-55 address");
  else if (t === "btc_segwit") Sh(n, 0, 20);
  else if (t === "btc_taproot") Sh(n, 1, 32);
  else {
    const r = h3(n);
    t === "solana" ? (r.length !== 32 || _o(r) !== n) && ae("noncanonical Solana address") : (r.length !== 25 || r[0] !== 0 || mg(r.slice(0, 21)) !== n) && ae("invalid mainnet P2PKH address");
  }
  return n;
}
function w3(e) {
  return u3 + ye(e);
}
function Xb(e) {
  return ce(new TextEncoder().encode(w3(e)));
}
function xr(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || ae("invalid policy expiry"), n <= 0) throw new m("policy_context_expired", "policy context has expired", !0);
  if (n > 15e4) throw new m("policy_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function Jb(e, t, n = Date.now(), r) {
  try {
    const i = JSON.stringify(e);
    (i === void 0 || i.length > $i) && ae("policy context exceeds its size bound"), Vt(e);
    const o = fr(e, ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "change", "factors"], "context");
    (o.v !== 1 || o.purpose !== vh) && ae("unsupported policy context version or purpose"), (o.origin !== t.origin || o.rpId !== t.hostname) && ae("policy origin or RP does not match this sandbox");
    const s = ul(o.expiresAt, "expiresAt"), a = Date.parse(s);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(s) || !Number.isFinite(a) || new Date(a).toISOString() !== s) && ae("policy expiry must be an exact UTC millisecond date"), pr(o.nonce, 32, 32);
    const c = fr(o.target, ["secretId", "name", "protection", "signerKind", "account", "accountName", "addresses", "identitySha256"], "target");
    c.protection !== "standard" && c.protection !== "protected" && ae("invalid protection tier"), c.signerKind !== "local" && c.signerKind !== "hd-seed" && ae("unsupported signer kind"), (typeof c.identitySha256 != "string" || !/^[0-9a-f]{64}$/.test(c.identitySha256)) && ae("invalid identity digest");
    const d = fr(c.addresses, xh, "addresses"), u = Object.fromEntries(xh.map((y) => [y, y3(d[y], y)]));
    if (c.signerKind === "hd-seed")
      (c.protection !== "standard" || typeof c.account != "number" || !Number.isSafeInteger(c.account) || c.account < 0 || c.account > 19) && ae("invalid shared HD account"), c.accountName !== null && (typeof c.accountName != "string" || [...c.accountName].length < 1 || [...c.accountName].length > 80) && ae("invalid HD account name"), (u.eth === null || u.btc_taproot === null || u.solana === null || u.btc_legacy !== null || u.btc_segwit !== null) && ae("invalid shared HD address set");
    else {
      (c.account !== null || c.accountName !== null) && ae("ordinary keys cannot carry an HD account");
      const y = u.eth !== null && u.btc_legacy !== null && u.btc_segwit !== null && u.btc_taproot !== null && u.solana === null, b = u.solana !== null && u.eth === null && u.btc_legacy === null && u.btc_segwit === null && u.btc_taproot === null;
      !y && !b && ae("invalid ordinary key address set"), y && c.protection === "protected" && !o6(r) && ae("this sandbox build does not support every protected Bitcoin address type");
    }
    const l = fr(o.change, ["field", "from", "to", "revision"], "change");
    (l.field !== "always_ask" || l.from !== !0 || l.to !== !1 || typeof l.revision != "string" || !/^(?:legacy|[0-9a-f]{32})$/.test(l.revision)) && ae("only true-to-false always_ask changes are supported"), (!Array.isArray(o.factors) || o.factors.length === 0) && ae("policy factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const h = o.factors.map((y) => {
      const b = fr(y, ["factorId", "credentialId"], "factor"), g = vd(b.factorId, "factorId");
      pr(b.credentialId, 1, 1023);
      const v = b.credentialId;
      return (g <= p || f.has(v)) && ae("policy factors must have unique credentials and sorted unique IDs"), p = g, f.add(v), { factorId: g, credentialId: v };
    }), w = {
      v: 1,
      purpose: vh,
      challengeId: vd(o.challengeId, "challengeId"),
      nonce: o.nonce,
      expiresAt: s,
      rpId: o.rpId,
      origin: o.origin,
      target: {
        secretId: vd(c.secretId, "secretId"),
        name: ul(c.name, "name"),
        protection: c.protection,
        signerKind: c.signerKind,
        account: c.account,
        accountName: c.accountName,
        addresses: u,
        identitySha256: c.identitySha256
      },
      change: { field: "always_ask", from: !0, to: !1, revision: l.revision },
      factors: h
    };
    return new TextEncoder().encode(ye(w)).length > $i && ae("policy context exceeds its UTF-8 size bound"), xr(w, n), w;
  } catch (i) {
    if (i instanceof m) throw i;
    ae("policy context is not canonical JSON");
  }
}
function g3(e, t) {
  return Jb(fr(e, ["context"], "payload").context, t);
}
function m3(e) {
  const t = xr(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new m("policy_context_expired", "policy context has expired", !0);
  return {
    challenge: new Uint8Array(Xb(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({ type: "public-key", id: new Uint8Array(pr(r.credentialId, 1, 1023)).buffer }))
  };
}
function Eh(e) {
  return ee(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function fl(e, t) {
  try {
    const n = fr(e, ["id", "rawId", "type", "response"], "assertion"), r = pr(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== Eh(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && ae("assertion does not identify a frozen factor");
    const i = fr(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = pr(i.clientDataJSON, 1, $i), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== Eh(Xb(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && ae("assertion client data does not bind this policy context");
    const a = pr(i.authenticatorData, 37, $i), c = ce(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((d, u) => d === c[u])) && ae("assertion RP or UP/UV flags are invalid"), pr(i.signature, 1, $i), i.userHandle !== null && pr(i.userHandle, 0, $i), xr(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof m && n.code !== "policy_context_invalid" ? n : new m("authorization_result_invalid", "invalid policy assertion");
  }
}
async function b3(e, t) {
  if (t.aborted) throw t.reason;
  const n = await navigator.credentials.get({ publicKey: m3(e), signal: t });
  if (t.aborted) throw t.reason;
  if (!n) throw new Error("passkey-cancelled");
  return fl(ao(n), e);
}
const Ah = "vault-standard-reveal", v3 = `avibe:vault:standard-reveal:v1
`, Oi = 65536, x3 = 128, k3 = /^[A-Za-z0-9_-]{1,80}$/, S3 = /^[0-9a-f]{64}$/, E3 = /[\u0000-\u001f\u007f]/;
function Oe(e) {
  throw new m("standard_reveal_context_invalid", e);
}
function Mi(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && Oe(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && Oe(`${n} has missing or unknown fields`), r;
}
function xd(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || E3.test(e)) && Oe(`${t} must be a valid nonempty label`), e;
}
function kd(e, t) {
  return (typeof e != "string" || !k3.test(e)) && Oe(`${t} is not a valid ID`), e;
}
function hr(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && Oe("noncanonical base64");
  const r = oe(e);
  return (r.length < t || r.length > n || ee(r) !== e) && Oe("base64 length or padding is invalid"), r;
}
function A3(e) {
  return v3 + ye(e);
}
function Qb(e) {
  return ce(new TextEncoder().encode(A3(e)));
}
function dn(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || Oe("invalid reveal expiry"), n <= 0) throw new m("standard_reveal_context_expired", "reveal authorization has expired", !0);
  if (n > 15e4) throw new m("standard_reveal_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function e0(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > Oi) && Oe("reveal context exceeds its size bound"), Vt(e);
    const i = Mi(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== Ah) && Oe("unsupported reveal context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && Oe("reveal origin or RP does not match this sandbox");
    const o = xd(i.expiresAt, "expiresAt", 32), s = Date.parse(o);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(o) || !Number.isFinite(s) || new Date(s).toISOString() !== o) && Oe("reveal expiry must be an exact UTC millisecond date"), hr(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !S3.test(i.recipientPublicKeySha256)) && Oe("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const a = Mi(i.target, ["secretId", "name", "fields"], "target"), c = kd(a.secretId, "target.secretId"), d = xd(a.name, "target.name", 256);
    (!Array.isArray(a.fields) || a.fields.length === 0 || a.fields.length > x3) && Oe("target.fields must contain 1 to 128 fields");
    let u = "";
    const l = a.fields.map((y, b) => {
      const g = xd(y, `target.fields[${b}]`, 128);
      return g <= u && Oe("target.fields must be strictly sorted and unique"), u = g, g;
    });
    (!Array.isArray(i.factors) || i.factors.length === 0) && Oe("reveal factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const h = i.factors.map((y) => {
      const b = Mi(y, ["factorId", "credentialId"], "factor"), g = kd(b.factorId, "factorId");
      hr(b.credentialId, 1, 1023);
      const v = b.credentialId;
      return (g <= p || f.has(v)) && Oe("reveal factors must have unique credentials and sorted unique IDs"), p = g, f.add(v), { factorId: g, credentialId: v };
    }), w = {
      v: 1,
      purpose: Ah,
      challengeId: kd(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: { secretId: c, name: d, fields: l },
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: h
    };
    return new TextEncoder().encode(ye(w)).length > Oi && Oe("reveal context exceeds its UTF-8 size bound"), dn(w, n), w;
  } catch (r) {
    if (r instanceof m) throw r;
    Oe("reveal context is not canonical JSON");
  }
}
function _3(e, t) {
  return e0(Mi(e, ["context"], "payload").context, t);
}
function I3(e) {
  const t = dn(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new m("standard_reveal_context_expired", "reveal authorization has expired", !0);
  return {
    challenge: new Uint8Array(Qb(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({
      type: "public-key",
      id: new Uint8Array(hr(r.credentialId, 1, 1023)).buffer
    }))
  };
}
function _h(e) {
  return ee(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function pl(e, t) {
  try {
    const n = Mi(e, ["id", "rawId", "type", "response"], "assertion"), r = hr(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== _h(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && Oe("assertion does not identify a frozen factor");
    const i = Mi(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = hr(i.clientDataJSON, 1, Oi), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== _h(Qb(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && Oe("assertion client data does not bind this reveal context");
    const a = hr(i.authenticatorData, 37, Oi), c = ce(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((d, u) => d === c[u])) && Oe("assertion RP or UP/UV flags are invalid"), hr(i.signature, 1, Oi), i.userHandle !== null && hr(i.userHandle, 0, Oi), dn(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof m && n.code !== "standard_reveal_context_invalid" ? n : new m("authorization_result_invalid", "invalid standard reveal assertion");
  }
}
async function T3(e, t) {
  if (t.aborted) throw t.reason;
  const n = await navigator.credentials.get({ publicKey: I3(e), signal: t });
  if (t.aborted) throw t.reason;
  if (!n) throw new Error("passkey-cancelled");
  return pl(ao(n), e);
}
const Ih = "vault-standard-upgrade", B3 = `avibe:vault:standard-upgrade:v1
`, Ci = 65536, t0 = 128, P3 = 300 * 1e3, $3 = /^[A-Za-z0-9_-]{1,80}$/, O3 = /^[0-9a-f]{64}$/, C3 = /[\u0000-\u001f\u007f]/, R3 = /^[A-Za-z_][A-Za-z0-9_]*$/, n0 = /^[a-z][a-z0-9_]{0,63}$/;
let He = null;
const to = /* @__PURE__ */ new Map();
let Tr = 0;
function Ei(e) {
  if (!e.controller.signal.aborted) return;
  const t = e.controller.signal.reason;
  throw t instanceof m ? t : new m("authorization_cancelled", "upgrade session cancelled", !0);
}
function Rn(e, t = "upgrade session cancelled") {
  e.controller.signal.aborted || e.controller.abort(new m("authorization_cancelled", t, !0));
  try {
    e.keypair.destroy();
  } finally {
    He === e && (He = null), to.get(e.id) === e && to.delete(e.id);
  }
}
function Gu(e = "upgrade session cancelled") {
  for (const t of [...to.values()])
    Rn(t, e);
}
Sg((e) => {
  if (e.kind === "commit" || e.kind === "root-switch") {
    let n = !1;
    He && (He.unlockingWrapMeta === null || !Er(He.unlockingWrapMeta, e.wrapMeta)) && (n = !0, Rn(He, "vault root changed"));
    for (const r of [...to.values()])
      (!r.authorized || !Er(r.authorized.wrapMeta, e.wrapMeta)) && (n = !0, Rn(r, "vault root changed"));
    n && (Tr += 1);
    return;
  }
  Tr += 1;
  const t = e.kind === "unload" ? "sandbox unloaded" : "vault locked";
  He && Rn(He, t), Gu(t);
});
function Ae(e) {
  throw new m("standard_upgrade_context_invalid", e);
}
function ln(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && Ae(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && Ae(`${n} has missing or unknown fields`), r;
}
function Lo(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || C3.test(e)) && Ae(`${t} must be a valid nonempty label`), e;
}
function Jr(e, t) {
  return (typeof e != "string" || !$3.test(e)) && Ae(`${t} is not a valid ID`), e;
}
function yt(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && Ae("noncanonical base64");
  const r = oe(e);
  return (r.length < t || r.length > n || ee(r) !== e) && Ae("base64 length or padding is invalid"), r;
}
function U3(e) {
  return B3 + ye(e);
}
function Zu(e) {
  return ce(new TextEncoder().encode(U3(e)));
}
function Mt(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || Ae("invalid upgrade expiry"), n <= 0) throw new m("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  if (n > 15e4) throw new m("standard_upgrade_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function r0(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > Ci) && Ae("upgrade context exceeds its size bound"), Vt(e);
    const i = ln(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== Ih) && Ae("unsupported upgrade context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && Ae("upgrade origin or RP does not match this sandbox");
    const o = Lo(i.expiresAt, "expiresAt", 32), s = Date.parse(o);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(o) || !Number.isFinite(s) || new Date(s).toISOString() !== o) && Ae("upgrade expiry must be an exact UTC millisecond date"), yt(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !O3.test(i.recipientPublicKeySha256)) && Ae("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const a = ln(i.target, ["secretId", "name", "fields"], "target"), c = Jr(a.secretId, "target.secretId"), d = Lo(a.name, "target.name", 256);
    R3.test(d) || Ae("target.name must be a valid vault secret name"), (!Array.isArray(a.fields) || a.fields.length === 0 || a.fields.length > t0) && Ae("target.fields must contain 1 to 128 fields");
    let u = "";
    const l = a.fields.map((y, b) => {
      const g = Lo(y, `target.fields[${b}]`, 64);
      return n0.test(g) || Ae(`target.fields[${b}] is not a valid field name`), g <= u && Ae("target.fields must be strictly sorted and unique"), u = g, g;
    });
    (!Array.isArray(i.factors) || i.factors.length === 0) && Ae("upgrade factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const h = i.factors.map((y) => {
      const b = ln(y, ["factorId", "credentialId"], "factor"), g = Jr(b.factorId, "factorId");
      yt(b.credentialId, 1, 1023);
      const v = b.credentialId;
      return (g <= p || f.has(v)) && Ae("upgrade factors must have unique credentials and sorted unique IDs"), p = g, f.add(v), { factorId: g, credentialId: v };
    }), w = {
      v: 1,
      purpose: Ih,
      challengeId: Jr(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: { secretId: c, name: d, fields: l },
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: h
    };
    return new TextEncoder().encode(ye(w)).length > Ci && Ae("upgrade context exceeds its UTF-8 size bound"), Mt(w, n), w;
  } catch (r) {
    if (r instanceof m) throw r;
    Ae("upgrade context is not canonical JSON");
  }
}
function L3(e, t, n = Date.now()) {
  const r = ln(e, ["upgradeSessionId", "context", "wrapMeta"], "payload"), i = Jr(r.upgradeSessionId, "upgradeSessionId");
  if (typeof r.wrapMeta != "string" || r.wrapMeta.length === 0)
    throw new m("invalid_payload", "wrapMeta must be a non-empty string");
  const o = r0(r.context, t, n);
  return { upgradeSessionId: i, context: o, wrapMeta: r.wrapMeta };
}
function H3(e) {
  const t = ln(e, ["upgradeSessionId", "requestId", "wrapMeta", "items"], "payload"), n = Jr(t.upgradeSessionId, "upgradeSessionId"), r = Jr(t.requestId, "requestId");
  if (typeof t.wrapMeta != "string" || t.wrapMeta.length === 0)
    throw new m("invalid_payload", "wrapMeta must be a non-empty string");
  if (!Array.isArray(t.items) || t.items.length === 0 || t.items.length > t0)
    throw new m("invalid_payload", "items must contain 1 to 128 blind-box entries");
  const i = t.items.map((o, s) => {
    const a = ln(o, ["field", "name", "blindBox"], `items[${s}]`), c = Lo(a.field, `items[${s}].field`, 64);
    n0.test(c) || Ae(`items[${s}].field is invalid`);
    const d = Lo(a.name, `items[${s}].name`, 320), u = ln(a.blindBox, ["scheme", "enc", "ct"], `items[${s}].blindBox`);
    if (u.scheme !== Gi)
      throw new m("invalid_payload", `items[${s}].blindBox has unsupported scheme`);
    return yt(u.enc, 32, 32), yt(u.ct, 16, 1024 * 1024), {
      field: c,
      name: d,
      blindBox: {
        scheme: Gi,
        enc: u.enc,
        ct: u.ct
      }
    };
  });
  return { upgradeSessionId: n, requestId: r, wrapMeta: t.wrapMeta, items: i };
}
function N3(e) {
  if (e == null) return {};
  if (typeof e != "object" || Array.isArray(e))
    throw new m("invalid_payload", "cancel payload must be an object");
  const t = e, n = Object.keys(t);
  if (n.length === 0) return {};
  if (n.length !== 1 || !Object.hasOwn(t, "upgradeSessionId"))
    throw new m("invalid_payload", "cancel payload has unknown fields");
  return { upgradeSessionId: Jr(t.upgradeSessionId, "upgradeSessionId") };
}
function Th(e) {
  const t = ln(e, ["credentialId", "prfSalt"], "prfUnlock");
  return yt(t.credentialId, 1, 1023), yt(t.prfSalt, 16, 128), {
    credentialId: t.credentialId,
    prfSalt: t.prfSalt
  };
}
function hl(e) {
  return ee(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function D3(e) {
  const t = Mt(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new m("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  return {
    challenge: new Uint8Array(Zu(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({
      type: "public-key",
      id: new Uint8Array(yt(r.credentialId, 1, 1023)).buffer
    }))
  };
}
function Ho(e, t) {
  try {
    const n = ln(e, ["id", "rawId", "type", "response"], "assertion"), r = yt(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== hl(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && Ae("assertion does not identify a frozen factor");
    const i = ln(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = yt(i.clientDataJSON, 1, Ci), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== hl(Zu(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && Ae("assertion client data does not bind this upgrade context");
    const a = yt(i.authenticatorData, 37, Ci), c = ce(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((d, u) => d === c[u])) && Ae("assertion RP or UP/UV flags are invalid"), yt(i.signature, 1, Ci), i.userHandle !== null && yt(i.userHandle, 0, Ci), Mt(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof m && n.code !== "standard_upgrade_context_invalid" ? n : new m("authorization_result_invalid", "invalid standard upgrade assertion");
  }
}
async function z3(e, t, n) {
  if (t.aborted) throw t.reason;
  if (!n) {
    const a = await navigator.credentials.get({
      publicKey: D3(e),
      signal: t
    });
    if (t.aborted) throw t.reason;
    if (!a) throw new Error("passkey-cancelled");
    return { kind: "assertion", assertion: Ho(ao(a), e) };
  }
  if (!e.factors.some((a) => a.credentialId === n.credentialId))
    throw new m("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
  const r = Mt(e), i = Math.min(12e4, Math.floor(r));
  if (i <= 0) throw new m("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  const o = yt(n.prfSalt, 16, 128), s = await Mg(
    [{ credentialId: n.credentialId, prfSalt: o }],
    e.rpId,
    Zu(e),
    t,
    i
  );
  try {
    if (t.aborted) throw t.reason;
    return {
      kind: "standard-upgrade-unlock",
      assertion: Ho(s.assertion, e),
      prfOutput: ee(s.prfOutput),
      prfSalt: ee(s.prfSalt)
    };
  } finally {
    s.prfOutput.fill(0), o.fill(0);
  }
}
function M3(e, t) {
  if (e.length !== t.length) return !1;
  let n = 0;
  for (let r = 0; r < e.length; r += 1) n |= e[r] ^ t[r];
  return n === 0;
}
async function K3(e) {
  const t = { name: e.name, kind: "static" }, n = await Zr(e.plaintext, e.vmk, t), r = Yr(n, e.wrapMeta, t), i = e.transformEnvelopeForTest ? e.transformEnvelopeForTest(r) : r;
  let o;
  try {
    const s = _t(i);
    if (o = await cn(
      s.sealed,
      e.vmk,
      ai(e.name, s.recordMetadata)
    ), !M3(o, e.plaintext))
      throw new m("upgrade_self_verify_failed", "sealed envelope failed byte-for-byte self-verification");
    return i;
  } catch (s) {
    throw s instanceof m && s.code === "upgrade_self_verify_failed" ? s : new m("upgrade_self_verify_failed", "sealed envelope could not be reopened for self-verification");
  } finally {
    o?.fill(0);
  }
}
function F3() {
  const e = crypto.getRandomValues(new Uint8Array(18));
  return `upg_${hl(e)}`;
}
function oc(e = "upgrade session cancelled") {
  He && Rn(He, e);
}
function Yu() {
  Tr += 1, oc("vault locked"), Gu("vault locked");
}
async function j3(e = Date.now()) {
  const t = ++Tr;
  oc("upgrade session superseded");
  const n = await hg();
  if (Tr !== t)
    throw n.destroy(), new m("upgrade_session_invalid", "sandbox upgrade session was invalidated during initialization", !0);
  oc("upgrade session superseded");
  const r = F3();
  return He = {
    id: r,
    keypair: n,
    createdAt: e,
    controller: new AbortController(),
    unlockingWrapMeta: null,
    authorized: null
  }, {
    upgradeSessionId: r,
    recipientPublicKey: n.publicKeyB64,
    recipientPublicKeySha256: n.publicKeySha256
  };
}
function ws(e, t = Date.now()) {
  if (!He || He.id !== e)
    throw new m("upgrade_session_invalid", "no active sandbox upgrade session matches this id");
  if (t - He.createdAt > P3)
    throw Tr += 1, Rn(He, "upgrade session expired"), new m("upgrade_session_expired", "sandbox upgrade session expired", !0);
  return He;
}
function V3(e, t = Date.now()) {
  return ws(e, t).controller.signal;
}
async function q3(e, t, n, r = Date.now()) {
  const i = ws(e, r);
  i.unlockingWrapMeta = t;
  try {
    return await n();
  } finally {
    i.unlockingWrapMeta = null;
  }
}
function Qs(e, t, n = Date.now()) {
  const r = ws(e, n);
  if (r.authorized !== null)
    throw new m("upgrade_session_used", "this sandbox upgrade session was already authorized");
  if (t.recipientPublicKeySha256 !== r.keypair.publicKeySha256)
    throw new m(
      "upgrade_recipient_key_mismatch",
      "upgrade context recipientPublicKeySha256 does not match this sandbox session key"
    );
}
function W3(e, t, n, r = Date.now()) {
  const i = ws(e, r);
  if (t.recipientPublicKeySha256 !== i.keypair.publicKeySha256)
    throw new m(
      "upgrade_recipient_key_mismatch",
      "upgrade context recipientPublicKeySha256 does not match this sandbox session key"
    );
  i.authorized = {
    requestId: t.challengeId,
    secretName: t.target.name,
    fields: [...t.target.fields],
    wrapMeta: n
  };
}
async function G3(e) {
  const t = ws(e.upgradeSessionId, e.now);
  He = null, to.set(t.id, t);
  try {
    Ei(t);
    const n = t.authorized;
    if (!n)
      throw new m("upgrade_session_unauthorized", "sandbox upgrade session has not been authorized");
    if (!Er(e.wrapMeta, n.wrapMeta))
      throw new m("upgrade_root_mismatch", "vault root does not match the authorized upgrade session");
    if (e.requestId !== n.requestId)
      throw new m("upgrade_request_mismatch", "requestId does not match the authorized upgrade challenge");
    if (e.items.length !== n.fields.length)
      throw new m("upgrade_fields_mismatch", "blind-box item count does not match authorized fields");
    const r = new Set(n.fields), i = /* @__PURE__ */ new Set(), o = /* @__PURE__ */ new Set();
    let s = !1;
    for (const c of e.items) {
      if (!r.has(c.field) || i.has(c.field))
        throw new m("upgrade_fields_mismatch", "blind-box fields do not match the authorized field set");
      i.add(c.field);
      const d = c.name === n.secretName, u = c.name === `${n.secretName}.${c.field}`;
      if (!d && !u)
        throw new m("upgrade_record_name_mismatch", "blind-box record name does not match the authorized secret");
      if (d) {
        if (s)
          throw new m("upgrade_record_name_mismatch", "multiple items claimed the default secret record name");
        s = !0;
      }
      if (o.has(c.name))
        throw new m("upgrade_record_name_mismatch", "duplicate blind-box record name");
      o.add(c.name);
    }
    const a = [];
    for (const c of e.items) {
      Ei(t);
      let d;
      try {
        try {
          d = await t.keypair.openRaw(c.blindBox, e.requestId, c.name);
        } catch (l) {
          throw Ei(t), l;
        }
        Ei(t);
        const u = await K3({
          name: c.name,
          plaintext: d,
          vmk: e.vmk,
          wrapMeta: e.wrapMeta,
          ...e.transformEnvelopeForTest ? { transformEnvelopeForTest: (l) => e.transformEnvelopeForTest(l, c) } : {}
        });
        Ei(t), a.push({ field: c.field, name: c.name, envelope: u });
      } finally {
        d?.fill(0);
      }
    }
    return Ei(t), { envelopes: a };
  } finally {
    Rn(t, "upgrade session completed");
  }
}
function i0(e) {
  if (e === void 0) {
    Tr += 1, oc("upgrade session cancelled"), Gu("upgrade session cancelled");
    return;
  }
  const t = He && He.id === e ? He : null, n = to.get(e) ?? null;
  !t && !n || (Tr += 1, t && Rn(t, "upgrade session cancelled"), n && n !== t && Rn(n, "upgrade session cancelled"));
}
function pa(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new m("invalid_payload", "reveal material must be an object");
  return e;
}
function ea(e) {
  if (typeof e != "string" || e.length === 0) throw new m("invalid_payload", "reveal material requires nonempty strings");
  return e;
}
function sc(e) {
  return e && typeof e == "object" && (Object.values(e).forEach(sc), Object.freeze(e)), e;
}
function Z3(e) {
  const t = { ciphertext: e.ciphertext, nonce: e.nonce, wrap_meta: e.wrap_meta };
  return Vt(t), Z(ce(new TextEncoder().encode(ye(t))));
}
function o0(e) {
  mu({ context: e.context, expectedPurpose: "reveal", secret: { name: e.material.name, kind: "static" } });
  const t = e.context.release, n = t?.envelopeHash;
  if (!t || t.name !== e.material.name || !n || typeof n != "object" || Array.isArray(n))
    throw new m("invalid_reveal_binding", "reveal approval does not bind this envelope");
  const r = n;
  if (Object.keys(r).length !== 2 || r.alg !== "sha256" || typeof r.digest != "string" || !/^[0-9a-f]{64}$/.test(r.digest) || r.digest !== Z3(e.material.envelope))
    throw new m("invalid_reveal_binding", "reveal approval does not bind this envelope");
}
const Y3 = /* @__PURE__ */ new Set(["material", "context", "fieldType"]), X3 = /* @__PURE__ */ new Set(["name", "envelope", "kind"]), J3 = /* @__PURE__ */ new Set(["ciphertext", "nonce", "wrap_meta"]);
function Sd(e, t, n) {
  for (const r of Object.keys(e))
    if (!t.has(r)) throw new m("invalid_payload", `${n} has unknown fields`);
}
function Q3(e) {
  Vt(e);
  const t = pa(structuredClone(e));
  Sd(t, Y3, "reveal request");
  const n = pa(t.material);
  if (Sd(n, X3, "reveal material"), n.kind !== void 0 && n.kind !== null && n.kind !== "static")
    throw new m("invalid_payload", "reveal material kind must be static");
  const r = pa(n.envelope);
  Sd(r, J3, "reveal envelope");
  let i;
  if (t.fieldType !== void 0) {
    if (t.fieldType !== "secret" && t.fieldType !== "totp")
      throw new m("invalid_payload", "reveal fieldType must be secret or totp");
    i = t.fieldType;
  }
  const o = sc({
    material: { name: ea(n.name), envelope: {
      ciphertext: ea(r.ciphertext),
      nonce: ea(r.nonce),
      wrap_meta: ea(r.wrap_meta)
    } },
    context: gu(t.context),
    ...i !== void 0 ? { fieldType: i } : {}
  });
  return o0(o), o;
}
const yl = 128, e8 = /^[A-Za-z_][A-Za-z0-9_]*$/, s0 = /^[a-z][a-z0-9_]{0,63}$/;
function t8(e) {
  const t = e.indexOf("."), n = t < 0 ? e : e.slice(0, t), r = t < 0 ? null : e.slice(t + 1);
  if (!e8.test(n) || r !== null && !s0.test(r))
    throw new m("invalid_payload", "reveal record name is invalid");
  return { secret: n, field: r };
}
function n8(e) {
  Vt(e);
  const t = pa(e), n = !Object.hasOwn(t, "items");
  if (!n) {
    for (const c of Object.keys(t))
      if (c !== "items" && c !== "defaultFieldLabel") throw new m("invalid_payload", "reveal request has unknown fields");
  }
  const r = n ? [t] : t.items;
  if (!Array.isArray(r) || r.length < 1 || r.length > yl)
    throw new m("invalid_payload", `reveal items must hold 1 to ${yl} fields`);
  const i = n ? void 0 : t.defaultFieldLabel;
  if (i !== void 0 && (typeof i != "string" || !s0.test(i)))
    throw new m("invalid_payload", "reveal defaultFieldLabel is invalid");
  const o = /* @__PURE__ */ new Set();
  let s;
  const a = r.map((c) => {
    const d = Q3(c), u = t8(d.material.name);
    if (s !== void 0 && u.secret !== s) throw new m("invalid_payload", "reveal items must belong to one secret");
    if (o.has(d.material.name)) throw new m("invalid_payload", "reveal items must be distinct fields");
    return s = u.secret, o.add(d.material.name), sc({ ...d, field: u.field });
  });
  return sc({ secret: s, items: a, ...i !== void 0 ? { defaultFieldLabel: i } : {} });
}
const Bh = 30, Ph = 6, $h = 300, r8 = 512, i8 = 4096;
function o8(e) {
  const t = e.trim().toUpperCase();
  if (t === "SHA1" || t === "SHA-1") return "SHA-1";
  if (t === "SHA256" || t === "SHA-256") return "SHA-256";
  if (t === "SHA512" || t === "SHA-512") return "SHA-512";
  throw new Error("unsupported TOTP algorithm");
}
function s8(e) {
  return e >= 65 && e <= 90 ? e - 65 : e >= 97 && e <= 122 ? e - 97 : e >= 50 && e <= 55 ? e - 50 + 26 : -1;
}
function Oh(e) {
  const t = [];
  let n = !1;
  try {
    for (let d = 0; d < e.length; d += 1) {
      const u = e.charCodeAt(d);
      if (u === 32 || u === 45 || u === 9 || u === 13 || u === 10) continue;
      if (u === 61) {
        n = !0;
        continue;
      }
      if (n) throw new Error("invalid Base32 padding");
      const l = s8(u);
      if (l < 0) throw new Error("invalid Base32 character in TOTP secret");
      t.push(l);
    }
    if (t.length === 0) throw new Error("TOTP Base32 secret is empty");
    const r = t.length % 8;
    if (r === 1 || r === 3 || r === 6) throw new Error("invalid Base32 length");
    const i = Math.floor(t.length * 5 / 8);
    if (i === 0) throw new Error("TOTP Base32 secret decoded to zero bytes");
    if (i > r8) throw new Error("TOTP secret exceeds maximum length");
    const o = new Uint8Array(i);
    let s = 0, a = 0, c = 0;
    for (let d = 0; d < t.length; d += 1)
      a = a << 5 | t[d], c += 5, c >= 8 && (c -= 8, o[s++] = a >>> c & 255);
    return o.subarray(0, s);
  } finally {
    t.fill(0);
  }
}
function a8(e) {
  if (e.length > i8) throw new Error("TOTP seed input exceeds maximum length");
  const t = e.trim();
  if (!t) throw new Error("TOTP seed input is empty");
  if (t.slice(0, 10).toLowerCase() === "otpauth://") {
    const n = t.slice(10), r = n.indexOf("?");
    if (r < 0) throw new Error("otpauth URI is missing query parameters");
    if (n.slice(0, r).split("/")[0]?.toLowerCase() !== "totp") throw new Error("only otpauth://totp URIs are supported");
    const o = n.indexOf("#", r + 1), s = o >= 0 ? n.slice(r + 1, o) : n.slice(r + 1), a = new URLSearchParams(s), c = a.get("secret");
    if (!c) throw new Error("otpauth URI is missing secret parameter");
    const d = a.get("algorithm"), u = d && d.trim() ? o8(d) : "SHA-1", l = a.get("digits");
    let f = Ph;
    if (l !== null && l.trim() !== "") {
      const w = Number(l.trim());
      if (w !== 6 && w !== 8) throw new Error("TOTP digits must be 6 or 8");
      f = w;
    }
    const p = a.get("period");
    let h = Bh;
    if (p !== null && p.trim() !== "") {
      const w = Number(p.trim());
      if (!Number.isInteger(w) || w < 1 || w > $h)
        throw new Error(`TOTP period must be between 1 and ${$h} seconds`);
      h = w;
    }
    return {
      secret: Oh(c),
      algorithm: u,
      digits: f,
      period: h
    };
  }
  return {
    secret: Oh(t),
    algorithm: "SHA-1",
    digits: Ph,
    period: Bh
  };
}
function c8(e) {
  e?.secret.fill(0);
}
function d8(e) {
  const t = Math.floor(e.length / 2);
  return t > 0 ? `${e.slice(0, t)} ${e.slice(t)}` : e;
}
async function Ed(e, t) {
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
    const d = s[s.length - 1] & 15, u = (s[d] & 127) << 24 | (s[d + 1] & 255) << 16 | (s[d + 2] & 255) << 8 | s[d + 3] & 255, l = 10 ** e.digits, f = String((u >>> 0) % l).padStart(e.digits, "0"), p = e.period - n % e.period;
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
const l8 = "••••••••";
function ta(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function u8(e) {
  return wt(async (t) => {
    const n = [], r = [], i = [];
    try {
      if (t.aborted) throw ta(t);
      if (e.abortSignal?.aborted) throw ta(e.abortSignal);
      const o = e.rows.length === 1, s = e.rows.length > 0 && e.rows.every((g) => g.fieldType === "totp"), a = ls(
        s ? "plaintext.totpTitle" : "plaintext.title",
        Te(e.name),
        s ? "plaintext.totpBody" : "plaintext.body"
      ), c = document.createElement("div");
      c.className = "secret-rows";
      const d = Xa();
      d.classList.add("secret-status"), d.setAttribute("role", "status");
      const u = (g) => {
        if (g === null) {
          d.textContent = "";
          return;
        }
        Q(d, g);
      }, l = e.clipboard ?? ((g) => navigator.clipboard.writeText(g)), f = [];
      let p = !1, h = !1;
      const w = /* @__PURE__ */ new Set(), y = (g) => new TextDecoder().decode(g.value);
      for (const g of e.rows) {
        const v = document.createElement("div");
        v.className = "secret-row";
        const O = g.label ?? X("plaintext.valueLabel"), T = document.createElement("span");
        T.className = "secret-row-label", T.textContent = O;
        const C = document.createElement("div");
        if (C.className = "secret-row-actions", g.fieldType === "totp") {
          const S = document.createElement("div");
          S.className = "secret-row-totp";
          let E = null;
          try {
            E = a8(y(g)), n.push(E);
          } catch {
            E = null;
          } finally {
            g.value.fill(0);
          }
          const x = kt("plaintext.copy");
          if (x.classList.add("secondary", "secret-row-button"), x.setAttribute("aria-label", X("plaintext.copyRow", { label: O })), E) {
            const k = E, _ = document.createElement("span");
            _.className = "secret-row-totp-code";
            const B = document.createElement("span");
            B.className = "secret-row-totp-timer", S.append(_, B);
            let A = null, I = null, P = null, R = null, H = "", F = -1;
            i.push(() => {
              A = null, I = null, P = null, R = null;
            });
            const D = (z) => {
              const W = Math.floor(z / k.period);
              return A && A.counter === W && z < A.expiresAtUnix ? A : I && I.counter === W && z < I.expiresAtUnix ? (A = I, I = null, A) : null;
            }, K = (z, W) => {
              if (p) return;
              z.code !== H && (H = z.code, _.textContent = d8(z.code));
              const G = Math.max(1, z.expiresAtUnix - W);
              G !== F && (F = G, B.textContent = X("plaintext.totpCountdown", { seconds: G }), G <= 5 ? B.classList.add("secret-row-totp-timer-urgent") : B.classList.remove("secret-row-totp-timer-urgent"));
              const se = z.counter + 1;
              !I && R !== se && (R = se, Ed(k, z.expiresAtUnix).then(
                (ie) => {
                  p || (I = { counter: se, code: ie.code, expiresAtUnix: ie.expiresAtUnix });
                },
                () => {
                  R === se && (R = null);
                }
              ));
            }, j = () => {
              if (p) return;
              const z = Math.floor(Date.now() / 1e3), W = D(z);
              if (W) {
                K(W, z);
                return;
              }
              const G = Math.floor(z / k.period);
              P !== G && (P = G, Ed(k, z).then((se) => {
                p || (A = { counter: G, code: se.code, expiresAtUnix: se.expiresAtUnix }, I = null, R = null, K(A, Math.floor(Date.now() / 1e3)));
              }, () => {
                p || (P === G && (P = null), _.textContent = "", B.textContent = X("plaintext.totpInvalid"));
              }));
            };
            j(), r.push(setInterval(j, 500));
            let q = !g.prepareCopy;
            f.push({ node: x, reset: () => {
              Q(x, "plaintext.copy"), x.setAttribute("aria-label", X("plaintext.copyRow", { label: O }));
            } }), x.addEventListener("click", () => {
              if (p || h) return;
              h = !0, x.disabled = !0;
              const z = new AbortController();
              w.add(z);
              const W = () => {
                if (!(z.signal.aborted || p)) {
                  g.prepareCopy && (q = !1);
                  for (const se of f) se.reset();
                  Q(x, "plaintext.copied"), x.setAttribute("aria-label", X("plaintext.copiedRow", { label: O })), u(null);
                }
              };
              let G;
              if (g.prepareCopy && !q)
                G = g.prepareCopy(z.signal).then(() => {
                  z.signal.aborted || p || (q = !0, u(o ? "plaintext.copyReady" : Me("plaintext.copyReadyRow", { label: O })));
                });
              else {
                const se = D(Math.floor(Date.now() / 1e3));
                se ? G = l(se.code).then(W) : G = Ed(k, Math.floor(Date.now() / 1e3)).then((ie) => {
                  if (!(z.signal.aborted || p))
                    return l(ie.code);
                }).then(W);
              }
              G.then(
                () => {
                },
                () => {
                  !z.signal.aborted && !p && u("plaintext.copyFailed");
                }
              ).finally(() => {
                w.delete(z), h = !1, p || (x.disabled = !1);
              });
            });
          } else {
            const k = document.createElement("span");
            k.className = "secret-row-totp-invalid", k.textContent = X("plaintext.totpInvalid"), S.append(k), x.disabled = !0;
          }
          C.append(x), v.append(T, S, C), c.append(v);
          continue;
        }
        const U = document.createElement("pre");
        U.className = "secret-row-value plaintext";
        let L = o;
        const $ = () => {
          if (U.textContent = "", L) {
            U.textContent = y(g), U.classList.remove("secret-row-hidden");
            return;
          }
          const S = document.createElement("span");
          S.setAttribute("aria-hidden", "true"), S.textContent = l8;
          const E = document.createElement("span");
          E.className = "secret-row-spoken", E.textContent = X("plaintext.hiddenValue"), U.append(S, E), U.classList.add("secret-row-hidden");
        };
        if ($(), !o) {
          const S = kt("plaintext.show");
          S.classList.add("secondary", "secret-row-button"), S.setAttribute("aria-label", X("plaintext.showRow", { label: O })), S.addEventListener("click", () => {
            p || (L = !L, $(), Q(S, L ? "plaintext.hide" : "plaintext.show"), S.setAttribute("aria-label", X(L ? "plaintext.hideRow" : "plaintext.showRow", { label: O })));
          }), C.append(S);
        }
        const N = kt("plaintext.copy");
        N.classList.add("secondary", "secret-row-button"), N.setAttribute("aria-label", X("plaintext.copyRow", { label: O }));
        let M = !g.prepareCopy;
        f.push({ node: N, reset: () => {
          Q(N, "plaintext.copy"), N.setAttribute("aria-label", X("plaintext.copyRow", { label: O }));
        } }), N.addEventListener("click", () => {
          if (p || h) return;
          h = !0, N.disabled = !0;
          const S = new AbortController();
          w.add(S), (g.prepareCopy && !M ? g.prepareCopy(S.signal).then(() => {
            S.signal.aborted || p || (M = !0, u(o ? "plaintext.copyReady" : Me("plaintext.copyReadyRow", { label: O })));
          }) : l(y(g)).then(() => {
            if (!(S.signal.aborted || p)) {
              g.prepareCopy && (M = !1);
              for (const x of f) x.reset();
              Q(N, "plaintext.copied"), N.setAttribute("aria-label", X("plaintext.copiedRow", { label: O })), u(null);
            }
          })).then(
            () => {
            },
            () => {
              !S.signal.aborted && !p && u("plaintext.copyFailed");
            }
          ).finally(() => {
            w.delete(S), h = !1, p || (N.disabled = !1);
          });
        }), C.append(N), v.append(T, U, C), c.append(v);
      }
      const b = kt("common.done");
      re(a.card, c), re(a.card, d), re(a.card, b), await new Promise((g, v) => {
        const O = (U) => {
          if (!p) {
            p = !0;
            for (const L of w) L.abort(new Error("operation-superseded"));
            t.removeEventListener("abort", T), e.abortSignal?.removeEventListener("abort", C), U();
          }
        }, T = () => O(() => v(ta(t))), C = () => O(() => v(ta(e.abortSignal)));
        t.addEventListener("abort", T, { once: !0 }), e.abortSignal?.addEventListener("abort", C, { once: !0 }), b.addEventListener("click", () => O(g), { once: !0 });
      });
    } finally {
      for (const o of r) clearInterval(o);
      for (const o of i) o();
      for (const o of n) c8(o);
      for (const o of e.rows) o.value.fill(0);
      _c();
    }
  });
}
function a0(e) {
  const t = Ca(e);
  if (t.v !== 1 || !Array.isArray(t.copies) || t.copies.length === 0 || ["record_meta", "dek_nonce", "wrapped_dek"].some((n) => Object.hasOwn(t, n)) || t.scheme !== void 0 && t.scheme !== "machine-aesgcm-v1") throw new Error("protected HD requires an existing base/root wrap");
  for (const n of t.copies) {
    const r = zt(n);
    if (r.kind !== "passkey" || r.kdf !== "webauthn-prf-hkdf-sha256" || r.credential_id !== void 0 && (typeof r.credential_id != "string" || r.credential_id.length === 0)) throw new Error("invalid protected HD passkey copy");
    Kr(r.prf_salt, [32]), Kr(r.nonce, [12]), Kr(r.wrapped, [48]);
  }
  return e;
}
function Ch(e) {
  const t = Ca(e);
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return ye(t);
}
function c0(e, t, n) {
  const r = zt(e);
  an(r, ["envelope", "accounts", "expectedAccount0"]);
  const i = zt(r.envelope);
  if (an(i, ["ciphertext", "nonce", "wrap_meta"]), typeof i.ciphertext != "string" || typeof i.nonce != "string" || typeof i.wrap_meta != "string") throw new Error("invalid protected HD envelope");
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(t)) throw new Error("invalid protected HD name");
  const o = i, s = _t(o);
  if (s.recordMetadata?.kind !== "hd-seed" || Ch(o.wrap_meta) !== Ch(n)) throw new Error("protected HD result root mismatch");
  const a = si({ kind: "hd-seed", profile: Wi, accounts: r.accounts });
  if (ye(a) !== ye(s.recordMetadata)) throw new Error("protected HD result table mismatch");
  const c = zt(r.expectedAccount0);
  an(c, ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"]);
  const d = gc(a.accounts[0]);
  if (ye(c) !== ye(d)) throw new Error("protected HD result account0 mismatch");
  return { envelope: { ...o }, accounts: a.accounts, expectedAccount0: d };
}
async function f8(e) {
  e.assertCurrent(), a0(e.wrapMeta);
  const t = rg(e.words, e.passphrase);
  let n, r, i;
  try {
    const o = Fo(t.seed);
    e.assertCurrent();
    const s = { kind: "hd-seed", profile: Wi, accounts: o }, a = ai(e.name, s);
    n = Tk(t);
    const c = await Zr(n, e.vmk, a);
    e.assertCurrent();
    const u = { envelope: Yr(c, e.wrapMeta, a), accounts: o, expectedAccount0: gc(o[0]) };
    r = await cn(c, e.vmk, a), e.assertCurrent(), i = eg(r);
    const l = (p, h) => p.length === h.length && p.every((w, y) => w === h[y]);
    if (!l(i.entropy, t.entropy) || !l(i.seed, t.seed) || i.passphraseRequired !== t.passphraseRequired || ye(Fo(i.seed)) !== ye(o)) throw new Error("protected HD creation reopen mismatch");
    const f = c0(u, e.name, e.wrapMeta);
    return e.assertCurrent(), f;
  } finally {
    n?.fill(0), r?.fill(0), Fd(i), Fd(t);
  }
}
const d0 = 21e5;
function l0(e) {
  try {
    const t = zt(e);
    if (an(t, ["name", "mode", "wrapMeta"]), typeof t.name != "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(t.name) || t.mode !== "create" && t.mode !== "import") throw new Error("invalid protected HD name/mode");
    return { name: t.name, mode: t.mode, wrapMeta: a0(t.wrapMeta) };
  } catch {
    throw new m("invalid_payload", "sealHdWallet requires only name, create/import mode and an existing base root");
  }
}
function ri(e) {
  const t = e.deadlineAt - Date.now();
  if (!Number.isSafeInteger(e.deadlineAt) || t <= 0 || t > d0) throw new m("authorization_window_timeout", "protected HD window expired", !0);
  return t;
}
function p8(e) {
  const t = zt(e);
  if (an(t, ["kind", "name", "mode", "wrapMeta", "deadlineAt"]), t.kind !== "protected-hd-wallet" || typeof t.deadlineAt != "number") throw new m("invalid_payload", "invalid protected HD window request");
  const r = { ...l0({ name: t.name, mode: t.mode, wrapMeta: t.wrapMeta }), kind: "protected-hd-wallet", deadlineAt: t.deadlineAt };
  return ri(r), Object.freeze(r);
}
function ac(e, t) {
  try {
    const n = zt(e);
    if (an(n, ["kind", "envelope", "accounts", "expectedAccount0"]), n.kind !== "sealed-hd-wallet") throw new Error("invalid result kind");
    return ri(t), { kind: "sealed-hd-wallet", ...c0({ envelope: n.envelope, accounts: n.accounts, expectedAccount0: n.expectedAccount0 }, t.name, t.wrapMeta) };
  } catch (n) {
    throw n instanceof m ? n : new m("authorization_result_invalid", "protected HD result is invalid");
  }
}
async function h8(e, t, n) {
  const r = new AbortController(), i = () => t.reason instanceof Error ? t.reason : new m("authorization_cancelled", "protected HD operation cancelled", !0), o = () => r.abort(i());
  t.addEventListener("abort", o, { once: !0 }), t.aborted && o();
  const s = () => {
    if (r.signal.aborted) throw r.signal.reason;
    ri(e);
  };
  let a, c;
  const d = (u) => c ? Promise.reject(new m("authorization_result_invalid", "protected HD wallet is already being sealed")) : (c = (async () => {
    let l, f, p, h = [];
    try {
      s(), h = ei(e.wrapMeta);
      const w = await Yo(h, lt(), r.signal);
      l = w.prfOutput, f = w.prfSalt, s(), p = await cg(e.wrapMeta, { kind: "passkey", prfOutput: l, prfSalt: f }), s();
      const y = await f8({ name: e.name, words: u.words, passphrase: u.passphrase, vmk: p, wrapMeta: e.wrapMeta, assertCurrent: s });
      if (s(), ye(y.accounts) !== ye(u.reviewedAccounts)) throw new m("authorization_result_invalid", "protected HD reviewed account table changed");
      a = ac({ kind: "sealed-hd-wallet", ...y }, e);
    } finally {
      l?.fill(0), f?.fill(0), p?.fill(0), h.forEach((w) => w.prfSalt.fill(0)), u.words = "", u.passphrase = "", u.reviewedAccounts = [];
    }
  })(), c);
  try {
    if (s(), await n(e, r.signal, d), c && await c, s(), !a) throw new m("authorization_result_invalid", "protected HD wallet was not sealed");
    return ac(a, e);
  } catch (u) {
    throw r.abort(u), c && await c.catch(() => {
    }), u;
  } finally {
    t.removeEventListener("abort", o);
  }
}
const y8 = [12, 15, 18, 21, 24];
function wl(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean);
}
const w8 = new Set(oo);
function g8(e, t = 3) {
  for (let n = Math.min(4, e.length); n >= 1; n -= 1) {
    const r = e.slice(0, n), i = oo.filter((o) => o.startsWith(r));
    if (i.length > 0) return i.slice(0, t);
  }
  return [];
}
function Rh(e) {
  const t = wl(e);
  if (t.length === 0) return { ok: !1, reason: "empty" };
  const n = t.findIndex((r) => !w8.has(r));
  return n >= 0 ? { ok: !1, reason: "unknown-word", position: n + 1, word: t[n], suggestions: g8(t[n]) } : y8.includes(t.length) ? Ek(t.join(" "), oo) ? { ok: !0, words: t } : { ok: !1, reason: "checksum" } : { ok: !1, reason: "count", count: t.length };
}
function m8(e, t = Math.random) {
  const n = /* @__PURE__ */ new Set();
  for (; n.size < 3; ) n.add(1 + Math.floor(t() * e.length));
  const r = [...n].sort((c, d) => c - d), i = new Set(r.map((c) => e[c - 1])), o = new Set(i), s = (c) => {
    const d = c.filter((l) => !o.has(l));
    if (d.length === 0) return null;
    const u = d[Math.floor(t() * d.length)];
    return o.add(u), u;
  }, a = [...new Set(e)];
  return r.map((c) => {
    const d = e[c - 1], u = [];
    for (; u.length < 2; ) u.push(s(a) ?? s(oo));
    const l = [d, ...u];
    for (let f = l.length - 1; f > 0; f -= 1) {
      const p = Math.floor(t() * (f + 1));
      [l[f], l[p]] = [l[p], l[f]];
    }
    return { position: c, options: l, answer: d };
  });
}
const Uh = (e, t) => e.every((n) => t[n.position] === n.answer);
async function b8(e, t) {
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
function v8() {
  const e = new Uint32Array(1);
  return crypto.getRandomValues(e), e[0] / 2 ** 32;
}
function x8(e, t = v8) {
  return m8(e, t);
}
function J(e, t, n) {
  const r = document.createElement(e);
  return r.className = `${t} dynamic`, n !== void 0 && Q(r, n), r;
}
function u0(e) {
  const t = document.createElement(e);
  return t.className = e === "textarea" ? "field textarea" : "field", t.setAttribute("autocomplete", "off"), t.setAttribute("autocapitalize", "off"), t.setAttribute("autocorrect", "off"), t.setAttribute("spellcheck", "false"), t instanceof HTMLInputElement && (t.type = "password"), t;
}
const cc = "http://www.w3.org/2000/svg", k8 = ["M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0", "M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0"], S8 = [
  "M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49",
  "M14.084 14.158a3 3 0 0 1-4.242-4.242",
  "M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143",
  "m2 2 20 20"
];
function E8(e) {
  const t = document.createElementNS(cc, "svg"), n = {
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "2",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true"
  };
  for (const [r, i] of Object.entries(n)) t.setAttribute(r, i);
  for (const r of e ? S8 : k8) {
    const i = document.createElementNS(cc, "path");
    i.setAttribute("d", r), t.append(i);
  }
  return t;
}
function A8(e) {
  const t = document.createElementNS(cc, "svg");
  for (const [r, i] of Object.entries({ viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round" })) t.setAttribute(r, i);
  const n = document.createElementNS(cc, "path");
  return n.setAttribute("d", e ? "m6 9 6 6 6-6" : "m9 18 6-6-6-6"), t.append(n), t;
}
let _8 = 0;
function Ad(e) {
  const t = J("div", "hd-field"), n = `hd-passphrase-${++_8}`, r = J("label", "hd-field-label", e);
  r.htmlFor = n;
  const i = J("div", "hd-secret-row"), o = u0("input");
  o.id = n;
  const s = document.createElement("button");
  s.type = "button", s.className = "hd-reveal", s.setAttribute("aria-controls", n);
  const a = J("span", "hd-reveal-label"), c = (d) => {
    o.type = d ? "text" : "password", s.setAttribute("aria-pressed", String(d)), Q(a, d ? "hd.hideValue" : "hd.showValue"), s.textContent = "", s.append(E8(d), a);
  };
  return s.addEventListener("click", () => c(o.type === "password")), c(!1), i.append(o, s), t.append(r, i), { wrap: t, input: o, toggle: s, hide: () => c(!1) };
}
function I8(e, t, n) {
  return t === "" || !n && t.length < e.length ? "hint" : e === t ? "match" : "mismatch";
}
function Ai(e, ...t) {
  const n = J("div", `hd-notice hd-notice-${e}`);
  return n.setAttribute("role", e === "error" ? "alert" : "note"), t.forEach((r, i) => n.append(J("span", i === 0 && t.length > 1 ? "hd-notice-lead" : "hd-notice-text", r))), n;
}
function _d(e) {
  const t = J("ol", "hd-stepper");
  return f0(t, "hd.stepsLabel"), ["hd.stepSetup", "hd.stepBackup", "hd.stepCheck"].forEach((n, r) => {
    const i = r + 1, o = document.createElement("li");
    o.className = i < e ? "done" : i === e ? "current" : "", i === e && o.setAttribute("aria-current", "step");
    const s = document.createElement("span");
    s.className = "hd-step-dot", s.textContent = i < e ? "✓" : String(i);
    const a = document.createElement("span");
    a.className = "hd-step-name", Q(a, n), o.append(s, a), t.append(o);
  }), t;
}
function f0(e, t) {
  const n = document.createElement("span");
  Q(n, t), e.setAttribute("aria-label", n.textContent ?? "");
}
function Lh(e, t, n) {
  const r = J("div", "hd-fold"), i = document.createElement("button");
  i.type = "button", i.className = "hd-fold-header";
  const o = J("span", "hd-fold-chevron");
  o.setAttribute("aria-hidden", "true");
  const s = J("span", "hd-fold-title", e), a = J("span", "hd-fold-hint");
  i.append(o, s, a);
  const c = J("div", "hd-fold-body"), d = () => {
    i.setAttribute("aria-expanded", String(n)), o.textContent = "", o.append(A8(n)), c.hidden = !n, a.hidden = n, Q(a, n ? Te("") : t());
  };
  return i.addEventListener("click", () => {
    n = !n, d();
  }), d(), r.append(i, c), { wrap: r, body: c, refresh: d };
}
function Hh(e, t = {}) {
  const n = J("ol", "hd-words");
  return f0(n, "hd.stepBackup"), t.hidden && (n.classList.add("hd-words-hidden"), n.setAttribute("aria-hidden", "true")), e.forEach((r, i) => {
    const o = document.createElement("li");
    t.bad === i && (o.className = "bad");
    const s = document.createElement("span");
    s.className = "hd-word-index", s.textContent = String(i + 1);
    const a = document.createElement("span");
    t.hidden ? Q(a, "hd.hiddenWord") : a.textContent = r, o.append(s, a), n.append(o);
  }), n;
}
function T8(e) {
  const t = gc(e), n = J("div", "hd-addresses"), r = [
    ["hd.reviewEvm", t.eth],
    ["hd.reviewBitcoin", t.btc_taproot],
    ["hd.reviewSolana", t.solana]
  ];
  for (const [i, o] of r) {
    const s = document.createElement("div");
    s.className = "hd-address";
    const a = document.createElement("span");
    a.className = "hd-address-label", Q(a, i);
    const c = document.createElement("span");
    c.className = "hd-address-value", c.textContent = o, s.append(a, c), n.append(s);
  }
  return n;
}
function Nh(e, t) {
  const n = rg(e, t);
  try {
    return Fo(n.seed);
  } finally {
    Fd(n);
  }
}
const B8 = 250, P8 = (e, t, n) => new Promise((r, i) => {
  const o = [];
  let s = [], a = "", c = "", d = "", u = [], l = {}, f = [], p = !1, h = !1, w = 0;
  const y = () => {
    for (const A of o.splice(0)) A();
  }, b = (A, I) => (y(), w += 1, ls(A, I)), g = (A) => {
    if (!p) {
      p = !0, t.removeEventListener("abort", v), y(), s = [], a = "", c = "", d = "";
      for (const I of u)
        I.answer = "", I.options.fill("");
      u = [], l = {}, f = [], _c(), A();
    }
  }, v = () => g(() => i(t.reason instanceof Error ? t.reason : new Error("operation-cancelled")));
  if (t.aborted) {
    v();
    return;
  }
  t.addEventListener("abort", v, { once: !0 });
  const O = "hd.title", T = Te(e.name), C = (A, I, P = !1, R = !1) => {
    const H = w;
    A.addEventListener("click", () => {
      if (!(p || H !== w || h && !R))
        try {
          I();
        } catch (F) {
          g(() => i(F));
        }
    }, { once: P });
  }, U = (A, I, P = "input") => {
    const R = w;
    A.addEventListener(P, (H) => {
      if (!(p || R !== w || h))
        try {
          I(H);
        } catch (F) {
          g(() => i(F));
        }
    });
  }, L = (A) => {
    const I = kt(A);
    return I.classList.add("secondary"), I;
  }, $ = () => {
    const A = L("common.cancel");
    return C(A, () => g(() => i(new Error("operation-cancelled"))), !0, !0), A;
  }, N = (A) => {
    o.push(() => {
      A.value = "";
    });
  }, M = (A) => {
    o.push(() => {
      A.textContent = "";
    });
  }, S = (A, I, P, R) => {
    if (h) return;
    h = !0;
    for (const F of ["input", "textarea", "button"])
      A.querySelectorAll(F).forEach((D) => {
        D !== I && (D.disabled = !0);
      });
    Q(P, "hd.working"), n(R).then(() => g(r), (F) => g(() => i(F)));
  }, E = () => {
    const A = () => !!(a || c);
    let I = !1;
    const P = () => I8(a, c, I), R = () => {
      const z = P();
      return z === "mismatch" ? "hd.passphraseMismatch" : z === "match" ? "hd.passphraseMatch" : a !== c ? "hd.passphraseConfirmPending" : "hd.passphraseHint";
    }, H = Lh("hd.passphraseTitle", () => a !== c ? R() : A() ? "hd.passphraseSet" : "hd.passphraseFolded", A()), F = Ad("hd.passphraseLabel"), D = Ad("hd.passphraseAgain");
    F.input.value = a, D.input.value = c;
    for (const z of [F, D])
      N(z.input), o.push(z.hide);
    const K = J("p", "hd-hint"), j = () => {
      c === "" && (I = !1);
      const z = P() === "mismatch";
      K.className = `hd-hint dynamic${z ? " hd-error" : P() === "match" ? " hd-ok" : ""}`, K.setAttribute("role", z ? "alert" : "status"), D.input.setAttribute("aria-invalid", String(z)), Q(K, R());
    }, q = () => {
      I = !0, j();
    };
    return U(D.input, q, "blur"), U(D.input, (z) => {
      z.key === "Enter" && q();
    }, "keydown"), C(D.toggle, q), U(D.input, () => {
      I = !1, j();
    }, "focus"), H.body.append(J("p", "hd-hint", "hd.passphraseBody"), F.wrap, D.wrap, K), { wrap: H.wrap, fields: [F, D], refresh: j };
  }, x = () => {
    const A = b(O, T);
    re(A.card, _d(1)), re(A.card, J("p", "hd-hint", "hd.generateHint"));
    const I = E(), P = kt("hd.generateCta"), R = () => {
      a = I.fields[0].input.value, c = I.fields[1].input.value, I.refresh(), P.disabled = a !== c;
    };
    I.fields.forEach((H) => U(H.input, R)), I.refresh(), P.disabled = a !== c, C(P, () => {
      if (a === c) {
        if (s.length === 0) {
          const H = new Uint8Array(16);
          try {
            crypto.getRandomValues(H), s = Pk(H).split(" ");
          } finally {
            H.fill(0);
          }
        }
        u.length === 0 && (u = x8(s)), k();
      }
    }), re(A.card, I.wrap), re(A.card, P), re(A.card, $());
  }, k = () => {
    const A = b(O, T);
    re(A.card, _d(2)), re(A.card, J("p", "hd-step-title", Me("hd.backupTitle", { count: s.length }))), re(A.card, J("p", "hd-hint", "hd.backupBody"));
    const I = J("div", "hd-backup");
    M(I);
    let P = !1;
    const R = (D) => {
      I.textContent = "";
      const K = J("div", "hd-words-frame");
      if (K.append(Hh(s, { hidden: D })), D) {
        const G = J("div", "hd-reveal-overlay"), se = L(Me("hd.backupShow", { count: s.length }));
        se.classList.add("hd-inline"), C(se, () => R(!1)), G.append(se, J("span", "hd-reveal-note", "hd.backupScreen")), K.append(G), I.append(K);
        return;
      }
      const j = J("div", "hd-word-tools"), q = L(P ? "hd.backupCopied" : "hd.backupCopy");
      q.classList.add("hd-inline");
      const z = w;
      C(q, () => {
        b8(s.join(" "), () => !p && z === w).then((G) => {
          !G || p || z !== w || (P = !0, Q(q, "hd.backupCopied"));
        }, () => {
        });
      });
      const W = L("hd.backupHide");
      W.classList.add("hd-inline"), C(W, () => R(!0)), j.append(q, W, J("span", "hd-hint", "hd.backupClipboard")), I.append(K, j);
    };
    R(!0), re(A.card, I), a && re(A.card, Ai("warning", "hd.passphraseBackupReminder")), re(A.card, Ai("note", "hd.backupAgentNote"));
    const H = L("hd.back");
    C(H, () => {
      l = {}, x();
    }, !0);
    const F = kt("hd.backupDone");
    C(F, () => _(), !0), re(A.card, F), re(A.card, H), re(A.card, $());
  }, _ = () => {
    const A = b(O, T);
    f = Nh(s.join(" "), a), re(A.card, _d(3)), re(A.card, J("p", "hd-step-title", "hd.checkTitle")), re(A.card, J("p", "hd-hint", "hd.checkBody"));
    const I = J("div", "hd-problem"), P = kt("hd.createCta");
    P.classList.add("hd-gated");
    const R = () => {
      const K = u.find((j) => l[j.position] && l[j.position] !== j.answer);
      I.textContent = "", K && I.append(Ai("error", Me("hd.checkWrong", { position: K.position }), Me("hd.checkWrongHint", { position: K.position }))), P.disabled = h || !Uh(u, l);
    };
    for (const K of u) {
      const j = J("div", "hd-quiz");
      j.setAttribute("role", "radiogroup");
      const q = J("span", "hd-field-label", Me("hd.checkWord", { position: K.position }));
      q.id = `hd-quiz-${K.position}`, j.setAttribute("aria-labelledby", q.id), j.append(q);
      const z = K.options.map((W) => {
        const G = document.createElement("button");
        return G.type = "button", G.className = "hd-option", G.setAttribute("role", "radio"), G.setAttribute("aria-checked", "false"), G.textContent = W, C(G, () => {
          l = { ...l, [K.position]: W }, z.forEach((se) => {
            const ie = se === G;
            se.setAttribute("aria-checked", String(ie)), se.classList.remove("selected", "wrong"), ie && se.classList.add(W === K.answer ? "selected" : "wrong");
          }), R();
        }), G;
      });
      j.append(...z), M(j), re(A.card, j);
    }
    R();
    const H = Xa(), F = L("hd.checkAgain"), D = $();
    C(F, () => {
      l = {}, f = [], k();
    }, !0), C(P, () => {
      P.disabled || !Uh(u, l) || S(A.card, D, H, { words: s.join(" "), passphrase: a, reviewedAccounts: f });
    }), re(A.card, I), re(A.card, J("p", "hd-hint", "hd.passkeyNote")), re(A.card, H), re(A.card, P), re(A.card, F), re(A.card, D);
  }, B = () => {
    const A = b(O, T);
    re(A.card, J("p", "hd-hint", "hd.importHint"));
    const I = J("label", "hd-field"), P = J("span", "hd-field-label", "hd.importLabel"), R = u0("textarea");
    R.rows = 3;
    const H = document.createElement("span");
    Q(H, "hd.importPlaceholder"), R.placeholder = H.textContent ?? "", R.value = d, N(R), I.append(P, R);
    const F = J("div", "hd-import-words"), D = J("div", "hd-import-verdict"), K = J("div", "hd-import-passphrase"), j = J("div", "hd-preview");
    for (const Ue of [F, D, j]) M(Ue);
    const q = Lh("hd.importPassphrase", () => "hd.importPassphraseFolded", !!a), z = Ad("hd.passphraseLabel");
    z.input.value = a, N(z.input), o.push(z.hide), q.body.append(z.wrap, J("p", "hd-hint", "hd.importPassphraseHint")), K.append(q.wrap);
    const W = Xa(), G = kt("hd.importCta"), se = $();
    G.classList.add("hd-gated");
    let ie = Rh(d), Pe = null, ot, Mn = 0;
    o.push(() => {
      ot !== void 0 && clearTimeout(ot), ot = void 0, Mn += 1, Pe = null;
    });
    const ui = () => ie.ok ? { words: ng(ie.words.join(" ")), passphrase: a } : null, _0 = () => {
      D.textContent = "";
      const Ue = wl(d);
      if (F.textContent = "", Ue.length > 0 ? F.append(Hh(Ue, { bad: !ie.ok && ie.reason === "unknown-word" ? ie.position - 1 : void 0 })) : F.append(J("p", "hd-hint", "hd.importLocal")), ie.ok)
        D.append(J("p", "hd-hint hd-ok", Me("hd.importOk", { count: ie.words.length })));
      else if (ie.reason === "unknown-word") {
        const Kn = Ai(
          "error",
          Me("hd.importUnknown", { position: ie.position, word: ie.word }),
          ...ie.suggestions[0] ? [Me("hd.importDidYouMean", { word: ie.suggestions[0] })] : []
        );
        if (ie.suggestions.length > 0) {
          const Fn = J("div", "hd-suggestions"), uo = ie.position;
          for (const tf of ie.suggestions) {
            const Hc = L(Me("hd.importUse", { word: tf }));
            Hc.classList.add("hd-inline"), C(Hc, () => {
              d = wl(d).map((I0, T0) => T0 === uo - 1 ? tf : I0).join(" "), R.value = d, Lc();
            }), Fn.append(Hc);
          }
          Kn.append(Fn);
        }
        D.append(Kn);
      } else ie.reason === "checksum" ? D.append(Ai("error", Me("hd.importChecksum", { count: Ue.length }), "hd.importChecksumHint")) : ie.reason === "count" && D.append(Ai("error", Me("hd.importCount", { count: ie.count })));
      K.hidden = !ie.ok;
    }, Qu = () => {
      j.textContent = "";
      const Ue = ui();
      if (G.disabled = h || !Pe || !Ue || Pe.words !== Ue.words || Pe.passphrase !== Ue.passphrase, !Pe || G.disabled) return;
      const Kn = J("div", "hd-preview-box"), Fn = J("p", "hd-preview-title");
      Fn.append(J("span", "hd-account-index", Me("hd.accountIndex", { account: 0 })), J("span", "", "hd.importPreviewTitle")), Kn.append(Fn, T8(Pe.accounts[0]), J("p", "hd-hint", "hd.btcTaprootInfo"), J("p", "hd-hint", "hd.importPreviewHint")), j.append(Kn);
    }, ef = () => {
      ot !== void 0 && clearTimeout(ot), ot = void 0, Pe = null, Mn += 1, Qu();
      const Ue = ui();
      if (!Ue) return;
      const Kn = Mn, Fn = w;
      ot = setTimeout(() => {
        if (ot = void 0, !(p || Fn !== w || Kn !== Mn))
          try {
            const uo = Nh(Ue.words, Ue.passphrase);
            if (p || Fn !== w || Kn !== Mn) return;
            Pe = { ...Ue, accounts: uo }, Qu();
          } catch (uo) {
            g(() => i(uo));
          }
      }, B8);
    }, Lc = () => {
      ie = Rh(d), _0(), ef();
    };
    U(R, () => {
      d = R.value, Lc();
    }), U(z.input, () => {
      a = z.input.value, ef();
    }), C(G, () => {
      const Ue = ui();
      G.disabled || !Ue || !Pe || Pe.words !== Ue.words || Pe.passphrase !== Ue.passphrase || S(A.card, se, W, { words: Ue.words, passphrase: Ue.passphrase, reviewedAccounts: Pe.accounts });
    }), Lc(), re(A.card, I), re(A.card, F), re(A.card, D), re(A.card, K), re(A.card, j), re(A.card, J("p", "hd-hint", "hd.passkeyNote")), re(A.card, W), re(A.card, G), re(A.card, se);
  };
  try {
    e.mode === "create" ? x() : B();
  } catch (A) {
    g(() => i(A));
  }
}), p0 = `avibe-vault-setup:v1:${xe.buildHash}:`, $8 = `avibe-vault-setup-result:${xe.buildHash}:`, O8 = `avibe-vault-setup-error:${xe.buildHash}:`, C8 = 300 * 1e3, _i = 300 * 1e3, Dh = 30 * 1e3, R8 = 8 * 1e3, U8 = 5 * 1e3, L8 = 1500, be = new O0();
let zh = !1;
function H8(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return (t.locale === "en" || t.locale === "zh") && (t.theme === "light" || t.theme === "dark");
}
function h0(e) {
  if (!H8(e))
    throw new m("invalid_payload", "appearance must include locale and theme");
  return e;
}
function N8(e) {
  return e == null ? null : h0(e);
}
function Oc(e) {
  const t = nE(e.locale);
  document.documentElement.setAttribute("data-theme", e.theme), t && sE();
}
function y0() {
  const e = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
  return { locale: rE(), theme: e };
}
function hn(e) {
  if (typeof e != "object" || e === null)
    throw new m("invalid_payload", "request payload must be an object");
  return e;
}
function w0(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new m("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function Be(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new m("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function Xu(e, t) {
  if (typeof e != "object" || e === null) throw new m("invalid_payload", `${t} must be an object`);
  return e;
}
function D8(e) {
  const t = Xu(e, "envelope");
  return {
    ciphertext: Be(t.ciphertext, "envelope.ciphertext"),
    nonce: Be(t.nonce, "envelope.nonce"),
    wrap_meta: Be(t.wrap_meta, "envelope.wrap_meta")
  };
}
function z8(e) {
  const t = Xu(e, "material");
  return { name: Be(t.name, "material.name"), envelope: D8(t.envelope) };
}
function M8(e) {
  const t = e == null ? {} : hn(e);
  return { wrapMeta: w0(t.wrapMeta, "wrapMeta") };
}
function g0(e) {
  const t = hn(e), n = !!t.existingProtectedVault;
  if (n && t.rootMetadata !== void 0)
    throw new m("invalid_payload", "vault root metadata cannot be replaced during setup");
  const r = t.registrationSurface;
  if (r !== void 0 && r !== "top-level")
    throw new m("invalid_payload", "invalid setup registration surface");
  return {
    vaultUserHandle: Be(t.vaultUserHandle, "vaultUserHandle"),
    displayName: Be(t.displayName, "displayName"),
    existingProtectedVault: n,
    ...r === "top-level" ? { registrationSurface: r } : {},
    authzCreationOptions: t.authzCreationOptions,
    ...t.rootMetadata !== void 0 ? { rootMetadata: t.rootMetadata } : {},
    ...t.policy !== void 0 ? { policy: cu(t.policy) } : {}
  };
}
function K8(e) {
  const t = hn(e);
  return {
    wrapMeta: Be(t.wrapMeta, "wrapMeta"),
    ...t.policy !== void 0 ? { policy: cu(t.policy) } : {}
  };
}
function F8(e) {
  const t = hn(e);
  if (!Array.isArray(t.items) || t.items.length === 0)
    throw new m("invalid_payload", "approveRelease requires a non-empty items array");
  return { items: t.items.map((n) => d3(n, z8)) };
}
function j8(e) {
  const t = hn(e);
  if (t.operation !== "delete_secret") throw new m("invalid_payload", "deleteAuthzAssertion only supports delete_secret");
  return {
    challengeId: Be(t.challengeId, "challengeId"),
    operation: "delete_secret",
    secretName: Be(t.secretName, "secretName"),
    webauthn: t.webauthn
  };
}
function m0() {
  if (typeof crypto.randomUUID == "function") return crypto.randomUUID();
  const e = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(e, (t) => t.toString(16).padStart(2, "0")).join("");
}
async function Mh(e) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(e)));
}
function V8(e) {
  return new Promise((t, n) => {
    const r = () => {
      n(Tt(e));
    };
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function q8(e) {
  for (const t of e)
    if (t.aborted) return Tt(t);
  return new Error("operation-superseded");
}
function ii(e) {
  const t = new AbortController(), n = [], r = (i) => {
    t.signal.aborted || t.abort(Tt(i));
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
async function Kh(e) {
  const t = ii(e.abortSignals);
  try {
    await Promise.race([
      XS(ei(e.wrapMeta), lt(), e.challenge, t.signal).catch((n) => {
        throw t.signal.aborted ? q8(e.abortSignals) : n;
      }),
      ...e.abortSignals.map((n) => V8(n))
    ]);
  } finally {
    t.cleanup();
  }
}
async function Cc(e) {
  await wt(async (t) => {
    const n = async (o, s) => {
      const a = ii([t, ...e.abortSignal ? [e.abortSignal] : []]);
      try {
        const c = await Hn(
          {
            prompt: Fh(e),
            wrapMeta: e.wrapMeta,
            passkey: e.passkey
          },
          a.signal,
          o,
          { onKeepOpen: e.keepOpen, knownTarget: s }
        );
        if (e.passkey === "unlock") {
          if (c.kind !== "unlock") throw new Error("authorization unlock result is missing");
          await us({
            wrapMeta: e.wrapMeta,
            currentRpId: lt(),
            assertion: {
              prfOutput: oe(c.prfOutput),
              prfSalt: oe(c.prfSalt)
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
        if (!b0(o)) throw o;
      }
    const i = e.authorizationWindow?.();
    if (i) {
      await n(i);
      return;
    }
    await at(Gb(Fh(e), "common.continue"), t, void 0, n);
  });
}
function Fh(e) {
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
function W8(e) {
  if ("kind" in e && e.kind === "protected-display")
    return {
      ...e,
      rows: e.rows.map(({ copyChallenge: n, ...r }) => ({ ...r, ...n ? { copyChallenge: ee(n) } : {} }))
    };
  if ("kind" in e) return e;
  const t = J6(e.prompt);
  return xb(t), { ...e, prompt: t };
}
function G8(e) {
  const t = hn(e);
  if (!t) throw new m("invalid_payload", "authorization request must be an object");
  if (t.kind === "protected-hd-wallet") return p8(t);
  if (t.kind === "protected-display") {
    for (const r of Object.keys(t))
      if (!["kind", "name", "rows", "wrapMeta", "notAfter"].includes(r)) throw new m("invalid_payload", "display request has unknown fields");
    if (!Array.isArray(t.rows) || t.rows.length < 1 || t.rows.length > yl)
      throw new m("invalid_payload", "display rows are invalid");
    if (t.notAfter !== void 0 && (typeof t.notAfter != "number" || !Number.isFinite(t.notAfter)))
      throw new m("invalid_payload", "display notAfter is invalid");
    return {
      kind: "protected-display",
      name: Be(t.name, "name"),
      wrapMeta: Be(t.wrapMeta, "wrapMeta"),
      ...t.notAfter !== void 0 ? { notAfter: t.notAfter } : {},
      rows: t.rows.map((r) => {
        const i = Xu(r, "row");
        for (const o of Object.keys(i))
          if (!["label", "value", "fieldType", "copyChallenge"].includes(o)) throw new m("invalid_payload", "display row has unknown fields");
        if (typeof i.value != "string") throw new m("invalid_payload", "display value must be a string");
        if (i.fieldType !== void 0 && i.fieldType !== "secret" && i.fieldType !== "totp")
          throw new m("invalid_payload", "display fieldType must be secret or totp");
        return {
          ...i.label !== void 0 ? { label: Be(i.label, "row.label") } : {},
          value: i.value,
          ...i.fieldType !== void 0 ? { fieldType: i.fieldType } : {},
          ...i.copyChallenge !== void 0 ? { copyChallenge: oe(Be(i.copyChallenge, "row.copyChallenge")) } : {}
        };
      })
    };
  }
  if (t.kind === "signing-policy-downgrade") {
    if (Object.keys(t).length !== 2 || !Object.hasOwn(t, "context"))
      throw new m("invalid_payload", "policy authorization request has unknown fields");
    return {
      kind: "signing-policy-downgrade",
      context: Jb(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      })
    };
  }
  if (t.kind === "standard-reveal") {
    if (Object.keys(t).length !== 2 || !Object.hasOwn(t, "context"))
      throw new m("invalid_payload", "standard reveal authorization request has unknown fields");
    return {
      kind: "standard-reveal",
      context: e0(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      })
    };
  }
  if (t.kind === "standard-upgrade") {
    const r = Object.hasOwn(t, "prfUnlock") ? ["kind", "context", "prfUnlock"] : ["kind", "context"];
    if (Object.keys(t).length !== r.length || !r.every((i) => Object.hasOwn(t, i)))
      throw new m("invalid_payload", "standard upgrade authorization request has unknown fields");
    return {
      kind: "standard-upgrade",
      context: r0(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      }),
      ...Object.hasOwn(t, "prfUnlock") ? { prfUnlock: Th(t.prfUnlock) } : {}
    };
  }
  if (t.kind === "standard-upgrade-key") {
    const r = Object.hasOwn(t, "prfUnlock") ? ["kind", "context", "prfUnlock"] : ["kind", "context"];
    if (Object.keys(t).length !== r.length || !r.every((i) => Object.hasOwn(t, i)))
      throw new m("invalid_payload", "standard upgrade key authorization request has unknown fields");
    return {
      kind: "standard-upgrade-key",
      context: sm(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      }),
      ...Object.hasOwn(t, "prfUnlock") ? { prfUnlock: Th(t.prfUnlock) } : {}
    };
  }
  if (t.kind === "standard-upgrade-key-verify") {
    if (Object.keys(t).length !== 3 || !Object.hasOwn(t, "context") || !Object.hasOwn(t, "stagedEnvelope"))
      throw new m("invalid_payload", "standard upgrade key verify request has unknown fields");
    const r = am(
      { context: t.context, stagedEnvelope: t.stagedEnvelope },
      { origin: window.location.origin, hostname: window.location.hostname }
    );
    return {
      kind: "standard-upgrade-key-verify",
      context: r.context,
      stagedEnvelope: r.stagedEnvelope
    };
  }
  if (t.kind !== void 0) throw new m("invalid_payload", "authorization request kind is invalid");
  const n = t.passkey;
  if (n !== "none" && n !== "unlock" && n !== "uv")
    throw new m("invalid_payload", "authorization passkey requirement is invalid");
  if (t.keepOpen !== void 0 && t.keepOpen !== !0) throw new m("invalid_payload", "authorization keepOpen is invalid");
  return xb(t.prompt), {
    prompt: t3(t.prompt),
    wrapMeta: Be(t.wrapMeta, "wrapMeta"),
    passkey: n,
    ...t.keepOpen === !0 ? { keepOpen: !0 } : {}
  };
}
function Z8(e) {
  return Wh("authorize", e, y0());
}
function Y8(e, t) {
  const n = hn(e);
  if (!n) throw new m("authorization_result_invalid", "authorization result is invalid");
  if ("kind" in t) {
    if (t.kind === "protected-hd-wallet") return ac(n, t);
    if (t.kind === "protected-display") {
      if (n.kind !== "displayed" || Object.keys(n).length !== 1) throw new m("authorization_result_invalid", "display result is invalid");
      return { kind: "displayed" };
    }
    if (t.kind === "signing-policy-downgrade" || t.kind === "standard-reveal") {
      if (n.kind !== "assertion" || !Object.hasOwn(n, "assertion") || Object.keys(n).length !== 2)
        throw new m("authorization_result_invalid", "authorization result kind is invalid");
      return { kind: "assertion", assertion: n.assertion };
    }
    if (t.kind === "standard-upgrade" || t.kind === "standard-upgrade-key") {
      if (t.prfUnlock) {
        if (n.kind !== "standard-upgrade-unlock" || !Object.hasOwn(n, "assertion") || !Object.hasOwn(n, "prfOutput") || !Object.hasOwn(n, "prfSalt") || Object.keys(n).length !== 4)
          throw new m("authorization_result_invalid", "authorization result kind is invalid");
        return {
          kind: "standard-upgrade-unlock",
          assertion: n.assertion,
          prfOutput: Be(n.prfOutput, "result.prfOutput"),
          prfSalt: Be(n.prfSalt, "result.prfSalt")
        };
      }
      if (n.kind !== "assertion" || !Object.hasOwn(n, "assertion") || Object.keys(n).length !== 2)
        throw new m("authorization_result_invalid", "authorization result kind is invalid");
      return { kind: "assertion", assertion: n.assertion };
    }
    if (t.kind === "standard-upgrade-key-verify") {
      if (n.kind !== "unlock" || !Object.hasOwn(n, "prfOutput") || !Object.hasOwn(n, "prfSalt") || Object.keys(n).length !== 3)
        throw new m("authorization_result_invalid", "authorization result kind is invalid");
      return {
        kind: "unlock",
        prfOutput: Be(n.prfOutput, "result.prfOutput"),
        prfSalt: Be(n.prfSalt, "result.prfSalt")
      };
    }
    throw new m("authorization_result_invalid", "authorization request kind is invalid");
  }
  if (n.kind === "confirmed") return { kind: "confirmed" };
  if (n.kind === "unlock")
    return {
      kind: "unlock",
      prfOutput: Be(n.prfOutput, "result.prfOutput"),
      prfSalt: Be(n.prfSalt, "result.prfSalt")
    };
  throw new m("authorization_result_invalid", "authorization result kind is invalid");
}
function Hn(e, t, n, r = {}) {
  const { onKeepOpen: i, knownTarget: o, onPosted: s } = r;
  Io(t);
  const a = !!i && !("kind" in e), c = "kind" in e && e.kind === "protected-hd-wallet" ? e : void 0, d = "kind" in e && e.kind === "standard-reveal" ? e : void 0, u = "kind" in e && e.kind === "standard-upgrade" ? e : void 0, l = "kind" in e && e.kind === "standard-upgrade-key" ? e : void 0, f = "kind" in e && e.kind === "standard-upgrade-key-verify" ? e : void 0;
  c && ri(c), d && dn(d.context), u && Mt(u.context), l && Ve(l.context.expiresAt), f && Ve(f.context.expiresAt, Date.now(), 33e4);
  const p = n ?? m0(), h = `avibe-vault-authorization-${p}`;
  return new Promise((w, y) => {
    let b = null, g = !1, v = null, O = null, T = null, C = null;
    const U = () => S(() => y(Tt(t))), L = () => S(() => y(new m("authorization_cancelled", "requesting sandbox was unloaded", !0))), $ = () => new m("authorization_window_closed", "authorization window was closed", !0), N = (E) => {
      b = E, O = setInterval(() => {
        !E.closed || T || (T = setTimeout(() => S(() => y($())), 2500));
      }, 500);
    }, M = (E) => {
      if (E.origin !== window.location.origin) return;
      const x = E.data;
      if (!(!x || x.id !== p || !Ii(x.build)) && (!b && n && x.type === "authorization-ready" && E.source && (C && clearTimeout(C), C = null, N(E.source)), E.source === b))
        if (x.type === "authorization-ready") {
          C && clearTimeout(C), C = null;
          try {
            b?.postMessage(
              {
                type: "authorization-request",
                build: xe,
                id: p,
                request: W8(a && !("kind" in e) ? { ...e, keepOpen: !0 } : e)
              },
              window.location.origin
            ), s?.();
          } catch (k) {
            S(() => y(k));
          }
        } else if (x.type === "authorization-approved")
          try {
            const k = Y8(x.result, e);
            if (a && i) {
              const _ = b, B = {
                id: p,
                target: _,
                isOpen: () => !_.closed,
                dismiss: () => {
                  try {
                    _.closed || _.postMessage({ type: "authorization-dismiss", build: xe, id: p }, window.location.origin);
                  } catch {
                  }
                }
              };
              S(() => {
                i(B), w(k);
              }, !0);
            } else S(() => w(k));
          } catch (k) {
            S(() => y(k));
          }
        else x.type === "authorization-error" && S(() => y(new m(x.code, x.message, !!x.retryable)));
    }, S = (E, x = !1) => {
      if (!g) {
        g = !0, v && clearTimeout(v), O && clearInterval(O), T && clearTimeout(T), C && clearTimeout(C), window.removeEventListener("message", M), window.removeEventListener("pagehide", L), t?.removeEventListener("abort", U);
        try {
          !x && b && !b.closed && b.close();
        } catch {
        }
        E();
      }
    };
    if (window.addEventListener("message", M), window.addEventListener("pagehide", L, { once: !0 }), n && o) {
      if (o.closed) {
        S(() => y($()));
        return;
      }
      N(o), C = setTimeout(() => S(() => y($())), Dh);
    } else if (n)
      C = setTimeout(() => S(() => y($())), Dh);
    else {
      const E = window.open(Z8(p), h, "popup,width=520,height=760");
      if (!E) {
        S(() => y(new m("authorization_popup_blocked", "authorization window was blocked", !0)));
        return;
      }
      E.focus(), N(E);
    }
    if (v = setTimeout(
      () => S(() => y(new m("authorization_window_timeout", "authorization window timed out", !0))),
      c ? ri(c) : d ? Math.min(_i, dn(d.context)) : u ? Math.min(_i, Mt(u.context)) : l ? Math.min(_i, Ve(l.context.expiresAt)) : f ? Math.min(_i, Ve(f.context.expiresAt, Date.now(), 33e4)) : _i
    ), t) {
      if (t.aborted) {
        U();
        return;
      }
      t.addEventListener("abort", U, { once: !0 });
    }
  });
}
function X8(e) {
  return e === 0 ? "context.oneTime" : e % 60 === 0 ? Me("context.minutes", { count: e / 60 }) : Me("context.seconds", { count: e });
}
function os(e, t, n = "access") {
  const r = [];
  e.sessionLabel && r.push({ label: "context.session", value: Te(e.sessionLabel) }), e.command && r.push({ label: "context.command", value: Te(e.command), variant: "command" }), e.egress && r.push({ label: n === "sign" ? "context.signReturns" : "context.egress", value: Te(e.egress) });
  const i = [
    ...e.source?.env?.map((o) => Te(`${X(n === "sign" ? "context.sourceRequestedName" : "context.sourceEnv")}: ${o}`)) ?? [],
    ...e.source?.tags?.map((o) => Te(`${X("context.sourceTag")}: ${o}`)) ?? [],
    ...e.source?.skills?.map((o) => Te(`${X("context.sourceSkill")}: ${o}`)) ?? []
  ];
  return i.length > 0 && r.push({ label: "context.source", values: i, variant: "chips" }), t?.agentFingerprint && r.push({ label: "context.agent", value: Te(t.agentFingerprint), variant: "mono" }), t?.grantId && r.push({ label: "context.grant", value: Te(t.grantId), variant: "mono" }), e.grantTtlSeconds !== void 0 && r.push({ label: "context.agentAccess", value: X8(e.grantTtlSeconds) }), r.push({
    label: "context.secrets",
    values: e.secrets.map(
      (o) => Te(`${o.name} · ${X(o.kind === "static" ? "context.kindStatic" : "context.kindKeypair")}`)
    ),
    variant: "chips",
    tone: "warning"
  }), { rows: r };
}
function b0(e) {
  return e instanceof m && e.code === "authorization_window_closed";
}
async function J8(e, t, n, r) {
  let i = !1;
  const o = () => {
    i = !0, r();
  }, s = (a) => i && (a instanceof m && (a.code === "authorization_window_closed" || a.code === "authorization_window_timeout") || a instanceof Error && a.message === "operation-superseded");
  if (!(t?.isOpen() && await wt(async (c) => {
    const d = ii([c, n]);
    try {
      return await Hn(e, d.signal, t.id, { knownTarget: t.target, onPosted: o }), !0;
    } catch (u) {
      if (s(u)) return !0;
      if (i || !b0(u)) throw u;
      return !1;
    } finally {
      d.cleanup();
    }
  })))
    try {
      await wt(async (a) => {
        const c = ii([a, n]);
        try {
          await at(
            { title: "reveal.openWindowTitle", subtitle: Te(e.name), body: e.rows.length === 1 ? "reveal.openWindowBodyOne" : "reveal.openWindowBody", confirmLabel: "reveal.openWindow" },
            c.signal,
            void 0,
            async () => {
              try {
                await Hn(e, c.signal, void 0, { onPosted: o });
              } catch (d) {
                if (!s(d)) throw d;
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
function Q8(e) {
  return e instanceof Error && e.message === "vault-locked";
}
function eT(e) {
  return e instanceof Error && e.message === "vault-operation-aborted";
}
function v0(e, t) {
  return Q8(e) ? !0 : eT(e) && It(t).state === "locked";
}
async function tT(e, t = Ge(), n) {
  await hm({ wrapMeta: e, currentRpId: lt(), policy: t, abortSignal: n });
}
async function nT(e, t = Ge()) {
  await wt((n) => tT(e, t, n));
}
async function Ju(e) {
  let t;
  try {
    await Cc({
      ...e,
      passkey: "unlock",
      ...e.abortSignal ? { onUnlocked: (n) => {
        t = n, e.onUnlocked?.(n);
      } } : {}
    });
  } catch (n) {
    throw e.abortSignal ? (t?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), t?.release()) : It(e.wrapMeta).state === "unlocked" && Bt({ broadcast: !0, reason: "manual-lock" }), n;
  } finally {
    e.onUnlocked || t?.release();
  }
}
async function rT(e, t) {
  if (It(e).state !== "unlocked") {
    if (!e) throw new Error("vault-locked");
    await nT(e);
  }
  return await ci(t, { renewOnSuccess: !0, ...e ? { expectedWrapMeta: e } : {} });
}
async function x0(e) {
  const t = It(e.bindRoot ? void 0 : e.wrapMeta).state, n = Ge(), r = Zb({ tier: e.tier, vaultState: t, policy: n });
  let i = !1, o;
  const s = async () => {
    const c = e.bindRoot ? so(e.wrapMeta) : void 0;
    try {
      await Ju({
        ...e.lockedPrompt,
        wrapMeta: e.wrapMeta,
        policy: n,
        ...c ? { abortSignal: c.signal, onUnlocked: (d) => {
          o = d;
        } } : {},
        ...e.keepOpen ? { keepOpen: e.keepOpen } : {},
        parentSurface: e.parentSurface,
        authorizationWindow: e.authorizationWindow
      }), i = !0;
    } finally {
      c?.release();
    }
  }, a = async (c, d = !1) => {
    let u = !1;
    try {
      o?.assertCurrent();
      const l = await ci(
        async (f, p, h) => {
          const w = await e.buildPrompt(f, p, h);
          return r.confirm && !d && (await Cc({
            ...w,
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
      return u = !0, l;
    } catch (l) {
      throw !e.bindRoot && i && !u && It().state === "unlocked" && Bt({ broadcast: !0, reason: "manual-lock" }), l;
    }
  };
  try {
    return r.passkey === "unlock" ? (await s(), await a("none", !0)) : await a(r.passkey === "uv" ? "uv" : "none");
  } catch (c) {
    if (!e.bindRoot && r.passkey !== "unlock" && v0(c, e.wrapMeta))
      return await s(), await a("none", !0);
    throw e.bindRoot && o?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), c;
  } finally {
    o?.release();
  }
}
function Re(e, t) {
  if (e instanceof m) return e;
  if (jg(e)) return new m("passkey_cancelled", "passkey-cancelled", !0);
  const n = e instanceof Error ? e.message : t;
  switch (n) {
    case "passkey-cancelled":
      return new m("passkey_cancelled", n, !0);
    case "passkey-prf-unavailable":
      return new m("passkey_prf_unavailable", n);
    case "passkey-not-configured":
      return new m("passkey_not_configured", n);
    case "passkey-multiple-not-supported":
      return new m("passkey_multiple_not_supported", n);
    case "vault-operation-aborted":
      return new m("vault_operation_aborted", n, !0);
    default:
      return new m(t, n);
  }
}
function iT(e) {
  return ee(new TextEncoder().encode(JSON.stringify(e))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function oT(e) {
  return g0(JSON.parse(new TextDecoder().decode(oe(e))));
}
function sT(e, t) {
  return Wh("setup", e, y0(), { req: iT(t) });
}
function Id(e) {
  const t = hn(e);
  return {
    credentialId: Be(t.credentialId, "credentialId"),
    ...t.authzRegistration !== void 0 ? { authzRegistration: t.authzRegistration } : {}
  };
}
function Rc(e) {
  return `${$8}${e}`;
}
function Uc(e) {
  return `${O8}${e}`;
}
function jh(e) {
  try {
    localStorage.removeItem(Rc(e)), localStorage.removeItem(Uc(e));
  } catch {
  }
}
function aT(e, t) {
  try {
    localStorage.setItem(Rc(e), JSON.stringify({ build: xe, result: t })), localStorage.removeItem(Uc(e));
  } catch {
  }
}
function cT(e, t) {
  try {
    localStorage.setItem(
      Uc(e),
      JSON.stringify({ build: xe, code: t.code, message: t.message, retryable: t.retryable })
    ), localStorage.removeItem(Rc(e));
  } catch {
  }
}
function k0(e) {
  if (window.self === window.top)
    return hu({
      rpId: lt(),
      vaultUserHandle: e.vaultUserHandle,
      displayName: e.displayName,
      authzCreationOptions: e.authzCreationOptions
    });
  const t = m0(), n = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${p0}${t}`);
  let r = null;
  return jh(t), new Promise((i, o) => {
    let s = !1, a = null, c = null, d = null;
    const u = () => l(() => o(new m("setup_window_closed", "requesting sandbox was unloaded", !0))), l = (w) => {
      if (!s) {
        s = !0, a && clearTimeout(a), c && clearInterval(c), d && clearTimeout(d), window.removeEventListener("visibilitychange", p), window.removeEventListener("focus", p), window.removeEventListener("storage", p), window.removeEventListener("message", h), window.removeEventListener("pagehide", u), n?.close(), jh(t);
        try {
          r?.close();
        } catch {
        }
        w();
      }
    }, f = () => {
      let w = null, y = null;
      try {
        w = localStorage.getItem(Rc(t)), y = localStorage.getItem(Uc(t));
      } catch {
        return !1;
      }
      if (w) {
        try {
          const b = hn(JSON.parse(w));
          if (!Ii(b.build)) throw new m("sandbox_build_mismatch");
          const g = Id(b.result);
          l(() => i(g));
        } catch (b) {
          const g = b instanceof Error ? b.message : "stored setup result is invalid";
          l(() => o(new m("setup_storage_invalid", g)));
        }
        return !0;
      }
      if (y) {
        try {
          const b = hn(JSON.parse(y));
          if (!Ii(b.build)) throw new m("sandbox_build_mismatch");
          l(
            () => o(new m(Be(b.code, "code"), w0(b.message, "message"), !!b.retryable))
          );
        } catch (b) {
          const g = b instanceof Error ? b.message : "stored setup error is invalid";
          l(() => o(new m("setup_storage_invalid", g)));
        }
        return !0;
      }
      return !1;
    }, p = () => {
      f();
    }, h = (w) => {
      if (w.origin !== window.location.origin || w.source !== r) return;
      const y = w.data;
      !y || y.id !== t || !Ii(y.build) || (y.type === "setup-created" ? l(() => i(Id(y.result))) : y.type === "setup-error" && l(() => o(new m(y.code, y.message, !!y.retryable))));
    };
    if (a = setTimeout(() => {
      f() || l(() => o(new m("setup_window_timeout", "setup window timed out", !0)));
    }, C8), c = setInterval(() => {
      !r?.closed || d || f() || (d = setTimeout(() => {
        f() || l(() => o(new m("setup_window_closed", "setup window was closed", !0)));
      }, 2500));
    }, 500), n && (n.onmessage = (w) => {
      const y = w.data;
      !y || y.id !== t || !Ii(y.build) || (y.type === "setup-created" ? l(() => i(Id(y.result))) : y.type === "setup-error" && l(() => o(new m(y.code, y.message, !!y.retryable))));
    }), window.addEventListener("visibilitychange", p), window.addEventListener("focus", p), window.addEventListener("storage", p), window.addEventListener("message", h), window.addEventListener("pagehide", u, { once: !0 }), r = window.open(sT(t, e), "avibe-vault-setup", "popup,width=440,height=620"), !r) {
      l(() => o(new m("setup_popup_blocked", "setup window was blocked", !0)));
      return;
    }
    r.focus();
  });
}
function Tt(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function Io(e) {
  if (e?.aborted) throw Tt(e);
}
function dT() {
  const e = window.navigator;
  return /iP(?:hone|ad|od)/.test(e.userAgent) || e.platform === "MacIntel" && e.maxTouchPoints > 1;
}
function Vh(e) {
  return dT() && Fg(e);
}
async function S0(e, t, n, r, i = Ge()) {
  const o = jk();
  let s, a;
  try {
    Io(r), s = (await Yo([{ credentialId: n.credentialId, prfSalt: o }], t, r)).prfOutput, Io(r), a = Fk();
    const d = await Wk(a, [{ kind: "passkey", prfOutput: s, prfSalt: o, credentialId: n.credentialId }]);
    Io(r);
    let u = Zk(d, {
      rpId: t,
      vaultUserHandle: e.vaultUserHandle
    });
    e.rootMetadata && (u = Jk(u, await Xk(a, e.rootMetadata, u)), Io(r));
    const l = Rg({
      vmk: a,
      wrapMeta: u,
      freshSetup: !e.existingProtectedVault,
      scopeId: US(e.vaultUserHandle),
      policy: i
    });
    return a = void 0, {
      wrapMeta: u,
      rpId: t,
      credentialId: n.credentialId,
      state: l.state,
      expiresAt: l.expiresAt,
      ...n.authzRegistration ? { authzRegistration: n.authzRegistration } : {}
    };
  } finally {
    s?.fill(0), o.fill(0), a?.fill(0);
  }
}
function lT(e, t, n) {
  return wt((r) => {
    const i = ls(
      "setup.title",
      "setup.subtitle",
      "setup.iframeBody"
    ), o = kt("setup.createPasskey"), s = Xa("setup.ready");
    return re(i.card, o), re(i.card, s), new Promise((a, c) => {
      let d = !1, u = "create", l = null, f = e.registrationSurface === "top-level";
      const p = (T) => {
        d || (d = !0, r.removeEventListener("abort", y), _c(), T());
      }, h = (T) => {
        p(() => c(T));
      }, w = (T) => {
        d || (u = "create", l = null, Q(o, "setup.createPasskey"), o.disabled = !1, Q(s, T));
      }, y = () => {
        h(Tt(r));
      }, b = (T) => {
        if (T instanceof m && T.code === "setup_popup_blocked") {
          w("setup.popupBlocked");
          return;
        }
        h(T);
      }, g = () => {
        f = !0, o.disabled = !0, Q(s, "setup.popupPrompt");
        let T;
        try {
          T = k0(e);
        } catch (C) {
          b(C);
          return;
        }
        T.then(
          (C) => {
            d || (l = C, u = "finish", Q(o, "setup.finish"), o.disabled = !1, Q(s, "setup.createdFinish"));
          },
          (C) => {
            b(C);
          }
        );
      }, v = (T) => {
        o.disabled = !0, Q(s, "setup.passkeyPrompt"), S0(e, t, T, r, n).then(
          (C) => p(() => a(C)),
          (C) => h(C)
        );
      }, O = () => {
        o.disabled = !0, Q(s, "setup.passkeyPrompt");
        let T;
        try {
          T = hu({
            rpId: t,
            vaultUserHandle: e.vaultUserHandle,
            displayName: e.displayName,
            authzCreationOptions: e.authzCreationOptions
          });
        } catch (C) {
          if (Vh(C)) {
            g();
            return;
          }
          h(C);
          return;
        }
        T.then(
          (C) => v(C),
          (C) => {
            if (Vh(C)) {
              g();
              return;
            }
            h(C);
          }
        );
      };
      if (r.aborted) {
        y();
        return;
      }
      r.addEventListener("abort", y, { once: !0 }), o.addEventListener("click", () => {
        if (!(d || o.disabled)) {
          if (u === "finish" && l) {
            v(l);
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
async function uT(e) {
  const t = g0(e);
  try {
    const n = lt(), r = t.policy ?? Ge(), i = window.self !== window.top ? await lT(t, n, r) : await S0(t, n, await k0(t), void 0, r), o = t.policy ? du(r) : Ge();
    return { ...i, policy: o };
  } catch (n) {
    throw Re(n, "setup_failed");
  }
}
async function fT(e) {
  const t = K8(e);
  try {
    const n = lt(), r = t.policy ?? Ge(), i = await wt(async (s) => {
      let a;
      if (await at(
        {
          title: "unlock.sessionTitle",
          subtitle: Me("unlock.sessionSubtitle", {
            minutes: r.windowSeconds / 60
          }),
          body: "unlock.sessionBody",
          confirmLabel: "common.continue"
        },
        s,
        void 0,
        async () => {
          a = await hm({ wrapMeta: t.wrapMeta, currentRpId: n, abortSignal: s, policy: r });
        }
      ), !a) throw new Error("vault unlock did not complete");
      return a;
    }), o = t.policy ? du(r) : Ge();
    return { ...i, policy: o };
  } catch (n) {
    throw Re(n, "unlock_failed");
  }
}
async function pT(e) {
  const t = wA(e);
  t.wrapMeta && fu(t.wrapMeta);
  try {
    if (t.kind === "static" && !Ge().parentValueSealAllowed)
      throw new m("parent_value_seal_disabled", "parent-value sealing is disabled by policy");
    return await rT(t.wrapMeta, async (n, r) => ({ ...t.kind === "static" ? await a3({ name: t.name, value: t.value, vmk: n, wrapMeta: r }) : await c3({ name: t.name, curve: t.curve, vmk: n, wrapMeta: r }), establishingVmk: Gd() }));
  } catch (n) {
    throw Re(n, "seal_failed");
  }
}
async function hT(e, t) {
  try {
    const n = l0(e), r = t.takeAuthorizationWindow();
    if (!r) throw new m("invalid_payload", "sealHdWallet requires a parent-opened authorization window");
    const i = so(n.wrapMeta, { surviveAutoLock: !0 });
    let o = !1;
    const s = { ...n, kind: "protected-hd-wallet", deadlineAt: Date.now() + d0 };
    try {
      const a = await wt(async (c) => {
        const d = ii([c, i.signal]);
        try {
          i.assertCurrent();
          const u = await Hn(s, d.signal, r);
          i.assertCurrent();
          const l = ac(u, s);
          return i.assertCurrent(), { envelope: l.envelope, accounts: l.accounts, expectedAccount0: l.expectedAccount0, establishingVmk: i.freshSetup };
        } finally {
          d.cleanup();
        }
      });
      return o = !0, a;
    } finally {
      i.release({ completed: o });
    }
  } catch (n) {
    throw Re(n, "seal_hd_failed");
  }
}
async function yT(e, t) {
  const n = n8(e);
  let r, i = !1;
  try {
    const o = n.items.map((l) => {
      const f = _t(l.material.envelope);
      if (!Wu(f.recordMetadata)) throw new Error("only static protected records can be revealed as plaintext");
      return mu({ context: l.context, expectedPurpose: "reveal", secret: { name: l.material.name, kind: "static" } }), { item: l, ...f };
    }), s = o[0].vmkWrapMeta;
    if (o.some((l) => l.vmkWrapMeta !== s)) throw new m("invalid_payload", "reveal items must share one VMK context");
    const a = n.items.map((l) => l.context), c = (l) => {
      const { secrets: f, ...p } = l.display;
      return ye(p);
    };
    if (a.some((l) => c(l) !== c(a[0])))
      throw new m("invalid_payload", "reveal items must share one request display");
    const d = { ...a[0].display, secrets: a.flatMap((l) => l.display.secrets) }, u = (l) => {
      for (const f of n.items)
        Za({ context: f.context, rootMetadata: l, expectedPurpose: "reveal" }), o0(f);
    };
    return await x0({
      tier: "R2",
      wrapMeta: s,
      bindRoot: !0,
      parentSurface: t.latestSurface,
      authorizationWindow: t.takeAuthorizationWindow,
      keepOpen: (l) => {
        r?.dismiss(), r = l;
      },
      lockedPrompt: {
        title: n.items.length > 1 ? "reveal.showSecretTitle" : "reveal.showConfirmTitle",
        subtitle: Te(n.secret),
        body: n.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: os(d),
        label: "common.continue"
      },
      buildPrompt: async (l, f) => (u(await Da(f, l)), Xi(a), {
        title: n.items.length > 1 ? "reveal.showSecretTitle" : "reveal.showConfirmTitle",
        subtitle: Te(n.secret),
        body: n.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: os(d),
        challenge: await Mh(a.map((p) => Ec(p)).join(`
`)),
        label: "common.continue"
      }),
      operation: async (l, f, p) => {
        const h = await Da(f, l);
        p.assertCurrent(), u(h), Xi(a);
        const w = [];
        try {
          for (const O of o)
            w.push(await cn(O.sealed, l, ai(O.item.material.name, O.recordMetadata))), p.assertCurrent();
          u(h), await Xo(a), p.assertCurrent(), u(h);
          const y = r;
          r = void 0;
          const b = Ge().strictApprovals, g = [];
          for (const [O, T] of o.entries()) {
            const C = T.item.field ?? n.defaultFieldLabel;
            g.push({
              ...C !== void 0 ? { label: C } : {},
              value: new TextDecoder().decode(w[O]),
              ...T.item.fieldType !== void 0 ? { fieldType: T.item.fieldType } : {},
              ...b ? { copyChallenge: await Mh(`reveal-copy:${T.item.context.requestId}:${T.item.material.name}`) } : {}
            });
          }
          const v = It().expiresAt;
          await J8({ kind: "protected-display", name: n.secret, rows: g, wrapMeta: f, ...v !== void 0 ? { notAfter: v } : {} }, y, p.signal, () => {
            i = !0;
          });
        } finally {
          for (const y of w) y.fill(0);
        }
        return { completed: !0 };
      }
    });
  } catch (o) {
    if (i && o instanceof Error && ["vault-operation-aborted", "operation-superseded"].includes(o.message)) return { completed: !0 };
    throw Re(o, "reveal_failed");
  } finally {
    r?.dismiss();
  }
}
async function wT(e, t) {
  try {
    const n = X6(e), { request: r, unpacked: { vmkWrapMeta: i } } = n, o = (s) => {
      const a = r.context.display.sessionLabel;
      if (!s.review && s.display === void 0) throw new m("invalid_payload", "signing request has no reviewable content");
      return {
        title: "sign.title",
        subtitle: Te(r.material.name),
        ...s.review ? { review: s.review, ...a ? { reviewSession: a } : {} } : { body: Te(s.display ?? "") },
        details: os(r.context.display, void 0, "sign"),
        label: "sign.confirm"
      };
    };
    if (n.hd || Ir(r.signingContext)) {
      const s = !Ge().strictApprovals;
      let a, c;
      try {
        if (It().state !== "unlocked") {
          const d = so(i);
          try {
            await Ju({
              title: n.hd ? "hd.unlockTitle" : "unlock.sessionTitle",
              subtitle: Te(r.material.name),
              body: s ? n.hd ? "hd.unlockBody" : "sign.unlockBody" : n.hd ? "hd.unlockBodyStrict" : "unlock.sessionBody",
              label: "common.continue",
              wrapMeta: i,
              policy: Ge(),
              abortSignal: d.signal,
              onUnlocked: (u) => {
                a = u;
              },
              ...s ? { keepOpen: (u) => {
                c = u;
              } } : {},
              parentSurface: t.latestSurface,
              authorizationWindow: t.takeAuthorizationWindow
            });
          } finally {
            d.release();
          }
        }
        return a?.assertCurrent(), await ci(async (d, u, l) => {
          const f = await hh(n, d, u);
          l.assertCurrent();
          const p = s && a !== void 0 && c !== void 0, h = c;
          return c = void 0, await Cc({
            ...o(f),
            wrapMeta: u,
            ...p && h ? { passkey: "none", keptWindow: h } : { passkey: "uv", challenge: new Uint8Array(n.challenge), authorizationWindow: t.takeAuthorizationWindow },
            abortSignal: l.signal,
            parentSurface: t.latestSurface
          }), p && a.assertCurrent(), l.assertCurrent(), yh(n, d, u, l.assertCurrent);
        }, { renewOnSuccess: !1, expectedWrapMeta: i, beforeSuccess: () => Xo([r.context]) });
      } catch (d) {
        throw a?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), d;
      } finally {
        c?.dismiss(), a?.release();
      }
    }
    return await x0({
      tier: "R3",
      wrapMeta: i,
      parentSurface: t.latestSurface,
      authorizationWindow: t.takeAuthorizationWindow,
      lockedPrompt: o(n.verified),
      // Shown only after the daemon signature, expiry and replay state are
      // verified with the vault key, from content re-derived at that moment.
      buildPrompt: async (s, a) => ({
        ...o(await hh(n, s, a)),
        challenge: new Uint8Array(n.challenge)
      }),
      operation: (s, a) => yh(n, s, a),
      beforeSuccess: () => Xo([r.context])
    });
  } catch (n) {
    throw Re(n, "sign_failed");
  }
}
async function gT(e, t) {
  const n = F8(e);
  try {
    const i = _t(n.items[0].material.envelope).vmkWrapMeta;
    for (const f of n.items) {
      const p = _t(f.material.envelope);
      if (p.vmkWrapMeta !== i) throw new m("invalid_payload", "approveRelease items must share one VMK context");
      if (!Wu(p.recordMetadata)) throw new m("invalid_payload", "approveRelease only supports static protected records");
    }
    const o = Yb(n.items), s = It(i).state, a = Ge(), c = Zb({ tier: "R2", vaultState: s, policy: a });
    let d = !1;
    const u = async () => {
      await Ju({
        title: "release.title",
        subtitle: Me("release.subtitle", { count: n.items.length }),
        details: os(o.display, o.recipient),
        label: "release.confirm",
        wrapMeta: i,
        policy: a,
        parentSurface: t.latestSurface,
        authorizationWindow: t.takeAuthorizationWindow
      }), d = !0;
    }, l = async (f, p = !1) => {
      let h = !1, w;
      try {
        const y = await ci(
          async (b, g, v) => {
            const O = await l3({
              items: n.items,
              vmk: b,
              wrapMeta: g,
              consumeReplayIds: !1,
              onApprovalAccepted: (T) => {
                w = T;
              },
              confirm: (T) => !c.confirm || p ? Promise.resolve() : Cc({
                title: "release.title",
                subtitle: Me("release.subtitle", { count: n.items.length }),
                details: os(T.display, T.recipient),
                challenge: T.challenge,
                label: "release.confirm",
                wrapMeta: g,
                passkey: f,
                abortSignal: v.signal,
                parentSurface: t.latestSurface,
                authorizationWindow: t.takeAuthorizationWindow
              })
            });
            return v.assertCurrent(), O;
          },
          {
            renewOnSuccess: c.renewOnSuccess,
            beforeSuccess: () => Xo(n.items.map((b) => b.context), w)
          }
        );
        return h = !0, y;
      } catch (y) {
        throw d && !h && It().state === "unlocked" && Bt({ broadcast: !0, reason: "manual-lock" }), y;
      }
    };
    try {
      return c.passkey === "unlock" ? (await u(), await l("none", !0)) : await l(c.passkey === "uv" ? "uv" : "none");
    } catch (f) {
      if (c.passkey !== "unlock" && v0(f, i))
        return await u(), await l("none", !0);
      throw f;
    }
  } catch (r) {
    throw Re(r, "approve_release_failed");
  }
}
async function mT(e, t) {
  let n;
  if (await wt(async (r) => {
    xr(e);
    const i = { kind: "signing-policy-downgrade", context: e }, o = async (c) => {
      xr(e);
      const d = await Hn(i, r, c);
      if (d.kind !== "assertion") throw new m("authorization_result_invalid", "policy assertion is missing");
      n = fl(d.assertion, e);
    }, s = t.takeAuthorizationWindow();
    if (s) {
      await o(s);
      return;
    }
    xr(e);
    const a = Vg(e);
    await at(
      a,
      r,
      (c) => rn({
        uiShowPending: nn,
        parentSurface: () => t.latestSurface(),
        visibilityTarget: c,
        requireParentSurface: !0
      }),
      () => o()
    );
  }), !n) throw new m("authorization_result_invalid", "policy assertion is missing");
  return fl(n, e);
}
async function bT(e, t) {
  try {
    const n = g3(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await mT(n, t);
    return { challengeId: n.challengeId, assertion: r };
  } catch (n) {
    throw Re(n, "policy_authorization_failed");
  }
}
async function vT(e, t) {
  let n;
  if (await wt(async (r) => {
    dn(e);
    const i = { kind: "standard-reveal", context: e }, o = async (c) => {
      dn(e);
      const d = await Hn(i, r, c);
      if (d.kind !== "assertion") throw new m("authorization_result_invalid", "standard reveal assertion is missing");
      n = pl(d.assertion, e);
    }, s = t.takeAuthorizationWindow();
    if (s) {
      await o(s);
      return;
    }
    dn(e);
    const a = Zg(e);
    await at(
      a,
      r,
      (c) => rn({
        uiShowPending: nn,
        parentSurface: () => t.latestSurface(),
        visibilityTarget: c,
        requireParentSurface: !0
      }),
      () => o()
    );
  }), !n) throw new m("authorization_result_invalid", "standard reveal assertion is missing");
  return pl(n, e);
}
async function xT(e, t) {
  try {
    const n = _3(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await vT(n, t);
    return { challengeId: n.challengeId, assertion: r };
  } catch (n) {
    throw Re(n, "standard_reveal_authorization_failed");
  }
}
async function kT() {
  try {
    return await j3();
  } catch (e) {
    throw Re(e, "standard_upgrade_begin_failed");
  }
}
async function ST(e, t, n, r) {
  Qs(e, t);
  const i = V3(e), o = Hi(n);
  let s;
  if (!o) {
    const u = ei(n);
    if (u.length === 0) throw new Error("passkey-not-configured");
    if (u.length > 1) throw new Error("passkey-multiple-not-supported");
    const l = u[0];
    if (!l.credentialId || !t.factors.some((f) => f.credentialId === l.credentialId))
      throw new m("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
    s = {
      credentialId: l.credentialId,
      prfSalt: ee(l.prfSalt)
    };
  }
  let a;
  const c = s ? void 0 : so(n);
  let d;
  try {
    if (await wt(async (l) => {
      const f = ii([l, i, ...c ? [c.signal] : []]);
      try {
        Mt(t), Qs(e, t), c?.assertCurrent();
        const p = {
          kind: "standard-upgrade",
          context: t,
          ...s ? { prfUnlock: s } : {}
        }, h = async (b) => {
          Mt(t), Qs(e, t), c?.assertCurrent();
          const g = await Hn(p, f.signal, b);
          if (f.signal.aborted) throw Tt(f.signal);
          if (Qs(e, t), c?.assertCurrent(), s) {
            if (g.kind !== "standard-upgrade-unlock")
              throw new m("authorization_result_invalid", "standard upgrade unlock assertion is missing");
            const v = Ho(g.assertion, t);
            if (await q3(e, n, async () => {
              await us({
                wrapMeta: n,
                currentRpId: lt(),
                assertion: {
                  prfOutput: oe(g.prfOutput),
                  prfSalt: oe(g.prfSalt)
                },
                abortSignal: f.signal,
                onCommitted: (O) => {
                  d = O;
                }
              });
            }), f.signal.aborted) throw Tt(f.signal);
            d?.assertCurrent(), a = v;
            return;
          }
          if (g.kind !== "assertion")
            throw new m("authorization_result_invalid", "standard upgrade assertion is missing");
          if (!Hi(n)) throw new Error("vault-locked");
          a = Ho(g.assertion, t);
        }, w = r.takeAuthorizationWindow();
        if (w) {
          await h(w);
          return;
        }
        Mt(t);
        const y = Yg(t);
        await at(
          y,
          f.signal,
          (b) => rn({
            uiShowPending: nn,
            parentSurface: () => r.latestSurface(),
            visibilityTarget: b,
            requireParentSurface: !0
          }),
          () => h()
        );
      } finally {
        f.cleanup();
      }
    }), !a) throw new m("authorization_result_invalid", "standard upgrade assertion is missing");
    const u = Ho(a, t);
    if (s)
      d?.assertCurrent();
    else if (c?.assertCurrent(), !Hi(n)) throw new Error("vault-locked");
    return W3(e, t, n), u;
  } catch (u) {
    throw d?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), u;
  } finally {
    d?.release(), c?.release();
  }
}
async function ET(e, t) {
  try {
    const n = L3(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await ST(
      n.upgradeSessionId,
      n.context,
      n.wrapMeta,
      t
    );
    return { challengeId: n.context.challengeId, assertion: r };
  } catch (n) {
    throw Re(n, "standard_upgrade_authorization_failed");
  }
}
async function AT(e) {
  const t = H3(e);
  try {
    return await ci(
      async (n, r) => G3({
        upgradeSessionId: t.upgradeSessionId,
        requestId: t.requestId,
        items: t.items,
        vmk: n,
        wrapMeta: r
      }),
      { expectedWrapMeta: t.wrapMeta, renewOnSuccess: !0 }
    );
  } catch (n) {
    throw i0(t.upgradeSessionId), Re(n, "standard_upgrade_complete_failed");
  }
}
function _T(e) {
  const t = N3(e);
  return i0(t.upgradeSessionId), { cancelled: !0 };
}
async function IT() {
  try {
    return await YE();
  } catch (e) {
    throw Re(e, "standard_upgrade_begin_failed");
  }
}
async function TT(e, t, n, r) {
  Vs(e, t);
  const i = XE(e), o = Hi(n);
  let s;
  if (!o) {
    const u = ei(n);
    if (u.length === 0) throw new Error("passkey-not-configured");
    if (u.length > 1) throw new Error("passkey-multiple-not-supported");
    const l = u[0];
    if (!l.credentialId || !t.factors.some((f) => f.credentialId === l.credentialId))
      throw new m("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
    s = {
      credentialId: l.credentialId,
      prfSalt: ee(l.prfSalt)
    };
  }
  let a;
  const c = s ? void 0 : so(n);
  let d;
  try {
    if (await wt(async (l) => {
      const f = ii([l, i, ...c ? [c.signal] : []]);
      try {
        Ve(t.expiresAt), Vs(e, t), c?.assertCurrent();
        const p = {
          kind: "standard-upgrade-key",
          context: t,
          ...s ? { prfUnlock: s } : {}
        }, h = async (b) => {
          Ve(t.expiresAt), Vs(e, t), c?.assertCurrent();
          const g = await Hn(p, f.signal, b);
          if (f.signal.aborted) throw Tt(f.signal);
          if (Vs(e, t), c?.assertCurrent(), s) {
            if (g.kind !== "standard-upgrade-unlock")
              throw new m("authorization_result_invalid", "standard upgrade key unlock assertion is missing");
            const v = Uo(g.assertion, t);
            if (await JE(e, n, async () => {
              await us({
                wrapMeta: n,
                currentRpId: lt(),
                assertion: {
                  prfOutput: oe(g.prfOutput),
                  prfSalt: oe(g.prfSalt)
                },
                abortSignal: f.signal,
                onCommitted: (O) => {
                  d = O;
                }
              });
            }), f.signal.aborted) throw Tt(f.signal);
            d?.assertCurrent(), a = v;
            return;
          }
          if (g.kind !== "assertion")
            throw new m("authorization_result_invalid", "standard upgrade key assertion is missing");
          if (!Hi(n)) throw new Error("vault-locked");
          a = Uo(g.assertion, t);
        }, w = r.takeAuthorizationWindow();
        if (w) {
          await h(w);
          return;
        }
        Ve(t.expiresAt);
        const y = dm(t);
        await at(
          y,
          f.signal,
          (b) => rn({
            uiShowPending: nn,
            parentSurface: () => r.latestSurface(),
            visibilityTarget: b,
            requireParentSurface: !0
          }),
          () => h()
        );
      } finally {
        f.cleanup();
      }
    }), !a) throw new m("authorization_result_invalid", "standard upgrade key assertion is missing");
    const u = Uo(a, t);
    if (s)
      d?.assertCurrent();
    else if (c?.assertCurrent(), !Hi(n)) throw new Error("vault-locked");
    return QE(e, t, n), u;
  } catch (u) {
    throw d?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), u;
  } finally {
    d?.release(), c?.release();
  }
}
async function BT(e, t) {
  try {
    const n = jE(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await TT(
      n.upgradeSessionId,
      n.context,
      n.wrapMeta,
      t
    );
    return { challengeId: n.context.challengeId, assertion: r };
  } catch (n) {
    throw Re(n, "standard_upgrade_authorization_failed");
  }
}
async function PT(e) {
  const t = VE(e);
  try {
    return await ci(
      async (n, r) => eA({
        upgradeSessionId: t.upgradeSessionId,
        requestId: t.requestId,
        blindBox: t.blindBox,
        vmk: n,
        wrapMeta: r
      }),
      { expectedWrapMeta: t.wrapMeta, renewOnSuccess: !0 }
    );
  } catch (n) {
    throw cm(t.upgradeSessionId), Re(n, "standard_upgrade_complete_failed");
  }
}
function $T(e) {
  const t = qE(e);
  return cm(t.upgradeSessionId), { cancelled: !0 };
}
async function OT(e, t) {
  let n;
  try {
    const { context: r, stagedEnvelope: i } = am(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), s = _t(i).vmkWrapMeta;
    return Yu(), _u(), Bt({ broadcast: !1, reason: "manual-lock" }), await wt(async (a) => {
      Ve(r.expiresAt, Date.now(), 33e4);
      const c = {
        kind: "standard-upgrade-key-verify",
        context: r,
        stagedEnvelope: i
      }, d = async (f) => {
        Ve(r.expiresAt, Date.now(), 33e4);
        const p = await Hn(c, a, f);
        if (a.aborted) throw Tt(a);
        if (p.kind !== "unlock")
          throw new m("authorization_result_invalid", "standard upgrade key verification unlock is missing");
        await us({
          wrapMeta: s,
          currentRpId: lt(),
          assertion: {
            prfOutput: oe(p.prfOutput),
            prfSalt: oe(p.prfSalt)
          },
          abortSignal: a,
          onCommitted: (h) => {
            n = h;
          }
        });
      }, u = t.takeAuthorizationWindow();
      if (u) {
        await d(u);
        return;
      }
      const l = lm(r);
      await at(
        l,
        a,
        (f) => rn({
          uiShowPending: nn,
          parentSurface: () => t.latestSurface(),
          visibilityTarget: f,
          requireParentSurface: !0
        }),
        () => d()
      );
    }), n?.assertCurrent(), await ci(
      async (a, c) => nA({
        context: r,
        stagedEnvelope: i,
        vmk: a,
        activeWrapMeta: c
      }),
      { expectedWrapMeta: s, renewOnSuccess: !1 }
    );
  } catch (r) {
    throw n?.lockIfCurrent({ broadcast: !1, reason: "manual-lock" }), Re(r, "standard_upgrade_verify_failed");
  } finally {
    n?.lockIfCurrent({ broadcast: !1, reason: "manual-lock" }), n?.release();
  }
}
async function CT(e) {
  const t = j8(e);
  try {
    const n = await JS(t.webauthn);
    return { challengeId: t.challengeId, assertion: n };
  } catch (n) {
    throw Re(n, "delete_authz_failed");
  }
}
function RT() {
  const e = gl();
  if (e.get("mode") !== "setup") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && Oc({ locale: t, theme: n });
  const r = e.get("id"), i = document.getElementById("page"), o = i?.querySelector(".card"), s = i?.querySelector("h1"), a = i?.querySelector(".sub"), c = i?.querySelector(".body");
  if (!r || !o || !s || !a || !c) return;
  document.body.classList.add("setup-mode"), Q(s, "setup.title"), Q(a, "setup.subtitle"), Q(c, "setup.topLevelBody");
  const d = document.createElement("button");
  d.type = "button", d.className = "action", Q(d, "setup.createPasskey");
  const u = document.createElement("p");
  u.className = "setup-status", Q(u, "setup.readyOnOrigin"), o.append(d, u);
  const l = new URLSearchParams(window.location.hash.slice(1)).get("req");
  if (!l) {
    d.disabled = !0, Q(u, "setup.requestMissing");
    return;
  }
  let f;
  try {
    f = oT(l);
  } catch {
    d.disabled = !0, Q(u, "setup.requestInvalid");
    return;
  }
  const p = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${p0}${r}`), h = (w) => {
    const y = Re(w, "setup_create_failed"), b = {
      type: "setup-error",
      build: xe,
      id: r,
      code: y.code,
      message: y.message,
      retryable: y.retryable
    };
    cT(r, y), p?.postMessage(b);
    try {
      window.opener?.postMessage(b, window.location.origin);
    } catch {
    }
    d.disabled = !1, Q(u, Te(y.message));
  };
  d.addEventListener("click", () => {
    d.disabled = !0, Q(u, "setup.passkeyPrompt");
    let w;
    try {
      w = hu({
        rpId: lt(),
        vaultUserHandle: f.vaultUserHandle,
        displayName: f.displayName,
        authzCreationOptions: f.authzCreationOptions
      });
    } catch (y) {
      h(y);
      return;
    }
    w.then((y) => {
      const b = { type: "setup-created", build: xe, id: r, result: y };
      aT(r, y), p?.postMessage(b);
      try {
        window.opener?.postMessage(b, window.location.origin);
      } catch {
      }
      Q(u, "setup.created"), setTimeout(() => window.close(), 250);
    }).catch(h);
  });
}
function UT() {
  const e = gl();
  if (e.get("mode") !== "authorize") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && Oc({ locale: t, theme: n });
  const r = e.get("id"), o = document.getElementById("page")?.querySelector(".card"), s = o?.querySelector(".body");
  if (!r || !o || !s || (s.classList.add("waiting"), Q(s, window.opener ? "authorize.waiting" : "authorize.waitingLong"), !window.opener)) return;
  const a = () => {
    const g = window.opener;
    if (!g) return [];
    const v = [g];
    try {
      for (let O = 0; O < g.frames.length; O += 1) v.push(g.frames[O]);
    } catch {
    }
    return v;
  };
  let c = null;
  const d = (g) => {
    try {
      c?.postMessage(g, window.location.origin);
    } catch {
    }
  };
  let u = !1, l = !1, f = null, p = null;
  const h = setTimeout(() => Q(s, "authorize.waitingLong"), R8), w = () => {
    if (!u)
      for (const g of l ? c ? [c] : [] : a())
        try {
          g.postMessage({ type: "authorization-ready", build: xe, id: r }, window.location.origin);
        } catch {
        }
  }, y = (g) => {
    if (u) return;
    u = !0, p && clearInterval(p), f && clearTimeout(f), clearTimeout(h), s.classList.remove("waiting"), document.body.classList.add("setup-mode");
    const v = new AbortController(), O = l;
    if (!(!O || ("kind" in g ? g.kind === "protected-display" : g.passkey === "none" && !g.keepOpen))) {
      d({ type: "authorization-error", build: xe, id: r, code: "authorization_request_invalid", message: "authorization follow-up is not allowed", retryable: !1 }), setTimeout(() => window.close(), 250);
      return;
    }
    const C = !O && !("kind" in g) && g.keepOpen === !0;
    C || window.removeEventListener("message", b);
    const U = (S) => {
      const E = Re(S, S instanceof Error && S.message === "operation-cancelled" ? "authorization_cancelled" : "authorization_failed");
      d({
        type: "authorization-error",
        build: xe,
        id: r,
        code: E.code,
        message: E.message,
        retryable: E.retryable
      }), setTimeout(() => window.close(), 250);
    }, L = (S, E) => {
      S.then(
        () => {
          try {
            d({ type: "authorization-approved", build: xe, id: r, result: E() }), C ? $() : setTimeout(() => window.close(), 250);
          } catch (x) {
            U(x);
          }
        },
        U
      );
    }, $ = () => {
      l = !0, u = !1;
      const S = ls("authorize.continuingTitle", "kind" in g ? Te("") : g.prompt.subtitle);
      S.body.classList.add("waiting"), Q(S.body, "authorize.continuing"), f = setTimeout(() => {
        u = !0, p && clearInterval(p), window.removeEventListener("message", b), S.body.classList.remove("waiting"), Q(S.body, "authorize.continueInAvibe"), setTimeout(() => window.close(), L8);
      }, U8), w(), p = setInterval(w, 500);
    };
    if ("kind" in g && g.kind === "protected-display") {
      const S = Math.min(Date.now() + _i, g.notAfter ?? Number.POSITIVE_INFINITY);
      if (S <= Date.now()) {
        U(new m("authorization_window_timeout", "the unlocked session already ended", !0));
        return;
      }
      const E = () => v.abort(new m("authorization_window_timeout", "secure window display expired", !0)), x = () => {
        Date.now() >= S && E();
      }, k = () => v.abort(new m("authorization_window_closed", "secure window was closed", !0)), _ = setTimeout(E, Math.max(0, S - Date.now()));
      window.addEventListener("pagehide", k, { once: !0 });
      for (const A of ["pageshow", "focus", "visibilitychange"]) window.addEventListener(A, x);
      const B = u8({
        name: g.name,
        abortSignal: v.signal,
        rows: g.rows.map((A) => {
          const I = A.copyChallenge;
          return {
            label: A.label,
            value: new TextEncoder().encode(A.value),
            ...A.fieldType !== void 0 ? { fieldType: A.fieldType } : {},
            ...I ? {
              prepareCopy: async (P) => {
                await Kh({ wrapMeta: g.wrapMeta, challenge: I, abortSignals: [P, v.signal] });
              }
            } : {}
          };
        })
      }).finally(() => {
        clearTimeout(_), window.removeEventListener("pagehide", k);
        for (const A of ["pageshow", "focus", "visibilitychange"]) window.removeEventListener(A, x);
      });
      L(B, () => ({ kind: "displayed" }));
      return;
    }
    if ("kind" in g) {
      if (g.kind === "protected-hd-wallet") {
        let x;
        const k = () => v.abort(new m("authorization_cancelled", "protected HD window closed", !0)), _ = setTimeout(() => v.abort(new m("authorization_window_timeout", "protected HD window expired", !0)), ri(g));
        window.addEventListener("pagehide", k, { once: !0 });
        const B = h8(g, v.signal, P8).then((A) => {
          x = A;
        }).catch((A) => {
          throw jg(A) || A instanceof Error && ["operation-cancelled", "passkey-cancelled"].includes(A.message) ? new m("authorization_cancelled", "protected HD operation cancelled", !0) : A;
        }).finally(() => {
          clearTimeout(_), window.removeEventListener("pagehide", k);
        });
        L(B, () => {
          if (v.signal.aborted) throw Tt(v.signal);
          if (ri(g), !x) throw new m("authorization_result_invalid", "protected HD result is missing");
          return x;
        });
        return;
      }
      if (g.kind === "standard-reveal") {
        let x;
        try {
          x = dn(g.context);
        } catch (I) {
          U(I);
          return;
        }
        let k;
        const _ = Zg(g.context, { hideCancel: window.self === window.top }), B = () => v.abort(new m("authorization_window_closed", "authorization window closed", !0)), A = setTimeout(
          () => v.abort(new m("standard_reveal_context_expired", "reveal authorization has expired", !0)),
          x
        );
        window.addEventListener("pagehide", B, { once: !0 }), L(
          at(
            _,
            v.signal,
            (I) => rn({
              uiShowPending: nn,
              visibilityTarget: I,
              requireParentSurface: !0
            }),
            async () => {
              dn(g.context), k = await T3(g.context, v.signal);
            }
          ).finally(() => {
            clearTimeout(A), window.removeEventListener("pagehide", B);
          }),
          () => {
            if (!k) throw new m("authorization_result_invalid", "standard reveal assertion is missing");
            return { kind: "assertion", assertion: k };
          }
        );
        return;
      }
      if (g.kind === "standard-upgrade") {
        let x;
        try {
          x = Mt(g.context);
        } catch (I) {
          U(I);
          return;
        }
        let k;
        const _ = Yg(g.context, { hideCancel: window.self === window.top }), B = () => v.abort(new m("authorization_window_closed", "authorization window closed", !0)), A = setTimeout(
          () => v.abort(new m("standard_upgrade_context_expired", "upgrade authorization has expired", !0)),
          x
        );
        window.addEventListener("pagehide", B, { once: !0 }), L(
          at(
            _,
            v.signal,
            (I) => rn({
              uiShowPending: nn,
              visibilityTarget: I,
              requireParentSurface: !0
            }),
            async () => {
              Mt(g.context), k = await z3(g.context, v.signal, g.prfUnlock);
            }
          ).finally(() => {
            clearTimeout(A), window.removeEventListener("pagehide", B);
          }),
          () => {
            if (!k) throw new m("authorization_result_invalid", "standard upgrade assertion is missing");
            return k;
          }
        );
        return;
      }
      if (g.kind === "standard-upgrade-key") {
        let x;
        try {
          x = Ve(g.context.expiresAt);
        } catch (I) {
          U(I);
          return;
        }
        let k;
        const _ = dm(g.context, { hideCancel: window.self === window.top }), B = () => v.abort(new m("authorization_window_closed", "authorization window closed", !0)), A = setTimeout(
          () => v.abort(new m("standard_upgrade_context_expired", "upgrade authorization has expired", !0)),
          x
        );
        window.addEventListener("pagehide", B, { once: !0 }), L(
          at(
            _,
            v.signal,
            (I) => rn({
              uiShowPending: nn,
              visibilityTarget: I,
              requireParentSurface: !0
            }),
            async () => {
              Ve(g.context.expiresAt), k = await GE(g.context, v.signal, g.prfUnlock);
            }
          ).finally(() => {
            clearTimeout(A), window.removeEventListener("pagehide", B);
          }),
          () => {
            if (!k) throw new m("authorization_result_invalid", "standard upgrade key assertion is missing");
            return k;
          }
        );
        return;
      }
      if (g.kind === "standard-upgrade-key-verify") {
        let x, k;
        try {
          x = Ve(g.context.expiresAt, Date.now(), 33e4), k = _t(g.stagedEnvelope).vmkWrapMeta;
        } catch (P) {
          U(P);
          return;
        }
        let _;
        const B = lm(g.context, { hideCancel: window.self === window.top }), A = () => v.abort(new m("authorization_window_closed", "authorization window closed", !0)), I = setTimeout(
          () => v.abort(new m("standard_upgrade_context_expired", "upgrade verification has expired", !0)),
          x
        );
        window.addEventListener("pagehide", A, { once: !0 }), L(
          at(
            B,
            v.signal,
            (P) => rn({
              uiShowPending: nn,
              visibilityTarget: P,
              requireParentSurface: !0
            }),
            async () => {
              Ve(g.context.expiresAt, Date.now(), 33e4);
              const P = ei(k), R = await Yo(P, lt(), v.signal);
              try {
                _ = {
                  kind: "unlock",
                  prfOutput: ee(R.prfOutput),
                  prfSalt: ee(R.prfSalt)
                };
              } finally {
                R.prfOutput.fill(0);
              }
            }
          ).finally(() => {
            clearTimeout(I), window.removeEventListener("pagehide", A);
          }),
          () => {
            if (!_) throw new m("authorization_result_invalid", "standard upgrade key verification unlock is missing");
            return _;
          }
        );
        return;
      }
      if (g.kind !== "signing-policy-downgrade") {
        U(new m("authorization_request_invalid", "authorization request kind is invalid"));
        return;
      }
      try {
        xr(g.context);
      } catch (x) {
        U(x);
        return;
      }
      let S;
      const E = Vg(g.context);
      L(
        at(
          E,
          v.signal,
          (x) => rn({
            uiShowPending: nn,
            visibilityTarget: x,
            requireParentSurface: !0
          }),
          async () => {
            xr(g.context), S = await b3(g.context, v.signal);
          }
        ),
        () => {
          if (!S) throw new m("authorization_result_invalid", "policy assertion is missing");
          return { kind: "assertion", assertion: S };
        }
      );
      return;
    }
    let N = { kind: "confirmed" };
    const M = async () => {
      if (g.passkey === "none") return;
      if (g.passkey === "uv") {
        if (!g.prompt.challenge) throw new m("invalid_payload", "authorization challenge is missing");
        await Kh({
          wrapMeta: g.wrapMeta,
          challenge: g.prompt.challenge,
          abortSignals: [v.signal]
        });
        return;
      }
      const S = await Yo(ei(g.wrapMeta), lt(), v.signal);
      N = {
        kind: "unlock",
        prfOutput: ee(S.prfOutput),
        prfSalt: ee(S.prfSalt)
      }, S.prfOutput.fill(0);
    };
    L(at(Gb(g.prompt), v.signal, void 0, M), () => N);
  }, b = (g) => {
    if (g.origin !== window.location.origin) return;
    const v = g.data;
    if (!v || v.id !== r || !Ii(v.build)) return;
    if (v.type === "authorization-dismiss") {
      l && !u && g.source === c && window.close();
      return;
    }
    if (v.type !== "authorization-request" || u) return;
    const O = l ? g.source === c ? c : void 0 : a().find((T) => T === g.source);
    if (O) {
      c = O;
      try {
        y(G8(v.request));
      } catch (T) {
        const C = Re(T, "authorization_request_invalid");
        d({
          type: "authorization-error",
          build: xe,
          id: r,
          code: C.code,
          message: C.message,
          retryable: C.retryable
        });
      }
    }
  };
  window.addEventListener("message", b), w(), p = setInterval(w, 500);
}
function LT() {
  if (window.self !== window.top || gl().has("mode")) return;
  const e = document.querySelector("#page .body");
  e && Q(e, "sandbox.intro");
}
be.register("handshake", (e) => {
  const t = e ?? {}, n = typeof t.expectedBuildHash == "string" ? t.expectedBuildHash : null;
  if (typeof t.parentOrigin != "string" || typeof t.nonce != "string" || t.nonce.length < 16)
    throw new m("invalid_handshake", "handshake must include parentOrigin and nonce");
  if (n !== null && n !== xe.buildHash)
    throw new m("build_hash_mismatch", "sandbox build hash does not match parent expectation");
  const r = N8(t.appearance);
  r && Oc(r);
  const i = zh ? Ge() : du(t.policy === void 0 ? void 0 : cu(t.policy));
  return zh = !0, {
    accepted: !0,
    channel: Rr,
    version: 2,
    sandboxOrigin: window.location.origin,
    build: xe,
    policy: i
  };
});
be.register("set-appearance", (e) => (Oc(h0(e)), { accepted: !0 }));
be.register("status", (e) => {
  const t = M8(e);
  try {
    t.wrapMeta && It(t.wrapMeta);
    const n = It(), r = Ge();
    return {
      ...n,
      policy: r,
      session: {
        ...n.expiresAt !== void 0 ? { expiresAt: n.expiresAt } : {},
        strict: r.strictApprovals
      }
    };
  } catch (n) {
    throw Re(n, "invalid_wrap_meta");
  }
});
be.register("setup", uT);
be.register("unlock", fT);
be.register("lock", () => (Yu(), _u(), { ...Bt({ broadcast: !0, reason: "manual-lock" }), policy: Ge() }));
be.register("seal", pT);
be.register("sealHdWallet", hT);
be.register("reveal", yT);
be.register("sign", wT);
be.register("approveRelease", gT);
be.register("deleteAuthzAssertion", CT);
be.register("authorizeSigningPolicyDowngrade", bT);
be.register("authorizeStandardReveal", xT);
be.register("beginStandardUpgrade", kT);
be.register("authorizeStandardUpgrade", ET);
be.register("completeStandardUpgrade", AT);
be.register("cancelStandardUpgrade", _T);
be.register("beginStandardUpgradeKey", IT);
be.register("authorizeStandardUpgradeKey", BT);
be.register("completeStandardUpgradeKey", PT);
be.register("cancelStandardUpgradeKey", $T);
be.register("verifyStandardUpgradeKey", OT);
CS((e) => be.emit("vault.state", e));
sA((e) => be.emit(e));
await C0();
be.start();
window.addEventListener("pagehide", () => {
  Yu(), _u(), KS();
});
RT();
UT();
LT();
window.self !== window.top && document.body.classList.add("embedded");
const E0 = globalThis.crypto, HT = { webcrypto: E0 }, A0 = /* @__PURE__ */ Object.freeze(/* @__PURE__ */ Object.defineProperty({
  __proto__: null,
  default: HT,
  webcrypto: E0
}, Symbol.toStringTag, { value: "Module" }));
export {
  G8 as decodeAuthorizationRequest,
  W8 as serializeAuthorizationRequest
};
