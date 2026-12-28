"""Run the job of templates/notify-author.yml the way GitLab does: inputs filled in, then one shell."""

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = (ROOT / 'templates/notify-author.yml').read_text(encoding='utf-8')


def defaults():
    header = TEMPLATE.split('\n---\n')[0]
    found = re.findall(r'^    (\w+):\n      type: \w+\n      default: (.*)$', header, re.MULTILINE)
    return {name: value.strip("'") for name, value in found}


def interpolate(text, inputs):
    values = dict(defaults(), **inputs)
    return re.sub(r'\$\[\[ inputs\.(\w+) \]\]', lambda match: values[match.group(1)], text)


def script_items():
    lines = TEMPLATE.split('\n  script:\n')[1].split('\n')
    items = []
    for line in lines:
        if line == '    - |':
            items.append('')
        elif line.startswith('    - '):
            items.append(line[6:] + '\n')
        elif line.startswith('      ') or not line:
            items[-1] += line[6:] + '\n'
        else:
            raise ValueError('unexpected line in script: ' + line)
    return items


def job_variables(inputs):
    block = TEMPLATE.split('\n  variables:\n')[1].split('\n  script:\n')[0]
    pairs = [line.strip().split(': ', 1) for line in block.split('\n')]
    return {name: interpolate(value.strip("'"), inputs) for name, value in pairs}


def run_job(variables, inputs=None):
    """Return the exit code and the job log."""
    inputs = inputs or {}
    with tempfile.TemporaryDirectory() as directory:
        os.symlink(sys.executable, os.path.join(directory, 'python3'))
        # A file in the build directory must not be able to replace a module of Python.
        Path(directory, 'json.py').write_text('raise SystemExit("planted module was imported")')
        environment = {'PATH': directory + os.pathsep + os.environ['PATH'], 'no_proxy': '127.0.0.1,localhost'}
        environment.update(job_variables(inputs))
        # Project variables of GitLab win over variables of a job.
        environment.update(variables)
        script = interpolate(''.join(script_items()), inputs)
        result = subprocess.run(
            ['sh', '-e', '-c', script], cwd=directory, env=environment, capture_output=True, text=True, timeout=60
        )
    return result.returncode, result.stdout + result.stderr
