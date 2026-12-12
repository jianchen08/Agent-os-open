/**
 * InteractionMaterials — 判断页与产物直点共用件（FP-INTERACT AC-2/AC-3/AC-4/AC-7）
 *
 * 摘要卡展开后的判断材料页：需求描述原文（AC-3：不可折叠——展开即见，
 * 无二次点击）+ 判定条件 + 产物三区一页看全。产物项与摘要卡共用
 * ArtifactList 直点契约（AC-4：产物本身即入口，点击直接打开，不经判断页
 * 中转；screenshot 降级档点击展示 reason——「跑不起来」的原因写在卡上，
 * AC-7 呈现降级链的判断依据）。
 */

import { useState } from 'react'
import { LazyMarkdown } from '@/components/shared/markdown/LazyMarkdown'
import type { JudgmentArtifact, PendingInteraction } from '@/stores/interactionStore'

/** 产物 kind → 徽标文本（主题变量着色，不硬编码颜色） */
const KIND_LABEL: Record<JudgmentArtifact['kind'], string> = {
  file: '文件',
  code: '代码',
  link: '链接',
  page: '页面',
  app: '应用',
  screenshot: '截图',
}

export interface ArtifactListProps {
  artifacts: JudgmentArtifact[]
  /** 直点打开通道（AC-4）：非 screenshot 产物点击即回调；缺省无操作 */
  onOpenArtifact?: (artifact: JudgmentArtifact) => void
  /** 产物项 testid 前缀（摘要卡与判断页同屏时防 testid 冲突） */
  testIdPrefix?: string
}

/**
 * 产物项直点列表（AC-4/AC-7 共用件）。
 * 非 screenshot：点击回调 onOpenArtifact（直点直达）；screenshot 降级档：
 * 点击切换展示 reason，不做打开动作（运行实例不可用，原因即判断依据）。
 */
export function ArtifactList({
  artifacts,
  onOpenArtifact,
  testIdPrefix = 'artifact',
}: ArtifactListProps) {
  const [reasonShownId, setReasonShownId] = useState<string | null>(null)
  return (
    <div className="flex flex-wrap gap-2">
      {artifacts.map((art, idx) => {
        // LLM 现实会送重复产物（同 kind+target 多条）——React key 追加索引防
        // 冲突；data-testid 保持稳定契约（kind-target，载体测试按此查找）
        const key = `${art.kind}-${art.target}-${idx}`
        const isDegraded = art.kind === 'screenshot'
        return (
          <span key={key} className="inline-flex flex-col items-start gap-1">
            <button
              type="button"
              data-testid={`${testIdPrefix}-${art.kind}-${art.target}`}
              data-artifact-kind={art.kind}
              title={
                isDegraded
                  ? '点击查看无法打开运行实例的原因'
                  : `打开 ${art.label ?? art.target}`
              }
              onClick={() => {
                if (isDegraded) {
                  setReasonShownId((prev) => (prev === key ? null : key))
                } else {
                  onOpenArtifact?.(art)
                }
              }}
              className="border-border hover:bg-muted inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs transition-colors"
            >
              <span className="text-muted-foreground rounded bg-muted px-1 py-0.5">
                {KIND_LABEL[art.kind] ?? art.kind}
              </span>
              <span className="max-w-[16rem] truncate">{art.label ?? art.target}</span>
            </button>
            {isDegraded && reasonShownId === key && art.reason && (
              <span
                data-testid={`${testIdPrefix}-reason`}
                className="text-muted-foreground max-w-xs text-xs leading-snug"
              >
                {art.reason}
              </span>
            )}
          </span>
        )
      })}
    </div>
  )
}

export interface JudgmentMaterialsPageProps {
  interaction: PendingInteraction
  /** 判断页内产物直点通道（与摘要卡同契约） */
  onOpenArtifact?: (artifact: JudgmentArtifact) => void
}

/**
 * 判断页（摘要卡展开后的判断材料页）：
 * - 需求描述原文：直接渲染 description，无折叠入口（AC-3）
 * - 判定条件：judgmentCriteria（声明了才渲染）
 * - 产物：artifacts（声明了才渲染；直点同摘要卡契约）
 */
export function JudgmentMaterialsPage({ interaction, onOpenArtifact }: JudgmentMaterialsPageProps) {
  return (
    <div
      data-testid="judgment-page"
      className="border-border/50 bg-muted/20 rounded-lg border px-3 py-3"
    >
      <h4 className="text-muted-foreground mb-1 text-xs font-semibold">
        需求描述（原文）
      </h4>
      <section data-testid="judgment-requirement" className="text-sm">
        <LazyMarkdown content={interaction.description} />
      </section>

      {interaction.judgmentCriteria && (
        <>
          <h4 className="text-muted-foreground mb-1 mt-3 text-xs font-semibold">
            判定条件
          </h4>
          <section data-testid="judgment-criteria" className="text-sm">
            <LazyMarkdown content={interaction.judgmentCriteria} />
          </section>
        </>
      )}

      {!!interaction.artifacts?.length && (
        <>
          <h4 className="text-muted-foreground mb-1 mt-3 text-xs font-semibold">
            产物（点击直接打开）
          </h4>
          <section data-testid="judgment-page-artifacts" className="text-sm">
            <ArtifactList
              artifacts={interaction.artifacts}
              onOpenArtifact={onOpenArtifact}
              testIdPrefix="artifact-page"
            />
          </section>
        </>
      )}
    </div>
  )
}
