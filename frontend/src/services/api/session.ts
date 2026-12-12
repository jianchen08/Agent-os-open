/** 会话和消息 API 服务 提供 getSessions、createSession、deleteSession、getMessages 接口，内部调用后端 Thread API，并使用数据映射函数转换响应 */

import { API_ENDPOINTS } from '@/constants/api'
import apiClient from '@/services/api/client'
import { mergeSessionsWithWatchlist } from '@/services/sessionWatchlist'
import { mapThreadToSession, type ThreadStateResponse } from '@/utils/mappers'
import { checkIsSystemMessage } from '@/utils/messageType'
import { requestWithRetry } from '@/utils/retry'
import { truncateToolResultData } from '@/utils/toolResultTruncate'
import type { MessagePart, SystemLevel, ToolCallPart } from '@/types/messageParts'
import type { Message, MessageToolCall, Session, ToolCallStatus } from '@/types/models'
import type { RetryOptions } from '@/utils/retry'

/** 线程创建表单字段（插件 contributes.thread_fields 聚合声明） */
export interface ThreadField {
  /** 字段名（提交参数名） */
  name: string
  /** 字段类型：string/textarea/number/select/multiselect */
  type: string
  label?: string
  required?: boolean
  options?: Array<{ label: string; value: string }>
  description?: string
  /**
   * 值写入 thread metadata 的存储键（缺省 = name）。声明驱动：字段可来自
   * 不同插件，存储位置由各自表达（存量约定 workspace_mode/isolation_mode
   * 为 snake_case，与内核注入段的读取键一致）。
   */
  x_metadata_key?: string
  /**
   * 消息级 execution_context 的生效路径（'.' 分隔，如 workspace.mode）；
   * 未声明的字段不进 execution_context 协议面。
   */
  x_execution_path?: string
  /**
   * 值守卫（插件以表达约束自己的字段依赖）：
   * requires 指向的另一声明字段为空时，本字段值回退为 on_empty
   * （如工作空间拓扑 worktree 依赖工作空间目录已填写，空则 plain）。
   */
  x_guard?: { requires: string; on_empty: string }
}

/** 获取线程创建表单字段 schema（内置 + 插件贡献聚合） */
export async function getThreadSchema(
  retryOptions: RetryOptions = {},
): Promise<ThreadField[]> {
  return requestWithRetry(async () => {
    const response = await apiClient.get<{ fields: ThreadField[] }>(
      API_ENDPOINTS.SESSIONS.SCHEMA,
    )
    return Array.isArray(response.data?.fields) ? response.data.fields : []
  }, retryOptions)
}

interface ThreadCreateRequest {
  title?: string
  /** 用户意图（兼容旧接口） */
  intent?: string
  metadata?: Record<string, unknown>
  agent_id?: string
  /** 会话工作空间绝对路径（项目目录） */
  workspace?: string
  /** 会话隔离模式：isolated（容器）/ non_isolated（宿主+审批） */
  isolation_mode?: 'isolated' | 'non_isolated'
}

interface ThreadCreateResponse {
  thread_id: string
  created_at: string
  current_state?: string
  intent?: string | null
  updated_at?: string
  agent_id?: string | null
  pipeline_ids?: string[]
  active_pipeline_id?: string | null
  /** 内核合并默认值后的完整 metadata（workspace 等出生值在此回显） */
  metadata?: Record<string, unknown>
}

/**
 * 存活中间态条目（ADR 2026-08-27 §2.6 前端刷新恢复）：消息读取接口带出
 * 寄存器中未落库的流式中间态快照。键 = `<type>:<message_id>`（如
 * `chunk:mc_xxx`）；接口返回它 = 该消息尚未落库（流式进行中）。
 * value 形状对齐内核 chunk 累积快照（transient.rs accumulate_chunk）：
 * text_len/reasoning_len 为累计长度，blocks 为节流粒度摘要（当前只含
 * text 块；reasoning 内容不携带，仅长度）。
 */
export interface TransientStateEntry {
  key: string
  value: {
    text_len?: number
    reasoning_len?: number
    blocks?: Array<{ type?: string; content?: string }>
  }
}

