"""A sandbox-only diagnostic that ignores repository configuration and caches."""

RUFF_SCRIPT = """
import hashlib,json,shutil,subprocess,sys
from pathlib import Path
from coding_harness.runtime.sandbox_worker import WorkspaceTools

path, digest = json.load(sys.stdin)
raw,_ = WorkspaceTools(Path('/workspace')).read_bytes(path)
exe = shutil.which('ruff')
issues = []
if exe and hashlib.sha256(raw).hexdigest()==digest:
    p = subprocess.run([exe,'check','--isolated','--no-cache','--output-format=json',
                        '--select=E9,F63,F7,F82','--stdin-filename',path,'-'],
                       input=raw,capture_output=True,timeout=4)
    if p.returncode==1:
        for item in json.loads(p.stdout)[:12]:
            code = item.get('code')
            line = item.get('location',{}).get('row')
            if isinstance(code,str) and isinstance(line,int):
                issues.append(f"{code} line {line}")
print(json.dumps(issues))
"""
