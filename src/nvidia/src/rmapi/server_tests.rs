//! Host tests of the handle database that do not need the oracle record.
use super::client::tests::Table;
use super::client::UserWrites;
use super::control_table::ControlMethod;
use super::server::*;
use super::status;
use crate::resources::{self, ResourceDescriptor};
use nv_rs_abi::NvStatus;
extern crate std;
use std::vec::Vec;

/// Constructs every class, so that trees the first slice cannot build yet can be used to
/// exercise the destruction order.
struct AnyClass {
    destroyed: Vec<u32>,
}
impl Objects for AnyClass {
    fn construct(
        &mut self,
        _: &ObjectRef,
        _: &'static ResourceDescriptor,
        _: &mut [u8],
        _: &Scope,
    ) -> NvStatus {
        status::OK
    }
    fn destruct(&mut self, object: &ObjectRef) {
        self.destroyed.push(object.handle);
    }
    fn control(&mut self, _: &ObjectRef, _: &ControlMethod, _: &mut [u8]) -> NvStatus {
        status::NOT_SUPPORTED
    }
}

const CALLER: Caller = Caller {
    owner: 7,
    pid: 0,
    admin: false,
    gpu_access: 0,
    pinned: false,
};
const EMPTY: Table = Table {
    probed: &[],
    attached: &[],
    imex: 0,
};

fn client<const C: usize, const R: usize>(
    server: &mut Server<C, R>,
    objects: &mut impl Objects,
) -> u32 {
    let mut request = Alloc {
        root: 0,
        parent: 0,
        new: 0,
        class: 0x41,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&CALLER, &mut request, false, &mut [], objects),
        status::OK
    );
    request.new
}

fn child<const C: usize, const R: usize>(
    server: &mut Server<C, R>,
    objects: &mut impl Objects,
    root: u32,
    parent: u32,
    handle: u32,
    class: u32,
) -> NvStatus {
    let size = resources::parameter_size(class, true).unwrap() as usize;
    let mut params = std::vec![0u8; size];
    let mut request = Alloc {
        root,
        parent,
        new: handle,
        class,
        flags: 0,
    };
    server.alloc(&CALLER, &mut request, true, &mut params, objects)
}

/// The tree of the workload's context: device, subdevice, a VA space, a channel group with
/// a context share and two channels carrying engine objects, and memory.
fn workload_tree(server: &mut Server<4, 64>, objects: &mut AnyClass) -> (u32, Vec<Node>) {
    let root = client(server, objects);
    let nodes: Vec<Node> = [
        (root, 0x100, 0x80),
        (0x100, 0x101, 0x2080),
        (0x100, 0x110, 0x90f1),
        (0x100, 0x120, 0x40),
        (0x100, 0x121, 0x3e),
        (0x100, 0x130, 0xa06c),
        (0x130, 0x131, 0x9067),
        (0x130, 0x140, 0xc36f),
        (0x140, 0x141, 0xc3c0),
        (0x140, 0x142, 0xc3b5),
        (0x130, 0x150, 0xc36f),
        (0x150, 0x151, 0xc3b5),
        (0x100, 0x160, 0xa06c),
        (0x160, 0x161, 0xc36f),
        (0x101, 0x170, 0xc361),
    ]
    .into_iter()
    .map(|(parent, handle, class)| {
        assert_eq!(
            child(server, objects, root, parent, handle, class),
            status::OK,
            "{handle:#x}"
        );
        let descriptor = resources::lookup(class).unwrap();
        Node {
            parent,
            handle,
            key: (descriptor.internal_class, handle),
            high: descriptor.free_priority != 0,
        }
    })
    .collect();
    (root, nodes)
}

#[derive(Clone, Copy)]
struct Node {
    parent: u32,
    handle: u32,
    key: (u32, u32),
    high: bool,
}

/// The public algorithm written out directly: clientUpdatePendingFreeList (prepend the
/// target, then recurse into its children in child-map order with bMove) and
/// rmclientPostProcessPendingFreeList (each high-priority entry, in list order up to the
/// freed target, is updated again).
fn reference_order(nodes: &[Node], target: u32, target_is_client: bool) -> Vec<u32> {
    fn update(nodes: &[Node], list: &mut Vec<u32>, handle: u32) {
        list.retain(|entry| *entry != handle);
        list.insert(0, handle);
        let mut children: Vec<&Node> = nodes.iter().filter(|node| node.parent == handle).collect();
        children.sort_by_key(|node| node.key);
        for node in children {
            update(nodes, list, node.handle);
        }
    }
    let mut list = Vec::new();
    update(nodes, &mut list, target);
    let snapshot = list.clone();
    for handle in snapshot {
        if handle == target {
            break;
        }
        if nodes.iter().any(|node| node.handle == handle && node.high) {
            update(nodes, &mut list, handle);
        }
    }
    if target_is_client {
        list.retain(|entry| *entry != target);
    }
    list
}

#[test]
fn destruction_order_follows_the_pending_free_list() {
    for target in [0x100u32, 0x130, 0x140, 0x101, 0] {
        let mut server = std::boxed::Box::new(Server::<4, 64>::new());
        let mut objects = AnyClass {
            destroyed: Vec::new(),
        };
        let (root, nodes) = workload_tree(&mut server, &mut objects);
        let (handle, whole_client) = if target == 0 {
            (root, true)
        } else {
            (target, false)
        };
        let freed = server.free(&CALLER, root, handle, &mut objects);
        assert_eq!(freed.status, status::OK);
        assert_eq!(freed.client, whole_client);
        let mut expected = reference_order(&nodes, handle, whole_client);
        if whole_client {
            expected.push(root);
        }
        assert_eq!(objects.destroyed, expected, "target {target:#x}");
        if whole_client {
            assert_eq!((server.client_count(), server.resource_count()), (0, 0));
        } else {
            assert!(server.object(root, handle).is_none());
            assert_eq!(server.resource_count(), nodes.len() - expected.len());
        }
    }
}

