// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * 任务列表 / runs 快照拉取窗口与服务端上限的契约对账（源码扫描对账，同
 * taskStatus.contract）。
 *
 * 前端常量声明「等于服务端上限」：一旦后端上调/下调上限而前端未同步，
 * 本测试变红——窗口小于上限 = 白白多拉余页；大于上限 = 400 / 静默截断。
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { TASKS_LIST_WINDOW } from '@/hooks/queries/useAllTasksQuery'
import { PIPELINE_RUNS_MAX_LIMIT } from '@/services/api/pipelines'

const REPO_ROOT = resolve(__dirname, '../../../../..')
const read = (rel: string): string => readFileSync(resolve(REPO_ROOT, rel), 'utf8')

describe('拉取窗口 = 服务端上限（契约对账）', () => {
  it('任务列表窗口 = tasks 插件 list_tasks 单次上限 TASKS_LIST_MAX_LIMIT', () => {
    const source = read('plugins/shared/tasks/http_api.py')
    const match = /^TASKS_LIST_MAX_LIMIT = (\d+)$/m.exec(source)
    expect(match, 'http_api.py 须声明 TASKS_LIST_MAX_LIMIT 常量').not.toBeNull()
    expect(TASKS_LIST_WINDOW).toBe(Number(match?.[1]))
  })

  it('runs 快照窗口 = 内核 pipelines_runs_handler 的 limit 上限', () => {
    const source = read('kernel/crates/api/src/routes.rs')
    const handler = source.slice(source.indexOf('pub async fn pipelines_runs_handler'))
    expect(handler.length).toBeGreaterThan(0)
    const match = /\.min\((\d+)\)/.exec(handler)
    expect(match, 'pipelines_runs_handler 须有 limit 上限截断').not.toBeNull()
    expect(PIPELINE_RUNS_MAX_LIMIT).toBe(Number(match?.[1]))
  })
})
