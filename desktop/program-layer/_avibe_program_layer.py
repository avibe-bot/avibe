"""Lets a newer Avibe program lie over the one sealed in the desktop Runtime.

`build-runtime-bundle.py` puts this module, its `.pth` line and `roots.json`
into the private Runtime's site-packages. `site` imports it in every
interpreter of that Runtime, whatever started it. When the pointer beside the
Runtime names an installed layer, the layer's directory goes in front of
site-packages, so its `vibe`, `core` and the other packages are imported
instead of the sealed ones. The verified tree itself is never written to.
See docs/plans/program-layer.md.

Nothing of a layer runs unless a signature covers it, at every start and not
only when it was installed:

- the root key sealed in the signed app names the keys layers may be signed
  with (`keys.json`), and one of those signed this layer's list of files;
- every Python file is compared with that list as it is imported;
- a start of the service, the Web UI or the restart supervisor, and of any
  script of the layer, first compares the whole directory, so a page, a
  migration or a script that Python does not import is covered too, and a file
  the list does not name refuses the layer.

An interpreter started with `-S` does not load this module. The wrappers of an
Agent's commands and of a Watch are started so, by the service, from files it
compared when it started.

Anything unsigned, altered, unreadable or unknown selects the sealed program.
This module never raises, because an exception here would be printed by every
interpreter start. It may import only the standard library: it runs before the
program, on every start of every interpreter.
"""

import hashlib
import os
import sys

#: What a layer may ask of this module. A layer that needs more names a higher one.
PROTOCOL = 1
#: The layer a start tries before the pointer names it (`restart_supervisor`), or
#: `sealed`. Read once and removed, so no child process inherits the choice.
TRY_ENV = "AVIBE_PROGRAM_LAYER"
SEALED = "sealed"
#: This many `vibe start` in a row that never became ready select the sealed program.
MAX_FAILED_STARTS = 3
_SITE = os.path.dirname(os.path.abspath(__file__))
#: The root public keys of this sealed Runtime: only a new signed app changes them.
ROOTS_PATH = os.path.join(_SITE, "_avibe_program_layer_roots.json")

_MAX_SMALL = 64 * 1024
_MAX_LIST = 8 * 1024 * 1024
_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-.")

#: The desktop app's `program` directory: `current.json`, `keys.json`, `starts.json`,
#: `layers/<name>.json` (the signed list) and `layers/<name>/`. None outside an
#: installed desktop Runtime.
program_home = None
#: The layer this interpreter imports from; None for the sealed program.
active = None
#: Why the layer the pointer or a try named was not used.
refused = None
#: What a restart asked this interpreter to try instead of the pointer, if anything.
tried = None


class Refused(Exception):
    """A layer that must not run; the message is for the log."""


# ----- signatures -------------------------------------------------------------
# Only public data is handled here, so nothing needs to be constant-time. avault
# holds the private keys and signs (scripts/program_layer.py); this is its
# `ecdsa-secp256k1-der` scheme, checked without starting a process.

_P = 2**256 - 2**32 - 977
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
    1,
)


def _double(point):
    x, y, z = point
    if not y or not z:
        return 0, 1, 0
    ysq = y * y % _P
    s = 4 * x * ysq % _P
    m = 3 * x * x % _P
    x3 = (m * m - 2 * s) % _P
    return x3, (m * (s - x3) - 8 * ysq * ysq) % _P, 2 * y * z % _P


def _add(left, right):
    if not left[2]:
        return right
    if not right[2]:
        return left
    x1, y1, z1 = left
    x2, y2, z2 = right
    z1sq, z2sq = z1 * z1 % _P, z2 * z2 % _P
    u1, u2 = x1 * z2sq % _P, x2 * z1sq % _P
    s1, s2 = y1 * z2sq * z2 % _P, y2 * z1sq * z1 % _P
    if u1 == u2:
        return _double(left) if s1 == s2 else (0, 1, 0)
    h, r = u2 - u1, s2 - s1
    hsq = h * h % _P
    hcu = h * hsq % _P
    v = u1 * hsq % _P
    x3 = (r * r - hcu - 2 * v) % _P
    return x3, (r * (v - x3) - s1 * hcu) % _P, h * z1 * z2 % _P


