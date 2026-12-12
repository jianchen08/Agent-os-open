// @feature: FP-0.2.内核内存治理 大块分配普查(内存采样点归因日志) | @ci: rust-test
//! 大块分配普查：在途大块（≥ [`MIN_TRACKED_BYTES`]）的字节数、尺寸分布与调用点。
//!
//! 内存采样点只有分配器总量口径。mimalloc 的活字节（`malloc_*.current`）按线程堆
//! 合并，跨线程释放的块只加不减——2026-12-08 装机快照活字节 590MB 反而大于已提交
//! 499MB（漂移 91MB），答不出「提交面里有多少是活对象」。本模块在全局分配器出口
//! 直接记账：每块大分配登记「指针指纹 → 字节 / 调用点 / 是否零初始化」，释放时
//! 销账，在途字节与分配器统计无关。
//!
//! 回答的问题：堆 arena 里「已提交不常驻、逐页读出全零」的页（装机实测约占一半）
//! 是活对象的未写容量，还是分配器留存的空页——在途大块字节接近 arena 已提交量
//! 即前者（按调用点追责）；远小于即后者（查 mimalloc 页普查与归还策略）。
//!
//! 账本全部静态存储、互斥锁内零分配：分配器路径里的再入分配不会重入本锁。
//! 低于下限的分配/释放一次比较即返回。调用点只在 Windows 采集（本映像内返回地址
//! 相对模块基址的 RVA，需同构建 PDB 离线解析）；非 Windows 平台块照常记账，归
//! 「无调用点」。
//!
//! ## 站点表钉顶与 orphan 可见性（2026-12-11 诊断补强，WP-C #11 / KE-5 a3）
//!
//! 站点表满后不再永久放弃归因：新站入表时钉住在途字节最大的 [`PINNED_SITES`]
//! 个站，从其余站里挤在途字节最小的一个让位——被挤站的在途块逐块改归「无调用
//! 点」并平移计量（总量与尺寸桶不变）。修前的行为是表满即弃（`overflow_sites`
//! 只增不减，装机 2026-12-09 读数 33 万+），此后一切大块永远查无站点；修后新站
//! 持续获得归因，且在途字节的大头（钉顶站）永不让位。
//! 「无调用点」桶同步进 `site_summary` 榜单（`frames=orphan` 行）——修前它不进
//! 站点展示，桶里有字节而榜单无行，最大的活块反而查无归属（装机 2026-12-09/10
//! 实测 64MB/61MB 两块即此形态）。

use std::alloc::{GlobalAlloc, Layout};
use std::sync::{Mutex, MutexGuard, PoisonError};

/// 计量下限：小于此尺寸的分配/释放不记账。
pub const MIN_TRACKED_BYTES: usize = 64 * 1024;
/// 单块可登记上限（登记元数据字节域 32 位）；超过者只计数不登记。
const MAX_TRACKED_BYTES: usize = u32::MAX as usize;
/// 在途块登记槽数（直接映射：指针指纹定槽，同槽冲突时旧块让位销账）。
const BLOCK_SLOTS: usize = 16_384;
/// 调用点表容量（0 号槽恒为「无调用点」，不计入）。
const SITE_SLOTS: usize = 64;
const MAX_FRAMES: usize = 10;
/// 归因日志展示的在途字节数最高的调用点个数。
const TOP_SITES: usize = 6;
/// 站点表钉位数：表满挤出时，在途字节最大的前 N 站不让位。取值 ≥ [`TOP_SITES`]
/// ——展示榜单（Top 6）里的站不会被挤出，读数窗口内归因稳定。
const PINNED_SITES: usize = 8;
const BUCKETS: usize = 12;
/// 尺寸桶标签：下标 i 覆盖 [64KiB·2^i, 64KiB·2^(i+1))，末桶不封顶。
const BUCKET_LABELS: [&str; BUCKETS] = [
    "64K", "128K", "256K", "512K", "1M", "2M", "4M", "8M", "16M", "32M", "64M", "128M+",
];

/// 调用点指纹：本映像内返回地址序列（RVA）及其有效长度。
type SiteKey = ([u32; MAX_FRAMES], usize);

/// 在途块登记槽：指针指纹 → 登记元数据（[`pack`]）；指纹 0 = 空槽。
#[derive(Clone, Copy)]
struct BlockSlot {
    tag: u64,
    meta: u64,
}

/// 一个调用点：帧指纹 + 在途/累计计量。
#[derive(Clone, Copy)]
struct Site {
    frames: [u32; MAX_FRAMES],
    frame_len: usize,
    live_bytes: u64,
    live_blocks: u64,
    allocs: u64,
}

const EMPTY_SITE: Site = Site {
    frames: [0; MAX_FRAMES],
    frame_len: 0,
    live_bytes: 0,
    live_blocks: 0,
    allocs: 0,
};

