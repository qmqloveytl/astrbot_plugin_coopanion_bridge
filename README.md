# 大肥鱼桌宠桥（astrbot_plugin_coopanion_bridge）

让 **Coopanion 桌宠** 把聊天交给 **AstrBot** 里的大肥鱼回答。

AstrBot 侧插件：在本机 `127.0.0.1:6198` 开一个 OpenAI 兼容接口，只接受带令牌的请求。
Coopanion 侧的「大肥鱼」模型供应商把桌宠的每一条消息（打字、语音、图片、表情包）转给这里，
进入 AstrBot 的完整对话管线（人格、记忆、TTS、你的其它 AstrBot 插件），回复再变成桌宠的气泡和动作。

> 记忆、人格、TTS 等完全由你自己的 AstrBot 和它已安装的插件决定，这个桥不存储记忆、不挑记忆插件。
> 需要工具调用能力；看图需要模型支持图像输入（image 模态）；语音原声能否听懂取决于你的 AstrBot 是否配了 STT。
> 更新日志见 [CHANGELOG.md](CHANGELOG.md)。

## 三件套（配套版本）

| 组件 | 位置 | 作用 |
| --- | --- | --- |
| `astrbot_plugin_coopanion_bridge` 0.10.1（本插件） | AstrBot 插件 | 桥接服务本体 |
| `cortico-provider-dafeiyu` 0.1.2 | Coopanion 扩展（模型供应商） | 把桌宠的请求转到本桥 |
| `cortico-world-dafeiyu` 0.3.0 | Coopanion 扩展（World） | 「大肥鱼桥」状态面板、配置说明、主动消息（定时问候 / 空闲互动）、把回复里的图片存回 Coopanion |

另两个扩展在 Coopanion 的扩展市场（或 npm 包 `cortico-provider-dafeiyu`、`cortico-world-dafeiyu`）里；
完整图文步骤见 World 扩展附带的《使用说明书》（`docs/使用说明.md`）。

## 环境要求

- AstrBot **≥ 4.30.0**
- 一个可用的 `aiocqhttp` 平台（QQ 适配器，本插件借用它的身份给桌宠造一条私聊事件）
- 一个支持工具调用（function calling）的模型；桌宠发图片、看屏幕截图时还需要模型接收图片
- Coopanion 0.2.28 或更新版本（桌面端）

## 安装

1. 在 AstrBot WebUI → 插件 → 安装本插件（插件市场搜「大肥鱼桌宠桥」，或上传本仓库的 zip）。
2. 在插件配置里填好 **`owner_id`（必填，你的 QQ 号）**，其余可先用默认值；保存。
3. 确认插件日志出现：

   ```
   [coopanion-bridge] listening on http://127.0.0.1:6198/v1 (version: 0.10.1, ...)
   ```

   或浏览器打开 `http://127.0.0.1:6198/health`，应看到 `{"ok":true,...,"version":"0.10.1",...}`。
4. 在 Coopanion 里装好另外两个扩展，新建模型供应商端点（模块选「大肥鱼 (AstrBot)」，地址 `http://127.0.0.1:6198/v1`，模型 `dafeiyu`，密钥填桥的令牌文件内容），启用 World 扩展。
   令牌文件默认在 AstrBot 数据目录 `plugin_data/astrbot_plugin_coopanion_bridge/coopanion-bridge-token.txt`，首次启动自动生成。

## 配置项

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `listen_host` | `127.0.0.1` | 监听地址（只建议本机回环） |
| `listen_port` | `6198` | 监听端口，需与 Coopanion 端点地址一致 |
| `token_file` | 空 | 访问令牌文件；留空 = 自动用插件数据目录下的 `coopanion-bridge-token.txt` |
| `platform_id` | 空 | 借用哪个 aiocqhttp 平台的身份；留空时若只有一个 aiocqhttp 平台就自动用它 |
| `owner_id` | 空 | **必填**：主人 QQ 号。桌宠消息以这位主人的名义进入 AstrBot，和他 QQ 私聊共用会话 |
| `owner_nickname` | `主人` | 合成消息里的发送者昵称 |
| `self_id` | 空 | 机器人自己的 QQ 号；留空自动探测，探测不到就退回 `owner_id` |
| `log_content` | `false` | 是否在日志里打印聊天原文/回复/工具参数（默认关，只打长度） |
| `timeout_seconds` | `180` | 等 AstrBot 回答的最长秒数 |
| `timeout_reply` | （兜底话术） | 超时后对桌宠说的一句话 |
| `coopanion_url` | `http://127.0.0.1:17788` | Coopanion 本地 HTTP 地址；从它的 `/api/blob` 取回桌宠发来的图片、表情包、语音原声文件，以及电脑操作/看自己的截图 |

## 功能

