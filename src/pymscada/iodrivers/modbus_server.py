"""Modbus Server."""
import asyncio
import logging
from struct import pack, unpack, pack_into, unpack_from
from time import time
from pymscada.bus_client import BusClient
from pymscada.bus_client_tag import TagInt, TagFloat


DTYPES = {
    'int16': [int, -32768, 32767, 1],
    'int32': [int, -2147483648, 2147483647, 2],
    'int64': [int, -2**63, 2**63 - 1, 4],
    'uint16': [int, 0, 65535, 1],
    'uint32': [int, 0, 4294967295, 2],
    'uint64': [int, 0, 2**64 - 1, 4],
    'float32': [float, None, None, 2],
    'float64': [float, None, None, 4],
    'bool': [int, 0, 1, 1]
}


class Tags:
    """Map configured tags and register addresses."""

    def __init__(self, tags: dict, data: dict[str, bytearray]):
        self.maps = {}
        self.read_map = {}
        self.init = {}
        for tagname, config in tags.items():
            try:
                addr = config['data']
            except KeyError:
                addr = config['addr']
            src_type = config['type']
            self.maps[tagname] = Map(tagname, src_type, addr, data)
            if 'init' in config:
                self.init[tagname] = config['init']
        for tagname, map in self.maps.items():
            for i in range(map.size):
                addr = f'{map.rtu}:{map.unit}:{map.file}:{map.word + i}'
                if addr not in self.read_map:
                    self.read_map[addr] = []
                self.read_map[addr].append(tagname)

    def set_init(self, time_us: int):
        for tagname, value in self.init.items():
            self.maps[tagname].tag.set_value(value, time_us)


class Map:
    """Map a Modbus address to a Tag."""

    def __init__(self, tagname: str, src_type: str, addr: str,
                 data: dict[str, bytearray]):
        self.tagname = tagname
        self.src_type = src_type
        dtype, dmin, dmax, dsize = DTYPES[src_type]
        if dtype is int:
            self.tag = TagInt(tagname)
        elif dtype is float:
            self.tag = TagFloat(tagname)
        else:
            raise ValueError(f'unsupported Modbus tag type {src_type}')
        if dmin is not None:
            self.tag.value_min = dmin
        if dmax is not None:
            self.tag.value_max = dmax
        self.size = dsize
        rtu, unit, file, word = addr.split(':')
        bit_loc = word.find('.')
        if bit_loc == -1:
            self.bit = None
            self.word = int(word)
        else:
            self.bit = int(word[bit_loc + 1:])
            self.word = int(word[:bit_loc])
        self.rtu = rtu
        self.unit = int(unit)
        self.file = file
        self.byte = (self.word - 1) * 2
        self.data = data
        self.data_file = f'{rtu}:{unit}:{file}'
        self.map_bus = id(self)
        self.tag.add_callback(self.tag_value_changed, self.map_bus)

    def update_tag(self, time_us: int):
        if self.src_type == 'bool':
            word_value = unpack_from('>H', self.data[self.data_file],
                                     self.byte)[0]
            if self.bit is None:
                value = 1 if word_value != 0 else 0
            else:
                value = (word_value >> self.bit) & 1
        elif self.src_type == 'int16':
            value = unpack_from('>h', self.data[self.data_file],
                                self.byte)[0]
        elif self.src_type == 'uint16':
            value = unpack_from('>H', self.data[self.data_file],
                                self.byte)[0]
        elif self.src_type == 'int32':
            swap = bytearray(4)
            swap[0:2] = self.data[self.data_file][self.byte + 2:
                                                   self.byte + 4]
            swap[2:4] = self.data[self.data_file][self.byte:
                                                   self.byte + 2]
            value = unpack('>i', swap)[0]
        elif self.src_type == 'uint32':
            swap = bytearray(4)
            swap[0:2] = self.data[self.data_file][self.byte + 2:
                                                   self.byte + 4]
            swap[2:4] = self.data[self.data_file][self.byte:
                                                   self.byte + 2]
            value = unpack('>I', swap)[0]
        elif self.src_type == 'int64':
            value = unpack_from('>q', self.data[self.data_file],
                                self.byte)[0]
        elif self.src_type == 'uint64':
            value = unpack_from('>Q', self.data[self.data_file],
                                self.byte)[0]
        elif self.src_type == 'float32':
            swap = bytearray(4)
            swap[0:2] = self.data[self.data_file][self.byte + 2:
                                                   self.byte + 4]
            swap[2:4] = self.data[self.data_file][self.byte:
                                                   self.byte + 2]
            value = unpack('>f', swap)[0]
        elif self.src_type == 'float64':
            value = unpack_from('>d', self.data[self.data_file],
                                self.byte)[0]
        else:
            return
        if self.tag.is_none or value != self.tag.value:
            self.tag.set_value(value, time_us, self.map_bus)

    def tag_value_changed(self, tag: TagInt | TagFloat):
        data = self.data[self.data_file]
        if self.src_type == 'bool':
            word_value = unpack_from('>H', data, self.byte)[0]
            if self.bit is None:
                word_value = 1 if tag.value else 0
            elif tag.value:
                word_value |= 1 << self.bit
            else:
                word_value &= ~(1 << self.bit)
            data[self.byte:self.byte + 2] = pack('>H', word_value)
        elif self.src_type == 'int16':
            data[self.byte:self.byte + 2] = pack('>h', tag.value)
        elif self.src_type == 'uint16':
            data[self.byte:self.byte + 2] = pack('>H', tag.value)
        elif self.src_type == 'int32':
            packed = pack('>i', tag.value)
            data[self.byte:self.byte + 4] = packed[2:4] + packed[0:2]
        elif self.src_type == 'uint32':
            packed = pack('>I', tag.value)
            data[self.byte:self.byte + 4] = packed[2:4] + packed[0:2]
        elif self.src_type == 'int64':
            data[self.byte:self.byte + 8] = pack('>q', tag.value)
        elif self.src_type == 'uint64':
            data[self.byte:self.byte + 8] = pack('>Q', tag.value)
        elif self.src_type == 'float32':
            packed = pack('>f', tag.value)
            data[self.byte:self.byte + 4] = packed[2:4] + packed[0:2]
        elif self.src_type == 'float64':
            data[self.byte:self.byte + 8] = pack('>d', tag.value)


