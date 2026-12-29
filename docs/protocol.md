# Protocol

## Roles

BusServer: There is a single bus server. The bus server assigns tag IDs and
is the hub for all communications. Bus holds tag values forever.

BusClient: As many as are required. Correct values depend on a continuous TCP
connection to the bus server.

TagTyped: All communication between processes is via by exception value updates
of tag values and timestamps that are set by a bus client and sent to all
subscribing bus clients for each tag. The untyped Tag class is deprecated.

## Packet format

Bus protocol message format, big-endian, 14 byte header then data:

- version: 8-bit unsigned int == 0x01
- command: 8-bit unsigned int
- tag_id: 16-bit unsigned int (0 in ID requests, LIST replies and LOG)
- size: 16-bit unsigned int, data length of this packet
- time_us: 64-bit unsigned int, UTC microseconds
- data: size bytes

MAX_LEN is 65521 (65535 - 14). Data of length L is sent as L // MAX_LEN + 1
packets with identical command, tag_id and time_us. All but the last have size
MAX_LEN. The last has size < MAX_LEN, and may be zero.

Receivers join packets by tag_id, per connection. A zero size packet with no
pending data is delivered as no data (None).

There are no acknowledgements or flow control.

A version other than 0x01 raises an error in the receiver.

## Values

SET data is a TYPE byte followed by the value.

| TYPE | Name  | Value                 |
|------|-------|-----------------------|
| 1    | INT   | 64-bit signed int     |
| 2    | FLOAT | 64-bit IEEE float     |
| 3    | STR   | UTF-8 string          |
| 4    | BYTES | raw bytes             |
| 5    | JSON  | UTF-8 JSON, list/dict |

The server does not inspect or validate the data.

## Commands

| CMD | Name  |
|-----|-------|
| 1   | ID    |
| 2   | SET   |
| 3   | GET   |
| 4   | RTA   |
| 5   | SUB   |
| 6   | UNSUB |
| 7   | LIST  |
| 8   | ERR   |
| 9   | LOG   |

- CMD.ID: Query/inform tag ID
  - Request: data is tagname as bytes
  - Reply: CMD.ID with the tag_id, the tag's time_us and tagname as data
  - An undefined tagname is created. The server sends CMD.ERR, then CMD.ID

- CMD.SET: Set a tag value
  - Data format: TYPE byte + typed value
  - No reply
  - Error: CMD.ERR if tag_id invalid

- CMD.GET: Get a tag value
  - Request: empty data
  - Reply: CMD.SET with current value
  - Error: CMD.ERR if tag_id invalid

- CMD.RTA: Request to author
  - Request: TYPE.JSON byte followed by the JSON encoded request
  - Forwarded to the author, the connection that last SET the tag, with the
    tag's time_us, not the request's
  - No server reply. The author responds, by convention, with CMD.SET
  - Error: CMD.ERR if tag_id invalid
  - No CMD.ERR if there is no author or it has disconnected, only a server log

- CMD.SUB: Subscribe to tag updates
  - Request: empty data
  - Reply: CMD.SET with current value, size zero if never set
  - Error: CMD.ERR if tag_id invalid

- CMD.UNSUB: Unsubscribe from tag
  - No reply
  - Error: CMD.ERR if tag_id invalid

- CMD.LIST: List tags
  - Empty data: tags newer than time_us (see Known defects)
  - ^text: tags starting with text
  - text$: tags ending with text
  - text: tags containing text
  - Reply: CMD.LIST with space-separated tagnames

- CMD.ERR: Server to client only
  - tag_id and time_us are copied from the request
  - Data: error text

- CMD.LOG: Log message
  - Data: Message to log (max 300 bytes), longer messages are dropped
  - Sets the __bus__ tag to client address and message
  - The __bus__ change is not sent to subscribers

## Bus Server Behaviour

Specific behaviour not described in the protocol and commands is as follows.

- Tag IDs are assigned sequentially from 1. Tags are never removed.
- The __bus__ tag is created at startup with STR value `started`.
- Only the last value, time_us and author of each tag are held, in memory.
- Every SET is stored and forwarded, including unchanged values and older
  time_us.
- SET is forwarded to all subscribers except the sender. SUB and GET replies
  are sent regardless of author.
- On disconnect the connection's subscriptions are removed. Tag values remain.

## Bus Client Behaviour

Specific behaviour not described in the protocol and commands is as follows.

- On connect sends LOG `<module> connected`, then ID for each known tag. Tags
  created later send ID when created.
- On each ID reply sends SUB, then SET if a local value is waiting. Every tag
  is subscribed.
- Where the server already holds a value, the SUB reply overwrites the waiting
  local value in the client, while the server keeps the client's value.
- Local changes are sent as SET. Values received from the bus are not sent
  back.
- Received values pass through the tag's limits and deadband. Empty values are
  ignored.
- A received TYPE that does not match the tag type is fatal.
- ERR is logged. GET, UNSUB and LIST are never sent.
- An RTA is passed as a dict to the handler registered for the tagname.
- On connection loss the client closes the connection. It does not reconnect
  or exit the process.

## TagTyped Lifecycle

A subscriber, client A, and a setter, client B, both connected. The tag need not
exist on the server.

1. A creates `TagInt('name')`. The `BusClient` listener is called and sends
   CMD.ID with the tagname to the server. The server creates the tag and replies
   with CMD.ERR (undefined), then CMD.ID with the tag_id and tagname.
2. A sends CMD.SUB with the tag_id. The server adds the subscription and replies
   with an empty CMD.SET, which A ignores. A's tag has no value.
3. B creates the same tag. CMD.ID is answered by CMD.ID with the same tag_id.
   CMD.SUB is answered by an empty CMD.SET.
4. B assigns a value. Limits and deadband apply, then B sends CMD.SET with TYPE
   and value. There is no reply.
5. The server stores value, time_us and author (B), then sends CMD.SET to all
   other subscribers.
6. Exception update: A receives CMD.SET, sets its tag and runs its callbacks.
   There is no reply.

Steps 4 to 6 repeat for each change. If the tag already has a value, CMD.SUB is
answered by CMD.SET with that value.

## RTA responses

The author SETs the tag with a response. `__rta_id__` (dict) or the first two
bytes (bytes) identify the requester, 0 is broadcast. The bus sends the response
to all subscribers; filtering is by the receiver (see www_server).

History request, JSON:

```json
{"__rta_id__": 0, "tagname": "name", "start_us": 0, "end_us": 0}
```

History response, BYTES:

- rta_id, tag_id, packtype: three 16-bit unsigned int
- records: time_us (64-bit unsigned) and value, 64-bit signed int (packtype 1)
  or float (packtype 2)

The author then sets six zero bytes.

## Known defects

- LIST with empty data raises TypeError in the server connection reader.
- LOG with empty data does the same.
- An unknown command raises ValueError in the server connection reader.

In each case the server stops reading from that connection.
