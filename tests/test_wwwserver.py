"""WWW server tests."""
import pytest
import pytest_asyncio
from struct import pack, unpack
from aiohttp import ClientSession
from pymscada.www_server import WwwServer, WSHandler
from pymscada.protocol_constants import COMMAND, TYPE


@pytest_asyncio.fixture
async def www_server(bus_server, free_port):
    """Yield a function to start a WwwServer, it returns the web port."""
    servers = []

    async def start(**kwargs):
        port = free_port
        server = WwwServer(bus_port=bus_server, port=port, **kwargs)
        servers.append(server)
        await server.start()
        return port

    yield start
    for server in servers:
        await server.runner.cleanup()
        await server.busclient.shutdown()


@pytest_asyncio.fixture
async def browser():
    """Yield a function to open a websocket as the web client does."""
    async with ClientSession() as session:

        async def open_ws(port):
            return await session.ws_connect(f'http://127.0.0.1:{port}/ws')

        yield open_ws


@pytest.mark.asyncio
async def test_connect_sends_config_and_pages(www_server, browser):
    """A new websocket is sent the config then the pages."""
    config = {'name': 'test'}
    pages = [{'name': 'Page', 'items': []}]
    ws = await browser(await www_server(config=config, pages=pages))
    assert await ws.receive_json(timeout=5) == {
        'type': 'config', 'payload': config}
    assert await ws.receive_json(timeout=5) == {
        'type': 'pages', 'payload': pages}


@pytest.mark.asyncio
async def test_sub_sends_bus_value(www_server, browser, connect):
    """Subscribing sends the tag info then the value held by the bus."""
    bus = await connect()
    tag_id = await bus.get_id(b'www_float')
    bus.write(COMMAND.SET, tag_id, pack('!Bd', TYPE.FLOAT, 1.5), 123)
    ws = await browser(await www_server(tag_info={'www_float': {}}))
    await ws.receive_json(timeout=5)
    await ws.receive_json(timeout=5)
    await ws.send_json(
        {'type': 'sub', 'tagname': 'www_float', 'value': None})
    info = await ws.receive_json(timeout=5)
    assert info['type'] == 'tag_info'
    assert info['payload']['id'] == tag_id
    data = await ws.receive_bytes(timeout=5)
    assert unpack('!HHQd', data) == (tag_id, TYPE.FLOAT, 123, 1.5)


@pytest.mark.asyncio
async def test_serve_path_files(www_server, tmp_path):
    """Serve a nested file, refuse a folder and report a missing file."""
    (tmp_path / 'sub' / 'folder').mkdir(parents=True)
    (tmp_path / 'sub' / 'file.txt').write_text('served')
    port = await www_server(serve_path=str(tmp_path))
    url = f'http://127.0.0.1:{port}/sub'
    async with ClientSession() as session:
        async with session.get(f'{url}/file.txt') as response:
            assert response.status == 200
            assert await response.text() == 'served'
        async with session.get(f'{url}/folder') as response:
            assert response.status == 403
        async with session.get(f'{url}/missing.txt') as response:
            assert response.status == 404


@pytest.mark.asyncio
async def test_no_serve_path_is_forbidden(www_server):
    """Nested paths are refused when serve_path is not configured."""
    port = await www_server()
    async with ClientSession() as session:
        url = f'http://127.0.0.1:{port}/sub/file.txt'
        async with session.get(url) as response:
            assert response.status == 403


@pytest.mark.asyncio
@pytest.mark.parametrize('request_path', [
    '/{secret}', '/sub/..%2F..%2Fsecret.txt'])
async def test_serve_path_refuses_outside(www_server, tmp_path,
                                          request_path):
    """Files outside serve_path are not served."""
    (tmp_path / 'served' / 'sub').mkdir(parents=True)
    secret = tmp_path / 'secret.txt'
    secret.write_text('secret')
    port = await www_server(serve_path=str(tmp_path / 'served'))
    url = f'http://127.0.0.1:{port}' + request_path.format(secret=secret)
    async with ClientSession() as session:
        async with session.get(url) as response:
            assert response.status in (403, 404)


