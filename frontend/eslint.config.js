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
  // Global ignores
  { ignores: GLOBAL_IGNORES },

  // Base JS + TS recommended rules
  js.configs.recommended,
  ...tseslint.configs.recommended,

  // Source files (non-test) - use tsconfig.app.json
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

  // OBS-R258-1 四态约定（先窄后宽，试点 pages 目录）：页面数据面禁裸用
  // useQuery，一律走 useAsyncResource / hooks/queries/* 标准入口按 status
  // 穷举渲染 loading/error/empty/ready。未迁移页面调用点逐行 eslint-disable
  // + HACK 原因登记（棘轮：新增调用点仍被拦）；扩张路径见
  // docs/working/前端空态失败态四态约定_OBS-R258-1.md
  {
    files: ['src/pages/**/*.tsx'],
    plugins: {
      'local-rules': localRules,
    },
    rules: PAGES_RULES,
  },

  // widget Action Bus 闸（ADR 2026-10-10-widget-action-bus）：widgets 目录禁
  // import '@/stores'（含子路径）——动作面走 useWidgetAction（内置域 host
  // adapter / ui_schema actionUri）、数据面走 datasourceUri，widget 不与具体
  // store 绑死。存量直连文件登记在 eslint-rules/widget-store-import-baseline.json
  // （error 级 + 棘轮：迁移一个删一个，基线清零后闸全量生效；防死锁——迁移
  // 前不红）。测试文件豁免见下方 test files 块。
  {
    files: ['src/components/schema/widgets/**/*.{ts,tsx}'],
    plugins: {
      'local-rules': localRules,
    },
    rules: WIDGETS_RULES,
  },

  // Test files - relaxed rules
  {
    files: [
      'src/**/*.test.{ts,tsx}',
      'src/**/__tests__/**/*.{ts,tsx}',
      'src/test/**/*.{ts,tsx}',
    ],
    rules: TEST_RULES,
  },

  // Disable type-checked rules for JS files (config files, scripts, etc.)
  // 用 **/* 匹配嵌套目录（scripts/*.mjs 等）；原先 * 只匹配根目录，scripts 下 mjs 漏配。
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
