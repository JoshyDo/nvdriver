#!/usr/bin/env python3
"""Extract the actually selected580 GV100 GR netlist; no target execution."""
import hashlib
import json
from pathlib import Path
import struct
import sys
import zlib

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'tools') not in sys.path:
    sys.path.insert(0, str(ROOT / 'tools'))

from _elf64_reader import (
    EXPECTED_RM_OBJECT_SHA256,
    Elf64Relocatable,
    find_rm_object,
    verify_rm_object_sha256,
)


def parse_records(data, fw_files):
    if len(data) < 8:
        raise SystemExit(f'truncated netlist header: len={len(data)}')
    word, count = struct.unpack_from('<II', data)
    if count != 38 or 8 + count * 12 > len(data):
        raise SystemExit(f'unexpected netlist header: count={count} len={len(data)}')

    records = []
    for i in range(count):
        kind, length, start = struct.unpack_from('<III', data, 8 + i * 12)
        if start + length > len(data):
            raise SystemExit(f'netlist record {i} out of bounds: {start}+{length} > {len(data)}')
        blob = data[start:start + length]
        records.append({
            'id': kind,
            'bytes': length,
            'offset': start,
            'sha256': hashlib.sha256(blob).hexdigest(),
            'exact_whole_installed_file_matches': [str(fw) for fw in fw_files if blob == fw.read_bytes()],
        })
    return word, records


def main() -> None:
    obj_path = find_rm_object()
    sha = verify_rm_object_sha256(obj_path, EXPECTED_RM_OBJECT_SHA256)

    selection = json.loads((ROOT / 'reports/native-gr-hal-selection.json').read_text(encoding='utf-8'))
    if not any(m['offset'] == '0x12b8' and m['symbol'] == '_nv032830rm' for m in selection['cases'][0]['methods']):
        raise SystemExit('reports/native-gr-hal-selection.json does not confirm 0x12b8 -> _nv032830rm')

    elf = Elf64Relocatable.from_path(obj_path)
    rodata_idx = elf.section_index('.rodata')
    raw = elf.section_data(rodata_idx)
    syms = elf.symbols()
    desc_off = 0x1148528 - 0x111D660
    if len(raw) < desc_off + 20:
        raise SystemExit('truncated netlist descriptor in .rodata')
    size, stored = struct.unpack_from('<II', raw, desc_off)
    flags, = struct.unpack_from('<I', raw, desc_off + 16)

    rels = [r for r in elf.relocations('.rela.rodata') if r[0] == desc_off + 8]
    if len(rels) != 1:
        raise SystemExit(f'expected 1 relocation at .rodata+0x{desc_off + 8:x}, found {len(rels)}')
    _, r_sym, _, r_addend = rels[0]
    symbol = syms[r_sym]
    if symbol['st_shndx'] != rodata_idx:
        raise SystemExit(f'unexpected relocation section index {symbol["st_shndx"]} != {rodata_idx}')
    offset = symbol['st_value'] + r_addend
    if offset < 0 or offset + stored > len(raw):
        raise SystemExit(f'packed netlist range [0x{offset:x}..0x{offset + stored:x}] out of .rodata bounds')
    packed = raw[offset:offset + stored]

    decoder = zlib.decompressobj(-15)
    data = decoder.decompress(packed, size + 1)
    if not decoder.eof or len(data) != size:
        raise SystemExit(f'netlist decompression failed: eof={decoder.eof} len={len(data)} expected={size}')

    fw_dir = Path('/lib/firmware/nvidia/gv100/gr')
    fw_files = sorted(fw_dir.glob('*.bin')) if fw_dir.is_dir() else []
    word, records = parse_records(data, fw_files)

    out = ROOT / 'analysis/gr-580'
    out.mkdir(parents=True, exist_ok=True)
    (out / 'gv100-netlist.packed').write_bytes(packed)
    (out / 'gv100-netlist.bin').write_bytes(data)

    report = {
        'scope': (
            'Selected GR12b8->032830->descriptor01148528, decoded by independent zlib. '
            'Original033300 calls017879 to decode; original032983 consumes the count at4 '
            'and12-byte id/size/offset records from8. Region meanings beyond exact whole-file '
            'matches remain consumer-dependent. No authentication, hardware boot, Rust decoder '
            'parity or GR initialization proven by extraction.'
        ),
        'policy_condition': (
            'Original033300 normal-container branch, index3 and emptymanager slot. '
            'Physical runtime branch selection/authentication is not observed here.'
        ),
        'artifact_sha256': sha,
        'HAL_selection': 'reports/native-gr-hal-selection.json',
        'descriptor_mapped_address': '0x1148528',
        'descriptor_file_offset_in_rodata': desc_off,
        'stored_offset_in_rodata': offset,
        'decoded_size': size,
        'stored_bytes': stored,
        'descriptor_flags': flags,
        'header_word0': word,
        'region_count': len(records),
        'decoded_file': str(out / 'gv100-netlist.bin'),
        'packed_file': str(out / 'gv100-netlist.packed'),
        'decoded_sha256': hashlib.sha256(data).hexdigest(),
        'packed_sha256': hashlib.sha256(packed).hexdigest(),
        'records': records,
    }
    report_path = ROOT / 'reports/gv100-gr-netlist.json'
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'decoded_bytes': len(data), 'region_count': len(records), 'decoded_file': report['decoded_file']}))


if __name__ == '__main__':
    main()
