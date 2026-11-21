"""Network-free Modbus server tests."""
from struct import pack, unpack_from

import pytest

from pymscada.bus_client import BusClient
from pymscada.bus_client_tag import TagTyped
from pymscada.iodrivers.modbus_server import (
    ModbusServer,
    ModbusServerConnection,
    Tags,
)


BUS_ID = 999


@pytest.fixture
def busclient():
    client = BusClient(ip=None, port=None, module='test_modbusserver')
    yield client
    TagTyped.del_bus_callback()


def test_server_tables_and_tag_addresses(busclient):
    server = ModbusServer(
        bus_ip=None,
        rtus=[{
            'name': 'RTU',
            'ip': '127.0.0.1',
            'port': 1502,
            'data': [{'unit': 1, 'file': '4x', 'start': 1, 'end': 100}],
        }],
        tags={
            'server_int16': {'type': 'int16', 'data': 'RTU:1:4x:1'},
            'server_int32': {'type': 'int32', 'data': 'RTU:1:4x:3'},
            'server_float32': {
                'type': 'float32',
                'data': 'RTU:1:4x:7'
            },
            'server_bool': {'type': 'bool', 'data': 'RTU:1:4x:9.2'},
        })

    assert len(server.data['RTU:1:4x']) == 200
    assert server.tags.maps['server_int16'].byte == 0
    assert server.tags.maps['server_int32'].size == 2
    assert server.tags.maps['server_float32'].byte == 12
    assert server.tags.read_map['RTU:1:4x:3'] == ['server_int32']
    assert server.tags.read_map['RTU:1:4x:4'] == ['server_int32']
    assert server.tags.maps['server_int16'].tag.value == 0


def test_server_init_values_written_to_table(busclient):
    server = ModbusServer(
        bus_ip=None,
        rtus=[{
            'name': 'RTU',
            'ip': '127.0.0.1',
            'port': 1502,
            'data': [{'unit': 1, 'file': '4x', 'start': 1, 'end': 10}],
        }],
        tags={
            'server_init_int': {
                'type': 'int16',
                'data': 'RTU:1:4x:1',
                'init': 25,
            },
            'server_init_none': {
                'type': 'int16',
                'data': 'RTU:1:4x:2',
            },
        })

    assert unpack_from('>h', server.data['RTU:1:4x'], 0)[0] == 25
    assert server.tags.maps['server_init_int'].tag.value == 25
    assert server.tags.maps['server_init_none'].tag.value == 0


def test_server_fc3_read_response(busclient):
    tags = Tags({}, {})
    connection = ModbusServerConnection(
        'RTU', '127.0.0.1', 1502,
        [{'unit': 1, 'file': '4x', 'start': 1, 'end': 4}],
        tags, {'RTU:1:4x': bytearray(8)})
    connection.data['RTU:1:4x'][0:8] = pack('>4h', -42, 7, 123, -1)

    response = connection.process(
        17, 0, 1, 3, pack('>2H', 0, 4), b'')

    mbap_tr, mbap_pr, mbap_len, unit = unpack_from('>3H1B', response)
    assert mbap_tr == 17
    assert mbap_pr == 0
    assert mbap_len == 11
    assert unit == 1
    assert response[7] == 3
    assert response[8] == 8
    assert response[9:] == pack('>4h', -42, 7, 123, -1)


def test_server_fc16_write_updates_table_and_tag(busclient):
    server = ModbusServer(
        bus_ip=None,
        rtus=[{
            'name': 'RTU',
            'ip': '127.0.0.1',
            'port': 1502,
            'data': [{'unit': 1, 'file': '4x', 'start': 1, 'end': 10}],
        }],
        tags={'server_int16': {
            'type': 'int16',
            'data': 'RTU:1:4x:1'
        }})
    connection = server.connections[0]

    response = connection.process(
        23, 0, 1, 16,
        pack('>2HB', 0, 1, 2) + pack('>h', -42), b'')

    assert unpack_from('>h', connection.data['RTU:1:4x'], 0)[0] == -42
    assert server.tags.maps['server_int16'].tag.value == -42
    assert response[7] == 16
    assert unpack_from('>2H', response, 8) == (0, 1)


def test_server_tag_callback_updates_table_for_all_packed_types(busclient):
    server = ModbusServer(
        bus_ip=None,
        rtus=[{
            'name': 'RTU',
            'ip': '127.0.0.1',
            'port': 1502,
            'data': [{'unit': 1, 'file': '4x', 'start': 1, 'end': 20}],
        }],
        tags={
            'server_int16': {'type': 'int16', 'data': 'RTU:1:4x:1'},
            'server_uint32': {'type': 'uint32', 'data': 'RTU:1:4x:3'},
            'server_int64': {'type': 'int64', 'data': 'RTU:1:4x:5'},
            'server_float32': {
                'type': 'float32',
                'data': 'RTU:1:4x:9'
            },
            'server_bool': {'type': 'bool', 'data': 'RTU:1:4x:11.2'},
        })

    maps = server.tags.maps
    time_us = 123456
    maps['server_int16'].tag.set_value(-42, time_us, BUS_ID)
    maps['server_uint32'].tag.set_value(123456, time_us, BUS_ID)
    maps['server_int64'].tag.set_value(-123456789, time_us, BUS_ID)
    maps['server_float32'].tag.set_value(3.25, time_us, BUS_ID)
    maps['server_bool'].tag.set_value(1, time_us, BUS_ID)

    data = server.data['RTU:1:4x']
    assert unpack_from('>h', data, 0)[0] == -42
    assert unpack_from('>I', data, 4)[0] != 123456
    assert unpack_from('>q', data, 8)[0] == -123456789
    assert unpack_from('>H', data, 20)[0] == 1 << 2
