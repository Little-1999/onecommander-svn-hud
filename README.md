# SvnHud

一款配合 One Commander 使用的 SVN 辅助工具。它在后台常驻运行，在 One Commander 当前活动的窗格上方显示一条状态栏，把「更新、提交、查看日志」三项常用操作集中到一处；同时在 Windows 右键菜单中增加一个子菜单，方便复制文件名和文件的 SVN 链接。

整个过程不改动、不替换、也不重新编译 One Commander 本身的任何文件。

<img src="docs/images/hud-bar.png" width="760">

> 运行环境：Windows 10 / 11（64 位），One Commander **3.108**（其他版本见「版本兼容性」）。程序已打包为独立可执行文件，运行的电脑上无需安装 Python；配置文件和日志存放在 `%APPDATA%\SvnHud\`。

---

## 背景与设计取舍

One Commander 没有向第三方开放工具栏、状态栏或自定义命令的入口，官方提供的扩展能力仅限脚本、文件动作、主题和快捷命令。在这一限制下，实现本工具有两种可选思路：

| 路径 | 代价 |
|---|---|
| 改动 One Commander 源码并重新编译 | 做好的程序会和 One Commander 的版本强绑定，One Commander 每次升级都要跟着重新适配；分发给别人的也是一个被改过的 One Commander 版本 |
| 独立进程 + 状态栏浮层（本项目采用） | 不改动 One Commander 的任何文件；代价是窗格位置需要自己判断，详见「已知限制」 |

本项目采用第二种方式，与 One Commander 保持完全独立、互不依赖；读取状态和执行命令都走 Windows 提供的公开接口，不触碰 One Commander 内部文件。

### 状态读取

| 数据 | 来源 |
|---|---|
| 当前活动窗格与所在路径 | 优先读取 One Commander 自己的会话文件：`Tabs*.json` 中 `SortOrder` 为 0 的记录即当前标签的目录，`Window-Personal.json` 的 `ActiveBrowserNumber` 指出活跃窗格。取不到时退回 Windows UI Automation 读取地址栏文本，并要求该文本同时满足「位于窗格顶部条内」与「末级目录名与窗口标题一致」两项校验 |
| 本地改动与远程版本 | 在本机执行 `svn status`、`svn info` 查询 |
| 文件的 SVN 链接 | 直接读取本地版本库目录 `.svn/wc.db` 中的记录，不依赖 `svn.exe` |
| 提交、更新、查看日志 | 调用本机已安装的 TortoiseSVN（`TortoiseProc.exe`），沿用其原生对话框界面 |

---

## 功能

### 状态栏

<img src="docs/images/update-flow.png" width="720">

| 动作 | 行为 |
|---|---|
| **↻&nbsp;更&nbsp;新** | 先在后台静默执行 `svn status -u` 检查远程是否有新提交：若没有更新，直接在状态栏显示当前版本号，不弹窗；若有更新，再打开 TortoiseSVN 自带的更新窗口 |
| **↑&nbsp;提&nbsp;交** | 先检查本地是否有改动：没有改动就提示暂无可提交内容；有改动时，无论设置如何，都会打开 TortoiseSVN 自带的提交窗口 |
| **≡&nbsp;日&nbsp;志** | 打开 TortoiseSVN 自带的版本历史记录（Revision Log） |

- 所有弹窗都由 TortoiseSVN 自己创建和管理，操作方式与手动调用一致，不会被自动关闭。
- 当前目录不属于任何 SVN 工作副本（向上逐级查找都没有 `.svn` 目录）时，状态栏会自动隐藏。
- 默认只在 One Commander 处于前台时显示；关闭这一限制后，状态栏会悬浮在其他应用窗口之上。

### 右键子菜单「复制（SVN）」

<img src="docs/images/context-submenu.png" width="720">

| 子项 | 剪贴板内容 |
|---|---|
| 复制文件名（含后缀） | `example-report.xlsx` |
| 复制文件名（不含后缀） | `example-report`（文件夹仍保持原名） |
| 复制 SVN 链接 | `http://svn.example.com/repo/trunk/docs/…`，已解码为可读地址，不是 `%E4%B8%AD` 这类转义串 |

