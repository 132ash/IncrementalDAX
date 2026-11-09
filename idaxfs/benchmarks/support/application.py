"""Unmodified four-round Prettier commands, relocated onto the tested mount."""
import hashlib
import os
from pathlib import Path
import subprocess
import time


class Application:
    def __init__(self, root, fixture):
        self.root = Path(root)
        self.fixture = Path('/host') / fixture
        self.temporary = self.root / 'app-tmp'
        self.temporary.mkdir(exist_ok=True)
        self.environment = dict(os.environ, PATH=str(self.root / 'app-bin') + ':' + os.environ['PATH'],
            TMPDIR=str(self.temporary), GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='safe.directory',
            GIT_CONFIG_VALUE_0=str(self.root / 'prettier'))

    def run(self, number):
        rows = []
        for script in sorted((self.fixture / f'rounds/{number}/actions').glob('*.sh')):
            command = script.read_text().replace('/tmp/', str(self.temporary) + '/')
            start = time.monotonic_ns()
            result = subprocess.run(['bash', '-c', command], cwd=self.root / 'prettier',
                env=self.environment, text=True, capture_output=True, timeout=300)
            elapsed = time.monotonic_ns() - start
            rows.append(dict(step=script.stem, seconds=elapsed / 1e9,
                exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr))
            if result.returncode:
                raise RuntimeError(f'Prettier {number}/{script.stem}: {result.stderr}\n{result.stdout}')
            if number == 4 and script.stem == '004':
                assert 'type G = (A & B)[keyof C];' in result.stdout
        assert len(rows) == 8
        printer = self.root / 'prettier/src/language-js/printer-estree.js'
        return dict(round=number, steps=rows, seconds=sum(r['seconds'] for r in rows),
            printer_sha256=hashlib.sha256(printer.read_bytes()).hexdigest())
