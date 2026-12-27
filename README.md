# LoL Macro Coach (`lol-coach`)

个人自用的英雄联盟 **局前 + 局中** 实时宏观教练：
- **局前 BP 与战术简报（官方 LCU API）**：
  - **选人未锁阶段**：结合双方 BP、你的分路与常用英雄池（支持配置 `preferred_champions` + 自动读取 LCU 英雄熟练度），自动给出 **推荐英雄 Top 3**。
  - **定阵 / 加载阶段（及中途启动的 0:15 兜底）**：结合双方 10 人阵容给出 **本局身份定位**、**英雄技能核心用法**、**前期(0-14m) / 中期(14-25m) / 后期(25m+) 各自任务**、**团战打法**，并自动继承到局中实时会话记忆。
- **局中实时宏观分析（Live Client API + 1680×1050 全屏高清截图）**：
  - 仅读取官方本地接口 `https://127.0.0.1:2999/liveclientdata/allgamedata` + 被动截取 **1680×1050 全屏游戏画面**（同时覆盖主画面兵线/血蓝/大招状态与右下角小地图），无内存读取与注入。
  - 默认使用 **`gemini-4-hydrogen-medium`**（Gemini Hydrogen Medium），每局维护 1 个常驻 `agy --input-format stream-json --output-format stream-json` 会话，命中 Prompt Cache。
- **代理内置**：默认已向 `agy` 子进程自动注入 `HTTP_PROXY` / `HTTPS_PROXY = http://127.0.0.1:7890`（可在 `config/settings.toml` 修改）。
- **不打扰文字条 + 随时可看历史战报**：适配 **1680×1050** 的置顶半透明 **Windows 鼠标穿透浮窗**——局前展开为紧凑卡片，进入对局后自动收回为极简双行文字条；局中随时按 **F7** 或点击右上角迷你 **`[战报 F7]`** 胶囊（不抢游戏焦点）即可呼出/收起「**本局战术简报 + 历史分析列表**」（最新在前，20 秒自动收起兜底），再也不怕弹窗一闪而过没看完。
- **每局独立归档（JSON + Markdown + 截图）**：默认自动按局归档到 `runtime/matches/<日期时间>_<英雄>_<模式>/`，实时写入 `match.json`（结构化原始数据）、`report.md`（含双方战绩表、局前 BP/战术简报、局中全量分析时间线与画面引用）以及 `frames/`（该局全部独立截图副本，不受滚动清理影响），对局结束或中途退出均自动落盘。

## 常用命令

| 命令 | 说明 |
| :--- | :--- |
| `uv run lol-coach run` | 启动教练（自动监听选人阶段 + 对局，**F8** 立即分析局势，**F7** 或右上角胶囊随时呼出/收起战术与历史分析列表） |
| `uv run lol-coach preview-overlay` | 依次预览「BP 推荐 -> 局前战术简报 -> 局中极简文字条」在 1680×1050 下的效果 |
| `uv run lol-coach calibrate` | 截取一张全屏预览图 `runtime/screen_preview.jpg`，核对显示器序号与分辨率 |
| `uv run lol-coach mock-pregame --use-agy` | 离线构造 BP 与 10 人定阵数据，走代理端到端实测局前推荐与战术简报 |
| `uv run lol-coach mock --use-agy` | 离线构造 12:20 中期战况 + 1680×1050 模拟全屏截图，走代理端到端实测局中分析 |

## 关键配置项

编辑 [config/settings.toml](config/settings.toml)：
- `[agy]`：默认 `model = "gemini-4-hydrogen-medium"`，`http_proxy` / `https_proxy` 默认 `http://127.0.0.1:7890`。
- `[capture]`：默认 `mode = "fullscreen"`、`jpeg_quality = 88`、`only_when_lol_foreground = true`（切屏不截桌面）。
- `[pregame]`：`preferred_champions` 可填常玩英雄池（留空自动读取 LCU 熟练度）。
- `[overlay]`：默认 `x = 500, y = 58, width = 680`（1680×1050 顶部记分板正下方居中，LoL 需设为 **无边框模式**）。
- `[archive]`：默认 `enabled = true`、`matches_dir = "runtime/matches"`、`archive_frames = true`（每局独立目录保存 `match.json`、`report.md` 与 `frames/` 截图）。