/** 后端消息响应类型（DB 加载与 new_message 流式事件共用——冷热路径同构的输入契约） */
export interface BackendMessageResponse {
  id: string
  thread_id: string
  sequence?: number
  role: string
  content: string
  timestamp: string
  status?: string
  agentId?: string
  agentName?: string
  metadata?: Record<string, unknown>
  toolCalls?: Array<Record<string, unknown>>
  toolCallId?: string
  reasoningContent?: string
  toolName?: string
  toolArgs?: Record<string, unknown>
  toolResult?: unknown
  /** 工具结果 envelope 的结构化数据（result_data 契约字段投影）。
   *  与流式 tool_result 事件的 result_data 同源——冷热路径数据结构一致的关键字段，
   *  工具卡片刷新后仍能渲染 +/- 徽标与结构化 diff。 */
  toolResultData?: unknown
  /** 工具执行耗时（result envelope duration_ms 字段投影）。 */
  toolDurationMs?: number
  /** 工具执行所在容器任务 ID（envelope metadata.container_task_id 投影）。 */
  containerTaskId?: string
  toolError?: string
  /** 工具执行失败错误信息（后端新字段：CRITICAL CONTEXT 中 tool-role 消息携带的 error）。
   *  与 toolError 同义；映射时优先取 error，兼容旧 toolError 兜底。 */
  error?: string
  durationMs?: number
  attachments?: Array<{
    id?: string
    name: string
    type?: string
    mime_type?: string
    url: string
    size?: number
  }>
}

class ValidationError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'ValidationError'
  }
}

function validateSessionId(sessionId: string): void {
  if (!sessionId || sessionId.trim().length === 0) {
    throw new ValidationError('会话ID不能为空')
  }
}

/**
 * 后端消息 → 前端 Message 共享映射。
 *
 * 冷热路径同构的唯一入口：DB 历史加载（getMessages）与 new_message 流式事件
 * （messageHandler）都经它生成 parts[]——流式收到的消息与刷新后从数据库加载
 * 的数据形态一致，不再有两套 parts 构造逻辑。
 */
/** 工具结果消息（role=tool）映射：结果/结构化 envelope/错误/耗时字段投影。
 *  结果体超阈值统一截断为「预览+标记」（数据面瘦身批次 1.2，写入面与流式
 *  toolHandler 收敛到 truncateToolResultData 单一纯函数）；展开回填按
 *  sequence 单条重取时传 includeFullToolResults 旁路截断拿全量。 */
function buildToolResultMessage(
  backendMessage: BackendMessageResponse,
  sessionId: string,
  opts?: { includeFullToolResults?: boolean },
): Message {
  const keepFull = opts?.includeFullToolResults === true
  const msgSequence = backendMessage.sequence
  return {
    id: backendMessage.id,
    sessionId: sessionId,
    sequence: msgSequence ?? 0,
    role: 'tool',
    content: backendMessage.content,
    timestamp: backendMessage.timestamp,
    agentId: backendMessage.agentId,
    status: backendMessage.status || 'completed',
    toolCallId: backendMessage.toolCallId,
    toolName: backendMessage.toolName,
    toolArgs: backendMessage.toolArgs,
    // tool 消息的结果：后端把执行结果放在 content 里（分层持久化投影），
    // 旧路径放在 toolResult 字段。这里取 toolResult，为空则用 content 兜底，
    // 保证 merge 函数能把结果注入 assistant 的 tool_call part（ActivityCard 显示）。
    // 超阈值截断（content 兜底的全文同样截断，不再整份常驻）。
    toolResult: keepFull
      ? (backendMessage.toolResult ?? backendMessage.content)
      : truncateToolResultData(backendMessage.toolResult ?? backendMessage.content, msgSequence),
    // 结构化结果 envelope（result_data 投影）：与流式 tool_result 事件同源，
    // merge 时注入 tool_call part 的 resultData。null 归一为 undefined
    // （对齐流式 handler 的 ?? 语义，失败工具双侧均为 undefined）。
    toolResultData: keepFull
      ? (backendMessage.toolResultData ?? undefined)
      : truncateToolResultData(backendMessage.toolResultData ?? undefined, msgSequence),
    // 后端新字段为 error（tool-role 消息携带 status + error），旧字段为 toolError。
    // 优先取 error、兼容兜底，mergeConsecutiveAssistantMessages 据 toolError 判定失败。
    toolError: backendMessage.error ?? backendMessage.toolError,
    durationMs: backendMessage.toolDurationMs ?? backendMessage.durationMs,
    containerTaskId: backendMessage.containerTaskId,
    metadata: backendMessage.metadata,
  } as Message
}

const TOOL_CALL_STATUSES: readonly string[] = ['pending', 'running', 'completed', 'failed', 'cancelled']
const warnedUnknownToolCallStatuses = new Set<string>()

