# 热点监测 API 契约

base 前缀：`/api/v1/data-collector`（部署方可能另有网关前缀，以实际为准）。
完整默认 base：`https://service.lingyishuke.com`。接口直接挂在这个地址下，路径是 `/api/v1/data-collector`，没有 `/services` 前缀。

四个接口，均需 `Authorization: <API_KEY>`（裸 key，不带 Bearer。带 `Bearer ` 前缀也会被剥掉）。

```text
POST /api/v1/data-collector/hot-monitors/quote
POST /api/v1/data-collector/hot-monitors
GET  /api/v1/data-collector/hot-monitors/{task_id}
POST /api/v1/data-collector/hot-monitors/{task_id}/retry
```

创建、预估和重试需要 `Content-Type: application/json`。

## 0. 预估消耗

`POST .../hot-monitors/quote`。请求体与创建任务相同。不建任务、不扣点、不查余额，也不返回单价或分项。

成功时只看 `data.points_estimate`：这次监测量的预估消耗，整数。技能只展示这个总数。

创建和重试时服务端按同一口径预检余额，不够返回 402。实扣按成功拿到的条数结算，失败渠道不加，不会超过这次预估。

## 1. 创建任务

`POST .../hot-monitors`

| 字段 | 必填 | 说明 |
|------|------|------|
| `keyword` | 是 | 1–30 个字符 |
| `channels` | 是 | `gh` 公众号、`chs` 视频号，至少一项，可同时 |
| `time_range` | 否 | `1d` / `7d`（默认）/ `180d` |
| `sort` | 否 | `latest`（默认）/ `hot` |
| `count` | 否 | 每个渠道条数：`50`（默认）/ `100` / `200` |
| `include_comments` | 否 | 要拉评论内容的渠道，`gh` / `chs`，必须是 `channels` 的子集。缺省或 `[]` 表示不拉。只对列出的渠道抓评论并计费。这是唯一可选项 |

不接受指标字段选择。阅读、点赞、分享、爱心、评论数按渠道固定返回，没有互动数。评论数和评论内容不是同一件事。

成功时 `data.task_id` 用于轮询，`data.status` 为 `pending`，随后变为 `running`。轮询到终态后才有 `items`。此时 `total_points` 还是空的。

## 2. 查询状态

`GET .../hot-monitors/{task_id}`

| 状态 | 含义 |
|------|------|
| `pending` / `running` | 已入队或正在采集，`items` 为空 |
| `succeeded` | 所选渠道都采集完（允许 0 条） |
| `partial_failed` | 至少一个渠道成功，至少一个失败 |
| `failed` | 没有成功渠道 |

终态时 `data.channels.gh` / `data.channels.chs` 含 `status`、`total`、`items`、`error_message`，互动没取到时还有 `metrics_failed` 和 `warning`。`data.round_points` 是这一轮确认扣掉的点数，扣成功才有值。`data.total_points` 是该任务各轮累计。`data.failure_message` 是失败渠道的短原因。

同一账号、同一组入参（关键词、渠道、时间、排序、条数、哪些渠道拉评论）如果已有 `pending` 或 `running` 的任务，再次创建返回那一笔的 `task_id`，不会再采集。上一笔已经成功、部分失败或失败时，创建新任务。技能不传 `Idempotency-Key`。

技能用终态 JSON 在本地写 Excel，服务端不返回文件。

## 3. 重试

`POST .../hot-monitors/{task_id}/retry`，body 可以是 `{}`。

`failed` 和 `partial_failed` 可重试。只重跑未成功的渠道。已成功且互动齐全的渠道保留，不会再次采集，也不会重复扣点。失败渠道这一轮如果成功，按这一轮的实际采集扣点。

已经成功、但有内容没取到互动数据时也可以重试。这一轮只补这些内容的互动，不重新搜索。

`pending` / `running` 时重试返回 409，文案是「任务还在执行，或当前状态不能重试」。

## 4. 错误

| HTTP | 含义 |
|------|------|
| 400 | 参数不合法 |
| 401 | API Key 无效 |
| 402 | 点数不足。文案是「当前可用点数不足，请减少条数、去掉评论或充值后再试」，不带具体点数。创建和重试都不会开始采集 |
| 404 | 任务不存在，或不属于当前密钥 |
| 409 | 任务还在执行，或当前状态不能重试 |
| 429 | 当前监测任务较多，请稍后重试 |
| 502 | 任务没能开始采集 |
| 503 | 采集服务暂不可用 |

4xx 的中文文案在响应体 `message` 里。5xx 的 `message` 会被服务端统一异常处理改成 `Internal server error`，上表 502 / 503 的含义只能按状态码判断。
