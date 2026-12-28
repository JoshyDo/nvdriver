"""Shared setup of the original-instruction harnesses for the GV100 PMU class.

Executed with exec() by tools/check_gpu_pmu_ls_start_binary.py and
tools/check_gpu_pmu_fbq_binary.py (it is not a program of its own).  It runs
tools/check_gpu_acr_load_binary.py unchanged up to the end of its traced V100
Load case and then adds the fixtures the PMU class needs.  See the docstrings
of the two harnesses for what is original code and what is fixture.
"""
import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gpu_pmu_oracle_check import require  # noqa: E402

import unicorn.x86_const as X86

_ACR = Path(__file__).resolve().with_name("check_gpu_acr_load_binary.py")
_source = _ACR.read_text()
_marker = 'if "--traced" in sys.argv:'
require(_marker in _source)
_prefix = _source[:_source.index(_marker)]
_write_marker = '(ROOT / "target/gpu-stage").mkdir('
if _write_marker in _prefix:
    _prefix = _prefix[:_prefix.index(_write_marker)]
_PMU_ORIGINAL_ENV = True
_saved_file, __file__ = __file__, str(_ACR)
# Look up names from the executed slice in its live namespace.
_pmu_env = globals()
exec(compile(_prefix, str(_ACR), "exec"), globals())  # noqa: S102
__file__ = _saved_file

calls, asserts, diag = [], [], []
knobs = dict(freq=540000, clk_status=0, fuse_status=0x56, fuse_value=0, fs13=0, fs7=0)
pmu_vm = {"first": True}
irq = {"pending": [], "entry": None}
clock = [1000]


def _entered(emu, address, size, unused):
    name = _pmu_env['entries'].get(address - _pmu_env['TEXT'])
    if name:
        calls.append(name)


_pmu_env['cpu'].hook_add(_pmu_env['UC_HOOK_BLOCK'], _entered)


def sym(name):
    return _pmu_env['address_of'](_pmu_env['by_name'][name])


def fixture(size=0x1000):
    address = _pmu_env['heap'][0]
    _pmu_env['heap'][0] += (size + 0x3f) & ~0x1f
    require(_pmu_env['heap'][0] < _pmu_env['HEAP'] + _pmu_env['HEAP_BYTES'])
    _pmu_env['cpu'].mem_write(address, bytes(size))
    return address


def vslot(target, offset):
    return _pmu_env['entries'].get(_pmu_env['pointer'](_pmu_env['pointer'](target) + offset) - _pmu_env['TEXT'])


def transcript_numbered(first, last):
    out = []
    for number in range(first, last + 1):
        kind, offset, value, unused = _pmu_env['TRANSCRIPT_LINES'][number - 1].split()
        if int(offset, 16) not in _pmu_env['SERVICE_REGISTERS']:
            out.append((number, f"{kind.lower()}:{int(offset, 16):x}:{int(value, 16):x}"))
    return out


def conditional(name, function):
    """A fixture that answers only some calls; the others run the original."""
    def handler(emu, address, size, unused):
        a = [emu.reg_read(register) for register in _pmu_env['ARGUMENTS']]
        result = function(a)
        if result is not None:
            _pmu_env['leave'](emu, result)
    _pmu_env['cpu'].hook_add(_pmu_env['UC_HOOK_CODE'], handler, begin=_pmu_env['text'](name), end=_pmu_env['text'](name))


def continue_in(emu, name, *arguments):
    """Leave a fixture by entering an original function with the fixture's return address."""
    for register, value in zip(_pmu_env['ARGUMENTS'], arguments, strict=False):
        emu.reg_write(register, value)
    emu.reg_write(_pmu_env['UC_X86_REG_RIP'], _pmu_env['text'](name))


# The fixture GPU has no class information: casts of it give the fixture's
# chip owner, RM owner or the GPU itself, as the original's casts would.
conditional("_nv005245rm", lambda a: None if a[0] != _pmu_env['GPU'] else _pmu_env['CHIP'] if a[1] == sym("_nv002957rm")
            else _pmu_env['RM'] if a[1] == sym("_nv003247rm") else _pmu_env['GPU'])


@_pmu_env['hook']("_nv049086rm")
def ancestor(a, low):
    require(low[1] in (0x7ef3cb, 0x74bc71), hex(low[1]))
    return _pmu_env['GPU']


@_pmu_env['hook']("_nv053907rm")
def register_read(a, low):
    require((a[0], low[1], low[2]) == (_pmu_env['GPU'] + 0x4120, 0, 0), a)
    values = _pmu_env['state']["reads"].get(low[3])
    require(values, f"unexpected read {low[3]:#x}")
    value = values.pop(0) if len(values) > 1 else values[0]
    _pmu_env['emit'](f"r:{low[3]:x}:{value:x}")
    return value


@_pmu_env['hook']("_nv028817rm")
def falcon_on_gpu(a, low):
    require(a[0] == _pmu_env['GPU'])
    return _pmu_env['pointer'](a[1] + 0x18)


