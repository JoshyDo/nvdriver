"""uvm_sysfs_compat defaults on so libcuda's /sys/module/nvidia_uvm probe passes in VFIO guests.

Stock libcuda checks /sys/module/nvidia_uvm/initstate during cuInit. When nvidia_rs owns the
major-195 nodes (registration or compat_chardev_major), the link must be present without asking
the user to pass uvm_sysfs_compat=1; the parameter stays as an opt-out (=0).

The fixture compiles the nv_rs_uvm_node_init() code as written from kernel-open/nvidia/uvm_node.c
against mock kobject/miscdevice/sysfs helpers and checks the link decision.
"""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "kernel-open/nvidia/uvm_node.c"

FIXTURE = r"""
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>

typedef uint16_t u16;
typedef uint32_t u32;
/* the kernel configuration nv_rs_uvm_module_config reads: none in the fixture */
#define IS_ENABLED(option) 0
typedef unsigned short umode_t;
struct kobject { struct kobject *parent; };
struct miscdevice { int minor; const char *name; umode_t mode; };
struct module { struct { struct kobject kobj; } mkobj; };
static struct module fixture_module;
static struct kobject fixture_parent;
#define THIS_MODULE (&fixture_module)
static struct miscdevice nv_rs_uvm_device;
#define module_param(name, type, perm)
#define MODULE_PARM_DESC(name, desc)

static int fixture_owns;
static int fixture_link_result;
static int fixture_link_calls;
static int fixture_misc_register_result;

static int nv_rs_rmapi_owns_standard_nodes(void) { return fixture_owns; }
static u16 nv_rs_device_file_initial_mode(void) { return 0600; }
static void nv_rs_uvm_set_module_config(u32 bits) { (void)bits; }
#define pr_notice(...) ((void)0)
static int misc_register(struct miscdevice *dev) { (void)dev; return fixture_misc_register_result; }
static int sysfs_create_link_nowarn(struct kobject *parent, struct kobject *target, const char *name)
{
    (void)parent; (void)target;
    if (strcmp(name, "nvidia_uvm") != 0)
        return -1;
    fixture_link_calls++;
    return fixture_link_result;
}

%s

int main(int argc, char **argv)
{
    if (argc != 5)
        return 2;
    fixture_owns = atoi(argv[1]);
    int disable = atoi(argv[2]);
    fixture_link_result = atoi(argv[3]);
    fixture_misc_register_result = atoi(argv[4]);
    if (disable)
        uvm_sysfs_compat = false;
    fixture_module.mkobj.kobj.parent = &fixture_parent;
    int rc = nv_rs_uvm_node_init();
    printf("rc=%%d linked=%%d calls=%%d param=%%d mode=0o%%o\n", rc,
           (int)nv_rs_sysfs_nvidia_uvm_linked, fixture_link_calls, (int)uvm_sysfs_compat,
           (unsigned int)nv_rs_uvm_device.mode);
    return 0;
}
"""


def extract_init_source():
    source = SOURCE.read_text()
    start = source.index("static bool uvm_sysfs_compat")
    end = source.index("static void nv_rs_uvm_drain_cpu_dma_ht")
    return source[start:end]


class UvmSysfsCompatDefault(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        c_source = cls.dir / "fixture.c"
        c_source.write_text("#include <string.h>\n" + FIXTURE % extract_init_source())
        cls.binary = cls.dir / "fixture"
        compiler = shutil.which("cc")
        if not compiler:
            raise unittest.SkipTest("requires cc")
        subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror",
                        str(c_source), "-o", str(cls.binary)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_init(self, owns, disable=False, link_result=0, misc_result=0):
        proc = subprocess.run([str(self.binary), str(int(owns)), str(int(disable)),
                               str(link_result), str(misc_result)],
                              check=True, capture_output=True, text=True)
        fields = dict(item.split("=") for item in proc.stdout.split())
        return {key: int(value, 0) for key, value in fields.items()}

    def test_default_links_nvidia_uvm_when_nvdriver_owns_major_195(self):
        state = self.run_init(owns=1)
        self.assertEqual(state, {"rc": 0, "linked": 1, "calls": 1, "param": 1, "mode": 0o600})

    def test_explicit_disable_keeps_link_off(self):
        state = self.run_init(owns=1, disable=True)
        self.assertEqual(state, {"rc": 0, "linked": 0, "calls": 0, "param": 0, "mode": 0o600})

    def test_link_stays_off_when_stock_owns_major_195(self):
        state = self.run_init(owns=0)
        self.assertEqual(state, {"rc": 0, "linked": 0, "calls": 0, "param": 1, "mode": 0o600})

    def test_failed_link_leaves_state_unlinked(self):
        state = self.run_init(owns=1, link_result=-17)
        self.assertEqual(state, {"rc": 0, "linked": 0, "calls": 1, "param": 1, "mode": 0o600})

    def test_misc_register_failure_skips_link(self):
        state = self.run_init(owns=1, misc_result=-16)
        self.assertEqual(state, {"rc": -16, "linked": 0, "calls": 0, "param": 1, "mode": 0o600})

    def test_param_description_documents_default_enabled(self):
        match = re.search(r"MODULE_PARM_DESC\(uvm_sysfs_compat,\s*\"([^\"]*)\"\);", self.source)
        self.assertIsNotNone(match)
        self.assertIn("default 1", match.group(1))


if __name__ == "__main__":
    unittest.main()
