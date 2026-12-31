function im(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array" && "BYTES_PER_ELEMENT" in e && e.BYTES_PER_ELEMENT === 1;
}
function er(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(`${n}expected number, got ${typeof e}`);
  }
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new RangeError(`${n}expected integer >= 0, got ${e}`);
  }
}
function tr(e, t, n = "") {
  const r = im(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const a = n && `"${n}" `, s = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`, d = a + "expected Uint8Array" + s + ", got " + c;
    throw r ? new RangeError(d) : new TypeError(d);
  }
  return e;
}
function om(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new TypeError("Hash must wrapped by utils.createHasher");
  if (er(e.outputLen), er(e.blockLen), e.outputLen < 1)
    throw new Error('"outputLen" must be >= 1');
  if (e.blockLen < 1)
    throw new Error('"blockLen" must be >= 1');
}
function Jo(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function Df(e, t) {
  tr(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new RangeError('"digestInto() output" expected to be of length >=' + n);
}
function b1(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function nr(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Dl(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Kn(e, t) {
  return e << 32 - t | e >>> t;
}
function Qs(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const v1 = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function k1(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function x1(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = k1(e[t]);
  return e;
}
const Gh = v1 ? (e) => e : x1, am = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", _1 = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function Ff(e) {
  if (tr(e), am)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += _1[e[n]];
  return t;
}
const dr = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function Zh(e) {
  if (e >= dr._0 && e <= dr._9)
    return e - dr._0;
  if (e >= dr.A && e <= dr.F)
    return e - (dr.A - 10);
  if (e >= dr.a && e <= dr.f)
    return e - (dr.a - 10);
}
function jf(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  if (am)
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
    const a = Zh(e.charCodeAt(o)), s = Zh(e.charCodeAt(o + 1));
    if (a === void 0 || s === void 0) {
      const c = e[o] + e[o + 1];
      throw new RangeError('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = a * 16 + s;
  }
  return r;
}
function S1(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    tr(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
function rl(e, t = {}) {
  const n = (i, o) => e(o).update(i).digest(), r = e(void 0);
  return n.outputLen = r.outputLen, n.blockLen = r.blockLen, n.canXOF = r.canXOF, n.create = (i) => e(i), Object.assign(n, t), Object.freeze(n);
}
function Vf(e = 32) {
  er(e, "bytesLength");
  const t = typeof globalThis == "object" ? globalThis.crypto : null;
  if (typeof t?.getRandomValues != "function")
    throw new Error("crypto.getRandomValues must be defined");
  if (e > 65536)
    throw new RangeError(`"bytesLength" expected <= 65536, got ${e}`);
  return t.getRandomValues(new Uint8Array(e));
}
const sm = (e) => ({
  // Current NIST hashAlgs suffixes used here fit in one DER subidentifier octet.
  // Larger suffix values would need base-128 OID encoding and a different length byte.
  oid: Uint8Array.from([6, 9, 96, 134, 72, 1, 101, 3, 4, 2, e])
});
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Ae = (e, t, n) => tr(e, t, n), cm = er, J = Ff, on = (...e) => S1(...e), Qe = (e) => jf(e), Wf = im, qf = (e) => Vf(e), od = /* @__PURE__ */ BigInt(0), Lu = /* @__PURE__ */ BigInt(1);
function bi(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function Gf(e) {
  if (typeof e == "bigint") {
    if (!Nc(e))
      throw new RangeError("positive bigint expected, got " + e);
  } else
    cm(e);
  return e;
}
function ad(e, t = "") {
  if (typeof e != "number") {
    const n = t && `"${t}" `;
    throw new TypeError(n + "expected number, got type=" + typeof e);
  }
  if (!Number.isSafeInteger(e)) {
    const n = t && `"${t}" `;
    throw new RangeError(n + "expected safe integer, got " + e);
  }
}
function ec(e) {
  const t = Gf(e).toString(16);
  return t.length & 1 ? "0" + t : t;
}
function dm(e) {
  if (typeof e != "string")
    throw new TypeError("hex string expected, got " + typeof e);
  return e === "" ? od : BigInt("0x" + e);
}
function Ls(e) {
  return dm(Ff(e));
}
function Qo(e) {
  return dm(Ff(zu(tr(e)).reverse()));
}
function Zf(e, t) {
  if (er(t), t === 0)
    throw new RangeError("zero length");
  e = Gf(e);
  const n = e.toString(16);
  if (n.length > t * 2)
    throw new RangeError("number too large");
  return jf(n.padStart(t * 2, "0"));
}
function lm(e, t) {
  return Zf(e, t).reverse();
}
function oe(e, t) {
  if (e = Ae(e), t = Ae(t), e.length !== t.length)
    return !1;
  let n = 0;
  for (let r = 0; r < e.length; r++)
    n |= e[r] ^ t[r];
  return n === 0;
}
function zu(e) {
  return Uint8Array.from(Ae(e));
}
function A1(e) {
  if (typeof e != "string")
    throw new TypeError("ascii string expected, got " + typeof e);
  return Uint8Array.from(e, (t, n) => {
    const r = t.charCodeAt(0);
    if (t.length !== 1 || r > 127)
      throw new RangeError(`string contains non-ASCII character "${e[n]}" with code ${r} at position ${n}`);
    return r;
  });
}
const Nc = (e) => typeof e == "bigint" && od <= e;
function E1(e, t, n) {
  return Nc(e) && Nc(t) && Nc(n) && t <= e && e < n;
}
function sd(e, t, n, r) {
  if (!E1(t, n, r))
    throw new RangeError("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function Yf(e) {
  if (e < od)
    throw new Error("expected non-negative bigint, got " + e);
  let t;
  for (t = 0; e > od; e >>= Lu, t += 1)
    ;
  return t;
}
const Xf = (e) => (Lu << BigInt(e)) - Lu;
function I1(e, t, n) {
  if (er(e, "hashLen"), er(t, "qByteLen"), typeof n != "function")
    throw new TypeError("hmacFn must be a function");
  const r = (g) => new Uint8Array(g), i = Uint8Array.of(), o = Uint8Array.of(0), a = Uint8Array.of(1), s = 1e3;
  let c = r(e), d = r(e), l = 0;
  const u = () => {
    c.fill(1), d.fill(0), l = 0;
  }, f = (...g) => n(d, on(c, ...g)), p = (g = i) => {
    d = f(o, g), c = f(), g.length !== 0 && (d = f(a, g), c = f());
  }, w = () => {
    if (l++ >= s)
      throw new Error("drbg: tried max amount of iterations");
    let g = 0;
    const b = [];
    for (; g < t; ) {
      c = f();
      const v = c.slice();
      b.push(v), g += c.length;
    }
    return on(...b);
  };
  return (g, b) => {
    u(), p(g);
    let v;
    for (; (v = b(w())) === void 0; )
      p();
    return u(), v;
  };
}
function ma(e, t = {}, n = {}) {
  if (Object.prototype.toString.call(e) !== "[object Object]")
    throw new TypeError("expected valid options object");
  function r(o, a, s) {
    if (!s && a !== "function" && !Object.hasOwn(e, o))
      throw new TypeError(`param "${o}" is invalid: expected own property`);
    const c = e[o];
    if (s && c === void 0)
      return;
    const d = typeof c;
    if (d !== a || c === null)
      throw new TypeError(`param "${o}" is invalid: expected ${a}, got ${d}`);
  }
  const i = (o, a) => Object.entries(o).forEach(([s, c]) => r(s, c, a));
  i(t, !1), i(n, !0);
}
const Yh = () => {
  throw new Error("not implemented");
}, ri = "avibe.vault.crypto", ii = 2, pe = {
  sandboxVersion: "0.1.0",
  // Resource hashes are the authority; this source-input identity additionally
  // binds ready/handshake and same-release top-level ceremony pairing.
  buildHash: "f97de79176370dcf3051854254aaaf283fe8a57365ce9fbf711e0746da7c72f3"
};
function um(e) {
  if (!il(e)) return;
  const { up: t, uv: n, be: r, bs: i } = e;
  if (!(typeof t != "boolean" || typeof n != "boolean" || typeof r != "boolean" || typeof i != "boolean"))
    return { up: t, uv: n, be: r, bs: i };
}
function io(e) {
  if (!il(e)) return;
  const t = um(e.auth_flags), { factor_match: n, copy_index: r } = e, i = {};
  return t && (i.auth_flags = t), (n === "matched" || n === "unmatched" || n === "unknown") && (i.factor_match = n), n === "matched" && typeof r == "number" && Number.isInteger(r) && r >= 0 && r < 4294967295 && (i.copy_index = r), t || i.factor_match ? i : void 0;
}
function Xh(e) {
  if (!Array.isArray(e) || e.length === 0 || e.length > 16) return;
  const t = /* @__PURE__ */ new Set();
  for (const n of e) {
    if (typeof n != "number" || !Number.isInteger(n) || n < 0 || n >= 16) return;
    t.add(n);
  }
  return t.size > 0 ? Array.from(t).sort((n, r) => n - r) : void 0;
}
function Jh(e) {
  if (!Array.isArray(e) || e.length === 0 || e.length > 16) return;
  const t = /* @__PURE__ */ new Map(), n = [];
  for (const o of e) {
    const a = io(o);
    if (!a) return;
    a.copy_index !== void 0 ? t.set(a.copy_index, a) : n.push(a);
  }
  const i = [...Array.from(t.entries()).sort((o, a) => o[0] - a[0]).map(([, o]) => o), ...n];
  return i.length > 0 ? i : void 0;
}
function Qh(e) {
  switch (e) {
    case "passkey_wrong_credential":
      return "passkey credential mismatch: the authenticator returned a different passkey than the one registered for this vault";
    case "passkey_uv_missing":
      return "passkey user verification missing: the authenticator did not verify the user";
    case "passkey_prf_mismatch":
      return "passkey PRF mismatch: the passkey returned a different key than the one that protects this vault";
    default:
      return;
  }
}
class h extends Error {
  code;
  retryable;
  diagnostics;
  driftedCopyIndices;
  driftedDiagnostics;
  madePasskey;
  constructor(t, n, r = !1, i, o) {
    const a = Qh(t);
    super(a ?? n ?? t), this.code = t, this.retryable = r, a && (this.diagnostics = io(i)), t === "passkey_prf_mismatch" && (this.driftedCopyIndices = Xh(o?.driftedCopyIndices), this.driftedDiagnostics = Jh(o?.driftedDiagnostics)), t === "passkey_rotate_expired" && typeof o?.madePasskey == "boolean" && (this.madePasskey = o.madePasskey);
  }
  toPayload() {
    const t = Qh(this.code), n = t ? io(this.diagnostics) : void 0, r = this.code === "passkey_prf_mismatch" ? Xh(this.driftedCopyIndices) : void 0, i = this.code === "passkey_prf_mismatch" ? Jh(this.driftedDiagnostics) : void 0;
    return {
      code: this.code,
      message: t ?? this.message,
      retryable: this.retryable,
      ...n ? { diagnostics: n } : {},
      ...r ? { driftedCopyIndices: r } : {},
      ...i ? { driftedDiagnostics: i } : {},
      ...this.code === "passkey_rotate_expired" && typeof this.madePasskey == "boolean" ? { madePasskey: this.madePasskey } : {}
    };
  }
}
function ey(e) {
  let t;
  try {
    t = new URL(e);
  } catch {
    return !1;
  }
  const n = t.hostname.toLowerCase();
  return n === "localhost" || n === "127.0.0.1" || n === "::1" || n === "[::1]" ? t.protocol === "http:" || t.protocol === "https:" : !!(t.protocol === "https:" && (n === "avibe.bot" || n.endsWith(".avibe.bot")));
}
function P1(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return t.channel === ri && t.version === ii && typeof t.id == "string" && t.id.length > 0 && typeof t.op == "string";
}
const C1 = /^[A-Za-z0-9_-]{16,128}$/;
function il(e) {
  return typeof e == "object" && e !== null;
}
function T1(e) {
  return il(e) ? e.channel === ri && e.version === ii && e.kind === "event" && e.event === "confirm.surface" : !1;
}
class O1 {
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
        channel: ri,
        version: ii,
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
      channel: ri,
      version: ii,
      build: pe,
      capabilities: {
        operations: Array.from(this.handlers.keys())
      }
    });
  }
  async onMessage(t) {
    if (window.parent === window || t.source !== window.parent || !ey(t.origin)) return;
    if (T1(t.data)) {
      if (t.origin === this.pinnedParentOrigin && t.source === this.pinnedSource) {
        const c = t.data.surface ?? t.data.payload;
        c !== void 0 && this.recordParentSurfaceEvent(t.data, c);
      }
      return;
    }
    if (!P1(t.data)) return;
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
    if (n.authorizationWindow !== void 0 && (typeof n.authorizationWindow != "string" || !C1.test(n.authorizationWindow))) {
      this.reply(t.source, this.fail(n.id, "invalid_payload", "authorizationWindow is invalid")), r && this.clearPin();
      return;
    }
    let o = n.authorizationWindow;
    const a = {
      ...n.surface !== void 0 ? { surface: this.parentSurface(n.surface) } : {}
    };
    this.activeSurfaceSlots.set(n.id, a);
    const s = {
      ...a.surface ? { surface: a.surface } : {},
      latestSurface: () => a.surface,
      takeAuthorizationWindow: () => {
        const c = o;
        return o = void 0, c;
      }
    };
    try {
      const c = await i(n.payload, s);
      this.reply(t.source, {
        channel: ri,
        version: ii,
        id: n.id,
        ok: !0,
        result: c
      });
    } catch (c) {
      const d = c instanceof h ? c.toPayload() : { code: "internal_error", retryable: !1 };
      this.reply(t.source, { channel: ri, version: ii, id: n.id, ok: !1, error: d }), r && this.clearPin();
    } finally {
      this.activeSurfaceSlots.delete(n.id);
    }
  }
  validateInitialHandshake(t, n) {
    if (t.op !== "handshake" || !il(t.payload)) return null;
    const r = t.payload.parentOrigin, i = t.payload.nonce;
    return typeof r != "string" || r !== n || !ey(r) || typeof i != "string" || i.length < 16 || i.length > 256 ? null : i;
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
    return { channel: ri, version: ii, id: t, ok: !1, error: { code: n, message: r, retryable: i } };
  }
  reply(t, n) {
    !t || this.pinnedParentOrigin === null || t.postMessage(n, this.pinnedParentOrigin);
  }
  postToParent(t, n) {
    t.postMessage(n, "*");
  }
}
function Jf() {
  return new URLSearchParams((window.location.hash ?? "").slice(1));
}
function fm(e, t, n, r = {}) {
  const i = new URL(window.location.href);
  return pe.buildHash !== "dev" && (i.pathname = `/v/${pe.buildHash}/index.html`), i.search = "", i.hash = new URLSearchParams({ mode: e, id: t, ...n, ...r }).toString(), i.toString();
}
function di(e) {
  if (!e || typeof e != "object") return !1;
  const t = e;
  return t.buildHash === pe.buildHash && t.sandboxVersion === pe.sandboxVersion;
}
async function R1() {
  if (pe.buildHash === "dev") return;
  const e = new URL(window.location.href);
  if (e.pathname !== `/v/${pe.buildHash}/index.html` || e.search)
    throw new Error("Sandbox release document URL mismatch");
  const t = document.querySelectorAll('link[rel="stylesheet"]');
  if (t.length !== 1 || !t[0].integrity.startsWith("sha256-") || !t[0].href.startsWith(`${e.origin}/v/${pe.buildHash}/assets/`))
    throw new Error("Sandbox release stylesheet is not pinned");
  const n = t[0];
  n.sheet || await new Promise((r, i) => {
    const o = () => s(new Error("Sandbox release stylesheet failed integrity or loading")), a = () => n.sheet ? s() : o(), s = (d) => {
      clearTimeout(c), n.removeEventListener("load", a), n.removeEventListener("error", o), window.removeEventListener("load", a), window.removeEventListener("pagehide", o), d ? i(d) : r();
    }, c = setTimeout(o, 1e4);
    n.addEventListener("load", a, { once: !0 }), n.addEventListener("error", o, { once: !0 }), window.addEventListener("load", a, { once: !0 }), window.addEventListener("pagehide", o, { once: !0 }), (n.sheet || document.readyState === "complete") && a();
  });
}
class Rn extends Error {
  constructor(t) {
    let n;
    t instanceof Error ? n = t.message : typeof t == "string" ? n = t : n = "", super(n), this.name = this.constructor.name;
  }
}
class Nn extends Rn {
}
class Mc extends Rn {
}
class tc extends Rn {
}
class B1 extends Rn {
}
class K1 extends Rn {
}
class $1 extends Rn {
}
class U1 extends Rn {
}
class L1 extends Rn {
}
class z1 extends Rn {
}
class H1 extends Rn {
}
class Qf extends Rn {
}
const N1 = {}, pm = M1(globalThis, N1);
function M1(e, t) {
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
      return [...r.filter((a) => !o.has(a)), ...i];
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
async function D1() {
  if (pm !== void 0 && globalThis.crypto !== void 0)
    return globalThis.crypto.subtle;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => w1);
    return e.subtle;
  } catch (e) {
    throw new Qf(e);
  }
}
class ep {
  constructor() {
    Object.defineProperty(this, "_api", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    });
  }
  async _setup() {
    this._api === void 0 && (this._api = await D1());
  }
}
const Lr = {
  Base: 0,
  Psk: 1,
  Auth: 2,
  AuthPsk: 3
}, ty = {
  DhkemX25519HkdfSha256: 32
}, hm = {
  HkdfSha256: 1
}, tp = {
  Aes128Gcm: 1,
  Aes256Gcm: 2,
  ExportOnly: 65535
}, cd = 8192, F1 = 268435456, ny = 32, Ot = /* @__PURE__ */ new Uint8Array(0), Mn = 0n, vo = 1n, nc = 2n, j1 = /* @__PURE__ */ new Uint8Array([
  75,
  69,
  77,
  0,
  0
]), ry = /* @__PURE__ */ new Uint8Array([
  72,
  80,
  75,
  69,
  45,
  118,
  49
]);
function Dc(e) {
  return new Uint8Array(Ue(e));
}
function Ue(e) {
  return e instanceof ArrayBuffer ? e : ArrayBuffer.isView(e) ? new Uint8Array(e.buffer, e.byteOffset, e.byteLength).slice().buffer : new Uint8Array(e).slice().buffer;
}
class V1 extends ep {
  constructor() {
    super(), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: hm.HkdfSha256
    }), Object.defineProperty(this, "hashSize", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: 0
    }), Object.defineProperty(this, "_suiteId", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: Ot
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
    return r.set(ry, 0), r.set(this._suiteId, 7), r.set(t, 7 + this._suiteId.byteLength), r.set(n, 7 + this._suiteId.byteLength + t.byteLength), r;
  }
  buildLabeledInfo(t, n, r) {
    this._checkInit();
    const i = new Uint8Array(9 + this._suiteId.byteLength + t.byteLength + n.byteLength);
    return i.set(new Uint8Array([0, r]), 0), i.set(ry, 2), i.set(this._suiteId, 9), i.set(t, 9 + this._suiteId.byteLength), i.set(n, 9 + this._suiteId.byteLength + t.byteLength), i;
  }
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : Ue(t);
    if (r.byteLength !== this.hashSize)
      throw new Nn("The salt length must be the same as the hashSize");
    const i = Ue(n), o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
  async expand(t, n, r) {
    await this._setup();
    const i = Ue(t), o = await this._api.importKey("raw", i, this.algHash, !1, [
      "sign"
    ]), a = new ArrayBuffer(r), s = new Uint8Array(a);
    let c = Ot;
    const d = Dc(n), l = new Uint8Array(1);
    if (r > 255 * this.hashSize)
      throw new Error("Entropy limit reached");
    const u = new Uint8Array(this.hashSize + d.length + 1);
    for (let f = 1, p = 0; p < s.length; f++)
      l[0] = f, u.set(c, 0), u.set(d, c.length), u.set(l, c.length + d.length), c = new Uint8Array(await this._api.sign("HMAC", o, u.slice(0, c.length + d.length + 1))), s.length - p >= c.length ? (s.set(c, p), p += c.length) : (s.set(c.slice(0, s.length - p), p), p += s.length - p);
    return a;
  }
  async extractAndExpand(t, n, r, i) {
    await this._setup();
    const o = Ue(n), a = await this._api.importKey("raw", o, "HKDF", !1, ["deriveBits"]);
    return await this._api.deriveBits({
      name: "HKDF",
      hash: this.algHash.hash,
      salt: Ue(t),
      info: Ue(r)
    }, a, i * 8);
  }
  async labeledExtract(t, n, r) {
    return await this.extract(t, this.buildLabeledIkm(n, r));
  }
  async labeledExpand(t, n, r, i) {
    return await this.expand(t, this.buildLabeledInfo(n, r, i), i);
  }
  _checkInit() {
    if (this._suiteId === Ot)
      throw new Error("Not initialized. Call init()");
  }
}
class ym extends V1 {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: hm.HkdfSha256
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
const Ta = (e) => typeof e == "object" && e !== null && typeof e.privateKey == "object" && typeof e.publicKey == "object";
function qa(e, t) {
  if (t <= 0)
    throw new Error("i2Osp: too small size");
  if (e >= 256 ** t)
    throw new Error("i2Osp: too large integer");
  const n = new Uint8Array(t);
  for (let r = 0; r < t && e; r++)
    n[t - (r + 1)] = e % 256, e = Math.floor(e / 256);
  return n;
}
function rc(e, t) {
  const n = new Uint8Array(e.length + t.length);
  return n.set(e, 0), n.set(t, e.length), n;
}
function iy(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = atob(t), r = new Uint8Array(n.length);
  for (let i = 0; i < n.length; i++)
    r[i] = n.charCodeAt(i);
  return r;
}
async function W1() {
  if (typeof pm < "u" && globalThis.crypto !== void 0)
    return globalThis.crypto;
  try {
    const { webcrypto: e } = await Promise.resolve().then(() => w1);
    return e;
  } catch {
    throw new Error("failed to load Crypto");
  }
}
function q1(e, t) {
  if (e.byteLength !== t.byteLength)
    throw new Error("xor: different length inputs");
  const n = new Uint8Array(e.byteLength);
  for (let r = 0; r < e.byteLength; r++)
    n[r] = e[r] ^ t[r];
  return n;
}
const G1 = /* @__PURE__ */ new Uint8Array([
  101,
  97,
  101,
  95,
  112,
  114,
  107
]), Z1 = /* @__PURE__ */ new Uint8Array([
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
function Y1(e, t, n) {
  const r = new Uint8Array(e.length + t.length + n.length);
  return r.set(e, 0), r.set(t, e.length), r.set(n, e.length + t.length), r;
}
class X1 {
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
    const i = new Uint8Array(j1);
    i.set(qa(this.id, 2), 3), this._kdf.init(i);
  }
  async serializePublicKey(t) {
    return await this._prim.serializePublicKey(t);
  }
  async deserializePublicKey(t) {
    return await this._prim.deserializePublicKey(Ue(t));
  }
  async serializePrivateKey(t) {
    return await this._prim.serializePrivateKey(t);
  }
  async deserializePrivateKey(t) {
    return await this._prim.deserializePrivateKey(Ue(t));
  }
  async importKey(t, n, r = !0) {
    return await this._prim.importKey(t, n, r);
  }
  async generateKeyPair() {
    return await this._prim.generateKeyPair();
  }
  async deriveKeyPair(t) {
    const n = Ue(t);
    if (n.byteLength > cd)
      throw new Nn("Too long ikm");
    return await this._prim.deriveKeyPair(n);
  }
  async encap(t) {
    let n;
    t.ekm === void 0 ? n = await this.generateKeyPair() : Ta(t.ekm) ? n = t.ekm : n = await this.deriveKeyPair(t.ekm);
    const r = await this._prim.serializePublicKey(n.publicKey), i = await this._prim.serializePublicKey(t.recipientPublicKey);
    try {
      let o;
      if (t.senderKey === void 0)
        o = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey));
      else {
        const c = Ta(t.senderKey) ? t.senderKey.privateKey : t.senderKey, d = new Uint8Array(await this._prim.dh(n.privateKey, t.recipientPublicKey)), l = new Uint8Array(await this._prim.dh(c, t.recipientPublicKey));
        o = rc(d, l);
      }
      let a;
      if (t.senderKey === void 0)
        a = rc(new Uint8Array(r), new Uint8Array(i));
      else {
        const c = Ta(t.senderKey) ? t.senderKey.publicKey : await this._prim.derivePublicKey(t.senderKey), d = await this._prim.serializePublicKey(c);
        a = Y1(new Uint8Array(r), new Uint8Array(i), new Uint8Array(d));
      }
      const s = await this._generateSharedSecret(o, a);
      return {
        enc: r,
        sharedSecret: s
      };
    } catch (o) {
      throw new B1(o);
    }
  }
  async decap(t) {
    const n = Ue(t.enc), r = await this._prim.deserializePublicKey(n), i = Ta(t.recipientKey) ? t.recipientKey.privateKey : t.recipientKey, o = Ta(t.recipientKey) ? t.recipientKey.publicKey : await this._prim.derivePublicKey(t.recipientKey), a = await this._prim.serializePublicKey(o);
    try {
      let s;
      if (t.senderPublicKey === void 0)
        s = new Uint8Array(await this._prim.dh(i, r));
      else {
        const d = new Uint8Array(await this._prim.dh(i, r)), l = new Uint8Array(await this._prim.dh(i, t.senderPublicKey));
        s = rc(d, l);
      }
      let c;
      if (t.senderPublicKey === void 0)
        c = rc(new Uint8Array(n), new Uint8Array(a));
      else {
        const d = await this._prim.serializePublicKey(t.senderPublicKey);
        c = new Uint8Array(n.byteLength + a.byteLength + d.byteLength), c.set(new Uint8Array(n), 0), c.set(new Uint8Array(a), n.byteLength), c.set(new Uint8Array(d), n.byteLength + a.byteLength);
      }
      return await this._generateSharedSecret(s, c);
    } catch (s) {
      throw new K1(s);
    }
  }
  async _generateSharedSecret(t, n) {
    const r = this._kdf.buildLabeledIkm(G1, t), i = this._kdf.buildLabeledInfo(Z1, n, this.secretSize);
    return await this._kdf.extractAndExpand(Ot, r, i, this.secretSize);
  }
}
const ic = ["deriveBits"], J1 = /* @__PURE__ */ new Uint8Array([
  100,
  107,
  112,
  95,
  112,
  114,
  107
]), Q1 = /* @__PURE__ */ new Uint8Array([115, 107]);
class ko {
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
class e2 {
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
      return Promise.reject(new Mc(n));
    }
  }
  async deserializePublicKey(t) {
    try {
      return await this._importRawKey(Ue(t), !0);
    } catch (n) {
      throw new tc(n);
    }
  }
  serializePrivateKey(t) {
    try {
      return Promise.resolve(t.key.buffer);
    } catch (n) {
      return Promise.reject(new Mc(n));
    }
  }
  async deserializePrivateKey(t) {
    try {
      return await this._importRawKey(Ue(t), !1);
    } catch (n) {
      throw new tc(n);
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
      throw new tc(i);
    }
  }
  async generateKeyPair() {
    try {
      const t = await this._curve.utils.randomSecretKey(), n = new ko(this._algName, t, "private", ic);
      return { publicKey: await this.derivePublicKey(n), privateKey: n };
    } catch (t) {
      throw new Qf(t);
    }
  }
  async deriveKeyPair(t) {
    try {
      const n = Ue(t), r = await this._hkdf.labeledExtract(Ot.buffer, J1, new Uint8Array(n)), i = await this._hkdf.labeledExpand(r, Q1, Ot, this._nSk), o = new ko(this._algName, new Uint8Array(i), "private", ic);
      return {
        privateKey: o,
        publicKey: await this.derivePublicKey(o)
      };
    } catch (n) {
      throw new H1(n);
    }
  }
  derivePublicKey(t) {
    try {
      const n = this._curve.getPublicKey(t.key);
      return Promise.resolve(new ko(this._algName, n, "public"));
    } catch (n) {
      return Promise.reject(new tc(n));
    }
  }
  dh(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t.key, n.key).buffer);
    } catch (r) {
      return Promise.reject(new Mc(r));
    }
  }
  _importRawKey(t, n) {
    return new Promise((r, i) => {
      n && t.byteLength !== this._nPk && i(new Error("Invalid length of the key")), !n && t.byteLength !== this._nSk && i(new Error("Invalid length of the key")), r(new ko(this._algName, new Uint8Array(t), n ? "public" : "private", n ? [] : ic));
    });
  }
  _importJWK(t, n) {
    return new Promise((r, i) => {
      t.kty !== "OKP" && i(new Error(`Invalid kty: ${t.kty}`)), t.crv !== this._algName && i(new Error(`Invalid crv: ${t.crv}`)), n ? (typeof t.d < "u" && i(new Error("Invalid key: `d` should not be set")), typeof t.x != "string" && i(new Error("Invalid key: `x` not found")), r(new ko(this._algName, iy(t.x), "public"))) : (typeof t.d != "string" && i(new Error("Invalid key: `d` not found")), r(new ko(this._algName, iy(t.d), "private", ic)));
    });
  }
}
const t2 = ["encrypt", "decrypt"];
function n2(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function ds(e, t = "") {
  if (!Number.isSafeInteger(e) || e < 0) {
    const n = t && `"${t}" `;
    throw new Error(`${n}expected integer >0, got ${e}`);
  }
}
function _r(e, t, n = "") {
  const r = n2(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const a = n && `"${n}" `, s = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(a + "expected Uint8Array" + s + ", got " + c);
  }
  return e;
}
function dd(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function r2(e, t) {
  _r(e, void 0, "digestInto() output");
  const n = t.outputLen;
  if (e.length < n)
    throw new Error('"digestInto() output" expected to be of length >=' + n);
}
function i2(e) {
  if (typeof e == "bigint") {
    if (!Fc(e))
      throw new Error("positive bigint expected, got " + e);
  } else
    ds(e);
  return e;
}
function ld(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
const o2 = /* @__PURE__ */ new Uint32Array([287454020]), a2 = /* @__PURE__ */ new Uint8Array(o2.buffer);
a2[0];
function Fl(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function $n(e, t) {
  return e << 32 - t | e >>> t;
}
const wm = /* @ts-ignore: to use toHex */ typeof Uint8Array.from([]).toHex == "function" && // @ts-ignore: to use fromHex
typeof Uint8Array.fromHex == "function", s2 = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0")), c2 = [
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
function d2(e) {
  if (_r(e), wm)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += s2[e[n]];
  return t;
}
const lr = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function Hu(e) {
  if (e >= lr._0 && e <= lr._9)
    return e - lr._0;
  if (e >= lr.A && e <= lr.F)
    return e - (lr.A - 10);
  if (e >= lr.a && e <= lr.f)
    return e - (lr.a - 10);
}
function l2(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (wm)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const a = Hu(e.charCodeAt(o)), s = Hu(e.charCodeAt(o + 1));
    if (a === void 0 || s === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = a * 16 + s;
  }
  return r;
}
function u2(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  let t = Mn;
  for (let n = 0; n < e.length; n++) {
    const r = Hu(e.charCodeAt(n));
    if (r === void 0)
      throw new Error('hex string expected, got non-hex character "' + e[n] + '" at index ' + n);
    t = t << 4n | c2[r];
  }
  return t;
}
function f2(e) {
  ds(e, "numberToBigint");
  let t = e, n = Mn, r = 1n;
  for (; t > 0; )
    t % 2 === 1 && (n += r), t = Math.floor(t / 2), r <<= 1n;
  return n;
}
function oy(e) {
  return u2(d2(Nu(_r(e)).reverse()));
}
function p2(e, t) {
  ds(t), e = i2(e);
  const n = l2(e.toString(16).padStart(t * 2, "0"));
  if (n.length !== t)
    throw new Error("number too large");
  return n;
}
function h2(e, t) {
  return p2(e, t).reverse();
}
function Nu(e) {
  return Uint8Array.from(e);
}
function Fc(e) {
  return typeof e == "bigint" && Mn <= e;
}
function y2(e, t, n) {
  return Fc(e) && Fc(t) && Fc(n) && t <= e && e < n;
}
function ay(e, t, n, r) {
  if (!y2(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function w2(e, t = {}, n = {}) {
  if (!e || typeof e != "object")
    throw new Error("expected valid options object");
  function r(o, a, s) {
    const c = e[o];
    if (s && c === void 0)
      return;
    const d = typeof c;
    if (d !== a || c === null)
      throw new Error(`param "${o}" is invalid: expected ${a}, got ${d}`);
  }
  const i = (o, a) => Object.entries(o).forEach(([s, c]) => r(s, c, a));
  i(t, !1), i(n, !0);
}
async function g2(e = 32) {
  const t = await W1(), n = new Uint8Array(e);
  return t.getRandomValues(n), n;
}
function m2(e) {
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
function b2(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash must wrapped by utils.createHasher");
  ds(e.outputLen), ds(e.blockLen);
}
function v2(e, t = {}) {
  const n = (o, a) => e(a).update(o).digest(), r = e(void 0), i = Object.assign(n, {
    outputLen: r.outputLen,
    blockLen: r.blockLen,
    create: (o) => e(o),
    ...t
  });
  return Object.freeze(i);
}
let gm = class {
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
    }), b2(t), _r(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), ld(i);
  }
  update(t) {
    return dd(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    dd(this), _r(t, this.outputLen, "output"), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.oHash.outputLen);
    return this.digestInto(t), t;
  }
  _cloneInto(t) {
    t ||= Object.create(Object.getPrototypeOf(this), {});
    const { oHash: n, iHash: r, finished: i, destroyed: o, blockLen: a, outputLen: s } = this;
    return t = t, t.finished = i, t.destroyed = o, t.blockLen = a, t.outputLen = s, t.oHash = n._cloneInto(t.oHash), t.iHash = r._cloneInto(t.iHash), t;
  }
  clone() {
    return this._cloneInto();
  }
  destroy() {
    this.destroyed = !0, this.oHash.destroy(), this.iHash.destroy();
  }
};
const mm = (e, t, n) => new gm(e, t).update(n).digest();
mm.create = (e, t) => new gm(e, t);
function k2(e, t, n) {
  return e & t ^ ~e & n;
}
function x2(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let _2 = class {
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
    }), this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Fl(this.buffer);
  }
  update(t) {
    dd(this), _r(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let a = 0; a < o; ) {
      const s = Math.min(i - this.pos, o - a);
      if (s === i) {
        const c = Fl(t);
        for (; i <= o - a; a += i)
          this.process(c, a);
        continue;
      }
      r.set(t.subarray(a, a + s), this.pos), this.pos += s, a += s, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    dd(this), r2(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: a } = this;
    n[a++] = 128, ld(this.buffer.subarray(a)), this.padOffset > i - a && (this.process(r, 0), a = 0);
    for (let u = a; u < i; u++)
      n[u] = 0;
    r.setBigUint64(i - 8, f2(this.length * 8), o), this.process(r, 0);
    const s = Fl(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen must be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      s.setUint32(4 * u, l[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t ||= new this.constructor(), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: a, pos: s } = this;
    return t.destroyed = a, t.finished = o, t.length = i, t.pos = s, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
};
const zr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), S2 = /* @__PURE__ */ Uint32Array.from([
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
]), Hr = /* @__PURE__ */ new Uint32Array(64);
let A2 = class extends _2 {
  constructor(t) {
    super(64, t, 8, !1);
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: a, G: s, H: c } = this;
    return [t, n, r, i, o, a, s, c];
  }
  set(t, n, r, i, o, a, s, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = a | 0, this.G = s | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      Hr[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = Hr[u - 15], p = Hr[u - 2], w = $n(f, 7) ^ $n(f, 18) ^ f >>> 3, y = $n(p, 17) ^ $n(p, 19) ^ p >>> 10;
      Hr[u] = y + Hr[u - 7] + w + Hr[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: a, E: s, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = $n(s, 6) ^ $n(s, 11) ^ $n(s, 25), p = l + f + k2(s, c, d) + S2[u] + Hr[u] | 0, y = ($n(r, 2) ^ $n(r, 13) ^ $n(r, 22)) + x2(r, i, o) | 0;
      l = d, d = c, c = s, s = a + p | 0, a = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, a = a + this.D | 0, s = s + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, a, s, c, d, l);
  }
  roundClean() {
    ld(Hr);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), ld(this.buffer);
  }
}, E2 = class extends A2 {
  constructor() {
    super(32), Object.defineProperty(this, "A", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zr[0] | 0
    }), Object.defineProperty(this, "B", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zr[1] | 0
    }), Object.defineProperty(this, "C", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zr[2] | 0
    }), Object.defineProperty(this, "D", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zr[3] | 0
    }), Object.defineProperty(this, "E", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zr[4] | 0
    }), Object.defineProperty(this, "F", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zr[5] | 0
    }), Object.defineProperty(this, "G", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zr[6] | 0
    }), Object.defineProperty(this, "H", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: zr[7] | 0
    });
  }
};
const I2 = /* @__PURE__ */ v2(
  () => new E2(),
  /* @__PURE__ */ m2(1)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function bm(e, t) {
  const n = e % t;
  return n >= Mn ? n : t + n;
}
function mn(e, t, n) {
  let r = e;
  for (; t-- > Mn; )
    r *= r, r %= n;
  return r;
}
function P2(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function C2(e) {
  return w2(e, {
    adjustScalarBytes: "function",
    powPminus2: "function"
  }), Object.freeze({ ...e });
}
function T2(e) {
  const t = C2(e), { P: n, type: r, adjustScalarBytes: i, powPminus2: o, randomBytes: a } = t, s = r === "x25519";
  if (!s && r !== "x448")
    throw new Error("invalid type");
  const c = a || g2, d = s ? 255n : 448n, l = s ? 32 : 56, u = s ? 9n : 5n, f = s ? 121665n : 39081n, p = s ? nc ** 254n : nc ** 447n, w = s ? 8n * nc ** 251n - vo : 4n * nc ** 445n - vo, y = p + w + vo, g = (_) => bm(_, n), b = v(u);
  function v(_) {
    return h2(g(_), l);
  }
  function k(_) {
    const S = Nu(_r(_, l, "uCoordinate"));
    return s && (S[31] &= 127), g(oy(S));
  }
  function m(_) {
    return oy(i(Nu(_r(_, l, "scalar"))));
  }
  function x(_, S) {
    const O = F(k(S), m(_));
    if (O === Mn)
      throw new Error("invalid private or public key received");
    return v(O);
  }
  function P(_) {
    return x(_, b);
  }
  const R = P, $ = x;
  function T(_, S, O) {
    const L = g(_ * (S - O));
    return S = g(S - L), O = g(O + L), { x_2: S, x_3: O };
  }
  function F(_, S) {
    ay("u", _, Mn, n), ay("scalar", S, p, y);
    const O = S, L = _;
    let C = vo, A = Mn, B = _, K = vo, H = Mn;
    for (let j = d - 1n; j >= Mn; j--) {
      const M = O >> j & vo;
      H ^= M, { x_2: C, x_3: B } = T(H, C, B), { x_2: A, x_3: K } = T(H, A, K), H = M;
      const D = C + A, z = g(D * D), U = C - A, N = g(U * U), W = z - N, Y = B + K, X = B - K, Q = g(X * D), de = g(Y * U), re = Q + de, Ve = Q - de;
      B = g(re * re), K = g(L * g(Ve * Ve)), C = g(z * N), A = g(W * (z + g(f * W)));
    }
    ({ x_2: C, x_3: B } = T(H, C, B)), { x_2: A, x_3: K } = T(H, A, K);
    const Z = o(A);
    return g(C * Z);
  }
  const q = {
    secretKey: l,
    publicKey: l,
    seed: l
  }, I = async (_) => (_ === void 0 && (_ = await c(l)), _r(_, q.seed, "seed"), _), E = { randomSecretKey: I };
  return Object.freeze({
    keygen: P2(I, R),
    getSharedSecret: $,
    getPublicKey: R,
    scalarMult: x,
    scalarMultBase: P,
    utils: E,
    GuBytes: b.slice(),
    lengths: q
  });
}
class O2 extends ep {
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
    }), this._rawKey = Ue(t);
  }
  async seal(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: Ue(t),
      additionalData: Ue(r)
    };
    return await this._api.encrypt(i, this._key, Ue(n));
  }
  async open(t, n, r) {
    await this._setupKey();
    const i = {
      name: "AES-GCM",
      iv: Ue(t),
      additionalData: Ue(r)
    };
    return await this._api.decrypt(i, this._key, Ue(n));
  }
  async _setupKey() {
    if (this._key !== void 0)
      return;
    await this._setup();
    const t = await this._importKey(this._rawKey);
    new Uint8Array(this._rawKey).fill(0), this._key = t;
  }
  async _importKey(t) {
    return await this._api.importKey("raw", t, { name: "AES-GCM" }, !0, t2);
  }
}
class R2 {
  constructor() {
    Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: tp.Aes128Gcm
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
    return new O2(t);
  }
}
class B2 extends R2 {
  constructor() {
    super(...arguments), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: tp.Aes256Gcm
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
function sy() {
  return new Promise((e, t) => {
    t(new Qf("Not supported"));
  });
}
const K2 = new Uint8Array([115, 101, 99]);
class np {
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
    return await sy();
  }
  async open(t, n) {
    return await sy();
  }
  async export(t, n) {
    const r = Ue(t);
    if (r.byteLength > cd)
      throw new Nn("Too long exporter context");
    try {
      return await this._kdf.labeledExpand(this.exporterSecret, K2, new Uint8Array(r), n);
    } catch (i) {
      throw new $1(i);
    }
  }
}
class $2 extends np {
}
class U2 extends np {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), this.enc = i;
  }
}
class vm extends np {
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
    const n = qa(t.seq, t.baseNonce.byteLength);
    return q1(t.baseNonce, n).buffer;
  }
  incrementSeq(t) {
    if (t.seq > Number.MAX_SAFE_INTEGER)
      throw new z1("Message limit reached");
    t.seq += 1;
  }
}
var L2 = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, z2 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, jc;
class km {
  constructor() {
    jc.set(this, Promise.resolve());
  }
  async lock() {
    let t;
    const n = new Promise((i) => {
      t = i;
    }), r = L2(this, jc, "f");
    return z2(this, jc, n, "f"), await r, t;
  }
}
jc = /* @__PURE__ */ new WeakMap();
var cy = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, H2 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, Na;
class N2 extends vm {
  constructor() {
    super(...arguments), Na.set(this, void 0);
  }
  async open(t, n = Ot.buffer) {
    H2(this, Na, cy(this, Na, "f") ?? new km(), "f");
    const r = await cy(this, Na, "f").lock();
    let i;
    try {
      i = await this._ctx.key.open(this.computeNonce(this._ctx), Ue(t), Ue(n));
    } catch (o) {
      throw new L1(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
Na = /* @__PURE__ */ new WeakMap();
var dy = function(e, t, n, r) {
  if (n === "a" && !r) throw new TypeError("Private accessor was defined without a getter");
  if (typeof t == "function" ? e !== t || !r : !t.has(e)) throw new TypeError("Cannot read private member from an object whose class did not declare it");
  return n === "m" ? r : n === "a" ? r.call(e) : r ? r.value : t.get(e);
}, M2 = function(e, t, n, r, i) {
  if (r === "m") throw new TypeError("Private method is not writable");
  if (r === "a" && !i) throw new TypeError("Private accessor was defined without a setter");
  if (typeof t == "function" ? e !== t || !i : !t.has(e)) throw new TypeError("Cannot write private member to an object whose class did not declare it");
  return r === "a" ? i.call(e, n) : i ? i.value = n : t.set(e, n), n;
}, Ma;
class D2 extends vm {
  constructor(t, n, r, i) {
    super(t, n, r), Object.defineProperty(this, "enc", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: void 0
    }), Ma.set(this, void 0), this.enc = i;
  }
  async seal(t, n = Ot.buffer) {
    M2(this, Ma, dy(this, Ma, "f") ?? new km(), "f");
    const r = await dy(this, Ma, "f").lock();
    let i;
    try {
      i = await this._ctx.key.seal(this.computeNonce(this._ctx), Ue(t), Ue(n));
    } catch (o) {
      throw new U1(o);
    } finally {
      r();
    }
    return this.incrementSeq(this._ctx), i;
  }
}
Ma = /* @__PURE__ */ new WeakMap();
const F2 = new Uint8Array([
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
]), j2 = new Uint8Array([101, 120, 112]), V2 = new Uint8Array([
  105,
  110,
  102,
  111,
  95,
  104,
  97,
  115,
  104
]), W2 = new Uint8Array([107, 101, 121]), q2 = new Uint8Array([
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
]), G2 = new Uint8Array([115, 101, 99, 114, 101, 116]), Z2 = new Uint8Array([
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
class Y2 extends ep {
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
      throw new Nn("KemId cannot be used");
    if (this._kem = t.kem, typeof t.kdf == "number")
      throw new Nn("KdfId cannot be used");
    if (this._kdf = t.kdf, typeof t.aead == "number")
      throw new Nn("AeadId cannot be used");
    this._aead = t.aead, this._suiteId = new Uint8Array(Z2), this._suiteId.set(qa(this._kem.id, 2), 4), this._suiteId.set(qa(this._kdf.id, 2), 6), this._suiteId.set(qa(this._aead.id, 2), 8), this._kdf.init(this._suiteId);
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
    return t.psk !== void 0 ? r = t.senderKey !== void 0 ? Lr.AuthPsk : Lr.Psk : r = t.senderKey !== void 0 ? Lr.Auth : Lr.Base, await this._keyScheduleS(r, n.sharedSecret, n.enc, t);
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
    return t.psk !== void 0 ? r = t.senderPublicKey !== void 0 ? Lr.AuthPsk : Lr.Psk : r = t.senderPublicKey !== void 0 ? Lr.Auth : Lr.Base, await this._keyScheduleR(r, n, t);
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
  async seal(t, n, r = Ot.buffer) {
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
  async open(t, n, r = Ot.buffer) {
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
    const i = r.psk === void 0 ? Ot : Dc(r.psk.id), o = await this._kdf.labeledExtract(Ot, q2, i), a = r.info === void 0 ? Ot : Dc(r.info), s = await this._kdf.labeledExtract(Ot, V2, a), c = new Uint8Array(1 + o.byteLength + s.byteLength);
    c.set(new Uint8Array([t]), 0), c.set(new Uint8Array(o), 1), c.set(new Uint8Array(s), 1 + o.byteLength);
    const d = r.psk === void 0 ? Ot : Dc(r.psk.key), l = this._kdf.buildLabeledIkm(G2, d), u = this._kdf.buildLabeledInfo(j2, c, this._kdf.hashSize), f = await this._kdf.extractAndExpand(n, l, u, this._kdf.hashSize);
    if (this._aead.id === tp.ExportOnly)
      return { aead: this._aead, exporterSecret: f };
    const p = this._kdf.buildLabeledInfo(W2, c, this._aead.keySize), w = await this._kdf.extractAndExpand(n, l, p, this._aead.keySize), y = this._kdf.buildLabeledInfo(F2, c, this._aead.nonceSize), g = await this._kdf.extractAndExpand(n, l, y, this._aead.nonceSize);
    return {
      aead: this._aead,
      exporterSecret: f,
      key: w,
      baseNonce: new Uint8Array(g),
      seq: 0
    };
  }
  async _keyScheduleS(t, n, r, i) {
    const o = await this._keySchedule(t, n, i);
    return o.key === void 0 ? new U2(this._api, this._kdf, o.exporterSecret, r) : new D2(this._api, this._kdf, o, r);
  }
  async _keyScheduleR(t, n, r) {
    const i = await this._keySchedule(t, n, r);
    return i.key === void 0 ? new $2(this._api, this._kdf, i.exporterSecret) : new N2(this._api, this._kdf, i);
  }
  _validateInputLength(t) {
    if (t.info !== void 0 && t.info.byteLength > F1)
      throw new Nn("Too long info");
    if (t.psk !== void 0) {
      if (t.psk.key.byteLength < ny)
        throw new Nn(`PSK must have at least ${ny} bytes`);
      if (t.psk.key.byteLength > cd)
        throw new Nn("Too long psk.key");
      if (t.psk.id.byteLength > cd)
        throw new Nn("Too long psk.id");
    }
  }
}
class X2 extends Y2 {
}
let J2 = class extends ym {
};
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Q2 = 1n, ly = 2n, e_ = 3n, t_ = 5n, xm = 0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffedn;
function n_(e) {
  const t = 10n, n = 20n, r = 40n, i = 80n, o = xm, s = e * e % o * e % o, c = mn(s, ly, o) * s % o, d = mn(c, Q2, o) * e % o, l = mn(d, t_, o) * d % o, u = mn(l, t, o) * l % o, f = mn(u, n, o) * u % o, p = mn(f, r, o) * f % o, w = mn(p, i, o) * p % o, y = mn(w, i, o) * p % o, g = mn(y, t, o) * l % o;
  return { pow_p_5_8: mn(g, ly, o) * e % o, b2: s };
}
function r_(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const i_ = /* @__PURE__ */ (() => {
  const e = xm;
  return T2({
    P: e,
    type: "x25519",
    powPminus2: (t) => {
      const { pow_p_5_8: n, b2: r } = n_(t);
      return bm(mn(n, e_, e) * r, e);
    },
    adjustScalarBytes: r_
  });
})();
class o_ extends ym {
  async extract(t, n) {
    await this._setup();
    const r = t.byteLength === 0 ? new ArrayBuffer(this.hashSize) : Ue(t), i = Ue(n);
    if (r.byteLength !== this.hashSize)
      return mm(I2, new Uint8Array(r), new Uint8Array(i)).buffer;
    const o = await this._api.importKey("raw", r, this.algHash, !1, [
      "sign"
    ]);
    return await this._api.sign("HMAC", o, i);
  }
}
class a_ extends e2 {
  constructor(t) {
    super("X25519", 32, i_, t);
  }
  derive(t, n) {
    try {
      return Promise.resolve(this._curve.getSharedSecret(t, n));
    } catch (r) {
      return Promise.reject(new Mc(r));
    }
  }
}
class s_ extends X1 {
  constructor() {
    const t = new o_();
    super(ty.DhkemX25519HkdfSha256, new a_(t), t), Object.defineProperty(this, "id", {
      enumerable: !0,
      configurable: !0,
      writable: !0,
      value: ty.DhkemX25519HkdfSha256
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
function c_(e, t, n) {
  return e & t ^ ~e & n;
}
function d_(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let rp = class {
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
    this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Dl(this.buffer);
  }
  update(t) {
    Jo(this), tr(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let a = 0; a < o; ) {
      const s = Math.min(i - this.pos, o - a);
      if (s === i) {
        const c = Dl(t);
        for (; i <= o - a; a += i)
          this.process(c, a);
        continue;
      }
      r.set(t.subarray(a, a + s), this.pos), this.pos += s, a += s, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Jo(this), Df(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: a } = this;
    n[a++] = 128, nr(this.buffer.subarray(a)), this.padOffset > i - a && (this.process(r, 0), a = 0);
    for (let u = a; u < i; u++)
      n[u] = 0;
    r.setBigUint64(i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const s = Dl(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen must be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      s.setUint32(4 * u, l[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t ||= new this.constructor(), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: a, pos: s } = this;
    return t.destroyed = a, t.finished = o, t.length = i, t.pos = s, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
};
const Nr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), _t = /* @__PURE__ */ Uint32Array.from([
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
]), oc = /* @__PURE__ */ BigInt(2 ** 32 - 1), uy = /* @__PURE__ */ BigInt(32);
function l_(e, t = !1) {
  return t ? { h: Number(e & oc), l: Number(e >> uy & oc) } : { h: Number(e >> uy & oc) | 0, l: Number(e & oc) | 0 };
}
function _m(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: a, l: s } = l_(e[o], t);
    [r[o], i[o]] = [a, s];
  }
  return [r, i];
}
const fy = (e, t, n) => e >>> n, py = (e, t, n) => e << 32 - n | t >>> n, xo = (e, t, n) => e >>> n | t << 32 - n, _o = (e, t, n) => e << 32 - n | t >>> n, ac = (e, t, n) => e << 64 - n | t >>> n - 32, sc = (e, t, n) => e >>> n - 32 | t << 64 - n, u_ = (e, t, n) => e << n | t >>> 32 - n, f_ = (e, t, n) => t << n | e >>> 32 - n, p_ = (e, t, n) => t << n - 32 | e >>> 64 - n, h_ = (e, t, n) => e << n - 32 | t >>> 64 - n;
function ur(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const y_ = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), w_ = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, g_ = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), m_ = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, b_ = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), v_ = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, k_ = /* @__PURE__ */ Uint32Array.from([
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
]), Mr = /* @__PURE__ */ new Uint32Array(64);
class x_ extends rp {
  constructor(t) {
    super(64, t, 8, !1);
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: a, G: s, H: c } = this;
    return [t, n, r, i, o, a, s, c];
  }
  // prettier-ignore
  set(t, n, r, i, o, a, s, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = a | 0, this.G = s | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      Mr[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = Mr[u - 15], p = Mr[u - 2], w = Kn(f, 7) ^ Kn(f, 18) ^ f >>> 3, y = Kn(p, 17) ^ Kn(p, 19) ^ p >>> 10;
      Mr[u] = y + Mr[u - 7] + w + Mr[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: a, E: s, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = Kn(s, 6) ^ Kn(s, 11) ^ Kn(s, 25), p = l + f + c_(s, c, d) + k_[u] + Mr[u] | 0, y = (Kn(r, 2) ^ Kn(r, 13) ^ Kn(r, 22)) + d_(r, i, o) | 0;
      l = d, d = c, c = s, s = a + p | 0, a = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, a = a + this.D | 0, s = s + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, a, s, c, d, l);
  }
  roundClean() {
    nr(Mr);
  }
  destroy() {
    this.destroyed = !0, this.set(0, 0, 0, 0, 0, 0, 0, 0), nr(this.buffer);
  }
}
class __ extends x_ {
  // We cannot use array here since array allows indexing by variable
  // which means optimizer/compiler cannot use registers.
  A = Nr[0] | 0;
  B = Nr[1] | 0;
  C = Nr[2] | 0;
  D = Nr[3] | 0;
  E = Nr[4] | 0;
  F = Nr[5] | 0;
  G = Nr[6] | 0;
  H = Nr[7] | 0;
  constructor() {
    super(32);
  }
}
const Sm = _m([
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
].map((e) => BigInt(e))), S_ = Sm[0], A_ = Sm[1], Dr = /* @__PURE__ */ new Uint32Array(80), Fr = /* @__PURE__ */ new Uint32Array(80);
class E_ extends rp {
  constructor(t) {
    super(128, t, 16, !1);
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: a, Dh: s, Dl: c, Eh: d, El: l, Fh: u, Fl: f, Gh: p, Gl: w, Hh: y, Hl: g } = this;
    return [t, n, r, i, o, a, s, c, d, l, u, f, p, w, y, g];
  }
  // prettier-ignore
  set(t, n, r, i, o, a, s, c, d, l, u, f, p, w, y, g) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = a | 0, this.Dh = s | 0, this.Dl = c | 0, this.Eh = d | 0, this.El = l | 0, this.Fh = u | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = w | 0, this.Hh = y | 0, this.Hl = g | 0;
  }
  process(t, n) {
    for (let k = 0; k < 16; k++, n += 4)
      Dr[k] = t.getUint32(n), Fr[k] = t.getUint32(n += 4);
    for (let k = 16; k < 80; k++) {
      const m = Dr[k - 15] | 0, x = Fr[k - 15] | 0, P = xo(m, x, 1) ^ xo(m, x, 8) ^ fy(m, x, 7), R = _o(m, x, 1) ^ _o(m, x, 8) ^ py(m, x, 7), $ = Dr[k - 2] | 0, T = Fr[k - 2] | 0, F = xo($, T, 19) ^ ac($, T, 61) ^ fy($, T, 6), q = _o($, T, 19) ^ sc($, T, 61) ^ py($, T, 6), I = g_(R, q, Fr[k - 7], Fr[k - 16]), E = m_(I, P, F, Dr[k - 7], Dr[k - 16]);
      Dr[k] = E | 0, Fr[k] = I | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: a, Ch: s, Cl: c, Dh: d, Dl: l, Eh: u, El: f, Fh: p, Fl: w, Gh: y, Gl: g, Hh: b, Hl: v } = this;
    for (let k = 0; k < 80; k++) {
      const m = xo(u, f, 14) ^ xo(u, f, 18) ^ ac(u, f, 41), x = _o(u, f, 14) ^ _o(u, f, 18) ^ sc(u, f, 41), P = u & p ^ ~u & y, R = f & w ^ ~f & g, $ = b_(v, x, R, A_[k], Fr[k]), T = v_($, b, m, P, S_[k], Dr[k]), F = $ | 0, q = xo(r, i, 28) ^ ac(r, i, 34) ^ ac(r, i, 39), I = _o(r, i, 28) ^ sc(r, i, 34) ^ sc(r, i, 39), E = r & o ^ r & s ^ o & s, _ = i & a ^ i & c ^ a & c;
      b = y | 0, v = g | 0, y = p | 0, g = w | 0, p = u | 0, w = f | 0, { h: u, l: f } = ur(d | 0, l | 0, T | 0, F | 0), d = s | 0, l = c | 0, s = o | 0, c = a | 0, o = r | 0, a = i | 0;
      const S = y_(F, I, _);
      r = w_(S, T, q, E), i = S | 0;
    }
    ({ h: r, l: i } = ur(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: a } = ur(this.Bh | 0, this.Bl | 0, o | 0, a | 0), { h: s, l: c } = ur(this.Ch | 0, this.Cl | 0, s | 0, c | 0), { h: d, l } = ur(this.Dh | 0, this.Dl | 0, d | 0, l | 0), { h: u, l: f } = ur(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: w } = ur(this.Fh | 0, this.Fl | 0, p | 0, w | 0), { h: y, l: g } = ur(this.Gh | 0, this.Gl | 0, y | 0, g | 0), { h: b, l: v } = ur(this.Hh | 0, this.Hl | 0, b | 0, v | 0), this.set(r, i, o, a, s, c, d, l, u, f, p, w, y, g, b, v);
  }
  roundClean() {
    nr(Dr, Fr);
  }
  destroy() {
    this.destroyed = !0, nr(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
class I_ extends E_ {
  Ah = _t[0] | 0;
  Al = _t[1] | 0;
  Bh = _t[2] | 0;
  Bl = _t[3] | 0;
  Ch = _t[4] | 0;
  Cl = _t[5] | 0;
  Dh = _t[6] | 0;
  Dl = _t[7] | 0;
  Eh = _t[8] | 0;
  El = _t[9] | 0;
  Fh = _t[10] | 0;
  Fl = _t[11] | 0;
  Gh = _t[12] | 0;
  Gl = _t[13] | 0;
  Hh = _t[14] | 0;
  Hl = _t[15] | 0;
  constructor() {
    super(64);
  }
}
const ue = /* @__PURE__ */ rl(
  () => new __(),
  /* @__PURE__ */ sm(1)
), Mu = /* @__PURE__ */ rl(
  () => new I_(),
  /* @__PURE__ */ sm(3)
);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Pt = /* @__PURE__ */ BigInt(0), tt = /* @__PURE__ */ BigInt(1), Ui = /* @__PURE__ */ BigInt(2), Am = /* @__PURE__ */ BigInt(3), Em = /* @__PURE__ */ BigInt(4), Im = /* @__PURE__ */ BigInt(5), P_ = /* @__PURE__ */ BigInt(7), Pm = /* @__PURE__ */ BigInt(8), C_ = /* @__PURE__ */ BigInt(9), Cm = /* @__PURE__ */ BigInt(16);
function it(e, t) {
  if (t <= Pt)
    throw new Error("mod: expected positive modulus, got " + t);
  const n = e % t;
  return n >= Pt ? n : t + n;
}
function Xe(e, t, n) {
  if (t < Pt)
    throw new Error("pow2: expected non-negative exponent, got " + t);
  let r = e;
  for (; t-- > Pt; )
    r *= r, r %= n;
  return r;
}
function hy(e, t) {
  if (e === Pt)
    throw new Error("invert: expected non-zero number");
  if (t <= Pt)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = it(e, t), r = t, i = Pt, o = tt;
  for (; n !== Pt; ) {
    const s = r / n, c = r - n * s, d = i - o * s;
    r = n, n = c, i = o, o = d;
  }
  if (r !== tt)
    throw new Error("invert: does not exist");
  return it(i, t);
}
function ip(e, t, n) {
  const r = e;
  if (!r.eql(r.sqr(t), n))
    throw new Error("Cannot find square root");
}
function Tm(e, t) {
  const n = e, r = (n.ORDER + tt) / Em, i = n.pow(t, r);
  return ip(n, i, t), i;
}
function T_(e, t) {
  const n = e, r = (n.ORDER - Im) / Pm, i = n.mul(t, Ui), o = n.pow(i, r), a = n.mul(t, o), s = n.mul(n.mul(a, Ui), o), c = n.mul(a, n.sub(s, n.ONE));
  return ip(n, c, t), c;
}
function O_(e) {
  const t = ol(e), n = Om(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), a = (e + P_) / Cm;
  return ((s, c) => {
    const d = s;
    let l = d.pow(c, a), u = d.mul(l, r);
    const f = d.mul(l, i), p = d.mul(l, o), w = d.eql(d.sqr(u), c), y = d.eql(d.sqr(f), c);
    l = d.cmov(l, u, w), u = d.cmov(p, f, y);
    const g = d.eql(d.sqr(u), c), b = d.cmov(l, u, g);
    return ip(d, b, c), b;
  });
}
function Om(e) {
  if (e < Am)
    throw new Error("sqrt is not defined for small field");
  let t = e - tt, n = 0;
  for (; t % Ui === Pt; )
    t /= Ui, n++;
  let r = Ui;
  const i = ol(e);
  for (; yy(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return Tm;
  let o = i.pow(r, t);
  const a = (t + tt) / Ui;
  return function(c, d) {
    const l = c;
    if (l.is0(d))
      return d;
    if (yy(l, d) !== 1)
      throw new Error("Cannot find square root");
    let u = n, f = l.mul(l.ONE, o), p = l.pow(d, t), w = l.pow(d, a);
    for (; !l.eql(p, l.ONE); ) {
      if (l.is0(p))
        return l.ZERO;
      let y = 1, g = l.sqr(p);
      for (; !l.eql(g, l.ONE); )
        if (y++, g = l.sqr(g), y === u)
          throw new Error("Cannot find square root");
      const b = tt << BigInt(u - y - 1), v = l.pow(f, b);
      u = y, f = l.sqr(v), p = l.mul(p, f), w = l.mul(w, v);
    }
    return w;
  };
}
function R_(e) {
  return e % Em === Am ? Tm : e % Pm === Im ? T_ : e % Cm === C_ ? O_(e) : Om(e);
}
const Oi = (e, t) => (it(e, t) & tt) === tt, B_ = [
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
function K_(e) {
  const t = {
    ORDER: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = B_.reduce((r, i) => (r[i] = "function", r), t);
  if (ma(e, n), ad(e.BYTES, "BYTES"), ad(e.BITS, "BITS"), e.BYTES < 1 || e.BITS < 1)
    throw new Error("invalid field: expected BYTES/BITS > 0");
  if (e.ORDER <= tt)
    throw new Error("invalid field: expected ORDER > 1, got " + e.ORDER);
  return e;
}
function $_(e, t, n) {
  const r = e;
  if (n < Pt)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === Pt)
    return r.ONE;
  if (n === tt)
    return t;
  let i = r.ONE, o = t;
  for (; n > Pt; )
    n & tt && (i = r.mul(i, o)), o = r.sqr(o), n >>= tt;
  return i;
}
function Rm(e, t, n = !1) {
  const r = e, i = new Array(t.length).fill(n ? r.ZERO : void 0), o = t.reduce((s, c, d) => r.is0(c) ? s : (i[d] = s, r.mul(s, c)), r.ONE), a = r.inv(o);
  return t.reduceRight((s, c, d) => r.is0(c) ? s : (i[d] = r.mul(s, i[d]), r.mul(s, c)), a), i;
}
function yy(e, t) {
  const n = e, r = (n.ORDER - tt) / Ui, i = n.pow(t, r), o = n.eql(i, n.ONE), a = n.eql(i, n.ZERO), s = n.eql(i, n.neg(n.ONE));
  if (!o && !a && !s)
    throw new Error("invalid Legendre symbol result");
  return o ? 1 : a ? 0 : -1;
}
function U_(e, t) {
  if (t !== void 0 && cm(t), e <= Pt)
    throw new Error("invalid n length: expected positive n, got " + e);
  if (t !== void 0 && t < 1)
    throw new Error("invalid n length: expected positive bit length, got " + t);
  const n = Yf(e);
  if (t !== void 0 && t < n)
    throw new Error(`invalid n length: expected bit length (${n}) >= n.length (${t})`);
  const r = t !== void 0 ? t : n, i = Math.ceil(r / 8);
  return { nBitLength: r, nByteLength: i };
}
const wy = /* @__PURE__ */ new WeakMap();
class Bm {
  ORDER;
  BITS;
  BYTES;
  isLE;
  ZERO = Pt;
  ONE = tt;
  _lengths;
  _mod;
  constructor(t, n = {}) {
    if (t <= tt)
      throw new Error("invalid field: expected ORDER > 1, got " + t);
    let r;
    this.isLE = !1, n != null && typeof n == "object" && (typeof n.BITS == "number" && (r = n.BITS), typeof n.sqrt == "function" && Object.defineProperty(this, "sqrt", { value: n.sqrt, enumerable: !0 }), typeof n.isLE == "boolean" && (this.isLE = n.isLE), n.allowedLengths && (this._lengths = Object.freeze(n.allowedLengths.slice())), typeof n.modFromBytes == "boolean" && (this._mod = n.modFromBytes));
    const { nBitLength: i, nByteLength: o } = U_(t, r);
    if (o > 2048)
      throw new Error("invalid field: expected ORDER of <= 2048 bytes");
    this.ORDER = t, this.BITS = i, this.BYTES = o, Object.freeze(this);
  }
  create(t) {
    return it(t, this.ORDER);
  }
  isValid(t) {
    if (typeof t != "bigint")
      throw new TypeError("invalid field element: expected bigint, got " + typeof t);
    return Pt <= t && t < this.ORDER;
  }
  is0(t) {
    return t === Pt;
  }
  // is valid and invertible
  isValidNot0(t) {
    return !this.is0(t) && this.isValid(t);
  }
  isOdd(t) {
    return (t & tt) === tt;
  }
  neg(t) {
    return it(-t, this.ORDER);
  }
  eql(t, n) {
    return t === n;
  }
  sqr(t) {
    return it(t * t, this.ORDER);
  }
  add(t, n) {
    return it(t + n, this.ORDER);
  }
  sub(t, n) {
    return it(t - n, this.ORDER);
  }
  mul(t, n) {
    return it(t * n, this.ORDER);
  }
  pow(t, n) {
    return $_(this, t, n);
  }
  div(t, n) {
    return it(t * hy(n, this.ORDER), this.ORDER);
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
    return hy(t, this.ORDER);
  }
  sqrt(t) {
    let n = wy.get(this);
    return n || wy.set(this, n = R_(this.ORDER)), n(this, t);
  }
  toBytes(t) {
    return this.isLE ? lm(t, this.BYTES) : Zf(t, this.BYTES);
  }
  fromBytes(t, n = !1) {
    Ae(t);
    const { _lengths: r, BYTES: i, isLE: o, ORDER: a, _mod: s } = this;
    if (r) {
      if (t.length < 1 || !r.includes(t.length) || t.length > i)
        throw new Error("Field.fromBytes: expected " + r + " bytes, got " + t.length);
      const d = new Uint8Array(i);
      d.set(t, o ? 0 : d.length - t.length), t = d;
    }
    if (t.length !== i)
      throw new Error("Field.fromBytes: expected " + i + " bytes, got " + t.length);
    let c = o ? Qo(t) : Ls(t);
    if (s && (c = it(c, a)), !n && !this.isValid(c))
      throw new Error("invalid field element: outside of range 0..ORDER");
    return c;
  }
  // TODO: we don't need it here, move out to separate fn
  invertBatch(t) {
    return Rm(this, t);
  }
  // We can't move this out because Fp6, Fp12 implement it
  // and it's unclear what to return in there.
  cmov(t, n, r) {
    return bi(r, "condition"), r ? n : t;
  }
}
Object.freeze(Bm.prototype);
function ol(e, t = {}) {
  return new Bm(e, t);
}
function Km(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  if (e <= tt)
    throw new Error("field order must be greater than 1");
  const t = Yf(e - tt);
  return Math.ceil(t / 8);
}
function $m(e) {
  const t = Km(e);
  return t + Math.ceil(t / 2);
}
function Um(e, t, n = !1) {
  Ae(e);
  const r = e.length, i = Km(t), o = Math.max($m(t), 16);
  if (r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const a = n ? Qo(e) : Ls(e), s = it(a, t - tt) + tt;
  return n ? lm(s, i) : Zf(s, i);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ea = /* @__PURE__ */ BigInt(0), Li = /* @__PURE__ */ BigInt(1);
function ud(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function Ga(e, t) {
  const n = Rm(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function Lm(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function jl(e, t) {
  Lm(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = Xf(e), a = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: a };
}
function gy(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: a } = n;
  let s = Number(e & i), c = e >> a;
  s > r && (s -= o, c += Li);
  const d = t * r, l = d + Math.abs(s) - 1, u = s === 0, f = s < 0, p = t % 2 !== 0;
  return { nextN: c, offset: l, isZero: u, isNeg: f, isNegF: p, offsetF: d };
}
const Vl = /* @__PURE__ */ new WeakMap(), zm = /* @__PURE__ */ new WeakMap();
function Wl(e) {
  return zm.get(e) || 1;
}
function my(e) {
  if (e !== ea)
    throw new Error("invalid wNAF");
}
let Hm = class {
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
    for (; n > ea; )
      n & Li && (r = r.add(i)), i = i.double(), n >>= Li;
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
    const { windows: r, windowSize: i } = jl(n, this.bits), o = [];
    let a = t, s = a;
    for (let c = 0; c < r; c++) {
      s = a, o.push(s);
      for (let d = 1; d < i; d++)
        s = s.add(a), o.push(s);
      a = s.double();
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
    const a = jl(t, this.bits);
    for (let s = 0; s < a.windows; s++) {
      const { nextN: c, offset: d, isZero: l, isNeg: u, isNegF: f, offsetF: p } = gy(r, s, a);
      r = c, l ? o = o.add(ud(f, n[p])) : i = i.add(ud(u, n[d]));
    }
    return my(r), { p: i, f: o };
  }
  /**
   * Implements unsafe EC multiplication using precomputed tables
   * and w-ary non-adjacent form.
   * @param acc - accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = jl(t, this.bits);
    for (let a = 0; a < o.windows && r !== ea; a++) {
      const { nextN: s, offset: c, isZero: d, isNeg: l } = gy(r, a, o);
      if (r = s, !d) {
        const u = n[c];
        i = i.add(l ? u.negate() : u);
      }
    }
    return my(r), i;
  }
  getPrecomputes(t, n, r) {
    let i = Vl.get(n);
    return i || (i = this.precomputeWindow(n, t), t !== 1 && (typeof r == "function" && (i = r(i)), Vl.set(n, i))), i;
  }
  cached(t, n, r) {
    const i = Wl(t);
    return this.wNAF(i, this.getPrecomputes(i, t, r), n);
  }
  unsafe(t, n, r, i) {
    const o = Wl(t);
    return o === 1 ? this._unsafeLadder(t, n, i) : this.wNAFUnsafe(o, this.getPrecomputes(o, t, r), n, i);
  }
  // We calculate precomputes for elliptic curve point multiplication
  // using windowed method. This specifies window size and
  // stores precomputed values. Usually only base point would be precomputed.
  createCache(t, n) {
    Lm(n, this.bits), zm.set(t, n), Vl.delete(t);
  }
  hasCache(t) {
    return Wl(t) !== 1;
  }
};
function L_(e, t, n, r) {
  let i = t, o = e.ZERO, a = e.ZERO;
  for (; n > ea || r > ea; )
    n & Li && (o = o.add(i)), r & Li && (a = a.add(i)), i = i.double(), n >>= Li, r >>= Li;
  return { p1: o, p2: a };
}
function by(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return K_(t), t;
  } else
    return ol(e, { isLE: n });
}
function Nm(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const d = t[c];
    if (!(typeof d == "bigint" && d > ea))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = by(t.p, n.Fp, r), o = by(t.n, n.Fn, r), s = ["Gx", "Gy", "a", e === "weierstrass" ? "b" : "d"];
  for (const c of s)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
function op(e, t) {
  return function(r) {
    const i = e(r);
    return { secretKey: i, publicKey: t(i) };
  };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const jr = /* @__PURE__ */ BigInt(0), ft = /* @__PURE__ */ BigInt(1), ql = /* @__PURE__ */ BigInt(2), z_ = /* @__PURE__ */ BigInt(8);
function H_(e, t, n, r) {
  const i = e.sqr(n), o = e.sqr(r), a = e.add(e.mul(t.a, i), o), s = e.add(e.ONE, e.mul(t.d, e.mul(i, o)));
  return e.eql(a, s);
}
function N_(e, t = {}) {
  const n = t, r = Nm("edwards", e, n, n.FpFnLE), { Fp: i, Fn: o } = r;
  let a = r.CURVE;
  const { h: s } = a;
  ma(n, {}, { uvRatio: "function" });
  const c = ql << BigInt(o.BYTES * 8) - ft, d = (y) => i.create(y), l = n.uvRatio === void 0 ? (y, g) => {
    try {
      return { isValid: !0, value: i.sqrt(i.div(y, g)) };
    } catch {
      return { isValid: !1, value: jr };
    }
  } : n.uvRatio;
  if (!H_(i, a, a.Gx, a.Gy))
    throw new Error("bad curve params: generator point");
  function u(y, g, b = !1) {
    const v = b ? ft : jr;
    return sd("coordinate " + y, g, v, c), g;
  }
  function f(y) {
    if (!(y instanceof p))
      throw new Error("EdwardsPoint expected");
  }
  class p {
    // base / generator point
    static BASE = new p(a.Gx, a.Gy, ft, d(a.Gx * a.Gy));
    // zero / infinity / identity point
    static ZERO = new p(jr, ft, ft, jr);
    // 0, 1, 1, 0
    // math field
    static Fp = i;
    // scalar field
    static Fn = o;
    X;
    Y;
    Z;
    T;
    constructor(g, b, v, k) {
      this.X = u("x", g), this.Y = u("y", b), this.Z = u("z", v, !0), this.T = u("t", k), Object.freeze(this);
    }
    static CURVE() {
      return a;
    }
    /**
     * Create one extended Edwards point from affine coordinates.
     * Does NOT validate that the point is on-curve or torsion-free.
     * Use `.assertValidity()` on adversarial inputs.
     */
    static fromAffine(g) {
      if (g instanceof p)
        throw new Error("extended point not allowed");
      const { x: b, y: v } = g || {};
      return u("x", b), u("y", v), new p(b, v, ft, d(b * v));
    }
    // Uses algo from RFC8032 5.1.3.
    static fromBytes(g, b = !1) {
      const v = i.BYTES, { a: k, d: m } = a;
      g = zu(Ae(g, v, "point")), bi(b, "zip215");
      const x = zu(g), P = g[v - 1];
      x[v - 1] = P & -129;
      const R = Qo(x), $ = b ? c : i.ORDER;
      sd("point.y", R, jr, $);
      const T = d(R * R), F = d(T - ft), q = d(m * T - k);
      let { isValid: I, value: E } = l(F, q);
      if (!I)
        throw new Error("bad point: invalid y coordinate");
      const _ = (E & ft) === ft, S = (P & 128) !== 0;
      if (!b && E === jr && S)
        throw new Error("bad point: x=0 and x_0=1");
      return S !== _ && (E = d(-E)), p.fromAffine({ x: E, y: R });
    }
    static fromHex(g, b = !1) {
      return p.fromBytes(Qe(g), b);
    }
    get x() {
      return this.toAffine().x;
    }
    get y() {
      return this.toAffine().y;
    }
    precompute(g = 8, b = !0) {
      return w.createCache(this, g), b || this.multiply(ql), this;
    }
    // Useful in fromAffine() - not for fromBytes(), which always created valid points.
    assertValidity() {
      const g = this, { a: b, d: v } = a;
      if (g.is0())
        throw new Error("bad point: ZERO");
      const { X: k, Y: m, Z: x, T: P } = g, R = d(k * k), $ = d(m * m), T = d(x * x), F = d(T * T), q = d(R * b), I = d(T * d(q + $)), E = d(F + d(v * d(R * $)));
      if (I !== E)
        throw new Error("bad point: equation left != right (1)");
      const _ = d(k * m), S = d(x * P);
      if (_ !== S)
        throw new Error("bad point: equation left != right (2)");
    }
    // Compare one point to another.
    equals(g) {
      f(g);
      const { X: b, Y: v, Z: k } = this, { X: m, Y: x, Z: P } = g, R = d(b * P), $ = d(m * k), T = d(v * P), F = d(x * k);
      return R === $ && T === F;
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
      const { a: g } = a, { X: b, Y: v, Z: k } = this, m = d(b * b), x = d(v * v), P = d(ql * d(k * k)), R = d(g * m), $ = b + v, T = d(d($ * $) - m - x), F = R + x, q = F - P, I = R - x, E = d(T * q), _ = d(F * I), S = d(T * I), O = d(q * F);
      return new p(E, _, O, S);
    }
    // Fast algo for adding 2 Extended Points.
    // https://hyperelliptic.org/EFD/g1p/auto-twisted-extended.html#addition-add-2008-hwcd
    // Cost: 9M + 1*a + 1*d + 7add.
    add(g) {
      f(g);
      const { a: b, d: v } = a, { X: k, Y: m, Z: x, T: P } = this, { X: R, Y: $, Z: T, T: F } = g, q = d(k * R), I = d(m * $), E = d(P * v * F), _ = d(x * T), S = d((k + m) * (R + $) - q - I), O = _ - E, L = _ + E, C = d(I - b * q), A = d(S * O), B = d(L * C), K = d(S * C), H = d(O * L);
      return new p(A, B, H, K);
    }
    subtract(g) {
      return f(g), this.add(g.negate());
    }
    // Constant-time multiplication.
    multiply(g) {
      if (!o.isValidNot0(g))
        throw new RangeError("invalid scalar: expected 1 <= sc < curve.n");
      const { p: b, f: v } = w.cached(this, g, (k) => Ga(p, k));
      return Ga(p, [b, v])[0];
    }
    // Non-constant-time multiplication. Uses double-and-add algorithm.
    // It's faster, but should only be used when you don't care about
    // an exposed private key e.g. sig verification.
    // Keeps the same subgroup-scalar contract: 0 is allowed for public-scalar callers, but
    // n and larger values are rejected instead of being reduced mod n to the identity point.
    multiplyUnsafe(g) {
      if (!o.isValid(g))
        throw new RangeError("invalid scalar: expected 0 <= sc < curve.n");
      return g === jr ? p.ZERO : this.is0() || g === ft ? this : w.unsafe(this, g, (b) => Ga(p, b));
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
      return w.unsafe(this, a.n).is0();
    }
    // Converts Extended point to default (x, y) coordinates.
    // Can accept precomputed Z^-1 - for example, from invertBatch.
    toAffine(g) {
      const b = this;
      let v = g;
      const { X: k, Y: m, Z: x } = b, P = b.is0();
      v == null && (v = P ? z_ : i.inv(x));
      const R = d(k * v), $ = d(m * v), T = i.mul(x, v);
      if (P)
        return { x: jr, y: ft };
      if (T !== ft)
        throw new Error("invZ was invalid");
      return { x: R, y: $ };
    }
    clearCofactor() {
      return s === ft ? this : this.multiplyUnsafe(s);
    }
    toBytes() {
      const { x: g, y: b } = this.toAffine(), v = i.toBytes(b);
      return v[v.length - 1] |= g & ft ? 128 : 0, v;
    }
    toHex() {
      return J(this.toBytes());
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const w = new Hm(p, o.BITS);
  return o.BITS >= 8 && p.BASE.precompute(8), Object.freeze(p.prototype), Object.freeze(p), p;
}
class M_ {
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
    Yh();
  }
  static fromHex(t) {
    Yh();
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
    return J(this.toBytes());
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
function D_(e, t, n = {}) {
  if (typeof t != "function")
    throw new Error('"hash" function param is required');
  const r = t, i = n;
  ma(i, {}, {
    adjustScalarBytes: "function",
    randomBytes: "function",
    domain: "function",
    prehash: "function",
    zip215: "boolean",
    mapToCurve: "function"
  });
  const { prehash: o } = i, { BASE: a, Fp: s, Fn: c } = e, d = r.outputLen, l = 2 * s.BYTES;
  if (d !== void 0 && (ad(d, "hash.outputLen"), d !== l))
    throw new Error(`hash.outputLen must be ${l}, got ${d}`);
  const u = i.randomBytes === void 0 ? qf : i.randomBytes, f = i.adjustScalarBytes === void 0 ? (I) => I : i.adjustScalarBytes, p = i.domain === void 0 ? (I, E, _) => {
    if (bi(_, "phflag"), E.length || _)
      throw new Error("Contexts/pre-hash are not supported");
    return I;
  } : i.domain;
  function w(I) {
    return c.create(Qo(I));
  }
  function y(I) {
    const E = R.secretKey;
    Ae(I, R.secretKey, "secretKey");
    const _ = Ae(r(I), 2 * E, "hashedSecretKey"), S = f(_.slice(0, E)), O = _.slice(E, 2 * E), L = w(S);
    return { head: S, prefix: O, scalar: L };
  }
  function g(I) {
    const { head: E, prefix: _, scalar: S } = y(I), O = a.multiply(S), L = O.toBytes();
    return { head: E, prefix: _, scalar: S, point: O, pointBytes: L };
  }
  function b(I) {
    return g(I).pointBytes;
  }
  function v(I = Uint8Array.of(), ...E) {
    const _ = on(...E);
    return w(r(p(_, Ae(I, void 0, "context"), !!o)));
  }
  function k(I, E, _ = {}) {
    I = Ae(I, void 0, "message"), o && (I = o(I));
    const { prefix: S, scalar: O, pointBytes: L } = g(E), C = v(_.context, S, I), A = a.multiply(C).toBytes(), B = v(_.context, A, L, I), K = c.create(C + B * O);
    if (!c.isValid(K))
      throw new Error("sign failed: invalid s");
    const H = on(A, c.toBytes(K));
    return Ae(H, R.signature, "result");
  }
  const m = {
    zip215: i.zip215
  };
  function x(I, E, _, S = m) {
    const { context: O } = S, L = S.zip215 === void 0 ? !!m.zip215 : S.zip215, C = R.signature;
    I = Ae(I, C, "signature"), E = Ae(E, void 0, "message"), _ = Ae(_, R.publicKey, "publicKey"), L !== void 0 && bi(L, "zip215"), o && (E = o(E));
    const A = C / 2, B = I.subarray(0, A), K = Qo(I.subarray(A, C));
    let H, Z, j;
    try {
      H = e.fromBytes(_, L), Z = e.fromBytes(B, L), j = a.multiplyUnsafe(K);
    } catch {
      return !1;
    }
    if (!L && H.isSmallOrder())
      return !1;
    const M = v(O, B, _, E);
    return Z.add(H.multiplyUnsafe(M)).subtract(j).clearCofactor().is0();
  }
  const P = s.BYTES, R = {
    secretKey: P,
    publicKey: P,
    signature: 2 * P,
    seed: P
  };
  function $(I) {
    return I = I === void 0 ? u(R.seed) : I, Ae(I, R.seed, "seed");
  }
  function T(I) {
    return Wf(I) && I.length === R.secretKey;
  }
  function F(I, E) {
    try {
      return !!e.fromBytes(I, E === void 0 ? m.zip215 : E);
    } catch {
      return !1;
    }
  }
  const q = {
    getExtendedPublicKey: g,
    randomSecretKey: $,
    isValidSecretKey: T,
    isValidPublicKey: F,
    /**
     * Converts ed public key to x public key. Uses formula:
     * - ed25519:
     *   - `(u, v) = ((1+y)/(1-y), sqrt(-486664)*u/x)`
     *   - `(x, y) = (sqrt(-486664)*u/v, (u-1)/(u+1))`
     * - ed448:
     *   - `(u, v) = ((y-1)/(y+1), sqrt(156324)*u/x)`
     *   - `(x, y) = (sqrt(156324)*u/v, (1+u)/(1-u))`
     */
    toMontgomery(I) {
      const { y: E } = e.fromBytes(I), _ = R.publicKey, S = _ === 32;
      if (!S && _ !== 57)
        throw new Error("only defined for 25519 and 448");
      const O = S ? s.div(ft + E, ft - E) : s.div(E - ft, E + ft);
      return s.toBytes(O);
    },
    toMontgomerySecret(I) {
      const E = R.secretKey;
      Ae(I, E);
      const _ = r(I.subarray(0, E));
      return f(_).subarray(0, E);
    }
  };
  return Object.freeze(R), Object.freeze(q), Object.freeze({
    keygen: op($, b),
    getPublicKey: b,
    sign: k,
    verify: x,
    utils: q,
    Point: e,
    lengths: R
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const F_ = /* @__PURE__ */ BigInt(0), Za = /* @__PURE__ */ BigInt(1), vy = /* @__PURE__ */ BigInt(2), j_ = /* @__PURE__ */ BigInt(5), V_ = /* @__PURE__ */ BigInt(8), ls = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffed"), Mm = {
  p: ls,
  n: BigInt("0x1000000000000000000000000000000014def9dea2f79cd65812631a5cf5d3ed"),
  h: V_,
  a: BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffec"),
  d: BigInt("0x52036cee2b6ffe738cc740797779e89800700a4d4141d8ab75eb4dca135978a3"),
  Gx: BigInt("0x216936d3cd6e53fec0a4e231fdd6dc5c692cc7609525a7b2c9562d608f25d51a"),
  Gy: BigInt("0x6666666666666666666666666666666666666666666666666666666666666658")
};
function W_(e) {
  const t = BigInt(10), n = BigInt(20), r = BigInt(40), i = BigInt(80), o = ls, s = e * e % o * e % o, c = Xe(s, vy, o) * s % o, d = Xe(c, Za, o) * e % o, l = Xe(d, j_, o) * d % o, u = Xe(l, t, o) * l % o, f = Xe(u, n, o) * u % o, p = Xe(f, r, o) * f % o, w = Xe(p, i, o) * p % o, y = Xe(w, i, o) * p % o, g = Xe(y, t, o) * l % o;
  return { pow_p_5_8: Xe(g, vy, o) * e % o, b2: s };
}
function q_(e) {
  return e[0] &= 248, e[31] &= 127, e[31] |= 64, e;
}
const Du = /* @__PURE__ */ BigInt("19681161376707505956807079304988542015446066515923890162744021073123829784752");
function Dm(e, t) {
  const n = ls, r = it(t * t * t, n), i = it(r * r * t, n), o = W_(e * i).pow_p_5_8;
  let a = it(e * r * o, n);
  const s = it(t * a * a, n), c = a, d = it(a * Du, n), l = s === e, u = s === it(-e, n), f = s === it(-e * Du, n);
  return l && (a = c), (u || f) && (a = d), Oi(a, n) && (a = it(-a, n)), { isValid: l || u, value: a };
}
const zi = /* @__PURE__ */ N_(Mm, { uvRatio: Dm }), Ri = zi.Fp, G_ = zi.Fn;
function Z_(e) {
  return D_(zi, Mu, Object.assign({ adjustScalarBytes: q_, zip215: !0 }, e));
}
const Kt = /* @__PURE__ */ Z_({}), ky = Du, Y_ = /* @__PURE__ */ BigInt("54469307008909316920995813868745141605393597292927456921205312896311721017578"), xy = (e) => Dm(Za, e), X_ = /* @__PURE__ */ BigInt("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"), J_ = (e) => Ri.create(Qo(e) & X_);
class qt extends M_ {
  // Do NOT change syntax: the following gymnastics is done,
  // because typescript strips comments, which makes bundlers disable tree-shaking.
  // prettier-ignore
  static BASE = new qt(zi.BASE);
  // prettier-ignore
  static ZERO = new qt(zi.ZERO);
  // prettier-ignore
  static Fp = Ri;
  // prettier-ignore
  static Fn = G_;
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
    return new qt(zi.fromAffine(t));
  }
  assertSame(t) {
    if (!(t instanceof qt))
      throw new Error("RistrettoPoint expected");
  }
  init(t) {
    return new qt(t);
  }
  static fromBytes(t) {
    tr(t, 32);
    const { a: n, d: r } = Mm, i = ls, o = (m) => Ri.create(m), a = J_(t);
    if (!oe(Ri.toBytes(a), t) || Oi(a, i))
      throw new Error("invalid ristretto255 encoding 1");
    const s = o(a * a), c = o(Za + n * s), d = o(Za - n * s), l = o(c * c), u = o(d * d), f = o(n * r * l - u), { isValid: p, value: w } = xy(o(f * u)), y = o(w * d), g = o(w * y * f);
    let b = o((a + a) * y);
    Oi(b, i) && (b = o(-b));
    const v = o(c * g), k = o(b * v);
    if (!p || Oi(k, i) || v === F_)
      throw new Error("invalid ristretto255 encoding 2");
    return new qt(new zi(b, v, Za, k));
  }
  /**
   * Converts ristretto-encoded string to ristretto point.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-decode).
   * @param hex - Ristretto-encoded 32 bytes. Not every 32-byte string is valid ristretto encoding
   */
  static fromHex(t) {
    return qt.fromBytes(jf(t));
  }
  /**
   * Encodes ristretto point to Uint8Array.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-encode).
   */
  toBytes() {
    let { X: t, Y: n, Z: r, T: i } = this.ep;
    const o = ls, a = (g) => Ri.create(g), s = a(a(r + n) * a(r - n)), c = a(t * n), d = a(c * c), { value: l } = xy(a(s * d)), u = a(l * s), f = a(l * c), p = a(u * f * i);
    let w;
    if (Oi(i * p, o)) {
      let g = a(n * ky), b = a(t * ky);
      t = g, n = b, w = a(u * Y_);
    } else
      w = f;
    Oi(t * p, o) && (n = a(-n));
    let y = a((r - n) * w);
    return Oi(y, o) && (y = a(-y)), Ri.toBytes(y);
  }
  /**
   * Compares two Ristretto points.
   * Described in [RFC9496](https://www.rfc-editor.org/rfc/rfc9496#name-equals).
   */
  equals(t) {
    this.assertSame(t);
    const { X: n, Y: r } = this.ep, { X: i, Y: o } = t.ep, a = (d) => Ri.create(d), s = a(n * o) === a(r * i), c = a(r * o) === a(n * i);
    return s || c;
  }
  is0() {
    return this.equals(qt.ZERO);
  }
}
Object.freeze(qt.BASE);
Object.freeze(qt.ZERO);
Object.freeze(qt.prototype);
Object.freeze(qt);
class _y {
  oHash;
  iHash;
  blockLen;
  outputLen;
  canXOF = !1;
  finished = !1;
  destroyed = !1;
  constructor(t, n) {
    if (om(t), tr(n, void 0, "key"), this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const r = this.blockLen, i = new Uint8Array(r);
    i.set(n.length > r ? t.create().update(n).digest() : n);
    for (let o = 0; o < i.length; o++)
      i[o] ^= 54;
    this.iHash.update(i), this.oHash = t.create();
    for (let o = 0; o < i.length; o++)
      i[o] ^= 106;
    this.oHash.update(i), nr(i);
  }
  update(t) {
    return Jo(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    Jo(this), Df(t, this), this.finished = !0;
    const n = t.subarray(0, this.outputLen);
    this.iHash.digestInto(n), this.oHash.update(n), this.oHash.digestInto(n), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.oHash.outputLen);
    return this.digestInto(t), t;
  }
  _cloneInto(t) {
    t ||= Object.create(Object.getPrototypeOf(this), {});
    const { oHash: n, iHash: r, finished: i, destroyed: o, blockLen: a, outputLen: s } = this;
    return t = t, t.finished = i, t.destroyed = o, t.blockLen = a, t.outputLen = s, t.oHash = n._cloneInto(t.oHash), t.iHash = r._cloneInto(t.iHash), t;
  }
  clone() {
    return this._cloneInto();
  }
  destroy() {
    this.destroyed = !0, this.oHash.destroy(), this.iHash.destroy();
  }
}
const Fu = /* @__PURE__ */ (() => {
  const e = ((t, n, r) => new _y(t, n).update(r).digest());
  return e.create = (t, n) => new _y(t, n), e;
})();
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const Sy = (e, t) => (e + (e >= 0 ? t : -t) / Fm) / t;
function Q_(e, t, n) {
  sd("scalar", e, Dn, n);
  const [[r, i], [o, a]] = t, s = Sy(a * e, n), c = Sy(-i * e, n);
  let d = e - s * r - c * o, l = -s * i - c * a;
  const u = d < Dn, f = l < Dn;
  u && (d = -d), f && (l = -l);
  const p = Xf(Math.ceil(Yf(n) / 2)) + li;
  if (d < Dn || d >= p || l < Dn || l >= p)
    throw new Error("splitScalar (endomorphism): failed for k");
  return { k1neg: u, k1: d, k2neg: f, k2: l };
}
function ju(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function Gl(e, t) {
  ma(e);
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return bi(n.lowS, "lowS"), bi(n.prehash, "prehash"), n.format !== void 0 && ju(n.format), n;
}
let eS = class extends Error {
  constructor(t = "") {
    super(t);
  }
};
const vn = {
  // asn.1 DER encoding utils
  Err: eS,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = vn;
      if (ad(e, "tag"), e < 0 || e > 255)
        throw new n("tlv.encode: wrong tag");
      if (typeof t != "string")
        throw new TypeError('"data" expected string, got type=' + typeof t);
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = ec(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? ec(i.length / 2 | 128) : "";
      return ec(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = vn;
      t = Ae(t, void 0, "DER data");
      let r = 0;
      if (e < 0 || e > 255)
        throw new n("tlv.encode: wrong tag");
      if (t.length < 2 || t[r++] !== e)
        throw new n("tlv.decode: wrong tlv");
      const i = t[r++], o = !!(i & 128);
      let a = 0;
      if (!o)
        a = i;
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
          a = a << 8 | l;
        if (r += c, a < 128)
          throw new n("tlv.decode(long): not minimal encoding");
      }
      const s = t.subarray(r, r + a);
      if (s.length !== a)
        throw new n("tlv.decode: wrong value length");
      return { v: s, l: t.subarray(r + a) };
    }
  },
  // https://crypto.stackexchange.com/a/57734 Leftmost bit of first byte is 'negative' flag,
  // since we always use positive integers here. It must always be empty:
  // - add zero byte if exists
  // - if next byte doesn't have a flag, leading zero is not allowed (minimal encoding)
  _int: {
    encode(e) {
      const { Err: t } = vn;
      if (Gf(e), e < Dn)
        throw new t("integer: negative integers are not allowed");
      let n = ec(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = vn;
      if (e.length < 1)
        throw new t("invalid signature integer: empty");
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e.length > 1 && e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return Ls(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = vn, i = Ae(e, void 0, "signature"), { v: o, l: a } = r.decode(48, i);
    if (a.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: s, l: c } = r.decode(2, o), { v: d, l } = r.decode(2, c);
    if (l.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(s), s: n.decode(d) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = vn, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
};
Object.freeze(vn._tlv);
Object.freeze(vn._int);
Object.freeze(vn);
const Dn = /* @__PURE__ */ BigInt(0), li = /* @__PURE__ */ BigInt(1), Fm = /* @__PURE__ */ BigInt(2), cc = /* @__PURE__ */ BigInt(3), tS = /* @__PURE__ */ BigInt(4);
function nS(e, t = {}) {
  const n = Nm("weierstrass", e, t), r = n.Fp, i = n.Fn;
  let o = n.CURVE;
  const { h: a, n: s } = o;
  ma(t, {}, {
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
  const l = Vm(r, i);
  function u() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function f(q, I, E) {
    if (d && I.is0())
      return Uint8Array.of(0);
    const { x: _, y: S } = I.toAffine(), O = r.toBytes(_);
    if (bi(E, "isCompressed"), E) {
      u();
      const L = !r.isOdd(S);
      return on(jm(L), O);
    } else
      return on(Uint8Array.of(4), O, r.toBytes(S));
  }
  function p(q) {
    Ae(q, void 0, "Point");
    const { publicKey: I, publicKeyUncompressed: E } = l, _ = q.length, S = q[0], O = q.subarray(1);
    if (d && _ === 1 && S === 0)
      return { x: r.ZERO, y: r.ZERO };
    if (_ === I && (S === 2 || S === 3)) {
      const L = r.fromBytes(O);
      if (!r.isValid(L))
        throw new Error("bad point: is not on curve, wrong x");
      const C = g(L);
      let A;
      try {
        A = r.sqrt(C);
      } catch (H) {
        const Z = H instanceof Error ? ": " + H.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + Z);
      }
      u();
      const B = r.isOdd(A);
      return (S & 1) === 1 !== B && (A = r.neg(A)), { x: L, y: A };
    } else if (_ === E && S === 4) {
      const L = r.BYTES, C = r.fromBytes(O.subarray(0, L)), A = r.fromBytes(O.subarray(L, L * 2));
      if (!b(C, A))
        throw new Error("bad point: is not on curve");
      return { x: C, y: A };
    } else
      throw new Error(`bad point: got length ${_}, expected compressed=${I} or uncompressed=${E}`);
  }
  const w = t.toBytes === void 0 ? f : t.toBytes, y = t.fromBytes === void 0 ? p : t.fromBytes;
  function g(q) {
    const I = r.sqr(q), E = r.mul(I, q);
    return r.add(r.add(E, r.mul(q, o.a)), o.b);
  }
  function b(q, I) {
    const E = r.sqr(I), _ = g(q);
    return r.eql(E, _);
  }
  if (!b(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const v = r.mul(r.pow(o.a, cc), tS), k = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(v, k)))
    throw new Error("bad curve params: a or b");
  function m(q, I, E = !1) {
    if (!r.isValid(I) || E && r.is0(I))
      throw new Error(`bad point coordinate ${q}`);
    return I;
  }
  function x(q) {
    if (!(q instanceof $))
      throw new Error("Weierstrass Point expected");
  }
  function P(q) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return Q_(q, c.basises, i.ORDER);
  }
  function R(q, I, E, _, S) {
    return E = new $(r.mul(E.X, q), E.Y, E.Z), I = ud(_, I), E = ud(S, E), I.add(E);
  }
  class $ {
    // base / generator point
    static BASE = new $(o.Gx, o.Gy, r.ONE);
    // zero / infinity / identity point
    static ZERO = new $(r.ZERO, r.ONE, r.ZERO);
    // 0, 1, 0
    // math field
    static Fp = r;
    // scalar field
    static Fn = i;
    X;
    Y;
    Z;
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    constructor(I, E, _) {
      this.X = m("x", I), this.Y = m("y", E, !0), this.Z = m("z", _), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(I) {
      const { x: E, y: _ } = I || {};
      if (!I || !r.isValid(E) || !r.isValid(_))
        throw new Error("invalid affine point");
      if (I instanceof $)
        throw new Error("projective point not allowed");
      return r.is0(E) && r.is0(_) ? $.ZERO : new $(E, _, r.ONE);
    }
    static fromBytes(I) {
      const E = $.fromAffine(y(Ae(I, void 0, "point")));
      return E.assertValidity(), E;
    }
    static fromHex(I) {
      return $.fromBytes(Qe(I));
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
    precompute(I = 8, E = !0) {
      return F.createCache(this, I), E || this.multiply(cc), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      const I = this;
      if (I.is0()) {
        if (t.allowInfinityPoint && r.is0(I.X) && r.eql(I.Y, r.ONE) && r.is0(I.Z))
          return;
        throw new Error("bad point: ZERO");
      }
      const { x: E, y: _ } = I.toAffine();
      if (!r.isValid(E) || !r.isValid(_))
        throw new Error("bad point: x or y not field elements");
      if (!b(E, _))
        throw new Error("bad point: equation left != right");
      if (!I.isTorsionFree())
        throw new Error("bad point: not in prime-order subgroup");
    }
    hasEvenY() {
      const { y: I } = this.toAffine();
      if (!r.isOdd)
        throw new Error("Field doesn't support isOdd");
      return !r.isOdd(I);
    }
    /** Compare one point to another. */
    equals(I) {
      x(I);
      const { X: E, Y: _, Z: S } = this, { X: O, Y: L, Z: C } = I, A = r.eql(r.mul(E, C), r.mul(O, S)), B = r.eql(r.mul(_, C), r.mul(L, S));
      return A && B;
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
      const { a: I, b: E } = o, _ = r.mul(E, cc), { X: S, Y: O, Z: L } = this;
      let C = r.ZERO, A = r.ZERO, B = r.ZERO, K = r.mul(S, S), H = r.mul(O, O), Z = r.mul(L, L), j = r.mul(S, O);
      return j = r.add(j, j), B = r.mul(S, L), B = r.add(B, B), C = r.mul(I, B), A = r.mul(_, Z), A = r.add(C, A), C = r.sub(H, A), A = r.add(H, A), A = r.mul(C, A), C = r.mul(j, C), B = r.mul(_, B), Z = r.mul(I, Z), j = r.sub(K, Z), j = r.mul(I, j), j = r.add(j, B), B = r.add(K, K), K = r.add(B, K), K = r.add(K, Z), K = r.mul(K, j), A = r.add(A, K), Z = r.mul(O, L), Z = r.add(Z, Z), K = r.mul(Z, j), C = r.sub(C, K), B = r.mul(Z, H), B = r.add(B, B), B = r.add(B, B), new $(C, A, B);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(I) {
      x(I);
      const { X: E, Y: _, Z: S } = this, { X: O, Y: L, Z: C } = I;
      let A = r.ZERO, B = r.ZERO, K = r.ZERO;
      const H = o.a, Z = r.mul(o.b, cc);
      let j = r.mul(E, O), M = r.mul(_, L), D = r.mul(S, C), z = r.add(E, _), U = r.add(O, L);
      z = r.mul(z, U), U = r.add(j, M), z = r.sub(z, U), U = r.add(E, S);
      let N = r.add(O, C);
      return U = r.mul(U, N), N = r.add(j, D), U = r.sub(U, N), N = r.add(_, S), A = r.add(L, C), N = r.mul(N, A), A = r.add(M, D), N = r.sub(N, A), K = r.mul(H, U), A = r.mul(Z, D), K = r.add(A, K), A = r.sub(M, K), K = r.add(M, K), B = r.mul(A, K), M = r.add(j, j), M = r.add(M, j), D = r.mul(H, D), U = r.mul(Z, U), M = r.add(M, D), D = r.sub(j, D), D = r.mul(H, D), U = r.add(U, D), j = r.mul(M, U), B = r.add(B, j), j = r.mul(N, U), A = r.mul(z, A), A = r.sub(A, j), j = r.mul(z, M), K = r.mul(N, K), K = r.add(K, j), new $(A, B, K);
    }
    subtract(I) {
      return x(I), this.add(I.negate());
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
     * @param scalar - by which the point would be multiplied
     * @returns New point
     */
    multiply(I) {
      const { endo: E } = t;
      if (!i.isValidNot0(I))
        throw new RangeError("invalid scalar: out of range");
      let _, S;
      const O = (L) => F.cached(this, L, (C) => Ga($, C));
      if (E) {
        const { k1neg: L, k1: C, k2neg: A, k2: B } = P(I), { p: K, f: H } = O(C), { p: Z, f: j } = O(B);
        S = H.add(j), _ = R(E.beta, K, Z, L, A);
      } else {
        const { p: L, f: C } = O(I);
        _ = L, S = C;
      }
      return Ga($, [_, S])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(I) {
      const { endo: E } = t, _ = this, S = I;
      if (!i.isValid(S))
        throw new RangeError("invalid scalar: out of range");
      if (S === Dn || _.is0())
        return $.ZERO;
      if (S === li)
        return _;
      if (F.hasCache(this))
        return this.multiply(S);
      if (E) {
        const { k1neg: O, k1: L, k2neg: C, k2: A } = P(S), { p1: B, p2: K } = L_($, _, L, A);
        return R(E.beta, B, K, O, C);
      } else
        return F.unsafe(_, S);
    }
    /**
     * Converts Projective point to affine (x, y) coordinates.
     * (X, Y, Z) ∋ (x=X/Z, y=Y/Z).
     * @param invertedZ - Z^-1 (inverted zero) - optional, precomputation is useful for invertBatch
     */
    toAffine(I) {
      const E = this;
      let _ = I;
      const { X: S, Y: O, Z: L } = E;
      if (r.eql(L, r.ONE))
        return { x: S, y: O };
      const C = E.is0();
      _ == null && (_ = C ? r.ONE : r.inv(L));
      const A = r.mul(S, _), B = r.mul(O, _), K = r.mul(L, _);
      if (C)
        return { x: r.ZERO, y: r.ZERO };
      if (!r.eql(K, r.ONE))
        throw new Error("invZ was invalid");
      return { x: A, y: B };
    }
    /**
     * Checks whether Point is free of torsion elements (is in prime subgroup).
     * Always torsion-free for cofactor=1 curves.
     */
    isTorsionFree() {
      const { isTorsionFree: I } = t;
      return a === li ? !0 : I ? I($, this) : F.unsafe(this, s).is0();
    }
    clearCofactor() {
      const { clearCofactor: I } = t;
      return a === li ? this : I ? I($, this) : this.multiplyUnsafe(a);
    }
    isSmallOrder() {
      return a === li ? this.is0() : this.clearCofactor().is0();
    }
    toBytes(I = !0) {
      return bi(I, "isCompressed"), this.assertValidity(), w($, this, I);
    }
    toHex(I = !0) {
      return J(this.toBytes(I));
    }
    toString() {
      return `<Point ${this.is0() ? "ZERO" : this.toHex()}>`;
    }
  }
  const T = i.BITS, F = new Hm($, t.endo ? Math.ceil(T / 2) : T);
  return T >= 8 && $.BASE.precompute(8), Object.freeze($.prototype), Object.freeze($), $;
}
function jm(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function Vm(e, t) {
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
function rS(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes === void 0 ? qf : t.randomBytes, i = Object.assign(Vm(e.Fp, n), {
    seed: Math.max($m(n.ORDER), 16)
  });
  function o(p) {
    try {
      const w = n.fromBytes(p);
      return n.isValidNot0(w);
    } catch {
      return !1;
    }
  }
  function a(p, w) {
    const { publicKey: y, publicKeyUncompressed: g } = i;
    try {
      const b = p.length;
      return w === !0 && b !== y || w === !1 && b !== g ? !1 : !!e.fromBytes(p);
    } catch {
      return !1;
    }
  }
  function s(p) {
    return p = p === void 0 ? r(i.seed) : p, Um(Ae(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, w = !0) {
    return e.BASE.multiply(n.fromBytes(p)).toBytes(w);
  }
  function d(p) {
    const { secretKey: w, publicKey: y, publicKeyUncompressed: g } = i, b = n._lengths;
    if (!Wf(p))
      return;
    const v = Ae(p, void 0, "key").length, k = v === y || v === g, m = v === w || !!b?.includes(v);
    if (!(k && m))
      return k;
  }
  function l(p, w, y = !0) {
    if (d(p) === !0)
      throw new Error("first arg must be private key");
    if (d(w) === !1)
      throw new Error("second arg must be public key");
    const g = n.fromBytes(p);
    return e.fromBytes(w).multiply(g).toBytes(y);
  }
  const u = {
    isValidSecretKey: o,
    isValidPublicKey: a,
    randomSecretKey: s
  }, f = op(s, c);
  return Object.freeze(u), Object.freeze(i), Object.freeze({ getPublicKey: c, getSharedSecret: l, keygen: f, Point: e, utils: u, lengths: i });
}
function iS(e, t, n = {}) {
  const r = t;
  om(r), ma(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  }), n = Object.assign({}, n);
  const i = n.randomBytes === void 0 ? qf : n.randomBytes, o = n.hmac === void 0 ? (S, O) => Fu(r, S, O) : n.hmac, { Fp: a, Fn: s } = e, { ORDER: c, BITS: d } = s, { keygen: l, getPublicKey: u, getSharedSecret: f, utils: p, lengths: w } = rS(e, n), y = {
    prehash: !0,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !0,
    format: "compact",
    extraEntropy: !1
  }, g = c * Fm + li < a.ORDER;
  function b(S) {
    const O = c >> li;
    return S > O;
  }
  function v(S, O) {
    if (!s.isValidNot0(O))
      throw new Error(`invalid signature ${S}: out of range 1..Point.Fn.ORDER`);
    return O;
  }
  function k() {
    if (g)
      throw new Error('"recovered" sig type is not supported for cofactor >2 curves');
  }
  function m(S, O) {
    ju(O);
    const L = w.signature, C = O === "compact" ? L : O === "recovered" ? L + 1 : void 0;
    return Ae(S, C);
  }
  class x {
    r;
    s;
    recovery;
    constructor(O, L, C) {
      if (this.r = v("r", O), this.s = v("s", L), C != null) {
        if (k(), ![0, 1, 2, 3].includes(C))
          throw new Error("invalid recovery id");
        this.recovery = C;
      }
      Object.freeze(this);
    }
    static fromBytes(O, L = y.format) {
      m(O, L);
      let C;
      if (L === "der") {
        const { r: H, s: Z } = vn.toSig(Ae(O));
        return new x(H, Z);
      }
      L === "recovered" && (C = O[0], L = "compact", O = O.subarray(1));
      const A = w.signature / 2, B = O.subarray(0, A), K = O.subarray(A, A * 2);
      return new x(s.fromBytes(B), s.fromBytes(K), C);
    }
    static fromHex(O, L) {
      return this.fromBytes(Qe(O), L);
    }
    assertRecovery() {
      const { recovery: O } = this;
      if (O == null)
        throw new Error("invalid recovery id: must be present");
      return O;
    }
    addRecoveryBit(O) {
      return new x(this.r, this.s, O);
    }
    // Unlike the top-level helper below, this method expects a digest that has
    // already been hashed to the curve's message representative.
    recoverPublicKey(O) {
      const { r: L, s: C } = this, A = this.assertRecovery(), B = A === 2 || A === 3 ? L + c : L;
      if (!a.isValid(B))
        throw new Error("invalid recovery id: sig.r+curve.n != R.x");
      const K = a.toBytes(B), H = e.fromBytes(on(jm((A & 1) === 0), K)), Z = s.inv(B), j = R(Ae(O, void 0, "msgHash")), M = s.create(-j * Z), D = s.create(C * Z), z = e.BASE.multiplyUnsafe(M).add(H.multiplyUnsafe(D));
      if (z.is0())
        throw new Error("invalid recovery: point at infinify");
      return z.assertValidity(), z;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return b(this.s);
    }
    toBytes(O = y.format) {
      if (ju(O), O === "der")
        return Qe(vn.hexFromSig(this));
      const { r: L, s: C } = this, A = s.toBytes(L), B = s.toBytes(C);
      return O === "recovered" ? (k(), on(Uint8Array.of(this.assertRecovery()), A, B)) : on(A, B);
    }
    toHex(O) {
      return J(this.toBytes(O));
    }
  }
  Object.freeze(x.prototype), Object.freeze(x);
  const P = n.bits2int === void 0 ? function(O) {
    if (O.length > 8192)
      throw new Error("input is too large");
    const L = Ls(O), C = O.length * 8 - d;
    return C > 0 ? L >> BigInt(C) : L;
  } : n.bits2int, R = n.bits2int_modN === void 0 ? function(O) {
    return s.create(P(O));
  } : n.bits2int_modN, $ = Xf(d);
  function T(S) {
    return sd("num < 2^" + d, S, Dn, $), s.toBytes(S);
  }
  function F(S, O) {
    return Ae(S, void 0, "message"), O ? Ae(r(S), void 0, "prehashed message") : S;
  }
  function q(S, O, L) {
    const { lowS: C, prehash: A, extraEntropy: B } = Gl(L, y);
    S = F(S, A);
    const K = R(S), H = s.fromBytes(O);
    if (!s.isValidNot0(H))
      throw new Error("invalid private key");
    const Z = [T(H), T(K)];
    if (B != null && B !== !1) {
      const z = B === !0 ? i(w.secretKey) : B;
      Z.push(Ae(z, void 0, "extraEntropy"));
    }
    const j = on(...Z), M = K;
    function D(z) {
      const U = P(z);
      if (!s.isValidNot0(U))
        return;
      const N = s.inv(U), W = e.BASE.multiply(U).toAffine(), Y = s.create(W.x);
      if (Y === Dn)
        return;
      const X = s.create(N * s.create(M + Y * H));
      if (X === Dn)
        return;
      let Q = (W.x === Y ? 0 : 2) | Number(W.y & li), de = X;
      return C && b(X) && (de = s.neg(X), Q ^= 1), new x(Y, de, g ? void 0 : Q);
    }
    return { seed: j, k2sig: D };
  }
  function I(S, O, L = {}) {
    const { seed: C, k2sig: A } = q(S, O, L);
    return I1(r.outputLen, s.BYTES, o)(C, A).toBytes(L.format);
  }
  function E(S, O, L, C = {}) {
    const { lowS: A, prehash: B, format: K } = Gl(C, y);
    if (L = Ae(L, void 0, "publicKey"), O = F(O, B), !Wf(S)) {
      const H = S instanceof x ? ", use sig.toBytes()" : "";
      throw new Error("verify expects Uint8Array signature" + H);
    }
    m(S, K);
    try {
      const H = x.fromBytes(S, K), Z = e.fromBytes(L);
      if (A && H.hasHighS())
        return !1;
      const { r: j, s: M } = H, D = R(O), z = s.inv(M), U = s.create(D * z), N = s.create(j * z), W = e.BASE.multiplyUnsafe(U).add(Z.multiplyUnsafe(N));
      return W.is0() ? !1 : s.create(W.x) === j;
    } catch {
      return !1;
    }
  }
  function _(S, O, L = {}) {
    const { prehash: C } = Gl(L, y);
    return O = F(O, C), x.fromBytes(S, "recovered").recoverPublicKey(O).toBytes();
  }
  return Object.freeze({
    keygen: l,
    getPublicKey: u,
    getSharedSecret: f,
    utils: p,
    lengths: w,
    Point: e,
    sign: I,
    verify: E,
    recoverPublicKey: _,
    Signature: x,
    hash: r
  });
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const al = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, oS = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, aS = /* @__PURE__ */ BigInt(0), Vu = /* @__PURE__ */ BigInt(2);
function sS(e) {
  const t = al.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), a = BigInt(23), s = BigInt(44), c = BigInt(88), d = e * e * e % t, l = d * d * e % t, u = Xe(l, n, t) * l % t, f = Xe(u, n, t) * l % t, p = Xe(f, Vu, t) * d % t, w = Xe(p, i, t) * p % t, y = Xe(w, o, t) * w % t, g = Xe(y, s, t) * y % t, b = Xe(g, c, t) * g % t, v = Xe(b, s, t) * y % t, k = Xe(v, n, t) * l % t, m = Xe(k, a, t) * w % t, x = Xe(m, r, t) * d % t, P = Xe(x, Vu, t);
  if (!fd.eql(fd.sqr(P), e))
    throw new Error("Cannot find square root");
  return P;
}
const fd = ol(al.p, { sqrt: sS }), po = /* @__PURE__ */ nS(al, {
  Fp: fd,
  endo: oS
}), Pe = /* @__PURE__ */ iS(po, ue), Ay = {};
function pd(e, ...t) {
  let n = Ay[e];
  if (n === void 0) {
    const r = ue(A1(e));
    n = on(r, r), Ay[e] = n;
  }
  return ue(on(n, ...t));
}
const sl = (e) => e.toBytes(!0).slice(1), cl = (e) => e % Vu === aS;
function Wm(e) {
  const { Fn: t, BASE: n } = po, r = t.fromBytes(e), i = n.multiply(r);
  return { scalar: cl(i.y) ? r : t.neg(r), bytes: sl(i) };
}
function qm(e) {
  const t = fd;
  if (!t.isValidNot0(e))
    throw new Error("invalid x: Fail if x ≥ p");
  const n = t.create(e * e), r = t.create(n * e + BigInt(7));
  let i = t.sqrt(r);
  cl(i) || (i = t.neg(i));
  const o = po.fromAffine({ x: e, y: i });
  return o.assertValidity(), o;
}
const Do = Ls;
function Gm(...e) {
  return po.Fn.create(Do(pd("BIP0340/challenge", ...e)));
}
function Ey(e) {
  return Wm(e).bytes;
}
function cS(e, t, n = Vf(32)) {
  const { Fn: r, BASE: i } = po, o = Ae(e, void 0, "message"), { bytes: a, scalar: s } = Wm(t), c = Ae(n, 32, "auxRand"), d = r.toBytes(s ^ Do(pd("BIP0340/aux", c))), l = pd("BIP0340/nonce", d, a, o), u = r.create(Do(l));
  if (u === 0n)
    throw new Error("sign failed: k is zero");
  const f = i.multiply(u), p = cl(f.y) ? u : r.neg(u), w = sl(f), y = Gm(w, a, o), g = new Uint8Array(64);
  if (g.set(w, 0), g.set(r.toBytes(r.create(p + y * s)), 32), !Zm(g, o, a))
    throw new Error("sign: Invalid signature produced");
  return g;
}
function Zm(e, t, n) {
  const { Fp: r, Fn: i, BASE: o } = po, a = Ae(e, 64, "signature"), s = Ae(t, void 0, "message"), c = Ae(n, 32, "publicKey");
  try {
    const d = qm(Do(c)), l = Do(a.subarray(0, 32));
    if (!r.isValidNot0(l))
      return !1;
    const u = Do(a.subarray(32, 64));
    if (!i.isValidNot0(u))
      return !1;
    const f = Gm(i.toBytes(l), sl(d), s), p = o.multiplyUnsafe(u).add(d.multiplyUnsafe(i.neg(f))), { x: w, y } = p.toAffine();
    return !(p.is0() || !cl(y) || w !== l);
  } catch {
    return !1;
  }
}
const ti = /* @__PURE__ */ (() => {
  const n = (r) => (r = r === void 0 ? Vf(48) : r, Um(r, al.n));
  return Object.freeze({
    keygen: op(n, Ey),
    getPublicKey: Ey,
    sign: cS,
    verify: Zm,
    Point: po,
    utils: Object.freeze({
      randomSecretKey: n,
      taggedHash: pd,
      lift_x: qm,
      pointToBytes: sl
    }),
    lengths: Object.freeze({
      secretKey: 32,
      publicKey: 32,
      publicKeyHasPrefix: !1,
      signature: 64,
      seed: 48
    })
  });
})(), dS = /* @__PURE__ */ Uint8Array.from([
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
]), Ym = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), lS = Ym.map((e) => (9 * e + 5) % 16), Xm = /* @__PURE__ */ (() => {
  const n = [[Ym], [lS]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => dS[o]));
  return n;
})(), Jm = Xm[0], Qm = Xm[1], eb = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), uS = /* @__PURE__ */ Jm.map((e, t) => e.map((n) => eb[t][n])), fS = /* @__PURE__ */ Qm.map((e, t) => e.map((n) => eb[t][n])), pS = /* @__PURE__ */ Uint32Array.from([
  0,
  1518500249,
  1859775393,
  2400959708,
  2840853838
]), hS = /* @__PURE__ */ Uint32Array.from([
  1352829926,
  1548603684,
  1836072691,
  2053994217,
  0
]);
function Iy(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const dc = /* @__PURE__ */ new Uint32Array(16);
class yS extends rp {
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
      dc[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, a = o, s = this.h2 | 0, c = s, d = this.h3 | 0, l = d, u = this.h4 | 0, f = u;
    for (let p = 0; p < 5; p++) {
      const w = 4 - p, y = pS[p], g = hS[p], b = Jm[p], v = Qm[p], k = uS[p], m = fS[p];
      for (let x = 0; x < 16; x++) {
        const P = Qs(r + Iy(p, o, s, d) + dc[b[x]] + y, k[x]) + u | 0;
        r = u, u = d, d = Qs(s, 10) | 0, s = o, o = P;
      }
      for (let x = 0; x < 16; x++) {
        const P = Qs(i + Iy(w, a, c, l) + dc[v[x]] + g, m[x]) + f | 0;
        i = f, f = l, l = Qs(c, 10) | 0, c = a, a = P;
      }
    }
    this.set(this.h1 + s + l | 0, this.h2 + d + f | 0, this.h3 + u + i | 0, this.h4 + r + a | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    nr(dc);
  }
  destroy() {
    this.destroyed = !0, nr(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const ap = /* @__PURE__ */ rl(() => new yS()), wS = BigInt(0), Oa = BigInt(1), gS = BigInt(2), mS = BigInt(7), bS = BigInt(256), vS = BigInt(113), tb = [], nb = [], rb = [];
for (let e = 0, t = Oa, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], tb.push(2 * (5 * r + n)), nb.push((e + 1) * (e + 2) / 2 % 64);
  let i = wS;
  for (let o = 0; o < 7; o++)
    t = (t << Oa ^ (t >> mS) * vS) % bS, t & gS && (i ^= Oa << (Oa << BigInt(o)) - Oa);
  rb.push(i);
}
const ib = _m(rb, !0), kS = ib[0], xS = ib[1], Py = (e, t, n) => n > 32 ? p_(e, t, n) : u_(e, t, n), Cy = (e, t, n) => n > 32 ? h_(e, t, n) : f_(e, t, n);
function _S(e, t = 24) {
  if (er(t, "rounds"), t < 1 || t > 24)
    throw new Error('"rounds" expected integer 1..24');
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let a = 0; a < 10; a++)
      n[a] = e[a] ^ e[a + 10] ^ e[a + 20] ^ e[a + 30] ^ e[a + 40];
    for (let a = 0; a < 10; a += 2) {
      const s = (a + 8) % 10, c = (a + 2) % 10, d = n[c], l = n[c + 1], u = Py(d, l, 1) ^ n[s], f = Cy(d, l, 1) ^ n[s + 1];
      for (let p = 0; p < 50; p += 10)
        e[a + p] ^= u, e[a + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let a = 0; a < 24; a++) {
      const s = nb[a], c = Py(i, o, s), d = Cy(i, o, s), l = tb[a];
      i = e[l], o = e[l + 1], e[l] = c, e[l + 1] = d;
    }
    for (let a = 0; a < 50; a += 10) {
      const s = e[a], c = e[a + 1], d = e[a + 2], l = e[a + 3];
      e[a] ^= ~e[a + 2] & e[a + 4], e[a + 1] ^= ~e[a + 3] & e[a + 5], e[a + 2] ^= ~e[a + 4] & e[a + 6], e[a + 3] ^= ~e[a + 5] & e[a + 7], e[a + 4] ^= ~e[a + 6] & e[a + 8], e[a + 5] ^= ~e[a + 7] & e[a + 9], e[a + 6] ^= ~e[a + 8] & s, e[a + 7] ^= ~e[a + 9] & c, e[a + 8] ^= ~s & d, e[a + 9] ^= ~c & l;
    }
    e[0] ^= kS[r], e[1] ^= xS[r];
  }
  nr(n);
}
let SS = class ob {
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
    if (this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.canXOF = i, this.rounds = o, er(r, "outputLen"), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = b1(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    Gh(this.state32), _S(this.state32, this.rounds), Gh(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    Jo(this), tr(t);
    const { blockLen: n, state: r } = this, i = t.length;
    for (let o = 0; o < i; ) {
      const a = Math.min(n - this.pos, i - o);
      for (let s = 0; s < a; s++)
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
    Jo(this, !1), tr(t), this.finish();
    const n = this.state, { blockLen: r } = this;
    for (let i = 0, o = t.length; i < o; ) {
      this.posOut >= r && this.keccak();
      const a = Math.min(r - this.posOut, o - i);
      t.set(n.subarray(this.posOut, this.posOut + a), i), this.posOut += a, i += a;
    }
    return t;
  }
  xofInto(t) {
    if (!this.enableXOF)
      throw new Error("XOF is not possible for this instance");
    return this.writeInto(t);
  }
  xof(t) {
    return er(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (Df(t, this), this.finished)
      throw new Error("digest() was already called");
    this.writeInto(t.subarray(0, this.outputLen)), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.outputLen);
    return this.digestInto(t), t;
  }
  destroy() {
    this.destroyed = !0, nr(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: a } = this;
    return t ||= new ob(n, r, i, a, o), t.blockLen = n, t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = a, t.canXOF = this.canXOF, t.destroyed = this.destroyed, t;
  }
};
const AS = (e, t, n, r = {}) => rl(() => new SS(t, e, n), r), hd = /* @__PURE__ */ AS(1, 136, 32), ES = 1024 * 1024, ab = Object.getPrototypeOf(Uint8Array.prototype), IS = Object.getOwnPropertyDescriptor(ab, Symbol.toStringTag).get, PS = Object.getOwnPropertyDescriptor(ab, "byteLength").get, CS = Uint8Array.prototype.set;
function sb(e) {
  if (!Number.isSafeInteger(e) || e < 0) throw new Error("exact message byte length is invalid");
  if (e > ES) throw new Error("exact message exceeds the 1 MiB decoded limit");
}
function cb(e) {
  const t = e.startsWith("0x") ? 2 : 0;
  sb(Math.ceil((e.length - t) / 2));
}
function sp(e) {
  if (typeof e == "string")
    return cb(e), Qe(e.startsWith("0x") ? e.slice(2) : e);
  if (IS.call(e) !== "Uint8Array") throw new TypeError("exact message must be hex or Uint8Array");
  const t = PS.call(e);
  sb(t);
  const n = new Uint8Array(t);
  return CS.call(n, e), n;
}
const So = typeof globalThis == "object" && "crypto" in globalThis ? globalThis.crypto : void 0;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function dl(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Wu(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function Gt(e, ...t) {
  if (!dl(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function db(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  Wu(e.outputLen), Wu(e.blockLen);
}
function yd(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function TS(e, t) {
  Gt(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function vi(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Fo(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Un(e, t) {
  return e << 32 - t | e >>> t;
}
function lc(e, t) {
  return e << t | e >>> 32 - t >>> 0;
}
const lb = /* @ts-ignore */ typeof Uint8Array.from([]).toHex == "function" && typeof Uint8Array.fromHex == "function", OS = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function Gi(e) {
  if (Gt(e), lb)
    return e.toHex();
  let t = "";
  for (let n = 0; n < e.length; n++)
    t += OS[e[n]];
  return t;
}
const fr = { _0: 48, _9: 57, A: 65, F: 70, a: 97, f: 102 };
function Ty(e) {
  if (e >= fr._0 && e <= fr._9)
    return e - fr._0;
  if (e >= fr.A && e <= fr.F)
    return e - (fr.A - 10);
  if (e >= fr.a && e <= fr.f)
    return e - (fr.a - 10);
}
function us(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  if (lb)
    return Uint8Array.fromHex(e);
  const t = e.length, n = t / 2;
  if (t % 2)
    throw new Error("hex string expected, got unpadded hex of length " + t);
  const r = new Uint8Array(n);
  for (let i = 0, o = 0; i < n; i++, o += 2) {
    const a = Ty(e.charCodeAt(o)), s = Ty(e.charCodeAt(o + 1));
    if (a === void 0 || s === void 0) {
      const c = e[o] + e[o + 1];
      throw new Error('hex string expected, got non-hex character "' + c + '" at index ' + o);
    }
    r[i] = a * 16 + s;
  }
  return r;
}
function ub(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function cp(e) {
  return typeof e == "string" && (e = ub(e)), Gt(e), e;
}
function rn(...e) {
  let t = 0;
  for (let r = 0; r < e.length; r++) {
    const i = e[r];
    Gt(i), t += i.length;
  }
  const n = new Uint8Array(t);
  for (let r = 0, i = 0; r < e.length; r++) {
    const o = e[r];
    n.set(o, i), i += o.length;
  }
  return n;
}
let fb = class {
};
function dp(e) {
  const t = (r) => e().update(cp(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
function pb(e = 32) {
  if (So && typeof So.getRandomValues == "function")
    return So.getRandomValues(new Uint8Array(e));
  if (So && typeof So.randomBytes == "function")
    return Uint8Array.from(So.randomBytes(e));
  throw new Error("crypto.getRandomValues must be defined");
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const lp = /* @__PURE__ */ BigInt(0), qu = /* @__PURE__ */ BigInt(1);
function wd(e, t = "") {
  if (typeof e != "boolean") {
    const n = t && `"${t}"`;
    throw new Error(n + "expected boolean, got type=" + typeof e);
  }
  return e;
}
function Hi(e, t, n = "") {
  const r = dl(e), i = e?.length, o = t !== void 0;
  if (!r || o && i !== t) {
    const a = n && `"${n}" `, s = o ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
    throw new Error(a + "expected Uint8Array" + s + ", got " + c);
  }
  return e;
}
function uc(e) {
  const t = e.toString(16);
  return t.length & 1 ? "0" + t : t;
}
function hb(e) {
  if (typeof e != "string")
    throw new Error("hex string expected, got " + typeof e);
  return e === "" ? lp : BigInt("0x" + e);
}
function ll(e) {
  return hb(Gi(e));
}
function yb(e) {
  return Gt(e), hb(Gi(Uint8Array.from(e).reverse()));
}
function up(e, t) {
  return us(e.toString(16).padStart(t * 2, "0"));
}
function wb(e, t) {
  return up(e, t).reverse();
}
function zt(e, t, n) {
  let r;
  if (typeof t == "string")
    try {
      r = us(t);
    } catch (i) {
      throw new Error(e + " must be hex string or Uint8Array, cause: " + i);
    }
  else if (dl(t))
    r = Uint8Array.from(t);
  else
    throw new Error(e + " must be hex string or Uint8Array");
  return r.length, r;
}
const Zl = (e) => typeof e == "bigint" && lp <= e;
function RS(e, t, n) {
  return Zl(e) && Zl(t) && Zl(n) && t <= e && e < n;
}
function BS(e, t, n, r) {
  if (!RS(t, n, r))
    throw new Error("expected valid " + e + ": " + n + " <= n < " + r + ", got " + t);
}
function gb(e) {
  let t;
  for (t = 0; e > lp; e >>= qu, t += 1)
    ;
  return t;
}
const zs = (e) => (qu << BigInt(e)) - qu;
function KS(e, t, n) {
  if (typeof e != "number" || e < 2)
    throw new Error("hashLen must be a number");
  if (typeof t != "number" || t < 2)
    throw new Error("qByteLen must be a number");
  if (typeof n != "function")
    throw new Error("hmacFn must be a function");
  const r = (p) => new Uint8Array(p), i = (p) => Uint8Array.of(p);
  let o = r(e), a = r(e), s = 0;
  const c = () => {
    o.fill(1), a.fill(0), s = 0;
  }, d = (...p) => n(a, o, ...p), l = (p = r(0)) => {
    a = d(i(0), p), o = d(), p.length !== 0 && (a = d(i(1), p), o = d());
  }, u = () => {
    if (s++ >= 1e3)
      throw new Error("drbg: tried 1000 values");
    let p = 0;
    const w = [];
    for (; p < t; ) {
      o = d();
      const y = o.slice();
      w.push(y), p += o.length;
    }
    return rn(...w);
  };
  return (p, w) => {
    c(), l(p);
    let y;
    for (; !(y = w(u())); )
      l();
    return c(), y;
  };
}
function fp(e, t, n = {}) {
  if (!e || typeof e != "object")
    throw new Error("expected valid options object");
  function r(i, o, a) {
    const s = e[i];
    if (a && s === void 0)
      return;
    const c = typeof s;
    if (c !== o || s === null)
      throw new Error(`param "${i}" is invalid: expected ${o}, got ${c}`);
  }
  Object.entries(t).forEach(([i, o]) => r(i, o, !1)), Object.entries(n).forEach(([i, o]) => r(i, o, !0));
}
function Oy(e) {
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
const Mt = BigInt(0), $t = BigInt(1), Ni = /* @__PURE__ */ BigInt(2), mb = /* @__PURE__ */ BigInt(3), bb = /* @__PURE__ */ BigInt(4), vb = /* @__PURE__ */ BigInt(5), $S = /* @__PURE__ */ BigInt(7), kb = /* @__PURE__ */ BigInt(8), US = /* @__PURE__ */ BigInt(9), xb = /* @__PURE__ */ BigInt(16);
function tn(e, t) {
  const n = e % t;
  return n >= Mt ? n : t + n;
}
function Jt(e, t, n) {
  let r = e;
  for (; t-- > Mt; )
    r *= r, r %= n;
  return r;
}
function Ry(e, t) {
  if (e === Mt)
    throw new Error("invert: expected non-zero number");
  if (t <= Mt)
    throw new Error("invert: expected positive modulus, got " + t);
  let n = tn(e, t), r = t, i = Mt, o = $t;
  for (; n !== Mt; ) {
    const s = r / n, c = r % n, d = i - o * s;
    r = n, n = c, i = o, o = d;
  }
  if (r !== $t)
    throw new Error("invert: does not exist");
  return tn(i, t);
}
function pp(e, t, n) {
  if (!e.eql(e.sqr(t), n))
    throw new Error("Cannot find square root");
}
function _b(e, t) {
  const n = (e.ORDER + $t) / bb, r = e.pow(t, n);
  return pp(e, r, t), r;
}
function LS(e, t) {
  const n = (e.ORDER - vb) / kb, r = e.mul(t, Ni), i = e.pow(r, n), o = e.mul(t, i), a = e.mul(e.mul(o, Ni), i), s = e.mul(o, e.sub(a, e.ONE));
  return pp(e, s, t), s;
}
function zS(e) {
  const t = Hs(e), n = Sb(e), r = n(t, t.neg(t.ONE)), i = n(t, r), o = n(t, t.neg(r)), a = (e + $S) / xb;
  return (s, c) => {
    let d = s.pow(c, a), l = s.mul(d, r);
    const u = s.mul(d, i), f = s.mul(d, o), p = s.eql(s.sqr(l), c), w = s.eql(s.sqr(u), c);
    d = s.cmov(d, l, p), l = s.cmov(f, u, w);
    const y = s.eql(s.sqr(l), c), g = s.cmov(d, l, y);
    return pp(s, g, c), g;
  };
}
function Sb(e) {
  if (e < mb)
    throw new Error("sqrt is not defined for small field");
  let t = e - $t, n = 0;
  for (; t % Ni === Mt; )
    t /= Ni, n++;
  let r = Ni;
  const i = Hs(e);
  for (; By(i, r) === 1; )
    if (r++ > 1e3)
      throw new Error("Cannot find square root: probably non-prime P");
  if (n === 1)
    return _b;
  let o = i.pow(r, t);
  const a = (t + $t) / Ni;
  return function(c, d) {
    if (c.is0(d))
      return d;
    if (By(c, d) !== 1)
      throw new Error("Cannot find square root");
    let l = n, u = c.mul(c.ONE, o), f = c.pow(d, t), p = c.pow(d, a);
    for (; !c.eql(f, c.ONE); ) {
      if (c.is0(f))
        return c.ZERO;
      let w = 1, y = c.sqr(f);
      for (; !c.eql(y, c.ONE); )
        if (w++, y = c.sqr(y), w === l)
          throw new Error("Cannot find square root");
      const g = $t << BigInt(l - w - 1), b = c.pow(u, g);
      l = w, u = c.sqr(b), f = c.mul(f, u), p = c.mul(p, b);
    }
    return p;
  };
}
function HS(e) {
  return e % bb === mb ? _b : e % kb === vb ? LS : e % xb === US ? zS(e) : Sb(e);
}
const NS = [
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
function MS(e) {
  const t = {
    ORDER: "bigint",
    MASK: "bigint",
    BYTES: "number",
    BITS: "number"
  }, n = NS.reduce((r, i) => (r[i] = "function", r), t);
  return fp(e, n), e;
}
function DS(e, t, n) {
  if (n < Mt)
    throw new Error("invalid exponent, negatives unsupported");
  if (n === Mt)
    return e.ONE;
  if (n === $t)
    return t;
  let r = e.ONE, i = t;
  for (; n > Mt; )
    n & $t && (r = e.mul(r, i)), i = e.sqr(i), n >>= $t;
  return r;
}
function Ab(e, t, n = !1) {
  const r = new Array(t.length).fill(n ? e.ZERO : void 0), i = t.reduce((a, s, c) => e.is0(s) ? a : (r[c] = a, e.mul(a, s)), e.ONE), o = e.inv(i);
  return t.reduceRight((a, s, c) => e.is0(s) ? a : (r[c] = e.mul(a, r[c]), e.mul(a, s)), o), r;
}
function By(e, t) {
  const n = (e.ORDER - $t) / Ni, r = e.pow(t, n), i = e.eql(r, e.ONE), o = e.eql(r, e.ZERO), a = e.eql(r, e.neg(e.ONE));
  if (!i && !o && !a)
    throw new Error("invalid Legendre symbol result");
  return i ? 1 : o ? 0 : -1;
}
function Eb(e, t) {
  t !== void 0 && Wu(t);
  const n = t !== void 0 ? t : e.toString(2).length, r = Math.ceil(n / 8);
  return { nBitLength: n, nByteLength: r };
}
function Hs(e, t, n = !1, r = {}) {
  if (e <= Mt)
    throw new Error("invalid field: expected ORDER > 0, got " + e);
  let i, o, a = !1, s;
  if (typeof t == "object" && t != null) {
    if (r.sqrt || n)
      throw new Error("cannot specify opts in two arguments");
    const f = t;
    f.BITS && (i = f.BITS), f.sqrt && (o = f.sqrt), typeof f.isLE == "boolean" && (n = f.isLE), typeof f.modFromBytes == "boolean" && (a = f.modFromBytes), s = f.allowedLengths;
  } else
    typeof t == "number" && (i = t), r.sqrt && (o = r.sqrt);
  const { nBitLength: c, nByteLength: d } = Eb(e, i);
  if (d > 2048)
    throw new Error("invalid field: expected ORDER of <= 2048 bytes");
  let l;
  const u = Object.freeze({
    ORDER: e,
    isLE: n,
    BITS: c,
    BYTES: d,
    MASK: zs(c),
    ZERO: Mt,
    ONE: $t,
    allowedLengths: s,
    create: (f) => tn(f, e),
    isValid: (f) => {
      if (typeof f != "bigint")
        throw new Error("invalid field element: expected bigint, got " + typeof f);
      return Mt <= f && f < e;
    },
    is0: (f) => f === Mt,
    // is valid and invertible
    isValidNot0: (f) => !u.is0(f) && u.isValid(f),
    isOdd: (f) => (f & $t) === $t,
    neg: (f) => tn(-f, e),
    eql: (f, p) => f === p,
    sqr: (f) => tn(f * f, e),
    add: (f, p) => tn(f + p, e),
    sub: (f, p) => tn(f - p, e),
    mul: (f, p) => tn(f * p, e),
    pow: (f, p) => DS(u, f, p),
    div: (f, p) => tn(f * Ry(p, e), e),
    // Same as above, but doesn't normalize
    sqrN: (f) => f * f,
    addN: (f, p) => f + p,
    subN: (f, p) => f - p,
    mulN: (f, p) => f * p,
    inv: (f) => Ry(f, e),
    sqrt: o || ((f) => (l || (l = HS(e)), l(u, f))),
    toBytes: (f) => n ? wb(f, d) : up(f, d),
    fromBytes: (f, p = !0) => {
      if (s) {
        if (!s.includes(f.length) || f.length > d)
          throw new Error("Field.fromBytes: expected " + s + " bytes, got " + f.length);
        const y = new Uint8Array(d);
        y.set(f, n ? 0 : y.length - f.length), f = y;
      }
      if (f.length !== d)
        throw new Error("Field.fromBytes: expected " + d + " bytes, got " + f.length);
      let w = n ? yb(f) : ll(f);
      if (a && (w = tn(w, e)), !p && !u.isValid(w))
        throw new Error("invalid field element: outside of range 0..ORDER");
      return w;
    },
    // TODO: we don't need it here, move out to separate fn
    invertBatch: (f) => Ab(u, f),
    // We can't move this out because Fp6, Fp12 implement it
    // and it's unclear what to return in there.
    cmov: (f, p, w) => w ? p : f
  });
  return Object.freeze(u);
}
function Ib(e) {
  if (typeof e != "bigint")
    throw new Error("field order must be bigint");
  const t = e.toString(2).length;
  return Math.ceil(t / 8);
}
function Pb(e) {
  const t = Ib(e);
  return t + Math.ceil(t / 2);
}
function FS(e, t, n = !1) {
  const r = e.length, i = Ib(t), o = Pb(t);
  if (r < 16 || r < o || r > 1024)
    throw new Error("expected " + o + "-1024 bytes of input, got " + r);
  const a = n ? yb(e) : ll(e), s = tn(a, t - $t) + $t;
  return n ? wb(s, i) : up(s, i);
}
function jS(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), a = Number(n >> i & o), s = Number(n & o), c = r ? 4 : 0, d = r ? 0 : 4;
  e.setUint32(t + c, a, r), e.setUint32(t + d, s, r);
}
function VS(e, t, n) {
  return e & t ^ ~e & n;
}
function WS(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let hp = class extends fb {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Fo(this.buffer);
  }
  update(t) {
    yd(this), t = cp(t), Gt(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let a = 0; a < o; ) {
      const s = Math.min(i - this.pos, o - a);
      if (s === i) {
        const c = Fo(t);
        for (; i <= o - a; a += i)
          this.process(c, a);
        continue;
      }
      r.set(t.subarray(a, a + s), this.pos), this.pos += s, a += s, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    yd(this), TS(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: a } = this;
    n[a++] = 128, vi(this.buffer.subarray(a)), this.padOffset > i - a && (this.process(r, 0), a = 0);
    for (let u = a; u < i; u++)
      n[u] = 0;
    jS(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const s = Fo(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      s.setUint32(4 * u, l[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t || (t = new this.constructor()), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: a, pos: s } = this;
    return t.destroyed = a, t.finished = o, t.length = i, t.pos = s, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
};
const Vr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), St = /* @__PURE__ */ Uint32Array.from([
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
]), fc = /* @__PURE__ */ BigInt(2 ** 32 - 1), Ky = /* @__PURE__ */ BigInt(32);
function qS(e, t = !1) {
  return t ? { h: Number(e & fc), l: Number(e >> Ky & fc) } : { h: Number(e >> Ky & fc) | 0, l: Number(e & fc) | 0 };
}
function GS(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: a, l: s } = qS(e[o], t);
    [r[o], i[o]] = [a, s];
  }
  return [r, i];
}
const $y = (e, t, n) => e >>> n, Uy = (e, t, n) => e << 32 - n | t >>> n, Ao = (e, t, n) => e >>> n | t << 32 - n, Eo = (e, t, n) => e << 32 - n | t >>> n, pc = (e, t, n) => e << 64 - n | t >>> n - 32, hc = (e, t, n) => e >>> n - 32 | t << 64 - n;
function pr(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const ZS = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), YS = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, XS = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), JS = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, QS = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), eA = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, tA = /* @__PURE__ */ Uint32Array.from([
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
]), Wr = /* @__PURE__ */ new Uint32Array(64);
let nA = class extends hp {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = Vr[0] | 0, this.B = Vr[1] | 0, this.C = Vr[2] | 0, this.D = Vr[3] | 0, this.E = Vr[4] | 0, this.F = Vr[5] | 0, this.G = Vr[6] | 0, this.H = Vr[7] | 0;
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: a, G: s, H: c } = this;
    return [t, n, r, i, o, a, s, c];
  }
  // prettier-ignore
  set(t, n, r, i, o, a, s, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = a | 0, this.G = s | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      Wr[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = Wr[u - 15], p = Wr[u - 2], w = Un(f, 7) ^ Un(f, 18) ^ f >>> 3, y = Un(p, 17) ^ Un(p, 19) ^ p >>> 10;
      Wr[u] = y + Wr[u - 7] + w + Wr[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: a, E: s, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = Un(s, 6) ^ Un(s, 11) ^ Un(s, 25), p = l + f + VS(s, c, d) + tA[u] + Wr[u] | 0, y = (Un(r, 2) ^ Un(r, 13) ^ Un(r, 22)) + WS(r, i, o) | 0;
      l = d, d = c, c = s, s = a + p | 0, a = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, a = a + this.D | 0, s = s + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, a, s, c, d, l);
  }
  roundClean() {
    vi(Wr);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), vi(this.buffer);
  }
};
const Cb = GS([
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
].map((e) => BigInt(e))), rA = Cb[0], iA = Cb[1], qr = /* @__PURE__ */ new Uint32Array(80), Gr = /* @__PURE__ */ new Uint32Array(80);
let oA = class extends hp {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = St[0] | 0, this.Al = St[1] | 0, this.Bh = St[2] | 0, this.Bl = St[3] | 0, this.Ch = St[4] | 0, this.Cl = St[5] | 0, this.Dh = St[6] | 0, this.Dl = St[7] | 0, this.Eh = St[8] | 0, this.El = St[9] | 0, this.Fh = St[10] | 0, this.Fl = St[11] | 0, this.Gh = St[12] | 0, this.Gl = St[13] | 0, this.Hh = St[14] | 0, this.Hl = St[15] | 0;
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: a, Dh: s, Dl: c, Eh: d, El: l, Fh: u, Fl: f, Gh: p, Gl: w, Hh: y, Hl: g } = this;
    return [t, n, r, i, o, a, s, c, d, l, u, f, p, w, y, g];
  }
  // prettier-ignore
  set(t, n, r, i, o, a, s, c, d, l, u, f, p, w, y, g) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = a | 0, this.Dh = s | 0, this.Dl = c | 0, this.Eh = d | 0, this.El = l | 0, this.Fh = u | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = w | 0, this.Hh = y | 0, this.Hl = g | 0;
  }
  process(t, n) {
    for (let k = 0; k < 16; k++, n += 4)
      qr[k] = t.getUint32(n), Gr[k] = t.getUint32(n += 4);
    for (let k = 16; k < 80; k++) {
      const m = qr[k - 15] | 0, x = Gr[k - 15] | 0, P = Ao(m, x, 1) ^ Ao(m, x, 8) ^ $y(m, x, 7), R = Eo(m, x, 1) ^ Eo(m, x, 8) ^ Uy(m, x, 7), $ = qr[k - 2] | 0, T = Gr[k - 2] | 0, F = Ao($, T, 19) ^ pc($, T, 61) ^ $y($, T, 6), q = Eo($, T, 19) ^ hc($, T, 61) ^ Uy($, T, 6), I = XS(R, q, Gr[k - 7], Gr[k - 16]), E = JS(I, P, F, qr[k - 7], qr[k - 16]);
      qr[k] = E | 0, Gr[k] = I | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: a, Ch: s, Cl: c, Dh: d, Dl: l, Eh: u, El: f, Fh: p, Fl: w, Gh: y, Gl: g, Hh: b, Hl: v } = this;
    for (let k = 0; k < 80; k++) {
      const m = Ao(u, f, 14) ^ Ao(u, f, 18) ^ pc(u, f, 41), x = Eo(u, f, 14) ^ Eo(u, f, 18) ^ hc(u, f, 41), P = u & p ^ ~u & y, R = f & w ^ ~f & g, $ = QS(v, x, R, iA[k], Gr[k]), T = eA($, b, m, P, rA[k], qr[k]), F = $ | 0, q = Ao(r, i, 28) ^ pc(r, i, 34) ^ pc(r, i, 39), I = Eo(r, i, 28) ^ hc(r, i, 34) ^ hc(r, i, 39), E = r & o ^ r & s ^ o & s, _ = i & a ^ i & c ^ a & c;
      b = y | 0, v = g | 0, y = p | 0, g = w | 0, p = u | 0, w = f | 0, { h: u, l: f } = pr(d | 0, l | 0, T | 0, F | 0), d = s | 0, l = c | 0, s = o | 0, c = a | 0, o = r | 0, a = i | 0;
      const S = ZS(F, I, _);
      r = YS(S, T, q, E), i = S | 0;
    }
    ({ h: r, l: i } = pr(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: a } = pr(this.Bh | 0, this.Bl | 0, o | 0, a | 0), { h: s, l: c } = pr(this.Ch | 0, this.Cl | 0, s | 0, c | 0), { h: d, l } = pr(this.Dh | 0, this.Dl | 0, d | 0, l | 0), { h: u, l: f } = pr(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: w } = pr(this.Fh | 0, this.Fl | 0, p | 0, w | 0), { h: y, l: g } = pr(this.Gh | 0, this.Gl | 0, y | 0, g | 0), { h: b, l: v } = pr(this.Hh | 0, this.Hl | 0, b | 0, v | 0), this.set(r, i, o, a, s, c, d, l, u, f, p, w, y, g, b, v);
  }
  roundClean() {
    vi(qr, Gr);
  }
  destroy() {
    vi(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
};
const yp = /* @__PURE__ */ dp(() => new nA()), Ly = /* @__PURE__ */ dp(() => new oA());
let Tb = class extends fb {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, db(t);
    const r = cp(n);
    if (this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const i = this.blockLen, o = new Uint8Array(i);
    o.set(r.length > i ? t.create().update(r).digest() : r);
    for (let a = 0; a < o.length; a++)
      o[a] ^= 54;
    this.iHash.update(o), this.oHash = t.create();
    for (let a = 0; a < o.length; a++)
      o[a] ^= 106;
    this.oHash.update(o), vi(o);
  }
  update(t) {
    return yd(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    yd(this), Gt(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.oHash.outputLen);
    return this.digestInto(t), t;
  }
  _cloneInto(t) {
    t || (t = Object.create(Object.getPrototypeOf(this), {}));
    const { oHash: n, iHash: r, finished: i, destroyed: o, blockLen: a, outputLen: s } = this;
    return t = t, t.finished = i, t.destroyed = o, t.blockLen = a, t.outputLen = s, t.oHash = n._cloneInto(t.oHash), t.iHash = r._cloneInto(t.iHash), t;
  }
  clone() {
    return this._cloneInto();
  }
  destroy() {
    this.destroyed = !0, this.oHash.destroy(), this.iHash.destroy();
  }
};
const gd = (e, t, n) => new Tb(e, t).update(n).digest();
gd.create = (e, t) => new Tb(e, t);
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const ta = BigInt(0), Mi = BigInt(1);
function md(e, t) {
  const n = t.negate();
  return e ? n : t;
}
function Yl(e, t) {
  const n = Ab(e.Fp, t.map((r) => r.Z));
  return t.map((r, i) => e.fromAffine(r.toAffine(n[i])));
}
function Ob(e, t) {
  if (!Number.isSafeInteger(e) || e <= 0 || e > t)
    throw new Error("invalid window size, expected [1.." + t + "], got W=" + e);
}
function Xl(e, t) {
  Ob(e, t);
  const n = Math.ceil(t / e) + 1, r = 2 ** (e - 1), i = 2 ** e, o = zs(e), a = BigInt(e);
  return { windows: n, windowSize: r, mask: o, maxNumber: i, shiftBy: a };
}
function zy(e, t, n) {
  const { windowSize: r, mask: i, maxNumber: o, shiftBy: a } = n;
  let s = Number(e & i), c = e >> a;
  s > r && (s -= o, c += Mi);
  const d = t * r, l = d + Math.abs(s) - 1, u = s === 0, f = s < 0, p = t % 2 !== 0;
  return { nextN: c, offset: l, isZero: u, isNeg: f, isNegF: p, offsetF: d };
}
function aA(e, t) {
  if (!Array.isArray(e))
    throw new Error("array expected");
  e.forEach((n, r) => {
    if (!(n instanceof t))
      throw new Error("invalid point at index " + r);
  });
}
function sA(e, t) {
  if (!Array.isArray(e))
    throw new Error("array of scalars expected");
  e.forEach((n, r) => {
    if (!t.isValid(n))
      throw new Error("invalid scalar at index " + r);
  });
}
const Jl = /* @__PURE__ */ new WeakMap(), Rb = /* @__PURE__ */ new WeakMap();
function Ql(e) {
  return Rb.get(e) || 1;
}
function Hy(e) {
  if (e !== ta)
    throw new Error("invalid wNAF");
}
class cA {
  // Parametrized with a given Point class (not individual point)
  constructor(t, n) {
    this.BASE = t.BASE, this.ZERO = t.ZERO, this.Fn = t.Fn, this.bits = n;
  }
  // non-const time multiplication ladder
  _unsafeLadder(t, n, r = this.ZERO) {
    let i = t;
    for (; n > ta; )
      n & Mi && (r = r.add(i)), i = i.double(), n >>= Mi;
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
    const { windows: r, windowSize: i } = Xl(n, this.bits), o = [];
    let a = t, s = a;
    for (let c = 0; c < r; c++) {
      s = a, o.push(s);
      for (let d = 1; d < i; d++)
        s = s.add(a), o.push(s);
      a = s.double();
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
    const a = Xl(t, this.bits);
    for (let s = 0; s < a.windows; s++) {
      const { nextN: c, offset: d, isZero: l, isNeg: u, isNegF: f, offsetF: p } = zy(r, s, a);
      r = c, l ? o = o.add(md(f, n[p])) : i = i.add(md(u, n[d]));
    }
    return Hy(r), { p: i, f: o };
  }
  /**
   * Implements ec unsafe (non const-time) multiplication using precomputed tables and w-ary non-adjacent form.
   * @param acc accumulator point to add result of multiplication
   * @returns point
   */
  wNAFUnsafe(t, n, r, i = this.ZERO) {
    const o = Xl(t, this.bits);
    for (let a = 0; a < o.windows && r !== ta; a++) {
      const { nextN: s, offset: c, isZero: d, isNeg: l } = zy(r, a, o);
      if (r = s, !d) {
        const u = n[c];
        i = i.add(l ? u.negate() : u);
      }
    }
    return Hy(r), i;
  }
  getPrecomputes(t, n, r) {
    let i = Jl.get(n);
    return i || (i = this.precomputeWindow(n, t), t !== 1 && (typeof r == "function" && (i = r(i)), Jl.set(n, i))), i;
  }
  cached(t, n, r) {
    const i = Ql(t);
    return this.wNAF(i, this.getPrecomputes(i, t, r), n);
  }
  unsafe(t, n, r, i) {
    const o = Ql(t);
    return o === 1 ? this._unsafeLadder(t, n, i) : this.wNAFUnsafe(o, this.getPrecomputes(o, t, r), n, i);
  }
  // We calculate precomputes for elliptic curve point multiplication
  // using windowed method. This specifies window size and
  // stores precomputed values. Usually only base point would be precomputed.
  createCache(t, n) {
    Ob(n, this.bits), Rb.set(t, n), Jl.delete(t);
  }
  hasCache(t) {
    return Ql(t) !== 1;
  }
}
function dA(e, t, n, r) {
  let i = t, o = e.ZERO, a = e.ZERO;
  for (; n > ta || r > ta; )
    n & Mi && (o = o.add(i)), r & Mi && (a = a.add(i)), i = i.double(), n >>= Mi, r >>= Mi;
  return { p1: o, p2: a };
}
function lA(e, t, n, r) {
  aA(n, e), sA(r, t);
  const i = n.length, o = r.length;
  if (i !== o)
    throw new Error("arrays of points and scalars must have equal length");
  const a = e.ZERO, s = gb(BigInt(i));
  let c = 1;
  s > 12 ? c = s - 3 : s > 4 ? c = s - 2 : s > 0 && (c = 2);
  const d = zs(c), l = new Array(Number(d) + 1).fill(a), u = Math.floor((t.BITS - 1) / c) * c;
  let f = a;
  for (let p = u; p >= 0; p -= c) {
    l.fill(a);
    for (let y = 0; y < o; y++) {
      const g = r[y], b = Number(g >> BigInt(p) & d);
      l[b] = l[b].add(n[y]);
    }
    let w = a;
    for (let y = l.length - 1, g = a; y > 0; y--)
      g = g.add(l[y]), w = w.add(g);
    if (f = f.add(w), p !== 0)
      for (let y = 0; y < c; y++)
        f = f.double();
  }
  return f;
}
function Ny(e, t, n) {
  if (t) {
    if (t.ORDER !== e)
      throw new Error("Field.ORDER must match order: Fp == p, Fn == n");
    return MS(t), t;
  } else
    return Hs(e, { isLE: n });
}
function uA(e, t, n = {}, r) {
  if (r === void 0 && (r = e === "edwards"), !t || typeof t != "object")
    throw new Error(`expected valid ${e} CURVE object`);
  for (const c of ["p", "n", "h"]) {
    const d = t[c];
    if (!(typeof d == "bigint" && d > ta))
      throw new Error(`CURVE.${c} must be positive bigint`);
  }
  const i = Ny(t.p, n.Fp, r), o = Ny(t.n, n.Fn, r), s = ["Gx", "Gy", "a", "b"];
  for (const c of s)
    if (!i.isValid(t[c]))
      throw new Error(`CURVE.${c} must be valid field element of CURVE.Fp`);
  return t = Object.freeze(Object.assign({}, t)), { CURVE: t, Fp: i, Fn: o };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const My = (e, t) => (e + (e >= 0 ? t : -t) / Bb) / t;
function fA(e, t, n) {
  const [[r, i], [o, a]] = t, s = My(a * e, n), c = My(-i * e, n);
  let d = e - s * r - c * o, l = -s * i - c * a;
  const u = d < xr, f = l < xr;
  u && (d = -d), f && (l = -l);
  const p = zs(Math.ceil(gb(n) / 2)) + jo;
  if (d < xr || d >= p || l < xr || l >= p)
    throw new Error("splitScalar (endomorphism): failed, k=" + e);
  return { k1neg: u, k1: d, k2neg: f, k2: l };
}
function Gu(e) {
  if (!["compact", "recovered", "der"].includes(e))
    throw new Error('Signature format must be "compact", "recovered", or "der"');
  return e;
}
function eu(e, t) {
  const n = {};
  for (let r of Object.keys(t))
    n[r] = e[r] === void 0 ? t[r] : e[r];
  return wd(n.lowS, "lowS"), wd(n.prehash, "prehash"), n.format !== void 0 && Gu(n.format), n;
}
class pA extends Error {
  constructor(t = "") {
    super(t);
  }
}
const mr = {
  // asn.1 DER encoding utils
  Err: pA,
  // Basic building block is TLV (Tag-Length-Value)
  _tlv: {
    encode: (e, t) => {
      const { Err: n } = mr;
      if (e < 0 || e > 256)
        throw new n("tlv.encode: wrong tag");
      if (t.length & 1)
        throw new n("tlv.encode: unpadded data");
      const r = t.length / 2, i = uc(r);
      if (i.length / 2 & 128)
        throw new n("tlv.encode: long form length too big");
      const o = r > 127 ? uc(i.length / 2 | 128) : "";
      return uc(e) + o + i + t;
    },
    // v - value, l - left bytes (unparsed)
    decode(e, t) {
      const { Err: n } = mr;
      let r = 0;
      if (e < 0 || e > 256)
        throw new n("tlv.encode: wrong tag");
      if (t.length < 2 || t[r++] !== e)
        throw new n("tlv.decode: wrong tlv");
      const i = t[r++], o = !!(i & 128);
      let a = 0;
      if (!o)
        a = i;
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
          a = a << 8 | l;
        if (r += c, a < 128)
          throw new n("tlv.decode(long): not minimal encoding");
      }
      const s = t.subarray(r, r + a);
      if (s.length !== a)
        throw new n("tlv.decode: wrong value length");
      return { v: s, l: t.subarray(r + a) };
    }
  },
  // https://crypto.stackexchange.com/a/57734 Leftmost bit of first byte is 'negative' flag,
  // since we always use positive integers here. It must always be empty:
  // - add zero byte if exists
  // - if next byte doesn't have a flag, leading zero is not allowed (minimal encoding)
  _int: {
    encode(e) {
      const { Err: t } = mr;
      if (e < xr)
        throw new t("integer: negative integers are not allowed");
      let n = uc(e);
      if (Number.parseInt(n[0], 16) & 8 && (n = "00" + n), n.length & 1)
        throw new t("unexpected DER parsing assertion: unpadded hex");
      return n;
    },
    decode(e) {
      const { Err: t } = mr;
      if (e[0] & 128)
        throw new t("invalid signature integer: negative");
      if (e[0] === 0 && !(e[1] & 128))
        throw new t("invalid signature integer: unnecessary leading zero");
      return ll(e);
    }
  },
  toSig(e) {
    const { Err: t, _int: n, _tlv: r } = mr, i = zt("signature", e), { v: o, l: a } = r.decode(48, i);
    if (a.length)
      throw new t("invalid signature: left bytes after parsing");
    const { v: s, l: c } = r.decode(2, o), { v: d, l } = r.decode(2, c);
    if (l.length)
      throw new t("invalid signature: left bytes after parsing");
    return { r: n.decode(s), s: n.decode(d) };
  },
  hexFromSig(e) {
    const { _tlv: t, _int: n } = mr, r = t.encode(2, n.encode(e.r)), i = t.encode(2, n.encode(e.s)), o = r + i;
    return t.encode(48, o);
  }
}, xr = BigInt(0), jo = BigInt(1), Bb = BigInt(2), yc = BigInt(3), hA = BigInt(4);
function $o(e, t) {
  const { BYTES: n } = e;
  let r;
  if (typeof t == "bigint")
    r = t;
  else {
    let i = zt("private key", t);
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
function yA(e, t = {}) {
  const n = uA("weierstrass", e, t), { Fp: r, Fn: i } = n;
  let o = n.CURVE;
  const { h: a, n: s } = o;
  fp(t, {}, {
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
  const d = $b(r, i);
  function l() {
    if (!r.isOdd)
      throw new Error("compression is not supported: Field does not have .isOdd()");
  }
  function u(I, E, _) {
    const { x: S, y: O } = E.toAffine(), L = r.toBytes(S);
    if (wd(_, "isCompressed"), _) {
      l();
      const C = !r.isOdd(O);
      return rn(Kb(C), L);
    } else
      return rn(Uint8Array.of(4), L, r.toBytes(O));
  }
  function f(I) {
    Hi(I, void 0, "Point");
    const { publicKey: E, publicKeyUncompressed: _ } = d, S = I.length, O = I[0], L = I.subarray(1);
    if (S === E && (O === 2 || O === 3)) {
      const C = r.fromBytes(L);
      if (!r.isValid(C))
        throw new Error("bad point: is not on curve, wrong x");
      const A = y(C);
      let B;
      try {
        B = r.sqrt(A);
      } catch (Z) {
        const j = Z instanceof Error ? ": " + Z.message : "";
        throw new Error("bad point: is not on curve, sqrt error" + j);
      }
      l();
      const K = r.isOdd(B);
      return (O & 1) === 1 !== K && (B = r.neg(B)), { x: C, y: B };
    } else if (S === _ && O === 4) {
      const C = r.BYTES, A = r.fromBytes(L.subarray(0, C)), B = r.fromBytes(L.subarray(C, C * 2));
      if (!g(A, B))
        throw new Error("bad point: is not on curve");
      return { x: A, y: B };
    } else
      throw new Error(`bad point: got length ${S}, expected compressed=${E} or uncompressed=${_}`);
  }
  const p = t.toBytes || u, w = t.fromBytes || f;
  function y(I) {
    const E = r.sqr(I), _ = r.mul(E, I);
    return r.add(r.add(_, r.mul(I, o.a)), o.b);
  }
  function g(I, E) {
    const _ = r.sqr(E), S = y(I);
    return r.eql(_, S);
  }
  if (!g(o.Gx, o.Gy))
    throw new Error("bad curve params: generator point");
  const b = r.mul(r.pow(o.a, yc), hA), v = r.mul(r.sqr(o.b), BigInt(27));
  if (r.is0(r.add(b, v)))
    throw new Error("bad curve params: a or b");
  function k(I, E, _ = !1) {
    if (!r.isValid(E) || _ && r.is0(E))
      throw new Error(`bad point coordinate ${I}`);
    return E;
  }
  function m(I) {
    if (!(I instanceof T))
      throw new Error("ProjectivePoint expected");
  }
  function x(I) {
    if (!c || !c.basises)
      throw new Error("no endo");
    return fA(I, c.basises, i.ORDER);
  }
  const P = Oy((I, E) => {
    const { X: _, Y: S, Z: O } = I;
    if (r.eql(O, r.ONE))
      return { x: _, y: S };
    const L = I.is0();
    E == null && (E = L ? r.ONE : r.inv(O));
    const C = r.mul(_, E), A = r.mul(S, E), B = r.mul(O, E);
    if (L)
      return { x: r.ZERO, y: r.ZERO };
    if (!r.eql(B, r.ONE))
      throw new Error("invZ was invalid");
    return { x: C, y: A };
  }), R = Oy((I) => {
    if (I.is0()) {
      if (t.allowInfinityPoint && !r.is0(I.Y))
        return;
      throw new Error("bad point: ZERO");
    }
    const { x: E, y: _ } = I.toAffine();
    if (!r.isValid(E) || !r.isValid(_))
      throw new Error("bad point: x or y not field elements");
    if (!g(E, _))
      throw new Error("bad point: equation left != right");
    if (!I.isTorsionFree())
      throw new Error("bad point: not in prime-order subgroup");
    return !0;
  });
  function $(I, E, _, S, O) {
    return _ = new T(r.mul(_.X, I), _.Y, _.Z), E = md(S, E), _ = md(O, _), E.add(_);
  }
  class T {
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    constructor(E, _, S) {
      this.X = k("x", E), this.Y = k("y", _, !0), this.Z = k("z", S), Object.freeze(this);
    }
    static CURVE() {
      return o;
    }
    /** Does NOT validate if the point is valid. Use `.assertValidity()`. */
    static fromAffine(E) {
      const { x: _, y: S } = E || {};
      if (!E || !r.isValid(_) || !r.isValid(S))
        throw new Error("invalid affine point");
      if (E instanceof T)
        throw new Error("projective point not allowed");
      return r.is0(_) && r.is0(S) ? T.ZERO : new T(_, S, r.ONE);
    }
    static fromBytes(E) {
      const _ = T.fromAffine(w(Hi(E, void 0, "point")));
      return _.assertValidity(), _;
    }
    static fromHex(E) {
      return T.fromBytes(zt("pointHex", E));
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
    precompute(E = 8, _ = !0) {
      return q.createCache(this, E), _ || this.multiply(yc), this;
    }
    // TODO: return `this`
    /** A point on curve is valid if it conforms to equation. */
    assertValidity() {
      R(this);
    }
    hasEvenY() {
      const { y: E } = this.toAffine();
      if (!r.isOdd)
        throw new Error("Field doesn't support isOdd");
      return !r.isOdd(E);
    }
    /** Compare one point to another. */
    equals(E) {
      m(E);
      const { X: _, Y: S, Z: O } = this, { X: L, Y: C, Z: A } = E, B = r.eql(r.mul(_, A), r.mul(L, O)), K = r.eql(r.mul(S, A), r.mul(C, O));
      return B && K;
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
      const { a: E, b: _ } = o, S = r.mul(_, yc), { X: O, Y: L, Z: C } = this;
      let A = r.ZERO, B = r.ZERO, K = r.ZERO, H = r.mul(O, O), Z = r.mul(L, L), j = r.mul(C, C), M = r.mul(O, L);
      return M = r.add(M, M), K = r.mul(O, C), K = r.add(K, K), A = r.mul(E, K), B = r.mul(S, j), B = r.add(A, B), A = r.sub(Z, B), B = r.add(Z, B), B = r.mul(A, B), A = r.mul(M, A), K = r.mul(S, K), j = r.mul(E, j), M = r.sub(H, j), M = r.mul(E, M), M = r.add(M, K), K = r.add(H, H), H = r.add(K, H), H = r.add(H, j), H = r.mul(H, M), B = r.add(B, H), j = r.mul(L, C), j = r.add(j, j), H = r.mul(j, M), A = r.sub(A, H), K = r.mul(j, Z), K = r.add(K, K), K = r.add(K, K), new T(A, B, K);
    }
    // Renes-Costello-Batina exception-free addition formula.
    // There is 30% faster Jacobian formula, but it is not complete.
    // https://eprint.iacr.org/2015/1060, algorithm 1
    // Cost: 12M + 0S + 3*a + 3*b3 + 23add.
    add(E) {
      m(E);
      const { X: _, Y: S, Z: O } = this, { X: L, Y: C, Z: A } = E;
      let B = r.ZERO, K = r.ZERO, H = r.ZERO;
      const Z = o.a, j = r.mul(o.b, yc);
      let M = r.mul(_, L), D = r.mul(S, C), z = r.mul(O, A), U = r.add(_, S), N = r.add(L, C);
      U = r.mul(U, N), N = r.add(M, D), U = r.sub(U, N), N = r.add(_, O);
      let W = r.add(L, A);
      return N = r.mul(N, W), W = r.add(M, z), N = r.sub(N, W), W = r.add(S, O), B = r.add(C, A), W = r.mul(W, B), B = r.add(D, z), W = r.sub(W, B), H = r.mul(Z, N), B = r.mul(j, z), H = r.add(B, H), B = r.sub(D, H), H = r.add(D, H), K = r.mul(B, H), D = r.add(M, M), D = r.add(D, M), z = r.mul(Z, z), N = r.mul(j, N), D = r.add(D, z), z = r.sub(M, z), z = r.mul(Z, z), N = r.add(N, z), M = r.mul(D, N), K = r.add(K, M), M = r.mul(W, N), B = r.mul(U, B), B = r.sub(B, M), M = r.mul(U, D), H = r.mul(W, H), H = r.add(H, M), new T(B, K, H);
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
      const { endo: _ } = t;
      if (!i.isValidNot0(E))
        throw new Error("invalid scalar: out of range");
      let S, O;
      const L = (C) => q.cached(this, C, (A) => Yl(T, A));
      if (_) {
        const { k1neg: C, k1: A, k2neg: B, k2: K } = x(E), { p: H, f: Z } = L(A), { p: j, f: M } = L(K);
        O = Z.add(M), S = $(_.beta, H, j, C, B);
      } else {
        const { p: C, f: A } = L(E);
        S = C, O = A;
      }
      return Yl(T, [S, O])[0];
    }
    /**
     * Non-constant-time multiplication. Uses double-and-add algorithm.
     * It's faster, but should only be used when you don't care about
     * an exposed secret key e.g. sig verification, which works over *public* keys.
     */
    multiplyUnsafe(E) {
      const { endo: _ } = t, S = this;
      if (!i.isValid(E))
        throw new Error("invalid scalar: out of range");
      if (E === xr || S.is0())
        return T.ZERO;
      if (E === jo)
        return S;
      if (q.hasCache(this))
        return this.multiply(E);
      if (_) {
        const { k1neg: O, k1: L, k2neg: C, k2: A } = x(E), { p1: B, p2: K } = dA(T, S, L, A);
        return $(_.beta, B, K, O, C);
      } else
        return q.unsafe(S, E);
    }
    multiplyAndAddUnsafe(E, _, S) {
      const O = this.multiplyUnsafe(_).add(E.multiplyUnsafe(S));
      return O.is0() ? void 0 : O;
    }
    /**
     * Converts Projective point to affine (x, y) coordinates.
     * @param invertedZ Z^-1 (inverted zero) - optional, precomputation is useful for invertBatch
     */
    toAffine(E) {
      return P(this, E);
    }
    /**
     * Checks whether Point is free of torsion elements (is in prime subgroup).
     * Always torsion-free for cofactor=1 curves.
     */
    isTorsionFree() {
      const { isTorsionFree: E } = t;
      return a === jo ? !0 : E ? E(T, this) : q.unsafe(this, s).is0();
    }
    clearCofactor() {
      const { clearCofactor: E } = t;
      return a === jo ? this : E ? E(T, this) : this.multiplyUnsafe(a);
    }
    isSmallOrder() {
      return this.multiplyUnsafe(a).is0();
    }
    toBytes(E = !0) {
      return wd(E, "isCompressed"), this.assertValidity(), p(T, this, E);
    }
    toHex(E = !0) {
      return Gi(this.toBytes(E));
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
      return Yl(T, E);
    }
    static msm(E, _) {
      return lA(T, i, E, _);
    }
    static fromPrivateKey(E) {
      return T.BASE.multiply($o(i, E));
    }
  }
  T.BASE = new T(o.Gx, o.Gy, r.ONE), T.ZERO = new T(r.ZERO, r.ONE, r.ZERO), T.Fp = r, T.Fn = i;
  const F = i.BITS, q = new cA(T, t.endo ? Math.ceil(F / 2) : F);
  return T.BASE.precompute(8), T;
}
function Kb(e) {
  return Uint8Array.of(e ? 2 : 3);
}
function $b(e, t) {
  return {
    secretKey: t.BYTES,
    publicKey: 1 + e.BYTES,
    publicKeyUncompressed: 1 + 2 * e.BYTES,
    publicKeyHasPrefix: !0,
    signature: 2 * t.BYTES
  };
}
function wA(e, t = {}) {
  const { Fn: n } = e, r = t.randomBytes || pb, i = Object.assign($b(e.Fp, n), { seed: Pb(n.ORDER) });
  function o(p) {
    try {
      return !!$o(n, p);
    } catch {
      return !1;
    }
  }
  function a(p, w) {
    const { publicKey: y, publicKeyUncompressed: g } = i;
    try {
      const b = p.length;
      return w === !0 && b !== y || w === !1 && b !== g ? !1 : !!e.fromBytes(p);
    } catch {
      return !1;
    }
  }
  function s(p = r(i.seed)) {
    return FS(Hi(p, i.seed, "seed"), n.ORDER);
  }
  function c(p, w = !0) {
    return e.BASE.multiply($o(n, p)).toBytes(w);
  }
  function d(p) {
    const w = s(p);
    return { secretKey: w, publicKey: c(w) };
  }
  function l(p) {
    if (typeof p == "bigint")
      return !1;
    if (p instanceof e)
      return !0;
    const { secretKey: w, publicKey: y, publicKeyUncompressed: g } = i;
    if (n.allowedLengths || w === y)
      return;
    const b = zt("key", p).length;
    return b === y || b === g;
  }
  function u(p, w, y = !0) {
    if (l(p) === !0)
      throw new Error("first arg must be private key");
    if (l(w) === !1)
      throw new Error("second arg must be public key");
    const g = $o(n, p);
    return e.fromHex(w).multiply(g).toBytes(y);
  }
  return Object.freeze({ getPublicKey: c, getSharedSecret: u, keygen: d, Point: e, utils: {
    isValidSecretKey: o,
    isValidPublicKey: a,
    randomSecretKey: s,
    // TODO: remove
    isValidPrivateKey: o,
    randomPrivateKey: s,
    normPrivateKeyToScalar: (p) => $o(n, p),
    precompute(p = 8, w = e.BASE) {
      return w.precompute(p, !1);
    }
  }, lengths: i });
}
function gA(e, t, n = {}) {
  db(t), fp(n, {}, {
    hmac: "function",
    lowS: "boolean",
    randomBytes: "function",
    bits2int: "function",
    bits2int_modN: "function"
  });
  const r = n.randomBytes || pb, i = n.hmac || ((_, ...S) => gd(t, _, rn(...S))), { Fp: o, Fn: a } = e, { ORDER: s, BITS: c } = a, { keygen: d, getPublicKey: l, getSharedSecret: u, utils: f, lengths: p } = wA(e, n), w = {
    prehash: !1,
    lowS: typeof n.lowS == "boolean" ? n.lowS : !1,
    format: void 0,
    //'compact' as ECDSASigFormat,
    extraEntropy: !1
  }, y = "compact";
  function g(_) {
    const S = s >> jo;
    return _ > S;
  }
  function b(_, S) {
    if (!a.isValidNot0(S))
      throw new Error(`invalid signature ${_}: out of range 1..Point.Fn.ORDER`);
    return S;
  }
  function v(_, S) {
    Gu(S);
    const O = p.signature, L = S === "compact" ? O : S === "recovered" ? O + 1 : void 0;
    return Hi(_, L, `${S} signature`);
  }
  class k {
    constructor(S, O, L) {
      this.r = b("r", S), this.s = b("s", O), L != null && (this.recovery = L), Object.freeze(this);
    }
    static fromBytes(S, O = y) {
      v(S, O);
      let L;
      if (O === "der") {
        const { r: K, s: H } = mr.toSig(Hi(S));
        return new k(K, H);
      }
      O === "recovered" && (L = S[0], O = "compact", S = S.subarray(1));
      const C = a.BYTES, A = S.subarray(0, C), B = S.subarray(C, C * 2);
      return new k(a.fromBytes(A), a.fromBytes(B), L);
    }
    static fromHex(S, O) {
      return this.fromBytes(us(S), O);
    }
    addRecoveryBit(S) {
      return new k(this.r, this.s, S);
    }
    recoverPublicKey(S) {
      const O = o.ORDER, { r: L, s: C, recovery: A } = this;
      if (A == null || ![0, 1, 2, 3].includes(A))
        throw new Error("recovery id invalid");
      if (s * Bb < O && A > 1)
        throw new Error("recovery id is ambiguous for h>1 curve");
      const K = A === 2 || A === 3 ? L + s : L;
      if (!o.isValid(K))
        throw new Error("recovery id 2 or 3 invalid");
      const H = o.toBytes(K), Z = e.fromBytes(rn(Kb((A & 1) === 0), H)), j = a.inv(K), M = x(zt("msgHash", S)), D = a.create(-M * j), z = a.create(C * j), U = e.BASE.multiplyUnsafe(D).add(Z.multiplyUnsafe(z));
      if (U.is0())
        throw new Error("point at infinify");
      return U.assertValidity(), U;
    }
    // Signatures should be low-s, to prevent malleability.
    hasHighS() {
      return g(this.s);
    }
    toBytes(S = y) {
      if (Gu(S), S === "der")
        return us(mr.hexFromSig(this));
      const O = a.toBytes(this.r), L = a.toBytes(this.s);
      if (S === "recovered") {
        if (this.recovery == null)
          throw new Error("recovery bit must be present");
        return rn(Uint8Array.of(this.recovery), O, L);
      }
      return rn(O, L);
    }
    toHex(S) {
      return Gi(this.toBytes(S));
    }
    // TODO: remove
    assertValidity() {
    }
    static fromCompact(S) {
      return k.fromBytes(zt("sig", S), "compact");
    }
    static fromDER(S) {
      return k.fromBytes(zt("sig", S), "der");
    }
    normalizeS() {
      return this.hasHighS() ? new k(this.r, a.neg(this.s), this.recovery) : this;
    }
    toDERRawBytes() {
      return this.toBytes("der");
    }
    toDERHex() {
      return Gi(this.toBytes("der"));
    }
    toCompactRawBytes() {
      return this.toBytes("compact");
    }
    toCompactHex() {
      return Gi(this.toBytes("compact"));
    }
  }
  const m = n.bits2int || function(S) {
    if (S.length > 8192)
      throw new Error("input is too large");
    const O = ll(S), L = S.length * 8 - c;
    return L > 0 ? O >> BigInt(L) : O;
  }, x = n.bits2int_modN || function(S) {
    return a.create(m(S));
  }, P = zs(c);
  function R(_) {
    return BS("num < 2^" + c, _, xr, P), a.toBytes(_);
  }
  function $(_, S) {
    return Hi(_, void 0, "message"), S ? Hi(t(_), void 0, "prehashed message") : _;
  }
  function T(_, S, O) {
    if (["recovered", "canonical"].some((D) => D in O))
      throw new Error("sign() legacy options not supported");
    const { lowS: L, prehash: C, extraEntropy: A } = eu(O, w);
    _ = $(_, C);
    const B = x(_), K = $o(a, S), H = [R(K), R(B)];
    if (A != null && A !== !1) {
      const D = A === !0 ? r(p.secretKey) : A;
      H.push(zt("extraEntropy", D));
    }
    const Z = rn(...H), j = B;
    function M(D) {
      const z = m(D);
      if (!a.isValidNot0(z))
        return;
      const U = a.inv(z), N = e.BASE.multiply(z).toAffine(), W = a.create(N.x);
      if (W === xr)
        return;
      const Y = a.create(U * a.create(j + W * K));
      if (Y === xr)
        return;
      let X = (N.x === W ? 0 : 2) | Number(N.y & jo), Q = Y;
      return L && g(Y) && (Q = a.neg(Y), X ^= 1), new k(W, Q, X);
    }
    return { seed: Z, k2sig: M };
  }
  function F(_, S, O = {}) {
    _ = zt("message", _);
    const { seed: L, k2sig: C } = T(_, S, O);
    return KS(t.outputLen, a.BYTES, i)(L, C);
  }
  function q(_) {
    let S;
    const O = typeof _ == "string" || dl(_), L = !O && _ !== null && typeof _ == "object" && typeof _.r == "bigint" && typeof _.s == "bigint";
    if (!O && !L)
      throw new Error("invalid signature, expected Uint8Array, hex string or Signature instance");
    if (L)
      S = new k(_.r, _.s);
    else if (O) {
      try {
        S = k.fromBytes(zt("sig", _), "der");
      } catch (C) {
        if (!(C instanceof mr.Err))
          throw C;
      }
      if (!S)
        try {
          S = k.fromBytes(zt("sig", _), "compact");
        } catch {
          return !1;
        }
    }
    return S || !1;
  }
  function I(_, S, O, L = {}) {
    const { lowS: C, prehash: A, format: B } = eu(L, w);
    if (O = zt("publicKey", O), S = $(zt("message", S), A), "strict" in L)
      throw new Error("options.strict was renamed to lowS");
    const K = B === void 0 ? q(_) : k.fromBytes(zt("sig", _), B);
    if (K === !1)
      return !1;
    try {
      const H = e.fromBytes(O);
      if (C && K.hasHighS())
        return !1;
      const { r: Z, s: j } = K, M = x(S), D = a.inv(j), z = a.create(M * D), U = a.create(Z * D), N = e.BASE.multiplyUnsafe(z).add(H.multiplyUnsafe(U));
      return N.is0() ? !1 : a.create(N.x) === Z;
    } catch {
      return !1;
    }
  }
  function E(_, S, O = {}) {
    const { prehash: L } = eu(O, w);
    return S = $(S, L), k.fromBytes(_, "recovered").recoverPublicKey(S).toBytes();
  }
  return Object.freeze({
    keygen: d,
    getPublicKey: l,
    getSharedSecret: u,
    utils: f,
    lengths: p,
    Point: e,
    sign: F,
    verify: I,
    recoverPublicKey: E,
    Signature: k,
    hash: t
  });
}
function mA(e) {
  const t = {
    a: e.a,
    b: e.b,
    p: e.Fp.ORDER,
    n: e.n,
    h: e.h,
    Gx: e.Gx,
    Gy: e.Gy
  }, n = e.Fp;
  let r = e.allowedPrivateKeyLengths ? Array.from(new Set(e.allowedPrivateKeyLengths.map((a) => Math.ceil(a / 2)))) : void 0;
  const i = Hs(t.n, {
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
function bA(e) {
  const { CURVE: t, curveOpts: n } = mA(e), r = {
    hmac: e.hmac,
    randomBytes: e.randomBytes,
    lowS: e.lowS,
    bits2int: e.bits2int,
    bits2int_modN: e.bits2int_modN
  };
  return { CURVE: t, curveOpts: n, hash: e.hash, ecdsaOpts: r };
}
function vA(e, t) {
  const n = t.Point;
  return Object.assign({}, t, {
    ProjectivePoint: n,
    CURVE: Object.assign({}, e, Eb(n.Fn.ORDER, n.Fn.BITS))
  });
}
function kA(e) {
  const { CURVE: t, curveOpts: n, hash: r, ecdsaOpts: i } = bA(e), o = yA(t, n), a = gA(o, r, i);
  return vA(e, a);
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function xA(e, t) {
  const n = (r) => kA({ ...e, hash: r });
  return { ...n(t), create: n };
}
/*! noble-curves - MIT License (c) 2022 Paul Miller (paulmillr.com) */
const wp = {
  p: BigInt("0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffefffffc2f"),
  n: BigInt("0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"),
  h: BigInt(1),
  a: BigInt(0),
  b: BigInt(7),
  Gx: BigInt("0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"),
  Gy: BigInt("0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
}, _A = {
  beta: BigInt("0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee"),
  basises: [
    [BigInt("0x3086d221a7d46bcde86c90e49284eb15"), -BigInt("0xe4437ed6010e88286f547fa90abfe4c3")],
    [BigInt("0x114ca50f7a8e2f3f657c1108d9d44cfd8"), BigInt("0x3086d221a7d46bcde86c90e49284eb15")]
  ]
}, Dy = /* @__PURE__ */ BigInt(2);
function SA(e) {
  const t = wp.p, n = BigInt(3), r = BigInt(6), i = BigInt(11), o = BigInt(22), a = BigInt(23), s = BigInt(44), c = BigInt(88), d = e * e * e % t, l = d * d * e % t, u = Jt(l, n, t) * l % t, f = Jt(u, n, t) * l % t, p = Jt(f, Dy, t) * d % t, w = Jt(p, i, t) * p % t, y = Jt(w, o, t) * w % t, g = Jt(y, s, t) * y % t, b = Jt(g, c, t) * g % t, v = Jt(b, s, t) * y % t, k = Jt(v, n, t) * l % t, m = Jt(k, a, t) * w % t, x = Jt(m, r, t) * d % t, P = Jt(x, Dy, t);
  if (!Zu.eql(Zu.sqr(P), e))
    throw new Error("Cannot find square root");
  return P;
}
const Zu = Hs(wp.p, { sqrt: SA }), wr = xA({ ...wp, Fp: Zu, lowS: !0, endo: _A }, yp), AA = /* @__PURE__ */ Uint8Array.from([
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
]), Ub = Uint8Array.from(new Array(16).fill(0).map((e, t) => t)), EA = Ub.map((e) => (9 * e + 5) % 16), Lb = /* @__PURE__ */ (() => {
  const n = [[Ub], [EA]];
  for (let r = 0; r < 4; r++)
    for (let i of n)
      i.push(i[r].map((o) => AA[o]));
  return n;
})(), zb = Lb[0], Hb = Lb[1], Nb = /* @__PURE__ */ [
  [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8],
  [12, 13, 11, 15, 6, 9, 9, 7, 12, 15, 11, 13, 7, 8, 7, 7],
  [13, 15, 14, 11, 7, 7, 6, 8, 13, 14, 13, 12, 5, 5, 6, 9],
  [14, 11, 12, 14, 8, 6, 5, 5, 15, 12, 15, 14, 9, 9, 8, 6],
  [15, 12, 13, 13, 9, 5, 8, 6, 14, 11, 12, 11, 8, 6, 5, 5]
].map((e) => Uint8Array.from(e)), IA = /* @__PURE__ */ zb.map((e, t) => e.map((n) => Nb[t][n])), PA = /* @__PURE__ */ Hb.map((e, t) => e.map((n) => Nb[t][n])), CA = /* @__PURE__ */ Uint32Array.from([
  0,
  1518500249,
  1859775393,
  2400959708,
  2840853838
]), TA = /* @__PURE__ */ Uint32Array.from([
  1352829926,
  1548603684,
  1836072691,
  2053994217,
  0
]);
function Fy(e, t, n, r) {
  return e === 0 ? t ^ n ^ r : e === 1 ? t & n | ~t & r : e === 2 ? (t | ~n) ^ r : e === 3 ? t & r | n & ~r : t ^ (n | ~r);
}
const wc = /* @__PURE__ */ new Uint32Array(16);
class OA extends hp {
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
      wc[p] = t.getUint32(n, !0);
    let r = this.h0 | 0, i = r, o = this.h1 | 0, a = o, s = this.h2 | 0, c = s, d = this.h3 | 0, l = d, u = this.h4 | 0, f = u;
    for (let p = 0; p < 5; p++) {
      const w = 4 - p, y = CA[p], g = TA[p], b = zb[p], v = Hb[p], k = IA[p], m = PA[p];
      for (let x = 0; x < 16; x++) {
        const P = lc(r + Fy(p, o, s, d) + wc[b[x]] + y, k[x]) + u | 0;
        r = u, u = d, d = lc(s, 10) | 0, s = o, o = P;
      }
      for (let x = 0; x < 16; x++) {
        const P = lc(i + Fy(w, a, c, l) + wc[v[x]] + g, m[x]) + f | 0;
        i = f, f = l, l = lc(c, 10) | 0, c = a, a = P;
      }
    }
    this.set(this.h1 + s + l | 0, this.h2 + d + f | 0, this.h3 + u + i | 0, this.h4 + r + a | 0, this.h0 + o + c | 0);
  }
  roundClean() {
    vi(wc);
  }
  destroy() {
    this.destroyed = !0, vi(this.buffer), this.set(0, 0, 0, 0, 0);
  }
}
const RA = /* @__PURE__ */ dp(() => new OA());
/*! scure-base - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function fs(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Mb(e, t) {
  return Array.isArray(t) ? t.length === 0 ? !0 : e ? t.every((n) => typeof n == "string") : t.every((n) => Number.isSafeInteger(n)) : !1;
}
function Db(e) {
  if (typeof e != "function")
    throw new Error("function expected");
  return !0;
}
function na(e, t) {
  if (typeof t != "string")
    throw new Error(`${e}: string expected`);
  return !0;
}
function ba(e) {
  if (!Number.isSafeInteger(e))
    throw new Error(`invalid integer: ${e}`);
}
function bd(e) {
  if (!Array.isArray(e))
    throw new Error("array expected");
}
function vd(e, t) {
  if (!Mb(!0, t))
    throw new Error(`${e}: array of strings expected`);
}
function gp(e, t) {
  if (!Mb(!1, t))
    throw new Error(`${e}: array of numbers expected`);
}
// @__NO_SIDE_EFFECTS__
function ul(...e) {
  const t = (o) => o, n = (o, a) => (s) => o(a(s)), r = e.map((o) => o.encode).reduceRight(n, t), i = e.map((o) => o.decode).reduce(n, t);
  return { encode: r, decode: i };
}
// @__NO_SIDE_EFFECTS__
function mp(e) {
  const t = typeof e == "string" ? e.split("") : e, n = t.length;
  vd("alphabet", t);
  const r = new Map(t.map((i, o) => [i, o]));
  return {
    encode: (i) => (bd(i), i.map((o) => {
      if (!Number.isSafeInteger(o) || o < 0 || o >= n)
        throw new Error(`alphabet.encode: digit index outside alphabet "${o}". Allowed: ${e}`);
      return t[o];
    })),
    decode: (i) => (bd(i), i.map((o) => {
      na("alphabet.decode", o);
      const a = r.get(o);
      if (a === void 0)
        throw new Error(`Unknown letter: "${o}". Allowed: ${e}`);
      return a;
    }))
  };
}
// @__NO_SIDE_EFFECTS__
function bp(e = "") {
  return na("join", e), {
    encode: (t) => (vd("join.decode", t), t.join(e)),
    decode: (t) => (na("join.decode", t), t.split(e))
  };
}
// @__NO_SIDE_EFFECTS__
function BA(e, t = "=") {
  return ba(e), na("padding", t), {
    encode(n) {
      for (vd("padding.encode", n); n.length * e % 8; )
        n.push(t);
      return n;
    },
    decode(n) {
      vd("padding.decode", n);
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
function Yu(e, t, n) {
  if (t < 2)
    throw new Error(`convertRadix: invalid from=${t}, base cannot be less than 2`);
  if (n < 2)
    throw new Error(`convertRadix: invalid to=${n}, base cannot be less than 2`);
  if (bd(e), !e.length)
    return [];
  let r = 0;
  const i = [], o = Array.from(e, (s) => {
    if (ba(s), s < 0 || s >= t)
      throw new Error(`invalid integer: ${s}`);
    return s;
  }), a = o.length;
  for (; ; ) {
    let s = 0, c = !0;
    for (let d = r; d < a; d++) {
      const l = o[d], u = t * s, f = u + l;
      if (!Number.isSafeInteger(f) || u / t !== s || f - l !== u)
        throw new Error("convertRadix: carry overflow");
      const p = f / n;
      s = f % n;
      const w = Math.floor(p);
      if (o[d] = w, !Number.isSafeInteger(w) || w * n + s !== f)
        throw new Error("convertRadix: carry overflow");
      if (c)
        w ? c = !1 : r = d;
      else continue;
    }
    if (i.push(s), c)
      break;
  }
  for (let s = 0; s < e.length - 1 && e[s] === 0; s++)
    i.push(0);
  return i.reverse();
}
const Fb = (e, t) => t === 0 ? e : Fb(t, e % t), kd = /* @__NO_SIDE_EFFECTS__ */ (e, t) => e + (t - Fb(e, t)), Vc = /* @__PURE__ */ (() => {
  let e = [];
  for (let t = 0; t < 40; t++)
    e.push(2 ** t);
  return e;
})();
function xd(e, t, n, r) {
  if (bd(e), t <= 0 || t > 32)
    throw new Error(`convertRadix2: wrong from=${t}`);
  if (n <= 0 || n > 32)
    throw new Error(`convertRadix2: wrong to=${n}`);
  if (/* @__PURE__ */ kd(t, n) > 32)
    throw new Error(`convertRadix2: carry overflow from=${t} to=${n} carryBits=${/* @__PURE__ */ kd(t, n)}`);
  let i = 0, o = 0;
  const a = Vc[t], s = Vc[n] - 1, c = [];
  for (const d of e) {
    if (ba(d), d >= a)
      throw new Error(`convertRadix2: invalid data word=${d} from=${t}`);
    if (i = i << t | d, o + t > 32)
      throw new Error(`convertRadix2: carry overflow pos=${o} from=${t}`);
    for (o += t; o >= n; o -= n)
      c.push((i >> o - n & s) >>> 0);
    const l = Vc[o];
    if (l === void 0)
      throw new Error("invalid carry");
    i &= l - 1;
  }
  if (i = i << n - o & s, !r && o >= t)
    throw new Error("Excess padding");
  if (!r && i > 0)
    throw new Error(`Non-zero padding: ${i}`);
  return r && o > 0 && c.push(i >>> 0), c;
}
// @__NO_SIDE_EFFECTS__
function jb(e) {
  ba(e);
  const t = 2 ** 8;
  return {
    encode: (n) => {
      if (!fs(n))
        throw new Error("radix.encode input should be Uint8Array");
      return Yu(Array.from(n), t, e);
    },
    decode: (n) => (gp("radix.decode", n), Uint8Array.from(Yu(n, e, t)))
  };
}
// @__NO_SIDE_EFFECTS__
function Vb(e, t = !1) {
  if (ba(e), e <= 0 || e > 32)
    throw new Error("radix2: bits should be in (0..32]");
  if (/* @__PURE__ */ kd(8, e) > 32 || /* @__PURE__ */ kd(e, 8) > 32)
    throw new Error("radix2: carry overflow");
  return {
    encode: (n) => {
      if (!fs(n))
        throw new Error("radix2.encode input should be Uint8Array");
      return xd(Array.from(n), 8, e, !t);
    },
    decode: (n) => (gp("radix2.decode", n), Uint8Array.from(xd(n, e, 8, t)))
  };
}
function jy(e) {
  return Db(e), function(...t) {
    try {
      return e.apply(null, t);
    } catch {
    }
  };
}
function Wb(e, t) {
  return ba(e), Db(t), {
    encode(n) {
      if (!fs(n))
        throw new Error("checksum.encode: input should be Uint8Array");
      const r = t(n).slice(0, e), i = new Uint8Array(n.length + e);
      return i.set(n), i.set(r, n.length), i;
    },
    decode(n) {
      if (!fs(n))
        throw new Error("checksum.decode: input should be Uint8Array");
      const r = n.slice(0, -e), i = n.slice(-e), o = t(r).slice(0, e);
      for (let a = 0; a < e; a++)
        if (o[a] !== i[a])
          throw new Error("Invalid checksum");
      return r;
    }
  };
}
const gc = {
  alphabet: mp,
  chain: ul,
  checksum: Wb,
  convertRadix: Yu,
  convertRadix2: xd,
  radix: jb,
  radix2: Vb,
  join: bp,
  padding: BA
}, KA = /* @__NO_SIDE_EFFECTS__ */ (e) => /* @__PURE__ */ ul(/* @__PURE__ */ jb(58), /* @__PURE__ */ mp(e), /* @__PURE__ */ bp("")), qb = /* @__PURE__ */ KA("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"), Gb = (e) => /* @__PURE__ */ ul(Wb(4, (t) => e(e(t))), qb), $A = Gb, Xu = /* @__PURE__ */ ul(/* @__PURE__ */ mp("qpzry9x8gf2tvdw0s3jn54khce6mua7l"), /* @__PURE__ */ bp("")), Vy = [996825010, 642813549, 513874426, 1027748829, 705979059];
function Ra(e) {
  const t = e >> 25;
  let n = (e & 33554431) << 5;
  for (let r = 0; r < Vy.length; r++)
    (t >> r & 1) === 1 && (n ^= Vy[r]);
  return n;
}
function Wy(e, t, n = 1) {
  const r = e.length;
  let i = 1;
  for (let o = 0; o < r; o++) {
    const a = e.charCodeAt(o);
    if (a < 33 || a > 126)
      throw new Error(`Invalid prefix (${e})`);
    i = Ra(i) ^ a >> 5;
  }
  i = Ra(i);
  for (let o = 0; o < r; o++)
    i = Ra(i) ^ e.charCodeAt(o) & 31;
  for (let o of t)
    i = Ra(i) ^ o;
  for (let o = 0; o < 6; o++)
    i = Ra(i);
  return i ^= n, Xu.encode(xd([i % Vc[30]], 30, 5, !1));
}
// @__NO_SIDE_EFFECTS__
function Zb(e) {
  const t = e === "bech32" ? 1 : 734539939, n = /* @__PURE__ */ Vb(5), r = n.decode, i = n.encode, o = jy(r);
  function a(u, f, p = 90) {
    na("bech32.encode prefix", u), fs(f) && (f = Array.from(f)), gp("bech32.encode", f);
    const w = u.length;
    if (w === 0)
      throw new TypeError(`Invalid prefix length ${w}`);
    const y = w + 7 + f.length;
    if (p !== !1 && y > p)
      throw new TypeError(`Length ${y} exceeds limit ${p}`);
    const g = u.toLowerCase(), b = Wy(g, f, t);
    return `${g}1${Xu.encode(f)}${b}`;
  }
  function s(u, f = 90) {
    na("bech32.decode input", u);
    const p = u.length;
    if (p < 8 || f !== !1 && p > f)
      throw new TypeError(`invalid string length: ${p} (${u}). Expected (8..${f})`);
    const w = u.toLowerCase();
    if (u !== w && u !== u.toUpperCase())
      throw new Error("String must be lowercase or uppercase");
    const y = w.lastIndexOf("1");
    if (y === 0 || y === -1)
      throw new Error('Letter "1" must be present between prefix and data only');
    const g = w.slice(0, y), b = w.slice(y + 1);
    if (b.length < 6)
      throw new Error("Data must be at least 6 characters long");
    const v = Xu.decode(b).slice(0, -6), k = Wy(g, v, t);
    if (!b.endsWith(k))
      throw new Error(`Invalid checksum in ${u}: expected "${k}"`);
    return { prefix: g, words: v };
  }
  const c = jy(s);
  function d(u) {
    const { prefix: f, words: p } = s(u, !1);
    return { prefix: f, words: p, bytes: r(p) };
  }
  function l(u, f) {
    return a(u, i(f));
  }
  return {
    encode: a,
    decode: s,
    encodeFromBytes: l,
    decodeToBytes: d,
    decodeUnsafe: c,
    fromWords: r,
    fromWordsUnsafe: o,
    toWords: i
  };
}
const qy = /* @__PURE__ */ Zb("bech32"), Gy = /* @__PURE__ */ Zb("bech32m");
/*! scure-bip32 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const mc = wr.ProjectivePoint, tu = Gb(yp);
function Zy(e) {
  Gt(e);
  const t = e.length === 0 ? "0" : Gi(e);
  return BigInt("0x" + t);
}
function UA(e) {
  if (typeof e != "bigint")
    throw new Error("bigint expected");
  return us(e.toString(16).padStart(64, "0"));
}
const LA = ub("Bitcoin seed"), nu = { private: 76066276, public: 76067358 }, ru = 2147483648, zA = (e) => RA(yp(e)), HA = (e) => Fo(e).getUint32(0, !1), bc = (e) => {
  if (!Number.isSafeInteger(e) || e < 0 || e > 2 ** 32 - 1)
    throw new Error("invalid number, should be from 0 to 2**32-1, got " + e);
  const t = new Uint8Array(4);
  return Fo(t).setUint32(0, e, !1), t;
};
class oi {
  get fingerprint() {
    if (!this.pubHash)
      throw new Error("No publicKey set!");
    return HA(this.pubHash);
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
    return tu.encode(this.serialize(this.versions.private, rn(new Uint8Array([0]), t)));
  }
  get publicExtendedKey() {
    if (!this.pubKey)
      throw new Error("No public key");
    return tu.encode(this.serialize(this.versions.public, this.pubKey));
  }
  static fromMasterSeed(t, n = nu) {
    if (Gt(t), 8 * t.length < 128 || 8 * t.length > 512)
      throw new Error("HDKey: seed length must be between 128 and 512 bits; 256 bits is advised, got " + t.length);
    const r = gd(Ly, LA, t);
    return new oi({
      versions: n,
      chainCode: r.slice(32),
      privateKey: r.slice(0, 32)
    });
  }
  static fromExtendedKey(t, n = nu) {
    const r = tu.decode(t), i = Fo(r), o = i.getUint32(0, !1), a = {
      versions: n,
      depth: r[4],
      parentFingerprint: i.getUint32(5, !1),
      index: i.getUint32(9, !1),
      chainCode: r.slice(13, 45)
    }, s = r.slice(45), c = s[0] === 0;
    if (o !== n[c ? "private" : "public"])
      throw new Error("Version mismatch");
    return c ? new oi({ ...a, privateKey: s.slice(1) }) : new oi({ ...a, publicKey: s });
  }
  static fromJSON(t) {
    return oi.fromExtendedKey(t.xpriv);
  }
  constructor(t) {
    if (this.depth = 0, this.index = 0, this.chainCode = null, this.parentFingerprint = 0, !t || typeof t != "object")
      throw new Error("HDKey.constructor must not be called directly");
    if (this.versions = t.versions || nu, this.depth = t.depth || 0, this.chainCode = t.chainCode || null, this.index = t.index || 0, this.parentFingerprint = t.parentFingerprint || 0, !this.depth && (this.parentFingerprint || this.index))
      throw new Error("HDKey: zero depth with non-zero index/parent fingerprint");
    if (t.publicKey && t.privateKey)
      throw new Error("HDKey: publicKey and privateKey at same time.");
    if (t.privateKey) {
      if (!wr.utils.isValidPrivateKey(t.privateKey))
        throw new Error("Invalid private key");
      this.privKey = typeof t.privateKey == "bigint" ? t.privateKey : Zy(t.privateKey), this.privKeyBytes = UA(this.privKey), this.pubKey = wr.getPublicKey(t.privateKey, !0);
    } else if (t.publicKey)
      this.pubKey = mc.fromHex(t.publicKey).toRawBytes(!0);
    else
      throw new Error("HDKey: no public or private key provided");
    this.pubHash = zA(this.pubKey);
  }
  derive(t) {
    if (!/^[mM]'?/.test(t))
      throw new Error('Path must start with "m" or "M"');
    if (/^[mM]'?$/.test(t))
      return this;
    const n = t.replace(/^[mM]'?\//, "").split("/");
    let r = this;
    for (const i of n) {
      const o = /^(\d+)('?)$/.exec(i), a = o && o[1];
      if (!o || o.length !== 3 || typeof a != "string")
        throw new Error("invalid child index: " + i);
      let s = +a;
      if (!Number.isSafeInteger(s) || s >= ru)
        throw new Error("Invalid index");
      o[2] === "'" && (s += ru), r = r.deriveChild(s);
    }
    return r;
  }
  deriveChild(t) {
    if (!this.pubKey || !this.chainCode)
      throw new Error("No publicKey or chainCode set");
    let n = bc(t);
    if (t >= ru) {
      const s = this.privateKey;
      if (!s)
        throw new Error("Could not derive hardened child key");
      n = rn(new Uint8Array([0]), s, n);
    } else
      n = rn(this.pubKey, n);
    const r = gd(Ly, this.chainCode, n), i = Zy(r.slice(0, 32)), o = r.slice(32);
    if (!wr.utils.isValidPrivateKey(i))
      throw new Error("Tweak bigger than curve order");
    const a = {
      versions: this.versions,
      chainCode: o,
      depth: this.depth + 1,
      parentFingerprint: this.fingerprint,
      index: t
    };
    try {
      if (this.privateKey) {
        const s = tn(this.privKey + i, wr.CURVE.n);
        if (!wr.utils.isValidPrivateKey(s))
          throw new Error("The tweak was out of range or the resulted private key is invalid");
        a.privateKey = s;
      } else {
        const s = mc.fromHex(this.pubKey).add(mc.fromPrivateKey(i));
        if (s.equals(mc.ZERO))
          throw new Error("The tweak was equal to negative P, which made the result key invalid");
        a.publicKey = s.toRawBytes(!0);
      }
      return new oi(a);
    } catch {
      return this.deriveChild(t + 1);
    }
  }
  sign(t) {
    if (!this.privateKey)
      throw new Error("No privateKey set!");
    return Gt(t, 32), wr.sign(t, this.privKey).toCompactRawBytes();
  }
  verify(t, n) {
    if (Gt(t, 32), Gt(n, 64), !this.publicKey)
      throw new Error("No publicKey set!");
    let r;
    try {
      r = wr.Signature.fromCompact(n);
    } catch {
      return !1;
    }
    return wr.verify(r, t, this.publicKey);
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
    return Gt(n, 33), rn(bc(t), new Uint8Array([this.depth]), bc(this.parentFingerprint), bc(this.index), this.chainCode, n);
  }
}
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function NA(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function Ya(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function va(e, ...t) {
  if (!NA(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Yb(e) {
  if (typeof e != "function" || typeof e.create != "function")
    throw new Error("Hash should be wrapped by utils.createHasher");
  Ya(e.outputLen), Ya(e.blockLen);
}
function _d(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function MA(e, t) {
  va(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function oo(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function Wc(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function Ln(e, t) {
  return e << 32 - t | e >>> t;
}
function Xb(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function vp(e) {
  return typeof e == "string" && (e = Xb(e)), va(e), e;
}
function Yy(e) {
  return typeof e == "string" && (e = Xb(e)), va(e), e;
}
function DA(e, t) {
  if (t !== void 0 && {}.toString.call(t) !== "[object Object]")
    throw new Error("options should be object or undefined");
  return Object.assign(e, t);
}
let Jb = class {
};
function Qb(e) {
  const t = (r) => e().update(vp(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
class ev extends Jb {
  constructor(t, n) {
    super(), this.finished = !1, this.destroyed = !1, Yb(t);
    const r = vp(n);
    if (this.iHash = t.create(), typeof this.iHash.update != "function")
      throw new Error("Expected instance of class which extends utils.Hash");
    this.blockLen = this.iHash.blockLen, this.outputLen = this.iHash.outputLen;
    const i = this.blockLen, o = new Uint8Array(i);
    o.set(r.length > i ? t.create().update(r).digest() : r);
    for (let a = 0; a < o.length; a++)
      o[a] ^= 54;
    this.iHash.update(o), this.oHash = t.create();
    for (let a = 0; a < o.length; a++)
      o[a] ^= 106;
    this.oHash.update(o), oo(o);
  }
  update(t) {
    return _d(this), this.iHash.update(t), this;
  }
  digestInto(t) {
    _d(this), va(t, this.outputLen), this.finished = !0, this.iHash.digestInto(t), this.oHash.update(t), this.oHash.digestInto(t), this.destroy();
  }
  digest() {
    const t = new Uint8Array(this.oHash.outputLen);
    return this.digestInto(t), t;
  }
  _cloneInto(t) {
    t || (t = Object.create(Object.getPrototypeOf(this), {}));
    const { oHash: n, iHash: r, finished: i, destroyed: o, blockLen: a, outputLen: s } = this;
    return t = t, t.finished = i, t.destroyed = o, t.blockLen = a, t.outputLen = s, t.oHash = n._cloneInto(t.oHash), t.iHash = r._cloneInto(t.iHash), t;
  }
  clone() {
    return this._cloneInto();
  }
  destroy() {
    this.destroyed = !0, this.oHash.destroy(), this.iHash.destroy();
  }
}
const tv = (e, t, n) => new ev(e, t).update(n).digest();
tv.create = (e, t) => new ev(e, t);
function FA(e, t, n, r) {
  Yb(e);
  const i = DA({ dkLen: 32, asyncTick: 10 }, r), { c: o, dkLen: a, asyncTick: s } = i;
  if (Ya(o), Ya(a), Ya(s), o < 1)
    throw new Error("iterations (c) should be >= 1");
  const c = Yy(t), d = Yy(n), l = new Uint8Array(a), u = tv.create(e, c), f = u._cloneInto().update(d);
  return { c: o, dkLen: a, asyncTick: s, DK: l, PRF: u, PRFSalt: f };
}
function jA(e, t, n, r, i) {
  return e.destroy(), t.destroy(), r && r.destroy(), oo(i), n;
}
function VA(e, t, n, r) {
  const { c: i, dkLen: o, DK: a, PRF: s, PRFSalt: c } = FA(e, t, n, r);
  let d;
  const l = new Uint8Array(4), u = Wc(l), f = new Uint8Array(s.outputLen);
  for (let p = 1, w = 0; w < o; p++, w += s.outputLen) {
    const y = a.subarray(w, w + s.outputLen);
    u.setInt32(0, p, !1), (d = c._cloneInto(d)).update(l).digestInto(f), y.set(f.subarray(0, y.length));
    for (let g = 1; g < i; g++) {
      s._cloneInto(d).update(f).digestInto(f);
      for (let b = 0; b < y.length; b++)
        y[b] ^= f[b];
    }
  }
  return jA(s, c, a, d, f);
}
function WA(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), a = Number(n >> i & o), s = Number(n & o), c = r ? 4 : 0, d = r ? 0 : 4;
  e.setUint32(t + c, a, r), e.setUint32(t + d, s, r);
}
function qA(e, t, n) {
  return e & t ^ ~e & n;
}
function GA(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
let nv = class extends Jb {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = Wc(this.buffer);
  }
  update(t) {
    _d(this), t = vp(t), va(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let a = 0; a < o; ) {
      const s = Math.min(i - this.pos, o - a);
      if (s === i) {
        const c = Wc(t);
        for (; i <= o - a; a += i)
          this.process(c, a);
        continue;
      }
      r.set(t.subarray(a, a + s), this.pos), this.pos += s, a += s, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    _d(this), MA(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: a } = this;
    n[a++] = 128, oo(this.buffer.subarray(a)), this.padOffset > i - a && (this.process(r, 0), a = 0);
    for (let u = a; u < i; u++)
      n[u] = 0;
    WA(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const s = Wc(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      s.setUint32(4 * u, l[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t || (t = new this.constructor()), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: a, pos: s } = this;
    return t.destroyed = a, t.finished = o, t.length = i, t.pos = s, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
};
const Zr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), At = /* @__PURE__ */ Uint32Array.from([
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
]), vc = /* @__PURE__ */ BigInt(2 ** 32 - 1), Xy = /* @__PURE__ */ BigInt(32);
function ZA(e, t = !1) {
  return t ? { h: Number(e & vc), l: Number(e >> Xy & vc) } : { h: Number(e >> Xy & vc) | 0, l: Number(e & vc) | 0 };
}
function YA(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: a, l: s } = ZA(e[o], t);
    [r[o], i[o]] = [a, s];
  }
  return [r, i];
}
const Jy = (e, t, n) => e >>> n, Qy = (e, t, n) => e << 32 - n | t >>> n, Io = (e, t, n) => e >>> n | t << 32 - n, Po = (e, t, n) => e << 32 - n | t >>> n, kc = (e, t, n) => e << 64 - n | t >>> n - 32, xc = (e, t, n) => e >>> n - 32 | t << 64 - n;
function hr(e, t, n, r) {
  const i = (t >>> 0) + (r >>> 0);
  return { h: e + n + (i / 2 ** 32 | 0) | 0, l: i | 0 };
}
const XA = (e, t, n) => (e >>> 0) + (t >>> 0) + (n >>> 0), JA = (e, t, n, r) => t + n + r + (e / 2 ** 32 | 0) | 0, QA = (e, t, n, r) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0), eE = (e, t, n, r, i) => t + n + r + i + (e / 2 ** 32 | 0) | 0, tE = (e, t, n, r, i) => (e >>> 0) + (t >>> 0) + (n >>> 0) + (r >>> 0) + (i >>> 0), nE = (e, t, n, r, i, o) => t + n + r + i + o + (e / 2 ** 32 | 0) | 0, rE = /* @__PURE__ */ Uint32Array.from([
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
]), Yr = /* @__PURE__ */ new Uint32Array(64);
let iE = class extends nv {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = Zr[0] | 0, this.B = Zr[1] | 0, this.C = Zr[2] | 0, this.D = Zr[3] | 0, this.E = Zr[4] | 0, this.F = Zr[5] | 0, this.G = Zr[6] | 0, this.H = Zr[7] | 0;
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: a, G: s, H: c } = this;
    return [t, n, r, i, o, a, s, c];
  }
  // prettier-ignore
  set(t, n, r, i, o, a, s, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = a | 0, this.G = s | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      Yr[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = Yr[u - 15], p = Yr[u - 2], w = Ln(f, 7) ^ Ln(f, 18) ^ f >>> 3, y = Ln(p, 17) ^ Ln(p, 19) ^ p >>> 10;
      Yr[u] = y + Yr[u - 7] + w + Yr[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: a, E: s, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = Ln(s, 6) ^ Ln(s, 11) ^ Ln(s, 25), p = l + f + qA(s, c, d) + rE[u] + Yr[u] | 0, y = (Ln(r, 2) ^ Ln(r, 13) ^ Ln(r, 22)) + GA(r, i, o) | 0;
      l = d, d = c, c = s, s = a + p | 0, a = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, a = a + this.D | 0, s = s + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, a, s, c, d, l);
  }
  roundClean() {
    oo(Yr);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), oo(this.buffer);
  }
};
const rv = YA([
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
].map((e) => BigInt(e))), oE = rv[0], aE = rv[1], Xr = /* @__PURE__ */ new Uint32Array(80), Jr = /* @__PURE__ */ new Uint32Array(80);
class sE extends nv {
  constructor(t = 64) {
    super(128, t, 16, !1), this.Ah = At[0] | 0, this.Al = At[1] | 0, this.Bh = At[2] | 0, this.Bl = At[3] | 0, this.Ch = At[4] | 0, this.Cl = At[5] | 0, this.Dh = At[6] | 0, this.Dl = At[7] | 0, this.Eh = At[8] | 0, this.El = At[9] | 0, this.Fh = At[10] | 0, this.Fl = At[11] | 0, this.Gh = At[12] | 0, this.Gl = At[13] | 0, this.Hh = At[14] | 0, this.Hl = At[15] | 0;
  }
  // prettier-ignore
  get() {
    const { Ah: t, Al: n, Bh: r, Bl: i, Ch: o, Cl: a, Dh: s, Dl: c, Eh: d, El: l, Fh: u, Fl: f, Gh: p, Gl: w, Hh: y, Hl: g } = this;
    return [t, n, r, i, o, a, s, c, d, l, u, f, p, w, y, g];
  }
  // prettier-ignore
  set(t, n, r, i, o, a, s, c, d, l, u, f, p, w, y, g) {
    this.Ah = t | 0, this.Al = n | 0, this.Bh = r | 0, this.Bl = i | 0, this.Ch = o | 0, this.Cl = a | 0, this.Dh = s | 0, this.Dl = c | 0, this.Eh = d | 0, this.El = l | 0, this.Fh = u | 0, this.Fl = f | 0, this.Gh = p | 0, this.Gl = w | 0, this.Hh = y | 0, this.Hl = g | 0;
  }
  process(t, n) {
    for (let k = 0; k < 16; k++, n += 4)
      Xr[k] = t.getUint32(n), Jr[k] = t.getUint32(n += 4);
    for (let k = 16; k < 80; k++) {
      const m = Xr[k - 15] | 0, x = Jr[k - 15] | 0, P = Io(m, x, 1) ^ Io(m, x, 8) ^ Jy(m, x, 7), R = Po(m, x, 1) ^ Po(m, x, 8) ^ Qy(m, x, 7), $ = Xr[k - 2] | 0, T = Jr[k - 2] | 0, F = Io($, T, 19) ^ kc($, T, 61) ^ Jy($, T, 6), q = Po($, T, 19) ^ xc($, T, 61) ^ Qy($, T, 6), I = QA(R, q, Jr[k - 7], Jr[k - 16]), E = eE(I, P, F, Xr[k - 7], Xr[k - 16]);
      Xr[k] = E | 0, Jr[k] = I | 0;
    }
    let { Ah: r, Al: i, Bh: o, Bl: a, Ch: s, Cl: c, Dh: d, Dl: l, Eh: u, El: f, Fh: p, Fl: w, Gh: y, Gl: g, Hh: b, Hl: v } = this;
    for (let k = 0; k < 80; k++) {
      const m = Io(u, f, 14) ^ Io(u, f, 18) ^ kc(u, f, 41), x = Po(u, f, 14) ^ Po(u, f, 18) ^ xc(u, f, 41), P = u & p ^ ~u & y, R = f & w ^ ~f & g, $ = tE(v, x, R, aE[k], Jr[k]), T = nE($, b, m, P, oE[k], Xr[k]), F = $ | 0, q = Io(r, i, 28) ^ kc(r, i, 34) ^ kc(r, i, 39), I = Po(r, i, 28) ^ xc(r, i, 34) ^ xc(r, i, 39), E = r & o ^ r & s ^ o & s, _ = i & a ^ i & c ^ a & c;
      b = y | 0, v = g | 0, y = p | 0, g = w | 0, p = u | 0, w = f | 0, { h: u, l: f } = hr(d | 0, l | 0, T | 0, F | 0), d = s | 0, l = c | 0, s = o | 0, c = a | 0, o = r | 0, a = i | 0;
      const S = XA(F, I, _);
      r = JA(S, T, q, E), i = S | 0;
    }
    ({ h: r, l: i } = hr(this.Ah | 0, this.Al | 0, r | 0, i | 0)), { h: o, l: a } = hr(this.Bh | 0, this.Bl | 0, o | 0, a | 0), { h: s, l: c } = hr(this.Ch | 0, this.Cl | 0, s | 0, c | 0), { h: d, l } = hr(this.Dh | 0, this.Dl | 0, d | 0, l | 0), { h: u, l: f } = hr(this.Eh | 0, this.El | 0, u | 0, f | 0), { h: p, l: w } = hr(this.Fh | 0, this.Fl | 0, p | 0, w | 0), { h: y, l: g } = hr(this.Gh | 0, this.Gl | 0, y | 0, g | 0), { h: b, l: v } = hr(this.Hh | 0, this.Hl | 0, b | 0, v | 0), this.set(r, i, o, a, s, c, d, l, u, f, p, w, y, g, b, v);
  }
  roundClean() {
    oo(Xr, Jr);
  }
  destroy() {
    oo(this.buffer), this.set(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  }
}
const cE = /* @__PURE__ */ Qb(() => new iE()), dE = /* @__PURE__ */ Qb(() => new sE());
/*! scure-bip39 - MIT License (c) 2022 Patricio Palladino, Paul Miller (paulmillr.com) */
const lE = (e) => e[0] === "あいこくしん";
function iv(e) {
  if (typeof e != "string")
    throw new TypeError("invalid mnemonic type: " + typeof e);
  return e.normalize("NFKD");
}
function ov(e) {
  const t = iv(e), n = t.split(" ");
  if (![12, 15, 18, 21, 24].includes(n.length))
    throw new Error("Invalid mnemonic");
  return { nfkd: t, words: n };
}
function av(e) {
  va(e, 16, 20, 24, 28, 32);
}
const uE = (e) => {
  const t = 8 - e.length / 4;
  return new Uint8Array([cE(e)[0] >> t << t]);
};
function sv(e) {
  if (!Array.isArray(e) || e.length !== 2048 || typeof e[0] != "string")
    throw new Error("Wordlist: expected array of 2048 strings");
  return e.forEach((t) => {
    if (typeof t != "string")
      throw new Error("wordlist: non-string element: " + t);
  }), gc.chain(gc.checksum(1, uE), gc.radix2(11, !0), gc.alphabet(e));
}
function cv(e, t) {
  const { words: n } = ov(e), r = sv(t).decode(n);
  return av(r), r;
}
function fE(e, t) {
  return av(e), sv(t).encode(e).join(lE(t) ? "　" : " ");
}
function pE(e, t) {
  try {
    cv(e, t);
  } catch {
    return !1;
  }
  return !0;
}
const hE = (e) => iv("mnemonic" + e);
function yE(e, t = "") {
  return VA(dE, ov(e).nfkd, hE(t), { c: 2048, dkLen: 64 });
}
const ka = `abandon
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
`), ra = "bitcoin-address-types-v1", Rr = 20, dv = new TextEncoder().encode(`avibe:protected-hd-wallet:v1
`), Di = new TextEncoder().encode(`avibe:protected-hd-seed-only:v1
`), lv = [16, 20, 24, 28, 32], wE = ["account", "evm", "bitcoin", "bitcoin_p2pkh", "bitcoin_p2wpkh", "solana"];
function En(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new Error("invalid protected HD object");
  return e;
}
function Gn(e, t) {
  if (Object.keys(e).length !== t.length || t.some((n) => !Object.hasOwn(e, n))) throw new Error("invalid protected HD fields");
}
function kp(e) {
  if (typeof e != "number" || !Number.isInteger(e) || e < 0 || e >= Rr) throw new Error("invalid protected HD account");
  return e;
}
function uv(e) {
  const t = En(e), n = kp(t.account);
  if (t.chain === "bitcoin") {
    if (Gn(t, ["chain", "account", "address_type"]), t.address_type !== "p2pkh" && t.address_type !== "p2wpkh" && t.address_type !== "p2tr") throw new Error("invalid protected HD Bitcoin address type");
    return { chain: "bitcoin", account: n, address_type: t.address_type };
  }
  if (Gn(t, ["chain", "account"]), t.chain !== "evm" && t.chain !== "solana") throw new Error("invalid protected HD chain");
  return { chain: t.chain, account: n };
}
function ps(e, t, n = "p2tr") {
  if (kp(t), e === "evm") return `m/44'/60'/0'/0/${t}`;
  if (e === "bitcoin") {
    const r = n === "p2pkh" ? 44 : n === "p2wpkh" ? 84 : n === "p2tr" ? 86 : void 0;
    if (r === void 0) throw new Error("invalid protected HD Bitcoin address type");
    return `m/${r}'/0'/0'/0/${t}`;
  }
  if (e === "solana") return `m/44'/501'/${t}'/0'`;
  throw new Error("invalid protected HD chain");
}
function vr(e, t = !1) {
  if (typeof e != "string" || !(t ? /^[0-9a-f]{64}$/ : /^(02|03)[0-9a-f]{64}$/).test(e)) throw new Error("invalid protected HD public key");
  const n = Qe(e);
  if (t ? !Kt.utils.isValidPublicKey(n, !1) : !Pe.utils.isValidPublicKey(n)) throw new Error("invalid protected HD public key");
  return e;
}
function ho(e) {
  const t = En(e);
  if (Gn(t, ["kind", "profile", "accounts"]), t.kind !== "hd-seed" || t.profile !== ra || !Array.isArray(t.accounts) || t.accounts.length !== Rr) throw new Error("invalid protected HD profile/table");
  return { kind: "hd-seed", profile: ra, accounts: t.accounts.map((n, r) => {
    const i = En(n);
    if (Gn(i, wE), kp(i.account) !== r) throw new Error("protected HD accounts must be ordered 0..19");
    return { account: r, evm: vr(i.evm), bitcoin: vr(i.bitcoin), solana: vr(i.solana, !0), bitcoin_p2pkh: vr(i.bitcoin_p2pkh), bitcoin_p2wpkh: vr(i.bitcoin_p2wpkh) };
  }) };
}
function gE(e) {
  if (!lv.includes(e.entropy.length) || e.seed.length !== 64 || typeof e.passphraseRequired != "boolean") throw new Error("invalid protected HD payload");
  const t = new Uint8Array(95 + e.entropy.length);
  return t.set(dv), t[29] = e.entropy.length, t.set(e.entropy, 30), t.set(e.seed, 30 + e.entropy.length), t[t.length - 1] = Number(e.passphraseRequired), t;
}
function fv(e) {
  const t = e[29];
  if (!lv.includes(t) || e.length !== 95 + t || dv.some((n, r) => n !== e[r]) || ![0, 1].includes(e[e.length - 1])) throw new Error("invalid protected HD payload");
  return { entropy: e.slice(30, 30 + t), seed: e.slice(30 + t, 94 + t), passphraseRequired: e[e.length - 1] === 1 };
}
function mE(e) {
  if (e.length !== 64) throw new Error("invalid protected HD seed-only payload");
  const t = new Uint8Array(Di.length + 64);
  return t.set(Di), t.set(e, Di.length), t;
}
function pv(e) {
  if (e.length === Di.length + 64 && Di.every((n, r) => n === e[r]))
    return e.slice(Di.length, Di.length + 64);
  const t = fv(e);
  return t.entropy.fill(0), t.seed;
}
function Ju(e) {
  e?.entropy.fill(0), e?.seed.fill(0);
}
function hv(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean).join(" ");
}
function bE(e) {
  return fE(e, ka);
}
function yv(e, t) {
  const n = hv(e), r = cv(n, ka);
  try {
    return { entropy: r, seed: yE(n, t), passphraseRequired: t.normalize("NFKD").length > 0 };
  } catch (i) {
    throw r.fill(0), i;
  }
}
function wv(e, t) {
  let n = Fu(Mu, new TextEncoder().encode("ed25519 seed"), e);
  try {
    for (const r of [44, 501, t, 0]) {
      const i = new Uint8Array(37);
      i.set(n.subarray(0, 32), 1), new DataView(i.buffer).setUint32(33, 2147483648 + r, !1);
      let o;
      try {
        o = Fu(Mu, n.subarray(32), i);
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
function vE(e, t, n) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const r = oi.fromMasterSeed(e);
  let i, o;
  try {
    if (i = r.derive(t), !i.privateKey) throw new Error("protected HD derivation failed");
    return o = new Uint8Array(i.privateKey), n(o);
  } finally {
    o?.fill(0), i?.wipePrivateData(), r.wipePrivateData();
  }
}
function ew(e, t, n) {
  const r = uv(t);
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  if (r.chain !== "solana") return vE(e, ps(r.chain, r.account, r.chain === "bitcoin" ? r.address_type : void 0), n);
  const i = wv(e, r.account);
  try {
    return n(i);
  } finally {
    i.fill(0);
  }
}
function hs(e) {
  if (e.length !== 64) throw new Error("protected HD seed must be 64 bytes");
  const t = oi.fromMasterSeed(e);
  try {
    return Array.from({ length: Rr }, (n, r) => {
      const i = (a) => {
        const s = t.derive(a);
        try {
          if (!s.publicKey) throw new Error("protected HD derivation failed");
          return J(s.publicKey);
        } finally {
          s.wipePrivateData();
        }
      }, o = wv(e, r);
      try {
        return { account: r, evm: i(ps("evm", r)), bitcoin: i(ps("bitcoin", r)), solana: J(Kt.getPublicKey(o)), bitcoin_p2pkh: i(`m/44'/0'/0'/0/${r}`), bitcoin_p2wpkh: i(`m/84'/0'/0'/0/${r}`) };
      } finally {
        o.fill(0);
      }
    });
  } finally {
    t.wipePrivateData();
  }
}
function fl(e) {
  const t = Qe(vr(e.evm)), n = J(hd(Pe.Point.fromBytes(t).toBytes(!1).slice(1)).slice(-20)), r = J(hd(new TextEncoder().encode(n))), i = (d) => ap(ue(Qe(vr(d)))), o = Qe(vr(e.bitcoin)).slice(1), a = BigInt(`0x${J(ti.utils.taggedHash("TapTweak", o))}`);
  if (a >= Pe.Point.Fn.ORDER) throw new Error("invalid protected HD Taproot tweak");
  const s = Pe.Point.fromBytes(new Uint8Array([2, ...o])), c = a === 0n ? s : s.add(Pe.Point.BASE.multiply(a));
  if (c.equals(Pe.Point.ZERO)) throw new Error("invalid protected HD Taproot output");
  return {
    eth: "0x" + [...n].map((d, l) => parseInt(r[l], 16) >= 8 ? d.toUpperCase() : d).join(""),
    btc_legacy: $A(ue).encode(new Uint8Array([0, ...i(e.bitcoin_p2pkh)])),
    btc_segwit: qy.encode("bc", [0, ...qy.toWords(i(e.bitcoin_p2wpkh))]),
    btc_taproot: Gy.encode("bc", [1, ...Gy.toWords(c.toBytes(!0).slice(1))]),
    solana: qb.encode(Qe(vr(e.solana, !0)))
  };
}
function xp(e) {
  const t = JSON.stringify([e.ciphertext, e.nonce, e.wrap_meta]).replace(/[\u007f-\uffff]/g, (n) => "\\u" + n.charCodeAt(0).toString(16).padStart(4, "0"));
  return J(ue(new TextEncoder().encode(t)));
}
function Sd(e) {
  if (typeof e != "string" || e.length === 0 || e.length > 65536 || new TextEncoder().encode(e).length > 65536) throw new Error("invalid protected HD wrap_meta size/type");
  let t;
  try {
    t = JSON.parse(e);
  } catch {
    throw new Error("invalid protected HD wrap_meta JSON");
  }
  const n = (i) => {
    for (let o = 0; o < i.length; o++) {
      const a = i.charCodeAt(o);
      if (a >= 55296 && a <= 56319) {
        const s = i.charCodeAt(++o);
        if (!(s >= 56320 && s <= 57343)) throw new Error("invalid protected HD Unicode");
      } else if (a >= 56320 && a <= 57343) throw new Error("invalid protected HD Unicode");
    }
  }, r = (i, o) => {
    if (typeof i == "string") n(i);
    else {
      if (typeof i == "number" && !Number.isFinite(i)) throw new Error("invalid protected HD JSON number");
      if (i && typeof i == "object") {
        if (o > 64) throw new Error("protected HD JSON is too deep");
        for (const [a, s] of Object.entries(i))
          n(a), r(s, o + 1);
      }
    }
  };
  return r(t, 1), En(t);
}
function Fi(e, t) {
  if (typeof e != "string" || e.length > Math.ceil(Math.max(...t) / 3) * 4 || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) throw new Error("invalid protected HD base64");
  const n = Uint8Array.from(atob(e), (r) => r.charCodeAt(0));
  if (!t.includes(n.length) || btoa(String.fromCharCode(...n)) !== e) throw new Error("invalid protected HD field length/encoding");
  return n;
}
function kE(e, t) {
  if (t.v !== 1 || t.scheme !== "machine-aesgcm-v1") throw new Error("invalid protected HD envelope version/scheme");
  Fi(e.nonce, [12]), Fi(e.ciphertext, [112, 127, 131, 135, 139, 143]), Fi(t.dek_nonce, [12]), Fi(t.wrapped_dek, [48]);
}
const tw = { '"': 34, "\\": 92, "/": 47, b: 8, f: 12, n: 10, r: 13, t: 9 };
function xE(e) {
  if (typeof e != "string") return !1;
  let t = 0;
  const n = () => {
    for (; t < e.length && /[\x20\t\r\n]/.test(e[t]); ) t += 1;
  }, r = (s) => {
    if (e[t++] !== '"') return !1;
    let c = 0, d = s !== void 0;
    for (; t < e.length; ) {
      let l = e.charCodeAt(t++);
      if (l === 34) return d && c === s.length;
      if (l === 92) {
        if (t >= e.length) return !1;
        const u = e[t++];
        if (u === "u") {
          const f = e.slice(t, t + 4);
          if (f.length !== 4 || !/^[0-9a-fA-F]{4}$/.test(f)) return !1;
          l = Number.parseInt(f, 16), t += 4;
        } else {
          if (!Object.hasOwn(tw, u)) return !1;
          l = tw[u];
        }
      }
      (s === void 0 || c >= s.length || l !== s.charCodeAt(c)) && (d = !1), c += 1;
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
    let s = 0;
    for (; t < e.length; ) {
      const c = e[t];
      if (c === '"') {
        r();
        continue;
      }
      if (t += 1, (c === "{" || c === "[") && (s += 1), (c === "}" || c === "]") && (s -= 1, s === 0))
        return;
    }
  }, o = () => {
    if (n(), e[t] !== "{")
      return i(), !1;
    t += 1;
    let s = !1;
    for (; ; ) {
      if (n(), e[t] === "}")
        return t += 1, s;
      if (e[t] !== '"') return !1;
      const c = r("kind");
      if (n(), e[t++] !== ":") return !1;
      if (n(), c && e[t] === '"' ? s = r("hd-seed") : (i(), c && (s = !1)), n(), e[t] === "}")
        return t += 1, s;
      if (e[t++] !== ",") return !1;
    }
  };
  if (n(), e[t++] !== "{") return !1;
  let a = !1;
  for (; ; ) {
    if (n(), e[t] === "}") return a;
    if (e[t] !== '"') return !1;
    const s = r("record_meta");
    if (n(), e[t++] !== ":") return !1;
    if (s ? a = o() : i(), n(), e[t] === "}") return a;
    if (e[t++] !== ",") return !1;
  }
}
const ia = "hpke-x25519-hkdfsha256-aes256gcm-v1", gv = "avault:blind-box:v1", _E = "avault:blind-box:aad:v1", ys = "machine-aesgcm-v1", pl = 1, SE = 2, AE = "avault:passkey-probe-salt:v1\0", EE = "avault:passkey-probe-fp:v1\0", hl = "ecdsa-secp256k1-recoverable", ws = "ed25519", Ad = "ecdsa-secp256k1-der", _p = "schnorr-secp256k1-bip340", gs = "schnorr-secp256k1-bip341-keypath", Ce = 32, Zn = 12, rr = 32, IE = "avault:protected-vmk:kek-passkey:v1", PE = "avibe:vault:root-unlock-proof-key:v1", CE = `avibe:vault:root-unlock-proof:v1
`, TE = /^[A-Za-z_][A-Za-z0-9_]*$/, OE = /^[A-Za-z_][A-Za-z0-9_]*(?:\.[a-z][a-z0-9_]{0,63})?$/, RE = "avault:protected-root-meta:v1", BE = new TextEncoder(), KE = new TextDecoder();
function Sp(e) {
  switch (e) {
    case ws:
    case hl:
    case Ad:
    case _p:
    case gs:
      return e;
    default:
      throw new Error("unsupported signing scheme");
  }
}
function Br(e) {
  if (e === void 0 || e === "secp256k1") return "secp256k1";
  if (e === "ed25519") return e;
  throw new Error("unsupported signing curve");
}
function Ap(e) {
  if (Sp(e), e === ws) throw new Error("Ed25519 requires exact-message signing, not a digest");
}
function ke(e, t = "bytes") {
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
function ut(e) {
  const t = ke(e), n = new ArrayBuffer(t.byteLength);
  return new Uint8Array(n).set(t), t.fill(0), n;
}
function qe(e) {
  return BE.encode(e);
}
function ms(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(ms).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${ms(t[n])}`).join(",")}}`;
}
function In(e) {
  const t = new Uint8Array(e);
  return crypto.getRandomValues(t), t;
}
function ee(e) {
  const t = ke(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return t.fill(0), btoa(n);
}
function G(e) {
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = t.padEnd(Math.ceil(t.length / 4) * 4, "=");
  return Uint8Array.from(atob(n), (r) => r.charCodeAt(0));
}
function an(e) {
  return Qe(e.startsWith("0x") ? e.slice(2) : e);
}
function nw(e) {
  return /^(0x)?[0-9a-fA-F]+$/.test(e) && (e.startsWith("0x"), e.length % 2 === 0) ? an(e) : G(e);
}
function $E(e) {
  return J(ke(e));
}
function xa(e, t = "bytes") {
  return ke(e, t);
}
function ve(e, t, n) {
  if (e.length !== t)
    throw new Error(`${n} must be ${t} bytes`);
}
function sn(e) {
  e && new Uint8Array(e).fill(0);
}
async function bs(e, t, n, r) {
  let i, o, a, s;
  try {
    i = ut(e), o = ut(t), a = ut(n), s = r ? ut(r) : void 0;
    const c = await crypto.subtle.importKey("raw", i, "AES-GCM", !1, ["encrypt"]), d = await crypto.subtle.encrypt(
      {
        name: "AES-GCM",
        iv: o,
        ...s ? { additionalData: s } : {}
      },
      c,
      a
    );
    return new Uint8Array(d);
  } finally {
    sn(i), sn(o), sn(a), sn(s);
  }
}
async function Ns(e, t, n, r) {
  let i, o, a, s;
  try {
    i = ut(e), o = ut(t), a = ut(n), s = r ? ut(r) : void 0;
    const c = await crypto.subtle.importKey("raw", i, "AES-GCM", !1, ["decrypt"]), d = await crypto.subtle.decrypt(
      {
        name: "AES-GCM",
        iv: o,
        ...s ? { additionalData: s } : {}
      },
      c,
      a
    );
    return new Uint8Array(d);
  } finally {
    sn(i), sn(o), sn(a), sn(s);
  }
}
async function UE(e, t, n, r) {
  let i, o, a;
  try {
    i = ut(e), o = ut(t), a = ut(n);
    const s = await crypto.subtle.importKey("raw", i, "HKDF", !1, ["deriveBits"]), c = await crypto.subtle.deriveBits(
      {
        name: "HKDF",
        hash: "SHA-256",
        salt: o,
        info: a
      },
      s,
      r * 8
    );
    return new Uint8Array(c);
  } finally {
    sn(i), sn(o), sn(a);
  }
}
async function mv(e, t) {
  const n = ke(e, "passkey PRF output");
  try {
    const r = ke(t, "passkey PRF salt");
    try {
      if (n.length === 0)
        throw new Error("passkey PRF output is empty");
      return ve(r, rr, "passkey PRF salt"), await UE(n, r, qe(IE), Ce);
    } finally {
      r.fill(0);
    }
  } finally {
    n.fill(0);
  }
}
function vs() {
  return In(Ce);
}
function Qu() {
  return In(rr);
}
function yl(e) {
  const t = ke(e, "passkey PRF salt");
  try {
    return ve(t, rr, "passkey PRF salt"), { prf: { eval: { first: ut(t) } } };
  } finally {
    t.fill(0);
  }
}
function Me(e) {
  const t = typeof e == "string" ? JSON.parse(e) : e;
  if (t?.v !== pl || !Array.isArray(t.copies))
    throw new Error("invalid protected wrap_meta");
  return t;
}
async function Xa(e, t, n) {
  let r, i, o;
  try {
    r = ke(e, "VMK"), ve(r, Ce, "VMK");
    const a = (n?.forbiddenNonces ?? []).map((d) => ke(d, "forbidden nonce"));
    let s = In(Zn);
    if (a.some((d) => oe(d, s)) && (s = In(Zn)), a.some((d) => oe(d, s)))
      throw new Error("fresh passkey copy nonce collided with forbidden nonce");
    o = ke(t.prfSalt, "passkey PRF salt"), ve(o, rr, "passkey PRF salt"), i = await mv(t.prfOutput, o);
    const c = await bs(i, s, r);
    return {
      kind: "passkey",
      kdf: "webauthn-prf-hkdf-sha256",
      prf_salt: ee(o),
      nonce: ee(s),
      wrapped: ee(c),
      ...t.credentialId ? { credential_id: t.credentialId } : {}
    };
  } finally {
    i?.fill(0), o?.fill(0), r?.fill(0);
  }
}
async function Ep(e, t) {
  const n = ke(e, "VMK");
  try {
    if (ve(n, Ce, "VMK"), t.length === 0)
      throw new Error("at least one protected unlock factor is required");
    if (t.length > SE)
      throw new Error("too many protected unlock factors");
    if (t.length > 1) {
      const o = ke(t[0].prfSalt, "passkey PRF salt");
      ve(o, rr, "passkey PRF salt");
      const a = [];
      for (const s of t) {
        const c = ke(s.prfSalt, "passkey PRF salt");
        if (ve(c, rr, "passkey PRF salt"), !oe(c, o))
          throw new Error("mismatched passkey PRF salt across copies");
        if (s.credentialId !== void 0) {
          const d = G(s.credentialId);
          if (d.length === 0) throw new Error("invalid passkey credential_id");
          if (a.some((l) => oe(l, d)))
            throw new Error("duplicate passkey credential_id across copies");
          a.push(d);
        }
      }
    }
    const r = [], i = [];
    for (const o of t) {
      const a = await Xa(n, o, { forbiddenNonces: i });
      i.push(G(a.nonce)), r.push(a);
    }
    return JSON.stringify({ v: pl, copies: r });
  } finally {
    n.fill(0);
  }
}
class bv extends Error {
  constructor() {
    super("passkey copy authentication failed"), this.name = "CopyDecryptAuthError";
  }
}
async function LE(e, t) {
  const n = G(e.prf_salt);
  if (t.prfSalt && ee(t.prfSalt) !== e.prf_salt)
    throw n.fill(0), new Error("passkey PRF salt does not match copy");
  const r = G(e.nonce), i = G(e.wrapped), o = await mv(t.prfOutput, n);
  try {
    return await Ns(o, r, i);
  } catch (a) {
    throw typeof a == "object" && a !== null && a.name === "OperationError" ? new bv() : a;
  } finally {
    o.fill(0), n.fill(0);
  }
}
function wl(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  if (t.kind !== "passkey" || typeof t.prf_salt != "string" || typeof t.nonce != "string" || typeof t.wrapped != "string")
    return !1;
  try {
    return !(G(t.prf_salt).length !== rr || G(t.nonce).length !== Zn || G(t.wrapped).length !== Ce + 16 || t.credential_id !== void 0 && t.credential_id !== null && t.credential_id !== "" && (typeof t.credential_id != "string" || G(t.credential_id).length === 0));
  } catch {
    return !1;
  }
}
function zE(e) {
  if (!wl(e)) return !1;
  const t = e;
  return !(t.credential_id !== void 0 && (typeof t.credential_id != "string" || t.credential_id.length === 0));
}
function HE(e, t) {
  if (e.length <= 1) return !1;
  const n = e[t];
  if (!wl(n)) return !0;
  const r = G(n.prf_salt), i = [G(n.nonce)], o = typeof n.credential_id == "string" && n.credential_id.length > 0, a = o ? [G(n.credential_id)] : [];
  for (let s = 0; s < e.length; s++) {
    if (s === t) continue;
    const c = e[s];
    if (!zE(c)) return !0;
    const d = G(c.prf_salt);
    if (!oe(d, r)) return !0;
    const l = G(c.nonce);
    if (i.some((u) => oe(u, l))) return !0;
    if (i.push(l), c.credential_id !== void 0) {
      const u = G(c.credential_id);
      if (a.some((f) => oe(f, u))) return !0;
      a.push(u);
    } else
      return !0;
  }
  return !o;
}
function rw(e, t) {
  if (!(typeof e.credential_id != "string" || e.credential_id.length === 0 || !t.credentialId && t.credentialIdBytes === void 0))
    try {
      const n = G(e.credential_id), r = t.credentialIdBytes !== void 0 ? ke(t.credentialIdBytes, "credentialId") : G(t.credentialId);
      return n.length === 0 || r.length === 0 ? void 0 : oe(r, n);
    } catch {
      return;
    }
}
async function ks(e, t) {
  const n = Me(e), r = [], i = [], o = [];
  for (const [d, l] of n.copies.entries())
    typeof l != "object" || l === null || l.kind !== "passkey" || (rw(l, t) === !0 ? r.push(d) : l.credential_id ? o.push(d) : i.push(d));
  let a = !1, s = null, c = !1;
  for (const d of [...r, ...i, ...o]) {
    const l = n.copies[d];
    try {
      const u = await LE(l, t);
      try {
        return ve(u, Ce, "VMK"), {
          vmk: u,
          copyIndex: d,
          ...typeof l.credential_id == "string" && l.credential_id.length > 0 ? { credentialId: l.credential_id } : {},
          otherCopyCorrupt: HE(n.copies, d)
        };
      } catch (f) {
        throw u.fill(0), f;
      }
    } catch (u) {
      if (u instanceof bv && wl(l)) {
        a = !0;
        const f = rw(l, t);
        f !== void 0 && (c = !0), f === !0 && s === null && (s = d);
      }
    }
  }
  if (a) {
    const d = {
      ...t.authFlags ? { auth_flags: t.authFlags } : {},
      factor_match: s !== null ? "matched" : c ? "unmatched" : "unknown",
      ...s !== null ? { copy_index: s } : {}
    }, l = d.factor_match === "unmatched" ? "passkey_wrong_credential" : (t.authFlags?.uv ?? t.uv) === !1 ? "passkey_uv_missing" : "passkey_prf_mismatch";
    throw new h(l, void 0, !1, d);
  }
  throw new Error("no protected VMK copy could be unwrapped");
}
async function Vn(e, t) {
  return (await ks(e, t)).vmk;
}
function vv(e, t) {
  const n = ke(e, "passkey probe salt");
  let r;
  try {
    ve(n, rr, "passkey probe salt");
    const i = qe(AE), o = new Uint8Array(i.length + n.length);
    let a;
    try {
      o.set(i, 0), o.set(n, i.length), a = ue(o);
    } finally {
      o.fill(0);
    }
    if (t !== void 0 && (r = ke(t, "VMK PRF salt"), ve(r, rr, "VMK PRF salt"), oe(n, r) || oe(a, r)))
      throw a.fill(0), new Error("passkey probe salt collides with VMK PRF salt");
    return a;
  } finally {
    n.fill(0), r?.fill(0);
  }
}
function NE(e, t, n) {
  const r = typeof e == "string" ? G(e) : ke(e, "credentialId"), i = ke(t, "evalProbe"), o = ke(n, "prfProbeOut"), a = qe(EE);
  let s;
  try {
    if (r.length === 0 || r.length > 4294967295)
      throw new Error("credentialId must be non-empty");
    if (ve(i, rr, "evalProbe"), o.length === 0)
      throw new Error("prfProbeOut must be non-empty");
    s = new Uint8Array(a.length + 4 + r.length + i.length + o.length);
    let c = 0;
    return s.set(a, c), c += a.length, new DataView(s.buffer, s.byteOffset + c, 4).setUint32(0, r.length, !1), c += 4, s.set(r, c), c += r.length, s.set(i, c), c += i.length, s.set(o, c), J(ue(s));
  } finally {
    s?.fill(0), o.fill(0), i.fill(0);
  }
}
function ME(e, t, n, r) {
  try {
    if (typeof e != "string" || !/^[0-9a-f]{64}$/.test(e))
      return !1;
    const i = NE(t, n, r);
    return oe(Qe(i), Qe(e));
  } finally {
    r instanceof Uint8Array && r.fill(0);
  }
}
function Ip(e) {
  const t = [], n = Me(e).copies;
  for (let r = 0; r < n.length; r++) {
    const i = n[r];
    wl(i) && t.push({
      copyIndex: r,
      entry: {
        prfSalt: G(i.prf_salt),
        ...typeof i.credential_id == "string" && i.credential_id.length > 0 ? { credentialId: i.credential_id } : {}
      }
    });
  }
  return t;
}
function ui(e) {
  return Ip(e).map((t) => t.entry);
}
function kv(e) {
  const t = { ...Me(e) };
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return J(ue(qe(ms(t))));
}
async function xv(e, t) {
  if (typeof t != "string" || !/^[0-9a-f]{64}$/.test(t))
    throw new Error("rootSha256 must be 64 lowercase hex characters");
  const n = ke(e, "VMK");
  let r;
  try {
    ve(n, Ce, "VMK"), r = ut(n);
    const i = await crypto.subtle.importKey("raw", r, "HKDF", !1, ["deriveKey"]), o = await crypto.subtle.deriveKey(
      {
        name: "HKDF",
        hash: "SHA-256",
        salt: new Uint8Array(0),
        info: qe(PE)
      },
      i,
      { name: "HMAC", hash: "SHA-256", length: 256 },
      !1,
      ["sign"]
    ), a = await crypto.subtle.sign("HMAC", o, ut(qe(CE + t)));
    return new Uint8Array(a);
  } finally {
    n.fill(0), sn(r);
  }
}
async function DE(e, t) {
  const n = kv(t);
  let r;
  try {
    return r = await xv(e, n), { rootSha256: n, rootUnlockProof: J(r) };
  } finally {
    r?.fill(0);
  }
}
async function FE(e, t) {
  const n = kv(t);
  let r;
  try {
    return r = await xv(e, n), { rootSha256: n, rollbackClearCommitment: J(ue(r)) };
  } finally {
    r?.fill(0);
  }
}
function xs(e, t) {
  const n = Me(e);
  return JSON.stringify({
    ...n,
    rp_id: t.rpId,
    vault_user_handle: t.vaultUserHandle
  });
}
function Pp(e) {
  const t = Me(e);
  return delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, JSON.stringify(t);
}
function Cp(e) {
  if (e.kind === "hd-seed") {
    if (e.publicKey !== void 0 || e.curve !== void 0 || !e.hd) throw new Error("invalid protected HD context");
    return ho(e.hd);
  }
  if (e.hd !== void 0) throw new Error("protected HD table requires HD metadata");
  if (!e.kind) {
    if (e.curve !== void 0) throw new Error("protected record curve requires keypair metadata");
    return;
  }
  const t = Br(e.curve);
  if (e.kind === "static") {
    if (e.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (e.kind === "keypair") {
    if (typeof e.publicKey != "string" || e.publicKey.length === 0)
      throw new Error("keypair protected record requires a public key");
    return t === "ed25519" && Bp(e.publicKey), {
      kind: "keypair",
      public_key: e.publicKey.toLowerCase(),
      ...t === "ed25519" ? { curve: t } : {}
    };
  }
  throw new Error("unsupported protected record kind");
}
function jE(e) {
  if (e === void 0) return;
  if (typeof e != "object" || e === null)
    throw new Error("protected record metadata is invalid");
  const t = e;
  if (t.kind === "hd-seed") return ho(t);
  if (t.curve !== void 0 && t.curve !== "ed25519")
    throw new Error("protected record metadata curve is invalid");
  if (t.kind === "static") {
    if (t.curve !== void 0) throw new Error("static protected records cannot carry a curve");
    return { kind: "static" };
  }
  if (t.kind === "keypair")
    return Cp({ kind: "keypair", publicKey: t.public_key, curve: t.curve });
  throw new Error("protected record metadata kind is invalid");
}
function Bn(e, t) {
  return t?.kind === "hd-seed" ? { name: e, kind: "hd-seed", hd: ho(t) } : {
    name: e,
    ...t ? { kind: t.kind } : {},
    ...t?.public_key ? { publicKey: t.public_key } : {},
    ...t?.curve ? { curve: t.curve } : {}
  };
}
function gl(e) {
  return qe(
    ms({
      domain: "avault:protected-record:aad:v2",
      name: e.kind === "keypair" || e.kind === "hd-seed" ? fi(e.name) : Pr(e.name),
      scheme: e.scheme ?? ys,
      version: e.version ?? pl,
      record: Cp(e) ?? null
    })
  );
}
async function Zi(e, t, n) {
  const r = ke(t, "VMK"), i = In(Ce);
  let o;
  try {
    ve(r, Ce, "VMK"), o = ke(e, "value");
    const a = gl(n), s = In(Zn), c = await bs(i, s, o, a), d = In(Zn), l = await bs(r, d, i, a);
    return {
      ciphertext: ee(c),
      nonce: ee(s),
      dek_nonce: ee(d),
      wrapped_dek: ee(l)
    };
  } finally {
    i.fill(0), r.fill(0), o?.fill(0);
  }
}
async function Tp(e, t, n) {
  const r = ke(t, "VMK");
  try {
    ve(r, Ce, "VMK");
    const i = await Ns(
      r,
      G(e.dek_nonce),
      G(e.wrapped_dek),
      gl(n)
    );
    try {
      return ve(i, Ce, "DEK"), i;
    } catch (o) {
      throw i.fill(0), o;
    }
  } finally {
    r.fill(0);
  }
}
async function VE(e, t, n, r) {
  let i, o, a;
  try {
    i = ke(t, "old VMK"), o = ke(n, "new VMK"), ve(i, Ce, "old VMK"), ve(o, Ce, "new VMK");
    const s = G(e.dek_nonce);
    ve(s, Zn, "DEK nonce");
    const c = G(e.wrapped_dek);
    ve(c, Ce + 16, "wrapped DEK");
    const d = gl(r);
    a = await Ns(i, s, c, d), ve(a, Ce, "DEK");
    let l = In(Zn);
    if (oe(l, s) && (l = In(Zn)), oe(l, s))
      throw new Error("fresh DEK nonce collided with previous nonce");
    const u = await bs(o, l, a, d);
    return {
      dek_nonce: ee(l),
      wrapped_dek: ee(u)
    };
  } finally {
    a?.fill(0), i?.fill(0), o?.fill(0);
  }
}
async function cn(e, t, n) {
  const r = await Tp(e, t, n);
  try {
    return await Ns(
      r,
      G(e.nonce),
      G(e.ciphertext),
      gl(n)
    );
  } finally {
    r.fill(0);
  }
}
function Yi(e, t, n) {
  const r = Me(t);
  if ("dek_nonce" in r || "wrapped_dek" in r)
    throw new Error("vmk wrap_meta must not already carry a wrapped DEK");
  if ("scheme" in r && r.scheme !== ys)
    throw new Error("protected wrap_meta has unsupported scheme");
  const i = n ? Cp(n) : void 0;
  return {
    ciphertext: e.ciphertext,
    nonce: e.nonce,
    wrap_meta: JSON.stringify({
      ...r,
      scheme: ys,
      ...i ? { record_meta: i } : {},
      dek_nonce: e.dek_nonce,
      wrapped_dek: e.wrapped_dek
    })
  };
}
function Ut(e) {
  const t = xE(e.wrap_meta), n = Me(t ? Sd(e.wrap_meta) : e.wrap_meta);
  if (n.record_meta?.kind === "hd-seed") {
    const c = t ? n : Sd(e.wrap_meta);
    kE(e, c);
  }
  const { dek_nonce: r, wrapped_dek: i, record_meta: o, ...a } = n;
  if (typeof r != "string" || typeof i != "string")
    throw new Error("protected record wrap_meta is missing the wrapped DEK");
  const s = jE(o);
  return {
    sealed: { ciphertext: e.ciphertext, nonce: e.nonce, dek_nonce: r, wrapped_dek: i },
    vmkWrapMeta: JSON.stringify(a),
    ...s ? { recordMetadata: s } : {}
  };
}
function _v(e) {
  const t = { ...Me(e) };
  return delete t.root_meta, delete t.dek_nonce, delete t.wrapped_dek, delete t.record_meta, delete t.scheme, qe(ms({ domain: RE, vault: t }));
}
async function oa(e, t, n, r) {
  const i = (r?.forbiddenNonces ?? []).map((s) => ke(s, "forbidden root_meta nonce"));
  let o = In(Zn);
  for (let s = 0; s < 8 && i.some((c) => oe(c, o)); s++)
    o = In(Zn);
  if (i.some((s) => oe(s, o)))
    throw new Error("fresh root_meta nonce collided with forbidden nonce");
  const a = qe(JSON.stringify(t));
  try {
    const s = await bs(e, o, a, _v(n));
    return { v: 1, nonce: ee(o), ciphertext: ee(s) };
  } finally {
    a.fill(0);
  }
}
async function ir(e, t) {
  const n = Me(e).root_meta;
  if (!n) return null;
  if (n.v !== 1 || typeof n.nonce != "string" || typeof n.ciphertext != "string")
    throw new Error("invalid protected root metadata");
  const r = await Ns(t, G(n.nonce), G(n.ciphertext), _v(e));
  try {
    const i = JSON.parse(KE.decode(r));
    if (typeof i != "object" || i === null) throw new Error("invalid protected root metadata");
    return i;
  } finally {
    r.fill(0);
  }
}
function aa(e, t) {
  const n = Me(e);
  return JSON.stringify({ ...n, root_meta: t });
}
function Sv() {
  return new X2({
    kem: new s_(),
    kdf: new J2(),
    aead: new B2()
  });
}
function Op(e) {
  return G(typeof e == "string" ? e : e.public_key);
}
async function Av(e) {
  const t = await crypto.subtle.digest("SHA-256", ut(e));
  return J(new Uint8Array(t));
}
async function WE(e) {
  return Av(Op(e));
}
function qE(e) {
  if (!e.fingerprint)
    throw new Error("protected DEK release requires a pinned avault public key fingerprint");
  return e;
}
async function GE(e) {
  const t = qE(e), n = Op(t);
  if (ve(n, Ce, "avault public key"), await Av(n) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  return t;
}
async function ZE(e, t, n) {
  const r = Sv(), i = Op(t);
  if (ve(i, Ce, "avault public key"), typeof t != "string" && t.fingerprint && await WE(t) !== t.fingerprint.toLowerCase())
    throw new Error("avault public key fingerprint mismatch");
  const o = await r.kem.deserializePublicKey(i), a = typeof e == "string" ? qe(e) : ke(e, "plaintext");
  try {
    const s = await r.seal(
      { recipientPublicKey: o, info: qe(gv) },
      a,
      Pv(n)
    );
    return {
      scheme: ia,
      enc: ee(new Uint8Array(s.enc)),
      ct: ee(new Uint8Array(s.ct))
    };
  } finally {
    a.fill(0);
  }
}
async function Ev() {
  const e = Sv(), t = await e.kem.generateKeyPair();
  let n = t.privateKey;
  const r = new Uint8Array(await e.kem.serializePublicKey(t.publicKey));
  ve(r, Ce, "standard upgrade public key");
  const i = ee(r), o = J(new Uint8Array(await crypto.subtle.digest("SHA-256", ut(r)))), a = async (s, c) => {
    if (!n)
      throw new Error("standard upgrade keypair has been destroyed");
    if (s.scheme !== ia)
      throw new Error("unsupported blind-box scheme");
    const d = G(s.enc), l = G(s.ct), u = await e.open(
      {
        recipientKey: n,
        enc: ut(d),
        info: qe(gv)
      },
      ut(l),
      ut(Pv(c))
    );
    return new Uint8Array(u);
  };
  return {
    publicKeyB64: i,
    publicKeySha256: o,
    async openRaw(s, c, d) {
      const l = await rI(c, d, r);
      return a(s, l);
    },
    async openKeypairRaw(s, c, d, l, u) {
      const f = await oI(
        c,
        d,
        l,
        u,
        r
      );
      return a(s, f);
    },
    async openHdSeedRaw(s, c, d, l) {
      const u = await sI(
        c,
        d,
        l,
        r
      );
      return a(s, u);
    },
    destroy() {
      const s = n?.key;
      s instanceof Uint8Array && s.fill(0), n = null, r.fill(0);
    }
  };
}
function fi(e) {
  if (typeof e != "string" || !TE.test(e))
    throw new Error("vault secret name must match ^[A-Za-z_][A-Za-z0-9_]*$");
  return e;
}
function Pr(e) {
  if (typeof e != "string" || !OE.test(e))
    throw new Error("vault record name must match ^[A-Za-z_][A-Za-z0-9_]*(\\.[a-z][a-z0-9_]{0,63})?$");
  return e;
}
function kn(e, t) {
  if (typeof e != "string" || e.trim() === "")
    throw new Error(`${t} is required`);
  return e;
}
function Rp(e) {
  const t = typeof e == "string" ? an(e) : ke(e, "digest");
  return ve(t, Ce, "digest"), t;
}
function YE(e) {
  const t = typeof e == "string" ? an(e) : ke(e, "private key");
  try {
    if (ve(t, Ce, "private key"), !Pe.utils.isValidSecretKey(t))
      throw new Error("invalid secp256k1 private key");
    return t;
  } catch (n) {
    throw t.fill(0), n;
  }
}
function pi(e, t) {
  return typeof e == "string" ? an(e) : ke(e, t);
}
function ai(e) {
  const t = pi(e, "operation hash");
  return ve(t, Ce, "operation hash"), t;
}
function Ed(e, t) {
  if (typeof e == "number" && (!Number.isSafeInteger(e) || e < 0))
    throw new Error(`${t} out of bounds`);
  const n = typeof e == "bigint" ? e : BigInt(e);
  if (n < 0n || n > 0xffffffffffffffffn)
    throw new Error(`${t} out of bounds`);
  return n;
}
function Iv(e, t) {
  const n = Ed(e, t), r = new Uint8Array(8);
  return new DataView(r.buffer).setBigUint64(0, n, !1), r;
}
function XE(e) {
  return Iv(e, "approval expiry");
}
function iw(e) {
  const t = ke(e.nonce, "approval nonce");
  if (t.length < 16 || t.length > 128)
    throw new Error("approval nonce must be 16..128 bytes");
  return { approvalNonce: t, approvalExpiresAtUnix: Ed(e.expiresAtUnix, "approval expiry") };
}
function en(e, t) {
  const n = ke(t);
  if (n.length > 4294967295)
    throw new Error("blind-box AAD field is too large");
  e.push(n.length >>> 24 & 255, n.length >>> 16 & 255, n.length >>> 8 & 255, n.length & 255), e.push(...n);
}
function JE(e) {
  switch (e.purpose) {
    case "seal":
      return QE(e.name);
    case "standard-reveal":
      return {
        purpose: "standard-reveal",
        name: Pr(e.name),
        requestId: kn(e.requestId, "request id"),
        operationHash: ai(e.operationHash)
      };
    case "standard-upgrade-keypair":
      return {
        purpose: "standard-upgrade-keypair",
        name: fi(e.name),
        requestId: kn(e.requestId, "request id"),
        curve: Br(e.curve),
        operationHash: ai(e.operationHash)
      };
    case "standard-upgrade-hd-seed":
      return {
        purpose: "standard-upgrade-hd-seed",
        name: fi(e.name),
        requestId: kn(e.requestId, "request id"),
        operationHash: ai(e.operationHash)
      };
    case "agent-deliver": {
      const t = iw({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-deliver",
        name: Pr(e.name),
        grantId: kn(e.grantId, "grant id"),
        ttlSecs: Ed(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: ai(e.operationHash)
      };
    }
    case "agent-sign": {
      Ap(e.signScheme);
      const t = iw({
        nonce: e.approvalNonce,
        expiresAtUnix: e.approvalExpiresAtUnix
      });
      return {
        purpose: "agent-sign",
        name: fi(e.name),
        grantId: kn(e.grantId, "grant id"),
        signScheme: e.signScheme,
        digest: Rp(e.digest),
        ttlSecs: Ed(e.ttlSecs, "ttl seconds"),
        approvalNonce: t.approvalNonce,
        approvalExpiresAtUnix: t.approvalExpiresAtUnix,
        operationHash: ai(e.operationHash)
      };
    }
    default:
      throw new Error("unsupported blind-box context purpose");
  }
}
function QE(e) {
  return { purpose: "seal", name: Pr(e) };
}
async function eI(e) {
  const t = ai(e.operationHash), n = await tI(e.name, e.ttlSecs);
  if (J(t) !== J(n))
    throw new Error("operation hash does not match release operation fields");
}
async function ml(e) {
  const t = [];
  for (const n of e)
    en(t, typeof n == "string" ? qe(n) : ke(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new Uint8Array(t)));
}
async function tI(e, t) {
  return ml(["agent-deliver", Pr(e), Iv(t, "ttl seconds")]);
}
async function nI(e, t, n) {
  const r = typeof n == "string" ? G(n) : ke(n, "recipient public key");
  return ve(r, Ce, "recipient public key"), ml([
    "standard-reveal",
    kn(e, "request id"),
    Pr(t),
    r
  ]);
}
async function rI(e, t, n) {
  const r = Pr(t), i = kn(e, "request id");
  return {
    purpose: "standard-reveal",
    name: r,
    requestId: i,
    operationHash: await nI(
      i,
      r,
      n
    )
  };
}
async function iI(e, t, n, r, i) {
  const o = Br(n), a = pi(r, "expected public key");
  ve(a, o === "ed25519" ? 32 : 33, "expected public key");
  const s = typeof i == "string" ? G(i) : ke(i, "recipient public key");
  return ve(s, Ce, "recipient public key"), ml([
    "standard-upgrade-keypair",
    kn(e, "request id"),
    fi(t),
    o,
    a,
    s
  ]);
}
async function oI(e, t, n, r, i) {
  const o = fi(t), a = kn(e, "request id"), s = Br(n);
  return {
    purpose: "standard-upgrade-keypair",
    name: o,
    requestId: a,
    curve: s,
    operationHash: await iI(
      a,
      o,
      s,
      r,
      i
    )
  };
}
async function aI(e, t, n, r) {
  const i = pi(n.evm, "expected account0 evm public key"), o = pi(n.bitcoin, "expected account0 bitcoin public key"), a = pi(n.solana, "expected account0 solana public key");
  ve(i, 33, "expected account0 evm public key"), ve(o, 33, "expected account0 bitcoin public key"), ve(a, 32, "expected account0 solana public key");
  const s = typeof r == "string" ? G(r) : ke(r, "recipient public key");
  return ve(s, Ce, "recipient public key"), ml([
    "standard-upgrade-hd-seed",
    kn(e, "request id"),
    fi(t),
    "hd-seed",
    i,
    o,
    a,
    s
  ]);
}
async function sI(e, t, n, r) {
  const i = fi(t), o = kn(e, "request id");
  return {
    purpose: "standard-upgrade-hd-seed",
    name: i,
    requestId: o,
    operationHash: await aI(
      o,
      i,
      n,
      r
    )
  };
}
function Pv(e) {
  const t = JE(e), n = t.purpose === "agent-deliver" || t.purpose === "agent-sign" ? t : null, r = t.purpose === "standard-reveal" || t.purpose === "standard-upgrade-keypair" || t.purpose === "standard-upgrade-hd-seed" ? t : null, i = new Uint8Array(), o = [...qe(_E)];
  return en(o, qe(t.purpose)), en(o, qe(t.name)), en(o, qe(ys)), en(o, new Uint8Array([pl])), en(o, n ? qe(n.grantId) : r ? qe(r.requestId) : i), en(o, i), en(
    o,
    t.purpose === "agent-sign" ? qe(t.signScheme) : t.purpose === "standard-upgrade-keypair" ? qe(t.curve) : t.purpose === "standard-upgrade-hd-seed" ? qe("hd-seed") : i
  ), en(o, t.purpose === "agent-sign" ? Rp(t.digest) : i), en(o, n ? ke(n.approvalNonce, "approval nonce") : i), en(o, n ? XE(n.approvalExpiresAtUnix) : i), en(
    o,
    n ? ai(n.operationHash) : r ? ai(r.operationHash) : i
  ), new Uint8Array(o);
}
async function cI(e, t, n, r, i) {
  if (r.kind !== void 0 && r.kind !== "static")
    throw new Error("protected DEK release requires a static protected record");
  if (Pr(r.name) !== Pr(i.name))
    throw new Error("protected DEK release context name does not match record name");
  await eI(i);
  const o = await GE(n), a = await Tp(e, t, r);
  try {
    return await ZE(a, o, i);
  } finally {
    a.fill(0);
  }
}
function dI(e = "secp256k1") {
  if (Br(e) === "ed25519") {
    const n = Kt.utils.randomSecretKey();
    try {
      return { privateKey: n, publicKey: J(Kt.getPublicKey(n)) };
    } catch (r) {
      throw n.fill(0), r;
    }
  }
  const t = Pe.utils.randomSecretKey();
  return { privateKey: t, publicKey: J(Pe.getPublicKey(t, !0)) };
}
function ow(e) {
  return an(e.toString(16).padStart(Ce * 2, "0"));
}
function _s(e, t, n, r = {}) {
  if (Ap(n), !r || typeof r != "object" || Array.isArray(r) || Object.keys(r).some((a) => a !== "schnorrAuxRand"))
    throw new Error("unsupported signing option; script trees are not supported");
  const i = YE(e);
  let o;
  try {
    const a = Rp(t);
    if (n === hl) {
      const s = Pe.sign(a, i, { prehash: !1, lowS: !0, format: "recovered" });
      return {
        scheme: n,
        signature: J(s.slice(1)),
        recovery_id: s[0] ?? null
      };
    }
    if (n === Ad)
      return {
        scheme: n,
        signature: J(Pe.sign(a, i, { prehash: !1, lowS: !0, format: "der" })),
        recovery_id: null
      };
    if (n === _p) {
      o = r.schnorrAuxRand !== void 0 ? pi(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Ce)), ve(o, Ce, "schnorr aux randomness");
      const s = ti.sign(a, i, o);
      if (!ti.verify(s, a, ti.getPublicKey(i))) throw new Error("signing self-verification failed");
      return { scheme: n, signature: J(s), recovery_id: null };
    }
    if (n === gs) {
      const s = Pe.getPublicKey(i, !0), c = Kp(s.slice(1));
      let d = BigInt(`0x${J(i)}`);
      s[0] === 3 && (d = Da - d);
      const l = BigInt(`0x${J(ti.utils.taggedHash("TapTweak", s.slice(1)))}`);
      if (l >= Da) throw new Error("invalid taproot tweak");
      let u = (d + l) % Da;
      if (u === 0n) throw new Error("invalid taproot signing key");
      let f = ow(u);
      try {
        c.toBytes(!0)[0] === 3 && (u = Da - u, f.fill(0), f = ow(u)), o = r.schnorrAuxRand !== void 0 ? pi(r.schnorrAuxRand, "schnorr aux randomness") : crypto.getRandomValues(new Uint8Array(Ce)), ve(o, Ce, "schnorr aux randomness");
        const p = ti.sign(a, f, o);
        if (!ti.verify(p, a, c.toBytes(!0).slice(1))) throw new Error("Taproot signing self-verification failed");
        return { scheme: n, signature: J(p), recovery_id: null };
      } finally {
        f.fill(0);
      }
    }
    throw new Error("unsupported signing scheme");
  } finally {
    o?.fill(0), i.fill(0);
  }
}
async function lI(e, t, n, r, i, o = {}) {
  if (n.kind !== "keypair" || !n.publicKey)
    throw new Error("protected signing requires a keypair protected record");
  if (Ap(i), Br(n.curve) !== "secp256k1") throw new Error("digest signing requires a secp256k1 protected record");
  const a = await cn(e, t, n);
  try {
    if (J(Pe.getPublicKey(a, !0)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return _s(a, r, i, o);
  } finally {
    a.fill(0);
  }
}
function Id(e, t) {
  const n = sp(t), r = pi(e, "Ed25519 seed");
  try {
    ve(r, Ce, "Ed25519 seed");
    const i = Kt.sign(n, r);
    if (!Kt.verify(i, n, Kt.getPublicKey(r), { zip215: !1 }))
      throw new Error("Ed25519 signing self-verification failed");
    return { scheme: ws, signature: J(i), recovery_id: null };
  } finally {
    r.fill(0);
  }
}
function Bp(e) {
  if (!/^[0-9a-fA-F]{64}$/.test(e)) throw new Error("expected a 32-byte Ed25519 public key");
  const t = an(e);
  if (!Kt.utils.isValidPublicKey(t, !1)) throw new Error("invalid Ed25519 public key");
  return t;
}
async function uI(e, t, n, r) {
  if (n.kind !== "keypair" || n.curve !== "ed25519" || !n.publicKey)
    throw new Error("exact-message signing requires an Ed25519 keypair protected record");
  const i = sp(r);
  if (i.length === 0) throw new Error("protected Ed25519 message must not be empty");
  Bp(n.publicKey);
  const o = await cn(e, t, n);
  try {
    if (ve(o, Ce, "Ed25519 seed"), J(Kt.getPublicKey(o)) !== n.publicKey.toLowerCase())
      throw new Error("protected signing key does not match record public key");
    return Id(o, i);
  } finally {
    o.fill(0);
  }
}
function Pd(e) {
  return Rv(Bp(e));
}
function Cv(e) {
  const t = e.rootMetadata?.daemon?.verificationKeys?.find(
    (n) => n.alg === "ed25519" && n.keyId === e.keyId
  );
  if (!t)
    throw new Error("daemon verification key is not pinned");
  return Kt.verify(nw(e.signature), qe(e.message), nw(t.publicKey));
}
function Tv(e) {
  const t = an(e.trim());
  if (t.length === 33 && (t[0] === 2 || t[0] === 3) && Pe.utils.isValidPublicKey(t))
    return t;
  if (t.length === 65 && t[0] === 4 && Pe.utils.isValidPublicKey(t))
    return Pe.Point.fromBytes(t).toBytes(!0);
  throw new Error("expected a valid secp256k1 public key");
}
const fI = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", pI = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", hI = 1, yI = 734539939, Da = BigInt("0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141");
function wI(e) {
  return ap(ue(e));
}
function Ov(e) {
  const t = ue(ue(e)).slice(0, 4), n = new Uint8Array(e.length + t.length);
  return n.set(e), n.set(t, e.length), Rv(n);
}
function Rv(e) {
  let t = BigInt(`0x${J(e)}`), n = "";
  for (; t > 0n; ) {
    const i = Number(t % 58n);
    t /= 58n, n = fI[i] + n;
  }
  let r = 0;
  for (const i of e) {
    if (i !== 0) break;
    r += 1;
  }
  return "1".repeat(r) + n;
}
function gI(e) {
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
function mI(e) {
  return [...e].map((t) => t.charCodeAt(0) >>> 5).concat([0], [...e].map((t) => t.charCodeAt(0) & 31));
}
function bI(e, t, n) {
  const r = mI(e).concat(t), i = gI(r.concat([0, 0, 0, 0, 0, 0])) ^ n;
  return [0, 1, 2, 3, 4, 5].map((o) => i >>> 5 * (5 - o) & 31);
}
function vI(e, t, n) {
  let r = 0, i = 0;
  const o = [], a = (1 << n) - 1;
  for (const s of e)
    for (r = r << t | s, i += t; i >= n; )
      i -= n, o.push(r >>> i & a);
  return i && o.push(r << n - i & a), o;
}
function ef(e, t, n) {
  const r = t === 0 ? hI : yI, i = [t].concat(vI(n, 8, 5));
  return `${e}1${i.concat(bI(e, i, r)).map((o) => pI[o]).join("")}`;
}
function Bv(e) {
  const t = e.toLowerCase(), n = J(hd(qe(t)));
  return [...t].map((r, i) => /[a-f]/.test(r) && Number.parseInt(n[i], 16) >= 8 ? r.toUpperCase() : r).join("");
}
function Kp(e) {
  const t = BigInt(`0x${J(ti.utils.taggedHash("TapTweak", e))}`);
  if (t >= Da) throw new Error("invalid taproot tweak");
  const n = Pe.Point.fromBytes(new Uint8Array([2, ...e])), r = t === 0n ? n : n.add(Pe.Point.BASE.multiply(t));
  if (r.equals(Pe.Point.ZERO)) throw new Error("invalid taproot output key");
  return r;
}
function Kv(e) {
  return Kp(Tv(e).slice(1)).toBytes(!0).slice(1);
}
function hi(e) {
  const t = Tv(e), n = Pe.Point.fromBytes(t), r = n.toBytes(!1).slice(1), i = hd(r), o = wI(t), a = new Uint8Array(21);
  a[0] = 0, a.set(o, 1);
  const s = n.toBytes(!1).slice(1, 33), c = Kp(s);
  return {
    eth: `0x${Bv(J(i.slice(-20)))}`,
    btc_legacy: Ov(a),
    btc_segwit: ef("bc", 0, o),
    btc_taproot: ef("bc", 1, c.toBytes(!1).slice(1, 33))
  };
}
const $p = {
  windowSeconds: 600,
  strictApprovals: !1,
  parentValueSealAllowed: !0
};
let tf = { ...$p };
function kI(e) {
  return e === 300 || e === 600 || e === 1800 ? e : $p.windowSeconds;
}
function xI(e, t) {
  if (e === 300 || e === 600 || e === 1800) return e;
  throw new h("invalid_payload", `${t}.windowSeconds must be 300, 600, or 1800`);
}
function Up(e, t = "policy") {
  if (typeof e != "object" || e === null) throw new h("invalid_payload", `${t} must be an object`);
  const n = e;
  if (typeof n.strictApprovals != "boolean") throw new h("invalid_payload", `${t}.strictApprovals must be a boolean`);
  if (typeof n.parentValueSealAllowed != "boolean")
    throw new h("invalid_payload", `${t}.parentValueSealAllowed must be a boolean`);
  return {
    windowSeconds: xI(n.windowSeconds, t),
    strictApprovals: n.strictApprovals,
    parentValueSealAllowed: n.parentValueSealAllowed
  };
}
function _I(e) {
  if (typeof e != "object" || e === null) return { ...$p };
  const t = e;
  return {
    windowSeconds: kI(t.windowSeconds),
    strictApprovals: t.strictApprovals === !0,
    parentValueSealAllowed: t.parentValueSealAllowed !== !1
  };
}
function Lp(e) {
  return tf = _I(e), tf;
}
function vt() {
  return { ...tf };
}
const SI = "avibe-vault-lock:v1:", te = {
  vmk: null,
  wrapMeta: null,
  freshSetup: !1,
  scopeId: null
};
let Sr = null, sa = null, Xi = null, Ss = null, nf = null, Cr = 0;
const Cd = /* @__PURE__ */ new Set(), Ja = /* @__PURE__ */ new Set();
let Uo = 0, $v = null;
const rf = /* @__PURE__ */ new Set();
function bl(e) {
  return rf.add(e), () => {
    rf.delete(e);
  };
}
function Uv(e) {
  for (const t of rf)
    try {
      t(e);
    } catch {
    }
}
function AI(e) {
  $v = e;
}
function aw() {
  return te.vmk ? "unlocked" : te.wrapMeta ? "locked" : "needs-setup";
}
function Lv(e) {
  $v?.({
    state: aw(),
    ...Sr !== null && aw() === "unlocked" ? { expiresAt: Sr } : {},
    reason: e
  });
}
function zp() {
  Xi !== null && (clearTimeout(Xi), Xi = null);
}
function ca() {
  Ss?.close(), Ss = null, nf = null;
}
function EI(e) {
  const t = { scopeId: e };
  Ja.add(t), vl(e);
  let n = !1;
  return () => {
    n || (n = !0, Ja.delete(t), !te.vmk && Ht.size === 0 && Ja.size === 0 && ca());
  };
}
function zv(e) {
  const t = new TextEncoder().encode(e);
  let n = "";
  for (const r of t)
    n += String.fromCharCode(r);
  return btoa(n).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function II(e) {
  let t = 2166136261;
  for (let n = 0; n < e.length; n += 1)
    t ^= e.charCodeAt(n), t = Math.imul(t, 16777619) >>> 0;
  return t.toString(16).padStart(8, "0");
}
function Hp(e) {
  const t = Me(e);
  return typeof t.vault_user_handle == "string" && t.vault_user_handle.length > 0 ? zv(t.vault_user_handle) : `wrap-${II(e)}`;
}
function PI(e) {
  return zv(e);
}
function vl(e) {
  if (typeof window > "u" || typeof BroadcastChannel > "u" || !e) {
    ca();
    return;
  }
  const t = `${SI}${e}`;
  nf !== t && (ca(), nf = t, Ss = new BroadcastChannel(t), Ss.onmessage = (n) => {
    const r = n.data;
    r?.type === "lock" && r.scopeId === e && jt({ broadcast: !1, reason: "manual-lock" });
  });
}
function CI() {
  te.scopeId && (vl(te.scopeId), Ss?.postMessage({ type: "lock", scopeId: te.scopeId }));
}
function Fn() {
  return new Error("vault-operation-aborted");
}
function Hv(e = {}) {
  Cr += 1;
  for (const t of Cd)
    t.abort(Fn());
  Cd.clear();
  for (const [t, n] of Ht)
    e.preserveAutoLockOperations && n.surviveAutoLock || (t.abort(Fn()), Ht.delete(t));
}
function Rt(e) {
  const t = { ...Me(e) };
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return t;
}
function Wn(e, t) {
  const n = [[e, t]];
  for (; n.length; ) {
    const [r, i] = n.pop();
    if (r === i) continue;
    if (r === null || i === null || typeof r != "object" || typeof i != "object" || Array.isArray(r) !== Array.isArray(i)) return !1;
    const o = Object.keys(r);
    if (o.length !== Object.keys(i).length) return !1;
    for (const a of o) {
      if (!Object.hasOwn(i, a)) return !1;
      n.push([r[a], i[a]]);
    }
  }
  return !0;
}
function ki(e, t) {
  return Wn(Rt(e), Rt(t));
}
function Vo(e) {
  return As(), !te.vmk || !te.wrapMeta ? !1 : ki(te.wrapMeta, e);
}
const Ht = /* @__PURE__ */ new Map();
function Nv(e) {
  if (Ht.size === 0) return;
  const t = Rt(e);
  for (const [n, r] of Ht)
    Wn(r.root, t) || n.abort(Fn());
}
function _a(e, t = {}) {
  As();
  const n = Rt(e);
  if (te.wrapMeta && !Wn(Rt(te.wrapMeta), n) || (pn(e), !te.wrapMeta || !Wn(Rt(te.wrapMeta), n))) throw Fn();
  for (const d of Ht.keys()) d.abort(Fn());
  Ht.clear();
  const r = ++Uo, i = Cr, o = t.surviveAutoLock === !0, a = o ? sw() : of(), s = sw(), c = new AbortController();
  return Ht.set(c, { root: n, surviveAutoLock: o }), vl(te.scopeId), {
    freshSetup: a,
    signal: c.signal,
    assertCurrent: () => {
      if (As(), c.signal.aborted || r !== Uo || !o && i !== Cr || !o && a !== of() || !te.wrapMeta || !Wn(Rt(te.wrapMeta), n)) throw Fn();
    },
    lockIfCurrent: (d = {}) => c.signal.aborted || r !== Uo ? !1 : Mv(i, n, d),
    release: (d = {}) => {
      const l = !d.completed && !c.signal.aborted && r === Uo && s && !te.vmk && te.freshSetup && te.wrapMeta !== null && Wn(Rt(te.wrapMeta), n);
      Ht.delete(c), c.abort(Fn()), l && Dv(), !te.vmk && Ht.size === 0 && Ja.size === 0 && ca();
    }
  };
}
function Mv(e, t, n = {}) {
  return e !== Cr || !te.vmk || !te.wrapMeta || !Wn(Rt(te.wrapMeta), t) ? !1 : (jt(n), !0);
}
function Dv() {
  te.wrapMeta = null, te.freshSetup = !1, te.scopeId = null;
}
function TI(e = {}) {
  te.vmk?.fill(0), te.vmk = null, Sr = null, sa = null, zp(), !e.preserveLockChannel && Ja.size === 0 && ca(), te.freshSetup && !e.preserveFreshSetupRoot && Dv();
}
function OI() {
  return Sr !== null && Date.now() >= Sr;
}
function As() {
  return te.vmk && OI() ? (jt({ broadcast: !1, reason: "auto-lock" }), !1) : te.vmk !== null;
}
function Fv(e) {
  const t = setTimeout(() => {
    Xi !== t || sa !== e || e.epoch !== Cr || !te.vmk || (Xi = null, jt({ broadcast: !1, reason: "auto-lock" }));
  }, Math.max(0, e.expiresAt - Date.now()));
  Xi = t;
}
function jv(e, t = vt()) {
  if (!te.vmk)
    throw new Error("vault VMK is not loaded");
  const n = t.windowSeconds * 1e3;
  return Sr = Date.now() + n, sa = { epoch: Cr, expiresAt: Sr, pendingCommits: 0 }, zp(), Fv(sa), Lv(e), Sr;
}
function RI() {
  const e = sa;
  if (!te.vmk || !e) return () => {
  };
  e.pendingCommits += 1, zp();
  let t = !1;
  return () => {
    if (!t && (t = !0, e.pendingCommits -= 1, !(sa !== e || e.epoch !== Cr || !te.vmk || e.pendingCommits !== 0 || Xi !== null))) {
      if (e.expiresAt <= Date.now()) {
        jt({ broadcast: !1, reason: "auto-lock" });
        return;
      }
      Fv(e);
    }
  };
}
function BI(e) {
  if (e instanceof h && e.retryable) return !0;
  const t = e instanceof Error ? e.message : String(e);
  return t === "operation-cancelled" || t === "operation-superseded" || t === "passkey-cancelled" || t === "vault-operation-aborted";
}
function KI(e) {
  if (e.signal.aborted || e.epoch !== Cr || !te.vmk)
    throw Fn();
}
async function yo(e, t = {}) {
  if (!As() || !te.vmk || !te.wrapMeta)
    throw new Error("vault-locked");
  const n = te.wrapMeta, r = t.expectedWrapMeta === void 0 ? void 0 : Rt(t.expectedWrapMeta);
  if (r !== void 0 && !Wn(Rt(n), r)) throw Fn();
  const i = new Uint8Array(te.vmk), o = Cr, a = Uo, s = new AbortController();
  Cd.add(s), r !== void 0 && Ht.set(s, { root: r, surviveAutoLock: !1 });
  const c = {
    epoch: o,
    signal: s.signal,
    assertCurrent: () => KI(c)
  };
  let d = null;
  try {
    c.assertCurrent();
    const l = await e(i, n, c);
    return c.assertCurrent(), t.renewOnSuccess !== !1 && jv("renew"), c.assertCurrent(), t.beforeSuccess && (d = RI(), await t.beforeSuccess(), c.assertCurrent(), d(), d = null), l;
  } catch (l) {
    throw BI(l) || (r !== void 0 ? !s.signal.aborted && a === Uo && Mv(o, r, { broadcast: !0, reason: "manual-lock" }) : jt({ broadcast: !0, reason: "manual-lock" })), l;
  } finally {
    d?.(), Cd.delete(s), Ht.delete(s), i.fill(0);
  }
}
function of() {
  return te.vmk !== null && te.freshSetup;
}
function sw() {
  return te.freshSetup && te.wrapMeta !== null;
}
function Vv(e) {
  Hv(), Uv({ kind: "commit", wrapMeta: e.wrapMeta }), te.vmk?.fill(0), te.vmk = e.vmk, te.wrapMeta = e.wrapMeta, te.freshSetup = e.freshSetup, te.scopeId = e.scopeId, vl(e.scopeId);
  const t = { state: "unlocked", expiresAt: jv("unlock", e.policy) };
  if (e.onCommitted) {
    const n = _a(e.wrapMeta);
    try {
      e.onCommitted(n);
    } catch (r) {
      throw n.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), n.release(), r;
    }
  }
  return t;
}
function Wv(e, t) {
  e.broadcast && CI();
  const n = e.reason === "auto-lock", r = n && te.freshSetup && [...Ht.values()].some((i) => i.surviveAutoLock);
  return Hv({ preserveAutoLockOperations: n }), Uv(t), TI({
    preserveFreshSetupRoot: r,
    preserveLockChannel: n && Ht.size > 0
  }), Lv(e.reason ?? "manual-lock"), { state: "locked" };
}
function jt(e = {}) {
  return Wv(e, { kind: e.reason === "unload" ? "unload" : "lock" });
}
function pn(e) {
  As();
  const t = e ? Pp(e) : void 0;
  if (t && Nv(t), te.vmk)
    return {
      state: "unlocked",
      expiresAt: Sr ?? void 0,
      ...te.freshSetup ? { freshSetup: !0 } : {}
    };
  if (t) {
    const n = te.wrapMeta !== null && Wn(Rt(te.wrapMeta), Rt(t));
    te.freshSetup && !n && (te.freshSetup = !1), te.wrapMeta = t, te.scopeId = Hp(t);
  }
  return te.wrapMeta ? { state: "locked" } : { state: "needs-setup" };
}
function Np(e) {
  const t = Pp(e), n = Hp(t), r = te.wrapMeta !== null && Wn(Rt(te.wrapMeta), Rt(t));
  return Nv(t), te.freshSetup && !r && (te.freshSetup = !1), te.vmk && !r && Wv({ broadcast: !1, reason: "manual-lock" }, { kind: "root-switch", wrapMeta: t }), te.wrapMeta = t, te.scopeId = n, { wrapMeta: t, scopeId: n };
}
function $I() {
  jt({ broadcast: !1, reason: "unload" }), ca();
}
const _c = "Avibe Vault", cw = "avibe-vault";
function ao(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function dn(e) {
  const t = new ArrayBuffer(e.byteLength);
  return new Uint8Array(t).set(e), t;
}
function qv() {
  return dn(crypto.getRandomValues(new Uint8Array(32)));
}
function Gv(e) {
  try {
    return G(e);
  } catch {
    return null;
  }
}
function kl(e, t) {
  if (e instanceof ArrayBuffer || ArrayBuffer.isView(e))
    return dn(xa(e));
  if (typeof e == "string") {
    const n = Gv(e);
    return dn(n ?? new TextEncoder().encode(e));
  }
  if (Array.isArray(e))
    return dn(Uint8Array.from(e));
  throw new Error("webauthn bytes are missing");
}
function iu(e) {
  if (typeof e != "object" || e === null || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null)
    throw new Error("invalid webauthn creation options object");
  return e;
}
function UI(e) {
  if (typeof e != "string" || e.length === 0 || e.length > 88 || !/^[A-Za-z0-9+/_-]+={0,2}$/.test(e) || /[+/]/.test(e) && /[-_]/.test(e))
    throw new Error("invalid webauthn user.id encoding");
  const t = e.replace(/-/g, "+").replace(/_/g, "/"), n = Gv(t);
  if (!n || n.byteLength === 0 || n.byteLength > 64)
    throw new Error("webauthn user.id must be 1-64 bytes");
  const r = ee(n);
  if (t !== r && t !== r.replace(/=+$/, ""))
    throw new Error("invalid webauthn user.id encoding");
  return dn(n);
}
function LI(e) {
  const t = kl(e);
  if (t.byteLength === 0 || t.byteLength > 64)
    throw new Error("vault user handle must be 1-64 bytes");
  return t;
}
function Td(e) {
  if (Array.isArray(e))
    return e.map((t) => {
      const n = ao(t);
      if (!n || n.type !== "public-key")
        throw new Error("invalid WebAuthn credential descriptor");
      return {
        type: "public-key",
        id: kl(n.id),
        ...Array.isArray(n.transports) ? { transports: n.transports } : {}
      };
    });
}
function dw(e) {
  return !Array.isArray(e) || e.length === 0 ? [
    { type: "public-key", alg: -7 },
    { type: "public-key", alg: -257 }
  ] : e.map((t) => {
    const n = ao(t);
    if (!n || n.type !== "public-key" || typeof n.alg != "number")
      throw new Error("invalid WebAuthn pubKeyCredParams");
    return { type: "public-key", alg: n.alg };
  });
}
function lw(e) {
  return {
    ...ao(e) ?? {},
    residentKey: "required",
    userVerification: "required"
  };
}
function uw(e) {
  if (e === "none" || e === "indirect" || e === "direct" || e === "enterprise") return e;
}
function fw(e, t) {
  const n = ao(e) ?? {}, r = ao(n.prf) ?? {};
  return {
    ...n,
    prf: t ? { ...r, eval: { first: dn(t) } } : r
  };
}
function Je() {
  return window.location.hostname;
}
function Mp(e) {
  const t = e.authzCreationOptions === void 0 ? void 0 : iu(e.authzCreationOptions), n = t && Object.prototype.hasOwnProperty.call(t, "webauthn") ? iu(t.webauthn) : t, r = typeof t?.challenge_id == "string" ? t.challenge_id : void 0, i = ao(n?.rp), o = typeof i?.id == "string" ? i.id : void 0;
  if (o && o !== e.rpId)
    throw new Error("webauthn rp_id does not match sandbox host");
  if (!n)
    return {
      options: {
        rp: { name: _c, id: e.rpId },
        user: {
          id: LI(e.vaultUserHandle),
          name: e.vaultUserHandle || cw,
          displayName: e.displayName || _c
        },
        challenge: qv(),
        pubKeyCredParams: dw(void 0),
        authenticatorSelection: lw(void 0),
        extensions: fw(void 0, e.prfSalt)
      }
    };
  const a = iu(n.user);
  return {
    options: {
      rp: {
        name: typeof i?.name == "string" ? i.name : _c,
        id: e.rpId
      },
      user: {
        id: UI(a.id),
        name: typeof a.name == "string" ? a.name : e.vaultUserHandle || cw,
        displayName: typeof a.displayName == "string" ? a.displayName : e.displayName || _c
      },
      challenge: kl(n.challenge),
      pubKeyCredParams: dw(n.pubKeyCredParams),
      authenticatorSelection: lw(n.authenticatorSelection),
      extensions: fw(n.extensions, e.prfSalt),
      ...Td(n.excludeCredentials) ? { excludeCredentials: Td(n.excludeCredentials) } : {},
      ...typeof n.timeout == "number" ? { timeout: n.timeout } : {},
      ...uw(n.attestation) ? { attestation: uw(n.attestation) } : {}
    },
    ...r ? { challengeId: r } : {}
  };
}
function Dp(e, t) {
  try {
    const n = G(e), r = G(t);
    return n.byteLength > 0 && oe(n, r);
  } catch {
    return !1;
  }
}
function zI(e) {
  if (!e || !(e.prfSalt instanceof Uint8Array) || e.prfSalt.byteLength !== 32) return !1;
  if (e.credentialId !== void 0) {
    if (typeof e.credentialId != "string" || e.credentialId.length === 0) return !1;
    try {
      if (G(e.credentialId).byteLength === 0) return !1;
    } catch {
      return !1;
    }
  }
  return !0;
}
function Zv(e, t) {
  const n = e.filter(zI);
  if (n.length === 0) throw new Error("passkey-not-configured");
  if (t !== void 0) {
    const a = n.find(
      (s) => s.credentialId !== void 0 && Dp(s.credentialId, t)
    );
    if (!a)
      throw new Error("passkey-preferred-credential-not-found");
    return {
      prfSalt: a.prfSalt,
      allowCredentials: [
        {
          type: "public-key",
          id: dn(G(a.credentialId))
        }
      ]
    };
  }
  const r = n[0].prfSalt, i = [], o = [];
  for (const a of n) {
    if (!oe(a.prfSalt, r) || !a.credentialId) continue;
    const s = G(a.credentialId);
    i.some((c) => oe(c, s)) || (i.push(s), o.push({
      type: "public-key",
      id: dn(s)
    }));
  }
  return {
    prfSalt: r,
    ...o.length > 0 ? { allowCredentials: o } : {}
  };
}
function HI(e, t, n) {
  const r = {
    challenge: dn(n),
    rpId: t,
    userVerification: "required"
  }, i = e.filter((o) => o.credentialId).map((o) => ({ type: "public-key", id: dn(G(o.credentialId)) }));
  return i.length > 0 && (r.allowCredentials = i), r;
}
function NI(e, t = Je()) {
  const n = ao(e);
  if (!n) throw new Error("webauthn assertion options are missing");
  const r = typeof n.rpId == "string" ? n.rpId : typeof n.rp_id == "string" ? n.rp_id : void 0;
  if (r && r !== t)
    throw new Error("webauthn rpId does not match sandbox host");
  return {
    challenge: kl(n.challenge),
    rpId: t,
    userVerification: "required",
    ...Td(n.allowCredentials) ? { allowCredentials: Td(n.allowCredentials) } : {},
    ...typeof n.timeout == "number" ? { timeout: n.timeout } : {}
  };
}
function Fp(e, t) {
  return {
    publicKey: e,
    ...t ? { signal: t } : {}
  };
}
function Yv(e) {
  return {
    id: e.id,
    rawId: ee(e.rawId),
    type: e.type
  };
}
function Xv(e) {
  const t = e.response, n = typeof t.getTransports == "function" ? t.getTransports() : [];
  return {
    ...Yv(e),
    response: {
      clientDataJSON: ee(t.clientDataJSON),
      attestationObject: ee(t.attestationObject),
      transports: n
    }
  };
}
function Sa(e) {
  const t = e.response;
  return {
    ...Yv(e),
    response: {
      clientDataJSON: ee(t.clientDataJSON),
      authenticatorData: ee(t.authenticatorData),
      signature: ee(t.signature),
      userHandle: t.userHandle ? ee(t.userHandle) : null
    }
  };
}
function Jv(e) {
  const n = (typeof e?.getClientExtensionResults == "function" ? e.getClientExtensionResults() : void 0)?.prf?.results?.first;
  if (!n) return null;
  const r = xa(n, "passkey PRF output");
  return r.byteLength === 0 ? null : r;
}
function Qv(e) {
  const t = Jv(e);
  if (!t) throw new Error("passkey-prf-unavailable");
  return t;
}
const MI = /^[0-9a-f]{64}$/;
function qc(e, t, n, r) {
  if (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e))
    throw new h("invalid_payload", `${r} must be canonical base64`);
  const i = G(e);
  if (i.byteLength < t || i.byteLength > n || ee(i) !== e)
    throw new h("invalid_payload", `${r} length or padding is invalid`);
  return i;
}
function af(e, t) {
  if (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null)
    throw new h("invalid_payload", `${t} must be a plain object`);
  return e;
}
function Od(e, t) {
  const n = af(e, "prfProbe"), r = Object.keys(n), i = ["probeSalt", "expectedByCredential"], o = ["probeSalt", "expectedByCredential", "vmkPrfSalt"];
  if (i.some((f) => !Object.hasOwn(n, f)) || r.some((f) => !o.includes(f)))
    throw new h("invalid_payload", "prfProbe has missing or unexpected fields");
  const a = qc(n.probeSalt, 32, 32, "prfProbe.probeSalt");
  let s;
  n.vmkPrfSalt !== void 0 && (s = qc(n.vmkPrfSalt, 32, 32, "prfProbe.vmkPrfSalt"));
  let c;
  try {
    c = vv(a, s);
  } catch {
    throw new h("invalid_payload", "prfProbe salt collides with VMK PRF salt");
  } finally {
    a.fill(0), s?.fill(0), c?.fill(0);
  }
  const d = af(n.expectedByCredential, "prfProbe.expectedByCredential"), l = Object.entries(d);
  if (l.length > 32)
    throw new h("invalid_payload", "prfProbe.expectedByCredential exceeds bound");
  const u = {};
  for (const [f, p] of l) {
    if (qc(f, 1, 1023, "prfProbe credentialId"), !t.some((w) => Dp(w, f)))
      throw new h("invalid_payload", "prfProbe credentialId is not in authorized factors");
    if (typeof p != "string" || !MI.test(p))
      throw new h("invalid_payload", "prfProbe fingerprint must be 64 lowercase hex characters");
    u[f] = p;
  }
  return {
    probeSalt: n.probeSalt,
    expectedByCredential: u,
    ...n.vmkPrfSalt !== void 0 ? { vmkPrfSalt: n.vmkPrfSalt } : {}
  };
}
function e0(e) {
  return vv(
    G(e.probeSalt),
    e.vmkPrfSalt ? G(e.vmkPrfSalt) : void 0
  );
}
function t0(e, t, n, r) {
  const i = r0(e) ?? xi(t).authFlags;
  if (i?.uv === !1)
    throw new h("passkey_uv_missing", void 0, !1, {
      auth_flags: i,
      factor_match: "matched"
    });
  const o = Object.entries(n.expectedByCredential).find(
    ([c]) => Dp(c, t.rawId)
  );
  if (!o)
    return { status: "skipped", credentialId: t.rawId };
  const a = Jv(e);
  return a ? { status: ME(o[1], t.rawId, r, a) ? "matched" : "drifted", credentialId: t.rawId } : { status: "unavailable", credentialId: t.rawId };
}
function DI(e) {
  const t = af(e, "prfProbeResult");
  if (Object.keys(t).length !== 2 || !Object.hasOwn(t, "status") || !Object.hasOwn(t, "credentialId"))
    throw new h("authorization_result_invalid", "prfProbe result shape is invalid");
  const { status: n, credentialId: r } = t;
  if (n !== "matched" && n !== "drifted" && n !== "unavailable" && n !== "skipped")
    throw new h("authorization_result_invalid", "prfProbe status is invalid");
  return qc(r, 1, 1023, "prfProbeResult.credentialId"), { status: n, credentialId: r };
}
function n0(e) {
  if (e.byteLength < 33) return;
  const t = e[32];
  return { up: (t & 1) !== 0, uv: (t & 4) !== 0, be: (t & 8) !== 0, bs: (t & 16) !== 0 };
}
function r0(e) {
  try {
    const t = e.response.authenticatorData;
    return !(t instanceof ArrayBuffer) && !ArrayBuffer.isView(t) ? void 0 : n0(xa(t));
  } catch {
    return;
  }
}
function xi(e) {
  const t = e.rawId;
  try {
    const n = e.response.authenticatorData, r = typeof n == "string" ? n0(G(n)) : void 0;
    return { credentialId: t, ...r ? { authFlags: r, uv: r.uv } : {} };
  } catch {
    return { credentialId: t };
  }
}
async function da(e, t, n, r) {
  const i = Zv(e, r), o = {
    challenge: qv(),
    rpId: t,
    userVerification: "required",
    extensions: yl(i.prfSalt),
    ...i.allowCredentials ? { allowCredentials: i.allowCredentials } : {}
  }, a = await navigator.credentials.get(
    Fp(o, n)
  );
  if (!a) throw new Error("passkey-cancelled");
  const s = Qv(a);
  try {
    const c = ee(a.rawId), d = r0(a);
    return {
      prfOutput: s,
      prfSalt: i.prfSalt,
      credentialId: c,
      ...d ? { authFlags: d, uv: d.uv } : {}
    };
  } catch (c) {
    throw s.fill(0), c;
  }
}
async function Qa(e, t, n, r, i, o) {
  const a = Zv(e, o), s = {
    challenge: dn(n),
    rpId: t,
    userVerification: "required",
    extensions: yl(a.prfSalt),
    ...a.allowCredentials ? { allowCredentials: a.allowCredentials } : {}
  };
  i !== void 0 && (s.timeout = i);
  const c = await navigator.credentials.get(
    Fp(s, r)
  );
  if (!c) throw new Error("passkey-cancelled");
  const d = Sa(c);
  return {
    prfOutput: Qv(c),
    prfSalt: a.prfSalt,
    ...xi(d),
    assertion: d
  };
}
async function FI(e, t, n, r) {
  const i = Fp(HI(e, t, n), r);
  let o;
  try {
    o = await navigator.credentials.get(i);
  } catch (a) {
    throw new Error(kr(a) ? "passkey-cancelled" : "passkey-verification-failed");
  }
  if (!o) throw new Error("passkey-cancelled");
}
async function jI(e) {
  const t = await navigator.credentials.get({
    publicKey: NI(e)
  });
  if (!t) throw new Error("passkey-cancelled");
  return Sa(t);
}
const VI = /ancestor|not the same as its|cross-?origin|different origin/i;
function jp(e) {
  return typeof e?.name == "string" ? e.name : "";
}
function WI(e) {
  return e instanceof Error || typeof e?.message == "string" ? e.message : typeof e == "string" ? e : "";
}
function i0(e) {
  const t = jp(e);
  return t === "SecurityError" || t === "NotSupportedError" || VI.test(WI(e));
}
function kr(e) {
  return jp(e) === "NotAllowedError" && !i0(e);
}
function o0(e) {
  return jp(e) === "InvalidStateError";
}
function Vp(e) {
  const { options: t, challengeId: n } = Mp(e);
  return navigator.credentials.create({
    publicKey: t
  }).then((i) => {
    if (!i) throw new Error("passkey-cancelled");
    const o = ee(i.rawId), a = Xv(i), s = e.authzCreationOptions !== void 0;
    return {
      credentialId: o,
      ...s ? { authzRegistration: n ? { challenge_id: n, credential: a } : a } : {}
    };
  });
}
class Gc extends h {
  createdCredentialId;
  constructor(t) {
    super("passkey_prf_unavailable", "passkey-prf-unavailable"), this.name = "PasskeyPrfUnavailableError", t && (this.createdCredentialId = t);
  }
}
class a0 extends h {
  fromInvalidState = !0;
  constructor() {
    super("passkey_same_store_blocked", "a passkey for this vault already exists in this authenticator"), this.name = "PasskeyInvalidStateError";
  }
}
function qI(e) {
  if (typeof e != "object" || e === null) return;
  const t = e.createdCredentialId;
  return typeof t == "string" && t.length > 0 ? t : void 0;
}
function GI(e) {
  return e instanceof a0 || typeof e == "object" && e !== null && e.fromInvalidState === !0 || o0(e);
}
function ZI(e, t) {
  if (!t || t.length === 0) return;
  const n = [...e.excludeCredentials ?? []], r = n.map((i) => xa(i.id, "excludeCredentials.id"));
  for (const i of t)
    !(i instanceof Uint8Array) || i.byteLength === 0 || r.some((o) => oe(o, i)) || (r.push(new Uint8Array(i)), n.push({ type: "public-key", id: dn(i) }));
  n.length > 0 && (e.excludeCredentials = n);
}
async function pw(e) {
  const { options: t, challengeId: n } = Mp({
    rpId: e.rpId,
    vaultUserHandle: e.vaultUserHandle,
    displayName: e.displayName,
    authzCreationOptions: e.authzCreationOptions,
    prfSalt: e.prfSalt
  });
  ZI(t, e.extraExcludeCredentialIds);
  let r;
  try {
    r = await navigator.credentials.create({
      publicKey: t,
      ...e.abortSignal ? { signal: e.abortSignal } : {}
    });
  } catch (d) {
    throw o0(d) ? new a0() : d;
  }
  if (!r) throw new Error("passkey-cancelled");
  const i = ee(r.rawId);
  e.onCredentialCreated?.(i);
  const o = Xv(r), a = n ? { challenge_id: n, credential: o } : o, s = typeof r.getClientExtensionResults == "function" ? r.getClientExtensionResults() : void 0, c = s?.prf?.results?.first;
  if (c) {
    const d = xa(c, "passkey PRF output");
    if (d.byteLength === 0) throw new Gc(i);
    return { credentialId: i, authzRegistration: a, prfOutput: d, prfSalt: e.prfSalt };
  }
  if (s?.prf?.enabled === !1)
    throw new Gc(i);
  try {
    const d = await da([{ credentialId: i, prfSalt: e.prfSalt }], e.rpId, e.abortSignal);
    return { credentialId: i, authzRegistration: a, prfOutput: d.prfOutput, prfSalt: d.prfSalt };
  } catch (d) {
    throw d instanceof Error && d.message === "passkey-prf-unavailable" ? new Gc(i) : (d instanceof Error && (d.createdCredentialId = i), d);
  }
}
const sf = {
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
    "passkeyTwoKeys.step": "Step {{step}} of 3",
    "passkeyTwoKeys.back": "Back",
    "passkeyTwoKeys.close": "Close",
    "passkeyTwoKeys.addTitle": "Add a second passkey",
    "passkeyTwoKeys.addStep1Body": "Confirm with your existing passkey first, then create a second one in a separate place. Your existing entries stay untouched.",
    "passkeyTwoKeys.addStep1Separate": "Save it in a separate place such as {{suggested}}; two passkeys in {{taken}} do not count as a backup.",
    "passkeyTwoKeys.addStep1SeparateUnknown": "Save it in a place separate from your existing passkey; two passkeys in the same place do not count as a backup.",
    "passkeyTwoKeys.addStep1Confirm": "Confirm with existing passkey",
    "passkeyTwoKeys.otherPlacesSummary": "No 1Password? Where else can I save it?",
    "passkeyTwoKeys.otherPlacesHardwareLead": "Hardware security key",
    "passkeyTwoKeys.otherPlacesHardwareNote": " (currently supported in Chrome only)",
    "passkeyTwoKeys.otherPlacesOtherLead": "Other password managers work too",
    "passkeyTwoKeys.otherPlacesOtherNote": " — if one is not supported we will tell you right away, and your existing key stays untouched.",
    "passkeyTwoKeys.addStep2Title": "Create the second passkey elsewhere",
    "passkeyTwoKeys.addStep2Confirm": "Create second passkey",
    "passkeyTwoKeys.putElsewhereAppleDesktop": "Save it in a separate place such as 1Password, not in Apple Passwords.",
    "passkeyTwoKeys.putElsewhereApplePhone": "If the system sheet defaults to Apple Passwords, tap Other Options and choose 1Password.",
    "passkeyTwoKeys.putElsewhereOther": "Save it in a separate place such as Apple Passwords, not in {{taken}}.",
    "passkeyTwoKeys.putElsewhereUnknown": "Save it in a place separate from your existing passkey.",
    "passkeyTwoKeys.refusedSamePlaceAdd": "This passkey was also saved in {{taken}}, the same place as the first one, so it was not added to your vault. Choose another place and try again.",
    "passkeyTwoKeys.refusedSamePlaceReplace": "This passkey was also saved in {{taken}}, the same place as your other passkey, so it was not added to your vault. Choose another place and try again.",
    "passkeyTwoKeys.refusedSamePlaceNoNameAdd": "This passkey was saved in the same place as the first one, so it was not added to your vault. Choose another place and try again.",
    "passkeyTwoKeys.refusedSamePlaceNoNameReplace": "This passkey was saved in the same place as the other one, so it was not added to your vault. Choose another place and try again.",
    "passkeyTwoKeys.refusedHeld": "A passkey already exists in that place, so none was created. Choose another place and try again.",
    "passkeyTwoKeys.refusedLeftBehind": "An extra passkey created today will appear in {{place}}, and leaving it there is harmless. Do not delete it yet so you do not delete the original one by mistake.",
    "passkeyTwoKeys.refusedUnsupported": "A passkey saved here cannot open Protected entries, so it was not added to your vault. Choose another place and try again.",
    "passkeyTwoKeys.refusedUnsupportedAside": "An extra passkey created today will appear there, and leaving it there is harmless. Do not delete it yet so you do not delete the original one by mistake.",
    "passkeyTwoKeys.legacyAppleErrorAdd": "Where the first passkey is stored was not recorded, so it may also be in Apple Passwords; this one was not added to your vault. Save it in a different place.",
    "passkeyTwoKeys.legacyAppleErrorReplace": "Where the other passkey is stored was not recorded, so it may also be in Apple Passwords; this one was not added to your vault. Save it in a different place.",
    "passkeyTwoKeys.legacyAppleHintAdd": "If unsure, search for avibe-vault in Passwords: if there is more than one, the first passkey is likely there too.",
    "passkeyTwoKeys.legacyAppleHintReplace": "If unsure, search for avibe-vault in Passwords: if there is more than one, the other passkey is likely there too.",
    "passkeyTwoKeys.legacyAppleConfirmAdd": "The first passkey is not in Apple Passwords — save it here",
    "passkeyTwoKeys.legacyAppleConfirmReplace": "The other passkey is not in Apple Passwords — save it here",
    "passkeyTwoKeys.unknownStoreErrorAdd": "Avibe can't tell where this passkey is stored. It may be in the same place as the first one, so it was not added to your vault. Save it in a different place.",
    "passkeyTwoKeys.unknownStoreErrorReplace": "Avibe can't tell where this passkey is stored. It may be in the same place as the other one, so it was not added to your vault. Save it in a different place.",
    "passkeyTwoKeys.unknownStoreHintAdd": "If unsure, search for avibe-vault in Passwords: if there is more than one, this one and the first are likely both there.",
    "passkeyTwoKeys.unknownStoreHintReplace": "If unsure, search for avibe-vault in Passwords: if there is more than one, this one and the other are likely both there.",
    "passkeyTwoKeys.unknownStoreConfirmAdd": "It is not in the same place as the first one — save it here",
    "passkeyTwoKeys.unknownStoreConfirmReplace": "It is not in the same place as the other one — save it here",
    "passkeyTwoKeys.preparingTitle": "Test the new passkey",
    "passkeyTwoKeys.preparingBusy": "Preparing test unlock…",
    "passkeyTwoKeys.addStep3Title": "Test the new passkey",
    "passkeyTwoKeys.addStep3BodyPlace": "Test once to confirm this new passkey ({{place}}) opens your vault. Once it succeeds, both passkeys work; if it fails, nothing changes.",
    "passkeyTwoKeys.addStep3Body": "Test once to confirm this new passkey opens your vault. Once it succeeds, both passkeys work; if it fails, nothing changes.",
    "passkeyTwoKeys.addStep3Failed": "That test did not open the vault, so nothing changed. You can try again.",
    "passkeyTwoKeys.step3Confirm": "Test with new passkey",
    "passkeyTwoKeys.replaceTitle": "Replace passkey",
    "passkeyTwoKeys.replaceStep1Lead": "This will replace {{oldKey}} and re-encrypt your Protected entries.",
    "passkeyTwoKeys.replaceStep1BodyTwo": "First confirm with the other passkey ({{otherShort}}), then create a new one. Once the new one opens your vault, the old one stops working immediately; cancelling partway changes nothing.",
    "passkeyTwoKeys.replaceStep1BodyOne": "First confirm with it, then create a new one. Once the new one opens your vault, the old one stops working immediately; cancelling partway changes nothing.",
    "passkeyTwoKeys.replaceStep1BackupNote": "After replacement, the old passkey can no longer open your current vault; however, earlier backups cannot be wiped, so anyone who has an old backup and the old passkey can still open it.",
    "passkeyTwoKeys.replaceStep1ConfirmTwo": "Confirm with {{otherShort}}",
    "passkeyTwoKeys.replaceStep1ConfirmOne": "Confirm with existing passkey",
    "passkeyTwoKeys.replaceStep2Title": "Create a new passkey",
    "passkeyTwoKeys.replaceStep2OnlyWhere": "You can save it in the same place as the old one or choose another place.",
    "passkeyTwoKeys.replaceStep2OtherWhere": "Save it in a place separate from {{taken}}.",
    "passkeyTwoKeys.replaceStep2Confirm": "Create new passkey",
    "passkeyTwoKeys.replaceStep2RevokeLink": "Can't create a new one now? Revoke the old one first",
    "passkeyTwoKeys.revokeTitle": "Revoke the old passkey first",
    "passkeyTwoKeys.revokeLead": "After you confirm, Protected entries will be re-encrypted and {{oldKey}} will be revoked immediately.",
    "passkeyTwoKeys.revokeBody": "Only {{otherKey}} will remain. Add a second passkey again soon as a backup.",
    "passkeyTwoKeys.revokeConfirm": "Confirm and revoke old passkey",
    "passkeyTwoKeys.replaceStep3Body": "Test once to confirm the new passkey opens your vault. Once it succeeds, Protected entries are re-encrypted and the old passkey is deactivated immediately.",
    "passkeyTwoKeys.reencryptingBusy": "Re-encrypting Protected entries. Keep this window open.",
    "passkeyTwoKeys.expiredUnknownTitle": "Time is up",
    "passkeyTwoKeys.expiredUnknownBodyAdd": "Could not confirm the add result right now. Keep both the old and new passkeys for now and check again later.",
    "passkeyTwoKeys.expiredUnknownBodyReplace": "Could not confirm the replacement result right now. Keep both the old and new passkeys for now and check again later.",
    "passkeyTwoKeys.expiredTitle": "Time is up — nothing changed",
    "passkeyTwoKeys.expiredBody": "These steps must finish within 5 minutes. Your existing passkeys still work as usual; close this window and start over.",
    "passkeyTwoKeys.expiredMadeAside": "The passkey created today was not used. Leaving it there is harmless; do not delete it yet.",
    "passkeyTwoKeys.otherKeyTitle": "{{failedName}} can no longer open Protected",
    "passkeyTwoKeys.otherKeyBody": "Verification succeeded, but it can no longer open Protected entries because it returned a different key. Your entries are intact and the other passkey can open them.",
    "passkeyTwoKeys.otherKeyConfirm": "Continue with {{otherShort}}",
    "passkeyTwoKeys.noneOpenTitle": "Neither passkey can open Protected",
    "passkeyTwoKeys.noneOpenOnlyTitle": "This passkey can no longer open Protected",
    "passkeyTwoKeys.noneOpenBody": "Your entries are intact. Try again on another device you have used before — it may still open them.",
    "passkeyTwoKeys.noneOpenKeep": "Do not delete any passkey yet.",
    "passkeyTwoKeys.tryAgain": "Try again",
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
    "passkeyTwoKeys.step": "第 {{step}} 步，共 3 步",
    "passkeyTwoKeys.back": "返回",
    "passkeyTwoKeys.close": "关闭",
    "passkeyTwoKeys.addTitle": "添加第二把通行密钥",
    "passkeyTwoKeys.addStep1Body": "先用现有的通行密钥确认，再在另一个位置创建第二把。现有的条目不受影响。",
    "passkeyTwoKeys.addStep1Separate": "请存到{{suggested}}等与现有钥匙分开的地方；两把都在{{taken}}里不算备份。",
    "passkeyTwoKeys.addStep1SeparateUnknown": "请存到与现有钥匙分开的地方；两把在同一个位置不算备份。",
    "passkeyTwoKeys.addStep1Confirm": "用现有通行密钥确认",
    "passkeyTwoKeys.otherPlacesSummary": "没有 1Password，还能存到哪里？",
    "passkeyTwoKeys.otherPlacesHardwareLead": "硬件安全密钥",
    "passkeyTwoKeys.otherPlacesHardwareNote": "（目前只能在 Chrome 里用）",
    "passkeyTwoKeys.otherPlacesOtherLead": "别的密码管理器也能试",
    "passkeyTwoKeys.otherPlacesOtherNote": "，不行会当场告诉你，原来的不受影响。",
    "passkeyTwoKeys.addStep2Title": "在另一个位置创建第二把",
    "passkeyTwoKeys.addStep2Confirm": "创建第二把通行密钥",
    "passkeyTwoKeys.putElsewhereAppleDesktop": "请存到 1Password 等分开的地方，不要存进苹果「密码」。",
    "passkeyTwoKeys.putElsewhereApplePhone": "系统卡片若默认选了苹果「密码」，点「其他选项」改选 1Password。",
    "passkeyTwoKeys.putElsewhereOther": "请存到苹果「密码」等分开的地方，不要存进{{taken}}。",
    "passkeyTwoKeys.putElsewhereUnknown": "请存到与现有钥匙分开的地方。",
    "passkeyTwoKeys.refusedSamePlaceAdd": "这把也存在{{taken}}里，和第一把是同一个位置，没有加到保险库里。请选别的位置再试一次。",
    "passkeyTwoKeys.refusedSamePlaceReplace": "这把也存在{{taken}}里，和另一把是同一个位置，没有加到保险库里。请选别的位置再试一次。",
    "passkeyTwoKeys.refusedSamePlaceNoNameAdd": "这把和第一把存在同一个位置，没有加到保险库里。请选别的位置再试一次。",
    "passkeyTwoKeys.refusedSamePlaceNoNameReplace": "这把和另一把存在同一个位置，没有加到保险库里。请选别的位置再试一次。",
    "passkeyTwoKeys.refusedHeld": "这个位置已经有一把了，没有再建。请选别的位置再试一次。",
    "passkeyTwoKeys.refusedLeftBehind": "{{place}}里会多出今天建的这把，留着不碍事。先别去删，免得删错原来那把。",
    "passkeyTwoKeys.refusedUnsupported": "存在这个位置的通行密钥打不开保护档，没有加到保险库里。请选别的位置再试一次。",
    "passkeyTwoKeys.refusedUnsupportedAside": "那个位置里会多出今天建的这把，留着不碍事。先别去删，免得删错原来那把。",
    "passkeyTwoKeys.legacyAppleErrorAdd": "第一把存在哪里没有记录，它可能也在苹果「密码」里，所以这把没有加到保险库里。请把这把存到别的地方。",
    "passkeyTwoKeys.legacyAppleErrorReplace": "另一把存在哪里没有记录，它可能也在苹果「密码」里，所以这把没有加到保险库里。请把这把存到别的地方。",
    "passkeyTwoKeys.legacyAppleHintAdd": "拿不准就打开「密码」搜 avibe-vault：不止一把，第一把多半就在里面。",
    "passkeyTwoKeys.legacyAppleHintReplace": "拿不准就打开「密码」搜 avibe-vault：不止一把，另一把多半就在里面。",
    "passkeyTwoKeys.legacyAppleConfirmAdd": "第一把不在苹果「密码」里，就存这里",
    "passkeyTwoKeys.legacyAppleConfirmReplace": "另一把不在苹果「密码」里，就存这里",
    "passkeyTwoKeys.unknownStoreErrorAdd": "认不出这把存在哪里，它可能和第一把在同一个位置，所以没有加到保险库里。请把这把存到别的地方。",
    "passkeyTwoKeys.unknownStoreErrorReplace": "认不出这把存在哪里，它可能和另一把在同一个位置，所以没有加到保险库里。请把这把存到别的地方。",
    "passkeyTwoKeys.unknownStoreHintAdd": "拿不准就打开「密码」搜 avibe-vault：不止一把，这把和第一把多半都在里面。",
    "passkeyTwoKeys.unknownStoreHintReplace": "拿不准就打开「密码」搜 avibe-vault：不止一把，这把和另一把多半都在里面。",
    "passkeyTwoKeys.unknownStoreConfirmAdd": "它和第一把不在同一个位置，就存这里",
    "passkeyTwoKeys.unknownStoreConfirmReplace": "它和另一把不在同一个位置，就存这里",
    "passkeyTwoKeys.preparingTitle": "用新通行密钥试开",
    "passkeyTwoKeys.preparingBusy": "正在准备试开…",
    "passkeyTwoKeys.addStep3Title": "用新通行密钥试开",
    "passkeyTwoKeys.addStep3BodyPlace": "试开一次确认这把新钥匙（{{place}}）真能打开。试开通过后两把同时可用；没通过不会改动现有设置。",
    "passkeyTwoKeys.addStep3Body": "试开一次确认这把新钥匙真能打开。试开通过后两把同时可用；没通过不会改动现有设置。",
    "passkeyTwoKeys.addStep3Failed": "这一次没能打开，现有设置没有改动。可以再试一次。",
    "passkeyTwoKeys.step3Confirm": "用新通行密钥试开",
    "passkeyTwoKeys.replaceTitle": "更换通行密钥",
    "passkeyTwoKeys.replaceStep1Lead": "将换掉{{oldKey}}，保护档会重新加密。",
    "passkeyTwoKeys.replaceStep1BodyTwo": "先用另一把（{{otherShort}}）确认，再创建新的；新的试开成功后，旧的立刻停用，中途取消不会改动现有保险库。",
    "passkeyTwoKeys.replaceStep1BodyOne": "先用它确认，再创建新的；新的试开成功后，旧的立刻停用，中途取消不会改动现有保险库。",
    "passkeyTwoKeys.replaceStep1BackupNote": "换完后旧通行密钥再也打不开现在的保险库；但更早的备份抹不掉，谁拿到旧备份和旧通行密钥，里面的内容他仍能打开。",
    "passkeyTwoKeys.replaceStep1ConfirmTwo": "用{{otherShort}}确认",
    "passkeyTwoKeys.replaceStep1ConfirmOne": "用现有通行密钥确认",
    "passkeyTwoKeys.replaceStep2Title": "创建新的通行密钥",
    "passkeyTwoKeys.replaceStep2OnlyWhere": "可以和旧的存在同一个位置，也可以换个地方。",
    "passkeyTwoKeys.replaceStep2OtherWhere": "请保存到与{{taken}}分开的地方。",
    "passkeyTwoKeys.replaceStep2Confirm": "创建新的通行密钥",
    "passkeyTwoKeys.replaceStep2RevokeLink": "手边没有新的，先让旧的作废",
    "passkeyTwoKeys.revokeTitle": "先让旧的作废",
    "passkeyTwoKeys.revokeLead": "确认后保护档会重新加密，{{oldKey}}立刻作废。",
    "passkeyTwoKeys.revokeBody": "之后只剩{{otherKey}}这一把，建议尽快再加一把作备份。",
    "passkeyTwoKeys.revokeConfirm": "确认作废旧钥匙",
    "passkeyTwoKeys.replaceStep3Body": "试开一次确认新钥匙能打开；通过后保护档会重新加密，旧的立刻停用。",
    "passkeyTwoKeys.reencryptingBusy": "正在重新加密保护档，请保持这个窗口打开。",
    "passkeyTwoKeys.expiredUnknownTitle": "时间到了",
    "passkeyTwoKeys.expiredUnknownBodyAdd": "暂时无法确认添加结果。请先保留新旧两个通行密钥，稍后重新确认。",
    "passkeyTwoKeys.expiredUnknownBodyReplace": "暂时无法确认更换结果。请先保留新旧两个通行密钥，稍后重新确认。",
    "passkeyTwoKeys.expiredTitle": "时间到了，保险库没有改动",
    "passkeyTwoKeys.expiredBody": "这几步要在 5 分钟内做完。现有的通行密钥照常能用，关掉这个窗口再从头来一次就好。",
    "passkeyTwoKeys.expiredMadeAside": "今天建的那把没有用上，留着不碍事，先别去删。",
    "passkeyTwoKeys.otherKeyTitle": "{{failedName}}打不开保护档了",
    "passkeyTwoKeys.otherKeyBody": "验证通过了，但它打不开保护档了：它给的钥匙和原来不一样。条目都在，用另一把就能打开。",
    "passkeyTwoKeys.otherKeyConfirm": "改用{{otherShort}}继续",
    "passkeyTwoKeys.noneOpenTitle": "两把通行密钥都打不开保护档",
    "passkeyTwoKeys.noneOpenOnlyTitle": "这把通行密钥打不开保护档了",
    "passkeyTwoKeys.noneOpenBody": "条目都还在。换一台以前用过的设备再试：它可能还打得开。",
    "passkeyTwoKeys.noneOpenKeep": "先别删任何一把通行密钥。",
    "passkeyTwoKeys.tryAgain": "再试一次",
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
let Rd = "en";
function YI(e) {
  return e === "zh" ? "zh" : "en";
}
function XI(e) {
  const t = YI(e);
  return t === Rd ? !1 : (Rd = t, !0);
}
function Aa() {
  return Rd;
}
function JI(e) {
  return typeof e == "string" && Object.hasOwn(sf.en, e);
}
function ne(e, t = {}) {
  const n = sf[Rd], r = sf.en;
  return (n[e] ?? r[e] ?? e).replace(/\{\{(\w+)\}\}/g, (o, a) => String(t[a] ?? ""));
}
function QI(e) {
  return JSON.stringify(e ?? {});
}
function hw(e) {
  if (!e) return {};
  try {
    const t = JSON.parse(e);
    return typeof t == "object" && t !== null ? t : {};
  } catch {
    return {};
  }
}
function he(e, t, n) {
  e.dataset.i18nKey = t, e.dataset.i18nParams = QI(n), e.textContent = ne(t, n);
}
function Le(e, t) {
  delete e.dataset.i18nKey, delete e.dataset.i18nParams, e.textContent = t;
}
function eP(e = document) {
  e.querySelectorAll("[data-i18n-key]").forEach((t) => {
    const n = t.dataset.i18nKey;
    n && (t.textContent = ne(n, hw(t.dataset.i18nParams)));
  }), e.querySelectorAll("[data-i18n-placeholder-key]").forEach((t) => {
    const n = t.dataset.i18nPlaceholderKey;
    n && (t.placeholder = ne(n, hw(t.dataset.i18nPlaceholderParams)));
  });
}
function s0(e) {
  return {
    title: "policyDowngrade.title",
    subtitle: { text: e.target.name },
    confirmLabel: "policyDowngrade.confirm",
    policyDowngrade: e
  };
}
function jn(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
function Qt(e, t, n = "mono") {
  const r = jn("div", "review-field"), i = jn("span", "review-label");
  he(i, e);
  const o = jn("div", "review-value"), a = jn("span", n === "word" ? "review-word" : "review-mono");
  return typeof t == "string" ? Le(a, t) : he(a, t.key, t.params), o.append(a), r.append(i, o), r;
}
function Sc(e, t) {
  const n = jn("p", t);
  return he(n, e), n;
}
function tP(e, t) {
  Le(e, "");
  const { target: n } = t, r = jn("div", "review policy-downgrade-review");
  r.append(n.protection === "standard" ? Sc("policyDowngrade.standardWarning", "review-warning") : Sc("policyDowngrade.protectedNotice", "review-info"));
  const i = jn("div", "review-summary");
  i.append(
    Qt("policyDowngrade.setting", { key: "policyDowngrade.settingValue" }, "word"),
    Qt("policyDowngrade.key", n.name),
    Qt("policyDowngrade.tier", { key: n.protection === "standard" ? "policyDowngrade.standard" : "policyDowngrade.protected" }, "word")
  ), n.account !== null && i.append(
    Qt("policyDowngrade.account", n.accountName !== null ? { key: "policyDowngrade.accountNamed", params: { index: n.account, name: n.accountName } } : { key: "policyDowngrade.accountUnnamed", params: { index: n.account } }, "word"),
    Qt("policyDowngrade.appliesTo", { key: "policyDowngrade.appliesToValue" }, "word")
  ), r.append(i, Sc("policyDowngrade.onlyPolicy", "confirmation-note"));
  const o = jn("details", "review-details"), a = jn("summary", "review-details-toggle");
  he(a, "policyDowngrade.details");
  const s = jn("div", "review-details-body"), c = [
    ["eth", "policyDowngrade.eth"],
    ["btc_legacy", "policyDowngrade.btcLegacy"],
    ["btc_segwit", "policyDowngrade.btcSegwit"],
    ["btc_taproot", "policyDowngrade.btcTaproot"],
    ["solana", "policyDowngrade.solana"]
  ];
  s.append(Sc("policyDowngrade.serverFacts", "confirmation-note"));
  for (const [d, l] of c) {
    const u = n.addresses[d];
    u !== null ? s.append(Qt(l, u)) : n.signerKind === "hd-seed" && s.append(Qt(l, { key: "policyDowngrade.notUsed" }));
  }
  s.append(
    Qt("policyDowngrade.recordId", n.secretId),
    Qt("policyDowngrade.identity", n.identitySha256),
    Qt("policyDowngrade.revision", t.change.revision),
    Qt("policyDowngrade.expires", t.expiresAt),
    Qt("policyDowngrade.challengeId", t.challengeId)
  ), o.append(a, s), r.append(o), e.append(r);
}
const c0 = {
  sol: { symbol: "SOL", baseUnit: "lamports", decimals: 9 },
  eth: { symbol: "ETH", baseUnit: "wei", decimals: 18 },
  btc: { symbol: "BTC", baseUnit: "sats", decimals: 8 }
}, Wp = /^(?:0|[1-9][0-9]*)$/;
function d0(e, t) {
  if (t === 0) return e;
  const n = e.padStart(t + 1, "0"), r = n.slice(-t).replace(/0+$/, "");
  return `${n.slice(0, -t)}${r ? `.${r}` : ""}`;
}
function yw(e, t, n) {
  const { symbol: r, baseUnit: i, decimals: o } = c0[t];
  if (!Wp.test(e) || n === "base") return `${e} ${i}`;
  const a = `${d0(e, o)} ${r}`;
  return n === "symbol" ? a : `${a} (${e} ${i})`;
}
const nP = 253402300799n;
function rP(e) {
  if (!Wp.test(e) || e.length > 12 || BigInt(e) > nP) return null;
  const t = new Date(Number(e) * 1e3).toISOString(), n = t.slice(17, 19);
  return `${t.slice(0, 10)} ${t.slice(11, 16)}${n === "00" ? "" : `:${n}`} UTC`;
}
const Bd = 8, Kd = 6, ww = 28;
function gw(e, t) {
  if (!t || e.length <= Bd + Kd + 2) {
    const r = Se("span", "review-mono");
    return Le(r, e), r;
  }
  const n = Se("button", "review-mono review-elided");
  return n.type = "button", n.setAttribute("aria-expanded", "false"), n.title = e, Le(n, `${e.slice(0, Bd)}…${e.slice(-Kd)}`), n.addEventListener("click", () => {
    n.getAttribute("aria-expanded") !== "true" && (n.setAttribute("aria-expanded", "true"), Le(n, e));
  }), n;
}
function Se(e, t) {
  const n = document.createElement(e);
  return n.className = t, n;
}
const iP = "http://www.w3.org/2000/svg";
function Ac(e, t) {
  const n = document.createElementNS(iP, e);
  for (const [r, i] of Object.entries(t)) n.setAttribute(r, i);
  return n;
}
function mw() {
  const e = Ac("svg", {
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
    Ac("path", { d: "M10.3 3.9 2.4 17.5A2 2 0 0 0 4.1 20.5h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" }),
    Ac("path", { d: "M12 9v4.5" }),
    Ac("path", { d: "M12 17h.01" })
  ), e;
}
function oP(e) {
  if (!e.notes?.length) return null;
  const t = Se("span", "review-notes");
  for (const n of e.notes) {
    const r = Se("span", "review-note");
    typeof n == "string" ? he(r, n) : he(r, n.key, { count: n.count }), t.append(r);
  }
  return t;
}
function ou(e, t = "review-label") {
  const n = Se(e.heading ? "p" : "span", t), r = {
    ...e.index === void 0 ? {} : { index: e.index },
    ...e.name === void 0 ? {} : { name: e.name }
  };
  return he(n, e.label, Object.keys(r).length > 0 ? r : void 0), n;
}
function aP(e, t) {
  const n = Se("button", "review-copy");
  return n.type = "button", he(n, "review.copy"), n.addEventListener("click", () => {
    const r = () => {
      window.getSelection()?.selectAllChildren(e), he(n, "review.copySelected");
    };
    let i;
    try {
      i = navigator.clipboard.writeText(t);
    } catch {
      r();
      return;
    }
    i.then(() => he(n, "review.copied"), r);
  }), n;
}
function Ec(e, t = !1) {
  if (e.heading) return ou(e, "review-subheading");
  const n = Se("div", e.raw ? "review-field review-field-raw" : "review-field"), r = oP(e);
  if (e.raw) {
    const c = Se("div", "review-raw-head"), d = Se("pre", "review-raw");
    return Le(d, e.value), c.append(ou(e)), r && c.append(r), c.append(aP(d, e.value)), n.append(c, d), n;
  }
  const i = Se("div", "review-value"), o = e.decimals !== void 0 && Wp.test(e.value) ? d0(e.value, e.decimals) : null, a = e.time ? rP(e.value) : null, s = t && e.shownAs ? 0 : e.native ? yw(e.value, e.native, e.unit).length : o !== null || e.time ? ww + 1 : t && e.elide && e.value.length > Bd + Kd + 2 ? Bd + Kd + 1 : e.value.length;
  if (t && e.to === void 0 && s + (e.secondary?.length ?? 0) <= ww && n.classList.add("review-field-inline"), t && e.shownAs) {
    const c = Se("span", "review-word");
    he(c, e.shownAs), i.append(c);
  } else if (e.native) {
    const c = Se("span", "review-mono");
    Le(c, yw(e.value, e.native, e.unit)), i.append(c);
  } else if (o !== null) {
    const c = Se("span", "review-mono");
    Le(c, o);
    const d = Se("span", "review-exact");
    he(d, "review.amount.baseUnitsDecimals", { value: e.value, count: e.decimals }), i.append(c, d);
  } else if (e.time) {
    const c = Se("span", "review-mono");
    Le(c, a ?? e.value);
    const d = Se("span", "review-exact");
    a === null ? he(d, "review.time.noDate") : he(d, "review.time.raw", { value: e.value }), i.append(c, d);
  } else
    i.append(gw(e.value, t && e.elide === !0));
  if (e.secondary !== void 0) {
    const c = Se("span", "review-mono review-secondary");
    Le(c, e.secondary), i.append(c);
  }
  if (e.to !== void 0) {
    const c = Se("span", "review-arrow");
    Le(c, "→"), i.append(c, gw(e.to, t));
  }
  return r && i.append(r), n.append(ou(e), i), n;
}
function bw(e, t, n) {
  const r = Se("section", "review-group"), i = Se("h2", "review-group-title");
  return he(i, e, t === void 0 ? void 0 : { index: t }), r.append(i, ...n), r;
}
function sP(e, t, n = {}) {
  Le(e, "");
  const r = Se("div", "review"), i = Se("div", "review-heading"), o = Se("p", "review-kind");
  if (he(o, t.kind), i.append(o), n.session) {
    const l = Se("p", "review-session"), u = Se("span", "review-session-label");
    he(u, "context.session");
    const f = Se("span", "review-session-value");
    Le(f, n.session), l.append(u, f), i.append(l);
  }
  r.append(i);
  for (const l of t.warnings ?? []) {
    const u = Se("p", "review-warning"), f = Se("span", "review-warning-text");
    he(f, l), u.append(mw(), f), r.append(u);
  }
  if (t.undecoded) {
    const l = Se("p", "review-notice"), u = Se("span", "review-notice-text");
    he(u, "sign.blindNotice"), l.append(mw(), u), r.append(l);
  }
  const a = Se("div", "review-summary");
  a.append(...t.summary.map((l) => Ec(l, !0)), Ec(t.signer, !0)), r.append(a);
  const s = Se("details", "review-details"), c = Se("summary", "review-details-toggle");
  he(c, "review.details");
  const d = Se("div", "review-details-body");
  t.details.forEach((l, u) => {
    const f = l.fields.map((p) => Ec(p));
    d.append(bw(l.title, l.index, u === 0 ? [Ec(t.signer), ...f] : f));
  }), n.rows && d.append(bw("review.group.request", void 0, [n.rows])), s.append(c, d), r.append(s), e.append(r);
}
function dt(e) {
  throw new Error(`signing review is malformed: ${e}`);
}
function $d(e, t, n) {
  (typeof e != "object" || e === null || Array.isArray(e)) && dt(`${n} must be an object`);
  const r = e;
  for (const i of Object.keys(r)) t.includes(i) || dt(`${n}.${i} is not a review field`);
  return r;
}
function ji(e, t, n) {
  return (!JI(e) || !e.startsWith(`${t}.`)) && dt(`${n} must be a ${t} translation key`), e;
}
function cf(e, t) {
  if (e !== void 0)
    return (typeof e != "number" || !Number.isSafeInteger(e) || e < 0) && dt(`${t} must be a non-negative integer`), e;
}
function Fa(e, t) {
  return Array.isArray(e) || dt(`${t} must be a list`), e;
}
const cP = 4096, dP = /^[A-Za-z_][A-Za-z0-9_]{0,63} \([a-z][a-z0-9[\]]{0,31}\)$/;
function au(e, t) {
  const n = $d(e, ["label", "index", "name", "value", "native", "unit", "decimals", "time", "to", "secondary", "elide", "shownAs", "notes", "raw", "heading"], t), r = cf(n.index, `${t}.index`);
  n.name !== void 0 && (typeof n.name != "string" || (n.label === "review.field.typedField" ? n.name.length > cP : !dP.test(n.name))) && dt(`${t}.name is not a valid field name`), typeof n.value != "string" && dt(`${t}.value must be a string`), n.native !== void 0 && !Object.hasOwn(c0, n.native) && dt(`${t}.native is not a native currency`), n.unit !== void 0 && (n.native === void 0 || n.unit !== "symbol" && n.unit !== "base") && dt(`${t}.unit is not a unit of its currency`), n.decimals !== void 0 && (typeof n.decimals != "number" || !Number.isInteger(n.decimals) || n.decimals < 0 || n.decimals > 255 || n.native !== void 0) && dt(`${t}.decimals must be an encoded decimal count`), n.time !== void 0 && (n.time !== "unix-seconds" || n.native !== void 0 || n.decimals !== void 0) && dt(`${t}.time is not a time form`), n.to !== void 0 && typeof n.to != "string" && dt(`${t}.to must be a string`), n.secondary !== void 0 && typeof n.secondary != "string" && dt(`${t}.secondary must be a string`), n.elide !== void 0 && typeof n.elide != "boolean" && dt(`${t}.elide must be a boolean`);
  const i = n.shownAs === void 0 ? void 0 : ji(n.shownAs, "review.value", `${t}.shownAs`);
  n.raw !== void 0 && typeof n.raw != "boolean" && dt(`${t}.raw must be a boolean`), n.heading !== void 0 && typeof n.heading != "boolean" && dt(`${t}.heading must be a boolean`), n.heading && (n.value !== "" || n.native !== void 0 || n.decimals !== void 0 || n.time !== void 0 || n.notes !== void 0 || n.raw !== void 0 || n.to !== void 0 || n.secondary !== void 0 || n.elide !== void 0 || i !== void 0) && dt(`${t} is a heading and cannot carry a value`);
  const o = n.notes === void 0 ? void 0 : Fa(n.notes, `${t}.notes`).map((a, s) => {
    const c = `${t}.notes[${s}]`;
    if (typeof a == "string") return ji(a, "review.note", c);
    const d = $d(a, ["key", "count"], c), l = cf(d.count, `${c}.count`);
    return l === void 0 && dt(`${c}.count is required`), { key: ji(d.key, "review.note", `${c}.key`), count: l };
  });
  return {
    label: ji(n.label, "review.field", `${t}.label`),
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
function l0(e) {
  const t = $d(e, ["kind", "signer", "summary", "undecoded", "warnings", "details"], "review");
  typeof t.undecoded != "boolean" && dt("review.undecoded must be a boolean");
  const n = t.warnings === void 0 ? void 0 : Fa(t.warnings, "review.warnings").map((r, i) => ji(r, "review.warning", `review.warnings[${i}]`));
  return {
    kind: ji(t.kind, "review.kind", "review.kind"),
    signer: au(t.signer, "review.signer"),
    summary: Fa(t.summary, "review.summary").map((r, i) => au(r, `review.summary[${i}]`)),
    undecoded: t.undecoded,
    ...n === void 0 ? {} : { warnings: n },
    details: Fa(t.details, "review.details").map((r, i) => {
      const o = `review.details[${i}]`, a = $d(r, ["title", "index", "fields"], o), s = cf(a.index, `${o}.index`);
      return {
        title: ji(a.title, "review.group", `${o}.title`),
        ...s === void 0 ? {} : { index: s },
        fields: Fa(a.fields, `${o}.fields`).map((c, d) => au(c, `${o}.fields[${d}]`))
      };
    })
  };
}
function u0(e, t = {}) {
  return {
    title: "standardReveal.title",
    subtitle: { text: "" },
    confirmLabel: "standardReveal.confirm",
    standardReveal: e,
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function lP(e, t) {
  Le(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  if (r.className = "compact-secret-name", Le(r, t.target.name), n.append(r), t.target.fields.length > 1 || t.target.fields.length === 1 && t.target.fields[0] !== "value") {
    const o = document.createElement("div");
    o.className = "compact-fields";
    for (const a of t.target.fields) {
      const s = document.createElement("span");
      s.className = "compact-field-chip", Le(s, a), o.append(s);
    }
    n.append(o);
  }
  e.append(n);
}
function f0(e, t = {}) {
  return {
    title: "standardUpgrade.title",
    subtitle: { text: "" },
    confirmLabel: "standardUpgrade.confirm",
    standardUpgrade: e,
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function uP(e, t) {
  Le(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  r.className = "compact-secret-name", Le(r, t.target.name), n.append(r);
  const i = t.target.fields.length, o = document.createElement("div");
  o.className = "compact-fields";
  const a = document.createElement("span");
  a.className = "compact-field-chip", he(a, i === 1 ? "standardUpgrade.fieldCountOne" : "standardUpgrade.fieldCountMany", { count: i }), o.append(a), n.append(o), e.append(n);
}
function wn(e) {
  const t = /* @__PURE__ */ new Set();
  function n(i) {
    for (let o = 0; o < i.length; o += 1) {
      const a = i.charCodeAt(o);
      if (a >= 55296 && a <= 56319) {
        const s = i.charCodeAt(++o);
        if (!(s >= 56320 && s <= 57343)) throw new Error("signing context contains an unpaired UTF-16 surrogate");
      } else if (a >= 56320 && a <= 57343)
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
        for (const [o, a] of Object.entries(i))
          n(o), r(a);
      t.delete(i);
    }
  }
  r(e);
}
const fP = 512, Wo = "avibe-vault-signed-context-replay:v2", pP = "avibe-vault-signed-context-replay:v2", hP = "avibe-vault-signed-context-replay:v2", Ba = "avibe-vault-signed-context-claim:x:v1", Zc = "avibe-vault-signed-context-claim:y:v1", p0 = 3e3, yP = 80, vw = 1500, wP = 1e3, gP = 1e3, mP = 5, Tr = /* @__PURE__ */ new Map();
let kw = Promise.resolve(), xw = null, _w = !1, Lo = null;
function nn(e) {
  return typeof e == "object" && e !== null;
}
function gr(e, t) {
  if (typeof e != "string" || e.length === 0) throw new h("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function Ka(e, t) {
  if (e !== void 0) {
    if (typeof e != "string") throw new h("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function su(e, t) {
  if (e !== void 0) {
    if (!Array.isArray(e) || !e.every((n) => typeof n == "string"))
      throw new h("invalid_payload", `${t} must be a string array`);
    return e;
  }
}
function bP(e, t) {
  if (e !== "static" && e !== "keypair") throw new h("invalid_payload", `${t} must be static or keypair`);
  return e;
}
function vP(e) {
  if (e !== "agent-deliver" && e !== "sign" && e !== "reveal")
    throw new h("invalid_payload", "context purpose is invalid");
  return e;
}
function df(e, t) {
  if (typeof e != "number" || !Number.isSafeInteger(e) || e < 0)
    throw new h("invalid_payload", `${t} must be a non-negative integer`);
  return e;
}
function kP(e, t) {
  if (!Array.isArray(e) || e.length < 16 || e.length > 128 || !e.every((n) => Number.isInteger(n) && n >= 0 && n <= 255))
    throw new h("invalid_payload", `${t} must contain 16..128 byte integers`);
  return e;
}
function qp(e, t) {
  if (!nn(e)) throw new h(t, "agent delivery context.release must be an object");
  return {
    name: gr(e.name, "context.release.name"),
    ttlSecs: df(e.ttlSecs, "context.release.ttlSecs"),
    approvalNonce: kP(e.approvalNonce, "context.release.approvalNonce"),
    approvalExpiresAtUnix: df(e.approvalExpiresAtUnix, "context.release.approvalExpiresAtUnix"),
    operationHash: gr(e.operationHash, "context.release.operationHash")
  };
}
function se(e) {
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(se).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${se(t[n])}`).join(",")}}`;
}
function Gp(e) {
  const t = nn(e) ? e : null;
  if (!t) throw new h("invalid_payload", "context must be an object");
  if (t.v !== 2) throw new h("invalid_payload", "context version must be 2");
  const n = vP(t.purpose);
  gr(t.requestId, "context.requestId"), t.grantId !== void 0 && Ka(t.grantId, "context.grantId");
  const r = nn(t.display) ? t.display : null;
  if (!r) throw new h("invalid_payload", "context.display must be an object");
  if (!Array.isArray(r.secrets) || r.secrets.length === 0)
    throw new h("invalid_payload", "context.display.secrets must be a non-empty array");
  r.secrets.forEach((c, d) => {
    if (!nn(c)) throw new h("invalid_payload", `context.display.secrets[${d}] must be an object`);
    gr(c.name, `context.display.secrets[${d}].name`), bP(c.kind, `context.display.secrets[${d}].kind`);
  }), r.sessionLabel !== void 0 && Ka(r.sessionLabel, "context.display.sessionLabel"), r.command !== void 0 && Ka(r.command, "context.display.command"), r.egress !== void 0 && Ka(r.egress, "context.display.egress");
  const i = r.source;
  if (i !== void 0) {
    if (!nn(i)) throw new h("invalid_payload", "context.display.source must be an object");
    i.env !== void 0 && su(i.env, "context.display.source.env"), i.tags !== void 0 && su(i.tags, "context.display.source.tags"), i.skills !== void 0 && su(i.skills, "context.display.source.skills");
  }
  r.grantTtlSeconds !== void 0 && df(r.grantTtlSeconds, "context.display.grantTtlSeconds");
  const o = nn(t.signature) ? t.signature : null;
  if (!o) throw new h("invalid_payload", "context.signature must be an object");
  if (o.alg !== "ed25519") throw new h("invalid_payload", "context signature alg must be ed25519");
  gr(o.keyId, "context.signature.keyId"), gr(o.value, "context.signature.value");
  const a = t.agent;
  if (a !== void 0) {
    if (!nn(a)) throw new h("invalid_payload", "context.agent must be an object");
    const c = nn(a.publicKey) ? a.publicKey : null;
    if (!c) throw new h("invalid_payload", "context.agent.publicKey must be an object");
    gr(c.public_key, "context.agent.publicKey.public_key"), c.fingerprint !== void 0 && Ka(c.fingerprint, "context.agent.publicKey.fingerprint"), gr(a.fingerprint, "context.agent.fingerprint");
  }
  const s = t.release;
  if (n === "agent-deliver") {
    const c = qp(s, "invalid_payload");
    if (r.grantTtlSeconds === void 0)
      throw new h("invalid_payload", "agent delivery context must display its release TTL");
    if (r.grantTtlSeconds !== c.ttlSecs)
      throw new h("invalid_payload", "signed release TTL does not match display TTL");
  } else if (s !== void 0 && !nn(s))
    throw new h("invalid_payload", "context.release must be an object");
  return gr(t.expiresAt, "context.expiresAt"), t;
}
function xl(e) {
  const { signature: t, ...n } = e;
  return se(n);
}
function Zp(e) {
  if (e.context.purpose !== e.expectedPurpose)
    throw new h("invalid_context", `${e.expectedPurpose} context has the wrong purpose`);
  if (!e.context.display.secrets.some(
    (n) => n.name === e.secret.name && n.kind === e.secret.kind
  )) {
    const n = e.secret.kind === "keypair" ? "key" : "secret";
    throw new h("invalid_context", `${e.expectedPurpose} context does not cover the requested ${n}`);
  }
}
function Ud(e) {
  if (e.expectedPurpose && e.context.purpose !== e.expectedPurpose)
    throw new h("invalid_context", "signed context purpose does not match operation");
  const t = e.now ?? Date.now(), n = Date.parse(e.context.expiresAt);
  if (!Number.isFinite(n) || n <= t)
    throw new h("context_expired", "signed context is expired", !0);
  if (!Cv({
    rootMetadata: e.rootMetadata,
    keyId: e.context.signature.keyId,
    signature: e.context.signature.value,
    message: xl(e.context)
  })) throw new h("invalid_context_signature", "signed context signature is invalid");
  if (e.context.purpose === "agent-deliver" && qp(e.context.release, "invalid_context").approvalExpiresAtUnix * 1e3 <= t)
    throw new h("context_expired", "signed release approval is expired", !0);
}
function _l(e) {
  for (const [t, n] of Tr)
    n <= e && Tr.delete(t);
}
function xP() {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}
function Ea() {
  return typeof window < "u";
}
function _i() {
  return new h("context_replay_state_unavailable", "signed context replay state is unavailable", !0);
}
function Yp(e) {
  const t = xP();
  if (!t && e && Ea()) throw _i();
  return t;
}
function Xp(e, t, n = !1) {
  const r = /* @__PURE__ */ new Map();
  if (!nn(e) || e.version !== 2 || !Array.isArray(e.entries)) {
    if (n) throw _i();
    return r;
  }
  for (const i of e.entries) {
    if (!Array.isArray(i) || i.length !== 2 || typeof i[0] != "string" || !i[0] || typeof i[1] != "number" || !Number.isFinite(i[1])) {
      if (n) throw _i();
      continue;
    }
    const [o, a] = i;
    a > t && r.set(o, Math.max(r.get(o) ?? 0, a));
  }
  return r;
}
function h0(e = Date.now(), t = !1, n) {
  _l(e);
  const r = Yp(t);
  if (!r) return;
  const i = JSON.stringify({ version: 2, entries: [...Tr] });
  if (n) {
    if (r.getItem(Wo) !== n.previousSnapshot) throw Ld();
    n.assertOwned();
  }
  try {
    r.setItem(Wo, i);
  } catch {
    if (t && Ea()) throw _i();
  }
  if (n) {
    if (r.getItem(Wo) !== i) throw Ld();
    n.assertOwned();
  }
}
function Jp(e, t) {
  for (const [n, r] of e)
    r > t && Tr.set(n, Math.max(Tr.get(n) ?? 0, r));
  _l(t);
}
function _P(e) {
  if (e.key !== Wo || typeof e.newValue != "string") return;
  const t = Date.now();
  try {
    Jp(Xp(JSON.parse(e.newValue), t), t);
  } catch {
  }
}
function Qp() {
  if (!xw && typeof window < "u" && window.addEventListener && (window.addEventListener("storage", _P), xw = window), !(Lo || typeof BroadcastChannel > "u"))
    try {
      Lo = new BroadcastChannel(pP), Lo.addEventListener("message", (e) => {
        const t = nn(e.data) ? e.data : null;
        if (!t || t.type !== "signed-context-consumed") return;
        const n = Date.now();
        Jp(Xp({ version: 2, entries: t.entries }, n), n);
      });
    } catch {
      Lo = null;
    }
}
function SP(e = Date.now()) {
  _w || (Qp(), y0(e, Ea()), _w = !0);
}
function y0(e = Date.now(), t = !1, n = !1) {
  Qp();
  const r = Yp(t);
  if (!r) return null;
  try {
    const i = r.getItem(Wo);
    return i !== null ? Jp(Xp(JSON.parse(i), e, n), e) : _l(e), i;
  } catch {
    if (t && Ea()) throw _i();
    return h0(e), null;
  }
}
function AP(e) {
  Qp();
  try {
    Lo?.postMessage({ type: "signed-context-consumed", entries: e });
  } catch {
  }
}
function EP() {
  const t = globalThis.navigator?.locks;
  return !t || typeof t != "object" || typeof t.request != "function" ? null : t;
}
function Ld() {
  return new h("context_replay_contention", "signed context replay claim could not be serialized", !0);
}
function cu(e) {
  const t = e.getItem(Zc);
  if (t === null) return null;
  const n = JSON.parse(t);
  if (!nn(n) || typeof n.token != "string" || !n.token || typeof n.expiresAt != "number" || !Number.isSafeInteger(n.expiresAt) || n.expiresAt > Date.now() + p0 + gP) throw _i();
  return { token: n.token, expiresAt: n.expiresAt };
}
function IP() {
  return crypto.randomUUID ? crypto.randomUUID() : Array.from(crypto.getRandomValues(new Uint8Array(16)), (e) => e.toString(16).padStart(2, "0")).join("");
}
function w0(e) {
  return new Promise((t) => setTimeout(t, e));
}
async function PP(e, t) {
  const n = IP(), r = () => {
    const c = cu(e);
    return c && c.token !== n && c.expiresAt > Date.now();
  };
  if (r()) return !1;
  let i = !1;
  const o = (c) => {
    c.data?.type === "signed-context-claim" && c.data.token !== n && (i = !0);
  }, a = (c) => {
    (c.key === Ba || c.key === Zc || c.key === Wo) && (i = !0);
  }, s = Lo;
  try {
    if (window.addEventListener("storage", a), s?.addEventListener("message", o), e.setItem(Ba, n), r()) return !1;
    const c = Date.now(), d = globalThis.performance?.now();
    e.setItem(Zc, JSON.stringify({ token: n, expiresAt: c + p0 }));
    try {
      s?.postMessage({ type: "signed-context-claim", token: n });
    } catch {
    }
    const l = () => {
      const u = e.getItem(Ba), f = cu(e), p = Date.now();
      return !i && u === n && f?.token === n && f.expiresAt - p >= wP && p >= c && p - c <= vw && (d === void 0 || performance.now() - d <= vw);
    };
    return await w0(yP), l() ? (t(() => {
      if (!l()) throw Ld();
    }), !0) : !1;
  } finally {
    window.removeEventListener("storage", a), s?.removeEventListener("message", o);
    try {
      cu(e)?.token === n && e.removeItem(Zc);
    } catch {
    }
    try {
      e.getItem(Ba) === n && e.removeItem(Ba);
    } catch {
    }
  }
}
async function CP(e, t) {
  const n = Yp(!0);
  if (!n) throw _i();
  const r = () => Math.max(t, Date.now());
  try {
    for (let i = 0; i < mP; i++)
      if (i > 0 && await w0(50 + crypto.getRandomValues(new Uint32Array(1))[0] % 71), lf(e, r()), await PP(n, (o) => m0(e, r(), o))) return;
    throw lf(e, r()), Ld();
  } catch (i) {
    throw i instanceof h ? i : _i();
  }
}
async function TP(e, t) {
  const n = () => m0(e, t), r = EP();
  if (r) return await r.request(hP, { mode: "exclusive" }, n);
  if (typeof window < "u") {
    const i = kw.then(() => CP(e, t));
    return kw = i.catch(() => {
    }), await i;
  }
  return await n();
}
function g0(e, t) {
  SP(t);
  const n = /* @__PURE__ */ new Map();
  for (const r of e) {
    const i = Date.parse(r.expiresAt);
    if (!Number.isFinite(i) || i <= t)
      throw new h("context_expired", "signed context is expired", !0);
    n.set(r.requestId, Math.max(n.get(r.requestId) ?? 0, i));
  }
  _l(t);
  for (const r of n.keys())
    if (Tr.has(r))
      throw new h("context_replayed", "signed context requestId was already used", !0);
  if (Tr.size + n.size > fP)
    throw new h("context_replay_cache_full", "signed context replay cache is full", !0);
  return n;
}
function la(e, t = Date.now()) {
  g0(e, t);
}
function lf(e, t, n = !0) {
  return { previousSnapshot: y0(t, Ea(), n), unique: g0(e, t) };
}
function m0(e, t, n) {
  const { unique: r, previousSnapshot: i } = lf(e, t, !!n);
  for (const [o, a] of r) Tr.set(o, a);
  try {
    h0(t, Ea(), n ? { assertOwned: n, previousSnapshot: i } : void 0);
  } catch (o) {
    for (const a of r.keys()) Tr.delete(a);
    throw o;
  }
  AP([...r]);
}
async function Es(e, t = Date.now()) {
  await TP([...e], t);
}
async function OP(e, t) {
  if (e.purpose !== "agent-deliver") throw new h("invalid_context", "context is not an agent delivery");
  if (!e.grantId) throw new h("invalid_context", "agent delivery context is missing grantId");
  const n = qp(e.release, "invalid_context");
  if (n.name !== t) throw new h("invalid_context", "signed release name does not match release item");
  if (e.display.grantTtlSeconds === void 0 || e.display.grantTtlSeconds !== n.ttlSecs)
    throw new h("invalid_context", "signed release TTL does not match display TTL");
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
function RP(e) {
  if (!e.agent) throw new h("invalid_context", "agent delivery context is missing agent key");
  if (e.agent.publicKey.fingerprint && e.agent.publicKey.fingerprint !== e.agent.fingerprint)
    throw new h("invalid_context", "agent public key fingerprint mismatch");
  return { ...e.agent.publicKey, fingerprint: e.agent.fingerprint };
}
async function BP(e) {
  const t = e.map((n) => xl(n));
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(se(t))));
}
function Sw(e) {
  return se(e.display);
}
function eh(e, t) {
  try {
    const n = uv(e.context.release?.derivation), r = t.accounts[n.account], i = n.chain === "bitcoin" ? n.address_type : void 0, o = i === "p2pkh" ? r.bitcoin_p2pkh : i === "p2wpkh" ? r.bitcoin_p2wpkh : r[n.chain], a = e.signingContext.kind, s = i === "p2tr" ? e.scheme === "schnorr-secp256k1-bip341-keypath" && a === "bitcoin-taproot-keypath-v1" : e.scheme === "ecdsa-secp256k1-der" && a === (i === "p2pkh" ? "bitcoin-p2pkh-v1" : "bitcoin-p2wpkh-v1");
    if (n.chain === "bitcoin" ? !s : n.chain === "solana" ? e.scheme !== "ed25519" || a !== "solana-transaction-v1" : e.scheme !== "ecdsa-secp256k1-recoverable" || a !== "evm-transaction" && a !== "eip-712-typed-data") throw new Error("protected HD chain/scheme/context mismatch");
    const c = e.context.release?.signingKey;
    if (!c || typeof c != "object" || Array.isArray(c)) throw new Error("missing protected HD signing key binding");
    const d = c;
    if (Object.keys(d).length !== 3 || typeof d.secret_id != "string" || d.secret_id.length === 0 || d.public_key !== o || e.context.release?.publicKey !== o || typeof d.envelope_sha256 != "string" || !/^[0-9a-f]{64}$/.test(d.envelope_sha256) || d.envelope_sha256 !== xp(e.material.envelope)) throw new Error("protected HD signing identity mismatch");
    return {
      selection: n,
      publicKey: o,
      path: ps(n.chain, n.account, i),
      ...i && i !== "p2tr" ? { bitcoinReturnKeys: { p2pkh: r.bitcoin_p2pkh, p2wpkh: r.bitcoin_p2wpkh, p2tr: r.bitcoin } } : {}
    };
  } catch {
    throw new h("invalid_sign_binding", "protected HD signing requires the exact signed selection/key/envelope binding");
  }
}
async function Sl(e, t) {
  if (e.context.kind !== "hd-seed") throw new Error("protected HD custody requires HD metadata");
  const n = await cn(e.sealed, e.vmk, e.context);
  let r;
  try {
    return r = pv(n), ew(r, e.identity.selection, (i) => {
      const o = J(e.identity.selection.chain === "solana" ? Kt.getPublicKey(i) : Pe.getPublicKey(i, !0));
      if (o !== e.identity.publicKey) throw new h("invalid_sign_binding", "protected HD seed does not match the selected authenticated public key");
      const a = e.identity.selection, s = e.identity.bitcoinReturnKeys;
      if (a.chain === "bitcoin" && a.address_type !== "p2tr") {
        if (!s || s[a.address_type] !== o) throw new h("invalid_sign_binding", "protected HD Bitcoin return identity is missing");
        for (const c of ["p2pkh", "p2wpkh", "p2tr"])
          c !== a.address_type && ew(r, { chain: "bitcoin", account: a.account, address_type: c }, (d) => {
            if (J(Pe.getPublicKey(d, !0)) !== s[c]) throw new h("invalid_sign_binding", "protected HD seed does not match an authenticated Bitcoin sibling point");
          });
      }
      return t(i);
    });
  } finally {
    n.fill(0), r?.fill(0);
  }
}
async function KP(e) {
  return Sl(e, (t) => e.payload.kind === "message" ? Id(t, e.payload.messageHex) : _s(t, e.payload.digest, e.request.scheme));
}
const Aw = "vault-standard-upgrade-key", $P = `avibe:vault:standard-upgrade-key:v1
`, Ew = "vault-standard-upgrade-key-verify", UP = "avibe:vault-standard-upgrade:key-proof:v1\0", Vi = 131072, LP = 300 * 1e3, uf = /^[A-Za-z0-9_-]{1,80}$/, Is = /^[0-9a-f]{64}$/, zP = /^(02|03)[0-9a-f]{64}$/, HP = /^[0-9a-f]{64}$/, NP = /[\u0000-\u001f\u007f]/, es = /^[A-Za-z_][A-Za-z0-9_]*$/, MP = /^hd:([0-9]|1[0-9]):(evm|btc:p2pkh|btc:p2wpkh|btc:p2tr|solana)$/;
let Ne = null;
const ua = /* @__PURE__ */ new Map();
let Si = 0;
function Ti(e) {
  if (!e.controller.signal.aborted) return;
  const t = e.controller.signal.reason;
  throw t instanceof h ? t : new h("authorization_cancelled", "upgrade key session cancelled", !0);
}
function ln(e, t = "upgrade key session cancelled") {
  e.controller.signal.aborted || e.controller.abort(new h("authorization_cancelled", t, !0));
  try {
    e.keypair.destroy();
  } finally {
    Ne === e && (Ne = null), ua.get(e.id) === e && ua.delete(e.id);
  }
}
function th(e = "upgrade key session cancelled") {
  for (const t of [...ua.values()])
    ln(t, e);
}
bl((e) => {
  if (e.kind === "commit" || e.kind === "root-switch") {
    let n = !1;
    Ne && (Ne.unlockingWrapMeta === null || !ki(Ne.unlockingWrapMeta, e.wrapMeta)) && (n = !0, ln(Ne, "vault root changed"));
    for (const r of [...ua.values()])
      (!r.authorized || !ki(r.authorized.wrapMeta, e.wrapMeta)) && (n = !0, ln(r, "vault root changed"));
    n && (Si += 1);
    return;
  }
  Si += 1;
  const t = e.kind === "unload" ? "sandbox unloaded" : "vault locked";
  Ne && ln(Ne, t), th(t);
});
function ie(e) {
  throw new h("standard_upgrade_context_invalid", e);
}
function gt(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && ie(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && ie(`${n} has missing or unknown fields`), r;
}
function ts(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || NP.test(e)) && ie(`${t} must be a valid nonempty label`), e;
}
function xn(e, t) {
  return (typeof e != "string" || !uf.test(e)) && ie(`${t} is not a valid ID`), e;
}
function _n(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && ie("noncanonical base64");
  const r = G(e);
  return (r.length < t || r.length > n || ee(r) !== e) && ie("base64 length or padding is invalid"), r;
}
function ff(e) {
  return ee(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function ns(e, t) {
  return (typeof e != "string" || !zP.test(e)) && ie(`${t} must be 66 lowercase hex compressed secp256k1`), Pe.utils.isValidPublicKey(Qe(e)) || ie(`${t} is not a valid secp256k1 point`), e;
}
function zd(e, t) {
  return (typeof e != "string" || !HP.test(e)) && ie(`${t} must be 64 lowercase hex ed25519`), Kt.utils.isValidPublicKey(Qe(e), !1) || ie(`${t} is not a valid ed25519 point`), e;
}
function b0(e) {
  const t = ts(e, "expiresAt", 32), n = Date.parse(t);
  return (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(t) || !Number.isFinite(n) || new Date(n).toISOString() !== t) && ie("upgrade expiry must be an exact UTC millisecond date"), t;
}
function br(e, t) {
  const n = t.length;
  e.push(n >>> 24 & 255, n >>> 16 & 255, n >>> 8 & 255, n & 255);
  for (let r = 0; r < n; r += 1) e.push(t[r]);
}
function v0(e) {
  const t = new TextEncoder(), n = [];
  return br(n, t.encode(e.ciphertext)), br(n, t.encode(e.nonce)), br(n, t.encode(e.wrap_meta)), J(ue(new Uint8Array(n)));
}
function DP(e) {
  return e === "local:secp256k1:ecdsa" || e === "local:secp256k1:taproot" || e === "local:ed25519" || e === "hd:0:evm" || e === "hd:0:btc:p2pkh" || e === "hd:0:btc:p2wpkh" || e === "hd:0:btc:p2tr" || e === "hd:0:solana" ? !0 : !!/^hd:([1-9]|1[0-9]):(evm|btc:p2tr|solana)$/.exec(e);
}
function FP(e) {
  if (e.mode === "keypair-secp256k1") {
    const n = hi(ns(e.expectedPublicKey, "context.expectedPublicKey"));
    return { eth: n.eth, btc_taproot: n.btc_taproot };
  }
  if (e.mode === "keypair-ed25519")
    return { solana: Pd(zd(e.expectedPublicKey, "context.expectedPublicKey")) };
  (!e.expectedAccounts || e.expectedAccounts.length !== Rr) && ie("context.expectedAccounts must have 20 accounts");
  const t = fl(e.expectedAccounts[0]);
  return { eth: t.eth, btc_taproot: t.btc_taproot, solana: t.solana };
}
function k0(e, t) {
  const n = Ut(e);
  if (G(e.nonce).length !== 12)
    throw new h("upgrade_self_verify_failed", "staged envelope nonce must be 12 bytes");
  const i = G(e.ciphertext);
  if (i.length < 16)
    throw new h("upgrade_self_verify_failed", "staged envelope ciphertext is too short");
  const o = Bn(t.name, n.recordMetadata);
  if (t.mode === "keypair-secp256k1") {
    if (o.kind !== "keypair" || o.curve && o.curve !== "secp256k1")
      throw new h("upgrade_self_verify_failed", "staged envelope metadata is not a secp256k1 keypair");
    if (o.publicKey !== t.expectedPublicKey)
      throw new h("upgrade_self_verify_failed", "staged envelope secp256k1 public key mismatch");
    return n;
  }
  if (t.mode === "keypair-ed25519") {
    if (o.kind !== "keypair" || o.curve !== "ed25519")
      throw new h("upgrade_self_verify_failed", "staged envelope metadata is not an ed25519 keypair");
    if (o.publicKey !== t.expectedPublicKey)
      throw new h("upgrade_self_verify_failed", "staged envelope ed25519 public key mismatch");
    return n;
  }
  if (o.kind !== "hd-seed" || !t.expectedAccounts)
    throw new h("upgrade_self_verify_failed", "staged envelope metadata is not an HD wallet");
  if (i.length !== 112)
    throw new h("upgrade_self_verify_failed", "staged seed-only HD ciphertext must be exactly 112 bytes");
  const a = ho(n.recordMetadata);
  for (let s = 0; s < Rr; s += 1) {
    const c = a.accounts[s], d = t.expectedAccounts[s];
    if (c.evm !== d.evm || c.bitcoin !== d.bitcoin || c.bitcoin_p2pkh !== d.bitcoin_p2pkh || c.bitcoin_p2wpkh !== d.bitcoin_p2wpkh || c.solana !== d.solana)
      throw new h("upgrade_self_verify_failed", `staged envelope HD metadata disagrees at account ${s}`);
  }
  return n;
}
function du(e) {
  uf.test(e.verifyChallengeId) || ie("invalid verifyChallengeId for proof message"), uf.test(e.secretId) || ie("invalid secretId for proof message"), es.test(e.name) || ie("invalid secret name for proof message"), Is.test(e.proofNonceHex) || ie("invalid proofNonce for proof message"), Is.test(e.actualEnvelopeSha256Hex) || ie("invalid envelope digest for proof message"), DP(e.slot) || ie("invalid slot for proof message");
  const t = new TextEncoder(), n = t.encode(UP), r = Array.from(n);
  return br(r, t.encode(e.verifyChallengeId)), br(r, t.encode(e.secretId)), br(r, t.encode(e.name)), br(r, Qe(e.proofNonceHex)), br(r, Qe(e.actualEnvelopeSha256Hex)), br(r, t.encode(e.slot)), new Uint8Array(r);
}
function jP(e, t) {
  if (e === "keypair-secp256k1") return ["local:secp256k1:ecdsa", "local:secp256k1:taproot"];
  if (e === "keypair-ed25519") return ["local:ed25519"];
  const n = t ?? 1;
  (!Number.isInteger(n) || n < 1 || n > Rr) && ie("enabledAccountCount must be an integer between 1 and 20");
  const r = ["hd:0:evm", "hd:0:btc:p2pkh", "hd:0:btc:p2wpkh", "hd:0:btc:p2tr", "hd:0:solana"];
  if (n > 1) {
    const i = n - 1;
    r.push(`hd:${i}:evm`, `hd:${i}:btc:p2tr`, `hd:${i}:solana`);
  }
  return r;
}
function VP(e) {
  return $P + se(e);
}
function nh(e) {
  return ue(new TextEncoder().encode(VP(e)));
}
function ht(e, t = Date.now(), n = 15e4) {
  const r = Date.parse(e) - t;
  if (Number.isFinite(r) || ie("invalid upgrade expiry"), r <= 0) throw new h("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  if (r > n) throw new h("standard_upgrade_context_clock_skew", "check this device's clock and retry", !0);
  return r;
}
function x0(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > Vi) && ie("upgrade key context exceeds its size bound"), wn(e);
    const i = gt(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== Aw) && ie("unsupported upgrade key context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && ie("upgrade origin or RP does not match this sandbox");
    const o = b0(i.expiresAt);
    _n(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !Is.test(i.recipientPublicKeySha256)) && ie("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const a = i.target;
    (!a || typeof a != "object" || Array.isArray(a)) && ie("target must be an object");
    const s = a.mode;
    let c;
    if (s === "keypair-secp256k1") {
      const p = gt(a, ["secretId", "name", "mode", "expectedPublicKey", "addresses"], "target"), w = xn(p.secretId, "target.secretId"), y = ts(p.name, "target.name", 256);
      es.test(y) || ie("target.name must be a valid vault secret name");
      const g = ns(p.expectedPublicKey, "target.expectedPublicKey"), b = hi(g);
      (!b.eth || !b.btc_legacy || !b.btc_segwit || !b.btc_taproot) && ie("derived secp256k1 addresses are incomplete");
      const v = gt(p.addresses, ["eth", "btc_legacy", "btc_segwit", "btc_taproot"], "target.addresses");
      (v.eth !== b.eth || v.btc_legacy !== b.btc_legacy || v.btc_segwit !== b.btc_segwit || v.btc_taproot !== b.btc_taproot) && ie("target.addresses disagree with derived secp256k1 addresses"), c = {
        secretId: w,
        name: y,
        mode: s,
        expectedPublicKey: g,
        addresses: {
          eth: b.eth,
          btc_legacy: b.btc_legacy,
          btc_segwit: b.btc_segwit,
          btc_taproot: b.btc_taproot
        }
      };
    } else if (s === "keypair-ed25519") {
      const p = gt(a, ["secretId", "name", "mode", "expectedPublicKey", "addresses"], "target"), w = xn(p.secretId, "target.secretId"), y = ts(p.name, "target.name", 256);
      es.test(y) || ie("target.name must be a valid vault secret name");
      const g = zd(p.expectedPublicKey, "target.expectedPublicKey"), b = Pd(g);
      gt(p.addresses, ["solana"], "target.addresses").solana !== b && ie("target.addresses.solana disagrees with derived ed25519 address"), c = { secretId: w, name: y, mode: s, expectedPublicKey: g, addresses: { solana: b } };
    } else if (s === "hd-seed") {
      const p = gt(
        a,
        ["secretId", "name", "mode", "enabledAccountCount", "expectedAccount0", "account0Addresses"],
        "target"
      ), w = xn(p.secretId, "target.secretId"), y = ts(p.name, "target.name", 256);
      es.test(y) || ie("target.name must be a valid vault secret name"), (typeof p.enabledAccountCount != "number" || !Number.isInteger(p.enabledAccountCount) || p.enabledAccountCount < 1 || p.enabledAccountCount > Rr) && ie("target.enabledAccountCount must be an integer 1..20");
      const g = gt(p.expectedAccount0, ["evm", "bitcoin", "solana"], "target.expectedAccount0"), b = ns(g.evm, "target.expectedAccount0.evm"), v = ns(g.bitcoin, "target.expectedAccount0.bitcoin"), k = zd(g.solana, "target.expectedAccount0.solana"), m = hi(b).eth, x = hi(v).btc_taproot;
      (!m || !x) && ie("derived account-0 addresses are incomplete");
      const P = Pd(k), R = gt(p.account0Addresses, ["eth", "btc_taproot", "solana"], "target.account0Addresses");
      (R.eth !== m || R.btc_taproot !== x || R.solana !== P) && ie("target.account0Addresses disagree with derived account-0 addresses"), c = {
        secretId: w,
        name: y,
        mode: s,
        enabledAccountCount: p.enabledAccountCount,
        expectedAccount0: { evm: b, bitcoin: v, solana: k },
        account0Addresses: { eth: m, btc_taproot: x, solana: P }
      };
    } else
      ie("unsupported upgrade key mode");
    (!Array.isArray(i.factors) || i.factors.length === 0) && ie("upgrade factors must be nonempty");
    const d = /* @__PURE__ */ new Set();
    let l = "";
    const u = i.factors.map((p) => {
      const w = gt(p, ["factorId", "credentialId"], "factor"), y = xn(w.factorId, "factorId");
      _n(w.credentialId, 1, 1023);
      const g = w.credentialId;
      return (y <= l || d.has(g)) && ie("upgrade factors must have unique credentials and sorted unique IDs"), l = y, d.add(g), { factorId: y, credentialId: g };
    }), f = {
      v: 1,
      purpose: Aw,
      challengeId: xn(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: c,
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: u
    };
    return new TextEncoder().encode(se(f)).length > Vi && ie("upgrade key context exceeds its UTF-8 size bound"), ht(f.expiresAt, n), f;
  } catch (r) {
    if (r instanceof h) throw r;
    ie("upgrade key context is not canonical JSON");
  }
}
function WP(e, t, n = Date.now()) {
  const r = gt(e, ["upgradeSessionId", "context", "wrapMeta"], "payload"), i = xn(r.upgradeSessionId, "upgradeSessionId");
  if (typeof r.wrapMeta != "string" || r.wrapMeta.length === 0)
    throw new h("invalid_payload", "wrapMeta must be a non-empty string");
  const o = x0(r.context, t, n);
  return { upgradeSessionId: i, context: o, wrapMeta: r.wrapMeta };
}
function qP(e) {
  const t = gt(e, ["upgradeSessionId", "requestId", "wrapMeta", "blindBox"], "payload"), n = xn(t.upgradeSessionId, "upgradeSessionId"), r = xn(t.requestId, "requestId");
  if (typeof t.wrapMeta != "string" || t.wrapMeta.length === 0)
    throw new h("invalid_payload", "wrapMeta must be a non-empty string");
  const i = gt(t.blindBox, ["scheme", "enc", "ct"], "blindBox");
  if (i.scheme !== ia)
    throw new h("invalid_payload", "blindBox has unsupported scheme");
  return _n(i.enc, 32, 32), _n(i.ct, 16, 1024), {
    upgradeSessionId: n,
    requestId: r,
    wrapMeta: t.wrapMeta,
    blindBox: { scheme: ia, enc: i.enc, ct: i.ct }
  };
}
function GP(e) {
  if (e == null) return {};
  if (typeof e != "object" || Array.isArray(e))
    throw new h("invalid_payload", "cancel payload must be an object");
  const t = e, n = Object.keys(t);
  if (n.length === 0) return {};
  if (n.length !== 1 || !Object.hasOwn(t, "upgradeSessionId"))
    throw new h("invalid_payload", "cancel payload has unknown fields");
  return { upgradeSessionId: xn(t.upgradeSessionId, "upgradeSessionId") };
}
function _0(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > Vi) && ie("verify payload exceeds size bound"), wn(e);
    const i = gt(e, ["context", "stagedEnvelope"], "payload"), o = gt(i.stagedEnvelope, ["ciphertext", "nonce", "wrap_meta"], "stagedEnvelope");
    (typeof o.ciphertext != "string" || o.ciphertext.length === 0 || typeof o.nonce != "string" || o.nonce.length === 0 || typeof o.wrap_meta != "string" || o.wrap_meta.length === 0) && ie("stagedEnvelope fields must be non-empty strings");
    const a = {
      ciphertext: o.ciphertext,
      nonce: o.nonce,
      wrap_meta: o.wrap_meta
    }, s = i.context;
    (!s || typeof s != "object" || Array.isArray(s)) && ie("context must be an object");
    const c = s.mode;
    c !== "keypair-secp256k1" && c !== "keypair-ed25519" && c !== "hd-seed" && ie("unsupported verify key mode");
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
    ], l = c === "hd-seed" ? ["expectedAccounts", "enabledAccountCount"] : ["expectedPublicKey"], u = gt(s, [...d, ...l], "context");
    (u.v !== 1 || u.purpose !== Ew) && ie("unsupported verify context version or purpose"), (u.origin !== t.origin || u.rpId !== t.hostname) && ie("verify origin or RP does not match this sandbox");
    const f = xn(u.verifyChallengeId, "context.verifyChallengeId"), p = xn(u.secretId, "context.secretId"), w = ts(u.name, "context.name", 256);
    es.test(w) || ie("context.name must be a valid vault secret name"), (typeof u.proofNonce != "string" || !Is.test(u.proofNonce)) && ie("context.proofNonce must be 64 lowercase hex characters"), (typeof u.stagedEnvelopeSha256 != "string" || !Is.test(u.stagedEnvelopeSha256)) && ie("context.stagedEnvelopeSha256 must be 64 lowercase hex characters");
    const y = b0(u.expiresAt);
    if (ht(y, n, 33e4), v0(a) !== u.stagedEnvelopeSha256)
      throw new h("upgrade_self_verify_failed", "staged envelope digest does not match context");
    let b, v, k;
    c === "keypair-secp256k1" ? b = ns(u.expectedPublicKey, "context.expectedPublicKey") : c === "keypair-ed25519" ? b = zd(u.expectedPublicKey, "context.expectedPublicKey") : ((typeof u.enabledAccountCount != "number" || !Number.isInteger(u.enabledAccountCount) || u.enabledAccountCount < 1 || u.enabledAccountCount > Rr) && ie("context.enabledAccountCount must be an integer 1..20"), k = u.enabledAccountCount, v = ho({ kind: "hd-seed", profile: ra, accounts: u.expectedAccounts }).accounts);
    const m = jP(c, k), x = u.slots;
    (!Array.isArray(x) || x.length !== m.length || !m.every((R, $) => x[$] === R)) && ie("context.slots do not match the closed verification slot allowlist for this key");
    const P = {
      v: 1,
      purpose: Ew,
      verifyChallengeId: f,
      secretId: p,
      name: w,
      mode: c,
      proofNonce: u.proofNonce,
      stagedEnvelopeSha256: u.stagedEnvelopeSha256,
      expiresAt: y,
      rpId: u.rpId,
      origin: u.origin,
      slots: [...m],
      ...b !== void 0 ? { expectedPublicKey: b } : {},
      ...v !== void 0 ? { expectedAccounts: v } : {},
      ...k !== void 0 ? { enabledAccountCount: k } : {}
    };
    return k0(a, P), {
      context: P,
      stagedEnvelope: a
    };
  } catch (r) {
    if (r instanceof h) throw r;
    ie("verify payload is not canonical JSON");
  }
}
function ZP(e) {
  const t = ht(e.expiresAt), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new h("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  return {
    challenge: new Uint8Array(nh(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({
      type: "public-key",
      id: new Uint8Array(_n(r.credentialId, 1, 1023)).buffer
    }))
  };
}
function rs(e, t) {
  try {
    const n = gt(e, ["id", "rawId", "type", "response"], "assertion"), r = _n(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== ff(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && ie("assertion does not identify a frozen factor");
    const i = gt(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = _n(i.clientDataJSON, 1, Vi), a = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (a.type !== "webauthn.get" || a.challenge !== ff(nh(t)) || a.origin !== t.origin || a.crossOrigin !== void 0 && a.crossOrigin !== !1) && ie("assertion client data does not bind this upgrade key context");
    const s = _n(i.authenticatorData, 37, Vi), c = ue(new TextEncoder().encode(t.rpId));
    return ((s[32] & 5) !== 5 || !s.slice(0, 32).every((d, l) => d === c[l])) && ie("assertion RP or UP/UV flags are invalid"), _n(i.signature, 1, Vi), i.userHandle !== null && _n(i.userHandle, 0, Vi), ht(t.expiresAt), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof h && n.code !== "standard_upgrade_context_invalid" ? n : new h("authorization_result_invalid", "invalid standard upgrade key assertion");
  }
}
async function YP(e, t, n) {
  if (t.aborted) throw t.reason;
  if (!n) {
    const c = await navigator.credentials.get({
      publicKey: ZP(e),
      signal: t
    });
    if (t.aborted) throw t.reason;
    if (!c) throw new Error("passkey-cancelled");
    return { kind: "assertion", assertion: rs(Sa(c), e) };
  }
  const r = n.credentialIds ?? [n.credentialId];
  if (r.some((c) => !e.factors.some((d) => d.credentialId === c)))
    throw new h("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
  const i = ht(e.expiresAt), o = Math.min(12e4, Math.floor(i));
  if (o <= 0) throw new h("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  const a = _n(n.prfSalt, 16, 128), s = await Qa(
    r.map((c) => ({ credentialId: c, prfSalt: a })),
    e.rpId,
    nh(e),
    t,
    o
  );
  try {
    if (t.aborted) throw t.reason;
    return {
      kind: "standard-upgrade-unlock",
      assertion: rs(s.assertion, e),
      prfOutput: ee(s.prfOutput),
      prfSalt: ee(s.prfSalt)
    };
  } finally {
    s.prfOutput.fill(0), a.fill(0);
  }
}
function XP() {
  const e = crypto.getRandomValues(new Uint8Array(18));
  return `upgk_${ff(e)}`;
}
function Ms() {
  Si += 1, Ne && ln(Ne, "vault locked"), th("vault locked");
}
async function JP(e = Date.now()) {
  const t = ++Si;
  Ne && ln(Ne, "upgrade key session superseded");
  const n = await Ev();
  if (Si !== t)
    throw n.destroy(), new h("upgrade_session_invalid", "sandbox upgrade key session was invalidated during initialization", !0);
  Ne && ln(Ne, "upgrade key session superseded");
  const r = XP();
  return Ne = {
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
  if (!Ne || Ne.id !== e)
    throw new h("upgrade_session_invalid", "no active sandbox upgrade key session matches this id");
  if (t - Ne.createdAt > LP)
    throw Si += 1, ln(Ne, "upgrade key session expired"), new h("upgrade_session_expired", "sandbox upgrade key session expired", !0);
  return Ne;
}
function QP(e, t = Date.now()) {
  return Ds(e, t).controller.signal;
}
async function eC(e, t, n, r = Date.now()) {
  const i = Ds(e, r);
  i.unlockingWrapMeta = t;
  try {
    return await n();
  } finally {
    i.unlockingWrapMeta = null;
  }
}
function Ic(e, t, n = Date.now()) {
  const r = Ds(e, n);
  if (r.authorized !== null)
    throw new h("upgrade_session_used", "this sandbox upgrade key session was already authorized");
  if (t.recipientPublicKeySha256 !== r.keypair.publicKeySha256)
    throw new h(
      "upgrade_recipient_key_mismatch",
      "upgrade key context recipientPublicKeySha256 does not match this sandbox session key"
    );
}
function tC(e, t, n, r = Date.now()) {
  const i = Ds(e, r);
  if (t.recipientPublicKeySha256 !== i.keypair.publicKeySha256)
    throw new h(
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
async function nC(e) {
  const t = Ds(e.upgradeSessionId, e.now);
  Ne = null, ua.set(t.id, t);
  try {
    Ti(t);
    const n = t.authorized;
    if (!n)
      throw new h("upgrade_session_unauthorized", "sandbox upgrade key session has not been authorized");
    if (!ki(e.wrapMeta, n.wrapMeta))
      throw new h("upgrade_root_mismatch", "vault root does not match the authorized upgrade key session");
    if (e.requestId !== n.requestId)
      throw new h("upgrade_request_mismatch", "requestId does not match the authorized upgrade key challenge");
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
        ), Ti(t), i.length !== 32 || !Pe.utils.isValidSecretKey(i))
          throw new h("upgrade_self_verify_failed", "reboxed secp256k1 key material is invalid");
        const l = J(Pe.getPublicKey(i, !0));
        if (l !== r.expectedPublicKey)
          throw new h("upgrade_self_verify_failed", "reboxed secp256k1 public key mismatch");
        const u = { name: r.name, kind: "keypair", publicKey: l }, f = await Zi(i, e.vmk, u);
        Ti(t);
        const p = Yi(f, e.wrapMeta, u);
        return { name: r.name, mode: r.mode, envelope: p };
      }
      if (r.mode === "keypair-ed25519") {
        if (i = await t.keypair.openKeypairRaw(
          e.blindBox,
          e.requestId,
          r.name,
          "ed25519",
          r.expectedPublicKey
        ), Ti(t), i.length !== 32)
          throw new h("upgrade_self_verify_failed", "reboxed ed25519 key material has invalid length");
        const l = J(Kt.getPublicKey(i));
        if (l !== r.expectedPublicKey)
          throw new h("upgrade_self_verify_failed", "reboxed ed25519 public key mismatch");
        const u = { name: r.name, kind: "keypair", publicKey: l, curve: "ed25519" }, f = await Zi(i, e.vmk, u);
        Ti(t);
        const p = Yi(f, e.wrapMeta, u);
        return { name: r.name, mode: r.mode, envelope: p };
      }
      if (i = await t.keypair.openHdSeedRaw(
        e.blindBox,
        e.requestId,
        r.name,
        r.expectedAccount0
      ), Ti(t), i.length !== 64)
        throw new h("upgrade_self_verify_failed", "reboxed HD seed has invalid length");
      const a = hs(i);
      if (a[0].evm !== r.expectedAccount0.evm || a[0].bitcoin !== r.expectedAccount0.bitcoin || a[0].solana !== r.expectedAccount0.solana)
        throw new h("upgrade_self_verify_failed", "reboxed HD seed account-0 public keys mismatch");
      o = mE(i);
      const s = {
        name: r.name,
        kind: "hd-seed",
        hd: { kind: "hd-seed", profile: ra, accounts: a }
      }, c = await Zi(o, e.vmk, s);
      Ti(t);
      const d = Yi(c, e.wrapMeta, s);
      return { name: r.name, mode: r.mode, envelope: d };
    } finally {
      i?.fill(0), o?.fill(0);
    }
  } finally {
    ln(t, "upgrade key session completed");
  }
}
function S0(e) {
  if (e === void 0) {
    Si += 1, Ne && ln(Ne, "upgrade key session cancelled"), th("upgrade key session cancelled");
    return;
  }
  const t = Ne && Ne.id === e ? Ne : null, n = ua.get(e) ?? null;
  !t && !n || (Si += 1, t && ln(t, "upgrade key session cancelled"), n && n !== t && ln(n, "upgrade key session cancelled"));
}
function rC(e) {
  const t = MP.exec(e);
  t || ie(`invalid HD verification slot: ${e}`);
  const n = Number(t[1]), r = t[2];
  return r === "evm" ? { derivation: { chain: "evm", account: n }, scheme: "ecdsa-secp256k1-recoverable" } : r === "solana" ? { derivation: { chain: "solana", account: n }, scheme: "ed25519" } : r === "btc:p2pkh" ? { derivation: { chain: "bitcoin", account: n, address_type: "p2pkh" }, scheme: "ecdsa-secp256k1-der" } : r === "btc:p2wpkh" ? { derivation: { chain: "bitcoin", account: n, address_type: "p2wpkh" }, scheme: "ecdsa-secp256k1-der" } : { derivation: { chain: "bitcoin", account: n, address_type: "p2tr" }, scheme: "schnorr-secp256k1-bip341-keypath" };
}
async function iC(e) {
  const { context: t, stagedEnvelope: n, vmk: r, activeWrapMeta: i } = e, o = v0(n);
  if (o !== t.stagedEnvelopeSha256)
    throw new h("upgrade_self_verify_failed", "staged envelope digest mismatch");
  const a = k0(n, t);
  if (!ki(a.vmkWrapMeta, i))
    throw new h("upgrade_root_mismatch", "staged envelope root disagrees with freshly unlocked Passkey root");
  const s = Bn(t.name, a.recordMetadata);
  if (t.mode === "keypair-secp256k1") {
    const p = await cn(a.sealed, r, s);
    try {
      if (p.length !== 32 || !Pe.utils.isValidSecretKey(p))
        throw new h("upgrade_self_verify_failed", "reopened secp256k1 scalar is invalid");
      if (J(Pe.getPublicKey(p, !0)) !== t.expectedPublicKey)
        throw new h("upgrade_self_verify_failed", "reopened secp256k1 public key disagrees with stored key");
      const y = {};
      for (const g of t.slots) {
        g !== "local:secp256k1:ecdsa" && g !== "local:secp256k1:taproot" && ie(`unsupported secp256k1 verification slot ${g}`);
        const b = du({
          verifyChallengeId: t.verifyChallengeId,
          secretId: t.secretId,
          name: t.name,
          proofNonceHex: t.proofNonce,
          actualEnvelopeSha256Hex: o,
          slot: g
        }), v = J(ue(b)), k = g === "local:secp256k1:ecdsa" ? "ecdsa-secp256k1-recoverable" : "schnorr-secp256k1-bip341-keypath";
        y[g] = _s(p, v, k);
      }
      return { verifyChallengeId: t.verifyChallengeId, actualEnvelopeSha256: o, signatures: y };
    } finally {
      p.fill(0);
    }
  }
  if (t.mode === "keypair-ed25519") {
    const p = await cn(a.sealed, r, s);
    try {
      if (p.length !== 32)
        throw new h("upgrade_self_verify_failed", "reopened ed25519 seed has invalid length");
      if (J(Kt.getPublicKey(p)) !== t.expectedPublicKey)
        throw new h("upgrade_self_verify_failed", "reopened ed25519 public key disagrees with stored key");
      const y = {};
      for (const g of t.slots) {
        g !== "local:ed25519" && ie(`unsupported ed25519 verification slot ${g}`);
        const b = du({
          verifyChallengeId: t.verifyChallengeId,
          secretId: t.secretId,
          name: t.name,
          proofNonceHex: t.proofNonce,
          actualEnvelopeSha256Hex: o,
          slot: g
        });
        y[g] = Id(p, J(b));
      }
      return { verifyChallengeId: t.verifyChallengeId, actualEnvelopeSha256: o, signatures: y };
    } finally {
      p.fill(0);
    }
  }
  const c = t.expectedAccounts;
  if (!c)
    throw new h("upgrade_self_verify_failed", "staged envelope metadata is not an HD wallet");
  const d = ho(a.recordMetadata), l = await cn(a.sealed, r, s);
  let u;
  try {
    u = pv(l);
    const p = hs(u);
    for (let w = 0; w < Rr; w += 1) {
      const y = p[w], g = d.accounts[w], b = c[w];
      if (y.evm !== g.evm || y.bitcoin !== g.bitcoin || y.bitcoin_p2pkh !== g.bitcoin_p2pkh || y.bitcoin_p2wpkh !== g.bitcoin_p2wpkh || y.solana !== g.solana || y.evm !== b.evm || y.bitcoin !== b.bitcoin || y.bitcoin_p2pkh !== b.bitcoin_p2pkh || y.bitcoin_p2wpkh !== b.bitcoin_p2wpkh || y.solana !== b.solana)
        throw new h("upgrade_self_verify_failed", `reopened HD seed disagrees at account ${w}`);
    }
  } finally {
    l.fill(0), u?.fill(0);
  }
  xp(n);
  const f = {};
  for (const p of t.slots) {
    const { derivation: w, scheme: y } = rC(p), g = d.accounts[w.account], b = w.chain === "bitcoin" ? w.address_type : void 0, v = b === "p2pkh" ? g.bitcoin_p2pkh : b === "p2wpkh" ? g.bitcoin_p2wpkh : g[w.chain], k = {
      selection: w,
      publicKey: v,
      path: ps(w.chain, w.account, b),
      ...b && b !== "p2tr" ? { bitcoinReturnKeys: { p2pkh: g.bitcoin_p2pkh, p2wpkh: g.bitcoin_p2wpkh, p2tr: g.bitcoin } } : {}
    }, m = du({
      verifyChallengeId: t.verifyChallengeId,
      secretId: t.secretId,
      name: t.name,
      proofNonceHex: t.proofNonce,
      actualEnvelopeSha256Hex: o,
      slot: p
    });
    f[p] = await Sl(
      { sealed: a.sealed, vmk: r, context: s, identity: k },
      (x) => y === "ed25519" ? Id(x, J(m)) : _s(x, J(ue(m)), y)
    );
  }
  return { verifyChallengeId: t.verifyChallengeId, actualEnvelopeSha256: o, signatures: f };
}
function oC(e) {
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
function aC(e) {
  return {
    name: e.name,
    mode: e.mode,
    ...e.enabledAccountCount !== void 0 ? { enabledAccountCount: e.enabledAccountCount } : {},
    addresses: FP(e)
  };
}
function A0(e, t = {}) {
  return {
    title: "standardUpgrade.title",
    subtitle: { text: "" },
    confirmLabel: "standardUpgrade.confirm",
    standardUpgradeKey: oC(e),
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function E0(e, t = {}) {
  return {
    title: "standardUpgradeKey.verifyTitle",
    subtitle: "standardUpgradeKey.verifySubtitle",
    confirmLabel: "standardUpgradeKey.verifyConfirm",
    standardUpgradeKey: aC(e),
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  };
}
function lu(e, t, n) {
  const r = document.createElement("div");
  r.className = "compact-address-row";
  const i = document.createElement("span");
  i.className = "compact-address-label", Le(i, t);
  const o = document.createElement("span");
  o.className = "compact-address-value", Le(o, n), r.append(i, o), e.append(r);
}
function sC(e, t) {
  Le(e, "");
  const n = document.createElement("div");
  n.className = "compact-target";
  const r = document.createElement("div");
  r.className = "compact-secret-name", Le(r, t.name), n.append(r);
  const i = document.createElement("div");
  i.className = "compact-fields";
  const o = document.createElement("span");
  if (o.className = "compact-field-chip", he(o, t.mode === "hd-seed" ? "standardUpgradeKey.kindWallet" : "standardUpgradeKey.kindSigningKey"), i.append(o), t.mode === "hd-seed" && t.enabledAccountCount !== void 0) {
    const s = document.createElement("span");
    s.className = "compact-field-chip", he(
      s,
      t.enabledAccountCount === 1 ? "standardUpgradeKey.accountCountOne" : "standardUpgradeKey.accountCountMany",
      { count: t.enabledAccountCount }
    ), i.append(s);
  }
  n.append(i);
  const a = document.createElement("div");
  a.className = "compact-address-list", t.addresses.eth && lu(a, "ETH", t.addresses.eth), t.addresses.btc_taproot && lu(a, "BTC", t.addresses.btc_taproot), t.addresses.solana && lu(a, "SOL", t.addresses.solana), n.append(a), e.append(n);
}
const Al = "苹果「密码」", El = "Apple Passwords";
function Or(e, t) {
  if (e !== void 0) {
    if (e === null || e === "unknown") return null;
    switch (e) {
      case "apple_passwords":
        return t === "zh" ? Al : El;
      case "1password":
        return "1Password";
      case "bitwarden":
        return "Bitwarden";
      case "dashlane":
        return "Dashlane";
      case "proton_pass":
        return "Proton Pass";
      case "keepassxc":
        return "KeePassXC";
      case "google_password_manager":
        return t === "zh" ? "Google 密码管理工具" : "Google Password Manager";
      case "chrome_mac":
        return "Chrome";
      case "security_key":
        return t === "zh" ? "硬件安全密钥" : "Hardware security key";
    }
  }
}
function fa(e) {
  return typeof e != "string" || e.length === 0 ? !1 : Number.isFinite(Date.parse(e));
}
function cC(e, t) {
  return !fa(e) || !fa(t) ? !1 : new Date(e).toDateString() === new Date(t).toDateString();
}
function pf(e, t, n = Date.now()) {
  const r = new Date(e), i = n - r.getTime() > 365 * 864e5, o = t === "zh" ? "zh-CN" : "en-US", a = new Intl.DateTimeFormat(o, {
    month: "long",
    day: "numeric",
    ...i ? { year: "numeric" } : {}
  }).format(r);
  return t === "zh" ? a.replace(/\d+/g, " $& ").trim() : a;
}
function Hd(e, t) {
  const n = t === "zh" ? "zh-CN" : "en-US";
  return new Intl.DateTimeFormat(n, { hour: "numeric", minute: "2-digit" }).format(new Date(e));
}
function Nd(e, t, n) {
  if (!t) return !1;
  const r = Or(e.providerId, n), i = Or(t.providerId, n);
  return r || i || !fa(e.createdAt) || !fa(t.createdAt) ? !1 : cC(e.createdAt, t.createdAt);
}
const dC = /^(?=[A-Za-z0-9])/, lC = /(?<=[A-Za-z0-9])$/;
function so(e) {
  return e.replace(dC, " ").replace(lC, " ");
}
function hf(e, t) {
  if (!e || e.providerId === void 0)
    return t === "zh" ? Al : El;
  const n = Or(e.providerId, t);
  return n ? t === "zh" ? so(n) : n : null;
}
function Yc(e) {
  return !e || e.providerId === void 0 || e.providerId === "apple_passwords";
}
function I0(e, t, n, r = Date.now()) {
  if (!e) return t === "zh" ? "现有通行密钥" : "your existing passkey";
  const i = Or(e.providerId, t);
  if (i) return i;
  if (!fa(e.createdAt))
    return t === "zh" ? "现有通行密钥" : "your existing passkey";
  const o = pf(e.createdAt, t, r);
  return t === "zh" ? `${Nd(e, n, t) ? `${o} ${Hd(e.createdAt, t)} ` : o}建的通行密钥` : Nd(e, n, t) ? `passkey created ${o} at ${Hd(e.createdAt, t)}` : `passkey created ${o}`;
}
function P0(e, t, n, r = Date.now()) {
  if (!e) return t === "zh" ? "另一把通行密钥" : "the other passkey";
  const i = Or(e.providerId, t);
  if (i) return t === "zh" ? so(i) : i;
  const o = I0(e, t, n, r);
  return t === "zh" ? `「${o}」` : `the ${o}`;
}
function Iw(e, t, n, r = Date.now()) {
  if (!e) return t === "zh" ? "旧通行密钥" : "the old passkey";
  const i = Or(e.providerId, t);
  return i ? t === "zh" ? `存在${so(i)}里的那把` : `the passkey in ${i}` : P0(e, t, n, r);
}
function rh(e, t, n, r = Date.now()) {
  if (!e) return t === "zh" ? "另一把" : "the other passkey";
  const i = Or(e.providerId, t);
  return i ? t === "zh" ? so(i) : i : fa(e.createdAt) ? t === "zh" ? Nd(e, n, t) ? ` ${Hd(e.createdAt, t)} 那把` : so(`${pf(e.createdAt, t, r)}那把`) : Nd(e, n, t) ? `the ${Hd(e.createdAt, t)} passkey` : `the ${pf(e.createdAt, t, r)} passkey` : t === "zh" ? "另一把" : "the other passkey";
}
function co(e, t) {
  return Re(`${ne("passkeyTwoKeys.step", { step: e })} · ${t}`);
}
function C0(e, t = {}) {
  if (e.mode === "add") {
    const n = t.uiContext?.firstKey ?? (t.existingProviderId !== void 0 ? { providerId: t.existingProviderId === null ? void 0 : t.existingProviderId } : void 0);
    return {
      title: "passkeyTwoKeys.addTitle",
      subtitle: co(1, e.vaultHost),
      confirmLabel: "passkeyTwoKeys.addStep1Confirm",
      passkeyRotate: {
        stage: "two-keys-add-step1",
        vaultHost: e.vaultHost,
        ...n ? { firstKey: n } : {}
      },
      compact: !0,
      ...t.hideCancel ? { hideCancel: !0 } : {}
    };
  }
  if (e.mode === "replace") {
    const n = Aa(), r = t.twoKey ?? !!t.uiContext?.otherKey, i = t.uiContext?.targetKey, o = r ? t.uiContext?.otherKey ?? (t.existingProviderId !== void 0 ? { providerId: t.existingProviderId === null ? void 0 : t.existingProviderId } : void 0) : null, a = r ? We("passkeyTwoKeys.replaceStep1ConfirmTwo", {
      otherShort: rh(o ?? void 0, n, i)
    }) : "passkeyTwoKeys.replaceStep1ConfirmOne";
    return {
      title: "passkeyTwoKeys.replaceTitle",
      subtitle: co(1, e.vaultHost),
      confirmLabel: a,
      passkeyRotate: {
        stage: "two-keys-replace-step1",
        vaultHost: e.vaultHost,
        ...i ? { targetKey: i } : {},
        otherKey: r ? o ?? null : null,
        twoKey: r
      },
      compact: !0,
      ...t.hideCancel ? { hideCancel: !0 } : {}
    };
  }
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
function yf(e, t = {}) {
  if (t.mode === "add") {
    const n = t.uiContext?.firstKey ?? (t.existingProviderId !== void 0 ? { providerId: t.existingProviderId === null ? void 0 : t.existingProviderId } : void 0), r = t.refusal === "legacy-apple-unconfirmed" && t.confirmAttemptId !== void 0, i = t.refusal === "unknown-store-unconfirmed" && t.confirmAttemptId !== void 0, o = n?.providerId ?? t.existingProviderId, a = o == null || o === "unknown" || o === "apple_passwords";
    return {
      title: "passkeyTwoKeys.addStep2Title",
      subtitle: co(2, e),
      confirmLabel: "passkeyTwoKeys.addStep2Confirm",
      passkeyRotate: {
        stage: "two-keys-add-step2",
        vaultHost: e,
        ...n ? { firstKey: n } : {},
        ...t.phone ? { phone: !0 } : {},
        ...t.refusal ? { refusal: t.refusal } : {},
        ...t.confirmAttemptId !== void 0 ? { confirmAttemptId: t.confirmAttemptId } : {}
      },
      compact: !0,
      ...t.hideCancel ? { hideCancel: !0 } : {},
      ...r ? {
        quietConfirmHint: "passkeyTwoKeys.legacyAppleHintAdd",
        quietConfirmLabel: "passkeyTwoKeys.legacyAppleConfirmAdd",
        quietConfirmAttemptId: t.confirmAttemptId
      } : i ? {
        ...a ? { quietConfirmHint: "passkeyTwoKeys.unknownStoreHintAdd" } : {},
        quietConfirmLabel: "passkeyTwoKeys.unknownStoreConfirmAdd",
        quietConfirmAttemptId: t.confirmAttemptId
      } : {}
    };
  }
  if (t.mode === "replace") {
    const n = t.twoKey === !0, r = n ? t.uiContext?.otherKey ?? (t.existingProviderId !== void 0 ? { providerId: t.existingProviderId === null ? void 0 : t.existingProviderId } : void 0) : null, i = t.refusal === "legacy-apple-unconfirmed" && t.confirmAttemptId !== void 0, o = t.refusal === "unknown-store-unconfirmed" && t.confirmAttemptId !== void 0, a = r?.providerId ?? t.existingProviderId, s = a == null || a === "unknown" || a === "apple_passwords";
    return {
      title: "passkeyTwoKeys.replaceStep2Title",
      subtitle: co(2, e),
      confirmLabel: "passkeyTwoKeys.replaceStep2Confirm",
      passkeyRotate: {
        stage: "two-keys-replace-step2",
        vaultHost: e,
        otherKey: n ? r ?? null : null,
        twoKey: n,
        ...t.phone ? { phone: !0 } : {},
        ...t.refusal ? { refusal: t.refusal } : {},
        ...t.confirmAttemptId !== void 0 ? { confirmAttemptId: t.confirmAttemptId } : {}
      },
      compact: !0,
      ...t.hideCancel ? { hideCancel: !0 } : {},
      ...n ? { secondaryLinkLabel: "passkeyTwoKeys.replaceStep2RevokeLink" } : {},
      ...i ? {
        quietConfirmHint: "passkeyTwoKeys.legacyAppleHintReplace",
        quietConfirmLabel: "passkeyTwoKeys.legacyAppleConfirmReplace",
        quietConfirmAttemptId: t.confirmAttemptId
      } : o ? {
        ...s ? { quietConfirmHint: "passkeyTwoKeys.unknownStoreHintReplace" } : {},
        quietConfirmLabel: "passkeyTwoKeys.unknownStoreConfirmReplace",
        quietConfirmAttemptId: t.confirmAttemptId
      } : {}
    };
  }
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
function uC(e, t = {}) {
  return {
    title: "passkeyTwoKeys.revokeTitle",
    subtitle: Re(e),
    confirmLabel: "passkeyTwoKeys.revokeConfirm",
    cancelLabel: "passkeyTwoKeys.back",
    passkeyRotate: {
      stage: "two-keys-revoke",
      vaultHost: e,
      ...t.targetKey ? { targetKey: t.targetKey } : {},
      ...t.otherKey ? { otherKey: t.otherKey } : {}
    },
    compact: !0
  };
}
function wf(e, t = {}) {
  return e.mode === "add" ? {
    title: "passkeyTwoKeys.addStep3Title",
    subtitle: co(3, e.vaultHost),
    confirmLabel: "passkeyTwoKeys.step3Confirm",
    passkeyRotate: {
      stage: "two-keys-add-step3",
      vaultHost: e.vaultHost,
      ...t.newProviderId !== void 0 ? { newProviderId: t.newProviderId } : {},
      ...t.failed ? { failed: !0 } : {}
    },
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  } : e.mode === "replace" ? {
    title: "passkeyTwoKeys.addStep3Title",
    subtitle: co(3, e.vaultHost),
    confirmLabel: "passkeyTwoKeys.step3Confirm",
    passkeyRotate: {
      stage: "two-keys-replace-step3",
      vaultHost: e.vaultHost,
      ...t.failed ? { failed: !0 } : {}
    },
    compact: !0,
    ...t.hideCancel ? { hideCancel: !0 } : {}
  } : {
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
function Pw(e) {
  return {
    title: e.outcome === "unknown" ? "passkeyTwoKeys.expiredUnknownTitle" : "passkeyTwoKeys.expiredTitle",
    subtitle: Re(e.vaultHost),
    confirmLabel: "passkeyTwoKeys.close",
    hideCancel: !0,
    passkeyRotate: {
      stage: "two-keys-expired",
      vaultHost: e.vaultHost,
      outcome: e.outcome,
      flow: e.flow
    },
    compact: !0
  };
}
function T0(e) {
  const t = Aa(), n = e.failedKey.label && e.failedKey.label.length > 0 ? e.failedKey.label : I0(e.failedKey, t, e.otherKey), r = t === "en" && n.length > 0 ? n.charAt(0).toUpperCase() + n.slice(1) : n, i = e.otherKey.label && e.otherKey.label.length > 0 ? t === "zh" ? so(e.otherKey.label) : e.otherKey.label : rh(e.otherKey, t, e.failedKey);
  return {
    title: We("passkeyTwoKeys.otherKeyTitle", { failedName: r }),
    subtitle: Re(e.subject),
    confirmLabel: We("passkeyTwoKeys.otherKeyConfirm", { otherShort: i }),
    passkeyRotate: {
      stage: "two-keys-open-with-other",
      subject: e.subject,
      failedKey: e.failedKey,
      otherKey: e.otherKey
    },
    compact: !0,
    ...e.hideCancel ? { hideCancel: !0 } : {}
  };
}
function O0(e) {
  return {
    title: e.only ? "passkeyTwoKeys.noneOpenOnlyTitle" : "passkeyTwoKeys.noneOpenTitle",
    subtitle: Re(e.subject),
    confirmLabel: "passkeyTwoKeys.tryAgain",
    passkeyRotate: {
      stage: "two-keys-nothing-opens",
      subject: e.subject,
      only: e.only
    },
    compact: !0,
    ...e.hideCancel ? { hideCancel: !0 } : {}
  };
}
function fC(e, t) {
  return e === "add" || e === "replace" ? {
    title: e === "add" ? "passkeyTwoKeys.addStep2Title" : "passkeyTwoKeys.replaceStep2Title",
    subtitle: t ? co(2, t) : We("passkeyTwoKeys.step", { step: 2 }),
    status: "passkeyRotate.tap2Waiting"
  } : {
    title: "passkeyRotate.tap2Title",
    subtitle: "passkeyRotate.tap2Step",
    status: "passkeyRotate.tap2Waiting"
  };
}
function Pc(e, t, n) {
  const r = document.createElement("div");
  r.className = "compact-fact-row";
  const i = document.createElement("dt");
  i.className = "compact-fact-label", he(i, t);
  const o = document.createElement("dd");
  o.className = "raw" in n && n.mono ? "compact-fact-value compact-fact-mono" : "compact-fact-value", "raw" in n ? Le(o, n.raw) : he(o, n.key, n.params), r.append(i, o), e.append(r);
}
function Ke(e, t) {
  const n = document.createElement("p");
  return t && (n.className = t), "raw" in e ? Le(n, e.raw) : he(n, e.key, e.params), n;
}
function Cw(e, t) {
  const n = document.createElement("details");
  n.className = "pk-two-details", t && (n.open = !0);
  const r = document.createElement("summary");
  he(r, "passkeyTwoKeys.otherPlacesSummary");
  const i = document.createElement("ul"), o = document.createElement("li"), a = document.createElement("span");
  a.className = "pk-two-details-lead", he(a, "passkeyTwoKeys.otherPlacesHardwareLead");
  const s = document.createElement("span");
  he(s, "passkeyTwoKeys.otherPlacesHardwareNote"), o.append(a, s);
  const c = document.createElement("li"), d = document.createElement("span");
  d.className = "pk-two-details-lead", he(d, "passkeyTwoKeys.otherPlacesOtherLead");
  const l = document.createElement("span");
  he(l, "passkeyTwoKeys.otherPlacesOtherNote"), c.append(d, l), i.append(o, c), n.append(r, i), e.append(n);
}
function Tw(e, t, n) {
  const r = Aa(), i = hf(t, r);
  if (Yc(t)) {
    e.append(
      Ke({
        key: n ? "passkeyTwoKeys.putElsewhereApplePhone" : "passkeyTwoKeys.putElsewhereAppleDesktop"
      })
    );
    return;
  }
  if (i) {
    e.append(Ke({ key: "passkeyTwoKeys.putElsewhereOther", params: { taken: i.trimEnd() } }));
    return;
  }
  e.append(Ke({ key: "passkeyTwoKeys.putElsewhereUnknown" }));
}
function Ow(e, t, n) {
  const r = Aa(), i = Or(n.stays?.providerId, r), o = document.createElement("p");
  if (o.className = "pk-two-alert", o.setAttribute("role", "alert"), t === "held") {
    he(o, "passkeyTwoKeys.refusedHeld"), e.append(o);
    return;
  }
  if (t === "unsupported") {
    he(o, "passkeyTwoKeys.refusedUnsupported"), e.append(o), e.append(Ke({ key: "passkeyTwoKeys.refusedUnsupportedAside" }, "pk-two-aside"));
    return;
  }
  if (t === "legacy-apple-unconfirmed") {
    const s = r === "zh" ? Al : El;
    he(
      o,
      n.mode === "add" ? "passkeyTwoKeys.legacyAppleErrorAdd" : "passkeyTwoKeys.legacyAppleErrorReplace"
    ), e.append(o), e.append(Ke({ key: "passkeyTwoKeys.refusedLeftBehind", params: { place: s } }, "pk-two-aside"));
    return;
  }
  if (t === "unknown-store-unconfirmed") {
    he(
      o,
      n.mode === "add" ? "passkeyTwoKeys.unknownStoreErrorAdd" : "passkeyTwoKeys.unknownStoreErrorReplace"
    ), e.append(o), e.append(Ke({ key: "passkeyTwoKeys.refusedUnsupportedAside" }, "pk-two-aside"));
    return;
  }
  if (!i) {
    he(
      o,
      n.mode === "add" ? "passkeyTwoKeys.refusedSamePlaceNoNameAdd" : "passkeyTwoKeys.refusedSamePlaceNoNameReplace"
    ), e.append(o), e.append(Ke({ key: "passkeyTwoKeys.refusedUnsupportedAside" }, "pk-two-aside"));
    return;
  }
  const a = r === "zh" ? so(i) : i;
  he(
    o,
    n.mode === "add" ? "passkeyTwoKeys.refusedSamePlaceAdd" : "passkeyTwoKeys.refusedSamePlaceReplace",
    { taken: a }
  ), e.append(o), e.append(
    Ke({ key: "passkeyTwoKeys.refusedLeftBehind", params: { place: i } }, "pk-two-aside")
  );
}
function Rw(e, t) {
  const n = document.createElement("div");
  n.className = "pk-two-busy", n.setAttribute("role", "status");
  const r = document.createElement("span");
  r.className = "pk-two-spinner", r.setAttribute("aria-hidden", "true");
  const i = document.createElement("span");
  he(i, t), n.append(r, i), e.append(n);
}
function Ko(e, t) {
  if (Le(e, ""), t.stage === "authorize" || t.stage === "create" || t.stage === "verify") {
    const i = document.createElement("dl");
    i.className = "compact-facts", Pc(i, "passkeyRotate.vault", { raw: t.vaultHost, mono: !0 }), t.stage === "authorize" ? Pc(i, "passkeyRotate.tap1ProtectedItems", {
      key: t.protectedCount === 1 ? "passkeyRotate.tap1ProtectedCountOne" : "passkeyRotate.tap1ProtectedCountMany",
      params: { count: t.protectedCount }
    }) : t.stage === "create" ? Pc(i, "passkeyRotate.tap2OldPasskey", {
      key: "passkeyRotate.tap2OldPasskeyValue"
    }) : Pc(i, "passkeyRotate.tap3AfterVerify", {
      key: "passkeyRotate.tap3AfterVerifyValue"
    }), e.append(i);
    return;
  }
  const n = document.createElement("div");
  n.className = "pk-two-body";
  const r = Aa();
  if (t.stage === "two-keys-add-step1") {
    n.append(Ke({ key: "passkeyTwoKeys.addStep1Body" }));
    const i = hf(t.firstKey, r), o = Yc(t.firstKey);
    if (i) {
      const a = o ? r === "zh" ? " 1Password " : "1Password" : r === "zh" ? Al : El;
      n.append(Ke({ key: "passkeyTwoKeys.addStep1Separate", params: { suggested: a, taken: i } }));
    } else
      n.append(Ke({ key: "passkeyTwoKeys.addStep1SeparateUnknown" }));
    o && Cw(n, t.placesOpen), e.append(n);
    return;
  }
  if (t.stage === "two-keys-add-step2") {
    Tw(n, t.firstKey, t.phone), Yc(t.firstKey) && Cw(n, t.placesOpen), t.refusal && Ow(n, t.refusal, { mode: "add", stays: t.firstKey }), e.append(n);
    return;
  }
  if (t.stage === "two-keys-add-step3") {
    const i = Or(t.newProviderId, r);
    if (n.append(
      Ke(i ? { key: "passkeyTwoKeys.addStep3BodyPlace", params: { place: i } } : { key: "passkeyTwoKeys.addStep3Body" })
    ), t.failed) {
      const o = document.createElement("p");
      o.className = "pk-two-alert", o.setAttribute("role", "alert"), he(o, "passkeyTwoKeys.addStep3Failed"), n.append(o);
    }
    e.append(n);
    return;
  }
  if (t.stage === "two-keys-replace-step1") {
    const i = Iw(t.targetKey, r, t.otherKey);
    if (n.append(Ke({ key: "passkeyTwoKeys.replaceStep1Lead", params: { oldKey: i } }, "pk-two-lead")), t.twoKey) {
      const o = rh(t.otherKey ?? void 0, r, t.targetKey).trim();
      n.append(Ke({ key: "passkeyTwoKeys.replaceStep1BodyTwo", params: { otherShort: o } }));
    } else
      n.append(Ke({ key: "passkeyTwoKeys.replaceStep1BodyOne" }));
    n.append(Ke({ key: "passkeyTwoKeys.replaceStep1BackupNote" })), e.append(n);
    return;
  }
  if (t.stage === "two-keys-replace-step2") {
    if (!t.twoKey)
      n.append(Ke({ key: "passkeyTwoKeys.replaceStep2OnlyWhere" }));
    else {
      const i = hf(t.otherKey ?? void 0, r);
      i && !Yc(t.otherKey ?? void 0) ? n.append(Ke({ key: "passkeyTwoKeys.replaceStep2OtherWhere", params: { taken: i } })) : Tw(n, t.otherKey ?? void 0, t.phone);
    }
    t.refusal && Ow(n, t.refusal, { mode: "replace", stays: t.otherKey ?? void 0 }), e.append(n);
    return;
  }
  if (t.stage === "two-keys-revoke") {
    const i = Iw(t.targetKey, r, t.otherKey), o = P0(t.otherKey, r, t.targetKey);
    n.append(Ke({ key: "passkeyTwoKeys.revokeLead", params: { oldKey: i } }, "pk-two-lead")), n.append(Ke({ key: "passkeyTwoKeys.revokeBody", params: { otherKey: o } })), e.append(n);
    return;
  }
  if (t.stage === "two-keys-replace-step3") {
    if (n.append(Ke({ key: "passkeyTwoKeys.replaceStep3Body" })), t.failed) {
      const i = document.createElement("p");
      i.className = "pk-two-alert", i.setAttribute("role", "alert"), he(i, "passkeyTwoKeys.addStep3Failed"), n.append(i);
    }
    e.append(n);
    return;
  }
  if (t.stage === "two-keys-preparing") {
    Rw(n, "passkeyTwoKeys.preparingBusy"), e.append(n);
    return;
  }
  if (t.stage === "two-keys-reencrypting") {
    Rw(n, "passkeyTwoKeys.reencryptingBusy"), e.append(n);
    return;
  }
  if (t.stage === "two-keys-expired") {
    t.outcome === "unknown" ? n.append(
      Ke({
        key: t.flow === "add" ? "passkeyTwoKeys.expiredUnknownBodyAdd" : "passkeyTwoKeys.expiredUnknownBodyReplace"
      })
    ) : (n.append(Ke({ key: "passkeyTwoKeys.expiredBody" })), t.outcome === "unchanged-made" && n.append(Ke({ key: "passkeyTwoKeys.expiredMadeAside" }))), e.append(n);
    return;
  }
  if (t.stage === "two-keys-open-with-other") {
    n.append(Ke({ key: "passkeyTwoKeys.otherKeyBody" })), e.append(n);
    return;
  }
  n.append(Ke({ key: "passkeyTwoKeys.noneOpenBody" })), n.append(Ke({ key: "passkeyTwoKeys.noneOpenKeep" }, "pk-two-lead")), e.append(n);
}
let ih = null, oh = 0;
function pC(e) {
  ih = e;
}
function mt() {
  return Date.now() < oh;
}
function hC() {
  oh = Date.now() + 150, ih?.("ui.show");
}
function yC() {
  oh = 0, ih?.("ui.hide");
}
function wC() {
  const e = document.getElementById("page"), t = e?.querySelector(".card"), n = e?.querySelector("h1"), r = e?.querySelector(".sub"), i = e?.querySelector(".body"), o = e?.querySelector(".card-scroll"), a = e?.querySelector(".card-footer");
  if (!t || !n || !r || !i || !o || !a)
    throw new Error("sandbox UI is unavailable");
  return {
    card: t,
    title: n,
    subtitle: r,
    body: i,
    scroll: o,
    footer: a
  };
}
function R0(e) {
  e.querySelectorAll(".dynamic").forEach((t) => t.remove());
}
function Re(e) {
  return { text: e };
}
function We(e, t) {
  return { key: e, params: t };
}
function ae(e, t) {
  if (typeof t == "string") {
    he(e, t);
    return;
  }
  if ("text" in t) {
    Le(e, t.text);
    return;
  }
  he(e, t.key, t.params);
}
function bn(e, t, n) {
  const r = wC();
  return document.body.classList.add("interactive"), document.body.classList.remove("confirming"), document.body.classList.remove("compact-confirm"), hC(), r.card.classList.remove("confirm-card"), r.card.classList.remove("compact-card"), ae(r.title, e), ae(r.subtitle, t), n ? ae(r.body, n) : Le(r.body, ""), R0(r.card), r;
}
function Il() {
  document.body.classList.remove("interactive"), document.body.classList.remove("confirming"), document.body.classList.remove("compact-confirm");
  const e = document.getElementById("page")?.querySelector(".card");
  e && (e.classList.remove("confirm-card"), e.classList.remove("compact-card"), R0(e)), yC();
}
function ge(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic"), (e.querySelector(".card-scroll") ?? e).append(t);
}
function Bw(e, t) {
  t instanceof HTMLElement && t.classList.add("dynamic");
  const n = e.querySelector(".card-footer");
  if (!n) throw new Error("sandbox confirmation footer is unavailable");
  n.append(t);
}
function gC(e) {
  const t = document.createElement("div");
  if (t.className = "detail-value", e.variant === "chips") {
    t.classList.add("detail-chips");
    for (const r of e.values) {
      const i = document.createElement("span");
      i.className = `detail-chip${e.tone === "warning" ? " detail-chip-warning" : ""}`, ae(i, r), t.append(i);
    }
    return t;
  }
  const n = document.createElement(e.variant === "command" ? "code" : "span");
  return n.className = e.variant === "command" ? "detail-command" : e.variant === "mono" ? "detail-mono" : "detail-text", ae(n, e.value), e.variant === "mono" && (n.title = n.textContent ?? ""), t.append(n), t;
}
function B0(e) {
  const t = document.createElement("div");
  t.className = "confirmation-details";
  for (const n of e.rows) {
    const r = document.createElement("div");
    r.className = "detail-row";
    const i = document.createElement("span");
    i.className = "detail-label", ae(i, n.label), r.append(i, gC(n)), t.append(r);
  }
  return t;
}
function mC(e, t, n) {
  if (Le(e, ""), e.append(B0(t)), n) {
    const r = document.createElement("p");
    r.className = "confirmation-note", ae(r, n), e.append(r);
  }
}
function It(e) {
  const t = document.createElement("button");
  return t.type = "button", t.className = "action dynamic", ae(t, e), t;
}
function Md(e = Re("")) {
  const t = document.createElement("p");
  return t.className = "setup-status dynamic", ae(t, e), t;
}
let Cc = null;
const gf = /* @__PURE__ */ new Set();
function bC(e) {
  return gf.add(e), () => gf.delete(e);
}
function K0() {
  return new Error("operation-superseded");
}
function vC(e) {
  const t = e.reason;
  return t instanceof Error ? t : K0();
}
function Ct(e, t = {}) {
  for (const r of gf) r(t);
  Cc?.abort(K0());
  const n = new AbortController();
  return Cc = n, Promise.resolve().then(() => e(n.signal)).finally(() => {
    Cc === n && (Cc = null);
  });
}
function Ze(e, t, n, r) {
  const i = bn(e.title, e.subtitle, e.review ? void 0 : e.body);
  document.body.classList.add("confirming"), i.card.classList.add("confirm-card"), e.compact && (document.body.classList.add("compact-confirm"), i.card.classList.add("compact-card")), e.standardReveal ? lP(i.body, e.standardReveal) : e.standardUpgrade ? uP(i.body, e.standardUpgrade) : e.standardUpgradeKey ? sC(i.body, e.standardUpgradeKey) : e.passkeyRotate ? Ko(i.body, e.passkeyRotate) : e.policyDowngrade ? tP(i.body, e.policyDowngrade) : e.review ? sP(i.body, e.review, {
    session: e.reviewSession,
    rows: e.details && B0(e.details)
  }) : e.details && mC(i.body, e.details, e.body);
  const o = It(e.confirmLabel), a = e.hideCancel ? null : It("common.cancel");
  return a && (a.classList.add("secondary"), Bw(i.card, a)), Bw(i.card, o), o.disabled = !0, new Promise((s, c) => {
    let d = !1, l;
    const u = setTimeout(() => {
      try {
        l = n?.(i.card);
      } catch (g) {
        w(() => c(g));
        return;
      }
      (l?.ready ?? Promise.resolve()).then(
        () => {
          !d && !t.aborted && (o.disabled = !1);
        },
        (g) => w(() => c(g))
      );
    }, 500), f = () => {
      w(() => c(vC(t)));
    }, p = (y) => {
      y.key === "Escape" && w(() => c(new Error("operation-cancelled")));
    }, w = (y) => {
      d || (d = !0, clearTimeout(u), l?.dispose(), t.removeEventListener("abort", f), e.hideCancel && typeof window < "u" && typeof window.removeEventListener == "function" && window.removeEventListener("keydown", p), Il(), y());
    };
    if (t.aborted) {
      f();
      return;
    }
    t.addEventListener("abort", f, { once: !0 }), e.hideCancel && typeof window < "u" && typeof window.addEventListener == "function" && window.addEventListener("keydown", p), o.addEventListener("click", () => {
      if (o.disabled) return;
      o.disabled = !0, a && (a.disabled = !0);
      let y;
      try {
        l?.assertCurrent(), y = r ? r() : Promise.resolve();
      } catch (g) {
        w(() => c(g));
        return;
      }
      y.then(
        () => w(s),
        (g) => w(() => c(g))
      );
    }), a?.addEventListener(
      "click",
      () => {
        w(() => c(new Error("operation-cancelled")));
      },
      { once: !0 }
    );
  });
}
function Dd(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function kC(e) {
  return new Promise((t, n) => {
    const r = () => n(Dd(e));
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function uu(e) {
  if (e?.aborted) throw Dd(e);
}
async function mf(e) {
  const t = Np(e.wrapMeta), n = ui(t.wrapMeta);
  let r;
  try {
    const i = await Promise.race([
      da(n, e.currentRpId, e.abortSignal, e.preferredCredentialId).then(
        (o) => {
          if (e.abortSignal?.aborted)
            throw o.prfOutput.fill(0), Dd(e.abortSignal);
          return o;
        },
        (o) => {
          throw e.abortSignal?.aborted ? Dd(e.abortSignal) : o;
        }
      ),
      ...e.abortSignal ? [kC(e.abortSignal)] : []
    ]);
    return r = i.prfOutput, await Fs({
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
async function Fs(e) {
  const t = Np(e.wrapMeta);
  let n;
  try {
    uu(e.abortSignal);
    const r = await ks(t.wrapMeta, {
      kind: "passkey",
      prfOutput: e.assertion.prfOutput,
      prfSalt: e.assertion.prfSalt,
      ...e.assertion.credentialId ? { credentialId: e.assertion.credentialId } : {},
      ...e.assertion.uv !== void 0 ? { uv: e.assertion.uv } : {},
      ...e.assertion.authFlags ? { authFlags: e.assertion.authFlags } : {}
    });
    n = r.vmk, uu(e.abortSignal);
    const i = await DE(n, t.wrapMeta).catch(() => {
    });
    uu(e.abortSignal);
    const o = Vv({
      vmk: n,
      wrapMeta: t.wrapMeta,
      freshSetup: !1,
      scopeId: t.scopeId,
      ...e.policy ? { policy: e.policy } : {},
      ...e.onCommitted ? { onCommitted: e.onCommitted } : {}
    });
    return n = void 0, {
      state: o.state,
      rpId: e.currentRpId,
      expiresAt: o.expiresAt,
      copyIndex: r.copyIndex,
      ...r.credentialId ? { credentialId: r.credentialId } : {},
      otherCopyCorrupt: r.otherCopyCorrupt,
      ...i ?? {}
    };
  } finally {
    e.assertion.prfOutput.fill(0), n?.fill(0);
  }
}
function xC(e) {
  if (typeof e != "object" || e === null)
    throw new h("invalid_payload", "request payload must be an object");
  return e;
}
function _C(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new h("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function Kw(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new h("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function SC(e) {
  const t = xC(e), n = t.kind === "keypair" ? "keypair" : t.kind === "static" ? "static" : null;
  if (!n) throw new h("invalid_payload", "kind must be static or keypair");
  const r = Kw(t.name, "name");
  if (t.rootMetadata !== void 0) throw new h("invalid_payload", "seal cannot set vault root metadata");
  const i = _C(t.wrapMeta, "wrapMeta");
  if (n === "static") {
    if (t.curve !== void 0) throw new h("invalid_payload", "static seal cannot carry a curve");
    if (t.inputMode !== "parent-value")
      throw new h("invalid_payload", "static seal inputMode must be parent-value");
    return {
      name: r,
      kind: "static",
      inputMode: "parent-value",
      value: Kw(t.value, "value"),
      wrapMeta: i
    };
  }
  if (t.inputMode !== void 0)
    throw new h("invalid_payload", "keypair seal is generate-only and does not accept inputMode");
  if (t.value !== void 0)
    throw new h("invalid_payload", "keypair seal cannot accept parent-provided private key material");
  let o;
  try {
    o = Br(t.curve);
  } catch {
    throw new h("invalid_payload", "unsupported signing curve");
  }
  return {
    name: r,
    kind: "keypair",
    ...t.curve !== void 0 ? { curve: o } : {},
    wrapMeta: i
  };
}
const AC = "1.2.3";
let gn = class bf extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof bf ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof bf && n.cause.docsPath || n.docsPath, o = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...i ? [`Docs: https://abitype.dev${i}`] : [],
      ...r ? [`Details: ${r}`] : [],
      `Version: abitype@${AC}`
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
function Kr(e, t) {
  return e.exec(t)?.groups;
}
const $0 = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, U0 = /^u?int(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/, L0 = /^\(.+?\).*?$/, $w = /^tuple(?<array>(\[(\d*)\])*)$/;
function vf(e) {
  let t = e.type;
  if ($w.test(e.type) && "components" in e) {
    t = "(";
    const n = e.components.length;
    for (let i = 0; i < n; i++) {
      const o = e.components[i];
      t += vf(o), i < n - 1 && (t += ", ");
    }
    const r = Kr($w, e.type);
    return t += `)${r?.array || ""}`, vf({
      ...e,
      type: t
    });
  }
  return "indexed" in e && e.indexed && (t = `${t} indexed`), e.name ? `${t} ${e.name}` : t;
}
function $a(e) {
  let t = "";
  const n = e.length;
  for (let r = 0; r < n; r++) {
    const i = e[r];
    t += vf(i), r !== n - 1 && (t += ", ");
  }
  return t;
}
function EC(e) {
  return e.type === "function" ? `function ${e.name}(${$a(e.inputs)})${e.stateMutability && e.stateMutability !== "nonpayable" ? ` ${e.stateMutability}` : ""}${e.outputs?.length ? ` returns (${$a(e.outputs)})` : ""}` : e.type === "event" ? `event ${e.name}(${$a(e.inputs)})` : e.type === "error" ? `error ${e.name}(${$a(e.inputs)})` : e.type === "constructor" ? `constructor(${$a(e.inputs)})${e.stateMutability === "payable" ? " payable" : ""}` : e.type === "fallback" ? `fallback() external${e.stateMutability === "payable" ? " payable" : ""}` : "receive() external payable";
}
const z0 = /^error (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function IC(e) {
  return z0.test(e);
}
function PC(e) {
  return Kr(z0, e);
}
const H0 = /^event (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)$/;
function CC(e) {
  return H0.test(e);
}
function TC(e) {
  return Kr(H0, e);
}
const N0 = /^function (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*)\((?<parameters>.*?)\)(?: (?<scope>external|public{1}))?(?: (?<stateMutability>pure|view|nonpayable|payable{1}))?(?: returns\s?\((?<returns>.*?)\))?$/;
function OC(e) {
  return N0.test(e);
}
function RC(e) {
  return Kr(N0, e);
}
const M0 = /^struct (?<name>[a-zA-Z$_][a-zA-Z0-9$_]*) \{(?<properties>.*?)\}$/;
function D0(e) {
  return M0.test(e);
}
function BC(e) {
  return Kr(M0, e);
}
const F0 = /^constructor\((?<parameters>.*?)\)(?:\s(?<stateMutability>payable{1}))?$/;
function KC(e) {
  return F0.test(e);
}
function $C(e) {
  return Kr(F0, e);
}
const j0 = /^fallback\(\) external(?:\s(?<stateMutability>payable{1}))?$/;
function UC(e) {
  return j0.test(e);
}
function LC(e) {
  return Kr(j0, e);
}
const zC = /^receive\(\) external payable$/;
function HC(e) {
  return zC.test(e);
}
const NC = /* @__PURE__ */ new Set(["indexed"]), kf = /* @__PURE__ */ new Set([
  "calldata",
  "memory",
  "storage"
]);
class MC extends gn {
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
class DC extends gn {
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
class FC extends gn {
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
class jC extends gn {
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
class VC extends gn {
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
class WC extends gn {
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
class qC extends gn {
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
class Ia extends gn {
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
class GC extends gn {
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
class ZC extends gn {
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
class YC extends gn {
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
class XC extends gn {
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
function JC(e, t, n) {
  let r = "";
  if (n)
    for (const i of Object.entries(n)) {
      if (!i)
        continue;
      let o = "";
      for (const a of i[1])
        o += `[${a.type}${a.name ? `:${a.name}` : ""}]`;
      r += `(${i[0]}{${o}})`;
    }
  return t ? `${t}:${e}${r}` : `${e}${r}`;
}
const fu = /* @__PURE__ */ new Map([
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
function QC(e, t = {}) {
  if (OC(e))
    return eT(e, t);
  if (CC(e))
    return tT(e, t);
  if (IC(e))
    return nT(e, t);
  if (KC(e))
    return rT(e, t);
  if (UC(e))
    return iT(e);
  if (HC(e))
    return {
      type: "receive",
      stateMutability: "payable"
    };
  throw new GC({ signature: e });
}
function eT(e, t = {}) {
  const n = RC(e);
  if (!n)
    throw new Ia({ signature: e, type: "function" });
  const r = Sn(n.parameters), i = [], o = r.length;
  for (let s = 0; s < o; s++)
    i.push(lo(r[s], {
      modifiers: kf,
      structs: t,
      type: "function"
    }));
  const a = [];
  if (n.returns) {
    const s = Sn(n.returns), c = s.length;
    for (let d = 0; d < c; d++)
      a.push(lo(s[d], {
        modifiers: kf,
        structs: t,
        type: "function"
      }));
  }
  return {
    name: n.name,
    type: "function",
    stateMutability: n.stateMutability ?? "nonpayable",
    inputs: i,
    outputs: a
  };
}
function tT(e, t = {}) {
  const n = TC(e);
  if (!n)
    throw new Ia({ signature: e, type: "event" });
  const r = Sn(n.parameters), i = [], o = r.length;
  for (let a = 0; a < o; a++)
    i.push(lo(r[a], {
      modifiers: NC,
      structs: t,
      type: "event"
    }));
  return { name: n.name, type: "event", inputs: i };
}
function nT(e, t = {}) {
  const n = PC(e);
  if (!n)
    throw new Ia({ signature: e, type: "error" });
  const r = Sn(n.parameters), i = [], o = r.length;
  for (let a = 0; a < o; a++)
    i.push(lo(r[a], { structs: t, type: "error" }));
  return { name: n.name, type: "error", inputs: i };
}
function rT(e, t = {}) {
  const n = $C(e);
  if (!n)
    throw new Ia({ signature: e, type: "constructor" });
  const r = Sn(n.parameters), i = [], o = r.length;
  for (let a = 0; a < o; a++)
    i.push(lo(r[a], { structs: t, type: "constructor" }));
  return {
    type: "constructor",
    stateMutability: n.stateMutability ?? "nonpayable",
    inputs: i
  };
}
function iT(e) {
  const t = LC(e);
  if (!t)
    throw new Ia({ signature: e, type: "fallback" });
  return {
    type: "fallback",
    stateMutability: t.stateMutability ?? "nonpayable"
  };
}
const oT = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*(?:\spayable)?)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, aT = /^\((?<type>.+?)\)(?<array>(?:\[\d*?\])+?)?(?:\s(?<modifier>calldata|indexed|memory|storage{1}))?(?:\s(?<name>[a-zA-Z$_][a-zA-Z0-9$_]*))?$/, sT = /^u?int$/;
function lo(e, t) {
  const n = JC(e, t?.type, t?.structs);
  if (fu.has(n))
    return fu.get(n);
  const r = L0.test(e), i = Kr(r ? aT : oT, e);
  if (!i)
    throw new FC({ param: e });
  if (i.name && dT(i.name))
    throw new jC({ param: e, name: i.name });
  const o = i.name ? { name: i.name } : {}, a = i.modifier === "indexed" ? { indexed: !0 } : {}, s = t?.structs ?? {};
  let c, d = {};
  if (r) {
    c = "tuple";
    const u = Sn(i.type), f = [], p = u.length;
    for (let w = 0; w < p; w++)
      f.push(lo(u[w], { structs: s }));
    d = { components: f };
  } else if (i.type in s)
    c = "tuple", d = { components: s[i.type] };
  else if (sT.test(i.type))
    c = `${i.type}256`;
  else if (i.type === "address payable")
    c = "address";
  else if (c = i.type, t?.type !== "struct" && !V0(c))
    throw new DC({ type: c });
  if (i.modifier) {
    if (!t?.modifiers?.has?.(i.modifier))
      throw new VC({
        param: e,
        type: t?.type,
        modifier: i.modifier
      });
    if (kf.has(i.modifier) && !lT(c, !!i.array))
      throw new WC({
        param: e,
        type: t?.type,
        modifier: i.modifier
      });
  }
  const l = {
    type: `${c}${i.array ?? ""}`,
    ...o,
    ...a,
    ...d
  };
  return fu.set(n, l), l;
}
function Sn(e, t = [], n = "", r = 0) {
  const i = e.trim().length;
  for (let o = 0; o < i; o++) {
    const a = e[o], s = e.slice(o + 1);
    switch (a) {
      case ",":
        return r === 0 ? Sn(s, [...t, n.trim()]) : Sn(s, t, `${n}${a}`, r);
      case "(":
        return Sn(s, t, `${n}${a}`, r + 1);
      case ")":
        return Sn(s, t, `${n}${a}`, r - 1);
      default:
        return Sn(s, t, `${n}${a}`, r);
    }
  }
  if (n === "")
    return t;
  if (r !== 0)
    throw new XC({ current: n, depth: r });
  return t.push(n.trim()), t;
}
function V0(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || $0.test(e) || U0.test(e);
}
const cT = /^(?:after|alias|anonymous|apply|auto|byte|calldata|case|catch|constant|copyof|default|defined|error|event|external|false|final|function|immutable|implements|in|indexed|inline|internal|let|mapping|match|memory|mutable|null|of|override|partial|private|promise|public|pure|reference|relocatable|return|returns|sizeof|static|storage|struct|super|supports|switch|this|true|try|typedef|typeof|var|view|virtual)$/;
function dT(e) {
  return e === "address" || e === "bool" || e === "function" || e === "string" || e === "tuple" || $0.test(e) || U0.test(e) || cT.test(e);
}
function lT(e, t) {
  return t || e === "bytes" || e === "string" || e === "tuple";
}
function uT(e) {
  const t = {}, n = e.length;
  for (let a = 0; a < n; a++) {
    const s = e[a];
    if (!D0(s))
      continue;
    const c = BC(s);
    if (!c)
      throw new Ia({ signature: s, type: "struct" });
    const d = c.properties.split(";"), l = [], u = d.length;
    for (let f = 0; f < u; f++) {
      const w = d[f].trim();
      if (!w)
        continue;
      const y = lo(w, {
        type: "struct"
      });
      l.push(y);
    }
    if (!l.length)
      throw new ZC({ signature: s });
    t[c.name] = l;
  }
  const r = {}, i = Object.entries(t), o = i.length;
  for (let a = 0; a < o; a++) {
    const [s, c] = i[a];
    r[s] = W0(c, t);
  }
  return r;
}
const fT = /^(?<type>[a-zA-Z$_][a-zA-Z0-9$_]*)(?<array>(?:\[\d*?\])+?)?$/;
function W0(e = [], t = {}, n = /* @__PURE__ */ new Set()) {
  const r = [], i = e.length;
  for (let o = 0; o < i; o++) {
    const a = e[o];
    if (L0.test(a.type))
      r.push(a);
    else {
      const c = Kr(fT, a.type);
      if (!c?.type)
        throw new qC({ abiParameter: a });
      const { array: d, type: l } = c;
      if (l in t) {
        if (n.has(l))
          throw new YC({ type: l });
        r.push({
          ...a,
          type: `tuple${d ?? ""}`,
          components: W0(t[l], t, /* @__PURE__ */ new Set([...n, l]))
        });
      } else if (V0(l))
        r.push(a);
      else
        throw new MC({ type: l });
    }
  }
  return r;
}
function pT(e) {
  const t = uT(e), n = [], r = e.length;
  for (let i = 0; i < r; i++) {
    const o = e[i];
    D0(o) || n.push(QC(o, t));
  }
  return n;
}
function q0(e, { includeName: t = !1 } = {}) {
  return e ? e.map((n) => hT(n, { includeName: t })).join(t ? ", " : ",") : "";
}
function hT(e, { includeName: t }) {
  return e.type.startsWith("tuple") ? `(${q0(e.components, { includeName: t })})${e.type.slice(5)}` : e.type + (t && e.name ? ` ${e.name}` : "");
}
function js(e, { strict: t = !0 } = {}) {
  return !e || typeof e != "string" ? !1 : t ? /^0x[0-9a-fA-F]*$/.test(e) : e.startsWith("0x");
}
function at(e) {
  return js(e, { strict: !1 }) ? Math.ceil((e.length - 2) / 2) : e.length;
}
const G0 = "2.54.6";
let pu = {
  getDocsUrl: ({ docsBaseUrl: e, docsPath: t = "", docsSlug: n }) => t ? `${e ?? "https://viem.sh"}${t}${n ? `#${n}` : ""}` : void 0,
  version: `viem@${G0}`
};
class we extends Error {
  constructor(t, n = {}) {
    const r = n.cause instanceof we ? n.cause.details : n.cause?.message ? n.cause.message : n.details, i = n.cause instanceof we && n.cause.docsPath || n.docsPath, o = pu.getDocsUrl?.({ ...n, docsPath: i }), a = [
      t || "An error occurred.",
      "",
      ...n.metaMessages ? [...n.metaMessages, ""] : [],
      ...o ? [`Docs: ${o}`] : [],
      ...r ? [`Details: ${r}`] : [],
      ...pu.version ? [`Version: ${pu.version}`] : []
    ].join(`
`);
    super(a, n.cause ? { cause: n.cause } : void 0), Object.defineProperty(this, "details", {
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
    }), this.details = r, this.docsPath = i, this.metaMessages = n.metaMessages, this.name = n.name ?? this.name, this.shortMessage = t, this.version = G0;
  }
  walk(t) {
    return Z0(this, t);
  }
}
function Z0(e, t) {
  return t?.(e) ? e : e && typeof e == "object" && "cause" in e && e.cause !== void 0 ? Z0(e.cause, t) : t ? null : e;
}
class yT extends we {
  constructor({ data: t, params: n, size: r }) {
    super([`Data size of ${r} bytes is too small for given parameters.`].join(`
`), {
      metaMessages: [
        `Params: (${q0(n, { includeName: !0 })})`,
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
class wT extends we {
  constructor({ cause: t } = {}) {
    super('Cannot decode zero data ("0x") with ABI parameters.', {
      name: "AbiDecodingZeroDataError",
      cause: t
    });
  }
}
class gT extends we {
  constructor({ expectedLength: t, givenLength: n, type: r }) {
    super([
      `ABI encoding array length mismatch for type ${r}.`,
      `Expected length: ${t}`,
      `Given length: ${n}`
    ].join(`
`), { name: "AbiEncodingArrayLengthMismatchError" });
  }
}
class mT extends we {
  constructor({ expectedSize: t, value: n }) {
    super(`Size of bytes "${n}" (bytes${at(n)}) does not match expected size (bytes${t}).`, { name: "AbiEncodingBytesSizeMismatchError" });
  }
}
class bT extends we {
  constructor({ expectedLength: t, givenLength: n }) {
    super([
      "ABI encoding params/values length mismatch.",
      `Expected length (params): ${t}`,
      `Given length (values): ${n}`
    ].join(`
`), { name: "AbiEncodingLengthMismatchError" });
  }
}
class vT extends we {
  constructor({ expectedSize: t, givenSize: n }) {
    super(`Expected bytes${t}, got bytes${n}.`, {
      name: "BytesSizeMismatchError"
    });
  }
}
class kT extends we {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid encoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiEncodingType" });
  }
}
class xT extends we {
  constructor(t, { docsPath: n }) {
    super([
      `Type "${t}" is not a valid decoding type.`,
      "Please provide a valid ABI type."
    ].join(`
`), { docsPath: n, name: "InvalidAbiDecodingType" });
  }
}
class _T extends we {
  constructor(t) {
    super([`Value "${t}" is not a valid array.`].join(`
`), {
      name: "InvalidArrayError"
    });
  }
}
class Y0 extends we {
  constructor({ offset: t, position: n, size: r }) {
    super(`Slice ${n === "start" ? "starting" : "ending"} at offset "${t}" is out-of-bounds (size: ${r}).`, { name: "SliceOffsetOutOfBoundsError" });
  }
}
class X0 extends we {
  constructor({ size: t, targetSize: n, type: r }) {
    super(`${r.charAt(0).toUpperCase()}${r.slice(1).toLowerCase()} size (${t}) exceeds padding size (${n}).`, { name: "SizeExceedsPaddingSizeError" });
  }
}
function Pa(e, { dir: t, size: n = 32 } = {}) {
  return typeof e == "string" ? yi(e, { dir: t, size: n }) : ST(e, { dir: t, size: n });
}
function yi(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  const r = e.replace("0x", "");
  if (r.length > n * 2)
    throw new X0({
      size: Math.ceil(r.length / 2),
      targetSize: n,
      type: "hex"
    });
  return `0x${r[t === "right" ? "padEnd" : "padStart"](n * 2, "0")}`;
}
function ST(e, { dir: t, size: n = 32 } = {}) {
  if (n === null)
    return e;
  if (e.length > n)
    throw new X0({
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
class ah extends we {
  constructor({ max: t, min: n, signed: r, size: i, value: o }) {
    super(`Number "${o}" is not in safe ${i ? `${i * 8}-bit ${r ? "signed" : "unsigned"} ` : ""}integer range ${t ? `(${n} to ${t})` : `(above ${n})`}`, { name: "IntegerOutOfRangeError" });
  }
}
class AT extends we {
  constructor(t) {
    super(`Bytes value "${t}" is not a valid boolean. The bytes array must contain a single byte of either a 0 or 1 value.`, {
      name: "InvalidBytesBooleanError"
    });
  }
}
class ET extends we {
  constructor({ givenSize: t, maxSize: n }) {
    super(`Size cannot exceed ${n} bytes. Given size: ${t} bytes.`, { name: "SizeOverflowError" });
  }
}
function Ps(e, { dir: t = "left" } = {}) {
  let n = typeof e == "string" ? e.replace("0x", "") : e, r = 0;
  for (let i = 0; i < n.length - 1 && n[t === "left" ? i : n.length - i - 1].toString() === "0"; i++)
    r++;
  return n = t === "left" ? n.slice(r) : n.slice(0, n.length - r), typeof e == "string" ? (n.length === 1 && t === "right" && (n = `${n}0`), `0x${n.length % 2 === 1 ? `0${n}` : n}`) : n;
}
function ar(e, { size: t }) {
  if (at(e) > t)
    throw new ET({
      givenSize: at(e),
      maxSize: t
    });
}
function J0(e, t = {}) {
  const { signed: n } = t;
  t.size && ar(e, { size: t.size });
  const r = BigInt(e);
  if (!n)
    return r;
  const i = (e.length - 2) / 2, o = (1n << BigInt(i) * 8n - 1n) - 1n;
  return r <= o ? r : r - BigInt(`0x${"f".padStart(i * 2, "f")}`) - 1n;
}
function sh(e, t = {}) {
  const n = J0(e, t), r = Number(n);
  if (!Number.isSafeInteger(r))
    throw new ah({
      max: `${Number.MAX_SAFE_INTEGER}`,
      min: `${Number.MIN_SAFE_INTEGER}`,
      signed: t.signed,
      size: t.size,
      value: `${n}n`
    });
  return r;
}
const IT = /* @__PURE__ */ Array.from({ length: 256 }, (e, t) => t.toString(16).padStart(2, "0"));
function Cs(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? ye(e, t) : typeof e == "string" ? ek(e, t) : typeof e == "boolean" ? Q0(e, t) : Ft(e, t);
}
function Q0(e, t = {}) {
  const n = `0x${Number(e)}`;
  return typeof t.size == "number" ? (ar(n, { size: t.size }), Pa(n, { size: t.size })) : n;
}
function Ft(e, t = {}) {
  let n = "";
  for (let i = 0; i < e.length; i++)
    n += IT[e[i]];
  const r = `0x${n}`;
  return typeof t.size == "number" ? (ar(r, { size: t.size }), Pa(r, { dir: "right", size: t.size })) : r;
}
function ye(e, t = {}) {
  const { signed: n, size: r } = t, i = BigInt(e);
  let o;
  r ? n ? o = (1n << BigInt(r) * 8n - 1n) - 1n : o = 2n ** (BigInt(r) * 8n) - 1n : typeof e == "number" && (o = BigInt(Number.MAX_SAFE_INTEGER));
  const a = typeof o == "bigint" && n ? -o - 1n : 0;
  if (o && i > o || i < a) {
    const c = typeof e == "bigint" ? "n" : "";
    throw new ah({
      max: o ? `${o}${c}` : void 0,
      min: `${a}${c}`,
      signed: n,
      size: r,
      value: `${e}${c}`
    });
  }
  const s = `0x${(n && i < 0 ? (1n << BigInt(r * 8)) + BigInt(i) : i).toString(16)}`;
  return r ? Pa(s, { size: r }) : s;
}
const PT = /* @__PURE__ */ new TextEncoder();
function ek(e, t = {}) {
  const n = PT.encode(e);
  return Ft(n, t);
}
const CT = /* @__PURE__ */ new TextEncoder();
function ch(e, t = {}) {
  return typeof e == "number" || typeof e == "bigint" ? OT(e, t) : typeof e == "boolean" ? TT(e, t) : js(e) ? Ai(e, t) : tk(e, t);
}
function TT(e, t = {}) {
  const n = new Uint8Array(1);
  return n[0] = Number(e), typeof t.size == "number" ? (ar(n, { size: t.size }), Pa(n, { size: t.size })) : n;
}
const yr = {
  zero: 48,
  nine: 57,
  A: 65,
  F: 70,
  a: 97,
  f: 102
};
function Uw(e) {
  if (e >= yr.zero && e <= yr.nine)
    return e - yr.zero;
  if (e >= yr.A && e <= yr.F)
    return e - (yr.A - 10);
  if (e >= yr.a && e <= yr.f)
    return e - (yr.a - 10);
}
function Ai(e, t = {}) {
  let n = e;
  t.size && (ar(n, { size: t.size }), n = Pa(n, { dir: "right", size: t.size }));
  let r = n.slice(2);
  r.length % 2 && (r = `0${r}`);
  const i = r.length / 2, o = new Uint8Array(i);
  for (let a = 0, s = 0; a < i; a++) {
    const c = Uw(r.charCodeAt(s++)), d = Uw(r.charCodeAt(s++));
    if (c === void 0 || d === void 0)
      throw new we(`Invalid byte sequence ("${r[s - 2]}${r[s - 1]}" in "${r}").`);
    o[a] = c * 16 + d;
  }
  return o;
}
function OT(e, t) {
  const n = ye(e, t);
  return Ai(n);
}
function tk(e, t = {}) {
  const n = CT.encode(e);
  return typeof t.size == "number" ? (ar(n, { size: t.size }), Pa(n, { dir: "right", size: t.size })) : n;
}
const Tc = /* @__PURE__ */ BigInt(2 ** 32 - 1), Lw = /* @__PURE__ */ BigInt(32);
function RT(e, t = !1) {
  return t ? { h: Number(e & Tc), l: Number(e >> Lw & Tc) } : { h: Number(e >> Lw & Tc) | 0, l: Number(e & Tc) | 0 };
}
function BT(e, t = !1) {
  const n = e.length;
  let r = new Uint32Array(n), i = new Uint32Array(n);
  for (let o = 0; o < n; o++) {
    const { h: a, l: s } = RT(e[o], t);
    [r[o], i[o]] = [a, s];
  }
  return [r, i];
}
const KT = (e, t, n) => e << n | t >>> 32 - n, $T = (e, t, n) => t << n | e >>> 32 - n, UT = (e, t, n) => t << n - 32 | e >>> 64 - n, LT = (e, t, n) => e << n - 32 | t >>> 64 - n;
/*! noble-hashes - MIT License (c) 2022 Paul Miller (paulmillr.com) */
function zT(e) {
  return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function zw(e) {
  if (!Number.isSafeInteger(e) || e < 0)
    throw new Error("positive integer expected, got " + e);
}
function Ts(e, ...t) {
  if (!zT(e))
    throw new Error("Uint8Array expected");
  if (t.length > 0 && !t.includes(e.length))
    throw new Error("Uint8Array expected of length " + t + ", got length=" + e.length);
}
function Fd(e, t = !0) {
  if (e.destroyed)
    throw new Error("Hash instance has been destroyed");
  if (t && e.finished)
    throw new Error("Hash#digest() has already been called");
}
function nk(e, t) {
  Ts(e);
  const n = t.outputLen;
  if (e.length < n)
    throw new Error("digestInto() expects output buffer of length at least " + n);
}
function HT(e) {
  return new Uint32Array(e.buffer, e.byteOffset, Math.floor(e.byteLength / 4));
}
function Os(...e) {
  for (let t = 0; t < e.length; t++)
    e[t].fill(0);
}
function hu(e) {
  return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function zn(e, t) {
  return e << 32 - t | e >>> t;
}
const NT = new Uint8Array(new Uint32Array([287454020]).buffer)[0] === 68;
function MT(e) {
  return e << 24 & 4278190080 | e << 8 & 16711680 | e >>> 8 & 65280 | e >>> 24 & 255;
}
function DT(e) {
  for (let t = 0; t < e.length; t++)
    e[t] = MT(e[t]);
  return e;
}
const Hw = NT ? (e) => e : DT;
function FT(e) {
  if (typeof e != "string")
    throw new Error("string expected");
  return new Uint8Array(new TextEncoder().encode(e));
}
function dh(e) {
  return typeof e == "string" && (e = FT(e)), Ts(e), e;
}
class rk {
}
function ik(e) {
  const t = (r) => e().update(dh(r)).digest(), n = e();
  return t.outputLen = n.outputLen, t.blockLen = n.blockLen, t.create = () => e(), t;
}
const jT = BigInt(0), Ua = BigInt(1), VT = BigInt(2), WT = BigInt(7), qT = BigInt(256), GT = BigInt(113), ok = [], ak = [], sk = [];
for (let e = 0, t = Ua, n = 1, r = 0; e < 24; e++) {
  [n, r] = [r, (2 * n + 3 * r) % 5], ok.push(2 * (5 * r + n)), ak.push((e + 1) * (e + 2) / 2 % 64);
  let i = jT;
  for (let o = 0; o < 7; o++)
    t = (t << Ua ^ (t >> WT) * GT) % qT, t & VT && (i ^= Ua << (Ua << /* @__PURE__ */ BigInt(o)) - Ua);
  sk.push(i);
}
const ck = BT(sk, !0), ZT = ck[0], YT = ck[1], Nw = (e, t, n) => n > 32 ? UT(e, t, n) : KT(e, t, n), Mw = (e, t, n) => n > 32 ? LT(e, t, n) : $T(e, t, n);
function XT(e, t = 24) {
  const n = new Uint32Array(10);
  for (let r = 24 - t; r < 24; r++) {
    for (let a = 0; a < 10; a++)
      n[a] = e[a] ^ e[a + 10] ^ e[a + 20] ^ e[a + 30] ^ e[a + 40];
    for (let a = 0; a < 10; a += 2) {
      const s = (a + 8) % 10, c = (a + 2) % 10, d = n[c], l = n[c + 1], u = Nw(d, l, 1) ^ n[s], f = Mw(d, l, 1) ^ n[s + 1];
      for (let p = 0; p < 50; p += 10)
        e[a + p] ^= u, e[a + p + 1] ^= f;
    }
    let i = e[2], o = e[3];
    for (let a = 0; a < 24; a++) {
      const s = ak[a], c = Nw(i, o, s), d = Mw(i, o, s), l = ok[a];
      i = e[l], o = e[l + 1], e[l] = c, e[l + 1] = d;
    }
    for (let a = 0; a < 50; a += 10) {
      for (let s = 0; s < 10; s++)
        n[s] = e[a + s];
      for (let s = 0; s < 10; s++)
        e[a + s] ^= ~n[(s + 2) % 10] & n[(s + 4) % 10];
    }
    e[0] ^= ZT[r], e[1] ^= YT[r];
  }
  Os(n);
}
class lh extends rk {
  // NOTE: we accept arguments in bytes instead of bits here.
  constructor(t, n, r, i = !1, o = 24) {
    if (super(), this.pos = 0, this.posOut = 0, this.finished = !1, this.destroyed = !1, this.enableXOF = !1, this.blockLen = t, this.suffix = n, this.outputLen = r, this.enableXOF = i, this.rounds = o, zw(r), !(0 < t && t < 200))
      throw new Error("only keccak-f1600 function is supported");
    this.state = new Uint8Array(200), this.state32 = HT(this.state);
  }
  clone() {
    return this._cloneInto();
  }
  keccak() {
    Hw(this.state32), XT(this.state32, this.rounds), Hw(this.state32), this.posOut = 0, this.pos = 0;
  }
  update(t) {
    Fd(this), t = dh(t), Ts(t);
    const { blockLen: n, state: r } = this, i = t.length;
    for (let o = 0; o < i; ) {
      const a = Math.min(n - this.pos, i - o);
      for (let s = 0; s < a; s++)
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
    Fd(this, !1), Ts(t), this.finish();
    const n = this.state, { blockLen: r } = this;
    for (let i = 0, o = t.length; i < o; ) {
      this.posOut >= r && this.keccak();
      const a = Math.min(r - this.posOut, o - i);
      t.set(n.subarray(this.posOut, this.posOut + a), i), this.posOut += a, i += a;
    }
    return t;
  }
  xofInto(t) {
    if (!this.enableXOF)
      throw new Error("XOF is not possible for this instance");
    return this.writeInto(t);
  }
  xof(t) {
    return zw(t), this.xofInto(new Uint8Array(t));
  }
  digestInto(t) {
    if (nk(t, this), this.finished)
      throw new Error("digest() was already called");
    return this.writeInto(t), this.destroy(), t;
  }
  digest() {
    return this.digestInto(new Uint8Array(this.outputLen));
  }
  destroy() {
    this.destroyed = !0, Os(this.state);
  }
  _cloneInto(t) {
    const { blockLen: n, suffix: r, outputLen: i, rounds: o, enableXOF: a } = this;
    return t || (t = new lh(n, r, i, a, o)), t.state32.set(this.state32), t.pos = this.pos, t.posOut = this.posOut, t.finished = this.finished, t.rounds = o, t.suffix = r, t.outputLen = i, t.enableXOF = a, t.destroyed = this.destroyed, t;
  }
}
const JT = (e, t, n) => ik(() => new lh(t, e, n)), QT = JT(1, 136, 256 / 8);
function qn(e, t) {
  const n = t || "hex", r = QT(js(e, { strict: !1 }) ? ch(e) : e);
  return n === "bytes" ? r : Cs(r);
}
const e5 = (e) => qn(ch(e));
function t5(e) {
  return e5(e);
}
function n5(e) {
  let t = !0, n = "", r = 0, i = "", o = !1;
  for (let a = 0; a < e.length; a++) {
    const s = e[a];
    if (["(", ")", ","].includes(s) && (t = !0), s === "(" && r++, s === ")" && r--, !!t) {
      if (r === 0) {
        if (s === " " && ["event", "function", ""].includes(i))
          i = "";
        else if (i += s, s === ")") {
          o = !0;
          break;
        }
        continue;
      }
      if (s === " ") {
        e[a - 1] !== "," && n !== "," && n !== ",(" && (n = "", t = !1);
        continue;
      }
      i += s, n += s;
    }
  }
  if (!o)
    throw new we("Unable to normalize signature.");
  return i;
}
const r5 = (e) => {
  const t = typeof e == "string" ? e : EC(e);
  return n5(t);
};
function i5(e) {
  return t5(r5(e));
}
class wo extends we {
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
class dk extends Map {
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
const yu = /* @__PURE__ */ new dk(8192);
function lk(e, t) {
  if (yu.has(`${e}.${t}`))
    return yu.get(`${e}.${t}`);
  const n = e.substring(2).toLowerCase(), r = qn(tk(n), "bytes"), i = n.split("");
  for (let a = 0; a < 40; a += 2)
    r[a >> 1] >> 4 >= 8 && i[a] && (i[a] = i[a].toUpperCase()), (r[a >> 1] & 15) >= 8 && i[a + 1] && (i[a + 1] = i[a + 1].toUpperCase());
  const o = `0x${i.join("")}`;
  return yu.set(`${e}.${t}`, o), o;
}
const o5 = /^0x[a-fA-F0-9]{40}$/, wu = /* @__PURE__ */ new dk(8192);
function go(e, t) {
  const { strict: n = !0 } = t ?? {}, r = `${e}.${n}`;
  if (wu.has(r))
    return wu.get(r);
  const i = o5.test(e) ? e.toLowerCase() === e ? !0 : n ? lk(e) === e : !0 : !1;
  return wu.set(r, i), i;
}
function a5(e) {
  return typeof e[0] == "string" ? Tn(e) : s5(e);
}
function s5(e) {
  let t = 0;
  for (const i of e)
    t += i.length;
  const n = new Uint8Array(t);
  let r = 0;
  for (const i of e)
    n.set(i, r), r += i.length;
  return n;
}
function Tn(e) {
  return `0x${e.reduce((t, n) => t + n.replace("0x", ""), "")}`;
}
function uh(e, t, n, { strict: r } = {}) {
  return js(e, { strict: !1 }) ? hk(e, t, n, {
    strict: r
  }) : pk(e, t, n, {
    strict: r
  });
}
function uk(e, t) {
  if (typeof t == "number" && t > 0 && t > at(e) - 1)
    throw new Y0({
      offset: t,
      position: "start",
      size: at(e)
    });
}
function fk(e, t, n) {
  if (typeof t == "number" && typeof n == "number" && at(e) !== n - t)
    throw new Y0({
      offset: n,
      position: "end",
      size: at(e)
    });
}
function pk(e, t, n, { strict: r } = {}) {
  uk(e, t);
  const i = e.slice(t, n);
  return r && fk(i, t, n), i;
}
function hk(e, t, n, { strict: r } = {}) {
  uk(e, t);
  const i = `0x${e.replace("0x", "").slice((t ?? 0) * 2, (n ?? e.length) * 2)}`;
  return r && fk(i, t, n), i;
}
const c5 = /^bytes([1-9]|1[0-9]|2[0-9]|3[0-2])?$/, yk = /^(u?int)(8|16|24|32|40|48|56|64|72|80|88|96|104|112|120|128|136|144|152|160|168|176|184|192|200|208|216|224|232|240|248|256)?$/;
function fh(e, t) {
  if (e.length !== t.length)
    throw new bT({
      expectedLength: e.length,
      givenLength: t.length
    });
  const n = d5({
    params: e,
    values: t
  });
  return hh(n);
}
function d5({ params: e, values: t }) {
  const n = [];
  for (let r = 0; r < e.length; r++)
    n.push(ph({ param: e[r], value: t[r] }));
  return n;
}
function ph({ param: e, value: t }) {
  const n = Pl(e.type);
  if (n) {
    const [r, i] = n;
    return u5(t, { length: r, param: { ...e, type: i } });
  }
  if (e.type === "tuple")
    return w5(t, {
      param: e
    });
  if (e.type === "address")
    return l5(t);
  if (e.type === "bool")
    return p5(t);
  if (e.type.startsWith("uint") || e.type.startsWith("int")) {
    const r = e.type.startsWith("int"), [, , i = "256"] = yk.exec(e.type) ?? [];
    return h5(t, {
      signed: r,
      size: Number(i)
    });
  }
  if (e.type.startsWith("bytes"))
    return f5(t, { param: e });
  if (e.type === "string")
    return y5(t);
  throw new kT(e.type, {
    docsPath: "/docs/contract/encodeAbiParameters"
  });
}
function hh(e) {
  let t = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: a, encoded: s } = e[o];
    a ? t += 32 : t += at(s);
  }
  const n = [], r = [];
  let i = 0;
  for (let o = 0; o < e.length; o++) {
    const { dynamic: a, encoded: s } = e[o];
    a ? (n.push(ye(t + i, { size: 32 })), r.push(s), i += at(s)) : n.push(s);
  }
  return Tn([...n, ...r]);
}
function l5(e) {
  if (!go(e))
    throw new wo({ address: e });
  return { dynamic: !1, encoded: yi(e.toLowerCase()) };
}
function u5(e, { length: t, param: n }) {
  const r = t === null;
  if (!Array.isArray(e))
    throw new _T(e);
  if (!r && e.length !== t)
    throw new gT({
      expectedLength: t,
      givenLength: e.length,
      type: `${n.type}[${t}]`
    });
  let i = e.length === 0 && xf(n);
  const o = [];
  for (let a = 0; a < e.length; a++) {
    const s = ph({ param: n, value: e[a] });
    s.dynamic && (i = !0), o.push(s);
  }
  if (r || i) {
    const a = hh(o);
    if (r) {
      const s = ye(o.length, { size: 32 });
      return {
        dynamic: !0,
        encoded: Tn([s, a])
      };
    }
    if (i)
      return { dynamic: !0, encoded: a };
  }
  return {
    dynamic: !1,
    encoded: Tn(o.map(({ encoded: a }) => a))
  };
}
function f5(e, { param: t }) {
  const [, n] = t.type.split("bytes"), r = at(e);
  if (!n) {
    let i = e;
    return r % 32 !== 0 && (i = yi(i, {
      dir: "right",
      size: Math.ceil((e.length - 2) / 2 / 32) * 32
    })), {
      dynamic: !0,
      encoded: Tn([
        yi(ye(r, { size: 32 })),
        i
      ])
    };
  }
  if (r !== Number.parseInt(n, 10))
    throw new mT({
      expectedSize: Number.parseInt(n, 10),
      value: e
    });
  return { dynamic: !1, encoded: yi(e, { dir: "right" }) };
}
function p5(e) {
  if (typeof e != "boolean")
    throw new we(`Invalid boolean value: "${e}" (type: ${typeof e}). Expected: \`true\` or \`false\`.`);
  return { dynamic: !1, encoded: yi(Q0(e)) };
}
function h5(e, { signed: t, size: n = 256 }) {
  if (typeof n == "number") {
    const r = 2n ** (BigInt(n) - (t ? 1n : 0n)) - 1n, i = t ? -r - 1n : 0n;
    if (e > r || e < i)
      throw new ah({
        max: r.toString(),
        min: i.toString(),
        signed: t,
        size: n / 8,
        value: e.toString()
      });
  }
  return {
    dynamic: !1,
    encoded: ye(e, {
      size: 32,
      signed: t
    })
  };
}
function y5(e) {
  const t = ek(e), n = Math.ceil(at(t) / 32), r = [];
  for (let i = 0; i < n; i++)
    r.push(yi(uh(t, i * 32, (i + 1) * 32), {
      dir: "right"
    }));
  return {
    dynamic: !0,
    encoded: Tn([
      yi(ye(at(t), { size: 32 })),
      ...r
    ])
  };
}
function w5(e, { param: t }) {
  let n = !1;
  const r = [];
  for (let i = 0; i < t.components.length; i++) {
    const o = t.components[i], a = Array.isArray(e) ? i : o.name, s = ph({
      param: o,
      value: e[a]
    });
    r.push(s), s.dynamic && (n = !0);
  }
  return {
    dynamic: n,
    encoded: n ? hh(r) : Tn(r.map(({ encoded: i }) => i))
  };
}
function Pl(e) {
  const t = e.match(/^(.*)\[(\d+)?\]$/);
  return t ? (
    // Return `null` if the array is dynamic.
    [t[2] ? Number(t[2]) : null, t[1]]
  ) : void 0;
}
function xf(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components.some(xf);
  const n = Pl(t);
  return n ? xf({ ...e, type: n[1] }) : !1;
}
const g5 = (e) => uh(i5(e), 0, 4);
class Dw extends we {
  constructor({ offset: t }) {
    super(`Offset \`${t}\` cannot be negative.`, {
      name: "NegativeOffsetError"
    });
  }
}
class m5 extends we {
  constructor({ length: t, position: n }) {
    super(`Position \`${n}\` is out of bounds (\`0 < position < ${t}\`).`, { name: "PositionOutOfBoundsError" });
  }
}
class b5 extends we {
  constructor({ count: t, limit: n }) {
    super(`Recursive read limit of \`${n}\` exceeded (recursive read count: \`${t}\`).`, { name: "RecursiveReadLimitExceededError" });
  }
}
const v5 = {
  bytes: new Uint8Array(),
  dataView: new DataView(new ArrayBuffer(0)),
  position: 0,
  positionReadCount: /* @__PURE__ */ new Map(),
  recursiveReadCount: 0,
  recursiveReadLimit: Number.POSITIVE_INFINITY,
  assertReadLimit() {
    if (this.recursiveReadCount >= this.recursiveReadLimit)
      throw new b5({
        count: this.recursiveReadCount + 1,
        limit: this.recursiveReadLimit
      });
  },
  assertPosition(e) {
    if (e < 0 || e > this.bytes.length - 1)
      throw new m5({
        length: this.bytes.length,
        position: e
      });
  },
  decrementPosition(e) {
    if (e < 0)
      throw new Dw({ offset: e });
    const t = this.position - e;
    this.assertPosition(t), this.position = t;
  },
  getReadCount(e) {
    return this.positionReadCount.get(e || this.position) || 0;
  },
  incrementPosition(e) {
    if (e < 0)
      throw new Dw({ offset: e });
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
function yh(e, { recursiveReadLimit: t = 8192 } = {}) {
  const n = Object.create(v5);
  return n.bytes = e, n.dataView = new DataView(e.buffer ?? e, e.byteOffset, e.byteLength), n.positionReadCount = /* @__PURE__ */ new Map(), n.recursiveReadLimit = t, n;
}
function k5(e, t = {}) {
  typeof t.size < "u" && ar(e, { size: t.size });
  const n = Ft(e, t);
  return J0(n, t);
}
function x5(e, t = {}) {
  let n = e;
  if (typeof t.size < "u" && (ar(n, { size: t.size }), n = Ps(n)), n.length > 1 || n[0] > 1)
    throw new AT(n);
  return !!n[0];
}
function Ar(e, t = {}) {
  typeof t.size < "u" && ar(e, { size: t.size });
  const n = Ft(e, t);
  return sh(n, t);
}
function _5(e, t = {}) {
  let n = e;
  return typeof t.size < "u" && (ar(n, { size: t.size }), n = Ps(n, { dir: "right" })), new TextDecoder().decode(n);
}
function S5(e, t) {
  const n = typeof t == "string" ? Ai(t) : t, r = yh(n);
  if (at(n) === 0 && e.length > 0)
    throw new wT();
  if (at(t) && at(t) < 32)
    throw new yT({
      data: typeof t == "string" ? t : Ft(t),
      params: e,
      size: at(t)
    });
  let i = 0;
  const o = [];
  for (let a = 0; a < e.length; ++a) {
    const s = e[a];
    i < n.length && r.setPosition(i);
    const [c, d] = qo(r, s, {
      staticPosition: 0
    });
    i += d, o.push(c);
  }
  return o;
}
function qo(e, t, { staticPosition: n }) {
  const r = Pl(t.type);
  if (r) {
    const [i, o] = r;
    return E5(e, { ...t, type: o }, { length: i, staticPosition: n });
  }
  if (t.type === "tuple")
    return T5(e, t, { staticPosition: n });
  if (t.type === "address")
    return A5(e);
  if (t.type === "bool")
    return I5(e);
  if (t.type.startsWith("bytes"))
    return P5(e, t, { staticPosition: n });
  if (t.type.startsWith("uint") || t.type.startsWith("int"))
    return C5(e, t);
  if (t.type === "string")
    return O5(e, { staticPosition: n });
  throw new xT(t.type, {
    docsPath: "/docs/contract/decodeAbiParameters"
  });
}
const Fw = 32, _f = 32;
function A5(e) {
  const t = e.readBytes(32);
  return [lk(Ft(pk(t, -20))), 32];
}
function E5(e, t, { length: n, staticPosition: r }) {
  if (n === null) {
    const a = Ar(e.readBytes(_f)), s = r + a, c = s + Fw;
    e.setPosition(s);
    const d = Ar(e.readBytes(Fw)), l = Rs(t);
    let u = 0;
    const f = [];
    for (let p = 0; p < d; ++p) {
      e.setPosition(c + (l ? p * 32 : u));
      const [w, y] = qo(e, t, {
        staticPosition: c
      });
      u += y, f.push(w), y === 0 && (e.assertReadLimit(), e._touch());
    }
    return e.setPosition(r + 32), [f, 32];
  }
  if (Rs(t)) {
    const a = Ar(e.readBytes(_f)), s = r + a, c = [];
    for (let d = 0; d < n; ++d) {
      e.setPosition(s + d * 32);
      const [l] = qo(e, t, {
        staticPosition: s
      });
      c.push(l);
    }
    return e.setPosition(r + 32), [c, 32];
  }
  let i = 0;
  const o = [];
  for (let a = 0; a < n; ++a) {
    const [s, c] = qo(e, t, {
      staticPosition: r + i
    });
    i += c, o.push(s), c === 0 && (e.assertReadLimit(), e._touch());
  }
  return [o, i];
}
function I5(e) {
  return [x5(e.readBytes(32), { size: 32 }), 32];
}
function P5(e, t, { staticPosition: n }) {
  const [r, i] = t.type.split("bytes");
  if (!i) {
    const a = Ar(e.readBytes(32));
    e.setPosition(n + a);
    const s = Ar(e.readBytes(32));
    if (s === 0)
      return e.setPosition(n + 32), ["0x", 32];
    const c = e.readBytes(s);
    return e.setPosition(n + 32), [Ft(c), 32];
  }
  return [Ft(e.readBytes(Number.parseInt(i, 10), 32)), 32];
}
function C5(e, t) {
  const n = t.type.startsWith("int"), r = Number.parseInt(t.type.split("int")[1] || "256", 10), i = e.readBytes(32);
  return [
    r > 48 ? k5(i, { signed: n }) : Ar(i, { signed: n }),
    32
  ];
}
function T5(e, t, { staticPosition: n }) {
  const r = t.components.length === 0 || t.components.some(({ name: a }) => !a), i = r ? [] : {};
  let o = 0;
  if (Rs(t)) {
    const a = Ar(e.readBytes(_f)), s = n + a;
    for (let c = 0; c < t.components.length; ++c) {
      const d = t.components[c];
      e.setPosition(s + o);
      const [l, u] = qo(e, d, {
        staticPosition: s
      });
      o += u, i[r ? c : d?.name] = l;
    }
    return e.setPosition(n + 32), [i, 32];
  }
  for (let a = 0; a < t.components.length; ++a) {
    const s = t.components[a], [c, d] = qo(e, s, {
      staticPosition: n
    });
    i[r ? a : s?.name] = c, o += d;
  }
  return [i, o];
}
function O5(e, { staticPosition: t }) {
  const n = Ar(e.readBytes(32)), r = t + n;
  e.setPosition(r);
  const i = Ar(e.readBytes(32));
  if (i === 0)
    return e.setPosition(t + 32), ["", 32];
  const o = e.readBytes(i, 32), a = _5(Ps(o));
  return e.setPosition(t + 32), [a, 32];
}
function Rs(e) {
  const { type: t } = e;
  if (t === "string" || t === "bytes" || t.endsWith("[]"))
    return !0;
  if (t === "tuple")
    return e.components?.some(Rs);
  const n = Pl(e.type);
  return !!(n && Rs({ ...e, type: n[1] }));
}
const R5 = (e, t, n) => JSON.stringify(e, (r, i) => typeof i == "bigint" ? i.toString() : i, n), B5 = {
  ether: -9,
  wei: 9
};
function K5(e, t) {
  let n = e.toString();
  const r = n.startsWith("-");
  r && (n = n.slice(1)), n = n.padStart(t, "0");
  let [i, o] = [
    n.slice(0, n.length - t),
    n.slice(n.length - t)
  ];
  return o = o.replace(/(0+)$/, ""), `${r ? "-" : ""}${i || "0"}${o ? `.${o}` : ""}`;
}
function Sf(e, t = "wei") {
  return K5(e, B5[t]);
}
function $5(e) {
  const t = Object.entries(e).map(([r, i]) => i === void 0 || i === !1 ? null : [r, i]).filter(Boolean), n = t.reduce((r, [i]) => Math.max(r, i.length), 0);
  return t.map(([r, i]) => `  ${`${r}:`.padEnd(n + 1)}  ${i}`).join(`
`);
}
class U5 extends we {
  constructor({ transaction: t }) {
    super("Cannot infer a transaction type from provided transaction.", {
      metaMessages: [
        "Provided Transaction:",
        "{",
        $5(t),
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
class L5 extends we {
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
class z5 extends we {
  constructor({ storageKey: t }) {
    super(`Size for storage key "${t}" is invalid. Expected 32 bytes. Got ${Math.floor((t.length - 2) / 2)} bytes.`, { name: "InvalidStorageKeySizeError" });
  }
}
function pa(e, t = "hex") {
  const n = wk(e), r = yh(new Uint8Array(n.length));
  return n.encode(r), t === "hex" ? Ft(r.bytes) : r.bytes;
}
function wk(e) {
  return Array.isArray(e) ? H5(e.map((t) => wk(t))) : N5(e);
}
function H5(e) {
  const t = e.reduce((i, o) => i + o.length, 0), n = gk(t);
  return {
    length: t <= 55 ? 1 + t : 1 + n + t,
    encode(i) {
      t <= 55 ? i.pushByte(192 + t) : (i.pushByte(247 + n), n === 1 ? i.pushUint8(t) : n === 2 ? i.pushUint16(t) : n === 3 ? i.pushUint24(t) : i.pushUint32(t));
      for (const { encode: o } of e)
        o(i);
    }
  };
}
function N5(e) {
  const t = typeof e == "string" ? Ai(e) : e, n = gk(t.length);
  return {
    length: t.length === 1 && t[0] < 128 ? 1 : t.length <= 55 ? 1 + t.length : 1 + n + t.length,
    encode(i) {
      t.length === 1 && t[0] < 128 ? i.pushBytes(t) : t.length <= 55 ? (i.pushByte(128 + t.length), i.pushBytes(t)) : (i.pushByte(183 + n), n === 1 ? i.pushUint8(t.length) : n === 2 ? i.pushUint16(t.length) : n === 3 ? i.pushUint24(t.length) : i.pushUint32(t.length), i.pushBytes(t));
    }
  };
}
function gk(e) {
  if (e < 2 ** 8)
    return 1;
  if (e < 2 ** 16)
    return 2;
  if (e < 2 ** 24)
    return 3;
  if (e < 2 ** 32)
    return 4;
  throw new we("Length is too large.");
}
class Cl extends we {
  constructor({ cause: t, maxFeePerGas: n } = {}) {
    super(`The fee cap (\`maxFeePerGas\`${n ? ` = ${Sf(n)} gwei` : ""}) cannot be higher than the maximum allowed value (2^256-1).`, {
      cause: t,
      name: "FeeCapTooHighError"
    });
  }
}
Object.defineProperty(Cl, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max fee per gas higher than 2\^256-1|fee cap higher than 2\^256-1/
});
class mk extends we {
  constructor({ cause: t, maxPriorityFeePerGas: n, maxFeePerGas: r } = {}) {
    super([
      `The provided tip (\`maxPriorityFeePerGas\`${n ? ` = ${Sf(n)} gwei` : ""}) cannot be higher than the fee cap (\`maxFeePerGas\`${r ? ` = ${Sf(r)} gwei` : ""}).`
    ].join(`
`), {
      cause: t,
      name: "TipAboveFeeCapError"
    });
  }
}
Object.defineProperty(mk, "nodeMessage", {
  enumerable: !0,
  configurable: !0,
  writable: !0,
  value: /max priority fee per gas higher than max fee per gas|tip higher than fee cap/
});
const wh = 2n ** 256n - 1n;
function bk(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((o) => Ai(o)) : e.blobs, i = [];
  for (const o of r)
    i.push(Uint8Array.from(t.blobToKzgCommitment(o)));
  return n === "bytes" ? i : i.map((o) => Ft(o));
}
function vk(e) {
  const { kzg: t } = e, n = e.to ?? (typeof e.blobs[0] == "string" ? "hex" : "bytes"), r = typeof e.blobs[0] == "string" ? e.blobs.map((a) => Ai(a)) : e.blobs, i = typeof e.commitments[0] == "string" ? e.commitments.map((a) => Ai(a)) : e.commitments, o = [];
  for (let a = 0; a < r.length; a++) {
    const s = r[a], c = i[a];
    o.push(Uint8Array.from(t.computeBlobKzgProof(s, c)));
  }
  return n === "bytes" ? o : o.map((a) => Ft(a));
}
function M5(e, t, n, r) {
  if (typeof e.setBigUint64 == "function")
    return e.setBigUint64(t, n, r);
  const i = BigInt(32), o = BigInt(4294967295), a = Number(n >> i & o), s = Number(n & o), c = r ? 4 : 0, d = r ? 0 : 4;
  e.setUint32(t + c, a, r), e.setUint32(t + d, s, r);
}
function D5(e, t, n) {
  return e & t ^ ~e & n;
}
function F5(e, t, n) {
  return e & t ^ e & n ^ t & n;
}
class j5 extends rk {
  constructor(t, n, r, i) {
    super(), this.finished = !1, this.length = 0, this.pos = 0, this.destroyed = !1, this.blockLen = t, this.outputLen = n, this.padOffset = r, this.isLE = i, this.buffer = new Uint8Array(t), this.view = hu(this.buffer);
  }
  update(t) {
    Fd(this), t = dh(t), Ts(t);
    const { view: n, buffer: r, blockLen: i } = this, o = t.length;
    for (let a = 0; a < o; ) {
      const s = Math.min(i - this.pos, o - a);
      if (s === i) {
        const c = hu(t);
        for (; i <= o - a; a += i)
          this.process(c, a);
        continue;
      }
      r.set(t.subarray(a, a + s), this.pos), this.pos += s, a += s, this.pos === i && (this.process(n, 0), this.pos = 0);
    }
    return this.length += t.length, this.roundClean(), this;
  }
  digestInto(t) {
    Fd(this), nk(t, this), this.finished = !0;
    const { buffer: n, view: r, blockLen: i, isLE: o } = this;
    let { pos: a } = this;
    n[a++] = 128, Os(this.buffer.subarray(a)), this.padOffset > i - a && (this.process(r, 0), a = 0);
    for (let u = a; u < i; u++)
      n[u] = 0;
    M5(r, i - 8, BigInt(this.length * 8), o), this.process(r, 0);
    const s = hu(t), c = this.outputLen;
    if (c % 4)
      throw new Error("_sha2: outputLen should be aligned to 32bit");
    const d = c / 4, l = this.get();
    if (d > l.length)
      throw new Error("_sha2: outputLen bigger than state");
    for (let u = 0; u < d; u++)
      s.setUint32(4 * u, l[u], o);
  }
  digest() {
    const { buffer: t, outputLen: n } = this;
    this.digestInto(t);
    const r = t.slice(0, n);
    return this.destroy(), r;
  }
  _cloneInto(t) {
    t || (t = new this.constructor()), t.set(...this.get());
    const { blockLen: n, buffer: r, length: i, finished: o, destroyed: a, pos: s } = this;
    return t.destroyed = a, t.finished = o, t.length = i, t.pos = s, i % n && t.buffer.set(r), t;
  }
  clone() {
    return this._cloneInto();
  }
}
const Qr = /* @__PURE__ */ Uint32Array.from([
  1779033703,
  3144134277,
  1013904242,
  2773480762,
  1359893119,
  2600822924,
  528734635,
  1541459225
]), V5 = /* @__PURE__ */ Uint32Array.from([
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
]), ei = /* @__PURE__ */ new Uint32Array(64);
class W5 extends j5 {
  constructor(t = 32) {
    super(64, t, 8, !1), this.A = Qr[0] | 0, this.B = Qr[1] | 0, this.C = Qr[2] | 0, this.D = Qr[3] | 0, this.E = Qr[4] | 0, this.F = Qr[5] | 0, this.G = Qr[6] | 0, this.H = Qr[7] | 0;
  }
  get() {
    const { A: t, B: n, C: r, D: i, E: o, F: a, G: s, H: c } = this;
    return [t, n, r, i, o, a, s, c];
  }
  // prettier-ignore
  set(t, n, r, i, o, a, s, c) {
    this.A = t | 0, this.B = n | 0, this.C = r | 0, this.D = i | 0, this.E = o | 0, this.F = a | 0, this.G = s | 0, this.H = c | 0;
  }
  process(t, n) {
    for (let u = 0; u < 16; u++, n += 4)
      ei[u] = t.getUint32(n, !1);
    for (let u = 16; u < 64; u++) {
      const f = ei[u - 15], p = ei[u - 2], w = zn(f, 7) ^ zn(f, 18) ^ f >>> 3, y = zn(p, 17) ^ zn(p, 19) ^ p >>> 10;
      ei[u] = y + ei[u - 7] + w + ei[u - 16] | 0;
    }
    let { A: r, B: i, C: o, D: a, E: s, F: c, G: d, H: l } = this;
    for (let u = 0; u < 64; u++) {
      const f = zn(s, 6) ^ zn(s, 11) ^ zn(s, 25), p = l + f + D5(s, c, d) + V5[u] + ei[u] | 0, y = (zn(r, 2) ^ zn(r, 13) ^ zn(r, 22)) + F5(r, i, o) | 0;
      l = d, d = c, c = s, s = a + p | 0, a = o, o = i, i = r, r = p + y | 0;
    }
    r = r + this.A | 0, i = i + this.B | 0, o = o + this.C | 0, a = a + this.D | 0, s = s + this.E | 0, c = c + this.F | 0, d = d + this.G | 0, l = l + this.H | 0, this.set(r, i, o, a, s, c, d, l);
  }
  roundClean() {
    Os(ei);
  }
  destroy() {
    this.set(0, 0, 0, 0, 0, 0, 0, 0), Os(this.buffer);
  }
}
const q5 = /* @__PURE__ */ ik(() => new W5()), G5 = q5;
function Z5(e, t) {
  return G5(js(e, { strict: !1 }) ? ch(e) : e);
}
function Y5(e) {
  const { commitment: t, version: n = 1 } = e, r = e.to ?? (typeof t == "string" ? "hex" : "bytes"), i = Z5(t);
  return i.set([n], 0), r === "bytes" ? i : Ft(i);
}
function X5(e) {
  const { commitments: t, version: n } = e, r = e.to ?? (typeof t[0] == "string" ? "hex" : "bytes"), i = [];
  for (const o of t)
    i.push(Y5({
      commitment: o,
      to: r,
      version: n
    }));
  return i;
}
const jw = 6, kk = 32, gh = 4096, xk = kk * gh, Vw = xk * jw - // terminator byte (0x80).
1 - // zero byte (0x00) appended to each field element.
1 * gh * jw, _k = 1;
class J5 extends we {
  constructor({ maxSize: t, size: n }) {
    super("Blob size is too large.", {
      metaMessages: [`Max: ${t} bytes`, `Given: ${n} bytes`],
      name: "BlobSizeTooLargeError"
    });
  }
}
class Sk extends we {
  constructor() {
    super("Blob data must not be empty.", { name: "EmptyBlobError" });
  }
}
class Q5 extends we {
  constructor({ hash: t, size: n }) {
    super(`Versioned hash "${t}" size is invalid.`, {
      metaMessages: ["Expected: 32", `Received: ${n}`],
      name: "InvalidVersionedHashSizeError"
    });
  }
}
class e6 extends we {
  constructor({ hash: t, version: n }) {
    super(`Versioned hash "${t}" version is invalid.`, {
      metaMessages: [
        `Expected: ${_k}`,
        `Received: ${n}`
      ],
      name: "InvalidVersionedHashVersionError"
    });
  }
}
function t6(e) {
  const t = e.to ?? (typeof e.data == "string" ? "hex" : "bytes"), n = typeof e.data == "string" ? Ai(e.data) : e.data, r = at(n);
  if (!r)
    throw new Sk();
  if (r > Vw)
    throw new J5({
      maxSize: Vw,
      size: r
    });
  const i = [];
  let o = !0, a = 0;
  for (; o; ) {
    const s = yh(new Uint8Array(xk));
    let c = 0;
    for (; c < gh; ) {
      const d = n.slice(a, a + (kk - 1));
      if (s.pushByte(0), s.pushBytes(d), d.length < 31) {
        s.pushByte(128), o = !1;
        break;
      }
      c++, a += 31;
    }
    i.push(s);
  }
  return t === "bytes" ? i.map((s) => s.bytes) : i.map((s) => Ft(s.bytes));
}
function n6(e) {
  const { data: t, kzg: n, to: r } = e, i = e.blobs ?? t6({ data: t, to: r }), o = e.commitments ?? bk({ blobs: i, kzg: n, to: r }), a = e.proofs ?? vk({ blobs: i, commitments: o, kzg: n, to: r }), s = [];
  for (let c = 0; c < i.length; c++)
    s.push({
      blob: i[c],
      commitment: o[c],
      proof: a[c]
    });
  return s;
}
function r6(e) {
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
  throw new U5({ transaction: e });
}
class Tl extends we {
  constructor({ chainId: t }) {
    super(typeof t == "number" ? `Chain ID "${t}" is invalid.` : "Chain ID is invalid.", { name: "InvalidChainIdError" });
  }
}
function i6(e) {
  const { authorizationList: t } = e;
  if (t)
    for (const n of t) {
      const { chainId: r } = n, i = n.address;
      if (!go(i))
        throw new wo({ address: i });
      if (r < 0)
        throw new Tl({ chainId: r });
    }
  mh(e);
}
function o6(e) {
  const { blobVersionedHashes: t } = e;
  if (t) {
    if (t.length === 0)
      throw new Sk();
    for (const n of t) {
      const r = at(n), i = sh(uh(n, 0, 1));
      if (r !== 32)
        throw new Q5({ hash: n, size: r });
      if (i !== _k)
        throw new e6({
          hash: n,
          version: i
        });
    }
  }
  mh(e);
}
function mh(e) {
  const { chainId: t, maxPriorityFeePerGas: n, maxFeePerGas: r, to: i } = e;
  if (t <= 0)
    throw new Tl({ chainId: t });
  if (i && !go(i))
    throw new wo({ address: i });
  if (r && r > wh)
    throw new Cl({ maxFeePerGas: r });
  if (n && r && n > r)
    throw new mk({ maxFeePerGas: r, maxPriorityFeePerGas: n });
}
function a6(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (t <= 0)
    throw new Tl({ chainId: t });
  if (o && !go(o))
    throw new wo({ address: o });
  if (n || i)
    throw new we("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid EIP-2930 Transaction attribute.");
  if (r && r > wh)
    throw new Cl({ maxFeePerGas: r });
}
function s6(e) {
  const { chainId: t, maxPriorityFeePerGas: n, gasPrice: r, maxFeePerGas: i, to: o } = e;
  if (o && !go(o))
    throw new wo({ address: o });
  if (typeof t < "u" && t <= 0)
    throw new Tl({ chainId: t });
  if (n || i)
    throw new we("`maxFeePerGas`/`maxPriorityFeePerGas` is not a valid Legacy Transaction attribute.");
  if (r && r > wh)
    throw new Cl({ maxFeePerGas: r });
}
function Ol(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (let n = 0; n < e.length; n++) {
    const { address: r, storageKeys: i } = e[n];
    for (let o = 0; o < i.length; o++)
      if (i[o].length - 2 !== 64)
        throw new z5({ storageKey: i[o] });
    if (!go(r, { strict: !1 }))
      throw new wo({ address: r });
    t.push([r, i]);
  }
  return t;
}
function c6(e, t) {
  const n = r6(e);
  return n === "eip1559" ? u6(e, t) : n === "eip2930" ? f6(e, t) : n === "eip4844" ? l6(e, t) : n === "eip7702" ? d6(e, t) : p6(e);
}
function d6(e, t) {
  const { authorizationList: n, chainId: r, gas: i, nonce: o, to: a, value: s, maxFeePerGas: c, maxPriorityFeePerGas: d, accessList: l, data: u } = e;
  i6(e);
  const f = Ol(l), p = h6(n);
  return Tn([
    "0x04",
    pa([
      ye(r),
      o ? ye(o) : "0x",
      d ? ye(d) : "0x",
      c ? ye(c) : "0x",
      i ? ye(i) : "0x",
      a ?? "0x",
      s ? ye(s) : "0x",
      u ?? "0x",
      f,
      p,
      ...Vs(e, t)
    ])
  ]);
}
function l6(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: a, maxFeePerBlobGas: s, maxFeePerGas: c, maxPriorityFeePerGas: d, accessList: l, data: u } = e;
  o6(e);
  let f = e.blobVersionedHashes, p = e.sidecars;
  if (e.blobs && (typeof f > "u" || typeof p > "u")) {
    const k = typeof e.blobs[0] == "string" ? e.blobs : e.blobs.map((P) => Ft(P)), m = e.kzg, x = bk({
      blobs: k,
      kzg: m
    });
    if (typeof f > "u" && (f = X5({
      commitments: x
    })), typeof p > "u") {
      const P = vk({ blobs: k, commitments: x, kzg: m });
      p = n6({ blobs: k, commitments: x, proofs: P });
    }
  }
  const w = Ol(l), y = [
    ye(n),
    i ? ye(i) : "0x",
    d ? ye(d) : "0x",
    c ? ye(c) : "0x",
    r ? ye(r) : "0x",
    o ?? "0x",
    a ? ye(a) : "0x",
    u ?? "0x",
    w,
    s ? ye(s) : "0x",
    f ?? [],
    ...Vs(e, t)
  ], g = [], b = [], v = [];
  if (p)
    for (let k = 0; k < p.length; k++) {
      const { blob: m, commitment: x, proof: P } = p[k];
      g.push(m), b.push(x), v.push(P);
    }
  return Tn([
    "0x03",
    // If sidecars are enabled, envelope turns into a "wrapper":
    pa(p ? [y, g, b, v] : y)
  ]);
}
function u6(e, t) {
  const { chainId: n, gas: r, nonce: i, to: o, value: a, maxFeePerGas: s, maxPriorityFeePerGas: c, accessList: d, data: l } = e;
  mh(e);
  const u = Ol(d), f = [
    ye(n),
    i ? ye(i) : "0x",
    c ? ye(c) : "0x",
    s ? ye(s) : "0x",
    r ? ye(r) : "0x",
    o ?? "0x",
    a ? ye(a) : "0x",
    l ?? "0x",
    u,
    ...Vs(e, t)
  ];
  return Tn([
    "0x02",
    pa(f)
  ]);
}
function f6(e, t) {
  const { chainId: n, gas: r, data: i, nonce: o, to: a, value: s, accessList: c, gasPrice: d } = e;
  a6(e);
  const l = Ol(c), u = [
    ye(n),
    o ? ye(o) : "0x",
    d ? ye(d) : "0x",
    r ? ye(r) : "0x",
    a ?? "0x",
    s ? ye(s) : "0x",
    i ?? "0x",
    l,
    ...Vs(e, t)
  ];
  return Tn([
    "0x01",
    pa(u)
  ]);
}
function p6(e, t) {
  const { chainId: n = 0, gas: r, data: i, nonce: o, to: a, value: s, gasPrice: c } = e;
  s6(e);
  let d = [
    o ? ye(o) : "0x",
    c ? ye(c) : "0x",
    r ? ye(r) : "0x",
    a ?? "0x",
    s ? ye(s) : "0x",
    i ?? "0x"
  ];
  return n > 0 && (d = [
    ...d,
    ye(n),
    "0x",
    "0x"
  ]), pa(d);
}
function Vs(e, t) {
  const n = t ?? e, { v: r, yParity: i } = n;
  if (typeof n.r > "u")
    return [];
  if (typeof n.s > "u")
    return [];
  if (typeof r > "u" && typeof i > "u")
    return [];
  const o = Ps(n.r), a = Ps(n.s);
  return [typeof i == "number" ? i ? ye(1) : "0x" : r === 0n ? "0x" : r === 1n ? ye(1) : r === 27n ? "0x" : ye(1), o === "0x00" ? "0x" : o, a === "0x00" ? "0x" : a];
}
function h6(e) {
  if (!e || e.length === 0)
    return [];
  const t = [];
  for (const n of e) {
    const { chainId: r, nonce: i, ...o } = n, a = n.address;
    t.push([
      r ? Cs(r) : "0x",
      a,
      i ? Cs(i) : "0x",
      ...Vs({}, o)
    ]);
  }
  return t;
}
class y6 extends we {
  constructor({ domain: t }) {
    super(`Invalid domain "${R5(t)}".`, {
      metaMessages: ["Must be a valid EIP-712 domain."]
    });
  }
}
class w6 extends we {
  constructor({ primaryType: t, types: n }) {
    super(`Invalid primary type \`${t}\` must be one of \`${JSON.stringify(Object.keys(n))}\`.`, {
      docsPath: "/api/glossary/Errors#typeddatainvalidprimarytypeerror",
      metaMessages: ["Check that the primary type is a key in `types`."]
    });
  }
}
class g6 extends we {
  constructor({ type: t }) {
    super(`Struct type "${t}" is invalid.`, {
      metaMessages: ["Struct type must not be a Solidity type."],
      name: "InvalidStructTypeError"
    });
  }
}
function m6(e) {
  const { domain: t, message: n, primaryType: r, types: i } = e, o = (a, s) => {
    for (const c of a) {
      const { name: d, type: l } = c, u = s[d], f = l.match(yk);
      if (f && (typeof u == "number" || typeof u == "bigint")) {
        const [y, g, b] = f;
        ye(u, {
          signed: g === "int",
          size: Number.parseInt(b, 10) / 8
        });
      }
      if (l === "address" && typeof u == "string" && !go(u))
        throw new wo({ address: u });
      const p = l.match(c5);
      if (p) {
        const [y, g] = p;
        if (g && at(u) !== Number.parseInt(g, 10))
          throw new vT({
            expectedSize: Number.parseInt(g, 10),
            givenSize: at(u)
          });
      }
      const w = i[l];
      w && (b6(l), o(w, u));
    }
  };
  if (i.EIP712Domain && t) {
    if (typeof t != "object")
      throw new y6({ domain: t });
    o(i.EIP712Domain, t);
  }
  if (r !== "EIP712Domain")
    if (i[r])
      o(i[r], n);
    else
      throw new w6({ primaryType: r, types: i });
}
function Ak({ domain: e }) {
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
function b6(e) {
  if (e === "address" || e === "bool" || e === "string" || e.startsWith("bytes") || e.startsWith("uint") || e.startsWith("int"))
    throw new g6({ type: e });
}
function v6(e) {
  const { domain: t = {}, message: n, primaryType: r } = e, i = {
    EIP712Domain: Ak({ domain: t }),
    ...e.types
  };
  m6({
    domain: t,
    message: n,
    primaryType: r,
    types: i
  });
  const o = ["0x1901"];
  return t && o.push(k6({
    domain: t,
    types: i
  })), r !== "EIP712Domain" && o.push(Ek({
    data: n,
    primaryType: r,
    types: i
  })), qn(a5(o));
}
function k6({ domain: e, types: t }) {
  return Ek({
    data: e,
    primaryType: "EIP712Domain",
    types: t
  });
}
function Ek({ data: e, primaryType: t, types: n }) {
  const r = Ik({
    data: e,
    primaryType: t,
    types: n
  });
  return qn(r);
}
function Ik({ data: e, primaryType: t, types: n }) {
  const r = [{ type: "bytes32" }], i = [x6({ primaryType: t, types: n })];
  for (const o of n[t]) {
    const [a, s] = Ck({
      types: n,
      name: o.name,
      type: o.type,
      value: e[o.name]
    });
    r.push(a), i.push(s);
  }
  return fh(r, i);
}
function x6({ primaryType: e, types: t }) {
  const n = Cs(_6({ primaryType: e, types: t }));
  return qn(n);
}
function _6({ primaryType: e, types: t }) {
  let n = "";
  const r = Pk({ primaryType: e, types: t });
  r.delete(e);
  const i = [e, ...Array.from(r).sort()];
  for (const o of i)
    n += `${o}(${t[o].map(({ name: a, type: s }) => `${s} ${a}`).join(",")})`;
  return n;
}
function Pk({ primaryType: e, types: t }, n = /* @__PURE__ */ new Set()) {
  const i = e.match(/^\w*/u)?.[0];
  if (n.has(i) || t[i] === void 0)
    return n;
  n.add(i);
  for (const o of t[i])
    Pk({ primaryType: o.type, types: t }, n);
  return n;
}
function Ck({ types: e, name: t, type: n, value: r }) {
  if (e[n] !== void 0)
    return [
      { type: "bytes32" },
      qn(Ik({ data: r, primaryType: n, types: e }))
    ];
  if (n === "bytes")
    return [{ type: "bytes32" }, qn(r)];
  if (n === "string")
    return [{ type: "bytes32" }, qn(Cs(r))];
  if (n.lastIndexOf("]") === n.length - 1) {
    const i = n.slice(0, n.lastIndexOf("[")), o = r.map((a) => Ck({
      name: t,
      type: i,
      types: e,
      value: a
    }));
    return [
      { type: "bytes32" },
      qn(fh(o.map(([a]) => a), o.map(([, a]) => a)))
    ];
  }
  return [{ type: n }, r];
}
function S6(e) {
  const t = hk(e, 0, 1);
  if (t === "0x04")
    return "eip7702";
  if (t === "0x03")
    return "eip4844";
  if (t === "0x02")
    return "eip1559";
  if (t === "0x01")
    return "eip2930";
  if (t !== "0x" && sh(t) >= 192)
    return "legacy";
  throw new L5({ serializedType: t });
}
const Ww = "bitcoin-taproot-keypath-v1", qw = "bip341-sighash-default-keypath", Tk = ["bitcoin", "testnet", "signet", "regtest"], ha = 21000000n * 100000000n, Ok = 137, Rk = /^[0-9a-f]+$/, A6 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz", E6 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", I6 = 734539939, P6 = 1;
function _e(e) {
  throw new h("invalid_payload", e);
}
function Gw(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && _e(`${t} must be an object`), e;
}
function Zw(e, t, n) {
  const r = Object.keys(e).filter((o) => !t.includes(o));
  r.length > 0 && _e(`${n} carries unsupported fields: ${r.sort().join(", ")}`);
  const i = t.filter((o) => !(o in e));
  i.length > 0 && _e(`${n} is missing required fields: ${i.join(", ")}`);
}
function Xc(e, t, n) {
  return (typeof e != "string" || n !== void 0 && e.length !== n || e.length === 0 || !Rk.test(e)) && _e(`${t} must be lowercase hexadecimal${n === void 0 ? "" : ` of length ${n}`}`), e;
}
function C6(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < n || e > r) && _e(`${t} must be an integer in ${n}..${r}`), e;
}
function je(...e) {
  const t = new Uint8Array(e.reduce((r, i) => r + i.length, 0));
  let n = 0;
  for (const r of e)
    t.set(r, n), n += r.length;
  return t;
}
function Co(e, t, n, r) {
  return t + n > e.length && _e(`transaction is truncated while reading ${r}`), [e.slice(t, t + n), t + n];
}
function Oc(e, t, n) {
  t >= e.length && _e(`transaction is truncated before ${n}`);
  const r = e[t];
  return r >= 253 && _e(`${n} must use a single-byte CompactSize`), [r, t + 1];
}
function gu(e) {
  return ((e[0] ?? 0) | (e[1] ?? 0) << 8 | (e[2] ?? 0) << 16 | (e[3] ?? 0) << 24) >>> 0;
}
function T6(e) {
  let t = 0n;
  for (let n = 0; n < 8; n += 1) t |= BigInt(e[n] ?? 0) << BigInt(n * 8);
  return t;
}
function Tt(e) {
  return new Uint8Array([e & 255, e >>> 8 & 255, e >>> 16 & 255, e >>> 24 & 255]);
}
function jd(e) {
  const t = new Uint8Array(8);
  let n = e;
  for (let r = 0; r < 8; r += 1)
    t[r] = Number(n & 0xffn), n >>= 8n;
  return t;
}
function Bk(e) {
  if (e.length === 25 && e[0] === 118 && e[1] === 169 && e[2] === 20 && e[23] === 136 && e[24] === 172) return "p2pkh";
  if (e.length === 23 && e[0] === 169 && e[1] === 20 && e[22] === 135) return "p2sh";
  if (e.length === 22 && e[0] === 0 && e[1] === 20) return "p2wpkh";
  if (e.length === 34 && e[0] === 0 && e[1] === 32) return "p2wsh";
  if (e.length === 34 && e[0] === 81 && e[1] === 32) return "p2tr";
  _e("transaction output uses an unsupported script template");
}
function Kk(e) {
  (e.length === 0 || e.length % 2 || e.length > Ok * 2 || !Rk.test(e)) && _e("unsignedTransaction must be lowercase hex, without 0x or whitespace, and at most 137 bytes");
  const t = Uint8Array.from(e.match(/../g), (R) => Number.parseInt(R, 16));
  (t.length < 4 || t[0] !== 2 || t[1] !== 0 || t[2] !== 0 || t[3] !== 0) && _e("transaction version must be exactly 2");
  let n = 4;
  const [r, i] = Oc(t, n, "input count");
  n = i, r !== 1 && _e("transaction must contain exactly one input");
  const [o, a] = Co(t, n, 32, "outpoint hash");
  n = a, o.every((R) => R === 0) && _e("outpoint hash must not be null");
  const [s, c] = Co(t, n, 4, "outpoint index");
  n = c;
  const d = gu(s), [l, u] = Oc(t, n, "scriptSig length");
  n = u, l !== 0 && _e("scriptSig must be empty");
  const [f, p] = Co(t, n, 4, "sequence");
  n = p;
  const w = gu(f);
  w !== 4294967293 && w !== 4294967294 && w !== 4294967295 && _e("sequence must be 0xfffffffd, 0xfffffffe, or 0xffffffff");
  const [y, g] = Oc(t, n, "output count");
  n = g, y !== 1 && y !== 2 && _e("transaction must contain one or two outputs");
  const b = [], v = { p2pkh: 546n, p2sh: 540n, p2wpkh: 294n, p2wsh: 330n, p2tr: 330n };
  for (let R = 0; R < y; R += 1) {
    const [$, T] = Co(t, n, 8, `output ${R} amount`);
    n = T;
    const F = T6($);
    (F < 1n || F > ha) && _e(`output ${R} amount is outside the Bitcoin money range`);
    const [q, I] = Oc(t, n, `output ${R} script length`);
    n = I;
    const [E, _] = Co(t, n, q, `output ${R} script`);
    n = _;
    const S = Bk(E);
    q !== { p2pkh: 25, p2sh: 23, p2wpkh: 22, p2wsh: 34, p2tr: 34 }[S] && _e(`output ${R} script length is not canonical for ${S}`), F < v[S] && _e(`output ${R} is below the V1 ${S} dust floor`), b.push({ amountSats: F, scriptPubKey: E, kind: S });
  }
  const [k, m] = Co(t, n, 4, "locktime");
  n = m;
  const x = gu(k);
  x !== 0 && _e("locktime must be exactly zero"), n !== t.length && _e("transaction has trailing bytes");
  const P = b.reduce((R, $) => R + $.amountSats, 0n);
  return (P < 1n || P > ha) && _e("output total is outside the Bitcoin money range"), { raw: t, prevoutHashLe: o, prevoutIndex: d, sequence: w, outputs: b, locktime: x };
}
function O6(e, t) {
  const n = ue(new TextEncoder().encode(e));
  return ue(je(n, n, t));
}
function R6(e, t, n) {
  const r = je(e.prevoutHashLe, Tt(e.prevoutIndex)), i = je(new Uint8Array([n.length]), n), o = e.outputs.map((s) => je(jd(s.amountSats), new Uint8Array([s.scriptPubKey.length]), s.scriptPubKey)), a = je(
    new Uint8Array([0, 0]),
    Tt(2),
    Tt(e.locktime),
    ue(r),
    ue(jd(t)),
    ue(i),
    ue(Tt(e.sequence)),
    ue(je(...o)),
    new Uint8Array([0]),
    Tt(0)
  );
  return O6("TapSighash", a);
}
function B6(e) {
  return BigInt(`0x${J(e)}`);
}
function Af(e) {
  return ap(ue(e));
}
function Yw(e, t) {
  const n = je(new Uint8Array([e]), t), r = ue(ue(n)).slice(0, 4), i = je(n, r);
  let o = B6(i), a = "";
  for (; o > 0n; ) {
    const s = Number(o % 58n);
    a = A6[s] + a, o /= 58n;
  }
  for (const s of i) {
    if (s !== 0) break;
    a = `1${a}`;
  }
  return a;
}
function K6(e, t, n) {
  let r = 0, i = 0;
  const o = [], a = (1 << n) - 1;
  for (const s of e)
    for (r = r << t | s, i += t; i >= n; )
      i -= n, o.push(r >> i & a);
  return i > 0 && o.push(r << n - i & a), o;
}
function $6(e) {
  const t = [996825010, 642813549, 513874426, 1027748829, 705979059];
  let n = 1;
  for (const r of e) {
    const i = n >>> 25;
    n = (n & 33554431) << 5 ^ r;
    for (let o = 0; o < 5; o += 1) i >>> o & 1 && (n ^= t[o]);
  }
  return n >>> 0;
}
function mu(e, t, n) {
  const r = e === "bitcoin" ? "bc" : e === "regtest" ? "bcrt" : "tb", i = [t, ...K6(n, 8, 5)], o = [...r].map((d) => d.charCodeAt(0) >> 5).concat([0], [...r].map((d) => d.charCodeAt(0) & 31)), a = t === 0 ? P6 : I6, s = $6(o.concat(i, [0, 0, 0, 0, 0, 0])) ^ a, c = Array.from({ length: 6 }, (d, l) => s >>> 5 * (5 - l) & 31);
  return `${r}1${i.concat(c).map((d) => E6[d]).join("")}`;
}
function Bs(e, t) {
  const n = Bk(t), r = e === "bitcoin";
  return n === "p2pkh" ? Yw(r ? 0 : 111, t.slice(3, 23)) : n === "p2sh" ? Yw(r ? 5 : 196, t.slice(2, 22)) : n === "p2wpkh" || n === "p2wsh" ? mu(e, 0, t.slice(2)) : mu(e, 1, t.slice(2));
}
function U6(e) {
  const t = Af(e), n = je(new Uint8Array([0, 20]), t);
  return [
    je(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    n,
    je(new Uint8Array([169, 20]), Af(n), new Uint8Array([135]))
  ];
}
function Go(e, t) {
  return e.length === t.length && e.every((n, r) => n === t[r]);
}
function Rc(e) {
  const t = e / 100000000n, n = e % 100000000n;
  return n === 0n ? `${t}.00000000` : `${t}.${n.toString().padStart(8, "0")}`;
}
function $k(e, t) {
  const n = e / BigInt(t), r = e % BigInt(t);
  if (r === 0n) return `${n.toString()} sat/vB`;
  const i = (r * 10000n / BigInt(t)).toString().padStart(4, "0").replace(/0+$/, "");
  return `${n.toString()}.${i} sat/vB`;
}
function Uk(e) {
  return J(ue(ue(e.raw)).slice().reverse());
}
function L6(e, t) {
  const n = t.transaction, r = ne("bitcoin.network", { network: e.network }), i = [
    ne("bitcoin.title"),
    ...t.highFeeWarning ? [ne("bitcoin.highFeeWarning"), ""] : [],
    r,
    ne("bitcoin.networkWarning"),
    ne("bitcoin.input", { txid: J(n.prevoutHashLe.slice().reverse()), vout: n.prevoutIndex }),
    ne("bitcoin.inputAmount", { sats: e.prevout.amountSats, btc: Rc(BigInt(e.prevout.amountSats)) }),
    ne("bitcoin.outputs")
  ];
  return n.outputs.forEach((o, a) => {
    const s = t.sameKeyOutputIndexes.includes(a);
    i.push(ne("bitcoin.output", {
      index: a + 1,
      address: Bs(e.network, o.scriptPubKey),
      sats: o.amountSats.toString(),
      btc: Rc(o.amountSats),
      role: ne(s ? "bitcoin.sameKeyReturn" : "bitcoin.recipient")
    }));
  }), i.push(
    ne("bitcoin.fee", { sats: t.feeSats.toString(), btc: Rc(t.feeSats), rate: $k(t.feeSats, t.signedVsize) }),
    ne("bitcoin.vsize", { vsize: t.signedVsize }),
    ne(n.sequence === 4294967293 ? "bitcoin.rbfSignals" : "bitcoin.rbfDoesNotSignal"),
    ne("bitcoin.netLeaving", { sats: t.netLeavingSats.toString(), btc: Rc(t.netLeavingSats) }),
    ne("bitcoin.unsignedTxid", { txid: Uk(n) }),
    ne("bitcoin.outputKey", { key: J(t.outputKeyXOnly) })
  ), i.join(`
`);
}
function z6(e, t) {
  const n = Gw(e, "signingContext");
  Zw(n, ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"], "bitcoin signingContext"), n.kind !== Ww && _e("unsupported Bitcoin signing_context kind"), (typeof n.network != "string" || !Tk.includes(n.network)) && _e("bitcoin signing_context network is invalid");
  const r = Xc(n.unsignedTransaction, "unsignedTransaction");
  r.length > Ok * 2 && _e("unsignedTransaction exceeds the 137-byte V1 limit");
  const i = Gw(n.prevout, "signingContext.prevout");
  Zw(i, ["amountSats", "scriptPubKey"], "signingContext.prevout");
  const o = C6(i.amountSats, "prevout.amountSats", 1, Number(ha)), a = Xc(i.scriptPubKey, "prevout.scriptPubKey", 68);
  a.startsWith("5120") || _e("prevout.scriptPubKey must be a lowercase P2TR output key script"), n.digestAlgorithm !== qw && _e("unsupported Bitcoin digest algorithm");
  const s = Xc(n.digest, "signingContext.digest", 64);
  return s !== t && _e("Bitcoin signing_context digest must match the sign request digest exactly"), {
    kind: Ww,
    network: n.network,
    unsignedTransaction: r,
    prevout: { amountSats: o, scriptPubKey: a },
    digestAlgorithm: qw,
    digest: s
  };
}
function Lk(e, t, n) {
  const r = z6(e, t), i = Kk(r.unsignedTransaction), o = Uint8Array.from(r.prevout.scriptPubKey.match(/../g), (b) => Number.parseInt(b, 16)), a = o.slice(2);
  let s;
  if (n !== void 0) {
    const b = Xc(n, "signing public key", 66);
    s = Uint8Array.from(b.match(/../g), (k) => Number.parseInt(k, 16)), s[0] !== 2 && s[0] !== 3 && _e("signing public key must be compressed secp256k1");
    const v = Kv(b);
    Go(a, v) || _e("prevout.scriptPubKey does not bind to the signing key's BIP86 output key");
  }
  if (s)
    for (const b of i.outputs)
      U6(s).some((v) => Go(v, b.scriptPubKey)) && _e("transaction sends to a same-key legacy or SegWit-v0 address this workflow cannot spend");
  const c = i.outputs.flatMap((b, v) => Go(b.scriptPubKey, o) ? [v] : []);
  c.length > 1 && _e("transaction may contain at most one same-key P2TR return output");
  const d = i.outputs.reduce((b, v) => b + v.amountSats, 0n), l = BigInt(r.prevout.amountSats) - d;
  l <= 0n && _e("transaction fee must be positive");
  const u = i.raw.length * 4 + 68, f = Math.ceil(u / 4);
  l > 10000n * BigInt(f) && _e("transaction fee rate exceeds the 10,000 sat/vB V1 safety ceiling");
  const p = J(R6(i, BigInt(r.prevout.amountSats), o));
  p !== r.digest && _e("Bitcoin signing_context digest does not match the independently computed BIP341 digest");
  const w = c.reduce((b, v) => b + i.outputs[v].amountSats, 0n), y = l > 100n * BigInt(f) || l * 100n > BigInt(r.prevout.amountSats) * 2n, g = BigInt(r.prevout.amountSats) - w;
  return {
    digest: p,
    display: L6(r, {
      transaction: i,
      outputKeyXOnly: a,
      feeSats: l,
      signedVsize: f,
      sameKeyOutputIndexes: c,
      highFeeWarning: y,
      netLeavingSats: g
    }),
    facts: {
      network: r.network,
      spendingAddress: Bs(r.network, o),
      inputTxid: J(i.prevoutHashLe.slice().reverse()),
      inputVout: i.prevoutIndex,
      inputAmountSats: BigInt(r.prevout.amountSats),
      outputs: i.outputs.map((b, v) => ({
        address: Bs(r.network, b.scriptPubKey),
        amountSats: b.amountSats,
        sameKey: c.includes(v)
      })),
      feeSats: l,
      feeRate: $k(l, f),
      signedVsize: f,
      netLeavingSats: g,
      highFeeWarning: y,
      sequence: i.sequence,
      signalsRbf: i.sequence === 4294967293,
      locktime: i.locktime,
      unsignedTxid: Uk(i),
      ...n !== void 0 ? { internalKeyXOnly: n.slice(2).toLowerCase() } : {},
      outputKeyXOnly: J(a),
      unsignedTransaction: r.unsignedTransaction,
      prevoutScriptPubKey: r.prevout.scriptPubKey
    },
    transaction: i,
    outputKeyXOnly: a
  };
}
const Xw = `avault-agent-operation:v1
`;
function To(e) {
  if (typeof e != "object" || e === null || Array.isArray(e)) throw new Error("signing context is malformed");
  return e;
}
function Jw(e) {
  return e.startsWith("0x") ? e.toLowerCase() : `0x${e.toLowerCase()}`;
}
function bu(e, t) {
  const n = Jw(e), r = Jw(t);
  if (n !== r)
    throw new Error("signing digest does not match verified context");
  return r.slice(2);
}
function Jc(e) {
  return typeof e == "bigint" ? e.toString() : typeof e == "string" || typeof e == "number" || typeof e == "boolean" ? String(e) : e == null ? "" : Zo(e);
}
function Zo(e) {
  if (typeof e == "bigint") return JSON.stringify(e.toString());
  if (e === null || typeof e != "object") return JSON.stringify(e);
  if (Array.isArray(e)) return `[${e.map(Zo).join(",")}]`;
  const t = e;
  return `{${Object.keys(t).sort().filter((n) => t[n] !== void 0).map((n) => `${JSON.stringify(n)}:${Zo(t[n])}`).join(",")}}`;
}
const H6 = pT([
  "function approve(address spender,uint256 amount)",
  // A common extension, not an EIP-20 method: the amount is added to the current allowance.
  "function increaseAllowance(address spender,uint256 addedValue)",
  "function transfer(address to,uint256 amount)",
  "function transferFrom(address from,address to,uint256 amount)",
  "function permit(address owner,address spender,uint256 value,uint256 deadline,uint8 v,bytes32 r,bytes32 s)",
  "function setApprovalForAll(address operator,bool approved)",
  "function safeTransferFrom(address from,address to,uint256 tokenId)",
  "function safeTransferFrom(address from,address to,uint256 tokenId,bytes data)"
]), N6 = {
  approve: "ERC-20/ERC-721 approve",
  increaseAllowance: "ERC-20 increaseAllowance (extension)",
  transfer: "ERC-20 transfer",
  transferFrom: "ERC-20/ERC-721 transferFrom",
  permit: "ERC-20 permit",
  setApprovalForAll: "ERC-721 setApprovalForAll",
  safeTransferFrom: "ERC-721 safeTransferFrom",
  safeTransferFromWithData: "ERC-721 safeTransferFrom"
}, M6 = new Map(
  H6.map((e) => {
    const t = e.name === "safeTransferFrom" && e.inputs.length === 4 ? "safeTransferFromWithData" : e.name;
    return [g5(e), { call: t, item: e }];
  })
);
function D6(e) {
  return `${e.name}(${e.inputs.map((t) => t.type).join(",")})`;
}
function F6(e) {
  if (e == null || e === "" || e === "0x") return "0x";
  if (typeof e != "string" || !/^0x[0-9a-fA-F]*$/.test(e) || e.length % 2 !== 0)
    throw new Error("EVM transaction calldata is malformed");
  return e.toLowerCase();
}
const j6 = /* @__PURE__ */ new Set([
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
]), V6 = /* @__PURE__ */ new Set(["domain", "types", "primaryType", "message"]);
function vu(e, t, n) {
  const r = Object.keys(e).filter((i) => !t.has(i));
  if (r.length > 0)
    throw new Error(`${n} carries unsupported field: ${r.sort().join(", ")}`);
}
function zk(e) {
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
function W6(e, t) {
  if (t.chainId === void 0 || t.chainId === null || t.chainId === "")
    throw new Error("EVM transaction chain id is required");
  if (String(t.chainId) !== String(e.chainId))
    throw new Error("EVM transaction chain id mismatch");
}
function q6(e) {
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
function G6(e) {
  if (e.length < 10) return null;
  const t = M6.get(e.slice(0, 10));
  if (!t) return null;
  let n;
  try {
    if (n = S5(t.item.inputs, `0x${e.slice(10)}`), fh(t.item.inputs, n).toLowerCase() !== `0x${e.slice(10)}`) return null;
  } catch {
    return null;
  }
  return {
    call: t.call,
    signature: D6(t.item),
    arguments: t.item.inputs.map((r, i) => ({
      name: r.name ?? `arg${i}`,
      type: r.type,
      value: Jc(n[i])
    }))
  };
}
function Z6(e, t, n) {
  const r = zk(e), i = F6(e.data), o = (c) => (t[c] === void 0 ? 0n : t[c]).toString(), a = e.to === void 0 || e.to === null || e.to === "" ? null : String(e.to), s = a === null ? null : G6(i);
  return {
    chainId: o("chainId"),
    type: r,
    to: a,
    value: o("value"),
    nonce: o("nonce"),
    gas: o("gas"),
    ...r === "legacy" ? { gasPrice: o("gasPrice") } : { maxFeePerGas: o("maxFeePerGas"), maxPriorityFeePerGas: o("maxPriorityFeePerGas") },
    selector: i === "0x" ? null : i.slice(0, 10),
    unsignedTransactionHex: n,
    calldata: i,
    calldataBytes: (i.length - 2) / 2,
    decoded: s,
    blindSigning: i !== "0x" && s === null
  };
}
function Y6(e) {
  const t = [ne("evm.title", { chainId: e.chainId })];
  if (e.blindSigning && t.push(ne("sign.blindNotice")), t.push(
    ne("evm.type", { type: e.type }),
    e.to === null ? ne("evm.contractCreation") : ne("evm.to", { to: e.to }),
    ne("evm.value", { value: e.value }),
    ne("evm.nonce", { value: e.nonce }),
    ne("evm.gas", { value: e.gas })
  ), e.gasPrice !== void 0 && t.push(ne("evm.gasPrice", { value: e.gasPrice })), e.maxFeePerGas !== void 0 && t.push(ne("evm.maxFeePerGas", { value: e.maxFeePerGas })), e.maxPriorityFeePerGas !== void 0 && t.push(ne("evm.maxPriorityFeePerGas", { value: e.maxPriorityFeePerGas })), e.decoded) {
    t.push(ne("evm.call", { call: `${N6[e.decoded.call]} ${e.decoded.signature}` }));
    for (const n of e.decoded.arguments) t.push(`  ${n.name} (${n.type}): ${n.value}`);
  }
  return t.push(
    e.selector === null ? ne("evm.selectorNone") : ne("evm.selector", { selector: e.selector }),
    e.calldata === "0x" ? ne("evm.calldataNone") : ne("evm.calldata", { bytes: e.calldataBytes, calldata: e.calldata })
  ), t.join(`
`);
}
function X6(e) {
  wn(e);
  const t = To(e), n = {
    "evm-transaction": ["kind", "chainId", "unsignedTransaction", "digestAlgorithm", "digest"],
    "eip-712-typed-data": ["kind", "typedData", "digestAlgorithm", "digest"],
    "avault-agent-operation": ["kind", "canonicalPreimage", "digestAlgorithm", "digest"],
    "bitcoin-taproot-keypath-v1": ["kind", "network", "unsignedTransaction", "prevout", "digestAlgorithm", "digest"]
  }, r = Object.hasOwn(n, e.kind) ? n[e.kind] : void 0;
  if (!r) throw new Error("unsupported signing context");
  if (vu(t, new Set(r), "signing context"), typeof e.digest != "string" || !/^(?:0x)?[0-9a-fA-F]{64}$/.test(e.digest))
    throw new Error("signing context digest must be 32 bytes");
  switch (e.kind) {
    case "evm-transaction": {
      if (e.digestAlgorithm !== "keccak256") throw new Error("unsupported EVM digest algorithm");
      const i = To(e.unsignedTransaction);
      vu(i, j6, "EVM transaction"), W6(e, i), zk(i);
      const o = q6(i), a = c6(o), s = bu(e.digest, qn(a)), c = Z6(i, o, a);
      if (S6(a) !== c.type) throw new Error("EVM transaction type does not match its serialization");
      return {
        digest: s,
        challenge: an(s),
        display: Y6(c),
        evm: c
      };
    }
    case "eip-712-typed-data": {
      if (e.digestAlgorithm !== "eip712") throw new Error("unsupported EIP-712 digest algorithm");
      const i = To(e.typedData);
      vu(i, V6, "EIP-712 typed data");
      const o = To(i.domain);
      if (o.chainId === void 0 || o.verifyingContract === void 0)
        throw new Error("EIP-712 domain must include chainId and verifyingContract");
      const a = bu(e.digest, v6(i));
      return {
        digest: a,
        challenge: an(a),
        display: [
          "EIP-712 typed data",
          `domain.chainId: ${Jc(o.chainId)}`,
          `domain.verifyingContract: ${Jc(o.verifyingContract)}`,
          `domain: ${Zo(o)}`,
          `types: ${Zo(To(i.types))}`,
          `primaryType: ${Jc(i.primaryType)}`,
          `message: ${Zo(To(i.message))}`
        ].join(`
`),
        typedData: i
      };
    }
    case "avault-agent-operation": {
      if (e.digestAlgorithm !== "avault-operation-hash-v1") throw new Error("unsupported avault digest algorithm");
      if (typeof e.canonicalPreimage != "string" || !e.canonicalPreimage.startsWith(Xw) || e.canonicalPreimage.slice(Xw.length).trim().length === 0)
        throw new Error("canonical preimage must start with avault-agent-operation:v1\\n followed by operation text; recreate the request");
      const i = bu(e.digest, $E(ue(new TextEncoder().encode(e.canonicalPreimage))));
      return {
        digest: i,
        challenge: an(i),
        display: ["Avault agent operation", e.canonicalPreimage].join(`
`)
      };
    }
    case "bitcoin-taproot-keypath-v1": {
      const i = Lk(e, e.digest);
      return {
        digest: i.digest,
        challenge: an(i.digest),
        display: i.display
      };
    }
    default:
      throw new Error("unsupported signing context");
  }
}
function Qc(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) return;
  const t = e.messageHex;
  if (typeof t == "string")
    try {
      cb(t);
    } catch {
      throw new h("invalid_payload", "signing messageHex exceeds the 1 MiB decoded limit");
    }
}
function Rl(e) {
  if (Qc(e), wn(e), !e || typeof e != "object" || Array.isArray(e)) throw new h("invalid_payload", "Solana signing context must be an object");
  const t = e;
  if (t.kind !== "solana-transaction-v1" || Object.keys(t).some((n) => n !== "kind" && n !== "messageHex") || typeof t.messageHex != "string" || t.messageHex.length === 0 || t.messageHex.length % 2 !== 0 || !/^[0-9a-f]+$/.test(t.messageHex))
    throw new h("invalid_payload", "Solana context requires only kind and nonempty lowercase even messageHex; no digest alias");
  return { kind: "solana-transaction-v1", messageHex: t.messageHex };
}
function J6(e, t, n) {
  if (n.kind !== "keypair" || !n.publicKey) throw new Error("protected signing requires a keypair protected record");
  const r = Br(n.curve);
  if (e === ws || t.kind === "solana-transaction-v1" || r === "ed25519") {
    if (e !== ws || t.kind !== "solana-transaction-v1" || r !== "ed25519")
      throw new h("invalid_payload", "Ed25519 signing requires an Ed25519 record, ed25519 scheme and Solana context together");
    Rl(t);
  }
}
const Ws = 1048576, Q6 = ["bitcoin-p2pkh-v1", "bitcoin-p2wpkh-v1"];
function Bt(e, t, n, r) {
  if (typeof e != "string" || e.length === 0 || e.length > t * 2 || e.length % 2 || r !== void 0 && e.length !== r * 2) throw new h("invalid_payload", `${n} has an invalid hexadecimal size`);
  for (let i = 0; i < e.length; i++) {
    const o = e.charCodeAt(i);
    if (!(o >= 48 && o <= 57) && !(o >= 97 && o <= 102)) throw new h("invalid_payload", `${n} must be lowercase hexadecimal`);
  }
  return e;
}
const Qw = 524288, e3 = 4718592, t3 = 2162688;
function et(e) {
  throw new h("invalid_payload", `Bitcoin resource limit: ${e}`);
}
function Oe(e, t) {
  if (!(!e || typeof e != "object"))
    return Object.getOwnPropertyDescriptor(e, t)?.value;
}
function Vd(e, t) {
  return !!e && typeof e == "object" && Object.hasOwn(e, t);
}
function n3(e) {
  return Q6.includes(Oe(e, "kind")) || Vd(Oe(e, "prevout"), "parentTransaction");
}
function Hk(e, t) {
  if (!e || typeof e != "object") return;
  const n = Oe(e, "prevout");
  Vd(n, "parentTransaction") && (Bt(Oe(n, "parentTransaction"), Ws, "parentTransaction"), t.set(n, "parentTransaction"));
  const r = Oe(e, "unsignedTransaction");
  r !== void 0 && Bt(r, 137, "unsignedTransaction");
  const i = Oe(e, "digest");
  i !== void 0 && Bt(i, 32, "digest", 32);
  const o = Oe(n, "txid");
  o !== void 0 && Bt(o, 32, "parent txid", 32);
  const a = Oe(n, "scriptPubKey");
  a !== void 0 && Bt(a, 25, "prevout script");
}
function bh(e, t, n, r = 2) {
  let i = 0, o = 0, a = 0, s = 0, c = 0;
  const d = /* @__PURE__ */ new Set();
  function l(p, w = !1) {
    i += p, w || (o += p), (i > n || o > Qw) && et("canonical byte budget exceeded");
  }
  function u(p, w = !1) {
    p.length > (w ? Ws * 2 : Qw) && et("string size exceeded"), l(2);
    for (let y = 0; y < p.length; y++) {
      const g = p.charCodeAt(y);
      let b;
      if (g === 34 || g === 92 || g === 8 || g === 9 || g === 10 || g === 12 || g === 13) b = 2;
      else if (g < 32) b = 6;
      else if (g < 128) b = 1;
      else if (g < 2048) b = 2;
      else if (g >= 55296 && g <= 56319) {
        const v = p.charCodeAt(++y);
        v >= 56320 && v <= 57343 || et("unpaired Unicode surrogate"), b = 4;
      } else
        g >= 56320 && g <= 57343 && et("unpaired Unicode surrogate"), b = 3;
      l(b, w);
    }
  }
  const f = [{ value: e, depth: 0 }];
  for (; f.length; ) {
    const p = f.pop();
    if ("exit" in p) {
      d.delete(p.exit);
      continue;
    }
    (++a > 4096 || p.depth > 16) && et("node/depth budget exceeded");
    const w = p.value;
    if (w === null) {
      l(4);
      continue;
    }
    if (typeof w == "boolean") {
      l(w ? 4 : 5);
      continue;
    }
    if (typeof w == "number") {
      Number.isSafeInteger(w) || et("numbers must be safe integers"), l(String(w).length);
      continue;
    }
    if (typeof w == "string") {
      p.proof && (++s > r || (c += w.length) > 4194304) && et("proof-copy budget exceeded"), u(w, p.proof);
      continue;
    }
    (!w || typeof w != "object") && et("only JSON values are permitted"), d.has(w) && et("cyclic structure");
    const y = Array.isArray(w);
    !y && Object.getPrototypeOf(w) !== Object.prototype && Object.getPrototypeOf(w) !== null && et("only plain JSON objects are permitted"), y && w.length > 2048 && et("array size/shape exceeded"), d.add(w), f.push({ exit: w });
    const g = Reflect.ownKeys(w);
    if (y) {
      g.length !== w.length + 1 && et("array size/shape exceeded"), l(2 + Math.max(0, w.length - 1));
      for (let b = w.length - 1; b >= 0; b--) {
        const v = Object.getOwnPropertyDescriptor(w, String(b));
        (!v || !("value" in v) || !v.enumerable) && et("array accessors/holes are not JSON"), f.push({ value: v.value, depth: p.depth + 1 });
      }
    } else {
      g.length > 128 && et("object field budget exceeded");
      const b = [];
      for (const v of g) {
        typeof v != "string" && et("symbol fields are not JSON");
        const k = Object.getOwnPropertyDescriptor(w, v);
        (!("value" in k) || !k.enumerable) && et("accessor/nonenumerable fields are not JSON"), b.push([v, k.value]);
      }
      l(2 + Math.max(0, b.length - 1));
      for (const [v, k] of b) {
        u(v), l(1), v === "parentTransaction" && t.get(w) !== v && et("additional embedded proof copy");
        const m = t.get(w) === v;
        m && typeof k != "string" && et("proof must be a string"), f.push({ value: k, depth: p.depth + 1, proof: m });
      }
    }
  }
}
function Nk(e) {
  const t = /* @__PURE__ */ new Map();
  Hk(e, t), bh(e, t, Oe(e, "kind") === "bitcoin-p2wpkh-v1" ? 4096 : t3);
}
function r3(e) {
  const t = Oe(Oe(e, "context"), "release"), n = Oe(e, "delivery"), r = Oe(Oe(n, "operation_context"), "release"), i = [Oe(e, "signingContext"), Oe(e, "signing_context"), Oe(t, "signingContext"), Oe(n, "signing_context"), Oe(r, "signingContext")];
  if (!i.some(n3)) return;
  Vd(e, "signingContext") && Vd(e, "signing_context") && et("multiple direct context aliases");
  const o = /* @__PURE__ */ new Map();
  for (const s of i) Hk(s, o);
  const a = Oe(Oe(e, "material"), "envelope");
  if (a && typeof a == "object") {
    const s = Reflect.ownKeys(a);
    s.length > 128 && et("material envelope field budget exceeded");
    for (const c of s) {
      const d = Object.getOwnPropertyDescriptor(a, c)?.value;
      typeof d == "string" && d.length > 262144 && et("material envelope string exceeded");
    }
  }
  bh(e, o, e3);
  for (const s of i) s !== void 0 && Nk(s);
}
const i3 = ["review.kind.bitcoinLegacyTransfer", "review.kind.bitcoinNativeTransfer"], o3 = 2621440;
function Mk(e) {
  const t = Oe(e, "review");
  if (!i3.includes(Oe(t, "kind"))) return;
  const n = Oe(t, "details"), r = /* @__PURE__ */ new Map();
  if (Array.isArray(n) && n.length <= 16)
    for (let i = 0; i < n.length; i++) {
      const o = Oe(Oe(n, String(i)), "fields");
      if (!(!Array.isArray(o) || o.length > 512))
        for (let a = 0; a < o.length; a++) {
          const s = Oe(o, String(a));
          Oe(s, "label") === "review.field.parentTransaction" && (Bt(Oe(s, "value"), Ws, "parentTransaction"), r.set(s, "value"));
        }
    }
  bh(e, r, o3, 1);
}
function Ei(e) {
  if (!e || typeof e != "object") return !1;
  const t = e.kind;
  return t === "bitcoin-p2pkh-v1" || t === "bitcoin-p2wpkh-v1";
}
function Te(e) {
  throw new h("invalid_payload", e);
}
function eg(e, t) {
  return (!e || typeof e != "object" || Array.isArray(e)) && Te(`${t} must be an object`), e;
}
function tg(e, t, n) {
  (Object.keys(e).length !== t.length || t.some((r) => !Object.hasOwn(e, r))) && Te(`${n} has unsupported or missing fields`);
}
function ng(e, t, n, r) {
  return (typeof e != "number" || !Number.isSafeInteger(e) || e < t || e > n) && Te(`${r} is outside its integer range`), e;
}
function zo(e) {
  return ue(ue(e));
}
function Ef(e) {
  return J(zo(e).reverse());
}
function vh(e) {
  Bt(e, 33, "selected public key", 33), /^(02|03)/.test(e) || Te("selected public key must be compressed secp256k1");
  const t = Qe(e);
  try {
    Pe.Point.fromBytes(t).assertValidity();
  } catch {
    Te("selected public key is not a secp256k1 point");
  }
  return t;
}
function Bc(e) {
  const t = Af(vh(e));
  return {
    p2pkh: je(new Uint8Array([118, 169, 20]), t, new Uint8Array([136, 172])),
    p2wpkh: je(new Uint8Array([0, 20]), t),
    p2tr: je(new Uint8Array([81, 32]), Kv(e))
  };
}
function a3(e) {
  const t = Bt(e, Ws, "parentTransaction"), n = Qe(t);
  let r = 0;
  function i(f) {
    (!Number.isSafeInteger(f) || f < 0 || f > n.length - r) && Te("funding transaction is truncated");
    const p = n.subarray(r, r + f);
    return r += f, p;
  }
  function o(f) {
    const p = i(f);
    let w = 0n;
    for (let y = 0; y < f; y++) w |= BigInt(p[y]) << BigInt(y * 8);
    return w;
  }
  function a(f, p) {
    const w = i(1)[0], y = w < 253 ? BigInt(w) : o(w === 253 ? 2 : w === 254 ? 4 : 8);
    return (w === 253 && y < 253n || w === 254 && y < 65536n || w === 255 && y < 4294967296n) && Te(`funding ${p} has a nonminimal CompactSize`), (y > BigInt(Number.MAX_SAFE_INTEGER) || y > BigInt(f)) && Te(`funding ${p} exceeds its bound`), Number(y);
  }
  i(4);
  const s = a(128, "input count");
  s === 0 && Te("funding transaction must have 1..128 inputs, without witness serialization");
  for (let f = 0; f < s; f++)
    i(36), i(a(1e4, "input script length")), i(4);
  const c = a(128, "output count");
  c === 0 && Te("funding transaction must have 1..128 outputs");
  const d = [];
  let l = 0n;
  for (let f = 0; f < c; f++) {
    const p = o(8);
    l += p, (p > ha || l > ha) && Te("funding output amount/total exceeds the Bitcoin money range");
    const w = i(a(1e4, "output script length"));
    d.push({ amountSats: p, scriptPubKey: w });
  }
  i(4), r !== n.length && Te("funding transaction has trailing bytes or witnesses");
  const u = zo(n);
  return { raw: n, outputs: d, hash: u, txid: J(u.slice().reverse()) };
}
function s3(e, t) {
  Nk(e);
  const n = eg(e, "Bitcoin signingContext"), r = eg(n.prevout, "Bitcoin prevout");
  Object.hasOwn(r, "parentTransaction") && Bt(r.parentTransaction, Ws, "parentTransaction"), tg(n, ["kind", "addressType", "network", "unsignedTransaction", "prevout", "sighashType", "digestAlgorithm", "digest"], "Bitcoin signingContext");
  const i = n.kind === "bitcoin-p2pkh-v1";
  return (!i && n.kind !== "bitcoin-p2wpkh-v1" || n.addressType !== (i ? "p2pkh" : "p2wpkh") || n.digestAlgorithm !== (i ? "bitcoin-legacy-sighash-all" : "bitcoin-bip143-sighash-all") || n.sighashType !== 1) && Te("Bitcoin context kind/type/algorithm/SIGHASH_ALL mismatch"), Tk.includes(n.network) || Te("Bitcoin network is invalid"), Bt(n.unsignedTransaction, 137, "unsignedTransaction"), Bt(n.digest, 32, "digest", 32), n.digest !== t && Te("Bitcoin context digest differs from request digest"), tg(r, i ? ["parentTransaction", "txid", "vout", "amountSats", "scriptPubKey"] : ["amountSats", "scriptPubKey"], "Bitcoin prevout"), ng(r.amountSats, 1, Number(ha), "prevout amount"), Bt(r.scriptPubKey, i ? 25 : 22, "prevout script", i ? 25 : 22), i && (Bt(r.txid, 32, "parent txid", 32), ng(r.vout, 0, 4294967295, "prevout vout")), n;
}
function c3(e) {
  return je(...e.outputs.map((t) => je(jd(t.amountSats), new Uint8Array([t.scriptPubKey.length]), t.scriptPubKey)));
}
function d3(e, t, n, r) {
  t !== "p2pkh" && t !== "p2wpkh" && Te("unsupported ECDSA Bitcoin type");
  const i = je(e.prevoutHashLe, Tt(e.prevoutIndex)), o = je(new Uint8Array([r.length]), r), a = c3(e), s = t === "p2pkh" ? je(Tt(2), new Uint8Array([1]), i, o, Tt(e.sequence), new Uint8Array([e.outputs.length]), a, Tt(e.locktime), Tt(1)) : je(Tt(2), zo(i), zo(Tt(e.sequence)), i, o, jd(n), Tt(e.sequence), zo(a), Tt(e.locktime), Tt(1));
  return J(zo(s));
}
function l3(e, t) {
  return e === "p2pkh" ? { min: t + 44, max: t + 107 } : { min: Math.ceil((4 * t + 47) / 4), max: Math.ceil((4 * t + 110) / 4) };
}
function Dk(e, t, n) {
  const r = 100n * e / BigInt(n), i = (100n * e + BigInt(t) - 1n) / BigInt(t), o = (a) => `${a / 100n}.${(a % 100n).toString().padStart(2, "0")}`;
  return { lo100: r, hi100: i, lower: o(r), upper: o(i) };
}
function Fk(e, t, n) {
  return e <= 0n && Te("transaction fee must be positive"), e > 10000n * BigInt(n) && Te("transaction fee exceeds the conservative 10,000 sat/vB ceiling"), e > 100n * BigInt(n) || 100n * e > 2n * t;
}
function jk(e, t, n, r) {
  const i = s3(e, t), o = Kk(i.unsignedTransaction), a = Bc(n), s = a[i.addressType];
  let c;
  if (i.kind === "bitcoin-p2pkh-v1") {
    const v = i.prevout;
    c = a3(v.parentTransaction), (!Go(o.prevoutHashLe, c.hash) || v.txid !== c.txid || v.vout !== o.prevoutIndex || v.vout >= c.outputs.length) && Te("Legacy parent txid/outpoint/vout mismatch");
    const k = c.outputs[v.vout];
    (k.amountSats <= 0n || k.amountSats !== BigInt(v.amountSats) || J(k.scriptPubKey) !== v.scriptPubKey) && Te("Legacy selected parent amount/script mismatch");
  }
  i.prevout.scriptPubKey !== J(s) && Te("prevout script does not match the selected key/type");
  const d = d3(o, i.addressType, BigInt(i.prevout.amountSats), a.p2pkh);
  d !== i.digest && Te("Bitcoin digest differs from independently computed SIGHASH_ALL");
  const l = r ?? { p2pkh: n, p2wpkh: n, p2tr: n };
  l[i.addressType] !== n && Te("selected BTC purpose point differs from selected key");
  const u = r ? [Bc(l.p2pkh).p2pkh, Bc(l.p2wpkh).p2wpkh, Bc(l.p2tr).p2tr] : Object.values(a), f = o.outputs.flatMap((v, k) => u.some((m) => Go(m, v.scriptPubKey)) ? [k] : []);
  f.length > 1 && Te("transaction must not have more than one same-key/account return OUTPUT");
  const p = BigInt(i.prevout.amountSats), w = p - o.outputs.reduce((v, k) => v + k.amountSats, 0n), y = l3(i.addressType, o.raw.length), g = Fk(w, p, y.min), b = f.length ? o.outputs[f[0]].amountSats : 0n;
  return {
    context: i,
    transaction: o,
    digest: d,
    publicKey: n,
    facts: {
      network: i.network,
      addressType: i.addressType,
      spendingAddress: Bs(i.network, s),
      inputTxid: J(o.prevoutHashLe.slice().reverse()),
      inputVout: o.prevoutIndex,
      inputAmountSats: p,
      prevoutScriptPubKey: i.prevout.scriptPubKey,
      scriptCode: J(a.p2pkh),
      serializedScriptCode: `19${J(a.p2pkh)}`,
      outputs: o.outputs.map((v, k) => ({ index: k, address: Bs(i.network, v.scriptPubKey), kind: v.kind, amountSats: v.amountSats, scriptPubKey: J(v.scriptPubKey), returned: f.includes(k) })),
      feeSats: w,
      vsize: y,
      rate: Dk(w, y.min, y.max),
      highFeeWarning: g,
      returnedSats: b,
      netLeavingSats: p - b,
      sequence: o.sequence,
      signalsRbf: o.sequence === 4294967293,
      locktime: o.locktime,
      unsignedTransaction: i.unsignedTransaction,
      unsignedTemplateHash: Ef(o.raw),
      ...c ? { parent: { transaction: i.kind === "bitcoin-p2pkh-v1" ? i.prevout.parentTransaction : "", txid: c.txid, byteLength: c.raw.length } } : {}
    }
  };
}
function u3(e, t, n) {
  const r = Bt(e, 71, "DER signature");
  r.length < 16 && Te("DER signature must be 8..71 bytes"), Bt(t, 32, "digest", 32);
  const i = vh(n), o = Qe(r);
  try {
    const a = Pe.Signature.fromBytes(o, "der");
    (a.r <= 0n || a.s <= 0n || a.hasHighS() || !Go(a.toBytes("der"), o) || !Pe.verify(o, Qe(t), i, { prehash: !1, lowS: !0, format: "der" })) && Te("invalid strict low-S DER signature for selected point/digest");
  } catch {
    Te("invalid strict low-S DER signature for selected point/digest");
  }
  return o;
}
function f3(e, t, n, r, i) {
  const o = jk(e, t, n, i), a = u3(r, o.digest, n), s = o.transaction, c = vh(n), d = je(a, new Uint8Array([1]));
  let l, u;
  if (o.context.addressType === "p2pkh") {
    const w = je(new Uint8Array([d.length]), d, new Uint8Array([33]), c);
    l = je(s.raw.subarray(0, 41), new Uint8Array([w.length]), w, s.raw.subarray(42)), u = 4 * l.length, l.length !== s.raw.length + a.length + 36 && Te("Legacy signed size closure failed");
  } else {
    const w = je(new Uint8Array([2, d.length]), d, new Uint8Array([33]), c);
    l = je(s.raw.subarray(0, 4), new Uint8Array([0, 1]), s.raw.subarray(4, s.raw.length - 4), w, s.raw.subarray(s.raw.length - 4)), u = 3 * s.raw.length + l.length, u !== 4 * s.raw.length + a.length + 39 && Te("Native signed weight closure failed");
  }
  const f = Math.ceil(u / 4);
  (f < o.facts.vsize.min || f > o.facts.vsize.max) && Te("signed vsize is outside its conservative range");
  const p = Fk(o.facts.feeSats, o.facts.inputAmountSats, f);
  return {
    signature: J(a),
    signedTransaction: J(l),
    weight: u,
    vsize: f,
    txid: Ef(o.context.addressType === "p2wpkh" ? s.raw : l),
    wtxid: Ef(l),
    feeSats: o.facts.feeSats,
    rate: Dk(o.facts.feeSats, f, f),
    highFeeWarning: p || o.facts.highFeeWarning
  };
}
const ed = Object.freeze({
  // The source now includes authenticated fresh-UV/key proof and one-sign local
  // closure for BOTH new kinds. Release/pin registry enablement remains separate.
  ordinaryInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  hdInputTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"]),
  ecdsaReturnTypes: Object.freeze(["p2pkh", "p2wpkh", "p2tr"])
});
function p3(e = ed) {
  return ["p2pkh", "p2wpkh", "p2tr"].every((t) => e.ordinaryInputTypes.includes(t));
}
const Vk = "11111111111111111111111111111111", Wk = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", h3 = "SysvarRecentB1ockHashes11111111111111111111", y3 = 2, w3 = 4, g3 = 3, m3 = 12;
function Er(e) {
  return { decoded: null, undecodedReason: e };
}
function qk(e, t) {
  let n = 0n;
  for (let r = 7; r >= 0; r -= 1) n = n << 8n | BigInt(e[t + r]);
  return n.toString();
}
function kh(e) {
  const t = [];
  for (const n of e) {
    if (n.source !== "static") return null;
    t.push(n.address);
  }
  return t;
}
function b3(e, t) {
  const n = t.length >= 4 ? (t[0] | t[1] << 8 | t[2] << 16 | t[3] << 24) >>> 0 : -1;
  return n === y3 && t.length === 12 ? v3(e, t) : n === w3 && t.length === 4 ? k3(e) : Er("unsupported_instruction");
}
function v3(e, t) {
  if (e.length !== 2) return Er("unsupported_instruction");
  const n = kh(e);
  if (!n) return Er("unresolved_account");
  const [r, i] = n;
  return { decoded: { kind: "system-transfer", source: r, destination: i, lamports: qk(t, 4) }, undecodedReason: null };
}
function k3(e) {
  if (e.length !== 3) return Er("unsupported_instruction");
  const t = kh(e);
  if (!t) return Er("unresolved_account");
  const [n, r, i] = t;
  return r !== h3 ? Er("unsupported_instruction") : { decoded: { kind: "system-advance-nonce", nonceAccount: n, recentBlockhashesSysvar: r, nonceAuthority: i }, undecodedReason: null };
}
function x3(e, t) {
  const n = t.length === 9 && t[0] === g3 && e.length === 3, r = t.length === 10 && t[0] === m3 && e.length === 4;
  if (!n && !r) return Er("unsupported_instruction");
  const i = kh(e);
  if (!i) return Er("unresolved_account");
  const o = qk(t, 1);
  if (n) {
    const [l, u, f] = i;
    return { decoded: { kind: "spl-transfer", sourceTokenAccount: l, destinationTokenAccount: u, authority: f, amount: o }, undecodedReason: null };
  }
  const [a, s, c, d] = i;
  return {
    decoded: { kind: "spl-transfer-checked", sourceTokenAccount: a, mint: s, destinationTokenAccount: c, authority: d, amount: o, decimals: t[9] },
    undecodedReason: null
  };
}
function _3(e, t, n) {
  return e === Vk ? b3(t, n) : e === Wk ? x3(t, n) : Er("unsupported_program");
}
const S3 = 32, ku = 512, La = 256, rg = 8, Gk = 3, Zk = /* @__PURE__ */ new Map([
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
]), Yk = /* @__PURE__ */ new Set(["1", "10", "8453", "42161", "11155111", "11155420", "84532", "421614"]);
function Xk(e) {
  return Zk.has(e) ? [] : ["review.note.unknownChain"];
}
function Jk(e) {
  const t = Zk.get(e);
  return t === void 0 ? e : `${e} · ${t}`;
}
function Wd(e) {
  return typeof e == "object" && e !== null && !Array.isArray(e);
}
function Qk(e) {
  if (typeof e == "bigint") return e;
  if (typeof e != "string" && typeof e != "number" && typeof e != "boolean" && !Array.isArray(e)) return null;
  try {
    return BigInt(e);
  } catch {
    return null;
  }
}
function wi(e, t) {
  if (/^u?int\d*$/.test(e)) {
    const n = Qk(t);
    return n === null ? JSON.stringify(t) ?? String(t) : n.toString();
  }
  return typeof t == "string" ? t : JSON.stringify(t) ?? String(t);
}
class ig extends Error {
}
function qd(e, t, n, r, i, o) {
  if (i > S3) {
    o.omitted += 1;
    return;
  }
  const a = e[t];
  if (a !== void 0) {
    if (!Object.hasOwn(e, t) || !Array.isArray(a) || n === null || n === void 0) throw new ig(r);
    const s = Object(n), c = new Set(a.map((d) => d.name));
    for (const d of a) qd(e, d.type, s[d.name], r ? `${r}.${d.name}` : d.name, i + 1, o);
    if (typeof n == "object")
      for (const d of Object.keys(n)) c.has(d) || o.uncovered.push(r ? `${r}.${d}` : d);
    return;
  }
  if (t !== "bytes" && t !== "string" && t.endsWith("]")) {
    if (!Array.isArray(n)) throw new ig(r);
    const s = t.slice(0, t.lastIndexOf("["));
    n.length === 0 && o.covered.push({ path: r, type: t, value: "[]" }), n.forEach((c, d) => qd(e, s, c, `${r}[${d}]`, i + 1, o));
    return;
  }
  o.covered.push({ path: r, type: t, value: wi(t, n) });
}
function A3(e, t) {
  const n = /* @__PURE__ */ new Set(), r = (i) => {
    const o = /^\w*/.exec(i)[0];
    if (!(n.has(o) || !e[o])) {
      n.add(o);
      for (const a of e[o]) r(a.type);
    }
  };
  return r(t), n;
}
const ex = [["token", "address"], ["amount", "uint160"], ["expiration", "uint48"], ["nonce", "uint48"]], tx = [["token", "address"], ["amount", "uint256"]], E3 = { primaryType: "Permit", types: { Permit: [["owner", "address"], ["spender", "address"], ["value", "uint256"], ["nonce", "uint256"], ["deadline", "uint256"]] } }, I3 = { primaryType: "PermitSingle", types: { PermitSingle: [["details", "PermitDetails"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: ex } }, P3 = { primaryType: "PermitBatch", types: { PermitBatch: [["details", "PermitDetails[]"], ["spender", "address"], ["sigDeadline", "uint256"]], PermitDetails: ex } }, C3 = {
  primaryType: "PermitTransferFrom",
  types: { PermitTransferFrom: [["permitted", "TokenPermissions"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: tx }
}, T3 = {
  primaryType: "PermitBatchTransferFrom",
  types: { PermitBatchTransferFrom: [["permitted", "TokenPermissions[]"], ["spender", "address"], ["nonce", "uint256"], ["deadline", "uint256"]], TokenPermissions: tx }
};
function za(e, t, n) {
  if (t !== n.primaryType) return !1;
  const r = A3(e, t), i = Object.keys(n.types);
  return r.size !== i.length || !i.every((o) => r.has(o)) ? !1 : i.every((o) => {
    const a = e[o], s = n.types[o];
    return Array.isArray(a) && a.length === s.length && a.every((c, d) => c.name === s[d][0] && c.type === s[d][1]);
  });
}
const og = (1n << 256n) - 1n, O3 = (1n << 160n) - 1n;
function xu(e, t, n, r, i) {
  const o = Qk(t), a = o === n;
  return {
    field: {
      label: e,
      ...i === void 0 ? {} : { index: i },
      value: o === null ? wi("string", t) : o.toString(),
      ...a ? { shownAs: r, notes: ["review.note.exactInDetails"] } : { notes: ["review.note.rawTokenUnits"] }
    },
    isMax: a
  };
}
function Bi(e) {
  return typeof e == "string" ? e : wi("string", e);
}
function _u(e, t, n) {
  return { label: e, value: wi("uint256", t), time: "unix-seconds", notes: [n] };
}
function ag(e) {
  const t = e.filter((o) => o.isMax), n = e.filter((o) => !o.isMax), r = n.slice(0, Math.max(0, Gk - t.length)), i = n.length - r.length;
  return {
    rows: [
      ...[...t, ...r].flatMap((o) => o.rows()),
      ...i > 0 ? [{ label: "review.field.moreTokens", value: "", notes: [{ key: "review.note.moreEntriesInDetails", count: i }] }] : []
    ],
    maxima: t.length
  };
}
function sg(e, t, n, r) {
  return t.maxima <= Gk ? [e, ...t.rows, r] : [
    e,
    { label: "review.field.maxEntries", value: String(t.maxima), notes: [{ key: "review.note.ofEntries", count: n }] },
    r,
    ...t.rows
  ];
}
function R3(e, t, n) {
  const r = ["review.warning.tokenAuthorization"];
  if (za(e, t, E3)) {
    const a = xu("review.field.permitAmount", n.value, og, "review.value.unlimited");
    return {
      kind: "review.kind.erc2612Permit",
      warnings: a.isMax ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: [
        { label: "review.field.spender", value: Bi(n.spender), elide: !0 },
        a.field,
        _u("review.field.permitDeadline", n.deadline, "review.note.permitDeadline")
      ],
      identity: [
        { label: "review.field.permitOwner", value: Bi(n.owner), elide: !0 },
        { label: "review.field.permitNonce", value: wi("uint256", n.nonce) }
      ]
    };
  }
  const i = za(e, t, I3);
  if (i || za(e, t, P3)) {
    const a = i ? [n.details] : Array.isArray(n.details) ? n.details : [], s = ag(a.map((c, d) => {
      const l = Wd(c) ? c : {}, u = xu("review.field.permitTokenAmount", l.amount, O3, "review.value.unlimited", d + 1);
      return {
        isMax: u.isMax,
        rows: () => [
          u.field,
          { label: "review.field.permitToken", index: d + 1, value: Bi(l.token), elide: !0 },
          { label: "review.field.permitExpiration", index: d + 1, value: wi("uint48", l.expiration), notes: ["review.note.permit2Expiration"] }
        ]
      };
    }));
    return {
      kind: "review.kind.permit2Allowance",
      warnings: s.maxima > 0 ? [...r, "review.warning.unlimitedAllowance"] : r,
      summary: sg(
        { label: "review.field.spender", value: Bi(n.spender), elide: !0 },
        s,
        a.length,
        _u("review.field.signatureDeadline", n.sigDeadline, "review.note.signatureDeadline")
      ),
      identity: []
    };
  }
  const o = za(e, t, C3);
  if (o || za(e, t, T3)) {
    const a = o ? [n.permitted] : Array.isArray(n.permitted) ? n.permitted : [], s = ag(a.map((c, d) => {
      const l = Wd(c) ? c : {}, u = xu("review.field.permitTokenAmount", l.amount, og, "review.value.maximumOneTime", d + 1);
      return {
        isMax: u.isMax,
        rows: () => [u.field, { label: "review.field.permitToken", index: d + 1, value: Bi(l.token), elide: !0 }]
      };
    }));
    return {
      kind: "review.kind.permit2Transfer",
      warnings: s.maxima > 0 ? ["review.warning.oneTimeTransfer", "review.warning.maximumOneTimeTransfer"] : ["review.warning.oneTimeTransfer"],
      summary: sg(
        // The Permit2 contract signs msg.sender as the spender; this is the value in the message.
        { label: "review.field.spender", value: Bi(n.spender), elide: !0 },
        s,
        a.length,
        _u("review.field.permitDeadline", n.deadline, "review.note.signatureDeadline")
      ),
      identity: [{ label: "review.field.permitNonce", value: wi("uint256", n.nonce) }]
    };
  }
  return null;
}
function nx(e) {
  return e.length <= ku ? { name: e } : { name: `${e.slice(0, ku / 2)} … ${e.slice(-ku / 4)}`, notes: ["review.note.pathShortened"] };
}
function Su(e) {
  const { name: t, notes: n } = nx(`${e.path} (${e.type})`);
  return { label: "review.field.typedField", name: t, value: e.value, ...n ? { notes: n } : {} };
}
function B3(e, t) {
  const n = e, r = Wd(n.domain) ? n.domain : {}, i = n.types, o = {
    EIP712Domain: Ak({ domain: r }),
    ...i
  }, a = hi(t.publicKey).eth;
  if (!a) throw new Error("EIP-712 review requires a secp256k1 signing key");
  const s = { covered: [], uncovered: [], omitted: 0 };
  qd(o, "EIP712Domain", r, "domain", 0, s);
  const c = s.covered, d = s.uncovered, l = new Set(o.EIP712Domain.map((R) => R.name)), u = (R, $) => {
    if (!Object.hasOwn(r, R)) return [];
    const T = l.has(R), F = o.EIP712Domain.find((I) => I.name === R), q = T && F ? wi(F.type, r[R]) : Bi(r[R]);
    return [{
      label: $,
      value: R === "chainId" ? Jk(q) : q,
      notes: [...R === "chainId" ? Xk(q) : [], ...T ? [] : ["review.note.notInTypedHash"]]
    }];
  }, f = n.primaryType !== "EIP712Domain", p = Wd(n.message) ? n.message : {}, w = { covered: [], uncovered: d, omitted: 0 };
  f ? qd(o, n.primaryType, n.message, "", 0, w) : n.message !== void 0 && d.push("message");
  const y = w.covered, g = s.omitted + w.omitted;
  let b = null;
  try {
    b = f ? R3(o, n.primaryType, p) : null;
  } catch {
    b = null;
  }
  const v = y.slice(0, rg).map((R) => R.type === "address" ? { ...Su(R), elide: !0 } : Su(R)), k = Math.max(0, y.length - rg) + g;
  k > 0 && v.push({ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInstructionsInDetails", count: k }] });
  const m = (R, $ = 0) => {
    const T = Math.max(0, R.length - La) + $;
    return [
      ...R.slice(0, La).map(Su),
      ...T > 0 ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: T }] }] : []
    ];
  }, x = JSON.stringify(n, null, 2), P = [
    { title: "review.group.typedDomain", fields: m(c, s.omitted) },
    ...f ? [{ title: "review.group.typedMessage", fields: m(y, w.omitted) }] : [],
    ...d.length > 0 ? [{
      title: "review.group.notInTypedHash",
      fields: [
        ...d.slice(0, La).map((R) => {
          const $ = nx(R);
          return { label: "review.field.typedField", name: $.name, value: "", notes: ["review.note.notInTypedHash", ...$.notes ?? []] };
        }),
        ...d.length > La ? [{ label: "review.field.moreFields", value: "", notes: [{ key: "review.note.moreInRawData", count: d.length - La }] }] : []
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
        { label: "review.field.typedData", value: x, notes: [{ key: "review.note.bytes", count: new TextEncoder().encode(x).length }], raw: !0 }
      ]
    }
  ];
  return {
    kind: b?.kind ?? "review.kind.eip712",
    signer: { label: "review.field.signingAddress", value: a, elide: !0 },
    // What the signature grants first, then where it applies, then who; the signer last.
    summary: [
      ...b ? b.summary : v,
      ...d.length > 0 ? [{ label: "review.field.notInTypedHash", value: "", notes: [{ key: "review.note.fieldsOutsideHash", count: d.length }] }] : [],
      ...u("chainId", "review.field.chainId"),
      ...u("name", "review.field.domainName"),
      ...u("verifyingContract", "review.field.verifyingContract").map((R) => ({ ...R, elide: !0 })),
      { label: "review.field.primaryType", value: n.primaryType, ...f ? {} : { notes: ["review.note.messageNotHashed"] } },
      ...b ? b.identity : []
    ],
    // Every hashed value is shown; nothing is blind.
    undecoded: !1,
    ...b ? { warnings: b.warnings } : {},
    details: P
  };
}
const cg = 3, dg = 3, K3 = 3;
function rx(e) {
  return e === Vk ? ["review.note.systemProgram"] : e === Wk ? ["review.note.tokenProgram"] : [];
}
function qs(e) {
  return e.length / 2;
}
function ix(e) {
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
function $3(e) {
  return e.kind === "spl-transfer-checked" ? "TransferChecked" : "Transfer";
}
function lg(e) {
  return {
    label: "review.field.undecodedInstruction",
    value: e.programId,
    notes: [{ key: "review.note.dataBytes", count: qs(e.dataHex) }, "review.note.notDecoded"]
  };
}
function U3(e, t) {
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
function ug(e) {
  return e === 0 ? [] : [{ label: "review.field.durableNonce", value: "", ...e > 1 ? { notes: [{ key: "review.note.nonceAdvances", count: e }] } : {} }];
}
function L3(e) {
  const t = ix(e).map((r) => r.label === "review.field.amount" ? r : { ...r, elide: !0 }), n = ["review.field.amount", "review.field.to", "review.field.toTokenAccount", "review.field.mint", "review.field.from", "review.field.fromTokenAccount"];
  return [...t].sort((r, i) => n.indexOf(r.label) - n.indexOf(i.label));
}
const Gd = (e) => e.kind !== "system-advance-nonce";
function z3(e) {
  if (e.instructions.length === 1) {
    const [a] = e.instructions;
    return a.decoded ? Gd(a.decoded) ? L3(a.decoded) : ug(1) : [{ ...lg(a), elide: !0 }];
  }
  let t = 0, n = 0, r = 0;
  const i = e.instructions.flatMap((a) => {
    const s = a.decoded;
    return s && Gd(s) ? (t += 1, t <= cg ? U3(s, t) : []) : s ? (n += 1, []) : (r += 1, r <= dg ? [{ ...lg(a), elide: !0 }] : []);
  }), o = (a, s, c, d) => c > d ? [{ label: a, value: "", notes: [{ key: s, count: c - d }] }] : [];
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
    ...o("review.field.moreTransfers", "review.note.moreInDetails", t, cg),
    ...o("review.field.moreUndecoded", "review.note.moreInstructionsInDetails", r, dg),
    ...ug(n)
  ];
}
function H3(e) {
  return Gd(e) ? [
    { label: "review.field.instruction", value: $3(e) },
    ...ix(e),
    ...e.kind === "system-transfer" ? [] : [{ label: "review.field.authority", value: e.authority }]
  ] : [
    { label: "review.field.instruction", value: "AdvanceNonceAccount" },
    { label: "review.field.nonceAccount", value: e.nonceAccount },
    { label: "review.field.recentBlockhashesSysvar", value: e.recentBlockhashesSysvar },
    { label: "review.field.nonceAuthority", value: e.nonceAuthority }
  ];
}
function N3(e) {
  return e.map((t) => t.index).join(", ");
}
function M3(e) {
  const t = e.decoded, n = {
    label: "review.field.data",
    value: e.dataHex,
    notes: [{ key: "review.note.bytes", count: qs(e.dataHex) }, ...t ? [] : ["review.note.notDecoded"]]
  };
  return {
    title: "review.group.instruction",
    index: e.index + 1,
    fields: [
      { label: "review.field.program", value: e.programId, notes: rx(e.programId) },
      ...t ? H3(t) : [],
      { label: "review.field.accountIndexes", value: N3(e.accounts) },
      n
    ]
  };
}
function D3(e) {
  const t = e.instructions.length === 1 ? e.instructions[0].decoded : null;
  return {
    kind: !t || !Gd(t) ? "review.kind.solanaTransaction" : t.kind === "system-transfer" ? "review.kind.solanaSystemTransfer" : "review.kind.solanaTokenTransfer",
    signer: { label: "review.field.signingKey", value: e.expectedSigner.address, elide: !0 },
    summary: z3(e),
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
            ...rx(n.address)
          ]
        }))
      },
      ...e.instructions.map(M3),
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
function If(e) {
  return Yk.has(e.chainId) ? { label: "review.field.value", value: e.value, native: "eth" } : { label: "review.field.value", value: e.value, notes: ["review.note.wei"] };
}
function ox(e) {
  return e.to === null ? { label: "review.field.contract", value: "", notes: ["review.note.contractCreation"] } : { label: "review.field.contract", value: e.to };
}
function ax(e) {
  return (e.decoded?.arguments ?? []).map((t, n) => ({
    label: "review.field.argument",
    index: n + 1,
    name: `${t.name} (${t.type})`,
    value: t.value
  }));
}
function F3(e) {
  if (e.decoded) {
    const n = { label: "review.field.call", value: e.decoded.signature }, r = ax(e).map((i) => i.name?.endsWith(" (address)") ? { ...i, elide: !0 } : i);
    return r.length <= K3 ? [n, ...r] : [{ ...n, notes: [{ key: "review.note.argumentsInDetails", count: r.length }] }];
  }
  if (e.calldata === "0x") return [];
  const t = [{ key: "review.note.dataBytes", count: e.calldataBytes }, "review.note.notDecoded"];
  return e.to === null || e.selector === null ? [{ label: "review.field.initCode", value: "", notes: t }] : [{ label: "review.field.selector", value: e.selector, notes: t }];
}
const fg = ((1n << 256n) - 1n).toString();
function j3(e) {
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
    const i = r.value === fg;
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
    const i = r.value === fg;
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
function V3(e) {
  const t = { label: "review.field.chainId", value: Jk(e.chainId), notes: Xk(e.chainId) };
  if (e.to !== null && e.calldata === "0x")
    return { kind: "review.kind.evmTransaction", summary: [Yk.has(e.chainId) ? { label: "review.field.nativeTransfer", value: e.value, native: "eth", unit: "symbol", to: e.to } : { label: "review.field.nativeTransfer", value: e.value, notes: ["review.note.wei"], to: e.to }, t] };
  const n = j3(e);
  return n ? {
    kind: n.kind,
    ...n.warnings ? { warnings: n.warnings } : {},
    // The native value the transaction carries, as encoded, never assumed to be zero.
    summary: [...n.lead, { label: "review.field.tokenContract", value: e.to, elide: !0 }, If(e), t]
  } : { kind: "review.kind.evmTransaction", summary: [{ ...ox(e), elide: !0 }, If(e), ...F3(e), t] };
}
function W3(e, t) {
  const n = hi(t.publicKey).eth;
  if (!n) throw new Error("EVM review requires a secp256k1 signing key");
  const r = (s, c) => c === void 0 ? [] : [{ label: s, value: c, notes: ["review.note.wei"] }], { kind: i, summary: o, warnings: a } = V3(e);
  return {
    kind: i,
    signer: { label: "review.field.signingAddress", value: n, elide: !0 },
    summary: o,
    undecoded: e.blindSigning,
    ...a ? { warnings: a } : {},
    details: [
      {
        title: "review.group.transaction",
        fields: [
          { label: "review.field.publicKey", value: t.publicKey.toLowerCase() },
          { label: "review.field.scheme", value: t.scheme },
          { label: "review.field.type", value: e.type },
          { label: "review.field.chainId", value: e.chainId },
          ox(e),
          If(e),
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
          ...ax(e)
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
            notes: [{ key: "review.note.bytes", count: qs(e.unsignedTransactionHex) - 1 }],
            raw: !0
          },
          { label: "review.field.digest", value: `0x${t.digest}` }
        ]
      }
    ]
  };
}
function sx(e, t) {
  return [...e.filter((n) => !t(n)), ...e.filter(t)];
}
function q3(e, t) {
  const n = (a) => a.toString(), r = { label: "review.field.network", value: e.network, notes: ["review.note.requesterNetwork"] }, i = sx(e.outputs, (a) => a.sameKey).map((a) => a.sameKey ? { label: "review.field.returnToKey", value: n(a.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(a.amountSats), native: "btc", unit: "symbol", to: a.address }), o = e.outputs.filter((a) => !a.sameKey).map((a) => ({ label: "review.field.recipientAddress", value: a.address }));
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
          ...e.outputs.flatMap((a, s) => [
            { label: "review.field.outputIndexed", index: s + 1, value: a.address, notes: [a.sameKey ? "review.note.sameKeyReturn" : "review.note.recipient"] },
            { label: "review.field.outputAmountIndexed", index: s + 1, value: n(a.amountSats), native: "btc" }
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
            notes: [{ key: "review.note.bytes", count: qs(e.unsignedTransaction) }],
            raw: !0
          },
          { label: "review.field.prevoutScript", value: e.prevoutScriptPubKey }
        ]
      }
    ]
  };
}
const pg = {
  p2pkh: "review.note.scriptP2pkh",
  p2sh: "review.note.scriptP2sh",
  p2wpkh: "review.note.scriptP2wpkh",
  p2wsh: "review.note.scriptP2wsh",
  p2tr: "review.note.scriptP2tr"
};
function G3(e, t) {
  const n = (f) => f.toString(), r = t.boundary.kind === "account", i = e.addressType === "p2pkh", o = `${e.rate.lower} – ${e.rate.upper} sat/vB`, a = r ? "review.field.returnToAccount" : "review.field.returnToKey", s = r ? "review.field.netLeavingAccount" : "review.field.netLeaving", c = r ? "review.note.sameAccountReturn" : "review.note.sameKeyReturn", d = sx(e.outputs, (f) => f.returned).map((f) => f.returned ? { label: a, value: n(f.amountSats), native: "btc", unit: "symbol" } : { label: "review.field.send", value: n(f.amountSats), native: "btc", unit: "symbol", to: f.address }), l = e.outputs.filter((f) => !f.returned).map((f) => ({ label: "review.field.recipientAddress", value: f.address })), u = i ? ["review.note.legacyAmountFromParent", "review.note.legacyNoAmountField"] : ["review.note.nativeAmountSupplied", "review.note.nativeFormOnly"];
  return {
    kind: i ? "review.kind.bitcoinLegacyTransfer" : "review.kind.bitcoinNativeTransfer",
    signer: { label: "review.field.signingAddress", value: e.spendingAddress, elide: !0 },
    summary: [
      ...d,
      { label: "review.field.fee", value: n(e.feeSats), native: "btc", unit: "base", secondary: o },
      { label: s, value: n(e.netLeavingSats), native: "btc", unit: "symbol" },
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
          { label: "review.field.addressType", value: e.addressType, notes: [pg[e.addressType]] },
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
              notes: [pg[f.kind], f.returned ? c : "review.note.recipient"]
            },
            { label: "review.field.outputAmountIndexed", index: f.index + 1, value: n(f.amountSats), native: "btc" }
          ]),
          { label: "review.field.fee", value: n(e.feeSats), native: "btc" },
          { label: "review.field.feeRateRange", value: o },
          { label: "review.field.vsizeRange", value: `${e.vsize.min} – ${e.vsize.max}`, notes: ["review.note.vbytes", "review.note.sizeRange"] },
          { label: "review.field.returnAmount", value: n(e.returnedSats), native: "btc" },
          { label: s, value: n(e.netLeavingSats), native: "btc" },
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
            notes: [{ key: "review.note.bytes", count: qs(e.unsignedTransaction) }],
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
const Z3 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function ja(e) {
  let t = 0;
  for (; t < e.length && e[t] === 0; ) t += 1;
  let n = 0n;
  for (const i of e) n = n << 8n | BigInt(i);
  let r = "";
  for (; n > 0n; )
    r = Z3[Number(n % 58n)] + r, n /= 58n;
  return "1".repeat(t) + r;
}
class cx extends Error {
  code;
  constructor(t, n) {
    super(n), this.name = "SolanaMessageError", this.code = t;
  }
}
const Kc = 1232, hg = 64, Ha = 32, Y3 = 32, yg = 128, wg = 256;
function lt(e, t) {
  throw new cx(e, t);
}
function gg(e) {
  let t = "";
  for (const n of e) t += n.toString(16).padStart(2, "0");
  return t;
}
function X3(e) {
  return e < 128 ? 1 : e < 16384 ? 2 : 3;
}
function J3(e, t, n = "compact-u16") {
  let r = 0;
  for (let i = 0; ; i += 1) {
    t + i >= e.length && lt("truncated", `message ends inside ${n}`);
    const o = e[t + i];
    o === 0 && i !== 0 && lt("invalid_compact_u16", `${n} is not minimally encoded`);
    const a = (o & 128) === 0;
    if (i === 2 && !a && lt("invalid_compact_u16", `${n} is longer than three bytes`), r |= (o & 127) << 7 * i, r > 65535 && lt("invalid_compact_u16", `${n} exceeds 65535`), a) return { value: r, length: i + 1 };
  }
}
class Q3 {
  bytes;
  offset = 0;
  constructor(t) {
    this.bytes = t;
  }
  get remaining() {
    return this.bytes.length - this.offset;
  }
  u8(t) {
    return this.remaining < 1 && lt("truncated", `message ends before ${t}`), this.bytes[this.offset++];
  }
  take(t, n) {
    this.remaining < t && lt("truncated", `message ends inside ${n}`);
    const r = this.bytes.subarray(this.offset, this.offset + t);
    return this.offset += t, r;
  }
  compactU16(t) {
    const { value: n, length: r } = J3(this.bytes, this.offset, t);
    return this.offset += r, n;
  }
}
function dx(e) {
  if (typeof e == "object" && e !== null) {
    for (const t of Object.values(e)) dx(t);
    Object.freeze(e);
  }
  return e;
}
function eO(e, t) {
  e instanceof Uint8Array || lt("invalid_input", "message must be a byte array"), (!(t instanceof Uint8Array) || t.length !== Ha) && lt("invalid_input", "expected public key must be 32 bytes"), e.length > Kc - 1 - hg && lt("packet_too_large", `message of ${e.length} bytes cannot fit a ${Kc}-byte transaction`);
  const n = new Uint8Array(e), r = ja(new Uint8Array(t)), i = new Q3(n), o = i.u8("message prefix");
  let a = "legacy", s = o;
  if ((o & yg) !== 0) {
    const T = o & ~yg;
    T !== 0 && lt("unsupported_version", `Solana message version ${T} is not supported`), a = "v0", s = i.u8("required signature count");
  }
  const c = i.u8("read-only signed account count"), d = i.u8("read-only unsigned account count"), l = i.compactU16("account key count"), u = i.take(l * Ha, "account keys"), f = Array.from({ length: l }, (T, F) => ja(u.subarray(F * Ha, (F + 1) * Ha))), p = ja(i.take(Y3, "recent blockhash")), w = [];
  for (let T = i.compactU16("instruction count"); T > 0; T -= 1) {
    const F = i.u8("instruction program id index"), q = i.take(i.compactU16("instruction account count"), "instruction account indexes"), I = i.take(i.compactU16("instruction data length"), "instruction data");
    w.push({ programIdIndex: F, accountIndexes: q, data: I });
  }
  const y = [];
  if (a === "v0")
    for (let T = i.compactU16("address table lookup count"); T > 0; T -= 1) {
      const F = i.take(Ha, "address table key"), q = i.take(i.compactU16("writable lookup index count"), "writable lookup indexes"), I = i.take(i.compactU16("read-only lookup index count"), "read-only lookup indexes");
      y.push({ accountKey: F, writableIndexes: q, readonlyIndexes: I });
    }
  i.remaining !== 0 && lt("trailing_bytes", `${i.remaining} bytes follow the message`), s + d > l && lt("invalid_header", "header counts more signed and read-only unsigned accounts than the message carries"), c >= s && lt("invalid_header", "header leaves no writable signer to pay the fee");
  let g = 0, b = 0;
  for (const T of y)
    T.writableIndexes.length + T.readonlyIndexes.length === 0 && lt("invalid_address_table_lookup", "an address table lookup loads no account"), g += T.writableIndexes.length, b += T.readonlyIndexes.length;
  const v = l + g + b;
  v > wg && lt("invalid_address_table_lookup", `message addresses ${v} accounts; the limit is ${wg}`);
  for (const T of w) {
    (T.programIdIndex === 0 || T.programIdIndex >= l) && lt("invalid_program_id_index", `instruction program id index ${T.programIdIndex} is not a static non-payer key`);
    for (const F of T.accountIndexes)
      F >= v && lt("invalid_account_index", `instruction account index ${F} is outside the message's ${v} accounts`);
  }
  const k = X3(s) + s * hg + n.length;
  k > Kc && lt("packet_too_large", `signed transaction would be ${k} bytes; the limit is ${Kc}`);
  const m = f.indexOf(r);
  (m === -1 || m >= s) && lt("signer_not_required", "the expected key is not a required signer of this message");
  const x = f.map((T, F) => ({
    index: F,
    address: T,
    signer: F < s,
    writable: F < s ? F < s - c : F < l - d
  })), P = y.map((T) => ({
    accountKey: ja(T.accountKey),
    writableIndexes: Array.from(T.writableIndexes),
    readonlyIndexes: Array.from(T.readonlyIndexes)
  })), R = (T) => {
    if (T < l) return { source: "static", ...x[T] };
    const F = T - l < g;
    let q = T - l - (F ? 0 : g);
    for (const [I, E] of P.entries()) {
      const _ = F ? E.writableIndexes : E.readonlyIndexes;
      if (q < _.length)
        return { source: "lookup", index: T, lookupIndex: I, accountKey: E.accountKey, tableIndex: _[q], writable: F };
      q -= _.length;
    }
    throw new Error("account index was validated against the lookup tables");
  }, $ = w.map((T, F) => {
    const q = f[T.programIdIndex], I = Array.from(T.accountIndexes, R);
    return {
      index: F,
      programIdIndex: T.programIdIndex,
      programId: q,
      accounts: I,
      dataHex: gg(T.data),
      ..._3(q, I, T.data)
    };
  });
  return dx({
    version: a,
    messageHex: gg(n),
    messageLength: n.length,
    transactionLength: k,
    header: { numRequiredSignatures: s, numReadonlySignedAccounts: c, numReadonlyUnsignedAccounts: d },
    feePayer: f[0],
    expectedSigner: { index: m, address: r, isFeePayer: m === 0 },
    staticAccountKeys: x,
    recentBlockhash: p,
    instructions: $,
    addressTableLookups: P,
    hasUndecodedContent: P.length > 0 || $.some((T) => T.decoded === null)
  });
}
function ni(e, t) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new h("invalid_payload", `${t} must be an object`);
  return e;
}
function $c(e, t) {
  if (typeof e != "string" || e.length === 0) throw new h("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function Wi(e, t, n) {
  if (Object.keys(e).some((r) => !t.includes(r)))
    throw new h("invalid_payload", `${n} carries unsupported fields; script trees are not supported`);
}
function xh(e) {
  if (e && typeof e == "object") {
    for (const t of Object.values(e)) xh(t);
    Object.freeze(e);
  }
  return e;
}
function _h(e, t) {
  if (Qc(e), t && typeof t == "object") {
    const n = t.release;
    Qc(n), n && typeof n == "object" && Qc(n.signingContext);
  }
}
function lx(e) {
  const t = ni(e, "sign request");
  r3(t), _h(t.signingContext, t.context), wn(t);
  const n = ni(structuredClone(t), "sign request");
  Wi(n, ["material", "scheme", "signingContext", "context"], "sign request");
  const r = ni(n.material, "material");
  Wi(r, ["name", "envelope"], "material");
  const i = ni(r.envelope, "envelope");
  Wi(i, ["ciphertext", "nonce", "wrap_meta"], "envelope");
  const o = Gp(n.context);
  Wi(ni(o, "context"), ["v", "purpose", "requestId", "grantId", "display", "release", "agent", "expiresAt", "signature"], "sign context");
  let a;
  try {
    a = Sp(n.scheme);
  } catch {
    throw new h("invalid_payload", "unsupported signing scheme");
  }
  const s = ni(n.signingContext, "signingContext");
  return s.kind === "solana-transaction-v1" && Rl(s), xh({
    material: {
      name: $c(r.name, "material.name"),
      envelope: {
        ciphertext: $c(i.ciphertext, "envelope.ciphertext"),
        nonce: $c(i.nonce, "envelope.nonce"),
        wrap_meta: $c(i.wrap_meta, "envelope.wrap_meta")
      }
    },
    scheme: a,
    signingContext: s,
    context: o
  });
}
function Et() {
  throw new h("invalid_sign_binding", "signing approval is missing or does not match its signed binding; update Avibe and recreate the request");
}
function Pf(e, t, n) {
  _h(e.signingContext, e.context), Zp({ context: e.context, expectedPurpose: "sign", secret: { name: e.material.name, kind: "keypair" } });
  const r = e.context.release;
  (!r || Array.isArray(r)) && Et();
  const i = t.kind === "message";
  !i && (t.kind !== "digest" || !/^[0-9a-f]{64}$/.test(t.digest)) && Et();
  const o = Ut(e.material.envelope).recordMetadata, a = o?.kind === "hd-seed" ? eh(e, o) : void 0;
  a && a.publicKey !== n && Et();
  const s = Ei(e.signingContext);
  if (Wi(r, ["name", "scheme", i ? "messageHex" : "digest", "publicKey", "signingContext", ...a || s ? ["signingKey"] : [], ...a ? ["derivation"] : [], ...s ? ["sandboxCohort"] : []], "sign context.release"), s && Ei(e.signingContext)) {
    const c = a ? ed.hdInputTypes : ed.ordinaryInputTypes;
    ["p2pkh", "p2wpkh", "p2tr"].every((f) => c.includes(f) && ed.ecdsaReturnTypes.includes(f)) || Et();
    const d = ni(r.signingKey, "sign context.release.signingKey");
    Wi(d, ["secret_id", "public_key", "envelope_sha256"], "sign context.release.signingKey");
    const l = ni(r.sandboxCohort, "sign context.release.sandboxCohort");
    Wi(l, ["buildHash", "manifestHash"], "sign context.release.sandboxCohort"), (Object.keys(d).length !== 3 || typeof d.secret_id != "string" || d.secret_id.length === 0 || !/^(02|03)[0-9a-f]{64}$/.test(n) || d.public_key !== n || r.publicKey !== n || d.envelope_sha256 !== xp(e.material.envelope) || Object.keys(l).length !== 2 || l.buildHash !== pe.buildHash || typeof l.manifestHash != "string" || !/^sha256-[A-Za-z0-9+/]{43}=$/.test(l.manifestHash)) && Et();
    const u = l.manifestHash.slice(7);
    ee(G(u)) !== u && Et(), a && (a.selection.chain !== "bitcoin" || a.selection.address_type !== e.signingContext.addressType) && Et();
  }
  if (i) {
    const c = Rl(e.signingContext);
    (t.messageHex !== c.messageHex || r.messageHex !== t.messageHex || e.scheme !== "ed25519" || !/^[0-9a-f]{64}$/.test(n) || r.publicKey !== n) && Et();
  } else (e.scheme === "ed25519" || e.signingContext.kind === "solana-transaction-v1" || r.digest !== t.digest) && Et();
  (r.name !== e.material.name || r.scheme !== e.scheme || typeof r.publicKey != "string" || r.publicKey.toLowerCase() !== n.toLowerCase() || !r.signingContext || se(r.signingContext) !== se(e.signingContext)) && Et();
}
function tO(e) {
  return _h(e.signingContext, e.context), ue(new TextEncoder().encode(xl(e.context)));
}
function mg(e, t) {
  if (Sp(e), e === "ed25519") throw new Error("Ed25519 exact-message signing is reviewed structurally and has no prose description");
  if (!/^(02|03)[0-9a-fA-F]{64}$/.test(t)) throw new Error("signing public key must be compressed secp256k1");
  return e === _p ? `BIP340 raw Schnorr (untweaked internal key)
internal key: ${t.slice(2).toLowerCase()}` : e === gs ? ne("bitcoin.signingIdentity", { key: t.slice(2).toLowerCase() }) : `${e === hl ? "ECDSA secp256k1 recoverable" : "ECDSA secp256k1 DER"}
public key: ${t.toLowerCase()}`;
}
function nO(e, t) {
  const n = Rl(e.signingContext);
  Pf(e, { kind: "message", messageHex: n.messageHex }, t);
  let r;
  try {
    r = eO(sp(n.messageHex), an(t));
  } catch (i) {
    throw i instanceof cx ? new h("invalid_payload", `Solana message cannot be signed (${i.code}): ${i.message}`) : i;
  }
  return r.messageHex !== n.messageHex && Et(), { payload: { kind: "message", messageHex: r.messageHex }, review: D3(r) };
}
function rO(e, t, n) {
  const r = e.signingContext;
  if (r.kind === "solana-transaction-v1" && Et(), Ei(r)) {
    if (e.scheme !== Ad) throw new h("invalid_payload", "Legacy/Native Bitcoin contexts require the DER ECDSA scheme");
    const a = jk(r, r.digest, t, n?.bitcoinReturnKeys);
    return Pf(e, { kind: "digest", digest: a.digest }, t), {
      payload: { kind: "digest", digest: a.digest },
      display: mg(e.scheme, t),
      review: G3(a.facts, {
        scheme: e.scheme,
        digest: a.digest,
        publicKey: t,
        boundary: n ? { kind: "account", index: n.selection.account, path: n.path } : { kind: "key" }
      })
    };
  }
  let i = X6(r);
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    if (e.scheme !== gs)
      throw new h("invalid_payload", "Bitcoin Taproot contexts require the BIP341 key-path signing scheme");
  } else {
    if (e.scheme === gs)
      throw new h("invalid_payload", "the BIP341 key-path signing scheme requires a Bitcoin Taproot context");
    if (r.kind !== "avault-agent-operation" && e.scheme !== hl && e.scheme !== Ad)
      throw new h("invalid_payload", "EVM signing contexts require an ECDSA scheme");
  }
  let o;
  if (r.kind === "bitcoin-taproot-keypath-v1") {
    const a = Lk(r, i.digest, t);
    i = { digest: a.digest, challenge: i.challenge, display: a.display }, o = a.facts;
  }
  return Pf(e, { kind: "digest", digest: i.digest }, t), {
    payload: { kind: "digest", digest: i.digest },
    display: `${mg(e.scheme, t)}
scheme: ${e.scheme}
${i.display}`,
    ...i.evm ? { review: W3(i.evm, { publicKey: t, scheme: e.scheme, digest: i.digest }) } : {},
    ...o ? { review: q3(o, { scheme: e.scheme, digest: i.digest }) } : {},
    ...iO(i.typedData, { publicKey: t, scheme: e.scheme, digest: i.digest })
  };
}
function iO(e, t) {
  if (e === void 0) return {};
  try {
    const n = B3(e, t);
    return l0(JSON.parse(JSON.stringify(n))), { review: n };
  } catch {
    return {};
  }
}
function ux(e) {
  const t = Ut(e.material.envelope), n = Bn(e.material.name, t.recordMetadata), r = t.recordMetadata?.kind === "hd-seed" ? eh(e, t.recordMetadata) : void 0, i = r ? {
    name: e.material.name,
    kind: "keypair",
    publicKey: r.publicKey,
    ...r.selection.chain === "solana" ? { curve: "ed25519" } : {}
  } : n;
  J6(e.scheme, e.signingContext, i);
  const o = i.publicKey, a = e.signingContext.kind === "solana-transaction-v1" ? nO(e, o) : rO(e, o, r);
  if (r && !Ei(e.signingContext)) {
    const s = `#${r.selection.account} · ${r.path}${r.selection.chain === "bitcoin" ? " · Taproot" : ""}`;
    if (a.review) {
      const c = [{ label: "review.field.walletAccount", value: s }];
      a.review = { ...a.review, summary: [...a.review.summary, ...c], details: [{ title: "review.group.hdAccount", fields: c }, ...a.review.details] };
    } else if (typeof a.display == "string") {
      const c = hi(r.publicKey).eth;
      (!c || r.selection.chain !== "evm") && Et(), a.display = `${ne("review.field.walletAccount")}: ${s}
${ne("review.field.signingAddress")}: ${c}

${a.display}`;
    }
  }
  return { unpacked: t, recordContext: n, content: a, ...r ? { hd: r } : {} };
}
function oO(e) {
  const t = lx(e), { unpacked: n, recordContext: r, content: i } = ux(t), o = tO(t);
  return xh({ request: t, verified: i, unpacked: n, recordContext: r, challenge: [...o], ...n.recordMetadata?.kind === "hd-seed" ? { hd: eh(t, n.recordMetadata) } : {} });
}
async function fx(e, t, n, r = !0) {
  const i = lx(e.request), o = ux(i);
  (!e.verified || se(e.verified.payload) !== se(o.content.payload)) && Et();
  const a = await ir(n, t);
  return Ud({ context: i.context, rootMetadata: a, expectedPurpose: "sign" }), la([i.context]), r && (o.hd ? await Sl({ sealed: o.unpacked.sealed, vmk: t, context: o.recordContext, identity: o.hd }, () => {
  }) : Ei(i.signingContext) && await px(o, t, () => {
  })), { request: i, ...o };
}
async function bg(e, t, n) {
  return (await fx(e, t, n)).content;
}
async function px(e, t, n) {
  const { recordContext: r } = e;
  (r.kind !== "keypair" || !r.publicKey || r.curve === "ed25519") && Et();
  const i = await cn(e.unpacked.sealed, t, r);
  try {
    return J(Pe.getPublicKey(i, !0)) !== r.publicKey && Et(), n(i);
  } finally {
    i.fill(0);
  }
}
async function vg(e, t, n, r) {
  const i = await fx(e, t, n, !Ei(e.request.signingContext)), { request: o, content: a, unpacked: s, recordContext: c, hd: d } = i;
  if (Ei(o.signingContext)) {
    if (!r || a.payload.kind !== "digest") throw new h("invalid_sign_binding", "new Bitcoin signing requires the current scoped authorization lease");
    const l = d?.publicKey ?? c.publicKey, u = a.payload.digest, f = (p) => {
      r(), la([o.context]);
      const w = _s(p, u, o.scheme);
      return f3(o.signingContext, u, l, w.signature, d?.bitcoinReturnKeys), r(), w;
    };
    return d ? Sl({ sealed: s.sealed, vmk: t, context: c, identity: d }, f) : px(i, t, f);
  }
  return d ? KP({ request: o, sealed: s.sealed, vmk: t, context: c, identity: d, payload: a.payload }) : a.payload.kind === "message" ? uI(s.sealed, t, c, a.payload.messageHex) : lI(s.sealed, t, c, a.payload.digest, o.scheme);
}
function Cf(e, t = e.label) {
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
function aO(e) {
  const { challenge: t, ...n } = e;
  return {
    ...n,
    ...t ? { challenge: ee(t) } : {}
  };
}
function Tf(e, t) {
  if (typeof e != "object" || e === null) throw new h("invalid_payload", `${t} must be an object`);
  return e;
}
function qi(e, t) {
  if (typeof e == "string" && e.length > 0) return e;
  if (typeof e != "object" || e === null) throw new h("invalid_payload", `${t} must be a text spec`);
  const n = e;
  if (typeof n.text == "string") return Re(n.text);
  if (typeof n.key == "string") {
    const r = n.params;
    if (r !== void 0 && (typeof r != "object" || r === null || Array.isArray(r)))
      throw new h("invalid_payload", `${t}.params must be an object`);
    return {
      key: n.key,
      ...r !== void 0 ? { params: r } : {}
    };
  }
  throw new h("invalid_payload", `${t} must be a text spec`);
}
function sO(e) {
  const t = Tf(e, "details");
  if (!Array.isArray(t.rows)) throw new h("invalid_payload", "details must contain rows");
  const n = [];
  for (const [r, i] of t.rows.entries()) {
    const o = Tf(i, `details.rows[${r}]`), a = o.variant;
    if (a !== void 0 && a !== "text" && a !== "command" && a !== "mono" && a !== "chips")
      throw new h("invalid_payload", `details.rows[${r}].variant is invalid`);
    const s = qi(o.label, `details.rows[${r}].label`);
    if (a === "chips") {
      if (!Array.isArray(o.values)) throw new h("invalid_payload", `details.rows[${r}].values must be an array`);
      const c = o.tone;
      if (c !== void 0 && c !== "default" && c !== "warning")
        throw new h("invalid_payload", `details.rows[${r}].tone is invalid`);
      const d = c === "default" || c === "warning" ? c : void 0;
      n.push({
        label: s,
        values: o.values.map((l, u) => qi(l, `details.rows[${r}].values[${u}]`)),
        variant: "chips",
        ...d !== void 0 ? { tone: d } : {}
      });
      continue;
    }
    n.push({
      label: s,
      value: qi(o.value, `details.rows[${r}].value`),
      ...a !== void 0 ? { variant: a } : {}
    });
  }
  return { rows: n };
}
function cO(e) {
  try {
    return l0(e);
  } catch (t) {
    throw new h("invalid_payload", t instanceof Error ? t.message : "signing review is malformed");
  }
}
function dO(e) {
  const t = Tf(e, "authorization prompt");
  if (t.challenge !== void 0 && (typeof t.challenge != "string" || t.challenge.length === 0))
    throw new h("invalid_payload", "prompt.challenge must be a non-empty string");
  if (t.reviewSession !== void 0 && typeof t.reviewSession != "string")
    throw new h("invalid_payload", "prompt.reviewSession must be a string");
  const n = t.challenge === void 0 ? void 0 : G(t.challenge);
  return {
    title: qi(t.title, "prompt.title"),
    subtitle: qi(t.subtitle, "prompt.subtitle"),
    ...t.body !== void 0 ? { body: qi(t.body, "prompt.body") } : {},
    ...t.details !== void 0 ? { details: sO(t.details) } : {},
    ...t.review !== void 0 ? { review: cO(t.review) } : {},
    ...t.reviewSession !== void 0 ? { reviewSession: t.reviewSession } : {},
    ...n ? { challenge: n } : {},
    label: qi(t.label, "prompt.label")
  };
}
const kg = 320, xg = 220, lO = 6e4, uO = 1e3;
function fO(e, t = {}) {
  if (e.uiShowPending) return { ok: !1, code: "sandbox_not_visible", detail: "ui show is still pending" };
  if (!e.documentVisible) return { ok: !1, code: "sandbox_not_visible", detail: "document is not visible" };
  if ((t.requireFocus ?? !0) && !e.documentFocused)
    return { ok: !1, code: "sandbox_not_visible", detail: "document is not focused" };
  if (e.frameWidth < kg || e.frameHeight < xg)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is too small" };
  if (!e.visibleByIntersectionObserver || e.intersectionRatio < 0.99)
    return { ok: !1, code: "sandbox_not_visible", detail: "sandbox frame is not fully visible" };
  const n = [];
  if (e.embedded) {
    const r = e.parent;
    r ? (r.ageMs > lO && n.push("parent frame visibility is stale"), (r.frameWidth < kg || r.frameHeight < xg) && n.push("parent frame is too small"), (!r.visibleByIntersectionObserver || r.intersectionRatio < 0.99) && n.push("parent frame is not fully visible"), (r.opacity < 0.99 || !r.pointerEvents) && n.push("parent frame is visually occluded")) : n.push("parent frame visibility is not attested");
  }
  return n.length > 0 ? { ok: !0, warnings: n } : { ok: !0 };
}
function _g(e) {
  return typeof e == "object" && e !== null ? e : null;
}
function Ki(e) {
  if (typeof e == "number") return Number.isFinite(e) ? e : void 0;
  if (typeof e != "string" || e.trim() === "") return;
  const t = Number(e);
  return Number.isFinite(t) ? t : void 0;
}
function Oo(e) {
  const t = Ki(e);
  if (t !== void 0) return t;
  if (typeof e != "string" || e.trim() === "") return;
  const n = Date.parse(e);
  return Number.isFinite(n) ? n : void 0;
}
function Au(e) {
  return typeof e == "boolean" ? e : void 0;
}
function pO(e) {
  if (typeof e == "boolean") return e;
  if (typeof e == "string")
    return e.toLowerCase() !== "none";
}
function hO(e) {
  if (!e) return;
  const t = _g(e.value);
  if (!t) return;
  const n = _g(t.frame) ?? t, r = Ki(n.frameWidth) ?? Ki(n.width), i = Ki(n.frameHeight) ?? Ki(n.height), o = Ki(n.intersectionRatio), a = Au(n.visibleByIntersectionObserver) ?? Au(n.isVisible) ?? Au(n.visible), s = Ki(n.opacity), c = pO(n.pointerEvents), d = Oo(t.sampledAt) ?? Oo(t.measuredAt) ?? Oo(t.timestamp) ?? Oo(n.sampledAt) ?? Oo(n.measuredAt) ?? Oo(n.timestamp);
  if (r === void 0 || i === void 0 || o === void 0 || a === void 0 || s === void 0 || c === void 0 || d === void 0)
    return;
  const l = Date.now();
  if (!(d > l + uO))
    return {
      frameWidth: r,
      frameHeight: i,
      intersectionRatio: o,
      visibleByIntersectionObserver: a,
      opacity: s,
      pointerEvents: c,
      ageMs: Math.max(0, l - d)
    };
}
function bt(e) {
  const t = e.visibilityTarget ?? document.body ?? document.documentElement;
  let n = { ratio: 0, visible: !1 }, r = !1, i = !1, o, a;
  const s = () => ({
    documentVisible: document.visibilityState === "visible",
    documentFocused: typeof document.hasFocus == "function" ? document.hasFocus() : !1,
    frameWidth: window.innerWidth,
    frameHeight: window.innerHeight,
    intersectionRatio: n.ratio,
    visibleByIntersectionObserver: n.visible,
    uiShowPending: e.uiShowPending(),
    embedded: window.parent !== window,
    parent: hO(e.parentSurface?.())
  }), c = (w) => {
    const y = s(), g = fO(y, { requireFocus: w });
    if (!g.ok) throw new h(g.code, g.detail, !0);
    if (e.requireParentSurface && y.embedded && (g.warnings?.length ?? 0) > 0)
      throw new h("sandbox_not_visible", g.warnings[0], !0);
    for (const b of g.warnings ?? []) console.warn(`[vault-sandbox] Confirm surface advisory: ${b}`);
  }, d = () => c(!0), l = new Promise((w, y) => {
    o = w, a = y;
  }), u = () => {
    if (!(i || r)) {
      i = !0;
      try {
        c(!1), o();
      } catch (w) {
        a(w);
      }
    }
  }, f = typeof IntersectionObserver > "u" ? null : new IntersectionObserver(
    (w) => {
      const y = w[0], g = y?.isVisible;
      n = y ? {
        ratio: y.intersectionRatio,
        visible: g === void 0 ? y.intersectionRatio >= 0.99 : g === !0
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
function hx(e) {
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
async function yO(e) {
  let t = new TextEncoder().encode(e.value);
  try {
    const n = { name: e.name, kind: "static" }, r = await Zi(t, e.vmk, n);
    return { envelope: Yi(r, e.wrapMeta, n) };
  } finally {
    t?.fill(0), t = void 0;
  }
}
async function wO(e) {
  const t = Br(e.curve), n = dI(t);
  let r = n.privateKey;
  try {
    const i = {
      name: e.name,
      kind: "keypair",
      publicKey: n.publicKey,
      ...t === "ed25519" ? { curve: t } : {}
    }, o = await Zi(r, e.vmk, i);
    return {
      envelope: Yi(o, e.wrapMeta, i),
      publicKey: n.publicKey,
      addresses: t === "ed25519" ? { solana: Pd(n.publicKey) } : hi(n.publicKey)
    };
  } finally {
    r?.fill(0), r = void 0;
  }
}
function Sh(e) {
  return (e?.kind ?? "static") === "static";
}
function gO(e, t) {
  if (typeof e != "object" || e === null) throw new h("invalid_payload", "approveRelease item must be an object");
  const n = e;
  return {
    material: t(n.material),
    context: Gp(n.context)
  };
}
function yx(e) {
  const t = e[0]?.context.display;
  if (!t) throw new h("invalid_payload", "approveRelease requires at least one item");
  if (e[0].context.purpose !== "agent-deliver") throw new h("invalid_context", "approveRelease only accepts agent-deliver contexts");
  const n = Sw(e[0].context), r = Sg(e[0].context);
  for (const a of e) {
    if (a.context.purpose !== "agent-deliver") throw new h("invalid_context", "approveRelease only accepts agent-deliver contexts");
    if (Sw(a.context) !== n)
      throw new h("invalid_context", "approveRelease batch contexts must share one signed display block");
    if (Sg(a.context) !== r)
      throw new h("invalid_context", "approveRelease batch contexts must share one signed recipient");
  }
  const i = new Set(t.secrets.map((a) => `${a.name}:${a.kind}`));
  for (const a of e) {
    const { recordMetadata: s } = Ut(a.material.envelope), c = s?.kind ?? "static";
    if (!i.has(`${a.material.name}:${c}`))
      throw new h("invalid_context", "signed display block does not cover every release item");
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
function Sg(e) {
  if (!e.grantId) throw new h("invalid_context", "agent delivery context is missing grantId");
  if (!e.agent) throw new h("invalid_context", "agent delivery context is missing agent key");
  return se({ agent: e.agent, grantId: e.grantId });
}
async function mO(e) {
  if (e.items.length === 0) throw new h("invalid_payload", "approveRelease requires at least one item");
  const t = yx(e.items), n = await ir(e.wrapMeta, e.vmk), r = e.items.map((s) => s.context);
  for (const s of e.items)
    Ud({
      context: s.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: e.now
    });
  la(r, e.now);
  const i = await BP(r);
  await e.confirm({
    ...t,
    challenge: i
  });
  const o = e.now ?? Date.now();
  for (const s of e.items)
    Ud({
      context: s.context,
      rootMetadata: n,
      expectedPurpose: "agent-deliver",
      now: o
    });
  e.onApprovalAccepted?.(o), la(r, o);
  const a = [];
  for (const s of e.items) {
    const { sealed: c, recordMetadata: d } = Ut(s.material.envelope);
    if (!Sh(d)) throw new h("invalid_payload", "approveRelease requires static protected records");
    a.push(
      await cI(
        c,
        e.vmk,
        RP(s.context),
        Bn(s.material.name, d),
        await OP(s.context, s.material.name)
      )
    );
  }
  return e.consumeReplayIds !== !1 && await Es(r, o), { blindBoxes: a };
}
const Ag = "vault-signing-policy-downgrade", bO = `avibe:vault:signing-policy-downgrade:v1
`, Ho = 65536, vO = /^[A-Za-z0-9_-]{1,80}$/, Eg = ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"];
function me(e) {
  throw new h("policy_context_invalid", e);
}
function $i(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && me(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && me(`${n} has missing or unknown fields`), r;
}
function Of(e, t) {
  return (typeof e != "string" || e.length === 0) && me(`${t} must be a nonempty string`), e;
}
function Eu(e, t) {
  return (typeof e != "string" || !vO.test(e)) && me(`${t} is not a valid ID`), e;
}
function si(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && me("noncanonical policy base64");
  const r = G(e);
  return (r.length < t || r.length > n || ee(r) !== e) && me("policy base64 length or padding is invalid"), r;
}
const kO = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function xO(e) {
  let t = 0n;
  for (const i of e) {
    const o = kO.indexOf(i);
    o < 0 && me("invalid Base58 address"), t = t * 58n + BigInt(o);
  }
  const n = [];
  for (; t > 0n; )
    n.push(Number(t & 255n)), t >>= 8n;
  const r = /^1*/.exec(e)[0].length;
  return Uint8Array.from([...new Array(r).fill(0), ...n.reverse()]);
}
const Ig = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
function Pg(e, t, n) {
  (!e.startsWith(`bc1${Ig[t]}`) || e.length !== (n === 20 ? 42 : 62)) && me("invalid mainnet witness address");
  const r = [...e.slice(4, -6)].map((c) => {
    const d = Ig.indexOf(c);
    return d < 0 && me("invalid Bech32 address character"), d;
  });
  let i = 0, o = 0;
  const a = [];
  for (const c of r)
    i = (i << 5 | c) & 65535, o += 5, o >= 8 && (o -= 8, a.push(i >>> o & 255));
  (o >= 5 || (i & (1 << o) - 1) !== 0 || a.length !== n) && me("noncanonical witness address padding");
  const s = Uint8Array.from(a);
  return ef("bc", t, s) !== e && me("invalid witness address checksum"), s;
}
function _O(e, t) {
  if (e === null) return null;
  const n = Of(e, `addresses.${t}`);
  if (n.length > 128 && me("policy address is too long"), t === "eth")
    (!/^0x[0-9a-fA-F]{40}$/.test(n) || `0x${Bv(n.slice(2))}` !== n) && me("noncanonical EIP-55 address");
  else if (t === "btc_segwit") Pg(n, 0, 20);
  else if (t === "btc_taproot") Pg(n, 1, 32);
  else {
    const r = xO(n);
    t === "solana" ? (r.length !== 32 || ja(r) !== n) && me("noncanonical Solana address") : (r.length !== 25 || r[0] !== 0 || Ov(r.slice(0, 21)) !== n) && me("invalid mainnet P2PKH address");
  }
  return n;
}
function SO(e) {
  return bO + se(e);
}
function wx(e) {
  return ue(new TextEncoder().encode(SO(e)));
}
function gi(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || me("invalid policy expiry"), n <= 0) throw new h("policy_context_expired", "policy context has expired", !0);
  if (n > 15e4) throw new h("policy_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function gx(e, t, n = Date.now(), r) {
  try {
    const i = JSON.stringify(e);
    (i === void 0 || i.length > Ho) && me("policy context exceeds its size bound"), wn(e);
    const o = $i(e, ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "change", "factors"], "context");
    (o.v !== 1 || o.purpose !== Ag) && me("unsupported policy context version or purpose"), (o.origin !== t.origin || o.rpId !== t.hostname) && me("policy origin or RP does not match this sandbox");
    const a = Of(o.expiresAt, "expiresAt"), s = Date.parse(a);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(a) || !Number.isFinite(s) || new Date(s).toISOString() !== a) && me("policy expiry must be an exact UTC millisecond date"), si(o.nonce, 32, 32);
    const c = $i(o.target, ["secretId", "name", "protection", "signerKind", "account", "accountName", "addresses", "identitySha256"], "target");
    c.protection !== "standard" && c.protection !== "protected" && me("invalid protection tier"), c.signerKind !== "local" && c.signerKind !== "hd-seed" && me("unsupported signer kind"), (typeof c.identitySha256 != "string" || !/^[0-9a-f]{64}$/.test(c.identitySha256)) && me("invalid identity digest");
    const d = $i(c.addresses, Eg, "addresses"), l = Object.fromEntries(Eg.map((g) => [g, _O(d[g], g)]));
    if (c.signerKind === "hd-seed")
      (c.protection !== "standard" || typeof c.account != "number" || !Number.isSafeInteger(c.account) || c.account < 0 || c.account > 19) && me("invalid shared HD account"), c.accountName !== null && (typeof c.accountName != "string" || [...c.accountName].length < 1 || [...c.accountName].length > 80) && me("invalid HD account name"), (l.eth === null || l.btc_taproot === null || l.solana === null || l.btc_legacy !== null || l.btc_segwit !== null) && me("invalid shared HD address set");
    else {
      (c.account !== null || c.accountName !== null) && me("ordinary keys cannot carry an HD account");
      const g = l.eth !== null && l.btc_legacy !== null && l.btc_segwit !== null && l.btc_taproot !== null && l.solana === null, b = l.solana !== null && l.eth === null && l.btc_legacy === null && l.btc_segwit === null && l.btc_taproot === null;
      !g && !b && me("invalid ordinary key address set"), g && c.protection === "protected" && !p3(r) && me("this sandbox build does not support every protected Bitcoin address type");
    }
    const u = $i(o.change, ["field", "from", "to", "revision"], "change");
    (u.field !== "always_ask" || u.from !== !0 || u.to !== !1 || typeof u.revision != "string" || !/^(?:legacy|[0-9a-f]{32})$/.test(u.revision)) && me("only true-to-false always_ask changes are supported"), (!Array.isArray(o.factors) || o.factors.length === 0) && me("policy factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const w = o.factors.map((g) => {
      const b = $i(g, ["factorId", "credentialId"], "factor"), v = Eu(b.factorId, "factorId");
      si(b.credentialId, 1, 1023);
      const k = b.credentialId;
      return (v <= p || f.has(k)) && me("policy factors must have unique credentials and sorted unique IDs"), p = v, f.add(k), { factorId: v, credentialId: k };
    }), y = {
      v: 1,
      purpose: Ag,
      challengeId: Eu(o.challengeId, "challengeId"),
      nonce: o.nonce,
      expiresAt: a,
      rpId: o.rpId,
      origin: o.origin,
      target: {
        secretId: Eu(c.secretId, "secretId"),
        name: Of(c.name, "name"),
        protection: c.protection,
        signerKind: c.signerKind,
        account: c.account,
        accountName: c.accountName,
        addresses: l,
        identitySha256: c.identitySha256
      },
      change: { field: "always_ask", from: !0, to: !1, revision: u.revision },
      factors: w
    };
    return new TextEncoder().encode(se(y)).length > Ho && me("policy context exceeds its UTF-8 size bound"), gi(y, n), y;
  } catch (i) {
    if (i instanceof h) throw i;
    me("policy context is not canonical JSON");
  }
}
function AO(e, t) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && me("payload must be an object");
  const n = e, r = Object.keys(n), i = Object.hasOwn(n, "prfProbe"), o = i ? ["context", "prfProbe"] : ["context"];
  (r.length !== o.length || !o.every((c) => Object.hasOwn(n, c))) && me("payload has missing or unknown fields");
  const a = gx(n.context, t);
  if (!i) return { context: a };
  const s = Od(
    n.prfProbe,
    a.factors.map((c) => c.credentialId)
  );
  return { context: a, prfProbe: s };
}
function EO(e, t) {
  const n = gi(e), r = Math.min(12e4, Math.floor(n));
  if (r <= 0) throw new h("policy_context_expired", "policy context has expired", !0);
  return {
    challenge: new Uint8Array(wx(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: r,
    allowCredentials: e.factors.map((o) => ({ type: "public-key", id: new Uint8Array(si(o.credentialId, 1, 1023)).buffer }))
  };
}
function Cg(e) {
  return ee(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function Rf(e, t) {
  try {
    const n = $i(e, ["id", "rawId", "type", "response"], "assertion"), r = si(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== Cg(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && me("assertion does not identify a frozen factor");
    const i = $i(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = si(i.clientDataJSON, 1, Ho), a = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (a.type !== "webauthn.get" || a.challenge !== Cg(wx(t)) || a.origin !== t.origin || a.crossOrigin !== void 0 && a.crossOrigin !== !1) && me("assertion client data does not bind this policy context");
    const s = si(i.authenticatorData, 37, Ho), c = ue(new TextEncoder().encode(t.rpId));
    return ((s[32] & 5) !== 5 || !s.slice(0, 32).every((d, l) => d === c[l])) && me("assertion RP or UP/UV flags are invalid"), si(i.signature, 1, Ho), i.userHandle !== null && si(i.userHandle, 0, Ho), gi(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof h && n.code !== "policy_context_invalid" ? n : new h("authorization_result_invalid", "invalid policy assertion");
  }
}
async function IO(e, t, n) {
  if (t.aborted) throw t.reason;
  const r = n ? e0(n) : void 0;
  try {
    const i = EO(e);
    r && (i.extensions = yl(r));
    const o = await navigator.credentials.get({ publicKey: i, signal: t });
    if (t.aborted) throw t.reason;
    if (!o) throw new Error("passkey-cancelled");
    const a = Sa(o);
    let s;
    return n && r && (s = t0(o, a, n, r)), { assertion: Rf(a, e), ...s ? { prfProbe: s } : {} };
  } finally {
    r?.fill(0);
  }
}
const Tg = "vault-standard-reveal", PO = `avibe:vault:standard-reveal:v1
`, No = 65536, CO = 128, TO = /^[A-Za-z0-9_-]{1,80}$/, OO = /^[0-9a-f]{64}$/, RO = /[\u0000-\u001f\u007f]/;
function Ye(e) {
  throw new h("standard_reveal_context_invalid", e);
}
function is(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && Ye(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && Ye(`${n} has missing or unknown fields`), r;
}
function Iu(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || RO.test(e)) && Ye(`${t} must be a valid nonempty label`), e;
}
function Pu(e, t) {
  return (typeof e != "string" || !TO.test(e)) && Ye(`${t} is not a valid ID`), e;
}
function ci(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && Ye("noncanonical base64");
  const r = G(e);
  return (r.length < t || r.length > n || ee(r) !== e) && Ye("base64 length or padding is invalid"), r;
}
function BO(e) {
  return PO + se(e);
}
function mx(e) {
  return ue(new TextEncoder().encode(BO(e)));
}
function Yn(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || Ye("invalid reveal expiry"), n <= 0) throw new h("standard_reveal_context_expired", "reveal authorization has expired", !0);
  if (n > 15e4) throw new h("standard_reveal_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function bx(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > No) && Ye("reveal context exceeds its size bound"), wn(e);
    const i = is(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== Tg) && Ye("unsupported reveal context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && Ye("reveal origin or RP does not match this sandbox");
    const o = Iu(i.expiresAt, "expiresAt", 32), a = Date.parse(o);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(o) || !Number.isFinite(a) || new Date(a).toISOString() !== o) && Ye("reveal expiry must be an exact UTC millisecond date"), ci(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !OO.test(i.recipientPublicKeySha256)) && Ye("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const s = is(i.target, ["secretId", "name", "fields"], "target"), c = Pu(s.secretId, "target.secretId"), d = Iu(s.name, "target.name", 256);
    (!Array.isArray(s.fields) || s.fields.length === 0 || s.fields.length > CO) && Ye("target.fields must contain 1 to 128 fields");
    let l = "";
    const u = s.fields.map((g, b) => {
      const v = Iu(g, `target.fields[${b}]`, 128);
      return v <= l && Ye("target.fields must be strictly sorted and unique"), l = v, v;
    });
    (!Array.isArray(i.factors) || i.factors.length === 0) && Ye("reveal factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const w = i.factors.map((g) => {
      const b = is(g, ["factorId", "credentialId"], "factor"), v = Pu(b.factorId, "factorId");
      ci(b.credentialId, 1, 1023);
      const k = b.credentialId;
      return (v <= p || f.has(k)) && Ye("reveal factors must have unique credentials and sorted unique IDs"), p = v, f.add(k), { factorId: v, credentialId: k };
    }), y = {
      v: 1,
      purpose: Tg,
      challengeId: Pu(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: { secretId: c, name: d, fields: u },
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: w
    };
    return new TextEncoder().encode(se(y)).length > No && Ye("reveal context exceeds its UTF-8 size bound"), Yn(y, n), y;
  } catch (r) {
    if (r instanceof h) throw r;
    Ye("reveal context is not canonical JSON");
  }
}
function KO(e, t) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && Ye("payload must be an object");
  const n = e, r = Object.keys(n), i = Object.hasOwn(n, "prfProbe"), o = i ? ["context", "prfProbe"] : ["context"];
  (r.length !== o.length || !o.every((c) => Object.hasOwn(n, c))) && Ye("payload has missing or unknown fields");
  const a = bx(n.context, t);
  if (!i) return { context: a };
  const s = Od(
    n.prfProbe,
    a.factors.map((c) => c.credentialId)
  );
  return { context: a, prfProbe: s };
}
function $O(e, t) {
  const n = Yn(e), r = Math.min(12e4, Math.floor(n));
  if (r <= 0) throw new h("standard_reveal_context_expired", "reveal authorization has expired", !0);
  return {
    challenge: new Uint8Array(mx(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: r,
    allowCredentials: e.factors.map((o) => ({
      type: "public-key",
      id: new Uint8Array(ci(o.credentialId, 1, 1023)).buffer
    }))
  };
}
function Og(e) {
  return ee(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function Bf(e, t) {
  try {
    const n = is(e, ["id", "rawId", "type", "response"], "assertion"), r = ci(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== Og(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && Ye("assertion does not identify a frozen factor");
    const i = is(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = ci(i.clientDataJSON, 1, No), a = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (a.type !== "webauthn.get" || a.challenge !== Og(mx(t)) || a.origin !== t.origin || a.crossOrigin !== void 0 && a.crossOrigin !== !1) && Ye("assertion client data does not bind this reveal context");
    const s = ci(i.authenticatorData, 37, No), c = ue(new TextEncoder().encode(t.rpId));
    return ((s[32] & 5) !== 5 || !s.slice(0, 32).every((d, l) => d === c[l])) && Ye("assertion RP or UP/UV flags are invalid"), ci(i.signature, 1, No), i.userHandle !== null && ci(i.userHandle, 0, No), Yn(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof h && n.code !== "standard_reveal_context_invalid" ? n : new h("authorization_result_invalid", "invalid standard reveal assertion");
  }
}
async function UO(e, t, n) {
  if (t.aborted) throw t.reason;
  const r = n ? e0(n) : void 0;
  try {
    const i = $O(e);
    r && (i.extensions = yl(r));
    const o = await navigator.credentials.get({ publicKey: i, signal: t });
    if (t.aborted) throw t.reason;
    if (!o) throw new Error("passkey-cancelled");
    const a = Sa(o);
    let s;
    return n && r && (s = t0(o, a, n, r)), { assertion: Bf(a, e), ...s ? { prfProbe: s } : {} };
  } finally {
    r?.fill(0);
  }
}
const Rg = "vault-standard-upgrade", LO = `avibe:vault:standard-upgrade:v1
`, Mo = 65536, vx = 128, zO = 300 * 1e3, HO = /^[A-Za-z0-9_-]{1,80}$/, NO = /^[0-9a-f]{64}$/, MO = /[\u0000-\u001f\u007f]/, DO = /^[A-Za-z_][A-Za-z0-9_]*$/, kx = /^[a-z][a-z0-9_]{0,63}$/;
let ot = null;
const ya = /* @__PURE__ */ new Map();
let Ii = 0;
function Ro(e) {
  if (!e.controller.signal.aborted) return;
  const t = e.controller.signal.reason;
  throw t instanceof h ? t : new h("authorization_cancelled", "upgrade session cancelled", !0);
}
function Ir(e, t = "upgrade session cancelled") {
  e.controller.signal.aborted || e.controller.abort(new h("authorization_cancelled", t, !0));
  try {
    e.keypair.destroy();
  } finally {
    ot === e && (ot = null), ya.get(e.id) === e && ya.delete(e.id);
  }
}
function Ah(e = "upgrade session cancelled") {
  for (const t of [...ya.values()])
    Ir(t, e);
}
bl((e) => {
  if (e.kind === "commit" || e.kind === "root-switch") {
    let n = !1;
    ot && (ot.unlockingWrapMeta === null || !ki(ot.unlockingWrapMeta, e.wrapMeta)) && (n = !0, Ir(ot, "vault root changed"));
    for (const r of [...ya.values()])
      (!r.authorized || !ki(r.authorized.wrapMeta, e.wrapMeta)) && (n = !0, Ir(r, "vault root changed"));
    n && (Ii += 1);
    return;
  }
  Ii += 1;
  const t = e.kind === "unload" ? "sandbox unloaded" : "vault locked";
  ot && Ir(ot, t), Ah(t);
});
function $e(e) {
  throw new h("standard_upgrade_context_invalid", e);
}
function Xn(e, t, n) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && $e(`${n} must be an object`);
  const r = e;
  return (Object.keys(r).length !== t.length || !t.every((i) => Object.hasOwn(r, i))) && $e(`${n} has missing or unknown fields`), r;
}
function os(e, t, n) {
  return (typeof e != "string" || e.length === 0 || [...e].length > n || MO.test(e)) && $e(`${t} must be a valid nonempty label`), e;
}
function Ji(e, t) {
  return (typeof e != "string" || !HO.test(e)) && $e(`${t} is not a valid ID`), e;
}
function Nt(e, t, n) {
  (typeof e != "string" || e.length > 4 * Math.ceil(n / 3) || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(e)) && $e("noncanonical base64");
  const r = G(e);
  return (r.length < t || r.length > n || ee(r) !== e) && $e("base64 length or padding is invalid"), r;
}
function FO(e) {
  return LO + se(e);
}
function Eh(e) {
  return ue(new TextEncoder().encode(FO(e)));
}
function Pn(e, t = Date.now()) {
  const n = Date.parse(e.expiresAt) - t;
  if (Number.isFinite(n) || $e("invalid upgrade expiry"), n <= 0) throw new h("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  if (n > 15e4) throw new h("standard_upgrade_context_clock_skew", "check this device's clock and retry", !0);
  return n;
}
function xx(e, t, n = Date.now()) {
  try {
    const r = JSON.stringify(e);
    (r === void 0 || r.length > Mo) && $e("upgrade context exceeds its size bound"), wn(e);
    const i = Xn(
      e,
      ["v", "purpose", "challengeId", "nonce", "expiresAt", "rpId", "origin", "target", "recipientPublicKeySha256", "factors"],
      "context"
    );
    (i.v !== 1 || i.purpose !== Rg) && $e("unsupported upgrade context version or purpose"), (i.origin !== t.origin || i.rpId !== t.hostname) && $e("upgrade origin or RP does not match this sandbox");
    const o = os(i.expiresAt, "expiresAt", 32), a = Date.parse(o);
    (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(o) || !Number.isFinite(a) || new Date(a).toISOString() !== o) && $e("upgrade expiry must be an exact UTC millisecond date"), Nt(i.nonce, 32, 32), (typeof i.recipientPublicKeySha256 != "string" || !NO.test(i.recipientPublicKeySha256)) && $e("recipientPublicKeySha256 must be 64 lowercase hex characters");
    const s = Xn(i.target, ["secretId", "name", "fields"], "target"), c = Ji(s.secretId, "target.secretId"), d = os(s.name, "target.name", 256);
    DO.test(d) || $e("target.name must be a valid vault secret name"), (!Array.isArray(s.fields) || s.fields.length === 0 || s.fields.length > vx) && $e("target.fields must contain 1 to 128 fields");
    let l = "";
    const u = s.fields.map((g, b) => {
      const v = os(g, `target.fields[${b}]`, 64);
      return kx.test(v) || $e(`target.fields[${b}] is not a valid field name`), v <= l && $e("target.fields must be strictly sorted and unique"), l = v, v;
    });
    (!Array.isArray(i.factors) || i.factors.length === 0) && $e("upgrade factors must be nonempty");
    const f = /* @__PURE__ */ new Set();
    let p = "";
    const w = i.factors.map((g) => {
      const b = Xn(g, ["factorId", "credentialId"], "factor"), v = Ji(b.factorId, "factorId");
      Nt(b.credentialId, 1, 1023);
      const k = b.credentialId;
      return (v <= p || f.has(k)) && $e("upgrade factors must have unique credentials and sorted unique IDs"), p = v, f.add(k), { factorId: v, credentialId: k };
    }), y = {
      v: 1,
      purpose: Rg,
      challengeId: Ji(i.challengeId, "challengeId"),
      nonce: i.nonce,
      expiresAt: o,
      rpId: i.rpId,
      origin: i.origin,
      target: { secretId: c, name: d, fields: u },
      recipientPublicKeySha256: i.recipientPublicKeySha256,
      factors: w
    };
    return new TextEncoder().encode(se(y)).length > Mo && $e("upgrade context exceeds its UTF-8 size bound"), Pn(y, n), y;
  } catch (r) {
    if (r instanceof h) throw r;
    $e("upgrade context is not canonical JSON");
  }
}
function jO(e, t, n = Date.now()) {
  const r = Xn(e, ["upgradeSessionId", "context", "wrapMeta"], "payload"), i = Ji(r.upgradeSessionId, "upgradeSessionId");
  if (typeof r.wrapMeta != "string" || r.wrapMeta.length === 0)
    throw new h("invalid_payload", "wrapMeta must be a non-empty string");
  const o = xx(r.context, t, n);
  return { upgradeSessionId: i, context: o, wrapMeta: r.wrapMeta };
}
function VO(e) {
  const t = Xn(e, ["upgradeSessionId", "requestId", "wrapMeta", "items"], "payload"), n = Ji(t.upgradeSessionId, "upgradeSessionId"), r = Ji(t.requestId, "requestId");
  if (typeof t.wrapMeta != "string" || t.wrapMeta.length === 0)
    throw new h("invalid_payload", "wrapMeta must be a non-empty string");
  if (!Array.isArray(t.items) || t.items.length === 0 || t.items.length > vx)
    throw new h("invalid_payload", "items must contain 1 to 128 blind-box entries");
  const i = t.items.map((o, a) => {
    const s = Xn(o, ["field", "name", "blindBox"], `items[${a}]`), c = os(s.field, `items[${a}].field`, 64);
    kx.test(c) || $e(`items[${a}].field is invalid`);
    const d = os(s.name, `items[${a}].name`, 320), l = Xn(s.blindBox, ["scheme", "enc", "ct"], `items[${a}].blindBox`);
    if (l.scheme !== ia)
      throw new h("invalid_payload", `items[${a}].blindBox has unsupported scheme`);
    return Nt(l.enc, 32, 32), Nt(l.ct, 16, 1024 * 1024), {
      field: c,
      name: d,
      blindBox: {
        scheme: ia,
        enc: l.enc,
        ct: l.ct
      }
    };
  });
  return { upgradeSessionId: n, requestId: r, wrapMeta: t.wrapMeta, items: i };
}
function WO(e) {
  if (e == null) return {};
  if (typeof e != "object" || Array.isArray(e))
    throw new h("invalid_payload", "cancel payload must be an object");
  const t = e, n = Object.keys(t);
  if (n.length === 0) return {};
  if (n.length !== 1 || !Object.hasOwn(t, "upgradeSessionId"))
    throw new h("invalid_payload", "cancel payload has unknown fields");
  return { upgradeSessionId: Ji(t.upgradeSessionId, "upgradeSessionId") };
}
function Bg(e) {
  (e === null || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && $e("prfUnlock must be an object");
  const t = e, n = Object.hasOwn(t, "credentialIds"), r = Xn(e, n ? ["credentialId", "credentialIds", "prfSalt"] : ["credentialId", "prfSalt"], "prfUnlock");
  Nt(r.credentialId, 1, 1023), Nt(r.prfSalt, 16, 128);
  let i;
  if (n) {
    (!Array.isArray(r.credentialIds) || r.credentialIds.length === 0 || r.credentialIds.length > 2) && $e("prfUnlock.credentialIds must contain 1 or 2 credentials");
    const o = /* @__PURE__ */ new Set();
    i = r.credentialIds.map((a) => {
      Nt(a, 1, 1023);
      const s = a;
      return o.has(s) && $e("duplicate credentialId in prfUnlock.credentialIds"), o.add(s), s;
    }), o.has(r.credentialId) || $e("prfUnlock.credentialId must appear in credentialIds");
  }
  return {
    credentialId: r.credentialId,
    ...i ? { credentialIds: i } : {},
    prfSalt: r.prfSalt
  };
}
function Kf(e) {
  return ee(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function qO(e) {
  const t = Pn(e), n = Math.min(12e4, Math.floor(t));
  if (n <= 0) throw new h("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  return {
    challenge: new Uint8Array(Eh(e)).buffer,
    rpId: e.rpId,
    userVerification: "required",
    timeout: n,
    allowCredentials: e.factors.map((r) => ({
      type: "public-key",
      id: new Uint8Array(Nt(r.credentialId, 1, 1023)).buffer
    }))
  };
}
function as(e, t) {
  try {
    const n = Xn(e, ["id", "rawId", "type", "response"], "assertion"), r = Nt(n.rawId, 1, 1023);
    (n.type !== "public-key" || n.id !== Kf(r) || !t.factors.some((d) => d.credentialId === n.rawId)) && $e("assertion does not identify a frozen factor");
    const i = Xn(n.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"], "assertion.response"), o = Nt(i.clientDataJSON, 1, Mo), a = JSON.parse(new TextDecoder("utf-8", { fatal: !0 }).decode(o));
    (a.type !== "webauthn.get" || a.challenge !== Kf(Eh(t)) || a.origin !== t.origin || a.crossOrigin !== void 0 && a.crossOrigin !== !1) && $e("assertion client data does not bind this upgrade context");
    const s = Nt(i.authenticatorData, 37, Mo), c = ue(new TextEncoder().encode(t.rpId));
    return ((s[32] & 5) !== 5 || !s.slice(0, 32).every((d, l) => d === c[l])) && $e("assertion RP or UP/UV flags are invalid"), Nt(i.signature, 1, Mo), i.userHandle !== null && Nt(i.userHandle, 0, Mo), Pn(t), { id: n.id, rawId: n.rawId, type: "public-key", response: { ...i } };
  } catch (n) {
    throw n instanceof h && n.code !== "standard_upgrade_context_invalid" ? n : new h("authorization_result_invalid", "invalid standard upgrade assertion");
  }
}
async function GO(e, t, n) {
  if (t.aborted) throw t.reason;
  if (!n) {
    const c = await navigator.credentials.get({
      publicKey: qO(e),
      signal: t
    });
    if (t.aborted) throw t.reason;
    if (!c) throw new Error("passkey-cancelled");
    return { kind: "assertion", assertion: as(Sa(c), e) };
  }
  const r = n.credentialIds ?? [n.credentialId];
  if (r.some((c) => !e.factors.some((d) => d.credentialId === c)))
    throw new h("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
  const i = Pn(e), o = Math.min(12e4, Math.floor(i));
  if (o <= 0) throw new h("standard_upgrade_context_expired", "upgrade authorization has expired", !0);
  const a = Nt(n.prfSalt, 16, 128), s = await Qa(
    r.map((c) => ({ credentialId: c, prfSalt: a })),
    e.rpId,
    Eh(e),
    t,
    o
  );
  try {
    if (t.aborted) throw t.reason;
    return {
      kind: "standard-upgrade-unlock",
      assertion: as(s.assertion, e),
      prfOutput: ee(s.prfOutput),
      prfSalt: ee(s.prfSalt)
    };
  } finally {
    s.prfOutput.fill(0), a.fill(0);
  }
}
function ZO(e, t) {
  if (e.length !== t.length) return !1;
  let n = 0;
  for (let r = 0; r < e.length; r += 1) n |= e[r] ^ t[r];
  return n === 0;
}
async function YO(e) {
  const t = { name: e.name, kind: "static" }, n = await Zi(e.plaintext, e.vmk, t), r = Yi(n, e.wrapMeta, t), i = e.transformEnvelopeForTest ? e.transformEnvelopeForTest(r) : r;
  let o;
  try {
    const a = Ut(i);
    if (o = await cn(
      a.sealed,
      e.vmk,
      Bn(e.name, a.recordMetadata)
    ), !ZO(o, e.plaintext))
      throw new h("upgrade_self_verify_failed", "sealed envelope failed byte-for-byte self-verification");
    return i;
  } catch (a) {
    throw a instanceof h && a.code === "upgrade_self_verify_failed" ? a : new h("upgrade_self_verify_failed", "sealed envelope could not be reopened for self-verification");
  } finally {
    o?.fill(0);
  }
}
function XO() {
  const e = crypto.getRandomValues(new Uint8Array(18));
  return `upg_${Kf(e)}`;
}
function Zd(e = "upgrade session cancelled") {
  ot && Ir(ot, e);
}
function Gs() {
  Ii += 1, Zd("vault locked"), Ah("vault locked");
}
async function JO(e = Date.now()) {
  const t = ++Ii;
  Zd("upgrade session superseded");
  const n = await Ev();
  if (Ii !== t)
    throw n.destroy(), new h("upgrade_session_invalid", "sandbox upgrade session was invalidated during initialization", !0);
  Zd("upgrade session superseded");
  const r = XO();
  return ot = {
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
function Zs(e, t = Date.now()) {
  if (!ot || ot.id !== e)
    throw new h("upgrade_session_invalid", "no active sandbox upgrade session matches this id");
  if (t - ot.createdAt > zO)
    throw Ii += 1, Ir(ot, "upgrade session expired"), new h("upgrade_session_expired", "sandbox upgrade session expired", !0);
  return ot;
}
function QO(e, t = Date.now()) {
  return Zs(e, t).controller.signal;
}
async function eR(e, t, n, r = Date.now()) {
  const i = Zs(e, r);
  i.unlockingWrapMeta = t;
  try {
    return await n();
  } finally {
    i.unlockingWrapMeta = null;
  }
}
function Uc(e, t, n = Date.now()) {
  const r = Zs(e, n);
  if (r.authorized !== null)
    throw new h("upgrade_session_used", "this sandbox upgrade session was already authorized");
  if (t.recipientPublicKeySha256 !== r.keypair.publicKeySha256)
    throw new h(
      "upgrade_recipient_key_mismatch",
      "upgrade context recipientPublicKeySha256 does not match this sandbox session key"
    );
}
function tR(e, t, n, r = Date.now()) {
  const i = Zs(e, r);
  if (t.recipientPublicKeySha256 !== i.keypair.publicKeySha256)
    throw new h(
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
async function nR(e) {
  const t = Zs(e.upgradeSessionId, e.now);
  ot = null, ya.set(t.id, t);
  try {
    Ro(t);
    const n = t.authorized;
    if (!n)
      throw new h("upgrade_session_unauthorized", "sandbox upgrade session has not been authorized");
    if (!ki(e.wrapMeta, n.wrapMeta))
      throw new h("upgrade_root_mismatch", "vault root does not match the authorized upgrade session");
    if (e.requestId !== n.requestId)
      throw new h("upgrade_request_mismatch", "requestId does not match the authorized upgrade challenge");
    if (e.items.length !== n.fields.length)
      throw new h("upgrade_fields_mismatch", "blind-box item count does not match authorized fields");
    const r = new Set(n.fields), i = /* @__PURE__ */ new Set(), o = /* @__PURE__ */ new Set();
    let a = !1;
    for (const c of e.items) {
      if (!r.has(c.field) || i.has(c.field))
        throw new h("upgrade_fields_mismatch", "blind-box fields do not match the authorized field set");
      i.add(c.field);
      const d = c.name === n.secretName, l = c.name === `${n.secretName}.${c.field}`;
      if (!d && !l)
        throw new h("upgrade_record_name_mismatch", "blind-box record name does not match the authorized secret");
      if (d) {
        if (a)
          throw new h("upgrade_record_name_mismatch", "multiple items claimed the default secret record name");
        a = !0;
      }
      if (o.has(c.name))
        throw new h("upgrade_record_name_mismatch", "duplicate blind-box record name");
      o.add(c.name);
    }
    const s = [];
    for (const c of e.items) {
      Ro(t);
      let d;
      try {
        try {
          d = await t.keypair.openRaw(c.blindBox, e.requestId, c.name);
        } catch (u) {
          throw Ro(t), u;
        }
        Ro(t);
        const l = await YO({
          name: c.name,
          plaintext: d,
          vmk: e.vmk,
          wrapMeta: e.wrapMeta,
          ...e.transformEnvelopeForTest ? { transformEnvelopeForTest: (u) => e.transformEnvelopeForTest(u, c) } : {}
        });
        Ro(t), s.push({ field: c.field, name: c.name, envelope: l });
      } finally {
        d?.fill(0);
      }
    }
    return Ro(t), { envelopes: s };
  } finally {
    Ir(t, "upgrade session completed");
  }
}
function _x(e) {
  if (e === void 0) {
    Ii += 1, Zd("upgrade session cancelled"), Ah("upgrade session cancelled");
    return;
  }
  const t = ot && ot.id === e ? ot : null, n = ya.get(e) ?? null;
  !t && !n || (Ii += 1, t && Ir(t, "upgrade session cancelled"), n && n !== t && Ir(n, "upgrade session cancelled"));
}
const Kg = "00000000-0000-0000-0000-000000000000", rR = /* @__PURE__ */ new Set([
  "apple_passwords",
  "1password",
  "bitwarden",
  "dashlane",
  "proton_pass",
  "keepassxc",
  "google_password_manager",
  "chrome_mac",
  "security_key",
  "unknown"
]);
function Sx(e) {
  return typeof e == "string" && rR.has(e);
}
const iR = {
  "fbfc3007-154e-4ecc-8c0b-6e020557d7bd": { providerId: "apple_passwords", synced: !0 },
  "dd4ec289-e01d-41c9-bb89-70fa845d4bf2": { providerId: "apple_passwords", synced: !0 },
  "bada5566-a7aa-401f-bd96-45619a55120d": { providerId: "1password", synced: !0 },
  "d548826e-79b4-db40-a3d8-11116f7e8349": { providerId: "bitwarden", synced: !0 },
  "531126d6-e717-415c-9320-3d9aa6981239": { providerId: "dashlane", synced: !0 },
  "50726f74-6f6e-5061-7373-50726f746f6e": { providerId: "proton_pass", synced: !0 },
  "fdb141b2-5d84-443e-8a35-4698c205a502": { providerId: "keepassxc", synced: !1 },
  "ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4": { providerId: "google_password_manager", synced: !0 },
  "adce0002-35bc-c60a-648b-0b25f1f05503": { providerId: "chrome_mac", synced: !1 }
}, oR = /* @__PURE__ */ new Set([
  "apple_passwords",
  "1password",
  "bitwarden",
  "dashlane",
  "proton_pass",
  "google_password_manager"
]), aR = /* @__PURE__ */ new Set(["usb", "nfc", "ble"]), sR = 16, cR = 128 * 1024, dR = new TextDecoder("utf-8", { fatal: !0 });
function td(e, t) {
  if (t >= e.length) throw new Error("truncated CBOR item");
  const n = e[t], r = n >>> 5, i = n & 31;
  let o = t + 1;
  if (i < 24) return { major: r, ai: i, arg: i, next: o };
  if (i === 24) {
    if (o + 1 > e.length) throw new Error("truncated CBOR uint8");
    return { major: r, ai: i, arg: e[o], next: o + 1 };
  }
  if (i === 25) {
    if (o + 2 > e.length) throw new Error("truncated CBOR uint16");
    return { major: r, ai: i, arg: e[o] << 8 | e[o + 1], next: o + 2 };
  }
  if (i === 26) {
    if (o + 4 > e.length) throw new Error("truncated CBOR uint32");
    const a = (e[o] << 24 >>> 0) + (e[o + 1] << 16) + (e[o + 2] << 8) + e[o + 3];
    return { major: r, ai: i, arg: a, next: o + 4 };
  }
  if (i === 27) {
    if (o + 8 > e.length) throw new Error("truncated CBOR uint64");
    const a = (e[o] << 24 >>> 0) + (e[o + 1] << 16) + (e[o + 2] << 8) + e[o + 3], s = (e[o + 4] << 24 >>> 0) + (e[o + 5] << 16) + (e[o + 6] << 8) + e[o + 7];
    if (a > 2097151) throw new Error("CBOR integer exceeds safe range");
    return { major: r, ai: i, arg: a * 4294967296 + s, next: o + 8 };
  }
  throw new Error("indefinite-length or unsupported CBOR additional info");
}
function Va(e, t, n) {
  if (n > sR) throw new Error("CBOR nesting exceeds bound");
  const { major: r, arg: i, next: o } = td(e, t);
  if (r === 0 || r === 1 || r === 7)
    return o;
  if (r === 2 || r === 3) {
    if (o + i > e.length) throw new Error("truncated CBOR string");
    return o + i;
  }
  if (r === 4) {
    let a = o;
    for (let s = 0; s < i; s++) a = Va(e, a, n + 1);
    return a;
  }
  if (r === 5) {
    let a = o;
    for (let s = 0; s < i; s++)
      a = Va(e, a, n + 1), a = Va(e, a, n + 1);
    return a;
  }
  if (r === 6)
    return Va(e, o, n + 1);
  throw new Error("invalid CBOR major type");
}
function lR(e) {
  const t = typeof e == "string" ? G(e) : xa(e, "attestationObject");
  if (t.byteLength === 0 || t.byteLength > cR)
    throw new Error("attestationObject length out of bounds");
  const n = td(t, 0);
  if (n.major !== 5) throw new Error("attestationObject must be a definite-length CBOR map");
  let r = n.next, i;
  const o = /* @__PURE__ */ new Set();
  for (let a = 0; a < n.arg; a++) {
    const s = td(t, r);
    if (s.major !== 3)
      throw new Error("attestationObject map key must be a UTF-8 text string");
    if (s.next + s.arg > t.length) throw new Error("truncated CBOR map key");
    const c = dR.decode(t.subarray(s.next, s.next + s.arg));
    if (o.has(c)) throw new Error(`duplicate key in attestationObject: ${c}`);
    if (o.add(c), r = s.next + s.arg, c === "authData") {
      const d = td(t, r);
      if (d.major !== 2 || d.next + d.arg > t.length)
        throw new Error("attestationObject authData must be a definite byte string");
      i = t.slice(d.next, d.next + d.arg), r = d.next + d.arg;
    } else
      r = Va(t, r, 1);
  }
  if (r !== t.length) throw new Error("trailing bytes in attestationObject");
  if (!i) throw new Error("attestationObject missing authData");
  return i;
}
function uR(e) {
  if (e.byteLength !== 16) throw new Error("AAGUID must be 16 bytes");
  const t = Array.from(e, (n) => n.toString(16).padStart(2, "0")).join("");
  return `${t.slice(0, 8)}-${t.slice(8, 12)}-${t.slice(12, 16)}-${t.slice(16, 20)}-${t.slice(20, 32)}`;
}
function fR(e) {
  if (e.byteLength < 37) throw new Error("authenticatorData is shorter than 37 bytes");
  const t = e[32], n = {
    up: (t & 1) !== 0,
    uv: (t & 4) !== 0,
    be: (t & 8) !== 0,
    bs: (t & 16) !== 0,
    at: (t & 64) !== 0
  };
  if (!n.at) throw new Error("attestation authenticatorData missing AT flag");
  if (e.byteLength < 53) throw new Error("attested credential data is truncated");
  return { aaguid: uR(e.subarray(37, 53)), authFlags: n };
}
function pR(e) {
  const t = lR(e);
  return fR(t);
}
function hR(e) {
  const t = e.aaguid.toLowerCase(), n = iR[t];
  if (n)
    return {
      aaguid: t,
      providerId: n.providerId,
      independence: "verified",
      synced: n.synced
    };
  const r = (e.transports ?? []).map((a) => String(a).toLowerCase()), i = r.some((a) => aR.has(a)), o = r.includes("internal");
  return !e.be && i && !o ? {
    aaguid: t,
    providerId: "security_key",
    independence: "verified",
    synced: !1
  } : {
    aaguid: t,
    providerId: "unknown",
    independence: "unverified",
    synced: !1
  };
}
function yR(e) {
  const t = e.response, n = t?.attestationObject;
  if (typeof n != "string" || n.length === 0)
    throw new h("authorization_result_invalid", "registration attestationObject is missing");
  const r = Array.isArray(t.transports) ? t.transports.filter((a) => typeof a == "string") : [];
  let i;
  try {
    i = pR(n);
  } catch {
    throw new h("authorization_result_invalid", "registration attestationObject is malformed");
  }
  return {
    ...hR({
      aaguid: i.aaguid,
      be: i.authFlags.be,
      transports: r
    }),
    authFlags: i.authFlags
  };
}
function wR(e) {
  const t = "credential" in e && e.credential ? e.credential : e;
  return yR(t);
}
function Ax(e, t, n) {
  if (e === "apple_passwords" && t.providerId === "apple_passwords")
    throw new h(
      "passkey_same_store_apple",
      "second passkey cannot be stored in Apple Passwords alongside an existing Apple Passwords passkey"
    );
  if (e && oR.has(e) && e === t.providerId)
    throw new h(
      "passkey_same_store",
      "second passkey cannot be stored in the same synced password manager"
    );
  const r = typeof n?.existingAaguid == "string" ? n.existingAaguid.trim().toLowerCase() : "", i = typeof t.aaguid == "string" ? t.aaguid.trim().toLowerCase() : "";
  if (r.length > 0 && i.length > 0 && r !== Kg && i !== Kg && r === i && t.authFlags?.be === !0)
    throw new h(
      "passkey_same_store",
      "second passkey was saved in the same synced passkey store"
    );
  if ((e == null || e === "unknown") && t.providerId === "apple_passwords" && n?.allowLegacyAppleConfirm !== !0)
    throw new h(
      "passkey_legacy_apple_unconfirmed",
      "cannot store second passkey in Apple Passwords without confirming the existing passkey is stored elsewhere"
    );
  if (t.providerId === "unknown" && n?.allowUnverifiedStoreConfirm !== !0)
    throw new h(
      "passkey_unknown_store_unconfirmed",
      "cannot determine where the new passkey was stored without explicit owner confirmation"
    );
  return t;
}
const Yd = "vault-passkey-rotate-authorize", gR = `avibe:vault:passkey-rotate:v1
`, Ex = "vault-passkey-rotate-verify", mR = `avibe:vault:passkey-rotate-verify:v1
`, bR = `avibe:vault:passkey-rotate-context:v1
`, vR = "avibe:vault:passkey-rotate-proof:v1", kR = "avibe:vault:passkey-rotate-proof:v2", xR = "avibe:vault:passkey-rotate-proof-key:v1", Ix = 300 * 1e3, $f = 30 * 1e3, Jn = 5, Px = "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945", _R = /* @__PURE__ */ new Set([
  "passkey_same_store_blocked",
  "passkey_same_store_apple",
  "passkey_same_store",
  "passkey_prf_unavailable",
  "passkey_legacy_apple_unconfirmed",
  "passkey_unknown_store_unconfirmed",
  "passkey_cancelled"
]);
function Yo(e) {
  return _R.has(e);
}
class mi extends h {
  constructor() {
    super("rotation_session_invalid", "passkey creation is already in progress", !0), this.name = "PasskeyRotateConcurrentCreateError";
  }
}
class Uf extends h {
  attemptId;
  constructor(t) {
    super(
      "passkey_legacy_apple_unconfirmed",
      "legacy passkey storage location is unknown; owner confirmation required before saving in Apple Passwords"
    ), this.name = "PasskeyRotateLegacyAppleUnconfirmedError", this.attemptId = t;
  }
}
class Cx extends h {
  attemptId;
  constructor(t) {
    super(
      "passkey_unknown_store_unconfirmed",
      "new passkey storage location could not be identified; owner confirmation required"
    ), this.name = "PasskeyRotateUnknownStoreUnconfirmedError", this.attemptId = t;
  }
}
const or = new TextEncoder(), Dt = 65536, SR = 4096, Tx = 4 * 1024 * 1024, nd = /^[0-9a-f]{64}$/, Qi = /^[A-Za-z0-9_-]{16,128}$/, $g = /^[A-Za-z0-9_-]{1,128}$/, AR = /^[A-Za-z_][A-Za-z0-9_]*$/, Ks = /^[A-Za-z_][A-Za-z0-9_]*(?:\.[a-z][a-z0-9_]{0,63})?$/, Ox = /^[a-z][a-z0-9_]{0,63}$/, Lf = /[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/;
function V(e) {
  throw new h("invalid_payload", e);
}
function $r(e) {
  try {
    return e();
  } catch (t) {
    if (t instanceof h) throw t;
    V("invalid passkey rotation payload");
  }
}
function le(e, t, n) {
  return (typeof e != "string" || !e.length || e.length > t || Lf.test(e) || n && !n.test(e)) && V("invalid passkey rotation field"), e;
}
function eo(e) {
  return (!e || typeof e != "object" || Array.isArray(e) || Object.getPrototypeOf(e) !== Object.prototype && Object.getPrototypeOf(e) !== null) && V("expected a plain object"), e;
}
function st(e, t, n = []) {
  const r = eo(e);
  return (t.some((i) => !Object.hasOwn(r, i)) || Object.keys(r).some((i) => !t.includes(i) && !n.includes(i))) && V("missing or unexpected rotation fields"), r;
}
function Pi(e, t = Dt) {
  let n = t;
  function r(o, a) {
    if ((a > 16 || --n < 0) && V("rotation JSON exceeds bounds"), typeof o == "string")
      n -= o.length, (n < 0 || Lf.test(o)) && V("invalid rotation string");
    else if (o && typeof o == "object") {
      Array.isArray(o) ? (o.length > n || Object.keys(o).length !== o.length) && V("invalid rotation array") : eo(o);
      for (const [s, c] of Object.entries(o))
        n -= s.length, (Lf.test(s) || ["__proto__", "prototype", "constructor"].includes(s)) && V("unsafe rotation field"), r(c, a + 1);
    }
  }
  r(e, 0), wn(e);
  const i = JSON.stringify(e);
  return or.encode(i).length > t && V("rotation JSON exceeds byte limit"), JSON.parse(i);
}
function Qn(e) {
  (e.length > Dt || or.encode(e).length > Dt) && V("rotation JSON exceeds byte limit");
  const t = eo(Pi(JSON.parse(e))), n = (r) => r.replace(/"(?:[^"\\]|\\.)*"/g, "").split(":").length;
  return n(e) !== n(JSON.stringify(t)) && V("duplicate rotation field"), t;
}
function Ge(e, t, n = t) {
  const r = le(e, Math.ceil(n / 3) * 4), i = G(r);
  return (i.length < t || i.length > n || ee(i) !== r) && V("invalid base64 field"), i;
}
function Ug(e) {
  return ee(e).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function uo(e, t) {
  try {
    const n = G(e), r = G(t);
    return n.length > 0 && oe(n, r);
  } catch {
    return !1;
  }
}
function Ih(e) {
  const t = le(e, 88, /^[a-zA-Z0-9+/_-]+={0,2}$/);
  /[+/]/.test(t) && /[-_]/.test(t) && V("mixed user handle alphabets");
  const n = G(t), r = t.replace(/-/g, "+").replace(/_/g, "/"), i = ee(n);
  return (!n.length || n.length > 64 || r !== i && r !== i.replace(/=+$/, "")) && V("invalid user handle"), n;
}
const ER = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
function Bl(e) {
  return e == null || Sx(e) || V("invalid existingProviderId"), e;
}
function Rx(e) {
  return e == null || (typeof e != "string" || !ER.test(e)) && V("invalid existingAaguid"), e;
}
function Cu(e) {
  if (e == null) return e;
  const t = st(e, [], ["providerId", "createdAt"]), n = Bl(t.providerId), r = t.createdAt !== void 0 ? le(t.createdAt, 64) : void 0;
  return r !== void 0 && !Number.isFinite(Date.parse(r)) && V("invalid uiContext createdAt"), {
    ...n !== void 0 ? { providerId: n } : {},
    ...r !== void 0 ? { createdAt: r } : {}
  };
}
function Ph(e) {
  if (e === void 0) return;
  const t = st(e, [], ["firstKey", "targetKey", "otherKey", "newProviderId"]), n = t.firstKey !== void 0 ? Cu(t.firstKey) : void 0;
  n === null && V("uiContext.firstKey cannot be null");
  const r = t.targetKey !== void 0 ? Cu(t.targetKey) : void 0;
  r === null && V("uiContext.targetKey cannot be null");
  const i = Cu(t.otherKey), o = Bl(t.newProviderId);
  return {
    ...n !== void 0 ? { firstKey: n } : {},
    ...r !== void 0 ? { targetKey: r } : {},
    ...i !== void 0 ? { otherKey: i } : {},
    ...o !== void 0 ? { newProviderId: o } : {}
  };
}
function IR(e) {
  if (e !== void 0) {
    if (e === "add" || e === "replace") return e;
    V("invalid rotation mode");
  }
}
function PR(e) {
  const t = st(Pi(e), ["daemon"]), { verificationKeys: n } = st(t.daemon, ["verificationKeys"]);
  (!Array.isArray(n) || !n.length || n.length > 32) && V("invalid daemon keys");
  const r = /* @__PURE__ */ new Set();
  for (const i of n) {
    const o = st(i, ["alg", "keyId", "publicKey"]), a = le(o.keyId, 256);
    (o.alg !== "ed25519" || r.has(a)) && V("invalid daemon key"), r.add(a);
    const s = le(o.publicKey, 66), c = /^(?:0x)?[a-fA-F0-9]{64}$/.test(s) ? Qe(s.replace(/^0x/, "")) : Ge(s, 32), d = Kt.Point.fromBytes(c);
    (d.isSmallOrder() || !d.isTorsionFree()) && V("invalid daemon key point");
  }
  return t;
}
function Ch(e) {
  const t = st(e, ["kind", "kdf", "credential_id", "nonce", "wrapped", "prf_salt"]);
  (t.kind !== "passkey" || t.kdf !== "webauthn-prf-hkdf-sha256") && V("unexpected VMK copy");
  const n = Ge(t.credential_id, 1, 1023), r = Ge(t.nonce, 12);
  Ge(t.wrapped, 48);
  const i = Ge(t.prf_salt, 32);
  return {
    copy: {
      kind: "passkey",
      kdf: "webauthn-prf-hkdf-sha256",
      credential_id: t.credential_id,
      prf_salt: t.prf_salt,
      nonce: t.nonce,
      wrapped: t.wrapped
    },
    credBytes: n,
    nonceBytes: r,
    saltBytes: i
  };
}
function Th(e) {
  try {
    return Ch(e).copy;
  } catch {
    return null;
  }
}
function Bx(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) return;
  const t = e.credential_id;
  if (!(typeof t != "string" || !t.length))
    try {
      return Ge(t, 1, 1023), t;
    } catch {
      return;
    }
}
function Oh(e, t, n) {
  if (st(e, ["v", "copies"], ["rp_id", "vault_user_handle", "root_meta", ...t ? [] : ["scheme"]]), e.scheme !== void 0 && e.scheme !== ys && V("unexpected wrap scheme"), (e.copies.length < n.minCopies || e.copies.length > n.maxCopies) && V(
    `rotation requires ${n.minCopies === n.maxCopies ? n.minCopies : `${n.minCopies}-${n.maxCopies}`} VMK copies`
  ), e.rp_id !== void 0 && le(e.rp_id, 253), e.vault_user_handle !== void 0 && (n.requireEncodedHandle ?? t ? Ih(e.vault_user_handle) : le(e.vault_user_handle, 256)), e.root_meta !== void 0) {
    const r = st(e.root_meta, ["v", "nonce", "ciphertext"]);
    r.v !== 1 && V("invalid root metadata box"), Ge(r.nonce, 12), Ge(r.ciphertext, 16, Dt);
  }
}
function ss(e, t, n = {}) {
  const r = Me(Qn(e)), i = n.minCopies ?? 1, o = n.maxCopies ?? 1;
  Oh(r, t, {
    minCopies: i,
    maxCopies: o,
    ...n.requireEncodedHandle !== void 0 ? { requireEncodedHandle: n.requireEncodedHandle } : {}
  });
  let a;
  const s = [], c = [];
  for (const d of r.copies) {
    const { credBytes: l, nonceBytes: u, saltBytes: f } = Ch(d);
    a ? oe(f, a) || V("mismatched passkey PRF salt across copies") : a = f, s.some((p) => oe(p, l)) && V("duplicate credential_id in rotation root"), c.some((p) => oe(p, u)) && V("duplicate nonce in rotation root"), s.push(l), c.push(u);
  }
  return r;
}
function Kx(e, t) {
  const n = Me(Qn(e));
  Oh(n, !1, { minCopies: 2, maxCopies: 2 });
  let r = -1, i = null;
  for (let c = 0; c < n.copies.length; c++) {
    const d = Th(n.copies[c]);
    if (d && d.credential_id === t) {
      r = c, i = d;
      break;
    }
  }
  (r < 0 || !i) && V("authorizing factor does not match a valid copy in 2-key root");
  const o = n.copies[1 - r], a = Bx(o), s = a && !uo(a, t) ? a : void 0;
  return {
    meta: n,
    authorizingCopyIndex: r,
    authorizingCopy: i,
    ...s ? { discardedTargetCredentialId: s } : {}
  };
}
function Xd(e, t) {
  if (t === null)
    return le(e, 321, Ks);
  if (le(t, 64, Ox), e.includes(".")) {
    const r = le(e, 321, Ks);
    return r.endsWith(`.${t}`) || V("record field does not match dotted record name"), r;
  }
  return `${le(e, 256, AR)}.${t}`;
}
function Kl(e) {
  (!Array.isArray(e) || e.length > SR) && V("rotation records must be a bounded array");
  const t = /* @__PURE__ */ new Set(), n = [];
  for (const r of e) {
    const i = st(r, ["record_key", "name", "field", "dek_nonce", "wrapped_dek"], ["record_meta"]), o = le(i.record_key, 256);
    t.has(o) && V("duplicate record_key in rotation records"), t.add(o);
    const a = i.field === null ? null : le(i.field, 64, Ox), s = le(i.name, 321, Ks), c = Xd(s, a);
    Ge(i.dek_nonce, 12), Ge(i.wrapped_dek, 48);
    let d;
    if (i.record_meta === void 0 || i.record_meta === null)
      d = i.record_meta;
    else {
      const l = Pi(i.record_meta, Dt);
      Bn(c, l), d = l;
    }
    n.push({
      record_key: o,
      name: s,
      field: a,
      dek_nonce: i.dek_nonce,
      wrapped_dek: i.wrapped_dek,
      ...d !== void 0 ? { record_meta: d } : {}
    });
  }
  return n;
}
function $x(e) {
  return [...e].map((t) => ({
    record_key: t.record_key,
    name: t.name,
    field: t.field,
    dek_nonce: t.dek_nonce,
    wrapped_dek: t.wrapped_dek
  })).sort((t, n) => t.record_key < n.record_key ? -1 : t.record_key > n.record_key ? 1 : 0);
}
function CR(e) {
  const t = $x(e);
  return J(ue(or.encode(se(t))));
}
function An(e) {
  return $r(() => {
    const t = Me(Qn(e));
    for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
    return J(ue(or.encode(se(t))));
  });
}
function Rh(e) {
  const { daemonSignature: t, ...n } = e;
  return se(n);
}
function Ux(e) {
  return ue(or.encode(gR + Rh(e)));
}
function zf(e) {
  return ue(or.encode(mR + Rh(e)));
}
async function Jd(e, {
  rotationId: t,
  serverNonce: n,
  newWrapMeta: r,
  mode: i,
  rewrappedDigest: o
}) {
  e.length !== 32 && V("invalid VMK length");
  const a = $r(() => {
    Qn(r);
    const l = Pp(r), u = Me(l), f = i === void 0 ? 1 : 2, p = i === "add" ? 2 : 1, w = i === void 0 || i === "replace" && u.copies.length === 1;
    return ss(l, !0, { minCopies: p, maxCopies: f, requireEncodedHandle: w });
  });
  let s;
  i === "replace" ? (le(o, 64, nd), s = se({
    domain: kR,
    mode: i,
    rotationId: t,
    serverNonce: n,
    newWrapMeta: a,
    rewrappedDigest: o
  })) : (o !== void 0 && V("rewrappedDigest is only valid for replace mode"), s = se({
    domain: vR,
    rotationId: t,
    serverNonce: n,
    newWrapMeta: a
  }));
  const c = await crypto.subtle.importKey("raw", e, "HKDF", !1, ["deriveKey"]), d = await crypto.subtle.deriveKey(
    { name: "HKDF", hash: "SHA-256", salt: new Uint8Array(0), info: or.encode(xR) },
    c,
    { name: "HMAC", hash: "SHA-256", length: 256 },
    !1,
    ["sign"]
  );
  return J(new Uint8Array(await crypto.subtle.sign("HMAC", d, or.encode(s))));
}
function Bh(e, t = Date.now()) {
  if (!Number.isFinite(t) || !Number.isFinite(e) || e <= t)
    throw new h("context_expired", "passkey rotation expired", !0);
}
function Zt(e, t = Date.now(), n = Ix) {
  const r = Date.parse(e);
  return Bh(r, t), Math.min(n, r - t);
}
function Lx(e, t, n, r) {
  const i = st(Pi(e), [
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
    ...n === Yd ? ["factors"] : ["serverNonce", "newRootSha256", "factor"]
  ], [
    "daemonSignature",
    "mode",
    ...n === Ex ? ["rewrappedDigest"] : []
  ]), o = IR(i.mode);
  (i.v !== 1 || i.purpose !== n || le(i.rpId, 253) !== t.hostname || le(i.origin, 512) !== t.origin) && V("rotation purpose, version, origin or RP mismatch"), le(i.vaultHost, 256), le(i.rotationId, 128, Qi), le(i.challengeId, 128, $g), Qi.test(le(i.nonce, 128)) || Ge(i.nonce, 32);
  const a = Date.parse(le(i.expiresAt, 32));
  (!Number.isFinite(a) || new Date(a).toISOString() !== i.expiresAt) && V("invalid rotation expiry"), Bh(a, r);
  const s = o === void 0 ? 1 : 0;
  if ((typeof i.protectedCount != "number" || !Number.isSafeInteger(i.protectedCount) || i.protectedCount < s) && V("invalid rotation protectedCount"), le(i.oldRootSha256, 64, nd), i.daemonSignature !== void 0) {
    const d = st(i.daemonSignature, ["alg", "keyId", "value"]);
    d.alg !== "ed25519" && V("invalid daemon signature algorithm"), le(d.keyId, 256), le(d.value, 130);
  }
  function c(d) {
    const l = st(d, ["factorId", "credentialId"]);
    return le(l.factorId, 128, $g), Ge(l.credentialId, 1, 1023), l.credentialId;
  }
  return n === Yd ? ((!Array.isArray(i.factors) || !i.factors.length || i.factors.length > 32) && V("invalid factor set"), (new Set(i.factors.map(c)).size !== i.factors.length || new Set(i.factors.map((d) => d.factorId)).size !== i.factors.length) && V("duplicate rotation factor")) : (c(i.factor), le(i.serverNonce, 128, Qi), le(i.newRootSha256, 64, nd) === i.oldRootSha256 && V("rotation requires a different root"), o === "replace" ? (le(i.rewrappedDigest, 64, nd), i.protectedCount === 0 && i.rewrappedDigest !== Px && V("empty replace rotation must carry empty rewrappedDigest")) : i.rewrappedDigest !== void 0 && V("rewrappedDigest is only valid in replace mode")), i;
}
function TR(e) {
  const t = st(e, ["name", "ciphertext", "nonce", "wrap_meta"]), n = {
    name: le(t.name, 321, Ks),
    ciphertext: le(t.ciphertext, 15e5),
    nonce: le(t.nonce, 16),
    wrap_meta: le(t.wrap_meta, Dt)
  };
  return Ge(n.nonce, 12), Ge(n.ciphertext, 16, 1024 * 1024 + 16), n;
}
function OR(e) {
  const t = st(e, ["name", "ciphertext", "nonce", "wrap_meta"], ["record_key"]), n = {
    name: le(t.name, 321, Ks),
    ciphertext: le(t.ciphertext, 15e5),
    nonce: le(t.nonce, 16),
    wrap_meta: le(t.wrap_meta, Dt),
    ...t.record_key !== void 0 ? { record_key: le(t.record_key, 256) } : {}
  };
  return Ge(n.nonce, 12), Ge(n.ciphertext, 16, 1024 * 1024 + 16), n;
}
function Kh(e, t, n = Date.now()) {
  return $r(() => {
    const r = st(e, ["context", "wrapMeta"], ["existingProviderId", "existingAaguid", "uiContext"]), i = Lx(r.context, t, Yd, n);
    i.mode === void 0 && (Object.hasOwn(r, "existingProviderId") || Object.hasOwn(r, "existingAaguid") || Object.hasOwn(r, "uiContext")) && V("existingProviderId, existingAaguid, and uiContext are not valid on legacy rotation");
    const o = Bl(r.existingProviderId), a = Rx(r.existingAaguid), s = Ph(r.uiContext), c = le(r.wrapMeta, Dt), d = Me(Qn(c));
    let l;
    if (i.mode === "replace" && d.copies.length === 2) {
      i.factors.length !== 1 && V("2-key replace requires exactly one authorizing surviving factor");
      const u = i.factors[0].credentialId;
      l = Kx(c, u).meta;
    } else {
      const u = i.mode === "replace" ? 2 : 1;
      l = ss(c, !1, { minCopies: 1, maxCopies: u }), i.factors.some((f) => f.credentialId === l.copies[0].credential_id) || V("old rotation root mismatch");
    }
    return (l.rp_id !== void 0 && l.rp_id !== t.hostname || An(c) !== i.oldRootSha256) && V("old rotation root mismatch"), {
      context: i,
      wrapMeta: c,
      ...o !== void 0 ? { existingProviderId: o } : {},
      ...a !== void 0 ? { existingAaguid: a } : {},
      ...s !== void 0 ? { uiContext: s } : {}
    };
  });
}
function zx(e) {
  return $r(() => {
    const t = st(
      e,
      ["rotationId", "serverNonce", "vaultUserHandle", "authzRegistrationOptions"],
      ["records", "existingProviderId", "existingAaguid", "uiContext"]
    ), n = le(t.rotationId, 128, Qi), r = le(t.serverNonce, 128, Qi), i = le(t.vaultUserHandle, 88);
    Ih(i);
    const o = eo(Pi(t.authzRegistrationOptions, Dt)), a = Bl(t.existingProviderId), s = Rx(t.existingAaguid), c = Ph(t.uiContext), d = t.records !== void 0 ? Kl(Pi(t.records, Tx)) : void 0;
    return {
      rotationId: n,
      serverNonce: r,
      vaultUserHandle: i,
      authzRegistrationOptions: o,
      ...d !== void 0 ? { records: d } : {},
      ...a !== void 0 ? { existingProviderId: a } : {},
      ...s !== void 0 ? { existingAaguid: s } : {},
      ...c !== void 0 ? { uiContext: c } : {}
    };
  });
}
function $h(e, t, n = Date.now()) {
  return $r(() => {
    const r = st(e, ["context", "stagedNewWrapMeta", "sampleRecord"], ["uiContext"]), i = Lx(r.context, t, Ex, n);
    i.mode === void 0 && Object.hasOwn(r, "uiContext") && V("uiContext is not valid on legacy rotation");
    const o = Ph(r.uiContext), a = i.mode, s = le(r.stagedNewWrapMeta, Dt), c = a === "add" ? 2 : 1, d = a === void 0 ? 1 : 2, l = Me(Qn(s)), u = a === void 0 || a === "replace" && l.copies.length === 1, f = ss(s, !0, { minCopies: c, maxCopies: d, requireEncodedHandle: u });
    if ((f.rp_id !== t.hostname || An(s) !== i.newRootSha256) && V("staged rotation root mismatch"), a === "add" ? f.copies[1].credential_id !== i.factor.credentialId && V("staged add root second copy does not match verification factor") : a === "replace" ? f.copies.some((b) => b.credential_id === i.factor.credentialId) || V("staged replace root does not contain verification factor") : f.copies[0].credential_id !== i.factor.credentialId && V("staged rotation root mismatch"), i.protectedCount === 0)
      return r.sampleRecord !== null && V("sampleRecord must be null when protectedCount is 0"), { context: i, stagedNewWrapMeta: s, sampleRecord: null, ...o !== void 0 ? { uiContext: o } : {} };
    r.sampleRecord === null && V("sampleRecord is required when protectedCount > 0");
    const p = TR(r.sampleRecord), w = Qn(p.wrap_meta), y = Ut(p);
    Ge(y.sealed.dek_nonce, 12), Ge(y.sealed.wrapped_dek, 48);
    const g = An(y.vmkWrapMeta);
    if (a === "replace") {
      let b;
      g === i.newRootSha256 ? b = ss(y.vmkWrapMeta, !1, {
        minCopies: 1,
        maxCopies: 2,
        requireEncodedHandle: f.copies.length === 1
      }) : g === i.oldRootSha256 ? (b = Me(Qn(y.vmkWrapMeta)), Oh(b, !1, { minCopies: 1, maxCopies: 2 }), b.copies.some((v) => {
        const k = Th(v);
        return k !== null && k.credential_id === i.factor.credentialId;
      }) && V("invalid replace rotation sample or root transition")) : V("invalid replace rotation sample or root transition"), (b.rp_id && b.rp_id !== t.hostname || b.root_meta && !f.root_meta || se(w.record_meta) !== se(y.recordMetadata)) && V("invalid replace rotation sample or root transition");
    } else {
      const b = ss(y.vmkWrapMeta, !1, { minCopies: 1, maxCopies: a === void 0 ? 1 : 2 });
      a === "add" ? (g !== i.oldRootSha256 || b.copies.length !== 1 || b.rp_id && b.rp_id !== t.hostname || b.root_meta && !f.root_meta || b.copies[0].credential_id !== f.copies[0].credential_id || b.copies[0].credential_id === i.factor.credentialId || se(w.record_meta) !== se(y.recordMetadata)) && V("invalid add rotation sample or root transition") : (g !== i.oldRootSha256 || b.rp_id && b.rp_id !== t.hostname || b.root_meta && !f.root_meta || b.copies[0].credential_id === i.factor.credentialId || se(w.record_meta) !== se(y.recordMetadata)) && V("invalid rotation sample or root transition");
    }
    return { context: i, stagedNewWrapMeta: s, sampleRecord: p, ...o !== void 0 ? { uiContext: o } : {} };
  });
}
function Hx(e) {
  return $r(() => {
    const t = st(e, ["rotationId", "records"], ["sampleRecord", "vaultUserHandle"]), n = le(t.rotationId, 128, Qi), r = Kl(Pi(t.records, Tx)), i = t.sampleRecord === void 0 || t.sampleRecord === null ? t.sampleRecord : OR(t.sampleRecord), o = t.vaultUserHandle !== void 0 ? le(t.vaultUserHandle, 256) : void 0;
    return {
      rotationId: n,
      records: r,
      ...i !== void 0 ? { sampleRecord: i } : {},
      ...o !== void 0 ? { vaultUserHandle: o } : {}
    };
  });
}
function Nx(e) {
  return globalThis.location ?? { hostname: e.rpId, origin: e.origin };
}
function Mx(e, t, n) {
  try {
    const r = Pi(e, Dt * 4);
    st(r, ["type", "id", "rawId", "response"]);
    const i = st(r.response, ["clientDataJSON", "authenticatorData", "signature", "userHandle"]), o = Qn(new TextDecoder("utf-8", { fatal: !0 }).decode(Ge(i.clientDataJSON, 1, Dt))), a = t.purpose === Yd ? Ux(t) : zf(t), s = Ge(i.authenticatorData, 37, Dt);
    return (r.type !== "public-key" || r.rawId !== n || r.id !== Ug(Ge(n, 1, 1023)) || o.type !== "webauthn.get" || o.origin !== t.origin || o.challenge !== Ug(a) || (s[32] & 5) !== 5 || !oe(s.subarray(0, 32), ue(or.encode(t.rpId)))) && V("rotation assertion binding mismatch"), Ge(i.signature, 1, Dt), i.userHandle !== null && Ge(i.userHandle, 1, 64), r;
  } catch {
    throw new h("authorization_result_invalid", "invalid passkey rotation assertion");
  }
}
async function Dx(e, t, n) {
  const r = e.daemonSignature;
  try {
    const i = await ir(t, n);
    if (!i && !r) return null;
    if (i && r && Cv({
      rootMetadata: PR(i),
      keyId: r.keyId,
      signature: r.value,
      message: bR + Rh(e)
    })) return i;
  } catch {
  }
  throw new h("context_signature_invalid", "rotation daemon signature is invalid");
}
let be = null, wa = 0;
function RR() {
  return wa;
}
function Ys(e) {
  const t = e.pendingCandidate;
  t && (e.pendingCandidate = null, t.prfOutput.fill(0), t.prfSalt.fill(0));
}
function cs(e, t) {
  e.madePasskey = !0;
  try {
    const n = G(t);
    if (n.length === 0 || e.rejectedCredentialIds.some((r) => oe(r, n))) return;
    e.rejectedCredentialIds.push(n);
  } catch {
  }
}
function un(e, t, n = "authorization_cancelled") {
  const r = e.madePasskey || e.rejectedCredentialIds.length > 0 || e.pendingCandidate !== null;
  be === e && (be = null), clearTimeout(e.timer), e.activeCreateAttemptId = null, Ys(e), e.oldVmk?.fill(0), e.oldVmk = null, e.authorizingPrfOutput?.fill(0), e.authorizingPrfOutput = null, e.oldPrfSalt?.fill(0), e.oldPrfSalt = null;
  for (const i of e.rejectedCredentialIds) i.fill(0);
  e.rejectedCredentialIds = [], e.controller.abort(
    n === "passkey_rotate_expired" ? new h("passkey_rotate_expired", t, !0, void 0, { madePasskey: r }) : new h(n, t, !0)
  );
}
function Uh(e = "passkey rotation cancelled") {
  ++wa, be && un(be, e);
}
bl(() => Uh("vault lifecycle reset"));
function Xo() {
  return be !== null;
}
function pt(e, t = Date.now()) {
  if (be !== e || e.controller.signal.aborted)
    throw new h("authorization_cancelled", "passkey rotation cancelled", !0);
  if (!Number.isFinite(t) || t >= e.expiresAtMs)
    throw un(e, "passkey rotation expired", "passkey_rotate_expired"), new h("context_expired", "passkey rotation expired", !0);
}
function Lh(e, t, n = Date.now()) {
  if (pt(e, n), e.phase !== "creating" || e.activeCreateAttemptId !== t)
    throw new h("authorization_cancelled", "passkey creation attempt was superseded", !0);
}
function mo(e, t) {
  const n = be;
  if (!n || n.rotationId !== e || n.phase !== "authorized")
    throw new h("rotation_session_invalid", "no matching authorized rotation", !0);
  return pt(n, t), n;
}
function zh(e) {
  return mo(e).controller.signal;
}
function Tu(e, t = Date.now()) {
  if (be && be.rotationId === e && be.phase === "creating")
    throw new mi();
  const n = mo(e, t), r = (n.mode === "add" || n.mode === "replace" && n.oldCopyCount === 2) && n.oldPrfSalt ? ee(n.oldPrfSalt) : void 0;
  return {
    ...n.mode !== void 0 ? { mode: n.mode } : {},
    oldCopyCount: n.oldCopyCount,
    existingProviderId: n.existingProviderId,
    vaultHost: n.vaultHost,
    expiresAtMs: n.expiresAtMs,
    ...r !== void 0 ? { prfSalt: r } : {},
    retriesRemaining: Math.max(0, Jn - n.createAttemptCount),
    rejectedCredentialIds: n.rejectedCredentialIds.map((i) => new Uint8Array(i))
  };
}
function Lc(e) {
  return !be || be.rotationId !== e ? !1 : be.madePasskey || be.rejectedCredentialIds.length > 0 || be.pendingCandidate !== null;
}
function BR(e) {
  !be || be.rotationId !== e || (be.madePasskey = !0);
}
function to(e, t) {
  const n = $r(() => Ih(t)), r = e.oldVaultUserHandle;
  let i;
  if (r)
    try {
      i = G(r);
    } catch {
    }
  if (r && (r === t || oe(or.encode(r), n)) || i && oe(i, n) || e.oldUserId && oe(G(e.oldUserId), n))
    throw new h("rotation_user_handle_reused", "replacement requires a distinct user handle");
}
function KR(e) {
  const t = le(e, 1368, /^[A-Za-z0-9+/_-]+={0,2}$/);
  /[+/]/.test(t) && /[-_]/.test(t) && V("mixed excludeCredentials id alphabets");
  const n = G(t), r = t.replace(/-/g, "+").replace(/_/g, "/"), i = ee(n);
  return (!n.length || n.length > 1023 || r !== i && r !== i.replace(/=+$/, "")) && V("invalid excludeCredentials id encoding"), n;
}
function rd(e, t) {
  if (be && be.rotationId === e.rotationId && be.phase === "creating")
    throw new mi();
  const n = mo(e.rotationId, t);
  n.mode === void 0 && (e.records !== void 0 || e.existingProviderId !== void 0 || e.existingAaguid !== void 0) && V("legacy rotation does not accept records, existingProviderId, or existingAaguid"), n.mode !== "replace" && e.records !== void 0 && V("records are only accepted in replace mode"), n.existingProviderId !== null && e.existingProviderId !== void 0 && e.existingProviderId !== n.existingProviderId && V("existingProviderId mismatch between authorize and create"), n.existingAaguid !== null && e.existingAaguid !== void 0 && e.existingAaguid !== n.existingAaguid && V("existingAaguid mismatch between authorize and create"), (n.mode === "add" || n.mode === "replace" && n.oldCopyCount === 2) && n.oldVaultUserHandle || to(n, e.vaultUserHandle);
  const i = e.authzRegistrationOptions, o = Object.hasOwn(i, "webauthn") ? eo(i.webauthn) : i;
  if (to(n, le(eo(o.user).id, 88)), n.mode === "add" || n.mode === "replace" && n.oldCopyCount === 2) {
    const a = o.excludeCredentials;
    (!Array.isArray(a) || a.length !== 1) && V("excludeCredentials must contain strictly the single surviving/existing credential");
    const s = eo(a[0]);
    s.type !== "public-key" && V("excludeCredentials entry must have type public-key");
    const c = $r(() => KR(s.id)), d = G(n.oldCredentialId);
    oe(c, d) || V("excludeCredentials id must match the surviving/existing credential");
  } else if (n.mode === "replace" && n.oldCopyCount === 1) {
    const a = o.excludeCredentials;
    a !== void 0 && (!Array.isArray(a) || a.length !== 0) && V("1-key replace must not exclude existing credentials");
  }
}
function Lg(e, t = Date.now()) {
  if (be && be.rotationId === e.rotationId && be.phase === "creating")
    throw new mi();
  const n = mo(e.rotationId, t);
  if (n.pendingCandidate && (cs(n, n.pendingCandidate.credentialId), Ys(n)), rd(e, t), n.createAttemptCount >= Jn)
    throw un(n, "passkey rotation max retries reached", "passkey_rotate_expired"), new h("passkey_rotate_retries_exhausted", "maximum passkey creation attempts reached");
  return n.phase = "creating", n.createAttemptCount += 1, n.lastAttemptId += 1, n.activeCreateAttemptId = n.lastAttemptId, {
    attemptId: n.lastAttemptId,
    retriesRemaining: Jn - n.createAttemptCount,
    rejectedCredentialIds: n.rejectedCredentialIds.map((r) => new Uint8Array(r))
  };
}
function $R(e) {
  const t = e.now ?? Date.now(), n = be;
  if (!n || n.rotationId !== e.rotationId || n.phase !== "creating" || n.activeCreateAttemptId !== e.attemptId)
    throw new h("rotation_session_invalid", "no matching in-progress rotation create attempt", !0);
  pt(n, t), e.code !== "passkey_same_store_blocked" && e.rejectedCredentialId && cs(n, e.rejectedCredentialId);
  const r = n.madePasskey || n.rejectedCredentialIds.length > 0 || n.pendingCandidate !== null, i = Math.max(0, Jn - n.createAttemptCount);
  return Yo(e.code) && i > 0 ? (n.phase = "authorized", n.activeCreateAttemptId = null, {
    keptAlive: !0,
    attemptId: e.attemptId,
    retriesRemaining: i,
    rejectedCredentialIds: n.rejectedCredentialIds.map((o) => new Uint8Array(o)),
    restartRequired: !1,
    madePasskey: r
  }) : (un(
    n,
    Yo(e.code) ? "passkey creation retry limit reached" : "passkey rotation create failed",
    Yo(e.code) ? "passkey_rotate_expired" : "authorization_cancelled"
  ), {
    keptAlive: !1,
    attemptId: e.attemptId,
    retriesRemaining: 0,
    rejectedCredentialIds: [],
    restartRequired: !1,
    madePasskey: r
  });
}
function Fx(e, t = Date.now()) {
  const n = be;
  !n || n.rotationId !== e || (Ys(n), n.lastAttemptId += 1, n.activeCreateAttemptId = null, n.phase === "creating" && (pt(n, t), n.phase = "authorized"));
}
async function UR(e) {
  if (e.expectedGeneration !== void 0 && e.expectedGeneration !== wa)
    throw new h("authorization_cancelled", "passkey rotation cancelled", !0);
  const t = e.now ?? Date.now(), { context: n, wrapMeta: r, existingProviderId: i, existingAaguid: o } = Kh(
    {
      context: e.context,
      wrapMeta: e.wrapMeta,
      ...e.existingProviderId !== void 0 ? { existingProviderId: e.existingProviderId } : {},
      ...e.existingAaguid !== void 0 ? { existingAaguid: e.existingAaguid } : {}
    },
    Nx(e.context),
    t
  ), a = Me(Qn(r)), s = a.copies.length;
  let c, d = 0, l, u;
  if (n.mode === "replace" && s === 2) {
    const v = n.factors[0].credentialId, k = Kx(r, v);
    c = k.meta, d = k.authorizingCopyIndex, l = k.authorizingCopy, u = k.discardedTargetCredentialId;
  } else
    c = a, l = Ch(c.copies[0]).copy;
  const f = l.credential_id, p = Mx(e.assertion, n, f), w = n.mode === "add" || n.mode === "replace" && s === 2, y = {
    rotationId: n.rotationId,
    ...n.mode !== void 0 ? { mode: n.mode } : {},
    rpId: n.rpId,
    ...c.rp_id !== void 0 ? { oldRpId: c.rp_id } : {},
    vaultHost: n.vaultHost,
    oldWrapMeta: r,
    oldCopyCount: s,
    authorizingCopy: { ...l },
    ...u ? { discardedTargetCredentialId: u } : {},
    oldCredentialId: f,
    authorizingCopyIndex: d,
    authorizingCopyNonce: l.nonce,
    oldPrfSalt: w ? G(l.prf_salt) : null,
    authorizingPrfOutput: w ? new Uint8Array(e.prfOutput) : null,
    existingProviderId: i ?? null,
    existingAaguid: o ?? null,
    oldVaultUserHandle: c.vault_user_handle,
    ...c.root_meta ? { oldRootMetaNonce: c.root_meta.nonce } : {},
    oldUserId: p.response.userHandle,
    oldVmk: null,
    existingRootMeta: null,
    protectedCount: n.protectedCount,
    phase: "authorizing",
    createAttemptCount: 0,
    lastAttemptId: 0,
    activeCreateAttemptId: null,
    rejectedCredentialIds: [],
    pendingCandidate: null,
    madePasskey: !1,
    controller: new AbortController(),
    expiresAtMs: Math.min(t + Ix, Date.parse(n.expiresAt))
  }, g = new Uint8Array(e.prfOutput), b = be;
  ++wa, be = y, b && un(b, "rotation superseded");
  try {
    pt(y, e.now), y.timer = setTimeout(
      () => un(y, "passkey rotation expired", "passkey_rotate_expired"),
      y.expiresAtMs - (e.now ?? Date.now())
    );
    let v;
    if (s === 2) {
      const k = await ks(r, {
        kind: "passkey",
        prfOutput: g,
        prfSalt: e.prfSalt,
        ...xi(p)
      }), m = Th(a.copies[k.copyIndex]);
      if ((!m || m.credential_id !== f) && (k.vmk.fill(0), V("authenticated passkey copy does not match authorizing factor")), y.authorizingCopyIndex = k.copyIndex, y.authorizingCopy = { ...m }, y.authorizingCopyNonce = m.nonce, w && (y.oldPrfSalt?.fill(0), y.oldPrfSalt = G(m.prf_salt)), n.mode === "replace") {
        const x = Bx(a.copies[1 - k.copyIndex]);
        y.discardedTargetCredentialId = x && !uo(x, f) ? x : void 0;
      }
      v = k.vmk;
    } else
      v = await Vn(r, {
        kind: "passkey",
        prfOutput: g,
        prfSalt: e.prfSalt,
        ...xi(p)
      });
    return y.oldVmk = v, pt(y, e.now), y.existingRootMeta = await Dx(n, r, v), pt(y, e.now), y.phase = "authorized", { rotationId: n.rotationId, challengeId: n.challengeId, assertion: p };
  } catch (v) {
    throw un(y, "rotation authorization failed"), v;
  } finally {
    g.fill(0);
  }
}
async function jx(e, t, n, r, i, o) {
  if (r.protectedCount === 0)
    return e.length !== 0 && V("records must be empty when protectedCount is 0"), { rewrappedRecords: [], rewrappedDigest: Px };
  e.length < r.protectedCount && V("rotation records count is smaller than protectedCount");
  const a = [];
  for (const d of e) {
    const l = Xd(d.name, d.field), u = Bn(l, d.record_meta ?? void 0), f = await VE(
      { dek_nonce: d.dek_nonce, wrapped_dek: d.wrapped_dek },
      t,
      n,
      u
    );
    o ? o() : pt(r, i), a.push({
      record_key: d.record_key,
      name: d.name,
      field: d.field,
      dek_nonce: f.dek_nonce,
      wrapped_dek: f.wrapped_dek
    });
  }
  const s = $x(a), c = CR(s);
  return { rewrappedRecords: s, rewrappedDigest: c };
}
function LR(e, t) {
  const n = "credential" in e && e.credential ? e.credential : e;
  if (typeof n.rawId != "string" || !uo(n.rawId, t))
    throw new h("authorization_result_invalid", "registration rawId does not match created credentialId");
  return wR(e);
}
async function Vx(e) {
  const { session: t, attemptId: n, rotationId: r, serverNonce: i, vaultUserHandle: o, rpId: a, credentialId: s, prfOutput: c, prfSalt: d, provider: l, now: u } = e, f = () => Lh(t, n, u), p = t.oldVmk;
  let w, y, g;
  try {
    if (t.mode === "add") {
      if (e.records !== void 0 && V("add mode does not accept records"), (!t.oldPrfSalt || !t.authorizingPrfOutput || t.oldCopyCount !== 1) && V("add session state is incomplete"), (d.length !== 32 || !oe(d, t.oldPrfSalt)) && V("add passkey must use the existing shared prf_salt"), oe(c, t.authorizingPrfOutput))
        throw new h("passkey_same_store", "second passkey returned identical PRF output");
      const T = { ...t.authorizingCopy }, F = G(T.nonce), q = await Xa(
        p,
        { kind: "passkey", prfOutput: c, prfSalt: t.oldPrfSalt, credentialId: s },
        { forbiddenNonces: [F] }
      );
      f();
      const I = JSON.stringify({ v: 1, copies: [T, q] }), E = t.oldVaultUserHandle ?? o;
      t.oldVaultUserHandle || to(t, E);
      let _ = xs(I, { rpId: a, vaultUserHandle: E });
      if (t.existingRootMeta) {
        const O = await oa(p, t.existingRootMeta, _, {
          forbiddenNonces: t.oldRootMetaNonce ? [G(t.oldRootMetaNonce)] : void 0
        });
        f(), _ = aa(_, O);
        const L = await ir(_, p);
        f(), se(L) !== se(t.existingRootMeta) && V("add metadata did not authenticate");
      }
      w = await Vn(_, {
        kind: "passkey",
        prfOutput: t.authorizingPrfOutput,
        prfSalt: t.oldPrfSalt,
        credentialId: T.credential_id
      }), f(), oe(w, p) || V("existing copy VMK self-test failed"), w.fill(0), w = void 0, y = await Vn(_, {
        kind: "passkey",
        prfOutput: c,
        prfSalt: t.oldPrfSalt,
        credentialId: s
      }), f(), oe(y, p) || V("new copy VMK self-test failed"), y.fill(0), y = void 0, An(_) === An(t.oldWrapMeta) && V("add rotation did not produce a new root");
      const S = await Jd(p, { rotationId: r, serverNonce: i, newWrapMeta: _, mode: "add" });
      return f(), {
        rotationId: r,
        newWrapMeta: _,
        tag1: S,
        provider: l
      };
    }
    const b = e.records !== void 0 ? Kl(e.records) : [];
    g = vs(), oe(g, p) && (g.fill(0), g = vs()), oe(g, p) && V("fresh VMK collided with old VMK");
    const v = t.oldCopyCount === 2;
    let k, m;
    if (v) {
      if ((!t.oldPrfSalt || !t.authorizingPrfOutput) && V("2-key replace session state is incomplete"), (d.length !== 32 || !oe(d, t.oldPrfSalt)) && V("2-key replace must keep the existing shared prf_salt"), oe(c, t.authorizingPrfOutput))
        throw new h("passkey_same_store", "replacement passkey returned identical PRF output to surviving passkey");
      const T = G(t.authorizingCopyNonce), F = await Xa(
        g,
        {
          kind: "passkey",
          prfOutput: t.authorizingPrfOutput,
          prfSalt: t.oldPrfSalt,
          credentialId: t.oldCredentialId
        },
        { forbiddenNonces: [T] }
      );
      f();
      const q = G(F.nonce);
      oe(q, T) && V("surviving copy nonce did not change during VMK renewal");
      const I = await Xa(
        g,
        { kind: "passkey", prfOutput: c, prfSalt: t.oldPrfSalt, credentialId: s },
        { forbiddenNonces: [T, q] }
      );
      f(), k = JSON.stringify({ v: 1, copies: [F, I] }), m = t.oldVaultUserHandle ?? o, t.oldVaultUserHandle || to(t, m);
    } else {
      to(t, o);
      const T = G(t.authorizingCopy.prf_salt);
      (d.length !== 32 || oe(d, T)) && V("1-key replace requires a fresh 32-byte prf_salt"), k = await Ep(g, [{ kind: "passkey", prfOutput: c, prfSalt: d, credentialId: s }]), f(), m = o;
    }
    let x = xs(k, { rpId: a, vaultUserHandle: m });
    if (t.existingRootMeta) {
      const T = await oa(g, t.existingRootMeta, x, {
        forbiddenNonces: t.oldRootMetaNonce ? [G(t.oldRootMetaNonce)] : void 0
      });
      f(), x = aa(x, T);
      const F = await ir(x, g);
      f(), se(F) !== se(t.existingRootMeta) && V("replacement metadata did not authenticate");
    }
    v && (w = await Vn(x, {
      kind: "passkey",
      prfOutput: t.authorizingPrfOutput,
      prfSalt: t.oldPrfSalt,
      credentialId: t.oldCredentialId
    }), f(), oe(w, g) || V("surviving copy VMK_new self-test failed"), w.fill(0), w = void 0), y = await Vn(x, {
      kind: "passkey",
      prfOutput: c,
      prfSalt: v ? t.oldPrfSalt : d,
      credentialId: s
    }), f(), oe(y, g) || V("new copy VMK_new self-test failed"), y.fill(0), y = void 0, An(x) === An(t.oldWrapMeta) && V("replace rotation did not produce a new root");
    const { rewrappedRecords: P, rewrappedDigest: R } = await jx(
      b,
      p,
      g,
      t,
      u,
      f
    ), $ = await Jd(g, {
      rotationId: r,
      serverNonce: i,
      newWrapMeta: x,
      mode: "replace",
      rewrappedDigest: R
    });
    return f(), {
      rotationId: r,
      newWrapMeta: x,
      rewrappedRecords: P,
      rewrappedDigest: R,
      tag1: $,
      provider: l
    };
  } finally {
    g?.fill(0), w?.fill(0), y?.fill(0);
  }
}
async function zg(e) {
  const { rotationId: t, serverNonce: n, vaultUserHandle: r, rpId: i, prfOutput: o, prfSalt: a, now: s } = e, c = e.claimedAttemptId === void 0 && be?.phase === "authorized" ? be : null;
  let d = null, l = 0, u = !1, f = !1, p;
  try {
    if (e.claimedAttemptId !== void 0) {
      const P = be;
      if (!P || P.rotationId !== t || P.phase !== "creating" || P.activeCreateAttemptId !== e.claimedAttemptId)
        throw new h("rotation_session_invalid", "no matching in-progress rotation create attempt", !0);
      pt(P, s), d = P, l = e.claimedAttemptId;
    } else {
      if (be && be.rotationId === t && be.phase === "creating")
        throw new mi();
      const P = mo(t, s);
      if (P.pendingCandidate && (cs(P, P.pendingCandidate.credentialId), Ys(P)), P.createAttemptCount >= Jn)
        throw un(P, "passkey rotation max retries reached", "passkey_rotate_expired"), new h("passkey_rotate_retries_exhausted", "maximum passkey creation attempts reached");
      P.phase = "creating", P.createAttemptCount += 1, P.lastAttemptId += 1, P.activeCreateAttemptId = P.lastAttemptId, d = P, l = P.lastAttemptId;
    }
    const w = () => Lh(d, l, s), y = d.oldVmk;
    le(n, 128, Qi);
    const g = e.createdCredential.credentialId;
    $r(() => Ge(g, 1, 1023)), i !== d.rpId && V("replacement RP mismatch"), (uo(d.oldCredentialId, g) || d.discardedTargetCredentialId !== void 0 && uo(d.discardedTargetCredentialId, g)) && V("replacement credential matches an existing credential"), d.existingProviderId !== null && e.existingProviderId !== void 0 && e.existingProviderId !== d.existingProviderId && V("existingProviderId mismatch between authorize and create");
    const b = e.existingProviderId ?? d.existingProviderId;
    d.existingAaguid !== null && e.existingAaguid !== void 0 && e.existingAaguid !== d.existingAaguid && V("existingAaguid mismatch between authorize and create");
    const v = e.existingAaguid ?? d.existingAaguid;
    if (d.mode === void 0) {
      (e.records !== void 0 || e.existingProviderId !== void 0 || e.existingAaguid !== void 0) && V("legacy rotation does not accept records, existingProviderId, or existingAaguid"), to(d, r);
      const P = d.existingRootMeta, R = { kind: "passkey", prfOutput: o, prfSalt: a, credentialId: g }, $ = await Ep(y, [R]);
      w();
      let T = xs($, { rpId: i, vaultUserHandle: r });
      if (P) {
        const q = await oa(y, P, T, {
          forbiddenNonces: d.oldRootMetaNonce ? [G(d.oldRootMetaNonce)] : void 0
        });
        w(), T = aa(T, q);
        const I = await ir(T, y);
        w(), se(I) !== se(P) && V("replacement metadata did not authenticate");
      }
      p = await Vn(T, R), w(), oe(p, y) || V("replacement VMK did not authenticate"), p.fill(0), p = void 0;
      const F = await Jd(y, { rotationId: t, serverNonce: n, newWrapMeta: T });
      return w(), { rotationId: t, newWrapMeta: T, tag1: F };
    }
    if (!e.createdRegistration)
      throw new h("authorization_result_invalid", "createdRegistration is required for explicit passkey rotation");
    const k = d.mode === "add" || d.mode === "replace" && d.oldCopyCount === 2;
    d.mode === "add" ? (e.records !== void 0 && V("add mode does not accept records"), (!d.oldPrfSalt || !d.authorizingPrfOutput || d.oldCopyCount !== 1) && V("add session state is incomplete"), (a.length !== 32 || !oe(a, d.oldPrfSalt)) && V("add passkey must use the existing shared prf_salt")) : k && ((!d.oldPrfSalt || !d.authorizingPrfOutput) && V("2-key replace session state is incomplete"), (a.length !== 32 || !oe(a, d.oldPrfSalt)) && V("2-key replace must keep the existing shared prf_salt"));
    const m = LR(e.createdRegistration, g);
    let x = m;
    if (k) {
      if (oe(o, d.authorizingPrfOutput))
        throw cs(d, g), d.createAttemptCount < Jn && (d.phase = "authorized", d.activeCreateAttemptId = null, u = !0), new h("passkey_same_store", "second passkey returned identical PRF output");
      try {
        x = Ax(b, m, {
          existingAaguid: v,
          allowLegacyAppleConfirm: !1,
          allowUnverifiedStoreConfirm: !1
        });
      } catch (P) {
        if (P instanceof h && (P.code === "passkey_legacy_apple_unconfirmed" || P.code === "passkey_unknown_store_unconfirmed")) {
          w();
          const R = P.code === "passkey_legacy_apple_unconfirmed" ? "legacy_apple" : "unknown_store";
          throw d.madePasskey = !0, d.pendingCandidate = {
            confirmKind: R,
            attemptId: l,
            rotationId: t,
            serverNonce: n,
            vaultUserHandle: r,
            rpId: i,
            credentialId: g,
            registration: e.createdRegistration,
            prfOutput: o,
            prfSalt: new Uint8Array(a),
            ...e.records !== void 0 ? { records: Kl(e.records) } : {},
            existingProviderId: b,
            existingAaguid: v,
            provider: m
          }, d.phase = "authorized", d.activeCreateAttemptId = null, u = !0, f = !0, R === "legacy_apple" ? new Uf(l) : new Cx(l);
        }
        throw P instanceof h && (P.code === "passkey_same_store_apple" || P.code === "passkey_same_store") && (cs(d, g), d.createAttemptCount < Jn && (d.phase = "authorized", d.activeCreateAttemptId = null, u = !0)), P;
      }
    }
    return await Vx({
      session: d,
      attemptId: l,
      rotationId: t,
      serverNonce: n,
      vaultUserHandle: r,
      rpId: i,
      credentialId: g,
      prfOutput: o,
      prfSalt: a,
      ...e.records !== void 0 ? { records: e.records } : {},
      provider: x,
      now: s
    });
  } finally {
    d !== null && d.activeCreateAttemptId === l && !u ? un(d, "rotation creation finished") : d === null && c && !u && un(c, "rotation creation finished"), p?.fill(0), f || o.fill(0);
  }
}
async function zR(e) {
  const t = e.now ?? Date.now();
  if (be && be.rotationId === e.rotationId && be.phase === "creating")
    throw new mi();
  const n = mo(e.rotationId, t), r = n.pendingCandidate;
  if (!r || r.attemptId !== e.attemptId)
    return null;
  n.pendingCandidate = null, n.phase = "creating", n.lastAttemptId += 1;
  const i = n.lastAttemptId;
  n.activeCreateAttemptId = i;
  try {
    if (Lh(n, i, t), (uo(n.oldCredentialId, r.credentialId) || n.discardedTargetCredentialId !== void 0 && uo(n.discardedTargetCredentialId, r.credentialId)) && V("replacement credential matches an existing credential"), n.authorizingPrfOutput && oe(r.prfOutput, n.authorizingPrfOutput))
      throw new h("passkey_same_store", "second passkey returned identical PRF output");
    return Ax(r.existingProviderId, r.provider, {
      existingAaguid: r.existingAaguid,
      allowLegacyAppleConfirm: r.confirmKind === "legacy_apple",
      allowUnverifiedStoreConfirm: r.confirmKind === "unknown_store"
    }), {
      ...await Vx({
        session: n,
        attemptId: i,
        rotationId: r.rotationId,
        serverNonce: r.serverNonce,
        vaultUserHandle: r.vaultUserHandle,
        rpId: r.rpId,
        credentialId: r.credentialId,
        prfOutput: r.prfOutput,
        prfSalt: r.prfSalt,
        ...r.records !== void 0 ? { records: r.records } : {},
        provider: r.provider,
        now: t
      }),
      registration: r.registration,
      ...r.confirmKind === "legacy_apple" ? { confirmLegacyNotApple: !0 } : { confirmUnverifiedStore: !0 }
    };
  } finally {
    r.prfOutput.fill(0), r.prfSalt.fill(0), n.activeCreateAttemptId === i && un(n, "legacy apple confirmation finished");
  }
}
async function HR(e) {
  const t = be?.phase === "authorized" ? be : null;
  let n, r, i;
  try {
    const o = Hx({
      rotationId: e.rotationId,
      records: e.records,
      ...e.sampleRecord !== void 0 ? { sampleRecord: e.sampleRecord } : {},
      ...e.vaultUserHandle !== void 0 ? { vaultUserHandle: e.vaultUserHandle } : {}
    }), a = mo(o.rotationId, e.now);
    if (Ys(a), a.mode !== "replace" || a.oldCopyCount !== 2 || !a.authorizingPrfOutput || !a.oldPrfSalt)
      throw new h("rotation_session_invalid", "revoke requires an authorized 2-key replace session");
    a.phase = "revoking";
    const s = a.oldVmk;
    a.protectedCount === 0 ? o.sampleRecord !== void 0 && o.sampleRecord !== null && V("sampleRecord must be null when protectedCount is 0") : o.sampleRecord || V("sampleRecord is required for revoke self-test when protectedCount > 0"), n = vs(), oe(n, s) && (n.fill(0), n = vs()), oe(n, s) && V("fresh VMK collided with old VMK");
    const c = G(a.authorizingCopyNonce), d = await Xa(
      n,
      {
        kind: "passkey",
        prfOutput: a.authorizingPrfOutput,
        prfSalt: a.oldPrfSalt,
        credentialId: a.oldCredentialId
      },
      { forbiddenNonces: [c] }
    );
    pt(a, e.now), oe(G(d.nonce), c) && V("surviving copy nonce did not change during revoke VMK renewal");
    const l = JSON.stringify({ v: 1, copies: [d] }), u = a.oldVaultUserHandle ?? o.vaultUserHandle;
    let f = u ? xs(l, { rpId: a.rpId, vaultUserHandle: u }) : JSON.stringify({ ...Me(l), rp_id: a.rpId });
    const p = a.oldRootMetaNonce ? G(a.oldRootMetaNonce) : void 0;
    let w, y;
    if (a.existingRootMeta) {
      w = await oa(n, a.existingRootMeta, f, {
        forbiddenNonces: p ? [p] : void 0
      }), pt(a, e.now), f = aa(f, w);
      const k = await ir(f, n);
      pt(a, e.now), se(k) !== se(a.existingRootMeta) && V("revoke metadata did not authenticate");
      const m = {
        v: 1,
        copies: [{ ...a.authorizingCopy }],
        ...a.oldRpId !== void 0 ? { rp_id: a.oldRpId } : {},
        ...a.oldVaultUserHandle !== void 0 ? { vault_user_handle: a.oldVaultUserHandle } : {}
      }, x = [
        ...p ? [p] : [],
        G(w.nonce),
        ...o.records.map(($) => G($.dek_nonce))
      ];
      y = await oa(s, a.existingRootMeta, m, {
        forbiddenNonces: x
      }), pt(a, e.now);
      const P = aa(JSON.stringify(m), y);
      r = await Vn(P, {
        kind: "passkey",
        prfOutput: a.authorizingPrfOutput,
        prfSalt: a.oldPrfSalt,
        credentialId: a.oldCredentialId
      }), pt(a, e.now), oe(r, s) || V("revoke rollback survivor copy did not unwrap old VMK");
      const R = await ir(P, r);
      r.fill(0), r = void 0, pt(a, e.now), se(R) !== se(a.existingRootMeta) && V("revoke rollback metadata did not authenticate");
    }
    r = await Vn(f, {
      kind: "passkey",
      prfOutput: a.authorizingPrfOutput,
      prfSalt: a.oldPrfSalt,
      credentialId: a.oldCredentialId
    }), pt(a, e.now), oe(r, n) || V("surviving copy revoke VMK_new self-test failed"), r.fill(0), r = void 0, An(f) === An(a.oldWrapMeta) && V("revoke did not produce a new root");
    const { rewrappedRecords: g, rewrappedDigest: b } = await jx(
      o.records,
      s,
      n,
      a,
      e.now
    );
    if (a.protectedCount > 0 && o.sampleRecord) {
      const k = o.sampleRecord, m = Ut(k);
      An(m.vmkWrapMeta) !== An(a.oldWrapMeta) && V("revoke sampleRecord does not match old root");
      let x;
      k.record_key !== void 0 ? x = o.records.find(($) => $.record_key === k.record_key) : x = o.records.find(
        ($) => Xd($.name, $.field) === k.name && $.dek_nonce === m.sealed.dek_nonce && $.wrapped_dek === m.sealed.wrapped_dek
      ), x || V("revoke sampleRecord does not match any rewrapped record"), (x.dek_nonce !== m.sealed.dek_nonce || x.wrapped_dek !== m.sealed.wrapped_dek || Xd(x.name, x.field) !== k.name) && V("revoke sampleRecord metadata mismatch");
      const P = g.find(($) => $.record_key === x.record_key);
      P || V("revoke rewrapped record missing for sampleRecord");
      const R = Bn(k.name, m.recordMetadata);
      i = await cn(
        {
          ciphertext: k.ciphertext,
          nonce: k.nonce,
          dek_nonce: P.dek_nonce,
          wrapped_dek: P.wrapped_dek
        },
        n,
        R
      ), pt(a, e.now), i.fill(0), i = void 0;
    }
    const { rollbackClearCommitment: v } = await FE(n, f);
    return pt(a, e.now), {
      rotation_id: a.rotationId,
      new_wrap_meta: f,
      rewrapped_records: g,
      rewrapped_digest: b,
      rollback_clear_commitment: v,
      ...y ? { rollback_root_meta: y } : {}
    };
  } finally {
    t && un(t, "rotation revoke finished"), i?.fill(0), r?.fill(0), n?.fill(0);
  }
}
async function NR(e) {
  if (Xo())
    throw new h("rotation_fresh_sandbox_required", "verify in a fresh sandbox");
  const t = wa, { context: n, stagedNewWrapMeta: r, sampleRecord: i } = $h({
    context: e.context,
    stagedNewWrapMeta: e.stagedNewWrapMeta,
    sampleRecord: e.sampleRecord
  }, Nx(e.context), e.now), o = Mx(e.assertion, n, n.factor.credentialId), a = () => {
    if (t !== wa) throw new h("authorization_cancelled", "rotation verification cancelled", !0);
    Bh(Date.parse(n.expiresAt), e.now);
  }, s = new Uint8Array(e.prfOutput);
  let c, d;
  try {
    if (c = await Vn(r, { kind: "passkey", prfOutput: s, prfSalt: e.prfSalt, ...xi(o) }), a(), await Dx(n, r, c), a(), i !== null) {
      const g = Ut(i), b = Bn(i.name, g.recordMetadata);
      if (n.mode === "replace") {
        d = await cn(g.sealed, c, b);
        try {
          a();
        } finally {
          d.fill(0), d = void 0;
        }
      } else {
        const v = await Tp(g.sealed, c, b);
        try {
          a();
        } finally {
          v.fill(0);
        }
      }
    }
    const { rotationId: l, challengeId: u, serverNonce: f, mode: p, rewrappedDigest: w } = n, y = await Jd(c, {
      rotationId: l,
      serverNonce: f,
      newWrapMeta: r,
      ...p !== void 0 ? { mode: p } : {},
      ...w !== void 0 ? { rewrappedDigest: w } : {}
    });
    return a(), { rotationId: l, challengeId: u, assertion: o, tag2: y };
  } finally {
    d?.fill(0), c?.fill(0), s.fill(0);
  }
}
function id(e) {
  if (!e || typeof e != "object" || Array.isArray(e)) throw new h("invalid_payload", "reveal material must be an object");
  return e;
}
function zc(e) {
  if (typeof e != "string" || e.length === 0) throw new h("invalid_payload", "reveal material requires nonempty strings");
  return e;
}
function Qd(e) {
  return e && typeof e == "object" && (Object.values(e).forEach(Qd), Object.freeze(e)), e;
}
function MR(e) {
  const t = { ciphertext: e.ciphertext, nonce: e.nonce, wrap_meta: e.wrap_meta };
  return wn(t), J(ue(new TextEncoder().encode(se(t))));
}
function Wx(e) {
  Zp({ context: e.context, expectedPurpose: "reveal", secret: { name: e.material.name, kind: "static" } });
  const t = e.context.release, n = t?.envelopeHash;
  if (!t || t.name !== e.material.name || !n || typeof n != "object" || Array.isArray(n))
    throw new h("invalid_reveal_binding", "reveal approval does not bind this envelope");
  const r = n;
  if (Object.keys(r).length !== 2 || r.alg !== "sha256" || typeof r.digest != "string" || !/^[0-9a-f]{64}$/.test(r.digest) || r.digest !== MR(e.material.envelope))
    throw new h("invalid_reveal_binding", "reveal approval does not bind this envelope");
}
const DR = /* @__PURE__ */ new Set(["material", "context", "fieldType"]), FR = /* @__PURE__ */ new Set(["name", "envelope", "kind"]), jR = /* @__PURE__ */ new Set(["ciphertext", "nonce", "wrap_meta"]);
function Ou(e, t, n) {
  for (const r of Object.keys(e))
    if (!t.has(r)) throw new h("invalid_payload", `${n} has unknown fields`);
}
function VR(e) {
  wn(e);
  const t = id(structuredClone(e));
  Ou(t, DR, "reveal request");
  const n = id(t.material);
  if (Ou(n, FR, "reveal material"), n.kind !== void 0 && n.kind !== null && n.kind !== "static")
    throw new h("invalid_payload", "reveal material kind must be static");
  const r = id(n.envelope);
  Ou(r, jR, "reveal envelope");
  let i;
  if (t.fieldType !== void 0) {
    if (t.fieldType !== "secret" && t.fieldType !== "totp")
      throw new h("invalid_payload", "reveal fieldType must be secret or totp");
    i = t.fieldType;
  }
  const o = Qd({
    material: { name: zc(n.name), envelope: {
      ciphertext: zc(r.ciphertext),
      nonce: zc(r.nonce),
      wrap_meta: zc(r.wrap_meta)
    } },
    context: Gp(t.context),
    ...i !== void 0 ? { fieldType: i } : {}
  });
  return Wx(o), o;
}
const Hf = 128, WR = /^[A-Za-z_][A-Za-z0-9_]*$/, qx = /^[a-z][a-z0-9_]{0,63}$/;
function qR(e) {
  const t = e.indexOf("."), n = t < 0 ? e : e.slice(0, t), r = t < 0 ? null : e.slice(t + 1);
  if (!WR.test(n) || r !== null && !qx.test(r))
    throw new h("invalid_payload", "reveal record name is invalid");
  return { secret: n, field: r };
}
function GR(e) {
  wn(e);
  const t = id(e), n = !Object.hasOwn(t, "items");
  if (!n) {
    for (const c of Object.keys(t))
      if (c !== "items" && c !== "defaultFieldLabel") throw new h("invalid_payload", "reveal request has unknown fields");
  }
  const r = n ? [t] : t.items;
  if (!Array.isArray(r) || r.length < 1 || r.length > Hf)
    throw new h("invalid_payload", `reveal items must hold 1 to ${Hf} fields`);
  const i = n ? void 0 : t.defaultFieldLabel;
  if (i !== void 0 && (typeof i != "string" || !qx.test(i)))
    throw new h("invalid_payload", "reveal defaultFieldLabel is invalid");
  const o = /* @__PURE__ */ new Set();
  let a;
  const s = r.map((c) => {
    const d = VR(c), l = qR(d.material.name);
    if (a !== void 0 && l.secret !== a) throw new h("invalid_payload", "reveal items must belong to one secret");
    if (o.has(d.material.name)) throw new h("invalid_payload", "reveal items must be distinct fields");
    return a = l.secret, o.add(d.material.name), Qd({ ...d, field: l.field });
  });
  return Qd({ secret: a, items: s, ...i !== void 0 ? { defaultFieldLabel: i } : {} });
}
const Hg = 30, Ng = 6, Mg = 300, ZR = 512, YR = 4096;
function XR(e) {
  const t = e.trim().toUpperCase();
  if (t === "SHA1" || t === "SHA-1") return "SHA-1";
  if (t === "SHA256" || t === "SHA-256") return "SHA-256";
  if (t === "SHA512" || t === "SHA-512") return "SHA-512";
  throw new Error("unsupported TOTP algorithm");
}
function JR(e) {
  return e >= 65 && e <= 90 ? e - 65 : e >= 97 && e <= 122 ? e - 97 : e >= 50 && e <= 55 ? e - 50 + 26 : -1;
}
function Dg(e) {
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
      const u = JR(l);
      if (u < 0) throw new Error("invalid Base32 character in TOTP secret");
      t.push(u);
    }
    if (t.length === 0) throw new Error("TOTP Base32 secret is empty");
    const r = t.length % 8;
    if (r === 1 || r === 3 || r === 6) throw new Error("invalid Base32 length");
    const i = Math.floor(t.length * 5 / 8);
    if (i === 0) throw new Error("TOTP Base32 secret decoded to zero bytes");
    if (i > ZR) throw new Error("TOTP secret exceeds maximum length");
    const o = new Uint8Array(i);
    let a = 0, s = 0, c = 0;
    for (let d = 0; d < t.length; d += 1)
      s = s << 5 | t[d], c += 5, c >= 8 && (c -= 8, o[a++] = s >>> c & 255);
    return o.subarray(0, a);
  } finally {
    t.fill(0);
  }
}
function QR(e) {
  if (e.length > YR) throw new Error("TOTP seed input exceeds maximum length");
  const t = e.trim();
  if (!t) throw new Error("TOTP seed input is empty");
  if (t.slice(0, 10).toLowerCase() === "otpauth://") {
    const n = t.slice(10), r = n.indexOf("?");
    if (r < 0) throw new Error("otpauth URI is missing query parameters");
    if (n.slice(0, r).split("/")[0]?.toLowerCase() !== "totp") throw new Error("only otpauth://totp URIs are supported");
    const o = n.indexOf("#", r + 1), a = o >= 0 ? n.slice(r + 1, o) : n.slice(r + 1), s = new URLSearchParams(a), c = s.get("secret");
    if (!c) throw new Error("otpauth URI is missing secret parameter");
    const d = s.get("algorithm"), l = d && d.trim() ? XR(d) : "SHA-1", u = s.get("digits");
    let f = Ng;
    if (u !== null && u.trim() !== "") {
      const y = Number(u.trim());
      if (y !== 6 && y !== 8) throw new Error("TOTP digits must be 6 or 8");
      f = y;
    }
    const p = s.get("period");
    let w = Hg;
    if (p !== null && p.trim() !== "") {
      const y = Number(p.trim());
      if (!Number.isInteger(y) || y < 1 || y > Mg)
        throw new Error(`TOTP period must be between 1 and ${Mg} seconds`);
      w = y;
    }
    return {
      secret: Dg(c),
      algorithm: l,
      digits: f,
      period: w
    };
  }
  return {
    secret: Dg(t),
    algorithm: "SHA-1",
    digits: Ng,
    period: Hg
  };
}
function e8(e) {
  e?.secret.fill(0);
}
function t8(e) {
  const t = Math.floor(e.length / 2);
  return t > 0 ? `${e.slice(0, t)} ${e.slice(t)}` : e;
}
async function Ru(e, t) {
  if (!Number.isFinite(t) || t < 0)
    throw new Error("TOTP timestamp must be a non-negative finite number");
  const n = Math.floor(t), r = BigInt(Math.floor(n / e.period)), i = new ArrayBuffer(8);
  new DataView(i).setBigUint64(0, r, !1);
  const o = new Uint8Array(e.secret.byteLength);
  o.set(e.secret);
  let a;
  try {
    const s = await crypto.subtle.importKey(
      "raw",
      o,
      { name: "HMAC", hash: { name: e.algorithm } },
      !1,
      ["sign"]
    ), c = await crypto.subtle.sign("HMAC", s, i);
    a = new Uint8Array(c);
    const d = a[a.length - 1] & 15, l = (a[d] & 127) << 24 | (a[d + 1] & 255) << 16 | (a[d + 2] & 255) << 8 | a[d + 3] & 255, u = 10 ** e.digits, f = String((l >>> 0) % u).padStart(e.digits, "0"), p = e.period - n % e.period;
    return {
      code: f,
      period: e.period,
      remainingSeconds: p,
      expiresAtUnix: n + p
    };
  } finally {
    o.fill(0), a?.fill(0);
  }
}
const n8 = "••••••••";
function Hc(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function r8(e) {
  return Ct(async (t) => {
    const n = [], r = [], i = [];
    try {
      if (t.aborted) throw Hc(t);
      if (e.abortSignal?.aborted) throw Hc(e.abortSignal);
      const o = e.rows.length === 1, a = e.rows.length > 0 && e.rows.every((v) => v.fieldType === "totp"), s = bn(
        a ? "plaintext.totpTitle" : "plaintext.title",
        Re(e.name),
        a ? "plaintext.totpBody" : "plaintext.body"
      ), c = document.createElement("div");
      c.className = "secret-rows";
      const d = Md();
      d.classList.add("secret-status"), d.setAttribute("role", "status");
      const l = (v) => {
        if (v === null) {
          d.textContent = "";
          return;
        }
        ae(d, v);
      }, u = e.clipboard ?? ((v) => navigator.clipboard.writeText(v)), f = [];
      let p = !1, w = !1;
      const y = /* @__PURE__ */ new Set(), g = (v) => new TextDecoder().decode(v.value);
      for (const v of e.rows) {
        const k = document.createElement("div");
        k.className = "secret-row";
        const m = v.label ?? ne("plaintext.valueLabel"), x = document.createElement("span");
        x.className = "secret-row-label", x.textContent = m;
        const P = document.createElement("div");
        if (P.className = "secret-row-actions", v.fieldType === "totp") {
          const I = document.createElement("div");
          I.className = "secret-row-totp";
          let E = null;
          try {
            E = QR(g(v)), n.push(E);
          } catch {
            E = null;
          } finally {
            v.value.fill(0);
          }
          const _ = It("plaintext.copy");
          if (_.classList.add("secondary", "secret-row-button"), _.setAttribute("aria-label", ne("plaintext.copyRow", { label: m })), E) {
            const S = E, O = document.createElement("span");
            O.className = "secret-row-totp-code";
            const L = document.createElement("span");
            L.className = "secret-row-totp-timer", I.append(O, L);
            let C = null, A = null, B = null, K = null, H = "", Z = -1;
            i.push(() => {
              C = null, A = null, B = null, K = null;
            });
            const j = (U) => {
              const N = Math.floor(U / S.period);
              return C && C.counter === N && U < C.expiresAtUnix ? C : A && A.counter === N && U < A.expiresAtUnix ? (C = A, A = null, C) : null;
            }, M = (U, N) => {
              if (p) return;
              U.code !== H && (H = U.code, O.textContent = t8(U.code));
              const W = Math.max(1, U.expiresAtUnix - N);
              W !== Z && (Z = W, L.textContent = ne("plaintext.totpCountdown", { seconds: W }), W <= 5 ? L.classList.add("secret-row-totp-timer-urgent") : L.classList.remove("secret-row-totp-timer-urgent"));
              const Y = U.counter + 1;
              !A && K !== Y && (K = Y, Ru(S, U.expiresAtUnix).then(
                (X) => {
                  p || (A = { counter: Y, code: X.code, expiresAtUnix: X.expiresAtUnix });
                },
                () => {
                  K === Y && (K = null);
                }
              ));
            }, D = () => {
              if (p) return;
              const U = Math.floor(Date.now() / 1e3), N = j(U);
              if (N) {
                M(N, U);
                return;
              }
              const W = Math.floor(U / S.period);
              B !== W && (B = W, Ru(S, U).then((Y) => {
                p || (C = { counter: W, code: Y.code, expiresAtUnix: Y.expiresAtUnix }, A = null, K = null, M(C, Math.floor(Date.now() / 1e3)));
              }, () => {
                p || (B === W && (B = null), O.textContent = "", L.textContent = ne("plaintext.totpInvalid"));
              }));
            };
            D(), r.push(setInterval(D, 500));
            let z = !v.prepareCopy;
            f.push({ node: _, reset: () => {
              ae(_, "plaintext.copy"), _.setAttribute("aria-label", ne("plaintext.copyRow", { label: m }));
            } }), _.addEventListener("click", () => {
              if (p || w) return;
              w = !0, _.disabled = !0;
              const U = new AbortController();
              y.add(U);
              const N = () => {
                if (!(U.signal.aborted || p)) {
                  v.prepareCopy && (z = !1);
                  for (const Y of f) Y.reset();
                  ae(_, "plaintext.copied"), _.setAttribute("aria-label", ne("plaintext.copiedRow", { label: m })), l(null);
                }
              };
              let W;
              if (v.prepareCopy && !z)
                W = v.prepareCopy(U.signal).then(() => {
                  U.signal.aborted || p || (z = !0, l(o ? "plaintext.copyReady" : We("plaintext.copyReadyRow", { label: m })));
                });
              else {
                const Y = j(Math.floor(Date.now() / 1e3));
                Y ? W = u(Y.code).then(N) : W = Ru(S, Math.floor(Date.now() / 1e3)).then((X) => {
                  if (!(U.signal.aborted || p))
                    return u(X.code);
                }).then(N);
              }
              W.then(
                () => {
                },
                () => {
                  !U.signal.aborted && !p && l("plaintext.copyFailed");
                }
              ).finally(() => {
                y.delete(U), w = !1, p || (_.disabled = !1);
              });
            });
          } else {
            const S = document.createElement("span");
            S.className = "secret-row-totp-invalid", S.textContent = ne("plaintext.totpInvalid"), I.append(S), _.disabled = !0;
          }
          P.append(_), k.append(x, I, P), c.append(k);
          continue;
        }
        const R = document.createElement("pre");
        R.className = "secret-row-value plaintext";
        let $ = o;
        const T = () => {
          if (R.textContent = "", $) {
            R.textContent = g(v), R.classList.remove("secret-row-hidden");
            return;
          }
          const I = document.createElement("span");
          I.setAttribute("aria-hidden", "true"), I.textContent = n8;
          const E = document.createElement("span");
          E.className = "secret-row-spoken", E.textContent = ne("plaintext.hiddenValue"), R.append(I, E), R.classList.add("secret-row-hidden");
        };
        if (T(), !o) {
          const I = It("plaintext.show");
          I.classList.add("secondary", "secret-row-button"), I.setAttribute("aria-label", ne("plaintext.showRow", { label: m })), I.addEventListener("click", () => {
            p || ($ = !$, T(), ae(I, $ ? "plaintext.hide" : "plaintext.show"), I.setAttribute("aria-label", ne($ ? "plaintext.hideRow" : "plaintext.showRow", { label: m })));
          }), P.append(I);
        }
        const F = It("plaintext.copy");
        F.classList.add("secondary", "secret-row-button"), F.setAttribute("aria-label", ne("plaintext.copyRow", { label: m }));
        let q = !v.prepareCopy;
        f.push({ node: F, reset: () => {
          ae(F, "plaintext.copy"), F.setAttribute("aria-label", ne("plaintext.copyRow", { label: m }));
        } }), F.addEventListener("click", () => {
          if (p || w) return;
          w = !0, F.disabled = !0;
          const I = new AbortController();
          y.add(I), (v.prepareCopy && !q ? v.prepareCopy(I.signal).then(() => {
            I.signal.aborted || p || (q = !0, l(o ? "plaintext.copyReady" : We("plaintext.copyReadyRow", { label: m })));
          }) : u(g(v)).then(() => {
            if (!(I.signal.aborted || p)) {
              v.prepareCopy && (q = !1);
              for (const _ of f) _.reset();
              ae(F, "plaintext.copied"), F.setAttribute("aria-label", ne("plaintext.copiedRow", { label: m })), l(null);
            }
          })).then(
            () => {
            },
            () => {
              !I.signal.aborted && !p && l("plaintext.copyFailed");
            }
          ).finally(() => {
            y.delete(I), w = !1, p || (F.disabled = !1);
          });
        }), P.append(F), k.append(x, R, P), c.append(k);
      }
      const b = It("common.done");
      ge(s.card, c), ge(s.card, d), ge(s.card, b), await new Promise((v, k) => {
        const m = (R) => {
          if (!p) {
            p = !0;
            for (const $ of y) $.abort(new Error("operation-superseded"));
            t.removeEventListener("abort", x), e.abortSignal?.removeEventListener("abort", P), R();
          }
        }, x = () => m(() => k(Hc(t))), P = () => m(() => k(Hc(e.abortSignal)));
        t.addEventListener("abort", x, { once: !0 }), e.abortSignal?.addEventListener("abort", P, { once: !0 }), b.addEventListener("click", () => m(v), { once: !0 });
      });
    } finally {
      for (const o of r) clearInterval(o);
      for (const o of i) o();
      for (const o of n) e8(o);
      for (const o of e.rows) o.value.fill(0);
      Il();
    }
  });
}
function Gx(e) {
  const t = Sd(e);
  if (t.v !== 1 || !Array.isArray(t.copies) || t.copies.length === 0 || ["record_meta", "dek_nonce", "wrapped_dek"].some((n) => Object.hasOwn(t, n)) || t.scheme !== void 0 && t.scheme !== "machine-aesgcm-v1") throw new Error("protected HD requires an existing base/root wrap");
  for (const n of t.copies) {
    const r = En(n);
    if (r.kind !== "passkey" || r.kdf !== "webauthn-prf-hkdf-sha256" || r.credential_id !== void 0 && (typeof r.credential_id != "string" || r.credential_id.length === 0)) throw new Error("invalid protected HD passkey copy");
    Fi(r.prf_salt, [32]), Fi(r.nonce, [12]), Fi(r.wrapped, [48]);
  }
  return e;
}
function Fg(e) {
  const t = Sd(e);
  for (const n of ["scheme", "record_meta", "dek_nonce", "wrapped_dek"]) delete t[n];
  return se(t);
}
function Zx(e, t, n) {
  const r = En(e);
  Gn(r, ["envelope", "accounts", "expectedAccount0"]);
  const i = En(r.envelope);
  if (Gn(i, ["ciphertext", "nonce", "wrap_meta"]), typeof i.ciphertext != "string" || typeof i.nonce != "string" || typeof i.wrap_meta != "string") throw new Error("invalid protected HD envelope");
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(t)) throw new Error("invalid protected HD name");
  const o = i, a = Ut(o);
  if (a.recordMetadata?.kind !== "hd-seed" || Fg(o.wrap_meta) !== Fg(n)) throw new Error("protected HD result root mismatch");
  const s = ho({ kind: "hd-seed", profile: ra, accounts: r.accounts });
  if (se(s) !== se(a.recordMetadata)) throw new Error("protected HD result table mismatch");
  const c = En(r.expectedAccount0);
  Gn(c, ["eth", "btc_legacy", "btc_segwit", "btc_taproot", "solana"]);
  const d = fl(s.accounts[0]);
  if (se(c) !== se(d)) throw new Error("protected HD result account0 mismatch");
  return { envelope: { ...o }, accounts: s.accounts, expectedAccount0: d };
}
async function i8(e) {
  e.assertCurrent(), Gx(e.wrapMeta);
  const t = yv(e.words, e.passphrase);
  let n, r, i;
  try {
    const o = hs(t.seed);
    e.assertCurrent();
    const a = { kind: "hd-seed", profile: ra, accounts: o }, s = Bn(e.name, a);
    n = gE(t);
    const c = await Zi(n, e.vmk, s);
    e.assertCurrent();
    const l = { envelope: Yi(c, e.wrapMeta, s), accounts: o, expectedAccount0: fl(o[0]) };
    r = await cn(c, e.vmk, s), e.assertCurrent(), i = fv(r);
    const u = (p, w) => p.length === w.length && p.every((y, g) => y === w[g]);
    if (!u(i.entropy, t.entropy) || !u(i.seed, t.seed) || i.passphraseRequired !== t.passphraseRequired || se(hs(i.seed)) !== se(o)) throw new Error("protected HD creation reopen mismatch");
    const f = Zx(l, e.name, e.wrapMeta);
    return e.assertCurrent(), f;
  } finally {
    n?.fill(0), r?.fill(0), Ju(i), Ju(t);
  }
}
const Yx = 21e5;
function Xx(e) {
  try {
    const t = En(e);
    if (Gn(t, ["name", "mode", "wrapMeta"]), typeof t.name != "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(t.name) || t.mode !== "create" && t.mode !== "import") throw new Error("invalid protected HD name/mode");
    return { name: t.name, mode: t.mode, wrapMeta: Gx(t.wrapMeta) };
  } catch {
    throw new h("invalid_payload", "sealHdWallet requires only name, create/import mode and an existing base root");
  }
}
function fo(e) {
  const t = e.deadlineAt - Date.now();
  if (!Number.isSafeInteger(e.deadlineAt) || t <= 0 || t > Yx) throw new h("authorization_window_timeout", "protected HD window expired", !0);
  return t;
}
function o8(e) {
  const t = En(e);
  if (Gn(t, ["kind", "name", "mode", "wrapMeta", "deadlineAt"]), t.kind !== "protected-hd-wallet" || typeof t.deadlineAt != "number") throw new h("invalid_payload", "invalid protected HD window request");
  const r = { ...Xx({ name: t.name, mode: t.mode, wrapMeta: t.wrapMeta }), kind: "protected-hd-wallet", deadlineAt: t.deadlineAt };
  return fo(r), Object.freeze(r);
}
function el(e, t) {
  try {
    const n = En(e);
    if (Gn(n, ["kind", "envelope", "accounts", "expectedAccount0"]), n.kind !== "sealed-hd-wallet") throw new Error("invalid result kind");
    return fo(t), { kind: "sealed-hd-wallet", ...Zx({ envelope: n.envelope, accounts: n.accounts, expectedAccount0: n.expectedAccount0 }, t.name, t.wrapMeta) };
  } catch (n) {
    throw n instanceof h ? n : new h("authorization_result_invalid", "protected HD result is invalid");
  }
}
async function a8(e, t, n) {
  const r = new AbortController(), i = () => t.reason instanceof Error ? t.reason : new h("authorization_cancelled", "protected HD operation cancelled", !0), o = () => r.abort(i());
  t.addEventListener("abort", o, { once: !0 }), t.aborted && o();
  const a = () => {
    if (r.signal.aborted) throw r.signal.reason;
    fo(e);
  };
  let s, c;
  const d = (l) => c ? Promise.reject(new h("authorization_result_invalid", "protected HD wallet is already being sealed")) : (c = (async () => {
    let u, f, p, w = [];
    try {
      a(), w = ui(e.wrapMeta);
      const y = await da(w, Je(), r.signal);
      u = y.prfOutput, f = y.prfSalt, a(), p = await Vn(e.wrapMeta, {
        kind: "passkey",
        prfOutput: u,
        prfSalt: f,
        ...y.credentialId ? { credentialId: y.credentialId } : {},
        ...y.uv !== void 0 ? { uv: y.uv } : {},
        ...y.authFlags ? { authFlags: y.authFlags } : {}
      }), a();
      const g = await i8({ name: e.name, words: l.words, passphrase: l.passphrase, vmk: p, wrapMeta: e.wrapMeta, assertCurrent: a });
      if (a(), se(g.accounts) !== se(l.reviewedAccounts)) throw new h("authorization_result_invalid", "protected HD reviewed account table changed");
      s = el({ kind: "sealed-hd-wallet", ...g }, e);
    } finally {
      u?.fill(0), f?.fill(0), p?.fill(0), w.forEach((y) => y.prfSalt.fill(0)), l.words = "", l.passphrase = "", l.reviewedAccounts = [];
    }
  })(), c);
  try {
    if (a(), await n(e, r.signal, d), c && await c, a(), !s) throw new h("authorization_result_invalid", "protected HD wallet was not sealed");
    return el(s, e);
  } catch (l) {
    throw r.abort(l), c && await c.catch(() => {
    }), l;
  } finally {
    t.removeEventListener("abort", o);
  }
}
const s8 = [12, 15, 18, 21, 24];
function Nf(e) {
  return e.normalize("NFKD").toLowerCase().trim().split(/\s+/u).filter(Boolean);
}
const c8 = new Set(ka);
function d8(e, t = 3) {
  for (let n = Math.min(4, e.length); n >= 1; n -= 1) {
    const r = e.slice(0, n), i = ka.filter((o) => o.startsWith(r));
    if (i.length > 0) return i.slice(0, t);
  }
  return [];
}
function jg(e) {
  const t = Nf(e);
  if (t.length === 0) return { ok: !1, reason: "empty" };
  const n = t.findIndex((r) => !c8.has(r));
  return n >= 0 ? { ok: !1, reason: "unknown-word", position: n + 1, word: t[n], suggestions: d8(t[n]) } : s8.includes(t.length) ? pE(t.join(" "), ka) ? { ok: !0, words: t } : { ok: !1, reason: "checksum" } : { ok: !1, reason: "count", count: t.length };
}
function l8(e, t = Math.random) {
  const n = /* @__PURE__ */ new Set();
  for (; n.size < 3; ) n.add(1 + Math.floor(t() * e.length));
  const r = [...n].sort((c, d) => c - d), i = new Set(r.map((c) => e[c - 1])), o = new Set(i), a = (c) => {
    const d = c.filter((u) => !o.has(u));
    if (d.length === 0) return null;
    const l = d[Math.floor(t() * d.length)];
    return o.add(l), l;
  }, s = [...new Set(e)];
  return r.map((c) => {
    const d = e[c - 1], l = [];
    for (; l.length < 2; ) l.push(a(s) ?? a(ka));
    const u = [d, ...l];
    for (let f = u.length - 1; f > 0; f -= 1) {
      const p = Math.floor(t() * (f + 1));
      [u[f], u[p]] = [u[p], u[f]];
    }
    return { position: c, options: u, answer: d };
  });
}
const Vg = (e, t) => e.every((n) => t[n.position] === n.answer);
async function u8(e, t) {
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
function f8() {
  const e = new Uint32Array(1);
  return crypto.getRandomValues(e), e[0] / 2 ** 32;
}
function p8(e, t = f8) {
  return l8(e, t);
}
function ce(e, t, n) {
  const r = document.createElement(e);
  return r.className = `${t} dynamic`, n !== void 0 && ae(r, n), r;
}
function Jx(e) {
  const t = document.createElement(e);
  return t.className = e === "textarea" ? "field textarea" : "field", t.setAttribute("autocomplete", "off"), t.setAttribute("autocapitalize", "off"), t.setAttribute("autocorrect", "off"), t.setAttribute("spellcheck", "false"), t instanceof HTMLInputElement && (t.type = "password"), t;
}
const tl = "http://www.w3.org/2000/svg", h8 = ["M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0", "M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0"], y8 = [
  "M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49",
  "M14.084 14.158a3 3 0 0 1-4.242-4.242",
  "M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143",
  "m2 2 20 20"
];
function w8(e) {
  const t = document.createElementNS(tl, "svg"), n = {
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "2",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true"
  };
  for (const [r, i] of Object.entries(n)) t.setAttribute(r, i);
  for (const r of e ? y8 : h8) {
    const i = document.createElementNS(tl, "path");
    i.setAttribute("d", r), t.append(i);
  }
  return t;
}
function g8(e) {
  const t = document.createElementNS(tl, "svg");
  for (const [r, i] of Object.entries({ viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round" })) t.setAttribute(r, i);
  const n = document.createElementNS(tl, "path");
  return n.setAttribute("d", e ? "m6 9 6 6 6-6" : "m9 18 6-6-6-6"), t.append(n), t;
}
let m8 = 0;
function Bu(e) {
  const t = ce("div", "hd-field"), n = `hd-passphrase-${++m8}`, r = ce("label", "hd-field-label", e);
  r.htmlFor = n;
  const i = ce("div", "hd-secret-row"), o = Jx("input");
  o.id = n;
  const a = document.createElement("button");
  a.type = "button", a.className = "hd-reveal", a.setAttribute("aria-controls", n);
  const s = ce("span", "hd-reveal-label"), c = (d) => {
    o.type = d ? "text" : "password", a.setAttribute("aria-pressed", String(d)), ae(s, d ? "hd.hideValue" : "hd.showValue"), a.textContent = "", a.append(w8(d), s);
  };
  return a.addEventListener("click", () => c(o.type === "password")), c(!1), i.append(o, a), t.append(r, i), { wrap: t, input: o, toggle: a, hide: () => c(!1) };
}
function b8(e, t, n) {
  return t === "" || !n && t.length < e.length ? "hint" : e === t ? "match" : "mismatch";
}
function Bo(e, ...t) {
  const n = ce("div", `hd-notice hd-notice-${e}`);
  return n.setAttribute("role", e === "error" ? "alert" : "note"), t.forEach((r, i) => n.append(ce("span", i === 0 && t.length > 1 ? "hd-notice-lead" : "hd-notice-text", r))), n;
}
function Ku(e) {
  const t = ce("ol", "hd-stepper");
  return Qx(t, "hd.stepsLabel"), ["hd.stepSetup", "hd.stepBackup", "hd.stepCheck"].forEach((n, r) => {
    const i = r + 1, o = document.createElement("li");
    o.className = i < e ? "done" : i === e ? "current" : "", i === e && o.setAttribute("aria-current", "step");
    const a = document.createElement("span");
    a.className = "hd-step-dot", a.textContent = i < e ? "✓" : String(i);
    const s = document.createElement("span");
    s.className = "hd-step-name", ae(s, n), o.append(a, s), t.append(o);
  }), t;
}
function Qx(e, t) {
  const n = document.createElement("span");
  ae(n, t), e.setAttribute("aria-label", n.textContent ?? "");
}
function Wg(e, t, n) {
  const r = ce("div", "hd-fold"), i = document.createElement("button");
  i.type = "button", i.className = "hd-fold-header";
  const o = ce("span", "hd-fold-chevron");
  o.setAttribute("aria-hidden", "true");
  const a = ce("span", "hd-fold-title", e), s = ce("span", "hd-fold-hint");
  i.append(o, a, s);
  const c = ce("div", "hd-fold-body"), d = () => {
    i.setAttribute("aria-expanded", String(n)), o.textContent = "", o.append(g8(n)), c.hidden = !n, s.hidden = n, ae(s, n ? Re("") : t());
  };
  return i.addEventListener("click", () => {
    n = !n, d();
  }), d(), r.append(i, c), { wrap: r, body: c, refresh: d };
}
function qg(e, t = {}) {
  const n = ce("ol", "hd-words");
  return Qx(n, "hd.stepBackup"), t.hidden && (n.classList.add("hd-words-hidden"), n.setAttribute("aria-hidden", "true")), e.forEach((r, i) => {
    const o = document.createElement("li");
    t.bad === i && (o.className = "bad");
    const a = document.createElement("span");
    a.className = "hd-word-index", a.textContent = String(i + 1);
    const s = document.createElement("span");
    t.hidden ? ae(s, "hd.hiddenWord") : s.textContent = r, o.append(a, s), n.append(o);
  }), n;
}
function v8(e) {
  const t = fl(e), n = ce("div", "hd-addresses"), r = [
    ["hd.reviewEvm", t.eth],
    ["hd.reviewBitcoin", t.btc_taproot],
    ["hd.reviewSolana", t.solana]
  ];
  for (const [i, o] of r) {
    const a = document.createElement("div");
    a.className = "hd-address";
    const s = document.createElement("span");
    s.className = "hd-address-label", ae(s, i);
    const c = document.createElement("span");
    c.className = "hd-address-value", c.textContent = o, a.append(s, c), n.append(a);
  }
  return n;
}
function Gg(e, t) {
  const n = yv(e, t);
  try {
    return hs(n.seed);
  } finally {
    Ju(n);
  }
}
const k8 = 250, x8 = (e, t, n) => new Promise((r, i) => {
  const o = [];
  let a = [], s = "", c = "", d = "", l = [], u = {}, f = [], p = !1, w = !1, y = 0;
  const g = () => {
    for (const C of o.splice(0)) C();
  }, b = (C, A) => (g(), y += 1, bn(C, A)), v = (C) => {
    if (!p) {
      p = !0, t.removeEventListener("abort", k), g(), a = [], s = "", c = "", d = "";
      for (const A of l)
        A.answer = "", A.options.fill("");
      l = [], u = {}, f = [], Il(), C();
    }
  }, k = () => v(() => i(t.reason instanceof Error ? t.reason : new Error("operation-cancelled")));
  if (t.aborted) {
    k();
    return;
  }
  t.addEventListener("abort", k, { once: !0 });
  const m = "hd.title", x = Re(e.name), P = (C, A, B = !1, K = !1) => {
    const H = y;
    C.addEventListener("click", () => {
      if (!(p || H !== y || w && !K))
        try {
          A();
        } catch (Z) {
          v(() => i(Z));
        }
    }, { once: B });
  }, R = (C, A, B = "input") => {
    const K = y;
    C.addEventListener(B, (H) => {
      if (!(p || K !== y || w))
        try {
          A(H);
        } catch (Z) {
          v(() => i(Z));
        }
    });
  }, $ = (C) => {
    const A = It(C);
    return A.classList.add("secondary"), A;
  }, T = () => {
    const C = $("common.cancel");
    return P(C, () => v(() => i(new Error("operation-cancelled"))), !0, !0), C;
  }, F = (C) => {
    o.push(() => {
      C.value = "";
    });
  }, q = (C) => {
    o.push(() => {
      C.textContent = "";
    });
  }, I = (C, A, B, K) => {
    if (w) return;
    w = !0;
    for (const Z of ["input", "textarea", "button"])
      C.querySelectorAll(Z).forEach((j) => {
        j !== A && (j.disabled = !0);
      });
    ae(B, "hd.working"), n(K).then(() => v(r), (Z) => v(() => i(Z)));
  }, E = () => {
    const C = () => !!(s || c);
    let A = !1;
    const B = () => b8(s, c, A), K = () => {
      const U = B();
      return U === "mismatch" ? "hd.passphraseMismatch" : U === "match" ? "hd.passphraseMatch" : s !== c ? "hd.passphraseConfirmPending" : "hd.passphraseHint";
    }, H = Wg("hd.passphraseTitle", () => s !== c ? K() : C() ? "hd.passphraseSet" : "hd.passphraseFolded", C()), Z = Bu("hd.passphraseLabel"), j = Bu("hd.passphraseAgain");
    Z.input.value = s, j.input.value = c;
    for (const U of [Z, j])
      F(U.input), o.push(U.hide);
    const M = ce("p", "hd-hint"), D = () => {
      c === "" && (A = !1);
      const U = B() === "mismatch";
      M.className = `hd-hint dynamic${U ? " hd-error" : B() === "match" ? " hd-ok" : ""}`, M.setAttribute("role", U ? "alert" : "status"), j.input.setAttribute("aria-invalid", String(U)), ae(M, K());
    }, z = () => {
      A = !0, D();
    };
    return R(j.input, z, "blur"), R(j.input, (U) => {
      U.key === "Enter" && z();
    }, "keydown"), P(j.toggle, z), R(j.input, () => {
      A = !1, D();
    }, "focus"), H.body.append(ce("p", "hd-hint", "hd.passphraseBody"), Z.wrap, j.wrap, M), { wrap: H.wrap, fields: [Z, j], refresh: D };
  }, _ = () => {
    const C = b(m, x);
    ge(C.card, Ku(1)), ge(C.card, ce("p", "hd-hint", "hd.generateHint"));
    const A = E(), B = It("hd.generateCta"), K = () => {
      s = A.fields[0].input.value, c = A.fields[1].input.value, A.refresh(), B.disabled = s !== c;
    };
    A.fields.forEach((H) => R(H.input, K)), A.refresh(), B.disabled = s !== c, P(B, () => {
      if (s === c) {
        if (a.length === 0) {
          const H = new Uint8Array(16);
          try {
            crypto.getRandomValues(H), a = bE(H).split(" ");
          } finally {
            H.fill(0);
          }
        }
        l.length === 0 && (l = p8(a)), S();
      }
    }), ge(C.card, A.wrap), ge(C.card, B), ge(C.card, T());
  }, S = () => {
    const C = b(m, x);
    ge(C.card, Ku(2)), ge(C.card, ce("p", "hd-step-title", We("hd.backupTitle", { count: a.length }))), ge(C.card, ce("p", "hd-hint", "hd.backupBody"));
    const A = ce("div", "hd-backup");
    q(A);
    let B = !1;
    const K = (j) => {
      A.textContent = "";
      const M = ce("div", "hd-words-frame");
      if (M.append(qg(a, { hidden: j })), j) {
        const W = ce("div", "hd-reveal-overlay"), Y = $(We("hd.backupShow", { count: a.length }));
        Y.classList.add("hd-inline"), P(Y, () => K(!1)), W.append(Y, ce("span", "hd-reveal-note", "hd.backupScreen")), M.append(W), A.append(M);
        return;
      }
      const D = ce("div", "hd-word-tools"), z = $(B ? "hd.backupCopied" : "hd.backupCopy");
      z.classList.add("hd-inline");
      const U = y;
      P(z, () => {
        u8(a.join(" "), () => !p && U === y).then((W) => {
          !W || p || U !== y || (B = !0, ae(z, "hd.backupCopied"));
        }, () => {
        });
      });
      const N = $("hd.backupHide");
      N.classList.add("hd-inline"), P(N, () => K(!0)), D.append(z, N, ce("span", "hd-hint", "hd.backupClipboard")), A.append(M, D);
    };
    K(!0), ge(C.card, A), s && ge(C.card, Bo("warning", "hd.passphraseBackupReminder")), ge(C.card, Bo("note", "hd.backupAgentNote"));
    const H = $("hd.back");
    P(H, () => {
      u = {}, _();
    }, !0);
    const Z = It("hd.backupDone");
    P(Z, () => O(), !0), ge(C.card, Z), ge(C.card, H), ge(C.card, T());
  }, O = () => {
    const C = b(m, x);
    f = Gg(a.join(" "), s), ge(C.card, Ku(3)), ge(C.card, ce("p", "hd-step-title", "hd.checkTitle")), ge(C.card, ce("p", "hd-hint", "hd.checkBody"));
    const A = ce("div", "hd-problem"), B = It("hd.createCta");
    B.classList.add("hd-gated");
    const K = () => {
      const M = l.find((D) => u[D.position] && u[D.position] !== D.answer);
      A.textContent = "", M && A.append(Bo("error", We("hd.checkWrong", { position: M.position }), We("hd.checkWrongHint", { position: M.position }))), B.disabled = w || !Vg(l, u);
    };
    for (const M of l) {
      const D = ce("div", "hd-quiz");
      D.setAttribute("role", "radiogroup");
      const z = ce("span", "hd-field-label", We("hd.checkWord", { position: M.position }));
      z.id = `hd-quiz-${M.position}`, D.setAttribute("aria-labelledby", z.id), D.append(z);
      const U = M.options.map((N) => {
        const W = document.createElement("button");
        return W.type = "button", W.className = "hd-option", W.setAttribute("role", "radio"), W.setAttribute("aria-checked", "false"), W.textContent = N, P(W, () => {
          u = { ...u, [M.position]: N }, U.forEach((Y) => {
            const X = Y === W;
            Y.setAttribute("aria-checked", String(X)), Y.classList.remove("selected", "wrong"), X && Y.classList.add(N === M.answer ? "selected" : "wrong");
          }), K();
        }), W;
      });
      D.append(...U), q(D), ge(C.card, D);
    }
    K();
    const H = Md(), Z = $("hd.checkAgain"), j = T();
    P(Z, () => {
      u = {}, f = [], S();
    }, !0), P(B, () => {
      B.disabled || !Vg(l, u) || I(C.card, j, H, { words: a.join(" "), passphrase: s, reviewedAccounts: f });
    }), ge(C.card, A), ge(C.card, ce("p", "hd-hint", "hd.passkeyNote")), ge(C.card, H), ge(C.card, B), ge(C.card, Z), ge(C.card, j);
  }, L = () => {
    const C = b(m, x);
    ge(C.card, ce("p", "hd-hint", "hd.importHint"));
    const A = ce("label", "hd-field"), B = ce("span", "hd-field-label", "hd.importLabel"), K = Jx("textarea");
    K.rows = 3;
    const H = document.createElement("span");
    ae(H, "hd.importPlaceholder"), K.placeholder = H.textContent ?? "", K.value = d, F(K), A.append(B, K);
    const Z = ce("div", "hd-import-words"), j = ce("div", "hd-import-verdict"), M = ce("div", "hd-import-passphrase"), D = ce("div", "hd-preview");
    for (const fe of [Z, j, D]) q(fe);
    const z = Wg("hd.importPassphrase", () => "hd.importPassphraseFolded", !!s), U = Bu("hd.passphraseLabel");
    U.input.value = s, F(U.input), o.push(U.hide), z.body.append(U.wrap, ce("p", "hd-hint", "hd.importPassphraseHint")), M.append(z.wrap);
    const N = Md(), W = It("hd.importCta"), Y = T();
    W.classList.add("hd-gated");
    let X = jg(d), Q = null, de, re = 0;
    o.push(() => {
      de !== void 0 && clearTimeout(de), de = void 0, re += 1, Q = null;
    });
    const Ve = () => X.ok ? { words: hv(X.words.join(" ")), passphrase: s } : null, Lt = () => {
      j.textContent = "";
      const fe = Nf(d);
      if (Z.textContent = "", fe.length > 0 ? Z.append(qg(fe, { bad: !X.ok && X.reason === "unknown-word" ? X.position - 1 : void 0 })) : Z.append(ce("p", "hd-hint", "hd.importLocal")), X.ok)
        j.append(ce("p", "hd-hint hd-ok", We("hd.importOk", { count: X.words.length })));
      else if (X.reason === "unknown-word") {
        const Be = Bo(
          "error",
          We("hd.importUnknown", { position: X.position, word: X.word }),
          ...X.suggestions[0] ? [We("hd.importDidYouMean", { word: X.suggestions[0] })] : []
        );
        if (X.suggestions.length > 0) {
          const nt = ce("div", "hd-suggestions"), kt = X.position;
          for (const xt of X.suggestions) {
            const Ur = $(We("hd.importUse", { word: xt }));
            Ur.classList.add("hd-inline"), P(Ur, () => {
              d = Nf(d).map((rt, Yt) => Yt === kt - 1 ? xt : rt).join(" "), K.value = d, xe();
            }), nt.append(Ur);
          }
          Be.append(nt);
        }
        j.append(Be);
      } else X.reason === "checksum" ? j.append(Bo("error", We("hd.importChecksum", { count: fe.length }), "hd.importChecksumHint")) : X.reason === "count" && j.append(Bo("error", We("hd.importCount", { count: X.count })));
      M.hidden = !X.ok;
    }, Vt = () => {
      D.textContent = "";
      const fe = Ve();
      if (W.disabled = w || !Q || !fe || Q.words !== fe.words || Q.passphrase !== fe.passphrase, !Q || W.disabled) return;
      const Be = ce("div", "hd-preview-box"), nt = ce("p", "hd-preview-title");
      nt.append(ce("span", "hd-account-index", We("hd.accountIndex", { account: 0 })), ce("span", "", "hd.importPreviewTitle")), Be.append(nt, v8(Q.accounts[0]), ce("p", "hd-hint", "hd.btcTaprootInfo"), ce("p", "hd-hint", "hd.importPreviewHint")), D.append(Be);
    }, sr = () => {
      de !== void 0 && clearTimeout(de), de = void 0, Q = null, re += 1, Vt();
      const fe = Ve();
      if (!fe) return;
      const Be = re, nt = y;
      de = setTimeout(() => {
        if (de = void 0, !(p || nt !== y || Be !== re))
          try {
            const kt = Gg(fe.words, fe.passphrase);
            if (p || nt !== y || Be !== re) return;
            Q = { ...fe, accounts: kt }, Vt();
          } catch (kt) {
            v(() => i(kt));
          }
      }, k8);
    }, xe = () => {
      X = jg(d), Lt(), sr();
    };
    R(K, () => {
      d = K.value, xe();
    }), R(U.input, () => {
      s = U.input.value, sr();
    }), P(W, () => {
      const fe = Ve();
      W.disabled || !fe || !Q || Q.words !== fe.words || Q.passphrase !== fe.passphrase || I(C.card, Y, N, { words: fe.words, passphrase: fe.passphrase, reviewedAccounts: Q.accounts });
    }), xe(), ge(C.card, A), ge(C.card, Z), ge(C.card, j), ge(C.card, M), ge(C.card, D), ge(C.card, ce("p", "hd-hint", "hd.passkeyNote")), ge(C.card, N), ge(C.card, W), ge(C.card, Y);
  };
  try {
    e.mode === "create" ? _() : L();
  } catch (C) {
    v(() => i(C));
  }
}), e1 = `avibe-vault-setup:v1:${pe.buildHash}:`, _8 = `avibe-vault-setup-result:${pe.buildHash}:`, S8 = `avibe-vault-setup-error:${pe.buildHash}:`, A8 = 300 * 1e3, Hn = 300 * 1e3, Zg = 30 * 1e3, E8 = 8 * 1e3, I8 = 5 * 1e3, P8 = 1500, Ie = new O1();
let Yg = !1;
function C8(e) {
  if (typeof e != "object" || e === null) return !1;
  const t = e;
  return (t.locale === "en" || t.locale === "zh") && (t.theme === "light" || t.theme === "dark");
}
function t1(e) {
  if (!C8(e))
    throw new h("invalid_payload", "appearance must include locale and theme");
  return e;
}
function T8(e) {
  return e == null ? null : t1(e);
}
function $l(e) {
  const t = XI(e.locale);
  document.documentElement.setAttribute("data-theme", e.theme), t && eP();
}
function n1() {
  const e = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
  return { locale: Aa(), theme: e };
}
function hn(e) {
  if (typeof e != "object" || e === null)
    throw new h("invalid_payload", "request payload must be an object");
  return e;
}
function r1(e, t) {
  if (e != null) {
    if (typeof e != "string") throw new h("invalid_payload", `${t} must be a string`);
    return e;
  }
}
function Ee(e, t) {
  if (typeof e != "string" || e.length === 0)
    throw new h("invalid_payload", `${t} must be a non-empty string`);
  return e;
}
function Hh(e, t) {
  if (typeof e != "object" || e === null) throw new h("invalid_payload", `${t} must be an object`);
  return e;
}
function O8(e) {
  const t = Hh(e, "envelope");
  return {
    ciphertext: Ee(t.ciphertext, "envelope.ciphertext"),
    nonce: Ee(t.nonce, "envelope.nonce"),
    wrap_meta: Ee(t.wrap_meta, "envelope.wrap_meta")
  };
}
function R8(e) {
  const t = Hh(e, "material");
  return { name: Ee(t.name, "material.name"), envelope: O8(t.envelope) };
}
function B8(e) {
  const t = e == null ? {} : hn(e);
  return { wrapMeta: r1(t.wrapMeta, "wrapMeta") };
}
function i1(e) {
  const t = hn(e), n = !!t.existingProtectedVault;
  if (n && t.rootMetadata !== void 0)
    throw new h("invalid_payload", "vault root metadata cannot be replaced during setup");
  const r = t.registrationSurface;
  if (r !== void 0 && r !== "top-level")
    throw new h("invalid_payload", "invalid setup registration surface");
  return {
    vaultUserHandle: Ee(t.vaultUserHandle, "vaultUserHandle"),
    displayName: Ee(t.displayName, "displayName"),
    existingProtectedVault: n,
    ...r === "top-level" ? { registrationSurface: r } : {},
    authzCreationOptions: t.authzCreationOptions,
    ...t.rootMetadata !== void 0 ? { rootMetadata: t.rootMetadata } : {},
    ...t.policy !== void 0 ? { policy: Up(t.policy) } : {}
  };
}
const $u = /[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/;
function Ul(e) {
  if (e === void 0) return;
  const t = Ee(e, "preferredCredentialId");
  let n;
  try {
    n = G(t);
  } catch {
    throw new h("invalid_payload", "preferredCredentialId is invalid");
  }
  if (n.byteLength === 0 || n.byteLength > 1023)
    throw new h("invalid_payload", "preferredCredentialId is invalid");
  return t;
}
function Nh(e) {
  if (e === void 0) return;
  const t = hn(e);
  if (!t || Array.isArray(e)) throw new h("invalid_payload", "uiContext must be an object");
  for (const i of Object.keys(t))
    if (i !== "subject" && i !== "keys")
      throw new h("invalid_payload", "uiContext has unknown fields");
  let n;
  if (t.subject !== void 0 && (n = Ee(t.subject, "uiContext.subject"), n.length > 256 || $u.test(n)))
    throw new h("invalid_payload", "uiContext.subject is invalid");
  let r;
  if (t.keys !== void 0) {
    if (!Array.isArray(t.keys) || t.keys.length > 2)
      throw new h("invalid_payload", "uiContext.keys must have at most 2 entries");
    r = t.keys.map((i, o) => {
      const a = hn(i);
      if (!a || Array.isArray(i)) throw new h("invalid_payload", `uiContext.keys[${o}] must be an object`);
      for (const u of Object.keys(a))
        if (!["credentialId", "label", "providerId", "createdAt"].includes(u))
          throw new h("invalid_payload", `uiContext.keys[${o}] has unknown fields`);
      const s = a.credentialId !== void 0 ? Ul(a.credentialId) : void 0;
      let c;
      if (a.label !== void 0 && (c = Ee(a.label, `uiContext.keys[${o}].label`), c.length > 128 || $u.test(c)))
        throw new h("invalid_payload", `uiContext.keys[${o}].label is invalid`);
      let d;
      if (a.providerId !== void 0) {
        if (a.providerId !== null && !Sx(a.providerId))
          throw new h("invalid_payload", `uiContext.keys[${o}].providerId is invalid`);
        d = a.providerId;
      }
      let l;
      if (a.createdAt !== void 0 && (l = Ee(a.createdAt, `uiContext.keys[${o}].createdAt`), l.length > 64 || $u.test(l) || !Number.isFinite(Date.parse(l))))
        throw new h("invalid_payload", `uiContext.keys[${o}].createdAt is invalid`);
      return {
        ...s !== void 0 ? { credentialId: s } : {},
        ...c !== void 0 ? { label: c } : {},
        ...d !== void 0 ? { providerId: d } : {},
        ...l !== void 0 ? { createdAt: l } : {}
      };
    });
  }
  return {
    ...n !== void 0 ? { subject: n } : {},
    ...r !== void 0 ? { keys: r } : {}
  };
}
function Mh(e) {
  if (!e || typeof e != "object" || Array.isArray(e))
    return { cleanPayload: e };
  const t = e;
  if (!Object.hasOwn(t, "preferredCredentialId") && !Object.hasOwn(t, "uiContext"))
    return { cleanPayload: e };
  const n = Ul(t.preferredCredentialId), r = Nh(t.uiContext), i = {};
  for (const [o, a] of Object.entries(t))
    o === "preferredCredentialId" || o === "uiContext" || (i[o] = a);
  return {
    cleanPayload: i,
    ...n !== void 0 ? { preferredCredentialId: n } : {},
    ...r !== void 0 ? { uiContext: r } : {}
  };
}
function K8(e) {
  const t = hn(e), n = Ul(t.preferredCredentialId), r = Nh(t.uiContext);
  return {
    wrapMeta: Ee(t.wrapMeta, "wrapMeta"),
    ...t.policy !== void 0 ? { policy: Up(t.policy) } : {},
    ...n !== void 0 ? { preferredCredentialId: n } : {},
    ...r !== void 0 ? { uiContext: r } : {}
  };
}
function $8(e) {
  const t = hn(e);
  if (!Array.isArray(t.items) || t.items.length === 0)
    throw new h("invalid_payload", "approveRelease requires a non-empty items array");
  return { items: t.items.map((n) => gO(n, R8)) };
}
function U8(e) {
  const t = hn(e);
  if (t.operation !== "delete_secret") throw new h("invalid_payload", "deleteAuthzAssertion only supports delete_secret");
  return {
    challengeId: Ee(t.challengeId, "challengeId"),
    operation: "delete_secret",
    secretName: Ee(t.secretName, "secretName"),
    webauthn: t.webauthn
  };
}
function o1() {
  if (typeof crypto.randomUUID == "function") return crypto.randomUUID();
  const e = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(e, (t) => t.toString(16).padStart(2, "0")).join("");
}
async function Xg(e) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(e)));
}
function L8(e) {
  return new Promise((t, n) => {
    const r = () => {
      n(Fe(e));
    };
    if (e.aborted) {
      r();
      return;
    }
    e.addEventListener("abort", r, { once: !0 });
  });
}
function z8(e) {
  for (const t of e)
    if (t.aborted) return Fe(t);
  return new Error("operation-superseded");
}
function On(e) {
  const t = new AbortController(), n = [], r = (i) => {
    t.signal.aborted || t.abort(Fe(i));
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
async function Jg(e) {
  const t = On(e.abortSignals);
  try {
    await Promise.race([
      FI(ui(e.wrapMeta), Je(), e.challenge, t.signal).catch((n) => {
        throw t.signal.aborted ? z8(e.abortSignals) : n;
      }),
      ...e.abortSignals.map((n) => L8(n))
    ]);
  } finally {
    t.cleanup();
  }
}
function Ll(e, t) {
  return t ? {
    ...e,
    ...t.copyIndex !== void 0 ? { copyIndex: t.copyIndex } : {},
    ...t.rootSha256 !== void 0 ? { rootSha256: t.rootSha256 } : {},
    ...t.rootUnlockProof !== void 0 ? { rootUnlockProof: t.rootUnlockProof } : {},
    ...t.driftedCopyIndices && t.driftedCopyIndices.length > 0 ? { driftedCopyIndices: t.driftedCopyIndices } : {},
    ...t.driftedDiagnostics && t.driftedDiagnostics.length > 0 ? { driftedDiagnostics: t.driftedDiagnostics } : {}
  } : e;
}
async function zl(e) {
  let t;
  return await Ct(async (n) => {
    const r = async (a, s) => {
      const c = On([n, ...e.abortSignal ? [e.abortSignal] : []]);
      try {
        const d = await yn(
          {
            prompt: Qg(e),
            wrapMeta: e.wrapMeta,
            passkey: e.passkey,
            ...e.preferredCredentialId !== void 0 ? { preferredCredentialId: e.preferredCredentialId } : {},
            ...e.uiContext !== void 0 ? { uiContext: e.uiContext } : {}
          },
          c.signal,
          a,
          { onKeepOpen: e.keepOpen, knownTarget: s }
        );
        if (e.passkey === "unlock") {
          if (d.kind !== "unlock") throw new Error("authorization unlock result is missing");
          const l = await Fs({
            wrapMeta: e.wrapMeta,
            currentRpId: Je(),
            assertion: {
              prfOutput: G(d.prfOutput),
              prfSalt: G(d.prfSalt),
              ...d.credentialId ? { credentialId: d.credentialId } : {},
              ...d.uv !== void 0 ? { uv: d.uv } : {},
              ...d.authFlags ? { authFlags: d.authFlags } : {}
            },
            abortSignal: c.signal,
            ...e.policy ? { policy: e.policy } : {},
            ...e.onUnlocked ? { onCommitted: e.onUnlocked } : {}
          });
          t = {
            copyIndex: l.copyIndex,
            ...l.rootSha256 !== void 0 ? { rootSha256: l.rootSha256 } : {},
            ...l.rootUnlockProof !== void 0 ? { rootUnlockProof: l.rootUnlockProof } : {},
            ...d.driftedCopyIndices && d.driftedCopyIndices.length > 0 ? { driftedCopyIndices: d.driftedCopyIndices } : {},
            ...d.driftedDiagnostics && d.driftedDiagnostics.length > 0 ? { driftedDiagnostics: d.driftedDiagnostics } : {}
          };
        } else if (d.kind !== "confirmed")
          throw new Error("authorization result is invalid");
      } finally {
        c.cleanup();
      }
    }, i = e.keptWindow;
    if (i?.isOpen())
      try {
        await r(i.id, i.target);
        return;
      } catch (a) {
        if (!Fh(a)) throw a;
      }
    const o = e.authorizationWindow?.();
    if (o) {
      await r(o);
      return;
    }
    await Ze(Cf(Qg(e), "common.continue"), n, void 0, r);
  }), t ?? {};
}
function Qg(e) {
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
function H8(e) {
  if ("kind" in e && e.kind === "protected-display")
    return {
      ...e,
      rows: e.rows.map(({ copyChallenge: n, ...r }) => ({ ...r, ...n ? { copyChallenge: ee(n) } : {} }))
    };
  if ("kind" in e) return e;
  const t = aO(e.prompt);
  return Mk(t), { ...e, prompt: t };
}
function N8(e) {
  const t = hn(e);
  if (!t) throw new h("invalid_payload", "authorization request must be an object");
  if (t.kind === "protected-hd-wallet") return o8(t);
  if (t.kind === "protected-display") {
    for (const o of Object.keys(t))
      if (!["kind", "name", "rows", "wrapMeta", "notAfter"].includes(o)) throw new h("invalid_payload", "display request has unknown fields");
    if (!Array.isArray(t.rows) || t.rows.length < 1 || t.rows.length > Hf)
      throw new h("invalid_payload", "display rows are invalid");
    if (t.notAfter !== void 0 && (typeof t.notAfter != "number" || !Number.isFinite(t.notAfter)))
      throw new h("invalid_payload", "display notAfter is invalid");
    return {
      kind: "protected-display",
      name: Ee(t.name, "name"),
      wrapMeta: Ee(t.wrapMeta, "wrapMeta"),
      ...t.notAfter !== void 0 ? { notAfter: t.notAfter } : {},
      rows: t.rows.map((o) => {
        const a = Hh(o, "row");
        for (const s of Object.keys(a))
          if (!["label", "value", "fieldType", "copyChallenge"].includes(s)) throw new h("invalid_payload", "display row has unknown fields");
        if (typeof a.value != "string") throw new h("invalid_payload", "display value must be a string");
        if (a.fieldType !== void 0 && a.fieldType !== "secret" && a.fieldType !== "totp")
          throw new h("invalid_payload", "display fieldType must be secret or totp");
        return {
          ...a.label !== void 0 ? { label: Ee(a.label, "row.label") } : {},
          value: a.value,
          ...a.fieldType !== void 0 ? { fieldType: a.fieldType } : {},
          ...a.copyChallenge !== void 0 ? { copyChallenge: G(Ee(a.copyChallenge, "row.copyChallenge")) } : {}
        };
      })
    };
  }
  if (t.kind === "signing-policy-downgrade") {
    const o = Object.hasOwn(t, "prfProbe") ? ["kind", "context", "prfProbe"] : ["kind", "context"];
    if (Object.keys(t).length !== o.length || !o.every((s) => Object.hasOwn(t, s)))
      throw new h("invalid_payload", "policy authorization request has unknown fields");
    const a = gx(t.context, {
      origin: window.location.origin,
      hostname: window.location.hostname
    });
    return {
      kind: "signing-policy-downgrade",
      context: a,
      ...Object.hasOwn(t, "prfProbe") ? { prfProbe: Od(t.prfProbe, a.factors.map((s) => s.credentialId)) } : {}
    };
  }
  if (t.kind === "standard-reveal") {
    const o = Object.hasOwn(t, "prfProbe") ? ["kind", "context", "prfProbe"] : ["kind", "context"];
    if (Object.keys(t).length !== o.length || !o.every((s) => Object.hasOwn(t, s)))
      throw new h("invalid_payload", "standard reveal authorization request has unknown fields");
    const a = bx(t.context, {
      origin: window.location.origin,
      hostname: window.location.hostname
    });
    return {
      kind: "standard-reveal",
      context: a,
      ...Object.hasOwn(t, "prfProbe") ? { prfProbe: Od(t.prfProbe, a.factors.map((s) => s.credentialId)) } : {}
    };
  }
  if (t.kind === "standard-upgrade") {
    const o = Object.hasOwn(t, "prfUnlock") ? ["kind", "context", "prfUnlock"] : ["kind", "context"];
    if (Object.keys(t).length !== o.length || !o.every((a) => Object.hasOwn(t, a)))
      throw new h("invalid_payload", "standard upgrade authorization request has unknown fields");
    return {
      kind: "standard-upgrade",
      context: xx(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      }),
      ...Object.hasOwn(t, "prfUnlock") ? { prfUnlock: Bg(t.prfUnlock) } : {}
    };
  }
  if (t.kind === "standard-upgrade-key") {
    const o = Object.hasOwn(t, "prfUnlock") ? ["kind", "context", "prfUnlock"] : ["kind", "context"];
    if (Object.keys(t).length !== o.length || !o.every((a) => Object.hasOwn(t, a)))
      throw new h("invalid_payload", "standard upgrade key authorization request has unknown fields");
    return {
      kind: "standard-upgrade-key",
      context: x0(t.context, {
        origin: window.location.origin,
        hostname: window.location.hostname
      }),
      ...Object.hasOwn(t, "prfUnlock") ? { prfUnlock: Bg(t.prfUnlock) } : {}
    };
  }
  if (t.kind === "standard-upgrade-key-verify") {
    if (Object.keys(t).length !== 3 || !Object.hasOwn(t, "context") || !Object.hasOwn(t, "stagedEnvelope"))
      throw new h("invalid_payload", "standard upgrade key verify request has unknown fields");
    const o = _0(
      { context: t.context, stagedEnvelope: t.stagedEnvelope },
      { origin: window.location.origin, hostname: window.location.hostname }
    );
    return {
      kind: "standard-upgrade-key-verify",
      context: o.context,
      stagedEnvelope: o.stagedEnvelope
    };
  }
  if (t.kind === "passkey-rotate-authorize") {
    const o = ["keepOpen", "existingProviderId", "uiContext", "twoKey"], a = ["kind", "context", "wrapMeta"];
    if (!a.every((c) => Object.hasOwn(t, c)) || Object.keys(t).some((c) => !a.includes(c) && !o.includes(c)))
      throw new h("invalid_payload", "passkey rotate authorize request has unknown fields");
    if (t.keepOpen !== void 0 && t.keepOpen !== !0)
      throw new h("invalid_payload", "passkey rotate keepOpen is invalid");
    if (t.twoKey !== void 0 && t.twoKey !== !0)
      throw new h("invalid_payload", "passkey rotate twoKey is invalid");
    const s = Kh(
      {
        context: t.context,
        wrapMeta: t.wrapMeta,
        ...Object.hasOwn(t, "existingProviderId") ? { existingProviderId: t.existingProviderId } : {},
        ...Object.hasOwn(t, "uiContext") ? { uiContext: t.uiContext } : {}
      },
      { origin: window.location.origin, hostname: window.location.hostname }
    );
    return {
      kind: "passkey-rotate-authorize",
      context: s.context,
      wrapMeta: s.wrapMeta,
      ...s.existingProviderId !== void 0 ? { existingProviderId: s.existingProviderId } : {},
      ...s.uiContext ? { uiContext: s.uiContext } : {},
      ...t.twoKey === !0 ? { twoKey: !0 } : {},
      ...t.keepOpen === !0 ? { keepOpen: !0 } : {}
    };
  }
  if (t.kind === "passkey-rotate-create") {
    const o = ["kind", "rotationId", "vaultHost", "vaultUserHandle", "authzRegistrationOptions", "expiresAtMs"], a = ["prfSalt", "mode", "twoKey", "existingProviderId", "uiContext", "rejectedCredentialIds", "retriesRemaining", "interactiveStep2"];
    if (!o.every((f) => Object.hasOwn(t, f)) || Object.keys(t).some((f) => !o.includes(f) && !a.includes(f)))
      throw new h("invalid_payload", "passkey rotate create request has unknown fields");
    const s = Ee(t.vaultHost, "vaultHost");
    if (s.length > 256 || /[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/.test(s))
      throw new h("invalid_payload", "vaultHost is invalid");
    if (typeof t.expiresAtMs != "number" || !Number.isFinite(t.expiresAtMs))
      throw new h("invalid_payload", "expiresAtMs is invalid");
    if (t.expiresAtMs <= Date.now())
      throw new h("context_expired", "passkey rotation expired", !0);
    if (t.mode !== void 0 && t.mode !== "add" && t.mode !== "replace")
      throw new h("invalid_payload", "passkey rotate mode is invalid");
    if (t.twoKey !== void 0 && t.twoKey !== !0)
      throw new h("invalid_payload", "passkey rotate twoKey is invalid");
    if (t.interactiveStep2 !== void 0 && t.interactiveStep2 !== !0)
      throw new h("invalid_payload", "passkey rotate interactiveStep2 is invalid");
    let c;
    if (Object.hasOwn(t, "retriesRemaining")) {
      if (typeof t.retriesRemaining != "number" || !Number.isInteger(t.retriesRemaining) || t.retriesRemaining < 0 || t.retriesRemaining > Jn)
        throw new h("invalid_payload", "retriesRemaining is invalid");
      c = t.retriesRemaining;
    }
    let d;
    if (Object.hasOwn(t, "prfSalt")) {
      d = Ee(t.prfSalt, "prfSalt");
      let f;
      try {
        f = G(d);
      } catch {
        throw new h("invalid_payload", "prfSalt is invalid");
      }
      if (f.byteLength !== 32 || ee(f) !== d)
        throw new h("invalid_payload", "prfSalt must be 32 canonical base64 bytes");
    }
    let l;
    if (Object.hasOwn(t, "rejectedCredentialIds")) {
      if (!Array.isArray(t.rejectedCredentialIds) || t.rejectedCredentialIds.length > 10)
        throw new h("invalid_payload", "rejectedCredentialIds is invalid");
      l = t.rejectedCredentialIds.map((f) => {
        const p = Ee(f, "rejectedCredentialId"), w = G(p);
        if (w.byteLength === 0 || w.byteLength > 1023 || ee(w) !== p)
          throw new h("invalid_payload", "rejectedCredentialId is invalid");
        return p;
      });
    }
    const u = zx({
      rotationId: t.rotationId,
      serverNonce: "0".repeat(32),
      vaultUserHandle: t.vaultUserHandle,
      authzRegistrationOptions: t.authzRegistrationOptions,
      ...Object.hasOwn(t, "existingProviderId") ? { existingProviderId: t.existingProviderId } : {},
      ...Object.hasOwn(t, "uiContext") ? { uiContext: t.uiContext } : {}
    });
    try {
      Mp({
        rpId: Je(),
        vaultUserHandle: u.vaultUserHandle,
        displayName: "Avibe Vault",
        authzCreationOptions: u.authzRegistrationOptions
      });
    } catch {
      throw new h("invalid_payload", "passkey rotation registration options are invalid");
    }
    return {
      kind: "passkey-rotate-create",
      rotationId: u.rotationId,
      ...t.mode !== void 0 ? { mode: t.mode } : {},
      ...t.twoKey === !0 ? { twoKey: !0 } : {},
      ...u.existingProviderId !== void 0 ? { existingProviderId: u.existingProviderId } : {},
      ...u.uiContext ? { uiContext: u.uiContext } : {},
      vaultHost: s,
      vaultUserHandle: u.vaultUserHandle,
      authzRegistrationOptions: u.authzRegistrationOptions,
      expiresAtMs: t.expiresAtMs,
      ...d !== void 0 ? { prfSalt: d } : {},
      ...l !== void 0 ? { rejectedCredentialIds: l } : {},
      ...c !== void 0 ? { retriesRemaining: c } : {},
      ...t.interactiveStep2 === !0 ? { interactiveStep2: !0 } : {}
    };
  }
  if (t.kind === "passkey-rotate-verify") {
    const o = ["kind", "context", "stagedNewWrapMeta", "sampleRecord"], a = ["uiContext"];
    if (!o.every((c) => Object.hasOwn(t, c)) || Object.keys(t).some((c) => !o.includes(c) && !a.includes(c)))
      throw new h("invalid_payload", "passkey rotate verify request has unknown fields");
    const s = $h(
      {
        context: t.context,
        stagedNewWrapMeta: t.stagedNewWrapMeta,
        sampleRecord: t.sampleRecord,
        ...Object.hasOwn(t, "uiContext") ? { uiContext: t.uiContext } : {}
      },
      { origin: window.location.origin, hostname: window.location.hostname }
    );
    return {
      kind: "passkey-rotate-verify",
      context: s.context,
      stagedNewWrapMeta: s.stagedNewWrapMeta,
      sampleRecord: s.sampleRecord,
      ...s.uiContext ? { uiContext: s.uiContext } : {}
    };
  }
  if (t.kind !== void 0) throw new h("invalid_payload", "authorization request kind is invalid");
  for (const o of Object.keys(t))
    if (!["prompt", "wrapMeta", "passkey", "keepOpen", "preferredCredentialId", "uiContext"].includes(o))
      throw new h("invalid_payload", "authorization request has unknown fields");
  const n = t.passkey;
  if (n !== "none" && n !== "unlock" && n !== "uv")
    throw new h("invalid_payload", "authorization passkey requirement is invalid");
  if (t.keepOpen !== void 0 && t.keepOpen !== !0) throw new h("invalid_payload", "authorization keepOpen is invalid");
  const r = Ul(t.preferredCredentialId), i = Nh(t.uiContext);
  return Mk(t.prompt), {
    prompt: dO(t.prompt),
    wrapMeta: Ee(t.wrapMeta, "wrapMeta"),
    passkey: n,
    ...t.keepOpen === !0 ? { keepOpen: !0 } : {},
    ...r !== void 0 ? { preferredCredentialId: r } : {},
    ...i !== void 0 ? { uiContext: i } : {}
  };
}
function M8(e) {
  return fm("authorize", e, n1());
}
function ga(e) {
  return Array.from(e.entries()).sort((t, n) => t[0] - n[0]).map(([, t]) => t);
}
function Dh(e) {
  return kr(e) ? !0 : e instanceof h ? [
    "authorization_cancelled",
    "authorization_window_closed",
    "authorization_window_timeout",
    "operation_cancelled"
  ].includes(e.code) : e instanceof Error && [
    "operation-cancelled",
    "operation-superseded",
    "passkey-cancelled",
    "vault-operation-aborted",
    "AbortError"
  ].includes(e.message);
}
function D8(e) {
  if (e === void 0) return;
  if (!Array.isArray(e) || e.length > 16)
    throw new h("authorization_result_invalid", "authorization result driftedDiagnostics is invalid");
  const t = /* @__PURE__ */ new Map(), n = [];
  for (const i of e) {
    const o = io(i);
    if (!o)
      throw new h("authorization_result_invalid", "authorization result driftedDiagnostics is invalid");
    o.copy_index !== void 0 ? t.set(o.copy_index, o) : n.push(o);
  }
  const r = [...ga(t), ...n];
  return r.length > 0 ? r : void 0;
}
function em(e) {
  if (e.kind !== "unlock" || !Object.hasOwn(e, "prfOutput") || !Object.hasOwn(e, "prfSalt") || Object.keys(e).some((i) => !["kind", "prfOutput", "prfSalt", "credentialId", "uv", "authFlags", "driftedCopyIndices", "driftedDiagnostics"].includes(i)))
    throw new h("authorization_result_invalid", "authorization result kind is invalid");
  if (e.uv !== void 0 && typeof e.uv != "boolean")
    throw new h("authorization_result_invalid", "authorization result uv is invalid");
  let t;
  if (e.driftedCopyIndices !== void 0) {
    if (!Array.isArray(e.driftedCopyIndices) || e.driftedCopyIndices.length > 16)
      throw new h("authorization_result_invalid", "authorization result driftedCopyIndices is invalid");
    const i = /* @__PURE__ */ new Set();
    for (const o of e.driftedCopyIndices) {
      if (typeof o != "number" || !Number.isInteger(o) || o < 0 || o >= 16)
        throw new h("authorization_result_invalid", "authorization result driftedCopyIndices is invalid");
      i.add(o);
    }
    t = Array.from(i).sort((o, a) => o - a);
  }
  const n = D8(e.driftedDiagnostics), r = um(e.authFlags);
  return {
    kind: "unlock",
    prfOutput: Ee(e.prfOutput, "result.prfOutput"),
    prfSalt: Ee(e.prfSalt, "result.prfSalt"),
    ...e.credentialId !== void 0 ? { credentialId: Ee(e.credentialId, "result.credentialId") } : {},
    ...e.uv !== void 0 ? { uv: e.uv } : {},
    ...r ? { authFlags: r } : {},
    ...t && t.length > 0 ? { driftedCopyIndices: t } : {},
    ...n && n.length > 0 ? { driftedDiagnostics: n } : {}
  };
}
function F8(e, t) {
  const n = hn(e);
  if (!n) throw new h("authorization_result_invalid", "authorization result is invalid");
  if ("kind" in t) {
    if (t.kind === "protected-hd-wallet") return el(n, t);
    if (t.kind === "protected-display") {
      if (n.kind !== "displayed" || Object.keys(n).length !== 1) throw new h("authorization_result_invalid", "display result is invalid");
      return { kind: "displayed" };
    }
    if (t.kind === "signing-policy-downgrade" || t.kind === "standard-reveal") {
      if (t.prfProbe) {
        if (n.kind !== "assertion" || !Object.hasOwn(n, "assertion") || !Object.hasOwn(n, "prfProbe") || Object.keys(n).length !== 3)
          throw new h("authorization_result_invalid", "authorization result kind is invalid");
        return {
          kind: "assertion",
          assertion: n.assertion,
          prfProbe: DI(n.prfProbe)
        };
      }
      if (n.kind !== "assertion" || !Object.hasOwn(n, "assertion") || Object.keys(n).length !== 2)
        throw new h("authorization_result_invalid", "authorization result kind is invalid");
      return { kind: "assertion", assertion: n.assertion };
    }
    if (t.kind === "standard-upgrade" || t.kind === "standard-upgrade-key") {
      if (t.prfUnlock) {
        if (n.kind !== "standard-upgrade-unlock" || !Object.hasOwn(n, "assertion") || !Object.hasOwn(n, "prfOutput") || !Object.hasOwn(n, "prfSalt") || Object.keys(n).length !== 4)
          throw new h("authorization_result_invalid", "authorization result kind is invalid");
        return {
          kind: "standard-upgrade-unlock",
          assertion: n.assertion,
          prfOutput: Ee(n.prfOutput, "result.prfOutput"),
          prfSalt: Ee(n.prfSalt, "result.prfSalt")
        };
      }
      if (n.kind !== "assertion" || !Object.hasOwn(n, "assertion") || Object.keys(n).length !== 2)
        throw new h("authorization_result_invalid", "authorization result kind is invalid");
      return { kind: "assertion", assertion: n.assertion };
    }
    if (t.kind === "standard-upgrade-key-verify") return em(n);
    if (t.kind === "passkey-rotate-authorize" || t.kind === "passkey-rotate-verify") {
      if (n.kind !== "passkey-rotate-unlock" || !Object.hasOwn(n, "assertion") || !Object.hasOwn(n, "prfOutput") || !Object.hasOwn(n, "prfSalt") || Object.keys(n).length !== 4)
        throw new h("authorization_result_invalid", "authorization result kind is invalid");
      return {
        kind: "passkey-rotate-unlock",
        assertion: n.assertion,
        prfOutput: Ee(n.prfOutput, "result.prfOutput"),
        prfSalt: Ee(n.prfSalt, "result.prfSalt")
      };
    }
    if (t.kind === "passkey-rotate-create") {
      if (n.kind !== "passkey-rotate-created" || !Object.hasOwn(n, "credentialId") || !Object.hasOwn(n, "registration") || !Object.hasOwn(n, "prfOutput") || !Object.hasOwn(n, "prfSalt") || Object.keys(n).length !== 5 || typeof n.registration != "object" || n.registration === null)
        throw new h("authorization_result_invalid", "authorization result kind is invalid");
      const r = n.prfOutput instanceof Uint8Array ? n.prfOutput : Ee(n.prfOutput, "result.prfOutput"), i = n.prfSalt instanceof Uint8Array ? n.prfSalt : Ee(n.prfSalt, "result.prfSalt");
      return {
        kind: "passkey-rotate-created",
        credentialId: Ee(n.credentialId, "result.credentialId"),
        registration: n.registration,
        prfOutput: r,
        prfSalt: i
      };
    }
    throw new h("authorization_result_invalid", "authorization request kind is invalid");
  }
  return n.kind === "confirmed" ? { kind: "confirmed" } : em(n);
}
function yn(e, t, n, r = {}) {
  const { onKeepOpen: i, onExpiredWindow: o, knownTarget: a, onPosted: s, onStep2Message: c } = r;
  Wa(t);
  const d = !!i && (!("kind" in e) || e.kind === "passkey-rotate-authorize"), l = "kind" in e && e.kind === "protected-hd-wallet" ? e : void 0, u = "kind" in e && e.kind === "standard-reveal" ? e : void 0, f = "kind" in e && e.kind === "standard-upgrade" ? e : void 0, p = "kind" in e && e.kind === "standard-upgrade-key" ? e : void 0, w = "kind" in e && e.kind === "standard-upgrade-key-verify" ? e : void 0, y = "kind" in e && e.kind === "passkey-rotate-authorize" ? e : void 0, g = "kind" in e && e.kind === "passkey-rotate-create" ? e : void 0, b = "kind" in e && e.kind === "passkey-rotate-verify" ? e : void 0;
  if (l && fo(l), u && Yn(u.context), f && Pn(f.context), p && ht(p.context.expiresAt), w && ht(w.context.expiresAt, Date.now(), 33e4), y && Zt(y.context.expiresAt), g && (!Number.isFinite(g.expiresAtMs) || g.expiresAtMs <= Date.now()))
    throw new h("context_expired", "passkey rotation expired", !0);
  b && Zt(b.context.expiresAt);
  const v = n ?? o1(), k = `avibe-vault-authorization-${v}`;
  return new Promise((m, x) => {
    let P = null, R = !1, $ = null, T = null, F = null, q = null, I = !1, E;
    const _ = /* @__PURE__ */ new Set(), S = /* @__PURE__ */ new Map(), O = [], L = (D) => {
      const z = Array.from(_).sort((N, W) => N - W), U = [
        ...ga(S),
        ...O
      ];
      return new h(
        "passkey_prf_mismatch",
        void 0,
        !1,
        D ?? E,
        {
          ...z.length > 0 ? { driftedCopyIndices: z } : {},
          ...U.length > 0 ? { driftedDiagnostics: U } : {}
        }
      );
    }, C = (D) => {
      if (I && Dh(D)) {
        x(L());
        return;
      }
      if (I && D instanceof h && D.code === "passkey_prf_mismatch" && !D.driftedCopyIndices) {
        x(L(D.diagnostics));
        return;
      }
      x(D);
    }, A = (D) => {
      const z = !!(g && g.interactiveStep2), U = !!(b && b.context.mode !== void 0);
      if (!((z || U) && P && !P.closed)) return !1;
      const N = z ? g.mode ?? "replace" : b.context.mode, W = U ? !0 : D;
      try {
        P.postMessage(
          {
            type: "passkey-rotate-step2-expired",
            build: pe,
            id: v,
            outcome: "unknown",
            flow: N
          },
          window.location.origin
        );
      } catch {
      }
      const Y = P, X = {
        id: v,
        target: Y,
        isOpen: () => !Y.closed,
        dismiss: () => {
          try {
            Y.closed || Y.postMessage(
              { type: "authorization-dismiss", build: pe, id: v },
              window.location.origin
            );
          } catch {
          }
        }
      };
      return M(() => {
        o?.(X), x(
          new h(
            "passkey_rotate_expired",
            "passkey rotation expired",
            !0,
            void 0,
            typeof W == "boolean" ? { madePasskey: W } : void 0
          )
        );
      }, !0), !0;
    }, B = () => {
      const D = Fe(t);
      D instanceof h && (D.code === "passkey_rotate_expired" || D.code === "context_expired") && A(D.madePasskey) || M(() => C(D));
    }, K = () => M(() => C(new h("authorization_cancelled", "requesting sandbox was unloaded", !0))), H = () => new h("authorization_window_closed", "authorization window was closed", !0), Z = (D) => {
      P = D, T = setInterval(() => {
        !D.closed || F || (F = setTimeout(() => M(() => C(H())), 2500));
      }, 500);
    }, j = (D) => {
      if (D.origin !== window.location.origin) return;
      const z = D.data;
      if (!(!z || z.id !== v || !di(z.build)) && (!P && n && z.type === "authorization-ready" && D.source && (q && clearTimeout(q), q = null, Z(D.source)), D.source === P)) {
        if (z.type === "authorization-ready") {
          q && clearTimeout(q), q = null;
          try {
            const U = d && (!("kind" in e) || e.kind === "passkey-rotate-authorize") ? { ...e, keepOpen: !0 } : e;
            P?.postMessage(
              {
                type: "authorization-request",
                build: pe,
                id: v,
                request: H8(U)
              },
              window.location.origin
            ), s?.();
          } catch (U) {
            M(() => x(U));
          }
        } else if (z.type === "authorization-approved")
          try {
            const U = F8(z.result, e);
            if (d && i) {
              const N = P, W = {
                id: v,
                target: N,
                isOpen: () => !N.closed,
                dismiss: () => {
                  try {
                    N.closed || N.postMessage({ type: "authorization-dismiss", build: pe, id: v }, window.location.origin);
                  } catch {
                  }
                }
              };
              M(() => {
                i(W), m(U);
              }, !0);
            } else M(() => m(U));
          } catch (U) {
            M(() => x(U));
          }
        else if (z.type === "authorization-unlock-mismatch") {
          if (!("kind" in e) && e.passkey === "unlock") {
            I = !0;
            const U = io(z.diagnostics);
            E = U;
            const N = U?.copy_index ?? (typeof z.copyIndex == "number" && Number.isInteger(z.copyIndex) && z.copyIndex >= 0 && z.copyIndex < 16 ? z.copyIndex : void 0);
            N !== void 0 ? (_.add(N), U && S.set(N, U)) : U && O.push(U);
          }
        } else if (z.type === "authorization-error") {
          if (z.code === "passkey_rotate_expired" && P && !P.closed && (g && g.interactiveStep2 || b && b.context.mode !== void 0)) {
            const N = P, W = {
              id: v,
              target: N,
              isOpen: () => !N.closed,
              dismiss: () => {
                try {
                  N.closed || N.postMessage(
                    { type: "authorization-dismiss", build: pe, id: v },
                    window.location.origin
                  );
                } catch {
                }
              }
            };
            M(() => {
              o?.(W), x(
                new h(
                  "passkey_rotate_expired",
                  z.message,
                  !!z.retryable,
                  z.diagnostics,
                  typeof z.madePasskey == "boolean" ? { madePasskey: z.madePasskey } : void 0
                )
              );
            }, !0);
            return;
          }
          M(
            () => C(
              new h(
                z.code,
                z.message,
                !!z.retryable,
                z.diagnostics,
                {
                  ...typeof z.madePasskey == "boolean" ? { madePasskey: z.madePasskey } : {},
                  ...z.driftedCopyIndices ? { driftedCopyIndices: z.driftedCopyIndices } : {},
                  ...z.driftedDiagnostics ? { driftedDiagnostics: z.driftedDiagnostics } : {}
                }
              )
            )
          );
        } else if (z.type === "passkey-rotate-step2-created-notice" || z.type === "passkey-rotate-step2-attempt" || z.type === "passkey-rotate-step2-error" || z.type === "passkey-rotate-step2-confirm-legacy-apple" || z.type === "passkey-rotate-step2-revoke") {
          if (!c) {
            z.type === "passkey-rotate-step2-attempt" && (z.prfOutput instanceof Uint8Array && z.prfOutput.fill(0), z.prfSalt instanceof Uint8Array && z.prfSalt.fill(0));
            return;
          }
          const U = () => {
            if (!P) return;
            const N = P;
            return {
              id: v,
              target: N,
              isOpen: () => !N.closed,
              dismiss: () => {
                try {
                  N.closed || N.postMessage(
                    { type: "authorization-dismiss", build: pe, id: v },
                    window.location.origin
                  );
                } catch {
                }
              }
            };
          };
          c(z, {
            post: (N) => {
              try {
                P && !P.closed && P.postMessage({ ...N, build: pe }, window.location.origin);
              } catch {
              }
            },
            resolve: (N, W = !1) => {
              const Y = W ? U() : void 0;
              M(() => {
                Y && i && i(Y), m(N);
              }, W);
            },
            reject: (N, W = !1) => {
              const Y = W ? U() : void 0;
              M(() => {
                Y && o && o(Y), x(N);
              }, W);
            },
            getHandle: U
          });
        }
      }
    }, M = (D, z = !1) => {
      if (!R) {
        R = !0, $ && clearTimeout($), T && clearInterval(T), F && clearTimeout(F), q && clearTimeout(q), window.removeEventListener("message", j), window.removeEventListener("pagehide", K), t?.removeEventListener("abort", B);
        try {
          !z && P && !P.closed && P.close();
        } catch {
        }
        D();
      }
    };
    if (window.addEventListener("message", j), window.addEventListener("pagehide", K, { once: !0 }), n && a) {
      if (a.closed) {
        M(() => x(H()));
        return;
      }
      Z(a), q = setTimeout(() => M(() => x(H())), Zg);
    } else if (n)
      q = setTimeout(() => M(() => x(H())), Zg);
    else {
      const D = window.open(M8(v), k, "popup,width=520,height=760");
      if (!D) {
        M(() => x(new h("authorization_popup_blocked", "authorization window was blocked", !0)));
        return;
      }
      D.focus(), Z(D);
    }
    if ($ = setTimeout(
      () => {
        A() || M(
          () => C(new h("authorization_window_timeout", "authorization window timed out", !0))
        );
      },
      l ? fo(l) : u ? Math.min(Hn, Yn(u.context)) : f ? Math.min(Hn, Pn(f.context)) : p ? Math.min(Hn, ht(p.context.expiresAt)) : w ? Math.min(Hn, ht(w.context.expiresAt, Date.now(), 33e4)) : y ? Math.min(Hn, Zt(y.context.expiresAt)) : g ? Math.min(Hn, Math.max(1, g.expiresAtMs - Date.now())) : b ? Math.min(Hn, Zt(b.context.expiresAt)) : Hn
    ), t) {
      if (t.aborted) {
        B();
        return;
      }
      t.addEventListener("abort", B, { once: !0 });
    }
  });
}
function j8(e) {
  return e === 0 ? "context.oneTime" : e % 60 === 0 ? We("context.minutes", { count: e / 60 }) : We("context.seconds", { count: e });
}
function $s(e, t, n = "access") {
  const r = [];
  e.sessionLabel && r.push({ label: "context.session", value: Re(e.sessionLabel) }), e.command && r.push({ label: "context.command", value: Re(e.command), variant: "command" }), e.egress && r.push({ label: n === "sign" ? "context.signReturns" : "context.egress", value: Re(e.egress) });
  const i = [
    ...e.source?.env?.map((o) => Re(`${ne(n === "sign" ? "context.sourceRequestedName" : "context.sourceEnv")}: ${o}`)) ?? [],
    ...e.source?.tags?.map((o) => Re(`${ne("context.sourceTag")}: ${o}`)) ?? [],
    ...e.source?.skills?.map((o) => Re(`${ne("context.sourceSkill")}: ${o}`)) ?? []
  ];
  return i.length > 0 && r.push({ label: "context.source", values: i, variant: "chips" }), t?.agentFingerprint && r.push({ label: "context.agent", value: Re(t.agentFingerprint), variant: "mono" }), t?.grantId && r.push({ label: "context.grant", value: Re(t.grantId), variant: "mono" }), e.grantTtlSeconds !== void 0 && r.push({ label: "context.agentAccess", value: j8(e.grantTtlSeconds) }), r.push({
    label: "context.secrets",
    values: e.secrets.map(
      (o) => Re(`${o.name} · ${ne(o.kind === "static" ? "context.kindStatic" : "context.kindKeypair")}`)
    ),
    variant: "chips",
    tone: "warning"
  }), { rows: r };
}
function Fh(e) {
  return e instanceof h && e.code === "authorization_window_closed";
}
async function V8(e, t, n, r) {
  let i = !1;
  const o = () => {
    i = !0, r();
  }, a = (s) => i && (s instanceof h && (s.code === "authorization_window_closed" || s.code === "authorization_window_timeout") || s instanceof Error && s.message === "operation-superseded");
  if (!(t?.isOpen() && await Ct(async (c) => {
    const d = On([c, n]);
    try {
      return await yn(e, d.signal, t.id, { knownTarget: t.target, onPosted: o }), !0;
    } catch (l) {
      if (a(l)) return !0;
      if (i || !Fh(l)) throw l;
      return !1;
    } finally {
      d.cleanup();
    }
  })))
    try {
      await Ct(async (s) => {
        const c = On([s, n]);
        try {
          await Ze(
            { title: "reveal.openWindowTitle", subtitle: Re(e.name), body: e.rows.length === 1 ? "reveal.openWindowBodyOne" : "reveal.openWindowBody", confirmLabel: "reveal.openWindow" },
            c.signal,
            void 0,
            async () => {
              try {
                await yn(e, c.signal, void 0, { onPosted: o });
              } catch (d) {
                if (!a(d)) throw d;
              }
            }
          );
        } finally {
          c.cleanup();
        }
      });
    } catch (s) {
      if (!a(s)) throw s;
    }
}
function W8(e) {
  return e instanceof Error && e.message === "vault-locked";
}
function q8(e) {
  return e instanceof Error && e.message === "vault-operation-aborted";
}
function a1(e, t) {
  return W8(e) ? !0 : q8(e) && pn(t).state === "locked";
}
async function G8(e, t = vt(), n) {
  await mf({ wrapMeta: e, currentRpId: Je(), policy: t, abortSignal: n });
}
async function Z8(e, t = vt()) {
  await Ct((n) => G8(e, t, n));
}
async function jh(e) {
  let t;
  try {
    return await zl({
      ...e,
      passkey: "unlock",
      ...e.abortSignal ? { onUnlocked: (n) => {
        t = n, e.onUnlocked?.(n);
      } } : {}
    });
  } catch (n) {
    throw e.abortSignal ? (t?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), t?.release()) : pn(e.wrapMeta).state === "unlocked" && jt({ broadcast: !0, reason: "manual-lock" }), n;
  } finally {
    e.onUnlocked || t?.release();
  }
}
async function Y8(e, t) {
  if (pn(e).state !== "unlocked") {
    if (!e) throw new Error("vault-locked");
    await Z8(e);
  }
  return await yo(t, { renewOnSuccess: !0, ...e ? { expectedWrapMeta: e } : {} });
}
async function s1(e) {
  const t = pn(e.bindRoot ? void 0 : e.wrapMeta).state, n = vt(), r = hx({ tier: e.tier, vaultState: t, policy: n });
  let i = !1, o, a;
  const s = async () => {
    const l = e.bindRoot ? _a(e.wrapMeta) : void 0;
    try {
      a = await jh({
        ...e.lockedPrompt,
        wrapMeta: e.wrapMeta,
        policy: n,
        ...e.preferredCredentialId !== void 0 ? { preferredCredentialId: e.preferredCredentialId } : {},
        ...e.uiContext !== void 0 ? { uiContext: e.uiContext } : {},
        ...l ? { abortSignal: l.signal, onUnlocked: (u) => {
          o = u;
        } } : {},
        ...e.keepOpen ? { keepOpen: e.keepOpen } : {},
        parentSurface: e.parentSurface,
        authorizationWindow: e.authorizationWindow
      }), e.onUnlockMeta?.(a), i = !0;
    } finally {
      l?.release();
    }
  }, c = (l) => Ll(l, a), d = async (l, u = !1) => {
    let f = !1;
    try {
      o?.assertCurrent();
      const p = await yo(
        async (w, y, g) => {
          const b = await e.buildPrompt(w, y, g);
          return r.confirm && !u && (await zl({
            ...b,
            wrapMeta: y,
            passkey: l,
            abortSignal: g.signal,
            ...e.keepOpen ? { keepOpen: e.keepOpen } : {},
            parentSurface: e.parentSurface,
            authorizationWindow: e.authorizationWindow
          }), g.assertCurrent()), e.operation(w, y, g);
        },
        {
          renewOnSuccess: r.renewOnSuccess,
          beforeSuccess: e.beforeSuccess,
          ...e.bindRoot ? { expectedWrapMeta: e.wrapMeta } : {}
        }
      );
      return f = !0, p;
    } catch (p) {
      throw !e.bindRoot && i && !f && pn().state === "unlocked" && jt({ broadcast: !0, reason: "manual-lock" }), p;
    }
  };
  try {
    return r.passkey === "unlock" ? (await s(), c(await d("none", !0))) : c(await d(r.passkey === "uv" ? "uv" : "none"));
  } catch (l) {
    if (!e.bindRoot && r.passkey !== "unlock" && a1(l, e.wrapMeta))
      return await s(), c(await d("none", !0));
    throw e.bindRoot && o?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), l;
  } finally {
    o?.release();
  }
}
function De(e, t) {
  if (e instanceof h) return e;
  if (kr(e)) return new h("passkey_cancelled", "passkey-cancelled", !0);
  const n = e instanceof Error ? e.message : t;
  switch (n) {
    case "operation-cancelled":
      return new h("authorization_cancelled", n, !0);
    case "passkey-cancelled":
      return new h("passkey_cancelled", n, !0);
    case "passkey-prf-unavailable":
      return new h("passkey_prf_unavailable", n);
    case "passkey-not-configured":
      return new h("passkey_not_configured", n);
    case "passkey-multiple-not-supported":
      return new h("passkey_multiple_not_supported", n);
    case "passkey-prf-salt-mismatch":
      return new h("passkey_prf_salt_mismatch", n);
    case "passkey-preferred-credential-not-found":
      return new h("passkey_preferred_credential_not_found", n);
    case "vault-operation-aborted":
      return new h("vault_operation_aborted", n, !0);
    default:
      return new h(t, n);
  }
}
function X8(e) {
  return ee(new TextEncoder().encode(JSON.stringify(e))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}
function J8(e) {
  return i1(JSON.parse(new TextDecoder().decode(G(e))));
}
function Q8(e, t) {
  return fm("setup", e, n1(), { req: X8(t) });
}
function Uu(e) {
  const t = hn(e);
  return {
    credentialId: Ee(t.credentialId, "credentialId"),
    ...t.authzRegistration !== void 0 ? { authzRegistration: t.authzRegistration } : {}
  };
}
function Hl(e) {
  return `${_8}${e}`;
}
function Nl(e) {
  return `${S8}${e}`;
}
function tm(e) {
  try {
    localStorage.removeItem(Hl(e)), localStorage.removeItem(Nl(e));
  } catch {
  }
}
function eB(e, t) {
  try {
    localStorage.setItem(Hl(e), JSON.stringify({ build: pe, result: t })), localStorage.removeItem(Nl(e));
  } catch {
  }
}
function tB(e, t) {
  try {
    localStorage.setItem(
      Nl(e),
      JSON.stringify({ build: pe, code: t.code, message: t.message, retryable: t.retryable })
    ), localStorage.removeItem(Hl(e));
  } catch {
  }
}
function c1(e) {
  if (window.self === window.top)
    return Vp({
      rpId: Je(),
      vaultUserHandle: e.vaultUserHandle,
      displayName: e.displayName,
      authzCreationOptions: e.authzCreationOptions
    });
  const t = o1(), n = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${e1}${t}`);
  let r = null;
  return tm(t), new Promise((i, o) => {
    let a = !1, s = null, c = null, d = null;
    const l = () => u(() => o(new h("setup_window_closed", "requesting sandbox was unloaded", !0))), u = (y) => {
      if (!a) {
        a = !0, s && clearTimeout(s), c && clearInterval(c), d && clearTimeout(d), window.removeEventListener("visibilitychange", p), window.removeEventListener("focus", p), window.removeEventListener("storage", p), window.removeEventListener("message", w), window.removeEventListener("pagehide", l), n?.close(), tm(t);
        try {
          r?.close();
        } catch {
        }
        y();
      }
    }, f = () => {
      let y = null, g = null;
      try {
        y = localStorage.getItem(Hl(t)), g = localStorage.getItem(Nl(t));
      } catch {
        return !1;
      }
      if (y) {
        try {
          const b = hn(JSON.parse(y));
          if (!di(b.build)) throw new h("sandbox_build_mismatch");
          const v = Uu(b.result);
          u(() => i(v));
        } catch (b) {
          const v = b instanceof Error ? b.message : "stored setup result is invalid";
          u(() => o(new h("setup_storage_invalid", v)));
        }
        return !0;
      }
      if (g) {
        try {
          const b = hn(JSON.parse(g));
          if (!di(b.build)) throw new h("sandbox_build_mismatch");
          u(
            () => o(new h(Ee(b.code, "code"), r1(b.message, "message"), !!b.retryable))
          );
        } catch (b) {
          const v = b instanceof Error ? b.message : "stored setup error is invalid";
          u(() => o(new h("setup_storage_invalid", v)));
        }
        return !0;
      }
      return !1;
    }, p = () => {
      f();
    }, w = (y) => {
      if (y.origin !== window.location.origin || y.source !== r) return;
      const g = y.data;
      !g || g.id !== t || !di(g.build) || (g.type === "setup-created" ? u(() => i(Uu(g.result))) : g.type === "setup-error" && u(() => o(new h(g.code, g.message, !!g.retryable))));
    };
    if (s = setTimeout(() => {
      f() || u(() => o(new h("setup_window_timeout", "setup window timed out", !0)));
    }, A8), c = setInterval(() => {
      !r?.closed || d || f() || (d = setTimeout(() => {
        f() || u(() => o(new h("setup_window_closed", "setup window was closed", !0)));
      }, 2500));
    }, 500), n && (n.onmessage = (y) => {
      const g = y.data;
      !g || g.id !== t || !di(g.build) || (g.type === "setup-created" ? u(() => i(Uu(g.result))) : g.type === "setup-error" && u(() => o(new h(g.code, g.message, !!g.retryable))));
    }), window.addEventListener("visibilitychange", p), window.addEventListener("focus", p), window.addEventListener("storage", p), window.addEventListener("message", w), window.addEventListener("pagehide", l, { once: !0 }), r = window.open(Q8(t, e), "avibe-vault-setup", "popup,width=440,height=620"), !r) {
      u(() => o(new h("setup_popup_blocked", "setup window was blocked", !0)));
      return;
    }
    r.focus();
  });
}
function Fe(e) {
  const t = e.reason;
  return t instanceof Error ? t : new Error("operation-superseded");
}
function Wa(e) {
  if (e?.aborted) throw Fe(e);
}
function Vh() {
  const e = window.navigator ?? globalThis.navigator;
  return e ? /iP(?:hone|ad|od)/.test(e.userAgent) || e.platform === "MacIntel" && e.maxTouchPoints > 1 : !1;
}
function nm(e) {
  return Vh() && i0(e);
}
async function d1(e, t, n, r, i = vt()) {
  const o = Qu();
  let a, s;
  try {
    Wa(r), a = (await da([{ credentialId: n.credentialId, prfSalt: o }], t, r)).prfOutput, Wa(r), s = vs();
    const d = await Ep(s, [{ kind: "passkey", prfOutput: a, prfSalt: o, credentialId: n.credentialId }]);
    Wa(r);
    let l = xs(d, {
      rpId: t,
      vaultUserHandle: e.vaultUserHandle
    });
    e.rootMetadata && (l = aa(l, await oa(s, e.rootMetadata, l)), Wa(r));
    const u = Vv({
      vmk: s,
      wrapMeta: l,
      freshSetup: !e.existingProtectedVault,
      scopeId: PI(e.vaultUserHandle),
      policy: i
    });
    return s = void 0, {
      wrapMeta: l,
      rpId: t,
      credentialId: n.credentialId,
      state: u.state,
      expiresAt: u.expiresAt,
      ...n.authzRegistration ? { authzRegistration: n.authzRegistration } : {}
    };
  } finally {
    a?.fill(0), o.fill(0), s?.fill(0);
  }
}
function nB(e, t, n) {
  return Ct((r) => {
    const i = bn(
      "setup.title",
      "setup.subtitle",
      "setup.iframeBody"
    ), o = It("setup.createPasskey"), a = Md("setup.ready");
    return ge(i.card, o), ge(i.card, a), new Promise((s, c) => {
      let d = !1, l = "create", u = null, f = e.registrationSurface === "top-level";
      const p = (x) => {
        d || (d = !0, r.removeEventListener("abort", g), Il(), x());
      }, w = (x) => {
        p(() => c(x));
      }, y = (x) => {
        d || (l = "create", u = null, ae(o, "setup.createPasskey"), o.disabled = !1, ae(a, x));
      }, g = () => {
        w(Fe(r));
      }, b = (x) => {
        if (x instanceof h && x.code === "setup_popup_blocked") {
          y("setup.popupBlocked");
          return;
        }
        w(x);
      }, v = () => {
        f = !0, o.disabled = !0, ae(a, "setup.popupPrompt");
        let x;
        try {
          x = c1(e);
        } catch (P) {
          b(P);
          return;
        }
        x.then(
          (P) => {
            d || (u = P, l = "finish", ae(o, "setup.finish"), o.disabled = !1, ae(a, "setup.createdFinish"));
          },
          (P) => {
            b(P);
          }
        );
      }, k = (x) => {
        o.disabled = !0, ae(a, "setup.passkeyPrompt"), d1(e, t, x, r, n).then(
          (P) => p(() => s(P)),
          (P) => w(P)
        );
      }, m = () => {
        o.disabled = !0, ae(a, "setup.passkeyPrompt");
        let x;
        try {
          x = Vp({
            rpId: t,
            vaultUserHandle: e.vaultUserHandle,
            displayName: e.displayName,
            authzCreationOptions: e.authzCreationOptions
          });
        } catch (P) {
          if (nm(P)) {
            v();
            return;
          }
          w(P);
          return;
        }
        x.then(
          (P) => k(P),
          (P) => {
            if (nm(P)) {
              v();
              return;
            }
            w(P);
          }
        );
      };
      if (r.aborted) {
        g();
        return;
      }
      r.addEventListener("abort", g, { once: !0 }), o.addEventListener("click", () => {
        if (!(d || o.disabled)) {
          if (l === "finish" && u) {
            k(u);
            return;
          }
          if (f) {
            v();
            return;
          }
          m();
        }
      });
    });
  });
}
async function rB(e) {
  const t = i1(e);
  try {
    const n = Je(), r = t.policy ?? vt(), i = window.self !== window.top ? await nB(t, n, r) : await d1(t, n, await c1(t), void 0, r), o = t.policy ? Lp(r) : vt();
    return { ...i, policy: o };
  } catch (n) {
    throw De(n, "setup_failed");
  }
}
function nl(e, t, n) {
  const r = e?.keys;
  if (!r || r.length === 0) return {};
  const i = t.find((o) => o.copyIndex === n)?.entry.credentialId;
  if (i) {
    let o;
    try {
      o = G(i);
    } catch {
    }
    if (o) {
      const a = r.find((s) => {
        if (!s.credentialId) return !1;
        try {
          return oe(G(s.credentialId), o);
        } catch {
          return !1;
        }
      });
      if (a) return a;
    }
  }
  return r[n] ?? {};
}
async function iB(e) {
  const t = K8(e);
  try {
    const n = Je(), r = t.policy ?? vt(), i = await Ct(async (a) => {
      if (!t.uiContext) {
        let m;
        if (await Ze(
          {
            title: "unlock.sessionTitle",
            subtitle: We("unlock.sessionSubtitle", {
              minutes: r.windowSeconds / 60
            }),
            body: "unlock.sessionBody",
            confirmLabel: "common.continue"
          },
          a,
          void 0,
          async () => {
            m = await mf({
              wrapMeta: t.wrapMeta,
              currentRpId: n,
              abortSignal: a,
              policy: r,
              ...t.preferredCredentialId ? { preferredCredentialId: t.preferredCredentialId } : {}
            });
          }
        ), !m) throw new Error("vault unlock did not complete");
        return m;
      }
      const s = Me(t.wrapMeta).copies.length, c = Ip(t.wrapMeta), d = /* @__PURE__ */ new Set(), l = /* @__PURE__ */ new Map();
      let u = !1, f;
      const p = (m, x) => {
        const P = Array.from(d).sort(($, T) => $ - T), R = [
          ...ga(l),
          ...x ? [x] : []
        ];
        return new h(
          "passkey_prf_mismatch",
          void 0,
          !1,
          m ?? f,
          {
            ...P.length > 0 ? { driftedCopyIndices: P } : {},
            ...R.length > 0 ? { driftedDiagnostics: R } : {}
          }
        );
      };
      let w = t.preferredCredentialId, y = { kind: "initial" };
      const g = t.uiContext.subject ?? ne("passkeyRotate.vault"), b = new AbortController(), v = setTimeout(
        () => b.abort(new h("authorization_window_timeout", "authorization window timed out", !0)),
        Hn
      ), k = On([a, b.signal]);
      try {
        for (; !k.signal.aborted; ) {
          let m, x;
          const P = y.kind === "initial" ? {
            title: "unlock.sessionTitle",
            subtitle: We("unlock.sessionSubtitle", { minutes: r.windowSeconds / 60 }),
            body: "unlock.sessionBody",
            confirmLabel: "common.continue"
          } : y.kind === "open-with-other" ? T0({
            subject: g,
            failedKey: nl(t.uiContext, c, y.failedIndex),
            otherKey: nl(t.uiContext, c, y.otherIndex)
          }) : O0({ subject: g, only: y.only });
          try {
            await Ze(P, k.signal, void 0, async () => {
              try {
                m = await mf({
                  wrapMeta: t.wrapMeta,
                  currentRpId: n,
                  abortSignal: k.signal,
                  policy: r,
                  ...w ? { preferredCredentialId: w } : {}
                });
              } catch (R) {
                if (kr(R) || R instanceof Error && R.message === "passkey-cancelled") {
                  if (y.kind !== "initial") {
                    x = y;
                    return;
                  }
                  throw R;
                }
                if (R instanceof h && R.code === "passkey_prf_mismatch") {
                  const $ = R.diagnostics?.copy_index ?? (s === 1 ? 0 : void 0), T = io(R.diagnostics);
                  if ($ === void 0)
                    throw u ? p(T, T) : R;
                  u = !0, f = T, T && l.set($, T), d.add($);
                  const F = c.find(
                    (q) => q.copyIndex !== $ && !d.has(q.copyIndex)
                  );
                  F ? (w = F.entry.credentialId, x = { kind: "open-with-other", failedIndex: $, otherIndex: F.copyIndex }) : (w = void 0, x = { kind: "nothing-opens", only: s <= 1 });
                  return;
                }
                throw R;
              }
            });
          } catch (R) {
            throw u && Dh(R) ? p() : R;
          }
          if (m) {
            d.delete(m.copyIndex);
            const R = Array.from(d).sort((T, F) => T - F), $ = ga(l);
            return {
              ...m,
              ...R.length > 0 ? { driftedCopyIndices: R } : {},
              ...$.length > 0 ? { driftedDiagnostics: $ } : {}
            };
          }
          if (x) {
            y = x;
            continue;
          }
          throw new Error("vault unlock did not complete");
        }
        throw u ? p() : b.signal.aborted ? new h("authorization_window_timeout", "authorization window timed out", !0) : new Error("vault-operation-aborted");
      } finally {
        clearTimeout(v), k.cleanup();
      }
    }), o = t.policy ? Lp(r) : vt();
    return { ...i, policy: o };
  } catch (n) {
    throw De(n, "unlock_failed");
  }
}
async function oB(e) {
  const t = SC(e);
  t.wrapMeta && Np(t.wrapMeta);
  try {
    if (t.kind === "static" && !vt().parentValueSealAllowed)
      throw new h("parent_value_seal_disabled", "parent-value sealing is disabled by policy");
    return await Y8(t.wrapMeta, async (n, r) => ({ ...t.kind === "static" ? await yO({ name: t.name, value: t.value, vmk: n, wrapMeta: r }) : await wO({ name: t.name, curve: t.curve, vmk: n, wrapMeta: r }), establishingVmk: of() }));
  } catch (n) {
    throw De(n, "seal_failed");
  }
}
async function aB(e, t) {
  try {
    const n = Xx(e), r = t.takeAuthorizationWindow();
    if (!r) throw new h("invalid_payload", "sealHdWallet requires a parent-opened authorization window");
    const i = _a(n.wrapMeta, { surviveAutoLock: !0 });
    let o = !1;
    const a = { ...n, kind: "protected-hd-wallet", deadlineAt: Date.now() + Yx };
    try {
      const s = await Ct(async (c) => {
        const d = On([c, i.signal]);
        try {
          i.assertCurrent();
          const l = await yn(a, d.signal, r);
          i.assertCurrent();
          const u = el(l, a);
          return i.assertCurrent(), { envelope: u.envelope, accounts: u.accounts, expectedAccount0: u.expectedAccount0, establishingVmk: i.freshSetup };
        } finally {
          d.cleanup();
        }
      });
      return o = !0, s;
    } finally {
      i.release({ completed: o });
    }
  } catch (n) {
    throw De(n, "seal_hd_failed");
  }
}
async function sB(e, t) {
  const n = Mh(e), r = GR(n.cleanPayload);
  let i, o = !1, a;
  try {
    const s = r.items.map((p) => {
      const w = Ut(p.material.envelope);
      if (!Sh(w.recordMetadata)) throw new Error("only static protected records can be revealed as plaintext");
      return Zp({ context: p.context, expectedPurpose: "reveal", secret: { name: p.material.name, kind: "static" } }), { item: p, ...w };
    }), c = s[0].vmkWrapMeta;
    if (s.some((p) => p.vmkWrapMeta !== c)) throw new h("invalid_payload", "reveal items must share one VMK context");
    const d = r.items.map((p) => p.context), l = (p) => {
      const { secrets: w, ...y } = p.display;
      return se(y);
    };
    if (d.some((p) => l(p) !== l(d[0])))
      throw new h("invalid_payload", "reveal items must share one request display");
    const u = { ...d[0].display, secrets: d.flatMap((p) => p.display.secrets) }, f = (p) => {
      for (const w of r.items)
        Ud({ context: w.context, rootMetadata: p, expectedPurpose: "reveal" }), Wx(w);
    };
    return await s1({
      tier: "R2",
      wrapMeta: c,
      ...n.preferredCredentialId !== void 0 ? { preferredCredentialId: n.preferredCredentialId } : {},
      ...n.uiContext !== void 0 ? { uiContext: n.uiContext } : {},
      bindRoot: !0,
      parentSurface: t.latestSurface,
      authorizationWindow: t.takeAuthorizationWindow,
      keepOpen: (p) => {
        i?.dismiss(), i = p;
      },
      onUnlockMeta: (p) => {
        a = p;
      },
      lockedPrompt: {
        title: r.items.length > 1 ? "reveal.showSecretTitle" : "reveal.showConfirmTitle",
        subtitle: Re(r.secret),
        body: r.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: $s(u),
        label: "common.continue"
      },
      buildPrompt: async (p, w) => (f(await ir(w, p)), la(d), {
        title: r.items.length > 1 ? "reveal.showSecretTitle" : "reveal.showConfirmTitle",
        subtitle: Re(r.secret),
        body: r.items.length > 1 ? "reveal.confirmSecretBody" : "reveal.confirmBody",
        details: $s(u),
        challenge: await Xg(d.map((y) => xl(y)).join(`
`)),
        label: "common.continue"
      }),
      operation: async (p, w, y) => {
        const g = await ir(w, p);
        y.assertCurrent(), f(g), la(d);
        const b = [];
        try {
          for (const P of s)
            b.push(await cn(P.sealed, p, Bn(P.item.material.name, P.recordMetadata))), y.assertCurrent();
          f(g), await Es(d), y.assertCurrent(), f(g);
          const v = i;
          i = void 0;
          const k = vt().strictApprovals, m = [];
          for (const [P, R] of s.entries()) {
            const $ = R.item.field ?? r.defaultFieldLabel;
            m.push({
              ...$ !== void 0 ? { label: $ } : {},
              value: new TextDecoder().decode(b[P]),
              ...R.item.fieldType !== void 0 ? { fieldType: R.item.fieldType } : {},
              ...k ? { copyChallenge: await Xg(`reveal-copy:${R.item.context.requestId}:${R.item.material.name}`) } : {}
            });
          }
          const x = pn().expiresAt;
          await V8({ kind: "protected-display", name: r.secret, rows: m, wrapMeta: w, ...x !== void 0 ? { notAfter: x } : {} }, v, y.signal, () => {
            o = !0;
          });
        } finally {
          for (const v of b) v.fill(0);
        }
        return { completed: !0 };
      }
    });
  } catch (s) {
    if (o && s instanceof Error && ["vault-operation-aborted", "operation-superseded"].includes(s.message))
      return Ll({ completed: !0 }, a);
    throw De(s, "reveal_failed");
  } finally {
    i?.dismiss();
  }
}
async function cB(e, t) {
  try {
    const n = Mh(e), r = oO(n.cleanPayload), { request: i, unpacked: { vmkWrapMeta: o } } = r, a = (s) => {
      const c = i.context.display.sessionLabel;
      if (!s.review && s.display === void 0) throw new h("invalid_payload", "signing request has no reviewable content");
      return {
        title: "sign.title",
        subtitle: Re(i.material.name),
        ...s.review ? { review: s.review, ...c ? { reviewSession: c } : {} } : { body: Re(s.display ?? "") },
        details: $s(i.context.display, void 0, "sign"),
        label: "sign.confirm"
      };
    };
    if (r.hd || Ei(i.signingContext)) {
      const s = !vt().strictApprovals;
      let c, d, l;
      try {
        if (pn().state !== "unlocked") {
          const f = _a(o);
          try {
            l = await jh({
              title: r.hd ? "hd.unlockTitle" : "unlock.sessionTitle",
              subtitle: Re(i.material.name),
              body: s ? r.hd ? "hd.unlockBody" : "sign.unlockBody" : r.hd ? "hd.unlockBodyStrict" : "unlock.sessionBody",
              label: "common.continue",
              wrapMeta: o,
              policy: vt(),
              abortSignal: f.signal,
              ...n.preferredCredentialId !== void 0 ? { preferredCredentialId: n.preferredCredentialId } : {},
              ...n.uiContext !== void 0 ? { uiContext: n.uiContext } : {},
              onUnlocked: (p) => {
                c = p;
              },
              ...s ? { keepOpen: (p) => {
                d = p;
              } } : {},
              parentSurface: t.latestSurface,
              authorizationWindow: t.takeAuthorizationWindow
            });
          } finally {
            f.release();
          }
        }
        c?.assertCurrent();
        const u = await yo(async (f, p, w) => {
          const y = await bg(r, f, p);
          w.assertCurrent();
          const g = s && c !== void 0 && d !== void 0, b = d;
          return d = void 0, await zl({
            ...a(y),
            wrapMeta: p,
            ...g && b ? { passkey: "none", keptWindow: b } : { passkey: "uv", challenge: new Uint8Array(r.challenge), authorizationWindow: t.takeAuthorizationWindow },
            abortSignal: w.signal,
            parentSurface: t.latestSurface
          }), g && c.assertCurrent(), w.assertCurrent(), vg(r, f, p, w.assertCurrent);
        }, { renewOnSuccess: !1, expectedWrapMeta: o, beforeSuccess: () => Es([i.context]) });
        return Ll(u, l);
      } catch (u) {
        throw c?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), u;
      } finally {
        d?.dismiss(), c?.release();
      }
    }
    return await s1({
      tier: "R3",
      wrapMeta: o,
      ...n.preferredCredentialId !== void 0 ? { preferredCredentialId: n.preferredCredentialId } : {},
      ...n.uiContext !== void 0 ? { uiContext: n.uiContext } : {},
      parentSurface: t.latestSurface,
      authorizationWindow: t.takeAuthorizationWindow,
      lockedPrompt: a(r.verified),
      // Shown only after the daemon signature, expiry and replay state are
      // verified with the vault key, from content re-derived at that moment.
      buildPrompt: async (s, c) => ({
        ...a(await bg(r, s, c)),
        challenge: new Uint8Array(r.challenge)
      }),
      operation: (s, c) => vg(r, s, c),
      beforeSuccess: () => Es([i.context])
    });
  } catch (n) {
    throw De(n, "sign_failed");
  }
}
async function dB(e, t) {
  const n = Mh(e), r = $8(n.cleanPayload);
  try {
    const o = Ut(r.items[0].material.envelope).vmkWrapMeta;
    for (const y of r.items) {
      const g = Ut(y.material.envelope);
      if (g.vmkWrapMeta !== o) throw new h("invalid_payload", "approveRelease items must share one VMK context");
      if (!Sh(g.recordMetadata)) throw new h("invalid_payload", "approveRelease only supports static protected records");
    }
    const a = yx(r.items), s = pn(o).state, c = vt(), d = hx({ tier: "R2", vaultState: s, policy: c });
    let l = !1, u;
    const f = async () => {
      u = await jh({
        title: "release.title",
        subtitle: We("release.subtitle", { count: r.items.length }),
        details: $s(a.display, a.recipient),
        label: "release.confirm",
        wrapMeta: o,
        policy: c,
        ...n.preferredCredentialId !== void 0 ? { preferredCredentialId: n.preferredCredentialId } : {},
        ...n.uiContext !== void 0 ? { uiContext: n.uiContext } : {},
        parentSurface: t.latestSurface,
        authorizationWindow: t.takeAuthorizationWindow
      }), l = !0;
    }, p = (y) => Ll(y, u), w = async (y, g = !1) => {
      let b = !1, v;
      try {
        const k = await yo(
          async (m, x, P) => {
            const R = await mO({
              items: r.items,
              vmk: m,
              wrapMeta: x,
              consumeReplayIds: !1,
              onApprovalAccepted: ($) => {
                v = $;
              },
              confirm: ($) => !d.confirm || g ? Promise.resolve() : zl({
                title: "release.title",
                subtitle: We("release.subtitle", { count: r.items.length }),
                details: $s($.display, $.recipient),
                challenge: $.challenge,
                label: "release.confirm",
                wrapMeta: x,
                passkey: y,
                abortSignal: P.signal,
                parentSurface: t.latestSurface,
                authorizationWindow: t.takeAuthorizationWindow
              }).then(() => {
              })
            });
            return P.assertCurrent(), R;
          },
          {
            renewOnSuccess: d.renewOnSuccess,
            beforeSuccess: () => Es(r.items.map((m) => m.context), v)
          }
        );
        return b = !0, k;
      } catch (k) {
        throw l && !b && pn().state === "unlocked" && jt({ broadcast: !0, reason: "manual-lock" }), k;
      }
    };
    try {
      return d.passkey === "unlock" ? (await f(), p(await w("none", !0))) : p(await w(d.passkey === "uv" ? "uv" : "none"));
    } catch (y) {
      if (d.passkey !== "unlock" && a1(y, o))
        return await f(), p(await w("none", !0));
      throw y;
    }
  } catch (i) {
    throw De(i, "approve_release_failed");
  }
}
async function lB(e, t, n) {
  let r, i;
  if (await Ct(async (o) => {
    gi(e);
    const a = {
      kind: "signing-policy-downgrade",
      context: e,
      ...n ? { prfProbe: n } : {}
    }, s = async (l) => {
      gi(e);
      const u = await yn(a, o, l);
      if (u.kind !== "assertion") throw new h("authorization_result_invalid", "policy assertion is missing");
      if (r = Rf(u.assertion, e), n) {
        if (!u.prfProbe) throw new h("authorization_result_invalid", "policy prfProbe result is missing");
        i = u.prfProbe;
      }
    }, c = t.takeAuthorizationWindow();
    if (c) {
      await s(c);
      return;
    }
    gi(e);
    const d = s0(e);
    await Ze(
      d,
      o,
      (l) => bt({
        uiShowPending: mt,
        parentSurface: () => t.latestSurface(),
        visibilityTarget: l,
        requireParentSurface: !0
      }),
      () => s()
    );
  }), !r) throw new h("authorization_result_invalid", "policy assertion is missing");
  return { assertion: Rf(r, e), ...i ? { prfProbe: i } : {} };
}
async function uB(e, t) {
  try {
    const { context: n, prfProbe: r } = AO(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), { assertion: i, prfProbe: o } = await lB(n, t, r);
    return { challengeId: n.challengeId, assertion: i, ...o ? { prfProbe: o } : {} };
  } catch (n) {
    throw De(n, "policy_authorization_failed");
  }
}
async function fB(e, t, n) {
  let r, i;
  if (await Ct(async (o) => {
    Yn(e);
    const a = {
      kind: "standard-reveal",
      context: e,
      ...n ? { prfProbe: n } : {}
    }, s = async (l) => {
      Yn(e);
      const u = await yn(a, o, l);
      if (u.kind !== "assertion") throw new h("authorization_result_invalid", "standard reveal assertion is missing");
      if (r = Bf(u.assertion, e), n) {
        if (!u.prfProbe) throw new h("authorization_result_invalid", "standard reveal prfProbe result is missing");
        i = u.prfProbe;
      }
    }, c = t.takeAuthorizationWindow();
    if (c) {
      await s(c);
      return;
    }
    Yn(e);
    const d = u0(e);
    await Ze(
      d,
      o,
      (l) => bt({
        uiShowPending: mt,
        parentSurface: () => t.latestSurface(),
        visibilityTarget: l,
        requireParentSurface: !0
      }),
      () => s()
    );
  }), !r) throw new h("authorization_result_invalid", "standard reveal assertion is missing");
  return { assertion: Bf(r, e), ...i ? { prfProbe: i } : {} };
}
async function pB(e, t) {
  try {
    const { context: n, prfProbe: r } = KO(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), { assertion: i, prfProbe: o } = await fB(n, t, r);
    return { challengeId: n.challengeId, assertion: i, ...o ? { prfProbe: o } : {} };
  } catch (n) {
    throw De(n, "standard_reveal_authorization_failed");
  }
}
async function hB() {
  try {
    return await JO();
  } catch (e) {
    throw De(e, "standard_upgrade_begin_failed");
  }
}
function l1(e, t) {
  const n = ui(e);
  if (n.length === 0) throw new Error("passkey-not-configured");
  const r = n.filter(
    (c) => typeof c.credentialId == "string" && t.some((d) => d.credentialId === c.credentialId)
  );
  if (r.length === 0)
    throw new h("upgrade_factor_mismatch", "vault PRF passkey is not in the authorized factor set");
  const i = r[0].prfSalt, o = r.filter((c) => oe(c.prfSalt, i)), a = [], s = [];
  for (const c of o) {
    const d = G(c.credentialId);
    if (!a.some((l) => oe(l, d)) && (a.push(d), s.push(c.credentialId), s.length === 2))
      break;
  }
  return {
    credentialId: s[0],
    ...s.length > 1 ? { credentialIds: s } : {},
    prfSalt: ee(i)
  };
}
async function yB(e, t, n, r) {
  Uc(e, t);
  const i = QO(e), o = Vo(n);
  let a;
  o || (a = l1(n, t.factors));
  let s;
  const c = a ? void 0 : _a(n);
  let d;
  try {
    if (await Ct(async (u) => {
      const f = On([u, i, ...c ? [c.signal] : []]);
      try {
        Pn(t), Uc(e, t), c?.assertCurrent();
        const p = {
          kind: "standard-upgrade",
          context: t,
          ...a ? { prfUnlock: a } : {}
        }, w = async (b) => {
          Pn(t), Uc(e, t), c?.assertCurrent();
          const v = await yn(p, f.signal, b);
          if (f.signal.aborted) throw Fe(f.signal);
          if (Uc(e, t), c?.assertCurrent(), a) {
            if (v.kind !== "standard-upgrade-unlock")
              throw new h("authorization_result_invalid", "standard upgrade unlock assertion is missing");
            const k = as(v.assertion, t);
            if (await eR(e, n, async () => {
              await Fs({
                wrapMeta: n,
                currentRpId: Je(),
                assertion: {
                  prfOutput: G(v.prfOutput),
                  prfSalt: G(v.prfSalt),
                  ...xi(k)
                },
                abortSignal: f.signal,
                onCommitted: (m) => {
                  d = m;
                }
              });
            }), f.signal.aborted) throw Fe(f.signal);
            d?.assertCurrent(), s = k;
            return;
          }
          if (v.kind !== "assertion")
            throw new h("authorization_result_invalid", "standard upgrade assertion is missing");
          if (!Vo(n)) throw new Error("vault-locked");
          s = as(v.assertion, t);
        }, y = r.takeAuthorizationWindow();
        if (y) {
          await w(y);
          return;
        }
        Pn(t);
        const g = f0(t);
        await Ze(
          g,
          f.signal,
          (b) => bt({
            uiShowPending: mt,
            parentSurface: () => r.latestSurface(),
            visibilityTarget: b,
            requireParentSurface: !0
          }),
          () => w()
        );
      } finally {
        f.cleanup();
      }
    }), !s) throw new h("authorization_result_invalid", "standard upgrade assertion is missing");
    const l = as(s, t);
    if (a)
      d?.assertCurrent();
    else if (c?.assertCurrent(), !Vo(n)) throw new Error("vault-locked");
    return tR(e, t, n), l;
  } catch (l) {
    throw d?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), l;
  } finally {
    d?.release(), c?.release();
  }
}
async function wB(e, t) {
  try {
    const n = jO(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await yB(
      n.upgradeSessionId,
      n.context,
      n.wrapMeta,
      t
    );
    return { challengeId: n.context.challengeId, assertion: r };
  } catch (n) {
    throw De(n, "standard_upgrade_authorization_failed");
  }
}
async function gB(e) {
  const t = VO(e);
  try {
    return await yo(
      async (n, r) => nR({
        upgradeSessionId: t.upgradeSessionId,
        requestId: t.requestId,
        items: t.items,
        vmk: n,
        wrapMeta: r
      }),
      { expectedWrapMeta: t.wrapMeta, renewOnSuccess: !0 }
    );
  } catch (n) {
    throw _x(t.upgradeSessionId), De(n, "standard_upgrade_complete_failed");
  }
}
function mB(e) {
  const t = WO(e);
  return _x(t.upgradeSessionId), { cancelled: !0 };
}
async function bB() {
  try {
    return await JP();
  } catch (e) {
    throw De(e, "standard_upgrade_begin_failed");
  }
}
async function vB(e, t, n, r) {
  Ic(e, t);
  const i = QP(e), o = Vo(n);
  let a;
  o || (a = l1(n, t.factors));
  let s;
  const c = a ? void 0 : _a(n);
  let d;
  try {
    if (await Ct(async (u) => {
      const f = On([u, i, ...c ? [c.signal] : []]);
      try {
        ht(t.expiresAt), Ic(e, t), c?.assertCurrent();
        const p = {
          kind: "standard-upgrade-key",
          context: t,
          ...a ? { prfUnlock: a } : {}
        }, w = async (b) => {
          ht(t.expiresAt), Ic(e, t), c?.assertCurrent();
          const v = await yn(p, f.signal, b);
          if (f.signal.aborted) throw Fe(f.signal);
          if (Ic(e, t), c?.assertCurrent(), a) {
            if (v.kind !== "standard-upgrade-unlock")
              throw new h("authorization_result_invalid", "standard upgrade key unlock assertion is missing");
            const k = rs(v.assertion, t);
            if (await eC(e, n, async () => {
              await Fs({
                wrapMeta: n,
                currentRpId: Je(),
                assertion: {
                  prfOutput: G(v.prfOutput),
                  prfSalt: G(v.prfSalt),
                  ...xi(k)
                },
                abortSignal: f.signal,
                onCommitted: (m) => {
                  d = m;
                }
              });
            }), f.signal.aborted) throw Fe(f.signal);
            d?.assertCurrent(), s = k;
            return;
          }
          if (v.kind !== "assertion")
            throw new h("authorization_result_invalid", "standard upgrade key assertion is missing");
          if (!Vo(n)) throw new Error("vault-locked");
          s = rs(v.assertion, t);
        }, y = r.takeAuthorizationWindow();
        if (y) {
          await w(y);
          return;
        }
        ht(t.expiresAt);
        const g = A0(t);
        await Ze(
          g,
          f.signal,
          (b) => bt({
            uiShowPending: mt,
            parentSurface: () => r.latestSurface(),
            visibilityTarget: b,
            requireParentSurface: !0
          }),
          () => w()
        );
      } finally {
        f.cleanup();
      }
    }), !s) throw new h("authorization_result_invalid", "standard upgrade key assertion is missing");
    const l = rs(s, t);
    if (a)
      d?.assertCurrent();
    else if (c?.assertCurrent(), !Vo(n)) throw new Error("vault-locked");
    return tC(e, t, n), l;
  } catch (l) {
    throw d?.lockIfCurrent({ broadcast: !0, reason: "manual-lock" }), l;
  } finally {
    d?.release(), c?.release();
  }
}
async function kB(e, t) {
  try {
    const n = WP(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), r = await vB(
      n.upgradeSessionId,
      n.context,
      n.wrapMeta,
      t
    );
    return { challengeId: n.context.challengeId, assertion: r };
  } catch (n) {
    throw De(n, "standard_upgrade_authorization_failed");
  }
}
async function xB(e) {
  const t = qP(e);
  try {
    return await yo(
      async (n, r) => nC({
        upgradeSessionId: t.upgradeSessionId,
        requestId: t.requestId,
        blindBox: t.blindBox,
        vmk: n,
        wrapMeta: r
      }),
      { expectedWrapMeta: t.wrapMeta, renewOnSuccess: !0 }
    );
  } catch (n) {
    throw S0(t.upgradeSessionId), De(n, "standard_upgrade_complete_failed");
  }
}
function _B(e) {
  const t = GP(e);
  return S0(t.upgradeSessionId), { cancelled: !0 };
}
async function SB(e, t) {
  let n;
  try {
    const { context: r, stagedEnvelope: i } = _0(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    }), a = Ut(i).vmkWrapMeta;
    return Gs(), Ms(), jt({ broadcast: !1, reason: "manual-lock" }), await Ct(async (s) => {
      ht(r.expiresAt, Date.now(), 33e4);
      const c = {
        kind: "standard-upgrade-key-verify",
        context: r,
        stagedEnvelope: i
      }, d = async (f) => {
        ht(r.expiresAt, Date.now(), 33e4);
        const p = await yn(c, s, f);
        if (s.aborted) throw Fe(s);
        if (p.kind !== "unlock")
          throw new h("authorization_result_invalid", "standard upgrade key verification unlock is missing");
        await Fs({
          wrapMeta: a,
          currentRpId: Je(),
          assertion: {
            prfOutput: G(p.prfOutput),
            prfSalt: G(p.prfSalt),
            ...p.credentialId ? { credentialId: p.credentialId } : {},
            ...p.uv !== void 0 ? { uv: p.uv } : {},
            ...p.authFlags ? { authFlags: p.authFlags } : {}
          },
          abortSignal: s,
          onCommitted: (w) => {
            n = w;
          }
        });
      }, l = t.takeAuthorizationWindow();
      if (l) {
        await d(l);
        return;
      }
      const u = E0(r);
      await Ze(
        u,
        s,
        (f) => bt({
          uiShowPending: mt,
          parentSurface: () => t.latestSurface(),
          visibilityTarget: f,
          requireParentSurface: !0
        }),
        () => d()
      );
    }), n?.assertCurrent(), await yo(
      async (s, c) => iC({
        context: r,
        stagedEnvelope: i,
        vmk: s,
        activeWrapMeta: c
      }),
      { expectedWrapMeta: a, renewOnSuccess: !1 }
    );
  } catch (r) {
    throw n?.lockIfCurrent({ broadcast: !1, reason: "manual-lock" }), De(r, "standard_upgrade_verify_failed");
  } finally {
    n?.lockIfCurrent({ broadcast: !1, reason: "manual-lock" }), n?.release();
  }
}
let Us = null, no = null, Cn = null, Mf = null;
function u1(e = !1) {
  const t = no;
  if (no = null, !(!t || !e)) {
    t.handle.dismiss();
    try {
      t.handle.target.closed || t.handle.target.close();
    } catch {
    }
  }
}
function Ca() {
  const e = Mf;
  Mf = null, e?.();
}
function AB(e) {
  Ca(), Mf = EI(e);
}
function Wh() {
  Cn && Cn.abort(new h("authorization_cancelled", "passkey rotation superseded", !0));
  const e = new AbortController();
  return Cn = e, e;
}
function qh(e) {
  Cn === e && (Cn = null);
}
function EB(e) {
  const t = Cn;
  Cn = null, t?.abort(new h("authorization_cancelled", e, !0));
}
function ro(e = !0) {
  const t = Us;
  if (Us = null, !!t && (clearTimeout(t.timer), t.cleanup(), e)) {
    t.handle.dismiss();
    try {
      t.handle.target.closed || t.handle.target.close();
    } catch {
    }
  }
}
const f1 = "passkey-rotate-switched-to-revoke";
function IB(e) {
  return e instanceof Error && e.message === f1;
}
function PB() {
  const e = Cn;
  Cn = null, e?.abort(new Error(f1));
}
function fn(e = "passkey rotation cancelled") {
  EB(e), ro(!0), Ca(), Uh(e);
}
function p1(e, t) {
  if (ro(!0), !t.isOpen()) return;
  const n = zh(e), r = () => ro(!0);
  n.addEventListener("abort", r, { once: !0 });
  const i = setTimeout(() => {
    ro(!0), Ca(), Uh("passkey rotation handoff timed out");
  }, $f);
  Us = {
    rotationId: e,
    handle: t,
    timer: i,
    cleanup: () => n.removeEventListener("abort", r)
  };
}
function CB(e) {
  const t = Us;
  if (t) {
    if (t.rotationId !== e) {
      ro(!0);
      return;
    }
    return Us = null, clearTimeout(t.timer), t.cleanup(), t.handle;
  }
}
function h1(e) {
  const t = Ie.getPinnedParentOrigin();
  if (!t)
    throw new h("invalid_payload", "legacy root requires a pinned parent origin");
  let n;
  try {
    n = new URL(t).hostname.toLowerCase();
  } catch {
    throw new h("invalid_payload", "pinned parent origin is invalid");
  }
  if (e.toLowerCase() !== n)
    throw new h("invalid_payload", "legacy root vaultHost does not match parent origin");
}
async function TB(e, t) {
  let n, r;
  try {
    const i = Kh(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    });
    Me(i.wrapMeta).root_meta === void 0 && h1(i.context.vaultHost), fn("passkey rotation superseded"), Gs(), Ms(), jt({ broadcast: !0, reason: "manual-lock" });
    const o = RR();
    r = Wh(), AB(Hp(i.wrapMeta));
    const a = !Vh();
    let s;
    if (await Ct(
      async (f) => {
        const p = On([f, r.signal]);
        try {
          Zt(i.context.expiresAt);
          const w = Me(i.wrapMeta).copies, y = i.context.mode === "replace" && w.length === 2, g = {
            kind: "passkey-rotate-authorize",
            context: i.context,
            wrapMeta: i.wrapMeta,
            ...i.existingProviderId !== void 0 ? { existingProviderId: i.existingProviderId } : {},
            ...i.uiContext ? { uiContext: i.uiContext } : {},
            ...y ? { twoKey: !0 } : {}
          }, b = async (m) => {
            Zt(i.context.expiresAt);
            const x = await yn(
              g,
              p.signal,
              m,
              a ? {
                onKeepOpen: (P) => {
                  n?.dismiss(), n = P;
                }
              } : {}
            );
            if (p.signal.aborted) throw Fe(p.signal);
            if (x.kind !== "passkey-rotate-unlock")
              throw new h("authorization_result_invalid", "passkey rotation unlock result is missing");
            s = x;
          }, v = t.takeAuthorizationWindow();
          if (v) {
            await b(v);
            return;
          }
          const k = C0(i.context, {
            ...i.existingProviderId !== void 0 ? { existingProviderId: i.existingProviderId } : {},
            ...i.uiContext ? { uiContext: i.uiContext } : {},
            ...y ? { twoKey: !0 } : {}
          });
          await Ze(
            k,
            p.signal,
            (m) => bt({
              uiShowPending: mt,
              parentSurface: () => t.latestSurface(),
              visibilityTarget: m,
              requireParentSurface: !0
            }),
            () => b()
          );
        } finally {
          p.cleanup();
        }
      },
      { preservePasskeyRotateCustody: !0 }
    ), r.signal.aborted) throw Fe(r.signal);
    if (!s)
      throw new h("authorization_result_invalid", "passkey rotation unlock result is missing");
    const c = G(s.prfOutput), d = G(s.prfSalt);
    let l;
    try {
      if (r.signal.aborted) throw Fe(r.signal);
      l = await UR({
        context: i.context,
        wrapMeta: i.wrapMeta,
        ...i.existingProviderId !== void 0 ? { existingProviderId: i.existingProviderId } : {},
        ...i.existingAaguid !== void 0 ? { existingAaguid: i.existingAaguid } : {},
        assertion: s.assertion,
        prfOutput: c,
        prfSalt: d,
        expectedGeneration: o
      });
    } finally {
      c.fill(0), d.fill(0);
    }
    if (r.signal.aborted) throw Fe(r.signal);
    if (zh(i.context.rotationId).addEventListener("abort", () => Ca(), { once: !0 }), n) {
      const f = n;
      n = void 0, p1(i.context.rotationId, f);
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
    throw r && Cn === r && fn("passkey rotation authorize failed"), De(i, "passkey_rotate_authorize_failed");
  } finally {
    r && qh(r);
  }
}
function rm(e, t, n) {
  return {
    rotationId: e.rotationId,
    newWrapMeta: e.newWrapMeta,
    registration: t,
    tag1: e.tag1,
    ...e.rewrappedRecords !== void 0 ? { rewrappedRecords: e.rewrappedRecords, rewrappedDigest: e.rewrappedDigest } : {},
    ...e.provider ? {
      aaguid: e.provider.aaguid,
      providerId: e.provider.providerId,
      independence: e.provider.independence
    } : {},
    ...n?.confirmLegacyNotApple ? { confirmLegacyNotApple: !0 } : {},
    ...n?.confirmUnverifiedStore ? { confirmUnverifiedStore: !0 } : {}
  };
}
async function OB(e, t) {
  let n, r, i, o, a, s, c = !1, d = !1, l = !1, u = !1, f = !1;
  u1(!1);
  try {
    n = zx(e), rd(n), r = Tu(n.rotationId), f = Lc(n.rotationId), i = zh(n.rotationId), o = CB(n.rotationId);
  } catch (R) {
    throw R instanceof mi || fn("passkey rotation create validation failed"), De(R, "passkey_rotate_create_failed");
  }
  const p = r.vaultHost, w = r.expiresAtMs, y = r.prfSalt, g = n.existingProviderId ?? r.existingProviderId, b = r.mode === "replace" && r.oldCopyCount === 2, v = r.mode !== void 0, k = Wh();
  let m, x = 0, P = !1;
  try {
    if (await Ct(
      async (F) => {
        const q = new AbortController(), I = () => {
          const _ = Fe(i), S = _ instanceof h && (_.code === "passkey_rotate_expired" || _.code === "context_expired");
          (!P || S) && q.abort(_);
        };
        i.aborted ? I() : i.addEventListener("abort", I, { once: !0 });
        const E = On([F, q.signal, k.signal]);
        try {
          rd(n);
          const _ = {
            kind: "passkey-rotate-create",
            rotationId: n.rotationId,
            ...r.mode !== void 0 ? { mode: r.mode } : {},
            ...b ? { twoKey: !0 } : {},
            ...r.mode !== void 0 ? { existingProviderId: g } : {},
            ...n.uiContext ? { uiContext: n.uiContext } : {},
            vaultHost: p,
            vaultUserHandle: n.vaultUserHandle,
            authzRegistrationOptions: n.authzRegistrationOptions,
            expiresAtMs: w,
            ...y !== void 0 ? { prfSalt: y } : {},
            ...r.rejectedCredentialIds.length > 0 ? { rejectedCredentialIds: r.rejectedCredentialIds.map((A) => ee(A)) } : {},
            ...v ? { retriesRemaining: r.retriesRemaining, interactiveStep2: !0 } : {}
          }, S = (A, B) => {
            if (!E.signal.aborted) {
              if (A.type === "passkey-rotate-step2-created-notice") {
                f = !0, BR(n.rotationId);
                return;
              }
              if (A.type === "passkey-rotate-step2-revoke") {
                if (!b) return;
                try {
                  Fx(n.rotationId);
                } catch (K) {
                  B.reject(K);
                  return;
                }
                d = !0, B.resolve({ kind: "passkey-rotate-revoke-chosen" }, !0);
                return;
              }
              if (A.type === "passkey-rotate-step2-confirm-legacy-apple") {
                (async () => {
                  P = !0;
                  try {
                    const K = await zR({
                      rotationId: n.rotationId,
                      attemptId: A.attemptId,
                      confirmedInTopLevelWindow: !0
                    });
                    if (!K) {
                      P = !1;
                      return;
                    }
                    B.post({ type: "passkey-rotate-step2-done", id: A.id }), B.resolve(
                      {
                        kind: "passkey-rotate-step2-completed",
                        result: K
                      },
                      !0
                    );
                  } catch (K) {
                    if (P = !1, K instanceof mi) return;
                    if (K instanceof h && (K.code === "context_expired" || K.code === "passkey_rotate_expired")) {
                      f = !0, B.post({
                        type: "passkey-rotate-step2-expired",
                        id: A.id,
                        outcome: "unknown",
                        flow: r.mode ?? "replace"
                      }), B.reject(
                        new h("passkey_rotate_expired", "passkey rotation expired", !0, void 0, { madePasskey: !0 }),
                        !0
                      );
                      return;
                    }
                    B.reject(K);
                  }
                })();
                return;
              }
              if (A.type === "passkey-rotate-step2-error") {
                if (typeof A.attemptId != "number" || A.attemptId <= x) return;
                x = A.attemptId;
                try {
                  const K = Lg(n), H = $R({
                    rotationId: n.rotationId,
                    attemptId: K.attemptId,
                    code: A.code,
                    ...A.createdCredentialId ? { rejectedCredentialId: A.createdCredentialId } : {},
                    ...A.fromInvalidState ? { fromInvalidState: !0 } : {}
                  });
                  if (f = f || H.madePasskey || !!A.createdCredentialId, H.keptAlive) {
                    const Z = A.code === "passkey_prf_unavailable" ? "unsupported" : A.code === "passkey_same_store_blocked" ? "held" : A.code === "passkey_same_store" || A.code === "passkey_same_store_apple" ? "same-place" : null;
                    B.post({
                      type: "passkey-rotate-step2-feedback",
                      id: A.id,
                      nextAttemptId: K.attemptId + 1,
                      refusal: Z,
                      retriesRemaining: H.retriesRemaining,
                      rejectedCredentialIds: H.rejectedCredentialIds.map((j) => ee(j))
                    });
                  } else
                    B.post({
                      type: "passkey-rotate-step2-expired",
                      id: A.id,
                      outcome: "unknown",
                      flow: r.mode ?? "replace"
                    }), B.reject(
                      new h("passkey_rotate_expired", "passkey creation retry limit reached", !0, void 0, {
                        madePasskey: f
                      }),
                      !0
                    );
                } catch (K) {
                  if (K instanceof h && K.code === "passkey_rotate_retries_exhausted") {
                    f = f || Lc(n.rotationId) || !!A.createdCredentialId, B.post({
                      type: "passkey-rotate-step2-expired",
                      id: A.id,
                      outcome: "unknown",
                      flow: r.mode ?? "replace"
                    }), B.reject(
                      new h("passkey_rotate_expired", "passkey creation retry limit reached", !0, void 0, {
                        madePasskey: f
                      }),
                      !0
                    );
                    return;
                  }
                  B.reject(K);
                }
                return;
              }
              if (A.type === "passkey-rotate-step2-attempt") {
                if (typeof A.attemptId != "number" || A.attemptId <= x) {
                  A.prfOutput instanceof Uint8Array && A.prfOutput.fill(0), A.prfSalt instanceof Uint8Array && A.prfSalt.fill(0);
                  return;
                }
                x = A.attemptId;
                const K = A.prfOutput instanceof Uint8Array ? A.prfOutput : G(A.prfOutput), H = A.prfSalt instanceof Uint8Array ? A.prfSalt : G(A.prfSalt);
                let Z;
                try {
                  Z = Lg(n);
                } catch (j) {
                  if (K.fill(0), H.fill(0), j instanceof h && j.code === "passkey_rotate_retries_exhausted") {
                    f = !0, B.post({
                      type: "passkey-rotate-step2-expired",
                      id: A.id,
                      outcome: "unknown",
                      flow: r.mode ?? "replace"
                    }), B.reject(
                      new h("passkey_rotate_expired", "passkey creation retry limit reached", !0, void 0, {
                        madePasskey: !0
                      }),
                      !0
                    );
                    return;
                  }
                  j instanceof mi || B.reject(j);
                  return;
                }
                (async () => {
                  P = !0;
                  try {
                    const j = await zg({
                      rotationId: n.rotationId,
                      serverNonce: n.serverNonce,
                      vaultUserHandle: n.vaultUserHandle,
                      rpId: Je(),
                      createdCredential: { credentialId: A.credentialId },
                      createdRegistration: A.registration,
                      ...n.records !== void 0 ? { records: n.records } : {},
                      ...n.existingProviderId !== void 0 ? { existingProviderId: n.existingProviderId } : {},
                      ...n.existingAaguid !== void 0 ? { existingAaguid: n.existingAaguid } : {},
                      prfOutput: K,
                      prfSalt: H,
                      claimedAttemptId: Z.attemptId
                    });
                    B.post({ type: "passkey-rotate-step2-done", id: A.id }), B.resolve(
                      {
                        kind: "passkey-rotate-step2-completed",
                        result: { ...j, registration: A.registration }
                      },
                      !0
                    );
                  } catch (j) {
                    if (P = !1, (j instanceof Uf || j instanceof Cx) && Xo()) {
                      f = !0;
                      const M = Tu(n.rotationId);
                      B.post({
                        type: "passkey-rotate-step2-feedback",
                        id: A.id,
                        nextAttemptId: j.attemptId + 1,
                        refusal: j instanceof Uf ? "legacy-apple-unconfirmed" : "unknown-store-unconfirmed",
                        confirmAttemptId: j.attemptId,
                        retriesRemaining: M.retriesRemaining,
                        rejectedCredentialIds: M.rejectedCredentialIds.map((D) => ee(D))
                      });
                      return;
                    }
                    if (j instanceof h && Yo(j.code) && Xo()) {
                      f = !0;
                      const M = Tu(n.rotationId);
                      B.post({
                        type: "passkey-rotate-step2-feedback",
                        id: A.id,
                        nextAttemptId: Z.attemptId + 1,
                        refusal: j.code === "passkey_prf_unavailable" ? "unsupported" : "same-place",
                        retriesRemaining: M.retriesRemaining,
                        rejectedCredentialIds: M.rejectedCredentialIds.map((D) => ee(D))
                      });
                      return;
                    }
                    if (j instanceof h && Yo(j.code)) {
                      f = !0, B.post({
                        type: "passkey-rotate-step2-expired",
                        id: A.id,
                        outcome: "unknown",
                        flow: r.mode ?? "replace"
                      }), B.reject(
                        new h("passkey_rotate_expired", "passkey creation retry limit reached", !0, void 0, {
                          madePasskey: !0
                        }),
                        !0
                      );
                      return;
                    }
                    if (j instanceof h && (j.code === "context_expired" || j.code === "passkey_rotate_expired")) {
                      f = !0, B.post({
                        type: "passkey-rotate-step2-expired",
                        id: A.id,
                        outcome: "unknown",
                        flow: r.mode ?? "replace"
                      }), B.reject(
                        new h("passkey_rotate_expired", "passkey rotation expired", !0, void 0, { madePasskey: !0 }),
                        !0
                      );
                      return;
                    }
                    B.reject(j);
                  } finally {
                    H.fill(0);
                  }
                })();
              }
            }
          }, O = async (A, B) => {
            rd(n);
            let K = !1;
            try {
              const H = await yn(_, E.signal, A, {
                knownTarget: B,
                onPosted: () => {
                  K = !0;
                },
                onKeepOpen: (Z) => {
                  a = Z;
                },
                onExpiredWindow: (Z) => {
                  f = f || Lc(n.rotationId), s = Z;
                },
                ...v ? { onStep2Message: S } : {}
              });
              if (H.kind === "passkey-rotate-step2-completed") {
                if (F.aborted) throw Fe(F);
                if (k.signal.aborted) throw Fe(k.signal);
                m = H;
                return;
              }
              if (E.signal.aborted) throw Fe(E.signal);
              if (H.kind !== "passkey-rotate-created" && H.kind !== "passkey-rotate-revoke-chosen")
                throw new h("authorization_result_invalid", "passkey rotation creation result is missing");
              m = H;
            } catch (H) {
              throw B && !K && Fh(H) ? new Error("waiting-window-gone") : H;
            }
          };
          if (o?.isOpen())
            try {
              await O(o.id, o.target);
              return;
            } catch (A) {
              if (!(A instanceof Error && A.message === "waiting-window-gone")) throw A;
            }
          const L = t.takeAuthorizationWindow();
          if (L) {
            await O(L);
            return;
          }
          const C = yf(p, {
            ...r.mode !== void 0 ? { mode: r.mode } : {},
            ...b ? { twoKey: !0 } : {},
            existingProviderId: g,
            ...n.uiContext ? { uiContext: n.uiContext } : {}
          });
          await Ze(
            C,
            E.signal,
            (A) => bt({
              uiShowPending: mt,
              parentSurface: () => t.latestSurface(),
              visibilityTarget: A,
              requireParentSurface: !0
            }),
            () => O()
          );
        } finally {
          i.removeEventListener("abort", I), E.cleanup();
        }
      },
      { preservePasskeyRotateCustody: !0 }
    ), k.signal.aborted) throw Fe(k.signal);
    if (!m)
      throw new h("authorization_result_invalid", "passkey rotation creation result is missing");
    if (m.kind === "passkey-rotate-revoke-chosen") {
      if (d = !0, a) {
        const F = a;
        a = void 0, p1(n.rotationId, F);
      }
      return { action: "revoke", rotationId: n.rotationId };
    }
    if (m.kind === "passkey-rotate-step2-completed")
      return c = !0, l = !0, rm(m.result, m.result.registration, {
        ...m.result.confirmLegacyNotApple ? { confirmLegacyNotApple: !0 } : {},
        ...m.result.confirmUnverifiedStore ? { confirmUnverifiedStore: !0 } : {}
      });
    if (m.kind !== "passkey-rotate-created")
      throw new h("authorization_result_invalid", "passkey rotation creation result is missing");
    const R = m, $ = R.prfOutput instanceof Uint8Array ? R.prfOutput : G(R.prfOutput), T = R.prfSalt instanceof Uint8Array ? R.prfSalt : G(R.prfSalt);
    try {
      if (k.signal.aborted) throw Fe(k.signal);
      const F = await zg({
        rotationId: n.rotationId,
        serverNonce: n.serverNonce,
        vaultUserHandle: n.vaultUserHandle,
        rpId: Je(),
        createdCredential: { credentialId: R.credentialId },
        createdRegistration: R.registration,
        ...n.records !== void 0 ? { records: n.records } : {},
        ...n.existingProviderId !== void 0 ? { existingProviderId: n.existingProviderId } : {},
        ...n.existingAaguid !== void 0 ? { existingAaguid: n.existingAaguid } : {},
        prfOutput: $,
        prfSalt: T
      });
      return c = !0, rm(F, R.registration);
    } finally {
      T.fill(0);
    }
  } catch (R) {
    const $ = R instanceof h && Yo(R.code) && Xo();
    if (R instanceof h && R.code === "passkey_rotate_expired") {
      const T = !!(R.madePasskey || f || Lc(n.rotationId));
      throw fn("passkey rotation expired"), s?.isOpen() && (u = !0, no = {
        handle: s,
        flow: r.mode ?? "replace"
      }, s = void 0), new h("passkey_rotate_expired", R.message, !0, void 0, { madePasskey: T });
    }
    throw IB(R) || $ ? d = !0 : !c && Cn === k && fn("passkey rotation create failed"), De(R, "passkey_rotate_create_failed");
  } finally {
    if (qh(k), o && !d && !u && !l) {
      o.dismiss();
      try {
        o.target.closed || o.target.close();
      } catch {
      }
    }
    if (a && !d && !l) {
      a.dismiss();
      try {
        a.target.closed || a.target.close();
      } catch {
      }
    }
    if (s && !u) {
      s.dismiss();
      try {
        s.target.closed || s.target.close();
      } catch {
      }
    }
    c && (Ca(), ro(!l));
  }
}
async function RB(e, t) {
  let n, r, i;
  try {
    if (Xo())
      throw new h("rotation_fresh_sandbox_required", "verify in a fresh sandbox");
    const o = $h(e, {
      origin: window.location.origin,
      hostname: window.location.hostname
    });
    i = o.context.mode, Me(o.stagedNewWrapMeta).root_meta === void 0 && h1(o.context.vaultHost), Gs(), Ms(), jt({ broadcast: !0, reason: "manual-lock" }), u1(!1), n = Wh();
    let a;
    if (await Ct(
      async (d) => {
        const l = On([d, n.signal]);
        try {
          Zt(o.context.expiresAt);
          const u = {
            kind: "passkey-rotate-verify",
            context: o.context,
            stagedNewWrapMeta: o.stagedNewWrapMeta,
            sampleRecord: o.sampleRecord,
            ...o.uiContext ? { uiContext: o.uiContext } : {}
          }, f = async (y) => {
            Zt(o.context.expiresAt);
            const g = await yn(u, l.signal, y, {
              onExpiredWindow: (b) => {
                r = b;
              }
            });
            if (l.signal.aborted) throw Fe(l.signal);
            if (g.kind !== "passkey-rotate-unlock")
              throw new h("authorization_result_invalid", "passkey rotation verification result is missing");
            a = g;
          }, p = t.takeAuthorizationWindow();
          if (p) {
            await f(p);
            return;
          }
          const w = wf(o.context, {
            ...o.uiContext?.newProviderId !== void 0 ? { newProviderId: o.uiContext.newProviderId } : {}
          });
          await Ze(
            w,
            l.signal,
            (y) => bt({
              uiShowPending: mt,
              parentSurface: () => t.latestSurface(),
              visibilityTarget: y,
              requireParentSurface: !0
            }),
            () => f()
          );
        } finally {
          l.cleanup();
        }
      },
      { preservePasskeyRotateCustody: !0 }
    ), n.signal.aborted) throw Fe(n.signal);
    if (!a)
      throw new h("authorization_result_invalid", "passkey rotation verification result is missing");
    const s = G(a.prfOutput), c = G(a.prfSalt);
    try {
      if (n.signal.aborted) throw Fe(n.signal);
      return await NR({
        context: o.context,
        stagedNewWrapMeta: o.stagedNewWrapMeta,
        sampleRecord: o.sampleRecord,
        assertion: a.assertion,
        prfOutput: s,
        prfSalt: c
      });
    } finally {
      s.fill(0), c.fill(0);
    }
  } catch (o) {
    if (o instanceof h && o.code === "passkey_rotate_expired" && i !== void 0)
      throw r?.isOpen() && (no = { handle: r, flow: i }, r = void 0), new h("passkey_rotate_expired", o.message, !0, void 0, { madePasskey: !0 });
    if (r) {
      r.dismiss();
      try {
        r.target.closed || r.target.close();
      } catch {
      }
    }
    throw De(o, "passkey_rotate_verify_failed");
  } finally {
    n && qh(n);
  }
}
async function BB(e) {
  let t = !1;
  try {
    const n = Hx(e);
    PB(), Fx(n.rotationId);
    const r = await HR(n);
    return t = !0, r;
  } catch (n) {
    throw fn("passkey rotation revoke failed"), De(n, "passkey_rotate_revoke_failed");
  } finally {
    t && (Ca(), ro(!0));
  }
}
function KB() {
  return fn("passkey rotation cancelled"), { ok: !0 };
}
async function $B(e) {
  if (Xo())
    throw new h("rotation_session_invalid", "cannot resolve expired screen while rotation session is still active");
  if (typeof e != "object" || e === null || Array.isArray(e))
    throw new h("invalid_payload", "resolvePasskeyRotateExpired payload must be an object");
  const t = e;
  if (!Object.keys(t).every((a) => a === "outcome" || a === "flow") || !Object.hasOwn(t, "outcome") || !Object.hasOwn(t, "flow"))
    throw new h("invalid_payload", "resolvePasskeyRotateExpired requires exact keys outcome and flow");
  const r = t.outcome, i = t.flow;
  if (r !== "unknown" && r !== "unchanged" && r !== "unchanged-made")
    throw new h("invalid_payload", "invalid expired outcome");
  if (i !== "add" && i !== "replace")
    throw new h("invalid_payload", "invalid expired flow");
  const o = no;
  if (!o || !o.handle.isOpen())
    return no = null, { ok: !0, delivered: !1 };
  try {
    return o.handle.target.postMessage(
      {
        type: "passkey-rotate-step2-expired",
        build: pe,
        id: o.handle.id,
        outcome: r,
        flow: i
      },
      window.location.origin
    ), { ok: !0, delivered: !0 };
  } catch {
    return no = null, { ok: !0, delivered: !1 };
  }
}
async function UB(e) {
  const t = U8(e);
  try {
    const n = await jI(t.webauthn);
    return { challengeId: t.challengeId, assertion: n };
  } catch (n) {
    throw De(n, "delete_authz_failed");
  }
}
function LB() {
  const e = Jf();
  if (e.get("mode") !== "setup") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && $l({ locale: t, theme: n });
  const r = e.get("id"), i = document.getElementById("page"), o = i?.querySelector(".card"), a = i?.querySelector("h1"), s = i?.querySelector(".sub"), c = i?.querySelector(".body");
  if (!r || !o || !a || !s || !c) return;
  document.body.classList.add("setup-mode"), ae(a, "setup.title"), ae(s, "setup.subtitle"), ae(c, "setup.topLevelBody");
  const d = document.createElement("button");
  d.type = "button", d.className = "action", ae(d, "setup.createPasskey");
  const l = document.createElement("p");
  l.className = "setup-status", ae(l, "setup.readyOnOrigin"), o.append(d, l);
  const u = new URLSearchParams(window.location.hash.slice(1)).get("req");
  if (!u) {
    d.disabled = !0, ae(l, "setup.requestMissing");
    return;
  }
  let f;
  try {
    f = J8(u);
  } catch {
    d.disabled = !0, ae(l, "setup.requestInvalid");
    return;
  }
  const p = typeof BroadcastChannel > "u" ? null : new BroadcastChannel(`${e1}${r}`), w = (y) => {
    const g = De(y, "setup_create_failed"), b = {
      type: "setup-error",
      build: pe,
      id: r,
      code: g.code,
      message: g.message,
      retryable: g.retryable
    };
    tB(r, g), p?.postMessage(b);
    try {
      window.opener?.postMessage(b, window.location.origin);
    } catch {
    }
    d.disabled = !1, ae(l, Re(g.message));
  };
  d.addEventListener("click", () => {
    d.disabled = !0, ae(l, "setup.passkeyPrompt");
    let y;
    try {
      y = Vp({
        rpId: Je(),
        vaultUserHandle: f.vaultUserHandle,
        displayName: f.displayName,
        authzCreationOptions: f.authzCreationOptions
      });
    } catch (g) {
      w(g);
      return;
    }
    y.then((g) => {
      const b = { type: "setup-created", build: pe, id: r, result: g };
      eB(r, g), p?.postMessage(b);
      try {
        window.opener?.postMessage(b, window.location.origin);
      } catch {
      }
      ae(l, "setup.created"), setTimeout(() => window.close(), 250);
    }).catch(w);
  });
}
function zB() {
  const e = Jf();
  if (e.get("mode") !== "authorize") return;
  const t = e.get("locale"), n = e.get("theme");
  (t === "en" || t === "zh") && (n === "light" || n === "dark") && $l({ locale: t, theme: n });
  const r = e.get("id"), o = document.getElementById("page")?.querySelector(".card"), a = o?.querySelector(".body");
  if (!r || !o || !a || (a.classList.add("waiting"), ae(a, window.opener ? "authorize.waiting" : "authorize.waitingLong"), !window.opener)) return;
  const s = () => {
    const m = window.opener;
    if (!m) return [];
    const x = [m];
    try {
      for (let P = 0; P < m.frames.length; P += 1) x.push(m.frames[P]);
    } catch {
    }
    return x;
  };
  let c = null;
  const d = (m) => {
    try {
      c?.postMessage(m, window.location.origin);
    } catch {
    }
  };
  let l = !1, u = !1, f = "none", p = null, w = null, y = null;
  const g = setTimeout(() => ae(a, "authorize.waitingLong"), E8), b = () => {
    if (!l)
      for (const m of u ? c ? [c] : [] : s())
        try {
          m.postMessage({ type: "authorization-ready", build: pe, id: r }, window.location.origin);
        } catch {
        }
  }, v = (m) => {
    if (l) return;
    l = !0, y && clearInterval(y), w && clearTimeout(w), clearTimeout(g), a.classList.remove("waiting"), document.body.classList.add("setup-mode");
    const x = new AbortController(), P = u;
    if (!(!P || (f === "passkey-rotate" ? "kind" in m && m.kind === "passkey-rotate-create" && m.rotationId === p : "kind" in m ? m.kind === "protected-display" : m.passkey === "none" && !m.keepOpen))) {
      d({ type: "authorization-error", build: pe, id: r, code: "authorization_request_invalid", message: "authorization follow-up is not allowed", retryable: !1 }), setTimeout(() => window.close(), 250);
      return;
    }
    const $ = !P && ("kind" in m && m.kind === "passkey-rotate-authorize" && m.keepOpen === !0 || !("kind" in m) && m.keepOpen === !0);
    $ || window.removeEventListener("message", k);
    const T = (M) => {
      window.removeEventListener("message", k);
      const D = De(M, "authorization_failed");
      d({
        type: "authorization-error",
        build: pe,
        id: r,
        ...D.toPayload()
      }), setTimeout(() => window.close(), 250);
    }, F = (M, D) => {
      M.then(
        () => {
          try {
            d({ type: "authorization-approved", build: pe, id: r, result: D() }), $ ? q() : setTimeout(() => window.close(), 250);
          } catch (z) {
            T(z);
          }
        },
        T
      );
    }, q = () => {
      const M = "kind" in m && m.kind === "passkey-rotate-authorize";
      if (u = !0, f = M ? "passkey-rotate" : "legacy", p = M ? m.context.rotationId : null, l = !1, M) {
        const D = fC(m.context.mode, m.context.vaultHost), z = bn(D.title, D.subtitle);
        z.body.classList.add("waiting"), ae(z.body, D.status), w = setTimeout(() => {
          l = !0, y && clearInterval(y), window.removeEventListener("message", k), z.body.classList.remove("waiting"), window.close();
        }, $f);
      } else {
        const D = bn("authorize.continuingTitle", "kind" in m ? Re("") : m.prompt.subtitle);
        D.body.classList.add("waiting"), ae(D.body, "authorize.continuing"), w = setTimeout(() => {
          l = !0, y && clearInterval(y), window.removeEventListener("message", k), D.body.classList.remove("waiting"), ae(D.body, "authorize.continueInAvibe"), setTimeout(() => window.close(), P8);
        }, I8);
      }
      b(), y = setInterval(b, 500);
    };
    if ("kind" in m && m.kind === "protected-display") {
      const M = Math.min(Date.now() + Hn, m.notAfter ?? Number.POSITIVE_INFINITY);
      if (M <= Date.now()) {
        T(new h("authorization_window_timeout", "the unlocked session already ended", !0));
        return;
      }
      const D = () => x.abort(new h("authorization_window_timeout", "secure window display expired", !0)), z = () => {
        Date.now() >= M && D();
      }, U = () => x.abort(new h("authorization_window_closed", "secure window was closed", !0)), N = setTimeout(D, Math.max(0, M - Date.now()));
      window.addEventListener("pagehide", U, { once: !0 });
      for (const Y of ["pageshow", "focus", "visibilitychange"]) window.addEventListener(Y, z);
      const W = r8({
        name: m.name,
        abortSignal: x.signal,
        rows: m.rows.map((Y) => {
          const X = Y.copyChallenge;
          return {
            label: Y.label,
            value: new TextEncoder().encode(Y.value),
            ...Y.fieldType !== void 0 ? { fieldType: Y.fieldType } : {},
            ...X ? {
              prepareCopy: async (Q) => {
                await Jg({ wrapMeta: m.wrapMeta, challenge: X, abortSignals: [Q, x.signal] });
              }
            } : {}
          };
        })
      }).finally(() => {
        clearTimeout(N), window.removeEventListener("pagehide", U);
        for (const Y of ["pageshow", "focus", "visibilitychange"]) window.removeEventListener(Y, z);
      });
      F(W, () => ({ kind: "displayed" }));
      return;
    }
    if ("kind" in m) {
      if (m.kind === "protected-hd-wallet") {
        let U;
        const N = () => x.abort(new h("authorization_cancelled", "protected HD window closed", !0)), W = setTimeout(() => x.abort(new h("authorization_window_timeout", "protected HD window expired", !0)), fo(m));
        window.addEventListener("pagehide", N, { once: !0 });
        const Y = a8(m, x.signal, x8).then((X) => {
          U = X;
        }).catch((X) => {
          throw kr(X) || X instanceof Error && ["operation-cancelled", "passkey-cancelled"].includes(X.message) ? new h("authorization_cancelled", "protected HD operation cancelled", !0) : X;
        }).finally(() => {
          clearTimeout(W), window.removeEventListener("pagehide", N);
        });
        F(Y, () => {
          if (x.signal.aborted) throw Fe(x.signal);
          if (fo(m), !U) throw new h("authorization_result_invalid", "protected HD result is missing");
          return U;
        });
        return;
      }
      if (m.kind === "standard-reveal") {
        let U;
        try {
          U = Yn(m.context);
        } catch (de) {
          T(de);
          return;
        }
        let N, W;
        const Y = u0(m.context, { hideCancel: window.self === window.top }), X = () => x.abort(new h("authorization_window_closed", "authorization window closed", !0)), Q = setTimeout(
          () => x.abort(new h("standard_reveal_context_expired", "reveal authorization has expired", !0)),
          U
        );
        window.addEventListener("pagehide", X, { once: !0 }), F(
          Ze(
            Y,
            x.signal,
            (de) => bt({
              uiShowPending: mt,
              visibilityTarget: de,
              requireParentSurface: !0
            }),
            async () => {
              Yn(m.context);
              const de = await UO(m.context, x.signal, m.prfProbe);
              N = de.assertion, W = de.prfProbe;
            }
          ).finally(() => {
            clearTimeout(Q), window.removeEventListener("pagehide", X);
          }),
          () => {
            if (!N) throw new h("authorization_result_invalid", "standard reveal assertion is missing");
            return { kind: "assertion", assertion: N, ...W ? { prfProbe: W } : {} };
          }
        );
        return;
      }
      if (m.kind === "standard-upgrade") {
        let U;
        try {
          U = Pn(m.context);
        } catch (Q) {
          T(Q);
          return;
        }
        let N;
        const W = f0(m.context, { hideCancel: window.self === window.top }), Y = () => x.abort(new h("authorization_window_closed", "authorization window closed", !0)), X = setTimeout(
          () => x.abort(new h("standard_upgrade_context_expired", "upgrade authorization has expired", !0)),
          U
        );
        window.addEventListener("pagehide", Y, { once: !0 }), F(
          Ze(
            W,
            x.signal,
            (Q) => bt({
              uiShowPending: mt,
              visibilityTarget: Q,
              requireParentSurface: !0
            }),
            async () => {
              Pn(m.context), N = await GO(m.context, x.signal, m.prfUnlock);
            }
          ).finally(() => {
            clearTimeout(X), window.removeEventListener("pagehide", Y);
          }),
          () => {
            if (!N) throw new h("authorization_result_invalid", "standard upgrade assertion is missing");
            return N;
          }
        );
        return;
      }
      if (m.kind === "standard-upgrade-key") {
        let U;
        try {
          U = ht(m.context.expiresAt);
        } catch (Q) {
          T(Q);
          return;
        }
        let N;
        const W = A0(m.context, { hideCancel: window.self === window.top }), Y = () => x.abort(new h("authorization_window_closed", "authorization window closed", !0)), X = setTimeout(
          () => x.abort(new h("standard_upgrade_context_expired", "upgrade authorization has expired", !0)),
          U
        );
        window.addEventListener("pagehide", Y, { once: !0 }), F(
          Ze(
            W,
            x.signal,
            (Q) => bt({
              uiShowPending: mt,
              visibilityTarget: Q,
              requireParentSurface: !0
            }),
            async () => {
              ht(m.context.expiresAt), N = await YP(m.context, x.signal, m.prfUnlock);
            }
          ).finally(() => {
            clearTimeout(X), window.removeEventListener("pagehide", Y);
          }),
          () => {
            if (!N) throw new h("authorization_result_invalid", "standard upgrade key assertion is missing");
            return N;
          }
        );
        return;
      }
      if (m.kind === "standard-upgrade-key-verify") {
        let U, N;
        try {
          U = ht(m.context.expiresAt, Date.now(), 33e4), N = Ut(m.stagedEnvelope).vmkWrapMeta;
        } catch (de) {
          T(de);
          return;
        }
        let W;
        const Y = E0(m.context, { hideCancel: window.self === window.top }), X = () => x.abort(new h("authorization_window_closed", "authorization window closed", !0)), Q = setTimeout(
          () => x.abort(new h("standard_upgrade_context_expired", "upgrade verification has expired", !0)),
          U
        );
        window.addEventListener("pagehide", X, { once: !0 }), F(
          Ze(
            Y,
            x.signal,
            (de) => bt({
              uiShowPending: mt,
              visibilityTarget: de,
              requireParentSurface: !0
            }),
            async () => {
              ht(m.context.expiresAt, Date.now(), 33e4);
              const de = ui(N), re = await da(de, Je(), x.signal);
              try {
                W = {
                  kind: "unlock",
                  prfOutput: ee(re.prfOutput),
                  prfSalt: ee(re.prfSalt),
                  ...re.credentialId ? { credentialId: re.credentialId } : {},
                  ...re.uv !== void 0 ? { uv: re.uv } : {},
                  ...re.authFlags ? { authFlags: re.authFlags } : {}
                };
              } finally {
                re.prfOutput.fill(0);
              }
            }
          ).finally(() => {
            clearTimeout(Q), window.removeEventListener("pagehide", X);
          }),
          () => {
            if (!W) throw new h("authorization_result_invalid", "standard upgrade key verification unlock is missing");
            return W;
          }
        );
        return;
      }
      if (m.kind === "passkey-rotate-authorize") {
        let U;
        try {
          U = Zt(m.context.expiresAt);
        } catch (re) {
          T(re);
          return;
        }
        const N = m.context.mode !== void 0;
        let W;
        const Y = C0(m.context, {
          // Always show 「取消」 on two-passkey cards (desktop and phone); only legacy 1-for-1 omits it.
          ...N ? {} : { hideCancel: window.self === window.top },
          ...m.existingProviderId !== void 0 ? { existingProviderId: m.existingProviderId } : {},
          ...m.uiContext ? { uiContext: m.uiContext } : {},
          ...m.twoKey ? { twoKey: !0 } : {}
        }), X = () => x.abort(new h("authorization_window_closed", "authorization window closed", !0)), Q = setTimeout(
          () => x.abort(new h("context_expired", "passkey rotation expired", !0)),
          U
        );
        window.addEventListener("pagehide", X, { once: !0 }), F(
          (async () => {
            for (; !x.signal.aborted; ) {
              let re = !1;
              if (await Ze(
                Y,
                x.signal,
                (Ve) => bt({
                  uiShowPending: mt,
                  visibilityTarget: Ve,
                  requireParentSurface: !0
                }),
                async () => {
                  const Ve = Zt(m.context.expiresAt), Lt = ui(m.wrapMeta), Vt = Ux(m.context), sr = m.context.factors.length === 1 ? m.context.factors[0].credentialId : void 0;
                  try {
                    const xe = await Qa(
                      Lt,
                      Je(),
                      Vt,
                      x.signal,
                      Ve,
                      sr
                    );
                    try {
                      W = {
                        kind: "passkey-rotate-unlock",
                        assertion: xe.assertion,
                        prfOutput: ee(xe.prfOutput),
                        prfSalt: ee(xe.prfSalt)
                      };
                    } finally {
                      xe.prfOutput.fill(0);
                    }
                  } catch (xe) {
                    if (N && (kr(xe) || xe instanceof Error && xe.message === "passkey-cancelled")) {
                      if (Date.now() < Date.parse(m.context.expiresAt)) {
                        re = !0;
                        return;
                      }
                      throw new h("passkey_rotate_expired", "passkey rotation expired", !0, void 0, {
                        madePasskey: !1
                      });
                    }
                    throw xe;
                  }
                }
              ), W) return;
              if (!re)
                throw new h("authorization_result_invalid", "passkey rotation unlock result is missing");
            }
            throw x.signal.reason ?? new h("authorization_cancelled", "passkey rotation cancelled", !0);
          })().finally(() => {
            clearTimeout(Q), window.removeEventListener("pagehide", X);
          }),
          () => {
            if (!W) throw new h("authorization_result_invalid", "passkey rotation unlock result is missing");
            return W;
          }
        );
        return;
      }
      if (m.kind === "passkey-rotate-create") {
        const U = m.expiresAtMs - Date.now();
        if ((!Number.isFinite(U) || U <= 0) && !(m.interactiveStep2 && window.self === window.top)) {
          T(new h("context_expired", "passkey rotation expired", !0));
          return;
        }
        if (m.interactiveStep2 && window.self === window.top) {
          let Q = !1, de = !1, re = !1, Ve = "step2", Lt = 1, Vt = m.retriesRemaining ?? Jn, sr, xe, fe = (m.rejectedCredentialIds ?? []).map((ze) => G(ze)), Be = null, nt;
          const kt = (ze, He) => {
            if (c) {
              try {
                if (He && He.length > 0) {
                  c.postMessage(ze, window.location.origin, He);
                  return;
                }
              } catch {
              }
              try {
                c.postMessage(ze, window.location.origin);
              } catch {
              }
            }
          }, xt = () => {
            clearTimeout(nt), window.removeEventListener("message", Xt), window.removeEventListener("pagehide", Ml), Be?.abort(new h("authorization_cancelled", "step 2 cancelled", !0)), Be = null;
            for (const ze of fe) ze.fill(0);
            fe = [];
          }, Ur = (ze = "unknown", He = m.mode ?? "replace") => {
            if (re) return;
            Q = !0, de = !1, clearTimeout(nt), Be?.abort(new h("passkey_rotate_expired", "passkey rotation expired", !0)), Be = null;
            for (const ct of fe) ct.fill(0);
            fe = [];
            const yt = Pw({ vaultHost: m.vaultHost, outcome: ze, flow: He }), cr = bn(yt.title, yt.subtitle);
            document.body.classList.add("confirming", "compact-confirm"), cr.card.classList.add("confirm-card", "compact-card"), Ko(cr.body, yt.passkeyRotate);
            const Xs = It("passkeyTwoKeys.close");
            Xs.addEventListener("click", () => {
              re = !0, xt(), window.close();
            }), cr.footer.append(Xs);
          }, rt = () => {
            Q || re || Ur("unknown", m.mode ?? "replace");
          }, Yt = () => {
            if (Q || re) return;
            if (Date.now() >= m.expiresAtMs) {
              rt();
              return;
            }
            if (Ve === "reencrypting") {
              const ct = bn("passkeyTwoKeys.replaceTitle", Re(m.vaultHost));
              document.body.classList.add("confirming", "compact-confirm"), ct.card.classList.add("confirm-card", "compact-card"), Ko(ct.body, { stage: "two-keys-reencrypting", vaultHost: m.vaultHost });
              return;
            }
            const ze = Ve === "revoke" ? uC(m.vaultHost, {
              ...m.uiContext?.targetKey ? { targetKey: m.uiContext.targetKey } : {},
              ...m.uiContext?.otherKey ? { otherKey: m.uiContext.otherKey } : {}
            }) : yf(m.vaultHost, {
              ...m.mode !== void 0 ? { mode: m.mode } : {},
              ...m.twoKey ? { twoKey: !0 } : {},
              phone: Vh(),
              ...m.existingProviderId !== void 0 ? { existingProviderId: m.existingProviderId } : {},
              ...m.uiContext ? { uiContext: m.uiContext } : {},
              ...sr ? { refusal: sr } : {},
              ...xe !== void 0 ? { confirmAttemptId: xe } : {}
            }), He = bn(ze.title, ze.subtitle);
            document.body.classList.add("confirming", "compact-confirm"), He.card.classList.add("confirm-card", "compact-card"), Ko(He.body, ze.passkeyRotate);
            const yt = It(ze.cancelLabel ?? "common.cancel");
            yt.classList.add("secondary"), yt.disabled = de, yt.addEventListener("click", () => {
              if (!(Q || re || de)) {
                if (Date.now() >= m.expiresAtMs) {
                  rt();
                  return;
                }
                if (Ve === "revoke") {
                  Ve = "step2", Yt();
                  return;
                }
                re = !0, xt(), T(new h("authorization_cancelled", "passkey creation cancelled", !0));
              }
            });
            const cr = It(ze.confirmLabel), Xs = Ve === "step2" && Vt <= 0;
            if (cr.disabled = de || Xs, cr.addEventListener("click", () => {
              if (Q || re || de || Ve === "step2" && Vt <= 0) return;
              if (Date.now() >= m.expiresAtMs) {
                rt();
                return;
              }
              if (Ve === "revoke") {
                de = !0, Ve = "reencrypting", Yt(), d({
                  type: "passkey-rotate-step2-revoke",
                  build: pe,
                  id: r,
                  attemptId: Lt
                });
                return;
              }
              const ct = Lt;
              de = !0, cr.disabled = !0, yt.disabled = !0;
              const Wt = new AbortController();
              Be = Wt;
              const bo = m.prfSalt ? G(m.prfSalt) : Qu(), g1 = fe.map((wt) => new Uint8Array(wt));
              (async () => {
                try {
                  const wt = await pw({
                    rpId: Je(),
                    vaultUserHandle: m.vaultUserHandle,
                    displayName: "Avibe Vault",
                    authzCreationOptions: m.authzRegistrationOptions,
                    prfSalt: bo,
                    abortSignal: Wt.signal,
                    extraExcludeCredentialIds: g1,
                    onCredentialCreated: (m1) => {
                      d({
                        type: "passkey-rotate-step2-created-notice",
                        build: pe,
                        id: r,
                        attemptId: ct,
                        credentialId: m1
                      });
                    }
                  });
                  if (Q || re || Wt.signal.aborted || Date.now() >= m.expiresAtMs) {
                    wt.prfOutput.fill(0), Date.now() >= m.expiresAtMs && rt();
                    return;
                  }
                  const Ci = wt.prfOutput, Js = new Uint8Array(wt.prfSalt);
                  try {
                    kt(
                      {
                        type: "passkey-rotate-step2-attempt",
                        build: pe,
                        id: r,
                        attemptId: ct,
                        credentialId: wt.credentialId,
                        registration: wt.authzRegistration,
                        prfOutput: Ci,
                        prfSalt: Js
                      },
                      [Ci.buffer, Js.buffer]
                    );
                  } finally {
                    Ci.byteLength > 0 && Ci.fill(0), Js.byteLength > 0 && Js.fill(0);
                  }
                } catch (wt) {
                  if (Q || re || Wt.signal.aborted) return;
                  if (Date.now() >= m.expiresAtMs) {
                    rt();
                    return;
                  }
                  if (wt instanceof Gc) {
                    d({
                      type: "passkey-rotate-step2-error",
                      build: pe,
                      id: r,
                      attemptId: ct,
                      code: "passkey_prf_unavailable",
                      ...wt.createdCredentialId ? { createdCredentialId: wt.createdCredentialId } : {}
                    });
                    return;
                  }
                  if (GI(wt)) {
                    d({
                      type: "passkey-rotate-step2-error",
                      build: pe,
                      id: r,
                      attemptId: ct,
                      code: "passkey_same_store_blocked",
                      fromInvalidState: !0
                    });
                    return;
                  }
                  if (kr(wt) || wt instanceof Error && wt.message === "passkey-cancelled") {
                    const Ci = qI(wt);
                    d({
                      type: "passkey-rotate-step2-error",
                      build: pe,
                      id: r,
                      attemptId: ct,
                      code: "passkey_cancelled",
                      ...Ci ? { createdCredentialId: Ci } : {}
                    });
                    return;
                  }
                  re = !0, xt(), T(wt);
                } finally {
                  Be === Wt && (Be = null), bo.fill(0);
                }
              })();
            }), He.footer.append(yt, cr), ze.quietConfirmLabel && ze.quietConfirmAttemptId !== void 0) {
              if (ze.quietConfirmHint) {
                const bo = document.createElement("p");
                bo.className = "pk-two-aside dynamic", ae(bo, ze.quietConfirmHint), He.footer.append(bo);
              }
              const ct = ze.quietConfirmAttemptId, Wt = document.createElement("button");
              Wt.type = "button", Wt.className = "pk-two-quiet-btn dynamic", Wt.disabled = de, ae(Wt, ze.quietConfirmLabel), Wt.addEventListener("click", () => {
                if (!(Q || re || de)) {
                  if (Date.now() >= m.expiresAtMs) {
                    rt();
                    return;
                  }
                  de = !0, Wt.disabled = !0, cr.disabled = !0, yt.disabled = !0, d({
                    type: "passkey-rotate-step2-confirm-legacy-apple",
                    build: pe,
                    id: r,
                    attemptId: ct
                  });
                }
              }), He.footer.append(Wt);
            }
            if (ze.secondaryLinkLabel && Ve === "step2") {
              const ct = document.createElement("button");
              ct.type = "button", ct.className = "pk-two-link dynamic", ct.disabled = de, ae(ct, ze.secondaryLinkLabel), ct.addEventListener("click", () => {
                if (!(Q || re || de)) {
                  if (Date.now() >= m.expiresAtMs) {
                    rt();
                    return;
                  }
                  Ve = "revoke", Yt();
                }
              }), He.footer.append(ct);
            }
          }, Xt = (ze) => {
            if (ze.origin !== window.location.origin || c && ze.source !== c) return;
            const He = ze.data;
            if (!(!He || He.id !== r || !di(He.build)))
              if (He.type === "passkey-rotate-step2-feedback") {
                if (Q || re) return;
                de = !1, Lt = Math.max(Lt + 1, He.nextAttemptId), Vt = He.retriesRemaining, sr = He.refusal ?? void 0, xe = He.confirmAttemptId;
                for (const yt of fe) yt.fill(0);
                fe = He.rejectedCredentialIds.map((yt) => G(yt)), Yt();
              } else if (He.type === "passkey-rotate-step2-done") {
                re = !0, xt();
                const yt = bn("passkeyTwoKeys.preparingTitle", Re(m.vaultHost));
                document.body.classList.add("confirming", "compact-confirm"), yt.card.classList.add("confirm-card", "compact-card"), Ko(yt.body, { stage: "two-keys-preparing", vaultHost: m.vaultHost }), setTimeout(() => window.close(), $f);
              } else He.type === "passkey-rotate-step2-expired" ? Ur(He.outcome, He.flow) : He.type === "authorization-dismiss" && (re = !0, xt(), window.close());
          }, Ml = () => {
            re || (re = !0, xt(), Q || d({
              type: "authorization-error",
              build: pe,
              id: r,
              code: "authorization_window_closed",
              message: "authorization window closed",
              retryable: !0
            }));
          };
          if (window.addEventListener("message", Xt), window.addEventListener("pagehide", Ml, { once: !0 }), !Number.isFinite(U) || U <= 0) {
            rt(), d({
              type: "authorization-error",
              build: pe,
              id: r,
              code: "passkey_rotate_expired",
              message: "passkey rotation expired",
              retryable: !0
            });
            return;
          }
          nt = setTimeout(rt, U), Yt();
          return;
        }
        let N;
        const W = yf(m.vaultHost, {
          hideCancel: window.self === window.top,
          ...m.mode !== void 0 ? { mode: m.mode } : {},
          ...m.twoKey ? { twoKey: !0 } : {},
          ...m.existingProviderId !== void 0 ? { existingProviderId: m.existingProviderId } : {},
          ...m.uiContext ? { uiContext: m.uiContext } : {}
        }), Y = () => x.abort(new h("authorization_window_closed", "authorization window closed", !0)), X = setTimeout(
          () => x.abort(new h("context_expired", "passkey rotation expired", !0)),
          U
        );
        window.addEventListener("pagehide", Y, { once: !0 }), F(
          Ze(
            W,
            x.signal,
            (Q) => bt({
              uiShowPending: mt,
              visibilityTarget: Q,
              requireParentSurface: !0
            }),
            async () => {
              if (Date.now() >= m.expiresAtMs)
                throw new h("context_expired", "passkey rotation expired", !0);
              const Q = m.prfSalt ? G(m.prfSalt) : Qu(), de = (m.rejectedCredentialIds ?? []).map((re) => G(re));
              try {
                const re = await pw({
                  rpId: Je(),
                  vaultUserHandle: m.vaultUserHandle,
                  displayName: "Avibe Vault",
                  authzCreationOptions: m.authzRegistrationOptions,
                  prfSalt: Q,
                  abortSignal: x.signal,
                  extraExcludeCredentialIds: de
                });
                try {
                  N = {
                    kind: "passkey-rotate-created",
                    credentialId: re.credentialId,
                    registration: re.authzRegistration,
                    prfOutput: ee(re.prfOutput),
                    prfSalt: ee(re.prfSalt)
                  };
                } finally {
                  re.prfOutput.fill(0);
                }
              } finally {
                Q.fill(0);
                for (const re of de) re.fill(0);
              }
            }
          ).finally(() => {
            clearTimeout(X), window.removeEventListener("pagehide", Y);
          }),
          () => {
            if (!N) throw new h("authorization_result_invalid", "passkey rotation creation result is missing");
            return N;
          }
        );
        return;
      }
      if (m.kind === "passkey-rotate-verify") {
        let U;
        try {
          U = Zt(m.context.expiresAt);
        } catch (xe) {
          T(xe);
          return;
        }
        const N = m.context.mode !== void 0, W = m.context.mode ?? "replace", Y = Date.parse(m.context.expiresAt);
        let X;
        const Q = () => x.abort(new h("authorization_window_closed", "authorization window closed", !0));
        if (!N) {
          const xe = wf(m.context, {
            hideCancel: window.self === window.top,
            ...m.uiContext?.newProviderId !== void 0 ? { newProviderId: m.uiContext.newProviderId } : {}
          }), fe = setTimeout(
            () => x.abort(new h("context_expired", "passkey rotation expired", !0)),
            U
          );
          window.addEventListener("pagehide", Q, { once: !0 }), F(
            Ze(
              xe,
              x.signal,
              (Be) => bt({
                uiShowPending: mt,
                visibilityTarget: Be,
                requireParentSurface: !0
              }),
              async () => {
                const Be = Zt(m.context.expiresAt), nt = ui(m.stagedNewWrapMeta), kt = zf(m.context), xt = await Qa(
                  nt,
                  Je(),
                  kt,
                  x.signal,
                  Be,
                  m.context.factor.credentialId
                );
                try {
                  X = {
                    kind: "passkey-rotate-unlock",
                    assertion: xt.assertion,
                    prfOutput: ee(xt.prfOutput),
                    prfSalt: ee(xt.prfSalt)
                  };
                } finally {
                  xt.prfOutput.fill(0);
                }
              }
            ).finally(() => {
              clearTimeout(fe), window.removeEventListener("pagehide", Q);
            }),
            () => {
              if (!X) throw new h("authorization_result_invalid", "passkey rotation verification result is missing");
              return X;
            }
          );
          return;
        }
        let de = !1, re = !1;
        const Ve = (xe = "unknown", fe = W) => {
          if (re) return;
          de = !0, clearTimeout(Vt);
          const Be = Pw({ vaultHost: m.context.vaultHost, outcome: xe, flow: fe }), nt = bn(Be.title, Be.subtitle);
          document.body.classList.add("confirming", "compact-confirm"), nt.card.classList.add("confirm-card", "compact-card"), Ko(nt.body, Be.passkeyRotate);
          const kt = It("passkeyTwoKeys.close");
          kt.addEventListener("click", () => {
            re = !0, window.removeEventListener("message", Lt), window.removeEventListener("pagehide", Q), window.close();
          }), nt.footer.append(kt);
        }, Lt = (xe) => {
          if (xe.origin !== window.location.origin || c && xe.source !== c) return;
          const fe = xe.data;
          !fe || fe.id !== r || !di(fe.build) || (fe.type === "passkey-rotate-step2-expired" ? Ve(fe.outcome, fe.flow) : fe.type === "authorization-dismiss" && (re = !0, clearTimeout(Vt), window.removeEventListener("message", Lt), window.removeEventListener("pagehide", Q), window.close()));
        };
        window.addEventListener("message", Lt), window.addEventListener("pagehide", Q, { once: !0 });
        const Vt = setTimeout(
          () => x.abort(new h("passkey_rotate_expired", "passkey rotation expired", !0, void 0, { madePasskey: !0 })),
          U
        );
        (async () => {
          let xe = 0, fe = !1;
          for (; !x.signal.aborted && !de; ) {
            let Be = !1;
            const nt = wf(m.context, {
              ...m.uiContext?.newProviderId !== void 0 ? { newProviderId: m.uiContext.newProviderId } : {},
              ...fe ? { failed: !0 } : {}
            });
            if (await Ze(
              nt,
              x.signal,
              (kt) => bt({
                uiShowPending: mt,
                visibilityTarget: kt,
                requireParentSurface: !0
              }),
              async () => {
                const kt = Zt(m.context.expiresAt), xt = ui(m.stagedNewWrapMeta), Ur = zf(m.context);
                let rt, Yt;
                try {
                  rt = await Qa(
                    xt,
                    Je(),
                    Ur,
                    x.signal,
                    kt,
                    m.context.factor.credentialId
                  ), Yt = (await ks(m.stagedNewWrapMeta, {
                    kind: "passkey",
                    prfOutput: rt.prfOutput,
                    prfSalt: rt.prfSalt,
                    ...xi(rt.assertion)
                  })).vmk, Yt.fill(0), Yt = void 0, X = {
                    kind: "passkey-rotate-unlock",
                    assertion: rt.assertion,
                    prfOutput: ee(rt.prfOutput),
                    prfSalt: ee(rt.prfSalt)
                  };
                } catch (Xt) {
                  if (kr(Xt) || Xt instanceof Error && Xt.message === "passkey-cancelled") {
                    if (Date.now() < Y) {
                      Be = !0;
                      return;
                    }
                    throw new h(
                      "passkey_rotate_expired",
                      "passkey rotation expired",
                      !0,
                      void 0,
                      { madePasskey: !0 }
                    );
                  }
                  if (Xt instanceof Error && Xt.message === "passkey-prf-unavailable" || Xt instanceof h && [
                    "passkey_prf_unavailable",
                    "passkey_prf_mismatch",
                    "passkey_wrong_credential",
                    "passkey_uv_missing"
                  ].includes(Xt.code)) {
                    if (xe += 1, xe < Jn && Date.now() < Y) {
                      Be = !0;
                      return;
                    }
                    throw new h(
                      "passkey_rotate_expired",
                      "passkey verification retry limit reached",
                      !0,
                      void 0,
                      { madePasskey: !0 }
                    );
                  }
                  throw Xt;
                } finally {
                  Yt?.fill(0), rt?.prfOutput.fill(0);
                }
              }
            ), X) return;
            if (Be) {
              fe = !0;
              continue;
            }
            throw new h("authorization_result_invalid", "passkey rotation verification result is missing");
          }
          throw x.signal.reason ?? new h("passkey_rotate_expired", "passkey rotation expired", !0, void 0, { madePasskey: !0 });
        })().then(
          () => {
            if (re = !0, clearTimeout(Vt), window.removeEventListener("message", Lt), window.removeEventListener("pagehide", Q), !X) {
              T(new h("authorization_result_invalid", "passkey rotation verification result is missing"));
              return;
            }
            d({ type: "authorization-approved", build: pe, id: r, result: X }), setTimeout(() => window.close(), 250);
          },
          (xe) => {
            if (clearTimeout(Vt), xe instanceof h && (xe.code === "passkey_rotate_expired" || xe.code === "context_expired")) {
              Ve("unknown", W), d({
                type: "authorization-error",
                build: pe,
                id: r,
                code: "passkey_rotate_expired",
                message: "passkey rotation expired",
                retryable: !0,
                madePasskey: !0
              });
              return;
            }
            re = !0, window.removeEventListener("message", Lt), window.removeEventListener("pagehide", Q), T(xe);
          }
        );
        return;
      }
      if (m.kind !== "signing-policy-downgrade") {
        T(new h("authorization_request_invalid", "authorization request kind is invalid"));
        return;
      }
      try {
        gi(m.context);
      } catch (U) {
        T(U);
        return;
      }
      let M, D;
      const z = s0(m.context);
      F(
        Ze(
          z,
          x.signal,
          (U) => bt({
            uiShowPending: mt,
            visibilityTarget: U,
            requireParentSurface: !0
          }),
          async () => {
            gi(m.context);
            const U = await IO(m.context, x.signal, m.prfProbe);
            M = U.assertion, D = U.prfProbe;
          }
        ),
        () => {
          if (!M) throw new h("authorization_result_invalid", "policy assertion is missing");
          return { kind: "assertion", assertion: M, ...D ? { prfProbe: D } : {} };
        }
      );
      return;
    }
    if (m.passkey !== "unlock") {
      let M = { kind: "confirmed" };
      const D = async () => {
        if (m.passkey !== "none") {
          if (!m.prompt.challenge) throw new h("invalid_payload", "authorization challenge is missing");
          await Jg({
            wrapMeta: m.wrapMeta,
            challenge: m.prompt.challenge,
            abortSignals: [x.signal]
          });
        }
      };
      F(Ze(Cf(m.prompt), x.signal, void 0, D), () => M);
      return;
    }
    let I;
    const E = Me(m.wrapMeta).copies.length, _ = Ip(m.wrapMeta), S = _.map((M) => M.entry), O = /* @__PURE__ */ new Set(), L = /* @__PURE__ */ new Map();
    let C = !1, A;
    const B = (M, D) => {
      const z = Array.from(O).sort((N, W) => N - W), U = [
        ...ga(L),
        ...D ? [D] : []
      ];
      return new h(
        "passkey_prf_mismatch",
        void 0,
        !1,
        M ?? A,
        {
          ...z.length > 0 ? { driftedCopyIndices: z } : {},
          ...U.length > 0 ? { driftedDiagnostics: U } : {}
        }
      );
    };
    let K = m.preferredCredentialId, H = { kind: "initial" };
    const Z = m.uiContext?.subject ?? (typeof m.prompt.subtitle == "object" && "text" in m.prompt.subtitle ? m.prompt.subtitle.text : ne("passkeyRotate.vault"));
    F((async () => {
      for (; !x.signal.aborted; ) {
        let M;
        const D = H.kind === "initial" ? Cf(m.prompt) : H.kind === "open-with-other" ? T0({
          subject: Z,
          failedKey: nl(m.uiContext, _, H.failedIndex),
          otherKey: nl(m.uiContext, _, H.otherIndex)
        }) : O0({ subject: Z, only: H.only });
        try {
          await Ze(D, x.signal, void 0, async () => {
            let z, U;
            try {
              z = await da(S, Je(), x.signal, K);
              const N = await ks(m.wrapMeta, {
                kind: "passkey",
                prfOutput: z.prfOutput,
                prfSalt: z.prfSalt,
                ...z.credentialId ? { credentialId: z.credentialId } : {},
                ...z.uv !== void 0 ? { uv: z.uv } : {},
                ...z.authFlags ? { authFlags: z.authFlags } : {}
              });
              U = N.vmk, U.fill(0), U = void 0, O.delete(N.copyIndex);
              const W = Array.from(O).sort((X, Q) => X - Q), Y = ga(L);
              I = {
                kind: "unlock",
                prfOutput: ee(z.prfOutput),
                prfSalt: ee(z.prfSalt),
                ...z.credentialId ? { credentialId: z.credentialId } : {},
                ...z.uv !== void 0 ? { uv: z.uv } : {},
                ...z.authFlags ? { authFlags: z.authFlags } : {},
                ...W.length > 0 ? { driftedCopyIndices: W } : {},
                ...Y.length > 0 ? { driftedDiagnostics: Y } : {}
              };
            } catch (N) {
              if (kr(N) || N instanceof Error && N.message === "passkey-cancelled") {
                if (H.kind !== "initial") {
                  M = H;
                  return;
                }
                throw N;
              }
              if (N instanceof h && N.code === "passkey_prf_mismatch") {
                const W = N.diagnostics?.copy_index ?? (E === 1 ? 0 : void 0), Y = io(N.diagnostics);
                if (W === void 0)
                  throw C ? B(Y, Y) : N;
                C = !0, A = Y, Y && L.set(W, Y), O.add(W), d({
                  type: "authorization-unlock-mismatch",
                  build: pe,
                  id: r,
                  copyIndex: W,
                  ...Y ? { diagnostics: Y } : {}
                });
                const X = _.find(
                  (Q) => Q.copyIndex !== W && !O.has(Q.copyIndex)
                );
                X ? (K = X.entry.credentialId, M = { kind: "open-with-other", failedIndex: W, otherIndex: X.copyIndex }) : (K = void 0, M = { kind: "nothing-opens", only: E <= 1 });
                return;
              }
              throw N;
            } finally {
              U?.fill(0), z?.prfOutput.fill(0);
            }
          });
        } catch (z) {
          throw C && Dh(z) ? B() : z;
        }
        if (I) return;
        if (M) {
          H = M;
          continue;
        }
        throw new h("authorization_failed", "vault unlock did not complete");
      }
      throw C ? B() : new h("authorization_cancelled", "authorization cancelled", !0);
    })(), () => {
      if (!I) throw new h("authorization_result_invalid", "authorization unlock result is missing");
      return I;
    });
  }, k = (m) => {
    if (m.origin !== window.location.origin) return;
    const x = m.data;
    if (!x || x.id !== r || !di(x.build)) return;
    if (x.type === "authorization-dismiss") {
      u && !l && m.source === c && (l = !0, y && clearInterval(y), w && clearTimeout(w), window.removeEventListener("message", k), window.close());
      return;
    }
    if (x.type !== "authorization-request" || l) return;
    const P = u ? m.source === c ? c : void 0 : s().find((R) => R === m.source);
    if (P) {
      c = P;
      try {
        v(N8(x.request));
      } catch (R) {
        const $ = De(R, "authorization_request_invalid");
        d({
          type: "authorization-error",
          build: pe,
          id: r,
          ...$.toPayload()
        });
      }
    }
  };
  window.addEventListener("message", k), b(), y = setInterval(b, 500);
}
function HB() {
  if (window.self !== window.top || Jf().has("mode")) return;
  const e = document.querySelector("#page .body");
  e && ae(e, "sandbox.intro");
}
Ie.register("handshake", (e) => {
  const t = e ?? {}, n = typeof t.expectedBuildHash == "string" ? t.expectedBuildHash : null;
  if (typeof t.parentOrigin != "string" || typeof t.nonce != "string" || t.nonce.length < 16)
    throw new h("invalid_handshake", "handshake must include parentOrigin and nonce");
  if (n !== null && n !== pe.buildHash)
    throw new h("build_hash_mismatch", "sandbox build hash does not match parent expectation");
  const r = T8(t.appearance);
  r && $l(r);
  const i = Yg ? vt() : Lp(t.policy === void 0 ? void 0 : Up(t.policy));
  return Yg = !0, {
    accepted: !0,
    channel: ri,
    version: ii,
    sandboxOrigin: window.location.origin,
    build: pe,
    policy: i
  };
});
Ie.register("set-appearance", (e) => ($l(t1(e)), { accepted: !0 }));
Ie.register("status", (e) => {
  const t = B8(e);
  try {
    t.wrapMeta && pn(t.wrapMeta);
    const n = pn(), r = vt();
    return {
      ...n,
      policy: r,
      session: {
        ...n.expiresAt !== void 0 ? { expiresAt: n.expiresAt } : {},
        strict: r.strictApprovals
      }
    };
  } catch (n) {
    throw De(n, "invalid_wrap_meta");
  }
});
Ie.register("setup", rB);
Ie.register("unlock", iB);
Ie.register("lock", () => (Gs(), Ms(), fn("vault locked"), { ...jt({ broadcast: !0, reason: "manual-lock" }), policy: vt() }));
Ie.register("seal", oB);
Ie.register("sealHdWallet", aB);
Ie.register("reveal", sB);
Ie.register("sign", cB);
Ie.register("approveRelease", dB);
Ie.register("deleteAuthzAssertion", UB);
Ie.register("authorizeSigningPolicyDowngrade", uB);
Ie.register("authorizeStandardReveal", pB);
Ie.register("beginStandardUpgrade", hB);
Ie.register("authorizeStandardUpgrade", wB);
Ie.register("completeStandardUpgrade", gB);
Ie.register("cancelStandardUpgrade", mB);
Ie.register("beginStandardUpgradeKey", bB);
Ie.register("authorizeStandardUpgradeKey", kB);
Ie.register("completeStandardUpgradeKey", xB);
Ie.register("cancelStandardUpgradeKey", _B);
Ie.register("verifyStandardUpgradeKey", SB);
Ie.register("authorizePasskeyRotate", TB);
Ie.register("createReplacementPasskey", OB);
Ie.register("verifyReplacementPasskey", RB);
Ie.register("revokePasskeyRotate", BB);
Ie.register("cancelPasskeyRotate", KB);
Ie.register("resolvePasskeyRotateExpired", $B);
bl(() => fn("vault lifecycle reset"));
bC((e) => {
  e.preservePasskeyRotateCustody || fn("superseded by another vault operation");
});
AI((e) => Ie.emit("vault.state", e));
pC((e) => Ie.emit(e));
await R1();
Ie.start();
window.addEventListener("pagehide", () => {
  Gs(), Ms(), fn("sandbox unloaded"), $I();
});
window.addEventListener("beforeunload", () => {
  fn("passkey rotation interrupted by unload");
});
LB();
zB();
HB();
window.self !== window.top && document.body.classList.add("embedded");
const y1 = globalThis.crypto, NB = { webcrypto: y1 }, w1 = /* @__PURE__ */ Object.freeze(/* @__PURE__ */ Object.defineProperty({
  __proto__: null,
  default: NB,
  webcrypto: y1
}, Symbol.toStringTag, { value: "Module" }));
export {
  N8 as decodeAuthorizationRequest,
  H8 as serializeAuthorizationRequest
};