#[test]
fn channels_and_groups_go_before_everything_else_of_a_client() {
    let mut server = std::boxed::Box::new(Server::<4, 64>::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let (root, _) = workload_tree(&mut server, &mut objects);
    server.free(&CALLER, root, root, &mut objects);
    let position = |handle: u32| objects.destroyed.iter().position(|h| *h == handle).unwrap();
    // freePriority 1: 0xa06c and 0xc36f. Engine objects go with their channel.
    for early in [
        0x130, 0x140, 0x141, 0x142, 0x150, 0x151, 0x160, 0x161, 0x131,
    ] {
        for late in [0x100, 0x101, 0x110, 0x120, 0x121, 0x170] {
            assert!(position(early) < position(late), "{early:#x} {late:#x}");
        }
    }
    assert!(position(0x141) < position(0x140) && position(0x140) < position(0x130));
    assert_eq!(*objects.destroyed.last().unwrap(), root);
}

/// The channel groups and the channel without a group, in the order the free destroys them.
#[test]
fn high_priority_free_roots_are_the_topmost_groups_and_channels_in_free_order() {
    for target in [0x100u32, 0] {
        let mut server = std::boxed::Box::new(Server::<4, 64>::new());
        let mut objects = AnyClass {
            destroyed: Vec::new(),
        };
        let (root, _) = workload_tree(&mut server, &mut objects);
        // A channel directly below the device, with an engine object.
        for (parent, handle, class) in [(0x100, 0x180, 0xc36f), (0x180, 0x181, 0xc3c0)] {
            assert_eq!(
                child(&mut server, &mut objects, root, parent, handle, class),
                status::OK
            );
        }
        let handle = if target == 0 { root } else { target };
        let resources = server.resource_count();
        let roots = server
            .high_priority_free_roots(Some(CALLER.owner), root, handle, &objects)
            .to_vec();
        assert_eq!(server.resource_count(), resources);
        assert!(objects.destroyed.is_empty());

        assert_eq!(
            server.free(&CALLER, root, handle, &mut objects).status,
            status::OK
        );
        let topmost = [0x130u32, 0x160, 0x180];
        let in_free_order: Vec<u32> = objects
            .destroyed
            .iter()
            .copied()
            .filter(|h| topmost.contains(h))
            .collect();
        assert_eq!(roots.as_slice(), in_free_order, "target {target:#x}");
        assert_eq!(roots.len(), 3);
        // Each of them, with its subtree, goes before the memory and the VA space.
        let position = |h: u32| objects.destroyed.iter().position(|d| *d == h).unwrap();
        for early in [
            0x130, 0x131, 0x140, 0x141, 0x150, 0x160, 0x161, 0x180, 0x181,
        ] {
            for late in [0x110, 0x120, 0x121] {
                assert!(position(early) < position(late), "{early:#x} {late:#x}");
            }
        }
    }

    let mut server = std::boxed::Box::new(Server::<4, 64>::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let (root, _) = workload_tree(&mut server, &mut objects);
    let mut count = |owner: Option<u64>, client: u32, handle: u32| {
        server
            .high_priority_free_roots(owner, client, handle, &objects)
            .len()
    };
    assert_eq!(count(None, root, 0x100), 2);
    // Another file's client: its free would be refused.
    assert_eq!(count(Some(CALLER.owner + 1), root, 0x100), 0);
    // A channel group: only what is below it is passed, and its channels have a high-priority parent.
    assert_eq!(count(None, root, 0x130), 0);
    // A subdevice (no channels below), an unknown handle, an unknown client.
    assert_eq!(count(None, root, 0x101), 0);
    assert_eq!(count(None, root, 0x999), 0);
    assert_eq!(count(None, root ^ 1, root ^ 1), 0);
}

/// The selection is not the scratch list it is found in, which every free rebuilds (a walk of that
/// list across frees read past its end): a caller that frees in this server between the roots
/// frees from a copy, and the copy still names them.
#[test]
fn high_priority_free_roots_outlive_a_free_between_them() {
    let mut server = std::boxed::Box::new(Server::<4, 64>::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let (root, _) = workload_tree(&mut server, &mut objects);
    let roots = server
        .high_priority_free_roots(Some(CALLER.owner), root, 0x100, &objects)
        .to_vec();
    assert!(server.free_object(root, 0x121, &mut objects));
    assert_eq!(roots.as_slice(), [0x130, 0x160]);
    for &h in roots.as_slice() {
        assert!(server.free_object(root, h, &mut objects));
    }
    assert!(server.resource_meta(root, 0x130).is_none());
    assert!(server.resource_meta(root, 0x160).is_none());
}

#[test]
fn high_priority_free_roots_skip_invalidated_dependants() {
    // A second device's channel group depends on the first device's VA space: freeing the first
    // device invalidates the group without freeing it, so it is not passed.
    let mut server = std::boxed::Box::new(Server::<4, 64>::new());
    let mut objects = Dependant {
        dependant: 0x230,
        owner: 0x110,
        controlled: Vec::new(),
    };
    let root = client(&mut server, &mut objects);
    for (parent, handle, class) in [
        (root, 0x100, 0x80),
        (0x100, 0x110, 0x90f1),
        (0x100, 0x130, 0xa06c),
        (root, 0x200, 0x80),
        (0x200, 0x230, 0xa06c),
    ] {
        assert_eq!(
            child(&mut server, &mut objects, root, parent, handle, class),
            status::OK,
            "{handle:#x}"
        );
    }
    let mut roots = server
        .high_priority_free_roots(Some(CALLER.owner), root, root, &objects)
        .to_vec();
    roots.sort();
    // Freeing the whole client frees both groups.
    assert_eq!(roots, [0x130, 0x230]);
    let roots = server.high_priority_free_roots(Some(CALLER.owner), root, 0x100, &objects);
    assert_eq!(roots, [0x130]);
    assert_eq!(
        server.free(&CALLER, root, 0x100, &mut objects).status,
        status::OK
    );
    assert!(server.resource_meta(root, 0x230).is_some());
}

#[test]
fn closing_a_file_frees_only_its_clients() {
    let mut server = std::boxed::Box::new(Server::<4, 64>::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let first = client(&mut server, &mut objects);
    let other = Caller {
        owner: 8,
        pid: 0,
        admin: false,
        gpu_access: 0,
        pinned: false,
    };
    let mut request = Alloc {
        root: 0,
        parent: 0,
        new: 0,
        class: 0x41,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&other, &mut request, false, &mut [], &mut objects),
        status::OK
    );
    assert_eq!(
        child(&mut server, &mut objects, first, first, 0, 0xcb33),
        status::OK
    );
    assert_eq!(server.close_owner(7, &mut objects), 1);
    assert!(!server.client_exists(first));
    assert!(server.client_exists(request.new));
    assert_eq!(server.resource_count(), 0);
    assert_eq!(server.close_owner(7, &mut objects), 0);
}

#[test]
fn object_table_without_classes_has_only_the_client() {
    let mut server = std::boxed::Box::new(Server::<2, 4>::new());
    let mut request = Alloc {
        root: 0,
        parent: 0,
        new: 0,
        class: 0x41,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&CALLER, &mut request, false, &mut [], &mut NoObjects),
        status::OK
    );
    let root = request.new;
    let mut device = Alloc {
        root,
        parent: root,
        new: 0,
        class: 0x80,
        flags: 0,
    };
    let mut params = [0u8; 56];
    assert_eq!(
        server.alloc(&CALLER, &mut device, true, &mut params, &mut NoObjects),
        status::NOT_SUPPORTED
    );
    // The handle was assigned before the constructor ran, as in the original.
    assert_eq!(device.new, RESOURCE_HANDLE_BASE);
    assert_eq!(server.resource_count(), 0);
    // A client command without a body, and a full client table.
    let control = Control {
        client: root,
        object: root,
        cmd: 0xd01,
        flags: 0,
        params_size: 12,
        pointer_nonnull: true,
    };
    assert_eq!(
        server.control_plan(&CALLER, &control),
        ControlPlan::Copy(12)
    );
    assert_eq!(
        server.control(
            &CALLER,
            &control,
            &mut [0; 12],
            &EMPTY,
            &mut NoObjects,
            &mut UserWrites::default()
        ),
        status::NOT_SUPPORTED
    );
    let mut second = request;
    second.new = 0;
    assert_eq!(
        server.alloc(&CALLER, &mut second, false, &mut [], &mut NoObjects),
        status::OK
    );
    let mut third = request;
    third.new = 0;
    assert_eq!(
        server.alloc(&CALLER, &mut third, false, &mut [], &mut NoObjects),
        status::INSUFFICIENT_RESOURCES
    );
}

#[test]
fn control_table_lookup() {
    let probed = control_info(0x214).unwrap();
    assert_eq!(
        (probed.param_size, probed.flags, probed.handler),
        (384, 0x109, 19633)
    );
    assert_eq!(control_info(0x20800102).unwrap().param_size, 564);
    assert!(control_info(0x2ff).is_none());
    assert!(control_info(0x101).is_none());
    assert!(is_null_command(0x20800000) && !is_null_command(0x101));
}

/// Constructs every class, makes `dependant` depend on `owner` (so freeing `owner`
/// invalidates `dependant` without freeing it) and records which objects reach `control`.
struct Dependant {
    dependant: u32,
    owner: u32,
    controlled: Vec<u32>,
}
impl Objects for Dependant {
    fn construct(
        &mut self,
        _: &ObjectRef,
        _: &'static ResourceDescriptor,
        _: &mut [u8],
        _: &Scope,
    ) -> NvStatus {
        status::OK
    }
    fn destruct(&mut self, _: &ObjectRef) {}
    fn control(&mut self, object: &ObjectRef, _: &ControlMethod, _: &mut [u8]) -> NvStatus {
        self.controlled.push(object.handle);
        status::OK
    }
    fn depends_on(&self, candidate: &ObjectRef, object: &ObjectRef) -> bool {
        candidate.handle == self.dependant && object.handle == self.owner
    }
}

#[test]
fn control_target_reports_missing_then_lost_before_dispatch() {
    const DEVICE: u32 = 0x100;
    const SUBDEVICE: u32 = 0x101;
    const SPACE: u32 = 0x110;
    // A command the subdevice class exports, with 564-byte parameters.
    const CMD: u32 = 0x2080_0102;
    let mut server = std::boxed::Box::new(Server::<4, 64>::new());
    let mut objects = Dependant {
        dependant: SUBDEVICE,
        owner: SPACE,
        controlled: Vec::new(),
    };
    let mut request = Alloc {
        root: 0,
        parent: 0,
        new: 0,
        class: 0x41,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&CALLER, &mut request, false, &mut [], &mut objects),
        status::OK
    );
    let root = request.new;
    for (parent, handle, class) in [
        (root, DEVICE, 0x80),
        (DEVICE, SUBDEVICE, 0x2080),
        (DEVICE, SPACE, 0x90f1),
    ] {
        let size = resources::parameter_size(class, true).unwrap() as usize;
        let mut params = std::vec![0u8; size];
        let mut alloc = Alloc {
            root,
            parent,
            new: handle,
            class,
            flags: 0,
        };
        assert_eq!(
            server.alloc(&CALLER, &mut alloc, true, &mut params, &mut objects),
            status::OK,
            "{handle:#x}"
        );
    }
    let control = |server: &mut Server<4, 64>, objects: &mut Dependant, object: u32| {
        let request = Control {
            client: root,
            object,
            cmd: CMD,
            flags: 0,
            params_size: 564,
            pointer_nonnull: true,
        };
        server.control(
            &CALLER,
            &request,
            &mut [0; 564],
            &EMPTY,
            objects,
            &mut UserWrites::default(),
        )
    };
    // A live object reaches the class; an unknown handle does not.
    assert_eq!(control(&mut server, &mut objects, SUBDEVICE), status::OK);
    assert_eq!(
        control(&mut server, &mut objects, 0xcafe_0001),
        status::OBJECT_NOT_FOUND
    );
    // The client's root passes the lookup and fails only at the method lookup.
    assert_eq!(
        control(&mut server, &mut objects, root),
        status::NOT_SUPPORTED
    );
    // Freeing the space invalidates its dependant, which keeps its handle but is lost.
    assert_eq!(
        server.free(&CALLER, root, SPACE, &mut objects).status,
        status::OK
    );
    assert!(server.object(root, SUBDEVICE).is_some());
    assert_eq!(
        control(&mut server, &mut objects, SUBDEVICE),
        status::RESOURCE_LOST
    );
    assert_eq!(
        control(&mut server, &mut objects, SPACE),
        status::OBJECT_NOT_FOUND
    );
    assert_eq!(objects.controlled, [SUBDEVICE]);
}

fn client_for<const C: usize, const R: usize>(
    server: &mut Server<C, R>,
    objects: &mut AnyClass,
    caller: &Caller,
) -> u32 {
    let mut request = Alloc {
        root: 0,
        parent: 0,
        new: 0,
        class: 0x41,
        flags: 0,
    };
    assert_eq!(
        server.alloc(caller, &mut request, false, &mut [], objects),
        status::OK
    );
    request.new
}

fn escape_top(words: &[u32]) -> Vec<u8> {
    words.iter().flat_map(|w| w.to_le_bytes()).collect()
}

#[test]
fn gsp_forwarding_needs_the_callers_own_client() {
    let mut node = std::boxed::Box::new(super::node::ControlNode::<4, 16>::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let other = Caller { owner: 8, ..CALLER };
    let mine = client_for(&mut node.server, &mut objects, &CALLER);
    let theirs = client_for(&mut node.server, &mut objects, &other);
    // NV_ESC_RM_CONTROL: hClient, hObject, cmd, flags, params, params_size, status.
    let control = |client: u32| escape_top(&[client, 0xcaf0_0001, 0x2080_0102, 0, 0, 0, 0, 0]);
    assert!(node.gsp_forward_allowed(&CALLER, 0x2a, &control(mine)));
    assert!(!node.gsp_forward_allowed(&CALLER, 0x2a, &control(theirs)));
    assert!(!node.gsp_forward_allowed(&CALLER, 0x2a, &control(0xdead_beef)));
    // An administrator still has to come through the client's own file to skip execute_full.
    let admin = Caller {
        admin: true,
        ..CALLER
    };
    assert!(!node.gsp_forward_allowed(&admin, 0x2a, &control(theirs)));
    for escape in [0x29, 0x2b, 0x57] {
        let top = escape_top(&[theirs, theirs, 0x1000, 0, 0, 0, 0, 0, 0, 0, 0, 0]);
        assert!(!node.gsp_forward_allowed(&CALLER, escape, &top));
    }
    assert!(!node.gsp_forward_allowed(&CALLER, 0x2a, &[0u8; 3]));
}

#[test]
fn gsp_dup_forwarding_follows_the_dup_share_policy() {
    let mut node = std::boxed::Box::new(super::node::ControlNode::<4, 16>::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let caller = Caller { pid: 100, ..CALLER };
    let other = Caller {
        owner: 8,
        pid: 200,
        ..CALLER
    };
    let mine = client_for(&mut node.server, &mut objects, &caller);
    let theirs = client_for(&mut node.server, &mut objects, &other);
    // NV_ESC_RM_DUP_OBJECT: hClient, hParent, hObject, hClientSrc, hObjectSrc, flags, status.
    let dup = |src_client: u32, src_object: u32| {
        escape_top(&[mine, mine, 0, src_client, src_object, 0, 0])
    };
    // Source in the caller's own client, or from the same process.
    assert!(node.gsp_forward_allowed(&caller, 0x34, &dup(mine, 0x1234)));
    let same_pid = Caller {
        owner: 9,
        pid: 200,
        ..CALLER
    };
    let third = client_for(&mut node.server, &mut objects, &same_pid);
    let mut top = dup(theirs, 0x1234);
    top[..4].copy_from_slice(&third.to_le_bytes());
    top[4..8].copy_from_slice(&third.to_le_bytes());
    assert!(node.gsp_forward_allowed(&same_pid, 0x34, &top));
    // Another process's client is refused unless the caller is an administrator or the
    // object was shared with NV_ESC_RM_SHARE.
    assert!(!node.gsp_forward_allowed(&caller, 0x34, &dup(theirs, 0x1234)));
    let admin = Caller {
        admin: true,
        ..caller
    };
    assert!(node.gsp_forward_allowed(&admin, 0x34, &dup(theirs, 0x1234)));
    let shared = 0xcb33_0001;
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let size = resources::parameter_size(0xcb33, true).unwrap() as usize;
    let mut params = std::vec![0u8; size];
    let mut request = Alloc {
        root: theirs,
        parent: theirs,
        new: shared,
        class: 0xcb33,
        flags: 0,
    };
    assert_eq!(
        node.server
            .alloc(&other, &mut request, true, &mut params, &mut objects),
        status::OK
    );
    assert!(!node.gsp_forward_allowed(&caller, 0x34, &dup(theirs, shared)));
    assert_eq!(
        node.server
            .share_resource(&other, theirs, shared, 100, 4, 0),
        status::OK
    );
    assert!(node.gsp_forward_allowed(&caller, 0x34, &dup(theirs, shared)));
    // Too short to carry the source handles.
    assert!(!node.gsp_forward_allowed(&caller, 0x34, &dup(theirs, shared)[..16]));
}
#[test]
fn may_share_follows_the_dup_share_policy() {
    let mut server = std::boxed::Box::new(Server::<4, 64>::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let creator = Caller {
        pid: 4242,
        ..CALLER
    };
    let mut request = Alloc {
        root: 0,
        parent: 0,
        new: 0,
        class: 0x41,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&creator, &mut request, false, &mut [], &mut objects),
        status::OK
    );
    let root = request.new;
    assert_eq!(
        child(&mut server, &mut objects, root, root, 0x200, 0xcb33),
        status::OK
    );
    let stranger = Caller {
        owner: 8,
        pid: 99,
        ..CALLER
    };
    // owner, same process, admin
    assert_eq!(server.may_share(&CALLER, root, 0x200), Ok(()));
    let same_pid = Caller {
        pid: 4242,
        ..stranger
    };
    assert_eq!(server.may_share(&same_pid, root, 0x200), Ok(()));
    let admin = Caller {
        admin: true,
        ..stranger
    };
    assert_eq!(server.may_share(&admin, root, 0x200), Ok(()));
    // anyone else is refused; a missing object is reported first
    assert_eq!(
        server.may_share(&stranger, root, 0x200),
        Err(status::INSUFFICIENT_PERMISSIONS)
    );
    assert_eq!(
        server.may_share(&stranger, root, 0x201),
        Err(status::OBJECT_NOT_FOUND)
    );
    let pid_zero = Caller { pid: 0, ..stranger };
    assert_eq!(
        server.may_share(&pid_zero, root, 0x200),
        Err(status::INSUFFICIENT_PERMISSIONS)
    );
    // NV_ESC_RM_SHARE (rs_access.h: action 0 = share, NVBIT(0) = revoke; type 1 = ALL, 4 = PID)
    // to one PID, then to everyone, then revoked
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 99, 4, 0),
        status::OK
    );
    assert_eq!(server.may_share(&stranger, root, 0x200), Ok(()));
    assert_eq!(
        server.may_share(
            &Caller {
                pid: 100,
                ..stranger
            },
            root,
            0x200
        ),
        Err(status::INSUFFICIENT_PERMISSIONS)
    );
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 0, 1, 0),
        status::OK
    );
    assert_eq!(
        server.may_share(
            &Caller {
                pid: 100,
                ..stranger
            },
            root,
            0x200
        ),
        Ok(())
    );
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 0, 1, 1),
        status::OK
    );
    assert_eq!(
        server.may_share(&stranger, root, 0x200),
        Err(status::INSUFFICIENT_PERMISSIONS)
    );
    // Invalid action, zero-PID share, and unsupported share_type must never fall through to shared_all.
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 0, 1, 8),
        status::INVALID_ARGUMENT
    );
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 0, 4, 0),
        status::INVALID_ARGUMENT
    );
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 0, 99, 0),
        status::NOT_SUPPORTED
    );
    // REQUIRE and COMPOSE are refused and leave the grants alone; an unsupported type is
    // refused before a revoke clears anything.
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 0, 1, 0),
        status::OK
    );
    for action in [2u16, 4, 5, 6] {
        assert_eq!(
            server.share_resource(&CALLER, root, 0x200, 99, 4, action),
            status::NOT_SUPPORTED
        );
    }
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 0, 99, 1),
        status::NOT_SUPPORTED
    );
    assert_eq!(server.may_share(&stranger, root, 0x200), Ok(()));
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 0, 1, 1),
        status::OK
    );
    // RS_SHARE_TYPE_SMC_PARTITION (5) is not a PID share.
    assert_eq!(
        server.share_resource(&CALLER, root, 0x200, 7, 5, 0),
        status::NOT_SUPPORTED
    );
    assert_eq!(
        server.may_share(&stranger, root, 0x200),
        Err(status::INSUFFICIENT_PERMISSIONS)
    );
}

