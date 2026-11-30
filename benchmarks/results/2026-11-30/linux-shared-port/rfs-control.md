# Receive-flow steering control

On the confirmation server, the exact main wheel ran on standard CPython
3.14.7 with four epoll workers and 256 HTTP/1.1 connections. Each phase
included two rounds per route capped at 80,000 replies/s. All 12 samples
qualified. They delivered 79,905–79,953 replies/s with zero failures.

| Route | System CPU per reply, RFS off | RFS on | RFS off after restoration |
| --- | ---: | ---: | ---: |
| Native health | 6.81 µs | 5.38 µs | 4.84 µs |
| Small JSON | 6.21 µs | 6.44 µs | 6.67 µs |

The active phase recorded 615,172 cross-CPU backlog wakeups. Both
untreated phases recorded zero. The control left the receive packet
steering masks in place and restored the global and per-queue flow
tables to their original values before the final phase. With RFS on,
system CPU time per reply fell within the range of the untreated phases
for both routes. It showed no repeatable reduction in this guest.

[Per-round counters and socket counts](rfs-control.json)