@pytest.mark.asyncio
@pytest.mark.parametrize('configured, filename', [
    (False, '{secret}'), (True, '{secret}'), (True, '../secret.txt')])
async def test_get_path_refuses_outside(www_server, tmp_path, configured,
                                        filename):
    """Encoded slashes cannot reach files outside the web folder."""
    secret = tmp_path / 'secret.txt'
    secret.write_text('secret')
    (tmp_path / 'web').mkdir()
    get_path = str(tmp_path / 'web') if configured else None
    port = await www_server(get_path=get_path)
    name = filename.format(secret=secret).replace('/', '%2F')
    async with ClientSession() as session:
        async with session.get(f'http://127.0.0.1:{port}/{name}') as response:
            assert response.status in (403, 404)


@pytest.mark.asyncio
@pytest.mark.parametrize('configured', [False, True])
async def test_get_path_serves_index(www_server, tmp_path, configured):
    """The index is served from get_path or else the html package."""
    (tmp_path / 'index.html').write_text('served')
    get_path = str(tmp_path) if configured else None
    port = await www_server(get_path=get_path)
    async with ClientSession() as session:
        url = f'http://127.0.0.1:{port}/index.html'
        async with session.get(url) as response:
            assert response.status == 200
            assert (await response.text() == 'served') is configured


@pytest.mark.asyncio
async def test_ignored_requests_keep_ws_usable(www_server, browser):
    """Requests with no action send nothing and leave the websocket open."""
    ws = await browser(await www_server(tag_info={'www_usable': {}}))
    await ws.receive_json(timeout=5)
    await ws.receive_json(timeout=5)
    for action in ['sub', 'get', 'unsub']:
        await ws.send_json(
            {'type': action, 'tagname': 'www_unknown', 'value': None})
    await ws.send_bytes(b'binary')
    await ws.send_json(
        {'type': 'sub', 'tagname': 'www_usable', 'value': None})
    info = await ws.receive_json(timeout=5)
    assert info['type'] == 'tag_info'
    assert info['payload']['name'] == 'www_usable'


@pytest.mark.asyncio
@pytest.mark.parametrize('tagtype, typecode, payload', [
    ('int', TYPE.INT, pack('!q', -7)),
    ('str', TYPE.STR, b'text'),
    ('bytes', TYPE.BYTES, b'\0\0data')])
async def test_sub_sends_binary_value(www_server, browser, connect,
                                      tagtype, typecode, payload):
    """Int, str and bytes values are sent as binary frames."""
    tagname = f'www_{tagtype}'
    bus = await connect()
    tag_id = await bus.get_id(tagname.encode())
    bus.write(COMMAND.SET, tag_id, pack('!B', typecode) + payload, 123)
    ws = await browser(await www_server(
        tag_info={tagname: {'type': tagtype}}))
    await ws.receive_json(timeout=5)
    await ws.receive_json(timeout=5)
    await ws.send_json({'type': 'sub', 'tagname': tagname, 'value': None})
    info = await ws.receive_json(timeout=5)
    assert info['payload']['id'] == tag_id
    data = await ws.receive_bytes(timeout=5)
    assert data == pack('!HHQ', tag_id, typecode, 123) + payload


@pytest.mark.asyncio
@pytest.mark.parametrize('tagtype, payload, value', [
    ('list', b'[1, 2]', [1, 2]),
    ('dict', b'{"a": 1}', {'a': 1})])
