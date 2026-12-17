const Zr = "avibe.vault.crypto";
const Ee = {
  sandboxVersion: "0.1.0",
  // Resource hashes are the authority; this source-input identity additionally
  // binds ready/handshake and same-release top-level ceremony pairing.
  buildHash: "06c70f760680ffcbe4550f8ab477be52d97ab2faa8642664502edced26ccdc8b"
};
class g extends Error {
  code;
  retryable;
  constructor(t, n, r = !1) {
    super(n ?? t), this.code = t, this.retryable = r;
  }
}
function ep(e) {
  let t;
  try {
    t = new URL(e);
  } catch {
    return !1;
  }
  const n = t.hostname.toLowerCase();
  return n === "localhost" || n === "127.0.0.1" || n === "::1" || n === "[::1]" ? t.protocol === "http:" || t.protocol === "https:" : !!(t.protocol === "https:" && (n === "avibe.bot" || n.endsWith(".avibe.bot")));
}
function Vv(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return t.channel === Zr && t.version === 2 && typeof t.id == "string" && t.id.length > 0 && typeof t.op == "string";
}
const qv = /^[A-Za-z0-9_-]{16,128}$/;
function Wy(e) {
  return typeof e == "object" && e !== null;
}
function Wv(e) {
  return Wy(e) ? e.channel === Zr && e.version === 2 && e.kind === "event" && e.event === "confirm.surface" : !1;
}
class Gv {
  handlers = /* @__PURE__ */ new Map();
  pinnedParentOrigin = null;
  pinnedSource = null;
  handshakeNonce = null;
  activeSurfaceSlots = /* @__PURE__ */ new Map();
  register(t, n) {
    this.handlers.set(t, n);
  }
  getPinnedParentOrigin() {
    return this.pinnedParentOrigin;
  }
  emit(t, n) {
    !this.pinnedSource || this.pinnedParentOrigin === null || this.pinnedSource.postMessage(
      {
        channel: Zr,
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
      channel: Zr,
      version: 2,
      build: Ee,
      capabilities: {
        operations: Array.from(this.handlers.keys())
      }
    });
  }
  async onMessage(t) {
    if (window.parent === window || t.source !== window.parent || !ep(t.origin)) return;
    if (Wv(t.data)) {
      if (t.origin === this.pinnedParentOrigin && t.source === this.pinnedSource) {
        const c = t.data.surface ?? t.data.payload;
        c !== void 0 && this.recordParentSurfaceEvent(t.data, c);
      }
      return;
    }
    if (!Vv(t.data)) return;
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
    if (n.authorizationWindow !== void 0 && (typeof n.authorizationWindow != "string" || !qv.test(n.authorizationWindow))) {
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
        channel: Zr,
        version: 2,
        id: n.id,
        ok: !0,
        result: c
      });
    } catch (c) {
      const d = c instanceof g ? c.code : "internal_error", l = c instanceof g ? c.retryable : !1, u = c instanceof g ? c.message : void 0;
      this.reply(t.source, this.fail(n.id, d, u, l)), r && this.clearPin();
    } finally {
      this.activeSurfaceSlots.delete(n.id);
    }
  }
  validateInitialHandshake(t, n) {
    if (t.op !== "handshake" || !Wy(t.payload)) return null;
    const r = t.payload.parentOrigin, i = t.payload.nonce;
    return typeof r != "string" || r !== n || !ep(r) || typeof i != "string" || i.length < 16 || i.length > 256 ? null : i;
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
    return { channel: Zr, version: 2, id: t, ok: !1, error: { code: n, message: r, retryable: i } };
  }
  reply(t, n) {
    !t || this.pinnedParentOrigin === null || t.postMessage(n, this.pinnedParentOrigin);
  }
  postToParent(t, n) {
    t.postMessage(n, "*");
  }
}
function nu() {
  return new URLSearchParams((window.location.hash ?? "").slice(1));
}
function Gy(e, t, n, r = {}) {
  const i = new URL(window.location.href);
  return Ee.buildHash !== "dev" && (i.pathname = `/v/${Ee.buildHash}/index.html`), i.search = "", i.hash = new URLSearchParams({ mode: e, id: t, ...n, ...r }).toString(), i.toString();
}
function zi(e) {
  if (!e || typeof e != "object") return !1;
  const t = e;
  return t.buildHash === Ee.buildHash && t.sandboxVersion === Ee.sandboxVersion;
}
async function Zv() {
  if (Ee.buildHash === "dev") return;
  const e = new URL(window.location.href);
  if (e.pathname !== `/v/${Ee.buildHash}/index.html` || e.search)
    throw new Error("Sandbox release document URL mismatch");
  const t = document.querySelectorAll('link[rel="stylesheet"]');
  if (t.length !== 1 || !t[0].integrity.startsWith("sha256-") || !t[0].href.startsWith(`${e.origin}/v/${Ee.buildHash}/assets/`))
    throw new Error("Sandbox release stylesheet is not pinned");
  const n = t[0];
  n.sheet || await new Promise((r, i) => {
    const o = () => a(new Error("Sandbox release stylesheet failed integrity or loading")), s = () => n.sheet ? a() : o(), a = (d) => {
      clearTimeout(c), n.removeEventListener("load", s), n.removeEventListener("error", o), window.removeEventListener("load", s), window.removeEventListener("pagehide", o), d ? i(d) : r();
    }, c = setTimeout(o, 1e4);
    n.addEventListener("load", s, { once: !0 }), n.addEventListener("error", o, { once: !0 }), window.addEventListener("load", s, { once: !0 }), window.addEventListener("pagehide", o, { once: !0 }), (n.sheet || document.readyState === "complete") && s();
  });
}
class tn extends Error {
  constructor(t) {
    let n;
    t instanceof Error ? n = t.message : typeof t == "string" ? n = t : n = "", super(n), this.name = this.constructor.name;
  }
}
class cn extends tn {
}
class Ra extends tn {
}
class qs extends tn {
}
class Yv extends tn {
}
class Xv extends tn {
}
class Jv extends tn {
}
class Qv extends tn {
}
class ex extends tn {
}
class tx extends tn {
}
class nx extends tn {
}
class ru extends tn {
}
const rx = {}, Zy = ix(globalThis, rx);
function ix(e, t) {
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
async function ox() {
  if (Zy !== void 0 && globalThis.crypto !== void 0)
    return globalThis.crypto.subtle;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => Dv);
    return e.subtle;
  } catch (e) {
    throw new ru(e);
  }
}
class iu {
  constructor() {
    Object.defineProperty(this, "_api", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    });
  }
  async _setup() {
    this._api === void 0 && (this._api = await ox());
  }
}
const ir = {
  Base: 0,
  Psk: 1,
  Auth: 2,
  AuthPsk: 3
}, tp = {
  DhkemX25519HkdfSha256: 32
}, Yy = {
  HkdfSha256: 1
}, ou = {
  Aes128Gcm: 1,
  Aes256Gcm: 2,
  ExportOnly: 65535
}, ja = 8192, sx = 268435456, np = 32, ut = /* @__PURE__ */ new Uint8Array(0), dn = 0n, Ei = 1n, Ws = 2n, ax = /* @__PURE__ */ new Uint8Array([
  75,
  69,
  77,
  0,
  0
]), rp = /* @__PURE__ */ new Uint8Array([
  72,
  80,
  75,
  69,
  45,
  118,
  49
]);
function Ca(e) {
  return new Uint8Array(ve(e));
}
function ve(e) {
  return e instanceof ArrayBuffer ? e : ArrayBuffer.isView(e) ? new Uint8Array(e.buffer, e.byteOffset, e.byteLength).slice().buffer : new Uint8Array(e).slice().buffer;
}
class cx extends iu {
  constructor() {
    super(), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Yy.HkdfSha256
    }), Object.defineProperty(this, "hashSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "_suiteId", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: ut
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
    return r.set(rp, 0), r.set(this._suiteId, 7), r.set(t, 7 + this._suiteId.byteLength), r.set(n, 7 + this._suiteId.byteLength + t.byteLength), r;
  }
  buildLabeledInfo(t, n, r) {
    this._checkInit();
    const i = new Uint8Array(9 + this._suiteId.byteLength + t.byteLength + n.byteLength);
    return i.set(new Uint8Array([0, r]), 0), i.set(rp, 2), i.set(this._suiteId, 9), i.set(t, 9 + this._suiteId.byteLength), i.set(n, 9 + this._suiteId.byteLength + t.byteLength), i;
  }
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : ve(t);
    if (r.byteLength !== this.hashSize)
      throw new cn("The salt length must be the same as the hashSize");
    const i = ve(n), o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
  async expand(t, n, r) {
    await this._setup();
    const i = ve(t), o = await this._api.importKey("raw", i, this.algHash, !1, [
      "sign"
    ]), s = new ArrayBuffer(r), a = new Uint8Array(s);
    let c = ut;
    const d = Ca(n), l = new Uint8Array(1);
    if (r > 255 * this.hashSize)
      throw new Error("Entropy limit reached");
    const u = new Uint8Array(this.hashSize + d.length + 1);
    for (let f = 1, p = 0; p < a.length; f++)
      l[0] = f, u.set(c, 0), u.set(d, c.length), u.set(l, c.length + d.length), c = new Uint8Array(await this._api.sign("HMAC", o, u.slice(0, c.length + d.length + 1))), a.length - p >= c.length ? (a.set(c, p), p += c.length) : (a.set(c.slice(0, a.length - p), p), p += a.length - p);
    return s;
  }
  async extractAndExpand(t, n, r, i) {
    await this._setup();
    const o = ve(n), s = await this._api.importKey("raw", o, "HKDF", !1, ["deriveBits"]);
    return await this._api.deriveBits({
      name: "HKDF",
      hash: this.algHash.hash,
      salt: ve(t),
      info: ve(r)
    }, s, i * 8);
  }
  async labeledExtract(t, n, r) {
    return await this.extract(t, this.buildLabeledIkm(n, r));
  }
  async labeledExpand(t, n, r, i) {
    return await this.expand(t, this.buildLabeledInfo(n, r, i), i);
  }
  _checkInit() {
    if (this._suiteId === ut)
      throw new Error("Not initialized. Call init()");
  }
}
class Xy extends cx {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Yy.HkdfSha256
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
const $o = (e) => typeof e == "object" && e !== null && typeof e.privateKey == "object" && typeof e.publicKey == "object";
function Yo(e, t) {
  if (t <= 0)
    throw new Error("i2Osp: too small size");
  if (e >= 256 ** t)
    throw new Error("i2Osp: too large integer");
  const n = new Uint8Array(t);
  for (let r = 0; r < t && e; r++)
    n[t - (r + 1)] = e % 256, e = Math.floor(e / 256);
  return n;
}
function Gs(e, t) {
  const n = new Uint8Array(e.length + t.length);
  return n.set(e, 0), n.set(t, e.length), n;
}
function ip(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = atob(t), r = new Uint8Array(n.length);
  for (let i = 0; i < n.length; i++)
    r[i] = n.charCodeAt(i);
  return r;
}
async function dx() {
  if (typeof Zy < "u" && globalThis.crypto !== void 0)
    return globalThis.crypto;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => Dv);
    return e;
  } catch {
    throw new Error("failed to load Crypto");
  }
}
function lx(e, t) {
  if (e.byteLength !== t.byteLength)
    throw new Error("xor: different length inputs");
  const n = new Uint8Array(e.byteLength);
  for (let r = 0; r < e.byteLength; r++)
    n[r] = e[r] ^ t[r];
  return n;
}
const ux = /* @__PURE__ */ new Uint8Array([
  101,
  97,
  101,
  95,
  112,
  114,
  107
]), fx = /* @__PURE__ */ new Uint8Array([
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
function px(e, t, n) {
  const r = new Uint8Array(e.length + t.length + n.length);
  return r.set(e, 0), r.set(t, e.length), r.set(n, e.length + t.length), r;
}
class hx {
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
    const i = new Uint8Array(ax);
    i.set(Yo(this.id, 2), 3), this._kdf.init(i);
  }
  async serializePublicKey(t) {
    return await this._prim.serializePublicKey(t);
  }
  async deserializePublicKey(t) {
    return await this._prim.deserializePublicKey(ve(t));
  }
  async serializePrivateKey(t) {
    return await this._prim.serializePrivateKey(t);
  }
  async deserializePrivateKey(t) {
    return await this._prim.deserializePrivateKey(ve(t));
  }
  async importKey(t, n, r = !0) {
    return await this._prim.importKey(t, n, r);
  }
  async generateKeyPair() {
    return await this._prim.generateKeyPair();
  }
  async deriveKeyPair(t) {
    const n = ve(t);
    if (n.byteLength > ja)
      throw new cn("Too long ikm");
    return await this._prim.deriveKeyPair(n);
  }
  async encap(t) {
    let n;
    t.ekm === void 0 ? n = await this.generateKeyPair() : $o(t.ekm) ? n = t.ekm : n = await this.deriveKeyPair(t.ekm);
    const r = await this._prim.serializePublicKey(n.publicKey), i = await this._prim.serializePublicKey(t.recipientPublicKey);
    try {
      let o;
      if (t.senderKey === void 0)
        o = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey));
      else {
        const c = $o(t.senderKey) ? t.senderKey.privateKey : t.senderKey, d = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey)), l = new Uint8Array(await this._prim.dh(c, t.recipientPublicKey));
        o = Gs(d, l);
      }
      let s;
      if (t.senderKey === void 0)
        s = Gs(new Uint8Array(r), new Uint8Array(i));
      else {
        const c = $o(t.senderKey) ? t.senderKey.publicKey : await this._prim.derivePublicKey(t.senderKey), d = await this._prim.serializePublicKey(c);
        s = px(new Uint8Array(r), new Uint8Array(i), new Uint8Array(d));
      }
      const a = await this._generateSharedSecret(o, s);
      return {
        enc: r,
        sharedSecret: a
      };
    } catch (o) {
      throw new Yv(o);
    }
  }
  async decap(t) {
    const n = ve(t.enc), r = await this._prim.deserializePublicKey(n), i = $o(t.recipientKey) ? t.recipientKey.privateKey : t.recipientKey, o = $o(t.recipientKey) ? t.recipientKey.publicKey : await this._prim.derivePublicKey(t.recipientKey), s = await this._prim.serializePublicKey(o);
    try {
      let a;
      if (t.senderPublicKey === void 0)
        a = new Uint8Array(await this._prim.dh(i, r));
      else {
        const d = new Uint8Array(await this._prim.dh(i, r)), l = new Uint8Array(await this._prim.dh(i, t.senderPublicKey));
        a = Gs(d, l);
      }
      let c;
      if (t.senderPublicKey === void 0)
        c = Gs(new Uint8Array(n), new Uint8Array(s));
      else {
        const d = await this._prim.serializePublicKey(t.senderPublicKey);
        c = new Uint8Array(n.byteLength + s.byteLength + d.byteLength), c.set(new Uint8Array(n), 0), c.set(new Uint8Array(s), n.byteLength), c.set(new Uint8Array(d), n.byteLength + s.byteLength);
      }
      return await this._generateSharedSecret(a, c);
    } catch (a) {
      throw new Xv(a);
    }
  }
  async _generateSharedSecret(t, n) {
    const r = this._kdf.buildLabeledIkm(ux, t), i = this._kdf.buildLabeledInfo(fx, n, this.secretSize);
    return await this._kdf.extractAndExpand(ut, r, i, this.secretSize);
  }
}
const Zs = ["deriveBits"], yx = /* @__PURE__ */ new Uint8Array([
  100,
  107,
  112,
  95,
  112,
  114,
  107
]), wx = /* @__PURE__ */ new Uint8Array([115, 107]);
class _i {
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
class gx {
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
      return Promise.reject(new Ra(n));
    }
  }
  async deserializePublicKey(t) {
    try {
      return await this._importRawKey(ve(t), !0);
    } catch (n) {
      throw new qs(n);
    }
  }
  serializePrivateKey(t) {
    try {
      return Promise.resolve(t.key.buffer);
    } catch (n) {
      return Promise.reject(new Ra(n));
    }
  }
  async deserializePrivateKey(t) {
    try {
      return await this._importRawKey(ve(t), !1);
    } catch (n) {
      throw new qs(n);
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
      throw new qs(i);
    }
  }
  async generateKeyPair() {
    try {
      const t = await this._curve.utils.randomSecretKey(), n = new _i(this._algName, t, "private", Zs);
      return { publicKey: await this.derivePublicKey(n), privateKey: n };
    } catch (t) {
      throw new ru(t);
    }
  }
  async deriveKeyPair(t) {
    try {
      const n = ve(t), r = await this._hkdf.labeledExtract(ut.buffer, yx, new Uint8Array(n)), i = await this._hkdf.labeledExpand(r, wx, ut, this._nSk), o = new _i(this._algName, new Uint8Array(i), "private", Zs);
      return {
        privateKey: o,
        publicKey: await this.derivePublicKey(o)
      };
    } catch (n) {
      throw new nx(n);
    }
  }
  derivePublicKey(t) {
    try {
      const n = this._curve.getPublicKey(t.key);
      return Promise.resolve(new _i(this._algName, n, "public"));
    } catch (n) {
      return Promise.reject(new qs(n));
    }
  }
  dh(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t.key, n.key).buffer);
    } catch (r) {
      return Promise.reject(new Ra(r));
    }
  }
  _importRawKey(t, n) {
    return new Promise((r, i) => {
      n && t.byteLength !== this._nPk && i(new Error("Invalid length of the key")), !n && t.byteLength !== this._nSk && i(new Error("Invalid length of the key")), r(new _i(this._algName, new Uint8Array(t), n ? "public" : "private", n ? [] : Zs));
    });
  }
  _importJWK(t, n) {
    return new Promise((r, i) => {
      t.kty !== "OKP" && i(new Error(`Invalid kty: ${t.kty}`)), t.crv !== this._algName && i(new Error(`Invalid crv: ${t.crv}`)), n ? (typeof t.d < "u" && i(new Error("Invalid key: `d` should not be set")), typeof t.x != "string" && i(new Error("Invalid key: `x` not found")), r(new _i(this._algName, ip(t.x), "public"))) : (typeof t.d != "string" && i(new Error("Invalid key: `d` not found")), r(new _i(this._algName, ip(t.d), "private", Zs)));
    });
  }
}
const mx = ["encrypt", "decrypt"];
function bx(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function as(e, t = "") {
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new Error(`${n}expected integer >0, got ${e}`);
  }
}
function Fn(e, t, n = "") {
  const r = bx(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(s + "expected Uint8Array" + a + ", got " + c);
  }
  return e;
}
function Va(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function vx(e, t) {
  Fn(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new Error('"digestInto() output" expected to be of length >=' + n);
}
function xx(e) {
  if (typeof e == "bigint") {
    if (!$a(e))
      throw new Error("positive bigint expected, got " + e);
  } else
    as(e);
  return e;
}
function qa(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
const kx = /* @__PURE__ */ new Uint32Array([287454020]), Sx = /* @__PURE__ */ new Uint8Array(kx.buffer);
Sx[0];
function gd(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function nn(e, t) {
  return e << 32 - t | e >>> t;
}
const Jy = /* @ts-ignore: to use toHex */ typeof Uint8Array.from([]).toHex == "function" && // @ts-ignore: to use fromHex
typeof Uint8Array.fromHex == "function", Ax = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0")), Ex = [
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
function _x(e) {
  if (Fn(e), Jy)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += Ax[e[n]];
  return t;
}
const In = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function cl(e) {
  if (e >= In._0 && e <= In._9)
    return e - In._0;
  if (e >= In.A && e <= In.F)
    return e - (In.A - 10);
  if (e >= In.a && e <= In.f)
    return e - (In.a - 10);
}
function Ix(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (Jy)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const s = cl(e.charCodeAt(o)), a = cl(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function Tx(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  let t = dn;
  for (let n = 0; n < e.length; n++) {
    const r = cl(e.charCodeAt(n));
    if (r === void 0)
      throw new Error('hex string expected, got non-hex character "' + e[n] + '" at index ' + n);
    t = t << 4n | Ex[r];
  }
  return t;
}
function Px(e) {
  as(e, "numberToBigint");
  let t = e, n = dn, r = 1n;
  for (; t > 0; )
    t % 2 === 1 && (n += r), t = Math.floor(t / 2), r <<= 1n;
  return n;
}
function op(e) {
  return Tx(_x(dl(Fn(e)).reverse()));
}
function Ox(e, t) {
  as(t), e = xx(e);
  const n = Ix(e.toString(16).padStart(t * 2, "0"));
  if (n.length !== t)
    throw new Error("number too large");
  return n;
}
function Bx(e, t) {
  return Ox(e, t).reverse();
}
function dl(e) {
  return Uint8Array.from(e);
}
function $a(e) {
  return typeof e == "bigint" && dn <= e;
}
function Rx(e, t, n) {
  return $a(e) && $a(t) && $a(n) && t <= e && e < n;
}
function sp(e, t, n, r) {
  if (!Rx(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function Cx(e, t = {}, n = {}) {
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
async function $x(e = 32) {
  const t = await dx(), n = new Uint8Array(e);
  return t.getRandomValues(n), n;
}
function Ux(e) {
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
function Hx(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash must wrapped by utils.createHasher");
  as(e.outputLen), as(e.blockLen);
}
function Lx(e, t = {}) {
  const n = (o, s) => e(s).update(o).digest(), r = e(void 0), i = Object.assign(n, {
    outputLen: r.outputLen,
    blockLen: r.blockLen,
    create: (o) => e(o),
    ...t
  });
  return Object.freeze(i);
}
let Qy = class {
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
    }), Hx(t), Fn(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), qa(i);
  }
  update(t) {
    return Va(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    Va(this), Fn(t, this.outputLen, "output"), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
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
const ew = (e, t, n) => new Qy(e, t).update(n).digest();
ew.create = (e, t) => new Qy(e, t);
function Nx(e, t, n) {
  return e & t ^ ~e & n;
}
function zx(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Mx = class {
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
    }), this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = gd(this.buffer);
  }
  update(t) {
    Va(this), Fn(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = gd(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Va(this), vx(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, qa(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    r.setBigUint64(i - 8, Px(this.length * 8), o), this.process(r, 0);
    const a = gd(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen must be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      a.setUint32(4 * u, l[u], o);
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
const or = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), Dx = /* @__PURE__ */ Uint32Array.from([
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
]), sr = /* @__PURE__ */ new Uint32Array(64);
let Kx = class extends Mx {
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
      sr[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = sr[u - 15], p = sr[u - 2], h = nn(f, 7) ^ nn(f, 18) ^ f >>> 3, w = nn(p, 17) ^ nn(p, 19) ^ p >>> 10;
      sr[u] = w + sr[u - 7] + h + sr[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = nn(a, 6) ^ nn(a, 11) ^ nn(a, 25), p = l + f + Nx(a, c, d) + Dx[u] + sr[u] | 0, w = (nn(r, 2) ^ nn(r, 13) ^ nn(r, 22)) + zx(r, i, o) | 0;
      l = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, s, a, c, d, l);
  }
  roundClean() {
    qa(sr);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), qa(this.buffer);
  }
}, Fx = class extends Kx {
  constructor() {
    super(32), Object.defineProperty(this, "A", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: or[0] | 0
    }), Object.defineProperty(this, "B", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: or[1] | 0
    }), Object.defineProperty(this, "C", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: or[2] | 0
    }), Object.defineProperty(this, "D", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: or[3] | 0
    }), Object.defineProperty(this, "E", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: or[4] | 0
    }), Object.defineProperty(this, "F", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: or[5] | 0
    }), Object.defineProperty(this, "G", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: or[6] | 0
    }), Object.defineProperty(this, "H", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: or[7] | 0
    });
  }
};
const jx = /* @__PURE__ */ Lx(
  () => new Fx(),
  /* @__PURE__ */ Ux(1)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function tw(e, t) {
  const n = e % t;
  return n >= dn ? n : t + n;
}
function Dt(e, t, n) {
  let r = e;
  for (; t-- > dn; )
    r *= r, r %= n;
  return r;
}
function Vx(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function qx(e) {
  return Cx(e, {
    adjustScalarBytes: "function",
    powPminus2: "function"
  }), Object.freeze({ ...e });
}
function Wx(e) {
  const t = qx(e), { P: n, type: r, adjustScalarBytes: i, powPminus2: o, randomBytes: s } = t, a = r === "x25519";
  if (!a && r !== "x448")
    throw new Error("invalid type");
  const c = s || $x, d = a ? 255n : 448n, l = a ? 32 : 56, u = a ? 9n : 5n, f = a ? 121665n : 39081n, p = a ? Ws ** 254n : Ws ** 447n, h = a ? 8n * Ws ** 251n - Ei : 4n * Ws ** 445n - Ei, w = p + h + Ei, y = (k) => tw(k, n), m = b(u);
  function b(k) {
    return Bx(y(k), l);
  }
  function x(k) {
    const v = dl(Fn(k, l, "uCoordinate"));
    return a && (v[31] &= 127), y(op(v));
  }
  function S(k) {
    return op(i(dl(Fn(k, l, "scalar"))));
  }
  function E(k, v) {
    const A = N(x(v), S(k));
    if (A === dn)
      throw new Error("invalid private or public key received");
    return b(A);
  }
  function $(k) {
    return E(k, m);
  }
  const H = $, U = E;
  function R(k, v, A) {
    const O = y(k * (v - A));
    return v = y(v - O), A = y(A + O), { x_2: v, x_3: A };
  }
  function N(k, v) {
    sp("u", k, dn, n), sp("scalar", v, p, w);
    const A = v, O = k;
    let _ = Ei, P = dn, B = k, C = Ei, L = dn;
    for (let z = d - 1n; z >= dn; z--) {
      const F = A >> z & Ei;
      L ^= F, { x_2: _, x_3: B } = R(L, _, B), { x_2: P, x_3: C } = R(L, P, C), L = F;
      const j = _ + P, W = y(j * j), D = _ - P, G = y(D * D), Z = W - G, ae = B + C, se = B - C, $e = y(se * j), gt = y(ae * D), tr = $e + gt, Ai = $e - gt;
      B = y(tr * tr), C = y(O * y(Ai * Ai)), _ = y(W * G), P = y(Z * (W + y(f * Z)));
    }
    ({ x_2: _, x_3: B } = R(L, _, B)), { x_2: P, x_3: C } = R(L, P, C);
    const M = o(P);
    return y(_ * M);
  }
  const K = {
    secretKey: l,
    publicKey: l,
    seed: l
  }, T = async (k) => (k === void 0 && (k = await c(l)), Fn(k, K.seed, "seed"), k), I = { randomSecretKey: T };
  return Object.freeze({
    keygen: Vx(T, H),
    getSharedSecret: U,
    getPublicKey: H,
    scalarMult: E,
    scalarMultBase: $,
    utils: I,
    GuBytes: m.slice(),
    lengths: K
  });
}
class Gx extends iu {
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
    }), this._rawKey = ve(t);
  }
  async seal(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: ve(t),
      additionalData: ve(r)
    };
    return await this._api.encrypt(i, this._key, ve(n));
  }
  async open(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: ve(t),
      additionalData: ve(r)
    };
    return await this._api.decrypt(i, this._key, ve(n));
  }
  async _setupKey() {
    if (this._key !== void 0)
      return;
    await this._setup();
    const t = await this._importKey(this._rawKey);
    new Uint8Array(this._rawKey).fill(0), this._key = t;
  }
  async _importKey(t) {
    return await this._api.importKey("raw", t, { name: "AES-GCM" }, !0, mx);
  }
}
class Zx {
  constructor() {
    Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: ou.Aes128Gcm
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
    return new Gx(t);
  }
}
class Yx extends Zx {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: ou.Aes256Gcm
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
function ap() {
  return new Promise((e, t) => {
    t(new ru("Not supported"));
  });
}
const Xx = new Uint8Array([115, 101, 99]);
class su {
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
    return await ap();
  }
  async open(t, n) {
    return await ap();
  }
  async export(t, n) {
    const r = ve(t);
    if (r.byteLength > ja)
      throw new cn("Too long exporter context");
    try {
      return await this._kdf.labeledExpand(this.exporterSecret, Xx, new Uint8Array(r), n);
    } catch (i) {
      throw new Jv(i);
    }
  }
}
class Jx extends su {
}
class Qx extends su {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.enc = i;
  }
}
class nw extends su {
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
    const n = Yo(t.seq, t.baseNonce.byteLength);
    return lx(t.baseNonce, n).buffer;
  }
  incrementSeq(t) {
    if (t.seq > Number.MAX_SAFE_INTEGER)
      throw new tx("Message limit reached");
    t.seq += 1;
  }
}
var e1 = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, t1 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, Ua;
class rw {
  constructor() {
    Ua.set(this, Promise.resolve());
  }
  async lock() {
    let t;
    const n = new Promise((i) => {
      t = i;
    }), r = e1(this, Ua, "f");
    return t1(this, Ua, n, "f"), await r, t;
  }
}
Ua = /* @__PURE__ */ new WeakMap();
var cp = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, n1 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, Fo;
class r1 extends nw {
  constructor() {
    super(...arguments), Fo.set(this, void 0);
  }
  async open(t, n = ut.buffer) {
    n1(this, Fo, cp(this, Fo, "f") ?? new rw(), "f");
    const r = await cp(this, Fo, "f").lock();
    let i;
    try {
      i = await this._ctx.key.open(this.computeNonce(this._ctx), ve(t), ve(n));
    } catch (o) {
      throw new ex(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
Fo = /* @__PURE__ */ new WeakMap();
var dp = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, i1 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, jo;
class o1 extends nw {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), jo.set(this, void 0), this.enc = i;
  }
  async seal(t, n = ut.buffer) {
    i1(this, jo, dp(this, jo, "f") ?? new rw(), "f");
    const r = await dp(this, jo, "f").lock();
    let i;
    try {
      i = await this._ctx.key.seal(this.computeNonce(this._ctx), ve(t), ve(n));
    } catch (o) {
      throw new Qv(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
jo = /* @__PURE__ */ new WeakMap();
const s1 = new Uint8Array([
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
]), a1 = new Uint8Array([101, 120, 112]), c1 = new Uint8Array([
  105,
  110,
  102,
  111,
  95,
  104,
  97,
  115,
  104
]), d1 = new Uint8Array([107, 101, 121]), l1 = new Uint8Array([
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
]), u1 = new Uint8Array([115, 101, 99, 114, 101, 116]), f1 = new Uint8Array([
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
class p1 extends iu {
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
      throw new cn("KemId cannot be used");
    if (this._kem = t.kem, typeof t.kdf == "number")
      throw new cn("KdfId cannot be used");
    if (this._kdf = t.kdf, typeof t.aead == "number")
      throw new cn("AeadId cannot be used");
    this._aead = t.aead, this._suiteId = new Uint8Array(f1), this._suiteId.set(Yo(this._kem.id, 2), 4), this._suiteId.set(Yo(this._kdf.id, 2), 6), this._suiteId.set(Yo(this._aead.id, 2), 8), this._kdf.init(this._suiteId);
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
    return t.psk !== void 0 ? r = t.senderKey !== void 0 ? ir.AuthPsk : ir.Psk : r = t.senderKey !== void 0 ? ir.Auth : ir.Base, await this._keyScheduleS(r, n.sharedSecret, n.enc, t);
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
    return t.psk !== void 0 ? r = t.senderPublicKey !== void 0 ? ir.AuthPsk : ir.Psk : r = t.senderPublicKey !== void 0 ? ir.Auth : ir.Base, await this._keyScheduleR(r, n, t);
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
  async seal(t, n, r = ut.buffer) {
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
  async open(t, n, r = ut.buffer) {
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
    const i = r.psk === void 0 ? ut : Ca(r.psk.id), o = await this._kdf.labeledExtract(ut, l1, i), s = r.info === void 0 ? ut : Ca(r.info), a = await this._kdf.labeledExtract(ut, c1, s), c = new Uint8Array(1 + o.byteLength + a.byteLength);
    c.set(new Uint8Array([t]), 0), c.set(new Uint8Array(o), 1), c.set(new Uint8Array(a), 1 + o.byteLength);
    const d = r.psk === void 0 ? ut : Ca(r.psk.key), l = this._kdf.buildLabeledIkm(u1, d), u = this._kdf.buildLabeledInfo(a1, c, this._kdf.hashSize), f = await this._kdf.extractAndExpand(n, l, u, this._kdf.hashSize);
    if (this._aead.id === ou.ExportOnly)
      return { aead: this._aead, exporterSecret: f };
    const p = this._kdf.buildLabeledInfo(d1, c, this._aead.keySize), h = await this._kdf.extractAndExpand(n, l, p, this._aead.keySize), w = this._kdf.buildLabeledInfo(s1, c, this._aead.nonceSize), y = await this._kdf.extractAndExpand(n, l, w, this._aead.nonceSize);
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
    return o.key === void 0 ? new Qx(this._api, this._kdf, o.exporterSecret, r) : new o1(this._api, this._kdf, o, r);
  }
  async _keyScheduleR(t, n, r) {
    const i = await this._keySchedule(t, n, r);
    return i.key === void 0 ? new Jx(this._api, this._kdf, i.exporterSecret) : new r1(this._api, this._kdf, i);
  }
  _validateInputLength(t) {
    if (t.info !== void 0 && t.info.byteLength > sx)
      throw new cn("Too long info");
    if (t.psk !== void 0) {
      if (t.psk.key.byteLength < np)
        throw new cn(`PSK must have at least ${np} bytes`);
      if (t.psk.key.byteLength > ja)
        throw new cn("Too long psk.key");
      if (t.psk.id.byteLength > ja)
        throw new cn("Too long psk.id");
    }
  }
}
class h1 extends p1 {
}
let y1 = class extends Xy {
};
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const w1 = 1n, lp = 2n, g1 = 3n, m1 = 5n, iw = 0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffedn;
function b1(e) {
  const t = 10n, n = 20n, r = 40n, i = 80n, o = iw, a = e * e % o * e % o, c = Dt(a, lp, o) * a % o, d = Dt(c, w1, o) * e % o, l = Dt(d, m1, o) * d % o, u = Dt(l, t, o) * l % o, f = Dt(u, n, o) * u % o, p = Dt(f, r, o) * f % o, h = Dt(p, i, o) * p % o, w = Dt(h, i, o) * p % o, y = Dt(w, t, o) * l % o;
  return { pow_p_5_8: Dt(y, lp, o) * e % o, b2: a };
}
function v1(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const x1 = /* @__PURE__ */ (() => {
  const e = iw;
  return Wx({
    P: e,
    type: "x25519",
    powPminus2: (t) => {
      const { pow_p_5_8: n, b2: r } = b1(t);
      return tw(Dt(n, g1, e) * r, e);
    },
    adjustScalarBytes: v1
  });
})();
class k1 extends Xy {
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : ve(t), i = ve(n);
    if (r.byteLength !== this.hashSize)
      return ew(jx, new Uint8Array(r), new Uint8Array(i)).buffer;
    const o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
}
class S1 extends gx {
  constructor(t) {
    super("X25519", 32, x1, t);
  }
  derive(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t, n));
    } catch (r) {
      return Promise.reject(new Ra(r));
    }
  }
}
class A1 extends hx {
  constructor() {
    const t = new k1();
    super(tp.DhkemX25519HkdfSha256, new S1(t), t), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: tp.DhkemX25519HkdfSha256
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
function ow(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array" && "BYTES_PER_ELEMENT" in e && e.BYTES_PER_ELEMENT === 1;
}
function vn(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(`${n}expected number, got ${typeof e}`);
  }
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new RangeError(`${n}expected integer >= 0, got ${e}`);
  }
}
function xn(e, t, n = "") {
  const r = ow(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`, d = s + "expected Uint8Array" + a + ", got " + c;
    throw r ? new RangeError(d) : new TypeError(d);
  }
  return e;
}
function sw(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new TypeError("Hash must wrapped by utils.createHasher");
  if (vn(e.outputLen), vn(e.blockLen), e.outputLen < 1)
    throw new Error('"outputLen" must be >= 1');
  if (e.blockLen < 1)
    throw new Error('"blockLen" must be >= 1');
}
function io(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function au(e, t) {
  xn(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new RangeError('"digestInto() output" expected to be of length >=' + n);
}
function E1(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function kn(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function md(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function rn(e, t) {
  return e << 32 - t | e >>> t;
}
function Ys(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const _1 = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function I1(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function T1(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = I1(e[t]);
  return e;
}
const up = _1 ? (e) => e : T1, aw = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", P1 = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function cu(e) {
  if (xn(e), aw)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += P1[e[n]];
  return t;
}
const Tn = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function fp(e) {
  if (e >= Tn._0 && e <= Tn._9)
    return e - Tn._0;
  if (e >= Tn.A && e <= Tn.F)
    return e - (Tn.A - 10);
  if (e >= Tn.a && e <= Tn.f)
    return e - (Tn.a - 10);
}
function du(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  if (aw)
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
    const s = fp(e.charCodeAt(o)), a = fp(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new RangeError('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function O1(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    xn(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
function Mc(e, t = {}) {
  const n = (i, o) => e(o).update(i).digest(), r = e(void 0);
  return n.outputLen = r.outputLen, n.blockLen = r.blockLen, n.canXOF = r.canXOF, n.create = (i) => e(i), Object.assign(n, t), Object.freeze(n);
}
function lu(e = 32) {
  vn(e, "bytesLength");
  const t = typeof globalThis == "object" ? globalThis.crypto : null;
  if (typeof t?.getRandomValues != "function")
    throw new Error("crypto.getRandomValues must be defined");
  if (e > 65536)
    throw new RangeError(`"bytesLength" expected <= 65536, got ${e}`);
  return t.getRandomValues(new Uint8Array(e));
}
const cw = (e) => ({
  // Current NIST hashAlgs suffixes used here fit in one DER subidentifier octet.
  // Larger suffix values would need base-128 OID encoding and a different length byte.
  oid: Uint8Array.from([6, 9, 96, 134, 72, 1, 101, 3, 4, 2, e])
});
function B1(e, t, n) {
  return e & t ^ ~e & n;
}
function R1(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let uu = class {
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
    this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = md(this.buffer);
  }
  update(t) {
    io(this), xn(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = md(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    io(this), au(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, kn(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    r.setBigUint64(i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = md(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen must be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      a.setUint32(4 * u, l[u], o);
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
const ar = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), tt = /* @__PURE__ */ Uint32Array.from([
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
]), Xs = /* @__PURE__ */ BigInt(2 ** 32 - 1), pp = /* @__PURE__ */ BigInt(32);
function C1(e, t = !1) {
  return t ? { h: Number(e & Xs), l: Number(e >> pp & Xs) } : { h: Number(e >> pp & Xs) | 0, l: Number(e & Xs) | 0 };
}
function dw(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = C1(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const hp = (e, t, n) => e >>> n, yp = (e, t, n) => e << 32 - n | t >>> n, Ii = (e, t, n) => e >>> n | t << 32 - n, Ti = (e, t, n) => e << 32 - n | t >>> n, Js = (e, t, n) => e << 64 - n | t >>> n - 32, Qs = (e, t, n) => e >>> n - 32 | t << 64 - n, $1 = (e, t, n) => e << n | t >>> 32 - n, U1 = (e, t, n) => t << n | e >>> 32 - n, H1 = (e, t, n) => t << n - 32 | e >>> 64 - n, L1 = (e, t, n) => e << n - 32 | t >>> 64 - n;
function Pn(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const N1 = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), z1 = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, M1 = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), D1 = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, K1 = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), F1 = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, j1 = /* @__PURE__ */ Uint32Array.from([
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
]), cr = /* @__PURE__ */ new Uint32Array(64);
class V1 extends uu {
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
      cr[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = cr[u - 15], p = cr[u - 2], h = rn(f, 7) ^ rn(f, 18) ^ f >>> 3, w = rn(p, 17) ^ rn(p, 19) ^ p >>> 10;
      cr[u] = w + cr[u - 7] + h + cr[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = rn(a, 6) ^ rn(a, 11) ^ rn(a, 25), p = l + f + B1(a, c, d) + j1[u] + cr[u] | 0, w = (rn(r, 2) ^ rn(r, 13) ^ rn(r, 22)) + R1(r, i, o) | 0;
      l = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, s, a, c, d, l);
  }
  roundClean() {
    kn(cr);
  }
  destroy() {
    this.destroyed = !0, this.set(0, 0, 0, 0, 0, 0, 0, 0), kn(this.buffer);
  }
}
class q1 extends V1 {
  // We cannot use array here since array allows indexing by variable
  // which means optimizer/compiler cannot use registers.
  A = ar[0] | 0;
  B = ar[1] | 0;
  C = ar[2] | 0;
  D = ar[3] | 0;
  E = ar[4] | 0;
  F = ar[5] | 0;
  G = ar[6] | 0;
  H = ar[7] | 0;
  constructor() {
    super(32);
  }
}
const lw = dw([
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
].map((e) => BigInt(e))), W1 = lw[0], G1 = lw[1], dr = /* @__PURE__ */ new Uint32Array(80), lr = /* @__PURE__ */ new Uint32Array(80);
class Z1 extends uu {
  constructor(t) {
    super(128, t, 16, !1);
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: s, Dh: a, Dl: c, Eh: d, El: l, Fh: u, Fl: f, Gh: p, Gl: h, Hh: w, Hl: y } = this;
    return [t, n, r, i, o, s, a, c, d, l, u, f, p, h, w, y];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c, d, l, u, f, p, h, w, y) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = s | 0, this.Dh = a | 0, this.Dl = c | 0, this.Eh = d | 0, this.El = l | 0, this.Fh = u | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = h | 0, this.Hh = w | 0, this.Hl = y | 0;
  }
  process(t, n) {
    for (let x = 0; x < 16; x++, n += 4)
      dr[x] = t.getUint32(n), lr[x] = t.getUint32(n += 4);
    for (let x = 16; x < 80; x++) {
      const S = dr[x - 15] | 0, E = lr[x - 15] | 0, $ = Ii(S, E, 1) ^ Ii(S, E, 8) ^ hp(S, E, 7), H = Ti(S, E, 1) ^ Ti(S, E, 8) ^ yp(S, E, 7), U = dr[x - 2] | 0, R = lr[x - 2] | 0, N = Ii(U, R, 19) ^ Js(U, R, 61) ^ hp(U, R, 6), K = Ti(U, R, 19) ^ Qs(U, R, 61) ^ yp(U, R, 6), T = M1(H, K, lr[x - 7], lr[x - 16]), I = D1(T, $, N, dr[x - 7], dr[x - 16]);
      dr[x] = I | 0, lr[x] = T | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: d, Dl: l, Eh: u, El: f, Fh: p, Fl: h, Gh: w, Gl: y, Hh: m, Hl: b } = this;
    for (let x = 0; x < 80; x++) {
      const S = Ii(u, f, 14) ^ Ii(u, f, 18) ^ Js(u, f, 41), E = Ti(u, f, 14) ^ Ti(u, f, 18) ^ Qs(u, f, 41), $ = u & p ^ ~u & w, H = f & h ^ ~f & y, U = K1(b, E, H, G1[x], lr[x]), R = F1(U, m, S, $, W1[x], dr[x]), N = U | 0, K = Ii(r, i, 28) ^ Js(r, i, 34) ^ Js(r, i, 39), T = Ti(r, i, 28) ^ Qs(r, i, 34) ^ Qs(r, i, 39), I = r & o ^ r & a ^ o & a, k = i & s ^ i & c ^ s & c;
      m = w | 0, b = y | 0, w = p | 0, y = h | 0, p = u | 0, h = f | 0, { h: u, l: f } = Pn(d | 0, l | 0, R | 0, N | 0), d = a | 0, l = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const v = N1(N, T, k);
      r = z1(v, R, K, I), i = v | 0;
    }
    ({ h: r, l: i } = Pn(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = Pn(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = Pn(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: d, l } = Pn(this.Dh | 0, this.Dl | 0, d | 0, l | 0), { h: u, l: f } = Pn(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: h } = Pn(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: w, l: y } = Pn(this.Gh | 0, this.Gl | 0, w | 0, y | 0), { h: m, l: b } = Pn(this.Hh | 0, this.Hl | 0, m | 0, b | 0), this.set(r, i, o, s, a, c, d, l, u, f, p, h, w, y, m, b);
  }
  roundClean() {
    kn(dr, lr);
  }
  destroy() {
    this.destroyed = !0, kn(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
class Y1 extends Z1 {
  Ah = tt[0] | 0;
  Al = tt[1] | 0;
  Bh = tt[2] | 0;
  Bl = tt[3] | 0;
  Ch = tt[4] | 0;
  Cl = tt[5] | 0;
  Dh = tt[6] | 0;
  Dl = tt[7] | 0;
  Eh = tt[8] | 0;
  El = tt[9] | 0;
  Fh = tt[10] | 0;
  Fl = tt[11] | 0;
  Gh = tt[12] | 0;
  Gl = tt[13] | 0;
  Hh = tt[14] | 0;
  Hl = tt[15] | 0;
  constructor() {
    super(64);
  }
}
const ne = /* @__PURE__ */ Mc(
  () => new q1(),
  /* @__PURE__ */ cw(1)
), ll = /* @__PURE__ */ Mc(
  () => new Y1(),
  /* @__PURE__ */ cw(3)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const pe = (e, t, n) => xn(e, t, n), uw = vn, q = cu, Ct = (...e) => O1(...e), Ke = (e) => du(e), fu = ow, pu = (e) => lu(e), Wa = /* @__PURE__ */ BigInt(0), ul = /* @__PURE__ */ BigInt(1);
function Hr(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function hu(e) {
  if (typeof e == "bigint") {
    if (!Ha(e))
      throw new RangeError("positive bigint expected, got " + e);
  } else
    uw(e);
  return e;
}
function Ga(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected number, got type=" + typeof e);
  }
  if (!Number.isSafeInteger(e)) {
    const n = t && `"${t}" `;
    throw new RangeError(n + "expected safe integer, got " + e);
  }
}
function ea(e) {
  const t = hu(e).toString(16);
  return t.length & 1 ? "0" + t : t;
}
function fw(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  return e === "" ? Wa : BigInt("0x" + e);
}
function Ps(e) {
  return fw(cu(e));
}
function oo(e) {
  return fw(cu(fl(xn(e)).reverse()));
}
function yu(e, t) {
  if (vn(t), t === 0)
    throw new RangeError("zero length");
  e = hu(e);
  const n = e.toString(16);
  if (n.length > t * 2)
    throw new RangeError("number too large");
  return du(n.padStart(t * 2, "0"));
}
function pw(e, t) {
  return yu(e, t).reverse();
}
function qi(e, t) {
  if (e = pe(e), t = pe(t), e.length !== t.length)
    return !1;
  let n = 0;
  for (let r = 0; r < e.length; r++)
    n |= e[r] ^ t[r];
  return n === 0;
}
function fl(e) {
  return Uint8Array.from(pe(e));
}
function X1(e) {
  if (typeof e != "string")
    throw new TypeError("ascii string expected, got " + typeof e);
  return Uint8Array.from(e, (t, n) => {
    const r = t.charCodeAt(0);
    if (t.length !== 1 || r > 127)
      throw new RangeError(`string contains non-ASCII character "${e[n]}" with code ${r} at position ${n}`);
    return r;
  });
}
const Ha = (e) => typeof e == "bigint" && Wa <= e;
function J1(e, t, n) {
  return Ha(e) && Ha(t) && Ha(n) && t <= e && e < n;
}
function Za(e, t, n, r) {
  if (!J1(t, n, r))
    throw new RangeError("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function wu(e) {
  if (e < Wa)
    throw new Error("expected non-negative bigint, got " + e);
  let t;
  for (t = 0; e > Wa; e >>= ul, t += 1)
    ;
  return t;
}
const gu = (e) => (ul << BigInt(e)) - ul;
function Q1(e, t, n) {
  if (vn(e, "hashLen"), vn(t, "qByteLen"), typeof n != "function")
    throw new TypeError("hmacFn must be a function");
  const r = (y) => new Uint8Array(y), i = Uint8Array.of(), o = Uint8Array.of(0), s = Uint8Array.of(1), a = 1e3;
  let c = r(e), d = r(e), l = 0;
  const u = () => {
    c.fill(1), d.fill(0), l = 0;
  }, f = (...y) => n(d, Ct(c, ...y)), p = (y = i) => {
    d = f(o, y), c = f(), y.length !== 0 && (d = f(s, y), c = f());
  }, h = () => {
    if (l++ >= a)
      throw new Error("drbg: tried max amount of iterations");
    let y = 0;
    const m = [];
    for (; y < t; ) {
      c = f();
      const b = c.slice();
      m.push(b), y += c.length;
    }
    return Ct(...m);
  };
  return (y, m) => {
    u(), p(y);
    let b;
    for (; (b = m(h())) === void 0; )
      p();
    return u(), b;
  };
}
function Eo(e, t = {}, n = {}) {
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
const wp = () => {
  throw new Error("not implemented");
};
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const at = /* @__PURE__ */ BigInt(0), Le = /* @__PURE__ */ BigInt(1), Yr = /* @__PURE__ */ BigInt(2), hw = /* @__PURE__ */ BigInt(3), yw = /* @__PURE__ */ BigInt(4), ww = /* @__PURE__ */ BigInt(5), e2 = /* @__PURE__ */ BigInt(7), gw = /* @__PURE__ */ BigInt(8), t2 = /* @__PURE__ */ BigInt(9), mw = /* @__PURE__ */ BigInt(16);
function Me(e, t) {
  if (t <= at)
    throw new Error("mod: expected positive modulus, got " + t);
  const n = e % t;
  return n >= at ? n : t + n;
}
function Be(e, t, n) {
  if (t < at)
    throw new Error("pow2: expected non-negative exponent, got " + t);
  let r = e;
  for (; t-- > at; )
    r *= r, r %= n;
  return r;
}
function gp(e, t) {
  if (e === at)
    throw new Error("invert: expected non-zero number");
  if (t <= at)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = Me(e, t), r = t, i = at, o = Le;
  for (; n !== at; ) {
    const a = r / n, c = r - n * a, d = i - o * a;
    r = n, n = c, i = o, o = d;
  }
  if (r !== Le)
    throw new Error("invert: does not exist");
  return Me(i, t);
}
function mu(e, t, n) {
  const r = e;
  if (!r.eql(r.sqr(t), n))
    throw new Error("Cannot find square root");
}
function bw(e, t) {
  const n = e, r = (n.ORDER + Le) / yw, i = n.pow(t, r);
  return mu(n, i, t), i;
}
function n2(e, t) {
  const n = e, r = (n.ORDER - ww) / gw, i = n.mul(t, Yr), o = n.pow(i, r), s = n.mul(t, o), a = n.mul(n.mul(s, Yr), o), c = n.mul(s, n.sub(a, n.ONE));
  return mu(n, c, t), c;
}
function r2(e) {
  const t = Dc(e), n = vw(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), s = (e + e2) / mw;
  return ((a, c) => {
    const d = a;
    let l = d.pow(c, s), u = d.mul(l, r);
    const f = d.mul(l, i), p = d.mul(l, o), h = d.eql(d.sqr(u), c), w = d.eql(d.sqr(f), c);
    l = d.cmov(l, u, h), u = d.cmov(p, f, w);
    const y = d.eql(d.sqr(u), c), m = d.cmov(l, u, y);
    return mu(d, m, c), m;
  });
}
function vw(e) {
  if (e < hw)
    throw new Error("sqrt is not defined for small field");
  let t = e - Le, n = 0;
  for (; t % Yr === at; )
    t /= Yr, n++;
  let r = Yr;
  const i = Dc(e);
  for (; mp(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return bw;
  let o = i.pow(r, t);
  const s = (t + Le) / Yr;
  return function(c, d) {
    const l = c;
    if (l.is0(d))
      return d;
    if (mp(l, d) !== 1)
      throw new Error("Cannot find square root");
    let u = n, f = l.mul(l.ONE, o), p = l.pow(d, t), h = l.pow(d, s);
    for (; !l.eql(p, l.ONE); ) {
      if (l.is0(p))
        return l.ZERO;
      let w = 1, y = l.sqr(p);
      for (; !l.eql(y, l.ONE); )
        if (w++, y = l.sqr(y), w === u)
          throw new Error("Cannot find square root");
      const m = Le << BigInt(u - w - 1), b = l.pow(f, m);
      u = w, f = l.sqr(b), p = l.mul(p, f), h = l.mul(h, b);
    }
    return h;
  };
}
function i2(e) {
  return e % yw === hw ? bw : e % gw === ww ? n2 : e % mw === t2 ? r2(e) : vw(e);
}
const Vr = (e, t) => (Me(e, t) & Le) === Le, o2 = [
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
function s2(e) {
  const t = {
    ORDER: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = o2.reduce((r, i) => (r[i] = "function", r), t);
  if (Eo(e, n), Ga(e.BYTES, "BYTES"), Ga(e.BITS, "BITS"), e.BYTES < 1 || e.BITS < 1)
    throw new Error("invalid field: expected BYTES/BITS > 0");
  if (e.ORDER <= Le)
    throw new Error("invalid field: expected ORDER > 1, got " + e.ORDER);
  return e;
}
function a2(e, t, n) {
  const r = e;
  if (n < at)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === at)
    return r.ONE;
  if (n === Le)
    return t;
  let i = r.ONE, o = t;
  for (; n > at; )
    n & Le && (i = r.mul(i, o)), o = r.sqr(o), n >>= Le;
  return i;
}
function xw(e, t, n = !1) {
  const r = e, i = new Array(t.length).fill(n ? r.ZERO : void 0), o = t.reduce((a, c, d) => r.is0(c) ? a : (i[d] = a, r.mul(a, c)), r.ONE), s = r.inv(o);
  return t.reduceRight((a, c, d) => r.is0(c) ? a : (i[d] = r.mul(a, i[d]), r.mul(a, c)), s), i;
}
function mp(e, t) {
  const n = e, r = (n.ORDER - Le) / Yr, i = n.pow(t, r), o = n.eql(i, n.ONE), s = n.eql(i, n.ZERO), a = n.eql(i, n.neg(n.ONE));
  if (!o && !s && !a)
    throw new Error("invalid Legendre symbol result");
  return o ? 1 : s ? 0 : -1;
}
function c2(e, t) {
  if (t !== void 0 && uw(t), e <= at)
    throw new Error("invalid n length: expected positive n, got " + e);
  if (t !== void 0 && t < 1)
    throw new Error("invalid n length: expected positive bit length, got " + t);
  const n = wu(e);
  if (t !== void 0 && t < n)
    throw new Error(`invalid n length: expected bit length (${n}) >= n.length (${t})`);
  const r = t !== void 0 ? t : n, i = Math.ceil(r / 8);
  return { nBitLength: r, nByteLength: i };
}
const bp = /* @__PURE__ */ new WeakMap();
class kw {
  ORDER;
  BITS;
  BYTES;
  isLE;
  ZERO = at;
  ONE = Le;
  _lengths;
  _mod;
  constructor(t, n = {}) {
    if (t <= Le)
      throw new Error("invalid field: expected ORDER > 1, got " + t);
    let r;
    this.isLE = !1, n != null && typeof n == "object" && (typeof n.BITS == "number" && (r = n.BITS), typeof n.sqrt == "function" && Object.defineProperty(this, "sqrt", { value: n.sqrt, enumerable: !0 }), typeof n.isLE == "boolean" && (this.isLE = n.isLE), n.allowedLengths && (this._lengths = Object.freeze(n.allowedLengths.slice())), typeof n.modFromBytes == "boolean" && (this._mod = n.modFromBytes));
    const { nBitLength: i, nByteLength: o } = c2(t, r);
    if (o > 2048)
      throw new Error("invalid field: expected ORDER of <= 2048 bytes");
    this.ORDER = t, this.BITS = i, this.BYTES = o, Object.freeze(this);
  }
  create(t) {
    return Me(t, this.ORDER);
  }
  isValid(t) {
    if (typeof t != "bigint")
      throw new TypeError("invalid field element: expected bigint, got " + typeof t);
    return at <= t && t < this.ORDER;
  }
  is0(t) {
    return t === at;
  }
  // is valid and invertible
  isValidNot0(t) {
    return !this.is0(t) && this.isValid(t);
  }
  isOdd(t) {
    return (t & Le) === Le;
  }
  neg(t) {
    return Me(-t, this.ORDER);
  }
  eql(t, n) {
    return t === n;
  }
  sqr(t) {
    return Me(t * t, this.ORDER);
  }
  add(t, n) {
    return Me(t + n, this.ORDER);
  }
  sub(t, n) {
    return Me(t - n, this.ORDER);
  }
  mul(t, n) {
    return Me(t * n, this.ORDER);
  }
  pow(t, n) {
    return a2(this, t, n);
  }
  div(t, n) {
    return Me(t * gp(n, this.ORDER), this.ORDER);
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
    return gp(t, this.ORDER);
  }
  sqrt(t) {
    let n = bp.get(this);
    return n || bp.set(this, n = i2(this.ORDER)), n(this, t);
  }
  toBytes(t) {
    return this.isLE ? pw(t, this.BYTES) : yu(t, this.BYTES);
  }
  fromBytes(t, n = !1) {
    pe(t);
    const { _lengths: r, BYTES: i, isLE: o, ORDER: s, _mod: a } = this;
    if (r) {
      if (t.length < 1 || !r.includes(t.length) || t.length > i)
        throw new Error("Field.fromBytes: expected " + r + " bytes, got " + t.length);
      const d = new Uint8Array(i);
      d.set(t, o ? 0 : d.length - t.length), t = d;
    }
    if (t.length !== i)
      throw new Error("Field.fromBytes: expected " + i + " bytes, got " + t.length);
    let c = o ? oo(t) : Ps(t);
    if (a && (c = Me(c, s)), !n && !this.isValid(c))
      throw new Error("invalid field element: outside of range 0..ORDER");
    return c;
  }
  // TODO: we don't need it here, move out to separate fn
  invertBatch(t) {
    return xw(this, t);
  }
  // We can't move this out because Fp6, Fp12 implement it
  // and it's unclear what to return in there.
  cmov(t, n, r) {
    return Hr(r, "condition"), r ? n : t;
  }
}
Object.freeze(kw.prototype);
function Dc(e, t = {}) {
  return new kw(e, t);
}
function Sw(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  if (e <= Le)
    throw new Error("field order must be greater than 1");
  const t = wu(e - Le);
  return Math.ceil(t / 8);
}
function Aw(e) {
  const t = Sw(e);
  return t + Math.ceil(t / 2);
}
function Ew(e, t, n = !1) {
  pe(e);
  const r = e.length, i = Sw(t), o = Math.max(Aw(t), 16);
  if (r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const s = n ? oo(e) : Ps(e), a = Me(s, t - Le) + Le;
  return n ? pw(a, i) : yu(a, i);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const so = /* @__PURE__ */ BigInt(0), Xr = /* @__PURE__ */ BigInt(1);
function Ya(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function Xo(e, t) {
  const n = xw(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function _w(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function bd(e, t) {
  _w(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = gu(e), s = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: s };
}
function vp(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: s } = n;
  let a = Number(e & i), c = e >> s;
  a > r && (a -= o, c += Xr);
  const d = t * r, l = d + Math.abs(a) - 1, u = a === 0, f = a < 0, p = t % 2 !== 0;
  return { nextN: c, offset: l, isZero: u, isNeg: f, isNegF: p, offsetF: d };
}
const vd = /* @__PURE__ */ new WeakMap(), Iw = /* @__PURE__ */ new WeakMap();
function xd(e) {
  return Iw.get(e) || 1;
}
function xp(e) {
  if (e !== so)
    throw new Error("invalid wNAF");
}
let Tw = class {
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
    for (; n > so; )
      n & Xr && (r = r.add(i)), i = i.double(), n >>= Xr;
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
    const { windows: r, windowSize: i } = bd(n, this.bits), o = [];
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
    const s = bd(t, this.bits);
    for (let a = 0; a < s.windows; a++) {
      const { nextN: c, offset: d, isZero: l, isNeg: u, isNegF: f, offsetF: p } = vp(r, a, s);
      r = c, l ? o = o.add(Ya(f, n[p])) : i = i.add(Ya(u, n[d]));
    }
    return xp(r), { p: i, f: o };
  }
  /**
   * Implements unsafe EC multiplication using precomputed tables
   * and w-ary non-adjacent form.
   * @param acc - accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = bd(t, this.bits);
    for (let s = 0; s < o.windows && r !== so; s++) {
      const { nextN: a, offset: c, isZero: d, isNeg: l } = vp(r, s, o);
      if (r = a, !d) {
        const u = n[c];
        i = i.add(l ? u.negate() : u);
      }
    }
    return xp(r), i;
  }
  getPrecomputes(t, n, r) {
    let i = vd.get(n);
    return i || (i = this.precomputeWindow(n, t), t !== 1 && (typeof r == "function" && (i = r(i)), vd.set(n, i))), i;
  }
  cached(t, n, r) {
    const i = xd(t);
    return this.wNAF(i, this.getPrecomputes(i, t, r), n);
  }
  unsafe(t, n, r, i) {
    const o = xd(t);
    return o === 1 ? this._unsafeLadder(t, n, i) : this.wNAFUnsafe(o, this.getPrecomputes(o, t, r), n, i);
  }
  // We calculate precomputes for elliptic curve point multiplication
  // using windowed method. This specifies window size and
  // stores precomputed values. Usually only base point would be precomputed.
  createCache(t, n) {
    _w(n, this.bits), Iw.set(t, n), vd.delete(t);
  }
  hasCache(t) {
    return xd(t) !== 1;
  }
};
function d2(e, t, n, r) {
  let i = t, o = e.ZERO, s = e.ZERO;
  for (; n > so || r > so; )
    n & Xr && (o = o.add(i)), r & Xr && (s = s.add(i)), i = i.double(), n >>= Xr, r >>= Xr;
  return { p1: o, p2: s };
}
function kp(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return s2(t), t;
  } else
    return Dc(e, { isLE: n });
}
function Pw(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const d = t[c];
    if (!(typeof d == "bigint" && d > so))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = kp(t.p, n.Fp, r), o = kp(t.n, n.Fn, r), a = ["Gx", "Gy", "a", e === "weierstrass" ? "b" : "d"];
  for (const c of a)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
function bu(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ur = /* @__PURE__ */ BigInt(0), Ye = /* @__PURE__ */ BigInt(1), kd = /* @__PURE__ */ BigInt(2), l2 = /* @__PURE__ */ BigInt(8);
function u2(e, t, n, r) {
  const i = e.sqr(n), o = e.sqr(r), s = e.add(e.mul(t.a, i), o), a = e.add(e.ONE, e.mul(t.d, e.mul(i, o)));
  return e.eql(s, a);
}
function f2(e, t = {}) {
  const n = t, r = Pw("edwards", e, n, n.FpFnLE), { Fp: i, Fn: o } = r;
  let s = r.CURVE;
  const { h: a } = s;
  Eo(n, {}, { uvRatio: "function" });
  const c = kd << BigInt(o.BYTES * 8) - Ye, d = (w) => i.create(w), l = n.uvRatio === void 0 ? (w, y) => {
    try {
      return { isValid: !0, value: i.sqrt(i.div(w, y)) };
    } catch {
      return { isValid: !1, value: ur };
    }
  } : n.uvRatio;
  if (!u2(i, s, s.Gx, s.Gy))
    throw new Error("bad curve params: generator point");
  function u(w, y, m = !1) {
    const b = m ? Ye : ur;
    return Za("coordinate " + w, y, b, c), y;
  }
  function f(w) {
    if (!(w instanceof p))
      throw new Error("EdwardsPoint expected");
  }
  class p {
    // base / generator point
    static BASE = new p(s.Gx, s.Gy, Ye, d(s.Gx * s.Gy));
    // zero / infinity / identity point
    static ZERO = new p(ur, Ye, Ye, ur);
    // 0, 1, 1, 0
    // math field
    static Fp = i;
    // scalar field
    static Fn = o;
    X;
    Y;
    Z;
    T;
    constructor(y, m, b, x) {
      this.X = u("x", y), this.Y = u("y", m), this.Z = u("z", b, !0), this.T = u("t", x), Object.freeze(this);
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
      const { x: m, y: b } = y || {};
      return u("x", m), u("y", b), new p(m, b, Ye, d(m * b));
    }
    // Uses algo from RFC8032 5.1.3.
    static fromBytes(y, m = !1) {
      const b = i.BYTES, { a: x, d: S } = s;
      y = fl(pe(y, b, "point")), Hr(m, "zip215");
      const E = fl(y), $ = y[b - 1];
      E[b - 1] = $ & -129;
      const H = oo(E), U = m ? c : i.ORDER;
      Za("point.y", H, ur, U);
      const R = d(H * H), N = d(R - Ye), K = d(S * R - x);
      let { isValid: T, value: I } = l(N, K);
      if (!T)
        throw new Error("bad point: invalid y coordinate");
      const k = (I & Ye) === Ye, v = ($ & 128) !== 0;
      if (!m && I === ur && v)
        throw new Error("bad point: x=0 and x_0=1");
      return v !== k && (I = d(-I)), p.fromAffine({ x: I, y: H });
    }
    static fromHex(y, m = !1) {
      return p.fromBytes(Ke(y), m);
    }
    get x() {
      return this.toAffine().x;
    }
    get y() {
      return this.toAffine().y;
    }
    precompute(y = 8, m = !0) {
      return h.createCache(this, y), m || this.multiply(kd), this;
    }
    // Useful in fromAffine() - not for fromBytes(), which always created valid points.
    assertValidity() {
      const y = this, { a: m, d: b } = s;
      if (y.is0())
        throw new Error("bad point: ZERO");
      const { X: x, Y: S, Z: E, T: $ } = y, H = d(x * x), U = d(S * S), R = d(E * E), N = d(R * R), K = d(H * m), T = d(R * d(K + U)), I = d(N + d(b * d(H * U)));
      if (T !== I)
        throw new Error("bad point: equation left != right (1)");
      const k = d(x * S), v = d(E * $);
      if (k !== v)
        throw new Error("bad point: equation left != right (2)");
    }
    // Compare one point to another.
    equals(y) {
      f(y);
      const { X: m, Y: b, Z: x } = this, { X: S, Y: E, Z: $ } = y, H = d(m * $), U = d(S * x), R = d(b * $), N = d(E * x);
      return H === U && R === N;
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
      const { a: y } = s, { X: m, Y: b, Z: x } = this, S = d(m * m), E = d(b * b), $ = d(kd * d(x * x)), H = d(y * S), U = m + b, R = d(d(U * U) - S - E), N = H + E, K = N - $, T = H - E, I = d(R * K), k = d(N * T), v = d(R * T), A = d(K * N);
      return new p(I, k, A, v);
    }
    // Fast algo for adding 2 Extended Points.
    // https://hyperelliptic.org/EFD/g1p/auto-twisted-extended.html#addition-add-2008-hwcd
    // Cost: 9M + 1*a + 1*d + 7add.
    add(y) {
      f(y);
      const { a: m, d: b } = s, { X: x, Y: S, Z: E, T: $ } = this, { X: H, Y: U, Z: R, T: N } = y, K = d(x * H), T = d(S * U), I = d($ * b * N), k = d(E * R), v = d((x + S) * (H + U) - K - T), A = k - I, O = k + I, _ = d(T - m * K), P = d(v * A), B = d(O * _), C = d(v * _), L = d(A * O);
      return new p(P, B, L, C);
    }
    subtract(y) {
      return f(y), this.add(y.negate());
    }
    // Constant-time multiplication.
    multiply(y) {
      if (!o.isValidNot0(y))
        throw new RangeError("invalid scalar: expected 1 <= sc < curve.n");
      const { p: m, f: b } = h.cached(this, y, (x) => Xo(p, x));
      return Xo(p, [m, b])[0];
    }
    // Non-constant-time multiplication. Uses double-and-add algorithm.
    // It's faster, but should only be used when you don't care about
    // an exposed private key e.g. sig verification.
    // Keeps the same subgroup-scalar contract: 0 is allowed for public-scalar callers, but
    // n and larger values are rejected instead of being reduced mod n to the identity point.
    multiplyUnsafe(y) {
      if (!o.isValid(y))
        throw new RangeError("invalid scalar: expected 0 <= sc < curve.n");
      return y === ur ? p.ZERO : this.is0() || y === Ye ? this : h.unsafe(this, y, (m) => Xo(p, m));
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
      const m = this;
      let b = y;
      const { X: x, Y: S, Z: E } = m, $ = m.is0();
      b == null && (b = $ ? l2 : i.inv(E));
      const H = d(x * b), U = d(S * b), R = i.mul(E, b);
      if ($)
        return { x: ur, y: Ye };
      if (R !== Ye)
        throw new Error("invZ was invalid");
      return { x: H, y: U };
    }
    clearCofactor() {
      return a === Ye ? this : this.multiplyUnsafe(a);
    }
    toBytes() {
      const { x: y, y: m } = this.toAffine(), b = i.toBytes(m);
      return b[b.length - 1] |= y & Ye ? 128 : 0, b;
    }
    toHex() {
      return q(this.toBytes());
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const h = new Tw(p, o.BITS);
  return o.BITS >= 8 && p.BASE.precompute(8), Object.freeze(p.prototype), Object.freeze(p), p;
}
class p2 {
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
    wp();
  }
  static fromHex(t) {
    wp();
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
    return q(this.toBytes());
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
function h2(e, t, n = {}) {
  if (typeof t != "function")
    throw new Error('"hash" function param is required');
  const r = t, i = n;
  Eo(i, {}, {
    adjustScalarBytes: "function",
    randomBytes: "function",
    domain: "function",
    prehash: "function",
    zip215: "boolean",
    mapToCurve: "function"
  });
  const { prehash: o } = i, { BASE: s, Fp: a, Fn: c } = e, d = r.outputLen, l = 2 * a.BYTES;
  if (d !== void 0 && (Ga(d, "hash.outputLen"), d !== l))
    throw new Error(`hash.outputLen must be ${l}, got ${d}`);
  const u = i.randomBytes === void 0 ? pu : i.randomBytes, f = i.adjustScalarBytes === void 0 ? (T) => T : i.adjustScalarBytes, p = i.domain === void 0 ? (T, I, k) => {
    if (Hr(k, "phflag"), I.length || k)
      throw new Error("Contexts/pre-hash are not supported");
    return T;
  } : i.domain;
  function h(T) {
    return c.create(oo(T));
  }
  function w(T) {
    const I = H.secretKey;
    pe(T, H.secretKey, "secretKey");
    const k = pe(r(T), 2 * I, "hashedSecretKey"), v = f(k.slice(0, I)), A = k.slice(I, 2 * I), O = h(v);
    return { head: v, prefix: A, scalar: O };
  }
  function y(T) {
    const { head: I, prefix: k, scalar: v } = w(T), A = s.multiply(v), O = A.toBytes();
    return { head: I, prefix: k, scalar: v, point: A, pointBytes: O };
  }
  function m(T) {
    return y(T).pointBytes;
  }
  function b(T = Uint8Array.of(), ...I) {
    const k = Ct(...I);
    return h(r(p(k, pe(T, void 0, "context"), !!o)));
  }
  function x(T, I, k = {}) {
    T = pe(T, void 0, "message"), o && (T = o(T));
    const { prefix: v, scalar: A, pointBytes: O } = y(I), _ = b(k.context, v, T), P = s.multiply(_).toBytes(), B = b(k.context, P, O, T), C = c.create(_ + B * A);
    if (!c.isValid(C))
      throw new Error("sign failed: invalid s");
    const L = Ct(P, c.toBytes(C));
    return pe(L, H.signature, "result");
  }
  const S = {
    zip215: i.zip215
  };
  function E(T, I, k, v = S) {
    const { context: A } = v, O = v.zip215 === void 0 ? !!S.zip215 : v.zip215, _ = H.signature;
    T = pe(T, _, "signature"), I = pe(I, void 0, "message"), k = pe(k, H.publicKey, "publicKey"), O !== void 0 && Hr(O, "zip215"), o && (I = o(I));
    const P = _ / 2, B = T.subarray(0, P), C = oo(T.subarray(P, _));
    let L, M, z;
    try {
      L = e.fromBytes(k, O), M = e.fromBytes(B, O), z = s.multiplyUnsafe(C);
    } catch {
      return !1;
    }
    if (!O && L.isSmallOrder())
      return !1;
    const F = b(A, B, k, I);
    return M.add(L.multiplyUnsafe(F)).subtract(z).clearCofactor().is0();
  }
  const $ = a.BYTES, H = {
    secretKey: $,
    publicKey: $,
    signature: 2 * $,
    seed: $
  };
  function U(T) {
    return T = T === void 0 ? u(H.seed) : T, pe(T, H.seed, "seed");
  }
  function R(T) {
    return fu(T) && T.length === H.secretKey;
  }
  function N(T, I) {
    try {
      return !!e.fromBytes(T, I === void 0 ? S.zip215 : I);
    } catch {
      return !1;
    }
  }
  const K = {
    getExtendedPublicKey: y,
    randomSecretKey: U,
    isValidSecretKey: R,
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
    toMontgomery(T) {
      const { y: I } = e.fromBytes(T), k = H.publicKey, v = k === 32;
      if (!v && k !== 57)
        throw new Error("only defined for 25519 and 448");
      const A = v ? a.div(Ye + I, Ye - I) : a.div(I - Ye, I + Ye);
      return a.toBytes(A);
    },
    toMontgomerySecret(T) {
      const I = H.secretKey;
      pe(T, I);
      const k = r(T.subarray(0, I));
      return f(k).subarray(0, I);
    }
  };
  return Object.freeze(H), Object.freeze(K), Object.freeze({
    keygen: bu(U, m),
    getPublicKey: m,
    sign: x,
    verify: E,
    utils: K,
    Point: e,
    lengths: H
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const y2 = /* @__PURE__ */ BigInt(0), Jo = /* @__PURE__ */ BigInt(1), Sp = /* @__PURE__ */ BigInt(2), w2 = /* @__PURE__ */ BigInt(5), g2 = /* @__PURE__ */ BigInt(8), cs = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffed"), Ow = {
  p: cs,
  n: BigInt("0x1000000000000000000000000000000014def9dea2f79cd65812631a5cf5d3ed"),
  h: g2,
  a: BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffec"),
  d: BigInt("0x52036cee2b6ffe738cc740797779e89800700a4d4141d8ab75eb4dca135978a3"),
  Gx: BigInt("0x216936d3cd6e53fec0a4e231fdd6dc5c692cc7609525a7b2c9562d608f25d51a"),
  Gy: BigInt("0x6666666666666666666666666666666666666666666666666666666666666658")
};
function m2(e) {
  const t = BigInt(10), n = BigInt(20), r = BigInt(40), i = BigInt(80), o = cs, a = e * e % o * e % o, c = Be(a, Sp, o) * a % o, d = Be(c, Jo, o) * e % o, l = Be(d, w2, o) * d % o, u = Be(l, t, o) * l % o, f = Be(u, n, o) * u % o, p = Be(f, r, o) * f % o, h = Be(p, i, o) * p % o, w = Be(h, i, o) * p % o, y = Be(w, t, o) * l % o;
  return { pow_p_5_8: Be(y, Sp, o) * e % o, b2: a };
}
function b2(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const pl = /* @__PURE__ */ BigInt("19681161376707505956807079304988542015446066515923890162744021073123829784752");
function Bw(e, t) {
  const n = cs, r = Me(t * t * t, n), i = Me(r * r * t, n), o = m2(e * i).pow_p_5_8;
  let s = Me(e * r * o, n);
  const a = Me(t * s * s, n), c = s, d = Me(s * pl, n), l = a === e, u = a === Me(-e, n), f = a === Me(-e * pl, n);
  return l && (s = c), (u || f) && (s = d), Vr(s, n) && (s = Me(-s, n)), { isValid: l || u, value: s };
}
const Jr = /* @__PURE__ */ f2(Ow, { uvRatio: Bw }), qr = Jr.Fp, v2 = Jr.Fn;
function x2(e) {
  return h2(Jr, ll, Object.assign({ adjustScalarBytes: b2, zip215: !0 }, e));
}
const ht = /* @__PURE__ */ x2({}), Ap = pl, k2 = /* @__PURE__ */ BigInt("54469307008909316920995813868745141605393597292927456921205312896311721017578"), Ep = (e) => Bw(Jo, e), S2 = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"), A2 = (e) => qr.create(oo(e) & S2);
class At extends p2 {
  // Do NOT change syntax: the following gymnastics is done,
  // because typescript strips comments, which makes bundlers disable tree-shaking.
  // prettier-ignore
  static BASE = new At(Jr.BASE);
  // prettier-ignore
  static ZERO = new At(Jr.ZERO);
  // prettier-ignore
  static Fp = qr;
  // prettier-ignore
  static Fn = v2;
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
    return new At(Jr.fromAffine(t));
  }
  assertSame(t) {
    if (!(t instanceof At))
      throw new Error("RistrettoPoint expected");
  }
  init(t) {
    return new At(t);
  }
  static fromBytes(t) {
    xn(t, 32);
    const { a: n, d: r } = Ow, i = cs, o = (S) => qr.create(S), s = A2(t);
    if (!qi(qr.toBytes(s), t) || Vr(s, i))
      throw new Error("invalid ristretto255 encoding 1");
    const a = o(s * s), c = o(Jo + n * a), d = o(Jo - n * a), l = o(c * c), u = o(d * d), f = o(n * r * l - u), { isValid: p, value: h } = Ep(o(f * u)), w = o(h * d), y = o(h * w * f);
    let m = o((s + s) * w);
    Vr(m, i) && (m = o(-m));
    const b = o(c * y), x = o(m * b);
    if (!p || Vr(x, i) || b === y2)
      throw new Error("invalid ristretto255 encoding 2");
    return new At(new Jr(m, b, Jo, x));
  }
  /**
   * Converts ristretto-encoded string to ristretto point.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-decode).
   * @param hex - Ristretto-encoded 32 bytes. Not every 32-byte string is valid ristretto encoding
   */
  static fromHex(t) {
    return At.fromBytes(du(t));
  }
  /**
   * Encodes ristretto point to Uint8Array.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-encode).
   */
  toBytes() {
    let { X: t, Y: n, Z: r, T: i } = this.ep;
    const o = cs, s = (y) => qr.create(y), a = s(s(r + n) * s(r - n)), c = s(t * n), d = s(c * c), { value: l } = Ep(s(a * d)), u = s(l * a), f = s(l * c), p = s(u * f * i);
    let h;
    if (Vr(i * p, o)) {
      let y = s(n * Ap), m = s(t * Ap);
      t = y, n = m, h = s(u * k2);
    } else
      h = f;
    Vr(t * p, o) && (n = s(-n));
    let w = s((r - n) * h);
    return Vr(w, o) && (w = s(-w)), qr.toBytes(w);
  }
  /**
   * Compares two Ristretto points.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-equals).
   */
  equals(t) {
    this.assertSame(t);
    const { X: n, Y: r } = this.ep, { X: i, Y: o } = t.ep, s = (d) => qr.create(d), a = s(n * o) === s(r * i), c = s(r * o) === s(n * i);
    return a || c;
  }
  is0() {
    return this.equals(At.ZERO);
  }
}
Object.freeze(At.BASE);
Object.freeze(At.ZERO);
Object.freeze(At.prototype);
Object.freeze(At);
class _p {
  oHash;
  iHash;
  blockLen;
  outputLen;
  canXOF = !1;
  finished = !1;
  destroyed = !1;
  constructor(t, n) {
    if (sw(t), xn(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), kn(i);
  }
  update(t) {
    return io(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    io(this), au(t, this), this.finished = !0;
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
const hl = /* @__PURE__ */ (() => {
  const e = ((t, n, r) => new _p(t, n).update(r).digest());
  return e.create = (t, n) => new _p(t, n), e;
})();
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Ip = (e, t) => (e + (e >= 0 ? t : -t) / Rw) / t;
function E2(e, t, n) {
  Za("scalar", e, ln, n);
  const [[r, i], [o, s]] = t, a = Ip(s * e, n), c = Ip(-i * e, n);
  let d = e - a * r - c * o, l = -a * i - c * s;
  const u = d < ln, f = l < ln;
  u && (d = -d), f && (l = -l);
  const p = gu(Math.ceil(wu(n) / 2)) + Pr;
  if (d < ln || d >= p || l < ln || l >= p)
    throw new Error("splitScalar (endomorphism): failed for k");
  return { k1neg: u, k1: d, k2neg: f, k2: l };
}
function yl(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function Sd(e, t) {
  Eo(e);
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return Hr(n.lowS, "lowS"), Hr(n.prehash, "prehash"), n.format !== void 0 && yl(n.format), n;
}
let _2 = class extends Error {
  constructor(t = "") {
    super(t);
  }
};
const Ft = {
  // asn.1 DER encoding utils
  Err: _2,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = Ft;
      if (Ga(e, "tag"), e < 0 || e > 255)
        throw new n("tlv.encode: wrong tag");
      if (typeof t != "string")
        throw new TypeError('"data" expected string, got type=' + typeof t);
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = ea(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? ea(i.length / 2 | 128) : "";
      return ea(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = Ft;
      t = pe(t, void 0, "DER data");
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
        for (const l of d)
          s = s << 8 | l;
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
      const { Err: t } = Ft;
      if (hu(e), e < ln)
        throw new t("integer: negative integers are not allowed");
      let n = ea(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = Ft;
      if (e.length < 1)
        throw new t("invalid signature integer: empty");
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e.length > 1 && e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return Ps(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = Ft, i = pe(e, void 0, "signature"), { v: o, l: s } = r.decode(48, i);
    if (s.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: a, l: c } = r.decode(2, o), { v: d, l } = r.decode(2, c);
    if (l.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(a), s: n.decode(d) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = Ft, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
};
Object.freeze(Ft._tlv);
Object.freeze(Ft._int);
Object.freeze(Ft);
const ln = /* @__PURE__ */ BigInt(0), Pr = /* @__PURE__ */ BigInt(1), Rw = /* @__PURE__ */ BigInt(2), ta = /* @__PURE__ */ BigInt(3), I2 = /* @__PURE__ */ BigInt(4);
function T2(e, t = {}) {
  const n = Pw("weierstrass", e, t), r = n.Fp, i = n.Fn;
  let o = n.CURVE;
  const { h: s, n: a } = o;
  Eo(t, {}, {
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
  const l = $w(r, i);
  function u() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function f(K, T, I) {
    if (d && T.is0())
      return Uint8Array.of(0);
    const { x: k, y: v } = T.toAffine(), A = r.toBytes(k);
    if (Hr(I, "isCompressed"), I) {
      u();
      const O = !r.isOdd(v);
      return Ct(Cw(O), A);
    } else
      return Ct(Uint8Array.of(4), A, r.toBytes(v));
  }
  function p(K) {
    pe(K, void 0, "Point");
    const { publicKey: T, publicKeyUncompressed: I } = l, k = K.length, v = K[0], A = K.subarray(1);
    if (d && k === 1 && v === 0)
      return { x: r.ZERO, y: r.ZERO };
    if (k === T && (v === 2 || v === 3)) {
      const O = r.fromBytes(A);
      if (!r.isValid(O))
        throw new Error("bad point: is not on curve, wrong x");
      const _ = y(O);
      let P;
      try {
        P = r.sqrt(_);
      } catch (L) {
        const M = L instanceof Error ? ": " + L.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + M);
      }
      u();
      const B = r.isOdd(P);
      return (v & 1) === 1 !== B && (P = r.neg(P)), { x: O, y: P };
    } else if (k === I && v === 4) {
      const O = r.BYTES, _ = r.fromBytes(A.subarray(0, O)), P = r.fromBytes(A.subarray(O, O * 2));
      if (!m(_, P))
        throw new Error("bad point: is not on curve");
      return { x: _, y: P };
    } else
      throw new Error(`bad point: got length ${k}, expected compressed=${T} or uncompressed=${I}`);
  }
  const h = t.toBytes === void 0 ? f : t.toBytes, w = t.fromBytes === void 0 ? p : t.fromBytes;
  function y(K) {
    const T = r.sqr(K), I = r.mul(T, K);
    return r.add(r.add(I, r.mul(K, o.a)), o.b);
  }
  function m(K, T) {
    const I = r.sqr(T), k = y(K);
    return r.eql(I, k);
  }
  if (!m(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const b = r.mul(r.pow(o.a, ta), I2), x = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(b, x)))
    throw new Error("bad curve params: a or b");
  function S(K, T, I = !1) {
    if (!r.isValid(T) || I && r.is0(T))
      throw new Error(`bad point coordinate ${K}`);
    return T;
  }
  function E(K) {
    if (!(K instanceof U))
      throw new Error("Weierstrass Point expected");
  }
  function $(K) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return E2(K, c.basises, i.ORDER);
  }
  function H(K, T, I, k, v) {
    return I = new U(r.mul(I.X, K), I.Y, I.Z), T = Ya(k, T), I = Ya(v, I), T.add(I);
  }
  class U {
    // base / generator point
    static BASE = new U(o.Gx, o.Gy, r.ONE);
    // zero / infinity / identity point
    static ZERO = new U(r.ZERO, r.ONE, r.ZERO);
    // 0, 1, 0
    // math field
    static Fp = r;
    // scalar field
    static Fn = i;
    X;
    Y;
    Z;
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    constructor(T, I, k) {
      this.X = S("x", T), this.Y = S("y", I, !0), this.Z = S("z", k), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(T) {
      const { x: I, y: k } = T || {};
      if (!T || !r.isValid(I) || !r.isValid(k))
        throw new Error("invalid affine point");
      if (T instanceof U)
        throw new Error("projective point not allowed");
      return r.is0(I) && r.is0(k) ? U.ZERO : new U(I, k, r.ONE);
    }
    static fromBytes(T) {
      const I = U.fromAffine(w(pe(T, void 0, "point")));
      return I.assertValidity(), I;
    }
    static fromHex(T) {
      return U.fromBytes(Ke(T));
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
    precompute(T = 8, I = !0) {
      return N.createCache(this, T), I || this.multiply(ta), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      const T = this;
      if (T.is0()) {
        if (t.allowInfinityPoint && r.is0(T.X) && r.eql(T.Y, r.ONE) && r.is0(T.Z))
          return;
        throw new Error("bad point: ZERO");
      }
      const { x: I, y: k } = T.toAffine();
      if (!r.isValid(I) || !r.isValid(k))
        throw new Error("bad point: x or y not field elements");
      if (!m(I, k))
        throw new Error("bad point: equation left != right");
      if (!T.isTorsionFree())
        throw new Error("bad point: not in prime-order subgroup");
    }
    hasEvenY() {
      const { y: T } = this.toAffine();
      if (!r.isOdd)
        throw new Error("Field doesn't support isOdd");
      return !r.isOdd(T);
    }
    /** Compare one point to another. */
    equals(T) {
      E(T);
      const { X: I, Y: k, Z: v } = this, { X: A, Y: O, Z: _ } = T, P = r.eql(r.mul(I, _), r.mul(A, v)), B = r.eql(r.mul(k, _), r.mul(O, v));
      return P && B;
    }
    /** Flips point to one corresponding to (x, -y) in Affine coordinates. */
    negate() {
      return new U(this.X, r.neg(this.Y), this.Z);
    }
    // Renes-Costello-Batina exception-free doubling formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 3
    // Cost: 8M + 3S + 3*a + 2*b3 + 15add.
    double() {
      const { a: T, b: I } = o, k = r.mul(I, ta), { X: v, Y: A, Z: O } = this;
      let _ = r.ZERO, P = r.ZERO, B = r.ZERO, C = r.mul(v, v), L = r.mul(A, A), M = r.mul(O, O), z = r.mul(v, A);
      return z = r.add(z, z), B = r.mul(v, O), B = r.add(B, B), _ = r.mul(T, B), P = r.mul(k, M), P = r.add(_, P), _ = r.sub(L, P), P = r.add(L, P), P = r.mul(_, P), _ = r.mul(z, _), B = r.mul(k, B), M = r.mul(T, M), z = r.sub(C, M), z = r.mul(T, z), z = r.add(z, B), B = r.add(C, C), C = r.add(B, C), C = r.add(C, M), C = r.mul(C, z), P = r.add(P, C), M = r.mul(A, O), M = r.add(M, M), C = r.mul(M, z), _ = r.sub(_, C), B = r.mul(M, L), B = r.add(B, B), B = r.add(B, B), new U(_, P, B);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(T) {
      E(T);
      const { X: I, Y: k, Z: v } = this, { X: A, Y: O, Z: _ } = T;
      let P = r.ZERO, B = r.ZERO, C = r.ZERO;
      const L = o.a, M = r.mul(o.b, ta);
      let z = r.mul(I, A), F = r.mul(k, O), j = r.mul(v, _), W = r.add(I, k), D = r.add(A, O);
      W = r.mul(W, D), D = r.add(z, F), W = r.sub(W, D), D = r.add(I, v);
      let G = r.add(A, _);
      return D = r.mul(D, G), G = r.add(z, j), D = r.sub(D, G), G = r.add(k, v), P = r.add(O, _), G = r.mul(G, P), P = r.add(F, j), G = r.sub(G, P), C = r.mul(L, D), P = r.mul(M, j), C = r.add(P, C), P = r.sub(F, C), C = r.add(F, C), B = r.mul(P, C), F = r.add(z, z), F = r.add(F, z), j = r.mul(L, j), D = r.mul(M, D), F = r.add(F, j), j = r.sub(z, j), j = r.mul(L, j), D = r.add(D, j), z = r.mul(F, D), B = r.add(B, z), z = r.mul(G, D), P = r.mul(W, P), P = r.sub(P, z), z = r.mul(W, F), C = r.mul(G, C), C = r.add(C, z), new U(P, B, C);
    }
    subtract(T) {
      return E(T), this.add(T.negate());
    }
    is0() {
      return this.equals(U.ZERO);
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
    multiply(T) {
      const { endo: I } = t;
      if (!i.isValidNot0(T))
        throw new RangeError("invalid scalar: out of range");
      let k, v;
      const A = (O) => N.cached(this, O, (_) => Xo(U, _));
      if (I) {
        const { k1neg: O, k1: _, k2neg: P, k2: B } = $(T), { p: C, f: L } = A(_), { p: M, f: z } = A(B);
        v = L.add(z), k = H(I.beta, C, M, O, P);
      } else {
        const { p: O, f: _ } = A(T);
        k = O, v = _;
      }
      return Xo(U, [k, v])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(T) {
      const { endo: I } = t, k = this, v = T;
      if (!i.isValid(v))
        throw new RangeError("invalid scalar: out of range");
      if (v === ln || k.is0())
        return U.ZERO;
      if (v === Pr)
        return k;
      if (N.hasCache(this))
        return this.multiply(v);
      if (I) {
        const { k1neg: A, k1: O, k2neg: _, k2: P } = $(v), { p1: B, p2: C } = d2(U, k, O, P);
        return H(I.beta, B, C, A, _);
      } else
        return N.unsafe(k, v);
    }
    /**
     * Converts Projective point to affine (x, y) coordinates.
     * (X, Y, Z) ∋ (x=X/Z, y=Y/Z).
     * @param invertedZ - Z^-1 (inverted zero) - optional, precomputation is useful for invertBatch
     */
    toAffine(T) {
      const I = this;
      let k = T;
      const { X: v, Y: A, Z: O } = I;
      if (r.eql(O, r.ONE))
        return { x: v, y: A };
      const _ = I.is0();
      k == null && (k = _ ? r.ONE : r.inv(O));
      const P = r.mul(v, k), B = r.mul(A, k), C = r.mul(O, k);
      if (_)
        return { x: r.ZERO, y: r.ZERO };
      if (!r.eql(C, r.ONE))
        throw new Error("invZ was invalid");
      return { x: P, y: B };
    }
    /**
     * Checks whether Point is free of torsion elements (is in prime subgroup).
     * Always torsion-free for cofactor=1 curves.
     */
    isTorsionFree() {
      const { isTorsionFree: T } = t;
      return s === Pr ? !0 : T ? T(U, this) : N.unsafe(this, a).is0();
    }
    clearCofactor() {
      const { clearCofactor: T } = t;
      return s === Pr ? this : T ? T(U, this) : this.multiplyUnsafe(s);
    }
    isSmallOrder() {
      return s === Pr ? this.is0() : this.clearCofactor().is0();
    }
    toBytes(T = !0) {
      return Hr(T, "isCompressed"), this.assertValidity(), h(U, this, T);
    }
    toHex(T = !0) {
      return q(this.toBytes(T));
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const R = i.BITS, N = new Tw(U, t.endo ? Math.ceil(R / 2) : R);
  return R >= 8 && U.BASE.precompute(8), Object.freeze(U.prototype), Object.freeze(U), U;
}
function Cw(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function $w(e, t) {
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
function P2(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes === void 0 ? pu : t.randomBytes, i = Object.assign($w(e.Fp, n), {
    seed: Math.max(Aw(n.ORDER), 16)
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
      const m = p.length;
      return h === !0 && m !== w || h === !1 && m !== y ? !1 : !!e.fromBytes(p);
    } catch {
      return !1;
    }
  }
  function a(p) {
    return p = p === void 0 ? r(i.seed) : p, Ew(pe(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, h = !0) {
    return e.BASE.multiply(n.fromBytes(p)).toBytes(h);
  }
  function d(p) {
    const { secretKey: h, publicKey: w, publicKeyUncompressed: y } = i, m = n._lengths;
    if (!fu(p))
      return;
    const b = pe(p, void 0, "key").length, x = b === w || b === y, S = b === h || !!m?.includes(b);
    if (!(x && S))
      return x;
  }
  function l(p, h, w = !0) {
    if (d(p) === !0)
      throw new Error("first arg must be private key");
    if (d(h) === !1)
      throw new Error("second arg must be public key");
    const y = n.fromBytes(p);
    return e.fromBytes(h).multiply(y).toBytes(w);
  }
  const u = {
    isValidSecretKey: o,
    isValidPublicKey: s,
    randomSecretKey: a
  }, f = bu(a, c);
  return Object.freeze(u), Object.freeze(i), Object.freeze({ getPublicKey: c, getSharedSecret: l, keygen: f, Point: e, utils: u, lengths: i });
}
function O2(e, t, n = {}) {
  const r = t;
  sw(r), Eo(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  }), n = Object.assign({}, n);
  const i = n.randomBytes === void 0 ? pu : n.randomBytes, o = n.hmac === void 0 ? (v, A) => hl(r, v, A) : n.hmac, { Fp: s, Fn: a } = e, { ORDER: c, BITS: d } = a, { keygen: l, getPublicKey: u, getSharedSecret: f, utils: p, lengths: h } = P2(e, n), w = {
    prehash: !0,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !0,
    format: "compact",
    extraEntropy: !1
  }, y = c * Rw + Pr < s.ORDER;
  function m(v) {
    const A = c >> Pr;
    return v > A;
  }
  function b(v, A) {
    if (!a.isValidNot0(A))
      throw new Error(`invalid signature ${v}: out of range 1..Point.Fn.ORDER`);
    return A;
  }
  function x() {
    if (y)
      throw new Error('"recovered" sig type is not supported for cofactor >2 curves');
  }
  function S(v, A) {
    yl(A);
    const O = h.signature, _ = A === "compact" ? O : A === "recovered" ? O + 1 : void 0;
    return pe(v, _);
  }
  class E {
    r;
    s;
    recovery;
    constructor(A, O, _) {
      if (this.r = b("r", A), this.s = b("s", O), _ != null) {
        if (x(), ![0, 1, 2, 3].includes(_))
          throw new Error("invalid recovery id");
        this.recovery = _;
      }
      Object.freeze(this);
    }
    static fromBytes(A, O = w.format) {
      S(A, O);
      let _;
      if (O === "der") {
        const { r: L, s: M } = Ft.toSig(pe(A));
        return new E(L, M);
      }
      O === "recovered" && (_ = A[0], O = "compact", A = A.subarray(1));
      const P = h.signature / 2, B = A.subarray(0, P), C = A.subarray(P, P * 2);
      return new E(a.fromBytes(B), a.fromBytes(C), _);
    }
    static fromHex(A, O) {
      return this.fromBytes(Ke(A), O);
    }
    assertRecovery() {
      const { recovery: A } = this;
      if (A == null)
        throw new Error("invalid recovery id: must be present");
      return A;
    }
    addRecoveryBit(A) {
      return new E(this.r, this.s, A);
    }
    // Unlike the top-level helper below, this method expects a digest that has
    // already been hashed to the curve's message representative.
    recoverPublicKey(A) {
      const { r: O, s: _ } = this, P = this.assertRecovery(), B = P === 2 || P === 3 ? O + c : O;
      if (!s.isValid(B))
        throw new Error("invalid recovery id: sig.r+curve.n != R.x");
      const C = s.toBytes(B), L = e.fromBytes(Ct(Cw((P & 1) === 0), C)), M = a.inv(B), z = H(pe(A, void 0, "msgHash")), F = a.create(-z * M), j = a.create(_ * M), W = e.BASE.multiplyUnsafe(F).add(L.multiplyUnsafe(j));
      if (W.is0())
        throw new Error("invalid recovery: point at infinify");
      return W.assertValidity(), W;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return m(this.s);
    }
    toBytes(A = w.format) {
      if (yl(A), A === "der")
        return Ke(Ft.hexFromSig(this));
      const { r: O, s: _ } = this, P = a.toBytes(O), B = a.toBytes(_);
      return A === "recovered" ? (x(), Ct(Uint8Array.of(this.assertRecovery()), P, B)) : Ct(P, B);
    }
    toHex(A) {
      return q(this.toBytes(A));
    }
  }
  Object.freeze(E.prototype), Object.freeze(E);
  const $ = n.bits2int === void 0 ? function(A) {
    if (A.length > 8192)
      throw new Error("input is too large");
    const O = Ps(A), _ = A.length * 8 - d;
    return _ > 0 ? O >> BigInt(_) : O;
  } : n.bits2int, H = n.bits2int_modN === void 0 ? function(A) {
    return a.create($(A));
  } : n.bits2int_modN, U = gu(d);
  function R(v) {
    return Za("num < 2^" + d, v, ln, U), a.toBytes(v);
  }
  function N(v, A) {
    return pe(v, void 0, "message"), A ? pe(r(v), void 0, "prehashed message") : v;
  }
  function K(v, A, O) {
    const { lowS: _, prehash: P, extraEntropy: B } = Sd(O, w);
    v = N(v, P);
    const C = H(v), L = a.fromBytes(A);
    if (!a.isValidNot0(L))
      throw new Error("invalid private key");
    const M = [R(L), R(C)];
    if (B != null && B !== !1) {
      const W = B === !0 ? i(h.secretKey) : B;
      M.push(pe(W, void 0, "extraEntropy"));
    }
    const z = Ct(...M), F = C;
    function j(W) {
      const D = $(W);
      if (!a.isValidNot0(D))
        return;
      const G = a.inv(D), Z = e.BASE.multiply(D).toAffine(), ae = a.create(Z.x);
      if (ae === ln)
        return;
      const se = a.create(G * a.create(F + ae * L));
      if (se === ln)
        return;
      let $e = (Z.x === ae ? 0 : 2) | Number(Z.y & Pr), gt = se;
      return _ && m(se) && (gt = a.neg(se), $e ^= 1), new E(ae, gt, y ? void 0 : $e);
    }
    return { seed: z, k2sig: j };
  }
  function T(v, A, O = {}) {
    const { seed: _, k2sig: P } = K(v, A, O);
    return Q1(r.outputLen, a.BYTES, o)(_, P).toBytes(O.format);
  }
  function I(v, A, O, _ = {}) {
    const { lowS: P, prehash: B, format: C } = Sd(_, w);
    if (O = pe(O, void 0, "publicKey"), A = N(A, B), !fu(v)) {
      const L = v instanceof E ? ", use sig.toBytes()" : "";
      throw new Error("verify expects Uint8Array signature" + L);
    }
    S(v, C);
    try {
      const L = E.fromBytes(v, C), M = e.fromBytes(O);
      if (P && L.hasHighS())
        return !1;
      const { r: z, s: F } = L, j = H(A), W = a.inv(F), D = a.create(j * W), G = a.create(z * W), Z = e.BASE.multiplyUnsafe(D).add(M.multiplyUnsafe(G));
      return Z.is0() ? !1 : a.create(Z.x) === z;
    } catch {
      return !1;
    }
  }
  function k(v, A, O = {}) {
    const { prehash: _ } = Sd(O, w);
    return A = N(A, _), E.fromBytes(v, "recovered").recoverPublicKey(A).toBytes();
  }
  return Object.freeze({
    keygen: l,
    getPublicKey: u,
    getSharedSecret: f,
    utils: p,
    lengths: h,
    Point: e,
    sign: T,
    verify: I,
    recoverPublicKey: k,
    Signature: E,
    hash: r
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Kc = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, B2 = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, R2 = /* @__PURE__ */ BigInt(0), wl = /* @__PURE__ */ BigInt(2);
function C2(e) {
  const t = Kc.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), s = BigInt(23), a = BigInt(44), c = BigInt(88), d = e * e * e % t, l = d * d * e % t, u = Be(l, n, t) * l % t, f = Be(u, n, t) * l % t, p = Be(f, wl, t) * d % t, h = Be(p, i, t) * p % t, w = Be(h, o, t) * h % t, y = Be(w, a, t) * w % t, m = Be(y, c, t) * y % t, b = Be(m, a, t) * w % t, x = Be(b, n, t) * l % t, S = Be(x, s, t) * h % t, E = Be(S, r, t) * d % t, $ = Be(E, wl, t);
  if (!Xa.eql(Xa.sqr($), e))
    throw new Error("Cannot find square root");
  return $;
}
const Xa = Dc(Kc.p, { sqrt: C2 }), mi = /* @__PURE__ */ T2(Kc, {
  Fp: Xa,
  endo: B2
}), he = /* @__PURE__ */ O2(mi, ne), Tp = {};
function Ja(e, ...t) {
  let n = Tp[e];
  if (n === void 0) {
    const r = ne(X1(e));
    n = Ct(r, r), Tp[e] = n;
  }
  return ne(Ct(n, ...t));
}
const Fc = (e) => e.toBytes(!0).slice(1), jc = (e) => e % wl === R2;
function Uw(e) {
  const { Fn: t, BASE: n } = mi, r = t.fromBytes(e), i = n.multiply(r);
  return { scalar: jc(i.y) ? r : t.neg(r), bytes: Fc(i) };
}
function Hw(e) {
  const t = Xa;
  if (!t.isValidNot0(e))
    throw new Error("invalid x: Fail if x ≥ p");
  const n = t.create(e * e), r = t.create(n * e + BigInt(7));
  let i = t.sqrt(r);
  jc(i) || (i = t.neg(i));
  const o = mi.fromAffine({ x: e, y: i });
  return o.assertValidity(), o;
}
const Wi = Ps;
function Lw(...e) {
  return mi.Fn.create(Wi(Ja("BIP0340/challenge", ...e)));
}
function Pp(e) {
  return Uw(e).bytes;
}
function $2(e, t, n = lu(32)) {
  const { Fn: r, BASE: i } = mi, o = pe(e, void 0, "message"), { bytes: s, scalar: a } = Uw(t), c = pe(n, 32, "auxRand"), d = r.toBytes(a ^ Wi(Ja("BIP0340/aux", c))), l = Ja("BIP0340/nonce", d, s, o), u = r.create(Wi(l));
  if (u === 0n)
    throw new Error("sign failed: k is zero");
  const f = i.multiply(u), p = jc(f.y) ? u : r.neg(u), h = Fc(f), w = Lw(h, s, o), y = new Uint8Array(64);
  if (y.set(h, 0), y.set(r.toBytes(r.create(p + w * a)), 32), !Nw(y, o, s))
    throw new Error("sign: Invalid signature produced");
  return y;
}
function Nw(e, t, n) {
  const { Fp: r, Fn: i, BASE: o } = mi, s = pe(e, 64, "signature"), a = pe(t, void 0, "message"), c = pe(n, 32, "publicKey");
  try {
    const d = Hw(Wi(c)), l = Wi(s.subarray(0, 32));
    if (!r.isValidNot0(l))
      return !1;
    const u = Wi(s.subarray(32, 64));
    if (!i.isValidNot0(u))
      return !1;
    const f = Lw(i.toBytes(l), Fc(d), a), p = o.multiplyUnsafe(u).add(d.multiplyUnsafe(i.neg(f))), { x: h, y: w } = p.toAffine();
    return !(p.is0() || !jc(w) || h !== l);
  } catch {
    return !1;
  }
}
const kr = /* @__PURE__ */ (() => {
  const n = (r) => (r = r === void 0 ? lu(48) : r, Ew(r, Kc.n));
  return Object.freeze({
    keygen: bu(n, Pp),
    getPublicKey: Pp,
    sign: $2,
    verify: Nw,
    Point: mi,
    utils: Object.freeze({
      randomSecretKey: n,
      taggedHash: Ja,
      lift_x: Hw,
      pointToBytes: Fc
    }),
    lengths: Object.freeze({
      secretKey: 32,
      publicKey: 32,
      publicKeyHasPrefix: !1,
      signature: 64,
      seed: 48
    })
  });
})(), U2 = /* @__PURE__ */ Uint8Array.from([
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
]), zw = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), H2 = zw.map((e) => (9 * e + 5) % 16), Mw = /* @__PURE__ */ (() => {
  const n = [[zw], [H2]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => U2[o]));
  return n;
})(), Dw = Mw[0], Kw = Mw[1], Fw = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), L2 = /* @__PURE__ */ Dw.map((e, t) => e.map((n) => Fw[t][n])), N2 = /* @__PURE__ */ Kw.map((e, t) => e.map((n) => Fw[t][n])), z2 = /* @__PURE__ */ Uint32Array.from([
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
function Op(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const na = /* @__PURE__ */ new Uint32Array(16);
class D2 extends uu {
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
      na[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, s = o, a = this.h2 | 0, c = a, d = this.h3 | 0, l = d, u = this.h4 | 0, f = u;
    for (let p = 0; p < 5; p++) {
      const h = 4 - p, w = z2[p], y = M2[p], m = Dw[p], b = Kw[p], x = L2[p], S = N2[p];
      for (let E = 0; E < 16; E++) {
        const $ = Ys(r + Op(p, o, a, d) + na[m[E]] + w, x[E]) + u | 0;
        r = u, u = d, d = Ys(a, 10) | 0, a = o, o = $;
      }
      for (let E = 0; E < 16; E++) {
        const $ = Ys(i + Op(h, s, c, l) + na[b[E]] + y, S[E]) + f | 0;
        i = f, f = l, l = Ys(c, 10) | 0, c = s, s = $;
      }
    }
    this.set(this.h1 + a + l | 0, this.h2 + d + f | 0, this.h3 + u + i | 0, this.h4 + r + s | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    kn(na);
  }
  destroy() {
    this.destroyed = !0, kn(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const vu = /* @__PURE__ */ Mc(() => new D2()), K2 = BigInt(0), Uo = BigInt(1), F2 = BigInt(2), j2 = BigInt(7), V2 = BigInt(256), q2 = BigInt(113), jw = [], Vw = [], qw = [];
for (let e = 0, t = Uo, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], jw.push(2 * (5 * r + n)), Vw.push((e + 1) * (e + 2) / 2 % 64);
  let i = K2;
  for (let o = 0; o < 7; o++)
    t = (t << Uo ^ (t >> j2) * q2) % V2, t & F2 && (i ^= Uo << (Uo << BigInt(o)) - Uo);
  qw.push(i);
}
const Ww = dw(qw, !0), W2 = Ww[0], G2 = Ww[1], Bp = (e, t, n) => n > 32 ? H1(e, t, n) : $1(e, t, n), Rp = (e, t, n) => n > 32 ? L1(e, t, n) : U1(e, t, n);
function Z2(e, t = 24) {
  if (vn(t, "rounds"), t < 1 || t > 24)
    throw new Error('"rounds" expected integer 1..24');
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let s = 0; s < 10; s++)
      n[s] = e[s] ^ e[s + 10] ^ e[s + 20] ^ e[s + 30] ^ e[s + 40];
    for (let s = 0; s < 10; s += 2) {
      const a = (s + 8) % 10, c = (s + 2) % 10, d = n[c], l = n[c + 1], u = Bp(d, l, 1) ^ n[a], f = Rp(d, l, 1) ^ n[a + 1];
      for (let p = 0; p < 50; p += 10)
        e[s + p] ^= u, e[s + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let s = 0; s < 24; s++) {
      const a = Vw[s], c = Bp(i, o, a), d = Rp(i, o, a), l = jw[s];
      i = e[l], o = e[l + 1], e[l] = c, e[l + 1] = d;
    }
    for (let s = 0; s < 50; s += 10) {
      const a = e[s], c = e[s + 1], d = e[s + 2], l = e[s + 3];
      e[s] ^= ~e[s + 2] & e[s + 4], e[s + 1] ^= ~e[s + 3] & e[s + 5], e[s + 2] ^= ~e[s + 4] & e[s + 6], e[s + 3] ^= ~e[s + 5] & e[s + 7], e[s + 4] ^= ~e[s + 6] & e[s + 8], e[s + 5] ^= ~e[s + 7] & e[s + 9], e[s + 6] ^= ~e[s + 8] & a, e[s + 7] ^= ~e[s + 9] & c, e[s + 8] ^= ~a & d, e[s + 9] ^= ~c & l;
    }
    e[0] ^= W2[r], e[1] ^= G2[r];
  }
  kn(n);
}
let Y2 = class Gw {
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
    if (this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.canXOF = i, this.rounds = o, vn(r, "outputLen"), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = E1(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    up(this.state32), Z2(this.state32, this.rounds), up(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    io(this), xn(t);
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
    io(this, !1), xn(t), this.finish();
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
    return vn(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (au(t, this), this.finished)
      throw new Error("digest() was already called");
    this.writeInto(t.subarray(0, this.outputLen)), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.outputLen);
    return this.digestInto(t), t;
  }
  destroy() {
    this.destroyed = !0, kn(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: s } = this;
    return t ||= new Gw(n, r, i, s, o), t.blockLen = n, t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = s, t.canXOF = this.canXOF, t.destroyed = this.destroyed, t;
  }
};
const X2 = (e, t, n, r = {}) => Mc(() => new Y2(t, e, n), r), Qa = /* @__PURE__ */ X2(1, 136, 32), J2 = 1024 * 1024, Zw = Object.getPrototypeOf(Uint8Array.prototype), Q2 = Object.getOwnPropertyDescriptor(Zw, Symbol.toStringTag).get, ek = Object.getOwnPropertyDescriptor(Zw, "byteLength").get, tk = Uint8Array.prototype.set;
function Yw(e) {
  if (!Number.isSafeInteger(e) || e < 0) throw new Error("exact message byte length is invalid");
  if (e > J2) throw new Error("exact message exceeds the 1 MiB decoded limit");
}
function Xw(e) {
  const t = e.startsWith("0x") ? 2 : 0;
  Yw(Math.ceil((e.length - t) / 2));
}
function xu(e) {
  if (typeof e == "string")
    return Xw(e), Ke(e.startsWith("0x") ? e.slice(2) : e);
  if (Q2.call(e) !== "Uint8Array") throw new TypeError("exact message must be hex or Uint8Array");
  const t = ek.call(e);
  Yw(t);
  const n = new Uint8Array(t);
  return tk.call(n, e), n;
}
const Pi = typeof globalThis == "object" && "crypto" in globalThis ? globalThis.crypto : void 0;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function Vc(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function gl(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function Et(e, ...t) {
  if (!Vc(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Jw(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  gl(e.outputLen), gl(e.blockLen);
}
function ec(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function nk(e, t) {
  Et(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function Lr(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Gi(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function on(e, t) {
  return e << 32 - t | e >>> t;
}
function ra(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const Qw = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", rk = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function ci(e) {
  if (Et(e), Qw)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += rk[e[n]];
  return t;
}
const On = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function Cp(e) {
  if (e >= On._0 && e <= On._9)
    return e - On._0;
  if (e >= On.A && e <= On.F)
    return e - (On.A - 10);
  if (e >= On.a && e <= On.f)
    return e - (On.a - 10);
}
function ds(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (Qw)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const s = Cp(e.charCodeAt(o)), a = Cp(e.charCodeAt(o + 1));
    if (s === void 0 || a === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = s * 16 + a;
  }
  return r;
}
function eg(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function ku(e) {
  return typeof e == "string" && (e = eg(e)), Et(e), e;
}
function Bt(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    Et(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
let tg = class {
};
function Su(e) {
  const t = (r) => e().update(ku(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
function ng(e = 32) {
  if (Pi && typeof Pi.getRandomValues == "function")
    return Pi.getRandomValues(new Uint8Array(e));
  if (Pi && typeof Pi.randomBytes == "function")
    return Uint8Array.from(Pi.randomBytes(e));
  throw new Error("crypto.getRandomValues must be defined");
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Au = /* @__PURE__ */ BigInt(0), ml = /* @__PURE__ */ BigInt(1);
function tc(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}"`;
    throw new Error(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function Qr(e, t, n = "") {
  const r = Vc(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const s = n && `"${n}" `, a = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(s + "expected Uint8Array" + a + ", got " + c);
  }
  return e;
}
function ia(e) {
  const t = e.toString(16);
  return t.length & 1 ? "0" + t : t;
}
function rg(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  return e === "" ? Au : BigInt("0x" + e);
}
function qc(e) {
  return rg(ci(e));
}
function ig(e) {
  return Et(e), rg(ci(Uint8Array.from(e).reverse()));
}
function Eu(e, t) {
  return ds(e.toString(16).padStart(t * 2, "0"));
}
function og(e, t) {
  return Eu(e, t).reverse();
}
function mt(e, t, n) {
  let r;
  if (typeof t == "string")
    try {
      r = ds(t);
    } catch (i) {
      throw new Error(e + " must be hex string or Uint8Array, cause: " + i);
    }
  else if (Vc(t))
    r = Uint8Array.from(t);
  else
    throw new Error(e + " must be hex string or Uint8Array");
  return r.length, r;
}
const Ad = (e) => typeof e == "bigint" && Au <= e;
function ik(e, t, n) {
  return Ad(e) && Ad(t) && Ad(n) && t <= e && e < n;
}
function ok(e, t, n, r) {
  if (!ik(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function sg(e) {
  let t;
  for (t = 0; e > Au; e >>= ml, t += 1)
    ;
  return t;
}
const Os = (e) => (ml << BigInt(e)) - ml;
function sk(e, t, n) {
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
  }, d = (...p) => n(s, o, ...p), l = (p = r(0)) => {
    s = d(i(0), p), o = d(), p.length !== 0 && (s = d(i(1), p), o = d());
  }, u = () => {
    if (a++ >= 1e3)
      throw new Error("drbg: tried 1000 values");
    let p = 0;
    const h = [];
    for (; p < t; ) {
      o = d();
      const w = o.slice();
      h.push(w), p += o.length;
    }
    return Bt(...h);
  };
  return (p, h) => {
    c(), l(p);
    let w;
    for (; !(w = h(u())); )
      l();
    return c(), w;
  };
}
function _u(e, t, n = {}) {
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
function $p(e) {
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
const vt = BigInt(0), yt = BigInt(1), ei = /* @__PURE__ */ BigInt(2), ag = /* @__PURE__ */ BigInt(3), cg = /* @__PURE__ */ BigInt(4), dg = /* @__PURE__ */ BigInt(5), ak = /* @__PURE__ */ BigInt(7), lg = /* @__PURE__ */ BigInt(8), ck = /* @__PURE__ */ BigInt(9), ug = /* @__PURE__ */ BigInt(16);
function Ot(e, t) {
  const n = e % t;
  return n >= vt ? n : t + n;
}
function It(e, t, n) {
  let r = e;
  for (; t-- > vt; )
    r *= r, r %= n;
  return r;
}
function Up(e, t) {
  if (e === vt)
    throw new Error("invert: expected non-zero number");
  if (t <= vt)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = Ot(e, t), r = t, i = vt, o = yt;
  for (; n !== vt; ) {
    const a = r / n, c = r % n, d = i - o * a;
    r = n, n = c, i = o, o = d;
  }
  if (r !== yt)
    throw new Error("invert: does not exist");
  return Ot(i, t);
}
function Iu(e, t, n) {
  if (!e.eql(e.sqr(t), n))
    throw new Error("Cannot find square root");
}
function fg(e, t) {
  const n = (e.ORDER + yt) / cg, r = e.pow(t, n);
  return Iu(e, r, t), r;
}
function dk(e, t) {
  const n = (e.ORDER - dg) / lg, r = e.mul(t, ei), i = e.pow(r, n), o = e.mul(t, i), s = e.mul(e.mul(o, ei), i), a = e.mul(o, e.sub(s, e.ONE));
  return Iu(e, a, t), a;
}
function lk(e) {
  const t = Bs(e), n = pg(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), s = (e + ak) / ug;
  return (a, c) => {
    let d = a.pow(c, s), l = a.mul(d, r);
    const u = a.mul(d, i), f = a.mul(d, o), p = a.eql(a.sqr(l), c), h = a.eql(a.sqr(u), c);
    d = a.cmov(d, l, p), l = a.cmov(f, u, h);
    const w = a.eql(a.sqr(l), c), y = a.cmov(d, l, w);
    return Iu(a, y, c), y;
  };
}
function pg(e) {
  if (e < ag)
    throw new Error("sqrt is not defined for small field");
  let t = e - yt, n = 0;
  for (; t % ei === vt; )
    t /= ei, n++;
  let r = ei;
  const i = Bs(e);
  for (; Hp(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return fg;
  let o = i.pow(r, t);
  const s = (t + yt) / ei;
  return function(c, d) {
    if (c.is0(d))
      return d;
    if (Hp(c, d) !== 1)
      throw new Error("Cannot find square root");
    let l = n, u = c.mul(c.ONE, o), f = c.pow(d, t), p = c.pow(d, s);
    for (; !c.eql(f, c.ONE); ) {
      if (c.is0(f))
        return c.ZERO;
      let h = 1, w = c.sqr(f);
      for (; !c.eql(w, c.ONE); )
        if (h++, w = c.sqr(w), h === l)
          throw new Error("Cannot find square root");
      const y = yt << BigInt(l - h - 1), m = c.pow(u, y);
      l = h, u = c.sqr(m), f = c.mul(f, u), p = c.mul(p, m);
    }
    return p;
  };
}
function uk(e) {
  return e % cg === ag ? fg : e % lg === dg ? dk : e % ug === ck ? lk(e) : pg(e);
}
const fk = [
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
function pk(e) {
  const t = {
    ORDER: "bigint",
    MASK: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = fk.reduce((r, i) => (r[i] = "function", r), t);
  return _u(e, n), e;
}
function hk(e, t, n) {
  if (n < vt)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === vt)
    return e.ONE;
  if (n === yt)
    return t;
  let r = e.ONE, i = t;
  for (; n > vt; )
    n & yt && (r = e.mul(r, i)), i = e.sqr(i), n >>= yt;
  return r;
}
function hg(e, t, n = !1) {
  const r = new Array(t.length).fill(n ? e.ZERO : void 0), i = t.reduce((s, a, c) => e.is0(a) ? s : (r[c] = s, e.mul(s, a)), e.ONE), o = e.inv(i);
  return t.reduceRight((s, a, c) => e.is0(a) ? s : (r[c] = e.mul(s, r[c]), e.mul(s, a)), o), r;
}
function Hp(e, t) {
  const n = (e.ORDER - yt) / ei, r = e.pow(t, n), i = e.eql(r, e.ONE), o = e.eql(r, e.ZERO), s = e.eql(r, e.neg(e.ONE));
  if (!i && !o && !s)
    throw new Error("invalid Legendre symbol result");
  return i ? 1 : o ? 0 : -1;
}
function yg(e, t) {
  t !== void 0 && gl(t);
  const n = t !== void 0 ? t : e.toString(2).length, r = Math.ceil(n / 8);
  return { nBitLength: n, nByteLength: r };
}
function Bs(e, t, n = !1, r = {}) {
  if (e <= vt)
    throw new Error("invalid field: expected ORDER > 0, got " + e);
  let i, o, s = !1, a;
  if (typeof t == "object" && t != null) {
    if (r.sqrt || n)
      throw new Error("cannot specify opts in two arguments");
    const f = t;
    f.BITS && (i = f.BITS), f.sqrt && (o = f.sqrt), typeof f.isLE == "boolean" && (n = f.isLE), typeof f.modFromBytes == "boolean" && (s = f.modFromBytes), a = f.allowedLengths;
  } else
    typeof t == "number" && (i = t), r.sqrt && (o = r.sqrt);
  const { nBitLength: c, nByteLength: d } = yg(e, i);
  if (d > 2048)
    throw new Error("invalid field: expected ORDER of <= 2048 bytes");
  let l;
  const u = Object.freeze({
    ORDER: e,
    isLE: n,
    BITS: c,
    BYTES: d,
    MASK: Os(c),
    ZERO: vt,
    ONE: yt,
    allowedLengths: a,
    create: (f) => Ot(f, e),
    isValid: (f) => {
      if (typeof f != "bigint")
        throw new Error("invalid field element: expected bigint, got " + typeof f);
      return vt <= f && f < e;
    },
    is0: (f) => f === vt,
    // is valid and invertible
    isValidNot0: (f) => !u.is0(f) && u.isValid(f),
    isOdd: (f) => (f & yt) === yt,
    neg: (f) => Ot(-f, e),
    eql: (f, p) => f === p,
    sqr: (f) => Ot(f * f, e),
    add: (f, p) => Ot(f + p, e),
    sub: (f, p) => Ot(f - p, e),
    mul: (f, p) => Ot(f * p, e),
    pow: (f, p) => hk(u, f, p),
    div: (f, p) => Ot(f * Up(p, e), e),
    // Same as above, but doesn't normalize
    sqrN: (f) => f * f,
    addN: (f, p) => f + p,
    subN: (f, p) => f - p,
    mulN: (f, p) => f * p,
    inv: (f) => Up(f, e),
    sqrt: o || ((f) => (l || (l = uk(e)), l(u, f))),
    toBytes: (f) => n ? og(f, d) : Eu(f, d),
    fromBytes: (f, p = !0) => {
      if (a) {
        if (!a.includes(f.length) || f.length > d)
          throw new Error("Field.fromBytes: expected " + a + " bytes, got " + f.length);
        const w = new Uint8Array(d);
        w.set(f, n ? 0 : w.length - f.length), f = w;
      }
      if (f.length !== d)
        throw new Error("Field.fromBytes: expected " + d + " bytes, got " + f.length);
      let h = n ? ig(f) : qc(f);
      if (s && (h = Ot(h, e)), !p && !u.isValid(h))
        throw new Error("invalid field element: outside of range 0..ORDER");
      return h;
    },
    // TODO: we don't need it here, move out to separate fn
    invertBatch: (f) => hg(u, f),
    // We can't move this out because Fp6, Fp12 implement it
    // and it's unclear what to return in there.
    cmov: (f, p, h) => h ? p : f
  });
  return Object.freeze(u);
}
function wg(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  const t = e.toString(2).length;
  return Math.ceil(t / 8);
}
function gg(e) {
  const t = wg(e);
  return t + Math.ceil(t / 2);
}
function yk(e, t, n = !1) {
  const r = e.length, i = wg(t), o = gg(t);
  if (r < 16 || r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const s = n ? ig(e) : qc(e), a = Ot(s, t - yt) + yt;
  return n ? og(a, i) : Eu(a, i);
}
function wk(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, d = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + d, a, r);
}
function gk(e, t, n) {
  return e & t ^ ~e & n;
}
function mk(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Tu = class extends tg {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Gi(this.buffer);
  }
  update(t) {
    ec(this), t = ku(t), Et(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Gi(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    ec(this), nk(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, Lr(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    wk(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Gi(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      a.setUint32(4 * u, l[u], o);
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
const fr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), nt = /* @__PURE__ */ Uint32Array.from([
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
]), oa = /* @__PURE__ */ BigInt(2 ** 32 - 1), Lp = /* @__PURE__ */ BigInt(32);
function bk(e, t = !1) {
  return t ? { h: Number(e & oa), l: Number(e >> Lp & oa) } : { h: Number(e >> Lp & oa) | 0, l: Number(e & oa) | 0 };
}
function vk(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = bk(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const Np = (e, t, n) => e >>> n, zp = (e, t, n) => e << 32 - n | t >>> n, Oi = (e, t, n) => e >>> n | t << 32 - n, Bi = (e, t, n) => e << 32 - n | t >>> n, sa = (e, t, n) => e << 64 - n | t >>> n - 32, aa = (e, t, n) => e >>> n - 32 | t << 64 - n;
function Bn(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const xk = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), kk = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, Sk = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), Ak = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, Ek = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), _k = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, Ik = /* @__PURE__ */ Uint32Array.from([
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
]), pr = /* @__PURE__ */ new Uint32Array(64);
let Tk = class extends Tu {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = fr[0] | 0, this.B = fr[1] | 0, this.C = fr[2] | 0, this.D = fr[3] | 0, this.E = fr[4] | 0, this.F = fr[5] | 0, this.G = fr[6] | 0, this.H = fr[7] | 0;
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
      pr[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = pr[u - 15], p = pr[u - 2], h = on(f, 7) ^ on(f, 18) ^ f >>> 3, w = on(p, 17) ^ on(p, 19) ^ p >>> 10;
      pr[u] = w + pr[u - 7] + h + pr[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = on(a, 6) ^ on(a, 11) ^ on(a, 25), p = l + f + gk(a, c, d) + Ik[u] + pr[u] | 0, w = (on(r, 2) ^ on(r, 13) ^ on(r, 22)) + mk(r, i, o) | 0;
      l = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, s, a, c, d, l);
  }
  roundClean() {
    Lr(pr);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), Lr(this.buffer);
  }
};
const mg = vk([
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
].map((e) => BigInt(e))), Pk = mg[0], Ok = mg[1], hr = /* @__PURE__ */ new Uint32Array(80), yr = /* @__PURE__ */ new Uint32Array(80);
let Bk = class extends Tu {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = nt[0] | 0, this.Al = nt[1] | 0, this.Bh = nt[2] | 0, this.Bl = nt[3] | 0, this.Ch = nt[4] | 0, this.Cl = nt[5] | 0, this.Dh = nt[6] | 0, this.Dl = nt[7] | 0, this.Eh = nt[8] | 0, this.El = nt[9] | 0, this.Fh = nt[10] | 0, this.Fl = nt[11] | 0, this.Gh = nt[12] | 0, this.Gl = nt[13] | 0, this.Hh = nt[14] | 0, this.Hl = nt[15] | 0;
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: s, Dh: a, Dl: c, Eh: d, El: l, Fh: u, Fl: f, Gh: p, Gl: h, Hh: w, Hl: y } = this;
    return [t, n, r, i, o, s, a, c, d, l, u, f, p, h, w, y];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c, d, l, u, f, p, h, w, y) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = s | 0, this.Dh = a | 0, this.Dl = c | 0, this.Eh = d | 0, this.El = l | 0, this.Fh = u | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = h | 0, this.Hh = w | 0, this.Hl = y | 0;
  }
  process(t, n) {
    for (let x = 0; x < 16; x++, n += 4)
      hr[x] = t.getUint32(n), yr[x] = t.getUint32(n += 4);
    for (let x = 16; x < 80; x++) {
      const S = hr[x - 15] | 0, E = yr[x - 15] | 0, $ = Oi(S, E, 1) ^ Oi(S, E, 8) ^ Np(S, E, 7), H = Bi(S, E, 1) ^ Bi(S, E, 8) ^ zp(S, E, 7), U = hr[x - 2] | 0, R = yr[x - 2] | 0, N = Oi(U, R, 19) ^ sa(U, R, 61) ^ Np(U, R, 6), K = Bi(U, R, 19) ^ aa(U, R, 61) ^ zp(U, R, 6), T = Sk(H, K, yr[x - 7], yr[x - 16]), I = Ak(T, $, N, hr[x - 7], hr[x - 16]);
      hr[x] = I | 0, yr[x] = T | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: d, Dl: l, Eh: u, El: f, Fh: p, Fl: h, Gh: w, Gl: y, Hh: m, Hl: b } = this;
    for (let x = 0; x < 80; x++) {
      const S = Oi(u, f, 14) ^ Oi(u, f, 18) ^ sa(u, f, 41), E = Bi(u, f, 14) ^ Bi(u, f, 18) ^ aa(u, f, 41), $ = u & p ^ ~u & w, H = f & h ^ ~f & y, U = Ek(b, E, H, Ok[x], yr[x]), R = _k(U, m, S, $, Pk[x], hr[x]), N = U | 0, K = Oi(r, i, 28) ^ sa(r, i, 34) ^ sa(r, i, 39), T = Bi(r, i, 28) ^ aa(r, i, 34) ^ aa(r, i, 39), I = r & o ^ r & a ^ o & a, k = i & s ^ i & c ^ s & c;
      m = w | 0, b = y | 0, w = p | 0, y = h | 0, p = u | 0, h = f | 0, { h: u, l: f } = Bn(d | 0, l | 0, R | 0, N | 0), d = a | 0, l = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const v = xk(N, T, k);
      r = kk(v, R, K, I), i = v | 0;
    }
    ({ h: r, l: i } = Bn(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = Bn(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = Bn(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: d, l } = Bn(this.Dh | 0, this.Dl | 0, d | 0, l | 0), { h: u, l: f } = Bn(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: h } = Bn(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: w, l: y } = Bn(this.Gh | 0, this.Gl | 0, w | 0, y | 0), { h: m, l: b } = Bn(this.Hh | 0, this.Hl | 0, m | 0, b | 0), this.set(r, i, o, s, a, c, d, l, u, f, p, h, w, y, m, b);
  }
  roundClean() {
    Lr(hr, yr);
  }
  destroy() {
    Lr(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
};
const Pu = /* @__PURE__ */ Su(() => new Tk()), Mp = /* @__PURE__ */ Su(() => new Bk());
let bg = class extends tg {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, Jw(t);
    const r = ku(n);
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
    this.oHash.update(o), Lr(o);
  }
  update(t) {
    return ec(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    ec(this), Et(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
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
const nc = (e, t, n) => new bg(e, t).update(n).digest();
nc.create = (e, t) => new bg(e, t);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ao = BigInt(0), ti = BigInt(1);
function rc(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function Ed(e, t) {
  const n = hg(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function vg(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function _d(e, t) {
  vg(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = Os(e), s = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: s };
}
function Dp(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: s } = n;
  let a = Number(e & i), c = e >> s;
  a > r && (a -= o, c += ti);
  const d = t * r, l = d + Math.abs(a) - 1, u = a === 0, f = a < 0, p = t % 2 !== 0;
  return { nextN: c, offset: l, isZero: u, isNeg: f, isNegF: p, offsetF: d };
}
function Rk(e, t) {
  if (!Array.isArray(e))
    throw new Error("array expected");
  e.forEach((n, r) => {
    if (!(n instanceof t))
      throw new Error("invalid point at index " + r);
  });
}
function Ck(e, t) {
  if (!Array.isArray(e))
    throw new Error("array of scalars expected");
  e.forEach((n, r) => {
    if (!t.isValid(n))
      throw new Error("invalid scalar at index " + r);
  });
}
const Id = /* @__PURE__ */ new WeakMap(), xg = /* @__PURE__ */ new WeakMap();
function Td(e) {
  return xg.get(e) || 1;
}
function Kp(e) {
  if (e !== ao)
    throw new Error("invalid wNAF");
}
class $k {
  // Parametrized with a given Point class (not individual point)
  constructor(t, n) {
    this.BASE = t.BASE, this.ZERO = t.ZERO, this.Fn = t.Fn, this.bits = n;
  }
  // non-const time multiplication ladder
  _unsafeLadder(t, n, r = this.ZERO) {
    let i = t;
    for (; n > ao; )
      n & ti && (r = r.add(i)), i = i.double(), n >>= ti;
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
    const { windows: r, windowSize: i } = _d(n, this.bits), o = [];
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
    const s = _d(t, this.bits);
    for (let a = 0; a < s.windows; a++) {
      const { nextN: c, offset: d, isZero: l, isNeg: u, isNegF: f, offsetF: p } = Dp(r, a, s);
      r = c, l ? o = o.add(rc(f, n[p])) : i = i.add(rc(u, n[d]));
    }
    return Kp(r), { p: i, f: o };
  }
  /**
   * Implements ec unsafe (non const-time) multiplication using precomputed tables and w-ary non-adjacent form.
   * @param acc accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = _d(t, this.bits);
    for (let s = 0; s < o.windows && r !== ao; s++) {
      const { nextN: a, offset: c, isZero: d, isNeg: l } = Dp(r, s, o);
      if (r = a, !d) {
        const u = n[c];
        i = i.add(l ? u.negate() : u);
      }
    }
    return Kp(r), i;
  }
  getPrecomputes(t, n, r) {
    let i = Id.get(n);
    return i || (i = this.precomputeWindow(n, t), t !== 1 && (typeof r == "function" && (i = r(i)), Id.set(n, i))), i;
  }
  cached(t, n, r) {
    const i = Td(t);
    return this.wNAF(i, this.getPrecomputes(i, t, r), n);
  }
  unsafe(t, n, r, i) {
    const o = Td(t);
    return o === 1 ? this._unsafeLadder(t, n, i) : this.wNAFUnsafe(o, this.getPrecomputes(o, t, r), n, i);
  }
  // We calculate precomputes for elliptic curve point multiplication
  // using windowed method. This specifies window size and
  // stores precomputed values. Usually only base point would be precomputed.
  createCache(t, n) {
    vg(n, this.bits), xg.set(t, n), Id.delete(t);
  }
  hasCache(t) {
    return Td(t) !== 1;
  }
}
function Uk(e, t, n, r) {
  let i = t, o = e.ZERO, s = e.ZERO;
  for (; n > ao || r > ao; )
    n & ti && (o = o.add(i)), r & ti && (s = s.add(i)), i = i.double(), n >>= ti, r >>= ti;
  return { p1: o, p2: s };
}
function Hk(e, t, n, r) {
  Rk(n, e), Ck(r, t);
  const i = n.length, o = r.length;
  if (i !== o)
    throw new Error("arrays of points and scalars must have equal length");
  const s = e.ZERO, a = sg(BigInt(i));
  let c = 1;
  a > 12 ? c = a - 3 : a > 4 ? c = a - 2 : a > 0 && (c = 2);
  const d = Os(c), l = new Array(Number(d) + 1).fill(s), u = Math.floor((t.BITS - 1) / c) * c;
  let f = s;
  for (let p = u; p >= 0; p -= c) {
    l.fill(s);
    for (let w = 0; w < o; w++) {
      const y = r[w], m = Number(y >> BigInt(p) & d);
      l[m] = l[m].add(n[w]);
    }
    let h = s;
    for (let w = l.length - 1, y = s; w > 0; w--)
      y = y.add(l[w]), h = h.add(y);
    if (f = f.add(h), p !== 0)
      for (let w = 0; w < c; w++)
        f = f.double();
  }
  return f;
}
function Fp(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return pk(t), t;
  } else
    return Bs(e, { isLE: n });
}
function Lk(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const d = t[c];
    if (!(typeof d == "bigint" && d > ao))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = Fp(t.p, n.Fp, r), o = Fp(t.n, n.Fn, r), a = ["Gx", "Gy", "a", "b"];
  for (const c of a)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const jp = (e, t) => (e + (e >= 0 ? t : -t) / kg) / t;
function Nk(e, t, n) {
  const [[r, i], [o, s]] = t, a = jp(s * e, n), c = jp(-i * e, n);
  let d = e - a * r - c * o, l = -a * i - c * s;
  const u = d < Dn, f = l < Dn;
  u && (d = -d), f && (l = -l);
  const p = Os(Math.ceil(sg(n) / 2)) + Zi;
  if (d < Dn || d >= p || l < Dn || l >= p)
    throw new Error("splitScalar (endomorphism): failed, k=" + e);
  return { k1neg: u, k1: d, k2neg: f, k2: l };
}
function bl(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function Pd(e, t) {
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return tc(n.lowS, "lowS"), tc(n.prehash, "prehash"), n.format !== void 0 && bl(n.format), n;
}
class zk extends Error {
  constructor(t = "") {
    super(t);
  }
}
const Ln = {
  // asn.1 DER encoding utils
  Err: zk,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = Ln;
      if (e < 0 || e > 256)
        throw new n("tlv.encode: wrong tag");
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = ia(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? ia(i.length / 2 | 128) : "";
      return ia(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = Ln;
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
        for (const l of d)
          s = s << 8 | l;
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
      const { Err: t } = Ln;
      if (e < Dn)
        throw new t("integer: negative integers are not allowed");
      let n = ia(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = Ln;
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return qc(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = Ln, i = mt("signature", e), { v: o, l: s } = r.decode(48, i);
    if (s.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: a, l: c } = r.decode(2, o), { v: d, l } = r.decode(2, c);
    if (l.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(a), s: n.decode(d) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = Ln, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
}, Dn = BigInt(0), Zi = BigInt(1), kg = BigInt(2), ca = BigInt(3), Mk = BigInt(4);
function Mi(e, t) {
  const { BYTES: n } = e;
  let r;
  if (typeof t == "bigint")
    r = t;
  else {
    let i = mt("private key", t);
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
function Dk(e, t = {}) {
  const n = Lk("weierstrass", e, t), { Fp: r, Fn: i } = n;
  let o = n.CURVE;
  const { h: s, n: a } = o;
  _u(t, {}, {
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
  const d = Ag(r, i);
  function l() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function u(T, I, k) {
    const { x: v, y: A } = I.toAffine(), O = r.toBytes(v);
    if (tc(k, "isCompressed"), k) {
      l();
      const _ = !r.isOdd(A);
      return Bt(Sg(_), O);
    } else
      return Bt(Uint8Array.of(4), O, r.toBytes(A));
  }
  function f(T) {
    Qr(T, void 0, "Point");
    const { publicKey: I, publicKeyUncompressed: k } = d, v = T.length, A = T[0], O = T.subarray(1);
    if (v === I && (A === 2 || A === 3)) {
      const _ = r.fromBytes(O);
      if (!r.isValid(_))
        throw new Error("bad point: is not on curve, wrong x");
      const P = w(_);
      let B;
      try {
        B = r.sqrt(P);
      } catch (M) {
        const z = M instanceof Error ? ": " + M.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + z);
      }
      l();
      const C = r.isOdd(B);
      return (A & 1) === 1 !== C && (B = r.neg(B)), { x: _, y: B };
    } else if (v === k && A === 4) {
      const _ = r.BYTES, P = r.fromBytes(O.subarray(0, _)), B = r.fromBytes(O.subarray(_, _ * 2));
      if (!y(P, B))
        throw new Error("bad point: is not on curve");
      return { x: P, y: B };
    } else
      throw new Error(`bad point: got length ${v}, expected compressed=${I} or uncompressed=${k}`);
  }
  const p = t.toBytes || u, h = t.fromBytes || f;
  function w(T) {
    const I = r.sqr(T), k = r.mul(I, T);
    return r.add(r.add(k, r.mul(T, o.a)), o.b);
  }
  function y(T, I) {
    const k = r.sqr(I), v = w(T);
    return r.eql(k, v);
  }
  if (!y(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const m = r.mul(r.pow(o.a, ca), Mk), b = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(m, b)))
    throw new Error("bad curve params: a or b");
  function x(T, I, k = !1) {
    if (!r.isValid(I) || k && r.is0(I))
      throw new Error(`bad point coordinate ${T}`);
    return I;
  }
  function S(T) {
    if (!(T instanceof R))
      throw new Error("ProjectivePoint expected");
  }
  function E(T) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return Nk(T, c.basises, i.ORDER);
  }
  const $ = $p((T, I) => {
    const { X: k, Y: v, Z: A } = T;
    if (r.eql(A, r.ONE))
      return { x: k, y: v };
    const O = T.is0();
    I == null && (I = O ? r.ONE : r.inv(A));
    const _ = r.mul(k, I), P = r.mul(v, I), B = r.mul(A, I);
    if (O)
      return { x: r.ZERO, y: r.ZERO };
    if (!r.eql(B, r.ONE))
      throw new Error("invZ was invalid");
    return { x: _, y: P };
  }), H = $p((T) => {
    if (T.is0()) {
      if (t.allowInfinityPoint && !r.is0(T.Y))
        return;
      throw new Error("bad point: ZERO");
    }
    const { x: I, y: k } = T.toAffine();
    if (!r.isValid(I) || !r.isValid(k))
      throw new Error("bad point: x or y not field elements");
    if (!y(I, k))
      throw new Error("bad point: equation left != right");
    if (!T.isTorsionFree())
      throw new Error("bad point: not in prime-order subgroup");
    return !0;
  });
  function U(T, I, k, v, A) {
    return k = new R(r.mul(k.X, T), k.Y, k.Z), I = rc(v, I), k = rc(A, k), I.add(k);
  }
  class R {
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    constructor(I, k, v) {
      this.X = x("x", I), this.Y = x("y", k, !0), this.Z = x("z", v), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(I) {
      const { x: k, y: v } = I || {};
      if (!I || !r.isValid(k) || !r.isValid(v))
        throw new Error("invalid affine point");
      if (I instanceof R)
        throw new Error("projective point not allowed");
      return r.is0(k) && r.is0(v) ? R.ZERO : new R(k, v, r.ONE);
    }
    static fromBytes(I) {
      const k = R.fromAffine(h(Qr(I, void 0, "point")));
      return k.assertValidity(), k;
    }
    static fromHex(I) {
      return R.fromBytes(mt("pointHex", I));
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
    precompute(I = 8, k = !0) {
      return K.createCache(this, I), k || this.multiply(ca), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      H(this);
    }
    hasEvenY() {
      const { y: I } = this.toAffine();
      if (!r.isOdd)
        throw new Error("Field doesn't support isOdd");
      return !r.isOdd(I);
    }
    /** Compare one point to another. */
    equals(I) {
      S(I);
      const { X: k, Y: v, Z: A } = this, { X: O, Y: _, Z: P } = I, B = r.eql(r.mul(k, P), r.mul(O, A)), C = r.eql(r.mul(v, P), r.mul(_, A));
      return B && C;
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
      const { a: I, b: k } = o, v = r.mul(k, ca), { X: A, Y: O, Z: _ } = this;
      let P = r.ZERO, B = r.ZERO, C = r.ZERO, L = r.mul(A, A), M = r.mul(O, O), z = r.mul(_, _), F = r.mul(A, O);
      return F = r.add(F, F), C = r.mul(A, _), C = r.add(C, C), P = r.mul(I, C), B = r.mul(v, z), B = r.add(P, B), P = r.sub(M, B), B = r.add(M, B), B = r.mul(P, B), P = r.mul(F, P), C = r.mul(v, C), z = r.mul(I, z), F = r.sub(L, z), F = r.mul(I, F), F = r.add(F, C), C = r.add(L, L), L = r.add(C, L), L = r.add(L, z), L = r.mul(L, F), B = r.add(B, L), z = r.mul(O, _), z = r.add(z, z), L = r.mul(z, F), P = r.sub(P, L), C = r.mul(z, M), C = r.add(C, C), C = r.add(C, C), new R(P, B, C);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(I) {
      S(I);
      const { X: k, Y: v, Z: A } = this, { X: O, Y: _, Z: P } = I;
      let B = r.ZERO, C = r.ZERO, L = r.ZERO;
      const M = o.a, z = r.mul(o.b, ca);
      let F = r.mul(k, O), j = r.mul(v, _), W = r.mul(A, P), D = r.add(k, v), G = r.add(O, _);
      D = r.mul(D, G), G = r.add(F, j), D = r.sub(D, G), G = r.add(k, A);
      let Z = r.add(O, P);
      return G = r.mul(G, Z), Z = r.add(F, W), G = r.sub(G, Z), Z = r.add(v, A), B = r.add(_, P), Z = r.mul(Z, B), B = r.add(j, W), Z = r.sub(Z, B), L = r.mul(M, G), B = r.mul(z, W), L = r.add(B, L), B = r.sub(j, L), L = r.add(j, L), C = r.mul(B, L), j = r.add(F, F), j = r.add(j, F), W = r.mul(M, W), G = r.mul(z, G), j = r.add(j, W), W = r.sub(F, W), W = r.mul(M, W), G = r.add(G, W), F = r.mul(j, G), C = r.add(C, F), F = r.mul(Z, G), B = r.mul(D, B), B = r.sub(B, F), F = r.mul(D, j), L = r.mul(Z, L), L = r.add(L, F), new R(B, C, L);
    }
    subtract(I) {
      return this.add(I.negate());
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
     * @param scalar by which the point would be multiplied
     * @returns New point
     */
    multiply(I) {
      const { endo: k } = t;
      if (!i.isValidNot0(I))
        throw new Error("invalid scalar: out of range");
      let v, A;
      const O = (_) => K.cached(this, _, (P) => Ed(R, P));
      if (k) {
        const { k1neg: _, k1: P, k2neg: B, k2: C } = E(I), { p: L, f: M } = O(P), { p: z, f: F } = O(C);
        A = M.add(F), v = U(k.beta, L, z, _, B);
      } else {
        const { p: _, f: P } = O(I);
        v = _, A = P;
      }
      return Ed(R, [v, A])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(I) {
      const { endo: k } = t, v = this;
      if (!i.isValid(I))
        throw new Error("invalid scalar: out of range");
      if (I === Dn || v.is0())
        return R.ZERO;
      if (I === Zi)
        return v;
      if (K.hasCache(this))
        return this.multiply(I);
      if (k) {
        const { k1neg: A, k1: O, k2neg: _, k2: P } = E(I), { p1: B, p2: C } = Uk(R, v, O, P);
        return U(k.beta, B, C, A, _);
      } else
        return K.unsafe(v, I);
    }
    multiplyAndAddUnsafe(I, k, v) {
      const A = this.multiplyUnsafe(k).add(I.multiplyUnsafe(v));
      return A.is0() ? void 0 : A;
    }
    /**
     * Converts Projective point to affine (x, y) coordinates.
     * @param invertedZ Z^-1 (inverted zero) - optional, precomputation is useful for invertBatch
     */
    toAffine(I) {
      return $(this, I);
    }
    /**
     * Checks whether Point is free of torsion elements (is in prime subgroup).
     * Always torsion-free for cofactor=1 curves.
     */
    isTorsionFree() {
      const { isTorsionFree: I } = t;
      return s === Zi ? !0 : I ? I(R, this) : K.unsafe(this, a).is0();
    }
    clearCofactor() {
      const { clearCofactor: I } = t;
      return s === Zi ? this : I ? I(R, this) : this.multiplyUnsafe(s);
    }
    isSmallOrder() {
      return this.multiplyUnsafe(s).is0();
    }
    toBytes(I = !0) {
      return tc(I, "isCompressed"), this.assertValidity(), p(R, this, I);
    }
    toHex(I = !0) {
      return ci(this.toBytes(I));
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
    toRawBytes(I = !0) {
      return this.toBytes(I);
    }
    _setWindowSize(I) {
      this.precompute(I);
    }
    static normalizeZ(I) {
      return Ed(R, I);
    }
    static msm(I, k) {
      return Hk(R, i, I, k);
    }
    static fromPrivateKey(I) {
      return R.BASE.multiply(Mi(i, I));
    }
  }
  R.BASE = new R(o.Gx, o.Gy, r.ONE), R.ZERO = new R(r.ZERO, r.ONE, r.ZERO), R.Fp = r, R.Fn = i;
  const N = i.BITS, K = new $k(R, t.endo ? Math.ceil(N / 2) : N);
  return R.BASE.precompute(8), R;
}
function Sg(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function Ag(e, t) {
  return {
    secretKey: t.BYTES,
    publicKey: 1 + e.BYTES,
    publicKeyUncompressed: 1 + 2 * e.BYTES,
    publicKeyHasPrefix: !0,
    signature: 2 * t.BYTES
  };
}
function Kk(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes || ng, i = Object.assign(Ag(e.Fp, n), { seed: gg(n.ORDER) });
  function o(p) {
    try {
      return !!Mi(n, p);
    } catch {
      return !1;
    }
  }
  function s(p, h) {
    const { publicKey: w, publicKeyUncompressed: y } = i;
    try {
      const m = p.length;
      return h === !0 && m !== w || h === !1 && m !== y ? !1 : !!e.fromBytes(p);
    } catch {
      return !1;
    }
  }
  function a(p = r(i.seed)) {
    return yk(Qr(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, h = !0) {
    return e.BASE.multiply(Mi(n, p)).toBytes(h);
  }
  function d(p) {
    const h = a(p);
    return { secretKey: h, publicKey: c(h) };
  }
  function l(p) {
    if (typeof p == "bigint")
      return !1;
    if (p instanceof e)
      return !0;
    const { secretKey: h, publicKey: w, publicKeyUncompressed: y } = i;
    if (n.allowedLengths || h === w)
      return;
    const m = mt("key", p).length;
    return m === w || m === y;
  }
  function u(p, h, w = !0) {
    if (l(p) === !0)
      throw new Error("first arg must be private key");
    if (l(h) === !1)
      throw new Error("second arg must be public key");
    const y = Mi(n, p);
    return e.fromHex(h).multiply(y).toBytes(w);
  }
  return Object.freeze({ getPublicKey: c, getSharedSecret: u, keygen: d, Point: e, utils: {
    isValidSecretKey: o,
    isValidPublicKey: s,
    randomSecretKey: a,
    // TODO: remove
    isValidPrivateKey: o,
    randomPrivateKey: a,
    normPrivateKeyToScalar: (p) => Mi(n, p),
    precompute(p = 8, h = e.BASE) {
      return h.precompute(p, !1);
    }
  }, lengths: i });
}
function Fk(e, t, n = {}) {
  Jw(t), _u(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  });
  const r = n.randomBytes || ng, i = n.hmac || ((k, ...v) => nc(t, k, Bt(...v))), { Fp: o, Fn: s } = e, { ORDER: a, BITS: c } = s, { keygen: d, getPublicKey: l, getSharedSecret: u, utils: f, lengths: p } = Kk(e, n), h = {
    prehash: !1,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !1,
    format: void 0,
    //'compact' as ECDSASigFormat,
    extraEntropy: !1
  }, w = "compact";
  function y(k) {
    const v = a >> Zi;
    return k > v;
  }
  function m(k, v) {
    if (!s.isValidNot0(v))
      throw new Error(`invalid signature ${k}: out of range 1..Point.Fn.ORDER`);
    return v;
  }
  function b(k, v) {
    bl(v);
    const A = p.signature, O = v === "compact" ? A : v === "recovered" ? A + 1 : void 0;
    return Qr(k, O, `${v} signature`);
  }
  class x {
    constructor(v, A, O) {
      this.r = m("r", v), this.s = m("s", A), O != null && (this.recovery = O), Object.freeze(this);
    }
    static fromBytes(v, A = w) {
      b(v, A);
      let O;
      if (A === "der") {
        const { r: C, s: L } = Ln.toSig(Qr(v));
        return new x(C, L);
      }
      A === "recovered" && (O = v[0], A = "compact", v = v.subarray(1));
      const _ = s.BYTES, P = v.subarray(0, _), B = v.subarray(_, _ * 2);
      return new x(s.fromBytes(P), s.fromBytes(B), O);
    }
    static fromHex(v, A) {
      return this.fromBytes(ds(v), A);
    }
    addRecoveryBit(v) {
      return new x(this.r, this.s, v);
    }
    recoverPublicKey(v) {
      const A = o.ORDER, { r: O, s: _, recovery: P } = this;
      if (P == null || ![0, 1, 2, 3].includes(P))
        throw new Error("recovery id invalid");
      if (a * kg < A && P > 1)
        throw new Error("recovery id is ambiguous for h>1 curve");
      const C = P === 2 || P === 3 ? O + a : O;
      if (!o.isValid(C))
        throw new Error("recovery id 2 or 3 invalid");
      const L = o.toBytes(C), M = e.fromBytes(Bt(Sg((P & 1) === 0), L)), z = s.inv(C), F = E(mt("msgHash", v)), j = s.create(-F * z), W = s.create(_ * z), D = e.BASE.multiplyUnsafe(j).add(M.multiplyUnsafe(W));
      if (D.is0())
        throw new Error("point at infinify");
      return D.assertValidity(), D;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return y(this.s);
    }
    toBytes(v = w) {
      if (bl(v), v === "der")
        return ds(Ln.hexFromSig(this));
      const A = s.toBytes(this.r), O = s.toBytes(this.s);
      if (v === "recovered") {
        if (this.recovery == null)
          throw new Error("recovery bit must be present");
        return Bt(Uint8Array.of(this.recovery), A, O);
      }
      return Bt(A, O);
    }
    toHex(v) {
      return ci(this.toBytes(v));
    }
    // TODO: remove
    assertValidity() {
    }
    static fromCompact(v) {
      return x.fromBytes(mt("sig", v), "compact");
    }
    static fromDER(v) {
      return x.fromBytes(mt("sig", v), "der");
    }
    normalizeS() {
      return this.hasHighS() ? new x(this.r, s.neg(this.s), this.recovery) : this;
    }
    toDERRawBytes() {
      return this.toBytes("der");
    }
    toDERHex() {
      return ci(this.toBytes("der"));
    }
    toCompactRawBytes() {
      return this.toBytes("compact");
    }
    toCompactHex() {
      return ci(this.toBytes("compact"));
    }
  }
  const S = n.bits2int || function(v) {
    if (v.length > 8192)
      throw new Error("input is too large");
    const A = qc(v), O = v.length * 8 - c;
    return O > 0 ? A >> BigInt(O) : A;
  }, E = n.bits2int_modN || function(v) {
    return s.create(S(v));
  }, $ = Os(c);
  function H(k) {
    return ok("num < 2^" + c, k, Dn, $), s.toBytes(k);
  }
  function U(k, v) {
    return Qr(k, void 0, "message"), v ? Qr(t(k), void 0, "prehashed message") : k;
  }
  function R(k, v, A) {
    if (["recovered", "canonical"].some((j) => j in A))
      throw new Error("sign() legacy options not supported");
    const { lowS: O, prehash: _, extraEntropy: P } = Pd(A, h);
    k = U(k, _);
    const B = E(k), C = Mi(s, v), L = [H(C), H(B)];
    if (P != null && P !== !1) {
      const j = P === !0 ? r(p.secretKey) : P;
      L.push(mt("extraEntropy", j));
    }
    const M = Bt(...L), z = B;
    function F(j) {
      const W = S(j);
      if (!s.isValidNot0(W))
        return;
      const D = s.inv(W), G = e.BASE.multiply(W).toAffine(), Z = s.create(G.x);
      if (Z === Dn)
        return;
      const ae = s.create(D * s.create(z + Z * C));
      if (ae === Dn)
        return;
      let se = (G.x === Z ? 0 : 2) | Number(G.y & Zi), $e = ae;
      return O && y(ae) && ($e = s.neg(ae), se ^= 1), new x(Z, $e, se);
    }
    return { seed: M, k2sig: F };
  }
  function N(k, v, A = {}) {
    k = mt("message", k);
    const { seed: O, k2sig: _ } = R(k, v, A);
    return sk(t.outputLen, s.BYTES, i)(O, _);
  }
  function K(k) {
    let v;
    const A = typeof k == "string" || Vc(k), O = !A && k !== null && typeof k == "object" && typeof k.r == "bigint" && typeof k.s == "bigint";
    if (!A && !O)
      throw new Error("invalid signature, expected Uint8Array, hex string or Signature instance");
    if (O)
      v = new x(k.r, k.s);
    else if (A) {
      try {
        v = x.fromBytes(mt("sig", k), "der");
      } catch (_) {
        if (!(_ instanceof Ln.Err))
          throw _;
      }
      if (!v)
        try {
          v = x.fromBytes(mt("sig", k), "compact");
        } catch {
          return !1;
        }
    }
    return v || !1;
  }
  function T(k, v, A, O = {}) {
    const { lowS: _, prehash: P, format: B } = Pd(O, h);
    if (A = mt("publicKey", A), v = U(mt("message", v), P), "strict" in O)
      throw new Error("options.strict was renamed to lowS");
    const C = B === void 0 ? K(k) : x.fromBytes(mt("sig", k), B);
    if (C === !1)
      return !1;
    try {
      const L = e.fromBytes(A);
      if (_ && C.hasHighS())
        return !1;
      const { r: M, s: z } = C, F = E(v), j = s.inv(z), W = s.create(F * j), D = s.create(M * j), G = e.BASE.multiplyUnsafe(W).add(L.multiplyUnsafe(D));
      return G.is0() ? !1 : s.create(G.x) === M;
    } catch {
      return !1;
    }
  }
  function I(k, v, A = {}) {
    const { prehash: O } = Pd(A, h);
    return v = U(v, O), x.fromBytes(k, "recovered").recoverPublicKey(v).toBytes();
  }
  return Object.freeze({
    keygen: d,
    getPublicKey: l,
    getSharedSecret: u,
    utils: f,
    lengths: p,
    Point: e,
    sign: N,
    verify: T,
    recoverPublicKey: I,
    Signature: x,
    hash: t
  });
}
function jk(e) {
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
  const i = Bs(t.n, {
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
function Vk(e) {
  const { CURVE: t, curveOpts: n } = jk(e), r = {
    hmac: e.hmac,
    randomBytes: e.randomBytes,
    lowS: e.lowS,
    bits2int: e.bits2int,
    bits2int_modN: e.bits2int_modN
  };
  return { CURVE: t, curveOpts: n, hash: e.hash, ecdsaOpts: r };
}
function qk(e, t) {
  const n = t.Point;
  return Object.assign({}, t, {
    ProjectivePoint: n,
    CURVE: Object.assign({}, e, yg(n.Fn.ORDER, n.Fn.BITS))
  });
}
function Wk(e) {
  const { CURVE: t, curveOpts: n, hash: r, ecdsaOpts: i } = Vk(e), o = Dk(t, n), s = Fk(o, r, i);
  return qk(e, s);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function Gk(e, t) {
  const n = (r) => Wk({ ...e, hash: r });
  return { ...n(t), create: n };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Ou = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, Zk = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, Vp = /* @__PURE__ */ BigInt(2);
function Yk(e) {
  const t = Ou.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), s = BigInt(23), a = BigInt(44), c = BigInt(88), d = e * e * e % t, l = d * d * e % t, u = It(l, n, t) * l % t, f = It(u, n, t) * l % t, p = It(f, Vp, t) * d % t, h = It(p, i, t) * p % t, w = It(h, o, t) * h % t, y = It(w, a, t) * w % t, m = It(y, c, t) * y % t, b = It(m, a, t) * w % t, x = It(b, n, t) * l % t, S = It(x, s, t) * h % t, E = It(S, r, t) * d % t, $ = It(E, Vp, t);
  if (!vl.eql(vl.sqr($), e))
    throw new Error("Cannot find square root");
  return $;
}
const vl = Bs(Ou.p, { sqrt: Yk }), $n = Gk({ ...Ou, Fp: vl, lowS: !0, endo: Zk }, Pu), Xk = /* @__PURE__ */ Uint8Array.from([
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
]), Eg = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), Jk = Eg.map((e) => (9 * e + 5) % 16), _g = /* @__PURE__ */ (() => {
  const n = [[Eg], [Jk]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => Xk[o]));
  return n;
})(), Ig = _g[0], Tg = _g[1], Pg = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), Qk = /* @__PURE__ */ Ig.map((e, t) => e.map((n) => Pg[t][n])), eS = /* @__PURE__ */ Tg.map((e, t) => e.map((n) => Pg[t][n])), tS = /* @__PURE__ */ Uint32Array.from([
  0,
  1518500249,
  1859775393,
  2400959708,
  2840853838
]), nS = /* @__PURE__ */ Uint32Array.from([
  1352829926,
  1548603684,
  1836072691,
  2053994217,
  0
]);
function qp(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const da = /* @__PURE__ */ new Uint32Array(16);
class rS extends Tu {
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
      da[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, s = o, a = this.h2 | 0, c = a, d = this.h3 | 0, l = d, u = this.h4 | 0, f = u;
    for (let p = 0; p < 5; p++) {
      const h = 4 - p, w = tS[p], y = nS[p], m = Ig[p], b = Tg[p], x = Qk[p], S = eS[p];
      for (let E = 0; E < 16; E++) {
        const $ = ra(r + qp(p, o, a, d) + da[m[E]] + w, x[E]) + u | 0;
        r = u, u = d, d = ra(a, 10) | 0, a = o, o = $;
      }
      for (let E = 0; E < 16; E++) {
        const $ = ra(i + qp(h, s, c, l) + da[b[E]] + y, S[E]) + f | 0;
        i = f, f = l, l = ra(c, 10) | 0, c = s, s = $;
      }
    }
    this.set(this.h1 + a + l | 0, this.h2 + d + f | 0, this.h3 + u + i | 0, this.h4 + r + s | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    Lr(da);
  }
  destroy() {
    this.destroyed = !0, Lr(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const iS = /* @__PURE__ */ Su(() => new rS());
/*! scure-base - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function ls(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Og(e, t) {
  return Array.isArray(t) ? t.length === 0 ? !0 : e ? t.every((n) => typeof n == "string") : t.every((n) => Number.isSafeInteger(n)) : !1;
}
function Bg(e) {
  if (typeof e != "function")
    throw new Error("function expected");
  return !0;
}
function co(e, t) {
  if (typeof t != "string")
    throw new Error(`${e}: string expected`);
  return !0;
}
function _o(e) {
  if (!Number.isSafeInteger(e))
    throw new Error(`invalid integer: ${e}`);
}
function ic(e) {
  if (!Array.isArray(e))
    throw new Error("array expected");
}
function oc(e, t) {
  if (!Og(!0, t))
    throw new Error(`${e}: array of strings expected`);
}
function Bu(e, t) {
  if (!Og(!1, t))
    throw new Error(`${e}: array of numbers expected`);
}
// @__NO_SIDE_EFFECTS__
function Wc(...e) {
  const t = (o) => o, n = (o, s) => (a) => o(s(a)), r = e.map((o) => o.encode).reduceRight(n, t), i = e.map((o) => o.decode).reduce(n, t);
  return { encode: r, decode: i };
}
// @__NO_SIDE_EFFECTS__
function Ru(e) {
  const t = typeof e == "string" ? e.split("") : e, n = t.length;
  oc("alphabet", t);
  const r = new Map(t.map((i, o) => [i, o]));
  return {
    encode: (i) => (ic(i), i.map((o) => {
      if (!Number.isSafeInteger(o) || o < 0 || o >= n)
        throw new Error(`alphabet.encode: digit index outside alphabet "${o}". Allowed: ${e}`);
      return t[o];
    })),
    decode: (i) => (ic(i), i.map((o) => {
      co("alphabet.decode", o);
      const s = r.get(o);
      if (s === void 0)
        throw new Error(`Unknown letter: "${o}". Allowed: ${e}`);
      return s;
    }))
  };
}
// @__NO_SIDE_EFFECTS__
function Cu(e = "") {
  return co("join", e), {
    encode: (t) => (oc("join.decode", t), t.join(e)),
    decode: (t) => (co("join.decode", t), t.split(e))
  };
}
// @__NO_SIDE_EFFECTS__
function oS(e, t = "=") {
  return _o(e), co("padding", t), {
    encode(n) {
      for (oc("padding.encode", n); n.length * e % 8; )
        n.push(t);
      return n;
    },
    decode(n) {
      oc("padding.decode", n);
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
function xl(e, t, n) {
  if (t < 2)
    throw new Error(`convertRadix: invalid from=${t}, base cannot be less than 2`);
  if (n < 2)
    throw new Error(`convertRadix: invalid to=${n}, base cannot be less than 2`);
  if (ic(e), !e.length)
    return [];
  let r = 0;
  const i = [], o = Array.from(e, (a) => {
    if (_o(a), a < 0 || a >= t)
      throw new Error(`invalid integer: ${a}`);
    return a;
  }), s = o.length;
  for (; ; ) {
    let a = 0, c = !0;
    for (let d = r; d < s; d++) {
      const l = o[d], u = t * a, f = u + l;
      if (!Number.isSafeInteger(f) || u / t !== a || f - l !== u)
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
const Rg = (e, t) => t === 0 ? e : Rg(t, e % t), sc = /* @__NO_SIDE_EFFECTS__ */ (e, t) => e + (t - Rg(e, t)), La = /* @__PURE__ */ (() => {
  let e = [];
  for (let t = 0; t < 40; t++)
    e.push(2 ** t);
  return e;
})();
function ac(e, t, n, r) {
  if (ic(e), t <= 0 || t > 32)
    throw new Error(`convertRadix2: wrong from=${t}`);
  if (n <= 0 || n > 32)
    throw new Error(`convertRadix2: wrong to=${n}`);
  if (/* @__PURE__ */ sc(t, n) > 32)
    throw new Error(`convertRadix2: carry overflow from=${t} to=${n} carryBits=${/* @__PURE__ */ sc(t, n)}`);
  let i = 0, o = 0;
  const s = La[t], a = La[n] - 1, c = [];
  for (const d of e) {
    if (_o(d), d >= s)
      throw new Error(`convertRadix2: invalid data word=${d} from=${t}`);
    if (i = i << t | d, o + t > 32)
      throw new Error(`convertRadix2: carry overflow pos=${o} from=${t}`);
    for (o += t; o >= n; o -= n)
      c.push((i >> o - n & a) >>> 0);
    const l = La[o];
    if (l === void 0)
      throw new Error("invalid carry");
    i &= l - 1;
  }
  if (i = i << n - o & a, !r && o >= t)
    throw new Error("Excess padding");
  if (!r && i > 0)
    throw new Error(`Non-zero padding: ${i}`);
  return r && o > 0 && c.push(i >>> 0), c;
}
// @__NO_SIDE_EFFECTS__
function Cg(e) {
  _o(e);
  const t = 2 ** 8;
  return {
    encode: (n) => {
      if (!ls(n))
        throw new Error("radix.encode input should be Uint8Array");
      return xl(Array.from(n), t, e);
    },
    decode: (n) => (Bu("radix.decode", n), Uint8Array.from(xl(n, e, t)))
  };
}
// @__NO_SIDE_EFFECTS__
function $g(e, t = !1) {
  if (_o(e), e <= 0 || e > 32)
    throw new Error("radix2: bits should be in (0..32]");
  if (/* @__PURE__ */ sc(8, e) > 32 || /* @__PURE__ */ sc(e, 8) > 32)
    throw new Error("radix2: carry overflow");
  return {
    encode: (n) => {
      if (!ls(n))
        throw new Error("radix2.encode input should be Uint8Array");
      return ac(Array.from(n), 8, e, !t);
    },
    decode: (n) => (Bu("radix2.decode", n), Uint8Array.from(ac(n, e, 8, t)))
  };
}
function Wp(e) {
  return Bg(e), function(...t) {
    try {
      return e.apply(null, t);
    } catch {
    }
  };
}
function Ug(e, t) {
  return _o(e), Bg(t), {
    encode(n) {
      if (!ls(n))
        throw new Error("checksum.encode: input should be Uint8Array");
      const r = t(n).slice(0, e), i = new Uint8Array(n.length + e);
      return i.set(n), i.set(r, n.length), i;
    },
    decode(n) {
      if (!ls(n))
        throw new Error("checksum.decode: input should be Uint8Array");
      const r = n.slice(0, -e), i = n.slice(-e), o = t(r).slice(0, e);
      for (let s = 0; s < e; s++)
        if (o[s] !== i[s])
          throw new Error("Invalid checksum");
      return r;
    }
  };
}
const la = {
  alphabet: Ru,
  chain: Wc,
  checksum: Ug,
  convertRadix: xl,
  convertRadix2: ac,
  radix: Cg,
  radix2: $g,
  join: Cu,
  padding: oS
}, sS = /* @__NO_SIDE_EFFECTS__ */ (e) => /* @__PURE__ */ Wc(/* @__PURE__ */ Cg(58), /* @__PURE__ */ Ru(e), /* @__PURE__ */ Cu("")), Hg = /* @__PURE__ */ sS("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"), Lg = (e) => /* @__PURE__ */ Wc(Ug(4, (t) => e(e(t))), Hg), aS = Lg, kl = /* @__PURE__ */ Wc(/* @__PURE__ */ Ru("qpzry9x8gf2tvdw0s3jn54khce6mua7l"), /* @__PURE__ */ Cu("")), Gp = [996825010, 642813549, 513874426, 1027748829, 705979059];
function Ho(e) {
  const t = e >> 25;
  let n = (e & 33554431) << 5;
  for (let r = 0; r < Gp.length; r++)
    (t >> r & 1) === 1 && (n ^= Gp[r]);
  return n;
}
function Zp(e, t, n = 1) {
  const r = e.length;
  let i = 1;
  for (let o = 0; o < r; o++) {
    const s = e.charCodeAt(o);
    if (s < 33 || s > 126)
      throw new Error(`Invalid prefix (${e})`);
    i = Ho(i) ^ s >> 5;
  }
  i = Ho(i);
  for (let o = 0; o < r; o++)
    i = Ho(i) ^ e.charCodeAt(o) & 31;
  for (let o of t)
    i = Ho(i) ^ o;
  for (let o = 0; o < 6; o++)
    i = Ho(i);
  return i ^= n, kl.encode(ac([i % La[30]], 30, 5, !1));
}
// @__NO_SIDE_EFFECTS__
function Ng(e) {
  const t = e === "bech32" ? 1 : 734539939, n = /* @__PURE__ */ $g(5), r = n.decode, i = n.encode, o = Wp(r);
  function s(u, f, p = 90) {
    co("bech32.encode prefix", u), ls(f) && (f = Array.from(f)), Bu("bech32.encode", f);
    const h = u.length;
    if (h === 0)
      throw new TypeError(`Invalid prefix length ${h}`);
    const w = h + 7 + f.length;
    if (p !== !1 && w > p)
      throw new TypeError(`Length ${w} exceeds limit ${p}`);
    const y = u.toLowerCase(), m = Zp(y, f, t);
    return `${y}1${kl.encode(f)}${m}`;
  }
  function a(u, f = 90) {
    co("bech32.decode input", u);
    const p = u.length;
    if (p < 8 || f !== !1 && p > f)
      throw new TypeError(`invalid string length: ${p} (${u}). Expected (8..${f})`);
    const h = u.toLowerCase();
    if (u !== h && u !== u.toUpperCase())
      throw new Error("String must be lowercase or uppercase");
    const w = h.lastIndexOf("1");
    if (w === 0 || w === -1)
      throw new Error('Letter "1" must be present between prefix and data only');
    const y = h.slice(0, w), m = h.slice(w + 1);
    if (m.length < 6)
      throw new Error("Data must be at least 6 characters long");
    const b = kl.decode(m).slice(0, -6), x = Zp(y, b, t);
    if (!m.endsWith(x))
      throw new Error(`Invalid checksum in ${u}: expected "${x}"`);
    return { prefix: y, words: b };
  }
  const c = Wp(a);
  function d(u) {
    const { prefix: f, words: p } = a(u, !1);
    return { prefix: f, words: p, bytes: r(p) };
  }
  function l(u, f) {
    return s(u, i(f));
  }
  return {
    encode: s,
    decode: a,
    encodeFromBytes: l,
    decodeToBytes: d,
    decodeUnsafe: c,
    fromWords: r,
    fromWordsUnsafe: o,
    toWords: i
  };
}
const Yp = /* @__PURE__ */ Ng("bech32"), Xp = /* @__PURE__ */ Ng("bech32m");
/*! scure-bip32 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const ua = $n.ProjectivePoint, Od = Lg(Pu);
function Jp(e) {
  Et(e);
  const t = e.length === 0 ? "0" : ci(e);
  return BigInt("0x" + t);
}
function cS(e) {
  if (typeof e != "bigint")
    throw new Error("bigint expected");
  return ds(e.toString(16).padStart(64, "0"));
}
const dS = eg("Bitcoin seed"), Bd = { private: 76066276, public: 76067358 }, Rd = 2147483648, lS = (e) => iS(Pu(e)), uS = (e) => Gi(e).getUint32(0, !1), fa = (e) => {
  if (!Number.isSafeInteger(e) || e < 0 || e > 2 ** 32 - 1)
    throw new Error("invalid number, should be from 0 to 2**32-1, got " + e);
  const t = new Uint8Array(4);
  return Gi(t).setUint32(0, e, !1), t;
};
class Ar {
  get fingerprint() {
    if (!this.pubHash)
      throw new Error("No publicKey set!");
    return uS(this.pubHash);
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
    return Od.encode(this.serialize(this.versions.private, Bt(new Uint8Array([0]), t)));
  }
  get publicExtendedKey() {
    if (!this.pubKey)
      throw new Error("No public key");
    return Od.encode(this.serialize(this.versions.public, this.pubKey));
  }
  static fromMasterSeed(t, n = Bd) {
    if (Et(t), 8 * t.length < 128 || 8 * t.length > 512)
      throw new Error("HDKey: seed length must be between 128 and 512 bits; 256 bits is advised, got " + t.length);
    const r = nc(Mp, dS, t);
    return new Ar({
      versions: n,
      chainCode: r.slice(32),
      privateKey: r.slice(0, 32)
    });
  }
  static fromExtendedKey(t, n = Bd) {
    const r = Od.decode(t), i = Gi(r), o = i.getUint32(0, !1), s = {
      versions: n,
      depth: r[4],
      parentFingerprint: i.getUint32(5, !1),
      index: i.getUint32(9, !1),
      chainCode: r.slice(13, 45)
    }, a = r.slice(45), c = a[0] === 0;
    if (o !== n[c ? "private" : "public"])
      throw new Error("Version mismatch");
    return c ? new Ar({ ...s, privateKey: a.slice(1) }) : new Ar({ ...s, publicKey: a });
  }
  static fromJSON(t) {
    return Ar.fromExtendedKey(t.xpriv);
  }
  constructor(t) {
    if (this.depth = 0, this.index = 0, this.chainCode = null, this.parentFingerprint = 0, !t || typeof t != "object")
      throw new Error("HDKey.constructor must not be called directly");
    if (this.versions = t.versions || Bd, this.depth = t.depth || 0, this.chainCode = t.chainCode || null, this.index = t.index || 0, this.parentFingerprint = t.parentFingerprint || 0, !this.depth && (this.parentFingerprint || this.index))
      throw new Error("HDKey: zero depth with non-zero index/parent fingerprint");
    if (t.publicKey && t.privateKey)
      throw new Error("HDKey: publicKey and privateKey at same time.");
    if (t.privateKey) {
      if (!$n.utils.isValidPrivateKey(t.privateKey))
        throw new Error("Invalid private key");
      this.privKey = typeof t.privateKey == "bigint" ? t.privateKey : Jp(t.privateKey), this.privKeyBytes = cS(this.privKey), this.pubKey = $n.getPublicKey(t.privateKey, !0);
    } else if (t.publicKey)
      this.pubKey = ua.fromHex(t.publicKey).toRawBytes(!0);
    else
      throw new Error("HDKey: no public or private key provided");
    this.pubHash = lS(this.pubKey);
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
      if (!Number.isSafeInteger(a) || a >= Rd)
        throw new Error("Invalid index");
      o[2] === "'" && (a += Rd), r = r.deriveChild(a);
    }
    return r;
  }
  deriveChild(t) {
    if (!this.pubKey || !this.chainCode)
      throw new Error("No publicKey or chainCode set");
    let n = fa(t);
    if (t >= Rd) {
      const a = this.privateKey;
      if (!a)
        throw new Error("Could not derive hardened child key");
      n = Bt(new Uint8Array([0]), a, n);
    } else
      n = Bt(this.pubKey, n);
    const r = nc(Mp, this.chainCode, n), i = Jp(r.slice(0, 32)), o = r.slice(32);
    if (!$n.utils.isValidPrivateKey(i))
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
        const a = Ot(this.privKey + i, $n.CURVE.n);
        if (!$n.utils.isValidPrivateKey(a))
          throw new Error("The tweak was out of range or the resulted private key is invalid");
        s.privateKey = a;
      } else {
        const a = ua.fromHex(this.pubKey).add(ua.fromPrivateKey(i));
        if (a.equals(ua.ZERO))
          throw new Error("The tweak was equal to negative P, which made the result key invalid");
        s.publicKey = a.toRawBytes(!0);
      }
      return new Ar(s);
    } catch {
      return this.deriveChild(t + 1);
    }
  }
  sign(t) {
    if (!this.privateKey)
      throw new Error("No privateKey set!");
    return Et(t, 32), $n.sign(t, this.privKey).toCompactRawBytes();
  }
  verify(t, n) {
    if (Et(t, 32), Et(n, 64), !this.publicKey)
      throw new Error("No publicKey set!");
    let r;
    try {
      r = $n.Signature.fromCompact(n);
    } catch {
      return !1;
    }
    return $n.verify(r, t, this.publicKey);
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
    return Et(n, 33), Bt(fa(t), new Uint8Array([this.depth]), fa(this.parentFingerprint), fa(this.index), this.chainCode, n);
  }
}
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function fS(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Qo(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function Io(e, ...t) {
  if (!fS(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function zg(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  Qo(e.outputLen), Qo(e.blockLen);
}
function cc(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function pS(e, t) {
  Io(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function hi(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Na(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function sn(e, t) {
  return e << 32 - t | e >>> t;
}
function Mg(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function $u(e) {
  return typeof e == "string" && (e = Mg(e)), Io(e), e;
}
function Qp(e) {
  return typeof e == "string" && (e = Mg(e)), Io(e), e;
}
function hS(e, t) {
  if (t !== void 0 && {}.toString.call(t) !== "[object Object]")
    throw new Error("options should be object or undefined");
  return Object.assign(e, t);
}
let Dg = class {
};
function Kg(e) {
  const t = (r) => e().update($u(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
class Fg extends Dg {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, zg(t);
    const r = $u(n);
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
    this.oHash.update(o), hi(o);
  }
  update(t) {
    return cc(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    cc(this), Io(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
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
const jg = (e, t, n) => new Fg(e, t).update(n).digest();
jg.create = (e, t) => new Fg(e, t);
function yS(e, t, n, r) {
  zg(e);
  const i = hS({ dkLen: 32, asyncTick: 10 }, r), { c: o, dkLen: s, asyncTick: a } = i;
  if (Qo(o), Qo(s), Qo(a), o < 1)
    throw new Error("iterations (c) should be >= 1");
  const c = Qp(t), d = Qp(n), l = new Uint8Array(s), u = jg.create(e, c), f = u._cloneInto().update(d);
  return { c: o, dkLen: s, asyncTick: a, DK: l, PRF: u, PRFSalt: f };
}
function wS(e, t, n, r, i) {
  return e.destroy(), t.destroy(), r && r.destroy(), hi(i), n;
}
function gS(e, t, n, r) {
  const { c: i, dkLen: o, DK: s, PRF: a, PRFSalt: c } = yS(e, t, n, r);
  let d;
  const l = new Uint8Array(4), u = Na(l), f = new Uint8Array(a.outputLen);
  for (let p = 1, h = 0; h < o; p++, h += a.outputLen) {
    const w = s.subarray(h, h + a.outputLen);
    u.setInt32(0, p, !1), (d = c._cloneInto(d)).update(l).digestInto(f), w.set(f.subarray(0, w.length));
    for (let y = 1; y < i; y++) {
      a._cloneInto(d).update(f).digestInto(f);
      for (let m = 0; m < w.length; m++)
        w[m] ^= f[m];
    }
  }
  return wS(a, c, s, d, f);
}
function mS(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, d = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + d, a, r);
}
function bS(e, t, n) {
  return e & t ^ ~e & n;
}
function vS(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let Vg = class extends Dg {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Na(this.buffer);
  }
  update(t) {
    cc(this), t = $u(t), Io(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Na(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    cc(this), pS(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, hi(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    mS(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Na(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      a.setUint32(4 * u, l[u], o);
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
const wr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), rt = /* @__PURE__ */ Uint32Array.from([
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
]), pa = /* @__PURE__ */ BigInt(2 ** 32 - 1), eh = /* @__PURE__ */ BigInt(32);
function xS(e, t = !1) {
  return t ? { h: Number(e & pa), l: Number(e >> eh & pa) } : { h: Number(e >> eh & pa) | 0, l: Number(e & pa) | 0 };
}
function kS(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = xS(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const th = (e, t, n) => e >>> n, nh = (e, t, n) => e << 32 - n | t >>> n, Ri = (e, t, n) => e >>> n | t << 32 - n, Ci = (e, t, n) => e << 32 - n | t >>> n, ha = (e, t, n) => e << 64 - n | t >>> n - 32, ya = (e, t, n) => e >>> n - 32 | t << 64 - n;
function Rn(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const SS = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), AS = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, ES = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), _S = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, IS = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), TS = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, PS = /* @__PURE__ */ Uint32Array.from([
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
]), gr = /* @__PURE__ */ new Uint32Array(64);
let OS = class extends Vg {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = wr[0] | 0, this.B = wr[1] | 0, this.C = wr[2] | 0, this.D = wr[3] | 0, this.E = wr[4] | 0, this.F = wr[5] | 0, this.G = wr[6] | 0, this.H = wr[7] | 0;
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
      gr[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = gr[u - 15], p = gr[u - 2], h = sn(f, 7) ^ sn(f, 18) ^ f >>> 3, w = sn(p, 17) ^ sn(p, 19) ^ p >>> 10;
      gr[u] = w + gr[u - 7] + h + gr[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = sn(a, 6) ^ sn(a, 11) ^ sn(a, 25), p = l + f + bS(a, c, d) + PS[u] + gr[u] | 0, w = (sn(r, 2) ^ sn(r, 13) ^ sn(r, 22)) + vS(r, i, o) | 0;
      l = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, s, a, c, d, l);
  }
  roundClean() {
    hi(gr);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), hi(this.buffer);
  }
};
const qg = kS([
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
].map((e) => BigInt(e))), BS = qg[0], RS = qg[1], mr = /* @__PURE__ */ new Uint32Array(80), br = /* @__PURE__ */ new Uint32Array(80);
class CS extends Vg {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = rt[0] | 0, this.Al = rt[1] | 0, this.Bh = rt[2] | 0, this.Bl = rt[3] | 0, this.Ch = rt[4] | 0, this.Cl = rt[5] | 0, this.Dh = rt[6] | 0, this.Dl = rt[7] | 0, this.Eh = rt[8] | 0, this.El = rt[9] | 0, this.Fh = rt[10] | 0, this.Fl = rt[11] | 0, this.Gh = rt[12] | 0, this.Gl = rt[13] | 0, this.Hh = rt[14] | 0, this.Hl = rt[15] | 0;
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: s, Dh: a, Dl: c, Eh: d, El: l, Fh: u, Fl: f, Gh: p, Gl: h, Hh: w, Hl: y } = this;
    return [t, n, r, i, o, s, a, c, d, l, u, f, p, h, w, y];
  }
  // prettier-ignore
  set(t, n, r, i, o, s, a, c, d, l, u, f, p, h, w, y) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = s | 0, this.Dh = a | 0, this.Dl = c | 0, this.Eh = d | 0, this.El = l | 0, this.Fh = u | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = h | 0, this.Hh = w | 0, this.Hl = y | 0;
  }
  process(t, n) {
    for (let x = 0; x < 16; x++, n += 4)
      mr[x] = t.getUint32(n), br[x] = t.getUint32(n += 4);
    for (let x = 16; x < 80; x++) {
      const S = mr[x - 15] | 0, E = br[x - 15] | 0, $ = Ri(S, E, 1) ^ Ri(S, E, 8) ^ th(S, E, 7), H = Ci(S, E, 1) ^ Ci(S, E, 8) ^ nh(S, E, 7), U = mr[x - 2] | 0, R = br[x - 2] | 0, N = Ri(U, R, 19) ^ ha(U, R, 61) ^ th(U, R, 6), K = Ci(U, R, 19) ^ ya(U, R, 61) ^ nh(U, R, 6), T = ES(H, K, br[x - 7], br[x - 16]), I = _S(T, $, N, mr[x - 7], mr[x - 16]);
      mr[x] = I | 0, br[x] = T | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: s, Ch: a, Cl: c, Dh: d, Dl: l, Eh: u, El: f, Fh: p, Fl: h, Gh: w, Gl: y, Hh: m, Hl: b } = this;
    for (let x = 0; x < 80; x++) {
      const S = Ri(u, f, 14) ^ Ri(u, f, 18) ^ ha(u, f, 41), E = Ci(u, f, 14) ^ Ci(u, f, 18) ^ ya(u, f, 41), $ = u & p ^ ~u & w, H = f & h ^ ~f & y, U = IS(b, E, H, RS[x], br[x]), R = TS(U, m, S, $, BS[x], mr[x]), N = U | 0, K = Ri(r, i, 28) ^ ha(r, i, 34) ^ ha(r, i, 39), T = Ci(r, i, 28) ^ ya(r, i, 34) ^ ya(r, i, 39), I = r & o ^ r & a ^ o & a, k = i & s ^ i & c ^ s & c;
      m = w | 0, b = y | 0, w = p | 0, y = h | 0, p = u | 0, h = f | 0, { h: u, l: f } = Rn(d | 0, l | 0, R | 0, N | 0), d = a | 0, l = c | 0, a = o | 0, c = s | 0, o = r | 0, s = i | 0;
      const v = SS(N, T, k);
      r = AS(v, R, K, I), i = v | 0;
    }
    ({ h: r, l: i } = Rn(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: s } = Rn(this.Bh | 0, this.Bl | 0, o | 0, s | 0), { h: a, l: c } = Rn(this.Ch | 0, this.Cl | 0, a | 0, c | 0), { h: d, l } = Rn(this.Dh | 0, this.Dl | 0, d | 0, l | 0), { h: u, l: f } = Rn(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: h } = Rn(this.Fh | 0, this.Fl | 0, p | 0, h | 0), { h: w, l: y } = Rn(this.Gh | 0, this.Gl | 0, w | 0, y | 0), { h: m, l: b } = Rn(this.Hh | 0, this.Hl | 0, m | 0, b | 0), this.set(r, i, o, s, a, c, d, l, u, f, p, h, w, y, m, b);
  }
  roundClean() {
    hi(mr, br);
  }
  destroy() {
    hi(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
const $S = /* @__PURE__ */ Kg(() => new OS()), US = /* @__PURE__ */ Kg(() => new CS());
/*! scure-bip39 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const HS = (e) => e[0] === "あいこくしん";
function Wg(e) {
  if (typeof e != "string")
    throw new TypeError("invalid mnemonic type: " + typeof e);
  return e.normalize("NFKD");
}
function Gg(e) {
  const t = Wg(e), n = t.split(" ");
  if (![12, 15, 18, 21, 24].includes(n.length))
    throw new Error("Invalid mnemonic");
  return { nfkd: t, words: n };
}
function Zg(e) {
  Io(e, 16, 20, 24, 28, 32);
}
const LS = (e) => {
  const t = 8 - e.length / 4;
  return new Uint8Array([$S(e)[0] >> t << t]);
};
function Yg(e) {
  if (!Array.isArray(e) || e.length !== 2048 || typeof e[0] != "string")
    throw new Error("Wordlist: expected array of 2048 strings");
  return e.forEach((t) => {
    if (typeof t != "string")
      throw new Error("wordlist: non-string element: " + t);
  }), la.chain(la.checksum(1, LS), la.radix2(11, !0), la.alphabet(e));
}
function Xg(e, t) {
  const { words: n } = Gg(e), r = Yg(t).decode(n);
  return Zg(r), r;
}
function NS(e, t) {
  return Zg(e), Yg(t).encode(e).join(HS(t) ? "　" : " ");
}
function zS(e, t) {
  try {
    Xg(e, t);
  } catch {
    return !1;
  }
  return !0;
}
const MS = (e) => Wg("mnemonic" + e);
function DS(e, t = "") {
  return gS(US, Gg(e).nfkd, MS(t), { c: 2048, dkLen: 64 });
}
const To = `abandon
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
`), lo = "bitcoin-address-types-v1", Jn = 20, Jg = new TextEncoder().encode(`avibe:protected-hd-wallet:v1
`), ni = new TextEncoder().encode(`avibe:protected-hd-seed-only:v1
`), Qg = [16, 20, 24, 28, 32], KS = ["account", "evm", "bitcoin", "bitcoin_p2pkh", "bitcoin_p2wpkh", "solana"];
function Xt(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new Error("invalid protected HD object");
  return e;
}
function yn(e, t) {
  if (Object.keys(e).length !== t.length || t.some((n) => !Object.hasOwn(e, n))) throw new Error("invalid protected HD fields");
}
function Uu(e) {
  if (typeof e != "number" || !Number.isInteger(e) || e < 0 || e >= Jn) throw new Error("invalid protected HD account");
  return e;
}
function em(e) {
  const t = Xt(e), n = Uu(t.account);
  if (t.chain === "bitcoin") {
    if (yn(t, ["chain", "account", "address_type"]), t.address_type !== "p2pkh" && t.address_type !== "p2wpkh" && t.address_type !== "p2tr") throw new Error("invalid protected HD Bitcoin address type");
    return { chain: "bitcoin", account: n, address_type: t.address_type };
  }
  if (yn(t, ["chain", "account"]), t.chain !== "evm" && t.chain !== "solana") throw new Error("invalid protected HD chain");
  return { chain: t.chain, account: n };
}
function us(e, t, n = "p2tr") {
  if (Uu(t), e === "evm") return `m/44'/60'/0'/0/${t}`;
  if (e === "bitcoin") {
    const r = n === "p2pkh" ? 44 : n === "p2wpkh" ? 84 : n === "p2tr" ? 86 : void 0;
    if (r === void 0) throw new Error("invalid protected HD Bitcoin address type");
    return `m/${r}'/0'/0'/0/${t}`;
  }
  if (e === "solana") return `m/44'/501'/${t}'/0'`;
  throw new Error("invalid protected HD chain");
}
function zn(e, t = !1) {
  if (typeof e != "string" || !(t ? /^[0-9a-f]{64}$/ : /^(02|03)[0-9a-f]{64}$/).test(e)) throw new Error("invalid protected HD public key");
  const n = Ke(e);
  if (t ? !ht.utils.isValidPublicKey(n, !1) : !he.utils.isValidPublicKey(n)) throw new Error("invalid protected HD public key");
  return e;
}
function bi(e) {
  const t = Xt(e);
  if (yn(t, ["kind", "profile", "accounts"]), t.kind !== "hd-seed" || t.profile !== lo || !Array.isArray(t.accounts) || t.accounts.length !== Jn) throw new Error("invalid protected HD profile/table");
  return { kind: "hd-seed", profile: lo, accounts: t.accounts.map((n, r) => {
    const i = Xt(n);
    if (yn(i, KS), Uu(i.account) !== r) throw new Error("protected HD accounts must be ordered 0..19");
    return { account: r, evm: zn(i.evm), bitcoin: zn(i.bitcoin), solana: zn(i.solana, !0), bitcoin_p2pkh: zn(i.bitcoin_p2pkh), bitcoin_p2wpkh: zn(i.bitcoin_p2wpkh) };
  }) };
}
function FS(e) {
  if (!Qg.includes(e.entropy.length) || e.seed.length !== 64 || typeof e.passphraseRequired != "boolean") throw new Error("invalid protected HD payload");
  const t = new Uint8Array(95 + e.entropy.length);
  return t.set(Jg), t[29] = e.entropy.length, t.set(e.entropy, 30), t.set(e.seed, 30 + e.entropy.length), t[t.length - 1] = Number(e.passphraseRequired), t;
}
function tm(e) {
  const t = e[29];
  if (!Qg.includes(t) || e.length !== 95 + t || Jg.some((n, r) => n !== e[r]) || ![0, 1].includes(e[e.length - 1])) throw new Error("invalid protected HD payload");
  return { entropy: e.slice(30, 30 + t), seed: e.slice(30 + t, 94 + t), passphraseRequired: e[e.length - 1] === 1 };
}
function jS(e) {
  if (e.length !== 64) throw new Error("invalid protected HD seed-only payload");
  const t = new Uint8Array(ni.length + 64);
  return t.set(ni), t.set(e, ni.length), t;
}
function nm(e) {
  if (e.length === ni.length + 64 && ni.every((n, r) => n === e[r]))
    return e.slice(ni.length, ni.length + 64);
  const t = tm(e);
  return t.entropy.fill(0), t.seed;
}
function Sl(e) {
  e?.entropy.fill(0), e?.seed.fill(0);
}
function rm(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean).join(" ");
}
function VS(e) {
  return NS(e, To);
}
function im(e, t) {
  const n = rm(e), r = Xg(n, To);
  try {
    return { entropy: r, seed: DS(n, t), passphraseRequired: t.normalize("NFKD").length > 0 };
  } catch (i) {
    throw r.fill(0), i;
  }
}
function om(e, t) {
  let n = hl(ll, new TextEncoder().encode("ed25519 seed"), e);
  try {
    for (const r of [44, 501, t, 0]) {
      const i = new Uint8Array(37);
      i.set(n.subarray(0, 32), 1), new DataView(i.buffer).setUint32(33, 2147483648 + r, !1);
      let o;
      try {
        o = hl(ll, n.subarray(32), i);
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
function qS(e, t, n) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const r = Ar.fromMasterSeed(e);
  let i, o;
  try {
    if (i = r.derive(t), !i.privateKey) throw new Error("protected HD derivation failed");
    return o = new Uint8Array(i.privateKey), n(o);
  } finally {
    o?.fill(0), i?.wipePrivateData(), r.wipePrivateData();
  }
}
function rh(e, t, n) {
  const r = em(t);
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  if (r.chain !== "solana") return qS(e, us(r.chain, r.account, r.chain === "bitcoin" ? r.address_type : void 0), n);
  const i = om(e, r.account);
  try {
    return n(i);
  } finally {
    i.fill(0);
  }
}
function fs(e) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const t = Ar.fromMasterSeed(e);
  try {
    return Array.from({ length: Jn }, (n, r) => {
      const i = (s) => {
        const a = t.derive(s);
        try {
          if (!a.publicKey) throw new Error("protected HD derivation failed");
          return q(a.publicKey);
        } finally {
          a.wipePrivateData();
        }
      }, o = om(e, r);
      try {
        return { account: r, evm: i(us("evm", r)), bitcoin: i(us("bitcoin", r)), solana: q(ht.getPublicKey(o)), bitcoin_p2pkh: i(`m/44'/0'/0'/0/${r}`), bitcoin_p2wpkh: i(`m/84'/0'/0'/0/${r}`) };
      } finally {
        o.fill(0);
      }
    });
  } finally {
    t.wipePrivateData();
  }
}
function Gc(e) {
  const t = Ke(zn(e.evm)), n = q(Qa(he.Point.fromBytes(t).toBytes(!1).slice(1)).slice(-20)), r = q(Qa(new TextEncoder().encode(n))), i = (d) => vu(ne(Ke(zn(d)))), o = Ke(zn(e.bitcoin)).slice(1), s = BigInt(`0x${q(kr.utils.taggedHash("TapTweak", o))}`);
  if (s >= he.Point.Fn.ORDER) throw new Error("invalid protected HD Taproot tweak");
  const a = he.Point.fromBytes(new Uint8Array([2, ...o])), c = s === 0n ? a : a.add(he.Point.BASE.multiply(s));
  if (c.equals(he.Point.ZERO)) throw new Error("invalid protected HD Taproot output");
  return {
    eth: "0x" + [...n].map((d, l) => parseInt(r[l], 16) >= 8 ? d.toUpperCase() : d).join(""),
    btc_legacy: aS(ne).encode(new Uint8Array([0, ...i(e.bitcoin_p2pkh)])),
    btc_segwit: Yp.encode("bc", [0, ...Yp.toWords(i(e.bitcoin_p2wpkh))]),
    btc_taproot: Xp.encode("bc", [1, ...Xp.toWords(c.toBytes(!0).slice(1))]),
    solana: Hg.encode(Ke(zn(e.solana, !0)))
  };
}
function Hu(e) {
  const t = JSON.stringify([e.ciphertext, e.nonce, e.wrap_meta]).replace(/[\u007f-\uffff]/g, (n) => "\\u" + n.charCodeAt(0).toString(16).padStart(4, "0"));
  return q(ne(new TextEncoder().encode(t)));
}
function dc(e) {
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
  return r(t, 1), Xt(t);
}
function ri(e, t) {
  if (typeof e != "string" || e.length > Math.ceil(Math.max(...t) / 3) * 4 || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) throw new Error("invalid protected HD base64");
  const n = Uint8Array.from(atob(e), (r) => r.charCodeAt(0));
  if (!t.includes(n.length) || btoa(String.fromCharCode(...n)) !== e) throw new Error("invalid protected HD field length/encoding");
  return n;
}
function WS(e, t) {
  if (t.v !== 1 || t.scheme !== "machine-aesgcm-v1") throw new Error("invalid protected HD envelope version/scheme");
  ri(e.nonce, [12]), ri(e.ciphertext, [112, 127, 131, 135, 139, 143]), ri(t.dek_nonce, [12]), ri(t.wrapped_dek, [48]);
}
const ih = { '"': 34, "\\": 92, "/": 47, b: 8, f: 12, n: 10, r: 13, t: 9 };
function GS(e) {
  if (typeof e != "string") return !1;
  let t = 0;
  const n = () => {
    for (; t < e.length && /[\x20\t\r\n]/.test(e[t]); ) t += 1;
  }, r = (a) => {
    if (e[t++] !== '"') return !1;
    let c = 0, d = a !== void 0;
    for (; t < e.length; ) {
      let l = e.charCodeAt(t++);
      if (l === 34) return d && c === a.length;
      if (l === 92) {
        if (t >= e.length) return !1;
        const u = e[t++];
        if (u === "u") {
          const f = e.slice(t, t + 4);
          if (f.length !== 4 || !/^[0-9a-fA-F]{4}$/.test(f)) return !1;
          l = Number.parseInt(f, 16), t += 4;
        } else {
          if (!Object.hasOwn(ih, u)) return !1;
          l = ih[u];
        }
      }
      (a === void 0 || c >= a.length || l !== a.charCodeAt(c)) && (d = !1), c += 1;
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
const uo = "hpke-x25519-hkdfsha256-aes256gcm-v1", sm = "avault:blind-box:v1", ZS = "avault:blind-box:aad:v1", ps = "machine-aesgcm-v1", Zc = 1, Yc = "ecdsa-secp256k1-recoverable", hs = "ed25519", lc = "ecdsa-secp256k1-der", Lu = "schnorr-secp256k1-bip340", ys = "schnorr-secp256k1-bip341-keypath", Ie = 32, uc = 12, Xc = 32, YS = "avault:protected-vmk:kek-passkey:v1", XS = /^[A-Za-z_][A-Za-z0-9_]*$/, JS = /^[A-Za-z_][A-Za-z0-9_]*(?:\.[a-z][a-z0-9_]{0,63})?$/, QS = "avault:protected-root-meta:v1", eA = new TextEncoder(), tA = new TextDecoder();
function Nu(e) {
  switch (e) {
    case hs:
    case Yc:
    case lc:
    case Lu:
    case ys:
      return e;
    default:
      throw new Error("unsupported signing scheme");
  }
}
function Qn(e) {
  if (e === void 0 || e === "secp256k1") return "secp256k1";
  if (e === "ed25519") return e;
  throw new Error("unsupported signing curve");
}
function zu(e) {
  if (Nu(e), e === hs) throw new Error("Ed25519 requires exact-message signing, not a digest");
}
function Oe(e, t = "bytes") {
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
function Qe(e) {
  const t = Oe(e), n = new ArrayBuffer(t.byteLength);
  return new Uint8Array(n).set(t), t.fill(0), n;
}
function We(e) {
  return eA.encode(e);
}
function fc(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(fc).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${fc(t[n])}`).join(",")}}`;
}
function di(e) {
  const t = new Uint8Array(e);
  return crypto.getRandomValues(t), t;
}
function X(e) {
  const t = Oe(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return t.fill(0), btoa(n);
}
function te(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = t.padEnd(Math.ceil(t.length / 4) * 4, "=");
  return Uint8Array.from(atob(n), (r) => r.charCodeAt(0));
}
function $t(e) {
  return Ke(e.startsWith("0x") ? e.slice(2) : e);
}
function oh(e) {
  return /^(0x)?[0-9a-fA-F]+$/.test(e) && (e.startsWith("0x"), e.length % 2 === 0) ? $t(e) : te(e);
}
function nA(e) {
  return q(Oe(e));
}
function Mu(e, t = "bytes") {
  return Oe(e, t);
}
function Ae(e, t, n) {
  if (e.length !== t)
    throw new Error(`${n} must be ${t} bytes`);
}
function Gt(e) {
  e && new Uint8Array(e).fill(0);
}
async function pc(e, t, n, r) {
  let i, o, s, a;
  try {
    i = Qe(e), o = Qe(t), s = Qe(n), a = r ? Qe(r) : void 0;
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
    Gt(i), Gt(o), Gt(s), Gt(a);
  }
}
async function Jc(e, t, n, r) {
  let i, o, s, a;
  try {
    i = Qe(e), o = Qe(t), s = Qe(n), a = r ? Qe(r) : void 0;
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
    Gt(i), Gt(o), Gt(s), Gt(a);
  }
}
async function rA(e, t, n, r) {
  let i, o, s;
  try {
    i = Qe(e), o = Qe(t), s = Qe(n);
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
    Gt(i), Gt(o), Gt(s);
  }
}
async function am(e, t) {
  const n = Oe(e, "passkey PRF output");
  try {
    const r = Oe(t, "passkey PRF salt");
    try {
      if (n.length === 0)
        throw new Error("passkey PRF output is empty");
      return Ae(r, Xc, "passkey PRF salt"), await rA(n, r, We(YS), Ie);
    } finally {
      r.fill(0);
    }
  } finally {
    n.fill(0);
  }
}
function iA() {
  return di(Ie);
}
function cm() {
  return di(Xc);
}
function oA(e) {
  const t = Oe(e, "passkey PRF salt");
  try {
    return Ae(t, Xc, "passkey PRF salt"), { prf: { eval: { first: Qe(t) } } };
  } finally {
    t.fill(0);
  }
}
function dt(e) {
  const t = typeof e == "string" ? JSON.parse(e) : e;
  if (t?.v !== Zc || !Array.isArray(t.copies))
    throw new Error("invalid protected wrap_meta");
  return t;
}
async function sA(e, t) {
  const n = Oe(e, "VMK"), r = di(uc);
  let i, o;
  try {
    Ae(n, Ie, "VMK"), o = Oe(t.prfSalt, "passkey PRF salt"), Ae(o, Xc, "passkey PRF salt"), i = await am(t.prfOutput, o);
    const s = await pc(i, r, n);
    return {
      kind: "passkey",
      kdf: "webauthn-prf-hkdf-sha256",
      prf_salt: X(o),
      nonce: X(r),
      wrapped: X(s),
      ...t.credentialId ? { credential_id: t.credentialId } : {}
    };
  } finally {
    i?.fill(0), o?.fill(0), n.fill(0);
  }
}
async function dm(e, t) {
  const n = Oe(e, "VMK");
  try {
    if (Ae(n, Ie, "VMK"), t.length === 0)
      throw new Error("at least one protected unlock factor is required");
    const r = [];
    for (const i of t)
      r.push(await sA(n, i));
    return JSON.stringify({ v: Zc, copies: r });
  } finally {
    n.fill(0);
  }
}
async function aA(e, t) {
  const n = te(e.prf_salt);
  if (t.prfSalt && X(t.prfSalt) !== e.prf_salt)
    throw n.fill(0), new Error("passkey PRF salt does not match copy");
  const r = await am(t.prfOutput, n);
  try {
    return await Jc(r, te(e.nonce), te(e.wrapped));
  } finally {
    r.fill(0), n.fill(0);
  }
}
async function Rs(e, t) {
  const n = dt(e);
  for (const r of n.copies)
    try {
      if (r.kind === "passkey") {
        const i = await aA(r, t);
        try {
          return Ae(i, Ie, "VMK"), i;
        } catch (o) {
          throw i.fill(0), o;
        }
      }
    } catch {
    }
  throw new Error("no protected VMK copy could be unwrapped");
}
function Kn(e) {
  return dt(e).copies.filter((t) => t.kind === "passkey").map((t) => ({
    prfSalt: te(t.prf_salt),
    ...t.credential_id ? { credentialId: t.credential_id } : {}
  }));
}
function lm(e, t) {
  const n = dt(e);
  return JSON.stringify({
    ...n,
    rp_id: t.rpId,
    vault_user_handle: t.vaultUserHandle
  });
}
function Du(e) {
  const t = dt(e);
  return delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, JSON.stringify(t);
}
function Ku(e) {
  if (e.kind === "hd-seed") {
    if (e.publicKey !== void 0 || e.curve !== void 0 || !e.hd) throw new Error("invalid protected HD context");
    return bi(e.hd);
  }
  if (e.hd !== void 0) throw new Error("protected HD table requires HD metadata");
  if (!e.kind) {
    if (e.curve !== void 0) throw new Error("protected record curve requires keypair metadata");
    return;
  }
  const t = Qn(e.curve);
  if (e.kind === "static") {
    if (e.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (e.kind === "keypair") {
    if (typeof e.publicKey != "string" || e.publicKey.length === 0)
      throw new Error("keypair protected record requires a public key");
    return t === "ed25519" && Wu(e.publicKey), {
      kind: "keypair",
      public_key: e.publicKey.toLowerCase(),
      ...t === "ed25519" ? { curve: t } : {}
    };
  }
  throw new Error("unsupported protected record kind");
}
function cA(e) {
  if (e === void 0) return;
  if (typeof e != "object" || e === null)
    throw new Error("protected record metadata is invalid");
  const t = e;
  if (t.kind === "hd-seed") return bi(t);
  if (t.curve !== void 0 && t.curve !== "ed25519")
    throw new Error("protected record metadata curve is invalid");
  if (t.kind === "static") {
    if (t.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (t.kind === "keypair")
    return Ku({ kind: "keypair", publicKey: t.public_key, curve: t.curve });
  throw new Error("protected record metadata kind is invalid");
}
function Fr(e, t) {
  return t?.kind === "hd-seed" ? { name: e, kind: "hd-seed", hd: bi(t) } : {
    name: e,
    ...t ? { kind: t.kind } : {},
    ...t?.public_key ? { publicKey: t.public_key } : {},
    ...t?.curve ? { curve: t.curve } : {}
  };
}
function Fu(e) {
  return We(
    fc({
      domain: "avault:protected-record:aad:v2",
      name: e.kind === "keypair" || e.kind === "hd-seed" ? Or(e.name) : Zn(e.name),
      scheme: e.scheme ?? ps,
      version: e.version ?? Zc,
      record: Ku(e) ?? null
    })
  );
}
async function li(e, t, n) {
  const r = Oe(t, "VMK"), i = di(Ie);
  let o;
  try {
    Ae(r, Ie, "VMK"), o = Oe(e, "value");
    const s = Fu(n), a = di(uc), c = await pc(i, a, o, s), d = di(uc), l = await pc(r, d, i, s);
    return {
      ciphertext: X(c),
      nonce: X(a),
      dek_nonce: X(d),
      wrapped_dek: X(l)
    };
  } finally {
    i.fill(0), r.fill(0), o?.fill(0);
  }
}
async function ju(e, t, n) {
  const r = Oe(t, "VMK");
  try {
    Ae(r, Ie, "VMK");
    const i = await Jc(
      r,
      te(e.dek_nonce),
      te(e.wrapped_dek),
      Fu(n)
    );
    try {
      return Ae(i, Ie, "DEK"), i;
    } catch (o) {
      throw i.fill(0), o;
    }
  } finally {
    r.fill(0);
  }
}
async function wn(e, t, n) {
  const r = await ju(e, t, n);
  try {
    return await Jc(
      r,
      te(e.nonce),
      te(e.ciphertext),
      Fu(n)
    );
  } finally {
    r.fill(0);
  }
}
function ui(e, t, n) {
  const r = dt(t);
  if ("dek_nonce" in r || "wrapped_dek" in r)
    throw new Error("vmk wrap_meta must not already carry a wrapped DEK");
  if ("scheme" in r && r.scheme !== ps)
    throw new Error("protected wrap_meta has unsupported scheme");
  const i = n ? Ku(n) : void 0;
  return {
    ciphertext: e.ciphertext,
    nonce: e.nonce,
    wrap_meta: JSON.stringify({
      ...r,
      scheme: ps,
      ...i ? { record_meta: i } : {},
      dek_nonce: e.dek_nonce,
      wrapped_dek: e.wrapped_dek
    })
  };
}
function xt(e) {
  const t = GS(e.wrap_meta), n = dt(t ? dc(e.wrap_meta) : e.wrap_meta);
  if (n.record_meta?.kind === "hd-seed") {
    const c = t ? n : dc(e.wrap_meta);
    WS(e, c);
  }
  const { dek_nonce: r, wrapped_dek: i, record_meta: o, ...s } = n;
  if (typeof r != "string" || typeof i != "string")
    throw new Error("protected record wrap_meta is missing the wrapped DEK");
  const a = cA(o);
  return {
    sealed: { ciphertext: e.ciphertext, nonce: e.nonce, dek_nonce: r, wrapped_dek: i },
    vmkWrapMeta: JSON.stringify(s),
    ...a ? { recordMetadata: a } : {}
  };
}
function um(e) {
  const t = { ...dt(e) };
  return delete t.root_meta, delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, delete t.scheme, We(fc({ domain: QS, vault: t }));
}
async function fm(e, t, n) {
  const r = di(uc), i = We(JSON.stringify(t));
  try {
    const o = await pc(e, r, i, um(n));
    return { v: 1, nonce: X(r), ciphertext: X(o) };
  } finally {
    i.fill(0);
  }
}
async function fo(e, t) {
  const n = dt(e).root_meta;
  if (!n) return null;
  if (n.v !== 1 || typeof n.nonce != "string" || typeof n.ciphertext != "string")
    throw new Error("invalid protected root metadata");
  const r = await Jc(t, te(n.nonce), te(n.ciphertext), um(e));
  try {
    const i = JSON.parse(tA.decode(r));
    if (typeof i != "object" || i === null) throw new Error("invalid protected root metadata");
    return i;
  } finally {
    r.fill(0);
  }
}
function pm(e, t) {
  const n = dt(e);
  return JSON.stringify({ ...n, root_meta: t });
}
function hm() {
  return new h1({
    kem: new A1(),
    kdf: new y1(),
    aead: new Yx()
  });
}
function Vu(e) {
  return te(typeof e == "string" ? e : e.public_key);
}
async function ym(e) {
  const t = await crypto.subtle.digest("SHA-256", Qe(e));
  return q(new Uint8Array(t));
}
async function dA(e) {
  return ym(Vu(e));
}
function lA(e) {
  if (!e.fingerprint)
    throw new Error("protected DEK release requires a pinned avault public key fingerprint");
  return e;
}
async function uA(e) {
  const t = lA(e), n = Vu(t);
  if (Ae(n, Ie, "avault public key"), await ym(n) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  return t;
}
async function fA(e, t, n) {
  const r = hm(), i = Vu(t);
  if (Ae(i, Ie, "avault public key"), typeof t != "string" && t.fingerprint && await dA(t) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  const o = await r.kem.deserializePublicKey(i), s = typeof e == "string" ? We(e) : Oe(e, "plaintext");
  try {
    const a = await r.seal(
      { recipientPublicKey: o, info: We(sm) },
      s,
      mm(n)
    );
    return {
      scheme: uo,
      enc: X(new Uint8Array(a.enc)),
      ct: X(new Uint8Array(a.ct))
    };
  } finally {
    s.fill(0);
  }
}
async function wm() {
  const e = hm(), t = await e.kem.generateKeyPair();
  let n = t.privateKey;
  const r = new Uint8Array(await e.kem.serializePublicKey(t.publicKey));
  Ae(r, Ie, "standard upgrade public key");
  const i = X(r), o = q(new Uint8Array(await crypto.subtle.digest("SHA-256", Qe(r)))), s = async (a, c) => {
    if (!n)
      throw new Error("standard upgrade keypair has been destroyed");
    if (a.scheme !== uo)
      throw new Error("unsupported blind-box scheme");
    const d = te(a.enc), l = te(a.ct), u = await e.open(
      {
        recipientKey: n,
        enc: Qe(d),
        info: We(sm)
      },
      Qe(l),
      Qe(mm(c))
    );
    return new Uint8Array(u);
  };
  return {
    publicKeyB64: i,
    publicKeySha256: o,
    async openRaw(a, c, d) {
      const l = await vA(c, d, r);
      return s(a, l);
    },
    async openKeypairRaw(a, c, d, l, u) {
      const f = await kA(
        c,
        d,
        l,
        u,
        r
      );
      return s(a, f);
    },
    async openHdSeedRaw(a, c, d, l) {
      const u = await AA(
        c,
        d,
        l,
        r
      );
      return s(a, u);
    },
    destroy() {
      const a = n?.key;
      a instanceof Uint8Array && a.fill(0), n = null, r.fill(0);
    }
  };
}
function Or(e) {
  if (typeof e != "string" || !XS.test(e))
    throw new Error("vault secret name must match ^[A-Za-z_][A-Za-z0-9_]*$");
  return e;
}
function Zn(e) {
  if (typeof e != "string" || !JS.test(e))
    throw new Error("vault record name must match ^[A-Za-z_][A-Za-z0-9_]*(\\.[a-z][a-z0-9_]{0,63})?$");
  return e;
}
function jt(e, t) {
  if (typeof e != "string" || e.trim() === "")
    throw new Error(`${t} is required`);
  return e;
}
function qu(e) {
  const t = typeof e == "string" ? $t(e) : Oe(e, "digest");
  return Ae(t, Ie, "digest"), t;
}
function pA(e) {
  const t = typeof e == "string" ? $t(e) : Oe(e, "private key");
  try {
    if (Ae(t, Ie, "private key"), !he.utils.isValidSecretKey(t))
      throw new Error("invalid secp256k1 private key");
    return t;
  } catch (n) {
    throw t.fill(0), n;
  }
}
function Br(e, t) {
  return typeof e == "string" ? $t(e) : Oe(e, t);
}
function Er(e) {
  const t = Br(e, "operation hash");
  return Ae(t, Ie, "operation hash"), t;
}
function hc(e, t) {
  if (typeof e == "number" && (!Number.isSafeInteger(e) || e < 0))
    throw new Error(`${t} out of bounds`);
  const n = typeof e == "bigint" ? e : BigInt(e);
  if (n < 0n || n > 0xffffffffffffffffn)
    throw new Error(`${t} out of bounds`);
  return n;
}
function gm(e, t) {
  const n = hc(e, t), r = new Uint8Array(8);
  return new DataView(r.buffer).setBigUint64(0, n, !1), r;
}
function hA(e) {
  return gm(e, "approval expiry");
}
function sh(e) {
  const t = Oe(e.nonce, "approval nonce");
  if (t.length < 16 || t.length > 128)
    throw new Error("approval nonce must be 16..128 bytes");
  return { approvalNonce: t, approvalExpiresAtUnix: hc(e.expiresAtUnix, "approval expiry") };
}
function Pt(e, t) {
  const n = Oe(t);
  if (n.length > 4294967295)
    throw new Error("blind-box AAD field is too large");
  e.push(n.length >>> 24 & 255, n.length >>> 16 & 255, n.length >>> 8 & 255, n.length & 255), e.push(...n);
}
function yA(e) {
  switch (e.purpose) {
    case "seal":
      return wA(e.name);
    case "standard-reveal":
      return {
        purpose: "standard-reveal",
        name: Zn(e.name),
        requestId: jt(e.requestId, "request id"),
        operationHash: Er(e.operationHash)
      };
    case "standard-upgrade-keypair":
      return {
        purpose: "standard-upgrade-keypair",
        name: Or(e.name),
        requestId: jt(e.requestId, "request id"),
        curve: Qn(e.curve),
        operationHash: Er(e.operationHash)
      };
    case "standard-upgrade-hd-seed":
      return {
        purpose: "standard-upgrade-hd-seed",
        name: Or(e.name),
        requestId: jt(e.requestId, "request id"),
        operationHash: Er(e.operationHash)
      };
    case "agent-deliver": {
      const t = sh({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-deliver",
        name: Zn(e.name),
        grantId: jt(e.grantId, "grant id"),
        ttlSecs: hc(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: Er(e.operationHash)
      };
    }
    case "agent-sign": {
      zu(e.signScheme);
      const t = sh({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-sign",
        name: Or(e.name),
        grantId: jt(e.grantId, "grant id"),
        signScheme: e.signScheme,
        digest: qu(e.digest),
        ttlSecs: hc(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: Er(e.operationHash)
      };
    }
    default:
      throw new Error("unsupported blind-box context purpose");
  }
}
function wA(e) {
  return { purpose: "seal", name: Zn(e) };
}
async function gA(e) {
  const t = Er(e.operationHash), n = await mA(e.name, e.ttlSecs);
  if (q(t) !== q(n))
    throw new Error("operation hash does not match release operation fields");
}
async function Qc(e) {
  const t = [];
  for (const n of e)
    Pt(t, typeof n == "string" ? We(n) : Oe(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new Uint8Array(t)));
}
async function mA(e, t) {
  return Qc(["agent-deliver", Zn(e), gm(t, "ttl seconds")]);
}
async function bA(e, t, n) {
  const r = typeof n == "string" ? te(n) : Oe(n, "recipient public key");
  return Ae(r, Ie, "recipient public key"), Qc([
    "standard-reveal",
    jt(e, "request id"),
    Zn(t),
    r
  ]);
}
async function vA(e, t, n) {
  const r = Zn(t), i = jt(e, "request id");
  return {
    purpose: "standard-reveal",
    name: r,
    requestId: i,
    operationHash: await bA(
      i,
      r,
      n
    )
  };
}
async function xA(e, t, n, r, i) {
  const o = Qn(n), s = Br(r, "expected public key");
  Ae(s, o === "ed25519" ? 32 : 33, "expected public key");
  const a = typeof i == "string" ? te(i) : Oe(i, "recipient public key");
  return Ae(a, Ie, "recipient public key"), Qc([
    "standard-upgrade-keypair",
    jt(e, "request id"),
    Or(t),
    o,
    s,
    a
  ]);
}
async function kA(e, t, n, r, i) {
  const o = Or(t), s = jt(e, "request id"), a = Qn(n);
  return {
    purpose: "standard-upgrade-keypair",
    name: o,
    requestId: s,
    curve: a,
    operationHash: await xA(
      s,
      o,
      a,
      r,
      i
    )
  };
}
async function SA(e, t, n, r) {
  const i = Br(n.evm, "expected account0 evm public key"), o = Br(n.bitcoin, "expected account0 bitcoin public key"), s = Br(n.solana, "expected account0 solana public key");
  Ae(i, 33, "expected account0 evm public key"), Ae(o, 33, "expected account0 bitcoin public key"), Ae(s, 32, "expected account0 solana public key");
  const a = typeof r == "string" ? te(r) : Oe(r, "recipient public key");
  return Ae(a, Ie, "recipient public key"), Qc([
    "standard-upgrade-hd-seed",
    jt(e, "request id"),
    Or(t),
    "hd-seed",
    i,
    o,
    s,
    a
  ]);
}
async function AA(e, t, n, r) {
  const i = Or(t), o = jt(e, "request id");
  return {
    purpose: "standard-upgrade-hd-seed",
    name: i,
    requestId: o,
    operationHash: await SA(
      o,
      i,
      n,
      r
    )
  };
}
function mm(e) {
  const t = yA(e), n = t.purpose === "agent-deliver" || t.purpose === "agent-sign" ? t : null, r = t.purpose === "standard-reveal" || t.purpose === "standard-upgrade-keypair" || t.purpose === "standard-upgrade-hd-seed" ? t : null, i = new Uint8Array(), o = [...We(ZS)];
  return Pt(o, We(t.purpose)), Pt(o, We(t.name)), Pt(o, We(ps)), Pt(o, new Uint8Array([Zc])), Pt(o, n ? We(n.grantId) : r ? We(r.requestId) : i), Pt(o, i), Pt(
    o,
    t.purpose === "agent-sign" ? We(t.signScheme) : t.purpose === "standard-upgrade-keypair" ? We(t.curve) : t.purpose === "standard-upgrade-hd-seed" ? We("hd-seed") : i
  ), Pt(o, t.purpose === "agent-sign" ? qu(t.digest) : i), Pt(o, n ? Oe(n.approvalNonce, "approval nonce") : i), Pt(o, n ? hA(n.approvalExpiresAtUnix) : i), Pt(
    o,
    n ? Er(n.operationHash) : r ? Er(r.operationHash) : i
  ), new Uint8Array(o);
}
async function EA(e, t, n, r, i) {
  if (r.kind !== void 0 && r.kind !== "static")
    throw new Error("protected DEK release requires a static protected record");
  if (Zn(r.name) !== Zn(i.name))
    throw new Error("protected DEK release context name does not match record name");
  await gA(i);
  const o = await uA(n), s = await ju(e, t, r);
  try {
    return await fA(s, o, i);
  } finally {
    s.fill(0);
  }
}
function _A(e = "secp256k1") {
  if (Qn(e) === "ed25519") {
    const n = ht.utils.randomSecretKey();
    try {
      return { privateKey: n, publicKey: q(ht.getPublicKey(n)) };
    } catch (r) {
      throw n.fill(0), r;
    }
  }
  const t = he.utils.randomSecretKey();
  return { privateKey: t, publicKey: q(he.getPublicKey(t, !0)) };
}
function ah(e) {
  return $t(e.toString(16).padStart(Ie * 2, "0"));
}
function ws(e, t, n, r = {}) {
  if (zu(n), !r || typeof r != "object" || Array.isArray(r) || Object.keys(r).some((s) => s !== "schnorrAuxRand"))
    throw new Error("unsupported signing option; script trees are not supported");
  const i = pA(e);
  let o;
  try {
    const s = qu(t);
    if (n === Yc) {
      const a = he.sign(s, i, { prehash: !1, lowS: !0, format: "recovered" });
      return {
        scheme: n,
        signature: q(a.slice(1)),
        recovery_id: a[0] ?? null
      };
    }
    if (n === lc)
      return {
        scheme: n,
        signature: q(he.sign(s, i, { prehash: !1, lowS: !0, format: "der" })),
        recovery_id: null
      };
    if (n === Lu) {
      o = r.schnorrAuxRand !== void 0 ? Br(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Ie)), Ae(o, Ie, "schnorr aux randomness");
      const a = kr.sign(s, i, o);
      if (!kr.verify(a, s, kr.getPublicKey(i))) throw new Error("signing self-verification failed");
      return { scheme: n, signature: q(a), recovery_id: null };
    }
    if (n === ys) {
      const a = he.getPublicKey(i, !0), c = Gu(a.slice(1));
      let d = BigInt(`0x${q(i)}`);
      a[0] === 3 && (d = Vo - d);
      const l = BigInt(`0x${q(kr.utils.taggedHash("TapTweak", a.slice(1)))}`);
      if (l >= Vo) throw new Error("invalid taproot tweak");
      let u = (d + l) % Vo;
      if (u === 0n) throw new Error("invalid taproot signing key");
      let f = ah(u);
      try {
        c.toBytes(!0)[0] === 3 && (u = Vo - u, f.fill(0), f = ah(u)), o = r.schnorrAuxRand !== void 0 ? Br(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Ie)), Ae(o, Ie, "schnorr aux randomness");
        const p = kr.sign(s, f, o);
        if (!kr.verify(p, s, c.toBytes(!0).slice(1))) throw new Error("Taproot signing self-verification failed");
        return { scheme: n, signature: q(p), recovery_id: null };
      } finally {
        f.fill(0);
      }
    }
    throw new Error("unsupported signing scheme");
  } finally {
    o?.fill(0), i.fill(0);
  }
}
async function IA(e, t, n, r, i, o = {}) {
  if (n.kind !== "keypair" || !n.publicKey)
    throw new Error("protected signing requires a keypair protected record");
  if (zu(i), Qn(n.curve) !== "secp256k1") throw new Error("digest signing requires a secp256k1 protected record");
  const s = await wn(e, t, n);
  try {
    if (q(he.getPublicKey(s, !0)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return ws(s, r, i, o);
  } finally {
    s.fill(0);
  }
}
function yc(e, t) {
  const n = xu(t), r = Br(e, "Ed25519 seed");
  try {
    Ae(r, Ie, "Ed25519 seed");
    const i = ht.sign(n, r);
    if (!ht.verify(i, n, ht.getPublicKey(r), { zip215: !1 }))
      throw new Error("Ed25519 signing self-verification failed");
    return { scheme: hs, signature: q(i), recovery_id: null };
  } finally {
    r.fill(0);
  }
}
function Wu(e) {
  if (!/^[0-9a-fA-F]{64}$/.test(e)) throw new Error("expected a 32-byte Ed25519 public key");
  const t = $t(e);
  if (!ht.utils.isValidPublicKey(t, !1)) throw new Error("invalid Ed25519 public key");
  return t;
}
async function TA(e, t, n, r) {
  if (n.kind !== "keypair" || n.curve !== "ed25519" || !n.publicKey)
    throw new Error("exact-message signing requires an Ed25519 keypair protected record");
  const i = xu(r);
  if (i.length === 0) throw new Error("protected Ed25519 message must not be empty");
  Wu(n.publicKey);
  const o = await wn(e, t, n);
  try {
    if (Ae(o, Ie, "Ed25519 seed"), q(ht.getPublicKey(o)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return yc(o, i);
  } finally {
    o.fill(0);
  }
}
function wc(e) {
  return km(Wu(e));
}
function bm(e) {
  const t = e.rootMetadata?.daemon?.verificationKeys?.find(
    (n) => n.alg === "ed25519" && n.keyId === e.keyId
  );
  if (!t)
    throw new Error("daemon verification key is not pinned");
  return ht.verify(oh(e.signature), We(e.message), oh(t.publicKey));
}
function vm(e) {
  const t = $t(e.trim());
  if (t.length === 33 && (t[0] === 2 || t[0] === 3) && he.utils.isValidPublicKey(t))
    return t;
  if (t.length === 65 && t[0] === 4 && he.utils.isValidPublicKey(t))
    return he.Point.fromBytes(t).toBytes(!0);
  throw new Error("expected a valid secp256k1 public key");
}
const PA = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", OA = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", BA = 1, RA = 734539939, Vo = BigInt("0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141");
function CA(e) {
  return vu(ne(e));
}
function xm(e) {
  const t = ne(ne(e)).slice(0, 4), n = new Uint8Array(e.length + t.length);
  return n.set(e), n.set(t, e.length), km(n);
}
function km(e) {
  let t = BigInt(`0x${q(e)}`), n = "";
  for (; t > 0n; ) {
    const i = Number(t % 58n);
    t /= 58n, n = PA[i] + n;
  }
  let r = 0;
  for (const i of e) {
    if (i !== 0) break;
    r += 1;
  }
  return "1".repeat(r) + n;
}
function $A(e) {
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
function UA(e) {
  return [...e].map((t) => t.charCodeAt(0) >>> 5).concat([0], [...e].map((t) => t.charCodeAt(0) & 31));
}
function HA(e, t, n) {
  const r = UA(e).concat(t), i = $A(r.concat([0, 0, 0, 0, 0, 0])) ^ n;
  return [0, 1, 2, 3, 4, 5].map((o) => i >>> 5 * (5 - o) & 31);
}
function LA(e, t, n) {
  let r = 0, i = 0;
  const o = [], s = (1 << n) - 1;
  for (const a of e)
    for (r = r << t | a, i += t; i >= n; )
      i -= n, o.push(r >>> i & s);
  return i && o.push(r << n - i & s), o;
}
function Al(e, t, n) {
  const r = t === 0 ? BA : RA, i = [t].concat(LA(n, 8, 5));
  return `${e}1${i.concat(HA(e, i, r)).map((o) => OA[o]).join("")}`;
}
function Sm(e) {
  const t = e.toLowerCase(), n = q(Qa(We(t)));
  return [...t].map((r, i) => /[a-f]/.test(r) && Number.parseInt(n[i], 16) >= 8 ? r.toUpperCase() : r).join("");
}
function Gu(e) {
  const t = BigInt(`0x${q(kr.utils.taggedHash("TapTweak", e))}`);
  if (t >= Vo) throw new Error("invalid taproot tweak");
  const n = he.Point.fromBytes(new Uint8Array([2, ...e])), r = t === 0n ? n : n.add(he.Point.BASE.multiply(t));
  if (r.equals(he.Point.ZERO)) throw new Error("invalid taproot output key");
  return r;
}
function Am(e) {
  return Gu(vm(e).slice(1)).toBytes(!0).slice(1);
}
function Rr(e) {
  const t = vm(e), n = he.Point.fromBytes(t), r = n.toBytes(!1).slice(1), i = Qa(r), o = CA(t), s = new Uint8Array(21);
  s[0] = 0, s.set(o, 1);
  const a = n.toBytes(!1).slice(1, 33), c = Gu(a);
  return {
    eth: `0x${Sm(q(i.slice(-20)))}`,
    btc_legacy: xm(s),
    btc_segwit: Al("bc", 0, o),
    btc_taproot: Al("bc", 1, c.toBytes(!1).slice(1, 33))
  };
}
const Zu = {
  windowSeconds: 600,
  strictApprovals: !1,
  parentValueSealAllowed: !0
};
let El = { ...Zu };
function NA(e) {
  return e === 300 || e === 600 || e === 1800 ? e : Zu.windowSeconds;
}
function zA(e, t) {
  if (e === 300 || e === 600 || e === 1800) return e;
  throw new g("invalid_payload", `${t}.windowSeconds must be 300, 600, or 1800`);
}
function Yu(e, t = "policy") {
  if (typeof e != "object" || e === null) throw new g("invalid_payload", `${t} must be an object`);
  const n = e;
  if (typeof n.strictApprovals != "boolean") throw new g("invalid_payload", `${t}.strictApprovals must be a boolean`);
  if (typeof n.parentValueSealAllowed != "boolean")
    throw new g("invalid_payload", `${t}.parentValueSealAllowed must be a boolean`);
  return {
    windowSeconds: zA(n.windowSeconds, t),
    strictApprovals: n.strictApprovals,
    parentValueSealAllowed: n.parentValueSealAllowed
  };
}
function MA(e) {
  if (typeof e != "object" || e === null) return { ...Zu };
  const t = e;
  return {
    windowSeconds: NA(t.windowSeconds),
    strictApprovals: t.strictApprovals === !0,
    parentValueSealAllowed: t.parentValueSealAllowed !== !1
  };
}
function Xu(e) {
  return El = MA(e), El;
}
function et() {
  return { ...El };
}
const DA = "avibe-vault-lock:v1:", V = {
  vmk: null,
  wrapMeta: null,
  freshSetup: !1,
  scopeId: null
};
let jn = null, po = null, fi = null, gs = null, _l = null, Yn = 0;
const gc = /* @__PURE__ */ new Set(), es = /* @__PURE__ */ new Set();
let Di = 0, Em = null;
const Il = /* @__PURE__ */ new Set();
function ed(e) {
  return Il.add(e), () => {
    Il.delete(e);
  };
}
function _m(e) {
  for (const t of Il)
    try {
      t(e);
    } catch {
    }
}
function KA(e) {
  Em = e;
}
function ch() {
  return V.vmk ? "unlocked" : V.wrapMeta ? "locked" : "needs-setup";
}
function Im(e) {
  Em?.({
    state: ch(),
    ...jn !== null && ch() === "unlocked" ? { expiresAt: jn } : {},
    reason: e
  });
}
function Ju() {
  fi !== null && (clearTimeout(fi), fi = null);
}
function ho() {
  gs?.close(), gs = null, _l = null;
}
function FA(e) {
  const t = { scopeId: e };
  es.add(t), td(e);
  let n = !1;
  return () => {
    n || (n = !0, es.delete(t), !V.vmk && bt.size === 0 && es.size === 0 && ho());
  };
}
function Tm(e) {
  const t = new TextEncoder().encode(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return btoa(n).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function jA(e) {
  let t = 2166136261;
  for (let n = 0; n < e.length; n += 1)
    t ^= e.charCodeAt(n), t = Math.imul(t, 16777619) >>> 0;
  return t.toString(16).padStart(8, "0");
}
function Qu(e) {
  const t = dt(e);
  return typeof t.vault_user_handle == "string" && t.vault_user_handle.length > 0 ? Tm(t.vault_user_handle) : `wrap-${jA(e)}`;
}
function VA(e) {
  return Tm(e);
}
function td(e) {
  if (typeof window > "u" || typeof BroadcastChannel > "u" || !e) {
    ho();
    return;
  }
  const t = `${DA}${e}`;
  _l !== t && (ho(), _l = t, gs = new BroadcastChannel(t), gs.onmessage = (n) => {
    const r = n.data;
    r?.type === "lock" && r.scopeId === e && St({ broadcast: !1, reason: "manual-lock" });
  });
}
function qA() {
  V.scopeId && (td(V.scopeId), gs?.postMessage({ type: "lock", scopeId: V.scopeId }));
}
function un() {
  return new Error("vault-operation-aborted");
}
function Pm(e = {}) {
  Yn += 1;
  for (const t of gc)
    t.abort(un());
  gc.clear();
  for (const [t, n] of bt)
    e.preserveAutoLockOperations && n.surviveAutoLock || (t.abort(un()), bt.delete(t));
}
function ft(e) {
  const t = { ...dt(e) };
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return t;
}
function pn(e, t) {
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
function Nr(e, t) {
  return pn(ft(e), ft(t));
}
function Yi(e) {
  return ms(), !V.vmk || !V.wrapMeta ? !1 : Nr(V.wrapMeta, e);
}
const bt = /* @__PURE__ */ new Map();
function Om(e) {
  if (bt.size === 0) return;
  const t = ft(e);
  for (const [n, r] of bt)
    pn(r.root, t) || n.abort(un());
}
function Po(e, t = {}) {
  ms();
  const n = ft(e);
  if (V.wrapMeta && !pn(ft(V.wrapMeta), n) || (Lt(e), !V.wrapMeta || !pn(ft(V.wrapMeta), n))) throw un();
  for (const d of bt.keys()) d.abort(un());
  bt.clear();
  const r = ++Di, i = Yn, o = t.surviveAutoLock === !0, s = o ? dh() : Tl(), a = dh(), c = new AbortController();
  return bt.set(c, { root: n, surviveAutoLock: o }), td(V.scopeId), {
    freshSetup: s,
    signal: c.signal,
    assertCurrent: () => {
      if (ms(), c.signal.aborted || r !== Di || !o && i !== Yn || !o && s !== Tl() || !V.wrapMeta || !pn(ft(V.wrapMeta), n)) throw un();
    },
    lockIfCurrent: (d = {}) => c.signal.aborted || r !== Di ? !1 : Bm(i, n, d),
    release: (d = {}) => {
      const l = !d.completed && !c.signal.aborted && r === Di && a && !V.vmk && V.freshSetup && V.wrapMeta !== null && pn(ft(V.wrapMeta), n);
      bt.delete(c), c.abort(un()), l && Rm(), !V.vmk && bt.size === 0 && es.size === 0 && ho();
    }
  };
}
function Bm(e, t, n = {}) {
  return e !== Yn || !V.vmk || !V.wrapMeta || !pn(ft(V.wrapMeta), t) ? !1 : (St(n), !0);
}
function Rm() {
  V.wrapMeta = null, V.freshSetup = !1, V.scopeId = null;
}
function WA(e = {}) {
  V.vmk?.fill(0), V.vmk = null, jn = null, po = null, Ju(), !e.preserveLockChannel && es.size === 0 && ho(), V.freshSetup && !e.preserveFreshSetupRoot && Rm();
}
function GA() {
  return jn !== null && Date.now() >= jn;
}
function ms() {
  return V.vmk && GA() ? (St({ broadcast: !1, reason: "auto-lock" }), !1) : V.vmk !== null;
}
function Cm(e) {
  const t = setTimeout(() => {
    fi !== t || po !== e || e.epoch !== Yn || !V.vmk || (fi = null, St({ broadcast: !1, reason: "auto-lock" }));
  }, Math.max(0, e.expiresAt - Date.now()));
  fi = t;
}
function $m(e, t = et()) {
  if (!V.vmk)
    throw new Error("vault VMK is not loaded");
  const n = t.windowSeconds * 1e3;
  return jn = Date.now() + n, po = { epoch: Yn, expiresAt: jn, pendingCommits: 0 }, Ju(), Cm(po), Im(e), jn;
}
function ZA() {
  const e = po;
  if (!V.vmk || !e) return () => {
  };
  e.pendingCommits += 1, Ju();
  let t = !1;
  return () => {
    if (!t && (t = !0, e.pendingCommits -= 1, !(po !== e || e.epoch !== Yn || !V.vmk || e.pendingCommits !== 0 || fi !== null))) {
      if (e.expiresAt <= Date.now()) {
        St({ broadcast: !1, reason: "auto-lock" });
        return;
      }
      Cm(e);
    }
  };
}
function YA(e) {
  if (e instanceof g && e.retryable) return !0;
  const t = e instanceof Error ? e.message : String(e);
  return t === "operation-cancelled" || t === "operation-superseded" || t === "passkey-cancelled" || t === "vault-operation-aborted";
}
function XA(e) {
  if (e.signal.aborted || e.epoch !== Yn || !V.vmk)
    throw un();
}
async function vi(e, t = {}) {
  if (!ms() || !V.vmk || !V.wrapMeta)
    throw new Error("vault-locked");
  const n = V.wrapMeta, r = t.expectedWrapMeta === void 0 ? void 0 : ft(t.expectedWrapMeta);
  if (r !== void 0 && !pn(ft(n), r)) throw un();
  const i = new Uint8Array(V.vmk), o = Yn, s = Di, a = new AbortController();
  gc.add(a), r !== void 0 && bt.set(a, { root: r, surviveAutoLock: !1 });
  const c = {
    epoch: o,
    signal: a.signal,
    assertCurrent: () => XA(c)
  };
  let d = null;
  try {
    c.assertCurrent();
    const l = await e(i, n, c);
    return c.assertCurrent(), t.renewOnSuccess !== !1 && $m("renew"), c.assertCurrent(), t.beforeSuccess && (d = ZA(), await t.beforeSuccess(), c.assertCurrent(), d(), d = null), l;
  } catch (l) {
    throw YA(l) || (r !== void 0 ? !a.signal.aborted && s === Di && Bm(o, r, { broadcast: !0, reason: "manual-lock" }) : St({ broadcast: !0, reason: "manual-lock" })), l;
  } finally {
    d?.(), gc.delete(a), bt.delete(a), i.fill(0);
  }
}
function Tl() {
  return V.vmk !== null && V.freshSetup;
}
function dh() {
  return V.freshSetup && V.wrapMeta !== null;
}
function Um(e) {
  Pm(), _m({ kind: "commit", wrapMeta: e.wrapMeta }), V.vmk?.fill(0), V.vmk = e.vmk, V.wrapMeta = e.wrapMeta, V.freshSetup = e.freshSetup, V.scopeId = e.scopeId, td(e.scopeId);
  const t = { state: "unlocked", expiresAt: $m("unlock", e.policy) };
  if (e.onCommitted) {
    const n = Po(e.wrapMeta);
    try {
      e.onCommitted(n);
    } catch (r) {
      throw n.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), n.release(), r;
    }
  }
  return t;
}
function Hm(e, t) {
  e.broadcast && qA();
  const n = e.reason === "auto-lock", r = n && V.freshSetup && [...bt.values()].some((i) => i.surviveAutoLock);
  return Pm({ preserveAutoLockOperations: n }), _m(t), WA({
    preserveFreshSetupRoot: r,
    preserveLockChannel: n && bt.size > 0
  }), Im(e.reason ?? "manual-lock"), { state: "locked" };
}
function St(e = {}) {
  return Hm(e, { kind: e.reason === "unload" ? "unload" : "lock" });
}
function Lt(e) {
  ms();
  const t = e ? Du(e) : void 0;
  if (t && Om(t), V.vmk)
    return {
      state: "unlocked",
      expiresAt: jn ?? void 0,
      ...V.freshSetup ? { freshSetup: !0 } : {}
    };
  if (t) {
    const n = V.wrapMeta !== null && pn(ft(V.wrapMeta), ft(t));
    V.freshSetup && !n && (V.freshSetup = !1), V.wrapMeta = t, V.scopeId = Qu(t);
  }
  return V.wrapMeta ? { state: "locked" } : { state: "needs-setup" };
}
function ef(e) {
  const t = Du(e), n = Qu(t), r = V.wrapMeta !== null && pn(ft(V.wrapMeta), ft(t));
  return Om(t), V.freshSetup && !r && (V.freshSetup = !1), V.vmk && !r && Hm({ broadcast: !1, reason: "manual-lock" }, { kind: "root-switch", wrapMeta: t }), V.wrapMeta = t, V.scopeId = n, { wrapMeta: t, scopeId: n };
}
function JA() {
  St({ broadcast: !1, reason: "unload" }), ho();
}
const wa = "Avibe Vault", lh = "avibe-vault";
function yi(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function gn(e) {
  const t = new ArrayBuffer(e.byteLength);
  return new Uint8Array(t).set(e), t;
}
function Lm() {
  return gn(crypto.getRandomValues(new Uint8Array(32)));
}
function Nm(e) {
  try {
    return te(e);
  } catch {
    return null;
  }
}
function nd(e, t) {
  if (e instanceof ArrayBuffer || ArrayBuffer.isView(e))
    return gn(Mu(e));
  if (typeof e == "string") {
    const n = Nm(e);
    return gn(n ?? new TextEncoder().encode(e));
  }
  if (Array.isArray(e))
    return gn(Uint8Array.from(e));
  throw new Error("webauthn bytes are missing");
}
function Cd(e) {
  if (typeof e != "object" || e === null || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null)
    throw new Error("invalid webauthn creation options object");
  return e;
}
function QA(e) {
  if (typeof e != "string" || e.length === 0 || e.length > 88 || !/^[A-Za-z0-9+/_-]+={0,2}$/.test(e) || /[+/]/.test(e) && /[-_]/.test(e))
    throw new Error("invalid webauthn user.id encoding");
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = Nm(t);
  if (!n || n.byteLength === 0 || n.byteLength > 64)
    throw new Error("webauthn user.id must be 1-64 bytes");
  const r = X(n);
  if (t !== r && t !== r.replace(/=+$/, ""))
    throw new Error("invalid webauthn user.id encoding");
  return gn(n);
}
function eE(e) {
  const t = nd(e);
  if (t.byteLength === 0 || t.byteLength > 64)
    throw new Error("vault user handle must be 1-64 bytes");
  return t;
}
function mc(e) {
  if (Array.isArray(e))
    return e.map((t) => {
      const n = yi(t);
      if (!n || n.type !== "public-key")
        throw new Error("invalid WebAuthn credential descriptor");
      return {
        type: "public-key",
        id: nd(n.id),
        ...Array.isArray(n.transports) ? { transports: n.transports } : {}
      };
    });
}
function uh(e) {
  return !Array.isArray(e) || e.length === 0 ? [
    { type: "public-key", alg: -7 },
    { type: "public-key", alg: -257 }
  ] : e.map((t) => {
    const n = yi(t);
    if (!n || n.type !== "public-key" || typeof n.alg != "number")
      throw new Error("invalid WebAuthn pubKeyCredParams");
    return { type: "public-key", alg: n.alg };
  });
}
function fh(e) {
  return {
    ...yi(e) ?? {},
    residentKey: "required",
    userVerification: "required"
  };
}
function ph(e) {
  if (e === "none" || e === "indirect" || e === "direct" || e === "enterprise") return e;
}
function hh(e, t) {
  const n = yi(e) ?? {}, r = yi(n.prf) ?? {};
  return {
    ...n,
    prf: t ? { ...r, eval: { first: gn(t) } } : r
  };
}
function Ze() {
  return window.location.hostname;
}
function tf(e) {
  const t = e.authzCreationOptions === void 0 ? void 0 : Cd(e.authzCreationOptions), n = t && Object.prototype.hasOwnProperty.call(t, "webauthn") ? Cd(t.webauthn) : t, r = typeof t?.challenge_id == "string" ? t.challenge_id : void 0, i = yi(n?.rp), o = typeof i?.id == "string" ? i.id : void 0;
  if (o && o !== e.rpId)
    throw new Error("webauthn rp_id does not match sandbox host");
  if (!n)
    return {
      options: {
        rp: { name: wa, id: e.rpId },
        user: {
          id: eE(e.vaultUserHandle),
          name: e.vaultUserHandle || lh,
          displayName: e.displayName || wa
        },
        challenge: Lm(),
        pubKeyCredParams: uh(void 0),
        authenticatorSelection: fh(void 0),
        extensions: hh(void 0, e.prfSalt)
      }
    };
  const s = Cd(n.user);
  return {
    options: {
      rp: {
        name: typeof i?.name == "string" ? i.name : wa,
        id: e.rpId
      },
      user: {
        id: QA(s.id),
        name: typeof s.name == "string" ? s.name : e.vaultUserHandle || lh,
        displayName: typeof s.displayName == "string" ? s.displayName : e.displayName || wa
      },
      challenge: nd(n.challenge),
      pubKeyCredParams: uh(n.pubKeyCredParams),
      authenticatorSelection: fh(n.authenticatorSelection),
      extensions: hh(n.extensions, e.prfSalt),
      ...mc(n.excludeCredentials) ? { excludeCredentials: mc(n.excludeCredentials) } : {},
      ...typeof n.timeout == "number" ? { timeout: n.timeout } : {},
      ...ph(n.attestation) ? { attestation: ph(n.attestation) } : {}
    },
    ...r ? { challengeId: r } : {}
  };
}
function tE(e) {
  if (e.length === 0) throw new Error("passkey-not-configured");
  if (e.length > 1) throw new Error("passkey-multiple-not-supported");
  return e[0];
}
function zm(e, t, n) {
  const r = tE(e), i = {
    challenge: n ? gn(n) : Lm(),
    rpId: t,
    userVerification: "required",
    extensions: oA(r.prfSalt)
  };
  return r.credentialId && (i.allowCredentials = [
    {
      type: "public-key",
      id: gn(te(r.credentialId))
    }
  ]), i;
}
function nE(e, t, n) {
  const r = {
    challenge: gn(n),
    rpId: t,
    userVerification: "required"
  }, i = e.filter((o) => o.credentialId).map((o) => ({ type: "public-key", id: gn(te(o.credentialId)) }));
  return i.length > 0 && (r.allowCredentials = i), r;
}
function rE(e, t = Ze()) {
  const n = yi(e);
  if (!n) throw new Error("webauthn assertion options are missing");
  const r = typeof n.rpId == "string" ? n.rpId : typeof n.rp_id == "string" ? n.rp_id : void 0;
  if (r && r !== t)
    throw new Error("webauthn rpId does not match sandbox host");
  return {
    challenge: nd(n.challenge),
    rpId: t,
    userVerification: "required",
    ...mc(n.allowCredentials) ? { allowCredentials: mc(n.allowCredentials) } : {},
    ...typeof n.timeout == "number" ? { timeout: n.timeout } : {}
  };
}
function nf(e, t) {
  return {
    publicKey: e,
    ...t ? { signal: t } : {}
  };
}
function Mm(e) {
  return {
    id: e.id,
    rawId: X(e.rawId),
    type: e.type
  };
}
function Dm(e) {
  const t = e.response, n = typeof t.getTransports == "function" ? t.getTransports() : [];
  return {
    ...Mm(e),
    response: {
      clientDataJSON: X(t.clientDataJSON),
      attestationObject: X(t.attestationObject),
      transports: n
    }
  };
}
function Oo(e) {
  const t = e.response;
  return {
    ...Mm(e),
    response: {
      clientDataJSON: X(t.clientDataJSON),
      authenticatorData: X(t.authenticatorData),
      signature: X(t.signature),
      userHandle: t.userHandle ? X(t.userHandle) : null
    }
  };
}
function Km(e) {
  const n = e?.getClientExtensionResults()?.prf?.results?.first;
  if (!n) throw new Error("passkey-prf-unavailable");
  const r = Mu(n, "passkey PRF output");
  if (r.byteLength === 0) throw new Error("passkey-prf-unavailable");
  return r;
}
async function yo(e, t, n) {
  const r = await navigator.credentials.get(
    nf(zm(e, t), n)
  );
  if (!r) throw new Error("passkey-cancelled");
  const i = Km(r), o = X(r.rawId), s = e.find((a) => a.credentialId === o);
  return { prfOutput: i, prfSalt: s?.prfSalt ?? e[0].prfSalt, credentialId: o };
}
async function bc(e, t, n, r, i) {
  const o = zm(e, t, n);
  i !== void 0 && (o.timeout = i);
  const s = await navigator.credentials.get(
    nf(o, r)
  );
  if (!s) throw new Error("passkey-cancelled");
  const a = Km(s), c = X(s.rawId), d = e.find((l) => l.credentialId === c);
  return {
    prfOutput: a,
    prfSalt: d?.prfSalt ?? e[0].prfSalt,
    credentialId: c,
    assertion: Oo(s)
  };
}
async function iE(e, t, n, r) {
  if (!await navigator.credentials.get(
    nf(nE(e, t, n), r)
  )) throw new Error("passkey-cancelled");
}
async function oE(e) {
  const t = await navigator.credentials.get({
    publicKey: rE(e)
  });
  if (!t) throw new Error("passkey-cancelled");
  return Oo(t);
}
const sE = /ancestor|not the same as its|cross-?origin|different origin/i;
function Fm(e) {
  return typeof e?.name == "string" ? e.name : "";
}
function aE(e) {
  return e instanceof Error || typeof e?.message == "string" ? e.message : typeof e == "string" ? e : "";
}
function jm(e) {
  const t = Fm(e);
  return t === "SecurityError" || t === "NotSupportedError" || sE.test(aE(e));
}
function Vm(e) {
  return Fm(e) === "NotAllowedError" && !jm(e);
}
function rf(e) {
  const { options: t, challengeId: n } = tf(e);
  return navigator.credentials.create({
    publicKey: t
  }).then((i) => {
    if (!i) throw new Error("passkey-cancelled");
    const o = X(i.rawId), s = Dm(i), a = e.authzCreationOptions !== void 0;
    return {
      credentialId: o,
      ...a ? { authzRegistration: n ? { challenge_id: n, credential: s } : s } : {}
    };
  });
}
async function cE(e) {
  const { options: t, challengeId: n } = tf({
    rpId: e.rpId,
    vaultUserHandle: e.vaultUserHandle,
    displayName: e.displayName,
    authzCreationOptions: e.authzCreationOptions,
    prfSalt: e.prfSalt
  }), r = await navigator.credentials.create({
    publicKey: t,
    ...e.abortSignal ? { signal: e.abortSignal } : {}
  });
  if (!r) throw new Error("passkey-cancelled");
  const i = X(r.rawId), o = Dm(r), s = n ? { challenge_id: n, credential: o } : o, a = typeof r.getClientExtensionResults == "function" ? r.getClientExtensionResults() : void 0, c = a?.prf?.results?.first;
  if (c) {
    const l = Mu(c, "passkey PRF output");
    if (l.byteLength === 0) throw new Error("passkey-prf-unavailable");
    return { credentialId: i, authzRegistration: s, prfOutput: l, prfSalt: e.prfSalt };
  }
  if (a?.prf?.enabled === !1)
    throw new Error("passkey-prf-unavailable");
  const d = await yo([{ credentialId: i, prfSalt: e.prfSalt }], e.rpId, e.abortSignal);
  return { credentialId: i, authzRegistration: s, prfOutput: d.prfOutput, prfSalt: d.prfSalt };
}
const Pl = {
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
    "passkeyRotate.vault": "Vault",
    "passkeyRotate.tap1Step": "Change Passkey · 1 of 3",
    "passkeyRotate.tap1Title": "Confirm with old Passkey",
    "passkeyRotate.tap1ProtectedItems": "Protected items",
    "passkeyRotate.tap1ProtectedCountOne": "1 item, unchanged",
    "passkeyRotate.tap1ProtectedCountMany": "{{count}} items, unchanged",
    "passkeyRotate.tap1Confirm": "Confirm with old Passkey",
    "passkeyRotate.tap2Step": "Change Passkey · 2 of 3",
    "passkeyRotate.tap2Waiting": "Preparing next step…",
    "passkeyRotate.tap2Title": "Create new Passkey",
    "passkeyRotate.tap2OldPasskey": "Old Passkey",
    "passkeyRotate.tap2OldPasskeyValue": "Still works until verification succeeds",
    "passkeyRotate.tap2Confirm": "Create new Passkey",
    "passkeyRotate.tap3Step": "Change Passkey · 3 of 3",
    "passkeyRotate.tap3Title": "Verify with new Passkey",
    "passkeyRotate.tap3AfterVerify": "After verification",
    "passkeyRotate.tap3AfterVerifyValue": "Old Passkey is deactivated",
    "passkeyRotate.tap3Confirm": "Verify with new Passkey",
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
    "passkeyRotate.vault": "保险库",
    "passkeyRotate.tap1Step": "更换通行密钥 · 第 1 次，共 3 次",
    "passkeyRotate.tap1Title": "用旧通行密钥确认",
    "passkeyRotate.tap1ProtectedItems": "保护档条目",
    "passkeyRotate.tap1ProtectedCountOne": "{{count}} 个，原样不变",
    "passkeyRotate.tap1ProtectedCountMany": "{{count}} 个，原样不变",
    "passkeyRotate.tap1Confirm": "用旧通行密钥确认",
    "passkeyRotate.tap2Step": "更换通行密钥 · 第 2 次，共 3 次",
    "passkeyRotate.tap2Waiting": "正在准备下一步…",
    "passkeyRotate.tap2Title": "创建新的通行密钥",
    "passkeyRotate.tap2OldPasskey": "旧通行密钥",
    "passkeyRotate.tap2OldPasskeyValue": "试开成功前照常能用",
    "passkeyRotate.tap2Confirm": "创建新的通行密钥",
    "passkeyRotate.tap3Step": "更换通行密钥 · 第 3 次，共 3 次",
    "passkeyRotate.tap3Title": "用新通行密钥试开",
    "passkeyRotate.tap3AfterVerify": "试开成功后",
    "passkeyRotate.tap3AfterVerifyValue": "旧通行密钥停用",
    "passkeyRotate.tap3Confirm": "用新通行密钥试开",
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
let vc = "en";
function dE(e) {
  return e === "zh" ? "zh" : "en";
}
function lE(e) {
  const t = dE(e);
  return t === vc ? !1 : (vc = t, !0);
}
function uE() {
  return vc;
}
function fE(e) {
  return typeof e == "string" && Object.hasOwn(Pl.en, e);
}
function J(e, t = {}) {
  const n = Pl[vc], r = Pl.en;
  return (n[e] ?? r[e] ?? e).replace(/\{\{(\w+)\}\}/g, (o, s) => String(t[s] ?? ""));
}
function pE(e) {
  return JSON.stringify(e ?? {});
}
function yh(e) {
  if (!e) return {};
  try {
    const t = JSON.parse(e);
    return typeof t == "object" && t !== null ? t : {};
  } catch {
    return {};
  }
}
function ke(e, t, n) {
  e.dataset.i18nKey = t, e.dataset.i18nParams = pE(n), e.textContent = J(t, n);
}
function xe(e, t) {
  delete e.dataset.i18nKey, delete e.dataset.i18nParams, e.textContent = t;
}
function hE(e = document) {
  e.querySelectorAll("[data-i18n-key]").forEach((t) => {
    const n = t.dataset.i18nKey;
    n && (t.textContent = J(n, yh(t.dataset.i18nParams)));
  }), e.querySelectorAll("[data-i18n-placeholder-key]").forEach((t) => {
    const n = t.dataset.i18nPlaceholderKey;
    n && (t.placeholder = J(n, yh(t.dataset.i18nPlaceholderParams)));
  });
}
function qm(e) {
  return {
    title: "policyDowngrade.title",
    subtitle: { text: e.target.name },
    confirmLabel: "policyDowngrade.confirm",
    policyDowngrade: e
  };
}
function fn(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
function Tt(e, t, n = "mono") {
  const r = fn("div", "review-field"), i = fn("span", "review-label");
  ke(i, e);
  const o = fn("div", "review-value"), s = fn("span", n === "word" ? "review-word" : "review-mono");
  return typeof t == "string" ? xe(s, t) : ke(s, t.key, t.params), o.append(s), r.append(i, o), r;
}
function ga(e, t) {
  const n = fn("p", t);
  return ke(n, e), n;
}
function yE(e, t) {
  xe(e, "");
  const { target: n } = t, r = fn("div", "review policy-downgrade-review");
  r.append(n.protection === "standard" ? ga("policyDowngrade.standardWarning", "review-warning") : ga("policyDowngrade.protectedNotice", "review-info"));
  const i = fn("div", "review-summary");
  i.append(
    Tt("policyDowngrade.setting", { key: "policyDowngrade.settingValue" }, "word"),
    Tt("policyDowngrade.key", n.name),
    Tt("policyDowngrade.tier", { key: n.protection === "standard" ? "policyDowngrade.standard" : "policyDowngrade.protected" }, "word")
  ), n.account !== null && i.append(
    Tt("policyDowngrade.account", n.accountName !== null ? { key: "policyDowngrade.accountNamed", params: { index: n.account, name: n.accountName } } : { key: "policyDowngrade.accountUnnamed", params: { index: n.account } }, "word"),
    Tt("policyDowngrade.appliesTo", { key: "policyDowngrade.appliesToValue" }, "word")
  ), r.append(i, ga("policyDowngrade.onlyPolicy", "confirmation-note"));
  const o = fn("details", "review-details"), s = fn("summary", "review-details-toggle");
  ke(s, "policyDowngrade.details");
  const a = fn("div", "review-details-body"), c = [
    ["eth", "policyDowngrade.eth"],
    ["btc_legacy", "policyDowngrade.btcLegacy"],
    ["btc_segwit", "policyDowngrade.btcSegwit"],
    ["btc_taproot", "policyDowngrade.btcTaproot"],
    ["solana", "policyDowngrade.solana"]
  ];
  a.append(ga("policyDowngrade.serverFacts", "confirmation-note"));
  for (const [d, l] of c) {
    const u = n.addresses[d];
    u !== null ? a.append(Tt(l, u)) : n.signerKind === "hd-seed" && a.append(Tt(l, { key: "policyDowngrade.notUsed" }));
  }
  a.append(
    Tt("policyDowngrade.recordId", n.secretId),
    Tt("policyDowngrade.identity", n.identitySha256),
    Tt("policyDowngrade.revision", t.change.revision),
    Tt("policyDowngrade.expires", t.expiresAt),
    Tt("policyDowngrade.challengeId", t.challengeId)
  ), o.append(s, a), r.append(o), e.append(r);
}
const Wm = {
  sol: { symbol: "SOL", baseUnit: "lamports", decimals: 9 },
  eth: { symbol: "ETH", baseUnit: "wei", decimals: 18 },
  btc: { symbol: "BTC", baseUnit: "sats", decimals: 8 }
}, of = /^(?:0|[1-9][0-9]*)$/;
function Gm(e, t) {
  if (t === 0) return e;
  const n = e.padStart(t + 1, "0"), r = n.slice(-t).replace(/0+$/, "");
  return `${n.slice(0, -t)}${r ? `.${r}` : ""}`;
}
function wh(e, t, n) {
  const { symbol: r, baseUnit: i, decimals: o } = Wm[t];
  if (!of.test(e) || n === "base") return `${e} ${i}`;
  const s = `${Gm(e, o)} ${r}`;
  return n === "symbol" ? s : `${s} (${e} ${i})`;
}
const wE = 253402300799n;
function gE(e) {
  if (!of.test(e) || e.length > 12 || BigInt(e) > wE) return null;
  const t = new Date(Number(e) * 1e3).toISOString(), n = t.slice(17, 19);
  return `${t.slice(0, 10)} ${t.slice(11, 16)}${n === "00" ? "" : `:${n}`} UTC`;
}
const xc = 8, kc = 6, gh = 28;
function mh(e, t) {
  if (!t || e.length <= xc + kc + 2) {
    const r = fe("span", "review-mono");
    return xe(r, e), r;
  }
  const n = fe("button", "review-mono review-elided");
  return n.type = "button", n.setAttribute("aria-expanded", "false"), n.title = e, xe(n, `${e.slice(0, xc)}…${e.slice(-kc)}`), n.addEventListener("click", () => {
    n.getAttribute("aria-expanded") !== "true" && (n.setAttribute("aria-expanded", "true"), xe(n, e));
  }), n;
}
function fe(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
const mE = "http://www.w3.org/2000/svg";
function ma(e, t) {
  const n = document.createElementNS(mE, e);
  for (const [r, i] of Object.entries(t)) n.setAttribute(r, i);
  return n;
}
function bh() {
  const e = ma("svg", {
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
    ma("path", { d: "M10.3 3.9 2.4 17.5A2 2 0 0 0 4.1 20.5h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" }),
    ma("path", { d: "M12 9v4.5" }),
    ma("path", { d: "M12 17h.01" })
  ), e;
}
function bE(e) {
  if (!e.notes?.length) return null;
  const t = fe("span", "review-notes");
  for (const n of e.notes) {
    const r = fe("span", "review-note");
    typeof n == "string" ? ke(r, n) : ke(r, n.key, { count: n.count }), t.append(r);
  }
  return t;
}
function $d(e, t = "review-label") {
  const n = fe(e.heading ? "p" : "span", t), r = {
    ...e.index === void 0 ? {} : { index: e.index },
    ...e.name === void 0 ? {} : { name: e.name }
  };
  return ke(n, e.label, Object.keys(r).length > 0 ? r : void 0), n;
}
function vE(e, t) {
  const n = fe("button", "review-copy");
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
function ba(e, t = !1) {
  if (e.heading) return $d(e, "review-subheading");
  const n = fe("div", e.raw ? "review-field review-field-raw" : "review-field"), r = bE(e);
  if (e.raw) {
    const c = fe("div", "review-raw-head"), d = fe("pre", "review-raw");
    return xe(d, e.value), c.append($d(e)), r && c.append(r), c.append(vE(d, e.value)), n.append(c, d), n;
  }
  const i = fe("div", "review-value"), o = e.decimals !== void 0 && of.test(e.value) ? Gm(e.value, e.decimals) : null, s = e.time ? gE(e.value) : null, a = t && e.shownAs ? 0 : e.native ? wh(e.value, e.native, e.unit).length : o !== null || e.time ? gh + 1 : t && e.elide && e.value.length > xc + kc + 2 ? xc + kc + 1 : e.value.length;
  if (t && e.to === void 0 && a + (e.secondary?.length ?? 0) <= gh && n.classList.add("review-field-inline"), t && e.shownAs) {
    const c = fe("span", "review-word");
    ke(c, e.shownAs), i.append(c);
  } else if (e.native) {
    const c = fe("span", "review-mono");
    xe(c, wh(e.value, e.native, e.unit)), i.append(c);
  } else if (o !== null) {
    const c = fe("span", "review-mono");
    xe(c, o);
    const d = fe("span", "review-exact");
    ke(d, "review.amount.baseUnitsDecimals", { value: e.value, count: e.decimals }), i.append(c, d);
  } else if (e.time) {
    const c = fe("span", "review-mono");
    xe(c, s ?? e.value);
    const d = fe("span", "review-exact");
    s === null ? ke(d, "review.time.noDate") : ke(d, "review.time.raw", { value: e.value }), i.append(c, d);
  } else
    i.append(mh(e.value, t && e.elide === !0));
  if (e.secondary !== void 0) {
    const c = fe("span", "review-mono review-secondary");
    xe(c, e.secondary), i.append(c);
  }
  if (e.to !== void 0) {
    const c = fe("span", "review-arrow");
    xe(c, "→"), i.append(c, mh(e.to, t));
  }
  return r && i.append(r), n.append($d(e), i), n;
}
function vh(e, t, n) {
  const r = fe("section", "review-group"), i = fe("h2", "review-group-title");
  return ke(i, e, t === void 0 ? void 0 : { index: t }), r.append(i, ...n), r;
}
function xE(e, t, n = {}) {
  xe(e, "");
  const r = fe("div", "review"), i = fe("div", "review-heading"), o = fe("p", "review-kind");
  if (ke(o, t.kind), i.append(o), n.session) {
    const l = fe("p", "review-session"), u = fe("span", "review-session-label");
    ke(u, "context.session");
    const f = fe("span", "review-session-value");
    xe(f, n.session), l.append(u, f), i.append(l);
  }
  r.append(i);
  for (const l of t.warnings ?? []) {
    const u = fe("p", "review-warning"), f = fe("span", "review-warning-text");
    ke(f, l), u.append(bh(), f), r.append(u);
  }
  if (t.undecoded) {
    const l = fe("p", "review-notice"), u = fe("span", "review-notice-text");
    ke(u, "sign.blindNotice"), l.append(bh(), u), r.append(l);
  }
  const s = fe("div", "review-summary");
  s.append(...t.summary.map((l) => ba(l, !0)), ba(t.signer, !0)), r.append(s);
  const a = fe("details", "review-details"), c = fe("summary", "review-details-toggle");
  ke(c, "review.details");
  const d = fe("div", "review-details-body");
  t.details.forEach((l, u) => {
    const f = l.fields.map((p) => ba(p));
    d.append(vh(l.title, l.index, u === 0 ? [ba(t.signer), ...f] : f));
  }), n.rows && d.append(vh("review.group.request", void 0, [n.rows])), a.append(c, d), r.append(a), e.append(r);
}
function je(e) {
  throw new Error(`signing review is malformed: ${e}`);
}
function Sc(e, t, n) {
  (typeof e != "object" || e === null || Array.isArray(e)) && je(`${n} must be an object`);
  const r = e;
  for (const i of Object.keys(r)) t.includes(i) || je(`${n}.${i} is not a review field`);
  return r;
}
function ii(e, t, n) {
  return (!fE(e) || !e.startsWith(`${t}.`)) && je(`${n} must be a ${t} translation key`), e;
}
function Ol(e, t) {
  if (e !== void 0)
    return (typeof e != "number" || !Number.isSafeInteger(e) || e < 0) && je(`${t} must be a non-negative integer`), e;
}
function qo(e, t) {
  return Array.isArray(e) || je(`${t} must be a list`), e;
}
const kE = 4096, SE = /^[A-Za-z_][A-Za-z0-9_]{0,63} \([a-z][a-z0-9[\]]{0,31}\)$/;
function Ud(e, t) {
  const n = Sc(e, ["label", "index", "name", "value", "native", "unit", "decimals", "time", "to", "secondary", "elide", "shownAs", "notes", "raw", "heading"], t), r = Ol(n.index, `${t}.index`);
  n.name !== void 0 && (typeof n.name != "string" || (n.label === "review.field.typedField" ? n.name.length > kE : !SE.test(n.name))) && je(`${t}.name is not a valid field name`), typeof n.value != "string" && je(`${t}.value must be a string`), n.native !== void 0 && !Object.hasOwn(Wm, n.native) && je(`${t}.native is not a native currency`), n.unit !== void 0 && (n.native === void 0 || n.unit !== "symbol" && n.unit !== "base") && je(`${t}.unit is not a unit of its currency`), n.decimals !== void 0 && (typeof n.decimals != "number" || !Number.isInteger(n.decimals) || n.decimals < 0 || n.decimals > 255 || n.native !== void 0) && je(`${t}.decimals must be an encoded decimal count`), n.time !== void 0 && (n.time !== "unix-seconds" || n.native !== void 0 || n.decimals !== void 0) && je(`${t}.time is not a time form`), n.to !== void 0 && typeof n.to != "string" && je(`${t}.to must be a string`), n.secondary !== void 0 && typeof n.secondary != "string" && je(`${t}.secondary must be a string`), n.elide !== void 0 && typeof n.elide != "boolean" && je(`${t}.elide must be a boolean`);
  const i = n.shownAs === void 0 ? void 0 : ii(n.shownAs, "review.value", `${t}.shownAs`);
  n.raw !== void 0 && typeof n.raw != "boolean" && je(`${t}.raw must be a boolean`), n.heading !== void 0 && typeof n.heading != "boolean" && je(`${t}.heading must be a boolean`), n.heading && (n.value !== "" || n.native !== void 0 || n.decimals !== void 0 || n.time !== void 0 || n.notes !== void 0 || n.raw !== void 0 || n.to !== void 0 || n.secondary !== void 0 || n.elide !== void 0 || i !== void 0) && je(`${t} is a heading and cannot carry a value`);
  const o = n.notes === void 0 ? void 0 : qo(n.notes, `${t}.notes`).map((s, a) => {
    const c = `${t}.notes[${a}]`;
    if (typeof s == "string") return ii(s, "review.note", c);
    const d = Sc(s, ["key", "count"], c), l = Ol(d.count, `${c}.count`);
    return l === void 0 && je(`${c}.count is required`), { key: ii(d.key, "review.note", `${c}.key`), count: l };
  });
  return {
    label: ii(n.label, "review.field", `${t}.label`),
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
function Zm(e) {
  const t = Sc(e, ["kind", "signer", "summary", "undecoded", "warnings", "details"], "review");
  typeof t.undecoded != "boolean" && je("review.undecoded must be a boolean");
  const n = t.warnings === void 0 ? void 0 : qo(t.warnings, "review.warnings").map((r, i) => ii(r, "review.warning", `review.warnings[${i}]`));
  return {
    kind: ii(t.kind, "review.kind", "review.kind"),
    signer: Ud(t.signer, "review.signer"),
    summary: qo(t.summary, "review.summary").map((r, i) => Ud(r, `review.summary[${i}]`)),
    undecoded: t.undecoded,
    ...n === void 0 ? {} : { warnings: n },
    details: qo(t.details, "review.details").map((r, i) => {
      const o = `review.details[${i}]`, s = Sc(r, ["title", "index", "fields"], o), a = Ol(s.index, `${o}.index`);
      return {
        title: ii(s.title, "review.group", `${o}.title`),
        ...a === void 0 ? {} : { index: a },
        fields: qo(s.fields, `${o}.fields`).map((c, d) => Ud(c, `${o}.fields[${d}]`))
      };
    })
  };
}
function Ym(e, t = {}) {
  return {
    title: "standardReveal.title",
    subtitle: { text: "" },
    confirmLabel: "standardReveal.confirm",
    standardReveal: e,
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function AE(e, t) {
  xe(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  if (r.className = "compact-secret-name", xe(r, t.target.name), n.append(r), t.target.fields.length > 1 || t.target.fields.length === 1 && t.target.fields[0] !== "value") {
    const o = document.createElement("div");
    o.className = "compact-fields";
    for (const s of t.target.fields) {
      const a = document.createElement("span");
      a.className = "compact-field-chip", xe(a, s), o.append(a);
    }
    n.append(o);
  }
  e.append(n);
}
function Xm(e, t = {}) {
  return {
    title: "standardUpgrade.title",
    subtitle: { text: "" },
    confirmLabel: "standardUpgrade.confirm",
    standardUpgrade: e,
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function EE(e, t) {
  xe(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  r.className = "compact-secret-name", xe(r, t.target.name), n.append(r);
  const i = t.target.fields.length, o = document.createElement("div");
  o.className = "compact-fields";
  const s = document.createElement("span");
  s.className = "compact-field-chip", ke(s, i === 1 ? "standardUpgrade.fieldCountOne" : "standardUpgrade.fieldCountMany", { count: i }), o.append(s), n.append(o), e.append(n);
}
function zt(e) {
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
const _E = 512, Jm = "avibe-vault-signed-context-replay:v2", IE = "avibe-vault-signed-context-replay:v2", TE = "avibe-vault-signed-context-replay:v2", Zt = /* @__PURE__ */ new Map();
let xh = !1, Wo = null;
function Kt(e) {
  return typeof e == "object" && e !== null;
}
function Hn(e, t) {
  if (typeof e != "string" || e.length === 0) throw new g("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function Lo(e, t) {
  if (e !== void 0) {
    if (typeof e != "string") throw new g("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function Hd(e, t) {
  if (e !== void 0) {
    if (!Array.isArray(e) || !e.every((n) => typeof n == "string"))
      throw new g("invalid_payload", `${t} must be a string array`);
    return e;
  }
}
function PE(e, t) {
  if (e !== "static" && e !== "keypair") throw new g("invalid_payload", `${t} must be static or keypair`);
  return e;
}
function OE(e) {
  if (e !== "agent-deliver" && e !== "sign" && e !== "reveal")
    throw new g("invalid_payload", "context purpose is invalid");
  return e;
}
function Bl(e, t) {
  if (typeof e != "number" || !Number.isSafeInteger(e) || e < 0)
    throw new g("invalid_payload", `${t} must be a non-negative integer`);
  return e;
}
function BE(e, t) {
  if (!Array.isArray(e) || e.length < 16 || e.length > 128 || !e.every((n) => Number.isInteger(n) && n >= 0 && n <= 255))
    throw new g("invalid_payload", `${t} must contain 16..128 byte integers`);
  return e;
}
function sf(e, t) {
  if (!Kt(e)) throw new g(t, "agent delivery context.release must be an object");
  return {
    name: Hn(e.name, "context.release.name"),
    ttlSecs: Bl(e.ttlSecs, "context.release.ttlSecs"),
    approvalNonce: BE(e.approvalNonce, "context.release.approvalNonce"),
    approvalExpiresAtUnix: Bl(e.approvalExpiresAtUnix, "context.release.approvalExpiresAtUnix"),
    operationHash: Hn(e.operationHash, "context.release.operationHash")
  };
}
function le(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(le).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${le(t[n])}`).join(",")}}`;
}
function af(e) {
  const t = Kt(e) ? e : null;
  if (!t) throw new g("invalid_payload", "context must be an object");
  if (t.v !== 2) throw new g("invalid_payload", "context version must be 2");
  const n = OE(t.purpose);
  Hn(t.requestId, "context.requestId"), t.grantId !== void 0 && Lo(t.grantId, "context.grantId");
  const r = Kt(t.display) ? t.display : null;
  if (!r) throw new g("invalid_payload", "context.display must be an object");
  if (!Array.isArray(r.secrets) || r.secrets.length === 0)
    throw new g("invalid_payload", "context.display.secrets must be a non-empty array");
  r.secrets.forEach((c, d) => {
    if (!Kt(c)) throw new g("invalid_payload", `context.display.secrets[${d}] must be an object`);
    Hn(c.name, `context.display.secrets[${d}].name`), PE(c.kind, `context.display.secrets[${d}].kind`);
  }), r.sessionLabel !== void 0 && Lo(r.sessionLabel, "context.display.sessionLabel"), r.command !== void 0 && Lo(r.command, "context.display.command"), r.egress !== void 0 && Lo(r.egress, "context.display.egress");
  const i = r.source;
  if (i !== void 0) {
    if (!Kt(i)) throw new g("invalid_payload", "context.display.source must be an object");
    i.env !== void 0 && Hd(i.env, "context.display.source.env"), i.tags !== void 0 && Hd(i.tags, "context.display.source.tags"), i.skills !== void 0 && Hd(i.skills, "context.display.source.skills");
  }
  r.grantTtlSeconds !== void 0 && Bl(r.grantTtlSeconds, "context.display.grantTtlSeconds");
  const o = Kt(t.signature) ? t.signature : null;
  if (!o) throw new g("invalid_payload", "context.signature must be an object");
  if (o.alg !== "ed25519") throw new g("invalid_payload", "context signature alg must be ed25519");
  Hn(o.keyId, "context.signature.keyId"), Hn(o.value, "context.signature.value");
  const s = t.agent;
  if (s !== void 0) {
    if (!Kt(s)) throw new g("invalid_payload", "context.agent must be an object");
    const c = Kt(s.publicKey) ? s.publicKey : null;
    if (!c) throw new g("invalid_payload", "context.agent.publicKey must be an object");
    Hn(c.public_key, "context.agent.publicKey.public_key"), c.fingerprint !== void 0 && Lo(c.fingerprint, "context.agent.publicKey.fingerprint"), Hn(s.fingerprint, "context.agent.fingerprint");
  }
  const a = t.release;
  if (n === "agent-deliver") {
    const c = sf(a, "invalid_payload");
    if (r.grantTtlSeconds === void 0)
      throw new g("invalid_payload", "agent delivery context must display its release TTL");
    if (r.grantTtlSeconds !== c.ttlSecs)
      throw new g("invalid_payload", "signed release TTL does not match display TTL");
  } else if (a !== void 0 && !Kt(a))
    throw new g("invalid_payload", "context.release must be an object");
  return Hn(t.expiresAt, "context.expiresAt"), t;
}
function rd(e) {
  const { signature: t, ...n } = e;
  return le(n);
}
function cf(e) {
  if (e.context.purpose !== e.expectedPurpose)
    throw new g("invalid_context", `${e.expectedPurpose} context has the wrong purpose`);
  if (!e.context.display.secrets.some(
    (n) => n.name === e.secret.name && n.kind === e.secret.kind
  )) {
    const n = e.secret.kind === "keypair" ? "key" : "secret";
    throw new g("invalid_context", `${e.expectedPurpose} context does not cover the requested ${n}`);
  }
}
function Ac(e) {
  if (e.expectedPurpose && e.context.purpose !== e.expectedPurpose)
    throw new g("invalid_context", "signed context purpose does not match operation");
  const t = e.now ?? Date.now(), n = Date.parse(e.context.expiresAt);
  if (!Number.isFinite(n) || n <= t)
    throw new g("context_expired", "signed context is expired", !0);
  if (!bm({
    rootMetadata: e.rootMetadata,
    keyId: e.context.signature.keyId,
    signature: e.context.signature.value,
    message: rd(e.context)
  })) throw new g("invalid_context_signature", "signed context signature is invalid");
  if (e.context.purpose === "agent-deliver" && sf(e.context.release, "invalid_context").approvalExpiresAtUnix * 1e3 <= t)
    throw new g("context_expired", "signed release approval is expired", !0);
}
function df(e) {
  for (const [t, n] of Zt)
    n <= e && Zt.delete(t);
}
function RE() {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}
function wo() {
  return typeof window < "u";
}
function lf() {
  return new g("context_replay_state_unavailable", "signed context replay state is unavailable", !0);
}
function Qm(e) {
  const t = RE();
  if (!t && e && wo()) throw lf();
  return t;
}
function eb(e, t) {
  const n = /* @__PURE__ */ new Map();
  if (!Kt(e) || e.version !== 2 || !Array.isArray(e.entries)) return n;
  for (const r of e.entries) {
    if (!Array.isArray(r) || r.length !== 2) continue;
    const [i, o] = r;
    typeof i != "string" || i.length === 0 || typeof o != "number" || !Number.isFinite(o) || o > t && n.set(i, Math.max(n.get(i) ?? 0, o));
  }
  return n;
}
function uf(e = Date.now(), t = !1) {
  df(e);
  const n = Qm(t);
  if (n)
    try {
      n.setItem(Jm, JSON.stringify({ version: 2, entries: [...Zt] }));
    } catch {
      if (t && wo()) throw lf();
    }
}
function tb(e, t = Date.now(), n = !0) {
  for (const [r, i] of e)
    i > t && Zt.set(r, Math.max(Zt.get(r) ?? 0, i));
  n && uf(t);
}
function ff() {
  if (!(Wo || typeof BroadcastChannel > "u"))
    try {
      Wo = new BroadcastChannel(IE), Wo.addEventListener("message", (e) => {
        const t = Kt(e.data) ? e.data : null;
        !t || t.type !== "signed-context-consumed" || tb(eb({ version: 2, entries: t.entries }, Date.now()));
      });
    } catch {
      Wo = null;
    }
}
function CE(e = Date.now()) {
  xh || (ff(), nb(e, wo()), xh = !0);
}
function nb(e = Date.now(), t = !1) {
  ff();
  const n = Qm(t);
  if (n)
    try {
      tb(eb(JSON.parse(n.getItem(Jm) ?? "null"), e), e, !1), df(e);
    } catch {
      if (t && wo()) throw lf();
      uf(e);
    }
}
function $E(e) {
  ff();
  try {
    Wo?.postMessage({ type: "signed-context-consumed", entries: e });
  } catch {
  }
}
function UE() {
  const t = globalThis.navigator?.locks;
  return !t || typeof t != "object" || typeof t.request != "function" ? null : t;
}
async function HE(e) {
  const t = UE();
  if (t) return await t.request(TE, { mode: "exclusive" }, e);
  if (typeof window < "u")
    throw new g("context_replay_lock_unavailable", "signed context replay lock is unavailable", !0);
  return await e();
}
function rb(e, t) {
  CE(t);
  const n = /* @__PURE__ */ new Map();
  for (const r of e) {
    const i = Date.parse(r.expiresAt);
    if (!Number.isFinite(i) || i <= t)
      throw new g("context_expired", "signed context is expired", !0);
    n.set(r.requestId, Math.max(n.get(r.requestId) ?? 0, i));
  }
  df(t);
  for (const r of n.keys())
    if (Zt.has(r))
      throw new g("context_replayed", "signed context requestId was already used", !0);
  if (Zt.size + n.size > _E)
    throw new g("context_replay_cache_full", "signed context replay cache is full", !0);
  return n;
}
function go(e, t = Date.now()) {
  rb(e, t);
}
async function bs(e, t = Date.now()) {
  const n = [...e];
  await HE(() => {
    nb(t, wo());
    const r = rb(n, t), i = /* @__PURE__ */ new Map();
    for (const o of r.keys()) i.set(o, Zt.get(o));
    for (const [o, s] of r) Zt.set(o, s);
    try {
      uf(t, wo());
    } catch (o) {
      for (const [s, a] of i)
        a === void 0 ? Zt.delete(s) : Zt.set(s, a);
      throw o;
    }
    $E([...r]);
  });
}
async function LE(e, t) {
  if (e.purpose !== "agent-deliver") throw new g("invalid_context", "context is not an agent delivery");
  if (!e.grantId) throw new g("invalid_context", "agent delivery context is missing grantId");
  const n = sf(e.release, "invalid_context");
  if (n.name !== t) throw new g("invalid_context", "signed release name does not match release item");
  if (e.display.grantTtlSeconds === void 0 || e.display.grantTtlSeconds !== n.ttlSecs)
    throw new g("invalid_context", "signed release TTL does not match display TTL");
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
function NE(e) {
  if (!e.agent) throw new g("invalid_context", "agent delivery context is missing agent key");
  if (e.agent.publicKey.fingerprint && e.agent.publicKey.fingerprint !== e.agent.fingerprint)
    throw new g("invalid_context", "agent public key fingerprint mismatch");
  return { ...e.agent.publicKey, fingerprint: e.agent.fingerprint };
}
async function zE(e) {
  const t = e.map((n) => rd(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(le(t))));
}
function kh(e) {
  return le(e.display);
}
function pf(e, t) {
  try {
    const n = em(e.context.release?.derivation), r = t.accounts[n.account], i = n.chain === "bitcoin" ? n.address_type : void 0, o = i === "p2pkh" ? r.bitcoin_p2pkh : i === "p2wpkh" ? r.bitcoin_p2wpkh : r[n.chain], s = e.signingContext.kind, a = i === "p2tr" ? e.scheme === "schnorr-secp256k1-bip341-keypath" && s === "bitcoin-taproot-keypath-v1" : e.scheme === "ecdsa-secp256k1-der" && s === (i === "p2pkh" ? "bitcoin-p2pkh-v1" : "bitcoin-p2wpkh-v1");
    if (n.chain === "bitcoin" ? !a : n.chain === "solana" ? e.scheme !== "ed25519" || s !== "solana-transaction-v1" : e.scheme !== "ecdsa-secp256k1-recoverable" || s !== "evm-transaction" && s !== "eip-712-typed-data") throw new Error("protected HD chain/scheme/context mismatch");
    const c = e.context.release?.signingKey;
    if (!c || typeof c != "object" || Array.isArray(c)) throw new Error("missing protected HD signing key binding");
    const d = c;
    if (Object.keys(d).length !== 3 || typeof d.secret_id != "string" || d.secret_id.length === 0 || d.public_key !== o || e.context.release?.publicKey !== o || typeof d.envelope_sha256 != "string" || !/^[0-9a-f]{64}$/.test(d.envelope_sha256) || d.envelope_sha256 !== Hu(e.material.envelope)) throw new Error("protected HD signing identity mismatch");
    return {
      selection: n,
      publicKey: o,
      path: us(n.chain, n.account, i),
      ...i && i !== "p2tr" ? { bitcoinReturnKeys: { p2pkh: r.bitcoin_p2pkh, p2wpkh: r.bitcoin_p2wpkh, p2tr: r.bitcoin } } : {}
    };
  } catch {
    throw new g("invalid_sign_binding", "protected HD signing requires the exact signed selection/key/envelope binding");
  }
}
async function id(e, t) {
  if (e.context.kind !== "hd-seed") throw new Error("protected HD custody requires HD metadata");
  const n = await wn(e.sealed, e.vmk, e.context);
  let r;
  try {
    return r = nm(n), rh(r, e.identity.selection, (i) => {
      const o = q(e.identity.selection.chain === "solana" ? ht.getPublicKey(i) : he.getPublicKey(i, !0));
      if (o !== e.identity.publicKey) throw new g("invalid_sign_binding", "protected HD seed does not match the selected authenticated public key");
      const s = e.identity.selection, a = e.identity.bitcoinReturnKeys;
      if (s.chain === "bitcoin" && s.address_type !== "p2tr") {
        if (!a || a[s.address_type] !== o) throw new g("invalid_sign_binding", "protected HD Bitcoin return identity is missing");
        for (const c of ["p2pkh", "p2wpkh", "p2tr"])
          c !== s.address_type && rh(r, { chain: "bitcoin", account: s.account, address_type: c }, (d) => {
            if (q(he.getPublicKey(d, !0)) !== a[c]) throw new g("invalid_sign_binding", "protected HD seed does not match an authenticated Bitcoin sibling point");
          });
      }
      return t(i);
    });
  } finally {
    n.fill(0), r?.fill(0);
  }
}
async function ME(e) {
  return id(e, (t) => e.payload.kind === "message" ? yc(t, e.payload.messageHex) : ws(t, e.payload.digest, e.request.scheme));
}
const Sh = "vault-standard-upgrade-key", DE = `avibe:vault:standard-upgrade-key:v1
`, Ah = "vault-standard-upgrade-key-verify", KE = "avibe:vault-standard-upgrade:key-proof:v1\0", oi = 131072, FE = 300 * 1e3, Rl = /^[A-Za-z0-9_-]{1,80}$/, vs = /^[0-9a-f]{64}$/, jE = /^(02|03)[0-9a-f]{64}$/, VE = /^[0-9a-f]{64}$/, qE = /[\u0000-\u001f\u007f]/, ts = /^[A-Za-z_][A-Za-z0-9_]*$/, WE = /^hd:([0-9]|1[0-9]):(evm|btc:p2pkh|btc:p2wpkh|btc:p2tr|solana)$/;
let Se = null;
const mo = /* @__PURE__ */ new Map();
let zr = 0;
function jr(e) {
  if (!e.controller.signal.aborted) return;
  const t = e.controller.signal.reason;
  throw t instanceof g ? t : new g("authorization_cancelled", "upgrade key session cancelled", !0);
}
function Ht(e, t = "upgrade key session cancelled") {
  e.controller.signal.aborted || e.controller.abort(new g("authorization_cancelled", t, !0));
  try {
    e.keypair.destroy();
  } finally {
    Se === e && (Se = null), mo.get(e.id) === e && mo.delete(e.id);
  }
}
function hf(e = "upgrade key session cancelled") {
  for (const t of [...mo.values()])
    Ht(t, e);
}
ed((e) => {
  if (e.kind === "commit" || e.kind === "root-switch") {
    let n = !1;
    Se && (Se.unlockingWrapMeta === null || !Nr(Se.unlockingWrapMeta, e.wrapMeta)) && (n = !0, Ht(Se, "vault root changed"));
    for (const r of [...mo.values()])
      (!r.authorized || !Nr(r.authorized.wrapMeta, e.wrapMeta)) && (n = !0, Ht(r, "vault root changed"));
    n && (zr += 1);
    return;
  }
  zr += 1;
  const t = e.kind === "unload" ? "sandbox unloaded" : "vault locked";
  Se && Ht(Se, t), hf(t);
});
function Y(e) {
  throw new g("standard_upgrade_context_invalid", e);
}
function Je(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && Y(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && Y(`${n} has missing or unknown fields`), r;
}
function ns(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || qE.test(e)) && Y(`${t} must be a valid nonempty label`), e;
}
function Vt(e, t) {
  return (typeof e != "string" || !Rl.test(e)) && Y(`${t} is not a valid ID`), e;
}
function qt(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && Y("noncanonical base64");
  const r = te(e);
  return (r.length < t || r.length > n || X(r) !== e) && Y("base64 length or padding is invalid"), r;
}
function Cl(e) {
  return X(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function rs(e, t) {
  return (typeof e != "string" || !jE.test(e)) && Y(`${t} must be 66 lowercase hex compressed secp256k1`), he.utils.isValidPublicKey(Ke(e)) || Y(`${t} is not a valid secp256k1 point`), e;
}
function Ec(e, t) {
  return (typeof e != "string" || !VE.test(e)) && Y(`${t} must be 64 lowercase hex ed25519`), ht.utils.isValidPublicKey(Ke(e), !1) || Y(`${t} is not a valid ed25519 point`), e;
}
function ib(e) {
  const t = ns(e, "expiresAt", 32), n = Date.parse(t);
  return (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(t) || !Number.isFinite(n) || new Date(n).toISOString() !== t) && Y("upgrade expiry must be an exact UTC millisecond date"), t;
}
function Nn(e, t) {
  const n = t.length;
  e.push(n >>> 24 & 255, n >>> 16 & 255, n >>> 8 & 255, n & 255);
  for (let r = 0; r < n; r += 1) e.push(t[r]);
}
function ob(e) {
  const t = new TextEncoder(), n = [];
  return Nn(n, t.encode(e.ciphertext)), Nn(n, t.encode(e.nonce)), Nn(n, t.encode(e.wrap_meta)), q(ne(new Uint8Array(n)));
}
function GE(e) {
  return e === "local:secp256k1:ecdsa" || e === "local:secp256k1:taproot" || e === "local:ed25519" || e === "hd:0:evm" || e === "hd:0:btc:p2pkh" || e === "hd:0:btc:p2wpkh" || e === "hd:0:btc:p2tr" || e === "hd:0:solana" ? !0 : !!/^hd:([1-9]|1[0-9]):(evm|btc:p2tr|solana)$/.exec(e);
}
function ZE(e) {
  if (e.mode === "keypair-secp256k1") {
    const n = Rr(rs(e.expectedPublicKey, "context.expectedPublicKey"));
    return { eth: n.eth, btc_taproot: n.btc_taproot };
  }
  if (e.mode === "keypair-ed25519")
    return { solana: wc(Ec(e.expectedPublicKey, "context.expectedPublicKey")) };
  (!e.expectedAccounts || e.expectedAccounts.length !== Jn) && Y("context.expectedAccounts must have 20 accounts");
  const t = Gc(e.expectedAccounts[0]);
  return { eth: t.eth, btc_taproot: t.btc_taproot, solana: t.solana };
}
function sb(e, t) {
  const n = xt(e);
  if (te(e.nonce).length !== 12)
    throw new g("upgrade_self_verify_failed", "staged envelope nonce must be 12 bytes");
  const i = te(e.ciphertext);
  if (i.length < 16)
    throw new g("upgrade_self_verify_failed", "staged envelope ciphertext is too short");
  const o = Fr(t.name, n.recordMetadata);
  if (t.mode === "keypair-secp256k1") {
    if (o.kind !== "keypair" || o.curve && o.curve !== "secp256k1")
      throw new g("upgrade_self_verify_failed", "staged envelope metadata is not a secp256k1 keypair");
    if (o.publicKey !== t.expectedPublicKey)
      throw new g("upgrade_self_verify_failed", "staged envelope secp256k1 public key mismatch");
    return n;
  }
  if (t.mode === "keypair-ed25519") {
    if (o.kind !== "keypair" || o.curve !== "ed25519")
      throw new g("upgrade_self_verify_failed", "staged envelope metadata is not an ed25519 keypair");
    if (o.publicKey !== t.expectedPublicKey)
      throw new g("upgrade_self_verify_failed", "staged envelope ed25519 public key mismatch");
    return n;
  }
  if (o.kind !== "hd-seed" || !t.expectedAccounts)
    throw new g("upgrade_self_verify_failed", "staged envelope metadata is not an HD wallet");
  if (i.length !== 112)
    throw new g("upgrade_self_verify_failed", "staged seed-only HD ciphertext must be exactly 112 bytes");
  const s = bi(n.recordMetadata);
  for (let a = 0; a < Jn; a += 1) {
    const c = s.accounts[a], d = t.expectedAccounts[a];
    if (c.evm !== d.evm || c.bitcoin !== d.bitcoin || c.bitcoin_p2pkh !== d.bitcoin_p2pkh || c.bitcoin_p2wpkh !== d.bitcoin_p2wpkh || c.solana !== d.solana)
      throw new g("upgrade_self_verify_failed", `staged envelope HD metadata disagrees at account ${a}`);
  }
  return n;
}
function Ld(e) {
  Rl.test(e.verifyChallengeId) || Y("invalid verifyChallengeId for proof message"), Rl.test(e.secretId) || Y("invalid secretId for proof message"), ts.test(e.name) || Y("invalid secret name for proof message"), vs.test(e.proofNonceHex) || Y("invalid proofNonce for proof message"), vs.test(e.actualEnvelopeSha256Hex) || Y("invalid envelope digest for proof message"), GE(e.slot) || Y("invalid slot for proof message");
  const t = new TextEncoder(), n = t.encode(KE), r = Array.from(n);
  return Nn(r, t.encode(e.verifyChallengeId)), Nn(r, t.encode(e.secretId)), Nn(r, t.encode(e.name)), Nn(r, Ke(e.proofNonceHex)), Nn(r, Ke(e.actualEnvelopeSha256Hex)), Nn(r, t.encode(e.slot)), new Uint8Array(r);
}
function YE(e, t) {
  if (e === "keypair-secp256k1") return ["local:secp256k1:ecdsa", "local:secp256k1:taproot"];
  if (e === "keypair-ed25519") return ["local:ed25519"];
  const n = t ?? 1;
  (!Number.isInteger(n) || n < 1 || n > Jn) && Y("enabledAccountCount must be an integer between 1 and 20");
  const r = ["hd:0:evm", "hd:0:btc:p2pkh", "hd:0:btc:p2wpkh", "hd:0:btc:p2tr", "hd:0:solana"];
  if (n > 1) {
    const i = n - 1;
    r.push(`hd:${i}:evm`, `hd:${i}:btc:p2tr`, `hd:${i}:solana`);
  }
  return r;
}
function XE(e) {
  return DE + le(e);
}
function yf(e) {
  return ne(new TextEncoder().encode(XE(e)));
}
function Xe(e, t = Date.now(), n = 15e4) {
  const r = Date.parse(e) - t;
  if (Number.isFinite(r) || Y("invalid upgrade expiry"), r <= 0) throw new g("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  if (r > n) throw new g("standard_upgrade_context_clock_skew", "check this device's clock and retry", !0);
  return r;
}
function ab(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > oi) && Y("upgrade key context exceeds its size bound"), zt(e);
    const i = Je(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== Sh) && Y("unsupported upgrade key context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && Y("upgrade origin or RP does not match this sandbox");
    const o = ib(i.expiresAt);
    qt(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !vs.test(i.recipientPublicKeySha256)) && Y("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const s = i.target;
    (!s || typeof s != "object" || Array.isArray(s)) && Y("target must be an object");
    const a = s.mode;
    let c;
    if (a === "keypair-secp256k1") {
      const p = Je(s, ["secretId", "name", "mode", "expectedPublicKey", "addresses"], "target"), h = Vt(p.secretId, "target.secretId"), w = ns(p.name, "target.name", 256);
      ts.test(w) || Y("target.name must be a valid vault secret name");
      const y = rs(p.expectedPublicKey, "target.expectedPublicKey"), m = Rr(y);
      (!m.eth || !m.btc_legacy || !m.btc_segwit || !m.btc_taproot) && Y("derived secp256k1 addresses are incomplete");
      const b = Je(p.addresses, ["eth", "btc_legacy", "btc_segwit", "btc_taproot"], "target.addresses");
      (b.eth !== m.eth || b.btc_legacy !== m.btc_legacy || b.btc_segwit !== m.btc_segwit || b.btc_taproot !== m.btc_taproot) && Y("target.addresses disagree with derived secp256k1 addresses"), c = {
        secretId: h,
        name: w,
        mode: a,
        expectedPublicKey: y,
        addresses: {
          eth: m.eth,
          btc_legacy: m.btc_legacy,
          btc_segwit: m.btc_segwit,
          btc_taproot: m.btc_taproot
        }
      };
    } else if (a === "keypair-ed25519") {
      const p = Je(s, ["secretId", "name", "mode", "expectedPublicKey", "addresses"], "target"), h = Vt(p.secretId, "target.secretId"), w = ns(p.name, "target.name", 256);
      ts.test(w) || Y("target.name must be a valid vault secret name");
      const y = Ec(p.expectedPublicKey, "target.expectedPublicKey"), m = wc(y);
      Je(p.addresses, ["solana"], "target.addresses").solana !== m && Y("target.addresses.solana disagrees with derived ed25519 address"), c = { secretId: h, name: w, mode: a, expectedPublicKey: y, addresses: { solana: m } };
    } else if (a === "hd-seed") {
      const p = Je(
        s,
        ["secretId", "name", "mode", "enabledAccountCount", "expectedAccount0", "account0Addresses"],
        "target"
      ), h = Vt(p.secretId, "target.secretId"), w = ns(p.name, "target.name", 256);
      ts.test(w) || Y("target.name must be a valid vault secret name"), (typeof p.enabledAccountCount != "number" || !Number.isInteger(p.enabledAccountCount) || p.enabledAccountCount < 1 || p.enabledAccountCount > Jn) && Y("target.enabledAccountCount must be an integer 1..20");
      const y = Je(p.expectedAccount0, ["evm", "bitcoin", "solana"], "target.expectedAccount0"), m = rs(y.evm, "target.expectedAccount0.evm"), b = rs(y.bitcoin, "target.expectedAccount0.bitcoin"), x = Ec(y.solana, "target.expectedAccount0.solana"), S = Rr(m).eth, E = Rr(b).btc_taproot;
      (!S || !E) && Y("derived account-0 addresses are incomplete");
      const $ = wc(x), H = Je(p.account0Addresses, ["eth", "btc_taproot", "solana"], "target.account0Addresses");
      (H.eth !== S || H.btc_taproot !== E || H.solana !== $) && Y("target.account0Addresses disagree with derived account-0 addresses"), c = {
        secretId: h,
        name: w,
        mode: a,
        enabledAccountCount: p.enabledAccountCount,
        expectedAccount0: { evm: m, bitcoin: b, solana: x },
        account0Addresses: { eth: S, btc_taproot: E, solana: $ }
      };
    } else
      Y("unsupported upgrade key mode");
    (!Array.isArray(i.factors) || i.factors.length === 0) && Y("upgrade factors must be nonempty");
    const d = /* @__PURE__ */ new Set();
    let l = "";
    const u = i.factors.map((p) => {
      const h = Je(p, ["factorId", "credentialId"], "factor"), w = Vt(h.factorId, "factorId");
      qt(h.credentialId, 1, 1023);
      const y = h.credentialId;
      return (w <= l || d.has(y)) && Y("upgrade factors must have unique credentials and sorted unique IDs"), l = w, d.add(y), { factorId: w, credentialId: y };
    }), f = {
      v: 1,
      purpose: Sh,
      challengeId: Vt(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: c,
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: u
    };
    return new TextEncoder().encode(le(f)).length > oi && Y("upgrade key context exceeds its UTF-8 size bound"), Xe(f.expiresAt, n), f;
  } catch (r) {
    if (r instanceof g) throw r;
    Y("upgrade key context is not canonical JSON");
  }
}
function JE(e, t, n = Date.now()) {
  const r = Je(e, ["upgradeSessionId", "context", "wrapMeta"], "payload"), i = Vt(r.upgradeSessionId, "upgradeSessionId");
  if (typeof r.wrapMeta != "string" || r.wrapMeta.length === 0)
    throw new g("invalid_payload", "wrapMeta must be a non-empty string");
  const o = ab(r.context, t, n);
  return { upgradeSessionId: i, context: o, wrapMeta: r.wrapMeta };
}
function QE(e) {
  const t = Je(e, ["upgradeSessionId", "requestId", "wrapMeta", "blindBox"], "payload"), n = Vt(t.upgradeSessionId, "upgradeSessionId"), r = Vt(t.requestId, "requestId");
  if (typeof t.wrapMeta != "string" || t.wrapMeta.length === 0)
    throw new g("invalid_payload", "wrapMeta must be a non-empty string");
  const i = Je(t.blindBox, ["scheme", "enc", "ct"], "blindBox");
  if (i.scheme !== uo)
    throw new g("invalid_payload", "blindBox has unsupported scheme");
  return qt(i.enc, 32, 32), qt(i.ct, 16, 1024), {
    upgradeSessionId: n,
    requestId: r,
    wrapMeta: t.wrapMeta,
    blindBox: { scheme: uo, enc: i.enc, ct: i.ct }
  };
}
function e_(e) {
  if (e == null) return {};
  if (typeof e != "object" || Array.isArray(e))
    throw new g("invalid_payload", "cancel payload must be an object");
  const t = e, n = Object.keys(t);
  if (n.length === 0) return {};
  if (n.length !== 1 || !Object.hasOwn(t, "upgradeSessionId"))
    throw new g("invalid_payload", "cancel payload has unknown fields");
  return { upgradeSessionId: Vt(t.upgradeSessionId, "upgradeSessionId") };
}
function cb(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > oi) && Y("verify payload exceeds size bound"), zt(e);
    const i = Je(e, ["context", "stagedEnvelope"], "payload"), o = Je(i.stagedEnvelope, ["ciphertext", "nonce", "wrap_meta"], "stagedEnvelope");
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
    ], l = c === "hd-seed" ? ["expectedAccounts", "enabledAccountCount"] : ["expectedPublicKey"], u = Je(a, [...d, ...l], "context");
    (u.v !== 1 || u.purpose !== Ah) && Y("unsupported verify context version or purpose"), (u.origin !== t.origin || u.rpId !== t.hostname) && Y("verify origin or RP does not match this sandbox");
    const f = Vt(u.verifyChallengeId, "context.verifyChallengeId"), p = Vt(u.secretId, "context.secretId"), h = ns(u.name, "context.name", 256);
    ts.test(h) || Y("context.name must be a valid vault secret name"), (typeof u.proofNonce != "string" || !vs.test(u.proofNonce)) && Y("context.proofNonce must be 64 lowercase hex characters"), (typeof u.stagedEnvelopeSha256 != "string" || !vs.test(u.stagedEnvelopeSha256)) && Y("context.stagedEnvelopeSha256 must be 64 lowercase hex characters");
    const w = ib(u.expiresAt);
    if (Xe(w, n, 33e4), ob(s) !== u.stagedEnvelopeSha256)
      throw new g("upgrade_self_verify_failed", "staged envelope digest does not match context");
    let m, b, x;
    c === "keypair-secp256k1" ? m = rs(u.expectedPublicKey, "context.expectedPublicKey") : c === "keypair-ed25519" ? m = Ec(u.expectedPublicKey, "context.expectedPublicKey") : ((typeof u.enabledAccountCount != "number" || !Number.isInteger(u.enabledAccountCount) || u.enabledAccountCount < 1 || u.enabledAccountCount > Jn) && Y("context.enabledAccountCount must be an integer 1..20"), x = u.enabledAccountCount, b = bi({ kind: "hd-seed", profile: lo, accounts: u.expectedAccounts }).accounts);
    const S = YE(c, x), E = u.slots;
    (!Array.isArray(E) || E.length !== S.length || !S.every((H, U) => E[U] === H)) && Y("context.slots do not match the closed verification slot allowlist for this key");
    const $ = {
      v: 1,
      purpose: Ah,
      verifyChallengeId: f,
      secretId: p,
      name: h,
      mode: c,
      proofNonce: u.proofNonce,
      stagedEnvelopeSha256: u.stagedEnvelopeSha256,
      expiresAt: w,
      rpId: u.rpId,
      origin: u.origin,
      slots: [...S],
      ...m !== void 0 ? { expectedPublicKey: m } : {},
      ...b !== void 0 ? { expectedAccounts: b } : {},
      ...x !== void 0 ? { enabledAccountCount: x } : {}
    };
    return sb(s, $), {
      context: $,
      stagedEnvelope: s
    };
  } catch (r) {
    if (r instanceof g) throw r;
    Y("verify payload is not canonical JSON");
  }
}
function t_(e) {
  const t = Xe(e.expiresAt), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new g("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  return {
    challenge: new Uint8Array(yf(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({
      type: "public-key",
      id: new Uint8Array(qt(r.credentialId, 1, 1023)).buffer
    }))
  };
}
function is(e, t) {
  try {
    const n = Je(e, ["id", "rawId", "type", "response"], "assertion"), r = qt(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== Cl(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && Y("assertion does not identify a frozen factor");
    const i = Je(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = qt(i.clientDataJSON, 1, oi), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== Cl(yf(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && Y("assertion client data does not bind this upgrade key context");
    const a = qt(i.authenticatorData, 37, oi), c = ne(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((d, l) => d === c[l])) && Y("assertion RP or UP/UV flags are invalid"), qt(i.signature, 1, oi), i.userHandle !== null && qt(i.userHandle, 0, oi), Xe(t.expiresAt), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof g && n.code !== "standard_upgrade_context_invalid" ? n : new g("authorization_result_invalid", "invalid standard upgrade key assertion");
  }
}
async function n_(e, t, n) {
  if (t.aborted) throw t.reason;
  if (!n) {
    const a = await navigator.credentials.get({
      publicKey: t_(e),
      signal: t
    });
    if (t.aborted) throw t.reason;
    if (!a) throw new Error("passkey-cancelled");
    return { kind: "assertion", assertion: is(Oo(a), e) };
  }
  if (!e.factors.some((a) => a.credentialId === n.credentialId))
    throw new g("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
  const r = Xe(e.expiresAt), i = Math.min(12e4, Math.floor(r));
  if (i <= 0) throw new g("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  const o = qt(n.prfSalt, 16, 128), s = await bc(
    [{ credentialId: n.credentialId, prfSalt: o }],
    e.rpId,
    yf(e),
    t,
    i
  );
  try {
    if (t.aborted) throw t.reason;
    return {
      kind: "standard-upgrade-unlock",
      assertion: is(s.assertion, e),
      prfOutput: X(s.prfOutput),
      prfSalt: X(s.prfSalt)
    };
  } finally {
    s.prfOutput.fill(0), o.fill(0);
  }
}
function r_() {
  const e = crypto.getRandomValues(new Uint8Array(18));
  return `upgk_${Cl(e)}`;
}
function Cs() {
  zr += 1, Se && Ht(Se, "vault locked"), hf("vault locked");
}
async function i_(e = Date.now()) {
  const t = ++zr;
  Se && Ht(Se, "upgrade key session superseded");
  const n = await wm();
  if (zr !== t)
    throw n.destroy(), new g("upgrade_session_invalid", "sandbox upgrade key session was invalidated during initialization", !0);
  Se && Ht(Se, "upgrade key session superseded");
  const r = r_();
  return Se = {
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
function $s(e, t = Date.now()) {
  if (!Se || Se.id !== e)
    throw new g("upgrade_session_invalid", "no active sandbox upgrade key session matches this id");
  if (t - Se.createdAt > FE)
    throw zr += 1, Ht(Se, "upgrade key session expired"), new g("upgrade_session_expired", "sandbox upgrade key session expired", !0);
  return Se;
}
function o_(e, t = Date.now()) {
  return $s(e, t).controller.signal;
}
async function s_(e, t, n, r = Date.now()) {
  const i = $s(e, r);
  i.unlockingWrapMeta = t;
  try {
    return await n();
  } finally {
    i.unlockingWrapMeta = null;
  }
}
function va(e, t, n = Date.now()) {
  const r = $s(e, n);
  if (r.authorized !== null)
    throw new g("upgrade_session_used", "this sandbox upgrade key session was already authorized");
  if (t.recipientPublicKeySha256 !== r.keypair.publicKeySha256)
    throw new g(
      "upgrade_recipient_key_mismatch",
      "upgrade key context recipientPublicKeySha256 does not match this sandbox session key"
    );
}
function a_(e, t, n, r = Date.now()) {
  const i = $s(e, r);
  if (t.recipientPublicKeySha256 !== i.keypair.publicKeySha256)
    throw new g(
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
async function c_(e) {
  const t = $s(e.upgradeSessionId, e.now);
  Se = null, mo.set(t.id, t);
  try {
    jr(t);
    const n = t.authorized;
    if (!n)
      throw new g("upgrade_session_unauthorized", "sandbox upgrade key session has not been authorized");
    if (!Nr(e.wrapMeta, n.wrapMeta))
      throw new g("upgrade_root_mismatch", "vault root does not match the authorized upgrade key session");
    if (e.requestId !== n.requestId)
      throw new g("upgrade_request_mismatch", "requestId does not match the authorized upgrade key challenge");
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
        ), jr(t), i.length !== 32 || !he.utils.isValidSecretKey(i))
          throw new g("upgrade_self_verify_failed", "reboxed secp256k1 key material is invalid");
        const l = q(he.getPublicKey(i, !0));
        if (l !== r.expectedPublicKey)
          throw new g("upgrade_self_verify_failed", "reboxed secp256k1 public key mismatch");
        const u = { name: r.name, kind: "keypair", publicKey: l }, f = await li(i, e.vmk, u);
        jr(t);
        const p = ui(f, e.wrapMeta, u);
        return { name: r.name, mode: r.mode, envelope: p };
      }
      if (r.mode === "keypair-ed25519") {
        if (i = await t.keypair.openKeypairRaw(
          e.blindBox,
          e.requestId,
          r.name,
          "ed25519",
          r.expectedPublicKey
        ), jr(t), i.length !== 32)
          throw new g("upgrade_self_verify_failed", "reboxed ed25519 key material has invalid length");
        const l = q(ht.getPublicKey(i));
        if (l !== r.expectedPublicKey)
          throw new g("upgrade_self_verify_failed", "reboxed ed25519 public key mismatch");
        const u = { name: r.name, kind: "keypair", publicKey: l, curve: "ed25519" }, f = await li(i, e.vmk, u);
        jr(t);
        const p = ui(f, e.wrapMeta, u);
        return { name: r.name, mode: r.mode, envelope: p };
      }
      if (i = await t.keypair.openHdSeedRaw(
        e.blindBox,
        e.requestId,
        r.name,
        r.expectedAccount0
      ), jr(t), i.length !== 64)
        throw new g("upgrade_self_verify_failed", "reboxed HD seed has invalid length");
      const s = fs(i);
      if (s[0].evm !== r.expectedAccount0.evm || s[0].bitcoin !== r.expectedAccount0.bitcoin || s[0].solana !== r.expectedAccount0.solana)
        throw new g("upgrade_self_verify_failed", "reboxed HD seed account-0 public keys mismatch");
      o = jS(i);
      const a = {
        name: r.name,
        kind: "hd-seed",
        hd: { kind: "hd-seed", profile: lo, accounts: s }
      }, c = await li(o, e.vmk, a);
      jr(t);
      const d = ui(c, e.wrapMeta, a);
      return { name: r.name, mode: r.mode, envelope: d };
    } finally {
      i?.fill(0), o?.fill(0);
    }
  } finally {
    Ht(t, "upgrade key session completed");
  }
}
function db(e) {
  if (e === void 0) {
    zr += 1, Se && Ht(Se, "upgrade key session cancelled"), hf("upgrade key session cancelled");
    return;
  }
  const t = Se && Se.id === e ? Se : null, n = mo.get(e) ?? null;
  !t && !n || (zr += 1, t && Ht(t, "upgrade key session cancelled"), n && n !== t && Ht(n, "upgrade key session cancelled"));
}
function d_(e) {
  const t = WE.exec(e);
  t || Y(`invalid HD verification slot: ${e}`);
  const n = Number(t[1]), r = t[2];
  return r === "evm" ? { derivation: { chain: "evm", account: n }, scheme: "ecdsa-secp256k1-recoverable" } : r === "solana" ? { derivation: { chain: "solana", account: n }, scheme: "ed25519" } : r === "btc:p2pkh" ? { derivation: { chain: "bitcoin", account: n, address_type: "p2pkh" }, scheme: "ecdsa-secp256k1-der" } : r === "btc:p2wpkh" ? { derivation: { chain: "bitcoin", account: n, address_type: "p2wpkh" }, scheme: "ecdsa-secp256k1-der" } : { derivation: { chain: "bitcoin", account: n, address_type: "p2tr" }, scheme: "schnorr-secp256k1-bip341-keypath" };
}
async function l_(e) {
  const { context: t, stagedEnvelope: n, vmk: r, activeWrapMeta: i } = e, o = ob(n);
  if (o !== t.stagedEnvelopeSha256)
    throw new g("upgrade_self_verify_failed", "staged envelope digest mismatch");
  const s = sb(n, t);
  if (!Nr(s.vmkWrapMeta, i))
    throw new g("upgrade_root_mismatch", "staged envelope root disagrees with freshly unlocked Passkey root");
  const a = Fr(t.name, s.recordMetadata);
  if (t.mode === "keypair-secp256k1") {
    const p = await wn(s.sealed, r, a);
    try {
      if (p.length !== 32 || !he.utils.isValidSecretKey(p))
        throw new g("upgrade_self_verify_failed", "reopened secp256k1 scalar is invalid");
      if (q(he.getPublicKey(p, !0)) !== t.expectedPublicKey)
        throw new g("upgrade_self_verify_failed", "reopened secp256k1 public key disagrees with stored key");
      const w = {};
      for (const y of t.slots) {
        y !== "local:secp256k1:ecdsa" && y !== "local:secp256k1:taproot" && Y(`unsupported secp256k1 verification slot ${y}`);
        const m = Ld({
          verifyChallengeId: t.verifyChallengeId,
          secretId: t.secretId,
          name: t.name,
          proofNonceHex: t.proofNonce,
          actualEnvelopeSha256Hex: o,
          slot: y
        }), b = q(ne(m)), x = y === "local:secp256k1:ecdsa" ? "ecdsa-secp256k1-recoverable" : "schnorr-secp256k1-bip341-keypath";
        w[y] = ws(p, b, x);
      }
      return { verifyChallengeId: t.verifyChallengeId, actualEnvelopeSha256: o, signatures: w };
    } finally {
      p.fill(0);
    }
  }
  if (t.mode === "keypair-ed25519") {
    const p = await wn(s.sealed, r, a);
    try {
      if (p.length !== 32)
        throw new g("upgrade_self_verify_failed", "reopened ed25519 seed has invalid length");
      if (q(ht.getPublicKey(p)) !== t.expectedPublicKey)
        throw new g("upgrade_self_verify_failed", "reopened ed25519 public key disagrees with stored key");
      const w = {};
      for (const y of t.slots) {
        y !== "local:ed25519" && Y(`unsupported ed25519 verification slot ${y}`);
        const m = Ld({
          verifyChallengeId: t.verifyChallengeId,
          secretId: t.secretId,
          name: t.name,
          proofNonceHex: t.proofNonce,
          actualEnvelopeSha256Hex: o,
          slot: y
        });
        w[y] = yc(p, q(m));
      }
      return { verifyChallengeId: t.verifyChallengeId, actualEnvelopeSha256: o, signatures: w };
    } finally {
      p.fill(0);
    }
  }
  const c = t.expectedAccounts;
  if (!c)
    throw new g("upgrade_self_verify_failed", "staged envelope metadata is not an HD wallet");
  const d = bi(s.recordMetadata), l = await wn(s.sealed, r, a);
  let u;
  try {
    u = nm(l);
    const p = fs(u);
    for (let h = 0; h < Jn; h += 1) {
      const w = p[h], y = d.accounts[h], m = c[h];
      if (w.evm !== y.evm || w.bitcoin !== y.bitcoin || w.bitcoin_p2pkh !== y.bitcoin_p2pkh || w.bitcoin_p2wpkh !== y.bitcoin_p2wpkh || w.solana !== y.solana || w.evm !== m.evm || w.bitcoin !== m.bitcoin || w.bitcoin_p2pkh !== m.bitcoin_p2pkh || w.bitcoin_p2wpkh !== m.bitcoin_p2wpkh || w.solana !== m.solana)
        throw new g("upgrade_self_verify_failed", `reopened HD seed disagrees at account ${h}`);
    }
  } finally {
    l.fill(0), u?.fill(0);
  }
  Hu(n);
  const f = {};
  for (const p of t.slots) {
    const { derivation: h, scheme: w } = d_(p), y = d.accounts[h.account], m = h.chain === "bitcoin" ? h.address_type : void 0, b = m === "p2pkh" ? y.bitcoin_p2pkh : m === "p2wpkh" ? y.bitcoin_p2wpkh : y[h.chain], x = {
      selection: h,
      publicKey: b,
      path: us(h.chain, h.account, m),
      ...m && m !== "p2tr" ? { bitcoinReturnKeys: { p2pkh: y.bitcoin_p2pkh, p2wpkh: y.bitcoin_p2wpkh, p2tr: y.bitcoin } } : {}
    }, S = Ld({
      verifyChallengeId: t.verifyChallengeId,
      secretId: t.secretId,
      name: t.name,
      proofNonceHex: t.proofNonce,
      actualEnvelopeSha256Hex: o,
      slot: p
    });
    f[p] = await id(
      { sealed: s.sealed, vmk: r, context: a, identity: x },
      (E) => w === "ed25519" ? yc(E, q(S)) : ws(E, q(ne(S)), w)
    );
  }
  return { verifyChallengeId: t.verifyChallengeId, actualEnvelopeSha256: o, signatures: f };
}
function u_(e) {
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
function f_(e) {
  return {
    name: e.name,
    mode: e.mode,
    ...e.enabledAccountCount !== void 0 ? { enabledAccountCount: e.enabledAccountCount } : {},
    addresses: ZE(e)
  };
}
function lb(e, t = {}) {
  return {
    title: "standardUpgrade.title",
    subtitle: { text: "" },
    confirmLabel: "standardUpgrade.confirm",
    standardUpgradeKey: u_(e),
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function ub(e, t = {}) {
  return {
    title: "standardUpgradeKey.verifyTitle",
    subtitle: "standardUpgradeKey.verifySubtitle",
    confirmLabel: "standardUpgradeKey.verifyConfirm",
    standardUpgradeKey: f_(e),
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function Nd(e, t, n) {
  const r = document.createElement("div");
  r.className = "compact-address-row";
  const i = document.createElement("span");
  i.className = "compact-address-label", xe(i, t);
  const o = document.createElement("span");
  o.className = "compact-address-value", xe(o, n), r.append(i, o), e.append(r);
}
function p_(e, t) {
  xe(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  r.className = "compact-secret-name", xe(r, t.name), n.append(r);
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
  s.className = "compact-address-list", t.addresses.eth && Nd(s, "ETH", t.addresses.eth), t.addresses.btc_taproot && Nd(s, "BTC", t.addresses.btc_taproot), t.addresses.solana && Nd(s, "SOL", t.addresses.solana), n.append(s), e.append(n);
}
function fb(e, t = {}) {
  return {
    title: "passkeyRotate.tap1Title",
    subtitle: "passkeyRotate.tap1Step",
    confirmLabel: "passkeyRotate.tap1Confirm",
    passkeyRotate: {
      stage: "authorize",
      vaultHost: e.vaultHost,
      protectedCount: e.protectedCount
    },
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function pb(e, t = {}) {
  return {
    title: "passkeyRotate.tap2Title",
    subtitle: "passkeyRotate.tap2Step",
    confirmLabel: "passkeyRotate.tap2Confirm",
    passkeyRotate: {
      stage: "create",
      vaultHost: e
    },
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function hb(e, t = {}) {
  return {
    title: "passkeyRotate.tap3Title",
    subtitle: "passkeyRotate.tap3Step",
    confirmLabel: "passkeyRotate.tap3Confirm",
    passkeyRotate: {
      stage: "verify",
      vaultHost: e.vaultHost
    },
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function h_() {
  return {
    title: "passkeyRotate.tap2Title",
    subtitle: "passkeyRotate.tap2Step",
    status: "passkeyRotate.tap2Waiting"
  };
}
function xa(e, t, n) {
  const r = document.createElement("div");
  r.className = "compact-fact-row";
  const i = document.createElement("dt");
  i.className = "compact-fact-label", ke(i, t);
  const o = document.createElement("dd");
  o.className = "raw" in n && n.mono ? "compact-fact-value compact-fact-mono" : "compact-fact-value", "raw" in n ? xe(o, n.raw) : ke(o, n.key, n.params), r.append(i, o), e.append(r);
}
function y_(e, t) {
  xe(e, "");
  const n = document.createElement("dl");
  n.className = "compact-facts", xa(n, "passkeyRotate.vault", { raw: t.vaultHost, mono: !0 }), t.stage === "authorize" ? xa(n, "passkeyRotate.tap1ProtectedItems", {
    key: t.protectedCount === 1 ? "passkeyRotate.tap1ProtectedCountOne" : "passkeyRotate.tap1ProtectedCountMany",
    params: { count: t.protectedCount }
  }) : t.stage === "create" ? xa(n, "passkeyRotate.tap2OldPasskey", {
    key: "passkeyRotate.tap2OldPasskeyValue"
  }) : xa(n, "passkeyRotate.tap3AfterVerify", {
    key: "passkeyRotate.tap3AfterVerifyValue"
  }), e.append(n);
}
let wf = null, gf = 0;
function w_(e) {
  wf = e;
}
function ot() {
  return Date.now() < gf;
}
function g_() {
  gf = Date.now() + 150, wf?.("ui.show");
}
function m_() {
  gf = 0, wf?.("ui.hide");
}
function b_() {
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
function yb(e) {
  e.querySelectorAll(".dynamic").forEach((t) => t.remove());
}
function Re(e) {
  return { text: e };
}
function qe(e, t) {
  return { key: e, params: t };
}
function ee(e, t) {
  if (typeof t == "string") {
    ke(e, t);
    return;
  }
  if ("text" in t) {
    xe(e, t.text);
    return;
  }
  ke(e, t.key, t.params);
}
function bo(e, t, n) {
  const r = b_();
  return document.body.classList.add("interactive"), document.body.classList.remove("confirming"), document.body.classList.remove("compact-confirm"), g_(), r.card.classList.remove("confirm-card"), r.card.classList.remove("compact-card"), ee(r.title, e), ee(r.subtitle, t), n ? ee(r.body, n) : xe(r.body, ""), yb(r.card), r;
}
function od() {
  document.body.classList.remove("interactive"), document.body.classList.remove("confirming"), document.body.classList.remove("compact-confirm");
  const e = document.getElementById("page")?.querySelector(".card");
  e && (e.classList.remove("confirm-card"), e.classList.remove("compact-card"), yb(e)), m_();
}
function oe(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic"), (e.querySelector(".card-scroll") ?? e).append(t);
}
function Eh(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic");
  const n = e.querySelector(".card-footer");
  if (!n) throw new Error("sandbox confirmation footer is unavailable");
  n.append(t);
}
function v_(e) {
  const t = document.createElement("div");
  if (t.className = "detail-value", e.variant === "chips") {
    t.classList.add("detail-chips");
    for (const r of e.values) {
      const i = document.createElement("span");
      i.className = `detail-chip${e.tone === "warning" ? " detail-chip-warning" : ""}`, ee(i, r), t.append(i);
    }
    return t;
  }
  const n = document.createElement(e.variant === "command" ? "code" : "span");
  return n.className = e.variant === "command" ? "detail-command" : e.variant === "mono" ? "detail-mono" : "detail-text", ee(n, e.value), e.variant === "mono" && (n.title = n.textContent ?? ""), t.append(n), t;
}
function wb(e) {
  const t = document.createElement("div");
  t.className = "confirmation-details";
  for (const n of e.rows) {
    const r = document.createElement("div");
    r.className = "detail-row";
    const i = document.createElement("span");
    i.className = "detail-label", ee(i, n.label), r.append(i, v_(n)), t.append(r);
  }
  return t;
}
function x_(e, t, n) {
  if (xe(e, ""), e.append(wb(t)), n) {
    const r = document.createElement("p");
    r.className = "confirmation-note", ee(r, n), e.append(r);
  }
}
function Rt(e) {
  const t = document.createElement("button");
  return t.type = "button", t.className = "action dynamic", ee(t, e), t;
}
function _c(e = Re("")) {
  const t = document.createElement("p");
  return t.className = "setup-status dynamic", ee(t, e), t;
}
let ka = null;
const $l = /* @__PURE__ */ new Set();
function k_(e) {
  return $l.add(e), () => $l.delete(e);
}
function gb() {
  return new Error("operation-superseded");
}
function S_(e) {
  const t = e.reason;
  return t instanceof Error ? t : gb();
}
function ct(e, t = {}) {
  for (const r of $l) r(t);
  ka?.abort(gb());
  const n = new AbortController();
  return ka = n, Promise.resolve().then(() => e(n.signal)).finally(() => {
    ka === n && (ka = null);
  });
}
function ze(e, t, n, r) {
  const i = bo(e.title, e.subtitle, e.review ? void 0 : e.body);
  document.body.classList.add("confirming"), i.card.classList.add("confirm-card"), e.compact && (document.body.classList.add("compact-confirm"), i.card.classList.add("compact-card")), e.standardReveal ? AE(i.body, e.standardReveal) : e.standardUpgrade ? EE(i.body, e.standardUpgrade) : e.standardUpgradeKey ? p_(i.body, e.standardUpgradeKey) : e.passkeyRotate ? y_(i.body, e.passkeyRotate) : e.policyDowngrade ? yE(i.body, e.policyDowngrade) : e.review ? xE(i.body, e.review, {
    session: e.reviewSession,
    rows: e.details && wb(e.details)
  }) : e.details && x_(i.body, e.details, e.body);
  const o = Rt(e.confirmLabel), s = e.hideCancel ? null : Rt("common.cancel");
  return s && (s.classList.add("secondary"), Eh(i.card, s)), Eh(i.card, o), o.disabled = !0, new Promise((a, c) => {
    let d = !1, l;
    const u = setTimeout(() => {
      try {
        l = n?.(i.card);
      } catch (y) {
        h(() => c(y));
        return;
      }
      (l?.ready ?? Promise.resolve()).then(
        () => {
          !d && !t.aborted && (o.disabled = !1);
        },
        (y) => h(() => c(y))
      );
    }, 500), f = () => {
      h(() => c(S_(t)));
    }, p = (w) => {
      w.key === "Escape" && h(() => c(new Error("operation-cancelled")));
    }, h = (w) => {
      d || (d = !0, clearTimeout(u), l?.dispose(), t.removeEventListener("abort", f), e.hideCancel && typeof window < "u" && typeof window.removeEventListener == "function" && window.removeEventListener("keydown", p), od(), w());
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
        l?.assertCurrent(), w = r ? r() : Promise.resolve();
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
function Ic(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function A_(e) {
  return new Promise((t, n) => {
    const r = () => n(Ic(e));
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function _h(e) {
  if (e?.aborted) throw Ic(e);
}
async function mb(e) {
  const t = ef(e.wrapMeta), n = Kn(t.wrapMeta);
  let r;
  try {
    const i = await Promise.race([
      yo(n, e.currentRpId, e.abortSignal).then(
        (o) => {
          if (e.abortSignal?.aborted)
            throw o.prfOutput.fill(0), Ic(e.abortSignal);
          return o;
        },
        (o) => {
          throw e.abortSignal?.aborted ? Ic(e.abortSignal) : o;
        }
      ),
      ...e.abortSignal ? [A_(e.abortSignal)] : []
    ]);
    return r = i.prfOutput, await Us({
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
async function Us(e) {
  const t = ef(e.wrapMeta);
  let n;
  try {
    _h(e.abortSignal), n = await Rs(t.wrapMeta, {
      kind: "passkey",
      prfOutput: e.assertion.prfOutput,
      prfSalt: e.assertion.prfSalt
    }), _h(e.abortSignal);
    const r = Um({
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
function E_(e) {
  if (typeof e != "object" || e === null)
    throw new g("invalid_payload", "request payload must be an object");
  return e;
}
function __(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new g("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function Ih(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new g("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function I_(e) {
  const t = E_(e), n = t.kind === "keypair" ? "keypair" : t.kind === "static" ? "static" : null;
  if (!n) throw new g("invalid_payload", "kind must be static or keypair");
  const r = Ih(t.name, "name");
  if (t.rootMetadata !== void 0) throw new g("invalid_payload", "seal cannot set vault root metadata");
  const i = __(t.wrapMeta, "wrapMeta");
  if (n === "static") {
    if (t.curve !== void 0) throw new g("invalid_payload", "static seal cannot carry a curve");
    if (t.inputMode !== "parent-value")
      throw new g("invalid_payload", "static seal inputMode must be parent-value");
    return {
      name: r,
      kind: "static",
      inputMode: "parent-value",
      value: Ih(t.value, "value"),
      wrapMeta: i
    };
  }
  if (t.inputMode !== void 0)
    throw new g("invalid_payload", "keypair seal is generate-only and does not accept inputMode");
  if (t.value !== void 0)
    throw new g("invalid_payload", "keypair seal cannot accept parent-provided private key material");
  let o;
  try {
    o = Qn(t.curve);
  } catch {
    throw new g("invalid_payload", "unsupported signing curve");
  }
  return {
    name: r,
    kind: "keypair",
    ...t.curve !== void 0 ? { curve: o } : {},
    wrapMeta: i
  };
}
const T_ = "1.2.3";
let Mt = class Ul extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof Ul ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof Ul && n.cause.docsPath || n.docsPath, o = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...i ? [`Docs: https://abitype.dev${i}`] : [],
      ...r ? [`Details: ${r}`] : [],
      `Version: abitype@${T_}`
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
function er(e, t) {
  return e.exec(t)?.groups;
}
const bb = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, vb = /^u?int(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/, xb = /^\(.+?\).*?$/, Th = /^tuple(?<array>(\[(\d*)\])*)$/;
function Hl(e) {
  let t = e.type;
  if (Th.test(e.type) && "components" in e) {
    t = "(";
    const n = e.components.length;
    for (let i = 0; i < n; i++) {
      const o = e.components[i];
      t += Hl(o), i < n - 1 && (t += ", ");
    }
    const r = er(Th, e.type);
    return t += `)${r?.array || ""}`, Hl({
      ...e,
      type: t
    });
  }
  return "indexed" in e && e.indexed && (t = `${t} indexed`), e.name ? `${t} ${e.name}` : t;
}
function No(e) {
  let t = "";
  const n = e.length;
  for (let r = 0; r < n; r++) {
    const i = e[r];
    t += Hl(i), r !== n - 1 && (t += ", ");
  }
  return t;
}
function P_(e) {
  return e.type === "function" ? `function ${e.name}(${No(e.inputs)})${e.stateMutability && e.stateMutability !== "nonpayable" ? ` ${e.stateMutability}` : ""}${e.outputs?.length ? ` returns (${No(e.outputs)})` : ""}` : e.type === "event" ? `event ${e.name}(${No(e.inputs)})` : e.type === "error" ? `error ${e.name}(${No(e.inputs)})` : e.type === "constructor" ? `constructor(${No(e.inputs)})${e.stateMutability === "payable" ? " payable" : ""}` : e.type === "fallback" ? `fallback() external${e.stateMutability === "payable" ? " payable" : ""}` : "receive() external payable";
}
const kb = /^error (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function O_(e) {
  return kb.test(e);
}
function B_(e) {
  return er(kb, e);
}
const Sb = /^event (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function R_(e) {
  return Sb.test(e);
}
function C_(e) {
  return er(Sb, e);
}
const Ab = /^function (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)(?: (?<scope>external|public{1}))?(?: (?<stateMutability>pure|view|nonpayable|payable{1}))?(?: returns\s?\((?<returns>.*?)\))?$/;
function $_(e) {
  return Ab.test(e);
}
function U_(e) {
  return er(Ab, e);
}
const Eb = /^struct (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*) \{(?<properties>.*?)\}$/;
function _b(e) {
  return Eb.test(e);
}
function H_(e) {
  return er(Eb, e);
}
const Ib = /^constructor\((?<parameters>.*?)\)(?:\s(?<stateMutability>payable{1}))?$/;
function L_(e) {
  return Ib.test(e);
}
function N_(e) {
  return er(Ib, e);
}
const Tb = /^fallback\(\) external(?:\s(?<stateMutability>payable{1}))?$/;
function z_(e) {
  return Tb.test(e);
}
function M_(e) {
  return er(Tb, e);
}
const D_ = /^receive\(\) external payable$/;
function K_(e) {
  return D_.test(e);
}
const F_ = /* @__PURE__ */ new Set(["indexed"]), Ll = /* @__PURE__ */ new Set([
  "calldata",
  "memory",
  "storage"
]);
class j_ extends Mt {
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
class V_ extends Mt {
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
class q_ extends Mt {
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
class W_ extends Mt {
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
class G_ extends Mt {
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
class Z_ extends Mt {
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
class Y_ extends Mt {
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
class Bo extends Mt {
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
class X_ extends Mt {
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
class J_ extends Mt {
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
class Q_ extends Mt {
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
class eI extends Mt {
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
function tI(e, t, n) {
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
const zd = /* @__PURE__ */ new Map([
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
function nI(e, t = {}) {
  if ($_(e))
    return rI(e, t);
  if (R_(e))
    return iI(e, t);
  if (O_(e))
    return oI(e, t);
  if (L_(e))
    return sI(e, t);
  if (z_(e))
    return aI(e);
  if (K_(e))
    return {
      type: "receive",
      stateMutability: "payable"
    };
  throw new X_({ signature: e });
}
function rI(e, t = {}) {
  const n = U_(e);
  if (!n)
    throw new Bo({ signature: e, type: "function" });
  const r = Wt(n.parameters), i = [], o = r.length;
  for (let a = 0; a < o; a++)
    i.push(wi(r[a], {
      modifiers: Ll,
      structs: t,
      type: "function"
    }));
  const s = [];
  if (n.returns) {
    const a = Wt(n.returns), c = a.length;
    for (let d = 0; d < c; d++)
      s.push(wi(a[d], {
        modifiers: Ll,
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
function iI(e, t = {}) {
  const n = C_(e);
  if (!n)
    throw new Bo({ signature: e, type: "event" });
  const r = Wt(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(wi(r[s], {
      modifiers: F_,
      structs: t,
      type: "event"
    }));
  return { name: n.name, type: "event", inputs: i };
}
function oI(e, t = {}) {
  const n = B_(e);
  if (!n)
    throw new Bo({ signature: e, type: "error" });
  const r = Wt(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(wi(r[s], { structs: t, type: "error" }));
  return { name: n.name, type: "error", inputs: i };
}
function sI(e, t = {}) {
  const n = N_(e);
  if (!n)
    throw new Bo({ signature: e, type: "constructor" });
  const r = Wt(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(wi(r[s], { structs: t, type: "constructor" }));
  return {
    type: "constructor",
    stateMutability: n.stateMutability ?? "nonpayable",
    inputs: i
  };
}
function aI(e) {
  const t = M_(e);
  if (!t)
    throw new Bo({ signature: e, type: "fallback" });
  return {
    type: "fallback",
    stateMutability: t.stateMutability ?? "nonpayable"
  };
}
const cI = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*(?:\spayable)?)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, dI = /^\((?<type>.+?)\)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, lI = /^u?int$/;
function wi(e, t) {
  const n = tI(e, t?.type, t?.structs);
  if (zd.has(n))
    return zd.get(n);
  const r = xb.test(e), i = er(r ? dI : cI, e);
  if (!i)
    throw new q_({ param: e });
  if (i.name && fI(i.name))
    throw new W_({ param: e, name: i.name });
  const o = i.name ? { name: i.name } : {}, s = i.modifier === "indexed" ? { indexed: !0 } : {}, a = t?.structs ?? {};
  let c, d = {};
  if (r) {
    c = "tuple";
    const u = Wt(i.type), f = [], p = u.length;
    for (let h = 0; h < p; h++)
      f.push(wi(u[h], { structs: a }));
    d = { components: f };
  } else if (i.type in a)
    c = "tuple", d = { components: a[i.type] };
  else if (lI.test(i.type))
    c = `${i.type}256`;
  else if (i.type === "address payable")
    c = "address";
  else if (c = i.type, t?.type !== "struct" && !Pb(c))
    throw new V_({ type: c });
  if (i.modifier) {
    if (!t?.modifiers?.has?.(i.modifier))
      throw new G_({
        param: e,
        type: t?.type,
        modifier: i.modifier
      });
    if (Ll.has(i.modifier) && !pI(c, !!i.array))
      throw new Z_({
        param: e,
        type: t?.type,
        modifier: i.modifier
      });
  }
  const l = {
    type: `${c}${i.array ?? ""}`,
    ...o,
    ...s,
    ...d
  };
  return zd.set(n, l), l;
}
function Wt(e, t = [], n = "", r = 0) {
  const i = e.trim().length;
  for (let o = 0; o < i; o++) {
    const s = e[o], a = e.slice(o + 1);
    switch (s) {
      case ",":
        return r === 0 ? Wt(a, [...t, n.trim()]) : Wt(a, t, `${n}${s}`, r);
      case "(":
        return Wt(a, t, `${n}${s}`, r + 1);
      case ")":
        return Wt(a, t, `${n}${s}`, r - 1);
      default:
        return Wt(a, t, `${n}${s}`, r);
    }
  }
  if (n === "")
    return t;
  if (r !== 0)
    throw new eI({ current: n, depth: r });
  return t.push(n.trim()), t;
}
function Pb(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || bb.test(e) || vb.test(e);
}
const uI = /^(?:after|alias|anonymous|apply|auto|byte|calldata|case|catch|constant|copyof|default|defined|error|event|external|false|final|function|immutable|implements|in|indexed|inline|internal|let|mapping|match|memory|mutable|null|of|override|partial|private|promise|public|pure|reference|relocatable|return|returns|sizeof|static|storage|struct|super|supports|switch|this|true|try|typedef|typeof|var|view|virtual)$/;
function fI(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || e === "tuple" || bb.test(e) || vb.test(e) || uI.test(e);
}
function pI(e, t) {
  return t || e === "bytes" || e === "string" || e === "tuple";
}
function hI(e) {
  const t = {}, n = e.length;
  for (let s = 0; s < n; s++) {
    const a = e[s];
    if (!_b(a))
      continue;
    const c = H_(a);
    if (!c)
      throw new Bo({ signature: a, type: "struct" });
    const d = c.properties.split(";"), l = [], u = d.length;
    for (let f = 0; f < u; f++) {
      const h = d[f].trim();
      if (!h)
        continue;
      const w = wi(h, {
        type: "struct"
      });
      l.push(w);
    }
    if (!l.length)
      throw new J_({ signature: a });
    t[c.name] = l;
  }
  const r = {}, i = Object.entries(t), o = i.length;
  for (let s = 0; s < o; s++) {
    const [a, c] = i[s];
    r[a] = Ob(c, t);
  }
  return r;
}
const yI = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*)(?<array>(?:\[\d*?\])+?)?$/;
function Ob(e = [], t = {}, n = /* @__PURE__ */ new Set()) {
  const r = [], i = e.length;
  for (let o = 0; o < i; o++) {
    const s = e[o];
    if (xb.test(s.type))
      r.push(s);
    else {
      const c = er(yI, s.type);
      if (!c?.type)
        throw new Y_({ abiParameter: s });
      const { array: d, type: l } = c;
      if (l in t) {
        if (n.has(l))
          throw new Q_({ type: l });
        r.push({
          ...s,
          type: `tuple${d ?? ""}`,
          components: Ob(t[l], t, /* @__PURE__ */ new Set([...n, l]))
        });
      } else if (Pb(l))
        r.push(s);
      else
        throw new j_({ type: l });
    }
  }
  return r;
}
function wI(e) {
  const t = hI(e), n = [], r = e.length;
  for (let i = 0; i < r; i++) {
    const o = e[i];
    _b(o) || n.push(nI(o, t));
  }
  return n;
}
function Bb(e, { includeName: t = !1 } = {}) {
  return e ? e.map((n) => gI(n, { includeName: t })).join(t ? ", " : ",") : "";
}
function gI(e, { includeName: t }) {
  return e.type.startsWith("tuple") ? `(${Bb(e.components, { includeName: t })})${e.type.slice(5)}` : e.type + (t && e.name ? ` ${e.name}` : "");
}
function Hs(e, { strict: t = !0 } = {}) {
  return !e || typeof e != "string" ? !1 : t ? /^0x[0-9a-fA-F]*$/.test(e) : e.startsWith("0x");
}
function Fe(e) {
  return Hs(e, { strict: !1 }) ? Math.ceil((e.length - 2) / 2) : e.length;
}
const Rb = "2.54.6";
let Md = {
  getDocsUrl: ({ docsBaseUrl: e, docsPath: t = "", docsSlug: n }) => t ? `${e ?? "https://viem.sh"}${t}${n ? `#${n}` : ""}` : void 0,
  version: `viem@${Rb}`
};
class ie extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof ie ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof ie && n.cause.docsPath || n.docsPath, o = Md.getDocsUrl?.({ ...n, docsPath: i }), s = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...o ? [`Docs: ${o}`] : [],
      ...r ? [`Details: ${r}`] : [],
      ...Md.version ? [`Version: ${Md.version}`] : []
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
    }), this.details = r, this.docsPath = i, this.metaMessages = n.metaMessages, this.name = n.name ?? this.name, this.shortMessage = t, this.version = Rb;
  }
  walk(t) {
    return Cb(this, t);
  }
}
function Cb(e, t) {
  return t?.(e) ? e : e && typeof e == "object" && "cause" in e && e.cause !== void 0 ? Cb(e.cause, t) : t ? null : e;
}
class mI extends ie {
  constructor({ data: t, params: n, size: r }) {
    super([`Data size of ${r} bytes is too small for given parameters.`].join(`
`), {
      metaMessages: [
        `Params: (${Bb(n, { includeName: !0 })})`,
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
class bI extends ie {
  constructor({ cause: t } = {}) {
    super('Cannot decode zero data ("0x") with ABI parameters.', {
      name: "AbiDecodingZeroDataError",
      cause: t
    });
  }
}
class vI extends ie {
  constructor({ expectedLength: t, givenLength: n, type: r }) {
    super([
      `ABI encoding array length mismatch for type ${r}.`,
      `Expected length: ${t}`,
      `Given length: ${n}`
    ].join(`
`), { name: "AbiEncodingArrayLengthMismatchError" });
  }
}
class xI extends ie {
  constructor({ expectedSize: t, value: n }) {
    super(`Size of bytes "${n}" (bytes${Fe(n)}) does not match expected size (bytes${t}).`, { name: "AbiEncodingBytesSizeMismatchError" });
  }
}
class kI extends ie {
  constructor({ expectedLength: t, givenLength: n }) {
    super([
      "ABI encoding params/values length mismatch.",
      `Expected length (params): ${t}`,
      `Given length (values): ${n}`
    ].join(`
`), { name: "AbiEncodingLengthMismatchError" });
  }
}
class SI extends ie {
  constructor({ expectedSize: t, givenSize: n }) {
    super(`Expected bytes${t}, got bytes${n}.`, {
      name: "BytesSizeMismatchError"
    });
  }
}
class AI extends ie {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid encoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiEncodingType" });
  }
}
class EI extends ie {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid decoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiDecodingType" });
  }
}
class _I extends ie {
  constructor(t) {
    super([`Value "${t}" is not a valid array.`].join(`
`), {
      name: "InvalidArrayError"
    });
  }
}
class $b extends ie {
  constructor({ offset: t, position: n, size: r }) {
    super(`Slice ${n === "start" ? "starting" : "ending"} at offset "${t}" is out-of-bounds (size: ${r}).`, { name: "SliceOffsetOutOfBoundsError" });
  }
}
class Ub extends ie {
  constructor({ size: t, targetSize: n, type: r }) {
    super(`${r.charAt(0).toUpperCase()}${r.slice(1).toLowerCase()} size (${t}) exceeds padding size (${n}).`, { name: "SizeExceedsPaddingSizeError" });
  }
}
function Ro(e, { dir: t, size: n = 32 } = {}) {
  return typeof e == "string" ? Cr(e, { dir: t, size: n }) : II(e, { dir: t, size: n });
}
function Cr(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  const r = e.replace("0x", "");
  if (r.length > n * 2)
    throw new Ub({
      size: Math.ceil(r.length / 2),
      targetSize: n,
      type: "hex"
    });
  return `0x${r[t === "right" ? "padEnd" : "padStart"](n * 2, "0")}`;
}
function II(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  if (e.length > n)
    throw new Ub({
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
class mf extends ie {
  constructor({ max: t, min: n, signed: r, size: i, value: o }) {
    super(`Number "${o}" is not in safe ${i ? `${i * 8}-bit ${r ? "signed" : "unsigned"} ` : ""}integer range ${t ? `(${n} to ${t})` : `(above ${n})`}`, { name: "IntegerOutOfRangeError" });
  }
}
class TI extends ie {
  constructor(t) {
    super(`Bytes value "${t}" is not a valid boolean. The bytes array must contain a single byte of either a 0 or 1 value.`, {
      name: "InvalidBytesBooleanError"
    });
  }
}
class PI extends ie {
  constructor({ givenSize: t, maxSize: n }) {
    super(`Size cannot exceed ${n} bytes. Given size: ${t} bytes.`, { name: "SizeOverflowError" });
  }
}
function xs(e, { dir: t = "left" } = {}) {
  let n = typeof e == "string" ? e.replace("0x", "") : e, r = 0;
  for (let i = 0; i < n.length - 1 && n[t === "left" ? i : n.length - i - 1].toString() === "0"; i++)
    r++;
  return n = t === "left" ? n.slice(r) : n.slice(0, n.length - r), typeof e == "string" ? (n.length === 1 && t === "right" && (n = `${n}0`), `0x${n.length % 2 === 1 ? `0${n}` : n}`) : n;
}
function _n(e, { size: t }) {
  if (Fe(e) > t)
    throw new PI({
      givenSize: Fe(e),
      maxSize: t
    });
}
function Hb(e, t = {}) {
  const { signed: n } = t;
  t.size && _n(e, { size: t.size });
  const r = BigInt(e);
  if (!n)
    return r;
  const i = (e.length - 2) / 2, o = (1n << BigInt(i) * 8n - 1n) - 1n;
  return r <= o ? r : r - BigInt(`0x${"f".padStart(i * 2, "f")}`) - 1n;
}
function bf(e, t = {}) {
  const n = Hb(e, t), r = Number(n);
  if (!Number.isSafeInteger(r))
    throw new mf({
      max: `${Number.MAX_SAFE_INTEGER}`,
      min: `${Number.MIN_SAFE_INTEGER}`,
      signed: t.signed,
      size: t.size,
      value: `${n}n`
    });
  return r;
}
const OI = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function ks(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? re(e, t) : typeof e == "string" ? Nb(e, t) : typeof e == "boolean" ? Lb(e, t) : kt(e, t);
}
function Lb(e, t = {}) {
  const n = `0x${Number(e)}`;
  return typeof t.size == "number" ? (_n(n, { size: t.size }), Ro(n, { size: t.size })) : n;
}
function kt(e, t = {}) {
  let n = "";
  for (let i = 0; i < e.length; i++)
    n += OI[e[i]];
  const r = `0x${n}`;
  return typeof t.size == "number" ? (_n(r, { size: t.size }), Ro(r, { dir: "right", size: t.size })) : r;
}
function re(e, t = {}) {
  const { signed: n, size: r } = t, i = BigInt(e);
  let o;
  r ? n ? o = (1n << BigInt(r) * 8n - 1n) - 1n : o = 2n ** (BigInt(r) * 8n) - 1n : typeof e == "number" && (o = BigInt(Number.MAX_SAFE_INTEGER));
  const s = typeof o == "bigint" && n ? -o - 1n : 0;
  if (o && i > o || i < s) {
    const c = typeof e == "bigint" ? "n" : "";
    throw new mf({
      max: o ? `${o}${c}` : void 0,
      min: `${s}${c}`,
      signed: n,
      size: r,
      value: `${e}${c}`
    });
  }
  const a = `0x${(n && i < 0 ? (1n << BigInt(r * 8)) + BigInt(i) : i).toString(16)}`;
  return r ? Ro(a, { size: r }) : a;
}
const BI = /* @__PURE__ */ new TextEncoder();
function Nb(e, t = {}) {
  const n = BI.encode(e);
  return kt(n, t);
}
const RI = /* @__PURE__ */ new TextEncoder();
function vf(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? $I(e, t) : typeof e == "boolean" ? CI(e, t) : Hs(e) ? Mr(e, t) : zb(e, t);
}
function CI(e, t = {}) {
  const n = new Uint8Array(1);
  return n[0] = Number(e), typeof t.size == "number" ? (_n(n, { size: t.size }), Ro(n, { size: t.size })) : n;
}
const Cn = {
  zero: 48,
  nine: 57,
  A: 65,
  F: 70,
  a: 97,
  f: 102
};
function Ph(e) {
  if (e >= Cn.zero && e <= Cn.nine)
    return e - Cn.zero;
  if (e >= Cn.A && e <= Cn.F)
    return e - (Cn.A - 10);
  if (e >= Cn.a && e <= Cn.f)
    return e - (Cn.a - 10);
}
function Mr(e, t = {}) {
  let n = e;
  t.size && (_n(n, { size: t.size }), n = Ro(n, { dir: "right", size: t.size }));
  let r = n.slice(2);
  r.length % 2 && (r = `0${r}`);
  const i = r.length / 2, o = new Uint8Array(i);
  for (let s = 0, a = 0; s < i; s++) {
    const c = Ph(r.charCodeAt(a++)), d = Ph(r.charCodeAt(a++));
    if (c === void 0 || d === void 0)
      throw new ie(`Invalid byte sequence ("${r[a - 2]}${r[a - 1]}" in "${r}").`);
    o[s] = c * 16 + d;
  }
  return o;
}
function $I(e, t) {
  const n = re(e, t);
  return Mr(n);
}
function zb(e, t = {}) {
  const n = RI.encode(e);
  return typeof t.size == "number" ? (_n(n, { size: t.size }), Ro(n, { dir: "right", size: t.size })) : n;
}
const Sa = /* @__PURE__ */ BigInt(2 ** 32 - 1), Oh = /* @__PURE__ */ BigInt(32);
function UI(e, t = !1) {
  return t ? { h: Number(e & Sa), l: Number(e >> Oh & Sa) } : { h: Number(e >> Oh & Sa) | 0, l: Number(e & Sa) | 0 };
}
function HI(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: s, l: a } = UI(e[o], t);
    [r[o], i[o]] = [s, a];
  }
  return [r, i];
}
const LI = (e, t, n) => e << n | t >>> 32 - n, NI = (e, t, n) => t << n | e >>> 32 - n, zI = (e, t, n) => t << n - 32 | e >>> 64 - n, MI = (e, t, n) => e << n - 32 | t >>> 64 - n;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function DI(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Bh(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function Ss(e, ...t) {
  if (!DI(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Tc(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function Mb(e, t) {
  Ss(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function KI(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function As(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Dd(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function an(e, t) {
  return e << 32 - t | e >>> t;
}
const FI = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function jI(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function VI(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = jI(e[t]);
  return e;
}
const Rh = FI ? (e) => e : VI;
function qI(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function xf(e) {
  return typeof e == "string" && (e = qI(e)), Ss(e), e;
}
class Db {
}
function Kb(e) {
  const t = (r) => e().update(xf(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
const WI = BigInt(0), zo = BigInt(1), GI = BigInt(2), ZI = BigInt(7), YI = BigInt(256), XI = BigInt(113), Fb = [], jb = [], Vb = [];
for (let e = 0, t = zo, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], Fb.push(2 * (5 * r + n)), jb.push((e + 1) * (e + 2) / 2 % 64);
  let i = WI;
  for (let o = 0; o < 7; o++)
    t = (t << zo ^ (t >> ZI) * XI) % YI, t & GI && (i ^= zo << (zo << /* @__PURE__ */ BigInt(o)) - zo);
  Vb.push(i);
}
const qb = HI(Vb, !0), JI = qb[0], QI = qb[1], Ch = (e, t, n) => n > 32 ? zI(e, t, n) : LI(e, t, n), $h = (e, t, n) => n > 32 ? MI(e, t, n) : NI(e, t, n);
function e5(e, t = 24) {
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let s = 0; s < 10; s++)
      n[s] = e[s] ^ e[s + 10] ^ e[s + 20] ^ e[s + 30] ^ e[s + 40];
    for (let s = 0; s < 10; s += 2) {
      const a = (s + 8) % 10, c = (s + 2) % 10, d = n[c], l = n[c + 1], u = Ch(d, l, 1) ^ n[a], f = $h(d, l, 1) ^ n[a + 1];
      for (let p = 0; p < 50; p += 10)
        e[s + p] ^= u, e[s + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let s = 0; s < 24; s++) {
      const a = jb[s], c = Ch(i, o, a), d = $h(i, o, a), l = Fb[s];
      i = e[l], o = e[l + 1], e[l] = c, e[l + 1] = d;
    }
    for (let s = 0; s < 50; s += 10) {
      for (let a = 0; a < 10; a++)
        n[a] = e[s + a];
      for (let a = 0; a < 10; a++)
        e[s + a] ^= ~n[(a + 2) % 10] & n[(a + 4) % 10];
    }
    e[0] ^= JI[r], e[1] ^= QI[r];
  }
  As(n);
}
class kf extends Db {
  // NOTE: we accept arguments in bytes instead of bits here.
  constructor(t, n, r, i = !1, o = 24) {
    if (super(), this.pos = 0, this.posOut = 0, this.finished = !1, this.destroyed = !1, this.enableXOF = !1, this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.rounds = o, Bh(r), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = KI(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    Rh(this.state32), e5(this.state32, this.rounds), Rh(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    Tc(this), t = xf(t), Ss(t);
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
    Tc(this, !1), Ss(t), this.finish();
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
    return Bh(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (Mb(t, this), this.finished)
      throw new Error("digest() was already called");
    return this.writeInto(t), this.destroy(), t;
  }
  digest() {
    return this.digestInto(new Uint8Array(this.outputLen));
  }
  destroy() {
    this.destroyed = !0, As(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: s } = this;
    return t || (t = new kf(n, r, i, s, o)), t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = s, t.destroyed = this.destroyed, t;
  }
}
const t5 = (e, t, n) => Kb(() => new kf(t, e, n)), n5 = t5(1, 136, 256 / 8);
function hn(e, t) {
  const n = t || "hex", r = n5(Hs(e, { strict: !1 }) ? vf(e) : e);
  return n === "bytes" ? r : ks(r);
}
const r5 = (e) => hn(vf(e));
function i5(e) {
  return r5(e);
}
function o5(e) {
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
    throw new ie("Unable to normalize signature.");
  return i;
}
const s5 = (e) => {
  const t = typeof e == "string" ? e : P_(e);
  return o5(t);
};
function a5(e) {
  return i5(s5(e));
}
class xi extends ie {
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
class Wb extends Map {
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
const Kd = /* @__PURE__ */ new Wb(8192);
function Gb(e, t) {
  if (Kd.has(`${e}.${t}`))
    return Kd.get(`${e}.${t}`);
  const n = e.substring(2).toLowerCase(), r = hn(zb(n), "bytes"), i = n.split("");
  for (let s = 0; s < 40; s += 2)
    r[s >> 1] >> 4 >= 8 && i[s] && (i[s] = i[s].toUpperCase()), (r[s >> 1] & 15) >= 8 && i[s + 1] && (i[s + 1] = i[s + 1].toUpperCase());
  const o = `0x${i.join("")}`;
  return Kd.set(`${e}.${t}`, o), o;
}
const c5 = /^0x[a-fA-F0-9]{40}$/, Fd = /* @__PURE__ */ new Wb(8192);
function ki(e, t) {
  const { strict: n = !0 } = t ?? {}, r = `${e}.${n}`;
  if (Fd.has(r))
    return Fd.get(r);
  const i = c5.test(e) ? e.toLowerCase() === e ? !0 : n ? Gb(e) === e : !0 : !1;
  return Fd.set(r, i), i;
}
function d5(e) {
  return typeof e[0] == "string" ? Qt(e) : l5(e);
}
function l5(e) {
  let t = 0;
  for (const i of e)
    t += i.length;
  const n = new Uint8Array(t);
  let r = 0;
  for (const i of e)
    n.set(i, r), r += i.length;
  return n;
}
function Qt(e) {
  return `0x${e.reduce((t, n) => t + n.replace("0x", ""), "")}`;
}
function Sf(e, t, n, { strict: r } = {}) {
  return Hs(e, { strict: !1 }) ? Jb(e, t, n, {
    strict: r
  }) : Xb(e, t, n, {
    strict: r
  });
}
function Zb(e, t) {
  if (typeof t == "number" && t > 0 && t > Fe(e) - 1)
    throw new $b({
      offset: t,
      position: "start",
      size: Fe(e)
    });
}
function Yb(e, t, n) {
  if (typeof t == "number" && typeof n == "number" && Fe(e) !== n - t)
    throw new $b({
      offset: n,
      position: "end",
      size: Fe(e)
    });
}
function Xb(e, t, n, { strict: r } = {}) {
  Zb(e, t);
  const i = e.slice(t, n);
  return r && Yb(i, t, n), i;
}
function Jb(e, t, n, { strict: r } = {}) {
  Zb(e, t);
  const i = `0x${e.replace("0x", "").slice((t ?? 0) * 2, (n ?? e.length) * 2)}`;
  return r && Yb(i, t, n), i;
}
const u5 = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, Qb = /^(u?int)(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/;
function Af(e, t) {
  if (e.length !== t.length)
    throw new kI({
      expectedLength: e.length,
      givenLength: t.length
    });
  const n = f5({
    params: e,
    values: t
  });
  return _f(n);
}
function f5({ params: e, values: t }) {
  const n = [];
  for (let r = 0; r < e.length; r++)
    n.push(Ef({ param: e[r], value: t[r] }));
  return n;
}
function Ef({ param: e, value: t }) {
  const n = sd(e.type);
  if (n) {
    const [r, i] = n;
    return h5(t, { length: r, param: { ...e, type: i } });
  }
  if (e.type === "tuple")
    return b5(t, {
      param: e
    });
  if (e.type === "address")
    return p5(t);
  if (e.type === "bool")
    return w5(t);
  if (e.type.startsWith("uint") || e.type.startsWith("int")) {
    const r = e.type.startsWith("int"), [, , i = "256"] = Qb.exec(e.type) ?? [];
    return g5(t, {
      signed: r,
      size: Number(i)
    });
  }
  if (e.type.startsWith("bytes"))
    return y5(t, { param: e });
  if (e.type === "string")
    return m5(t);
  throw new AI(e.type, {
    docsPath: "/docs/contract/encodeAbiParameters"
  });
}
function _f(e) {
  let t = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: s, encoded: a } = e[o];
    s ? t += 32 : t += Fe(a);
  }
  const n = [], r = [];
  let i = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: s, encoded: a } = e[o];
    s ? (n.push(re(t + i, { size: 32 })), r.push(a), i += Fe(a)) : n.push(a);
  }
  return Qt([...n, ...r]);
}
function p5(e) {
  if (!ki(e))
    throw new xi({ address: e });
  return { dynamic: !1, encoded: Cr(e.toLowerCase()) };
}
function h5(e, { length: t, param: n }) {
  const r = t === null;
  if (!Array.isArray(e))
    throw new _I(e);
  if (!r && e.length !== t)
    throw new vI({
      expectedLength: t,
      givenLength: e.length,
      type: `${n.type}[${t}]`
    });
  let i = e.length === 0 && Nl(n);
  const o = [];
  for (let s = 0; s < e.length; s++) {
    const a = Ef({ param: n, value: e[s] });
    a.dynamic && (i = !0), o.push(a);
  }
  if (r || i) {
    const s = _f(o);
    if (r) {
      const a = re(o.length, { size: 32 });
      return {
        dynamic: !0,
        encoded: Qt([a, s])
      };
    }
    if (i)
      return { dynamic: !0, encoded: s };
  }
  return {
    dynamic: !1,
    encoded: Qt(o.map(({ encoded: s }) => s))
  };
}
function y5(e, { param: t }) {
  const [, n] = t.type.split("bytes"), r = Fe(e);
  if (!n) {
    let i = e;
    return r % 32 !== 0 && (i = Cr(i, {
      dir: "right",
      size: Math.ceil((e.length - 2) / 2 / 32) * 32
    })), {
      dynamic: !0,
      encoded: Qt([
        Cr(re(r, { size: 32 })),
        i
      ])
    };
  }
  if (r !== Number.parseInt(n, 10))
    throw new xI({
      expectedSize: Number.parseInt(n, 10),
      value: e
    });
  return { dynamic: !1, encoded: Cr(e, { dir: "right" }) };
}
function w5(e) {
  if (typeof e != "boolean")
    throw new ie(`Invalid boolean value: "${e}" (type: ${typeof e}). Expected: \`true\` or \`false\`.`);
  return { dynamic: !1, encoded: Cr(Lb(e)) };
}
function g5(e, { signed: t, size: n = 256 }) {
  if (typeof n == "number") {
    const r = 2n ** (BigInt(n) - (t ? 1n : 0n)) - 1n, i = t ? -r - 1n : 0n;
    if (e > r || e < i)
      throw new mf({
        max: r.toString(),
        min: i.toString(),
        signed: t,
        size: n / 8,
        value: e.toString()
      });
  }
  return {
    dynamic: !1,
    encoded: re(e, {
      size: 32,
      signed: t
    })
  };
}
function m5(e) {
  const t = Nb(e), n = Math.ceil(Fe(t) / 32), r = [];
  for (let i = 0; i < n; i++)
    r.push(Cr(Sf(t, i * 32, (i + 1) * 32), {
      dir: "right"
    }));
  return {
    dynamic: !0,
    encoded: Qt([
      Cr(re(Fe(t), { size: 32 })),
      ...r
    ])
  };
}
function b5(e, { param: t }) {
  let n = !1;
  const r = [];
  for (let i = 0; i < t.components.length; i++) {
    const o = t.components[i], s = Array.isArray(e) ? i : o.name, a = Ef({
      param: o,
      value: e[s]
    });
    r.push(a), a.dynamic && (n = !0);
  }
  return {
    dynamic: n,
    encoded: n ? _f(r) : Qt(r.map(({ encoded: i }) => i))
  };
}
function sd(e) {
  const t = e.match(/^(.*)\[(\d+)?\]$/);
  return t ? (
    // Return `null` if the array is dynamic.
    [t[2] ? Number(t[2]) : null, t[1]]
  ) : void 0;
}
function Nl(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components.some(Nl);
  const n = sd(t);
  return n ? Nl({ ...e, type: n[1] }) : !1;
}
const v5 = (e) => Sf(a5(e), 0, 4);
class Uh extends ie {
  constructor({ offset: t }) {
    super(`Offset \`${t}\` cannot be negative.`, {
      name: "NegativeOffsetError"
    });
  }
}
class x5 extends ie {
  constructor({ length: t, position: n }) {
    super(`Position \`${n}\` is out of bounds (\`0 < position < ${t}\`).`, { name: "PositionOutOfBoundsError" });
  }
}
class k5 extends ie {
  constructor({ count: t, limit: n }) {
    super(`Recursive read limit of \`${n}\` exceeded (recursive read count: \`${t}\`).`, { name: "RecursiveReadLimitExceededError" });
  }
}
const S5 = {
  bytes: new Uint8Array(),
  dataView: new DataView(new ArrayBuffer(0)),
  position: 0,
  positionReadCount: /* @__PURE__ */ new Map(),
  recursiveReadCount: 0,
  recursiveReadLimit: Number.POSITIVE_INFINITY,
  assertReadLimit() {
    if (this.recursiveReadCount >= this.recursiveReadLimit)
      throw new k5({
        count: this.recursiveReadCount + 1,
        limit: this.recursiveReadLimit
      });
  },
  assertPosition(e) {
    if (e < 0 || e > this.bytes.length - 1)
      throw new x5({
        length: this.bytes.length,
        position: e
      });
  },
  decrementPosition(e) {
    if (e < 0)
      throw new Uh({ offset: e });
    const t = this.position - e;
    this.assertPosition(t), this.position = t;
  },
  getReadCount(e) {
    return this.positionReadCount.get(e || this.position) || 0;
  },
  incrementPosition(e) {
    if (e < 0)
      throw new Uh({ offset: e });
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
function If(e, { recursiveReadLimit: t = 8192 } = {}) {
  const n = Object.create(S5);
  return n.bytes = e, n.dataView = new DataView(e.buffer ?? e, e.byteOffset, e.byteLength), n.positionReadCount = /* @__PURE__ */ new Map(), n.recursiveReadLimit = t, n;
}
function A5(e, t = {}) {
  typeof t.size < "u" && _n(e, { size: t.size });
  const n = kt(e, t);
  return Hb(n, t);
}
function E5(e, t = {}) {
  let n = e;
  if (typeof t.size < "u" && (_n(n, { size: t.size }), n = xs(n)), n.length > 1 || n[0] > 1)
    throw new TI(n);
  return !!n[0];
}
function Vn(e, t = {}) {
  typeof t.size < "u" && _n(e, { size: t.size });
  const n = kt(e, t);
  return bf(n, t);
}
function _5(e, t = {}) {
  let n = e;
  return typeof t.size < "u" && (_n(n, { size: t.size }), n = xs(n, { dir: "right" })), new TextDecoder().decode(n);
}
function I5(e, t) {
  const n = typeof t == "string" ? Mr(t) : t, r = If(n);
  if (Fe(n) === 0 && e.length > 0)
    throw new bI();
  if (Fe(t) && Fe(t) < 32)
    throw new mI({
      data: typeof t == "string" ? t : kt(t),
      params: e,
      size: Fe(t)
    });
  let i = 0;
  const o = [];
  for (let s = 0; s < e.length; ++s) {
    const a = e[s];
    i < n.length && r.setPosition(i);
    const [c, d] = Xi(r, a, {
      staticPosition: 0
    });
    i += d, o.push(c);
  }
  return o;
}
function Xi(e, t, { staticPosition: n }) {
  const r = sd(t.type);
  if (r) {
    const [i, o] = r;
    return P5(e, { ...t, type: o }, { length: i, staticPosition: n });
  }
  if (t.type === "tuple")
    return C5(e, t, { staticPosition: n });
  if (t.type === "address")
    return T5(e);
  if (t.type === "bool")
    return O5(e);
  if (t.type.startsWith("bytes"))
    return B5(e, t, { staticPosition: n });
  if (t.type.startsWith("uint") || t.type.startsWith("int"))
    return R5(e, t);
  if (t.type === "string")
    return $5(e, { staticPosition: n });
  throw new EI(t.type, {
    docsPath: "/docs/contract/decodeAbiParameters"
  });
}
const Hh = 32, zl = 32;
function T5(e) {
  const t = e.readBytes(32);
  return [Gb(kt(Xb(t, -20))), 32];
}
function P5(e, t, { length: n, staticPosition: r }) {
  if (n === null) {
    const s = Vn(e.readBytes(zl)), a = r + s, c = a + Hh;
    e.setPosition(a);
    const d = Vn(e.readBytes(Hh)), l = Es(t);
    let u = 0;
    const f = [];
    for (let p = 0; p < d; ++p) {
      e.setPosition(c + (l ? p * 32 : u));
      const [h, w] = Xi(e, t, {
        staticPosition: c
      });
      u += w, f.push(h), w === 0 && (e.assertReadLimit(), e._touch());
    }
    return e.setPosition(r + 32), [f, 32];
  }
  if (Es(t)) {
    const s = Vn(e.readBytes(zl)), a = r + s, c = [];
    for (let d = 0; d < n; ++d) {
      e.setPosition(a + d * 32);
      const [l] = Xi(e, t, {
        staticPosition: a
      });
      c.push(l);
    }
    return e.setPosition(r + 32), [c, 32];
  }
  let i = 0;
  const o = [];
  for (let s = 0; s < n; ++s) {
    const [a, c] = Xi(e, t, {
      staticPosition: r + i
    });
    i += c, o.push(a), c === 0 && (e.assertReadLimit(), e._touch());
  }
  return [o, i];
}
function O5(e) {
  return [E5(e.readBytes(32), { size: 32 }), 32];
}
function B5(e, t, { staticPosition: n }) {
  const [r, i] = t.type.split("bytes");
  if (!i) {
    const s = Vn(e.readBytes(32));
    e.setPosition(n + s);
    const a = Vn(e.readBytes(32));
    if (a === 0)
      return e.setPosition(n + 32), ["0x", 32];
    const c = e.readBytes(a);
    return e.setPosition(n + 32), [kt(c), 32];
  }
  return [kt(e.readBytes(Number.parseInt(i, 10), 32)), 32];
}
function R5(e, t) {
  const n = t.type.startsWith("int"), r = Number.parseInt(t.type.split("int")[1] || "256", 10), i = e.readBytes(32);
  return [
    r > 48 ? A5(i, { signed: n }) : Vn(i, { signed: n }),
    32
  ];
}
function C5(e, t, { staticPosition: n }) {
  const r = t.components.length === 0 || t.components.some(({ name: s }) => !s), i = r ? [] : {};
  let o = 0;
  if (Es(t)) {
    const s = Vn(e.readBytes(zl)), a = n + s;
    for (let c = 0; c < t.components.length; ++c) {
      const d = t.components[c];
      e.setPosition(a + o);
      const [l, u] = Xi(e, d, {
        staticPosition: a
      });
      o += u, i[r ? c : d?.name] = l;
    }
    return e.setPosition(n + 32), [i, 32];
  }
  for (let s = 0; s < t.components.length; ++s) {
    const a = t.components[s], [c, d] = Xi(e, a, {
      staticPosition: n
    });
    i[r ? s : a?.name] = c, o += d;
  }
  return [i, o];
}
function $5(e, { staticPosition: t }) {
  const n = Vn(e.readBytes(32)), r = t + n;
  e.setPosition(r);
  const i = Vn(e.readBytes(32));
  if (i === 0)
    return e.setPosition(t + 32), ["", 32];
  const o = e.readBytes(i, 32), s = _5(xs(o));
  return e.setPosition(t + 32), [s, 32];
}
function Es(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components?.some(Es);
  const n = sd(e.type);
  return !!(n && Es({ ...e, type: n[1] }));
}
const U5 = (e, t, n) => JSON.stringify(e, (r, i) => typeof i == "bigint" ? i.toString() : i, n), H5 = {
  ether: -9,
  wei: 9
};
function L5(e, t) {
  let n = e.toString();
  const r = n.startsWith("-");
  r && (n = n.slice(1)), n = n.padStart(t, "0");
  let [i, o] = [
    n.slice(0, n.length - t),
    n.slice(n.length - t)
  ];
  return o = o.replace(/(0+)$/, ""), `${r ? "-" : ""}${i || "0"}${o ? `.${o}` : ""}`;
}
function Ml(e, t = "wei") {
  return L5(e, H5[t]);
}
function N5(e) {
  const t = Object.entries(e).map(([r, i]) => i === void 0 || i === !1 ? null : [r, i]).filter(Boolean), n = t.reduce((r, [i]) => Math.max(r, i.length), 0);
  return t.map(([r, i]) => `  ${`${r}:`.padEnd(n + 1)}  ${i}`).join(`
`);
}
class z5 extends ie {
  constructor({ transaction: t }) {
    super("Cannot infer a transaction type from provided transaction.", {
      metaMessages: [
        "Provided Transaction:",
        "{",
        N5(t),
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
class M5 extends ie {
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
class D5 extends ie {
  constructor({ storageKey: t }) {
    super(`Size for storage key "${t}" is invalid. Expected 32 bytes. Got ${Math.floor((t.length - 2) / 2)} bytes.`, { name: "InvalidStorageKeySizeError" });
  }
}
function vo(e, t = "hex") {
  const n = e0(e), r = If(new Uint8Array(n.length));
  return n.encode(r), t === "hex" ? kt(r.bytes) : r.bytes;
}
function e0(e) {
  return Array.isArray(e) ? K5(e.map((t) => e0(t))) : F5(e);
}
function K5(e) {
  const t = e.reduce((i, o) => i + o.length, 0), n = t0(t);
  return {
    length: t <= 55 ? 1 + t : 1 + n + t,
    encode(i) {
      t <= 55 ? i.pushByte(192 + t) : (i.pushByte(247 + n), n === 1 ? i.pushUint8(t) : n === 2 ? i.pushUint16(t) : n === 3 ? i.pushUint24(t) : i.pushUint32(t));
      for (const { encode: o } of e)
        o(i);
    }
  };
}
function F5(e) {
  const t = typeof e == "string" ? Mr(e) : e, n = t0(t.length);
  return {
    length: t.length === 1 && t[0] < 128 ? 1 : t.length <= 55 ? 1 + t.length : 1 + n + t.length,
    encode(i) {
      t.length === 1 && t[0] < 128 ? i.pushBytes(t) : t.length <= 55 ? (i.pushByte(128 + t.length), i.pushBytes(t)) : (i.pushByte(183 + n), n === 1 ? i.pushUint8(t.length) : n === 2 ? i.pushUint16(t.length) : n === 3 ? i.pushUint24(t.length) : i.pushUint32(t.length), i.pushBytes(t));
    }
  };
}
function t0(e) {
  if (e < 2 ** 8)
    return 1;
  if (e < 2 ** 16)
    return 2;
  if (e < 2 ** 24)
    return 3;
  if (e < 2 ** 32)
    return 4;
  throw new ie("Length is too large.");
}
class ad extends ie {
  constructor({ cause: t, maxFeePerGas: n } = {}) {
    super(`The fee cap (\`maxFeePerGas\`${n ? ` = ${Ml(n)} gwei` : ""}) cannot be higher than the maximum allowed value (2^256-1).`, {
      cause: t,
      name: "FeeCapTooHighError"
    });
  }
}
Object.defineProperty(ad, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max fee per gas higher than 2\^256-1|fee cap higher than 2\^256-1/
});
class n0 extends ie {
  constructor({ cause: t, maxPriorityFeePerGas: n, maxFeePerGas: r } = {}) {
    super([
      `The provided tip (\`maxPriorityFeePerGas\`${n ? ` = ${Ml(n)} gwei` : ""}) cannot be higher than the fee cap (\`maxFeePerGas\`${r ? ` = ${Ml(r)} gwei` : ""}).`
    ].join(`
`), {
      cause: t,
      name: "TipAboveFeeCapError"
    });
  }
}
Object.defineProperty(n0, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max priority fee per gas higher than max fee per gas|tip higher than fee cap/
});
const Tf = 2n ** 256n - 1n;
function r0(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((o) => Mr(o)) : e.blobs, i = [];
  for (const o of r)
    i.push(Uint8Array.from(t.blobToKzgCommitment(o)));
  return n === "bytes" ? i : i.map((o) => kt(o));
}
function i0(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((s) => Mr(s)) : e.blobs, i = typeof e.commitments[0] == "string" ? e.commitments.map((s) => Mr(s)) : e.commitments, o = [];
  for (let s = 0; s < r.length; s++) {
    const a = r[s], c = i[s];
    o.push(Uint8Array.from(t.computeBlobKzgProof(a, c)));
  }
  return n === "bytes" ? o : o.map((s) => kt(s));
}
function j5(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), s = Number(n >> i & o), a = Number(n & o), c = r ? 4 : 0, d = r ? 0 : 4;
  e.setUint32(t + c, s, r), e.setUint32(t + d, a, r);
}
function V5(e, t, n) {
  return e & t ^ ~e & n;
}
function q5(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
class W5 extends Db {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Dd(this.buffer);
  }
  update(t) {
    Tc(this), t = xf(t), Ss(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let s = 0; s < o; ) {
      const a = Math.min(i - this.pos, o - s);
      if (a === i) {
        const c = Dd(t);
        for (; i <= o - s; s += i)
          this.process(c, s);
        continue;
      }
      r.set(t.subarray(s, s + a), this.pos), this.pos += a, s += a, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Tc(this), Mb(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: s } = this;
    n[s++] = 128, As(this.buffer.subarray(s)), this.padOffset > i - s && (this.process(r, 0), s = 0);
    for (let u = s; u < i; u++)
      n[u] = 0;
    j5(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const a = Dd(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      a.setUint32(4 * u, l[u], o);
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
const vr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), G5 = /* @__PURE__ */ Uint32Array.from([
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
]), xr = /* @__PURE__ */ new Uint32Array(64);
class Z5 extends W5 {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = vr[0] | 0, this.B = vr[1] | 0, this.C = vr[2] | 0, this.D = vr[3] | 0, this.E = vr[4] | 0, this.F = vr[5] | 0, this.G = vr[6] | 0, this.H = vr[7] | 0;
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
      xr[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = xr[u - 15], p = xr[u - 2], h = an(f, 7) ^ an(f, 18) ^ f >>> 3, w = an(p, 17) ^ an(p, 19) ^ p >>> 10;
      xr[u] = w + xr[u - 7] + h + xr[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: s, E: a, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = an(a, 6) ^ an(a, 11) ^ an(a, 25), p = l + f + V5(a, c, d) + G5[u] + xr[u] | 0, w = (an(r, 2) ^ an(r, 13) ^ an(r, 22)) + q5(r, i, o) | 0;
      l = d, d = c, c = a, a = s + p | 0, s = o, o = i, i = r, r = p + w | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, s = s + this.D | 0, a = a + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, s, a, c, d, l);
  }
  roundClean() {
    As(xr);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), As(this.buffer);
  }
}
const Y5 = /* @__PURE__ */ Kb(() => new Z5()), X5 = Y5;
function J5(e, t) {
  return X5(Hs(e, { strict: !1 }) ? vf(e) : e);
}
function Q5(e) {
  const { commitment: t, version: n = 1 } = e, r = e.to ?? (typeof t == "string" ? "hex" : "bytes"), i = J5(t);
  return i.set([n], 0), r === "bytes" ? i : kt(i);
}
function e6(e) {
  const { commitments: t, version: n } = e, r = e.to ?? (typeof t[0] == "string" ? "hex" : "bytes"), i = [];
  for (const o of t)
    i.push(Q5({
      commitment: o,
      to: r,
      version: n
    }));
  return i;
}
const Lh = 6, o0 = 32, Pf = 4096, s0 = o0 * Pf, Nh = s0 * Lh - // terminator byte (0x80).
1 - // zero byte (0x00) appended to each field element.
1 * Pf * Lh, a0 = 1;
class t6 extends ie {
  constructor({ maxSize: t, size: n }) {
    super("Blob size is too large.", {
      metaMessages: [`Max: ${t} bytes`, `Given: ${n} bytes`],
      name: "BlobSizeTooLargeError"
    });
  }
}
class c0 extends ie {
  constructor() {
    super("Blob data must not be empty.", { name: "EmptyBlobError" });
  }
}
class n6 extends ie {
  constructor({ hash: t, size: n }) {
    super(`Versioned hash "${t}" size is invalid.`, {
      metaMessages: ["Expected: 32", `Received: ${n}`],
      name: "InvalidVersionedHashSizeError"
    });
  }
}
class r6 extends ie {
  constructor({ hash: t, version: n }) {
    super(`Versioned hash "${t}" version is invalid.`, {
      metaMessages: [
        `Expected: ${a0}`,
        `Received: ${n}`
      ],
      name: "InvalidVersionedHashVersionError"
    });
  }
}
function i6(e) {
  const t = e.to ?? (typeof e.data == "string" ? "hex" : "bytes"), n = typeof e.data == "string" ? Mr(e.data) : e.data, r = Fe(n);
  if (!r)
    throw new c0();
  if (r > Nh)
    throw new t6({
      maxSize: Nh,
      size: r
    });
  const i = [];
  let o = !0, s = 0;
  for (; o; ) {
    const a = If(new Uint8Array(s0));
    let c = 0;
    for (; c < Pf; ) {
      const d = n.slice(s, s + (o0 - 1));
      if (a.pushByte(0), a.pushBytes(d), d.length < 31) {
        a.pushByte(128), o = !1;
        break;
      }
      c++, s += 31;
    }
    i.push(a);
  }
  return t === "bytes" ? i.map((a) => a.bytes) : i.map((a) => kt(a.bytes));
}
function o6(e) {
  const { data: t, kzg: n, to: r } = e, i = e.blobs ?? i6({ data: t, to: r }), o = e.commitments ?? r0({ blobs: i, kzg: n, to: r }), s = e.proofs ?? i0({ blobs: i, commitments: o, kzg: n, to: r }), a = [];
  for (let c = 0; c < i.length; c++)
    a.push({
      blob: i[c],
      commitment: o[c],
      proof: s[c]
    });
  return a;
}
function s6(e) {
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
  throw new z5({ transaction: e });
}
class cd extends ie {
  constructor({ chainId: t }) {
    super(typeof t == "number" ? `Chain ID "${t}" is invalid.` : "Chain ID is invalid.", { name: "InvalidChainIdError" });
  }
}
function a6(e) {
  const { authorizationList: t } = e;
  if (t)
    for (const n of t) {
      const { chainId: r } = n, i = n.address;
      if (!ki(i))
        throw new xi({ address: i });
      if (r < 0)
        throw new cd({ chainId: r });
    }
  Of(e);
}
function c6(e) {
  const { blobVersionedHashes: t } = e;
  if (t) {
    if (t.length === 0)
      throw new c0();
    for (const n of t) {
      const r = Fe(n), i = bf(Sf(n, 0, 1));
      if (r !== 32)
        throw new n6({ hash: n, size: r });
      if (i !== a0)
        throw new r6({
          hash: n,
          version: i
        });
    }
  }
  Of(e);
}
function Of(e) {
  const { chainId: t, maxPriorityFeePerGas: n, maxFeePerGas: r, to: i } = e;
  if (t <= 0)
    throw new cd({ chainId: t });
  if (i && !ki(i))
    throw new xi({ address: i });
  if (r && r > Tf)
    throw new ad({ maxFeePerGas: r });
  if (n && r && n > r)
    throw new n0({ maxFeePerGas: r, maxPriorityFeePerGas: n });
}
function d6(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (t <= 0)
    throw new cd({ chainId: t });
  if (o && !ki(o))
    throw new xi({ address: o });
  if (n || i)
    throw new ie("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid EIP-2930 Transaction attribute.");
  if (r && r > Tf)
    throw new ad({ maxFeePerGas: r });
}
function l6(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (o && !ki(o))
    throw new xi({ address: o });
  if (typeof t < "u" && t <= 0)
    throw new cd({ chainId: t });
  if (n || i)
    throw new ie("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid Legacy Transaction attribute.");
  if (r && r > Tf)
    throw new ad({ maxFeePerGas: r });
}
function dd(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (let n = 0; n < e.length; n++) {
    const { address: r, storageKeys: i } = e[n];
    for (let o = 0; o < i.length; o++)
      if (i[o].length - 2 !== 64)
        throw new D5({ storageKey: i[o] });
    if (!ki(r, { strict: !1 }))
      throw new xi({ address: r });
    t.push([r, i]);
  }
  return t;
}
function u6(e, t) {
  const n = s6(e);
  return n === "eip1559" ? h6(e, t) : n === "eip2930" ? y6(e, t) : n === "eip4844" ? p6(e, t) : n === "eip7702" ? f6(e, t) : w6(e);
}
function f6(e, t) {
  const { authorizationList: n, chainId: r, gas: i, nonce: o, to: s, value: a, maxFeePerGas: c, maxPriorityFeePerGas: d, accessList: l, data: u } = e;
  a6(e);
  const f = dd(l), p = g6(n);
  return Qt([
    "0x04",
    vo([
      re(r),
      o ? re(o) : "0x",
      d ? re(d) : "0x",
      c ? re(c) : "0x",
      i ? re(i) : "0x",
      s ?? "0x",
      a ? re(a) : "0x",
      u ?? "0x",
      f,
      p,
      ...Ls(e, t)
    ])
  ]);
}
function p6(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: s, maxFeePerBlobGas: a, maxFeePerGas: c, maxPriorityFeePerGas: d, accessList: l, data: u } = e;
  c6(e);
  let f = e.blobVersionedHashes, p = e.sidecars;
  if (e.blobs && (typeof f > "u" || typeof p > "u")) {
    const x = typeof e.blobs[0] == "string" ? e.blobs : e.blobs.map(($) => kt($)), S = e.kzg, E = r0({
      blobs: x,
      kzg: S
    });
    if (typeof f > "u" && (f = e6({
      commitments: E
    })), typeof p > "u") {
      const $ = i0({ blobs: x, commitments: E, kzg: S });
      p = o6({ blobs: x, commitments: E, proofs: $ });
    }
  }
  const h = dd(l), w = [
    re(n),
    i ? re(i) : "0x",
    d ? re(d) : "0x",
    c ? re(c) : "0x",
    r ? re(r) : "0x",
    o ?? "0x",
    s ? re(s) : "0x",
    u ?? "0x",
    h,
    a ? re(a) : "0x",
    f ?? [],
    ...Ls(e, t)
  ], y = [], m = [], b = [];
  if (p)
    for (let x = 0; x < p.length; x++) {
      const { blob: S, commitment: E, proof: $ } = p[x];
      y.push(S), m.push(E), b.push($);
    }
  return Qt([
    "0x03",
    // If sidecars are enabled, envelope turns into a "wrapper":
    vo(p ? [w, y, m, b] : w)
  ]);
}
function h6(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: s, maxFeePerGas: a, maxPriorityFeePerGas: c, accessList: d, data: l } = e;
  Of(e);
  const u = dd(d), f = [
    re(n),
    i ? re(i) : "0x",
    c ? re(c) : "0x",
    a ? re(a) : "0x",
    r ? re(r) : "0x",
    o ?? "0x",
    s ? re(s) : "0x",
    l ?? "0x",
    u,
    ...Ls(e, t)
  ];
  return Qt([
    "0x02",
    vo(f)
  ]);
}
function y6(e, t) {
  const { chainId: n, gas: r, data: i, nonce: o, to: s, value: a, accessList: c, gasPrice: d } = e;
  d6(e);
  const l = dd(c), u = [
    re(n),
    o ? re(o) : "0x",
    d ? re(d) : "0x",
    r ? re(r) : "0x",
    s ?? "0x",
    a ? re(a) : "0x",
    i ?? "0x",
    l,
    ...Ls(e, t)
  ];
  return Qt([
    "0x01",
    vo(u)
  ]);
}
function w6(e, t) {
  const { chainId: n = 0, gas: r, data: i, nonce: o, to: s, value: a, gasPrice: c } = e;
  l6(e);
  let d = [
    o ? re(o) : "0x",
    c ? re(c) : "0x",
    r ? re(r) : "0x",
    s ?? "0x",
    a ? re(a) : "0x",
    i ?? "0x"
  ];
  return n > 0 && (d = [
    ...d,
    re(n),
    "0x",
    "0x"
  ]), vo(d);
}
function Ls(e, t) {
  const n = t ?? e, { v: r, yParity: i } = n;
  if (typeof n.r > "u")
    return [];
  if (typeof n.s > "u")
    return [];
  if (typeof r > "u" && typeof i > "u")
    return [];
  const o = xs(n.r), s = xs(n.s);
  return [typeof i == "number" ? i ? re(1) : "0x" : r === 0n ? "0x" : r === 1n ? re(1) : r === 27n ? "0x" : re(1), o === "0x00" ? "0x" : o, s === "0x00" ? "0x" : s];
}
function g6(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (const n of e) {
    const { chainId: r, nonce: i, ...o } = n, s = n.address;
    t.push([
      r ? ks(r) : "0x",
      s,
      i ? ks(i) : "0x",
      ...Ls({}, o)
    ]);
  }
  return t;
}
class m6 extends ie {
  constructor({ domain: t }) {
    super(`Invalid domain "${U5(t)}".`, {
      metaMessages: ["Must be a valid EIP-712 domain."]
    });
  }
}
class b6 extends ie {
  constructor({ primaryType: t, types: n }) {
    super(`Invalid primary type \`${t}\` must be one of \`${JSON.stringify(Object.keys(n))}\`.`, {
      docsPath: "/api/glossary/Errors#typeddatainvalidprimarytypeerror",
      metaMessages: ["Check that the primary type is a key in `types`."]
    });
  }
}
class v6 extends ie {
  constructor({ type: t }) {
    super(`Struct type "${t}" is invalid.`, {
      metaMessages: ["Struct type must not be a Solidity type."],
      name: "InvalidStructTypeError"
    });
  }
}
function x6(e) {
  const { domain: t, message: n, primaryType: r, types: i } = e, o = (s, a) => {
    for (const c of s) {
      const { name: d, type: l } = c, u = a[d], f = l.match(Qb);
      if (f && (typeof u == "number" || typeof u == "bigint")) {
        const [w, y, m] = f;
        re(u, {
          signed: y === "int",
          size: Number.parseInt(m, 10) / 8
        });
      }
      if (l === "address" && typeof u == "string" && !ki(u))
        throw new xi({ address: u });
      const p = l.match(u5);
      if (p) {
        const [w, y] = p;
        if (y && Fe(u) !== Number.parseInt(y, 10))
          throw new SI({
            expectedSize: Number.parseInt(y, 10),
            givenSize: Fe(u)
          });
      }
      const h = i[l];
      h && (k6(l), o(h, u));
    }
  };
  if (i.EIP712Domain && t) {
    if (typeof t != "object")
      throw new m6({ domain: t });
    o(i.EIP712Domain, t);
  }
  if (r !== "EIP712Domain")
    if (i[r])
      o(i[r], n);
    else
      throw new b6({ primaryType: r, types: i });
}
function d0({ domain: e }) {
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
function k6(e) {
  if (e === "address" || e === "bool" || e === "string" || e.startsWith("bytes") || e.startsWith("uint") || e.startsWith("int"))
    throw new v6({ type: e });
}
function S6(e) {
  const { domain: t = {}, message: n, primaryType: r } = e, i = {
    EIP712Domain: d0({ domain: t }),
    ...e.types
  };
  x6({
    domain: t,
    message: n,
    primaryType: r,
    types: i
  });
  const o = ["0x1901"];
  return t && o.push(A6({
    domain: t,
    types: i
  })), r !== "EIP712Domain" && o.push(l0({
    data: n,
    primaryType: r,
    types: i
  })), hn(d5(o));
}
function A6({ domain: e, types: t }) {
  return l0({
    data: e,
    primaryType: "EIP712Domain",
    types: t
  });
}
function l0({ data: e, primaryType: t, types: n }) {
  const r = u0({
    data: e,
    primaryType: t,
    types: n
  });
  return hn(r);
}
function u0({ data: e, primaryType: t, types: n }) {
  const r = [{ type: "bytes32" }], i = [E6({ primaryType: t, types: n })];
  for (const o of n[t]) {
    const [s, a] = p0({
      types: n,
      name: o.name,
      type: o.type,
      value: e[o.name]
    });
    r.push(s), i.push(a);
  }
  return Af(r, i);
}
function E6({ primaryType: e, types: t }) {
  const n = ks(_6({ primaryType: e, types: t }));
  return hn(n);
}
function _6({ primaryType: e, types: t }) {
  let n = "";
  const r = f0({ primaryType: e, types: t });
  r.delete(e);
  const i = [e, ...Array.from(r).sort()];
  for (const o of i)
    n += `${o}(${t[o].map(({ name: s, type: a }) => `${a} ${s}`).join(",")})`;
  return n;
}
function f0({ primaryType: e, types: t }, n = /* @__PURE__ */ new Set()) {
  const i = e.match(/^\w*/u)?.[0];
  if (n.has(i) || t[i] === void 0)
    return n;
  n.add(i);
  for (const o of t[i])
    f0({ primaryType: o.type, types: t }, n);
  return n;
}
function p0({ types: e, name: t, type: n, value: r }) {
  if (e[n] !== void 0)
    return [
      { type: "bytes32" },
      hn(u0({ data: r, primaryType: n, types: e }))
    ];
  if (n === "bytes")
    return [{ type: "bytes32" }, hn(r)];
  if (n === "string")
    return [{ type: "bytes32" }, hn(ks(r))];
  if (n.lastIndexOf("]") === n.length - 1) {
    const i = n.slice(0, n.lastIndexOf("[")), o = r.map((s) => p0({
      name: t,
      type: i,
      types: e,
      value: s
    }));
    return [
      { type: "bytes32" },
      hn(Af(o.map(([s]) => s), o.map(([, s]) => s)))
    ];
  }
  return [{ type: n }, r];
}
function I6(e) {
  const t = Jb(e, 0, 1);
  if (t === "0x04")
    return "eip7702";
  if (t === "0x03")
    return "eip4844";
  if (t === "0x02")
    return "eip1559";
  if (t === "0x01")
    return "eip2930";
  if (t !== "0x" && bf(t) >= 192)
    return "legacy";
  throw new M5({ serializedType: t });
}
const zh = "bitcoin-taproot-keypath-v1", Mh = "bip341-sighash-default-keypath", h0 = ["bitcoin", "testnet", "signet", "regtest"], xo = 21000000n * 100000000n, y0 = 137, w0 = /^[0-9a-f]+$/, T6 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", P6 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", O6 = 734539939, B6 = 1;
function ue(e) {
  throw new g("invalid_payload", e);
}
function Dh(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && ue(`${t} must be an object`), e;
}
function Kh(e, t, n) {
  const r = Object.keys(e).filter((o) => !t.includes(o));
  r.length > 0 && ue(`${n} carries unsupported fields: ${r.sort().join(", ")}`);
  const i = t.filter((o) => !(o in e));
  i.length > 0 && ue(`${n} is missing required fields: ${i.join(", ")}`);
}
function za(e, t, n) {
  return (typeof e != "string" || n !== void 0 && e.length !== n || e.length === 0 || !w0.test(e)) && ue(`${t} must be lowercase hexadecimal${n === void 0 ? "" : ` of length ${n}`}`), e;
}
function R6(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < n || e > r) && ue(`${t} must be an integer in ${n}..${r}`), e;
}
function _e(...e) {
  const t = new Uint8Array(e.reduce((r, i) => r + i.length, 0));
  let n = 0;
  for (const r of e)
    t.set(r, n), n += r.length;
  return t;
}
function $i(e, t, n, r) {
  return t + n > e.length && ue(`transaction is truncated while reading ${r}`), [e.slice(t, t + n), t + n];
}
function Aa(e, t, n) {
  t >= e.length && ue(`transaction is truncated before ${n}`);
  const r = e[t];
  return r >= 253 && ue(`${n} must use a single-byte CompactSize`), [r, t + 1];
}
function jd(e) {
  return ((e[0] ?? 0) | (e[1] ?? 0) << 8 | (e[2] ?? 0) << 16 | (e[3] ?? 0) << 24) >>> 0;
}
function C6(e) {
  let t = 0n;
  for (let n = 0; n < 8; n += 1) t |= BigInt(e[n] ?? 0) << BigInt(n * 8);
  return t;
}
function lt(e) {
  return new Uint8Array([e & 255, e >>> 8 & 255, e >>> 16 & 255, e >>> 24 & 255]);
}
function Pc(e) {
  const t = new Uint8Array(8);
  let n = e;
  for (let r = 0; r < 8; r += 1)
    t[r] = Number(n & 0xffn), n >>= 8n;
  return t;
}
function g0(e) {
  if (e.length === 25 && e[0] === 118 && e[1] === 169 && e[2] === 20 && e[23] === 136 && e[24] === 172) return "p2pkh";
  if (e.length === 23 && e[0] === 169 && e[1] === 20 && e[22] === 135) return "p2sh";
  if (e.length === 22 && e[0] === 0 && e[1] === 20) return "p2wpkh";
  if (e.length === 34 && e[0] === 0 && e[1] === 32) return "p2wsh";
  if (e.length === 34 && e[0] === 81 && e[1] === 32) return "p2tr";
  ue("transaction output uses an unsupported script template");
}
function m0(e) {
  (e.length === 0 || e.length % 2 || e.length > y0 * 2 || !w0.test(e)) && ue("unsignedTransaction must be lowercase hex, without 0x or whitespace, and at most 137 bytes");
  const t = Uint8Array.from(e.match(/../g), (H) => Number.parseInt(H, 16));
  (t.length < 4 || t[0] !== 2 || t[1] !== 0 || t[2] !== 0 || t[3] !== 0) && ue("transaction version must be exactly 2");
  let n = 4;
  const [r, i] = Aa(t, n, "input count");
  n = i, r !== 1 && ue("transaction must contain exactly one input");
  const [o, s] = $i(t, n, 32, "outpoint hash");
  n = s, o.every((H) => H === 0) && ue("outpoint hash must not be null");
  const [a, c] = $i(t, n, 4, "outpoint index");
  n = c;
  const d = jd(a), [l, u] = Aa(t, n, "scriptSig length");
  n = u, l !== 0 && ue("scriptSig must be empty");
  const [f, p] = $i(t, n, 4, "sequence");
  n = p;
  const h = jd(f);
  h !== 4294967293 && h !== 4294967294 && h !== 4294967295 && ue("sequence must be 0xfffffffd, 0xfffffffe, or 0xffffffff");
  const [w, y] = Aa(t, n, "output count");
  n = y, w !== 1 && w !== 2 && ue("transaction must contain one or two outputs");
  const m = [], b = { p2pkh: 546n, p2sh: 540n, p2wpkh: 294n, p2wsh: 330n, p2tr: 330n };
  for (let H = 0; H < w; H += 1) {
    const [U, R] = $i(t, n, 8, `output ${H} amount`);
    n = R;
    const N = C6(U);
    (N < 1n || N > xo) && ue(`output ${H} amount is outside the Bitcoin money range`);
    const [K, T] = Aa(t, n, `output ${H} script length`);
    n = T;
    const [I, k] = $i(t, n, K, `output ${H} script`);
    n = k;
    const v = g0(I);
    K !== { p2pkh: 25, p2sh: 23, p2wpkh: 22, p2wsh: 34, p2tr: 34 }[v] && ue(`output ${H} script length is not canonical for ${v}`), N < b[v] && ue(`output ${H} is below the V1 ${v} dust floor`), m.push({ amountSats: N, scriptPubKey: I, kind: v });
  }
  const [x, S] = $i(t, n, 4, "locktime");
  n = S;
  const E = jd(x);
  E !== 0 && ue("locktime must be exactly zero"), n !== t.length && ue("transaction has trailing bytes");
  const $ = m.reduce((H, U) => H + U.amountSats, 0n);
  return ($ < 1n || $ > xo) && ue("output total is outside the Bitcoin money range"), { raw: t, prevoutHashLe: o, prevoutIndex: d, sequence: h, outputs: m, locktime: E };
}
function $6(e, t) {
  const n = ne(new TextEncoder().encode(e));
  return ne(_e(n, n, t));
}
function U6(e, t, n) {
  const r = _e(e.prevoutHashLe, lt(e.prevoutIndex)), i = _e(new Uint8Array([n.length]), n), o = e.outputs.map((a) => _e(Pc(a.amountSats), new Uint8Array([a.scriptPubKey.length]), a.scriptPubKey)), s = _e(
    new Uint8Array([0, 0]),
    lt(2),
    lt(e.locktime),
    ne(r),
    ne(Pc(t)),
    ne(i),
    ne(lt(e.sequence)),
    ne(_e(...o)),
    new Uint8Array([0]),
    lt(0)
  );
  return $6("TapSighash", s);
}
function H6(e) {
  return BigInt(`0x${q(e)}`);
}
function Dl(e) {
  return vu(ne(e));
}
function Fh(e, t) {
  const n = _e(new Uint8Array([e]), t), r = ne(ne(n)).slice(0, 4), i = _e(n, r);
  let o = H6(i), s = "";
  for (; o > 0n; ) {
    const a = Number(o % 58n);
    s = T6[a] + s, o /= 58n;
  }
  for (const a of i) {
    if (a !== 0) break;
    s = `1${s}`;
  }
  return s;
}
function L6(e, t, n) {
  let r = 0, i = 0;
  const o = [], s = (1 << n) - 1;
  for (const a of e)
    for (r = r << t | a, i += t; i >= n; )
      i -= n, o.push(r >> i & s);
  return i > 0 && o.push(r << n - i & s), o;
}
function N6(e) {
  const t = [996825010, 642813549, 513874426, 1027748829, 705979059];
  let n = 1;
  for (const r of e) {
    const i = n >>> 25;
    n = (n & 33554431) << 5 ^ r;
    for (let o = 0; o < 5; o += 1) i >>> o & 1 && (n ^= t[o]);
  }
  return n >>> 0;
}
function Vd(e, t, n) {
  const r = e === "bitcoin" ? "bc" : e === "regtest" ? "bcrt" : "tb", i = [t, ...L6(n, 8, 5)], o = [...r].map((d) => d.charCodeAt(0) >> 5).concat([0], [...r].map((d) => d.charCodeAt(0) & 31)), s = t === 0 ? B6 : O6, a = N6(o.concat(i, [0, 0, 0, 0, 0, 0])) ^ s, c = Array.from({ length: 6 }, (d, l) => a >>> 5 * (5 - l) & 31);
  return `${r}1${i.concat(c).map((d) => P6[d]).join("")}`;
}
function _s(e, t) {
  const n = g0(t), r = e === "bitcoin";
  return n === "p2pkh" ? Fh(r ? 0 : 111, t.slice(3, 23)) : n === "p2sh" ? Fh(r ? 5 : 196, t.slice(2, 22)) : n === "p2wpkh" || n === "p2wsh" ? Vd(e, 0, t.slice(2)) : Vd(e, 1, t.slice(2));
}
function z6(e) {
  const t = Dl(e), n = _e(new Uint8Array([0, 20]), t);
  return [
    _e(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    n,
    _e(new Uint8Array([169, 20]), Dl(n), new Uint8Array([135]))
  ];
}
function Ji(e, t) {
  return e.length === t.length && e.every((n, r) => n === t[r]);
}
function Ea(e) {
  const t = e / 100000000n, n = e % 100000000n;
  return n === 0n ? `${t}.00000000` : `${t}.${n.toString().padStart(8, "0")}`;
}
function b0(e, t) {
  const n = e / BigInt(t), r = e % BigInt(t);
  if (r === 0n) return `${n.toString()} sat/vB`;
  const i = (r * 10000n / BigInt(t)).toString().padStart(4, "0").replace(/0+$/, "");
  return `${n.toString()}.${i} sat/vB`;
}
function v0(e) {
  return q(ne(ne(e.raw)).slice().reverse());
}
function M6(e, t) {
  const n = t.transaction, r = J("bitcoin.network", { network: e.network }), i = [
    J("bitcoin.title"),
    ...t.highFeeWarning ? [J("bitcoin.highFeeWarning"), ""] : [],
    r,
    J("bitcoin.networkWarning"),
    J("bitcoin.input", { txid: q(n.prevoutHashLe.slice().reverse()), vout: n.prevoutIndex }),
    J("bitcoin.inputAmount", { sats: e.prevout.amountSats, btc: Ea(BigInt(e.prevout.amountSats)) }),
    J("bitcoin.outputs")
  ];
  return n.outputs.forEach((o, s) => {
    const a = t.sameKeyOutputIndexes.includes(s);
    i.push(J("bitcoin.output", {
      index: s + 1,
      address: _s(e.network, o.scriptPubKey),
      sats: o.amountSats.toString(),
      btc: Ea(o.amountSats),
      role: J(a ? "bitcoin.sameKeyReturn" : "bitcoin.recipient")
    }));
  }), i.push(
    J("bitcoin.fee", { sats: t.feeSats.toString(), btc: Ea(t.feeSats), rate: b0(t.feeSats, t.signedVsize) }),
    J("bitcoin.vsize", { vsize: t.signedVsize }),
    J(n.sequence === 4294967293 ? "bitcoin.rbfSignals" : "bitcoin.rbfDoesNotSignal"),
    J("bitcoin.netLeaving", { sats: t.netLeavingSats.toString(), btc: Ea(t.netLeavingSats) }),
    J("bitcoin.unsignedTxid", { txid: v0(n) }),
    J("bitcoin.outputKey", { key: q(t.outputKeyXOnly) })
  ), i.join(`
`);
}
function D6(e, t) {
  const n = Dh(e, "signingContext");
  Kh(n, ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"], "bitcoin signingContext"), n.kind !== zh && ue("unsupported Bitcoin signing_context kind"), (typeof n.network != "string" || !h0.includes(n.network)) && ue("bitcoin signing_context network is invalid");
  const r = za(n.unsignedTransaction, "unsignedTransaction");
  r.length > y0 * 2 && ue("unsignedTransaction exceeds the 137-byte V1 limit");
  const i = Dh(n.prevout, "signingContext.prevout");
  Kh(i, ["amountSats", "scriptPubKey"], "signingContext.prevout");
  const o = R6(i.amountSats, "prevout.amountSats", 1, Number(xo)), s = za(i.scriptPubKey, "prevout.scriptPubKey", 68);
  s.startsWith("5120") || ue("prevout.scriptPubKey must be a lowercase P2TR output key script"), n.digestAlgorithm !== Mh && ue("unsupported Bitcoin digest algorithm");
  const a = za(n.digest, "signingContext.digest", 64);
  return a !== t && ue("Bitcoin signing_context digest must match the sign request digest exactly"), {
    kind: zh,
    network: n.network,
    unsignedTransaction: r,
    prevout: { amountSats: o, scriptPubKey: s },
    digestAlgorithm: Mh,
    digest: a
  };
}
function x0(e, t, n) {
  const r = D6(e, t), i = m0(r.unsignedTransaction), o = Uint8Array.from(r.prevout.scriptPubKey.match(/../g), (m) => Number.parseInt(m, 16)), s = o.slice(2);
  let a;
  if (n !== void 0) {
    const m = za(n, "signing public key", 66);
    a = Uint8Array.from(m.match(/../g), (x) => Number.parseInt(x, 16)), a[0] !== 2 && a[0] !== 3 && ue("signing public key must be compressed secp256k1");
    const b = Am(m);
    Ji(s, b) || ue("prevout.scriptPubKey does not bind to the signing key's BIP86 output key");
  }
  if (a)
    for (const m of i.outputs)
      z6(a).some((b) => Ji(b, m.scriptPubKey)) && ue("transaction sends to a same-key legacy or SegWit-v0 address this workflow cannot spend");
  const c = i.outputs.flatMap((m, b) => Ji(m.scriptPubKey, o) ? [b] : []);
  c.length > 1 && ue("transaction may contain at most one same-key P2TR return output");
  const d = i.outputs.reduce((m, b) => m + b.amountSats, 0n), l = BigInt(r.prevout.amountSats) - d;
  l <= 0n && ue("transaction fee must be positive");
  const u = i.raw.length * 4 + 68, f = Math.ceil(u / 4);
  l > 10000n * BigInt(f) && ue("transaction fee rate exceeds the 10,000 sat/vB V1 safety ceiling");
  const p = q(U6(i, BigInt(r.prevout.amountSats), o));
  p !== r.digest && ue("Bitcoin signing_context digest does not match the independently computed BIP341 digest");
  const h = c.reduce((m, b) => m + i.outputs[b].amountSats, 0n), w = l > 100n * BigInt(f) || l * 100n > BigInt(r.prevout.amountSats) * 2n, y = BigInt(r.prevout.amountSats) - h;
  return {
    digest: p,
    display: M6(r, {
      transaction: i,
      outputKeyXOnly: s,
      feeSats: l,
      signedVsize: f,
      sameKeyOutputIndexes: c,
      highFeeWarning: w,
      netLeavingSats: y
    }),
    facts: {
      network: r.network,
      spendingAddress: _s(r.network, o),
      inputTxid: q(i.prevoutHashLe.slice().reverse()),
      inputVout: i.prevoutIndex,
      inputAmountSats: BigInt(r.prevout.amountSats),
      outputs: i.outputs.map((m, b) => ({
        address: _s(r.network, m.scriptPubKey),
        amountSats: m.amountSats,
        sameKey: c.includes(b)
      })),
      feeSats: l,
      feeRate: b0(l, f),
      signedVsize: f,
      netLeavingSats: y,
      highFeeWarning: w,
      sequence: i.sequence,
      signalsRbf: i.sequence === 4294967293,
      locktime: i.locktime,
      unsignedTxid: v0(i),
      ...n !== void 0 ? { internalKeyXOnly: n.slice(2).toLowerCase() } : {},
      outputKeyXOnly: q(s),
      unsignedTransaction: r.unsignedTransaction,
      prevoutScriptPubKey: r.prevout.scriptPubKey
    },
    transaction: i,
    outputKeyXOnly: s
  };
}
const jh = `avault-agent-operation:v1
`;
function Ui(e) {
  if (typeof e != "object" || e === null || Array.isArray(e)) throw new Error("signing context is malformed");
  return e;
}
function Vh(e) {
  return e.startsWith("0x") ? e.toLowerCase() : `0x${e.toLowerCase()}`;
}
function qd(e, t) {
  const n = Vh(e), r = Vh(t);
  if (n !== r)
    throw new Error("signing digest does not match verified context");
  return r.slice(2);
}
function Ma(e) {
  return typeof e == "bigint" ? e.toString() : typeof e == "string" || typeof e == "number" || typeof e == "boolean" ? String(e) : e == null ? "" : Qi(e);
}
function Qi(e) {
  if (typeof e == "bigint") return JSON.stringify(e.toString());
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(Qi).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${Qi(t[n])}`).join(",")}}`;
}
const K6 = wI([
  "function approve(address spender,uint256 amount)",
  // A common extension, not an EIP-20 method: the amount is added to the current allowance.
  "function increaseAllowance(address spender,uint256 addedValue)",
  "function transfer(address to,uint256 amount)",
  "function transferFrom(address from,address to,uint256 amount)",
  "function permit(address owner,address spender,uint256 value,uint256 deadline,uint8 v,bytes32 r,bytes32 s)",
  "function setApprovalForAll(address operator,bool approved)",
  "function safeTransferFrom(address from,address to,uint256 tokenId)",
  "function safeTransferFrom(address from,address to,uint256 tokenId,bytes data)"
]), F6 = {
  approve: "ERC-20/ERC-721 approve",
  increaseAllowance: "ERC-20 increaseAllowance (extension)",
  transfer: "ERC-20 transfer",
  transferFrom: "ERC-20/ERC-721 transferFrom",
  permit: "ERC-20 permit",
  setApprovalForAll: "ERC-721 setApprovalForAll",
  safeTransferFrom: "ERC-721 safeTransferFrom",
  safeTransferFromWithData: "ERC-721 safeTransferFrom"
}, j6 = new Map(
  K6.map((e) => {
    const t = e.name === "safeTransferFrom" && e.inputs.length === 4 ? "safeTransferFromWithData" : e.name;
    return [v5(e), { call: t, item: e }];
  })
);
function V6(e) {
  return `${e.name}(${e.inputs.map((t) => t.type).join(",")})`;
}
function q6(e) {
  if (e == null || e === "" || e === "0x") return "0x";
  if (typeof e != "string" || !/^0x[0-9a-fA-F]*$/.test(e) || e.length % 2 !== 0)
    throw new Error("EVM transaction calldata is malformed");
  return e.toLowerCase();
}
const W6 = /* @__PURE__ */ new Set([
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
]), G6 = /* @__PURE__ */ new Set(["domain", "types", "primaryType", "message"]);
function Wd(e, t, n) {
  const r = Object.keys(e).filter((i) => !t.has(i));
  if (r.length > 0)
    throw new Error(`${n} carries unsupported field: ${r.sort().join(", ")}`);
}
function k0(e) {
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
function Z6(e, t) {
  if (t.chainId === void 0 || t.chainId === null || t.chainId === "")
    throw new Error("EVM transaction chain id is required");
  if (String(t.chainId) !== String(e.chainId))
    throw new Error("EVM transaction chain id mismatch");
}
function Y6(e) {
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
function X6(e) {
  if (e.length < 10) return null;
  const t = j6.get(e.slice(0, 10));
  if (!t) return null;
  let n;
  try {
    if (n = I5(t.item.inputs, `0x${e.slice(10)}`), Af(t.item.inputs, n).toLowerCase() !== `0x${e.slice(10)}`) return null;
  } catch {
    return null;
  }
  return {
    call: t.call,
    signature: V6(t.item),
    arguments: t.item.inputs.map((r, i) => ({
      name: r.name ?? `arg${i}`,
      type: r.type,
      value: Ma(n[i])
    }))
  };
}
function J6(e, t, n) {
  const r = k0(e), i = q6(e.data), o = (c) => (t[c] === void 0 ? 0n : t[c]).toString(), s = e.to === void 0 || e.to === null || e.to === "" ? null : String(e.to), a = s === null ? null : X6(i);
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
function Q6(e) {
  const t = [J("evm.title", { chainId: e.chainId })];
  if (e.blindSigning && t.push(J("sign.blindNotice")), t.push(
    J("evm.type", { type: e.type }),
    e.to === null ? J("evm.contractCreation") : J("evm.to", { to: e.to }),
    J("evm.value", { value: e.value }),
    J("evm.nonce", { value: e.nonce }),
    J("evm.gas", { value: e.gas })
  ), e.gasPrice !== void 0 && t.push(J("evm.gasPrice", { value: e.gasPrice })), e.maxFeePerGas !== void 0 && t.push(J("evm.maxFeePerGas", { value: e.maxFeePerGas })), e.maxPriorityFeePerGas !== void 0 && t.push(J("evm.maxPriorityFeePerGas", { value: e.maxPriorityFeePerGas })), e.decoded) {
    t.push(J("evm.call", { call: `${F6[e.decoded.call]} ${e.decoded.signature}` }));
    for (const n of e.decoded.arguments) t.push(`  ${n.name} (${n.type}): ${n.value}`);
  }
  return t.push(
    e.selector === null ? J("evm.selectorNone") : J("evm.selector", { selector: e.selector }),
    e.calldata === "0x" ? J("evm.calldataNone") : J("evm.calldata", { bytes: e.calldataBytes, calldata: e.calldata })
  ), t.join(`
`);
}
function e3(e) {
  zt(e);
  const t = Ui(e), n = {
    "evm-transaction": ["kind", "chainId", "unsignedTransaction", "digestAlgorithm", "digest"],
    "eip-712-typed-data": ["kind", "typedData", "digestAlgorithm", "digest"],
    "avault-agent-operation": ["kind", "canonicalPreimage", "digestAlgorithm", "digest"],
    "bitcoin-taproot-keypath-v1": ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"]
  }, r = Object.hasOwn(n, e.kind) ? n[e.kind] : void 0;
  if (!r) throw new Error("unsupported signing context");
  if (Wd(t, new Set(r), "signing context"), typeof e.digest != "string" || !/^(?:0x)?[0-9a-fA-F]{64}$/.test(e.digest))
    throw new Error("signing context digest must be 32 bytes");
  switch (e.kind) {
    case "evm-transaction": {
      if (e.digestAlgorithm !== "keccak256") throw new Error("unsupported EVM digest algorithm");
      const i = Ui(e.unsignedTransaction);
      Wd(i, W6, "EVM transaction"), Z6(e, i), k0(i);
      const o = Y6(i), s = u6(o), a = qd(e.digest, hn(s)), c = J6(i, o, s);
      if (I6(s) !== c.type) throw new Error("EVM transaction type does not match its serialization");
      return {
        digest: a,
        challenge: $t(a),
        display: Q6(c),
        evm: c
      };
    }
    case "eip-712-typed-data": {
      if (e.digestAlgorithm !== "eip712") throw new Error("unsupported EIP-712 digest algorithm");
      const i = Ui(e.typedData);
      Wd(i, G6, "EIP-712 typed data");
      const o = Ui(i.domain);
      if (o.chainId === void 0 || o.verifyingContract === void 0)
        throw new Error("EIP-712 domain must include chainId and verifyingContract");
      const s = qd(e.digest, S6(i));
      return {
        digest: s,
        challenge: $t(s),
        display: [
          "EIP-712 typed data",
          `domain.chainId: ${Ma(o.chainId)}`,
          `domain.verifyingContract: ${Ma(o.verifyingContract)}`,
          `domain: ${Qi(o)}`,
          `types: ${Qi(Ui(i.types))}`,
          `primaryType: ${Ma(i.primaryType)}`,
          `message: ${Qi(Ui(i.message))}`
        ].join(`
`),
        typedData: i
      };
    }
    case "avault-agent-operation": {
      if (e.digestAlgorithm !== "avault-operation-hash-v1") throw new Error("unsupported avault digest algorithm");
      if (typeof e.canonicalPreimage != "string" || !e.canonicalPreimage.startsWith(jh) || e.canonicalPreimage.slice(jh.length).trim().length === 0)
        throw new Error("canonical preimage must start with avault-agent-operation:v1\\n followed by operation text; recreate the request");
      const i = qd(e.digest, nA(ne(new TextEncoder().encode(e.canonicalPreimage))));
      return {
        digest: i,
        challenge: $t(i),
        display: ["Avault agent operation", e.canonicalPreimage].join(`
`)
      };
    }
    case "bitcoin-taproot-keypath-v1": {
      const i = x0(e, e.digest);
      return {
        digest: i.digest,
        challenge: $t(i.digest),
        display: i.display
      };
    }
    default:
      throw new Error("unsupported signing context");
  }
}
function Da(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) return;
  const t = e.messageHex;
  if (typeof t == "string")
    try {
      Xw(t);
    } catch {
      throw new g("invalid_payload", "signing messageHex exceeds the 1 MiB decoded limit");
    }
}
function ld(e) {
  if (Da(e), zt(e), !e || typeof e != "object" || Array.isArray(e)) throw new g("invalid_payload", "Solana signing context must be an object");
  const t = e;
  if (t.kind !== "solana-transaction-v1" || Object.keys(t).some((n) => n !== "kind" && n !== "messageHex") || typeof t.messageHex != "string" || t.messageHex.length === 0 || t.messageHex.length % 2 !== 0 || !/^[0-9a-f]+$/.test(t.messageHex))
    throw new g("invalid_payload", "Solana context requires only kind and nonempty lowercase even messageHex; no digest alias");
  return { kind: "solana-transaction-v1", messageHex: t.messageHex };
}
function t3(e, t, n) {
  if (n.kind !== "keypair" || !n.publicKey) throw new Error("protected signing requires a keypair protected record");
  const r = Qn(n.curve);
  if (e === hs || t.kind === "solana-transaction-v1" || r === "ed25519") {
    if (e !== hs || t.kind !== "solana-transaction-v1" || r !== "ed25519")
      throw new g("invalid_payload", "Ed25519 signing requires an Ed25519 record, ed25519 scheme and Solana context together");
    ld(t);
  }
}
const Ns = 1048576, n3 = ["bitcoin-p2pkh-v1", "bitcoin-p2wpkh-v1"];
function pt(e, t, n, r) {
  if (typeof e != "string" || e.length === 0 || e.length > t * 2 || e.length % 2 || r !== void 0 && e.length !== r * 2) throw new g("invalid_payload", `${n} has an invalid hexadecimal size`);
  for (let i = 0; i < e.length; i++) {
    const o = e.charCodeAt(i);
    if (!(o >= 48 && o <= 57) && !(o >= 97 && o <= 102)) throw new g("invalid_payload", `${n} must be lowercase hexadecimal`);
  }
  return e;
}
const qh = 524288, r3 = 4718592, i3 = 2162688;
function Ue(e) {
  throw new g("invalid_payload", `Bitcoin resource limit: ${e}`);
}
function me(e, t) {
  if (!(!e || typeof e != "object"))
    return Object.getOwnPropertyDescriptor(e, t)?.value;
}
function Oc(e, t) {
  return !!e && typeof e == "object" && Object.hasOwn(e, t);
}
function o3(e) {
  return n3.includes(me(e, "kind")) || Oc(me(e, "prevout"), "parentTransaction");
}
function S0(e, t) {
  if (!e || typeof e != "object") return;
  const n = me(e, "prevout");
  Oc(n, "parentTransaction") && (pt(me(n, "parentTransaction"), Ns, "parentTransaction"), t.set(n, "parentTransaction"));
  const r = me(e, "unsignedTransaction");
  r !== void 0 && pt(r, 137, "unsignedTransaction");
  const i = me(e, "digest");
  i !== void 0 && pt(i, 32, "digest", 32);
  const o = me(n, "txid");
  o !== void 0 && pt(o, 32, "parent txid", 32);
  const s = me(n, "scriptPubKey");
  s !== void 0 && pt(s, 25, "prevout script");
}
function Bf(e, t, n, r = 2) {
  let i = 0, o = 0, s = 0, a = 0, c = 0;
  const d = /* @__PURE__ */ new Set();
  function l(p, h = !1) {
    i += p, h || (o += p), (i > n || o > qh) && Ue("canonical byte budget exceeded");
  }
  function u(p, h = !1) {
    p.length > (h ? Ns * 2 : qh) && Ue("string size exceeded"), l(2);
    for (let w = 0; w < p.length; w++) {
      const y = p.charCodeAt(w);
      let m;
      if (y === 34 || y === 92 || y === 8 || y === 9 || y === 10 || y === 12 || y === 13) m = 2;
      else if (y < 32) m = 6;
      else if (y < 128) m = 1;
      else if (y < 2048) m = 2;
      else if (y >= 55296 && y <= 56319) {
        const b = p.charCodeAt(++w);
        b >= 56320 && b <= 57343 || Ue("unpaired Unicode surrogate"), m = 4;
      } else
        y >= 56320 && y <= 57343 && Ue("unpaired Unicode surrogate"), m = 3;
      l(m, h);
    }
  }
  const f = [{ value: e, depth: 0 }];
  for (; f.length; ) {
    const p = f.pop();
    if ("exit" in p) {
      d.delete(p.exit);
      continue;
    }
    (++s > 4096 || p.depth > 16) && Ue("node/depth budget exceeded");
    const h = p.value;
    if (h === null) {
      l(4);
      continue;
    }
    if (typeof h == "boolean") {
      l(h ? 4 : 5);
      continue;
    }
    if (typeof h == "number") {
      Number.isSafeInteger(h) || Ue("numbers must be safe integers"), l(String(h).length);
      continue;
    }
    if (typeof h == "string") {
      p.proof && (++a > r || (c += h.length) > 4194304) && Ue("proof-copy budget exceeded"), u(h, p.proof);
      continue;
    }
    (!h || typeof h != "object") && Ue("only JSON values are permitted"), d.has(h) && Ue("cyclic structure");
    const w = Array.isArray(h);
    !w && Object.getPrototypeOf(h) !== Object.prototype && Object.getPrototypeOf(h) !== null && Ue("only plain JSON objects are permitted"), w && h.length > 2048 && Ue("array size/shape exceeded"), d.add(h), f.push({ exit: h });
    const y = Reflect.ownKeys(h);
    if (w) {
      y.length !== h.length + 1 && Ue("array size/shape exceeded"), l(2 + Math.max(0, h.length - 1));
      for (let m = h.length - 1; m >= 0; m--) {
        const b = Object.getOwnPropertyDescriptor(h, String(m));
        (!b || !("value" in b) || !b.enumerable) && Ue("array accessors/holes are not JSON"), f.push({ value: b.value, depth: p.depth + 1 });
      }
    } else {
      y.length > 128 && Ue("object field budget exceeded");
      const m = [];
      for (const b of y) {
        typeof b != "string" && Ue("symbol fields are not JSON");
        const x = Object.getOwnPropertyDescriptor(h, b);
        (!("value" in x) || !x.enumerable) && Ue("accessor/nonenumerable fields are not JSON"), m.push([b, x.value]);
      }
      l(2 + Math.max(0, m.length - 1));
      for (const [b, x] of m) {
        u(b), l(1), b === "parentTransaction" && t.get(h) !== b && Ue("additional embedded proof copy");
        const S = t.get(h) === b;
        S && typeof x != "string" && Ue("proof must be a string"), f.push({ value: x, depth: p.depth + 1, proof: S });
      }
    }
  }
}
function A0(e) {
  const t = /* @__PURE__ */ new Map();
  S0(e, t), Bf(e, t, me(e, "kind") === "bitcoin-p2wpkh-v1" ? 4096 : i3);
}
function s3(e) {
  const t = me(me(e, "context"), "release"), n = me(e, "delivery"), r = me(me(n, "operation_context"), "release"), i = [me(e, "signingContext"), me(e, "signing_context"), me(t, "signingContext"), me(n, "signing_context"), me(r, "signingContext")];
  if (!i.some(o3)) return;
  Oc(e, "signingContext") && Oc(e, "signing_context") && Ue("multiple direct context aliases");
  const o = /* @__PURE__ */ new Map();
  for (const a of i) S0(a, o);
  const s = me(me(e, "material"), "envelope");
  if (s && typeof s == "object") {
    const a = Reflect.ownKeys(s);
    a.length > 128 && Ue("material envelope field budget exceeded");
    for (const c of a) {
      const d = Object.getOwnPropertyDescriptor(s, c)?.value;
      typeof d == "string" && d.length > 262144 && Ue("material envelope string exceeded");
    }
  }
  Bf(e, o, r3);
  for (const a of i) a !== void 0 && A0(a);
}
const a3 = ["review.kind.bitcoinLegacyTransfer", "review.kind.bitcoinNativeTransfer"], c3 = 2621440;
function E0(e) {
  const t = me(e, "review");
  if (!a3.includes(me(t, "kind"))) return;
  const n = me(t, "details"), r = /* @__PURE__ */ new Map();
  if (Array.isArray(n) && n.length <= 16)
    for (let i = 0; i < n.length; i++) {
      const o = me(me(n, String(i)), "fields");
      if (!(!Array.isArray(o) || o.length > 512))
        for (let s = 0; s < o.length; s++) {
          const a = me(o, String(s));
          me(a, "label") === "review.field.parentTransaction" && (pt(me(a, "value"), Ns, "parentTransaction"), r.set(a, "value"));
        }
    }
  Bf(e, r, c3, 1);
}
function Dr(e) {
  if (!e || typeof e != "object") return !1;
  const t = e.kind;
  return t === "bitcoin-p2pkh-v1" || t === "bitcoin-p2wpkh-v1";
}
function we(e) {
  throw new g("invalid_payload", e);
}
function Wh(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && we(`${t} must be an object`), e;
}
function Gh(e, t, n) {
  (Object.keys(e).length !== t.length || t.some((r) => !Object.hasOwn(e, r))) && we(`${n} has unsupported or missing fields`);
}
function Zh(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < t || e > n) && we(`${r} is outside its integer range`), e;
}
function Ki(e) {
  return ne(ne(e));
}
function Kl(e) {
  return q(Ki(e).reverse());
}
function Rf(e) {
  pt(e, 33, "selected public key", 33), /^(02|03)/.test(e) || we("selected public key must be compressed secp256k1");
  const t = Ke(e);
  try {
    he.Point.fromBytes(t).assertValidity();
  } catch {
    we("selected public key is not a secp256k1 point");
  }
  return t;
}
function _a(e) {
  const t = Dl(Rf(e));
  return {
    p2pkh: _e(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    p2wpkh: _e(new Uint8Array([0, 20]), t),
    p2tr: _e(new Uint8Array([81, 32]), Am(e))
  };
}
function d3(e) {
  const t = pt(e, Ns, "parentTransaction"), n = Ke(t);
  let r = 0;
  function i(f) {
    (!Number.isSafeInteger(f) || f < 0 || f > n.length - r) && we("funding transaction is truncated");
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
    return (h === 253 && w < 253n || h === 254 && w < 65536n || h === 255 && w < 4294967296n) && we(`funding ${p} has a nonminimal CompactSize`), (w > BigInt(Number.MAX_SAFE_INTEGER) || w > BigInt(f)) && we(`funding ${p} exceeds its bound`), Number(w);
  }
  i(4);
  const a = s(128, "input count");
  a === 0 && we("funding transaction must have 1..128 inputs, without witness serialization");
  for (let f = 0; f < a; f++)
    i(36), i(s(1e4, "input script length")), i(4);
  const c = s(128, "output count");
  c === 0 && we("funding transaction must have 1..128 outputs");
  const d = [];
  let l = 0n;
  for (let f = 0; f < c; f++) {
    const p = o(8);
    l += p, (p > xo || l > xo) && we("funding output amount/total exceeds the Bitcoin money range");
    const h = i(s(1e4, "output script length"));
    d.push({ amountSats: p, scriptPubKey: h });
  }
  i(4), r !== n.length && we("funding transaction has trailing bytes or witnesses");
  const u = Ki(n);
  return { raw: n, outputs: d, hash: u, txid: q(u.slice().reverse()) };
}
function l3(e, t) {
  A0(e);
  const n = Wh(e, "Bitcoin signingContext"), r = Wh(n.prevout, "Bitcoin prevout");
  Object.hasOwn(r, "parentTransaction") && pt(r.parentTransaction, Ns, "parentTransaction"), Gh(n, ["kind", "addressType", "network", "unsignedTransaction", "prevout", "sighashType", "digestAlgorithm", "digest"], "Bitcoin signingContext");
  const i = n.kind === "bitcoin-p2pkh-v1";
  return (!i && n.kind !== "bitcoin-p2wpkh-v1" || n.addressType !== (i ? "p2pkh" : "p2wpkh") || n.digestAlgorithm !== (i ? "bitcoin-legacy-sighash-all" : "bitcoin-bip143-sighash-all") || n.sighashType !== 1) && we("Bitcoin context kind/type/algorithm/SIGHASH_ALL mismatch"), h0.includes(n.network) || we("Bitcoin network is invalid"), pt(n.unsignedTransaction, 137, "unsignedTransaction"), pt(n.digest, 32, "digest", 32), n.digest !== t && we("Bitcoin context digest differs from request digest"), Gh(r, i ? ["parentTransaction", "txid", "vout", "amountSats", "scriptPubKey"] : ["amountSats", "scriptPubKey"], "Bitcoin prevout"), Zh(r.amountSats, 1, Number(xo), "prevout amount"), pt(r.scriptPubKey, i ? 25 : 22, "prevout script", i ? 25 : 22), i && (pt(r.txid, 32, "parent txid", 32), Zh(r.vout, 0, 4294967295, "prevout vout")), n;
}
function u3(e) {
  return _e(...e.outputs.map((t) => _e(Pc(t.amountSats), new Uint8Array([t.scriptPubKey.length]), t.scriptPubKey)));
}
function f3(e, t, n, r) {
  t !== "p2pkh" && t !== "p2wpkh" && we("unsupported ECDSA Bitcoin type");
  const i = _e(e.prevoutHashLe, lt(e.prevoutIndex)), o = _e(new Uint8Array([r.length]), r), s = u3(e), a = t === "p2pkh" ? _e(lt(2), new Uint8Array([1]), i, o, lt(e.sequence), new Uint8Array([e.outputs.length]), s, lt(e.locktime), lt(1)) : _e(lt(2), Ki(i), Ki(lt(e.sequence)), i, o, Pc(n), lt(e.sequence), Ki(s), lt(e.locktime), lt(1));
  return q(Ki(a));
}
function p3(e, t) {
  return e === "p2pkh" ? { min: t + 44, max: t + 107 } : { min: Math.ceil((4 * t + 47) / 4), max: Math.ceil((4 * t + 110) / 4) };
}
function _0(e, t, n) {
  const r = 100n * e / BigInt(n), i = (100n * e + BigInt(t) - 1n) / BigInt(t), o = (s) => `${s / 100n}.${(s % 100n).toString().padStart(2, "0")}`;
  return { lo100: r, hi100: i, lower: o(r), upper: o(i) };
}
function I0(e, t, n) {
  return e <= 0n && we("transaction fee must be positive"), e > 10000n * BigInt(n) && we("transaction fee exceeds the conservative 10,000 sat/vB ceiling"), e > 100n * BigInt(n) || 100n * e > 2n * t;
}
function T0(e, t, n, r) {
  const i = l3(e, t), o = m0(i.unsignedTransaction), s = _a(n), a = s[i.addressType];
  let c;
  if (i.kind === "bitcoin-p2pkh-v1") {
    const b = i.prevout;
    c = d3(b.parentTransaction), (!Ji(o.prevoutHashLe, c.hash) || b.txid !== c.txid || b.vout !== o.prevoutIndex || b.vout >= c.outputs.length) && we("Legacy parent txid/outpoint/vout mismatch");
    const x = c.outputs[b.vout];
    (x.amountSats <= 0n || x.amountSats !== BigInt(b.amountSats) || q(x.scriptPubKey) !== b.scriptPubKey) && we("Legacy selected parent amount/script mismatch");
  }
  i.prevout.scriptPubKey !== q(a) && we("prevout script does not match the selected key/type");
  const d = f3(o, i.addressType, BigInt(i.prevout.amountSats), s.p2pkh);
  d !== i.digest && we("Bitcoin digest differs from independently computed SIGHASH_ALL");
  const l = r ?? { p2pkh: n, p2wpkh: n, p2tr: n };
  l[i.addressType] !== n && we("selected BTC purpose point differs from selected key");
  const u = r ? [_a(l.p2pkh).p2pkh, _a(l.p2wpkh).p2wpkh, _a(l.p2tr).p2tr] : Object.values(s), f = o.outputs.flatMap((b, x) => u.some((S) => Ji(S, b.scriptPubKey)) ? [x] : []);
  f.length > 1 && we("transaction must not have more than one same-key/account return OUTPUT");
  const p = BigInt(i.prevout.amountSats), h = p - o.outputs.reduce((b, x) => b + x.amountSats, 0n), w = p3(i.addressType, o.raw.length), y = I0(h, p, w.min), m = f.length ? o.outputs[f[0]].amountSats : 0n;
  return {
    context: i,
    transaction: o,
    digest: d,
    publicKey: n,
    facts: {
      network: i.network,
      addressType: i.addressType,
      spendingAddress: _s(i.network, a),
      inputTxid: q(o.prevoutHashLe.slice().reverse()),
      inputVout: o.prevoutIndex,
      inputAmountSats: p,
      prevoutScriptPubKey: i.prevout.scriptPubKey,
      scriptCode: q(s.p2pkh),
      serializedScriptCode: `19${q(s.p2pkh)}`,
      outputs: o.outputs.map((b, x) => ({ index: x, address: _s(i.network, b.scriptPubKey), kind: b.kind, amountSats: b.amountSats, scriptPubKey: q(b.scriptPubKey), returned: f.includes(x) })),
      feeSats: h,
      vsize: w,
      rate: _0(h, w.min, w.max),
      highFeeWarning: y,
      returnedSats: m,
      netLeavingSats: p - m,
      sequence: o.sequence,
      signalsRbf: o.sequence === 4294967293,
      locktime: o.locktime,
      unsignedTransaction: i.unsignedTransaction,
      unsignedTemplateHash: Kl(o.raw),
      ...c ? { parent: { transaction: i.kind === "bitcoin-p2pkh-v1" ? i.prevout.parentTransaction : "", txid: c.txid, byteLength: c.raw.length } } : {}
    }
  };
}
function h3(e, t, n) {
  const r = pt(e, 71, "DER signature");
  r.length < 16 && we("DER signature must be 8..71 bytes"), pt(t, 32, "digest", 32);
  const i = Rf(n), o = Ke(r);
  try {
    const s = he.Signature.fromBytes(o, "der");
    (s.r <= 0n || s.s <= 0n || s.hasHighS() || !Ji(s.toBytes("der"), o) || !he.verify(o, Ke(t), i, { prehash: !1, lowS: !0, format: "der" })) && we("invalid strict low-S DER signature for selected point/digest");
  } catch {
    we("invalid strict low-S DER signature for selected point/digest");
  }
  return o;
}
function y3(e, t, n, r, i) {
  const o = T0(e, t, n, i), s = h3(r, o.digest, n), a = o.transaction, c = Rf(n), d = _e(s, new Uint8Array([1]));
  let l, u;
  if (o.context.addressType === "p2pkh") {
    const h = _e(new Uint8Array([d.length]), d, new Uint8Array([33]), c);
    l = _e(a.raw.subarray(0, 41), new Uint8Array([h.length]), h, a.raw.subarray(42)), u = 4 * l.length, l.length !== a.raw.length + s.length + 36 && we("Legacy signed size closure failed");
  } else {
    const h = _e(new Uint8Array([2, d.length]), d, new Uint8Array([33]), c);
    l = _e(a.raw.subarray(0, 4), new Uint8Array([0, 1]), a.raw.subarray(4, a.raw.length - 4), h, a.raw.subarray(a.raw.length - 4)), u = 3 * a.raw.length + l.length, u !== 4 * a.raw.length + s.length + 39 && we("Native signed weight closure failed");
  }
  const f = Math.ceil(u / 4);
  (f < o.facts.vsize.min || f > o.facts.vsize.max) && we("signed vsize is outside its conservative range");
  const p = I0(o.facts.feeSats, o.facts.inputAmountSats, f);
  return {
    signature: q(s),
    signedTransaction: q(l),
    weight: u,
    vsize: f,
    txid: Kl(o.context.addressType === "p2wpkh" ? a.raw : l),
    wtxid: Kl(l),
    feeSats: o.facts.feeSats,
    rate: _0(o.facts.feeSats, f, f),
    highFeeWarning: p || o.facts.highFeeWarning
  };
}
const Ka = Object.freeze({
  // The source now includes authenticated fresh-UV/key proof and one-sign local
  // closure for BOTH new kinds. Release/pin registry enablement remains separate.
  ordinaryInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  hdInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  ecdsaReturnTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"])
});
function w3(e = Ka) {
  return ["p2pkh", "p2wpkh", "p2tr"].every((t) => e.ordinaryInputTypes.includes(t));
}
const P0 = "11111111111111111111111111111111", O0 = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", g3 = "SysvarRecentB1ockHashes11111111111111111111", m3 = 2, b3 = 4, v3 = 3, x3 = 12;
function qn(e) {
  return { decoded: null, undecodedReason: e };
}
function B0(e, t) {
  let n = 0n;
  for (let r = 7; r >= 0; r -= 1) n = n << 8n | BigInt(e[t + r]);
  return n.toString();
}
function Cf(e) {
  const t = [];
  for (const n of e) {
    if (n.source !== "static") return null;
    t.push(n.address);
  }
  return t;
}
function k3(e, t) {
  const n = t.length >= 4 ? (t[0] | t[1] << 8 | t[2] << 16 | t[3] << 24) >>> 0 : -1;
  return n === m3 && t.length === 12 ? S3(e, t) : n === b3 && t.length === 4 ? A3(e) : qn("unsupported_instruction");
}
function S3(e, t) {
  if (e.length !== 2) return qn("unsupported_instruction");
  const n = Cf(e);
  if (!n) return qn("unresolved_account");
  const [r, i] = n;
  return { decoded: { kind: "system-transfer", source: r, destination: i, lamports: B0(t, 4) }, undecodedReason: null };
}
function A3(e) {
  if (e.length !== 3) return qn("unsupported_instruction");
  const t = Cf(e);
  if (!t) return qn("unresolved_account");
  const [n, r, i] = t;
  return r !== g3 ? qn("unsupported_instruction") : { decoded: { kind: "system-advance-nonce", nonceAccount: n, recentBlockhashesSysvar: r, nonceAuthority: i }, undecodedReason: null };
}
function E3(e, t) {
  const n = t.length === 9 && t[0] === v3 && e.length === 3, r = t.length === 10 && t[0] === x3 && e.length === 4;
  if (!n && !r) return qn("unsupported_instruction");
  const i = Cf(e);
  if (!i) return qn("unresolved_account");
  const o = B0(t, 1);
  if (n) {
    const [l, u, f] = i;
    return { decoded: { kind: "spl-transfer", sourceTokenAccount: l, destinationTokenAccount: u, authority: f, amount: o }, undecodedReason: null };
  }
  const [s, a, c, d] = i;
  return {
    decoded: { kind: "spl-transfer-checked", sourceTokenAccount: s, mint: a, destinationTokenAccount: c, authority: d, amount: o, decimals: t[9] },
    undecodedReason: null
  };
}
function _3(e, t, n) {
  return e === P0 ? k3(t, n) : e === O0 ? E3(t, n) : qn("unsupported_program");
}
const I3 = 32, Gd = 512, Mo = 256, Yh = 8, R0 = 3, C0 = /* @__PURE__ */ new Map([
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
]), $0 = /* @__PURE__ */ new Set(["1", "10", "8453", "42161", "11155111", "11155420", "84532", "421614"]);
function U0(e) {
  return C0.has(e) ? [] : ["review.note.unknownChain"];
}
function H0(e) {
  const t = C0.get(e);
  return t === void 0 ? e : `${e} · ${t}`;
}
function Bc(e) {
  return typeof e == "object" && e !== null && !Array.isArray(e);
}
function L0(e) {
  if (typeof e == "bigint") return e;
  if (typeof e != "string" && typeof e != "number" && typeof e != "boolean" && !Array.isArray(e)) return null;
  try {
    return BigInt(e);
  } catch {
    return null;
  }
}
function $r(e, t) {
  if (/^u?int\d*$/.test(e)) {
    const n = L0(t);
    return n === null ? JSON.stringify(t) ?? String(t) : n.toString();
  }
  return typeof t == "string" ? t : JSON.stringify(t) ?? String(t);
}
class Xh extends Error {
}
function Rc(e, t, n, r, i, o) {
  if (i > I3) {
    o.omitted += 1;
    return;
  }
  const s = e[t];
  if (s !== void 0) {
    if (!Object.hasOwn(e, t) || !Array.isArray(s) || n === null || n === void 0) throw new Xh(r);
    const a = Object(n), c = new Set(s.map((d) => d.name));
    for (const d of s) Rc(e, d.type, a[d.name], r ? `${r}.${d.name}` : d.name, i + 1, o);
    if (typeof n == "object")
      for (const d of Object.keys(n)) c.has(d) || o.uncovered.push(r ? `${r}.${d}` : d);
    return;
  }
  if (t !== "bytes" && t !== "string" && t.endsWith("]")) {
    if (!Array.isArray(n)) throw new Xh(r);
    const a = t.slice(0, t.lastIndexOf("["));
    n.length === 0 && o.covered.push({ path: r, type: t, value: "[]" }), n.forEach((c, d) => Rc(e, a, c, `${r}[${d}]`, i + 1, o));
    return;
  }
  o.covered.push({ path: r, type: t, value: $r(t, n) });
}
function T3(e, t) {
  const n = /* @__PURE__ */ new Set(), r = (i) => {
    const o = /^\w*/.exec(i)[0];
    if (!(n.has(o) || !e[o])) {
      n.add(o);
      for (const s of e[o]) r(s.type);
    }
  };
  return r(t), n;
}
const N0 = [["token", "address"], ["amount", "uint160"], ["expiration", "uint48"], ["nonce", "uint48"]], z0 = [["token", "address"], ["amount", "uint256"]], P3 = { primaryType: "Permit", types: { Permit: [["owner", "address"], ["spender", "address"], ["value", "uint256"], ["nonce", "uint256"], ["deadline", "uint256"]] } }, O3 = { primaryType: "PermitSingle", types: { PermitSingle: [["details", "PermitDetails"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: N0 } }, B3 = { primaryType: "PermitBatch", types: { PermitBatch: [["details", "PermitDetails[]"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: N0 } }, R3 = {
  primaryType: "PermitTransferFrom",
  types: { PermitTransferFrom: [["permitted", "TokenPermissions"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: z0 }
}, C3 = {
  primaryType: "PermitBatchTransferFrom",
  types: { PermitBatchTransferFrom: [["permitted", "TokenPermissions[]"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: z0 }
};
function Do(e, t, n) {
  if (t !== n.primaryType) return !1;
  const r = T3(e, t), i = Object.keys(n.types);
  return r.size !== i.length || !i.every((o) => r.has(o)) ? !1 : i.every((o) => {
    const s = e[o], a = n.types[o];
    return Array.isArray(s) && s.length === a.length && s.every((c, d) => c.name === a[d][0] && c.type === a[d][1]);
  });
}
const Jh = (1n << 256n) - 1n, $3 = (1n << 160n) - 1n;
function Zd(e, t, n, r, i) {
  const o = L0(t), s = o === n;
  return {
    field: {
      label: e,
      ...i === void 0 ? {} : { index: i },
      value: o === null ? $r("string", t) : o.toString(),
      ...s ? { shownAs: r, notes: ["review.note.exactInDetails"] } : { notes: ["review.note.rawTokenUnits"] }
    },
    isMax: s
  };
}
function Wr(e) {
  return typeof e == "string" ? e : $r("string", e);
}
function Yd(e, t, n) {
  return { label: e, value: $r("uint256", t), time: "unix-seconds", notes: [n] };
}
function Qh(e) {
  const t = e.filter((o) => o.isMax), n = e.filter((o) => !o.isMax), r = n.slice(0, Math.max(0, R0 - t.length)), i = n.length - r.length;
  return {
    rows: [
      ...[...t, ...r].flatMap((o) => o.rows()),
      ...i > 0 ? [{ label: "review.field.moreTokens", value: "", notes: [{ key: "review.note.moreEntriesInDetails", count: i }] }] : []
    ],
    maxima: t.length
  };
}
function ey(e, t, n, r) {
  return t.maxima <= R0 ? [e, ...t.rows, r] : [
    e,
    { label: "review.field.maxEntries", value: String(t.maxima), notes: [{ key: "review.note.ofEntries", count: n }] },
    r,
    ...t.rows
  ];
}
function U3(e, t, n) {
  const r = ["review.warning.tokenAuthorization"];
  if (Do(e, t, P3)) {
    const s = Zd("review.field.permitAmount", n.value, Jh, "review.value.unlimited");
    return {
      kind: "review.kind.erc2612Permit",
      warnings: s.isMax ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: [
        { label: "review.field.spender", value: Wr(n.spender), elide: !0 },
        s.field,
        Yd("review.field.permitDeadline", n.deadline, "review.note.permitDeadline")
      ],
      identity: [
        { label: "review.field.permitOwner", value: Wr(n.owner), elide: !0 },
        { label: "review.field.permitNonce", value: $r("uint256", n.nonce) }
      ]
    };
  }
  const i = Do(e, t, O3);
  if (i || Do(e, t, B3)) {
    const s = i ? [n.details] : Array.isArray(n.details) ? n.details : [], a = Qh(s.map((c, d) => {
      const l = Bc(c) ? c : {}, u = Zd("review.field.permitTokenAmount", l.amount, $3, "review.value.unlimited", d + 1);
      return {
        isMax: u.isMax,
        rows: () => [
          u.field,
          { label: "review.field.permitToken", index: d + 1, value: Wr(l.token), elide: !0 },
          { label: "review.field.permitExpiration", index: d + 1, value: $r("uint48", l.expiration), notes: ["review.note.permit2Expiration"] }
        ]
      };
    }));
    return {
      kind: "review.kind.permit2Allowance",
      warnings: a.maxima > 0 ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: ey(
        { label: "review.field.spender", value: Wr(n.spender), elide: !0 },
        a,
        s.length,
        Yd("review.field.signatureDeadline", n.sigDeadline, "review.note.signatureDeadline")
      ),
      identity: []
    };
  }
  const o = Do(e, t, R3);
  if (o || Do(e, t, C3)) {
    const s = o ? [n.permitted] : Array.isArray(n.permitted) ? n.permitted : [], a = Qh(s.map((c, d) => {
      const l = Bc(c) ? c : {}, u = Zd("review.field.permitTokenAmount", l.amount, Jh, "review.value.maximumOneTime", d + 1);
      return {
        isMax: u.isMax,
        rows: () => [u.field, { label: "review.field.permitToken", index: d + 1, value: Wr(l.token), elide: !0 }]
      };
    }));
    return {
      kind: "review.kind.permit2Transfer",
      warnings: a.maxima > 0 ? ["review.warning.oneTimeTransfer", "review.warning.maximumOneTimeTransfer"] : ["review.warning.oneTimeTransfer"],
      summary: ey(
        // The Permit2 contract signs msg.sender as the spender; this is the value in the message.
        { label: "review.field.spender", value: Wr(n.spender), elide: !0 },
        a,
        s.length,
        Yd("review.field.permitDeadline", n.deadline, "review.note.signatureDeadline")
      ),
      identity: [{ label: "review.field.permitNonce", value: $r("uint256", n.nonce) }]
    };
  }
  return null;
}
function M0(e) {
  return e.length <= Gd ? { name: e } : { name: `${e.slice(0, Gd / 2)} … ${e.slice(-Gd / 4)}`, notes: ["review.note.pathShortened"] };
}
function Xd(e) {
  const { name: t, notes: n } = M0(`${e.path} (${e.type})`);
  return { label: "review.field.typedField", name: t, value: e.value, ...n ? { notes: n } : {} };
}
function H3(e, t) {
  const n = e, r = Bc(n.domain) ? n.domain : {}, i = n.types, o = {
    EIP712Domain: d0({ domain: r }),
    ...i
  }, s = Rr(t.publicKey).eth;
  if (!s) throw new Error("EIP-712 review requires a secp256k1 signing key");
  const a = { covered: [], uncovered: [], omitted: 0 };
  Rc(o, "EIP712Domain", r, "domain", 0, a);
  const c = a.covered, d = a.uncovered, l = new Set(o.EIP712Domain.map((H) => H.name)), u = (H, U) => {
    if (!Object.hasOwn(r, H)) return [];
    const R = l.has(H), N = o.EIP712Domain.find((T) => T.name === H), K = R && N ? $r(N.type, r[H]) : Wr(r[H]);
    return [{
      label: U,
      value: H === "chainId" ? H0(K) : K,
      notes: [...H === "chainId" ? U0(K) : [], ...R ? [] : ["review.note.notInTypedHash"]]
    }];
  }, f = n.primaryType !== "EIP712Domain", p = Bc(n.message) ? n.message : {}, h = { covered: [], uncovered: d, omitted: 0 };
  f ? Rc(o, n.primaryType, n.message, "", 0, h) : n.message !== void 0 && d.push("message");
  const w = h.covered, y = a.omitted + h.omitted;
  let m = null;
  try {
    m = f ? U3(o, n.primaryType, p) : null;
  } catch {
    m = null;
  }
  const b = w.slice(0, Yh).map((H) => H.type === "address" ? { ...Xd(H), elide: !0 } : Xd(H)), x = Math.max(0, w.length - Yh) + y;
  x > 0 && b.push({ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInstructionsInDetails", count: x }] });
  const S = (H, U = 0) => {
    const R = Math.max(0, H.length - Mo) + U;
    return [
      ...H.slice(0, Mo).map(Xd),
      ...R > 0 ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: R }] }] : []
    ];
  }, E = JSON.stringify(n, null, 2), $ = [
    { title: "review.group.typedDomain", fields: S(c, a.omitted) },
    ...f ? [{ title: "review.group.typedMessage", fields: S(w, h.omitted) }] : [],
    ...d.length > 0 ? [{
      title: "review.group.notInTypedHash",
      fields: [
        ...d.slice(0, Mo).map((H) => {
          const U = M0(H);
          return { label: "review.field.typedField", name: U.name, value: "", notes: ["review.note.notInTypedHash", ...U.notes ?? []] };
        }),
        ...d.length > Mo ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: d.length - Mo }] }] : []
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
        { label: "review.field.typedData", value: E, notes: [{ key: "review.note.bytes", count: new TextEncoder().encode(E).length }], raw: !0 }
      ]
    }
  ];
  return {
    kind: m?.kind ?? "review.kind.eip712",
    signer: { label: "review.field.signingAddress", value: s, elide: !0 },
    // What the signature grants first, then where it applies, then who; the signer last.
    summary: [
      ...m ? m.summary : b,
      ...d.length > 0 ? [{ label: "review.field.notInTypedHash", value: "", notes: [{ key: "review.note.fieldsOutsideHash", count: d.length }] }] : [],
      ...u("chainId", "review.field.chainId"),
      ...u("name", "review.field.domainName"),
      ...u("verifyingContract", "review.field.verifyingContract").map((H) => ({ ...H, elide: !0 })),
      { label: "review.field.primaryType", value: n.primaryType, ...f ? {} : { notes: ["review.note.messageNotHashed"] } },
      ...m ? m.identity : []
    ],
    // Every hashed value is shown; nothing is blind.
    undecoded: !1,
    ...m ? { warnings: m.warnings } : {},
    details: $
  };
}
const ty = 3, ny = 3, L3 = 3;
function D0(e) {
  return e === P0 ? ["review.note.systemProgram"] : e === O0 ? ["review.note.tokenProgram"] : [];
}
function zs(e) {
  return e.length / 2;
}
function K0(e) {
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
function N3(e) {
  return e.kind === "spl-transfer-checked" ? "TransferChecked" : "Transfer";
}
function ry(e) {
  return {
    label: "review.field.undecodedInstruction",
    value: e.programId,
    notes: [{ key: "review.note.dataBytes", count: zs(e.dataHex) }, "review.note.notDecoded"]
  };
}
function z3(e, t) {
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
function iy(e) {
  return e === 0 ? [] : [{ label: "review.field.durableNonce", value: "", ...e > 1 ? { notes: [{ key: "review.note.nonceAdvances", count: e }] } : {} }];
}
function M3(e) {
  const t = K0(e).map((r) => r.label === "review.field.amount" ? r : { ...r, elide: !0 }), n = ["review.field.amount", "review.field.to", "review.field.toTokenAccount", "review.field.mint", "review.field.from", "review.field.fromTokenAccount"];
  return [...t].sort((r, i) => n.indexOf(r.label) - n.indexOf(i.label));
}
const Cc = (e) => e.kind !== "system-advance-nonce";
function D3(e) {
  if (e.instructions.length === 1) {
    const [s] = e.instructions;
    return s.decoded ? Cc(s.decoded) ? M3(s.decoded) : iy(1) : [{ ...ry(s), elide: !0 }];
  }
  let t = 0, n = 0, r = 0;
  const i = e.instructions.flatMap((s) => {
    const a = s.decoded;
    return a && Cc(a) ? (t += 1, t <= ty ? z3(a, t) : []) : a ? (n += 1, []) : (r += 1, r <= ny ? [{ ...ry(s), elide: !0 }] : []);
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
    ...o("review.field.moreTransfers", "review.note.moreInDetails", t, ty),
    ...o("review.field.moreUndecoded", "review.note.moreInstructionsInDetails", r, ny),
    ...iy(n)
  ];
}
function K3(e) {
  return Cc(e) ? [
    { label: "review.field.instruction", value: N3(e) },
    ...K0(e),
    ...e.kind === "system-transfer" ? [] : [{ label: "review.field.authority", value: e.authority }]
  ] : [
    { label: "review.field.instruction", value: "AdvanceNonceAccount" },
    { label: "review.field.nonceAccount", value: e.nonceAccount },
    { label: "review.field.recentBlockhashesSysvar", value: e.recentBlockhashesSysvar },
    { label: "review.field.nonceAuthority", value: e.nonceAuthority }
  ];
}
function F3(e) {
  return e.map((t) => t.index).join(", ");
}
function j3(e) {
  const t = e.decoded, n = {
    label: "review.field.data",
    value: e.dataHex,
    notes: [{ key: "review.note.bytes", count: zs(e.dataHex) }, ...t ? [] : ["review.note.notDecoded"]]
  };
  return {
    title: "review.group.instruction",
    index: e.index + 1,
    fields: [
      { label: "review.field.program", value: e.programId, notes: D0(e.programId) },
      ...t ? K3(t) : [],
      { label: "review.field.accountIndexes", value: F3(e.accounts) },
      n
    ]
  };
}
function V3(e) {
  const t = e.instructions.length === 1 ? e.instructions[0].decoded : null;
  return {
    kind: !t || !Cc(t) ? "review.kind.solanaTransaction" : t.kind === "system-transfer" ? "review.kind.solanaSystemTransfer" : "review.kind.solanaTokenTransfer",
    signer: { label: "review.field.signingKey", value: e.expectedSigner.address, elide: !0 },
    summary: D3(e),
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
            ...D0(n.address)
          ]
        }))
      },
      ...e.instructions.map(j3),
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
function Fl(e) {
  return $0.has(e.chainId) ? { label: "review.field.value", value: e.value, native: "eth" } : { label: "review.field.value", value: e.value, notes: ["review.note.wei"] };
}
function F0(e) {
  return e.to === null ? { label: "review.field.contract", value: "", notes: ["review.note.contractCreation"] } : { label: "review.field.contract", value: e.to };
}
function j0(e) {
  return (e.decoded?.arguments ?? []).map((t, n) => ({
    label: "review.field.argument",
    index: n + 1,
    name: `${t.name} (${t.type})`,
    value: t.value
  }));
}
function q3(e) {
  if (e.decoded) {
    const n = { label: "review.field.call", value: e.decoded.signature }, r = j0(e).map((i) => i.name?.endsWith(" (address)") ? { ...i, elide: !0 } : i);
    return r.length <= L3 ? [n, ...r] : [{ ...n, notes: [{ key: "review.note.argumentsInDetails", count: r.length }] }];
  }
  if (e.calldata === "0x") return [];
  const t = [{ key: "review.note.dataBytes", count: e.calldataBytes }, "review.note.notDecoded"];
  return e.to === null || e.selector === null ? [{ label: "review.field.initCode", value: "", notes: t }] : [{ label: "review.field.selector", value: e.selector, notes: t }];
}
const oy = ((1n << 256n) - 1n).toString();
function W3(e) {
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
    const i = r.value === oy;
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
    const i = r.value === oy;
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
function G3(e) {
  const t = { label: "review.field.chainId", value: H0(e.chainId), notes: U0(e.chainId) };
  if (e.to !== null && e.calldata === "0x")
    return { kind: "review.kind.evmTransaction", summary: [$0.has(e.chainId) ? { label: "review.field.nativeTransfer", value: e.value, native: "eth", unit: "symbol", to: e.to } : { label: "review.field.nativeTransfer", value: e.value, notes: ["review.note.wei"], to: e.to }, t] };
  const n = W3(e);
  return n ? {
    kind: n.kind,
    ...n.warnings ? { warnings: n.warnings } : {},
    // The native value the transaction carries, as encoded, never assumed to be zero.
    summary: [...n.lead, { label: "review.field.tokenContract", value: e.to, elide: !0 }, Fl(e), t]
  } : { kind: "review.kind.evmTransaction", summary: [{ ...F0(e), elide: !0 }, Fl(e), ...q3(e), t] };
}
function Z3(e, t) {
  const n = Rr(t.publicKey).eth;
  if (!n) throw new Error("EVM review requires a secp256k1 signing key");
  const r = (a, c) => c === void 0 ? [] : [{ label: a, value: c, notes: ["review.note.wei"] }], { kind: i, summary: o, warnings: s } = G3(e);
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
          F0(e),
          Fl(e),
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
          ...j0(e)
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
            notes: [{ key: "review.note.bytes", count: zs(e.unsignedTransactionHex) - 1 }],
            raw: !0
          },
          { label: "review.field.digest", value: `0x${t.digest}` }
        ]
      }
    ]
  };
}
function V0(e, t) {
  return [...e.filter((n) => !t(n)), ...e.filter(t)];
}
function Y3(e, t) {
  const n = (s) => s.toString(), r = { label: "review.field.network", value: e.network, notes: ["review.note.requesterNetwork"] }, i = V0(e.outputs, (s) => s.sameKey).map((s) => s.sameKey ? { label: "review.field.returnToKey", value: n(s.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(s.amountSats), native: "btc", unit: "symbol", to: s.address }), o = e.outputs.filter((s) => !s.sameKey).map((s) => ({ label: "review.field.recipientAddress", value: s.address }));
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
            notes: [{ key: "review.note.bytes", count: zs(e.unsignedTransaction) }],
            raw: !0
          },
          { label: "review.field.prevoutScript", value: e.prevoutScriptPubKey }
        ]
      }
    ]
  };
}
const sy = {
  p2pkh: "review.note.scriptP2pkh",
  p2sh: "review.note.scriptP2sh",
  p2wpkh: "review.note.scriptP2wpkh",
  p2wsh: "review.note.scriptP2wsh",
  p2tr: "review.note.scriptP2tr"
};
function X3(e, t) {
  const n = (f) => f.toString(), r = t.boundary.kind === "account", i = e.addressType === "p2pkh", o = `${e.rate.lower} – ${e.rate.upper} sat/vB`, s = r ? "review.field.returnToAccount" : "review.field.returnToKey", a = r ? "review.field.netLeavingAccount" : "review.field.netLeaving", c = r ? "review.note.sameAccountReturn" : "review.note.sameKeyReturn", d = V0(e.outputs, (f) => f.returned).map((f) => f.returned ? { label: s, value: n(f.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(f.amountSats), native: "btc", unit: "symbol", to: f.address }), l = e.outputs.filter((f) => !f.returned).map((f) => ({ label: "review.field.recipientAddress", value: f.address })), u = i ? ["review.note.legacyAmountFromParent", "review.note.legacyNoAmountField"] : ["review.note.nativeAmountSupplied", "review.note.nativeFormOnly"];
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
      ...l,
      { label: "review.field.network", value: e.network, notes: ["review.note.requesterNetwork"] }
    ],
    // Every byte, including the Legacy funding transaction, is parsed by the bounded verifier.
    undecoded: !1,
    ...e.highFeeWarning ? { warnings: ["review.warning.highFee"] } : {},
    details: [
      {
        title: "review.group.transaction",
        fields: [
          { label: "review.field.addressType", value: e.addressType, notes: [sy[e.addressType]] },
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
              notes: [sy[f.kind], f.returned ? c : "review.note.recipient"]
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
            notes: [{ key: "review.note.bytes", count: zs(e.unsignedTransaction) }],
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
const J3 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function Go(e) {
  let t = 0;
  for (; t < e.length && e[t] === 0; ) t += 1;
  let n = 0n;
  for (const i of e) n = n << 8n | BigInt(i);
  let r = "";
  for (; n > 0n; )
    r = J3[Number(n % 58n)] + r, n /= 58n;
  return "1".repeat(t) + r;
}
class q0 extends Error {
  code;
  constructor(t, n) {
    super(n), this.name = "SolanaMessageError", this.code = t;
  }
}
const Ia = 1232, ay = 64, Ko = 32, Q3 = 32, cy = 128, dy = 256;
function Ve(e, t) {
  throw new q0(e, t);
}
function ly(e) {
  let t = "";
  for (const n of e) t += n.toString(16).padStart(2, "0");
  return t;
}
function eT(e) {
  return e < 128 ? 1 : e < 16384 ? 2 : 3;
}
function tT(e, t, n = "compact-u16") {
  let r = 0;
  for (let i = 0; ; i += 1) {
    t + i >= e.length && Ve("truncated", `message ends inside ${n}`);
    const o = e[t + i];
    o === 0 && i !== 0 && Ve("invalid_compact_u16", `${n} is not minimally encoded`);
    const s = (o & 128) === 0;
    if (i === 2 && !s && Ve("invalid_compact_u16", `${n} is longer than three bytes`), r |= (o & 127) << 7 * i, r > 65535 && Ve("invalid_compact_u16", `${n} exceeds 65535`), s) return { value: r, length: i + 1 };
  }
}
class nT {
  bytes;
  offset = 0;
  constructor(t) {
    this.bytes = t;
  }
  get remaining() {
    return this.bytes.length - this.offset;
  }
  u8(t) {
    return this.remaining < 1 && Ve("truncated", `message ends before ${t}`), this.bytes[this.offset++];
  }
  take(t, n) {
    this.remaining < t && Ve("truncated", `message ends inside ${n}`);
    const r = this.bytes.subarray(this.offset, this.offset + t);
    return this.offset += t, r;
  }
  compactU16(t) {
    const { value: n, length: r } = tT(this.bytes, this.offset, t);
    return this.offset += r, n;
  }
}
function W0(e) {
  if (typeof e == "object" && e !== null) {
    for (const t of Object.values(e)) W0(t);
    Object.freeze(e);
  }
  return e;
}
function rT(e, t) {
  e instanceof Uint8Array || Ve("invalid_input", "message must be a byte array"), (!(t instanceof Uint8Array) || t.length !== Ko) && Ve("invalid_input", "expected public key must be 32 bytes"), e.length > Ia - 1 - ay && Ve("packet_too_large", `message of ${e.length} bytes cannot fit a ${Ia}-byte transaction`);
  const n = new Uint8Array(e), r = Go(new Uint8Array(t)), i = new nT(n), o = i.u8("message prefix");
  let s = "legacy", a = o;
  if ((o & cy) !== 0) {
    const R = o & ~cy;
    R !== 0 && Ve("unsupported_version", `Solana message version ${R} is not supported`), s = "v0", a = i.u8("required signature count");
  }
  const c = i.u8("read-only signed account count"), d = i.u8("read-only unsigned account count"), l = i.compactU16("account key count"), u = i.take(l * Ko, "account keys"), f = Array.from({ length: l }, (R, N) => Go(u.subarray(N * Ko, (N + 1) * Ko))), p = Go(i.take(Q3, "recent blockhash")), h = [];
  for (let R = i.compactU16("instruction count"); R > 0; R -= 1) {
    const N = i.u8("instruction program id index"), K = i.take(i.compactU16("instruction account count"), "instruction account indexes"), T = i.take(i.compactU16("instruction data length"), "instruction data");
    h.push({ programIdIndex: N, accountIndexes: K, data: T });
  }
  const w = [];
  if (s === "v0")
    for (let R = i.compactU16("address table lookup count"); R > 0; R -= 1) {
      const N = i.take(Ko, "address table key"), K = i.take(i.compactU16("writable lookup index count"), "writable lookup indexes"), T = i.take(i.compactU16("read-only lookup index count"), "read-only lookup indexes");
      w.push({ accountKey: N, writableIndexes: K, readonlyIndexes: T });
    }
  i.remaining !== 0 && Ve("trailing_bytes", `${i.remaining} bytes follow the message`), a + d > l && Ve("invalid_header", "header counts more signed and read-only unsigned accounts than the message carries"), c >= a && Ve("invalid_header", "header leaves no writable signer to pay the fee");
  let y = 0, m = 0;
  for (const R of w)
    R.writableIndexes.length + R.readonlyIndexes.length === 0 && Ve("invalid_address_table_lookup", "an address table lookup loads no account"), y += R.writableIndexes.length, m += R.readonlyIndexes.length;
  const b = l + y + m;
  b > dy && Ve("invalid_address_table_lookup", `message addresses ${b} accounts; the limit is ${dy}`);
  for (const R of h) {
    (R.programIdIndex === 0 || R.programIdIndex >= l) && Ve("invalid_program_id_index", `instruction program id index ${R.programIdIndex} is not a static non-payer key`);
    for (const N of R.accountIndexes)
      N >= b && Ve("invalid_account_index", `instruction account index ${N} is outside the message's ${b} accounts`);
  }
  const x = eT(a) + a * ay + n.length;
  x > Ia && Ve("packet_too_large", `signed transaction would be ${x} bytes; the limit is ${Ia}`);
  const S = f.indexOf(r);
  (S === -1 || S >= a) && Ve("signer_not_required", "the expected key is not a required signer of this message");
  const E = f.map((R, N) => ({
    index: N,
    address: R,
    signer: N < a,
    writable: N < a ? N < a - c : N < l - d
  })), $ = w.map((R) => ({
    accountKey: Go(R.accountKey),
    writableIndexes: Array.from(R.writableIndexes),
    readonlyIndexes: Array.from(R.readonlyIndexes)
  })), H = (R) => {
    if (R < l) return { source: "static", ...E[R] };
    const N = R - l < y;
    let K = R - l - (N ? 0 : y);
    for (const [T, I] of $.entries()) {
      const k = N ? I.writableIndexes : I.readonlyIndexes;
      if (K < k.length)
        return { source: "lookup", index: R, lookupIndex: T, accountKey: I.accountKey, tableIndex: k[K], writable: N };
      K -= k.length;
    }
    throw new Error("account index was validated against the lookup tables");
  }, U = h.map((R, N) => {
    const K = f[R.programIdIndex], T = Array.from(R.accountIndexes, H);
    return {
      index: N,
      programIdIndex: R.programIdIndex,
      programId: K,
      accounts: T,
      dataHex: ly(R.data),
      ..._3(K, T, R.data)
    };
  });
  return W0({
    version: s,
    messageHex: ly(n),
    messageLength: n.length,
    transactionLength: x,
    header: { numRequiredSignatures: a, numReadonlySignedAccounts: c, numReadonlyUnsignedAccounts: d },
    feePayer: f[0],
    expectedSigner: { index: S, address: r, isFeePayer: S === 0 },
    staticAccountKeys: E,
    recentBlockhash: p,
    instructions: U,
    addressTableLookups: $,
    hasUndecodedContent: $.length > 0 || U.some((R) => R.decoded === null)
  });
}
function Sr(e, t) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new g("invalid_payload", `${t} must be an object`);
  return e;
}
function Ta(e, t) {
  if (typeof e != "string" || e.length === 0) throw new g("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function si(e, t, n) {
  if (Object.keys(e).some((r) => !t.includes(r)))
    throw new g("invalid_payload", `${n} carries unsupported fields; script trees are not supported`);
}
function $f(e) {
  if (e && typeof e == "object") {
    for (const t of Object.values(e)) $f(t);
    Object.freeze(e);
  }
  return e;
}
function Uf(e, t) {
  if (Da(e), t && typeof t == "object") {
    const n = t.release;
    Da(n), n && typeof n == "object" && Da(n.signingContext);
  }
}
function G0(e) {
  const t = Sr(e, "sign request");
  s3(t), Uf(t.signingContext, t.context), zt(t);
  const n = Sr(structuredClone(t), "sign request");
  si(n, ["material", "scheme", "signingContext", "context"], "sign request");
  const r = Sr(n.material, "material");
  si(r, ["name", "envelope"], "material");
  const i = Sr(r.envelope, "envelope");
  si(i, ["ciphertext", "nonce", "wrap_meta"], "envelope");
  const o = af(n.context);
  si(Sr(o, "context"), ["v", "purpose", "requestId", "grantId", "display", "release", "agent", "expiresAt", "signature"], "sign context");
  let s;
  try {
    s = Nu(n.scheme);
  } catch {
    throw new g("invalid_payload", "unsupported signing scheme");
  }
  const a = Sr(n.signingContext, "signingContext");
  return a.kind === "solana-transaction-v1" && ld(a), $f({
    material: {
      name: Ta(r.name, "material.name"),
      envelope: {
        ciphertext: Ta(i.ciphertext, "envelope.ciphertext"),
        nonce: Ta(i.nonce, "envelope.nonce"),
        wrap_meta: Ta(i.wrap_meta, "envelope.wrap_meta")
      }
    },
    scheme: s,
    signingContext: a,
    context: o
  });
}
function it() {
  throw new g("invalid_sign_binding", "signing approval is missing or does not match its signed binding; update Avibe and recreate the request");
}
function jl(e, t, n) {
  Uf(e.signingContext, e.context), cf({ context: e.context, expectedPurpose: "sign", secret: { name: e.material.name, kind: "keypair" } });
  const r = e.context.release;
  (!r || Array.isArray(r)) && it();
  const i = t.kind === "message";
  !i && (t.kind !== "digest" || !/^[0-9a-f]{64}$/.test(t.digest)) && it();
  const o = xt(e.material.envelope).recordMetadata, s = o?.kind === "hd-seed" ? pf(e, o) : void 0;
  s && s.publicKey !== n && it();
  const a = Dr(e.signingContext);
  if (si(r, ["name", "scheme", i ? "messageHex" : "digest", "publicKey", "signingContext", ...s || a ? ["signingKey"] : [], ...s ? ["derivation"] : [], ...a ? ["sandboxCohort"] : []], "sign context.release"), a && Dr(e.signingContext)) {
    const c = s ? Ka.hdInputTypes : Ka.ordinaryInputTypes;
    ["p2pkh", "p2wpkh", "p2tr"].every((f) => c.includes(f) && Ka.ecdsaReturnTypes.includes(f)) || it();
    const d = Sr(r.signingKey, "sign context.release.signingKey");
    si(d, ["secret_id", "public_key", "envelope_sha256"], "sign context.release.signingKey");
    const l = Sr(r.sandboxCohort, "sign context.release.sandboxCohort");
    si(l, ["buildHash", "manifestHash"], "sign context.release.sandboxCohort"), (Object.keys(d).length !== 3 || typeof d.secret_id != "string" || d.secret_id.length === 0 || !/^(02|03)[0-9a-f]{64}$/.test(n) || d.public_key !== n || r.publicKey !== n || d.envelope_sha256 !== Hu(e.material.envelope) || Object.keys(l).length !== 2 || l.buildHash !== Ee.buildHash || typeof l.manifestHash != "string" || !/^sha256-[A-Za-z0-9+/]{43}=$/.test(l.manifestHash)) && it();
    const u = l.manifestHash.slice(7);
    X(te(u)) !== u && it(), s && (s.selection.chain !== "bitcoin" || s.selection.address_type !== e.signingContext.addressType) && it();
  }
  if (i) {
    const c = ld(e.signingContext);
    (t.messageHex !== c.messageHex || r.messageHex !== t.messageHex || e.scheme !== "ed25519" || !/^[0-9a-f]{64}$/.test(n) || r.publicKey !== n) && it();
  } else (e.scheme === "ed25519" || e.signingContext.kind === "solana-transaction-v1" || r.digest !== t.digest) && it();
  (r.name !== e.material.name || r.scheme !== e.scheme || typeof r.publicKey != "string" || r.publicKey.toLowerCase() !== n.toLowerCase() || !r.signingContext || le(r.signingContext) !== le(e.signingContext)) && it();
}
function iT(e) {
  return Uf(e.signingContext, e.context), ne(new TextEncoder().encode(rd(e.context)));
}
function uy(e, t) {
  if (Nu(e), e === "ed25519") throw new Error("Ed25519 exact-message signing is reviewed structurally and has no prose description");
  if (!/^(02|03)[0-9a-fA-F]{64}$/.test(t)) throw new Error("signing public key must be compressed secp256k1");
  return e === Lu ? `BIP340 raw Schnorr (untweaked internal key)
internal key: ${t.slice(2).toLowerCase()}` : e === ys ? J("bitcoin.signingIdentity", { key: t.slice(2).toLowerCase() }) : `${e === Yc ? "ECDSA secp256k1 recoverable" : "ECDSA secp256k1 DER"}
public key: ${t.toLowerCase()}`;
}
function oT(e, t) {
  const n = ld(e.signingContext);
  jl(e, { kind: "message", messageHex: n.messageHex }, t);
  let r;
  try {
    r = rT(xu(n.messageHex), $t(t));
  } catch (i) {
    throw i instanceof q0 ? new g("invalid_payload", `Solana message cannot be signed (${i.code}): ${i.message}`) : i;
  }
  return r.messageHex !== n.messageHex && it(), { payload: { kind: "message", messageHex: r.messageHex }, review: V3(r) };
}
function sT(e, t, n) {
  const r = e.signingContext;
  if (r.kind === "solana-transaction-v1" && it(), Dr(r)) {
    if (e.scheme !== lc) throw new g("invalid_payload", "Legacy/Native Bitcoin contexts require the DER ECDSA scheme");
    const s = T0(r, r.digest, t, n?.bitcoinReturnKeys);
    return jl(e, { kind: "digest", digest: s.digest }, t), {
      payload: { kind: "digest", digest: s.digest },
      display: uy(e.scheme, t),
      review: X3(s.facts, {
        scheme: e.scheme,
        digest: s.digest,
        publicKey: t,
        boundary: n ? { kind: "account", index: n.selection.account, path: n.path } : { kind: "key" }
      })
    };
  }
  let i = e3(r);
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    if (e.scheme !== ys)
      throw new g("invalid_payload", "Bitcoin Taproot contexts require the BIP341 key-path signing scheme");
  } else {
    if (e.scheme === ys)
      throw new g("invalid_payload", "the BIP341 key-path signing scheme requires a Bitcoin Taproot context");
    if (r.kind !== "avault-agent-operation" && e.scheme !== Yc && e.scheme !== lc)
      throw new g("invalid_payload", "EVM signing contexts require an ECDSA scheme");
  }
  let o;
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    const s = x0(r, i.digest, t);
    i = { digest: s.digest, challenge: i.challenge, display: s.display }, o = s.facts;
  }
  return jl(e, { kind: "digest", digest: i.digest }, t), {
    payload: { kind: "digest", digest: i.digest },
    display: `${uy(e.scheme, t)}
scheme: ${e.scheme}
${i.display}`,
    ...i.evm ? { review: Z3(i.evm, { publicKey: t, scheme: e.scheme, digest: i.digest }) } : {},
    ...o ? { review: Y3(o, { scheme: e.scheme, digest: i.digest }) } : {},
    ...aT(i.typedData, { publicKey: t, scheme: e.scheme, digest: i.digest })
  };
}
function aT(e, t) {
  if (e === void 0) return {};
  try {
    const n = H3(e, t);
    return Zm(JSON.parse(JSON.stringify(n))), { review: n };
  } catch {
    return {};
  }
}
function Z0(e) {
  const t = xt(e.material.envelope), n = Fr(e.material.name, t.recordMetadata), r = t.recordMetadata?.kind === "hd-seed" ? pf(e, t.recordMetadata) : void 0, i = r ? {
    name: e.material.name,
    kind: "keypair",
    publicKey: r.publicKey,
    ...r.selection.chain === "solana" ? { curve: "ed25519" } : {}
  } : n;
  t3(e.scheme, e.signingContext, i);
  const o = i.publicKey, s = e.signingContext.kind === "solana-transaction-v1" ? oT(e, o) : sT(e, o, r);
  if (r && !Dr(e.signingContext)) {
    const a = `#${r.selection.account} · ${r.path}${r.selection.chain === "bitcoin" ? " · Taproot" : ""}`;
    if (s.review) {
      const c = [{ label: "review.field.walletAccount", value: a }];
      s.review = { ...s.review, summary: [...s.review.summary, ...c], details: [{ title: "review.group.hdAccount", fields: c }, ...s.review.details] };
    } else if (typeof s.display == "string") {
      const c = Rr(r.publicKey).eth;
      (!c || r.selection.chain !== "evm") && it(), s.display = `${J("review.field.walletAccount")}: ${a}
${J("review.field.signingAddress")}: ${c}

${s.display}`;
    }
  }
  return { unpacked: t, recordContext: n, content: s, ...r ? { hd: r } : {} };
}
function cT(e) {
  const t = G0(e), { unpacked: n, recordContext: r, content: i } = Z0(t), o = iT(t);
  return $f({ request: t, verified: i, unpacked: n, recordContext: r, challenge: [...o], ...n.recordMetadata?.kind === "hd-seed" ? { hd: pf(t, n.recordMetadata) } : {} });
}
async function Y0(e, t, n, r = !0) {
  const i = G0(e.request), o = Z0(i);
  (!e.verified || le(e.verified.payload) !== le(o.content.payload)) && it();
  const s = await fo(n, t);
  return Ac({ context: i.context, rootMetadata: s, expectedPurpose: "sign" }), go([i.context]), r && (o.hd ? await id({ sealed: o.unpacked.sealed, vmk: t, context: o.recordContext, identity: o.hd }, () => {
  }) : Dr(i.signingContext) && await X0(o, t, () => {
  })), { request: i, ...o };
}
async function fy(e, t, n) {
  return (await Y0(e, t, n)).content;
}
async function X0(e, t, n) {
  const { recordContext: r } = e;
  (r.kind !== "keypair" || !r.publicKey || r.curve === "ed25519") && it();
  const i = await wn(e.unpacked.sealed, t, r);
  try {
    return q(he.getPublicKey(i, !0)) !== r.publicKey && it(), n(i);
  } finally {
    i.fill(0);
  }
}
async function py(e, t, n, r) {
  const i = await Y0(e, t, n, !Dr(e.request.signingContext)), { request: o, content: s, unpacked: a, recordContext: c, hd: d } = i;
  if (Dr(o.signingContext)) {
    if (!r || s.payload.kind !== "digest") throw new g("invalid_sign_binding", "new Bitcoin signing requires the current scoped authorization lease");
    const l = d?.publicKey ?? c.publicKey, u = s.payload.digest, f = (p) => {
      r(), go([o.context]);
      const h = ws(p, u, o.scheme);
      return y3(o.signingContext, u, l, h.signature, d?.bitcoinReturnKeys), r(), h;
    };
    return d ? id({ sealed: a.sealed, vmk: t, context: c, identity: d }, f) : X0(i, t, f);
  }
  return d ? ME({ request: o, sealed: a.sealed, vmk: t, context: c, identity: d, payload: s.payload }) : s.payload.kind === "message" ? TA(a.sealed, t, c, s.payload.messageHex) : IA(a.sealed, t, c, s.payload.digest, o.scheme);
}
function J0(e, t = e.label) {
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
function dT(e) {
  const { challenge: t, ...n } = e;
  return {
    ...n,
    ...t ? { challenge: X(t) } : {}
  };
}
function Vl(e, t) {
  if (typeof e != "object" || e === null) throw new g("invalid_payload", `${t} must be an object`);
  return e;
}
function ai(e, t) {
  if (typeof e == "string" && e.length > 0) return e;
  if (typeof e != "object" || e === null) throw new g("invalid_payload", `${t} must be a text spec`);
  const n = e;
  if (typeof n.text == "string") return Re(n.text);
  if (typeof n.key == "string") {
    const r = n.params;
    if (r !== void 0 && (typeof r != "object" || r === null || Array.isArray(r)))
      throw new g("invalid_payload", `${t}.params must be an object`);
    return {
      key: n.key,
      ...r !== void 0 ? { params: r } : {}
    };
  }
  throw new g("invalid_payload", `${t} must be a text spec`);
}
function lT(e) {
  const t = Vl(e, "details");
  if (!Array.isArray(t.rows)) throw new g("invalid_payload", "details must contain rows");
  const n = [];
  for (const [r, i] of t.rows.entries()) {
    const o = Vl(i, `details.rows[${r}]`), s = o.variant;
    if (s !== void 0 && s !== "text" && s !== "command" && s !== "mono" && s !== "chips")
      throw new g("invalid_payload", `details.rows[${r}].variant is invalid`);
    const a = ai(o.label, `details.rows[${r}].label`);
    if (s === "chips") {
      if (!Array.isArray(o.values)) throw new g("invalid_payload", `details.rows[${r}].values must be an array`);
      const c = o.tone;
      if (c !== void 0 && c !== "default" && c !== "warning")
        throw new g("invalid_payload", `details.rows[${r}].tone is invalid`);
      const d = c === "default" || c === "warning" ? c : void 0;
      n.push({
        label: a,
        values: o.values.map((l, u) => ai(l, `details.rows[${r}].values[${u}]`)),
        variant: "chips",
        ...d !== void 0 ? { tone: d } : {}
      });
      continue;
    }
    n.push({
      label: a,
      value: ai(o.value, `details.rows[${r}].value`),
      ...s !== void 0 ? { variant: s } : {}
    });
  }
  return { rows: n };
}
function uT(e) {
  try {
    return Zm(e);
  } catch (t) {
    throw new g("invalid_payload", t instanceof Error ? t.message : "signing review is malformed");
  }
}
function fT(e) {
  const t = Vl(e, "authorization prompt");
  if (t.challenge !== void 0 && (typeof t.challenge != "string" || t.challenge.length === 0))
    throw new g("invalid_payload", "prompt.challenge must be a non-empty string");
  if (t.reviewSession !== void 0 && typeof t.reviewSession != "string")
    throw new g("invalid_payload", "prompt.reviewSession must be a string");
  const n = t.challenge === void 0 ? void 0 : te(t.challenge);
  return {
    title: ai(t.title, "prompt.title"),
    subtitle: ai(t.subtitle, "prompt.subtitle"),
    ...t.body !== void 0 ? { body: ai(t.body, "prompt.body") } : {},
    ...t.details !== void 0 ? { details: lT(t.details) } : {},
    ...t.review !== void 0 ? { review: uT(t.review) } : {},
    ...t.reviewSession !== void 0 ? { reviewSession: t.reviewSession } : {},
    ...n ? { challenge: n } : {},
    label: ai(t.label, "prompt.label")
  };
}
const hy = 320, yy = 220, pT = 6e4, hT = 1e3;
function yT(e, t = {}) {
  if (e.uiShowPending) return { ok: !1, code: "sandbox_not_visible", detail: "ui show is still pending" };
  if (!e.documentVisible) return { ok: !1, code: "sandbox_not_visible", detail: "document is not visible" };
  if ((t.requireFocus ?? !0) && !e.documentFocused)
    return { ok: !1, code: "sandbox_not_visible", detail: "document is not focused" };
  if (e.frameWidth < hy || e.frameHeight < yy)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is too small" };
  if (!e.visibleByIntersectionObserver || e.intersectionRatio < 0.99)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is not fully visible" };
  const n = [];
  if (e.embedded) {
    const r = e.parent;
    r ? (r.ageMs > pT && n.push("parent frame visibility is stale"), (r.frameWidth < hy || r.frameHeight < yy) && n.push("parent frame is too small"), (!r.visibleByIntersectionObserver || r.intersectionRatio < 0.99) && n.push("parent frame is not fully visible"), (r.opacity < 0.99 || !r.pointerEvents) && n.push("parent frame is visually occluded")) : n.push("parent frame visibility is not attested");
  }
  return n.length > 0 ? { ok: !0, warnings: n } : { ok: !0 };
}
function wy(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function Gr(e) {
  if (typeof e == "number") return Number.isFinite(e) ? e : void 0;
  if (typeof e != "string" || e.trim() === "") return;
  const t = Number(e);
  return Number.isFinite(t) ? t : void 0;
}
function Hi(e) {
  const t = Gr(e);
  if (t !== void 0) return t;
  if (typeof e != "string" || e.trim() === "") return;
  const n = Date.parse(e);
  return Number.isFinite(n) ? n : void 0;
}
function Jd(e) {
  return typeof e == "boolean" ? e : void 0;
}
function wT(e) {
  if (typeof e == "boolean") return e;
  if (typeof e == "string")
    return e.toLowerCase() !== "none";
}
function gT(e) {
  if (!e) return;
  const t = wy(e.value);
  if (!t) return;
  const n = wy(t.frame) ?? t, r = Gr(n.frameWidth) ?? Gr(n.width), i = Gr(n.frameHeight) ?? Gr(n.height), o = Gr(n.intersectionRatio), s = Jd(n.visibleByIntersectionObserver) ?? Jd(n.isVisible) ?? Jd(n.visible), a = Gr(n.opacity), c = wT(n.pointerEvents), d = Hi(t.sampledAt) ?? Hi(t.measuredAt) ?? Hi(t.timestamp) ?? Hi(n.sampledAt) ?? Hi(n.measuredAt) ?? Hi(n.timestamp);
  if (r === void 0 || i === void 0 || o === void 0 || s === void 0 || a === void 0 || c === void 0 || d === void 0)
    return;
  const l = Date.now();
  if (!(d > l + hT))
    return {
      frameWidth: r,
      frameHeight: i,
      intersectionRatio: o,
      visibleByIntersectionObserver: s,
      opacity: a,
      pointerEvents: c,
      ageMs: Math.max(0, l - d)
    };
}
function st(e) {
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
    parent: gT(e.parentSurface?.())
  }), c = (h) => {
    const w = a(), y = yT(w, { requireFocus: h });
    if (!y.ok) throw new g(y.code, y.detail, !0);
    if (e.requireParentSurface && w.embedded && (y.warnings?.length ?? 0) > 0)
      throw new g("sandbox_not_visible", y.warnings[0], !0);
    for (const m of y.warnings ?? []) console.warn(`[vault-sandbox] Confirm surface advisory: ${m}`);
  }, d = () => c(!0), l = new Promise((h, w) => {
    o = h, s = w;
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
      const w = h[0], y = w?.isVisible;
      n = w ? {
        ratio: w.intersectionRatio,
        visible: y === void 0 ? w.intersectionRatio >= 0.99 : y === !0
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
    ready: l,
    assertCurrent: d,
    dispose: () => {
      r || (r = !0, clearTimeout(p), f?.disconnect());
    }
  };
}
function Q0(e) {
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
async function mT(e) {
  let t = new TextEncoder().encode(e.value);
  try {
    const n = { name: e.name, kind: "static" }, r = await li(t, e.vmk, n);
    return { envelope: ui(r, e.wrapMeta, n) };
  } finally {
    t?.fill(0), t = void 0;
  }
}
async function bT(e) {
  const t = Qn(e.curve), n = _A(t);
  let r = n.privateKey;
  try {
    const i = {
      name: e.name,
      kind: "keypair",
      publicKey: n.publicKey,
      ...t === "ed25519" ? { curve: t } : {}
    }, o = await li(r, e.vmk, i);
    return {
      envelope: ui(o, e.wrapMeta, i),
      publicKey: n.publicKey,
      addresses: t === "ed25519" ? { solana: wc(n.publicKey) } : Rr(n.publicKey)
    };
  } finally {
    r?.fill(0), r = void 0;
  }
}
function Hf(e) {
  return (e?.kind ?? "static") === "static";
}
function vT(e, t) {
  if (typeof e != "object" || e === null) throw new g("invalid_payload", "approveRelease item must be an object");
  const n = e;
  return {
    material: t(n.material),
    context: af(n.context)
  };
}
function ev(e) {
  const t = e[0]?.context.display;
  if (!t) throw new g("invalid_payload", "approveRelease requires at least one item");
  if (e[0].context.purpose !== "agent-deliver") throw new g("invalid_context", "approveRelease only accepts agent-deliver contexts");
  const n = kh(e[0].context), r = gy(e[0].context);
  for (const s of e) {
    if (s.context.purpose !== "agent-deliver") throw new g("invalid_context", "approveRelease only accepts agent-deliver contexts");
    if (kh(s.context) !== n)
      throw new g("invalid_context", "approveRelease batch contexts must share one signed display block");
    if (gy(s.context) !== r)
      throw new g("invalid_context", "approveRelease batch contexts must share one signed recipient");
  }
  const i = new Set(t.secrets.map((s) => `${s.name}:${s.kind}`));
  for (const s of e) {
    const { recordMetadata: a } = xt(s.material.envelope), c = a?.kind ?? "static";
    if (!i.has(`${s.material.name}:${c}`))
      throw new g("invalid_context", "signed display block does not cover every release item");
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
function gy(e) {
  if (!e.grantId) throw new g("invalid_context", "agent delivery context is missing grantId");
  if (!e.agent) throw new g("invalid_context", "agent delivery context is missing agent key");
  return le({ agent: e.agent, grantId: e.grantId });
}
async function xT(e) {
  if (e.items.length === 0) throw new g("invalid_payload", "approveRelease requires at least one item");
  const t = ev(e.items), n = await fo(e.wrapMeta, e.vmk), r = e.items.map((a) => a.context);
  for (const a of e.items)
    Ac({
      context: a.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: e.now
    });
  go(r, e.now);
  const i = await zE(r);
  await e.confirm({
    ...t,
    challenge: i
  });
  const o = e.now ?? Date.now();
  for (const a of e.items)
    Ac({
      context: a.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: o
    });
  e.onApprovalAccepted?.(o), go(r, o);
  const s = [];
  for (const a of e.items) {
    const { sealed: c, recordMetadata: d } = xt(a.material.envelope);
    if (!Hf(d)) throw new g("invalid_payload", "approveRelease requires static protected records");
    s.push(
      await EA(
        c,
        e.vmk,
        NE(a.context),
        Fr(a.material.name, d),
        await LE(a.context, a.material.name)
      )
    );
  }
  return e.consumeReplayIds !== !1 && await bs(r, o), { blindBoxes: s };
}
const my = "vault-signing-policy-downgrade", kT = `avibe:vault:signing-policy-downgrade:v1
`, Fi = 65536, ST = /^[A-Za-z0-9_-]{1,80}$/, by = ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"];
function ce(e) {
  throw new g("policy_context_invalid", e);
}
function _r(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && ce(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && ce(`${n} has missing or unknown fields`), r;
}
function ql(e, t) {
  return (typeof e != "string" || e.length === 0) && ce(`${t} must be a nonempty string`), e;
}
function Qd(e, t) {
  return (typeof e != "string" || !ST.test(e)) && ce(`${t} is not a valid ID`), e;
}
function Ir(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && ce("noncanonical policy base64");
  const r = te(e);
  return (r.length < t || r.length > n || X(r) !== e) && ce("policy base64 length or padding is invalid"), r;
}
const AT = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function ET(e) {
  let t = 0n;
  for (const i of e) {
    const o = AT.indexOf(i);
    o < 0 && ce("invalid Base58 address"), t = t * 58n + BigInt(o);
  }
  const n = [];
  for (; t > 0n; )
    n.push(Number(t & 255n)), t >>= 8n;
  const r = /^1*/.exec(e)[0].length;
  return Uint8Array.from([...new Array(r).fill(0), ...n.reverse()]);
}
const vy = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
function xy(e, t, n) {
  (!e.startsWith(`bc1${vy[t]}`) || e.length !== (n === 20 ? 42 : 62)) && ce("invalid mainnet witness address");
  const r = [...e.slice(4, -6)].map((c) => {
    const d = vy.indexOf(c);
    return d < 0 && ce("invalid Bech32 address character"), d;
  });
  let i = 0, o = 0;
  const s = [];
  for (const c of r)
    i = (i << 5 | c) & 65535, o += 5, o >= 8 && (o -= 8, s.push(i >>> o & 255));
  (o >= 5 || (i & (1 << o) - 1) !== 0 || s.length !== n) && ce("noncanonical witness address padding");
  const a = Uint8Array.from(s);
  return Al("bc", t, a) !== e && ce("invalid witness address checksum"), a;
}
function _T(e, t) {
  if (e === null) return null;
  const n = ql(e, `addresses.${t}`);
  if (n.length > 128 && ce("policy address is too long"), t === "eth")
    (!/^0x[0-9a-fA-F]{40}$/.test(n) || `0x${Sm(n.slice(2))}` !== n) && ce("noncanonical EIP-55 address");
  else if (t === "btc_segwit") xy(n, 0, 20);
  else if (t === "btc_taproot") xy(n, 1, 32);
  else {
    const r = ET(n);
    t === "solana" ? (r.length !== 32 || Go(r) !== n) && ce("noncanonical Solana address") : (r.length !== 25 || r[0] !== 0 || xm(r.slice(0, 21)) !== n) && ce("invalid mainnet P2PKH address");
  }
  return n;
}
function IT(e) {
  return kT + le(e);
}
function tv(e) {
  return ne(new TextEncoder().encode(IT(e)));
}
function Ur(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || ce("invalid policy expiry"), n <= 0) throw new g("policy_context_expired", "policy context has expired", !0);
  if (n > 15e4) throw new g("policy_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function nv(e, t, n = Date.now(), r) {
  try {
    const i = JSON.stringify(e);
    (i === void 0 || i.length > Fi) && ce("policy context exceeds its size bound"), zt(e);
    const o = _r(e, ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "change", "factors"], "context");
    (o.v !== 1 || o.purpose !== my) && ce("unsupported policy context version or purpose"), (o.origin !== t.origin || o.rpId !== t.hostname) && ce("policy origin or RP does not match this sandbox");
    const s = ql(o.expiresAt, "expiresAt"), a = Date.parse(s);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(s) || !Number.isFinite(a) || new Date(a).toISOString() !== s) && ce("policy expiry must be an exact UTC millisecond date"), Ir(o.nonce, 32, 32);
    const c = _r(o.target, ["secretId", "name", "protection", "signerKind", "account", "accountName", "addresses", "identitySha256"], "target");
    c.protection !== "standard" && c.protection !== "protected" && ce("invalid protection tier"), c.signerKind !== "local" && c.signerKind !== "hd-seed" && ce("unsupported signer kind"), (typeof c.identitySha256 != "string" || !/^[0-9a-f]{64}$/.test(c.identitySha256)) && ce("invalid identity digest");
    const d = _r(c.addresses, by, "addresses"), l = Object.fromEntries(by.map((y) => [y, _T(d[y], y)]));
    if (c.signerKind === "hd-seed")
      (c.protection !== "standard" || typeof c.account != "number" || !Number.isSafeInteger(c.account) || c.account < 0 || c.account > 19) && ce("invalid shared HD account"), c.accountName !== null && (typeof c.accountName != "string" || [...c.accountName].length < 1 || [...c.accountName].length > 80) && ce("invalid HD account name"), (l.eth === null || l.btc_taproot === null || l.solana === null || l.btc_legacy !== null || l.btc_segwit !== null) && ce("invalid shared HD address set");
    else {
      (c.account !== null || c.accountName !== null) && ce("ordinary keys cannot carry an HD account");
      const y = l.eth !== null && l.btc_legacy !== null && l.btc_segwit !== null && l.btc_taproot !== null && l.solana === null, m = l.solana !== null && l.eth === null && l.btc_legacy === null && l.btc_segwit === null && l.btc_taproot === null;
      !y && !m && ce("invalid ordinary key address set"), y && c.protection === "protected" && !w3(r) && ce("this sandbox build does not support every protected Bitcoin address type");
    }
    const u = _r(o.change, ["field", "from", "to", "revision"], "change");
    (u.field !== "always_ask" || u.from !== !0 || u.to !== !1 || typeof u.revision != "string" || !/^(?:legacy|[0-9a-f]{32})$/.test(u.revision)) && ce("only true-to-false always_ask changes are supported"), (!Array.isArray(o.factors) || o.factors.length === 0) && ce("policy factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const h = o.factors.map((y) => {
      const m = _r(y, ["factorId", "credentialId"], "factor"), b = Qd(m.factorId, "factorId");
      Ir(m.credentialId, 1, 1023);
      const x = m.credentialId;
      return (b <= p || f.has(x)) && ce("policy factors must have unique credentials and sorted unique IDs"), p = b, f.add(x), { factorId: b, credentialId: x };
    }), w = {
      v: 1,
      purpose: my,
      challengeId: Qd(o.challengeId, "challengeId"),
      nonce: o.nonce,
      expiresAt: s,
      rpId: o.rpId,
      origin: o.origin,
      target: {
        secretId: Qd(c.secretId, "secretId"),
        name: ql(c.name, "name"),
        protection: c.protection,
        signerKind: c.signerKind,
        account: c.account,
        accountName: c.accountName,
        addresses: l,
        identitySha256: c.identitySha256
      },
      change: { field: "always_ask", from: !0, to: !1, revision: u.revision },
      factors: h
    };
    return new TextEncoder().encode(le(w)).length > Fi && ce("policy context exceeds its UTF-8 size bound"), Ur(w, n), w;
  } catch (i) {
    if (i instanceof g) throw i;
    ce("policy context is not canonical JSON");
  }
}
function TT(e, t) {
  return nv(_r(e, ["context"], "payload").context, t);
}
function PT(e) {
  const t = Ur(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new g("policy_context_expired", "policy context has expired", !0);
  return {
    challenge: new Uint8Array(tv(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({ type: "public-key", id: new Uint8Array(Ir(r.credentialId, 1, 1023)).buffer }))
  };
}
function ky(e) {
  return X(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function Wl(e, t) {
  try {
    const n = _r(e, ["id", "rawId", "type", "response"], "assertion"), r = Ir(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== ky(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && ce("assertion does not identify a frozen factor");
    const i = _r(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = Ir(i.clientDataJSON, 1, Fi), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== ky(tv(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && ce("assertion client data does not bind this policy context");
    const a = Ir(i.authenticatorData, 37, Fi), c = ne(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((d, l) => d === c[l])) && ce("assertion RP or UP/UV flags are invalid"), Ir(i.signature, 1, Fi), i.userHandle !== null && Ir(i.userHandle, 0, Fi), Ur(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof g && n.code !== "policy_context_invalid" ? n : new g("authorization_result_invalid", "invalid policy assertion");
  }
}
async function OT(e, t) {
  if (t.aborted) throw t.reason;
  const n = await navigator.credentials.get({ publicKey: PT(e), signal: t });
  if (t.aborted) throw t.reason;
  if (!n) throw new Error("passkey-cancelled");
  return Wl(Oo(n), e);
}
const Sy = "vault-standard-reveal", BT = `avibe:vault:standard-reveal:v1
`, ji = 65536, RT = 128, CT = /^[A-Za-z0-9_-]{1,80}$/, $T = /^[0-9a-f]{64}$/, UT = /[\u0000-\u001f\u007f]/;
function He(e) {
  throw new g("standard_reveal_context_invalid", e);
}
function eo(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && He(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && He(`${n} has missing or unknown fields`), r;
}
function el(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || UT.test(e)) && He(`${t} must be a valid nonempty label`), e;
}
function tl(e, t) {
  return (typeof e != "string" || !CT.test(e)) && He(`${t} is not a valid ID`), e;
}
function Tr(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && He("noncanonical base64");
  const r = te(e);
  return (r.length < t || r.length > n || X(r) !== e) && He("base64 length or padding is invalid"), r;
}
function HT(e) {
  return BT + le(e);
}
function rv(e) {
  return ne(new TextEncoder().encode(HT(e)));
}
function mn(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || He("invalid reveal expiry"), n <= 0) throw new g("standard_reveal_context_expired", "reveal authorization has expired", !0);
  if (n > 15e4) throw new g("standard_reveal_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function iv(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > ji) && He("reveal context exceeds its size bound"), zt(e);
    const i = eo(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== Sy) && He("unsupported reveal context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && He("reveal origin or RP does not match this sandbox");
    const o = el(i.expiresAt, "expiresAt", 32), s = Date.parse(o);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(o) || !Number.isFinite(s) || new Date(s).toISOString() !== o) && He("reveal expiry must be an exact UTC millisecond date"), Tr(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !$T.test(i.recipientPublicKeySha256)) && He("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const a = eo(i.target, ["secretId", "name", "fields"], "target"), c = tl(a.secretId, "target.secretId"), d = el(a.name, "target.name", 256);
    (!Array.isArray(a.fields) || a.fields.length === 0 || a.fields.length > RT) && He("target.fields must contain 1 to 128 fields");
    let l = "";
    const u = a.fields.map((y, m) => {
      const b = el(y, `target.fields[${m}]`, 128);
      return b <= l && He("target.fields must be strictly sorted and unique"), l = b, b;
    });
    (!Array.isArray(i.factors) || i.factors.length === 0) && He("reveal factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const h = i.factors.map((y) => {
      const m = eo(y, ["factorId", "credentialId"], "factor"), b = tl(m.factorId, "factorId");
      Tr(m.credentialId, 1, 1023);
      const x = m.credentialId;
      return (b <= p || f.has(x)) && He("reveal factors must have unique credentials and sorted unique IDs"), p = b, f.add(x), { factorId: b, credentialId: x };
    }), w = {
      v: 1,
      purpose: Sy,
      challengeId: tl(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: { secretId: c, name: d, fields: u },
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: h
    };
    return new TextEncoder().encode(le(w)).length > ji && He("reveal context exceeds its UTF-8 size bound"), mn(w, n), w;
  } catch (r) {
    if (r instanceof g) throw r;
    He("reveal context is not canonical JSON");
  }
}
function LT(e, t) {
  return iv(eo(e, ["context"], "payload").context, t);
}
function NT(e) {
  const t = mn(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new g("standard_reveal_context_expired", "reveal authorization has expired", !0);
  return {
    challenge: new Uint8Array(rv(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({
      type: "public-key",
      id: new Uint8Array(Tr(r.credentialId, 1, 1023)).buffer
    }))
  };
}
function Ay(e) {
  return X(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function Gl(e, t) {
  try {
    const n = eo(e, ["id", "rawId", "type", "response"], "assertion"), r = Tr(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== Ay(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && He("assertion does not identify a frozen factor");
    const i = eo(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = Tr(i.clientDataJSON, 1, ji), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== Ay(rv(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && He("assertion client data does not bind this reveal context");
    const a = Tr(i.authenticatorData, 37, ji), c = ne(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((d, l) => d === c[l])) && He("assertion RP or UP/UV flags are invalid"), Tr(i.signature, 1, ji), i.userHandle !== null && Tr(i.userHandle, 0, ji), mn(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof g && n.code !== "standard_reveal_context_invalid" ? n : new g("authorization_result_invalid", "invalid standard reveal assertion");
  }
}
async function zT(e, t) {
  if (t.aborted) throw t.reason;
  const n = await navigator.credentials.get({ publicKey: NT(e), signal: t });
  if (t.aborted) throw t.reason;
  if (!n) throw new Error("passkey-cancelled");
  return Gl(Oo(n), e);
}
const Ey = "vault-standard-upgrade", MT = `avibe:vault:standard-upgrade:v1
`, Vi = 65536, ov = 128, DT = 300 * 1e3, KT = /^[A-Za-z0-9_-]{1,80}$/, FT = /^[0-9a-f]{64}$/, jT = /[\u0000-\u001f\u007f]/, VT = /^[A-Za-z_][A-Za-z0-9_]*$/, sv = /^[a-z][a-z0-9_]{0,63}$/;
let De = null;
const ko = /* @__PURE__ */ new Map();
let Kr = 0;
function Li(e) {
  if (!e.controller.signal.aborted) return;
  const t = e.controller.signal.reason;
  throw t instanceof g ? t : new g("authorization_cancelled", "upgrade session cancelled", !0);
}
function Wn(e, t = "upgrade session cancelled") {
  e.controller.signal.aborted || e.controller.abort(new g("authorization_cancelled", t, !0));
  try {
    e.keypair.destroy();
  } finally {
    De === e && (De = null), ko.get(e.id) === e && ko.delete(e.id);
  }
}
function Lf(e = "upgrade session cancelled") {
  for (const t of [...ko.values()])
    Wn(t, e);
}
ed((e) => {
  if (e.kind === "commit" || e.kind === "root-switch") {
    let n = !1;
    De && (De.unlockingWrapMeta === null || !Nr(De.unlockingWrapMeta, e.wrapMeta)) && (n = !0, Wn(De, "vault root changed"));
    for (const r of [...ko.values()])
      (!r.authorized || !Nr(r.authorized.wrapMeta, e.wrapMeta)) && (n = !0, Wn(r, "vault root changed"));
    n && (Kr += 1);
    return;
  }
  Kr += 1;
  const t = e.kind === "unload" ? "sandbox unloaded" : "vault locked";
  De && Wn(De, t), Lf(t);
});
function Pe(e) {
  throw new g("standard_upgrade_context_invalid", e);
}
function bn(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && Pe(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && Pe(`${n} has missing or unknown fields`), r;
}
function os(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || jT.test(e)) && Pe(`${t} must be a valid nonempty label`), e;
}
function pi(e, t) {
  return (typeof e != "string" || !KT.test(e)) && Pe(`${t} is not a valid ID`), e;
}
function _t(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && Pe("noncanonical base64");
  const r = te(e);
  return (r.length < t || r.length > n || X(r) !== e) && Pe("base64 length or padding is invalid"), r;
}
function qT(e) {
  return MT + le(e);
}
function Nf(e) {
  return ne(new TextEncoder().encode(qT(e)));
}
function Jt(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || Pe("invalid upgrade expiry"), n <= 0) throw new g("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  if (n > 15e4) throw new g("standard_upgrade_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function av(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > Vi) && Pe("upgrade context exceeds its size bound"), zt(e);
    const i = bn(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== Ey) && Pe("unsupported upgrade context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && Pe("upgrade origin or RP does not match this sandbox");
    const o = os(i.expiresAt, "expiresAt", 32), s = Date.parse(o);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(o) || !Number.isFinite(s) || new Date(s).toISOString() !== o) && Pe("upgrade expiry must be an exact UTC millisecond date"), _t(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !FT.test(i.recipientPublicKeySha256)) && Pe("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const a = bn(i.target, ["secretId", "name", "fields"], "target"), c = pi(a.secretId, "target.secretId"), d = os(a.name, "target.name", 256);
    VT.test(d) || Pe("target.name must be a valid vault secret name"), (!Array.isArray(a.fields) || a.fields.length === 0 || a.fields.length > ov) && Pe("target.fields must contain 1 to 128 fields");
    let l = "";
    const u = a.fields.map((y, m) => {
      const b = os(y, `target.fields[${m}]`, 64);
      return sv.test(b) || Pe(`target.fields[${m}] is not a valid field name`), b <= l && Pe("target.fields must be strictly sorted and unique"), l = b, b;
    });
    (!Array.isArray(i.factors) || i.factors.length === 0) && Pe("upgrade factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const h = i.factors.map((y) => {
      const m = bn(y, ["factorId", "credentialId"], "factor"), b = pi(m.factorId, "factorId");
      _t(m.credentialId, 1, 1023);
      const x = m.credentialId;
      return (b <= p || f.has(x)) && Pe("upgrade factors must have unique credentials and sorted unique IDs"), p = b, f.add(x), { factorId: b, credentialId: x };
    }), w = {
      v: 1,
      purpose: Ey,
      challengeId: pi(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: { secretId: c, name: d, fields: u },
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: h
    };
    return new TextEncoder().encode(le(w)).length > Vi && Pe("upgrade context exceeds its UTF-8 size bound"), Jt(w, n), w;
  } catch (r) {
    if (r instanceof g) throw r;
    Pe("upgrade context is not canonical JSON");
  }
}
function WT(e, t, n = Date.now()) {
  const r = bn(e, ["upgradeSessionId", "context", "wrapMeta"], "payload"), i = pi(r.upgradeSessionId, "upgradeSessionId");
  if (typeof r.wrapMeta != "string" || r.wrapMeta.length === 0)
    throw new g("invalid_payload", "wrapMeta must be a non-empty string");
  const o = av(r.context, t, n);
  return { upgradeSessionId: i, context: o, wrapMeta: r.wrapMeta };
}
function GT(e) {
  const t = bn(e, ["upgradeSessionId", "requestId", "wrapMeta", "items"], "payload"), n = pi(t.upgradeSessionId, "upgradeSessionId"), r = pi(t.requestId, "requestId");
  if (typeof t.wrapMeta != "string" || t.wrapMeta.length === 0)
    throw new g("invalid_payload", "wrapMeta must be a non-empty string");
  if (!Array.isArray(t.items) || t.items.length === 0 || t.items.length > ov)
    throw new g("invalid_payload", "items must contain 1 to 128 blind-box entries");
  const i = t.items.map((o, s) => {
    const a = bn(o, ["field", "name", "blindBox"], `items[${s}]`), c = os(a.field, `items[${s}].field`, 64);
    sv.test(c) || Pe(`items[${s}].field is invalid`);
    const d = os(a.name, `items[${s}].name`, 320), l = bn(a.blindBox, ["scheme", "enc", "ct"], `items[${s}].blindBox`);
    if (l.scheme !== uo)
      throw new g("invalid_payload", `items[${s}].blindBox has unsupported scheme`);
    return _t(l.enc, 32, 32), _t(l.ct, 16, 1024 * 1024), {
      field: c,
      name: d,
      blindBox: {
        scheme: uo,
        enc: l.enc,
        ct: l.ct
      }
    };
  });
  return { upgradeSessionId: n, requestId: r, wrapMeta: t.wrapMeta, items: i };
}
function ZT(e) {
  if (e == null) return {};
  if (typeof e != "object" || Array.isArray(e))
    throw new g("invalid_payload", "cancel payload must be an object");
  const t = e, n = Object.keys(t);
  if (n.length === 0) return {};
  if (n.length !== 1 || !Object.hasOwn(t, "upgradeSessionId"))
    throw new g("invalid_payload", "cancel payload has unknown fields");
  return { upgradeSessionId: pi(t.upgradeSessionId, "upgradeSessionId") };
}
function _y(e) {
  const t = bn(e, ["credentialId", "prfSalt"], "prfUnlock");
  return _t(t.credentialId, 1, 1023), _t(t.prfSalt, 16, 128), {
    credentialId: t.credentialId,
    prfSalt: t.prfSalt
  };
}
function Zl(e) {
  return X(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function YT(e) {
  const t = Jt(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new g("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  return {
    challenge: new Uint8Array(Nf(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({
      type: "public-key",
      id: new Uint8Array(_t(r.credentialId, 1, 1023)).buffer
    }))
  };
}
function ss(e, t) {
  try {
    const n = bn(e, ["id", "rawId", "type", "response"], "assertion"), r = _t(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== Zl(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && Pe("assertion does not identify a frozen factor");
    const i = bn(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = _t(i.clientDataJSON, 1, Vi), s = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (s.type !== "webauthn.get" || s.challenge !== Zl(Nf(t)) || s.origin !== t.origin || s.crossOrigin !== void 0 && s.crossOrigin !== !1) && Pe("assertion client data does not bind this upgrade context");
    const a = _t(i.authenticatorData, 37, Vi), c = ne(new TextEncoder().encode(t.rpId));
    return ((a[32] & 5) !== 5 || !a.slice(0, 32).every((d, l) => d === c[l])) && Pe("assertion RP or UP/UV flags are invalid"), _t(i.signature, 1, Vi), i.userHandle !== null && _t(i.userHandle, 0, Vi), Jt(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof g && n.code !== "standard_upgrade_context_invalid" ? n : new g("authorization_result_invalid", "invalid standard upgrade assertion");
  }
}
async function XT(e, t, n) {
  if (t.aborted) throw t.reason;
  if (!n) {
    const a = await navigator.credentials.get({
      publicKey: YT(e),
      signal: t
    });
    if (t.aborted) throw t.reason;
    if (!a) throw new Error("passkey-cancelled");
    return { kind: "assertion", assertion: ss(Oo(a), e) };
  }
  if (!e.factors.some((a) => a.credentialId === n.credentialId))
    throw new g("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
  const r = Jt(e), i = Math.min(12e4, Math.floor(r));
  if (i <= 0) throw new g("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  const o = _t(n.prfSalt, 16, 128), s = await bc(
    [{ credentialId: n.credentialId, prfSalt: o }],
    e.rpId,
    Nf(e),
    t,
    i
  );
  try {
    if (t.aborted) throw t.reason;
    return {
      kind: "standard-upgrade-unlock",
      assertion: ss(s.assertion, e),
      prfOutput: X(s.prfOutput),
      prfSalt: X(s.prfSalt)
    };
  } finally {
    s.prfOutput.fill(0), o.fill(0);
  }
}
function JT(e, t) {
  if (e.length !== t.length) return !1;
  let n = 0;
  for (let r = 0; r < e.length; r += 1) n |= e[r] ^ t[r];
  return n === 0;
}
async function QT(e) {
  const t = { name: e.name, kind: "static" }, n = await li(e.plaintext, e.vmk, t), r = ui(n, e.wrapMeta, t), i = e.transformEnvelopeForTest ? e.transformEnvelopeForTest(r) : r;
  let o;
  try {
    const s = xt(i);
    if (o = await wn(
      s.sealed,
      e.vmk,
      Fr(e.name, s.recordMetadata)
    ), !JT(o, e.plaintext))
      throw new g("upgrade_self_verify_failed", "sealed envelope failed byte-for-byte self-verification");
    return i;
  } catch (s) {
    throw s instanceof g && s.code === "upgrade_self_verify_failed" ? s : new g("upgrade_self_verify_failed", "sealed envelope could not be reopened for self-verification");
  } finally {
    o?.fill(0);
  }
}
function e8() {
  const e = crypto.getRandomValues(new Uint8Array(18));
  return `upg_${Zl(e)}`;
}
function $c(e = "upgrade session cancelled") {
  De && Wn(De, e);
}
function Ms() {
  Kr += 1, $c("vault locked"), Lf("vault locked");
}
async function t8(e = Date.now()) {
  const t = ++Kr;
  $c("upgrade session superseded");
  const n = await wm();
  if (Kr !== t)
    throw n.destroy(), new g("upgrade_session_invalid", "sandbox upgrade session was invalidated during initialization", !0);
  $c("upgrade session superseded");
  const r = e8();
  return De = {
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
function Ds(e, t = Date.now()) {
  if (!De || De.id !== e)
    throw new g("upgrade_session_invalid", "no active sandbox upgrade session matches this id");
  if (t - De.createdAt > DT)
    throw Kr += 1, Wn(De, "upgrade session expired"), new g("upgrade_session_expired", "sandbox upgrade session expired", !0);
  return De;
}
function n8(e, t = Date.now()) {
  return Ds(e, t).controller.signal;
}
async function r8(e, t, n, r = Date.now()) {
  const i = Ds(e, r);
  i.unlockingWrapMeta = t;
  try {
    return await n();
  } finally {
    i.unlockingWrapMeta = null;
  }
}
function Pa(e, t, n = Date.now()) {
  const r = Ds(e, n);
  if (r.authorized !== null)
    throw new g("upgrade_session_used", "this sandbox upgrade session was already authorized");
  if (t.recipientPublicKeySha256 !== r.keypair.publicKeySha256)
    throw new g(
      "upgrade_recipient_key_mismatch",
      "upgrade context recipientPublicKeySha256 does not match this sandbox session key"
    );
}
function i8(e, t, n, r = Date.now()) {
  const i = Ds(e, r);
  if (t.recipientPublicKeySha256 !== i.keypair.publicKeySha256)
    throw new g(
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
async function o8(e) {
  const t = Ds(e.upgradeSessionId, e.now);
  De = null, ko.set(t.id, t);
  try {
    Li(t);
    const n = t.authorized;
    if (!n)
      throw new g("upgrade_session_unauthorized", "sandbox upgrade session has not been authorized");
    if (!Nr(e.wrapMeta, n.wrapMeta))
      throw new g("upgrade_root_mismatch", "vault root does not match the authorized upgrade session");
    if (e.requestId !== n.requestId)
      throw new g("upgrade_request_mismatch", "requestId does not match the authorized upgrade challenge");
    if (e.items.length !== n.fields.length)
      throw new g("upgrade_fields_mismatch", "blind-box item count does not match authorized fields");
    const r = new Set(n.fields), i = /* @__PURE__ */ new Set(), o = /* @__PURE__ */ new Set();
    let s = !1;
    for (const c of e.items) {
      if (!r.has(c.field) || i.has(c.field))
        throw new g("upgrade_fields_mismatch", "blind-box fields do not match the authorized field set");
      i.add(c.field);
      const d = c.name === n.secretName, l = c.name === `${n.secretName}.${c.field}`;
      if (!d && !l)
        throw new g("upgrade_record_name_mismatch", "blind-box record name does not match the authorized secret");
      if (d) {
        if (s)
          throw new g("upgrade_record_name_mismatch", "multiple items claimed the default secret record name");
        s = !0;
      }
      if (o.has(c.name))
        throw new g("upgrade_record_name_mismatch", "duplicate blind-box record name");
      o.add(c.name);
    }
    const a = [];
    for (const c of e.items) {
      Li(t);
      let d;
      try {
        try {
          d = await t.keypair.openRaw(c.blindBox, e.requestId, c.name);
        } catch (u) {
          throw Li(t), u;
        }
        Li(t);
        const l = await QT({
          name: c.name,
          plaintext: d,
          vmk: e.vmk,
          wrapMeta: e.wrapMeta,
          ...e.transformEnvelopeForTest ? { transformEnvelopeForTest: (u) => e.transformEnvelopeForTest(u, c) } : {}
        });
        Li(t), a.push({ field: c.field, name: c.name, envelope: l });
      } finally {
        d?.fill(0);
      }
    }
    return Li(t), { envelopes: a };
  } finally {
    Wn(t, "upgrade session completed");
  }
}
function cv(e) {
  if (e === void 0) {
    Kr += 1, $c("upgrade session cancelled"), Lf("upgrade session cancelled");
    return;
  }
  const t = De && De.id === e ? De : null, n = ko.get(e) ?? null;
  !t && !n || (Kr += 1, t && Wn(t, "upgrade session cancelled"), n && n !== t && Wn(n, "upgrade session cancelled"));
}
const Uc = "vault-passkey-rotate-authorize", s8 = `avibe:vault:passkey-rotate:v1
`, a8 = "vault-passkey-rotate-verify", c8 = `avibe:vault:passkey-rotate-verify:v1
`, d8 = `avibe:vault:passkey-rotate-context:v1
`, l8 = "avibe:vault:passkey-rotate-proof:v1", u8 = "avibe:vault:passkey-rotate-proof-key:v1", dv = 300 * 1e3, lv = 30 * 1e3, Xn = new TextEncoder(), Yt = 65536, Iy = /^[0-9a-f]{64}$/, to = /^[A-Za-z0-9_-]{16,128}$/, Ty = /^[A-Za-z0-9_-]{1,128}$/, Yl = /[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/;
function de(e) {
  throw new g("invalid_payload", e);
}
function Si(e) {
  try {
    return e();
  } catch (t) {
    if (t instanceof g) throw t;
    de("invalid passkey rotation payload");
  }
}
function ge(e, t, n) {
  return (typeof e != "string" || !e.length || e.length > t || Yl.test(e) || n && !n.test(e)) && de("invalid passkey rotation field"), e;
}
function So(e) {
  return (!e || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && de("expected a plain object"), e;
}
function wt(e, t, n = []) {
  const r = So(e);
  return (t.some((i) => !Object.hasOwn(r, i)) || Object.keys(r).some((i) => !t.includes(i) && !n.includes(i))) && de("missing or unexpected rotation fields"), r;
}
function Ks(e, t = Yt) {
  let n = t;
  function r(o, s) {
    if ((s > 16 || --n < 0) && de("rotation JSON exceeds bounds"), typeof o == "string")
      n -= o.length, (n < 0 || Yl.test(o)) && de("invalid rotation string");
    else if (o && typeof o == "object") {
      Array.isArray(o) ? (o.length > n || Object.keys(o).length !== o.length) && de("invalid rotation array") : So(o);
      for (const [a, c] of Object.entries(o))
        n -= a.length, (Yl.test(a) || ["__proto__", "prototype", "constructor"].includes(a)) && de("unsafe rotation field"), r(c, s + 1);
    }
  }
  r(e, 0), zt(e);
  const i = JSON.stringify(e);
  return Xn.encode(i).length > t && de("rotation JSON exceeds byte limit"), JSON.parse(i);
}
function Fs(e) {
  (e.length > Yt || Xn.encode(e).length > Yt) && de("rotation JSON exceeds byte limit");
  const t = So(Ks(JSON.parse(e))), n = (r) => r.replace(/"(?:[^"\\]|\\.)*"/g, "").split(":").length;
  return n(e) !== n(JSON.stringify(t)) && de("duplicate rotation field"), t;
}
function Ge(e, t, n = t) {
  const r = ge(e, Math.ceil(n / 3) * 4), i = te(r);
  return (i.length < t || i.length > n || X(i) !== r) && de("invalid base64 field"), i;
}
function Py(e) {
  return X(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function zf(e) {
  const t = ge(e, 88, /^[a-zA-Z0-9+/_-]+={0,2}$/);
  /[+/]/.test(t) && /[-_]/.test(t) && de("mixed user handle alphabets");
  const n = te(t), r = t.replace(/-/g, "+").replace(/_/g, "/"), i = X(n);
  return (!n.length || n.length > 64 || r !== i && r !== i.replace(/=+$/, "")) && de("invalid user handle"), n;
}
function f8(e) {
  const t = wt(Ks(e), ["daemon"]), { verificationKeys: n } = wt(t.daemon, ["verificationKeys"]);
  (!Array.isArray(n) || !n.length || n.length > 32) && de("invalid daemon keys");
  const r = /* @__PURE__ */ new Set();
  for (const i of n) {
    const o = wt(i, ["alg", "keyId", "publicKey"]), s = ge(o.keyId, 256);
    (o.alg !== "ed25519" || r.has(s)) && de("invalid daemon key"), r.add(s);
    const a = ge(o.publicKey, 66), c = /^(?:0x)?[a-fA-F0-9]{64}$/.test(a) ? Ke(a.replace(/^0x/, "")) : Ge(a, 32), d = ht.Point.fromBytes(c);
    (d.isSmallOrder() || !d.isTorsionFree()) && de("invalid daemon key point");
  }
  return t;
}
function Hc(e, t) {
  const n = dt(Fs(e));
  wt(n, ["v", "copies"], ["rp_id", "vault_user_handle", "root_meta", ...t ? [] : ["scheme"]]), n.scheme !== void 0 && n.scheme !== ps && de("unexpected wrap scheme"), n.copies.length !== 1 && de("rotation requires exactly one VMK copy");
  const r = wt(n.copies[0], ["kind", "kdf", "credential_id", "nonce", "wrapped", "prf_salt"]);
  if ((r.kind !== "passkey" || r.kdf !== "webauthn-prf-hkdf-sha256") && de("unexpected VMK copy"), Ge(r.credential_id, 1, 1023), Ge(r.nonce, 12), Ge(r.wrapped, 48), Ge(r.prf_salt, 32), n.rp_id !== void 0 && ge(n.rp_id, 253), n.vault_user_handle !== void 0 && (t ? zf(n.vault_user_handle) : ge(n.vault_user_handle, 256)), n.root_meta !== void 0) {
    const i = wt(n.root_meta, ["v", "nonce", "ciphertext"]);
    i.v !== 1 && de("invalid root metadata box"), Ge(i.nonce, 12), Ge(i.ciphertext, 16, Yt);
  }
  return n;
}
function Xl(e) {
  return Si(() => {
    const t = dt(Fs(e));
    for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
    return q(ne(Xn.encode(le(t))));
  });
}
function Mf(e) {
  const { daemonSignature: t, ...n } = e;
  return le(n);
}
function uv(e) {
  return ne(Xn.encode(s8 + Mf(e)));
}
function fv(e) {
  return ne(Xn.encode(c8 + Mf(e)));
}
async function pv(e, { rotationId: t, serverNonce: n, newWrapMeta: r }) {
  e.length !== 32 && de("invalid VMK length");
  const i = Si(() => (Fs(r), Hc(Du(r), !0))), o = le({ domain: l8, rotationId: t, serverNonce: n, newWrapMeta: i }), s = await crypto.subtle.importKey("raw", e, "HKDF", !1, ["deriveKey"]), a = await crypto.subtle.deriveKey(
    { name: "HKDF", hash: "SHA-256", salt: new Uint8Array(0), info: Xn.encode(u8) },
    s,
    { name: "HMAC", hash: "SHA-256", length: 256 },
    !1,
    ["sign"]
  );
  return q(new Uint8Array(await crypto.subtle.sign("HMAC", a, Xn.encode(o))));
}
function Df(e, t = Date.now()) {
  if (!Number.isFinite(t) || !Number.isFinite(e) || e <= t)
    throw new g("context_expired", "passkey rotation expired", !0);
}
function Ut(e, t = Date.now(), n = dv) {
  const r = Date.parse(e);
  return Df(r, t), Math.min(n, r - t);
}
function hv(e, t, n, r) {
  const i = wt(Ks(e), [
    "v",
    "purpose",
    "rotationId",
    "challengeId",
    "nonce",
    "expiresAt",
    "rpId",
    "origin",
    "vaultHost",
    "protectedCount",
    "oldRootSha256",
    ...n === Uc ? ["factors"] : ["serverNonce", "newRootSha256", "factor"]
  ], ["daemonSignature"]);
  (i.v !== 1 || i.purpose !== n || ge(i.rpId, 253) !== t.hostname || ge(i.origin, 512) !== t.origin) && de("rotation purpose, version, origin or RP mismatch"), ge(i.vaultHost, 256), ge(i.rotationId, 128, to), ge(i.challengeId, 128, Ty), to.test(ge(i.nonce, 128)) || Ge(i.nonce, 32);
  const o = Date.parse(ge(i.expiresAt, 32));
  if ((!Number.isFinite(o) || new Date(o).toISOString() !== i.expiresAt) && de("invalid rotation expiry"), Df(o, r), (typeof i.protectedCount != "number" || !Number.isSafeInteger(i.protectedCount) || i.protectedCount < 1) && de("rotation requires a protected record"), ge(i.oldRootSha256, 64, Iy), i.daemonSignature !== void 0) {
    const a = wt(i.daemonSignature, ["alg", "keyId", "value"]);
    a.alg !== "ed25519" && de("invalid daemon signature algorithm"), ge(a.keyId, 256), ge(a.value, 130);
  }
  function s(a) {
    const c = wt(a, ["factorId", "credentialId"]);
    return ge(c.factorId, 128, Ty), Ge(c.credentialId, 1, 1023), c.credentialId;
  }
  return n === Uc ? ((!Array.isArray(i.factors) || !i.factors.length || i.factors.length > 32) && de("invalid factor set"), (new Set(i.factors.map(s)).size !== i.factors.length || new Set(i.factors.map((a) => a.factorId)).size !== i.factors.length) && de("duplicate rotation factor")) : (s(i.factor), ge(i.serverNonce, 128, to), ge(i.newRootSha256, 64, Iy) === i.oldRootSha256 && de("rotation requires a different root")), i;
}
function Kf(e, t, n = Date.now()) {
  return Si(() => {
    const r = wt(e, ["context", "wrapMeta"]), i = hv(r.context, t, Uc, n), o = ge(r.wrapMeta, Yt), s = Hc(o, !1);
    return (s.rp_id !== void 0 && s.rp_id !== t.hostname || Xl(o) !== i.oldRootSha256 || !i.factors.some((a) => a.credentialId === s.copies[0].credential_id)) && de("old rotation root mismatch"), { context: i, wrapMeta: o };
  });
}
function yv(e) {
  return Si(() => {
    const t = wt(Ks(e), ["rotationId", "serverNonce", "vaultUserHandle", "authzRegistrationOptions"]);
    return ge(t.rotationId, 128, to), ge(t.serverNonce, 128, to), zf(t.vaultUserHandle), So(t.authzRegistrationOptions), t;
  });
}
function Ff(e, t, n = Date.now()) {
  return Si(() => {
    const r = wt(e, ["context", "stagedNewWrapMeta", "sampleRecord"]), i = hv(r.context, t, a8, n), o = ge(r.stagedNewWrapMeta, Yt), s = Hc(o, !0);
    (s.rp_id !== t.hostname || Xl(o) !== i.newRootSha256 || s.copies[0].credential_id !== i.factor.credentialId) && de("staged rotation root mismatch");
    const a = wt(r.sampleRecord, ["name", "ciphertext", "nonce", "wrap_meta"]), c = {
      name: ge(a.name, 321, /^[A-Za-z_][A-Za-z0-9_]*(?:\.[a-z][a-z0-9_]{0,63})?$/),
      ciphertext: ge(a.ciphertext, 15e5),
      nonce: ge(a.nonce, 16),
      wrap_meta: ge(a.wrap_meta, Yt)
    };
    Ge(c.nonce, 12), Ge(c.ciphertext, 16, 1024 * 1024 + 16);
    const d = Fs(c.wrap_meta), l = xt(c);
    Ge(l.sealed.dek_nonce, 12), Ge(l.sealed.wrapped_dek, 48);
    const u = Hc(l.vmkWrapMeta, !1);
    return (Xl(l.vmkWrapMeta) !== i.oldRootSha256 || u.rp_id && u.rp_id !== t.hostname || u.root_meta && !s.root_meta || u.copies[0].credential_id === i.factor.credentialId || le(d.record_meta) !== le(l.recordMetadata)) && de("invalid rotation sample or root transition"), { context: i, stagedNewWrapMeta: o, sampleRecord: c };
  });
}
function wv(e) {
  return globalThis.location ?? { hostname: e.rpId, origin: e.origin };
}
function gv(e, t, n) {
  try {
    const r = Ks(e, Yt * 4);
    wt(r, ["type", "id", "rawId", "response"]);
    const i = wt(r.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"]), o = Fs(new TextDecoder("utf-8", { fatal: !0 }).decode(Ge(i.clientDataJSON, 1, Yt))), s = t.purpose === Uc ? uv(t) : fv(t), a = Ge(i.authenticatorData, 37, Yt);
    return (r.type !== "public-key" || r.rawId !== n || r.id !== Py(Ge(n, 1, 1023)) || o.type !== "webauthn.get" || o.origin !== t.origin || o.challenge !== Py(s) || (a[32] & 5) !== 5 || !qi(a.subarray(0, 32), ne(Xn.encode(t.rpId)))) && de("rotation assertion binding mismatch"), Ge(i.signature, 1, Yt), i.userHandle !== null && Ge(i.userHandle, 1, 64), r;
  } catch {
    throw new g("authorization_result_invalid", "invalid passkey rotation assertion");
  }
}
async function mv(e, t, n) {
  const r = e.daemonSignature;
  try {
    const i = await fo(t, n);
    if (!i && !r) return null;
    if (i && r && bm({
      rootMetadata: f8(i),
      keyId: r.keyId,
      signature: r.value,
      message: d8 + Mf(e)
    })) return i;
  } catch {
  }
  throw new g("context_signature_invalid", "rotation daemon signature is invalid");
}
let en = null, Ao = 0;
function p8() {
  return Ao;
}
function no(e, t) {
  en === e && (en = null), clearTimeout(e.timer), e.oldVmk?.fill(0), e.oldVmk = null, e.controller.abort(new g("authorization_cancelled", t, !0));
}
function jf(e = "passkey rotation cancelled") {
  ++Ao, en && no(en, e);
}
ed(() => jf("vault lifecycle reset"));
function bv() {
  return en !== null;
}
function Mn(e, t = Date.now()) {
  if (en !== e || e.controller.signal.aborted)
    throw new g("authorization_cancelled", "passkey rotation cancelled", !0);
  if (!Number.isFinite(t) || t >= e.expiresAtMs)
    throw no(e, "passkey rotation expired"), new g("context_expired", "passkey rotation expired", !0);
}
function js(e, t) {
  const n = en;
  if (!n || n.rotationId !== e || n.phase !== "authorized")
    throw new g("rotation_session_invalid", "no matching authorized rotation", !0);
  return Mn(n, t), n;
}
function Vf(e) {
  return js(e).controller.signal;
}
function h8(e, t) {
  return js(e, t).vaultHost;
}
function y8(e, t = Date.now()) {
  const n = js(e, t);
  return Math.max(1, n.expiresAtMs - t);
}
function Jl(e, t) {
  const n = Si(() => zf(t)), r = e.oldVaultUserHandle;
  let i;
  if (r)
    try {
      i = te(r);
    } catch {
    }
  if (r && (r === t || qi(Xn.encode(r), n)) || i && qi(i, n) || e.oldUserId && qi(te(e.oldUserId), n))
    throw new g("rotation_user_handle_reused", "replacement requires a distinct user handle");
}
function nl(e, t) {
  const n = js(e.rotationId, t);
  Jl(n, e.vaultUserHandle);
  const r = e.authzRegistrationOptions, i = Object.hasOwn(r, "webauthn") ? So(r.webauthn) : r;
  Jl(n, ge(So(i.user).id, 88));
}
async function w8(e) {
  if (e.expectedGeneration !== void 0 && e.expectedGeneration !== Ao)
    throw new g("authorization_cancelled", "passkey rotation cancelled", !0);
  const t = e.now ?? Date.now(), { context: n, wrapMeta: r } = Kf(
    { context: e.context, wrapMeta: e.wrapMeta },
    wv(e.context),
    t
  ), i = dt(r), o = i.copies[0].credential_id, s = gv(e.assertion, n, o), a = {
    rotationId: n.rotationId,
    rpId: n.rpId,
    vaultHost: n.vaultHost,
    oldCredentialId: o,
    oldVaultUserHandle: i.vault_user_handle,
    oldUserId: s.response.userHandle,
    oldVmk: null,
    existingRootMeta: null,
    phase: "authorizing",
    controller: new AbortController(),
    expiresAtMs: Math.min(t + dv, Date.parse(n.expiresAt))
  }, c = new Uint8Array(e.prfOutput), d = en;
  ++Ao, en = a, d && no(d, "rotation superseded");
  try {
    Mn(a, e.now), a.timer = setTimeout(() => no(a, "passkey rotation expired"), a.expiresAtMs - (e.now ?? Date.now()));
    const l = await Rs(r, { kind: "passkey", prfOutput: c, prfSalt: e.prfSalt });
    return a.oldVmk = l, Mn(a, e.now), a.existingRootMeta = await mv(n, r, l), Mn(a, e.now), a.phase = "authorized", { rotationId: n.rotationId, challengeId: n.challengeId, assertion: s };
  } catch (l) {
    throw no(a, "rotation authorization failed"), l;
  } finally {
    c.fill(0);
  }
}
async function g8(e) {
  const { rotationId: t, serverNonce: n, vaultUserHandle: r, rpId: i, prfOutput: o, prfSalt: s, now: a } = e, c = en?.phase === "authorized" ? en : null;
  let d;
  try {
    const l = js(t, a);
    l.phase = "creating";
    const u = l.oldVmk;
    Jl(l, r), ge(n, 128, to);
    const f = e.createdCredential.credentialId;
    Si(() => Ge(f, 1, 1023)), (i !== l.rpId || f === l.oldCredentialId) && de("replacement credential or RP mismatch");
    const p = l.existingRootMeta, h = { kind: "passkey", prfOutput: o, prfSalt: s, credentialId: f }, w = await dm(u, [h]);
    Mn(l, a);
    let y = lm(w, { rpId: i, vaultUserHandle: r });
    if (p) {
      const b = await fm(u, p, y);
      Mn(l, a), y = pm(y, b);
      const x = await fo(y, u);
      Mn(l, a), le(x) !== le(p) && de("replacement metadata did not authenticate");
    }
    d = await Rs(y, h), Mn(l, a), qi(d, u) || de("replacement VMK did not authenticate"), d.fill(0);
    const m = await pv(u, { rotationId: t, serverNonce: n, newWrapMeta: y });
    return Mn(l, a), { rotationId: t, newWrapMeta: y, tag1: m };
  } finally {
    c && no(c, "rotation creation finished"), d?.fill(0), o.fill(0);
  }
}
async function m8(e) {
  if (bv())
    throw new g("rotation_fresh_sandbox_required", "verify in a fresh sandbox");
  const t = Ao, { context: n, stagedNewWrapMeta: r, sampleRecord: i } = Ff({
    context: e.context,
    stagedNewWrapMeta: e.stagedNewWrapMeta,
    sampleRecord: e.sampleRecord
  }, wv(e.context), e.now), o = gv(e.assertion, n, n.factor.credentialId), s = () => {
    if (t !== Ao) throw new g("authorization_cancelled", "rotation verification cancelled", !0);
    Df(Date.parse(n.expiresAt), e.now);
  }, a = new Uint8Array(e.prfOutput);
  let c;
  try {
    c = await Rs(r, { kind: "passkey", prfOutput: a, prfSalt: e.prfSalt }), s(), await mv(n, r, c), s();
    const d = xt(i), l = Fr(i.name, d.recordMetadata), u = await ju(d.sealed, c, l);
    try {
      s();
    } finally {
      u.fill(0);
    }
    const { rotationId: f, challengeId: p, serverNonce: h } = n, w = await pv(c, { rotationId: f, serverNonce: h, newWrapMeta: r });
    return s(), { rotationId: f, challengeId: p, assertion: o, tag2: w };
  } finally {
    c?.fill(0), a.fill(0);
  }
}
function Fa(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new g("invalid_payload", "reveal material must be an object");
  return e;
}
function Oa(e) {
  if (typeof e != "string" || e.length === 0) throw new g("invalid_payload", "reveal material requires nonempty strings");
  return e;
}
function Lc(e) {
  return e && typeof e == "object" && (Object.values(e).forEach(Lc), Object.freeze(e)), e;
}
function b8(e) {
  const t = { ciphertext: e.ciphertext, nonce: e.nonce, wrap_meta: e.wrap_meta };
  return zt(t), q(ne(new TextEncoder().encode(le(t))));
}
function vv(e) {
  cf({ context: e.context, expectedPurpose: "reveal", secret: { name: e.material.name, kind: "static" } });
  const t = e.context.release, n = t?.envelopeHash;
  if (!t || t.name !== e.material.name || !n || typeof n != "object" || Array.isArray(n))
    throw new g("invalid_reveal_binding", "reveal approval does not bind this envelope");
  const r = n;
  if (Object.keys(r).length !== 2 || r.alg !== "sha256" || typeof r.digest != "string" || !/^[0-9a-f]{64}$/.test(r.digest) || r.digest !== b8(e.material.envelope))
    throw new g("invalid_reveal_binding", "reveal approval does not bind this envelope");
}
const v8 = /* @__PURE__ */ new Set(["material", "context", "fieldType"]), x8 = /* @__PURE__ */ new Set(["name", "envelope", "kind"]), k8 = /* @__PURE__ */ new Set(["ciphertext", "nonce", "wrap_meta"]);
function rl(e, t, n) {
  for (const r of Object.keys(e))
    if (!t.has(r)) throw new g("invalid_payload", `${n} has unknown fields`);
}
function S8(e) {
  zt(e);
  const t = Fa(structuredClone(e));
  rl(t, v8, "reveal request");
  const n = Fa(t.material);
  if (rl(n, x8, "reveal material"), n.kind !== void 0 && n.kind !== null && n.kind !== "static")
    throw new g("invalid_payload", "reveal material kind must be static");
  const r = Fa(n.envelope);
  rl(r, k8, "reveal envelope");
  let i;
  if (t.fieldType !== void 0) {
    if (t.fieldType !== "secret" && t.fieldType !== "totp")
      throw new g("invalid_payload", "reveal fieldType must be secret or totp");
    i = t.fieldType;
  }
  const o = Lc({
    material: { name: Oa(n.name), envelope: {
      ciphertext: Oa(r.ciphertext),
      nonce: Oa(r.nonce),
      wrap_meta: Oa(r.wrap_meta)
    } },
    context: af(t.context),
    ...i !== void 0 ? { fieldType: i } : {}
  });
  return vv(o), o;
}
const Ql = 128, A8 = /^[A-Za-z_][A-Za-z0-9_]*$/, xv = /^[a-z][a-z0-9_]{0,63}$/;
function E8(e) {
  const t = e.indexOf("."), n = t < 0 ? e : e.slice(0, t), r = t < 0 ? null : e.slice(t + 1);
  if (!A8.test(n) || r !== null && !xv.test(r))
    throw new g("invalid_payload", "reveal record name is invalid");
  return { secret: n, field: r };
}
function _8(e) {
  zt(e);
  const t = Fa(e), n = !Object.hasOwn(t, "items");
  if (!n) {
    for (const c of Object.keys(t))
      if (c !== "items" && c !== "defaultFieldLabel") throw new g("invalid_payload", "reveal request has unknown fields");
  }
  const r = n ? [t] : t.items;
  if (!Array.isArray(r) || r.length < 1 || r.length > Ql)
    throw new g("invalid_payload", `reveal items must hold 1 to ${Ql} fields`);
  const i = n ? void 0 : t.defaultFieldLabel;
  if (i !== void 0 && (typeof i != "string" || !xv.test(i)))
    throw new g("invalid_payload", "reveal defaultFieldLabel is invalid");
  const o = /* @__PURE__ */ new Set();
  let s;
  const a = r.map((c) => {
    const d = S8(c), l = E8(d.material.name);
    if (s !== void 0 && l.secret !== s) throw new g("invalid_payload", "reveal items must belong to one secret");
    if (o.has(d.material.name)) throw new g("invalid_payload", "reveal items must be distinct fields");
    return s = l.secret, o.add(d.material.name), Lc({ ...d, field: l.field });
  });
  return Lc({ secret: s, items: a, ...i !== void 0 ? { defaultFieldLabel: i } : {} });
}
const Oy = 30, By = 6, Ry = 300, I8 = 512, T8 = 4096;
function P8(e) {
  const t = e.trim().toUpperCase();
  if (t === "SHA1" || t === "SHA-1") return "SHA-1";
  if (t === "SHA256" || t === "SHA-256") return "SHA-256";
  if (t === "SHA512" || t === "SHA-512") return "SHA-512";
  throw new Error("unsupported TOTP algorithm");
}
function O8(e) {
  return e >= 65 && e <= 90 ? e - 65 : e >= 97 && e <= 122 ? e - 97 : e >= 50 && e <= 55 ? e - 50 + 26 : -1;
}
function Cy(e) {
  const t = [];
  let n = !1;
  try {
    for (let d = 0; d < e.length; d += 1) {
      const l = e.charCodeAt(d);
      if (l === 32 || l === 45 || l === 9 || l === 13 || l === 10) continue;
      if (l === 61) {
        n = !0;
        continue;
      }
      if (n) throw new Error("invalid Base32 padding");
      const u = O8(l);
      if (u < 0) throw new Error("invalid Base32 character in TOTP secret");
      t.push(u);
    }
    if (t.length === 0) throw new Error("TOTP Base32 secret is empty");
    const r = t.length % 8;
    if (r === 1 || r === 3 || r === 6) throw new Error("invalid Base32 length");
    const i = Math.floor(t.length * 5 / 8);
    if (i === 0) throw new Error("TOTP Base32 secret decoded to zero bytes");
    if (i > I8) throw new Error("TOTP secret exceeds maximum length");
    const o = new Uint8Array(i);
    let s = 0, a = 0, c = 0;
    for (let d = 0; d < t.length; d += 1)
      a = a << 5 | t[d], c += 5, c >= 8 && (c -= 8, o[s++] = a >>> c & 255);
    return o.subarray(0, s);
  } finally {
    t.fill(0);
  }
}
function B8(e) {
  if (e.length > T8) throw new Error("TOTP seed input exceeds maximum length");
  const t = e.trim();
  if (!t) throw new Error("TOTP seed input is empty");
  if (t.slice(0, 10).toLowerCase() === "otpauth://") {
    const n = t.slice(10), r = n.indexOf("?");
    if (r < 0) throw new Error("otpauth URI is missing query parameters");
    if (n.slice(0, r).split("/")[0]?.toLowerCase() !== "totp") throw new Error("only otpauth://totp URIs are supported");
    const o = n.indexOf("#", r + 1), s = o >= 0 ? n.slice(r + 1, o) : n.slice(r + 1), a = new URLSearchParams(s), c = a.get("secret");
    if (!c) throw new Error("otpauth URI is missing secret parameter");
    const d = a.get("algorithm"), l = d && d.trim() ? P8(d) : "SHA-1", u = a.get("digits");
    let f = By;
    if (u !== null && u.trim() !== "") {
      const w = Number(u.trim());
      if (w !== 6 && w !== 8) throw new Error("TOTP digits must be 6 or 8");
      f = w;
    }
    const p = a.get("period");
    let h = Oy;
    if (p !== null && p.trim() !== "") {
      const w = Number(p.trim());
      if (!Number.isInteger(w) || w < 1 || w > Ry)
        throw new Error(`TOTP period must be between 1 and ${Ry} seconds`);
      h = w;
    }
    return {
      secret: Cy(c),
      algorithm: l,
      digits: f,
      period: h
    };
  }
  return {
    secret: Cy(t),
    algorithm: "SHA-1",
    digits: By,
    period: Oy
  };
}
function R8(e) {
  e?.secret.fill(0);
}
function C8(e) {
  const t = Math.floor(e.length / 2);
  return t > 0 ? `${e.slice(0, t)} ${e.slice(t)}` : e;
}
async function il(e, t) {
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
    const d = s[s.length - 1] & 15, l = (s[d] & 127) << 24 | (s[d + 1] & 255) << 16 | (s[d + 2] & 255) << 8 | s[d + 3] & 255, u = 10 ** e.digits, f = String((l >>> 0) % u).padStart(e.digits, "0"), p = e.period - n % e.period;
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
const $8 = "••••••••";
function Ba(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function U8(e) {
  return ct(async (t) => {
    const n = [], r = [], i = [];
    try {
      if (t.aborted) throw Ba(t);
      if (e.abortSignal?.aborted) throw Ba(e.abortSignal);
      const o = e.rows.length === 1, s = e.rows.length > 0 && e.rows.every((b) => b.fieldType === "totp"), a = bo(
        s ? "plaintext.totpTitle" : "plaintext.title",
        Re(e.name),
        s ? "plaintext.totpBody" : "plaintext.body"
      ), c = document.createElement("div");
      c.className = "secret-rows";
      const d = _c();
      d.classList.add("secret-status"), d.setAttribute("role", "status");
      const l = (b) => {
        if (b === null) {
          d.textContent = "";
          return;
        }
        ee(d, b);
      }, u = e.clipboard ?? ((b) => navigator.clipboard.writeText(b)), f = [];
      let p = !1, h = !1;
      const w = /* @__PURE__ */ new Set(), y = (b) => new TextDecoder().decode(b.value);
      for (const b of e.rows) {
        const x = document.createElement("div");
        x.className = "secret-row";
        const S = b.label ?? J("plaintext.valueLabel"), E = document.createElement("span");
        E.className = "secret-row-label", E.textContent = S;
        const $ = document.createElement("div");
        if ($.className = "secret-row-actions", b.fieldType === "totp") {
          const T = document.createElement("div");
          T.className = "secret-row-totp";
          let I = null;
          try {
            I = B8(y(b)), n.push(I);
          } catch {
            I = null;
          } finally {
            b.value.fill(0);
          }
          const k = Rt("plaintext.copy");
          if (k.classList.add("secondary", "secret-row-button"), k.setAttribute("aria-label", J("plaintext.copyRow", { label: S })), I) {
            const v = I, A = document.createElement("span");
            A.className = "secret-row-totp-code";
            const O = document.createElement("span");
            O.className = "secret-row-totp-timer", T.append(A, O);
            let _ = null, P = null, B = null, C = null, L = "", M = -1;
            i.push(() => {
              _ = null, P = null, B = null, C = null;
            });
            const z = (D) => {
              const G = Math.floor(D / v.period);
              return _ && _.counter === G && D < _.expiresAtUnix ? _ : P && P.counter === G && D < P.expiresAtUnix ? (_ = P, P = null, _) : null;
            }, F = (D, G) => {
              if (p) return;
              D.code !== L && (L = D.code, A.textContent = C8(D.code));
              const Z = Math.max(1, D.expiresAtUnix - G);
              Z !== M && (M = Z, O.textContent = J("plaintext.totpCountdown", { seconds: Z }), Z <= 5 ? O.classList.add("secret-row-totp-timer-urgent") : O.classList.remove("secret-row-totp-timer-urgent"));
              const ae = D.counter + 1;
              !P && C !== ae && (C = ae, il(v, D.expiresAtUnix).then(
                (se) => {
                  p || (P = { counter: ae, code: se.code, expiresAtUnix: se.expiresAtUnix });
                },
                () => {
                  C === ae && (C = null);
                }
              ));
            }, j = () => {
              if (p) return;
              const D = Math.floor(Date.now() / 1e3), G = z(D);
              if (G) {
                F(G, D);
                return;
              }
              const Z = Math.floor(D / v.period);
              B !== Z && (B = Z, il(v, D).then((ae) => {
                p || (_ = { counter: Z, code: ae.code, expiresAtUnix: ae.expiresAtUnix }, P = null, C = null, F(_, Math.floor(Date.now() / 1e3)));
              }, () => {
                p || (B === Z && (B = null), A.textContent = "", O.textContent = J("plaintext.totpInvalid"));
              }));
            };
            j(), r.push(setInterval(j, 500));
            let W = !b.prepareCopy;
            f.push({ node: k, reset: () => {
              ee(k, "plaintext.copy"), k.setAttribute("aria-label", J("plaintext.copyRow", { label: S }));
            } }), k.addEventListener("click", () => {
              if (p || h) return;
              h = !0, k.disabled = !0;
              const D = new AbortController();
              w.add(D);
              const G = () => {
                if (!(D.signal.aborted || p)) {
                  b.prepareCopy && (W = !1);
                  for (const ae of f) ae.reset();
                  ee(k, "plaintext.copied"), k.setAttribute("aria-label", J("plaintext.copiedRow", { label: S })), l(null);
                }
              };
              let Z;
              if (b.prepareCopy && !W)
                Z = b.prepareCopy(D.signal).then(() => {
                  D.signal.aborted || p || (W = !0, l(o ? "plaintext.copyReady" : qe("plaintext.copyReadyRow", { label: S })));
                });
              else {
                const ae = z(Math.floor(Date.now() / 1e3));
                ae ? Z = u(ae.code).then(G) : Z = il(v, Math.floor(Date.now() / 1e3)).then((se) => {
                  if (!(D.signal.aborted || p))
                    return u(se.code);
                }).then(G);
              }
              Z.then(
                () => {
                },
                () => {
                  !D.signal.aborted && !p && l("plaintext.copyFailed");
                }
              ).finally(() => {
                w.delete(D), h = !1, p || (k.disabled = !1);
              });
            });
          } else {
            const v = document.createElement("span");
            v.className = "secret-row-totp-invalid", v.textContent = J("plaintext.totpInvalid"), T.append(v), k.disabled = !0;
          }
          $.append(k), x.append(E, T, $), c.append(x);
          continue;
        }
        const H = document.createElement("pre");
        H.className = "secret-row-value plaintext";
        let U = o;
        const R = () => {
          if (H.textContent = "", U) {
            H.textContent = y(b), H.classList.remove("secret-row-hidden");
            return;
          }
          const T = document.createElement("span");
          T.setAttribute("aria-hidden", "true"), T.textContent = $8;
          const I = document.createElement("span");
          I.className = "secret-row-spoken", I.textContent = J("plaintext.hiddenValue"), H.append(T, I), H.classList.add("secret-row-hidden");
        };
        if (R(), !o) {
          const T = Rt("plaintext.show");
          T.classList.add("secondary", "secret-row-button"), T.setAttribute("aria-label", J("plaintext.showRow", { label: S })), T.addEventListener("click", () => {
            p || (U = !U, R(), ee(T, U ? "plaintext.hide" : "plaintext.show"), T.setAttribute("aria-label", J(U ? "plaintext.hideRow" : "plaintext.showRow", { label: S })));
          }), $.append(T);
        }
        const N = Rt("plaintext.copy");
        N.classList.add("secondary", "secret-row-button"), N.setAttribute("aria-label", J("plaintext.copyRow", { label: S }));
        let K = !b.prepareCopy;
        f.push({ node: N, reset: () => {
          ee(N, "plaintext.copy"), N.setAttribute("aria-label", J("plaintext.copyRow", { label: S }));
        } }), N.addEventListener("click", () => {
          if (p || h) return;
          h = !0, N.disabled = !0;
          const T = new AbortController();
          w.add(T), (b.prepareCopy && !K ? b.prepareCopy(T.signal).then(() => {
            T.signal.aborted || p || (K = !0, l(o ? "plaintext.copyReady" : qe("plaintext.copyReadyRow", { label: S })));
          }) : u(y(b)).then(() => {
            if (!(T.signal.aborted || p)) {
              b.prepareCopy && (K = !1);
              for (const k of f) k.reset();
              ee(N, "plaintext.copied"), N.setAttribute("aria-label", J("plaintext.copiedRow", { label: S })), l(null);
            }
          })).then(
            () => {
            },
            () => {
              !T.signal.aborted && !p && l("plaintext.copyFailed");
            }
          ).finally(() => {
            w.delete(T), h = !1, p || (N.disabled = !1);
          });
        }), $.append(N), x.append(E, H, $), c.append(x);
      }
      const m = Rt("common.done");
      oe(a.card, c), oe(a.card, d), oe(a.card, m), await new Promise((b, x) => {
        const S = (H) => {
          if (!p) {
            p = !0;
            for (const U of w) U.abort(new Error("operation-superseded"));
            t.removeEventListener("abort", E), e.abortSignal?.removeEventListener("abort", $), H();
          }
        }, E = () => S(() => x(Ba(t))), $ = () => S(() => x(Ba(e.abortSignal)));
        t.addEventListener("abort", E, { once: !0 }), e.abortSignal?.addEventListener("abort", $, { once: !0 }), m.addEventListener("click", () => S(b), { once: !0 });
      });
    } finally {
      for (const o of r) clearInterval(o);
      for (const o of i) o();
      for (const o of n) R8(o);
      for (const o of e.rows) o.value.fill(0);
      od();
    }
  });
}
function kv(e) {
  const t = dc(e);
  if (t.v !== 1 || !Array.isArray(t.copies) || t.copies.length === 0 || ["record_meta", "dek_nonce", "wrapped_dek"].some((n) => Object.hasOwn(t, n)) || t.scheme !== void 0 && t.scheme !== "machine-aesgcm-v1") throw new Error("protected HD requires an existing base/root wrap");
  for (const n of t.copies) {
    const r = Xt(n);
    if (r.kind !== "passkey" || r.kdf !== "webauthn-prf-hkdf-sha256" || r.credential_id !== void 0 && (typeof r.credential_id != "string" || r.credential_id.length === 0)) throw new Error("invalid protected HD passkey copy");
    ri(r.prf_salt, [32]), ri(r.nonce, [12]), ri(r.wrapped, [48]);
  }
  return e;
}
function $y(e) {
  const t = dc(e);
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return le(t);
}
function Sv(e, t, n) {
  const r = Xt(e);
  yn(r, ["envelope", "accounts", "expectedAccount0"]);
  const i = Xt(r.envelope);
  if (yn(i, ["ciphertext", "nonce", "wrap_meta"]), typeof i.ciphertext != "string" || typeof i.nonce != "string" || typeof i.wrap_meta != "string") throw new Error("invalid protected HD envelope");
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(t)) throw new Error("invalid protected HD name");
  const o = i, s = xt(o);
  if (s.recordMetadata?.kind !== "hd-seed" || $y(o.wrap_meta) !== $y(n)) throw new Error("protected HD result root mismatch");
  const a = bi({ kind: "hd-seed", profile: lo, accounts: r.accounts });
  if (le(a) !== le(s.recordMetadata)) throw new Error("protected HD result table mismatch");
  const c = Xt(r.expectedAccount0);
  yn(c, ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"]);
  const d = Gc(a.accounts[0]);
  if (le(c) !== le(d)) throw new Error("protected HD result account0 mismatch");
  return { envelope: { ...o }, accounts: a.accounts, expectedAccount0: d };
}
async function H8(e) {
  e.assertCurrent(), kv(e.wrapMeta);
  const t = im(e.words, e.passphrase);
  let n, r, i;
  try {
    const o = fs(t.seed);
    e.assertCurrent();
    const s = { kind: "hd-seed", profile: lo, accounts: o }, a = Fr(e.name, s);
    n = FS(t);
    const c = await li(n, e.vmk, a);
    e.assertCurrent();
    const l = { envelope: ui(c, e.wrapMeta, a), accounts: o, expectedAccount0: Gc(o[0]) };
    r = await wn(c, e.vmk, a), e.assertCurrent(), i = tm(r);
    const u = (p, h) => p.length === h.length && p.every((w, y) => w === h[y]);
    if (!u(i.entropy, t.entropy) || !u(i.seed, t.seed) || i.passphraseRequired !== t.passphraseRequired || le(fs(i.seed)) !== le(o)) throw new Error("protected HD creation reopen mismatch");
    const f = Sv(l, e.name, e.wrapMeta);
    return e.assertCurrent(), f;
  } finally {
    n?.fill(0), r?.fill(0), Sl(i), Sl(t);
  }
}
const Av = 21e5;
function Ev(e) {
  try {
    const t = Xt(e);
    if (yn(t, ["name", "mode", "wrapMeta"]), typeof t.name != "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(t.name) || t.mode !== "create" && t.mode !== "import") throw new Error("invalid protected HD name/mode");
    return { name: t.name, mode: t.mode, wrapMeta: kv(t.wrapMeta) };
  } catch {
    throw new g("invalid_payload", "sealHdWallet requires only name, create/import mode and an existing base root");
  }
}
function gi(e) {
  const t = e.deadlineAt - Date.now();
  if (!Number.isSafeInteger(e.deadlineAt) || t <= 0 || t > Av) throw new g("authorization_window_timeout", "protected HD window expired", !0);
  return t;
}
function L8(e) {
  const t = Xt(e);
  if (yn(t, ["kind", "name", "mode", "wrapMeta", "deadlineAt"]), t.kind !== "protected-hd-wallet" || typeof t.deadlineAt != "number") throw new g("invalid_payload", "invalid protected HD window request");
  const r = { ...Ev({ name: t.name, mode: t.mode, wrapMeta: t.wrapMeta }), kind: "protected-hd-wallet", deadlineAt: t.deadlineAt };
  return gi(r), Object.freeze(r);
}
function Nc(e, t) {
  try {
    const n = Xt(e);
    if (yn(n, ["kind", "envelope", "accounts", "expectedAccount0"]), n.kind !== "sealed-hd-wallet") throw new Error("invalid result kind");
    return gi(t), { kind: "sealed-hd-wallet", ...Sv({ envelope: n.envelope, accounts: n.accounts, expectedAccount0: n.expectedAccount0 }, t.name, t.wrapMeta) };
  } catch (n) {
    throw n instanceof g ? n : new g("authorization_result_invalid", "protected HD result is invalid");
  }
}
async function N8(e, t, n) {
  const r = new AbortController(), i = () => t.reason instanceof Error ? t.reason : new g("authorization_cancelled", "protected HD operation cancelled", !0), o = () => r.abort(i());
  t.addEventListener("abort", o, { once: !0 }), t.aborted && o();
  const s = () => {
    if (r.signal.aborted) throw r.signal.reason;
    gi(e);
  };
  let a, c;
  const d = (l) => c ? Promise.reject(new g("authorization_result_invalid", "protected HD wallet is already being sealed")) : (c = (async () => {
    let u, f, p, h = [];
    try {
      s(), h = Kn(e.wrapMeta);
      const w = await yo(h, Ze(), r.signal);
      u = w.prfOutput, f = w.prfSalt, s(), p = await Rs(e.wrapMeta, { kind: "passkey", prfOutput: u, prfSalt: f }), s();
      const y = await H8({ name: e.name, words: l.words, passphrase: l.passphrase, vmk: p, wrapMeta: e.wrapMeta, assertCurrent: s });
      if (s(), le(y.accounts) !== le(l.reviewedAccounts)) throw new g("authorization_result_invalid", "protected HD reviewed account table changed");
      a = Nc({ kind: "sealed-hd-wallet", ...y }, e);
    } finally {
      u?.fill(0), f?.fill(0), p?.fill(0), h.forEach((w) => w.prfSalt.fill(0)), l.words = "", l.passphrase = "", l.reviewedAccounts = [];
    }
  })(), c);
  try {
    if (s(), await n(e, r.signal, d), c && await c, s(), !a) throw new g("authorization_result_invalid", "protected HD wallet was not sealed");
    return Nc(a, e);
  } catch (l) {
    throw r.abort(l), c && await c.catch(() => {
    }), l;
  } finally {
    t.removeEventListener("abort", o);
  }
}
const z8 = [12, 15, 18, 21, 24];
function eu(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean);
}
const M8 = new Set(To);
function D8(e, t = 3) {
  for (let n = Math.min(4, e.length); n >= 1; n -= 1) {
    const r = e.slice(0, n), i = To.filter((o) => o.startsWith(r));
    if (i.length > 0) return i.slice(0, t);
  }
  return [];
}
function Uy(e) {
  const t = eu(e);
  if (t.length === 0) return { ok: !1, reason: "empty" };
  const n = t.findIndex((r) => !M8.has(r));
  return n >= 0 ? { ok: !1, reason: "unknown-word", position: n + 1, word: t[n], suggestions: D8(t[n]) } : z8.includes(t.length) ? zS(t.join(" "), To) ? { ok: !0, words: t } : { ok: !1, reason: "checksum" } : { ok: !1, reason: "count", count: t.length };
}
function K8(e, t = Math.random) {
  const n = /* @__PURE__ */ new Set();
  for (; n.size < 3; ) n.add(1 + Math.floor(t() * e.length));
  const r = [...n].sort((c, d) => c - d), i = new Set(r.map((c) => e[c - 1])), o = new Set(i), s = (c) => {
    const d = c.filter((u) => !o.has(u));
    if (d.length === 0) return null;
    const l = d[Math.floor(t() * d.length)];
    return o.add(l), l;
  }, a = [...new Set(e)];
  return r.map((c) => {
    const d = e[c - 1], l = [];
    for (; l.length < 2; ) l.push(s(a) ?? s(To));
    const u = [d, ...l];
    for (let f = u.length - 1; f > 0; f -= 1) {
      const p = Math.floor(t() * (f + 1));
      [u[f], u[p]] = [u[p], u[f]];
    }
    return { position: c, options: u, answer: d };
  });
}
const Hy = (e, t) => e.every((n) => t[n.position] === n.answer);
async function F8(e, t) {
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
function j8() {
  const e = new Uint32Array(1);
  return crypto.getRandomValues(e), e[0] / 2 ** 32;
}
function V8(e, t = j8) {
  return K8(e, t);
}
function Q(e, t, n) {
  const r = document.createElement(e);
  return r.className = `${t} dynamic`, n !== void 0 && ee(r, n), r;
}
function _v(e) {
  const t = document.createElement(e);
  return t.className = e === "textarea" ? "field textarea" : "field", t.setAttribute("autocomplete", "off"), t.setAttribute("autocapitalize", "off"), t.setAttribute("autocorrect", "off"), t.setAttribute("spellcheck", "false"), t instanceof HTMLInputElement && (t.type = "password"), t;
}
const zc = "http://www.w3.org/2000/svg", q8 = ["M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0", "M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0"], W8 = [
  "M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49",
  "M14.084 14.158a3 3 0 0 1-4.242-4.242",
  "M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143",
  "m2 2 20 20"
];
function G8(e) {
  const t = document.createElementNS(zc, "svg"), n = {
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "2",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true"
  };
  for (const [r, i] of Object.entries(n)) t.setAttribute(r, i);
  for (const r of e ? W8 : q8) {
    const i = document.createElementNS(zc, "path");
    i.setAttribute("d", r), t.append(i);
  }
  return t;
}
function Z8(e) {
  const t = document.createElementNS(zc, "svg");
  for (const [r, i] of Object.entries({ viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round" })) t.setAttribute(r, i);
  const n = document.createElementNS(zc, "path");
  return n.setAttribute("d", e ? "m6 9 6 6 6-6" : "m9 18 6-6-6-6"), t.append(n), t;
}
let Y8 = 0;
function ol(e) {
  const t = Q("div", "hd-field"), n = `hd-passphrase-${++Y8}`, r = Q("label", "hd-field-label", e);
  r.htmlFor = n;
  const i = Q("div", "hd-secret-row"), o = _v("input");
  o.id = n;
  const s = document.createElement("button");
  s.type = "button", s.className = "hd-reveal", s.setAttribute("aria-controls", n);
  const a = Q("span", "hd-reveal-label"), c = (d) => {
    o.type = d ? "text" : "password", s.setAttribute("aria-pressed", String(d)), ee(a, d ? "hd.hideValue" : "hd.showValue"), s.textContent = "", s.append(G8(d), a);
  };
  return s.addEventListener("click", () => c(o.type === "password")), c(!1), i.append(o, s), t.append(r, i), { wrap: t, input: o, toggle: s, hide: () => c(!1) };
}
function X8(e, t, n) {
  return t === "" || !n && t.length < e.length ? "hint" : e === t ? "match" : "mismatch";
}
function Ni(e, ...t) {
  const n = Q("div", `hd-notice hd-notice-${e}`);
  return n.setAttribute("role", e === "error" ? "alert" : "note"), t.forEach((r, i) => n.append(Q("span", i === 0 && t.length > 1 ? "hd-notice-lead" : "hd-notice-text", r))), n;
}
function sl(e) {
  const t = Q("ol", "hd-stepper");
  return Iv(t, "hd.stepsLabel"), ["hd.stepSetup", "hd.stepBackup", "hd.stepCheck"].forEach((n, r) => {
    const i = r + 1, o = document.createElement("li");
    o.className = i < e ? "done" : i === e ? "current" : "", i === e && o.setAttribute("aria-current", "step");
    const s = document.createElement("span");
    s.className = "hd-step-dot", s.textContent = i < e ? "✓" : String(i);
    const a = document.createElement("span");
    a.className = "hd-step-name", ee(a, n), o.append(s, a), t.append(o);
  }), t;
}
function Iv(e, t) {
  const n = document.createElement("span");
  ee(n, t), e.setAttribute("aria-label", n.textContent ?? "");
}
function Ly(e, t, n) {
  const r = Q("div", "hd-fold"), i = document.createElement("button");
  i.type = "button", i.className = "hd-fold-header";
  const o = Q("span", "hd-fold-chevron");
  o.setAttribute("aria-hidden", "true");
  const s = Q("span", "hd-fold-title", e), a = Q("span", "hd-fold-hint");
  i.append(o, s, a);
  const c = Q("div", "hd-fold-body"), d = () => {
    i.setAttribute("aria-expanded", String(n)), o.textContent = "", o.append(Z8(n)), c.hidden = !n, a.hidden = n, ee(a, n ? Re("") : t());
  };
  return i.addEventListener("click", () => {
    n = !n, d();
  }), d(), r.append(i, c), { wrap: r, body: c, refresh: d };
}
function Ny(e, t = {}) {
  const n = Q("ol", "hd-words");
  return Iv(n, "hd.stepBackup"), t.hidden && (n.classList.add("hd-words-hidden"), n.setAttribute("aria-hidden", "true")), e.forEach((r, i) => {
    const o = document.createElement("li");
    t.bad === i && (o.className = "bad");
    const s = document.createElement("span");
    s.className = "hd-word-index", s.textContent = String(i + 1);
    const a = document.createElement("span");
    t.hidden ? ee(a, "hd.hiddenWord") : a.textContent = r, o.append(s, a), n.append(o);
  }), n;
}
function J8(e) {
  const t = Gc(e), n = Q("div", "hd-addresses"), r = [
    ["hd.reviewEvm", t.eth],
    ["hd.reviewBitcoin", t.btc_taproot],
    ["hd.reviewSolana", t.solana]
  ];
  for (const [i, o] of r) {
    const s = document.createElement("div");
    s.className = "hd-address";
    const a = document.createElement("span");
    a.className = "hd-address-label", ee(a, i);
    const c = document.createElement("span");
    c.className = "hd-address-value", c.textContent = o, s.append(a, c), n.append(s);
  }
  return n;
}
function zy(e, t) {
  const n = im(e, t);
  try {
    return fs(n.seed);
  } finally {
    Sl(n);
  }
}
const Q8 = 250, eP = (e, t, n) => new Promise((r, i) => {
  const o = [];
  let s = [], a = "", c = "", d = "", l = [], u = {}, f = [], p = !1, h = !1, w = 0;
  const y = () => {
    for (const _ of o.splice(0)) _();
  }, m = (_, P) => (y(), w += 1, bo(_, P)), b = (_) => {
    if (!p) {
      p = !0, t.removeEventListener("abort", x), y(), s = [], a = "", c = "", d = "";
      for (const P of l)
        P.answer = "", P.options.fill("");
      l = [], u = {}, f = [], od(), _();
    }
  }, x = () => b(() => i(t.reason instanceof Error ? t.reason : new Error("operation-cancelled")));
  if (t.aborted) {
    x();
    return;
  }
  t.addEventListener("abort", x, { once: !0 });
  const S = "hd.title", E = Re(e.name), $ = (_, P, B = !1, C = !1) => {
    const L = w;
    _.addEventListener("click", () => {
      if (!(p || L !== w || h && !C))
        try {
          P();
        } catch (M) {
          b(() => i(M));
        }
    }, { once: B });
  }, H = (_, P, B = "input") => {
    const C = w;
    _.addEventListener(B, (L) => {
      if (!(p || C !== w || h))
        try {
          P(L);
        } catch (M) {
          b(() => i(M));
        }
    });
  }, U = (_) => {
    const P = Rt(_);
    return P.classList.add("secondary"), P;
  }, R = () => {
    const _ = U("common.cancel");
    return $(_, () => b(() => i(new Error("operation-cancelled"))), !0, !0), _;
  }, N = (_) => {
    o.push(() => {
      _.value = "";
    });
  }, K = (_) => {
    o.push(() => {
      _.textContent = "";
    });
  }, T = (_, P, B, C) => {
    if (h) return;
    h = !0;
    for (const M of ["input", "textarea", "button"])
      _.querySelectorAll(M).forEach((z) => {
        z !== P && (z.disabled = !0);
      });
    ee(B, "hd.working"), n(C).then(() => b(r), (M) => b(() => i(M)));
  }, I = () => {
    const _ = () => !!(a || c);
    let P = !1;
    const B = () => X8(a, c, P), C = () => {
      const D = B();
      return D === "mismatch" ? "hd.passphraseMismatch" : D === "match" ? "hd.passphraseMatch" : a !== c ? "hd.passphraseConfirmPending" : "hd.passphraseHint";
    }, L = Ly("hd.passphraseTitle", () => a !== c ? C() : _() ? "hd.passphraseSet" : "hd.passphraseFolded", _()), M = ol("hd.passphraseLabel"), z = ol("hd.passphraseAgain");
    M.input.value = a, z.input.value = c;
    for (const D of [M, z])
      N(D.input), o.push(D.hide);
    const F = Q("p", "hd-hint"), j = () => {
      c === "" && (P = !1);
      const D = B() === "mismatch";
      F.className = `hd-hint dynamic${D ? " hd-error" : B() === "match" ? " hd-ok" : ""}`, F.setAttribute("role", D ? "alert" : "status"), z.input.setAttribute("aria-invalid", String(D)), ee(F, C());
    }, W = () => {
      P = !0, j();
    };
    return H(z.input, W, "blur"), H(z.input, (D) => {
      D.key === "Enter" && W();
    }, "keydown"), $(z.toggle, W), H(z.input, () => {
      P = !1, j();
    }, "focus"), L.body.append(Q("p", "hd-hint", "hd.passphraseBody"), M.wrap, z.wrap, F), { wrap: L.wrap, fields: [M, z], refresh: j };
  }, k = () => {
    const _ = m(S, E);
    oe(_.card, sl(1)), oe(_.card, Q("p", "hd-hint", "hd.generateHint"));
    const P = I(), B = Rt("hd.generateCta"), C = () => {
      a = P.fields[0].input.value, c = P.fields[1].input.value, P.refresh(), B.disabled = a !== c;
    };
    P.fields.forEach((L) => H(L.input, C)), P.refresh(), B.disabled = a !== c, $(B, () => {
      if (a === c) {
        if (s.length === 0) {
          const L = new Uint8Array(16);
          try {
            crypto.getRandomValues(L), s = VS(L).split(" ");
          } finally {
            L.fill(0);
          }
        }
        l.length === 0 && (l = V8(s)), v();
      }
    }), oe(_.card, P.wrap), oe(_.card, B), oe(_.card, R());
  }, v = () => {
    const _ = m(S, E);
    oe(_.card, sl(2)), oe(_.card, Q("p", "hd-step-title", qe("hd.backupTitle", { count: s.length }))), oe(_.card, Q("p", "hd-hint", "hd.backupBody"));
    const P = Q("div", "hd-backup");
    K(P);
    let B = !1;
    const C = (z) => {
      P.textContent = "";
      const F = Q("div", "hd-words-frame");
      if (F.append(Ny(s, { hidden: z })), z) {
        const Z = Q("div", "hd-reveal-overlay"), ae = U(qe("hd.backupShow", { count: s.length }));
        ae.classList.add("hd-inline"), $(ae, () => C(!1)), Z.append(ae, Q("span", "hd-reveal-note", "hd.backupScreen")), F.append(Z), P.append(F);
        return;
      }
      const j = Q("div", "hd-word-tools"), W = U(B ? "hd.backupCopied" : "hd.backupCopy");
      W.classList.add("hd-inline");
      const D = w;
      $(W, () => {
        F8(s.join(" "), () => !p && D === w).then((Z) => {
          !Z || p || D !== w || (B = !0, ee(W, "hd.backupCopied"));
        }, () => {
        });
      });
      const G = U("hd.backupHide");
      G.classList.add("hd-inline"), $(G, () => C(!0)), j.append(W, G, Q("span", "hd-hint", "hd.backupClipboard")), P.append(F, j);
    };
    C(!0), oe(_.card, P), a && oe(_.card, Ni("warning", "hd.passphraseBackupReminder")), oe(_.card, Ni("note", "hd.backupAgentNote"));
    const L = U("hd.back");
    $(L, () => {
      u = {}, k();
    }, !0);
    const M = Rt("hd.backupDone");
    $(M, () => A(), !0), oe(_.card, M), oe(_.card, L), oe(_.card, R());
  }, A = () => {
    const _ = m(S, E);
    f = zy(s.join(" "), a), oe(_.card, sl(3)), oe(_.card, Q("p", "hd-step-title", "hd.checkTitle")), oe(_.card, Q("p", "hd-hint", "hd.checkBody"));
    const P = Q("div", "hd-problem"), B = Rt("hd.createCta");
    B.classList.add("hd-gated");
    const C = () => {
      const F = l.find((j) => u[j.position] && u[j.position] !== j.answer);
      P.textContent = "", F && P.append(Ni("error", qe("hd.checkWrong", { position: F.position }), qe("hd.checkWrongHint", { position: F.position }))), B.disabled = h || !Hy(l, u);
    };
    for (const F of l) {
      const j = Q("div", "hd-quiz");
      j.setAttribute("role", "radiogroup");
      const W = Q("span", "hd-field-label", qe("hd.checkWord", { position: F.position }));
      W.id = `hd-quiz-${F.position}`, j.setAttribute("aria-labelledby", W.id), j.append(W);
      const D = F.options.map((G) => {
        const Z = document.createElement("button");
        return Z.type = "button", Z.className = "hd-option", Z.setAttribute("role", "radio"), Z.setAttribute("aria-checked", "false"), Z.textContent = G, $(Z, () => {
          u = { ...u, [F.position]: G }, D.forEach((ae) => {
            const se = ae === Z;
            ae.setAttribute("aria-checked", String(se)), ae.classList.remove("selected", "wrong"), se && ae.classList.add(G === F.answer ? "selected" : "wrong");
          }), C();
        }), Z;
      });
      j.append(...D), K(j), oe(_.card, j);
    }
    C();
    const L = _c(), M = U("hd.checkAgain"), z = R();
    $(M, () => {
      u = {}, f = [], v();
    }, !0), $(B, () => {
      B.disabled || !Hy(l, u) || T(_.card, z, L, { words: s.join(" "), passphrase: a, reviewedAccounts: f });
    }), oe(_.card, P), oe(_.card, Q("p", "hd-hint", "hd.passkeyNote")), oe(_.card, L), oe(_.card, B), oe(_.card, M), oe(_.card, z);
  }, O = () => {
    const _ = m(S, E);
    oe(_.card, Q("p", "hd-hint", "hd.importHint"));
    const P = Q("label", "hd-field"), B = Q("span", "hd-field-label", "hd.importLabel"), C = _v("textarea");
    C.rows = 3;
    const L = document.createElement("span");
    ee(L, "hd.importPlaceholder"), C.placeholder = L.textContent ?? "", C.value = d, N(C), P.append(B, C);
    const M = Q("div", "hd-import-words"), z = Q("div", "hd-import-verdict"), F = Q("div", "hd-import-passphrase"), j = Q("div", "hd-preview");
    for (const Ne of [M, z, j]) K(Ne);
    const W = Ly("hd.importPassphrase", () => "hd.importPassphraseFolded", !!a), D = ol("hd.passphraseLabel");
    D.input.value = a, N(D.input), o.push(D.hide), W.body.append(D.wrap, Q("p", "hd-hint", "hd.importPassphraseHint")), F.append(W.wrap);
    const G = _c(), Z = Rt("hd.importCta"), ae = R();
    Z.classList.add("hd-gated");
    let se = Uy(d), $e = null, gt, tr = 0;
    o.push(() => {
      gt !== void 0 && clearTimeout(gt), gt = void 0, tr += 1, $e = null;
    });
    const Ai = () => se.ok ? { words: rm(se.words.join(" ")), passphrase: a } : null, Kv = () => {
      z.textContent = "";
      const Ne = eu(d);
      if (M.textContent = "", Ne.length > 0 ? M.append(Ny(Ne, { bad: !se.ok && se.reason === "unknown-word" ? se.position - 1 : void 0 })) : M.append(Q("p", "hd-hint", "hd.importLocal")), se.ok)
        z.append(Q("p", "hd-hint hd-ok", qe("hd.importOk", { count: se.words.length })));
      else if (se.reason === "unknown-word") {
        const nr = Ni(
          "error",
          qe("hd.importUnknown", { position: se.position, word: se.word }),
          ...se.suggestions[0] ? [qe("hd.importDidYouMean", { word: se.suggestions[0] })] : []
        );
        if (se.suggestions.length > 0) {
          const rr = Q("div", "hd-suggestions"), Co = se.position;
          for (const Qf of se.suggestions) {
            const wd = U(qe("hd.importUse", { word: Qf }));
            wd.classList.add("hd-inline"), $(wd, () => {
              d = eu(d).map((Fv, jv) => jv === Co - 1 ? Qf : Fv).join(" "), C.value = d, yd();
            }), rr.append(wd);
          }
          nr.append(rr);
        }
        z.append(nr);
      } else se.reason === "checksum" ? z.append(Ni("error", qe("hd.importChecksum", { count: Ne.length }), "hd.importChecksumHint")) : se.reason === "count" && z.append(Ni("error", qe("hd.importCount", { count: se.count })));
      F.hidden = !se.ok;
    }, Xf = () => {
      j.textContent = "";
      const Ne = Ai();
      if (Z.disabled = h || !$e || !Ne || $e.words !== Ne.words || $e.passphrase !== Ne.passphrase, !$e || Z.disabled) return;
      const nr = Q("div", "hd-preview-box"), rr = Q("p", "hd-preview-title");
      rr.append(Q("span", "hd-account-index", qe("hd.accountIndex", { account: 0 })), Q("span", "", "hd.importPreviewTitle")), nr.append(rr, J8($e.accounts[0]), Q("p", "hd-hint", "hd.btcTaprootInfo"), Q("p", "hd-hint", "hd.importPreviewHint")), j.append(nr);
    }, Jf = () => {
      gt !== void 0 && clearTimeout(gt), gt = void 0, $e = null, tr += 1, Xf();
      const Ne = Ai();
      if (!Ne) return;
      const nr = tr, rr = w;
      gt = setTimeout(() => {
        if (gt = void 0, !(p || rr !== w || nr !== tr))
          try {
            const Co = zy(Ne.words, Ne.passphrase);
            if (p || rr !== w || nr !== tr) return;
            $e = { ...Ne, accounts: Co }, Xf();
          } catch (Co) {
            b(() => i(Co));
          }
      }, Q8);
    }, yd = () => {
      se = Uy(d), Kv(), Jf();
    };
    H(C, () => {
      d = C.value, yd();
    }), H(D.input, () => {
      a = D.input.value, Jf();
    }), $(Z, () => {
      const Ne = Ai();
      Z.disabled || !Ne || !$e || $e.words !== Ne.words || $e.passphrase !== Ne.passphrase || T(_.card, ae, G, { words: Ne.words, passphrase: Ne.passphrase, reviewedAccounts: $e.accounts });
    }), yd(), oe(_.card, P), oe(_.card, M), oe(_.card, z), oe(_.card, F), oe(_.card, j), oe(_.card, Q("p", "hd-hint", "hd.passkeyNote")), oe(_.card, G), oe(_.card, Z), oe(_.card, ae);
  };
  try {
    e.mode === "create" ? k() : O();
  } catch (_) {
    b(() => i(_));
  }
}), Tv = `avibe-vault-setup:v1:${Ee.buildHash}:`, tP = `avibe-vault-setup-result:${Ee.buildHash}:`, nP = `avibe-vault-setup-error:${Ee.buildHash}:`, rP = 300 * 1e3, Un = 300 * 1e3, My = 30 * 1e3, iP = 8 * 1e3, oP = 5 * 1e3, sP = 1500, ye = new Gv();
let Dy = !1;
function aP(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return (t.locale === "en" || t.locale === "zh") && (t.theme === "light" || t.theme === "dark");
}
function Pv(e) {
  if (!aP(e))
    throw new g("invalid_payload", "appearance must include locale and theme");
  return e;
}
function cP(e) {
  return e == null ? null : Pv(e);
}
function ud(e) {
  const t = lE(e.locale);
  document.documentElement.setAttribute("data-theme", e.theme), t && hE();
}
function Ov() {
  const e = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
  return { locale: uE(), theme: e };
}
function Sn(e) {
  if (typeof e != "object" || e === null)
    throw new g("invalid_payload", "request payload must be an object");
  return e;
}
function Bv(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new g("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function be(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new g("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function qf(e, t) {
  if (typeof e != "object" || e === null) throw new g("invalid_payload", `${t} must be an object`);
  return e;
}
function dP(e) {
  const t = qf(e, "envelope");
  return {
    ciphertext: be(t.ciphertext, "envelope.ciphertext"),
    nonce: be(t.nonce, "envelope.nonce"),
    wrap_meta: be(t.wrap_meta, "envelope.wrap_meta")
  };
}
function lP(e) {
  const t = qf(e, "material");
  return { name: be(t.name, "material.name"), envelope: dP(t.envelope) };
}
function uP(e) {
  const t = e == null ? {} : Sn(e);
  return { wrapMeta: Bv(t.wrapMeta, "wrapMeta") };
}
function Rv(e) {
  const t = Sn(e), n = !!t.existingProtectedVault;
  if (n && t.rootMetadata !== void 0)
    throw new g("invalid_payload", "vault root metadata cannot be replaced during setup");
  const r = t.registrationSurface;
  if (r !== void 0 && r !== "top-level")
    throw new g("invalid_payload", "invalid setup registration surface");
  return {
    vaultUserHandle: be(t.vaultUserHandle, "vaultUserHandle"),
    displayName: be(t.displayName, "displayName"),
    existingProtectedVault: n,
    ...r === "top-level" ? { registrationSurface: r } : {},
    authzCreationOptions: t.authzCreationOptions,
    ...t.rootMetadata !== void 0 ? { rootMetadata: t.rootMetadata } : {},
    ...t.policy !== void 0 ? { policy: Yu(t.policy) } : {}
  };
}
function fP(e) {
  const t = Sn(e);
  return {
    wrapMeta: be(t.wrapMeta, "wrapMeta"),
    ...t.policy !== void 0 ? { policy: Yu(t.policy) } : {}
  };
}
function pP(e) {
  const t = Sn(e);
  if (!Array.isArray(t.items) || t.items.length === 0)
    throw new g("invalid_payload", "approveRelease requires a non-empty items array");
  return { items: t.items.map((n) => vT(n, lP)) };
}
function hP(e) {
  const t = Sn(e);
  if (t.operation !== "delete_secret") throw new g("invalid_payload", "deleteAuthzAssertion only supports delete_secret");
  return {
    challengeId: be(t.challengeId, "challengeId"),
    operation: "delete_secret",
    secretName: be(t.secretName, "secretName"),
    webauthn: t.webauthn
  };
}
function Cv() {
  if (typeof crypto.randomUUID == "function") return crypto.randomUUID();
  const e = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(e, (t) => t.toString(16).padStart(2, "0")).join("");
}
async function Ky(e) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(e)));
}
function yP(e) {
  return new Promise((t, n) => {
    const r = () => {
      n(Ce(e));
    };
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function wP(e) {
  for (const t of e)
    if (t.aborted) return Ce(t);
  return new Error("operation-superseded");
}
function An(e) {
  const t = new AbortController(), n = [], r = (i) => {
    t.signal.aborted || t.abort(Ce(i));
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
async function Fy(e) {
  const t = An(e.abortSignals);
  try {
    await Promise.race([
      iE(Kn(e.wrapMeta), Ze(), e.challenge, t.signal).catch((n) => {
        throw t.signal.aborted ? wP(e.abortSignals) : n;
      }),
      ...e.abortSignals.map((n) => yP(n))
    ]);
  } finally {
    t.cleanup();
  }
}
async function fd(e) {
  await ct(async (t) => {
    const n = async (o, s) => {
      const a = An([t, ...e.abortSignal ? [e.abortSignal] : []]);
      try {
        const c = await Nt(
          {
            prompt: jy(e),
            wrapMeta: e.wrapMeta,
            passkey: e.passkey
          },
          a.signal,
          o,
          { onKeepOpen: e.keepOpen, knownTarget: s }
        );
        if (e.passkey === "unlock") {
          if (c.kind !== "unlock") throw new Error("authorization unlock result is missing");
          await Us({
            wrapMeta: e.wrapMeta,
            currentRpId: Ze(),
            assertion: {
              prfOutput: te(c.prfOutput),
              prfSalt: te(c.prfSalt)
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
        if (!Wf(o)) throw o;
      }
    const i = e.authorizationWindow?.();
    if (i) {
      await n(i);
      return;
    }
    await ze(J0(jy(e), "common.continue"), t, void 0, n);
  });
}
function jy(e) {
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
function gP(e) {
  if ("kind" in e && e.kind === "protected-display")
    return {
      ...e,
      rows: e.rows.map(({ copyChallenge: n, ...r }) => ({ ...r, ...n ? { copyChallenge: X(n) } : {} }))
    };
  if ("kind" in e) return e;
  const t = dT(e.prompt);
  return E0(t), { ...e, prompt: t };
}
function mP(e) {
  const t = Sn(e);
  if (!t) throw new g("invalid_payload", "authorization request must be an object");
  if (t.kind === "protected-hd-wallet") return L8(t);
  if (t.kind === "protected-display") {
    for (const r of Object.keys(t))
      if (!["kind", "name", "rows", "wrapMeta", "notAfter"].includes(r)) throw new g("invalid_payload", "display request has unknown fields");
    if (!Array.isArray(t.rows) || t.rows.length < 1 || t.rows.length > Ql)
      throw new g("invalid_payload", "display rows are invalid");
    if (t.notAfter !== void 0 && (typeof t.notAfter != "number" || !Number.isFinite(t.notAfter)))
      throw new g("invalid_payload", "display notAfter is invalid");
    return {
      kind: "protected-display",
      name: be(t.name, "name"),
      wrapMeta: be(t.wrapMeta, "wrapMeta"),
      ...t.notAfter !== void 0 ? { notAfter: t.notAfter } : {},
      rows: t.rows.map((r) => {
        const i = qf(r, "row");
        for (const o of Object.keys(i))
          if (!["label", "value", "fieldType", "copyChallenge"].includes(o)) throw new g("invalid_payload", "display row has unknown fields");
        if (typeof i.value != "string") throw new g("invalid_payload", "display value must be a string");
        if (i.fieldType !== void 0 && i.fieldType !== "secret" && i.fieldType !== "totp")
          throw new g("invalid_payload", "display fieldType must be secret or totp");
        return {
          ...i.label !== void 0 ? { label: be(i.label, "row.label") } : {},
          value: i.value,
          ...i.fieldType !== void 0 ? { fieldType: i.fieldType } : {},
          ...i.copyChallenge !== void 0 ? { copyChallenge: te(be(i.copyChallenge, "row.copyChallenge")) } : {}
        };
      })
    };
  }
  if (t.kind === "signing-policy-downgrade") {
    if (Object.keys(t).length !== 2 || !Object.hasOwn(t, "context"))
      throw new g("invalid_payload", "policy authorization request has unknown fields");
    return {
      kind: "signing-policy-downgrade",
      context: nv(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      })
    };
  }
  if (t.kind === "standard-reveal") {
    if (Object.keys(t).length !== 2 || !Object.hasOwn(t, "context"))
      throw new g("invalid_payload", "standard reveal authorization request has unknown fields");
    return {
      kind: "standard-reveal",
      context: iv(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      })
    };
  }
  if (t.kind === "standard-upgrade") {
    const r = Object.hasOwn(t, "prfUnlock") ? ["kind", "context", "prfUnlock"] : ["kind", "context"];
    if (Object.keys(t).length !== r.length || !r.every((i) => Object.hasOwn(t, i)))
      throw new g("invalid_payload", "standard upgrade authorization request has unknown fields");
    return {
      kind: "standard-upgrade",
      context: av(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      }),
      ...Object.hasOwn(t, "prfUnlock") ? { prfUnlock: _y(t.prfUnlock) } : {}
    };
  }
  if (t.kind === "standard-upgrade-key") {
    const r = Object.hasOwn(t, "prfUnlock") ? ["kind", "context", "prfUnlock"] : ["kind", "context"];
    if (Object.keys(t).length !== r.length || !r.every((i) => Object.hasOwn(t, i)))
      throw new g("invalid_payload", "standard upgrade key authorization request has unknown fields");
    return {
      kind: "standard-upgrade-key",
      context: ab(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      }),
      ...Object.hasOwn(t, "prfUnlock") ? { prfUnlock: _y(t.prfUnlock) } : {}
    };
  }
  if (t.kind === "standard-upgrade-key-verify") {
    if (Object.keys(t).length !== 3 || !Object.hasOwn(t, "context") || !Object.hasOwn(t, "stagedEnvelope"))
      throw new g("invalid_payload", "standard upgrade key verify request has unknown fields");
    const r = cb(
      { context: t.context, stagedEnvelope: t.stagedEnvelope },
      { origin: window.location.origin, hostname: window.location.hostname }
    );
    return {
      kind: "standard-upgrade-key-verify",
      context: r.context,
      stagedEnvelope: r.stagedEnvelope
    };
  }
  if (t.kind === "passkey-rotate-authorize") {
    const r = Object.hasOwn(t, "keepOpen") ? ["kind", "context", "wrapMeta", "keepOpen"] : ["kind", "context", "wrapMeta"];
    if (Object.keys(t).length !== r.length || !r.every((o) => Object.hasOwn(t, o)))
      throw new g("invalid_payload", "passkey rotate authorize request has unknown fields");
    if (t.keepOpen !== void 0 && t.keepOpen !== !0)
      throw new g("invalid_payload", "passkey rotate keepOpen is invalid");
    const i = Kf(
      { context: t.context, wrapMeta: t.wrapMeta },
      { origin: window.location.origin, hostname: window.location.hostname }
    );
    return {
      kind: "passkey-rotate-authorize",
      context: i.context,
      wrapMeta: i.wrapMeta,
      ...t.keepOpen === !0 ? { keepOpen: !0 } : {}
    };
  }
  if (t.kind === "passkey-rotate-create") {
    const r = ["kind", "rotationId", "vaultHost", "vaultUserHandle", "authzRegistrationOptions", "expiresAtMs"];
    if (Object.keys(t).length !== r.length || !r.every((s) => Object.hasOwn(t, s)))
      throw new g("invalid_payload", "passkey rotate create request has unknown fields");
    const i = be(t.vaultHost, "vaultHost");
    if (i.length > 256 || /[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/.test(i))
      throw new g("invalid_payload", "vaultHost is invalid");
    if (typeof t.expiresAtMs != "number" || !Number.isFinite(t.expiresAtMs))
      throw new g("invalid_payload", "expiresAtMs is invalid");
    if (t.expiresAtMs <= Date.now())
      throw new g("context_expired", "passkey rotation expired", !0);
    const o = yv({
      rotationId: t.rotationId,
      serverNonce: "0".repeat(32),
      vaultUserHandle: t.vaultUserHandle,
      authzRegistrationOptions: t.authzRegistrationOptions
    });
    try {
      tf({
        rpId: Ze(),
        vaultUserHandle: o.vaultUserHandle,
        displayName: "Avibe Vault",
        authzCreationOptions: o.authzRegistrationOptions
      });
    } catch {
      throw new g("invalid_payload", "passkey rotation registration options are invalid");
    }
    return {
      kind: "passkey-rotate-create",
      rotationId: o.rotationId,
      vaultHost: i,
      vaultUserHandle: o.vaultUserHandle,
      authzRegistrationOptions: o.authzRegistrationOptions,
      expiresAtMs: t.expiresAtMs
    };
  }
  if (t.kind === "passkey-rotate-verify") {
    const r = ["kind", "context", "stagedNewWrapMeta", "sampleRecord"];
    if (Object.keys(t).length !== r.length || !r.every((o) => Object.hasOwn(t, o)))
      throw new g("invalid_payload", "passkey rotate verify request has unknown fields");
    const i = Ff(
      { context: t.context, stagedNewWrapMeta: t.stagedNewWrapMeta, sampleRecord: t.sampleRecord },
      { origin: window.location.origin, hostname: window.location.hostname }
    );
    return {
      kind: "passkey-rotate-verify",
      context: i.context,
      stagedNewWrapMeta: i.stagedNewWrapMeta,
      sampleRecord: i.sampleRecord
    };
  }
  if (t.kind !== void 0) throw new g("invalid_payload", "authorization request kind is invalid");
  const n = t.passkey;
  if (n !== "none" && n !== "unlock" && n !== "uv")
    throw new g("invalid_payload", "authorization passkey requirement is invalid");
  if (t.keepOpen !== void 0 && t.keepOpen !== !0) throw new g("invalid_payload", "authorization keepOpen is invalid");
  return E0(t.prompt), {
    prompt: fT(t.prompt),
    wrapMeta: be(t.wrapMeta, "wrapMeta"),
    passkey: n,
    ...t.keepOpen === !0 ? { keepOpen: !0 } : {}
  };
}
function bP(e) {
  return Gy("authorize", e, Ov());
}
function vP(e, t) {
  const n = Sn(e);
  if (!n) throw new g("authorization_result_invalid", "authorization result is invalid");
  if ("kind" in t) {
    if (t.kind === "protected-hd-wallet") return Nc(n, t);
    if (t.kind === "protected-display") {
      if (n.kind !== "displayed" || Object.keys(n).length !== 1) throw new g("authorization_result_invalid", "display result is invalid");
      return { kind: "displayed" };
    }
    if (t.kind === "signing-policy-downgrade" || t.kind === "standard-reveal") {
      if (n.kind !== "assertion" || !Object.hasOwn(n, "assertion") || Object.keys(n).length !== 2)
        throw new g("authorization_result_invalid", "authorization result kind is invalid");
      return { kind: "assertion", assertion: n.assertion };
    }
    if (t.kind === "standard-upgrade" || t.kind === "standard-upgrade-key") {
      if (t.prfUnlock) {
        if (n.kind !== "standard-upgrade-unlock" || !Object.hasOwn(n, "assertion") || !Object.hasOwn(n, "prfOutput") || !Object.hasOwn(n, "prfSalt") || Object.keys(n).length !== 4)
          throw new g("authorization_result_invalid", "authorization result kind is invalid");
        return {
          kind: "standard-upgrade-unlock",
          assertion: n.assertion,
          prfOutput: be(n.prfOutput, "result.prfOutput"),
          prfSalt: be(n.prfSalt, "result.prfSalt")
        };
      }
      if (n.kind !== "assertion" || !Object.hasOwn(n, "assertion") || Object.keys(n).length !== 2)
        throw new g("authorization_result_invalid", "authorization result kind is invalid");
      return { kind: "assertion", assertion: n.assertion };
    }
    if (t.kind === "standard-upgrade-key-verify") {
      if (n.kind !== "unlock" || !Object.hasOwn(n, "prfOutput") || !Object.hasOwn(n, "prfSalt") || Object.keys(n).length !== 3)
        throw new g("authorization_result_invalid", "authorization result kind is invalid");
      return {
        kind: "unlock",
        prfOutput: be(n.prfOutput, "result.prfOutput"),
        prfSalt: be(n.prfSalt, "result.prfSalt")
      };
    }
    if (t.kind === "passkey-rotate-authorize" || t.kind === "passkey-rotate-verify") {
      if (n.kind !== "passkey-rotate-unlock" || !Object.hasOwn(n, "assertion") || !Object.hasOwn(n, "prfOutput") || !Object.hasOwn(n, "prfSalt") || Object.keys(n).length !== 4)
        throw new g("authorization_result_invalid", "authorization result kind is invalid");
      return {
        kind: "passkey-rotate-unlock",
        assertion: n.assertion,
        prfOutput: be(n.prfOutput, "result.prfOutput"),
        prfSalt: be(n.prfSalt, "result.prfSalt")
      };
    }
    if (t.kind === "passkey-rotate-create") {
      if (n.kind !== "passkey-rotate-created" || !Object.hasOwn(n, "credentialId") || !Object.hasOwn(n, "registration") || !Object.hasOwn(n, "prfOutput") || !Object.hasOwn(n, "prfSalt") || Object.keys(n).length !== 5 || typeof n.registration != "object" || n.registration === null)
        throw new g("authorization_result_invalid", "authorization result kind is invalid");
      return {
        kind: "passkey-rotate-created",
        credentialId: be(n.credentialId, "result.credentialId"),
        registration: n.registration,
        prfOutput: be(n.prfOutput, "result.prfOutput"),
        prfSalt: be(n.prfSalt, "result.prfSalt")
      };
    }
    throw new g("authorization_result_invalid", "authorization request kind is invalid");
  }
  if (n.kind === "confirmed") return { kind: "confirmed" };
  if (n.kind === "unlock")
    return {
      kind: "unlock",
      prfOutput: be(n.prfOutput, "result.prfOutput"),
      prfSalt: be(n.prfSalt, "result.prfSalt")
    };
  throw new g("authorization_result_invalid", "authorization result kind is invalid");
}
function Nt(e, t, n, r = {}) {
  const { onKeepOpen: i, knownTarget: o, onPosted: s } = r;
  Zo(t);
  const a = !!i && (!("kind" in e) || e.kind === "passkey-rotate-authorize"), c = "kind" in e && e.kind === "protected-hd-wallet" ? e : void 0, d = "kind" in e && e.kind === "standard-reveal" ? e : void 0, l = "kind" in e && e.kind === "standard-upgrade" ? e : void 0, u = "kind" in e && e.kind === "standard-upgrade-key" ? e : void 0, f = "kind" in e && e.kind === "standard-upgrade-key-verify" ? e : void 0, p = "kind" in e && e.kind === "passkey-rotate-authorize" ? e : void 0, h = "kind" in e && e.kind === "passkey-rotate-create" ? e : void 0, w = "kind" in e && e.kind === "passkey-rotate-verify" ? e : void 0;
  if (c && gi(c), d && mn(d.context), l && Jt(l.context), u && Xe(u.context.expiresAt), f && Xe(f.context.expiresAt, Date.now(), 33e4), p && Ut(p.context.expiresAt), h && (!Number.isFinite(h.expiresAtMs) || h.expiresAtMs <= Date.now()))
    throw new g("context_expired", "passkey rotation expired", !0);
  w && Ut(w.context.expiresAt);
  const y = n ?? Cv(), m = `avibe-vault-authorization-${y}`;
  return new Promise((b, x) => {
    let S = null, E = !1, $ = null, H = null, U = null, R = null;
    const N = () => v(() => x(Ce(t))), K = () => v(() => x(new g("authorization_cancelled", "requesting sandbox was unloaded", !0))), T = () => new g("authorization_window_closed", "authorization window was closed", !0), I = (A) => {
      S = A, H = setInterval(() => {
        !A.closed || U || (U = setTimeout(() => v(() => x(T())), 2500));
      }, 500);
    }, k = (A) => {
      if (A.origin !== window.location.origin) return;
      const O = A.data;
      if (!(!O || O.id !== y || !zi(O.build)) && (!S && n && O.type === "authorization-ready" && A.source && (R && clearTimeout(R), R = null, I(A.source)), A.source === S))
        if (O.type === "authorization-ready") {
          R && clearTimeout(R), R = null;
          try {
            const _ = a && (!("kind" in e) || e.kind === "passkey-rotate-authorize") ? { ...e, keepOpen: !0 } : e;
            S?.postMessage(
              {
                type: "authorization-request",
                build: Ee,
                id: y,
                request: gP(_)
              },
              window.location.origin
            ), s?.();
          } catch (_) {
            v(() => x(_));
          }
        } else if (O.type === "authorization-approved")
          try {
            const _ = vP(O.result, e);
            if (a && i) {
              const P = S, B = {
                id: y,
                target: P,
                isOpen: () => !P.closed,
                dismiss: () => {
                  try {
                    P.closed || P.postMessage({ type: "authorization-dismiss", build: Ee, id: y }, window.location.origin);
                  } catch {
                  }
                }
              };
              v(() => {
                i(B), b(_);
              }, !0);
            } else v(() => b(_));
          } catch (_) {
            v(() => x(_));
          }
        else O.type === "authorization-error" && v(() => x(new g(O.code, O.message, !!O.retryable)));
    }, v = (A, O = !1) => {
      if (!E) {
        E = !0, $ && clearTimeout($), H && clearInterval(H), U && clearTimeout(U), R && clearTimeout(R), window.removeEventListener("message", k), window.removeEventListener("pagehide", K), t?.removeEventListener("abort", N);
        try {
          !O && S && !S.closed && S.close();
        } catch {
        }
        A();
      }
    };
    if (window.addEventListener("message", k), window.addEventListener("pagehide", K, { once: !0 }), n && o) {
      if (o.closed) {
        v(() => x(T()));
        return;
      }
      I(o), R = setTimeout(() => v(() => x(T())), My);
    } else if (n)
      R = setTimeout(() => v(() => x(T())), My);
    else {
      const A = window.open(bP(y), m, "popup,width=520,height=760");
      if (!A) {
        v(() => x(new g("authorization_popup_blocked", "authorization window was blocked", !0)));
        return;
      }
      A.focus(), I(A);
    }
    if ($ = setTimeout(
      () => v(() => x(new g("authorization_window_timeout", "authorization window timed out", !0))),
      c ? gi(c) : d ? Math.min(Un, mn(d.context)) : l ? Math.min(Un, Jt(l.context)) : u ? Math.min(Un, Xe(u.context.expiresAt)) : f ? Math.min(Un, Xe(f.context.expiresAt, Date.now(), 33e4)) : p ? Math.min(Un, Ut(p.context.expiresAt)) : h ? Math.min(Un, Math.max(1, h.expiresAtMs - Date.now())) : w ? Math.min(Un, Ut(w.context.expiresAt)) : Un
    ), t) {
      if (t.aborted) {
        N();
        return;
      }
      t.addEventListener("abort", N, { once: !0 });
    }
  });
}
function xP(e) {
  return e === 0 ? "context.oneTime" : e % 60 === 0 ? qe("context.minutes", { count: e / 60 }) : qe("context.seconds", { count: e });
}
function Is(e, t, n = "access") {
  const r = [];
  e.sessionLabel && r.push({ label: "context.session", value: Re(e.sessionLabel) }), e.command && r.push({ label: "context.command", value: Re(e.command), variant: "command" }), e.egress && r.push({ label: n === "sign" ? "context.signReturns" : "context.egress", value: Re(e.egress) });
  const i = [
    ...e.source?.env?.map((o) => Re(`${J(n === "sign" ? "context.sourceRequestedName" : "context.sourceEnv")}: ${o}`)) ?? [],
    ...e.source?.tags?.map((o) => Re(`${J("context.sourceTag")}: ${o}`)) ?? [],
    ...e.source?.skills?.map((o) => Re(`${J("context.sourceSkill")}: ${o}`)) ?? []
  ];
  return i.length > 0 && r.push({ label: "context.source", values: i, variant: "chips" }), t?.agentFingerprint && r.push({ label: "context.agent", value: Re(t.agentFingerprint), variant: "mono" }), t?.grantId && r.push({ label: "context.grant", value: Re(t.grantId), variant: "mono" }), e.grantTtlSeconds !== void 0 && r.push({ label: "context.agentAccess", value: xP(e.grantTtlSeconds) }), r.push({
    label: "context.secrets",
    values: e.secrets.map(
      (o) => Re(`${o.name} · ${J(o.kind === "static" ? "context.kindStatic" : "context.kindKeypair")}`)
    ),
    variant: "chips",
    tone: "warning"
  }), { rows: r };
}
function Wf(e) {
  return e instanceof g && e.code === "authorization_window_closed";
}
async function kP(e, t, n, r) {
  let i = !1;
  const o = () => {
    i = !0, r();
  }, s = (a) => i && (a instanceof g && (a.code === "authorization_window_closed" || a.code === "authorization_window_timeout") || a instanceof Error && a.message === "operation-superseded");
  if (!(t?.isOpen() && await ct(async (c) => {
    const d = An([c, n]);
    try {
      return await Nt(e, d.signal, t.id, { knownTarget: t.target, onPosted: o }), !0;
    } catch (l) {
      if (s(l)) return !0;
      if (i || !Wf(l)) throw l;
      return !1;
    } finally {
      d.cleanup();
    }
  })))
    try {
      await ct(async (a) => {
        const c = An([a, n]);
        try {
          await ze(
            { title: "reveal.openWindowTitle", subtitle: Re(e.name), body: e.rows.length === 1 ? "reveal.openWindowBodyOne" : "reveal.openWindowBody", confirmLabel: "reveal.openWindow" },
            c.signal,
            void 0,
            async () => {
              try {
                await Nt(e, c.signal, void 0, { onPosted: o });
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
function SP(e) {
  return e instanceof Error && e.message === "vault-locked";
}
function AP(e) {
  return e instanceof Error && e.message === "vault-operation-aborted";
}
function $v(e, t) {
  return SP(e) ? !0 : AP(e) && Lt(t).state === "locked";
}
async function EP(e, t = et(), n) {
  await mb({ wrapMeta: e, currentRpId: Ze(), policy: t, abortSignal: n });
}
async function _P(e, t = et()) {
  await ct((n) => EP(e, t, n));
}
async function Gf(e) {
  let t;
  try {
    await fd({
      ...e,
      passkey: "unlock",
      ...e.abortSignal ? { onUnlocked: (n) => {
        t = n, e.onUnlocked?.(n);
      } } : {}
    });
  } catch (n) {
    throw e.abortSignal ? (t?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), t?.release()) : Lt(e.wrapMeta).state === "unlocked" && St({ broadcast: !0, reason: "manual-lock" }), n;
  } finally {
    e.onUnlocked || t?.release();
  }
}
async function IP(e, t) {
  if (Lt(e).state !== "unlocked") {
    if (!e) throw new Error("vault-locked");
    await _P(e);
  }
  return await vi(t, { renewOnSuccess: !0, ...e ? { expectedWrapMeta: e } : {} });
}
async function Uv(e) {
  const t = Lt(e.bindRoot ? void 0 : e.wrapMeta).state, n = et(), r = Q0({ tier: e.tier, vaultState: t, policy: n });
  let i = !1, o;
  const s = async () => {
    const c = e.bindRoot ? Po(e.wrapMeta) : void 0;
    try {
      await Gf({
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
    let l = !1;
    try {
      o?.assertCurrent();
      const u = await vi(
        async (f, p, h) => {
          const w = await e.buildPrompt(f, p, h);
          return r.confirm && !d && (await fd({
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
      return l = !0, u;
    } catch (u) {
      throw !e.bindRoot && i && !l && Lt().state === "unlocked" && St({ broadcast: !0, reason: "manual-lock" }), u;
    }
  };
  try {
    return r.passkey === "unlock" ? (await s(), await a("none", !0)) : await a(r.passkey === "uv" ? "uv" : "none");
  } catch (c) {
    if (!e.bindRoot && r.passkey !== "unlock" && $v(c, e.wrapMeta))
      return await s(), await a("none", !0);
    throw e.bindRoot && o?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), c;
  } finally {
    o?.release();
  }
}
function Te(e, t) {
  if (e instanceof g) return e;
  if (Vm(e)) return new g("passkey_cancelled", "passkey-cancelled", !0);
  const n = e instanceof Error ? e.message : t;
  switch (n) {
    case "passkey-cancelled":
      return new g("passkey_cancelled", n, !0);
    case "passkey-prf-unavailable":
      return new g("passkey_prf_unavailable", n);
    case "passkey-not-configured":
      return new g("passkey_not_configured", n);
    case "passkey-multiple-not-supported":
      return new g("passkey_multiple_not_supported", n);
    case "vault-operation-aborted":
      return new g("vault_operation_aborted", n, !0);
    default:
      return new g(t, n);
  }
}
function TP(e) {
  return X(new TextEncoder().encode(JSON.stringify(e))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function PP(e) {
  return Rv(JSON.parse(new TextDecoder().decode(te(e))));
}
function OP(e, t) {
  return Gy("setup", e, Ov(), { req: TP(t) });
}
function al(e) {
  const t = Sn(e);
  return {
    credentialId: be(t.credentialId, "credentialId"),
    ...t.authzRegistration !== void 0 ? { authzRegistration: t.authzRegistration } : {}
  };
}
function pd(e) {
  return `${tP}${e}`;
}
function hd(e) {
  return `${nP}${e}`;
}
function Vy(e) {
  try {
    localStorage.removeItem(pd(e)), localStorage.removeItem(hd(e));
  } catch {
  }
}
function BP(e, t) {
  try {
    localStorage.setItem(pd(e), JSON.stringify({ build: Ee, result: t })), localStorage.removeItem(hd(e));
  } catch {
  }
}
function RP(e, t) {
  try {
    localStorage.setItem(
      hd(e),
      JSON.stringify({ build: Ee, code: t.code, message: t.message, retryable: t.retryable })
    ), localStorage.removeItem(pd(e));
  } catch {
  }
}
function Hv(e) {
  if (window.self === window.top)
    return rf({
      rpId: Ze(),
      vaultUserHandle: e.vaultUserHandle,
      displayName: e.displayName,
      authzCreationOptions: e.authzCreationOptions
    });
  const t = Cv(), n = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${Tv}${t}`);
  let r = null;
  return Vy(t), new Promise((i, o) => {
    let s = !1, a = null, c = null, d = null;
    const l = () => u(() => o(new g("setup_window_closed", "requesting sandbox was unloaded", !0))), u = (w) => {
      if (!s) {
        s = !0, a && clearTimeout(a), c && clearInterval(c), d && clearTimeout(d), window.removeEventListener("visibilitychange", p), window.removeEventListener("focus", p), window.removeEventListener("storage", p), window.removeEventListener("message", h), window.removeEventListener("pagehide", l), n?.close(), Vy(t);
        try {
          r?.close();
        } catch {
        }
        w();
      }
    }, f = () => {
      let w = null, y = null;
      try {
        w = localStorage.getItem(pd(t)), y = localStorage.getItem(hd(t));
      } catch {
        return !1;
      }
      if (w) {
        try {
          const m = Sn(JSON.parse(w));
          if (!zi(m.build)) throw new g("sandbox_build_mismatch");
          const b = al(m.result);
          u(() => i(b));
        } catch (m) {
          const b = m instanceof Error ? m.message : "stored setup result is invalid";
          u(() => o(new g("setup_storage_invalid", b)));
        }
        return !0;
      }
      if (y) {
        try {
          const m = Sn(JSON.parse(y));
          if (!zi(m.build)) throw new g("sandbox_build_mismatch");
          u(
            () => o(new g(be(m.code, "code"), Bv(m.message, "message"), !!m.retryable))
          );
        } catch (m) {
          const b = m instanceof Error ? m.message : "stored setup error is invalid";
          u(() => o(new g("setup_storage_invalid", b)));
        }
        return !0;
      }
      return !1;
    }, p = () => {
      f();
    }, h = (w) => {
      if (w.origin !== window.location.origin || w.source !== r) return;
      const y = w.data;
      !y || y.id !== t || !zi(y.build) || (y.type === "setup-created" ? u(() => i(al(y.result))) : y.type === "setup-error" && u(() => o(new g(y.code, y.message, !!y.retryable))));
    };
    if (a = setTimeout(() => {
      f() || u(() => o(new g("setup_window_timeout", "setup window timed out", !0)));
    }, rP), c = setInterval(() => {
      !r?.closed || d || f() || (d = setTimeout(() => {
        f() || u(() => o(new g("setup_window_closed", "setup window was closed", !0)));
      }, 2500));
    }, 500), n && (n.onmessage = (w) => {
      const y = w.data;
      !y || y.id !== t || !zi(y.build) || (y.type === "setup-created" ? u(() => i(al(y.result))) : y.type === "setup-error" && u(() => o(new g(y.code, y.message, !!y.retryable))));
    }), window.addEventListener("visibilitychange", p), window.addEventListener("focus", p), window.addEventListener("storage", p), window.addEventListener("message", h), window.addEventListener("pagehide", l, { once: !0 }), r = window.open(OP(t, e), "avibe-vault-setup", "popup,width=440,height=620"), !r) {
      u(() => o(new g("setup_popup_blocked", "setup window was blocked", !0)));
      return;
    }
    r.focus();
  });
}
function Ce(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function Zo(e) {
  if (e?.aborted) throw Ce(e);
}
function Lv() {
  const e = window.navigator ?? globalThis.navigator;
  return e ? /iP(?:hone|ad|od)/.test(e.userAgent) || e.platform === "MacIntel" && e.maxTouchPoints > 1 : !1;
}
function qy(e) {
  return Lv() && jm(e);
}
async function Nv(e, t, n, r, i = et()) {
  const o = cm();
  let s, a;
  try {
    Zo(r), s = (await yo([{ credentialId: n.credentialId, prfSalt: o }], t, r)).prfOutput, Zo(r), a = iA();
    const d = await dm(a, [{ kind: "passkey", prfOutput: s, prfSalt: o, credentialId: n.credentialId }]);
    Zo(r);
    let l = lm(d, {
      rpId: t,
      vaultUserHandle: e.vaultUserHandle
    });
    e.rootMetadata && (l = pm(l, await fm(a, e.rootMetadata, l)), Zo(r));
    const u = Um({
      vmk: a,
      wrapMeta: l,
      freshSetup: !e.existingProtectedVault,
      scopeId: VA(e.vaultUserHandle),
      policy: i
    });
    return a = void 0, {
      wrapMeta: l,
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
function CP(e, t, n) {
  return ct((r) => {
    const i = bo(
      "setup.title",
      "setup.subtitle",
      "setup.iframeBody"
    ), o = Rt("setup.createPasskey"), s = _c("setup.ready");
    return oe(i.card, o), oe(i.card, s), new Promise((a, c) => {
      let d = !1, l = "create", u = null, f = e.registrationSurface === "top-level";
      const p = (E) => {
        d || (d = !0, r.removeEventListener("abort", y), od(), E());
      }, h = (E) => {
        p(() => c(E));
      }, w = (E) => {
        d || (l = "create", u = null, ee(o, "setup.createPasskey"), o.disabled = !1, ee(s, E));
      }, y = () => {
        h(Ce(r));
      }, m = (E) => {
        if (E instanceof g && E.code === "setup_popup_blocked") {
          w("setup.popupBlocked");
          return;
        }
        h(E);
      }, b = () => {
        f = !0, o.disabled = !0, ee(s, "setup.popupPrompt");
        let E;
        try {
          E = Hv(e);
        } catch ($) {
          m($);
          return;
        }
        E.then(
          ($) => {
            d || (u = $, l = "finish", ee(o, "setup.finish"), o.disabled = !1, ee(s, "setup.createdFinish"));
          },
          ($) => {
            m($);
          }
        );
      }, x = (E) => {
        o.disabled = !0, ee(s, "setup.passkeyPrompt"), Nv(e, t, E, r, n).then(
          ($) => p(() => a($)),
          ($) => h($)
        );
      }, S = () => {
        o.disabled = !0, ee(s, "setup.passkeyPrompt");
        let E;
        try {
          E = rf({
            rpId: t,
            vaultUserHandle: e.vaultUserHandle,
            displayName: e.displayName,
            authzCreationOptions: e.authzCreationOptions
          });
        } catch ($) {
          if (qy($)) {
            b();
            return;
          }
          h($);
          return;
        }
        E.then(
          ($) => x($),
          ($) => {
            if (qy($)) {
              b();
              return;
            }
            h($);
          }
        );
      };
      if (r.aborted) {
        y();
        return;
      }
      r.addEventListener("abort", y, { once: !0 }), o.addEventListener("click", () => {
        if (!(d || o.disabled)) {
          if (l === "finish" && u) {
            x(u);
            return;
          }
          if (f) {
            b();
            return;
          }
          S();
        }
      });
    });
  });
}
async function $P(e) {
  const t = Rv(e);
  try {
    const n = Ze(), r = t.policy ?? et(), i = window.self !== window.top ? await CP(t, n, r) : await Nv(t, n, await Hv(t), void 0, r), o = t.policy ? Xu(r) : et();
    return { ...i, policy: o };
  } catch (n) {
    throw Te(n, "setup_failed");
  }
}
async function UP(e) {
  const t = fP(e);
  try {
    const n = Ze(), r = t.policy ?? et(), i = await ct(async (s) => {
      let a;
      if (await ze(
        {
          title: "unlock.sessionTitle",
          subtitle: qe("unlock.sessionSubtitle", {
            minutes: r.windowSeconds / 60
          }),
          body: "unlock.sessionBody",
          confirmLabel: "common.continue"
        },
        s,
        void 0,
        async () => {
          a = await mb({ wrapMeta: t.wrapMeta, currentRpId: n, abortSignal: s, policy: r });
        }
      ), !a) throw new Error("vault unlock did not complete");
      return a;
    }), o = t.policy ? Xu(r) : et();
    return { ...i, policy: o };
  } catch (n) {
    throw Te(n, "unlock_failed");
  }
}
async function HP(e) {
  const t = I_(e);
  t.wrapMeta && ef(t.wrapMeta);
  try {
    if (t.kind === "static" && !et().parentValueSealAllowed)
      throw new g("parent_value_seal_disabled", "parent-value sealing is disabled by policy");
    return await IP(t.wrapMeta, async (n, r) => ({ ...t.kind === "static" ? await mT({ name: t.name, value: t.value, vmk: n, wrapMeta: r }) : await bT({ name: t.name, curve: t.curve, vmk: n, wrapMeta: r }), establishingVmk: Tl() }));
  } catch (n) {
    throw Te(n, "seal_failed");
  }
}
async function LP(e, t) {
  try {
    const n = Ev(e), r = t.takeAuthorizationWindow();
    if (!r) throw new g("invalid_payload", "sealHdWallet requires a parent-opened authorization window");
    const i = Po(n.wrapMeta, { surviveAutoLock: !0 });
    let o = !1;
    const s = { ...n, kind: "protected-hd-wallet", deadlineAt: Date.now() + Av };
    try {
      const a = await ct(async (c) => {
        const d = An([c, i.signal]);
        try {
          i.assertCurrent();
          const l = await Nt(s, d.signal, r);
          i.assertCurrent();
          const u = Nc(l, s);
          return i.assertCurrent(), { envelope: u.envelope, accounts: u.accounts, expectedAccount0: u.expectedAccount0, establishingVmk: i.freshSetup };
        } finally {
          d.cleanup();
        }
      });
      return o = !0, a;
    } finally {
      i.release({ completed: o });
    }
  } catch (n) {
    throw Te(n, "seal_hd_failed");
  }
}
async function NP(e, t) {
  const n = _8(e);
  let r, i = !1;
  try {
    const o = n.items.map((u) => {
      const f = xt(u.material.envelope);
      if (!Hf(f.recordMetadata)) throw new Error("only static protected records can be revealed as plaintext");
      return cf({ context: u.context, expectedPurpose: "reveal", secret: { name: u.material.name, kind: "static" } }), { item: u, ...f };
    }), s = o[0].vmkWrapMeta;
    if (o.some((u) => u.vmkWrapMeta !== s)) throw new g("invalid_payload", "reveal items must share one VMK context");
    const a = n.items.map((u) => u.context), c = (u) => {
      const { secrets: f, ...p } = u.display;
      return le(p);
    };
    if (a.some((u) => c(u) !== c(a[0])))
      throw new g("invalid_payload", "reveal items must share one request display");
    const d = { ...a[0].display, secrets: a.flatMap((u) => u.display.secrets) }, l = (u) => {
      for (const f of n.items)
        Ac({ context: f.context, rootMetadata: u, expectedPurpose: "reveal" }), vv(f);
    };
    return await Uv({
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
        subtitle: Re(n.secret),
        body: n.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: Is(d),
        label: "common.continue"
      },
      buildPrompt: async (u, f) => (l(await fo(f, u)), go(a), {
        title: n.items.length > 1 ? "reveal.showSecretTitle" : "reveal.showConfirmTitle",
        subtitle: Re(n.secret),
        body: n.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: Is(d),
        challenge: await Ky(a.map((p) => rd(p)).join(`
`)),
        label: "common.continue"
      }),
      operation: async (u, f, p) => {
        const h = await fo(f, u);
        p.assertCurrent(), l(h), go(a);
        const w = [];
        try {
          for (const S of o)
            w.push(await wn(S.sealed, u, Fr(S.item.material.name, S.recordMetadata))), p.assertCurrent();
          l(h), await bs(a), p.assertCurrent(), l(h);
          const y = r;
          r = void 0;
          const m = et().strictApprovals, b = [];
          for (const [S, E] of o.entries()) {
            const $ = E.item.field ?? n.defaultFieldLabel;
            b.push({
              ...$ !== void 0 ? { label: $ } : {},
              value: new TextDecoder().decode(w[S]),
              ...E.item.fieldType !== void 0 ? { fieldType: E.item.fieldType } : {},
              ...m ? { copyChallenge: await Ky(`reveal-copy:${E.item.context.requestId}:${E.item.material.name}`) } : {}
            });
          }
          const x = Lt().expiresAt;
          await kP({ kind: "protected-display", name: n.secret, rows: b, wrapMeta: f, ...x !== void 0 ? { notAfter: x } : {} }, y, p.signal, () => {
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
    throw Te(o, "reveal_failed");
  } finally {
    r?.dismiss();
  }
}
async function zP(e, t) {
  try {
    const n = cT(e), { request: r, unpacked: { vmkWrapMeta: i } } = n, o = (s) => {
      const a = r.context.display.sessionLabel;
      if (!s.review && s.display === void 0) throw new g("invalid_payload", "signing request has no reviewable content");
      return {
        title: "sign.title",
        subtitle: Re(r.material.name),
        ...s.review ? { review: s.review, ...a ? { reviewSession: a } : {} } : { body: Re(s.display ?? "") },
        details: Is(r.context.display, void 0, "sign"),
        label: "sign.confirm"
      };
    };
    if (n.hd || Dr(r.signingContext)) {
      const s = !et().strictApprovals;
      let a, c;
      try {
        if (Lt().state !== "unlocked") {
          const d = Po(i);
          try {
            await Gf({
              title: n.hd ? "hd.unlockTitle" : "unlock.sessionTitle",
              subtitle: Re(r.material.name),
              body: s ? n.hd ? "hd.unlockBody" : "sign.unlockBody" : n.hd ? "hd.unlockBodyStrict" : "unlock.sessionBody",
              label: "common.continue",
              wrapMeta: i,
              policy: et(),
              abortSignal: d.signal,
              onUnlocked: (l) => {
                a = l;
              },
              ...s ? { keepOpen: (l) => {
                c = l;
              } } : {},
              parentSurface: t.latestSurface,
              authorizationWindow: t.takeAuthorizationWindow
            });
          } finally {
            d.release();
          }
        }
        return a?.assertCurrent(), await vi(async (d, l, u) => {
          const f = await fy(n, d, l);
          u.assertCurrent();
          const p = s && a !== void 0 && c !== void 0, h = c;
          return c = void 0, await fd({
            ...o(f),
            wrapMeta: l,
            ...p && h ? { passkey: "none", keptWindow: h } : { passkey: "uv", challenge: new Uint8Array(n.challenge), authorizationWindow: t.takeAuthorizationWindow },
            abortSignal: u.signal,
            parentSurface: t.latestSurface
          }), p && a.assertCurrent(), u.assertCurrent(), py(n, d, l, u.assertCurrent);
        }, { renewOnSuccess: !1, expectedWrapMeta: i, beforeSuccess: () => bs([r.context]) });
      } catch (d) {
        throw a?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), d;
      } finally {
        c?.dismiss(), a?.release();
      }
    }
    return await Uv({
      tier: "R3",
      wrapMeta: i,
      parentSurface: t.latestSurface,
      authorizationWindow: t.takeAuthorizationWindow,
      lockedPrompt: o(n.verified),
      // Shown only after the daemon signature, expiry and replay state are
      // verified with the vault key, from content re-derived at that moment.
      buildPrompt: async (s, a) => ({
        ...o(await fy(n, s, a)),
        challenge: new Uint8Array(n.challenge)
      }),
      operation: (s, a) => py(n, s, a),
      beforeSuccess: () => bs([r.context])
    });
  } catch (n) {
    throw Te(n, "sign_failed");
  }
}
async function MP(e, t) {
  const n = pP(e);
  try {
    const i = xt(n.items[0].material.envelope).vmkWrapMeta;
    for (const f of n.items) {
      const p = xt(f.material.envelope);
      if (p.vmkWrapMeta !== i) throw new g("invalid_payload", "approveRelease items must share one VMK context");
      if (!Hf(p.recordMetadata)) throw new g("invalid_payload", "approveRelease only supports static protected records");
    }
    const o = ev(n.items), s = Lt(i).state, a = et(), c = Q0({ tier: "R2", vaultState: s, policy: a });
    let d = !1;
    const l = async () => {
      await Gf({
        title: "release.title",
        subtitle: qe("release.subtitle", { count: n.items.length }),
        details: Is(o.display, o.recipient),
        label: "release.confirm",
        wrapMeta: i,
        policy: a,
        parentSurface: t.latestSurface,
        authorizationWindow: t.takeAuthorizationWindow
      }), d = !0;
    }, u = async (f, p = !1) => {
      let h = !1, w;
      try {
        const y = await vi(
          async (m, b, x) => {
            const S = await xT({
              items: n.items,
              vmk: m,
              wrapMeta: b,
              consumeReplayIds: !1,
              onApprovalAccepted: (E) => {
                w = E;
              },
              confirm: (E) => !c.confirm || p ? Promise.resolve() : fd({
                title: "release.title",
                subtitle: qe("release.subtitle", { count: n.items.length }),
                details: Is(E.display, E.recipient),
                challenge: E.challenge,
                label: "release.confirm",
                wrapMeta: b,
                passkey: f,
                abortSignal: x.signal,
                parentSurface: t.latestSurface,
                authorizationWindow: t.takeAuthorizationWindow
              })
            });
            return x.assertCurrent(), S;
          },
          {
            renewOnSuccess: c.renewOnSuccess,
            beforeSuccess: () => bs(n.items.map((m) => m.context), w)
          }
        );
        return h = !0, y;
      } catch (y) {
        throw d && !h && Lt().state === "unlocked" && St({ broadcast: !0, reason: "manual-lock" }), y;
      }
    };
    try {
      return c.passkey === "unlock" ? (await l(), await u("none", !0)) : await u(c.passkey === "uv" ? "uv" : "none");
    } catch (f) {
      if (c.passkey !== "unlock" && $v(f, i))
        return await l(), await u("none", !0);
      throw f;
    }
  } catch (r) {
    throw Te(r, "approve_release_failed");
  }
}
async function DP(e, t) {
  let n;
  if (await ct(async (r) => {
    Ur(e);
    const i = { kind: "signing-policy-downgrade", context: e }, o = async (c) => {
      Ur(e);
      const d = await Nt(i, r, c);
      if (d.kind !== "assertion") throw new g("authorization_result_invalid", "policy assertion is missing");
      n = Wl(d.assertion, e);
    }, s = t.takeAuthorizationWindow();
    if (s) {
      await o(s);
      return;
    }
    Ur(e);
    const a = qm(e);
    await ze(
      a,
      r,
      (c) => st({
        uiShowPending: ot,
        parentSurface: () => t.latestSurface(),
        visibilityTarget: c,
        requireParentSurface: !0
      }),
      () => o()
    );
  }), !n) throw new g("authorization_result_invalid", "policy assertion is missing");
  return Wl(n, e);
}
async function KP(e, t) {
  try {
    const n = TT(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await DP(n, t);
    return { challengeId: n.challengeId, assertion: r };
  } catch (n) {
    throw Te(n, "policy_authorization_failed");
  }
}
async function FP(e, t) {
  let n;
  if (await ct(async (r) => {
    mn(e);
    const i = { kind: "standard-reveal", context: e }, o = async (c) => {
      mn(e);
      const d = await Nt(i, r, c);
      if (d.kind !== "assertion") throw new g("authorization_result_invalid", "standard reveal assertion is missing");
      n = Gl(d.assertion, e);
    }, s = t.takeAuthorizationWindow();
    if (s) {
      await o(s);
      return;
    }
    mn(e);
    const a = Ym(e);
    await ze(
      a,
      r,
      (c) => st({
        uiShowPending: ot,
        parentSurface: () => t.latestSurface(),
        visibilityTarget: c,
        requireParentSurface: !0
      }),
      () => o()
    );
  }), !n) throw new g("authorization_result_invalid", "standard reveal assertion is missing");
  return Gl(n, e);
}
async function jP(e, t) {
  try {
    const n = LT(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await FP(n, t);
    return { challengeId: n.challengeId, assertion: r };
  } catch (n) {
    throw Te(n, "standard_reveal_authorization_failed");
  }
}
async function VP() {
  try {
    return await t8();
  } catch (e) {
    throw Te(e, "standard_upgrade_begin_failed");
  }
}
async function qP(e, t, n, r) {
  Pa(e, t);
  const i = n8(e), o = Yi(n);
  let s;
  if (!o) {
    const l = Kn(n);
    if (l.length === 0) throw new Error("passkey-not-configured");
    if (l.length > 1) throw new Error("passkey-multiple-not-supported");
    const u = l[0];
    if (!u.credentialId || !t.factors.some((f) => f.credentialId === u.credentialId))
      throw new g("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
    s = {
      credentialId: u.credentialId,
      prfSalt: X(u.prfSalt)
    };
  }
  let a;
  const c = s ? void 0 : Po(n);
  let d;
  try {
    if (await ct(async (u) => {
      const f = An([u, i, ...c ? [c.signal] : []]);
      try {
        Jt(t), Pa(e, t), c?.assertCurrent();
        const p = {
          kind: "standard-upgrade",
          context: t,
          ...s ? { prfUnlock: s } : {}
        }, h = async (m) => {
          Jt(t), Pa(e, t), c?.assertCurrent();
          const b = await Nt(p, f.signal, m);
          if (f.signal.aborted) throw Ce(f.signal);
          if (Pa(e, t), c?.assertCurrent(), s) {
            if (b.kind !== "standard-upgrade-unlock")
              throw new g("authorization_result_invalid", "standard upgrade unlock assertion is missing");
            const x = ss(b.assertion, t);
            if (await r8(e, n, async () => {
              await Us({
                wrapMeta: n,
                currentRpId: Ze(),
                assertion: {
                  prfOutput: te(b.prfOutput),
                  prfSalt: te(b.prfSalt)
                },
                abortSignal: f.signal,
                onCommitted: (S) => {
                  d = S;
                }
              });
            }), f.signal.aborted) throw Ce(f.signal);
            d?.assertCurrent(), a = x;
            return;
          }
          if (b.kind !== "assertion")
            throw new g("authorization_result_invalid", "standard upgrade assertion is missing");
          if (!Yi(n)) throw new Error("vault-locked");
          a = ss(b.assertion, t);
        }, w = r.takeAuthorizationWindow();
        if (w) {
          await h(w);
          return;
        }
        Jt(t);
        const y = Xm(t);
        await ze(
          y,
          f.signal,
          (m) => st({
            uiShowPending: ot,
            parentSurface: () => r.latestSurface(),
            visibilityTarget: m,
            requireParentSurface: !0
          }),
          () => h()
        );
      } finally {
        f.cleanup();
      }
    }), !a) throw new g("authorization_result_invalid", "standard upgrade assertion is missing");
    const l = ss(a, t);
    if (s)
      d?.assertCurrent();
    else if (c?.assertCurrent(), !Yi(n)) throw new Error("vault-locked");
    return i8(e, t, n), l;
  } catch (l) {
    throw d?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), l;
  } finally {
    d?.release(), c?.release();
  }
}
async function WP(e, t) {
  try {
    const n = WT(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await qP(
      n.upgradeSessionId,
      n.context,
      n.wrapMeta,
      t
    );
    return { challengeId: n.context.challengeId, assertion: r };
  } catch (n) {
    throw Te(n, "standard_upgrade_authorization_failed");
  }
}
async function GP(e) {
  const t = GT(e);
  try {
    return await vi(
      async (n, r) => o8({
        upgradeSessionId: t.upgradeSessionId,
        requestId: t.requestId,
        items: t.items,
        vmk: n,
        wrapMeta: r
      }),
      { expectedWrapMeta: t.wrapMeta, renewOnSuccess: !0 }
    );
  } catch (n) {
    throw cv(t.upgradeSessionId), Te(n, "standard_upgrade_complete_failed");
  }
}
function ZP(e) {
  const t = ZT(e);
  return cv(t.upgradeSessionId), { cancelled: !0 };
}
async function YP() {
  try {
    return await i_();
  } catch (e) {
    throw Te(e, "standard_upgrade_begin_failed");
  }
}
async function XP(e, t, n, r) {
  va(e, t);
  const i = o_(e), o = Yi(n);
  let s;
  if (!o) {
    const l = Kn(n);
    if (l.length === 0) throw new Error("passkey-not-configured");
    if (l.length > 1) throw new Error("passkey-multiple-not-supported");
    const u = l[0];
    if (!u.credentialId || !t.factors.some((f) => f.credentialId === u.credentialId))
      throw new g("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
    s = {
      credentialId: u.credentialId,
      prfSalt: X(u.prfSalt)
    };
  }
  let a;
  const c = s ? void 0 : Po(n);
  let d;
  try {
    if (await ct(async (u) => {
      const f = An([u, i, ...c ? [c.signal] : []]);
      try {
        Xe(t.expiresAt), va(e, t), c?.assertCurrent();
        const p = {
          kind: "standard-upgrade-key",
          context: t,
          ...s ? { prfUnlock: s } : {}
        }, h = async (m) => {
          Xe(t.expiresAt), va(e, t), c?.assertCurrent();
          const b = await Nt(p, f.signal, m);
          if (f.signal.aborted) throw Ce(f.signal);
          if (va(e, t), c?.assertCurrent(), s) {
            if (b.kind !== "standard-upgrade-unlock")
              throw new g("authorization_result_invalid", "standard upgrade key unlock assertion is missing");
            const x = is(b.assertion, t);
            if (await s_(e, n, async () => {
              await Us({
                wrapMeta: n,
                currentRpId: Ze(),
                assertion: {
                  prfOutput: te(b.prfOutput),
                  prfSalt: te(b.prfSalt)
                },
                abortSignal: f.signal,
                onCommitted: (S) => {
                  d = S;
                }
              });
            }), f.signal.aborted) throw Ce(f.signal);
            d?.assertCurrent(), a = x;
            return;
          }
          if (b.kind !== "assertion")
            throw new g("authorization_result_invalid", "standard upgrade key assertion is missing");
          if (!Yi(n)) throw new Error("vault-locked");
          a = is(b.assertion, t);
        }, w = r.takeAuthorizationWindow();
        if (w) {
          await h(w);
          return;
        }
        Xe(t.expiresAt);
        const y = lb(t);
        await ze(
          y,
          f.signal,
          (m) => st({
            uiShowPending: ot,
            parentSurface: () => r.latestSurface(),
            visibilityTarget: m,
            requireParentSurface: !0
          }),
          () => h()
        );
      } finally {
        f.cleanup();
      }
    }), !a) throw new g("authorization_result_invalid", "standard upgrade key assertion is missing");
    const l = is(a, t);
    if (s)
      d?.assertCurrent();
    else if (c?.assertCurrent(), !Yi(n)) throw new Error("vault-locked");
    return a_(e, t, n), l;
  } catch (l) {
    throw d?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), l;
  } finally {
    d?.release(), c?.release();
  }
}
async function JP(e, t) {
  try {
    const n = JE(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await XP(
      n.upgradeSessionId,
      n.context,
      n.wrapMeta,
      t
    );
    return { challengeId: n.context.challengeId, assertion: r };
  } catch (n) {
    throw Te(n, "standard_upgrade_authorization_failed");
  }
}
async function QP(e) {
  const t = QE(e);
  try {
    return await vi(
      async (n, r) => c_({
        upgradeSessionId: t.upgradeSessionId,
        requestId: t.requestId,
        blindBox: t.blindBox,
        vmk: n,
        wrapMeta: r
      }),
      { expectedWrapMeta: t.wrapMeta, renewOnSuccess: !0 }
    );
  } catch (n) {
    throw db(t.upgradeSessionId), Te(n, "standard_upgrade_complete_failed");
  }
}
function e4(e) {
  const t = e_(e);
  return db(t.upgradeSessionId), { cancelled: !0 };
}
async function t4(e, t) {
  let n;
  try {
    const { context: r, stagedEnvelope: i } = cb(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), s = xt(i).vmkWrapMeta;
    return Ms(), Cs(), St({ broadcast: !1, reason: "manual-lock" }), await ct(async (a) => {
      Xe(r.expiresAt, Date.now(), 33e4);
      const c = {
        kind: "standard-upgrade-key-verify",
        context: r,
        stagedEnvelope: i
      }, d = async (f) => {
        Xe(r.expiresAt, Date.now(), 33e4);
        const p = await Nt(c, a, f);
        if (a.aborted) throw Ce(a);
        if (p.kind !== "unlock")
          throw new g("authorization_result_invalid", "standard upgrade key verification unlock is missing");
        await Us({
          wrapMeta: s,
          currentRpId: Ze(),
          assertion: {
            prfOutput: te(p.prfOutput),
            prfSalt: te(p.prfSalt)
          },
          abortSignal: a,
          onCommitted: (h) => {
            n = h;
          }
        });
      }, l = t.takeAuthorizationWindow();
      if (l) {
        await d(l);
        return;
      }
      const u = ub(r);
      await ze(
        u,
        a,
        (f) => st({
          uiShowPending: ot,
          parentSurface: () => t.latestSurface(),
          visibilityTarget: f,
          requireParentSurface: !0
        }),
        () => d()
      );
    }), n?.assertCurrent(), await vi(
      async (a, c) => l_({
        context: r,
        stagedEnvelope: i,
        vmk: a,
        activeWrapMeta: c
      }),
      { expectedWrapMeta: s, renewOnSuccess: !1 }
    );
  } catch (r) {
    throw n?.lockIfCurrent({ broadcast: !1, reason: "manual-lock" }), Te(r, "standard_upgrade_verify_failed");
  } finally {
    n?.lockIfCurrent({ broadcast: !1, reason: "manual-lock" }), n?.release();
  }
}
let Ts = null, Gn = null, tu = null;
function Vs() {
  const e = tu;
  tu = null, e?.();
}
function n4(e) {
  Vs(), tu = FA(e);
}
function Zf() {
  Gn && Gn.abort(new g("authorization_cancelled", "passkey rotation superseded", !0));
  const e = new AbortController();
  return Gn = e, e;
}
function Yf(e) {
  Gn === e && (Gn = null);
}
function r4(e) {
  const t = Gn;
  Gn = null, t?.abort(new g("authorization_cancelled", e, !0));
}
function ro(e = !0) {
  const t = Ts;
  if (Ts = null, !!t && (clearTimeout(t.timer), t.cleanup(), e)) {
    t.handle.dismiss();
    try {
      t.handle.target.closed || t.handle.target.close();
    } catch {
    }
  }
}
function En(e = "passkey rotation cancelled") {
  r4(e), ro(!0), Vs(), jf(e);
}
function i4(e, t) {
  if (ro(!0), !t.isOpen()) return;
  const n = Vf(e), r = () => ro(!0);
  n.addEventListener("abort", r, { once: !0 });
  const i = setTimeout(() => {
    ro(!0), Vs(), jf("passkey rotation handoff timed out");
  }, lv);
  Ts = {
    rotationId: e,
    handle: t,
    timer: i,
    cleanup: () => n.removeEventListener("abort", r)
  };
}
function o4(e) {
  const t = Ts;
  if (t) {
    if (t.rotationId !== e) {
      ro(!0);
      return;
    }
    return Ts = null, clearTimeout(t.timer), t.cleanup(), t.handle;
  }
}
function zv(e) {
  const t = ye.getPinnedParentOrigin();
  if (!t)
    throw new g("invalid_payload", "legacy root requires a pinned parent origin");
  let n;
  try {
    n = new URL(t).hostname.toLowerCase();
  } catch {
    throw new g("invalid_payload", "pinned parent origin is invalid");
  }
  if (e.toLowerCase() !== n)
    throw new g("invalid_payload", "legacy root vaultHost does not match parent origin");
}
async function s4(e, t) {
  let n, r;
  try {
    const i = Kf(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    });
    dt(i.wrapMeta).root_meta === void 0 && zv(i.context.vaultHost), En("passkey rotation superseded"), Ms(), Cs(), St({ broadcast: !0, reason: "manual-lock" });
    const o = p8();
    r = Zf(), n4(Qu(i.wrapMeta));
    const s = !Lv();
    let a;
    if (await ct(
      async (f) => {
        const p = An([f, r.signal]);
        try {
          Ut(i.context.expiresAt);
          const h = {
            kind: "passkey-rotate-authorize",
            context: i.context,
            wrapMeta: i.wrapMeta
          }, w = async (b) => {
            Ut(i.context.expiresAt);
            const x = await Nt(
              h,
              p.signal,
              b,
              s ? {
                onKeepOpen: (S) => {
                  n?.dismiss(), n = S;
                }
              } : {}
            );
            if (p.signal.aborted) throw Ce(p.signal);
            if (x.kind !== "passkey-rotate-unlock")
              throw new g("authorization_result_invalid", "passkey rotation unlock result is missing");
            a = x;
          }, y = t.takeAuthorizationWindow();
          if (y) {
            await w(y);
            return;
          }
          const m = fb(i.context);
          await ze(
            m,
            p.signal,
            (b) => st({
              uiShowPending: ot,
              parentSurface: () => t.latestSurface(),
              visibilityTarget: b,
              requireParentSurface: !0
            }),
            () => w()
          );
        } finally {
          p.cleanup();
        }
      },
      { preservePasskeyRotateCustody: !0 }
    ), r.signal.aborted) throw Ce(r.signal);
    if (!a)
      throw new g("authorization_result_invalid", "passkey rotation unlock result is missing");
    const c = te(a.prfOutput), d = te(a.prfSalt);
    let l;
    try {
      if (r.signal.aborted) throw Ce(r.signal);
      l = await w8({
        context: i.context,
        wrapMeta: i.wrapMeta,
        assertion: a.assertion,
        prfOutput: c,
        prfSalt: d,
        expectedGeneration: o
      });
    } finally {
      c.fill(0), d.fill(0);
    }
    if (r.signal.aborted) throw Ce(r.signal);
    if (Vf(i.context.rotationId).addEventListener("abort", () => Vs(), { once: !0 }), n) {
      const f = n;
      n = void 0, i4(i.context.rotationId, f);
    }
    return l;
  } catch (i) {
    if (n) {
      n.dismiss();
      try {
        n.target.closed || n.target.close();
      } catch {
      }
      n = void 0;
    }
    throw r && Gn === r && En("passkey rotation authorize failed"), Te(i, "passkey_rotate_authorize_failed");
  } finally {
    r && Yf(r);
  }
}
async function a4(e, t) {
  let n, r, i, o, s, a = !1;
  try {
    n = yv(e), nl(n), r = h8(n.rotationId), i = Vf(n.rotationId), o = Date.now() + y8(n.rotationId), s = o4(n.rotationId);
  } catch (l) {
    throw En("passkey rotation create validation failed"), Te(l, "passkey_rotate_create_failed");
  }
  const c = Zf();
  let d;
  try {
    if (await ct(
      async (f) => {
        const p = An([f, i, c.signal]);
        try {
          nl(n);
          const h = {
            kind: "passkey-rotate-create",
            rotationId: n.rotationId,
            vaultHost: r,
            vaultUserHandle: n.vaultUserHandle,
            authzRegistrationOptions: n.authzRegistrationOptions,
            expiresAtMs: o
          }, w = async (b, x) => {
            nl(n);
            let S = !1;
            try {
              const E = await Nt(h, p.signal, b, {
                knownTarget: x,
                onPosted: () => {
                  S = !0;
                }
              });
              if (p.signal.aborted) throw Ce(p.signal);
              if (E.kind !== "passkey-rotate-created")
                throw new g("authorization_result_invalid", "passkey rotation creation result is missing");
              d = E;
            } catch (E) {
              throw x && !S && Wf(E) ? new Error("waiting-window-gone") : E;
            }
          };
          if (s?.isOpen())
            try {
              await w(s.id, s.target);
              return;
            } catch (b) {
              if (!(b instanceof Error && b.message === "waiting-window-gone")) throw b;
            }
          const y = t.takeAuthorizationWindow();
          if (y) {
            await w(y);
            return;
          }
          const m = pb(r);
          await ze(
            m,
            p.signal,
            (b) => st({
              uiShowPending: ot,
              parentSurface: () => t.latestSurface(),
              visibilityTarget: b,
              requireParentSurface: !0
            }),
            () => w()
          );
        } finally {
          p.cleanup();
        }
      },
      { preservePasskeyRotateCustody: !0 }
    ), c.signal.aborted) throw Ce(c.signal);
    if (!d)
      throw new g("authorization_result_invalid", "passkey rotation creation result is missing");
    const l = te(d.prfOutput), u = te(d.prfSalt);
    try {
      if (c.signal.aborted) throw Ce(c.signal);
      const f = await g8({
        rotationId: n.rotationId,
        serverNonce: n.serverNonce,
        vaultUserHandle: n.vaultUserHandle,
        rpId: Ze(),
        createdCredential: { credentialId: d.credentialId },
        prfOutput: l,
        prfSalt: u
      });
      return a = !0, {
        rotationId: f.rotationId,
        newWrapMeta: f.newWrapMeta,
        registration: d.registration,
        tag1: f.tag1
      };
    } finally {
      l.fill(0), u.fill(0);
    }
  } catch (l) {
    throw !a && Gn === c && En("passkey rotation create failed"), Te(l, "passkey_rotate_create_failed");
  } finally {
    if (Yf(c), s) {
      s.dismiss();
      try {
        s.target.closed || s.target.close();
      } catch {
      }
    }
    a && (Vs(), ro(!0));
  }
}
async function c4(e, t) {
  let n;
  try {
    if (bv())
      throw new g("rotation_fresh_sandbox_required", "verify in a fresh sandbox");
    const r = Ff(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    });
    dt(r.stagedNewWrapMeta).root_meta === void 0 && zv(r.context.vaultHost), Ms(), Cs(), St({ broadcast: !0, reason: "manual-lock" }), n = Zf();
    let i;
    if (await ct(
      async (a) => {
        const c = An([a, n.signal]);
        try {
          Ut(r.context.expiresAt);
          const d = {
            kind: "passkey-rotate-verify",
            context: r.context,
            stagedNewWrapMeta: r.stagedNewWrapMeta,
            sampleRecord: r.sampleRecord
          }, l = async (p) => {
            Ut(r.context.expiresAt);
            const h = await Nt(d, c.signal, p);
            if (c.signal.aborted) throw Ce(c.signal);
            if (h.kind !== "passkey-rotate-unlock")
              throw new g("authorization_result_invalid", "passkey rotation verification result is missing");
            i = h;
          }, u = t.takeAuthorizationWindow();
          if (u) {
            await l(u);
            return;
          }
          const f = hb(r.context);
          await ze(
            f,
            c.signal,
            (p) => st({
              uiShowPending: ot,
              parentSurface: () => t.latestSurface(),
              visibilityTarget: p,
              requireParentSurface: !0
            }),
            () => l()
          );
        } finally {
          c.cleanup();
        }
      },
      { preservePasskeyRotateCustody: !0 }
    ), n.signal.aborted) throw Ce(n.signal);
    if (!i)
      throw new g("authorization_result_invalid", "passkey rotation verification result is missing");
    const o = te(i.prfOutput), s = te(i.prfSalt);
    try {
      if (n.signal.aborted) throw Ce(n.signal);
      return await m8({
        context: r.context,
        stagedNewWrapMeta: r.stagedNewWrapMeta,
        sampleRecord: r.sampleRecord,
        assertion: i.assertion,
        prfOutput: o,
        prfSalt: s
      });
    } finally {
      o.fill(0), s.fill(0);
    }
  } catch (r) {
    throw Te(r, "passkey_rotate_verify_failed");
  } finally {
    n && Yf(n);
  }
}
function d4() {
  return En("passkey rotation cancelled"), { ok: !0 };
}
async function l4(e) {
  const t = hP(e);
  try {
    const n = await oE(t.webauthn);
    return { challengeId: t.challengeId, assertion: n };
  } catch (n) {
    throw Te(n, "delete_authz_failed");
  }
}
function u4() {
  const e = nu();
  if (e.get("mode") !== "setup") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && ud({ locale: t, theme: n });
  const r = e.get("id"), i = document.getElementById("page"), o = i?.querySelector(".card"), s = i?.querySelector("h1"), a = i?.querySelector(".sub"), c = i?.querySelector(".body");
  if (!r || !o || !s || !a || !c) return;
  document.body.classList.add("setup-mode"), ee(s, "setup.title"), ee(a, "setup.subtitle"), ee(c, "setup.topLevelBody");
  const d = document.createElement("button");
  d.type = "button", d.className = "action", ee(d, "setup.createPasskey");
  const l = document.createElement("p");
  l.className = "setup-status", ee(l, "setup.readyOnOrigin"), o.append(d, l);
  const u = new URLSearchParams(window.location.hash.slice(1)).get("req");
  if (!u) {
    d.disabled = !0, ee(l, "setup.requestMissing");
    return;
  }
  let f;
  try {
    f = PP(u);
  } catch {
    d.disabled = !0, ee(l, "setup.requestInvalid");
    return;
  }
  const p = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${Tv}${r}`), h = (w) => {
    const y = Te(w, "setup_create_failed"), m = {
      type: "setup-error",
      build: Ee,
      id: r,
      code: y.code,
      message: y.message,
      retryable: y.retryable
    };
    RP(r, y), p?.postMessage(m);
    try {
      window.opener?.postMessage(m, window.location.origin);
    } catch {
    }
    d.disabled = !1, ee(l, Re(y.message));
  };
  d.addEventListener("click", () => {
    d.disabled = !0, ee(l, "setup.passkeyPrompt");
    let w;
    try {
      w = rf({
        rpId: Ze(),
        vaultUserHandle: f.vaultUserHandle,
        displayName: f.displayName,
        authzCreationOptions: f.authzCreationOptions
      });
    } catch (y) {
      h(y);
      return;
    }
    w.then((y) => {
      const m = { type: "setup-created", build: Ee, id: r, result: y };
      BP(r, y), p?.postMessage(m);
      try {
        window.opener?.postMessage(m, window.location.origin);
      } catch {
      }
      ee(l, "setup.created"), setTimeout(() => window.close(), 250);
    }).catch(h);
  });
}
function f4() {
  const e = nu();
  if (e.get("mode") !== "authorize") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && ud({ locale: t, theme: n });
  const r = e.get("id"), o = document.getElementById("page")?.querySelector(".card"), s = o?.querySelector(".body");
  if (!r || !o || !s || (s.classList.add("waiting"), ee(s, window.opener ? "authorize.waiting" : "authorize.waitingLong"), !window.opener)) return;
  const a = () => {
    const S = window.opener;
    if (!S) return [];
    const E = [S];
    try {
      for (let $ = 0; $ < S.frames.length; $ += 1) E.push(S.frames[$]);
    } catch {
    }
    return E;
  };
  let c = null;
  const d = (S) => {
    try {
      c?.postMessage(S, window.location.origin);
    } catch {
    }
  };
  let l = !1, u = !1, f = "none", p = null, h = null, w = null;
  const y = setTimeout(() => ee(s, "authorize.waitingLong"), iP), m = () => {
    if (!l)
      for (const S of u ? c ? [c] : [] : a())
        try {
          S.postMessage({ type: "authorization-ready", build: Ee, id: r }, window.location.origin);
        } catch {
        }
  }, b = (S) => {
    if (l) return;
    l = !0, w && clearInterval(w), h && clearTimeout(h), clearTimeout(y), s.classList.remove("waiting"), document.body.classList.add("setup-mode");
    const E = new AbortController(), $ = u;
    if (!(!$ || (f === "passkey-rotate" ? "kind" in S && S.kind === "passkey-rotate-create" && S.rotationId === p : "kind" in S ? S.kind === "protected-display" : S.passkey === "none" && !S.keepOpen))) {
      d({ type: "authorization-error", build: Ee, id: r, code: "authorization_request_invalid", message: "authorization follow-up is not allowed", retryable: !1 }), setTimeout(() => window.close(), 250);
      return;
    }
    const U = !$ && ("kind" in S && S.kind === "passkey-rotate-authorize" && S.keepOpen === !0 || !("kind" in S) && S.keepOpen === !0);
    U || window.removeEventListener("message", x);
    const R = (k) => {
      window.removeEventListener("message", x);
      const v = Te(k, k instanceof Error && k.message === "operation-cancelled" ? "authorization_cancelled" : "authorization_failed");
      d({
        type: "authorization-error",
        build: Ee,
        id: r,
        code: v.code,
        message: v.message,
        retryable: v.retryable
      }), setTimeout(() => window.close(), 250);
    }, N = (k, v) => {
      k.then(
        () => {
          try {
            d({ type: "authorization-approved", build: Ee, id: r, result: v() }), U ? K() : setTimeout(() => window.close(), 250);
          } catch (A) {
            R(A);
          }
        },
        R
      );
    }, K = () => {
      const k = "kind" in S && S.kind === "passkey-rotate-authorize";
      if (u = !0, f = k ? "passkey-rotate" : "legacy", p = k ? S.context.rotationId : null, l = !1, k) {
        const v = h_(), A = bo(v.title, v.subtitle);
        A.body.classList.add("waiting"), ee(A.body, v.status), h = setTimeout(() => {
          l = !0, w && clearInterval(w), window.removeEventListener("message", x), A.body.classList.remove("waiting"), window.close();
        }, lv);
      } else {
        const v = bo("authorize.continuingTitle", "kind" in S ? Re("") : S.prompt.subtitle);
        v.body.classList.add("waiting"), ee(v.body, "authorize.continuing"), h = setTimeout(() => {
          l = !0, w && clearInterval(w), window.removeEventListener("message", x), v.body.classList.remove("waiting"), ee(v.body, "authorize.continueInAvibe"), setTimeout(() => window.close(), sP);
        }, oP);
      }
      m(), w = setInterval(m, 500);
    };
    if ("kind" in S && S.kind === "protected-display") {
      const k = Math.min(Date.now() + Un, S.notAfter ?? Number.POSITIVE_INFINITY);
      if (k <= Date.now()) {
        R(new g("authorization_window_timeout", "the unlocked session already ended", !0));
        return;
      }
      const v = () => E.abort(new g("authorization_window_timeout", "secure window display expired", !0)), A = () => {
        Date.now() >= k && v();
      }, O = () => E.abort(new g("authorization_window_closed", "secure window was closed", !0)), _ = setTimeout(v, Math.max(0, k - Date.now()));
      window.addEventListener("pagehide", O, { once: !0 });
      for (const B of ["pageshow", "focus", "visibilitychange"]) window.addEventListener(B, A);
      const P = U8({
        name: S.name,
        abortSignal: E.signal,
        rows: S.rows.map((B) => {
          const C = B.copyChallenge;
          return {
            label: B.label,
            value: new TextEncoder().encode(B.value),
            ...B.fieldType !== void 0 ? { fieldType: B.fieldType } : {},
            ...C ? {
              prepareCopy: async (L) => {
                await Fy({ wrapMeta: S.wrapMeta, challenge: C, abortSignals: [L, E.signal] });
              }
            } : {}
          };
        })
      }).finally(() => {
        clearTimeout(_), window.removeEventListener("pagehide", O);
        for (const B of ["pageshow", "focus", "visibilitychange"]) window.removeEventListener(B, A);
      });
      N(P, () => ({ kind: "displayed" }));
      return;
    }
    if ("kind" in S) {
      if (S.kind === "protected-hd-wallet") {
        let A;
        const O = () => E.abort(new g("authorization_cancelled", "protected HD window closed", !0)), _ = setTimeout(() => E.abort(new g("authorization_window_timeout", "protected HD window expired", !0)), gi(S));
        window.addEventListener("pagehide", O, { once: !0 });
        const P = N8(S, E.signal, eP).then((B) => {
          A = B;
        }).catch((B) => {
          throw Vm(B) || B instanceof Error && ["operation-cancelled", "passkey-cancelled"].includes(B.message) ? new g("authorization_cancelled", "protected HD operation cancelled", !0) : B;
        }).finally(() => {
          clearTimeout(_), window.removeEventListener("pagehide", O);
        });
        N(P, () => {
          if (E.signal.aborted) throw Ce(E.signal);
          if (gi(S), !A) throw new g("authorization_result_invalid", "protected HD result is missing");
          return A;
        });
        return;
      }
      if (S.kind === "standard-reveal") {
        let A;
        try {
          A = mn(S.context);
        } catch (C) {
          R(C);
          return;
        }
        let O;
        const _ = Ym(S.context, { hideCancel: window.self === window.top }), P = () => E.abort(new g("authorization_window_closed", "authorization window closed", !0)), B = setTimeout(
          () => E.abort(new g("standard_reveal_context_expired", "reveal authorization has expired", !0)),
          A
        );
        window.addEventListener("pagehide", P, { once: !0 }), N(
          ze(
            _,
            E.signal,
            (C) => st({
              uiShowPending: ot,
              visibilityTarget: C,
              requireParentSurface: !0
            }),
            async () => {
              mn(S.context), O = await zT(S.context, E.signal);
            }
          ).finally(() => {
            clearTimeout(B), window.removeEventListener("pagehide", P);
          }),
          () => {
            if (!O) throw new g("authorization_result_invalid", "standard reveal assertion is missing");
            return { kind: "assertion", assertion: O };
          }
        );
        return;
      }
      if (S.kind === "standard-upgrade") {
        let A;
        try {
          A = Jt(S.context);
        } catch (C) {
          R(C);
          return;
        }
        let O;
        const _ = Xm(S.context, { hideCancel: window.self === window.top }), P = () => E.abort(new g("authorization_window_closed", "authorization window closed", !0)), B = setTimeout(
          () => E.abort(new g("standard_upgrade_context_expired", "upgrade authorization has expired", !0)),
          A
        );
        window.addEventListener("pagehide", P, { once: !0 }), N(
          ze(
            _,
            E.signal,
            (C) => st({
              uiShowPending: ot,
              visibilityTarget: C,
              requireParentSurface: !0
            }),
            async () => {
              Jt(S.context), O = await XT(S.context, E.signal, S.prfUnlock);
            }
          ).finally(() => {
            clearTimeout(B), window.removeEventListener("pagehide", P);
          }),
          () => {
            if (!O) throw new g("authorization_result_invalid", "standard upgrade assertion is missing");
            return O;
          }
        );
        return;
      }
      if (S.kind === "standard-upgrade-key") {
        let A;
        try {
          A = Xe(S.context.expiresAt);
        } catch (C) {
          R(C);
          return;
        }
        let O;
        const _ = lb(S.context, { hideCancel: window.self === window.top }), P = () => E.abort(new g("authorization_window_closed", "authorization window closed", !0)), B = setTimeout(
          () => E.abort(new g("standard_upgrade_context_expired", "upgrade authorization has expired", !0)),
          A
        );
        window.addEventListener("pagehide", P, { once: !0 }), N(
          ze(
            _,
            E.signal,
            (C) => st({
              uiShowPending: ot,
              visibilityTarget: C,
              requireParentSurface: !0
            }),
            async () => {
              Xe(S.context.expiresAt), O = await n_(S.context, E.signal, S.prfUnlock);
            }
          ).finally(() => {
            clearTimeout(B), window.removeEventListener("pagehide", P);
          }),
          () => {
            if (!O) throw new g("authorization_result_invalid", "standard upgrade key assertion is missing");
            return O;
          }
        );
        return;
      }
      if (S.kind === "standard-upgrade-key-verify") {
        let A, O;
        try {
          A = Xe(S.context.expiresAt, Date.now(), 33e4), O = xt(S.stagedEnvelope).vmkWrapMeta;
        } catch (L) {
          R(L);
          return;
        }
        let _;
        const P = ub(S.context, { hideCancel: window.self === window.top }), B = () => E.abort(new g("authorization_window_closed", "authorization window closed", !0)), C = setTimeout(
          () => E.abort(new g("standard_upgrade_context_expired", "upgrade verification has expired", !0)),
          A
        );
        window.addEventListener("pagehide", B, { once: !0 }), N(
          ze(
            P,
            E.signal,
            (L) => st({
              uiShowPending: ot,
              visibilityTarget: L,
              requireParentSurface: !0
            }),
            async () => {
              Xe(S.context.expiresAt, Date.now(), 33e4);
              const L = Kn(O), M = await yo(L, Ze(), E.signal);
              try {
                _ = {
                  kind: "unlock",
                  prfOutput: X(M.prfOutput),
                  prfSalt: X(M.prfSalt)
                };
              } finally {
                M.prfOutput.fill(0);
              }
            }
          ).finally(() => {
            clearTimeout(C), window.removeEventListener("pagehide", B);
          }),
          () => {
            if (!_) throw new g("authorization_result_invalid", "standard upgrade key verification unlock is missing");
            return _;
          }
        );
        return;
      }
      if (S.kind === "passkey-rotate-authorize") {
        let A;
        try {
          A = Ut(S.context.expiresAt);
        } catch (C) {
          R(C);
          return;
        }
        let O;
        const _ = fb(S.context, { hideCancel: window.self === window.top }), P = () => E.abort(new g("authorization_window_closed", "authorization window closed", !0)), B = setTimeout(
          () => E.abort(new g("context_expired", "passkey rotation expired", !0)),
          A
        );
        window.addEventListener("pagehide", P, { once: !0 }), N(
          ze(
            _,
            E.signal,
            (C) => st({
              uiShowPending: ot,
              visibilityTarget: C,
              requireParentSurface: !0
            }),
            async () => {
              const C = Ut(S.context.expiresAt), L = Kn(S.wrapMeta), M = uv(S.context), z = await bc(L, Ze(), M, E.signal, C);
              try {
                O = {
                  kind: "passkey-rotate-unlock",
                  assertion: z.assertion,
                  prfOutput: X(z.prfOutput),
                  prfSalt: X(z.prfSalt)
                };
              } finally {
                z.prfOutput.fill(0);
              }
            }
          ).finally(() => {
            clearTimeout(B), window.removeEventListener("pagehide", P);
          }),
          () => {
            if (!O) throw new g("authorization_result_invalid", "passkey rotation unlock result is missing");
            return O;
          }
        );
        return;
      }
      if (S.kind === "passkey-rotate-create") {
        const A = S.expiresAtMs - Date.now();
        if (!Number.isFinite(A) || A <= 0) {
          R(new g("context_expired", "passkey rotation expired", !0));
          return;
        }
        let O;
        const _ = pb(S.vaultHost, { hideCancel: window.self === window.top }), P = () => E.abort(new g("authorization_window_closed", "authorization window closed", !0)), B = setTimeout(
          () => E.abort(new g("context_expired", "passkey rotation expired", !0)),
          A
        );
        window.addEventListener("pagehide", P, { once: !0 }), N(
          ze(
            _,
            E.signal,
            (C) => st({
              uiShowPending: ot,
              visibilityTarget: C,
              requireParentSurface: !0
            }),
            async () => {
              if (Date.now() >= S.expiresAtMs)
                throw new g("context_expired", "passkey rotation expired", !0);
              const C = cm();
              try {
                const L = await cE({
                  rpId: Ze(),
                  vaultUserHandle: S.vaultUserHandle,
                  displayName: "Avibe Vault",
                  authzCreationOptions: S.authzRegistrationOptions,
                  prfSalt: C,
                  abortSignal: E.signal
                });
                try {
                  O = {
                    kind: "passkey-rotate-created",
                    credentialId: L.credentialId,
                    registration: L.authzRegistration,
                    prfOutput: X(L.prfOutput),
                    prfSalt: X(L.prfSalt)
                  };
                } finally {
                  L.prfOutput.fill(0);
                }
              } finally {
                C.fill(0);
              }
            }
          ).finally(() => {
            clearTimeout(B), window.removeEventListener("pagehide", P);
          }),
          () => {
            if (!O) throw new g("authorization_result_invalid", "passkey rotation creation result is missing");
            return O;
          }
        );
        return;
      }
      if (S.kind === "passkey-rotate-verify") {
        let A;
        try {
          A = Ut(S.context.expiresAt);
        } catch (C) {
          R(C);
          return;
        }
        let O;
        const _ = hb(S.context, { hideCancel: window.self === window.top }), P = () => E.abort(new g("authorization_window_closed", "authorization window closed", !0)), B = setTimeout(
          () => E.abort(new g("context_expired", "passkey rotation expired", !0)),
          A
        );
        window.addEventListener("pagehide", P, { once: !0 }), N(
          ze(
            _,
            E.signal,
            (C) => st({
              uiShowPending: ot,
              visibilityTarget: C,
              requireParentSurface: !0
            }),
            async () => {
              const C = Ut(S.context.expiresAt), L = Kn(S.stagedNewWrapMeta), M = fv(S.context), z = await bc(L, Ze(), M, E.signal, C);
              try {
                O = {
                  kind: "passkey-rotate-unlock",
                  assertion: z.assertion,
                  prfOutput: X(z.prfOutput),
                  prfSalt: X(z.prfSalt)
                };
              } finally {
                z.prfOutput.fill(0);
              }
            }
          ).finally(() => {
            clearTimeout(B), window.removeEventListener("pagehide", P);
          }),
          () => {
            if (!O) throw new g("authorization_result_invalid", "passkey rotation verification result is missing");
            return O;
          }
        );
        return;
      }
      if (S.kind !== "signing-policy-downgrade") {
        R(new g("authorization_request_invalid", "authorization request kind is invalid"));
        return;
      }
      try {
        Ur(S.context);
      } catch (A) {
        R(A);
        return;
      }
      let k;
      const v = qm(S.context);
      N(
        ze(
          v,
          E.signal,
          (A) => st({
            uiShowPending: ot,
            visibilityTarget: A,
            requireParentSurface: !0
          }),
          async () => {
            Ur(S.context), k = await OT(S.context, E.signal);
          }
        ),
        () => {
          if (!k) throw new g("authorization_result_invalid", "policy assertion is missing");
          return { kind: "assertion", assertion: k };
        }
      );
      return;
    }
    let T = { kind: "confirmed" };
    const I = async () => {
      if (S.passkey === "none") return;
      if (S.passkey === "uv") {
        if (!S.prompt.challenge) throw new g("invalid_payload", "authorization challenge is missing");
        await Fy({
          wrapMeta: S.wrapMeta,
          challenge: S.prompt.challenge,
          abortSignals: [E.signal]
        });
        return;
      }
      const k = await yo(Kn(S.wrapMeta), Ze(), E.signal);
      T = {
        kind: "unlock",
        prfOutput: X(k.prfOutput),
        prfSalt: X(k.prfSalt)
      }, k.prfOutput.fill(0);
    };
    N(ze(J0(S.prompt), E.signal, void 0, I), () => T);
  }, x = (S) => {
    if (S.origin !== window.location.origin) return;
    const E = S.data;
    if (!E || E.id !== r || !zi(E.build)) return;
    if (E.type === "authorization-dismiss") {
      u && !l && S.source === c && (l = !0, w && clearInterval(w), h && clearTimeout(h), window.removeEventListener("message", x), window.close());
      return;
    }
    if (E.type !== "authorization-request" || l) return;
    const $ = u ? S.source === c ? c : void 0 : a().find((H) => H === S.source);
    if ($) {
      c = $;
      try {
        b(mP(E.request));
      } catch (H) {
        const U = Te(H, "authorization_request_invalid");
        d({
          type: "authorization-error",
          build: Ee,
          id: r,
          code: U.code,
          message: U.message,
          retryable: U.retryable
        });
      }
    }
  };
  window.addEventListener("message", x), m(), w = setInterval(m, 500);
}
function p4() {
  if (window.self !== window.top || nu().has("mode")) return;
  const e = document.querySelector("#page .body");
  e && ee(e, "sandbox.intro");
}
ye.register("handshake", (e) => {
  const t = e ?? {}, n = typeof t.expectedBuildHash == "string" ? t.expectedBuildHash : null;
  if (typeof t.parentOrigin != "string" || typeof t.nonce != "string" || t.nonce.length < 16)
    throw new g("invalid_handshake", "handshake must include parentOrigin and nonce");
  if (n !== null && n !== Ee.buildHash)
    throw new g("build_hash_mismatch", "sandbox build hash does not match parent expectation");
  const r = cP(t.appearance);
  r && ud(r);
  const i = Dy ? et() : Xu(t.policy === void 0 ? void 0 : Yu(t.policy));
  return Dy = !0, {
    accepted: !0,
    channel: Zr,
    version: 2,
    sandboxOrigin: window.location.origin,
    build: Ee,
    policy: i
  };
});
ye.register("set-appearance", (e) => (ud(Pv(e)), { accepted: !0 }));
ye.register("status", (e) => {
  const t = uP(e);
  try {
    t.wrapMeta && Lt(t.wrapMeta);
    const n = Lt(), r = et();
    return {
      ...n,
      policy: r,
      session: {
        ...n.expiresAt !== void 0 ? { expiresAt: n.expiresAt } : {},
        strict: r.strictApprovals
      }
    };
  } catch (n) {
    throw Te(n, "invalid_wrap_meta");
  }
});
ye.register("setup", $P);
ye.register("unlock", UP);
ye.register("lock", () => (Ms(), Cs(), En("vault locked"), { ...St({ broadcast: !0, reason: "manual-lock" }), policy: et() }));
ye.register("seal", HP);
ye.register("sealHdWallet", LP);
ye.register("reveal", NP);
ye.register("sign", zP);
ye.register("approveRelease", MP);
ye.register("deleteAuthzAssertion", l4);
ye.register("authorizeSigningPolicyDowngrade", KP);
ye.register("authorizeStandardReveal", jP);
ye.register("beginStandardUpgrade", VP);
ye.register("authorizeStandardUpgrade", WP);
ye.register("completeStandardUpgrade", GP);
ye.register("cancelStandardUpgrade", ZP);
ye.register("beginStandardUpgradeKey", YP);
ye.register("authorizeStandardUpgradeKey", JP);
ye.register("completeStandardUpgradeKey", QP);
ye.register("cancelStandardUpgradeKey", e4);
ye.register("verifyStandardUpgradeKey", t4);
ye.register("authorizePasskeyRotate", s4);
ye.register("createReplacementPasskey", a4);
ye.register("verifyReplacementPasskey", c4);
ye.register("cancelPasskeyRotate", d4);
ed(() => En("vault lifecycle reset"));
k_((e) => {
  e.preservePasskeyRotateCustody || En("superseded by another vault operation");
});
KA((e) => ye.emit("vault.state", e));
w_((e) => ye.emit(e));
await Zv();
ye.start();
window.addEventListener("pagehide", () => {
  Ms(), Cs(), En("sandbox unloaded"), JA();
});
window.addEventListener("beforeunload", () => {
  En("passkey rotation interrupted by unload");
});
u4();
f4();
p4();
window.self !== window.top && document.body.classList.add("embedded");
const Mv = globalThis.crypto, h4 = { webcrypto: Mv }, Dv = /* @__PURE__ */ Object.freeze(/* @__PURE__ */ Object.defineProperty({
  __proto__: null,
  default: h4,
  webcrypto: Mv
}, Symbol.toStringTag, { value: "Module" }));
export {
  mP as decodeAuthorizationRequest,
  gP as serializeAuthorizationRequest
};
