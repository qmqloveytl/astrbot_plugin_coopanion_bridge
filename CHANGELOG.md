# 更新日志 · astrbot_plugin_coopanion_bridge

本项目是「大肥鱼桥」的 AstrBot 侧插件：在本机 `127.0.0.1:6198` 开一个带令牌的 OpenAI 兼容接口，把 Coopanion 桌宠的聊天交给 AstrBot 里的大肥鱼回答。
配套的 Coopanion 扩展（`cortico-world-dafeiyu`、`cortico-provider-dafeiyu`）的更新日志见各自包内的 `CHANGELOG.md`。

## 0.10.1 — 2026-12-16

- 桌宠回合里**拦截 `send_message_to_user`**：`private_companion` 等生图插件让模型用 AstrBot 内置的 `send_message_to_user` 把画好的图片发给使用者，这个工具会绕过事件的 `send()` 直接发到 QQ 私聊。桥在同一事件对象上把它换成只收不发的代理（名字、说明、参数不变）：图片收进本轮回复的图片里随气泡展示，文字进回复正文（并照常写下 AstrBot 的去重记录），不再从 QQ 重复发一份。其它插件在桌宠回合用这个工具发的东西同样被截进气泡；普通 QQ 聊天的消息不受影响。
- 多张图按顺序收集，与回复消息链里的 `Image` 合并，最多 8 张/回合。
- 自测 563 项全部通过（新增生图回传与拦截相关用例）。

## 0.10.0 — 2026-12-16

- **生图 / 图片回传**：AstrBot 这一轮回复里带的图片（`event.send` / `send_streaming` 的 `Image` 组件，例如 `private_companion` 生图 / 改图工具画出的图）不再被桥丢掉。桥识别图片文件头（PNG / JPEG / WebP / GIF），经 Coopanion World 扩展的面板 RPC `putImage` 把字节存进 Coopanion 的图片库，再把得到的 `log:` 句柄放进自动生成的 `pet_say.images`；Coopanion 把图显示在「对话」页（气泡只显示文字；只返图没写字时气泡为空、图片照常入列）。最多 8 张/回合、每张 ≤24 MB；存图失败时只发文字并在日志记 `outgoing images: stored=N, failed=M`。
- 桥本身不生成图片：需要有能返图的模型线路或插件（如用户自己在 AstrBot 里配置的生图插件）。
- 自测 538 项通过（新增文件头识别、从消息链取图、`send`/`send_streaming` 收图、HTTP 全链路把图存进 Coopanion 并随 `pet_say.images` 发出、纯图片无正文、存图失败只发文字等用例）。

## 0.9.0 — 2026-12-15

- **在桌宠里直接使用 AstrBot 的指令**：桌宠发来的一帧如果恰好是一条文字（或语音转写的文字），且正文以 AstrBot 配置的唤醒前缀（`wake_prefix`，默认 `/`）开头、前缀后还有内容，桥就把这段文字原样（保留前缀）合成一条**不预置唤醒状态**的私聊事件交给 AstrBot 完整管线：由 AstrBot 自己的唤醒前缀检查剥掉前缀、指令过滤器执行，命令回复作为桌宠气泡显示（如 `/help`、`/reset`、`/new`、`/name`、`/stats`、`/provider`、`/sid`、`/stop`，以及已安装插件的命令）。
- 未知的 `/xxx` 按 AstrBot 的规则剥掉前缀后走普通聊天（和 QQ 里一样）。普通聊天、只有一个 `/`、一帧多事件、带附件 / 图片的消息不走指令，仍是原来的大语言模型路径。
- 因为桌宠与 QQ 共用同一个 AstrBot 会话，`/reset`、`/new` 等作用在同一个会话上。
- 自测 506 项全部通过（新增唤醒前缀读取容错、指令识别、事件唤醒状态、HTTP 全链路模拟 AstrBot 唤醒检查与指令分发等用例）。

## 0.8.1 — 2026-12-15

- 按 AstrBot 插件市场审核要求，日志记录器改为 `from astrbot.api import logger`（原先的 `from astrbot import logger` 被判为不合规）；功能不变。
- `metadata.yaml` 补全 `repo` 与 `tags`。
- 自测 470 项全部通过。

## 0.8.0 — 2026-12-15

- 接入桌宠的 **`pet_see_self`（看自己）**：只有当 Coopanion 这次请求真带了 `pet_see_self` 时，桥才把它作为 AstrBot 工具注入并追加「看自己」的说明。模型调用后本轮正文不冒泡，等 Coopanion 真正拍完并把回执文字 + 此刻的 PNG 送回来；桥经 `/api/blob` 取回图片，作为新的 AstrBot 回合连同回执交给模型（失败回执如 `[pet_see_self 没执行] …` 照实转达，并注明这条消息没有图片）。
- 自测 470 项全部通过（新增声明 / 注入 / handler / HTTP 全链路：成功看到图与失败看不到图两条路径）。

## 0.7.1 — 2026-12-15

