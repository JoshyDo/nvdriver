"""Offline behavioral tests for the shared high-order WB/PAT page pool in rmapi_node.c.

Extracts the real high-order pool, reservation-credit accounting, trimming, and
rollback functions directly from `kernel-open/nvidia/rmapi_node.c`, compiles them
against an instrumented host harness mirroring `AllocLedger` invariants, and
verifies:
1. Mixed clean/dirty orders: unified largest-order-first selection between
   `nv_rs_ho_pool_can_reuse` and `nv_rs_ho_pool_pop_pages` (clean-order4 +
   dirty-order5 serves a 32-page request with zero shortfall; same-order tie
   prefers clean over dirty).
2. Concurrent scrub and claim transitions: background scrub taking a dirty
   chunk serializes with reservation credit and retires excess credit
   immediately, preventing `pool_credit > min(claims, avail)` violations and
   preventing double-debit on subsequent shortfall or post-scrub pop.
3. Cap reduction to zero with outstanding claims: unclaimed chunks trim
   immediately, claimed chunks are preserved with `cap_trim_pending = 1`, and
   releasing the claim triggers deferred trimming down to 0.
4. Deferred trimming after allocation rollback (`nv_rs_rmapi_unreserve_alloc_parts`).
5. Cross-pool `memory_max` enforcement & trim ordering (`order-0 WB -> WB_HO ->
   PAT`, preserving in-flight claims on pass 1 and draining cleanly without
   cross-pool double-debit on pass 2) plus cross-pool reuse isolation.
"""

from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "kernel-open/nvidia/rmapi_node.c"

