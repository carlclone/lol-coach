# LoL Macro Coach (`lol-coach`)

个人自用的英雄联盟 **局前 + 局中** 实时宏观教练：
- **局前 BP 与战术简报（官方 LCU API）**：
  - **选人未锁阶段**：结合双方 BP、你的分路与常用英雄池（支持配置 `preferred_champions` + 自动读取 LCU 英雄熟练度），自动给出 **推荐英雄 Top 3**。
  - **定阵 / 加载阶段（及中途启动的 0:15 兜底）**：结合双方 10 人阵容给出 **本局身份定位**、**前期(0-14m) / 中期(14-25m) / 后期(25m+) 各自任务**、**团战打法**，并自动继承到局中实时会话记忆。
- **局中实时宏观分析（Live Client API + 小地图双帧多模态）**：
  - 仅读取官方本地接口 `https://127.0.0.1:2999/liveclientdata/allgamedata` + 被动截取右下角小地图（8 秒前 vs 当前拼接对比图），无内存读取与注入。
  - 每局维护 1 个常驻 `agy --input-format stream-json --output-format stream-json` 会话，命中 Prompt Cache，按事件/龙刷新/阵亡/大件/F8 热键触发。
- **代理内置**：默认已向 `agy` 子进程自动注入 `HTTP_PROXY` / `HTTPS_PROXY = http://127.0.0.1:7890`（可在 `config/settings.toml` 修改）。
- **不打扰文字条**：适配 **1680×1050** 的置顶半透明 **Windows 鼠标穿透浮窗**——局前展开为紧凑卡片，进入对局后自动收回为极简双行文字条。

## 首次使用前准备

1. **带代理登录本地 `agy` CLI**（仅需一次）：
   ```powershell
   $env:HTTP_PROXY="http://127.0.0.1:7890"; $env:HTTPS_PROXY="http://127.0.0.1:7890"
   agy
   ```
   登录后可运行 `agy models` 确认可用模型（默认使用 `gemini-helium-low`）。

2. **将 LoL 显示模式设为「无边框（Borderless）」**：
   Windows 置顶穿透浮窗无法盖在“独占全屏”之上，进游戏视频设置切换为 **无边框** 即可正常显示。

3. **安装依赖**：
   ```powershell
   cd C:\Users\cclin\Downloads\code\lol-coach
   uv sync
   ```

## 常用命令

| 命令 | 说明 |
| :--- | :--- |
| `uv run lol-coach run` | 启动教练（自动监听选人阶段 + 对局，全程按 **F8** 可随时刷新/询问） |
| `uv run lol-coach preview-overlay` | 依次预览「BP 推荐 -> 局前战术简报 -> 局中极简文字条」在 1680×1050 下的效果 |
| `uv run lol-coach calibrate` | 进训练模式/观战后截屏，输出带红框的 `runtime/calibration_preview.png` 校准小地图位置 |
| `uv run lol-coach mock-pregame --use-agy` | 离线构造 BP 与 10 人定阵数据，走代理端到端实测局前「推荐英雄 + 身份定位/分阶段/团战打法」 |
| `uv run lol-coach mock --use-agy` | 离线构造 12:20 中期战况 + 模拟双帧小地图，走代理端到端实测局中分析与文字条 |

## 关键配置项

编辑 [config/settings.toml](config/settings.toml)：
- `[agy]`：`http_proxy` / `https_proxy`（默认 `http://127.0.0.1:7890`）、`model`、`opening_model`（局前可选填更强模型）。
- `[pregame]`：`preferred_champions`（可填你常玩英雄池，如 `["阿狸", "发条", "辛德拉"]`，留空则自动读 LCU 熟练度）、`fallback_briefing_in_game = true`。
- `[minimap]`：默认 `left = 1405, top = 775, width = 265, height = 265`（适配 1680×1050 默认 100% 缩放小地图）。
- `[overlay]`：默认 `x = 500, y = 58, width = 680`（顶部记分板正下方居中）。
