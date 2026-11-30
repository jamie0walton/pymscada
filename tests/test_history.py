"""Check the history tags."""
# import asyncio
import math
import os
from pathlib import Path
import pytest
from struct import pack, unpack_from
import time
from pymscada.history import (
    get_tag_hist_files, TagHistory, History, ITEM_SIZE, ITEM_COUNT,
    CHUNK_SIZE, FILE_CHUNKS, standardise_tag_info, Request
)
from pymscada.bus_client_tag import TagInt, TagBytes


# Real time tag where time never goes backwards
BASE_TIME = int(time.time() * 1000000)
TIMES = list(range(60))
VALUES = [
    255, 65535, 4_294_967_295, 2**63-1, -2**63,  # 0, 1, 2, 3, 4
    0, 0, 0, 0, 0,                               # 5, 6, 7, 8, 9
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9,                # 10-19
    10, 11, 12, 13, 14, 15, 16, 17, 18, 19,      # 20-29
    20, 21, 22, 23, 24, 25, 26, 27, 28, 29,      # 30-39
    30, 31, 32, 33, 34, 35, 36, 37, 38, 39,      # 40-49
    50, 51, 52, 53, 54, 55, 56, 57, 58, 59,      # 50-59
]

# Forecast tag where future is recast repeatedly
REP_TIMES = [0, 1, 2,
             1, 2, 3,
             2, 3, 4,
             3, 4, 5]
REP_VALUES = [0.01, 1.01, 2.01,
              1.02, 2.02, 3.02,
              2.03, 3.03, 4.03,
              3.04, 4.04, 5.04]


@pytest.fixture(scope='session')
def history_path(tmp_path_factory):
    """Provide a shared history directory."""
    return tmp_path_factory.mktemp('history')


@pytest.fixture(scope='session')
def t0(history_path):
    """Make test files in the test_assets folder."""
    tag_0 = TagHistory('hist_tag_0', int, str(history_path))
    for time_us, value in zip(TIMES, VALUES):
        tag_0.append(BASE_TIME + time_us, value)
        if time_us in [14, 25, 49]:
            tag_0.flush()
    (history_path / 'hist_tag_0_10_2.hist').touch()
    return tag_0


@pytest.fixture(scope='session')
def t1(history_path):
    """Make test files in the test_assets folder."""
    tag_1 = TagHistory('hist_tag_1', float, str(history_path))
    for time_us, value in zip(REP_TIMES, REP_VALUES):
        tag_1.append(BASE_TIME + time_us, value)
    i = 0
    for time_us, value in zip(REP_TIMES, REP_VALUES):
        i += 1
        if i == 3:
            tag_1.flush()
        tag_1.append(BASE_TIME + time_us + 4, value + 0.04)
    tag_1.flush()
    return tag_1


def test_constants():
    """Check the history storage dimensions."""
    assert ITEM_SIZE == 16
    assert ITEM_COUNT == 1024
    assert CHUNK_SIZE == 16384
    assert FILE_CHUNKS == 6400


def test_standardise_tag():
    """Check history tag defaults and types."""
    multi_tag = {'multi': True}
    standardise_tag_info('multi_tag', multi_tag)
    assert multi_tag == {
        'multi': True, 'name': 'multi_tag', 'id': None, 'desc': 'multi_tag',
        'type': int, 'min': None, 'max': None, 'deadband': None
    }
    default_tag = {}
    standardise_tag_info('default_tag', default_tag)
    assert default_tag['type'] is float
    unknown_tag = {'type': 'unknown'}
    standardise_tag_info('unknown_tag', unknown_tag)
    assert unknown_tag['type'] is str


def test_bad_init(tmp_path: Path):
    """Check initialization errors."""
    with pytest.raises(TypeError):
        TagHistory('history_type_alias', 'float', str(tmp_path))
    with pytest.raises(FileNotFoundError):
        TagHistory('history_missing_path', float, str(tmp_path / 'missing'))


def test_singleton(tmp_path: Path):
    """Check repeat construction keeps state and flush_all saves it."""
    tag = TagHistory('history_single', int, str(tmp_path))
    tag.append(BASE_TIME, 1)
    assert TagHistory('history_single', int, str(tmp_path)) is tag
    assert tag.chunk_idx == ITEM_SIZE
    TagHistory.flush_all()
    file = tmp_path / 'history_single_0001.hist'
    assert file.read_bytes() == pack('!Qq', BASE_TIME, 1)


