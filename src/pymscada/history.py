"""Store and provide history.

History File Structure
---------------------
History files are binary files stored as <tagname>_<serial>.hist where serial
is a zero padded creation counter, the only source of file order.
Legacy <tagname>_<time_us>.dat files are converted when the folder has no
.hist file, all or nothing: every .dat is removed only after every tag is
written.

Each file contains a series of fixed-size records (16 bytes each):
- For integer tags: 8 bytes timestamp (uint64) + 8 bytes value (int64)
- For float tags: 8 bytes timestamp (uint64) + 8 bytes value (double)

Files are organized in chunks:
- Each chunk is 1024 records (16KB)
- Each file contains up to 64 chunks (1MB)
- New files are created when:
  1. Current file reaches max size (64 chunks)
  2. Manual flush() is called
  3. Application shutdown

Timestamps are stored as microseconds since epoch in network byte order (big-endian).
Values are also stored in network byte order.
"""
import atexit
import logging
import os
from pathlib import Path
from struct import pack, pack_into, unpack_from, error
import time
import socket
from typing import TypedDict, Optional
from pymscada.bus_client import BusClient
from pymscada.bus_client_tag import TagTyped, TagInt, TagFloat, TagBytes, TYPES


ITEM_SIZE = 16  # Q + q, Q or d
ITEM_COUNT = 1024
CHUNK_SIZE = ITEM_COUNT * ITEM_SIZE
FILE_CHUNKS = 6400
MAX_AGE_US = 86400000000


def standardise_tag_info(tagname: str, tag: dict):
    """Correct tag dictionary in place to be suitable for modules."""
    tag['name'] = tagname
    tag['id'] = None
    if 'desc' not in tag:
        logging.warning(f"Tag {tagname} has no description, using name")
        tag['desc'] = tag['name']
    if 'multi' in tag:
        tag['type'] = int
    else:
        if 'type' not in tag:
            tag['type'] = float
        else:
            if tag['type'] not in TYPES:
                tag['type'] = str
            else:
                tag['type'] = TYPES[tag['type']]
    if 'min' not in tag:
        tag['min'] = None
    if 'max' not in tag:
        tag['max'] = None
    if 'deadband' not in tag:
        tag['deadband'] = None


class Request(TypedDict, total=False):  # total so linter understands
    """Type definition for request dictionary."""
    tagname: str 
    start_ms: Optional[int]  # Allow web client to use native ms
    start_us: Optional[int]  # Native for pymscada server
    end_ms: Optional[int]
    end_us: Optional[int]
    __rta_id__: Optional[int]  # Empty for a change that must be broadcast


def get_tag_hist_files(path: Path, tagname: str,
                       suffix: str = '.hist') -> dict[int, Path]:
    """Parse path for files matching tagname, keyed by serial or time_us."""
    files = {}
    for file in path.glob(f'{tagname}_*{suffix}'):
        parts = file.stem.split('_')
        parts_tag = '_'.join(parts[:-1])
        if parts_tag != tagname or not parts[-1].isdigit():
            continue
        files[int(parts[-1])] = file
    return files


class UniqueTagHistory(type):
    """Ensure a single TagHistory per tag name."""

    __cache: dict[str, 'TagHistory'] = {}

    def __call__(cls, tagname: str, *args, **kwds):
        """Return existing taghistory without re-initialising it."""
        if tagname not in cls.__cache:
            cls.__cache[tagname] = super().__call__(tagname, *args, **kwds)
        return cls.__cache[tagname]

    def flush_all(cls):
        """Save all in memory history."""
        for tag in cls.__cache.values():
            try:
                tag.flush()
            except Exception as e:
                logging.error(f'flush {tag.name} {e}')