/// 普查账本。
pub struct Census {
    slots: [BlockSlot; BLOCK_SLOTS],
    sites: [Site; SITE_SLOTS + 1],
    live_bytes: u64,
    live_zeroed_bytes: u64,
    live_blocks: u64,
    bucket_bytes: [u64; BUCKETS],
    bucket_blocks: [u64; BUCKETS],
    /// 同槽冲突时被挤出登记表的在途块数（已按释放销账，不再计在途）。
    orphaned_blocks: u64,
    untracked_allocs: u64,
    overflow_sites: u64,
}

/// 账本快照（内存采样点归因日志消费）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TrackerSnapshot {
    /// 在途大块字节 / 其中零初始化分配的字节 / 在途块数。
    pub live_bytes: u64,
    pub live_zeroed_bytes: u64,
    pub live_blocks: u64,
    /// 被挤出登记表的累计块数、超上限未登记次数、调用点表溢出次数。
    pub orphaned_blocks: u64,
    pub untracked_allocs: u64,
    pub overflow_sites: u64,
    /// 非空尺寸桶：「<下限标签>:<MiB>MB/<块数>」逗号分隔。
    pub bucket_summary: String,
    /// 在途字节最高的调用点：「live=<MiB>MB blocks=<n> allocs=<n> frames=0x..+0x..」竖线分隔。
    pub site_summary: String,
}

impl Census {
    const fn new() -> Self {
        Census {
            slots: [BlockSlot { tag: 0, meta: 0 }; BLOCK_SLOTS],
            sites: [EMPTY_SITE; SITE_SLOTS + 1],
            live_bytes: 0,
            live_zeroed_bytes: 0,
            live_blocks: 0,
            bucket_bytes: [0; BUCKETS],
            bucket_blocks: [0; BUCKETS],
            orphaned_blocks: 0,
            untracked_allocs: 0,
            overflow_sites: 0,
        }
    }

    /// 登记一次大块分配：低于下限不计，超过上限只计数。
    fn on_alloc(&mut self, ptr: usize, size: usize, zeroed: bool, site: Option<SiteKey>) {
        if size < MIN_TRACKED_BYTES {
            return;
        }
        if size > MAX_TRACKED_BYTES {
            self.untracked_allocs += 1;
            return;
        }
        let site = match site {
            Some((frames, len)) => self.intern(&frames[..len]),
            None => 0,
        };
        self.sites[site].allocs += 1;
        let tag = tag_of(ptr);
        let index = slot_index(tag);
        // 同槽冲突：旧块让位，按已释放销账——其后真释放时指纹对不上，自然空操作。
        if self.slots[index].tag != 0 {
            let evicted = self.slots[index].meta;
            self.apply(evicted, false);
            self.orphaned_blocks += 1;
        }
        let meta = pack(size, site, zeroed);
        self.slots[index] = BlockSlot { tag, meta };
        self.apply(meta, true);
    }

    /// 销账一次大块释放：指纹对不上（未登记 / 已被挤出）即空操作。
    fn on_dealloc(&mut self, ptr: usize) {
        let tag = tag_of(ptr);
        let index = slot_index(tag);
        if self.slots[index].tag == tag {
            let meta = self.slots[index].meta;
            self.slots[index] = BlockSlot { tag: 0, meta: 0 };
            self.apply(meta, false);
        }
    }

    /// 调用点指纹入表：已有即复用，空槽即占用；表满挤出一个可让位站（钉住
    /// 最大 N 站，被挤站在途块改归 0 号），挤不出才回落「无调用点」并计数。
    fn intern(&mut self, frames: &[u32]) -> usize {
        let known = self.sites[1..].iter().position(|site| {
            site.frame_len == frames.len() && site.frames[..frames.len()] == *frames
        });
        if let Some(i) = known {
            return i + 1;
        }
        let free = self.sites[1..].iter().position(|site| site.frame_len == 0);
        if let Some(i) = free {
            let site = &mut self.sites[i + 1];
            site.frames[..frames.len()].copy_from_slice(frames);
            site.frame_len = frames.len();
            return i + 1;
        }
        match self.evictable_site() {
            Some(victim) => {
                self.orphan_site_blocks(victim);
                let site = &mut self.sites[victim];
                site.frames[..frames.len()].copy_from_slice(frames);
                site.frame_len = frames.len();
                site.live_bytes = 0;
                site.live_blocks = 0;
                site.allocs = 0;
                victim
            }
            None => {
                self.overflow_sites += 1;
                0
            }
        }
    }

