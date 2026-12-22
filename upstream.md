# upstream — har2client

## 借鉴了谁

- 主上游：`kalil0321/reverse-api-engineer`（GitHub: https://github.com/kalil0321/reverse-api-engineer ，GitHub API 元数据 `license.spdx_id = MIT`，雷达采集时 7,530 stars，API 查询时 7,561 stars；pushedAt `2026-12-22T15:19:38Z`；描述 "Reverse engineer any website into a typed API client. Works with Claude Code, Codex, Cursor and OpenCode."）。
- 选题信号：2026-12-23 `radar/2026-12-23/raw.json` 中它由 `trending:all`、`trending:python`、`web:gitcn` 三个来源同时收到；`scored.json` 为 A 档（61.3 分，push≤3d、kw3、multi3、web-src）。同日高星候选多为大型 skill 合集或模型/agent 框架，唯一一个「从抓包得到可调用 API 客户端」的窄工具方向需求明确、受众广且可以离线给出可测试的小实现。

## 借鉴了什么

- 只借鉴问题拆解：上游 README 说明流程为「浏览器访问并抓 HAR →（由 LLM）读取流量并写出可运行 API 客户端」。本仓保留「HAR → typed API client」的输入输出问题，不照搬其产品形态、浏览器自动化、agent 接入、桌面端或多语言生成。
- 未复制上游任何源码、提示词、测试、资产、文案或 README 片段；只读了其公开 README 前段以确认定位与许可元数据。上游为 MIT，本仓也为 MIT，无许可冲突。

## 许可

- 上游 `kalil0321/reverse-api-engineer`：MIT（按 GitHub API 仓库元数据；本轮未 vendor 其代码）。
- 本仓 `har2client`：MIT，见 `LICENSE`，版权人 `har2client contributors`。
- 仅使用 Python 标准库；无第三方依赖/无生成模型调用。

## 我们加了什么 / 原创边界

- 确定性、离线、零依赖实现：不启动浏览器、不调 LLM/API key、不重放网络；同一 HAR 生成确定输出。
- 完整自写：HAR 2xx JSON 过滤（含 base64 内容与主 origin 选择）、数字/UUID/长十六进制路径段模板化与参数单数化命名、查询参数类型推断、递归 JSON schema 推断与合并（缺失/可空/`int+float`/类型冲突）、`TypedDict, total=False` 模型生成、`urllib.request` 单文件客户端生成、HTTP 错误包装 `ApiError`、生成前 `compile()` 校验。
- 隐私/信任取舍：生成代码不嵌入捕获的 `Authorization`/`Cookie` 值、不写查询参数样本值；响应仅写字段名与类型，不写样本数据；只聚合主 origin；默认头最小化。README 明确提示 HAR 路径中的不透明 token 仍需先脱敏。
- 测试（9 个 unittest）覆盖模板/标识符、schema 合并、base64 响应、秘密不泄漏、字段/参数清洗、生成客户端的实际 URL/请求体/头/超时/`ApiError`（用 fake `urlopen`，全程离线）、静态花括号路径、CLI 写文件与退出码。
- 诚实边界：仅静态类型、无运行时校验；只覆盖捕获到的 2xx JSON 端点；路径变量规则是启发式；非 JSON body、错误响应、其它 origin 不生成；不替代文档/人工审查。
