"""One-click APEX for Windows: double-click to open, run with --stop to stop.

Opens http://localhost:7842/ in your browser. If the server is not running yet,
starts it in the background first (no console window; output goes to
apex.log beside this file) and waits until it answers. Running it again while
the server is up just opens the browser.

Desktop shortcuts point here, run by the project's own pythonw.exe:
  APEX       .venv\\Scripts\\pythonw.exe launch_apex.pyw
  Stop APEX  .venv\\Scripts\\pythonw.exe launch_apex.pyw --stop
`--install-shortcuts` puts both on the Desktop ("Install APEX.cmd" runs it after
it has made the .venv). `--no-browser --quiet` is how Windows starts APEX at
sign-in when that is turned on in the page.
"""
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get('APEX_PORT', '7842'))
URL = f'http://localhost:{PORT}/'
PID_FILE = HERE / 'apex.pid'
LOG_FILE = HERE / 'apex.log'
LOG_KEEP = 2_000_000                       # bytes of apex.log kept when a start finds it larger
NO_WINDOW = 0x08000000


def running():
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/health', timeout=2) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        return e.code == 503                 # up, but reporting a problem: still running
    except OSError:
        return False


def message(text, title='APEX'):
    """A small Windows message box (this script has no console to print to)."""
    if '--quiet' in sys.argv:
        return
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)
    except Exception:
        pass


def trim_log():
    """Keep the end of a log that has grown past LOG_KEEP (it is appended to on every start)."""
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_KEEP:
            tail = LOG_FILE.read_bytes()[-LOG_KEEP // 2:]
            LOG_FILE.write_bytes(tail[tail.find(b'\n') + 1:])
    except OSError:
        pass


def start():
    python = HERE / '.venv' / 'Scripts' / 'python.exe'
    if not python.exists():
        python = Path(sys.executable)
    trim_log()
    log = open(LOG_FILE, 'a', encoding='utf-8')
    log.write(f'\n=== started {time.strftime("%Y-%m-%d %H:%M:%S")} ===\n')
    log.flush()
    flags = 0x00000008 | 0x00000200 | NO_WINDOW    # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    proc = subprocess.Popen([str(python), '-u', str(HERE / 'agent_server.py')], cwd=HERE, stdout=log,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags,
                            env=dict(os.environ, PYTHONIOENCODING='utf-8', APEX_LAUNCHER='1'))
    PID_FILE.write_text(str(proc.pid), encoding='utf-8')
    for _ in range(120):                   # up to 60 s (a first start creates the database)
        if running():
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.5)
    return running()


def stop():
    if not PID_FILE.exists():
        message('APEX is not running from this launcher.' if not running() else
                'APEX is running, but it was not started by this launcher.\n'
                'Close the window it is running in, or press Ctrl+C there.')
        return
    pid = PID_FILE.read_text(encoding='utf-8').strip()
    subprocess.run(['taskkill', '/PID', pid, '/T', '/F'], capture_output=True, creationflags=NO_WINDOW)
    PID_FILE.unlink(missing_ok=True)
    message('APEX stopped.')


def install_shortcuts():
    """"APEX" and "Stop APEX" on the Desktop, run by the project's pythonw (no console window)."""
    pyw = HERE / '.venv' / 'Scripts' / 'pythonw.exe'
    if not pyw.exists():
        pyw = Path(sys.executable).with_name('pythonw.exe')
    icon = HERE / 'assets' / 'apex.ico'
    q = lambda p: str(p).replace("'", "''")
    script = f"""
$desk = [Environment]::GetFolderPath('Desktop')
$sh = New-Object -ComObject WScript.Shell
foreach ($x in @(@('APEX', '', 'Open APEX, your job agent'), @('Stop APEX', ' --stop', 'Stop the APEX agent'))) {{
  $l = $sh.CreateShortcut((Join-Path $desk ($x[0] + '.lnk')))
  $l.TargetPath = '{q(pyw)}'
  $l.Arguments = '"{q(HERE / 'launch_apex.pyw')}"' + $x[1]
  $l.WorkingDirectory = '{q(HERE)}'
  $l.Description = $x[2]
  {"$l.IconLocation = '" + q(icon) + "'" if icon.exists() else ''}
  $l.Save()
}}
Write-Output $desk
"""
    r = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', script],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    if r.returncode != 0:
        message('Could not create the Desktop shortcuts:\n' + (r.stderr or r.stdout)[:400], 'APEX - error')
        return False
    print('Shortcuts created in', r.stdout.strip())
    return True


def main():
    if '--install-shortcuts' in sys.argv:
        sys.exit(0 if install_shortcuts() else 1)
    if '--stop' in sys.argv:
        stop()
        return
    if not running() and not start():
        message(f'APEX could not start. Details are in:\n{LOG_FILE}', 'APEX - error')
        return
    if '--no-browser' not in sys.argv:
        webbrowser.open(URL)


if __name__ == '__main__':
    main()