    /// 可让位站（表满时的新站落点）：按在途字节降序钉住前 [`PINNED_SITES`] 站，
    /// 取其余站在途字节最小者（等量按表内下标升序稳定，输出确定）。恒有解
    /// （表容量 [`SITE_SLOTS`] > 钉位数）；`None` 仅为常量误配防御。
    ///
    /// 零分配契约：栈上定长数组排序，禁止堆分配（分配器路径锁内禁再入分配）。
    fn evictable_site(&self) -> Option<usize> {
        if SITE_SLOTS <= PINNED_SITES {
            return None;
        }
        let mut order = core::array::from_fn::<usize, SITE_SLOTS, _>(|i| i + 1);
        order.sort_by(|&a, &b| {
            self.sites[b]
                .live_bytes
                .cmp(&self.sites[a].live_bytes)
                .then(a.cmp(&b))
        });
        order.last().copied()
    }

    /// 把被挤站的全部在途块改归 0 号（无调用点）：逐块改写登记元数据的站点域，
    /// 字节/块数从被挤站平移到 0 号站，总量与尺寸桶不变。
    fn orphan_site_blocks(&mut self, victim: usize) {
        for slot in self.slots.iter_mut() {
            if slot.tag == 0 {
                continue;
            }
            let (size, site, zeroed) = unpack(slot.meta);
            if site != victim {
                continue;
            }
            slot.meta = pack(size, 0, zeroed);
            let size = size as u64;
            let victim_site = &mut self.sites[victim];
            victim_site.live_bytes = victim_site.live_bytes.saturating_sub(size);
            victim_site.live_blocks = victim_site.live_blocks.saturating_sub(1);
            self.sites[0].live_bytes += size;
            self.sites[0].live_blocks += 1;
        }
    }

    /// 把一块的登记 / 销账计入总量、尺寸桶与调用点。销账饱和于 0。
    fn apply(&mut self, meta: u64, add: bool) {
        let (size, site, zeroed) = unpack(meta);
        let bucket = bucket_of(size);
        let size = size as u64;
        let site = &mut self.sites[site];
        if add {
            self.live_bytes += size;
            self.live_blocks += 1;
            self.bucket_bytes[bucket] += size;
            self.bucket_blocks[bucket] += 1;
            if zeroed {
                self.live_zeroed_bytes += size;
            }
            site.live_bytes += size;
            site.live_blocks += 1;
        } else {
            self.live_bytes = self.live_bytes.saturating_sub(size);
            self.live_blocks = self.live_blocks.saturating_sub(1);
            self.bucket_bytes[bucket] = self.bucket_bytes[bucket].saturating_sub(size);
            self.bucket_blocks[bucket] = self.bucket_blocks[bucket].saturating_sub(1);
            if zeroed {
                self.live_zeroed_bytes = self.live_zeroed_bytes.saturating_sub(size);
            }
            site.live_bytes = site.live_bytes.saturating_sub(size);
            site.live_blocks = site.live_blocks.saturating_sub(1);
        }
    }

    /// 当前账本快照。
    pub fn snapshot(&self) -> TrackerSnapshot {
        TrackerSnapshot {
            live_bytes: self.live_bytes,
            live_zeroed_bytes: self.live_zeroed_bytes,
            live_blocks: self.live_blocks,
            orphaned_blocks: self.orphaned_blocks,
            untracked_allocs: self.untracked_allocs,
            overflow_sites: self.overflow_sites,
            bucket_summary: format_buckets(&self.bucket_bytes, &self.bucket_blocks),
            site_summary: format_sites(&self.sites),
        }
    }
}

fn format_buckets(bucket_bytes: &[u64; BUCKETS], bucket_blocks: &[u64; BUCKETS]) -> String {
    bucket_bytes
        .iter()
        .zip(bucket_blocks)
        .zip(BUCKET_LABELS)
        .filter(|((bytes, _), _)| **bytes > 0)
        .map(|((bytes, blocks), label)| format!("{label}:{}MB/{blocks}", mib(*bytes)))
        .collect::<Vec<_>>()
        .join(",")
}

/// 在途字节降序；等量按帧指纹升序（输出确定性）。入参含 0 号站（无调用点桶），
/// 其以 `frames=orphan` 形态进榜——桶里的在途字节必须能被看见（修前榜单无行，
/// 最大的活块查无归属），与实名站点同序竞争 Top 榜。
fn format_sites(sites: &[Site]) -> String {
    let mut ranked: Vec<(usize, &Site)> = sites
        .iter()
        .enumerate()
        .filter(|(_, site)| site.live_bytes > 0)
        .collect();
    ranked.sort_by(|(ia, a), (ib, b)| {
        b.live_bytes
            .cmp(&a.live_bytes)
            .then_with(|| a.frames.cmp(&b.frames))
            .then_with(|| ia.cmp(ib))
    });
    ranked
        .iter()
        .take(TOP_SITES)
        .map(|(idx, site)| {
            let frames = if *idx == 0 {
                "orphan".to_string()
            } else {
                site.frames[..site.frame_len]
                    .iter()
                    .map(|rva| format!("0x{rva:x}"))
                    .collect::<Vec<_>>()
                    .join("+")
            };
            format!(
                "live={}MB blocks={} allocs={} frames={frames}",
                mib(site.live_bytes),
                site.live_blocks,
                site.allocs
            )
        })
        .collect::<Vec<_>>()
        .join(" | ")
}

