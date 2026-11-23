#!/usr/bin/env python3
"""
catalog-latest.py - keep `catalogs_to_sync` in sync with an operator catalog index.

Reads `catalogs_to_sync` from a jetlag yq overlay (all.yq by default, under the
`all` section) or a plain yaml vars file (all.yml / all.yaml), pulls the
referenced catalog index image, extracts its file-based catalog (FBC) for each
listed package, and reports pinned vs. latest versions.

Examples:
  ./catalog-latest.py
  ./catalog-latest.py --channel
  ./catalog-latest.py --update
  ./catalog-latest.py --channel --update
  ./catalog-latest.py --yq
  ./catalog-latest.py --yq sync-operator-index-du
  ./catalog-latest.py --yaml --file /path/to/vars.yml
  ./catalog-latest.py --catalog registry.redhat.io/redhat/redhat-operator-index:v4.21
  ./catalog-latest.py --catalog registry.redhat.io/redhat/redhat-operator-index:v4.21 --update
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("error: PyYAML is required (pip install pyyaml / dnf install python3-pyyaml)")

try:
    from yaml import CSafeLoader as _Loader
except ImportError:
    from yaml import SafeLoader as _Loader

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_YQ_FILE = SCRIPT_DIR / "all.yq"
DEFAULT_YAML_FILES = (SCRIPT_DIR / "all.yml", SCRIPT_DIR / "all.yaml")
DEFAULT_YQ_SECTION = "all"
DEFAULT_CACHE_DIR = Path(
    os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")
) / "catalog-latest"

AUTHFILE_CANDIDATES = [
    Path.home() / ".config/containers/auth.json",
    Path(f"/run/user/{os.getuid()}/containers/auth.json"),
    Path.home() / ".docker/config.json",
    Path.home() / "Work/pull-secret.txt",
    Path.home() / "pull-secret.txt",
]


# --------------------------------------------------------------------------
# semver
# --------------------------------------------------------------------------

_SEMVER_RE = re.compile(
    r"^[vV]?(\d+)\.(\d+)\.(\d+)"
    r"(?:-([0-9A-Za-z.-]+))?"
    r"(?:\+([0-9A-Za-z.-]+))?$"
)


def _ident_key(ident: str):
    """Precedence key for one dot-separated pre-release identifier."""
    if ident.isdigit():
        return (0, int(ident), "")
    return (1, 0, ident)


def semver_key(version: str):
    """
    Sortable key implementing semver 2.0 precedence.

    Build metadata is ignored. Versions that are not valid semver sort below
    every valid one (compared lexically among themselves) so a malformed entry
    can never be picked as "latest".
    """
    m = _SEMVER_RE.match((version or "").strip())
    if not m:
        return (0, (0, 0, 0), ((1, 0, version or ""),))
    major, minor, patch, pre, _build = m.groups()
    core = (int(major), int(minor), int(patch))
    if pre is None:
        # No pre-release outranks any pre-release on the same core version.
        pre_key = ((2, 0, ""),)
    else:
        pre_key = tuple(_ident_key(p) for p in pre.split("."))
    return (1, core, pre_key)


def max_version(versions):
    return max(versions, key=semver_key) if versions else None


# --------------------------------------------------------------------------
# input file
# --------------------------------------------------------------------------

def _first_existing(paths):
    for p in paths:
        if p.is_file():
            return p
    return None


def resolve_input_source(file_arg, yq_section, yaml_mode):
    """
    Decide which file to read and whether catalogs_to_sync lives under a yq
    section.

    Returns (path, section_or_None). section is set for yq overlays.
    """
    explicit = Path(file_arg).expanduser() if file_arg else None

    if yq_section is not None:
        path = explicit or DEFAULT_YQ_FILE
        return path, yq_section

    if yaml_mode:
        if explicit:
            return explicit, None
        path = _first_existing(DEFAULT_YAML_FILES)
        if path is None:
            names = " or ".join(p.name for p in DEFAULT_YAML_FILES)
            sys.exit(f"error: no {names} found next to {SCRIPT_DIR}")
        return path, None

    if explicit:
        path = explicit
        if path.suffix.lower() == ".yq":
            return path, DEFAULT_YQ_SECTION
        return path, None

    if DEFAULT_YQ_FILE.is_file():
        return DEFAULT_YQ_FILE, DEFAULT_YQ_SECTION

    path = _first_existing(DEFAULT_YAML_FILES)
    if path is None:
        names = ", ".join(
            [DEFAULT_YQ_FILE.name] + [p.name for p in DEFAULT_YAML_FILES]
        )
        sys.exit(f"error: none of {names} found next to {SCRIPT_DIR}")
    return path, None


def load_catalogs_to_sync(path: Path, section: str | None = None):
    """
    Return the `catalogs_to_sync` list from a yq overlay or yaml vars file.

    When `section` is set (yq), read `data[section]["catalogs_to_sync"]`.
    Otherwise read top-level `data["catalogs_to_sync"]`.
    """
    try:
        data = yaml.load(path.read_text(), Loader=_Loader)
    except FileNotFoundError:
        sys.exit(f"error: vars file not found: {path}")
    except yaml.YAMLError as exc:
        sys.exit(f"error: cannot parse {path}: {exc}")

    if not isinstance(data, dict):
        sys.exit(f"error: {path} does not contain a YAML mapping")

    if section is not None:
        container = data.get(section)
        where = f"{section}.catalogs_to_sync"
        if not isinstance(container, dict):
            sys.exit(f"error: no '{section}:' section in {path}")
    else:
        container = data
        where = "catalogs_to_sync"

    if "catalogs_to_sync" not in container:
        sys.exit(f"error: no '{where}' in {path}")

    catalogs = container["catalogs_to_sync"]
    if not isinstance(catalogs, list) or not catalogs:
        sys.exit(f"error: '{where}' in {path} is empty or not a list")
    return catalogs


# --------------------------------------------------------------------------
# catalog image -> FBC on disk
# --------------------------------------------------------------------------

class CatalogImage:
    """Pulls a catalog index image and extracts per-package FBC directories."""

    def __init__(self, image, authfile=None, cache_dir=DEFAULT_CACHE_DIR,
                 pull=True, configs_dir="/configs", verbose=False):
        self.image = image
        self.authfile = authfile
        self.cache_root = Path(cache_dir)
        self.pull = pull
        self.configs_dir = configs_dir.rstrip("/")
        self.verbose = verbose
        self._container = None
        self._cache = None

    # -- helpers ----------------------------------------------------------

    def _log(self, msg):
        if self.verbose:
            print(f"[catalog-latest] {msg}", file=sys.stderr)

    def _podman(self, *args, check=True, capture=True):
        cmd = ["podman", *args]
        self._log("$ " + " ".join(cmd))
        return subprocess.run(
            cmd,
            check=check,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
        )

    def _auth_args(self):
        return ["--authfile", str(self.authfile)] if self.authfile else []

    # -- lifecycle --------------------------------------------------------

    def prepare(self):
        """Pull the image (unless disabled) and work out the cache directory."""
        if self.pull:
            print(f"Pulling {self.image} ...", file=sys.stderr)
            res = self._podman("pull", *self._auth_args(), self.image,
                               check=False, capture=False)
            if res.returncode != 0:
                sys.exit(
                    f"error: podman pull {self.image} failed.\n"
                    "       Check registry credentials (--authfile) or pass "
                    "--no-pull to use a locally cached image."
                )

        res = self._podman("image", "inspect", "--format", "{{.Digest}}",
                           self.image, check=False)
        if res.returncode != 0:
            sys.exit(
                f"error: image {self.image} is not available locally.\n"
                "       Drop --no-pull so it can be pulled first."
            )
        digest = res.stdout.strip().replace(":", "_")
        self._cache = self.cache_root / digest
        self._cache.mkdir(parents=True, exist_ok=True)
        self._log(f"cache dir: {self._cache}")

    def _ensure_container(self):
        if self._container is None:
            res = self._podman("create", self.image)
            self._container = res.stdout.strip()
            self._log(f"container: {self._container}")
        return self._container

    def close(self):
        if self._container:
            self._podman("rm", "-f", self._container, check=False)
            self._container = None

    def __enter__(self):
        self.prepare()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # -- extraction -------------------------------------------------------

    def package_dir(self, package: str):
        """
        Return the local directory holding `package`'s FBC, or None if the
        package is absent from the catalog. Results are cached per image digest.
        """
        dest = self._cache / package
        marker = self._cache / f".{package}.missing"
        if dest.is_dir():
            return dest
        if marker.exists():
            return None

        ctr = self._ensure_container()
        with tempfile.TemporaryDirectory(dir=self._cache) as tmp:
            res = self._podman(
                "cp", f"{ctr}:{self.configs_dir}/{package}", tmp, check=False
            )
            if res.returncode != 0:
                self._log(f"{package}: not in catalog ({res.stderr.strip()})")
                marker.touch()
                return None
            extracted = Path(tmp) / package
            if not extracted.is_dir():
                marker.touch()
                return None
            shutil.move(str(extracted), str(dest))
        return dest


# --------------------------------------------------------------------------
# FBC parsing
# --------------------------------------------------------------------------

def _iter_fbc_blobs(pkg_dir: Path):
    """Yield every FBC blob (dict) found under a package's config directory."""
    for path in sorted(pkg_dir.rglob("*")):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        try:
            if suffix in (".yaml", ".yml"):
                for doc in yaml.load_all(path.read_text(), Loader=_Loader):
                    if isinstance(doc, dict):
                        yield doc
            elif suffix == ".json":
                # FBC .json files are a stream of concatenated objects.
                text = path.read_text()
                decoder = json.JSONDecoder()
                idx = 0
                end = len(text)
                while idx < end:
                    while idx < end and text[idx].isspace():
                        idx += 1
                    if idx >= end:
                        break
                    obj, idx = decoder.raw_decode(text, idx)
                    if isinstance(obj, dict):
                        yield obj
        except (yaml.YAMLError, ValueError, UnicodeDecodeError) as exc:
            print(f"warning: skipping {path}: {exc}", file=sys.stderr)


