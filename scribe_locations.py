"""Catalogue discovery and persistent Kindle review destinations."""
from contextlib import closing
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import tempfile
from urllib.parse import unquote

DOCS = "/mnt/us/documents"
INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def folder_path(value):
    raw = value.strip().replace("\\", "/")
    if not raw or ".." in raw.split("/") or any(INVALID.search(s) or s.endswith((" ", "."))
                                                for s in raw.split("/") if s not in ("", ".")):
        raise ValueError("Invalid destination folder")
    path = PurePosixPath(DOCS) / raw
    if not path.is_relative_to(DOCS):
        raise ValueError("Destination must be under " + DOCS)
    return str(path)


def safe_name(value):
    return INVALID.sub("_", value).strip(" .")[:70].rstrip(" .") or "Graded"


def _rows(db, table):
    cursor = db.execute(f'SELECT * FROM "{table}"')
    keys = [re.sub("_", "", d[0].lower().removeprefix("p_")) for d in cursor.description]
    for row in cursor:
        yield {k: str(v).strip() for k, v in zip(keys, row) if isinstance(v, (int, str)) and str(v).strip()}


def discover(path):
    """Recognize inline folders, named collections and parent/member link tables."""
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        tables = {r[0].lower() for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        entries = list(_rows(db, "Entries"))
        links = [row for t in ("collections", "collectionentries", "collectionmembers", "collection_members")
                 if t in tables for row in _rows(db, t)]
    names, memberships = {}, {}
    for row in entries + links:
        title = row.get("titles0nominal") or row.get("title") or row.get("name") or row.get("collectionname")
        if title:
            identifiers = ["uuid", "id", "cdekey"]
            if "collectionname" in row or "name" in row:
                identifiers.extend(["collectionid", "collectionuuid"])
            for key in identifiers:
                if key in row:
                    names[row[key]] = title
    for row in links:
        child = next((row[k] for k in ("memberuuid", "entryuuid", "contentuuid", "bookuuid",
                                       "notebookuuid", "cdekey", "childuuid", "itemuuid", "documentuuid",
                                       "memberid", "entryid", "childid", "child", "member", "entry", "item", "uuid")
                      if k in row), None)
        parent = next((row[k] for k in ("collectionuuid", "parentuuid", "collectionid", "parentid",
                                        "parent", "collection") if k in row), "")
        if not parent and child != row.get("uuid"):
            parent = row.get("uuid", "")
        label = row.get("collectionname") or names.get(parent) or row.get("name") or row.get("title") or row.get("titles0nominal") or parent
        if child and label:
            memberships.setdefault(child, []).append(label)
    found = {}
    for row in entries:
        uid, key, kind = row.get("uuid"), row.get("cdekey"), row.get("cdetype")
        ids = [x for x in (uid, key) if x] or ([row["id"]] if "id" in row else [])
        if key and kind:
            ids += [f"{key}!!{kind}", f"{key}!!{kind}!!notebook"]
        if not ids:
            continue
        info = {"aliases": ids}
        title = row.get("titles0nominal") or row.get("title")
        if title:
            info["title"] = title
        location = row.get("location", "")
        if location.startswith("file://"):
            location = unquote(location[7:])
        if location.startswith(DOCS+"/"):
            try:
                full = folder_path(location)
                if full != DOCS:
                    info.update(p_location=full, source_doc_folder=str(PurePosixPath(full).parent))
            except ValueError:
                pass
        labels = [name for ident in ids + [row.get("id")] for name in memberships.get(ident, [])]
        for k in ("foldername", "collectionname", "folder", "collection", "collectionuuid", "parentuuid", "parent"):
            if k in row:
                labels.append(names.get(row[k], row[k]))
        labels = [label for label in labels if not re.fullmatch(r"[0-9a-fA-F-]{36}", label)]
        if labels:
            info["collections"] = list(dict.fromkeys(labels))
            info["collection_name"] = labels[0]
        for ident in ids:
            found.setdefault(ident, info)
    return found


def read_map(cache):
    path = cache / "location_map.json"
    if not path.exists():
        return {}
    result = json.loads(path.read_text("utf-8"))
    if not isinstance(result, dict) or not all(isinstance(row, dict) for row in result.values()):
        raise ValueError("Invalid location_map.json")
    return result


def save_map(cache, records):
    cache.mkdir(parents=True, exist_ok=True)
    scratch = Path(__file__).parent / "_tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as temp:
        staged = Path(temp) / "locations"
        staged.write_text(json.dumps(records, ensure_ascii=False, indent=1), "utf-8")
        staged.replace(cache / "location_map.json")


def merge(cache, discovered, folders):
    records = read_map(cache)
    for ident, info in discovered.items():
        records.setdefault(ident, {}).update(info)
    for folder in folders:
        if folder.is_dir() and not folder.name.startswith(".") and folder.name not in ("thumbnails", "clipboard", "page_cache"):
            key = folder.name.split("!!")[0]
            records.setdefault(folder.name, {}).update(discovered.get(folder.name, discovered.get(key, {})))
    return records


def resolve(query, explicit, records, titles, folder_ids):
    query = query.strip()
    if not query:
        raise ValueError("Specify a notebook ID or title")
    candidates = [key for key in folder_ids if query in records.get(key, {}).get("aliases", [])]
    if query in folder_ids:
        ident = query
    elif len(candidates) == 1:
        ident = candidates[0]
    else:
        matches = [key for key in records.keys() | titles.keys() | folder_ids
                   if (titles.get(key) or records.get(key, {}).get("title") or "").casefold() == query.casefold()]
        known = [key for key in matches if key in folder_ids]
        if len(known) > 1:
            raise ValueError("Ambiguous notebook title. Use the exact notebook ID")
        if known and query not in titles:
            ident = known[0]
        elif query in records or query in titles:
            ident = query
        else:
            ident = next(iter(sorted(matches)), query)
    rec = records.get(ident, {})
    title = titles.get(ident) or rec.get("title") or ""
    if not title and " " in ident and ident not in folder_ids and "!!" not in ident:
        title = ident
    title_aliases = [k for k, row in records.items() if title and row.get("title", "").casefold() == title.casefold()
                     and k not in folder_ids and not row.get("aliases")]
    for alias in [*rec.get("aliases", []), title, *title_aliases]:
        other = records.get(alias, {})
        if not (rec.get("custom_folder") or rec.get("last_upload_folder")) and (
                other.get("custom_folder") or other.get("last_upload_folder")):
            rec = {**rec, **other}
    remembered = rec.get("custom_folder") or rec.get("last_upload_folder")
    if explicit:
        folder, source = explicit, "explicit"
    elif remembered:
        folder, source = remembered, "pinned"
    elif rec.get("source_doc_folder"):
        folder, source = rec["source_doc_folder"], "source_doc_folder"
    elif rec.get("collection_name"):
        folder, source = safe_name(rec["collection_name"]), "cc_db_collection"
    elif title and not re.fullmatch(r"(?:Notebook(?: [\da-f-]+)?|Untitled(?: Notebook)?|Graded)", title, re.I):
        folder, source = safe_name(title), "notebook_title"
    else:
        folder, source = "Graded", "default"
    display = title or (f"Notebook {ident[:8]}" if len(ident) == 36 else ident)
    return dict(rec, notebook_id=ident, title=display, remote_folder=folder_path(folder),
                source=source, version=rec.get("version", 0), last_remote_file=rec.get("last_remote_file"),
                history=rec.get("history", []))
