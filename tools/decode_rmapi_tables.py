#!/usr/bin/env python3
"""Decode the RM API resource list and the NVOC exported control tables from a closed `nv-kernel.o_binary`.

    python3 tools/decode_rmapi_tables.py OBJ --check-dossier          # 580.178.04: must reproduce the dossier
    python3 tools/decode_rmapi_tables.py OBJ --out tables.json         # e.g. 615.71.09

Layouts (analysis/closed-driver-580/rmapi-userspace.md 2.3 and the dossier's `class_table` entry):

  resource list   .data, 56-byte records: externalClassId u32 +0, internal NVOC classId u32 +4, pClassInfo +8,
                  allocParamSize u32 +0x10, bParamRequired u8 +0x14, bMultiInstance u8 +0x15, bAnyParent u8 +0x16,
                  pParentList +0x18 (u32 internal ids, 0-terminated), freePriority u32 +0x20, flags u32 +0x24
  NVOC_CLASS_DEF  size u32 +0, classId u32 +4, pExportInfo +0x20 -> {numEntries u32 +0, pExportEntries +8}
  exported method 32 bytes: pFunc +0, flags u32 +8, accessRight u32 +0xc, methodId u32 +0x10, paramSize u32 +0x14
  (open-kernel builds keep the debug strings: NVOC_CLASS_INFO.name moves the class-def pointers by 8, and each
  exported method carries a `func` string pointer, 40 bytes)

Pointers in a relocatable object are zero in the section bytes and live in `.rela.*`; they are resolved here to
(section, offset). The resource list is found as the longest run of records whose pClassInfo points at a class def
carrying the record's own internal classId, so no per-version offset is needed.
"""
import argparse
import hashlib
import io
import json
import re
from pathlib import Path
import struct
import sys

from elftools.elf.elffile import ELFFile
from elftools.elf.relocation import RelocationSection

ROOT = Path(__file__).resolve().parents[1]
DOSSIER = ROOT / "analysis/closed-driver-580/rmapi-userspace.json"
REC = 56


class Obj:
    def __init__(self, path):
        # one read: the digest and the parse are of the same bytes
        self.raw = Path(path).read_bytes()
        self.sha256 = hashlib.sha256(self.raw).hexdigest()
        self.elf = ELFFile(io.BytesIO(self.raw))
        self.data = {}
        self.rel = {}  # section name -> {offset: (target section name, target offset, symbol name)}
        symtab = self.elf.get_section_by_name(".symtab")
        self.syms = list(symtab.iter_symbols())
        secs = list(self.elf.iter_sections())
        for s in secs:
            if not isinstance(s, RelocationSection):
                continue
            tgt = secs[s["sh_info"]].name
            m = self.rel.setdefault(tgt, {})
            for r in s.iter_relocations():
                sym = self.syms[r["r_info_sym"]]
                shndx = sym["st_shndx"]
                if not isinstance(shndx, int):
                    m[r["r_offset"]] = (None, r["r_addend"], sym.name)
                    continue
                m[r["r_offset"]] = (secs[shndx].name, sym["st_value"] + r["r_addend"], sym.name)
        self.secs = {s.name: s for s in secs}
        # names of symbols defined at (section, offset), for class defs and handlers
        self.at = {}
        for sym in self.syms:
            if isinstance(sym["st_shndx"], int) and sym.name and sym["st_shndx"] < len(secs):
                self.at.setdefault((secs[sym["st_shndx"]].name, sym["st_value"]), sym.name)

    def bytes(self, sec):
        if sec not in self.data:
            self.data[sec] = self.secs[sec].data()
        return self.data[sec]

    def u32(self, sec, off):
        return struct.unpack_from("<I", self.bytes(sec), off)[0]

    def ptr(self, sec, off):
        return self.rel.get(sec, {}).get(off)

    def export_entries(self, csec, coff, num, arr, size):
        """The (section, offset) of each of `num` exported-method records of the class def at (csec, coff): a
        positive count needs a resolved entries pointer and the bytes of every record."""
        if num == 0:
            return []
        where = self.at.get((csec, coff), f"{csec}+{coff:#x}")
        if not arr or arr[0] is None or arr[0] not in self.secs:
            raise SystemExit(f"{where}: {num} exported methods but no resolved entries pointer")
        if arr[1] < 0 or arr[1] + size * num > len(self.bytes(arr[0])):
            raise SystemExit(f"{where}: {num} exported methods of {size} bytes do not fit in {arr[0]}")
        return [(arr[0], arr[1] + size * k) for k in range(num)]


