#!/usr/bin/env python3
"""Unicorn binary oracle for 10 stock 580.178.04 helpers in rc_recovery.rs.

Executes original `nv-kernel.o_binary` machine code under Unicorn (read-only)
with HAL/vtable slots and external helper calls stubbed, verifying return
values, struct mutations, and unified ordered event traces. `_nv041774rm` runs
natively both standalone and when called by `_nv057791rm`. Does not read,
compile, or execute any Rust source code, and touches no hardware.

Covered symbols (all 10 stock `_nv*rm` symbols referenced in `rc_recovery.rs`):
  - _nv041838rm (0x6e0d80,   57 B): MIG active check (gpu+0x92d, 0x1fc8, 0x3eb0, 0x3eb8)
  - _nv041774rm (0x6e83b0,  170 B): KMIGMGR partition lookup by swizzle ID (0x48-byte copy)
  - _nv058615rm (0xa30250,  135 B): RC watchdog status query (0x20802209)
  - _nv042163rm (0xa2d850,  695 B): KernelRc watchdog refcount/flags state machine
  - _nv057411rm (0x102f70, 1119 B): PCIe AER / BIF counter dispatch (0x20801813)
  - _nv041422rm (0x721570,  485 B): GSP-RISCV fatal containment handler (Xid 94)
  - _nv036978rm (0x78f200,  446 B): ECC row-remapper event handler (Xid 63)
  - _nv037111rm (0x78b080, 1123 B): ECC row-remapper table check (0x1a/0x3f/0x40, Xid 64)
  - _nv057791rm (0x6f0750,  920 B): MIG compute-instance profile query (calls _nv041774rm)
  - _nv057844rm (0x5ce970,  543 B): 0x20800aa2 cached/GSP RPC record repack (0x1c -> 0x18 B)

Deferred: none (all 10 symbols are <= 1,123 B with no `.cold` companions).

Every check runs identically under `python3`, `python3 -O`, and `python3 -OO`
(no bare `assert`).
"""
from __future__ import annotations

import argparse
import bisect
import struct
import sys
from pathlib import Path
from typing import Callable

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from _binary_path import REFERENCE_580_SHA256, resolve_580_binary, verify_580_binary  # noqa: E402

TEXT, RODATA, DATA, STACK, STOP, STUBS = (
    0x10000000, 0x20000000, 0x30000000, 0x40000000, 0x50000000, 0x70000000,
)
# Non-overlapping object fixture ranges sized for each object's max accessed offset.
_FIXTURE_SIZES = (
    0x5000,  # GPU (max offset 0x4298 + 8)
    0x1000, 0x1000,  # SUBDEV, SUB_PARENT
    0x4000, 0x4000,  # KMIGMGR, KMIGMGR2 (max offset 0x3eb8 + 8)
    0x1000, 0x1000, 0x1000, 0x1000, 0x1000, 0x1000,  # MIG_STATIC..BIF
    0x5E000,  # OBJ (max offset 0x5d114 + 1)
    *(0x1000,) * 16,  # OBJ_R14..CACHED_BLOB
)
_FIXTURE_BASES: list[int] = []
_cursor = DATA
for _sz in _FIXTURE_SIZES:
    _FIXTURE_BASES.append(_cursor)
    _cursor += _sz
(
    GPU, SUBDEV, SUB_PARENT, KMIGMGR, KMIGMGR2, MIG_STATIC, MIG_TBL, MIG_CI_TBL,
    KRC, LOCK_OBJ, BIF, OBJ, OBJ_R14, OBJ_R15, FB, BUCKET, NODE0,
    TOTAL_BUF, OUTBUF, PARAM, REQ, EXTRA_STR, SUB_140, SUB_140_48,
    SUB_140_VT, GI_DESC, CACHED_SRC, CACHED_BLOB,
) = _FIXTURE_BASES
DATA_MAP_SIZE, STACK_MAP_SIZE = _cursor - DATA, 0x20000
INDIRECT_RAX = STUBS
STUB_NAMES = (
    "BIF_3D0", "R14_5F8", "R14_600", "OBJ_850", "GPU_4E0", "GPU_1A0", "GPU_1C8",
    "FB_2D0", "FB_2E8", "FB_5B8", "OBJ_528", "OBJ_530", "OBJ_3B8", "OBJ_518", "RPC_4298",
)
STUB_ADDRS = {name: STUBS + 0x20 + 0x10 * i for i, name in enumerate(STUB_NAMES)}

EXPECTED_SYMBOLS = {
    "_nv041838rm": (0x6E0D80, 57), "_nv041774rm": (0x6E83B0, 170),
    "_nv058615rm": (0xA30250, 135), "_nv042163rm": (0xA2D850, 695),
    "_nv057411rm": (0x102F70, 1119), "_nv041422rm": (0x721570, 485),
    "_nv036978rm": (0x78F200, 446), "_nv037111rm": (0x78B080, 1123),
    "_nv057791rm": (0x6F0750, 920), "_nv057844rm": (0x5CE970, 543),
}
ROOTS = tuple(EXPECTED_SYMBOLS.keys())
HOOKED_SYMS = (
    "_nv005245rm", "_nv029329rm", "_nv030927rm", "_nv031021rm", "_nv037047rm",
    "_nv037289rm", "_nv041410rm", "_nv041715rm", "_nv041776rm", "_nv041790rm",
    "_nv042693rm", "_nv042701rm", "_nv043255rm", "_nv046745rm", "_nv046747rm",
    "_nv046751rm", "_nv046752rm", "_nv046764rm", "_nv047868rm", "_nv047869rm",
    "_nv049086rm", "_nv052695rm", "_nv052705rm", "_nv054113rm", "_nv054248rm",
    "_nv054321rm",
)
ALLOWED_DATA_SYMS = ("_nv003109rm",)
# Exact anonymous STT_SECTION .rodata destinations (offset -> byte span) permitted per root function.
ALLOWED_ANON_RODATA_DESTS: dict[str, dict[int, int]] = {
    "_nv042163rm": {
        0x4D50718: 5,  # 5-byte op-action table (op - 0xa in 0..=4)
        0x4D5071D: 5,
        0x4D50722: 5,
    },
    "_nv041422rm": {
        0x4CF3500: 41,  # "GSP-RISCV instance 0 unknown fatal error\0"
        0x4CF3530: 49,  # "GSP-RISCV instance 0 %s fatal error (mask: 0x%x)\0"
    },
    "_nv036978rm": {
        0x4D38458: 79,  # "Row Remapper: New row (0x%016llx) marked for remapping..."
    },
    "_nv037111rm": {
        0x4D34810: 132,  # "Row Remapper: (0x%016llx) - Attempting to remap a row that is already pending..."
        0x4D34898: 69,   # "Row Remapper Error: (0x%016llx) - Attempting to remap a reserved row\0"
        0x4D348E0: 101,  # "Row Remapper Error: Unable to remap row - No available reserved rows..."
    },
}
# Distinct 64-bit sentinels with nonzero upper halves (bit 63 set) for RBX, R12..R15.
CALLEE_SAVED_SENTINELS = (
    0xA5A51111_B6B60001,
    0xB4B42222_C7C70002,
    0xC3C33333_D8D80003,
    0xD2D24444_E9E90004,
    0xE1E15555_FAFA0005,
)
STATUS_OK, STATUS_INSUFF, STATUS_INVALID_ARG, STATUS_NOT_READY = 0x00, 0x1A, 0x1F, 0x2F
STATUS_INVALID_DATA, STATUS_BUSY, STATUS_INVALID_STATE = 0x3D, 0x3F, 0x40
STATUS_NOT_SUPPORTED, STATUS_NOT_FOUND, STATUS_STATE_IN_USE = 0x56, 0x57, 0x63
R_X86_64_PC32, R_X86_64_PLT32, R_X86_64_32S = 2, 4, 11


def pop_seq(state: dict[str, object], key: str) -> int:
    seq = state.get(key)
    if not isinstance(seq, list) or not seq:
        raise RuntimeError(f"mock sequence {key!r} exhausted or missing")
    return int(seq.pop(0))


def _has_xid_or_notify_bd(trace: list[tuple]) -> bool:
    return any(t[0] == "xid" or t == ("notify", 0xBD) for t in trace)


def _has_xid_64_and_notify_bd(trace: list[tuple]) -> bool:
    xids = [i for i, t in enumerate(trace) if t[0] == "xid"]
    notifies = [i for i, t in enumerate(trace) if t == ("notify", 0xBD)]
    return (
        len(xids) == 1
        and trace[xids[0]][1] == 0x40
        and len(notifies) == 1
        and xids[0] < notifies[0]
    )


def _validate_indirect_thunk_reloc(
    caller: str,
    rel_off: int,
    opcode: int | None,
    kind: int,
    addend: int,
) -> int:
    if opcode not in (0xE8, 0xE9):
        raise RuntimeError(
            f"unexpected opcode {opcode!r} on __x86_indirect_thunk_rax from {caller}+0x{rel_off:x}"
        )
    if kind not in (R_X86_64_PC32, R_X86_64_PLT32):
        raise RuntimeError(
            f"unexpected kind {kind} on __x86_indirect_thunk_rax from {caller}+0x{rel_off:x}"
        )
    if addend != -4:
        raise RuntimeError(
            f"unexpected addend {addend:#x} on __x86_indirect_thunk_rax from {caller}+0x{rel_off:x}"
        )
    resolved = INDIRECT_RAX + addend + 4
    if resolved != INDIRECT_RAX:
        raise RuntimeError(
            f"__x86_indirect_thunk_rax resolved to {resolved:#x} instead of {INDIRECT_RAX:#x} "
            f"from {caller}+0x{rel_off:x}"
        )
    return INDIRECT_RAX


def _validate_rodata_reloc(
    caller: str,
    rel_off: int,
    target_name: str,
    target_type: str,
    sym_val: int,
    addend: int,
    kind: int,
    rodata_len: int,
) -> int:
    dest = sym_val + addend
    if not (0 <= dest < rodata_len):
        raise RuntimeError(
            f"out-of-bounds .rodata reloc ({target_name!r}+{addend:#x}) from {caller}+0x{rel_off:x}: {dest:#x}"
        )
    if target_name:
        if target_name not in ALLOWED_DATA_SYMS:
            raise RuntimeError(f"unexpected .rodata reloc {target_name!r} from {caller}+0x{rel_off:x}")
        if kind != R_X86_64_32S:
            raise RuntimeError(
                f"unexpected non-32S kind {kind} on .rodata symbol {target_name!r} from {caller}+0x{rel_off:x}"
            )
        if addend != 0:
            raise RuntimeError(
                f"unexpected non-zero addend {addend:#x} on .rodata symbol {target_name!r} from {caller}+0x{rel_off:x}"
            )
        return sym_val
    span = ALLOWED_ANON_RODATA_DESTS.get(caller, {}).get(dest)
    if target_type != "STT_SECTION" or kind != R_X86_64_32S or span is None or dest + span > rodata_len:
        raise RuntimeError(
            f"unexpected anonymous .rodata reloc (type={target_type}, kind={kind}, dest={dest:#x}) "
            f"from {caller}+0x{rel_off:x}"
        )
    return sym_val


def _pending_nodes(state: dict[str, object]) -> list[int]:
    nodes = state.get("pending_nodes")
    if not isinstance(nodes, list):
        raise RuntimeError("pending_nodes missing")
    return nodes