/**
 * 归一持久化 toolCall 状态：后端不填充 per-call status（OpenAI 形态无该字段），
 * 缺省/未知不猜 completed（未知 ≠ 成功）——落 pending 并 console.warn 一次
 * （同 MessageItem resolveToolStatus 样板；渲染 state 由 tool 消息权威派生，见
 * assembleNonToolParts / mergeConsecutiveAssistantMessages）。
 */
function normalizeToolCallStatus(raw: unknown): ToolCallStatus {
  const value = typeof raw === 'string' ? raw : ''
  if (TOOL_CALL_STATUSES.includes(value)) return value as ToolCallStatus
  if (value && !warnedUnknownToolCallStatuses.has(value)) {
    warnedUnknownToolCallStatuses.add(value)
    console.warn(`[session] 未知工具调用状态 "${value}"，按 pending 渲染`)
  }
  return 'pending'
}

/** 持久化 toolCalls 子项归一：兼容 ToolCallItem 与 OpenAI 双格式 → 前端 MessageToolCall */
function normalizePersistedToolCalls(
  rawList: Array<Record<string, unknown>>,
): MessageToolCall[] {
  return rawList.map((tc) => {
    const fn = (tc.function || {}) as { name?: unknown; arguments?: unknown }
    // OpenAI 规范的 arguments 是 JSON 字符串（持久化 rebuild 强制转字符串），
    // 解析回对象——与流式路径的 args（事件 payload 对象）结构一致。
    // 解析失败（截断/损坏数据）保留原值降级，不中断整批消息映射。
    let toolArgs = tc.toolArgs || fn.arguments || {}
    if (typeof toolArgs === 'string') {
      try {
        toolArgs = JSON.parse(toolArgs)
      } catch {
        // 非法 JSON：降级保留字符串
      }
    }
    return {
      call_id: (tc.callId || tc.id || '') as string,
      tool_name: (tc.toolName || fn.name || '') as string,
      tool_args: toolArgs as Record<string, unknown>,
      status: normalizeToolCallStatus(tc.status),
      result: tc.result,
      resultData: tc.resultData,
      error: tc.error as string | undefined,
      duration_ms: tc.durationMs as number | undefined,
      containerTaskId: tc.containerTaskId as string | undefined,
    }
  })
}

/** 思考内容恢复：顶层 reasoning_content 优先，兼容旧 metadata.thinkingContent */
function deriveThinking(backendMessage: BackendMessageResponse): Message['thinking'] {
  const reasoningContent = backendMessage.reasoningContent
  const thinkingStr =
    reasoningContent ||
    ((backendMessage.metadata?.thinkingContent ?? undefined) as string | undefined)
  if (thinkingStr && typeof thinkingStr === 'string' && thinkingStr.length > 0) {
    return { content: thinkingStr, isThinking: false }
  }
  return undefined
}

/** 组装非 tool 消息的 parts[]（思考 → 正文/system → tool_call，sequence 递增） */
function assembleNonToolParts(params: {
  backendMessage: BackendMessageResponse
  isSystemMsg: boolean
  thinking: Message['thinking']
  toolCalls?: MessageToolCall[]
}): MessagePart[] {
  const { backendMessage, isSystemMsg, thinking, toolCalls } = params
  const metadata = backendMessage.metadata

  const parts: MessagePart[] = []
  let seq = 0

  if (thinking?.content?.trim()) {
    parts.push({
      type: 'thinking',
      content: thinking.content,
      state: 'done',
      sequence: seq++,
    })
  }

  if (backendMessage.content?.trim()) {
    if (isSystemMsg) {
      parts.push({
        type: 'system',
        content: backendMessage.content,
        level:
          typeof metadata?.notification_level === 'string' && metadata.notification_level
            ? (metadata.notification_level as SystemLevel)
            : 'info',
        notificationType: (metadata?.notification_type as string) || 'task_notification',
        sequence: seq++,
      })
    } else {
      parts.push({
        type: 'text',
        content: backendMessage.content,
        state: 'done',
        sequence: seq++,
      })
    }
  }

  if (toolCalls && toolCalls.length > 0) {
    for (const tc of toolCalls) {
      parts.push({
        type: 'tool_call',
        callId: tc.call_id || '',
        name: tc.tool_name || '',
        args: tc.tool_args || {},
        // 无逐调用 status（后端 toolCalls 不填充）时按证据派生：error → 'error'；
        // 已带 result/resultData（终态证据）→ 'done'；否则 'streaming'（渲染
        // pending）——new_message 在工具执行前到达时不宣称假终态，终态由
        // tool_result 事件（热路径）或 mergeConsecutiveAssistantMessages 从
        // role=tool 消息派生（冷路径，session.ts 下方）落地。
        state: tc.error ? 'error' : (tc.result != null || tc.resultData != null) ? 'done' : 'streaming',
        result: tc.result,
        resultData: tc.resultData,
        error: tc.error,
        durationMs: tc.duration_ms,
        sequence: seq++,
        // 从后端 API 恢复 containerTaskId（tc 上是 camelCase 字段——误读
        // snake_case 恒 undefined），确保历史消息加载后工具卡片的"打开文件"
        // 能正确解析工作空间路径。
        containerTaskId: tc.containerTaskId || undefined,
      })
    }
  }

  return parts
}