HARNESS = r"""
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int64_t s64;
typedef unsigned int gfp_t;
typedef u64 dma_addr_t;

#define PAGE_SHIFT 12U
#define PAGE_SIZE (1ULL << PAGE_SHIFT)
#define DEFAULT_SEEKS 2
#define MAX_PAGE_ORDER 10U
#define GFP_KERNEL 0x01U
#define __GFP_NOWARN 0x02U
#define __GFP_ZERO 0x04U
#define __GFP_NORETRY 0x08U
#define GFP_KERNEL_ACCOUNT 0x10U
#define __GFP_RETRY_MAYFAIL 0x20U
#define U64_MAX UINT64_MAX
#define NV_RS_STATUS_INVALID_ARGUMENT 0x1eU
#define NV_RS_STATUS_NOT_SUPPORTED 0x56U
#define NV_RS_STATUS_NO_MEMORY 0x51U
#define SHRINK_STOP (~0UL)
#define SHRINK_EMPTY (~0UL - 1UL)
#ifndef TEST_NON_X86
#define CONFIG_X86 1
#define NV_RS_HAVE_PAT_WC_POOL 1
#endif
#ifndef TEST_NO_MISC_RECLAIMABLE
#define NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE 1
#endif
#define KERNEL_VERSION(a, b, c) (((a) << 16) + ((b) << 8) + (c))
#ifndef TEST_KERNEL_MAJOR
#define TEST_KERNEL_MAJOR 6
#endif
#ifndef TEST_KERNEL_MINOR
#define TEST_KERNEL_MINOR 12
#endif
#define LINUX_VERSION_CODE KERNEL_VERSION(TEST_KERNEL_MAJOR, TEST_KERNEL_MINOR, 0)
#define NV_RS_SYSTEM_DFL_WQ ((void *)1)
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define struct_size(p, member, n) (sizeof(*(p)) + (size_t)(n) * sizeof((p)->member[0]))
#define gfpflags_allow_blocking(m) (((m) & GFP_KERNEL) != 0)

#define READ_ONCE(x) (*(volatile typeof(x) *)&(x))
#define WRITE_ONCE(x, val) (*(volatile typeof(x) *)&(x) = (val))
#define smp_load_acquire(p) (*(volatile typeof(*(p)) *)(p))
#define smp_store_release(p, v) (*(volatile typeof(*(p)) *)(p) = (v))
#define min_t(type, x, y) ({ type _a = (x); type _b = (y); _a < _b ? _a : _b; })
#define IS_ALIGNED(x, a) (((x) & ((typeof(x))(a) - 1)) == 0)
static unsigned int g_warn_count;
#define WARN_ON_ONCE(cond) ({ bool _c = !!(cond); if (_c) g_warn_count++; _c; })
#define pr_warn_ratelimited(...) ((void)0)
#define pr_warn(...) ((void)0)
#define pr_info(...) ((void)0)
#define container_of(ptr, type, member) \
    ((type *)((char *)(ptr) - offsetof(type, member)))

struct alloc_telemetry {
    unsigned long long count;
    unsigned int cache;
    unsigned int contig;
    unsigned long long ho_pooled;
    unsigned long long o0_pooled;
    unsigned long long fresh;
    unsigned int calls;
};
static struct alloc_telemetry g_last_telem;

static void capture_alloc_pr_debug(const char *fmt,
                                   unsigned long long count, unsigned int cache,
                                   unsigned int contig, unsigned long long ho_pooled,
                                   unsigned long long o0_pooled, unsigned long long fresh)
{
    (void)fmt;
    g_last_telem.count = count;
    g_last_telem.cache = cache;
    g_last_telem.contig = contig;
    g_last_telem.ho_pooled = ho_pooled;
    g_last_telem.o0_pooled = o0_pooled;
    g_last_telem.fresh = fresh;
    g_last_telem.calls++;
}
#define pr_debug(fmt, ...) capture_alloc_pr_debug(fmt, __VA_ARGS__)

typedef struct { int counter; } atomic_t;
typedef struct { s64 counter; } atomic64_t;
#define ATOMIC_INIT(v) { (v) }
#define ATOMIC64_INIT(v) { (v) }
static inline int atomic_read(const atomic_t *v) { return v->counter; }
static inline void atomic_set(atomic_t *v, int i) { v->counter = i; }
static inline void atomic_add(int i, atomic_t *v) { v->counter += i; }
static inline s64 atomic64_read(const atomic64_t *v) { return v->counter; }
static inline void atomic64_set(atomic64_t *v, s64 i) { v->counter = i; }
static inline void atomic64_add(s64 i, atomic64_t *v) { v->counter += i; }
static inline void atomic64_sub(s64 i, atomic64_t *v) { v->counter -= i; }

struct list_head {
    struct list_head *next, *prev;
};
#define LIST_HEAD_INIT(name) { &(name), &(name) }
#define LIST_HEAD(name) struct list_head name = LIST_HEAD_INIT(name)
static inline void INIT_LIST_HEAD(struct list_head *list)
{
    list->next = list;
    list->prev = list;
}
static inline bool list_empty(const struct list_head *head)
{
    return head->next == head;
}
static inline void __list_add(struct list_head *n, struct list_head *prev, struct list_head *next)
{
    next->prev = n;
    n->next = next;
    n->prev = prev;
    prev->next = n;
}
static inline void list_add(struct list_head *n, struct list_head *head)
{
    __list_add(n, head, head->next);
}
static inline void list_add_tail(struct list_head *n, struct list_head *head)
{
    __list_add(n, head->prev, head);
}
static inline void list_del(struct list_head *entry)
{
    entry->next->prev = entry->prev;
    entry->prev->next = entry->next;
}
static inline void list_del_init(struct list_head *entry)
{
    list_del(entry);
    INIT_LIST_HEAD(entry);
}
static inline void list_move_tail(struct list_head *list, struct list_head *head)
{
    list_del(list);
    list_add_tail(list, head);
}
#define list_entry(ptr, type, member) container_of(ptr, type, member)
#define list_first_entry(ptr, type, member) list_entry((ptr)->next, type, member)
#define list_next_entry(pos, member) list_entry((pos)->member.next, typeof(*(pos)), member)
#define list_for_each_entry_safe(pos, n, head, member)                         \
    for (pos = list_entry((head)->next, typeof(*pos), member),                 \
         n = list_next_entry(pos, member);                                     \
         &pos->member != (head);                                               \
         pos = n, n = list_next_entry(n, member))

typedef struct { bool locked; } spinlock_t;
typedef struct { bool locked; } mutex_t;
struct work_struct { void (*func)(struct work_struct *); };
struct shrink_control { gfp_t gfp_mask; unsigned long nr_to_scan; };
struct shrinker {
    unsigned long (*count_objects)(struct shrinker *, struct shrink_control *);
    unsigned long (*scan_objects)(struct shrinker *, struct shrink_control *);
    int seeks;
    long batch;
    void *private_data;
    char name[64];
    bool active;
};
struct kernel_param { void *arg; };
struct device { int dummy; };
struct nv_rs_ext_release_work { struct work_struct work; };
struct nv_rs_rmapi_gpu_node {
    bool gsp_rm_gpu;
    bool wb_ho_tracked;
};

static inline void spin_lock_init(spinlock_t *s) { s->locked = false; }
static inline void INIT_WORK(struct work_struct *w, void (*fn)(struct work_struct *))
{
    w->func = fn;
}

enum lifecycle_event {
    EV_SHRINKER_UNREG = 1,
    EV_CANCEL_WORK = 2,
    EV_FREE_PAGE = 3,
};
static int g_trace[64];
static size_t g_trace_len;
static void trace_push(int ev)
{
    if (g_trace_len < ARRAY_SIZE(g_trace))
        g_trace[g_trace_len++] = ev;
}

static unsigned int g_shrinker_reg_calls;
static unsigned int g_shrinker_unreg_calls;
static unsigned int g_cancel_work_calls;
static bool g_shrinker_alloc_fail __attribute__((unused));
static int g_register_shrinker_rc __attribute__((unused));

#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 7, 0)
static struct shrinker *shrinker_alloc(unsigned int flags, const char *fmt, const char *name)
{
    struct shrinker *s;
    (void)flags;
    (void)fmt;
    if (g_shrinker_alloc_fail)
        return NULL;
    s = (struct shrinker *)calloc(1, sizeof(*s));
    if (s && name)
        snprintf(s->name, sizeof(s->name), "%s", name);
    return s;
}
static void shrinker_register(struct shrinker *s)
{
    s->active = true;
    g_shrinker_reg_calls++;
}
static void shrinker_free(struct shrinker *s)
{
    s->active = false;
    g_shrinker_unreg_calls++;
    trace_push(EV_SHRINKER_UNREG);
    free(s);
}
#else
#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 0, 0)
static int register_shrinker(struct shrinker *s, const char *fmt, const char *name)
{
    (void)fmt;
    if (g_register_shrinker_rc != 0)
        return g_register_shrinker_rc;
    if (name)
        snprintf(s->name, sizeof(s->name), "%s", name);
    s->active = true;
    g_shrinker_reg_calls++;
    return 0;
}
#else
static int register_shrinker(struct shrinker *s)
{
    if (g_register_shrinker_rc != 0)
        return g_register_shrinker_rc;
    s->active = true;
    g_shrinker_reg_calls++;
    return 0;
}
#endif
static void unregister_shrinker(struct shrinker *s)
{
    s->active = false;
    g_shrinker_unreg_calls++;
    trace_push(EV_SHRINKER_UNREG);
}
#endif

static mutex_t nv_rs_rmapi_alloc_lock;
static mutex_t nv_rs_sysmem_pool_lock;
static int g_spin_depth;
static bool g_lock_order_violation;

static void mutex_lock(mutex_t *m)
{
    if (g_spin_depth > 0 || m->locked)
        g_lock_order_violation = true;
    m->locked = true;
}
static int mutex_trylock(mutex_t *m)
{
    if (g_spin_depth > 0 || m->locked)
        return 0;
    m->locked = true;
    return 1;
}
static void mutex_unlock(mutex_t *m)
{
    if (!m->locked)
        g_lock_order_violation = true;
    m->locked = false;
}
static int param_set_int(const char *val, const struct kernel_param *kp)
{
    char *end = NULL;
    long parsed;

    if (!val || !*val)
        return -EINVAL;
    errno = 0;
    parsed = strtol(val, &end, 10);
    if (errno || !end || end == val || (*end != '\0' && *end != '\n') ||
        parsed < INT_MIN || parsed > INT_MAX)
        return -EINVAL;
    *(int *)kp->arg = (int)parsed;
    return 0;
}
static spinlock_t *g_held_spinlocks[8];
static spinlock_t *g_reclaimable_asserted_lock;
static bool spinlock_is_held(const spinlock_t *s)
{
    int i;
    if (!s || !s->locked)
        return false;
    for (i = 0; i < g_spin_depth && i < 8; i++) {
        if (g_held_spinlocks[i] == s)
            return true;
    }
    return false;
}
static void spin_lock(spinlock_t *s)
{
    if (s->locked || g_spin_depth >= 8)
        g_lock_order_violation = true;
    s->locked = true;
    if (g_spin_depth < 8)
        g_held_spinlocks[g_spin_depth] = s;
    g_spin_depth++;
}
static void (*g_on_spin_unlock)(spinlock_t *s);
static void spin_unlock(spinlock_t *s)
{
    void (*hook)(spinlock_t *) = g_on_spin_unlock;
    int i;
    if (!s->locked || g_spin_depth <= 0)
        g_lock_order_violation = true;
    s->locked = false;
    for (i = g_spin_depth - 1; i >= 0; i--) {
        if (i < 8 && g_held_spinlocks[i] == s) {
            for (; i + 1 < g_spin_depth && i + 1 < 8; i++)
                g_held_spinlocks[i] = g_held_spinlocks[i + 1];
            if (g_spin_depth - 1 < 8)
                g_held_spinlocks[g_spin_depth - 1] = NULL;
            break;
        }
    }
    if (g_reclaimable_asserted_lock == s)
        g_reclaimable_asserted_lock = NULL;
    g_spin_depth--;
    if (hook) {
        g_on_spin_unlock = NULL;
        hook(s);
    }
}

struct pglist_data {
    int node_id;
};
enum node_stat_item {
    NR_KERNEL_MISC_RECLAIMABLE = 1,
};
static struct pglist_data g_nodes[2] = { { 0 }, { 1 } };
static long g_misc_reclaimable[2];
static unsigned int g_misc_reclaimable_calls __attribute__((unused));
static bool g_misc_reclaimable_violation;

static void lockdep_assert_held(spinlock_t *s)
{
    if (!spinlock_is_held(s)) {
        g_lock_order_violation = true;
        g_misc_reclaimable_violation = true;
        g_reclaimable_asserted_lock = NULL;
        return;
    }
    g_reclaimable_asserted_lock = s;
}

struct page {
    unsigned long pfn;
    int refcount;
    int node;
    bool highmem;
    bool compound;
    u8 *vaddr;
};

static u8 g_backing_mem[1024 * PAGE_SIZE];
static struct page g_pages[1024];

static void *page_address(const struct page *p) { return p ? p->vaddr : NULL; }
static bool PageHighMem(const struct page *p) { return p->highmem; }
static bool PageCompound(const struct page *p) { return p->compound; }
static int page_count(const struct page *p) { return p->refcount; }
static unsigned long page_to_pfn(const struct page *p) { return p->pfn; }
static __attribute__((unused)) struct pglist_data *page_pgdat(const struct page *p)
{
    if (!p || p->node < 0 || p->node >= 2)
        return NULL;
    return &g_nodes[p->node];
}
static void __attribute__((unused)) mod_node_page_state(struct pglist_data *pgdat,
                                                        enum node_stat_item item,
                                                        long delta)
{
    spinlock_t *expected = g_reclaimable_asserted_lock;
    g_reclaimable_asserted_lock = NULL;
    if (!pgdat || pgdat->node_id < 0 || pgdat->node_id >= 2 ||
        item != NR_KERNEL_MISC_RECLAIMABLE || delta == 0 || g_spin_depth <= 0 ||
        !spinlock_is_held(expected)) {
        g_misc_reclaimable_violation = true;
        return;
    }
    g_misc_reclaimable[pgdat->node_id] += delta;
    if (g_misc_reclaimable[pgdat->node_id] < 0)
        g_misc_reclaimable_violation = true;
    g_misc_reclaimable_calls++;
}

static unsigned int g_clear_page_calls;
static unsigned int g_wc_mb_calls __attribute__((unused));
static unsigned int g_set_pages_wb_calls __attribute__((unused));
static unsigned int g_free_page_calls;
static unsigned int g_queue_work_calls __attribute__((unused));
static unsigned int g_flush_work_calls;
static int g_set_pages_wb_rc;

static void clear_page(void *addr)
{
    memset(addr, 0, PAGE_SIZE);
    g_clear_page_calls++;
}
static void clear_highpage(struct page *p)
{
    if (p && p->vaddr)
        memset(p->vaddr, 0, PAGE_SIZE);
    g_clear_page_calls++;
}
static bool g_pat_enabled __attribute__((unused)) = true;
static void mb(void) { g_wc_mb_calls++; }
static void cond_resched(void) {}
#if defined(CONFIG_X86) && defined(NV_RS_HAVE_PAT_WC_POOL)
static bool pat_enabled(void) { return g_pat_enabled; }
#endif
#ifdef CONFIG_X86
static int set_pages_wb(struct page *p, int nr)
{
    (void)p;
    (void)nr;
    g_set_pages_wb_calls++;
    return g_set_pages_wb_rc;
}
#endif
static void __free_page(struct page *p)
{
    (void)p;
    g_free_page_calls++;
    if (g_trace_len == 0 || g_trace[g_trace_len - 1] != EV_FREE_PAGE)
        trace_push(EV_FREE_PAGE);
}
static void *kmalloc(size_t sz, gfp_t gfp)
{
    (void)gfp;
    return malloc(sz);
}
static void kfree(const void *p) { free((void *)p); }
static bool queue_work(void *wq, struct work_struct *w)
{
    (void)wq;
    (void)w;
    g_queue_work_calls++;
    return true;
}
static void __attribute__((unused)) flush_work(struct work_struct *w)
{
    (void)w;
    if (nv_rs_rmapi_alloc_lock.locked)
        g_lock_order_violation = true;
    g_flush_work_calls++;
}
static bool cancel_work_sync(struct work_struct *w)
{
    (void)w;
    if (nv_rs_rmapi_alloc_lock.locked)
        g_lock_order_violation = true;
    g_cancel_work_calls++;
    trace_push(EV_CANCEL_WORK);
    return false;
}

#define NV_RS_WB_HO_POOL_R620_AUTO_MB 256U
static unsigned int pat_page_pool_mb = 160;
static int wb_highorder_pool_mb = -1;
static unsigned int gsp_abi = 620;
static bool g_ga10x_gsp = false;
static char nv_rs_profile_version[32];
static bool nv_rs_ga10x_gsp_enabled(void) { return g_ga10x_gsp; }
static int system_memory_pool_retain_mb;
static u64 nv_rs_rmapi_total_atomic_pins;
static void *nv_rs_ext_release_wq;

static unsigned int get_order(unsigned long size)
{
    unsigned int order = 0;
    unsigned long pages = (size + PAGE_SIZE - 1) >> PAGE_SHIFT;
    while ((1UL << order) < pages)
        order++;
    return order;
}
static void *kvmalloc(size_t sz, gfp_t gfp)
{
    (void)gfp;
    return malloc(sz);
}
static void kvfree(const void *p) { free((void *)p); }

/* Fresh page arena for real os_alloc_pages integration tests (aligned PFNs). */
#define FRESH_ARENA_PAGES 2048
static u8 g_fresh_mem[FRESH_ARENA_PAGES * PAGE_SIZE];
static struct page g_fresh_pages[FRESH_ARENA_PAGES];
static size_t g_fresh_next;
static unsigned int g_make_wc_calls;
static unsigned int g_make_uc_calls;
static unsigned int g_may_release_calls;
static unsigned int g_o0_pool_push_calls;

static struct page *nv_rs_alloc_zeroed_order(unsigned int order, gfp_t base_gfp)
{
    size_t span = (size_t)1U << order;
    size_t aligned;
    (void)base_gfp;
    aligned = (g_fresh_next + span - 1) & ~(span - 1);
    if (aligned + span > FRESH_ARENA_PAGES)
        return NULL;
    g_fresh_next = aligned + span;
    for (size_t i = 0; i < span; i++) {
        g_fresh_pages[aligned + i].pfn = 0x20000UL + (unsigned long)(aligned + i);
        g_fresh_pages[aligned + i].refcount = 1;
        g_fresh_pages[aligned + i].node = 0;
        g_fresh_pages[aligned + i].highmem = false;
        g_fresh_pages[aligned + i].compound = false;
        g_fresh_pages[aligned + i].vaddr = &g_fresh_mem[(aligned + i) * PAGE_SIZE];
        memset(g_fresh_pages[aligned + i].vaddr, 0, PAGE_SIZE);
    }
    return &g_fresh_pages[aligned];
}
static struct page *alloc_page(gfp_t gfp)
{
    return nv_rs_alloc_zeroed_order(0, gfp);
}

/* Mock AllocLedger mirroring pool_claim, reserved, live, and memory_max enforcement. */
static u64 g_ledger_reserved;
static u64 g_ledger_map_reserved;
static u64 g_ledger_live;
static u64 g_ledger_pool_claim;
static u64 g_ledger_memory_max;
static bool g_ledger_underflow;

struct nv_rs_rmapi_alloc {
    u64 token;
    u64 count;
    u32 cache;
    bool writable;
    bool contiguous;
    bool kernel_uc;
    bool kernel_wc;
    bool user_pinned;
    bool kms_pages;
    bool external_dma;
    u64 atomic_pin_count;
    struct nv_rs_ext_release_work *external_rel_work;
    void *external_dma_addrs;
    void *sorted_pfns;
    u64 sorted_pfn_count;
    u64 sorted_pfns_charge;
    void *coherent_cpu;
    struct device *coherent_dev;
    dma_addr_t coherent_dma;
    size_t coherent_bytes;
    void *kernel;
    void *sources;
    u64 source_count;
    void *extent;
    struct page *pages[];
};

#define REG_SLOTS 64
static struct nv_rs_rmapi_alloc *g_reg_allocs[REG_SLOTS];
static u64 g_reg_next_tok = 1;

static u64 nv_rs_alloc_reg_pool_claim(void) { return g_ledger_pool_claim; }
static u64 nv_rs_rmapi_dma_map_pages(u64 count) { (void)count; return 0; }
static u64 nv_rs_rmapi_total_max_pages(void) { return g_ledger_memory_max; }
static u64 nv_rs_rmapi_memory_max_pages(void) { return g_ledger_memory_max; }

static bool nv_rs_alloc_reg_reserve(u64 pages, bool user_pinned, bool can_reuse,
                                    u64 pool_pages, u64 total_max, u64 memory_max)
{
    u64 unclaimed_pool;
    u64 add_claim = 0;
    (void)user_pinned;
    (void)total_max;
    unclaimed_pool = pool_pages > g_ledger_pool_claim ? pool_pages - g_ledger_pool_claim : 0;
    if (can_reuse)
        add_claim = min_t(u64, pages, unclaimed_pool);
    if (g_ledger_live + g_ledger_reserved + g_ledger_map_reserved + pages +
        (unclaimed_pool - add_claim) > memory_max)
        return false;
    g_ledger_reserved += pages;
    g_ledger_pool_claim += add_claim;
    return true;
}
static bool nv_rs_alloc_reg_reserve_map(u64 map_pages, bool user_pinned, u64 pool_pages,
                                        u64 total_max, u64 memory_max)
{
    (void)user_pinned;
    (void)pool_pages;
    (void)total_max;
    (void)memory_max;
    g_ledger_map_reserved += map_pages;
    return true;
}
static bool nv_rs_alloc_reg_insert(struct nv_rs_rmapi_alloc *alloc, u64 pages, u64 res_pages,
                                   u64 map_pages, bool user_pinned, u64 *tok_out)
{
    u64 tok;
    (void)user_pinned;
    if (g_reg_next_tok >= REG_SLOTS)
        return false;
    if (res_pages > g_ledger_reserved || map_pages > g_ledger_map_reserved) {
        g_ledger_underflow = true;
        return false;
    }
    g_ledger_reserved -= res_pages;
    g_ledger_map_reserved -= map_pages;
    g_ledger_live += pages;
    tok = g_reg_next_tok++;
    g_reg_allocs[tok] = alloc;
    *tok_out = tok;
    return true;
}
static void nv_rs_rmapi_release_charge(u64 charge, bool user_pinned)
{
    (void)user_pinned;
    if (charge > g_ledger_live) {
        g_ledger_underflow = true;
        g_ledger_live = 0;
        return;
    }
    g_ledger_live -= charge;
}
static void nv_rs_rmapi_uncharge_extra(u64 charge, bool user_pinned)
{
    nv_rs_rmapi_release_charge(charge, user_pinned);
}
static void nv_rs_rmapi_alloc_unmap_dma(struct nv_rs_rmapi_alloc *a) { (void)a; }
static void nv_rs_rmapi_alloc_unmap(struct nv_rs_rmapi_alloc *a) { (void)a; }
static void dma_free_coherent(struct device *d, size_t b, void *c, dma_addr_t dm)
{
    (void)d; (void)b; (void)c; (void)dm;
}
static void put_device(struct device *d) { (void)d; }
static void put_page(struct page *p) { (void)p; }
static void unpin_user_pages_dirty_lock(struct page **p, u64 n, bool w)
{
    (void)p; (void)n; (void)w;
}
static void nv_rs_rmapi_put_sources(void *s, u64 n) { (void)s; (void)n; }
static void nv_rs_rmapi_shared_release(void *e) { (void)e; }
static void nv_rs_ext_release_work_fn(struct work_struct *w) { (void)w; }
static int nv_rs_sysmem_make_wc(struct page **p, u64 n)
{
    (void)p; (void)n;
    g_make_wc_calls++;
    return 0;
}
static int nv_rs_sysmem_make_uncached(struct page **p, u64 n)
{
    (void)p; (void)n;
    g_make_uc_calls++;
    return 0;
}
static bool nv_rs_sysmem_may_release(struct page **p, u64 n, bool uc)
{
    (void)p; (void)n;
    g_may_release_calls++;
    if (uc)
        g_set_pages_wb_calls++;
    return g_set_pages_wb_rc == 0;
}
static void nv_rs_rmapi_free_page_array(struct page **pages, u64 count)
{
    for (u64 i = 0; i < count; i++) {
        if (pages[i])
            __free_page(pages[i]);
    }
}

static void nv_rs_alloc_reg_pool_popped(u64 retire)
{
    if (!nv_rs_rmapi_alloc_lock.locked)
        g_lock_order_violation = true;
    if (retire > g_ledger_pool_claim) {
        g_ledger_underflow = true;
        g_ledger_pool_claim = 0;
        return;
    }
    g_ledger_pool_claim -= retire;
}

static void nv_rs_alloc_reg_unreserve(u64 pages, bool user_pinned)
{
    (void)user_pinned;
    if (pages > g_ledger_reserved) {
        g_ledger_underflow = true;
        g_ledger_reserved = 0;
        return;
    }
    g_ledger_reserved -= pages;
}

static void nv_rs_alloc_reg_unreserve_map(u64 pages, bool user_pinned)
{
    (void)user_pinned;
    if (pages > g_ledger_map_reserved) {
        g_ledger_underflow = true;
        g_ledger_map_reserved = 0;
        return;
    }
    g_ledger_map_reserved -= pages;
}

/* Mock order-0 WB pool interacting with nv_rs_pool_claims[NV_RS_POOL_WB]. */
#define O0_POOL_CAP 1024
static struct page *g_wb_o0_stack[O0_POOL_CAP];
static u64 g_wb_o0_pages;
static u64 nv_rs_sysmem_pool_len(void) { return g_wb_o0_pages; }
static u32 nv_rs_sysmem_pool_pop_batch(struct page **out, u32 limit)
{
    u32 n = (u32)min_t(u64, limit, g_wb_o0_pages);
    for (u32 i = 0; i < n; i++) {
        g_wb_o0_pages--;
        out[i] = g_wb_o0_stack[g_wb_o0_pages];
        if (!out[i])
            out[i] = &g_pages[g_wb_o0_pages % 1024];
    }
    return n;
}
static void nv_rs_sysmem_pool_push_pages(struct page **pages, u64 count, int retain_mb)
{
    u64 cap = retain_mb < 0 ? O0_POOL_CAP : ((u64)retain_mb << (20 - PAGE_SHIFT));
    if (cap > O0_POOL_CAP)
        cap = O0_POOL_CAP;
    g_o0_pool_push_calls++;
    for (u64 i = 0; i < count; i++) {
        if (g_wb_o0_pages < cap)
            g_wb_o0_stack[g_wb_o0_pages++] = pages[i];
        else
            __free_page(pages[i]);
    }
}
static void nv_rs_rmapi_trim_page_pools_impl(unsigned long target, bool preserve_claims);

/* SLICE_POOL */

/* SLICE_O0_POP */

static void nv_rs_rmapi_trim_page_pools_impl(unsigned long target, bool preserve_claims)
{
    u64 keep;

    mutex_lock(&nv_rs_rmapi_alloc_lock);
    keep = preserve_claims ? nv_rs_pool_claims[NV_RS_POOL_WB] : 0;
    if (target < keep)
        target = (unsigned long)keep;
    if (g_wb_o0_pages > (u64)target) {
        g_wb_o0_pages = (u64)target;
        nv_rs_pool_sync_credit_locked(NV_RS_POOL_WB, g_wb_o0_pages);
    }
    mutex_unlock(&nv_rs_rmapi_alloc_lock);
}

/* SLICE_TRIM */

static bool nv_rs_rmapi_pool_fit_fresh(u64 need, bool user_pinned)
{
    u64 total_pool, used, room, target;
    (void)user_pinned;
    mutex_lock(&nv_rs_rmapi_alloc_lock);
    total_pool = nv_rs_rmapi_total_pool_pages();
    used = g_ledger_live + g_ledger_reserved + g_ledger_map_reserved + need;
    if (used > g_ledger_memory_max) {
        mutex_unlock(&nv_rs_rmapi_alloc_lock);
        return false;
    }
    room = g_ledger_memory_max - used;
    target = room + g_ledger_pool_claim;
    mutex_unlock(&nv_rs_rmapi_alloc_lock);
    if (total_pool <= target)
        return true;
    return nv_rs_rmapi_trim_pools_to(target, total_pool, true) ||
           nv_rs_rmapi_trim_pools_to(target, nv_rs_rmapi_total_pool_pages(), false);
}

static bool nv_rs_rmapi_pool_fit_memory_max(u64 count, u64 map_pages, bool can_reuse)
{
    if (!can_reuse)
        return nv_rs_rmapi_pool_fit_fresh(count + map_pages, false);
    return nv_rs_rmapi_pool_fit_fresh(map_pages, false);
}

/* SLICE_DESTROY */

/* SLICE_ALLOC */

#define CHECK(cond, msg)                                                       \
    do {                                                                       \
        if (!(cond)) {                                                         \
            fprintf(stderr, "FAIL line %d: %s\n", __LINE__, (msg));            \
            return 1;                                                          \
        }                                                                      \
    } while (0)
#define CHECK_VOID(cond)                                                       \
    do {                                                                       \
        if (!(cond))                                                           \
            g_lock_order_violation = true;                                     \
    } while (0)

static struct nv_rs_ho_chunk *g_race_scrub_chunk;
static bool g_race_hook_ran;
static void race_finish_scrub_on_unlock(spinlock_t *s)
{
    if (s == &nv_rs_wb_ho_pool.lock && g_race_scrub_chunk) {
        struct nv_rs_ho_chunk *c = g_race_scrub_chunk;
        g_race_scrub_chunk = NULL;
        g_race_hook_ran = true;
        CHECK_VOID(nv_rs_ho_pool_scrub_finish(&nv_rs_wb_ho_pool, c, true));
    }
}

static u64 ho_avail(const struct nv_rs_ho_pool *p)
{
    return nv_rs_ho_pool_ready_pages_locked(p);
}

/* Asserts the exact credit-conservation invariant documented at rmapi_node.c:2351-2358. */
static int check_invariants(const char *where)
{
    u64 sum = nv_rs_pool_credit[NV_RS_POOL_WB] +
              nv_rs_pool_credit[NV_RS_POOL_PAT] +
              nv_rs_pool_credit[NV_RS_POOL_WB_HO];
    if (g_lock_order_violation) {
        fprintf(stderr, "FAIL (%s): lock ordering violation\n", where);
        return 1;
    }
    if (g_ledger_underflow) {
        fprintf(stderr, "FAIL (%s): ledger underflow / double-debit\n", where);
        return 1;
    }
    if (g_ledger_pool_claim != sum) {
        fprintf(stderr, "FAIL (%s): pool_claim=%llu != sum(credit)=%llu\n",
                where, (unsigned long long)g_ledger_pool_claim, (unsigned long long)sum);
        return 1;
    }
    if (nv_rs_pool_credit[NV_RS_POOL_WB] > min_t(u64, nv_rs_pool_claims[NV_RS_POOL_WB], g_wb_o0_pages)) {
        fprintf(stderr, "FAIL (%s): WB credit exceeds min(claim, avail)\n", where);
        return 1;
    }
    if (nv_rs_pool_credit[NV_RS_POOL_WB_HO] >
        min_t(u64, nv_rs_pool_claims[NV_RS_POOL_WB_HO], ho_avail(&nv_rs_wb_ho_pool))) {
        fprintf(stderr, "FAIL (%s): WB_HO credit=%llu exceeds min(claim=%llu, avail=%llu)\n",
                where,
                (unsigned long long)nv_rs_pool_credit[NV_RS_POOL_WB_HO],
                (unsigned long long)nv_rs_pool_claims[NV_RS_POOL_WB_HO],
                (unsigned long long)ho_avail(&nv_rs_wb_ho_pool));
        return 1;
    }
    if (nv_rs_pool_credit[NV_RS_POOL_PAT] >
        min_t(u64, nv_rs_pool_claims[NV_RS_POOL_PAT], ho_avail(&nv_rs_pat_pool))) {
        fprintf(stderr, "FAIL (%s): PAT credit exceeds min(claim, avail)\n", where);
        return 1;
    }
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
    if (g_misc_reclaimable_violation) {
        fprintf(stderr, "FAIL (%s): NR_KERNEL_MISC_RECLAIMABLE accounting violation\n", where);
        return 1;
    }
    if (g_misc_reclaimable[0] + g_misc_reclaimable[1] !=
        (long)(nv_rs_wb_ho_pool.pages + nv_rs_pat_pool.pages)) {
        fprintf(stderr, "FAIL (%s): NR_KERNEL_MISC_RECLAIMABLE=%ld != pooled=%llu\n",
                where,
                g_misc_reclaimable[0] + g_misc_reclaimable[1],
                (unsigned long long)(nv_rs_wb_ho_pool.pages + nv_rs_pat_pool.pages));
        return 1;
    }
#endif
    return 0;
}

static struct shrinker *pool_shrinker_ptr(struct nv_rs_ho_pool *pool)
{
#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 7, 0)
    return pool->shrinker;
#else
    return pool->shrinker_registered ? &pool->shrinker : NULL;
#endif
}

/* Mirrors nv_rs_rmapi_gpu_add() + misc_register rollback using the real extracted helpers. */
static int sim_gpu_add(struct nv_rs_rmapi_gpu_node *node, u32 boot0, bool fail_misc_register)
{
    bool added_gsp = nv_rs_wb_ho_track_gpu_node_locked(node, boot0);

    nv_rs_wb_ho_note_gpu_change(added_gsp, 1);
    if (fail_misc_register) {
        bool was_gsp = false;
        if (nv_rs_wb_ho_take_gpu_node_locked(node, &was_gsp))
            nv_rs_wb_ho_note_gpu_change(was_gsp, -1);
        return -ENOMEM;
    }
    return 0;
}

static void sim_gpu_remove(struct nv_rs_rmapi_gpu_node *node)
{
    bool was_gsp = false;

    if (nv_rs_wb_ho_take_gpu_node_locked(node, &was_gsp))
        nv_rs_wb_ho_note_gpu_change(was_gsp, -1);
}

static void reset_all(void)
{
    nv_rs_ho_pool_exit(&nv_rs_wb_ho_pool);
    nv_rs_ho_pool_exit(&nv_rs_pat_pool);
    if (g_misc_reclaimable_violation || g_misc_reclaimable[0] != 0 || g_misc_reclaimable[1] != 0) {
        fprintf(stderr, "FAIL (reset_all): leaked NR_KERNEL_MISC_RECLAIMABLE [%ld, %ld] violation=%d\n",
                g_misc_reclaimable[0], g_misc_reclaimable[1], (int)g_misc_reclaimable_violation);
        exit(1);
    }
    g_misc_reclaimable_calls = 0;
    memset(nv_rs_pool_claims, 0, sizeof(nv_rs_pool_claims));
    memset(nv_rs_pool_credit, 0, sizeof(nv_rs_pool_credit));
    nv_rs_rmapi_alloc_lock.locked = false;
    nv_rs_sysmem_pool_lock.locked = false;
    g_spin_depth = 0;
    memset(g_held_spinlocks, 0, sizeof(g_held_spinlocks));
    g_reclaimable_asserted_lock = NULL;
    g_lock_order_violation = false;
    g_warn_count = 0;
    g_trace_len = 0;
    g_shrinker_reg_calls = 0;
    g_shrinker_unreg_calls = 0;
    g_cancel_work_calls = 0;
    g_shrinker_alloc_fail = false;
    g_register_shrinker_rc = 0;
    g_pat_enabled = true;
    g_ledger_reserved = 0;
    g_ledger_map_reserved = 0;
    g_ledger_live = 0;
    g_ledger_pool_claim = 0;
    g_ledger_memory_max = 1024;
    g_ledger_underflow = false;
    g_wb_o0_pages = 0;
    memset(g_wb_o0_stack, 0, sizeof(g_wb_o0_stack));
    g_fresh_next = 0;
    memset(g_reg_allocs, 0, sizeof(g_reg_allocs));
    g_reg_next_tok = 1;
    memset(&g_last_telem, 0, sizeof(g_last_telem));
    g_make_wc_calls = 0;
    g_make_uc_calls = 0;
    g_may_release_calls = 0;
    g_o0_pool_push_calls = 0;
    system_memory_pool_retain_mb = 0;
    g_clear_page_calls = 0;
    g_wc_mb_calls = 0;
    g_set_pages_wb_calls = 0;
    g_free_page_calls = 0;
    g_queue_work_calls = 0;
    g_flush_work_calls = 0;
    g_set_pages_wb_rc = 0;
    pat_page_pool_mb = 160;
    gsp_abi = 620;
    g_ga10x_gsp = false;
    nv_rs_profile_version[0] = '\0';
    atomic_set(&nv_rs_wb_ho_live_gsp_gpus, 1);
    atomic_set(&nv_rs_wb_ho_live_pregsp_gpus, 0);
    wb_highorder_pool_mb = -1;
    nv_rs_ho_pool_init(&nv_rs_wb_ho_pool);
    nv_rs_ho_pool_init(&nv_rs_pat_pool);
    for (size_t i = 0; i < 1024; i++) {
        g_pages[i].pfn = 512UL + i;
        g_pages[i].refcount = 1;
        g_pages[i].node = 0;
        g_pages[i].highmem = false;
        g_pages[i].compound = false;
        g_pages[i].vaddr = &g_backing_mem[i * PAGE_SIZE];
        memset(g_pages[i].vaddr, 0xA5, PAGE_SIZE);
    }
}

/* Simulates AllocLedger::reserve(..., can_reuse=true) against `kind`. */
static bool mock_reserve_reuse(enum nv_rs_pool_kind kind, u64 count, u64 *local_claim)
{
    u64 total_pool = nv_rs_rmapi_total_pool_pages();
    u64 unclaimed_pool = total_pool > g_ledger_pool_claim ? total_pool - g_ledger_pool_claim : 0;
    u64 credit = min_t(u64, count, unclaimed_pool);
    u64 new_reserved = g_ledger_reserved + count;
    u64 new_claim = g_ledger_pool_claim + credit;
    u64 effective_pool = total_pool > new_claim ? total_pool - new_claim : 0;

    if (new_reserved + effective_pool > g_ledger_memory_max)
        return false;
    g_ledger_reserved = new_reserved;
    g_ledger_pool_claim = new_claim;
    nv_rs_pool_claims[kind] += count;
    nv_rs_pool_credit[kind] += credit;
    *local_claim = count;
    return true;
}

static bool mock_can_fit_fresh(u64 need)
{
    u64 total_pool = nv_rs_rmapi_total_pool_pages();
    u64 effective_pool = total_pool > g_ledger_pool_claim ? total_pool - g_ledger_pool_claim : 0;
    return g_ledger_reserved + effective_pool + need <= g_ledger_memory_max;
}

static void push_chunk(struct nv_rs_ho_pool *pool, size_t page_base, u32 span)
{
    struct page *arr[512];
    for (u32 i = 0; i < span; i++)
        arr[i] = &g_pages[page_base + i];
    u64 leftover = nv_rs_ho_pool_push_pages(pool, arr, span);
    if (leftover != 0) {
        fprintf(stderr, "FAIL: push_chunk leftover=%llu\n", (unsigned long long)leftover);
        exit(1);
    }
}

int main(void)
{
    static struct page *out[512];

    /* =========================================================================
     * Scenario 1: Mixed clean/dirty orders — eligibility matches pop selection.
     * 1 clean order-4 (16p) + 1 dirty order-5 (32p), request 32p:
     * must qualify for reuse AND pop all 32p (dirty order-5, scrubbed inline),
     * leaving the clean order-4 intact with zero shortfall!
     * ========================================================================= */
    reset_all();
    push_chunk(&nv_rs_wb_ho_pool, 0, 16);   /* order-4 at pfn 512 (aligned to 16) */
    /* Background-scrub the order-4 chunk clean via the real work function. */
    nv_rs_ho_scrub_work_fn(&nv_rs_wb_ho_pool.scrub_work);
    CHECK(g_clear_page_calls == 16, "sc1: background scrubbed order-4 clean");
    CHECK(!list_empty(&nv_rs_wb_ho_pool.clean_list[0]), "sc1: order-4 is clean");

    push_chunk(&nv_rs_wb_ho_pool, 32, 32);  /* order-5 at pfn 544 (aligned to 32), stays dirty */
    CHECK(!list_empty(&nv_rs_wb_ho_pool.dirty_list[1]), "sc1: order-5 is dirty");

    {
        u64 local_claim = 0;
        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(nv_rs_ho_pool_can_reuse(&nv_rs_wb_ho_pool, 32, 0),
              "sc1: 32p request qualifies for reuse");
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB_HO, 32, &local_claim), "sc1: reserve");
        mutex_unlock(&nv_rs_rmapi_alloc_lock);
        CHECK(check_invariants("sc1 after reserve") == 0, "sc1 invariants");

        g_clear_page_calls = 0;
        u64 popped = nv_rs_ho_pool_pop_pages(&nv_rs_wb_ho_pool, out, 32,
                                             NV_RS_POOL_WB_HO, &local_claim);
        CHECK(popped == 32, "sc1: popped all 32 pages with zero shortfall");
        CHECK(local_claim == 0, "sc1: claim fully consumed");
        CHECK(g_clear_page_calls == 32, "sc1: dirty order-5 scrubbed inline");
        CHECK(out[0] == &g_pages[32], "sc1: returned exact-fit order-5 chunk");
        CHECK(out[0]->vaddr[0] == 0, "sc1: popped page zeroed");
        CHECK(!list_empty(&nv_rs_wb_ho_pool.clean_list[0]),
              "sc1: clean order-4 left intact in pool");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 16, "sc1: 16p remaining");
        CHECK(check_invariants("sc1 after pop") == 0, "sc1 invariants after pop");
    }

    /* Same-order tie: 1 clean order-4 + 1 dirty order-4, request 16 -> prefers clean! */
    push_chunk(&nv_rs_wb_ho_pool, 64, 16);  /* dirty order-4 */
    {
        u64 local_claim = 0;
        g_clear_page_calls = 0;
        u64 popped = nv_rs_ho_pool_pop_pages(&nv_rs_wb_ho_pool, out, 16,
                                             NV_RS_POOL_NONE, &local_claim);
        CHECK(popped == 16, "sc1b: popped 16p");
        CHECK(g_clear_page_calls == 0, "sc1b: preferred clean chunk (zero inline scrub)");
        CHECK(out[0] == &g_pages[0], "sc1b: popped the clean order-4 chunk");
        CHECK(!list_empty(&nv_rs_wb_ho_pool.dirty_list[0]), "sc1b: dirty order-4 still pooled");
        CHECK(check_invariants("sc1b") == 0, "sc1b invariants");
    }

    /* =========================================================================
     * Scenario 2: Concurrent scrub & claim transitions.
     * 16p WB_HO reservation outstanding against sole dirty order-4 chunk;
     * scrub worker takes the chunk -> credit must immediately drop 16 -> 0!
     * ========================================================================= */
    reset_all();
    push_chunk(&nv_rs_wb_ho_pool, 0, 16);
    {
        u64 local_claim = 0;
        struct nv_rs_ho_chunk *scrubbing;

        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(nv_rs_ho_pool_can_reuse(&nv_rs_wb_ho_pool, 16, 0), "sc2a: can_reuse");
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB_HO, 16, &local_claim), "sc2a: reserve");
        mutex_unlock(&nv_rs_rmapi_alloc_lock);
        CHECK(nv_rs_pool_credit[NV_RS_POOL_WB_HO] == 16 && g_ledger_pool_claim == 16,
              "sc2a: 16p credit active");

        /* Worker removes dirty chunk into scrub -> must retire credit to 0 immediately! */
        scrubbing = nv_rs_ho_pool_scrub_take(&nv_rs_wb_ho_pool);
        CHECK(scrubbing != NULL, "sc2a: scrub worker took chunk");
        CHECK(ho_avail(&nv_rs_wb_ho_pool) == 0, "sc2a: avail == 0 during scrub");
        CHECK(nv_rs_pool_credit[NV_RS_POOL_WB_HO] == 0, "sc2a: credit retired on scrub take");
        CHECK(g_ledger_pool_claim == 0, "sc2a: ledger pool_claim retired on scrub take");
        CHECK(check_invariants("sc2a during scrub") == 0, "sc2a invariant holds during scrub");

        /* Subcase 2a: Reserving thread pops while chunk is in scrub -> shortfall -> release. */
        u64 popped = nv_rs_ho_pool_pop_pages(&nv_rs_wb_ho_pool, out, 16,
                                             NV_RS_POOL_WB_HO, &local_claim);
        CHECK(popped == 0 && local_claim == 16, "sc2a: pop returns 0 while chunk in scrub");
        mutex_lock(&nv_rs_rmapi_alloc_lock);
        nv_rs_pool_claim_release_locked(NV_RS_POOL_WB_HO, &local_claim);
        mutex_unlock(&nv_rs_rmapi_alloc_lock);
        CHECK(local_claim == 0 && nv_rs_pool_claims[NV_RS_POOL_WB_HO] == 0,
              "sc2a: claim released cleanly");
        CHECK(check_invariants("sc2a after shortfall release") == 0,
              "sc2a zero double-debit on shortfall release");

        CHECK(nv_rs_ho_pool_scrub_chunk(&nv_rs_wb_ho_pool, scrubbing, true), "sc2a: scrub ok");
        CHECK(nv_rs_ho_pool_scrub_finish(&nv_rs_wb_ho_pool, scrubbing, true), "sc2a: finish ok");
        CHECK(ho_avail(&nv_rs_wb_ho_pool) == 16, "sc2a: chunk back as clean");
        CHECK(check_invariants("sc2a after scrub finish") == 0, "sc2a final invariants");
    }

    /* Subcase 2b: Worker takes chunk (retiring credit), finishes scrub BEFORE pop;
     * reserving thread then pops the now-clean chunk with zero double-debit. */
    reset_all();
    push_chunk(&nv_rs_wb_ho_pool, 0, 16);
    {
        u64 local_claim = 0;
        struct nv_rs_ho_chunk *scrubbing;

        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB_HO, 16, &local_claim), "sc2b: reserve");
        mutex_unlock(&nv_rs_rmapi_alloc_lock);

        scrubbing = nv_rs_ho_pool_scrub_take(&nv_rs_wb_ho_pool);
        CHECK(scrubbing != NULL && g_ledger_pool_claim == 0, "sc2b: credit retired on take");
        CHECK(check_invariants("sc2b during scrub") == 0, "sc2b during scrub");
        CHECK(nv_rs_ho_pool_scrub_chunk(&nv_rs_wb_ho_pool, scrubbing, true), "sc2b: scrub ok");
        CHECK(nv_rs_ho_pool_scrub_finish(&nv_rs_wb_ho_pool, scrubbing, true), "sc2b: finish ok");

        g_clear_page_calls = 0;
        u64 popped = nv_rs_ho_pool_pop_pages(&nv_rs_wb_ho_pool, out, 16,
                                             NV_RS_POOL_WB_HO, &local_claim);
        CHECK(popped == 16 && g_clear_page_calls == 0, "sc2b: popped clean chunk");
        CHECK(local_claim == 0 && nv_rs_pool_claims[NV_RS_POOL_WB_HO] == 0, "sc2b: claim cleared");
        CHECK(check_invariants("sc2b after pop") == 0, "sc2b zero double-debit");
    }

    /* =========================================================================
     * Scenario 3: Cap reduction to 0 with outstanding claims.
     * 2x order-4 (32p), 16p claimed -> lower cap to 0 -> 16p unclaimed trimmed
     * immediately, 16p claimed preserved with cap_trim_pending=1 -> claim release
     * triggers deferred trim down to 0.
     * ========================================================================= */
    reset_all();
    push_chunk(&nv_rs_wb_ho_pool, 0, 16);
    push_chunk(&nv_rs_wb_ho_pool, 16, 16);
    {
        u64 local_claim = 0;
        bool need_trim = false;

        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB_HO, 16, &local_claim), "sc3: reserve 16p");
        mutex_unlock(&nv_rs_rmapi_alloc_lock);

        WRITE_ONCE(wb_highorder_pool_mb, 0);
        nv_rs_ho_pool_trim_to(&nv_rs_wb_ho_pool, 0, true, true);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 16,
              "sc3: unclaimed 16p freed immediately, claimed 16p preserved");
        CHECK(atomic_read(&nv_rs_wb_ho_pool.cap_trim_pending) == 1,
              "sc3: cap_trim_pending latched");
        CHECK(check_invariants("sc3 after cap=0") == 0, "sc3 invariants");

        /* Pool disabled by cap==0 -> pop returns 0 -> shortfall releases claim & trims cap. */
        CHECK(nv_rs_ho_pool_pop_pages(&nv_rs_wb_ho_pool, out, 16,
                                      NV_RS_POOL_WB_HO, &local_claim) == 0,
              "sc3: pop returns 0 when cap==0");
        mutex_lock(&nv_rs_rmapi_alloc_lock);
        need_trim = nv_rs_pool_claim_finish_locked(NV_RS_POOL_WB_HO, &local_claim);
        mutex_unlock(&nv_rs_rmapi_alloc_lock);
        CHECK(need_trim, "sc3: shortfall detects cap_trim_pending");
        nv_rs_ho_pool_maybe_trim_cap(&nv_rs_wb_ho_pool);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0,
              "sc3: deferred trim freed remaining 16p");
        CHECK(atomic_read(&nv_rs_wb_ho_pool.cap_trim_pending) == 0,
              "sc3: cap_trim_pending cleared");
        CHECK(check_invariants("sc3 done") == 0, "sc3 done invariants");
    }

    /* =========================================================================
     * Scenario 4: Deferred trimming after rollback (nv_rs_rmapi_unreserve_alloc_parts).
     * ========================================================================= */
    reset_all();
    push_chunk(&nv_rs_wb_ho_pool, 0, 16);
    {
        u64 local_claim = 0;

        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB_HO, 16, &local_claim), "sc4: reserve");
        g_ledger_map_reserved += 1;
        mutex_unlock(&nv_rs_rmapi_alloc_lock);

        WRITE_ONCE(wb_highorder_pool_mb, 0);
        nv_rs_ho_pool_trim_to(&nv_rs_wb_ho_pool, 0, true, true);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 16 &&
              atomic_read(&nv_rs_wb_ho_pool.cap_trim_pending) == 1,
              "sc4: pending cap trim held by claim");

        /* Allocation fails before pop -> rollback must release claim AND trim pool to 0. */
        nv_rs_rmapi_unreserve_alloc_parts(16, 1, NV_RS_POOL_WB_HO, &local_claim);
        CHECK(local_claim == 0 && g_ledger_reserved == 0 && g_ledger_map_reserved == 0,
              "sc4: rollback cleared reservations");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0,
              "sc4: rollback triggered deferred cap trim to 0");
        CHECK(atomic_read(&nv_rs_wb_ho_pool.cap_trim_pending) == 0,
              "sc4: cap_trim_pending cleared after rollback");
        CHECK(check_invariants("sc4 done") == 0, "sc4 invariants");
    }

#ifdef CONFIG_X86
    /* =========================================================================
     * Scenario 5: Cross-pool memory_max enforcement, trim order, and isolation.
     * Order-0 WB (32p, 16p claimed) + WB_HO (32p, 16p claimed) + PAT (64p, 32p claimed)
     * = 128p total, memory_max = 128p.
     * ========================================================================= */
    reset_all();
    g_ledger_memory_max = 128;
    g_wb_o0_pages = 32;
    push_chunk(&nv_rs_wb_ho_pool, 0, 16);
    push_chunk(&nv_rs_wb_ho_pool, 16, 16);
    push_chunk(&nv_rs_pat_pool, 64, 32);
    push_chunk(&nv_rs_pat_pool, 96, 32);
    {
        u64 c_wb = 0, c_wbho = 0, c_pat = 0;

        CHECK(nv_rs_rmapi_total_pool_pages() == 128, "sc5: 128p across all 3 pools");
        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB, 16, &c_wb), "sc5: reserve WB o0");
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB_HO, 16, &c_wbho), "sc5: reserve WB_HO");
        CHECK(mock_reserve_reuse(NV_RS_POOL_PAT, 32, &c_pat), "sc5: reserve PAT");
        mutex_unlock(&nv_rs_rmapi_alloc_lock);
        CHECK(check_invariants("sc5 initial claims") == 0, "sc5 initial invariants");

        /* With 64p reserved + 64p unclaimed pooled = 128p, a 48p fresh alloc cannot fit! */
        CHECK(!mock_can_fit_fresh(48), "sc5: fresh 48p blocked by memory_max before trim");

        /* Pass 1 trim to target=80 preserves all 3 in-flight claims while trimming idle
         * chunks across order-0 WB -> WB_HO -> PAT. */
        CHECK(nv_rs_rmapi_trim_pools_to(80, 128, true), "sc5: pass-1 trim made progress");
        CHECK(g_wb_o0_pages == 16, "sc5: order-0 WB preserved 16p claim");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 16,
              "sc5: WB_HO preserved 16p claim");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_pat_pool) == 32,
              "sc5: PAT preserved 32p claim");
        CHECK(nv_rs_pool_credit[NV_RS_POOL_WB] == 16 &&
              nv_rs_pool_credit[NV_RS_POOL_WB_HO] == 16 &&
              nv_rs_pool_credit[NV_RS_POOL_PAT] == 32,
              "sc5: all 3 pools kept full claim credit");
        CHECK(nv_rs_rmapi_total_pool_pages() == 64, "sc5: combined pool reduced to 64 <= 80");
        CHECK(mock_can_fit_fresh(48), "sc5: fresh 48p now fits under memory_max=128");
        CHECK(check_invariants("sc5 after pass-1 trim") == 0, "sc5 pass-1 invariants");

        /* Strict trim to target=0 with preserve_claims=false drains all 3 pools cleanly
         * and retires every pool's credit exactly once without cross-pool double-debit. */
        CHECK(nv_rs_rmapi_trim_pools_to(0, 64, false), "sc5: pass-2 trim drained remaining");
        CHECK(nv_rs_rmapi_total_pool_pages() == 0, "sc5: all 3 pools empty");
        CHECK(g_set_pages_wb_calls == 2, "sc5: both PAT chunks restored to WB on trim");
        CHECK(g_free_page_calls == 96, "sc5: all 96 HO pages returned via __free_page");
        CHECK(g_queue_work_calls > 0 && g_flush_work_calls == 0, "sc5: work counters sane");
        CHECK(g_ledger_pool_claim == 0 &&
              nv_rs_pool_credit[NV_RS_POOL_WB] == 0 &&
              nv_rs_pool_credit[NV_RS_POOL_WB_HO] == 0 &&
              nv_rs_pool_credit[NV_RS_POOL_PAT] == 0,
              "sc5: all credits cleanly retired");
        CHECK(check_invariants("sc5 after full drain") == 0, "sc5 full drain invariants");

        /* Cross-pool reuse isolation + WC PAT scrub mb() check. */
        push_chunk(&nv_rs_wb_ho_pool, 32, 32);
        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(nv_rs_ho_pool_can_reuse(&nv_rs_wb_ho_pool, 32, 0), "sc5: WB_HO can reuse");
        CHECK(!nv_rs_ho_pool_can_reuse(&nv_rs_pat_pool, 32, 0),
              "sc5: PAT cannot reuse WB_HO pages");
        mutex_unlock(&nv_rs_rmapi_alloc_lock);
        push_chunk(&nv_rs_pat_pool, 64, 32);
        nv_rs_ho_scrub_work_fn(&nv_rs_pat_pool.scrub_work);
        CHECK(g_wc_mb_calls == 1, "sc5: WC PAT scrub issued trailing mb()");
    }
#else
    /* Non-x86 cross-pool trim: order-0 WB + WB_HO enforce memory_max without PAT. */
    reset_all();
    g_ledger_memory_max = 64;
    g_wb_o0_pages = 32;
    push_chunk(&nv_rs_wb_ho_pool, 0, 16);
    push_chunk(&nv_rs_wb_ho_pool, 16, 16);
    {
        u64 c_wb = 0, c_wbho = 0;

        CHECK(nv_rs_rmapi_total_pool_pages() == 64, "sc5(non-x86): 64p across WB + WB_HO");
        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB, 16, &c_wb), "sc5(non-x86): reserve WB o0");
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB_HO, 16, &c_wbho), "sc5(non-x86): reserve WB_HO");
        mutex_unlock(&nv_rs_rmapi_alloc_lock);
        CHECK(!mock_can_fit_fresh(48), "sc5(non-x86): fresh 48p blocked before trim");
        CHECK(nv_rs_rmapi_trim_pools_to(32, 64, true), "sc5(non-x86): pass-1 trim");
        CHECK(g_wb_o0_pages == 16 && nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 16,
              "sc5(non-x86): pass-1 preserved claims");
        CHECK(nv_rs_rmapi_trim_pools_to(0, 32, false), "sc5(non-x86): pass-2 full drain");
        CHECK(mock_can_fit_fresh(32), "sc5(non-x86): fresh 32p fits after drain");
        CHECK(check_invariants("sc5(non-x86) done") == 0, "sc5(non-x86) invariants");
    }
#endif

    /* =========================================================================
     * Scenario 6: Cap lowered to 0 while the sole WB chunk is in scrub AND
     * scrub_finish returns the chunk to clean_list right after detach_locked's
     * spin_unlock(&pool->lock) (before trim_to checks in_scrub).
     * saw_in_scrub captured atomically under pool->lock must still flush/retry
     * and leave zero pages cached.
     * ========================================================================= */
    reset_all();
    push_chunk(&nv_rs_wb_ho_pool, 0, 16);
    {
        struct nv_rs_ho_chunk *taken = nv_rs_ho_pool_scrub_take(&nv_rs_wb_ho_pool);
        CHECK(taken != NULL && taken->nr_pages == 16, "sc6: took sole chunk for scrub");
        CHECK(atomic64_read(&nv_rs_wb_ho_pool.in_scrub_total) == 16, "sc6: in_scrub == 16");

        WRITE_ONCE(wb_highorder_pool_mb, 0);
        g_race_scrub_chunk = taken;
        g_race_hook_ran = false;
        g_on_spin_unlock = race_finish_scrub_on_unlock;
        nv_rs_ho_pool_trim_to(&nv_rs_wb_ho_pool, 0, true, true);
        g_on_spin_unlock = NULL;

        CHECK(g_race_hook_ran, "sc6: race hook ran scrub_finish right after detach spin_unlock");
        CHECK(g_flush_work_calls == 1, "sc6: trim_to flushed scrub work via saw_in_scrub");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0,
              "sc6: sole WB chunk drained to 0 despite scrub_finish race");
        CHECK(g_free_page_calls == 16, "sc6: all 16 pages freed");
        CHECK(atomic_read(&nv_rs_wb_ho_pool.cap_trim_pending) == 0,
              "sc6: cap_trim_pending cleared");
        CHECK(check_invariants("sc6 done") == 0, "sc6 done invariants");
    }

    /* =========================================================================
     * Scenario 7: Real nv_rs_rmapi_os_alloc_pages() + nv_rs_rmapi_alloc_destroy()
     * + nv_rs_wb_ho_pool_cap_set():
     * - Enabled retention (512 MiB): WB routes into WB_HO (not PAT), WC routes
     *   into PAT (not WB_HO), UC- enters neither high-order pool.
     * - Lowering cap to "0" via real module-param setter drains idle WB_HO chunks
     *   immediately and disables subsequent WB retention on destroy.
     * ========================================================================= */
    reset_all();
    {
        u64 tok_wb1 = 0, tok_wb2 = 0, tok_wc = 0, tok_uc = 0, tok_wb3 = 0;
        struct kernel_param kp = { .arg = &wb_highorder_pool_mb };

        /* 7a. Enabled WB retention: fresh 32p WB alloc -> destroy pushes into WB_HO. */
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok_wb1) == 0,
              "sc7: fresh WB 32p alloc succeeds");
        CHECK(g_last_telem.count == 32 && g_last_telem.ho_pooled == 0 &&
              g_last_telem.o0_pooled == 0 && g_last_telem.fresh == 32,
              "sc7: fresh WB telemetry accounts 32p as fresh");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok_wb1], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc7: WB destroy routed 32p into WB_HO pool");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_pat_pool) == 0 && g_wb_o0_pages == 0,
              "sc7: WB destroy did not pollute PAT or order-0 pool");

        /* 7b. Next WB 32p alloc reuses WB_HO cleanly with exact telemetry. */
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok_wb2) == 0,
              "sc7: reused WB 32p alloc succeeds");
        CHECK(g_last_telem.count == 32 && g_last_telem.ho_pooled == 32 &&
              g_last_telem.o0_pooled == 0 && g_last_telem.fresh == 0,
              "sc7: reused WB telemetry accounts 32p as ho_pooled");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0,
              "sc7: WB_HO emptied after reuse");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok_wb2], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc7: WB_HO refilled on second destroy");

        /* 7c. WC (cache=2) routes to PAT pool on x86 (or UC- direct free on non-x86);
         * UC- (cache=1) enters neither high-order pool. */
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 2, &tok_wc) == 0,
              "sc7: WC 32p alloc succeeds");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc7: WC alloc did not pop from WB_HO");
#ifdef CONFIG_X86
        CHECK(g_make_wc_calls == 1, "sc7: WC alloc converted fresh pages to WC");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok_wc], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_pat_pool) == 32 &&
              nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc7: WC destroy routed into PAT pool separately from WB_HO");
#else
        CHECK(g_make_wc_calls == 0 && g_make_uc_calls == 1,
              "sc7: non-x86 WC alloc falls back to UC-");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok_wc], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_pat_pool) == 0 &&
              nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc7: non-x86 WC destroy bypasses disabled PAT pool");
#endif

        unsigned int uc_before = g_make_uc_calls;
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 1, &tok_uc) == 0,
              "sc7: UC- 32p alloc succeeds");
        CHECK(g_make_uc_calls == uc_before + 1, "sc7: UC- alloc converted fresh pages to UC-");
        unsigned int frees_before_uc = g_free_page_calls;
        u64 pat_before_uc = nv_rs_ho_pool_total_pages(&nv_rs_pat_pool);
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok_uc], 32);
        CHECK(g_free_page_calls == frees_before_uc + 32,
              "sc7: UC- destroy freed directly without entering HO pools");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_pat_pool) == pat_before_uc &&
              nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc7: UC- destroy left both HO pools unchanged");

        /* 7d. Real module-param setter rejects invalid values, and lowering cap to "0"
         * trims idle WB_HO immediately and disables retention on subsequent WB destroy. */
        CHECK(nv_rs_wb_ho_pool_cap_set("bad", &kp) == -EINVAL,
              "sc7: cap_set rejects non-numeric input");
        CHECK(nv_rs_wb_ho_pool_cap_set("-2", &kp) == -EINVAL,
              "sc7: cap_set rejects values below -1");
        CHECK(READ_ONCE(wb_highorder_pool_mb) == -1, "sc7: failed cap_set kept -1 (auto)");
        CHECK(nv_rs_wb_ho_pool_cap_mb() == NV_RS_WB_HO_POOL_R620_AUTO_MB,
              "sc7: auto cap resolves to 256 MiB on gsp_abi=620");
        unsigned int frees_before_cap0 = g_free_page_calls;
        CHECK(nv_rs_wb_ho_pool_cap_set("0", &kp) == 0, "sc7: cap_set(\"0\") succeeds");
        CHECK(READ_ONCE(wb_highorder_pool_mb) == 0, "sc7: cap lowered to 0");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0,
              "sc7: cap_set(\"0\") immediately drained idle WB_HO chunks");
        CHECK(g_free_page_calls == frees_before_cap0 + 32,
              "sc7: cap_set(\"0\") freed all 32 idle WB_HO pages");
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok_wb3) == 0,
              "sc7: WB alloc with cap=0 succeeds");
        frees_before_cap0 = g_free_page_calls;
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok_wb3], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0,
              "sc7: WB destroy with cap=0 retains zero pages in WB_HO");
        CHECK(g_free_page_calls == frees_before_cap0 + 32,
              "sc7: WB destroy with cap=0 frees directly to buddy");
        CHECK(check_invariants("sc7 done") == 0, "sc7 done invariants");
    }

    /* =========================================================================
     * Scenario 8: Mixed order-0 WB + high-order WB allocation and complete
     * allocation-source telemetry (o0_pooled + ho_pooled + fresh == count).
     * ========================================================================= */
    reset_all();
    {
        u64 tok_o0_only = 0, tok_mixed = 0;

        /* 8a. 16-page WB alloc served 100% from order-0 WB pool reports o0_pooled=16. */
        for (size_t i = 0; i < 16; i++)
            g_wb_o0_stack[g_wb_o0_pages++] = &g_pages[i];
        CHECK(nv_rs_rmapi_os_alloc_pages(16, PAGE_SIZE, false, 0, &tok_o0_only) == 0,
              "sc8a: order-0 pooled 16p WB alloc succeeds");
        CHECK(g_last_telem.count == 16 && g_last_telem.o0_pooled == 16 &&
              g_last_telem.ho_pooled == 0 && g_last_telem.fresh == 0,
              "sc8a: telemetry explicitly accounts all 16 order-0 pooled pages");
        CHECK(g_wb_o0_pages == 0, "sc8a: order-0 pool drained");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok_o0_only], 16);

        /* 8b. Mixed 50-page WB alloc: 32p from WB_HO + 16p from order-0 WB + 2p fresh. */
        reset_all();
        push_chunk(&nv_rs_wb_ho_pool, 0, 32);
        for (size_t i = 0; i < 16; i++)
            g_wb_o0_stack[g_wb_o0_pages++] = &g_pages[64 + i];
        CHECK(nv_rs_rmapi_os_alloc_pages(50, PAGE_SIZE, false, 0, &tok_mixed) == 0,
              "sc8b: mixed 50p WB alloc succeeds");
        CHECK(g_last_telem.count == 50 && g_last_telem.ho_pooled == 32 &&
              g_last_telem.o0_pooled == 16 && g_last_telem.fresh == 2,
              "sc8b: mixed telemetry sums to exact 50p (32 ho_pooled + 16 o0_pooled + 2 fresh)");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0 && g_wb_o0_pages == 0,
              "sc8b: both WB pools consumed cleanly");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok_mixed], 50);
        CHECK(check_invariants("sc8 done") == 0, "sc8 done invariants");
    }

    /* =========================================================================
     * Scenario 9: Real shrinker callbacks (count_objects / scan_objects) registered
     * by production nv_rs_ho_pool_init() and real cap_set() with active claims.
     * ========================================================================= */
    reset_all();
    {
        struct shrinker *shr = pool_shrinker_ptr(&nv_rs_wb_ho_pool);
        struct shrink_control sc_atomic = { .gfp_mask = 0, .nr_to_scan = 32 };
        struct shrink_control sc_partial = { .gfp_mask = GFP_KERNEL, .nr_to_scan = 16 };
        struct shrink_control sc_full = { .gfp_mask = GFP_KERNEL, .nr_to_scan = 32 };
        struct kernel_param kp = { .arg = &wb_highorder_pool_mb };
        u64 my_claim = 0;

        CHECK(shr != NULL && shr->active, "sc9: production init registered WB_HO shrinker");
        CHECK(nv_rs_ho_pool_from_shrinker(shr) == &nv_rs_wb_ho_pool,
              "sc9: shrinker maps back to WB_HO pool");
        CHECK(shr->count_objects == nv_rs_ho_shrinker_count &&
              shr->scan_objects == nv_rs_ho_shrinker_scan &&
              shr->seeks == 1 && shr->batch == 512,
              "sc9: production init populated shrinker callbacks and tuning");
        push_chunk(&nv_rs_wb_ho_pool, 0, 16);
        push_chunk(&nv_rs_wb_ho_pool, 16, 16);

        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB_HO, 16, &my_claim),
              "sc9: reserve 16p claim on 32p WB_HO pool");
        /* Contended alloc_lock must cause shrinker trylock to bail out cleanly. */
        CHECK(shr->scan_objects(shr, &sc_partial) == SHRINK_STOP,
              "sc9: shrinker scan stops on contended alloc_lock");
        mutex_unlock(&nv_rs_rmapi_alloc_lock);

        CHECK(shr->count_objects(shr, &sc_full) == 32,
              "sc9: shrinker_count reports 32 cached pages");
        CHECK(shr->scan_objects(shr, &sc_atomic) == SHRINK_STOP,
              "sc9: non-blocking shrinker scan stops without freeing");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc9: non-blocking scan left all 32p intact");

        /* Partial blocking scan reclaims 16p; remaining 16p still backs the 16p claim. */
        CHECK(shr->scan_objects(shr, &sc_partial) == 16,
              "sc9: partial blocking shrinker scan reclaimed 16 pages");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 16,
              "sc9: 16p chunk remains after partial shrinker reclaim");
        CHECK(nv_rs_pool_credit[NV_RS_POOL_WB_HO] == 16,
              "sc9: reservation credit intact when remaining pages still cover claim");
        CHECK(check_invariants("sc9 after partial shrinker") == 0,
              "sc9 partial shrinker invariants");

        /* Real cap_set("0") while 16p claim is outstanding preserves the claimed chunk and
         * latches cap_trim_pending; unreserving drains the pool to 0 via maybe_trim_cap. */
        CHECK(nv_rs_wb_ho_pool_cap_set("0", &kp) == 0,
              "sc9: cap_set(\"0\") with active claim succeeds");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 16 &&
              atomic_read(&nv_rs_wb_ho_pool.cap_trim_pending) == 1,
              "sc9: cap_set(\"0\") deferred trim for claimed chunk");
        nv_rs_rmapi_unreserve_alloc_parts(16, 0, NV_RS_POOL_WB_HO, &my_claim);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0 &&
              atomic_read(&nv_rs_wb_ho_pool.cap_trim_pending) == 0,
              "sc9: unreserve completed deferred cap trim to 0");
        CHECK(shr->count_objects(shr, &sc_full) == SHRINK_EMPTY,
              "sc9: shrinker_count returns SHRINK_EMPTY on drained pool");
        CHECK(check_invariants("sc9 after cap_set drain") == 0, "sc9 cap_set invariants");

        /* Under OS memory pressure, full shrinker scan reclaims even claimed chunks and
         * retires credit once without underflowing when the waiter later unreserves. */
        CHECK(nv_rs_wb_ho_pool_cap_set("512", &kp) == 0,
              "sc9: re-enable cap to 512 MB");
        push_chunk(&nv_rs_wb_ho_pool, 0, 16);
        push_chunk(&nv_rs_wb_ho_pool, 16, 16);
        my_claim = 0;
        mutex_lock(&nv_rs_rmapi_alloc_lock);
        CHECK(mock_reserve_reuse(NV_RS_POOL_WB_HO, 16, &my_claim),
              "sc9: reserve 16p claim before full shrinker pressure");
        mutex_unlock(&nv_rs_rmapi_alloc_lock);
        CHECK(shr->scan_objects(shr, &sc_full) == 32,
              "sc9: full blocking shrinker reclaims all 32p under pressure");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0 &&
              nv_rs_pool_credit[NV_RS_POOL_WB_HO] == 0 && g_ledger_pool_claim == 0,
              "sc9: full shrinker retired claim credit cleanly to 0");
        nv_rs_rmapi_unreserve_alloc_parts(16, 0, NV_RS_POOL_WB_HO, &my_claim);
        CHECK(shr->scan_objects(shr, &sc_full) == SHRINK_STOP,
              "sc9: shrinker scan on empty pool returns SHRINK_STOP");
        CHECK(check_invariants("sc9 done") == 0, "sc9 done invariants");
    }

    /* =========================================================================
     * Scenario 10: Active GPU/driver-path -1 (auto) policy through GPU add/remove
     * tracking helpers, including mixed pre-GSP + GSP hosts, multi-GSP unplug,
     * and failed misc_register rollback.
     * ========================================================================= */
    reset_all();
    {
        struct kernel_param kp = { .arg = &wb_highorder_pool_mb };
        struct nv_rs_rmapi_gpu_node gpu_gv100 = { 0 };
        struct nv_rs_rmapi_gpu_node gpu_ad102_a = { 0 };
        struct nv_rs_rmapi_gpu_node gpu_ad102_b = { 0 };
        struct nv_rs_rmapi_gpu_node gpu_fail = { 0 };
        u64 tok1 = 0, tok2 = 0, tok3 = 0, tok4 = 0, tok5 = 0, tok6 = 0, tok7 = 0;
        unsigned int frees_before;
        bool dummy_gsp = false;

        /* Start from zero GPUs so every transition goes through sim_gpu_add/remove. */
        atomic_set(&nv_rs_wb_ho_live_gsp_gpus, 0);
        atomic_set(&nv_rs_wb_ho_live_pregsp_gpus, 0);

        /* 10a. boot0 GSP-RM classification across Kepler–Rubin. */
        CHECK(!nv_rs_boot0_uses_gsp_rm(0x0e4000a1U), "sc10a: Kepler GK104 is pre-GSP");
        CHECK(!nv_rs_boot0_uses_gsp_rm(0x124000a1U), "sc10a: Maxwell GM204 is pre-GSP");
        CHECK(!nv_rs_boot0_uses_gsp_rm(0x134000a1U), "sc10a: Pascal GP104 is pre-GSP");
        CHECK(!nv_rs_boot0_uses_gsp_rm(0x140000a1U), "sc10a: Volta GV100 is pre-GSP");
        CHECK(!nv_rs_boot0_uses_gsp_rm(0x15b000a1U), "sc10a: Volta GV11B is pre-GSP");
        CHECK(nv_rs_boot0_uses_gsp_rm(0x162000a1U), "sc10a: Turing TU102 uses GSP-RM");
        CHECK(nv_rs_boot0_uses_gsp_rm(0x172000a1U), "sc10a: Ampere GA102 uses GSP-RM");
        CHECK(nv_rs_boot0_uses_gsp_rm(0x180000a1U), "sc10a: Hopper GH100 uses GSP-RM");
        CHECK(nv_rs_boot0_uses_gsp_rm(0x192000a1U), "sc10a: Ada AD102 uses GSP-RM");
        CHECK(nv_rs_boot0_uses_gsp_rm(0x1b2000a1U), "sc10a: Blackwell GB202 uses GSP-RM");
        CHECK(nv_rs_boot0_uses_gsp_rm(0x1c0000a1U), "sc10a: Rubin GR100 uses GSP-RM");

        /* 10b. Pure GV100 / pre-GSP, even with gsp_abi=620 -> auto = 0. */
        CHECK(sim_gpu_add(&gpu_gv100, 0x140000a1U, false) == 0, "sc10b: add GV100");
        g_ga10x_gsp = false;
        gsp_abi = 620;
        CHECK(READ_ONCE(wb_highorder_pool_mb) == -1, "sc10b: default param is -1 (auto)");
        CHECK(atomic_read(&nv_rs_wb_ho_live_pregsp_gpus) == 1 &&
              atomic_read(&nv_rs_wb_ho_live_gsp_gpus) == 0,
              "sc10b: live counters reflect 1 pre-GSP, 0 GSP");
        CHECK(nv_rs_wb_ho_pool_cap_mb() == 0 && !nv_rs_ho_pool_enabled(&nv_rs_wb_ho_pool),
              "sc10b: GV100 auto resolves to 0 even when gsp_abi=620");
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok1) == 0,
              "sc10b: WB 32p alloc on GV100 auto succeeds");
        frees_before = g_free_page_calls;
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok1], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0 &&
              g_free_page_calls == frees_before + 32,
              "sc10b: GV100 auto returns all 32 WB pages directly to buddy");

        /* 10c. Simultaneous mixed GV100 + AD102 (pre-GSP added first, then GSP on R620):
         * auto MUST remain 0 so GV100 preserves exact 580.178.04 buddy-free behavior;
         * explicit > 0 cap still overrides and returning to -1 drains. */
        g_ga10x_gsp = true;
        strcpy(nv_rs_profile_version, "620.73.04");
        CHECK(sim_gpu_add(&gpu_ad102_a, 0x192000a1U, false) == 0, "sc10c: add AD102 beside GV100");
        CHECK(atomic_read(&nv_rs_wb_ho_live_pregsp_gpus) == 1 &&
              atomic_read(&nv_rs_wb_ho_live_gsp_gpus) == 1,
              "sc10c: mixed host tracks 1 pre-GSP + 1 GSP");
        CHECK(nv_rs_wb_ho_pool_cap_mb() == 0 && !nv_rs_ho_pool_enabled(&nv_rs_wb_ho_pool),
              "sc10c: mixed GV100+AD102 host keeps auto=0 even on R620 profile");
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok2) == 0,
              "sc10c: WB 32p alloc on mixed host succeeds");
        frees_before = g_free_page_calls;
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok2], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0 &&
              g_free_page_calls == frees_before + 32,
              "sc10c: mixed host auto frees WB pages directly to buddy");

        /* Removing GV100 from mixed host leaves pure AD102 -> auto becomes 256 MiB. */
        sim_gpu_remove(&gpu_gv100);
        CHECK(!nv_rs_wb_ho_take_gpu_node_locked(&gpu_gv100, &dummy_gsp),
              "sc10c: second take on already-removed node is idempotent");
        CHECK(atomic_read(&nv_rs_wb_ho_live_pregsp_gpus) == 0 &&
              atomic_read(&nv_rs_wb_ho_live_gsp_gpus) == 1,
              "sc10c: removing GV100 leaves pure GSP host");
        CHECK(nv_rs_wb_ho_pool_cap_mb() == 256 && nv_rs_ho_pool_enabled(&nv_rs_wb_ho_pool),
              "sc10c: pure AD102 R620 profile auto resolves to 256 MiB");

        /* 10d. Default GA10x R580 & R615 on pure GSP host -> auto = 0; explicit override works. */
        nv_rs_profile_version[0] = '\0';
        CHECK(nv_rs_wb_ho_pool_cap_mb() == 0 && !nv_rs_ho_pool_enabled(&nv_rs_wb_ho_pool),
              "sc10d: default GA10x R580 auto resolves to 0 despite gsp_abi=620");
        strcpy(nv_rs_profile_version, "615.71.09");
        CHECK(nv_rs_wb_ho_pool_cap_mb() == 0 && !nv_rs_ho_pool_enabled(&nv_rs_wb_ho_pool),
              "sc10d: GA10x R615 profile auto resolves to 0");
        nv_rs_profile_version[0] = '\0';
        CHECK(nv_rs_wb_ho_pool_cap_set("256", &kp) == 0,
              "sc10d: explicit cap_set(\"256\") on GA10x R580 succeeds");
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok3) == 0,
              "sc10d: WB 32p alloc succeeds");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok3], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc10d: explicit override retains 32p on GA10x R580");
        frees_before = g_free_page_calls;
        CHECK(nv_rs_wb_ho_pool_cap_set("-1", &kp) == 0,
              "sc10d: cap_set(\"-1\") returns to auto on GA10x R580");
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0 &&
              g_free_page_calls == frees_before + 32,
              "sc10d: returning to auto drained all 32 idle pages on GA10x R580");

        /* 10e. Pure AD102 R620 retains & reuses; hot-adding GV100 immediately drains. */
        strcpy(nv_rs_profile_version, "620.73.04");
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok4) == 0,
              "sc10e: WB 32p alloc on pure AD102 R620 succeeds");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok4], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc10e: pure AD102 R620 retains 32p in WB_HO");
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok5) == 0,
              "sc10e: second WB 32p alloc succeeds");
        CHECK(g_last_telem.ho_pooled == 32 && g_last_telem.fresh == 0,
              "sc10e: second WB alloc reused all 32p from WB_HO");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok5], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc10e: 32p re-pooled before GV100 hot-add");
        frees_before = g_free_page_calls;
        CHECK(sim_gpu_add(&gpu_gv100, 0x140000a1U, false) == 0,
              "sc10e: hot-add GV100 onto live R620 host");
        CHECK(nv_rs_wb_ho_pool_cap_mb() == 0 &&
              nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0 &&
              g_free_page_calls == frees_before + 32,
              "sc10e: hot-adding GV100 immediately drops auto to 0 and drains 32p");
        sim_gpu_remove(&gpu_gv100);
        CHECK(nv_rs_wb_ho_pool_cap_mb() == 256,
              "sc10e: removing GV100 restores auto=256 on pure AD102");

        /* 10f. Multiple live GSP GPUs (2x AD102): removing one preserves retention;
         * removing the second drains idle WB_HO chunks. */
        nv_rs_profile_version[0] = '\0';
        g_ga10x_gsp = false;
        gsp_abi = 580;
        CHECK(nv_rs_wb_ho_pool_cap_mb() == 0, "sc10f: gsp_bringup R580 auto resolves to 0");
        gsp_abi = 620;
        CHECK(sim_gpu_add(&gpu_ad102_b, 0x192000a1U, false) == 0, "sc10f: add second AD102");
        CHECK(atomic_read(&nv_rs_wb_ho_live_gsp_gpus) == 2, "sc10f: 2 live GSP GPUs");
        CHECK(nv_rs_wb_ho_pool_cap_set("-999", &kp) == -EINVAL &&
              READ_ONCE(wb_highorder_pool_mb) == -1,
              "sc10f: negative values < -1 rejected leaving -1 intact");
        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok6) == 0,
              "sc10f: WB 32p alloc on 2x AD102 succeeds");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok6], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc10f: 32p pooled with 2 live GSP GPUs");
        frees_before = g_free_page_calls;
        sim_gpu_remove(&gpu_ad102_b);
        CHECK(atomic_read(&nv_rs_wb_ho_live_gsp_gpus) == 1 &&
              nv_rs_wb_ho_pool_cap_mb() == 256 &&
              nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32 &&
              g_free_page_calls == frees_before,
              "sc10f: removing 1 of 2 GSP GPUs keeps auto=256 and retains 32p");

        /* 10g. Failed misc_register rollback through GPU-add path (both pre-GSP and GSP). */
        CHECK(sim_gpu_add(&gpu_fail, 0x140000a1U, true) == -ENOMEM,
              "sc10g: failed GV100 add returns -ENOMEM");
        CHECK(!gpu_fail.wb_ho_tracked && !gpu_fail.gsp_rm_gpu &&
              atomic_read(&nv_rs_wb_ho_live_pregsp_gpus) == 0 &&
              nv_rs_wb_ho_pool_cap_mb() == 256,
              "sc10g: failed GV100 add rolled back pre-GSP counter cleanly");

        CHECK(nv_rs_rmapi_os_alloc_pages(32, PAGE_SIZE, false, 0, &tok7) == 0,
              "sc10g: WB 32p alloc after failed GV100 add succeeds");
        nv_rs_rmapi_alloc_destroy(g_reg_allocs[tok7], 32);
        CHECK(nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 32,
              "sc10g: pure AD102 still retains after rolled-back GV100 add");

        frees_before = g_free_page_calls;
        sim_gpu_remove(&gpu_ad102_a);
        CHECK(atomic_read(&nv_rs_wb_ho_live_gsp_gpus) == 0 &&
              nv_rs_wb_ho_pool_cap_mb() == 0 &&
              nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0 &&
              g_free_page_calls == frees_before + 32,
              "sc10g: removing last GSP GPU drops auto to 0 and drains 32p");

        CHECK(sim_gpu_add(&gpu_fail, 0x192000a1U, true) == -ENOMEM,
              "sc10g: failed AD102 add returns -ENOMEM");
        CHECK(!gpu_fail.wb_ho_tracked && !gpu_fail.gsp_rm_gpu &&
              atomic_read(&nv_rs_wb_ho_live_gsp_gpus) == 0 &&
              nv_rs_wb_ho_pool_cap_mb() == 0,
              "sc10g: failed AD102 add rolled back GSP counter to 0");

        CHECK(g_may_release_calls > 0, "sc10g: may_release invoked on WB direct-free paths");
        (void)g_o0_pool_push_calls;
        CHECK(check_invariants("sc10 done") == 0, "sc10 done invariants");
    }

    /* =========================================================================
     * Scenario 11: Production nv_rs_ho_pool_init() / nv_rs_ho_pool_exit()
     * lifecycle, shrinker registration failure handling, teardown ordering,
     * and non-x86 / PAT-disabled compatibility paths.
     * ========================================================================= */
    reset_all();
    {
        /* 11a. Shrinker allocation/registration failure leaves pool disabled and
         * makes nv_rs_ho_pool_exit() a clean no-op. */
        nv_rs_ho_pool_exit(&nv_rs_wb_ho_pool);
        g_shrinker_reg_calls = 0;
        g_shrinker_unreg_calls = 0;
        g_cancel_work_calls = 0;
        g_shrinker_alloc_fail = true;
        g_register_shrinker_rc = -ENOMEM;
        nv_rs_ho_pool_init(&nv_rs_wb_ho_pool);
        CHECK(!nv_rs_wb_ho_pool.inited &&
              atomic_read(&nv_rs_wb_ho_pool.stopping) == 1 &&
              !nv_rs_ho_pool_enabled(&nv_rs_wb_ho_pool) &&
              pool_shrinker_ptr(&nv_rs_wb_ho_pool) == NULL &&
              g_shrinker_reg_calls == 0,
              "sc11a: failed shrinker init leaves WB_HO disabled");
        nv_rs_ho_pool_exit(&nv_rs_wb_ho_pool);
        CHECK(g_shrinker_unreg_calls == 0 && g_cancel_work_calls == 0,
              "sc11a: exit after failed init is a clean no-op");
        g_shrinker_alloc_fail = false;
        g_register_shrinker_rc = 0;

        /* 11b. Successful init + populated dirty/clean chunks -> exit tears down in
         * exact order: shrinker unregister -> cancel_work_sync -> free pages -> inited=false. */
        nv_rs_ho_pool_init(&nv_rs_wb_ho_pool);
        CHECK(nv_rs_wb_ho_pool.inited && atomic_read(&nv_rs_wb_ho_pool.stopping) == 0 &&
              pool_shrinker_ptr(&nv_rs_wb_ho_pool) != NULL,
              "sc11b: production init succeeded");
        push_chunk(&nv_rs_wb_ho_pool, 0, 16);
        nv_rs_ho_scrub_work_fn(&nv_rs_wb_ho_pool.scrub_work);
        push_chunk(&nv_rs_wb_ho_pool, 32, 32);
        g_trace_len = 0;
        g_free_page_calls = 0;
        g_warn_count = 0;
        nv_rs_ho_pool_exit(&nv_rs_wb_ho_pool);
        CHECK(!nv_rs_wb_ho_pool.inited &&
              atomic_read(&nv_rs_wb_ho_pool.stopping) == 1 &&
              pool_shrinker_ptr(&nv_rs_wb_ho_pool) == NULL &&
              nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0 &&
              g_free_page_calls == 48 &&
              g_warn_count == 0,
              "sc11b: production exit drained all 48p cleanly with zero warnings");
        CHECK(g_trace_len == 3 &&
              g_trace[0] == EV_SHRINKER_UNREG &&
              g_trace[1] == EV_CANCEL_WORK &&
              g_trace[2] == EV_FREE_PAGE,
              "sc11b: exit ordering is shrinker_unreg -> cancel_work_sync -> free_pages");
        /* Second exit must be a no-op. */
        g_trace_len = 0;
        nv_rs_ho_pool_exit(&nv_rs_wb_ho_pool);
        CHECK(g_trace_len == 0, "sc11b: second exit is a clean no-op");

        /* 11c. PAT-disabled / non-x86 behavior and WC leaked-page exit accounting. */
#ifdef CONFIG_X86
        nv_rs_ho_pool_exit(&nv_rs_pat_pool);
        g_pat_enabled = false;
        g_shrinker_reg_calls = 0;
        nv_rs_ho_pool_init(&nv_rs_pat_pool);
        CHECK(!nv_rs_pat_pool.inited && !nv_rs_ho_pool_enabled(&nv_rs_pat_pool) &&
              g_shrinker_reg_calls == 0,
              "sc11c: pat_enabled()==false leaves PAT pool disabled without shrinker");
        g_pat_enabled = true;
        nv_rs_ho_pool_init(&nv_rs_pat_pool);
        CHECK(nv_rs_pat_pool.inited && pool_shrinker_ptr(&nv_rs_pat_pool) != NULL,
              "sc11c: PAT pool initializes when pat_enabled()==true");
        push_chunk(&nv_rs_pat_pool, 64, 32);
        g_set_pages_wb_rc = -EINVAL;
        g_warn_count = 0;
        nv_rs_ho_pool_exit(&nv_rs_pat_pool);
        CHECK(!nv_rs_pat_pool.inited &&
              atomic64_read(&nv_rs_pat_pool.leaked_total) == 32 &&
              atomic64_read(&nv_rs_pat_pool.total) == 32 &&
              atomic64_read(&nv_rs_pat_pool.pending_free_total) == 0 &&
              g_warn_count == 0,
              "sc11c: exit accounts WC set_pages_wb failure in leaked_total without WARN");
        g_set_pages_wb_rc = 0;
#else
        CHECK(!nv_rs_pat_wc_supported() &&
              !nv_rs_pat_pool.inited &&
              !nv_rs_ho_pool_enabled(&nv_rs_pat_pool) &&
              pool_shrinker_ptr(&nv_rs_pat_pool) == NULL,
              "sc11c: non-x86 leaves PAT pool disabled on init without shrinker");
        {
            LIST_HEAD(bad_wc);
            struct nv_rs_ho_chunk *c = (struct nv_rs_ho_chunk *)calloc(1, sizeof(*c));
            CHECK(c != NULL, "sc11c: alloc synthetic WC chunk");
            c->head = &g_pages[0];
            c->nr_pages = 32;
            list_add_tail(&c->node, &bad_wc);
            atomic64_set(&nv_rs_pat_pool.total, 32);
            atomic64_set(&nv_rs_pat_pool.pending_free_total, 32);
            atomic64_set(&nv_rs_pat_pool.leaked_total, 0);
            CHECK(nv_rs_ho_chunk_free_list(&nv_rs_pat_pool, &bad_wc) == 0 &&
                  atomic64_read(&nv_rs_pat_pool.leaked_total) == 32 &&
                  atomic64_read(&nv_rs_pat_pool.pending_free_total) == 0,
                  "sc11c: non-x86 WC free path returns -EOPNOTSUPP and tracks leaked_total");
        }
#endif
    }

    /* =========================================================================
     * Scenario 12: NR_KERNEL_MISC_RECLAIMABLE per-node accounting symmetry
     * across push, failed push, background scrub, clean pop, dirty pop,
     * bad-scrub pop (zero double-decrement), shrinker scan, cap-0 trim,
     * exit, and WC set_pages_wb leak path.
     * ========================================================================= */
    reset_all();
    {
        struct shrinker *shr = pool_shrinker_ptr(&nv_rs_wb_ho_pool);
        struct shrink_control sc_partial = { .gfp_mask = GFP_KERNEL, .nr_to_scan = 16 };
        struct kernel_param kp = { .arg = &wb_highorder_pool_mb };
        struct nv_rs_ho_chunk *scrubbing;
        u64 local_claim = 0;
        u8 *saved_vaddr;

        /* Tag pages [128..255] as NUMA node 1 to verify per-node balance. */
        for (size_t i = 128; i < 256; i++)
            g_pages[i].node = 1;

        /* 12a. Push node-0 (16p) + node-1 (32p) into WB_HO. */
        push_chunk(&nv_rs_wb_ho_pool, 0, 16);
        push_chunk(&nv_rs_wb_ho_pool, 128, 32);
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
        CHECK(g_misc_reclaimable[0] == 16 && g_misc_reclaimable[1] == 32 &&
              !g_misc_reclaimable_violation,
              "sc12a: push accounted +16 on node 0 and +32 on node 1");
#else
        CHECK(g_misc_reclaimable_calls == 0 && g_misc_reclaimable[0] == 0 &&
              g_misc_reclaimable[1] == 0,
              "sc12a: disabled compat probe makes mod_reclaimable a no-op");
#endif

        /* 12b. Background scrub keeps chunk accounted while in-scrub (matches Stock nv-vm.c). */
        scrubbing = nv_rs_ho_pool_scrub_take(&nv_rs_wb_ho_pool);
        CHECK(scrubbing != NULL && scrubbing->nr_pages == 32, "sc12b: took 32p node-1 chunk for scrub");
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
        CHECK(g_misc_reclaimable[0] == 16 && g_misc_reclaimable[1] == 32,
              "sc12b: in-scrub chunk stays accounted in NR_KERNEL_MISC_RECLAIMABLE");
#endif
        CHECK(nv_rs_ho_pool_scrub_chunk(&nv_rs_wb_ho_pool, scrubbing, true), "sc12b: scrub ok");
        CHECK(nv_rs_ho_pool_scrub_finish(&nv_rs_wb_ho_pool, scrubbing, true), "sc12b: scrub finish ok");
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
        CHECK(g_misc_reclaimable[0] == 16 && g_misc_reclaimable[1] == 32,
              "sc12b: clean transition preserves exact per-node accounting");
#endif

        /* 12c. Clean pop (node-1 32p from clean_list) decrements node 1 cleanly. */
        CHECK(nv_rs_ho_pool_pop_pages(&nv_rs_wb_ho_pool, out, 32, NV_RS_POOL_NONE, &local_claim) == 32,
              "sc12c: clean pop returned 32p from node 1");
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
        CHECK(g_misc_reclaimable[0] == 16 && g_misc_reclaimable[1] == 0,
              "sc12c: clean pop decremented node 1 to 0, leaving node 0 at 16");
#endif

        /* 12d. Dirty pop (node-0 16p from dirty_list) decrements node 0 cleanly. */
        CHECK(nv_rs_ho_pool_pop_pages(&nv_rs_wb_ho_pool, out, 16, NV_RS_POOL_NONE, &local_claim) == 16,
              "sc12d: dirty pop returned 16p from node 0");
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
        CHECK(g_misc_reclaimable[0] == 0 && g_misc_reclaimable[1] == 0,
              "sc12d: dirty pop decremented node 0 to 0");
#endif

        /* 12e. Bad-scrub pop: dirty chunk fails scrub -> routed to bad_chunks ->
         * nv_rs_ho_chunk_free_list() MUST NOT double-decrement NR_KERNEL_MISC_RECLAIMABLE! */
        push_chunk(&nv_rs_wb_ho_pool, 0, 16);
        saved_vaddr = g_pages[0].vaddr;
        g_pages[0].vaddr = NULL;
        g_warn_count = 0;
        g_free_page_calls = 0;
        CHECK(nv_rs_ho_pool_pop_pages(&nv_rs_wb_ho_pool, out, 16, NV_RS_POOL_NONE, &local_claim) == 0,
              "sc12e: bad-scrub dirty pop returned 0 pages to caller");
        g_pages[0].vaddr = saved_vaddr;
        CHECK(g_warn_count == 1 && g_free_page_calls == 16 &&
              nv_rs_ho_pool_total_pages(&nv_rs_wb_ho_pool) == 0,
              "sc12e: bad-scrub chunk warned once and freed all 16 pages");
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
        CHECK(g_misc_reclaimable[0] == 0 && g_misc_reclaimable[1] == 0 &&
              !g_misc_reclaimable_violation,
              "sc12e: bad-scrub pop decremented once with zero double-decrement");
#endif

        /* 12f. Shrinker scan + cap-0 trim + failed push + exit balance per-node counters. */
        push_chunk(&nv_rs_wb_ho_pool, 0, 16);
        push_chunk(&nv_rs_wb_ho_pool, 128, 16);
        CHECK(shr->scan_objects(shr, &sc_partial) == 16,
              "sc12f: shrinker scan reclaimed 16p");
        CHECK(check_invariants("sc12f after shrinker") == 0, "sc12f shrinker invariants");
        CHECK(nv_rs_wb_ho_pool_cap_set("0", &kp) == 0, "sc12f: cap_set(\"0\") drains remaining 16p");
        CHECK(!nv_rs_ho_pool_try_push_chunk(&nv_rs_wb_ho_pool, 0, &g_pages[0], 16),
              "sc12f: push rejected when cap==0");
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
        CHECK(g_misc_reclaimable[0] == 0 && g_misc_reclaimable[1] == 0 &&
              !g_misc_reclaimable_violation,
              "sc12f: shrinker + cap=0 + rejected push balanced both nodes to 0");
#endif

#ifdef CONFIG_X86
        /* 12g. WC PAT chunk whose set_pages_wb() fails on exit must NOT stay counted
         * in NR_KERNEL_MISC_RECLAIMABLE once detached and leaked. */
        push_chunk(&nv_rs_pat_pool, 160, 32);
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
        CHECK(g_misc_reclaimable[1] == 32, "sc12g: PAT push accounted +32 on node 1");
#endif
        g_set_pages_wb_rc = -EINVAL;
        nv_rs_ho_pool_exit(&nv_rs_pat_pool);
        g_set_pages_wb_rc = 0;
        CHECK(atomic64_read(&nv_rs_pat_pool.leaked_total) == 32,
              "sc12g: PAT exit recorded 32p leaked");
#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
        CHECK(g_misc_reclaimable[0] == 0 && g_misc_reclaimable[1] == 0 &&
              !g_misc_reclaimable_violation,
              "sc12g: leaked PAT chunk removed from NR_KERNEL_MISC_RECLAIMABLE");
#endif
#endif
        CHECK(check_invariants("sc12 done") == 0, "sc12 done invariants");

        /* 12h. Wrong-lock regression check: holding WB pool->lock during a PAT
         * reclaimable update (or holding an unrelated spinlock directly around
         * mod_node_page_state) must trigger g_misc_reclaimable_violation. */
        {
            spinlock_t unrelated_lock = { false };

            spin_lock(&nv_rs_wb_ho_pool.lock);
            nv_rs_ho_pool_mod_reclaimable(&nv_rs_pat_pool, &g_pages[0], 1);
            spin_unlock(&nv_rs_wb_ho_pool.lock);
            CHECK(g_misc_reclaimable_violation && g_lock_order_violation,
                  "sc12h: wrong pool lock rejected by nv_rs_ho_pool_mod_reclaimable");
            CHECK(g_misc_reclaimable[0] == 0 && g_misc_reclaimable[1] == 0,
                  "sc12h: wrong pool lock did not mutate accounting");
            g_misc_reclaimable_violation = false;
            g_lock_order_violation = false;

#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE
            spin_lock(&unrelated_lock);
            mod_node_page_state(&g_nodes[0], NR_KERNEL_MISC_RECLAIMABLE, 1);
            spin_unlock(&unrelated_lock);
            CHECK(g_misc_reclaimable_violation,
                  "sc12h: unrelated spinlock rejected by mod_node_page_state");
            CHECK(g_misc_reclaimable[0] == 0 && g_misc_reclaimable[1] == 0,
                  "sc12h: unrelated spinlock did not mutate accounting");
            g_misc_reclaimable_violation = false;
#else
            (void)unrelated_lock;
#endif
        }
    }

    nv_rs_ho_pool_exit(&nv_rs_wb_ho_pool);
    nv_rs_ho_pool_exit(&nv_rs_pat_pool);
    CHECK(g_misc_reclaimable[0] == 0 && g_misc_reclaimable[1] == 0 &&
          !g_misc_reclaimable_violation,
          "final: NR_KERNEL_MISC_RECLAIMABLE drained cleanly to 0");
    return 0;
}
"""