fn mib(bytes: u64) -> String {
    format!("{:.1}", bytes as f64 / 1_048_576.0)
}

/// 指针指纹（乘法散列；恒非 0——0 保留给空槽）。
fn tag_of(ptr: usize) -> u64 {
    let tag = (ptr as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15);
    if tag == 0 {
        1
    } else {
        tag
    }
}

/// 登记槽下标：取指纹高位（乘法散列高位混合更充分）。
fn slot_index(tag: u64) -> usize {
    (tag >> 32) as usize & (BLOCK_SLOTS - 1)
}

/// 登记元数据：低 32 位字节、次 15 位调用点下标、第 47 位零初始化标记。
fn pack(size: usize, site: usize, zeroed: bool) -> u64 {
    size as u64 | (site as u64) << 32 | (zeroed as u64) << 47
}

fn unpack(meta: u64) -> (usize, usize, bool) {
    (
        (meta & 0xFFFF_FFFF) as usize,
        ((meta >> 32) & 0x7FFF) as usize,
        meta >> 47 & 1 == 1,
    )
}

fn bucket_of(size: usize) -> usize {
    (size.ilog2() as usize).saturating_sub(16).min(BUCKETS - 1)
}

/// 进程级账本。
pub(crate) static TRACKER: Mutex<Census> = Mutex::new(Census::new());

/// 进程级账本的当前快照：锁内只做栈上定长拷贝（零堆分配），释放锁后再格式化摘要。
pub fn snapshot() -> TrackerSnapshot {
    let raw = {
        let census = lock(&TRACKER);
        RawSnapshot {
            sites: census.sites,
            live_bytes: census.live_bytes,
            live_zeroed_bytes: census.live_zeroed_bytes,
            live_blocks: census.live_blocks,
            bucket_bytes: census.bucket_bytes,
            bucket_blocks: census.bucket_blocks,
            orphaned_blocks: census.orphaned_blocks,
            untracked_allocs: census.untracked_allocs,
            overflow_sites: census.overflow_sites,
        }
    };
    raw.format()
}

struct RawSnapshot {
    sites: [Site; SITE_SLOTS + 1],
    live_bytes: u64,
    live_zeroed_bytes: u64,
    live_blocks: u64,
    bucket_bytes: [u64; BUCKETS],
    bucket_blocks: [u64; BUCKETS],
    orphaned_blocks: u64,
    untracked_allocs: u64,
    overflow_sites: u64,
}

impl RawSnapshot {
    fn format(&self) -> TrackerSnapshot {
        TrackerSnapshot {
            live_bytes: self.live_bytes,
            live_zeroed_bytes: self.live_zeroed_bytes,
            live_blocks: self.live_blocks,
            orphaned_blocks: self.orphaned_blocks,
            untracked_allocs: self.untracked_allocs,
            overflow_sites: self.overflow_sites,
            bucket_summary: format_buckets(&self.bucket_bytes, &self.bucket_blocks),
            site_summary: format_sites(&self.sites),
        }
    }
}

/// 全局分配器包装：底层分配器原样转发，≥ [`MIN_TRACKED_BYTES`] 的块在账本登记 / 销账。
///
/// 销账先于底层释放：指针归还分配器前指纹已摘除，地址复用不串账。
pub struct TrackingAllocator<M> {
    inner: M,
    census: &'static Mutex<Census>,
}

impl<M> TrackingAllocator<M> {
    /// 包装底层分配器 `inner`，账记到 `census`。
    pub const fn new(inner: M, census: &'static Mutex<Census>) -> Self {
        TrackingAllocator { inner, census }
    }
}

