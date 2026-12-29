use super::*;
#[rustfmt::skip]mod oracle_vectors { include!("oracle_vectors.rs"); }
#[test]
fn actual_c_differential() {
    let mut mapped = [false; 5];
    let mut unmapped = [false; 5];
    for &(arch, ap, prot, flags, address, expected) in oracle_vectors::VECTORS {
        let a = [
            Architecture::Maxwell,
            Architecture::Pascal,
            Architecture::Volta,
            Architecture::Turing,
            Architecture::Hopper,
        ][arch as usize];
        if ap == 255 {
            assert_eq!(unmapped_pte(a, address), Ok(expected));
            unmapped[arch as usize] = true;
            continue;
        }
        let p = Pte {
            address,
            aperture: match ap {
                0 => Aperture::Video,
                1 => Aperture::SystemCoherent,
                10 => Aperture::SystemNonCoherent,
                _ => Aperture::Peer(ap - 2),
            },
            protection: match prot {
                1 => Protection::ReadOnly,
                2 => Protection::ReadWrite,
                _ => Protection::ReadWriteAtomic,
            },
            cached: flags & 1 != 0,
            access_counters_disabled: flags & 2 != 0,
        };
        assert_eq!(encode_pte(a, p, K4), Ok(expected), "{a:?} {p:?}");
        let decoded = decode_pte(a, expected, K4).unwrap();
        assert_eq!(encode_pte(a, decoded, K4), Ok(expected));
        mapped[arch as usize] = true;
    }
    assert_eq!(mapped, [true; 5], "missing mapped PTE architecture");
    assert_eq!(unmapped, [true; 5], "missing unmapped PTE architecture");
}
#[test]
fn invalid_bits_alignment_width() {
    let p = Pte {
        address: 0x12345000,
        aperture: Aperture::Video,
        protection: Protection::ReadWrite,
        cached: true,
        access_counters_disabled: false,
    };
    assert_eq!(
        encode_pte(Architecture::Volta, Pte { address: 1, ..p }, K4),
        Err(Error::Alignment)
    );
    assert_eq!(
        encode_pte(
            Architecture::Volta,
            Pte {
                address: 1 << 47,
                ..p
            },
            K4
        ),
        Err(Error::AddressWidth)
    );
    assert_eq!(
        encode_pte(
            Architecture::Volta,
            Pte {
                aperture: Aperture::Peer(8),
                ..p
            },
            K4
        ),
        Err(Error::InvalidAperture)
    );
    let b = encode_pte(Architecture::Volta, p, K4).unwrap();
    for bit in [4, 5, 54, 55, 56, 60, 63] {
        assert!(decode_pte(Architecture::Volta, b | (1 << bit), K4).is_err());
    }
    assert_eq!(
        decode_pte(Architecture::Volta, 0, K4),
        Err(Error::NotMapped)
    );
}
struct Writer {
    v: [u64; 3],
    fail: usize,
    count: usize,
}
impl LeafWriter for Writer {
    fn replace(&mut self, va: u64, old: u64, new: u64) -> Result<(), Error> {
        self.count += 1;
        if self.count == self.fail {
            return Err(Error::TableRead);
        }
        let i = (va / K4) as usize;
        if self.v[i] != old {
            return Err(Error::Conflict);
        }
        self.v[i] = new;
        Ok(())
    }
}
#[test]
fn plan_and_rollback() {
    let p = Pte {
        address: 0x100000,
        aperture: Aperture::SystemCoherent,
        protection: Protection::ReadWrite,
        cached: true,
        access_counters_disabled: false,
    };
    let mut plan = [PageWrite {
        va: 0,
        old: 0,
        new: 0,
    }; 3];
    plan_leaf_update(Architecture::Volta, &[0; 3], 0, 0, K4, Some(p), &mut plan).unwrap();
    let mut w = Writer {
        v: [0; 3],
        fail: 3,
        count: 0,
    };
    assert_eq!(apply_plan(&mut w, &plan), Err(Error::TableRead));
    assert_eq!(w.v, [0; 3]);
    let mut w = Writer {
        v: [0; 3],
        fail: 99,
        count: 0,
    };
    apply_plan(&mut w, &plan).unwrap();
    assert_eq!(w.v[2], plan[2].new);
    assert_eq!(
        plan_leaf_update(Architecture::Volta, &w.v, 0, 0, K4, Some(p), &mut plan),
        Err(Error::Conflict)
    );
    plan_leaf_update(Architecture::Volta, &w.v, 0, 0, K4, None, &mut plan).unwrap();
    apply_plan(&mut w, &plan).unwrap();
    assert_eq!(w.v, [0; 3]);
}
struct Tables {
    pte: u64,
}
impl PageTableReader for Tables {
    fn read_entry(&self, t: u64, i: usize) -> Result<u64, Error> {
        match t {
            0x1000 => {
                assert_eq!(i, 0);
                encode_volta_pde(0x2000, Aperture::SystemCoherent, 0, false)
            }
            0x2000 => encode_volta_pde(0x3000, Aperture::SystemCoherent, 1, false),
            0x3000 => encode_volta_pde(0x4000, Aperture::SystemCoherent, 2, true),
            0x4000 => {
                assert!(i <= 1);
                Ok(encode_volta_dual(None, Some((0x5000, Aperture::SystemCoherent)))?[i])
            }
            0x5000 => Ok(self.pte),
            _ => Err(Error::TableRead),
        }
    }
}
#[test]
fn volta_software_walk() {
    let p = Pte {
        address: 0x800000,
        aperture: Aperture::Video,
        protection: Protection::ReadWriteAtomic,
        cached: false,
        access_counters_disabled: false,
    };
    let t = Tables {
        pte: encode_pte(Architecture::Volta, p, K4).unwrap(),
    };
    assert_eq!(walk_volta(&t, 0x1000, 0x123, K4).unwrap().address, 0x800123);
    assert_eq!(
        walk_volta(&Tables { pte: 0 }, 0x1000, 0, K4),
        Err(Error::NotMapped)
    );
}

