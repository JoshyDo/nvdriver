# Tesla P40 (GP102GL) running Qwen4-35B and NemoChonk-95B against stock 580.178.04

On 2026-12-29 one bare-metal Tesla P40 (`10de:1b38`, GP102GL, 24 GiB GDDR5) ran
the same LLM workloads first on the `nvdriver` `v3.6.8` development test build
and then on NVIDIA `580.178.04` on the same machine and userspace. These are
historical physical-card measurements from a development test build; the archive
does not record the exact `nvdriver` commit SHA, inference engine revision, or
model file digests. They do not establish full parity or Boost 3.0 clock support
on current `master`.

## Setup

- GP102GL (`10de:1b38`), Tesla P40 24 GiB GDDR5, PCIe Gen3 x16, ECC off.
- Bare metal, Threadripper 1920X, 64 GiB DDR4-2666, openSUSE, kernel `7.3.6-2-default`.
  Both runs used `580.178.04` userspace.
- **Qwen4-35B-A3B** with MTP drafting, int8 KV cache, 131,072 context: six decode
  prompts (`temperature` 0.0 / 0.7 / 0.8) and three prefill prompts (4K / 16K / 32K).
- **NemoChonk-95B Compact** with DMTP-5 drafting (`temperature=0.7`, `top_p=0.9`,
  `top_k=40`, `seed=42`), one 160-token reply per driver.

## Speed

Each figure is a single run (nvdriver first, stock second).

| Workload | nvdriver `v3.6.8` (tok/s) | Stock `580.178.04` [O] (tok/s) | Delta | Output match |
|---|---:|---:|---:|---|
| Qwen4 decode: code (`temp=0.0`) | 76.77 | 77.48 | -0.9% | identical (`token_ids_sha`) |
| Qwen4 decode: math (`temp=0.0`) | 79.44 | 79.83 | -0.5% | identical (`token_ids_sha`) |
| Qwen4 decode: tech (`temp=0.7`) | 70.18 | 70.72 | -0.8% | identical (`token_ids_sha`) |
| Qwen4 decode: code (`temp=0.7`) | 81.53 | 81.53 | 0.0% | identical (`token_ids_sha`) |
| Qwen4 decode: reasoning (`temp=0.7`) | 75.20 | 75.25 | -0.1% | identical (`token_ids_sha`) |
| Qwen4 decode: story (`temp=0.8`) | 69.90 | 70.36 | -0.7% | identical (`token_ids_sha`) |
| Qwen4 prefill: 4K prompt | 917.48 | 922.07 | -0.5% | found passphrase (no `token_ids_sha`) |
| Qwen4 prefill: 16K prompt | 909.41 | 923.56 | -1.5% | found passphrase (no `token_ids_sha`) |
| Qwen4 prefill: 32K prompt | 880.27 | 894.62 | -1.6% | found passphrase (no `token_ids_sha`) |
| NemoChonk 95B decode (160 tok, `temp=0.7`) | 37.71 | 37.40 | +0.8% | differs (draft non-deterministic) |

- All six Qwen4 decode runs produced identical `token_ids_sha` on both drivers,
  and all three prefill runs retrieved the embedded passphrase (`summary.json`
  does not record `token_ids_sha` for the prefill cases); throughput was within
  0.0–0.9% on decode and 0.5–1.6% on prefill.
- NemoChonk 95B is a single 160-token run per driver and its drafted outputs also
  vary between repeated runs on the same driver, so 37.71 vs. 37.40 tok/s should
  be read as level rather than a win.

## Power and Clocks

- **Peak under prompts (250 W board limit):** 254 W peak (1 reading > 250 W) on
  nvdriver `v3.6.8`; 261 W peak (7 readings > 250 W) on stock `580.178.04`.
- **Model loaded, idle:** stock held 51 W for 11 s after the 95B reply, then
  lowered core clock from 1531 to 1303 MHz and settled around 46.6–48 W (memory
  at 3615 MHz). nvdriver stayed at 1531 MHz core / 3615 MHz memory and 51–52 W.
- **Card empty, idle:** nvdriver settled at **15.77 W** average (`15.74–15.84 W`
  across 15 samples in `empty_idle_after`, core 139–531 MHz, memory 405 MHz).
  On stock, polling the unused card with `nvidia-smi` read ~43.5–44.3 W at
  3615 MHz memory, while during the void run below (where the companion GPU kept
  the driver open), the idle P40 averaged **10.7 W** (`9.3–14.2 W` across 61
  samples). Polling waking the otherwise-unused card is the likely explanation
  for the ~44 W readings, though this was not tested separately.

## Caveats and Exclusions

- The first stock NemoChonk-95B run (`runs/bench-stock-p40`) mistakenly targeted
  the companion GTX 1080 Ti and is void; the table uses the clean P40 rerun in
  `runs/bench-stock-p40-rerun`.
- The archive does not identify the exact `nvdriver` commit SHA, inference
  engine revision, or model file digests.
- Fixed driver order (nvdriver first, stock second) and one run per prompt;
  ~1% deltas are within normal run-to-run variance.
- Power figures are self-reported by each driver (hwmon on nvdriver, `nvidia-smi`
  on stock) with no wall-socket power meter.
- The Tesla P40 is headless; display and graphics paths were not tested.

## Evidence

- [Run summary and methodology](https://github.com/randomchaos7800-hub/inference-research/blob/7a55b3355030eb9d695e3b56d5e2d0044a9b23be/pascal-p40-1080ti/p40-stock-vs-nvdriver-v368-20261229/README.md)
- [nvdriver `v3.6.8` summary JSON](https://github.com/randomchaos7800-hub/inference-research/blob/7a55b3355030eb9d695e3b56d5e2d0044a9b23be/pascal-p40-1080ti/p40-stock-vs-nvdriver-v368-20261229/runs/bench-ours-p40/summary.json)
- [Stock `580.178.04` Qwen4 summary JSON](https://github.com/randomchaos7800-hub/inference-research/blob/7a55b3355030eb9d695e3b56d5e2d0044a9b23be/pascal-p40-1080ti/p40-stock-vs-nvdriver-v368-20261229/runs/bench-stock-p40/summary.json) and [stock 95B rerun summary JSON](https://github.com/randomchaos7800-hub/inference-research/blob/7a55b3355030eb9d695e3b56d5e2d0044a9b23be/pascal-p40-1080ti/p40-stock-vs-nvdriver-v368-20261229/runs/bench-stock-p40-rerun/summary.json)
- [Benchmark harness](https://github.com/randomchaos7800-hub/inference-research/blob/7a55b3355030eb9d695e3b56d5e2d0044a9b23be/pascal-p40-1080ti/p40-stock-vs-nvdriver-v368-20261229/harness/bench_rerun_uuid.py)

All numbers were verified against the archived `summary.json` files and scanned
for hostnames, usernames, local paths, GPU UUIDs, serial numbers, and network
addresses. None are included. No new hardware run was performed.
