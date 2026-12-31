"""
Check the bus client.

Note, having a BusClient in another test that has not been properly closed
will cause these tests to fail.
"""
import pytest
import asyncio
import json
from pymscada.bus_client import BusClient
from pymscada.bus_client_tag import TagInt, TagDict
import pymscada.protocol_constants as pc


async def watch(bus, name):
    """Subscribe a raw connection to a tag, return the tag ID."""
    tag_id = await bus.get_id(name)
    bus.write(pc.COMMAND.SUB, tag_id, b'')
    await bus.read_full()
    return tag_id


@pytest.mark.asyncio
async def test_write_int(connect, bus_server):
    """Test write() method with data=None."""
    bus = await connect()
    tag_id = await watch(bus, b'test_int')
    # setup the test client
    client = BusClient(port=bus_server)
    await client.start()
    client_tag = TagInt('test_int')
    for i in range(5):
        # write with BusClient
        client_tag.value = i
        # check the subscribed reader
        sub = await bus.read_full()
        assert sub == (pc.COMMAND.SET, tag_id, client_tag.time_us,
                    client_tag.packed_value)
    await client.shutdown()


@pytest.mark.asyncio
async def test_bus_client_rta(connect, bus_server):
    """test RTA messaging."""
    bus = await connect()
    tag_id = await watch(bus, b'rta_test')
    # setup the test client
    rta_queue = asyncio.Queue()
    client = BusClient(port=bus_server)
    await client.start()
    author_tag = TagDict('rta_test')
    author_tag.value = {'test': 'data'}
    # check the subscribed reader
    assert (await bus.read_full())[3] == author_tag.packed_value
    client.add_callback_rta('rta_test', rta_queue.put_nowait)
    request = {'action': 'test', 'value': 42}
    rta_data = bytes([pc.TYPE.JSON]) + json.dumps(request).encode()
    bus.write(pc.COMMAND.RTA, tag_id, rta_data)
    result = await asyncio.wait_for(rta_queue.get(), timeout=1.0)
    assert result == request
    await client.shutdown()


@pytest.mark.asyncio
async def test_receive_max_len(connect, bus_server):
    """BusClient receives a value of exactly MAX_LEN bytes."""
    bus = await connect()
    tag_id = await bus.get_id(b'max_len')
    # setup the test client
    queue = asyncio.Queue()
    value = {'v': 'x' * (pc.MAX_LEN - 10)}
    data = bytes([pc.TYPE.JSON]) + json.dumps(value).encode()
    assert len(data) == pc.MAX_LEN
    bus.write(pc.COMMAND.SET, tag_id, data)
    bus.write(pc.COMMAND.SET, tag_id, b'')
    client = BusClient(port=bus_server)
    await client.start()
    tag = TagDict('max_len')
    tag.add_callback(queue.put_nowait)
    assert (await asyncio.wait_for(queue.get(), 1.0)).value == value
    await client.shutdown()