- 支持多选：多个文件按行依次复制到剪贴板。由于需要逐个文件处理后再合并结果，耗时会随选中数量增加而变长（约 50 项需 5–8 秒），过程中不弹出窗口。
- 尚未纳入版本控制的文件（状态为 `?`）不会生成链接，仅给出提示；已纳入版本控制的文件夹可以直接复制链接。
- 这三个子项属于 Windows 右键菜单扩展，只能出现在菜单的扩展区域，与 Bandizip、TortoiseSVN 等条目并列。One Commander 自身的菜单项（剪切、复制、粘贴、复制为路径等）不开放扩展注册，因此这里把三项合并为一个带图标的子菜单。
- 默认注册到当前用户的注册表项（`HKCU`），不需要管理员权限；也可以在状态栏右键菜单中取消注册。

---

## 安装

### 方式一：预编译包

本仓库暂不提供编译好的可执行文件。未做数字签名的 PyInstaller 打包程序容易被安全软件误报为病毒，因此没有放在 Releases 中分发。

获取成品包时，需保持以下目录结构：

```
SvnHud.exe
SvnClip\            ← 必须与 SvnHud.exe 放在同一目录，右键命令由此程序执行
   SvnClip.exe
   _internal\
```

双击 `SvnHud.exe` 即可启动，程序没有主窗口，会在后台常驻运行。需要开机自动启动时，可在状态栏右键菜单中勾选「随 Windows 登录启动」。

### 方式二：从源码构建

需要 Python 3.10 及以上版本，以及 `pyside6`、`comtypes`、`pyinstaller` 三个依赖；具体打包命令见 [`打包命令.txt`](打包命令.txt)。

打包模式按用途区分：

| 组件 | 模式 | 原因 |
|---|---|---|
| 状态栏 `SvnHud.exe` | 单文件 | 方便分发；首次启动约 1.2 秒 |
| 右键菜单程序 `SvnClip.exe` | 目录 | 启动约 0.35 秒，右键操作对响应速度要求较高 |

### 卸载

1. 在状态栏右键菜单中取消「随 Windows 登录启动」；
2. 退出后台程序；
3. 删除 `%APPDATA%\SvnHud`；
4. 如需一并清除右键菜单项，先在菜单中取消勾选「右键菜单：复制文件名 / SVN 链接」，程序会自动删除对应的注册表项。

### 前置条件

| 项 | 要求 |
|---|---|
| 系统 | Windows 10 / 11 |
| One Commander | 必需。状态栏依附于它的文件窗格；**仅 3.108 已验证**，其余版本见下方「版本兼容性」 |
| TortoiseSVN | 建议安装。未安装时，「更新 / 提交 / 日志」和「复制 SVN 链接」不可用，复制文件名功能不受影响 |
| Python | 仅在从源码运行或打包时需要 |

### 版本兼容性

本工具不调用 One Commander 的私有接口，只依赖两项外部可见的信息：窗格顶部条的界面结构（通过 Windows UI Automation 只读查询），以及 One Commander 自己写出的会话文件（`Tabs*.json`、`Window-Personal.json`）。这两项都不属于公开约定，会随版本调整，因此无法承诺跨版本通用。

| One Commander 版本 | 状态 | 说明 |
|---|---|---|
| 3.108.0（当前最新） | 已验证 | 2026-03-06 发布。界面读取与会话文件两条路径均正常 |
| 3.3.6 | 实测不可用 | 地址栏在界面层只剩类型名（`Rapidrive.PathData` 等），会话文件格式也不同；两条路径都取不到活跃目录，状态栏不会出现 |
| 其他版本 | 未验证 | 不保证可用，表现以 `SvnHud.exe --probe` 的输出为准 |

官方发布说明中没有与界面结构或路径获取方式相关的条目，无法据此确定变更发生在哪一版，因此上表只列实测结果，不做版本区间推断。

需要在其他版本上试用时，先运行 `SvnHud.exe --probe`，把 `%APPDATA%\SvnHud\probe.txt` 一并反馈。能否适配，取决于该版本是否仍能通过上述两项信息定位到活跃目录。

---

## 故障排查

