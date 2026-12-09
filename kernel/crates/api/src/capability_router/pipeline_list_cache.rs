// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! pipeline-state.list 单飞 + 短 TTL 缓存（2026-12-04 装机内核聚合雪崩修复）。
//!
//! 雪崩链：前端兜底轮询在聚合慢化后不断重试，同租户并发 list 线性堆积，storage
//! 单连接把每次全库聚合串行化（单次墙钟 = 排队时间 + 自身成本）。本模块把同租户
//! 并发聚合合并为一次在飞计算（后来者在 watch 通道上等结果共享），聚合结果带短
//! TTL 缓存吸收轮询风暴；等待用 tokio 原语，零忙等。
//!
//! 时效口径：TTL 窗口内列表快照可能滞后内存 registry / 表行写入至多一个 TTL——
//! 消费面是 5s/10s 兜底轮询的面板聚合，1.5s 窗口不改变可观测语义。缓存键 = 租户
//! id；出口声明集合变更（插件热重载）后的列表至多滞后一个 TTL，与「前端 schema
//! 需刷新页面才更新」的既有口径同级。

use std::collections::HashMap;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::watch;

/// 单次 [`PipelineListCache::get_or_compute`] 的路径归因（调用方据此记 metrics）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum ListOutcome {
    /// 本调用执行了聚合（leader：锁内决策段胜出者）。
    Computed,
    /// 命中 TTL 内的既有结果（未触发聚合）。
    CacheHit,
    /// 等待同租户在飞聚合并共享其结果（单飞合并，未触发聚合）。
    Merged,
}

enum Entry<T> {
    Ready { value: Arc<T>, at: Instant },
    InFlight(watch::Receiver<Option<Arc<T>>>),
}

/// 同租户并发聚合的单飞 + 短 TTL 缓存。泛型于聚合结果类型（生产 = 列表行数组 +
/// 内存行数；测试 = 任意占位类型），不感知路由器与存储——决策只看条目状态。
pub(super) struct PipelineListCache<T> {
    entries: tokio::sync::Mutex<HashMap<String, Entry<T>>>,
    ttl: Duration,
    max_entries: usize,
    now: Arc<dyn Fn() -> Instant + Send + Sync>,
}

/// 决策段产物：leader 携 watch 发送端（compute 期间持活，完成时 send 唤醒等待方），
/// follower 携接收端克隆。
enum Plan<T> {
    Leader {
        tx: watch::Sender<Option<Arc<T>>>,
        registered: bool,
    },
    Wait(watch::Receiver<Option<Arc<T>>>),
}