/**
 * 后端消息 → 前端 Message 共享映射。
 *
 * 冷热路径同构的唯一入口：DB 历史加载（getMessages）与 new_message 流式事件
 * （messageHandler）都经它生成 parts[]——流式收到的消息与刷新后从数据库加载
 * 的数据形态一致，不再有两套 parts 构造逻辑。
 *
 * 按 role 分派：tool 结果消息走独立投影；其余消息组装通用 parts[]。
 */
export function mapBackendMessageToMessage(
  backendMessage: BackendMessageResponse,
  sessionId: string,
  opts?: { includeFullToolResults?: boolean },
): Message {
  if (backendMessage.role === 'tool') {
    return buildToolResultMessage(backendMessage, sessionId, opts)
  }

  const toolCalls =
    backendMessage.toolCalls && Array.isArray(backendMessage.toolCalls)
      ? normalizePersistedToolCalls(backendMessage.toolCalls)
      : undefined
  const thinking = deriveThinking(backendMessage)
  const metadata = backendMessage.metadata
  const isSystemMsg = checkIsSystemMessage(backendMessage.role, metadata)
  const parts = assembleNonToolParts({ backendMessage, isSystemMsg, thinking, toolCalls })

  const effectiveRole = isSystemMsg ? 'system' : backendMessage.role as Message['role']

  return {
    id: backendMessage.id,
    sessionId: sessionId,
    sequence: backendMessage.sequence ?? 0,
    role: effectiveRole,
    content: backendMessage.content,
    timestamp: backendMessage.timestamp,
    agentId: backendMessage.agentId,
    // 服务端权威 status 透传（中断 interrupted / 错误 error 半截消息；
    // 正常消息缺省 completed），前端 MessageItem 据此渲染中断/失败态。
    status: (backendMessage.status || 'completed') as Message['status'],
    metadata: {
      ...backendMessage.metadata,
      ...(backendMessage.agentName ? { agentName: backendMessage.agentName } : {}),
    },
    clientMessageId: (backendMessage.metadata?.client_message_id as string | undefined) ?? undefined,
    attachments: backendMessage.attachments,
    // 思考只落 thinking part（上方 assembleNonToolParts），不写顶层 thinking——
    // 显示主路径全走 parts，顶层双份是纯内存冗余（批次 1 数据面瘦身）。
    parts: parts.length > 0 ? parts : undefined,
  }
}

function isToolCallPart(part: MessagePart): part is ToolCallPart {
  return part.type === 'tool_call'
}

/**
 * assistant 消息的注入缓存项：tools = 注入所依据的紧随 tool 消息（身份元组），
 * out = 注入后的副本。
 */
interface AbsorbedAssistant {
  tools: Message[]
  out: Message
}

const absorbCache = new WeakMap<Message, AbsorbedAssistant>()

/**
 * 把 messages[index] 这条 assistant 之后紧随的 tool 消息的结果注入其 tool_call
 * part，返回 [注入后的副本, 紧随 tool 消息之后的位置]。tool 消息本身不消费丢弃。
 *
 * 注入落在源 part 对象上（副本的 parts 数组与源消息共享 part 对象）——冷路径的
 * tool 结果因此对 store 数据同样可见，preserveExistingToolResults 的结果保全
 * 依赖这一点。
 *
 * 副本按消息身份缓存：同一条 assistant 后面跟着同一批 tool 消息时直接复用上一帧
 * 的副本，不重读、不重拷贝、不重注入（注入幂等）。成立前提是消息对象不可变
 * （内容变了就是另一个对象）且 part 对象不在消息间共享。
 */