async def test_sub_sends_json_value(www_server, browser, connect,
                                    tagtype, payload, value):
    """List and dict values are sent as JSON."""
    tagname = f'www_{tagtype}'
    bus = await connect()
    tag_id = await bus.get_id(tagname.encode())
    bus.write(COMMAND.SET, tag_id, pack('!B', TYPE.JSON) + payload, 123)
    ws = await browser(await www_server(
        tag_info={tagname: {'type': tagtype}}))
    await ws.receive_json(timeout=5)
    await ws.receive_json(timeout=5)
    await ws.send_json({'type': 'sub', 'tagname': tagname, 'value': None})
    info = await ws.receive_json(timeout=5)
    assert info['payload']['id'] == tag_id
    assert await ws.receive_json(timeout=5) == {
        'type': 'tag',
        'payload': {'tagid': tag_id, 'time_us': 123, 'value': value}}


@pytest.mark.asyncio
async def test_sub_before_value_then_updates(www_server, browser, connect):
    """Values follow later bus updates, a repeat sub resends the latest."""
    bus = await connect()
    tag_id = await bus.get_id(b'www_later')
    ws = await browser(await www_server(tag_info={'www_later': {}}))
    await ws.receive_json(timeout=5)
    await ws.receive_json(timeout=5)
    sub = {'type': 'sub', 'tagname': 'www_later', 'value': None}
    await ws.send_json(sub)
    info = await ws.receive_json(timeout=5)
    assert info['type'] == 'tag_info'
    for time_us, value in [(123, 1.5), (456, 2.5)]:
        bus.write(COMMAND.SET, tag_id, pack('!Bd', TYPE.FLOAT, value),
                  time_us)
        assert await ws.receive_bytes(timeout=5) == pack(
            '!HHQd', tag_id, TYPE.FLOAT, time_us, value)
    await ws.send_json(sub)
    assert await ws.receive_json(timeout=5) == info
    assert await ws.receive_bytes(timeout=5) == pack(
        '!HHQd', tag_id, TYPE.FLOAT, 456, 2.5)


@pytest.mark.asyncio
async def test_set_reaches_bus(www_server, browser, connect):
    """Only a subscribed set of the right type reaches the bus."""
    bus = await connect()
    tag_id = await bus.get_id(b'www_set')
    bus.write(COMMAND.SUB, tag_id, b'')
    assert (await bus.read_full())[3] == b''
    ws = await browser(await www_server(tag_info={'www_set': {}}))
    await ws.receive_json(timeout=5)
    await ws.receive_json(timeout=5)
    await ws.send_json({'type': 'set', 'tagname': 'www_set', 'value': 0.5})
    await ws.send_json({'type': 'sub', 'tagname': 'www_set', 'value': None})
    await ws.receive_json(timeout=5)
    await ws.send_json({'type': 'set', 'tagname': 'www_set', 'value': 'x'})
    await ws.send_json({'type': 'set', 'tagname': 'www_set', 'value': 2.5})
    command, read_id, _, value = await bus.read_full()
    assert (command, read_id) == (COMMAND.SET, tag_id)
    assert value == pack('!Bd', TYPE.FLOAT, 2.5)


@pytest.mark.asyncio
@pytest.mark.parametrize('tagname, request_value, file_data', [
    ('www_rta', {'action': 'GET'}, None),
    ('www_rta_file', {'File': 'a.txt'}, 'content')])
async def test_rta_reaches_bus(www_server, browser, bus_echo, tagname,
                               request_value, file_data):
    """An RTA arrives with the client id and any text frame file data."""
    await bus_echo({'rta': tagname})
    ws = await browser(await www_server(
        tag_info={tagname: {'type': 'dict'}}))
    await ws.receive_json(timeout=5)
    await ws.receive_json(timeout=5)
    await ws.send_json({'type': 'sub', 'tagname': tagname, 'value': None})
    await ws.receive_json(timeout=5)
    assert (await ws.receive_json(timeout=5))['payload']['value'] == {}
    await ws.send_json(
        {'type': 'rta', 'tagname': tagname, 'value': request_value})
    expected = dict(request_value)
    if file_data:
        await ws.send_str(file_data)
        expected['_file_data'] = file_data
    echo = (await ws.receive_json(timeout=5))['payload']['value']
    expected['__rta_id__'] = echo['__rta_id__']
    assert echo['data'] == expected


