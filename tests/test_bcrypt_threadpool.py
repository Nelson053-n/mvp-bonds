"""bcrypt вынесен в пул потоков: вход не блокирует event loop.

Раньше async-эндпоинт /auth/login вызывает синхронный auth_service.login,
и ~300 мс bcrypt.checkpw держали единственный поток event loop: параллельные
запросы (например /health) ждали окончания хеширования. Теперь bcrypt идёт
в run_in_threadpool, и loop свободен обслуживать других клиентов.
"""
import asyncio
import time

from app.services import auth_service as auth_mod


async def test_login_does_not_block_event_loop(client, monkeypatch):
    auth_mod.auth_service.register("loopuser", "isolated-password-123")

    real_checkpw = auth_mod.bcrypt.checkpw

    def slow_checkpw(password, hashed):
        # имитация CPU-работы bcrypt; без пула потоков она блокирует loop
        time.sleep(0.5)
        return real_checkpw(password, hashed)

    monkeypatch.setattr(auth_mod.bcrypt, "checkpw", slow_checkpw)

    async def do_login():
        return await client.post(
            "/auth/login",
            json={"username": "loopuser", "password": "isolated-password-123"},
        )

    login_task = asyncio.create_task(do_login())
    await asyncio.sleep(0.05)  # даём входу уйти в пул потоков

    t0 = time.monotonic()
    health = await client.get("/health")
    elapsed = time.monotonic() - t0

    assert health.status_code == 200
    # /health отработал, пока вход ещё «хеширует» в рабочем потоке — значит
    # event loop не был заблокирован. Если бы bcrypt шёл в loop, вход уже
    # завершился бы до того, как loop смог обслужить /health.
    assert not login_task.done()
    assert elapsed < 0.4

    resp = await login_task
    assert resp.status_code == 200
    assert resp.json()["username"] == "loopuser"


async def test_register_does_not_block_event_loop(client, monkeypatch):
    real_hashpw = auth_mod.bcrypt.hashpw

    def slow_hashpw(password, salt):
        time.sleep(0.5)
        return real_hashpw(password, salt)

    monkeypatch.setattr(auth_mod.bcrypt, "hashpw", slow_hashpw)

    async def do_register():
        return await client.post(
            "/auth/register",
            json={"username": "loopreg", "password": "isolated-password-123"},
        )

    reg_task = asyncio.create_task(do_register())
    await asyncio.sleep(0.05)
    health = await client.get("/health")
    assert health.status_code == 200
    assert not reg_task.done()
    resp = await reg_task
    assert resp.status_code == 201