function absorbToolResults(messages: Message[], index: number): [Message, number] {
  const msg = messages[index]
  const cached = absorbCache.get(msg)
  if (cached) {
    let cursor = index + 1
    let matched = 0
    while (
      cursor < messages.length &&
      messages[cursor].role === 'tool' &&
      cached.tools[matched] === messages[cursor]
    ) {
      matched++
      cursor++
    }
    if (matched === cached.tools.length && (cursor === messages.length || messages[cursor].role !== 'tool')) {
      return [cached.out, cursor]
    }
  }

  const assistant: Message = { ...msg, parts: msg.parts ? [...msg.parts] : undefined }
  const toolParts = (assistant.parts ?? []).filter(isToolCallPart)
  const tools: Message[] = []
  let cursor = index + 1
  while (cursor < messages.length && messages[cursor].role === 'tool') {
    const tm = messages[cursor]
    tools.push(tm)
    const target = tm.toolCallId ? toolParts.find((p) => p.callId === tm.toolCallId) : undefined
    if (target) {
      target.result = tm.toolResult
      target.error = tm.toolError
      // 权威派生 tool_call part 的 state（与流式 toolHandler 等价：success === false
      // → 'error'，否则 'done'）。后端把工具执行结果持久化为 tool-role 消息的
      // status（completed/failed）+ error；tm.toolError 承载后端 error，tm.status
      // 承载后端 status。任一信号表明失败 → 'error'（刷新后失败工具不得显示
      // completed）。tm.status 运行时可为 'failed'，用 as string 比较规避
      // Message.status 联合类型未列 'failed' 的编译期告警。
      const failed = !!tm.toolError || (tm.status as string) === 'failed'
      target.state = failed ? 'error' : 'done'
      target.durationMs = tm.durationMs ?? target.durationMs
      // 结构化结果 envelope 注入（冷热一致性）：与流式 tool_result 事件的
      // result_data / container_task_id 同源，刷新后工具卡片的 diff 徽标、
      // 打开文件路径解析不降级。
      target.resultData = tm.toolResultData ?? target.resultData
      target.containerTaskId = tm.containerTaskId ?? target.containerTaskId
    }
    cursor++
  }
  absorbCache.set(msg, { tools, out: assistant })
  return [assistant, cursor]
}

/**
 * 对话轮次的折叠态：从一条 assistant 起，把其后连续的 assistant/tool 成员逐个折入。
 * 每个成员只缓存「最近一个前驱 → 折叠结果」。成员身份不变则整组命中——未变成员的
 * 正文与 parts 不被重读；只有发生变化的成员（及其后）重新折叠。
 */
interface GroupFold {
  /** 已折入的成员（组首在索引 0） */
  members: Message[]
  /** 组内非空 assistant 正文段数 */
  contentCount: number
  /** 前 contentCount-1 段的连接结果（段间以空行分隔） */
  contentHead: string
  /** 最后一段 */
  contentTail: string
  /** part.sequence 冲突消除态：已占用的 sequence */
  seenSequences: Set<number>
  /** 组内最大的已占用 sequence：续接基准，随处理推进单调递增 */
  maxSequence: number
  /** 冲突消除后的 part 副本，保持每条消息内 parts 的逻辑顺序（渲染层
   *  buildFragmentsFromParts 按 part.sequence 数值升序渲染） */
  parts: MessagePart[]
  /** 本折叠作为完整一轮的渲染行：单成员即成员本身；无正文且无 part 的空组回退为
   *  成员原样；否则合并为一条（与流式渲染同构：多轮工具调用在一个气泡里） */
  rows: Message[]
}

const foldCache = new WeakMap<Message, { prev: GroupFold | null; next: GroupFold }>()

