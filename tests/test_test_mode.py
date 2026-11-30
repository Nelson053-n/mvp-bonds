import re

import jwt

from app.config import settings
from app.services.auth_service import auth_service


async def test_test_mode_code_is_scoped_short_lived_and_single_use(client, auth_headers, monkeypatch):
    key = "isolated-test-mode-key-for-tests-only"
    monkeypatch.setattr(settings, "test_mode_key", key)
    monkeypatch.setattr(settings, "test_mode_role", "issuer")
    assert (await client.post("/auth/test-mode", headers=auth_headers)).status_code == 404
    owner = auth_service.register("nelson", "isolated-account-password")
    owner_headers = {"Authorization": "Bearer " + owner["access_token"]}
    assert (await client.get("/auth/me", headers=owner_headers)).json()["test_mode"] is True
    response = await client.post("/auth/test-mode", headers=owner_headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "https://test.bondai.ru/auth/test-mode/accept" in response.text
    code = re.search(r'name="code" value="([^"]+)"', response.text)[1]
    payload = jwt.decode(code, key, algorithms=["HS256"],
                         issuer="https://bondai.ru", audience="https://test.bondai.ru")
    assert payload["sub"] == "nelson" and payload["exp"] - payload["iat"] == 60
    url = "https://test.bondai.ru/auth/test-mode/accept"
    assert (await client.post(url, data={"code": code})).status_code == 404
    monkeypatch.setattr(settings, "test_mode_role", "sandbox")
    expired = jwt.encode(payload | {"exp": payload["iat"] - 1}, key, algorithm="HS256")
    assert (await client.post(url, data={"code": expired})).status_code == 403
    assert (await client.post(url, data={"code": "bad"})).status_code == 403
    accepted = await client.post(url, data={"code": code})
    assert accepted.status_code == 200
    cookie = accepted.headers["set-cookie"].lower()
    assert all(flag in cookie for flag in ("secure", "httponly", "path=/", "samesite=lax"))
    assert "domain=" not in cookie
    assert (await client.post(url, data={"code": code})).status_code == 403
