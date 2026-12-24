# nvdriver

<img width="2172" height="724" alt="image" src="https://github.com/user-attachments/assets/a8c2c70c-a365-4ad2-a738-7e89e749555e" />

> **Platform:** This is the **Linux** driver repository. For Windows, see **[`nvdriver/nvdriver-windows`](https://github.com/nvdriver/nvdriver-windows)**.

I am taking applications for co-maintainer, if you have been contributing and wish to help maintain this project, please reach out.  eric@quixi.ai

**nvdriver** is a clean-room, open-source Linux kernel driver for NVIDIA GPUs, written in `#![no_std]` Rust. It
builds `nvidia_rs.ko`, a drop-in replacement for NVIDIA's proprietary kernel driver that runs the **unmodified NVIDIA
userspace**: `libcuda.so`, `nvidia-smi`/NVML, NVENC/NVDEC, Vulkan/OpenGL, PyTorch, cuDNN, NCCL and `llama.cpp`.

**Contents:** [What is it about?](#what-is-it-about) · [What works today](#what-works-today) ·
[Build for your GPU](#build-nvdriver-for-your-gpu) · [How to contribute](#how-to-contribute) ·
[Documentation](#documentation) · [Credits](#credits--acknowledgments)

---

## What is it about?

- **One open driver from Maxwell to Rubin.** Maxwell, Pascal and Volta are driven natively in Rust (pre-GSP);
  Turing through Blackwell and Rubin boot NVIDIA's GSP-RM firmware. The Rust core links into a thin Linux C shim; the
  kernel does not need `CONFIG_RUST`.
- **Exact behaviour of the stock driver.** Every RM control, UVM ioctl, page-table format and firmware protocol is
  derived from the released driver (`580.178.04`, plus driver profiles for `615.71.09` and later) and checked
  against it offline (unit tests, binary oracles, QEMU guests). Silicon checks cover the families the
  [matrix](docs/GPU_SUPPORT_MATRIX.md) marks as verified; Hopper, Blackwell 1 and Rubin are verified offline only so
  far. The rules for this are in [AGENTS.md](AGENTS.md) §1.
- **No artificial software locks.** P2P and Dynamic BAR1 on GeForce, unlimited NVENC sessions, ECC toggle without a
  reboot, unprivileged profiling, full compute on mining cards, clock and memory tuning. Full list:
  [docs/FEATURES.md](docs/FEATURES.md). The tuning is not opt-in: `./install.sh` with `AUTOLOAD=1` enables the
  calibrator (`nvdriver-tune.service`) unless you pass `AUTO_TUNE=0`, and on an idle V100 it tries higher memory and
  core clocks, during which a marginal card can panic or reset ([docs/AUTO_TUNE.md](docs/AUTO_TUNE.md)).
- **CUDA, 3D and the Linux desktop.** Compute and UVM, Vulkan/OpenGL, and display output for Wayland/X11 through
  `nvidia_rs_modeset.ko` and `nvidia_rs_drm.ko`, or the stock display modules through a bridge.

---

## What works today

| GPU family | Path | Status ([details](docs/PARITY_AND_UNLOCKS.md)) |
|---|---|---|
| **Volta** (GV100: Tesla V100, Quadro GV100, Titan V) | pre-GSP, native | Tesla V100: live silicon verified against stock (0-diff), head-to-head numbers in [PERFORMANCE.md](docs/PERFORMANCE.md); Quadro GV100 verified on silicon; Titan V not yet tested on silicon |
| **Ada Lovelace** (AD102–AD107: RTX 4060–4090, L4, L40) | GSP-RM | Live silicon verified on RTX 4060; Stage 2 desktop, video and HDMI audio on RTX 4060 |
| **Ampere** (GA100, GA102–GA107) | GSP-RM | Community-verified on silicon (RTX A4500, RTX 3080 Ti desktop) |
| **Turing** (TU102–TU117) | GSP-RM | Community-verified on silicon (RTX 2060, GTX 1650; RTX 2070 on stacked integration branches, not bare `master`) |
| **Blackwell 2** (GB202–GB207: RTX 50, RTX PRO Blackwell) | GSP-RM | Partial hardware coverage |
| **Pascal** (GP100–GP108) | pre-GSP, native | Partial hardware coverage |
| **Maxwell 1 / 2** (GM107/GM108, GM200–GM206) | pre-GSP, native | Partial hardware bring-up |
| **Hopper, Blackwell 1, Rubin** | GSP-RM | Wired and verified offline; no silicon yet |
| **Tegra** (Jetson AGX Xavier) | SoC | Offline HALs; silicon bring-up pending |

- **Per GPU and per feature** (core, CUDA, graphics, display): [docs/GPU_SUPPORT_MATRIX.md](docs/GPU_SUPPORT_MATRIX.md)
- **Performance vs. the proprietary driver:** [docs/PERFORMANCE.md](docs/PERFORMANCE.md)
- **Reports from real installs:** [docs/FIELD_REPORTS.md](docs/FIELD_REPORTS.md)
- **What is still missing:** [Known limitations](#known-limitations--roadmap) and [docs/MILESTONES.md](docs/MILESTONES.md)

> [!WARNING]
> This is a kernel driver under active development. A failed bring-up can hang the machine or leave the GPU
> unusable until a power cycle. Test new hardware in a disposable VFIO VM first
> ([docs/GPU_BRINGUP_GUIDE.md](docs/GPU_BRINGUP_GUIDE.md)).

---

## Build nvdriver for your GPU

The step-by-step guide per distribution (Ubuntu/Debian, Arch/CachyOS, Fedora, NixOS, Secure Boot, upgrades,
rollback) is [docs/INSTALL.md](docs/INSTALL.md). This section shows which pieces your GPU needs.

### 1. Prerequisites

- Linux `x86_64` or `arm64` with the kernel headers (`/lib/modules/$(uname -r)/build`)
- Rust via `rustup` (the repository pins the toolchain and the `x86_64-unknown-none` target; on ARM64 run
  `rustup target add aarch64-unknown-none`)
- The NVIDIA userspace of the driver release you run (`libcuda.so`, `nvidia-smi`, ...)

### 2. What your GPU needs

| Your GPU | Driver path | Firmware | Desktop |
|---|---|---|---|
| Maxwell, Pascal | pre-GSP (native Rust) | pre-GSP firmware packs, extracted by `./install.sh` from the installed stock `580.178.04` package | see the [matrix](docs/GPU_SUPPORT_MATRIX.md) |
| Volta (GV100) | pre-GSP (native Rust) | `gv100.fw`, extracted by hand (below) | Tesla V100: datacenter card, no display; Quadro GV100 / TITAN V: display scaffolding, scanout pending ([matrix](docs/GPU_SUPPORT_MATRIX.md)) |
| Turing, Ampere, Ada, Hopper, Blackwell | GSP-RM | stock `580.178.04` `gsp_*.bin`, copied by `./install.sh` from the installed stock package. **Ada** also needs the four R580 boot files under `nvidia/ad102/` (`bootloader-580.bin`, `booter_load-580.bin`, `booter_unload-580.bin`, `scrubber-580.bin`): when they are missing, `./install.sh` extracts them from the `580.178.04` kernel object and stops if it finds none (set `GSP_RM_OBJECT`, [docs/MODULE_PARAMETERS.md](docs/MODULE_PARAMETERS.md#install--module-options)). A driver profile such as `615.71.09` boots **AD10x only**, but sets the RM interface of the whole module, and needs its own release's firmware ([docs/DRIVER_PROFILES.md](docs/DRIVER_PROFILES.md)) | Stage 1 (modeset bridge) or Stage 2 (standalone) |

`./install.sh` does not download firmware: it extracts or copies it from the stock NVIDIA package on the machine.
Install the matching package first, or put the firmware in place yourself ([docs/INSTALL.md](docs/INSTALL.md)).

### 3. Build and install

```sh
# Build nvidia_rs.ko and the companion modules (nvidia_rs_modeset.ko, nvidia_rs_drm.ko, nvidia_rs_peermem.ko)
make modules
# ARM64 / SBC PCIe boards (RK3588, Ampere Altra, Apple Silicon Linux)
ARCH=arm64 make modules

# Optional: the offline checks of the gate (unit, oracle, QEMU guest and kernel-hygiene checks)
sh tools/validate_all.sh --offline

# Install: firmware, /etc/modprobe.d/nvdriver.conf, udev rules, Secure Boot MOK signing
./install.sh
```

> [!CAUTION]
> The full `tools/validate_all.sh` (without `--offline`) ends with a live step that loads `nvidia_rs.ko` into the
> running kernel. Do not run it on a shared or personal machine ([CONTRIBUTING.md](CONTRIBUTING.md)).
>
> With Secure Boot on, `mokutil --sb-state` must work and a MOK key must be enrolled before `./install.sh`: the
> installer signs the modules only when it sees Secure Boot, but unloads the stock modules either way, and an unsigned
> replacement then fails to load. See [Step 3 of docs/INSTALL.md](docs/INSTALL.md#step-3--check-secure-boot-if-enabled).

The module options (clocks, HBM tuning, P2P, NVENC, hwmon, GSP-RM version) are in
[docs/MODULE_PARAMETERS.md](docs/MODULE_PARAMETERS.md).

### 4. Bridges for the stock modules

`nvidia_rs.ko` has UVM built in and ships its own display modules. The bridges let NVIDIA's **stock** modules run on
top of it instead:

| Bridge | Build | Lets you load |
|---|---|---|
| `nvidia_rs_modeset_bridge.ko` | `make modeset-bridge` | stock `nvidia-modeset.ko` and `nvidia-drm.ko` (Stage 1 desktop, 580 driver) |
| the same, for a driver profile | `make modeset-bridge NV_RS_MODESET_RELEASE=615.71.09` | the stock modules of that release (with `ga10x_gsp_rm=615.71.09`; that release's `nvidia/615.71.09/gsp_ga10x.bin` and `ucodes_ga10x.bin` must be installed by its own driver, [docs/DRIVER_PROFILES.md](docs/DRIVER_PROFILES.md)) |
| `nvidia_rs_uvm_bridge.ko` | `make uvm-bridge` | stock `nvidia-uvm.ko` |

Each build is checked against the stock symbol versions (`tools/check_modeset_symbol_conformance.py`,
`tools/check_uvm_symbol_conformance.py`). Without a target ABI the exact stock symbol/CRC check is skipped when the
installed `nvidia.ko` is not the reference release (`580.178.04`); set `TARGET_STOCK_ABI=580|620|<release>` to make
it mandatory ([docs/KERNEL_COMPAT.md](docs/KERNEL_COMPAT.md)).

### 5. Desktop: Stage 1 and Stage 2

- **Stage 1:** `nvidia_rs.ko` + modeset bridge + the stock `nvidia-modeset.ko`/`nvidia-drm.ko`.
- **Stage 2:** `nvidia_rs.ko` + `nvidia_rs_modeset.ko` + `nvidia_rs_drm.ko`, no stock module at all (580 driver).

`tools/install_desktop_boot.sh` adds GRUB entries for Stage 1 and, on the 580 driver, Stage 2 (a driver profile such
as `615.71.09` gets the Stage 1 entry only). On Ubuntu and Debian it keeps the distribution's entry with the stock
driver as the default (`GRUB_DEFAULT=saved`, the nvidia_rs entries are one-shot through `grub-reboot`), so a failed
boot is one reboot away from a working desktop. Elsewhere it leaves `GRUB_DEFAULT` as it is: check that the default
is the stock entry, and pick it in the GRUB menu after a failed boot if it is not. Either way the stock entry only
helps while the stock modules may load: an earlier `./install.sh` with `AUTOLOAD=1` wrote `/etc/modprobe.d/nvdriver.conf`,
which blacklists them and turns `install nvidia` into `/bin/false`, and `/etc/modules-load.d/nvdriver.conf`, which
loads `nvidia_rs` at boot before the stock driver can claim the GPU. Before relying on the stock entry, rerun
`./install.sh` with `AUTOLOAD=0`, or remove both files and `systemctl disable nvdriver-devnodes.service` (it would
wait for nvidia_rs's control node on every stock boot); on a GV100 set up as below, also remove
`/etc/modprobe.d/nvidia-blacklist.conf`. Then rebuild the initramfs, which may hold copies of them.
`tools/reload_stage1.sh` reloads Stage 1 on a running system from an SSH session.

### Volta (GV100) on bare metal

1. **Extract signed GV100 firmware** from your installed stock `580.178.04` package (auto-detects `/usr/src/nvidia-srv-580.178.04/` and `/usr/src/nvidia-580.178.04/`):
   ```sh
   sudo python3 tools/extract_gv100_firmware.py --out /lib/firmware/nvidia-rs/580.178.04/gv100.fw
   ```
   If the host has a different stock version installed (for example `580.196.07`), fetch the `580.178.04` object first. This unpacks one file from NVIDIA's installer without running or installing it, and verifies its digest:
   ```sh
   sh tools/fetch_580_kernel_object.sh
   sudo python3 tools/extract_gv100_firmware.py --rm-object target/stock-580.178.04/nv-kernel.o_binary --out /lib/firmware/nvidia-rs/580.178.04/gv100.fw
   ```
2. **Keep `nvidia-modprobe` from loading stock `nvidia.ko` over `nvidia_rs`** (plain `blacklist` is bypassed by explicit `modprobe nvidia`; boot clean so stock `nvidia.ko` does not touch the GPU first):
   ```text
   # /etc/modprobe.d/nvidia-blacklist.conf
   install nvidia /bin/false
   install nvidia_uvm /bin/false
   ```
3. **Load `nvidia_rs` with live runtime engines** (for example via `./install.sh` with `MODPROBE_ARGS="pci_target=* runtime_engines=1"`), and run unmodified `nvidia-smi` / CUDA workloads through `tools/rmapi_namespace_launcher.py` (which bind-mounts `/sys/module/nvidia_rs` -> `/sys/module/nvidia` so NVML sees `/sys/module/nvidia/initstate` == `live`).


---

## How to contribute

### 1. Where the project is going

Every GPU goes through the same steps, from the first offline check to a daily desktop. Each step is only taken
when the one before it works on that GPU. (The VFIO runner unbinds the GPU from its host driver and does not rebind it
afterwards; restore the binding yourself before the host uses that GPU again.)

```mermaid
flowchart LR
    A["Offline gate<br/>validate_all.sh --offline<br/><i>no GPU</i>"] --> B["QEMU guest<br/>EDU device<br/><i>no GPU</i>"]
    B --> C["Disposable VFIO VM<br/>run_vfio_guest.py<br/><i>real GPU in an isolated guest</i>"]
    C --> D["Bare-metal bring-up<br/>bringup=0..9 / GSP-RM boot"]
    D --> E["Runtime engines<br/>nvidia-smi, NVML, hwmon"]
    E --> F["CUDA and UVM<br/>parity vs. stock"]
    F --> G["3D<br/>Vulkan / OpenGL"]
    G --> H["Desktop Stage 1<br/>modeset bridge +<br/>stock display modules"]
    H --> I["Desktop Stage 2<br/>nvidia_rs_modeset +<br/>nvidia_rs_drm"]
```

The project milestones group this by architecture ([docs/MILESTONES.md](docs/MILESTONES.md)):

```mermaid
flowchart LR
    M1["M1 Pre-GSP parity<br/>Maxwell, Pascal, Volta"] --> M5
    M2["M2 Turing/Ampere<br/>GSP parity"] --> M5
    M3["M3 Ada parity"] --> M5
    M4["M4 Blackwell 2<br/>bring-up"] --> M5
    M5["M5 Desktop<br/>daily driver"] --> M6["M6 Validation and<br/>release hygiene"]
```

### 2. Ways to help

- **Test on your GPU and report it.** A field report (setup, `dmesg`, results against the stock driver) is the most
  useful thing for a family that is not verified yet. Start in a VFIO VM: [docs/GPU_BRINGUP_GUIDE.md](docs/GPU_BRINGUP_GUIDE.md).
  Existing reports: [docs/FIELD_REPORTS.md](docs/FIELD_REPORTS.md).
- **Pick an open item** of a milestone ([docs/MILESTONES.md](docs/MILESTONES.md)) or an open issue.
- **Send a pull request.** Read [CONTRIBUTING.md](CONTRIBUTING.md) first. In short:
  - derive driver logic from the released driver first, never guess it ([AGENTS.md](AGENTS.md) §1);
  - keep the kernel-object rules: no `memcpy`/`memset`, no SIMD, stack frames `<= 1024` bytes
    (checked by `make modules`);
  - one topic per PR, signed off (`git commit -s`), reviewed by CodeRabbit before merge;
  - never run hardware experiments that can leave a GPU unusable without saying so ([AGENTS.md](AGENTS.md) §2).

### Quadro RTX 4000 Mobile (TU104GLM, 8 GiB), bare-metal hybrid laptop, NixOS 27.05 kernel 7.3.9-xanmod1 (`580.196.07` GSP-RM) — [full report](docs/FIELD-REPORT-quadro-rtx4000-tu104glm-nixos.md)

Bare `master` `f691271c` on a ThinkPad P53 in hybrid mode; the Intel iGPU drives the eDP desktop and
`nvidia_rs.ko` drives the NVIDIA GPU for compute only. Cold GSP-RM `580.196.07` bring-up completes in
`0x4ac` ms with no #1252 `mbox0 = 0xb`; `nvidia-smi`/NVML and hwmon report the GPU, and `cuInit(0)`, vector add,
managed memory, streams, cuBLAS `512x512` SGEMM, pinned copies and `cudaMalloc` up to 6144 MiB pass.
Only `nvidia_rs.ko` is loaded; display/PRIME, NVENC/NVDEC, suspend/resume, clean `rmmod` and the full CUDA
parity suite were not tested.

### RTX 500 Ada Generation Laptop GPU (AD107GLM, 4 GiB), VFIO guests on Ubuntu 24.04, Debian 12 and 13, Fedora 45 and Arch (`580.196.07` GSP-RM) — [full report](docs/FIELD-REPORT-ad107-multi-distro.md)

The same GPU in five distro guests on bare `master` `db694c11`: the module builds and passes `check_kernel_module.py` with gcc 12.2 to 16.2 and kernels 6.1 to 7.3, loads, and `nvidia-smi`, the CUDA parity suite and the quick benchmark pass on all five. The LLM numbers are the same on the four where that step ran (pp512 about 6200 t/s, tg128 105 t/s). Rough edges: `tools/test_kernel_unit.sh` does not compile at that `master` (duplicate `nv_rs_pci_gpu_id` in `tests/kernel-unit/ffi.c`), the cloud images lack the GSP boot firmware, `tools/dev_reload.sh` exits 4 on a fresh install without the udev rule, and on Fedora 45 the `.run` needs `--extract-decompress`. The prebuilt `llama-bench` does not run on Debian 12 (glibc) and needs `openssl3-libs` on Fedora 45.

---

## Documentation

- [docs/INSTALL.md](docs/INSTALL.md): install guide per distribution, Secure Boot, troubleshooting, rollback
- [docs/TURING_GUIDE.md](docs/TURING_GUIDE.md): Turing (TU10x/TU11x) firmware, matching userspace, module options, verification
- [docs/GPU_SUPPORT_MATRIX.md](docs/GPU_SUPPORT_MATRIX.md): support per GPU and feature, results from open PRs, subsystem coverage
- [docs/PARITY_AND_UNLOCKS.md](docs/PARITY_AND_UNLOCKS.md): verification status per architecture, workload digests, unlocked restrictions
- [docs/PERFORMANCE.md](docs/PERFORMANCE.md): benchmarks against the proprietary driver, benchmark tools
- [docs/FIELD_REPORTS.md](docs/FIELD_REPORTS.md): independent installs on real hardware
- [docs/FEATURES.md](docs/FEATURES.md): goals and the full feature and unlock list
- [docs/MODULE_PARAMETERS.md](docs/MODULE_PARAMETERS.md): module options, hwmon telemetry, live clock tuning
- [docs/GPU_BRINGUP_GUIDE.md](docs/GPU_BRINGUP_GUIDE.md): safe bring-up, VFIO VMs, `bringup=0..9` staging
- [docs/MILESTONES.md](docs/MILESTONES.md): milestones per target and their exit criteria
- [docs/DRIVER_PROFILES.md](docs/DRIVER_PROFILES.md): driver profiles for GSP-RM releases after `580`
- [docs/AUTO_TUNE.md](docs/AUTO_TUNE.md): per-GPU calibration with `nvdriver-tune`
- [docs/KERNEL_COMPAT.md](docs/KERNEL_COMPAT.md): kernel compatibility across Linux 5.15–7.3+
- [docs/REPLAY_TESTING.md](docs/REPLAY_TESTING.md): offline replay testing
- [docs/blog-nvidia-artificial-restrictions.md](docs/blog-nvidia-artificial-restrictions.md) and
  [reports/nvidia-580-artificial-restrictions-rea.md](reports/nvidia-580-artificial-restrictions-rea.md): the software locks in NVIDIA's closed driver
- [CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md), [SECURITY.md](SECURITY.md): contributing, project rules, private vulnerability reports
- [HANDOFF.md](HANDOFF.md): engineering log and artifact digests

---

## Repository Layout

```text
.
├── src/
│   ├── common/abi/           # Stable C/Rust ABI definitions (nv_rs_abi)
│   └── nvidia/
│       ├── src/              # Core #![no_std] Rust driver (nv_rs_core): gpu, mmu, fifo, rmapi, uvm
│       └── kernel/           # Linux kernel FFI & live GV100/GSP bring-up (nv_rs_kernel)
├── kernel-open/
│   ├── nvidia/               # Minimal Linux PCI/chardev/DMA/hwmon/dmabuf C shim -> nvidia_rs.ko
│   ├── nvidia-modeset/       # Standalone /dev/nvidia-rs-modeset module -> nvidia_rs_modeset.ko
│   ├── nvidia-drm/           # Standalone Linux DRM GEM/PRIME/KMS module -> nvidia_rs_drm.ko
│   ├── nvidia-peermem/       # Standalone GPUDirect RDMA peermem bridge -> nvidia_rs_peermem.ko
│   ├── uvm_bridge/           # 82-symbol version-aware UVM bridge -> nvidia_rs_uvm_bridge.ko
│   └── modeset_bridge/       # nvidia_get_rm_ops bridge -> nvidia_rs_modeset_bridge.ko
├── docs/                     # Install/bring-up guides, parity tables, assets & write-ups
├── tools/                    # Validation gate, Unicorn binary oracles, VFIO VM harness & parity suites
├── dkms.conf                 # DKMS packaging for automatic rebuilds across kernel upgrades
├── install.sh                # Installer with Secure Boot MOK signing support
└── uninstall.sh              # Reverses install.sh
```

---

## Known Limitations & Roadmap

- **Linux desktop video output:** Native display output (`nvidia_rs_modeset.ko` + `nvidia_rs_drm.ko`) runs a dual-4K@60 Hz GNOME Wayland desktop on GA102 ([#383](https://github.com/nvdriver/nvdriver/pull/383)), and KMS scanout is reported on TU106 on a stacked integration branch that bare `master` does not yet reproduce ([#1422](https://github.com/nvdriver/nvdriver/pull/1422), [field report](docs/FIELD-REPORT-rtx-2070-tu106-580-display-compute.md)) and AD107 ([#1425](https://github.com/nvdriver/nvdriver/issues/1425)). It is not a daily driver yet: there is no output on Pascal ([#1253](https://github.com/nvdriver/nvdriver/issues/1253), [#747](https://github.com/nvdriver/nvdriver/issues/747), [#1449](https://github.com/nvdriver/nvdriver/issues/1449); pre-GSP scanout for Maxwell2 is in [#1426](https://github.com/nvdriver/nvdriver/pull/1426)), RTX 4000 Ada ([#1576](https://github.com/nvdriver/nvdriver/issues/1576)) or one RTX 3070 (`GA104`, `10de:2484`) on bare metal with a single GPU or an iGPU display ([#737](https://github.com/nvdriver/nvdriver/issues/737)).
- **Multi-arch silicon validation:** Physical silicon parity is verified on Tesla V100 (`GV100`), and live bring-up/CUDA is verified on 6× Quadro GV100 32GB (`GV100` `0x1dba`, alongside 2× Tesla V100-PCIE-16GB in an 8-GPU host), 2× RTX 5060 Ti (`GB206`), RTX 4090 (`AD102`), RTX 4060 (`AD107`), RTX 3090 / RTX 3080 Ti / RTX A4500 (`GA102`/`GA102GL`), RTX 3080 Ti Laptop (`GA103`), RTX 3050 / 3050 Ti Laptop (`GA107M`), RTX 2060 (`TU106`), and CMP 100-210 (`GV100` `0x1df4`). Other Maxwell through Rubin dies have HALs and GSP-RM paths verified offline (`119/119` `mock_gv100_diff.py` + `19/19` `oracle_gsp_620.py`) and are going through community hardware bring-up.
- **GV100 open-loop NAFLL auto-boost cap:** PMU VOLT dynamic V/F scaling (up to `1530 MHz`), 5 Hz live power-cap governing, and P8 `300 MHz / 650 mV` idle are active on `master` (`#1196`, `#1216`). Because rigid open-loop `SW_OVERRIDE_NDIV` bypasses GV100 hardware ADC/LUT `di/dt` voltage-droop protection, automatic `v100_p0_gpc_ndiv=511` caps GPC at `1290 MHz` by default (`#1676`) until closed-loop NAFLL ADC/LUT control is wired; higher clocks (`1425–1530 MHz`) remain available per card via explicit `v100_p0_gpc_ndiv` overrides or [`nvdriver-tune`](docs/AUTO_TUNE.md) automatic calibration. On lower-voltage boot rails when `v100_pmu_volt=0` (e.g., Quadro GV100 `duty=0x3b..0x3f`), all four NAFLL domains (`XBAR`/`NVD`/`SYS`/`GPC`) are conservatively derated (`930–1110 MHz`).
- **Discrete PCIe GPUs first (`x86_64` and `arm64`):** `Jetson AGX Xavier (T194 / GV11B)` offline SoC bring-up is wired (`#385`, `#468`, `#469`, `#470`); `Jetson Orin` and `Thor` are not supported yet.

---

## Maintainers

- **Eric Hartford (QuixiAI)** — founder
- **Chris Or**
- **Joshua Dorst**
- **Mike Biggerstaff**
- **Alexandre N**
- **LIghtJUNction**
- **Dino Vitale**

---

## Credits & Acknowledgments

- **[arikamidotnet](https://github.com/arikamidotnet)** & **[FBR-ROM/FBR-RAM-Downloader](https://github.com/FBR-ROM/FBR-RAM-Downloader)** (MIT): Live GV100 / Tesla V100 HBM2 memory-clock unlock (`0x98BC98` multicast HBMPLL coefficient programming, `PMC_BOOT_0` canary, PRI-ring write-only safety window, 16-partition lock + readback verification, and 36-bit hardware DRAM cycle-counter metering), along with the upstream research it credits (`cmpunlocker`, `170tune`, `CMP100-210`).
- **[Zagitta/gpu-unlock](https://github.com/Zagitta/gpu-unlock)** & **[JustAResearcher/gpu-unlock-ada](https://github.com/JustAResearcher/gpu-unlock-ada)**: Ada Lovelace (`AD10x`) pre-GSP SM Speed-Select (`SS0`/`SS1`) FP32-accumulate Tensor Core unlock research.
- **[Cinderella-Man/geforce-dynbar1-p2p](https://github.com/Cinderella-Man/geforce-dynbar1-p2p)** & **[tinygrad/open-gpu-kernel-modules](https://github.com/tinygrad/open-gpu-kernel-modules)**: Consumer GeForce Dynamic BAR1 P2P (`RMDynBar1P2PEnable`) & P2P unlock research.
- **[us4us/nvidia-open-gpu-kernel-modules](https://github.com/us4us/nvidia-open-gpu-kernel-modules)** & **[scottjg/nvidia-armsbc](https://github.com/scottjg/nvidia-armsbc)**: Mainline Linux `dma-buf` / P2PDMA export and non-coherent ARM64 SBC PCIe support inspiration.

- **[NVIDIA open-gpu-kernel-modules](https://github.com/NVIDIA/open-gpu-kernel-modules)** (MIT/GPLv2): the open kernel-module sources of each release, the reference for the interfaces and behaviour `nvdriver` matches.
- **All contributors:** [github.com/nvdriver/nvdriver/graphs/contributors](https://github.com/nvdriver/nvdriver/graphs/contributors), and everyone who sent a field report.

---

## Star History

<a href="https://www.star-history.com/#nvdriver/nvdriver&Date">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=nvdriver/nvdriver&type=Date&theme=dark" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=nvdriver/nvdriver&type=Date" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=nvdriver/nvdriver&type=Date" />
 </picture>
</a>