// SAFETY: 账本由互斥锁保护；底层分配器 `M` 自身满足 GlobalAlloc 的线程安全契约。
unsafe impl<M: GlobalAlloc> GlobalAlloc for TrackingAllocator<M> {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        // SAFETY: 由调用方保证 layout 合法，原样转给底层分配器。
        let ptr = unsafe { self.inner.alloc(layout) };
        if !ptr.is_null() && layout.size() >= MIN_TRACKED_BYTES {
            let site = capture_site();
            lock(self.census).on_alloc(ptr as usize, layout.size(), false, site);
        }
        ptr
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        // SAFETY: 同 alloc。
        let ptr = unsafe { self.inner.alloc_zeroed(layout) };
        if !ptr.is_null() && layout.size() >= MIN_TRACKED_BYTES {
            let site = capture_site();
            lock(self.census).on_alloc(ptr as usize, layout.size(), true, site);
        }
        ptr
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        if layout.size() >= MIN_TRACKED_BYTES {
            lock(self.census).on_dealloc(ptr as usize);
        }
        // SAFETY: 调用方保证指针出自本分配器的同 layout 分配。
        unsafe { self.inner.dealloc(ptr, layout) }
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        // SAFETY: 由调用方保证指针与 layout 匹配、new_size 非零。
        let new_ptr = unsafe { self.inner.realloc(ptr, layout, new_size) };
        if !new_ptr.is_null()
            && (layout.size() >= MIN_TRACKED_BYTES || new_size >= MIN_TRACKED_BYTES)
        {
            let site = (new_size >= MIN_TRACKED_BYTES).then(capture_site).flatten();
            let mut census = lock(self.census);
            if layout.size() >= MIN_TRACKED_BYTES {
                census.on_dealloc(ptr as usize);
            }
            census.on_alloc(new_ptr as usize, new_size, false, site);
        }
        new_ptr
    }
}