class RcRecoveryOracle:
    def __init__(self, binary_path: Path) -> None:
        from elftools.elf.elffile import ELFFile
        from unicorn import (
            UC_ARCH_X86, UC_ERR_WRITE_PROT, UC_HOOK_CODE, UC_HOOK_MEM_UNMAPPED,
            UC_MODE_64, UC_PROT_EXEC, UC_PROT_READ, UC_PROT_WRITE, Uc, UcError,
        )
        from unicorn.x86_const import (
            UC_X86_REG_R8, UC_X86_REG_R9, UC_X86_REG_R12, UC_X86_REG_R13, UC_X86_REG_R14,
            UC_X86_REG_R15, UC_X86_REG_RAX, UC_X86_REG_RBP, UC_X86_REG_RBX, UC_X86_REG_RCX,
            UC_X86_REG_RDI, UC_X86_REG_RDX, UC_X86_REG_RIP, UC_X86_REG_RSI, UC_X86_REG_RSP,
        )

        self._rax, self._rbp, self._rsp, self._rip = (
            UC_X86_REG_RAX, UC_X86_REG_RBP, UC_X86_REG_RSP, UC_X86_REG_RIP,
        )
        self._saved_regs = (
            UC_X86_REG_RBX, UC_X86_REG_R12, UC_X86_REG_R13, UC_X86_REG_R14, UC_X86_REG_R15,
        )
        self.arg_regs = (
            UC_X86_REG_RDI, UC_X86_REG_RSI, UC_X86_REG_RDX, UC_X86_REG_RCX, UC_X86_REG_R8, UC_X86_REG_R9,
        )
        self._uc_err = UcError
        self._uc_err_write_prot = UC_ERR_WRITE_PROT
        self._uc_prot_rx = UC_PROT_READ | UC_PROT_EXEC
        self.checks = 0
        self.trace: list[tuple] = []
        self.state: dict[str, object] = {}
        self.entry_counts: dict[str, int] = {name: 0 for name in ROOTS}
        self.unmapped: list[str] = []
        self._call_rsp = 0

        if not set(ROOTS).isdisjoint(HOOKED_SYMS):
            raise RuntimeError("ROOTS must be disjoint from HOOKED_SYMS")

        with binary_path.open("rb") as stream:
            elf = ELFFile(stream)
            symtab = elf.get_section_by_name(".symtab")
            text_sec = elf.get_section_by_name(".text")
            rodata_sec = elf.get_section_by_name(".rodata")
            rela_sec = elf.get_section_by_name(".rela.text")
            if None in (symtab, text_sec, rodata_sec, rela_sec):
                raise RuntimeError("missing required ELF section (.symtab/.text/.rodata/.rela.text)")
            all_syms = list(symtab.iter_symbols())
            text = bytearray(text_sec.data())
            rodata = rodata_sec.data()
            text_idx = elf.get_section_index(".text")
            rodata_idx = elf.get_section_index(".rodata")
            relas = sorted(
                (r["r_offset"], r["r_info_type"], r["r_info_sym"], r["r_addend"])
                for r in rela_sec.iter_relocations()
            )

        grouped: dict[str, list] = {}
        entries: dict[int, str] = {}
        for sym in all_syms:
            if sym.name:
                grouped.setdefault(sym.name, []).append(sym)
                if sym["st_shndx"] == text_idx and sym["st_size"]:
                    val = sym["st_value"]
                    if val in entries and entries[val] != sym.name:
                        raise RuntimeError(f"duplicate .text entry at {val:#x}: {entries[val]!r} vs {sym.name!r}")
                    entries[val] = sym.name

        self.by_name: dict[str, object] = {}
        for sec_name, sec_idx, names in (
            (".text", text_idx, ROOTS + HOOKED_SYMS),
            (".rodata", rodata_idx, ALLOWED_DATA_SYMS),
        ):
            for name in names:
                matches = grouped.get(name, [])
                if len(matches) != 1 or matches[0]["st_shndx"] != sec_idx:
                    raise RuntimeError(f"expected unique {sec_name} symbol {name}, found {len(matches)}")
                self.by_name[name] = matches[0]
        for name, (exp_off, exp_size) in EXPECTED_SYMBOLS.items():
            sym = self.by_name[name]
            if (sym["st_value"], sym["st_size"]) != (exp_off, exp_size):
                raise RuntimeError(f"{name} mismatch: ({sym['st_value']:#x}, {sym['st_size']})")

        rela_offs = [r[0] for r in relas]
        patched = 0
        for name in ROOTS:
            sym = self.by_name[name]
            start, size = sym["st_value"], sym["st_size"]
            lo, hi = bisect.bisect_left(rela_offs, start), bisect.bisect_left(rela_offs, start + size)
            for off, kind, sym_idx, addend in relas[lo:hi]:
                if not (start <= off and off + 4 <= start + size):
                    raise RuntimeError(f"reloc out of bounds in {name}: {off:#x}")
                target = all_syms[sym_idx]
                sh = target["st_shndx"]
                if target.name == "__x86_indirect_thunk_rax":
                    addr = _validate_indirect_thunk_reloc(
                        name, off - start, text[off - 1] if off > start else None, kind, addend,
                    )
                elif sh == rodata_idx:
                    ro_val = _validate_rodata_reloc(
                        name, off - start, target.name, target["st_info"]["type"],
                        target["st_value"], addend, kind, len(rodata),
                    )
                    addr = RODATA + ro_val
                elif sh == text_idx:
                    addr = TEXT + target["st_value"]
                    if kind in (R_X86_64_PC32, R_X86_64_PLT32) and off > start and text[off - 1] in (0xE8, 0xE9):
                        callee = entries.get(target["st_value"] + addend + 4)
                        if callee is None or callee not in HOOKED_SYMS + ROOTS:
                            raise RuntimeError(f"unexpected callee {callee!r} from {name}+0x{off - start:x}")
                    else:
                        raise RuntimeError(f"unexpected .text reloc {target.name!r} from {name}+0x{off - start:x}")
                else:
                    raise RuntimeError(f"unsupported reloc section {sh!r} ({target.name!r}) in {name}+0x{off - start:x}")
                value = addr + addend - (TEXT + off if kind in (R_X86_64_PC32, R_X86_64_PLT32) else 0)
                if kind not in (R_X86_64_PC32, R_X86_64_PLT32, R_X86_64_32S) or not (-(1 << 31) <= value < (1 << 31)):
                    raise RuntimeError(f"bad reloc (kind={kind}, val={value:#x}) in {name}+0x{off - start:x}")
                struct.pack_into("<i", text, off, value)
                patched += 1
        if patched == 0:
            raise RuntimeError("no relocations were patched")

        text_map_size = (len(text) + 4095) & ~4095
        rodata_map_size = (len(rodata) + 4095) & ~4095
        rx_prot = UC_PROT_READ | UC_PROT_EXEC
        rw_prot = UC_PROT_READ | UC_PROT_WRITE
        self.uc = Uc(UC_ARCH_X86, UC_MODE_64)
        self.uc.mem_map(TEXT, text_map_size, rw_prot)
        self.uc.mem_map(RODATA, rodata_map_size, rw_prot)
        self.uc.mem_map(DATA, DATA_MAP_SIZE, rw_prot)
        self.uc.mem_map(STACK, STACK_MAP_SIZE, rw_prot)
        self.uc.mem_map(STOP, 0x1000, rx_prot)
        self.uc.mem_map(STUBS, 0x1000, rx_prot)
        self.uc.mem_write(TEXT, bytes(text))
        self.uc.mem_write(RODATA, rodata)
        self.uc.mem_protect(TEXT, text_map_size, rx_prot)
        self.uc.mem_protect(RODATA, rodata_map_size, UC_PROT_READ)
        self._writable_regions = (
            (DATA, DATA + DATA_MAP_SIZE),
            (STACK, STACK + STACK_MAP_SIZE),
        )
        self._readable_regions = (
            (TEXT, TEXT + text_map_size),
            (RODATA, RODATA + rodata_map_size),
            (DATA, DATA + DATA_MAP_SIZE),
            (STACK, STACK + STACK_MAP_SIZE),
        )
        self.uc.hook_add(
            UC_HOOK_CODE,
            lambda e, _a, _s, _u: e.reg_write(self._rip, e.reg_read(self._rax)),
            begin=INDIRECT_RAX, end=INDIRECT_RAX,
        )
        for name in ROOTS:
            entry = TEXT + self.by_name[name]["st_value"]
            self.uc.hook_add(UC_HOOK_CODE, self._make_entry_hook(name), begin=entry, end=entry)
        for name in HOOKED_SYMS:
            entry = TEXT + self.by_name[name]["st_value"]
            self.uc.hook_add(UC_HOOK_CODE, self._make_hook(name), begin=entry, end=entry)
        for name, addr in STUB_ADDRS.items():
            self.uc.hook_add(UC_HOOK_CODE, self._make_hook(name), begin=addr, end=addr)
        self.uc.hook_add(UC_HOOK_MEM_UNMAPPED, self._on_unmapped)

    def _on_unmapped(self, emu, access: int, addr: int, size: int, _val: int, _u) -> bool:
        self.unmapped.append(f"access={access} addr={addr:#x} size={size}")
        emu.emu_stop()
        return False

    def _make_entry_hook(self, name: str) -> Callable:
        def hook(_e, _a, _s, _u) -> None:
            self.entry_counts[name] += 1
        return hook

    def _leave(self, emu, value: int = 0) -> None:
        rsp = emu.reg_read(self._rsp)
        ret = struct.unpack("<Q", self._read_bytes(rsp, 8))[0]
        emu.reg_write(self._rsp, rsp + 8)
        emu.reg_write(self._rax, value & 0xFFFFFFFFFFFFFFFF)
        emu.reg_write(self._rip, ret)

    def _cstr(self, addr: int) -> str:
        if addr == 0:
            return "<NULL>"
        span = next((hi - addr for lo, hi in self._readable_regions if lo <= addr < hi), None)
        if span is None:
            raise RuntimeError(f"non-readable cstr address {addr:#x}")
        raw = bytes(self.uc.mem_read(addr, min(128, span)))
        end = raw.find(b"\x00")
        return raw[:end if end != -1 else len(raw)].decode("ascii", errors="replace")

    def _write_dwords(self, pairs: tuple[tuple[int, int], ...]) -> None:
        for p, _ in pairs:
            self._require_range(p, 4, self._writable_regions, "writable")
        for p, v in pairs:
            self.wd(p, v)

    def _snapshot_readable(self, addr: int, max_len: int) -> bytes | None:
        span = next((hi - addr for lo, hi in self._readable_regions if lo <= addr < hi), None)
        if span is None:
            return None
        return bytes(self.uc.mem_read(addr, min(max_len, span)))

    def _require_range(
        self, addr: int, size: int, regions: tuple[tuple[int, int], ...], label: str,
    ) -> None:
        if size < 0 or not any(lo <= addr < hi and addr + size <= hi for lo, hi in regions):
            raise RuntimeError(f"non-{label} memory range [{addr:#x}, {addr + size:#x})")

    def _dispatch(self, name: str, emu, a: list[int], rsp: int) -> int:
        st = self.state
        if name == "_nv052705rm":
            n = a[2] & 0xFFFFFFFF
            if a[0] == 0 or n > 0x400:
                raise RuntimeError(f"bad memset({a[0]:#x}, {a[1]:#x}, {n:#x})")
            self._require_range(a[0], n, self._writable_regions, "writable")
            if n:
                emu.mem_write(a[0], bytes([a[1] & 0xFF]) * n)
            self.trace.append(("memset", a[0], a[1] & 0xFF, n))
            return a[0]
        if name == "_nv052695rm":
            dst_len, src_len = a[1] & 0xFFFFFFFF, a[3] & 0xFFFFFFFF
            if a[0] == 0 or a[2] == 0 or src_len > dst_len or src_len > 0x400:
                raise RuntimeError(f"bad memcpy({a[0]:#x}, {dst_len}, {a[2]:#x}, {src_len})")
            self._require_range(a[0], src_len, self._writable_regions, "writable")
            self._require_range(a[2], src_len, self._readable_regions, "readable")
            if src_len:
                emu.mem_write(a[0], bytes(emu.mem_read(a[2], src_len)))
            self.trace.append(("memcpy", a[0], src_len))
            return a[0]
        if name == "_nv049086rm":
            self.trace.append(("nv049086", a[0], a[1] & 0xFFFFFFFF))
            return int(st.get("lock_ptr", LOCK_OBJ))
        if name == "_nv005245rm":
            self.trace.append(("nv005245", a[0], a[1]))
            return int(st.get("owner_ptr", LOCK_OBJ))
        if name == "_nv030927rm":
            self.trace.append(("gpu_active", a[0]))
            return int(st.get("gpu_active", 0))
        if name == "_nv029329rm":
            self.trace.append(("nv029329", a[0], a[1] & 0xFFFFFFFF))
            return int(st.get("r15_ptr", OBJ_R15))
        if name == "_nv043255rm":
            self.trace.append(("nv043255", a[0], a[1] & 0xFFFFFFFF))
            return int(st.get("bucket_ptr", BUCKET))
        if name == "_nv042693rm":
            nodes = _pending_nodes(st)
            self.trace.append(("list_head", a[0]))
            return nodes[0] if nodes else 0
        if name == "_nv042701rm":
            nodes = _pending_nodes(st)
            idx = nodes.index(a[1])
            return nodes[idx + 1] if idx + 1 < len(nodes) else 0
        if name == "_nv054321rm":
            self.trace.append(("nv054321", a[0]))
            return int(st.get("use_alt_col", 0))
        if name == "_nv037289rm":
            entry = self._read_bytes(a[2], 0x22)
            self.trace.append(("nv037289", struct.unpack_from("<IIIQ4xQBB", entry, 0)))
            return int(st.get("nv037289_ret", 0))
        if name == "_nv037047rm":
            self.trace.append(("nv037047", a[0], a[1]))
            return int(st.get("nv037047_ret", 0))
        if name == "_nv031021rm":
            self.trace.append(("notify", a[1] & 0xFFFFFFFF))
            return 0
        if name == "_nv041410rm":
            self.trace.append(("nv041410", a[1], a[2] & 0xFFFFFFFF, a[3] & 0xFFFFFFFF))
            return 0
        if name == "_nv041776rm":
            ret = int(st.get("nv041776_ret", STATUS_NOT_FOUND))
            if ret == 0:
                self.wq(a[3], GI_DESC)
            self.trace.append(("nv041776", a[2]))
            return ret
        if name == "_nv041715rm":
            s0 = struct.unpack("<Q", self._read_bytes(rsp + 8, 8))[0]
            flag = self.rd(s0)
            ret = pop_seq(st, "nv041715_rets")
            if ret == 0:
                self._require_range(s0 + 0x8C, 4, self._writable_regions, "writable")
                self.wd(s0 + 0x8C, pop_seq(st, "nv041715_ok"))
            self.trace.append(("nv041715", flag, a[4] & 0xFFFFFFFF, a[5] & 0xFFFFFFFF))
            return ret
        if name == "_nv041790rm":
            self.trace.append(("nv041790", a[0], a[1]))
            return int(st.get("cached_src", CACHED_SRC))
        if name in ("_nv054248rm", "_nv054113rm"):
            key = "nv054248_ret" if name == "_nv054248rm" else "nv054113_ret"
            self.trace.append((name[1:],))
            return int(st.get(key, 1))
        if name == "_nv046764rm":
            code = a[1] & 0xFFFFFFFF
            fmt = self._cstr(a[2]) if a[2] else ""
            if code == 0x5E:
                if "%s" in fmt:
                    self.trace.append(("xid", code, fmt[:23], self._cstr(a[3]), a[4] & 0xFFFFFFFF))
                else:
                    self.trace.append(("xid", code, fmt[:23]))
            elif code == 0x40 and "No available" in fmt:
                s0, s1 = struct.unpack("<QQ", self._read_bytes(rsp + 8, 16))
                self.trace.append(("xid", code, fmt[:20], a[3], a[4] & 0xFFFFFFFF, a[5] & 0xFFFFFFFF, s0 & 0xFFFFFFFF, s1 & 0xFFFFFFFF))
            else:
                self.trace.append(("xid", code, fmt[:24], a[3]))
            return 0
        if name in ("_nv047869rm", "_nv047868rm", "_nv046745rm", "_nv046747rm", "_nv046751rm", "_nv046752rm"):
            if name in ("_nv047869rm", "_nv047868rm"):
                tag = a[1] & 0xFFFFFFFF
                d2 = a[2] & 0xFFFFFFFF if ((tag >> 12) & 0xF) else 0
                self.trace.append(("diag", name, a[0] & 0xFFFFFFFF, tag, d2))
            elif name == "_nv046745rm":
                self.trace.append(("diag", name, a[0] & 0xFFFFFFFF))
            elif name in ("_nv046747rm", "_nv046751rm"):
                self.trace.append(("diag", name, a[0] & 0xFFFFFFFF, a[1] & 0xFFFFFFFF))
            else:
                self.trace.append(("diag", name, a[0] & 0xFFFFFFFF, a[1] & 0xFFFFFFFF, a[2] & 0xFFFFFFFF))
            return 0
        if name == "BIF_3D0":
            cid = a[2] & 0xFFFFFFFF
            ret = pop_seq(st, "bif_rets")
            self.trace.append(("bif", cid))
            return ret
        if name == "R14_5F8":
            ret = int(st.get("r14_5f8_ret", 0))
            if ret == 0:
                self.wd(a[2], int(st.get("fault_mask", 0)))
            self.trace.append(("r14_5f8", ret))
            return ret
        if name == "R14_600":
            bit_mask = a[2] & 0xFFFFFFFF
            self.trace.append(("r14_600", bit_mask))
            return EXTRA_STR
        if name == "OBJ_850":
            ret = pop_seq(st, "obj_850_rets")
            self.trace.append(("obj_850", a[2] & 0xFFFFFFFF))
            return ret
        if name == "GPU_4E0":
            ret = pop_seq(st, "gpu_4e0_rets")
            self.trace.append(("gpu_4e0", a[1] & 0xFFFFFFFF))
            return ret
        if name in ("GPU_1A0", "GPU_1C8"):
            self.trace.append((name.lower(), a[0]))
            return int(st.get("gpu_1a0_ret", 0)) if name == "GPU_1A0" else 0
        if name == "FB_2D0":
            out = struct.unpack("<Q", self._read_bytes(rsp + 16, 8))[0]
            lo_val = int(st.get("fb_phys_lo", 0x11223344))
            hi_val = int(st.get("fb_phys_hi", 0x55))
            self._write_dwords(((out, lo_val), (out + 4, hi_val)))
            self.trace.append(("fb_2d0", a[2] & 0xFFFFFFFF, a[3] & 0xFFFFFFFF, a[4] & 0xFFFFFFFF, a[5] & 0xFFFFFFFF))
            return 0
        if name == "FB_2E8":
            out_a, out_b, out_c = struct.unpack("<QQQ", self._read_bytes(rsp + 8, 24))
            self._write_dwords((
                (a[2], 0x101), (a[3], 0x202), (a[4], 0x303), (a[5], 0x404),
                (out_a, 0x505), (out_b, 0x606), (out_c, 0x707),
            ))
            self.trace.append(("fb_2e8",))
            return 0
        if name == "FB_5B8":
            idx = a[2] & 0xFFFFFFFF
            info = st.get("fb_5b8_map", {})
            if idx not in info:
                raise RuntimeError(f"fb_5b8_map missing index {idx:#x}")
            col, row, bank = info[idx]
            self._write_dwords(((a[3], col), (a[4], row), (a[5], bank)))
            self.trace.append(("fb_5b8", idx))
            return 0
        if name == "OBJ_528":
            ret = int(st.get("obj_528_ret", 0))
            if ret == 0:
                total = int(st.get("total_rows", 16))
                self.wq(a[2], TOTAL_BUF)
                self.wd(TOTAL_BUF, total)
            self.trace.append(("obj_528", ret))
            return ret
        if name == "OBJ_530":
            ret = int(st.get("obj_530_ret", 0))
            if ret == 0:
                self.wd(a[2], int(st.get("used_rows", 0)))
            self.trace.append(("obj_530", ret))
            return ret
        if name == "OBJ_3B8":
            self.trace.append(("obj_3b8", a[2] & 0xFFFFFFFF, a[3] & 0xFFFFFFFF))
            return int(st.get("bucket_idx", 7))
        if name == "OBJ_518":
            idx = a[3] & 0xFFFFFFFF
            ret = int(st.get("obj_518_ret", 0))
            if ret == 0:
                entry = st.get("reserved_entries", {}).get(idx)
                if entry is None:
                    raise RuntimeError(f"reserved_entries missing index {idx}")
                meta, tag_idx = entry
                self._write_dwords(((a[2] + 0x04, meta), (a[2] + 0x14, tag_idx)))
            self.trace.append(("obj_518", idx, ret))
            return ret
        if name == "RPC_4298":
            cmd, out_p, out_sz = a[3] & 0xFFFFFFFF, a[4], a[5] & 0xFFFFFFFF
            ret = int(st.get("rpc_ret", 0))
            if ret == 0:
                payload = st.get("rpc_payload")
                if not isinstance(payload, bytes) or len(payload) != out_sz:
                    raise RuntimeError(f"rpc_payload missing or wrong size (expected {out_sz})")
                self._require_range(out_p, out_sz, self._writable_regions, "writable")
                tail = st.get("rpc_tail")
                tail_addr: int | None = None
                if isinstance(tail, bytes):
                    # Stock uses a separate %rbp data frame; confirm out_p + out_sz stays clear of %rsp (saved regs + ret addrs).
                    tail_addr = out_p + out_sz
                    self._require_range(tail_addr, len(tail), self._writable_regions, "writable")
                    self.check(
                        tail_addr + len(tail) <= rsp or tail_addr >= self._call_rsp + 8,
                        f"rpc_tail [{tail_addr:#x}, {tail_addr + len(tail):#x}) overlaps stack frame [{rsp:#x}, {self._call_rsp + 8:#x})",
                    )
                self._write_bytes(out_p, payload)
                if tail_addr is not None and isinstance(tail, bytes):
                    self._write_bytes(tail_addr, tail)
                    st["rpc_tail_addr"] = tail_addr
            self.trace.append(("gsp_rpc", cmd, out_sz, a[1] & 0xFFFFFFFF, a[2] & 0xFFFFFFFF))
            return ret
        raise RuntimeError(f"unhandled hook {name}")

    def _make_hook(self, name: str) -> Callable:
        return lambda e, _a, _s, _u: self._leave(
            e, self._dispatch(name, e, [e.reg_read(r) for r in self.arg_regs], e.reg_read(self._rsp)),
        )

    def _write_bytes(self, a: int, data: bytes) -> None:
        self._require_range(a, len(data), self._writable_regions, "writable")
        if data:
            self.uc.mem_write(a, data)

    def _read_bytes(self, a: int, size: int) -> bytes:
        self._require_range(a, size, self._readable_regions, "readable")
        return bytes(self.uc.mem_read(a, size)) if size else b""

    def wq(self, a: int, v: int) -> None: self._write_bytes(a, struct.pack("<Q", v & 0xFFFFFFFFFFFFFFFF))
    def wd(self, a: int, v: int) -> None: self._write_bytes(a, struct.pack("<I", v & 0xFFFFFFFF))
    def wb(self, a: int, v: int) -> None: self._write_bytes(a, bytes([v & 0xFF]))
    def rd(self, a: int) -> int: return struct.unpack("<I", self._read_bytes(a, 4))[0]
    def rb(self, a: int) -> int: return self._read_bytes(a, 1)[0]

    def reset(self) -> None:
        self.trace.clear(); self.state.clear(); self.unmapped.clear()
        self.uc.mem_write(DATA, b"\x00" * DATA_MAP_SIZE)
        self.uc.mem_write(STACK, b"\x00" * STACK_MAP_SIZE)
        for addr, val in (
            (SUBDEV + 0x158, SUB_PARENT), (SUBDEV + 0x140, SUB_140),
            (SUB_PARENT + 0xE0, GPU), (SUB_PARENT + 0xE8, GI_DESC),
            (SUB_140 + 0x48, SUB_140_48), (SUB_140_48, SUB_140_VT),
            (GPU + 0x1FC8, KMIGMGR), (GPU + 0x20F8, KRC), (GPU + 0x1E88, BIF),
            (GPU + 0x1EC0, FB), (GPU + 0x4E0, STUB_ADDRS["GPU_4E0"]),
            (GPU + 0x1A0, STUB_ADDRS["GPU_1A0"]), (GPU + 0x1C8, STUB_ADDRS["GPU_1C8"]),
            (GPU + 0x4298, STUB_ADDRS["RPC_4298"]),
            (BIF + 0x3D0, STUB_ADDRS["BIF_3D0"]),
            (OBJ + 0x770, OBJ_R14), (OBJ + 0x850, STUB_ADDRS["OBJ_850"]),
            (OBJ + 0x658, OBJ_R15), (OBJ + 0x528, STUB_ADDRS["OBJ_528"]),
            (OBJ + 0x530, STUB_ADDRS["OBJ_530"]), (OBJ + 0x3B8, STUB_ADDRS["OBJ_3B8"]),
            (OBJ + 0x518, STUB_ADDRS["OBJ_518"]),
            (OBJ_R14 + 0x5F8, STUB_ADDRS["R14_5F8"]), (OBJ_R14 + 0x600, STUB_ADDRS["R14_600"]),
            (FB + 0x2D0, STUB_ADDRS["FB_2D0"]), (FB + 0x2E8, STUB_ADDRS["FB_2E8"]),
            (FB + 0x5B8, STUB_ADDRS["FB_5B8"]),
            (KMIGMGR + 0x1E8, MIG_STATIC), (MIG_STATIC + 0x08, MIG_TBL),
            (MIG_STATIC + 0x28, MIG_CI_TBL),
        ):
            self.wq(addr, val)
        self.uc.mem_write(EXTRA_STR, b"RISCV_ERR\x00")

    def _check_callee_saved(self, name: str, saved: dict[int, int]) -> None:
        for r, v in saved.items():
            got = self.uc.reg_read(r)
            self.check(got == v, f"{name} clobbered callee-saved reg (got {got:#x}, expected {v:#x})")

    def call(self, name: str, *args: int) -> int:
        for i, reg in enumerate(self.arg_regs):
            self.uc.reg_write(reg, args[i] if i < len(args) else 0)
        self.uc.reg_write(self._rax, 0)
        rsp, rbp = STACK + 0x1FFC8, STACK + 0x10000
        self._call_rsp = rsp
        saved = dict(zip(self._saved_regs, CALLEE_SAVED_SENTINELS))
        for r, v in saved.items():
            self.uc.reg_write(r, v)
        self.uc.reg_write(self._rsp, rsp); self.uc.reg_write(self._rbp, rbp)
        self.uc.mem_write(rsp, struct.pack("<Q", STOP))
        self.uc.emu_start(TEXT + self.by_name[name]["st_value"], STOP, count=200000)
        self.check(not self.unmapped, f"{name} unmapped access: {self.unmapped}")
        self.check(self.uc.reg_read(self._rip) == STOP, f"{name} rip != STOP")
        self.check(self.uc.reg_read(self._rsp) == rsp + 8, f"{name} rsp imbalance")
        self.check(self.uc.reg_read(self._rbp) == rbp, f"{name} rbp imbalance")
        self._check_callee_saved(name, saved)
        return self.uc.reg_read(self._rax) & 0xFFFFFFFFFFFFFFFF

    def check(self, cond: bool, msg: str) -> None:
        if not cond:
            raise RuntimeError(f"FAIL: {msg}")
        self.checks += 1

    def run_all(self) -> int:
        saved, raised = self.checks, False
        try:
            self.check(False, "self-probe")
        except RuntimeError:
            raised = True
        self.checks = saved
        if not raised:
            raise RuntimeError("check() failed to raise on False")
        # Negative self-probe: exhausted or missing mock sequences must fail closed with RuntimeError.
        exhausted = False
        try:
            pop_seq({"bif_rets": []}, "bif_rets")
        except RuntimeError:
            exhausted = True
        self.check(exhausted, "exhausted mock sequence must raise RuntimeError")
        self.reset()
        self.wq(STACK + 0x1008, PARAM)
        for hook_name in ("_nv041715rm", "BIF_3D0", "OBJ_850", "GPU_4E0"):
            self.trace.clear()
            missing_raised = False
            try:
                self._dispatch(hook_name, self.uc, [0] * 6, STACK + 0x1000)
            except RuntimeError:
                missing_raised = True
            self.check(missing_raised, f"missing sequence for {hook_name} must raise RuntimeError")
            self.check(not self.trace, f"missing sequence for {hook_name} must not record trace")
        self.check(
            _has_xid_or_notify_bd([("xid", 0x40)]) and _has_xid_or_notify_bd([("notify", 0xBD)]),
            "global-full trace predicate must reject both Xid and notify 0xBD",
        )
        # Negative self-probe: Xid 64 -> notify(0xBD) ordering and uniqueness.
        self.check(
            _has_xid_64_and_notify_bd([("xid", 0x40, "msg"), ("diag", "x"), ("notify", 0xBD)]),
            "ordered unique xid 64 -> notify 0xBD accepted",
        )
        for bad_trace, label in (
            ([("notify", 0xBD), ("xid", 0x40, "msg")], "reversed order"),
            ([("xid", 0x40, "a"), ("xid", 0x40, "b"), ("notify", 0xBD)], "duplicate xid 64"),
            ([("xid", 0x40, "a"), ("notify", 0xBD), ("notify", 0xBD)], "duplicate notify 0xBD"),
            ([("xid", 0x3F, "a"), ("xid", 0x40, "b"), ("notify", 0xBD)], "extra xid"),
            ([("xid", 0x40, "a")], "missing notify 0xBD"),
            ([("notify", 0xBD)], "missing xid 64"),
        ):
            self.check(
                not _has_xid_64_and_notify_bd(bad_trace),
                f"_has_xid_64_and_notify_bd must reject {label}",
            )
        # Negative self-probe: __x86_indirect_thunk_rax relocations must be call/jmp PC32/PLT32 with addend -4.
        self.check(
            _validate_indirect_thunk_reloc("_nv057411rm", 0x49, 0xE8, R_X86_64_PC32, -4) == INDIRECT_RAX,
            "valid call PC32 indirect thunk accepted",
        )
        self.check(
            _validate_indirect_thunk_reloc("_nv057411rm", 0x443, 0xE9, R_X86_64_PLT32, -4) == INDIRECT_RAX,
            "valid jmp PLT32 indirect thunk accepted",
        )
        for bad_thunk, label in (
            (("_nv057411rm", 0x49, 0xE8, R_X86_64_PC32, 0x1C), "addend 0x1c shifting to BIF_3D0"),
            (("_nv057411rm", 0x49, 0xE8, R_X86_64_PC32, 0), "addend 0"),
            (("_nv057411rm", 0x49, 0xE8, R_X86_64_PC32, -8), "addend -8"),
            (("_nv057411rm", 0x49, 0xE8, R_X86_64_32S, -4), "kind R_X86_64_32S"),
            (("_nv057411rm", 0x49, 0xE8, 1, -4), "kind R_X86_64_64"),
            (("_nv057411rm", 0x49, 0xB8, R_X86_64_PC32, -4), "non-call/jmp opcode 0xb8"),
            (("_nv057411rm", 0x0, None, R_X86_64_PC32, -4), "missing opcode at offset 0"),
        ):
            thunk_raised = False
            try:
                _validate_indirect_thunk_reloc(*bad_thunk)
            except RuntimeError:
                thunk_raised = True
            self.check(thunk_raised, f"bad indirect thunk reloc ({label}) must raise RuntimeError")
        # Negative self-probe: emulated writes to .text (RX) and .rodata (RO) must fail with UC_ERR_WRITE_PROT.
        probe_page = 0x60000000
        self.uc.mem_map(probe_page, 0x1000, self._uc_prot_rx)
        try:
            self.uc.mem_write(probe_page, b"\xC6\x07\xAA\xC3")  # mov byte ptr [rdi], 0xaa; ret
            for target_addr, label in ((TEXT, ".text"), (RODATA, ".rodata")):
                orig = bytes(self.uc.mem_read(target_addr, 1))
                write_faulted = False
                try:
                    self.uc.reg_write(self.arg_regs[0], target_addr)
                    self.uc.emu_start(probe_page, probe_page + 3, count=4)
                except self._uc_err as exc:
                    write_faulted = exc.errno == self._uc_err_write_prot
                self.check(write_faulted, f"emulated write to {label} must raise UC_ERR_WRITE_PROT")
                self.check(
                    bytes(self.uc.mem_read(target_addr, 1)) == orig,
                    f"{label} byte must remain unchanged after faulted write",
                )
        finally:
            self.uc.mem_unmap(probe_page, 0x1000)
        # Negative self-probe: mocked memset/memcpy must enforce writable dst and readable src ranges.
        data_end = DATA + DATA_MAP_SIZE
        stack_end = STACK + STACK_MAP_SIZE
        for dst, length, label in (
            (TEXT, 1, ".text"),
            (RODATA, 1, ".rodata"),
            (TEXT, 0, ".text (n=0)"),
            (RODATA, 0, ".rodata (n=0)"),
            (DATA - 1, 2, "DATA lower boundary"),
            (data_end - 1, 2, "DATA upper boundary"),
            (data_end, 0, "DATA end (n=0)"),
            (stack_end - 1, 2, "STACK upper boundary"),
            (STOP, 1, "STOP"),
            (STUBS, 1, "STUBS"),
        ):
            orig = self._snapshot_readable(dst, max(1, length))
            snap_addr = dst
            if orig is None and dst == DATA - 1 and length > 1:
                snap_addr, orig = DATA, self._snapshot_readable(DATA, length - 1)
            self.trace.clear()
            memset_raised = False
            try:
                self._dispatch("_nv052705rm", self.uc, [dst, 0xAA, length, 0, 0, 0], STACK + 0x1000)
            except RuntimeError:
                memset_raised = True
            self.check(memset_raised, f"memset to {label} must raise RuntimeError")
            self.check(not self.trace, f"rejected memset to {label} must not record trace")
            self.trace.clear()
            memcpy_raised = False
            try:
                self._dispatch("_nv052695rm", self.uc, [dst, length, DATA, length, 0, 0], STACK + 0x1000)
            except RuntimeError:
                memcpy_raised = True
            self.check(memcpy_raised, f"memcpy to {label} must raise RuntimeError")
            self.check(not self.trace, f"rejected memcpy to {label} must not record trace")
            if orig is not None:
                self.check(
                    bytes(self.uc.mem_read(snap_addr, len(orig))) == orig,
                    f"{label} bytes must remain unchanged after rejected memset/memcpy",
                )
        # Negative self-probe: mocked memcpy must reject unreadable src ranges (and crossing end boundary).
        for src, length, label in (
            (data_end - 1, 2, "DATA upper boundary src"),
            (data_end, 0, "DATA end src (n=0)"),
            (STOP, 1, "STOP src"),
        ):
            self.trace.clear()
            src_raised = False
            try:
                self._dispatch("_nv052695rm", self.uc, [OUTBUF, length, src, length, 0, 0], STACK + 0x1000)
            except RuntimeError:
                src_raised = True
            self.check(src_raised, f"memcpy from {label} must raise RuntimeError")
            self.check(not self.trace, f"rejected memcpy from {label} must not record trace")
        # Positive boundary probe: final byte of DATA is writable for memset and memcpy.
        self.trace.clear()
        self.wb(data_end - 1, 0)
        self._dispatch("_nv052705rm", self.uc, [data_end - 1, 0x5A, 1, 0, 0, 0], STACK + 0x1000)
        self.check(self.rb(data_end - 1) == 0x5A, "memset at DATA last byte succeeds")
        self.wb(OUTBUF, 0xA5)
        self._dispatch("_nv052695rm", self.uc, [data_end - 1, 1, OUTBUF, 1, 0, 0], STACK + 0x1000)
        self.check(self.rb(data_end - 1) == 0xA5, "memcpy at DATA last byte succeeds")
        self.trace.clear()
        # Negative self-probe: scalar helpers (wq/wd/wb) and OBJ_518/RPC_4298 must reject protected and boundary-crossing destinations.
        for fn_name, writer, width in (("wq", self.wq, 8), ("wd", self.wd, 4), ("wb", self.wb, 1)):
            targets = [
                (TEXT, ".text"), (RODATA, ".rodata"), (STOP, "STOP"), (STUBS, "STUBS"),
                (DATA - 1, "DATA lower boundary"), (data_end, "DATA end"), (stack_end, "STACK end"),
            ]
            if width > 1:
                targets.extend([
                    (data_end - (width - 1), "DATA upper boundary"),
                    (stack_end - (width - 1), "STACK upper boundary"),
                ])
            for dst, label in targets:
                snap_addr = DATA if dst == DATA - 1 and width > 1 else dst
                snap_len = width - 1 if snap_addr == DATA and dst == DATA - 1 else width
                orig = self._snapshot_readable(snap_addr, snap_len)
                raised_w = False
                try:
                    writer(dst, 0xAA)
                except RuntimeError:
                    raised_w = True
                self.check(raised_w, f"{fn_name} to {label} must raise RuntimeError")
                if orig is not None:
                    self.check(
                        bytes(self.uc.mem_read(snap_addr, len(orig))) == orig,
                        f"{label} bytes must remain unchanged after rejected {fn_name}",
                    )
        # Negative self-probe: OBJ_518 rejects protected and partially out-of-bounds destinations without mutating memory.
        self.state["reserved_entries"] = {0: (0x1234, 0x5678)}
        self.wd(data_end - 0x10, 0xDEADBEEF)
        for base, check_addr, label in (
            (TEXT - 0x04, TEXT, ".text"),
            (RODATA - 0x04, RODATA, ".rodata"),
            (data_end - 0x14, data_end - 0x10, "DATA upper boundary (+0x14)"),
        ):
            orig_bytes = bytes(self.uc.mem_read(check_addr, 4))
            self.trace.clear()
            obj_raised = False
            try:
                self._dispatch("OBJ_518", self.uc, [0, 0, base, 0, 0, 0], STACK + 0x1000)
            except RuntimeError:
                obj_raised = True
            self.check(obj_raised, f"OBJ_518 to {label} must raise RuntimeError")
            self.check(not self.trace, f"rejected OBJ_518 to {label} must not record trace")
            self.check(
                bytes(self.uc.mem_read(check_addr, 4)) == orig_bytes,
                f"{label} bytes must remain unchanged after rejected OBJ_518",
            )
        # Negative self-probe: RPC_4298 rejects protected and boundary-crossing payload/tail writes atomically.
        for out_p, payload, tail, check_addr, label in (
            (TEXT, b"\xAA" * 4, None, TEXT, ".text payload"),
            (RODATA, b"\xAA" * 4, None, RODATA, ".rodata payload"),
            (DATA - 1, b"\xAA" * 4, None, DATA, "DATA lower boundary payload"),
            (data_end - 2, b"\xAA" * 4, None, data_end - 2, "DATA upper boundary payload"),
            (data_end, b"", None, None, "DATA end payload (n=0)"),
            (stack_end - 2, b"\xAA" * 4, None, stack_end - 2, "STACK upper boundary payload"),
            (STOP, b"\xAA" * 4, None, None, "STOP payload"),
            (STUBS, b"\xAA" * 4, None, None, "STUBS payload"),
            (data_end - 4, b"\xAA" * 4, b"\xBB" * 4, data_end - 4, "DATA upper boundary tail"),
            (data_end - 4, b"\xAA" * 4, b"", data_end - 4, "DATA end tail (n=0)"),
            (stack_end - 4, b"\xAA" * 4, b"\xBB" * 4, stack_end - 4, "STACK upper boundary tail"),
        ):
            self.state.clear()
            self.state["rpc_payload"] = payload
            if tail is not None:
                self.state["rpc_tail"] = tail
            orig_bytes = self._snapshot_readable(check_addr, 4) if check_addr is not None else None
            self.trace.clear()
            rpc_raised = False
            try:
                self._dispatch("RPC_4298", self.uc, [0, 0, 0, 0x20800AA2, out_p, len(payload)], STACK + 0x1000)
            except RuntimeError:
                rpc_raised = True
            self.check(rpc_raised, f"RPC_4298 to {label} must raise RuntimeError")
            self.check(not self.trace, f"rejected RPC_4298 to {label} must not record trace")
            self.check("rpc_tail_addr" not in self.state, f"rejected RPC_4298 to {label} must not set rpc_tail_addr")
            if orig_bytes is not None:
                self.check(
                    bytes(self.uc.mem_read(check_addr, len(orig_bytes))) == orig_bytes,
                    f"{label} bytes must remain unchanged after rejected RPC_4298",
                )
        self.state.clear()
        self.trace.clear()
        # Negative self-probe: anonymous/disallowed .rodata relocations must fail closed.
        ro_len = 0x5000000
        self.check(
            _validate_rodata_reloc("_nv042163rm", 0x92, "", "STT_SECTION", 0, 0x4D50718, R_X86_64_32S, ro_len) == 0,
            "allowed anonymous .rodata reloc accepted",
        )
        self.check(
            _validate_rodata_reloc("_nv042163rm", 0x73, "_nv003109rm", "STT_OBJECT", 0x100, 0, R_X86_64_32S, ro_len)
            == 0x100,
            "allowed named .rodata reloc accepted",
        )
        for bad_args, label in (
            (("_nv042163rm", 0x92, "", "STT_SECTION", 0, 0x4D50700, R_X86_64_32S, ro_len), "unlisted anon addend"),
            (("_nv042163rm", 0x92, "", "STT_SECTION", 0, 0x4D50719, R_X86_64_32S, ro_len), "mid-table anon addend"),
            (("_nv036978rm", 0x10, "", "STT_SECTION", 0, 0x4CF3500, R_X86_64_32S, ro_len), "cross-function anon dest"),
            (("_nv042163rm", 0x92, "", "STT_OBJECT", 0, 0x4D50718, R_X86_64_32S, ro_len), "anon non-STT_SECTION"),
            (("_nv042163rm", 0x92, "", "STT_SECTION", 0, 0x4D50718, R_X86_64_PC32, ro_len), "anon non-32S kind"),
            (("_nv042163rm", 0x73, "_nv009999rm", "STT_OBJECT", 0x100, 0, R_X86_64_32S, ro_len), "disallowed named sym"),
            (("_nv042163rm", 0x73, "_nv003109rm", "STT_OBJECT", 0x100, 4, R_X86_64_32S, ro_len), "named sym non-zero addend"),
            (("_nv042163rm", 0x73, "_nv003109rm", "STT_OBJECT", 0x100, 0, R_X86_64_PC32, ro_len), "named sym PC32 zero addend"),
        ):
            reloc_raised = False
            try:
                _validate_rodata_reloc(*bad_args)
            except RuntimeError:
                reloc_raised = True
            self.check(reloc_raised, f"bad .rodata reloc ({label}) must raise RuntimeError")
        # Negative self-probe: callee-saved sentinels must catch upper-32-bit zeroing.
        self.check(
            len(set(CALLEE_SAVED_SENTINELS)) == len(self._saved_regs)
            and all((v >> 32) != 0 for v in CALLEE_SAVED_SENTINELS),
            "callee-saved sentinels must be distinct with nonzero upper 32 bits",
        )
        saved_probe = dict(zip(self._saved_regs, CALLEE_SAVED_SENTINELS))
        for r, v in saved_probe.items():
            for rr, vv in saved_probe.items():
                self.uc.reg_write(rr, vv)
            self.uc.reg_write(r, v & 0xFFFFFFFF)
            trunc_raised = False
            try:
                self._check_callee_saved("trunc-probe", saved_probe)
            except RuntimeError:
                trunc_raised = True
            self.check(trunc_raised, f"upper-32-bit truncation of reg {r} must raise RuntimeError")
        self.trace.clear()

        for fn in (
            self._v_mig_active, self._v_mig_lookup, self._v_watchdog_status,
            self._v_watchdog_sm, self._v_bif_aer, self._v_gsp_fatal,
            self._v_row_remap_event, self._v_row_remap_check,
            self._v_mig_ci_query, self._v_nv057844,
        ):
            fn()
        for name in ROOTS:
            self.check(self.entry_counts[name] > 0, f"root {name} was never entered")
        self.check(
            self.entry_counts["_nv041774rm"] == 7,
            f"_nv041774rm expected 4 standalone + 3 native hits, got {self.entry_counts['_nv041774rm']}",
        )
        return self.checks

    def _reset_mig_ci(self) -> None:
        self.reset()
        self.wb(GPU + 0x92D, 1)
        self.wb(KMIGMGR + 0x3EB0, 1)
        self.wb(MIG_STATIC, 1)

    def _seed_row_remap_req(self) -> None:
        self.reset()
        self.wb(OBJ_R15, 1)
        self.wd(REQ, 100); self.wd(REQ + 4, 200); self.wd(REQ + 8, 3)
        self.wd(REQ + 0xC, 5); self.wd(REQ + 0x10, 2); self.wb(REQ + 0x20, 3)

    def _check_nv057844_repack(self, label: str) -> None:
        self.check(self.rd(OUTBUF + 0xD8) == 2, f"{label} repack count")
        for i in range(2):
            base = OUTBUF + i * 0x18
            self.check(
                bytes(self.uc.mem_read(base, 12)) == bytes([0x10 + i + j for j in range(12)]),
                f"{label} repack bytes {i}",
            )
            self.check(
                struct.unpack("<III", self.uc.mem_read(base + 12, 12)) == (0x100 + i, 0x200 + i, 0x300 + i),
                f"{label} repack words {i}",
            )

    def _v_mig_active(self) -> None:
        self.reset()
        self.check((self.call("_nv041838rm", 0, KMIGMGR) & 0xFF) == 0, "null gpu -> 0")
        # Isolate null gpu->0x1fc8 with GPU+0x92D and KMIGMGR fields enabled.
        self.wq(GPU + 0x1FC8, 0); self.wb(GPU + 0x92D, 1)
        self.wb(KMIGMGR + 0x3EB0, 1); self.wq(KMIGMGR + 0x3EB8, 1)
        self.check((self.call("_nv041838rm", GPU, KMIGMGR) & 0xFF) == 0, "null kmigmgr -> 0")
        self.wq(GPU + 0x1FC8, KMIGMGR); self.wb(GPU + 0x92D, 0)
        self.wb(KMIGMGR + 0x3EB0, 1); self.wq(KMIGMGR + 0x3EB8, 1)
        self.check((self.call("_nv041838rm", GPU, KMIGMGR) & 0xFF) == 0, "gv100 -> 0")
        self.wb(GPU + 0x92D, 1); self.wb(KMIGMGR + 0x3EB0, 0)
        self.check((self.call("_nv041838rm", GPU, KMIGMGR) & 0xFF) == 0, "mig disabled -> 0")
        # Split pointer check: enabled read from gpu->0x1fc8, swizzle mask read from arg2 (rsi).
        self.wb(KMIGMGR + 0x3EB0, 1); self.wq(KMIGMGR + 0x3EB8, 0); self.wq(KMIGMGR2 + 0x3EB8, 0x80)
        self.check((self.call("_nv041838rm", GPU, KMIGMGR) & 0xFF) == 0, "zero mask -> 0")
        self.check((self.call("_nv041838rm", GPU, KMIGMGR2) & 0xFF) == 1, "arg2 mask -> 1")

    def _v_mig_lookup(self) -> None:
        self.reset(); self.wq(KMIGMGR + 0x1E8, 0)
        self.check((self.call("_nv041774rm", GPU, KMIGMGR, 3, OUTBUF) & 0xFFFFFFFF) == STATUS_INVALID_STATE, "null static -> 0x40")
        self.check(self.trace == [("diag", "_nv047869rm", 0xEBEB81A, 0x21590000, 0), ("diag", "_nv046751rm", 4, 0x2159)], f"null static trace: {self.trace}")
        self.reset(); self.wb(MIG_STATIC, 0)
        self.check((self.call("_nv041774rm", GPU, KMIGMGR, 3, OUTBUF) & 0xFFFFFFFF) == STATUS_INVALID_STATE, "ready=0 -> 0x40")
        self.reset(); self.wb(MIG_STATIC, 1); self.wd(MIG_TBL, 2)
        self.wd(MIG_TBL + 8, 3); self.wd(MIG_TBL + 8 + 0x44, 0xCAFE1111)
        self.wd(MIG_TBL + 8 + 0x48, 7); self.wd(MIG_TBL + 8 + 0x48 + 0x10, 0x22334455)
        self.check((self.call("_nv041774rm", GPU, KMIGMGR, 7, OUTBUF) & 0xFFFFFFFF) == STATUS_OK, "hit 7")
        self.check((self.rd(OUTBUF), self.rd(OUTBUF + 0x10)) == (7, 0x22334455) and self.trace == [("memcpy", OUTBUF, 0x48)], "0x48 copy")
        self.trace.clear()
        self.check((self.call("_nv041774rm", GPU, KMIGMGR, 99, OUTBUF) & 0xFFFFFFFF) == STATUS_NOT_FOUND and not self.trace, "miss 99 -> 0x57")

    def _v_watchdog_status(self) -> None:
        for flags, active, exp, exp_call in (
            (0, 0, 0, False), (1, 0, 4, True), (1, 1, 6, True),
            (2, 1, 1, False), (3, 1, 5, False),
        ):
            self.reset(); self.wd(KRC + 0x148, flags); self.wd(OUTBUF, 0xDEAD); self.state["gpu_active"] = active
            self.check((self.call("_nv058615rm", SUBDEV, OUTBUF) & 0xFFFFFFFF) == STATUS_OK, "wdog status ok")
            self.check(self.rd(OUTBUF) == exp, f"wdog({flags},{active})={self.rd(OUTBUF)}!={exp}")
            exp_t = [("memset", OUTBUF, 0, 4)] + ([("gpu_active", GPU)] if exp_call else [])
            self.check(self.trace == exp_t, f"wdog trace: {self.trace}")

    def _v_watchdog_sm(self) -> None:
        self.reset(); self.wd(KRC + 0x148, 3); self.wd(LOCK_OBJ + 0xCA4, 0x55AA)
        owner_sym = RODATA + self.by_name["_nv003109rm"]["st_value"]
        for bad_op in (9, 15):
            self.trace.clear()
            self.check((self.call("_nv042163rm", KRC, SUBDEV, bad_op) & 0xFFFFFFFF) == STATUS_INVALID_ARG, f"op={bad_op} -> 0x1f")
            self.check(
                self.trace == [
                    ("nv049086", KRC, 0x7EF3CB),
                    ("nv049086", KRC, 0x7EF3CB),
                    ("nv005245", LOCK_OBJ, owner_sym),
                    ("diag", "_nv047869rm", 0xECC1858, 0xF10000, 0),
                    ("diag", "_nv046745rm", 0xF1),
                ],
                f"op={bad_op} trace: {self.trace}",
            )
        self.check((self.call("_nv042163rm", KRC, SUBDEV, 10) & 0xFFFFFFFF) == STATUS_OK, "enable -> ok")
        self.check((self.rd(KRC + 0x220), self.rd(KRC + 0x148)) == (1, 1), "enable clears bit 1")
        self.trace.clear()
        self.check((self.call("_nv042163rm", KRC, SUBDEV2 := SUBDEV + 0x100, 11) & 0xFFFFFFFF) == STATUS_STATE_IN_USE, "conflict -> 0x63")
        self.check(("diag", "_nv047869rm", 0xECC1858, 0x1061110, 0x55AA) in self.trace, "conflict logs owner+0xca4")
        self.check((self.call("_nv042163rm", KRC, SUBDEV, 12) & 0xFFFFFFFF) == STATUS_OK, "release -> ok")
        self.check((self.rd(KRC + 0x220), self.rd(KRC + 0x148)) == (0, 1), "release en=0")
        self.check((self.call("_nv042163rm", KRC, SUBDEV2, 11) & 0xFFFFFFFF) == STATUS_OK, "disable -> ok")
        self.check((self.rd(KRC + 0x224), self.rd(KRC + 0x148)) == (1, 3), "disable sets bit 1")
        self.check((self.call("_nv042163rm", KRC, SUBDEV, 10) & 0xFFFFFFFF) == STATUS_STATE_IN_USE, "en while dis -> 0x63")
        self.check((self.call("_nv042163rm", KRC, SUBDEV2, 12) & 0xFFFFFFFF) == STATUS_OK, "release dis -> ok")
        self.wd(KRC + 0x148, 1)
        self.check((self.call("_nv042163rm", KRC, SUBDEV, 14) & 0xFFFFFFFF) == STATUS_OK, "soft_disable -> ok")
        self.check((self.rd(KRC + 0x228), self.rd(KRC + 0x148)) == (1, 3), "soft_disable sets bit 1")
        # op=13 is also a release transition; verify it clears soft_disable (leaving bit 1 set).
        self.check((self.call("_nv042163rm", KRC, SUBDEV, 13) & 0xFFFFFFFF) == STATUS_OK, "op=13 release soft_dis -> ok")
        self.check((self.rd(KRC + 0x228), self.rd(KRC + 0x148)) == (0, 3), "op=13 clears soft_dis")

    def _v_bif_aer(self) -> None:
        self.reset(); self.wq(GPU + 0x1E88, 0)
        self.check((self.call("_nv057411rm", SUBDEV, PARAM) & 0xFFFFFFFF) == STATUS_NOT_SUPPORTED, "null bif -> 0x56")
        self.reset(); self.wd(PARAM, 0)
        self.check((self.call("_nv057411rm", SUBDEV, PARAM) & 0xFFFFFFFF) == STATUS_OK and not self.trace, "mask 0 -> ok")
        # Bit 31 ignored; bits 0..27 -> 1..28, bits 28..30 -> 0x1e..0x20 (skipping 0x1d).
        self.reset(); self.wd(PARAM, 0xF8000001)  # bits 0, 27, 28, 29, 30, 31
        self.state["bif_rets"] = [0x11, 0x22, 0x33, 0x44, 0x55]
        rc = self.call("_nv057411rm", SUBDEV, PARAM) & 0xFFFFFFFF
        self.check(rc == 0x55, f"last-bit status expected 0x55 got {rc:#x}")
        self.check(self.trace == [("bif", 1), ("bif", 28), ("bif", 0x1E), ("bif", 0x1F), ("bif", 0x20)], f"bif trace: {self.trace}")
        self.reset(); self.wd(PARAM, 0x80000000)
        self.check((self.call("_nv057411rm", SUBDEV, PARAM) & 0xFFFFFFFF) == STATUS_OK and not self.trace, "bit 31 ignored")
        # One-hot check for every supported bit: 0..27 -> 1..28, skip 0x1d, 28..30 -> 0x1e..0x20.
        bit_to_cid = [(bit, bit + 1) for bit in range(28)] + [(28, 0x1E), (29, 0x1F), (30, 0x20)]
        for bit, cid in bit_to_cid:
            exp_rc = 0x200 + cid
            self.reset(); self.wd(PARAM, 1 << bit)
            self.state["bif_rets"] = [exp_rc]
            rc = self.call("_nv057411rm", SUBDEV, PARAM) & 0xFFFFFFFF
            self.check(rc == exp_rc, f"bit {bit} status expected {exp_rc:#x} got {rc:#x}")
            self.check(self.trace == [("bif", cid)], f"bit {bit} trace: {self.trace}")
        # All bits set: bits 0..27 -> 1..28, skip 0x1d, bits 28..30 -> 0x1e..0x20, ignore bit 31.
        exp_cids = [cid for _, cid in bit_to_cid]
        self.reset(); self.wd(PARAM, 0xFFFFFFFF)
        self.state["bif_rets"] = [0x100 + cid for cid in exp_cids]
        rc = self.call("_nv057411rm", SUBDEV, PARAM) & 0xFFFFFFFF
        self.check(rc == 0x120, f"all-bits status expected 0x120 got {rc:#x}")
        self.check(self.trace == [("bif", cid) for cid in exp_cids], f"all-bits bif trace: {self.trace}")

    def _v_gsp_fatal(self) -> None:
        self.reset(); self.call("_nv041422rm", GPU, OBJ, 0x00FFFFFF)
        self.check(self.rb(OBJ + 0x5D114) == 0 and not self.trace, "no bit24 -> noop")
        self.reset(); self.state.update({"fault_mask": 0x05, "obj_850_rets": [1, 0], "gpu_4e0_rets": [0]})
        self.call("_nv041422rm", GPU, OBJ, 0x01000000)
        self.check(self.rb(OBJ + 0x5D114) == 1, "sets +0x5d114")
        self.check(self.trace == [
            ("r14_5f8", 0), ("r14_600", 1), ("obj_850", 0x01000000), ("gpu_4e0", 0x12),
            ("r14_600", 4), ("obj_850", 0x01000000),
            ("xid", 0x5E, "GSP-RISCV instance 0 %s", "RISCV_ERR", 0x05),
            ("gpu_1a0", GPU), ("nv041410", OBJ, 0x5E, 1),
        ], f"gsp fatal trace: {self.trace}")
        self.reset(); self.state["r14_5f8_ret"] = STATUS_INVALID_STATE
        self.call("_nv041422rm", GPU, OBJ, 0x01000000)
        self.check(self.trace == [
            ("r14_5f8", STATUS_INVALID_STATE),
            ("diag", "_nv047869rm", 0xE8F2368, 0x1610000, 0),
            ("xid", 0x5E, "GSP-RISCV instance 0 un"),
            ("gpu_1a0", GPU), ("nv041410", OBJ, 0x5E, 1),
        ], f"gsp 5f8 fail trace: {self.trace}")
        self.reset(); self.state.update({
            "fault_mask": 0x01, "obj_850_rets": [1],
            "gpu_4e0_rets": [STATUS_BUSY], "gpu_1a0_ret": STATUS_INVALID_STATE,
        })
        self.call("_nv041422rm", GPU, OBJ, 0x01000000)
        self.check(
            ("diag", "_nv046747rm", STATUS_BUSY, 0x17F) in self.trace
            and ("diag", "_nv046747rm", STATUS_INVALID_STATE, 0x18B) in self.trace
            and self.trace[-1] == ("nv041410", OBJ, 0x5E, 1),
            f"gsp error logs trace: {self.trace}",
        )

    def _v_row_remap_event(self) -> None:
        phys_addr = 0x0000005511223344
        for is_dbe, exp_cause, exp_1c8 in ((0, 2, False), (1, 3, True)):
            for alt_col, exp_col in ((0, 0x505), (1, 0x707)):
                self.reset(); self.wd(REQ + 0x08, 0x11); self.wd(REQ + 0x0C, 0x22)
                self.wd(REQ + 0x14, 0x33); self.wd(REQ + 0x18, 0x44); self.wd(REQ + 0x1C, 0x55)
                self.wq(REQ + 0x20, is_dbe); self.wb(REQ + 0x45, 0x09)
                self.state["use_alt_col"] = alt_col
                rc = self.call("_nv036978rm", GPU, OBJ, REQ) & 0xFFFFFFFF
                self.check(rc == STATUS_OK, "event ok")
                exp_trace = [
                    ("fb_2d0", 0x33, 0x44, 0x55, 0x11),
                    ("fb_2e8",),
                    ("nv054321", GPU),
                    ("nv037289", (0x202, exp_col, 0x101, 0x0000002200000011, phys_addr, exp_cause, 0x09)),
                    ("nv037047", GPU, OBJ),
                    ("xid", 0x3F, "Row Remapper: New row (0", phys_addr),
                    ("notify", 0xBC),
                ] + ([("gpu_1c8", GPU)] if exp_1c8 else [])
                self.check(self.trace == exp_trace, f"row_remap_event(dbe={is_dbe}, alt={alt_col}) trace: {self.trace}")
        # Failure paths (with DBE=1): assert exact ordered trace with no xid/notify/gpu_1c8.
        self.reset(); self.wq(REQ + 0x20, 1); self.state["nv037289_ret"] = STATUS_INVALID_STATE
        self.check((self.call("_nv036978rm", GPU, OBJ, REQ) & 0xFFFFFFFF) == STATUS_INVALID_STATE, "37289 fail")
        self.check(
            self.trace == [
                ("fb_2d0", 0, 0, 0, 0),
                ("fb_2e8",),
                ("nv054321", GPU),
                ("nv037289", (0x202, 0x505, 0x101, 0, phys_addr, 3, 0)),
            ],
            f"37289 fail must abort before 37047/xid/notify/gpu_1c8: {self.trace}",
        )
        self.reset(); self.wq(REQ + 0x20, 1); self.state["nv037047_ret"] = STATUS_BUSY
        self.check((self.call("_nv036978rm", GPU, OBJ, REQ) & 0xFFFFFFFF) == STATUS_BUSY, "37047 fail")
        self.check(
            self.trace == [
                ("fb_2d0", 0, 0, 0, 0),
                ("fb_2e8",),
                ("nv054321", GPU),
                ("nv037289", (0x202, 0x505, 0x101, 0, phys_addr, 3, 0)),
                ("nv037047", GPU, OBJ),
                ("diag", "_nv047869rm", 0xED71406, 0x2FA0000, 0),
            ],
            f"37047 fail must log diag and emit no xid/notify/gpu_1c8: {self.trace}",
        )

    def _v_row_remap_check(self) -> None:
        out_u, out_a = PARAM, PARAM + 8
        # NULL/disabled inforom object.
        self.reset(); self.state["r15_ptr"] = 0
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_INVALID_DATA, "null -> 0x3d")
        self.reset(); self.wb(OBJ_R15, 0)
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_NOT_SUPPORTED, "off -> 0x56")
        # Global table full -> 0x1a WITHOUT Xid 64 or notify 0xBD.
        self.reset(); self.wb(OBJ_R15, 1); self.state.update({"total_rows": 8, "used_rows": 8})
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_INSUFF, "full -> 0x1a")
        self.check(
            not _has_xid_or_notify_bd(self.trace),
            "global full emits no Xid 64 or notify 0xBD",
        )
        # NULL bucket -> used=0, avail=total, status=0.
        self.reset(); self.wb(OBJ_R15, 1); self.wd(out_u, 0xDEAD); self.wd(out_a, 0xBEEF)
        self.state.update({"total_rows": 16, "used_rows": 1, "bucket_ptr": 0})
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_OK, "null bucket -> 0")
        self.check((self.rd(out_u), self.rd(out_a)) == (0, 16), "null bucket outs")
        # Duplicate pending row (cause=3, existing cause=3) -> 0x3f + Xid 64 + notify 0xbd.
        self._seed_row_remap_req()
        self.wd(NODE0 + 8, 10); self.wb(NODE0 + 0xC, 3); self.wb(NODE0 + 0xD, 5 | (2 << 5))
        self.state.update({"total_rows": 16, "used_rows": 1, "pending_nodes": [NODE0], "fb_5b8_map": {10: (200, 100, 3)}})
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_BUSY, "dup pending -> 0x3f")
        self.check(_has_xid_64_and_notify_bd(self.trace), "dup DBE emits xid 64")
        self.trace.clear(); self.wb(REQ + 0x20, 2)
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_BUSY, "dup SBE -> 0x3f")
        self.check(not _has_xid_or_notify_bd(self.trace), "dup SBE emits no xid 64 or notify 0xBD")
        # Two-node pending-row list: non-matching head node followed by matching second node.
        node1 = NODE0 + 0x100
        self._seed_row_remap_req()
        self.wd(NODE0 + 8, 9); self.wb(NODE0 + 0xC, 3); self.wb(NODE0 + 0xD, 5 | (2 << 5))
        self.wd(node1 + 8, 10); self.wb(node1 + 0xC, 3); self.wb(node1 + 0xD, 5 | (2 << 5))
        self.state.update({
            "total_rows": 16,
            "used_rows": 2,
            "pending_nodes": [NODE0, node1],
            "fb_5b8_map": {9: (200, 101, 3), 10: (200, 100, 3)},
        })
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_BUSY, "dup pending node1 -> 0x3f")
        self.check(
            [t for t in self.trace if t[0] == "fb_5b8"] == [("fb_5b8", 9), ("fb_5b8", 10)]
            and _has_xid_64_and_notify_bd(self.trace),
            f"two-node pending traversal trace: {self.trace}",
        )
        # Non-matching two-node pending list: traverses past both nodes (_nv042701rm returns 0) into reserved scan and succeeds.
        self._seed_row_remap_req()
        self.wd(NODE0 + 8, 9); self.wb(NODE0 + 0xC, 3); self.wb(NODE0 + 0xD, 5 | (2 << 5))
        self.wd(node1 + 8, 12); self.wb(node1 + 0xC, 3); self.wb(node1 + 0xD, 5 | (2 << 5))
        self.wd(out_u, 0xDEAD); self.wd(out_a, 0xBEEF)
        self.state.update({
            "total_rows": 1,
            "used_rows": 0,
            "pending_nodes": [NODE0, node1],
            "reserved_entries": {0: (4 | (2 << 5), 13)},
            "fb_5b8_map": {9: (200, 101, 3), 12: (200, 102, 3), 13: (200, 103, 3)},
        })
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_OK, "non-matching two-node -> 0")
        self.check(
            [t for t in self.trace if t[0] == "fb_5b8"] == [("fb_5b8", 9), ("fb_5b8", 12), ("fb_5b8", 13)]
            and ("obj_518", 0, 0) in self.trace
            and (self.rd(out_u), self.rd(out_a)) == (0, 1)
            and not _has_xid_or_notify_bd(self.trace),
            f"two-node non-matching traversal trace: {self.trace}",
        )
        # Reserved row match -> 0x40 + Xid 64.
        self._seed_row_remap_req()
        self.state.update({"total_rows": 1, "used_rows": 0, "pending_nodes": [], "reserved_entries": {0: (5 | (2 << 5), 11)}, "fb_5b8_map": {11: (200, 100, 3)}})
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_INVALID_STATE, "reserved -> 0x40")
        self.check(_has_xid_64_and_notify_bd(self.trace), "reserved DBE emits xid 64")
        self.trace.clear(); self.wb(REQ + 0x20, 2)
        self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == STATUS_INVALID_STATE, "reserved SBE -> 0x40")
        self.check(not _has_xid_or_notify_bd(self.trace), "reserved SBE emits no xid 64 or notify 0xBD")
        # Bank capacity boundary (sum == 7 accepted, sum == 8 -> 0x1a + Xid 64 even for cause=2)
        # with global capacity remaining (used_rows < total_rows) and non-matching reserved entries.
        for counts, exp_sum, exp_rc in (
            ((2, 2, 1, 2, 1), 8, STATUS_INSUFF),
            ((2, 2, 1, 1, 1), 7, STATUS_OK),
        ):
            self.reset(); self.wb(OBJ_R15, 1); self.wb(REQ + 0x20, 2)
            self.wd(REQ, 0x111); self.wd(REQ + 4, 0x222); self.wd(REQ + 8, 0x333)
            self.wd(REQ + 0xC, 5); self.wd(REQ + 0x10, 2); self.wq(REQ + 0x18, 0xCAFEBABE)
            self.wd(out_u, 0xDEAD); self.wd(out_a, 0xBEEF)
            for i, v in enumerate(counts):
                self.wb(BUCKET + i, v)
            self.state.update({
                "total_rows": 2,
                "used_rows": 1,
                "pending_nodes": [],
                "reserved_entries": {0: (5 | (2 << 5), 20), 1: (4 | (2 << 5), 21)},
                "fb_5b8_map": {20: (0x222, 0x111, 0x999), 21: (0x222, 0x111, 0x333)},
            })
            self.check(
                (self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == exp_rc,
                f"bank sum={exp_sum} -> {exp_rc:#x}",
            )
            self.check(
                ("obj_518", 0, 0) in self.trace and ("obj_518", 1, 0) in self.trace,
                f"bank sum={exp_sum} scanned reserved entries: {self.trace}",
            )
            if exp_sum == 8:
                self.check(
                    self.rd(out_u) == 8
                    and self.rd(out_a) == 0xBEEF
                    and _has_xid_64_and_notify_bd(self.trace)
                    and ("xid", 0x40, "Row Remapper Error: ", 0xCAFEBABE, 5, 2, 0x111, 0x222) in self.trace,
                    f"bank sum=8 trace: {self.trace}",
                )
            else:
                self.check(
                    self.rd(out_u) == 7
                    and self.rd(out_a) == 2
                    and not _has_xid_or_notify_bd(self.trace),
                    f"bank sum=7 trace: {self.trace}",
                )
        # Error propagation from obj+0x528 / obj+0x530 / obj+0x518.
        for key, err_code, tag in (
            ("obj_528_ret", STATUS_BUSY, 0x2AF),
            ("obj_530_ret", STATUS_INVALID_STATE, 0x2B0),
            ("obj_518_ret", STATUS_INVALID_DATA, 0x2F0),
        ):
            self.reset(); self.wb(OBJ_R15, 1)
            self.state.update({"total_rows": 1, "used_rows": 0, "pending_nodes": [], key: err_code})
            self.check((self.call("_nv037111rm", GPU, OBJ, REQ, out_u, out_a) & 0xFFFFFFFF) == err_code, f"{key} prop")
            self.check(("diag", "_nv046747rm", err_code, tag) in self.trace, f"{key} logs {tag:#x}")

    def _v_mig_ci_query(self) -> None:
        self.reset(); self.wb(GPU + 0x92D, 0)
        self.check((self.call("_nv057791rm", SUBDEV, PARAM) & 0xFFFFFFFF) == STATUS_INVALID_STATE, "gv100 -> 0x40")
        # Full path calling _nv041774rm NATIVELY (not mocked!), with dedup + 1 filtered + 2 kept.
        self._reset_mig_ci()
        self.wd(PARAM, 3)  # swizzle_id=3
        self.wd(MIG_TBL, 1); self.wd(MIG_TBL + 8, 3); self.wd(MIG_TBL + 8 + 0x10, 4); self.wd(MIG_TBL + 8 + 0x1C, 7)
        self.wd(SUB_140_VT + 0x48, 0x1111)
        self.wd(SUB_140_48 + 0x10, 0x2222)
        self.wd(MIG_CI_TBL, 4)
        # Layout in MIG_CI_TBL + 0x18*i: +4 flag, +8 profile, +0xc f0c, +0x10 f10, +0x14 f14, +0x18 f18
        # Distinct nonzero flags (1, 2, 0, 3) uniquely identify each record in the ordered _nv041715rm trace.
        for i, (fl, prof, f0c, f10, f14, f18) in enumerate((
            (1, 0x11, 2, 0xA0, 3, 2),  # kept -> out[0]
            (2, 0x11, 2, 0xB0, 3, 2),  # duplicate of out[0] (flag!=0, prof/f0c/f14 match) -> skipped before _nv041715rm
            (0, 0x12, 1, 0xC0, 2, 1),  # _nv041715rm ok flag = 0 -> skipped
            (3, 0x13, 1, 0xD0, 1, 1),  # kept -> out[1]
        )):
            base = MIG_CI_TBL + 0x18 * i
            self.wb(base + 4, fl); self.wd(base + 8, prof); self.wd(base + 0xC, f0c)
            self.wd(base + 0x10, f10); self.wd(base + 0x14, f14); self.wd(base + 0x18, f18)
        self.state["nv041715_rets"] = [0, 0, 0]
        self.state["nv041715_ok"] = [1, 0, 1]
        self.check((self.call("_nv057791rm", SUBDEV, PARAM) & 0xFFFFFFFF) == STATUS_OK, "ci query ok")
        nv041715_trace = [t for t in self.trace if t[0] == "nv041715"]
        self.check(
            nv041715_trace == [
                ("nv041715", 1, 0x1111, 0x2222),
                ("nv041715", 0, 0x1111, 0x2222),
                ("nv041715", 3, 0x1111, 0x2222),
            ],
            f"dedup must skip entry 1 (flag=2) before _nv041715rm: {nv041715_trace}",
        )
        self.check(self.rd(PARAM + 4) == 2, f"out count expected 2 got {self.rd(PARAM + 4)}")
        self.check((self.rb(PARAM + 8), self.rd(PARAM + 0xC), self.rd(PARAM + 0x14)) == (1, 0x11, 0xA0), "out[0]")
        self.check((self.rb(PARAM + 0x1C), self.rd(PARAM + 0x20), self.rd(PARAM + 0x28)) == (3, 0x13, 0xD0), "out[1]")
        # Missing swizzle_id -> native _nv041774rm returns 0x57.
        self._reset_mig_ci()
        self.wd(PARAM, 99); self.wd(MIG_TBL, 0)
        self.check((self.call("_nv057791rm", SUBDEV, PARAM) & 0xFFFFFFFF) == STATUS_NOT_FOUND, "missing gi -> 0x57")
        # _nv041776rm hit skips native _nv041774rm fallback.
        self._reset_mig_ci()
        self.wq(GI_DESC, GI_DESC + 0x100); self.wd(GI_DESC + 0x110, 4); self.wd(GI_DESC + 0x11C, 7)
        self.wd(MIG_CI_TBL, 0)
        self.state["nv041776_ret"] = 0
        before_41774 = self.entry_counts["_nv041774rm"]
        self.check((self.call("_nv057791rm", SUBDEV, PARAM) & 0xFFFFFFFF) == STATUS_OK, "41776 hit ok")
        self.check(self.entry_counts["_nv041774rm"] == before_41774 and self.rd(PARAM + 4) == 0, "41776 skips 41774")
        # count=9 > 8 logs 0x2199 and continues.
        self._reset_mig_ci()
        self.wd(PARAM, 3); self.wd(MIG_TBL, 1); self.wd(MIG_TBL + 8, 3); self.wd(MIG_CI_TBL, 9)
        self.state["nv041715_rets"] = [0] * 9; self.state["nv041715_ok"] = [0] * 9
        self.check((self.call("_nv057791rm", SUBDEV, PARAM) & 0xFFFFFFFF) == STATUS_OK, "count>8 still ok")
        self.check(("diag", "_nv046745rm", 0x2199) in self.trace, "count>8 logs 0x2199")
        visits = sum(t[0] == "nv041715" for t in self.trace)
        self.check(visits == 9, f"count>8 visits all records, got {visits}")

    def _v_nv057844(self) -> None:
        self.reset(); self.wb(GPU + 0xE00, 1)
        self.check((self.call("_nv057844rm", SUBDEV, OUTBUF) & 0xFFFFFFFF) == STATUS_NOT_SUPPORTED, "e00=1 -> 0x56")
        self.reset(); self.state["nv054248_ret"] = 0
        self.check((self.call("_nv057844rm", SUBDEV, OUTBUF) & 0xFFFFFFFF) == STATUS_NOT_READY, "54248=0 -> 0x2f")
        self.reset(); self.state["nv054113_ret"] = 0
        self.check((self.call("_nv057844rm", SUBDEV, OUTBUF) & 0xFFFFFFFF) == STATUS_NOT_READY, "54113=0 -> 0x2f")
        # Cached source copies 0xe4 bytes and repacks 0x1c -> 0x18 stride.
        payload = bytearray(0xE4)
        for i in range(2):
            base = i * 0x1C
            payload[base:base + 12] = bytes([0x10 + i + j for j in range(12)])
            struct.pack_into("<III", payload, base + 12, 0x100 + i, 0x200 + i, 0x300 + i)
        struct.pack_into("<I", payload, 0xE0, 2)
        self.reset(); self.wq(CACHED_SRC + 0x28, CACHED_BLOB); self.uc.mem_write(CACHED_BLOB, bytes(payload))
        self.check((self.call("_nv057844rm", SUBDEV, OUTBUF) & 0xFFFFFFFF) == STATUS_OK, "cached ok")
        self.check(
            any(t[0] == "memcpy" and t[2] == 0xE4 for t in self.trace),
            f"cached path must record 0xe4-byte memcpy: {self.trace}",
        )
        self.check(
            not any(t[0] == "gsp_rpc" for t in self.trace),
            f"cached path must not invoke gsp_rpc: {self.trace}",
        )
        self._check_nv057844_repack("cached")
        # GSP RPC fallback (cached_src == 0) sends 0x20800aa2.
        self.reset(); self.state.update({"cached_src": 0, "rpc_payload": bytes(payload)})
        self.check((self.call("_nv057844rm", SUBDEV, OUTBUF) & 0xFFFFFFFF) == STATUS_OK, "rpc ok")
        self.check(any(t[0] == "gsp_rpc" and t[1] == 0x20800AA2 and t[2] == 0xE4 for t in self.trace), "rpc 0x20800aa2")
        self._check_nv057844_repack("rpc")
        self.reset(); self.state.update({"cached_src": 0, "rpc_ret": STATUS_BUSY})
        self.check((self.call("_nv057844rm", SUBDEV, OUTBUF) & 0xFFFFFFFF) == STATUS_BUSY, "rpc fail prop")
        self.check(("diag", "_nv046752rm", 4, STATUS_BUSY, 0x43) in self.trace, "rpc fail logs 0x43")
        # count == 9 is still accepted (the 9th 0x1c-byte record overlaps +0xe0 and runs past 0xe4).
        edge = bytearray(0xE4); struct.pack_into("<I", edge, 0xE0, 9)
        tail = bytes(range(0xA0, 0xB4))
        self.reset(); self.state.update({"cached_src": 0, "rpc_payload": bytes(edge), "rpc_tail": tail})
        self.check((self.call("_nv057844rm", SUBDEV, OUTBUF) & 0xFFFFFFFF) == STATUS_OK, "count=9 -> ok")
        self.check("rpc_tail_addr" in self.state, "count=9 seeded rpc_tail at out_p + 0xe4")
        self.check(
            any(t[:3] == ("gsp_rpc", 0x20800AA2, 0xE4) for t in self.trace),
            "count=9 rpc 0x20800aa2 len 0xe4",
        )
        self.check(self.rd(OUTBUF + 0xD8) == 9, "count=9 repack count")
        self.check(
            bytes(self.uc.mem_read(OUTBUF + 8 * 0x18, 0x18)) == struct.pack("<I", 9) + tail,
            "count=9 9th record bytes overlap +0xe0 and spill past +0xe4",
        )
        # count > 9 -> 0x40.
        bad = bytearray(0xE4); struct.pack_into("<I", bad, 0xE0, 10)
        self.reset(); self.state.update({"cached_src": 0, "rpc_payload": bytes(bad)})
        self.check((self.call("_nv057844rm", SUBDEV, OUTBUF) & 0xFFFFFFFF) == STATUS_INVALID_STATE, "count=10 -> 0x40")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=None, help="Path to 580.178.04 nv-kernel.o_binary")
    parser.add_argument("--no-verify", action="store_true", help="Skip SHA-256 verification")
    parser.add_argument(
        "--skip-if-missing",
        action="store_true",
        help="Exit 0 if the specified, env-var, or auto-detected reference binary is absent",
    )
    args = parser.parse_args()
    binary = args.binary if args.binary is not None else resolve_580_binary()
    if not binary.exists():
        msg = f"reference 580.178.04 binary not found: {binary}"
        if args.skip_if_missing:
            print(f"SKIP: {msg}")
            return 0
        print(f"ERROR: {msg}", file=sys.stderr)
        return 1
    if not binary.is_file():
        print(f"ERROR: reference 580.178.04 binary path is not a regular file: {binary}", file=sys.stderr)
        return 1
    if not args.no_verify:
        verify_580_binary(binary, REFERENCE_580_SHA256)
    total = RcRecoveryOracle(binary).run_all()
    print(f"OK: {total} rc_recovery helper binary oracle checks passed ({len(ROOTS)} functions)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
