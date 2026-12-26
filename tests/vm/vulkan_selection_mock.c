/* Host fixture for test_vulkan_selection.py. Report the chosen device and
 * queue, then run the smoke program through its graphics decision. */
#include <stdarg.h>
#define main smoke_main
#include "../../tools/vm/vulkan_smoke.c"
#undef main

struct VkPhysicalDevice_T {
    const char *name;
    uint32_t vendor, api_version;
    bool drm_extension;
    int primary_minor, render_minor, pci_bus;
};

static const struct VkPhysicalDevice_T fixtures[] = {
    /* A negative minor or bus number means that identifier is unavailable. */
    {"unknown",      0x10de, VK_API_VERSION_1_4, false, -1,  -1,   -1},
    {"no-nodes",     0x10de, VK_API_VERSION_1_4, true,  -1,  -1,   -1},
    {"other-render", 0x10de, VK_API_VERSION_1_4, true,  -1,  129,  -1},
    {"render",       0x10de, VK_API_VERSION_1_4, true,  -1,  128,  -1},
    {"render-1.0",   0x10de, 1u << 22,           true,  -1,  128,  -1},
    {"render-1.3",   0x10de, VK_API_VERSION_1_3, true,  -1,  128,  -1},
    {"primary",      0x10de, VK_API_VERSION_1_4, true,   0,  -1,   -1},
    {"pci",          0x10de, VK_API_VERSION_1_4, false, -1,  -1, 0x5a},
    {"pci-no-nodes", 0x10de, VK_API_VERSION_1_4, true,  -1,  -1, 0x5a},
    {"other-pci",    0x10de, VK_API_VERSION_1_4, false, -1,  -1, 0x5b},
    {"conflict",     0x10de, VK_API_VERSION_1_4, true,  -1,  129, 0x5a},
    {"non-nvidia",   0x1002, VK_API_VERSION_1_4, true,  -1,  128,  -1},
};
static struct VkPhysicalDevice_T *devices;
static uint32_t device_count;
static int target_minor;

int __wrap_open(const char *path, int flags, ...) {
    (void)flags;
    return strcmp(path, "/fixture/drm") == 0 ? 42 : -1;
}

int __wrap_fstat(int fd, struct stat *st) {
    if (fd != 42) abort();
    *st = (struct stat){.st_rdev = makedev(226, target_minor)};
    return 0;
}

int __real_stat(const char *, struct stat *);
int __wrap_stat(const char *path, struct stat *st) {
    if (strncmp(path, "/sys/", 5)) abort();
    return __real_stat(path + 1, st); /* Relative to the Python fixture directory. */
}

int __wrap_ioctl(int fd, unsigned long request, ...) {
    if (fd != 42) abort();
    va_list ap;
    va_start(ap, request);
    if (request == DRM_IOCTL_VERSION_UAPI)
        strcpy(va_arg(ap, struct drm_version_uapi *)->name, "nvidia-drm");
    if (request == DRM_IOCTL_NVIDIA_GET_DEV_INFO)
        va_arg(ap, struct drm_nvidia_get_dev_info_params *)->gpu_id = 1;
    va_end(ap);
    return 0;
}

int __wrap_close(int fd) {
    if (fd != 42) abort();
    return 0;
}

static VkResult version(uint32_t *out) {
    *out = VK_API_VERSION_1_3;
    return VK_SUCCESS;
}

static VkResult create_instance(const VkInstanceCreateInfo *info, const void *alloc, VkInstance *inst) {
    (void)alloc;
    if (info->pApplicationInfo->apiVersion != VK_API_VERSION_1_3) abort();
    *inst = (VkInstance)1;
    return VK_SUCCESS;
}

static VkResult list_size(uint32_t total, uint32_t *count, void *out, const char *grow, const char *unstable) {
    if (!out) {
        *count = total;
        if (total && getenv(grow)) {
            (*count)--;
            unsetenv(grow);
        }
        return VK_SUCCESS;
    }
    if (*count < total) return VK_INCOMPLETE;
    *count = total;
    return getenv(unstable) ? VK_INCOMPLETE : VK_SUCCESS;
}

static VkResult mock_devices(VkInstance inst, uint32_t *count, VkPhysicalDevice *out) {
    (void)inst;
    VkResult r = list_size(device_count, count, out, "GROW_DEVICES", "UNSTABLE_DEVICES");
    if (out) for (uint32_t i = 0; i < *count; i++) out[i] = &devices[i];
    return r;
}