- 修复**较大附件取回不完整**：从 Coopanion `/api/blob` 下载附件时改为分块读到 EOF（超过 24 MB 上限才放弃），不再因一次 `read(n)` 只读到缓冲的一小块而把图片 / 语音存成损坏文件（真机上 180 KB 的 CUA 截图曾因此被 AstrBot 解码失败跳过）。
- 自测新增「分块传输的 180 KB JPEG 字节完整、能被 PIL 完整解码、临时文件已清理」，总计 438 项全部通过。

## 0.7.0 — 2026-12-15

- **电脑操作（CUA）**：Coopanion 桌宠设置里启用「电脑操作」后，大肥鱼可在主人允许时调用桌宠的电脑操作工具 —— `pet_cua_screenshot`、`pet_cua_zoom`、`pet_cua_click`、`pet_cua_move`、`pet_cua_drag`、`pet_cua_mouse_down`、`pet_cua_mouse_up`、`pet_cua_scroll`、`pet_cua_type`、`pet_cua_key`、`pet_cua_windows`、`pet_cua_focus`、`pet_cua_wait`，以及 `pet_cua_open_settings`。
- 桥只注入 Coopanion 这一轮给出的电脑操作工具，并且只在给了可执行工具时把桌宠环境里的「## 电脑操作」说明传进 AstrBot 系统提示；每个工具调用先返回占位回执，真实结果（文字 + 可选截图）由桌宠执行完毕后经下一条消息回来，作为新的 AstrBot 回合。同一轮排在电脑操作调用后面的其它动作会被忽略；调用之前的桌宠动作照常先执行；调用电脑操作那一轮不冒泡直到结果回来。
- 截图经回执里的 blob 句柄由 `/api/blob` 取回，作为 `Image` 附件交给 AstrBot（模型需支持图片输入）；取不到时提示模型「没看到」而不是假装看到。电脑操作与桌宠工具共用每轮最多 8 个调用的上限；权限询问完全由 Coopanion 自己问主人。
- 自测 434 项全部通过（参数清洗、工具注入、从截图回执到说话的完整往返等）。

## 0.6.1 — 2026-12-15

- 新增 `strip_leaked_protocol_tags`：剥掉模型回复里漏出来的 `<pc_reaction_expression>…</pc_reaction_expression>`、`<pc_closing>`、`<pc_boundary_flag>` 等私有协议标签（例如 `private_companion` 停用后没人处理它们时），不误伤 `<眨眼>` 这类桌宠标记。
- 自测 350 项全部通过（新增协议标记清理用例 34 项）。

## 0.6.0 — 2026-12-15

- **图片 / 表情包 / 语音原声进入 AstrBot**：桌宠消息里的 `[blob log:<哈希>.<扩展> <mime> <名字>] …` 附件行被拆出，桥经 Coopanion 的 `GET /api/blob?handle=…` 取回字节，落盘到插件数据目录的 `attachments/` 下（每次结束即删），再以 AstrBot 的 `Image` / `Record` 组件随消息送进 AstrBot；正文外补一段附件说明（看不看得懂取决于 AstrBot 所用模型是否支持图像输入、以及是否配了 STT / 能转写的插件）。
- 新增插件配置 `coopanion_url`（默认 `http://127.0.0.1:17788`）；附件每次最多 8 个、单个 ≤24 MB、下载超时 20 秒；不支持的 mime 不下载。
- 自测 316 项全部通过（新增多模态附件用例）。

## 0.5.0 — 2026-12-15

- 发布前脱敏与安全整改：`owner_id` 必填校验、令牌首次启动自动生成并保存到本地文件（`token_file` 可改）、默认日志不打印聊天原文（`log_content` 默认 false）、只监听回环地址、`timeout_seconds` / `timeout_reply`、平台自动探测、`self_id` 自动探测。
- 自测 244 项全部通过。

## 0.4.1 — 2026-12-15

- 稳定性加固：动作队列并发保护、JSON 请求校验、AstrBot 返回的动作白名单过滤、同一事件帧重试去重（不重复调用 AstrBot）、工具参数数值校验（非有限数 / 越界）修复、日志在异常条目下不再崩。

## 0.4.0 — 2026-12-15

- AstrBot 现在能直接控制桌宠：`pet_act`（表情 / 动作）、`pet_move_to`（挪位置）、`pet_quiet`（安静一会儿）、`pet_set`（换形象 / 桌面配色 / 游走 / 打盹）等桌宠工具，由大肥鱼调用、Coopanion 真正执行，工具回执驱动下一步。

## 0.3.1 — 2026-12-15

- AstrBot 把回复转成 TTS 语音时，桥改从 `Record.text` 取回原文，桌宠气泡不会变空。

## 0.3.0 及更早 — 2026-12-15

- 初版桥接：`/v1/chat/completions`（SSE 与普通 JSON）+ `/v1/models` + `/health`；桌宠事件帧（`external_event_frame`）→ 合成 AstrBot 私聊事件 → `pet_say` / `pet_ask` / `end_turn` 的工具回合队列，回复自动变成桌宠气泡。
