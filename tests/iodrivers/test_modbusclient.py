"""Modbus client tests."""
import asyncio
from struct import pack
import pytest
import pytest_asyncio
from pymscada.iodrivers.modbus_client import ModbusClient
import pymscada.protocol_constants as pc
from tests.test_bus_client import watch
from tests.test_bus_server import bus_server, client_tags, connect


@pytest_asyncio.fixture
async def modbus_client(bus_server):
    clients = []

    async def start(tags, reads=[], writes=[]):
        rtu = {'name': 'RTU', 'ip': '127.0.0.1', 'port': 502, 'rate': 1.0,
               'reads': reads, 'writes': writes}
        client = ModbusClient(bus_port=bus_server, rtus=[rtu], tags=tags)
        clients.append(client)
        await client.busclient.start()
        return client.connections[0]

    yield start
    for client in clients:
        await client.busclient.shutdown()


@pytest.mark.asyncio
async def test_client_tags_map_addresses_and_sizes(modbus_client):
    connector = await modbus_client({
        'client_int16': {'type': 'int16', 'read': 'RTU:1:4x:1'},
        'client_int32': {'type': 'int32', 'read': 'RTU:1:4x:3'},
        'client_float32': {
            'type': 'float32',
            'write': 'RTU:1:4x:7'
        },
        'client_bool': {'type': 'bool', 'read': 'RTU:1:4x:9.2'},
    })
    tags = connector.tags
    # Tag addresses map to byte offsets, register sizes and read map entries.
    assert tags.reads['client_int16'].byte == 0
    assert tags.reads['client_int32'].size == 2
    assert tags.writes['client_float32'].byte == 12
    assert tags.writes['client_float32'].size == 2
    assert tags.read_map['RTU:1:4x:3'] == ['client_int32']
    assert tags.read_map['RTU:1:4x:4'] == ['client_int32']


@pytest.mark.asyncio
async def test_client_update_read_tags_from_table(modbus_client, connect):
    tags = {
        'client_int16_value': {
            'type': 'int16',
            'read': 'RTU:1:4x:1'
        },
        'client_bool_value': {
            'type': 'bool',
            'read': 'RTU:1:4x:2.3'
        },
        'client_float32_value': {
            'type': 'float32',
            'read': 'RTU:1:4x:3'
        },
    }
    connector = await modbus_client(
        tags, reads=[{'unit': 1, 'file': '4x', 'start': 1, 'end': 4}])
    bus = await connect()
    ids = {name: await watch(bus, name.encode()) for name in tags}
    float_packed = pack('>f', 3.25)
    data = {
        'RTU:1:4x': bytearray(
            pack('>h', -42) + pack('>H', 1 << 3)
            + float_packed[2:4] + float_packed[0:2]
        )
    }
    connector.data = data
    time_us = 123456
    connector.update_tag_value('RTU:1:4x', 'client_int16_value', time_us)
    connector.update_tag_value('RTU:1:4x', 'client_bool_value', time_us)
    connector.update_tag_value('RTU:1:4x', 'client_float32_value', time_us)
    reads = connector.tags.reads
    # Table bytes decode into the read tag values.
    assert reads['client_int16_value'].tag.value == -42
    assert reads['client_bool_value'].tag.value == 1
    assert reads['client_float32_value'].tag.value == 3.25
    received = [await bus.read_full() for _ in ids]
    # Decoded values reach the bus server with the read timestamp.
    assert sorted(received) == sorted(
        (pc.COMMAND.SET, ids[name], time_us, read.tag.packed_value)
        for name, read in reads.items())


@pytest.mark.asyncio
async def test_client_write_tag_updates_table(modbus_client, connect):
    tags = {
        'client_int16_write': {
            'type': 'int16',
            'write': 'RTU:1:4x:1'
        },
        'client_float32_write': {
            'type': 'float32',
            'write': 'RTU:1:4x:3'
        },
        'client_bool_write': {
            'type': 'bool',
            'write': 'RTU:1:4x:5.2'
        },
    }
    connector = await modbus_client(
        tags, writes=[{'unit': 1, 'file': '4x', 'start': 1, 'end': 5}])
    queue = asyncio.Queue()
    for write in connector.tags.writes.values():
        write.tag.add_callback(queue.put_nowait)
    bus = await connect()
    values = {
        b'client_int16_write': pack('!Bq', pc.TYPE.INT, -42),
        b'client_float32_write': pack('!Bd', pc.TYPE.FLOAT, 3.25),
        b'client_bool_write': pack('!Bq', pc.TYPE.INT, 1),
    }
    for name, value in values.items():
        bus.write(pc.COMMAND.SET, await bus.get_id(name), value)
    for _ in values:
        await asyncio.wait_for(queue.get(), 1.0)
    data = connector.data['RTU:1:4x']
    # Values set on the bus are encoded into the write table.
    assert data[0:2] == pack('>h', -42)
    assert data[4:8] == pack('>f', 3.25)[2:4] + pack('>f', 3.25)[0:2]
    assert data[8:10] == pack('>H', 1 << 2)
