#!/usr/bin/env python3
"""热点监测：创建任务、轮询、把结果写成本地 Excel。只使用 Python 标准库。"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.sax.saxutils
import zipfile
from datetime import datetime
from pathlib import Path

API_PREFIX = "/api/v1/data-collector/hot-monitors"
DEFAULT_BASE = "https://service.lingyishuke.com"
POLL_INTERVAL = 5
POLL_TIMEOUT = 300
HTTP_RETRIES = 3

E_OK = 0
E_NO_KEY = 2
E_BAD_ARG = 3
E_BALANCE = 4
E_TIMEOUT = 5
E_TASK_FAIL = 6
E_AUTH = 8
E_FORBIDDEN = 9
E_4XX = 10
E_5XX = 11
E_PARTIAL = 13
E_WRITE = 22

CHANNELS = (
    ("gh", "公众号"),
    ("chs", "视频号"),
)
TIME_RANGES = (("1d", "近1天"), ("7d", "近7天"), ("180d", "近半年"))
SORTS = (("latest", "最新"), ("hot", "最热"))
COUNTS = (50, 100, 200)
GH_FIELDS = (
    ("read", "阅读量", "read_count"),
    ("like", "点赞数", "like_count"),
    ("share", "分享数", "share_count"),
    ("heart", "爱心数", "heart_count"),
    ("comment", "评论数", "comment_count"),
)
CHS_FIELDS = (
    ("like", "点赞数", "like_count"),
    ("share", "分享数", "share_count"),
    ("heart", "爱心数", "heart_count"),
    ("comment", "评论数", "comment_count"),
)
IN_PROGRESS = {"pending", "running"}
SUCCESS = {"succeeded"}
PARTIAL = {"partial_failed"}
FAILED = {"failed"}
TERMINAL = SUCCESS | PARTIAL | FAILED
STATUS_LABELS = {
    "pending": "排队中",
    "running": "采集中",
    "succeeded": "成功",
    "partial_failed": "部分失败",
    "failed": "失败",
}


def log(msg):
    print("[hot_monitor] %s" % msg, file=sys.stderr, flush=True)


def fail(code, msg):
    log(msg)
    sys.exit(code)


def emit(*pairs):
    for name, value in pairs:
        print(name)
        print(value if value is not None else "")
    sys.stdout.flush()


def skill_dir():
    return Path(__file__).resolve().parent.parent


def get_api_key():
    cfg = skill_dir() / "config.json"
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text("utf-8"))
        except json.JSONDecodeError:
            fail(E_BAD_ARG, "config.json 不是合法 JSON。请修好这个文件，不要整份覆盖")
        except OSError as exc:
            fail(E_WRITE, "无法读取 config.json：%s" % exc)
        if isinstance(data, dict) and str(data.get("LY_API_KEY") or "").strip():
            return str(data["LY_API_KEY"]).strip()
    env = os.environ.get("LY_API_KEY")
    return env.strip() if env else None


def ssl_context(insecure):
    if insecure or os.environ.get("LY_SKIP_SSL_VERIFY") == "1":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    try:
        import certifi
    except ImportError:
        return None
    return ssl.create_default_context(cafile=certifi.where())


def http_request(method, url, headers=None, body=None, timeout=30, insecure=False):
    data = None
    if body is not None:
        data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context(insecure)) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            return status, resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "ignore")


def auth_headers(api_key, json_body=False):
    headers = {"Authorization": api_key, "Accept": "application/json"}
    if json_body:
        headers["Content-Type"] = "application/json; charset=utf-8"
    return headers


def parse_json(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


_NET_ERRORS = (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException)


def request_json(method, url, api_key, body=None, insecure=False, replay_safe=False):
    payload = json.dumps(body, ensure_ascii=False) if body is not None else None
    headers = auth_headers(api_key, body is not None)
    last_error = None
    for attempt in range(1, HTTP_RETRIES + 1):
        try:
            status, text = http_request(
                method,
                url,
                headers=headers,
                body=payload,
                insecure=insecure,
            )
        except _NET_ERRORS as exc:
            last_error = exc
            # 创建可以重放：服务端按账号和入参认领进行中的任务。重试接口不重放。
            if method.upper() != "GET" and not replay_safe:
                fail(E_5XX, "网络不可达：%s" % exc)
            if attempt >= HTTP_RETRIES:
                break
            log("请求失败，第 %s 次：%s" % (attempt, exc))
            time.sleep(min(2 * attempt, 6))
            continue
        # 创建的 5xx 可以重放。429 不重放。轮询的 429/5xx 先退避。
        retryable = method.upper() == "GET" and (status == 429 or status >= 500)
        retryable = retryable or (replay_safe and status >= 500)
        if retryable:
            last_error = "HTTP %s" % status
            if attempt < HTTP_RETRIES:
                log("服务暂时不可用，第 %s 次：HTTP %s" % (attempt, status))
                time.sleep(min(2 * attempt, 6))
                continue
            fail(E_5XX, "服务暂时不可用：HTTP %s" % status)
        return status, parse_json(text), text
    fail(E_5XX, "网络不可达：%s" % last_error)


def classify_http(status, parsed):
    message = ""
    if isinstance(parsed, dict):
        message = str(parsed.get("message") or "")
    blob = message.upper()
    if status == 401:
        return E_AUTH, message or "API Key 无效"
    if status == 402:
        return E_BALANCE, "点数不足，请减少条数、去掉评论或充值后再试"
    if status in (403, 404):
        return E_FORBIDDEN, message or "无权访问该任务"
    if "BALANCE" in blob or "点数不足" in message or "INSUFFICIENT" in blob:
        return E_BALANCE, message or "点数不足"
    if status in (400, 422):
        return E_BAD_ARG, message or "参数不合法"
    if 400 <= status < 500:
        return E_4XX, message or "请求被拒绝"
    return E_5XX, message or "服务暂时不可用"


def show_options():
    lines = [
        "渠道 channels：公众号=gh，视频号=chs。可多选，用英文逗号分隔。",
        "时间 time_range：近1天=1d，近7天=7d（默认），近半年=180d。",
        "排序 sort：最新=latest（默认），最热=hot。",
        "条数 count：50（默认）/ 100 / 200。每个渠道各取这么多条。",
        "指标列固定输出，不能按列裁剪。公众号含阅读量、点赞数、分享数、爱心数、评论数。",
        "视频号含点赞数、分享数、爱心数、评论数。没有互动数列。",
        "评论内容 include_comments：默认不拉。这是唯一可选项，按渠道勾选，gh 公众号、chs 视频号，可只选其中一个。",
        "用户明确同意后再加 --include-comments gh 或 --include-comments gh,chs。每条最多 20 条热评。",
        "确认：创建前用同样的参数加 --quote。服务端返回这次的预估消耗，再请用户确认。",
        "向用户展示用中文，传给本脚本和后端用等号右边的英文。",
    ]
    emit(("===CONFIG_OPTIONS===", "\n".join(lines)))


def parse_channels(text):
    chosen = []
    for part in (text or "").split(","):
        name = part.strip()
        if not name:
            continue
        if name not in {item[0] for item in CHANNELS}:
            fail(E_BAD_ARG, "渠道只接受 gh 或 chs，收到 %s" % name)
        if name not in chosen:
            chosen.append(name)
    if not chosen:
        fail(E_BAD_ARG, "至少选择一个渠道：gh（公众号）或 chs（视频号）")
    return chosen


def parse_comment_channels(text, channels):
    """评论内容按渠道勾选，且只能勾本次已选渠道。空表示不拉。"""
    if not str(text or "").strip():
        return []
    known = {item[0] for item in CHANNELS}
    chosen = []
    for part in str(text).split(","):
        name = part.strip()
        if not name:
            continue
        if name not in known:
            fail(E_BAD_ARG, "评论渠道只接受 gh 或 chs，收到 %s" % name)
        if name not in channels:
            fail(E_BAD_ARG, "评论内容只能勾选本次已选渠道，%s 不在本次渠道里" % name)
        if name not in chosen:
            chosen.append(name)
    return [name for name, _label in CHANNELS if name in chosen]


def validate_create(args):
    keyword = (args.keyword or "").strip()
    if not keyword or len(keyword) > 30:
        fail(E_BAD_ARG, "关键词需要 1 到 30 个字符")
    if args.time_range not in {item[0] for item in TIME_RANGES}:
        fail(E_BAD_ARG, "时间范围只接受 1d、7d、180d")
    if args.sort not in {item[0] for item in SORTS}:
        fail(E_BAD_ARG, "排序只接受 latest、hot")
    if args.count not in COUNTS:
        fail(E_BAD_ARG, "条数只接受 50、100、200")
    channels = parse_channels(args.channels)
    return keyword, channels, parse_comment_channels(args.include_comments, channels)


def endpoint(base, task_id="", suffix=""):
    url = base.rstrip("/") + API_PREFIX
    if task_id:
        url += "/" + task_id
    if suffix:
        url += suffix
    return url


def create_body(args):
    keyword, channels, comment_channels = validate_create(args)
    return {
        "keyword": keyword,
        "channels": channels,
        "time_range": args.time_range,
        "sort": args.sort,
        "count": args.count,
        "include_comments": comment_channels,
    }


def quote_task(base, api_key, args, insecure):
    """向服务端询问这次的预估消耗。不查余额，不建任务，也不扣点。"""
    body = create_body(args)
    status, parsed, _text = request_json(
        "POST",
        endpoint(base, suffix="/quote"),
        api_key,
        body=body,
        insecure=insecure,
        replay_safe=True,
    )
    if status != 200 or not isinstance(parsed, dict):
        code, message = classify_http(status, parsed)
        fail(code, message)
    estimate = (parsed.get("data") or {}).get("points_estimate")
    if isinstance(estimate, bool) or not isinstance(estimate, int) or estimate < 0:
        fail(E_5XX, "没有拿到预估消耗，暂时不能确认")
    emit(("===POINTS_MAX===", estimate))


def create_task(base, api_key, args, insecure):
    body = create_body(args)
    status, parsed, _text = request_json(
        "POST",
        endpoint(base),
        api_key,
        body=body,
        insecure=insecure,
        replay_safe=True,
    )
    if status != 200 or not isinstance(parsed, dict):
        code, message = classify_http(status, parsed)
        fail(code, message)
    data = parsed.get("data") or {}
    task_id = data.get("task_id")
    if not task_id:
        fail(E_5XX, "创建成功但没有 task_id")
    log("任务已创建 %s" % task_id)
    return task_id


def retry_task(base, api_key, task_id, insecure):
    status, parsed, _text = request_json(
        "POST", endpoint(base, task_id, "/retry"), api_key, body={}, insecure=insecure
    )
    if status != 200 or not isinstance(parsed, dict):
        code, message = classify_http(status, parsed)
        fail(code, message)
    log("已重试失败渠道 %s" % task_id)


def open_for_retry(base, api_key, task_id, insecure):
    """先看当前状态。还在跑就等待，已经成功就直接交付，失败才提交重试。

    返回 (可直接交付的响应或 None, 这次是否提交了重试)。
    """
    parsed = fetch_task(base, api_key, task_id, insecure)
    state = str((parsed.get("data") or {}).get("status") or "")
    if state in IN_PROGRESS:
        log("任务还在执行，继续等待")
        return None, False
    if state in SUCCESS:
        if _metrics_incomplete(parsed):
            log("互动数据没有取全，只补这些内容")
            retry_task(base, api_key, task_id, insecure)
            return None, True
        log("任务已完成，直接交付")
        return parsed, False
    if state in FAILED or state in PARTIAL:
        retry_task(base, api_key, task_id, insecure)
        return None, True
    fail(E_4XX, "当前状态不能重试：%s" % (state or "未知"))


def fetch_task(base, api_key, task_id, insecure):
    status, parsed, _text = request_json("GET", endpoint(base, task_id), api_key, insecure=insecure)
    if status != 200 or not isinstance(parsed, dict):
        code, message = classify_http(status, parsed)
        fail(code, message)
    return parsed


def poll_loop(base, api_key, task_id, timeout_sec, interval, insecure, resp_out):
    deadline = time.time() + timeout_sec
    last = None
    seen = None
    while True:
        parsed = fetch_task(base, api_key, task_id, insecure)
        last = parsed
        if resp_out:
            try:
                write_response(resp_out, parsed)
            except OSError as exc:
                emit(("===TASK_ID===", task_id))
                fail(E_WRITE, "响应写入失败：%s" % exc)
        data = parsed.get("data") or {}
        state = str(data.get("status") or "")
        if state != seen:
            log("状态 %s" % state)
            seen = state
        if state in IN_PROGRESS:
            if time.time() >= deadline:
                emit(("===TASK_ID===", task_id))
                fail(E_TIMEOUT, "本轮等待结束，任务还在执行。请用 --task-id %s 续传，不要重新创建" % task_id)
            time.sleep(interval)
            continue
        ensure_task(data, task_id)
        return last


def write_response(resp_out, parsed):
    path = Path(resp_out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), "utf-8")


def ensure_task(data, task_id):
    """终态必须是三种已知状态，并且任务编号对得上。"""
    state = str((data or {}).get("status") or "")
    if state not in TERMINAL:
        fail(E_5XX, "服务返回的任务状态无法识别")
    if str((data or {}).get("task_id") or "") != str(task_id):
        fail(E_5XX, "服务返回的任务编号对不上")
    return state


def points_of(data):
    """本次扣点。有 round_points 时用它，避免把前面几轮的累计点数说成本次。"""
    if "round_points" in (data or {}):
        value = data.get("round_points")
        return "" if value is None else value
    value = (data or {}).get("total_points")
    return "" if value is None else value


def _metrics_incomplete(parsed):
    data = (parsed or {}).get("data") or {}
    for block in (data.get("channels") or {}).values():
        if isinstance(block, dict) and int(block.get("metrics_failed") or 0) > 0:
            return True
    return False


def channel_columns(channel, include_comments):
    catalog = GH_FIELDS if channel == "gh" else CHS_FIELDS
    columns = []
    if channel == "gh":
        columns.extend(
            [
                ("account_name", "公众号名称"),
                ("title", "标题"),
                ("url", "文章链接"),
                ("publish_time", "发布时间"),
            ]
        )
    else:
        columns.extend(
            [
                ("index", "序号"),
                ("title", "标题"),
                ("account", "视频号"),
                ("certification", "认证"),
                ("publish_time", "发布时间"),
                ("duration", "时长"),
            ]
        )
    for _key, label, source in catalog:
        columns.append((source, label))
    if channel == "chs":
        columns.append(("url", "视频链接"))
    if include_comments:
        columns.append(("comments", "评论内容"))
    return columns


def sheet_rows(channel, block, include_comments):
    columns = channel_columns(channel, include_comments)
    header = [label for _key, label in columns]
    items = (block or {}).get("items") or []
    rows = [header]
    if not items:
        status = str((block or {}).get("status") or "")
        if status == "failed":
            reason = (block or {}).get("error_message") or "该渠道抓取失败"
            rows.append([reason] + [""] * (len(header) - 1))
        else:
            rows.append(["未抓取到符合条件的数据"] + [""] * (len(header) - 1))
        return rows
    for item in items:
        line = []
        for key, _label in columns:
            value = item.get(key) if isinstance(item, dict) else None
            line.append("" if value is None else value)
        rows.append(line)
    return rows


def safe_filename(keyword, channels, day):
    labels = {"gh": "公众号", "chs": "视频号"}
    channel_text = "+".join(labels.get(name, name) for name in channels)
    raw = "热点监测-%s-%s-%s.xlsx" % (keyword, channel_text, day)
    return re.sub(r'[\s\\/:*?"<>|]', "_", raw)


def unique_path(path):
    path = Path(path)
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    number = 1
    while True:
        candidate = parent / ("%s_%s%s" % (stem, number, suffix))
        if not candidate.exists():
            return candidate
        number += 1


def summarize_channels(data):
    """条数和渠道状态分开。条数给 ROW_COUNTS，状态给 CHANNEL_STATUS。"""
    channels = (data or {}).get("channels") or {}
    titles = {"gh": "公众号", "chs": "视频号"}
    counts = []
    statuses = []
    for name in [item for item in ("gh", "chs") if item in channels]:
        block = channels.get(name) or {}
        items = block.get("items") or []
        total = block.get("total")
        if total is None:
            total = len(items) if isinstance(items, list) else 0
        counts.append("%s=%s" % (titles[name], total))
        state = str(block.get("status") or "")
        reason = block.get("error_message") or block.get("warning") or ""
        detail = "%s=%s" % (titles[name], STATUS_LABELS.get(state, state or "未知"))
        if reason:
            detail += ":" + str(reason)
        statuses.append(detail)
    return "，".join(counts), "，".join(statuses)


def wants_comments(channel, include_comments):
    """这一张表要不要写出评论内容列。只认渠道列表。"""
    return isinstance(include_comments, (list, tuple)) and channel in include_comments


def write_xlsx(path, data):
    payload = data.get("data") or {}
    include_comments = payload.get("include_comments")
    channels = payload.get("channels") or {}
    order = [name for name in ("gh", "chs") if name in channels]
    titles = {"gh": "公众号", "chs": "视频号"}
    sheets = []
    for name in order:
        rows = sheet_rows(name, channels.get(name) or {}, wants_comments(name, include_comments))
        sheets.append((titles[name], rows))
    if not sheets:
        sheets.append(("热点监测", [["无数据"], [""]]))
    _build_xlsx(path, sheets)


def _build_xlsx(path, sheets):
    """最小 xlsx：每个渠道一个工作表，数字按数字写入，空单元格留空。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    overrides = {
        "[Content_Types].xml": _content_types(len(sheets)),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": _workbook(sheets),
        "xl/_rels/workbook.xml.rels": _workbook_rels(len(sheets)),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
            '<borders count="1"><border/></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
            '<alignment wrapText="1"/></xf>'
            '</cellXfs>'
            "</styleSheet>"
        ),
    }
    for index, (_title, rows) in enumerate(sheets, start=1):
        overrides["xl/worksheets/sheet%s.xml" % index] = _sheet_xml(rows)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as book:
        for name, text in overrides.items():
            book.writestr(name, text)


