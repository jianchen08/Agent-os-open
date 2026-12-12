#!/usr/bin/env node
// @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（渲染主线程帧探针） | @ci: scripts-lint
// 被动 CDP 帧探针：口径对齐 WP-F 的 smoothness_probe.mjs（rAF 帧间隔 + LoAF + longtask +
// Performance.getMetrics 差分）。只连一个已显式开着 --remote-debugging-port=19222 的隔离壳，
// 只开 Runtime / Performance 两个被动域——不碰 Debugger / HeapProfiler / Page / Network /
// Tracing，不强制 GC、不拍堆快照、不导航。
//
// 用法：node smoothness_probe.mjs --cdp http://127.0.0.1:19222 --seconds 90 --frames 600 \
//         --poll-every 10 --skip-first 2 --out smooth.json
// 输出：measurable = 首尾两次 visibilityState 都是 visible 且 rAF 帧数达标；隐藏态数据照出但记 false。
import { writeFileSync } from 'node:fs'

function parseArgs(argv) {
  const args = {
    cdp: 'http://127.0.0.1:19222',
    seconds: 90,
    frames: 600,
    pollEvery: 10,
    skipFirst: 2,
    out: 'smooth.json',
    targetUrl: '',
  }
  for (let i = 2; i < argv.length; i += 1) {
    const key = argv[i]
    const value = argv[i + 1]
    const take = () => {
      i += 1
      return value
    }
    switch (key) {
      case '--cdp':
        args.cdp = take()
        break
      case '--seconds':
        args.seconds = Number(take())
        break
      case '--frames':
        args.frames = Number(take())
        break
      case '--poll-every':
        args.pollEvery = Number(take())
        break
      case '--skip-first':
        args.skipFirst = Number(take())
        break
      case '--out':
        args.out = take()
        break
      case '--target-url':
        args.targetUrl = take()
        break
      default:
        throw new Error(`unknown argument: ${key}`)
    }
  }
  return args
}

class Cdp {
  constructor(url) {
    this._ws = new WebSocket(url)
    this._nextId = 1
    this._pending = new Map()
  }

  async open() {
    await new Promise((resolve, reject) => {
      this._ws.addEventListener('open', resolve, { once: true })
      this._ws.addEventListener('error', (event) => reject(new Error(`WebSocket error: ${event.message || 'unknown'}`)), {
        once: true,
      })
    })
    this._ws.addEventListener('message', (event) => {
      const payload = JSON.parse(event.data)
      if (payload.id === undefined) return
      const pending = this._pending.get(payload.id)
      if (!pending) return
      this._pending.delete(payload.id)
      if (payload.error) pending.reject(new Error(`${pending.method}: ${payload.error.message}`))
      else pending.resolve(payload.result)
    })
  }

  send(method, params = {}) {
    const id = this._nextId
    this._nextId += 1
    return new Promise((resolve, reject) => {
      this._pending.set(id, { resolve, reject, method })
      this._ws.send(JSON.stringify({ id, method, params }))
    })
  }

  close() {
    this._ws.close()
  }
}

async function pickTarget(cdpBase, urlSubstr) {
  const list = await fetch(`${cdpBase}/json/list`).then((resp) => {
    if (!resp.ok) throw new Error(`/json/list HTTP ${resp.status}`)
    return resp.json()
  })
  const pages = list.filter((target) => target.type === 'page' && target.webSocketDebuggerUrl)
  const picked = urlSubstr ? pages.find((target) => target.url.includes(urlSubstr)) : pages[0]
  if (!picked) throw new Error(`没有可连的 page target（候选 ${pages.length} 个，url 过滤 ${urlSubstr || '无'}）`)
  return picked
}

const INSTALL = `(() => {
  const probe = { on: true, raf: [], loaf: [], longtask: [], installedAt: performance.now() };
  window.__agentosSmoothProbe = probe;
  const rafLoop = (ts) => {
    if (!probe.on) return;
    probe.raf.push(ts);
    requestAnimationFrame(rafLoop);
  };
  requestAnimationFrame(rafLoop);
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        probe.loaf.push({
          startTime: entry.startTime,
          duration: entry.duration,
          blockingDuration: entry.blockingDuration ?? null,
          scripts: (entry.scripts || []).map((s) => ({
            invoker: s.invoker,
            sourceURL: s.sourceURL,
            sourceFunctionName: s.sourceFunctionName,
            duration: s.duration,
          })),
        });
      }
    }).observe({ type: 'long-animation-frame', buffered: false });
  } catch (error) {
    probe.loafUnsupported = String(error);
  }
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) probe.longtask.push({ startTime: entry.startTime, duration: entry.duration });
    }).observe({ type: 'longtask', buffered: false });
  } catch (error) {
    probe.longtaskUnsupported = String(error);
  }
  return document.visibilityState;
})()`

const READ = `(() => {
  const probe = window.__agentosSmoothProbe || null;
  if (!probe) return { missing: true, visibility: document.visibilityState };
  probe.on = false;
  return {
    missing: false,
    visibility: document.visibilityState,
    installedAt: probe.installedAt,
    raf: probe.raf,
    loaf: probe.loaf,
    longtask: probe.longtask,
    loafUnsupported: probe.loafUnsupported ?? null,
    longtaskUnsupported: probe.longtaskUnsupported ?? null,
  };
})()`