/// Controls a Turing-Blackwell GPU answers in nvdriver's own server although the object is
/// mirrored in GSP-RM. 0x20800195 (GET_COMPUTE_POLICY_CONFIG) is a CPU-RM control in 580.178.04
/// (flags 0x10b, no ROUTE_TO_PHYSICAL); GSP-RM answered it with 0x57 on an A100 and cuInit
/// returned 100.
#[test]
fn gsp_host_side_controls_keep_cpu_rm_compute_policy_off_gsp_rm() {
    for cmd in [
        0x0080_1401,
        0x0080_1402,
        0x0080_180d,
        0x2080_183c,
        0x2080_0195,
        0x2080_01a3,
    ] {
        assert!(gsp_host_side_control(cmd), "{cmd:#x}");
    }
    let flags = control_info(0x2080_0195).unwrap().flags;
    assert_eq!(flags & 0x40, 0, "no ROUTE_TO_PHYSICAL");
    let fabric_flags = control_info(0x2080_01a3).unwrap().flags;
    assert_eq!(
        fabric_flags & 0x40,
        0,
        "0x208001a3 has no ROUTE_TO_PHYSICAL"
    );
    // DMA_GET_CAPS is a CPU-RM control too (`_nv022162rm`): stock answers 0x19 on AD106M, GSP-RM 0x18
    assert_eq!(control_info(0x0080_180d).unwrap().flags & 0x40, 0);
    assert_eq!(control_info(0x2080_8165).unwrap().flags & 0x40, 0x40);
    assert!(!gsp_host_side_control(0x2080_8165));
    assert!(!gsp_host_side_control(0x2080_1303));
    assert!(!gsp_host_side_control(0x90e6_0102));

    // The GSP-RM escape fallback must never forward host-side 0x2a controls (including 0x2080_01a3)
    // when an active GSP session exists; short (< 12 B) buffers stay governed by ownership alone.
    let mut node = std::boxed::Box::new(super::node::ControlNode::<4, 16>::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let mine = client_for(&mut node.server, &mut objects, &CALLER);
    for host_cmd in GSP_HOST_SIDE_CONTROLS {
        let top = escape_top(&[mine, 0xcaf0_0001, host_cmd, 0, 0, 0, 0, 0]);
        assert!(
            !node.gsp_forward_allowed(&CALLER, 0x2a, &top),
            "host-side cmd {host_cmd:#x} must not forward to GSP-RM"
        );
    }
    let normal_top = escape_top(&[mine, 0xcaf0_0001, 0x2080_0102, 0, 0, 0, 0, 0]);
    assert!(node.gsp_forward_allowed(&CALLER, 0x2a, &normal_top));
    let route_to_physical_top = escape_top(&[mine, 0xcaf0_0001, 0x2080_8165, 0, 0, 0, 0, 0]);
    assert!(node.gsp_forward_allowed(&CALLER, 0x2a, &route_to_physical_top));
    assert!(escape_forwards_flat(
        GspAbiVersion::R580,
        0x2a,
        &route_to_physical_top
    ));
    let short_top = escape_top(&[mine, 0xcaf0_0001]);
    assert!(node.gsp_forward_allowed(&CALLER, 0x2a, &short_top));

    // Under Gmc every host-side control stays host-only, and GSS-legacy 0x2080_8165 (bit 15 set,
    // ROUTE_TO_PHYSICAL in 580.178.04) forwards to GSP-RM. Both forwarder checks (ioctl ownership and
    // the flat check the modeset escape also takes) must agree.
    use crate::gpu::{gsp_pointer_controls::escape_forwards_flat, gsp_rpc::GspAbiVersion};
    use crate::rmapi::abi::{self, Abi};
    abi::set_thread_override(Some(Abi::Gmc));
    let got = GSP_HOST_SIDE_CONTROLS.map(|cmd| {
        let top = escape_top(&[mine, 0xcaf0_0001, cmd, 0, 0, 0, 0, 0]);
        (
            cmd,
            node.gsp_forward_allowed(&CALLER, 0x2a, &top),
            escape_forwards_flat(GspAbiVersion::R580, 0x2a, &top),
        )
    });
    let gss_legacy_top = escape_top(&[mine, 0xcaf0_0001, 0x2080_8165, 0, 0, 0, 0, 0]);
    let gss_legacy = (
        node.gsp_forward_allowed(&CALLER, 0x2a, &gss_legacy_top),
        escape_forwards_flat(GspAbiVersion::R580, 0x2a, &gss_legacy_top),
    );
    abi::set_thread_override(None);
    for (cmd, allowed, flat) in got {
        assert!(!allowed, "{cmd:#x} gsp_forward_allowed");
        assert_eq!(flat, allowed, "{cmd:#x} escape_forwards_flat");
    }
    assert_eq!(
        gss_legacy,
        (true, true),
        "0x2080_8165 under Gmc must forward to GSP-RM"
    );
}

/// A user may not take a client handle the driver uses outside this server.
/// Stock registers its internal clients in its one server, so the same request gets
/// INSERT_DUPLICATE_NAME there.
#[test]
fn internal_client_handles_are_reserved() {
    let mut server = std::boxed::Box::new(Server::<8, 64>::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let alloc = |server: &mut Server<8, 64>, objects: &mut AnyClass, root: u32| {
        let mut request = Alloc {
            root,
            parent: 0,
            new: 0,
            class: 0x41,
            flags: 0,
        };
        let st = server.alloc(&CALLER, &mut request, false, &mut [], objects);
        (st, request.new)
    };
    for reserved in [INTERNAL_CLIENT_GOLDEN, INTERNAL_CLIENT_MODESET_VRAM] {
        assert_eq!(
            alloc(&mut server, &mut objects, reserved).0,
            status::INSERT_DUPLICATE_NAME,
            "user took internal client {reserved:#x}"
        );
        assert!(!server.client_exists(reserved));
        // the generator never hands one out either
        assert_ne!(
            reserved & !CLIENT_INDEX_MASK,
            CLIENT_HANDLE_BASE,
            "internal client {reserved:#x} is in the generated range"
        );
    }
    // the rest of the stock internal base and generated handles still work (oracle parity)
    assert_eq!(alloc(&mut server, &mut objects, 0xc1e0_0000).0, status::OK);
    let (st, generated) = alloc(&mut server, &mut objects, 0);
    assert_eq!(st, status::OK);
    assert_eq!(generated & !CLIENT_INDEX_MASK, CLIENT_HANDLE_BASE);
}

/// Counts the controls that reach the object layer.
struct Reached(u32);
impl Objects for Reached {
    fn construct(
        &mut self,
        _: &ObjectRef,
        _: &'static ResourceDescriptor,
        _: &mut [u8],
        _: &Scope,
    ) -> NvStatus {
        status::OK
    }
    fn destruct(&mut self, _: &ObjectRef) {}
    fn control(&mut self, _: &ObjectRef, _: &ControlMethod, _: &mut [u8]) -> NvStatus {
        self.0 += 1;
        status::OK
    }
}

fn alloc_as<O: Objects>(
    server: &mut Server<4, 64>,
    objects: &mut O,
    who: &Caller,
    (root, parent, handle, class): (u32, u32, u32, u32),
    params: &mut [u8],
) -> (NvStatus, u32) {
    let mut request = Alloc {
        root,
        parent,
        new: handle,
        class,
        flags: 0,
    };
    let pointer = !params.is_empty();
    let st = server.alloc(who, &mut request, pointer, params, objects);
    (st, request.new)
}

/// A client of `who` with device 0x100 and subdevice 0x101.
fn subdevice_tree<O: Objects>(server: &mut Server<4, 64>, objects: &mut O, who: &Caller) -> u32 {
    let (st, root) = alloc_as(server, objects, who, (0, 0, 0, 0x41), &mut []);
    assert_eq!(st, status::OK);
    for (parent, handle, class) in [(root, 0x100, 0x80), (0x100, 0x101, 0x2080)] {
        let size = resources::parameter_size(class, true).unwrap() as usize;
        let mut params = std::vec![0u8; size];
        let (st, _) = alloc_as(
            server,
            objects,
            who,
            (root, parent, handle, class),
            &mut params,
        );
        assert_eq!(st, status::OK, "{handle:#x}");
    }
    root
}

fn subdevice_control<O: Objects>(
    server: &mut Server<4, 64>,
    objects: &mut O,
    who: &Caller,
    root: u32,
    cmd: u32,
    size: usize,
) -> NvStatus {
    let control = Control {
        client: root,
        object: 0x101,
        cmd,
        flags: 0,
        params_size: size as u32,
        pointer_nonnull: true,
    };
    server.control(
        who,
        &control,
        &mut std::vec![0u8; size],
        &EMPTY,
        objects,
        &mut UserWrites::default(),
    )
}

// The native control path applies the RMCTRL flags (`rmControlValidateClientPrivilegeAccess`):
// 0x2080012b PROMOTE_CTX is PRIVILEGED (0x10244) and 0x2080012c EVICT_CTX is kernel-only (0x1c240).
#[test]
fn native_control_refuses_privileged_and_kernel_only_controls_to_users() {
    let mut server = Server::<4, 64>::new();
    let mut objects = Reached(0);
    let root = subdevice_tree(&mut server, &mut objects, &CALLER);
    for (cmd, size) in [(0x2080_012b, 560), (0x2080_012c, 20)] {
        assert_eq!(
            subdevice_control(&mut server, &mut objects, &CALLER, root, cmd, size),
            status::INSUFFICIENT_PERMISSIONS,
            "{cmd:#x}"
        );
    }
    assert_eq!(objects.0, 0, "no refused control reaches the object layer");
}

#[test]
fn native_control_returns_not_supported_for_an_internal_method() {
    let mut server = Server::<4, 64>::new();
    let mut objects = Reached(0);
    let root = subdevice_tree(&mut server, &mut objects, &CALLER);
    // This method's only flag is INTERNAL (0x80).
    assert_eq!(
        subdevice_control(&mut server, &mut objects, &CALLER, root, 0x2080_0a02, 16),
        status::NOT_SUPPORTED
    );
}

#[test]
fn native_control_keeps_non_privileged_admin_and_kernel_controls() {
    let mut server = Server::<4, 64>::new();
    let mut objects = Reached(0);
    let root = subdevice_tree(&mut server, &mut objects, &CALLER);
    // NON_PRIVILEGED (0x48) for a user.
    assert_eq!(
        subdevice_control(&mut server, &mut objects, &CALLER, root, 0x2080_0112, 12),
        status::OK
    );
    let admin = Caller {
        admin: true,
        ..CALLER
    };
    // PRIVILEGED for an administrator.
    assert_eq!(
        subdevice_control(&mut server, &mut objects, &admin, root, 0x2080_012b, 560),
        status::OK
    );
    assert_eq!(objects.0, 2);
}

// A control with an access right (RS_ACCESS_NICE, 0x2) needs admin, as in the GSP route `validate`.
// 0x20801115 has flags 0x68 (NON_PRIVILEGED) and access right 2.
#[test]
fn native_control_refuses_access_right_controls_to_users() {
    let mut server = Server::<4, 64>::new();
    let mut objects = Reached(0);
    let root = subdevice_tree(&mut server, &mut objects, &CALLER);
    assert_eq!(
        subdevice_control(&mut server, &mut objects, &CALLER, root, 0x2080_1115, 8),
        status::INSUFFICIENT_PERMISSIONS
    );
    assert_eq!(objects.0, 0);
    let admin = Caller {
        admin: true,
        ..CALLER
    };
    assert_eq!(
        subdevice_control(&mut server, &mut objects, &admin, root, 0x2080_1115, 8),
        status::OK
    );
    assert_eq!(objects.0, 1);
}

// SET_INTERLEAVE_LEVEL (access right 2) is gated by the kernel adapter (`on_interleave_request`), not here.
#[test]
fn native_control_leaves_interleave_level_to_the_kernel_gate() {
    let mut server = Server::<4, 64>::new();
    let mut objects = Reached(0);
    let root = subdevice_tree(&mut server, &mut objects, &CALLER);
    let size = resources::parameter_size(0xa06c, true).unwrap() as usize;
    let mut params = std::vec![0u8; size];
    let (st, _) = alloc_as(
        &mut server,
        &mut objects,
        &CALLER,
        (root, 0x100, 0x200, 0xa06c),
        &mut params,
    );
    assert_eq!(st, status::OK);
    let control = Control {
        client: root,
        object: 0x200,
        cmd: 0xa06c_0107,
        flags: 0,
        params_size: 4,
        pointer_nonnull: true,
    };
    let st = server.control(
        &CALLER,
        &control,
        &mut [2, 0, 0, 0],
        &EMPTY,
        &mut objects,
        &mut UserWrites::default(),
    );
    assert_eq!(st, status::OK);
    assert_eq!(objects.0, 1);
}

// `ksmdbgssnConstruct_IMPL` (CPU-RM): the debugged client and its 3D object must exist and the
// caller needs debug rights on the object. A user may not attach a debugger to another user's object.
#[test]
fn debugger_alloc_refuses_a_foreign_app_client() {
    let mut server = Server::<4, 64>::new();
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let victim_caller = Caller { owner: 8, ..CALLER };
    let victim = subdevice_tree(&mut server, &mut objects, &victim_caller);
    let attacker = subdevice_tree(&mut server, &mut objects, &CALLER);
    let mut params = [0u8; 12];
    params[4..8].copy_from_slice(&victim.to_le_bytes());
    params[8..12].copy_from_slice(&0x101u32.to_le_bytes());
    let (st, _) = alloc_as(
        &mut server,
        &mut objects,
        &CALLER,
        (attacker, 0x100, 0x200, 0x83de),
        &mut params,
    );
    assert_eq!(st, status::INSUFFICIENT_PERMISSIONS);
    assert!(server.object(attacker, 0x200).is_none());
    // A target object that does not exist under the app client.
    params[4..8].copy_from_slice(&attacker.to_le_bytes());
    params[8..12].copy_from_slice(&0x999u32.to_le_bytes());
    let (st, _) = alloc_as(
        &mut server,
        &mut objects,
        &CALLER,
        (attacker, 0x100, 0x201, 0x83de),
        &mut params,
    );
    assert_eq!(st, status::INVALID_OBJECT_PARENT);
}

#[test]
fn debugger_alloc_returns_invalid_client_for_a_missing_app_client() {
    let mut server = Server::<4, 64>::new();
    let mut objects = Reached(0);
    let root = subdevice_tree(&mut server, &mut objects, &CALLER);
    let mut params = [0u8; 12];
    params[4..8].copy_from_slice(&(root + 1).to_le_bytes());
    params[8..12].copy_from_slice(&0x101u32.to_le_bytes());
    let (st, _) = alloc_as(
        &mut server,
        &mut objects,
        &CALLER,
        (root, 0x100, 0x200, 0x83de),
        &mut params,
    );
    assert_eq!(st, status::INVALID_CLIENT);
}

#[test]
fn debugger_alloc_keeps_own_client_and_admin() {
    let mut server = Server::<4, 64>::new();
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let victim_caller = Caller { owner: 8, ..CALLER };
    let victim = subdevice_tree(&mut server, &mut objects, &victim_caller);
    let own = subdevice_tree(&mut server, &mut objects, &CALLER);
    // hAppClient 0 names the caller's own client.
    let mut params = [0u8; 12];
    params[8..12].copy_from_slice(&0x101u32.to_le_bytes());
    let (st, _) = alloc_as(
        &mut server,
        &mut objects,
        &CALLER,
        (own, 0x100, 0x200, 0x83de),
        &mut params,
    );
    assert_eq!(st, status::OK);
    params[4..8].copy_from_slice(&victim.to_le_bytes());
    let admin = Caller {
        admin: true,
        ..CALLER
    };
    let (st, _) = alloc_as(
        &mut server,
        &mut objects,
        &admin,
        (own, 0x100, 0x201, 0x83de),
        &mut params,
    );
    assert_eq!(st, status::OK);
}

#[test]
fn gss_legacy_controls_are_not_sized_by_an_exported_row_under_615() {
    use crate::rmapi::abi::{self, Abi};
    let mut server: Server<4, 64> = Server::new();
    let mut request = Alloc {
        root: 0,
        parent: 0,
        new: 0,
        class: 0x41,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&CALLER, &mut request, false, &mut [], &mut NoObjects),
        status::OK
    );
    let control = |cmd: u32, params_size: u32| Control {
        client: request.new,
        object: request.new,
        cmd,
        flags: 0,
        params_size,
        pointer_nonnull: params_size != 0,
    };
    // 0x208081f4 is exported by a 615 class with 2052 bytes; the 615 RM forwards it to GSP-RM before any lookup
    let row = abi::tables(Abi::Gmc)
        .methods
        .iter()
        .find(|m| m.id == 0x2080_81f4)
        .map(|m| m.param_size);
    assert_eq!(row, Some(2052));
    abi::set_thread_override(Some(Abi::Gmc));
    let gss = server.control_plan(&CALLER, &control(0x2080_81f4, 7));
    // an ordinary 615 control keeps its fixed size
    let ordinary = server.control_plan(&CALLER, &control(0x2080_0102, 7));
    abi::set_thread_override(None);
    assert_eq!(gss, ControlPlan::Copy(7));
    assert_eq!(ordinary, ControlPlan::Done(status::INVALID_ARGUMENT));
}

#[test]
fn global_control_index_preserves_first_match_and_misses() {
    use super::control_lookup::first_by_id;
    use super::control_table::METHODS;
    for method in &METHODS {
        let expected = METHODS.iter().find(|entry| entry.id == method.id);
        assert!(core::ptr::eq(
            first_by_id(method.id).unwrap(),
            expected.unwrap()
        ));
        for neighbor in [method.id.wrapping_sub(1), method.id.wrapping_add(1)] {
            assert_eq!(
                first_by_id(neighbor),
                METHODS.iter().find(|entry| entry.id == neighbor)
            );
        }
    }
    for command in [0, 1, u32::MAX] {
        assert_eq!(
            first_by_id(command),
            METHODS.iter().find(|entry| entry.id == command)
        );
    }
}

std::thread_local! {
    /// The most entries a [`LimitedVec`] of this test thread may grow to: lowering it makes allocation fail from then
    /// on, while room already reserved stays.
    static VEC_LIMIT: core::cell::Cell<usize> = const { core::cell::Cell::new(usize::MAX) };
}

/// Vector storage that keeps the capacity it reserved and grows no further than [`VEC_LIMIT`]: room is the backing
/// vector's real capacity, so a push within it never allocates, and one past it allocates only in
/// [`Self::grow_to`].
struct LimitedVec<T> {
    items: Vec<T>,
}
impl<T> LimitedVec<T> {
    fn grow_to(&mut self, min: usize) -> bool {
        if min <= self.items.capacity() {
            return true;
        }
        if min > VEC_LIMIT.with(|limit| limit.get()) {
            return false;
        }
        // `try_reserve_exact` takes the amount beyond the current length
        self.items.try_reserve_exact(min - self.items.len()).is_ok()
    }
}
impl<T> super::slab::VecStorage<T> for LimitedVec<T> {
    const EMPTY: Self = Self { items: Vec::new() };
    fn as_slice(&self) -> &[T] {
        self.items.as_slice()
    }
    fn as_mut_slice(&mut self) -> &mut [T] {
        self.items.as_mut_slice()
    }
    fn clear(&mut self) {
        self.items.clear();
    }
    fn try_push(&mut self, value: T) -> bool {
        if !self.grow_to(self.items.len() + 1) {
            return false;
        }
        self.items.push(value);
        true
    }
    fn pop(&mut self) -> Option<T> {
        self.items.pop()
    }
    fn reserve_total(&mut self, min_cap: usize) -> bool {
        self.grow_to(min_cap)
    }
}
struct LimitedAlloc;
impl super::slab::RmAlloc for LimitedAlloc {
    type Slots<T> = Vec<Option<T>>;
    type Vec<T> = LimitedVec<T>;
}

/// The deepest chain of `any_parent` objects the server admits (`MAX_RESOURCE_DEPTH`, #2083; a chain deeper than the
/// free-order walk can no longer be built) is freed with its client children first, and nothing stays behind.
#[test]
fn a_client_free_destroys_the_deepest_chain_children_first() {
    type ChainServer = Server<4, 64, LimitedAlloc>;
    VEC_LIMIT.with(|limit| limit.set(usize::MAX));
    let mut server = std::boxed::Box::new(ChainServer::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let mut alloc = |server: &mut ChainServer, root: u32, parent: u32, new: u32, class: u32| {
        // the client (0x41) is allocated without parameters, as `alloc_root` above does
        let nonnull = class != 0x41;
        let size = resources::parameter_size(class, nonnull).unwrap() as usize;
        let mut params = std::vec![0u8; size];
        let mut request = Alloc {
            root,
            parent,
            new,
            class,
            flags: 0,
        };
        let st = server.alloc(&CALLER, &mut request, nonnull, &mut params, &mut objects);
        (st, request.new)
    };
    let (st, root) = alloc(&mut server, 0, 0, 0, 0x41);
    assert_eq!(st, status::OK);
    assert_eq!(alloc(&mut server, root, root, 0x100, 0x80).0, status::OK);
    // 0x2 (context DMA) takes any parent, so it can nest in itself: 0x100 is at depth 1, the chain below it fills
    // the depths up to MAX_RESOURCE_DEPTH, and one more level is refused
    let chain = u32::from(MAX_RESOURCE_DEPTH) - 1;
    let mut parent = 0x100;
    for handle in 0x200u32..0x200 + chain {
        assert_eq!(
            alloc(&mut server, root, parent, handle, 0x2).0,
            status::OK,
            "{handle:#x}"
        );
        parent = handle;
    }
    assert_eq!(
        alloc(&mut server, root, parent, 0x200 + chain, 0x2).0,
        status::INVALID_OBJECT_PARENT
    );
    objects.destroyed.clear();
    let freed = server.free(&CALLER, root, root, &mut objects);
    assert_eq!((freed.status, freed.client), (status::OK, true));
    assert_eq!((server.client_count(), server.resource_count()), (0, 0));
    let at = |handle: u32| objects.destroyed.iter().position(|h| *h == handle).unwrap();
    for handle in 0x200u32 + 1..0x200 + chain {
        assert!(at(handle) < at(handle - 1), "{handle:#x} after its parent");
    }
    assert!(at(0x200) < at(0x100));
}

/// A resource is inserted only with room for it in the pending-free list, so every later free (a subtree below the
/// client, then the client) frees all of its resources, children first, even once nothing can be allocated any more;
/// a resource the list has no room for is refused, and the client's handle and resource handles can be reused after.
#[test]
fn frees_need_no_allocation_and_leave_nothing_behind() {
    type LimitedServer = Server<4, 64, LimitedAlloc>;
    let mut server = std::boxed::Box::new(LimitedServer::new());
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let alloc_root = |server: &mut LimitedServer, objects: &mut AnyClass, handle: u32| {
        let mut request = Alloc {
            root: handle,
            parent: 0,
            new: 0,
            class: 0x41,
            flags: 0,
        };
        let st = server.alloc(&CALLER, &mut request, false, &mut [], objects);
        (st, request.new)
    };
    let alloc_child = |server: &mut LimitedServer,
                       objects: &mut AnyClass,
                       root: u32,
                       (handle, class, parent): (u32, u32, u32)| {
        let size = resources::parameter_size(class, true).unwrap() as usize;
        let mut params = std::vec![0u8; size];
        let mut request = Alloc {
            root,
            parent: if parent == 0 { root } else { parent },
            new: handle,
            class,
            flags: 0,
        };
        server.alloc(&CALLER, &mut request, true, &mut params, objects)
    };
    let tree = [
        (0x100u32, 0x80u32, 0u32),
        (0x101, 0x2080, 0x100),
        (0x120, 0x40, 0x100),
    ];
    let channel = (0x121u32, 0x3eu32, 0x100u32);
    let group = (0x130u32, 0xa06cu32, 0x100u32);

    // Without room in the pending-free list a resource is refused and leaves nothing.
    VEC_LIMIT.with(|limit| limit.set(0));
    let (st, root) = alloc_root(&mut server, &mut objects, 0);
    assert_eq!(st, status::OK);
    assert_eq!(
        alloc_child(&mut server, &mut objects, root, tree[0]),
        status::INSUFFICIENT_RESOURCES
    );
    assert!(server.object(root, tree[0].0).is_none());
    assert_eq!(server.resource_count(), 0);

    VEC_LIMIT.with(|limit| limit.set(usize::MAX));
    for entry in tree.into_iter().chain([channel, group]) {
        assert_eq!(
            alloc_child(&mut server, &mut objects, root, entry),
            status::OK,
            "{:#x}",
            entry.0
        );
    }
    assert_eq!(server.resource_count(), tree.len() + 2);

    // Nothing can be allocated now; the GSP-RM pre-free selection is still complete, and a free of the device (not
    // the client) still frees its whole subtree.
    VEC_LIMIT.with(|limit| limit.set(0));
    assert_eq!(
        server.high_priority_free_roots(Some(CALLER.owner), root, 0x100, &objects),
        [group.0]
    );
    let freed = server.free(&CALLER, root, 0x100, &mut objects);
    assert_eq!((freed.status, freed.client), (status::OK, false));
    assert_eq!(server.resource_count(), 0);
    let at = |objects: &AnyClass, handle: u32| {
        objects.destroyed.iter().position(|h| *h == handle).unwrap()
    };
    assert!(at(&objects, 0x101) < at(&objects, 0x100) && at(&objects, 0x120) < at(&objects, 0x100));

    // The same with the client: rebuilt, then freed with nothing to allocate.
    VEC_LIMIT.with(|limit| limit.set(usize::MAX));
    for entry in tree {
        assert_eq!(
            alloc_child(&mut server, &mut objects, root, entry),
            status::OK,
            "{:#x}",
            entry.0
        );
    }
    VEC_LIMIT.with(|limit| limit.set(0));
    objects.destroyed.clear();
    let freed = server.free(&CALLER, root, root, &mut objects);
    assert_eq!((freed.status, freed.client), (status::OK, true));
    assert_eq!((server.client_count(), server.resource_count()), (0, 0));
    assert!(at(&objects, 0x101) < at(&objects, 0x100) && at(&objects, 0x120) < at(&objects, 0x100));

    // The client handle again: nothing of the old client is visible, and its handles are free.
    VEC_LIMIT.with(|limit| limit.set(usize::MAX));
    let (st, again) = alloc_root(&mut server, &mut objects, root);
    assert_eq!((st, again), (status::OK, root));
    for (handle, ..) in tree {
        assert!(server.object(root, handle).is_none(), "{handle:#x}");
    }
    for entry in tree.into_iter().chain([channel]) {
        assert_eq!(
            alloc_child(&mut server, &mut objects, root, entry),
            status::OK,
            "{:#x}",
            entry.0
        );
    }
}

/// A constructor that asks for internal children (`Scope::internal`) on its object.
struct WithChildren {
    children: usize,
    granted: Vec<u32>,
}
impl Objects for WithChildren {
    fn construct(
        &mut self,
        object: &ObjectRef,
        _: &'static ResourceDescriptor,
        _: &mut [u8],
        scope: &Scope,
    ) -> NvStatus {
        self.granted.clear();
        if object.class != 0x80 {
            return status::OK;
        }
        for _ in 0..self.children {
            let Some(handle) = (scope.internal)(object.handle, 0x2080) else {
                return status::INSUFFICIENT_RESOURCES;
            };
            self.granted.push(handle);
        }
        status::OK
    }
    fn destruct(&mut self, _: &ObjectRef) {}
    fn control(&mut self, _: &ObjectRef, _: &ControlMethod, _: &mut [u8]) -> NvStatus {
        status::NOT_SUPPORTED
    }
}

/// Every internal child a constructor is granted is in the table once the allocation succeeds: room for it (a table
/// slot and its pending-free-list entry) is held before the constructor runs, and without that room the constructor is
/// refused the child, so the allocation fails and leaves nothing. Checked for every growth limit of the list.
#[test]
fn granted_internal_children_are_always_inserted() {
    type LimitedServer = Server<4, 64, LimitedAlloc>;
    let (mut succeeded, mut refused) = (0, 0);
    for room in 0..32 {
        let mut server = std::boxed::Box::new(LimitedServer::new());
        let mut objects = WithChildren {
            children: 3,
            granted: Vec::new(),
        };
        VEC_LIMIT.with(|limit| limit.set(usize::MAX));
        let mut request = Alloc {
            root: 0,
            parent: 0,
            new: 0,
            class: 0x41,
            flags: 0,
        };
        assert_eq!(
            server.alloc(&CALLER, &mut request, false, &mut [], &mut objects),
            status::OK
        );
        let root = request.new;

        VEC_LIMIT.with(|limit| limit.set(room));
        let size = resources::parameter_size(0x80, true).unwrap() as usize;
        let mut params = std::vec![0u8; size];
        let mut request = Alloc {
            root,
            parent: root,
            new: 0x100,
            class: 0x80,
            flags: 0,
        };
        let st = server.alloc(&CALLER, &mut request, true, &mut params, &mut objects);
        if st == status::OK {
            succeeded += 1;
            assert_eq!(objects.granted.len(), 3, "room {room}");
            for handle in &objects.granted {
                let child = server.object(root, *handle);
                assert!(
                    child.is_some_and(|child| child.parent == 0x100),
                    "room {room}: {handle:#x}"
                );
            }
            assert_eq!(server.resource_count(), 4, "room {room}");
        } else {
            refused += 1;
            assert_eq!(st, status::INSUFFICIENT_RESOURCES, "room {room}");
            assert!(objects.granted.is_empty(), "room {room}");
            assert_eq!(server.resource_count(), 0, "room {room}");
        }
    }
    VEC_LIMIT.with(|limit| limit.set(usize::MAX));
    assert!(succeeded > 0 && refused > 0, "{succeeded} {refused}");
}

/// Allocates a device whose constructor asks for three internal children in a table of `R` resource slots; returns the
/// status and how many children the constructor was granted.
fn device_with_children_in<const R: usize>() -> (NvStatus, usize) {
    let mut server = std::boxed::Box::new(Server::<4, R>::new());
    let mut objects = WithChildren {
        children: 3,
        granted: Vec::new(),
    };
    let mut request = Alloc {
        root: 0,
        parent: 0,
        new: 0,
        class: 0x41,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&CALLER, &mut request, false, &mut [], &mut objects),
        status::OK
    );
    let root = request.new;
    let size = resources::parameter_size(0x80, true).unwrap() as usize;
    let mut params = std::vec![0u8; size];
    let mut request = Alloc {
        root,
        parent: root,
        new: 0x100,
        class: 0x80,
        flags: 0,
    };
    let st = server.alloc(&CALLER, &mut request, true, &mut params, &mut objects);
    (st, objects.granted.len())
}

/// Internal children are granted all or nothing: a table with room for some but not all that one constructor may ask
/// for refuses the first request, so a constructor never holds an earlier grant when a later one is refused (it would
/// have changed existing objects on the strength of it).
#[test]
fn internal_children_are_granted_all_or_nothing() {
    // The device's slot plus two or three empty ones: room for the three asked for, not for INTERNAL_PER_REQUEST.
    assert_eq!(
        device_with_children_in::<3>(),
        (status::INSUFFICIENT_RESOURCES, 0)
    );
    assert_eq!(
        device_with_children_in::<4>(),
        (status::INSUFFICIENT_RESOURCES, 0)
    );
    assert_eq!(
        device_with_children_in::<{ INTERNAL_PER_REQUEST }>(),
        (status::INSUFFICIENT_RESOURCES, 0)
    );
    // The device's slot and INTERNAL_PER_REQUEST empty ones: every child is granted.
    assert_eq!(
        device_with_children_in::<{ INTERNAL_PER_REQUEST + 1 }>(),
        (status::OK, 3)
    );
    assert_eq!(device_with_children_in::<64>(), (status::OK, 3));
}

const FLAG_PRIVILEGED: u32 = 0x4;
const FLAG_NON_PRIVILEGED: u32 = 0x8;

/// The 580.178.04 commands a 615-or-later client may send without being an administrator, read from the
/// tables: PRIVILEGED in 580.178.04, and NON_PRIVILEGED with the same parameter block in every compiled-in
/// GMCAPI-generation profile.
fn privileged_in_580_only() -> Vec<u32> {
    use crate::rmapi::control_table::METHODS;
    let mut found: Vec<u32> = METHODS
        .iter()
        .filter(|old| old.flags & FLAG_PRIVILEGED != 0)
        .filter(|old| {
            crate::profile::PROFILES.iter().all(|profile| {
                profile.tables.methods.iter().any(|new| {
                    new.id == old.id
                        && new.class == old.class
                        && new.param_size == old.param_size
                        && new.flags & FLAG_NON_PRIVILEGED != 0
                        && new.flags & FLAG_PRIVILEGED == 0
                })
            })
        })
        .map(|old| old.id)
        .collect();
    found.sort_unstable();
    found.dedup();
    found
}

#[test]
fn r615_unprivileged_controls_are_the_ones_the_release_tables_relax() {
    // NV2080_CTRL_CMD_CE_GET_LCE_SHIM_INFO: 0x145 in 580.178.04, 0x149 from 615.71.09 on, 12 bytes in both.
    let relaxed = privileged_in_580_only();
    assert_eq!(relaxed, [0x2080_2a0c]);
    for &cmd in &relaxed {
        assert!(r615_unprivileged_control(cmd));
    }
    // A command the 615 generation relaxed with a different parameter block is not one of them
    // (0x2080_1361: 16 bytes PRIVILEGED in 580.178.04, 8,208 bytes NON_PRIVILEGED from 615.71.09 on).
    assert!(!r615_unprivileged_control(0x2080_1361));
    assert!(!r615_unprivileged_control(0x2080_1362));
}

#[test]
fn lce_shim_info_needs_no_administrator_under_the_580_interface_only() {
    use crate::rmapi::abi::{set_thread_override, Abi};
    const LCE_SHIM_INFO: u32 = 0x2080_2a0c;
    // Still PRIVILEGED in 580.178.04's table: NV2080_CTRL_CMD_CE_UPDATE_PCE_LCE_MAPPINGS_V2 (the next entry).
    const STILL_PRIVILEGED: u32 = 0x2080_2a0d;

    set_thread_override(Some(Abi::R580));
    let method = control_info(LCE_SHIM_INFO).unwrap();
    assert_ne!(method.flags & FLAG_PRIVILEGED, 0);
    assert!(unprivileged_since_r615(LCE_SHIM_INFO));
    assert_ne!(
        control_info(STILL_PRIVILEGED).unwrap().flags & FLAG_PRIVILEGED,
        0
    );
    assert!(!unprivileged_since_r615(STILL_PRIVILEGED));

    // Under a GMCAPI-generation interface the active table is the release's own: nothing is added.
    set_thread_override(Some(Abi::Gmc));
    assert!(!unprivileged_since_r615(LCE_SHIM_INFO));
    set_thread_override(None);
}

#[test]
fn resource_nesting_bound_rejects_excess_depth_and_preserves_descendant_first_destruction() {
    let mut server: Server<4, 32> = Server::new();
    let mut objects = AnyClass {
        destroyed: Vec::new(),
    };
    let client = client(&mut server, &mut objects);

    // Nest `NV01_EVENT` (`0x05`, `any_parent: true`, 24-byte required params) down to
    // `MAX_RESOURCE_DEPTH` (depth 1..=8).
    let mut handles = Vec::new();
    let mut parent = client;
    let mut params = [0u8; 24];
    for depth in 1..=MAX_RESOURCE_DEPTH {
        let mut req = Alloc {
            root: client,
            parent,
            new: 0x5000 + u32::from(depth),
            class: 0x05,
            flags: 0,
        };
        assert_eq!(
            server.alloc(&CALLER, &mut req, true, &mut params, &mut objects),
            status::OK,
            "depth {depth} must be allowed"
        );
        handles.push(req.new);
        parent = req.new;
    }

    // Attempting depth MAX_RESOURCE_DEPTH + 1 must fail with INVALID_OBJECT_PARENT on every
    // insertion path (`alloc`, `dup_resource`, `import_resource`, `alloc_internal_resource`,
    // `insert_gsp_mirror`).
    let mut too_deep = Alloc {
        root: client,
        parent,
        new: 0x5100,
        class: 0x05,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&CALLER, &mut too_deep, true, &mut params, &mut objects),
        status::INVALID_OBJECT_PARENT
    );
    let mut dup_h = 0x5101;
    assert_eq!(
        server.dup_resource(&CALLER, client, parent, &mut dup_h, client, handles[0]),
        Err(status::INVALID_OBJECT_PARENT)
    );
    let mut imp_h = 0x5102;
    assert_eq!(
        server.import_resource(&CALLER, client, parent, &mut imp_h, 0x05, 0xa4ecfc, false),
        Err(status::INVALID_OBJECT_PARENT)
    );
    let mut int_h = 0x5103;
    assert_eq!(
        server.alloc_internal_resource(client, parent, &mut int_h, 0x05),
        Err(status::INVALID_OBJECT_PARENT)
    );
    assert_eq!(
        server.insert_gsp_mirror(&CALLER, client, parent, 0x5104, 0x05),
        status::INVALID_OBJECT_PARENT
    );

    // Freeing the client must destroy every descendant strictly before its ancestor, then client,
    // leaving no resources behind.
    let freed = server.free(&CALLER, client, client, &mut objects);
    assert_eq!(freed.status, status::OK);
    assert!(freed.client);
    let mut expected: Vec<u32> = handles.iter().copied().rev().collect();
    expected.push(client);
    assert_eq!(objects.destroyed, expected);
    assert!(
        handles.iter().all(|&h| server.object(client, h).is_none()),
        "all nested handles must be removed on client free"
    );

    // Static invariant: every non-`any_parent` class hierarchy across all compiled-in tables
    // (including any component not reachable from a root descriptor) is acyclic and stays within
    // MAX_RESOURCE_DEPTH < MAX_WALK_DEPTH.
    fn check_table_depth_bounded(table: &[ResourceDescriptor]) -> Result<u8, u32> {
        let mut children: std::collections::BTreeMap<u32, Vec<u32>> =
            std::collections::BTreeMap::new();
        let mut all_nodes: std::collections::BTreeSet<u32> = std::collections::BTreeSet::new();
        for d in table {
            if d.any_parent {
                continue;
            }
            all_nodes.insert(d.internal_class);
            for &p in d.parents {
                all_nodes.insert(p);
                children.entry(p).or_default().push(d.internal_class);
            }
        }
        fn max_depth(
            node: u32,
            children: &std::collections::BTreeMap<u32, Vec<u32>>,
            visiting: &mut Vec<u32>,
            memo: &mut std::collections::BTreeMap<u32, u8>,
        ) -> Result<u8, u32> {
            if visiting.contains(&node) {
                return Err(node);
            }
            if let Some(&cached) = memo.get(&node) {
                return Ok(cached);
            }
            visiting.push(node);
            let mut best = 0u8;
            if let Some(nexts) = children.get(&node) {
                for &ch in nexts {
                    let sub = 1u8.saturating_add(max_depth(ch, children, visiting, memo)?);
                    if sub > best {
                        best = sub;
                    }
                }
            }
            visiting.pop();
            memo.insert(node, best);
            Ok(best)
        }
        let mut visiting = Vec::new();
        let mut memo = std::collections::BTreeMap::new();
        let mut worst = 0u8;
        for &node in &all_nodes {
            let d = max_depth(node, &children, &mut visiting, &mut memo)?;
            if d > worst {
                worst = d;
            }
        }
        Ok(worst)
    }

    // Negative control: a cycle disconnected from all root descriptors must be caught.
    const DISCONNECTED_CYCLE: [ResourceDescriptor; 2] = [
        ResourceDescriptor {
            class: 0xffe0,
            internal_class: 0xffe0,
            parameter_size: 0,
            required: false,
            multi_instance: true,
            any_parent: false,
            flags: 0,
            free_priority: 0,
            required_rights_count: 0,
            parents: &[0xffe1],
            class_info_symbol: "cycle_a",
        },
        ResourceDescriptor {
            class: 0xffe1,
            internal_class: 0xffe1,
            parameter_size: 0,
            required: false,
            multi_instance: true,
            any_parent: false,
            flags: 0,
            free_priority: 0,
            required_rights_count: 0,
            parents: &[0xffe0],
            class_info_symbol: "cycle_b",
        },
    ];
    assert!(
        check_table_depth_bounded(&DISCONNECTED_CYCLE).is_err(),
        "disconnected cycle must be rejected"
    );

    let main_depth = check_table_depth_bounded(&resources::RESOURCES)
        .expect("580 resource table must be acyclic");
    assert!(
        main_depth <= MAX_RESOURCE_DEPTH && MAX_RESOURCE_DEPTH < MAX_WALK_DEPTH,
        "580 resource table depth {main_depth} exceeds bound {MAX_RESOURCE_DEPTH}/{MAX_WALK_DEPTH}"
    );
    for profile in crate::profile::PROFILES {
        let d = check_table_depth_bounded(profile.tables.resources)
            .expect("profile resource table must be acyclic");
        assert!(
            d <= MAX_RESOURCE_DEPTH && MAX_RESOURCE_DEPTH < MAX_WALK_DEPTH,
            "profile {} resource table depth {d} exceeds bound {MAX_RESOURCE_DEPTH}/{MAX_WALK_DEPTH}",
            profile.version
        );
    }
}

