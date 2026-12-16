from importlib.metadata import version


def test_audit_003_patched_dependencies():
    assert tuple(map(int, version("python-multipart").split("."))) >= (0, 0, 27)
    assert tuple(map(int, version("Pillow").split("."))) >= (12, 2, 0)


def test_audit_002_never_links_by_email():
    import uuid
    import pytest
    from fastapi import HTTPException
    from auth import _sync_user
    from models import User
    from conftest import TestingSessionLocal
    with TestingSessionLocal() as db:
        email = f"{uuid.uuid4()}@example.com"
        original = User(id=uuid.uuid4(), email=email, role="owner")
        db.add(original)
        db.commit()
        with pytest.raises(HTTPException) as exc:
            _sync_user(str(uuid.uuid4()), email, {}, db)
        assert exc.value.status_code == 409
        assert _sync_user(str(original.id), email, {}, db).id == original.id