def test_load_legacy(tmp_path: Path):
    """Replay .dat in filename order whatever the content and mtime."""
    day = 86400000000
    t = 10 * day
    first = tmp_path / 'history_legacy_1.dat'
    second = tmp_path / 'history_legacy_2.dat'
    empty = tmp_path / 'history_legacy_3.dat'
    first.write_bytes(pack('!QqQq', t, 1, t + 1, 2))
    second.write_bytes(pack('!QqQq', t - day - 1, 9, t + 2, 3) + b'12345')
    empty.touch()
    os.utime(first, ns=(2000000000, 2000000000))
    os.utime(second, ns=(1000000000, 1000000000))
    (tmp_path / 'history_replay_1.dat').write_bytes(
        pack('!QqQqQq', 1, 1, 2, 2, 3, 3))
    (tmp_path / 'history_replay_4.dat').write_bytes(pack('!QqQq', 4, 4, 2, 5))
    (tmp_path / 'history_other_1.dat').write_bytes(pack('!Qq', 1, 1))
    tag_info = {'history_legacy': {'type': 'int'},
                'history_replay': {'type': 'int'}}
    history = History(path=str(tmp_path), tag_info=tag_info)
    expected = pack('!QqQqQq', t, 1, t + 1, 2, t + 2, 3)
    assert history.hist_tags['history_legacy'].read_bytes() == expected
    assert history.hist_tags['history_replay'].read_bytes() == pack(
        '!QqQq', 1, 1, 2, 5)
    assert list(tmp_path.glob('*.dat')) == []
    assert (tmp_path / 'history_legacy_0001.hist').exists()
    history = History(path=str(tmp_path),
                      tag_info={'history_legacy': {'type': 'int'}})
    assert history.hist_tags['history_legacy'].read_bytes() == expected


def test_load_hist_wins(tmp_path: Path):
    """Ignore and keep every .dat when any .hist exists."""
    day = 86400000000
    t = 10 * day
    (tmp_path / 'history_mixed_0001.hist').write_bytes(
        pack('!QqQq', t, 1, t + 1, 2))
    dat = tmp_path / 'history_mixed_5.dat'
    dat.write_bytes(pack('!QqQq', t + 1, 5, t + 2, 6))
    other = tmp_path / 'history_wins_1.dat'
    other.write_bytes(pack('!Qq', t, 7))
    history = History(path=str(tmp_path),
                      tag_info={'history_mixed': {'type': 'int'},
                                'history_wins': {'type': 'int'}})
    assert history.hist_tags['history_mixed'].read_bytes() == pack(
        '!QqQq', t, 1, t + 1, 2)
    assert history.hist_tags['history_wins'].read_bytes() == b''
    assert dat.exists()
    assert other.exists()


def test_load_failure(tmp_path: Path):
    """Keep every .dat and remove all .hist when conversion fails."""
    dat = tmp_path / 'history_fail_1.dat'
    dat.write_bytes(pack('!QqQqQqQq', BASE_TIME, 1, BASE_TIME + 1, 2,
                         BASE_TIME + 2, 3, BASE_TIME + 2, 4))
    bad = tmp_path / 'history_fail_2.dat'
    bad.mkdir()
    with pytest.raises(OSError):
        History(path=str(tmp_path),
                tag_info={'history_fail': {'type': 'int'}})
    assert list(tmp_path.glob('*.hist')) == []
    assert dat.exists()
    tag = TagHistory('history_fail', int, str(tmp_path))
    assert (tag.serial, tag.last_time_us, tag.chunk_idx) == (0, None, 0)
    bad.rmdir()
    history = History(path=str(tmp_path),
                      tag_info={'history_fail': {'type': 'int'}})
    assert history.hist_tags['history_fail'].read_bytes() == pack(
        '!QqQqQq', BASE_TIME, 1, BASE_TIME + 1, 2, BASE_TIME + 2, 4)
    assert not dat.exists()