class TagHistory(metaclass=UniqueTagHistory):
    """Efficiently store and serve history for a given tagname."""

    def __init__(self, tagname: str, tagtype, path: str,
                 min=None, max=None, deadband=None):
        """Create persistent tag store. Respond to RTA."""
        self.name = tagname
        if type(tagtype) is type:
            self.type = tagtype
        else:
            self.type = TYPES[tagtype]
        if tagtype is int:
            self.packstr = '!Qq'
        elif tagtype is float:
            self.packstr = '!Qd'
        else:
            raise TypeError(f'{tagtype} not supported')
        self.path = Path(path)
        if not self.path.exists():
            raise FileNotFoundError(f'{self.path.absolute()} not found')
        if min is None:
            self.min = None
        else:
            self.min = tagtype(min)
        if max is None:
            self.max = None
        else:
            self.max = tagtype(max)
        if deadband is None:
            self.deadband = None
        else:
            self.deadband = tagtype(deadband)
        self.value = None
        self.files = {}
        self.chunk: bytearray = bytearray(CHUNK_SIZE)
        self.chunk_idx: int = 0
        self.chunks: int = 0
        self.serial: int = 0
        self.old_logged = False
        self.file = None
        self.last_time_us = None

    def file_start_us(self, file: Path):
        """Return the timestamp of the first record in a history file."""
        with file.open('rb') as stream:
            return unpack_from(self.packstr, stream.read(ITEM_SIZE))[0]

    def resume(self):
        """Rebuild write state from .hist files, repairing the tail."""
        files = get_tag_hist_files(self.path, self.name)
        kept = []
        for serial, file in sorted(files.items()):
            size = file.stat().st_size
            whole = size - size % ITEM_SIZE
            if whole == 0:
                file.unlink()
                continue
            if whole != size:
                os.truncate(file, whole)
            kept.append((serial, file, whole))
        self.value = None
        self.last_time_us = None
        self.chunk_idx = 0
        self.chunks = 0
        self.serial = 0
        self.file = None
        if not kept:
            return
        self.serial, self.file, size = kept[-1]
        with self.file.open('rb') as stream:
            stream.seek(size - ITEM_SIZE)
            self.last_time_us, self.value = unpack_from(
                self.packstr, stream.read(ITEM_SIZE))
        self.chunks = (size + CHUNK_SIZE - 1) // CHUNK_SIZE
        if self.chunks >= FILE_CHUNKS:
            self.chunks = 0

    def rewind(self, time_us: int):
        """Erase stored history from time_us forward."""
        self.flush()
        files = get_tag_hist_files(self.path, self.name)
        # Newest first so an interruption leaves an unbroken history.
        for serial in sorted(files, reverse=True):
            file = files[serial]
            if self.file_start_us(file) >= time_us:
                file.unlink()
                continue
            with file.open('r+b') as stream:
                left = 0
                right = stream.seek(0, 2) // ITEM_SIZE
                while left < right:
                    middle = (left + right) // 2
                    stream.seek(middle * ITEM_SIZE)
                    record_us, _ = unpack_from(
                        self.packstr, stream.read(ITEM_SIZE))
                    if record_us < time_us:
                        left = middle + 1
                    else:
                        right = middle
                stream.truncate(left * ITEM_SIZE)
            break
        self.resume()

    def warn_old(self, detail: str):
        """Warn once per tag about rejected old records."""
        if not self.old_logged:
            self.old_logged = True
            logging.warning(f'{self.name} rejected old {detail}, '
                            'further rejections are not logged')

    def load(self):
        """Restore write state from .hist files."""
        self.flush()
        self.resume()

    def convert(self):
        """Replay .dat files in filename order into .hist files."""
        legacy = get_tag_hist_files(self.path, self.name, '.dat')
        if not legacy:
            return
        reference = None
        kept = 0
        rejected = 0
        # Filename order is taken as write order, whatever the content.
        for _, file in sorted(legacy.items()):
            data = file.read_bytes()
            for offset in range(0, len(data) - ITEM_SIZE + 1, ITEM_SIZE):
                time_us, value = unpack_from(self.packstr, data, offset)
                if reference is not None and (
                        time_us < reference - MAX_AGE_US):
                    rejected += 1
                    continue
                reference = time_us
                self.store(time_us, value)
                kept += 1
        self.flush()
        logging.info(f'{self.name} replayed {len(legacy)} .dat files, '
                     f'{kept} records')
        if rejected:
            self.warn_old(f'records ({rejected} in .dat files)')

    def read_bytes(self, start_us: int = 0, end_us: int = -1):
        """Read in partial store on start-up, or read-in older data."""
        resp: bytes = b''
        # find the chunks that cover the time span requested
        srcs = {self.file_start_us(file): file for file in
                get_tag_hist_files(self.path, self.name).values()}
        if self.chunk_idx > 0:
            time_us, _ = unpack_from(self.packstr, self.chunk)
            srcs[time_us] = None
        times_us = [x for x in sorted(srcs.keys())]
        while len(times_us) > 1:
            if times_us[1] <= start_us:
                times_us.pop(0)
            else:
                break
        if end_us != -1:
            while len(times_us) > 1:
                if times_us[-1] > end_us:
                    times_us.pop()
                else:
                    break
        # collect the chunks into a single response
        for time_us in times_us:
            if srcs[time_us] is None:
                dat = self.chunk
                end = self.chunk_idx
            else:
                with open(srcs[time_us], 'rb') as fh:
                    dat = fh.read()
                    end = len(dat)
            for start in range(0, end, ITEM_SIZE):
                first_us, _ = unpack_from(self.packstr, dat, offset=start)
                if first_us >= start_us:
                    break
            else:
                continue
            for end in range(end - ITEM_SIZE, start - ITEM_SIZE, -ITEM_SIZE):
                last_us, _ = unpack_from(self.packstr, dat,
                                         offset=end)
                if last_us < end_us or end_us == -1:
                    end += ITEM_SIZE
                    break
            resp += dat[start:end]
        return resp

    def flush(self):
        """Flush to file, resets chunk pointer to zero."""
        if self.chunk_idx == 0:
            return
        with open(self.file, 'a+b') as fh:
            fh.write(self.chunk[:self.chunk_idx])
        self.chunk_idx = 0
        self.chunks = 0

    def append(self, time_us: int, value):
        """Append a timestamp(us) and value."""
        reference = int(time.time() * 1000000)
        if time_us < reference - MAX_AGE_US:
            self.warn_old(f'timestamp {time_us}')
            return
        self.store(time_us, value)

    def store(self, time_us: int, value):
        """Store a record, replacing any history from time_us forward."""
        # Replace superseded history before filtering the new value.
        if self.last_time_us is not None and time_us <= self.last_time_us:
            self.rewind(time_us)
        deadband = self.deadband
        if self.min is not None and value <= self.min:
            value = self.min
            deadband = 0  # sitting at 0 is better than 0 + deadband
        elif self.max is not None and value >= self.max:
            value = self.max
            deadband = 0  # same for sitting at 100%
        if deadband is not None and self.value is not None and abs(
                value - self.value) < deadband:
            return
        self.value = value
        self.last_time_us = time_us
        try:
            pack_into(self.packstr, self.chunk, self.chunk_idx,
                      time_us, value)
            self.chunk_idx += ITEM_SIZE
        except error:
            raise SystemExit(f'pack_into failed {self.name} {value}')
        if self.chunk_idx == CHUNK_SIZE:
            with open(self.file, 'a+b') as fh:
                fh.write(self.chunk)
            # don't bother filling chunk with zeros, just take care.
            self.chunk_idx = 0
            self.chunks += 1
            if self.chunks == FILE_CHUNKS:
                self.chunks = 0
        if self.chunks == 0 and self.chunk_idx == ITEM_SIZE:
            self.serial += 1
            self.file = self.path.joinpath(
                f'{self.name}_{self.serial:04d}.hist')

    def callback(self, tag: TagInt | TagFloat):
        """Append directly from Tag."""
        self.append(tag.time_us, tag.value)


