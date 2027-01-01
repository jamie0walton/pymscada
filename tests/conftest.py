"""'Real' bus as a fixture for module functional tests."""
import asyncio
import coverage
import json
import pytest
import pytest_asyncio
import socket
import subprocess
import sys
from struct import pack, unpack
from pymscada.bus_client import BusClient
from pymscada.bus_client_tag import TagTyped
from pymscada.protocol_constants import COMMAND, TYPE, MAX_LEN


def decode_json(value):
    """Unpack a JSON tag value."""
    assert value[0] == TYPE.JSON, value
    return json.loads(value[1:])


class Bus:
    """Raw protocol connection to the server process."""

    def __init__(self, reader, writer):
        """Wrap an open stream."""
        self.reader = reader
        self.writer = writer

    def write(self, command, tag_id, data, time_us=0):
        """Send one message."""
        self.writer.write(pack(f'!BBHHQ{len(data)}s', 1, command, tag_id,
                               len(data), time_us, data))

    async def read(self):
        """Receive one message."""
        async with asyncio.timeout(1000):
            head = await self.reader.readexactly(14)
            _, command, tag_id, size, _ = unpack('!BBHHQ', head)
            return command, tag_id, await self.reader.readexactly(size)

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

    async def get_id(self, name):
        """Return the bus ID for a tag name."""
        self.write(COMMAND.ID, 0, name)
        while True:
            command, tag_id, _ = await self.read()
            if command == COMMAND.ID:
                return tag_id

    async def get(self, name):
        """Return the server ID, time and value of a tag."""
        tag_id = await self.get_id(name)
        self.write(COMMAND.GET, tag_id, b'')
        _, _, time_us, value = await self.read_full()
        return tag_id, time_us, value

    async def expects(self, tag_id, response):
        _command, read_id, value = await self.read()
        if type(response) == dict:
            value = decode_json(value)
        if tag_id != read_id:
            return False

        def match(a, b):
            for k, v in a.items():
                if k not in b:
                    return False
                if type(v) == dict:
                    res = match(a[k], v)
                    if not res:
                        return False
                if a[k] != v:
                    return False
            return True

        return match(response, value)


@pytest.fixture(autouse=True)
def clear_client_tags():
    """Give every test an empty client tag registry."""
    TagTyped._clear_for_pytest()
    yield


@pytest.fixture
def free_port():
    """Return an unused local port."""
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.fixture
def bus_server():
    """Run a live server on an unused port."""
    args = [sys.executable, 'tests/fake_bus_server.py', '0']
    if coverage.Coverage.current():
        args.append('--coverage')
    with subprocess.Popen(args, stdout=subprocess.PIPE) as proc:
        yield int(proc.stdout.readline())  # type: ignore
        proc.terminate()


@pytest_asyncio.fixture
async def bus_client_present(bus_server):
    """For tests that only require BusClient is present."""
    bus = BusClient(port=bus_server)
    await bus.start()
    yield bus_server
    await bus.shutdown()


@pytest_asyncio.fixture
async def connect(bus_server):
    """Creates connections to bus."""
    writers = []

    async def open_bus():
        """Return a new connection and bus port."""
        reader, writer = await asyncio.open_connection('127.0.0.1', bus_server)
        writers.append(writer)
        return Bus(reader, writer)

    yield open_bus
    for writer in writers:
        writer.close()
        await writer.wait_closed()


@pytest_asyncio.fixture
async def bus_echo(bus_server, connect):
    """Run an echo client, yield a function to send it requests."""
    with subprocess.Popen([sys.executable, 'tests/fake_bus_echo.py',
                           str(bus_server)]) as proc:
        try:
            bus = await connect()
            tag_id = await bus.get_id(b'__bus_echo__')
            bus.write(COMMAND.SUB, tag_id, b'')
            value = b''
            while not value:
                value = (await bus.read_full())[3]
            assert decode_json(value) == {'ready': True}

            async def request(data):
                """Send an RTA and wait until it is done."""
                rta = bytes([TYPE.JSON]) + json.dumps(data).encode()
                bus.write(COMMAND.RTA, tag_id, rta)
                assert decode_json((await bus.read_full())[3]) == {
                    'done': data}

            yield request
        finally:
            proc.terminate()
