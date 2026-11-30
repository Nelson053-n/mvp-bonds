"""Read-only acceptance gate; pipe into the final runtime's python -I -."""
from importlib import metadata, util
from pathlib import Path
from shutil import which
import json
import os


def verify():
    packages = {d.metadata['Name'].lower().replace('_', '-'): d.version for d in metadata.distributions()}
    excluded = {'pytest', 'pytest-asyncio', 'pytest-cov', 'coverage', 'pluggy', 'iniconfig', 'pip'}
    forbidden = excluded.intersection(packages)
    if forbidden:
        raise SystemExit(f'unexpected runtime packages: {sorted(forbidden)}')
    for module in ('pytest', '_pytest', 'pytest_asyncio', 'pytest_cov', 'coverage', 'pluggy', 'iniconfig', 'pip', 'ensurepip'):
        if util.find_spec(module) is not None:
            raise SystemExit(f'unexpected import: {module}')
    for cmd in ('pip', 'pip3', 'pip3.12', 'pytest', 'py.test', 'coverage', 'coverage3'):
        if which(cmd):
            raise SystemExit(f'unexpected executable: {cmd}')
    if os.geteuid() == 0 or list(Path('/usr/local/lib').glob('python*/ensurepip/_bundled/pip*.whl')):
        raise SystemExit('unexpected runtime user or installer wheel')
    print(json.dumps(packages, sort_keys=True))


if __name__ == '__main__':
    verify()
