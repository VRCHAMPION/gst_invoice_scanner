from importlib.metadata import version


def test_audit_003_patched_dependencies():
    assert tuple(map(int, version("python-multipart").split("."))) >= (0, 0, 27)
    assert tuple(map(int, version("Pillow").split("."))) >= (12, 2, 0)
