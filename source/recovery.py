"""Offline replacement of an empty standalone backend, from a trusted cold copy."""
import contextlib
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import sqlite3
import stat

from common import BASE, publish
from settings import SITE, current_epoch, EPOCH_FILE
from product import VERSION
import access


def require(ok, why):
    if not ok:
        raise ValueError(why)


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def contents(root):
    items = {}
    for p in sorted(root.rglob('*')):
        name = p.relative_to(root).as_posix()
        if name == 'replacement.json':
            continue
        st = p.lstat()
        require(stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode), 'unsupported snapshot entry: ' + name)
        items[name] = [st.st_uid, st.st_gid, st.st_mode, digest(p) if p.is_file() else None]
    return items


def identities(admission):
    users = {}
    for p in admission.glob('user-*'):
        u = pwd.getpwuid(int(p.name[5:]))
        users[p.name] = [u.pw_name, u.pw_gid]
    slurm = pwd.getpwnam('slurm')
    return dict(users=users, slurm=[slurm.pw_uid, slurm.pw_gid, grp.getgrnam('slurm').gr_gid])


def record(root):
    """Only cold, drained, scheduled images are exportable."""
    m = json.loads((root/'manifest.json').read_text())
    require(m['cold'] and not m['jobs'] and not m['active'], 'require drained cold snapshot')
    require((root/'admission/access').read_text() == 'scheduled\n' and
            not (root/'admission/maintenance').exists(), 'unexpected source access mode')
    require(not any((root/'node/active').glob('[0-9]*')), 'source leases remain')
    import reset
    reset.schema(reset.DB)
    s = access.read(access.STATE)
    require(s['mode']=='scheduled' and not s['applied'] and not s.get('pending'), 'source is not scheduled')
    data = dict(schema=1, product=VERSION, site=SITE, epoch=m['epoch'],
                identities=identities(root/'admission'), require_shared=s['require_shared'], files=contents(root))
    publish(root/'replacement.json',json.dumps(data,sort_keys=True)+'\n',0o600)
    return digest(root/'replacement.json')


def validate(root, expected, target, slurm, target_identity, version):
    p = root/'replacement.json'
    require(not p.is_symlink() and p.is_file() and digest(p)==expected, 'wrong replacement digest')
    d = json.loads(p.read_bytes())
    require(d['schema']==1 and d['product']==VERSION and d['site']==SITE, 'different product, site or topology')
    require(d['files']==contents(root), 'changed snapshot or lost numeric ownership')
    meta = json.loads((root/'manifest.json').read_text())
    require(meta['version']==version and meta['cold'] and not meta['jobs'] and not meta['active'],
            'incompatible controller snapshot')
    require(d['epoch']==meta['epoch'] and re.fullmatch('initial|[0-9a-f]{32}', d['epoch']), 'bad epoch')
    require(d['identities']==target_identity, 'recreate original identities and admission set first')
    require(contents(slurm)==contents(root/'slurm-conf'), 'target Slurm configuration differs')
    require(not any((target/'grants').glob('[0-9]*')) and
            not any((target/'private/node/active').glob('[0-9]*')), 'target leases remain')
    require((root/'admission/access').read_text()=='scheduled\n' and
            not (root/'admission/maintenance').exists(), 'invalid snapshot access')
    require(not any((root/'node/active').glob('[0-9]*')), 'snapshot contains active leases')
    for f,empty in ((root/'jobs.sqlite',False),(target/'private/jobs.sqlite',True)):
        with contextlib.closing(sqlite3.connect(f.resolve().as_uri()+'?mode=ro&immutable=1' if not empty else f.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            require(db.execute('PRAGMA quick_check').fetchone()==('ok',), 'inconsistent ledger')
            state = json.loads(db.execute('SELECT data FROM state WHERE id=1').fetchone()[0])
            require(not state['jobs'], 'unreleased jobs')
            if empty:
                require(not db.execute("SELECT 1 FROM event WHERE kind='submit' LIMIT 1").fetchone()
                        and not state['usage'] and not state.get('start_age_history'), 'target is not empty')
    return d


def prepare(root, expected, native_version):
    import reset
    target_epoch = current_epoch()
    require(target_epoch != 'initial', 'require fresh installation with explicit target epoch')
    require(not access.GATE.exists() and not (BASE/'private/replacement.pending').exists(),
            'existing maintenance or incomplete restore')
    s = access.read(access.STATE)
    require(not s['roster'] and not s['applied'] and not s.get('pending'), 'remove old direct authorizations')
    require(access.read(access.CONTROL).get('frozen'), 'pause new target first')
    d = validate(root, expected, BASE, Path('/etc/slurm'), identities(BASE/'admission'),native_version)
    require(target_epoch != d['epoch'], 'use normal restore for the same epoch')
    d['target_epoch'] = target_epoch
    reset.schema(reset.DB)
    require(reset.accounting_count()==0 and reset.sequence(Path('/var/lib/slurm/ctld/job_state'))==1,
            'target controller has prior activity')
    return d


def begin(expected):
    publish(BASE/'private/replacement.pending',expected+'\n',0o600)
    publish(access.GATE,'offline replacement: '+expected+'\n')
    os.chown(access.GATE,0,grp.getgrnam('slurm').gr_gid)
    os.chmod(access.GATE,0o640)


def finish(data):
    # Source rosters, grants and node permissions never become host authorizations.
    s = access.read(access.STATE)
    s['require_shared'] = data['require_shared']
    access.store(s)
    if data['epoch']!='initial':
        publish(EPOCH_FILE, data['epoch']+'\n')
    else:
        import reset
        reset.remove(EPOCH_FILE)
    (BASE/'private/replacement.pending').unlink()
