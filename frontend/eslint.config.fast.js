// frontend-lint 快车道配置（提交期变更集 lint 用，ADR 2026-11-30-frontend-lint-two-tier-fast-lane）。
//
// 与 eslint.config.js（主配置）的规则面同源（eslint-rules/rule-sets.mjs），
// 唯一区别是不带 parserOptions.project——type-aware linting 需要 TypeScript
// 构建整个 Program 获得全量类型信息，成本 ∝ 项目规模而与本次 lint 文件数无关
// （单文件也 ~110s+），这是 lint 无法增量的根因。去掉 project 后本配置对变更集
// 秒级出结果。
//
// 当前主配置启用的规则全部不需要类型信息（recommended 预设非 type-checked、
// eslint-rules/local-rules.mjs 无 parserServices 引用），因此本配置检查强度
// 与主配置一致，无规则降级。type-aware 规则在 eslint.config.type.js（慢车道：
// npm run lint:type，走 CI frontend-lint-type / nightly 全量）。
import js from '@eslint/js'
import globals from 'globals'
import tseslint from 'typescript-eslint'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import importX from 'eslint-plugin-import-x'
import localRules from './eslint-rules/local-rules.mjs'
import {
  GLOBAL_IGNORES,
  SRC_RULES,
  PAGES_RULES,
  WIDGETS_RULES,
  TEST_RULES,
} from './eslint-rules/rule-sets.mjs'

export default tseslint.config(
  { ignores: GLOBAL_IGNORES },

  js.configs.recommended,
  ...tseslint.configs.recommended,

  // Source files (non-test) - 规则面与主配置同源，无 parserOptions.project
  {
    files: ['src/**/*.{ts,tsx}'],
    plugins: {
      'react-hooks': reactHooks,
      'react-refresh': reactRefresh,
      'import-x': importX,
      'local-rules': localRules,
    },
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
      globals: {
        ...globals.browser,
        ...globals.es2022,
      },
    },
    // alias 解析设置必须与主配置同款：import-x/order 的分组归类依赖 resolver
    // 能把 `@/` 解析成 internal——缺 settings 时 unresolved 被归入更早分组，
    // 对同一文件产生主配置没有的 order 误报（main.tsx 实证）。resolver 读
    // tsconfig paths 映射，不建 TS Program，不影响快车道秒级契约。
    settings: {
      'import-x/resolver': {
        typescript: {
          alwaysTryTypes: true,
          project: './tsconfig.eslint.json',
        },
        node: true,
      },
    },
    rules: SRC_RULES,
  },

  // OBS-R258-1 四态约定（pages 块，规则单源）
  {
    files: ['src/pages/**/*.tsx'],
    plugins: {
      'local-rules': localRules,
    },
    rules: PAGES_RULES,
  },

  // widget Action Bus 闸（widgets 块，规则单源）
  {
    files: ['src/components/schema/widgets/**/*.{ts,tsx}'],
    plugins: {
      'local-rules': localRules,
    },
    rules: WIDGETS_RULES,
  },

  // Test files - relaxed rules（规则单源）
  {
    files: [
      'src/**/*.test.{ts,tsx}',
      'src/**/__tests__/**/*.{ts,tsx}',
      'src/test/**/*.{ts,tsx}',
    ],
    rules: TEST_RULES,
  },

  // JS files - node globals（与主配置 JS 块同面：config/scripts 等 .mjs 无 DOM
  // 面文件；主配置在此块的 disableTypeChecked 对本配置是空操作——没有类型规则
  // 可关，故只保留等效项 node globals）
  {
    files: ['**/*.{js,mjs,cjs}'],
    languageOptions: {
      globals: {
        ...globals.node,
      },
    },
  },
)