def _content_types(count):
    sheets = "".join(
        '<Override PartName="/xl/worksheets/sheet%s.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        % index
        for index in range(1, count + 1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + sheets
        + "</Types>"
    )


def _workbook(sheets):
    body = "".join(
        '<sheet name="%s" sheetId="%s" r:id="rId%s"/>'
        % (xml.sax.saxutils.escape(title), index, index)
        for index, (title, _rows) in enumerate(sheets, start=1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>%s</sheets></workbook>" % body
    )


def _workbook_rels(count):
    body = "".join(
        '<Relationship Id="rId%s" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet%s.xml"/>'
        % (index, index)
        for index in range(1, count + 1)
    )
    body += (
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">%s</Relationships>'
        % body
    )


def _sheet_xml(rows):
    xml_rows = []
    for r_index, row in enumerate(rows, start=1):
        cells = []
        for c_index, value in enumerate(row, start=1):
            ref = "%s%s" % (_col_letter(c_index), r_index)
            cell = _cell_xml(ref, value)
            if cell:
                cells.append(cell)
        xml_rows.append('<row r="%s">%s</row>' % (r_index, "".join(cells)))
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>%s</sheetData></worksheet>" % "".join(xml_rows)
    )


def _plain_text(value):
    """去掉 XML 1.0 不允许的控制字符和孤立代理项，避免表格打不开。"""
    kept = []
    for char in str(value):
        code = ord(char)
        if code in (0x9, 0xA, 0xD) or 0x20 <= code <= 0xD7FF or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF:
            kept.append(char)
    return "".join(kept)


def _cell_xml(ref, value):
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, int):
        return '<c r="%s"><v>%s</v></c>' % (ref, value)
    if isinstance(value, float):
        return '<c r="%s"><v>%s</v></c>' % (ref, value)
    text = _plain_text(value)
    if text == "":
        return ""
    escaped = xml.sax.saxutils.escape(text)
    style = ' s="1"' if "\n" in text else ""
    return '<c r="%s" t="inlineStr"%s><is><t xml:space="preserve">%s</t></is></c>' % (ref, style, escaped)


