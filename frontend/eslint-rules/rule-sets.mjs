// eslint 规则单源：主配置（eslint.config.js，全量基线锁）、快车道
// （eslint.config.fast.js，提交期变更集）与慢车道（eslint.config.type.js，
// type-aware，CI/nightly）三方共享。单源原因：规则面多份拷贝必然漂移
// （主配置加规则忘同步快车道 = 快车道静默变弱），单源后结构测试
// （tests/gates/test_frontend_lint_two_tier.py）锁死引用关系。
//
// 分层契约（ADR 2026-11-30-frontend-lint-two-tier-fast-lane）：
// - 主配置与快车道：本模块规则集原样使用（检查强度一致，无 project）；
// - 慢车道：本模块规则集 + recommendedTypeChecked 升档（type-aware 只增不减）。
// 纯数据模块：零 import、零副作用——坏一处即三车道同炸（fail-loud）。

export const GLOBAL_IGNORES = [
  'dist',
  'node_modules',
  'coverage',
  'test-results',
  'playwright-report',
  'tmp',
  '*.config.js',
  '*.config.ts',
  '**/*.cjs',
]

// src 块规则（主/快/慢三车道共用；error 升档与基线棘轮语义见各规则归因注释，
// 真值 = eslint.config.js 同名规则注释 + .github/frontend-baseline.txt）
export const SRC_RULES = {
  // React Hooks - recommended rules (excludes extra-strict compiler rules
  // that produce false positives with React 19)
  'react-hooks/rules-of-hooks': 'error',
  'react-hooks/exhaustive-deps': 'error',

  // React Refresh - only for component files
  'react-refresh/only-export-components': [
    'error',
    { allowConstantExport: true },
  ],

  // Import ordering: React -> third-party -> internal (@/) -> relative
  'import-x/order': [
    'error',
    {
      groups: [
        'builtin',
        'external',
        'internal',
        ['parent', 'sibling', 'index'],
        'type',
      ],
      'newlines-between': 'never',
      alphabetize: { order: 'asc', caseInsensitive: true },
      distinctGroup: false,
    },
  ],
  'import-x/no-duplicates': 'error',
  'import-x/no-unresolved': 'off',

  // TypeScript rules
  '@typescript-eslint/no-explicit-any': 'error',
  '@typescript-eslint/no-unused-vars': [
    'error',
    {
      argsIgnorePattern: '^_',
      varsIgnorePattern: '^_',
      caughtErrorsIgnorePattern: '^_',
    },
  ],
  '@typescript-eslint/consistent-type-imports': [
    'error',
    { prefer: 'type-imports', fixStyle: 'inline-type-imports' },
  ],
  '@typescript-eslint/no-empty-interface': 'off',
  '@typescript-eslint/no-empty-object-type': 'off',
  '@typescript-eslint/no-non-null-assertion': 'error',

  // General code quality
  'no-console': ['error', { allow: ['warn', 'error'] }],
  'no-restricted-syntax': [
    'error',
    {
      selector: 'JSXAttribute[name.name="style"] > JSXExpressionContainer',
      message:
        'Avoid inline styles. Use Tailwind CSS classes or a CSS module instead. If necessary, add an eslint-disable comment.',
    },
    // 统一审查 §一 / §3.3 P3：getStatusStyle 重复定义，统一到 shared/StatusBadge
    {
      selector: "FunctionDeclaration[id.name='getStatusStyle']",
      message:
        '禁止定义 getStatusStyle：使用 shared/StatusBadge（前端设计统一审查 §一）。',
    },
    {
      selector: "VariableDeclarator[id.name='getStatusStyle']",
      message:
        '禁止定义 getStatusStyle：使用 shared/StatusBadge（前端设计统一审查 §一）。',
    },
    // 统一审查 §二 N1：<a href="/..."> 导致整页刷新，统一到 useNavigate / PageShell
    {
      selector:
        "JSXOpeningElement[name.name='a'] > JSXAttribute[name.name='href'] > Literal[value=/^\\//]",
      message:
        '禁止 <a href="/..."> 做 SPA 内部导航（整页刷新）：使用 useNavigate 或 shared/PageShell（前端设计统一审查 N1）。',
    },
  ],

  // Relax overly strict defaults for React projects
  '@typescript-eslint/no-require-imports': 'off',

  // OBS-R258-1：禁吞错误（空 catch / 只 console 的 catch / .catch 静默兜底）。
  // 豁免登记 = catch 块/处理函数体内 `// HACK: <原因>` 注释。
  'local-rules/no-swallowed-errors': 'error',
}

// OBS-R258-1 四态约定（先窄后宽，试点 pages 目录）：页面数据面禁裸用
// useQuery，一律走 useAsyncResource / hooks/queries/* 标准入口按 status
// 穷举渲染 loading/error/empty/ready。未迁移页面调用点逐行 eslint-disable
// + HACK 原因登记（棘轮：新增调用点仍被拦）；扩张路径见
// docs/working/前端空态失败态四态约定_OBS-R258-1.md
export const PAGES_RULES = {
  'local-rules/no-bare-usequery-in-pages': 'error',
}

// widget Action Bus 闸（ADR 2026-10-10-widget-action-bus）：widgets 目录禁
// import '@/stores'（含子路径）——动作面走 useWidgetAction（内置域 host
// adapter / ui_schema actionUri）、数据面走 datasourceUri，widget 不与具体
// store 绑死。存量直连文件登记在 eslint-rules/widget-store-import-baseline.json
// （error 级 + 棘轮：迁移一个删一个，基线清零后闸全量生效；防死锁——迁移
// 前不红）。测试文件豁免见 TEST_RULES。
export const WIDGETS_RULES = {
  'local-rules/no-widget-store-imports': 'error',
}

// Test files - relaxed rules
export const TEST_RULES = {
  '@typescript-eslint/no-explicit-any': 'off',
  '@typescript-eslint/no-non-null-assertion': 'off',
  'no-console': 'off',
  'react-refresh/only-export-components': 'off',
  // 测试断言错误路径属正常（mock 拒绝/catch 断言），两条 OBS-R258-1 规则只在生产面执法；
  // widget store 闸同豁免（mock store 属测试正当依赖）
  'local-rules/no-swallowed-errors': 'off',
  'local-rules/no-bare-usequery-in-pages': 'off',
  'local-rules/no-widget-store-imports': 'off',
}