@pytest.mark.asyncio
async def test_rta_id_filters_values(www_server, browser, connect, bus_echo):
    """Addressed dict and bytes values reach one client, 0 reaches all."""
    await bus_echo({'rta': 'www_ids'})
    bus = await connect()
    dict_id = await bus.get_id(b'www_to_dict')
    bytes_id = await bus.get_id(b'www_to_bytes')

    def send(rta_id):
        bus.write(COMMAND.SET, dict_id,
                  bytes([TYPE.JSON]) + b'{"__rta_id__": %d}' % rta_id)
        bus.write(COMMAND.SET, bytes_id, pack('!BH', TYPE.BYTES, rta_id))

    send(0)
    tag_info = {'www_ids': {'type': 'dict'},
                'www_to_dict': {'type': 'dict'},
                'www_to_bytes': {'type': 'bytes'}}
    names = list(tag_info)
    port = await www_server(tag_info=tag_info)
    clients = [await browser(port), await browser(port)]
    for ws in clients:
        await ws.receive_json(timeout=5)
        await ws.receive_json(timeout=5)
        for tagname in names:
            await ws.send_json(
                {'type': 'sub', 'tagname': tagname, 'value': None})
            await ws.receive_json(timeout=5)
            await ws.receive(timeout=5)
    rta_ids = []
    for ws in clients:
        await ws.send_json(
            {'type': 'rta', 'tagname': 'www_ids', 'value': {}})
        echo = await ws.receive_json(timeout=5)
        rta_ids.append(echo['payload']['value']['__rta_id__'])
    assert rta_ids[0] != rta_ids[1]
    for rta_id in [*rta_ids, 0]:
        send(rta_id)
    for ws, own_id in zip(clients, rta_ids):
        for rta_id in [own_id, 0]:
            message = await ws.receive_json(timeout=5)
            assert message['payload']['value'] == {'__rta_id__': rta_id}
            assert await ws.receive_bytes(timeout=5) == pack(
                '!HHQH', bytes_id, TYPE.BYTES, 0, rta_id)


@pytest.mark.asyncio
async def test_concurrent_sub_reaches_both(www_server, browser):
    """Clients subscribing to a new tag together both get its info."""
    port = await www_server(tag_info={'www_together': {}})
    clients = [await browser(port), await browser(port)]
    for ws in clients:
        await ws.receive_json(timeout=5)
        await ws.receive_json(timeout=5)
    for ws in clients:
        await ws.send_json(
            {'type': 'sub', 'tagname': 'www_together', 'value': None})
    for ws in clients:
        info = await ws.receive_json(timeout=5)
        assert info['type'] == 'tag_info'


@pytest.mark.asyncio
async def test_disconnect_keeps_other_client(www_server, browser, connect):
    """A client still gets updates after another disconnects."""
    bus = await connect()
    tag_id = await bus.get_id(b'www_shared')
    bus.write(COMMAND.SET, tag_id, pack('!Bd', TYPE.FLOAT, 1.5), 123)
    port = await www_server(tag_info={'www_shared': {}})
    clients = [await browser(port), await browser(port)]
    for ws in clients:
        await ws.receive_json(timeout=5)
        await ws.receive_json(timeout=5)
        await ws.send_json(
            {'type': 'sub', 'tagname': 'www_shared', 'value': None})
        await ws.receive_json(timeout=5)
        await ws.receive_bytes(timeout=5)
    await clients[0].close()
    bus.write(COMMAND.SET, tag_id, pack('!Bd', TYPE.FLOAT, 2.5), 456)
    assert await clients[1].receive_bytes(timeout=5) == pack(
        '!HHQd', tag_id, TYPE.FLOAT, 456, 2.5)