#!/usr/bin/env python3
"""Keep mods/ in sync with the newest release of each mod that supports the target game version.

Reads mods.json, asks the official mod database (mods.vintagestory.at) for each mod's
releases, downloads any release newer than the one recorded, rewrites the README table and
builds the one-zip bundle into dist/. Writes dist/changes.md only when something changed.

Usage: python3 scripts/update_mods.py [--dry-run] [--force-bundle]
"""
import json
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "mods.json"
README = ROOT / "README.md"
DIST = ROOT / "dist"
MODDB = "https://mods.vintagestory.at"
UA = "vs-mods-updater (github.com/linuxgamergirl/vs-mods-1.22)"
DRY = "--dry-run" in sys.argv
FORCE_BUNDLE = "--force-bundle" in sys.argv


def http(url, retries=4):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            err = e
        except Exception as e:  # network hiccup
            err = e
        time.sleep(2 * (attempt + 1))
    raise err


def api(path):
    return json.loads(http(MODDB + path))


def stable_tags(tags, game):
    return [t for t in tags if re.fullmatch(re.escape(game) + r"\.\d+", t)]


def pick_release(releases, game):
    """Newest release the author tagged for a stable <game>.x version."""
    for r in releases:
        if stable_tags(r.get("tags", []), game):
            return r
    return None


def top_tag(tags, game):
    st = sorted(stable_tags(tags, game), key=lambda t: int(t.rsplit(".", 1)[1]))
    return st[-1] if st else ""


def github_license(source):
    m = re.match(r"https://github.com/([^/]+/[^/?#]+)", source or "")
    if not m:
        return "not stated"
    try:
        out = subprocess.run(
            ["gh", "api", "repos/" + m.group(1).rstrip("/"), "--jq", '.license.spdx_id // "none"'],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        return out if out and len(out) < 20 and "message" not in out else "unknown"
    except Exception:
        return "unknown"


def safe_name(name):
    return name.replace(" ", "_")


def check_zip(path):
    with zipfile.ZipFile(path) as z:
        if z.testzip() is not None:
            raise ValueError("corrupt zip")
        if not any(n.lower().endswith("modinfo.json") for n in z.namelist()):
            raise ValueError("no modinfo.json")


def update_mod(entry, game, changes):
    if entry.get("static"):
        return
    try:
        mod = api("/api/mod/" + str(entry["modid"]))["mod"]
    except urllib.error.HTTPError as e:
        print(f"WARN {entry['alias']}: lookup failed ({e.code}), keeping current")
        return
    entry["name"] = mod["name"]
    entry["author"] = mod["author"]
    entry["assetid"] = mod["assetid"]
    if mod.get("sourcecodeurl") != entry.get("source_raw"):
        entry["source_raw"] = mod.get("sourcecodeurl") or ""
        entry["source"] = entry["source_raw"].split("?")[0]
        entry["license"] = github_license(entry["source"])
    rel = pick_release(mod["releases"], game)
    if rel is None:
        print(f"WARN {entry['alias']}: no stable {game}.x release listed, keeping current")
        return
    entry["tag"] = top_tag(rel["tags"], game)
    if rel["fileid"] == entry.get("fileid"):
        return
    old = entry.get("version", "none")
    fname = safe_name(rel["filename"])
    print(f"UPDATE {entry['alias']}: {old} -> {rel['modversion']}")
    if not DRY:
        data = http(f"{MODDB}/download/{rel['fileid']}/{urllib.parse.quote(rel['filename'])}")
        folder = ROOT / "mods" / entry["alias"]
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / (fname + ".part")
        tmp.write_bytes(data)
        try:
            check_zip(tmp)
        except Exception as e:
            tmp.unlink()
            print(f"WARN {entry['alias']}: new download rejected ({e}), keeping current")
            return
        for old_zip in folder.glob("*.zip"):
            old_zip.unlink()
        tmp.rename(folder / fname)
    entry.update(file=fname, fileid=rel["fileid"], version=rel["modversion"])
    changes.append((entry["name"], old, rel["modversion"]))


def render_table(mods):
    rows = []
    for e in sorted(mods, key=lambda x: x["name"].lower()):
        url = e.get("url") or f"{MODDB}/show/mod/{e['assetid']}"
        src = f"[source]({e['source']})" if e.get("source") else "-"
        rows.append(
            f"| [{e['name']}]({url}) | {e['author']} | {e['version']} | {e['tag']} | {e.get('license', 'unknown')} | {src} |"
        )
    head = "| Mod | Author | Version | Newest game tag | License | Source |\n|---|---|---|---|---|---|\n"
    return head + "\n".join(rows)


def write_readme(mods):
    text = README.read_text()
    block = f"<!-- MODS:START -->\n{render_table(mods)}\n<!-- MODS:END -->"
    new = re.sub(r"<!-- MODS:START -->.*?<!-- MODS:END -->", lambda _: block, text, flags=re.S)
    if new != text and not DRY:
        README.write_text(new)


def build_bundle(mods, game):
    DIST.mkdir(exist_ok=True)
    out = DIST / f"vs-mods-{game}-all.zip"
    if out.exists():
        out.unlink()
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for e in sorted(mods, key=lambda x: x["alias"]):
            if not e.get("bundle", True):
                continue
            p = ROOT / "mods" / e["alias"] / e["file"]
            z.write(p, e["file"])
            n += 1
    print(f"bundle: {n} mods, {out.stat().st_size // 1_000_000} MB")
    return n


def main():
    cfg = json.loads(MANIFEST.read_text())
    game = cfg["game"]
    changes = []
    for i, entry in enumerate(cfg["mods"]):
        update_mod(entry, game, changes)
        time.sleep(0.4)
    if DRY:
        print(f"dry run: {len(changes)} update(s)")
        return
    MANIFEST.write_text(json.dumps(cfg, indent=1, ensure_ascii=False) + "\n")
    write_readme(cfg["mods"])
    if changes or FORCE_BUNDLE:
        n = build_bundle(cfg["mods"], game)
        today = time.strftime("%Y-%m-%d", time.gmtime())
        lines = [f"- **{name}**: {a} → {b}" for name, a, b in changes] or ["- (bundle rebuilt, no mod changes)"]
        (DIST / "changes.md").write_text(
            f"Updated {today}. One download with {n} mods for Vintage Story {game}.x.\n\n"
            "**Install:** unzip into your game's `Mods` folder (leave the mod zips inside zipped).\n\n"
            "### What changed\n" + "\n".join(lines) + "\n\n"
            "Mods are the authors' unmodified releases, updated automatically; they are not play-tested together. "
            "See the README for authors, versions and licenses.\n"
        )
        (DIST / "summary.txt").write_text(
            f"{len(changes)} mod(s) updated" if changes else "bundle rebuild"
        )
    print(f"done: {len(changes)} update(s)")


if __name__ == "__main__":
    main()