function foldGroupMember(prev: GroupFold | null, member: Message): GroupFold {
  const cached = foldCache.get(member)
  if (cached && cached.prev === prev) return cached.next

  const members = prev ? [...prev.members, member] : [member]

  let contentCount = prev?.contentCount ?? 0
  let contentHead = prev?.contentHead ?? ''
  let contentTail = prev?.contentTail ?? ''
  if (member.role === 'assistant') {
    const content = member.content
    if (content?.trim()) {
      contentHead = contentCount === 1 ? contentTail : contentCount === 0 ? '' : `${contentHead}\n\n${contentTail}`
      contentTail = content
      contentCount++
    }
  }

  const seenSequences = new Set(prev?.seenSequences)
  let maxSequence = prev?.maxSequence ?? 0
  const parts = prev ? prev.parts.slice() : []
  for (const source of member.parts ?? []) {
    const part: MessagePart = { ...source }
    const seq = part.sequence
    if (seq != null && !seenSequences.has(seq)) {
      // 无冲突：保留原 sequence，仅更新基准
      seenSequences.add(seq)
      if (seq > maxSequence) maxSequence = seq
    } else {
      // 冲突或缺失：从当前最大 sequence +1 续接，保证单调且不与已有值碰撞
      maxSequence += 1
      while (seenSequences.has(maxSequence)) maxSequence += 1
      seenSequences.add(maxSequence)
      part.sequence = maxSequence
    }
    parts.push(part)
  }

  let rows: Message[]
  if (members.length === 1) {
    rows = members
  } else {
    const content =
      contentCount === 0 ? '' : contentCount === 1 ? contentTail : `${contentHead}\n\n${contentTail}`
    // 合并文本只取 assistant 的 content（tool 的结果已注入 assistant 的 tool_call part）
    rows =
      !content && parts.length === 0
        ? members
        : ([{ ...members[0], content, parts: parts.length > 0 ? parts : undefined }] as Message[])
  }

  const next: GroupFold = {
    members,
    contentCount,
    contentHead,
    contentTail,
    seenSequences,
    maxSequence,
    parts,
    rows,
  }
  foldCache.set(member, { prev, next })
  return next
}

/** 把 messages[index] 这条 assistant 及其紧随的 tool 消息依次折入 prev，返回
 *  [折叠结果, 紧随 tool 消息之后的位置]。成员顺序 = 「assistant 声明 → tool 结果」。 */
function foldAssistantWithTools(
  messages: Message[],
  index: number,
  prev: GroupFold | null,
): [GroupFold, number] {
  const [entry, cursor] = absorbToolResults(messages, index)
  let fold = foldGroupMember(prev, entry)
  for (let t = index + 1; t < cursor; t++) fold = foldGroupMember(fold, messages[t])
  return [fold, cursor]
}

/** 合并真正连续的 assistant 消息（仅用于历史 API 加载时的同一次响应拆分场景）
 *
 * 设计意图：后端可能将同一次 LLM 响应的 text 和 tool_calls 拆成多条 ExecutionRecordData
 * （如 assistant 声明 tool_call、tool 结果、assistant 基于结果的回答是同一轮响应的拆分），
 * 本函数将这些"真正连续"（中间无 user / system 消息分隔）的 assistant 合并回一个气泡，
 * 并把 tool 结果注入对应 tool_call part。
 *
 * 边界（多轮工具调用渲染）：
 *   - tool 消息始终保留在分组成员里：已吸收的 tool 行由渲染流水线
 *     （buildRenderableMessages）过滤，未吸收的照常渲染，合并逻辑不丢 tool 消息。
 *   - 一个对话轮次 = 一条 assistant 起、到下一条非 assistant/tool 消息止的连续序列，
 *     与流式渲染同构（流式时多轮工具调用的 part 都在同一个 assistant 上）。
 *   - 输出按消息身份缓存：输入里没变的消息，其渲染行（含 parts 数组）与上次调用是
 *     同一对象；一次流式帧只有变化的那条消息所在的行换新对象。
 *   - tool 结果注入落在源 part 对象上（见 absorbToolResults）。
 */
export function mergeConsecutiveAssistantMessages(messages: Message[]): Message[] {
  if (messages.length <= 1) return messages
  const result: Message[] = []
  let i = 0
  while (i < messages.length) {
    if (messages[i].role !== 'assistant') {
      result.push(messages[i])
      i++
      continue
    }
    let [group, cursor] = foldAssistantWithTools(messages, i, null)
    while (cursor < messages.length && messages[cursor].role === 'assistant') {
      const stepped = foldAssistantWithTools(messages, cursor, group)
      group = stepped[0]
      cursor = stepped[1]
    }
    result.push(...group.rows)
    i = cursor
  }
  return result
}

/** 会话列表端点的载荷形态：{threads} 包装（现行）或纯数组（兼容） */
type SessionListPayload = ThreadStateResponse[] | { threads?: ThreadStateResponse[] }

export async function getSessions(options: RetryOptions = {}): Promise<Session[]> {
  return requestWithRetry(async () => {
    // 只获取主管道会话（session_type=main_pipeline），过滤子任务管道
    const response = await apiClient.get<SessionListPayload>(API_ENDPOINTS.SESSIONS.LIST, {
      params: { session_type: 'main_pipeline', limit: 100 },
    })

    // 后端返回 {threads: [...], total: N} 格式，非纯数组
    const threads = Array.isArray(response.data)
      ? response.data
      : (response.data?.threads || [])
    // 服务端列表按 updated_at DESC 截断（端点硬编码 limit，无分页），新建后
    // 零活动的会话会被挤出窗口——登记表合并补回，侧栏/搜索映射/会话树分组
    // 不再丢新会话
    return mergeSessionsWithWatchlist(threads.map(mapThreadToSession))
  }, options)
}

