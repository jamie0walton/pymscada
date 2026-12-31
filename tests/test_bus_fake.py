"""Prove the bus test fixture works"""
import json
import pytest
from pymscada.protocol_constants import COMMAND, TYPE


def decode_json(value):
    """Unpack a JSON tag value."""
    assert value[0] == TYPE.JSON, value
    return json.loads(value[1:])


@pytest.mark.asyncio
async def test_feedback(bus_client):
    """A SET is fed back to __pytest__ subscribers as a dict."""
    bus_id = await bus_client.get_id(b'__pytest__')
    tag_id = await bus_client.get_id(b'a')
    # Tag should be empty
    bus_client.write(COMMAND.SUB, bus_id, b'')
    rd = await bus_client.read()
    assert decode_json(rd[2]) == {}
    # Tag should hold b'xy'
    bus_client.write(COMMAND.SET, tag_id, b'xy', 123)
    rd = await bus_client.read()
    assert decode_json(rd[2]) == {'a': {'id': tag_id, 'time': 123,
                                  'value': [120, 121]}}


@pytest.mark.asyncio
async def test_pytest_value_is_dict_after_log(bus_client):
    """A client LOG message leaves __pytest__ as a dict."""
    bus_id = await bus_client.get_id(b'__pytest__')
    bus_client.write(COMMAND.LOG, 0, b'connected')
    # Tag should be empty
    bus_client.write(COMMAND.GET, bus_id, b'')
    rd = await bus_client.read()
    assert decode_json(rd[2]) == {}


@pytest.mark.asyncio
async def test_empty_set(bus_client):
    """A SET with no payload does not stop the connection."""
    tag_id = await bus_client.get_id(b'a')
    bus_client.write(COMMAND.SET, tag_id, b'')
    bus_client.write(COMMAND.GET, tag_id, b'')
    rd = await bus_client.read()
    assert rd[1] == tag_id