def _col_letter(index):
    letters = ""
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def deliver(parsed, args):
    data = parsed.get("data") or {}
    task_id = data.get("task_id") or args.task_id
    state = ensure_task(data, task_id)
    charged = points_of(data)
    resp_out = args.response_out
    counts, statuses = summarize_channels(data)
    if resp_out:
        try:
            write_response(resp_out, parsed)
        except OSError as exc:
            emit(("===TASK_ID===", task_id))
            fail(E_WRITE, "响应写入失败：%s" % exc)
    if state in FAILED and not _has_rows(data):
        emit(
            ("===TASK_ID===", task_id),
            ("===POINTS_USED===", charged if charged is not None else ""),
            ("===CHANNEL_STATUS===", statuses),
        )
        fail(E_TASK_FAIL, data.get("failure_message") or "任务失败。扣点以 POINTS_USED 为准，没有这个数就以账户侧扣点记录为准")
    keyword = data.get("keyword") or getattr(args, "keyword", None) or "关键词"
    ordered = [name for name in ("gh", "chs") if name in (data.get("channels") or {})]
    day = datetime.now().strftime("%Y%m%d")
    chosen = args.xlsx_out or safe_filename(keyword, ordered, day)
    xlsx_path = unique_path(chosen)
    try:
        write_xlsx(xlsx_path, parsed)
    except OSError as exc:
        emit(("===TASK_ID===", task_id), ("===RESPONSE_PATH===", resp_out or ""))
        fail(E_WRITE, "Excel 写入失败：%s" % exc)
    emit(
        ("===TASK_ID===", task_id),
        ("===RESPONSE_PATH===", resp_out or ""),
        ("===XLSX_PATH===", str(Path(xlsx_path).resolve())),
        ("===POINTS_USED===", "" if charged is None else charged),
        ("===ROW_COUNTS===", counts),
        ("===CHANNEL_STATUS===", statuses),
    )
    if state in PARTIAL or state in FAILED:
        log("部分渠道失败：%s" % (data.get("failure_message") or ""))
        sys.exit(E_PARTIAL)
    sys.exit(E_OK)


