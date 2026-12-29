# LoL Macro Coach (`lol-coach`)

个人自用的英雄联盟 **局前 + 局中** 实时宏观教练：
- **局前 BP 与战术简报（官方 LCU API）**：
  - **进房 PLANNING 换位分析 + 选人未锁推荐**：一进选人阶段即读取官方 `isAutofilled` 标记、你自己的近期分路统计，以及所有官方可见 `puuid` 队友（单双排中的自己与双排队友，灵活/匹配中的全队）的近 10 场单双排数据（胜率、KDA、连胜/连败、主玩分路、常用英雄与当前英雄近期战绩），自动给出 **换位建议 + 队友画像 + 推荐英雄 Top 3**（严格遵守官方排位匿名机制，不破解匿名路人）。
  - **定阵 / 加载阶段（及中途启动的 0:15 兜底）**：结合双方 10 人阵容（进入 `InProgress` 后通过官方 `/lol-gameflow/v1/session` 自动拉取全员 10 人近 10 场单双排画像并注入局中教练记忆）给出 **本局身份定位**、**英雄技能核心用法**、**前期(0-14m) / 中期(14-25m) / 后期(25m+) 各自任务**、**团战打法**，并自动继承到局中实时会话记忆。
- **局中实时宏观分析（Live Client API + 1680×1050 全屏高清截图）**：
  - 仅读取官方本地接口 `https://127.0.0.1:2999/liveclientdata/allgamedata` + 被动截取 **1680×1050 全屏游戏画面**（同时覆盖主画面兵线/血蓝/大招状态与右下角小地图），无内存读取与注入。
  - 默认使用 **`gemini-4-hydrogen-low`**（Gemini Hydrogen Low），每局维护 1 个常驻 `agy --input-format stream-json --output-format stream-json` 会话，命中 Prompt Cache。
- **代理内置**：默认已向 `agy` 子进程自动注入 `HTTP_PROXY` / `HTTPS_PROXY = http://127.0.0.1:7890`（可在 `config/settings.toml` 修改）。
- **不打扰文字条 + 随时可看历史战报**：适配 **1680×1050** 的置顶半透明 **Windows 鼠标穿透浮窗**——局前展开为紧凑卡片，进入对局后自动收回为极简双行文字条；局中随时按 **F7** 或点击右上角迷你 **`[战报 F7]`** 胶囊（不抢游戏焦点）即可呼出/收起「**本局战术简报 + 历史分析列表**」（最新在前，20 秒自动收起兜底），再也不怕弹窗一闪而过没看完。
- **每局独立归档（JSON + Markdown + 截图）**：默认自动按局归档到 `runtime/matches/<日期时间>_<英雄>_<模式>/`，实时写入 `match.json`（结构化原始数据）、`report.md`（含双方战绩表、局前 BP/战术简报、局中全量分析时间线与画面引用）以及 `frames/`（该局全部独立截图副本，不受滚动清理影响），对局结束或中途退出均自动落盘。
- **本地 Web 控制台与历史分析复盘界面**：运行 `uv run lol-coach ui` 自动打开浏览器控制台，支持**一键启停实时教练**、**远程触发分析 (F8) / 切换战报浮窗 (F7)**、**查看实时运行日志**，以及**按英雄/胜负/关键词筛选所有历史对局**、查看 BP 推荐与 6 段式战术简报、双方 5v5 战绩表、局中时间线（支持仅看已弹窗/手动/截图筛选）、**全屏缩放拖拽看 1680×1050 归档截图大图**、导出或复制 `report.md`。

## 常用命令

| 命令 | 说明 |
| :--- | :--- |
| `uv run lol-coach ui` | 启动本地 Web 主界面（浏览器打开，支持一键启停实时教练 + 复盘全部保存的历史分析与截图；可加 `--start-coach` 自动拉起教练） |
| `uv run lol-coach run` | 纯命令行启动实时教练（自动监听选人阶段 + 对局，**F8** 立即分析局势，**F7** 或右上角胶囊随时呼出/收起战术与历史分析列表） |
| `uv run lol-coach preview-overlay` | 依次预览「BP 推荐 -> 局前战术简报 -> 局中极简文字条」在 1680×1050 下的效果 |
| `uv run lol-coach calibrate` | 截取一张全屏预览图 `runtime/screen_preview.jpg`，核对显示器序号与分辨率 |
| `uv run lol-coach mock-pregame --use-agy` | 离线构造 BP 与 10 人定阵数据，走代理端到端实测局前推荐与战术简报 |
| `uv run lol-coach mock --use-agy` | 离线构造 12:20 中期战况 + 1680×1050 模拟全屏截图，走代理端到端实测局中分析 |

## 关键配置项

编辑 [config/settings.toml](config/settings.toml)：
- `[agy]`：默认 `model = "gemini-4-hydrogen-low"`，`http_proxy` / `https_proxy` 默认 `http://127.0.0.1:7890`。
- `[capture]`：默认 `mode = "fullscreen"`、`jpeg_quality = 88`、`only_when_lol_foreground = true`（切屏不截桌面）。
- `[pregame]`：`preferred_champions` 可填常玩英雄池（留空自动从自己近 10 场单双排常用英雄提取）；`preferred_positions` 可填擅长位置（留空自动从近期单双排战绩推算）；`analyze_teammates = true` 开启官方可见队友与开局 10 人近 10 场单双排画像拉取，`teammate_recent_matches = 10` 控制拉取场数。
- `[overlay]`：默认 `x = 500, y = 58, width = 680`（1680×1050 顶部记分板正下方居中，LoL 需设为 **无边框模式**）。
- `[archive]`：默认 `enabled = true`、`matches_dir = "runtime/matches"`、`archive_frames = true`（每局独立目录保存 `match.json`、`report.md` 与 `frames/` 截图）。
- `[ui]`：默认 `host = "127.0.0.1"`、`port = 8765`、`auto_open_browser = true`（本地 Web 历史复盘与控制台地址）。
