"""Store and provide history.

History File Structure
---------------------
History files are binary files stored as <tagname>_<time_us>.dat where time_us
is the microsecond timestamp of the first entry in that file.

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
import shutil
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


def get_tag_hist_files(path: Path, tagname: str) -> dict[int, Path]:
    """Parse path for history files matching tagname."""
    files_us = {}
    for file in path.glob(f'{tagname}_*.dat'):
        parts = file.stem.split('_')
        parts_tag = '_'.join(parts[:-1])
        if parts_tag != tagname or not parts[-1].isdigit():
            continue
        files_us[int(parts[-1])] = file
    return files_us


class TagHistory():
    """Efficiently store and serve history for a given tagname."""

    __cache: dict[str, 'TagHistory'] = {}

    def __new__(cls, tagname: str, tagtype, path: str, **kwds):
        """Return existing taghistory if defined."""
        if tagname not in cls.__cache:
            tag = super().__new__(cls)
            tag.__init__(tagname, tagtype, path, **kwds)
            cls.__cache[tagname] = tag
        return cls.__cache[tagname]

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
        self.file = self.path.joinpath(f'{self.name}_NULL_.dat')
        self.last_time_us = None

    def ordered_files(self):
        """Validate the replay order of existing history files."""
        files = get_tag_hist_files(self.path, self.name)
        previous = None
        for time_us, file in sorted(files.items()):
            stat = file.stat()
            if previous is not None and stat.st_mtime_ns < previous:
                raise ValueError(f'{file} modification order is inconsistent')
            previous = stat.st_mtime_ns
            if stat.st_size % ITEM_SIZE:
                raise ValueError(f'{file} has an incomplete record')
            with file.open('rb') as stream:
                record = stream.read(ITEM_SIZE)
            if not record or unpack_from(self.packstr, record)[0] != time_us:
                raise ValueError(f'{file} timestamp does not match filename')
        return [file for _, file in sorted(files.items())]

    def read_bytes(self, start_us: int = 0, end_us: int = -1):
        """Read in partial store on start-up, or read-in older data."""
        resp: bytes = b''
        # find the chunks that cover the time span requested
        srcs = dict(get_tag_hist_files(self.path, self.name))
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

    def replay_record(self, stream, time_us, value, reference_us):
        """Apply one update to an ordered history stream."""
        if reference_us is not None and time_us < reference_us - 86400000000:
            logging.warning(f'{self.name} rejected old timestamp {time_us}')
            return False
        end = stream.seek(0, 2)
        left = 0
        right = end // ITEM_SIZE
        while left < right:
            middle = (left + right) // 2
            stream.seek(middle * ITEM_SIZE)
            record_us, _ = unpack_from(self.packstr, stream.read(ITEM_SIZE))
            if record_us < time_us:
                left = middle + 1
            else:
                right = middle
        end = left * ITEM_SIZE
        # Discard the superseded future before applying deadband.
        stream.truncate(end)
        deadband = self.deadband
        if self.min is not None and value <= self.min:
            value = self.min
            deadband = 0
        elif self.max is not None and value >= self.max:
            value = self.max
            deadband = 0
        if end:
            stream.seek(end - ITEM_SIZE)
            _, previous = unpack_from(self.packstr, stream.read(ITEM_SIZE))
            if deadband is not None and abs(value - previous) < deadband:
                return True
        stream.seek(end)
        stream.write(pack(self.packstr, time_us, value))
        return True

    def sync_directory(self, path):
        """Make directory changes durable."""
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def recover_reprocessing(self):
        """Complete or discard an interrupted history replacement."""
        transaction = self.path / f'.{self.name}.reprocess'
        if not transaction.exists():
            return
        ready = transaction / 'ready'
        if ready.exists():
            # Complete a committed replacement before removing its staging.
            for file in (transaction / 'old').iterdir():
                (self.path / file.name).unlink(missing_ok=True)
            self.sync_directory(self.path)
            for file in (transaction / 'new').iterdir():
                destination = self.path / file.name
                destination.unlink(missing_ok=True)
                os.link(file, destination)
            self.sync_directory(self.path)
            ready.unlink()
            self.sync_directory(transaction)
        shutil.rmtree(transaction)
        self.sync_directory(self.path)

    def reprocess(self, incoming=None):
        """Replay history into a recoverable replacement."""
        self.recover_reprocessing()
        if incoming is None:
            files = self.ordered_files()
        else:
            existing = get_tag_hist_files(self.path, self.name)
            times = sorted(existing)
            index = 0
            while index < len(times) and times[index] < incoming[0]:
                index += 1
            files = [existing[time_us] for time_us in times[max(0, index-1):]]
        if not files and incoming is None:
            return
        transaction = self.path / f'.{self.name}.reprocess'
        transaction.mkdir()
        old = transaction / 'old'
        new = transaction / 'new'
        old.mkdir()
        new.mkdir()
        for file in files:
            os.link(file, old / file.name)
        output = []
        # Build the replacement without altering the source files.
        with (transaction / 'data').open('w+b') as data:
            reference = None
            for file in files:
                with file.open('rb') as stream:
                    while record := stream.read(ITEM_SIZE):
                        time_us, value = unpack_from(self.packstr, record)
                        if self.replay_record(data, time_us, value, reference):
                            reference = time_us
            if incoming is not None:
                time_us, value, reference = incoming
                self.replay_record(data, time_us, value, reference)
            data.flush()
            os.fsync(data.fileno())
            size = data.seek(0, 2)
            last = None
            if size:
                data.seek(size - ITEM_SIZE)
                last = unpack_from(self.packstr, data.read(ITEM_SIZE))
            data.seek(0)
            while record := data.read(ITEM_SIZE):
                time_us, _ = unpack_from(self.packstr, record)
                name = f'{self.name}_{time_us}.dat'
                output.append(name)
                with (new / name).open('wb') as stream:
                    stream.write(record)
                    remaining = FILE_CHUNKS * CHUNK_SIZE - ITEM_SIZE
                    while remaining:
                        chunk = data.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            break
                        stream.write(chunk)
                        remaining -= len(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
        self.sync_directory(new)
        self.sync_directory(old)
        # Mark the replacement ready before changing visible history.
        with (transaction / 'ready').open('wb') as stream:
            stream.flush()
            os.fsync(stream.fileno())
        self.sync_directory(transaction)
        self.sync_directory(self.path)
        self.recover_reprocessing()
        self.last_time_us = last[0] if last else None
        self.value = last[1] if last else None
        self.chunks = 0
        if output:
            self.file = self.path / output[-1]
            size = self.file.stat().st_size
            self.chunks = (size + CHUNK_SIZE - 1) // CHUNK_SIZE
            if self.chunks >= FILE_CHUNKS:
                self.chunks = 0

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
        if time_us < reference - 86400000000:
            logging.warning(f'{self.name} rejected old timestamp {time_us}')
            return
        # Replace superseded history before filtering the new value.
        if self.last_time_us is not None and time_us <= self.last_time_us:
            self.flush()
            self.reprocess((time_us, value, reference))
            return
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
            self.file = self.path.joinpath(f'{self.name}_{time_us}.dat')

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

        History files are binary files named <tagname>_<time_us>.dat. On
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
            try:
                self.hist_tags[tagname].reprocess()
            except ValueError as exc:
                logging.error(f'{tagname} reprocessing stopped: {exc}')
            self.tags[tagname] = (TagInt(tagname) if tag['type'] is int
                                  else TagFloat(tagname))
            self.tags[tagname].add_callback(self.hist_tags[tagname].callback)
        self.rta = TagBytes(rta_tag)
        self.rta.value = b'\x00\x00\x00\x00\x00\x00'  # rta_id is 0
        self.busclient.add_callback_rta(rta_tag, self.rta_cb)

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
    tag = None
    try:
        for tag in TagHistory.__cache.values():
            tag.flush()
    except Exception as e:
        if tag is not None:
            logging.error(f'atexit flush {tag.name} {e}')
        else:
            logging.error(f'atexit flush {e}')