def _has_rows(data):
    for block in (data.get("channels") or {}).values():
        if isinstance(block, dict) and block.get("items"):
            return True
    return False


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        log("参数不合法：%s" % message)
        raise SystemExit(E_BAD_ARG)


def build_parser():
    parser = _Parser(description="热点监测")
    parser.add_argument("--show-options", action="store_true")
    parser.add_argument("--quote", action="store_true")
    parser.add_argument("--keyword")
    parser.add_argument("--channels", default="")
    parser.add_argument("--time-range", default="7d")
    parser.add_argument("--sort", default="latest")
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument(
        "--include-comments",
        default="",
        help="要拉评论内容的渠道，逗号分隔：gh、chs。不传表示不拉",
    )
    parser.add_argument("--task-id", default="")
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--base-url", default=os.environ.get("LY_BASE_URL") or DEFAULT_BASE)
    parser.add_argument("--response-out", default="")
    parser.add_argument("--xlsx-out", default="")
    parser.add_argument("--poll-interval", type=int, default=POLL_INTERVAL)
    parser.add_argument("--poll-timeout", type=int, default=POLL_TIMEOUT)
    parser.add_argument("--insecure", action="store_true")
    return parser


def main(argv=None):
    try:
        _main(argv)
    except SystemExit:
        raise
    except Exception as exc:
        fail(1, "未能完成：%s" % exc)