@_pmu_env['hook']("_nv046744rm")
def assertion(a, low):
    asserts.append((_pmu_env['function_at'](_pmu_env['pointer'](_pmu_env['cpu'].reg_read(_pmu_env['RSP']))), low[0]))
    _pmu_env['emit'](f"as:{low[0]:x}")
    return 0


@_pmu_env['hook']("_nv047869rm", "_nv047868rm")
def diagnostic_record(a, low):
    diag.append((_pmu_env['function_at'](_pmu_env['pointer'](_pmu_env['cpu'].reg_read(_pmu_env['RSP']))), low[1]))
    _pmu_env['diagnostics'][0] += 1
    return 0


@_pmu_env['hook']("_nv031034rm")
def feature_state(a, low):
    value = knobs.get(f"fs{low[1]:x}", 0)
    _pmu_env['emit'](f"fs:{low[1]:x}:{low[2]:x}:{value:x}")
    return value


@_pmu_env['hook']("_nv043696rm")
def sub_descriptor(a, low):
    _pmu_env['q'](a[0], _pmu_env['new_descriptor'](a[4], 0, 1, 2, 0, 0, parent=a[1], offset=a[3]))
    _pmu_env['emit'](f"sd:{a[3]:x}:{a[4]:x}")
    return 0


@_pmu_env['hook']("_nv030645rm")
def child_iteration(a, low):
    _pmu_env['emit'](f"ci:{low[2]:x}")
    return 0


@_pmu_env['hook']("_nv053004rm")
def notification(a, low):
    _pmu_env['emit'](f"n:{low[1]:x}")
    return 0


@_pmu_env['hook']("_nv039553rm")
def bus_flush_all(a, low):
    _pmu_env['emit']("kf")
    return 0


@_pmu_env['service']("KernelBus+4a8")
def bus_4a8(a, low):
    _pmu_env['emit'](f"kb:{low[2]:x}")
    return 0


@_pmu_env['service']("GCX+258 object, vtable +30")
def gcx_child_30(a, low):
    _pmu_env['emit']("gx")
    return 0


@_pmu_env['service']("ClockManager+198")
def clock_198(a, low):
    _pmu_env['emit'](f"ck:{low[2]:x}:{knobs['clk_status']:x}:{knobs['freq']:x}")
    if not knobs["clk_status"]:
        _pmu_env['d'](a[3], knobs["freq"])
    return knobs["clk_status"]


@_pmu_env['service']("OBJFUSE+150")
def fuse_150(a, low):
    _pmu_env['emit'](f"fu:{knobs['fuse_status']:x}:{knobs['fuse_value']:x}")
    _pmu_env['b'](a[2], knobs["fuse_value"])
    return knobs["fuse_status"]


@_pmu_env['service']("PMU+308, executed earlier by the image harness")
def pmu_308(a, low):
    return 0


def _monotonic(a, low):
    clock[0] += 1000
    return clock[0]


_pmu_env['hooks'][_pmu_env['address_of'](_pmu_env['by_name']["os_get_monotonic_time_ns_hr"])] = ("os_get_monotonic_time_ns_hr",
                                                             _monotonic)

for _name in ("rbx", "rcx", "rsi", "rdi", "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"):
    _symbol = "__x86_indirect_thunk_" + _name
    if _symbol in _pmu_env['by_name'] and _pmu_env['address_of'](_pmu_env['by_name'][_symbol]) not in _pmu_env['installed']:
        _address = _pmu_env['address_of'](_pmu_env['by_name'][_symbol])
        _register = getattr(X86, "UC_X86_REG_" + _name.upper())
        _pmu_env['hooks'][_address] = (_symbol, None)
        _pmu_env['installed'][_address] = _pmu_env['cpu'].hook_add(
            _pmu_env['UC_HOOK_CODE'], (lambda register: lambda emu, address, size, unused: emu.reg_write(
                _pmu_env['UC_X86_REG_RIP'], emu.reg_read(register)))(_register), begin=_address, end=_address)

_map_inner = _pmu_env['hooks'][_pmu_env['text']("_nv026096rm")][1]


def _address_space_map(emu, address, size, unused):
    a = [emu.reg_read(register) for register in _pmu_env['ARGUMENTS']]
    status = _map_inner(a, [value & 0xffffffff for value in a])
    if status == 0 and pmu_vm["first"] and _pmu_env['descriptors'][a[3]]["size"] == 0x207a00:
        pmu_vm["first"] = False
        _pmu_env['emit']("pin")
        continue_in(emu, "_nv052399rm", _pmu_env['GPU'], _pmu_env['PMU'], _pmu_env['VASPACE'], 1)
        return
    _pmu_env['leave'](emu, status)


