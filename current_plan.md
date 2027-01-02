# Software Development Plan

## Ideas

These are thoughts on what I want to improve that are not active:

1. Structure all tests so that these follow a pattern of:
  - test self-contained functions, classes and method calls
  - focussed tests for classes and methods when connected to a bus
  - minimal large scale functional tests
2. Module structure such that there is a focussed main class at the
   bottom that connects to the bus and instantiates the module
3. Do tests for `sms.py` and `witsapi.py`
4. `www_server.py`: an `rta` `File` sent as a binary websocket frame should
   raise `TypeError` in `json.dumps`
  - from reading the code, not tested
  - which frame type the web client sends is not confirmed
5. Add an explicit value is None messages to the bus protocol
  - check that this will enable modules to decide faster if they
    have the tags they are subscribed to

## Active

None active