def parse_package(pkg_dir: Path, package: str):
    """
    Parse one package's FBC.

    Returns
      defaultChannel  str|None
      channels        {name: [versions...]}        ascending by semver
      deprecations    {'package': msg|None,
                       'channels': {name: msg},
                       'versions': {version: msg}}
    """
    default_channel = None
    bundle_versions = {}      # bundle name -> version
    channel_entries = {}      # channel name -> [bundle names]
    dep_package = None
    dep_channels = {}
    dep_bundles = {}          # bundle name -> message

    for blob in _iter_fbc_blobs(pkg_dir):
        schema = blob.get("schema")
        if schema == "olm.package" and blob.get("name") == package:
            default_channel = blob.get("defaultChannel")
        elif schema == "olm.channel":
            entries = [
                e.get("name") for e in blob.get("entries") or []
                if isinstance(e, dict) and e.get("name")
            ]
            channel_entries.setdefault(blob.get("name"), []).extend(entries)
        elif schema == "olm.bundle":
            name = blob.get("name")
            for prop in blob.get("properties") or []:
                if isinstance(prop, dict) and prop.get("type") == "olm.package":
                    version = (prop.get("value") or {}).get("version")
                    if name and version:
                        bundle_versions[name] = str(version)
        elif schema == "olm.deprecations":
            for ent in blob.get("entries") or []:
                if not isinstance(ent, dict):
                    continue
                ref = ent.get("reference") or {}
                msg = " ".join((ent.get("message") or "").split())
                ref_schema, ref_name = ref.get("schema"), ref.get("name")
                if ref_schema == "olm.package":
                    dep_package = msg
                elif ref_schema == "olm.channel" and ref_name:
                    dep_channels[ref_name] = msg
                elif ref_schema == "olm.bundle" and ref_name:
                    dep_bundles[ref_name] = msg

    channels = {}
    for chan, entries in channel_entries.items():
        if not chan:
            continue
        versions = {bundle_versions[e] for e in entries if e in bundle_versions}
        channels[chan] = sorted(versions, key=semver_key)

    dep_versions = {
        bundle_versions[b]: m for b, m in dep_bundles.items()
        if b in bundle_versions
    }

    return {
        "defaultChannel": default_channel,
        "channels": channels,
        "deprecations": {
            "package": dep_package,
            "channels": dep_channels,
            "versions": dep_versions,
        },
    }