def _main(argv):
    args = build_parser().parse_args(argv)
    if args.show_options:
        show_options()
        return E_OK
    if args.quote and (args.task_id.strip() or args.retry):
        fail(E_BAD_ARG, "--quote 只用于创建前报价，不能和 --task-id、--retry 一起用")
    if not str(args.response_out or "").strip():
        args.response_out = str(Path(tempfile.gettempdir()) / "hot_monitor_response.json")
    api_key = get_api_key()
    if not api_key:
        fail(E_NO_KEY, "缺少 API Key。请把 LY_API_KEY 写入技能目录 config.json")
    task_id = args.task_id.strip()
    if args.quote:
        quote_task(args.base_url, api_key, args, args.insecure)
        return E_OK
    ready = None
    if args.retry:
        if not task_id:
            fail(E_BAD_ARG, "重试需要 --task-id")
        ready, submitted = open_for_retry(args.base_url, api_key, task_id, args.insecure)
        emit(("===RETRY_SUBMITTED===", "1" if submitted else "0"))
    elif not task_id:
        task_id = create_task(args.base_url, api_key, args, args.insecure)
    emit(("===TASK_ID===", task_id))
    if ready is None:
        parsed = poll_loop(
            args.base_url,
            api_key,
            task_id,
            args.poll_timeout,
            args.poll_interval,
            args.insecure,
            args.response_out,
        )
    else:
        parsed = ready
    deliver(parsed, args)


if __name__ == "__main__":
    main()
