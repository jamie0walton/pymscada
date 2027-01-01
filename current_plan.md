# Software Development Plan

## Ideas

These are thoughts on what I want to improve that are not active:

- Structure all tests so that these follow a pattern of:
  - test self-contained functions, classes and method calls
  - focussed tests for classes and methods when connected to a bus
  - minimal large scale functional tests
- Module structure such that there is a focussed main class at the
  bottom that connects to the bus and instantiates the module
- Get rid of Tag and tags.py
  - `www_server.py` first and start with getting good tests before
    making other changes
- `www_server.py`: an `rta` `File` sent as a binary websocket frame should
  raise `TypeError` in `json.dumps`
  - from reading the code, not tested
  - which frame type the web client sends is not confirmed

## Active

### WwwServer

Improve test coverage, avoid making it specific to Tag with a view to
switching to TagTyped derived tags.

Tests drive `WwwServer` through HTTP, the websocket and the bus only, so
they survive the change of tag class. `tests/test_wwwserver.py` gives 91%
coverage of `www_server.py`.

Use a unique tag name per test, as `conftest.py` clears `TagTyped` but not
`Tag`.

Not covered:

- `standardise_tag_info` with `multi`, an unknown type or a str `dp`
- constructor argument validation
- the `/` handler
- cache header assertions
- `X-Forwarded-For`
- websocket errors and a send to a closed connection

Differences the switch to the subclasses of `TagTyped` (`TagInt`,
`TagFloat`, `TagStr`, `TagBytes`, `TagList`, `TagDict`) must handle:

- `value` raises `SystemExit` when `None`, so `do_sub` needs `is_none`
- `set` assigns a tuple to `value`, which needs `set_value()`
- the subclasses do not check or coerce types in `set_value()`, so a
  wrong-typed browser value is no longer rejected with `TypeError`
  - `TagInt` and `TagFloat` accept a bool, `TagList` and `TagDict` accept any
    value that is not `null`
  - other wrong types raise `SystemError`, which `www_server.py` does not
    catch
  - `null` raises `SystemExit`, which could stop the server (not tested
    through `WwwServer`)
  - after either error `in_pub` stays set, so later `set_value()` calls on
    that tag should raise (from reading the code)
  - a type check is needed before the value is stored
- `new_tag()` has no `bytes` type, so `do_sub` needs `TagBytes`

To decide:

- coverage target based on incremental changes to tests and diminishing returns
- keep `Interface` as a stub for a future idea
- reject or coerce a wrong-typed `set`, it is the wrong time to address this as
  only doing tests