# --------------------------------------------------------------------------
# resolution
# --------------------------------------------------------------------------

def pick_channel(pkg_info, requested, use_newest_channel=False):
    """
    Decide which catalog channel to report for a package.

    use_newest_channel False - stay on the channel pinned in the vars file
    use_newest_channel True  - the channel with the highest version available
    """
    available = pkg_info["channels"]
    if not available:
        return None
    deprecated = pkg_info["deprecations"]["channels"]

    def newest():
        # Prefer a supported channel; only fall back to a deprecated one if
        # every channel in the package is deprecated.
        pool = [c for c in available if c not in deprecated] or list(available)
        return max(
            pool,
            key=lambda c: (semver_key(max_version(available[c]) or ""), c),
        )

    if use_newest_channel:
        return newest()
    if requested in available:
        return requested
    if requested is None:
        # Package is not pinned in the vars file: fall back to the catalog's
        # own defaultChannel, then to whatever channel has the newest build.
        if pkg_info["defaultChannel"] in available:
            return pkg_info["defaultChannel"]
        return newest()
    return None


def resolve(catalogs, image_factory, use_newest_channel=False, verbose=False):
    """
    Walk the catalogs_to_sync structure and attach catalog facts to it.

    Returns a list of
      {'catalog': str, 'packages': [ {...package record...} ]}
    where each package record carries the pinned values from the vars file plus
    what the catalog actually offers.
    """
    results = []
    for entry in catalogs:
        catalog_ref = entry.get("catalog")
        packages = entry.get("packages") or []
        resolved_packages = []

        with image_factory(catalog_ref) as img:
            for pkg in packages:
                name = pkg.get("name")
                pinned_channels = pkg.get("channels") or []
                pinned_name = pinned_channels[0].get("name") if pinned_channels else None
                pinned_min = pinned_channels[0].get("minVersion") if pinned_channels else None
                pinned_max = pinned_channels[0].get("maxVersion") if pinned_channels else None

                record = {
                    "name": name,
                    "had_default_channel": "defaultChannel" in pkg,
                    "pinned_channel": pinned_name,
                    "pinned_min": pinned_min,
                    "pinned_max": pinned_max,
                    "found": False,
                    "channels": {},
                    "catalog_default_channel": None,
                    "channel": None,
                    "latest": None,
                    "status": "MISSING-PKG",
                    "deprecations": {"package": None, "channels": {}, "versions": {}},
                    "channel_deprecated": None,
                    "latest_deprecated": None,
                    "pinned_deprecated": None,
                }

                pkg_dir = img.package_dir(name)
                if pkg_dir is None:
                    resolved_packages.append(record)
                    continue

                info = parse_package(pkg_dir, name)
                record["found"] = True
                record["channels"] = info["channels"]
                record["catalog_default_channel"] = info["defaultChannel"]
                record["deprecations"] = info["deprecations"]
                record["pinned_deprecated"] = info["deprecations"]["versions"].get(
                    pinned_max
                )

                chosen = pick_channel(
                    info, pinned_name, use_newest_channel=use_newest_channel
                )
                record["channel"] = chosen
                if chosen is None:
                    record["status"] = "MISSING-CHAN"
                    resolved_packages.append(record)
                    continue

                dep_versions = info["deprecations"]["versions"]
                record["channel_deprecated"] = info["deprecations"]["channels"].get(
                    chosen
                )
                # Never advertise a deprecated bundle as "latest" unless every
                # version in the channel is deprecated.
                in_channel = info["channels"][chosen]
                supported = [v for v in in_channel if v not in dep_versions]
                latest = max_version(supported) or max_version(in_channel)
                record["latest"] = latest
                record["latest_deprecated"] = dep_versions.get(latest)
                if latest is None:
                    record["status"] = "EMPTY-CHAN"
                elif pinned_name is None or pinned_max is None:
                    record["status"] = "NEW"
                elif chosen != pinned_name:
                    record["status"] = "CHANNEL-MOVED"
                elif latest == pinned_max == pinned_min:
                    record["status"] = "OK"
                else:
                    record["status"] = "OUTDATED"
                resolved_packages.append(record)

        results.append({"catalog": catalog_ref, "packages": resolved_packages})
    return results


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------

