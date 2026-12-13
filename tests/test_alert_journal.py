from app.services.storage_service import storage_service


async def test_journal_persistent_private_idempotent(client, auth_headers):
    await client.patch('/admin/users/1/pro', json={'is_pro': True}, headers=auth_headers)
    pid = storage_service.create_portfolio(1, 'Alert tests')
    url = f'/portfolios/{pid}/alert-journal'
    data = [{'key': 'first', 'text': 'Original'}, {'key': 'second', 'text': 'Second'}]
    assert (await client.get(url)).status_code in (401, 403)
    assert (await client.post(url, json=data)).status_code in (401, 403)
    assert (await client.get(url, headers=auth_headers)).json() == []
    r = await client.post(url, headers=auth_headers, json=data)
    assert r.status_code == 200 and len(r.json()) == 2
    data[0]['text'] = 'Changed quote'
    await client.post(url, headers=auth_headers, json=data)
    history = await client.get(url, headers=auth_headers)
    assert 'no-store' in history.headers['cache-control']
    assert [x['text'] for x in history.json()] == ['Second', 'Original']
    assert all(x['closed'].endswith('Z') for x in history.json())
    assert not (await client.get('/portfolios/all/alert-journal', headers=auth_headers)).json()
    assert (await client.get('/portfolios/999999999/alert-journal', headers=auth_headers)).status_code in (403, 404)
    assert (await client.post(url, headers=auth_headers, json=[])).status_code == 400
