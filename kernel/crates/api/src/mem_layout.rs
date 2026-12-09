// @feature: FP-0.2.内核内存治理 进程内存布局剖析(内存采样点归因日志) | @ci: rust-test
//! 进程内存布局剖析：把「已提交」按地址空间类别拆成「常驻 / 不常驻」两列。
//!
//! 内存采样点只看总量（commit / 工作集）时答不出「commit 比工作集多在哪」：
//! 2026-12-09 装机实测，内核启动 5 分钟堆 arena 已提交 330MB，其中 177MB
//! 已提交但不常驻、逐页读出全为零。差额落在哪一类地址、有多大，必须按类分列
//! 才能继续归因（分配器留存的空页 vs 活对象的未写容量）。
//!
//! 只读：`VirtualQuery` 遍历本进程地址空间，`K32QueryWorkingSet` 取常驻页全集；
//! 不写任何内存、不改页状态。非 Windows 平台 [`capture`] 恒 None（缺数不判）。

/// 一类地址空间的已提交 / 常驻字节数。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, serde::Serialize)]
pub struct CommittedClass {
    pub committed: u64,
    pub resident: u64,
}

impl CommittedClass {
    /// 已提交但不常驻的字节数。
    pub fn empty(&self) -> u64 {
        self.committed.saturating_sub(self.resident)
    }

    fn add_region(&mut self, committed: u64, resident: u64) {
        self.committed += committed;
        self.resident += resident;
    }
}

/// 进程内存布局快照（字节）。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, serde::Serialize)]
pub struct LayoutSnapshot {
    /// 堆 arena：预留 ≥ [`HEAP_ARENA_MIN_RESERVE`] 的私有分配（按分配基址归并）
    pub heap: CommittedClass,
    /// 映像（exe / dll）
    pub image: CommittedClass,
    /// 文件映射
    pub mapped: CommittedClass,
    /// 线程栈（预留 1–4MiB 的私有分配）
    pub stacks: CommittedClass,
    /// 其余私有
    pub other: CommittedClass,
}

/// 堆 arena 判定下限（mimalloc arena 起步预留 128MiB；线程栈与普通私有块远低于此）。
pub(crate) const HEAP_ARENA_MIN_RESERVE: u64 = 32 * 1024 * 1024;
const STACK_MIN_RESERVE: u64 = 1024 * 1024;
const STACK_MAX_RESERVE: u64 = 4 * 1024 * 1024;

/// 地址空间区段（`VirtualQuery` 粒度）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Region {
    pub alloc_base: u64,
    pub size: u64,
    pub kind: RegionKind,
    pub committed: bool,
    /// 本区段内的常驻字节数（仅 `committed` 区段有意义）
    pub resident: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum RegionKind {
    Private,
    Image,
    Mapped,
}

/// 把区段列表归并成布局快照：私有区段先按分配基址归并出整块预留量，再按预留量
/// 归类（已提交量为零的纯预留不计入任何类）；映像 / 映射直接累加。
pub(crate) fn classify(regions: &[Region]) -> LayoutSnapshot {
    use std::collections::HashMap;
    // 分配基址 → (预留总量, 已提交, 常驻)
    let mut private: HashMap<u64, (u64, u64, u64)> = HashMap::new();
    let mut snapshot = LayoutSnapshot::default();
    for region in regions {
        match region.kind {
            RegionKind::Private => {
                let entry = private.entry(region.alloc_base).or_insert((0, 0, 0));
                entry.0 += region.size;
                if region.committed {
                    entry.1 += region.size;
                    entry.2 += region.resident;
                }
            }
            RegionKind::Image => {
                if region.committed {
                    snapshot.image.add_region(region.size, region.resident);
                }
            }
            RegionKind::Mapped => {
                if region.committed {
                    snapshot.mapped.add_region(region.size, region.resident);
                }
            }
        }
    }
    for (reserved, committed, resident) in private.into_values() {
        if committed == 0 {
            continue;
        }
        let target = if reserved >= HEAP_ARENA_MIN_RESERVE {
            &mut snapshot.heap
        } else if (STACK_MIN_RESERVE..=STACK_MAX_RESERVE).contains(&reserved) {
            &mut snapshot.stacks
        } else {
            &mut snapshot.other
        };
        target.add_region(committed, resident);
    }
    snapshot
}

/// 采集当前进程的内存布局快照。非 Windows 平台恒 None。
#[cfg(not(windows))]
pub fn capture() -> Option<LayoutSnapshot> {
    None
}

/// Windows x64 页大小恒 4KiB；工作集条目低 12 位是标志位。
#[cfg(windows)]
const PAGE_BYTES: usize = 4096;
#[cfg(windows)]
const WS_ENTRY_ADDRESS_MASK: usize = 0x0000_FFFF_FFFF_F000;

