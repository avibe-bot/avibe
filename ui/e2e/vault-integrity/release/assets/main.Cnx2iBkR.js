const rr = "avibe.vault.crypto";
const he = {
  sandboxVersion: "0.1.0",
  // Resource hashes are the authority; this source-input identity additionally
  // binds ready/handshake and same-release top-level ceremony pairing.
  buildHash: "0a9a8dbed4790669f84707ac13d67e95db9b7e6cf0392f8cf59cd141dd9baefc"
};
class A extends Error {
  code;
  retryable;
  constructor(t, n, r = !1) {
    super(n ?? t), this.code = t, this.retryable = r;
  }
}
function Yd(e) {
  let t;
  try {
    t = new URL(e);
  } catch {
    return !1;
  }
  const n = t.hostname.toLowerCase();
  return n === "localhost" || n === "127.0.0.1" || n === "::1" || n === "[::1]" ? t.protocol === "http:" || t.protocol === "https:" : !!(t.protocol === "https:" && (n === "avibe.bot" || n.endsWith(".avibe.bot")));
}
function tb(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return t.channel === rr && t.version === 2 && typeof t.id == "string" && t.id.length > 0 && typeof t.op == "string";
}
const nb = /^[A-Za-z0-9_-]{16,128}$/;
function Np(e) {
  return typeof e == "object" && e !== null;
}
function rb(e) {
  return Np(e) ? e.channel === rr && e.version === 2 && e.kind === "event" && e.event === "confirm.surface" : !1;
}
class ib {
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
        channel: rr,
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
      channel: rr,
      version: 2,
      build: he,
      capabilities: {
        operations: Array.from(this.handlers.keys())
      }
    });
  }
  async onMessage(t) {
    if (window.parent === window || t.source !== window.parent || !Yd(t.origin)) return;
    if (rb(t.data)) {
      if (t.origin === this.pinnedParentOrigin && t.source === this.pinnedSource) {
        const c = t.data.surface ?? t.data.payload;
        c !== void 0 && this.recordParentSurfaceEvent(t.data, c);
      }
      return;
    }
    if (!tb(t.data)) return;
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
    if (n.authorizationWindow !== void 0 && (typeof n.authorizationWindow != "string" || !nb.test(n.authorizationWindow))) {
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
        channel: rr,
        version: 2,
        id: n.id,
        ok: !0,
        result: c
      });
    } catch (c) {
      const l = c instanceof A ? c.code : "internal_error", d = c instanceof A ? c.retryable : !1, u = c instanceof A ? c.message : void 0;
      this.reply(t.source, this.fail(n.id, l, u, d)), r && this.clearPin();
    } finally {
      this.activeSurfaceSlots.delete(n.id);
    }
  }
  validateInitialHandshake(t, n) {
    if (t.op !== "handshake" || !Np(t.payload)) return null;
    const r = t.payload.parentOrigin, i = t.payload.nonce;
    return typeof r != "string" || r !== n || !Yd(r) || typeof i != "string" || i.length < 16 || i.length > 256 ? null : i;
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
    return { channel: rr, version: 2, id: t, ok: !1, error: { code: n, message: r, retryable: i } };
  }
  reply(t, n) {
    !t || this.pinnedParentOrigin === null || t.postMessage(n, this.pinnedParentOrigin);
  }
  postToParent(t, n) {
    t.postMessage(n, "*");
  }
}
function fl() {
  return new URLSearchParams((window.location.hash ?? "").slice(1));
}
function Up(e, t, n, r = {}) {
  const i = new URL(window.location.href);
  return he.buildHash !== "dev" && (i.pathname = `/v/${he.buildHash}/index.html`), i.search = "", i.hash = new URLSearchParams({ mode: e, id: t, ...n, ...r }).toString(), i.toString();
}
function Dr(e) {
  if (!e || typeof e != "object") return !1;
  const t = e;
  return t.buildHash === he.buildHash && t.sandboxVersion === he.sandboxVersion;
}
async function ob() {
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
class _t extends Error {
  constructor(t) {
    let n;
    t instanceof Error ? n = t.message : typeof t == "string" ? n = t : n = "", super(n), this.name = this.constructor.name;
  }
}
class Rt extends _t {
}
class Go extends _t {
}
class uo extends _t {
}
class sb extends _t {
}
class ab extends _t {
}
class cb extends _t {
}
class lb extends _t {
}
class db extends _t {
}
class ub extends _t {
}
class fb extends _t {
}
class pl extends _t {
}
const pb = {}, Dp = hb(globalThis, pb);
function hb(e, t) {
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
async function wb() {
  if (Dp !== void 0 && globalThis.crypto !== void 0)
    return globalThis.crypto.subtle;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => Xm);
    return e.subtle;
  } catch (e) {
    throw new pl(e);
  }
}
class hl {
  constructor() {
    Object.defineProperty(this, "_api", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    });
  }
  async _setup() {
    this._api === void 0 && (this._api = await wb());
  }
}
const gn = {
  Base: 0,
  Psk: 1,
  Auth: 2,
  AuthPsk: 3
}, Xd = {
  DhkemX25519HkdfSha256: 32
}, zp = {
  HkdfSha256: 1
}, wl = {
  Aes128Gcm: 1,
  Aes256Gcm: 2,
  ExportOnly: 65535
}, ss = 8192, yb = 268435456, Jd = 32, Ve = /* @__PURE__ */ new Uint8Array(0), Ct = 0n, _r = 1n, fo = 2n, gb = /* @__PURE__ */ new Uint8Array([
  75,
  69,
  77,
  0,
  0
]), Qd = /* @__PURE__ */ new Uint8Array([
  72,
  80,
  75,
  69,
  45,
  118,
  49
]);
function Zo(e) {
  return new Uint8Array(fe(e));
}
function fe(e) {
  return e instanceof ArrayBuffer ? e : ArrayBuffer.isView(e) ? new Uint8Array(e.buffer, e.byteOffset, e.byteLength).slice().buffer : new Uint8Array(e).slice().buffer;
}
class mb extends hl {
  constructor() {
    super(), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zp.HkdfSha256
    }), Object.defineProperty(this, "hashSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "_suiteId", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Ve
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
    return r.set(Qd, 0), r.set(this._suiteId, 7), r.set(t, 7 + this._suiteId.byteLength), r.set(n, 7 + this._suiteId.byteLength + t.byteLength), r;
  }
  buildLabeledInfo(t, n, r) {
    this._checkInit();
    const i = new Uint8Array(9 + this._suiteId.byteLength + t.byteLength + n.byteLength);
    return i.set(new Uint8Array([0, r]), 0), i.set(Qd, 2), i.set(this._suiteId, 9), i.set(t, 9 + this._suiteId.byteLength), i.set(n, 9 + this._suiteId.byteLength + t.byteLength), i;
  }
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : fe(t);
    if (r.byteLength !== this.hashSize)
      throw new Rt("The salt length must be the same as the hashSize");
    const i = fe(n), o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
  async expand(t, n, r) {
    await this._setup();
    const i = fe(t), o = await this._api.importKey("raw", i, this.algHash, !1, [
      "sign"
    ]), s = new ArrayBuffer(r), a = new Uint8Array(s);
    let c = Ve;
    const l = Zo(n), d = new Uint8Array(1);
    if (r > 255 * this.hashSize)
      throw new Error("Entropy limit reached");
    const u = new Uint8Array(this.hashSize + l.length + 1);
    for (let f = 1, p = 0; p < a.length; f++)
      d[0] = f, u.set(c, 0), u.set(l, c.length), u.set(d, c.length + l.length), c = new Uint8Array(await this._api.sign("HMAC", o, u.slice(0, c.length + l.length + 1))), a.length - p >= c.length ? (a.set(c, p), p += c.length) : (a.set(c.slice(0, a.length - p), p), p += a.length - p);
    return s;
  }
  async extractAndExpand(t, n, r, i) {
    await this._setup();
    const o = fe(n), s = await this._api.importKey("raw", o, "HKDF", !1, ["deriveBits"]);
    return await this._api.deriveBits({
      name: "HKDF",
      hash: this.algHash.hash,
      salt: fe(t),
      info: fe(r)
    }, s, i * 8);
  }
  async labeledExtract(t, n, r) {
    return await this.extract(t, this.buildLabeledIkm(n, r));
  }
  async labeledExpand(t, n, r, i) {
    return await this.expand(t, this.buildLabeledInfo(n, r, i), i);
  }
  _checkInit() {
    if (this._suiteId === Ve)
      throw new Error("Not initialized. Call init()");
  }
}
class Mp extends mb {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zp.HkdfSha256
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
const bi = (e) => typeof e == "object" && e !== null && typeof e.privateKey == "object" && typeof e.publicKey == "object";
function Li(e, t) {
  if (t <= 0)
    throw new Error("i2Osp: too small size");
  if (e >= 256 ** t)
    throw new Error("i2Osp: too large integer");
  const n = new Uint8Array(t);
  for (let r = 0; r < t && e; r++)
    n[t - (r + 1)] = e % 256, e = Math.floor(e / 256);
  return n;
}
function po(e, t) {
  const n = new Uint8Array(e.length + t.length);
  return n.set(e, 0), n.set(t, e.length), n;
}
function eu(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = atob(t), r = new Uint8Array(n.length);
  for (let i = 0; i < n.length; i++)
    r[i] = n.charCodeAt(i);
  return r;
}
async function bb() {
  if (typeof Dp < "u" && globalThis.crypto !== void 0)
    return globalThis.crypto;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => Xm);
    return e;
  } catch {
    throw new Error("failed to load Crypto");
  }
}
function vb(e, t) {
  if (e.byteLength !== t.byteLength)
    throw new Error("xor: different length inputs");
  const n = new Uint8Array(e.byteLength);
  for (let r = 0; r < e.byteLength; r++)
    n[r] = e[r] ^ t[r];
  return n;
}
const xb = /* @__PURE__ */ new Uint8Array([
  101,
  97,
  101,
  95,
  112,
  114,
  107
]), kb = /* @__PURE__ */ new Uint8Array([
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
function Eb(e, t, n) {
  const r = new Uint8Array(e.length + t.length + n.length);
  return r.set(e, 0), r.set(t, e.length), r.set(n, e.length + t.length), r;
}
class Ab {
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
    const i = new Uint8Array(gb);
    i.set(Li(this.id, 2), 3), this._kdf.init(i);
  }
  async serializePublicKey(t) {
    return await this._prim.serializePublicKey(t);
  }
  async deserializePublicKey(t) {
    return await this._prim.deserializePublicKey(fe(t));
  }
  async serializePrivateKey(t) {
    return await this._prim.serializePrivateKey(t);
  }
  async deserializePrivateKey(t) {
    return await this._prim.deserializePrivateKey(fe(t));
  }
  async importKey(t, n, r = !0) {
    return await this._prim.importKey(t, n, r);
  }
  async generateKeyPair() {
    return await this._prim.generateKeyPair();
  }
  async deriveKeyPair(t) {
    const n = fe(t);
    if (n.byteLength > ss)
      throw new Rt("Too long ikm");
    return await this._prim.deriveKeyPair(n);
  }
  async encap(t) {
    let n;
    t.ekm === void 0 ? n = await this.generateKeyPair() : bi(t.ekm) ? n = t.ekm : n = await this.deriveKeyPair(t.ekm);
    const r = await this._prim.serializePublicKey(n.publicKey), i = await this._prim.serializePublicKey(t.recipientPublicKey);
    try {
      let o;
      if (t.senderKey === void 0)
        o = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey));
      else {
        const c = bi(t.senderKey) ? t.senderKey.privateKey : t.senderKey, l = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey)), d = new Uint8Array(await this._prim.dh(c, t.recipientPublicKey));
        o = po(l, d);
      }
      let s;
      if (t.senderKey === void 0)
        s = po(new Uint8Array(r), new Uint8Array(i));
      else {
        const c = bi(t.senderKey) ? t.senderKey.publicKey : await this._prim.derivePublicKey(t.senderKey), l = await this._prim.serializePublicKey(c);
        s = Eb(new Uint8Array(r), new Uint8Array(i), new Uint8Array(l));
      }
      const a = await this._generateSharedSecret(o, s);
      return {
        enc: r,
        sharedSecret: a
      };
    } catch (o) {
      throw new sb(o);
    }
  }
  async decap(t) {
    const n = fe(t.enc), r = await this._prim.deserializePublicKey(n), i = bi(t.recipientKey) ? t.recipientKey.privateKey : t.recipientKey, o = bi(t.recipientKey) ? t.recipientKey.publicKey : await this._prim.derivePublicKey(t.recipientKey), s = await this._prim.serializePublicKey(o);
    try {
      let a;
      if (t.senderPublicKey === void 0)
        a = new Uint8Array(await this._prim.dh(i, r));
      else {
        const l = new Uint8Array(await this._prim.dh(i, r)), d = new Uint8Array(await this._prim.dh(i, t.senderPublicKey));
        a = po(l, d);
      }
      let c;
      if (t.senderPublicKey === void 0)
        c = po(new Uint8Array(n), new Uint8Array(s));
      else {
        const l = await this._prim.serializePublicKey(t.senderPublicKey);
        c = new Uint8Array(n.byteLength + s.byteLength + l.byteLength), c.set(new Uint8Array(n), 0), c.set(new Uint8Array(s), n.byteLength), c.set(new Uint8Array(l), n.byteLength + s.byteLength);
      }
      return await this._generateSharedSecret(a, c);
    } catch (a) {
      throw new ab(a);
    }
  }
  async _generateSharedSecret(t, n) {
    const r = this._kdf.buildLabeledIkm(xb, t), i = this._kdf.buildLabeledInfo(kb, n, this.secretSize);
    return await this._kdf.extractAndExpand(Ve, r, i, this.secretSize);
  }
}
const ho = ["deriveBits"], Sb = /* @__PURE__ */ new Uint8Array([
  100,
  107,
  112,
  95,
  112,
  114,
  107
]), _b = /* @__PURE__ */ new Uint8Array([115, 107]);
class Ir {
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
class Ib {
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
      return Promise.reject(new Go(n));
    }
  }
  async deserializePublicKey(t) {
    try {
      return await this._importRawKey(fe(t), !0);
    } catch (n) {
      throw new uo(n);
    }
  }
  serializePrivateKey(t) {
    try {
      return Promise.resolve(t.key.buffer);
    } catch (n) {
      return Promise.reject(new Go(n));
    }
  }
  async deserializePrivateKey(t) {
    try {
      return await this._importRawKey(fe(t), !1);
    } catch (n) {
      throw new uo(n);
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
      throw new uo(i);
    }
  }
  async generateKeyPair() {
    try {
      const t = await this._curve.utils.randomSecretKey(), n = new Ir(this._algName, t, "private", ho);
      return { publicKey: await this.derivePublicKey(n), privateKey: n };
    } catch (t) {
      throw new pl(t);
    }
  }
  async deriveKeyPair(t) {
    try {
      const n = fe(t), r = await this._hkdf.labeledExtract(Ve.buffer, Sb, new Uint8Array(n)), i = await this._hkdf.labeledExpand(r, _b, Ve, this._nSk), o = new Ir(this._algName, new Uint8Array(i), "private", ho);
      return {
        privateKey: o,
        publicKey: await this.derivePublicKey(o)
      };
    } catch (n) {
      throw new fb(n);
    }
  }
  derivePublicKey(t) {
    try {
      const n = this._curve.getPublicKey(t.key);
      return Promise.resolve(new Ir(this._algName, n, "public"));
    } catch (n) {
      return Promise.reject(new uo(n));
    }
  }
  dh(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t.key, n.key).buffer);
    } catch (r) {
      return Promise.reject(new Go(r));
    }
  }
  _importRawKey(t, n) {
    return new Promise((r, i) => {
      n && t.byteLength !== this._nPk && i(new Error("Invalid length of the key")), !n && t.byteLength !== this._nSk && i(new Error("Invalid length of the key")), r(new Ir(this._algName, new Uint8Array(t), n ? "public" : "private", n ? [] : ho));
    });
  }
  _importJWK(t, n) {
    return new Promise((r, i) => {
      t.kty !== "OKP" && i(new Error(`Invalid kty: ${t.kty}`)), t.crv !== this._algName && i(new Error(`Invalid crv: ${t.crv}`)), n ? (typeof t.d < "u" && i(new Error("Invalid key: `d` should not be set")), typeof t.x != "string" && i(new Error("Invalid key: `x` not found")), r(new Ir(this._algName, eu(t.x), "public"))) : (typeof t.d != "string" && i(new Error("Invalid key: `d` not found")), r(new Ir(this._algName, eu(t.d), "private", ho)));
    });
  }
}
const Tb = ["encrypt", "decrypt"];
function Bb(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Di(e, t = "") {
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new Error(`${n}expected integer >0, got ${e}`);
  }
}
function cn(e, t, n = "") {
  const r = Bb(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(s + "expected Uint8Array" + a + ", got " + c);
  }
  return e;
}
function as(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function Pb(e, t) {
  cn(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new Error('"digestInto() output" expected to be of length >=' + n);
}
function $b(e) {
  if (typeof e == "bigint") {
    if (!Yo(e))
      throw new Error("positive bigint expected, got " + e);
  } else
    Di(e);
  return e;
}
function cs(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
const Ob = /* @__PURE__ */ new Uint32Array([287454020]), Rb = /* @__PURE__ */ new Uint8Array(Ob.buffer);
Rb[0];
function Ua(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Tt(e, t) {
  return e << 32 - t | e >>> t;
}
const Kp = /* @ts-ignore: to use toHex */ typeof Uint8Array.from([]).toHex == "function" && // @ts-ignore: to use fromHex
typeof Uint8Array.fromHex == "function", Cb = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0")), Lb = [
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
function Hb(e) {
  if (cn(e), Kp)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += Cb[e[n]];
  return t;
}
const Gt = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function _c(e) {
  if (e >= Gt._0 && e <= Gt._9)
    return e - Gt._0;
  if (e >= Gt.A && e <= Gt.F)
    return e - (Gt.A - 10);
  if (e >= Gt.a && e <= Gt.f)
    return e - (Gt.a - 10);
}
function Nb(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (Kp)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const s = _c(e.charCodeAt(o)), a = _c(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function Ub(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  let t = Ct;
  for (let n = 0; n < e.length; n++) {
    const r = _c(e.charCodeAt(n));
    if (r === void 0)
      throw new Error('hex string expected, got non-hex character "' + e[n] + '" at index ' + n);
    t = t << 4n | Lb[r];
  }
  return t;
}
function Db(e) {
  Di(e, "numberToBigint");
  let t = e, n = Ct, r = 1n;
  for (; t > 0; )
    t % 2 === 1 && (n += r), t = Math.floor(t / 2), r <<= 1n;
  return n;
}
function tu(e) {
  return Ub(Hb(Ic(cn(e)).reverse()));
}
function zb(e, t) {
  Di(t), e = $b(e);
  const n = Nb(e.toString(16).padStart(t * 2, "0"));
  if (n.length !== t)
    throw new Error("number too large");
  return n;
}
function Mb(e, t) {
  return zb(e, t).reverse();
}
function Ic(e) {
  return Uint8Array.from(e);
}
function Yo(e) {
  return typeof e == "bigint" && Ct <= e;
}
function Kb(e, t, n) {
  return Yo(e) && Yo(t) && Yo(n) && t <= e && e < n;
}
function nu(e, t, n, r) {
  if (!Kb(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function Fb(e, t = {}, n = {}) {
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
async function jb(e = 32) {
  const t = await bb(), n = new Uint8Array(e);
  return t.getRandomValues(n), n;
}
function Vb(e) {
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
function qb(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash must wrapped by utils.createHasher");
  Di(e.outputLen), Di(e.blockLen);
}
function Wb(e, t = {}) {
  const n = (o, s) => e(s).update(o).digest(), r = e(void 0), i = Object.assign(n, {
    outputLen: r.outputLen,
    blockLen: r.blockLen,
    create: (o) => e(o),
    ...t
  });
  return Object.freeze(i);
}
let Fp = class {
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
    }), qb(t), cn(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), cs(i);
  }
  update(t) {
    return as(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    as(this), cn(t, this.outputLen, "output"), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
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
const jp = (e, t, n) => new Fp(e, t).update(n).digest();
jp.create = (e, t) => new Fp(e, t);
function Gb(e, t, n) {
  return e & t ^ ~e & n;
}
function Zb(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Yb = class {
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
    }), this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Ua(this.buffer);
  }
  update(t) {
    as(this), cn(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Ua(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    as(this), Pb(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, cs(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    r.setBigUint64(i - 8, Db(this.length * 8), o), this.process(r, 0);
    const a = Ua(t), c = this.outputLen;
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
]), Xb = /* @__PURE__ */ Uint32Array.from([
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
let Jb = class extends Yb {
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
      bn[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = bn[u - 15], p = bn[u - 2], h = Tt(f, 7) ^ Tt(f, 18) ^ f >>> 3, y = Tt(p, 17) ^ Tt(p, 19) ^ p >>> 10;
      bn[u] = y + bn[u - 7] + h + bn[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = Tt(a, 6) ^ Tt(a, 11) ^ Tt(a, 25), p = d + f + Gb(a, c, l) + Xb[u] + bn[u] | 0, y = (Tt(r, 2) ^ Tt(r, 13) ^ Tt(r, 22)) + Zb(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    cs(bn);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), cs(this.buffer);
  }
}, Qb = class extends Jb {
  constructor() {
    super(32), Object.defineProperty(this, "A", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: mn[0] | 0
    }), Object.defineProperty(this, "B", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: mn[1] | 0
    }), Object.defineProperty(this, "C", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: mn[2] | 0
    }), Object.defineProperty(this, "D", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: mn[3] | 0
    }), Object.defineProperty(this, "E", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: mn[4] | 0
    }), Object.defineProperty(this, "F", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: mn[5] | 0
    }), Object.defineProperty(this, "G", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: mn[6] | 0
    }), Object.defineProperty(this, "H", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: mn[7] | 0
    });
  }
};
const e0 = /* @__PURE__ */ Wb(
  () => new Qb(),
  /* @__PURE__ */ Vb(1)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function Vp(e, t) {
  const n = e % t;
  return n >= Ct ? n : t + n;
}
function gt(e, t, n) {
  let r = e;
  for (; t-- > Ct; )
    r *= r, r %= n;
  return r;
}
function t0(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function n0(e) {
  return Fb(e, {
    adjustScalarBytes: "function",
    powPminus2: "function"
  }), Object.freeze({ ...e });
}
function r0(e) {
  const t = n0(e), { P: n, type: r, adjustScalarBytes: i, powPminus2: o, randomBytes: s } = t, a = r === "x25519";
  if (!a && r !== "x448")
    throw new Error("invalid type");
  const c = s || jb, l = a ? 255n : 448n, d = a ? 32 : 56, u = a ? 9n : 5n, f = a ? 121665n : 39081n, p = a ? fo ** 254n : fo ** 447n, h = a ? 8n * fo ** 251n - _r : 4n * fo ** 445n - _r, y = p + h + _r, w = (x) => Vp(x, n), m = g(u);
  function g(x) {
    return Mb(w(x), d);
  }
  function b(x) {
    const v = Ic(cn(x, d, "uCoordinate"));
    return a && (v[31] &= 127), w(tu(v));
  }
  function O(x) {
    return tu(i(Ic(cn(x, d, "scalar"))));
  }
  function B(x, v) {
    const _ = N(b(v), O(x));
    if (_ === Ct)
      throw new Error("invalid private or public key received");
    return g(_);
  }
  function C(x) {
    return B(x, m);
  }
  const H = C, L = B;
  function T(x, v, _) {
    const P = w(x * (v - _));
    return v = w(v - P), _ = w(_ + P), { x_2: v, x_3: _ };
  }
  function N(x, v) {
    nu("u", x, Ct, n), nu("scalar", v, p, y);
    const _ = v, P = x;
    let S = _r, I = Ct, $ = x, R = _r, U = Ct;
    for (let z = l - 1n; z >= Ct; z--) {
      const K = _ >> z & _r;
      U ^= K, { x_2: S, x_3: $ } = T(U, S, $), { x_2: I, x_3: R } = T(U, I, R), U = K;
      const j = S + I, q = w(j * j), M = S - I, W = w(M * M), G = q - W, re = $ + R, ne = $ - R, xe = w(ne * j), Ye = w(re * M), hn = xe + Ye, Sr = xe - Ye;
      $ = w(hn * hn), R = w(P * w(Sr * Sr)), S = w(q * W), I = w(G * (q + w(f * G)));
    }
    ({ x_2: S, x_3: $ } = T(U, S, $)), { x_2: I, x_3: R } = T(U, I, R);
    const F = o(I);
    return w(S * F);
  }
  const D = {
    secretKey: d,
    publicKey: d,
    seed: d
  }, k = async (x) => (x === void 0 && (x = await c(d)), cn(x, D.seed, "seed"), x), E = { randomSecretKey: k };
  return Object.freeze({
    keygen: t0(k, H),
    getSharedSecret: L,
    getPublicKey: H,
    scalarMult: B,
    scalarMultBase: C,
    utils: E,
    GuBytes: m.slice(),
    lengths: D
  });
}
class i0 extends hl {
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
    }), this._rawKey = fe(t);
  }
  async seal(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: fe(t),
      additionalData: fe(r)
    };
    return await this._api.encrypt(i, this._key, fe(n));
  }
  async open(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: fe(t),
      additionalData: fe(r)
    };
    return await this._api.decrypt(i, this._key, fe(n));
  }
  async _setupKey() {
    if (this._key !== void 0)
      return;
    await this._setup();
    const t = await this._importKey(this._rawKey);
    new Uint8Array(this._rawKey).fill(0), this._key = t;
  }
  async _importKey(t) {
    return await this._api.importKey("raw", t, { name: "AES-GCM" }, !0, Tb);
  }
}
class o0 {
  constructor() {
    Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: wl.Aes128Gcm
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
    return new i0(t);
  }
}
class s0 extends o0 {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: wl.Aes256Gcm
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
function ru() {
  return new Promise((e, t) => {
    t(new pl("Not supported"));
  });
}
const a0 = new Uint8Array([115, 101, 99]);
class yl {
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
    return await ru();
  }
  async open(t, n) {
    return await ru();
  }
  async export(t, n) {
    const r = fe(t);
    if (r.byteLength > ss)
      throw new Rt("Too long exporter context");
    try {
      return await this._kdf.labeledExpand(this.exporterSecret, a0, new Uint8Array(r), n);
    } catch (i) {
      throw new cb(i);
    }
  }
}
class c0 extends yl {
}
class l0 extends yl {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.enc = i;
  }
}
class qp extends yl {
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
    const n = Li(t.seq, t.baseNonce.byteLength);
    return vb(t.baseNonce, n).buffer;
  }
  incrementSeq(t) {
    if (t.seq > Number.MAX_SAFE_INTEGER)
      throw new ub("Message limit reached");
    t.seq += 1;
  }
}
var d0 = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, u0 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, Xo;
class Wp {
  constructor() {
    Xo.set(this, Promise.resolve());
  }
  async lock() {
    let t;
    const n = new Promise((i) => {
      t = i;
    }), r = d0(this, Xo, "f");
    return u0(this, Xo, n, "f"), await r, t;
  }
}
Xo = /* @__PURE__ */ new WeakMap();
var iu = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, f0 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, Ti;
class p0 extends qp {
  constructor() {
    super(...arguments), Ti.set(this, void 0);
  }
  async open(t, n = Ve.buffer) {
    f0(this, Ti, iu(this, Ti, "f") ?? new Wp(), "f");
    const r = await iu(this, Ti, "f").lock();
    let i;
    try {
      i = await this._ctx.key.open(this.computeNonce(this._ctx), fe(t), fe(n));
    } catch (o) {
      throw new db(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
Ti = /* @__PURE__ */ new WeakMap();
var ou = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, h0 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, Bi;
class w0 extends qp {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Bi.set(this, void 0), this.enc = i;
  }
  async seal(t, n = Ve.buffer) {
    h0(this, Bi, ou(this, Bi, "f") ?? new Wp(), "f");
    const r = await ou(this, Bi, "f").lock();
    let i;
    try {
      i = await this._ctx.key.seal(this.computeNonce(this._ctx), fe(t), fe(n));
    } catch (o) {
      throw new lb(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
Bi = /* @__PURE__ */ new WeakMap();
const y0 = new Uint8Array([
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
]), g0 = new Uint8Array([101, 120, 112]), m0 = new Uint8Array([
  105,
  110,
  102,
  111,
  95,
  104,
  97,
  115,
  104
]), b0 = new Uint8Array([107, 101, 121]), v0 = new Uint8Array([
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
]), x0 = new Uint8Array([115, 101, 99, 114, 101, 116]), k0 = new Uint8Array([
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
class E0 extends hl {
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
      throw new Rt("KemId cannot be used");
    if (this._kem = t.kem, typeof t.kdf == "number")
      throw new Rt("KdfId cannot be used");
    if (this._kdf = t.kdf, typeof t.aead == "number")
      throw new Rt("AeadId cannot be used");
    this._aead = t.aead, this._suiteId = new Uint8Array(k0), this._suiteId.set(Li(this._kem.id, 2), 4), this._suiteId.set(Li(this._kdf.id, 2), 6), this._suiteId.set(Li(this._aead.id, 2), 8), this._kdf.init(this._suiteId);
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
    return t.psk !== void 0 ? r = t.senderKey !== void 0 ? gn.AuthPsk : gn.Psk : r = t.senderKey !== void 0 ? gn.Auth : gn.Base, await this._keyScheduleS(r, n.sharedSecret, n.enc, t);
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
    return t.psk !== void 0 ? r = t.senderPublicKey !== void 0 ? gn.AuthPsk : gn.Psk : r = t.senderPublicKey !== void 0 ? gn.Auth : gn.Base, await this._keyScheduleR(r, n, t);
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
  async seal(t, n, r = Ve.buffer) {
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
  async open(t, n, r = Ve.buffer) {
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
    const i = r.psk === void 0 ? Ve : Zo(r.psk.id), o = await this._kdf.labeledExtract(Ve, v0, i), s = r.info === void 0 ? Ve : Zo(r.info), a = await this._kdf.labeledExtract(Ve, m0, s), c = new Uint8Array(1 + o.byteLength + a.byteLength);
    c.set(new Uint8Array([t]), 0), c.set(new Uint8Array(o), 1), c.set(new Uint8Array(a), 1 + o.byteLength);
    const l = r.psk === void 0 ? Ve : Zo(r.psk.key), d = this._kdf.buildLabeledIkm(x0, l), u = this._kdf.buildLabeledInfo(g0, c, this._kdf.hashSize), f = await this._kdf.extractAndExpand(n, d, u, this._kdf.hashSize);
    if (this._aead.id === wl.ExportOnly)
      return { aead: this._aead, exporterSecret: f };
    const p = this._kdf.buildLabeledInfo(b0, c, this._aead.keySize), h = await this._kdf.extractAndExpand(n, d, p, this._aead.keySize), y = this._kdf.buildLabeledInfo(y0, c, this._aead.nonceSize), w = await this._kdf.extractAndExpand(n, d, y, this._aead.nonceSize);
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
    return o.key === void 0 ? new l0(this._api, this._kdf, o.exporterSecret, r) : new w0(this._api, this._kdf, o, r);
  }
  async _keyScheduleR(t, n, r) {
    const i = await this._keySchedule(t, n, r);
    return i.key === void 0 ? new c0(this._api, this._kdf, i.exporterSecret) : new p0(this._api, this._kdf, i);
  }
  _validateInputLength(t) {
    if (t.info !== void 0 && t.info.byteLength > yb)
      throw new Rt("Too long info");
    if (t.psk !== void 0) {
      if (t.psk.key.byteLength < Jd)
        throw new Rt(`PSK must have at least ${Jd} bytes`);
      if (t.psk.key.byteLength > ss)
        throw new Rt("Too long psk.key");
      if (t.psk.id.byteLength > ss)
        throw new Rt("Too long psk.id");
    }
  }
}
class A0 extends E0 {
}
let S0 = class extends Mp {
};
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const _0 = 1n, su = 2n, I0 = 3n, T0 = 5n, Gp = 0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffedn;
function B0(e) {
  const t = 10n, n = 20n, r = 40n, i = 80n, o = Gp, a = e * e % o * e % o, c = gt(a, su, o) * a % o, l = gt(c, _0, o) * e % o, d = gt(l, T0, o) * l % o, u = gt(d, t, o) * d % o, f = gt(u, n, o) * u % o, p = gt(f, r, o) * f % o, h = gt(p, i, o) * p % o, y = gt(h, i, o) * p % o, w = gt(y, t, o) * d % o;
  return { pow_p_5_8: gt(w, su, o) * e % o, b2: a };
}
function P0(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const $0 = /* @__PURE__ */ (() => {
  const e = Gp;
  return r0({
    P: e,
    type: "x25519",
    powPminus2: (t) => {
      const { pow_p_5_8: n, b2: r } = B0(t);
      return Vp(gt(n, I0, e) * r, e);
    },
    adjustScalarBytes: P0
  });
})();
class O0 extends Mp {
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : fe(t), i = fe(n);
    if (r.byteLength !== this.hashSize)
      return jp(e0, new Uint8Array(r), new Uint8Array(i)).buffer;
    const o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
}
class R0 extends Ib {
  constructor(t) {
    super("X25519", 32, $0, t);
  }
  derive(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t, n));
    } catch (r) {
      return Promise.reject(new Go(r));
    }
  }
}
class C0 extends Ab {
  constructor() {
    const t = new O0();
    super(Xd.DhkemX25519HkdfSha256, new R0(t), t), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Xd.DhkemX25519HkdfSha256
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
function Zp(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array" && "BYTES_PER_ELEMENT" in e && e.BYTES_PER_ELEMENT === 1;
}
function Mt(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(`${n}expected number, got ${typeof e}`);
  }
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new RangeError(`${n}expected integer >= 0, got ${e}`);
  }
}
function Kt(e, t, n = "") {
  const r = Zp(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`, l = s + "expected Uint8Array" + a + ", got " + c;
    throw r ? new RangeError(l) : new TypeError(l);
  }
  return e;
}
function Yp(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new TypeError("Hash must wrapped by utils.createHasher");
  if (Mt(e.outputLen), Mt(e.blockLen), e.outputLen < 1)
    throw new Error('"outputLen" must be >= 1');
  if (e.blockLen < 1)
    throw new Error('"blockLen" must be >= 1');
}
function Jr(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function gl(e, t) {
  Kt(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new RangeError('"digestInto() output" expected to be of length >=' + n);
}
function L0(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function Ft(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Da(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Bt(e, t) {
  return e << 32 - t | e >>> t;
}
function wo(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const H0 = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function N0(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function U0(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = N0(e[t]);
  return e;
}
const au = H0 ? (e) => e : U0, Xp = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", D0 = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function ml(e) {
  if (Kt(e), Xp)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += D0[e[n]];
  return t;
}
const Zt = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function cu(e) {
  if (e >= Zt._0 && e <= Zt._9)
    return e - Zt._0;
  if (e >= Zt.A && e <= Zt.F)
    return e - (Zt.A - 10);
  if (e >= Zt.a && e <= Zt.f)
    return e - (Zt.a - 10);
}
function bl(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  if (Xp)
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
    const s = cu(e.charCodeAt(o)), a = cu(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new RangeError('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function z0(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    Kt(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
function oa(e, t = {}) {
  const n = (i, o) => e(o).update(i).digest(), r = e(void 0);
  return n.outputLen = r.outputLen, n.blockLen = r.blockLen, n.canXOF = r.canXOF, n.create = (i) => e(i), Object.assign(n, t), Object.freeze(n);
}
function vl(e = 32) {
  Mt(e, "bytesLength");
  const t = typeof globalThis == "object" ? globalThis.crypto : null;
  if (typeof t?.getRandomValues != "function")
    throw new Error("crypto.getRandomValues must be defined");
  if (e > 65536)
    throw new RangeError(`"bytesLength" expected <= 65536, got ${e}`);
  return t.getRandomValues(new Uint8Array(e));
}
const Jp = (e) => ({
  // Current NIST hashAlgs suffixes used here fit in one DER subidentifier octet.
  // Larger suffix values would need base-128 OID encoding and a different length byte.
  oid: Uint8Array.from([6, 9, 96, 134, 72, 1, 101, 3, 4, 2, e])
});
function M0(e, t, n) {
  return e & t ^ ~e & n;
}
function K0(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let xl = class {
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
    this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Da(this.buffer);
  }
  update(t) {
    Jr(this), Kt(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Da(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Jr(this), gl(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, Ft(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    r.setBigUint64(i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Da(t), c = this.outputLen;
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
const vn = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), De = /* @__PURE__ */ Uint32Array.from([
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
]), yo = /* @__PURE__ */ BigInt(2 ** 32 - 1), lu = /* @__PURE__ */ BigInt(32);
function F0(e, t = !1) {
  return t ? { h: Number(e & yo), l: Number(e >> lu & yo) } : { h: Number(e >> lu & yo) | 0, l: Number(e & yo) | 0 };
}
function Qp(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = F0(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const du = (e, t, n) => e >>> n, uu = (e, t, n) => e << 32 - n | t >>> n, Tr = (e, t, n) => e >>> n | t << 32 - n, Br = (e, t, n) => e << 32 - n | t >>> n, go = (e, t, n) => e << 64 - n | t >>> n - 32, mo = (e, t, n) => e >>> n - 32 | t << 64 - n, j0 = (e, t, n) => e << n | t >>> 32 - n, V0 = (e, t, n) => t << n | e >>> 32 - n, q0 = (e, t, n) => t << n - 32 | e >>> 64 - n, W0 = (e, t, n) => e << n - 32 | t >>> 64 - n;
function Yt(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const G0 = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), Z0 = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, Y0 = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), X0 = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, J0 = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), Q0 = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, ev = /* @__PURE__ */ Uint32Array.from([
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
]), xn = /* @__PURE__ */ new Uint32Array(64);
class tv extends xl {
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
      xn[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = xn[u - 15], p = xn[u - 2], h = Bt(f, 7) ^ Bt(f, 18) ^ f >>> 3, y = Bt(p, 17) ^ Bt(p, 19) ^ p >>> 10;
      xn[u] = y + xn[u - 7] + h + xn[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = Bt(a, 6) ^ Bt(a, 11) ^ Bt(a, 25), p = d + f + M0(a, c, l) + ev[u] + xn[u] | 0, y = (Bt(r, 2) ^ Bt(r, 13) ^ Bt(r, 22)) + K0(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    Ft(xn);
  }
  destroy() {
    this.destroyed = !0, this.set(0, 0, 0, 0, 0, 0, 0, 0), Ft(this.buffer);
  }
}
class nv extends tv {
  // We cannot use array here since array allows indexing by variable
  // which means optimizer/compiler cannot use registers.
  A = vn[0] | 0;
  B = vn[1] | 0;
  C = vn[2] | 0;
  D = vn[3] | 0;
  E = vn[4] | 0;
  F = vn[5] | 0;
  G = vn[6] | 0;
  H = vn[7] | 0;
  constructor() {
    super(32);
  }
}
const eh = Qp([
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
].map((e) => BigInt(e))), rv = eh[0], iv = eh[1], kn = /* @__PURE__ */ new Uint32Array(80), En = /* @__PURE__ */ new Uint32Array(80);
class ov extends xl {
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
    for (let b = 0; b < 16; b++, n += 4)
      kn[b] = t.getUint32(n), En[b] = t.getUint32(n += 4);
    for (let b = 16; b < 80; b++) {
      const O = kn[b - 15] | 0, B = En[b - 15] | 0, C = Tr(O, B, 1) ^ Tr(O, B, 8) ^ du(O, B, 7), H = Br(O, B, 1) ^ Br(O, B, 8) ^ uu(O, B, 7), L = kn[b - 2] | 0, T = En[b - 2] | 0, N = Tr(L, T, 19) ^ go(L, T, 61) ^ du(L, T, 6), D = Br(L, T, 19) ^ mo(L, T, 61) ^ uu(L, T, 6), k = Y0(H, D, En[b - 7], En[b - 16]), E = X0(k, C, N, kn[b - 7], kn[b - 16]);
      kn[b] = E | 0, En[b] = k | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: l, Dl: d, Eh: u, El: f, Fh: p, Fl: h, Gh: y, Gl: w, Hh: m, Hl: g } = this;
    for (let b = 0; b < 80; b++) {
      const O = Tr(u, f, 14) ^ Tr(u, f, 18) ^ go(u, f, 41), B = Br(u, f, 14) ^ Br(u, f, 18) ^ mo(u, f, 41), C = u & p ^ ~u & y, H = f & h ^ ~f & w, L = J0(g, B, H, iv[b], En[b]), T = Q0(L, m, O, C, rv[b], kn[b]), N = L | 0, D = Tr(r, i, 28) ^ go(r, i, 34) ^ go(r, i, 39), k = Br(r, i, 28) ^ mo(r, i, 34) ^ mo(r, i, 39), E = r & o ^ r & a ^ o & a, x = i & s ^ i & c ^ s & c;
      m = y | 0, g = w | 0, y = p | 0, w = h | 0, p = u | 0, h = f | 0, { h: u, l: f } = Yt(l | 0, d | 0, T | 0, N | 0), l = a | 0, d = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const v = G0(N, k, x);
      r = Z0(v, T, D, E), i = v | 0;
    }
    ({ h: r, l: i } = Yt(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = Yt(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = Yt(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: l, l: d } = Yt(this.Dh | 0, this.Dl | 0, l | 0, d | 0), { h: u, l: f } = Yt(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: h } = Yt(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: y, l: w } = Yt(this.Gh | 0, this.Gl | 0, y | 0, w | 0), { h: m, l: g } = Yt(this.Hh | 0, this.Hl | 0, m | 0, g | 0), this.set(r, i, o, s, a, c, l, d, u, f, p, h, y, w, m, g);
  }
  roundClean() {
    Ft(kn, En);
  }
  destroy() {
    this.destroyed = !0, Ft(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
class sv extends ov {
  Ah = De[0] | 0;
  Al = De[1] | 0;
  Bh = De[2] | 0;
  Bl = De[3] | 0;
  Ch = De[4] | 0;
  Cl = De[5] | 0;
  Dh = De[6] | 0;
  Dl = De[7] | 0;
  Eh = De[8] | 0;
  El = De[9] | 0;
  Fh = De[10] | 0;
  Fl = De[11] | 0;
  Gh = De[12] | 0;
  Gl = De[13] | 0;
  Hh = De[14] | 0;
  Hl = De[15] | 0;
  constructor() {
    super(64);
  }
}
const de = /* @__PURE__ */ oa(
  () => new nv(),
  /* @__PURE__ */ Jp(1)
), Tc = /* @__PURE__ */ oa(
  () => new sv(),
  /* @__PURE__ */ Jp(3)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ae = (e, t, n) => Kt(e, t, n), th = Mt, Y = ml, ft = (...e) => z0(...e), Ge = (e) => bl(e), kl = Zp, El = (e) => vl(e), ls = /* @__PURE__ */ BigInt(0), Bc = /* @__PURE__ */ BigInt(1);
function Wn(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function Al(e) {
  if (typeof e == "bigint") {
    if (!Jo(e))
      throw new RangeError("positive bigint expected, got " + e);
  } else
    th(e);
  return e;
}
function ds(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected number, got type=" + typeof e);
  }
  if (!Number.isSafeInteger(e)) {
    const n = t && `"${t}" `;
    throw new RangeError(n + "expected safe integer, got " + e);
  }
}
function bo(e) {
  const t = Al(e).toString(16);
  return t.length & 1 ? "0" + t : t;
}
function nh(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  return e === "" ? ls : BigInt("0x" + e);
}
function no(e) {
  return nh(ml(e));
}
function Qr(e) {
  return nh(ml(Pc(Kt(e)).reverse()));
}
function Sl(e, t) {
  if (Mt(t), t === 0)
    throw new RangeError("zero length");
  e = Al(e);
  const n = e.toString(16);
  if (n.length > t * 2)
    throw new RangeError("number too large");
  return bl(n.padStart(t * 2, "0"));
}
function rh(e, t) {
  return Sl(e, t).reverse();
}
function av(e, t) {
  if (e = ae(e), t = ae(t), e.length !== t.length)
    return !1;
  let n = 0;
  for (let r = 0; r < e.length; r++)
    n |= e[r] ^ t[r];
  return n === 0;
}
function Pc(e) {
  return Uint8Array.from(ae(e));
}
function cv(e) {
  if (typeof e != "string")
    throw new TypeError("ascii string expected, got " + typeof e);
  return Uint8Array.from(e, (t, n) => {
    const r = t.charCodeAt(0);
    if (t.length !== 1 || r > 127)
      throw new RangeError(`string contains non-ASCII character "${e[n]}" with code ${r} at position ${n}`);
    return r;
  });
}
const Jo = (e) => typeof e == "bigint" && ls <= e;
function lv(e, t, n) {
  return Jo(e) && Jo(t) && Jo(n) && t <= e && e < n;
}
function us(e, t, n, r) {
  if (!lv(t, n, r))
    throw new RangeError("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function _l(e) {
  if (e < ls)
    throw new Error("expected non-negative bigint, got " + e);
  let t;
  for (t = 0; e > ls; e >>= Bc, t += 1)
    ;
  return t;
}
const Il = (e) => (Bc << BigInt(e)) - Bc;
function dv(e, t, n) {
  if (Mt(e, "hashLen"), Mt(t, "qByteLen"), typeof n != "function")
    throw new TypeError("hmacFn must be a function");
  const r = (w) => new Uint8Array(w), i = Uint8Array.of(), o = Uint8Array.of(0), s = Uint8Array.of(1), a = 1e3;
  let c = r(e), l = r(e), d = 0;
  const u = () => {
    c.fill(1), l.fill(0), d = 0;
  }, f = (...w) => n(l, ft(c, ...w)), p = (w = i) => {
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
    return ft(...m);
  };
  return (w, m) => {
    u(), p(w);
    let g;
    for (; (g = m(h())) === void 0; )
      p();
    return u(), g;
  };
}
function di(e, t = {}, n = {}) {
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
const fu = () => {
  throw new Error("not implemented");
};
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Fe = /* @__PURE__ */ BigInt(0), Ae = /* @__PURE__ */ BigInt(1), ir = /* @__PURE__ */ BigInt(2), ih = /* @__PURE__ */ BigInt(3), oh = /* @__PURE__ */ BigInt(4), sh = /* @__PURE__ */ BigInt(5), uv = /* @__PURE__ */ BigInt(7), ah = /* @__PURE__ */ BigInt(8), fv = /* @__PURE__ */ BigInt(9), ch = /* @__PURE__ */ BigInt(16);
function Te(e, t) {
  if (t <= Fe)
    throw new Error("mod: expected positive modulus, got " + t);
  const n = e % t;
  return n >= Fe ? n : t + n;
}
function me(e, t, n) {
  if (t < Fe)
    throw new Error("pow2: expected non-negative exponent, got " + t);
  let r = e;
  for (; t-- > Fe; )
    r *= r, r %= n;
  return r;
}
function pu(e, t) {
  if (e === Fe)
    throw new Error("invert: expected non-zero number");
  if (t <= Fe)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = Te(e, t), r = t, i = Fe, o = Ae;
  for (; n !== Fe; ) {
    const a = r / n, c = r - n * a, l = i - o * a;
    r = n, n = c, i = o, o = l;
  }
  if (r !== Ae)
    throw new Error("invert: does not exist");
  return Te(i, t);
}
function Tl(e, t, n) {
  const r = e;
  if (!r.eql(r.sqr(t), n))
    throw new Error("Cannot find square root");
}
function lh(e, t) {
  const n = e, r = (n.ORDER + Ae) / oh, i = n.pow(t, r);
  return Tl(n, i, t), i;
}
function pv(e, t) {
  const n = e, r = (n.ORDER - sh) / ah, i = n.mul(t, ir), o = n.pow(i, r), s = n.mul(t, o), a = n.mul(n.mul(s, ir), o), c = n.mul(s, n.sub(a, n.ONE));
  return Tl(n, c, t), c;
}
function hv(e) {
  const t = sa(e), n = dh(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), s = (e + uv) / ch;
  return ((a, c) => {
    const l = a;
    let d = l.pow(c, s), u = l.mul(d, r);
    const f = l.mul(d, i), p = l.mul(d, o), h = l.eql(l.sqr(u), c), y = l.eql(l.sqr(f), c);
    d = l.cmov(d, u, h), u = l.cmov(p, f, y);
    const w = l.eql(l.sqr(u), c), m = l.cmov(d, u, w);
    return Tl(l, m, c), m;
  });
}
function dh(e) {
  if (e < ih)
    throw new Error("sqrt is not defined for small field");
  let t = e - Ae, n = 0;
  for (; t % ir === Fe; )
    t /= ir, n++;
  let r = ir;
  const i = sa(e);
  for (; hu(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return lh;
  let o = i.pow(r, t);
  const s = (t + Ae) / ir;
  return function(c, l) {
    const d = c;
    if (d.is0(l))
      return l;
    if (hu(d, l) !== 1)
      throw new Error("Cannot find square root");
    let u = n, f = d.mul(d.ONE, o), p = d.pow(l, t), h = d.pow(l, s);
    for (; !d.eql(p, d.ONE); ) {
      if (d.is0(p))
        return d.ZERO;
      let y = 1, w = d.sqr(p);
      for (; !d.eql(w, d.ONE); )
        if (y++, w = d.sqr(w), y === u)
          throw new Error("Cannot find square root");
      const m = Ae << BigInt(u - y - 1), g = d.pow(f, m);
      u = y, f = d.sqr(g), p = d.mul(p, f), h = d.mul(h, g);
    }
    return h;
  };
}
function wv(e) {
  return e % oh === ih ? lh : e % ah === sh ? pv : e % ch === fv ? hv(e) : dh(e);
}
const Qn = (e, t) => (Te(e, t) & Ae) === Ae, yv = [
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
function gv(e) {
  const t = {
    ORDER: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = yv.reduce((r, i) => (r[i] = "function", r), t);
  if (di(e, n), ds(e.BYTES, "BYTES"), ds(e.BITS, "BITS"), e.BYTES < 1 || e.BITS < 1)
    throw new Error("invalid field: expected BYTES/BITS > 0");
  if (e.ORDER <= Ae)
    throw new Error("invalid field: expected ORDER > 1, got " + e.ORDER);
  return e;
}
function mv(e, t, n) {
  const r = e;
  if (n < Fe)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === Fe)
    return r.ONE;
  if (n === Ae)
    return t;
  let i = r.ONE, o = t;
  for (; n > Fe; )
    n & Ae && (i = r.mul(i, o)), o = r.sqr(o), n >>= Ae;
  return i;
}
function uh(e, t, n = !1) {
  const r = e, i = new Array(t.length).fill(n ? r.ZERO : void 0), o = t.reduce((a, c, l) => r.is0(c) ? a : (i[l] = a, r.mul(a, c)), r.ONE), s = r.inv(o);
  return t.reduceRight((a, c, l) => r.is0(c) ? a : (i[l] = r.mul(a, i[l]), r.mul(a, c)), s), i;
}
function hu(e, t) {
  const n = e, r = (n.ORDER - Ae) / ir, i = n.pow(t, r), o = n.eql(i, n.ONE), s = n.eql(i, n.ZERO), a = n.eql(i, n.neg(n.ONE));
  if (!o && !s && !a)
    throw new Error("invalid Legendre symbol result");
  return o ? 1 : s ? 0 : -1;
}
function bv(e, t) {
  if (t !== void 0 && th(t), e <= Fe)
    throw new Error("invalid n length: expected positive n, got " + e);
  if (t !== void 0 && t < 1)
    throw new Error("invalid n length: expected positive bit length, got " + t);
  const n = _l(e);
  if (t !== void 0 && t < n)
    throw new Error(`invalid n length: expected bit length (${n}) >= n.length (${t})`);
  const r = t !== void 0 ? t : n, i = Math.ceil(r / 8);
  return { nBitLength: r, nByteLength: i };
}
const wu = /* @__PURE__ */ new WeakMap();
class fh {
  ORDER;
  BITS;
  BYTES;
  isLE;
  ZERO = Fe;
  ONE = Ae;
  _lengths;
  _mod;
  constructor(t, n = {}) {
    if (t <= Ae)
      throw new Error("invalid field: expected ORDER > 1, got " + t);
    let r;
    this.isLE = !1, n != null && typeof n == "object" && (typeof n.BITS == "number" && (r = n.BITS), typeof n.sqrt == "function" && Object.defineProperty(this, "sqrt", { value: n.sqrt, enumerable: !0 }), typeof n.isLE == "boolean" && (this.isLE = n.isLE), n.allowedLengths && (this._lengths = Object.freeze(n.allowedLengths.slice())), typeof n.modFromBytes == "boolean" && (this._mod = n.modFromBytes));
    const { nBitLength: i, nByteLength: o } = bv(t, r);
    if (o > 2048)
      throw new Error("invalid field: expected ORDER of <= 2048 bytes");
    this.ORDER = t, this.BITS = i, this.BYTES = o, Object.freeze(this);
  }
  create(t) {
    return Te(t, this.ORDER);
  }
  isValid(t) {
    if (typeof t != "bigint")
      throw new TypeError("invalid field element: expected bigint, got " + typeof t);
    return Fe <= t && t < this.ORDER;
  }
  is0(t) {
    return t === Fe;
  }
  // is valid and invertible
  isValidNot0(t) {
    return !this.is0(t) && this.isValid(t);
  }
  isOdd(t) {
    return (t & Ae) === Ae;
  }
  neg(t) {
    return Te(-t, this.ORDER);
  }
  eql(t, n) {
    return t === n;
  }
  sqr(t) {
    return Te(t * t, this.ORDER);
  }
  add(t, n) {
    return Te(t + n, this.ORDER);
  }
  sub(t, n) {
    return Te(t - n, this.ORDER);
  }
  mul(t, n) {
    return Te(t * n, this.ORDER);
  }
  pow(t, n) {
    return mv(this, t, n);
  }
  div(t, n) {
    return Te(t * pu(n, this.ORDER), this.ORDER);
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
    return pu(t, this.ORDER);
  }
  sqrt(t) {
    let n = wu.get(this);
    return n || wu.set(this, n = wv(this.ORDER)), n(this, t);
  }
  toBytes(t) {
    return this.isLE ? rh(t, this.BYTES) : Sl(t, this.BYTES);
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
    let c = o ? Qr(t) : no(t);
    if (a && (c = Te(c, s)), !n && !this.isValid(c))
      throw new Error("invalid field element: outside of range 0..ORDER");
    return c;
  }
  // TODO: we don't need it here, move out to separate fn
  invertBatch(t) {
    return uh(this, t);
  }
  // We can't move this out because Fp6, Fp12 implement it
  // and it's unclear what to return in there.
  cmov(t, n, r) {
    return Wn(r, "condition"), r ? n : t;
  }
}
Object.freeze(fh.prototype);
function sa(e, t = {}) {
  return new fh(e, t);
}
function ph(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  if (e <= Ae)
    throw new Error("field order must be greater than 1");
  const t = _l(e - Ae);
  return Math.ceil(t / 8);
}
function hh(e) {
  const t = ph(e);
  return t + Math.ceil(t / 2);
}
function wh(e, t, n = !1) {
  ae(e);
  const r = e.length, i = ph(t), o = Math.max(hh(t), 16);
  if (r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const s = n ? Qr(e) : no(e), a = Te(s, t - Ae) + Ae;
  return n ? rh(a, i) : Sl(a, i);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ei = /* @__PURE__ */ BigInt(0), or = /* @__PURE__ */ BigInt(1);
function fs(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function Hi(e, t) {
  const n = uh(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function yh(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function za(e, t) {
  yh(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = Il(e), s = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: s };
}
function yu(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: s } = n;
  let a = Number(e & i), c = e >> s;
  a > r && (a -= o, c += or);
  const l = t * r, d = l + Math.abs(a) - 1, u = a === 0, f = a < 0, p = t % 2 !== 0;
  return { nextN: c, offset: d, isZero: u, isNeg: f, isNegF: p, offsetF: l };
}
const Ma = /* @__PURE__ */ new WeakMap(), gh = /* @__PURE__ */ new WeakMap();
function Ka(e) {
  return gh.get(e) || 1;
}
function gu(e) {
  if (e !== ei)
    throw new Error("invalid wNAF");
}
let mh = class {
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
    for (; n > ei; )
      n & or && (r = r.add(i)), i = i.double(), n >>= or;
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
      const { nextN: c, offset: l, isZero: d, isNeg: u, isNegF: f, offsetF: p } = yu(r, a, s);
      r = c, d ? o = o.add(fs(f, n[p])) : i = i.add(fs(u, n[l]));
    }
    return gu(r), { p: i, f: o };
  }
  /**
   * Implements unsafe EC multiplication using precomputed tables
   * and w-ary non-adjacent form.
   * @param acc - accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = za(t, this.bits);
    for (let s = 0; s < o.windows && r !== ei; s++) {
      const { nextN: a, offset: c, isZero: l, isNeg: d } = yu(r, s, o);
      if (r = a, !l) {
        const u = n[c];
        i = i.add(d ? u.negate() : u);
      }
    }
    return gu(r), i;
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
    yh(n, this.bits), gh.set(t, n), Ma.delete(t);
  }
  hasCache(t) {
    return Ka(t) !== 1;
  }
};
function vv(e, t, n, r) {
  let i = t, o = e.ZERO, s = e.ZERO;
  for (; n > ei || r > ei; )
    n & or && (o = o.add(i)), r & or && (s = s.add(i)), i = i.double(), n >>= or, r >>= or;
  return { p1: o, p2: s };
}
function mu(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return gv(t), t;
  } else
    return sa(e, { isLE: n });
}
function bh(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const l = t[c];
    if (!(typeof l == "bigint" && l > ei))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = mu(t.p, n.Fp, r), o = mu(t.n, n.Fn, r), a = ["Gx", "Gy", "a", e === "weierstrass" ? "b" : "d"];
  for (const c of a)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
function Bl(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const An = /* @__PURE__ */ BigInt(0), Ce = /* @__PURE__ */ BigInt(1), Fa = /* @__PURE__ */ BigInt(2), xv = /* @__PURE__ */ BigInt(8);
function kv(e, t, n, r) {
  const i = e.sqr(n), o = e.sqr(r), s = e.add(e.mul(t.a, i), o), a = e.add(e.ONE, e.mul(t.d, e.mul(i, o)));
  return e.eql(s, a);
}
function Ev(e, t = {}) {
  const n = t, r = bh("edwards", e, n, n.FpFnLE), { Fp: i, Fn: o } = r;
  let s = r.CURVE;
  const { h: a } = s;
  di(n, {}, { uvRatio: "function" });
  const c = Fa << BigInt(o.BYTES * 8) - Ce, l = (y) => i.create(y), d = n.uvRatio === void 0 ? (y, w) => {
    try {
      return { isValid: !0, value: i.sqrt(i.div(y, w)) };
    } catch {
      return { isValid: !1, value: An };
    }
  } : n.uvRatio;
  if (!kv(i, s, s.Gx, s.Gy))
    throw new Error("bad curve params: generator point");
  function u(y, w, m = !1) {
    const g = m ? Ce : An;
    return us("coordinate " + y, w, g, c), w;
  }
  function f(y) {
    if (!(y instanceof p))
      throw new Error("EdwardsPoint expected");
  }
  class p {
    // base / generator point
    static BASE = new p(s.Gx, s.Gy, Ce, l(s.Gx * s.Gy));
    // zero / infinity / identity point
    static ZERO = new p(An, Ce, Ce, An);
    // 0, 1, 1, 0
    // math field
    static Fp = i;
    // scalar field
    static Fn = o;
    X;
    Y;
    Z;
    T;
    constructor(w, m, g, b) {
      this.X = u("x", w), this.Y = u("y", m), this.Z = u("z", g, !0), this.T = u("t", b), Object.freeze(this);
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
      return u("x", m), u("y", g), new p(m, g, Ce, l(m * g));
    }
    // Uses algo from RFC8032 5.1.3.
    static fromBytes(w, m = !1) {
      const g = i.BYTES, { a: b, d: O } = s;
      w = Pc(ae(w, g, "point")), Wn(m, "zip215");
      const B = Pc(w), C = w[g - 1];
      B[g - 1] = C & -129;
      const H = Qr(B), L = m ? c : i.ORDER;
      us("point.y", H, An, L);
      const T = l(H * H), N = l(T - Ce), D = l(O * T - b);
      let { isValid: k, value: E } = d(N, D);
      if (!k)
        throw new Error("bad point: invalid y coordinate");
      const x = (E & Ce) === Ce, v = (C & 128) !== 0;
      if (!m && E === An && v)
        throw new Error("bad point: x=0 and x_0=1");
      return v !== x && (E = l(-E)), p.fromAffine({ x: E, y: H });
    }
    static fromHex(w, m = !1) {
      return p.fromBytes(Ge(w), m);
    }
    get x() {
      return this.toAffine().x;
    }
    get y() {
      return this.toAffine().y;
    }
    precompute(w = 8, m = !0) {
      return h.createCache(this, w), m || this.multiply(Fa), this;
    }
    // Useful in fromAffine() - not for fromBytes(), which always created valid points.
    assertValidity() {
      const w = this, { a: m, d: g } = s;
      if (w.is0())
        throw new Error("bad point: ZERO");
      const { X: b, Y: O, Z: B, T: C } = w, H = l(b * b), L = l(O * O), T = l(B * B), N = l(T * T), D = l(H * m), k = l(T * l(D + L)), E = l(N + l(g * l(H * L)));
      if (k !== E)
        throw new Error("bad point: equation left != right (1)");
      const x = l(b * O), v = l(B * C);
      if (x !== v)
        throw new Error("bad point: equation left != right (2)");
    }
    // Compare one point to another.
    equals(w) {
      f(w);
      const { X: m, Y: g, Z: b } = this, { X: O, Y: B, Z: C } = w, H = l(m * C), L = l(O * b), T = l(g * C), N = l(B * b);
      return H === L && T === N;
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
      const { a: w } = s, { X: m, Y: g, Z: b } = this, O = l(m * m), B = l(g * g), C = l(Fa * l(b * b)), H = l(w * O), L = m + g, T = l(l(L * L) - O - B), N = H + B, D = N - C, k = H - B, E = l(T * D), x = l(N * k), v = l(T * k), _ = l(D * N);
      return new p(E, x, _, v);
    }
    // Fast algo for adding 2 Extended Points.
    // https://hyperelliptic.org/EFD/g1p/auto-twisted-extended.html#addition-add-2008-hwcd
    // Cost: 9M + 1*a + 1*d + 7add.
    add(w) {
      f(w);
      const { a: m, d: g } = s, { X: b, Y: O, Z: B, T: C } = this, { X: H, Y: L, Z: T, T: N } = w, D = l(b * H), k = l(O * L), E = l(C * g * N), x = l(B * T), v = l((b + O) * (H + L) - D - k), _ = x - E, P = x + E, S = l(k - m * D), I = l(v * _), $ = l(P * S), R = l(v * S), U = l(_ * P);
      return new p(I, $, U, R);
    }
    subtract(w) {
      return f(w), this.add(w.negate());
    }
    // Constant-time multiplication.
    multiply(w) {
      if (!o.isValidNot0(w))
        throw new RangeError("invalid scalar: expected 1 <= sc < curve.n");
      const { p: m, f: g } = h.cached(this, w, (b) => Hi(p, b));
      return Hi(p, [m, g])[0];
    }
    // Non-constant-time multiplication. Uses double-and-add algorithm.
    // It's faster, but should only be used when you don't care about
    // an exposed private key e.g. sig verification.
    // Keeps the same subgroup-scalar contract: 0 is allowed for public-scalar callers, but
    // n and larger values are rejected instead of being reduced mod n to the identity point.
    multiplyUnsafe(w) {
      if (!o.isValid(w))
        throw new RangeError("invalid scalar: expected 0 <= sc < curve.n");
      return w === An ? p.ZERO : this.is0() || w === Ce ? this : h.unsafe(this, w, (m) => Hi(p, m));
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
      const { X: b, Y: O, Z: B } = m, C = m.is0();
      g == null && (g = C ? xv : i.inv(B));
      const H = l(b * g), L = l(O * g), T = i.mul(B, g);
      if (C)
        return { x: An, y: Ce };
      if (T !== Ce)
        throw new Error("invZ was invalid");
      return { x: H, y: L };
    }
    clearCofactor() {
      return a === Ce ? this : this.multiplyUnsafe(a);
    }
    toBytes() {
      const { x: w, y: m } = this.toAffine(), g = i.toBytes(m);
      return g[g.length - 1] |= w & Ce ? 128 : 0, g;
    }
    toHex() {
      return Y(this.toBytes());
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const h = new mh(p, o.BITS);
  return o.BITS >= 8 && p.BASE.precompute(8), Object.freeze(p.prototype), Object.freeze(p), p;
}
class Av {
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
    fu();
  }
  static fromHex(t) {
    fu();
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
function Sv(e, t, n = {}) {
  if (typeof t != "function")
    throw new Error('"hash" function param is required');
  const r = t, i = n;
  di(i, {}, {
    adjustScalarBytes: "function",
    randomBytes: "function",
    domain: "function",
    prehash: "function",
    zip215: "boolean",
    mapToCurve: "function"
  });
  const { prehash: o } = i, { BASE: s, Fp: a, Fn: c } = e, l = r.outputLen, d = 2 * a.BYTES;
  if (l !== void 0 && (ds(l, "hash.outputLen"), l !== d))
    throw new Error(`hash.outputLen must be ${d}, got ${l}`);
  const u = i.randomBytes === void 0 ? El : i.randomBytes, f = i.adjustScalarBytes === void 0 ? (k) => k : i.adjustScalarBytes, p = i.domain === void 0 ? (k, E, x) => {
    if (Wn(x, "phflag"), E.length || x)
      throw new Error("Contexts/pre-hash are not supported");
    return k;
  } : i.domain;
  function h(k) {
    return c.create(Qr(k));
  }
  function y(k) {
    const E = H.secretKey;
    ae(k, H.secretKey, "secretKey");
    const x = ae(r(k), 2 * E, "hashedSecretKey"), v = f(x.slice(0, E)), _ = x.slice(E, 2 * E), P = h(v);
    return { head: v, prefix: _, scalar: P };
  }
  function w(k) {
    const { head: E, prefix: x, scalar: v } = y(k), _ = s.multiply(v), P = _.toBytes();
    return { head: E, prefix: x, scalar: v, point: _, pointBytes: P };
  }
  function m(k) {
    return w(k).pointBytes;
  }
  function g(k = Uint8Array.of(), ...E) {
    const x = ft(...E);
    return h(r(p(x, ae(k, void 0, "context"), !!o)));
  }
  function b(k, E, x = {}) {
    k = ae(k, void 0, "message"), o && (k = o(k));
    const { prefix: v, scalar: _, pointBytes: P } = w(E), S = g(x.context, v, k), I = s.multiply(S).toBytes(), $ = g(x.context, I, P, k), R = c.create(S + $ * _);
    if (!c.isValid(R))
      throw new Error("sign failed: invalid s");
    const U = ft(I, c.toBytes(R));
    return ae(U, H.signature, "result");
  }
  const O = {
    zip215: i.zip215
  };
  function B(k, E, x, v = O) {
    const { context: _ } = v, P = v.zip215 === void 0 ? !!O.zip215 : v.zip215, S = H.signature;
    k = ae(k, S, "signature"), E = ae(E, void 0, "message"), x = ae(x, H.publicKey, "publicKey"), P !== void 0 && Wn(P, "zip215"), o && (E = o(E));
    const I = S / 2, $ = k.subarray(0, I), R = Qr(k.subarray(I, S));
    let U, F, z;
    try {
      U = e.fromBytes(x, P), F = e.fromBytes($, P), z = s.multiplyUnsafe(R);
    } catch {
      return !1;
    }
    if (!P && U.isSmallOrder())
      return !1;
    const K = g(_, $, x, E);
    return F.add(U.multiplyUnsafe(K)).subtract(z).clearCofactor().is0();
  }
  const C = a.BYTES, H = {
    secretKey: C,
    publicKey: C,
    signature: 2 * C,
    seed: C
  };
  function L(k) {
    return k = k === void 0 ? u(H.seed) : k, ae(k, H.seed, "seed");
  }
  function T(k) {
    return kl(k) && k.length === H.secretKey;
  }
  function N(k, E) {
    try {
      return !!e.fromBytes(k, E === void 0 ? O.zip215 : E);
    } catch {
      return !1;
    }
  }
  const D = {
    getExtendedPublicKey: w,
    randomSecretKey: L,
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
    toMontgomery(k) {
      const { y: E } = e.fromBytes(k), x = H.publicKey, v = x === 32;
      if (!v && x !== 57)
        throw new Error("only defined for 25519 and 448");
      const _ = v ? a.div(Ce + E, Ce - E) : a.div(E - Ce, E + Ce);
      return a.toBytes(_);
    },
    toMontgomerySecret(k) {
      const E = H.secretKey;
      ae(k, E);
      const x = r(k.subarray(0, E));
      return f(x).subarray(0, E);
    }
  };
  return Object.freeze(H), Object.freeze(D), Object.freeze({
    keygen: Bl(L, m),
    getPublicKey: m,
    sign: b,
    verify: B,
    utils: D,
    Point: e,
    lengths: H
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const _v = /* @__PURE__ */ BigInt(0), Ni = /* @__PURE__ */ BigInt(1), bu = /* @__PURE__ */ BigInt(2), Iv = /* @__PURE__ */ BigInt(5), Tv = /* @__PURE__ */ BigInt(8), zi = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffed"), vh = {
  p: zi,
  n: BigInt("0x1000000000000000000000000000000014def9dea2f79cd65812631a5cf5d3ed"),
  h: Tv,
  a: BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffec"),
  d: BigInt("0x52036cee2b6ffe738cc740797779e89800700a4d4141d8ab75eb4dca135978a3"),
  Gx: BigInt("0x216936d3cd6e53fec0a4e231fdd6dc5c692cc7609525a7b2c9562d608f25d51a"),
  Gy: BigInt("0x6666666666666666666666666666666666666666666666666666666666666658")
};
function Bv(e) {
  const t = BigInt(10), n = BigInt(20), r = BigInt(40), i = BigInt(80), o = zi, a = e * e % o * e % o, c = me(a, bu, o) * a % o, l = me(c, Ni, o) * e % o, d = me(l, Iv, o) * l % o, u = me(d, t, o) * d % o, f = me(u, n, o) * u % o, p = me(f, r, o) * f % o, h = me(p, i, o) * p % o, y = me(h, i, o) * p % o, w = me(y, t, o) * d % o;
  return { pow_p_5_8: me(w, bu, o) * e % o, b2: a };
}
function Pv(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const $c = /* @__PURE__ */ BigInt("19681161376707505956807079304988542015446066515923890162744021073123829784752");
function xh(e, t) {
  const n = zi, r = Te(t * t * t, n), i = Te(r * r * t, n), o = Bv(e * i).pow_p_5_8;
  let s = Te(e * r * o, n);
  const a = Te(t * s * s, n), c = s, l = Te(s * $c, n), d = a === e, u = a === Te(-e, n), f = a === Te(-e * $c, n);
  return d && (s = c), (u || f) && (s = l), Qn(s, n) && (s = Te(-s, n)), { isValid: d || u, value: s };
}
const sr = /* @__PURE__ */ Ev(vh, { uvRatio: xh }), er = sr.Fp, $v = sr.Fn;
function Ov(e) {
  return Sv(sr, Tc, Object.assign({ adjustScalarBytes: Pv, zip215: !0 }, e));
}
const Et = /* @__PURE__ */ Ov({}), vu = $c, Rv = /* @__PURE__ */ BigInt("54469307008909316920995813868745141605393597292927456921205312896311721017578"), xu = (e) => xh(Ni, e), Cv = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"), Lv = (e) => er.create(Qr(e) & Cv);
class tt extends Av {
  // Do NOT change syntax: the following gymnastics is done,
  // because typescript strips comments, which makes bundlers disable tree-shaking.
  // prettier-ignore
  static BASE = new tt(sr.BASE);
  // prettier-ignore
  static ZERO = new tt(sr.ZERO);
  // prettier-ignore
  static Fp = er;
  // prettier-ignore
  static Fn = $v;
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
    return new tt(sr.fromAffine(t));
  }
  assertSame(t) {
    if (!(t instanceof tt))
      throw new Error("RistrettoPoint expected");
  }
  init(t) {
    return new tt(t);
  }
  static fromBytes(t) {
    Kt(t, 32);
    const { a: n, d: r } = vh, i = zi, o = (O) => er.create(O), s = Lv(t);
    if (!av(er.toBytes(s), t) || Qn(s, i))
      throw new Error("invalid ristretto255 encoding 1");
    const a = o(s * s), c = o(Ni + n * a), l = o(Ni - n * a), d = o(c * c), u = o(l * l), f = o(n * r * d - u), { isValid: p, value: h } = xu(o(f * u)), y = o(h * l), w = o(h * y * f);
    let m = o((s + s) * y);
    Qn(m, i) && (m = o(-m));
    const g = o(c * w), b = o(m * g);
    if (!p || Qn(b, i) || g === _v)
      throw new Error("invalid ristretto255 encoding 2");
    return new tt(new sr(m, g, Ni, b));
  }
  /**
   * Converts ristretto-encoded string to ristretto point.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-decode).
   * @param hex - Ristretto-encoded 32 bytes. Not every 32-byte string is valid ristretto encoding
   */
  static fromHex(t) {
    return tt.fromBytes(bl(t));
  }
  /**
   * Encodes ristretto point to Uint8Array.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-encode).
   */
  toBytes() {
    let { X: t, Y: n, Z: r, T: i } = this.ep;
    const o = zi, s = (w) => er.create(w), a = s(s(r + n) * s(r - n)), c = s(t * n), l = s(c * c), { value: d } = xu(s(a * l)), u = s(d * a), f = s(d * c), p = s(u * f * i);
    let h;
    if (Qn(i * p, o)) {
      let w = s(n * vu), m = s(t * vu);
      t = w, n = m, h = s(u * Rv);
    } else
      h = f;
    Qn(t * p, o) && (n = s(-n));
    let y = s((r - n) * h);
    return Qn(y, o) && (y = s(-y)), er.toBytes(y);
  }
  /**
   * Compares two Ristretto points.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-equals).
   */
  equals(t) {
    this.assertSame(t);
    const { X: n, Y: r } = this.ep, { X: i, Y: o } = t.ep, s = (l) => er.create(l), a = s(n * o) === s(r * i), c = s(r * o) === s(n * i);
    return a || c;
  }
  is0() {
    return this.equals(tt.ZERO);
  }
}
Object.freeze(tt.BASE);
Object.freeze(tt.ZERO);
Object.freeze(tt.prototype);
Object.freeze(tt);
class ku {
  oHash;
  iHash;
  blockLen;
  outputLen;
  canXOF = !1;
  finished = !1;
  destroyed = !1;
  constructor(t, n) {
    if (Yp(t), Kt(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), Ft(i);
  }
  update(t) {
    return Jr(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    Jr(this), gl(t, this), this.finished = !0;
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
const Oc = /* @__PURE__ */ (() => {
  const e = ((t, n, r) => new ku(t, n).update(r).digest());
  return e.create = (t, n) => new ku(t, n), e;
})();
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Eu = (e, t) => (e + (e >= 0 ? t : -t) / kh) / t;
function Hv(e, t, n) {
  us("scalar", e, Lt, n);
  const [[r, i], [o, s]] = t, a = Eu(s * e, n), c = Eu(-i * e, n);
  let l = e - a * r - c * o, d = -a * i - c * s;
  const u = l < Lt, f = d < Lt;
  u && (l = -l), f && (d = -d);
  const p = Il(Math.ceil(_l(n) / 2)) + Mn;
  if (l < Lt || l >= p || d < Lt || d >= p)
    throw new Error("splitScalar (endomorphism): failed for k");
  return { k1neg: u, k1: l, k2neg: f, k2: d };
}
function Rc(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function ja(e, t) {
  di(e);
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return Wn(n.lowS, "lowS"), Wn(n.prehash, "prehash"), n.format !== void 0 && Rc(n.format), n;
}
let Nv = class extends Error {
  constructor(t = "") {
    super(t);
  }
};
const bt = {
  // asn.1 DER encoding utils
  Err: Nv,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = bt;
      if (ds(e, "tag"), e < 0 || e > 255)
        throw new n("tlv.encode: wrong tag");
      if (typeof t != "string")
        throw new TypeError('"data" expected string, got type=' + typeof t);
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = bo(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? bo(i.length / 2 | 128) : "";
      return bo(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = bt;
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
      const { Err: t } = bt;
      if (Al(e), e < Lt)
        throw new t("integer: negative integers are not allowed");
      let n = bo(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = bt;
      if (e.length < 1)
        throw new t("invalid signature integer: empty");
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e.length > 1 && e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return no(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = bt, i = ae(e, void 0, "signature"), { v: o, l: s } = r.decode(48, i);
    if (s.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: a, l: c } = r.decode(2, o), { v: l, l: d } = r.decode(2, c);
    if (d.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(a), s: n.decode(l) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = bt, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
};
Object.freeze(bt._tlv);
Object.freeze(bt._int);
Object.freeze(bt);
const Lt = /* @__PURE__ */ BigInt(0), Mn = /* @__PURE__ */ BigInt(1), kh = /* @__PURE__ */ BigInt(2), vo = /* @__PURE__ */ BigInt(3), Uv = /* @__PURE__ */ BigInt(4);
function Dv(e, t = {}) {
  const n = bh("weierstrass", e, t), r = n.Fp, i = n.Fn;
  let o = n.CURVE;
  const { h: s, n: a } = o;
  di(t, {}, {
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
  const d = Ah(r, i);
  function u() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function f(D, k, E) {
    if (l && k.is0())
      return Uint8Array.of(0);
    const { x, y: v } = k.toAffine(), _ = r.toBytes(x);
    if (Wn(E, "isCompressed"), E) {
      u();
      const P = !r.isOdd(v);
      return ft(Eh(P), _);
    } else
      return ft(Uint8Array.of(4), _, r.toBytes(v));
  }
  function p(D) {
    ae(D, void 0, "Point");
    const { publicKey: k, publicKeyUncompressed: E } = d, x = D.length, v = D[0], _ = D.subarray(1);
    if (l && x === 1 && v === 0)
      return { x: r.ZERO, y: r.ZERO };
    if (x === k && (v === 2 || v === 3)) {
      const P = r.fromBytes(_);
      if (!r.isValid(P))
        throw new Error("bad point: is not on curve, wrong x");
      const S = w(P);
      let I;
      try {
        I = r.sqrt(S);
      } catch (U) {
        const F = U instanceof Error ? ": " + U.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + F);
      }
      u();
      const $ = r.isOdd(I);
      return (v & 1) === 1 !== $ && (I = r.neg(I)), { x: P, y: I };
    } else if (x === E && v === 4) {
      const P = r.BYTES, S = r.fromBytes(_.subarray(0, P)), I = r.fromBytes(_.subarray(P, P * 2));
      if (!m(S, I))
        throw new Error("bad point: is not on curve");
      return { x: S, y: I };
    } else
      throw new Error(`bad point: got length ${x}, expected compressed=${k} or uncompressed=${E}`);
  }
  const h = t.toBytes === void 0 ? f : t.toBytes, y = t.fromBytes === void 0 ? p : t.fromBytes;
  function w(D) {
    const k = r.sqr(D), E = r.mul(k, D);
    return r.add(r.add(E, r.mul(D, o.a)), o.b);
  }
  function m(D, k) {
    const E = r.sqr(k), x = w(D);
    return r.eql(E, x);
  }
  if (!m(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const g = r.mul(r.pow(o.a, vo), Uv), b = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(g, b)))
    throw new Error("bad curve params: a or b");
  function O(D, k, E = !1) {
    if (!r.isValid(k) || E && r.is0(k))
      throw new Error(`bad point coordinate ${D}`);
    return k;
  }
  function B(D) {
    if (!(D instanceof L))
      throw new Error("Weierstrass Point expected");
  }
  function C(D) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return Hv(D, c.basises, i.ORDER);
  }
  function H(D, k, E, x, v) {
    return E = new L(r.mul(E.X, D), E.Y, E.Z), k = fs(x, k), E = fs(v, E), k.add(E);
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
    constructor(k, E, x) {
      this.X = O("x", k), this.Y = O("y", E, !0), this.Z = O("z", x), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(k) {
      const { x: E, y: x } = k || {};
      if (!k || !r.isValid(E) || !r.isValid(x))
        throw new Error("invalid affine point");
      if (k instanceof L)
        throw new Error("projective point not allowed");
      return r.is0(E) && r.is0(x) ? L.ZERO : new L(E, x, r.ONE);
    }
    static fromBytes(k) {
      const E = L.fromAffine(y(ae(k, void 0, "point")));
      return E.assertValidity(), E;
    }
    static fromHex(k) {
      return L.fromBytes(Ge(k));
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
    precompute(k = 8, E = !0) {
      return N.createCache(this, k), E || this.multiply(vo), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      const k = this;
      if (k.is0()) {
        if (t.allowInfinityPoint && r.is0(k.X) && r.eql(k.Y, r.ONE) && r.is0(k.Z))
          return;
        throw new Error("bad point: ZERO");
      }
      const { x: E, y: x } = k.toAffine();
      if (!r.isValid(E) || !r.isValid(x))
        throw new Error("bad point: x or y not field elements");
      if (!m(E, x))
        throw new Error("bad point: equation left != right");
      if (!k.isTorsionFree())
        throw new Error("bad point: not in prime-order subgroup");
    }
    hasEvenY() {
      const { y: k } = this.toAffine();
      if (!r.isOdd)
        throw new Error("Field doesn't support isOdd");
      return !r.isOdd(k);
    }
    /** Compare one point to another. */
    equals(k) {
      B(k);
      const { X: E, Y: x, Z: v } = this, { X: _, Y: P, Z: S } = k, I = r.eql(r.mul(E, S), r.mul(_, v)), $ = r.eql(r.mul(x, S), r.mul(P, v));
      return I && $;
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
      const { a: k, b: E } = o, x = r.mul(E, vo), { X: v, Y: _, Z: P } = this;
      let S = r.ZERO, I = r.ZERO, $ = r.ZERO, R = r.mul(v, v), U = r.mul(_, _), F = r.mul(P, P), z = r.mul(v, _);
      return z = r.add(z, z), $ = r.mul(v, P), $ = r.add($, $), S = r.mul(k, $), I = r.mul(x, F), I = r.add(S, I), S = r.sub(U, I), I = r.add(U, I), I = r.mul(S, I), S = r.mul(z, S), $ = r.mul(x, $), F = r.mul(k, F), z = r.sub(R, F), z = r.mul(k, z), z = r.add(z, $), $ = r.add(R, R), R = r.add($, R), R = r.add(R, F), R = r.mul(R, z), I = r.add(I, R), F = r.mul(_, P), F = r.add(F, F), R = r.mul(F, z), S = r.sub(S, R), $ = r.mul(F, U), $ = r.add($, $), $ = r.add($, $), new L(S, I, $);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(k) {
      B(k);
      const { X: E, Y: x, Z: v } = this, { X: _, Y: P, Z: S } = k;
      let I = r.ZERO, $ = r.ZERO, R = r.ZERO;
      const U = o.a, F = r.mul(o.b, vo);
      let z = r.mul(E, _), K = r.mul(x, P), j = r.mul(v, S), q = r.add(E, x), M = r.add(_, P);
      q = r.mul(q, M), M = r.add(z, K), q = r.sub(q, M), M = r.add(E, v);
      let W = r.add(_, S);
      return M = r.mul(M, W), W = r.add(z, j), M = r.sub(M, W), W = r.add(x, v), I = r.add(P, S), W = r.mul(W, I), I = r.add(K, j), W = r.sub(W, I), R = r.mul(U, M), I = r.mul(F, j), R = r.add(I, R), I = r.sub(K, R), R = r.add(K, R), $ = r.mul(I, R), K = r.add(z, z), K = r.add(K, z), j = r.mul(U, j), M = r.mul(F, M), K = r.add(K, j), j = r.sub(z, j), j = r.mul(U, j), M = r.add(M, j), z = r.mul(K, M), $ = r.add($, z), z = r.mul(W, M), I = r.mul(q, I), I = r.sub(I, z), z = r.mul(q, K), R = r.mul(W, R), R = r.add(R, z), new L(I, $, R);
    }
    subtract(k) {
      return B(k), this.add(k.negate());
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
    multiply(k) {
      const { endo: E } = t;
      if (!i.isValidNot0(k))
        throw new RangeError("invalid scalar: out of range");
      let x, v;
      const _ = (P) => N.cached(this, P, (S) => Hi(L, S));
      if (E) {
        const { k1neg: P, k1: S, k2neg: I, k2: $ } = C(k), { p: R, f: U } = _(S), { p: F, f: z } = _($);
        v = U.add(z), x = H(E.beta, R, F, P, I);
      } else {
        const { p: P, f: S } = _(k);
        x = P, v = S;
      }
      return Hi(L, [x, v])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(k) {
      const { endo: E } = t, x = this, v = k;
      if (!i.isValid(v))
        throw new RangeError("invalid scalar: out of range");
      if (v === Lt || x.is0())
        return L.ZERO;
      if (v === Mn)
        return x;
      if (N.hasCache(this))
        return this.multiply(v);
      if (E) {
        const { k1neg: _, k1: P, k2neg: S, k2: I } = C(v), { p1: $, p2: R } = vv(L, x, P, I);
        return H(E.beta, $, R, _, S);
      } else
        return N.unsafe(x, v);
    }
    /**
     * Converts Projective point to affine (x, y) coordinates.
     * (X, Y, Z) ∋ (x=X/Z, y=Y/Z).
     * @param invertedZ - Z^-1 (inverted zero) - optional, precomputation is useful for invertBatch
     */
    toAffine(k) {
      const E = this;
      let x = k;
      const { X: v, Y: _, Z: P } = E;
      if (r.eql(P, r.ONE))
        return { x: v, y: _ };
      const S = E.is0();
      x == null && (x = S ? r.ONE : r.inv(P));
      const I = r.mul(v, x), $ = r.mul(_, x), R = r.mul(P, x);
      if (S)
        return { x: r.ZERO, y: r.ZERO };
      if (!r.eql(R, r.ONE))
        throw new Error("invZ was invalid");
      return { x: I, y: $ };
    }
    /**
     * Checks whether Point is free of torsion elements (is in prime subgroup).
     * Always torsion-free for cofactor=1 curves.
     */
    isTorsionFree() {
      const { isTorsionFree: k } = t;
      return s === Mn ? !0 : k ? k(L, this) : N.unsafe(this, a).is0();
    }
    clearCofactor() {
      const { clearCofactor: k } = t;
      return s === Mn ? this : k ? k(L, this) : this.multiplyUnsafe(s);
    }
    isSmallOrder() {
      return s === Mn ? this.is0() : this.clearCofactor().is0();
    }
    toBytes(k = !0) {
      return Wn(k, "isCompressed"), this.assertValidity(), h(L, this, k);
    }
    toHex(k = !0) {
      return Y(this.toBytes(k));
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const T = i.BITS, N = new mh(L, t.endo ? Math.ceil(T / 2) : T);
  return T >= 8 && L.BASE.precompute(8), Object.freeze(L.prototype), Object.freeze(L), L;
}
function Eh(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function Ah(e, t) {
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
function zv(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes === void 0 ? El : t.randomBytes, i = Object.assign(Ah(e.Fp, n), {
    seed: Math.max(hh(n.ORDER), 16)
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
    return p = p === void 0 ? r(i.seed) : p, wh(ae(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, h = !0) {
    return e.BASE.multiply(n.fromBytes(p)).toBytes(h);
  }
  function l(p) {
    const { secretKey: h, publicKey: y, publicKeyUncompressed: w } = i, m = n._lengths;
    if (!kl(p))
      return;
    const g = ae(p, void 0, "key").length, b = g === y || g === w, O = g === h || !!m?.includes(g);
    if (!(b && O))
      return b;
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
  }, f = Bl(a, c);
  return Object.freeze(u), Object.freeze(i), Object.freeze({ getPublicKey: c, getSharedSecret: d, keygen: f, Point: e, utils: u, lengths: i });
}
function Mv(e, t, n = {}) {
  const r = t;
  Yp(r), di(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  }), n = Object.assign({}, n);
  const i = n.randomBytes === void 0 ? El : n.randomBytes, o = n.hmac === void 0 ? (v, _) => Oc(r, v, _) : n.hmac, { Fp: s, Fn: a } = e, { ORDER: c, BITS: l } = a, { keygen: d, getPublicKey: u, getSharedSecret: f, utils: p, lengths: h } = zv(e, n), y = {
    prehash: !0,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !0,
    format: "compact",
    extraEntropy: !1
  }, w = c * kh + Mn < s.ORDER;
  function m(v) {
    const _ = c >> Mn;
    return v > _;
  }
  function g(v, _) {
    if (!a.isValidNot0(_))
      throw new Error(`invalid signature ${v}: out of range 1..Point.Fn.ORDER`);
    return _;
  }
  function b() {
    if (w)
      throw new Error('"recovered" sig type is not supported for cofactor >2 curves');
  }
  function O(v, _) {
    Rc(_);
    const P = h.signature, S = _ === "compact" ? P : _ === "recovered" ? P + 1 : void 0;
    return ae(v, S);
  }
  class B {
    r;
    s;
    recovery;
    constructor(_, P, S) {
      if (this.r = g("r", _), this.s = g("s", P), S != null) {
        if (b(), ![0, 1, 2, 3].includes(S))
          throw new Error("invalid recovery id");
        this.recovery = S;
      }
      Object.freeze(this);
    }
    static fromBytes(_, P = y.format) {
      O(_, P);
      let S;
      if (P === "der") {
        const { r: U, s: F } = bt.toSig(ae(_));
        return new B(U, F);
      }
      P === "recovered" && (S = _[0], P = "compact", _ = _.subarray(1));
      const I = h.signature / 2, $ = _.subarray(0, I), R = _.subarray(I, I * 2);
      return new B(a.fromBytes($), a.fromBytes(R), S);
    }
    static fromHex(_, P) {
      return this.fromBytes(Ge(_), P);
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
      const { r: P, s: S } = this, I = this.assertRecovery(), $ = I === 2 || I === 3 ? P + c : P;
      if (!s.isValid($))
        throw new Error("invalid recovery id: sig.r+curve.n != R.x");
      const R = s.toBytes($), U = e.fromBytes(ft(Eh((I & 1) === 0), R)), F = a.inv($), z = H(ae(_, void 0, "msgHash")), K = a.create(-z * F), j = a.create(S * F), q = e.BASE.multiplyUnsafe(K).add(U.multiplyUnsafe(j));
      if (q.is0())
        throw new Error("invalid recovery: point at infinify");
      return q.assertValidity(), q;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return m(this.s);
    }
    toBytes(_ = y.format) {
      if (Rc(_), _ === "der")
        return Ge(bt.hexFromSig(this));
      const { r: P, s: S } = this, I = a.toBytes(P), $ = a.toBytes(S);
      return _ === "recovered" ? (b(), ft(Uint8Array.of(this.assertRecovery()), I, $)) : ft(I, $);
    }
    toHex(_) {
      return Y(this.toBytes(_));
    }
  }
  Object.freeze(B.prototype), Object.freeze(B);
  const C = n.bits2int === void 0 ? function(_) {
    if (_.length > 8192)
      throw new Error("input is too large");
    const P = no(_), S = _.length * 8 - l;
    return S > 0 ? P >> BigInt(S) : P;
  } : n.bits2int, H = n.bits2int_modN === void 0 ? function(_) {
    return a.create(C(_));
  } : n.bits2int_modN, L = Il(l);
  function T(v) {
    return us("num < 2^" + l, v, Lt, L), a.toBytes(v);
  }
  function N(v, _) {
    return ae(v, void 0, "message"), _ ? ae(r(v), void 0, "prehashed message") : v;
  }
  function D(v, _, P) {
    const { lowS: S, prehash: I, extraEntropy: $ } = ja(P, y);
    v = N(v, I);
    const R = H(v), U = a.fromBytes(_);
    if (!a.isValidNot0(U))
      throw new Error("invalid private key");
    const F = [T(U), T(R)];
    if ($ != null && $ !== !1) {
      const q = $ === !0 ? i(h.secretKey) : $;
      F.push(ae(q, void 0, "extraEntropy"));
    }
    const z = ft(...F), K = R;
    function j(q) {
      const M = C(q);
      if (!a.isValidNot0(M))
        return;
      const W = a.inv(M), G = e.BASE.multiply(M).toAffine(), re = a.create(G.x);
      if (re === Lt)
        return;
      const ne = a.create(W * a.create(K + re * U));
      if (ne === Lt)
        return;
      let xe = (G.x === re ? 0 : 2) | Number(G.y & Mn), Ye = ne;
      return S && m(ne) && (Ye = a.neg(ne), xe ^= 1), new B(re, Ye, w ? void 0 : xe);
    }
    return { seed: z, k2sig: j };
  }
  function k(v, _, P = {}) {
    const { seed: S, k2sig: I } = D(v, _, P);
    return dv(r.outputLen, a.BYTES, o)(S, I).toBytes(P.format);
  }
  function E(v, _, P, S = {}) {
    const { lowS: I, prehash: $, format: R } = ja(S, y);
    if (P = ae(P, void 0, "publicKey"), _ = N(_, $), !kl(v)) {
      const U = v instanceof B ? ", use sig.toBytes()" : "";
      throw new Error("verify expects Uint8Array signature" + U);
    }
    O(v, R);
    try {
      const U = B.fromBytes(v, R), F = e.fromBytes(P);
      if (I && U.hasHighS())
        return !1;
      const { r: z, s: K } = U, j = H(_), q = a.inv(K), M = a.create(j * q), W = a.create(z * q), G = e.BASE.multiplyUnsafe(M).add(F.multiplyUnsafe(W));
      return G.is0() ? !1 : a.create(G.x) === z;
    } catch {
      return !1;
    }
  }
  function x(v, _, P = {}) {
    const { prehash: S } = ja(P, y);
    return _ = N(_, S), B.fromBytes(v, "recovered").recoverPublicKey(_).toBytes();
  }
  return Object.freeze({
    keygen: d,
    getPublicKey: u,
    getSharedSecret: f,
    utils: p,
    lengths: h,
    Point: e,
    sign: k,
    verify: E,
    recoverPublicKey: x,
    Signature: B,
    hash: r
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const aa = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, Kv = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, Fv = /* @__PURE__ */ BigInt(0), Cc = /* @__PURE__ */ BigInt(2);
function jv(e) {
  const t = aa.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), s = BigInt(23), a = BigInt(44), c = BigInt(88), l = e * e * e % t, d = l * l * e % t, u = me(d, n, t) * d % t, f = me(u, n, t) * d % t, p = me(f, Cc, t) * l % t, h = me(p, i, t) * p % t, y = me(h, o, t) * h % t, w = me(y, a, t) * y % t, m = me(w, c, t) * w % t, g = me(m, a, t) * y % t, b = me(g, n, t) * d % t, O = me(b, s, t) * h % t, B = me(O, r, t) * l % t, C = me(B, Cc, t);
  if (!ps.eql(ps.sqr(C), e))
    throw new Error("Cannot find square root");
  return C;
}
const ps = sa(aa.p, { sqrt: jv }), xr = /* @__PURE__ */ Dv(aa, {
  Fp: ps,
  endo: Kv
}), pe = /* @__PURE__ */ Mv(xr, de), Au = {};
function hs(e, ...t) {
  let n = Au[e];
  if (n === void 0) {
    const r = de(cv(e));
    n = ft(r, r), Au[e] = n;
  }
  return de(ft(n, ...t));
}
const ca = (e) => e.toBytes(!0).slice(1), la = (e) => e % Cc === Fv;
function Sh(e) {
  const { Fn: t, BASE: n } = xr, r = t.fromBytes(e), i = n.multiply(r);
  return { scalar: la(i.y) ? r : t.neg(r), bytes: ca(i) };
}
function _h(e) {
  const t = ps;
  if (!t.isValidNot0(e))
    throw new Error("invalid x: Fail if x ≥ p");
  const n = t.create(e * e), r = t.create(n * e + BigInt(7));
  let i = t.sqrt(r);
  la(i) || (i = t.neg(i));
  const o = xr.fromAffine({ x: e, y: i });
  return o.assertValidity(), o;
}
const Vr = no;
function Ih(...e) {
  return xr.Fn.create(Vr(hs("BIP0340/challenge", ...e)));
}
function Su(e) {
  return Sh(e).bytes;
}
function Vv(e, t, n = vl(32)) {
  const { Fn: r, BASE: i } = xr, o = ae(e, void 0, "message"), { bytes: s, scalar: a } = Sh(t), c = ae(n, 32, "auxRand"), l = r.toBytes(a ^ Vr(hs("BIP0340/aux", c))), d = hs("BIP0340/nonce", l, s, o), u = r.create(Vr(d));
  if (u === 0n)
    throw new Error("sign failed: k is zero");
  const f = i.multiply(u), p = la(f.y) ? u : r.neg(u), h = ca(f), y = Ih(h, s, o), w = new Uint8Array(64);
  if (w.set(h, 0), w.set(r.toBytes(r.create(p + y * a)), 32), !Th(w, o, s))
    throw new Error("sign: Invalid signature produced");
  return w;
}
function Th(e, t, n) {
  const { Fp: r, Fn: i, BASE: o } = xr, s = ae(e, 64, "signature"), a = ae(t, void 0, "message"), c = ae(n, 32, "publicKey");
  try {
    const l = _h(Vr(c)), d = Vr(s.subarray(0, 32));
    if (!r.isValidNot0(d))
      return !1;
    const u = Vr(s.subarray(32, 64));
    if (!i.isValidNot0(u))
      return !1;
    const f = Ih(i.toBytes(d), ca(l), a), p = o.multiplyUnsafe(u).add(l.multiplyUnsafe(i.neg(f))), { x: h, y } = p.toAffine();
    return !(p.is0() || !la(y) || h !== d);
  } catch {
    return !1;
  }
}
const Ln = /* @__PURE__ */ (() => {
  const n = (r) => (r = r === void 0 ? vl(48) : r, wh(r, aa.n));
  return Object.freeze({
    keygen: Bl(n, Su),
    getPublicKey: Su,
    sign: Vv,
    verify: Th,
    Point: xr,
    utils: Object.freeze({
      randomSecretKey: n,
      taggedHash: hs,
      lift_x: _h,
      pointToBytes: ca
    }),
    lengths: Object.freeze({
      secretKey: 32,
      publicKey: 32,
      publicKeyHasPrefix: !1,
      signature: 64,
      seed: 48
    })
  });
})(), qv = /* @__PURE__ */ Uint8Array.from([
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
]), Bh = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), Wv = Bh.map((e) => (9 * e + 5) % 16), Ph = /* @__PURE__ */ (() => {
  const n = [[Bh], [Wv]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => qv[o]));
  return n;
})(), $h = Ph[0], Oh = Ph[1], Rh = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), Gv = /* @__PURE__ */ $h.map((e, t) => e.map((n) => Rh[t][n])), Zv = /* @__PURE__ */ Oh.map((e, t) => e.map((n) => Rh[t][n])), Yv = /* @__PURE__ */ Uint32Array.from([
  0,
  1518500249,
  1859775393,
  2400959708,
  2840853838
]), Xv = /* @__PURE__ */ Uint32Array.from([
  1352829926,
  1548603684,
  1836072691,
  2053994217,
  0
]);
function _u(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const xo = /* @__PURE__ */ new Uint32Array(16);
class Jv extends xl {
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
      xo[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, s = o, a = this.h2 | 0, c = a, l = this.h3 | 0, d = l, u = this.h4 | 0, f = u;
    for (let p = 0; p < 5; p++) {
      const h = 4 - p, y = Yv[p], w = Xv[p], m = $h[p], g = Oh[p], b = Gv[p], O = Zv[p];
      for (let B = 0; B < 16; B++) {
        const C = wo(r + _u(p, o, a, l) + xo[m[B]] + y, b[B]) + u | 0;
        r = u, u = l, l = wo(a, 10) | 0, a = o, o = C;
      }
      for (let B = 0; B < 16; B++) {
        const C = wo(i + _u(h, s, c, d) + xo[g[B]] + w, O[B]) + f | 0;
        i = f, f = d, d = wo(c, 10) | 0, c = s, s = C;
      }
    }
    this.set(this.h1 + a + d | 0, this.h2 + l + f | 0, this.h3 + u + i | 0, this.h4 + r + s | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    Ft(xo);
  }
  destroy() {
    this.destroyed = !0, Ft(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const Pl = /* @__PURE__ */ oa(() => new Jv()), Qv = BigInt(0), vi = BigInt(1), e1 = BigInt(2), t1 = BigInt(7), n1 = BigInt(256), r1 = BigInt(113), Ch = [], Lh = [], Hh = [];
for (let e = 0, t = vi, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], Ch.push(2 * (5 * r + n)), Lh.push((e + 1) * (e + 2) / 2 % 64);
  let i = Qv;
  for (let o = 0; o < 7; o++)
    t = (t << vi ^ (t >> t1) * r1) % n1, t & e1 && (i ^= vi << (vi << BigInt(o)) - vi);
  Hh.push(i);
}
const Nh = Qp(Hh, !0), i1 = Nh[0], o1 = Nh[1], Iu = (e, t, n) => n > 32 ? q0(e, t, n) : j0(e, t, n), Tu = (e, t, n) => n > 32 ? W0(e, t, n) : V0(e, t, n);
function s1(e, t = 24) {
  if (Mt(t, "rounds"), t < 1 || t > 24)
    throw new Error('"rounds" expected integer 1..24');
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let s = 0; s < 10; s++)
      n[s] = e[s] ^ e[s + 10] ^ e[s + 20] ^ e[s + 30] ^ e[s + 40];
    for (let s = 0; s < 10; s += 2) {
      const a = (s + 8) % 10, c = (s + 2) % 10, l = n[c], d = n[c + 1], u = Iu(l, d, 1) ^ n[a], f = Tu(l, d, 1) ^ n[a + 1];
      for (let p = 0; p < 50; p += 10)
        e[s + p] ^= u, e[s + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let s = 0; s < 24; s++) {
      const a = Lh[s], c = Iu(i, o, a), l = Tu(i, o, a), d = Ch[s];
      i = e[d], o = e[d + 1], e[d] = c, e[d + 1] = l;
    }
    for (let s = 0; s < 50; s += 10) {
      const a = e[s], c = e[s + 1], l = e[s + 2], d = e[s + 3];
      e[s] ^= ~e[s + 2] & e[s + 4], e[s + 1] ^= ~e[s + 3] & e[s + 5], e[s + 2] ^= ~e[s + 4] & e[s + 6], e[s + 3] ^= ~e[s + 5] & e[s + 7], e[s + 4] ^= ~e[s + 6] & e[s + 8], e[s + 5] ^= ~e[s + 7] & e[s + 9], e[s + 6] ^= ~e[s + 8] & a, e[s + 7] ^= ~e[s + 9] & c, e[s + 8] ^= ~a & l, e[s + 9] ^= ~c & d;
    }
    e[0] ^= i1[r], e[1] ^= o1[r];
  }
  Ft(n);
}
let a1 = class Uh {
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
    if (this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.canXOF = i, this.rounds = o, Mt(r, "outputLen"), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = L0(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    au(this.state32), s1(this.state32, this.rounds), au(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    Jr(this), Kt(t);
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
    Jr(this, !1), Kt(t), this.finish();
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
    return Mt(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (gl(t, this), this.finished)
      throw new Error("digest() was already called");
    this.writeInto(t.subarray(0, this.outputLen)), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.outputLen);
    return this.digestInto(t), t;
  }
  destroy() {
    this.destroyed = !0, Ft(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: s } = this;
    return t ||= new Uh(n, r, i, s, o), t.blockLen = n, t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = s, t.canXOF = this.canXOF, t.destroyed = this.destroyed, t;
  }
};
const c1 = (e, t, n, r = {}) => oa(() => new a1(t, e, n), r), ws = /* @__PURE__ */ c1(1, 136, 32), l1 = 1024 * 1024, Dh = Object.getPrototypeOf(Uint8Array.prototype), d1 = Object.getOwnPropertyDescriptor(Dh, Symbol.toStringTag).get, u1 = Object.getOwnPropertyDescriptor(Dh, "byteLength").get, f1 = Uint8Array.prototype.set;
function zh(e) {
  if (!Number.isSafeInteger(e) || e < 0) throw new Error("exact message byte length is invalid");
  if (e > l1) throw new Error("exact message exceeds the 1 MiB decoded limit");
}
function Mh(e) {
  const t = e.startsWith("0x") ? 2 : 0;
  zh(Math.ceil((e.length - t) / 2));
}
function $l(e) {
  if (typeof e == "string")
    return Mh(e), Ge(e.startsWith("0x") ? e.slice(2) : e);
  if (d1.call(e) !== "Uint8Array") throw new TypeError("exact message must be hex or Uint8Array");
  const t = u1.call(e);
  zh(t);
  const n = new Uint8Array(t);
  return f1.call(n, e), n;
}
const Pr = typeof globalThis == "object" && "crypto" in globalThis ? globalThis.crypto : void 0;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function da(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Lc(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function nt(e, ...t) {
  if (!da(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Kh(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  Lc(e.outputLen), Lc(e.blockLen);
}
function ys(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function p1(e, t) {
  nt(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function Gn(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function qr(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Pt(e, t) {
  return e << 32 - t | e >>> t;
}
function ko(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const Fh = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", h1 = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function hr(e) {
  if (nt(e), Fh)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += h1[e[n]];
  return t;
}
const Xt = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function Bu(e) {
  if (e >= Xt._0 && e <= Xt._9)
    return e - Xt._0;
  if (e >= Xt.A && e <= Xt.F)
    return e - (Xt.A - 10);
  if (e >= Xt.a && e <= Xt.f)
    return e - (Xt.a - 10);
}
function Mi(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (Fh)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const s = Bu(e.charCodeAt(o)), a = Bu(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function jh(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function Ol(e) {
  return typeof e == "string" && (e = jh(e)), nt(e), e;
}
function dt(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    nt(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
let Vh = class {
};
function Rl(e) {
  const t = (r) => e().update(Ol(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
function qh(e = 32) {
  if (Pr && typeof Pr.getRandomValues == "function")
    return Pr.getRandomValues(new Uint8Array(e));
  if (Pr && typeof Pr.randomBytes == "function")
    return Uint8Array.from(Pr.randomBytes(e));
  throw new Error("crypto.getRandomValues must be defined");
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Cl = /* @__PURE__ */ BigInt(0), Hc = /* @__PURE__ */ BigInt(1);
function gs(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}"`;
    throw new Error(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function ar(e, t, n = "") {
  const r = da(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(s + "expected Uint8Array" + a + ", got " + c);
  }
  return e;
}
function Eo(e) {
  const t = e.toString(16);
  return t.length & 1 ? "0" + t : t;
}
function Wh(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  return e === "" ? Cl : BigInt("0x" + e);
}
function ua(e) {
  return Wh(hr(e));
}
function Gh(e) {
  return nt(e), Wh(hr(Uint8Array.from(e).reverse()));
}
function Ll(e, t) {
  return Mi(e.toString(16).padStart(t * 2, "0"));
}
function Zh(e, t) {
  return Ll(e, t).reverse();
}
function Xe(e, t, n) {
  let r;
  if (typeof t == "string")
    try {
      r = Mi(t);
    } catch (i) {
      throw new Error(e + " must be hex string or Uint8Array, cause: " + i);
    }
  else if (da(t))
    r = Uint8Array.from(t);
  else
    throw new Error(e + " must be hex string or Uint8Array");
  return r.length, r;
}
const Va = (e) => typeof e == "bigint" && Cl <= e;
function w1(e, t, n) {
  return Va(e) && Va(t) && Va(n) && t <= e && e < n;
}
function y1(e, t, n, r) {
  if (!w1(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function Yh(e) {
  let t;
  for (t = 0; e > Cl; e >>= Hc, t += 1)
    ;
  return t;
}
const ro = (e) => (Hc << BigInt(e)) - Hc;
function g1(e, t, n) {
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
    return dt(...h);
  };
  return (p, h) => {
    c(), d(p);
    let y;
    for (; !(y = h(u())); )
      d();
    return c(), y;
  };
}
function Hl(e, t, n = {}) {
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
function Pu(e) {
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
const Je = BigInt(0), Ze = BigInt(1), cr = /* @__PURE__ */ BigInt(2), Xh = /* @__PURE__ */ BigInt(3), Jh = /* @__PURE__ */ BigInt(4), Qh = /* @__PURE__ */ BigInt(5), m1 = /* @__PURE__ */ BigInt(7), ew = /* @__PURE__ */ BigInt(8), b1 = /* @__PURE__ */ BigInt(9), tw = /* @__PURE__ */ BigInt(16);
function lt(e, t) {
  const n = e % t;
  return n >= Je ? n : t + n;
}
function st(e, t, n) {
  let r = e;
  for (; t-- > Je; )
    r *= r, r %= n;
  return r;
}
function $u(e, t) {
  if (e === Je)
    throw new Error("invert: expected non-zero number");
  if (t <= Je)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = lt(e, t), r = t, i = Je, o = Ze;
  for (; n !== Je; ) {
    const a = r / n, c = r % n, l = i - o * a;
    r = n, n = c, i = o, o = l;
  }
  if (r !== Ze)
    throw new Error("invert: does not exist");
  return lt(i, t);
}
function Nl(e, t, n) {
  if (!e.eql(e.sqr(t), n))
    throw new Error("Cannot find square root");
}
function nw(e, t) {
  const n = (e.ORDER + Ze) / Jh, r = e.pow(t, n);
  return Nl(e, r, t), r;
}
function v1(e, t) {
  const n = (e.ORDER - Qh) / ew, r = e.mul(t, cr), i = e.pow(r, n), o = e.mul(t, i), s = e.mul(e.mul(o, cr), i), a = e.mul(o, e.sub(s, e.ONE));
  return Nl(e, a, t), a;
}
function x1(e) {
  const t = io(e), n = rw(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), s = (e + m1) / tw;
  return (a, c) => {
    let l = a.pow(c, s), d = a.mul(l, r);
    const u = a.mul(l, i), f = a.mul(l, o), p = a.eql(a.sqr(d), c), h = a.eql(a.sqr(u), c);
    l = a.cmov(l, d, p), d = a.cmov(f, u, h);
    const y = a.eql(a.sqr(d), c), w = a.cmov(l, d, y);
    return Nl(a, w, c), w;
  };
}
function rw(e) {
  if (e < Xh)
    throw new Error("sqrt is not defined for small field");
  let t = e - Ze, n = 0;
  for (; t % cr === Je; )
    t /= cr, n++;
  let r = cr;
  const i = io(e);
  for (; Ou(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return nw;
  let o = i.pow(r, t);
  const s = (t + Ze) / cr;
  return function(c, l) {
    if (c.is0(l))
      return l;
    if (Ou(c, l) !== 1)
      throw new Error("Cannot find square root");
    let d = n, u = c.mul(c.ONE, o), f = c.pow(l, t), p = c.pow(l, s);
    for (; !c.eql(f, c.ONE); ) {
      if (c.is0(f))
        return c.ZERO;
      let h = 1, y = c.sqr(f);
      for (; !c.eql(y, c.ONE); )
        if (h++, y = c.sqr(y), h === d)
          throw new Error("Cannot find square root");
      const w = Ze << BigInt(d - h - 1), m = c.pow(u, w);
      d = h, u = c.sqr(m), f = c.mul(f, u), p = c.mul(p, m);
    }
    return p;
  };
}
function k1(e) {
  return e % Jh === Xh ? nw : e % ew === Qh ? v1 : e % tw === b1 ? x1(e) : rw(e);
}
const E1 = [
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
function A1(e) {
  const t = {
    ORDER: "bigint",
    MASK: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = E1.reduce((r, i) => (r[i] = "function", r), t);
  return Hl(e, n), e;
}
function S1(e, t, n) {
  if (n < Je)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === Je)
    return e.ONE;
  if (n === Ze)
    return t;
  let r = e.ONE, i = t;
  for (; n > Je; )
    n & Ze && (r = e.mul(r, i)), i = e.sqr(i), n >>= Ze;
  return r;
}
function iw(e, t, n = !1) {
  const r = new Array(t.length).fill(n ? e.ZERO : void 0), i = t.reduce((s, a, c) => e.is0(a) ? s : (r[c] = s, e.mul(s, a)), e.ONE), o = e.inv(i);
  return t.reduceRight((s, a, c) => e.is0(a) ? s : (r[c] = e.mul(s, r[c]), e.mul(s, a)), o), r;
}
function Ou(e, t) {
  const n = (e.ORDER - Ze) / cr, r = e.pow(t, n), i = e.eql(r, e.ONE), o = e.eql(r, e.ZERO), s = e.eql(r, e.neg(e.ONE));
  if (!i && !o && !s)
    throw new Error("invalid Legendre symbol result");
  return i ? 1 : o ? 0 : -1;
}
function ow(e, t) {
  t !== void 0 && Lc(t);
  const n = t !== void 0 ? t : e.toString(2).length, r = Math.ceil(n / 8);
  return { nBitLength: n, nByteLength: r };
}
function io(e, t, n = !1, r = {}) {
  if (e <= Je)
    throw new Error("invalid field: expected ORDER > 0, got " + e);
  let i, o, s = !1, a;
  if (typeof t == "object" && t != null) {
    if (r.sqrt || n)
      throw new Error("cannot specify opts in two arguments");
    const f = t;
    f.BITS && (i = f.BITS), f.sqrt && (o = f.sqrt), typeof f.isLE == "boolean" && (n = f.isLE), typeof f.modFromBytes == "boolean" && (s = f.modFromBytes), a = f.allowedLengths;
  } else
    typeof t == "number" && (i = t), r.sqrt && (o = r.sqrt);
  const { nBitLength: c, nByteLength: l } = ow(e, i);
  if (l > 2048)
    throw new Error("invalid field: expected ORDER of <= 2048 bytes");
  let d;
  const u = Object.freeze({
    ORDER: e,
    isLE: n,
    BITS: c,
    BYTES: l,
    MASK: ro(c),
    ZERO: Je,
    ONE: Ze,
    allowedLengths: a,
    create: (f) => lt(f, e),
    isValid: (f) => {
      if (typeof f != "bigint")
        throw new Error("invalid field element: expected bigint, got " + typeof f);
      return Je <= f && f < e;
    },
    is0: (f) => f === Je,
    // is valid and invertible
    isValidNot0: (f) => !u.is0(f) && u.isValid(f),
    isOdd: (f) => (f & Ze) === Ze,
    neg: (f) => lt(-f, e),
    eql: (f, p) => f === p,
    sqr: (f) => lt(f * f, e),
    add: (f, p) => lt(f + p, e),
    sub: (f, p) => lt(f - p, e),
    mul: (f, p) => lt(f * p, e),
    pow: (f, p) => S1(u, f, p),
    div: (f, p) => lt(f * $u(p, e), e),
    // Same as above, but doesn't normalize
    sqrN: (f) => f * f,
    addN: (f, p) => f + p,
    subN: (f, p) => f - p,
    mulN: (f, p) => f * p,
    inv: (f) => $u(f, e),
    sqrt: o || ((f) => (d || (d = k1(e)), d(u, f))),
    toBytes: (f) => n ? Zh(f, l) : Ll(f, l),
    fromBytes: (f, p = !0) => {
      if (a) {
        if (!a.includes(f.length) || f.length > l)
          throw new Error("Field.fromBytes: expected " + a + " bytes, got " + f.length);
        const y = new Uint8Array(l);
        y.set(f, n ? 0 : y.length - f.length), f = y;
      }
      if (f.length !== l)
        throw new Error("Field.fromBytes: expected " + l + " bytes, got " + f.length);
      let h = n ? Gh(f) : ua(f);
      if (s && (h = lt(h, e)), !p && !u.isValid(h))
        throw new Error("invalid field element: outside of range 0..ORDER");
      return h;
    },
    // TODO: we don't need it here, move out to separate fn
    invertBatch: (f) => iw(u, f),
    // We can't move this out because Fp6, Fp12 implement it
    // and it's unclear what to return in there.
    cmov: (f, p, h) => h ? p : f
  });
  return Object.freeze(u);
}
function sw(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  const t = e.toString(2).length;
  return Math.ceil(t / 8);
}
function aw(e) {
  const t = sw(e);
  return t + Math.ceil(t / 2);
}
function _1(e, t, n = !1) {
  const r = e.length, i = sw(t), o = aw(t);
  if (r < 16 || r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const s = n ? Gh(e) : ua(e), a = lt(s, t - Ze) + Ze;
  return n ? Zh(a, i) : Ll(a, i);
}
function I1(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, l = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + l, a, r);
}
function T1(e, t, n) {
  return e & t ^ ~e & n;
}
function B1(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Ul = class extends Vh {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = qr(this.buffer);
  }
  update(t) {
    ys(this), t = Ol(t), nt(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = qr(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    ys(this), p1(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, Gn(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    I1(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = qr(t), c = this.outputLen;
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
const Sn = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), ze = /* @__PURE__ */ Uint32Array.from([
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
]), Ao = /* @__PURE__ */ BigInt(2 ** 32 - 1), Ru = /* @__PURE__ */ BigInt(32);
function P1(e, t = !1) {
  return t ? { h: Number(e & Ao), l: Number(e >> Ru & Ao) } : { h: Number(e >> Ru & Ao) | 0, l: Number(e & Ao) | 0 };
}
function $1(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = P1(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const Cu = (e, t, n) => e >>> n, Lu = (e, t, n) => e << 32 - n | t >>> n, $r = (e, t, n) => e >>> n | t << 32 - n, Or = (e, t, n) => e << 32 - n | t >>> n, So = (e, t, n) => e << 64 - n | t >>> n - 32, _o = (e, t, n) => e >>> n - 32 | t << 64 - n;
function Jt(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const O1 = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), R1 = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, C1 = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), L1 = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, H1 = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), N1 = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, U1 = /* @__PURE__ */ Uint32Array.from([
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
]), _n = /* @__PURE__ */ new Uint32Array(64);
let D1 = class extends Ul {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = Sn[0] | 0, this.B = Sn[1] | 0, this.C = Sn[2] | 0, this.D = Sn[3] | 0, this.E = Sn[4] | 0, this.F = Sn[5] | 0, this.G = Sn[6] | 0, this.H = Sn[7] | 0;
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
      _n[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = _n[u - 15], p = _n[u - 2], h = Pt(f, 7) ^ Pt(f, 18) ^ f >>> 3, y = Pt(p, 17) ^ Pt(p, 19) ^ p >>> 10;
      _n[u] = y + _n[u - 7] + h + _n[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = Pt(a, 6) ^ Pt(a, 11) ^ Pt(a, 25), p = d + f + T1(a, c, l) + U1[u] + _n[u] | 0, y = (Pt(r, 2) ^ Pt(r, 13) ^ Pt(r, 22)) + B1(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    Gn(_n);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), Gn(this.buffer);
  }
};
const cw = $1([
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
].map((e) => BigInt(e))), z1 = cw[0], M1 = cw[1], In = /* @__PURE__ */ new Uint32Array(80), Tn = /* @__PURE__ */ new Uint32Array(80);
let K1 = class extends Ul {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = ze[0] | 0, this.Al = ze[1] | 0, this.Bh = ze[2] | 0, this.Bl = ze[3] | 0, this.Ch = ze[4] | 0, this.Cl = ze[5] | 0, this.Dh = ze[6] | 0, this.Dl = ze[7] | 0, this.Eh = ze[8] | 0, this.El = ze[9] | 0, this.Fh = ze[10] | 0, this.Fl = ze[11] | 0, this.Gh = ze[12] | 0, this.Gl = ze[13] | 0, this.Hh = ze[14] | 0, this.Hl = ze[15] | 0;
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
    for (let b = 0; b < 16; b++, n += 4)
      In[b] = t.getUint32(n), Tn[b] = t.getUint32(n += 4);
    for (let b = 16; b < 80; b++) {
      const O = In[b - 15] | 0, B = Tn[b - 15] | 0, C = $r(O, B, 1) ^ $r(O, B, 8) ^ Cu(O, B, 7), H = Or(O, B, 1) ^ Or(O, B, 8) ^ Lu(O, B, 7), L = In[b - 2] | 0, T = Tn[b - 2] | 0, N = $r(L, T, 19) ^ So(L, T, 61) ^ Cu(L, T, 6), D = Or(L, T, 19) ^ _o(L, T, 61) ^ Lu(L, T, 6), k = C1(H, D, Tn[b - 7], Tn[b - 16]), E = L1(k, C, N, In[b - 7], In[b - 16]);
      In[b] = E | 0, Tn[b] = k | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: l, Dl: d, Eh: u, El: f, Fh: p, Fl: h, Gh: y, Gl: w, Hh: m, Hl: g } = this;
    for (let b = 0; b < 80; b++) {
      const O = $r(u, f, 14) ^ $r(u, f, 18) ^ So(u, f, 41), B = Or(u, f, 14) ^ Or(u, f, 18) ^ _o(u, f, 41), C = u & p ^ ~u & y, H = f & h ^ ~f & w, L = H1(g, B, H, M1[b], Tn[b]), T = N1(L, m, O, C, z1[b], In[b]), N = L | 0, D = $r(r, i, 28) ^ So(r, i, 34) ^ So(r, i, 39), k = Or(r, i, 28) ^ _o(r, i, 34) ^ _o(r, i, 39), E = r & o ^ r & a ^ o & a, x = i & s ^ i & c ^ s & c;
      m = y | 0, g = w | 0, y = p | 0, w = h | 0, p = u | 0, h = f | 0, { h: u, l: f } = Jt(l | 0, d | 0, T | 0, N | 0), l = a | 0, d = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const v = O1(N, k, x);
      r = R1(v, T, D, E), i = v | 0;
    }
    ({ h: r, l: i } = Jt(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = Jt(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = Jt(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: l, l: d } = Jt(this.Dh | 0, this.Dl | 0, l | 0, d | 0), { h: u, l: f } = Jt(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: h } = Jt(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: y, l: w } = Jt(this.Gh | 0, this.Gl | 0, y | 0, w | 0), { h: m, l: g } = Jt(this.Hh | 0, this.Hl | 0, m | 0, g | 0), this.set(r, i, o, s, a, c, l, d, u, f, p, h, y, w, m, g);
  }
  roundClean() {
    Gn(In, Tn);
  }
  destroy() {
    Gn(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
};
const Dl = /* @__PURE__ */ Rl(() => new D1()), Hu = /* @__PURE__ */ Rl(() => new K1());
let lw = class extends Vh {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, Kh(t);
    const r = Ol(n);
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
    this.oHash.update(o), Gn(o);
  }
  update(t) {
    return ys(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    ys(this), nt(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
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
const ms = (e, t, n) => new lw(e, t).update(n).digest();
ms.create = (e, t) => new lw(e, t);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ti = BigInt(0), lr = BigInt(1);
function bs(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function qa(e, t) {
  const n = iw(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function dw(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function Wa(e, t) {
  dw(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = ro(e), s = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: s };
}
function Nu(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: s } = n;
  let a = Number(e & i), c = e >> s;
  a > r && (a -= o, c += lr);
  const l = t * r, d = l + Math.abs(a) - 1, u = a === 0, f = a < 0, p = t % 2 !== 0;
  return { nextN: c, offset: d, isZero: u, isNeg: f, isNegF: p, offsetF: l };
}
function F1(e, t) {
  if (!Array.isArray(e))
    throw new Error("array expected");
  e.forEach((n, r) => {
    if (!(n instanceof t))
      throw new Error("invalid point at index " + r);
  });
}
function j1(e, t) {
  if (!Array.isArray(e))
    throw new Error("array of scalars expected");
  e.forEach((n, r) => {
    if (!t.isValid(n))
      throw new Error("invalid scalar at index " + r);
  });
}
const Ga = /* @__PURE__ */ new WeakMap(), uw = /* @__PURE__ */ new WeakMap();
function Za(e) {
  return uw.get(e) || 1;
}
function Uu(e) {
  if (e !== ti)
    throw new Error("invalid wNAF");
}
class V1 {
  // Parametrized with a given Point class (not individual point)
  constructor(t, n) {
    this.BASE = t.BASE, this.ZERO = t.ZERO, this.Fn = t.Fn, this.bits = n;
  }
  // non-const time multiplication ladder
  _unsafeLadder(t, n, r = this.ZERO) {
    let i = t;
    for (; n > ti; )
      n & lr && (r = r.add(i)), i = i.double(), n >>= lr;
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
    const { windows: r, windowSize: i } = Wa(n, this.bits), o = [];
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
    const s = Wa(t, this.bits);
    for (let a = 0; a < s.windows; a++) {
      const { nextN: c, offset: l, isZero: d, isNeg: u, isNegF: f, offsetF: p } = Nu(r, a, s);
      r = c, d ? o = o.add(bs(f, n[p])) : i = i.add(bs(u, n[l]));
    }
    return Uu(r), { p: i, f: o };
  }
  /**
   * Implements ec unsafe (non const-time) multiplication using precomputed tables and w-ary non-adjacent form.
   * @param acc accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = Wa(t, this.bits);
    for (let s = 0; s < o.windows && r !== ti; s++) {
      const { nextN: a, offset: c, isZero: l, isNeg: d } = Nu(r, s, o);
      if (r = a, !l) {
        const u = n[c];
        i = i.add(d ? u.negate() : u);
      }
    }
    return Uu(r), i;
  }
  getPrecomputes(t, n, r) {
    let i = Ga.get(n);
    return i || (i = this.precomputeWindow(n, t), t !== 1 && (typeof r == "function" && (i = r(i)), Ga.set(n, i))), i;
  }
  cached(t, n, r) {
    const i = Za(t);
    return this.wNAF(i, this.getPrecomputes(i, t, r), n);
  }
  unsafe(t, n, r, i) {
    const o = Za(t);
    return o === 1 ? this._unsafeLadder(t, n, i) : this.wNAFUnsafe(o, this.getPrecomputes(o, t, r), n, i);
  }
  // We calculate precomputes for elliptic curve point multiplication
  // using windowed method. This specifies window size and
  // stores precomputed values. Usually only base point would be precomputed.
  createCache(t, n) {
    dw(n, this.bits), uw.set(t, n), Ga.delete(t);
  }
  hasCache(t) {
    return Za(t) !== 1;
  }
}
function q1(e, t, n, r) {
  let i = t, o = e.ZERO, s = e.ZERO;
  for (; n > ti || r > ti; )
    n & lr && (o = o.add(i)), r & lr && (s = s.add(i)), i = i.double(), n >>= lr, r >>= lr;
  return { p1: o, p2: s };
}
function W1(e, t, n, r) {
  F1(n, e), j1(r, t);
  const i = n.length, o = r.length;
  if (i !== o)
    throw new Error("arrays of points and scalars must have equal length");
  const s = e.ZERO, a = Yh(BigInt(i));
  let c = 1;
  a > 12 ? c = a - 3 : a > 4 ? c = a - 2 : a > 0 && (c = 2);
  const l = ro(c), d = new Array(Number(l) + 1).fill(s), u = Math.floor((t.BITS - 1) / c) * c;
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
function Du(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return A1(t), t;
  } else
    return io(e, { isLE: n });
}
function G1(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const l = t[c];
    if (!(typeof l == "bigint" && l > ti))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = Du(t.p, n.Fp, r), o = Du(t.n, n.Fn, r), a = ["Gx", "Gy", "a", "b"];
  for (const c of a)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const zu = (e, t) => (e + (e >= 0 ? t : -t) / fw) / t;
function Z1(e, t, n) {
  const [[r, i], [o, s]] = t, a = zu(s * e, n), c = zu(-i * e, n);
  let l = e - a * r - c * o, d = -a * i - c * s;
  const u = l < sn, f = d < sn;
  u && (l = -l), f && (d = -d);
  const p = ro(Math.ceil(Yh(n) / 2)) + Wr;
  if (l < sn || l >= p || d < sn || d >= p)
    throw new Error("splitScalar (endomorphism): failed, k=" + e);
  return { k1neg: u, k1: l, k2neg: f, k2: d };
}
function Nc(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function Ya(e, t) {
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return gs(n.lowS, "lowS"), gs(n.prehash, "prehash"), n.format !== void 0 && Nc(n.format), n;
}
class Y1 extends Error {
  constructor(t = "") {
    super(t);
  }
}
const rn = {
  // asn.1 DER encoding utils
  Err: Y1,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = rn;
      if (e < 0 || e > 256)
        throw new n("tlv.encode: wrong tag");
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = Eo(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? Eo(i.length / 2 | 128) : "";
      return Eo(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = rn;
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
      const { Err: t } = rn;
      if (e < sn)
        throw new t("integer: negative integers are not allowed");
      let n = Eo(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = rn;
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return ua(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = rn, i = Xe("signature", e), { v: o, l: s } = r.decode(48, i);
    if (s.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: a, l: c } = r.decode(2, o), { v: l, l: d } = r.decode(2, c);
    if (d.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(a), s: n.decode(l) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = rn, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
}, sn = BigInt(0), Wr = BigInt(1), fw = BigInt(2), Io = BigInt(3), X1 = BigInt(4);
function zr(e, t) {
  const { BYTES: n } = e;
  let r;
  if (typeof t == "bigint")
    r = t;
  else {
    let i = Xe("private key", t);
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
function J1(e, t = {}) {
  const n = G1("weierstrass", e, t), { Fp: r, Fn: i } = n;
  let o = n.CURVE;
  const { h: s, n: a } = o;
  Hl(t, {}, {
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
  const l = hw(r, i);
  function d() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function u(k, E, x) {
    const { x: v, y: _ } = E.toAffine(), P = r.toBytes(v);
    if (gs(x, "isCompressed"), x) {
      d();
      const S = !r.isOdd(_);
      return dt(pw(S), P);
    } else
      return dt(Uint8Array.of(4), P, r.toBytes(_));
  }
  function f(k) {
    ar(k, void 0, "Point");
    const { publicKey: E, publicKeyUncompressed: x } = l, v = k.length, _ = k[0], P = k.subarray(1);
    if (v === E && (_ === 2 || _ === 3)) {
      const S = r.fromBytes(P);
      if (!r.isValid(S))
        throw new Error("bad point: is not on curve, wrong x");
      const I = y(S);
      let $;
      try {
        $ = r.sqrt(I);
      } catch (F) {
        const z = F instanceof Error ? ": " + F.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + z);
      }
      d();
      const R = r.isOdd($);
      return (_ & 1) === 1 !== R && ($ = r.neg($)), { x: S, y: $ };
    } else if (v === x && _ === 4) {
      const S = r.BYTES, I = r.fromBytes(P.subarray(0, S)), $ = r.fromBytes(P.subarray(S, S * 2));
      if (!w(I, $))
        throw new Error("bad point: is not on curve");
      return { x: I, y: $ };
    } else
      throw new Error(`bad point: got length ${v}, expected compressed=${E} or uncompressed=${x}`);
  }
  const p = t.toBytes || u, h = t.fromBytes || f;
  function y(k) {
    const E = r.sqr(k), x = r.mul(E, k);
    return r.add(r.add(x, r.mul(k, o.a)), o.b);
  }
  function w(k, E) {
    const x = r.sqr(E), v = y(k);
    return r.eql(x, v);
  }
  if (!w(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const m = r.mul(r.pow(o.a, Io), X1), g = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(m, g)))
    throw new Error("bad curve params: a or b");
  function b(k, E, x = !1) {
    if (!r.isValid(E) || x && r.is0(E))
      throw new Error(`bad point coordinate ${k}`);
    return E;
  }
  function O(k) {
    if (!(k instanceof T))
      throw new Error("ProjectivePoint expected");
  }
  function B(k) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return Z1(k, c.basises, i.ORDER);
  }
  const C = Pu((k, E) => {
    const { X: x, Y: v, Z: _ } = k;
    if (r.eql(_, r.ONE))
      return { x, y: v };
    const P = k.is0();
    E == null && (E = P ? r.ONE : r.inv(_));
    const S = r.mul(x, E), I = r.mul(v, E), $ = r.mul(_, E);
    if (P)
      return { x: r.ZERO, y: r.ZERO };
    if (!r.eql($, r.ONE))
      throw new Error("invZ was invalid");
    return { x: S, y: I };
  }), H = Pu((k) => {
    if (k.is0()) {
      if (t.allowInfinityPoint && !r.is0(k.Y))
        return;
      throw new Error("bad point: ZERO");
    }
    const { x: E, y: x } = k.toAffine();
    if (!r.isValid(E) || !r.isValid(x))
      throw new Error("bad point: x or y not field elements");
    if (!w(E, x))
      throw new Error("bad point: equation left != right");
    if (!k.isTorsionFree())
      throw new Error("bad point: not in prime-order subgroup");
    return !0;
  });
  function L(k, E, x, v, _) {
    return x = new T(r.mul(x.X, k), x.Y, x.Z), E = bs(v, E), x = bs(_, x), E.add(x);
  }
  class T {
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    constructor(E, x, v) {
      this.X = b("x", E), this.Y = b("y", x, !0), this.Z = b("z", v), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(E) {
      const { x, y: v } = E || {};
      if (!E || !r.isValid(x) || !r.isValid(v))
        throw new Error("invalid affine point");
      if (E instanceof T)
        throw new Error("projective point not allowed");
      return r.is0(x) && r.is0(v) ? T.ZERO : new T(x, v, r.ONE);
    }
    static fromBytes(E) {
      const x = T.fromAffine(h(ar(E, void 0, "point")));
      return x.assertValidity(), x;
    }
    static fromHex(E) {
      return T.fromBytes(Xe("pointHex", E));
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
      return D.createCache(this, E), x || this.multiply(Io), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      H(this);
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
      const { X: x, Y: v, Z: _ } = this, { X: P, Y: S, Z: I } = E, $ = r.eql(r.mul(x, I), r.mul(P, _)), R = r.eql(r.mul(v, I), r.mul(S, _));
      return $ && R;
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
      const { a: E, b: x } = o, v = r.mul(x, Io), { X: _, Y: P, Z: S } = this;
      let I = r.ZERO, $ = r.ZERO, R = r.ZERO, U = r.mul(_, _), F = r.mul(P, P), z = r.mul(S, S), K = r.mul(_, P);
      return K = r.add(K, K), R = r.mul(_, S), R = r.add(R, R), I = r.mul(E, R), $ = r.mul(v, z), $ = r.add(I, $), I = r.sub(F, $), $ = r.add(F, $), $ = r.mul(I, $), I = r.mul(K, I), R = r.mul(v, R), z = r.mul(E, z), K = r.sub(U, z), K = r.mul(E, K), K = r.add(K, R), R = r.add(U, U), U = r.add(R, U), U = r.add(U, z), U = r.mul(U, K), $ = r.add($, U), z = r.mul(P, S), z = r.add(z, z), U = r.mul(z, K), I = r.sub(I, U), R = r.mul(z, F), R = r.add(R, R), R = r.add(R, R), new T(I, $, R);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(E) {
      O(E);
      const { X: x, Y: v, Z: _ } = this, { X: P, Y: S, Z: I } = E;
      let $ = r.ZERO, R = r.ZERO, U = r.ZERO;
      const F = o.a, z = r.mul(o.b, Io);
      let K = r.mul(x, P), j = r.mul(v, S), q = r.mul(_, I), M = r.add(x, v), W = r.add(P, S);
      M = r.mul(M, W), W = r.add(K, j), M = r.sub(M, W), W = r.add(x, _);
      let G = r.add(P, I);
      return W = r.mul(W, G), G = r.add(K, q), W = r.sub(W, G), G = r.add(v, _), $ = r.add(S, I), G = r.mul(G, $), $ = r.add(j, q), G = r.sub(G, $), U = r.mul(F, W), $ = r.mul(z, q), U = r.add($, U), $ = r.sub(j, U), U = r.add(j, U), R = r.mul($, U), j = r.add(K, K), j = r.add(j, K), q = r.mul(F, q), W = r.mul(z, W), j = r.add(j, q), q = r.sub(K, q), q = r.mul(F, q), W = r.add(W, q), K = r.mul(j, W), R = r.add(R, K), K = r.mul(G, W), $ = r.mul(M, $), $ = r.sub($, K), K = r.mul(M, j), U = r.mul(G, U), U = r.add(U, K), new T($, R, U);
    }
    subtract(E) {
      return this.add(E.negate());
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
    multiply(E) {
      const { endo: x } = t;
      if (!i.isValidNot0(E))
        throw new Error("invalid scalar: out of range");
      let v, _;
      const P = (S) => D.cached(this, S, (I) => qa(T, I));
      if (x) {
        const { k1neg: S, k1: I, k2neg: $, k2: R } = B(E), { p: U, f: F } = P(I), { p: z, f: K } = P(R);
        _ = F.add(K), v = L(x.beta, U, z, S, $);
      } else {
        const { p: S, f: I } = P(E);
        v = S, _ = I;
      }
      return qa(T, [v, _])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(E) {
      const { endo: x } = t, v = this;
      if (!i.isValid(E))
        throw new Error("invalid scalar: out of range");
      if (E === sn || v.is0())
        return T.ZERO;
      if (E === Wr)
        return v;
      if (D.hasCache(this))
        return this.multiply(E);
      if (x) {
        const { k1neg: _, k1: P, k2neg: S, k2: I } = B(E), { p1: $, p2: R } = q1(T, v, P, I);
        return L(x.beta, $, R, _, S);
      } else
        return D.unsafe(v, E);
    }
    multiplyAndAddUnsafe(E, x, v) {
      const _ = this.multiplyUnsafe(x).add(E.multiplyUnsafe(v));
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
      return s === Wr ? !0 : E ? E(T, this) : D.unsafe(this, a).is0();
    }
    clearCofactor() {
      const { clearCofactor: E } = t;
      return s === Wr ? this : E ? E(T, this) : this.multiplyUnsafe(s);
    }
    isSmallOrder() {
      return this.multiplyUnsafe(s).is0();
    }
    toBytes(E = !0) {
      return gs(E, "isCompressed"), this.assertValidity(), p(T, this, E);
    }
    toHex(E = !0) {
      return hr(this.toBytes(E));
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
      return qa(T, E);
    }
    static msm(E, x) {
      return W1(T, i, E, x);
    }
    static fromPrivateKey(E) {
      return T.BASE.multiply(zr(i, E));
    }
  }
  T.BASE = new T(o.Gx, o.Gy, r.ONE), T.ZERO = new T(r.ZERO, r.ONE, r.ZERO), T.Fp = r, T.Fn = i;
  const N = i.BITS, D = new V1(T, t.endo ? Math.ceil(N / 2) : N);
  return T.BASE.precompute(8), T;
}
function pw(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function hw(e, t) {
  return {
    secretKey: t.BYTES,
    publicKey: 1 + e.BYTES,
    publicKeyUncompressed: 1 + 2 * e.BYTES,
    publicKeyHasPrefix: !0,
    signature: 2 * t.BYTES
  };
}
function Q1(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes || qh, i = Object.assign(hw(e.Fp, n), { seed: aw(n.ORDER) });
  function o(p) {
    try {
      return !!zr(n, p);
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
    return _1(ar(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, h = !0) {
    return e.BASE.multiply(zr(n, p)).toBytes(h);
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
    const m = Xe("key", p).length;
    return m === y || m === w;
  }
  function u(p, h, y = !0) {
    if (d(p) === !0)
      throw new Error("first arg must be private key");
    if (d(h) === !1)
      throw new Error("second arg must be public key");
    const w = zr(n, p);
    return e.fromHex(h).multiply(w).toBytes(y);
  }
  return Object.freeze({ getPublicKey: c, getSharedSecret: u, keygen: l, Point: e, utils: {
    isValidSecretKey: o,
    isValidPublicKey: s,
    randomSecretKey: a,
    // TODO: remove
    isValidPrivateKey: o,
    randomPrivateKey: a,
    normPrivateKeyToScalar: (p) => zr(n, p),
    precompute(p = 8, h = e.BASE) {
      return h.precompute(p, !1);
    }
  }, lengths: i });
}
function ex(e, t, n = {}) {
  Kh(t), Hl(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  });
  const r = n.randomBytes || qh, i = n.hmac || ((x, ...v) => ms(t, x, dt(...v))), { Fp: o, Fn: s } = e, { ORDER: a, BITS: c } = s, { keygen: l, getPublicKey: d, getSharedSecret: u, utils: f, lengths: p } = Q1(e, n), h = {
    prehash: !1,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !1,
    format: void 0,
    //'compact' as ECDSASigFormat,
    extraEntropy: !1
  }, y = "compact";
  function w(x) {
    const v = a >> Wr;
    return x > v;
  }
  function m(x, v) {
    if (!s.isValidNot0(v))
      throw new Error(`invalid signature ${x}: out of range 1..Point.Fn.ORDER`);
    return v;
  }
  function g(x, v) {
    Nc(v);
    const _ = p.signature, P = v === "compact" ? _ : v === "recovered" ? _ + 1 : void 0;
    return ar(x, P, `${v} signature`);
  }
  class b {
    constructor(v, _, P) {
      this.r = m("r", v), this.s = m("s", _), P != null && (this.recovery = P), Object.freeze(this);
    }
    static fromBytes(v, _ = y) {
      g(v, _);
      let P;
      if (_ === "der") {
        const { r: R, s: U } = rn.toSig(ar(v));
        return new b(R, U);
      }
      _ === "recovered" && (P = v[0], _ = "compact", v = v.subarray(1));
      const S = s.BYTES, I = v.subarray(0, S), $ = v.subarray(S, S * 2);
      return new b(s.fromBytes(I), s.fromBytes($), P);
    }
    static fromHex(v, _) {
      return this.fromBytes(Mi(v), _);
    }
    addRecoveryBit(v) {
      return new b(this.r, this.s, v);
    }
    recoverPublicKey(v) {
      const _ = o.ORDER, { r: P, s: S, recovery: I } = this;
      if (I == null || ![0, 1, 2, 3].includes(I))
        throw new Error("recovery id invalid");
      if (a * fw < _ && I > 1)
        throw new Error("recovery id is ambiguous for h>1 curve");
      const R = I === 2 || I === 3 ? P + a : P;
      if (!o.isValid(R))
        throw new Error("recovery id 2 or 3 invalid");
      const U = o.toBytes(R), F = e.fromBytes(dt(pw((I & 1) === 0), U)), z = s.inv(R), K = B(Xe("msgHash", v)), j = s.create(-K * z), q = s.create(S * z), M = e.BASE.multiplyUnsafe(j).add(F.multiplyUnsafe(q));
      if (M.is0())
        throw new Error("point at infinify");
      return M.assertValidity(), M;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return w(this.s);
    }
    toBytes(v = y) {
      if (Nc(v), v === "der")
        return Mi(rn.hexFromSig(this));
      const _ = s.toBytes(this.r), P = s.toBytes(this.s);
      if (v === "recovered") {
        if (this.recovery == null)
          throw new Error("recovery bit must be present");
        return dt(Uint8Array.of(this.recovery), _, P);
      }
      return dt(_, P);
    }
    toHex(v) {
      return hr(this.toBytes(v));
    }
    // TODO: remove
    assertValidity() {
    }
    static fromCompact(v) {
      return b.fromBytes(Xe("sig", v), "compact");
    }
    static fromDER(v) {
      return b.fromBytes(Xe("sig", v), "der");
    }
    normalizeS() {
      return this.hasHighS() ? new b(this.r, s.neg(this.s), this.recovery) : this;
    }
    toDERRawBytes() {
      return this.toBytes("der");
    }
    toDERHex() {
      return hr(this.toBytes("der"));
    }
    toCompactRawBytes() {
      return this.toBytes("compact");
    }
    toCompactHex() {
      return hr(this.toBytes("compact"));
    }
  }
  const O = n.bits2int || function(v) {
    if (v.length > 8192)
      throw new Error("input is too large");
    const _ = ua(v), P = v.length * 8 - c;
    return P > 0 ? _ >> BigInt(P) : _;
  }, B = n.bits2int_modN || function(v) {
    return s.create(O(v));
  }, C = ro(c);
  function H(x) {
    return y1("num < 2^" + c, x, sn, C), s.toBytes(x);
  }
  function L(x, v) {
    return ar(x, void 0, "message"), v ? ar(t(x), void 0, "prehashed message") : x;
  }
  function T(x, v, _) {
    if (["recovered", "canonical"].some((j) => j in _))
      throw new Error("sign() legacy options not supported");
    const { lowS: P, prehash: S, extraEntropy: I } = Ya(_, h);
    x = L(x, S);
    const $ = B(x), R = zr(s, v), U = [H(R), H($)];
    if (I != null && I !== !1) {
      const j = I === !0 ? r(p.secretKey) : I;
      U.push(Xe("extraEntropy", j));
    }
    const F = dt(...U), z = $;
    function K(j) {
      const q = O(j);
      if (!s.isValidNot0(q))
        return;
      const M = s.inv(q), W = e.BASE.multiply(q).toAffine(), G = s.create(W.x);
      if (G === sn)
        return;
      const re = s.create(M * s.create(z + G * R));
      if (re === sn)
        return;
      let ne = (W.x === G ? 0 : 2) | Number(W.y & Wr), xe = re;
      return P && w(re) && (xe = s.neg(re), ne ^= 1), new b(G, xe, ne);
    }
    return { seed: F, k2sig: K };
  }
  function N(x, v, _ = {}) {
    x = Xe("message", x);
    const { seed: P, k2sig: S } = T(x, v, _);
    return g1(t.outputLen, s.BYTES, i)(P, S);
  }
  function D(x) {
    let v;
    const _ = typeof x == "string" || da(x), P = !_ && x !== null && typeof x == "object" && typeof x.r == "bigint" && typeof x.s == "bigint";
    if (!_ && !P)
      throw new Error("invalid signature, expected Uint8Array, hex string or Signature instance");
    if (P)
      v = new b(x.r, x.s);
    else if (_) {
      try {
        v = b.fromBytes(Xe("sig", x), "der");
      } catch (S) {
        if (!(S instanceof rn.Err))
          throw S;
      }
      if (!v)
        try {
          v = b.fromBytes(Xe("sig", x), "compact");
        } catch {
          return !1;
        }
    }
    return v || !1;
  }
  function k(x, v, _, P = {}) {
    const { lowS: S, prehash: I, format: $ } = Ya(P, h);
    if (_ = Xe("publicKey", _), v = L(Xe("message", v), I), "strict" in P)
      throw new Error("options.strict was renamed to lowS");
    const R = $ === void 0 ? D(x) : b.fromBytes(Xe("sig", x), $);
    if (R === !1)
      return !1;
    try {
      const U = e.fromBytes(_);
      if (S && R.hasHighS())
        return !1;
      const { r: F, s: z } = R, K = B(v), j = s.inv(z), q = s.create(K * j), M = s.create(F * j), W = e.BASE.multiplyUnsafe(q).add(U.multiplyUnsafe(M));
      return W.is0() ? !1 : s.create(W.x) === F;
    } catch {
      return !1;
    }
  }
  function E(x, v, _ = {}) {
    const { prehash: P } = Ya(_, h);
    return v = L(v, P), b.fromBytes(x, "recovered").recoverPublicKey(v).toBytes();
  }
  return Object.freeze({
    keygen: l,
    getPublicKey: d,
    getSharedSecret: u,
    utils: f,
    lengths: p,
    Point: e,
    sign: N,
    verify: k,
    recoverPublicKey: E,
    Signature: b,
    hash: t
  });
}
function tx(e) {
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
  const i = io(t.n, {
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
function nx(e) {
  const { CURVE: t, curveOpts: n } = tx(e), r = {
    hmac: e.hmac,
    randomBytes: e.randomBytes,
    lowS: e.lowS,
    bits2int: e.bits2int,
    bits2int_modN: e.bits2int_modN
  };
  return { CURVE: t, curveOpts: n, hash: e.hash, ecdsaOpts: r };
}
function rx(e, t) {
  const n = t.Point;
  return Object.assign({}, t, {
    ProjectivePoint: n,
    CURVE: Object.assign({}, e, ow(n.Fn.ORDER, n.Fn.BITS))
  });
}
function ix(e) {
  const { CURVE: t, curveOpts: n, hash: r, ecdsaOpts: i } = nx(e), o = J1(t, n), s = ex(o, r, i);
  return rx(e, s);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function ox(e, t) {
  const n = (r) => ix({ ...e, hash: r });
  return { ...n(t), create: n };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const zl = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, sx = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, Mu = /* @__PURE__ */ BigInt(2);
function ax(e) {
  const t = zl.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), s = BigInt(23), a = BigInt(44), c = BigInt(88), l = e * e * e % t, d = l * l * e % t, u = st(d, n, t) * d % t, f = st(u, n, t) * d % t, p = st(f, Mu, t) * l % t, h = st(p, i, t) * p % t, y = st(h, o, t) * h % t, w = st(y, a, t) * y % t, m = st(w, c, t) * w % t, g = st(m, a, t) * y % t, b = st(g, n, t) * d % t, O = st(b, s, t) * h % t, B = st(O, r, t) * l % t, C = st(B, Mu, t);
  if (!Uc.eql(Uc.sqr(C), e))
    throw new Error("Cannot find square root");
  return C;
}
const Uc = io(zl.p, { sqrt: ax }), tn = ox({ ...zl, Fp: Uc, lowS: !0, endo: sx }, Dl), cx = /* @__PURE__ */ Uint8Array.from([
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
]), ww = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), lx = ww.map((e) => (9 * e + 5) % 16), yw = /* @__PURE__ */ (() => {
  const n = [[ww], [lx]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => cx[o]));
  return n;
})(), gw = yw[0], mw = yw[1], bw = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), dx = /* @__PURE__ */ gw.map((e, t) => e.map((n) => bw[t][n])), ux = /* @__PURE__ */ mw.map((e, t) => e.map((n) => bw[t][n])), fx = /* @__PURE__ */ Uint32Array.from([
  0,
  1518500249,
  1859775393,
  2400959708,
  2840853838
]), px = /* @__PURE__ */ Uint32Array.from([
  1352829926,
  1548603684,
  1836072691,
  2053994217,
  0
]);
function Ku(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const To = /* @__PURE__ */ new Uint32Array(16);
class hx extends Ul {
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
      To[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, s = o, a = this.h2 | 0, c = a, l = this.h3 | 0, d = l, u = this.h4 | 0, f = u;
    for (let p = 0; p < 5; p++) {
      const h = 4 - p, y = fx[p], w = px[p], m = gw[p], g = mw[p], b = dx[p], O = ux[p];
      for (let B = 0; B < 16; B++) {
        const C = ko(r + Ku(p, o, a, l) + To[m[B]] + y, b[B]) + u | 0;
        r = u, u = l, l = ko(a, 10) | 0, a = o, o = C;
      }
      for (let B = 0; B < 16; B++) {
        const C = ko(i + Ku(h, s, c, d) + To[g[B]] + w, O[B]) + f | 0;
        i = f, f = d, d = ko(c, 10) | 0, c = s, s = C;
      }
    }
    this.set(this.h1 + a + d | 0, this.h2 + l + f | 0, this.h3 + u + i | 0, this.h4 + r + s | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    Gn(To);
  }
  destroy() {
    this.destroyed = !0, Gn(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const wx = /* @__PURE__ */ Rl(() => new hx());
/*! scure-base - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function Ki(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function vw(e, t) {
  return Array.isArray(t) ? t.length === 0 ? !0 : e ? t.every((n) => typeof n == "string") : t.every((n) => Number.isSafeInteger(n)) : !1;
}
function xw(e) {
  if (typeof e != "function")
    throw new Error("function expected");
  return !0;
}
function ni(e, t) {
  if (typeof t != "string")
    throw new Error(`${e}: string expected`);
  return !0;
}
function ui(e) {
  if (!Number.isSafeInteger(e))
    throw new Error(`invalid integer: ${e}`);
}
function vs(e) {
  if (!Array.isArray(e))
    throw new Error("array expected");
}
function xs(e, t) {
  if (!vw(!0, t))
    throw new Error(`${e}: array of strings expected`);
}
function Ml(e, t) {
  if (!vw(!1, t))
    throw new Error(`${e}: array of numbers expected`);
}
// @__NO_SIDE_EFFECTS__
function fa(...e) {
  const t = (o) => o, n = (o, s) => (a) => o(s(a)), r = e.map((o) => o.encode).reduceRight(n, t), i = e.map((o) => o.decode).reduce(n, t);
  return { encode: r, decode: i };
}
// @__NO_SIDE_EFFECTS__
function Kl(e) {
  const t = typeof e == "string" ? e.split("") : e, n = t.length;
  xs("alphabet", t);
  const r = new Map(t.map((i, o) => [i, o]));
  return {
    encode: (i) => (vs(i), i.map((o) => {
      if (!Number.isSafeInteger(o) || o < 0 || o >= n)
        throw new Error(`alphabet.encode: digit index outside alphabet "${o}". Allowed: ${e}`);
      return t[o];
    })),
    decode: (i) => (vs(i), i.map((o) => {
      ni("alphabet.decode", o);
      const s = r.get(o);
      if (s === void 0)
        throw new Error(`Unknown letter: "${o}". Allowed: ${e}`);
      return s;
    }))
  };
}
// @__NO_SIDE_EFFECTS__
function Fl(e = "") {
  return ni("join", e), {
    encode: (t) => (xs("join.decode", t), t.join(e)),
    decode: (t) => (ni("join.decode", t), t.split(e))
  };
}
// @__NO_SIDE_EFFECTS__
function yx(e, t = "=") {
  return ui(e), ni("padding", t), {
    encode(n) {
      for (xs("padding.encode", n); n.length * e % 8; )
        n.push(t);
      return n;
    },
    decode(n) {
      xs("padding.decode", n);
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
function Dc(e, t, n) {
  if (t < 2)
    throw new Error(`convertRadix: invalid from=${t}, base cannot be less than 2`);
  if (n < 2)
    throw new Error(`convertRadix: invalid to=${n}, base cannot be less than 2`);
  if (vs(e), !e.length)
    return [];
  let r = 0;
  const i = [], o = Array.from(e, (a) => {
    if (ui(a), a < 0 || a >= t)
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
const kw = (e, t) => t === 0 ? e : kw(t, e % t), ks = /* @__NO_SIDE_EFFECTS__ */ (e, t) => e + (t - kw(e, t)), Qo = /* @__PURE__ */ (() => {
  let e = [];
  for (let t = 0; t < 40; t++)
    e.push(2 ** t);
  return e;
})();
function Es(e, t, n, r) {
  if (vs(e), t <= 0 || t > 32)
    throw new Error(`convertRadix2: wrong from=${t}`);
  if (n <= 0 || n > 32)
    throw new Error(`convertRadix2: wrong to=${n}`);
  if (/* @__PURE__ */ ks(t, n) > 32)
    throw new Error(`convertRadix2: carry overflow from=${t} to=${n} carryBits=${/* @__PURE__ */ ks(t, n)}`);
  let i = 0, o = 0;
  const s = Qo[t], a = Qo[n] - 1, c = [];
  for (const l of e) {
    if (ui(l), l >= s)
      throw new Error(`convertRadix2: invalid data word=${l} from=${t}`);
    if (i = i << t | l, o + t > 32)
      throw new Error(`convertRadix2: carry overflow pos=${o} from=${t}`);
    for (o += t; o >= n; o -= n)
      c.push((i >> o - n & a) >>> 0);
    const d = Qo[o];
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
function Ew(e) {
  ui(e);
  const t = 2 ** 8;
  return {
    encode: (n) => {
      if (!Ki(n))
        throw new Error("radix.encode input should be Uint8Array");
      return Dc(Array.from(n), t, e);
    },
    decode: (n) => (Ml("radix.decode", n), Uint8Array.from(Dc(n, e, t)))
  };
}
// @__NO_SIDE_EFFECTS__
function Aw(e, t = !1) {
  if (ui(e), e <= 0 || e > 32)
    throw new Error("radix2: bits should be in (0..32]");
  if (/* @__PURE__ */ ks(8, e) > 32 || /* @__PURE__ */ ks(e, 8) > 32)
    throw new Error("radix2: carry overflow");
  return {
    encode: (n) => {
      if (!Ki(n))
        throw new Error("radix2.encode input should be Uint8Array");
      return Es(Array.from(n), 8, e, !t);
    },
    decode: (n) => (Ml("radix2.decode", n), Uint8Array.from(Es(n, e, 8, t)))
  };
}
function Fu(e) {
  return xw(e), function(...t) {
    try {
      return e.apply(null, t);
    } catch {
    }
  };
}
function Sw(e, t) {
  return ui(e), xw(t), {
    encode(n) {
      if (!Ki(n))
        throw new Error("checksum.encode: input should be Uint8Array");
      const r = t(n).slice(0, e), i = new Uint8Array(n.length + e);
      return i.set(n), i.set(r, n.length), i;
    },
    decode(n) {
      if (!Ki(n))
        throw new Error("checksum.decode: input should be Uint8Array");
      const r = n.slice(0, -e), i = n.slice(-e), o = t(r).slice(0, e);
      for (let s = 0; s < e; s++)
        if (o[s] !== i[s])
          throw new Error("Invalid checksum");
      return r;
    }
  };
}
const Bo = {
  alphabet: Kl,
  chain: fa,
  checksum: Sw,
  convertRadix: Dc,
  convertRadix2: Es,
  radix: Ew,
  radix2: Aw,
  join: Fl,
  padding: yx
}, gx = /* @__NO_SIDE_EFFECTS__ */ (e) => /* @__PURE__ */ fa(/* @__PURE__ */ Ew(58), /* @__PURE__ */ Kl(e), /* @__PURE__ */ Fl("")), _w = /* @__PURE__ */ gx("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"), Iw = (e) => /* @__PURE__ */ fa(Sw(4, (t) => e(e(t))), _w), mx = Iw, zc = /* @__PURE__ */ fa(/* @__PURE__ */ Kl("qpzry9x8gf2tvdw0s3jn54khce6mua7l"), /* @__PURE__ */ Fl("")), ju = [996825010, 642813549, 513874426, 1027748829, 705979059];
function xi(e) {
  const t = e >> 25;
  let n = (e & 33554431) << 5;
  for (let r = 0; r < ju.length; r++)
    (t >> r & 1) === 1 && (n ^= ju[r]);
  return n;
}
function Vu(e, t, n = 1) {
  const r = e.length;
  let i = 1;
  for (let o = 0; o < r; o++) {
    const s = e.charCodeAt(o);
    if (s < 33 || s > 126)
      throw new Error(`Invalid prefix (${e})`);
    i = xi(i) ^ s >> 5;
  }
  i = xi(i);
  for (let o = 0; o < r; o++)
    i = xi(i) ^ e.charCodeAt(o) & 31;
  for (let o of t)
    i = xi(i) ^ o;
  for (let o = 0; o < 6; o++)
    i = xi(i);
  return i ^= n, zc.encode(Es([i % Qo[30]], 30, 5, !1));
}
// @__NO_SIDE_EFFECTS__
function Tw(e) {
  const t = e === "bech32" ? 1 : 734539939, n = /* @__PURE__ */ Aw(5), r = n.decode, i = n.encode, o = Fu(r);
  function s(u, f, p = 90) {
    ni("bech32.encode prefix", u), Ki(f) && (f = Array.from(f)), Ml("bech32.encode", f);
    const h = u.length;
    if (h === 0)
      throw new TypeError(`Invalid prefix length ${h}`);
    const y = h + 7 + f.length;
    if (p !== !1 && y > p)
      throw new TypeError(`Length ${y} exceeds limit ${p}`);
    const w = u.toLowerCase(), m = Vu(w, f, t);
    return `${w}1${zc.encode(f)}${m}`;
  }
  function a(u, f = 90) {
    ni("bech32.decode input", u);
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
    const g = zc.decode(m).slice(0, -6), b = Vu(w, g, t);
    if (!m.endsWith(b))
      throw new Error(`Invalid checksum in ${u}: expected "${b}"`);
    return { prefix: w, words: g };
  }
  const c = Fu(a);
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
const qu = /* @__PURE__ */ Tw("bech32"), Wu = /* @__PURE__ */ Tw("bech32m");
/*! scure-bip32 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const Po = tn.ProjectivePoint, Xa = Iw(Dl);
function Gu(e) {
  nt(e);
  const t = e.length === 0 ? "0" : hr(e);
  return BigInt("0x" + t);
}
function bx(e) {
  if (typeof e != "bigint")
    throw new Error("bigint expected");
  return Mi(e.toString(16).padStart(64, "0"));
}
const vx = jh("Bitcoin seed"), Ja = { private: 76066276, public: 76067358 }, Qa = 2147483648, xx = (e) => wx(Dl(e)), kx = (e) => qr(e).getUint32(0, !1), $o = (e) => {
  if (!Number.isSafeInteger(e) || e < 0 || e > 2 ** 32 - 1)
    throw new Error("invalid number, should be from 0 to 2**32-1, got " + e);
  const t = new Uint8Array(4);
  return qr(t).setUint32(0, e, !1), t;
};
class Nn {
  get fingerprint() {
    if (!this.pubHash)
      throw new Error("No publicKey set!");
    return kx(this.pubHash);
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
    return Xa.encode(this.serialize(this.versions.private, dt(new Uint8Array([0]), t)));
  }
  get publicExtendedKey() {
    if (!this.pubKey)
      throw new Error("No public key");
    return Xa.encode(this.serialize(this.versions.public, this.pubKey));
  }
  static fromMasterSeed(t, n = Ja) {
    if (nt(t), 8 * t.length < 128 || 8 * t.length > 512)
      throw new Error("HDKey: seed length must be between 128 and 512 bits; 256 bits is advised, got " + t.length);
    const r = ms(Hu, vx, t);
    return new Nn({
      versions: n,
      chainCode: r.slice(32),
      privateKey: r.slice(0, 32)
    });
  }
  static fromExtendedKey(t, n = Ja) {
    const r = Xa.decode(t), i = qr(r), o = i.getUint32(0, !1), s = {
      versions: n,
      depth: r[4],
      parentFingerprint: i.getUint32(5, !1),
      index: i.getUint32(9, !1),
      chainCode: r.slice(13, 45)
    }, a = r.slice(45), c = a[0] === 0;
    if (o !== n[c ? "private" : "public"])
      throw new Error("Version mismatch");
    return c ? new Nn({ ...s, privateKey: a.slice(1) }) : new Nn({ ...s, publicKey: a });
  }
  static fromJSON(t) {
    return Nn.fromExtendedKey(t.xpriv);
  }
  constructor(t) {
    if (this.depth = 0, this.index = 0, this.chainCode = null, this.parentFingerprint = 0, !t || typeof t != "object")
      throw new Error("HDKey.constructor must not be called directly");
    if (this.versions = t.versions || Ja, this.depth = t.depth || 0, this.chainCode = t.chainCode || null, this.index = t.index || 0, this.parentFingerprint = t.parentFingerprint || 0, !this.depth && (this.parentFingerprint || this.index))
      throw new Error("HDKey: zero depth with non-zero index/parent fingerprint");
    if (t.publicKey && t.privateKey)
      throw new Error("HDKey: publicKey and privateKey at same time.");
    if (t.privateKey) {
      if (!tn.utils.isValidPrivateKey(t.privateKey))
        throw new Error("Invalid private key");
      this.privKey = typeof t.privateKey == "bigint" ? t.privateKey : Gu(t.privateKey), this.privKeyBytes = bx(this.privKey), this.pubKey = tn.getPublicKey(t.privateKey, !0);
    } else if (t.publicKey)
      this.pubKey = Po.fromHex(t.publicKey).toRawBytes(!0);
    else
      throw new Error("HDKey: no public or private key provided");
    this.pubHash = xx(this.pubKey);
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
      if (!Number.isSafeInteger(a) || a >= Qa)
        throw new Error("Invalid index");
      o[2] === "'" && (a += Qa), r = r.deriveChild(a);
    }
    return r;
  }
  deriveChild(t) {
    if (!this.pubKey || !this.chainCode)
      throw new Error("No publicKey or chainCode set");
    let n = $o(t);
    if (t >= Qa) {
      const a = this.privateKey;
      if (!a)
        throw new Error("Could not derive hardened child key");
      n = dt(new Uint8Array([0]), a, n);
    } else
      n = dt(this.pubKey, n);
    const r = ms(Hu, this.chainCode, n), i = Gu(r.slice(0, 32)), o = r.slice(32);
    if (!tn.utils.isValidPrivateKey(i))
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
        const a = lt(this.privKey + i, tn.CURVE.n);
        if (!tn.utils.isValidPrivateKey(a))
          throw new Error("The tweak was out of range or the resulted private key is invalid");
        s.privateKey = a;
      } else {
        const a = Po.fromHex(this.pubKey).add(Po.fromPrivateKey(i));
        if (a.equals(Po.ZERO))
          throw new Error("The tweak was equal to negative P, which made the result key invalid");
        s.publicKey = a.toRawBytes(!0);
      }
      return new Nn(s);
    } catch {
      return this.deriveChild(t + 1);
    }
  }
  sign(t) {
    if (!this.privateKey)
      throw new Error("No privateKey set!");
    return nt(t, 32), tn.sign(t, this.privKey).toCompactRawBytes();
  }
  verify(t, n) {
    if (nt(t, 32), nt(n, 64), !this.publicKey)
      throw new Error("No publicKey set!");
    let r;
    try {
      r = tn.Signature.fromCompact(n);
    } catch {
      return !1;
    }
    return tn.verify(r, t, this.publicKey);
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
    return nt(n, 33), dt($o(t), new Uint8Array([this.depth]), $o(this.parentFingerprint), $o(this.index), this.chainCode, n);
  }
}
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function Ex(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Ui(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function fi(e, ...t) {
  if (!Ex(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Bw(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  Ui(e.outputLen), Ui(e.blockLen);
}
function As(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function Ax(e, t) {
  fi(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function gr(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function es(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function $t(e, t) {
  return e << 32 - t | e >>> t;
}
function Pw(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function jl(e) {
  return typeof e == "string" && (e = Pw(e)), fi(e), e;
}
function Zu(e) {
  return typeof e == "string" && (e = Pw(e)), fi(e), e;
}
function Sx(e, t) {
  if (t !== void 0 && {}.toString.call(t) !== "[object Object]")
    throw new Error("options should be object or undefined");
  return Object.assign(e, t);
}
let $w = class {
};
function Ow(e) {
  const t = (r) => e().update(jl(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
class Rw extends $w {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, Bw(t);
    const r = jl(n);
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
    this.oHash.update(o), gr(o);
  }
  update(t) {
    return As(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    As(this), fi(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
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
const Cw = (e, t, n) => new Rw(e, t).update(n).digest();
Cw.create = (e, t) => new Rw(e, t);
function _x(e, t, n, r) {
  Bw(e);
  const i = Sx({ dkLen: 32, asyncTick: 10 }, r), { c: o, dkLen: s, asyncTick: a } = i;
  if (Ui(o), Ui(s), Ui(a), o < 1)
    throw new Error("iterations (c) should be >= 1");
  const c = Zu(t), l = Zu(n), d = new Uint8Array(s), u = Cw.create(e, c), f = u._cloneInto().update(l);
  return { c: o, dkLen: s, asyncTick: a, DK: d, PRF: u, PRFSalt: f };
}
function Ix(e, t, n, r, i) {
  return e.destroy(), t.destroy(), r && r.destroy(), gr(i), n;
}
function Tx(e, t, n, r) {
  const { c: i, dkLen: o, DK: s, PRF: a, PRFSalt: c } = _x(e, t, n, r);
  let l;
  const d = new Uint8Array(4), u = es(d), f = new Uint8Array(a.outputLen);
  for (let p = 1, h = 0; h < o; p++, h += a.outputLen) {
    const y = s.subarray(h, h + a.outputLen);
    u.setInt32(0, p, !1), (l = c._cloneInto(l)).update(d).digestInto(f), y.set(f.subarray(0, y.length));
    for (let w = 1; w < i; w++) {
      a._cloneInto(l).update(f).digestInto(f);
      for (let m = 0; m < y.length; m++)
        y[m] ^= f[m];
    }
  }
  return Ix(a, c, s, l, f);
}
function Bx(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, l = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + l, a, r);
}
function Px(e, t, n) {
  return e & t ^ ~e & n;
}
function $x(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Lw = class extends $w {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = es(this.buffer);
  }
  update(t) {
    As(this), t = jl(t), fi(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = es(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    As(this), Ax(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, gr(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    Bx(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = es(t), c = this.outputLen;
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
const Bn = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), Me = /* @__PURE__ */ Uint32Array.from([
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
]), Oo = /* @__PURE__ */ BigInt(2 ** 32 - 1), Yu = /* @__PURE__ */ BigInt(32);
function Ox(e, t = !1) {
  return t ? { h: Number(e & Oo), l: Number(e >> Yu & Oo) } : { h: Number(e >> Yu & Oo) | 0, l: Number(e & Oo) | 0 };
}
function Rx(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = Ox(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const Xu = (e, t, n) => e >>> n, Ju = (e, t, n) => e << 32 - n | t >>> n, Rr = (e, t, n) => e >>> n | t << 32 - n, Cr = (e, t, n) => e << 32 - n | t >>> n, Ro = (e, t, n) => e << 64 - n | t >>> n - 32, Co = (e, t, n) => e >>> n - 32 | t << 64 - n;
function Qt(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const Cx = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), Lx = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, Hx = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), Nx = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, Ux = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), Dx = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, zx = /* @__PURE__ */ Uint32Array.from([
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
]), Pn = /* @__PURE__ */ new Uint32Array(64);
let Mx = class extends Lw {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = Bn[0] | 0, this.B = Bn[1] | 0, this.C = Bn[2] | 0, this.D = Bn[3] | 0, this.E = Bn[4] | 0, this.F = Bn[5] | 0, this.G = Bn[6] | 0, this.H = Bn[7] | 0;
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
      Pn[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = Pn[u - 15], p = Pn[u - 2], h = $t(f, 7) ^ $t(f, 18) ^ f >>> 3, y = $t(p, 17) ^ $t(p, 19) ^ p >>> 10;
      Pn[u] = y + Pn[u - 7] + h + Pn[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = $t(a, 6) ^ $t(a, 11) ^ $t(a, 25), p = d + f + Px(a, c, l) + zx[u] + Pn[u] | 0, y = ($t(r, 2) ^ $t(r, 13) ^ $t(r, 22)) + $x(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    gr(Pn);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), gr(this.buffer);
  }
};
const Hw = Rx([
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
].map((e) => BigInt(e))), Kx = Hw[0], Fx = Hw[1], $n = /* @__PURE__ */ new Uint32Array(80), On = /* @__PURE__ */ new Uint32Array(80);
class jx extends Lw {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = Me[0] | 0, this.Al = Me[1] | 0, this.Bh = Me[2] | 0, this.Bl = Me[3] | 0, this.Ch = Me[4] | 0, this.Cl = Me[5] | 0, this.Dh = Me[6] | 0, this.Dl = Me[7] | 0, this.Eh = Me[8] | 0, this.El = Me[9] | 0, this.Fh = Me[10] | 0, this.Fl = Me[11] | 0, this.Gh = Me[12] | 0, this.Gl = Me[13] | 0, this.Hh = Me[14] | 0, this.Hl = Me[15] | 0;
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
    for (let b = 0; b < 16; b++, n += 4)
      $n[b] = t.getUint32(n), On[b] = t.getUint32(n += 4);
    for (let b = 16; b < 80; b++) {
      const O = $n[b - 15] | 0, B = On[b - 15] | 0, C = Rr(O, B, 1) ^ Rr(O, B, 8) ^ Xu(O, B, 7), H = Cr(O, B, 1) ^ Cr(O, B, 8) ^ Ju(O, B, 7), L = $n[b - 2] | 0, T = On[b - 2] | 0, N = Rr(L, T, 19) ^ Ro(L, T, 61) ^ Xu(L, T, 6), D = Cr(L, T, 19) ^ Co(L, T, 61) ^ Ju(L, T, 6), k = Hx(H, D, On[b - 7], On[b - 16]), E = Nx(k, C, N, $n[b - 7], $n[b - 16]);
      $n[b] = E | 0, On[b] = k | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: l, Dl: d, Eh: u, El: f, Fh: p, Fl: h, Gh: y, Gl: w, Hh: m, Hl: g } = this;
    for (let b = 0; b < 80; b++) {
      const O = Rr(u, f, 14) ^ Rr(u, f, 18) ^ Ro(u, f, 41), B = Cr(u, f, 14) ^ Cr(u, f, 18) ^ Co(u, f, 41), C = u & p ^ ~u & y, H = f & h ^ ~f & w, L = Ux(g, B, H, Fx[b], On[b]), T = Dx(L, m, O, C, Kx[b], $n[b]), N = L | 0, D = Rr(r, i, 28) ^ Ro(r, i, 34) ^ Ro(r, i, 39), k = Cr(r, i, 28) ^ Co(r, i, 34) ^ Co(r, i, 39), E = r & o ^ r & a ^ o & a, x = i & s ^ i & c ^ s & c;
      m = y | 0, g = w | 0, y = p | 0, w = h | 0, p = u | 0, h = f | 0, { h: u, l: f } = Qt(l | 0, d | 0, T | 0, N | 0), l = a | 0, d = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const v = Cx(N, k, x);
      r = Lx(v, T, D, E), i = v | 0;
    }
    ({ h: r, l: i } = Qt(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = Qt(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = Qt(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: l, l: d } = Qt(this.Dh | 0, this.Dl | 0, l | 0, d | 0), { h: u, l: f } = Qt(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: h } = Qt(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: y, l: w } = Qt(this.Gh | 0, this.Gl | 0, y | 0, w | 0), { h: m, l: g } = Qt(this.Hh | 0, this.Hl | 0, m | 0, g | 0), this.set(r, i, o, s, a, c, l, d, u, f, p, h, y, w, m, g);
  }
  roundClean() {
    gr($n, On);
  }
  destroy() {
    gr(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
const Vx = /* @__PURE__ */ Ow(() => new Mx()), qx = /* @__PURE__ */ Ow(() => new jx());
/*! scure-bip39 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const Wx = (e) => e[0] === "あいこくしん";
function Nw(e) {
  if (typeof e != "string")
    throw new TypeError("invalid mnemonic type: " + typeof e);
  return e.normalize("NFKD");
}
function Uw(e) {
  const t = Nw(e), n = t.split(" ");
  if (![12, 15, 18, 21, 24].includes(n.length))
    throw new Error("Invalid mnemonic");
  return { nfkd: t, words: n };
}
function Dw(e) {
  fi(e, 16, 20, 24, 28, 32);
}
const Gx = (e) => {
  const t = 8 - e.length / 4;
  return new Uint8Array([Vx(e)[0] >> t << t]);
};
function zw(e) {
  if (!Array.isArray(e) || e.length !== 2048 || typeof e[0] != "string")
    throw new Error("Wordlist: expected array of 2048 strings");
  return e.forEach((t) => {
    if (typeof t != "string")
      throw new Error("wordlist: non-string element: " + t);
  }), Bo.chain(Bo.checksum(1, Gx), Bo.radix2(11, !0), Bo.alphabet(e));
}
function Mw(e, t) {
  const { words: n } = Uw(e), r = zw(t).decode(n);
  return Dw(r), r;
}
function Zx(e, t) {
  return Dw(e), zw(t).encode(e).join(Wx(t) ? "　" : " ");
}
function Yx(e, t) {
  try {
    Mw(e, t);
  } catch {
    return !1;
  }
  return !0;
}
const Xx = (e) => Nw("mnemonic" + e);
function Jx(e, t = "") {
  return Tx(qx, Uw(e).nfkd, Xx(t), { c: 2048, dkLen: 64 });
}
const pi = `abandon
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
`), Ss = "bitcoin-address-types-v1", Vl = 20, Kw = new TextEncoder().encode(`avibe:protected-hd-wallet:v1
`), Fw = [16, 20, 24, 28, 32], Qx = ["account", "evm", "bitcoin", "bitcoin_p2pkh", "bitcoin_p2wpkh", "solana"];
function At(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new Error("invalid protected HD object");
  return e;
}
function Dt(e, t) {
  if (Object.keys(e).length !== t.length || t.some((n) => !Object.hasOwn(e, n))) throw new Error("invalid protected HD fields");
}
function ql(e) {
  if (typeof e != "number" || !Number.isInteger(e) || e < 0 || e >= Vl) throw new Error("invalid protected HD account");
  return e;
}
function jw(e) {
  const t = At(e), n = ql(t.account);
  if (t.chain === "bitcoin") {
    if (Dt(t, ["chain", "account", "address_type"]), t.address_type !== "p2pkh" && t.address_type !== "p2wpkh" && t.address_type !== "p2tr") throw new Error("invalid protected HD Bitcoin address type");
    return { chain: "bitcoin", account: n, address_type: t.address_type };
  }
  if (Dt(t, ["chain", "account"]), t.chain !== "evm" && t.chain !== "solana") throw new Error("invalid protected HD chain");
  return { chain: t.chain, account: n };
}
function _s(e, t, n = "p2tr") {
  if (ql(t), e === "evm") return `m/44'/60'/0'/0/${t}`;
  if (e === "bitcoin") {
    const r = n === "p2pkh" ? 44 : n === "p2wpkh" ? 84 : n === "p2tr" ? 86 : void 0;
    if (r === void 0) throw new Error("invalid protected HD Bitcoin address type");
    return `m/${r}'/0'/0'/0/${t}`;
  }
  if (e === "solana") return `m/44'/501'/${t}'/0'`;
  throw new Error("invalid protected HD chain");
}
function on(e, t = !1) {
  if (typeof e != "string" || !(t ? /^[0-9a-f]{64}$/ : /^(02|03)[0-9a-f]{64}$/).test(e)) throw new Error("invalid protected HD public key");
  const n = Ge(e);
  if (t ? !Et.utils.isValidPublicKey(n, !1) : !pe.utils.isValidPublicKey(n)) throw new Error("invalid protected HD public key");
  return e;
}
function pa(e) {
  const t = At(e);
  if (Dt(t, ["kind", "profile", "accounts"]), t.kind !== "hd-seed" || t.profile !== Ss || !Array.isArray(t.accounts) || t.accounts.length !== Vl) throw new Error("invalid protected HD profile/table");
  return { kind: "hd-seed", profile: Ss, accounts: t.accounts.map((n, r) => {
    const i = At(n);
    if (Dt(i, Qx), ql(i.account) !== r) throw new Error("protected HD accounts must be ordered 0..19");
    return { account: r, evm: on(i.evm), bitcoin: on(i.bitcoin), solana: on(i.solana, !0), bitcoin_p2pkh: on(i.bitcoin_p2pkh), bitcoin_p2wpkh: on(i.bitcoin_p2wpkh) };
  }) };
}
function e2(e) {
  if (!Fw.includes(e.entropy.length) || e.seed.length !== 64 || typeof e.passphraseRequired != "boolean") throw new Error("invalid protected HD payload");
  const t = new Uint8Array(95 + e.entropy.length);
  return t.set(Kw), t[29] = e.entropy.length, t.set(e.entropy, 30), t.set(e.seed, 30 + e.entropy.length), t[t.length - 1] = Number(e.passphraseRequired), t;
}
function Vw(e) {
  const t = e[29];
  if (!Fw.includes(t) || e.length !== 95 + t || Kw.some((n, r) => n !== e[r]) || ![0, 1].includes(e[e.length - 1])) throw new Error("invalid protected HD payload");
  return { entropy: e.slice(30, 30 + t), seed: e.slice(30 + t, 94 + t), passphraseRequired: e[e.length - 1] === 1 };
}
function Is(e) {
  e?.entropy.fill(0), e?.seed.fill(0);
}
function qw(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean).join(" ");
}
function t2(e) {
  return Zx(e, pi);
}
function Ww(e, t) {
  const n = qw(e), r = Mw(n, pi);
  try {
    return { entropy: r, seed: Jx(n, t), passphraseRequired: t.normalize("NFKD").length > 0 };
  } catch (i) {
    throw r.fill(0), i;
  }
}
function Gw(e, t) {
  let n = Oc(Tc, new TextEncoder().encode("ed25519 seed"), e);
  try {
    for (const r of [44, 501, t, 0]) {
      const i = new Uint8Array(37);
      i.set(n.subarray(0, 32), 1), new DataView(i.buffer).setUint32(33, 2147483648 + r, !1);
      let o;
      try {
        o = Oc(Tc, n.subarray(32), i);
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
function n2(e, t, n) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const r = Nn.fromMasterSeed(e);
  let i, o;
  try {
    if (i = r.derive(t), !i.privateKey) throw new Error("protected HD derivation failed");
    return o = new Uint8Array(i.privateKey), n(o);
  } finally {
    o?.fill(0), i?.wipePrivateData(), r.wipePrivateData();
  }
}
function Qu(e, t, n) {
  const r = jw(t);
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  if (r.chain !== "solana") return n2(e, _s(r.chain, r.account, r.chain === "bitcoin" ? r.address_type : void 0), n);
  const i = Gw(e, r.account);
  try {
    return n(i);
  } finally {
    i.fill(0);
  }
}
function Mc(e) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const t = Nn.fromMasterSeed(e);
  try {
    return Array.from({ length: Vl }, (n, r) => {
      const i = (s) => {
        const a = t.derive(s);
        try {
          if (!a.publicKey) throw new Error("protected HD derivation failed");
          return Y(a.publicKey);
        } finally {
          a.wipePrivateData();
        }
      }, o = Gw(e, r);
      try {
        return { account: r, evm: i(_s("evm", r)), bitcoin: i(_s("bitcoin", r)), solana: Y(Et.getPublicKey(o)), bitcoin_p2pkh: i(`m/44'/0'/0'/0/${r}`), bitcoin_p2wpkh: i(`m/84'/0'/0'/0/${r}`) };
      } finally {
        o.fill(0);
      }
    });
  } finally {
    t.wipePrivateData();
  }
}
function Wl(e) {
  const t = Ge(on(e.evm)), n = Y(ws(pe.Point.fromBytes(t).toBytes(!1).slice(1)).slice(-20)), r = Y(ws(new TextEncoder().encode(n))), i = (l) => Pl(de(Ge(on(l)))), o = Ge(on(e.bitcoin)).slice(1), s = BigInt(`0x${Y(Ln.utils.taggedHash("TapTweak", o))}`);
  if (s >= pe.Point.Fn.ORDER) throw new Error("invalid protected HD Taproot tweak");
  const a = pe.Point.fromBytes(new Uint8Array([2, ...o])), c = s === 0n ? a : a.add(pe.Point.BASE.multiply(s));
  if (c.equals(pe.Point.ZERO)) throw new Error("invalid protected HD Taproot output");
  return {
    eth: "0x" + [...n].map((l, d) => parseInt(r[d], 16) >= 8 ? l.toUpperCase() : l).join(""),
    btc_legacy: mx(de).encode(new Uint8Array([0, ...i(e.bitcoin_p2pkh)])),
    btc_segwit: qu.encode("bc", [0, ...qu.toWords(i(e.bitcoin_p2wpkh))]),
    btc_taproot: Wu.encode("bc", [1, ...Wu.toWords(c.toBytes(!0).slice(1))]),
    solana: _w.encode(Ge(on(e.solana, !0)))
  };
}
function Zw(e) {
  const t = JSON.stringify([e.ciphertext, e.nonce, e.wrap_meta]).replace(/[\u007f-\uffff]/g, (n) => "\\u" + n.charCodeAt(0).toString(16).padStart(4, "0"));
  return Y(de(new TextEncoder().encode(t)));
}
function Ts(e) {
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
  return r(t, 1), At(t);
}
function dr(e, t) {
  if (typeof e != "string" || e.length > Math.ceil(Math.max(...t) / 3) * 4 || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) throw new Error("invalid protected HD base64");
  const n = Uint8Array.from(atob(e), (r) => r.charCodeAt(0));
  if (!t.includes(n.length) || btoa(String.fromCharCode(...n)) !== e) throw new Error("invalid protected HD field length/encoding");
  return n;
}
function r2(e, t) {
  if (t.v !== 1 || t.scheme !== "machine-aesgcm-v1") throw new Error("invalid protected HD envelope version/scheme");
  dr(e.nonce, [12]), dr(e.ciphertext, [127, 131, 135, 139, 143]), dr(t.dek_nonce, [12]), dr(t.wrapped_dek, [48]);
}
const ef = { '"': 34, "\\": 92, "/": 47, b: 8, f: 12, n: 10, r: 13, t: 9 };
function i2(e) {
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
          if (!Object.hasOwn(ef, u)) return !1;
          d = ef[u];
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
const o2 = "hpke-x25519-hkdfsha256-aes256gcm-v1", s2 = "avault:blind-box:v1", a2 = "avault:blind-box:aad:v1", Bs = "machine-aesgcm-v1", ha = 1, wa = "ecdsa-secp256k1-recoverable", Fi = "ed25519", Ps = "ecdsa-secp256k1-der", Gl = "schnorr-secp256k1-bip340", ji = "schnorr-secp256k1-bip341-keypath", Se = 32, $s = 12, ya = 32, c2 = "avault:protected-vmk:kek-passkey:v1", l2 = /^[A-Za-z_][A-Za-z0-9_]*$/, d2 = /^[A-Za-z_][A-Za-z0-9_]*(?:\.[a-z][a-z0-9_]{0,63})?$/, u2 = "avault:protected-root-meta:v1", f2 = new TextEncoder(), p2 = new TextDecoder();
function Zl(e) {
  switch (e) {
    case Fi:
    case wa:
    case Ps:
    case Gl:
    case ji:
      return e;
    default:
      throw new Error("unsupported signing scheme");
  }
}
function hi(e) {
  if (e === void 0 || e === "secp256k1") return "secp256k1";
  if (e === "ed25519") return e;
  throw new Error("unsupported signing curve");
}
function Yl(e) {
  if (Zl(e), e === Fi) throw new Error("Ed25519 requires exact-message signing, not a digest");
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
function ot(e) {
  const t = _e(e), n = new ArrayBuffer(t.byteLength);
  return new Uint8Array(n).set(t), t.fill(0), n;
}
function qe(e) {
  return f2.encode(e);
}
function Os(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(Os).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${Os(t[n])}`).join(",")}}`;
}
function wr(e) {
  const t = new Uint8Array(e);
  return crypto.getRandomValues(t), t;
}
function ce(e) {
  const t = _e(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return t.fill(0), btoa(n);
}
function ge(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = t.padEnd(Math.ceil(t.length / 4) * 4, "=");
  return Uint8Array.from(atob(n), (r) => r.charCodeAt(0));
}
function pt(e) {
  return Ge(e.startsWith("0x") ? e.slice(2) : e);
}
function tf(e) {
  return /^(0x)?[0-9a-fA-F]+$/.test(e) && (e.startsWith("0x"), e.length % 2 === 0) ? pt(e) : ge(e);
}
function h2(e) {
  return Y(_e(e));
}
function Yw(e, t = "bytes") {
  return _e(e, t);
}
function He(e, t, n) {
  if (e.length !== t)
    throw new Error(`${n} must be ${t} bytes`);
}
function xt(e) {
  e && new Uint8Array(e).fill(0);
}
async function Rs(e, t, n, r) {
  let i, o, s, a;
  try {
    i = ot(e), o = ot(t), s = ot(n), a = r ? ot(r) : void 0;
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
    xt(i), xt(o), xt(s), xt(a);
  }
}
async function ga(e, t, n, r) {
  let i, o, s, a;
  try {
    i = ot(e), o = ot(t), s = ot(n), a = r ? ot(r) : void 0;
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
    xt(i), xt(o), xt(s), xt(a);
  }
}
async function w2(e, t, n, r) {
  let i, o, s;
  try {
    i = ot(e), o = ot(t), s = ot(n);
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
    xt(i), xt(o), xt(s);
  }
}
async function Xw(e, t) {
  const n = _e(e, "passkey PRF output");
  try {
    const r = _e(t, "passkey PRF salt");
    try {
      if (n.length === 0)
        throw new Error("passkey PRF output is empty");
      return He(r, ya, "passkey PRF salt"), await w2(n, r, qe(c2), Se);
    } finally {
      r.fill(0);
    }
  } finally {
    n.fill(0);
  }
}
function y2() {
  return wr(Se);
}
function g2() {
  return wr(ya);
}
function m2(e) {
  const t = _e(e, "passkey PRF salt");
  try {
    return He(t, ya, "passkey PRF salt"), { prf: { eval: { first: ot(t) } } };
  } finally {
    t.fill(0);
  }
}
function It(e) {
  const t = typeof e == "string" ? JSON.parse(e) : e;
  if (t?.v !== ha || !Array.isArray(t.copies))
    throw new Error("invalid protected wrap_meta");
  return t;
}
async function b2(e, t) {
  const n = _e(e, "VMK"), r = wr($s);
  let i, o;
  try {
    He(n, Se, "VMK"), o = _e(t.prfSalt, "passkey PRF salt"), He(o, ya, "passkey PRF salt"), i = await Xw(t.prfOutput, o);
    const s = await Rs(i, r, n);
    return {
      kind: "passkey",
      kdf: "webauthn-prf-hkdf-sha256",
      prf_salt: ce(o),
      nonce: ce(r),
      wrapped: ce(s),
      ...t.credentialId ? { credential_id: t.credentialId } : {}
    };
  } finally {
    i?.fill(0), o?.fill(0), n.fill(0);
  }
}
async function v2(e, t) {
  const n = _e(e, "VMK");
  try {
    if (He(n, Se, "VMK"), t.length === 0)
      throw new Error("at least one protected unlock factor is required");
    const r = [];
    for (const i of t)
      r.push(await b2(n, i));
    return JSON.stringify({ v: ha, copies: r });
  } finally {
    n.fill(0);
  }
}
async function x2(e, t) {
  const n = ge(e.prf_salt);
  if (t.prfSalt && ce(t.prfSalt) !== e.prf_salt)
    throw n.fill(0), new Error("passkey PRF salt does not match copy");
  const r = await Xw(t.prfOutput, n);
  try {
    return await ga(r, ge(e.nonce), ge(e.wrapped));
  } finally {
    r.fill(0), n.fill(0);
  }
}
async function Jw(e, t) {
  const n = It(e);
  for (const r of n.copies)
    try {
      if (r.kind === "passkey") {
        const i = await x2(r, t);
        try {
          return He(i, Se, "VMK"), i;
        } catch (o) {
          throw i.fill(0), o;
        }
      }
    } catch {
    }
  throw new Error("no protected VMK copy could be unwrapped");
}
function ma(e) {
  return It(e).copies.filter((t) => t.kind === "passkey").map((t) => ({
    prfSalt: ge(t.prf_salt),
    ...t.credential_id ? { credentialId: t.credential_id } : {}
  }));
}
function k2(e, t) {
  const n = It(e);
  return JSON.stringify({
    ...n,
    rp_id: t.rpId,
    vault_user_handle: t.vaultUserHandle
  });
}
function Qw(e) {
  const t = It(e);
  return delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, JSON.stringify(t);
}
function Xl(e) {
  if (e.kind === "hd-seed") {
    if (e.publicKey !== void 0 || e.curve !== void 0 || !e.hd) throw new Error("invalid protected HD context");
    return pa(e.hd);
  }
  if (e.hd !== void 0) throw new Error("protected HD table requires HD metadata");
  if (!e.kind) {
    if (e.curve !== void 0) throw new Error("protected record curve requires keypair metadata");
    return;
  }
  const t = hi(e.curve);
  if (e.kind === "static") {
    if (e.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (e.kind === "keypair") {
    if (typeof e.publicKey != "string" || e.publicKey.length === 0)
      throw new Error("keypair protected record requires a public key");
    return t === "ed25519" && id(e.publicKey), {
      kind: "keypair",
      public_key: e.publicKey.toLowerCase(),
      ...t === "ed25519" ? { curve: t } : {}
    };
  }
  throw new Error("unsupported protected record kind");
}
function E2(e) {
  if (e === void 0) return;
  if (typeof e != "object" || e === null)
    throw new Error("protected record metadata is invalid");
  const t = e;
  if (t.kind === "hd-seed") return pa(t);
  if (t.curve !== void 0 && t.curve !== "ed25519")
    throw new Error("protected record metadata curve is invalid");
  if (t.kind === "static") {
    if (t.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (t.kind === "keypair")
    return Xl({ kind: "keypair", publicKey: t.public_key, curve: t.curve });
  throw new Error("protected record metadata kind is invalid");
}
function ba(e, t) {
  return t?.kind === "hd-seed" ? { name: e, kind: "hd-seed", hd: pa(t) } : {
    name: e,
    ...t ? { kind: t.kind } : {},
    ...t?.public_key ? { publicKey: t.public_key } : {},
    ...t?.curve ? { curve: t.curve } : {}
  };
}
function Jl(e) {
  return qe(
    Os({
      domain: "avault:protected-record:aad:v2",
      name: e.kind === "keypair" || e.kind === "hd-seed" ? ry(e.name) : ri(e.name),
      scheme: e.scheme ?? Bs,
      version: e.version ?? ha,
      record: Xl(e) ?? null
    })
  );
}
async function Ql(e, t, n) {
  const r = _e(t, "VMK"), i = wr(Se);
  let o;
  try {
    He(r, Se, "VMK"), o = _e(e, "value");
    const s = Jl(n), a = wr($s), c = await Rs(i, a, o, s), l = wr($s), d = await Rs(r, l, i, s);
    return {
      ciphertext: ce(c),
      nonce: ce(a),
      dek_nonce: ce(l),
      wrapped_dek: ce(d)
    };
  } finally {
    i.fill(0), r.fill(0), o?.fill(0);
  }
}
async function ey(e, t, n) {
  const r = _e(t, "VMK");
  try {
    He(r, Se, "VMK");
    const i = await ga(
      r,
      ge(e.dek_nonce),
      ge(e.wrapped_dek),
      Jl(n)
    );
    try {
      return He(i, Se, "DEK"), i;
    } catch (o) {
      throw i.fill(0), o;
    }
  } finally {
    r.fill(0);
  }
}
async function wi(e, t, n) {
  const r = await ey(e, t, n);
  try {
    return await ga(
      r,
      ge(e.nonce),
      ge(e.ciphertext),
      Jl(n)
    );
  } finally {
    r.fill(0);
  }
}
function ed(e, t, n) {
  const r = It(t);
  if ("dek_nonce" in r || "wrapped_dek" in r)
    throw new Error("vmk wrap_meta must not already carry a wrapped DEK");
  if ("scheme" in r && r.scheme !== Bs)
    throw new Error("protected wrap_meta has unsupported scheme");
  const i = n ? Xl(n) : void 0;
  return {
    ciphertext: e.ciphertext,
    nonce: e.nonce,
    wrap_meta: JSON.stringify({
      ...r,
      scheme: Bs,
      ...i ? { record_meta: i } : {},
      dek_nonce: e.dek_nonce,
      wrapped_dek: e.wrapped_dek
    })
  };
}
function Zn(e) {
  const t = i2(e.wrap_meta), n = It(t ? Ts(e.wrap_meta) : e.wrap_meta);
  if (n.record_meta?.kind === "hd-seed") {
    const c = t ? n : Ts(e.wrap_meta);
    r2(e, c);
  }
  const { dek_nonce: r, wrapped_dek: i, record_meta: o, ...s } = n;
  if (typeof r != "string" || typeof i != "string")
    throw new Error("protected record wrap_meta is missing the wrapped DEK");
  const a = E2(o);
  return {
    sealed: { ciphertext: e.ciphertext, nonce: e.nonce, dek_nonce: r, wrapped_dek: i },
    vmkWrapMeta: JSON.stringify(s),
    ...a ? { recordMetadata: a } : {}
  };
}
function ty(e) {
  const t = { ...It(e) };
  return delete t.root_meta, delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, delete t.scheme, qe(Os({ domain: u2, vault: t }));
}
async function A2(e, t, n) {
  const r = wr($s), i = qe(JSON.stringify(t));
  try {
    const o = await Rs(e, r, i, ty(n));
    return { v: 1, nonce: ce(r), ciphertext: ce(o) };
  } finally {
    i.fill(0);
  }
}
async function Cs(e, t) {
  const n = It(e).root_meta;
  if (!n) return null;
  if (n.v !== 1 || typeof n.nonce != "string" || typeof n.ciphertext != "string")
    throw new Error("invalid protected root metadata");
  const r = await ga(t, ge(n.nonce), ge(n.ciphertext), ty(e));
  try {
    const i = JSON.parse(p2.decode(r));
    if (typeof i != "object" || i === null) throw new Error("invalid protected root metadata");
    return i;
  } finally {
    r.fill(0);
  }
}
function S2(e, t) {
  const n = It(e);
  return JSON.stringify({ ...n, root_meta: t });
}
function _2() {
  return new A0({
    kem: new C0(),
    kdf: new S0(),
    aead: new s0()
  });
}
function td(e) {
  return ge(typeof e == "string" ? e : e.public_key);
}
async function ny(e) {
  const t = await crypto.subtle.digest("SHA-256", ot(e));
  return Y(new Uint8Array(t));
}
async function I2(e) {
  return ny(td(e));
}
function T2(e) {
  if (!e.fingerprint)
    throw new Error("protected DEK release requires a pinned avault public key fingerprint");
  return e;
}
async function B2(e) {
  const t = T2(e), n = td(t);
  if (He(n, Se, "avault public key"), await ny(n) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  return t;
}
async function P2(e, t, n) {
  const r = _2(), i = td(t);
  if (He(i, Se, "avault public key"), typeof t != "string" && t.fingerprint && await I2(t) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  const o = await r.kem.deserializePublicKey(i), s = typeof e == "string" ? qe(e) : _e(e, "plaintext");
  try {
    const a = await r.seal(
      { recipientPublicKey: o, info: qe(s2) },
      s,
      U2(n)
    );
    return {
      scheme: o2,
      enc: ce(new Uint8Array(a.enc)),
      ct: ce(new Uint8Array(a.ct))
    };
  } finally {
    s.fill(0);
  }
}
function ry(e) {
  if (typeof e != "string" || !l2.test(e))
    throw new Error("vault secret name must match ^[A-Za-z_][A-Za-z0-9_]*$");
  return e;
}
function ri(e) {
  if (typeof e != "string" || !d2.test(e))
    throw new Error("vault record name must match ^[A-Za-z_][A-Za-z0-9_]*(\\.[a-z][a-z0-9_]{0,63})?$");
  return e;
}
function nf(e, t) {
  if (typeof e != "string" || e.trim() === "")
    throw new Error(`${t} is required`);
  return e;
}
function nd(e) {
  const t = typeof e == "string" ? pt(e) : _e(e, "digest");
  return He(t, Se, "digest"), t;
}
function $2(e) {
  const t = typeof e == "string" ? pt(e) : _e(e, "private key");
  try {
    if (He(t, Se, "private key"), !pe.utils.isValidSecretKey(t))
      throw new Error("invalid secp256k1 private key");
    return t;
  } catch (n) {
    throw t.fill(0), n;
  }
}
function Ls(e, t) {
  return typeof e == "string" ? pt(e) : _e(e, t);
}
function Hs(e) {
  const t = Ls(e, "operation hash");
  return He(t, Se, "operation hash"), t;
}
function Ns(e, t) {
  if (typeof e == "number" && (!Number.isSafeInteger(e) || e < 0))
    throw new Error(`${t} out of bounds`);
  const n = typeof e == "bigint" ? e : BigInt(e);
  if (n < 0n || n > 0xffffffffffffffffn)
    throw new Error(`${t} out of bounds`);
  return n;
}
function iy(e, t) {
  const n = Ns(e, t), r = new Uint8Array(8);
  return new DataView(r.buffer).setBigUint64(0, n, !1), r;
}
function O2(e) {
  return iy(e, "approval expiry");
}
function rf(e) {
  const t = _e(e.nonce, "approval nonce");
  if (t.length < 16 || t.length > 128)
    throw new Error("approval nonce must be 16..128 bytes");
  return { approvalNonce: t, approvalExpiresAtUnix: Ns(e.expiresAtUnix, "approval expiry") };
}
function ct(e, t) {
  const n = _e(t);
  if (n.length > 4294967295)
    throw new Error("blind-box AAD field is too large");
  e.push(n.length >>> 24 & 255, n.length >>> 16 & 255, n.length >>> 8 & 255, n.length & 255), e.push(...n);
}
function R2(e) {
  switch (e.purpose) {
    case "seal":
      return C2(e.name);
    case "agent-deliver": {
      const t = rf({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-deliver",
        name: ri(e.name),
        grantId: nf(e.grantId, "grant id"),
        ttlSecs: Ns(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: Hs(e.operationHash)
      };
    }
    case "agent-sign": {
      Yl(e.signScheme);
      const t = rf({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-sign",
        name: ry(e.name),
        grantId: nf(e.grantId, "grant id"),
        signScheme: e.signScheme,
        digest: nd(e.digest),
        ttlSecs: Ns(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: Hs(e.operationHash)
      };
    }
    default:
      throw new Error("unsupported blind-box context purpose");
  }
}
function C2(e) {
  return { purpose: "seal", name: ri(e) };
}
async function L2(e) {
  const t = Hs(e.operationHash), n = await N2(e.name, e.ttlSecs);
  if (Y(t) !== Y(n))
    throw new Error("operation hash does not match release operation fields");
}
async function H2(e) {
  const t = [];
  for (const n of e)
    ct(t, typeof n == "string" ? qe(n) : _e(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new Uint8Array(t)));
}
async function N2(e, t) {
  return H2(["agent-deliver", ri(e), iy(t, "ttl seconds")]);
}
function U2(e) {
  const t = R2(e), n = [...qe(a2)];
  return ct(n, qe(t.purpose)), ct(n, qe(t.name)), ct(n, qe(Bs)), ct(n, new Uint8Array([ha])), ct(n, t.purpose === "agent-deliver" || t.purpose === "agent-sign" ? qe(t.grantId) : new Uint8Array()), ct(n, new Uint8Array()), ct(n, t.purpose === "agent-sign" ? qe(t.signScheme) : new Uint8Array()), ct(n, t.purpose === "agent-sign" ? nd(t.digest) : new Uint8Array()), ct(n, t.purpose === "seal" ? new Uint8Array() : _e(t.approvalNonce, "approval nonce")), ct(n, t.purpose === "seal" ? new Uint8Array() : O2(t.approvalExpiresAtUnix)), ct(n, t.purpose === "seal" ? new Uint8Array() : Hs(t.operationHash)), new Uint8Array(n);
}
async function D2(e, t, n, r, i) {
  if (r.kind !== void 0 && r.kind !== "static")
    throw new Error("protected DEK release requires a static protected record");
  if (ri(r.name) !== ri(i.name))
    throw new Error("protected DEK release context name does not match record name");
  await L2(i);
  const o = await B2(n), s = await ey(e, t, r);
  try {
    return await P2(s, o, i);
  } finally {
    s.fill(0);
  }
}
function z2(e = "secp256k1") {
  if (hi(e) === "ed25519") {
    const n = Et.utils.randomSecretKey();
    try {
      return { privateKey: n, publicKey: Y(Et.getPublicKey(n)) };
    } catch (r) {
      throw n.fill(0), r;
    }
  }
  const t = pe.utils.randomSecretKey();
  return { privateKey: t, publicKey: Y(pe.getPublicKey(t, !0)) };
}
function of(e) {
  return pt(e.toString(16).padStart(Se * 2, "0"));
}
function rd(e, t, n, r = {}) {
  if (Yl(n), !r || typeof r != "object" || Array.isArray(r) || Object.keys(r).some((s) => s !== "schnorrAuxRand"))
    throw new Error("unsupported signing option; script trees are not supported");
  const i = $2(e);
  let o;
  try {
    const s = nd(t);
    if (n === wa) {
      const a = pe.sign(s, i, { prehash: !1, lowS: !0, format: "recovered" });
      return {
        scheme: n,
        signature: Y(a.slice(1)),
        recovery_id: a[0] ?? null
      };
    }
    if (n === Ps)
      return {
        scheme: n,
        signature: Y(pe.sign(s, i, { prehash: !1, lowS: !0, format: "der" })),
        recovery_id: null
      };
    if (n === Gl) {
      o = r.schnorrAuxRand !== void 0 ? Ls(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Se)), He(o, Se, "schnorr aux randomness");
      const a = Ln.sign(s, i, o);
      if (!Ln.verify(a, s, Ln.getPublicKey(i))) throw new Error("signing self-verification failed");
      return { scheme: n, signature: Y(a), recovery_id: null };
    }
    if (n === ji) {
      const a = pe.getPublicKey(i, !0), c = od(a.slice(1));
      let l = BigInt(`0x${Y(i)}`);
      a[0] === 3 && (l = Pi - l);
      const d = BigInt(`0x${Y(Ln.utils.taggedHash("TapTweak", a.slice(1)))}`);
      if (d >= Pi) throw new Error("invalid taproot tweak");
      let u = (l + d) % Pi;
      if (u === 0n) throw new Error("invalid taproot signing key");
      let f = of(u);
      try {
        c.toBytes(!0)[0] === 3 && (u = Pi - u, f.fill(0), f = of(u)), o = r.schnorrAuxRand !== void 0 ? Ls(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Se)), He(o, Se, "schnorr aux randomness");
        const p = Ln.sign(s, f, o);
        if (!Ln.verify(p, s, c.toBytes(!0).slice(1))) throw new Error("Taproot signing self-verification failed");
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
async function M2(e, t, n, r, i, o = {}) {
  if (n.kind !== "keypair" || !n.publicKey)
    throw new Error("protected signing requires a keypair protected record");
  if (Yl(i), hi(n.curve) !== "secp256k1") throw new Error("digest signing requires a secp256k1 protected record");
  const s = await wi(e, t, n);
  try {
    if (Y(pe.getPublicKey(s, !0)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return rd(s, r, i, o);
  } finally {
    s.fill(0);
  }
}
function oy(e, t) {
  const n = $l(t), r = Ls(e, "Ed25519 seed");
  try {
    He(r, Se, "Ed25519 seed");
    const i = Et.sign(n, r);
    if (!Et.verify(i, n, Et.getPublicKey(r), { zip215: !1 }))
      throw new Error("Ed25519 signing self-verification failed");
    return { scheme: Fi, signature: Y(i), recovery_id: null };
  } finally {
    r.fill(0);
  }
}
function id(e) {
  if (!/^[0-9a-fA-F]{64}$/.test(e)) throw new Error("expected a 32-byte Ed25519 public key");
  const t = pt(e);
  if (!Et.utils.isValidPublicKey(t, !1)) throw new Error("invalid Ed25519 public key");
  return t;
}
async function K2(e, t, n, r) {
  if (n.kind !== "keypair" || n.curve !== "ed25519" || !n.publicKey)
    throw new Error("exact-message signing requires an Ed25519 keypair protected record");
  const i = $l(r);
  if (i.length === 0) throw new Error("protected Ed25519 message must not be empty");
  id(n.publicKey);
  const o = await wi(e, t, n);
  try {
    if (He(o, Se, "Ed25519 seed"), Y(Et.getPublicKey(o)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return oy(o, i);
  } finally {
    o.fill(0);
  }
}
function F2(e) {
  return cy(id(e));
}
function j2(e) {
  const t = e.rootMetadata?.daemon?.verificationKeys?.find(
    (n) => n.alg === "ed25519" && n.keyId === e.keyId
  );
  if (!t)
    throw new Error("daemon verification key is not pinned");
  return Et.verify(tf(e.signature), qe(e.message), tf(t.publicKey));
}
function sy(e) {
  const t = pt(e.trim());
  if (t.length === 33 && (t[0] === 2 || t[0] === 3) && pe.utils.isValidPublicKey(t))
    return t;
  if (t.length === 65 && t[0] === 4 && pe.utils.isValidPublicKey(t))
    return pe.Point.fromBytes(t).toBytes(!0);
  throw new Error("expected a valid secp256k1 public key");
}
const V2 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", q2 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", W2 = 1, G2 = 734539939, Pi = BigInt("0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141");
function Z2(e) {
  return Pl(de(e));
}
function ay(e) {
  const t = de(de(e)).slice(0, 4), n = new Uint8Array(e.length + t.length);
  return n.set(e), n.set(t, e.length), cy(n);
}
function cy(e) {
  let t = BigInt(`0x${Y(e)}`), n = "";
  for (; t > 0n; ) {
    const i = Number(t % 58n);
    t /= 58n, n = V2[i] + n;
  }
  let r = 0;
  for (const i of e) {
    if (i !== 0) break;
    r += 1;
  }
  return "1".repeat(r) + n;
}
function Y2(e) {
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
function X2(e) {
  return [...e].map((t) => t.charCodeAt(0) >>> 5).concat([0], [...e].map((t) => t.charCodeAt(0) & 31));
}
function J2(e, t, n) {
  const r = X2(e).concat(t), i = Y2(r.concat([0, 0, 0, 0, 0, 0])) ^ n;
  return [0, 1, 2, 3, 4, 5].map((o) => i >>> 5 * (5 - o) & 31);
}
function Q2(e, t, n) {
  let r = 0, i = 0;
  const o = [], s = (1 << n) - 1;
  for (const a of e)
    for (r = r << t | a, i += t; i >= n; )
      i -= n, o.push(r >>> i & s);
  return i && o.push(r << n - i & s), o;
}
function Kc(e, t, n) {
  const r = t === 0 ? W2 : G2, i = [t].concat(Q2(n, 8, 5));
  return `${e}1${i.concat(J2(e, i, r)).map((o) => q2[o]).join("")}`;
}
function ly(e) {
  const t = e.toLowerCase(), n = Y(ws(qe(t)));
  return [...t].map((r, i) => /[a-f]/.test(r) && Number.parseInt(n[i], 16) >= 8 ? r.toUpperCase() : r).join("");
}
function od(e) {
  const t = BigInt(`0x${Y(Ln.utils.taggedHash("TapTweak", e))}`);
  if (t >= Pi) throw new Error("invalid taproot tweak");
  const n = pe.Point.fromBytes(new Uint8Array([2, ...e])), r = t === 0n ? n : n.add(pe.Point.BASE.multiply(t));
  if (r.equals(pe.Point.ZERO)) throw new Error("invalid taproot output key");
  return r;
}
function dy(e) {
  return od(sy(e).slice(1)).toBytes(!0).slice(1);
}
function va(e) {
  const t = sy(e), n = pe.Point.fromBytes(t), r = n.toBytes(!1).slice(1), i = ws(r), o = Z2(t), s = new Uint8Array(21);
  s[0] = 0, s.set(o, 1);
  const a = n.toBytes(!1).slice(1, 33), c = od(a);
  return {
    eth: `0x${ly(Y(i.slice(-20)))}`,
    btc_legacy: ay(s),
    btc_segwit: Kc("bc", 0, o),
    btc_taproot: Kc("bc", 1, c.toBytes(!1).slice(1, 33))
  };
}
const sd = {
  windowSeconds: 600,
  strictApprovals: !1,
  parentValueSealAllowed: !0
};
let Fc = { ...sd };
function ek(e) {
  return e === 300 || e === 600 || e === 1800 ? e : sd.windowSeconds;
}
function tk(e, t) {
  if (e === 300 || e === 600 || e === 1800) return e;
  throw new A("invalid_payload", `${t}.windowSeconds must be 300, 600, or 1800`);
}
function ad(e, t = "policy") {
  if (typeof e != "object" || e === null) throw new A("invalid_payload", `${t} must be an object`);
  const n = e;
  if (typeof n.strictApprovals != "boolean") throw new A("invalid_payload", `${t}.strictApprovals must be a boolean`);
  if (typeof n.parentValueSealAllowed != "boolean")
    throw new A("invalid_payload", `${t}.parentValueSealAllowed must be a boolean`);
  return {
    windowSeconds: tk(n.windowSeconds, t),
    strictApprovals: n.strictApprovals,
    parentValueSealAllowed: n.parentValueSealAllowed
  };
}
function nk(e) {
  if (typeof e != "object" || e === null) return { ...sd };
  const t = e;
  return {
    windowSeconds: ek(t.windowSeconds),
    strictApprovals: t.strictApprovals === !0,
    parentValueSealAllowed: t.parentValueSealAllowed !== !1
  };
}
function cd(e) {
  return Fc = nk(e), Fc;
}
function Ne() {
  return { ...Fc };
}
const rk = "avibe-vault-lock:v1:", V = {
  vmk: null,
  wrapMeta: null,
  freshSetup: !1,
  scopeId: null
};
let ln = null, ii = null, yr = null, Vi = null, jc = null, fn = 0;
const Us = /* @__PURE__ */ new Set();
let Mr = 0, uy = null;
function ik(e) {
  uy = e;
}
function sf() {
  return V.vmk ? "unlocked" : V.wrapMeta ? "locked" : "needs-setup";
}
function fy(e) {
  uy?.({
    state: sf(),
    ...ln !== null && sf() === "unlocked" ? { expiresAt: ln } : {},
    reason: e
  });
}
function ld() {
  yr !== null && (clearTimeout(yr), yr = null);
}
function qi() {
  Vi?.close(), Vi = null, jc = null;
}
function py(e) {
  const t = new TextEncoder().encode(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return btoa(n).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function ok(e) {
  let t = 2166136261;
  for (let n = 0; n < e.length; n += 1)
    t ^= e.charCodeAt(n), t = Math.imul(t, 16777619) >>> 0;
  return t.toString(16).padStart(8, "0");
}
function hy(e) {
  const t = It(e);
  return typeof t.vault_user_handle == "string" && t.vault_user_handle.length > 0 ? py(t.vault_user_handle) : `wrap-${ok(e)}`;
}
function sk(e) {
  return py(e);
}
function dd(e) {
  if (typeof window > "u" || typeof BroadcastChannel > "u" || !e) {
    qi();
    return;
  }
  const t = `${rk}${e}`;
  jc !== t && (qi(), jc = t, Vi = new BroadcastChannel(t), Vi.onmessage = (n) => {
    const r = n.data;
    r?.type === "lock" && r.scopeId === e && wt({ broadcast: !1, reason: "manual-lock" });
  });
}
function ak() {
  V.scopeId && (dd(V.scopeId), Vi?.postMessage({ type: "lock", scopeId: V.scopeId }));
}
function Ht() {
  return new Error("vault-operation-aborted");
}
function wy(e = {}) {
  fn += 1;
  for (const t of Us)
    t.abort(Ht());
  Us.clear();
  for (const [t, n] of it)
    e.preserveAutoLockOperations && n.surviveAutoLock || (t.abort(Ht()), it.delete(t));
}
function rt(e) {
  const t = { ...It(e) };
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return t;
}
function an(e, t) {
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
const it = /* @__PURE__ */ new Map();
function yy(e) {
  if (it.size === 0) return;
  const t = rt(e);
  for (const [n, r] of it)
    an(r.root, t) || n.abort(Ht());
}
function xa(e, t = {}) {
  Ds();
  const n = rt(e);
  if (V.wrapMeta && !an(rt(V.wrapMeta), n) || (ht(e), !V.wrapMeta || !an(rt(V.wrapMeta), n))) throw Ht();
  for (const l of it.keys()) l.abort(Ht());
  it.clear();
  const r = ++Mr, i = fn, o = t.surviveAutoLock === !0, s = o ? af() : Vc(), a = af(), c = new AbortController();
  return it.set(c, { root: n, surviveAutoLock: o }), dd(V.scopeId), {
    freshSetup: s,
    signal: c.signal,
    assertCurrent: () => {
      if (Ds(), c.signal.aborted || r !== Mr || !o && i !== fn || !o && s !== Vc() || !V.wrapMeta || !an(rt(V.wrapMeta), n)) throw Ht();
    },
    lockIfCurrent: (l = {}) => c.signal.aborted || r !== Mr ? !1 : gy(i, n, l),
    release: (l = {}) => {
      const d = !l.completed && !c.signal.aborted && r === Mr && a && !V.vmk && V.freshSetup && V.wrapMeta !== null && an(rt(V.wrapMeta), n);
      it.delete(c), c.abort(Ht()), d && my(), !V.vmk && it.size === 0 && qi();
    }
  };
}
function gy(e, t, n = {}) {
  return e !== fn || !V.vmk || !V.wrapMeta || !an(rt(V.wrapMeta), t) ? !1 : (wt(n), !0);
}
function my() {
  V.wrapMeta = null, V.freshSetup = !1, V.scopeId = null;
}
function ck(e = {}) {
  V.vmk?.fill(0), V.vmk = null, ln = null, ii = null, ld(), e.preserveLockChannel || qi(), V.freshSetup && !e.preserveFreshSetupRoot && my();
}
function lk() {
  return ln !== null && Date.now() >= ln;
}
function Ds() {
  return V.vmk && lk() ? (wt({ broadcast: !1, reason: "auto-lock" }), !1) : V.vmk !== null;
}
function by(e) {
  const t = setTimeout(() => {
    yr !== t || ii !== e || e.epoch !== fn || !V.vmk || (yr = null, wt({ broadcast: !1, reason: "auto-lock" }));
  }, Math.max(0, e.expiresAt - Date.now()));
  yr = t;
}
function vy(e, t = Ne()) {
  if (!V.vmk)
    throw new Error("vault VMK is not loaded");
  const n = t.windowSeconds * 1e3;
  return ln = Date.now() + n, ii = { epoch: fn, expiresAt: ln, pendingCommits: 0 }, ld(), by(ii), fy(e), ln;
}
function dk() {
  const e = ii;
  if (!V.vmk || !e) return () => {
  };
  e.pendingCommits += 1, ld();
  let t = !1;
  return () => {
    if (!t && (t = !0, e.pendingCommits -= 1, !(ii !== e || e.epoch !== fn || !V.vmk || e.pendingCommits !== 0 || yr !== null))) {
      if (e.expiresAt <= Date.now()) {
        wt({ broadcast: !1, reason: "auto-lock" });
        return;
      }
      by(e);
    }
  };
}
function uk(e) {
  if (e instanceof A && e.retryable) return !0;
  const t = e instanceof Error ? e.message : String(e);
  return t === "operation-cancelled" || t === "operation-superseded" || t === "passkey-cancelled" || t === "vault-operation-aborted";
}
function fk(e) {
  if (e.signal.aborted || e.epoch !== fn || !V.vmk)
    throw Ht();
}
async function ka(e, t = {}) {
  if (!Ds() || !V.vmk || !V.wrapMeta)
    throw new Error("vault-locked");
  const n = V.wrapMeta, r = t.expectedWrapMeta === void 0 ? void 0 : rt(t.expectedWrapMeta);
  if (r !== void 0 && !an(rt(n), r)) throw Ht();
  const i = new Uint8Array(V.vmk), o = fn, s = Mr, a = new AbortController();
  Us.add(a), r !== void 0 && it.set(a, { root: r, surviveAutoLock: !1 });
  const c = {
    epoch: o,
    signal: a.signal,
    assertCurrent: () => fk(c)
  };
  let l = null;
  try {
    c.assertCurrent();
    const d = await e(i, n, c);
    return c.assertCurrent(), t.renewOnSuccess !== !1 && vy("renew"), c.assertCurrent(), t.beforeSuccess && (l = dk(), await t.beforeSuccess(), c.assertCurrent(), l(), l = null), d;
  } catch (d) {
    throw uk(d) || (r !== void 0 ? !a.signal.aborted && s === Mr && gy(o, r, { broadcast: !0, reason: "manual-lock" }) : wt({ broadcast: !0, reason: "manual-lock" })), d;
  } finally {
    l?.(), Us.delete(a), it.delete(a), i.fill(0);
  }
}
function Vc() {
  return V.vmk !== null && V.freshSetup;
}
function af() {
  return V.freshSetup && V.wrapMeta !== null;
}
function xy(e) {
  wy(), V.vmk?.fill(0), V.vmk = e.vmk, V.wrapMeta = e.wrapMeta, V.freshSetup = e.freshSetup, V.scopeId = e.scopeId, dd(e.scopeId);
  const t = { state: "unlocked", expiresAt: vy("unlock", e.policy) };
  if (e.onCommitted) {
    const n = xa(e.wrapMeta);
    try {
      e.onCommitted(n);
    } catch (r) {
      throw n.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), n.release(), r;
    }
  }
  return t;
}
function wt(e = {}) {
  e.broadcast && ak();
  const t = e.reason === "auto-lock", n = t && V.freshSetup && [...it.values()].some((r) => r.surviveAutoLock);
  return wy({ preserveAutoLockOperations: t }), ck({
    preserveFreshSetupRoot: n,
    preserveLockChannel: t && it.size > 0
  }), fy(e.reason ?? "manual-lock"), { state: "locked" };
}
function ht(e) {
  Ds();
  const t = e ? Qw(e) : void 0;
  if (t && yy(t), V.vmk)
    return {
      state: "unlocked",
      expiresAt: ln ?? void 0,
      ...V.freshSetup ? { freshSetup: !0 } : {}
    };
  if (t) {
    const n = V.wrapMeta !== null && an(rt(V.wrapMeta), rt(t));
    V.freshSetup && !n && (V.freshSetup = !1), V.wrapMeta = t, V.scopeId = hy(t);
  }
  return V.wrapMeta ? { state: "locked" } : { state: "needs-setup" };
}
function ud(e) {
  const t = Qw(e), n = hy(t), r = V.wrapMeta !== null && an(rt(V.wrapMeta), rt(t));
  return yy(t), V.freshSetup && !r && (V.freshSetup = !1), V.vmk && !r && wt({ broadcast: !1, reason: "manual-lock" }), V.wrapMeta = t, V.scopeId = n, { wrapMeta: t, scopeId: n };
}
function pk() {
  wt({ broadcast: !1, reason: "unload" }), qi();
}
const Lo = "Avibe Vault", cf = "avibe-vault";
function mr(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function Kn(e) {
  const t = new ArrayBuffer(e.byteLength);
  return new Uint8Array(t).set(e), t;
}
function ky() {
  return Kn(crypto.getRandomValues(new Uint8Array(32)));
}
function Ey(e) {
  try {
    return ge(e);
  } catch {
    return null;
  }
}
function Ea(e, t) {
  if (e instanceof ArrayBuffer || ArrayBuffer.isView(e))
    return Kn(Yw(e));
  if (typeof e == "string") {
    const n = Ey(e);
    return Kn(n ?? new TextEncoder().encode(e));
  }
  if (Array.isArray(e))
    return Kn(Uint8Array.from(e));
  throw new Error("webauthn bytes are missing");
}
function ec(e) {
  if (typeof e != "object" || e === null || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null)
    throw new Error("invalid webauthn creation options object");
  return e;
}
function hk(e) {
  if (typeof e != "string" || e.length === 0 || e.length > 88 || !/^[A-Za-z0-9+/_-]+={0,2}$/.test(e) || /[+/]/.test(e) && /[-_]/.test(e))
    throw new Error("invalid webauthn user.id encoding");
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = Ey(t);
  if (!n || n.byteLength === 0 || n.byteLength > 64)
    throw new Error("webauthn user.id must be 1-64 bytes");
  const r = ce(n);
  if (t !== r && t !== r.replace(/=+$/, ""))
    throw new Error("invalid webauthn user.id encoding");
  return Kn(n);
}
function wk(e) {
  const t = Ea(e);
  if (t.byteLength === 0 || t.byteLength > 64)
    throw new Error("vault user handle must be 1-64 bytes");
  return t;
}
function zs(e) {
  if (Array.isArray(e))
    return e.map((t) => {
      const n = mr(t);
      if (!n || n.type !== "public-key")
        throw new Error("invalid WebAuthn credential descriptor");
      return {
        type: "public-key",
        id: Ea(n.id),
        ...Array.isArray(n.transports) ? { transports: n.transports } : {}
      };
    });
}
function lf(e) {
  return !Array.isArray(e) || e.length === 0 ? [
    { type: "public-key", alg: -7 },
    { type: "public-key", alg: -257 }
  ] : e.map((t) => {
    const n = mr(t);
    if (!n || n.type !== "public-key" || typeof n.alg != "number")
      throw new Error("invalid WebAuthn pubKeyCredParams");
    return { type: "public-key", alg: n.alg };
  });
}
function df(e) {
  return {
    ...mr(e) ?? {},
    residentKey: "required",
    userVerification: "required"
  };
}
function uf(e) {
  if (e === "none" || e === "indirect" || e === "direct" || e === "enterprise") return e;
}
function yk(e) {
  const t = mr(e) ?? {};
  return { ...t, prf: mr(t.prf) ?? {} };
}
function qt() {
  return window.location.hostname;
}
function gk(e) {
  const t = e.authzCreationOptions === void 0 ? void 0 : ec(e.authzCreationOptions), n = t && Object.prototype.hasOwnProperty.call(t, "webauthn") ? ec(t.webauthn) : t, r = typeof t?.challenge_id == "string" ? t.challenge_id : void 0, i = mr(n?.rp), o = typeof i?.id == "string" ? i.id : void 0;
  if (o && o !== e.rpId)
    throw new Error("webauthn rp_id does not match sandbox host");
  if (!n)
    return {
      options: {
        rp: { name: Lo, id: e.rpId },
        user: {
          id: wk(e.vaultUserHandle),
          name: e.vaultUserHandle || cf,
          displayName: e.displayName || Lo
        },
        challenge: ky(),
        pubKeyCredParams: lf(void 0),
        authenticatorSelection: df(void 0),
        extensions: { prf: {} }
      }
    };
  const s = ec(n.user);
  return {
    options: {
      rp: {
        name: typeof i?.name == "string" ? i.name : Lo,
        id: e.rpId
      },
      user: {
        id: hk(s.id),
        name: typeof s.name == "string" ? s.name : e.vaultUserHandle || cf,
        displayName: typeof s.displayName == "string" ? s.displayName : e.displayName || Lo
      },
      challenge: Ea(n.challenge),
      pubKeyCredParams: lf(n.pubKeyCredParams),
      authenticatorSelection: df(n.authenticatorSelection),
      extensions: yk(n.extensions),
      ...zs(n.excludeCredentials) ? { excludeCredentials: zs(n.excludeCredentials) } : {},
      ...typeof n.timeout == "number" ? { timeout: n.timeout } : {},
      ...uf(n.attestation) ? { attestation: uf(n.attestation) } : {}
    },
    ...r ? { challengeId: r } : {}
  };
}
function mk(e) {
  if (e.length === 0) throw new Error("passkey-not-configured");
  if (e.length > 1) throw new Error("passkey-multiple-not-supported");
  return e[0];
}
function bk(e, t) {
  const n = mk(e), r = {
    challenge: ky(),
    rpId: t,
    userVerification: "required",
    extensions: m2(n.prfSalt)
  };
  return n.credentialId && (r.allowCredentials = [
    {
      type: "public-key",
      id: Kn(ge(n.credentialId))
    }
  ]), r;
}
function vk(e, t, n) {
  const r = {
    challenge: Kn(n),
    rpId: t,
    userVerification: "required"
  }, i = e.filter((o) => o.credentialId).map((o) => ({ type: "public-key", id: Kn(ge(o.credentialId)) }));
  return i.length > 0 && (r.allowCredentials = i), r;
}
function xk(e, t = qt()) {
  const n = mr(e);
  if (!n) throw new Error("webauthn assertion options are missing");
  const r = typeof n.rpId == "string" ? n.rpId : typeof n.rp_id == "string" ? n.rp_id : void 0;
  if (r && r !== t)
    throw new Error("webauthn rpId does not match sandbox host");
  return {
    challenge: Ea(n.challenge),
    rpId: t,
    userVerification: "required",
    ...zs(n.allowCredentials) ? { allowCredentials: zs(n.allowCredentials) } : {},
    ...typeof n.timeout == "number" ? { timeout: n.timeout } : {}
  };
}
function Ay(e, t) {
  return {
    publicKey: e,
    ...t ? { signal: t } : {}
  };
}
function Sy(e) {
  return {
    id: e.id,
    rawId: ce(e.rawId),
    type: e.type
  };
}
function kk(e) {
  const t = e.response, n = typeof t.getTransports == "function" ? t.getTransports() : [];
  return {
    ...Sy(e),
    response: {
      clientDataJSON: ce(t.clientDataJSON),
      attestationObject: ce(t.attestationObject),
      transports: n
    }
  };
}
function fd(e) {
  const t = e.response;
  return {
    ...Sy(e),
    response: {
      clientDataJSON: ce(t.clientDataJSON),
      authenticatorData: ce(t.authenticatorData),
      signature: ce(t.signature),
      userHandle: t.userHandle ? ce(t.userHandle) : null
    }
  };
}
function Ek(e) {
  const n = e?.getClientExtensionResults()?.prf?.results?.first;
  if (!n) throw new Error("passkey-prf-unavailable");
  const r = Yw(n, "passkey PRF output");
  if (r.byteLength === 0) throw new Error("passkey-prf-unavailable");
  return r;
}
async function Aa(e, t, n) {
  const r = await navigator.credentials.get(
    Ay(bk(e, t), n)
  );
  if (!r) throw new Error("passkey-cancelled");
  const i = Ek(r), o = ce(r.rawId), s = e.find((a) => a.credentialId === o);
  return { prfOutput: i, prfSalt: s?.prfSalt ?? e[0].prfSalt, credentialId: o };
}
async function Ak(e, t, n, r) {
  if (!await navigator.credentials.get(
    Ay(vk(e, t, n), r)
  )) throw new Error("passkey-cancelled");
}
async function Sk(e) {
  const t = await navigator.credentials.get({
    publicKey: xk(e)
  });
  if (!t) throw new Error("passkey-cancelled");
  return fd(t);
}
const _k = /ancestor|not the same as its|cross-?origin|different origin/i;
function _y(e) {
  return typeof e?.name == "string" ? e.name : "";
}
function Ik(e) {
  return e instanceof Error || typeof e?.message == "string" ? e.message : typeof e == "string" ? e : "";
}
function Iy(e) {
  const t = _y(e);
  return t === "SecurityError" || t === "NotSupportedError" || _k.test(Ik(e));
}
function Ty(e) {
  return _y(e) === "NotAllowedError" && !Iy(e);
}
function pd(e) {
  const { options: t, challengeId: n } = gk(e);
  return navigator.credentials.create({
    publicKey: t
  }).then((i) => {
    if (!i) throw new Error("passkey-cancelled");
    const o = ce(i.rawId), s = kk(i), a = e.authzCreationOptions !== void 0;
    return {
      credentialId: o,
      ...a ? { authzRegistration: n ? { challenge_id: n, credential: s } : s } : {}
    };
  });
}
const qc = {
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
let Ms = "en";
function Tk(e) {
  return e === "zh" ? "zh" : "en";
}
function Bk(e) {
  const t = Tk(e);
  return t === Ms ? !1 : (Ms = t, !0);
}
function Pk() {
  return Ms;
}
function $k(e) {
  return typeof e == "string" && Object.hasOwn(qc.en, e);
}
function Z(e, t = {}) {
  const n = qc[Ms], r = qc.en;
  return (n[e] ?? r[e] ?? e).replace(/\{\{(\w+)\}\}/g, (o, s) => String(t[s] ?? ""));
}
function Ok(e) {
  return JSON.stringify(e ?? {});
}
function ff(e) {
  if (!e) return {};
  try {
    const t = JSON.parse(e);
    return typeof t == "object" && t !== null ? t : {};
  } catch {
    return {};
  }
}
function ve(e, t, n) {
  e.dataset.i18nKey = t, e.dataset.i18nParams = Ok(n), e.textContent = Z(t, n);
}
function Re(e, t) {
  delete e.dataset.i18nKey, delete e.dataset.i18nParams, e.textContent = t;
}
function Rk(e = document) {
  e.querySelectorAll("[data-i18n-key]").forEach((t) => {
    const n = t.dataset.i18nKey;
    n && (t.textContent = Z(n, ff(t.dataset.i18nParams)));
  }), e.querySelectorAll("[data-i18n-placeholder-key]").forEach((t) => {
    const n = t.dataset.i18nPlaceholderKey;
    n && (t.placeholder = Z(n, ff(t.dataset.i18nPlaceholderParams)));
  });
}
function By(e) {
  return {
    title: "policyDowngrade.title",
    subtitle: { text: e.target.name },
    confirmLabel: "policyDowngrade.confirm",
    policyDowngrade: e
  };
}
function Nt(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
function at(e, t, n = "mono") {
  const r = Nt("div", "review-field"), i = Nt("span", "review-label");
  ve(i, e);
  const o = Nt("div", "review-value"), s = Nt("span", n === "word" ? "review-word" : "review-mono");
  return typeof t == "string" ? Re(s, t) : ve(s, t.key, t.params), o.append(s), r.append(i, o), r;
}
function Ho(e, t) {
  const n = Nt("p", t);
  return ve(n, e), n;
}
function Ck(e, t) {
  Re(e, "");
  const { target: n } = t, r = Nt("div", "review policy-downgrade-review");
  r.append(n.protection === "standard" ? Ho("policyDowngrade.standardWarning", "review-warning") : Ho("policyDowngrade.protectedNotice", "review-info"));
  const i = Nt("div", "review-summary");
  i.append(
    at("policyDowngrade.setting", { key: "policyDowngrade.settingValue" }, "word"),
    at("policyDowngrade.key", n.name),
    at("policyDowngrade.tier", { key: n.protection === "standard" ? "policyDowngrade.standard" : "policyDowngrade.protected" }, "word")
  ), n.account !== null && i.append(
    at("policyDowngrade.account", n.accountName !== null ? { key: "policyDowngrade.accountNamed", params: { index: n.account, name: n.accountName } } : { key: "policyDowngrade.accountUnnamed", params: { index: n.account } }, "word"),
    at("policyDowngrade.appliesTo", { key: "policyDowngrade.appliesToValue" }, "word")
  ), r.append(i, Ho("policyDowngrade.onlyPolicy", "confirmation-note"));
  const o = Nt("details", "review-details"), s = Nt("summary", "review-details-toggle");
  ve(s, "policyDowngrade.details");
  const a = Nt("div", "review-details-body"), c = [
    ["eth", "policyDowngrade.eth"],
    ["btc_legacy", "policyDowngrade.btcLegacy"],
    ["btc_segwit", "policyDowngrade.btcSegwit"],
    ["btc_taproot", "policyDowngrade.btcTaproot"],
    ["solana", "policyDowngrade.solana"]
  ];
  a.append(Ho("policyDowngrade.serverFacts", "confirmation-note"));
  for (const [l, d] of c) {
    const u = n.addresses[l];
    u !== null ? a.append(at(d, u)) : n.signerKind === "hd-seed" && a.append(at(d, { key: "policyDowngrade.notUsed" }));
  }
  a.append(
    at("policyDowngrade.recordId", n.secretId),
    at("policyDowngrade.identity", n.identitySha256),
    at("policyDowngrade.revision", t.change.revision),
    at("policyDowngrade.expires", t.expiresAt),
    at("policyDowngrade.challengeId", t.challengeId)
  ), o.append(s, a), r.append(o), e.append(r);
}
const Py = {
  sol: { symbol: "SOL", baseUnit: "lamports", decimals: 9 },
  eth: { symbol: "ETH", baseUnit: "wei", decimals: 18 },
  btc: { symbol: "BTC", baseUnit: "sats", decimals: 8 }
}, hd = /^(?:0|[1-9][0-9]*)$/;
function $y(e, t) {
  if (t === 0) return e;
  const n = e.padStart(t + 1, "0"), r = n.slice(-t).replace(/0+$/, "");
  return `${n.slice(0, -t)}${r ? `.${r}` : ""}`;
}
function pf(e, t, n) {
  const { symbol: r, baseUnit: i, decimals: o } = Py[t];
  if (!hd.test(e) || n === "base") return `${e} ${i}`;
  const s = `${$y(e, o)} ${r}`;
  return n === "symbol" ? s : `${s} (${e} ${i})`;
}
const Lk = 253402300799n;
function Hk(e) {
  if (!hd.test(e) || e.length > 12 || BigInt(e) > Lk) return null;
  const t = new Date(Number(e) * 1e3).toISOString(), n = t.slice(17, 19);
  return `${t.slice(0, 10)} ${t.slice(11, 16)}${n === "00" ? "" : `:${n}`} UTC`;
}
const Ks = 8, Fs = 6, hf = 28;
function wf(e, t) {
  if (!t || e.length <= Ks + Fs + 2) {
    const r = se("span", "review-mono");
    return Re(r, e), r;
  }
  const n = se("button", "review-mono review-elided");
  return n.type = "button", n.setAttribute("aria-expanded", "false"), n.title = e, Re(n, `${e.slice(0, Ks)}…${e.slice(-Fs)}`), n.addEventListener("click", () => {
    n.getAttribute("aria-expanded") !== "true" && (n.setAttribute("aria-expanded", "true"), Re(n, e));
  }), n;
}
function se(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
const Nk = "http://www.w3.org/2000/svg";
function No(e, t) {
  const n = document.createElementNS(Nk, e);
  for (const [r, i] of Object.entries(t)) n.setAttribute(r, i);
  return n;
}
function yf() {
  const e = No("svg", {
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
    No("path", { d: "M10.3 3.9 2.4 17.5A2 2 0 0 0 4.1 20.5h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" }),
    No("path", { d: "M12 9v4.5" }),
    No("path", { d: "M12 17h.01" })
  ), e;
}
function Uk(e) {
  if (!e.notes?.length) return null;
  const t = se("span", "review-notes");
  for (const n of e.notes) {
    const r = se("span", "review-note");
    typeof n == "string" ? ve(r, n) : ve(r, n.key, { count: n.count }), t.append(r);
  }
  return t;
}
function tc(e, t = "review-label") {
  const n = se(e.heading ? "p" : "span", t), r = {
    ...e.index === void 0 ? {} : { index: e.index },
    ...e.name === void 0 ? {} : { name: e.name }
  };
  return ve(n, e.label, Object.keys(r).length > 0 ? r : void 0), n;
}
function Dk(e, t) {
  const n = se("button", "review-copy");
  return n.type = "button", ve(n, "review.copy"), n.addEventListener("click", () => {
    const r = () => {
      window.getSelection()?.selectAllChildren(e), ve(n, "review.copySelected");
    };
    let i;
    try {
      i = navigator.clipboard.writeText(t);
    } catch {
      r();
      return;
    }
    i.then(() => ve(n, "review.copied"), r);
  }), n;
}
function Uo(e, t = !1) {
  if (e.heading) return tc(e, "review-subheading");
  const n = se("div", e.raw ? "review-field review-field-raw" : "review-field"), r = Uk(e);
  if (e.raw) {
    const c = se("div", "review-raw-head"), l = se("pre", "review-raw");
    return Re(l, e.value), c.append(tc(e)), r && c.append(r), c.append(Dk(l, e.value)), n.append(c, l), n;
  }
  const i = se("div", "review-value"), o = e.decimals !== void 0 && hd.test(e.value) ? $y(e.value, e.decimals) : null, s = e.time ? Hk(e.value) : null, a = t && e.shownAs ? 0 : e.native ? pf(e.value, e.native, e.unit).length : o !== null || e.time ? hf + 1 : t && e.elide && e.value.length > Ks + Fs + 2 ? Ks + Fs + 1 : e.value.length;
  if (t && e.to === void 0 && a + (e.secondary?.length ?? 0) <= hf && n.classList.add("review-field-inline"), t && e.shownAs) {
    const c = se("span", "review-word");
    ve(c, e.shownAs), i.append(c);
  } else if (e.native) {
    const c = se("span", "review-mono");
    Re(c, pf(e.value, e.native, e.unit)), i.append(c);
  } else if (o !== null) {
    const c = se("span", "review-mono");
    Re(c, o);
    const l = se("span", "review-exact");
    ve(l, "review.amount.baseUnitsDecimals", { value: e.value, count: e.decimals }), i.append(c, l);
  } else if (e.time) {
    const c = se("span", "review-mono");
    Re(c, s ?? e.value);
    const l = se("span", "review-exact");
    s === null ? ve(l, "review.time.noDate") : ve(l, "review.time.raw", { value: e.value }), i.append(c, l);
  } else
    i.append(wf(e.value, t && e.elide === !0));
  if (e.secondary !== void 0) {
    const c = se("span", "review-mono review-secondary");
    Re(c, e.secondary), i.append(c);
  }
  if (e.to !== void 0) {
    const c = se("span", "review-arrow");
    Re(c, "→"), i.append(c, wf(e.to, t));
  }
  return r && i.append(r), n.append(tc(e), i), n;
}
function gf(e, t, n) {
  const r = se("section", "review-group"), i = se("h2", "review-group-title");
  return ve(i, e, t === void 0 ? void 0 : { index: t }), r.append(i, ...n), r;
}
function zk(e, t, n = {}) {
  Re(e, "");
  const r = se("div", "review"), i = se("div", "review-heading"), o = se("p", "review-kind");
  if (ve(o, t.kind), i.append(o), n.session) {
    const d = se("p", "review-session"), u = se("span", "review-session-label");
    ve(u, "context.session");
    const f = se("span", "review-session-value");
    Re(f, n.session), d.append(u, f), i.append(d);
  }
  r.append(i);
  for (const d of t.warnings ?? []) {
    const u = se("p", "review-warning"), f = se("span", "review-warning-text");
    ve(f, d), u.append(yf(), f), r.append(u);
  }
  if (t.undecoded) {
    const d = se("p", "review-notice"), u = se("span", "review-notice-text");
    ve(u, "sign.blindNotice"), d.append(yf(), u), r.append(d);
  }
  const s = se("div", "review-summary");
  s.append(...t.summary.map((d) => Uo(d, !0)), Uo(t.signer, !0)), r.append(s);
  const a = se("details", "review-details"), c = se("summary", "review-details-toggle");
  ve(c, "review.details");
  const l = se("div", "review-details-body");
  t.details.forEach((d, u) => {
    const f = d.fields.map((p) => Uo(p));
    l.append(gf(d.title, d.index, u === 0 ? [Uo(t.signer), ...f] : f));
  }), n.rows && l.append(gf("review.group.request", void 0, [n.rows])), a.append(c, l), r.append(a), e.append(r);
}
function Pe(e) {
  throw new Error(`signing review is malformed: ${e}`);
}
function js(e, t, n) {
  (typeof e != "object" || e === null || Array.isArray(e)) && Pe(`${n} must be an object`);
  const r = e;
  for (const i of Object.keys(r)) t.includes(i) || Pe(`${n}.${i} is not a review field`);
  return r;
}
function ur(e, t, n) {
  return (!$k(e) || !e.startsWith(`${t}.`)) && Pe(`${n} must be a ${t} translation key`), e;
}
function Wc(e, t) {
  if (e !== void 0)
    return (typeof e != "number" || !Number.isSafeInteger(e) || e < 0) && Pe(`${t} must be a non-negative integer`), e;
}
function $i(e, t) {
  return Array.isArray(e) || Pe(`${t} must be a list`), e;
}
const Mk = 4096, Kk = /^[A-Za-z_][A-Za-z0-9_]{0,63} \([a-z][a-z0-9[\]]{0,31}\)$/;
function nc(e, t) {
  const n = js(e, ["label", "index", "name", "value", "native", "unit", "decimals", "time", "to", "secondary", "elide", "shownAs", "notes", "raw", "heading"], t), r = Wc(n.index, `${t}.index`);
  n.name !== void 0 && (typeof n.name != "string" || (n.label === "review.field.typedField" ? n.name.length > Mk : !Kk.test(n.name))) && Pe(`${t}.name is not a valid field name`), typeof n.value != "string" && Pe(`${t}.value must be a string`), n.native !== void 0 && !Object.hasOwn(Py, n.native) && Pe(`${t}.native is not a native currency`), n.unit !== void 0 && (n.native === void 0 || n.unit !== "symbol" && n.unit !== "base") && Pe(`${t}.unit is not a unit of its currency`), n.decimals !== void 0 && (typeof n.decimals != "number" || !Number.isInteger(n.decimals) || n.decimals < 0 || n.decimals > 255 || n.native !== void 0) && Pe(`${t}.decimals must be an encoded decimal count`), n.time !== void 0 && (n.time !== "unix-seconds" || n.native !== void 0 || n.decimals !== void 0) && Pe(`${t}.time is not a time form`), n.to !== void 0 && typeof n.to != "string" && Pe(`${t}.to must be a string`), n.secondary !== void 0 && typeof n.secondary != "string" && Pe(`${t}.secondary must be a string`), n.elide !== void 0 && typeof n.elide != "boolean" && Pe(`${t}.elide must be a boolean`);
  const i = n.shownAs === void 0 ? void 0 : ur(n.shownAs, "review.value", `${t}.shownAs`);
  n.raw !== void 0 && typeof n.raw != "boolean" && Pe(`${t}.raw must be a boolean`), n.heading !== void 0 && typeof n.heading != "boolean" && Pe(`${t}.heading must be a boolean`), n.heading && (n.value !== "" || n.native !== void 0 || n.decimals !== void 0 || n.time !== void 0 || n.notes !== void 0 || n.raw !== void 0 || n.to !== void 0 || n.secondary !== void 0 || n.elide !== void 0 || i !== void 0) && Pe(`${t} is a heading and cannot carry a value`);
  const o = n.notes === void 0 ? void 0 : $i(n.notes, `${t}.notes`).map((s, a) => {
    const c = `${t}.notes[${a}]`;
    if (typeof s == "string") return ur(s, "review.note", c);
    const l = js(s, ["key", "count"], c), d = Wc(l.count, `${c}.count`);
    return d === void 0 && Pe(`${c}.count is required`), { key: ur(l.key, "review.note", `${c}.key`), count: d };
  });
  return {
    label: ur(n.label, "review.field", `${t}.label`),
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
function Oy(e) {
  const t = js(e, ["kind", "signer", "summary", "undecoded", "warnings", "details"], "review");
  typeof t.undecoded != "boolean" && Pe("review.undecoded must be a boolean");
  const n = t.warnings === void 0 ? void 0 : $i(t.warnings, "review.warnings").map((r, i) => ur(r, "review.warning", `review.warnings[${i}]`));
  return {
    kind: ur(t.kind, "review.kind", "review.kind"),
    signer: nc(t.signer, "review.signer"),
    summary: $i(t.summary, "review.summary").map((r, i) => nc(r, `review.summary[${i}]`)),
    undecoded: t.undecoded,
    ...n === void 0 ? {} : { warnings: n },
    details: $i(t.details, "review.details").map((r, i) => {
      const o = `review.details[${i}]`, s = js(r, ["title", "index", "fields"], o), a = Wc(s.index, `${o}.index`);
      return {
        title: ur(s.title, "review.group", `${o}.title`),
        ...a === void 0 ? {} : { index: a },
        fields: $i(s.fields, `${o}.fields`).map((c, l) => nc(c, `${o}.fields[${l}]`))
      };
    })
  };
}
function Ry(e, t = {}) {
  return {
    title: "standardReveal.title",
    subtitle: { text: "" },
    confirmLabel: "standardReveal.confirm",
    standardReveal: e,
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function Fk(e, t) {
  Re(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  if (r.className = "compact-secret-name", Re(r, t.target.name), n.append(r), t.target.fields.length > 1 || t.target.fields.length === 1 && t.target.fields[0] !== "value") {
    const o = document.createElement("div");
    o.className = "compact-fields";
    for (const s of t.target.fields) {
      const a = document.createElement("span");
      a.className = "compact-field-chip", Re(a, s), o.append(a);
    }
    n.append(o);
  }
  e.append(n);
}
let wd = null, yd = 0;
function jk(e) {
  wd = e;
}
function Vs() {
  return Date.now() < yd;
}
function Vk() {
  yd = Date.now() + 150, wd?.("ui.show");
}
function qk() {
  yd = 0, wd?.("ui.hide");
}
function Wk() {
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
function Cy(e) {
  e.querySelectorAll(".dynamic").forEach((t) => t.remove());
}
function be(e) {
  return { text: e };
}
function Oe(e, t) {
  return { key: e, params: t };
}
function J(e, t) {
  if (typeof t == "string") {
    ve(e, t);
    return;
  }
  if ("text" in t) {
    Re(e, t.text);
    return;
  }
  ve(e, t.key, t.params);
}
function oo(e, t, n) {
  const r = Wk();
  return document.body.classList.add("interactive"), document.body.classList.remove("confirming"), document.body.classList.remove("compact-confirm"), Vk(), r.card.classList.remove("confirm-card"), r.card.classList.remove("compact-card"), J(r.title, e), J(r.subtitle, t), n ? J(r.body, n) : Re(r.body, ""), Cy(r.card), r;
}
function Sa() {
  document.body.classList.remove("interactive"), document.body.classList.remove("confirming"), document.body.classList.remove("compact-confirm");
  const e = document.getElementById("page")?.querySelector(".card");
  e && (e.classList.remove("confirm-card"), e.classList.remove("compact-card"), Cy(e)), qk();
}
function te(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic"), (e.querySelector(".card-scroll") ?? e).append(t);
}
function mf(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic");
  const n = e.querySelector(".card-footer");
  if (!n) throw new Error("sandbox confirmation footer is unavailable");
  n.append(t);
}
function Gk(e) {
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
function Ly(e) {
  const t = document.createElement("div");
  t.className = "confirmation-details";
  for (const n of e.rows) {
    const r = document.createElement("div");
    r.className = "detail-row";
    const i = document.createElement("span");
    i.className = "detail-label", J(i, n.label), r.append(i, Gk(n)), t.append(r);
  }
  return t;
}
function Zk(e, t, n) {
  if (Re(e, ""), e.append(Ly(t)), n) {
    const r = document.createElement("p");
    r.className = "confirmation-note", J(r, n), e.append(r);
  }
}
function ut(e) {
  const t = document.createElement("button");
  return t.type = "button", t.className = "action dynamic", J(t, e), t;
}
function qs(e = be("")) {
  const t = document.createElement("p");
  return t.className = "setup-status dynamic", J(t, e), t;
}
let Do = null;
function Hy() {
  return new Error("operation-superseded");
}
function Yk(e) {
  const t = e.reason;
  return t instanceof Error ? t : Hy();
}
function jt(e) {
  Do?.abort(Hy());
  const t = new AbortController();
  return Do = t, Promise.resolve().then(() => e(t.signal)).finally(() => {
    Do === t && (Do = null);
  });
}
function Fn(e, t, n, r) {
  const i = oo(e.title, e.subtitle, e.review ? void 0 : e.body);
  document.body.classList.add("confirming"), i.card.classList.add("confirm-card"), e.compact && (document.body.classList.add("compact-confirm"), i.card.classList.add("compact-card")), e.standardReveal ? Fk(i.body, e.standardReveal) : e.policyDowngrade ? Ck(i.body, e.policyDowngrade) : e.review ? zk(i.body, e.review, {
    session: e.reviewSession,
    rows: e.details && Ly(e.details)
  }) : e.details && Zk(i.body, e.details, e.body);
  const o = ut(e.confirmLabel), s = e.hideCancel ? null : ut("common.cancel");
  return s && (s.classList.add("secondary"), mf(i.card, s)), mf(i.card, o), o.disabled = !0, new Promise((a, c) => {
    let l = !1, d;
    const u = setTimeout(() => {
      try {
        d = n?.(i.card);
      } catch (w) {
        h(() => c(w));
        return;
      }
      (d?.ready ?? Promise.resolve()).then(
        () => {
          !l && !t.aborted && (o.disabled = !1);
        },
        (w) => h(() => c(w))
      );
    }, 500), f = () => {
      h(() => c(Yk(t)));
    }, p = (y) => {
      y.key === "Escape" && h(() => c(new Error("operation-cancelled")));
    }, h = (y) => {
      l || (l = !0, clearTimeout(u), d?.dispose(), t.removeEventListener("abort", f), e.hideCancel && typeof window < "u" && typeof window.removeEventListener == "function" && window.removeEventListener("keydown", p), Sa(), y());
    };
    if (t.aborted) {
      f();
      return;
    }
    t.addEventListener("abort", f, { once: !0 }), e.hideCancel && typeof window < "u" && typeof window.addEventListener == "function" && window.addEventListener("keydown", p), o.addEventListener("click", () => {
      if (o.disabled) return;
      o.disabled = !0, s && (s.disabled = !0);
      let y;
      try {
        d?.assertCurrent(), y = r ? r() : Promise.resolve();
      } catch (w) {
        h(() => c(w));
        return;
      }
      y.then(
        () => h(a),
        (w) => h(() => c(w))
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
function Ws(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function Xk(e) {
  return new Promise((t, n) => {
    const r = () => n(Ws(e));
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function bf(e) {
  if (e?.aborted) throw Ws(e);
}
async function Ny(e) {
  const t = ud(e.wrapMeta), n = ma(t.wrapMeta);
  let r;
  try {
    const i = await Promise.race([
      Aa(n, e.currentRpId, e.abortSignal).then(
        (o) => {
          if (e.abortSignal?.aborted)
            throw o.prfOutput.fill(0), Ws(e.abortSignal);
          return o;
        },
        (o) => {
          throw e.abortSignal?.aborted ? Ws(e.abortSignal) : o;
        }
      ),
      ...e.abortSignal ? [Xk(e.abortSignal)] : []
    ]);
    return r = i.prfOutput, await Uy({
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
async function Uy(e) {
  const t = ud(e.wrapMeta);
  let n;
  try {
    bf(e.abortSignal), n = await Jw(t.wrapMeta, {
      kind: "passkey",
      prfOutput: e.assertion.prfOutput,
      prfSalt: e.assertion.prfSalt
    }), bf(e.abortSignal);
    const r = xy({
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
function Jk(e) {
  if (typeof e != "object" || e === null)
    throw new A("invalid_payload", "request payload must be an object");
  return e;
}
function Qk(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new A("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function vf(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new A("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function eE(e) {
  const t = Jk(e), n = t.kind === "keypair" ? "keypair" : t.kind === "static" ? "static" : null;
  if (!n) throw new A("invalid_payload", "kind must be static or keypair");
  const r = vf(t.name, "name");
  if (t.rootMetadata !== void 0) throw new A("invalid_payload", "seal cannot set vault root metadata");
  const i = Qk(t.wrapMeta, "wrapMeta");
  if (n === "static") {
    if (t.curve !== void 0) throw new A("invalid_payload", "static seal cannot carry a curve");
    if (t.inputMode !== "parent-value")
      throw new A("invalid_payload", "static seal inputMode must be parent-value");
    return {
      name: r,
      kind: "static",
      inputMode: "parent-value",
      value: vf(t.value, "value"),
      wrapMeta: i
    };
  }
  if (t.inputMode !== void 0)
    throw new A("invalid_payload", "keypair seal is generate-only and does not accept inputMode");
  if (t.value !== void 0)
    throw new A("invalid_payload", "keypair seal cannot accept parent-provided private key material");
  let o;
  try {
    o = hi(t.curve);
  } catch {
    throw new A("invalid_payload", "unsupported signing curve");
  }
  return {
    name: r,
    kind: "keypair",
    ...t.curve !== void 0 ? { curve: o } : {},
    wrapMeta: i
  };
}
function Jn(e) {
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
const tE = 512, Dy = "avibe-vault-signed-context-replay:v2", nE = "avibe-vault-signed-context-replay:v2", rE = "avibe-vault-signed-context-replay:v2", kt = /* @__PURE__ */ new Map();
let xf = !1, Oi = null;
function mt(e) {
  return typeof e == "object" && e !== null;
}
function nn(e, t) {
  if (typeof e != "string" || e.length === 0) throw new A("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function ki(e, t) {
  if (e !== void 0) {
    if (typeof e != "string") throw new A("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function rc(e, t) {
  if (e !== void 0) {
    if (!Array.isArray(e) || !e.every((n) => typeof n == "string"))
      throw new A("invalid_payload", `${t} must be a string array`);
    return e;
  }
}
function iE(e, t) {
  if (e !== "static" && e !== "keypair") throw new A("invalid_payload", `${t} must be static or keypair`);
  return e;
}
function oE(e) {
  if (e !== "agent-deliver" && e !== "sign" && e !== "reveal")
    throw new A("invalid_payload", "context purpose is invalid");
  return e;
}
function Gc(e, t) {
  if (typeof e != "number" || !Number.isSafeInteger(e) || e < 0)
    throw new A("invalid_payload", `${t} must be a non-negative integer`);
  return e;
}
function sE(e, t) {
  if (!Array.isArray(e) || e.length < 16 || e.length > 128 || !e.every((n) => Number.isInteger(n) && n >= 0 && n <= 255))
    throw new A("invalid_payload", `${t} must contain 16..128 byte integers`);
  return e;
}
function gd(e, t) {
  if (!mt(e)) throw new A(t, "agent delivery context.release must be an object");
  return {
    name: nn(e.name, "context.release.name"),
    ttlSecs: Gc(e.ttlSecs, "context.release.ttlSecs"),
    approvalNonce: sE(e.approvalNonce, "context.release.approvalNonce"),
    approvalExpiresAtUnix: Gc(e.approvalExpiresAtUnix, "context.release.approvalExpiresAtUnix"),
    operationHash: nn(e.operationHash, "context.release.operationHash")
  };
}
function ye(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(ye).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${ye(t[n])}`).join(",")}}`;
}
function md(e) {
  const t = mt(e) ? e : null;
  if (!t) throw new A("invalid_payload", "context must be an object");
  if (t.v !== 2) throw new A("invalid_payload", "context version must be 2");
  const n = oE(t.purpose);
  nn(t.requestId, "context.requestId"), t.grantId !== void 0 && ki(t.grantId, "context.grantId");
  const r = mt(t.display) ? t.display : null;
  if (!r) throw new A("invalid_payload", "context.display must be an object");
  if (!Array.isArray(r.secrets) || r.secrets.length === 0)
    throw new A("invalid_payload", "context.display.secrets must be a non-empty array");
  r.secrets.forEach((c, l) => {
    if (!mt(c)) throw new A("invalid_payload", `context.display.secrets[${l}] must be an object`);
    nn(c.name, `context.display.secrets[${l}].name`), iE(c.kind, `context.display.secrets[${l}].kind`);
  }), r.sessionLabel !== void 0 && ki(r.sessionLabel, "context.display.sessionLabel"), r.command !== void 0 && ki(r.command, "context.display.command"), r.egress !== void 0 && ki(r.egress, "context.display.egress");
  const i = r.source;
  if (i !== void 0) {
    if (!mt(i)) throw new A("invalid_payload", "context.display.source must be an object");
    i.env !== void 0 && rc(i.env, "context.display.source.env"), i.tags !== void 0 && rc(i.tags, "context.display.source.tags"), i.skills !== void 0 && rc(i.skills, "context.display.source.skills");
  }
  r.grantTtlSeconds !== void 0 && Gc(r.grantTtlSeconds, "context.display.grantTtlSeconds");
  const o = mt(t.signature) ? t.signature : null;
  if (!o) throw new A("invalid_payload", "context.signature must be an object");
  if (o.alg !== "ed25519") throw new A("invalid_payload", "context signature alg must be ed25519");
  nn(o.keyId, "context.signature.keyId"), nn(o.value, "context.signature.value");
  const s = t.agent;
  if (s !== void 0) {
    if (!mt(s)) throw new A("invalid_payload", "context.agent must be an object");
    const c = mt(s.publicKey) ? s.publicKey : null;
    if (!c) throw new A("invalid_payload", "context.agent.publicKey must be an object");
    nn(c.public_key, "context.agent.publicKey.public_key"), c.fingerprint !== void 0 && ki(c.fingerprint, "context.agent.publicKey.fingerprint"), nn(s.fingerprint, "context.agent.fingerprint");
  }
  const a = t.release;
  if (n === "agent-deliver") {
    const c = gd(a, "invalid_payload");
    if (r.grantTtlSeconds === void 0)
      throw new A("invalid_payload", "agent delivery context must display its release TTL");
    if (r.grantTtlSeconds !== c.ttlSecs)
      throw new A("invalid_payload", "signed release TTL does not match display TTL");
  } else if (a !== void 0 && !mt(a))
    throw new A("invalid_payload", "context.release must be an object");
  return nn(t.expiresAt, "context.expiresAt"), t;
}
function _a(e) {
  const { signature: t, ...n } = e;
  return ye(n);
}
function bd(e) {
  if (e.context.purpose !== e.expectedPurpose)
    throw new A("invalid_context", `${e.expectedPurpose} context has the wrong purpose`);
  if (!e.context.display.secrets.some(
    (n) => n.name === e.secret.name && n.kind === e.secret.kind
  )) {
    const n = e.secret.kind === "keypair" ? "key" : "secret";
    throw new A("invalid_context", `${e.expectedPurpose} context does not cover the requested ${n}`);
  }
}
function Gs(e) {
  if (e.expectedPurpose && e.context.purpose !== e.expectedPurpose)
    throw new A("invalid_context", "signed context purpose does not match operation");
  const t = e.now ?? Date.now(), n = Date.parse(e.context.expiresAt);
  if (!Number.isFinite(n) || n <= t)
    throw new A("context_expired", "signed context is expired", !0);
  if (!j2({
    rootMetadata: e.rootMetadata,
    keyId: e.context.signature.keyId,
    signature: e.context.signature.value,
    message: _a(e.context)
  })) throw new A("invalid_context_signature", "signed context signature is invalid");
  if (e.context.purpose === "agent-deliver" && gd(e.context.release, "invalid_context").approvalExpiresAtUnix * 1e3 <= t)
    throw new A("context_expired", "signed release approval is expired", !0);
}
function vd(e) {
  for (const [t, n] of kt)
    n <= e && kt.delete(t);
}
function aE() {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}
function oi() {
  return typeof window < "u";
}
function xd() {
  return new A("context_replay_state_unavailable", "signed context replay state is unavailable", !0);
}
function zy(e) {
  const t = aE();
  if (!t && e && oi()) throw xd();
  return t;
}
function My(e, t) {
  const n = /* @__PURE__ */ new Map();
  if (!mt(e) || e.version !== 2 || !Array.isArray(e.entries)) return n;
  for (const r of e.entries) {
    if (!Array.isArray(r) || r.length !== 2) continue;
    const [i, o] = r;
    typeof i != "string" || i.length === 0 || typeof o != "number" || !Number.isFinite(o) || o > t && n.set(i, Math.max(n.get(i) ?? 0, o));
  }
  return n;
}
function kd(e = Date.now(), t = !1) {
  vd(e);
  const n = zy(t);
  if (n)
    try {
      n.setItem(Dy, JSON.stringify({ version: 2, entries: [...kt] }));
    } catch {
      if (t && oi()) throw xd();
    }
}
function Ky(e, t = Date.now(), n = !0) {
  for (const [r, i] of e)
    i > t && kt.set(r, Math.max(kt.get(r) ?? 0, i));
  n && kd(t);
}
function Ed() {
  if (!(Oi || typeof BroadcastChannel > "u"))
    try {
      Oi = new BroadcastChannel(nE), Oi.addEventListener("message", (e) => {
        const t = mt(e.data) ? e.data : null;
        !t || t.type !== "signed-context-consumed" || Ky(My({ version: 2, entries: t.entries }, Date.now()));
      });
    } catch {
      Oi = null;
    }
}
function cE(e = Date.now()) {
  xf || (Ed(), Fy(e, oi()), xf = !0);
}
function Fy(e = Date.now(), t = !1) {
  Ed();
  const n = zy(t);
  if (n)
    try {
      Ky(My(JSON.parse(n.getItem(Dy) ?? "null"), e), e, !1), vd(e);
    } catch {
      if (t && oi()) throw xd();
      kd(e);
    }
}
function lE(e) {
  Ed();
  try {
    Oi?.postMessage({ type: "signed-context-consumed", entries: e });
  } catch {
  }
}
function dE() {
  const t = globalThis.navigator?.locks;
  return !t || typeof t != "object" || typeof t.request != "function" ? null : t;
}
async function uE(e) {
  const t = dE();
  if (t) return await t.request(rE, { mode: "exclusive" }, e);
  if (typeof window < "u")
    throw new A("context_replay_lock_unavailable", "signed context replay lock is unavailable", !0);
  return await e();
}
function jy(e, t) {
  cE(t);
  const n = /* @__PURE__ */ new Map();
  for (const r of e) {
    const i = Date.parse(r.expiresAt);
    if (!Number.isFinite(i) || i <= t)
      throw new A("context_expired", "signed context is expired", !0);
    n.set(r.requestId, Math.max(n.get(r.requestId) ?? 0, i));
  }
  vd(t);
  for (const r of n.keys())
    if (kt.has(r))
      throw new A("context_replayed", "signed context requestId was already used", !0);
  if (kt.size + n.size > tE)
    throw new A("context_replay_cache_full", "signed context replay cache is full", !0);
  return n;
}
function si(e, t = Date.now()) {
  jy(e, t);
}
async function Wi(e, t = Date.now()) {
  const n = [...e];
  await uE(() => {
    Fy(t, oi());
    const r = jy(n, t), i = /* @__PURE__ */ new Map();
    for (const o of r.keys()) i.set(o, kt.get(o));
    for (const [o, s] of r) kt.set(o, s);
    try {
      kd(t, oi());
    } catch (o) {
      for (const [s, a] of i)
        a === void 0 ? kt.delete(s) : kt.set(s, a);
      throw o;
    }
    lE([...r]);
  });
}
async function fE(e, t) {
  if (e.purpose !== "agent-deliver") throw new A("invalid_context", "context is not an agent delivery");
  if (!e.grantId) throw new A("invalid_context", "agent delivery context is missing grantId");
  const n = gd(e.release, "invalid_context");
  if (n.name !== t) throw new A("invalid_context", "signed release name does not match release item");
  if (e.display.grantTtlSeconds === void 0 || e.display.grantTtlSeconds !== n.ttlSecs)
    throw new A("invalid_context", "signed release TTL does not match display TTL");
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
function pE(e) {
  if (!e.agent) throw new A("invalid_context", "agent delivery context is missing agent key");
  if (e.agent.publicKey.fingerprint && e.agent.publicKey.fingerprint !== e.agent.fingerprint)
    throw new A("invalid_context", "agent public key fingerprint mismatch");
  return { ...e.agent.publicKey, fingerprint: e.agent.fingerprint };
}
async function hE(e) {
  const t = e.map((n) => _a(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(ye(t))));
}
function kf(e) {
  return ye(e.display);
}
const wE = "1.2.3";
let yt = class Zc extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof Zc ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof Zc && n.cause.docsPath || n.docsPath, o = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...i ? [`Docs: https://abitype.dev${i}`] : [],
      ...r ? [`Details: ${r}`] : [],
      `Version: abitype@${wE}`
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
function pn(e, t) {
  return e.exec(t)?.groups;
}
const Vy = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, qy = /^u?int(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/, Wy = /^\(.+?\).*?$/, Ef = /^tuple(?<array>(\[(\d*)\])*)$/;
function Yc(e) {
  let t = e.type;
  if (Ef.test(e.type) && "components" in e) {
    t = "(";
    const n = e.components.length;
    for (let i = 0; i < n; i++) {
      const o = e.components[i];
      t += Yc(o), i < n - 1 && (t += ", ");
    }
    const r = pn(Ef, e.type);
    return t += `)${r?.array || ""}`, Yc({
      ...e,
      type: t
    });
  }
  return "indexed" in e && e.indexed && (t = `${t} indexed`), e.name ? `${t} ${e.name}` : t;
}
function Ei(e) {
  let t = "";
  const n = e.length;
  for (let r = 0; r < n; r++) {
    const i = e[r];
    t += Yc(i), r !== n - 1 && (t += ", ");
  }
  return t;
}
function yE(e) {
  return e.type === "function" ? `function ${e.name}(${Ei(e.inputs)})${e.stateMutability && e.stateMutability !== "nonpayable" ? ` ${e.stateMutability}` : ""}${e.outputs?.length ? ` returns (${Ei(e.outputs)})` : ""}` : e.type === "event" ? `event ${e.name}(${Ei(e.inputs)})` : e.type === "error" ? `error ${e.name}(${Ei(e.inputs)})` : e.type === "constructor" ? `constructor(${Ei(e.inputs)})${e.stateMutability === "payable" ? " payable" : ""}` : e.type === "fallback" ? `fallback() external${e.stateMutability === "payable" ? " payable" : ""}` : "receive() external payable";
}
const Gy = /^error (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function gE(e) {
  return Gy.test(e);
}
function mE(e) {
  return pn(Gy, e);
}
const Zy = /^event (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function bE(e) {
  return Zy.test(e);
}
function vE(e) {
  return pn(Zy, e);
}
const Yy = /^function (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)(?: (?<scope>external|public{1}))?(?: (?<stateMutability>pure|view|nonpayable|payable{1}))?(?: returns\s?\((?<returns>.*?)\))?$/;
function xE(e) {
  return Yy.test(e);
}
function kE(e) {
  return pn(Yy, e);
}
const Xy = /^struct (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*) \{(?<properties>.*?)\}$/;
function Jy(e) {
  return Xy.test(e);
}
function EE(e) {
  return pn(Xy, e);
}
const Qy = /^constructor\((?<parameters>.*?)\)(?:\s(?<stateMutability>payable{1}))?$/;
function AE(e) {
  return Qy.test(e);
}
function SE(e) {
  return pn(Qy, e);
}
const eg = /^fallback\(\) external(?:\s(?<stateMutability>payable{1}))?$/;
function _E(e) {
  return eg.test(e);
}
function IE(e) {
  return pn(eg, e);
}
const TE = /^receive\(\) external payable$/;
function BE(e) {
  return TE.test(e);
}
const PE = /* @__PURE__ */ new Set(["indexed"]), Xc = /* @__PURE__ */ new Set([
  "calldata",
  "memory",
  "storage"
]);
class $E extends yt {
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
class OE extends yt {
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
class RE extends yt {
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
class CE extends yt {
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
class LE extends yt {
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
class HE extends yt {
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
class NE extends yt {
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
class yi extends yt {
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
class UE extends yt {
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
class DE extends yt {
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
class zE extends yt {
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
class ME extends yt {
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
function KE(e, t, n) {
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
const ic = /* @__PURE__ */ new Map([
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
function FE(e, t = {}) {
  if (xE(e))
    return jE(e, t);
  if (bE(e))
    return VE(e, t);
  if (gE(e))
    return qE(e, t);
  if (AE(e))
    return WE(e, t);
  if (_E(e))
    return GE(e);
  if (BE(e))
    return {
      type: "receive",
      stateMutability: "payable"
    };
  throw new UE({ signature: e });
}
function jE(e, t = {}) {
  const n = kE(e);
  if (!n)
    throw new yi({ signature: e, type: "function" });
  const r = vt(n.parameters), i = [], o = r.length;
  for (let a = 0; a < o; a++)
    i.push(br(r[a], {
      modifiers: Xc,
      structs: t,
      type: "function"
    }));
  const s = [];
  if (n.returns) {
    const a = vt(n.returns), c = a.length;
    for (let l = 0; l < c; l++)
      s.push(br(a[l], {
        modifiers: Xc,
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
function VE(e, t = {}) {
  const n = vE(e);
  if (!n)
    throw new yi({ signature: e, type: "event" });
  const r = vt(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(br(r[s], {
      modifiers: PE,
      structs: t,
      type: "event"
    }));
  return { name: n.name, type: "event", inputs: i };
}
function qE(e, t = {}) {
  const n = mE(e);
  if (!n)
    throw new yi({ signature: e, type: "error" });
  const r = vt(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(br(r[s], { structs: t, type: "error" }));
  return { name: n.name, type: "error", inputs: i };
}
function WE(e, t = {}) {
  const n = SE(e);
  if (!n)
    throw new yi({ signature: e, type: "constructor" });
  const r = vt(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(br(r[s], { structs: t, type: "constructor" }));
  return {
    type: "constructor",
    stateMutability: n.stateMutability ?? "nonpayable",
    inputs: i
  };
}
function GE(e) {
  const t = IE(e);
  if (!t)
    throw new yi({ signature: e, type: "fallback" });
  return {
    type: "fallback",
    stateMutability: t.stateMutability ?? "nonpayable"
  };
}
const ZE = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*(?:\spayable)?)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, YE = /^\((?<type>.+?)\)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, XE = /^u?int$/;
function br(e, t) {
  const n = KE(e, t?.type, t?.structs);
  if (ic.has(n))
    return ic.get(n);
  const r = Wy.test(e), i = pn(r ? YE : ZE, e);
  if (!i)
    throw new RE({ param: e });
  if (i.name && QE(i.name))
    throw new CE({ param: e, name: i.name });
  const o = i.name ? { name: i.name } : {}, s = i.modifier === "indexed" ? { indexed: !0 } : {}, a = t?.structs ?? {};
  let c, l = {};
  if (r) {
    c = "tuple";
    const u = vt(i.type), f = [], p = u.length;
    for (let h = 0; h < p; h++)
      f.push(br(u[h], { structs: a }));
    l = { components: f };
  } else if (i.type in a)
    c = "tuple", l = { components: a[i.type] };
  else if (XE.test(i.type))
    c = `${i.type}256`;
  else if (i.type === "address payable")
    c = "address";
  else if (c = i.type, t?.type !== "struct" && !tg(c))
    throw new OE({ type: c });
  if (i.modifier) {
    if (!t?.modifiers?.has?.(i.modifier))
      throw new LE({
        param: e,
        type: t?.type,
        modifier: i.modifier
      });
    if (Xc.has(i.modifier) && !eA(c, !!i.array))
      throw new HE({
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
  return ic.set(n, d), d;
}
function vt(e, t = [], n = "", r = 0) {
  const i = e.trim().length;
  for (let o = 0; o < i; o++) {
    const s = e[o], a = e.slice(o + 1);
    switch (s) {
      case ",":
        return r === 0 ? vt(a, [...t, n.trim()]) : vt(a, t, `${n}${s}`, r);
      case "(":
        return vt(a, t, `${n}${s}`, r + 1);
      case ")":
        return vt(a, t, `${n}${s}`, r - 1);
      default:
        return vt(a, t, `${n}${s}`, r);
    }
  }
  if (n === "")
    return t;
  if (r !== 0)
    throw new ME({ current: n, depth: r });
  return t.push(n.trim()), t;
}
function tg(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || Vy.test(e) || qy.test(e);
}
const JE = /^(?:after|alias|anonymous|apply|auto|byte|calldata|case|catch|constant|copyof|default|defined|error|event|external|false|final|function|immutable|implements|in|indexed|inline|internal|let|mapping|match|memory|mutable|null|of|override|partial|private|promise|public|pure|reference|relocatable|return|returns|sizeof|static|storage|struct|super|supports|switch|this|true|try|typedef|typeof|var|view|virtual)$/;
function QE(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || e === "tuple" || Vy.test(e) || qy.test(e) || JE.test(e);
}
function eA(e, t) {
  return t || e === "bytes" || e === "string" || e === "tuple";
}
function tA(e) {
  const t = {}, n = e.length;
  for (let s = 0; s < n; s++) {
    const a = e[s];
    if (!Jy(a))
      continue;
    const c = EE(a);
    if (!c)
      throw new yi({ signature: a, type: "struct" });
    const l = c.properties.split(";"), d = [], u = l.length;
    for (let f = 0; f < u; f++) {
      const h = l[f].trim();
      if (!h)
        continue;
      const y = br(h, {
        type: "struct"
      });
      d.push(y);
    }
    if (!d.length)
      throw new DE({ signature: a });
    t[c.name] = d;
  }
  const r = {}, i = Object.entries(t), o = i.length;
  for (let s = 0; s < o; s++) {
    const [a, c] = i[s];
    r[a] = ng(c, t);
  }
  return r;
}
const nA = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*)(?<array>(?:\[\d*?\])+?)?$/;
function ng(e = [], t = {}, n = /* @__PURE__ */ new Set()) {
  const r = [], i = e.length;
  for (let o = 0; o < i; o++) {
    const s = e[o];
    if (Wy.test(s.type))
      r.push(s);
    else {
      const c = pn(nA, s.type);
      if (!c?.type)
        throw new NE({ abiParameter: s });
      const { array: l, type: d } = c;
      if (d in t) {
        if (n.has(d))
          throw new zE({ type: d });
        r.push({
          ...s,
          type: `tuple${l ?? ""}`,
          components: ng(t[d], t, /* @__PURE__ */ new Set([...n, d]))
        });
      } else if (tg(d))
        r.push(s);
      else
        throw new $E({ type: d });
    }
  }
  return r;
}
function rA(e) {
  const t = tA(e), n = [], r = e.length;
  for (let i = 0; i < r; i++) {
    const o = e[i];
    Jy(o) || n.push(FE(o, t));
  }
  return n;
}
function rg(e, { includeName: t = !1 } = {}) {
  return e ? e.map((n) => iA(n, { includeName: t })).join(t ? ", " : ",") : "";
}
function iA(e, { includeName: t }) {
  return e.type.startsWith("tuple") ? `(${rg(e.components, { includeName: t })})${e.type.slice(5)}` : e.type + (t && e.name ? ` ${e.name}` : "");
}
function so(e, { strict: t = !0 } = {}) {
  return !e || typeof e != "string" ? !1 : t ? /^0x[0-9a-fA-F]*$/.test(e) : e.startsWith("0x");
}
function Be(e) {
  return so(e, { strict: !1 }) ? Math.ceil((e.length - 2) / 2) : e.length;
}
const ig = "2.54.6";
let oc = {
  getDocsUrl: ({ docsBaseUrl: e, docsPath: t = "", docsSlug: n }) => t ? `${e ?? "https://viem.sh"}${t}${n ? `#${n}` : ""}` : void 0,
  version: `viem@${ig}`
};
class ee extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof ee ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof ee && n.cause.docsPath || n.docsPath, o = oc.getDocsUrl?.({ ...n, docsPath: i }), s = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...o ? [`Docs: ${o}`] : [],
      ...r ? [`Details: ${r}`] : [],
      ...oc.version ? [`Version: ${oc.version}`] : []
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
    }), this.details = r, this.docsPath = i, this.metaMessages = n.metaMessages, this.name = n.name ?? this.name, this.shortMessage = t, this.version = ig;
  }
  walk(t) {
    return og(this, t);
  }
}
function og(e, t) {
  return t?.(e) ? e : e && typeof e == "object" && "cause" in e && e.cause !== void 0 ? og(e.cause, t) : t ? null : e;
}
class oA extends ee {
  constructor({ data: t, params: n, size: r }) {
    super([`Data size of ${r} bytes is too small for given parameters.`].join(`
`), {
      metaMessages: [
        `Params: (${rg(n, { includeName: !0 })})`,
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
class sA extends ee {
  constructor({ cause: t } = {}) {
    super('Cannot decode zero data ("0x") with ABI parameters.', {
      name: "AbiDecodingZeroDataError",
      cause: t
    });
  }
}
class aA extends ee {
  constructor({ expectedLength: t, givenLength: n, type: r }) {
    super([
      `ABI encoding array length mismatch for type ${r}.`,
      `Expected length: ${t}`,
      `Given length: ${n}`
    ].join(`
`), { name: "AbiEncodingArrayLengthMismatchError" });
  }
}
class cA extends ee {
  constructor({ expectedSize: t, value: n }) {
    super(`Size of bytes "${n}" (bytes${Be(n)}) does not match expected size (bytes${t}).`, { name: "AbiEncodingBytesSizeMismatchError" });
  }
}
class lA extends ee {
  constructor({ expectedLength: t, givenLength: n }) {
    super([
      "ABI encoding params/values length mismatch.",
      `Expected length (params): ${t}`,
      `Given length (values): ${n}`
    ].join(`
`), { name: "AbiEncodingLengthMismatchError" });
  }
}
class dA extends ee {
  constructor({ expectedSize: t, givenSize: n }) {
    super(`Expected bytes${t}, got bytes${n}.`, {
      name: "BytesSizeMismatchError"
    });
  }
}
class uA extends ee {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid encoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiEncodingType" });
  }
}
class fA extends ee {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid decoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiDecodingType" });
  }
}
class pA extends ee {
  constructor(t) {
    super([`Value "${t}" is not a valid array.`].join(`
`), {
      name: "InvalidArrayError"
    });
  }
}
class sg extends ee {
  constructor({ offset: t, position: n, size: r }) {
    super(`Slice ${n === "start" ? "starting" : "ending"} at offset "${t}" is out-of-bounds (size: ${r}).`, { name: "SliceOffsetOutOfBoundsError" });
  }
}
class ag extends ee {
  constructor({ size: t, targetSize: n, type: r }) {
    super(`${r.charAt(0).toUpperCase()}${r.slice(1).toLowerCase()} size (${t}) exceeds padding size (${n}).`, { name: "SizeExceedsPaddingSizeError" });
  }
}
function gi(e, { dir: t, size: n = 32 } = {}) {
  return typeof e == "string" ? jn(e, { dir: t, size: n }) : hA(e, { dir: t, size: n });
}
function jn(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  const r = e.replace("0x", "");
  if (r.length > n * 2)
    throw new ag({
      size: Math.ceil(r.length / 2),
      targetSize: n,
      type: "hex"
    });
  return `0x${r[t === "right" ? "padEnd" : "padStart"](n * 2, "0")}`;
}
function hA(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  if (e.length > n)
    throw new ag({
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
class Ad extends ee {
  constructor({ max: t, min: n, signed: r, size: i, value: o }) {
    super(`Number "${o}" is not in safe ${i ? `${i * 8}-bit ${r ? "signed" : "unsigned"} ` : ""}integer range ${t ? `(${n} to ${t})` : `(above ${n})`}`, { name: "IntegerOutOfRangeError" });
  }
}
class wA extends ee {
  constructor(t) {
    super(`Bytes value "${t}" is not a valid boolean. The bytes array must contain a single byte of either a 0 or 1 value.`, {
      name: "InvalidBytesBooleanError"
    });
  }
}
class yA extends ee {
  constructor({ givenSize: t, maxSize: n }) {
    super(`Size cannot exceed ${n} bytes. Given size: ${t} bytes.`, { name: "SizeOverflowError" });
  }
}
function Gi(e, { dir: t = "left" } = {}) {
  let n = typeof e == "string" ? e.replace("0x", "") : e, r = 0;
  for (let i = 0; i < n.length - 1 && n[t === "left" ? i : n.length - i - 1].toString() === "0"; i++)
    r++;
  return n = t === "left" ? n.slice(r) : n.slice(0, n.length - r), typeof e == "string" ? (n.length === 1 && t === "right" && (n = `${n}0`), `0x${n.length % 2 === 1 ? `0${n}` : n}`) : n;
}
function Wt(e, { size: t }) {
  if (Be(e) > t)
    throw new yA({
      givenSize: Be(e),
      maxSize: t
    });
}
function cg(e, t = {}) {
  const { signed: n } = t;
  t.size && Wt(e, { size: t.size });
  const r = BigInt(e);
  if (!n)
    return r;
  const i = (e.length - 2) / 2, o = (1n << BigInt(i) * 8n - 1n) - 1n;
  return r <= o ? r : r - BigInt(`0x${"f".padStart(i * 2, "f")}`) - 1n;
}
function Sd(e, t = {}) {
  const n = cg(e, t), r = Number(n);
  if (!Number.isSafeInteger(r))
    throw new Ad({
      max: `${Number.MAX_SAFE_INTEGER}`,
      min: `${Number.MIN_SAFE_INTEGER}`,
      signed: t.signed,
      size: t.size,
      value: `${n}n`
    });
  return r;
}
const gA = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function Zi(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? Q(e, t) : typeof e == "string" ? dg(e, t) : typeof e == "boolean" ? lg(e, t) : Qe(e, t);
}
function lg(e, t = {}) {
  const n = `0x${Number(e)}`;
  return typeof t.size == "number" ? (Wt(n, { size: t.size }), gi(n, { size: t.size })) : n;
}
function Qe(e, t = {}) {
  let n = "";
  for (let i = 0; i < e.length; i++)
    n += gA[e[i]];
  const r = `0x${n}`;
  return typeof t.size == "number" ? (Wt(r, { size: t.size }), gi(r, { dir: "right", size: t.size })) : r;
}
function Q(e, t = {}) {
  const { signed: n, size: r } = t, i = BigInt(e);
  let o;
  r ? n ? o = (1n << BigInt(r) * 8n - 1n) - 1n : o = 2n ** (BigInt(r) * 8n) - 1n : typeof e == "number" && (o = BigInt(Number.MAX_SAFE_INTEGER));
  const s = typeof o == "bigint" && n ? -o - 1n : 0;
  if (o && i > o || i < s) {
    const c = typeof e == "bigint" ? "n" : "";
    throw new Ad({
      max: o ? `${o}${c}` : void 0,
      min: `${s}${c}`,
      signed: n,
      size: r,
      value: `${e}${c}`
    });
  }
  const a = `0x${(n && i < 0 ? (1n << BigInt(r * 8)) + BigInt(i) : i).toString(16)}`;
  return r ? gi(a, { size: r }) : a;
}
const mA = /* @__PURE__ */ new TextEncoder();
function dg(e, t = {}) {
  const n = mA.encode(e);
  return Qe(n, t);
}
const bA = /* @__PURE__ */ new TextEncoder();
function _d(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? xA(e, t) : typeof e == "boolean" ? vA(e, t) : so(e) ? Yn(e, t) : ug(e, t);
}
function vA(e, t = {}) {
  const n = new Uint8Array(1);
  return n[0] = Number(e), typeof t.size == "number" ? (Wt(n, { size: t.size }), gi(n, { size: t.size })) : n;
}
const en = {
  zero: 48,
  nine: 57,
  A: 65,
  F: 70,
  a: 97,
  f: 102
};
function Af(e) {
  if (e >= en.zero && e <= en.nine)
    return e - en.zero;
  if (e >= en.A && e <= en.F)
    return e - (en.A - 10);
  if (e >= en.a && e <= en.f)
    return e - (en.a - 10);
}
function Yn(e, t = {}) {
  let n = e;
  t.size && (Wt(n, { size: t.size }), n = gi(n, { dir: "right", size: t.size }));
  let r = n.slice(2);
  r.length % 2 && (r = `0${r}`);
  const i = r.length / 2, o = new Uint8Array(i);
  for (let s = 0, a = 0; s < i; s++) {
    const c = Af(r.charCodeAt(a++)), l = Af(r.charCodeAt(a++));
    if (c === void 0 || l === void 0)
      throw new ee(`Invalid byte sequence ("${r[a - 2]}${r[a - 1]}" in "${r}").`);
    o[s] = c * 16 + l;
  }
  return o;
}
function xA(e, t) {
  const n = Q(e, t);
  return Yn(n);
}
function ug(e, t = {}) {
  const n = bA.encode(e);
  return typeof t.size == "number" ? (Wt(n, { size: t.size }), gi(n, { dir: "right", size: t.size })) : n;
}
const zo = /* @__PURE__ */ BigInt(2 ** 32 - 1), Sf = /* @__PURE__ */ BigInt(32);
function kA(e, t = !1) {
  return t ? { h: Number(e & zo), l: Number(e >> Sf & zo) } : { h: Number(e >> Sf & zo) | 0, l: Number(e & zo) | 0 };
}
function EA(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = kA(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const AA = (e, t, n) => e << n | t >>> 32 - n, SA = (e, t, n) => t << n | e >>> 32 - n, _A = (e, t, n) => t << n - 32 | e >>> 64 - n, IA = (e, t, n) => e << n - 32 | t >>> 64 - n;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function TA(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function _f(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function Yi(e, ...t) {
  if (!TA(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Zs(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function fg(e, t) {
  Yi(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function BA(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function Xi(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function sc(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Ot(e, t) {
  return e << 32 - t | e >>> t;
}
const PA = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function $A(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function OA(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = $A(e[t]);
  return e;
}
const If = PA ? (e) => e : OA;
function RA(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function Id(e) {
  return typeof e == "string" && (e = RA(e)), Yi(e), e;
}
class pg {
}
function hg(e) {
  const t = (r) => e().update(Id(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
const CA = BigInt(0), Ai = BigInt(1), LA = BigInt(2), HA = BigInt(7), NA = BigInt(256), UA = BigInt(113), wg = [], yg = [], gg = [];
for (let e = 0, t = Ai, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], wg.push(2 * (5 * r + n)), yg.push((e + 1) * (e + 2) / 2 % 64);
  let i = CA;
  for (let o = 0; o < 7; o++)
    t = (t << Ai ^ (t >> HA) * UA) % NA, t & LA && (i ^= Ai << (Ai << /* @__PURE__ */ BigInt(o)) - Ai);
  gg.push(i);
}
const mg = EA(gg, !0), DA = mg[0], zA = mg[1], Tf = (e, t, n) => n > 32 ? _A(e, t, n) : AA(e, t, n), Bf = (e, t, n) => n > 32 ? IA(e, t, n) : SA(e, t, n);
function MA(e, t = 24) {
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let s = 0; s < 10; s++)
      n[s] = e[s] ^ e[s + 10] ^ e[s + 20] ^ e[s + 30] ^ e[s + 40];
    for (let s = 0; s < 10; s += 2) {
      const a = (s + 8) % 10, c = (s + 2) % 10, l = n[c], d = n[c + 1], u = Tf(l, d, 1) ^ n[a], f = Bf(l, d, 1) ^ n[a + 1];
      for (let p = 0; p < 50; p += 10)
        e[s + p] ^= u, e[s + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let s = 0; s < 24; s++) {
      const a = yg[s], c = Tf(i, o, a), l = Bf(i, o, a), d = wg[s];
      i = e[d], o = e[d + 1], e[d] = c, e[d + 1] = l;
    }
    for (let s = 0; s < 50; s += 10) {
      for (let a = 0; a < 10; a++)
        n[a] = e[s + a];
      for (let a = 0; a < 10; a++)
        e[s + a] ^= ~n[(a + 2) % 10] & n[(a + 4) % 10];
    }
    e[0] ^= DA[r], e[1] ^= zA[r];
  }
  Xi(n);
}
class Td extends pg {
  // NOTE: we accept arguments in bytes instead of bits here.
  constructor(t, n, r, i = !1, o = 24) {
    if (super(), this.pos = 0, this.posOut = 0, this.finished = !1, this.destroyed = !1, this.enableXOF = !1, this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.rounds = o, _f(r), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = BA(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    If(this.state32), MA(this.state32, this.rounds), If(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    Zs(this), t = Id(t), Yi(t);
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
    Zs(this, !1), Yi(t), this.finish();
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
    return _f(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (fg(t, this), this.finished)
      throw new Error("digest() was already called");
    return this.writeInto(t), this.destroy(), t;
  }
  digest() {
    return this.digestInto(new Uint8Array(this.outputLen));
  }
  destroy() {
    this.destroyed = !0, Xi(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: s } = this;
    return t || (t = new Td(n, r, i, s, o)), t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = s, t.destroyed = this.destroyed, t;
  }
}
const KA = (e, t, n) => hg(() => new Td(t, e, n)), FA = KA(1, 136, 256 / 8);
function Ut(e, t) {
  const n = t || "hex", r = FA(so(e, { strict: !1 }) ? _d(e) : e);
  return n === "bytes" ? r : Zi(r);
}
const jA = (e) => Ut(_d(e));
function VA(e) {
  return jA(e);
}
function qA(e) {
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
const WA = (e) => {
  const t = typeof e == "string" ? e : yE(e);
  return qA(t);
};
function GA(e) {
  return VA(WA(e));
}
class kr extends ee {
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
class bg extends Map {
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
const ac = /* @__PURE__ */ new bg(8192);
function vg(e, t) {
  if (ac.has(`${e}.${t}`))
    return ac.get(`${e}.${t}`);
  const n = e.substring(2).toLowerCase(), r = Ut(ug(n), "bytes"), i = n.split("");
  for (let s = 0; s < 40; s += 2)
    r[s >> 1] >> 4 >= 8 && i[s] && (i[s] = i[s].toUpperCase()), (r[s >> 1] & 15) >= 8 && i[s + 1] && (i[s + 1] = i[s + 1].toUpperCase());
  const o = `0x${i.join("")}`;
  return ac.set(`${e}.${t}`, o), o;
}
const ZA = /^0x[a-fA-F0-9]{40}$/, cc = /* @__PURE__ */ new bg(8192);
function Er(e, t) {
  const { strict: n = !0 } = t ?? {}, r = `${e}.${n}`;
  if (cc.has(r))
    return cc.get(r);
  const i = ZA.test(e) ? e.toLowerCase() === e ? !0 : n ? vg(e) === e : !0 : !1;
  return cc.set(r, i), i;
}
function YA(e) {
  return typeof e[0] == "string" ? St(e) : XA(e);
}
function XA(e) {
  let t = 0;
  for (const i of e)
    t += i.length;
  const n = new Uint8Array(t);
  let r = 0;
  for (const i of e)
    n.set(i, r), r += i.length;
  return n;
}
function St(e) {
  return `0x${e.reduce((t, n) => t + n.replace("0x", ""), "")}`;
}
function Bd(e, t, n, { strict: r } = {}) {
  return so(e, { strict: !1 }) ? Ag(e, t, n, {
    strict: r
  }) : Eg(e, t, n, {
    strict: r
  });
}
function xg(e, t) {
  if (typeof t == "number" && t > 0 && t > Be(e) - 1)
    throw new sg({
      offset: t,
      position: "start",
      size: Be(e)
    });
}
function kg(e, t, n) {
  if (typeof t == "number" && typeof n == "number" && Be(e) !== n - t)
    throw new sg({
      offset: n,
      position: "end",
      size: Be(e)
    });
}
function Eg(e, t, n, { strict: r } = {}) {
  xg(e, t);
  const i = e.slice(t, n);
  return r && kg(i, t, n), i;
}
function Ag(e, t, n, { strict: r } = {}) {
  xg(e, t);
  const i = `0x${e.replace("0x", "").slice((t ?? 0) * 2, (n ?? e.length) * 2)}`;
  return r && kg(i, t, n), i;
}
const JA = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, Sg = /^(u?int)(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/;
function Pd(e, t) {
  if (e.length !== t.length)
    throw new lA({
      expectedLength: e.length,
      givenLength: t.length
    });
  const n = QA({
    params: e,
    values: t
  });
  return Od(n);
}
function QA({ params: e, values: t }) {
  const n = [];
  for (let r = 0; r < e.length; r++)
    n.push($d({ param: e[r], value: t[r] }));
  return n;
}
function $d({ param: e, value: t }) {
  const n = Ia(e.type);
  if (n) {
    const [r, i] = n;
    return tS(t, { length: r, param: { ...e, type: i } });
  }
  if (e.type === "tuple")
    return sS(t, {
      param: e
    });
  if (e.type === "address")
    return eS(t);
  if (e.type === "bool")
    return rS(t);
  if (e.type.startsWith("uint") || e.type.startsWith("int")) {
    const r = e.type.startsWith("int"), [, , i = "256"] = Sg.exec(e.type) ?? [];
    return iS(t, {
      signed: r,
      size: Number(i)
    });
  }
  if (e.type.startsWith("bytes"))
    return nS(t, { param: e });
  if (e.type === "string")
    return oS(t);
  throw new uA(e.type, {
    docsPath: "/docs/contract/encodeAbiParameters"
  });
}
function Od(e) {
  let t = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: s, encoded: a } = e[o];
    s ? t += 32 : t += Be(a);
  }
  const n = [], r = [];
  let i = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: s, encoded: a } = e[o];
    s ? (n.push(Q(t + i, { size: 32 })), r.push(a), i += Be(a)) : n.push(a);
  }
  return St([...n, ...r]);
}
function eS(e) {
  if (!Er(e))
    throw new kr({ address: e });
  return { dynamic: !1, encoded: jn(e.toLowerCase()) };
}
function tS(e, { length: t, param: n }) {
  const r = t === null;
  if (!Array.isArray(e))
    throw new pA(e);
  if (!r && e.length !== t)
    throw new aA({
      expectedLength: t,
      givenLength: e.length,
      type: `${n.type}[${t}]`
    });
  let i = e.length === 0 && Jc(n);
  const o = [];
  for (let s = 0; s < e.length; s++) {
    const a = $d({ param: n, value: e[s] });
    a.dynamic && (i = !0), o.push(a);
  }
  if (r || i) {
    const s = Od(o);
    if (r) {
      const a = Q(o.length, { size: 32 });
      return {
        dynamic: !0,
        encoded: St([a, s])
      };
    }
    if (i)
      return { dynamic: !0, encoded: s };
  }
  return {
    dynamic: !1,
    encoded: St(o.map(({ encoded: s }) => s))
  };
}
function nS(e, { param: t }) {
  const [, n] = t.type.split("bytes"), r = Be(e);
  if (!n) {
    let i = e;
    return r % 32 !== 0 && (i = jn(i, {
      dir: "right",
      size: Math.ceil((e.length - 2) / 2 / 32) * 32
    })), {
      dynamic: !0,
      encoded: St([
        jn(Q(r, { size: 32 })),
        i
      ])
    };
  }
  if (r !== Number.parseInt(n, 10))
    throw new cA({
      expectedSize: Number.parseInt(n, 10),
      value: e
    });
  return { dynamic: !1, encoded: jn(e, { dir: "right" }) };
}
function rS(e) {
  if (typeof e != "boolean")
    throw new ee(`Invalid boolean value: "${e}" (type: ${typeof e}). Expected: \`true\` or \`false\`.`);
  return { dynamic: !1, encoded: jn(lg(e)) };
}
function iS(e, { signed: t, size: n = 256 }) {
  if (typeof n == "number") {
    const r = 2n ** (BigInt(n) - (t ? 1n : 0n)) - 1n, i = t ? -r - 1n : 0n;
    if (e > r || e < i)
      throw new Ad({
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
function oS(e) {
  const t = dg(e), n = Math.ceil(Be(t) / 32), r = [];
  for (let i = 0; i < n; i++)
    r.push(jn(Bd(t, i * 32, (i + 1) * 32), {
      dir: "right"
    }));
  return {
    dynamic: !0,
    encoded: St([
      jn(Q(Be(t), { size: 32 })),
      ...r
    ])
  };
}
function sS(e, { param: t }) {
  let n = !1;
  const r = [];
  for (let i = 0; i < t.components.length; i++) {
    const o = t.components[i], s = Array.isArray(e) ? i : o.name, a = $d({
      param: o,
      value: e[s]
    });
    r.push(a), a.dynamic && (n = !0);
  }
  return {
    dynamic: n,
    encoded: n ? Od(r) : St(r.map(({ encoded: i }) => i))
  };
}
function Ia(e) {
  const t = e.match(/^(.*)\[(\d+)?\]$/);
  return t ? (
    // Return `null` if the array is dynamic.
    [t[2] ? Number(t[2]) : null, t[1]]
  ) : void 0;
}
function Jc(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components.some(Jc);
  const n = Ia(t);
  return n ? Jc({ ...e, type: n[1] }) : !1;
}
const aS = (e) => Bd(GA(e), 0, 4);
class Pf extends ee {
  constructor({ offset: t }) {
    super(`Offset \`${t}\` cannot be negative.`, {
      name: "NegativeOffsetError"
    });
  }
}
class cS extends ee {
  constructor({ length: t, position: n }) {
    super(`Position \`${n}\` is out of bounds (\`0 < position < ${t}\`).`, { name: "PositionOutOfBoundsError" });
  }
}
class lS extends ee {
  constructor({ count: t, limit: n }) {
    super(`Recursive read limit of \`${n}\` exceeded (recursive read count: \`${t}\`).`, { name: "RecursiveReadLimitExceededError" });
  }
}
const dS = {
  bytes: new Uint8Array(),
  dataView: new DataView(new ArrayBuffer(0)),
  position: 0,
  positionReadCount: /* @__PURE__ */ new Map(),
  recursiveReadCount: 0,
  recursiveReadLimit: Number.POSITIVE_INFINITY,
  assertReadLimit() {
    if (this.recursiveReadCount >= this.recursiveReadLimit)
      throw new lS({
        count: this.recursiveReadCount + 1,
        limit: this.recursiveReadLimit
      });
  },
  assertPosition(e) {
    if (e < 0 || e > this.bytes.length - 1)
      throw new cS({
        length: this.bytes.length,
        position: e
      });
  },
  decrementPosition(e) {
    if (e < 0)
      throw new Pf({ offset: e });
    const t = this.position - e;
    this.assertPosition(t), this.position = t;
  },
  getReadCount(e) {
    return this.positionReadCount.get(e || this.position) || 0;
  },
  incrementPosition(e) {
    if (e < 0)
      throw new Pf({ offset: e });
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
function Rd(e, { recursiveReadLimit: t = 8192 } = {}) {
  const n = Object.create(dS);
  return n.bytes = e, n.dataView = new DataView(e.buffer ?? e, e.byteOffset, e.byteLength), n.positionReadCount = /* @__PURE__ */ new Map(), n.recursiveReadLimit = t, n;
}
function uS(e, t = {}) {
  typeof t.size < "u" && Wt(e, { size: t.size });
  const n = Qe(e, t);
  return cg(n, t);
}
function fS(e, t = {}) {
  let n = e;
  if (typeof t.size < "u" && (Wt(n, { size: t.size }), n = Gi(n)), n.length > 1 || n[0] > 1)
    throw new wA(n);
  return !!n[0];
}
function dn(e, t = {}) {
  typeof t.size < "u" && Wt(e, { size: t.size });
  const n = Qe(e, t);
  return Sd(n, t);
}
function pS(e, t = {}) {
  let n = e;
  return typeof t.size < "u" && (Wt(n, { size: t.size }), n = Gi(n, { dir: "right" })), new TextDecoder().decode(n);
}
function hS(e, t) {
  const n = typeof t == "string" ? Yn(t) : t, r = Rd(n);
  if (Be(n) === 0 && e.length > 0)
    throw new sA();
  if (Be(t) && Be(t) < 32)
    throw new oA({
      data: typeof t == "string" ? t : Qe(t),
      params: e,
      size: Be(t)
    });
  let i = 0;
  const o = [];
  for (let s = 0; s < e.length; ++s) {
    const a = e[s];
    i < n.length && r.setPosition(i);
    const [c, l] = Gr(r, a, {
      staticPosition: 0
    });
    i += l, o.push(c);
  }
  return o;
}
function Gr(e, t, { staticPosition: n }) {
  const r = Ia(t.type);
  if (r) {
    const [i, o] = r;
    return yS(e, { ...t, type: o }, { length: i, staticPosition: n });
  }
  if (t.type === "tuple")
    return vS(e, t, { staticPosition: n });
  if (t.type === "address")
    return wS(e);
  if (t.type === "bool")
    return gS(e);
  if (t.type.startsWith("bytes"))
    return mS(e, t, { staticPosition: n });
  if (t.type.startsWith("uint") || t.type.startsWith("int"))
    return bS(e, t);
  if (t.type === "string")
    return xS(e, { staticPosition: n });
  throw new fA(t.type, {
    docsPath: "/docs/contract/decodeAbiParameters"
  });
}
const $f = 32, Qc = 32;
function wS(e) {
  const t = e.readBytes(32);
  return [vg(Qe(Eg(t, -20))), 32];
}
function yS(e, t, { length: n, staticPosition: r }) {
  if (n === null) {
    const s = dn(e.readBytes(Qc)), a = r + s, c = a + $f;
    e.setPosition(a);
    const l = dn(e.readBytes($f)), d = Ji(t);
    let u = 0;
    const f = [];
    for (let p = 0; p < l; ++p) {
      e.setPosition(c + (d ? p * 32 : u));
      const [h, y] = Gr(e, t, {
        staticPosition: c
      });
      u += y, f.push(h), y === 0 && (e.assertReadLimit(), e._touch());
    }
    return e.setPosition(r + 32), [f, 32];
  }
  if (Ji(t)) {
    const s = dn(e.readBytes(Qc)), a = r + s, c = [];
    for (let l = 0; l < n; ++l) {
      e.setPosition(a + l * 32);
      const [d] = Gr(e, t, {
        staticPosition: a
      });
      c.push(d);
    }
    return e.setPosition(r + 32), [c, 32];
  }
  let i = 0;
  const o = [];
  for (let s = 0; s < n; ++s) {
    const [a, c] = Gr(e, t, {
      staticPosition: r + i
    });
    i += c, o.push(a), c === 0 && (e.assertReadLimit(), e._touch());
  }
  return [o, i];
}
function gS(e) {
  return [fS(e.readBytes(32), { size: 32 }), 32];
}
function mS(e, t, { staticPosition: n }) {
  const [r, i] = t.type.split("bytes");
  if (!i) {
    const s = dn(e.readBytes(32));
    e.setPosition(n + s);
    const a = dn(e.readBytes(32));
    if (a === 0)
      return e.setPosition(n + 32), ["0x", 32];
    const c = e.readBytes(a);
    return e.setPosition(n + 32), [Qe(c), 32];
  }
  return [Qe(e.readBytes(Number.parseInt(i, 10), 32)), 32];
}
function bS(e, t) {
  const n = t.type.startsWith("int"), r = Number.parseInt(t.type.split("int")[1] || "256", 10), i = e.readBytes(32);
  return [
    r > 48 ? uS(i, { signed: n }) : dn(i, { signed: n }),
    32
  ];
}
function vS(e, t, { staticPosition: n }) {
  const r = t.components.length === 0 || t.components.some(({ name: s }) => !s), i = r ? [] : {};
  let o = 0;
  if (Ji(t)) {
    const s = dn(e.readBytes(Qc)), a = n + s;
    for (let c = 0; c < t.components.length; ++c) {
      const l = t.components[c];
      e.setPosition(a + o);
      const [d, u] = Gr(e, l, {
        staticPosition: a
      });
      o += u, i[r ? c : l?.name] = d;
    }
    return e.setPosition(n + 32), [i, 32];
  }
  for (let s = 0; s < t.components.length; ++s) {
    const a = t.components[s], [c, l] = Gr(e, a, {
      staticPosition: n
    });
    i[r ? s : a?.name] = c, o += l;
  }
  return [i, o];
}
function xS(e, { staticPosition: t }) {
  const n = dn(e.readBytes(32)), r = t + n;
  e.setPosition(r);
  const i = dn(e.readBytes(32));
  if (i === 0)
    return e.setPosition(t + 32), ["", 32];
  const o = e.readBytes(i, 32), s = pS(Gi(o));
  return e.setPosition(t + 32), [s, 32];
}
function Ji(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components?.some(Ji);
  const n = Ia(e.type);
  return !!(n && Ji({ ...e, type: n[1] }));
}
const kS = (e, t, n) => JSON.stringify(e, (r, i) => typeof i == "bigint" ? i.toString() : i, n), ES = {
  ether: -9,
  wei: 9
};
function AS(e, t) {
  let n = e.toString();
  const r = n.startsWith("-");
  r && (n = n.slice(1)), n = n.padStart(t, "0");
  let [i, o] = [
    n.slice(0, n.length - t),
    n.slice(n.length - t)
  ];
  return o = o.replace(/(0+)$/, ""), `${r ? "-" : ""}${i || "0"}${o ? `.${o}` : ""}`;
}
function el(e, t = "wei") {
  return AS(e, ES[t]);
}
function SS(e) {
  const t = Object.entries(e).map(([r, i]) => i === void 0 || i === !1 ? null : [r, i]).filter(Boolean), n = t.reduce((r, [i]) => Math.max(r, i.length), 0);
  return t.map(([r, i]) => `  ${`${r}:`.padEnd(n + 1)}  ${i}`).join(`
`);
}
class _S extends ee {
  constructor({ transaction: t }) {
    super("Cannot infer a transaction type from provided transaction.", {
      metaMessages: [
        "Provided Transaction:",
        "{",
        SS(t),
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
class IS extends ee {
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
class TS extends ee {
  constructor({ storageKey: t }) {
    super(`Size for storage key "${t}" is invalid. Expected 32 bytes. Got ${Math.floor((t.length - 2) / 2)} bytes.`, { name: "InvalidStorageKeySizeError" });
  }
}
function ai(e, t = "hex") {
  const n = _g(e), r = Rd(new Uint8Array(n.length));
  return n.encode(r), t === "hex" ? Qe(r.bytes) : r.bytes;
}
function _g(e) {
  return Array.isArray(e) ? BS(e.map((t) => _g(t))) : PS(e);
}
function BS(e) {
  const t = e.reduce((i, o) => i + o.length, 0), n = Ig(t);
  return {
    length: t <= 55 ? 1 + t : 1 + n + t,
    encode(i) {
      t <= 55 ? i.pushByte(192 + t) : (i.pushByte(247 + n), n === 1 ? i.pushUint8(t) : n === 2 ? i.pushUint16(t) : n === 3 ? i.pushUint24(t) : i.pushUint32(t));
      for (const { encode: o } of e)
        o(i);
    }
  };
}
function PS(e) {
  const t = typeof e == "string" ? Yn(e) : e, n = Ig(t.length);
  return {
    length: t.length === 1 && t[0] < 128 ? 1 : t.length <= 55 ? 1 + t.length : 1 + n + t.length,
    encode(i) {
      t.length === 1 && t[0] < 128 ? i.pushBytes(t) : t.length <= 55 ? (i.pushByte(128 + t.length), i.pushBytes(t)) : (i.pushByte(183 + n), n === 1 ? i.pushUint8(t.length) : n === 2 ? i.pushUint16(t.length) : n === 3 ? i.pushUint24(t.length) : i.pushUint32(t.length), i.pushBytes(t));
    }
  };
}
function Ig(e) {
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
class Ta extends ee {
  constructor({ cause: t, maxFeePerGas: n } = {}) {
    super(`The fee cap (\`maxFeePerGas\`${n ? ` = ${el(n)} gwei` : ""}) cannot be higher than the maximum allowed value (2^256-1).`, {
      cause: t,
      name: "FeeCapTooHighError"
    });
  }
}
Object.defineProperty(Ta, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max fee per gas higher than 2\^256-1|fee cap higher than 2\^256-1/
});
class Tg extends ee {
  constructor({ cause: t, maxPriorityFeePerGas: n, maxFeePerGas: r } = {}) {
    super([
      `The provided tip (\`maxPriorityFeePerGas\`${n ? ` = ${el(n)} gwei` : ""}) cannot be higher than the fee cap (\`maxFeePerGas\`${r ? ` = ${el(r)} gwei` : ""}).`
    ].join(`
`), {
      cause: t,
      name: "TipAboveFeeCapError"
    });
  }
}
Object.defineProperty(Tg, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max priority fee per gas higher than max fee per gas|tip higher than fee cap/
});
const Cd = 2n ** 256n - 1n;
function Bg(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((o) => Yn(o)) : e.blobs, i = [];
  for (const o of r)
    i.push(Uint8Array.from(t.blobToKzgCommitment(o)));
  return n === "bytes" ? i : i.map((o) => Qe(o));
}
function Pg(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((s) => Yn(s)) : e.blobs, i = typeof e.commitments[0] == "string" ? e.commitments.map((s) => Yn(s)) : e.commitments, o = [];
  for (let s = 0; s < r.length; s++) {
    const a = r[s], c = i[s];
    o.push(Uint8Array.from(t.computeBlobKzgProof(a, c)));
  }
  return n === "bytes" ? o : o.map((s) => Qe(s));
}
function $S(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, l = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + l, a, r);
}
function OS(e, t, n) {
  return e & t ^ ~e & n;
}
function RS(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
class CS extends pg {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = sc(this.buffer);
  }
  update(t) {
    Zs(this), t = Id(t), Yi(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = sc(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Zs(this), fg(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, Xi(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    $S(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = sc(t), c = this.outputLen;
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
const Rn = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), LS = /* @__PURE__ */ Uint32Array.from([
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
]), Cn = /* @__PURE__ */ new Uint32Array(64);
class HS extends CS {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = Rn[0] | 0, this.B = Rn[1] | 0, this.C = Rn[2] | 0, this.D = Rn[3] | 0, this.E = Rn[4] | 0, this.F = Rn[5] | 0, this.G = Rn[6] | 0, this.H = Rn[7] | 0;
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
      Cn[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = Cn[u - 15], p = Cn[u - 2], h = Ot(f, 7) ^ Ot(f, 18) ^ f >>> 3, y = Ot(p, 17) ^ Ot(p, 19) ^ p >>> 10;
      Cn[u] = y + Cn[u - 7] + h + Cn[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: l, H: d } = this;
    for (let u = 0; u < 64; u++) {
      const f = Ot(a, 6) ^ Ot(a, 11) ^ Ot(a, 25), p = d + f + OS(a, c, l) + LS[u] + Cn[u] | 0, y = (Ot(r, 2) ^ Ot(r, 13) ^ Ot(r, 22)) + RS(r, i, o) | 0;
      d = l, l = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, l = l + this.G | 0, d = d + this.H | 0, this.set(r, i, o, s, a, c, l, d);
  }
  roundClean() {
    Xi(Cn);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), Xi(this.buffer);
  }
}
const NS = /* @__PURE__ */ hg(() => new HS()), US = NS;
function DS(e, t) {
  return US(so(e, { strict: !1 }) ? _d(e) : e);
}
function zS(e) {
  const { commitment: t, version: n = 1 } = e, r = e.to ?? (typeof t == "string" ? "hex" : "bytes"), i = DS(t);
  return i.set([n], 0), r === "bytes" ? i : Qe(i);
}
function MS(e) {
  const { commitments: t, version: n } = e, r = e.to ?? (typeof t[0] == "string" ? "hex" : "bytes"), i = [];
  for (const o of t)
    i.push(zS({
      commitment: o,
      to: r,
      version: n
    }));
  return i;
}
const Of = 6, $g = 32, Ld = 4096, Og = $g * Ld, Rf = Og * Of - // terminator byte (0x80).
1 - // zero byte (0x00) appended to each field element.
1 * Ld * Of, Rg = 1;
class KS extends ee {
  constructor({ maxSize: t, size: n }) {
    super("Blob size is too large.", {
      metaMessages: [`Max: ${t} bytes`, `Given: ${n} bytes`],
      name: "BlobSizeTooLargeError"
    });
  }
}
class Cg extends ee {
  constructor() {
    super("Blob data must not be empty.", { name: "EmptyBlobError" });
  }
}
class FS extends ee {
  constructor({ hash: t, size: n }) {
    super(`Versioned hash "${t}" size is invalid.`, {
      metaMessages: ["Expected: 32", `Received: ${n}`],
      name: "InvalidVersionedHashSizeError"
    });
  }
}
class jS extends ee {
  constructor({ hash: t, version: n }) {
    super(`Versioned hash "${t}" version is invalid.`, {
      metaMessages: [
        `Expected: ${Rg}`,
        `Received: ${n}`
      ],
      name: "InvalidVersionedHashVersionError"
    });
  }
}
function VS(e) {
  const t = e.to ?? (typeof e.data == "string" ? "hex" : "bytes"), n = typeof e.data == "string" ? Yn(e.data) : e.data, r = Be(n);
  if (!r)
    throw new Cg();
  if (r > Rf)
    throw new KS({
      maxSize: Rf,
      size: r
    });
  const i = [];
  let o = !0, s = 0;
  for (; o; ) {
    const a = Rd(new Uint8Array(Og));
    let c = 0;
    for (; c < Ld; ) {
      const l = n.slice(s, s + ($g - 1));
      if (a.pushByte(0), a.pushBytes(l), l.length < 31) {
        a.pushByte(128), o = !1;
        break;
      }
      c++, s += 31;
    }
    i.push(a);
  }
  return t === "bytes" ? i.map((a) => a.bytes) : i.map((a) => Qe(a.bytes));
}
function qS(e) {
  const { data: t, kzg: n, to: r } = e, i = e.blobs ?? VS({ data: t, to: r }), o = e.commitments ?? Bg({ blobs: i, kzg: n, to: r }), s = e.proofs ?? Pg({ blobs: i, commitments: o, kzg: n, to: r }), a = [];
  for (let c = 0; c < i.length; c++)
    a.push({
      blob: i[c],
      commitment: o[c],
      proof: s[c]
    });
  return a;
}
function WS(e) {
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
  throw new _S({ transaction: e });
}
class Ba extends ee {
  constructor({ chainId: t }) {
    super(typeof t == "number" ? `Chain ID "${t}" is invalid.` : "Chain ID is invalid.", { name: "InvalidChainIdError" });
  }
}
function GS(e) {
  const { authorizationList: t } = e;
  if (t)
    for (const n of t) {
      const { chainId: r } = n, i = n.address;
      if (!Er(i))
        throw new kr({ address: i });
      if (r < 0)
        throw new Ba({ chainId: r });
    }
  Hd(e);
}
function ZS(e) {
  const { blobVersionedHashes: t } = e;
  if (t) {
    if (t.length === 0)
      throw new Cg();
    for (const n of t) {
      const r = Be(n), i = Sd(Bd(n, 0, 1));
      if (r !== 32)
        throw new FS({ hash: n, size: r });
      if (i !== Rg)
        throw new jS({
          hash: n,
          version: i
        });
    }
  }
  Hd(e);
}
function Hd(e) {
  const { chainId: t, maxPriorityFeePerGas: n, maxFeePerGas: r, to: i } = e;
  if (t <= 0)
    throw new Ba({ chainId: t });
  if (i && !Er(i))
    throw new kr({ address: i });
  if (r && r > Cd)
    throw new Ta({ maxFeePerGas: r });
  if (n && r && n > r)
    throw new Tg({ maxFeePerGas: r, maxPriorityFeePerGas: n });
}
function YS(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (t <= 0)
    throw new Ba({ chainId: t });
  if (o && !Er(o))
    throw new kr({ address: o });
  if (n || i)
    throw new ee("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid EIP-2930 Transaction attribute.");
  if (r && r > Cd)
    throw new Ta({ maxFeePerGas: r });
}
function XS(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (o && !Er(o))
    throw new kr({ address: o });
  if (typeof t < "u" && t <= 0)
    throw new Ba({ chainId: t });
  if (n || i)
    throw new ee("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid Legacy Transaction attribute.");
  if (r && r > Cd)
    throw new Ta({ maxFeePerGas: r });
}
function Pa(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (let n = 0; n < e.length; n++) {
    const { address: r, storageKeys: i } = e[n];
    for (let o = 0; o < i.length; o++)
      if (i[o].length - 2 !== 64)
        throw new TS({ storageKey: i[o] });
    if (!Er(r, { strict: !1 }))
      throw new kr({ address: r });
    t.push([r, i]);
  }
  return t;
}
function JS(e, t) {
  const n = WS(e);
  return n === "eip1559" ? t_(e, t) : n === "eip2930" ? n_(e, t) : n === "eip4844" ? e_(e, t) : n === "eip7702" ? QS(e, t) : r_(e);
}
function QS(e, t) {
  const { authorizationList: n, chainId: r, gas: i, nonce: o, to: s, value: a, maxFeePerGas: c, maxPriorityFeePerGas: l, accessList: d, data: u } = e;
  GS(e);
  const f = Pa(d), p = i_(n);
  return St([
    "0x04",
    ai([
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
      ...ao(e, t)
    ])
  ]);
}
function e_(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: s, maxFeePerBlobGas: a, maxFeePerGas: c, maxPriorityFeePerGas: l, accessList: d, data: u } = e;
  ZS(e);
  let f = e.blobVersionedHashes, p = e.sidecars;
  if (e.blobs && (typeof f > "u" || typeof p > "u")) {
    const b = typeof e.blobs[0] == "string" ? e.blobs : e.blobs.map((C) => Qe(C)), O = e.kzg, B = Bg({
      blobs: b,
      kzg: O
    });
    if (typeof f > "u" && (f = MS({
      commitments: B
    })), typeof p > "u") {
      const C = Pg({ blobs: b, commitments: B, kzg: O });
      p = qS({ blobs: b, commitments: B, proofs: C });
    }
  }
  const h = Pa(d), y = [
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
    ...ao(e, t)
  ], w = [], m = [], g = [];
  if (p)
    for (let b = 0; b < p.length; b++) {
      const { blob: O, commitment: B, proof: C } = p[b];
      w.push(O), m.push(B), g.push(C);
    }
  return St([
    "0x03",
    // If sidecars are enabled, envelope turns into a "wrapper":
    ai(p ? [y, w, m, g] : y)
  ]);
}
function t_(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: s, maxFeePerGas: a, maxPriorityFeePerGas: c, accessList: l, data: d } = e;
  Hd(e);
  const u = Pa(l), f = [
    Q(n),
    i ? Q(i) : "0x",
    c ? Q(c) : "0x",
    a ? Q(a) : "0x",
    r ? Q(r) : "0x",
    o ?? "0x",
    s ? Q(s) : "0x",
    d ?? "0x",
    u,
    ...ao(e, t)
  ];
  return St([
    "0x02",
    ai(f)
  ]);
}
function n_(e, t) {
  const { chainId: n, gas: r, data: i, nonce: o, to: s, value: a, accessList: c, gasPrice: l } = e;
  YS(e);
  const d = Pa(c), u = [
    Q(n),
    o ? Q(o) : "0x",
    l ? Q(l) : "0x",
    r ? Q(r) : "0x",
    s ?? "0x",
    a ? Q(a) : "0x",
    i ?? "0x",
    d,
    ...ao(e, t)
  ];
  return St([
    "0x01",
    ai(u)
  ]);
}
function r_(e, t) {
  const { chainId: n = 0, gas: r, data: i, nonce: o, to: s, value: a, gasPrice: c } = e;
  XS(e);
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
  ]), ai(l);
}
function ao(e, t) {
  const n = t ?? e, { v: r, yParity: i } = n;
  if (typeof n.r > "u")
    return [];
  if (typeof n.s > "u")
    return [];
  if (typeof r > "u" && typeof i > "u")
    return [];
  const o = Gi(n.r), s = Gi(n.s);
  return [typeof i == "number" ? i ? Q(1) : "0x" : r === 0n ? "0x" : r === 1n ? Q(1) : r === 27n ? "0x" : Q(1), o === "0x00" ? "0x" : o, s === "0x00" ? "0x" : s];
}
function i_(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (const n of e) {
    const { chainId: r, nonce: i, ...o } = n, s = n.address;
    t.push([
      r ? Zi(r) : "0x",
      s,
      i ? Zi(i) : "0x",
      ...ao({}, o)
    ]);
  }
  return t;
}
class o_ extends ee {
  constructor({ domain: t }) {
    super(`Invalid domain "${kS(t)}".`, {
      metaMessages: ["Must be a valid EIP-712 domain."]
    });
  }
}
class s_ extends ee {
  constructor({ primaryType: t, types: n }) {
    super(`Invalid primary type \`${t}\` must be one of \`${JSON.stringify(Object.keys(n))}\`.`, {
      docsPath: "/api/glossary/Errors#typeddatainvalidprimarytypeerror",
      metaMessages: ["Check that the primary type is a key in `types`."]
    });
  }
}
class a_ extends ee {
  constructor({ type: t }) {
    super(`Struct type "${t}" is invalid.`, {
      metaMessages: ["Struct type must not be a Solidity type."],
      name: "InvalidStructTypeError"
    });
  }
}
function c_(e) {
  const { domain: t, message: n, primaryType: r, types: i } = e, o = (s, a) => {
    for (const c of s) {
      const { name: l, type: d } = c, u = a[l], f = d.match(Sg);
      if (f && (typeof u == "number" || typeof u == "bigint")) {
        const [y, w, m] = f;
        Q(u, {
          signed: w === "int",
          size: Number.parseInt(m, 10) / 8
        });
      }
      if (d === "address" && typeof u == "string" && !Er(u))
        throw new kr({ address: u });
      const p = d.match(JA);
      if (p) {
        const [y, w] = p;
        if (w && Be(u) !== Number.parseInt(w, 10))
          throw new dA({
            expectedSize: Number.parseInt(w, 10),
            givenSize: Be(u)
          });
      }
      const h = i[d];
      h && (l_(d), o(h, u));
    }
  };
  if (i.EIP712Domain && t) {
    if (typeof t != "object")
      throw new o_({ domain: t });
    o(i.EIP712Domain, t);
  }
  if (r !== "EIP712Domain")
    if (i[r])
      o(i[r], n);
    else
      throw new s_({ primaryType: r, types: i });
}
function Lg({ domain: e }) {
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
function l_(e) {
  if (e === "address" || e === "bool" || e === "string" || e.startsWith("bytes") || e.startsWith("uint") || e.startsWith("int"))
    throw new a_({ type: e });
}
function d_(e) {
  const { domain: t = {}, message: n, primaryType: r } = e, i = {
    EIP712Domain: Lg({ domain: t }),
    ...e.types
  };
  c_({
    domain: t,
    message: n,
    primaryType: r,
    types: i
  });
  const o = ["0x1901"];
  return t && o.push(u_({
    domain: t,
    types: i
  })), r !== "EIP712Domain" && o.push(Hg({
    data: n,
    primaryType: r,
    types: i
  })), Ut(YA(o));
}
function u_({ domain: e, types: t }) {
  return Hg({
    data: e,
    primaryType: "EIP712Domain",
    types: t
  });
}
function Hg({ data: e, primaryType: t, types: n }) {
  const r = Ng({
    data: e,
    primaryType: t,
    types: n
  });
  return Ut(r);
}
function Ng({ data: e, primaryType: t, types: n }) {
  const r = [{ type: "bytes32" }], i = [f_({ primaryType: t, types: n })];
  for (const o of n[t]) {
    const [s, a] = Dg({
      types: n,
      name: o.name,
      type: o.type,
      value: e[o.name]
    });
    r.push(s), i.push(a);
  }
  return Pd(r, i);
}
function f_({ primaryType: e, types: t }) {
  const n = Zi(p_({ primaryType: e, types: t }));
  return Ut(n);
}
function p_({ primaryType: e, types: t }) {
  let n = "";
  const r = Ug({ primaryType: e, types: t });
  r.delete(e);
  const i = [e, ...Array.from(r).sort()];
  for (const o of i)
    n += `${o}(${t[o].map(({ name: s, type: a }) => `${a} ${s}`).join(",")})`;
  return n;
}
function Ug({ primaryType: e, types: t }, n = /* @__PURE__ */ new Set()) {
  const i = e.match(/^\w*/u)?.[0];
  if (n.has(i) || t[i] === void 0)
    return n;
  n.add(i);
  for (const o of t[i])
    Ug({ primaryType: o.type, types: t }, n);
  return n;
}
function Dg({ types: e, name: t, type: n, value: r }) {
  if (e[n] !== void 0)
    return [
      { type: "bytes32" },
      Ut(Ng({ data: r, primaryType: n, types: e }))
    ];
  if (n === "bytes")
    return [{ type: "bytes32" }, Ut(r)];
  if (n === "string")
    return [{ type: "bytes32" }, Ut(Zi(r))];
  if (n.lastIndexOf("]") === n.length - 1) {
    const i = n.slice(0, n.lastIndexOf("[")), o = r.map((s) => Dg({
      name: t,
      type: i,
      types: e,
      value: s
    }));
    return [
      { type: "bytes32" },
      Ut(Pd(o.map(([s]) => s), o.map(([, s]) => s)))
    ];
  }
  return [{ type: n }, r];
}
function h_(e) {
  const t = Ag(e, 0, 1);
  if (t === "0x04")
    return "eip7702";
  if (t === "0x03")
    return "eip4844";
  if (t === "0x02")
    return "eip1559";
  if (t === "0x01")
    return "eip2930";
  if (t !== "0x" && Sd(t) >= 192)
    return "legacy";
  throw new IS({ serializedType: t });
}
const Cf = "bitcoin-taproot-keypath-v1", Lf = "bip341-sighash-default-keypath", zg = ["bitcoin", "testnet", "signet", "regtest"], ci = 21000000n * 100000000n, Mg = 137, Kg = /^[0-9a-f]+$/, w_ = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", y_ = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", g_ = 734539939, m_ = 1;
function oe(e) {
  throw new A("invalid_payload", e);
}
function Hf(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && oe(`${t} must be an object`), e;
}
function Nf(e, t, n) {
  const r = Object.keys(e).filter((o) => !t.includes(o));
  r.length > 0 && oe(`${n} carries unsupported fields: ${r.sort().join(", ")}`);
  const i = t.filter((o) => !(o in e));
  i.length > 0 && oe(`${n} is missing required fields: ${i.join(", ")}`);
}
function ts(e, t, n) {
  return (typeof e != "string" || n !== void 0 && e.length !== n || e.length === 0 || !Kg.test(e)) && oe(`${t} must be lowercase hexadecimal${n === void 0 ? "" : ` of length ${n}`}`), e;
}
function b_(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < n || e > r) && oe(`${t} must be an integer in ${n}..${r}`), e;
}
function we(...e) {
  const t = new Uint8Array(e.reduce((r, i) => r + i.length, 0));
  let n = 0;
  for (const r of e)
    t.set(r, n), n += r.length;
  return t;
}
function Lr(e, t, n, r) {
  return t + n > e.length && oe(`transaction is truncated while reading ${r}`), [e.slice(t, t + n), t + n];
}
function Mo(e, t, n) {
  t >= e.length && oe(`transaction is truncated before ${n}`);
  const r = e[t];
  return r >= 253 && oe(`${n} must use a single-byte CompactSize`), [r, t + 1];
}
function lc(e) {
  return ((e[0] ?? 0) | (e[1] ?? 0) << 8 | (e[2] ?? 0) << 16 | (e[3] ?? 0) << 24) >>> 0;
}
function v_(e) {
  let t = 0n;
  for (let n = 0; n < 8; n += 1) t |= BigInt(e[n] ?? 0) << BigInt(n * 8);
  return t;
}
function je(e) {
  return new Uint8Array([e & 255, e >>> 8 & 255, e >>> 16 & 255, e >>> 24 & 255]);
}
function Ys(e) {
  const t = new Uint8Array(8);
  let n = e;
  for (let r = 0; r < 8; r += 1)
    t[r] = Number(n & 0xffn), n >>= 8n;
  return t;
}
function Fg(e) {
  if (e.length === 25 && e[0] === 118 && e[1] === 169 && e[2] === 20 && e[23] === 136 && e[24] === 172) return "p2pkh";
  if (e.length === 23 && e[0] === 169 && e[1] === 20 && e[22] === 135) return "p2sh";
  if (e.length === 22 && e[0] === 0 && e[1] === 20) return "p2wpkh";
  if (e.length === 34 && e[0] === 0 && e[1] === 32) return "p2wsh";
  if (e.length === 34 && e[0] === 81 && e[1] === 32) return "p2tr";
  oe("transaction output uses an unsupported script template");
}
function jg(e) {
  (e.length === 0 || e.length % 2 || e.length > Mg * 2 || !Kg.test(e)) && oe("unsignedTransaction must be lowercase hex, without 0x or whitespace, and at most 137 bytes");
  const t = Uint8Array.from(e.match(/../g), (H) => Number.parseInt(H, 16));
  (t.length < 4 || t[0] !== 2 || t[1] !== 0 || t[2] !== 0 || t[3] !== 0) && oe("transaction version must be exactly 2");
  let n = 4;
  const [r, i] = Mo(t, n, "input count");
  n = i, r !== 1 && oe("transaction must contain exactly one input");
  const [o, s] = Lr(t, n, 32, "outpoint hash");
  n = s, o.every((H) => H === 0) && oe("outpoint hash must not be null");
  const [a, c] = Lr(t, n, 4, "outpoint index");
  n = c;
  const l = lc(a), [d, u] = Mo(t, n, "scriptSig length");
  n = u, d !== 0 && oe("scriptSig must be empty");
  const [f, p] = Lr(t, n, 4, "sequence");
  n = p;
  const h = lc(f);
  h !== 4294967293 && h !== 4294967294 && h !== 4294967295 && oe("sequence must be 0xfffffffd, 0xfffffffe, or 0xffffffff");
  const [y, w] = Mo(t, n, "output count");
  n = w, y !== 1 && y !== 2 && oe("transaction must contain one or two outputs");
  const m = [], g = { p2pkh: 546n, p2sh: 540n, p2wpkh: 294n, p2wsh: 330n, p2tr: 330n };
  for (let H = 0; H < y; H += 1) {
    const [L, T] = Lr(t, n, 8, `output ${H} amount`);
    n = T;
    const N = v_(L);
    (N < 1n || N > ci) && oe(`output ${H} amount is outside the Bitcoin money range`);
    const [D, k] = Mo(t, n, `output ${H} script length`);
    n = k;
    const [E, x] = Lr(t, n, D, `output ${H} script`);
    n = x;
    const v = Fg(E);
    D !== { p2pkh: 25, p2sh: 23, p2wpkh: 22, p2wsh: 34, p2tr: 34 }[v] && oe(`output ${H} script length is not canonical for ${v}`), N < g[v] && oe(`output ${H} is below the V1 ${v} dust floor`), m.push({ amountSats: N, scriptPubKey: E, kind: v });
  }
  const [b, O] = Lr(t, n, 4, "locktime");
  n = O;
  const B = lc(b);
  B !== 0 && oe("locktime must be exactly zero"), n !== t.length && oe("transaction has trailing bytes");
  const C = m.reduce((H, L) => H + L.amountSats, 0n);
  return (C < 1n || C > ci) && oe("output total is outside the Bitcoin money range"), { raw: t, prevoutHashLe: o, prevoutIndex: l, sequence: h, outputs: m, locktime: B };
}
function x_(e, t) {
  const n = de(new TextEncoder().encode(e));
  return de(we(n, n, t));
}
function k_(e, t, n) {
  const r = we(e.prevoutHashLe, je(e.prevoutIndex)), i = we(new Uint8Array([n.length]), n), o = e.outputs.map((a) => we(Ys(a.amountSats), new Uint8Array([a.scriptPubKey.length]), a.scriptPubKey)), s = we(
    new Uint8Array([0, 0]),
    je(2),
    je(e.locktime),
    de(r),
    de(Ys(t)),
    de(i),
    de(je(e.sequence)),
    de(we(...o)),
    new Uint8Array([0]),
    je(0)
  );
  return x_("TapSighash", s);
}
function E_(e) {
  return BigInt(`0x${Y(e)}`);
}
function tl(e) {
  return Pl(de(e));
}
function Uf(e, t) {
  const n = we(new Uint8Array([e]), t), r = de(de(n)).slice(0, 4), i = we(n, r);
  let o = E_(i), s = "";
  for (; o > 0n; ) {
    const a = Number(o % 58n);
    s = w_[a] + s, o /= 58n;
  }
  for (const a of i) {
    if (a !== 0) break;
    s = `1${s}`;
  }
  return s;
}
function A_(e, t, n) {
  let r = 0, i = 0;
  const o = [], s = (1 << n) - 1;
  for (const a of e)
    for (r = r << t | a, i += t; i >= n; )
      i -= n, o.push(r >> i & s);
  return i > 0 && o.push(r << n - i & s), o;
}
function S_(e) {
  const t = [996825010, 642813549, 513874426, 1027748829, 705979059];
  let n = 1;
  for (const r of e) {
    const i = n >>> 25;
    n = (n & 33554431) << 5 ^ r;
    for (let o = 0; o < 5; o += 1) i >>> o & 1 && (n ^= t[o]);
  }
  return n >>> 0;
}
function dc(e, t, n) {
  const r = e === "bitcoin" ? "bc" : e === "regtest" ? "bcrt" : "tb", i = [t, ...A_(n, 8, 5)], o = [...r].map((l) => l.charCodeAt(0) >> 5).concat([0], [...r].map((l) => l.charCodeAt(0) & 31)), s = t === 0 ? m_ : g_, a = S_(o.concat(i, [0, 0, 0, 0, 0, 0])) ^ s, c = Array.from({ length: 6 }, (l, d) => a >>> 5 * (5 - d) & 31);
  return `${r}1${i.concat(c).map((l) => y_[l]).join("")}`;
}
function Qi(e, t) {
  const n = Fg(t), r = e === "bitcoin";
  return n === "p2pkh" ? Uf(r ? 0 : 111, t.slice(3, 23)) : n === "p2sh" ? Uf(r ? 5 : 196, t.slice(2, 22)) : n === "p2wpkh" || n === "p2wsh" ? dc(e, 0, t.slice(2)) : dc(e, 1, t.slice(2));
}
function __(e) {
  const t = tl(e), n = we(new Uint8Array([0, 20]), t);
  return [
    we(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    n,
    we(new Uint8Array([169, 20]), tl(n), new Uint8Array([135]))
  ];
}
function Zr(e, t) {
  return e.length === t.length && e.every((n, r) => n === t[r]);
}
function Ko(e) {
  const t = e / 100000000n, n = e % 100000000n;
  return n === 0n ? `${t}.00000000` : `${t}.${n.toString().padStart(8, "0")}`;
}
function Vg(e, t) {
  const n = e / BigInt(t), r = e % BigInt(t);
  if (r === 0n) return `${n.toString()} sat/vB`;
  const i = (r * 10000n / BigInt(t)).toString().padStart(4, "0").replace(/0+$/, "");
  return `${n.toString()}.${i} sat/vB`;
}
function qg(e) {
  return Y(de(de(e.raw)).slice().reverse());
}
function I_(e, t) {
  const n = t.transaction, r = Z("bitcoin.network", { network: e.network }), i = [
    Z("bitcoin.title"),
    ...t.highFeeWarning ? [Z("bitcoin.highFeeWarning"), ""] : [],
    r,
    Z("bitcoin.networkWarning"),
    Z("bitcoin.input", { txid: Y(n.prevoutHashLe.slice().reverse()), vout: n.prevoutIndex }),
    Z("bitcoin.inputAmount", { sats: e.prevout.amountSats, btc: Ko(BigInt(e.prevout.amountSats)) }),
    Z("bitcoin.outputs")
  ];
  return n.outputs.forEach((o, s) => {
    const a = t.sameKeyOutputIndexes.includes(s);
    i.push(Z("bitcoin.output", {
      index: s + 1,
      address: Qi(e.network, o.scriptPubKey),
      sats: o.amountSats.toString(),
      btc: Ko(o.amountSats),
      role: Z(a ? "bitcoin.sameKeyReturn" : "bitcoin.recipient")
    }));
  }), i.push(
    Z("bitcoin.fee", { sats: t.feeSats.toString(), btc: Ko(t.feeSats), rate: Vg(t.feeSats, t.signedVsize) }),
    Z("bitcoin.vsize", { vsize: t.signedVsize }),
    Z(n.sequence === 4294967293 ? "bitcoin.rbfSignals" : "bitcoin.rbfDoesNotSignal"),
    Z("bitcoin.netLeaving", { sats: t.netLeavingSats.toString(), btc: Ko(t.netLeavingSats) }),
    Z("bitcoin.unsignedTxid", { txid: qg(n) }),
    Z("bitcoin.outputKey", { key: Y(t.outputKeyXOnly) })
  ), i.join(`
`);
}
function T_(e, t) {
  const n = Hf(e, "signingContext");
  Nf(n, ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"], "bitcoin signingContext"), n.kind !== Cf && oe("unsupported Bitcoin signing_context kind"), (typeof n.network != "string" || !zg.includes(n.network)) && oe("bitcoin signing_context network is invalid");
  const r = ts(n.unsignedTransaction, "unsignedTransaction");
  r.length > Mg * 2 && oe("unsignedTransaction exceeds the 137-byte V1 limit");
  const i = Hf(n.prevout, "signingContext.prevout");
  Nf(i, ["amountSats", "scriptPubKey"], "signingContext.prevout");
  const o = b_(i.amountSats, "prevout.amountSats", 1, Number(ci)), s = ts(i.scriptPubKey, "prevout.scriptPubKey", 68);
  s.startsWith("5120") || oe("prevout.scriptPubKey must be a lowercase P2TR output key script"), n.digestAlgorithm !== Lf && oe("unsupported Bitcoin digest algorithm");
  const a = ts(n.digest, "signingContext.digest", 64);
  return a !== t && oe("Bitcoin signing_context digest must match the sign request digest exactly"), {
    kind: Cf,
    network: n.network,
    unsignedTransaction: r,
    prevout: { amountSats: o, scriptPubKey: s },
    digestAlgorithm: Lf,
    digest: a
  };
}
function Wg(e, t, n) {
  const r = T_(e, t), i = jg(r.unsignedTransaction), o = Uint8Array.from(r.prevout.scriptPubKey.match(/../g), (m) => Number.parseInt(m, 16)), s = o.slice(2);
  let a;
  if (n !== void 0) {
    const m = ts(n, "signing public key", 66);
    a = Uint8Array.from(m.match(/../g), (b) => Number.parseInt(b, 16)), a[0] !== 2 && a[0] !== 3 && oe("signing public key must be compressed secp256k1");
    const g = dy(m);
    Zr(s, g) || oe("prevout.scriptPubKey does not bind to the signing key's BIP86 output key");
  }
  if (a)
    for (const m of i.outputs)
      __(a).some((g) => Zr(g, m.scriptPubKey)) && oe("transaction sends to a same-key legacy or SegWit-v0 address this workflow cannot spend");
  const c = i.outputs.flatMap((m, g) => Zr(m.scriptPubKey, o) ? [g] : []);
  c.length > 1 && oe("transaction may contain at most one same-key P2TR return output");
  const l = i.outputs.reduce((m, g) => m + g.amountSats, 0n), d = BigInt(r.prevout.amountSats) - l;
  d <= 0n && oe("transaction fee must be positive");
  const u = i.raw.length * 4 + 68, f = Math.ceil(u / 4);
  d > 10000n * BigInt(f) && oe("transaction fee rate exceeds the 10,000 sat/vB V1 safety ceiling");
  const p = Y(k_(i, BigInt(r.prevout.amountSats), o));
  p !== r.digest && oe("Bitcoin signing_context digest does not match the independently computed BIP341 digest");
  const h = c.reduce((m, g) => m + i.outputs[g].amountSats, 0n), y = d > 100n * BigInt(f) || d * 100n > BigInt(r.prevout.amountSats) * 2n, w = BigInt(r.prevout.amountSats) - h;
  return {
    digest: p,
    display: I_(r, {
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
      spendingAddress: Qi(r.network, o),
      inputTxid: Y(i.prevoutHashLe.slice().reverse()),
      inputVout: i.prevoutIndex,
      inputAmountSats: BigInt(r.prevout.amountSats),
      outputs: i.outputs.map((m, g) => ({
        address: Qi(r.network, m.scriptPubKey),
        amountSats: m.amountSats,
        sameKey: c.includes(g)
      })),
      feeSats: d,
      feeRate: Vg(d, f),
      signedVsize: f,
      netLeavingSats: w,
      highFeeWarning: y,
      sequence: i.sequence,
      signalsRbf: i.sequence === 4294967293,
      locktime: i.locktime,
      unsignedTxid: qg(i),
      ...n !== void 0 ? { internalKeyXOnly: n.slice(2).toLowerCase() } : {},
      outputKeyXOnly: Y(s),
      unsignedTransaction: r.unsignedTransaction,
      prevoutScriptPubKey: r.prevout.scriptPubKey
    },
    transaction: i,
    outputKeyXOnly: s
  };
}
const Df = `avault-agent-operation:v1
`;
function Hr(e) {
  if (typeof e != "object" || e === null || Array.isArray(e)) throw new Error("signing context is malformed");
  return e;
}
function zf(e) {
  return e.startsWith("0x") ? e.toLowerCase() : `0x${e.toLowerCase()}`;
}
function uc(e, t) {
  const n = zf(e), r = zf(t);
  if (n !== r)
    throw new Error("signing digest does not match verified context");
  return r.slice(2);
}
function ns(e) {
  return typeof e == "bigint" ? e.toString() : typeof e == "string" || typeof e == "number" || typeof e == "boolean" ? String(e) : e == null ? "" : Yr(e);
}
function Yr(e) {
  if (typeof e == "bigint") return JSON.stringify(e.toString());
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(Yr).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${Yr(t[n])}`).join(",")}}`;
}
const B_ = rA([
  "function approve(address spender,uint256 amount)",
  // A common extension, not an EIP-20 method: the amount is added to the current allowance.
  "function increaseAllowance(address spender,uint256 addedValue)",
  "function transfer(address to,uint256 amount)",
  "function transferFrom(address from,address to,uint256 amount)",
  "function permit(address owner,address spender,uint256 value,uint256 deadline,uint8 v,bytes32 r,bytes32 s)",
  "function setApprovalForAll(address operator,bool approved)",
  "function safeTransferFrom(address from,address to,uint256 tokenId)",
  "function safeTransferFrom(address from,address to,uint256 tokenId,bytes data)"
]), P_ = {
  approve: "ERC-20/ERC-721 approve",
  increaseAllowance: "ERC-20 increaseAllowance (extension)",
  transfer: "ERC-20 transfer",
  transferFrom: "ERC-20/ERC-721 transferFrom",
  permit: "ERC-20 permit",
  setApprovalForAll: "ERC-721 setApprovalForAll",
  safeTransferFrom: "ERC-721 safeTransferFrom",
  safeTransferFromWithData: "ERC-721 safeTransferFrom"
}, $_ = new Map(
  B_.map((e) => {
    const t = e.name === "safeTransferFrom" && e.inputs.length === 4 ? "safeTransferFromWithData" : e.name;
    return [aS(e), { call: t, item: e }];
  })
);
function O_(e) {
  return `${e.name}(${e.inputs.map((t) => t.type).join(",")})`;
}
function R_(e) {
  if (e == null || e === "" || e === "0x") return "0x";
  if (typeof e != "string" || !/^0x[0-9a-fA-F]*$/.test(e) || e.length % 2 !== 0)
    throw new Error("EVM transaction calldata is malformed");
  return e.toLowerCase();
}
const C_ = /* @__PURE__ */ new Set([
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
]), L_ = /* @__PURE__ */ new Set(["domain", "types", "primaryType", "message"]);
function fc(e, t, n) {
  const r = Object.keys(e).filter((i) => !t.has(i));
  if (r.length > 0)
    throw new Error(`${n} carries unsupported field: ${r.sort().join(", ")}`);
}
function Gg(e) {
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
function H_(e, t) {
  if (t.chainId === void 0 || t.chainId === null || t.chainId === "")
    throw new Error("EVM transaction chain id is required");
  if (String(t.chainId) !== String(e.chainId))
    throw new Error("EVM transaction chain id mismatch");
}
function N_(e) {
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
function U_(e) {
  if (e.length < 10) return null;
  const t = $_.get(e.slice(0, 10));
  if (!t) return null;
  let n;
  try {
    if (n = hS(t.item.inputs, `0x${e.slice(10)}`), Pd(t.item.inputs, n).toLowerCase() !== `0x${e.slice(10)}`) return null;
  } catch {
    return null;
  }
  return {
    call: t.call,
    signature: O_(t.item),
    arguments: t.item.inputs.map((r, i) => ({
      name: r.name ?? `arg${i}`,
      type: r.type,
      value: ns(n[i])
    }))
  };
}
function D_(e, t, n) {
  const r = Gg(e), i = R_(e.data), o = (c) => (t[c] === void 0 ? 0n : t[c]).toString(), s = e.to === void 0 || e.to === null || e.to === "" ? null : String(e.to), a = s === null ? null : U_(i);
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
function z_(e) {
  const t = [Z("evm.title", { chainId: e.chainId })];
  if (e.blindSigning && t.push(Z("sign.blindNotice")), t.push(
    Z("evm.type", { type: e.type }),
    e.to === null ? Z("evm.contractCreation") : Z("evm.to", { to: e.to }),
    Z("evm.value", { value: e.value }),
    Z("evm.nonce", { value: e.nonce }),
    Z("evm.gas", { value: e.gas })
  ), e.gasPrice !== void 0 && t.push(Z("evm.gasPrice", { value: e.gasPrice })), e.maxFeePerGas !== void 0 && t.push(Z("evm.maxFeePerGas", { value: e.maxFeePerGas })), e.maxPriorityFeePerGas !== void 0 && t.push(Z("evm.maxPriorityFeePerGas", { value: e.maxPriorityFeePerGas })), e.decoded) {
    t.push(Z("evm.call", { call: `${P_[e.decoded.call]} ${e.decoded.signature}` }));
    for (const n of e.decoded.arguments) t.push(`  ${n.name} (${n.type}): ${n.value}`);
  }
  return t.push(
    e.selector === null ? Z("evm.selectorNone") : Z("evm.selector", { selector: e.selector }),
    e.calldata === "0x" ? Z("evm.calldataNone") : Z("evm.calldata", { bytes: e.calldataBytes, calldata: e.calldata })
  ), t.join(`
`);
}
function M_(e) {
  Jn(e);
  const t = Hr(e), n = {
    "evm-transaction": ["kind", "chainId", "unsignedTransaction", "digestAlgorithm", "digest"],
    "eip-712-typed-data": ["kind", "typedData", "digestAlgorithm", "digest"],
    "avault-agent-operation": ["kind", "canonicalPreimage", "digestAlgorithm", "digest"],
    "bitcoin-taproot-keypath-v1": ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"]
  }, r = Object.hasOwn(n, e.kind) ? n[e.kind] : void 0;
  if (!r) throw new Error("unsupported signing context");
  if (fc(t, new Set(r), "signing context"), typeof e.digest != "string" || !/^(?:0x)?[0-9a-fA-F]{64}$/.test(e.digest))
    throw new Error("signing context digest must be 32 bytes");
  switch (e.kind) {
    case "evm-transaction": {
      if (e.digestAlgorithm !== "keccak256") throw new Error("unsupported EVM digest algorithm");
      const i = Hr(e.unsignedTransaction);
      fc(i, C_, "EVM transaction"), H_(e, i), Gg(i);
      const o = N_(i), s = JS(o), a = uc(e.digest, Ut(s)), c = D_(i, o, s);
      if (h_(s) !== c.type) throw new Error("EVM transaction type does not match its serialization");
      return {
        digest: a,
        challenge: pt(a),
        display: z_(c),
        evm: c
      };
    }
    case "eip-712-typed-data": {
      if (e.digestAlgorithm !== "eip712") throw new Error("unsupported EIP-712 digest algorithm");
      const i = Hr(e.typedData);
      fc(i, L_, "EIP-712 typed data");
      const o = Hr(i.domain);
      if (o.chainId === void 0 || o.verifyingContract === void 0)
        throw new Error("EIP-712 domain must include chainId and verifyingContract");
      const s = uc(e.digest, d_(i));
      return {
        digest: s,
        challenge: pt(s),
        display: [
          "EIP-712 typed data",
          `domain.chainId: ${ns(o.chainId)}`,
          `domain.verifyingContract: ${ns(o.verifyingContract)}`,
          `domain: ${Yr(o)}`,
          `types: ${Yr(Hr(i.types))}`,
          `primaryType: ${ns(i.primaryType)}`,
          `message: ${Yr(Hr(i.message))}`
        ].join(`
`),
        typedData: i
      };
    }
    case "avault-agent-operation": {
      if (e.digestAlgorithm !== "avault-operation-hash-v1") throw new Error("unsupported avault digest algorithm");
      if (typeof e.canonicalPreimage != "string" || !e.canonicalPreimage.startsWith(Df) || e.canonicalPreimage.slice(Df.length).trim().length === 0)
        throw new Error("canonical preimage must start with avault-agent-operation:v1\\n followed by operation text; recreate the request");
      const i = uc(e.digest, h2(de(new TextEncoder().encode(e.canonicalPreimage))));
      return {
        digest: i,
        challenge: pt(i),
        display: ["Avault agent operation", e.canonicalPreimage].join(`
`)
      };
    }
    case "bitcoin-taproot-keypath-v1": {
      const i = Wg(e, e.digest);
      return {
        digest: i.digest,
        challenge: pt(i.digest),
        display: i.display
      };
    }
    default:
      throw new Error("unsupported signing context");
  }
}
function rs(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) return;
  const t = e.messageHex;
  if (typeof t == "string")
    try {
      Mh(t);
    } catch {
      throw new A("invalid_payload", "signing messageHex exceeds the 1 MiB decoded limit");
    }
}
function $a(e) {
  if (rs(e), Jn(e), !e || typeof e != "object" || Array.isArray(e)) throw new A("invalid_payload", "Solana signing context must be an object");
  const t = e;
  if (t.kind !== "solana-transaction-v1" || Object.keys(t).some((n) => n !== "kind" && n !== "messageHex") || typeof t.messageHex != "string" || t.messageHex.length === 0 || t.messageHex.length % 2 !== 0 || !/^[0-9a-f]+$/.test(t.messageHex))
    throw new A("invalid_payload", "Solana context requires only kind and nonempty lowercase even messageHex; no digest alias");
  return { kind: "solana-transaction-v1", messageHex: t.messageHex };
}
function K_(e, t, n) {
  if (n.kind !== "keypair" || !n.publicKey) throw new Error("protected signing requires a keypair protected record");
  const r = hi(n.curve);
  if (e === Fi || t.kind === "solana-transaction-v1" || r === "ed25519") {
    if (e !== Fi || t.kind !== "solana-transaction-v1" || r !== "ed25519")
      throw new A("invalid_payload", "Ed25519 signing requires an Ed25519 record, ed25519 scheme and Solana context together");
    $a(t);
  }
}
const co = 1048576, F_ = ["bitcoin-p2pkh-v1", "bitcoin-p2wpkh-v1"];
function We(e, t, n, r) {
  if (typeof e != "string" || e.length === 0 || e.length > t * 2 || e.length % 2 || r !== void 0 && e.length !== r * 2) throw new A("invalid_payload", `${n} has an invalid hexadecimal size`);
  for (let i = 0; i < e.length; i++) {
    const o = e.charCodeAt(i);
    if (!(o >= 48 && o <= 57) && !(o >= 97 && o <= 102)) throw new A("invalid_payload", `${n} must be lowercase hexadecimal`);
  }
  return e;
}
const Mf = 524288, j_ = 4718592, V_ = 2162688;
function ke(e) {
  throw new A("invalid_payload", `Bitcoin resource limit: ${e}`);
}
function ue(e, t) {
  if (!(!e || typeof e != "object"))
    return Object.getOwnPropertyDescriptor(e, t)?.value;
}
function Xs(e, t) {
  return !!e && typeof e == "object" && Object.hasOwn(e, t);
}
function q_(e) {
  return F_.includes(ue(e, "kind")) || Xs(ue(e, "prevout"), "parentTransaction");
}
function Zg(e, t) {
  if (!e || typeof e != "object") return;
  const n = ue(e, "prevout");
  Xs(n, "parentTransaction") && (We(ue(n, "parentTransaction"), co, "parentTransaction"), t.set(n, "parentTransaction"));
  const r = ue(e, "unsignedTransaction");
  r !== void 0 && We(r, 137, "unsignedTransaction");
  const i = ue(e, "digest");
  i !== void 0 && We(i, 32, "digest", 32);
  const o = ue(n, "txid");
  o !== void 0 && We(o, 32, "parent txid", 32);
  const s = ue(n, "scriptPubKey");
  s !== void 0 && We(s, 25, "prevout script");
}
function Nd(e, t, n, r = 2) {
  let i = 0, o = 0, s = 0, a = 0, c = 0;
  const l = /* @__PURE__ */ new Set();
  function d(p, h = !1) {
    i += p, h || (o += p), (i > n || o > Mf) && ke("canonical byte budget exceeded");
  }
  function u(p, h = !1) {
    p.length > (h ? co * 2 : Mf) && ke("string size exceeded"), d(2);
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
        const b = Object.getOwnPropertyDescriptor(h, g);
        (!("value" in b) || !b.enumerable) && ke("accessor/nonenumerable fields are not JSON"), m.push([g, b.value]);
      }
      d(2 + Math.max(0, m.length - 1));
      for (const [g, b] of m) {
        u(g), d(1), g === "parentTransaction" && t.get(h) !== g && ke("additional embedded proof copy");
        const O = t.get(h) === g;
        O && typeof b != "string" && ke("proof must be a string"), f.push({ value: b, depth: p.depth + 1, proof: O });
      }
    }
  }
}
function Yg(e) {
  const t = /* @__PURE__ */ new Map();
  Zg(e, t), Nd(e, t, ue(e, "kind") === "bitcoin-p2wpkh-v1" ? 4096 : V_);
}
function W_(e) {
  const t = ue(ue(e, "context"), "release"), n = ue(e, "delivery"), r = ue(ue(n, "operation_context"), "release"), i = [ue(e, "signingContext"), ue(e, "signing_context"), ue(t, "signingContext"), ue(n, "signing_context"), ue(r, "signingContext")];
  if (!i.some(q_)) return;
  Xs(e, "signingContext") && Xs(e, "signing_context") && ke("multiple direct context aliases");
  const o = /* @__PURE__ */ new Map();
  for (const a of i) Zg(a, o);
  const s = ue(ue(e, "material"), "envelope");
  if (s && typeof s == "object") {
    const a = Reflect.ownKeys(s);
    a.length > 128 && ke("material envelope field budget exceeded");
    for (const c of a) {
      const l = Object.getOwnPropertyDescriptor(s, c)?.value;
      typeof l == "string" && l.length > 262144 && ke("material envelope string exceeded");
    }
  }
  Nd(e, o, j_);
  for (const a of i) a !== void 0 && Yg(a);
}
const G_ = ["review.kind.bitcoinLegacyTransfer", "review.kind.bitcoinNativeTransfer"], Z_ = 2621440;
function Xg(e) {
  const t = ue(e, "review");
  if (!G_.includes(ue(t, "kind"))) return;
  const n = ue(t, "details"), r = /* @__PURE__ */ new Map();
  if (Array.isArray(n) && n.length <= 16)
    for (let i = 0; i < n.length; i++) {
      const o = ue(ue(n, String(i)), "fields");
      if (!(!Array.isArray(o) || o.length > 512))
        for (let s = 0; s < o.length; s++) {
          const a = ue(o, String(s));
          ue(a, "label") === "review.field.parentTransaction" && (We(ue(a, "value"), co, "parentTransaction"), r.set(a, "value"));
        }
    }
  Nd(e, r, Z_, 1);
}
function Xn(e) {
  if (!e || typeof e != "object") return !1;
  const t = e.kind;
  return t === "bitcoin-p2pkh-v1" || t === "bitcoin-p2wpkh-v1";
}
function le(e) {
  throw new A("invalid_payload", e);
}
function Kf(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && le(`${t} must be an object`), e;
}
function Ff(e, t, n) {
  (Object.keys(e).length !== t.length || t.some((r) => !Object.hasOwn(e, r))) && le(`${n} has unsupported or missing fields`);
}
function jf(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < t || e > n) && le(`${r} is outside its integer range`), e;
}
function Kr(e) {
  return de(de(e));
}
function nl(e) {
  return Y(Kr(e).reverse());
}
function Ud(e) {
  We(e, 33, "selected public key", 33), /^(02|03)/.test(e) || le("selected public key must be compressed secp256k1");
  const t = Ge(e);
  try {
    pe.Point.fromBytes(t).assertValidity();
  } catch {
    le("selected public key is not a secp256k1 point");
  }
  return t;
}
function Fo(e) {
  const t = tl(Ud(e));
  return {
    p2pkh: we(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    p2wpkh: we(new Uint8Array([0, 20]), t),
    p2tr: we(new Uint8Array([81, 32]), dy(e))
  };
}
function Y_(e) {
  const t = We(e, co, "parentTransaction"), n = Ge(t);
  let r = 0;
  function i(f) {
    (!Number.isSafeInteger(f) || f < 0 || f > n.length - r) && le("funding transaction is truncated");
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
    return (h === 253 && y < 253n || h === 254 && y < 65536n || h === 255 && y < 4294967296n) && le(`funding ${p} has a nonminimal CompactSize`), (y > BigInt(Number.MAX_SAFE_INTEGER) || y > BigInt(f)) && le(`funding ${p} exceeds its bound`), Number(y);
  }
  i(4);
  const a = s(128, "input count");
  a === 0 && le("funding transaction must have 1..128 inputs, without witness serialization");
  for (let f = 0; f < a; f++)
    i(36), i(s(1e4, "input script length")), i(4);
  const c = s(128, "output count");
  c === 0 && le("funding transaction must have 1..128 outputs");
  const l = [];
  let d = 0n;
  for (let f = 0; f < c; f++) {
    const p = o(8);
    d += p, (p > ci || d > ci) && le("funding output amount/total exceeds the Bitcoin money range");
    const h = i(s(1e4, "output script length"));
    l.push({ amountSats: p, scriptPubKey: h });
  }
  i(4), r !== n.length && le("funding transaction has trailing bytes or witnesses");
  const u = Kr(n);
  return { raw: n, outputs: l, hash: u, txid: Y(u.slice().reverse()) };
}
function X_(e, t) {
  Yg(e);
  const n = Kf(e, "Bitcoin signingContext"), r = Kf(n.prevout, "Bitcoin prevout");
  Object.hasOwn(r, "parentTransaction") && We(r.parentTransaction, co, "parentTransaction"), Ff(n, ["kind", "addressType", "network", "unsignedTransaction", "prevout", "sighashType", "digestAlgorithm", "digest"], "Bitcoin signingContext");
  const i = n.kind === "bitcoin-p2pkh-v1";
  return (!i && n.kind !== "bitcoin-p2wpkh-v1" || n.addressType !== (i ? "p2pkh" : "p2wpkh") || n.digestAlgorithm !== (i ? "bitcoin-legacy-sighash-all" : "bitcoin-bip143-sighash-all") || n.sighashType !== 1) && le("Bitcoin context kind/type/algorithm/SIGHASH_ALL mismatch"), zg.includes(n.network) || le("Bitcoin network is invalid"), We(n.unsignedTransaction, 137, "unsignedTransaction"), We(n.digest, 32, "digest", 32), n.digest !== t && le("Bitcoin context digest differs from request digest"), Ff(r, i ? ["parentTransaction", "txid", "vout", "amountSats", "scriptPubKey"] : ["amountSats", "scriptPubKey"], "Bitcoin prevout"), jf(r.amountSats, 1, Number(ci), "prevout amount"), We(r.scriptPubKey, i ? 25 : 22, "prevout script", i ? 25 : 22), i && (We(r.txid, 32, "parent txid", 32), jf(r.vout, 0, 4294967295, "prevout vout")), n;
}
function J_(e) {
  return we(...e.outputs.map((t) => we(Ys(t.amountSats), new Uint8Array([t.scriptPubKey.length]), t.scriptPubKey)));
}
function Q_(e, t, n, r) {
  t !== "p2pkh" && t !== "p2wpkh" && le("unsupported ECDSA Bitcoin type");
  const i = we(e.prevoutHashLe, je(e.prevoutIndex)), o = we(new Uint8Array([r.length]), r), s = J_(e), a = t === "p2pkh" ? we(je(2), new Uint8Array([1]), i, o, je(e.sequence), new Uint8Array([e.outputs.length]), s, je(e.locktime), je(1)) : we(je(2), Kr(i), Kr(je(e.sequence)), i, o, Ys(n), je(e.sequence), Kr(s), je(e.locktime), je(1));
  return Y(Kr(a));
}
function e3(e, t) {
  return e === "p2pkh" ? { min: t + 44, max: t + 107 } : { min: Math.ceil((4 * t + 47) / 4), max: Math.ceil((4 * t + 110) / 4) };
}
function Jg(e, t, n) {
  const r = 100n * e / BigInt(n), i = (100n * e + BigInt(t) - 1n) / BigInt(t), o = (s) => `${s / 100n}.${(s % 100n).toString().padStart(2, "0")}`;
  return { lo100: r, hi100: i, lower: o(r), upper: o(i) };
}
function Qg(e, t, n) {
  return e <= 0n && le("transaction fee must be positive"), e > 10000n * BigInt(n) && le("transaction fee exceeds the conservative 10,000 sat/vB ceiling"), e > 100n * BigInt(n) || 100n * e > 2n * t;
}
function em(e, t, n, r) {
  const i = X_(e, t), o = jg(i.unsignedTransaction), s = Fo(n), a = s[i.addressType];
  let c;
  if (i.kind === "bitcoin-p2pkh-v1") {
    const g = i.prevout;
    c = Y_(g.parentTransaction), (!Zr(o.prevoutHashLe, c.hash) || g.txid !== c.txid || g.vout !== o.prevoutIndex || g.vout >= c.outputs.length) && le("Legacy parent txid/outpoint/vout mismatch");
    const b = c.outputs[g.vout];
    (b.amountSats <= 0n || b.amountSats !== BigInt(g.amountSats) || Y(b.scriptPubKey) !== g.scriptPubKey) && le("Legacy selected parent amount/script mismatch");
  }
  i.prevout.scriptPubKey !== Y(a) && le("prevout script does not match the selected key/type");
  const l = Q_(o, i.addressType, BigInt(i.prevout.amountSats), s.p2pkh);
  l !== i.digest && le("Bitcoin digest differs from independently computed SIGHASH_ALL");
  const d = r ?? { p2pkh: n, p2wpkh: n, p2tr: n };
  d[i.addressType] !== n && le("selected BTC purpose point differs from selected key");
  const u = r ? [Fo(d.p2pkh).p2pkh, Fo(d.p2wpkh).p2wpkh, Fo(d.p2tr).p2tr] : Object.values(s), f = o.outputs.flatMap((g, b) => u.some((O) => Zr(O, g.scriptPubKey)) ? [b] : []);
  f.length > 1 && le("transaction must not have more than one same-key/account return OUTPUT");
  const p = BigInt(i.prevout.amountSats), h = p - o.outputs.reduce((g, b) => g + b.amountSats, 0n), y = e3(i.addressType, o.raw.length), w = Qg(h, p, y.min), m = f.length ? o.outputs[f[0]].amountSats : 0n;
  return {
    context: i,
    transaction: o,
    digest: l,
    publicKey: n,
    facts: {
      network: i.network,
      addressType: i.addressType,
      spendingAddress: Qi(i.network, a),
      inputTxid: Y(o.prevoutHashLe.slice().reverse()),
      inputVout: o.prevoutIndex,
      inputAmountSats: p,
      prevoutScriptPubKey: i.prevout.scriptPubKey,
      scriptCode: Y(s.p2pkh),
      serializedScriptCode: `19${Y(s.p2pkh)}`,
      outputs: o.outputs.map((g, b) => ({ index: b, address: Qi(i.network, g.scriptPubKey), kind: g.kind, amountSats: g.amountSats, scriptPubKey: Y(g.scriptPubKey), returned: f.includes(b) })),
      feeSats: h,
      vsize: y,
      rate: Jg(h, y.min, y.max),
      highFeeWarning: w,
      returnedSats: m,
      netLeavingSats: p - m,
      sequence: o.sequence,
      signalsRbf: o.sequence === 4294967293,
      locktime: o.locktime,
      unsignedTransaction: i.unsignedTransaction,
      unsignedTemplateHash: nl(o.raw),
      ...c ? { parent: { transaction: i.kind === "bitcoin-p2pkh-v1" ? i.prevout.parentTransaction : "", txid: c.txid, byteLength: c.raw.length } } : {}
    }
  };
}
function t3(e, t, n) {
  const r = We(e, 71, "DER signature");
  r.length < 16 && le("DER signature must be 8..71 bytes"), We(t, 32, "digest", 32);
  const i = Ud(n), o = Ge(r);
  try {
    const s = pe.Signature.fromBytes(o, "der");
    (s.r <= 0n || s.s <= 0n || s.hasHighS() || !Zr(s.toBytes("der"), o) || !pe.verify(o, Ge(t), i, { prehash: !1, lowS: !0, format: "der" })) && le("invalid strict low-S DER signature for selected point/digest");
  } catch {
    le("invalid strict low-S DER signature for selected point/digest");
  }
  return o;
}
function n3(e, t, n, r, i) {
  const o = em(e, t, n, i), s = t3(r, o.digest, n), a = o.transaction, c = Ud(n), l = we(s, new Uint8Array([1]));
  let d, u;
  if (o.context.addressType === "p2pkh") {
    const h = we(new Uint8Array([l.length]), l, new Uint8Array([33]), c);
    d = we(a.raw.subarray(0, 41), new Uint8Array([h.length]), h, a.raw.subarray(42)), u = 4 * d.length, d.length !== a.raw.length + s.length + 36 && le("Legacy signed size closure failed");
  } else {
    const h = we(new Uint8Array([2, l.length]), l, new Uint8Array([33]), c);
    d = we(a.raw.subarray(0, 4), new Uint8Array([0, 1]), a.raw.subarray(4, a.raw.length - 4), h, a.raw.subarray(a.raw.length - 4)), u = 3 * a.raw.length + d.length, u !== 4 * a.raw.length + s.length + 39 && le("Native signed weight closure failed");
  }
  const f = Math.ceil(u / 4);
  (f < o.facts.vsize.min || f > o.facts.vsize.max) && le("signed vsize is outside its conservative range");
  const p = Qg(o.facts.feeSats, o.facts.inputAmountSats, f);
  return {
    signature: Y(s),
    signedTransaction: Y(d),
    weight: u,
    vsize: f,
    txid: nl(o.context.addressType === "p2wpkh" ? a.raw : d),
    wtxid: nl(d),
    feeSats: o.facts.feeSats,
    rate: Jg(o.facts.feeSats, f, f),
    highFeeWarning: p || o.facts.highFeeWarning
  };
}
const is = Object.freeze({
  // The source now includes authenticated fresh-UV/key proof and one-sign local
  // closure for BOTH new kinds. Release/pin registry enablement remains separate.
  ordinaryInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  hdInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  ecdsaReturnTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"])
});
function r3(e = is) {
  return ["p2pkh", "p2wpkh", "p2tr"].every((t) => e.ordinaryInputTypes.includes(t));
}
const tm = "11111111111111111111111111111111", nm = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", i3 = "SysvarRecentB1ockHashes11111111111111111111", o3 = 2, s3 = 4, a3 = 3, c3 = 12;
function un(e) {
  return { decoded: null, undecodedReason: e };
}
function rm(e, t) {
  let n = 0n;
  for (let r = 7; r >= 0; r -= 1) n = n << 8n | BigInt(e[t + r]);
  return n.toString();
}
function Dd(e) {
  const t = [];
  for (const n of e) {
    if (n.source !== "static") return null;
    t.push(n.address);
  }
  return t;
}
function l3(e, t) {
  const n = t.length >= 4 ? (t[0] | t[1] << 8 | t[2] << 16 | t[3] << 24) >>> 0 : -1;
  return n === o3 && t.length === 12 ? d3(e, t) : n === s3 && t.length === 4 ? u3(e) : un("unsupported_instruction");
}
function d3(e, t) {
  if (e.length !== 2) return un("unsupported_instruction");
  const n = Dd(e);
  if (!n) return un("unresolved_account");
  const [r, i] = n;
  return { decoded: { kind: "system-transfer", source: r, destination: i, lamports: rm(t, 4) }, undecodedReason: null };
}
function u3(e) {
  if (e.length !== 3) return un("unsupported_instruction");
  const t = Dd(e);
  if (!t) return un("unresolved_account");
  const [n, r, i] = t;
  return r !== i3 ? un("unsupported_instruction") : { decoded: { kind: "system-advance-nonce", nonceAccount: n, recentBlockhashesSysvar: r, nonceAuthority: i }, undecodedReason: null };
}
function f3(e, t) {
  const n = t.length === 9 && t[0] === a3 && e.length === 3, r = t.length === 10 && t[0] === c3 && e.length === 4;
  if (!n && !r) return un("unsupported_instruction");
  const i = Dd(e);
  if (!i) return un("unresolved_account");
  const o = rm(t, 1);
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
function p3(e, t, n) {
  return e === tm ? l3(t, n) : e === nm ? f3(t, n) : un("unsupported_program");
}
const h3 = 32, pc = 512, Si = 256, Vf = 8, im = 3, om = /* @__PURE__ */ new Map([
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
]), sm = /* @__PURE__ */ new Set(["1", "10", "8453", "42161", "11155111", "11155420", "84532", "421614"]);
function am(e) {
  return om.has(e) ? [] : ["review.note.unknownChain"];
}
function cm(e) {
  const t = om.get(e);
  return t === void 0 ? e : `${e} · ${t}`;
}
function Js(e) {
  return typeof e == "object" && e !== null && !Array.isArray(e);
}
function lm(e) {
  if (typeof e == "bigint") return e;
  if (typeof e != "string" && typeof e != "number" && typeof e != "boolean" && !Array.isArray(e)) return null;
  try {
    return BigInt(e);
  } catch {
    return null;
  }
}
function Vn(e, t) {
  if (/^u?int\d*$/.test(e)) {
    const n = lm(t);
    return n === null ? JSON.stringify(t) ?? String(t) : n.toString();
  }
  return typeof t == "string" ? t : JSON.stringify(t) ?? String(t);
}
class qf extends Error {
}
function Qs(e, t, n, r, i, o) {
  if (i > h3) {
    o.omitted += 1;
    return;
  }
  const s = e[t];
  if (s !== void 0) {
    if (!Object.hasOwn(e, t) || !Array.isArray(s) || n === null || n === void 0) throw new qf(r);
    const a = Object(n), c = new Set(s.map((l) => l.name));
    for (const l of s) Qs(e, l.type, a[l.name], r ? `${r}.${l.name}` : l.name, i + 1, o);
    if (typeof n == "object")
      for (const l of Object.keys(n)) c.has(l) || o.uncovered.push(r ? `${r}.${l}` : l);
    return;
  }
  if (t !== "bytes" && t !== "string" && t.endsWith("]")) {
    if (!Array.isArray(n)) throw new qf(r);
    const a = t.slice(0, t.lastIndexOf("["));
    n.length === 0 && o.covered.push({ path: r, type: t, value: "[]" }), n.forEach((c, l) => Qs(e, a, c, `${r}[${l}]`, i + 1, o));
    return;
  }
  o.covered.push({ path: r, type: t, value: Vn(t, n) });
}
function w3(e, t) {
  const n = /* @__PURE__ */ new Set(), r = (i) => {
    const o = /^\w*/.exec(i)[0];
    if (!(n.has(o) || !e[o])) {
      n.add(o);
      for (const s of e[o]) r(s.type);
    }
  };
  return r(t), n;
}
const dm = [["token", "address"], ["amount", "uint160"], ["expiration", "uint48"], ["nonce", "uint48"]], um = [["token", "address"], ["amount", "uint256"]], y3 = { primaryType: "Permit", types: { Permit: [["owner", "address"], ["spender", "address"], ["value", "uint256"], ["nonce", "uint256"], ["deadline", "uint256"]] } }, g3 = { primaryType: "PermitSingle", types: { PermitSingle: [["details", "PermitDetails"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: dm } }, m3 = { primaryType: "PermitBatch", types: { PermitBatch: [["details", "PermitDetails[]"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: dm } }, b3 = {
  primaryType: "PermitTransferFrom",
  types: { PermitTransferFrom: [["permitted", "TokenPermissions"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: um }
}, v3 = {
  primaryType: "PermitBatchTransferFrom",
  types: { PermitBatchTransferFrom: [["permitted", "TokenPermissions[]"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: um }
};
function _i(e, t, n) {
  if (t !== n.primaryType) return !1;
  const r = w3(e, t), i = Object.keys(n.types);
  return r.size !== i.length || !i.every((o) => r.has(o)) ? !1 : i.every((o) => {
    const s = e[o], a = n.types[o];
    return Array.isArray(s) && s.length === a.length && s.every((c, l) => c.name === a[l][0] && c.type === a[l][1]);
  });
}
const Wf = (1n << 256n) - 1n, x3 = (1n << 160n) - 1n;
function hc(e, t, n, r, i) {
  const o = lm(t), s = o === n;
  return {
    field: {
      label: e,
      ...i === void 0 ? {} : { index: i },
      value: o === null ? Vn("string", t) : o.toString(),
      ...s ? { shownAs: r, notes: ["review.note.exactInDetails"] } : { notes: ["review.note.rawTokenUnits"] }
    },
    isMax: s
  };
}
function tr(e) {
  return typeof e == "string" ? e : Vn("string", e);
}
function wc(e, t, n) {
  return { label: e, value: Vn("uint256", t), time: "unix-seconds", notes: [n] };
}
function Gf(e) {
  const t = e.filter((o) => o.isMax), n = e.filter((o) => !o.isMax), r = n.slice(0, Math.max(0, im - t.length)), i = n.length - r.length;
  return {
    rows: [
      ...[...t, ...r].flatMap((o) => o.rows()),
      ...i > 0 ? [{ label: "review.field.moreTokens", value: "", notes: [{ key: "review.note.moreEntriesInDetails", count: i }] }] : []
    ],
    maxima: t.length
  };
}
function Zf(e, t, n, r) {
  return t.maxima <= im ? [e, ...t.rows, r] : [
    e,
    { label: "review.field.maxEntries", value: String(t.maxima), notes: [{ key: "review.note.ofEntries", count: n }] },
    r,
    ...t.rows
  ];
}
function k3(e, t, n) {
  const r = ["review.warning.tokenAuthorization"];
  if (_i(e, t, y3)) {
    const s = hc("review.field.permitAmount", n.value, Wf, "review.value.unlimited");
    return {
      kind: "review.kind.erc2612Permit",
      warnings: s.isMax ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: [
        { label: "review.field.spender", value: tr(n.spender), elide: !0 },
        s.field,
        wc("review.field.permitDeadline", n.deadline, "review.note.permitDeadline")
      ],
      identity: [
        { label: "review.field.permitOwner", value: tr(n.owner), elide: !0 },
        { label: "review.field.permitNonce", value: Vn("uint256", n.nonce) }
      ]
    };
  }
  const i = _i(e, t, g3);
  if (i || _i(e, t, m3)) {
    const s = i ? [n.details] : Array.isArray(n.details) ? n.details : [], a = Gf(s.map((c, l) => {
      const d = Js(c) ? c : {}, u = hc("review.field.permitTokenAmount", d.amount, x3, "review.value.unlimited", l + 1);
      return {
        isMax: u.isMax,
        rows: () => [
          u.field,
          { label: "review.field.permitToken", index: l + 1, value: tr(d.token), elide: !0 },
          { label: "review.field.permitExpiration", index: l + 1, value: Vn("uint48", d.expiration), notes: ["review.note.permit2Expiration"] }
        ]
      };
    }));
    return {
      kind: "review.kind.permit2Allowance",
      warnings: a.maxima > 0 ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: Zf(
        { label: "review.field.spender", value: tr(n.spender), elide: !0 },
        a,
        s.length,
        wc("review.field.signatureDeadline", n.sigDeadline, "review.note.signatureDeadline")
      ),
      identity: []
    };
  }
  const o = _i(e, t, b3);
  if (o || _i(e, t, v3)) {
    const s = o ? [n.permitted] : Array.isArray(n.permitted) ? n.permitted : [], a = Gf(s.map((c, l) => {
      const d = Js(c) ? c : {}, u = hc("review.field.permitTokenAmount", d.amount, Wf, "review.value.maximumOneTime", l + 1);
      return {
        isMax: u.isMax,
        rows: () => [u.field, { label: "review.field.permitToken", index: l + 1, value: tr(d.token), elide: !0 }]
      };
    }));
    return {
      kind: "review.kind.permit2Transfer",
      warnings: a.maxima > 0 ? ["review.warning.oneTimeTransfer", "review.warning.maximumOneTimeTransfer"] : ["review.warning.oneTimeTransfer"],
      summary: Zf(
        // The Permit2 contract signs msg.sender as the spender; this is the value in the message.
        { label: "review.field.spender", value: tr(n.spender), elide: !0 },
        a,
        s.length,
        wc("review.field.permitDeadline", n.deadline, "review.note.signatureDeadline")
      ),
      identity: [{ label: "review.field.permitNonce", value: Vn("uint256", n.nonce) }]
    };
  }
  return null;
}
function fm(e) {
  return e.length <= pc ? { name: e } : { name: `${e.slice(0, pc / 2)} … ${e.slice(-pc / 4)}`, notes: ["review.note.pathShortened"] };
}
function yc(e) {
  const { name: t, notes: n } = fm(`${e.path} (${e.type})`);
  return { label: "review.field.typedField", name: t, value: e.value, ...n ? { notes: n } : {} };
}
function E3(e, t) {
  const n = e, r = Js(n.domain) ? n.domain : {}, i = n.types, o = {
    EIP712Domain: Lg({ domain: r }),
    ...i
  }, s = va(t.publicKey).eth;
  if (!s) throw new Error("EIP-712 review requires a secp256k1 signing key");
  const a = { covered: [], uncovered: [], omitted: 0 };
  Qs(o, "EIP712Domain", r, "domain", 0, a);
  const c = a.covered, l = a.uncovered, d = new Set(o.EIP712Domain.map((H) => H.name)), u = (H, L) => {
    if (!Object.hasOwn(r, H)) return [];
    const T = d.has(H), N = o.EIP712Domain.find((k) => k.name === H), D = T && N ? Vn(N.type, r[H]) : tr(r[H]);
    return [{
      label: L,
      value: H === "chainId" ? cm(D) : D,
      notes: [...H === "chainId" ? am(D) : [], ...T ? [] : ["review.note.notInTypedHash"]]
    }];
  }, f = n.primaryType !== "EIP712Domain", p = Js(n.message) ? n.message : {}, h = { covered: [], uncovered: l, omitted: 0 };
  f ? Qs(o, n.primaryType, n.message, "", 0, h) : n.message !== void 0 && l.push("message");
  const y = h.covered, w = a.omitted + h.omitted;
  let m = null;
  try {
    m = f ? k3(o, n.primaryType, p) : null;
  } catch {
    m = null;
  }
  const g = y.slice(0, Vf).map((H) => H.type === "address" ? { ...yc(H), elide: !0 } : yc(H)), b = Math.max(0, y.length - Vf) + w;
  b > 0 && g.push({ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInstructionsInDetails", count: b }] });
  const O = (H, L = 0) => {
    const T = Math.max(0, H.length - Si) + L;
    return [
      ...H.slice(0, Si).map(yc),
      ...T > 0 ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: T }] }] : []
    ];
  }, B = JSON.stringify(n, null, 2), C = [
    { title: "review.group.typedDomain", fields: O(c, a.omitted) },
    ...f ? [{ title: "review.group.typedMessage", fields: O(y, h.omitted) }] : [],
    ...l.length > 0 ? [{
      title: "review.group.notInTypedHash",
      fields: [
        ...l.slice(0, Si).map((H) => {
          const L = fm(H);
          return { label: "review.field.typedField", name: L.name, value: "", notes: ["review.note.notInTypedHash", ...L.notes ?? []] };
        }),
        ...l.length > Si ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: l.length - Si }] }] : []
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
    details: C
  };
}
const Yf = 3, Xf = 3, A3 = 3;
function pm(e) {
  return e === tm ? ["review.note.systemProgram"] : e === nm ? ["review.note.tokenProgram"] : [];
}
function lo(e) {
  return e.length / 2;
}
function hm(e) {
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
function S3(e) {
  return e.kind === "spl-transfer-checked" ? "TransferChecked" : "Transfer";
}
function Jf(e) {
  return {
    label: "review.field.undecodedInstruction",
    value: e.programId,
    notes: [{ key: "review.note.dataBytes", count: lo(e.dataHex) }, "review.note.notDecoded"]
  };
}
function _3(e, t) {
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
function Qf(e) {
  return e === 0 ? [] : [{ label: "review.field.durableNonce", value: "", ...e > 1 ? { notes: [{ key: "review.note.nonceAdvances", count: e }] } : {} }];
}
function I3(e) {
  const t = hm(e).map((r) => r.label === "review.field.amount" ? r : { ...r, elide: !0 }), n = ["review.field.amount", "review.field.to", "review.field.toTokenAccount", "review.field.mint", "review.field.from", "review.field.fromTokenAccount"];
  return [...t].sort((r, i) => n.indexOf(r.label) - n.indexOf(i.label));
}
const ea = (e) => e.kind !== "system-advance-nonce";
function T3(e) {
  if (e.instructions.length === 1) {
    const [s] = e.instructions;
    return s.decoded ? ea(s.decoded) ? I3(s.decoded) : Qf(1) : [{ ...Jf(s), elide: !0 }];
  }
  let t = 0, n = 0, r = 0;
  const i = e.instructions.flatMap((s) => {
    const a = s.decoded;
    return a && ea(a) ? (t += 1, t <= Yf ? _3(a, t) : []) : a ? (n += 1, []) : (r += 1, r <= Xf ? [{ ...Jf(s), elide: !0 }] : []);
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
    ...o("review.field.moreTransfers", "review.note.moreInDetails", t, Yf),
    ...o("review.field.moreUndecoded", "review.note.moreInstructionsInDetails", r, Xf),
    ...Qf(n)
  ];
}
function B3(e) {
  return ea(e) ? [
    { label: "review.field.instruction", value: S3(e) },
    ...hm(e),
    ...e.kind === "system-transfer" ? [] : [{ label: "review.field.authority", value: e.authority }]
  ] : [
    { label: "review.field.instruction", value: "AdvanceNonceAccount" },
    { label: "review.field.nonceAccount", value: e.nonceAccount },
    { label: "review.field.recentBlockhashesSysvar", value: e.recentBlockhashesSysvar },
    { label: "review.field.nonceAuthority", value: e.nonceAuthority }
  ];
}
function P3(e) {
  return e.map((t) => t.index).join(", ");
}
function $3(e) {
  const t = e.decoded, n = {
    label: "review.field.data",
    value: e.dataHex,
    notes: [{ key: "review.note.bytes", count: lo(e.dataHex) }, ...t ? [] : ["review.note.notDecoded"]]
  };
  return {
    title: "review.group.instruction",
    index: e.index + 1,
    fields: [
      { label: "review.field.program", value: e.programId, notes: pm(e.programId) },
      ...t ? B3(t) : [],
      { label: "review.field.accountIndexes", value: P3(e.accounts) },
      n
    ]
  };
}
function O3(e) {
  const t = e.instructions.length === 1 ? e.instructions[0].decoded : null;
  return {
    kind: !t || !ea(t) ? "review.kind.solanaTransaction" : t.kind === "system-transfer" ? "review.kind.solanaSystemTransfer" : "review.kind.solanaTokenTransfer",
    signer: { label: "review.field.signingKey", value: e.expectedSigner.address, elide: !0 },
    summary: T3(e),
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
            ...pm(n.address)
          ]
        }))
      },
      ...e.instructions.map($3),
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
function rl(e) {
  return sm.has(e.chainId) ? { label: "review.field.value", value: e.value, native: "eth" } : { label: "review.field.value", value: e.value, notes: ["review.note.wei"] };
}
function wm(e) {
  return e.to === null ? { label: "review.field.contract", value: "", notes: ["review.note.contractCreation"] } : { label: "review.field.contract", value: e.to };
}
function ym(e) {
  return (e.decoded?.arguments ?? []).map((t, n) => ({
    label: "review.field.argument",
    index: n + 1,
    name: `${t.name} (${t.type})`,
    value: t.value
  }));
}
function R3(e) {
  if (e.decoded) {
    const n = { label: "review.field.call", value: e.decoded.signature }, r = ym(e).map((i) => i.name?.endsWith(" (address)") ? { ...i, elide: !0 } : i);
    return r.length <= A3 ? [n, ...r] : [{ ...n, notes: [{ key: "review.note.argumentsInDetails", count: r.length }] }];
  }
  if (e.calldata === "0x") return [];
  const t = [{ key: "review.note.dataBytes", count: e.calldataBytes }, "review.note.notDecoded"];
  return e.to === null || e.selector === null ? [{ label: "review.field.initCode", value: "", notes: t }] : [{ label: "review.field.selector", value: e.selector, notes: t }];
}
const ep = ((1n << 256n) - 1n).toString();
function C3(e) {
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
    const i = r.value === ep;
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
    const i = r.value === ep;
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
function L3(e) {
  const t = { label: "review.field.chainId", value: cm(e.chainId), notes: am(e.chainId) };
  if (e.to !== null && e.calldata === "0x")
    return { kind: "review.kind.evmTransaction", summary: [sm.has(e.chainId) ? { label: "review.field.nativeTransfer", value: e.value, native: "eth", unit: "symbol", to: e.to } : { label: "review.field.nativeTransfer", value: e.value, notes: ["review.note.wei"], to: e.to }, t] };
  const n = C3(e);
  return n ? {
    kind: n.kind,
    ...n.warnings ? { warnings: n.warnings } : {},
    // The native value the transaction carries, as encoded, never assumed to be zero.
    summary: [...n.lead, { label: "review.field.tokenContract", value: e.to, elide: !0 }, rl(e), t]
  } : { kind: "review.kind.evmTransaction", summary: [{ ...wm(e), elide: !0 }, rl(e), ...R3(e), t] };
}
function H3(e, t) {
  const n = va(t.publicKey).eth;
  if (!n) throw new Error("EVM review requires a secp256k1 signing key");
  const r = (a, c) => c === void 0 ? [] : [{ label: a, value: c, notes: ["review.note.wei"] }], { kind: i, summary: o, warnings: s } = L3(e);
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
          wm(e),
          rl(e),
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
          ...ym(e)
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
            notes: [{ key: "review.note.bytes", count: lo(e.unsignedTransactionHex) - 1 }],
            raw: !0
          },
          { label: "review.field.digest", value: `0x${t.digest}` }
        ]
      }
    ]
  };
}
function gm(e, t) {
  return [...e.filter((n) => !t(n)), ...e.filter(t)];
}
function N3(e, t) {
  const n = (s) => s.toString(), r = { label: "review.field.network", value: e.network, notes: ["review.note.requesterNetwork"] }, i = gm(e.outputs, (s) => s.sameKey).map((s) => s.sameKey ? { label: "review.field.returnToKey", value: n(s.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(s.amountSats), native: "btc", unit: "symbol", to: s.address }), o = e.outputs.filter((s) => !s.sameKey).map((s) => ({ label: "review.field.recipientAddress", value: s.address }));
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
            notes: [{ key: "review.note.bytes", count: lo(e.unsignedTransaction) }],
            raw: !0
          },
          { label: "review.field.prevoutScript", value: e.prevoutScriptPubKey }
        ]
      }
    ]
  };
}
const tp = {
  p2pkh: "review.note.scriptP2pkh",
  p2sh: "review.note.scriptP2sh",
  p2wpkh: "review.note.scriptP2wpkh",
  p2wsh: "review.note.scriptP2wsh",
  p2tr: "review.note.scriptP2tr"
};
function U3(e, t) {
  const n = (f) => f.toString(), r = t.boundary.kind === "account", i = e.addressType === "p2pkh", o = `${e.rate.lower} – ${e.rate.upper} sat/vB`, s = r ? "review.field.returnToAccount" : "review.field.returnToKey", a = r ? "review.field.netLeavingAccount" : "review.field.netLeaving", c = r ? "review.note.sameAccountReturn" : "review.note.sameKeyReturn", l = gm(e.outputs, (f) => f.returned).map((f) => f.returned ? { label: s, value: n(f.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(f.amountSats), native: "btc", unit: "symbol", to: f.address }), d = e.outputs.filter((f) => !f.returned).map((f) => ({ label: "review.field.recipientAddress", value: f.address })), u = i ? ["review.note.legacyAmountFromParent", "review.note.legacyNoAmountField"] : ["review.note.nativeAmountSupplied", "review.note.nativeFormOnly"];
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
          { label: "review.field.addressType", value: e.addressType, notes: [tp[e.addressType]] },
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
              notes: [tp[f.kind], f.returned ? c : "review.note.recipient"]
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
            notes: [{ key: "review.note.bytes", count: lo(e.unsignedTransaction) }],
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
function zd(e, t) {
  try {
    const n = jw(e.context.release?.derivation), r = t.accounts[n.account], i = n.chain === "bitcoin" ? n.address_type : void 0, o = i === "p2pkh" ? r.bitcoin_p2pkh : i === "p2wpkh" ? r.bitcoin_p2wpkh : r[n.chain], s = e.signingContext.kind, a = i === "p2tr" ? e.scheme === "schnorr-secp256k1-bip341-keypath" && s === "bitcoin-taproot-keypath-v1" : e.scheme === "ecdsa-secp256k1-der" && s === (i === "p2pkh" ? "bitcoin-p2pkh-v1" : "bitcoin-p2wpkh-v1");
    if (n.chain === "bitcoin" ? !a : n.chain === "solana" ? e.scheme !== "ed25519" || s !== "solana-transaction-v1" : e.scheme !== "ecdsa-secp256k1-recoverable" || s !== "evm-transaction" && s !== "eip-712-typed-data") throw new Error("protected HD chain/scheme/context mismatch");
    const c = e.context.release?.signingKey;
    if (!c || typeof c != "object" || Array.isArray(c)) throw new Error("missing protected HD signing key binding");
    const l = c;
    if (Object.keys(l).length !== 3 || typeof l.secret_id != "string" || l.secret_id.length === 0 || l.public_key !== o || e.context.release?.publicKey !== o || typeof l.envelope_sha256 != "string" || !/^[0-9a-f]{64}$/.test(l.envelope_sha256) || l.envelope_sha256 !== Zw(e.material.envelope)) throw new Error("protected HD signing identity mismatch");
    return {
      selection: n,
      publicKey: o,
      path: _s(n.chain, n.account, i),
      ...i && i !== "p2tr" ? { bitcoinReturnKeys: { p2pkh: r.bitcoin_p2pkh, p2wpkh: r.bitcoin_p2wpkh, p2tr: r.bitcoin } } : {}
    };
  } catch {
    throw new A("invalid_sign_binding", "protected HD signing requires the exact signed selection/key/envelope binding");
  }
}
async function Md(e, t) {
  if (e.context.kind !== "hd-seed") throw new Error("protected HD custody requires HD metadata");
  const n = await wi(e.sealed, e.vmk, e.context);
  let r;
  try {
    return r = Vw(n), Qu(r.seed, e.identity.selection, (i) => {
      const o = Y(e.identity.selection.chain === "solana" ? Et.getPublicKey(i) : pe.getPublicKey(i, !0));
      if (o !== e.identity.publicKey) throw new A("invalid_sign_binding", "protected HD seed does not match the selected authenticated public key");
      const s = e.identity.selection, a = e.identity.bitcoinReturnKeys;
      if (s.chain === "bitcoin" && s.address_type !== "p2tr") {
        if (!a || a[s.address_type] !== o) throw new A("invalid_sign_binding", "protected HD Bitcoin return identity is missing");
        for (const c of ["p2pkh", "p2wpkh", "p2tr"])
          c !== s.address_type && Qu(r.seed, { chain: "bitcoin", account: s.account, address_type: c }, (l) => {
            if (Y(pe.getPublicKey(l, !0)) !== a[c]) throw new A("invalid_sign_binding", "protected HD seed does not match an authenticated Bitcoin sibling point");
          });
      }
      return t(i);
    });
  } finally {
    n.fill(0), Is(r);
  }
}
async function D3(e) {
  return Md(e, (t) => e.payload.kind === "message" ? oy(t, e.payload.messageHex) : rd(t, e.payload.digest, e.request.scheme));
}
const z3 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function Ri(e) {
  let t = 0;
  for (; t < e.length && e[t] === 0; ) t += 1;
  let n = 0n;
  for (const i of e) n = n << 8n | BigInt(i);
  let r = "";
  for (; n > 0n; )
    r = z3[Number(n % 58n)] + r, n /= 58n;
  return "1".repeat(t) + r;
}
class mm extends Error {
  code;
  constructor(t, n) {
    super(n), this.name = "SolanaMessageError", this.code = t;
  }
}
const jo = 1232, np = 64, Ii = 32, M3 = 32, rp = 128, ip = 256;
function $e(e, t) {
  throw new mm(e, t);
}
function op(e) {
  let t = "";
  for (const n of e) t += n.toString(16).padStart(2, "0");
  return t;
}
function K3(e) {
  return e < 128 ? 1 : e < 16384 ? 2 : 3;
}
function F3(e, t, n = "compact-u16") {
  let r = 0;
  for (let i = 0; ; i += 1) {
    t + i >= e.length && $e("truncated", `message ends inside ${n}`);
    const o = e[t + i];
    o === 0 && i !== 0 && $e("invalid_compact_u16", `${n} is not minimally encoded`);
    const s = (o & 128) === 0;
    if (i === 2 && !s && $e("invalid_compact_u16", `${n} is longer than three bytes`), r |= (o & 127) << 7 * i, r > 65535 && $e("invalid_compact_u16", `${n} exceeds 65535`), s) return { value: r, length: i + 1 };
  }
}
class j3 {
  bytes;
  offset = 0;
  constructor(t) {
    this.bytes = t;
  }
  get remaining() {
    return this.bytes.length - this.offset;
  }
  u8(t) {
    return this.remaining < 1 && $e("truncated", `message ends before ${t}`), this.bytes[this.offset++];
  }
  take(t, n) {
    this.remaining < t && $e("truncated", `message ends inside ${n}`);
    const r = this.bytes.subarray(this.offset, this.offset + t);
    return this.offset += t, r;
  }
  compactU16(t) {
    const { value: n, length: r } = F3(this.bytes, this.offset, t);
    return this.offset += r, n;
  }
}
function bm(e) {
  if (typeof e == "object" && e !== null) {
    for (const t of Object.values(e)) bm(t);
    Object.freeze(e);
  }
  return e;
}
function V3(e, t) {
  e instanceof Uint8Array || $e("invalid_input", "message must be a byte array"), (!(t instanceof Uint8Array) || t.length !== Ii) && $e("invalid_input", "expected public key must be 32 bytes"), e.length > jo - 1 - np && $e("packet_too_large", `message of ${e.length} bytes cannot fit a ${jo}-byte transaction`);
  const n = new Uint8Array(e), r = Ri(new Uint8Array(t)), i = new j3(n), o = i.u8("message prefix");
  let s = "legacy", a = o;
  if ((o & rp) !== 0) {
    const T = o & ~rp;
    T !== 0 && $e("unsupported_version", `Solana message version ${T} is not supported`), s = "v0", a = i.u8("required signature count");
  }
  const c = i.u8("read-only signed account count"), l = i.u8("read-only unsigned account count"), d = i.compactU16("account key count"), u = i.take(d * Ii, "account keys"), f = Array.from({ length: d }, (T, N) => Ri(u.subarray(N * Ii, (N + 1) * Ii))), p = Ri(i.take(M3, "recent blockhash")), h = [];
  for (let T = i.compactU16("instruction count"); T > 0; T -= 1) {
    const N = i.u8("instruction program id index"), D = i.take(i.compactU16("instruction account count"), "instruction account indexes"), k = i.take(i.compactU16("instruction data length"), "instruction data");
    h.push({ programIdIndex: N, accountIndexes: D, data: k });
  }
  const y = [];
  if (s === "v0")
    for (let T = i.compactU16("address table lookup count"); T > 0; T -= 1) {
      const N = i.take(Ii, "address table key"), D = i.take(i.compactU16("writable lookup index count"), "writable lookup indexes"), k = i.take(i.compactU16("read-only lookup index count"), "read-only lookup indexes");
      y.push({ accountKey: N, writableIndexes: D, readonlyIndexes: k });
    }
  i.remaining !== 0 && $e("trailing_bytes", `${i.remaining} bytes follow the message`), a + l > d && $e("invalid_header", "header counts more signed and read-only unsigned accounts than the message carries"), c >= a && $e("invalid_header", "header leaves no writable signer to pay the fee");
  let w = 0, m = 0;
  for (const T of y)
    T.writableIndexes.length + T.readonlyIndexes.length === 0 && $e("invalid_address_table_lookup", "an address table lookup loads no account"), w += T.writableIndexes.length, m += T.readonlyIndexes.length;
  const g = d + w + m;
  g > ip && $e("invalid_address_table_lookup", `message addresses ${g} accounts; the limit is ${ip}`);
  for (const T of h) {
    (T.programIdIndex === 0 || T.programIdIndex >= d) && $e("invalid_program_id_index", `instruction program id index ${T.programIdIndex} is not a static non-payer key`);
    for (const N of T.accountIndexes)
      N >= g && $e("invalid_account_index", `instruction account index ${N} is outside the message's ${g} accounts`);
  }
  const b = K3(a) + a * np + n.length;
  b > jo && $e("packet_too_large", `signed transaction would be ${b} bytes; the limit is ${jo}`);
  const O = f.indexOf(r);
  (O === -1 || O >= a) && $e("signer_not_required", "the expected key is not a required signer of this message");
  const B = f.map((T, N) => ({
    index: N,
    address: T,
    signer: N < a,
    writable: N < a ? N < a - c : N < d - l
  })), C = y.map((T) => ({
    accountKey: Ri(T.accountKey),
    writableIndexes: Array.from(T.writableIndexes),
    readonlyIndexes: Array.from(T.readonlyIndexes)
  })), H = (T) => {
    if (T < d) return { source: "static", ...B[T] };
    const N = T - d < w;
    let D = T - d - (N ? 0 : w);
    for (const [k, E] of C.entries()) {
      const x = N ? E.writableIndexes : E.readonlyIndexes;
      if (D < x.length)
        return { source: "lookup", index: T, lookupIndex: k, accountKey: E.accountKey, tableIndex: x[D], writable: N };
      D -= x.length;
    }
    throw new Error("account index was validated against the lookup tables");
  }, L = h.map((T, N) => {
    const D = f[T.programIdIndex], k = Array.from(T.accountIndexes, H);
    return {
      index: N,
      programIdIndex: T.programIdIndex,
      programId: D,
      accounts: k,
      dataHex: op(T.data),
      ...p3(D, k, T.data)
    };
  });
  return bm({
    version: s,
    messageHex: op(n),
    messageLength: n.length,
    transactionLength: b,
    header: { numRequiredSignatures: a, numReadonlySignedAccounts: c, numReadonlyUnsignedAccounts: l },
    feePayer: f[0],
    expectedSigner: { index: O, address: r, isFeePayer: O === 0 },
    staticAccountKeys: B,
    recentBlockhash: p,
    instructions: L,
    addressTableLookups: C,
    hasUndecodedContent: C.length > 0 || L.some((T) => T.decoded === null)
  });
}
function Hn(e, t) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new A("invalid_payload", `${t} must be an object`);
  return e;
}
function Vo(e, t) {
  if (typeof e != "string" || e.length === 0) throw new A("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function fr(e, t, n) {
  if (Object.keys(e).some((r) => !t.includes(r)))
    throw new A("invalid_payload", `${n} carries unsupported fields; script trees are not supported`);
}
function Kd(e) {
  if (e && typeof e == "object") {
    for (const t of Object.values(e)) Kd(t);
    Object.freeze(e);
  }
  return e;
}
function Fd(e, t) {
  if (rs(e), t && typeof t == "object") {
    const n = t.release;
    rs(n), n && typeof n == "object" && rs(n.signingContext);
  }
}
function vm(e) {
  const t = Hn(e, "sign request");
  W_(t), Fd(t.signingContext, t.context), Jn(t);
  const n = Hn(structuredClone(t), "sign request");
  fr(n, ["material", "scheme", "signingContext", "context"], "sign request");
  const r = Hn(n.material, "material");
  fr(r, ["name", "envelope"], "material");
  const i = Hn(r.envelope, "envelope");
  fr(i, ["ciphertext", "nonce", "wrap_meta"], "envelope");
  const o = md(n.context);
  fr(Hn(o, "context"), ["v", "purpose", "requestId", "grantId", "display", "release", "agent", "expiresAt", "signature"], "sign context");
  let s;
  try {
    s = Zl(n.scheme);
  } catch {
    throw new A("invalid_payload", "unsupported signing scheme");
  }
  const a = Hn(n.signingContext, "signingContext");
  return a.kind === "solana-transaction-v1" && $a(a), Kd({
    material: {
      name: Vo(r.name, "material.name"),
      envelope: {
        ciphertext: Vo(i.ciphertext, "envelope.ciphertext"),
        nonce: Vo(i.nonce, "envelope.nonce"),
        wrap_meta: Vo(i.wrap_meta, "envelope.wrap_meta")
      }
    },
    scheme: s,
    signingContext: a,
    context: o
  });
}
function Ke() {
  throw new A("invalid_sign_binding", "signing approval is missing or does not match its signed binding; update Avibe and recreate the request");
}
function il(e, t, n) {
  Fd(e.signingContext, e.context), bd({ context: e.context, expectedPurpose: "sign", secret: { name: e.material.name, kind: "keypair" } });
  const r = e.context.release;
  (!r || Array.isArray(r)) && Ke();
  const i = t.kind === "message";
  !i && (t.kind !== "digest" || !/^[0-9a-f]{64}$/.test(t.digest)) && Ke();
  const o = Zn(e.material.envelope).recordMetadata, s = o?.kind === "hd-seed" ? zd(e, o) : void 0;
  s && s.publicKey !== n && Ke();
  const a = Xn(e.signingContext);
  if (fr(r, ["name", "scheme", i ? "messageHex" : "digest", "publicKey", "signingContext", ...s || a ? ["signingKey"] : [], ...s ? ["derivation"] : [], ...a ? ["sandboxCohort"] : []], "sign context.release"), a && Xn(e.signingContext)) {
    const c = s ? is.hdInputTypes : is.ordinaryInputTypes;
    ["p2pkh", "p2wpkh", "p2tr"].every((f) => c.includes(f) && is.ecdsaReturnTypes.includes(f)) || Ke();
    const l = Hn(r.signingKey, "sign context.release.signingKey");
    fr(l, ["secret_id", "public_key", "envelope_sha256"], "sign context.release.signingKey");
    const d = Hn(r.sandboxCohort, "sign context.release.sandboxCohort");
    fr(d, ["buildHash", "manifestHash"], "sign context.release.sandboxCohort"), (Object.keys(l).length !== 3 || typeof l.secret_id != "string" || l.secret_id.length === 0 || !/^(02|03)[0-9a-f]{64}$/.test(n) || l.public_key !== n || r.publicKey !== n || l.envelope_sha256 !== Zw(e.material.envelope) || Object.keys(d).length !== 2 || d.buildHash !== he.buildHash || typeof d.manifestHash != "string" || !/^sha256-[A-Za-z0-9+/]{43}=$/.test(d.manifestHash)) && Ke();
    const u = d.manifestHash.slice(7);
    ce(ge(u)) !== u && Ke(), s && (s.selection.chain !== "bitcoin" || s.selection.address_type !== e.signingContext.addressType) && Ke();
  }
  if (i) {
    const c = $a(e.signingContext);
    (t.messageHex !== c.messageHex || r.messageHex !== t.messageHex || e.scheme !== "ed25519" || !/^[0-9a-f]{64}$/.test(n) || r.publicKey !== n) && Ke();
  } else (e.scheme === "ed25519" || e.signingContext.kind === "solana-transaction-v1" || r.digest !== t.digest) && Ke();
  (r.name !== e.material.name || r.scheme !== e.scheme || typeof r.publicKey != "string" || r.publicKey.toLowerCase() !== n.toLowerCase() || !r.signingContext || ye(r.signingContext) !== ye(e.signingContext)) && Ke();
}
function q3(e) {
  return Fd(e.signingContext, e.context), de(new TextEncoder().encode(_a(e.context)));
}
function sp(e, t) {
  if (Zl(e), e === "ed25519") throw new Error("Ed25519 exact-message signing is reviewed structurally and has no prose description");
  if (!/^(02|03)[0-9a-fA-F]{64}$/.test(t)) throw new Error("signing public key must be compressed secp256k1");
  return e === Gl ? `BIP340 raw Schnorr (untweaked internal key)
internal key: ${t.slice(2).toLowerCase()}` : e === ji ? Z("bitcoin.signingIdentity", { key: t.slice(2).toLowerCase() }) : `${e === wa ? "ECDSA secp256k1 recoverable" : "ECDSA secp256k1 DER"}
public key: ${t.toLowerCase()}`;
}
function W3(e, t) {
  const n = $a(e.signingContext);
  il(e, { kind: "message", messageHex: n.messageHex }, t);
  let r;
  try {
    r = V3($l(n.messageHex), pt(t));
  } catch (i) {
    throw i instanceof mm ? new A("invalid_payload", `Solana message cannot be signed (${i.code}): ${i.message}`) : i;
  }
  return r.messageHex !== n.messageHex && Ke(), { payload: { kind: "message", messageHex: r.messageHex }, review: O3(r) };
}
function G3(e, t, n) {
  const r = e.signingContext;
  if (r.kind === "solana-transaction-v1" && Ke(), Xn(r)) {
    if (e.scheme !== Ps) throw new A("invalid_payload", "Legacy/Native Bitcoin contexts require the DER ECDSA scheme");
    const s = em(r, r.digest, t, n?.bitcoinReturnKeys);
    return il(e, { kind: "digest", digest: s.digest }, t), {
      payload: { kind: "digest", digest: s.digest },
      display: sp(e.scheme, t),
      review: U3(s.facts, {
        scheme: e.scheme,
        digest: s.digest,
        publicKey: t,
        boundary: n ? { kind: "account", index: n.selection.account, path: n.path } : { kind: "key" }
      })
    };
  }
  let i = M_(r);
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    if (e.scheme !== ji)
      throw new A("invalid_payload", "Bitcoin Taproot contexts require the BIP341 key-path signing scheme");
  } else {
    if (e.scheme === ji)
      throw new A("invalid_payload", "the BIP341 key-path signing scheme requires a Bitcoin Taproot context");
    if (r.kind !== "avault-agent-operation" && e.scheme !== wa && e.scheme !== Ps)
      throw new A("invalid_payload", "EVM signing contexts require an ECDSA scheme");
  }
  let o;
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    const s = Wg(r, i.digest, t);
    i = { digest: s.digest, challenge: i.challenge, display: s.display }, o = s.facts;
  }
  return il(e, { kind: "digest", digest: i.digest }, t), {
    payload: { kind: "digest", digest: i.digest },
    display: `${sp(e.scheme, t)}
scheme: ${e.scheme}
${i.display}`,
    ...i.evm ? { review: H3(i.evm, { publicKey: t, scheme: e.scheme, digest: i.digest }) } : {},
    ...o ? { review: N3(o, { scheme: e.scheme, digest: i.digest }) } : {},
    ...Z3(i.typedData, { publicKey: t, scheme: e.scheme, digest: i.digest })
  };
}
function Z3(e, t) {
  if (e === void 0) return {};
  try {
    const n = E3(e, t);
    return Oy(JSON.parse(JSON.stringify(n))), { review: n };
  } catch {
    return {};
  }
}
function xm(e) {
  const t = Zn(e.material.envelope), n = ba(e.material.name, t.recordMetadata), r = t.recordMetadata?.kind === "hd-seed" ? zd(e, t.recordMetadata) : void 0, i = r ? {
    name: e.material.name,
    kind: "keypair",
    publicKey: r.publicKey,
    ...r.selection.chain === "solana" ? { curve: "ed25519" } : {}
  } : n;
  K_(e.scheme, e.signingContext, i);
  const o = i.publicKey, s = e.signingContext.kind === "solana-transaction-v1" ? W3(e, o) : G3(e, o, r);
  if (r && !Xn(e.signingContext)) {
    const a = `#${r.selection.account} · ${r.path}${r.selection.chain === "bitcoin" ? " · Taproot" : ""}`;
    if (s.review) {
      const c = [{ label: "review.field.walletAccount", value: a }];
      s.review = { ...s.review, summary: [...s.review.summary, ...c], details: [{ title: "review.group.hdAccount", fields: c }, ...s.review.details] };
    } else if (typeof s.display == "string") {
      const c = va(r.publicKey).eth;
      (!c || r.selection.chain !== "evm") && Ke(), s.display = `${Z("review.field.walletAccount")}: ${a}
${Z("review.field.signingAddress")}: ${c}

${s.display}`;
    }
  }
  return { unpacked: t, recordContext: n, content: s, ...r ? { hd: r } : {} };
}
function Y3(e) {
  const t = vm(e), { unpacked: n, recordContext: r, content: i } = xm(t), o = q3(t);
  return Kd({ request: t, verified: i, unpacked: n, recordContext: r, challenge: [...o], ...n.recordMetadata?.kind === "hd-seed" ? { hd: zd(t, n.recordMetadata) } : {} });
}
async function km(e, t, n, r = !0) {
  const i = vm(e.request), o = xm(i);
  (!e.verified || ye(e.verified.payload) !== ye(o.content.payload)) && Ke();
  const s = await Cs(n, t);
  return Gs({ context: i.context, rootMetadata: s, expectedPurpose: "sign" }), si([i.context]), r && (o.hd ? await Md({ sealed: o.unpacked.sealed, vmk: t, context: o.recordContext, identity: o.hd }, () => {
  }) : Xn(i.signingContext) && await Em(o, t, () => {
  })), { request: i, ...o };
}
async function ap(e, t, n) {
  return (await km(e, t, n)).content;
}
async function Em(e, t, n) {
  const { recordContext: r } = e;
  (r.kind !== "keypair" || !r.publicKey || r.curve === "ed25519") && Ke();
  const i = await wi(e.unpacked.sealed, t, r);
  try {
    return Y(pe.getPublicKey(i, !0)) !== r.publicKey && Ke(), n(i);
  } finally {
    i.fill(0);
  }
}
async function cp(e, t, n, r) {
  const i = await km(e, t, n, !Xn(e.request.signingContext)), { request: o, content: s, unpacked: a, recordContext: c, hd: l } = i;
  if (Xn(o.signingContext)) {
    if (!r || s.payload.kind !== "digest") throw new A("invalid_sign_binding", "new Bitcoin signing requires the current scoped authorization lease");
    const d = l?.publicKey ?? c.publicKey, u = s.payload.digest, f = (p) => {
      r(), si([o.context]);
      const h = rd(p, u, o.scheme);
      return n3(o.signingContext, u, d, h.signature, l?.bitcoinReturnKeys), r(), h;
    };
    return l ? Md({ sealed: a.sealed, vmk: t, context: c, identity: l }, f) : Em(i, t, f);
  }
  return l ? D3({ request: o, sealed: a.sealed, vmk: t, context: c, identity: l, payload: s.payload }) : s.payload.kind === "message" ? K2(a.sealed, t, c, s.payload.messageHex) : M2(a.sealed, t, c, s.payload.digest, o.scheme);
}
function Am(e, t = e.label) {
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
function X3(e) {
  const { challenge: t, ...n } = e;
  return {
    ...n,
    ...t ? { challenge: ce(t) } : {}
  };
}
function ol(e, t) {
  if (typeof e != "object" || e === null) throw new A("invalid_payload", `${t} must be an object`);
  return e;
}
function pr(e, t) {
  if (typeof e == "string" && e.length > 0) return e;
  if (typeof e != "object" || e === null) throw new A("invalid_payload", `${t} must be a text spec`);
  const n = e;
  if (typeof n.text == "string") return be(n.text);
  if (typeof n.key == "string") {
    const r = n.params;
    if (r !== void 0 && (typeof r != "object" || r === null || Array.isArray(r)))
      throw new A("invalid_payload", `${t}.params must be an object`);
    return {
      key: n.key,
      ...r !== void 0 ? { params: r } : {}
    };
  }
  throw new A("invalid_payload", `${t} must be a text spec`);
}
function J3(e) {
  const t = ol(e, "details");
  if (!Array.isArray(t.rows)) throw new A("invalid_payload", "details must contain rows");
  const n = [];
  for (const [r, i] of t.rows.entries()) {
    const o = ol(i, `details.rows[${r}]`), s = o.variant;
    if (s !== void 0 && s !== "text" && s !== "command" && s !== "mono" && s !== "chips")
      throw new A("invalid_payload", `details.rows[${r}].variant is invalid`);
    const a = pr(o.label, `details.rows[${r}].label`);
    if (s === "chips") {
      if (!Array.isArray(o.values)) throw new A("invalid_payload", `details.rows[${r}].values must be an array`);
      const c = o.tone;
      if (c !== void 0 && c !== "default" && c !== "warning")
        throw new A("invalid_payload", `details.rows[${r}].tone is invalid`);
      const l = c === "default" || c === "warning" ? c : void 0;
      n.push({
        label: a,
        values: o.values.map((d, u) => pr(d, `details.rows[${r}].values[${u}]`)),
        variant: "chips",
        ...l !== void 0 ? { tone: l } : {}
      });
      continue;
    }
    n.push({
      label: a,
      value: pr(o.value, `details.rows[${r}].value`),
      ...s !== void 0 ? { variant: s } : {}
    });
  }
  return { rows: n };
}
function Q3(e) {
  try {
    return Oy(e);
  } catch (t) {
    throw new A("invalid_payload", t instanceof Error ? t.message : "signing review is malformed");
  }
}
function e5(e) {
  const t = ol(e, "authorization prompt");
  if (t.challenge !== void 0 && (typeof t.challenge != "string" || t.challenge.length === 0))
    throw new A("invalid_payload", "prompt.challenge must be a non-empty string");
  if (t.reviewSession !== void 0 && typeof t.reviewSession != "string")
    throw new A("invalid_payload", "prompt.reviewSession must be a string");
  const n = t.challenge === void 0 ? void 0 : ge(t.challenge);
  return {
    title: pr(t.title, "prompt.title"),
    subtitle: pr(t.subtitle, "prompt.subtitle"),
    ...t.body !== void 0 ? { body: pr(t.body, "prompt.body") } : {},
    ...t.details !== void 0 ? { details: J3(t.details) } : {},
    ...t.review !== void 0 ? { review: Q3(t.review) } : {},
    ...t.reviewSession !== void 0 ? { reviewSession: t.reviewSession } : {},
    ...n ? { challenge: n } : {},
    label: pr(t.label, "prompt.label")
  };
}
const lp = 320, dp = 220, t5 = 6e4, n5 = 1e3;
function r5(e, t = {}) {
  if (e.uiShowPending) return { ok: !1, code: "sandbox_not_visible", detail: "ui show is still pending" };
  if (!e.documentVisible) return { ok: !1, code: "sandbox_not_visible", detail: "document is not visible" };
  if ((t.requireFocus ?? !0) && !e.documentFocused)
    return { ok: !1, code: "sandbox_not_visible", detail: "document is not focused" };
  if (e.frameWidth < lp || e.frameHeight < dp)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is too small" };
  if (!e.visibleByIntersectionObserver || e.intersectionRatio < 0.99)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is not fully visible" };
  const n = [];
  if (e.embedded) {
    const r = e.parent;
    r ? (r.ageMs > t5 && n.push("parent frame visibility is stale"), (r.frameWidth < lp || r.frameHeight < dp) && n.push("parent frame is too small"), (!r.visibleByIntersectionObserver || r.intersectionRatio < 0.99) && n.push("parent frame is not fully visible"), (r.opacity < 0.99 || !r.pointerEvents) && n.push("parent frame is visually occluded")) : n.push("parent frame visibility is not attested");
  }
  return n.length > 0 ? { ok: !0, warnings: n } : { ok: !0 };
}
function up(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function nr(e) {
  if (typeof e == "number") return Number.isFinite(e) ? e : void 0;
  if (typeof e != "string" || e.trim() === "") return;
  const t = Number(e);
  return Number.isFinite(t) ? t : void 0;
}
function Nr(e) {
  const t = nr(e);
  if (t !== void 0) return t;
  if (typeof e != "string" || e.trim() === "") return;
  const n = Date.parse(e);
  return Number.isFinite(n) ? n : void 0;
}
function gc(e) {
  return typeof e == "boolean" ? e : void 0;
}
function i5(e) {
  if (typeof e == "boolean") return e;
  if (typeof e == "string")
    return e.toLowerCase() !== "none";
}
function o5(e) {
  if (!e) return;
  const t = up(e.value);
  if (!t) return;
  const n = up(t.frame) ?? t, r = nr(n.frameWidth) ?? nr(n.width), i = nr(n.frameHeight) ?? nr(n.height), o = nr(n.intersectionRatio), s = gc(n.visibleByIntersectionObserver) ?? gc(n.isVisible) ?? gc(n.visible), a = nr(n.opacity), c = i5(n.pointerEvents), l = Nr(t.sampledAt) ?? Nr(t.measuredAt) ?? Nr(t.timestamp) ?? Nr(n.sampledAt) ?? Nr(n.measuredAt) ?? Nr(n.timestamp);
  if (r === void 0 || i === void 0 || o === void 0 || s === void 0 || a === void 0 || c === void 0 || l === void 0)
    return;
  const d = Date.now();
  if (!(l > d + n5))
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
function ta(e) {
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
    parent: o5(e.parentSurface?.())
  }), c = (h) => {
    const y = a(), w = r5(y, { requireFocus: h });
    if (!w.ok) throw new A(w.code, w.detail, !0);
    if (e.requireParentSurface && y.embedded && (w.warnings?.length ?? 0) > 0)
      throw new A("sandbox_not_visible", w.warnings[0], !0);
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
function Sm(e) {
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
async function s5(e) {
  let t = new TextEncoder().encode(e.value);
  try {
    const n = { name: e.name, kind: "static" }, r = await Ql(t, e.vmk, n);
    return { envelope: ed(r, e.wrapMeta, n) };
  } finally {
    t?.fill(0), t = void 0;
  }
}
async function a5(e) {
  const t = hi(e.curve), n = z2(t);
  let r = n.privateKey;
  try {
    const i = {
      name: e.name,
      kind: "keypair",
      publicKey: n.publicKey,
      ...t === "ed25519" ? { curve: t } : {}
    }, o = await Ql(r, e.vmk, i);
    return {
      envelope: ed(o, e.wrapMeta, i),
      publicKey: n.publicKey,
      addresses: t === "ed25519" ? { solana: F2(n.publicKey) } : va(n.publicKey)
    };
  } finally {
    r?.fill(0), r = void 0;
  }
}
function jd(e) {
  return (e?.kind ?? "static") === "static";
}
function c5(e, t) {
  if (typeof e != "object" || e === null) throw new A("invalid_payload", "approveRelease item must be an object");
  const n = e;
  return {
    material: t(n.material),
    context: md(n.context)
  };
}
function _m(e) {
  const t = e[0]?.context.display;
  if (!t) throw new A("invalid_payload", "approveRelease requires at least one item");
  if (e[0].context.purpose !== "agent-deliver") throw new A("invalid_context", "approveRelease only accepts agent-deliver contexts");
  const n = kf(e[0].context), r = fp(e[0].context);
  for (const s of e) {
    if (s.context.purpose !== "agent-deliver") throw new A("invalid_context", "approveRelease only accepts agent-deliver contexts");
    if (kf(s.context) !== n)
      throw new A("invalid_context", "approveRelease batch contexts must share one signed display block");
    if (fp(s.context) !== r)
      throw new A("invalid_context", "approveRelease batch contexts must share one signed recipient");
  }
  const i = new Set(t.secrets.map((s) => `${s.name}:${s.kind}`));
  for (const s of e) {
    const { recordMetadata: a } = Zn(s.material.envelope), c = a?.kind ?? "static";
    if (!i.has(`${s.material.name}:${c}`))
      throw new A("invalid_context", "signed display block does not cover every release item");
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
function fp(e) {
  if (!e.grantId) throw new A("invalid_context", "agent delivery context is missing grantId");
  if (!e.agent) throw new A("invalid_context", "agent delivery context is missing agent key");
  return ye({ agent: e.agent, grantId: e.grantId });
}
async function l5(e) {
  if (e.items.length === 0) throw new A("invalid_payload", "approveRelease requires at least one item");
  const t = _m(e.items), n = await Cs(e.wrapMeta, e.vmk), r = e.items.map((a) => a.context);
  for (const a of e.items)
    Gs({
      context: a.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: e.now
    });
  si(r, e.now);
  const i = await hE(r);
  await e.confirm({
    ...t,
    challenge: i
  });
  const o = e.now ?? Date.now();
  for (const a of e.items)
    Gs({
      context: a.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: o
    });
  e.onApprovalAccepted?.(o), si(r, o);
  const s = [];
  for (const a of e.items) {
    const { sealed: c, recordMetadata: l } = Zn(a.material.envelope);
    if (!jd(l)) throw new A("invalid_payload", "approveRelease requires static protected records");
    s.push(
      await D2(
        c,
        e.vmk,
        pE(a.context),
        ba(a.material.name, l),
        await fE(a.context, a.material.name)
      )
    );
  }
  return e.consumeReplayIds !== !1 && await Wi(r, o), { blindBoxes: s };
}
const pp = "vault-signing-policy-downgrade", d5 = `avibe:vault:signing-policy-downgrade:v1
`, Fr = 65536, u5 = /^[A-Za-z0-9_-]{1,80}$/, hp = ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"];
function ie(e) {
  throw new A("policy_context_invalid", e);
}
function Un(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && ie(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && ie(`${n} has missing or unknown fields`), r;
}
function sl(e, t) {
  return (typeof e != "string" || e.length === 0) && ie(`${t} must be a nonempty string`), e;
}
function mc(e, t) {
  return (typeof e != "string" || !u5.test(e)) && ie(`${t} is not a valid ID`), e;
}
function Dn(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && ie("noncanonical policy base64");
  const r = ge(e);
  return (r.length < t || r.length > n || ce(r) !== e) && ie("policy base64 length or padding is invalid"), r;
}
const f5 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function p5(e) {
  let t = 0n;
  for (const i of e) {
    const o = f5.indexOf(i);
    o < 0 && ie("invalid Base58 address"), t = t * 58n + BigInt(o);
  }
  const n = [];
  for (; t > 0n; )
    n.push(Number(t & 255n)), t >>= 8n;
  const r = /^1*/.exec(e)[0].length;
  return Uint8Array.from([...new Array(r).fill(0), ...n.reverse()]);
}
const wp = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
function yp(e, t, n) {
  (!e.startsWith(`bc1${wp[t]}`) || e.length !== (n === 20 ? 42 : 62)) && ie("invalid mainnet witness address");
  const r = [...e.slice(4, -6)].map((c) => {
    const l = wp.indexOf(c);
    return l < 0 && ie("invalid Bech32 address character"), l;
  });
  let i = 0, o = 0;
  const s = [];
  for (const c of r)
    i = (i << 5 | c) & 65535, o += 5, o >= 8 && (o -= 8, s.push(i >>> o & 255));
  (o >= 5 || (i & (1 << o) - 1) !== 0 || s.length !== n) && ie("noncanonical witness address padding");
  const a = Uint8Array.from(s);
  return Kc("bc", t, a) !== e && ie("invalid witness address checksum"), a;
}
function h5(e, t) {
  if (e === null) return null;
  const n = sl(e, `addresses.${t}`);
  if (n.length > 128 && ie("policy address is too long"), t === "eth")
    (!/^0x[0-9a-fA-F]{40}$/.test(n) || `0x${ly(n.slice(2))}` !== n) && ie("noncanonical EIP-55 address");
  else if (t === "btc_segwit") yp(n, 0, 20);
  else if (t === "btc_taproot") yp(n, 1, 32);
  else {
    const r = p5(n);
    t === "solana" ? (r.length !== 32 || Ri(r) !== n) && ie("noncanonical Solana address") : (r.length !== 25 || r[0] !== 0 || ay(r.slice(0, 21)) !== n) && ie("invalid mainnet P2PKH address");
  }
  return n;
}
function w5(e) {
  return d5 + ye(e);
}
function Im(e) {
  return de(new TextEncoder().encode(w5(e)));
}
function qn(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || ie("invalid policy expiry"), n <= 0) throw new A("policy_context_expired", "policy context has expired", !0);
  if (n > 15e4) throw new A("policy_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function Tm(e, t, n = Date.now(), r) {
  try {
    const i = JSON.stringify(e);
    (i === void 0 || i.length > Fr) && ie("policy context exceeds its size bound"), Jn(e);
    const o = Un(e, ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "change", "factors"], "context");
    (o.v !== 1 || o.purpose !== pp) && ie("unsupported policy context version or purpose"), (o.origin !== t.origin || o.rpId !== t.hostname) && ie("policy origin or RP does not match this sandbox");
    const s = sl(o.expiresAt, "expiresAt"), a = Date.parse(s);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(s) || !Number.isFinite(a) || new Date(a).toISOString() !== s) && ie("policy expiry must be an exact UTC millisecond date"), Dn(o.nonce, 32, 32);
    const c = Un(o.target, ["secretId", "name", "protection", "signerKind", "account", "accountName", "addresses", "identitySha256"], "target");
    c.protection !== "standard" && c.protection !== "protected" && ie("invalid protection tier"), c.signerKind !== "local" && c.signerKind !== "hd-seed" && ie("unsupported signer kind"), (typeof c.identitySha256 != "string" || !/^[0-9a-f]{64}$/.test(c.identitySha256)) && ie("invalid identity digest");
    const l = Un(c.addresses, hp, "addresses"), d = Object.fromEntries(hp.map((w) => [w, h5(l[w], w)]));
    if (c.signerKind === "hd-seed")
      (c.protection !== "standard" || typeof c.account != "number" || !Number.isSafeInteger(c.account) || c.account < 0 || c.account > 19) && ie("invalid shared HD account"), c.accountName !== null && (typeof c.accountName != "string" || [...c.accountName].length < 1 || [...c.accountName].length > 80) && ie("invalid HD account name"), (d.eth === null || d.btc_taproot === null || d.solana === null || d.btc_legacy !== null || d.btc_segwit !== null) && ie("invalid shared HD address set");
    else {
      (c.account !== null || c.accountName !== null) && ie("ordinary keys cannot carry an HD account");
      const w = d.eth !== null && d.btc_legacy !== null && d.btc_segwit !== null && d.btc_taproot !== null && d.solana === null, m = d.solana !== null && d.eth === null && d.btc_legacy === null && d.btc_segwit === null && d.btc_taproot === null;
      !w && !m && ie("invalid ordinary key address set"), w && c.protection === "protected" && !r3(r) && ie("this sandbox build does not support every protected Bitcoin address type");
    }
    const u = Un(o.change, ["field", "from", "to", "revision"], "change");
    (u.field !== "always_ask" || u.from !== !0 || u.to !== !1 || typeof u.revision != "string" || !/^(?:legacy|[0-9a-f]{32})$/.test(u.revision)) && ie("only true-to-false always_ask changes are supported"), (!Array.isArray(o.factors) || o.factors.length === 0) && ie("policy factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const h = o.factors.map((w) => {
      const m = Un(w, ["factorId", "credentialId"], "factor"), g = mc(m.factorId, "factorId");
      Dn(m.credentialId, 1, 1023);
      const b = m.credentialId;
      return (g <= p || f.has(b)) && ie("policy factors must have unique credentials and sorted unique IDs"), p = g, f.add(b), { factorId: g, credentialId: b };
    }), y = {
      v: 1,
      purpose: pp,
      challengeId: mc(o.challengeId, "challengeId"),
      nonce: o.nonce,
      expiresAt: s,
      rpId: o.rpId,
      origin: o.origin,
      target: {
        secretId: mc(c.secretId, "secretId"),
        name: sl(c.name, "name"),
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
    return new TextEncoder().encode(ye(y)).length > Fr && ie("policy context exceeds its UTF-8 size bound"), qn(y, n), y;
  } catch (i) {
    if (i instanceof A) throw i;
    ie("policy context is not canonical JSON");
  }
}
function y5(e, t) {
  return Tm(Un(e, ["context"], "payload").context, t);
}
function g5(e) {
  const t = qn(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new A("policy_context_expired", "policy context has expired", !0);
  return {
    challenge: new Uint8Array(Im(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({ type: "public-key", id: new Uint8Array(Dn(r.credentialId, 1, 1023)).buffer }))
  };
}
function gp(e) {
  return ce(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function al(e, t) {
  try {
    const n = Un(e, ["id", "rawId", "type", "response"], "assertion"), r = Dn(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== gp(r) || !t.factors.some((l) => l.credentialId === n.rawId)) && ie("assertion does not identify a frozen factor");
    const i = Un(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = Dn(i.clientDataJSON, 1, Fr), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== gp(Im(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && ie("assertion client data does not bind this policy context");
    const a = Dn(i.authenticatorData, 37, Fr), c = de(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((l, d) => l === c[d])) && ie("assertion RP or UP/UV flags are invalid"), Dn(i.signature, 1, Fr), i.userHandle !== null && Dn(i.userHandle, 0, Fr), qn(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof A && n.code !== "policy_context_invalid" ? n : new A("authorization_result_invalid", "invalid policy assertion");
  }
}
async function m5(e, t) {
  if (t.aborted) throw t.reason;
  const n = await navigator.credentials.get({ publicKey: g5(e), signal: t });
  if (t.aborted) throw t.reason;
  if (!n) throw new Error("passkey-cancelled");
  return al(fd(n), e);
}
const mp = "vault-standard-reveal", b5 = `avibe:vault:standard-reveal:v1
`, jr = 65536, v5 = 128, x5 = /^[A-Za-z0-9_-]{1,80}$/, k5 = /^[0-9a-f]{64}$/, E5 = /[\u0000-\u001f\u007f]/;
function Ee(e) {
  throw new A("standard_reveal_context_invalid", e);
}
function Xr(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && Ee(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && Ee(`${n} has missing or unknown fields`), r;
}
function bc(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || E5.test(e)) && Ee(`${t} must be a valid nonempty label`), e;
}
function vc(e, t) {
  return (typeof e != "string" || !x5.test(e)) && Ee(`${t} is not a valid ID`), e;
}
function zn(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && Ee("noncanonical base64");
  const r = ge(e);
  return (r.length < t || r.length > n || ce(r) !== e) && Ee("base64 length or padding is invalid"), r;
}
function A5(e) {
  return b5 + ye(e);
}
function Bm(e) {
  return de(new TextEncoder().encode(A5(e)));
}
function zt(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || Ee("invalid reveal expiry"), n <= 0) throw new A("standard_reveal_context_expired", "reveal authorization has expired", !0);
  if (n > 15e4) throw new A("standard_reveal_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function Pm(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > jr) && Ee("reveal context exceeds its size bound"), Jn(e);
    const i = Xr(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== mp) && Ee("unsupported reveal context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && Ee("reveal origin or RP does not match this sandbox");
    const o = bc(i.expiresAt, "expiresAt", 32), s = Date.parse(o);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(o) || !Number.isFinite(s) || new Date(s).toISOString() !== o) && Ee("reveal expiry must be an exact UTC millisecond date"), zn(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !k5.test(i.recipientPublicKeySha256)) && Ee("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const a = Xr(i.target, ["secretId", "name", "fields"], "target"), c = vc(a.secretId, "target.secretId"), l = bc(a.name, "target.name", 256);
    (!Array.isArray(a.fields) || a.fields.length === 0 || a.fields.length > v5) && Ee("target.fields must contain 1 to 128 fields");
    let d = "";
    const u = a.fields.map((w, m) => {
      const g = bc(w, `target.fields[${m}]`, 128);
      return g <= d && Ee("target.fields must be strictly sorted and unique"), d = g, g;
    });
    (!Array.isArray(i.factors) || i.factors.length === 0) && Ee("reveal factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const h = i.factors.map((w) => {
      const m = Xr(w, ["factorId", "credentialId"], "factor"), g = vc(m.factorId, "factorId");
      zn(m.credentialId, 1, 1023);
      const b = m.credentialId;
      return (g <= p || f.has(b)) && Ee("reveal factors must have unique credentials and sorted unique IDs"), p = g, f.add(b), { factorId: g, credentialId: b };
    }), y = {
      v: 1,
      purpose: mp,
      challengeId: vc(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: { secretId: c, name: l, fields: u },
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: h
    };
    return new TextEncoder().encode(ye(y)).length > jr && Ee("reveal context exceeds its UTF-8 size bound"), zt(y, n), y;
  } catch (r) {
    if (r instanceof A) throw r;
    Ee("reveal context is not canonical JSON");
  }
}
function S5(e, t) {
  return Pm(Xr(e, ["context"], "payload").context, t);
}
function _5(e) {
  const t = zt(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new A("standard_reveal_context_expired", "reveal authorization has expired", !0);
  return {
    challenge: new Uint8Array(Bm(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({
      type: "public-key",
      id: new Uint8Array(zn(r.credentialId, 1, 1023)).buffer
    }))
  };
}
function bp(e) {
  return ce(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function cl(e, t) {
  try {
    const n = Xr(e, ["id", "rawId", "type", "response"], "assertion"), r = zn(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== bp(r) || !t.factors.some((l) => l.credentialId === n.rawId)) && Ee("assertion does not identify a frozen factor");
    const i = Xr(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = zn(i.clientDataJSON, 1, jr), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== bp(Bm(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && Ee("assertion client data does not bind this reveal context");
    const a = zn(i.authenticatorData, 37, jr), c = de(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((l, d) => l === c[d])) && Ee("assertion RP or UP/UV flags are invalid"), zn(i.signature, 1, jr), i.userHandle !== null && zn(i.userHandle, 0, jr), zt(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof A && n.code !== "standard_reveal_context_invalid" ? n : new A("authorization_result_invalid", "invalid standard reveal assertion");
  }
}
async function I5(e, t) {
  if (t.aborted) throw t.reason;
  const n = await navigator.credentials.get({ publicKey: _5(e), signal: t });
  if (t.aborted) throw t.reason;
  if (!n) throw new Error("passkey-cancelled");
  return cl(fd(n), e);
}
function os(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new A("invalid_payload", "reveal material must be an object");
  return e;
}
function qo(e) {
  if (typeof e != "string" || e.length === 0) throw new A("invalid_payload", "reveal material requires nonempty strings");
  return e;
}
function na(e) {
  return e && typeof e == "object" && (Object.values(e).forEach(na), Object.freeze(e)), e;
}
function T5(e) {
  const t = { ciphertext: e.ciphertext, nonce: e.nonce, wrap_meta: e.wrap_meta };
  return Jn(t), Y(de(new TextEncoder().encode(ye(t))));
}
function $m(e) {
  bd({ context: e.context, expectedPurpose: "reveal", secret: { name: e.material.name, kind: "static" } });
  const t = e.context.release, n = t?.envelopeHash;
  if (!t || t.name !== e.material.name || !n || typeof n != "object" || Array.isArray(n))
    throw new A("invalid_reveal_binding", "reveal approval does not bind this envelope");
  const r = n;
  if (Object.keys(r).length !== 2 || r.alg !== "sha256" || typeof r.digest != "string" || !/^[0-9a-f]{64}$/.test(r.digest) || r.digest !== T5(e.material.envelope))
    throw new A("invalid_reveal_binding", "reveal approval does not bind this envelope");
}
const B5 = /* @__PURE__ */ new Set(["material", "context", "fieldType"]), P5 = /* @__PURE__ */ new Set(["name", "envelope", "kind"]), $5 = /* @__PURE__ */ new Set(["ciphertext", "nonce", "wrap_meta"]);
function xc(e, t, n) {
  for (const r of Object.keys(e))
    if (!t.has(r)) throw new A("invalid_payload", `${n} has unknown fields`);
}
function O5(e) {
  Jn(e);
  const t = os(structuredClone(e));
  xc(t, B5, "reveal request");
  const n = os(t.material);
  if (xc(n, P5, "reveal material"), n.kind !== void 0 && n.kind !== null && n.kind !== "static")
    throw new A("invalid_payload", "reveal material kind must be static");
  const r = os(n.envelope);
  xc(r, $5, "reveal envelope");
  let i;
  if (t.fieldType !== void 0) {
    if (t.fieldType !== "secret" && t.fieldType !== "totp")
      throw new A("invalid_payload", "reveal fieldType must be secret or totp");
    i = t.fieldType;
  }
  const o = na({
    material: { name: qo(n.name), envelope: {
      ciphertext: qo(r.ciphertext),
      nonce: qo(r.nonce),
      wrap_meta: qo(r.wrap_meta)
    } },
    context: md(t.context),
    ...i !== void 0 ? { fieldType: i } : {}
  });
  return $m(o), o;
}
const ll = 128, R5 = /^[A-Za-z_][A-Za-z0-9_]*$/, Om = /^[a-z][a-z0-9_]{0,63}$/;
function C5(e) {
  const t = e.indexOf("."), n = t < 0 ? e : e.slice(0, t), r = t < 0 ? null : e.slice(t + 1);
  if (!R5.test(n) || r !== null && !Om.test(r))
    throw new A("invalid_payload", "reveal record name is invalid");
  return { secret: n, field: r };
}
function L5(e) {
  Jn(e);
  const t = os(e), n = !Object.hasOwn(t, "items");
  if (!n) {
    for (const c of Object.keys(t))
      if (c !== "items" && c !== "defaultFieldLabel") throw new A("invalid_payload", "reveal request has unknown fields");
  }
  const r = n ? [t] : t.items;
  if (!Array.isArray(r) || r.length < 1 || r.length > ll)
    throw new A("invalid_payload", `reveal items must hold 1 to ${ll} fields`);
  const i = n ? void 0 : t.defaultFieldLabel;
  if (i !== void 0 && (typeof i != "string" || !Om.test(i)))
    throw new A("invalid_payload", "reveal defaultFieldLabel is invalid");
  const o = /* @__PURE__ */ new Set();
  let s;
  const a = r.map((c) => {
    const l = O5(c), d = C5(l.material.name);
    if (s !== void 0 && d.secret !== s) throw new A("invalid_payload", "reveal items must belong to one secret");
    if (o.has(l.material.name)) throw new A("invalid_payload", "reveal items must be distinct fields");
    return s = d.secret, o.add(l.material.name), na({ ...l, field: d.field });
  });
  return na({ secret: s, items: a, ...i !== void 0 ? { defaultFieldLabel: i } : {} });
}
const vp = 30, xp = 6, kp = 300, H5 = 512, N5 = 4096;
function U5(e) {
  const t = e.trim().toUpperCase();
  if (t === "SHA1" || t === "SHA-1") return "SHA-1";
  if (t === "SHA256" || t === "SHA-256") return "SHA-256";
  if (t === "SHA512" || t === "SHA-512") return "SHA-512";
  throw new Error("unsupported TOTP algorithm");
}
function D5(e) {
  return e >= 65 && e <= 90 ? e - 65 : e >= 97 && e <= 122 ? e - 97 : e >= 50 && e <= 55 ? e - 50 + 26 : -1;
}
function Ep(e) {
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
      const u = D5(d);
      if (u < 0) throw new Error("invalid Base32 character in TOTP secret");
      t.push(u);
    }
    if (t.length === 0) throw new Error("TOTP Base32 secret is empty");
    const r = t.length % 8;
    if (r === 1 || r === 3 || r === 6) throw new Error("invalid Base32 length");
    const i = Math.floor(t.length * 5 / 8);
    if (i === 0) throw new Error("TOTP Base32 secret decoded to zero bytes");
    if (i > H5) throw new Error("TOTP secret exceeds maximum length");
    const o = new Uint8Array(i);
    let s = 0, a = 0, c = 0;
    for (let l = 0; l < t.length; l += 1)
      a = a << 5 | t[l], c += 5, c >= 8 && (c -= 8, o[s++] = a >>> c & 255);
    return o.subarray(0, s);
  } finally {
    t.fill(0);
  }
}
function z5(e) {
  if (e.length > N5) throw new Error("TOTP seed input exceeds maximum length");
  const t = e.trim();
  if (!t) throw new Error("TOTP seed input is empty");
  if (t.slice(0, 10).toLowerCase() === "otpauth://") {
    const n = t.slice(10), r = n.indexOf("?");
    if (r < 0) throw new Error("otpauth URI is missing query parameters");
    if (n.slice(0, r).split("/")[0]?.toLowerCase() !== "totp") throw new Error("only otpauth://totp URIs are supported");
    const o = n.indexOf("#", r + 1), s = o >= 0 ? n.slice(r + 1, o) : n.slice(r + 1), a = new URLSearchParams(s), c = a.get("secret");
    if (!c) throw new Error("otpauth URI is missing secret parameter");
    const l = a.get("algorithm"), d = l && l.trim() ? U5(l) : "SHA-1", u = a.get("digits");
    let f = xp;
    if (u !== null && u.trim() !== "") {
      const y = Number(u.trim());
      if (y !== 6 && y !== 8) throw new Error("TOTP digits must be 6 or 8");
      f = y;
    }
    const p = a.get("period");
    let h = vp;
    if (p !== null && p.trim() !== "") {
      const y = Number(p.trim());
      if (!Number.isInteger(y) || y < 1 || y > kp)
        throw new Error(`TOTP period must be between 1 and ${kp} seconds`);
      h = y;
    }
    return {
      secret: Ep(c),
      algorithm: d,
      digits: f,
      period: h
    };
  }
  return {
    secret: Ep(t),
    algorithm: "SHA-1",
    digits: xp,
    period: vp
  };
}
function M5(e) {
  e?.secret.fill(0);
}
function K5(e) {
  const t = Math.floor(e.length / 2);
  return t > 0 ? `${e.slice(0, t)} ${e.slice(t)}` : e;
}
async function kc(e, t) {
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
const F5 = "••••••••";
function Wo(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function j5(e) {
  return jt(async (t) => {
    const n = [], r = [], i = [];
    try {
      if (t.aborted) throw Wo(t);
      if (e.abortSignal?.aborted) throw Wo(e.abortSignal);
      const o = e.rows.length === 1, s = e.rows.length > 0 && e.rows.every((g) => g.fieldType === "totp"), a = oo(
        s ? "plaintext.totpTitle" : "plaintext.title",
        be(e.name),
        s ? "plaintext.totpBody" : "plaintext.body"
      ), c = document.createElement("div");
      c.className = "secret-rows";
      const l = qs();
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
        const b = document.createElement("div");
        b.className = "secret-row";
        const O = g.label ?? Z("plaintext.valueLabel"), B = document.createElement("span");
        B.className = "secret-row-label", B.textContent = O;
        const C = document.createElement("div");
        if (C.className = "secret-row-actions", g.fieldType === "totp") {
          const k = document.createElement("div");
          k.className = "secret-row-totp";
          let E = null;
          try {
            E = z5(w(g)), n.push(E);
          } catch {
            E = null;
          } finally {
            g.value.fill(0);
          }
          const x = ut("plaintext.copy");
          if (x.classList.add("secondary", "secret-row-button"), x.setAttribute("aria-label", Z("plaintext.copyRow", { label: O })), E) {
            const v = E, _ = document.createElement("span");
            _.className = "secret-row-totp-code";
            const P = document.createElement("span");
            P.className = "secret-row-totp-timer", k.append(_, P);
            let S = null, I = null, $ = null, R = null, U = "", F = -1;
            i.push(() => {
              S = null, I = null, $ = null, R = null;
            });
            const z = (M) => {
              const W = Math.floor(M / v.period);
              return S && S.counter === W && M < S.expiresAtUnix ? S : I && I.counter === W && M < I.expiresAtUnix ? (S = I, I = null, S) : null;
            }, K = (M, W) => {
              if (p) return;
              M.code !== U && (U = M.code, _.textContent = K5(M.code));
              const G = Math.max(1, M.expiresAtUnix - W);
              G !== F && (F = G, P.textContent = Z("plaintext.totpCountdown", { seconds: G }), G <= 5 ? P.classList.add("secret-row-totp-timer-urgent") : P.classList.remove("secret-row-totp-timer-urgent"));
              const re = M.counter + 1;
              !I && R !== re && (R = re, kc(v, M.expiresAtUnix).then(
                (ne) => {
                  p || (I = { counter: re, code: ne.code, expiresAtUnix: ne.expiresAtUnix });
                },
                () => {
                  R === re && (R = null);
                }
              ));
            }, j = () => {
              if (p) return;
              const M = Math.floor(Date.now() / 1e3), W = z(M);
              if (W) {
                K(W, M);
                return;
              }
              const G = Math.floor(M / v.period);
              $ !== G && ($ = G, kc(v, M).then((re) => {
                p || (S = { counter: G, code: re.code, expiresAtUnix: re.expiresAtUnix }, I = null, R = null, K(S, Math.floor(Date.now() / 1e3)));
              }, () => {
                p || ($ === G && ($ = null), _.textContent = "", P.textContent = Z("plaintext.totpInvalid"));
              }));
            };
            j(), r.push(setInterval(j, 500));
            let q = !g.prepareCopy;
            f.push({ node: x, reset: () => {
              J(x, "plaintext.copy"), x.setAttribute("aria-label", Z("plaintext.copyRow", { label: O }));
            } }), x.addEventListener("click", () => {
              if (p || h) return;
              h = !0, x.disabled = !0;
              const M = new AbortController();
              y.add(M);
              const W = () => {
                if (!(M.signal.aborted || p)) {
                  g.prepareCopy && (q = !1);
                  for (const re of f) re.reset();
                  J(x, "plaintext.copied"), x.setAttribute("aria-label", Z("plaintext.copiedRow", { label: O })), d(null);
                }
              };
              let G;
              if (g.prepareCopy && !q)
                G = g.prepareCopy(M.signal).then(() => {
                  M.signal.aborted || p || (q = !0, d(o ? "plaintext.copyReady" : Oe("plaintext.copyReadyRow", { label: O })));
                });
              else {
                const re = z(Math.floor(Date.now() / 1e3));
                re ? G = u(re.code).then(W) : G = kc(v, Math.floor(Date.now() / 1e3)).then((ne) => {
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
                y.delete(M), h = !1, p || (x.disabled = !1);
              });
            });
          } else {
            const v = document.createElement("span");
            v.className = "secret-row-totp-invalid", v.textContent = Z("plaintext.totpInvalid"), k.append(v), x.disabled = !0;
          }
          C.append(x), b.append(B, k, C), c.append(b);
          continue;
        }
        const H = document.createElement("pre");
        H.className = "secret-row-value plaintext";
        let L = o;
        const T = () => {
          if (H.textContent = "", L) {
            H.textContent = w(g), H.classList.remove("secret-row-hidden");
            return;
          }
          const k = document.createElement("span");
          k.setAttribute("aria-hidden", "true"), k.textContent = F5;
          const E = document.createElement("span");
          E.className = "secret-row-spoken", E.textContent = Z("plaintext.hiddenValue"), H.append(k, E), H.classList.add("secret-row-hidden");
        };
        if (T(), !o) {
          const k = ut("plaintext.show");
          k.classList.add("secondary", "secret-row-button"), k.setAttribute("aria-label", Z("plaintext.showRow", { label: O })), k.addEventListener("click", () => {
            p || (L = !L, T(), J(k, L ? "plaintext.hide" : "plaintext.show"), k.setAttribute("aria-label", Z(L ? "plaintext.hideRow" : "plaintext.showRow", { label: O })));
          }), C.append(k);
        }
        const N = ut("plaintext.copy");
        N.classList.add("secondary", "secret-row-button"), N.setAttribute("aria-label", Z("plaintext.copyRow", { label: O }));
        let D = !g.prepareCopy;
        f.push({ node: N, reset: () => {
          J(N, "plaintext.copy"), N.setAttribute("aria-label", Z("plaintext.copyRow", { label: O }));
        } }), N.addEventListener("click", () => {
          if (p || h) return;
          h = !0, N.disabled = !0;
          const k = new AbortController();
          y.add(k), (g.prepareCopy && !D ? g.prepareCopy(k.signal).then(() => {
            k.signal.aborted || p || (D = !0, d(o ? "plaintext.copyReady" : Oe("plaintext.copyReadyRow", { label: O })));
          }) : u(w(g)).then(() => {
            if (!(k.signal.aborted || p)) {
              g.prepareCopy && (D = !1);
              for (const x of f) x.reset();
              J(N, "plaintext.copied"), N.setAttribute("aria-label", Z("plaintext.copiedRow", { label: O })), d(null);
            }
          })).then(
            () => {
            },
            () => {
              !k.signal.aborted && !p && d("plaintext.copyFailed");
            }
          ).finally(() => {
            y.delete(k), h = !1, p || (N.disabled = !1);
          });
        }), C.append(N), b.append(B, H, C), c.append(b);
      }
      const m = ut("common.done");
      te(a.card, c), te(a.card, l), te(a.card, m), await new Promise((g, b) => {
        const O = (H) => {
          if (!p) {
            p = !0;
            for (const L of y) L.abort(new Error("operation-superseded"));
            t.removeEventListener("abort", B), e.abortSignal?.removeEventListener("abort", C), H();
          }
        }, B = () => O(() => b(Wo(t))), C = () => O(() => b(Wo(e.abortSignal)));
        t.addEventListener("abort", B, { once: !0 }), e.abortSignal?.addEventListener("abort", C, { once: !0 }), m.addEventListener("click", () => O(g), { once: !0 });
      });
    } finally {
      for (const o of r) clearInterval(o);
      for (const o of i) o();
      for (const o of n) M5(o);
      for (const o of e.rows) o.value.fill(0);
      Sa();
    }
  });
}
function Rm(e) {
  const t = Ts(e);
  if (t.v !== 1 || !Array.isArray(t.copies) || t.copies.length === 0 || ["record_meta", "dek_nonce", "wrapped_dek"].some((n) => Object.hasOwn(t, n)) || t.scheme !== void 0 && t.scheme !== "machine-aesgcm-v1") throw new Error("protected HD requires an existing base/root wrap");
  for (const n of t.copies) {
    const r = At(n);
    if (r.kind !== "passkey" || r.kdf !== "webauthn-prf-hkdf-sha256" || r.credential_id !== void 0 && (typeof r.credential_id != "string" || r.credential_id.length === 0)) throw new Error("invalid protected HD passkey copy");
    dr(r.prf_salt, [32]), dr(r.nonce, [12]), dr(r.wrapped, [48]);
  }
  return e;
}
function Ap(e) {
  const t = Ts(e);
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return ye(t);
}
function Cm(e, t, n) {
  const r = At(e);
  Dt(r, ["envelope", "accounts", "expectedAccount0"]);
  const i = At(r.envelope);
  if (Dt(i, ["ciphertext", "nonce", "wrap_meta"]), typeof i.ciphertext != "string" || typeof i.nonce != "string" || typeof i.wrap_meta != "string") throw new Error("invalid protected HD envelope");
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(t)) throw new Error("invalid protected HD name");
  const o = i, s = Zn(o);
  if (s.recordMetadata?.kind !== "hd-seed" || Ap(o.wrap_meta) !== Ap(n)) throw new Error("protected HD result root mismatch");
  const a = pa({ kind: "hd-seed", profile: Ss, accounts: r.accounts });
  if (ye(a) !== ye(s.recordMetadata)) throw new Error("protected HD result table mismatch");
  const c = At(r.expectedAccount0);
  Dt(c, ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"]);
  const l = Wl(a.accounts[0]);
  if (ye(c) !== ye(l)) throw new Error("protected HD result account0 mismatch");
  return { envelope: { ...o }, accounts: a.accounts, expectedAccount0: l };
}
async function V5(e) {
  e.assertCurrent(), Rm(e.wrapMeta);
  const t = Ww(e.words, e.passphrase);
  let n, r, i;
  try {
    const o = Mc(t.seed);
    e.assertCurrent();
    const s = { kind: "hd-seed", profile: Ss, accounts: o }, a = ba(e.name, s);
    n = e2(t);
    const c = await Ql(n, e.vmk, a);
    e.assertCurrent();
    const d = { envelope: ed(c, e.wrapMeta, a), accounts: o, expectedAccount0: Wl(o[0]) };
    r = await wi(c, e.vmk, a), e.assertCurrent(), i = Vw(r);
    const u = (p, h) => p.length === h.length && p.every((y, w) => y === h[w]);
    if (!u(i.entropy, t.entropy) || !u(i.seed, t.seed) || i.passphraseRequired !== t.passphraseRequired || ye(Mc(i.seed)) !== ye(o)) throw new Error("protected HD creation reopen mismatch");
    const f = Cm(d, e.name, e.wrapMeta);
    return e.assertCurrent(), f;
  } finally {
    n?.fill(0), r?.fill(0), Is(i), Is(t);
  }
}
const Lm = 21e5;
function Hm(e) {
  try {
    const t = At(e);
    if (Dt(t, ["name", "mode", "wrapMeta"]), typeof t.name != "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(t.name) || t.mode !== "create" && t.mode !== "import") throw new Error("invalid protected HD name/mode");
    return { name: t.name, mode: t.mode, wrapMeta: Rm(t.wrapMeta) };
  } catch {
    throw new A("invalid_payload", "sealHdWallet requires only name, create/import mode and an existing base root");
  }
}
function vr(e) {
  const t = e.deadlineAt - Date.now();
  if (!Number.isSafeInteger(e.deadlineAt) || t <= 0 || t > Lm) throw new A("authorization_window_timeout", "protected HD window expired", !0);
  return t;
}
function q5(e) {
  const t = At(e);
  if (Dt(t, ["kind", "name", "mode", "wrapMeta", "deadlineAt"]), t.kind !== "protected-hd-wallet" || typeof t.deadlineAt != "number") throw new A("invalid_payload", "invalid protected HD window request");
  const r = { ...Hm({ name: t.name, mode: t.mode, wrapMeta: t.wrapMeta }), kind: "protected-hd-wallet", deadlineAt: t.deadlineAt };
  return vr(r), Object.freeze(r);
}
function ra(e, t) {
  try {
    const n = At(e);
    if (Dt(n, ["kind", "envelope", "accounts", "expectedAccount0"]), n.kind !== "sealed-hd-wallet") throw new Error("invalid result kind");
    return vr(t), { kind: "sealed-hd-wallet", ...Cm({ envelope: n.envelope, accounts: n.accounts, expectedAccount0: n.expectedAccount0 }, t.name, t.wrapMeta) };
  } catch (n) {
    throw n instanceof A ? n : new A("authorization_result_invalid", "protected HD result is invalid");
  }
}
async function W5(e, t, n) {
  const r = new AbortController(), i = () => t.reason instanceof Error ? t.reason : new A("authorization_cancelled", "protected HD operation cancelled", !0), o = () => r.abort(i());
  t.addEventListener("abort", o, { once: !0 }), t.aborted && o();
  const s = () => {
    if (r.signal.aborted) throw r.signal.reason;
    vr(e);
  };
  let a, c;
  const l = (d) => c ? Promise.reject(new A("authorization_result_invalid", "protected HD wallet is already being sealed")) : (c = (async () => {
    let u, f, p, h = [];
    try {
      s(), h = ma(e.wrapMeta);
      const y = await Aa(h, qt(), r.signal);
      u = y.prfOutput, f = y.prfSalt, s(), p = await Jw(e.wrapMeta, { kind: "passkey", prfOutput: u, prfSalt: f }), s();
      const w = await V5({ name: e.name, words: d.words, passphrase: d.passphrase, vmk: p, wrapMeta: e.wrapMeta, assertCurrent: s });
      if (s(), ye(w.accounts) !== ye(d.reviewedAccounts)) throw new A("authorization_result_invalid", "protected HD reviewed account table changed");
      a = ra({ kind: "sealed-hd-wallet", ...w }, e);
    } finally {
      u?.fill(0), f?.fill(0), p?.fill(0), h.forEach((y) => y.prfSalt.fill(0)), d.words = "", d.passphrase = "", d.reviewedAccounts = [];
    }
  })(), c);
  try {
    if (s(), await n(e, r.signal, l), c && await c, s(), !a) throw new A("authorization_result_invalid", "protected HD wallet was not sealed");
    return ra(a, e);
  } catch (d) {
    throw r.abort(d), c && await c.catch(() => {
    }), d;
  } finally {
    t.removeEventListener("abort", o);
  }
}
const G5 = [12, 15, 18, 21, 24];
function dl(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean);
}
const Z5 = new Set(pi);
function Y5(e, t = 3) {
  for (let n = Math.min(4, e.length); n >= 1; n -= 1) {
    const r = e.slice(0, n), i = pi.filter((o) => o.startsWith(r));
    if (i.length > 0) return i.slice(0, t);
  }
  return [];
}
function Sp(e) {
  const t = dl(e);
  if (t.length === 0) return { ok: !1, reason: "empty" };
  const n = t.findIndex((r) => !Z5.has(r));
  return n >= 0 ? { ok: !1, reason: "unknown-word", position: n + 1, word: t[n], suggestions: Y5(t[n]) } : G5.includes(t.length) ? Yx(t.join(" "), pi) ? { ok: !0, words: t } : { ok: !1, reason: "checksum" } : { ok: !1, reason: "count", count: t.length };
}
function X5(e, t = Math.random) {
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
    for (; d.length < 2; ) d.push(s(a) ?? s(pi));
    const u = [l, ...d];
    for (let f = u.length - 1; f > 0; f -= 1) {
      const p = Math.floor(t() * (f + 1));
      [u[f], u[p]] = [u[p], u[f]];
    }
    return { position: c, options: u, answer: l };
  });
}
const _p = (e, t) => e.every((n) => t[n.position] === n.answer);
async function J5(e, t) {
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
function Q5() {
  const e = new Uint32Array(1);
  return crypto.getRandomValues(e), e[0] / 2 ** 32;
}
function e6(e, t = Q5) {
  return X5(e, t);
}
function X(e, t, n) {
  const r = document.createElement(e);
  return r.className = `${t} dynamic`, n !== void 0 && J(r, n), r;
}
function Nm(e) {
  const t = document.createElement(e);
  return t.className = e === "textarea" ? "field textarea" : "field", t.setAttribute("autocomplete", "off"), t.setAttribute("autocapitalize", "off"), t.setAttribute("autocorrect", "off"), t.setAttribute("spellcheck", "false"), t instanceof HTMLInputElement && (t.type = "password"), t;
}
const ia = "http://www.w3.org/2000/svg", t6 = ["M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0", "M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0"], n6 = [
  "M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49",
  "M14.084 14.158a3 3 0 0 1-4.242-4.242",
  "M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143",
  "m2 2 20 20"
];
function r6(e) {
  const t = document.createElementNS(ia, "svg"), n = {
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "2",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true"
  };
  for (const [r, i] of Object.entries(n)) t.setAttribute(r, i);
  for (const r of e ? n6 : t6) {
    const i = document.createElementNS(ia, "path");
    i.setAttribute("d", r), t.append(i);
  }
  return t;
}
function i6(e) {
  const t = document.createElementNS(ia, "svg");
  for (const [r, i] of Object.entries({ viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round" })) t.setAttribute(r, i);
  const n = document.createElementNS(ia, "path");
  return n.setAttribute("d", e ? "m6 9 6 6 6-6" : "m9 18 6-6-6-6"), t.append(n), t;
}
let o6 = 0;
function Ec(e) {
  const t = X("div", "hd-field"), n = `hd-passphrase-${++o6}`, r = X("label", "hd-field-label", e);
  r.htmlFor = n;
  const i = X("div", "hd-secret-row"), o = Nm("input");
  o.id = n;
  const s = document.createElement("button");
  s.type = "button", s.className = "hd-reveal", s.setAttribute("aria-controls", n);
  const a = X("span", "hd-reveal-label"), c = (l) => {
    o.type = l ? "text" : "password", s.setAttribute("aria-pressed", String(l)), J(a, l ? "hd.hideValue" : "hd.showValue"), s.textContent = "", s.append(r6(l), a);
  };
  return s.addEventListener("click", () => c(o.type === "password")), c(!1), i.append(o, s), t.append(r, i), { wrap: t, input: o, toggle: s, hide: () => c(!1) };
}
function s6(e, t, n) {
  return t === "" || !n && t.length < e.length ? "hint" : e === t ? "match" : "mismatch";
}
function Ur(e, ...t) {
  const n = X("div", `hd-notice hd-notice-${e}`);
  return n.setAttribute("role", e === "error" ? "alert" : "note"), t.forEach((r, i) => n.append(X("span", i === 0 && t.length > 1 ? "hd-notice-lead" : "hd-notice-text", r))), n;
}
function Ac(e) {
  const t = X("ol", "hd-stepper");
  return Um(t, "hd.stepsLabel"), ["hd.stepSetup", "hd.stepBackup", "hd.stepCheck"].forEach((n, r) => {
    const i = r + 1, o = document.createElement("li");
    o.className = i < e ? "done" : i === e ? "current" : "", i === e && o.setAttribute("aria-current", "step");
    const s = document.createElement("span");
    s.className = "hd-step-dot", s.textContent = i < e ? "✓" : String(i);
    const a = document.createElement("span");
    a.className = "hd-step-name", J(a, n), o.append(s, a), t.append(o);
  }), t;
}
function Um(e, t) {
  const n = document.createElement("span");
  J(n, t), e.setAttribute("aria-label", n.textContent ?? "");
}
function Ip(e, t, n) {
  const r = X("div", "hd-fold"), i = document.createElement("button");
  i.type = "button", i.className = "hd-fold-header";
  const o = X("span", "hd-fold-chevron");
  o.setAttribute("aria-hidden", "true");
  const s = X("span", "hd-fold-title", e), a = X("span", "hd-fold-hint");
  i.append(o, s, a);
  const c = X("div", "hd-fold-body"), l = () => {
    i.setAttribute("aria-expanded", String(n)), o.textContent = "", o.append(i6(n)), c.hidden = !n, a.hidden = n, J(a, n ? be("") : t());
  };
  return i.addEventListener("click", () => {
    n = !n, l();
  }), l(), r.append(i, c), { wrap: r, body: c, refresh: l };
}
function Tp(e, t = {}) {
  const n = X("ol", "hd-words");
  return Um(n, "hd.stepBackup"), t.hidden && (n.classList.add("hd-words-hidden"), n.setAttribute("aria-hidden", "true")), e.forEach((r, i) => {
    const o = document.createElement("li");
    t.bad === i && (o.className = "bad");
    const s = document.createElement("span");
    s.className = "hd-word-index", s.textContent = String(i + 1);
    const a = document.createElement("span");
    t.hidden ? J(a, "hd.hiddenWord") : a.textContent = r, o.append(s, a), n.append(o);
  }), n;
}
function a6(e) {
  const t = Wl(e), n = X("div", "hd-addresses"), r = [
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
function Bp(e, t) {
  const n = Ww(e, t);
  try {
    return Mc(n.seed);
  } finally {
    Is(n);
  }
}
const c6 = 250, l6 = (e, t, n) => new Promise((r, i) => {
  const o = [];
  let s = [], a = "", c = "", l = "", d = [], u = {}, f = [], p = !1, h = !1, y = 0;
  const w = () => {
    for (const S of o.splice(0)) S();
  }, m = (S, I) => (w(), y += 1, oo(S, I)), g = (S) => {
    if (!p) {
      p = !0, t.removeEventListener("abort", b), w(), s = [], a = "", c = "", l = "";
      for (const I of d)
        I.answer = "", I.options.fill("");
      d = [], u = {}, f = [], Sa(), S();
    }
  }, b = () => g(() => i(t.reason instanceof Error ? t.reason : new Error("operation-cancelled")));
  if (t.aborted) {
    b();
    return;
  }
  t.addEventListener("abort", b, { once: !0 });
  const O = "hd.title", B = be(e.name), C = (S, I, $ = !1, R = !1) => {
    const U = y;
    S.addEventListener("click", () => {
      if (!(p || U !== y || h && !R))
        try {
          I();
        } catch (F) {
          g(() => i(F));
        }
    }, { once: $ });
  }, H = (S, I, $ = "input") => {
    const R = y;
    S.addEventListener($, (U) => {
      if (!(p || R !== y || h))
        try {
          I(U);
        } catch (F) {
          g(() => i(F));
        }
    });
  }, L = (S) => {
    const I = ut(S);
    return I.classList.add("secondary"), I;
  }, T = () => {
    const S = L("common.cancel");
    return C(S, () => g(() => i(new Error("operation-cancelled"))), !0, !0), S;
  }, N = (S) => {
    o.push(() => {
      S.value = "";
    });
  }, D = (S) => {
    o.push(() => {
      S.textContent = "";
    });
  }, k = (S, I, $, R) => {
    if (h) return;
    h = !0;
    for (const F of ["input", "textarea", "button"])
      S.querySelectorAll(F).forEach((z) => {
        z !== I && (z.disabled = !0);
      });
    J($, "hd.working"), n(R).then(() => g(r), (F) => g(() => i(F)));
  }, E = () => {
    const S = () => !!(a || c);
    let I = !1;
    const $ = () => s6(a, c, I), R = () => {
      const M = $();
      return M === "mismatch" ? "hd.passphraseMismatch" : M === "match" ? "hd.passphraseMatch" : a !== c ? "hd.passphraseConfirmPending" : "hd.passphraseHint";
    }, U = Ip("hd.passphraseTitle", () => a !== c ? R() : S() ? "hd.passphraseSet" : "hd.passphraseFolded", S()), F = Ec("hd.passphraseLabel"), z = Ec("hd.passphraseAgain");
    F.input.value = a, z.input.value = c;
    for (const M of [F, z])
      N(M.input), o.push(M.hide);
    const K = X("p", "hd-hint"), j = () => {
      c === "" && (I = !1);
      const M = $() === "mismatch";
      K.className = `hd-hint dynamic${M ? " hd-error" : $() === "match" ? " hd-ok" : ""}`, K.setAttribute("role", M ? "alert" : "status"), z.input.setAttribute("aria-invalid", String(M)), J(K, R());
    }, q = () => {
      I = !0, j();
    };
    return H(z.input, q, "blur"), H(z.input, (M) => {
      M.key === "Enter" && q();
    }, "keydown"), C(z.toggle, q), H(z.input, () => {
      I = !1, j();
    }, "focus"), U.body.append(X("p", "hd-hint", "hd.passphraseBody"), F.wrap, z.wrap, K), { wrap: U.wrap, fields: [F, z], refresh: j };
  }, x = () => {
    const S = m(O, B);
    te(S.card, Ac(1)), te(S.card, X("p", "hd-hint", "hd.generateHint"));
    const I = E(), $ = ut("hd.generateCta"), R = () => {
      a = I.fields[0].input.value, c = I.fields[1].input.value, I.refresh(), $.disabled = a !== c;
    };
    I.fields.forEach((U) => H(U.input, R)), I.refresh(), $.disabled = a !== c, C($, () => {
      if (a === c) {
        if (s.length === 0) {
          const U = new Uint8Array(16);
          try {
            crypto.getRandomValues(U), s = t2(U).split(" ");
          } finally {
            U.fill(0);
          }
        }
        d.length === 0 && (d = e6(s)), v();
      }
    }), te(S.card, I.wrap), te(S.card, $), te(S.card, T());
  }, v = () => {
    const S = m(O, B);
    te(S.card, Ac(2)), te(S.card, X("p", "hd-step-title", Oe("hd.backupTitle", { count: s.length }))), te(S.card, X("p", "hd-hint", "hd.backupBody"));
    const I = X("div", "hd-backup");
    D(I);
    let $ = !1;
    const R = (z) => {
      I.textContent = "";
      const K = X("div", "hd-words-frame");
      if (K.append(Tp(s, { hidden: z })), z) {
        const G = X("div", "hd-reveal-overlay"), re = L(Oe("hd.backupShow", { count: s.length }));
        re.classList.add("hd-inline"), C(re, () => R(!1)), G.append(re, X("span", "hd-reveal-note", "hd.backupScreen")), K.append(G), I.append(K);
        return;
      }
      const j = X("div", "hd-word-tools"), q = L($ ? "hd.backupCopied" : "hd.backupCopy");
      q.classList.add("hd-inline");
      const M = y;
      C(q, () => {
        J5(s.join(" "), () => !p && M === y).then((G) => {
          !G || p || M !== y || ($ = !0, J(q, "hd.backupCopied"));
        }, () => {
        });
      });
      const W = L("hd.backupHide");
      W.classList.add("hd-inline"), C(W, () => R(!0)), j.append(q, W, X("span", "hd-hint", "hd.backupClipboard")), I.append(K, j);
    };
    R(!0), te(S.card, I), a && te(S.card, Ur("warning", "hd.passphraseBackupReminder")), te(S.card, Ur("note", "hd.backupAgentNote"));
    const U = L("hd.back");
    C(U, () => {
      u = {}, x();
    }, !0);
    const F = ut("hd.backupDone");
    C(F, () => _(), !0), te(S.card, F), te(S.card, U), te(S.card, T());
  }, _ = () => {
    const S = m(O, B);
    f = Bp(s.join(" "), a), te(S.card, Ac(3)), te(S.card, X("p", "hd-step-title", "hd.checkTitle")), te(S.card, X("p", "hd-hint", "hd.checkBody"));
    const I = X("div", "hd-problem"), $ = ut("hd.createCta");
    $.classList.add("hd-gated");
    const R = () => {
      const K = d.find((j) => u[j.position] && u[j.position] !== j.answer);
      I.textContent = "", K && I.append(Ur("error", Oe("hd.checkWrong", { position: K.position }), Oe("hd.checkWrongHint", { position: K.position }))), $.disabled = h || !_p(d, u);
    };
    for (const K of d) {
      const j = X("div", "hd-quiz");
      j.setAttribute("role", "radiogroup");
      const q = X("span", "hd-field-label", Oe("hd.checkWord", { position: K.position }));
      q.id = `hd-quiz-${K.position}`, j.setAttribute("aria-labelledby", q.id), j.append(q);
      const M = K.options.map((W) => {
        const G = document.createElement("button");
        return G.type = "button", G.className = "hd-option", G.setAttribute("role", "radio"), G.setAttribute("aria-checked", "false"), G.textContent = W, C(G, () => {
          u = { ...u, [K.position]: W }, M.forEach((re) => {
            const ne = re === G;
            re.setAttribute("aria-checked", String(ne)), re.classList.remove("selected", "wrong"), ne && re.classList.add(W === K.answer ? "selected" : "wrong");
          }), R();
        }), G;
      });
      j.append(...M), D(j), te(S.card, j);
    }
    R();
    const U = qs(), F = L("hd.checkAgain"), z = T();
    C(F, () => {
      u = {}, f = [], v();
    }, !0), C($, () => {
      $.disabled || !_p(d, u) || k(S.card, z, U, { words: s.join(" "), passphrase: a, reviewedAccounts: f });
    }), te(S.card, I), te(S.card, X("p", "hd-hint", "hd.passkeyNote")), te(S.card, U), te(S.card, $), te(S.card, F), te(S.card, z);
  }, P = () => {
    const S = m(O, B);
    te(S.card, X("p", "hd-hint", "hd.importHint"));
    const I = X("label", "hd-field"), $ = X("span", "hd-field-label", "hd.importLabel"), R = Nm("textarea");
    R.rows = 3;
    const U = document.createElement("span");
    J(U, "hd.importPlaceholder"), R.placeholder = U.textContent ?? "", R.value = l, N(R), I.append($, R);
    const F = X("div", "hd-import-words"), z = X("div", "hd-import-verdict"), K = X("div", "hd-import-passphrase"), j = X("div", "hd-preview");
    for (const Ie of [F, z, j]) D(Ie);
    const q = Ip("hd.importPassphrase", () => "hd.importPassphraseFolded", !!a), M = Ec("hd.passphraseLabel");
    M.input.value = a, N(M.input), o.push(M.hide), q.body.append(M.wrap, X("p", "hd-hint", "hd.importPassphraseHint")), K.append(q.wrap);
    const W = qs(), G = ut("hd.importCta"), re = T();
    G.classList.add("hd-gated");
    let ne = Sp(l), xe = null, Ye, hn = 0;
    o.push(() => {
      Ye !== void 0 && clearTimeout(Ye), Ye = void 0, hn += 1, xe = null;
    });
    const Sr = () => ne.ok ? { words: qw(ne.words.join(" ")), passphrase: a } : null, Jm = () => {
      z.textContent = "";
      const Ie = dl(l);
      if (F.textContent = "", Ie.length > 0 ? F.append(Tp(Ie, { bad: !ne.ok && ne.reason === "unknown-word" ? ne.position - 1 : void 0 })) : F.append(X("p", "hd-hint", "hd.importLocal")), ne.ok)
        z.append(X("p", "hd-hint hd-ok", Oe("hd.importOk", { count: ne.words.length })));
      else if (ne.reason === "unknown-word") {
        const wn = Ur(
          "error",
          Oe("hd.importUnknown", { position: ne.position, word: ne.word }),
          ...ne.suggestions[0] ? [Oe("hd.importDidYouMean", { word: ne.suggestions[0] })] : []
        );
        if (ne.suggestions.length > 0) {
          const yn = X("div", "hd-suggestions"), mi = ne.position;
          for (const Zd of ne.suggestions) {
            const Na = L(Oe("hd.importUse", { word: Zd }));
            Na.classList.add("hd-inline"), C(Na, () => {
              l = dl(l).map((Qm, eb) => eb === mi - 1 ? Zd : Qm).join(" "), R.value = l, Ha();
            }), yn.append(Na);
          }
          wn.append(yn);
        }
        z.append(wn);
      } else ne.reason === "checksum" ? z.append(Ur("error", Oe("hd.importChecksum", { count: Ie.length }), "hd.importChecksumHint")) : ne.reason === "count" && z.append(Ur("error", Oe("hd.importCount", { count: ne.count })));
      K.hidden = !ne.ok;
    }, Wd = () => {
      j.textContent = "";
      const Ie = Sr();
      if (G.disabled = h || !xe || !Ie || xe.words !== Ie.words || xe.passphrase !== Ie.passphrase, !xe || G.disabled) return;
      const wn = X("div", "hd-preview-box"), yn = X("p", "hd-preview-title");
      yn.append(X("span", "hd-account-index", Oe("hd.accountIndex", { account: 0 })), X("span", "", "hd.importPreviewTitle")), wn.append(yn, a6(xe.accounts[0]), X("p", "hd-hint", "hd.btcTaprootInfo"), X("p", "hd-hint", "hd.importPreviewHint")), j.append(wn);
    }, Gd = () => {
      Ye !== void 0 && clearTimeout(Ye), Ye = void 0, xe = null, hn += 1, Wd();
      const Ie = Sr();
      if (!Ie) return;
      const wn = hn, yn = y;
      Ye = setTimeout(() => {
        if (Ye = void 0, !(p || yn !== y || wn !== hn))
          try {
            const mi = Bp(Ie.words, Ie.passphrase);
            if (p || yn !== y || wn !== hn) return;
            xe = { ...Ie, accounts: mi }, Wd();
          } catch (mi) {
            g(() => i(mi));
          }
      }, c6);
    }, Ha = () => {
      ne = Sp(l), Jm(), Gd();
    };
    H(R, () => {
      l = R.value, Ha();
    }), H(M.input, () => {
      a = M.input.value, Gd();
    }), C(G, () => {
      const Ie = Sr();
      G.disabled || !Ie || !xe || xe.words !== Ie.words || xe.passphrase !== Ie.passphrase || k(S.card, re, W, { words: Ie.words, passphrase: Ie.passphrase, reviewedAccounts: xe.accounts });
    }), Ha(), te(S.card, I), te(S.card, F), te(S.card, z), te(S.card, K), te(S.card, j), te(S.card, X("p", "hd-hint", "hd.passkeyNote")), te(S.card, W), te(S.card, G), te(S.card, re);
  };
  try {
    e.mode === "create" ? x() : P();
  } catch (S) {
    g(() => i(S));
  }
}), Dm = `avibe-vault-setup:v1:${he.buildHash}:`, d6 = `avibe-vault-setup-result:${he.buildHash}:`, u6 = `avibe-vault-setup-error:${he.buildHash}:`, f6 = 300 * 1e3, ul = 300 * 1e3, Pp = 30 * 1e3, p6 = 8 * 1e3, h6 = 5 * 1e3, w6 = 1500, Ue = new ib();
let $p = !1;
function y6(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return (t.locale === "en" || t.locale === "zh") && (t.theme === "light" || t.theme === "dark");
}
function zm(e) {
  if (!y6(e))
    throw new A("invalid_payload", "appearance must include locale and theme");
  return e;
}
function g6(e) {
  return e == null ? null : zm(e);
}
function Oa(e) {
  const t = Bk(e.locale);
  document.documentElement.setAttribute("data-theme", e.theme), t && Rk();
}
function Mm() {
  const e = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
  return { locale: Pk(), theme: e };
}
function Vt(e) {
  if (typeof e != "object" || e === null)
    throw new A("invalid_payload", "request payload must be an object");
  return e;
}
function Km(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new A("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function Le(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new A("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function Vd(e, t) {
  if (typeof e != "object" || e === null) throw new A("invalid_payload", `${t} must be an object`);
  return e;
}
function m6(e) {
  const t = Vd(e, "envelope");
  return {
    ciphertext: Le(t.ciphertext, "envelope.ciphertext"),
    nonce: Le(t.nonce, "envelope.nonce"),
    wrap_meta: Le(t.wrap_meta, "envelope.wrap_meta")
  };
}
function b6(e) {
  const t = Vd(e, "material");
  return { name: Le(t.name, "material.name"), envelope: m6(t.envelope) };
}
function v6(e) {
  const t = e == null ? {} : Vt(e);
  return { wrapMeta: Km(t.wrapMeta, "wrapMeta") };
}
function Fm(e) {
  const t = Vt(e), n = !!t.existingProtectedVault;
  if (n && t.rootMetadata !== void 0)
    throw new A("invalid_payload", "vault root metadata cannot be replaced during setup");
  const r = t.registrationSurface;
  if (r !== void 0 && r !== "top-level")
    throw new A("invalid_payload", "invalid setup registration surface");
  return {
    vaultUserHandle: Le(t.vaultUserHandle, "vaultUserHandle"),
    displayName: Le(t.displayName, "displayName"),
    existingProtectedVault: n,
    ...r === "top-level" ? { registrationSurface: r } : {},
    authzCreationOptions: t.authzCreationOptions,
    ...t.rootMetadata !== void 0 ? { rootMetadata: t.rootMetadata } : {},
    ...t.policy !== void 0 ? { policy: ad(t.policy) } : {}
  };
}
function x6(e) {
  const t = Vt(e);
  return {
    wrapMeta: Le(t.wrapMeta, "wrapMeta"),
    ...t.policy !== void 0 ? { policy: ad(t.policy) } : {}
  };
}
function k6(e) {
  const t = Vt(e);
  if (!Array.isArray(t.items) || t.items.length === 0)
    throw new A("invalid_payload", "approveRelease requires a non-empty items array");
  return { items: t.items.map((n) => c5(n, b6)) };
}
function E6(e) {
  const t = Vt(e);
  if (t.operation !== "delete_secret") throw new A("invalid_payload", "deleteAuthzAssertion only supports delete_secret");
  return {
    challengeId: Le(t.challengeId, "challengeId"),
    operation: "delete_secret",
    secretName: Le(t.secretName, "secretName"),
    webauthn: t.webauthn
  };
}
function jm() {
  if (typeof crypto.randomUUID == "function") return crypto.randomUUID();
  const e = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(e, (t) => t.toString(16).padStart(2, "0")).join("");
}
async function Op(e) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(e)));
}
function A6(e) {
  return new Promise((t, n) => {
    const r = () => {
      n(Ar(e));
    };
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function S6(e) {
  for (const t of e)
    if (t.aborted) return Ar(t);
  return new Error("operation-superseded");
}
function eo(e) {
  const t = new AbortController(), n = [], r = (i) => {
    t.signal.aborted || t.abort(Ar(i));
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
async function Rp(e) {
  const t = eo(e.abortSignals);
  try {
    await Promise.race([
      Ak(ma(e.wrapMeta), qt(), e.challenge, t.signal).catch((n) => {
        throw t.signal.aborted ? S6(e.abortSignals) : n;
      }),
      ...e.abortSignals.map((n) => A6(n))
    ]);
  } finally {
    t.cleanup();
  }
}
async function Ra(e) {
  await jt(async (t) => {
    const n = async (o, s) => {
      const a = eo([t, ...e.abortSignal ? [e.abortSignal] : []]);
      try {
        const c = await li(
          {
            prompt: Cp(e),
            wrapMeta: e.wrapMeta,
            passkey: e.passkey
          },
          a.signal,
          o,
          { onKeepOpen: e.keepOpen, knownTarget: s }
        );
        if (e.passkey === "unlock") {
          if (c.kind !== "unlock") throw new Error("authorization unlock result is missing");
          await Uy({
            wrapMeta: e.wrapMeta,
            currentRpId: qt(),
            assertion: {
              prfOutput: ge(c.prfOutput),
              prfSalt: ge(c.prfSalt)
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
        if (!Vm(o)) throw o;
      }
    const i = e.authorizationWindow?.();
    if (i) {
      await n(i);
      return;
    }
    await Fn(Am(Cp(e), "common.continue"), t, void 0, n);
  });
}
function Cp(e) {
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
function _6(e) {
  if ("kind" in e && e.kind === "protected-display")
    return {
      ...e,
      rows: e.rows.map(({ copyChallenge: n, ...r }) => ({ ...r, ...n ? { copyChallenge: ce(n) } : {} }))
    };
  if ("kind" in e) return e;
  const t = X3(e.prompt);
  return Xg(t), { ...e, prompt: t };
}
function I6(e) {
  const t = Vt(e);
  if (!t) throw new A("invalid_payload", "authorization request must be an object");
  if (t.kind === "protected-hd-wallet") return q5(t);
  if (t.kind === "protected-display") {
    for (const r of Object.keys(t))
      if (!["kind", "name", "rows", "wrapMeta", "notAfter"].includes(r)) throw new A("invalid_payload", "display request has unknown fields");
    if (!Array.isArray(t.rows) || t.rows.length < 1 || t.rows.length > ll)
      throw new A("invalid_payload", "display rows are invalid");
    if (t.notAfter !== void 0 && (typeof t.notAfter != "number" || !Number.isFinite(t.notAfter)))
      throw new A("invalid_payload", "display notAfter is invalid");
    return {
      kind: "protected-display",
      name: Le(t.name, "name"),
      wrapMeta: Le(t.wrapMeta, "wrapMeta"),
      ...t.notAfter !== void 0 ? { notAfter: t.notAfter } : {},
      rows: t.rows.map((r) => {
        const i = Vd(r, "row");
        for (const o of Object.keys(i))
          if (!["label", "value", "fieldType", "copyChallenge"].includes(o)) throw new A("invalid_payload", "display row has unknown fields");
        if (typeof i.value != "string") throw new A("invalid_payload", "display value must be a string");
        if (i.fieldType !== void 0 && i.fieldType !== "secret" && i.fieldType !== "totp")
          throw new A("invalid_payload", "display fieldType must be secret or totp");
        return {
          ...i.label !== void 0 ? { label: Le(i.label, "row.label") } : {},
          value: i.value,
          ...i.fieldType !== void 0 ? { fieldType: i.fieldType } : {},
          ...i.copyChallenge !== void 0 ? { copyChallenge: ge(Le(i.copyChallenge, "row.copyChallenge")) } : {}
        };
      })
    };
  }
  if (t.kind === "signing-policy-downgrade") {
    if (Object.keys(t).length !== 2 || !Object.hasOwn(t, "context"))
      throw new A("invalid_payload", "policy authorization request has unknown fields");
    return {
      kind: "signing-policy-downgrade",
      context: Tm(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      })
    };
  }
  if (t.kind === "standard-reveal") {
    if (Object.keys(t).length !== 2 || !Object.hasOwn(t, "context"))
      throw new A("invalid_payload", "standard reveal authorization request has unknown fields");
    return {
      kind: "standard-reveal",
      context: Pm(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      })
    };
  }
  if (t.kind !== void 0) throw new A("invalid_payload", "authorization request kind is invalid");
  const n = t.passkey;
  if (n !== "none" && n !== "unlock" && n !== "uv")
    throw new A("invalid_payload", "authorization passkey requirement is invalid");
  if (t.keepOpen !== void 0 && t.keepOpen !== !0) throw new A("invalid_payload", "authorization keepOpen is invalid");
  return Xg(t.prompt), {
    prompt: e5(t.prompt),
    wrapMeta: Le(t.wrapMeta, "wrapMeta"),
    passkey: n,
    ...t.keepOpen === !0 ? { keepOpen: !0 } : {}
  };
}
function T6(e) {
  return Up("authorize", e, Mm());
}
function B6(e, t) {
  const n = Vt(e);
  if (!n) throw new A("authorization_result_invalid", "authorization result is invalid");
  if ("kind" in t) {
    if (t.kind === "protected-hd-wallet") return ra(n, t);
    if (t.kind === "protected-display") {
      if (n.kind !== "displayed" || Object.keys(n).length !== 1) throw new A("authorization_result_invalid", "display result is invalid");
      return { kind: "displayed" };
    }
    if (t.kind === "signing-policy-downgrade" || t.kind === "standard-reveal") {
      if (n.kind !== "assertion" || !Object.hasOwn(n, "assertion") || Object.keys(n).length !== 2)
        throw new A("authorization_result_invalid", "authorization result kind is invalid");
      return { kind: "assertion", assertion: n.assertion };
    }
    throw new A("authorization_result_invalid", "authorization request kind is invalid");
  }
  if (n.kind === "confirmed") return { kind: "confirmed" };
  if (n.kind === "unlock")
    return {
      kind: "unlock",
      prfOutput: Le(n.prfOutput, "result.prfOutput"),
      prfSalt: Le(n.prfSalt, "result.prfSalt")
    };
  throw new A("authorization_result_invalid", "authorization result kind is invalid");
}
function li(e, t, n, r = {}) {
  const { onKeepOpen: i, knownTarget: o, onPosted: s } = r;
  Ci(t);
  const a = !!i && !("kind" in e), c = "kind" in e && e.kind === "protected-hd-wallet" ? e : void 0, l = "kind" in e && e.kind === "standard-reveal" ? e : void 0;
  c && vr(c), l && zt(l.context);
  const d = n ?? jm(), u = `avibe-vault-authorization-${d}`;
  return new Promise((f, p) => {
    let h = null, y = !1, w = null, m = null, g = null, b = null;
    const O = () => T(() => p(Ar(t))), B = () => T(() => p(new A("authorization_cancelled", "requesting sandbox was unloaded", !0))), C = () => new A("authorization_window_closed", "authorization window was closed", !0), H = (N) => {
      h = N, m = setInterval(() => {
        !N.closed || g || (g = setTimeout(() => T(() => p(C())), 2500));
      }, 500);
    }, L = (N) => {
      if (N.origin !== window.location.origin) return;
      const D = N.data;
      if (!(!D || D.id !== d || !Dr(D.build)) && (!h && n && D.type === "authorization-ready" && N.source && (b && clearTimeout(b), b = null, H(N.source)), N.source === h))
        if (D.type === "authorization-ready") {
          b && clearTimeout(b), b = null;
          try {
            h?.postMessage(
              {
                type: "authorization-request",
                build: he,
                id: d,
                request: _6(a && !("kind" in e) ? { ...e, keepOpen: !0 } : e)
              },
              window.location.origin
            ), s?.();
          } catch (k) {
            T(() => p(k));
          }
        } else if (D.type === "authorization-approved")
          try {
            const k = B6(D.result, e);
            if (a && i) {
              const E = h, x = {
                id: d,
                target: E,
                isOpen: () => !E.closed,
                dismiss: () => {
                  try {
                    E.closed || E.postMessage({ type: "authorization-dismiss", build: he, id: d }, window.location.origin);
                  } catch {
                  }
                }
              };
              T(() => {
                i(x), f(k);
              }, !0);
            } else T(() => f(k));
          } catch (k) {
            T(() => p(k));
          }
        else D.type === "authorization-error" && T(() => p(new A(D.code, D.message, !!D.retryable)));
    }, T = (N, D = !1) => {
      if (!y) {
        y = !0, w && clearTimeout(w), m && clearInterval(m), g && clearTimeout(g), b && clearTimeout(b), window.removeEventListener("message", L), window.removeEventListener("pagehide", B), t?.removeEventListener("abort", O);
        try {
          !D && h && !h.closed && h.close();
        } catch {
        }
        N();
      }
    };
    if (window.addEventListener("message", L), window.addEventListener("pagehide", B, { once: !0 }), n && o) {
      if (o.closed) {
        T(() => p(C()));
        return;
      }
      H(o), b = setTimeout(() => T(() => p(C())), Pp);
    } else if (n)
      b = setTimeout(() => T(() => p(C())), Pp);
    else {
      const N = window.open(T6(d), u, "popup,width=520,height=760");
      if (!N) {
        T(() => p(new A("authorization_popup_blocked", "authorization window was blocked", !0)));
        return;
      }
      N.focus(), H(N);
    }
    if (w = setTimeout(
      () => T(() => p(new A("authorization_window_timeout", "authorization window timed out", !0))),
      c ? vr(c) : l ? Math.min(ul, zt(l.context)) : ul
    ), t) {
      if (t.aborted) {
        O();
        return;
      }
      t.addEventListener("abort", O, { once: !0 });
    }
  });
}
function P6(e) {
  return e === 0 ? "context.oneTime" : e % 60 === 0 ? Oe("context.minutes", { count: e / 60 }) : Oe("context.seconds", { count: e });
}
function to(e, t, n = "access") {
  const r = [];
  e.sessionLabel && r.push({ label: "context.session", value: be(e.sessionLabel) }), e.command && r.push({ label: "context.command", value: be(e.command), variant: "command" }), e.egress && r.push({ label: n === "sign" ? "context.signReturns" : "context.egress", value: be(e.egress) });
  const i = [
    ...e.source?.env?.map((o) => be(`${Z(n === "sign" ? "context.sourceRequestedName" : "context.sourceEnv")}: ${o}`)) ?? [],
    ...e.source?.tags?.map((o) => be(`${Z("context.sourceTag")}: ${o}`)) ?? [],
    ...e.source?.skills?.map((o) => be(`${Z("context.sourceSkill")}: ${o}`)) ?? []
  ];
  return i.length > 0 && r.push({ label: "context.source", values: i, variant: "chips" }), t?.agentFingerprint && r.push({ label: "context.agent", value: be(t.agentFingerprint), variant: "mono" }), t?.grantId && r.push({ label: "context.grant", value: be(t.grantId), variant: "mono" }), e.grantTtlSeconds !== void 0 && r.push({ label: "context.agentAccess", value: P6(e.grantTtlSeconds) }), r.push({
    label: "context.secrets",
    values: e.secrets.map(
      (o) => be(`${o.name} · ${Z(o.kind === "static" ? "context.kindStatic" : "context.kindKeypair")}`)
    ),
    variant: "chips",
    tone: "warning"
  }), { rows: r };
}
function Vm(e) {
  return e instanceof A && e.code === "authorization_window_closed";
}
async function $6(e, t, n, r) {
  let i = !1;
  const o = () => {
    i = !0, r();
  }, s = (a) => i && (a instanceof A && (a.code === "authorization_window_closed" || a.code === "authorization_window_timeout") || a instanceof Error && a.message === "operation-superseded");
  if (!(t?.isOpen() && await jt(async (c) => {
    const l = eo([c, n]);
    try {
      return await li(e, l.signal, t.id, { knownTarget: t.target, onPosted: o }), !0;
    } catch (d) {
      if (s(d)) return !0;
      if (i || !Vm(d)) throw d;
      return !1;
    } finally {
      l.cleanup();
    }
  })))
    try {
      await jt(async (a) => {
        const c = eo([a, n]);
        try {
          await Fn(
            { title: "reveal.openWindowTitle", subtitle: be(e.name), body: e.rows.length === 1 ? "reveal.openWindowBodyOne" : "reveal.openWindowBody", confirmLabel: "reveal.openWindow" },
            c.signal,
            void 0,
            async () => {
              try {
                await li(e, c.signal, void 0, { onPosted: o });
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
function O6(e) {
  return e instanceof Error && e.message === "vault-locked";
}
function R6(e) {
  return e instanceof Error && e.message === "vault-operation-aborted";
}
function qm(e, t) {
  return O6(e) ? !0 : R6(e) && ht(t).state === "locked";
}
async function C6(e, t = Ne(), n) {
  await Ny({ wrapMeta: e, currentRpId: qt(), policy: t, abortSignal: n });
}
async function L6(e, t = Ne()) {
  await jt((n) => C6(e, t, n));
}
async function qd(e) {
  let t;
  try {
    await Ra({
      ...e,
      passkey: "unlock",
      ...e.abortSignal ? { onUnlocked: (n) => {
        t = n, e.onUnlocked?.(n);
      } } : {}
    });
  } catch (n) {
    throw e.abortSignal ? (t?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), t?.release()) : ht(e.wrapMeta).state === "unlocked" && wt({ broadcast: !0, reason: "manual-lock" }), n;
  } finally {
    e.onUnlocked || t?.release();
  }
}
async function H6(e, t) {
  if (ht(e).state !== "unlocked") {
    if (!e) throw new Error("vault-locked");
    await L6(e);
  }
  return await ka(t, { renewOnSuccess: !0, ...e ? { expectedWrapMeta: e } : {} });
}
async function Wm(e) {
  const t = ht(e.bindRoot ? void 0 : e.wrapMeta).state, n = Ne(), r = Sm({ tier: e.tier, vaultState: t, policy: n });
  let i = !1, o;
  const s = async () => {
    const c = e.bindRoot ? xa(e.wrapMeta) : void 0;
    try {
      await qd({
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
      const u = await ka(
        async (f, p, h) => {
          const y = await e.buildPrompt(f, p, h);
          return r.confirm && !l && (await Ra({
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
      throw !e.bindRoot && i && !d && ht().state === "unlocked" && wt({ broadcast: !0, reason: "manual-lock" }), u;
    }
  };
  try {
    return r.passkey === "unlock" ? (await s(), await a("none", !0)) : await a(r.passkey === "uv" ? "uv" : "none");
  } catch (c) {
    if (!e.bindRoot && r.passkey !== "unlock" && qm(c, e.wrapMeta))
      return await s(), await a("none", !0);
    throw e.bindRoot && o?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), c;
  } finally {
    o?.release();
  }
}
function et(e, t) {
  if (e instanceof A) return e;
  if (Ty(e)) return new A("passkey_cancelled", "passkey-cancelled", !0);
  const n = e instanceof Error ? e.message : t;
  switch (n) {
    case "passkey-cancelled":
      return new A("passkey_cancelled", n, !0);
    case "passkey-prf-unavailable":
      return new A("passkey_prf_unavailable", n);
    case "passkey-not-configured":
      return new A("passkey_not_configured", n);
    case "passkey-multiple-not-supported":
      return new A("passkey_multiple_not_supported", n);
    case "vault-operation-aborted":
      return new A("vault_operation_aborted", n, !0);
    default:
      return new A(t, n);
  }
}
function N6(e) {
  return ce(new TextEncoder().encode(JSON.stringify(e))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function U6(e) {
  return Fm(JSON.parse(new TextDecoder().decode(ge(e))));
}
function D6(e, t) {
  return Up("setup", e, Mm(), { req: N6(t) });
}
function Sc(e) {
  const t = Vt(e);
  return {
    credentialId: Le(t.credentialId, "credentialId"),
    ...t.authzRegistration !== void 0 ? { authzRegistration: t.authzRegistration } : {}
  };
}
function Ca(e) {
  return `${d6}${e}`;
}
function La(e) {
  return `${u6}${e}`;
}
function Lp(e) {
  try {
    localStorage.removeItem(Ca(e)), localStorage.removeItem(La(e));
  } catch {
  }
}
function z6(e, t) {
  try {
    localStorage.setItem(Ca(e), JSON.stringify({ build: he, result: t })), localStorage.removeItem(La(e));
  } catch {
  }
}
function M6(e, t) {
  try {
    localStorage.setItem(
      La(e),
      JSON.stringify({ build: he, code: t.code, message: t.message, retryable: t.retryable })
    ), localStorage.removeItem(Ca(e));
  } catch {
  }
}
function Gm(e) {
  if (window.self === window.top)
    return pd({
      rpId: qt(),
      vaultUserHandle: e.vaultUserHandle,
      displayName: e.displayName,
      authzCreationOptions: e.authzCreationOptions
    });
  const t = jm(), n = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${Dm}${t}`);
  let r = null;
  return Lp(t), new Promise((i, o) => {
    let s = !1, a = null, c = null, l = null;
    const d = () => u(() => o(new A("setup_window_closed", "requesting sandbox was unloaded", !0))), u = (y) => {
      if (!s) {
        s = !0, a && clearTimeout(a), c && clearInterval(c), l && clearTimeout(l), window.removeEventListener("visibilitychange", p), window.removeEventListener("focus", p), window.removeEventListener("storage", p), window.removeEventListener("message", h), window.removeEventListener("pagehide", d), n?.close(), Lp(t);
        try {
          r?.close();
        } catch {
        }
        y();
      }
    }, f = () => {
      let y = null, w = null;
      try {
        y = localStorage.getItem(Ca(t)), w = localStorage.getItem(La(t));
      } catch {
        return !1;
      }
      if (y) {
        try {
          const m = Vt(JSON.parse(y));
          if (!Dr(m.build)) throw new A("sandbox_build_mismatch");
          const g = Sc(m.result);
          u(() => i(g));
        } catch (m) {
          const g = m instanceof Error ? m.message : "stored setup result is invalid";
          u(() => o(new A("setup_storage_invalid", g)));
        }
        return !0;
      }
      if (w) {
        try {
          const m = Vt(JSON.parse(w));
          if (!Dr(m.build)) throw new A("sandbox_build_mismatch");
          u(
            () => o(new A(Le(m.code, "code"), Km(m.message, "message"), !!m.retryable))
          );
        } catch (m) {
          const g = m instanceof Error ? m.message : "stored setup error is invalid";
          u(() => o(new A("setup_storage_invalid", g)));
        }
        return !0;
      }
      return !1;
    }, p = () => {
      f();
    }, h = (y) => {
      if (y.origin !== window.location.origin || y.source !== r) return;
      const w = y.data;
      !w || w.id !== t || !Dr(w.build) || (w.type === "setup-created" ? u(() => i(Sc(w.result))) : w.type === "setup-error" && u(() => o(new A(w.code, w.message, !!w.retryable))));
    };
    if (a = setTimeout(() => {
      f() || u(() => o(new A("setup_window_timeout", "setup window timed out", !0)));
    }, f6), c = setInterval(() => {
      !r?.closed || l || f() || (l = setTimeout(() => {
        f() || u(() => o(new A("setup_window_closed", "setup window was closed", !0)));
      }, 2500));
    }, 500), n && (n.onmessage = (y) => {
      const w = y.data;
      !w || w.id !== t || !Dr(w.build) || (w.type === "setup-created" ? u(() => i(Sc(w.result))) : w.type === "setup-error" && u(() => o(new A(w.code, w.message, !!w.retryable))));
    }), window.addEventListener("visibilitychange", p), window.addEventListener("focus", p), window.addEventListener("storage", p), window.addEventListener("message", h), window.addEventListener("pagehide", d, { once: !0 }), r = window.open(D6(t, e), "avibe-vault-setup", "popup,width=440,height=620"), !r) {
      u(() => o(new A("setup_popup_blocked", "setup window was blocked", !0)));
      return;
    }
    r.focus();
  });
}
function Ar(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function Ci(e) {
  if (e?.aborted) throw Ar(e);
}
function K6() {
  const e = window.navigator;
  return /iP(?:hone|ad|od)/.test(e.userAgent) || e.platform === "MacIntel" && e.maxTouchPoints > 1;
}
function Hp(e) {
  return K6() && Iy(e);
}
async function Zm(e, t, n, r, i = Ne()) {
  const o = g2();
  let s, a;
  try {
    Ci(r), s = (await Aa([{ credentialId: n.credentialId, prfSalt: o }], t, r)).prfOutput, Ci(r), a = y2();
    const l = await v2(a, [{ kind: "passkey", prfOutput: s, prfSalt: o, credentialId: n.credentialId }]);
    Ci(r);
    let d = k2(l, {
      rpId: t,
      vaultUserHandle: e.vaultUserHandle
    });
    e.rootMetadata && (d = S2(d, await A2(a, e.rootMetadata, d)), Ci(r));
    const u = xy({
      vmk: a,
      wrapMeta: d,
      freshSetup: !e.existingProtectedVault,
      scopeId: sk(e.vaultUserHandle),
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
function F6(e, t, n) {
  return jt((r) => {
    const i = oo(
      "setup.title",
      "setup.subtitle",
      "setup.iframeBody"
    ), o = ut("setup.createPasskey"), s = qs("setup.ready");
    return te(i.card, o), te(i.card, s), new Promise((a, c) => {
      let l = !1, d = "create", u = null, f = e.registrationSurface === "top-level";
      const p = (B) => {
        l || (l = !0, r.removeEventListener("abort", w), Sa(), B());
      }, h = (B) => {
        p(() => c(B));
      }, y = (B) => {
        l || (d = "create", u = null, J(o, "setup.createPasskey"), o.disabled = !1, J(s, B));
      }, w = () => {
        h(Ar(r));
      }, m = (B) => {
        if (B instanceof A && B.code === "setup_popup_blocked") {
          y("setup.popupBlocked");
          return;
        }
        h(B);
      }, g = () => {
        f = !0, o.disabled = !0, J(s, "setup.popupPrompt");
        let B;
        try {
          B = Gm(e);
        } catch (C) {
          m(C);
          return;
        }
        B.then(
          (C) => {
            l || (u = C, d = "finish", J(o, "setup.finish"), o.disabled = !1, J(s, "setup.createdFinish"));
          },
          (C) => {
            m(C);
          }
        );
      }, b = (B) => {
        o.disabled = !0, J(s, "setup.passkeyPrompt"), Zm(e, t, B, r, n).then(
          (C) => p(() => a(C)),
          (C) => h(C)
        );
      }, O = () => {
        o.disabled = !0, J(s, "setup.passkeyPrompt");
        let B;
        try {
          B = pd({
            rpId: t,
            vaultUserHandle: e.vaultUserHandle,
            displayName: e.displayName,
            authzCreationOptions: e.authzCreationOptions
          });
        } catch (C) {
          if (Hp(C)) {
            g();
            return;
          }
          h(C);
          return;
        }
        B.then(
          (C) => b(C),
          (C) => {
            if (Hp(C)) {
              g();
              return;
            }
            h(C);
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
            b(u);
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
async function j6(e) {
  const t = Fm(e);
  try {
    const n = qt(), r = t.policy ?? Ne(), i = window.self !== window.top ? await F6(t, n, r) : await Zm(t, n, await Gm(t), void 0, r), o = t.policy ? cd(r) : Ne();
    return { ...i, policy: o };
  } catch (n) {
    throw et(n, "setup_failed");
  }
}
async function V6(e) {
  const t = x6(e);
  try {
    const n = qt(), r = t.policy ?? Ne(), i = await jt(async (s) => {
      let a;
      if (await Fn(
        {
          title: "unlock.sessionTitle",
          subtitle: Oe("unlock.sessionSubtitle", {
            minutes: r.windowSeconds / 60
          }),
          body: "unlock.sessionBody",
          confirmLabel: "common.continue"
        },
        s,
        void 0,
        async () => {
          a = await Ny({ wrapMeta: t.wrapMeta, currentRpId: n, abortSignal: s, policy: r });
        }
      ), !a) throw new Error("vault unlock did not complete");
      return a;
    }), o = t.policy ? cd(r) : Ne();
    return { ...i, policy: o };
  } catch (n) {
    throw et(n, "unlock_failed");
  }
}
async function q6(e) {
  const t = eE(e);
  t.wrapMeta && ud(t.wrapMeta);
  try {
    if (t.kind === "static" && !Ne().parentValueSealAllowed)
      throw new A("parent_value_seal_disabled", "parent-value sealing is disabled by policy");
    return await H6(t.wrapMeta, async (n, r) => ({ ...t.kind === "static" ? await s5({ name: t.name, value: t.value, vmk: n, wrapMeta: r }) : await a5({ name: t.name, curve: t.curve, vmk: n, wrapMeta: r }), establishingVmk: Vc() }));
  } catch (n) {
    throw et(n, "seal_failed");
  }
}
async function W6(e, t) {
  try {
    const n = Hm(e), r = t.takeAuthorizationWindow();
    if (!r) throw new A("invalid_payload", "sealHdWallet requires a parent-opened authorization window");
    const i = xa(n.wrapMeta, { surviveAutoLock: !0 });
    let o = !1;
    const s = { ...n, kind: "protected-hd-wallet", deadlineAt: Date.now() + Lm };
    try {
      const a = await jt(async (c) => {
        const l = eo([c, i.signal]);
        try {
          i.assertCurrent();
          const d = await li(s, l.signal, r);
          i.assertCurrent();
          const u = ra(d, s);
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
    throw et(n, "seal_hd_failed");
  }
}
async function G6(e, t) {
  const n = L5(e);
  let r, i = !1;
  try {
    const o = n.items.map((u) => {
      const f = Zn(u.material.envelope);
      if (!jd(f.recordMetadata)) throw new Error("only static protected records can be revealed as plaintext");
      return bd({ context: u.context, expectedPurpose: "reveal", secret: { name: u.material.name, kind: "static" } }), { item: u, ...f };
    }), s = o[0].vmkWrapMeta;
    if (o.some((u) => u.vmkWrapMeta !== s)) throw new A("invalid_payload", "reveal items must share one VMK context");
    const a = n.items.map((u) => u.context), c = (u) => {
      const { secrets: f, ...p } = u.display;
      return ye(p);
    };
    if (a.some((u) => c(u) !== c(a[0])))
      throw new A("invalid_payload", "reveal items must share one request display");
    const l = { ...a[0].display, secrets: a.flatMap((u) => u.display.secrets) }, d = (u) => {
      for (const f of n.items)
        Gs({ context: f.context, rootMetadata: u, expectedPurpose: "reveal" }), $m(f);
    };
    return await Wm({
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
        subtitle: be(n.secret),
        body: n.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: to(l),
        label: "common.continue"
      },
      buildPrompt: async (u, f) => (d(await Cs(f, u)), si(a), {
        title: n.items.length > 1 ? "reveal.showSecretTitle" : "reveal.showConfirmTitle",
        subtitle: be(n.secret),
        body: n.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: to(l),
        challenge: await Op(a.map((p) => _a(p)).join(`
`)),
        label: "common.continue"
      }),
      operation: async (u, f, p) => {
        const h = await Cs(f, u);
        p.assertCurrent(), d(h), si(a);
        const y = [];
        try {
          for (const O of o)
            y.push(await wi(O.sealed, u, ba(O.item.material.name, O.recordMetadata))), p.assertCurrent();
          d(h), await Wi(a), p.assertCurrent(), d(h);
          const w = r;
          r = void 0;
          const m = Ne().strictApprovals, g = [];
          for (const [O, B] of o.entries()) {
            const C = B.item.field ?? n.defaultFieldLabel;
            g.push({
              ...C !== void 0 ? { label: C } : {},
              value: new TextDecoder().decode(y[O]),
              ...B.item.fieldType !== void 0 ? { fieldType: B.item.fieldType } : {},
              ...m ? { copyChallenge: await Op(`reveal-copy:${B.item.context.requestId}:${B.item.material.name}`) } : {}
            });
          }
          const b = ht().expiresAt;
          await $6({ kind: "protected-display", name: n.secret, rows: g, wrapMeta: f, ...b !== void 0 ? { notAfter: b } : {} }, w, p.signal, () => {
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
    throw et(o, "reveal_failed");
  } finally {
    r?.dismiss();
  }
}
async function Z6(e, t) {
  try {
    const n = Y3(e), { request: r, unpacked: { vmkWrapMeta: i } } = n, o = (s) => {
      const a = r.context.display.sessionLabel;
      if (!s.review && s.display === void 0) throw new A("invalid_payload", "signing request has no reviewable content");
      return {
        title: "sign.title",
        subtitle: be(r.material.name),
        ...s.review ? { review: s.review, ...a ? { reviewSession: a } : {} } : { body: be(s.display ?? "") },
        details: to(r.context.display, void 0, "sign"),
        label: "sign.confirm"
      };
    };
    if (n.hd || Xn(r.signingContext)) {
      const s = !Ne().strictApprovals;
      let a, c;
      try {
        if (ht().state !== "unlocked") {
          const l = xa(i);
          try {
            await qd({
              title: n.hd ? "hd.unlockTitle" : "unlock.sessionTitle",
              subtitle: be(r.material.name),
              body: s ? n.hd ? "hd.unlockBody" : "sign.unlockBody" : n.hd ? "hd.unlockBodyStrict" : "unlock.sessionBody",
              label: "common.continue",
              wrapMeta: i,
              policy: Ne(),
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
        return a?.assertCurrent(), await ka(async (l, d, u) => {
          const f = await ap(n, l, d);
          u.assertCurrent();
          const p = s && a !== void 0 && c !== void 0, h = c;
          return c = void 0, await Ra({
            ...o(f),
            wrapMeta: d,
            ...p && h ? { passkey: "none", keptWindow: h } : { passkey: "uv", challenge: new Uint8Array(n.challenge), authorizationWindow: t.takeAuthorizationWindow },
            abortSignal: u.signal,
            parentSurface: t.latestSurface
          }), p && a.assertCurrent(), u.assertCurrent(), cp(n, l, d, u.assertCurrent);
        }, { renewOnSuccess: !1, expectedWrapMeta: i, beforeSuccess: () => Wi([r.context]) });
      } catch (l) {
        throw a?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), l;
      } finally {
        c?.dismiss(), a?.release();
      }
    }
    return await Wm({
      tier: "R3",
      wrapMeta: i,
      parentSurface: t.latestSurface,
      authorizationWindow: t.takeAuthorizationWindow,
      lockedPrompt: o(n.verified),
      // Shown only after the daemon signature, expiry and replay state are
      // verified with the vault key, from content re-derived at that moment.
      buildPrompt: async (s, a) => ({
        ...o(await ap(n, s, a)),
        challenge: new Uint8Array(n.challenge)
      }),
      operation: (s, a) => cp(n, s, a),
      beforeSuccess: () => Wi([r.context])
    });
  } catch (n) {
    throw et(n, "sign_failed");
  }
}
async function Y6(e, t) {
  const n = k6(e);
  try {
    const i = Zn(n.items[0].material.envelope).vmkWrapMeta;
    for (const f of n.items) {
      const p = Zn(f.material.envelope);
      if (p.vmkWrapMeta !== i) throw new A("invalid_payload", "approveRelease items must share one VMK context");
      if (!jd(p.recordMetadata)) throw new A("invalid_payload", "approveRelease only supports static protected records");
    }
    const o = _m(n.items), s = ht(i).state, a = Ne(), c = Sm({ tier: "R2", vaultState: s, policy: a });
    let l = !1;
    const d = async () => {
      await qd({
        title: "release.title",
        subtitle: Oe("release.subtitle", { count: n.items.length }),
        details: to(o.display, o.recipient),
        label: "release.confirm",
        wrapMeta: i,
        policy: a,
        parentSurface: t.latestSurface,
        authorizationWindow: t.takeAuthorizationWindow
      }), l = !0;
    }, u = async (f, p = !1) => {
      let h = !1, y;
      try {
        const w = await ka(
          async (m, g, b) => {
            const O = await l5({
              items: n.items,
              vmk: m,
              wrapMeta: g,
              consumeReplayIds: !1,
              onApprovalAccepted: (B) => {
                y = B;
              },
              confirm: (B) => !c.confirm || p ? Promise.resolve() : Ra({
                title: "release.title",
                subtitle: Oe("release.subtitle", { count: n.items.length }),
                details: to(B.display, B.recipient),
                challenge: B.challenge,
                label: "release.confirm",
                wrapMeta: g,
                passkey: f,
                abortSignal: b.signal,
                parentSurface: t.latestSurface,
                authorizationWindow: t.takeAuthorizationWindow
              })
            });
            return b.assertCurrent(), O;
          },
          {
            renewOnSuccess: c.renewOnSuccess,
            beforeSuccess: () => Wi(n.items.map((m) => m.context), y)
          }
        );
        return h = !0, w;
      } catch (w) {
        throw l && !h && ht().state === "unlocked" && wt({ broadcast: !0, reason: "manual-lock" }), w;
      }
    };
    try {
      return c.passkey === "unlock" ? (await d(), await u("none", !0)) : await u(c.passkey === "uv" ? "uv" : "none");
    } catch (f) {
      if (c.passkey !== "unlock" && qm(f, i))
        return await d(), await u("none", !0);
      throw f;
    }
  } catch (r) {
    throw et(r, "approve_release_failed");
  }
}
async function X6(e, t) {
  let n;
  if (await jt(async (r) => {
    qn(e);
    const i = { kind: "signing-policy-downgrade", context: e }, o = async (c) => {
      qn(e);
      const l = await li(i, r, c);
      if (l.kind !== "assertion") throw new A("authorization_result_invalid", "policy assertion is missing");
      n = al(l.assertion, e);
    }, s = t.takeAuthorizationWindow();
    if (s) {
      await o(s);
      return;
    }
    qn(e);
    const a = By(e);
    await Fn(
      a,
      r,
      (c) => ta({
        uiShowPending: Vs,
        parentSurface: () => t.latestSurface(),
        visibilityTarget: c,
        requireParentSurface: !0
      }),
      () => o()
    );
  }), !n) throw new A("authorization_result_invalid", "policy assertion is missing");
  return al(n, e);
}
async function J6(e, t) {
  try {
    const n = y5(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await X6(n, t);
    return { challengeId: n.challengeId, assertion: r };
  } catch (n) {
    throw et(n, "policy_authorization_failed");
  }
}
async function Q6(e, t) {
  let n;
  if (await jt(async (r) => {
    zt(e);
    const i = { kind: "standard-reveal", context: e }, o = async (c) => {
      zt(e);
      const l = await li(i, r, c);
      if (l.kind !== "assertion") throw new A("authorization_result_invalid", "standard reveal assertion is missing");
      n = cl(l.assertion, e);
    }, s = t.takeAuthorizationWindow();
    if (s) {
      await o(s);
      return;
    }
    zt(e);
    const a = Ry(e);
    await Fn(
      a,
      r,
      (c) => ta({
        uiShowPending: Vs,
        parentSurface: () => t.latestSurface(),
        visibilityTarget: c,
        requireParentSurface: !0
      }),
      () => o()
    );
  }), !n) throw new A("authorization_result_invalid", "standard reveal assertion is missing");
  return cl(n, e);
}
async function eI(e, t) {
  try {
    const n = S5(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await Q6(n, t);
    return { challengeId: n.challengeId, assertion: r };
  } catch (n) {
    throw et(n, "standard_reveal_authorization_failed");
  }
}
async function tI(e) {
  const t = E6(e);
  try {
    const n = await Sk(t.webauthn);
    return { challengeId: t.challengeId, assertion: n };
  } catch (n) {
    throw et(n, "delete_authz_failed");
  }
}
function nI() {
  const e = fl();
  if (e.get("mode") !== "setup") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && Oa({ locale: t, theme: n });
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
    f = U6(u);
  } catch {
    l.disabled = !0, J(d, "setup.requestInvalid");
    return;
  }
  const p = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${Dm}${r}`), h = (y) => {
    const w = et(y, "setup_create_failed"), m = {
      type: "setup-error",
      build: he,
      id: r,
      code: w.code,
      message: w.message,
      retryable: w.retryable
    };
    M6(r, w), p?.postMessage(m);
    try {
      window.opener?.postMessage(m, window.location.origin);
    } catch {
    }
    l.disabled = !1, J(d, be(w.message));
  };
  l.addEventListener("click", () => {
    l.disabled = !0, J(d, "setup.passkeyPrompt");
    let y;
    try {
      y = pd({
        rpId: qt(),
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
      z6(r, w), p?.postMessage(m);
      try {
        window.opener?.postMessage(m, window.location.origin);
      } catch {
      }
      J(d, "setup.created"), setTimeout(() => window.close(), 250);
    }).catch(h);
  });
}
function rI() {
  const e = fl();
  if (e.get("mode") !== "authorize") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && Oa({ locale: t, theme: n });
  const r = e.get("id"), o = document.getElementById("page")?.querySelector(".card"), s = o?.querySelector(".body");
  if (!r || !o || !s || (s.classList.add("waiting"), J(s, window.opener ? "authorize.waiting" : "authorize.waitingLong"), !window.opener)) return;
  const a = () => {
    const g = window.opener;
    if (!g) return [];
    const b = [g];
    try {
      for (let O = 0; O < g.frames.length; O += 1) b.push(g.frames[O]);
    } catch {
    }
    return b;
  };
  let c = null;
  const l = (g) => {
    try {
      c?.postMessage(g, window.location.origin);
    } catch {
    }
  };
  let d = !1, u = !1, f = null, p = null;
  const h = setTimeout(() => J(s, "authorize.waitingLong"), p6), y = () => {
    if (!d)
      for (const g of u ? c ? [c] : [] : a())
        try {
          g.postMessage({ type: "authorization-ready", build: he, id: r }, window.location.origin);
        } catch {
        }
  }, w = (g) => {
    if (d) return;
    d = !0, p && clearInterval(p), f && clearTimeout(f), clearTimeout(h), s.classList.remove("waiting"), document.body.classList.add("setup-mode");
    const b = new AbortController(), O = u;
    if (!(!O || ("kind" in g ? g.kind === "protected-display" : g.passkey === "none" && !g.keepOpen))) {
      l({ type: "authorization-error", build: he, id: r, code: "authorization_request_invalid", message: "authorization follow-up is not allowed", retryable: !1 }), setTimeout(() => window.close(), 250);
      return;
    }
    const C = !O && !("kind" in g) && g.keepOpen === !0;
    C || window.removeEventListener("message", m);
    const H = (k) => {
      const E = et(k, k instanceof Error && k.message === "operation-cancelled" ? "authorization_cancelled" : "authorization_failed");
      l({
        type: "authorization-error",
        build: he,
        id: r,
        code: E.code,
        message: E.message,
        retryable: E.retryable
      }), setTimeout(() => window.close(), 250);
    }, L = (k, E) => {
      k.then(
        () => {
          try {
            l({ type: "authorization-approved", build: he, id: r, result: E() }), C ? T() : setTimeout(() => window.close(), 250);
          } catch (x) {
            H(x);
          }
        },
        H
      );
    }, T = () => {
      u = !0, d = !1;
      const k = oo("authorize.continuingTitle", "kind" in g ? be("") : g.prompt.subtitle);
      k.body.classList.add("waiting"), J(k.body, "authorize.continuing"), f = setTimeout(() => {
        d = !0, p && clearInterval(p), window.removeEventListener("message", m), k.body.classList.remove("waiting"), J(k.body, "authorize.continueInAvibe"), setTimeout(() => window.close(), w6);
      }, h6), y(), p = setInterval(y, 500);
    };
    if ("kind" in g && g.kind === "protected-display") {
      const k = Math.min(Date.now() + ul, g.notAfter ?? Number.POSITIVE_INFINITY);
      if (k <= Date.now()) {
        H(new A("authorization_window_timeout", "the unlocked session already ended", !0));
        return;
      }
      const E = () => b.abort(new A("authorization_window_timeout", "secure window display expired", !0)), x = () => {
        Date.now() >= k && E();
      }, v = () => b.abort(new A("authorization_window_closed", "secure window was closed", !0)), _ = setTimeout(E, Math.max(0, k - Date.now()));
      window.addEventListener("pagehide", v, { once: !0 });
      for (const S of ["pageshow", "focus", "visibilitychange"]) window.addEventListener(S, x);
      const P = j5({
        name: g.name,
        abortSignal: b.signal,
        rows: g.rows.map((S) => {
          const I = S.copyChallenge;
          return {
            label: S.label,
            value: new TextEncoder().encode(S.value),
            ...S.fieldType !== void 0 ? { fieldType: S.fieldType } : {},
            ...I ? {
              prepareCopy: async ($) => {
                await Rp({ wrapMeta: g.wrapMeta, challenge: I, abortSignals: [$, b.signal] });
              }
            } : {}
          };
        })
      }).finally(() => {
        clearTimeout(_), window.removeEventListener("pagehide", v);
        for (const S of ["pageshow", "focus", "visibilitychange"]) window.removeEventListener(S, x);
      });
      L(P, () => ({ kind: "displayed" }));
      return;
    }
    if ("kind" in g) {
      if (g.kind === "protected-hd-wallet") {
        let x;
        const v = () => b.abort(new A("authorization_cancelled", "protected HD window closed", !0)), _ = setTimeout(() => b.abort(new A("authorization_window_timeout", "protected HD window expired", !0)), vr(g));
        window.addEventListener("pagehide", v, { once: !0 });
        const P = W5(g, b.signal, l6).then((S) => {
          x = S;
        }).catch((S) => {
          throw Ty(S) || S instanceof Error && ["operation-cancelled", "passkey-cancelled"].includes(S.message) ? new A("authorization_cancelled", "protected HD operation cancelled", !0) : S;
        }).finally(() => {
          clearTimeout(_), window.removeEventListener("pagehide", v);
        });
        L(P, () => {
          if (b.signal.aborted) throw Ar(b.signal);
          if (vr(g), !x) throw new A("authorization_result_invalid", "protected HD result is missing");
          return x;
        });
        return;
      }
      if (g.kind === "standard-reveal") {
        let x;
        try {
          x = zt(g.context);
        } catch (I) {
          H(I);
          return;
        }
        let v;
        const _ = Ry(g.context, { hideCancel: window.self === window.top }), P = () => b.abort(new A("authorization_window_closed", "authorization window closed", !0)), S = setTimeout(
          () => b.abort(new A("standard_reveal_context_expired", "reveal authorization has expired", !0)),
          x
        );
        window.addEventListener("pagehide", P, { once: !0 }), L(
          Fn(
            _,
            b.signal,
            (I) => ta({
              uiShowPending: Vs,
              visibilityTarget: I,
              requireParentSurface: !0
            }),
            async () => {
              zt(g.context), v = await I5(g.context, b.signal);
            }
          ).finally(() => {
            clearTimeout(S), window.removeEventListener("pagehide", P);
          }),
          () => {
            if (!v) throw new A("authorization_result_invalid", "standard reveal assertion is missing");
            return { kind: "assertion", assertion: v };
          }
        );
        return;
      }
      if (g.kind !== "signing-policy-downgrade") {
        H(new A("authorization_request_invalid", "authorization request kind is invalid"));
        return;
      }
      try {
        qn(g.context);
      } catch (x) {
        H(x);
        return;
      }
      let k;
      const E = By(g.context);
      L(
        Fn(
          E,
          b.signal,
          (x) => ta({
            uiShowPending: Vs,
            visibilityTarget: x,
            requireParentSurface: !0
          }),
          async () => {
            qn(g.context), k = await m5(g.context, b.signal);
          }
        ),
        () => {
          if (!k) throw new A("authorization_result_invalid", "policy assertion is missing");
          return { kind: "assertion", assertion: k };
        }
      );
      return;
    }
    let N = { kind: "confirmed" };
    const D = async () => {
      if (g.passkey === "none") return;
      if (g.passkey === "uv") {
        if (!g.prompt.challenge) throw new A("invalid_payload", "authorization challenge is missing");
        await Rp({
          wrapMeta: g.wrapMeta,
          challenge: g.prompt.challenge,
          abortSignals: [b.signal]
        });
        return;
      }
      const k = await Aa(ma(g.wrapMeta), qt(), b.signal);
      N = {
        kind: "unlock",
        prfOutput: ce(k.prfOutput),
        prfSalt: ce(k.prfSalt)
      }, k.prfOutput.fill(0);
    };
    L(Fn(Am(g.prompt), b.signal, void 0, D), () => N);
  }, m = (g) => {
    if (g.origin !== window.location.origin) return;
    const b = g.data;
    if (!b || b.id !== r || !Dr(b.build)) return;
    if (b.type === "authorization-dismiss") {
      u && !d && g.source === c && window.close();
      return;
    }
    if (b.type !== "authorization-request" || d) return;
    const O = u ? g.source === c ? c : void 0 : a().find((B) => B === g.source);
    if (O) {
      c = O;
      try {
        w(I6(b.request));
      } catch (B) {
        const C = et(B, "authorization_request_invalid");
        l({
          type: "authorization-error",
          build: he,
          id: r,
          code: C.code,
          message: C.message,
          retryable: C.retryable
        });
      }
    }
  };
  window.addEventListener("message", m), y(), p = setInterval(y, 500);
}
function iI() {
  if (window.self !== window.top || fl().has("mode")) return;
  const e = document.querySelector("#page .body");
  e && J(e, "sandbox.intro");
}
Ue.register("handshake", (e) => {
  const t = e ?? {}, n = typeof t.expectedBuildHash == "string" ? t.expectedBuildHash : null;
  if (typeof t.parentOrigin != "string" || typeof t.nonce != "string" || t.nonce.length < 16)
    throw new A("invalid_handshake", "handshake must include parentOrigin and nonce");
  if (n !== null && n !== he.buildHash)
    throw new A("build_hash_mismatch", "sandbox build hash does not match parent expectation");
  const r = g6(t.appearance);
  r && Oa(r);
  const i = $p ? Ne() : cd(t.policy === void 0 ? void 0 : ad(t.policy));
  return $p = !0, {
    accepted: !0,
    channel: rr,
    version: 2,
    sandboxOrigin: window.location.origin,
    build: he,
    policy: i
  };
});
Ue.register("set-appearance", (e) => (Oa(zm(e)), { accepted: !0 }));
Ue.register("status", (e) => {
  const t = v6(e);
  try {
    t.wrapMeta && ht(t.wrapMeta);
    const n = ht(), r = Ne();
    return {
      ...n,
      policy: r,
      session: {
        ...n.expiresAt !== void 0 ? { expiresAt: n.expiresAt } : {},
        strict: r.strictApprovals
      }
    };
  } catch (n) {
    throw et(n, "invalid_wrap_meta");
  }
});
Ue.register("setup", j6);
Ue.register("unlock", V6);
Ue.register("lock", () => ({ ...wt({ broadcast: !0, reason: "manual-lock" }), policy: Ne() }));
Ue.register("seal", q6);
Ue.register("sealHdWallet", W6);
Ue.register("reveal", G6);
Ue.register("sign", Z6);
Ue.register("approveRelease", Y6);
Ue.register("deleteAuthzAssertion", tI);
Ue.register("authorizeSigningPolicyDowngrade", J6);
Ue.register("authorizeStandardReveal", eI);
ik((e) => Ue.emit("vault.state", e));
jk((e) => Ue.emit(e));
await ob();
Ue.start();
window.addEventListener("pagehide", pk);
nI();
rI();
iI();
window.self !== window.top && document.body.classList.add("embedded");
const Ym = globalThis.crypto, oI = { webcrypto: Ym }, Xm = /* @__PURE__ */ Object.freeze(/* @__PURE__ */ Object.defineProperty({
  __proto__: null,
  default: oI,
  webcrypto: Ym
}, Symbol.toStringTag, { value: "Module" }));
