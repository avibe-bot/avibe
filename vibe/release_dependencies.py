"""Resolve the *target* wheel and its release constraints before installation.

Stdlib-only: install.sh embeds this module so bootstrap needs no installed Avibe.
No package code is imported, and no archive members are extracted to disk.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

CONSTRAINT_MEMBER = "vibe/dependency_constraints.txt"
PYPI_METADATA = "https://pypi.org/pypi/avibe-os/{version}json"
#: The release list the layer key signed. index/releases.json beside it lists the
#: same without a signature, for Avibes that read no other; nothing here trusts it.
RELEASE_LIST = "https://dl.avibe.bot/index/releases.signed.json"
#: Without a version named and with PyPI silent, the signed list's newest release is
#: taken, and none below this one or the running one: an old list has a true
#: signature too. Raised with each stable (docs/release.md).
OLDEST_FIRST_INSTALL = "3.3.0"
MAX_WHEEL_BYTES = 256 * 1024 * 1024
MAX_METADATA_BYTES = 8 * 1024 * 1024


def _get(url: str, limit: int) -> bytes:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("Release downloads require HTTPS")
    request = urllib.request.Request(url, headers={"User-Agent": "Avibe-release-installer"})
    with urllib.request.urlopen(request, timeout=120) as response:
        if urllib.parse.urlsplit(response.url).scheme != "https":
            raise ValueError("Release download redirected away from HTTPS")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Release download exceeds size limit")
    return data


class Refused(Exception):
    """A signed document that must not be used; the message is for the log."""


class WrongFile(ValueError):
    """A downloaded wheel is not the one its release names. Another proxy or index does not help."""


# BEGIN GENERATED SIGNATURE CHECK
ROOTS = {
    "program-layer-root-1": "038c1aac0604aa08334105f9ab2b4f15c1c1409d6a94a207309e300f86b73c2662",
}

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
# END GENERATED SIGNATURE CHECK


def signed_releases(raw: bytes) -> dict:
    """The release list, or `ValueError` unless a key named by our root signed exactly these bytes.

    The mirror only carries it: which wheels are ours is decided by the signature.
    `keys_version` and `sequence` say how new it is, for a caller that remembers
    the last one it read.
    """
    try:
        statement = opened("keys", json.dumps(json.loads(raw)["keys"]), ROOTS)
        value = opened("releases", raw, _key_map(statement["keys"]))
        age = [statement["version"], value["sequence"]]
        if value["repository"] != "avibe-bot/avibe" or not isinstance(value["releases"], list):
            raise Refused("the release list is not Avibe's")
        if not all(type(number) is int and number > 0 for number in age):
            raise Refused("the release list does not say how new it is")
    except Refused as exc:
        raise ValueError(str(exc)) from None
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"the release list cannot be read ({type(exc).__name__})") from None
    return {**value, "keys_version": age[0]}


# Keep the bootstrap's stdlib-only grammar aligned with
# scripts/release_package_version.py (contract-tested below).
_VERSION_PATTERN = re.compile(
    r"^(?P<release>[0-9]+\.[0-9]+\.[0-9]+)"
    r"(?:[.-]?(?P<phase>a|b|rc|dev)(?P<phase_number>[0-9]+))?"
    r"(?:\.post(?P<post_number>[0-9]+))?$"
)


def _public_version(value: str) -> tuple[str, tuple[int, ...], bool] | None:
    match = _VERSION_PATTERN.fullmatch(value)
    if not match or (match["phase"] == "dev" and match["post_number"] is not None):
        return None
    release = tuple(map(int, match["release"].split(".")))
    phase, number = match["phase"], int(match["phase_number"] or 0)
    post = int(match["post_number"]) if match["post_number"] is not None else -1
    canonical = ".".join(map(str, release))
    if phase:
        canonical += ("." if phase == "dev" else "") + phase + str(number)
    if post >= 0:
        canonical += f".post{post}"
    # Development < alpha < beta < RC < final; post releases follow their base.
    key = (*release, {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4}[phase], number, post)
    return canonical, key, phase is None


def _official_wheel(version: str | None, running: str = "") -> tuple[str, str]:
    """PyPI first; the signed release list on our mirror is an independent route.

    Without a version named, neither leads below the ``running`` one.
    """
    try:
        metadata = json.loads(_get(PYPI_METADATA.format(version=f"{version}/" if version else ""), MAX_METADATA_BYTES))
        wheels = [f for f in metadata["urls"] if f["filename"].endswith("-py3-none-any.whl") and not f.get("yanked")]
        if len(wheels) != 1:
            raise ValueError("Expected one non-yanked universal Avibe wheel")
        newest, known = (_public_version(name) for name in (wheels[0]["filename"].split("-")[1], running))
        if version is None and newest and known and newest[1] < known[1]:
            raise ValueError("PyPI names no release as new as the running one")
        return wheels[0]["url"], wheels[0]["digests"]["sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        return _mirror_wheel(version, running)


def _mirror_wheel(version: str | None, running: str = "") -> tuple[str, str]:
    metadata = signed_releases(_get(RELEASE_LIST, MAX_METADATA_BYTES))
    candidates = []
    for release in metadata.get("releases", []):
        tag = release.get("tag", "")
        if not isinstance(tag, str) or not tag.startswith(("v", "gh-v")):
            continue
        parsed = _public_version(tag.removeprefix("gh-v").removeprefix("v"))
        if parsed is None:
            continue
        selected, key, stable = parsed
        if tag.startswith("v") and tag != f"v{selected}":
            continue
        requested = _public_version(version) if version is not None else None
        if version is not None and (requested is None or selected != requested[0]):
            continue
        if version is None and (not stable or not tag.startswith("v") or release.get("prerelease")):
            continue
        for asset in release.get("assets", []):
            if asset.get("name") == f"avibe_os-{selected}-py3-none-any.whl":
                # The list supplies digests, never an arbitrary download host.
                url = "https://dl.avibe.bot/releases/" + urllib.parse.quote(tag, safe="") + "/" + asset["name"]
                candidates.append((key, url, asset["sha256"]))
    if not candidates:
        raise ValueError("No matching official Avibe release wheel")
    key, url, digest = max(candidates)
    oldest = [known[1] for known in map(_public_version, (OLDEST_FIRST_INSTALL, running)) if known]
    if version is None and key < max(oldest):
        raise ValueError("The release list names no release as new as this Avibe or its installer")
    return url, digest


def prepare_release(spec: str, destination: Path, running: str = "") -> tuple[str, Path | None]:
    """Return a local wheel and its constraints, with explicit legacy compatibility.

    ``running`` is the version an upgrade starts from; the mirror never leads below it.

    Only old published versions (<=3.2.5) may omit constraints. Source/editable
    installs are developer-owned and retain their existing package-manager path.
    """
    destination.mkdir(parents=True, exist_ok=True)
    direct = re.fullmatch(r"avibe[-_]os\s*@\s*(https://\S+)", spec)
    if direct:
        spec = direct[1]
    match = re.fullmatch(r"avibe[-_]os(?:==([0-9][A-Za-z0-9.+-]*))?", spec)
    parsed = urllib.parse.urlsplit(spec)
    local = Path(spec).expanduser()
    if match:
        url, digest = _official_wheel(match[1], running)
    elif parsed.scheme == "https" and parsed.path.endswith(".whl"):
        url = urllib.parse.urlunsplit(parsed._replace(fragment=""))
        digest = urllib.parse.parse_qs(parsed.fragment).get("sha256", [None])[0]
    elif local.is_file() and local.suffix == ".whl":
        url, digest = "", None
    else:
        # No default fallback ever enters this path. Explicit development sources
        # remain supported, and cannot be mislabeled a locked release install.
        return spec, None

    if url:
        try:
            data = _get(url, MAX_WHEEL_BYTES)
        except OSError:
            if not match or urllib.parse.urlsplit(url).hostname == "dl.avibe.bot":
                raise
            # Metadata can be reachable while the artifact CDN is not. Our mirror then
            # carries the same file, and the digest stays the one PyPI gave.
            name = Path(urllib.parse.urlsplit(url).path).name
            selected = name.removeprefix("avibe_os-").removesuffix("-py3-none-any.whl")
            url = f"https://dl.avibe.bot/releases/v{selected}/{name}"
            data = _get(url, MAX_WHEEL_BYTES)
        if (match or digest is not None) and (
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or hashlib.sha256(data).hexdigest() != digest
        ):
            raise WrongFile("Avibe wheel SHA-256 mismatch")
        name = Path(urllib.parse.urlsplit(url).path).name
        if not re.fullmatch(r"avibe_os-[A-Za-z0-9_.+!-]+-py3-none-any\.whl", name):
            raise ValueError("Expected a universal avibe-os wheel")
        wheel = destination / name
        wheel.write_bytes(data)
    else:
        wheel = local.resolve()

    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        metadata_names = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(metadata_names) != 1 or archive.getinfo(metadata_names[0]).file_size > MAX_METADATA_BYTES:
            raise ValueError("Invalid Avibe wheel metadata")
        from email.parser import BytesParser
        metadata = BytesParser().parsebytes(archive.read(metadata_names[0]))
        if metadata.get("Name", "").lower().replace("_", "-") != "avibe-os":
            raise ValueError("Expected an avibe-os wheel")
        version = metadata.get("Version", "")
        if match and match[1]:
            requested = _public_version(match[1])
            if version != (requested[0] if requested else match[1]):
                raise ValueError("Avibe wheel version does not match the requested release")
        if CONSTRAINT_MEMBER not in names:
            legacy = _public_version(version)
            if legacy is not None and legacy[1] <= _public_version("3.2.5")[1]:
                return str(wheel), None
            raise ValueError("Avibe release wheel is missing dependency constraints")
        info = archive.getinfo(CONSTRAINT_MEMBER)
        if info.file_size > MAX_METADATA_BYTES or names.count(CONSTRAINT_MEMBER) != 1:
            raise ValueError("Invalid release constraints")
        content = archive.read(info).decode("utf-8")
        # Refuse pip options, URLs and includes in this installer-owned file.
        requirements = content.replace("\\\n", "").splitlines()
        count = 0
        for line in requirements:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if not re.match(r"[A-Za-z0-9][A-Za-z0-9_.-]*==[A-Za-z0-9_.+!-]+(?:\s|;|$)", line):
                raise ValueError("Release constraints must contain exact registry pins")
            if re.search(r"--(?!hash=sha256:[0-9a-f]{64}(?:\s|$))", line):
                raise ValueError("Unexpected option in release constraints")
            count += 1
        if not count:
            raise ValueError("Empty release dependency constraints")
    constraints = destination / "dependency_constraints.txt"
    constraints.write_text(content, encoding="utf-8")
    return str(wheel), constraints


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("spec")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    spec, constraints = prepare_release(args.spec, args.destination)
    (args.destination / "package-spec").write_text(spec, encoding="utf-8")
    (args.destination / "constraints-path").write_text(str(constraints) if constraints else "", encoding="utf-8")


if __name__ == "__main__":
    main()
