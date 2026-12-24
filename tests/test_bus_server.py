"""Test the bus server."""
import pytest
import pytest_asyncio
from time import process_time_ns
import asyncio
import json
import subprocess
import sys
import gc
import weakref
from struct import pack, unpack, unpack_from
import coverage
from pymscada.protocol_constants import COMMAND, TYPE, MAX_LEN
from pymscada.tag import Tag
from pymscada.bus_client import BusClient
from tests.test_bus_server_fixture import Bus, decode


class FullBus(Bus):
    """Raw connection with message time and split messages."""

    async def read_full(self, timeout=5):
        """Receive one complete message."""
        data = b''
        async with asyncio.timeout(timeout):
            while True:
                head = await self.reader.readexactly(14)
                _, command, tag_id, size, time_us = unpack('!BBHHQ', head)
                data += await self.reader.readexactly(size)
                if size < MAX_LEN:
                    return command, tag_id, time_us, data

    async def get(self, name):
        """Return the server ID, time and value of a tag."""
        tag_id = await self.get_id(name)
        self.write(COMMAND.GET, tag_id, b'')
        _, _, time_us, value = await self.read_full()
        return tag_id, time_us, value


async def assert_server(bus, *tags):
    """Check the server holds each client tag's ID, time and value."""
    for tag in tags:
        assert await bus.get(tag.name.encode()) == (
            tag.id, tag.time_us, tag.packed_value)


async def assert_no_push(writer, reader, name):
    """Check an applied SET sent nothing to the reader."""
    await writer.get(name)
    reader.write(COMMAND.ID, 0, name)
    assert (await reader.read_full())[0] == COMMAND.ID


@pytest.fixture(autouse=True)
def client_tags():
    """Give each test an empty client tag registry."""
    cache = Tag.get_all_tags()
    saved = dict(cache)
    cache.clear()
    yield
    cache.clear()
    cache.update(saved)


@pytest.fixture
def bus_server():
    """Run a live server on an unused port."""
    args = [sys.executable, 'tests/bus_server_fixture.py', '0']
    if coverage.Coverage.current():
        args.append('--coverage')
    with subprocess.Popen(args, stdout=subprocess.PIPE) as proc:
        yield int(proc.stdout.readline())
        proc.terminate()


@pytest_asyncio.fixture
async def connect(bus_server):
    """Open raw protocol connections to the server."""
    writers = []

    async def open_bus():
        """Return a new connection."""
        reader, writer = await asyncio.open_connection('127.0.0.1',
                                                       bus_server)
        writers.append(writer)
        return FullBus(reader, writer)

    yield open_bus
    for writer in writers:
        writer.close()
        await writer.wait_closed()


@pytest_asyncio.fixture
async def bus_echo(bus_server, connect):
    """Run an echo client, yield a function to send it requests."""
    with subprocess.Popen([sys.executable, 'tests/bus_echo.py',
                           str(bus_server)]) as proc:
        try:
            bus = await connect()
            tag_id = await bus.get_id(b'__bus_echo__')
            bus.write(COMMAND.SUB, tag_id, b'')
            value = b''
            while not value:
                value = (await bus.read_full())[3]
            assert decode(value) == {'ready': True}

            async def request(data):
                """Send an RTA and wait until it is done."""
                rta = bytes([TYPE.JSON]) + json.dumps(data).encode()
                bus.write(COMMAND.RTA, tag_id, rta)
                assert decode((await bus.read_full())[3]) == {'done': data}

            yield request
        finally:
            proc.terminate()


@pytest.mark.asyncio
async def test_tag_id(connect):
    """A tag name has one ID and other names have other IDs."""
    first = await connect()
    second = await connect()
    tag_id = await first.get_id(b'tag_0')
    assert await second.get_id(b'tag_0') == tag_id
    assert await second.get_id(b'tag_1') != tag_id


@pytest.mark.asyncio
async def test_tag_subscription(connect):
    """SUB delivers each SET once until UNSUB."""
    writer = await connect()
    reader = await connect()
    tag_id = await writer.get_id(b'tag_0')
    for _ in range(2):
        reader.write(COMMAND.SUB, tag_id, b'')
        assert await reader.read_full() == (COMMAND.SET, tag_id, 0, b'')
    writer.write(COMMAND.SET, tag_id, b'new', 1000)
    assert await reader.read_full() == (COMMAND.SET, tag_id, 1000, b'new')
    await assert_no_push(writer, reader, b'tag_0')
    reader.write(COMMAND.UNSUB, tag_id, b'')
    await reader.get_id(b'tag_0')
    writer.write(COMMAND.SET, tag_id, b'newer', 2000)
    await assert_no_push(writer, reader, b'tag_0')


async def set_max_len(bus):
    """SET a value of exactly MAX_LEN bytes, return the tag ID and value."""
    tag_id = await bus.get_id(b'max_len')
    data = b'x' * MAX_LEN
    bus.write(COMMAND.SET, tag_id, data)
    bus.write(COMMAND.SET, tag_id, b'')
    return tag_id, data


