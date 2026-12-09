#!/usr/bin/env node
// 安装器更新语义守卫（更新≠卸载，用户裁定 2026-12-08）。
//
// 契约：安装器升级路径不得整树删除——模板 uninstallOldVersion 读
// UNINSTALL_REGISTRY_KEY 的 UninstallString 非空即 ExecWait 旧卸载器（实测
// ~230s 删几十万小文件）；拦截=自持 installer-custom.nsh 的 customInit
// （.onInit，先于该读取）先行清键令其判空早退。本脚本机械断言两件事：
//   1. 自持面：customInit 宏体内清键指令在位（防误删/重构丢失）；
//   2. 模板时序前提：electron-builder（app-builder-lib）模板的关键事实未
//      漂移——customInit 展开点在 .onInit 且不进 BUILD_UNINSTALLER 分支、
//      uninstallOldVersion 调用先于 registryAddInstallInfo 重写、判空早退
//      分支仍在、真卸载用 DeleteRegKey 删整键。任一漂移 → 本脚本红，
//      升级 electron-builder 时必须复检拦截面与时序结论。
//
// 用法：node scripts/check_installer_update_semantics.mjs（退出码 0=绿）。
import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const NSH_PATH = join(REPO_ROOT, "electron", "nsis", "installer-custom.nsh");
const TEMPLATE_DIR = join(REPO_ROOT, "node_modules", "app-builder-lib", "templates", "nsis");

// 统一归一 LF 再匹配（仓内 nsh 为 CRLF，模板为 LF，行尾差异不参与语义）
function readLf(path) {
  return readFileSync(path, "utf8").replace(/\r\n/g, "\n");
}

const failures = [];
function check(name, ok, detail) {
  if (ok) {
    console.log(`[update_semantics] PASS ${name}`);
  } else {
    failures.push(`${name}${detail ? ` — ${detail}` : ""}`);
    console.error(`[update_semantics] FAIL ${name}${detail ? ` — ${detail}` : ""}`);
  }
}

// ── 自持面断言 ──
const nsh = readLf(NSH_PATH);
// 提取 customInit 宏体（!macro customInit ... !macroend）
const macroMatch = nsh.match(/!macro customInit\n([\s\S]*?)\n!macroend/);
check("installer-custom.nsh 含 !macro customInit", macroMatch != null);
const macroBody = macroMatch ? macroMatch[1] : "";
check(
  "customInit 宏体内清 UninstallString（SHELL_CONTEXT）",
  /DeleteRegValue\s+SHELL_CONTEXT\s+"\$\{UNINSTALL_REGISTRY_KEY\}"\s+"UninstallString"/.test(macroBody),
);
check(
  "customInit 宏体内清 QuietUninstallString（SHELL_CONTEXT）",
  /DeleteRegValue\s+SHELL_CONTEXT\s+"\$\{UNINSTALL_REGISTRY_KEY\}"\s+"QuietUninstallString"/.test(macroBody),
);
check(
  "customInit 宏体内含 HKCU 显式兜底清键",
  /DeleteRegValue\s+HKEY_CURRENT_USER\s+"\$\{UNINSTALL_REGISTRY_KEY\}"\s+"UninstallString"/.test(macroBody),
);
check(
  "customInit 宏体内含 UNINSTALL_REGISTRY_KEY_2 ifdef 兜底",
  /!ifdef\s+UNINSTALL_REGISTRY_KEY_2[\s\S]*?DeleteRegValue[\s\S]*?!endif/.test(macroBody),
);
// package.json 挂接在位
const pkg = JSON.parse(readFileSync(join(REPO_ROOT, "package.json"), "utf8"));
check(
  "package.json build.nsis.include 指向 installer-custom.nsh",
  pkg.build?.nsis?.include === "electron/nsis/installer-custom.nsh",
  `现值=${JSON.stringify(pkg.build?.nsis?.include)}`,
);

