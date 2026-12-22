# har2client [![CI](https://github.com/uppercrusteve/har2client/actions/workflows/ci.yml/badge.svg)](https://github.com/uppercrusteve/har2client/actions/workflows/ci.yml)

把浏览器 DevTools 导出的 HAR 里的 JSON API 调用转成可运行的单文件类型化 Python 客户端：离线、零第三方依赖、不调用 LLM。

它会确定性推断路径参数、查询参数、请求体与响应结构，只生成标准库 `Client` 与 `TypedDict` 类型；不需要 API key，不重放捕获请求。

相关工具：如果你要检查图表/出图的配色可读性，可看 [colorproof](https://github.com/uppercrusteve/colorproof)（色觉缺陷、灰度与对比度预检）；本工具只把 HAR 转成 API 客户端。

> **TL;DR (English):** har2client is a deterministic, offline, zero-dependency Python CLI that turns a browser HAR capture into a single-file typed API client. It keeps 2xx JSON responses from the primary origin, groups requests into endpoint templates (`/users/123` → `/users/{user_id}`), infers optional query/body/response shapes as `TypedDict`s, and emits runnable `urllib` methods. Captured `Authorization`/`Cookie` header values are never embedded; pass secrets at runtime. Static types only — no runtime validation, no LLM, no code copying from upstream.

## 做什么

- 输入：浏览器 DevTools → Network → 右键 **Save all as HAR with content** 导出的 `.har` 文件（JSON 响应必须带 `response.content.text`；支持 base64 编码的响应体）。
- 只保留 `http(s)`、方法为 GET/POST/PUT/PATCH/DELETE/HEAD、状态码 2xx 且响应体可解析为 JSON 的条目；按**主来源 origin**（请求数最多）聚合，其它域名单独计数但不写入客户端，避免把第三方 CDN/埋点混进来。
- 把同方法、同路径模板的多次调用合并成一个端点：数字、UUID、长十六进制路径段变成路径参数（如 `/api/users/42/orders` → `/api/users/{user_id}/orders`），查询参数取并集，请求体与响应体做 schema 合并（缺失/可空字段标可选，`int+float → float`，类型冲突 → `Any`）。
- 输出一个可运行的单文件 Python 客户端：`Client(base_url=..., headers=..., timeout=...)` + 每个端点一个方法（`urllib.request` 实现，错误包装为 `ApiError`），响应/请求体用 `TypedDict, total=False` 做静态标注。
- 告诉你处理了多少条 HAR、多少个端点/模型，以及有多少请求带 `Authorization`/`Cookie` 但**没有被写进代码**。

## 怎么跑

```bash
python har2client.py capture.har -o client.py
python har2client.py capture.har -o client.py --name ShopClient --base-url https://api.example.com
python har2client.py capture.har                # 生成源码写到 stdout（摘要走 stderr）
```

零第三方依赖，Python 3.9+。生成的客户端这样用：

```python
from client import Client

api = Client(headers={"Authorization": "Bearer <你的运行时令牌>"})  # 或登录后的 Cookie 头
users = api.get_users_orders_user_id("42", active=True, limit=10)
print(users["orders"])  # 运行时就是普通 dict/list，类型仅供静态检查
```

退出码：`0` 成功；`2` HAR 读不了/不是 HAR/没有 2xx JSON 响应。所有生成代码在落盘前先 `compile()` 校验语法；输出确定性（同一 HAR 生成同一文件）。

```bash
python -m unittest discover -s . -t .     # 9 个 unittest：解析、schema 合并、安全与生成客户端运行时
```

## CI

GitHub Actions 在每次 `push`、`pull_request` 和手动 `workflow_dispatch` 时，用 Python 3.10、3.12、3.13 三个版本跑同一套 9 个 unittest（`.github/workflows/ci.yml`，最小权限 `contents: read`）。代码声明兼容 Python 3.9+；托管 runner 当前不提供 3.9 缓存，所以 CI 矩阵覆盖 3.10+。上面的 badge 即该工作流状态；本地等价命令就是上一行。

## 安全与隐私边界

- **不会嵌入捕获到的认证信息**：不写入 `Authorization`、`Cookie`、`Proxy-Authorization` 头的值，也不写请求 URL 里的查询参数值；令牌/Cookie 由调用方在运行时通过 `Client(headers=...)` 或单次方法 `headers=...` 传入。生成的默认头只有 `Accept: application/json`（有 JSON body 时加 `Content-Type: application/json`）。
- **但 HAR 里可能有别的敏感数据**：响应 schema 只写字段名和类型，不写样本值；查询参数只写参数名和推断类型，不写捕获值。路径里不符合数字/UUID/长十六进制规则的段会被当成静态路径保留——如果业务把不透明 token 放在路径里，请先脱敏 HAR 再生成/分享客户端。
- 生成的客户端只是在本地对捕获到的端点发请求；请只对自己有权访问、且服务条款/robots/API 规则允许的接口使用，注意请求频率和凭据权限；不要拿它绕过登录、付费墙或访问控制。

## 判断口径与诚实边界

- **仅静态类型**：`TypedDict, total=False` 表示「捕获样本里见过的字段」，所有字段静态上都可缺省；运行时不做校验、不把 dict 转成对象，`cast(...)` 只是给类型检查器的注解。字段名做了标识符清洗（如 `sort-by → sort_by`），发送/读取的是原始 JSON key，但生成的模型字段名是清洗后的名字（不会自动 alias）。
- **仅限捕获到的 2xx JSON 响应**：204/空响应、非 JSON 响应、401/403/500 错误样本不会生成方法或 schema；`DELETE` 若返回空体就不会出现在客户端里，需要时请手动补。分页/游标/? 只捕获样本里出现过的查询参数，调用其他参数需自行改代码或重新抓包。
- **路径变量识别是启发式的**：只有纯数字、UUID、长度 ≥16 的十六进制段会被替换为 `{xxx_id}`；不透明短 slug（如 `/articles/how-to-x`）会保持静态路径，`v1` 之类版本段不会当变量。同一路径模板的变量名由前一个静态段单数化得到，重名自动加后缀。
- **请求体**：只解析捕获到的 JSON 请求体（或 MIME 含 json）；表单/文件上传等非 JSON body 不推断，POST/PUT/PATCH 仍提供 `body: Optional[Any] = None` 可传 JSON。请求/响应只按主 origin 聚合；其它 origin 的调用不生成。
- **不替代阅读文档或人工审查**：生成的是抓包中观察到的子集，不保证覆盖全部端点/字段/枚举/版本；`Any` 或 `Optional` 偏多说明样本不足。生成后请检查命名、base URL、认证方式、错误处理和端点范围。没有 LLM 参与，也不会自动发任何网络请求（生成阶段完全离线）。

## 上游

- 选题来自 2026-12-23 nightshift 雷达（`radar/2026-12-23/raw.json` 205 条、`scored.json` 205 条，A/B/C = 12/95/98）中的 `kalil0321/reverse-api-engineer`（GitHub 元数据 MIT，雷达时 7,530 stars，来源 `trending:all`、`trending:python`、`web:gitcn`，描述「Reverse engineer any website into a typed API client」）。它用浏览器抓包 + LLM 生成多语言 typed client；本工具借用「HAR 抓包 → 可调用 typed 客户端」这一问题拆解，做确定性、离线、零依赖的单文件 Python 版本。
- 未复制上游代码/资产/提示词；仅阅读其公开 README 了解问题定位。详见 `upstream.md`。

## 许可

MIT，见 `LICENSE`。代码、测试与文档为本仓原创。

## 原创

- 纯 Python 标准库实现（`json` / `urllib` / `re` / `argparse` 等）：HAR 过滤、路径模板化与单数化命名、查询参数类型推断、递归 schema 推断与合并（缺失/可空/类型冲突处理）、`TypedDict` 模型生成、`urllib` 客户端代码生成、语法预校验，以及带离线运行时 stub 的测试。
- 面向安全和 CI/本地使用的取舍：默认不嵌入捕获的认证头/查询值、只取主 origin、确定性输出、严格退出码、`--name`/`--base-url`/stdout 选项；9 个 unittest 覆盖解析、模板命名、schema 合并、base64 响应、字段/参数标识符清洗、秘密不泄漏、生成客户端实际调用（mock `urlopen`）、错误包装和 CLI 退出码。
- 明确不做：不启动浏览器、不调用模型、不重放网络请求、不生成 OpenAPI/多语言客户端、不做运行时校验。