#[cfg(windows)]
pub fn capture() -> Option<LayoutSnapshot> {
    use std::mem::size_of;
    use windows_sys::Win32::System::Memory::{
        VirtualQuery, MEMORY_BASIC_INFORMATION, MEM_COMMIT, MEM_IMAGE, MEM_MAPPED, MEM_PRIVATE,
        MEM_RESERVE,
    };

    let resident = resident_pages()?;
    let mut regions = Vec::new();
    let mut addr = 0usize;
    loop {
        let mut mbi: MEMORY_BASIC_INFORMATION = unsafe { std::mem::zeroed() };
        // SAFETY: 出参指针有效、长度按结构尺寸传入；地址越过最高区段时返回 0。
        let queried = unsafe {
            VirtualQuery(
                addr as *const core::ffi::c_void,
                &mut mbi,
                size_of::<MEMORY_BASIC_INFORMATION>(),
            )
        };
        if queried == 0 || mbi.RegionSize == 0 {
            break;
        }
        let base = mbi.BaseAddress as usize;
        let size = mbi.RegionSize;
        let kind = match mbi.Type {
            MEM_PRIVATE => Some(RegionKind::Private),
            MEM_IMAGE => Some(RegionKind::Image),
            MEM_MAPPED => Some(RegionKind::Mapped),
            _ => None,
        };
        let committed = mbi.State == MEM_COMMIT;
        // 私有分配的预留量要整块统计，纯预留区段也要入表（committed=false）。
        let wanted = committed || (mbi.State == MEM_RESERVE && kind == Some(RegionKind::Private));
        if let (Some(kind), true) = (kind, wanted) {
            let resident_bytes = if committed {
                (base..base + size)
                    .step_by(PAGE_BYTES)
                    .filter(|page| resident.contains(&((*page & WS_ENTRY_ADDRESS_MASK) as u64)))
                    .count() as u64
                    * PAGE_BYTES as u64
            } else {
                0
            };
            regions.push(Region {
                alloc_base: mbi.AllocationBase as usize as u64,
                size: size as u64,
                kind,
                committed,
                resident: resident_bytes,
            });
        }
        addr = base + size;
    }
    Some(classify(&regions))
}

/// 常驻页全集（页起始地址）。缓冲区按当前工作集页数加余量起步，条目不足时翻倍重试。
#[cfg(windows)]
fn resident_pages() -> Option<std::collections::HashSet<u64>> {
    use std::mem::size_of;
    use windows_sys::Win32::System::ProcessStatus::{
        K32GetProcessMemoryInfo, K32QueryWorkingSet, PROCESS_MEMORY_COUNTERS,
    };
    use windows_sys::Win32::System::Threading::GetCurrentProcess;

    const WS_ENTRY_BYTES: usize = size_of::<usize>();
    /// 缓冲区条目余量（首条目是计数；采样期间工作集可继续增长）。
    const WS_ENTRY_MARGIN: usize = 4096;

    let process = unsafe { GetCurrentProcess() };
    let mut counters: PROCESS_MEMORY_COUNTERS = unsafe { std::mem::zeroed() };
    counters.cb = size_of::<PROCESS_MEMORY_COUNTERS>() as u32;
    // SAFETY: 句柄为当前进程伪句柄，出参指针有效、cb 按结构尺寸填；失败返回 0。
    let ok = unsafe { K32GetProcessMemoryInfo(process, &mut counters, counters.cb) } != 0;
    ok.then(|| {
        let initial_slots = counters.WorkingSetSize / PAGE_BYTES + WS_ENTRY_MARGIN;
        query_working_set_entries(initial_slots, |buffer| {
            // SAFETY: 缓冲区有效、长度按字节传入；条目不足时返回 0（ERROR_BAD_LENGTH）。
            unsafe {
                K32QueryWorkingSet(
                    process,
                    buffer.as_mut_ptr().cast(),
                    (buffer.len() * WS_ENTRY_BYTES) as u32,
                ) != 0
            }
        })
    })
    .flatten()
}

