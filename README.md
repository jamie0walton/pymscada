# Python Mobile SCADA

#### [Docs](https://github.com/jamie0walton/pymscada/blob/main/docs/)

#### [@Github](https://github.com/jamie0walton/pymscada/blob/main/README.md)

This is a small SCADA package that will run on Linux (normally) or
Windows. The server runs as several modules on the host, sharing
information through a message bus. Core modules are:

- Bus server - shares tag values with by exception updates
- Modbus client - reads and writes to a PLC using Modbus/TCP
- History - saves data changes, serves history to web pages
- Web server - serves web pages which connect with a web socket
- Web pages - an Angular single page web application

Web pages are responsive and defined procedurally from the
```wwwserver.yaml``` config file.

![Display and Setpoint Components](ex001.png)

Trends use [uPlot](https://github.com/leeoniya/uPlot).

![uPlot based Trend Display](ex002.png)

## Objectives

Works on you phone, responsive. Provides a way to connect a MILP
solver to real plant and issue setpoints based on the solve.

## Principles

Uptimes of years (best so far is 8). Flexible with starting and
stopping processes in debug with production.

By exception updates for speed. Trends as fast as possible.

## Security

Primarily OT protocols which are not secure.

_busserver_ listens on a port for the bus module. Should only listen
on 127.0.0.1.

_wwwserver_ proxy with Apache, don't put on internet.

_modbusserver_ as for any PLC, don't put on internet.

# Licence

```pymscada``` is distributed under the GPLv3 [license](./LICENSE).