def find_resource_list(o):
    best = (0, 0, None)
    tied = []
    for sec in [n for n in o.secs if n.startswith(".data")]:
        rel = o.rel.get(sec, {})
        b = o.bytes(sec)
        for start in sorted(rel):
            if start < 8:
                continue
            base = start - 8
            n = 0
            while base + (n + 1) * REC <= len(b):
                p = rel.get(base + n * REC + 8)
                if not p or p[0] is None or p[0] not in o.secs or o.secs[p[0]]["sh_type"] == "SHT_NOBITS":
                    break
                # the classId read at p[1] + 4 must lie inside the section: a relocation into its last bytes, or one
                # before its start (a negative addend; unpack_from would count it from the end), is no class
                if p[1] < 0 or p[1] + 8 > len(o.bytes(p[0])):
                    break
                if o.u32(p[0], p[1] + 4) != o.u32(sec, base + n * REC + 4):
                    break
                n += 1
            if n > best[0]:
                best = (n, base, sec)
                tied = []
            elif n == best[0] and n and (sec, base) != (best[2], best[1]):
                tied.append((sec, base))
    # the list is the longest run; two runs of that length leave it unidentified
    if tied:
        runs = ", ".join(f"{s}+{b:#x}" for s, b in [(best[2], best[1])] + tied)
        raise SystemExit(f"resource list ambiguous: runs of {best[0]} records at {runs}")
    return best