impl<T: Send + Sync + 'static> PipelineListCache<T> {
    /// 生产构造：真实时钟。
    pub(crate) fn new(ttl: Duration, max_entries: usize) -> Self {
        Self::with_clock(ttl, max_entries, Arc::new(std::time::Instant::now))
    }

    /// 测试构造：可注入时钟（fake clock 打桩点——TTL 过期测试推时钟，不 sleep）。
    pub(crate) fn with_clock(
        ttl: Duration,
        max_entries: usize,
        now: Arc<dyn Fn() -> Instant + Send + Sync>,
    ) -> Self {
        Self {
            entries: tokio::sync::Mutex::new(HashMap::new()),
            ttl,
            max_entries,
            now,
        }
    }

    /// 取 `key` 的聚合结果：TTL 内直接命中；同 key 在飞则等待共享（单飞）；
    /// 否则成为 leader 执行 `compute` 并发布。leader 在飞期间被取消（watch 发送端
    /// 随任务 drop）时，等待方回决策段重判——必要者自任 leader 重算，不吞结果。
    pub(crate) async fn get_or_compute<F, Fut>(
        &self,
        key: &str,
        compute: F,
    ) -> (Arc<T>, ListOutcome)
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = T> + Send,
    {
        loop {
            // 决策段：锁内无 await（命中返回 / 克隆在飞接收端 / 登记在飞）。
            let plan = {
                let mut entries = self.entries.lock().await;
                match entries.get(key) {
                    Some(Entry::Ready { value, at })
                        if (self.now)().duration_since(*at) < self.ttl =>
                    {
                        return (Arc::clone(value), ListOutcome::CacheHit);
                    }
                    Some(Entry::InFlight(rx)) => Plan::Wait(rx.clone()),
                    Some(Entry::Ready { .. }) | None => {
                        // 过期或缺席：过期条目顺手清扫 + 容量腾挪，再登记在飞。
                        let registered = evict_expired_and_make_room(
                            &mut entries,
                            self.ttl,
                            self.max_entries,
                            (self.now)(),
                        );
                        let (tx, rx) = watch::channel(None);
                        if registered {
                            entries.insert(key.to_string(), Entry::InFlight(rx));
                        }
                        // 满载且无可淘汰条目（全部在飞）：本调用不登记、自行计算
                        // 不缓存——正确性不变（该形态要求 max 个租户同时在飞，罕见）。
                        Plan::Leader { tx, registered }
                    }
                }
            };
            match plan {
                Plan::Leader { tx, registered } => {
                    let value = Arc::new(compute().await);
                    if registered {
                        let mut entries = self.entries.lock().await;
                        entries.insert(
                            key.to_string(),
                            Entry::Ready {
                                value: Arc::clone(&value),
                                at: (self.now)(),
                            },
                        );
                    }
                    // 先落 Ready 再 send：晚到者走命中，等待者被唤醒共享同一份。
                    let _ = tx.send(Some(Arc::clone(&value)));
                    return (value, ListOutcome::Computed);
                }
                Plan::Wait(mut rx) => loop {
                    if let Some(v) = rx.borrow().as_ref() {
                        return (Arc::clone(v), ListOutcome::Merged);
                    }
                    if rx.changed().await.is_err() {
                        // leader 掉线（未 send 即 drop：panic / 任务取消）——摘除其
                        // 残留的 InFlight 条目再回决策段重判。摘除安全性：决策段对
                        // InFlight 条目只会等待不会覆盖/替换，掉线 leader 的条目在
                        // 有人清理前必在原位，锁内见到的 InFlight 必属掉线者；不清
                        // 理则所有后来者都会在同一死通道上死循环。
                        {
                            let mut entries = self.entries.lock().await;
                            if matches!(entries.get(key), Some(Entry::InFlight(_))) {
                                entries.remove(key);
                            }
                        }
                        break;
                    }
                },
            }
        }
    }
}