class RmapiWbHoPoolTests(unittest.TestCase):
    def _extract(self, text: str, pattern: str, label: str) -> str:
        match = re.search(pattern, text, re.M | re.S)
        self.assertIsNotNone(match, f"failed to extract {label}")
        return match.group(0)

    def _build_harness(self) -> str:
        text = SOURCE.read_text(encoding="utf-8")
        probes = (ROOT / "kernel-open/compat_probes.mk").read_text(encoding="utf-8")
        self.assertIn("NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE", probes)
        self.assertIn("NR_KERNEL_MISC_RECLAIMABLE", probes)
        self.assertIn("mod_node_page_state", probes)
        self.assertIn("#ifdef NV_RS_HAVE_KERNEL_MISC_RECLAIMABLE\n#include <linux/vmstat.h>\n#endif", text)
        self.assertIn("#define NV_RS_WB_HO_POOL_R620_AUTO_MB 256U", text)
        self.assertIn("static int wb_highorder_pool_mb = -1;", text)
        cap_ops = self._extract(
            text,
            r"^static const struct kernel_param_ops nv_rs_wb_ho_pool_cap_ops = \{.*?\};",
            "nv_rs_wb_ho_pool_cap_ops",
        )
        self.assertIn(".set = nv_rs_wb_ho_pool_cap_set,", cap_ops)
        self.assertIn(".get = param_get_int,", cap_ops)
        gpu_add = self._extract(
            text,
            r"^int nv_rs_rmapi_node_gpu_add_desc\(.*?^\}",
            "nv_rs_rmapi_node_gpu_add_desc",
        )
        self.assertIn("nv_rs_wb_ho_track_gpu_node_locked(node, desc->boot0)", gpu_add)
        self.assertIn("nv_rs_wb_ho_note_gpu_change(added_gsp_gpu, 1);", gpu_add)
        self.assertIn("nv_rs_wb_ho_take_gpu_node_locked(node, &dropped_gsp_gpu)", gpu_add)
        self.assertIn("nv_rs_wb_ho_note_gpu_change(dropped_gsp_gpu, -1);", gpu_add)
        gpu_remove = self._extract(
            text,
            r"^static void nv_rs_rmapi_node_gpu_remove_dev\(.*?^\}",
            "nv_rs_rmapi_node_gpu_remove_dev",
        )
        self.assertIn("nv_rs_wb_ho_take_gpu_node_locked(&nv_rs_rmapi_gpu_nodes[minor],", gpu_remove)
        self.assertIn("nv_rs_wb_ho_note_gpu_change(dropped_gsp_gpu, -1);", gpu_remove)
        slice_pool = self._extract(
            text,
            r"^enum nv_rs_pool_kind \{.*?^static void nv_rs_ho_pool_exit\(struct nv_rs_ho_pool \*pool\)\n\{.*?^\}",
            "high-order pool core, cap setter, GPU-tracking helpers, shrinker, init, and exit",
        )
        slice_o0_pop = self._extract(
            text,
            r"^static u32 nv_rs_sysmem_pool_pop_pages\(.*?^\}",
            "nv_rs_sysmem_pool_pop_pages",
        )
        slice_trim = self._extract(
            text,
            r"^static void nv_rs_rmapi_trim_wb_order0_for_target\(.*?^static bool nv_rs_rmapi_trim_pools_to\(.*?^\}",
            "cross-pool trim helpers",
        )
        slice_destroy = self._extract(
            text,
            r"^static void nv_rs_rmapi_alloc_destroy\(struct nv_rs_rmapi_alloc \*alloc, u64 charge\)\n\{.*?^\}",
            "nv_rs_rmapi_alloc_destroy",
        )
        slice_alloc = self._extract(
            text,
            r"^static void nv_rs_rmapi_unreserve_alloc_parts\(.*?^u32 nv_rs_rmapi_os_alloc_pages\(.*?^\}",
            "nv_rs_rmapi_os_alloc_pages and unreserve helpers",
        )
        return (
            HARNESS.replace("/* SLICE_POOL */", slice_pool)
            .replace("/* SLICE_O0_POP */", slice_o0_pop)
            .replace("/* SLICE_TRIM */", slice_trim)
            .replace("/* SLICE_DESTROY */", slice_destroy)
            .replace("/* SLICE_ALLOC */", slice_alloc)
        )

    def _compile_and_run(self, extra_cflags: tuple[str, ...] = ()) -> None:
        cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc")
        if cc is None:
            self.skipTest("no C compiler")
        harness = self._build_harness()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "wb_ho_pool.c"
            binary = Path(directory) / "wb_ho_pool"
            source.write_text(harness, encoding="utf-8")
            subprocess.run(
                [cc, "-std=gnu11", "-Wall", "-Wextra", "-Werror", *extra_cflags, source, "-o", binary],
                check=True,
            )
            result = subprocess.run([binary], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_wb_ho_pool_invariants_and_lifecycle(self):
        self._compile_and_run()

    def test_wb_ho_pool_pre67_shrinker_compat(self):
        self._compile_and_run(("-DTEST_KERNEL_MAJOR=6", "-DTEST_KERNEL_MINOR=6"))

    def test_wb_ho_pool_pre60_non_x86_compat(self):
        self._compile_and_run(("-DTEST_KERNEL_MAJOR=5", "-DTEST_KERNEL_MINOR=15", "-DTEST_NON_X86=1"))

    def test_wb_ho_pool_without_misc_reclaimable_compat(self):
        self._compile_and_run(("-DTEST_NO_MISC_RECLAIMABLE=1",))


if __name__ == "__main__":
    unittest.main()