@pytest.mark.asyncio
async def test_max_len_get(connect):
    """GET returns a value of exactly MAX_LEN bytes."""
    bus = await connect()
    tag_id, data = await set_max_len(bus)
    bus.write(COMMAND.GET, tag_id, b'')
    assert (await bus.read_full())[3] == data


@pytest.mark.asyncio
async def test_max_len_next_set(connect):
    """A SET after a MAX_LEN value has no earlier data."""
    bus = await connect()
    tag_id, _ = await set_max_len(bus)
    bus.write(COMMAND.SET, tag_id, b'new')
    bus.write(COMMAND.GET, tag_id, b'')
    assert (await bus.read_full())[3] == b'new'


PROTOCOL_TESTS = [
    {'desc': 'create a new bus tag with ID request',
     'send': (COMMAND.ID, 170, 18_446_744_073_709_551_615, b't_0'),
     'recv': [(COMMAND.ERR, 170, 18_446_744_073_709_551_615,
               b"ID b't_0' undefined"),
              (COMMAND.ID, 'ID', 0, b't_0')]},
    {'desc': 'SET the value of an existing tag',
     'send': (COMMAND.SET, 'ID', 6_744_073_709_551_615, b'VAL'),
     'recv': [None]},
    {'desc': 'GET the value just SET',
     'send': (COMMAND.GET, 'ID', 0, b''),
     'recv': [(COMMAND.SET, 'ID', 6_744_073_709_551_615, b'VAL')]},
    {'desc': 'SUB to the created tag',
     'send': (COMMAND.SUB, 'ID', 0, b''),
     'recv': [(COMMAND.SET, 'ID', 6_744_073_709_551_615, b'VAL')]},
    {'desc': 'SET the subscribed tag',
     'send': (COMMAND.SET, 'ID', 615, b'New value'),
     'recv': [None]},  # SUB does not return as this is sending bus
    {'desc': 'GET the value SET while subscribed',
     'send': (COMMAND.GET, 'ID', 0, b''),
     'recv': [(COMMAND.SET, 'ID', 615, b'New value')]},
    {'desc': 'LIST bus tags',
     'send': (COMMAND.LIST, 0, 0, b'^t_0'),
     'recv': [(COMMAND.LIST, 0, 0, b't_0')]},
]


@pytest.mark.asyncio
async def test_protocol_message(bus_server):
    """Connect to the server and test the protocol."""
    t_id = None
    data = b''
    reader, writer = await asyncio.open_connection('127.0.0.1', bus_server)
    for test in PROTOCOL_TESTS:
        s_cmd, s_tag_id, s_time_us, s_value = test['send']
        if s_tag_id == 'ID':
            s_tag_id = t_id
        size = len(s_value)
        msg = pack(f'!BBHHQ{size}s', 1, s_cmd, s_tag_id, size, s_time_us,
                   s_value)
        writer.write(msg)
        for reply in test['recv']:
            # Accumulate responses, can be zero or more
            try:
                async with asyncio.timeout(0.1):
                    data += await reader.read(1000)
            except TimeoutError:
                pass
            # confirm there no data when no reply is wanted
            if reply is None:
                if data == b'':
                    assert True
                    continue
                assert False, test['desc']
            # A reply is wanted and not received
            elif reply is not None and data == b'':
                assert False, test['desc']
            r_cmd, r_tag_id, r_time_us, r_value = reply
            _v, cmd, tag_id, size, time_us = unpack_from(
                '!BBHHQ', data, offset=0)
            data = data[14:]
            if cmd == COMMAND.ID:
                t_id = tag_id
            if r_tag_id == 'ID':
                r_tag_id = t_id
            value = unpack_from(f'!{size}s', data, offset=0)[0]
            data = data[size:]
            assert r_cmd == cmd, test['desc']
            assert r_tag_id == tag_id, test['desc']
            assert r_time_us == time_us, test['desc']
            assert r_value == value, test['desc']
    writer.close()
    await writer.wait_closed()


"""
Group all responses from the bus through a queue as every message should be
expected and in a pre-determined sequence. Each test has its own server and
client tags, so does not depend on the test order.
"""


@pytest.mark.asyncio
async def test_client_init(bus_server, bus_echo, connect):
    """Check a busclient cleans up on deletion."""
    queue = asyncio.Queue()
    await bus_echo({'set': ['myinit', 'str', 'init']})
    # standard bus client tag setup
    mytag = Tag('myinit', str)
    # callback to see when the tag updates
    mytag.add_callback(queue.put_nowait)  # earliest sign mytag has a value
    # create the client, that's all that's needed.
    client = BusClient(port=bus_server)
    await client.start()
    # make sure the busclient cleans up afterwards
    weakref.finalize(client, queue.put_nowait, 'finalized')
    # we should see the tag value arrive without any effort at all.
    assert mytag == await asyncio.wait_for(queue.get(), 5)
    # it should have the value set by the echo client
    assert mytag.value == 'init'
    await assert_server(await connect(), mytag)
    # now clean up, shutdown to clean up the varying connections
    # then delete the client and then do a manual gc.collect.
    await client.shutdown()  # normally necessary and sufficient
    del client
    gc.collect()  # required for the finalizer to be called
    # ... and we should see client tidied up.
    assert await asyncio.wait_for(queue.get(), 5) == 'finalized'
    # For all that, normally, one client should be open for the life of the
    # program.
    # Remove the tag from callback otherwise other clients will notice.
    mytag.del_callback(queue.put_nowait)