#[rustfmt::skip]mod pde_oracle { include!("pde_oracle_vectors.rs"); }
#[test]
fn volta_pde_actual_c() {
    for &(kind, ap, depth, ats, expected) in pde_oracle::PDE_VECTORS {
        let aperture = if ap == 0 {
            Aperture::Video
        } else {
            Aperture::SystemCoherent
        };
        let got = match kind {
            0 => encode_volta_pde(0x12345000, aperture, depth, ats != 0).unwrap(),
            1 => encode_volta_dual(Some((0x12345000, aperture)), None).unwrap()[0],
            _ => encode_volta_dual(None, Some((0x12345000, aperture))).unwrap()[1],
        };
        assert_eq!(got, expected);
    }
}
#[test]
fn inherited_encoders() {
    let p = Pte {
        address: 0x12345000,
        aperture: Aperture::Peer(7),
        protection: Protection::ReadWriteAtomic,
        cached: true,
        access_counters_disabled: false,
    };
    assert_eq!(
        encode_pte(Architecture::Ampere, p, K4),
        encode_pte(Architecture::Turing, p, K4)
    );
    assert_eq!(
        encode_pte(Architecture::Blackwell, p, K4),
        encode_pte(Architecture::Hopper, p, K4)
    );
    assert_eq!(
        encode_pte(Architecture::BlackwellIntegrated, p, K4),
        encode_pte(Architecture::Hopper, p, K4)
    );
    assert!(Architecture::Blackwell
        .capability()
        .page_sizes
        .contains(&G256));
    assert!(!Architecture::BlackwellIntegrated
        .capability()
        .page_sizes
        .contains(&G256));
}

