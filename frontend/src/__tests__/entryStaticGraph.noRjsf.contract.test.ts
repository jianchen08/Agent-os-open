// @feature FP-T12 前端适配 | @ci: frontend-test
// @feature FP-T12 前端适配 | @ci: frontend-test
/**
 * 首屏静态 import 图守卫（RJSF 表单引擎链移出首屏）：
 * 从入口 src/main.tsx 出发，只沿**会被打进 bundle 的静态边**遍历——
 * - `import` / `export … from` 是静态边；
 * - `import type` / `export type` 语句被擦除，不算边；
 * - 其余写法一律按静态边算：本仓 tsconfig 开 verbatimModuleSyntax，
 *   `import { type A } from 'x'` 会被 esbuild 保留为副作用导入；
 * - 动态 `import()` 不算边（它正是 RJSF 链进入运行时的通道）。
 * 守卫两条：图内任何模块都不得静态引用 @rjsf/* 与 ajv；RjsfForm 模块本身不得在图内
 * （失败信息给出静态路径，指明是哪条引用把它拖回首屏）。
 */
import { existsSync, readFileSync, statSync } from 'node:fs'
import { dirname, join, relative, resolve } from 'node:path'
import ts from 'typescript'
import { describe, expect, it } from 'vitest'

const SRC = resolve(process.cwd(), 'src')
const ENTRY = join(SRC, 'main.tsx')
/** RJSF 表单引擎链的裸包名 */
const RJSF_ENGINE = /^(@rjsf\/|ajv($|\/))/
const LOCAL_EXTENSIONS = ['.ts', '.tsx', '.js', '.jsx', '.mjs']

function scriptKindOf(fileName: string): ts.ScriptKind {
  if (fileName.endsWith('.tsx')) return ts.ScriptKind.TSX
  if (fileName.endsWith('.jsx') || fileName.endsWith('.js') || fileName.endsWith('.mjs')) return ts.ScriptKind.JSX
  return ts.ScriptKind.TS
}

/** 模块的静态依赖说明符（判别规则见文件头；不含动态 import()） */
function staticImportSpecifiers(sourceText: string, fileName = 'module.tsx'): string[] {
  const sourceFile = ts.createSourceFile(fileName, sourceText, ts.ScriptTarget.Latest, true, scriptKindOf(fileName))
  const specifiers: string[] = []
  const visit = (node: ts.Node): void => {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      if (!node.importClause?.isTypeOnly) specifiers.push(node.moduleSpecifier.text)
    } else if (
      ts.isExportDeclaration(node)
      && node.moduleSpecifier
      && ts.isStringLiteral(node.moduleSpecifier)
    ) {
      if (!node.isTypeOnly) specifiers.push(node.moduleSpecifier.text)
    }
    ts.forEachChild(node, visit)
  }
  visit(sourceFile)
  return specifiers
}

/** 别名/相对说明符 → 本地源文件（`@/` 及其子前缀均映射到 src/ 同名子目录，见 vite.config.ts resolve.alias） */
function toLocalFile(fromFile: string, specifier: string): string | null {
  if (!specifier.startsWith('.') && !specifier.startsWith('@/')) return null
  const base = specifier.startsWith('@/')
    ? join(SRC, specifier.slice(2))
    : resolve(dirname(fromFile), specifier)
  const candidates = [base, ...LOCAL_EXTENSIONS.map((ext) => base + ext), ...LOCAL_EXTENSIONS.map((ext) => join(base, `index${ext}`))]
  return candidates.find((candidate) => existsSync(candidate) && statSync(candidate).isFile()) ?? null
}

/** 入口静态可达的本地模块集（值 = 把它拉进来的那个模块），以及图内出现的裸包名 */
function collectEntryStaticGraph(): { parents: Map<string, string | null>; bareSpecifiers: Map<string, string> } {
  const parents = new Map<string, string | null>([[ENTRY, null]])
  const bareSpecifiers = new Map<string, string>()
  const queue = [ENTRY]
  while (queue.length > 0) {
    const file = queue.shift() as string
    for (const specifier of staticImportSpecifiers(readFileSync(file, 'utf8'), file)) {
      const local = toLocalFile(file, specifier)
      if (local) {
        if (!parents.has(local)) {
          parents.set(local, file)
          queue.push(local)
        }
      } else if (!bareSpecifiers.has(specifier)) {
        bareSpecifiers.set(specifier, file)
      }
    }
  }
  return { parents, bareSpecifiers }
}

/** 从入口到 target 的静态路径（供失败信息定位） */
function staticPathTo(parents: Map<string, string | null>, target: string): string[] {
  const chain: string[] = []
  for (let cur: string | null = target; cur; cur = parents.get(cur) ?? null) chain.unshift(relative(SRC, cur))
  return chain
}

describe('staticImportSpecifiers 判别（与打包器的擦除规则同口径）', () => {
  it('静态 import / re-export 是边；import type / export type 语句不是边', () => {
    expect(
      staticImportSpecifiers(`
        import { RjsfForm } from '@/services/schema/RjsfForm'
        export { RjsfForm as Form } from '@/services/schema/RjsfForm'
        import type { RjsfFormProps } from '@/services/schema/RjsfForm'
        export type { RjsfFormProps } from '@/services/schema/RjsfForm'
        import 'side-effect.css'
      `),
    ).toEqual(['@/services/schema/RjsfForm', '@/services/schema/RjsfForm', 'side-effect.css'])
  })

  it('全 type 具名导入仍是边（verbatimModuleSyntax 保留为副作用导入）；默认导入在场同样是边', () => {
    expect(
      staticImportSpecifiers(`
        import { type RjsfFormProps, type SchemaOption } from '@/services/schema/RjsfForm'
        import Form, { type RjsfFormProps } from '@/services/schema/RjsfForm'
        export { type RjsfFormProps } from '@/services/schema/RjsfForm'
      `),
    ).toEqual(['@/services/schema/RjsfForm', '@/services/schema/RjsfForm', '@/services/schema/RjsfForm'])
  })

  it('动态 import() 不是边（.tsx 源按 TSX 解析）', () => {
    expect(
      staticImportSpecifiers(
        `const RjsfForm = lazy(() => import('@/services/schema/RjsfForm'))
         export const el = <RjsfForm fields={[]} />`,
        'widget.tsx',
      ),
    ).toEqual([])
  })
})

describe('首屏静态 import 图不含 RJSF 表单引擎链', () => {
  const { parents, bareSpecifiers } = collectEntryStaticGraph()

  it('图内没有任何模块静态引用 @rjsf/* 或 ajv', () => {
    const offenders = [...bareSpecifiers]
      .filter(([specifier]) => RJSF_ENGINE.test(specifier))
      .map(([specifier, file]) => `${specifier} ← ${relative(SRC, file)}`)
    expect(offenders).toEqual([])
  })

  it('RjsfForm 模块不在入口静态可达集内', () => {
    const rjsfForm = join(SRC, 'services', 'schema', 'RjsfForm.tsx')
    const reached = parents.has(rjsfForm)
    // 失败信息带上完整静态路径：指明是哪条引用把引擎链拖回首屏
    expect(reached ? staticPathTo(parents, rjsfForm) : []).toEqual([])
  })
})
