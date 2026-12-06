"""Trusted snapshot and merge operations run only in isolated Linux containers."""

PATCH_WORKER = r"""
import base64, difflib, hashlib, json, os, shutil, stat, sys, tempfile
from pathlib import Path
from coding_harness.runtime.sandbox_worker import WorkspaceTools, _MAX_ENTRIES, _MAX_WORKSPACE
from coding_harness.tools.schema import relative_path

root = Path("/workspace")
def manifest(path):
    files = WorkspaceTools(path).inventory()
    result = {}
    for name, _ in files:
        item = path / name
        digest = hashlib.sha256()
        with item.open("rb") as stream:
            for chunk in iter(lambda:stream.read(65536),b""):
                digest.update(chunk)
        result[name] = [digest.hexdigest(), stat.S_IMODE(item.stat().st_mode) & 0o777]
    return result

def freeze():
    base,work = root/"baseline",root/"project"
    before,after = manifest(base),manifest(work)
    changed = sorted(p for p in before.keys() | after.keys() if before.get(p)!=after.get(p))
    if len(changed)>200:
        raise ValueError("Candidate has too many files")
    entries, preview, size = [], [], 0
    for p in changed:
        src = work/p
        size += src.stat().st_size if p in after else 0
        if size>1024*1024:
            raise ValueError("Candidate exceeds artifact limit")
        content = src.read_bytes() if p in after else b""
        entries.append({"path":p,"before":before.get(p),"after":after.get(p),
                        "content":base64.b64encode(content).decode()})
        small_base = p not in before or (base/p).stat().st_size<8192
        if len(preview)<12 and len(content)<8192 and small_base:
            old = (base/p).read_bytes() if p in before else b""
            diff = difflib.unified_diff(old.decode(errors="replace").splitlines(),
                content.decode(errors="replace").splitlines(),p,p,n=2,lineterm="")
            preview.extend(line[:180] for _,line in zip(range(12-len(preview)),diff))
    return {"entries":entries,"preview":"\n".join(preview)}

def merge(entries):
    current = manifest(root)
    conflicts = []
    paths = [e["path"] for e in entries]
    if len(paths)>200 or len(set(paths))!=len(paths):
        raise ValueError("Invalid candidate")
    total = sum((root / p).stat().st_size for p in current)
    new_dirs = set()
    file_count = len(current)
    for entry in entries:
        p = entry["path"]
        if relative_path(p)!=p:
            raise ValueError("Invalid candidate path")
        file = root / p
        if (current.get(p)!=entry["before"] or file.is_dir()
            or any(parent.is_file() for parent in file.parents if parent!=root)):
            conflicts.append(p)
        value = base64.b64decode(entry["content"],validate=True)
        if entry["before"] and p in current:
            total -= file.stat().st_size
        if entry["after"]:
            total += len(value)
            new_dirs.update(parent for parent in file.parents if not parent.exists())
        file_count += bool(entry["after"]) - bool(entry["before"])
        if entry["after"] and hashlib.sha256(value).hexdigest()!=entry["after"][0]:
            raise ValueError("Invalid candidate content")
    if conflicts:
        return {"conflicts":conflicts}
    directories = sum(1 for p in root.rglob("*") if p.is_dir())
    if total > _MAX_WORKSPACE or file_count + directories + len(new_dirs) > _MAX_ENTRIES:
        return {"rejected":"WORKSPACE_LIMIT"}
    # Prepare all file bytes before changing the shared tree. Roll back any local commit error.
    stage = Path(tempfile.mkdtemp(dir=root,prefix=".harness-merge-"))
    backups, installed, created = [], [], []
    safe_to_remove = True
    try:
        for i,e in enumerate(entries):
            if e["after"]:
                temp = stage/str(i)
                temp.write_bytes(base64.b64decode(e["content"]))
                temp.chmod(e["after"][1] & 0o777)
        for i,e in enumerate(entries):
            file = root / e["path"]
            missing = [p for p in file.parents if not p.exists()]
            for p in reversed(missing):
                p.mkdir()
                created.append(p)
            if e["before"]:
                backup=stage/("old"+str(i))
                os.replace(file,backup)
                backups.append((file,backup))
            if e["after"]:
                os.replace(stage/str(i),file)
                installed.append(file)
    except BaseException:
        safe_to_remove=False
        for file in reversed(installed):
            file.unlink()
        for file,backup in reversed(backups):
            os.replace(backup,file)
        for directory in reversed(created):
            directory.rmdir()
        safe_to_remove=True
        raise
    finally:
        if safe_to_remove:
            shutil.rmtree(stage)
    return {"applied":paths}

if os.getuid()!=10001 or os.environ.get("HARNESS_EXECUTION_PROTOCOL")!="1":
    sys.exit(4)
op=sys.argv[1]
if op=="clone":
    source=Path("/source")
    manifest(source)
    for name in ("baseline","project"):
        shutil.copytree(source,root/name,dirs_exist_ok=True)
    result={"cloned":True}
elif op=="freeze":
    result=freeze()
elif op=="measure":
    files=WorkspaceTools(root).inventory()
    result={"entries":len(files)}
elif op=="apply":
    result=merge(json.load(sys.stdin)["entries"])
else:
    sys.exit(4)
print(json.dumps(result,separators=(",",":")))
"""