struct VkExtensionProperties;
struct mock_extension { char name[256]; uint32_t version; };
struct mock_pci { uint32_t type; void *next; uint32_t domain, bus, device, function; };

static VkResult enumerate_extensions(VkPhysicalDevice pd, const char *layer, uint32_t *count,
                                     struct VkExtensionProperties *out) {
    if (layer) abort();
    if (pd->api_version < VK_API_VERSION_1_4) puts("INELIGIBLE_IDENTITY_QUERY");
    const char *names[3] = {"VK_KHR_swapchain"};
    uint32_t total = 1;
    if (pd->drm_extension) names[total++] = "VK_EXT_physical_device_drm";
    if (pd->pci_bus >= 0) names[total++] = "VK_EXT_pci_bus_info";
    VkResult r = list_size(total, count, out, "GROW_EXTENSIONS", "UNSTABLE_EXTENSIONS");
    for (uint32_t i = 0; out && i < *count; i++) {
        struct mock_extension ext = {.version = 2};
        strcpy(ext.name, names[i]);
        memcpy((char *)out + i * sizeof(ext), &ext, sizeof(ext));
    }
    return r;
}

static void properties(VkPhysicalDevice pd, VkPhysicalDeviceProperties *out) {
    *out = (VkPhysicalDeviceProperties){.apiVersion = pd->api_version, .vendorID = pd->vendor};
    strcpy(out->deviceName, pd->name);
}

static void properties2(VkPhysicalDevice pd, VkPhysicalDeviceProperties2 *out) {
    if (pd->api_version < VK_API_VERSION_1_4) puts("INELIGIBLE_IDENTITY_QUERY");
    properties(pd, &out->properties);
    struct chain { uint32_t type; void *next; };
    for (struct chain *p = out->pNext; p; p = p->next) {
        if (p->type == VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DRM_PROPERTIES_EXT) {
            VkPhysicalDeviceDrmPropertiesEXT *drm = (void *)p;
            if (!pd->drm_extension) puts("UNSUPPORTED_QUERY");
            drm->hasPrimary = pd->primary_minor >= 0;
            drm->hasRender = pd->render_minor >= 0;
            drm->primaryMajor = drm->renderMajor = 226;
            drm->primaryMinor = pd->primary_minor;
            drm->renderMinor = pd->render_minor;
        } else if (p->type == 1000212000) {
            struct mock_pci *pci = (void *)p;
            if (pd->pci_bus < 0) puts("UNSUPPORTED_QUERY");
            pci->domain = 0x123;
            pci->bus = pd->pci_bus;
            pci->device = 0x1b;
            pci->function = 3;
        } else {
            abort();
        }
    }
}

static void queue_families(VkPhysicalDevice pd, uint32_t *count, VkQueueFamilyProperties *out) {
    (void)pd;
    const char *layout = getenv("QUEUE_FAMILIES");
    if (!layout) layout = "C";
    uint32_t total = strlen(layout);
    if (!out || *count > total) *count = total;
    for (uint32_t i = 0; out && i < *count; i++) {
        VkQueueFamilyProperties family = {.queueCount = 1};
        switch (layout[i]) {
        case 'T': family.queueFlags = VK_QUEUE_TRANSFER_BIT; break;
        case 'G': family.queueFlags = VK_QUEUE_GRAPHICS_BIT; break;
        case 'C': family.queueFlags = VK_QUEUE_COMPUTE_BIT; break;
        case 'B':
        case '0':
            family.queueFlags = VK_QUEUE_COMPUTE_BIT | VK_QUEUE_GRAPHICS_BIT;
            if (layout[i] == '0') family.queueCount = 0;
            break;
        default: abort();
        }
        out[i] = family;
    }
}

static VkResult create_device(VkPhysicalDevice pd, const VkDeviceCreateInfo *info, const void *alloc, VkDevice *out) {
    if (info->queueCreateInfoCount != 1 || info->pQueueCreateInfos->queueCount != 1) abort();
    printf("QUEUE_FAMILY %u\n", info->pQueueCreateInfos->queueFamilyIndex);
    (void)alloc;
    (void)out;
    printf("CREATE_DEVICE %s\n", pd->name);
    return VK_SUCCESS;
}

/* Model the transfer and compute results in one shared buffer so the real
 * smoke program reaches its graphics branch without a Vulkan driver. */
static uint32_t buffer[256];

