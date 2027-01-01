"""Prove the bus test fixture works"""
import json
import pytest
from pymscada.bus_client import BusClient
from pymscada.bus_client_tag import TagInt
from pymscada.protocol_constants import COMMAND, TYPE


def decode_json(value):
    """Unpack a JSON tag value."""
    assert value[0] == TYPE.JSON, value
    return json.loads(value[1:])


@pytest.mark.asyncio
async def test_connect(connect):
    """For testing COMMAND.SET is fed back through __pytest__."""
    bus_client = await connect()
    bus_id = await bus_client.get_id(b'__pytest__')
    bus_client.write(COMMAND.SUB, bus_id, b'')
    assert await bus_client.expects(bus_id, {'state': 'started'})
    # test bus server is ready, test with a tag
    tag_id = await bus_client.get_id(b'a_tag')
    bus_client.write(COMMAND.SET, tag_id, b'xy', 123)
    assert await bus_client.expects(bus_id, {'a_tag': {
        'id': tag_id, 'value': list(b'xy')}})


@pytest.mark.asyncio
async def test_bus_client_missing():
    """A tag cannot be created without a BusClient."""
    try:
        int_tag = TagInt('int_tag')
        pytest.fail('no busclient, tag should fail')
    except SystemExit:
        assert True


@pytest.mark.asyncio
async def test_bus_client_present(bus_client_present):
    """A tag can be created with a BusClient."""
    int_tag = TagInt('int_tag')


@pytest.mark.asyncio
async def test_bus_echo(bus_echo, connect):
    """A write to out_tag is echoed back on in_tag."""
    # the echo client copies out_tag to in_tag
    await bus_echo({'map': ['out_tag', 'in_tag', 'dict']})
    bus_client = await connect()
    out_id = await bus_client.get_id(b'out_tag')
    in_id = await bus_client.get_id(b'in_tag')
    bus_client.write(COMMAND.SUB, in_id, b'')
    # subscribing returns the current value, not yet set
    assert await bus_client.read() == (COMMAND.SET, in_id, b'')
    # out_tag -> bus -> bus_echo -> bus -> in_tag
    data = bytes([TYPE.JSON]) + json.dumps({'data': 123}).encode()
    bus_client.write(COMMAND.SET, out_id, data)
    assert await bus_client.expects(in_id, {'data': 123})


@pytest.mark.asyncio
async def test_bus_echo_rta(bus_echo, connect):
    """An RTA to rta_tag is answered on rta_tag."""
    await bus_echo({'rta': 'rta_tag'})
    bus_client = await connect()
    tag_id = await bus_client.get_id(b'rta_tag')
    bus_client.write(COMMAND.SUB, tag_id, b'')
    assert decode_json((await bus_client.read())[2]) == {}
    request = {'__rta_id__': 123, 'action': 'GET'}
    data = bytes([TYPE.JSON]) + json.dumps(request).encode()
    bus_client.write(COMMAND.RTA, tag_id, data)
    assert await bus_client.expects(
        tag_id, {'__rta_id__': 123, 'data': request})
