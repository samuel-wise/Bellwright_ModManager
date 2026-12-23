"""Bellwright inspired Steam Workshop Mod Manager: toggle Workshop mods,
auto-resolve asset conflicts.

Scans the Bellwright Workshop content folder, shows every mod with its
activation state, detects conflicts (mods touching the same game asset with
different asset hashes) and lets you pick which mod wins per conflict group.
Apply writes the active flags back into every modinfo.json and regenerates
modlist.txt in the tab-separated format the game expects, plus the game's
modloadorder.json. Descriptions come from each mod's modinfo.json and are
topped up from the Steam Workshop item pages (cached locally).

Usage: python bellwright_mm.py [content_dir] [--smoke]
"""
import ast
import ctypes
import glob
import hashlib
import html
import json
import os
import posixpath
import re
import shutil
import struct
import sys
import tempfile
import textwrap
import threading
import time
import urllib.parse
import urllib.request
import tkinter as tk
from html.parser import HTMLParser
from tkinter import ttk, messagebox

APP_ID = "1812450"
UTOC_MAGIC = b"-==--==--==--==-"
ASSET_CACHE_VERSION = 1

# Strict mode restores the original conflict rules (shared paths always clash,
# including modkit boilerplate maps and identical-content overrides).
STRICT_RULES = False

# Assets every mod built with the modkit lists as modified even when it did
# not touch the map; ignored in normal mode, counted again in strict mode.
BOILERPLATE_ASSETS = frozenset((
    "/Game/Mist/Maps/Dev/ThirdPersonExampleMap",
    "/Game/Mist/Maps/Dev/ThirdPersonExampleMap_BuiltData",
))


def find_content_dir():
    """Locate the Workshop content folder for this game without hardcoding:
    explicit env hints first, then standard Steam folders, then one level of
    every mounted drive."""
    tail = ("steamapps", "workshop", "content", APP_ID)
    seen, roots = set(), []

    def add(path):
        if path and path not in seen:
            seen.add(path)
            roots.append(path)

    for key in ("STEAM_PATH", "STEAM_ROOT"):
        add(os.environ.get(key))
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(key)
        if base:
            add(base)
            add(os.path.join(base, "Steam"))
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        root = letter + ":" + os.sep
        if os.path.isdir(root):
            add(root)
    candidates = []
    for root in roots:
        candidates.append(os.path.join(root, *tail))
        candidates.append(os.path.join(root, "Steam", *tail))
        try:
            names = sorted(os.listdir(root))
        except OSError:
            names = []
        for name in names:
            candidates.append(os.path.join(root, name, "Steam", *tail))
            candidates.append(os.path.join(root, name, *tail))
    for cand in candidates:
        if os.path.isdir(cand):
            return cand
    return None


DEFAULT_DIR = find_content_dir()


