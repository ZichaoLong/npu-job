"""Fenced offline recovery from a sealed, trusted cold copy."""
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


def validate(root, expected, target, slurm, target_identity, version, *, same=False):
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
            if empty and not same:
                require(not db.execute("SELECT 1 FROM event WHERE kind='submit' LIMIT 1").fetchone()
                        and not state['usage'] and not state.get('start_age_history'), 'target is not empty')
    if same:
        d['observations'] = verify_prefix(root/'jobs.sqlite', target/'private/jobs.sqlite')
    return d


def verify_prefix(source, target):
    """Reject missing or divergent history without fetching the ledger into RAM."""
    with contextlib.ExitStack() as stack:
        def events(path, flags):
            db = stack.enter_context(contextlib.closing(sqlite3.connect(path.resolve().as_uri()+flags, uri=True)))
            return iter(db.execute('SELECT * FROM event ORDER BY rowid'))
        saved = events(source, '?mode=ro&immutable=1')
        extra = 0
        h = hashlib.sha256()
        for row in events(target, '?mode=ro'):
            original = next(saved, None)
            if original is not None:
                require(row == original, 'target has newer or different history')
                continue
            # A paused controller still records observations every minute and
            # immediately on drain. Do not lose that history or admit new work.
            require(len(row)==5 and row[2:4]==('observation','-'), 'target has newer or different history')
            data = json.loads(row[4])
            idle = data['idle']
            require(data['groups']=={} and data['reservations']=={} and
                    set(idle)<= {'paused','drained'} and all(type(n) is int and n>0 for n in idle.values())
                    and sum(idle.values())==SITE['devices'], 'target activity after snapshot')
            h.update(json.dumps(row).encode()+b'\n')
            extra += 1
        return dict(count=extra,sha256=h.hexdigest()) if extra else None


def native_history():
    """Fingerprint ordered jobs and steps. Restart can refresh only the job mod_time."""
    import reset
    import subprocess
    import tempfile
    result = {}
    for table,order in ((reset.JOB,'job_db_inx'),(reset.CLUSTER+'_step_table','job_db_inx,id_step,step_het_comp')):
        cols = reset.sql("SELECT column_name FROM information_schema.columns WHERE table_schema=DATABASE() "
                         f"AND table_name='{table}' ORDER BY ordinal_position").splitlines()
        if table==reset.JOB and 'mod_time' in cols:
            cols.remove('mod_time')
        require(set(order.split(','))<=set(cols) and all(re.fullmatch('[a-zA-Z0-9_]+',c) for c in cols),
                'incomplete native job or step schema')
        # Hex-encoded values and a distinct NULL marker avoid ambiguities for arbitrary
        # user-provided strings. Only fixed-size row digests reach the private temp file.
        fields = ','.join(f"IFNULL(HEX(CAST(`{c}` AS BINARY)),'N')" for c in cols)
        query = f"SELECT SHA2(CONCAT_WS(':',{fields}),256) FROM {table} ORDER BY {order}"
        h = hashlib.sha256(json.dumps(cols).encode())
        with tempfile.TemporaryFile() as rows:
            subprocess.run([*reset.MYSQL,'--quick',reset.DB,'-e',query],stdout=rows,timeout=1800,check=True)
            rows.seek(0)
            for row in rows:
                require(re.fullmatch(rb'[0-9a-f]{64}\n',row), 'invalid native row checksum')
                h.update(row)
        result[table] = h.hexdigest()
    return result


def compare_history(meta):
    import reset
    count = reset.accounting_count()
    if not count and not int(reset.sql('SELECT COUNT(*) FROM '+reset.CLUSTER+'_step_table')):
        return
    require(count==meta['accounting'] and native_history()==meta['job_tables'],
            'divergent native job or step records, preserve and reconcile before recovery')


