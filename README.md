<div align="center">

<img src="ui/icon.svg" alt="QZoneWatch · 暗夜哨兵" width="112" height="112" />

# QZoneWatch · 暗夜哨兵

**Obsidian Telemetry · Windows 端 QQ 空间无痕权限监测与离线动态归档工作台**

[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0b1223?style=for-the-badge&logo=windows11&logoColor=38bdf8)](https://github.com/SakuraLoveForever/QZoneWatch)
[![Python](https://img.shields.io/badge/Python-3.14+-0b1223?style=for-the-badge&logo=python&logoColor=528bff)](https://www.python.org/)
[![UI](https://img.shields.io/badge/UI-Edge%20WebView2%20%C2%B7%20Obsidian-0b1223?style=for-the-badge&logo=microsoftedge&logoColor=34d399)](#界面预览)
[![Security](https://img.shields.io/badge/Security-Traceless%20Allowlist%20%C2%B7%20DPAPI-0b1223?style=for-the-badge&logo=shield&logoColor=34d399)](#无痕护盾与安全架构)
[![Tests](https://img.shields.io/badge/Tests-177%20Passed-0b1223?style=for-the-badge&logo=checkmarx&logoColor=34d399)](#本地开发与打包)

<p>
  <a href="#核心特性">核心特性</a> •
  <a href="#界面预览">界面预览</a> •
  <a href="#无痕护盾与安全架构">无痕架构</a> •
  <a href="#快速上手">快速上手</a> •
  <a href="#项目结构">项目结构</a> •
  <a href="#隐私边界与自检">隐私边界</a>
</p>

</div>

---

**QZoneWatch** 是一款运行在 Windows 上的本地桌面工具，用于监测好友 QQ 空间三项核心权限（**主页 / 说说 / 留言板**）的可访问状态、记录历次权限变动，并将可见动态与配图归档到本地 SQLite 进行完全离线浏览。

程序采用 **Obsidian Telemetry（暗夜哨兵）** 暗色工业风界面（基于 Edge WebView2 + Win11 原生暗色标题栏），内置**强制白名单无痕请求护盾**、**本机 QQNT 免扫码授权**、**DPAPI 本地加密会话**与**可控并发探测**，不依赖任何第三方云服务，不索取 QQ 密码，所有个人数据严格保存在本机隔离目录中。

---

## 核心特性

| 模块 | 能力亮点 |
| :--- | :--- |
| **🛡️ 无痕白名单护盾** | 底层请求校验器只放行固定白名单数据接口；目标主页 HTML、动态详情页、相册页及非白名单 `Referer` 在发出前直接拦截并抛出 `TracelessViolation`。 |
| **⚡ 双通道免密登录** | 支持读取本机已登录 QQNT 客户端一键免扫码授权，同时保留标准扫码登录；登录态使用 Windows **DPAPI** 按本机当前用户加密保存。 |
| **🛰️ 好友与权限矩阵** | 实时检测 `主页 / 说说 / 留言板` 三项权限，支持稳健 / 平衡 / 较快三档并发与安全发包间隔，遇风控自动熔断，不污染已有历史状态。 |
| **⚖️ 可控对等反制** | 自动汇总「存在明确拒绝」好友，支持自定义触发规则（如 `主页+说说` 或三项全拒），提供人工确认弹窗下的单人/批量一键对等限制。 |
| **🗂️ 离线动态归档馆** | 抓取个人中心动态与指定好友历史说说（支持暂停/跳过/定时归档），将文本、配图、点赞与嵌套评论落盘至本地 SQLite，离线浏览零外网请求。 |
| **📈 变化审计与导出** | 自动对比相邻检测结果，按时间倒序记录每一次权限收紧或恢复；支持将好友权限、动态与变化记录一键导出为 Excel 兼容的 UTF-8 CSV。 |

---

## 界面预览

> [!NOTE]
> 以下全部截图均使用虚构示例账号（`88001234`）与本地合成演示数据生成，不含任何真实个人资料。

### 1. 好友与权限矩阵 + 深度检查器
顶部 6 联交互式 KPI 遥测卡片可一键切换视角；左侧列表实时展示三项权限状态与并发控速挡位，点击任意好友在右侧滑出完整权限矩阵、归档统计与快捷操作。

<div align="center">
  <img src="docs/previews/friends-matrix.png" alt="好友与权限矩阵预览" width="100%" />
</div>

### 2. 暗夜哨兵开机动画（Obsidian Sentinel Boot）
应用启动时呈现零白屏纯本地 GPU 动效：盾牌激光描边、双层反向旋转轨道环、360° 雷达扫频与哨兵虹膜锁定，与后端初始化进度实时同步（支持点击任意处或按 `Esc` 跳过，也可点击侧边栏左上角图标随时重播）。

<div align="center">
  <img src="docs/previews/boot-splash.png" alt="暗夜哨兵开机动画预览" width="100%" />
</div>

### 3. 核心业务模块总览

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>⚖️ 明确拒绝筛选 &amp; 一键对等反制</strong><br/>
      <sub>自动筛出命中自定义规则的好友，突出展示批量与单人反制入口，执行前必须经二次确认。</sub>
      <br/><br/>
      <img src="docs/previews/reciprocal-guard.png" alt="明确拒绝与对等反制预览" width="100%" />
    </td>
    <td width="50%" valign="top">
      <strong>🗂️ 动态归档馆（离线时间线 &amp; 暗房灯箱）</strong><br/>
      <sub>按时间倒序卡片流展示已归档动态、本地配图网格、点赞名单与嵌套评论回复，支持按作者筛选。</sub>
      <br/><br/>
      <img src="docs/previews/posts-timeline.png" alt="动态归档馆预览" width="100%" />
    </td>
  </tr>
  <tr>
    <td colspan="2" valign="top">
      <strong>📈 权限与状态变化历史</strong><br/>
      <sub>按观察时间倒序记录每一次「开放 → 拒绝」或权限恢复事件，未知结果绝不覆盖上次可比较状态，方便长期追踪变化轨迹。</sub>
      <br/><br/>
      <img src="docs/previews/events-history.png" alt="变化历史预览" width="100%" />
    </td>
  </tr>
</table>

---

## 无痕护盾与安全架构

```mermaid
flowchart LR
    subgraph LocalDesktop["本地桌面层 (Windows 10/11)"]
        UI["Edge WebView2 UI<br/>Strict CSP · 零外链资源"]
        SRV["LocalAssetServer<br/>127.0.0.1 随机端口 + 启动令牌"]
        BE["WebUIBackend<br/>并发控速 · 任务状态机"]
    end

    subgraph Guard["强制安全边界"]
        WL{"Traceless Allowlist<br/>主机 / 路径 / Referer 校验"}
        BLOCK["直接拦截并中止<br/>目标主页 / 详情页 / 相册页"]
    end

    subgraph Storage["本机隔离存储 (%LOCALAPPDATA%)"]
        DB["account/archive.sqlite3<br/>media/ · avatars/"]
        DPAPI["data/.sessions/*.dpapi<br/>Windows DPAPI 加密会话"]
    end

    UI <-->|"pywebview JS API"| BE
    UI -->|"本地头像 / 媒体 (Token 校验)"| SRV
    SRV --> DB
    BE --> DB
    BE --> DPAPI
    BE --> WL
    WL -->|"仅放行白名单数据接口"| API["QZone Data Endpoints"]
    WL -.->|"非白名单请求"| BLOCK
```

- **本地静态服务隔离**：仅绑定 `127.0.0.1` 随机端口，强制下发严格 `Content-Security-Policy`（禁止加载外部脚本、字体、媒体与远程图片），所有本地媒体读取必须携带本次启动生成的随机令牌并通过 `Path.resolve().is_relative_to()` 路径穿越校验。
- **不访问相册与对方主页**：仅调用三项数据接口（`主页 / 说说 / 留言板`），从源头切断常见空间访客触发路径；离线浏览归档时不会自动向腾讯服务器拉取任何远程图片或头像。

---

## 快速上手

### 环境要求
- **操作系统**：Windows 10 / 11（已内置 Edge WebView2 运行时）
- **Python**：3.14+（建议使用自带 Tcl/Tk 的 Windows 官方发行版）

### 从源码运行

```powershell
# 1. 克隆仓库
git clone https://github.com/SakuraLoveForever/QZoneWatch.git
cd QZoneWatch

# 2. 安装依赖
python -m pip install -r requirements.txt

# 3. 启动桌面应用（或直接双击 启动.cmd）
python main.py
```

> 如需使用轻量级 Tkinter 备用界面，可运行 `python main.py --tk`。

### 本地开发与打包

```powershell
# 运行全套单元测试（177 项用例）
python -m unittest discover -v

# 安装打包工具并生成独立单文件可执行程序 dist\QZoneWatch.exe
python -m pip install pyinstaller==6.20.0
.\build.ps1
```

---

## 项目结构

```text
QZoneWatch/
├── main.py                      # 应用统一入口
├── 启动.cmd                      # Windows 双击快捷启动脚本
├── build.ps1                    # 自动测试 + 单文件 EXE 打包脚本（含专属图标）
├── requirements.txt             # 运行时依赖清单
├── qzonewatch/                  # Python 核心源码包
│   ├── app.py                   # 主调度入口与 Tkinter 备用界面
│   ├── core/                    # 核心业务与安全模块
│   │   ├── archive.py           # 账号隔离 SQLite 归档库与 CSV 导出
│   │   ├── avatar_cache.py      # 好友头像按需缓存
│   │   ├── local_auth.py        # 本机 QQNT 客户端免扫码授权协议
│   │   ├── moods.py             # 可暂停/跳过的好友历史说说抓取队列
│   │   ├── privacy.py           # 本人空间单向限制名单读写与回读校验
│   │   ├── provider.py          # 空间数据接口客户端与限频重试
│   │   ├── session_store.py     # Windows DPAPI 加密会话持久化
│   │   └── traceless.py         # 强制无痕白名单 URL / Referer 拦截器
│   └── desktop/                 # 桌面壳与 UI 服务层
│       ├── webui_window.py      # PyWebView 窗口与 Win11 暗色标题栏/任务栏图标
│       ├── webui_backend.py     # 前后端桥接、并发检测与实时事件推送
│       ├── webui_server.py      # 127.0.0.1 静态资源与令牌保护本地媒体服务
│       ├── timeline.py          # Tkinter 备用时间线组件
│       └── timeline_media.py    # 本地图片/视频安全预览工具
├── ui/                          # Obsidian Telemetry 前端静态资源与品牌图标
│   ├── index.html               # 主界面与暗夜哨兵开机动画 DOM
│   ├── obsidian.css             # 暗夜哨兵设计系统与 GPU 动画样式
│   ├── app.js                   # 前端交互状态机与开机动画控制器
│   └── icon.{svg,png,ico}       # 暗夜哨兵矢量与 Win32 多尺寸图标
├── docs/previews/               # 匿名化演示预览图
└── tests/                       # 全部 12 组自动化单元测试
```

---

## 隐私边界与自检

### 本地数据存储位置
所有运行期个人数据均存放在代码目录之外，**绝不会**写入仓库目录：
- **归档与媒体**：`%LOCALAPPDATA%\QZoneWatch\data\<你的QQ号>\`（包含 `archive.sqlite3`、`media\`、`avatars\` 与导出的 CSV）
- **加密登录态**：`%LOCALAPPDATA%\QZoneWatch\data\.sessions\`（Windows DPAPI 加密，仅当前 Windows 用户本机可解密）

### 结果解读与无痕自检建议
- **权限状态说明**：`拒绝访问` 仅代表当前登录账号无法读取对应数据接口，**不能单独证明**对方删除好友或单独针对你设置了屏蔽；`未知` 仅代表本次请求限频、超时或格式异常，不会覆盖上次可比较结论。
- **对等反制边界**：仅操作本人空间的**单向禁止访问名单**，不修改 QQ 好友「仅聊天」、不修改「不看对方空间」、不删除好友，且必须由用户显式触发并二次确认。
- **推荐自检方式**：接口策略可能随服务端变更。建议先使用两个自控测试账号，记录目标访客页基线后执行单人检测并延迟复查；若发现异常请立即停止在线操作。

---

## 致谢与声明

本项目为独立实现的非官方开源桌面工具，仅供个人数据备份与隐私状态自查学习交流使用。协议与无痕边界设计参考了以下开源项目与公开资料：
- [qq-fetch](https://github.com/Mioyui/qq-fetch)（URL 白名单与无痕拦截思路）
- [qq-zone](https://github.com/qinjintian/qq-zone) / [qzone-watch](https://github.com/zhaofan128/qzone-watch)（批量状态探测参考）
- [iss-qzone-bot](https://github.com/NatoliumP/iss-qzone-bot)（本机 QQNT 快捷登录流程参考）
- [WeqBot](https://github.com/DevvveQ/WeqBot/blob/d9f3df3958d65bf703ea888def10cd60b33e35a2/packages/protocol/src/web/qzone_friend_permissions.ts)（空间名单读写协议参考）

> 请遵守相关平台服务协议与当地法律法规，合理控制检测频率，切勿用于任何未经授权的批量抓取或滥用场景。