def test_old_logged_once(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """Warn once per tag for rejected old records."""
    tag = TagHistory('history_old', int, str(tmp_path))
    for i in range(3):
        tag.append(BASE_TIME - 86401000000 - i, i)
    assert len([r for r in caplog.records if 'history_old' in r.message]) == 1
    assert tag.read_bytes() == b''


def test_resume(tmp_path: Path):
    """Repair a torn tail and continue the last file."""
    (tmp_path / 'history_resume_0001.hist').write_bytes(
        pack('!QqQq', BASE_TIME, 1, BASE_TIME + 1, 2) + b'12345')
    empty = tmp_path / 'history_resume_0002.hist'
    empty.touch()
    tag = TagHistory('history_resume', int, str(tmp_path))
    tag.load()
    assert not empty.exists()
    assert (tag.serial, tag.last_time_us, tag.value) == (1, BASE_TIME + 1, 2)
    tag.append(BASE_TIME + 2, 3)
    tag.flush()
    assert (tmp_path / 'history_resume_0001.hist').read_bytes() == pack(
        '!QqQqQq', BASE_TIME, 1, BASE_TIME + 1, 2, BASE_TIME + 2, 3)


def test_rewind(tmp_path: Path):
    """Rewrite forward across files and before the first record."""
    tag = TagHistory('history_rewind', int, str(tmp_path))
    for i in range(1, 4):
        tag.append(BASE_TIME + i, i)
        tag.flush()
    assert len(get_tag_hist_files(tmp_path, 'history_rewind')) == 3
    tag.append(BASE_TIME + 2, 9)
    tag.flush()
    files = get_tag_hist_files(tmp_path, 'history_rewind')
    assert list(files) == [1]
    assert files[1].read_bytes() == pack(
        '!QqQq', BASE_TIME + 1, 1, BASE_TIME + 2, 9)
    tag.append(BASE_TIME + 1, 5)
    tag.flush()
    files = get_tag_hist_files(tmp_path, 'history_rewind')
    assert list(files) == [1]
    assert files[1].read_bytes() == pack('!Qq', BASE_TIME + 1, 5)


def test_right_files(t0: TagHistory, history_path: Path):
    """Check tag_0 and tag_0_10 return different files."""
    t0_files = get_tag_hist_files(history_path, 'hist_tag_0')
    t0_times = [x for x in sorted(t0_files.keys())]
    assert t0_times == [1, 2, 3]
    t0_10_files = get_tag_hist_files(history_path, 'hist_tag_0_10')
    t0_10_times = [x for x in sorted(t0_10_files.keys())]
    assert t0_10_times == [2]


@pytest.mark.asyncio()
async def test_read_ranges(t0: TagHistory):
    """Basic tests."""
    rd = t0.read_bytes()
    rd_t = []
    rd_v = []
    for i in range(0, len(rd), ITEM_SIZE):
        t, v = unpack_from(t0.packstr, rd, offset=i)
        rd_t.append(t - BASE_TIME)
        rd_v.append(v)
    assert rd_t == TIMES
    assert rd_v == VALUES
    # Check every range
    for start in range(60):
        for end in range(start, 61):
            if end == 60:
                rd = t0.read_bytes(BASE_TIME + start, -1)
            else:
                rd = t0.read_bytes(BASE_TIME + start, BASE_TIME + end)
            rd_t = []
            rd_v = []
            for i in range(0, len(rd), ITEM_SIZE):
                t, v = unpack_from(t0.packstr, rd, offset=i)
                rd_t.append(t - BASE_TIME)
                rd_v.append(v)
            assert rd_t == TIMES[start:end]
            assert rd_v == VALUES[start:end]


@pytest.mark.asyncio()
async def test_read_ranges_forecast(t1: TagHistory, tmp_path: Path):
    """Check forecast tag."""
    rd = t1.read_bytes()
    rd_t = []
    rd_v = []
    for i in range(0, len(rd), ITEM_SIZE):
        t, v = unpack_from(t1.packstr, rd, offset=i)
        rd_t.append(t - BASE_TIME)
        rd_v.append(v)
    assert rd_t == list(range(10))
    assert rd_v == [0.01, 1.02, 2.03, 3.04, 0.01 + 0.04,
                    1.02 + 0.04, 2.03 + 0.04, 3.04 + 0.04,
                    4.04 + 0.04, 5.04 + 0.04]
    # see what happens when we read a partial reforecast time
    # a little surprised to see a sane response
    rd = t1.read_bytes(start_us=BASE_TIME + 8)
    rd_t = []
    rd_v = []
    for i in range(0, len(rd), ITEM_SIZE):
        t, v = unpack_from(t1.packstr, rd, offset=i)
        rd_t.append(t - BASE_TIME)
        rd_v.append(v)
    assert rd_t == [8, 9]
    assert rd_v == [4.04 + 0.04, 5.04 + 0.04]
    assert t1.read_bytes(start_us=BASE_TIME + 10) == b''
    # Check corrections spanning files and the live age limit.
    tag = TagHistory('history_live', float, str(tmp_path), deadband=0.5)
    tag.append(BASE_TIME + 1, 1.0)
    tag.append(BASE_TIME + 2, 2.0)
    tag.flush()
    tag.append(BASE_TIME + 3, 3.0)
    tag.flush()
    tag.append(BASE_TIME + 2, 1.1)
    assert tag.read_bytes() == pack('!Qd', BASE_TIME + 1, 1.0)
    tag.append(BASE_TIME - 86401000000, 9.0)
    assert tag.read_bytes() == pack('!Qd', BASE_TIME + 1, 1.0)


@pytest.mark.asyncio()
async def test_write_history(history_path: Path):
    """Check the file rolls at 1MB and on flush."""
    t1 = TagHistory('tag_1', float, str(history_path))
    ts = BASE_TIME + 1000000
    for i in range(65 * 1024):
        if i == 65656:
            t1.flush()
        t1.append(ts + i, math.sin(2 * math.pi * i / 50))
    t1.flush()
    files = [
        (history_path / 'tag_1_0001.hist', 1050496),
        (history_path / 'tag_1_0002.hist', 14464)
    ]
    try:
        for file, size in files:
            assert file.stat().st_size == size
    finally:
        for file, _ in files:
            file.unlink(missing_ok=True)


@pytest.mark.asyncio()
async def test_deadband_write_history(history_path: Path):
    """Check that small changes are filtered with deadband."""
    t1 = TagHistory('tag_2', float, str(history_path), min=-0.99, max=0.99,
                    deadband=0.5)
    ts = BASE_TIME + 1000000
    for i in range(65 * 1024):
        if i == 65656:
            t1.flush()
        t1.append(ts + i, math.sin(2 * math.pi * i / 50))
    t1.flush()
    files = [
        (history_path / 'tag_2_0001.hist', 210096),
        (history_path / 'tag_2_0002.hist', 2896)
    ]
    try:
        for file, size in files:
            assert file.stat().st_size == size
    finally:
        for file, _ in files:
            file.unlink(missing_ok=True)


READ_TESTS: list[tuple[Request, dict]] = [
    ({'__rta_id__': 12345, 'tagname': 'hist_tag_0', 'start_us': 55,
      'end_us': -1},
     {'rta_id': 12345, 'tagid': 2, 'packtype': 1, 'first_record': (55, 55),
      'last_record': (59, 59)}),
    ({'__rta_id__': 255, 'tagname': 'hist_tag_0', 'start_us': 55,
      'end_us': 80},
     {'rta_id': 255, 'tagid': 2, 'packtype': 1, 'first_record': (55, 55),
      'last_record': (59, 59)}),
    ({'__rta_id__': 303, 'tagname': 'hist_tag_0', 'start_us': 20,
      'end_us': 55},
     {'rta_id': 303, 'tagid': 2, 'packtype': 1, 'first_record': (20, 10),
      'last_record': (54, 54)}),
    ({'__rta_id__': 305, 'tagname': 'hist_tag_0', 'start_us': -1,
     'end_us': 30},
     {'rta_id': 305, 'tagid': 2, 'packtype': 1, 'first_record': (0, 255),
      'last_record': (29, 19)}),
]


def test_read_rta_cb(t0: TagHistory, history_path: Path):
    """Test the RTA request data."""
    BUS_ID = 999
    history = History(path=str(history_path),
                      tag_info={'hist_tag_0': {'type': 'int'}})
    history_tag = TagBytes('__history__')
    hist_tag_0 = TagInt('hist_tag_0')
    for time_us, value in zip(TIMES[50:], VALUES[50:]):
        hist_tag_0.set_value(value, BASE_TIME + time_us, BUS_ID)
    history_tag.id = 1  # no bus running in test so force this
    hist_tag_0.id = 2
    assert history_tag.value == b'\x00\x00\x00\x00\x00\x00'
    results = []

    def history_cb(tag: TagBytes):
        """Collect history responses."""
        nonlocal results
        results.append(tag.value)

    def decode(results):
        """Decode a binary history response."""
        size = len(results)
        rta_id, tagid, packtype = unpack_from('>HHH', results)
        result = {
            'rta_id': rta_id,
            'tagid': tagid,
            'packtype': packtype,
            'dat': []
        }
        for offset in range(6, size, 16):
            result['dat'].append(unpack_from('!Qq', results, offset=offset))
        return result

    history_tag.add_callback(history_cb, BUS_ID)  # fake non-local bus
    """Read in middle of range crossing two files."""
    for test, resp in READ_TESTS:
        request = test
        for key in ('start_us', 'end_us'):
            time_us = request.get(key)
            if time_us is not None and time_us != -1:
                request[key] = time_us + BASE_TIME
        history.rta_cb(request)
        decoded = decode(results.pop(0))
        assert decoded['rta_id'] == resp['rta_id']
        assert decoded['tagid'] == resp['tagid']  # as set above
        assert decoded['packtype'] == resp['packtype']  # is integer
        time_us, value = resp['first_record']
        assert decoded['dat'][0] == (BASE_TIME + time_us, value)
        time_us, value = resp['last_record']
        assert decoded['dat'][-1] == (BASE_TIME + time_us, value)
        assert results.pop(0) == b'\x00\x00\x00\x00\x00\x00'
