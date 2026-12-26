"""Signal forwarding to an srun fixture in a new local process group."""
import os,sys,signal,subprocess,tempfile,time,pty
from pathlib import Path
assert sys.platform=="linux"
with tempfile.TemporaryDirectory() as d:
    root=Path(d)
    for name in ['squeue','srun']:
        binary=root/name
        binary.write_text('#!/bin/sh\nexit 0\n' if name=='squeue' else
            '#!/usr/bin/python3 -B\nimport signal,sys,pathlib\n' +
            'for n in (1,15):signal.signal(n,lambda n,f: sys.exit(128+n))\n' +
            'pathlib.Path("ready").touch()\nsignal.pause()\n')
        binary.chmod(0o755)
    cmd='import os,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); import interactive_session as i;sys.exit(i.launch(Path("srun").resolve(),[],[],dict(os.environ)))'
    for sig in (signal.SIGHUP,signal.SIGTERM):
        master,slave=pty.openpty()
        p=subprocess.Popen([sys.executable,'-B','-c',cmd,str(Path.cwd()/"source")],cwd=d,
                           stdin=slave,stdout=slave,stderr=slave,start_new_session=True)
        try:
            until=time.monotonic()+8
            while not (root/"ready").exists():
                assert time.monotonic()<until
                time.sleep(.025)
            p.send_signal(sig)
            result=p.wait(10)
            assert result==128+sig,result
            print('PTY_FORWARD',sig.name,result)
        finally:
            os.close(slave);os.close(master)
            if p.poll() is None:os.killpg(p.pid,signal.SIGKILL)
            (root/"ready").unlink(missing_ok=True)