#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-parameter"
static void vkGetPhysicalDeviceMemoryProperties(VkPhysicalDevice pd, VkPhysicalDeviceMemoryProperties *out) {
    *out = (VkPhysicalDeviceMemoryProperties){
        .memoryTypeCount = 1,
        .memoryTypes = {{.propertyFlags = VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT |
                         VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT}},
    };
}

static void vkGetBufferMemoryRequirements(VkDevice dev, VkBuffer buf, VkMemoryRequirements *out) {
    *out = (VkMemoryRequirements){.memoryTypeBits = 1, .size = sizeof(buffer)};
}

static VkResult vkMapMemory(VkDevice dev, VkDeviceMemory mem, VkDeviceSize offset,
                            VkDeviceSize size, VkFlags flags, void **out) {
    if (offset != 0 || size != sizeof(buffer)) abort();
    *out = buffer;
    return VK_SUCCESS;
}

static void vkCmdFillBuffer(VkCommandBuffer cb, VkBuffer buf, VkDeviceSize offset,
                            VkDeviceSize size, uint32_t pattern) {
    if (offset != 0 || size != sizeof(buffer)) abort();
    for (size_t i = 0; i < sizeof(buffer) / sizeof(*buffer); i++) buffer[i] = pattern;
}

static void vkCmdDispatch(VkCommandBuffer cb, uint32_t x, uint32_t y, uint32_t z) {
    if ((size_t)x * 64 != sizeof(buffer) / sizeof(*buffer) || y != 1 || z != 1) abort();
    for (size_t i = 0; i < sizeof(buffer) / sizeof(*buffer); i++) buffer[i] = buffer[i] * 3u + 7u;
}

#define DEVICE_OBJECTS(X) \
    X(Buffer, VkBuffer, VkBufferCreateInfo, Create, Destroy) \
    X(Memory, VkDeviceMemory, VkMemoryAllocateInfo, Allocate, Free) \
    X(CommandPool, VkCommandPool, VkCommandPoolCreateInfo, Create, Destroy) \
    X(Fence, VkFence, VkFenceCreateInfo, Create, Destroy) \
    X(ShaderModule, VkShaderModule, VkShaderModuleCreateInfo, Create, Destroy) \
    X(DescriptorSetLayout, VkDescriptorSetLayout, VkDescriptorSetLayoutCreateInfo, Create, Destroy) \
    X(PipelineLayout, VkPipelineLayout, VkPipelineLayoutCreateInfo, Create, Destroy) \
    X(DescriptorPool, VkDescriptorPool, VkDescriptorPoolCreateInfo, Create, Destroy)
#define MOCK_OBJECT(name, type, info, make, release) \
    static VkResult vk##make##name(VkDevice dev, const info *ci, const void *alloc, type *out) { \
        return VK_SUCCESS; \
    } \
    static void vk##release##name(VkDevice dev, type object, const void *alloc) {}
DEVICE_OBJECTS(MOCK_OBJECT)
#undef MOCK_OBJECT

#define NOOP_CALLS(X) \
    X(void, vkDestroyInstance, (VkInstance inst, const void *alloc), ) \
    X(void, vkDestroyDevice, (VkDevice dev, const void *alloc), ) \
    X(void, vkGetDeviceQueue, (VkDevice dev, uint32_t family, uint32_t index, VkQueue *out), ) \
    X(VkResult, vkBindBufferMemory, (VkDevice dev, VkBuffer buf, VkDeviceMemory mem, VkDeviceSize offset), VK_SUCCESS) \
    X(void, vkUnmapMemory, (VkDevice dev, VkDeviceMemory mem), ) \
    X(VkResult, vkAllocateCommandBuffers, (VkDevice dev, const VkCommandBufferAllocateInfo *info, VkCommandBuffer *out), VK_SUCCESS) \
    X(VkResult, vkBeginCommandBuffer, (VkCommandBuffer cb, const VkCommandBufferBeginInfo *info), VK_SUCCESS) \
    X(VkResult, vkEndCommandBuffer, (VkCommandBuffer cb), VK_SUCCESS) \
    X(void, vkCmdCopyBuffer, (VkCommandBuffer cb, VkBuffer src, VkBuffer dst, uint32_t n, const VkBufferCopy *copies), ) \
    X(void, vkCmdPipelineBarrier, (VkCommandBuffer cb, VkFlags src, VkFlags dst, VkFlags dep, uint32_t nm, const VkMemoryBarrier *m, uint32_t nb, const void *b, uint32_t ni, const void *i), ) \
    X(VkResult, vkWaitForFences, (VkDevice dev, uint32_t n, const VkFence *fences, VkBool32 all, uint64_t timeout), VK_SUCCESS) \
    X(VkResult, vkResetFences, (VkDevice dev, uint32_t n, const VkFence *fences), VK_SUCCESS) \
    X(VkResult, vkQueueSubmit, (VkQueue q, uint32_t n, const VkSubmitInfo *info, VkFence fence), VK_SUCCESS) \
    X(VkResult, vkQueueWaitIdle, (VkQueue q), VK_SUCCESS) \
    X(VkResult, vkCreateComputePipelines, (VkDevice dev, VkPipelineCache cache, uint32_t n, const VkComputePipelineCreateInfo *info, const void *alloc, VkPipeline *out), VK_SUCCESS) \
    X(void, vkDestroyPipeline, (VkDevice dev, VkPipeline pipeline, const void *alloc), ) \
    X(VkResult, vkAllocateDescriptorSets, (VkDevice dev, const VkDescriptorSetAllocateInfo *info, VkDescriptorSet *out), VK_SUCCESS) \
    X(void, vkUpdateDescriptorSets, (VkDevice dev, uint32_t nw, const VkWriteDescriptorSet *writes, uint32_t nc, const void *copies), ) \
    X(void, vkCmdBindPipeline, (VkCommandBuffer cb, uint32_t point, VkPipeline pipeline), ) \
    X(void, vkCmdBindDescriptorSets, (VkCommandBuffer cb, uint32_t point, VkPipelineLayout layout, uint32_t first, uint32_t n, const VkDescriptorSet *sets, uint32_t nd, const uint32_t *offsets), )
