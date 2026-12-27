# LoL Macro Coach (`lol-coach`)

个人自用的英雄联盟实时宏观局势分析工具：
- **合规采集**：仅读取 LoL 官方本地接口 `https://127.0.0.1:2999/liveclientdata/allgamedata` + 被动截取右下角小地图（双帧拼接：8 秒前 vs 当前），无内存读取与注入。
- **本地 `agy` CLI 驱动**：每局游戏维护一个常驻 `agy --input-format stream-json --output-format stream-json` 会话，命中 Prompt Cache，结合 `read_file` 看小地图 + 实时战况 JSON 输出结构化大方向。
- **不打扰文字条**：适配 **1680×1050** 的置顶半透明 **Windows 鼠标穿透文字条**（不抢焦点、点击直接穿透进游戏、25 秒自动隐藏）。

## 首次使用前准备

1. **登录本地 `agy` CLI**（仅需一次）：
   ```powershell
   agy
   ```
   按提示完成登录后退出，再运行 `agy models` 确认可用模型（默认配置使用 `gemini-helium-low`）。

2. **将 LoL 显示模式设为「无边框（Borderless）」**：
   Windows 置顶穿透浮窗无法盖在“独占全屏”之上，进游戏视频设置里切换为 **无边框** 即可正常显示文字条。

3. **安装依赖**：
   ```powershell
   cd C:\Users\cclin\Downloads\code\lol-coach
   uv sync
   ```

## 常用命令

| 命令 | 说明 |
| :--- | :--- |
| `uv run lol-coach run` | 启动实时教练（自动监听开局/结束，按 **F8** 随时主动询问大方向） |
| `uv run lol-coach preview-overlay` | 预览 1680×1050 屏幕顶部文字条的位置、字体与鼠标穿透效果 |
| `uv run lol-coach calibrate` | 进训练模式/观战后截屏，输出带红框的 `runtime/calibration_preview.png` 校准小地图位置 |
| `uv run lol-coach mock --use-agy` | 离线构造 12:20 中期战况 + 模拟双帧小地图，端到端实测 `agy` 与文字条 |

## 1680×1050 位置微调

编辑 [config/settings.toml](config/settings.toml)：
- `[minimap]`：默认 `left = 1405, top = 775, width = 265, height = 265`（适配 1680×1050 默认 100% 缩放小地图）。
- `[overlay]`：默认 `x = 500, y = 58, width = 680`（顶部记分板正下方居中，可按个人习惯改位置与 `display_seconds`）。
- `[trigger]`：默认 `hotkey = "f8"`、`min_cooldown_sec = 25.0`、`periodic_fallback_sec = 60.0`。
