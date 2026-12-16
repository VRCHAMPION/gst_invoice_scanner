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


def test_audit_019_requires_issuer_expiry_audience_and_subject():
    import time, uuid, pytest
    from jose import jwt
    from fastapi import HTTPException
    from auth import decode_access_token, SECRET_KEY, SUPABASE_URL
    claims = {"iss": SUPABASE_URL + "/auth/v1", "aud": "authenticated",
              "exp": int(time.time()) + 60, "sub": str(uuid.uuid4()), "email": "test@example.com"}
    assert decode_access_token(jwt.encode(claims, SECRET_KEY, algorithm="HS256"))["sub"] == claims["sub"]
    for key in ("iss", "aud", "exp", "sub"):
        bad = dict(claims)
        del bad[key]
        with pytest.raises(HTTPException) as exc:
            decode_access_token(jwt.encode(bad, SECRET_KEY, algorithm="HS256"))
        assert exc.value.status_code == 401
    for key, value in (("iss", "https://wrong.example"), ("aud", "anon"), ("exp", 1)):
        with pytest.raises(HTTPException):
            decode_access_token(jwt.encode({**claims, key: value}, SECRET_KEY, algorithm="HS256"))


def test_audit_001_cookie_csrf_requires_origin_and_matching_tokens():
    from starlette.requests import Request
    from auth import csrf_allowed, csrf_token, ALLOWED_ORIGINS
    token = "synthetic-session"
    csrf = csrf_token(token)
    origin = sorted(ALLOWED_ORIGINS)[0]
    def req(origin_value, header, cookie=csrf):
        headers = [(b"cookie", f"sb_session={token}; sb_csrf={cookie}".encode())]
        if origin_value:
            headers.append((b"origin", origin_value.encode()))
        if header:
            headers.append((b"x-csrf-token", header.encode()))
        return Request({"type": "http", "method": "POST", "path": "/api/invoices/x/approve", "headers": headers})
    assert csrf_allowed(req(origin, csrf))
    assert not csrf_allowed(req("https://untrusted.example", csrf))
    assert not csrf_allowed(req(origin, None))
    assert not csrf_allowed(req(origin, csrf, "wrong"))
    assert not csrf_allowed(req(None, csrf))