// ── 模板时序前提断言（app-builder-lib 26.15.3 事实钉面）──
let hasTemplate = true;
try {
  readFileSync(join(TEMPLATE_DIR, "installer.nsi"), "utf8");
} catch {
  hasTemplate = false;
}
if (!hasTemplate) {
  // node_modules 缺失（如 CI 只装生产依赖）→ 跳过模板面，自持面结论仍执法
  console.log("[update_semantics] SKIP 模板面（node_modules/app-builder-lib 不在位）");
} else {
  // 1) customInit 展开点在 BUILD_UNINSTALLER 的 !else 分支（卸载器编译不含清键）
  const installerNsi = readLf(join(TEMPLATE_DIR, "installer.nsi"));
  const onInitMatch = installerNsi.match(/Function \.onInit([\s\S]*?)FunctionEnd/);
  check("模板 installer.nsi 含 .onInit", onInitMatch != null);
  const onInit = onInitMatch ? onInitMatch[1] : "";
  const elseIdx = onInit.indexOf("!else");
  const customInitIdx = onInit.indexOf("!insertmacro customInit");
  const buildUninstallerIdx = onInit.indexOf("!ifdef BUILD_UNINSTALLER");
  check(
    "customInit 展开点位于 BUILD_UNINSTALLER !else 分支之后（卸载器编译不含清键）",
    elseIdx !== -1 && customInitIdx !== -1 && buildUninstallerIdx !== -1 && customInitIdx > elseIdx && elseIdx > buildUninstallerIdx,
  );
  // 2) customInit 展开点晚于 initMultiUser（覆盖装目录检测不依赖被清的值）
  const initMultiUserIdx = onInit.indexOf("!insertmacro initMultiUser");
  check(
    "customInit 展开点晚于 initMultiUser（InstallLocation 检测在前）",
    initMultiUserIdx !== -1 && customInitIdx > initMultiUserIdx,
  );

  // 3) installSection：uninstallOldVersion 先于 registryAddInstallInfo
  const installSection = readLf(join(TEMPLATE_DIR, "installSection.nsh"));
  const uninstallOldIdx = installSection.indexOf("!insertmacro uninstallOldVersion");
  const registryAddIdx = installSection.indexOf("!insertmacro registryAddInstallInfo");
  check(
    "installSection.nsh：uninstallOldVersion 调用先于 registryAddInstallInfo（清→读→重写时序成立）",
    uninstallOldIdx !== -1 && registryAddIdx !== -1 && uninstallOldIdx < registryAddIdx,
  );

  // 4) installUtil：判空早退分支仍在（UninstallString 为空 → Return）
  const installUtil = readLf(join(TEMPLATE_DIR, "include", "installUtil.nsh"));
  const fnMatch = installUtil.match(/Function uninstallOldVersion([\s\S]*?)FunctionEnd/);
  check("模板 installUtil.nsh 含 Function uninstallOldVersion", fnMatch != null);
  const fnBody = fnMatch ? fnMatch[1] : "";
  const readIdx = fnBody.indexOf('${UNINSTALL_REGISTRY_KEY}" UninstallString');
  const emptyReturnIdx = fnBody.indexOf('$uninstallString == ""');
  check(
    "uninstallOldVersion 先读 UninstallString 且判空分支在位",
    readIdx !== -1 && emptyReturnIdx !== -1 && emptyReturnIdx > readIdx,
  );
  check(
    "uninstallOldVersion 含 ExecWait 旧卸载器（拦截对象存在性确认）",
    fnBody.includes("ExecWait"),
  );

  // 5) registryAddInstallInfo：无条件重写 UninstallString（ARP 条目恢复面）
  const installerNsh = readLf(join(TEMPLATE_DIR, "include", "installer.nsh"));
  const regMatch = installerNsh.match(/!macro registryAddInstallInfo([\s\S]*?)!macroend/);
  check("模板 include/installer.nsh 含 registryAddInstallInfo", regMatch != null);
  const regBody = regMatch ? regMatch[1] : "";
  check(
    "registryAddInstallInfo 无条件重写 UninstallString（清键后自愈面）",
    /WriteRegStr\s+SHELL_CONTEXT\s+"\$\{UNINSTALL_REGISTRY_KEY\}"\s+UninstallString/.test(regBody),
  );

  // 6) 真卸载：DeleteRegKey 删整键（不依赖值存在）
  const uninstallerNsh = readLf(join(TEMPLATE_DIR, "uninstaller.nsh"));
  check(
    "卸载器用 DeleteRegKey 删 UNINSTALL_REGISTRY_KEY 整键（真卸载不依赖值存在）",
    /DeleteRegKey\s+SHELL_CONTEXT\s+"\$\{UNINSTALL_REGISTRY_KEY\}"/.test(uninstallerNsh),
  );
}

if (failures.length > 0) {
  console.error(`[update_semantics] FAIL 共 ${failures.length} 项：`);
  for (const f of failures) console.error(`  - ${f}`);
  console.error("  处置：复跑调研（electron-builder 模板时序）并复检 installer-custom.nsh 拦截面");
  process.exit(1);
}
console.log("[update_semantics] 全绿：更新语义拦截面与模板时序前提在位");