def read_info(mod_dir):
    path = os.path.join(mod_dir, "modinfo.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except UnicodeDecodeError:
        with open(path, encoding="utf-16") as fh:
            return json.load(fh)


def desc_cache_path(dirpath):
    return os.path.join(support_dir(), "workshop-desc-cache.json")


def support_dir():
    """All helper data files live next to the manager script."""
    return os.path.dirname(os.path.abspath(__file__))


def asset_cache_path():
    """UTOC-derived asset paths/hashes live under the manager, not Steam."""
    return os.path.join(support_dir(), "cache", "utoc-assets.json")


def load_asset_cache():
    path = asset_cache_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if (isinstance(data, dict)
                and data.get("version") == ASSET_CACHE_VERSION
                and isinstance(data.get("games"), dict)):
            return data
    except (OSError, ValueError):
        pass
    return {"version": ASSET_CACHE_VERSION, "games": {}}


def save_asset_cache(cache):
    path = asset_cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(cache, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        os.replace(tmp, path)
    except OSError:
        pass


def games_cache_path():
    return os.path.join(support_dir(), "steam-workshop-games.txt")


def load_games_cache():
    out = {}
    try:
        with open(games_cache_path(), encoding="utf-8-sig") as fh:
            for line in fh:
                a, _, t = line.rstrip("\n").partition("\t")
                if a.strip().isdigit():
                    out[a.strip()] = t.strip()
    except OSError:
        pass
    return out


def save_games_cache(titles):
    try:
        with open(games_cache_path(), "w", encoding="utf-8") as fh:
            for a in sorted(titles, key=int):
                fh.write("%s\t%s\n" % (a, titles[a]))
    except OSError:
        pass


def read_app_titles(steamapps_dir):
    """appid -> product name pairs from Steam's per-app acf manifests."""
    out = {}
    try:
        names = sorted(os.listdir(steamapps_dir))
    except OSError:
        return out
    for nme in names:
        if not nme.startswith("appmanifest_") or not nme.endswith(".acf"):
            continue
        appid = nme[len("appmanifest_"):-len(".acf")]
        if not appid.isdigit():
            continue
        try:
            raw = open(os.path.join(steamapps_dir, nme), "rb").read()
        except OSError:
            continue
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in raw[:40]:
            text = raw.decode("utf-16", "replace")
        else:
            text = raw.decode("utf-8", "replace")
        mm = re.search(r'"name"\s+"([^"]+)"', text)
        if mm:
            out[appid] = mm.group(1)
    return out


def game_label(appid, title):
    return "%s - %s" % (appid, title) if title else appid


def discover_games(base):
    """Installed Workshop games under content/: labels 'steam id - title'.
    Names come from the games cache file first, Steam's appmanifest.vdf
    second; the merged result is written back to the cache."""
    titles = load_games_cache()
    if not base or not os.path.isdir(base):
        return []
    found = []
    for appid in sorted((d for d in os.listdir(base) if d.isdigit()),
                        key=int):
        if appid == "241100":
            # "Steam Controller Configs": Valve's internal holder app for
            # controller profiles, not a real game - keep it out of the list.
            continue
        try:
            kids = os.listdir(os.path.join(base, appid))
        except OSError:
            continue
        if any(k.isdigit() for k in kids):
            found.append(appid)
    if any(not titles.get(a) for a in found):
        titles.update(dict((k, v) for k, v in read_app_titles(
            os.path.dirname(os.path.dirname(base))).items() if v))
    merged = dict((a, titles.get(a, "")) for a in found)
    save_games_cache(merged)
    return [game_label(a, merged[a]) for a in found]


def unwrap_ent(v):
    """Collapse old double-wrapped cache strings into one dict layer."""
    dicts = []
    for _ in range(0, 40):
        if isinstance(v, dict):
            dicts.append(v)
            v = v.get("desc", "")
        elif isinstance(v, str) and v.strip().startswith("{"):
            try:
                v = ast.literal_eval(v.strip())
            except Exception:
                break
        else:
            break
    out = {}
    for d in reversed(dicts):
        for k, vv in d.items():
            out.setdefault(k, vv)
    if isinstance(v, str) and v and not out.get("desc"):
        out["desc"] = v
    return out


def load_desc_cache(dirpath):
    try:
        with open(desc_cache_path(dirpath), encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    out = {}
    for k, v in data.items():
        k = str(k)
        out[k] = str(v) if k.startswith("by:") else unwrap_ent(v)
    return out


def save_desc_cache(dirpath, cache):
    try:
        with open(desc_cache_path(dirpath), "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False, indent=1)
    except Exception:
        pass


def api_details(sid):
    """Official Steam Web API JSON for one item (anonymous POST)."""
    return api_details_many([sid]).get(str(sid), {})


def api_details_many(sids):
    """Batch GetPublishedFileDetails (50 ids per request), keyed by sid."""
    url = ("https://api.steampowered.com/ISteamRemoteStorage/"
           "GetPublishedFileDetails/v1/")
    out = {}
    ids = [str(s) for s in sids]
    for start in range(0, len(ids), 50):
        chunk = ids[start:start + 50]
        form = [("itemcount", str(len(chunk)))]
        form += [("publishedfileids[%d]" % i, s)
                 for i, s in enumerate(chunk)]
        data = urllib.parse.urlencode(form).encode()
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    url, data=data,
                    headers={"Accept": "application/json",
                             "User-Agent": "Mozilla/5.0"})
                body = urllib.request.urlopen(req, timeout=20).read().decode(
                    "utf-8", "replace")
                j = json.loads(body)
                for item in (j.get("response", {})
                             .get("publishedfiledetails") or []):
                    fid = str(item.get("publishedfileid") or "")
                    if fid:
                        out[fid] = item
                break
            except Exception:
                time.sleep(1)
        if start + 50 < len(ids):
            time.sleep(0.2)
    return out


def clean_bb(text):
    """Flatten BBCode-ish markup the API puts in descriptions."""
    text = re.sub(r"\[/?(?:b|i|u|h[12]|br|hr|list|olist|li|"
                  r"url(?:=[^\]]*)?|img(?:=[^\]]*)?|spoiler|table|trow|th|td|"
                  r"quote|code|pre|center|noparse|series|previewyoutube"
                  r"(?:=[^\]]*)?)\]", " ", text)
    return " ".join(html.unescape(text).split())


def fetch_page(sid):
    """Item page HTML, with retries (Workshop rate-limits bursts)."""
    url = ("https://steamcommunity.com/sharedfiles/filedetails/"
           "?id=%s&appid=%s" % (sid, APP_ID))
    req = urllib.request.Request(
        url, headers={"Accept": "*/*", "User-Agent": "Mozilla/5.0"})
    page = ""
    for attempt in range(3):
        try:
            page = urllib.request.urlopen(req, timeout=12).read().decode(
                "utf-8", "replace")
            break
        except Exception:
            time.sleep(2)
    return page


class _HighlightParser(HTMLParser):
    """Collect text inside Steam's <div id="highlightContent"> description,
    handling nested <div> elements (the old single-regex scrape stopped at
    the first nested div, truncating descriptions)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.started = False
        self.depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if not self.started:
            if tag == "div" and dict(attrs).get("id") == "highlightContent":
                self.started = True
                self.depth = 1
            return
        if tag == "div":
            self.depth += 1
        elif tag in ("br", "p"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.started:
            if tag in ("div", "p"):
                self.parts.append(" ")
            if tag == "div":
                self.depth -= 1
                if self.depth <= 0:
                    self.started = False

    def handle_data(self, data):
        if self.started:
            self.parts.append(data)


def page_desc(page):
    at = page.find('id="highlightContent"')
    if at < 0:
        return ""
    start = page.rfind("<div", 0, at)
    if start < 0:
        start = at
    parser = _HighlightParser()
    try:
        parser.feed(page[start:])
    except Exception:
        pass
    return " ".join("".join(parser.parts).split())


def page_creator_name(page, cid=""):
    name = ""
    pats = []
    if cid:
        pats.append('href="[^"]*/(?:profiles|online)/%s[^"]*"[^>]*>'
                    '([^<]{2,60})<' % re.escape(cid))
    pats.append(
        r'href="[^"]*/(?:id|profiles)/[^"]+"[^>]*>([^<]{2,60})<')
    for pat in pats:
        mm = re.search(pat, page)
        if mm:
            name = html.unescape(mm.group(1)).strip()
            if name:
                break
    if not name:
        mm = re.search(r'href="[^"]*/id/([^"/]+)"', page)
        if mm:
            name = mm.group(1).strip()
    if name.endswith("'s Workshop"):
        name = name[:-len("'s Workshop")]
    return name


def fetch_desc(sid, cid=""):
    """Description + last-update epoch from the Steam Web API JSON; creator
    name from the item page anchor matching the creator id (persona text,
    vanity slug only as fallback). Page fetched only when needed."""
    j = api_details(sid)
    desc = clean_bb(str(j.get("description") or "")) if j else ""
    updated = str(j.get("time_updated") or "")
    name = ""
    page = fetch_page(sid) if cid or not desc else ""
    if page:
        if not desc:
            desc = page_desc(page)
        name = page_creator_name(page, cid)
    if not updated and page:
        epochs = re.findall(r"\b1[67]\d{8}\b", page)
        cutoff = int(time.time()) - 3 * 86400
        past = [e for e in epochs if int(e) <= cutoff]
        pool = past or epochs
        updated = max(pool, key=int) if pool else ""
    return desc, name, updated


def _read_fstring(buf, pos):
    if pos + 4 > len(buf):
        raise ValueError("short FString")
    n = struct.unpack_from("<i", buf, pos)[0]
    pos += 4
    if n == 0:
        return "", pos
    if n > 0:
        end = pos + n
        if end > len(buf):
            raise ValueError("short FString")
        raw = buf[pos:end]
        return raw.rstrip(b"\x00").decode("utf-8", "replace"), end
    n = -n
    end = pos + n * 2
    if end > len(buf):
        raise ValueError("short FString")
    raw = buf[pos:end]
    return raw.decode("utf-16-le", "replace").rstrip("\x00"), end


def _parse_utoc_index(buf):
    """Directory-index buffer -> (mount point, {relative path: chunk index})."""
    pos = 0
    mount, pos = _read_fstring(buf, pos)

    def read_records(size, fmt):
        nonlocal pos
        if pos + 4 > len(buf):
            raise ValueError("short array")
        count = struct.unpack_from("<i", buf, pos)[0]
        pos += 4
        if count < 0 or pos + count * size > len(buf):
            raise ValueError("bad array count")
        out = [struct.unpack_from(fmt, buf, pos + i * size)
               for i in range(count)]
        pos += count * size
        return out

    dirs = read_records(16, "<4I")
    files = read_records(12, "<3I")
    if pos + 4 > len(buf):
        raise ValueError("short string table")
    scount = struct.unpack_from("<i", buf, pos)[0]
    pos += 4
    if scount < 0:
        raise ValueError("bad string table")
    strings = []
    for _ in range(scount):
        text, pos = _read_fstring(buf, pos)
        strings.append(text)

    def name_at(i):
        if i == 0xFFFFFFFF:
            return ""
        if i >= len(strings):
            raise ValueError("bad string index")
        return strings[i]

    out, seen_dirs, seen_files = {}, set(), set()

    def walk(di, prefix):
        if di >= len(dirs) or di in seen_dirs:
            raise ValueError("bad directory entry")
        seen_dirs.add(di)
        name_i, child, sibling, first_file = dirs[di]
        here = prefix + ("/" + name_at(name_i) if name_i != 0xFFFFFFFF
                         else "")
        fi = first_file
        while fi != 0xFFFFFFFF:
            if fi >= len(files) or fi in seen_files:
                raise ValueError("bad file entry")
            seen_files.add(fi)
            fn_i, next_file, user_data = files[fi]
            out[here + "/" + name_at(fn_i)] = user_data
            fi = next_file
        ci = child
        while ci != 0xFFFFFFFF:
            if ci >= len(dirs):
                raise ValueError("bad child entry")
            walk(ci, here)
            ci = dirs[ci][2]

    if dirs:
        walk(0, "")
    return mount, out


def _utoc_game_path(mount, rel):
    m = mount[9:] if mount.startswith("../../..") else mount
    m = m.lstrip("/")
    full = posixpath.normpath("/" + m + "/" + rel)
    marker = "/Content/"
    at = full.find(marker)
    if at < 0:
        return None
    return "/Game/" + full[at + len(marker):]


def utoc_asset_hashes(utoc_path):
    """Map shipped asset path -> content hash from a UE IoStore .utoc.

    Uses the directory index for the real packaged file list (deleted or
    merely referenced modinfo assets never appear) and the per-chunk meta
    hashes as content fingerprints, so the .ucas does not need hashing."""
    with open(utoc_path, "rb") as fh:
        toc = fh.read()
    if len(toc) < 144 or toc[:16] != UTOC_MAGIC:
        raise ValueError("not a UTOC")
    version = toc[16]
    header_size = struct.unpack_from("<I", toc, 20)[0]
    entry_count = struct.unpack_from("<I", toc, 24)[0]
    block_count = struct.unpack_from("<I", toc, 28)[0]
    method_count = struct.unpack_from("<I", toc, 36)[0]
    method_len = struct.unpack_from("<I", toc, 40)[0]
    dir_size = struct.unpack_from("<I", toc, 48)[0]
    flags = toc[80]
    seeds = struct.unpack_from("<I", toc, 84)[0]
    overflow = struct.unpack_from("<I", toc, 96)[0]
    if header_size < 144 or header_size > len(toc):
        raise ValueError("bad header size")
    if flags & 2:
        raise ValueError("encrypted container")
    if not (flags & 8) or not dir_size:
        raise ValueError("no directory index")
    pos = header_size + 12 * entry_count + 10 * entry_count
    if version >= 4:
        pos += 4 * seeds
    if version >= 5:
        pos += 4 * overflow
    pos += 12 * block_count + method_count * method_len
    if flags & 4:
        if pos + 4 > len(toc):
            raise ValueError("short signature block")
        hash_size = struct.unpack_from("<i", toc, pos)[0]
        if hash_size < 0:
            raise ValueError("bad signature size")
        pos += 4 + 2 * hash_size + 20 * block_count
    if pos + dir_size > len(toc):
        raise ValueError("short directory index")
    mount, paths = _parse_utoc_index(toc[pos:pos + dir_size])
    pos += dir_size
    meta_size = 24 if version >= 8 else 33
    if entry_count and pos + entry_count * meta_size > len(toc):
        raise ValueError("missing chunk metadata")
    hash_len = 20 if version >= 8 else 32
    groups = {}
    for rel, idx in paths.items():
        if idx >= entry_count:
            raise ValueError("bad chunk index")
        base, dot, ext = rel.rpartition(".")
        if not dot:
            continue
        ext = ext.lower()
        if ext not in ("uasset", "umap", "ubulk", "uexp", "uptnl"):
            continue
        off = pos + idx * meta_size
        digest = toc[off:off + hash_len].hex()
        if not digest.strip("0"):
            raise ValueError("empty chunk hash")
        groups.setdefault(base, []).append((ext, digest))
    out = {}
    for base, items in groups.items():
        if not any(ext in ("uasset", "umap") for ext, _ in items):
            continue
        asset = _utoc_game_path(mount, base)
        if asset is None:
            continue
        items.sort()
        blob = ";".join("%s:%s" % item for item in items)
        out[asset] = hashlib.sha1(blob.encode("utf-8")).hexdigest()
    return out


def _container_sig(mod_dir, sid):
    parts = []
    for ext in (".utoc", ".ucas"):
        try:
            st = os.stat(os.path.join(mod_dir, sid + ext))
        except OSError:
            return None
        parts.append("%d:%d" % (st.st_size, st.st_mtime_ns))
    return "|".join(parts)


def cached_utoc_assets(game_cache, mod_dir, sid):
    """Return (asset hash map or None, cache_changed)."""
    sig = _container_sig(mod_dir, sid)
    if sig is None:
        return None, False
    ent = game_cache.get(sid)
    if (isinstance(ent, dict) and ent.get("sig") == sig
            and isinstance(ent.get("assets"), dict)):
        return ent["assets"], False
    try:
        assets = utoc_asset_hashes(os.path.join(mod_dir, sid + ".utoc"))
    except (OSError, ValueError, struct.error):
        return None, False
    game_cache[sid] = {"sig": sig, "assets": assets}
    return assets, True


def load_mods(dirpath):
    mods = []
    acache = load_asset_cache()
    game_key = os.path.basename(os.path.normpath(dirpath)) or APP_ID
    game_assets = acache["games"].setdefault(game_key, {})
    cache_dirty = False
    for sid in sorted((d for d in os.listdir(dirpath) if d.isdigit()), key=int):
        mod_dir = os.path.join(dirpath, sid)
        info = read_info(mod_dir)
        if info is None:
            continue
        modified = set(info.get("modifiedAssets") or [])
        deleted = set(info.get("deletedAssets") or [])
        referencing = set(info.get("referencingAssets") or [])
        raw_assets = set()
        for key in ("modifiedAssets", "createdAssets", "deletedAssets",
                    "assetTree"):
            raw_assets.update(info.get(key) or [])
        desc = " ".join((info.get("description") or "").split())
        raw_edited = modified | deleted | referencing
        raw_hs = dict(info.get("assetHashes") or {})
        legacy = {"edited": raw_edited,
                  "assets": raw_assets,
                  "hashes": raw_hs,
                  "stems": _stem_map(raw_edited, raw_hs)}
        utoc_assets, fresh = cached_utoc_assets(game_assets, mod_dir, sid)
        if fresh:
            cache_dirty = True
        if utoc_assets is not None:
            shipped = set(utoc_assets)
            deleted_only = deleted - shipped
            edited = shipped | deleted_only
            assets = set(edited)
            hs = dict(utoc_assets)
            verified = True
        else:
            deleted_only = deleted - modified
            edited = modified | deleted_only
            assets = raw_assets
            hs = {}
            verified = False
        cid = str(info.get("creator") or "").strip()
        author = " ".join(str(info.get("author") or "").split())
        try:
            upd = str(int(os.path.getmtime(os.path.join(
                dirpath, sid, "modinfo.json"))))
        except Exception:
            upd = ""
        try:
            gv = int(info.get("gameVersion") or 0)
        except (TypeError, ValueError):
            gv = 0
        mods.append({"sid": sid,
                     "title": info.get("title") or "(untitled)",
                     "folder": info.get("folderName") or sid,
                     "desc": desc,
                     "cid": cid,
                     "creator": author or cid,
                     "active": bool(info.get("active", True)),
                     "edited": edited,
                     "deleted": deleted_only,
                     "assets": assets,
                     "stems": {},
                     "hashes": hs,
                     "verified": verified,
                     "legacy": legacy,
                     "game_version": gv,
                     "upd": upd})
    appid = os.path.basename(os.path.normpath(dirpath)) or APP_ID
    cur_gv = game_log_version() if appid == APP_ID else None
    if not cur_gv:
        cur_gv = max((m["game_version"] for m in mods), default=0)
    for m in mods:
        m["current_game_version"] = cur_gv
        m["expired"] = bool(cur_gv and m["game_version"]
                            and m["game_version"] < cur_gv)
    if cache_dirty:
        save_asset_cache(acache)
    apply_cache(load_desc_cache(dirpath), mods)
    return mods


def apply_cache(cache, mods):
    """Apply cached Workshop title/description/creator/update metadata."""
    for m in mods:
        short = len(m["desc"].split()) < 10
        ent = cache.get(m["sid"])
        if isinstance(ent, str):
            ent = {"desc": ent}
        cname = cache.get("by:" + m["cid"]) if m["cid"] else None
        if not cname and isinstance(ent, dict):
            cname = ent.get("creator") or None
        if isinstance(ent, dict) and ent.get("title"):
            m["title"] = ent["title"]
        if (short and (ent or {}).get("desc")) or (
                isinstance(ent, dict) and ent.get("updated")
                and ent.get("desc")):
            m["desc"] = ent["desc"]
        if cname:
            m["creator"] = cname
        if isinstance(ent, dict) and ent.get("updated"):
            m["upd"] = str(ent["updated"])


def upd_stamp(mod):
    """Short 'last touched' date: cached epoch when present, else the time
    Steam wrote the modinfo.json (its download stamp)."""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(int(mod["upd"])))
    except Exception:
        return ""


def fetch_missing(dirpath, mods):
    """Slow pass (worker thread): refresh Workshop descriptions and update
    stamps in batches (so edited/long descriptions and stale/truncated cache
    entries are corrected), and top up missing creator names. Returns True if
    new data arrived."""
    cache = load_desc_cache(dirpath)
    changed = False
    details = api_details_many([m["sid"] for m in mods])
    tried_cids = set()
    for m in mods:
        sid = str(m["sid"])
        ent = cache.get(sid)
        if isinstance(ent, str):
            ent = {"desc": ent}
        ent = dict(ent or {})
        j = details.get(sid) or {}
        ptitle = html.unescape(str(j.get("title") or "")).strip() if j else ""
        if ptitle and ptitle != ent.get("title"):
            ent["title"] = ptitle
            changed = True
        note = clean_bb(str(j.get("description") or "")) if j else ""
        if note and note != ent.get("desc"):
            ent["desc"] = note
            changed = True
        pup = str(j.get("time_updated") or "")
        if pup and pup != ent.get("updated"):
            ent["updated"] = pup
            changed = True
        cid = m["cid"]
        name_key = ("by:" + cid) if cid else ""
        cname = cache.get(name_key) if name_key else None
        if cname is None and ent.get("creator"):
            cname = ent["creator"]
            if name_key:
                cache[name_key] = cname
                changed = True
        need_creator = bool(cid) and cname is None and cid not in tried_cids
        need_page_desc = not note and not ent.get("desc")
        if need_creator or need_page_desc:
            if cid:
                tried_cids.add(cid)
            page = fetch_page(sid)
            if page:
                if need_creator:
                    pname = page_creator_name(page, cid)
                    if pname and name_key:
                        cache[name_key] = pname
                        changed = True
                if need_page_desc:
                    pdesc = page_desc(page)
                    if pdesc:
                        ent["desc"] = pdesc
                        changed = True
                if not pup:
                    epochs = re.findall(r"\b1[67]\d{8}\b", page)
                    cutoff = int(time.time()) - 3 * 86400
                    past = [e for e in epochs if int(e) <= cutoff]
                    pool = past or epochs
                    if pool:
                        ent["updated"] = max(pool, key=int)
                        changed = True
        if ent.get("desc") or ent.get("title") or ent.get("updated"):
            if cache.get(sid) != ent:
                cache[sid] = ent
                changed = True
    if changed:
        save_desc_cache(dirpath, cache)
    apply_cache(cache, mods)
    return changed


def config_path():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or "."
    return os.path.join(base, "Bellwright", "Saved", "Config",
                        "modloadorder.json")


def game_log_version():
    """Current game mod-version from Bellwright's own log line
    'CurrentGameVersion: N'; None when no log is available."""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or "."
    logdir = os.path.join(base, "Bellwright", "Saved", "Logs")
    try:
        files = [os.path.join(logdir, name) for name in os.listdir(logdir)
                 if name.startswith("Bellwright") and name.endswith(".log")]
    except OSError:
        return None
    try:
        files.sort(key=os.path.getmtime, reverse=True)
    except OSError:
        pass
    pat = re.compile(r"CurrentGameVersion:\s*(\d+)")
    for path in files[:6]:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        found = pat.findall(text)
        if found:
            return int(found[-1])
    return None


def _steamapps_dir(dirpath):
    p = os.path.abspath(dirpath)
    for _ in range(5):
        if os.path.basename(p).lower() == "steamapps":
            return p
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return None


def find_steam_api_dll(dirpath):
    """Locate the game's steam_api64.dll via its Steam app manifest."""
    steamapps = _steamapps_dir(dirpath)
    if not steamapps:
        return None
    appid = os.path.basename(os.path.normpath(dirpath)) or APP_ID
    instdir = None
    try:
        with open(os.path.join(steamapps, "appmanifest_%s.acf" % appid),
                  encoding="utf-8", errors="replace") as fh:
            mm = re.search(r'"installdir"\s+"([^"]+)"', fh.read())
        if mm:
            instdir = mm.group(1)
    except OSError:
        pass
    common = os.path.join(steamapps, "common")
    roots = []
    if instdir:
        roots.append(os.path.join(common, instdir))
    if appid == APP_ID:
        roots.append(os.path.join(common, "Bellwright"))
    for root in roots:
        for pat in (
                os.path.join(root, "Engine", "Binaries", "ThirdParty",
                             "Steamworks", "*", "Win64", "steam_api64.dll"),
                os.path.join(root, "steam_api64.dll"),
                os.path.join(root, "Binaries", "Win64", "steam_api64.dll"),
                os.path.join(root, "*", "Binaries", "Win64",
                             "steam_api64.dll")):
            hits = glob.glob(pat)
            if hits:
                return sorted(hits)[-1]
    return None


def steam_unsubscribe(sids, dirpath):
    """Ask the running Steam client to unsubscribe Workshop ids.
    Returns (requested_ids, error_message)."""
    ids = [int(s) for s in sids if str(s).isdigit()]
    if not ids:
        return [], "No Workshop mods to unsubscribe."
    dll_path = find_steam_api_dll(dirpath)
    if not dll_path:
        return [], "Could not find steam_api64.dll for this game."
    appid = os.path.basename(os.path.normpath(dirpath))
    if not appid.isdigit():
        appid = APP_ID
    tmp = tempfile.mkdtemp(prefix="bw_mm_")
    old_cwd = os.getcwd()
    env_keys = ("SteamAppId", "SteamGameId")
    old_env = dict((k, os.environ.get(k)) for k in env_keys)
    lib = None
    inited = False
    try:
        with open(os.path.join(tmp, "steam_appid.txt"), "w") as fh:
            fh.write(appid + "\n")
        for key in env_keys:
            os.environ[key] = appid
        os.chdir(tmp)
        lib = ctypes.CDLL(dll_path)
        init = getattr(lib, "SteamAPI_InitFlat", None)
        if init is None:
            return [], "steam_api64.dll is too old (no SteamAPI_InitFlat)."
        init.argtypes = [ctypes.c_char_p]
        init.restype = ctypes.c_int
        err = ctypes.create_string_buffer(1024)
        rc = init(err)
        if rc != 0:
            msg = err.value.decode("utf-8", "replace").strip()
            return [], (msg or ("SteamAPI_InitFlat failed (%d); is Steam "
                                "running?" % rc))
        inited = True
        ugc = None
        for name in ("SteamAPI_SteamUGC_v020", "SteamAPI_SteamUGC_v021",
                     "SteamAPI_SteamUGC_v019", "SteamAPI_SteamUGC_v022"):
            fn = getattr(lib, name, None)
            if fn is not None:
                fn.restype = ctypes.c_void_p
                ugc = fn()
                if ugc:
                    break
        if not ugc:
            return [], "Could not obtain Steam UGC interface."
        unsub = getattr(lib, "SteamAPI_ISteamUGC_UnsubscribeItem", None)
        if unsub is None:
            return [], "steam_api64.dll has no UnsubscribeItem."
        unsub.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        unsub.restype = ctypes.c_uint64
        requested = []
        for wid in ids:
            if unsub(ugc, wid):
                requested.append(wid)
        run = getattr(lib, "SteamAPI_RunCallbacks", None)
        if run is not None:
            run.argtypes = []
            run.restype = None
            for _ in range(20):
                run()
                time.sleep(0.05)
        return requested, ""
    except (OSError, AttributeError) as exc:
        return [], "Steam API error: %s" % exc
    finally:
        if inited and lib is not None:
            shutdown = getattr(lib, "SteamAPI_Shutdown", None)
            if shutdown is not None:
                shutdown.argtypes = []
                shutdown.restype = None
                try:
                    shutdown()
                except Exception:
                    pass
        os.chdir(old_cwd)
        for key, val in old_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        shutil.rmtree(tmp, ignore_errors=True)


def load_order(dirpath, mods):
    """Load order priority: modloadorder.json (the game's own file), then
    steam ids ascending. New ids appended."""
    known = set(m["sid"] for m in mods)
    order = []

    def absorb(sid):
        sid = str(sid).strip()
        if sid in known and sid not in order:
            order.append(sid)

    cfg = config_path()
    if os.path.isfile(cfg):
        try:
            with open(cfg, encoding="utf-8-sig") as fh:
                data = json.load(fh)
            for entry in data.get("modLoadOrder") or []:
                absorb(entry.get("steamId"))
        except (UnicodeError, ValueError):
            pass
    for sid in sorted(known, key=int):
        absorb(sid)
    return order


def _stem(path):
    """Asset basename without its trailing name suffix: BP_TimeFactor_
    AurorasGift -> bp_timefactor; plain names keep their whole basename."""
    base = path.rsplit("/", 1)[-1]
    parts = base.split("_")
    if len(parts) > 1:
        return "_".join(parts[:-1]).lower()
    return base.lower()


def _stem_map(edited, hashes):
    """stem -> {hash: {paths}} for edited assets with non-empty hashes."""
    out = {}
    for p in sorted(edited):
        h = hashes.get(p)
        if h:
            out.setdefault(_stem(p), {}).setdefault(h, set()).add(p)
    return out


def _conflict_view(mod, strict):
    if strict and isinstance(mod.get("legacy"), dict):
        return mod["legacy"]
    return mod


def conflicts(a, b, strict=None):
    """Hard conflict: both mods ship an override for the same asset with
    different content, so only the one loaded later actually applies; or one
    mod ships/modifies an asset the other deletes. Two mods deleting the same
    base asset agree and are compatible. Merely referenced or boilerplate
    modinfo entries are not conflicts. Without UTOC metadata it falls back
    to shared modinfo edited paths. Strict mode restores the old rules:
    every shared edited path counts (including shared deletions), plus the
    modinfo-hash blueprint-family heuristic."""
    if strict is None:
        strict = STRICT_RULES
    va = _conflict_view(a, strict)
    vb = _conflict_view(b, strict)
    if strict:
        if va["edited"] & vb["edited"]:
            return True
        sa, sb = va.get("stems"), vb.get("stems")
        if sa is None or sb is None:
            sa = _stem_map(va["edited"], va["hashes"])
            sb = _stem_map(vb["edited"], vb["hashes"])
        for st, ha in sa.items():
            hb = sb.get(st)
            if not hb:
                continue
            for h in ha:
                if hb.get(h):
                    return True
        return False
    del_a = set(va.get("deleted") or ())
    del_b = set(vb.get("deleted") or ())
    ship_a = va["edited"] - del_a
    ship_b = vb["edited"] - del_b
    if (del_a & ship_b) or (del_b & ship_a):
        return True
    verified = a.get("verified") and b.get("verified")
    for p in ship_a & ship_b:
        if p in BOILERPLATE_ASSETS:
            continue
        if verified:
            h1 = va["hashes"].get(p)
            h2 = vb["hashes"].get(p)
            if h1 and h2 and h1 == h2:
                continue
        return True
    return False


def shared_paths(a, b, strict=None):
    """Shared shipped asset paths with equal hashes or hashes too missing to
    compare: usually stack fine, shown as a note rather than a conflict."""
    if strict is None:
        strict = STRICT_RULES
    va = _conflict_view(a, strict)
    vb = _conflict_view(b, strict)
    out = set()
    if strict:
        for path in va["assets"] & vb["assets"]:
            h1, h2 = va["hashes"].get(path), vb["hashes"].get(path)
            if h1 and h2 and h1 != h2:
                continue
            out.add(path)
        return out
    ship_a = va["edited"] - set(va.get("deleted") or ())
    ship_b = vb["edited"] - set(vb.get("deleted") or ())
    for path in ship_a & ship_b:
        if path in BOILERPLATE_ASSETS:
            continue
        h1, h2 = va["hashes"].get(path), vb["hashes"].get(path)
        if h1 and h2 and h1 != h2:
            continue
        out.add(path)
    return out


def conflict_groups(mods):
    groups, used = [], set()
    for m in mods:
        if m["sid"] in used:
            continue
        comp, stack = [], [m]
        while stack:
            cur = stack.pop()
            if cur["sid"] in used:
                continue
            used.add(cur["sid"])
            comp.append(cur)
            stack.extend(o for o in mods
                         if o["sid"] not in used and conflicts(cur, o))
        groups.append(comp)
    return groups


def auto_pick(group):
    """Greedy largest-compatible-subset: biggest mods first, keep compatible."""
    chosen = []
    for m in sorted(group, key=lambda x: -len(x["assets"])):
        if all(not conflicts(m, c) for c in chosen):
            chosen.append(m)
    return chosen


def best_sets(group):
    """All maximal compatible combinations, ties kept. Greedy pass starting
    from each member (asset-count order), deduped; largest-size results only.
    Pairwise clashes are tabulated once up front so the greedy passes just
    test set membership."""
    order = sorted(group, key=lambda x: (-len(x["assets"]), int(x["sid"])))
    ids = [x["sid"] for x in order]
    clash = dict((sid, set()) for sid in ids)
    for i in range(len(order)):
        for j in range(i + 1, len(order)):
            if conflicts(order[i], order[j]):
                clash[ids[i]].add(ids[j])
                clash[ids[j]].add(ids[i])
    seen, results = set(), []
    for start in order:
        chosen, chosen_ids = [start], {start["sid"]}
        for m in order:
            s = m["sid"]
            if s in chosen_ids or clash[s] & chosen_ids:
                continue
            chosen.append(m)
            chosen_ids.add(s)
        key = frozenset if False else frozenset(chosen_ids)
        if key not in seen:
            seen.add(key)
            results.append(chosen)
    best = max(len(c) for c in results)
    return [c for c in results if len(c) == best][:6]


def write_active(dirpath, sid, active):
    mod_dir = os.path.join(dirpath, sid)
    info = read_info(mod_dir)
    if info is None:
        return False
    info["active"] = bool(active)
    with open(os.path.join(mod_dir, "modinfo.json"), "w", encoding="utf-8",
              newline="\n") as fh:
        json.dump(info, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    return True


def write_modlist(dirpath, sel, order=None, skip=None):
    appid = os.path.basename(dirpath.rstrip(os.sep)) or APP_ID
    label = game_label(appid, load_games_cache().get(appid, ""))
    for ch in '/\\:*?"<>|':
        label = label.replace(ch, " ")
    home = os.path.join(support_dir(), "modlists", label)
    backups = os.path.join(home, "backups")
    if not os.path.isdir(home):
        os.makedirs(backups, exist_ok=True)
    list_file = os.path.join(home, "modlist.txt")
    if os.path.isfile(list_file):
        n = 0
        while os.path.isfile(os.path.join(backups, "modlist-bak%d.txt" % n)):
            n += 1
        os.replace(list_file, os.path.join(backups,
                                           "modlist-bak%d.txt" % n))
    mods = load_mods(dirpath)
    if skip:
        mods = [m for m in mods if m["sid"] not in skip]
    by_id = dict((m["sid"], m) for m in mods)
    seq = [s for s in (order or []) if s in by_id]
    seq += [m["sid"] for m in mods if m["sid"] not in seq]

    def is_on(s):
        return bool(sel.get(s, by_id[s]["active"]))

    # checked mods first, unchecked last so disabled entries sit at the
    # bottom of the game's list; enabled ones keep their relative order
    seq.sort(key=lambda s: 0 if is_on(s) else 1)
    lines = []
    for sid in seq:
        m = by_id[sid]
        on = "True" if is_on(sid) else "False"
        lines.append("%s\t%s\t%s\t%s"
                     % (sid, on, shown_title(m), m["desc"]))
    with open(list_file, "w", encoding="utf-8-sig") as fh:
        fh.write("\n".join(lines) + "\n")
    entries = [{"name": by_id[s]["folder"], "steamId": int(s)} for s in seq]
    cfg = config_path()
    if os.path.isdir(os.path.dirname(cfg)):
        with open(cfg, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"modLoadOrder": entries}, fh, indent=1,
                      ensure_ascii=False)
            fh.write("\n")
    return len(lines)

def readable(text):
    """Break the flat description onto sentence lines for the pane; the
    tooltip keeps one wrapped block."""
    return re.sub(r"(?<=[.!?])\s+", "\n", text.strip())


def shown_title(mod):
    """Title plus creator in parentheses, for list and report display."""
    if mod["creator"]:
        return "%s (%s)" % (mod["title"], mod["creator"])
    return mod["title"]


def letter_for(li):
    """a., b., ... wraps to a1., b1. ... past 26 members."""
    return chr(97 + li) if li < 26 else "%s%d" % (chr(97 + li % 26), li // 26)


def ranked_members(group):
    """Group members sorted by clash count: biggest offenders first; ties
    keep alphabetical order."""
    counts = dict((x["sid"], sum(1 for y in group
                                 if y["sid"] != x["sid"]
                                 and conflicts(x, y)))
                  for x in group)
    return sorted(group, key=lambda x: (-counts[x["sid"]], x["title"]))


def tip_text(text):
    """Break after end-of-sentence punctuation, wrap lines at 70 columns."""
    spaced = text.replace(". ", ".\n").replace("! ", "!\n")
    spaced = spaced.replace("? ", "?\n")
    out = []
    for line in spaced.split("\n"):
        out.extend(textwrap.wrap(line, width=70) or [""])
    return "\n".join(out)


class ToolTip:
    """Shared hover popup; shows one window at a time."""

    def __init__(self):
        self.win = None
        self.last = None

    def show(self, widget, text):
        if self.win is not None and self.last == text:
            return
        self.hide()
        self.last = text
        if not text:
            return
        text = tip_text(text)
        self.win = tk.Toplevel(widget)
        self.win.wm_geometry("+%d+%d" % (widget.winfo_rootx() + 12,
                                         widget.winfo_rooty()
                                         + widget.winfo_height()))
        tk.Label(self.win, text=text, justify="left", bg="#ffffe0",
                 padx=6, pady=3).pack()
        self.win.overrideredirect(True)

    def hide(self):
        self.last = None
        if self.win is not None:
            try:
                self.win.destroy()
            except tk.TclError:
                pass
            self.win = None


class App:
    def __init__(self, root, dirpath):
        self.dirpath = dirpath
        self.sel = {}
        self.mods = []
        self.pending_unsub = set()
        self.order = []
        root.title("Bellwright inspired Steam Workshop Mod Manager")
        self.root = root
        top = ttk.Frame(root)
        top.pack(fill="x", padx=6, pady=4)
        filt_lbl = ttk.Label(top, text="Filter:")
        cur = os.path.basename((dirpath or "").rstrip(os.sep))
        self.base = os.path.dirname((dirpath or "").rstrip(os.sep))
        labels = discover_games(self.base)
        self.game_box = ttk.Combobox(top, width=42, state="readonly")
        self.game_box["values"] = labels
        self.game_box.set(next((l for l in labels if l == cur
                                or l.split(" - ")[0] == cur), cur))
        self.game_box.bind("<<ComboboxSelected>>", self.pick_game)
        self.game_box.pack(side="left", padx=(0, 6))
        filt_lbl.pack(side="left")
        self.filter_var = tk.StringVar()
        ent = ttk.Entry(top, textvariable=self.filter_var, width=40)
        ent.pack(side="left", padx=4)
        ent.bind("<KeyRelease>", lambda e: self.refresh_tree())
        ttk.Label(top, text="Search:").pack(side="left", padx=(6, 0))
        self.search_var = tk.StringVar()
        search = ttk.Entry(top, textvariable=self.search_var, width=30)
        search.pack(side="left", padx=4)
        search.bind("<KeyRelease>", lambda e: self.refresh_tree())
        ttk.Button(top, text="Reload", command=self.reload).pack(side="left", padx=4)
        ttk.Button(top, text="Select all", command=self.select_all).pack(side="left", padx=4)
        ttk.Button(top, text="Unselect all", command=self.unselect_all).pack(side="left", padx=4)
        ttk.Button(top, text="Reset", command=self.reload).pack(side="left", padx=4)
        ttk.Button(top, text="Apply", command=self.apply).pack(side="left", padx=4)
        body = ttk.Panedwindow(root, orient="vertical")
        body.pack(fill="both", expand=True, padx=6)
        self.vbody = body
        paned = ttk.Panedwindow(body, orient="horizontal")
        self.paned = paned
        left = ttk.Frame(paned, width=520)
        paned.add(left, weight=1)
        self.tree = ttk.Treeview(left, columns=("on", "title", "author",
                                                "sid"),
                                 height=20, show="headings")
        self.tree.heading("on", text="On")
        self.tree.heading("title", text="Title")
        self.tree.heading("author", text="Author")
        self.tree.heading("sid", text="Steam ID")
        self.tree.column("on", width=50, anchor="center", stretch=False)
        self.tree.column("title", width=300)
        self.tree.column("author", width=130, stretch=False)
        self.tree.column("sid", width=90, stretch=False)
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y")
        self._drag = None
        self._drag_moved = False
        self.g_pick = {}
        self.group_union = []
        self.tree.bind("<ButtonPress-1>", self.press_row)
        self.tree.bind("<B1-Motion>", self.drag_row)
        self.tree.bind("<ButtonRelease-1>", self.release_row)
        self.tree.bind("<<TreeviewSelect>>", self.show_desc)
        self.tip = ToolTip()
        self.tree.bind("<Motion>", self.on_hover)
        self.tree.bind("<Leave>", lambda e: self.tip.hide())
        right = ttk.Frame(paned)
        paned.add(right, weight=1)
        self.rpaned = ttk.Panedwindow(right, orient="vertical")
        self.rpaned.pack(fill="both", expand=True)
        self.authors = ttk.LabelFrame(self.rpaned, text="Authors")
        self.rpaned.add(self.authors, weight=0)
        panel = ttk.LabelFrame(self.rpaned, text="Conflict groups")
        self.rpaned.add(panel, weight=1)
        self.rpaned.bind("<Configure>", self.clamp_authors)
        self.a_canvas = tk.Canvas(self.authors, height=120,
                                  highlightthickness=0)
        asb = ttk.Scrollbar(self.authors, orient="vertical",
                            command=self.a_canvas.yview)
        self.a_canvas.configure(yscrollcommand=asb.set)
        self.a_canvas.pack(side="left", fill="both", expand=True)
        asb.pack(side="left", fill="y")
        self.a_canvas.bind("<MouseWheel>", self.a_wheel)
        self.auth_inner = ttk.Frame(self.a_canvas)
        self.a_canvas.create_window((0, 0), window=self.auth_inner,
                                    anchor="nw", tags="authwin")
        self.a_canvas.bind(
            "<Configure>",
            lambda e: self.a_canvas.itemconfig("authwin", width=e.width))
        self.canvas = tk.Canvas(panel, width=520, highlightthickness=0)
        psb = ttk.Scrollbar(panel, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=psb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        psb.pack(side="left", fill="y")
        self.canvas.bind("<MouseWheel>", self.on_wheel)
        self.panel = ttk.Frame(self.canvas)
        self.canvas.create_window((0, 0), window=self.panel, anchor="nw",
                                  tags="panelwin")
        self.canvas.bind(
            "<Configure>",
            lambda e: self.canvas.itemconfig("panelwin", width=e.width))
        dframe = ttk.Frame(body)
        self.desc = tk.Text(dframe, height=6, wrap="word")
        dsb = ttk.Scrollbar(dframe, orient="vertical",
                            command=self.desc.yview)
        self.desc.configure(yscrollcommand=dsb.set)
        self.desc.pack(side="left", fill="both", expand=True)
        dsb.pack(side="left", fill="y")
        self.desc.bind("<MouseWheel>", self.desc_wheel)
        body.add(paned, weight=1)
        body.add(dframe, weight=0)
        bottom = ttk.Frame(root)
        bottom.pack(fill="x", padx=6, pady=4)
        ttk.Button(bottom, text="Auto-resolve all", command=self.auto_all).pack(side="left")
        ttk.Button(bottom, text="Best fill groups", command=self.fill_best).pack(side="left", padx=4)
        self.strict_var = tk.BooleanVar(value=STRICT_RULES)
        ttk.Checkbutton(bottom, text="Strict Rules",
                        variable=self.strict_var,
                        command=self.toggle_strict).pack(side="left", padx=6)
        self.expired_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bottom, text="Expired Mods",
                        variable=self.expired_var,
                        command=self.refresh_tree).pack(side="left", padx=6)
        ttk.Button(bottom, text="Unsubscribe expired",
                   command=self.unsubscribe_expired).pack(side="left", padx=4)
        self.status = tk.StringVar(value="Ready")
        ttk.Label(bottom, textvariable=self.status).pack(side="left", padx=6)

        self.split_done = False
        root.bind("<Configure>", self.center_split, add=True)
        root.after(50, lambda: self.center_split_width(root.winfo_width()))
        self.reload()
        self.start_bg()

    def start_bg(self):
        """Top up descriptions/names on a worker thread; non-blocking, the
        list repaints itself once new data lands in the cache."""
        def work():
            try:
                fetch_missing(self.dirpath, self.mods)
            except Exception:
                pass
            try:
                self.root.after(0, self.after_bg)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def after_bg(self):
        keep = self.tree.selection()
        self.refresh_tree()
        self.refresh_groups()
        if keep and keep[0] in self.tree.get_children():
            self.tree.selection_set(keep[0])
            self.show_desc()

    def center_split(self, event):
        self.center_split_width(event.width)

    def center_split_width(self, width):
        if self.split_done:
            return
        if width < 400:
            self.root.after(100, lambda: self.center_split_width(
                self.root.winfo_width()))
            return
        pw = self.paned
        target = max(width // 2, 300)
        pw.tk.call(pw._w, "sashpos", 0, target)
        try:
            got = int(pw.tk.call(pw._w, "sash", 0))
        except Exception:
            got = target
        if abs(got - target) <= 2:
            self.split_done = True
            self.root.unbind("<Configure>")
            try:
                pw.event_generate("<Configure>")
            except Exception:
                pass
            return
        self.split_left = getattr(self, "split_left", 8) - 1
        if self.split_left > 0:
            self.root.after(80, lambda: self.center_split_width(width))

    def pick_game(self, event=None):
        """Switch to another Workshop game's content dir and resync."""
        appid = self.game_box.get().split(" - ", 1)[0].strip()
        if appid.isdigit():
            self.dirpath = os.path.join(self.base, appid)
            self.reload()

    def reload(self):
        mods = load_mods(self.dirpath)
        for sid in list(self.pending_unsub):
            if not os.path.isdir(os.path.join(self.dirpath, sid)):
                self.pending_unsub.discard(sid)
        if self.pending_unsub:
            mods = [m for m in mods if m["sid"] not in self.pending_unsub]
        self.mods = mods
        self.order = load_order(self.dirpath, self.mods)
        by_id = dict((m["sid"], m) for m in self.mods)
        self.order = [s for s in self.order if s in by_id]
        self.order += sorted((m["sid"] for m in self.mods
                              if m["sid"] not in self.order), key=int)
        self.sel = dict((m["sid"], m["active"]) for m in self.mods)
        self.refresh_tree()
        self.refresh_groups()
        self.refresh_status()
        self.center_split_width(self.root.winfo_width())

    def refresh_status(self):
        on = sum(1 for v in self.sel.values() if v)
        expired = sum(1 for m in self.mods if m.get("expired"))
        self.status.set("%d mods (%d expired), %d on, %d conflict groups"
                        % (len(self.mods), expired, on,
                           len(self.visible_groups())))

    def toggle_strict(self):
        global STRICT_RULES
        STRICT_RULES = bool(self.strict_var.get())
        self.g_pick = {}
        self.refresh_groups()
        self.refresh_status()
        if self.tree.selection():
            self.show_desc()
        else:
            groups = self.visible_groups()
            if groups:
                self.show_group(groups[0], 1)
            else:
                self.desc.delete("1.0", "end")

    def unsubscribe_expired(self):
        expired = [m for m in self.mods if m.get("expired")]
        if not expired:
            messagebox.showinfo("Unsubscribe expired",
                                "No expired mods to unsubscribe.")
            return
        names = [m["title"] for m in expired]
        listing = "\n".join("  - " + n for n in names[:12])
        if len(names) > 12:
            listing += "\n  ... and %d more" % (len(names) - 12)
        msg = ("Unsubscribe from %d expired mods?\n\n%s\n\n"
               "This asks the running Steam client to remove these Workshop "
               "subscriptions. Steam removes the downloaded mod files after "
               "Bellwright quits. Resubscribe on the Workshop to get them "
               "back." % (len(expired), listing))
        if not messagebox.askokcancel("Unsubscribe expired mods", msg):
            return
        count, err = steam_unsubscribe([m["sid"] for m in expired],
                                       self.dirpath)
        if err:
            messagebox.showerror("Unsubscribe failed", err)
            return
        pending = set(count)
        self.pending_unsub.update(pending)
        messagebox.showinfo(
            "Unsubscribe requested",
            "Requested unsubscribe for %d expired mods.\n"
            "Steam removes their files after Bellwright quits."
            % len(pending))
        self.reload()
        if pending:
            self.status.set(
                "Unsubscribed %d mods; waiting for Steam to remove files..."
                % len(pending))
            self.root.after(1000, self.poll_unsub)

    def poll_unsub(self):
        """Refresh automatically as Steam deletes unsubscribed mod folders."""
        if not self.pending_unsub:
            return
        before = set(self.pending_unsub)
        for sid in list(self.pending_unsub):
            if not os.path.isdir(os.path.join(self.dirpath, sid)):
                self.pending_unsub.discard(sid)
        if self.pending_unsub != before:
            self.reload()
            left = len(self.pending_unsub)
            if not left:
                self.status.set("Steam removed the unsubscribed mod files")
                return
            self.status.set("Waiting for Steam to remove %d unsubscribed "
                            "mod folder(s)..." % left)
        if self.pending_unsub:
            self.root.after(1500, self.poll_unsub)

    def checked_mods(self):
        return [m for m in self.mods if self.sel.get(m["sid"])]

    def refresh_tree(self):
        needle = self.filter_var.get().lower()
        query = self.search_var.get().lower()
        expired_only = bool(self.expired_var.get())
        self.tree.delete(*self.tree.get_children())
        by_id = dict((m["sid"], m) for m in self.mods)
        checked = [s for s in self.order
                   if by_id.get(s) and self.sel.get(s)]
        rest = [s for s in self.order
                if by_id.get(s) and not self.sel.get(s)]
        for sid in checked + rest:
            m = by_id.get(sid)
            text = "%s %s %s %s" % (m["title"], m["folder"], m["sid"],
                                    m["creator"])
            if needle and needle not in text.lower():
                continue
            if query and query not in m["title"].lower() \
                    and query not in m["desc"].lower():
                continue
            if expired_only and not m.get("expired"):
                continue
            on, orig = bool(self.sel.get(sid)), bool(m["active"])
            if on == orig:
                mark = "\u2713" if on else ""
            elif on:
                mark = "\U0001F5F9"
            else:
                mark = "\u2717"
            self.tree.insert("", "end", iid=sid,
                             values=(mark, m["title"], m["creator"], sid))

    def visible_groups(self):
        """Conflict groups among checked mods, multi-member only, numbered
        in a stable way (lowest steam id first) so the numbers survive a
        group disappearing next door."""
        groups = [g for g in conflict_groups(self.checked_mods())
                  if len(g) > 1]
        groups.sort(key=lambda g: min(int(x["sid"]) for x in g))
        return groups

    def group_of(self, sid):
        """Fresh (group, number) for a member sid, or (None, 0)."""
        lists = getattr(self, "group_union", None) or self.visible_groups()
        for gi, g in enumerate(lists):
            if any(x["sid"] == sid for x in g):
                return g, gi + 1
        return None, 0

    def refresh_groups(self):
        groups = self.visible_groups()
        pool = [x for x in self.mods if not self.sel.get(x["sid"])]
        unions = []
        for g in groups:
            take = [x for x in pool if any(conflicts(x, y) for y in g)]
            pool = [x for x in pool if x not in take]
            unions.append(list(g) + take)
        self.group_union = unions
        for child in self.panel.winfo_children():
            child.destroy()
        shown = 0
        for gi, tmp in enumerate(unions):
            members = ranked_members(tmp)
            shown += 1
            frame = ttk.LabelFrame(self.panel, text="Group %d (%d mods)"
                                   % (shown, len(members)))
            frame.pack(fill="x", pady=3)
            letters, idx = {}, {}
            for li, mm in enumerate(members):
                letters[mm["sid"]] = letter_for(li)
                idx[mm["sid"]] = li
            cnts = dict((mm["sid"], sum(
                1 for oo in members
                if oo["sid"] != mm["sid"] and conflicts(mm, oo)))
                for mm in members)
            sids = set(x["sid"] for x in members)
            chosen = self.g_pick.get(shown)
            chosen = (sids & chosen) if chosen else set()
            self.g_pick[shown] = chosen
            for mm in members:
                sid = mm["sid"]
                base = "%s. %s" % (letters[sid], shown_title(mm))
                stamp = upd_stamp(mm)
                if stamp:
                    base += " (%s)" % stamp
                base += " [%d]" % cnts[sid]
                row = ttk.Frame(frame)
                row.pack(anchor="w")
                avar = tk.BooleanVar(value=bool(self.sel.get(sid)))
                act = ttk.Checkbutton(row, variable=avar)
                act.configure(command=lambda s=sid, v=avar:
                              self.active_toggle(s, v.get()))
                act.pack(side="left", padx=(0, 4))
                mark2 = "\U0001F4C4" if sid in chosen else "\u2610"
                disp = tk.Label(row, anchor="w", cursor="hand2",
                                text="%s %s" % (mark2, base))
                disp.bind("<Button-1>",
                          lambda e, s=sid: self.pick_member(s))
                disp.pack(side="left")
                for w in (row, act, disp):
                    w.bind("<Enter>", lambda e, w=w, mm=mm: self.tip.show(
                        w, "%s\n%s" % (mm["title"], mm["desc"])))
                    w.bind("<Leave>", lambda e: self.tip.hide())
            group = [x for x in members if self.sel.get(x["sid"])]
            combos = best_sets(group)
            combos.sort(key=lambda c: min(idx.get(x["sid"], 999)
                                          for x in c))
            for ci, combo in enumerate(combos):
                chosen = sorted(combo, key=lambda x: idx.get(x["sid"], 999))
                tags = ",".join(letters.get(x["sid"], "?") for x in chosen)
                lbl = ttk.Label(frame, foreground="navy",
                                text="Combo %s: %s (%d)"
                                % (chr(65 + ci), tags, len(chosen)))
                lbl.pack(anchor="w")
                lbl.bind("<Button-1>",
                         lambda e, ch=tuple(chosen): self.combo_click(ch))
        if shown == 0:
            ttk.Label(self.panel, foreground="gray",
                      text="No conflicts among currently checked mods.\n"
                           "Tick mods in the list, then Auto-resolve all to "
                           "tidy them."
                      ).pack(anchor="w", pady=6)
        self.canvas.update_idletasks()
        bbox = self.canvas.bbox("all") or (0, 0, 1, 1)
        self.canvas.configure(scrollregion=bbox)
        self.build_authors()

    def build_authors(self):
        """One row per creator above the groups pane: checkbox + steam id +
        name. The checkbox switches that whole author's mods on/off."""
        for child in self.auth_inner.winfo_children():
            child.destroy()
        heads = {}
        for m in self.mods:
            if m["cid"] and m["cid"] not in heads:
                heads[m["cid"]] = m["creator"] or m["cid"]
        for cid, name in sorted(heads.items(), key=lambda x: x[1].lower()):
            on = any(bool(self.sel.get(x["sid"])) for x in self.mods
                     if x["cid"] == cid)
            var = tk.BooleanVar(value=bool(on))
            row = ttk.Frame(self.auth_inner)
            row.pack(anchor="w")
            ttk.Checkbutton(row, variable=var,
                            command=lambda c=cid, v=var: self.author_toggle(
                                c, v.get())).pack(side="left")
            ttk.Label(row, text=cid).pack(side="left", padx=4)
            ttk.Label(row, text=name).pack(side="left")
        self.a_canvas.update_idletasks()
        bb = self.a_canvas.bbox("all") or (0, 0, 1, 1)
        self.a_canvas.configure(scrollregion=bb)

    def author_toggle(self, cid, want):
        for m in self.mods:
            if m["cid"] == cid:
                self.sel[m["sid"]] = bool(want)
        self.refresh_tree()
        self.refresh_groups()

    def pick_member(self, sid):
        """Paper-icon row clicked: toggle it; this group's picked set
        replaces the other groups'. Pane shows the picked members together."""
        group, gnum = self.group_of(sid)
        if group is None:
            return
        chosen = set(self.g_pick.get(gnum, ()))
        if sid in chosen:
            chosen.discard(sid)
        else:
            chosen.add(sid)
        self.g_pick = {gnum: chosen}
        self.refresh_groups()
        self.show_group(group, gnum)

    def active_toggle(self, sid, want):
        """First checkbox of a member row: the mod's real on/off switch."""
        mod = next((x for x in self.mods if x["sid"] == sid), None)
        if mod is None:
            return
        self.sel[sid] = bool(want)
        if want:
            self.touch(sid)
            group, _ = self.group_of(sid)
            for o in group or []:
                if o["sid"] != sid and conflicts(mod, o):
                    self.sel[o["sid"]] = False
        self.refresh_tree()
        self.refresh_groups()

    def combo_click(self, chosen):
        """Apply a captured combo against the fresh group state."""
        first = sorted(chosen, key=lambda x: x["title"])[0]["sid"]
        group, _ = self.group_of(first)
        self.apply_combo(group if group else list(chosen), chosen)
        group2, gnum2 = self.group_of(first)
        if group2 is None:
            self.show_desc()
        else:
            self.show_group(group2, gnum2)

    def on_wheel(self, event):
        step = int(-event.delta / 60) or (-1 if event.delta > 0 else 1)
        self.canvas.yview_scroll(step, "units")

    def desc_wheel(self, event):
        step = int(-event.delta / 60) or (-1 if event.delta > 0 else 1)
        self.desc.yview_scroll(step, "units")

    def a_wheel(self, event):
        step = int(-event.delta / 60) or (-1 if event.delta > 0 else 1)
        self.a_canvas.yview_scroll(step, "units")

    def clamp_authors(self, event):
        """Keep the Authors strip under half of the right column."""
        half = max(event.height // 2, 60)
        try:
            pos = int(self.rpaned.tk.call(self.rpaned._w, "sash", "0"))
        except Exception:
            return
        if pos > half:
            self.rpaned.tk.call(self.rpaned._w, "sashpos", "0", str(half))

    def show_desc(self, event=None):
        sel = self.tree.selection()
        sid = sel[0] if sel else ""
        mods = dict((m["sid"], m) for m in self.mods)
        m = mods.get(sid)
        self.desc.delete("1.0", "end")
        if m is None:
            return
        self.describe(m)

    def describe(self, m):
        """One mod's pane content: title, readable text, clash lines."""
        sid = m["sid"]
        self.desc.insert("end", "%s [%s]\n%s\n"
                         % (m["title"], sid, readable(m["desc"])))
        if m.get("expired"):
            self.desc.insert(
                "end", "EXPIRED: mod version %d < game version %d\n"
                % (m["game_version"], m["current_game_version"]))
        hard = [o["title"] for o in self.mods
                if o["sid"] != sid and self.sel.get(o["sid"])
                and conflicts(m, o)]
        soft = [o["title"] for o in self.mods
                if o["sid"] != sid and self.sel.get(o["sid"])
                and not conflicts(m, o) and shared_paths(m, o)]
        self.desc.insert("end", "Hard conflicts: %s\n" % ", ".join(hard))
        self.desc.insert("end", "Overlaps (usually fine): %s" % ", ".join(soft))

    def show_group(self, group, gnum):
        """Pane content for one group: every member its checkboxes pick."""
        members = ranked_members(group)
        chosen = self.g_pick.get(gnum) or set()
        picked = [x for x in members if x["sid"] in chosen]
        if not picked:
            on_m = next((x for x in members if self.sel.get(x["sid"])),
                        None)
            picked = [on_m or members[0]]
            self.g_pick[gnum] = set(x["sid"] for x in picked)
        self.desc.delete("1.0", "end")
        tags = ", ".join(letter_for(members.index(x)) for x in picked)
        self.desc.insert("end", "\U0001F4C4 Group %d: %s\n" % (gnum, tags))
        for m in picked:
            self.describe(m)
            self.desc.insert("end", "\n")

    def on_hover(self, event):
        sid = self.tree.identify_row(event.y)
        m = next((x for x in self.mods if x["sid"] == sid), None)
        if m is None:
            self.tip.hide()
            return
        self.tip.show(self.tree, "%s\n%s" % (m["title"], m["desc"]))

    def touch(self, sid):
        """Push a chosen mod to the end of load order: last loaded wins."""
        if sid in self.order:
            self.order.remove(sid)
            self.order.append(sid)

    def toggle_member(self, group, mod):
        if self.sel.get(mod["sid"]):
            self.sel[mod["sid"]] = False
        else:
            self.sel[mod["sid"]] = True
            self.touch(mod["sid"])
            for o in group:
                if o["sid"] != mod["sid"] and conflicts(mod, o):
                    self.sel[o["sid"]] = False
        self.refresh_tree()
        self.refresh_groups()

    def apply_combo(self, group, chosen):
        keep = set(m["sid"] for m in chosen)
        for m in group:
            self.sel[m["sid"]] = m["sid"] in keep
        for m in chosen:
            self.touch(m["sid"])
        self.refresh_tree()
        self.refresh_groups()

    def press_row(self, event):
        self._drag = self.tree.identify_row(event.y)
        self._drag_moved = False

    def drag_row(self, event):
        """Reorder rows by dragging: the row follows the pointer."""
        sid, target = self._drag, self.tree.identify_row(event.y)
        if not sid or not target or sid == target:
            return
        self._drag_moved = True
        down = self.order.index(sid) < self.order.index(target)
        self.order.remove(sid)
        ti = self.order.index(target)
        self.order.insert(ti + 1 if down else ti, sid)
        self.refresh_tree()
        self.tree.selection_set(sid)

    def release_row(self, event):
        sid, moved = self._drag, self._drag_moved
        self._drag = None
        if sid is None:
            return
        if sid in self.sel and not moved:
            self.sel[sid] = not self.sel[sid]
            self.refresh_tree()
            self.tree.selection_set(sid)
            self.show_desc()
            self.refresh_groups()
        elif moved:
            self.refresh_groups()

    def auto_group(self, group):
        chosen = []
        pool = [m for m in sorted(group, key=lambda x: -len(x["assets"]))
                if self.sel.get(m["sid"])]
        for m in pool:
            if all(not conflicts(m, c) for c in chosen):
                chosen.append(m)
        for m in group:
            self.sel[m["sid"]] = m in chosen
        for m in chosen:
            self.touch(m["sid"])

    def auto_all(self):
        for group in conflict_groups(self.checked_mods()):
            if len(group) > 1:
                self.auto_group(group)
        self.refresh_tree()
        self.refresh_groups()

    def select_all(self):
        """Check every known mod."""
        for m in self.mods:
            self.sel[m["sid"]] = True
        self.refresh_tree()
        self.refresh_groups()

    def unselect_all(self):
        """Clear every checkbox."""
        for m in self.mods:
            self.sel[m["sid"]] = False
        self.refresh_tree()
        self.refresh_groups()

    def fill_best(self):
        """Check the largest mutually compatible set per group, ignoring the
        current checks. Greedy: biggest mods first, keep it if compatible
        with everything already kept."""
        for group in conflict_groups(self.mods):
            if len(group) > 1:
                chosen = auto_pick(group)
                for m in group:
                    self.sel[m["sid"]] = m in chosen
                for m in chosen:
                    self.touch(m["sid"])
        self.refresh_tree()
        self.refresh_groups()

    def apply(self):
        turns_on = sum(1 for m in self.mods
                       if self.sel.get(m["sid"]) and not m["active"])
        turns_off = sum(1 for m in self.mods
                        if not self.sel.get(m["sid"]) and m["active"])
        if turns_on or turns_off:
            msg = ("Apply changes to Bellwright mods?\n\n"
                   "Switching on:  %d mods\nSwitching off: %d mods\n\n"
                   "Disabled mods move to the bottom of the game's mod "
                   "list.\nEnabled mods keep their relative order."
                   % (turns_on, turns_off))
            if not messagebox.askokcancel("Apply changes", msg):
                return
        changed = 0
        for m in self.mods:
            want = self.sel.get(m["sid"], m["active"])
            if want != m["active"]:
                if write_active(self.dirpath, m["sid"], want):
                    changed += 1
        count = write_modlist(self.dirpath, self.sel, self.order,
                              self.pending_unsub)
        self.reload()
        self.status.set("Applied %d changes, wrote %d mods to modlist.txt"
                        % (changed, count))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dirpath = args[0] if args else DEFAULT_DIR
    if not dirpath or not os.path.isdir(dirpath):
        print("No Workshop content dir found; pass one as argument.")
        return
    mods = load_mods(dirpath)
    groups = conflict_groups(mods)
    if "--smoke" in sys.argv:
        multi = [g for g in groups if len(g) > 1]
        print("%d mods, %d conflict groups" % (len(mods), len(multi)))
        for g in sorted(multi, key=len, reverse=True)[:5]:
            print("group x%d: %s" % (len(g), ", ".join(m["title"][:28] for m in g)))
        return
    root = tk.Tk()
    App(root, dirpath)
    root.mainloop()


if __name__ == "__main__":
    main()