/// 工作集查询翻倍重试壳（纯逻辑，单测注入查询闭包覆盖翻倍与耗尽分支）。
#[cfg(windows)]
fn query_working_set_entries(
    initial_slots: usize,
    mut query: impl FnMut(&mut [usize]) -> bool,
) -> Option<std::collections::HashSet<u64>> {
    let mut slots = initial_slots.max(2);
    for _ in 0..4 {
        let mut buffer = vec![0usize; slots];
        if query(&mut buffer) {
            let count = buffer[0].min(buffer.len() - 1);
            return Some(
                buffer[1..=count]
                    .iter()
                    .map(|entry| (entry & WS_ENTRY_ADDRESS_MASK) as u64)
                    .collect(),
            );
        }
        slots = slots.saturating_mul(2);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    const MIB: u64 = 1024 * 1024;

    fn private(alloc_base: u64, size: u64, committed: bool, resident: u64) -> Region {
        Region {
            alloc_base,
            size,
            kind: RegionKind::Private,
            committed,
            resident,
        }
    }

    fn other(kind: RegionKind, size: u64, resident: u64) -> Region {
        Region {
            alloc_base: 0x1000_0000,
            size,
            kind,
            committed: true,
            resident,
        }
    }

    #[test]
    fn classify_splits_commit_by_address_class() {
        let regions = [
            // 堆 arena：同一分配基址下纯预留段 + 已提交段，预留量合并后才够判 arena
            private(0x1_0000_0000, 64 * MIB, false, 0),
            private(0x1_0000_0000, 8 * MIB, true, 3 * MIB),
            // 线程栈：2MiB 预留，一半已提交
            private(0x2_0000_0000, MIB, true, MIB / 2),
            private(0x2_0000_0000, MIB, false, 0),
            // 普通私有块
            private(0x3_0000_0000, 512 * 1024, true, 256 * 1024),
            other(RegionKind::Image, 2 * MIB, MIB),
            other(RegionKind::Mapped, MIB, 0),
        ];
        let snapshot = classify(&regions);
        assert_eq!(
            snapshot.heap,
            CommittedClass {
                committed: 8 * MIB,
                resident: 3 * MIB
            }
        );
        assert_eq!(snapshot.stacks.committed, MIB);
        assert_eq!(snapshot.stacks.resident, MIB / 2);
        assert_eq!(snapshot.other.committed, 512 * 1024);
        assert_eq!(snapshot.other.resident, 256 * 1024);
        assert_eq!(snapshot.image.committed, 2 * MIB);
        assert_eq!(snapshot.mapped.resident, 0);
        assert_eq!(snapshot.heap.empty(), 5 * MIB);
    }

    #[test]
    fn classify_ignores_pure_reservations_and_empty_input() {
        // 大块纯预留（如 4GiB 保留区）没有已提交量，不得被算成堆 arena。
        let reserved_only = classify(&[private(0x1_0000_0000, 4096 * MIB, false, 0)]);
        assert_eq!(reserved_only, LayoutSnapshot::default());
        assert_eq!(classify(&[]), LayoutSnapshot::default());
    }

    #[test]
    fn classify_keeps_small_allocations_out_of_stack_class() {
        // 8MiB 私有块：既不是 arena 也不是线程栈，落「其余私有」。
        let snapshot = classify(&[private(0x4_0000_0000, 8 * MIB, true, MIB)]);
        assert_eq!(snapshot.heap, CommittedClass::default());
        assert_eq!(snapshot.stacks, CommittedClass::default());
        assert_eq!(snapshot.other.committed, 8 * MIB);
    }

    #[cfg(windows)]
    #[test]
    fn capture_reports_this_process_with_resident_not_exceeding_committed() {
        let snapshot = capture().expect("Windows 采样应可用");
        let total_committed = snapshot.heap.committed
            + snapshot.image.committed
            + snapshot.mapped.committed
            + snapshot.stacks.committed
            + snapshot.other.committed;
        assert!(total_committed > 0, "运行中的测试进程必有已提交内存");
        for class in [
            snapshot.heap,
            snapshot.image,
            snapshot.mapped,
            snapshot.stacks,
            snapshot.other,
        ] {
            assert!(class.resident <= class.committed, "{class:?}");
        }
    }

    #[cfg(windows)]
    #[test]
    fn query_working_set_doubles_on_short_buffer_and_stops_after_retries() {
        let mut seen_lens = Vec::new();
        let pages = query_working_set_entries(4, |buf| {
            seen_lens.push(buf.len());
            if buf.len() < 8 {
                return false;
            }
            buf[0] = 2;
            buf[1] = 0x1000_0000 | 0x3F;
            buf[2] = 0x2000_0000 | 0x05;
            true
        })
        .expect("翻倍后应成功");
        assert_eq!(seen_lens, vec![4, 8]);
        assert!(pages.contains(&0x1000_0000) && pages.contains(&0x2000_0000));
        assert_eq!(pages.len(), 2);

        let mut attempts = 0;
        let exhausted = query_working_set_entries(4, |_| {
            attempts += 1;
            false
        });
        assert!(exhausted.is_none());
        assert_eq!(attempts, 4);
    }
}
