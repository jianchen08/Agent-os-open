// frontend-lint 慢车道配置（type-aware，ADR 2026-11-30-frontend-lint-two-tier-fast-lane）。
//
// 在主配置规则面（单源 rule-sets.mjs）之上叠加 recommendedTypeChecked 升档：
// 需要 TypeScript Program 全量类型信息的规则（no-floating-promises、
// no-misused-promises 等）只在此车道执法。构建 Program 的成本 ∝ 项目规模
// （单文件也要百秒级），无法增量——本车道走 CI frontend-lint-type 车道 +
// nightly 全量（npm run lint:type），提交期不跑（提交期只跑快车道
// eslint.config.fast.js，经 scripts/eslint_commit_face.py 变更集入口）。
//
// 预设作用面必须限定 src/**：recommendedTypeChecked 原生无 files 过滤，裸铺开
// 会作用到 e2e/scripts 等 tsconfig.eslint.json（include: ["src"]）之外的面，
// 类型规则拿不到 parserServices 直接崩（exit 2，实测）。map 限定 = preset 与
// project 面对齐的官方子集形态。
//
// 检查强度链：慢车道 ⊇ 主配置（规则一条不删 + 类型规则只增）⊇ 快车道。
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

  // 升档点：type-checked 预设（含 no-floating-promises 等 type-aware 规则），
  // 作用面限定 src/**（与 tsconfig.eslint.json 的 project 面对齐，防 project
  // 外文件拿不到 parserServices 崩溃）
  ...tseslint.configs.recommendedTypeChecked.map((config) => ({
    ...config,
    files: ['src/**/*.{ts,tsx}'],
  })),

  // Source files (non-test) - use tsconfig.eslint.json（与主配置同 project）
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
      parserOptions: {
        project: './tsconfig.eslint.json',
        tsconfigRootDir: import.meta.dirname,
      },
    },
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

  // Disable type-checked rules for JS files（与主配置同款 JS 块：
  // config files, scripts, etc.；用 **/* 匹配嵌套目录）
  {
    files: ['**/*.{js,mjs,cjs}'],
    ...tseslint.configs.disableTypeChecked,
    languageOptions: {
      globals: {
        ...globals.node,
      },
    },
  },
)