#define MOCK_NOOP(result, name, args, value) static result name args { return value; }
NOOP_CALLS(MOCK_NOOP)
#undef MOCK_NOOP
#pragma GCC diagnostic pop

void *__wrap_dlopen(const char *name, int flags) {
    (void)flags;
    if (strcmp(name, "libvulkan.so.1")) abort();
    return (void *)1;
}

void *__wrap_dlsym(void *handle, const char *name) {
    (void)handle;
    if (!strcmp(name, "vkEnumerateInstanceVersion")) return version;
    if (!strcmp(name, "vkCreateInstance")) return create_instance;
    if (!strcmp(name, "vkEnumeratePhysicalDevices")) return mock_devices;
    if (!strcmp(name, "vkEnumerateDeviceExtensionProperties")) return enumerate_extensions;
    if (!strcmp(name, "vkGetPhysicalDeviceProperties")) return properties;
    if (!strcmp(name, "vkGetPhysicalDeviceProperties2")) return getenv("NO_PROPERTIES2") ? NULL : properties2;
    if (!strcmp(name, "vkGetPhysicalDeviceQueueFamilyProperties")) return queue_families;
    if (!strcmp(name, "vkCreateDevice")) return create_device;
    /* This lookup is inside the real graphics branch, after transfer and compute. */
    if (!strcmp(name, "vkGetPhysicalDeviceFormatProperties")) {
        puts("GRAPHICS_PATH_ENTERED");
        exit(0);
    }
#define LOOKUP(fn) if (!strcmp(name, #fn)) return fn;
#define LOOKUP_OBJECT(object, type, info, make, release) \
    LOOKUP(vk##make##object) \
    LOOKUP(vk##release##object)
#define LOOKUP_NOOP(result, fn, args, value) LOOKUP(fn)
    LOOKUP(vkGetPhysicalDeviceMemoryProperties)
    LOOKUP(vkGetBufferMemoryRequirements)
    LOOKUP(vkMapMemory)
    LOOKUP(vkCmdFillBuffer)
    LOOKUP(vkCmdDispatch)
    DEVICE_OBJECTS(LOOKUP_OBJECT)
    NOOP_CALLS(LOOKUP_NOOP)
#undef LOOKUP_NOOP
#undef LOOKUP_OBJECT
#undef LOOKUP
    return NULL;
}

int main(int argc, char **argv) {
    if (argc < 2) abort();
    target_minor = atoi(argv[1]);
    device_count = argc - 2;
    struct VkPhysicalDevice_T storage[argc];
    devices = storage;
    for (int i = 2; i < argc; i++) {
        size_t j = 0;
        while (j < sizeof(fixtures) / sizeof(*fixtures) && strcmp(argv[i], fixtures[j].name)) j++;
        if (j == sizeof(fixtures) / sizeof(*fixtures)) abort();
        devices[i - 2] = fixtures[j];
    }
    char *args[] = {argv[0], "/fixture/drm", NULL};
    return smoke_main(2, args);
}