| 现象 | 处理 |
|---|---|
| 状态栏不显示 | ① 当前目录不属于 SVN 工作副本，先切换到含 `.svn` 的目录；② 开启了「仅前台显示」，而 One Commander 不在前台；③ 找不到 `svn.exe`，请确认 TortoiseSVN 安装在默认路径，或已加入系统 `PATH` |
| 右键菜单无「复制（SVN）」 | ① 确认 `SvnHud.exe` 正在运行，且该菜单项已勾选；② 重启 One Commander，右键菜单会在启动时重新加载；③ 确认 `SvnClip\` 与 `SvnHud.exe` 在同一目录，移动过目录后需重新勾选，以刷新注册路径 |
| 提示「未纳入版本库」 | 目标文件仍是 `?` 未纳入状态，先执行 `svn add`；文件夹可直接复制链接 |
| 提示「认证失败」 | 先用 TortoiseSVN 手动执行一次更新或提交，并勾选保存凭据；凭据会写入 Windows 凭据管理器，之后本工具直接复用。**本工具本身不保存任何密码。** |
| 状态栏显示在非当前活动的窗格上 | 见「已知限制」第一条。在目标窗格内单击一次即可重新定位 |
| 状态栏完全不显示、且换目录无效 | 先确认 One Commander 版本：本文档只覆盖 3.108，其他版本见「版本兼容性」。版本无误时运行 `SvnHud.exe --probe`，报告会给出窗口句柄、OC 版本、地址栏是否取到。若「路径来源」为「无」，把 `%APPDATA%\SvnHud\probe.txt` 一并反馈 |
| 安全软件报毒 | 未做数字签名的 PyInstaller 打包程序属于常见误报，加入安全软件的信任列表即可 |

---

## 已知限制

1. **活跃窗格以 One Commander 自己记录的 `ActiveBrowserNumber` 为准。** 该值不可用时才退回「焦点变化 + 鼠标位置」推断；若只用键盘切换窗格、鼠标停留在另一侧，推断结果可能出现短暂偏差。
2. **状态栏依赖 One Commander 的界面结构与会话文件，跨版本不通用。** 目前仅 3.108 验证可用；3.3.6 上两条路径都取不到活跃目录，状态栏不会显示，也不会退化成显示一个猜测的目录。其他版本请先对照「版本兼容性」。
3. **可执行文件未做数字签名**，首次运行时可能被 SmartScreen 拦截。
4. **右键菜单项只能注册到扩展区域。** 这是 Windows 右键菜单扩展机制的限制，并非本项目的选择。

---

## 隐私与数据

- 除了你本机配置的 SVN 服务器，以及 TortoiseSVN 自身的网络通信外，本工具不发起任何网络请求。
- 不收集、不上传任何使用数据，不含遥测，也不做自动更新检查。
- 对外产生的唯一影响，是把你主动要求复制的内容写入剪贴板。
- 配置文件：`%APPDATA%\SvnHud\config.json`；调试日志：`%APPDATA%\SvnHud\hud.log`（默认关闭，需手动开启）。
- 认证凭据完全交由 TortoiseSVN 与 Windows 凭据管理器管理。

---

## 免责声明

本软件按 **「现状」（AS IS）** 提供，不附带任何明示或暗示的担保，包括适销性、特定用途适用性和不侵权担保。对于使用本软件造成的任何直接或间接损失（包括数据丢失、工作副本冲突处理不当、版本库写入错误、提交内容与预期不符等），作者均不承担责任。**所有 SVN 写入操作（更新、提交）的后果由使用者自行承担**，执行前请务必确认改动范围。

本软件是独立的第三方工具，**不是 One Commander 的官方组件**，与 One Commander 作者（Milos Paripovic）不存在隶属、赞助、认可或商业关系，也未获得其授权或背书。使用本软件产生的问题，请不要向 One Commander 官方寻求支持。

---

## 商标与第三方权利

- **One Commander** 的名称、标识及软件本体的一切权利归其作者所有。本项目**不包含、不修改、不分发** One Commander 的任何文件、代码或资源，仅以其公开发布的软件为运行对象；提及名称仅为说明兼容性（商标合理指明使用）。
- 与 One Commander 的交互只走 Windows 公开机制：注册表中的右键菜单命令项（`HKCU\Software\Classes\…\shell`）、One Commander 自己写出的会话状态文件，以及 Windows UI Automation 的只读查询。
- **TortoiseSVN** 为 TortoiseSVN 项目的商标，**Subversion / Apache Subversion** 为 Apache 软件基金会的商标。本项目仅调用本机已安装的程序，不打包、不再分发其任何组件。
- 本仓库的源码与文档版权归仓库作者所有，按下列许可证发布。

---

## 许可证

[MIT](LICENSE)。允许使用、修改与再分发，需保留版权声明与许可声明。

---

<sub>English summary: an independent SVN companion utility for One Commander — a status bar over the active pane providing one-click update / commit / log via TortoiseSVN's native dialogs, plus a shell submenu to copy file names and SVN URLs. Does not modify or redistribute One Commander. Windows 10/11; requires One Commander 3.108 (verified only on that version) and optionally TortoiseSVN. Not affiliated with One Commander.</sub>