class ModbusServerProtocol(asyncio.Protocol):
    """Process Modbus TCP requests."""

    def __init__(self, connection):
        self.connection = connection
        self.buffer = b''
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def connection_lost(self, exc):
        pass

    def data_received(self, data):
        self.buffer += data
        while len(self.buffer) >= 6:
            mbap_tr, mbap_pr, mbap_len = unpack_from('>3H', self.buffer)
            packet_len = 6 + mbap_len
            if len(self.buffer) < packet_len:
                break
            packet = self.buffer[:packet_len]
            self.buffer = self.buffer[packet_len:] 
            mbap_unit = unpack_from('>B', packet, 6)[0]
            pdu_fc = unpack_from('>B', packet, 7)[0]
            response = self.connection.process(
                mbap_tr, mbap_pr, mbap_unit, pdu_fc, packet[8:], packet)
            if response is not None:
                self.transport.write(response)


class ModbusServerConnection:
    """Serve one configured RTU as Modbus TCP."""

    def __init__(self, name: str, ip: str, port: int, data: list,
                 tags: Tags, tables: dict[str, bytearray]):
        self.name = name
        self.ip = ip
        self.port = port
        self.tags = tags
        self.data = tables
        self.server = None
        self.table_ranges = data

    def zero_data(self):
        for table in self.table_ranges:
            end = table['end']
            self.set_data(table['unit'], table['file'], 0, end,
                          bytearray(2 * end))

    def set_data(self, unit: int, file: str, pdu_start: int,
                 pdu_count: int, data: bytearray):
        time_us = int(time() * 1e6)
        start = pdu_start * 2
        end = start + pdu_count * 2
        data_file = f'{self.name}:{unit}:{file}'
        self.data[data_file][start:end] = data
        maps = set()
        for word in range(pdu_start + 1, pdu_start + pdu_count + 1):
            addr = f'{data_file}:{word}'
            if addr in self.tags.read_map:
                for tagname in self.tags.read_map[addr]:
                    maps.add(self.tags.maps[tagname])
        for map in maps:
            map.update_tag(time_us)

    def find_file(self, unit: int, pdu_start: int, pdu_count: int):
        pdu_end = pdu_start + pdu_count - 1
        for table in self.table_ranges:
            if table['unit'] != unit:
                continue
            table_start = table['start'] - 1
            table_end = table['end'] - 1
            if table_start <= pdu_start and pdu_end <= table_end:
                return table['file']
        return None

    def exception_response(self, tr, pr, unit, fc, code):
        logging.warning('Error fc=%x tr=%s unit=%s code=%s',
                        fc, tr, unit, code)
        mbap_len = 3
        mbap = pack('>3H1B', tr, pr, mbap_len, unit)
        return mbap + pack('>BB', fc | 128, code)

    def process(self, tr, pr, unit, fc, pdu, packet):
        if fc == 3:
            if len(pdu) < 4:
                return self.exception_response(tr, pr, unit, fc, 3)
            start, count = unpack_from('>2H', pdu)
            if count == 0 or count > 125:
                return self.exception_response(tr, pr, unit, fc, 3)
            file = self.find_file(unit, start, count)
            if file is None:
                return self.exception_response(tr, pr, unit, fc, 2)
            data_file = f'{self.name}:{unit}:{file}'
            if data_file not in self.data:
                return self.exception_response(tr, pr, unit, fc, 2)
            byte_start = start * 2
            byte_end = byte_start + count * 2
            if byte_end > len(self.data[data_file]):
                return self.exception_response(tr, pr, unit, fc, 2)
            data = self.data[data_file][byte_start:byte_end]
            mbap_len = 3 + len(data)
            mbap = pack('>3H1B', tr, pr, mbap_len, unit)
            logging.info('fc=%x send tr=%s unit=%s file=%s start=%s count=%s',
                         fc, tr, unit, file, start, count)
            return mbap + pack('>BB', fc, len(data)) + data
        if fc == 16:
            if len(pdu) < 5:
                return self.exception_response(tr, pr, unit, fc, 3)
            start, count = unpack_from('>2H', pdu)
            if len(pdu) < 5 + count * 2:
                return self.exception_response(tr, pr, unit, fc, 3)
            byte_count = unpack_from('>B', pdu, 4)[0]
            if byte_count != count * 2 or len(pdu) != 5 + byte_count:
                return self.exception_response(tr, pr, unit, fc, 3)
            file = self.find_file(unit, start, count)
            if file is None:
                return self.exception_response(tr, pr, unit, fc, 2)
            data_file = f'{self.name}:{unit}:{file}'
            if data_file not in self.data:
                return self.exception_response(tr, pr, unit, fc, 2)
            byte_start = start * 2
            byte_end = byte_start + byte_count
            if byte_end > len(self.data[data_file]):
                return self.exception_response(tr, pr, unit, fc, 2)
            data = pdu[5:5 + byte_count]
            self.set_data(unit, file, start, count, data)
            mbap_len = 6
            mbap = pack('>3H1B', tr, pr, mbap_len, unit)
            logging.info('fc=%x send tr=%s unit=%s file=%s start=%s count=%s',
                         fc, tr, unit, file, start, count)
            return mbap + pack('>B2H', fc, start, count)
        return self.exception_response(tr, pr, unit, fc, 1)

    async def handle_client(self, reader, writer):
        buffer = b''
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                buffer += data
                while len(buffer) >= 6:
                    mbap_tr, mbap_pr, mbap_len = unpack_from('>3H', buffer)
                    packet_len = 6 + mbap_len
                    if len(buffer) < packet_len:
                        break
                    packet = buffer[:packet_len]
                    buffer = buffer[packet_len:] 
                    mbap_unit = unpack_from('>B', packet, 6)[0]
                    pdu_fc = unpack_from('>B', packet, 7)[0]
                    logging.debug('handle tr=%s unit=%s fc=%s tr=%s',
                                  mbap_tr, mbap_unit, pdu_fc, mbap_tr)
                    response = self.process(
                        mbap_tr, mbap_pr, mbap_unit, pdu_fc,
                        packet[8:], packet)
                    if response is not None:
                        writer.write(response)
                        await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def start(self):
        self.server = await asyncio.start_server(
            self.handle_client, self.ip, self.port)


class ModbusServer:
    """Serve configured Modbus RTU tables and SCADA tags."""

    def __init__(self, bus_ip: str = '127.0.0.1', bus_port: int = 1324,
                 rtus: list = [], tags: dict = {}) -> None:
        self.busclient = BusClient(bus_ip, bus_port, module='Modbus Server')
        self.data = {}
        for rtu in rtus:
            for table in rtu['data']:
                data_file = f"{rtu['name']}:{table['unit']}:{table['file']}"
                size = 2 * table['end']
                if len(self.data.get(data_file, b'')) < size:
                    self.data[data_file] = bytearray(size)
        self.tags = Tags(tags, self.data)
        self.connections = []
        for rtu in rtus:
            connection = ModbusServerConnection(
                rtu['name'], rtu['ip'], rtu['port'], rtu['data'],
                self.tags, self.data)
            self.connections.append(connection)
        for connection in self.connections:
            connection.zero_data()
        self.tags.set_init(int(time() * 1e6))

    async def start(self):
        await self.busclient.start()
        for connection in self.connections:
            await connection.start()
