#!/usr/bin/env python3
"""Bump pinned ArtCraft releases to the latest upstream tags.

Reads the release table in flake.nix and the solidcraft pin in solidcraft.nix,
asks each upstream repo for its newest tag, and rewrites the pin: version,
date, rev, fetchFromGitHub hash, and the Cargo.lock-derived outputHashes /
unusedPatches / dedupe entries.

Tag policy: stable semver tags (vX.Y.Z) win. Repos that have never cut a
stable tag (boxcraft, loopcraft) fall back to their newest nightly tag, which
is compared by rev so each new nightly rolls the pin.

Requires: git, nix (for `nix store prefetch-file --unpack`), python >= 3.11
(tomllib). GITHUB_TOKEN is optional (raises the REST API rate limit for commit
dates); the public API is enough for a 23-app run.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLAKE = ROOT / "flake.nix"
SOLID = ROOT / "solidcraft.nix"

STABLE_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
NIGHTLY_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)-nightly\.(\d{8})\.(\d+)")


def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


# ---------------------------------------------------------------- GitHub API

def gh_get(path: str):
    req = urllib.request.Request(
        f"https://api.github.com/{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "artcraft-nix-bump",
        },
    )
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


_date_cache: dict[tuple[str, str, str], str] = {}


def commit_date(owner: str, repo: str, rev: str) -> str:
    key = (owner, repo, rev)
    if key not in _date_cache:
        d = gh_get(f"repos/{owner}/{repo}/commits/{rev}")
        _date_cache[key] = d["commit"]["committer"]["date"][:10]
    return _date_cache[key]


# ------------------------------------------------------------------ git tags

_tags_cache: dict[tuple[str, str], dict[str, str]] = {}


def list_tags(owner: str, repo: str) -> dict[str, str]:
    """tag name -> commit sha (peeled for annotated tags)."""
    key = (owner, repo)
    if key not in _tags_cache:
        out = run(["git", "ls-remote", "--tags", f"https://github.com/{owner}/{repo}"])
        tags: dict[str, str] = {}
        for line in out.splitlines():
            sha, ref = line.split("\t")
            name = ref.removeprefix("refs/tags/")
            if name.endswith("^{}"):
                tags[name[:-3]] = sha
            else:
                tags.setdefault(name, sha)
        _tags_cache[key] = tags
    return _tags_cache[key]


def parse_version(v: str) -> tuple[int, int, int]:
    return tuple(int(x) for x in v.split("."))


def pick_candidate(tags: dict[str, str]):
    """Return (version, tag, rev, prerelease) for the newest acceptable tag."""
    stable = []
    nightly = []
    for tag, rev in tags.items():
        m = STABLE_RE.match(tag)
        if m:
            stable.append(((int(m[1]), int(m[2]), int(m[3])), tag, rev))
            continue
        m = NIGHTLY_RE.match(tag)
        if m:
            nightly.append(
                (
                    (int(m[1]), int(m[2]), int(m[3])),
                    m[4],
                    int(m[5]),
                    tag,
                    rev,
                )
            )
    if stable:
        stable.sort()
        (ver, tag, rev) = stable[-1]
        return ".".join(map(str, ver)), tag, rev, False
    if nightly:
        nightly.sort()
        (ver, _date, _seq, tag, rev) = nightly[-1]
        return ".".join(map(str, ver)), tag, rev, True
    return None


# ------------------------------------------------------------------ prefetch

_prefetch_cache: dict[tuple[str, str], tuple[str, str]] = {}


def archive_url(url: str, rev: str) -> str:
    u = url.rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    if "github.com/" in u:
        path = u.split("github.com/", 1)[1]
        return f"https://github.com/{path}/archive/{rev}.tar.gz"
    raise RuntimeError(f"no archive URL for git host: {url}")


_NIX32_ALPHABET = "0123456789abcdfghijklmnpqrsvwxyz"


def nix32_to_sri(b32: str) -> str:
    """Convert a 32-char nix base32 sha256 digest to an SRI sha256-... string."""
    raw = bytearray()
    acc = 0
    bits = 0
    for ch in reversed(b32):
        acc |= _NIX32_ALPHABET.index(ch) << bits
        bits += 5
        while bits >= 8:
            raw.append(acc & 0xFF)
            acc >>= 8
            bits -= 8
    if acc:
        raw.append(acc)
    if len(raw) != 32:
        raise ValueError(f"not a sha256 nix32 digest: {b32!r}")
    return "sha256-" + base64.b64encode(bytes(raw)).decode()


def prefetch(url: str, rev: str) -> tuple[str, str]:
    """(NAR hash of unpacked tree, store path of unpacked tree)."""
    key = (url, rev)
    if key not in _prefetch_cache:
        # nix-prefetch-url --unpack rather than `nix store prefetch-file --unpack`:
        # prefetch-file stalls/times out on multi-hundred-MB tarballs
        # (solidcraft is ~370 MB), nix-prefetch-url streams them fine.
        # The unpacked hash equals fetchFromGitHub/fetchgit's NAR hash.
        # GitHub's CDN occasionally stalls a parallel connection; retry.
        last_err = ""
        for attempt in range(3):
            try:
                r = subprocess.run(
                    ["nix-prefetch-url", "--unpack", archive_url(url, rev)],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
            except subprocess.TimeoutExpired:
                last_err = "timed out after 300s"
                continue
            if r.returncode != 0:
                last_err = r.stderr.strip()
                continue
            b32 = r.stdout.strip().splitlines()[-1]
            m = re.search(r"path is '([^']+)'", r.stderr)
            if not m:
                last_err = f"no store path in output: {r.stderr}"
                continue
            _prefetch_cache[key] = (nix32_to_sri(b32), m.group(1))
            return _prefetch_cache[key]
        raise RuntimeError(f"nix-prefetch-url {url}@{rev}: {last_err}")
    return _prefetch_cache[key]


def prefetch_source(owner: str, repo: str, rev: str) -> tuple[str, str]:
    return prefetch(f"https://github.com/{owner}/{repo}", rev)


# --------------------------------------------------------------- Cargo.lock

def read_lock(src_path: str) -> dict:
    with open(Path(src_path) / "Cargo.lock", "rb") as f:
        return tomllib.load(f)


def lock_git_deps(lock: dict) -> list[dict]:
    """All git dependencies as {name, version, url, rev, key}."""
    deps = []
    for p in lock.get("package", []):
        src = p.get("source", "")
        if not src.startswith("git+"):
            continue
        m = re.match(r"^git\+([^?#]+)(?:\?rev=([0-9a-f]+))?#([0-9a-f]+)$", src)
        if not m:
            raise RuntimeError(f"unparsed git source: {src}")
        url, rev, sha = m.groups()
        deps.append(
            {
                "name": p["name"],
                "version": p["version"],
                "url": url,
                "rev": rev or sha,
                "key": f"{p['name']}-{p['version']}",
            }
        )
    return deps


def lock_unused_patches(lock: dict) -> dict[str, str]:
    """name-version -> crate name for [[patch.unused]] entries."""
    out = {}
    for p in lock.get("patch", {}).get("unused", []):
        out[f"{p['name']}-{p['version']}"] = p["name"]
    return out


def url_owner_repo(url: str) -> tuple[str, str]:
    u = url.rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    parts = u.split("github.com/", 1)[1].split("/")
    return parts[0], parts[1]


def choose_old_new(url: str, revs: list[str], existing: dict | None) -> tuple[str, str]:
    if existing and existing.get("url") == url and set(revs) == {
        existing.get("old"),
        existing.get("new"),
    }:
        return existing["old"], existing["new"]
    owner, repo = url_owner_repo(url)
    dated = [(commit_date(owner, repo, r), r) for r in revs]
    dated.sort()
    return dated[0][1], dated[-1][1]


def compute_dedupe(deps: list[dict], existing: list[dict]) -> list[dict]:
    """Find name-version git deps pinned at >1 rev and unify on the newer rev."""
    groups: dict[tuple[str, str, str], set[str]] = {}
    for d in deps:
        groups.setdefault((d["name"], d["version"], d["url"]), set()).add(d["rev"])
    out = []
    for (name, version, url), revs in groups.items():
        if len(revs) < 2:
            continue
        ex = next((e for e in existing if e.get("url") == url), None)
        old, new = choose_old_new(url, sorted(revs), ex)
        entry = {"old": old, "new": new, "url": url}
        if entry not in out:
            out.append(entry)
    return out


def compute_output_hashes(deps: list[dict], dedupe: list[dict]) -> dict[str, str]:
    remap = {}
    for e in dedupe:
        remap[(e["url"], e["old"])] = e["new"]
    hashes: dict[str, str] = {}
    for d in deps:
        rev = remap.get((d["url"], d["rev"]), d["rev"])
        h = prefetch(d["url"], rev)[0]
        if d["key"] in hashes and hashes[d["key"]] != h:
            raise RuntimeError(
                f"unresolved duplicate name-version {d['key']}: two hashes; "
                "add/adjust the dedupe entry"
            )
        hashes[d["key"]] = h
    return hashes


# ------------------------------------------------------------- flake.nix edit

def find_app_blocks(text: str):
    m = re.search(r"^      releases = \{\n", text, re.M)
    if not m:
        raise RuntimeError("releases = { not found in flake.nix")
    start = m.end()
    end_m = re.search(r"^      \};\n", text[start:], re.M)
    end = start + end_m.start()
    blocks = []
    cur = re.compile(r"^        ([a-z0-9-]+) = \{\n", re.M)
    close = re.compile(r"^        \};\n", re.M)
    p = start
    while True:
        bm = cur.search(text, p, end)
        if not bm:
            break
        cm = close.search(text, bm.end(), end)
        blocks.append((bm.group(1), bm.start(), cm.end()))
        p = cm.end()
    return blocks


def block_text(text: str, name: str) -> tuple[int, int]:
    for n, s, e in find_app_blocks(text):
        if n == name:
            return s, e
    raise KeyError(name)


def set_scalar(lines: list[str], key: str, value: str):
    prefix = f'          {key} = "'
    for i, l in enumerate(lines):
        if l.startswith(prefix) and l.rstrip().endswith('";'):
            lines[i] = f'{prefix}{value}";\n'
            return
    raise RuntimeError(f"scalar {key} not found")


def get_scalar(block: str, key: str) -> str | None:
    m = re.search(rf'^          {key} = "([^"]*)";$', block, re.M)
    return m.group(1) if m else None


def replace_keyed_block(lines: list[str], key: str, new_lines: list[str] | None):
    """Replace (or remove, if new_lines is None) `key = { ... };` or `key = [ ... ];`."""
    prefix = f"          {key} = "
    for i, l in enumerate(lines):
        if l.startswith(prefix):
            closers = ("          };", "          ];")
            for j in range(i + 1, len(lines)):
                if lines[j].rstrip("\n") in closers:
                    if new_lines is None:
                        del lines[i : j + 1]
                    else:
                        lines[i : j + 1] = new_lines
                    return True
            raise RuntimeError(f"unterminated block {key}")
    return False


def insert_before_output_hashes(lines: list[str], new_lines: list[str]):
    for i, l in enumerate(lines):
        if l.startswith("          outputHashes = "):
            lines[i:i] = new_lines
            return
    # no outputHashes: insert before the closing `        };`
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].rstrip("\n") == "        };":
            lines[i:i] = new_lines
            return
    raise RuntimeError("could not place block")


def map_lines(key: str, entries: dict[str, str]) -> list[str]:
    out = [f"          {key} = {{\n"]
    for k in sorted(entries):
        out.append(f'            "{k}" = "{entries[k]}";\n')
    out.append("          };\n")
    return out


def dedupe_lines(entries: list[dict]) -> list[str] | None:
    if not entries:
        return None
    out = ["          dedupe = [\n"]
    for e in entries:
        out += [
            "            {\n",
            f'              old = "{e["old"]}";\n',
            f'              new = "{e["new"]}";\n',
            f'              url = "{e["url"]}";\n',
            "            }\n",
        ]
    out.append("          ];\n")
    return out


def parse_existing_dedupe(block: str) -> list[dict]:
    m = re.search(r"^          dedupe = \[\n(.*?)^          \];\n", block, re.M | re.S)
    if not m:
        return []
    out = []
    for em in re.finditer(
        r'\{\n\s*old = "([0-9a-f]+)";\n\s*new = "([0-9a-f]+)";\n\s*url = "([^"]+)";\n\s*\}',
        m.group(1),
    ):
        out.append({"old": em[1], "new": em[2], "url": em[3]})
    return out


def harfbuzz_lines(rev: str, h: str) -> list[str]:
    return [
        "          harfbuzz = {\n",
        f'            rev = "{rev}";\n',
        f'            hash = "{h}";\n',
        "          };\n",
    ]


# ---------------------------------------------------------------- solidcraft

def update_solidcraft(text: str, version: str, date: str, rev: str, h: str,
                      hashes: dict[str, str]) -> str:
    lines = text.splitlines(keepends=True)
    # header comment line: "# v0.72.0. Separate from the storytold suite."
    for i, l in enumerate(lines):
        if l.startswith("# v") and "Separate from the storytold suite" in l:
            lines[i] = re.sub(r"^# v[0-9.]+\.", f"# v{version}.", l)
            break
    # version field
    for i, l in enumerate(lines):
        if l.startswith('  version = "'):
            lines[i] = f'  version = "{version}";\n'
            break
    # src block: rev + hash
    in_src = False
    for i, l in enumerate(lines):
        if l.startswith("  src = "):
            in_src = True
            continue
        if in_src and l.startswith("  };"):
            break
        if in_src and l.startswith('    rev = "'):
            lines[i] = f'    rev = "{rev}"; # v{version} ({date})\n'
        elif in_src and l.startswith('    narHash = "'):
            lines[i] = f'    narHash = "{h}";\n'
        elif in_src and l.startswith('    hash = "'):
            lines[i] = f'    hash = "{h}";\n'
    # cargoLock outputHashes lines
    start = None
    end = None
    for i, l in enumerate(lines):
        if l.startswith("  cargoLock = {"):
            start = i
        if start is not None and l.startswith("  };"):
            end = i
            break
    if start is None or end is None:
        raise RuntimeError("solidcraft.nix cargoLock block not found")
    out_lines = []
    for i in range(start + 1, end):
        l = lines[i]
        if l.startswith('    outputHashes."'):
            if not out_lines or not out_lines[-1].startswith("    # "):
                # drop all old outputHashes lines, then append fresh ones below
                pass
            continue
        out_lines.append(l)
    entries = sorted(hashes.items())
    fresh = [f'    outputHashes."{k}" = "{v}";\n' for k, v in entries]
    # place after the "Covers the ..." comment if present, else before closing
    insert_at = len(out_lines)
    for idx, l in enumerate(out_lines):
        if l.strip().startswith("# Covers the temporary"):
            insert_at = idx + 1
            break
    out_lines[insert_at:insert_at] = fresh
    lines[start + 1 : end] = out_lines
    return "".join(lines)


# --------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="report updates, do not write")
    ap.add_argument("--only", default="", help="space-separated app names to consider")
    ap.add_argument("--result-file", help="write JSON summary here")
    ap.add_argument("--jobs", type=int, default=8)
    args = ap.parse_args()

    only = [a for a in args.only.split() if a]
    flake = FLAKE.read_text()
    solid = SOLID.read_text()

    blocks = find_app_blocks(flake)
    apps = []
    for name, s, e in blocks:
        if only and name not in only:
            continue
        block = flake[s:e]
        ver = get_scalar(block, "version")
        rev = get_scalar(block, "rev")
        date = get_scalar(block, "date")
        h = get_scalar(block, "hash")
        if not all([ver, rev, date, h]):
            raise RuntimeError(f"{name}: incomplete release block")
        owner = get_scalar(block, "owner") or "storytold"
        repo = get_scalar(block, "repo") or name
        apps.append(
            {
                "name": name,
                "block_start": s,
                "block_end": e,
                "block": block,
                "version": ver,
                "rev": rev,
                "date": date,
                "hash": h,
                "owner": owner,
                "repo": repo,
            }
        )

    # solidcraft (not in the releases table)
    sc_version = re.search(r'^  version = "([^"]+)";$', solid, re.M).group(1)
    sc_src = re.search(r"src = (?:builtins\.fetchTree|fetchFromGitHub) \{\n(.*?)\n  \};", solid, re.S).group(1)
    sc_rev = re.search(r'^    rev = "([0-9a-f]+)";', sc_src, re.M).group(1)
    sc_hash = re.search(r'^    (?:narHash|hash) = "([^"]+)";', sc_src, re.M).group(1)
    sc_owner = re.search(r'^    owner = "([^"]+)";', sc_src, re.M).group(1)
    sc_repo = re.search(r'^    repo = "([^"]+)";', sc_src, re.M).group(1)

    # 1. gather candidate tags (parallel)
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        tag_futs = {
            (a["owner"], a["repo"]): pool.submit(list_tags, a["owner"], a["repo"])
            for a in apps
        }
        tag_futs[(sc_owner, sc_repo)] = pool.submit(list_tags, sc_owner, sc_repo)
        tags = {k: f.result() for k, f in tag_futs.items()}

    # 2. decide which apps have an update
    updates = []
    skipped = []
    for a in apps:
        cand = pick_candidate(tags[(a["owner"], a["repo"])])
        if cand is None:
            skipped.append({"app": a["name"], "reason": "no tags"})
            continue
        ver, tag, rev, pre = cand
        cur = parse_version(a["version"])
        new = parse_version(ver)
        if new > cur:
            updates.append({**a, "new_version": ver, "new_rev": rev, "tag": tag, "prerelease": pre})
        elif new == cur and pre and rev != a["rev"]:
            updates.append({**a, "new_version": ver, "new_rev": rev, "tag": tag, "prerelease": pre})
        elif new == cur and not pre and rev != a["rev"]:
            skipped.append(
                {"app": a["name"], "reason": f"tag {tag} moved rev (pinned {a['rev'][:8]}, tag {rev[:8]})"}
            )
        else:
            skipped.append({"app": a["name"], "reason": "up to date"})

    sc_cand = pick_candidate(tags[(sc_owner, sc_repo)])
    sc_update = None
    if sc_cand:
        ver, tag, rev, pre = sc_cand
        if parse_version(ver) > parse_version(sc_version) or (
            parse_version(ver) == parse_version(sc_version) and pre and rev != sc_rev
        ):
            sc_update = {
                "name": "solidcraft",
                "app": "solidcraft",
                "owner": sc_owner,
                "repo": sc_repo,
                "version": sc_version,
                "old_rev": sc_rev,
                "new_version": ver,
                "new_rev": rev,
                "tag": tag,
                "prerelease": pre,
            }
        else:
            skipped.append({"app": "solidcraft", "reason": "up to date"})
    else:
        skipped.append({"app": "solidcraft", "reason": "no tags"})

    changed = []
    errors = []

    all_updates = list(updates) + ([sc_update] if sc_update else [])

    # 3. prefetch source tarballs + commit dates in parallel across all updates
    def fetch_meta(u):
        date = commit_date(u["owner"], u["repo"], u["new_rev"])
        h, src_path = prefetch_source(u["owner"], u["repo"], u["new_rev"])
        return u["name"], date, h, src_path

    meta = {}
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        futs = {pool.submit(fetch_meta, u): u["name"] for u in all_updates}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                n, date, h, src_path = fut.result()
                meta[n] = {"date": date, "hash": h, "src_path": src_path}
            except Exception as exc:  # noqa: BLE001
                errors.append({"app": name, "error": str(exc)})
                print(f"ERROR {name}: {exc}", file=sys.stderr)

    # 4. read locks and collect every git rev to prefetch, globally parallel
    app_deps = {}
    for u in updates:
        if u["name"] not in meta:
            continue
        try:
            lock = read_lock(meta[u["name"]]["src_path"])
            deps = lock_git_deps(lock)
            existing = parse_existing_dedupe(u["block"])
            app_deps[u["name"]] = {
                "deps": deps,
                "existing": existing,
                "unused": lock_unused_patches(lock),
            }
        except Exception as exc:  # noqa: BLE001
            errors.append({"app": u["name"], "error": str(exc)})
            print(f"ERROR {u['name']}: {exc}", file=sys.stderr)

    # duplicates need commit dates for the two revs: resolve them in parallel too
    def resolve_dedupe(u):
        info = app_deps.get(u["name"])
        if not info:
            return
        deps = info["deps"]
        groups = {}
        for d in deps:
            groups.setdefault((d["name"], d["version"], d["url"]), set()).add(d["rev"])
        for (name, version, url), revs in groups.items():
            if len(revs) < 2:
                continue
            ex = next((e for e in info["existing"] if e.get("url") == url), None)
            if ex and set(revs) == {ex.get("old"), ex.get("new")}:
                continue
            owner, repo = url_owner_repo(url)
            for r in revs:
                commit_date(owner, repo, r)

    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(resolve_dedupe, updates))

    for u in updates:
        info = app_deps.get(u["name"])
        if not info:
            continue
        try:
            info["dedupe"] = compute_dedupe(info["deps"], info["existing"])
        except Exception as exc:  # noqa: BLE001
            errors.append({"app": u["name"], "error": str(exc)})
            print(f"ERROR {u['name']}: {exc}", file=sys.stderr)

    # global set of (url, rev) to prefetch (with dedupe remaps applied)
    revs = set()
    for name, info in app_deps.items():
        if "dedupe" not in info:
            continue
        remap = {(e["url"], e["old"]): e["new"] for e in info["dedupe"]}
        for d in info["deps"]:
            revs.add((d["url"], remap.get((d["url"], d["rev"]), d["rev"])))
    if sc_update and sc_update["name"] in meta:
        try:
            lock = read_lock(meta["solidcraft"]["src_path"])
            sdeps = lock_git_deps(lock)
            for d in sdeps:
                revs.add((d["url"], d["rev"]))
        except Exception as exc:  # noqa: BLE001
            errors.append({"app": "solidcraft", "error": str(exc)})
            print(f"ERROR solidcraft: {exc}", file=sys.stderr)

    print(f"prefetching {len(revs)} git trees...", file=sys.stderr)
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        futs = {pool.submit(prefetch, url, rev): (url, rev) for url, rev in revs}
        for fut in concurrent.futures.as_completed(futs):
            url, rev = futs[fut]
            try:
                fut.result()
            except Exception as exc:  # noqa: BLE001
                errors.append({"app": "prefetch", "error": f"{url}@{rev}: {exc}"})
                print(f"ERROR prefetch {url}@{rev}: {exc}", file=sys.stderr)

    # 5. rewrite release blocks sequentially
    for u in updates:
        name = u["name"]
        info = app_deps.get(name)
        if not info or "dedupe" not in info or name not in meta:
            continue
        try:
            m = meta[name]
            hashes = compute_output_hashes(info["deps"], info["dedupe"])
            lines = u["block"].splitlines(keepends=True)
            set_scalar(lines, "version", u["new_version"])
            set_scalar(lines, "date", m["date"])
            set_scalar(lines, "rev", u["new_rev"])
            set_scalar(lines, "hash", m["hash"])

            hb = next((d for d in info["deps"] if d["name"] == "harfbuzz-subset-sys"), None)
            if hb:
                hb_lines = harfbuzz_lines(hb["rev"], hashes[hb["key"]])
                if not replace_keyed_block(lines, "harfbuzz", hb_lines):
                    insert_before_output_hashes(lines, hb_lines)

            if not replace_keyed_block(lines, "outputHashes", map_lines("outputHashes", hashes)):
                raise RuntimeError("outputHashes block missing")

            if info["unused"]:
                ul = map_lines("unusedPatches", info["unused"])
                if not replace_keyed_block(lines, "unusedPatches", ul):
                    insert_before_output_hashes(lines, ul)
            else:
                replace_keyed_block(lines, "unusedPatches", None)

            dl = dedupe_lines(info["dedupe"])
            if dl is None:
                replace_keyed_block(lines, "dedupe", None)
            else:
                if not replace_keyed_block(lines, "dedupe", dl):
                    insert_before_output_hashes(lines, dl)

            new_block = "".join(lines)
            s, e = block_text(flake, name)
            flake = flake[:s] + new_block + flake[e:]
            for x in updates:
                if x["name"] == name:
                    continue
                sx, ex = block_text(flake, x["name"])
                x["block_start"], x["block_end"], x["block"] = sx, ex, flake[sx:ex]

            changed.append(
                {
                    "app": name,
                    "old_version": u["version"],
                    "new_version": u["new_version"],
                    "old_rev": u["rev"],
                    "new_rev": u["new_rev"],
                    "date": m["date"],
                }
            )
            print(f"bump {name}: {u['version']} -> {u['new_version']} ({u['tag']})")
        except Exception as exc:  # noqa: BLE001
            errors.append({"app": name, "error": str(exc)})
            print(f"ERROR {name}: {exc}", file=sys.stderr)

    if sc_update and "solidcraft" in meta:
        try:
            u = sc_update
            m = meta["solidcraft"]
            lock = read_lock(m["src_path"])
            sdeps = lock_git_deps(lock)
            by_rev = {}
            for d in sdeps:
                by_rev.setdefault((d["url"], d["rev"]), []).append(d)
            hashes = {}
            for (url, rev), pkgs in by_rev.items():
                pref = [p for p in pkgs if p["name"] == "wgpu"]
                if not pref:
                    pref = [p for p in pkgs if p["name"] == "naga"]
                pick = pref[0] if pref else sorted(pkgs, key=lambda p: p["key"])[0]
                hashes[pick["key"]] = prefetch(url, rev)[0]
            solid = update_solidcraft(
                solid, u["new_version"], m["date"], u["new_rev"], m["hash"], hashes
            )
            changed.append(
                {
                    "app": "solidcraft",
                    "old_version": u["version"],
                    "new_version": u["new_version"],
                    "old_rev": u["old_rev"],
                    "new_rev": u["new_rev"],
                    "date": m["date"],
                }
            )
            print(f"bump solidcraft: {u['version']} -> {u['new_version']} ({u['tag']})")
        except Exception as exc:  # noqa: BLE001
            errors.append({"app": "solidcraft", "error": str(exc)})
            print(f"ERROR solidcraft: {exc}", file=sys.stderr)

    result = {"changed": changed, "skipped": skipped, "errors": errors}
    if args.result_file:
        Path(args.result_file).write_text(json.dumps(result, indent=2) + "\n")

    if args.check:
        print(json.dumps(result, indent=2))
        return 0 if not errors else 1

    if changed:
        FLAKE.write_text(flake)
        SOLID.write_text(solid)
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