#[test]
fn volta_integrated_sysmem_coherent_and_non_coherent_ptes() {
    let cap = Architecture::VoltaIntegrated.capability();
    assert_eq!(cap.va_bits, 49);
    assert_eq!(cap.page_sizes, &[K4, K64, M2]);
    assert_eq!(cap.format, 2);

    // Both SystemCoherent (ap=2) and SystemNonCoherent (ap=3) must encode/decode
    // cleanly up to the 40-bit SMMU/PA ceiling across 4K, 64K, and 2M pages.
    for page in [K4, K64, M2] {
        let addr = ((1u64 << 40) - page) & !(page - 1);
        for aperture in [Aperture::SystemCoherent, Aperture::SystemNonCoherent] {
            for (protection, cached) in [
                (Protection::ReadOnly, false),
                (Protection::ReadWrite, true),
                (Protection::ReadWriteAtomic, true),
            ] {
                let pte = Pte {
                    address: addr,
                    aperture,
                    protection,
                    cached,
                    access_counters_disabled: false,
                };
                let raw = encode_pte(Architecture::VoltaIntegrated, pte, page).unwrap();
                let expected_ap = match aperture {
                    Aperture::SystemCoherent => 2,
                    Aperture::SystemNonCoherent => 3,
                    _ => unreachable!(),
                };
                assert_eq!((raw >> 1) & 3, expected_ap);
                assert_eq!(raw & 1, 1);
                assert_eq!(
                    decode_pte(Architecture::VoltaIntegrated, raw, page).unwrap(),
                    pte
                );
            }
        }
        // Above 40-bit SMMU/physical width must fail AddressWidth.
        assert_eq!(
            encode_pte(
                Architecture::VoltaIntegrated,
                Pte {
                    address: 1u64 << 40,
                    aperture: Aperture::SystemNonCoherent,
                    protection: Protection::ReadWrite,
                    cached: false,
                    access_counters_disabled: false,
                },
                page,
            ),
            Err(Error::AddressWidth)
        );
    }

    // Discrete Volta must continue rejecting SystemNonCoherent and >47b Video.
    let sys_ncoh = Pte {
        address: 0x80_0000_0000,
        aperture: Aperture::SystemNonCoherent,
        protection: Protection::ReadWrite,
        cached: false,
        access_counters_disabled: false,
    };
    assert_eq!(
        encode_pte(Architecture::Volta, sys_ncoh, K4),
        Err(Error::UnsupportedFlags)
    );
    assert_eq!(
        encode_pte(
            Architecture::VoltaIntegrated,
            Pte {
                access_counters_disabled: true,
                ..sys_ncoh
            },
            K4,
        ),
        Err(Error::UnsupportedFlags)
    );
    assert_eq!(
        encode_pte(Architecture::VoltaIntegrated, sys_ncoh, M512),
        Err(Error::UnsupportedPage)
    );
    for bad_ap in [Aperture::Video, Aperture::Peer(0)] {
        assert_eq!(
            encode_pte(
                Architecture::VoltaIntegrated,
                Pte {
                    aperture: bad_ap,
                    ..sys_ncoh
                },
                K4,
            ),
            Err(Error::InvalidAperture)
        );
    }
}
#[test]
fn level_geometry_reconstructs_the_virtual_address() {
    // Root, two 9-bit levels, one 8-bit level, and the 9-bit leaf index
    // concatenate back into bits 12..49 of the address.
    for va in [
        0u64,
        0x0000_1234_5678_9000,
        0x0000_7fff_ffff_f000,
        0x0000_8000_0000_0000,
        (1u64 << 48) | 0x0000_0123_4567_8000,
    ] {
        let mut joined = 0u64;
        for (level, width) in LEVEL_WIDTHS.into_iter().enumerate() {
            let index = level_index(va, level);
            assert!(index < (1u64 << width));
            assert_eq!(
                level_entry_offset(va, level),
                index * if level == 3 { 16 } else { 8 } + if level == 3 { 8 } else { 0 }
            );
            if level == 3 {
                assert_eq!(level_entry_offset(va, level) % 16, 8);
            }
            joined = (joined << width) | index;
        }
        assert_eq!(level_entry_offset(va, 0) % 8, 0);
        assert_eq!(level_entry_offset(va, 1) % 8, 0);
        assert_eq!(level_entry_offset(va, 2) % 8, 0);
        assert_eq!(leaf_entry_offset(va), ((va >> 12) & 0x1ff) * 8);
        assert!(leaf_entry_offset(va) < 4096);
        joined = (joined << 9) | ((va >> 12) & 0x1ff);
        assert_eq!(joined, (va >> 12) & ((1u64 << 37) - 1));
    }
}

#[test]
fn level_geometry_known_vector() {
    let va = 0x0000_1234_5678_9000;
    assert_eq!(level_index(va, 0), 0);
    assert_eq!(level_index(va, 1), 0x48);
    assert_eq!(level_index(va, 2), 0x1a2);
    assert_eq!(level_index(va, 3), 0xb3);
    assert_eq!(level_entry_offset(va, 0), 0x000);
    assert_eq!(level_entry_offset(va, 1), 0x240);
    assert_eq!(level_entry_offset(va, 2), 0xd10);
    // Level 3 selects the odd half of the dual entry.
    assert_eq!(level_entry_offset(va, 3), 0xb38);
    assert_eq!(leaf_entry_offset(va), 0xc48);
}