def decode(path):
    o = Obj(path)
    count, base, sec = find_resource_list(o)
    classes, class_defs = [], {}
    for i in range(count):
        off = base + i * REC
        ext, internal = struct.unpack_from("<II", o.bytes(sec), off)
        csec, coff, _ = o.ptr(sec, off + 8)
        psize, req, multi, anyp = struct.unpack_from("<IBBB", o.bytes(sec), off + 0x10)
        freep, flags = struct.unpack_from("<II", o.bytes(sec), off + 0x20)
        rights = o.u32(sec, off + 0x30)
        parents = []
        pl = o.ptr(sec, off + 0x18)
        # no relocation: no parent list; a relocation whose target is not a section of the object is a list that
        # cannot be read, not an empty one
        if pl and (pl[0] not in o.secs or o.secs[pl[0]]["sh_type"] == "SHT_NOBITS"):
            raise SystemExit(f"resource {ext:#x}: parent list pointer does not resolve ({pl[2] or '?'})")
        if pl:
            psec, poff, _ = pl
            end = len(o.bytes(psec))
            if poff < 0 or poff + 4 > end:
                raise SystemExit(f"resource {ext:#x}: parent list pointer outside {psec} ({poff:#x})")
            for pos in range(poff, end - 3, 4):
                v = o.u32(psec, pos)
                if v == 0:
                    break
                parents.append(v)
            else:
                raise SystemExit(f"resource {ext:#x}: unterminated parent list in {psec}")
        classes.append({"ext": ext, "internal": internal, "param_size": psize, "required": req,
                        "multi_instance": multi, "any_parent": anyp, "flags": flags, "free_priority": freep,
                        "parents": parents, "rights_count": rights, "classdef": o.at.get((csec, coff), f"{csec}+{coff:#x}")})
        class_defs[(csec, coff)] = internal
    # NVOC_CLASS_DEF: classInfo {size, classId, providerId[, name]} then objCreatefn, pCastInfo, pExportInfo. The
    # proprietary build has no `name` (objCreatefn +0x10, a .text pointer); the open-kernel build keeps it (a string
    # pointer at +0x10), which moves the three pointers by 8.
    first = next(iter(class_defs))
    p10 = o.ptr(first[0], first[1] + 0x10)
    shift = 0 if p10 and p10[0] and p10[0].startswith(".text") else 8
    methods = []
    for (csec, coff), cid in sorted(class_defs.items(), key=lambda kv: kv[1]):
        ex = o.ptr(csec, coff + 0x20 + shift)
        if not ex or ex[0] is None:
            continue
        num = o.u32(ex[0], ex[1])
        arr = o.ptr(ex[0], ex[1] + 8)
        # NVOC_EXPORTED_METHOD_DEF: 32 bytes; 40 with the debug `func` string (NV_PRINTF_STRINGS_ALLOWED,
        # the same builds that keep NVOC_CLASS_INFO.name)
        for rsec, roff in o.export_entries(csec, coff, num, arr, 32 + shift):
            flags, access, mid, size = struct.unpack_from("<IIII", o.bytes(rsec), roff + 8)
            fn = o.ptr(rsec, roff)
            handler = None
            if fn:
                handler = fn[2] or o.at.get((fn[0], fn[1]))
            methods.append({"id": mid, "flags": flags, "access": access, "size": size, "class": cid,
                            "classdef": o.at.get((csec, coff), ""), "handler": handler})
    # Classes that are only ancestors (in no resource record) can export methods too (e.g. Memory 0x41xxxx,
    # ProfilerBase 0xb0ccxxxx); objGetExportedMethodDef walks every relative of the object's class. They are kept
    # apart from `methods` (the dossier's set).
    ancestor_defs = {}
    for (csec, coff) in class_defs:
        ci = o.ptr(csec, coff + 0x18 + shift)
        if not ci or not ci[0]:
            continue
        for j in range(o.u32(ci[0], ci[1])):
            rt = o.ptr(ci[0], ci[1] + 8 + 8 * j)
            cd = o.ptr(rt[0], rt[1])
            if (cd[0], cd[1]) not in class_defs:
                ancestor_defs[(cd[0], cd[1])] = o.u32(cd[0], cd[1] + 4)
    ancestor_methods = []
    for (csec, coff), cid in sorted(ancestor_defs.items(), key=lambda kv: kv[1]):
        ex = o.ptr(csec, coff + 0x20 + shift)
        if not ex or ex[0] is None:
            continue
        num = o.u32(ex[0], ex[1])
        arr = o.ptr(ex[0], ex[1] + 8)
        for rsec, roff in o.export_entries(csec, coff, num, arr, 32 + shift):
            flags, access, mid, size = struct.unpack_from("<IIII", o.bytes(rsec), roff + 8)
            fn = o.ptr(rsec, roff)
            ancestor_methods.append({"id": mid, "flags": flags, "access": access, "size": size, "class": cid,
                                     "classdef": o.at.get((csec, coff), ""),
                                     "handler": (fn[2] or o.at.get((fn[0], fn[1]))) if fn else None})
    defs = []
    for (csec, coff), cid in class_defs.items():
        # NVOC_CASTINFO at +0x18: {numRelatives u32 +0; const NVOC_RTTI *relatives[] +8}; NVOC_RTTI: {pClassDef +0,
        # dtor +8, offset u32 +0x10}. The class itself is one of its relatives; the rest are its ancestors.
        ancestors, dtor = [], None
        ci = o.ptr(csec, coff + 0x18 + shift)
        if ci and ci[0]:
            for j in range(o.u32(ci[0], ci[1])):
                rt = o.ptr(ci[0], ci[1] + 8 + 8 * j)
                cd = o.ptr(rt[0], rt[1])
                rid = o.u32(cd[0], cd[1] + 4)
                if (cd[0], cd[1]) == (csec, coff):
                    d = o.ptr(rt[0], rt[1] + 8)
                    dtor = (d[2] or o.at.get((d[0], d[1]))) if d else None
                else:
                    ancestors.append(rid)
        cr = o.ptr(csec, coff + 0x10 + shift)
        defs.append({"sym": o.at.get((csec, coff), ""), "classId": cid, "object_size": o.u32(csec, coff),
                     "create": (cr[2] or o.at.get((cr[0], cr[1]))) if cr else None, "dtor": dtor,
                     "ancestors": ancestors, "num_methods": sum(1 for m in methods if m["class"] == cid)})
    return {"object": str(path), "sha256": o.sha256, "class_def_name_field": bool(shift),
            "resource_list": {"section": sec, "offset": base, "count": count},
            "classes": classes, "class_defs": defs, "methods": methods, "ancestor_methods": ancestor_methods}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("obj")
    ap.add_argument("--out")
    ap.add_argument("--check-dossier", action="store_true")
    ap.add_argument("--names", help="open-gpu-kernel-modules tree of the same version: NVOC class names by classId")
    args = ap.parse_args()
    t = decode(args.obj)
    if args.names:
        ids = {}
        for h in (Path(args.names) / "src/nvidia/generated").glob("g_*_nvoc.h"):
            for name, cid in re.findall(r"#define __nvoc_class_id_(\w+) (0x[0-9a-fA-F]+)", h.read_text(errors="replace")):
                ids[int(cid, 16)] = name
        for c in t["class_defs"]:
            c["name"] = ids.get(c["classId"])
        for c in t["classes"]:
            c["internal_name"] = ids.get(c["internal"])
    rl = t["resource_list"]
    print(f"{t['sha256']}: resource list {rl['section']}+{rl['offset']:#x}, {rl['count']} records, "
          f"{len(t['methods'])} methods, {len(t['ancestor_methods'])} more in ancestor-only classes, "
          f"{'open-kernel' if t['class_def_name_field'] else 'proprietary'} class-def layout")
    if args.out:
        Path(args.out).write_text(json.dumps(t, indent=0))
    if not args.check_dossier:
        return 0
    d = json.loads(DOSSIER.read_text())
    ids = {c["name"]: c["classId"] for c in d["class_defs"]}
    want_m = sorted((m, h, f, a, s, ids[o] if o in ids else int(o, 16)) for m, h, f, a, s, o, _n in d["methods"])
    got_m = sorted((m["id"], m["handler"], m["flags"], m["access"], m["size"], m["class"]) for m in t["methods"])
    keys = ("ext", "internal", "param_size", "required", "multi_instance", "any_parent", "flags",
            "free_priority", "parents", "classdef")
    want_c = [tuple(json.dumps(c[k]) for k in keys) for c in d["classes"]]
    got_c = [tuple(json.dumps(c[k]) for k in keys) for c in t["classes"]]
    dk = ("sym", "classId", "object_size", "create", "dtor", "ancestors", "num_methods")
    want_d = sorted(json.dumps([c[k] for k in dk]) for c in d["class_defs"])
    got_d = sorted(json.dumps([c[k] for k in dk]) for c in t["class_defs"])
    print(f"dossier: class defs {'equal' if want_d == got_d else 'DIFFER'} ({len(want_d)})")
    for e in sorted(set(want_d) ^ set(got_d))[:6]:
        print("   ", "dossier" if e in set(want_d) else "decoded", e)
    # required-rights counts: the generated resource table (tools/generate_resources.py, same 580 object)
    rs = (ROOT / "src/nvidia/src/resources.rs").read_text()
    want_r = [(int(c, 16), int(n)) for c, n in re.findall(r"class: (0x[0-9a-f]+),.*?required_rights_count: (\d+)", rs, re.S)]
    got_r = [(c["ext"], c["rights_count"]) for c in t["classes"]]
    print(f"resources.rs: rights counts {'equal' if want_r == got_r else 'DIFFER'} ({len(want_r)})")
    ok = want_r == got_r and want_m == got_m and want_c == got_c and want_d == got_d and t["sha256"] == d["source"]["sha256"]
    print(f"dossier: methods {'equal' if want_m == got_m else 'DIFFER'} ({len(want_m)}), resource list "
          f"{'equal' if want_c == got_c else 'DIFFER'} ({len(want_c)}), object digest "
          f"{'equal' if t['sha256'] == d['source']['sha256'] else 'DIFFERS'}")
    if want_m != got_m:
        for e in sorted(set(want_m) ^ set(got_m))[:10]:
            print("   ", "dossier" if e in set(want_m) else "decoded", e)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