@pytest.mark.asyncio
async def test_client_speed(capsys, bus_server, bus_echo, connect):
    """Test for round-trip speed of small packets."""
    queue = asyncio.Queue()
    TEST_COUNT = 1000  # shorter troublesome in windows
    await bus_echo({'map': ['pipeout', 'pipein', 'int']})
    client = BusClient(port=bus_server, module='test_client_speed')
    await client.start()
    tagpi = Tag('pipein', int)
    tagpo = Tag('pipeout', int)
    tagpi.add_callback(queue.put_nowait)
    await asyncio.sleep(0.1)
    assert tagpi.id is not None, 'Bus should have assigned ID'
    assert tagpo.id is not None, 'Bus should have assigned ID'
    assert tagpi.id != tagpo.id, 'Bus tags should have different IDs'
    t0 = process_time_ns()
    for test_value in range(TEST_COUNT):
        tagpo.value = test_value
        response = await asyncio.wait_for(queue.get(), 5)
        assert test_value == response.value
    t1 = process_time_ns()
    await assert_server(await connect(), tagpi, tagpo)
    await client.shutdown()
    ms_per_cycle = (t1 - t0) / 1000000 / TEST_COUNT
    with capsys.disabled():
        print(f'\n{TEST_COUNT} writes, round trip {ms_per_cycle}ms/write')
    assert ms_per_cycle < 10  # less than 10ms per count
    tagpi.del_callback(queue.put_nowait)


@pytest.mark.asyncio
async def test_client_big(capsys, bus_server, bus_echo, connect):
    """Test a message that needs multiple packets."""
    queue = asyncio.Queue()
    TEST_LENGTH = 100000  # 1MB is 0s, 10MB is 0.2s, 100MB is 22s
    await bus_echo({'map': ['spipeout', 'spipein', 'str']})
    tagspi = Tag('spipein', str)
    tagspo = Tag('spipeout', str)
    tagspi.add_callback(queue.put_nowait)
    client = BusClient(port=bus_server, module='test_client_big')
    await client.start()
    value = '0123456789' * TEST_LENGTH
    t0 = process_time_ns()
    tagspo.value = value
    response = await asyncio.wait_for(queue.get(), 5)
    assert value == response.value
    t1 = process_time_ns()
    await assert_server(await connect(), tagspi, tagspo)
    await client.shutdown()
    ns_per_byte = (t1 - t0) / 10 / TEST_LENGTH
    with capsys.disabled():
        print(f'\n{10 * TEST_LENGTH} write, time {ns_per_byte}ms/byte')
    assert len(response.value) == 10 * TEST_LENGTH
    tagspi.del_callback(queue.put_nowait)


@pytest.mark.asyncio
async def test_client_echo(capsys, bus_server, bus_echo, connect):
    """Test echo from a separate process."""
    queue = asyncio.Queue()
    await bus_echo({'map': ['one', 'two', 'str']})
    await bus_echo({'map': ['three', 'four', 'int']})
    bus = await connect()
    client = BusClient(port=bus_server, module='test_client_echo')
    await client.start()
    tag_send_str = Tag('one', str)
    tag_send_int = Tag('three', int)
    tag_recv_str = Tag('two', str)
    tag_recv_int = Tag('four', int)
    tag_recv_int.add_callback(queue.put_nowait)
    for i in range(100):
        tag_send_str.value = f'count {i}'
        tag_send_int.value = i
        ready = await asyncio.wait_for(queue.get(), 5)
        assert ready.value == i
        assert tag_recv_str.value == tag_send_str.value
        assert tag_recv_int.value == tag_send_int.value
        await assert_server(bus, tag_send_str, tag_send_int,
                            tag_recv_str, tag_recv_int)
    await client.shutdown()
    tag_recv_int.del_callback(queue.put_nowait)


@pytest.mark.asyncio
async def test_client_rta(bus_server, bus_echo, connect):
    """Test request to author (RTA) with __bus_echo__."""
    queue = asyncio.Queue()
    client = BusClient(port=bus_server, module='test_client_rta')
    await client.start()
    be = Tag('__bus_echo__', dict)
    be.add_callback(queue.put_nowait)
    r = await asyncio.wait_for(queue.get(), 5)
    assert r.value == {'ready': True}
    bus = await connect()
    for i in range(10):
        client.rta(be.name, {'ping': i})
        r = await asyncio.wait_for(queue.get(), 5)
        assert r.value == {'pong': i}
        await assert_server(bus, be)
    await client.shutdown()
