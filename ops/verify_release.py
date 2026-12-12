"""Compare a checkout or extracted /app tree against an immutable Git revision."""
import argparse
from hashlib import sha256
from pathlib import Path
import subprocess

SCOPE = ('app', 'certs', 'requirements.txt')


def git(*args):
    return subprocess.check_output(['git', *args])


def expected(revision):
    commit = git('rev-parse', '--verify', '--end-of-options', revision + '^{commit}').decode().strip()
    result = {}
    for entry in git('ls-tree', '-rz', commit, '--', *SCOPE).split(b'\0'):
        if not entry:
            continue
        meta, name = entry.decode().split('\t', 1)
        mode, kind, oid = meta.split()
        if mode not in ('100644', '100755') or kind != 'blob':
            raise ValueError('Not a regular file: ' + name)
        result[name] = sha256(git('cat-file', 'blob', oid)).digest()
    if not {'app/main.py', 'requirements.txt'} <= result.keys():
        raise ValueError('Incomplete release revision')
    return result


def inventory(root):
    found = {}

    def visit(path):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ValueError('Unexpected symlink: ' + name)
        if path.is_dir():
            for child in path.iterdir():
                visit(child)
        elif path.is_file():
            if path.parent.name == '__pycache__' and path.suffix == '.pyc':
                return
            found[name] = sha256(path.read_bytes()).digest()
        else:
            raise ValueError('Missing or special file: ' + name)

    for item in SCOPE:
        visit(root / item)
    return found


def verify(root, reference):
    actual = inventory(root)
    drift = sorted(name for name in actual.keys() | reference.keys()
                   if actual.get(name) != reference.get(name))
    if drift:
        raise ValueError('Release drift: ' + ', '.join(drift))
    return len(actual)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--root', type=Path, required=True)
    args = parser.parse_args()
    print(verify(args.root, expected(args.revision)), 'release files verified')
