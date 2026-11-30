"""Build locally from a verified existing release. No Compose actions, pulls or mounts.

python ops/runtime/build.py LOCAL_SOURCE_TAG EXPECTED_IMAGE_ID GIT_SHA NEW_LOCAL_TAG
The build context contains only the runtime manifest and Dockerfile.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import tempfile


def inspect(image):
    return json.loads(sp.check_output(['docker', 'image', 'inspect', image]))[0]


def build(source, expected, revision, output):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', expected) or not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('full image ID and Git SHA required')
    if not all(re.fullmatch(r'[a-z0-9][a-z0-9._-]*:[a-zA-Z0-9._-]+', tag) for tag in (source, output)) or source == output:
        raise ValueError('use distinct, explicit local tags')
    image = inspect(source)
    if image['Id'] != expected:
        raise ValueError('release tag moved')
    cfg = image['Config']
    if set(cfg) - {'Env', 'Labels', 'Cmd', 'User', 'WorkingDir'}:
        raise ValueError('review additional image configuration before flattening')
    env = dict(item.split('=', 1) for item in cfg['Env'])
    mapping = {'PATH': 'RUNTIME_PATH', 'LANG': 'RUNTIME_LANG', 'GPG_KEY': 'PYTHON_GPG_KEY',
               'PYTHON_VERSION': 'PYTHON_VERSION', 'PYTHON_SHA256': 'PYTHON_SHA256'}
    if set(env) != mapping.keys() | {'PYTHONUNBUFFERED', 'PYTHONDONTWRITEBYTECODE'}:
        raise ValueError('unsupported base environment')
    labels = dict(cfg.get('Labels') or {})
    extra = {'io.bondai.runtime.base-image': expected, 'io.bondai.runtime.git-revision': revision}
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory() as tmp:
        manifest = Path(tmp) / 'requirements.txt'
        shutil.copyfile(root / 'requirements.txt', manifest)
        manifest.chmod(0o644)  # restrictive host umasks must not hide it from the service user
        shutil.copyfile(root / 'ops/runtime/Dockerfile', Path(tmp) / 'Dockerfile')
        args = ['docker', 'build', '--network=none', '--pull=false', '--build-arg', f'RELEASE_IMAGE={source}']
        for k, target in mapping.items():
            args.extend(['--build-arg', f'{target}={env[k]}'])
        for k, v in (labels | extra).items():
            args.extend(['--label', f'{k}={v}'])
        sp.run([*args, '-t', output, tmp], check=True, timeout=300)
    new = inspect(output)
    a, b = dict(cfg), dict(new['Config'])
    a['Env'], b['Env'] = sorted(a['Env']), sorted(b['Env'])
    a['Labels'] = labels | extra
    if a != b or image['Architecture'] != new['Architecture'] or image['Os'] != new['Os']:
        raise RuntimeError('image configuration changed unexpectedly')
    if set(image['RootFS']['Layers']) & set(new['RootFS']['Layers']):
        raise RuntimeError('unexpected inherited layer')
    print('CLEAN_IMAGE', new['Id'], 'size', image['Size'], '->', new['Size'], flush=True)


if __name__ == '__main__':
    build(*sys.argv[1:])