export interface CreateSessionOptions {
  title?: string
  agentId?: string
  /**
   * 插件表单值整包（metadata 存储形状）。键 = 各插件 thread_fields 声明的
   * x_metadata_key（缺省 name），由表单层按声明映射——本层不感知具体字段。
   * 整体并入 metadata 落库（内核 create_session 合并默认后持久化，
   * initial_state 组装 execution_context 时按消费插件读取）。
   */
  fieldMetadata?: Record<string, string>
}

export async function createSession(
  options: CreateSessionOptions = {},
  retryOptions: RetryOptions = {},
): Promise<Session> {
  return requestWithRetry(async () => {
    const requestData: ThreadCreateRequest = {}

    if (options.title !== undefined) {
      requestData.title = options.title
      requestData.intent = options.title
    }

    if (options.agentId !== undefined) {
      requestData.agent_id = options.agentId
    }

    if (options.fieldMetadata && Object.keys(options.fieldMetadata).length > 0) {
      requestData.metadata = { ...(options.fieldMetadata ?? {}) }
    }

    const response = await apiClient.post<ThreadCreateResponse>(
      API_ENDPOINTS.SESSIONS.CREATE,
      requestData,
      {
        headers: {
          'X-Main-Agent-Request': 'true',
        },
      },
    )

    const threadState: ThreadStateResponse = {
      thread_id: response.data.thread_id,
      current_state: response.data.current_state || 'created',
      intent: response.data.intent || null,
      created_at: response.data.created_at,
      updated_at: response.data.updated_at || response.data.created_at,
      agent_id: response.data.agent_id || null,
      pipeline_ids: response.data.pipeline_ids || [],
      active_pipeline_id: response.data.active_pipeline_id || null,
      // metadata 必须回接：workspace 等出生值只在响应 metadata 里（内核合并
      // 默认后回显），不接则新建会话在缓存里丢 workspace、列表不聚合，直到
      // 下次列表刷新才自愈。响应缺 metadata（异常后端）时回退请求侧值。
      metadata: response.data.metadata ?? requestData.metadata,
    }

    return mapThreadToSession(threadState)
  }, retryOptions)
}

export async function deleteSession(sessionId: string, options: RetryOptions = {}): Promise<void> {
  validateSessionId(sessionId)

  return requestWithRetry(async () => {
    await apiClient.delete(API_ENDPOINTS.SESSIONS.DELETE(sessionId))
  }, options)
}

/** 消息列表端点的信封：{messages, total, has_more}，另可带存活中间态 */
interface MessageListPayload {
  messages?: BackendMessageResponse[]
  total?: number
  has_more?: boolean
  transient_states?: TransientStateEntry[]
}

