# Tesla P40: the clock controls in stock's 2x domains

Date: 2026-12-22. Stock 580.178.04. Board: Tesla P40 (GP102, `10de:1b38`), VBIOS `86.02.23.00.01`.

Tags: `[O]` stock reply observed on a board. `[D]` bytes of the board's VBIOS image, decoded offline. `[I]` inferred.
No hardware ran for this report, and no function of the stock driver was read for it.

## Sources

| Key | Capture | By |
|---|---|---|
| A | PR #1834, comment 7845282874: P40, `nvidia-smi -q -d CLOCK`, ioctl buffers at P8 and at P0 | greg-a-atkinson |
| B | PR #1834, comment 7809181639: P40, `0x20809001` types 0 and 1 (sent by a preload library), `0x20809064`, `0x20809019` | greg-a-atkinson |
| C | PR #1834, comment 7853776902: Tesla P4 (GP104, `10de:1bb3`), complete buffers | forkymcforkface |
| D | Issue #631, comment 7455051005: P40, `0x2080a026` for virtual P-state `0x400`, decoded values | greg-a-atkinson |

A and C are the word lists in `tests/oracles/gp102-p40-clock-tables.txt` and `tests/oracles/gp104-p4-clock-tables.txt`.
A's `0x2080a0a4` stops at byte 65536 of 67396. C does not state its VBIOS version; the P4 image compared here is
`86.04.8C.00.10`.

## Why the controls change together

NVML reads the row order of `0x20809019` and uses it to find a domain's entry in `0x2080a0a7`, `0x2080a0a8`, `0x2080a0a4` and
`0x2080a0a6` `[I]`. `0x20809064` gives the domain and the percentage for a public clock `[O]`. A 2x domain in one reply and 1x rows
in another give "Not Found" or a wrong clock. This was seen on a GTX 1060 with an earlier head of #1834, which changed
`0x20809064` but not `0x20809019` (comment 7839773981) `[O]`.

## Where each value comes from

| Control | Value | Source | Tag |
|---|---|---|---|
| `0x20809064` | GRAPHICS `0x1000` 50 %, MEMORY `0x10` 100 %, VIDEO `0x8000` 50 % | constant | `[O]` A, B |
| `0x20809001` | ALL `0x002dd030`, PROGRAMMABLE_ONLY `0x0029d010` | constant | `[O]` B; equal to `0x20809019` +0x10 / +0x14 in A and B |
| `0x20809004` | actualFreq and targetFreq of GPC2CLK and SYS2CLK are twice the live clock: 1088000 idle, 3062000 / 2759000 under load | live registers, as before | `[O]` A for the factor |
| | resultFreq repeats the same frequency. This is not what stock answers, see "Known differences" | live registers, as before | `[O]` A |
| `0x20809019` | masks, rows, row order | constant | `[O]` A, B |
| | row +0x1c: first and last clock programming entry (the name is `[I]`) | Clock Domains table, entry bytes 1 and 2 | `[D]` equal to `[O]` A |
| | rows NVDCLK and PWRCLK +0x10: 600 and 540 MHz | Clock Domains table, entry bytes 3 and 4 | `[D]` equal to `[O]` A |
| | 0x38 = 0x3f, and +0x18 = 1 in seven rows | constant from the P40. The P4 has 0x0f and 3. No rule found | `[O]` A, B |
| | the other header and row words | constant | `[O]` A, B |
| `0x2080a060` | `27 101 10e00 4 29d010 0 1010` | constant; `29d010` is the programmable mask | `[O]` A |
| `0x2080a0a7` | minimum, maximum, nominal per domain in P8 and P0 | P-state table 5.0 | `[D]` equal to `[O]` A |
| `0x2080a0a8` | the same; the second value of each pair is 0 for a fixed clock | P-state table 5.0 | `[D]` equal to `[O]` A |
| `0x2080a0a4` | MHz per domain for four virtual P-states | Virtual P-state table 2.0 | `[D]` equal to `[O]` A |
| | words 0x38 and 0x3c: header bytes 9, 10 and 8, 6, 7, 11 | table header | values `[O]`, byte order `[I]` |
| | bytes 65536 to 67395 | zero, as for the other boards. Not in the capture | `[I]` |
| `0x2080a0a6` | two values per domain; word 0 is 0xff when the request sets 0x24 to 1 | Virtual P-state table 2.0 | `[D]` equal to `[O]` A |
| `0x2080a026` | GPC2CLK is twice the GPCCLK value already returned; `0x400` gives 3062000 and MCLK 3615000 | Virtual P-state table 2.0 | `[O]` D for `0x400`; `[I]` for the other virtual P-states |

## Second board

The table rules were also applied to the P4's tables. They give all of capture C's `0x2080a0a4`, `a0a6`, `a0a7` and
`a0a8`, and all of its `0x20809019` except the two constants above. The P4 keeps its present replies, because it has no
capture of `0x20809001` or `0x2080a026`.

## Conditions

The replies change only when the board is `10de:1b38` on GP102, the three tables have the layout described here, every
VBIOS read succeeded, the existing VBIOS clock decode has a result, no factory overclock entry is present (the
captured boards have none), and the clocks that `0x2080a026` uses agree with the virtual P-state rows. Otherwise all
ten controls keep their present replies.

## Known differences from stock

nvdriver already has these differences on other boards. This change does not add them and does not remove them.

- `0x20809004` resultFreq (entry +0x14). At P8 stock gives GPC2CLK 25777 and SYS2CLK 1088437 kHz, and at P0 3066181 and
  2756667 kHz `[O]` A. actualFreq and targetFreq are round numbers in the same replies. nvdriver writes targetFreq there.
  The stock source of the word is not known. It does not change the clocks that `nvidia-smi` prints on a P40:
  `libnvidia-ml.so.580.178.04` uses `targetFreq * percentage` when the architecture is Pascal or later
  (`0x10fc87..0x10fce9`), and `targetFreq * resultFreq / actualFreq` only before Pascal (`0x10fd93..0x10fde7`) `[D]`. The
  captures agree `[O]`: the first rule gives 544 / 544 / 1531 / 1379 MHz for the P40's graphics and video clocks, as
  printed, and the second gives 12 / 544 / 1533 / 1378. A P4 answered resultFreq 0 and printed 455 MHz. NVML also compares
  actualFreq with resultFreq for a throttle reason (`0xdf74f`), and that path is also only before Pascal (`0xe040b`).
- `0x20809004` flags and source for MCLK: stock has 1 and 0x12 at P8, 1 and 1 at P0 `[O]` A. nvdriver returns 5 and 0x0b.

## Not established

- `nvidia-smi` output on a P40 with this change, and the "Clocks" samples section (`0x20809040`, which nvdriver does not
  implement).
- The meaning of `0x20809019` 0x38 and row +0x18, and of `0x2080a060` words 0x04, 0x0c and 0x18.
- `0x20809004` for XBAR2CLK (`0x4000`) and HUB2CLK (`0x10000`): nvdriver returns 0. Stock was not captured.
