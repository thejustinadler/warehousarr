"""Warehousarr offline recovery snapshots and manifest planning. Standard library only."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import gzip
from hashlib import sha256, file_digest
import json
import os
from pathlib import Path
import re
import stat
import tempfile

VERSION = 1
MAX = 64 * 1024 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
GUID = re.compile(r"(tmdb|tvdb)://[1-9][0-9]*|imdb://tt[0-9]+")
EXT = re.compile(r"\.[a-zA-Z0-9]{1,8}")

def canonical(obj):
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()

def digest(obj):
    return sha256(canonical(obj)).hexdigest()

def token(value):
    return type(value) is str and DIGEST.fullmatch(value) is not None

def record(raw):
    if not token(raw.get("key")) or not isinstance(raw.get("participants"), list) or not raw["participants"]:
        raise ValueError("Invalid inventory row")
    parts = []
    for x in raw["participants"]:
        kind = x.get("kind")
        if kind not in {"movie","episode"}:
            raise ValueError("Unknown media")
        ids = sorted(set(i for i in x.get("ids", []) if isinstance(i, str) and GUID.fullmatch(i)))
        sn, en = x.get("season"), x.get("episode")
        nums = kind == "episode" and type(sn) is int and type(en) is int and sn >= 0 and en >= 0
        parts.append(dict(kind=kind, ids=ids, season=sn if nums else None, episode=en if nums else None))
    def label(k):
        return raw[k][:512] if isinstance(raw.get(k), str) else ""
    n = raw.get("bytes")
    return dict(key=raw["key"], title=label("title"), episode=label("episode"),
                library=label("library"), bytes=n if type(n) is int and n>0 else None,
                participants=sorted(parts, key=canonical))

def cleaned(rows):
    out = sorted(map(record, rows), key=lambda x: x["key"])
    if len(out)!=len({x["key"] for x in out}):
        raise ValueError("Duplicate physical inventory keys")
    return out

def snapshot(state):
    t=state.get("lastCatalogue")
    if state.get("error") or type(t) not in (int,float) or t<=0 or not state.get("files"):
        raise ValueError("No completed, nonempty catalogue")
    day=datetime.fromtimestamp(t, timezone.utc).date().isoformat()
    payload=dict(version=VERSION, day=day, files=cleaned(state["files"]))
    return dict(payload=payload, sha256=digest(payload))

def load_snapshot(path):
    with gzip.open(path,"rb") as f:
        raw=f.read(MAX+1)
    if len(raw)>MAX: raise ValueError("Snapshot too large")
    envelope=json.loads(raw)
    data=envelope["payload"]
    if (data.get("version")!=VERSION or digest(data)!=envelope.get("sha256")
        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",data.get("day",""))
        or not data.get("files") or cleaned(data["files"])!=data["files"]):
        raise ValueError("Snapshot failed integrity validation")
    return envelope

def capture(state, directory):
    """Create at most one clean snapshot per UTC day. Never replace or delete."""
    envelope=snapshot(state)
    day=envelope["payload"]["day"]
    directory=Path(directory)
    directory.mkdir(mode=0o700,exist_ok=True)
    if directory.is_symlink() or not directory.is_dir() or directory.stat().st_mode & 0o077:
        raise ValueError("Snapshot storage must be private")
    target=directory/f"{day}.json.gz"
    past=sorted(p for p in directory.glob("????-??-??.json.gz") if p.name<=target.name)
    if past and past[-1]==target:
        load_snapshot(target)
        return target,False
    if past:
        from collections import Counter
        prev=Counter(x["library"] for x in load_snapshot(past[-1])["payload"]["files"])
        curr=Counter(x["library"] for x in envelope["payload"]["files"])
        if any(curr[k]==0 or curr[k]<n*.8 for k,n in prev.items()):
            raise ValueError("Large library drop; retained previous recovery point")
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".recovery-temp-", delete=False) as f:
            tmp=Path(f.name)
            f.write(gzip.compress(canonical(envelope), mtime=0))
            f.flush(); os.fsync(f.fileno())
        os.link(tmp,target,follow_symlinks=False)
        fd=os.open(directory,os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
        return target,True
    finally:
        if tmp is not None: tmp.unlink(missing_ok=True)

def stable_id(part):
    prefix = "tvdb://" if part["kind"] == "episode" else "tmdb://"
    candidates = {x for x in part["ids"] if x.startswith(prefix)}
    return next(iter(candidates)) if len(candidates)==1 else None

def identity(p):
    return (p["kind"],stable_id(p),p["season"],p["episode"])

def eligible(p):
    return stable_id(p) is not None and (p["kind"]=="movie" or p["season"] is not None and p["episode"] is not None)

def valid_receipt(row, receipt):
    if not isinstance(receipt,dict) or not token(receipt.get("sha256")):
        return False
    name=receipt.get("file")
    return (type(name) is str and name.startswith(row["key"]+".") and
            EXT.fullmatch(name[len(row["key"]):]) is not None and row["bytes"] is not None and
            type(receipt.get("bytes")) is int and receipt["bytes"]==row["bytes"])

def plan(saved, target_state, receipts):
    if target_state.get("error") or type(target_state.get("lastCatalogue")) not in (int,float) or target_state["lastCatalogue"]<=0:
        raise ValueError("Target inventory incomplete; never treat a failed read as empty")
    if "files" not in target_state or not isinstance(target_state["files"],list):
        raise ValueError("Target must be an explicit verified catalogue")
    source=saved["payload"]
    target=cleaned(target_state["files"])
    present={identity(p) for r in target for p in r["participants"] if eligible(p)}
    surviving_aliases=set()
    for r in target:
        for p in r["participants"]:
            for i in p["ids"]:
                surviving_aliases.add((p["kind"],i,p["season"],p["episode"]))
    by_group=defaultdict(dict)
    locals_=[]; manual=[]; already=set(); covered=set(); unresolved=set()
    for r in source["files"]:
        rc=receipts.get(r["key"])
        if not valid_receipt(r,rc): continue
        # A multipart/duplicate physical source can cover more than one episode.
        if not any(not eligible(p) or identity(p) not in present for p in r["participants"]): continue
        known={identity(p) for p in r["participants"] if eligible(p)}
        if known and known<=covered|present and all(map(eligible,r["participants"])): continue
        locals_.append(dict(key=r["key"],title=r["title"],file=rc["file"],bytes=rc["bytes"],sha256=rc["sha256"]))
        covered.update(known)
    for r in source["files"]:
        for p in r["participants"]:
            q=identity(p)
            if not eligible(p):
                if r["key"] not in {x["key"] for x in locals_}:
                    unresolved.add((r["title"],r["episode"],"missing exact external ID or episode numbers"))
                continue
            if q in present: already.add(q); continue
            if q in covered: continue
            if any((p["kind"],i,p["season"],p["episode"]) in surviving_aliases for i in p["ids"]):
                unresolved.add((r["title"],r["episode"],"target metadata disagrees; check manually"))
                continue
            kind,provider,sn,en=q
            entry=by_group[(kind,provider)]
            entry.setdefault("title",r["title"])
            entry.setdefault("episodes",set())
            if kind=="episode": entry["episodes"].add((sn,en))
    additions=[dict(app="Radarr" if kind=="movie" else "Sonarr", provider=provider, title=row["title"],
                    episodes=sorted([list(x) for x in row["episodes"]]))
               for (kind,provider),row in sorted(by_group.items())]
    for title, episode, why in sorted(unresolved):
        manual.append(dict(title=title,episode=episode,reason=why))
    work=dict(version=VERSION,snapshot=saved["sha256"],target=digest(target),alreadyPresent=len(already),
              restoreFirst=locals_,additions=additions,manual=manual,policy="populate-only-unmonitored")
    return {**work,"sha256":digest(work)}

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    sub=ap.add_subparsers(dest="cmd",required=True)
    cap=sub.add_parser("snapshot"); cap.add_argument("state",type=Path); cap.add_argument("store",type=Path)
    prev=sub.add_parser("preview"); prev.add_argument("snapshot",type=Path)
    prev.add_argument("target_state",type=Path); prev.add_argument("--backup-state",type=Path)
    args=ap.parse_args()
    if args.cmd=="snapshot":
        path,created=capture(json.loads(args.state.read_text()),args.store)
        print(path.name,"created" if created else "retained")
    else:
        saved=load_snapshot(args.snapshot)
        state=json.loads(args.target_state.read_text())
        receipts=json.loads(args.backup_state.read_text()).get("backups",{}) if args.backup_state else {}
        print(json.dumps(plan(saved,state,receipts),indent=2))

if __name__=="__main__": main()