def same_epoch(root, expected, native_version):
    import reset
    require(not os.path.lexists(access.GATE) and not os.path.lexists(BASE/'private/replacement.pending'),
            'existing maintenance or incomplete restore')
    require(access.read(access.CONTROL).get('frozen'), 'pause before offline restore')
    require(not any((BASE/'admission/tickets').iterdir()), 'admission tickets remain')
    snapshot = expected or digest(root/'replacement.json')
    data = validate(root, snapshot, BASE, Path('/etc/slurm'), identities(BASE/'admission'),
                    native_version, same=True)
    require(data['epoch']==current_epoch(), 'wrong epoch')
    require(data['require_shared']==access.read(access.STATE)['require_shared'],
            'access policy changed')
    for path in (root/'admission').glob('user-*'):
        require(path.read_bytes()==(BASE/'admission'/path.name).read_bytes(), 'admission changed')
    reset.schema(reset.DB)
    meta = json.loads((root/'manifest.json').read_text())
    compare_history(meta)
    require(reset.sequence(Path('/var/lib/slurm/ctld/job_state')) <= reset.sequence(root/'slurm-ctld/job_state'),
            'target has more native history')
    data['snapshot'] = snapshot
    return data


def target_control(root):
    # For replacement, retain protections set on either machine until review.
    old = access.read(root/'control.json')
    target = access.read(access.CONTROL)
    return dict(old, frozen=True, offline=old.get('offline',0) | target.get('offline',0),
                require_shared=bool(old.get('require_shared') or target.get('require_shared')))


def prepare(root, expected, native_version):
    import reset
    target_epoch = current_epoch()
    require(target_epoch != 'initial', 'require fresh installation with explicit target epoch')
    require(not access.GATE.exists() and not (BASE/'private/replacement.pending').exists(),
            'existing maintenance or incomplete restore')
    s = access.read(access.STATE)
    require(not s['roster'] and not s['applied'] and not s.get('pending'), 'remove old direct authorizations')
    require(access.read(access.CONTROL).get('frozen'), 'pause new target first')
    require(not any((BASE/'admission/tickets').iterdir()), 'admission tickets remain')
    d = validate(root, expected, BASE, Path('/etc/slurm'), identities(BASE/'admission'),native_version)
    require(json.loads((root/'manifest.json').read_text()).get('portable') is True, 'portable cold backup required')
    require(target_epoch != d['epoch'], 'use normal restore for the same epoch')
    d['target_epoch'] = target_epoch
    reset.schema(reset.DB)
    target_control(root)
    require(reset.accounting_count()==0 and reset.sql('SELECT COUNT(*) FROM '+reset.CLUSTER+'_step_table')=='0'
            and reset.sequence(Path('/var/lib/slurm/ctld/job_state'))==1,
            'target controller has prior activity')
    return d


def install_gate(text):
    # Link a fully initialized gate without ever replacing another owner's gate.
    import tempfile
    fd, name = tempfile.mkstemp(dir=access.GATE.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fchown(stream.fileno(),0,grp.getgrnam('slurm').gr_gid)
            os.fchmod(stream.fileno(),0o640)
            os.fsync(stream.fileno())
        os.link(name,access.GATE)
    finally:
        os.unlink(name)
    sync_dir(access.GATE.parent)


def begin(expected):
    install_gate('offline replacement: '+expected+'\n')
    publish(BASE/'private/replacement.pending',expected+'\n',0o600)


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify_import(folder, metadata, expected, observations=None):
    import reset
    require(access.GATE.read_bytes()==('offline replacement: '+expected+'\n').encode()
            and (BASE/'private/replacement.pending').read_text().strip()==expected,
            'recovery fence changed')
    reset.schema(reset.DB)
    require(reset.accounting_count()==metadata['accounting'], 'native accounting count changed')
    require(native_history()==metadata['job_tables'], 'native job or step history changed')
    if observations:
        require(verify_prefix(folder/'jobs.sqlite',BASE/'private/jobs.sqlite')==observations,
                'paused observations changed during recovery')
    else:
        require(digest(BASE/'private/jobs.sqlite')==digest(folder/'jobs.sqlite'), 'ledger copy failed')
    require(access.read(access.CONTROL)['frozen'], 'pause missing')
    # Offline controller spool and SQLite must reach storage before the fence is lifted.
    os.sync()


def clear_pending():
    (BASE/'private/replacement.pending').unlink()
    sync_dir(BASE/'private')


def finish(data):
    # Source rosters, grants and node permissions never become host authorizations.
    s = access.read(access.STATE)
    s['require_shared'] = s['require_shared'] or data['require_shared']
    access.store(s)
    if data['epoch']!='initial':
        publish(EPOCH_FILE, data['epoch']+'\n')
    else:
        import reset
        reset.remove(EPOCH_FILE)
    clear_pending()