class History():
    """Connect to bus_ip:bus_port, store and provide a value history."""

    def __init__(
        self,
        bus_ip: str = '127.0.0.1',
        bus_port: int = 1324,
        path: str = 'history',
        tag_info: dict[str, dict] = {},
        rta_tag: str = '__history__'
    ) -> None:
        """
        Connect to bus_ip:bus_port, store and provide a value history.

        History files are binary files named <tagname>_<serial>.hist. On
        receipt of a request via RTA message, History will send the data
        via rta_tag.value which you can watch with a tag.add_callback.

        Event loop must be running.
        """
        if not isinstance(bus_ip, str):
            raise ValueError("bus_ip must be a string")
        try:
            socket.gethostbyname(bus_ip)
        except socket.gaierror:
            raise ValueError(f"Invalid bus_ip: {bus_ip}")
        if not isinstance(bus_port, int):
            raise ValueError("bus_port must be an integer")
        if not 1024 <= bus_port <= 65535:
            raise ValueError(f"bus_port must be between 1024 and 65535")
        if not isinstance(path, str):
            raise ValueError("path must be a string")
        if not isinstance(tag_info, dict):
            raise ValueError("tag_info must be a dictionary")
        if not isinstance(rta_tag, (str, type(None))):
            raise ValueError("rta_tag must be a string or None")

        self.busclient = BusClient(bus_ip, bus_port, module='History')
        self.path = path
        self.tags: dict[str, TagTyped] = {}
        self.hist_tags: dict[str, TagHistory] = {}
        for tagname, tag in tag_info.items():
            standardise_tag_info(tagname, tag)
            if tag['type'] not in [float, int]:
                continue
            self.hist_tags[tagname] = TagHistory(
                tagname, tag['type'], path, min=tag['min'], max=tag['max'],
                deadband=tag['deadband'])
        self.load()
        for tagname, hist_tag in self.hist_tags.items():
            self.tags[tagname] = (TagInt(tagname)
                                  if tag_info[tagname]['type'] is int
                                  else TagFloat(tagname))
            self.tags[tagname].add_callback(hist_tag.callback)
        self.rta = TagBytes(rta_tag)
        self.rta.value = b'\x00\x00\x00\x00\x00\x00'  # rta_id is 0
        self.busclient.add_callback_rta(rta_tag, self.rta_cb)

    def load(self):
        """Convert .dat files if the folder has no .hist, then resume."""
        folder = Path(self.path)
        if not any(folder.glob('*.hist')) and any(folder.glob('*.dat')):
            try:
                for hist_tag in self.hist_tags.values():
                    hist_tag.convert()
            except Exception:
                for file in folder.glob('*.hist'):
                    file.unlink()
                for hist_tag in self.hist_tags.values():
                    hist_tag.resume()
                raise
            for file in folder.glob('*.dat'):
                file.unlink()
        for hist_tag in self.hist_tags.values():
            hist_tag.load()

    def rta_cb(self, request: Request):
        """Respond to bus requests for data to publish on rta."""
        rta_id = request.get('__rta_id__', 0)
        tagname = request.get('tagname', '')
        if tagname not in self.hist_tags:
            logging.warning(f'rta_cb hist_tags has no {tagname}')
            return
        start_us = request.get('start_us', 0) or 0
        end_us = request.get('end_us', 0) or 0
        if 'start_ms' in request:
            start_us = (request.get('start_ms', 0) or 0) * 1000
            end_us = (request.get('end_ms', 0) or 0) * 1000
        start_time = time.asctime(time.localtime(start_us / 1000000))
        end_time = time.asctime(time.localtime(end_us / 1000000))
        logging.info(f"RTA {tagname} {start_time} {end_time}")
        try:
            data = self.hist_tags[tagname].read_bytes(start_us, end_us)
            tagid = self.tags[tagname].id
            tagtype = self.tags[tagname].type
            packtype = 0
            if tagtype == int:
                packtype = 1
            elif tagtype == float:
                packtype = 2
            self.rta.value = pack('>HHH', rta_id, tagid, packtype) + data
            logging.info(f'sent {len(data)} bytes for {tagname}')
            self.rta.value = b'\x00\x00\x00\x00\x00\x00'  # rta_id is 0
        except Exception as e:
            logging.error(f'history rta_cb {e}')

    async def start(self):
        """Async startup."""
        await self.busclient.start()


@atexit.register
def flush_all_tags():
    """Try to save all in memory history on shutdown."""
    TagHistory.flush_all()
