import pytest
from ops.verify_release import inventory, verify


@pytest.fixture
def release(tmp_path):
    (tmp_path / 'app').mkdir()
    (tmp_path / 'certs').mkdir()
    (tmp_path / 'app/main.py').write_bytes(b'original')
    (tmp_path / 'requirements.txt').write_bytes(b'deps')
    return tmp_path, inventory(tmp_path)


def test_clean_release(release):
    assert verify(*release) == 2


@pytest.mark.parametrize('change', ['add', 'drop', 'edit', 'link'])
def test_drift(release, change):
    root, hashes = release
    main = root / 'app/main.py'
    if change == 'add':
        (root / 'app/extra.py').touch()
    elif change == 'drop':
        main.unlink()
    elif change == 'link':
        (root / 'app/link').symlink_to(main)
    else:
        main.write_bytes(b'changed')
    with pytest.raises(ValueError):
        verify(root, hashes)