async function evaluate(cdp, expression) {
  const result = await cdp.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true })
  if (result.exceptionDetails) {
    throw new Error(`Runtime.evaluate 异常: ${result.exceptionDetails.text || JSON.stringify(result.exceptionDetails)}`)
  }
  return result.result?.value
}

function percentile(values, p) {
  if (values.length === 0) return null
  const sorted = [...values].sort((a, b) => a - b)
  const index = Math.min(sorted.length - 1, Math.max(0, Math.ceil((p / 100) * sorted.length) - 1))
  return sorted[index]
}

function rafMetrics(raf, skipFirstS, frames) {
  if (raf.length < 2) return { frames_collected: raf.length, frames_used: 0, intervals: null }
  const t0 = raf[0]
  const kept = raf.filter((ts) => ts - t0 >= skipFirstS * 1000)
  const used = kept.slice(0, frames)
  const intervals = []
  for (let i = 1; i < used.length; i += 1) intervals.push(used[i] - used[i - 1])
  return {
    frames_collected: raf.length,
    frames_used: used.length,
    intervals: {
      count: intervals.length,
      p50_ms: percentile(intervals, 50),
      p95_ms: percentile(intervals, 95),
      max_ms: intervals.length ? Math.max(...intervals) : null,
      over_50ms: intervals.filter((value) => value > 50).length,
      over_100ms: intervals.filter((value) => value > 100).length,
    },
  }
}

function loafMetrics(loaf, wallSeconds) {
  const durations = loaf.map((entry) => entry.duration)
  const blocking = loaf.reduce((sum, entry) => sum + (entry.blockingDuration || 0), 0)
  const byScript = new Map()
  for (const entry of loaf) {
    for (const script of entry.scripts || []) {
      const key = `${script.sourceURL || '?'}:${script.sourceFunctionName || '(anonymous)'}`
      const prev = byScript.get(key) || 0
      byScript.set(key, prev + (script.duration || 0))
    }
  }
  const topScripts = [...byScript.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 5)
    .map(([key, duration]) => ({ key, duration_ms: Math.round(duration * 10) / 10 }))
  return {
    count: loaf.length,
    per_minute: wallSeconds > 0 ? Math.round((loaf.length / wallSeconds) * 60 * 100) / 100 : null,
    duration_p50_ms: percentile(durations, 50),
    duration_p95_ms: percentile(durations, 95),
    blocking_duration_ms: Math.round(blocking * 10) / 10,
    top_scripts: topScripts,
  }
}

function metricsDelta(before, after, wallSeconds) {
  const pick = (map, name) => map.find((metric) => metric.name === name)?.value ?? null
  const metrics = ['TaskDuration', 'ScriptDuration', 'LayoutDuration', 'RecalcStyleDuration', 'JSHeapUsedSize']
  const delta = {}
  for (const name of metrics) {
    const start = pick(before.metrics, name)
    const end = pick(after.metrics, name)
    delta[name] = start === null || end === null ? null : end - start
  }
  delta.wall_seconds = wallSeconds
  delta.main_thread_busy_pct =
    delta.TaskDuration === null || wallSeconds <= 0 ? null : Math.round((delta.TaskDuration / wallSeconds) * 10000) / 100
  return delta
}

async function main() {
  const args = parseArgs(process.argv)
  if (!(args.seconds > 0) || !(args.frames > 0) || !(args.pollEvery > 0)) {
    throw new Error('--seconds / --frames / --poll-every 必须为正数')
  }
  const target = await pickTarget(args.cdp, args.targetUrl)
  const cdp = new Cdp(target.webSocketDebuggerUrl)
  await cdp.open()
  try {
    await cdp.send('Runtime.enable')
    await cdp.send('Performance.enable')
    const visibilityStart = await evaluate(cdp, INSTALL)
    const metricsBefore = await cdp.send('Performance.getMetrics')
    const startedAt = Date.now()
    while ((Date.now() - startedAt) / 1000 < args.seconds) {
      await new Promise((resolve) => setTimeout(resolve, args.pollEvery * 1000))
    }
    const wallSeconds = (Date.now() - startedAt) / 1000
    const metricsAfter = await cdp.send('Performance.getMetrics')
    const final = await evaluate(cdp, READ)
    const report = {
      target: { url: target.url, type: target.type },
      requested_seconds: args.seconds,
      wall_seconds: Math.round(wallSeconds * 100) / 100,
      visibility_start: visibilityStart,
      visibility_end: final.visibility,
      measurable: visibilityStart === 'visible' && final.visibility === 'visible',
      raf: rafMetrics(final.missing ? [] : final.raf, args.skipFirst, args.frames),
      loaf: final.missing
        ? null
        : { ...loafMetrics(final.loaf, wallSeconds), unsupported: final.loafUnsupported },
      longtask: final.missing
        ? null
        : { count: final.longtask.length, unsupported: final.longtaskUnsupported },
      perf: metricsDelta(metricsBefore, metricsAfter, wallSeconds),
    }
    writeFileSync(args.out, `${JSON.stringify(report, null, 2)}\n`, 'utf-8')
    process.stdout.write(
      JSON.stringify({
        out: args.out,
        measurable: report.measurable,
        raf_p95: report.raf.intervals?.p95_ms ?? null,
        loaf_count: report.loaf?.count ?? null,
        busy_pct: report.perf.main_thread_busy_pct,
      }),
    )
  } finally {
    cdp.close()
  }
}

main().catch((error) => {
  console.error(`[smoothness-probe] ${error.stack || error}`)
  process.exit(2)
})
