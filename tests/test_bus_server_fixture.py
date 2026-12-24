"""Test the test bus server."""
import asyncio
import json
import subprocess
import sys
from struct import pack, unpack
import pytest
import pytest_asyncio
from pymscada.protocol_constants import COMMAND, TYPE


@pytest.fixture
def port():
    """Run the server in its own process."""
    with subprocess.Popen([sys.executable, 'tests/bus_server_fixture.py', '0'],
                          stdout=subprocess.PIPE) as proc:
        yield int(proc.stdout.readline())  # type: ignore
        proc.terminate()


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
        async with asyncio.timeout(1):
            head = await self.reader.readexactly(14)
            _, command, tag_id, size, _ = unpack('!BBHHQ', head)
            return command, tag_id, await self.reader.readexactly(size)

    async def get_id(self, name):
        """Return the bus ID for a tag name."""
        self.write(COMMAND.ID, 0, name)
        while True:
            command, tag_id, _ = await self.read()
            if command == COMMAND.ID:
                return tag_id


@pytest_asyncio.fixture
async def bus(port):
    """Connection to the server process."""
    connection = Bus(*await asyncio.open_connection('127.0.0.1', port))
    yield connection
    connection.writer.close()
    await connection.writer.wait_closed()


def decode(value):
    """Unpack a JSON tag value."""
    assert value[0] == TYPE.JSON, value
    return json.loads(value[1:])


@pytest.mark.asyncio
async def test_feedback(bus):
    """A SET is fed back to __pytest__ subscribers as a dict."""
    bus_id = await bus.get_id(b'__pytest__')
    tag_id = await bus.get_id(b'a')
    bus.write(COMMAND.SUB, bus_id, b'')
    assert decode((await bus.read())[2]) == {}
    bus.write(COMMAND.SET, tag_id, b'xy', 123)
    assert decode((await bus.read())[2]) == {
        'a': {'id': tag_id, 'time': 123, 'value': [120, 121]}}


@pytest.mark.asyncio
async def test_pytest_value_is_dict_after_log(bus):
    """A client LOG message leaves __pytest__ as a dict."""
    bus_id = await bus.get_id(b'__pytest__')
    bus.write(COMMAND.LOG, 0, b'connected')
    bus.write(COMMAND.GET, bus_id, b'')
    assert decode((await bus.read())[2]) == {}


@pytest.mark.asyncio
async def test_empty_set(bus):
    """A SET with no payload does not stop the connection."""
    tag_id = await bus.get_id(b'a')
    bus.write(COMMAND.SET, tag_id, b'')
    bus.write(COMMAND.GET, tag_id, b'')
    assert (await bus.read())[1] == tag_id