def _interrupt_service(emu, address, size, unused):
    """One interrupt service pass; a case may make it deliver PMU messages.

    By default a delivering pass continues in the message function itself.
    A harness that sets irq["entry"] names the original function (and its
    arguments) such a pass continues in instead: the PMU class's interrupt
    service, as the interrupt dispatcher would call it."""
    _pmu_env['emit']("irq")
    if irq["pending"]:
        action = irq["pending"].pop(0)
        if action:
            action()
            if irq["entry"]:
                continue_in(emu, *irq["entry"]())
            else:
                continue_in(emu, "_nv052433rm", _pmu_env['GPU'], TRANSPORT, 0, 0)
            return
    _pmu_env['leave'](emu, 0)


_pmu_env['unhook']("_nv026096rm", "_nv043742rm", "_nv043743rm")
_pmu_env['cpu'].hook_add(_pmu_env['UC_HOOK_CODE'], _address_space_map, begin=_pmu_env['text']("_nv026096rm"),
             end=_pmu_env['text']("_nv026096rm"))
_pmu_env['cpu'].hook_add(_pmu_env['UC_HOOK_CODE'], _interrupt_service, begin=_pmu_env['text']("_nv037739rm"),
             end=_pmu_env['text']("_nv037739rm"))

GCX_CHILD = _pmu_env['OBJ_22C0'] + 0x1000
_pmu_env['q'](_pmu_env['OBJ_22C0'] + 0x258, GCX_CHILD)
_pmu_env['q'](GCX_CHILD, GCX_CHILD + 0x100)
_pmu_env['q'](GCX_CHILD + 0x130, gcx_child_30)
_pmu_env['q'](_pmu_env['KBUS'] + 0x4a8, bus_4a8)
_pmu_env['q'](_pmu_env['FUSE'] + 0x150, fuse_150)
SEQ, CLK, LPWR_GATING = fixture(0x400), fixture(0x400), fixture(0x200)
_pmu_env['q'](_pmu_env['GPU'] + 0x1f48, SEQ)
_pmu_env['q'](_pmu_env['GPU'] + 0x2058, CLK)
_pmu_env['q'](CLK + 0x198, clock_198)
TRANSPORT = 0


def construct_pmu():
    """The property initialiser with the owners in the constructor's order,
    then the class constructor.  The image harness configured the Falcon
    before; the two Falcon fields the constructor tests or resets are put back."""
    global TRANSPORT
    _pmu_env['call']("_nv005852rm", _pmu_env['PMU'], _pmu_env['RM'], _pmu_env['CHIP'])
    saved = _pmu_env['byte'](_pmu_env['F_PMU'] + 0x511), _pmu_env['word'](_pmu_env['F_PMU'] + 0x650)
    _pmu_env['b'](_pmu_env['F_PMU'] + 0x511, 0)
    require(_pmu_env['call']("_nv051986rm", _pmu_env['PMU'], sym("_nv003201rm")) == 0)
    _pmu_env['b'](_pmu_env['F_PMU'] + 0x511, saved[0])
    _pmu_env['d'](_pmu_env['F_PMU'] + 0x650, saved[1])
    # _nv051821rm stores the kernel-side object here (cast of PMU+b08).
    _pmu_env['q'](_pmu_env['PMUX'] + 0x18d0, _pmu_env['pointer'](_pmu_env['PMU'] + 0xb08) - 8)
    TRANSPORT = _pmu_env['pointer'](_pmu_env['PMU'] + 0xf68) - 8
    require(vslot(TRANSPORT, 0x68) == "_nv052433rm" and vslot(TRANSPORT, 0x60) == "_nv052441rm")


def construct_engine(location=0x30000000):
    """ConstructEngine _nv051982rm; GPU+5300 bits 28-29 place the instance block."""
    _pmu_env['d'](_pmu_env['GPU'] + 0x5300, location)
    saved = _pmu_env['pointer'](_pmu_env['PMU'] + 0x308)
    _pmu_env['q'](_pmu_env['PMU'] + 0x308, pmu_308)
    status = _pmu_env['call']("_nv051982rm", _pmu_env['GPU'], _pmu_env['PMU'])
    _pmu_env['q'](_pmu_env['PMU'] + 0x308, saved)
    return status


def pmu_snapshot():
    return _pmu_env['loaded_state']()


def pmu_restore(saved):
    _pmu_env['restore_loaded'](saved)


def _state_dump(a, low):
    """PMU vtable +508: the original's state dump after a failed wait."""
    _pmu_env['emit'](f"dump:{low[2]:x}")
    return 0


_pmu_env['hooks'][_pmu_env['text'](vslot(_pmu_env['PMU'], 0x508))] = (vslot(_pmu_env['PMU'], 0x508), _state_dump)


READ_BACK = set()


@_pmu_env['hook']("_nv053912rm")
def register_write(a, low):
    """Registers in READ_BACK read back the value last written (queue positions)."""
    require((a[0], low[1], low[2]) == (_pmu_env['GPU'] + 0x4120, 0, 0), a)
    _pmu_env['emit'](f"w:{low[3]:x}:{low[4]:x}")
    if low[3] in READ_BACK:
        _pmu_env['state']["reads"][low[3]] = [low[4]]
    return 0
