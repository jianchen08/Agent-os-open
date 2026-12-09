# vendor — 渲染件自包含 bundle（构建产物，随插件分发）

四个 esbuild IIFE bundle，由 frontend/node_modules 依赖打包（版本档：
pdfjs-dist 4.10.38 / docx-preview 0.4.x / pptx-preview 1.0.x / @e965/xlsx 0.20.3）。
host bundle 已退役这些依赖（package.json 同刀移除），唯一消费方是本插件沙箱页。

## 重建（在 frontend/ 下执行，产物覆盖回本目录）

```bash
npx esbuild <entry.mjs> --bundle --format=iife --platform=browser --minify \
  --external:@napi-rs/canvas --outfile=../plugins/shared/file_viewer_docs/vendor/<name>.bundle.js
```

entry 形态（临时文件，用完即删；`--external:@napi-rs/canvas` 仅 pdf 需要——
该包只服务 Node canvas 分支，浏览器路径不触达）：

- **pdf**：`import * as pdfjs from 'pdfjs-dist/legacy/build/pdf.min.mjs'` +
  `import * as worker from 'pdfjs-dist/legacy/build/pdf.worker.min.mjs'`；
  `globalThis.pdfjsWorker = worker; globalThis.pdfjsLib = pdfjs`。
  fake worker 主线程解析（沙箱 CSP 禁 blob:/data: worker，pdfjs 按
  `globalThis.pdfjsWorker?.WorkerMessageHandler` 回退查找）。
- **docx**：`import * as docx from 'docx-preview'`；`globalThis.docxRender = docx`。
- **pptx**：`import { init } from 'pptx-preview'`；`globalThis.pptxPreview = { init }`。
  **必须用 ESM 版（dist/pptx-preview.es.js）打包**——npm main 指向的 UMD 构建
  rollup globals 是占位名（`t.require$$0`），浏览器直载必坏。
- **excel**：`import * as XLSX from '@e965/xlsx/xlsx.mjs'` +
  `import * as cpt from '@e965/xlsx/dist/cpexcel.full.mjs'`；
  `XLSX.set_cptable(cpt); globalThis.XLSX = XLSX`。
  **cpexcel 码表必须烤入**：.xls（OLE2/BIFF）的 8-bit ANSI 中文字符串依赖
  真实码表（MF-1 教训，静默错值无告警）。

## 页面装配

`page_*.html` = `page_*.src.html` 的 `/*__VENDOR_BUNDLE__*/` 占位符替换为
对应 bundle 内联（document 页 = pdf + docx + pptx 三 bundle；table 页 = excel）。
改业务逻辑只改 src 模板后重新装配；bundle 内容变更须四页面同步重装。
