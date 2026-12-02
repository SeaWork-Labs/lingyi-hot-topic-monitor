# 字段与 Excel 列

指标列固定写出，不按字段裁剪。`include_comments` 是渠道列表，只有列出的渠道才多一列评论内容。没有「互动数」列。

## 公众号（工作表「公众号」）

数据在 `data.channels.gh.items[]`。

| 列 | 字段 | 说明 |
|----|------|------|
| 公众号名称 | `account_name` | 始终 |
| 标题 | `title` | 始终，已去掉搜索高亮标签 |
| 文章链接 | `url` | 始终 |
| 发布时间 | `publish_time` | 始终，`yyyy-MM-dd HH:mm` |
| 阅读量 | `read_count` | 始终 |
| 点赞数 | `like_count` | 始终 |
| 分享数 | `share_count` | 始终 |
| 爱心数 | `heart_count` | 始终，对应在看 |
| 评论数 | `comment_count` | 始终。与是否拉取评论内容无关 |
| 评论内容 | `comments` | 仅当 `include_comments` 含 `gh`。最多 20 条，按点赞从高到低，每条「昵称：内容」 |

## 视频号（工作表「视频号」）

数据在 `data.channels.chs.items[]`。

| 列 | 字段 | 说明 |
|----|------|------|
| 序号 | `index` | 始终，从 1 起 |
| 标题 | `title` | 始终 |
| 视频号 | `account` | 始终 |
| 认证 | `certification` | 始终。企业 / 已认证 / 空 |
| 发布时间 | `publish_time` | 始终 |
| 时长 | `duration` | 始终，搜索结果原样 |
| 点赞数 | `like_count` | 始终 |
| 分享数 | `share_count` | 始终 |
| 爱心数 | `heart_count` | 始终，对应拇指赞 |
| 评论数 | `comment_count` | 始终。与是否拉取评论内容无关 |
| 视频链接 | `url` | 始终。由 exportId 拼出的视频号 feed 链接 |
| 评论内容 | `comments` | 仅当 `include_comments` 含 `chs`，规则与公众号相同 |

没有值的单元格留空，不写 0。接口返回的 0 会写成 0。标题里的非法 XML 字符和孤立代理项会去掉。评论内容含换行时单元格自动换行。

文件名：`热点监测-{关键词}-{渠道}-{yyyyMMdd}.xlsx`。空白和文件名非法字符换成 `_`。同名已存在时在扩展名前加 `_1`、`_2`。只选一个渠道时工作表也只有一张。该渠道 0 条且不是失败时，表头下第一行写「未抓取到符合条件的数据」。失败时第一行写失败原因。
