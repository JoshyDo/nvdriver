"""Exercise the deep-S3 cleanup paths with host-side RM fault injection."""

from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/vm"))
from cc_helper import cc_cmd, run_probe  # noqa: E402

PRELUDE = r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;
#define PAGE_SHIFT 12
#define PAGE_ALIGN(n) (((n) + 4095) & ~4095ULL)
#define NV_KMS_H_DEVICE 10
#define NV_KMS_H_FB_MEM_BASE 20
#define NV_KMS_H_FB_CTX_BASE 30
#define GFP_KERNEL 0

struct nv_rs_kms_device {
    u32 h_client, gpu_id, pm_failed_client;
    struct { u32 generic_page_kind, window_channel_class; } caps;
    int fb_slot_ida;
    bool rm_disp_ready;
};
struct nv_rs_kms_mem_entry {
    struct {
        u64 size, vram_offset, vram_token, bar1_phys, bar1_cookie;
        u32 page_count, rm_mem_handle, rm_ctxdma_handle;
        bool block_linear, is_vidmem;
    } mem;
    u32 fb_slot, unconfirmed_ctxdma_handle;
    bool scanout_vram_valid;
};
struct nv_rs_modeset_vram_alloc { u64 size, vram_offset, bar1_phys; };

static bool root_freed, mem_freed, ctx_freed, init_ready;
static unsigned freed_slots, init_calls, mappings;

static int ida_alloc_range(int *ida, int min, int max, int flags) { return 1; }
static void ida_free(int *ida, u32 slot) { assert(slot == 1); freed_slots++; }
static bool kms_rm_free_confirmed(u32 root, u32 parent, u32 handle)
{
    assert(root == 7);
    if (parent == 0) { assert(handle == root); return root_freed; }
    assert(parent == NV_KMS_H_DEVICE);
    if (handle == NV_KMS_H_FB_CTX_BASE + 1) return ctx_freed;
    assert(handle == NV_KMS_H_FB_MEM_BASE + 1);
    return mem_freed;
}
static void nv_rs_modeset_vram_free(u32 gpu, u64 token) { assert(0); }
static int kms_rm_alloc_sized(u32 root, u32 parent, u32 handle, u32 cls,
                              void *params, unsigned size) { return 0; }
static int nv_rs_modeset_query_rm_mem(u32 root, u32 handle,
                                     struct nv_rs_modeset_vram_alloc *info)
{
    info->bar1_phys = 4096;
    return 0;
}
static int nv_rs_modeset_vram_bar1_info(u32 gpu, u64 off, u64 size, u64 *phys)
{ assert(0); return -EIO; }
static int nv_rs_modeset_bar1_map(u32 gpu, u64 off, u64 size, u64 *phys, u64 *cookie)
{ assert(0); return -EIO; }
static void nv_rs_modeset_bar1_unmap(u32 gpu, u64 cookie) { assert(0); }
static int nv_rs_modeset_gsp_register_mem(u32 gpu, u32 root, u32 parent, u32 handle,
                                          u32 cls, u64 off, u64 size, u32 kind,
                                          u32 flags) { return 0; }
static bool kms_bind_fb_ctxdma(struct nv_rs_kms_device *dev,
                               struct nv_rs_kms_mem_entry *entry,
                               u32 mem, u32 ctx, bool *freed)
{
    *freed = false;
    return false;
}
static void kms_map_disp_bar0(struct nv_rs_kms_device *dev) { assert(mappings++ == 0); }
static void kms_unmap_disp_bar0(struct nv_rs_kms_device *dev) { assert(mappings-- == 1); }
static void kms_init_rm_display_session(struct nv_rs_kms_device *dev)
{
    assert(dev->h_client == 0);
    init_calls++;
    dev->h_client = 7;
    dev->rm_disp_ready = init_ready;
}
"""

MAIN = r"""
int main(void)
{
    struct nv_rs_kms_device dev = { .h_client = 7 };
    struct nv_rs_kms_mem_entry mem_live = { .mem.size = 4096 };
    struct nv_rs_kms_mem_entry ctx_live = { .mem.size = 4096 };

    ctx_freed = true;
    assert(kms_rebind_vram_entry(&dev, &mem_live) == -EIO);
    assert(mem_live.mem.rm_mem_handle == NV_KMS_H_FB_MEM_BASE + 1);
    assert(mem_live.unconfirmed_ctxdma_handle == 0 && mem_live.fb_slot == 1);
    assert(!mem_live.scanout_vram_valid && freed_slots == 0);
    mem_freed = true;
    assert(kms_release_entry_rm_handles(&dev, &mem_live, false));
    assert(mem_live.mem.rm_mem_handle == 0 && mem_live.fb_slot == 0 && freed_slots == 1);

    ctx_freed = false;
    assert(kms_rebind_vram_entry(&dev, &ctx_live) == -EIO);
    assert(ctx_live.mem.rm_mem_handle == 0 && ctx_live.fb_slot == 1);
    assert(ctx_live.unconfirmed_ctxdma_handle == NV_KMS_H_FB_CTX_BASE + 1);
    assert(!ctx_live.scanout_vram_valid && freed_slots == 1);
    ctx_freed = true;
    assert(kms_release_entry_rm_handles(&dev, &ctx_live, false));
    assert(ctx_live.unconfirmed_ctxdma_handle == 0 && ctx_live.fb_slot == 0 && freed_slots == 2);

    dev.h_client = 0;
    assert(!kms_pm_init_display_session(&dev));
    assert(dev.h_client == 0 && dev.pm_failed_client == 7 && init_calls == 1 && mappings == 0);
    assert(!kms_pm_init_display_session(&dev));
    assert(dev.h_client == 0 && dev.pm_failed_client == 7 && init_calls == 1 && mappings == 0);
    root_freed = true;
    assert(!kms_pm_init_display_session(&dev));
    assert(dev.h_client == 0 && dev.pm_failed_client == 0 && init_calls == 2 && mappings == 0);
    init_ready = true;
    assert(kms_pm_init_display_session(&dev));
    assert(dev.h_client == 7 && init_calls == 3 && mappings == 1);
    return 0;
}
"""


class ModesetPmCleanupTests(unittest.TestCase):
    def test_retry_owns_handles_until_free_is_confirmed(self):
        source = (ROOT / "kernel-open/nvidia-modeset/nvidia_rs_modeset.c").read_text()
        functions = []
        for signature in (
            "static bool kms_release_entry_rm_handles(",
            "static int kms_rebind_vram_entry(",
            "static bool kms_pm_init_display_session(",
        ):
            match = re.search(rf"(?m)^{re.escape(signature)}[^;]*?\n\{{[\s\S]*?\n\}}$", source)
            self.assertIsNotNone(match, signature)
            functions.append(match.group())
        with tempfile.TemporaryDirectory() as tmp:
            src, exe = Path(tmp) / "probe.c", Path(tmp) / "probe"
            src.write_text("\n".join((PRELUDE, *functions, MAIN)))
            subprocess.run([*cc_cmd(), "-Wall", "-Werror", str(src), "-o", str(exe)], check=True)
            run_probe(exe, "modeset_pm_cleanup")


if __name__ == "__main__":
    unittest.main()