def _der_integers(signature):
    """The two integers of a strict DER `SEQUENCE { r, s }`."""
    if len(signature) < 8 or signature[0] != 0x30 or signature[1] != len(signature) - 2:
        raise ValueError("signature is not DER")
    values, rest = [], signature[2:]
    for _ in range(2):
        size = rest[1] if len(rest) > 2 and rest[0] == 2 else 0
        body = rest[2 : 2 + size]
        if not size or size > 33 or len(body) != size or body[0] & 0x80 or (size > 1 and not body[0] and not body[1] & 0x80):
            raise ValueError("signature is not DER")
        values.append(int.from_bytes(body, "big"))
        rest = rest[2 + size :]
    if rest:
        raise ValueError("signature is not DER")
    return values


def signature_valid(public_key, digest, signature):
    """Whether `signature` (DER) over the 32-byte `digest` is by this compressed secp256k1 key."""
    if len(public_key) != 33 or public_key[0] not in (2, 3) or len(digest) != 32:
        raise ValueError("not a compressed public key")
    x = int.from_bytes(public_key[1:], "big")
    ysq = (x * x * x + 7) % _P
    y = pow(ysq, (_P + 1) // 4, _P)
    if x >= _P or y * y % _P != ysq:
        raise ValueError("public key is not on the curve")
    key = (x, y if y & 1 == public_key[0] & 1 else _P - y, 1)
    r, s = _der_integers(signature)
    if not 0 < r < _N or not 0 < s < _N:
        return False
    inverse = pow(s, -1, _N)
    a, b = int.from_bytes(digest, "big") * inverse % _N, r * inverse % _N
    both, total = _add(_G, key), (0, 1, 0)
    for bit in range(255, -1, -1):
        total = _double(total)
        pick = (a >> bit & 1) + 2 * (b >> bit & 1)
        if pick:
            total = _add(total, (_G, key, both)[pick - 1])
    if not total[2]:
        return False
    return total[0] * pow(total[2], -2, _P) % _P % _N == r


def digest_to_sign(kind, payload):
    """What avault signs for a `keys`, `layer` or `index` payload: one kind never passes as another."""
    return hashlib.sha256(b"avibe:program-layer:" + kind.encode("ascii") + b":v1\n" + payload).digest()


def opened(kind, raw, keys):
    """The payload of a signed envelope, or `Refused` unless one of `keys` signed exactly these bytes."""
    import base64
    import json

    try:
        envelope = json.loads(raw)
        payload = base64.b64decode(envelope["payload"], validate=True)
        key = keys.get(envelope["key_id"])
        signature = bytes.fromhex(envelope["signature"])
        if envelope["schema_version"] != 1 or key is None:
            raise Refused("the %s is signed by a key this Avibe does not accept" % kind)
        if not signature_valid(bytes.fromhex(key), digest_to_sign(kind, payload), signature):
            raise Refused("the signature of the %s does not match" % kind)
        value = json.loads(payload)
        if not isinstance(value, dict) or value.get("schema_version") != 1 or value.get("kind") != kind:
            raise ValueError("unexpected payload")
        return value
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise Refused("the %s cannot be read (%s)" % (kind, type(exc).__name__)) from None


def _key_map(entries):
    return {entry["key_id"]: entry["public_key"] for entry in entries}


# ----- files ------------------------------------------------------------------


def _read_bytes(path, limit):
    if os.path.islink(path):
        raise Refused("%s is a link" % os.path.basename(path))
    try:
        with open(path, "rb") as handle:
            raw = handle.read(limit + 1)
    except OSError as exc:
        raise Refused("%s cannot be read (%s)" % (os.path.basename(path), type(exc).__name__)) from None
    if len(raw) > limit:
        raise Refused("%s is too large" % os.path.basename(path))
    return raw


def _read_object(path):
    import json

    try:
        value = json.loads(_read_bytes(path, _MAX_SMALL))
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise Refused("%s cannot be read" % os.path.basename(path))
    return value


def _marker():
    return os.path.join(os.path.dirname(os.path.realpath(sys.prefix)), ".avibe-runtime.json")


def sealed_version():
    """The version of the program sealed in this Runtime, from its install marker."""
    return _read_object(_marker()).get("runtime_version")


def _find_home():
    """The app's `program` directory, from this interpreter's own place.

    `<app data>/runtime/[trees.noindex/]<version>/<slot>/python`, as
    `private_runtime.rs` lays it out. The marker at the slot's root exists only
    in an installed Runtime, so a build or a test tree has no layers.
    """
    marker = _marker()
    install_root = os.path.dirname(os.path.dirname(os.path.dirname(marker)))
    if os.path.basename(install_root) == "trees.noindex":
        install_root = os.path.dirname(install_root)
    if os.path.basename(install_root) != "runtime" or not os.path.isfile(marker):
        return None
    return os.path.join(os.path.dirname(install_root), "program")


def signing_keys(home):
    """The keys layers may be signed with now, by the newest word of the root key on this computer."""
    roots = _key_map(_read_object(ROOTS_PATH).get("roots") or ())
    if not roots:
        raise Refused("this Avibe accepts no layers")
    return _key_map(opened("keys", _read_bytes(os.path.join(home, "keys.json"), _MAX_SMALL), roots).get("keys") or ())


class Layer:
    """One installed layer whose list of files is signed for this sealed Runtime."""

    def __init__(self, home, name):
        if not isinstance(name, str) or not 0 < len(name) <= 64 or name[0] == "." or not _NAME_CHARS.issuperset(name):
            raise Refused("the pointer names no layer")
        layers = os.path.join(home, "layers")
        self.root = os.path.join(layers, name)
        if any(os.path.islink(path) for path in (home, layers, self.root)):
            raise Refused("the layer is behind a link")
        self.about = opened("layer", _read_bytes(self.root + ".json", _MAX_LIST), signing_keys(home))
        self.files = self.about.get("files")
        if self.about.get("name") != name or not isinstance(self.files, dict):
            raise Refused("the signed list is another layer's")
        if self.about.get("protocol") != PROTOCOL:
            raise Refused("the layer needs a newer app")
        if sealed_version() not in (self.about.get("over") or ()):
            raise Refused("the layer is not for this app's version")

    def matches(self, path, data):
        """Whether `data`, read from `path`, is what was signed."""
        relative = path[len(self.root) + 1 :].replace(os.sep, "/")
        return self.files.get(relative) == hashlib.sha256(data).hexdigest()

    def check_all(self):
        """Compare the whole directory with the list: nothing altered, nothing missing, nothing added."""
        seen = 0
        for directory, names, files in os.walk(self.root):
            for name in names:
                if os.path.islink(os.path.join(directory, name)):
                    raise Refused("the layer holds a link")
            for name in files:
                path = os.path.join(directory, name)
                if os.path.islink(path):
                    raise Refused("the layer holds a link")
                with open(path, "rb") as handle:
                    if not self.matches(path, handle.read()):
                        raise Refused("%s is not what was signed" % path[len(self.root) + 1 :])
                seen += 1
        if seen != len(self.files):
            raise Refused("files of the layer are missing")


def _import_only_what_was_signed(layer):
    """Import from the layer's directory through its signed list. Native modules are not looked for."""
    from importlib import machinery

    if _SITE not in sys.path:
        # Behind the sealed packages the layer would be named and not run.
        raise Refused("the layer cannot be put before this app's own packages")

    class SignedLoader(machinery.SourceFileLoader):
        def get_data(self, path):
            data = super().get_data(path)
            if layer.matches(path, data):
                return data
            if path.endswith(".pyc"):
                raise OSError("bytecode that was not signed")  # The import goes on with the source.
            raise ImportError("%s is not what was signed" % path, path=path)

        def set_data(self, path, data, *, _mode=0o666):
            return  # The directory stays what was signed.

    prefix = layer.root + os.sep

    def hook(path):
        # The interpreter also asks about the script it is given, and a finder for
        # that would make it look for a package's `__main__` in the file.
        if (path != layer.root and not path.startswith(prefix)) or not os.path.isdir(path):
            raise ImportError("not a directory of the layer", path=path)
        return machinery.FileFinder(path, (SignedLoader, machinery.SOURCE_SUFFIXES))

    sys.path_hooks.insert(0, hook)
    sys.path.insert(sys.path.index(_SITE), layer.root)


# ----- which program ----------------------------------------------------------


def _command():
    return list(getattr(sys, "orig_argv", None) or ())


_SERVICE = os.path.join("vibe", "service_main.py")


def _script_index(command):
    """Where the script stands that this interpreter was given; 0 for `-c`, `-m`, standard input or none."""
    index = 1
    while index < len(command):
        part = command[index]
        if not part.startswith("-"):
            return index
        if part == "-":
            return 0
        if part == "--check-hash-based-pycs":
            index += 1
        elif not part.startswith("--"):
            for place, letter in enumerate(part[1:], 2):
                if letter in "cm":
                    return 0
                if letter in "WX":
                    index += place == len(part)  # Its value is the next argument.
                    break
        index += 1
    return 0


def _same(left, right):
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _script(command, home):
    """The script this interpreter was given, when it belongs to one of the programs: `(program, index)`.

    The service is started as `python <program>/vibe/service_main.py`, by a
    process of that program. Its imports must be that program's too, whatever
    the pointer says by now: a script of one over the packages of another is
    neither. The directories are compared, not their names: a link, a relative
    path or, on a Mac, other capitals lead to the same file. Both the way as it
    was given and where it leads count, so a link out of a layer is that layer's.
    """
    index = _script_index(command)
    if not index:
        return None, 0
    given = command[index]
    layers = os.path.join(home, "layers")
    for below in (os.path.abspath(given), os.path.realpath(given)):
        above = os.path.dirname(below)
        while above != below:
            if _same(above, layers):
                return os.path.basename(below), index
            below, above = above, os.path.dirname(above)
    return (SEALED, index) if _same(given, os.path.join(_SITE, _SERVICE)) else (None, 0)


def _leave_the_script(command, index, name):
    """End this interpreter: it was given a script of a layer that must not run.

    The service is replaced by the sealed one, so a computer keeps its Avibe.
    Nothing else has a sealed counterpart, and Windows cannot replace a process:
    those end, and the next start is sealed throughout.
    """
    service = os.path.join(_SITE, _SERVICE)
    if os.name == "posix" and _same(command[index], os.path.join(program_home, "layers", name, _SERVICE)):
        command[index] = service
        os.environ[TRY_ENV] = SEALED
        os.execv(sys.executable, command)
    os._exit(78)


def _is_start(command):
    return any(command[index : index + 3] == ["-m", "vibe", "start"] for index in range(1, len(command)))


def _is_long_lived(command):
    """The Web UI, the restart supervisor and what starts them and the service.

    The Web UI runs `-c "from vibe.ui_server import run_ui_server; ..."`. The
    service is a script, and every script of a layer is compared like these.
    """
    return (
        _is_start(command)
        or "__restart-supervisor" in command
        or any("run_ui_server" in part for part in command[1:])
    )


def _given_up(home, name, starting):
    """Whether this layer failed to start too often; counts this process when it is a `vibe start`.

    The program clears the count once it is ready. The start that gives up
    raises it past the limit, so what that start launches is sealed too.
    """
    import json

    path = os.path.join(home, "starts.json")
    try:
        seen = _read_object(path)
    except Refused:
        seen = {}
    count = seen.get("count") if seen.get("layer") == name else 0
    count = count if type(count) is int and count >= 0 else 0
    if starting and count <= MAX_FAILED_STARTS:
        count += 1
        partial = "%s.%d" % (path, os.getpid())
        try:
            with open(partial, "w", encoding="utf-8") as handle:
                json.dump({"layer": name, "count": count}, handle)
            os.replace(partial, path)
        except OSError:
            pass  # A full disk must not decide which program runs.
    return count > MAX_FAILED_STARTS


def _use(name, command, *, counted, script=False):
    global active
    layer = Layer(program_home, name)
    if counted and _given_up(program_home, name, _is_start(command)):
        raise Refused("the layer did not become ready in %d starts" % MAX_FAILED_STARTS)
    # A script is read by the interpreter itself, by whatever way it was named: no import would compare it.
    if script or _is_long_lived(command):
        layer.check_all()
    _import_only_what_was_signed(layer)
    active = name


def _select():
    global program_home, tried
    tried = os.environ.pop(TRY_ENV, None)
    program_home = _find_home()
    if program_home is None:
        return
    command = _command()
    program, index = _script(command, program_home)
    if program is not None and program != SEALED:
        try:
            _use(program, command, counted=tried is None, script=True)
        except Exception:  # noqa: BLE001 - whatever is wrong with it, its script must not run
            _leave_the_script(command, index, program)
        return
    if SEALED in (program, tried):
        return
    name = tried
    if name is None:
        pointer = os.path.join(program_home, "current.json")
        if not os.path.lexists(pointer):
            return
        name = _read_object(pointer).get("layer")
    _use(name, command, counted=tried is None)


try:
    _select()
except Exception as _exc:  # noqa: BLE001 - the sealed program always runs; see the module's docstring
    active, refused = None, str(_exc) or type(_exc).__name__