STATUS_NOTE = {
    "OK": "up to date",
    "NEW": "not pinned in the vars file",
    "OUTDATED": "newer version available",
    "CHANNEL-MOVED": "channel differs from the pinned one",
    "MISSING-PKG": "package not found in catalog",
    "MISSING-CHAN": "pinned channel not found in catalog",
    "EMPTY-CHAN": "channel has no resolvable bundle versions",
}


def print_latest(results, use_color=True):
    def colorize(text, status):
        if not use_color:
            return text
        code = {
            "OK": "32",
            "OUTDATED": "33",
            "CHANNEL-MOVED": "33",
            "NEW": "36",
        }.get(status, "31")
        return f"\033[{code}m{text}\033[0m"

    for cat in results:
        print(f"\nCatalog: {cat['catalog']}")
        rows = cat["packages"]
        if not rows:
            print("  (no packages)")
            continue

        headers = ("PACKAGE", "CHANNEL", "PINNED", "LATEST", "STATUS")
        cells = [
            (
                r["name"] or "-",
                r["channel"] or r["pinned_channel"] or "-",
                r["pinned_max"] or "-",
                r["latest"] or "-",
                r["status"],
            )
            for r in rows
        ]
        widths = [
            max(len(h), max((len(c[i]) for c in cells), default=0))
            for i, h in enumerate(headers)
        ]
        line = "  " + "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
        print(line)
        print("  " + "  ".join("-" * widths[i] for i in range(len(headers))))
        for row, rec in zip(cells, rows):
            text = "  " + "  ".join(
                row[i].ljust(widths[i]) for i in range(len(headers))
            )
            print(colorize(text.rstrip(), rec["status"]))

        # OUTDATED is already obvious from the table; only annotate the rest.
        warnings = []
        for r in rows:
            if r["status"] not in ("OK", "OUTDATED"):
                warnings.append(
                    f"{r['name']}: {STATUS_NOTE.get(r['status'], r['status'])}")
            if r["deprecations"]["package"]:
                warnings.append(
                    f"{r['name']}: PACKAGE DEPRECATED - {r['deprecations']['package']}")
            if r["channel_deprecated"] is not None:
                warnings.append(
                    f"{r['name']}: channel {r['channel']} is DEPRECATED"
                    + (f" - {r['channel_deprecated']}" if r["channel_deprecated"] else ""))
            if r["pinned_deprecated"] is not None:
                warnings.append(
                    f"{r['name']}: pinned {r['pinned_max']} is DEPRECATED"
                    + (f" - {r['pinned_deprecated']}" if r["pinned_deprecated"] else ""))
            if r["latest_deprecated"] is not None:
                warnings.append(
                    f"{r['name']}: every version in {r['channel']} is deprecated")
        if warnings:
            print()
            for w in warnings:
                print(f"  ! {w}")

        counts = {}
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print("\n  " + ", ".join(
            f"{v} {k.lower()}" for k, v in sorted(counts.items())
        ))


