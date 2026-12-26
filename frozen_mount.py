"""Hosted Linux scratch check only. Never supplied a real folder or a service PID."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time


def exercise(root, server):
    started = time.monotonic()
    server.send_signal(signal.SIGSTOP)
    try:
        assert os.waitpid(server.pid, os.WUNTRACED)[1] == (signal.SIGSTOP << 8 | 0x7f)
        code = "import sys; print('enter open', flush=True); f=open(sys.argv[1]); print('open returned', flush=True); assert f.read().strip() == 'local sentinel'"
        plain = subprocess.Popen([sys.executable, '-I', '-c', code, str(root / 'AGENTS.md')], stdout=subprocess.PIPE, text=True)
        assert plain.stdout.readline().strip() == 'enter open'
        try:
            plain.wait(4)
        except subprocess.TimeoutExpired:
            print('CONTROL plain open outstanding after 4s, no result or exception; kernel wait:',
                  Path(f'/proc/{plain.pid}/wchan').read_text().strip(), flush=True)
        else:
            raise RuntimeError('plain open did not stay blocked')
    finally:
        server.send_signal(signal.SIGCONT)
    assert plain.wait(4) == 0 and plain.stdout.readline().strip() == 'open returned'
    print(f'CONTROL same open returned correct bytes after CONT, total {time.monotonic()-started:.2f}s', flush=True)
    env = {**os.environ, 'FROZEN_ROOT': str(root), 'FUSE_PID': str(server.pid)}
    subprocess.run([sys.executable, '-I', '-B', '-u', str(Path(__file__).resolve().with_name('driver.py'))], env=env, timeout=420, check=True)


def main():
    assert os.getenv('GITHUB_ACTIONS') == 'true' and os.environ.get('RUNNER_OS') == 'Linux'
    with tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as sandbox:
        real, root = Path(sandbox, 'backing'), Path(sandbox, 'project')
        root.mkdir()
        skill = real / '.agents/skills/parked/SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('---\nname: parked\ndescription: test-only skill\n---\nhello\n')
        (real / 'AGENTS.md').write_text('local sentinel\n')
        (real / 'read.txt').write_text('read-sentinel\n')
        from PIL import Image
        Image.new('RGB', (96, 64), (60, 110, 170)).save(real / 'picture.png')
        (real / 'edit.txt').write_text('edit-original\n')
        server = subprocess.Popen(['bindfs', '-f', '--no-allow-other', '-o', 'attr_timeout=0,entry_timeout=0,negative_timeout=0', str(real), str(root)])
        try:
            for _ in range(100):
                if root.is_mount():
                    break
                assert server.poll() is None
                time.sleep(0.05)
            assert root.is_mount() and (root / 'AGENTS.md').read_text().strip() == 'local sentinel'
            exercise(root, server)
        finally:
            server.send_signal(signal.SIGCONT)
            subprocess.run(['fusermount3', '-uz', str(root)], check=False, timeout=5)
            if server.poll() is None:
                server.terminate()
            server.wait(5)


if __name__ == '__main__':
    main()