export async function getMessages(
  sessionId: string,
  filters?: {
    agentId?: string
    parentId?: string
    pipelineRunId?: string
    depth?: number
    executorType?: 'agent' | 'tool' | 'user' | 'workflow'
    skip?: number
    limit?: number
    before_sequence?: number
    after_sequence?: number
    /** 前端内部标志（不映射为查询参数）：旁路工具结果截断，展开回填取全量用 */
    includeFullToolResults?: boolean
  },
  options: RetryOptions = {},
): Promise<{
  messages: Message[]
  total: number
  has_more: boolean
  /** 存活中间态（ADR 2026-08-27 §2.6）：寄存器未落库的流式快照，供刷新后重建占位。 */
  transient_states?: TransientStateEntry[]
}> {
  validateSessionId(sessionId)

  return requestWithRetry(async () => {
    const params: Record<string, string | number> = {}
    if (filters) {
      if (filters.agentId) params.agent_id = filters.agentId
      if (filters.parentId) params.parent_id = filters.parentId
      if (filters.pipelineRunId) params.pipeline_run_id = filters.pipelineRunId
      if (filters.depth !== undefined) params.depth = filters.depth
      if (filters.executorType) params.executor_type = filters.executorType
      if (filters.skip !== undefined) params.skip = filters.skip
      if (filters.limit !== undefined) params.limit = filters.limit
      if (filters.before_sequence !== undefined) params.before_sequence = filters.before_sequence
      if (filters.after_sequence !== undefined) params.after_sequence = filters.after_sequence
    }

    const response = await apiClient.get<MessageListPayload>(
      API_ENDPOINTS.MESSAGES.LIST(sessionId),
      { params },
    )

    // 后端 MessageListResponse 始终是对象格式 {messages, total, has_more}。
    // 防御传输层异常（拦截器返回 undefined / 204 无 body 等）：早退抛明确错误，
    // 避免直接读 response.data.messages 时抛出难排查的
    // 「Cannot read properties of undefined (reading 'data')」。
    // 不能静默降级为空列表：initFromAPI 是全量替换，空列表会误清空已渲染消息。
    const payload = response?.data
    if (!payload || typeof payload !== 'object') {
      throw new Error(
        `获取消息列表失败：响应缺少数据体 (session=${sessionId}, status=${response?.status ?? 'unknown'})`,
      )
    }

    const rawMessages = payload.messages || []
    const includeFullToolResults = filters?.includeFullToolResults === true
    const mapped = rawMessages.map((msg: BackendMessageResponse) =>
      mapBackendMessageToMessage(msg, sessionId, { includeFullToolResults }),
    )
    // has_more 为信封必带字段（kernel session_routes.rs 恒回 {messages,total,has_more}，
    // 空列表同样回 false）；缺失/类型不符属协议违反，fail-closed 抛错而非默认 false
    // （false 会让分页游标误判「没有更多历史」，静默丢失入口）。
    if (typeof payload.has_more !== 'boolean') {
      throw new Error(
        `获取消息列表失败：响应缺少 has_more 字段（协议违反）(session=${sessionId})`,
      )
    }
    // 数据层不合并：mergeConsecutiveAssistantMessages 会把子管道 50 条连续
    // assistant+tool 合成 1-2 条，合并后只保留组内第一条的 sequence，中间
    // sequence 丢失 → before_sequence 游标跳过中间消息 → 「加载到上面消息丢失」。
    // 合并移到渲染层，数据层保持原始消息、sequence 连续。
    return {
      messages: mapped,
      total: payload.total ?? rawMessages.length,
      has_more: payload.has_more,
      // 存活中间态透传（纯增字段向后兼容：旧后端/无中间态时缺省 undefined，
      // 消费方按无中间态处理，行为与现状一致）
      ...(Array.isArray(payload.transient_states)
        ? { transient_states: payload.transient_states as TransientStateEntry[] }
        : {}),
    }
  }, options)
}

interface ThreadUpdateRequest {
  /** 用户意图/标题（后端 intent 字段兼作会话标题） */
  intent?: string
  agent_id?: string | null
  metadata?: Record<string, unknown>
}

interface ThreadUpdateResponse {
  thread_id: string
  current_state: string
  intent: string | null
  created_at: string
  updated_at: string
  agent_id?: string | null
}

export async function updateSessionAgent(
  sessionId: string,
  agentId: string | null,
  options: RetryOptions = {},
): Promise<Session> {
  validateSessionId(sessionId)

  return requestWithRetry(async () => {
    // PATCH 返回完整的 ThreadResponse，无需二次 GET
    const response = await apiClient.patch<ThreadStateResponse>(
      API_ENDPOINTS.SESSIONS.UPDATE_AGENT(sessionId),
      { agent_id: agentId },
    )

    return mapThreadToSession(response.data)
  }, options)
}

/** 更新会话选项 */
interface UpdateSessionOptions extends RetryOptions {
  title?: string
  agentId?: string | null
  metadata?: Record<string, unknown>
}

export async function updateSession(
  sessionId: string,
  options: UpdateSessionOptions = {},
): Promise<Session> {
  const { title, agentId, metadata, ...retryOptions } = options

  validateSessionId(sessionId)

  return requestWithRetry(async () => {
    const requestData: ThreadUpdateRequest = {}
    if (title !== undefined) {
      requestData.intent = title
    }
    if (agentId !== undefined) {
      requestData.agent_id = agentId
    }
    if (metadata !== undefined) {
      requestData.metadata = metadata
    }

    const response = await apiClient.patch<ThreadUpdateResponse>(
      API_ENDPOINTS.SESSIONS.UPDATE(sessionId),
      requestData,
    )

    const threadState: ThreadStateResponse = {
      thread_id: response.data.thread_id || sessionId,
      current_state: response.data.current_state,
      intent: response.data.intent,
      created_at: response.data.created_at,
      updated_at: response.data.updated_at,
      agent_id: response.data.agent_id || null,
    }

    return mapThreadToSession(threadState)
  }, retryOptions)
}