def render_yaml(results, keep_unresolved=True):
    """Emit a copy-pasteable catalogs_to_sync block pinned to latest versions."""
    out = ["catalogs_to_sync:"]
    for cat in results:
        out.append(f"  - catalog: {cat['catalog']}")
        out.append("    packages:")
        for r in cat["packages"]:
            resolved = r["latest"] is not None and r["channel"] is not None
            if not resolved:
                if not keep_unresolved:
                    continue
                # Keep the old pin so the block stays usable, but flag it.
                chan = r["pinned_channel"]
                version = r["pinned_max"]
                note = f"  # UNRESOLVED: {STATUS_NOTE.get(r['status'], r['status'])}"
                if chan is None or version is None:
                    out.append(f"      # {r['name']}: {STATUS_NOTE.get(r['status'])}")
                    continue
            else:
                chan = r["channel"]
                version = r["latest"]
                note = ""

            if resolved:
                if r["deprecations"]["package"]:
                    out.append(f"      # WARNING: package {r['name']} is deprecated "
                               f"in this catalog")
                if r["channel_deprecated"] is not None:
                    out.append(f"      # WARNING: channel {chan} is deprecated "
                               f"in this catalog")
                if r["latest_deprecated"] is not None:
                    out.append(f"      # WARNING: {version} is a deprecated bundle")
            out.append(f"      - name: {r['name']}{note}")
            if r["had_default_channel"]:
                out.append(f"        defaultChannel: {chan}")
            out.append("        channels:")
            out.append(f"          - name: {chan}")
            out.append(f"            minVersion: {version}")
            out.append(f"            maxVersion: {version}")
    return "\n".join(out)