// 账本更新不含可失败操作，中毒只可能来自外部终止持有线程——沿账本继续记账。
fn lock(census: &'static Mutex<Census>) -> MutexGuard<'static, Census> {
    census.lock().unwrap_or_else(PoisonError::into_inner)
}

/// 采当前调用点：跳过本函数与账本登记帧，只保留本映像内的返回地址。
#[cfg(windows)]
fn capture_site() -> Option<SiteKey> {
    use windows_sys::Win32::System::Diagnostics::Debug::RtlCaptureStackBackTrace;

    let mut frames = [std::ptr::null_mut::<core::ffi::c_void>(); MAX_FRAMES + 2];
    // SAFETY: 栈帧数组有效、长度按元素数传入；只读当前线程栈，不分配内存。
    let captured = unsafe {
        RtlCaptureStackBackTrace(
            2,
            (MAX_FRAMES + 2) as u32,
            frames.as_mut_ptr(),
            std::ptr::null_mut(),
        )
    } as usize;
    let (base, end) = exe_range()?;
    let mut key: SiteKey = ([0; MAX_FRAMES], 0);
    for rva in frames
        .iter()
        .take(captured)
        .map(|frame| *frame as usize)
        .filter(|addr| (base..end).contains(addr))
        .map(|addr| (addr - base) as u32)
        .take(MAX_FRAMES)
    {
        key.0[key.1] = rva;
        key.1 += 1;
    }
    (key.1 > 0).then_some(key)
}

#[cfg(not(windows))]
fn capture_site() -> Option<SiteKey> {
    None
}

/// 本映像（exe）的地址区间 [基址, 基址 + 映像大小)。
#[cfg(windows)]
fn exe_range() -> Option<(usize, usize)> {
    static RANGE: std::sync::OnceLock<Option<(usize, usize)>> = std::sync::OnceLock::new();
    *RANGE.get_or_init(|| {
        use windows_sys::Win32::Foundation::HMODULE;
        use windows_sys::Win32::System::LibraryLoader::{
            GetModuleHandleExW, GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
            GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
        };
        use windows_sys::Win32::System::ProcessStatus::{K32GetModuleInformation, MODULEINFO};
        use windows_sys::Win32::System::Threading::GetCurrentProcess;

        let mut module: HMODULE = 0;
        // SAFETY: 以本映像内函数地址定位模块（不增引用计数）；出参指针有效。
        let found = unsafe {
            GetModuleHandleExW(
                GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS
                    | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                capture_site as usize as *const u16,
                &mut module,
            )
        } != 0;
        found
            .then(|| {
                // SAFETY: MODULEINFO 为纯标量/指针 C 结构，全零有效。
                let mut info: MODULEINFO = unsafe { std::mem::zeroed() };
                // SAFETY: 当前进程伪句柄 + 上面取得的模块句柄；出参指针有效、长度按结构尺寸。
                let queried = unsafe {
                    K32GetModuleInformation(
                        GetCurrentProcess(),
                        module,
                        &mut info,
                        std::mem::size_of::<MODULEINFO>() as u32,
                    )
                } != 0;
                queried.then(|| {
                    let base = info.lpBaseOfDll as usize;
                    (base, base + info.SizeOfImage as usize)
                })
            })
            .flatten()
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const KIB: usize = 1024;
    const MIB: usize = 1024 * 1024;
    /// 互不相同的调用点指纹构造器。
    fn site(seq: u32) -> SiteKey {
        let mut key: SiteKey = ([0; MAX_FRAMES], 2);
        key.0[0] = seq;
        key.0[1] = 0xF000_0000;
        key
    }

    /// 找一对登记到同一槽的指针（直接映射表的冲突面）。
    fn colliding_pointers() -> (usize, usize) {
        let mut first_seen = std::collections::HashMap::new();
        (0usize..)
            .map(|i| 0x1_0000_0000 + i * 0x1000)
            .find_map(|ptr| {
                first_seen
                    .insert(slot_index(tag_of(ptr)), ptr)
                    .map(|first| (first, ptr))
            })
            .expect("生日界内必有一对同槽指针")
    }

    #[test]
    fn blocks_below_floor_or_over_cap_are_not_registered() {
        let mut census = Census::new();
        census.on_alloc(0x1000, MIN_TRACKED_BYTES - 1, false, None);
        census.on_alloc(0x2000, MAX_TRACKED_BYTES + 1, false, None);
        assert_eq!(census.live_blocks, 0);
        assert_eq!(census.live_bytes, 0);
        assert_eq!(census.untracked_allocs, 1);
    }

    #[test]
    fn alloc_free_round_trip_tracks_bytes_zeroing_buckets_and_sites() {
        let mut census = Census::new();
        census.on_alloc(0xA000_0000, 3 * 64 * KIB, false, Some(site(1)));
        census.on_alloc(0xB000_0000, MIB, true, Some(site(2)));
        census.on_alloc(0xC000_0000, 64 * KIB, true, None);
        let live = census.snapshot();
        assert_eq!(live.live_bytes, (4 * 64 * KIB + MIB) as u64);
        assert_eq!(live.live_zeroed_bytes, (64 * KIB + MIB) as u64);
        assert_eq!(live.live_blocks, 3);
        // 192KiB 落 [128K,256K) 桶；1MiB 落 [1M,2M) 桶；64KiB 落首桶
        assert_eq!(live.bucket_summary, "64K:0.1MB/1,128K:0.2MB/1,1M:1.0MB/1");
        census.on_dealloc(0xB000_0000);
        let live = census.snapshot();
        assert_eq!(live.live_bytes, (4 * 64 * KIB) as u64);
        assert_eq!(live.live_zeroed_bytes, (64 * KIB) as u64);
        assert_eq!(live.bucket_summary, "64K:0.1MB/1,128K:0.2MB/1");
        assert_eq!(census.sites[2].live_bytes, 0, "已释放的调用点在途归零");
        assert_eq!(
            census.sites[0].live_bytes,
            (64 * KIB) as u64,
            "无调用点块记 0 号槽"
        );
    }

    #[test]
    fn same_stack_shares_one_site_and_free_counts_total_allocs() {
        let mut census = Census::new();
        census.on_alloc(0xA000_0000, MIB, false, Some(site(7)));
        census.on_alloc(0xB000_0000, MIB, false, Some(site(7)));
        assert_eq!(census.sites[1].allocs, 2);
        assert_eq!(census.sites[1].live_blocks, 2);
        assert_eq!(census.sites[2].frame_len, 0, "相同指纹不重复占用调用点槽");
    }

    #[test]
    fn colliding_pointer_evicts_the_older_entry() {
        let (first, second) = colliding_pointers();
        let mut census = Census::new();
        census.on_alloc(first, MIB, false, Some(site(1)));
        census.on_alloc(second, 2 * MIB, false, Some(site(2)));
        let live = census.snapshot();
        assert_eq!(live.live_bytes, (2 * MIB) as u64, "同槽只留后到者");
        assert_eq!(live.orphaned_blocks, 1);
        census.on_dealloc(first);
        let live = census.snapshot();
        assert_eq!(live.live_bytes, (2 * MIB) as u64, "被挤出者释放为空操作");
        census.on_dealloc(second);
        assert_eq!(census.live_bytes, 0);
    }

    #[test]
    fn dealloc_of_unregistered_pointer_is_a_no_op() {
        let mut census = Census::new();
        census.on_alloc(0xA000_0000, MIB, false, None);
        census.on_dealloc(0xB000_0000);
        assert_eq!(census.live_bytes, MIB as u64);
        assert_eq!(census.live_blocks, 1);
    }

    #[test]
    fn site_table_full_evicts_smallest_non_pinned_site() {
        let mut census = Census::new();
        for seq in 1..=(SITE_SLOTS as u32) {
            census.on_alloc(
                0x1000_0000 + seq as usize * 0x10_0000,
                MIB,
                false,
                Some(site(seq)),
            );
        }
        // 表满后新站仍获得归因：挤出最小在途非钉住站（等量字节取表内下标序
        // 稳定 → 末位槽），其块改归无站点，总量守恒。
        census.on_alloc(0x9000_0000, MIB, false, Some(site(101)));
        let live = census.snapshot();
        assert_eq!(live.overflow_sites, 0, "有可让位站时不再放弃归因");
        assert_eq!(
            census.sites[0].live_bytes, MIB as u64,
            "被挤站的在途块改归无调用点"
        );
        assert_eq!(
            live.live_bytes,
            ((SITE_SLOTS + 1) * MIB) as u64,
            "总量守恒：被挤块字节平移仍在途，总量变化仅来自新块"
        );
        assert_eq!(census.sites[SITE_SLOTS].allocs, 1, "新站落在被挤出的槽位");
        // 被挤站原指纹不再命中；新站指纹复用既有槽（不另占）。
        census.on_alloc(0xA000_0000, MIB, false, Some(site(101)));
        assert_eq!(census.snapshot().overflow_sites, 0);
    }

    #[test]
    fn pinned_top_sites_survive_intern_pressure() {
        let mut census = Census::new();
        // 大站先入表并持有巨块，其余站以小额占满余下槽位。
        census.on_alloc(0xB000_0000, 64 * MIB, false, Some(site(1)));
        for seq in 2..=(SITE_SLOTS as u32) {
            census.on_alloc(
                0x1000_0000 + seq as usize * 0x10_0000,
                64 * KIB,
                false,
                Some(site(seq)),
            );
        }
        // 持续灌入 20 个新站：钉住的大站不让位，归因与计量保持不变。
        for seq in (SITE_SLOTS as u32 + 1)..=(SITE_SLOTS as u32 + 20) {
            census.on_alloc(
                0xD000_0000 + seq as usize * 0x10_0000,
                128 * KIB,
                false,
                Some(site(seq)),
            );
        }
        let live = census.snapshot();
        let pinned = census
            .sites
            .iter()
            .find(|s| s.frame_len == 2 && s.frames[0] == 1 && s.frames[1] == 0xF000_0000)
            .expect("钉住的大站仍在表中");
        assert_eq!(
            pinned.live_bytes,
            (64 * MIB) as u64,
            "钉住站的在途计量不被挤出平移"
        );
        assert_eq!(pinned.live_blocks, 1);
        assert_eq!(
            census.sites[0].live_bytes,
            (20 * 64 * KIB) as u64,
            "被挤小额站的在途块全部改归无调用点"
        );
        assert_eq!(
            live.live_blocks,
            1 + (SITE_SLOTS as u64 - 1) + 20,
            "块数守恒：大站 1 + 小额站 63（被挤 20 块改归无站点仍在途）+ 新站 20"
        );
    }

    #[test]
    fn orphan_site_ranks_in_site_summary() {
        let mut census = Census::new();
        census.on_alloc(0xC000_0000, 32 * MIB, false, None);
        census.on_alloc(0xD000_0000, MIB, false, Some(site(7)));
        let summary = census.snapshot().site_summary;
        let first = summary.split(" | ").next().unwrap();
        assert!(
            first.starts_with("live=32.0MB") && first.ends_with("frames=orphan"),
            "无站点桶按在途字节进榜且标注 orphan: {summary}"
        );
    }

    #[test]
    fn eviction_moves_only_the_site_dimension() {
        let mut census = Census::new();
        for seq in 1..=(SITE_SLOTS as u32) {
            let size = 64 * KIB * (seq as usize % 3 + 1);
            census.on_alloc(
                0x1000_0000 + seq as usize * 0x10_0000,
                size,
                false,
                Some(site(seq)),
            );
        }
        let before = census.snapshot();
        census.on_alloc(0x9000_0000, MIB, false, Some(site(201)));
        let after = census.snapshot();
        assert_eq!(
            after.live_bytes,
            before.live_bytes + MIB as u64,
            "挤出只平移站点归属：总量变化仅来自新块"
        );
        assert_eq!(after.live_blocks, before.live_blocks + 1);
        // 被挤站 = 最小在途字节组的表内末位（seq=63，64KiB×1），
        // 其字节精确落到无站点桶。
        assert_eq!(census.sites[0].live_bytes, (64 * KIB) as u64);
        assert_eq!(census.sites[0].live_blocks, 1);
    }

    #[test]
    fn site_summary_ranks_by_live_bytes_and_caps_the_list() {
        let mut census = Census::new();
        census.on_alloc(0xA000_0000, MIB, false, Some(site(0x20)));
        for (seq, ptr) in [(0x10u32, 0xB000_0000usize), (0x10, 0xB100_0000)] {
            census.on_alloc(ptr, 512 * KIB, false, Some(site(seq)));
        }
        census.on_alloc(0xC000_0000, 288 * KIB, false, Some(site(0x30)));
        assert_eq!(
            census.snapshot().site_summary,
            "live=1.0MB blocks=2 allocs=2 frames=0x10+0xf0000000 | \
             live=1.0MB blocks=1 allocs=1 frames=0x20+0xf0000000 | \
             live=0.3MB blocks=1 allocs=1 frames=0x30+0xf0000000"
        );
        for seq in 0x40..0x50 {
            census.on_alloc(
                0xD000_0000 + seq as usize * 0x10_0000,
                160 * KIB,
                false,
                Some(site(seq)),
            );
        }
        let summary = census.snapshot().site_summary;
        assert_eq!(summary.matches("frames=").count(), TOP_SITES, "{summary}");
        assert!(
            summary.ends_with("live=0.2MB blocks=1 allocs=1 frames=0x42+0xf0000000"),
            "{summary}"
        );
    }

    #[test]
    fn meta_and_bucket_helpers_round_trip() {
        assert_eq!(pack(MIB, 5, true), (MIB as u64) | 5 << 32 | 1 << 47);
        assert_eq!(unpack(pack(MIB, 5, true)), (MIB, 5, true));
        assert_eq!(unpack(pack(64 * KIB, 0, false)), (64 * KIB, 0, false));
        assert_eq!(tag_of(0), 1, "指纹 0 保留给空槽");
        assert_ne!(tag_of(0x1000), 0);
        for tag in [1u64, u64::MAX, 0x9E37_79B9_7F4A_7C15] {
            assert!(slot_index(tag) < BLOCK_SLOTS);
        }
        assert_eq!(bucket_of(64 * KIB), 0);
        assert_eq!(bucket_of(MIB), 4);
        assert_eq!(bucket_of(1 << 40), BUCKETS - 1, "超大块钳在末桶");
    }

    #[test]
    fn tracking_allocator_registers_forwards_and_clears_blocks() {
        let allocator = TrackingAllocator::new(
            std::alloc::System,
            Box::leak(Box::new(Mutex::new(Census::new()))),
        );
        let small = Layout::from_size_align(1024, 8).unwrap();
        let big = Layout::from_size_align(256 * KIB, 8).unwrap();
        // SAFETY: 合法 layout；指针只经同一分配器、按原 layout 释放。
        let (small_ptr, big_ptr, zeroed_ptr) = unsafe {
            (
                allocator.alloc(small),
                allocator.alloc(big),
                allocator.alloc_zeroed(big),
            )
        };
        assert!(!small_ptr.is_null() && !big_ptr.is_null() && !zeroed_ptr.is_null());
        let census = allocator.census.lock().unwrap();
        assert_eq!(
            census.live_bytes,
            (512 * KIB) as u64,
            "低于下限的小块不登记"
        );
        assert_eq!(census.live_zeroed_bytes, (256 * KIB) as u64);
        drop(census);
        let grown_layout = Layout::from_size_align(MIB, 8).unwrap();
        // SAFETY: realloc 传原 layout 与新尺寸；释放用各自分配时的 layout。
        unsafe {
            let grown = allocator.realloc(big_ptr, big, MIB);
            assert!(!grown.is_null());
            let live = allocator.census.lock().unwrap().live_bytes;
            assert_eq!(
                live,
                (MIB + 256 * KIB) as u64,
                "realloc：旧块销账、新块登记"
            );
            // 小块放大跨过下限 → 新登记；缩回下限之下 → 销账。
            let promoted = allocator.realloc(small_ptr, small, 128 * KIB);
            assert!(!promoted.is_null());
            assert_eq!(
                allocator.census.lock().unwrap().live_bytes,
                (MIB + 384 * KIB) as u64
            );
            let demoted = allocator.realloc(
                promoted,
                Layout::from_size_align(128 * KIB, 8).unwrap(),
                1024,
            );
            assert!(!demoted.is_null());
            assert_eq!(
                allocator.census.lock().unwrap().live_bytes,
                (MIB + 256 * KIB) as u64
            );
            allocator.dealloc(demoted, small);
            allocator.dealloc(grown, grown_layout);
            allocator.dealloc(zeroed_ptr, big);
        }
        let live = allocator.census.lock().unwrap().snapshot();
        assert_eq!((live.live_bytes, live.live_blocks), (0, 0));
        assert_eq!(live.site_summary, "");
    }

    #[test]
    fn process_ledger_snapshot_keeps_zeroed_within_live() {
        let live = snapshot();
        assert!(live.live_zeroed_bytes <= live.live_bytes);
    }

    #[cfg(windows)]
    #[test]
    fn captured_site_frames_are_inside_this_image() {
        let (frames, len) = capture_site().expect("Windows 调用点采集应可用");
        let (base, end) = exe_range().expect("本映像区间应可查");
        assert!(len > 0);
        assert!(
            frames[..len]
                .iter()
                .all(|rva| *rva > 0 && base + (*rva as usize) < end),
            "{frames:?}"
        );
    }
}
