"""On lab35: remove compiler caches only for verified terminal lab tasks."""
import argparse
import json
import shlex
from pathlib import Path
import re
import subprocess


from pool_status import Client, DEFAULT_PLATFORM, TERMINAL

# Sent over the platform SSH transport. Only remove owned regular files.
WORKER = r'''
import json, os, re, stat, sys
from pathlib import Path
root, ids, apply = json.load(sys.stdin)
base = Path(root) / 'runs'
if not base.is_absolute() or base.resolve() != base or not base.is_dir():
    raise ValueError("invalid runs root")
allowed = ('.cache/cuda', '.cache/warp', '.cache/triton', '.cache/inductor',
           '.cache/torchinductor', '.nv/ComputeCache')
def clean(folder, device):
    global count, blocks, skipped
    with os.scandir(folder) as entries:
        for entry in entries:
            st = entry.stat(follow_symlinks=False)
            if st.st_dev != device or st.st_uid != os.getuid():
                skipped += 1
            elif stat.S_ISDIR(st.st_mode):
                clean(entry.path, device)
            elif (stat.S_ISREG(st.st_mode) and st.st_nlink == 1
                  and not entry.name.lower().endswith(('.pt','.pth','.onnx','.ckpt','.safetensors','.pth.tar','.pkl','.npz','.log','.yaml','.yml','.mp4','.csv','.jsonl','.png','.jpg','.txt','.npz','.npy','.tar.gz','.zip','.bin.ckpt','.webm','.avi','.mkv','.mov','.pdf','.h5','.parquet','.tsv','.gif','.svg'))):
                if apply:
                    os.unlink(entry.path)
                count += 1
                blocks += st.st_blocks
            else:
                skipped += 1
for task in ids:
    if not re.fullmatch('[a-f0-9]{32}',task):
        raise ValueError("invalid task")
    count = blocks = skipped = 0
    run = base / task
    if run.resolve() != run:
        raise ValueError("linked task directory")
    for name in allowed:
        folder = run / name
        if folder.resolve() != folder:
            raise ValueError("linked cache directory")
        if folder.is_dir() and folder.stat().st_dev == base.stat().st_dev:
            clean(folder,base.stat().st_dev)
    print(json.dumps(dict(task=task, applied=apply, files=count, bytes=blocks*512, skipped=skipped, missing=not run.is_dir())),flush=True)
'''

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ids', nargs='+', help='Explicit task IDs on one host')
    parser.add_argument('--host', required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--outputs-verified', action='store_true',
                        help='Caller has checked final sync and original output directory')
    args = parser.parse_args()
    if args.apply and not args.outputs_verified:
        parser.error('verify outputs before --apply')
    if not all(re.fullmatch('[a-f0-9]{32}', i) for i in args.ids):
        parser.error('invalid task ID')
    cfg = json.loads((DEFAULT_PLATFORM/'config.local.json').read_text())['hosts'][args.host]
    token = (DEFAULT_PLATFORM/'.runtime/token').read_text().strip()
    tasks = {t['id']: t for t in Client('http://127.0.0.1:18735', token, 20).request('/tasks')}
    for tid in args.ids:
        t = tasks.get(tid, {})
        if t.get('state') not in TERMINAL or t.get('spec',{}).get('host') != args.host:
            parser.error('unknown, nonterminal or wrong host: '+tid)

    command = ['python3','-c',WORKER]
    if not cfg.get('local'):
        command = ['ssh','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',
                   '-o','IdentityAgent=none','-o','IdentitiesOnly=yes','-o','ConnectTimeout=10',
                   '-i',cfg['identity_file'],cfg['ssh'],shlex.join(command)]
    subprocess.run(command, input=json.dumps([cfg['root'],sorted(set(args.ids)),args.apply]),
                   text=True,check=True)

if __name__ == '__main__':
    main()