# --------------------------------------------------------------------------
# in-place update
# --------------------------------------------------------------------------

TOP_LEVEL_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*:")
INDENTED_KEY_RE = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_.-]*)\s*:")


def _leading_ws(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def indent_block(block: str, prefix: str) -> str:
    """Prefix every non-empty line of `block` with `prefix`."""
    if not prefix:
        return block
    out = []
    for line in block.splitlines():
        out.append(prefix + line if line.strip() else line)
    return "\n".join(out)


def splice_block(text: str, new_block: str, key: str = "catalogs_to_sync",
                 section: str | None = None):
    """
    Replace the `key:` block in `text` with `new_block`, leaving every other
    line - including comments and commented-out alternatives - untouched.

    When `section` is set, replace the indented `key:` under that top-level
    section (e.g. `all:` → `  catalogs_to_sync:`). `new_block` must already
    include the correct indentation.

    A YAML round-trip would drop the comments in these overlay files, so the
    edit is done at the text level.
    """
    lines = text.splitlines(keepends=True)
    start = None
    block_indent = ""

    if section is None:
        for i, line in enumerate(lines):
            m = TOP_LEVEL_KEY_RE.match(line)
            if m and m.group(1) == key:
                start = i
                block_indent = ""
                break
        if start is None:
            raise KeyError(f"no top-level '{key}:' key found")
    else:
        section_idx = None
        for i, line in enumerate(lines):
            m = TOP_LEVEL_KEY_RE.match(line)
            if m and m.group(1) == section:
                section_idx = i
                break
        if section_idx is None:
            raise KeyError(f"no top-level '{section}:' key found")

        for i in range(section_idx + 1, len(lines)):
            line = lines[i]
            if not line.strip():
                continue
            if not line[0].isspace():
                break
            m = INDENTED_KEY_RE.match(line)
            if m and m.group(2) == key:
                start = i
                block_indent = m.group(1)
                break
        if start is None:
            raise KeyError(f"no '{key}:' under '{section}:' found")

    end = len(lines)
    for i in range(start + 1, len(lines)):
        line = lines[i]
        if not line.strip():
            continue
        # End when indentation drops to the key's level or less (or column 0).
        if len(_leading_ws(line)) <= len(block_indent):
            end = i
            break

    # Don't swallow blank lines that separate this block from the next section.
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1

    replacement = new_block.rstrip("\n") + "\n"
    return "".join(lines[:start]) + replacement + "".join(lines[end:])


def _section_key_indent(text: str, section: str, key: str = "catalogs_to_sync"):
    """Return the whitespace prefix of `key:` under top-level `section`, or '  '."""
    lines = text.splitlines()
    section_idx = None
    for i, line in enumerate(lines):
        m = TOP_LEVEL_KEY_RE.match(line)
        if m and m.group(1) == section:
            section_idx = i
            break
    if section_idx is None:
        return "  "
    for line in lines[section_idx + 1:]:
        if not line.strip():
            continue
        if not line[0].isspace():
            break
        m = INDENTED_KEY_RE.match(line)
        if m and m.group(2) == key:
            return m.group(1)
    return "  "


def write_in_place(vars_path: Path, new_block: str, backup_dir: Path | None,
                   section: str | None = None):
    """Back up `vars_path`, then splice the new block into it atomically."""
    original = vars_path.read_text()

    if section is not None:
        new_block = indent_block(
            new_block, _section_key_indent(original, section)
        )

    updated = splice_block(original, new_block, section=section)

    if updated == original:
        return None, False

    backup = None
    if backup_dir is not None:
        from datetime import datetime
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = backup_dir / f"{vars_path.name}.bak.{stamp}"
        shutil.copy2(vars_path, backup)

    tmp = vars_path.with_name(vars_path.name + ".tmp")
    tmp.write_text(updated)
    shutil.copymode(vars_path, tmp)
    os.replace(tmp, vars_path)
    return backup, True


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------

def detect_authfile(explicit):
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file():
            sys.exit(f"error: authfile not found: {p}")
        return p
    for cand in AUTHFILE_CANDIDATES:
        if cand.is_file():
            return cand
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Report latest operator versions for the packages listed "
                    "in a jetlag catalogs_to_sync block.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Examples:")[-1].strip(),
    )

    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument(
        "--yq", nargs="?", const=DEFAULT_YQ_SECTION, default=None,
        metavar="SECTION",
        help=f"read a yq overlay (default file: {DEFAULT_YQ_FILE.name}); "
             f"optional SECTION defaults to '{DEFAULT_YQ_SECTION}'",
    )
    fmt.add_argument(
        "--yaml", action="store_true",
        help=f"read a yaml vars file (default: "
             f"{DEFAULT_YAML_FILES[0].name} or {DEFAULT_YAML_FILES[1].name}); "
             f"catalogs_to_sync is top-level",
    )
    parser.add_argument(
        "--file",
        help="path to the yq/yaml file (overrides the default for --yq/--yaml "
             "or auto-detect)",
    )
    parser.add_argument(
        "--update", action="store_true",
        help="update the vars file in place, pinning every package to its "
             "latest version (backs up first)",
    )
    parser.add_argument(
        "--catalog",
        help="override the catalog index image; with --update, also write it",
    )
    parser.add_argument(
        "--channel", action="store_true",
        help="also check for a newer channel; with --update, bump channel "
             "and version to the newest",
    )
    parser.add_argument("-p", "--packages",
                        help="comma-separated package subset to inspect")
    parser.add_argument("--authfile",
                        help="registry auth file (default: podman auth, then "
                             "~/.docker/config.json, then ~/Work/pull-secret.txt)")
    parser.add_argument("--no-pull", action="store_true",
                        help="use the locally cached image, do not pull")
    parser.add_argument("--configs-dir", default="/configs",
                        help="FBC root inside the index image (default: /configs)")
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR),
                        help=f"extracted FBC cache (default: {DEFAULT_CACHE_DIR})")
    parser.add_argument("--clear-cache", action="store_true",
                        help="drop the extracted FBC cache before running")
    parser.add_argument("--backup-dir", default=None,
                        help="where --update puts the backup "
                             "(default: Backups/ next to the vars file)")
    parser.add_argument("--no-backup", action="store_true",
                        help="skip the backup that --update normally takes")
    parser.add_argument("--diff", action="store_true",
                        help="with --update, show a unified diff of the change")
    parser.add_argument("--no-color", action="store_true", help="disable colors")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="log podman commands to stderr")
    args = parser.parse_args(argv)

    if shutil.which("podman") is None:
        sys.exit("error: podman not found in PATH")

    if args.clear_cache and Path(args.cache_dir).is_dir():
        shutil.rmtree(args.cache_dir)

    vars_path, section = resolve_input_source(args.file, args.yq, args.yaml)
    catalogs = load_catalogs_to_sync(vars_path, section)

    if args.catalog:
        for entry in catalogs:
            entry["catalog"] = args.catalog

    if args.packages:
        wanted = {p.strip() for p in args.packages.split(",") if p.strip()}
        known = {
            p.get("name")
            for entry in catalogs
            for p in entry.get("packages") or []
        }
        unknown = wanted - known
        for entry in catalogs:
            entry["packages"] = [
                p for p in entry.get("packages") or [] if p.get("name") in wanted
            ]
        # Packages not in the vars file are still inspectable, with no pin.
        if unknown and catalogs:
            catalogs[0]["packages"] = (catalogs[0].get("packages") or []) + [
                {"name": n} for n in sorted(unknown)
            ]

    authfile = detect_authfile(args.authfile)
    if args.verbose and authfile:
        print(f"[catalog-latest] authfile: {authfile}", file=sys.stderr)

    def image_factory(ref):
        return CatalogImage(
            image=ref,
            authfile=authfile,
            cache_dir=args.cache_dir,
            pull=not args.no_pull,
            configs_dir=args.configs_dir,
            verbose=args.verbose,
        )

    if args.update and args.packages:
        sys.exit(
            "error: --update with --packages would drop every package you did "
            "not list.\n       Run --update without --packages."
        )

    results = resolve(
        catalogs, image_factory,
        use_newest_channel=args.channel,
        verbose=args.verbose,
    )

    print_latest(results, use_color=not args.no_color and sys.stdout.isatty())

    if args.update:
        block = render_yaml(results)
        backup_dir = None if args.no_backup else (
            Path(args.backup_dir).expanduser() if args.backup_dir
            else vars_path.parent / "Backups"
        )
        before = vars_path.read_text()
        try:
            backup, changed = write_in_place(
                vars_path, block, backup_dir, section=section
            )
        except KeyError as exc:
            sys.exit(f"error: {exc} in {vars_path}")

        if not changed:
            print(f"\n{vars_path}: already up to date, nothing written")
        else:
            if args.diff:
                import difflib
                sys.stdout.writelines(difflib.unified_diff(
                    before.splitlines(keepends=True),
                    vars_path.read_text().splitlines(keepends=True),
                    fromfile=f"a/{vars_path.name}",
                    tofile=f"b/{vars_path.name}",
                ))
                print()

            bumped = [r for cat in results for r in cat["packages"]
                      if r["status"] in ("OUTDATED", "CHANNEL-MOVED")]
            print(f"\n{vars_path}: updated {len(bumped)} package(s)")
            for r in bumped:
                arrow = f"{r['pinned_max']} -> {r['latest']}"
                if r["status"] == "CHANNEL-MOVED":
                    arrow += (
                        f"  (channel {r['pinned_channel']} -> {r['channel']})"
                    )
                print(f"  {r['name']}: {arrow}")
            unresolved = [
                r for cat in results for r in cat["packages"]
                if r["latest"] is None or r["channel"] is None
            ]
            for r in unresolved:
                print(f"  ! {r['name']}: left unchanged "
                      f"({STATUS_NOTE.get(r['status'], r['status'])})")
            print(
                f"Backup: {backup}" if backup
                else "Backup: skipped (--no-backup)"
            )

    drifted = any(
        r["status"] not in ("OK", "NEW")
        for cat in results for r in cat["packages"]
    )
    return 1 if drifted else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
