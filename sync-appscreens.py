#!/usr/bin/env python3
"""Refresh capture assignments in existing AppScreens projects; dry-run by default."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

WORKFLOW = Path(__file__).resolve().parent
ROOT = WORKFLOW.parent
API = "https://api.appscreens.com/v1"


def request(method, path, body=None, key=None):
    headers = {"Authorization": "Bearer " + os.environ["APPSCREENS_API_KEY"]}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Idempotency-Key"] = key
    req = urllib.request.Request(API + path, method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=90) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            problem = json.load(error)
        except (ValueError, OSError):
            problem = {}
        raise RuntimeError(f"AppScreens HTTP {error.code}: {problem.get('code', 'request failed')}; "
                           "no automatic write retry. Rerun after checking the project.") from None


def slot(entry):
    return tuple(entry[k] for k in ("screenshotId", "elementId", "kind", "language", "targetId", "field"))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def inspect_files(root, config, allow_partial=False):
    files = {}
    sizes = capture_sizes(json.loads((root / "recipe.json").read_text()))
    for project in config["projects"]:
        for entry in project["manifest"]["entries"]:
            relative = entry["path"]
            if not relative:
                raise ValueError(f"Assign a capture path for {project['name']}: {entry.get('label') or slot(entry)}")
            path = (root / relative).resolve()
            if not path.is_relative_to(root):
                raise ValueError(f"Capture path escapes the run directory: {relative}")
            if relative in files:
                continue
            if not path.is_file():
                if allow_partial:
                    continue
                raise ValueError(f"Missing capture: {relative}. Use --allow-partial for a selected-device/shot run.")
            data = path.read_bytes()
            expected = sizes.get(relative)
            if (len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n" or
                    struct.unpack(">II", data[16:24]) != expected or data[25] not in (0, 2)):
                raise ValueError(f"Unexpected PNG dimensions, format or alpha channel: {relative}")
            files[relative] = {"path": relative, "sha256": hashlib.sha256(data).hexdigest(),
                               "sizeBytes": len(data)}
    if not files:
        raise ValueError("No mapped capture files found.")
    return files


def capture_sizes(recipe):
    sizes = {}
    for device in recipe["devices"]:
        for shot in recipe["shots"]:
            landscape = shot.get("orientation", device.get("orientation")) == "landscape"
            size = tuple(device["size"])
            sizes[f"{device['name']}/{shot['name']}.png"] = size[::-1] if landscape else size
    return sizes


def source_manifest(name, project_id):
    pid = urllib.parse.quote(project_id, safe="")
    current, cursor = [], None
    while True:
        query = {"kind": "screenshots", "limit": 100}
        if cursor:
            query["cursor"] = cursor
        result = request("GET", f"/projects/{pid}/source-images?" + urllib.parse.urlencode(query))
        if result["unavailable"]:
            raise RuntimeError(f"Unavailable source images in {name}")
        current.extend(result["manifest"]["entries"])
        cursor = result.get("nextCursor")
        if not cursor:
            break
    return {**result["manifest"], "entries": current}


def initialize_mapping(path, specifications):
    if path.exists():
        raise ValueError(f"Mapping already exists: {path}. Choose a new --config path.")
    projects = []
    for specification in specifications:
        name, separator, project_id = specification.partition("=")
        if not separator or not name or not project_id:
            raise ValueError("Use --init-mapping NAME=PROJECT_ID for each saved project.")
        if any(project_id == project["projectId"] or name == project["name"] for project in projects):
            raise ValueError("Use unique project names and IDs.")
        manifest = source_manifest(name, project_id)
        if not manifest["entries"]:
            raise ValueError(f"{name} has no assigned capture slots. Assign source screenshots in AppScreens first.")
        for entry in manifest["entries"]:
            entry["path"] = ""
        projects.append({"name": name, "projectId": project_id, "manifest": manifest})
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as stream:
        stream.write(json.dumps({"version": 1, "projects": projects}, indent=2) + "\n")
    print(f"Wrote {path}. Fill each entry's path with a relative capture filename.")


def prepare(project, files, allow_partial):
    pid = urllib.parse.quote(project["projectId"], safe="")
    manifest = source_manifest(project["name"], project["projectId"])
    current = manifest["entries"]
    mapped = {slot(e): e["path"] for e in project["manifest"]["entries"]}
    actual = {slot(e): e for e in current}
    # Fail on deleted/recreated layers or new capture layers rather than guessing by page order.
    if set(mapped) != set(actual):
        raise RuntimeError(f"Capture slots changed in {project['name']}; refresh your mapping "
                           "before syncing. Captions, page order and geometry may change freely.")
    # AppScreens needs a unique manifest path per placement, even when two
    # placements deliberately use the same local capture (Duo comparisons).
    aliases = {f"slots/{index}/{Path(mapped[slot(entry)]).name}": mapped[slot(entry)]
               for index, entry in enumerate(current)}
    entries = [{**entry, "path": alias} for entry, alias in zip(current, aliases)]
    manifest["entries"] = entries
    planned_files = [{**files[local], "path": alias} for alias, local in aliases.items() if local in files]
    plan = request("POST", f"/projects/{pid}/source-images:plan-import",
                   {"manifest": manifest, "files": planned_files})
    if plan["summary"]["conflict"] or (plan["summary"]["missing"] and not allow_partial):
        raise RuntimeError(f"Import conflicts or missing files in {project['name']}: {plan['summary']}")
    for row in plan["rows"]:
        row["entry"]["path"] = aliases[row["entry"]["path"]]
    return pid, plan


def upload(path, info, cache, cache_path):
    digest = info["sha256"]
    if digest in cache:
        return cache[digest]
    result = request("POST", "/assets/uploads", {"assetType": "screenshot",
                     "filename": digest + ".png", "mimeType": "image/png", "sizeBytes": info["sizeBytes"]},
                     key="capture-" + digest)
    upload_info = result["upload"]
    url = upload_info.get("relayUrl") or upload_info["url"]
    if urllib.parse.urlsplit(url).scheme != "https" or upload_info["method"] != "POST":
        raise RuntimeError("Unexpected upload transport")
    boundary = uuid.uuid4().hex
    body = bytearray()
    for name, value in upload_info["fields"].items():
        body.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                     f'{value}\r\n').encode())
    body.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                 f'filename="capture.png"\r\nContent-Type: image/png\r\n\r\n').encode())
    body.extend(path.read_bytes())
    body.extend(f"\r\n--{boundary}--\r\n".encode())
    # The signed upload has its own fields; never send our API credential to storage.
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=120):
            pass
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Capture upload failed (HTTP {error.code})") from None
    asset = request("POST", "/assets/uploads/" + result["uploadId"] + ":complete")
    cache[digest] = asset["id"]
    save(cache_path, cache)
    return asset["id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("captures", type=Path, nargs="?", help="Completed build/screenshots/<run> directory")
    parser.add_argument("--config", type=Path, default=WORKFLOW / "appscreens.json")
    parser.add_argument("--init-mapping", metavar="NAME=PROJECT_ID", action="append",
                        help="Fetch saved project slots and write a new mapping; repeat for multiple projects")
    parser.add_argument("--apply", action="store_true", help="Upload changed captures and update assignments")
    parser.add_argument("--allow-partial", action="store_true", help="Leave slots with missing local captures unchanged")
    args = parser.parse_args()
    if not os.environ.get("APPSCREENS_API_KEY"):
        raise ValueError("Set APPSCREENS_API_KEY to a Projects only key from AppScreens Account > API Access.")
    if args.init_mapping:
        if args.captures or args.apply or args.allow_partial:
            parser.error("--init-mapping is separate from capture sync.")
        initialize_mapping(args.config, args.init_mapping)
        return
    if not args.captures:
        parser.error("Provide a capture run directory or --init-mapping.")
    root = args.captures.resolve()
    config = json.loads(args.config.read_text())
    if config["version"] != 1:
        raise ValueError("Unsupported mapping version")
    files = inspect_files(root, config, args.allow_partial)
    # Preflight every project before any upload or assignment is written.
    plans = [(p, *prepare(p, files, args.allow_partial)) for p in config["projects"]]
    for project, _, plan in plans:
        print(f"{project['name']}: {plan['summary']}", flush=True)
    if not args.apply:
        print("Dry run complete; use --apply to replace captures. No projects changed.")
        return
    cache_path = ROOT / "build/screenshots/appscreens-upload-cache.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    report = {"projects": []}
    for project, pid, plan in plans:
        assignments = []
        for row in plan["rows"]:
            if row["status"] != "changed":
                continue
            entry = row["entry"]
            asset = upload(root / entry["path"], files[entry["path"]], cache, cache_path)
            assignments.append({"assetId": asset, "elementId": entry["elementId"],
                                "language": entry["language"], "targetId": entry["targetId"],
                                "sourceField": entry["field"]})
        if assignments:
            body = {"baseRevision": plan["baseRevision"], "assignments": assignments}
            route = f"/projects/{pid}/localizations:assign-device-screenshots"
            validation = request("POST", route, {**body, "validateOnly": True})
            if not validation.get("valid"):
                raise RuntimeError(f"Assignment validation failed for {project['name']}")
            saved = request("POST", route, body, key="capture-sync-" + uuid.uuid4().hex)
            revision = saved["revision"]
        else:
            revision = plan["baseRevision"]
        report["projects"].append({"name": project["name"], "projectId": project["projectId"],
                                   "revision": revision, "replaced": len(assignments),
                                   "editorUrl": "https://appscreens.com/user/project/" + project["projectId"]})
        save(root / "appscreens-sync.json", report)
        print(f"Updated {project['name']}: {len(assignments)} captures. Review in AppScreens.", flush=True)
    print("Captures refreshed. Review previews and export in AppScreens; nothing was sent to the App Store.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, RuntimeError) as error:
        sys.exit(str(error))
