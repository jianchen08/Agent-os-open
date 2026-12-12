/**
 * 查询节奏常量（与具体 query 模块解耦：消费方直接引用，避免测试 mock 面
 * 随导出面连带变化）
 */

/** states 索引兜底刷新间隔（FE-10）：5min 单一低频兜底（防丢事件），新鲜度由
 *  状态变更事件失效化承担。应用内调用方一律显式传本值或 false——应用层不再有
 *  30s states 轮询；usePipelineStatesQuery 的缺省值保留 30s 仅为既有轮询契约
 *  测试（pollingContract）钉值，新调用点禁止使用缺省值。 */
export const PIPELINE_STATES_FALLBACK_INTERVAL = 5 * 60_000