/// 决策段前的容量治理：清扫全部过期 Ready 条目（过期条目不再可命中，决策段
/// 顺手处理避免占容量）；仍满载则按 `at` 最旧优先淘汰 Ready 条目。返回是否腾出
/// 登记位（InFlight 条目不淘汰——其 leader 发布时会原位覆盖为 Ready）。
fn evict_expired_and_make_room<T>(
    entries: &mut HashMap<String, Entry<T>>,
    ttl: Duration,
    max_entries: usize,
    now_at: Instant,
) -> bool {
    entries.retain(|_, e| match e {
        Entry::InFlight(_) => true,
        Entry::Ready { at, .. } => now_at.duration_since(*at) < ttl,
    });
    while entries.len() >= max_entries {
        let oldest_ready = entries
            .iter()
            .filter_map(|(k, e)| match e {
                Entry::Ready { at, .. } => Some((Arc::new(k.clone()), *at)),
                Entry::InFlight(_) => None,
            })
            .min_by_key(|(_, at)| *at)
            .map(|(k, _)| k);
        let Some(k) = oldest_ready else {
            // 全部在飞：无位可腾，调用方不登记（自行计算不缓存）。
            return false;
        };
        entries.remove(k.as_str());
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 可推进的 fake clock：TTL 过期测试推时钟，不 sleep（时序打桩惯例）。
    struct FakeClock(Arc<std::sync::Mutex<Instant>>);

    impl FakeClock {
        fn new() -> (Self, Arc<dyn Fn() -> Instant + Send + Sync>) {
            let inner = Arc::new(std::sync::Mutex::new(Instant::now()));
            let closure = Arc::clone(&inner);
            (Self(inner), Arc::new(move || *closure.lock().unwrap()))
        }

        fn advance(&self, d: Duration) {
            *self.0.lock().unwrap() += d;
        }
    }

    fn cache_with(
        ttl: Duration,
        max: usize,
        clock: &Arc<dyn Fn() -> Instant + Send + Sync>,
    ) -> PipelineListCache<String> {
        PipelineListCache::with_clock(ttl, max, Arc::clone(clock))
    }

    /// TTL 内同 key 二次调用命中缓存：同一 Arc（指针相等），只算一次。
    #[tokio::test]
    async fn fresh_entry_within_ttl_is_cache_hit() {
        let (_, now) = FakeClock::new();
        let cache = cache_with(Duration::from_millis(1500), 8, &now);
        let compute_calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let compute = || {
            let calls = Arc::clone(&compute_calls);
            async move {
                calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                "v".to_string()
            }
        };
        let (first, outcome1) = cache.get_or_compute("t", compute).await;
        assert_eq!(outcome1, ListOutcome::Computed);
        let (second, outcome2) = cache.get_or_compute("t", compute).await;
        assert_eq!(outcome2, ListOutcome::CacheHit);
        assert!(
            Arc::ptr_eq(&first, &second),
            "命中返回同一份结果（Arc 指针相等）"
        );
        assert_eq!(
            compute_calls.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "命中路径不重算"
        );
    }

    /// fake clock 推过 TTL：过期条目不再命中，重新聚合（时序推进不靠 sleep）。
    #[tokio::test]
    async fn ttl_expiry_forces_recompute_with_fake_clock() {
        let ttl = Duration::from_millis(1500);
        let (clock, now) = FakeClock::new();
        let cache = cache_with(ttl, 8, &now);
        let compute_calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let compute = || {
            let calls = Arc::clone(&compute_calls);
            async move {
                let n = calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst) + 1;
                format!("v{n}")
            }
        };
        let (v1, o1) = cache.get_or_compute("t", compute).await;
        assert_eq!(o1, ListOutcome::Computed);
        clock.advance(ttl - Duration::from_millis(1));
        let (_, o2) = cache.get_or_compute("t", compute).await;
        assert_eq!(o2, ListOutcome::CacheHit, "TTL 边界内仍命中");
        clock.advance(Duration::from_millis(2));
        let (v3, o3) = cache.get_or_compute("t", compute).await;
        assert_eq!(o3, ListOutcome::Computed, "推过 TTL 即重算");
        assert_ne!(v1.as_str(), v3.as_str(), "重算产出新结果");
    }

    /// N 并发同 key：单飞合并为一次聚合——1 leader + N-1 等待者共享同一份结果，
    /// compute 全程只执行一次。compute 由闸门（Notify）卡住：所有调用者都抵达
    /// 决策段后才放行（决策锁内原子完成「判空+登记」，等待者只能挂 InFlight
    /// watch，不可能自算）。
    #[tokio::test]
    async fn concurrent_callers_single_flight_into_one_compute() {
        let (_, now) = FakeClock::new();
        let cache = Arc::new(cache_with(Duration::from_millis(1500), 8, &now));
        const N: usize = 20;
        let compute_calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let gate = Arc::new(tokio::sync::Notify::new());
        let barrier = Arc::new(tokio::sync::Barrier::new(N));

        let mut handles = Vec::new();
        for _ in 0..N {
            let cache = Arc::clone(&cache);
            let barrier = Arc::clone(&barrier);
            let compute_calls = Arc::clone(&compute_calls);
            let gate = Arc::clone(&gate);
            handles.push(tokio::spawn(async move {
                barrier.wait().await;
                cache
                    .get_or_compute("t", move || {
                        let calls = Arc::clone(&compute_calls);
                        let gate = Arc::clone(&gate);
                        async move {
                            calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                            gate.notified().await;
                            "shared".to_string()
                        }
                    })
                    .await
            }));
        }
        // 所有调用者已过 barrier 并抵达决策段：其一成为 leader 进入 compute 闸门，
        // 其余挂 watch 等待。短暂让渡调度后断言在飞期间 compute 只进入一次。
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert_eq!(
            compute_calls.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "并发在飞期间 compute 只进入一次"
        );
        gate.notify_one();
        let mut computed = 0usize;
        let mut merged = 0usize;
        let mut values = Vec::new();
        for h in handles {
            let (value, outcome) = h.await.expect("任务不 panic");
            match outcome {
                ListOutcome::Computed => computed += 1,
                ListOutcome::Merged => merged += 1,
                ListOutcome::CacheHit => panic!("闸门未放行前不可能出现命中"),
            }
            values.push(value);
        }
        assert_eq!(computed, 1, "恰好一个 leader");
        assert_eq!(merged, N - 1, "其余全部单飞合并");
        assert!(
            values.iter().all(|v| v.as_str() == "shared"),
            "所有调用者拿到同一份结果"
        );
        assert_eq!(
            compute_calls.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "全程 compute 恰一次"
        );
    }

    /// leader 掉线（在飞期间被取消，watch 发送端 drop）：等待者不被吞——回决策段
    /// 重判后自任 leader 重算，拿到真结果。
    #[tokio::test]
    async fn cancelled_leader_lets_a_follower_recompute() {
        let cache = Arc::new(cache_with(
            Duration::from_millis(1500),
            8,
            &FakeClock::new().1,
        ));
        let compute_calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let leader_calls = Arc::clone(&compute_calls);

        // leader：compute 永不完成（挂 future::pending），随后整个任务被中止——
        // watch 发送端随任务 drop，模拟「在飞聚合被取消」。
        let leader_cache = Arc::clone(&cache);
        let leader = tokio::spawn(async move {
            leader_cache
                .get_or_compute("t", move || {
                    leader_calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    std::future::pending::<String>()
                })
                .await
        });
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert_eq!(
            compute_calls.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "leader 已进入 compute"
        );

        // follower：抵达时 leader 在飞 → 挂 watch；leader 被中止后自算。
        let follower_cache = Arc::clone(&cache);
        let follower = tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(20)).await;
            follower_cache
                .get_or_compute("t", || async { "recovered".to_string() })
                .await
        });
        tokio::time::sleep(Duration::from_millis(20)).await;
        leader.abort();
        let (value, outcome) = follower.await.expect("follower 不 panic");
        assert_eq!(
            value.as_str(),
            "recovered",
            "leader 掉线后 follower 重算补位"
        );
        assert_eq!(outcome, ListOutcome::Computed);
    }

    /// 容量上限：超限按最旧 Ready 淘汰（FIFO）；被淘汰租户下次重算，未淘汰者
    /// 继续命中。
    #[tokio::test]
    async fn capacity_cap_evicts_oldest_ready_entry() {
        let (clock, now) = FakeClock::new();
        let cache = cache_with(Duration::from_secs(60), 2, &now);
        let seq = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let compute = || {
            let seq = Arc::clone(&seq);
            async move {
                let n = seq.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                format!("v{n}")
            }
        };
        let _ = cache.get_or_compute("a", compute).await; // a@0ms
        clock.advance(Duration::from_millis(10));
        let _ = cache.get_or_compute("b", compute).await; // b@10ms
        clock.advance(Duration::from_millis(10));
        // 第 3 个租户触发淘汰：a（最旧 @0ms）让位
        let (_, o_c) = cache.get_or_compute("c", compute).await; // c@20ms
        assert_eq!(o_c, ListOutcome::Computed);
        clock.advance(Duration::from_millis(10));
        let (_, o_a) = cache.get_or_compute("a", compute).await; // 淘汰 b@10ms，a@30ms
        assert_eq!(o_a, ListOutcome::Computed, "a 在 t=20 已被淘汰，重算");
        clock.advance(Duration::from_millis(5));
        let (_, o_a2) = cache.get_or_compute("a", compute).await;
        assert_eq!(o_a2, ListOutcome::CacheHit, "a 刚重算，命中");
        let (_, o_c2) = cache.get_or_compute("c", compute).await;
        assert_eq!(o_c2, ListOutcome::CacheHit, "c 仍在缓存");
        let (_, o_b) = cache.get_or_compute("b", compute).await; // 淘汰 c@20ms
        assert_eq!(o_b, ListOutcome::Computed, "b 在 t=30 已被淘汰，重算");
    }

    /// 过期条目在决策段被清扫：推时钟后条目不再占容量位。
    #[tokio::test]
    async fn expired_entries_are_swept_on_decision() {
        let ttl = Duration::from_millis(100);
        let (clock, now) = FakeClock::new();
        let cache = cache_with(ttl, 1, &now);
        let compute = || async { "v".to_string() };
        let _ = cache.get_or_compute("a", compute).await;
        clock.advance(Duration::from_millis(200));
        // a 过期 → 清扫腾位 → b 可登记
        let (_, o_b) = cache.get_or_compute("b", compute).await;
        assert_eq!(o_b, ListOutcome::Computed);
        clock.advance(Duration::from_millis(200));
        let (_, o_a2) = cache.get_or_compute("a", compute).await;
        assert_eq!(o_a2, ListOutcome::Computed, "过期后重算且不互斥");
    }
}