- **说话**：桌宠里打的字、语音内容（文字）、点一下、回答、换装等进入 AstrBot 对话；AstrBot 的回复自动变成桌宠气泡。桌宠与 QQ 私聊共用同一个 AstrBot 会话。
- **AstrBot 指令（0.9.0 起）**：桌宠里直接发 `/help`、`/reset`、`/new`、`/name`、`/stats`、`/provider`、`/sid`、`/stop` 或已安装插件的命令（如 `/mcomp`）。桥读取 AstrBot 的 `wake_prefix`（默认 `/`）；一帧恰好是一条文字/语音转写、以唤醒前缀开头且后面还有内容时，把它原样（保留前缀）合成一个**不预置唤醒状态**的私聊事件交给 AstrBot 自己的管线去剥前缀、分派指令，命令回复成为桌宠气泡。普通聊天、只有一个 `/`、一帧多事件、带附件/图片的消息仍走大语言模型路径；未知的 `/xxx` 按 AstrBot 的规则当普通聊天。
- **桌宠工具**：`pet_act` `pet_move_to` `pet_quiet` `pet_ask` `pet_set` —— 由大肥鱼调用，Coopanion 真正执行。
- **图片 / 表情包（0.6.0 起）**：Coopanion 传来的 blob 句柄经 `GET /api/blob` 取回为 AstrBot `Image` 组件，模型需支持图像输入。
- **语音原声（0.6.0 起）**：取回为 AstrBot `Record` 组件；能否听懂取决于你的 AstrBot 是否配了 STT（如 SenseVoice 等或能转写的插件）。
- **看自己 `pet_see_self`（0.8.0 起）**：只有本次请求带了它才注入；调用后本轮正文不冒泡，等桌宠拍下自己此刻的样子（PNG）回传，桥经 `/api/blob` 取回图片，作为新的 AstrBot 回合让大肥鱼真的看到自己；拍不到时如实转达失败原因。
- **电脑操作 CUA（0.7.0 起，需在 Coopanion 设置里由使用者本人打开并确认风险）**：看屏幕（`pet_cua_screenshot` / `pet_cua_zoom`）和动鼠标键盘（`pet_cua_click`、`pet_cua_move`、`pet_cua_drag`、`pet_cua_mouse_down`、`pet_cua_mouse_up`、`pet_cua_scroll`、`pet_cua_type`、`pet_cua_key`、`pet_cua_windows`、`pet_cua_focus`、`pet_cua_wait`、`pet_cua_open_settings`）。桥只注入 Coopanion 本轮给出的工具；每步的真实结果（文字 + 截图）作为新的 AstrBot 回合返回；权限弹窗由 Coopanion 自己问使用者。
- **生图 / 图片回传（0.10.0 起）**：AstrBot 这一轮回复里带的图片（回复消息链里的 `Image`，或 `private_companion` 等生图插件让模型调用 `send_message_to_user` 发出的图片）由桥存进 Coopanion（经 World 扩展的面板 RPC `putImage`），句柄放进自动生成的 `pet_say.images`，显示在 Coopanion 的「对话」页；最多 8 张/回合、每张 ≤24 MB。**0.10.1 起**在桌宠回合里把 `send_message_to_user` 换成只收不发的代理（图片收进本轮、文字进回复，不再从 QQ 私聊发出去）；普通 QQ 聊天不受影响。桥本身不生成图片，需要有能返图的模型线路或插件。
- **主动消息**：定时问候和空闲互动由 World 扩展产生，以内部提示的形式交给 AstrBot 决定说什么（World 面板默认关闭）。
- **清理泄漏标记（0.6.1 起）**：剥掉模型回复里漏出来的 `<pc_reaction_expression>` 等私有协议标签（例如某些插件停用后没人处理它们时），不误伤 `<眨眼>` 这类桌宠标记。

## 接口

- `GET /health`、`GET /v1/health`：`{"ok":true,"service":"coopanion-bridge","plugin":"astrbot_plugin_coopanion_bridge","version":"0.10.1",...}`（免鉴权，不含任何私密信息）
- `GET /v1/models`、`POST /v1/chat/completions`：需 `Authorization: Bearer <令牌>`；同时带 `pet_say` 和 `end_turn` 工具的请求才走桌宠回合，其它请求返回空文本。支持 SSE 流式与普通 JSON。

## 隐私与安全

- 只监听本机回环地址；令牌首次启动自动生成并保存在本地文件，Coopanion 端点里填同一串即可。
- 桥不在日志里打印聊天原文（`log_content: true` 时除外）。
- 图片/语音/截图临时文件写在插件数据目录的 `attachments/` 下，每次处理完立即删除（单个 ≤24 MB，每次最多 8 个附件，下载超时 20 秒）。
- 电脑操作会真的看屏幕、动键盘鼠标，且截图会交给 AstrBot 当前使用的模型服务商；默认关闭，由你在 Coopanion 里本人开启并选择询问方式。
- 所有记忆与数据都留在你自己的 AstrBot 里，本插件不存储对话；回复里要回传的图片保存在 Coopanion 自己的图片库里。

## 更新日志

见 [CHANGELOG.md](CHANGELOG.md)。最近的版本：

- **0.10.1**：桌宠回合里拦截 `send_message_to_user`，生图插件画好的图不再从 QQ 私聊另发一份。
- **0.10.0**：生图 / 图片回传（图片经 Coopanion `putImage` 存进图片库，随 `pet_say.images` 显示在对话页）。
- **0.9.0**：桌宠里可直接用 AstrBot 的指令（`/help`、`/reset` 等）。
- **0.8.0**：接入 `pet_see_self`（看自己）。
- **0.7.0 / 0.7.1**：接入电脑操作 CUA；修复较大附件下载被截断。
- **0.6.0 / 0.6.1**：图片、表情包、语音原声进入 AstrBot；清理泄漏的私有协议标记。

## 许可

MIT © 2026 dafeiyu
