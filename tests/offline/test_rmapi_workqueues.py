import os
from pathlib import Path
import re
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[2]


def function(file, name):
    source = (ROOT / "kernel-open/nvidia" / file).read_text()
    return re.search(rf"(?m)^(?:static )?void {name}\([^;\n]*\)\n\{{[\s\S]*?\n\}}", source).group()


FIXTURE = r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>

#include <stdint.h>

typedef uint32_t u32;
typedef uint64_t u64;

struct device { bool tree_backing, cpu_dma, rmapi_dma; };
struct pci_dev { struct device dev; };
struct nv_rs_pci {
    struct device dev;
    struct pci_dev *pdev;
    unsigned refs;
    bool access, gsp_dma_retained;
    u64 gsp_dma_retire_seq;
};
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; };

#define WRITE_ONCE(x, v) ((x) = (v))
#define dev_warn(...) ((void)0)
#define DECLARE_DELAYED_WORK(name, fn) struct delayed_work name
#define DEFINE_SPINLOCK(name) bool name
#define spin_lock_irqsave(lock, flags) do { (flags) = 0; assert(!*(lock)); *(lock) = true; } while (0)
#define spin_unlock_irqrestore(lock, flags) do { (void)(flags); assert(*(lock)); *(lock) = false; } while (0)
#define msecs_to_jiffies(ms) (ms)
#define atomic_read(x) (*(x))
#define wait_event(q, condition) assert(condition)

static bool drained, timer_pending, nv_rs_uvm_lock;
static struct pci_dev pdev_stub;
static struct nv_rs_pci pci;
static unsigned callback_delay, pending_owners;
static void *cleanup_queue = (void *)1;

static void destroy_workqueue(void *queue) { assert(queue && !timer_pending); }
static u32 nv_rs_pci_gpu_id(struct nv_rs_pci *lease) { assert(lease == &pci); return 7; }
static void mutex_lock(bool *lock) { assert(!*lock); *lock = true; }
static void mutex_unlock(bool *lock) { assert(*lock); *lock = false; }
static struct device *nv_rs_pci_device(struct nv_rs_pci *lease) { return &lease->dev; }
static void nv_rs_rmapi_allocs_unmap_dev(struct device *dev)
{
    assert(drained && dev->rmapi_dma);
    dev->rmapi_dma = false;
}
static void nv_rs_uvm_retire_gpu_page_trees(struct device *dev)
{
    assert(nv_rs_uvm_lock && drained && dev->tree_backing && dev->cpu_dma);
    dev->tree_backing = false;
}
static void nv_rs_uvm_unmap_gpu_dev(struct device *dev)
{
    assert(nv_rs_uvm_lock && drained && !dev->tree_backing && dev->cpu_dma);
    dev->cpu_dma = false;
}
void nv_rs_uvm_retire_pci_dma(struct device *dev);
void nv_rs_rmapi_retire_pci_dma(struct nv_rs_pci *lease);

static bool nv_rs_gpu_pm_retry_dma_leases(u32 gpu)
{
    assert(gpu == 7 && !pci.access);
    if (!drained)
        return false;
    nv_rs_rmapi_retire_pci_dma(&pci);
    return true;
}

static void nv_rs_pci_track_retained_dma_locked(struct nv_rs_pci *lease)
{
    assert(lease == &pci && lease->access);
}
static void kref_get(unsigned *refs) { assert(*refs); (*refs)++; }
static void nv_rs_pci_put(struct nv_rs_pci *lease) { assert(lease->refs); lease->refs--; }

static void schedule_delayed_work(struct delayed_work *work, unsigned delay)
{
    assert(work);
    timer_pending = true;
    callback_delay = delay;
}

static void cancel_delayed_work_sync(struct delayed_work *work) { assert(work); timer_pending = false; }
"""

CHECKS = r"""
int main(void)
{
    pci.dev = (struct device){ true, true, true };
    pci.pdev = &pdev_stub;
    pci.refs = 1;
    nv_rs_pci_retire_gsp_dma(&pci);
    assert(pci.refs == 2 && pci.gsp_dma_retained);
    nv_rs_pci_retire_gsp_dma(&pci);
    assert(pci.refs == 2 && pci.gsp_dma_retained);
    assert(pci.dev.tree_backing && pci.dev.cpu_dma && pci.dev.rmapi_dma);
    drained = true;
    nv_rs_pci_retire_gsp_dma(&pci);
    assert(pci.refs == 1 && !pci.gsp_dma_retained);
    nv_rs_gpu_owner_queue_destroy();
    assert(!cleanup_queue && !timer_pending && pending_owners == 0);
    assert(!pci.dev.tree_backing && !pci.dev.cpu_dma && !pci.dev.rmapi_dma);

    nv_rs_uvm_queue_backing_reclaim(false);
    assert(timer_pending && callback_delay == 0);
    timer_pending = false;
    nv_rs_uvm_queue_backing_reclaim(true);
    assert(timer_pending && callback_delay > 0);
    nv_rs_rmapi_stop_backing_reclaim();
    assert(!timer_pending);
    nv_rs_uvm_queue_backing_reclaim(true);
    nv_rs_uvm_queue_backing_reclaim(false);
    assert(!timer_pending);
}
"""


if __name__ == "__main__":
    rmapi = (ROOT / "kernel-open/nvidia/rmapi_node.c").read_text()
    reclaim = re.search(r"static DECLARE_DELAYED_WORK\(nv_rs_uvm_backing_reclaim_work,.*?\n#endif", rmapi, re.S)
    out = ROOT / "target/pci-bridge"
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=out) as work:
        src = Path(tmp) / "rmapi-workqueues.c"
        binary = Path(work) / "rmapi-workqueues"
        src.write_text("\n".join((
            FIXTURE,
            function("uvm_node.c", "nv_rs_uvm_retire_pci_dma"),
            function("rmapi_node.c", "nv_rs_rmapi_retire_pci_dma"),
            function("pci_adapter.c", "nv_rs_pci_retire_gsp_dma"),
            function("gpu_owner.c", "nv_rs_gpu_owner_queue_destroy"),
            reclaim.group().removesuffix("\n#endif"),
            function("rmapi_node.c", "nv_rs_rmapi_stop_backing_reclaim"),
            CHECKS,
        )))
        subprocess.run(
            [os.environ.get("CC", "cc"), "-std=c11", "-Wall", "-Wextra", "-Werror", src, "-o", binary],
            check=True,
        )
        subprocess.run([binary], check=True, timeout=5)
        print("DMA recovery, unconfirmed final drain, and reclaim shutdown passed")