#[test]
fn constructor_internal_children_enforce_max_resource_depth() {
    #[derive(Clone, Copy)]
    enum Mode {
        None,
        UnderOuter,
        ChainedUnderParent,
    }
    struct InternalSpawningAlloc {
        mode: Mode,
        spawned: Vec<u32>,
        destroyed: Vec<u32>,
    }
    impl Objects for InternalSpawningAlloc {
        fn construct(
            &mut self,
            object: &ObjectRef,
            _: &'static ResourceDescriptor,
            _: &mut [u8],
            scope: &Scope,
        ) -> NvStatus {
            match self.mode {
                Mode::None => status::OK,
                Mode::UnderOuter => {
                    let Some(child) = (scope.internal)(object.handle, 0x05) else {
                        return status::INSUFFICIENT_RESOURCES;
                    };
                    self.spawned.push(child);
                    status::OK
                }
                Mode::ChainedUnderParent => {
                    let Some(mid) = (scope.internal)(object.parent, 0x05) else {
                        return status::INSUFFICIENT_RESOURCES;
                    };
                    let Some(leaf) = (scope.internal)(mid, 0x05) else {
                        return status::INSUFFICIENT_RESOURCES;
                    };
                    self.spawned.push(mid);
                    self.spawned.push(leaf);
                    status::OK
                }
            }
        }
        fn destruct(&mut self, object: &ObjectRef) {
            self.destroyed.push(object.handle);
        }
        fn control(&mut self, _: &ObjectRef, _: &ControlMethod, _: &mut [u8]) -> NvStatus {
            status::OK
        }
    }

    let mut server: Server<4, 32> = Server::new();
    let mut objects = InternalSpawningAlloc {
        mode: Mode::None,
        spawned: Vec::new(),
        destroyed: Vec::new(),
    };
    let client = client(&mut server, &mut objects);
    let mut params = [0u8; 24];

    // Build a chain of depth 1..=7 (`chain[k]` is at depth `k + 1`).
    let mut chain = Vec::new();
    let mut parent = client;
    for depth in 1..MAX_RESOURCE_DEPTH {
        let mut req = Alloc {
            root: client,
            parent,
            new: 0x6000 + u32::from(depth),
            class: 0x05,
            flags: 0,
        };
        assert_eq!(
            server.alloc(&CALLER, &mut req, true, &mut params, &mut objects),
            status::OK
        );
        chain.push(req.new);
        parent = req.new;
    }
    let depth6 = chain[usize::from(MAX_RESOURCE_DEPTH - 3)];
    let depth7 = chain[usize::from(MAX_RESOURCE_DEPTH - 2)];

    // 1) Internal child under the outer resource:
    //    - outer at depth 8 (parent at depth 7) -> internal child would be depth 9 -> rejected.
    objects.mode = Mode::UnderOuter;
    let mut over_deep_outer = Alloc {
        root: client,
        parent: depth7,
        new: 0x6100,
        class: 0x05,
        flags: 0,
    };
    assert_eq!(
        server.alloc(
            &CALLER,
            &mut over_deep_outer,
            true,
            &mut params,
            &mut objects
        ),
        status::INVALID_OBJECT_PARENT
    );
    assert!(server.object(client, 0x6100).is_none());
    assert!(objects.spawned.is_empty());

    //    - outer at depth 7 (parent at depth 6) -> internal child at depth 8 -> accepted.
    let mut exact_outer = Alloc {
        root: client,
        parent: depth6,
        new: 0x6101,
        class: 0x05,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&CALLER, &mut exact_outer, true, &mut params, &mut objects),
        status::OK
    );
    let outer_child = objects.spawned.pop().expect("internal child created");
    assert!(server.object(client, 0x6101).is_some());
    assert!(server.object(client, outer_child).is_some());

    // 2) Chained internal children (`mid` under `object.parent`, `leaf` under `mid`):
    //    - parent at depth 7 -> `mid` depth 8, `leaf` would be depth 9 -> rejected with nothing
    //      committed (neither outer nor `mid`).
    objects.mode = Mode::ChainedUnderParent;
    let count_before = server.resource_count();
    let mut over_deep_chain = Alloc {
        root: client,
        parent: depth7,
        new: 0x6200,
        class: 0x05,
        flags: 0,
    };
    assert_eq!(
        server.alloc(
            &CALLER,
            &mut over_deep_chain,
            true,
            &mut params,
            &mut objects
        ),
        status::INVALID_OBJECT_PARENT
    );
    assert!(server.object(client, 0x6200).is_none());
    assert_eq!(server.resource_count(), count_before);
    assert!(objects.spawned.is_empty());

    //    - parent at depth 6 -> `mid` depth 7, `leaf` depth 8 -> accepted.
    let mut exact_chain = Alloc {
        root: client,
        parent: depth6,
        new: 0x6201,
        class: 0x05,
        flags: 0,
    };
    assert_eq!(
        server.alloc(&CALLER, &mut exact_chain, true, &mut params, &mut objects),
        status::OK
    );
    assert_eq!(objects.spawned.len(), 2);
    let mid = objects.spawned[0];
    let leaf = objects.spawned[1];
    assert!(server.object(client, 0x6201).is_some());
    assert!(server.object(client, mid).is_some());
    assert!(server.object(client, leaf).is_some());

    // Client teardown destroys every internal descendant strictly before its ancestor.
    let freed = server.free(&CALLER, client, client, &mut objects);
    assert_eq!(freed.status, status::OK);
    let pos = |h: u32| {
        objects
            .destroyed
            .iter()
            .position(|&x| x == h)
            .expect("handle destroyed")
    };
    assert!(pos(outer_child) < pos(0x6101));
    assert!(pos(0x6101) < pos(depth6));
    assert!(pos(leaf) < pos(mid));
    assert!(pos(mid) < pos(depth6));
    assert!(pos(depth7) < pos(depth6));
    assert!(pos(depth6) < pos(client));
}
